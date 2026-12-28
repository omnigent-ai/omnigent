import { onEmbeddedFallback, routedByRelay } from "@/lib/macChrome";
import { useCallback, useEffect, useRef, useState } from "react";
import { toast } from "sonner";
import { browserPageLabel } from "@/lib/browserPageLabel";
import { readSavedBrowserPage, saveBrowserPage } from "@/lib/browserTabPages";
import { onBrowserActionRequest } from "@/lib/browserActionBus";
import { AGENT_BROWSER_TAB_ID, browserViewId, browserViewOwnerId } from "@/lib/browserTabs";
import { fetchSessionHostId } from "@/lib/fetchSessionHostId";
import { resolveIdentity, subscribeIdentity } from "@/lib/identity";
import type { BrowserHostOptions } from "@/lib/nativeBridge";
import { previewHostOptions, withPreviewHostRetry } from "@/lib/previewHostOptions";
import { onInAppLinkOpen } from "@/lib/openLinkInApp";
import {
  isPersistableBrowserUrl,
  readSessionWorkspaceState,
  writeSessionWorkspaceState,
} from "@/lib/sessionWorkspaceState";
import {
  startRailClose,
  useBrowserTabsChanged,
} from "@/components/BrowserPane/agentTools/railClose";
import {
  agentTabAmong,
  changeTabsNow,
  changeTabsNowSaved,
  countNavigation,
  handTabsBackTo,
  mainBrowserTabs,
} from "@/components/BrowserPane/agentTools/tabStore";

export { AGENT_BROWSER_TAB_ID, browserViewId, browserViewOwnerId } from "@/lib/browserTabs";

/** How a tab close ended: the view closed, an agent navigation kept it, or it failed. */
export type BrowserTabCloseResult = "closed" | "kept" | "failed";

interface BrowserTabsState {
  tabs: string[];
  selected: string | null;
}

interface BrowserPage {
  url?: string;
  title?: string;
}

interface BrowserTabsBridge {
  browserClose?: (viewId: string) => Promise<{ ok: boolean }>;
  browserOpenOrNavigate?: (
    viewId: string,
    url: string,
    bounds: undefined,
    opts: { force: boolean } & BrowserHostOptions,
  ) => Promise<{ ok: boolean; error?: string }>;
  browserHasView?: (
    viewId: string,
  ) => Promise<BrowserPage & { exists: boolean; pendingUrl?: string }>;
  onBrowserUrlChanged?: (
    callback: (page: BrowserPage & { conversationId: string }) => void,
  ) => () => void;
  onBrowserViewClosed?: (callback: (view: { conversationId: string }) => void) => () => void;
  onBrowserOpenTab?: (
    callback: (request: { conversationId: string; url: string }) => void,
  ) => () => void;
  browserSetOpenTabSupported?: (supported: boolean) => Promise<unknown>;
}

function browserTabsBridge(): BrowserTabsBridge | undefined {
  return (window as unknown as { omnigentDesktop?: BrowserTabsBridge }).omnigentDesktop;
}

/** Close a session's browser view; true once it's gone, or where there is none to close. */
export function closeBrowserView(
  conversationId: string,
  tabId: string,
  bridge: BrowserTabsBridge | undefined = browserTabsBridge(),
): Promise<boolean> {
  const closing = bridge?.browserClose?.(browserViewId(conversationId, tabId));
  if (!closing) return Promise.resolve(true);
  return closing.then(
    (result) => result.ok,
    () => false,
  );
}

const agentNavigationEpochs = new Map<string, number>();
// Counts each session's tab selections, across mounts of its rail, so a slow reopen
// only selects its tab if nothing was selected after it was requested.
const browserSelections = new Map<string, number>();

// Mounted rails, told when a session's tabs change, so a reopen that a rail started
// before it remounted still reaches the one on screen.
const browserTabsListeners = new Set<(conversationId: string, next: BrowserTabsState) => void>();

// Each session's reopen requests in order, and the latest one whose tab was selected.
const reopenRequests = new Map<string, number>();
const shownReopens = new Map<string, number>();

function noteBrowserSelection(conversationId: string): number {
  const count = (browserSelections.get(conversationId) ?? 0) + 1;
  browserSelections.set(conversationId, count);
  return count;
}

export function agentNavigationEpoch(conversationId: string): number {
  return agentNavigationEpochs.get(conversationId) ?? 0;
}

export function saveBrowserTabsState(conversationId: string, next: BrowserTabsState): void {
  writeSessionWorkspaceState(conversationId, {
    openBrowsers: next.tabs,
    selectedBrowserId: next.selected,
  });
}
// Tabs main held while the agent browser tools were on come back here when they go off.
handTabsBackTo(saveBrowserTabsState);

export function readBrowserTabsState(conversationId: string): BrowserTabsState {
  // While the agent browser tools are on, the desktop app's main process keeps the tabs.
  const inMain = mainBrowserTabs(conversationId);
  if (inMain) return inMain;
  const saved = readSessionWorkspaceState(conversationId);
  const tabs = saved.openBrowsers ?? [];
  return {
    tabs,
    selected: tabs.includes(saved.selectedBrowserId ?? "") ? saved.selectedBrowserId! : null,
  };
}

/** Persist a browser view as a selected soft tab for its owning session. */
export function openBrowserTab(conversationId: string, tabId: string): BrowserTabsState {
  if (tabId === AGENT_BROWSER_TAB_ID) {
    agentNavigationEpochs.set(conversationId, agentNavigationEpoch(conversationId) + 1);
  }
  const withTab = (current: BrowserTabsState): BrowserTabsState => ({
    tabs: current.tabs.includes(tabId) ? current.tabs : [...current.tabs, tabId],
    selected: tabId,
  });
  if (mainBrowserTabs(conversationId)) {
    // Counted per tab, so a rail close started before this navigation keeps the tab.
    return changeTabsNow(conversationId, (current) => countNavigation(withTab(current), tabId));
  }
  const next = withTab(readBrowserTabsState(conversationId));
  saveBrowserTabsState(conversationId, next);
  return next;
}

/** `state` without `tabId`, selecting its left neighbour when it was selected. */
function withoutBrowserTab(state: BrowserTabsState, tabId: string): BrowserTabsState {
  const index = state.tabs.indexOf(tabId);
  if (index === -1) return state;
  const tabs = state.tabs.filter((id) => id !== tabId);
  const selected =
    state.selected === tabId ? (tabs[Math.max(0, index - 1)] ?? null) : state.selected;
  return { tabs, selected };
}

/** Forget a browser view whose view a host other than the rail closed, such as a workspace tab. */
export function forgetBrowserTab(conversationId: string, tabId: string): Promise<void> {
  return updateBrowserTabs(conversationId, (current) => withoutBrowserTab(current, tabId));
}

/** The tab agents act on: the reserved agent tab unless an agent picked another one. */
export function agentBrowserTabId(conversationId: string): string {
  return agentTabAmong(conversationId, readBrowserTabsState(conversationId), AGENT_BROWSER_TAB_ID);
}

/** Persist the agent browser (or the agent's `tabId`) as a selected soft tab for a session. */
export function openAgentBrowserTab(
  conversationId: string,
  tabId: string = AGENT_BROWSER_TAB_ID,
): BrowserTabsState {
  return openBrowserTab(conversationId, tabId);
}

function updateBrowserTabs(
  conversationId: string,
  mutate: (current: BrowserTabsState) => BrowserTabsState,
): Promise<void> {
  let next: BrowserTabsState;
  let saved: Promise<void> = Promise.resolve();
  if (mainBrowserTabs(conversationId)) {
    ({ shown: next, saved } = changeTabsNowSaved(conversationId, mutate));
  } else {
    next = mutate(readBrowserTabsState(conversationId));
    // Saving is best effort; mounted rails take the new state either way.
    saveBrowserTabsState(conversationId, next);
  }
  for (const listener of browserTabsListeners) listener(conversationId, next);
  return saved;
}

/**
 * Open a new tab at `url`. The tab is added only once its view opened, so a refusal
 * (too many views, a blocked URL) leaves no blank tab behind. `mayShow` lets the caller
 * veto selecting it, such as after the user moved elsewhere in the workspace meanwhile.
 */
async function openBrowserTabAt(
  conversationId: string,
  url: string,
  { mayShow = () => true }: { mayShow?: () => boolean } = {},
): Promise<{ ok: boolean; error?: string }> {
  const tabId = crypto.randomUUID();
  const selection = browserSelections.get(conversationId) ?? 0;
  const request = (reopenRequests.get(conversationId) ?? 0) + 1;
  reopenRequests.set(conversationId, request);
  // The session's host lets the shell open its localhost pages, as the address bar does.
  const hostId = await fetchSessionHostId(conversationId);
  const options = await previewHostOptions(hostId, url);
  const result = await withPreviewHostRetry(conversationId, hostId, async (retryOptions) =>
    browserTabsBridge()?.browserOpenOrNavigate?.(
      browserViewId(conversationId, tabId),
      url,
      undefined,
      {
        force: true,
        ...options,
        ...retryOptions,
      },
    ),
  ).catch((error: unknown) => ({ ok: false, error: String(error) }));
  if (result && !result.ok) return result;
  // The tab comes back either way. It's selected only if nothing was picked since and
  // no later reopen's tab is already shown; a later one that failed doesn't count.
  const latest =
    (browserSelections.get(conversationId) ?? 0) === selection &&
    request > (shownReopens.get(conversationId) ?? 0) &&
    mayShow();
  if (latest) shownReopens.set(conversationId, request);
  try {
    await updateBrowserTabs(conversationId, (current) => ({
      tabs: [...current.tabs, tabId],
      selected: latest ? tabId : current.selected,
    }));
  } catch (error) {
    // The tab never reached the record, so its page would be left running unseen.
    void browserTabsBridge()
      ?.browserClose?.(browserViewId(conversationId, tabId))
      .catch(() => undefined);
    return { ok: false, error: error instanceof Error ? error.message : String(error) };
  }
  return { ok: true };
}

// Mounted rails sharing one shell subscription, so each modifier-clicked link opens one tab.
let openTabRequestRetainers = 0;
let stopOpenTabRequests: (() => void) | undefined;

/** Open Cmd/Ctrl- or middle-clicked page links as background tabs of the clicked view's session. */
function retainOpenTabRequests(): () => void {
  const bridge = browserTabsBridge();
  if (!bridge?.onBrowserOpenTab) return () => undefined;
  openTabRequestRetainers += 1;
  if (openTabRequestRetainers === 1) {
    stopOpenTabRequests = bridge.onBrowserOpenTab(({ conversationId: viewId, url }) => {
      void openBrowserTabAt(browserViewOwnerId(viewId), url, { mayShow: () => false }).then(
        ({ ok, error }) => {
          if (!ok) toast.error(`Couldn't open the link in a new tab${error ? `: ${error}` : "."}`);
        },
      );
    });
    void bridge.browserSetOpenTabSupported?.(true).catch(() => undefined);
  }
  return () => {
    openTabRequestRetainers -= 1;
    if (openTabRequestRetainers > 0) return;
    stopOpenTabRequests?.();
    stopOpenTabRequests = undefined;
    void bridge.browserSetOpenTabSupported?.(false).catch(() => undefined);
  };
}

/**
 * The live pages of a session's browser tabs, from the desktop shell's URL and title updates;
 * an older shell or a plain browser leaves the default labels.
 */
export function useBrowserPageLabels(conversationId: string, tabIds: readonly string[]) {
  // A page read back from storage is marked, since its view may have moved on since.
  const [pages, setPages] = useState<Record<string, BrowserPage & { fromStorage: boolean }>>({});
  const viewIdsKey = JSON.stringify(tabIds.map((tabId) => browserViewId(conversationId, tabId)));
  useEffect(() => {
    const viewIds = new Set<string>(JSON.parse(viewIdsKey));
    setPages((current) => {
      const entries = Object.entries(current);
      const retained = entries.filter(([viewId]) => viewIds.has(viewId));
      return retained.length === entries.length ? current : Object.fromEntries(retained);
    });
    const bridge = browserTabsBridge();
    if (!bridge || viewIds.size === 0) return;
    let active = true;
    const updated = new Set<string>();
    const snapshots = new Map<string, BrowserPage | null>();
    const setPage = (viewId: string, page: BrowserPage, fromStorage = false) => {
      setPages((current) => ({ ...current, [viewId]: { ...page, fromStorage } }));
    };
    const syncSavedPage = (viewId: string) => {
      if (!active) return;
      const page = snapshots.get(viewId);
      if (page) saveBrowserPage(viewId, page.url, page.title);
      else if (!updated.has(viewId)) setPage(viewId, readSavedBrowserPage(viewId) ?? {}, true);
    };
    const unsubscribeIdentity = subscribeIdentity(() => {
      for (const viewId of snapshots.keys()) syncSavedPage(viewId);
    });
    const unsubscribe = bridge.onBrowserUrlChanged?.((page) => {
      if (!active || !viewIds.has(page.conversationId)) return;
      updated.add(page.conversationId);
      if (isPersistableBrowserUrl(page.url)) {
        const previous = snapshots.get(page.conversationId);
        snapshots.set(page.conversationId, {
          url: page.url,
          title: page.title || (previous?.url === page.url ? previous.title : undefined),
        });
      }
      setPage(page.conversationId, { url: page.url, title: page.title });
    });
    const unsubscribeClosed = bridge.onBrowserViewClosed?.(({ conversationId: viewId }) => {
      if (viewIds.has(viewId)) updated.add(viewId);
      snapshots.delete(viewId);
    });
    const restore = async (viewId: string) => {
      try {
        const page = await bridge.browserHasView?.(viewId);
        // Live updates take precedence over an earlier restore snapshot.
        if (!active || updated.has(viewId) || !page) return;
        if (!page.exists) {
          // A tab whose view the shell destroyed keeps its saved page's label.
          snapshots.set(viewId, null);
          await resolveIdentity();
          syncSavedPage(viewId);
          return;
        }
        const url = page.url && page.url !== "about:blank" ? page.url : page.pendingUrl;
        // A tab added after its view's first navigation saves that page here.
        snapshots.set(viewId, { url, title: page.title });
        syncSavedPage(viewId);
        setPage(viewId, { url, title: page.title });
        await resolveIdentity();
        syncSavedPage(viewId);
      } catch {
        // A closed view or an older shell can leave the default tab label.
      }
    };
    for (const viewId of viewIds) void restore(viewId);
    return () => {
      active = false;
      unsubscribeIdentity();
      unsubscribe?.();
      unsubscribeClosed?.();
    };
  }, [viewIdsKey]);

  const labelFor = (tabId: string, index: number): string =>
    browserPageLabel(pages[browserViewId(conversationId, tabId)], `Browser ${index + 1}`);
  const pageFor = (tabId: string): (BrowserPage & { fromStorage: boolean }) | undefined =>
    pages[browserViewId(conversationId, tabId)];
  return { labelFor, pageFor };
}

export function useBrowserTabs(conversationId: string) {
  const [state, setState] = useState(() => readBrowserTabsState(conversationId));
  // Reload on a conversation switch during render, so the session's first frame
  // (and the rail's tab fallback) never sees the previous session's tabs.
  const [stateConversationId, setStateConversationId] = useState(conversationId);
  if (stateConversationId !== conversationId) {
    setStateConversationId(conversationId);
    setState(readBrowserTabsState(conversationId));
  }
  // The session on screen, so a late async update for another one only persists.
  const shownConversationRef = useRef(conversationId);
  shownConversationRef.current = conversationId;
  const { labelFor, pageFor } = useBrowserPageLabels(conversationId, state.tabs);
  useEffect(() => {
    // Showing the session again (or a remounted rail) counts as a selection, so a reopen
    // started before it doesn't move the tab shown now.
    noteBrowserSelection(conversationId);
  }, [conversationId]);
  useEffect(() => {
    const listener = (changedConversationId: string, next: BrowserTabsState) => {
      if (changedConversationId === shownConversationRef.current) setState(next);
    };
    browserTabsListeners.add(listener);
    return () => {
      browserTabsListeners.delete(listener);
    };
  }, []);
  useEffect(() => retainOpenTabRequests(), []);

  const update = useCallback(
    (mutate: (current: BrowserTabsState) => BrowserTabsState) => {
      updateBrowserTabs(conversationId, mutate).catch((error: unknown) =>
        console.warn("[browserTabs] couldn't save the tabs:", error),
      );
    },
    [conversationId],
  );

  const select = (selected: string | null) => {
    noteBrowserSelection(conversationId);
    update((current) => ({ ...current, selected }));
  };

  useEffect(() => {
    const selectBrowser = (sourceConversationId: string, tabId: string) => {
      if (sourceConversationId === conversationId) {
        noteBrowserSelection(conversationId);
        setState(openBrowserTab(conversationId, tabId));
      }
    };
    const unsubscribeAction = onBrowserActionRequest((event, sourceConversationId) => {
      if (
        sourceConversationId === conversationId &&
        event.action === "navigate" &&
        !routedByRelay(event)
      ) {
        selectBrowser(sourceConversationId, agentBrowserTabId(conversationId));
      }
    });
    // A routed action the embedded browser runs selects its tab, as any embedded one does.
    const unsubscribeFallback = onEmbeddedFallback((sourceConversationId, action) => {
      if (action === "navigate")
        selectBrowser(sourceConversationId, agentBrowserTabId(conversationId));
    });
    const unsubscribeLink = onInAppLinkOpen(selectBrowser);
    return () => {
      unsubscribeAction();
      unsubscribeFallback();
      unsubscribeLink();
    };
  }, [conversationId]);

  // Re-read when an agent changes this session's tabs (browser_tabs), here or in another window.
  useBrowserTabsChanged(conversationId, () => setState(readBrowserTabsState(conversationId)));

  /** Open and select a tab, loading `url` into its view before the pane mounts; returns its id. */
  const add = (url?: string): string => {
    noteBrowserSelection(conversationId);
    const selected = crypto.randomUUID();
    if (url) {
      void browserTabsBridge()
        ?.browserOpenOrNavigate?.(browserViewId(conversationId, selected), url, undefined, {
          force: true,
        })
        .catch(() => undefined);
    }
    update((current) => ({ tabs: [...current.tabs, selected], selected }));
    return selected;
  };

  /** Reopen a closed tab at `url`; see `openBrowserTabAt`. */
  const reopen = (url: string, options?: { mayShow?: () => boolean }) =>
    openBrowserTabAt(conversationId, url, options);

  /**
   * The page a tab shows. Before the strip has loaded it (just after returning to a
   * session), asks the tab's view, so closing the tab can still remember its page.
   */
  const pageUrl = async (tabId: string): Promise<string | undefined> => {
    const viewId = browserViewId(conversationId, tabId);
    // Stored metadata can be stale if a view opened in this or another window since restoration.
    const cached = pageFor(tabId);
    if (cached?.url && !cached.fromStorage) return cached.url;
    const page = await browserTabsBridge()
      ?.browserHasView?.(viewId)
      .catch(() => undefined);
    if (!page?.exists) return readSavedBrowserPage(viewId)?.url;
    return page.url && page.url !== "about:blank" ? page.url : page.pendingUrl;
  };

  /**
   * Close a tab's view and drop the tab. `beforeClose` runs first, after the close's intent
   * is captured: an agent navigation that arrives while it waits keeps the tab and its view
   * ("kept"). "failed" means the view didn't close.
   */
  const close = async (
    tabId: string,
    { beforeClose }: { beforeClose?: () => Promise<void> } = {},
  ): Promise<BrowserTabCloseResult> => {
    const navigationEpoch = agentNavigationEpoch(conversationId);
    const railClose = startRailClose(conversationId, tabId);
    // A fresh agent navigation supersedes an older close of the reserved agent view.
    const superseded = () =>
      tabId === AGENT_BROWSER_TAB_ID && agentNavigationEpoch(conversationId) !== navigationEpoch;
    if (beforeClose) await beforeClose();
    if (superseded()) return "kept";
    const desktop = (
      window as unknown as {
        omnigentDesktop?: {
          browserClose?: (
            viewId: string,
            reason?: string,
            opts?: { expectedNavs?: { tabId: string; count: number } },
          ) => Promise<{ ok: boolean; superseded?: boolean }>;
        };
      }
    ).omnigentDesktop;
    // Main keeps the page if the tab was navigated since the close began.
    const { expectedNavs } = railClose;
    const viewId = browserViewId(conversationId, tabId);
    const result = await (
      expectedNavs
        ? desktop?.browserClose?.(viewId, undefined, { expectedNavs })
        : desktop?.browserClose?.(viewId)
    )?.catch(() => ({ ok: false }));
    if (result && "superseded" in result && result.superseded) return "kept";
    if (result && !result.ok) return "failed";
    // The view closed, but a navigation since recreated the tab: keep it selected.
    if (superseded()) return "closed";
    update((previous) => {
      // An agent navigated this tab while main closed its page: keep it.
      if (railClose.superseded(previous)) return previous;
      return withoutBrowserTab(previous, tabId);
    });
    return "closed";
  };

  return {
    ...state,
    labelFor,
    urlFor: (tabId: string) => pageFor(tabId)?.url,
    pageUrl,
    add,
    reopen,
    close,
    select,
    viewId: state.selected === null ? null : browserViewId(conversationId, state.selected),
    agentBrowser: state.selected === AGENT_BROWSER_TAB_ID,
  };
}
