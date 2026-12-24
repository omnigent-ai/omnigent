import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { toast } from "sonner";

import {
  useChromeBrowserTab,
  type ChromeNewTabResult,
} from "@/components/ChromeBrowserPane/useChromeBrowserTab";
import {
  isChromeBrowserDrawing,
  useChromeBrowserDrawing,
} from "@/components/ChromeBrowserPane/chromeBrowserDrawing";
import { navigableStartUrl } from "@/components/ChromeBrowserPane/chromeBrowserProtocol";
import type { ChromeBrowserTabsReport } from "@/lib/chromeBrowserCommands";
import { readSessionWorkspaceState, writeSessionWorkspaceState } from "@/lib/sessionWorkspaceState";
import {
  queueChromeBrowserLink,
  registerChromeBrowserLinkHandler,
  takeChromeBrowserLink,
} from "@/lib/chromeBrowserLinks";

import type { TabId } from "./workspacePlace";
import type { WorkspaceTab } from "./workspaceTab";
import type { WorkspaceTabsStore } from "./workspaceTabsStore";

type ChromeOpening =
  | { kind: "attach"; provisional?: true }
  | { kind: "request"; key: string; requestId: string; hostId?: string }
  | { kind: "lost"; hostId?: string };

interface SessionChromeState {
  intents: Map<TabId, ChromeOpening>;
  cancelledOpenings: Set<string>;
  pendingCloses: Set<string>;
  workspaceCloses: Set<string>;
  sentCloses: Set<string>;
  hostBindings: Map<TabId, { hostId?: string }>;
  queuedLinkOwner?: object;
}

const sessions = new Map<string, SessionChromeState>();

function sessionState(conversationId: string): SessionChromeState {
  let state = sessions.get(conversationId);
  if (!state) {
    state = {
      intents: new Map(),
      cancelledOpenings: new Set(),
      pendingCloses: new Set(),
      workspaceCloses: new Set(),
      sentCloses: new Set(),
      hostBindings: new Map(),
    };
    sessions.set(conversationId, state);
  }
  return state;
}

function pruneSession(state: SessionChromeState, store: WorkspaceTabsStore) {
  for (const [tabId, opening] of state.intents) {
    const tab = store.findTab(tabId);
    if (tab?.place.kind !== "chrome") {
      if (opening.kind === "request") state.cancelledOpenings.add(opening.key);
      state.intents.delete(tabId);
    } else if (tab.place.tab !== undefined) {
      state.intents.delete(tabId);
    }
  }
  for (const [tabId, binding] of state.hostBindings) {
    const tab = store.findTab(tabId);
    if (tab?.place.kind !== "chrome") state.hostBindings.delete(tabId);
    else if (tab.place.tab !== undefined) binding.hostId = tab.place.tab;
  }
}

function cancelQueuedOpenings(state: SessionChromeState, cancelOpening: (key: string) => void) {
  for (const key of state.cancelledOpenings) cancelOpening(key);
  state.cancelledOpenings.clear();
}

function forgetOpening(conversationId: string, tabId: TabId) {
  sessions.get(conversationId)?.intents.delete(tabId);
}

export function resetWorkspaceChromeTabsForTests() {
  sessions.clear();
}

interface ChromeWorkspaceOptions {
  conversationId: string;
  store: WorkspaceTabsStore;
  tabs: readonly WorkspaceTab[];
  selectedTabId: TabId | null;
  allowed: boolean;
  takesLinks: boolean;
  onReveal?: () => void;
}

/** Keeps workspace tabs aligned with the one Chrome connection for this session. */
export function useWorkspaceChromeTabs({
  conversationId,
  store,
  tabs,
  selectedTabId,
  allowed,
  takesLinks,
  onReveal,
}: ChromeWorkspaceOptions) {
  const chrome = useChromeBrowserTab(allowed ? conversationId : "");
  const {
    applyReport,
    cancelOpening,
    close: closeChrome,
    openTab,
    select,
    selectOpening,
    setOpen,
    selectedTabId: selectedHostTabId,
  } = chrome;
  const drawing = useChromeBrowserDrawing(allowed ? conversationId : null);
  const [listedSession, setListedSession] = useState<string | null>(null);
  const [legacySession, setLegacySession] = useState<string | null>(null);
  const [focusTab, setFocusTab] = useState<TabId | null>(null);
  const live = useRef({ allowed, drawing, onReveal, conversationId });
  live.current = { allowed, drawing, onReveal, conversationId };
  const chromeTabs = useMemo(() => tabs.filter((tab) => tab.place.kind === "chrome"), [tabs]);
  const requestRestored = useRef<(tabId: TabId, url?: string) => void>(() => {});
  const selected = chromeTabs.find((tab) => tab.id === selectedTabId);
  const lastSelection = useRef<{ workspace: TabId | null; host: string | undefined }>({
    workspace: null,
    host: undefined,
  });

  useEffect(() => {
    setListedSession(null);
    setLegacySession(null);
    setFocusTab(null);
  }, [conversationId]);

  useEffect(() => {
    if (!allowed) return;
    return store.holdSelection(({ tabId, place }) => {
      if (place.kind !== "chrome" || !isChromeBrowserDrawing(conversationId)) return false;
      const current = store.selectedTab();
      return (
        current?.place.kind !== "chrome" || current.id !== tabId || current.place.tab !== place.tab
      );
    });
  }, [allowed, conversationId, store]);

  const onTabsChange = useCallback(
    (report: ChromeBrowserTabsReport) => {
      const existing = sessions.get(conversationId);
      if (existing) pruneSession(existing, store);
      if (!live.current.allowed || live.current.conversationId !== conversationId) return;
      const state = existing ?? sessionState(conversationId);
      cancelQueuedOpenings(state, cancelOpening);
      for (const [tabId, opening] of state.intents) {
        if (opening.kind !== "request") continue;
        opening.hostId = report.requests.opened[opening.requestId] ?? opening.hostId;
        const binding = state.hostBindings.get(tabId);
        if (binding && opening.hostId !== undefined) binding.hostId = opening.hostId;
      }
      if (report.tabControls) {
        for (const tabId of state.pendingCloses) {
          if (
            !report.tabs.some((tab) => tab.id === tabId) ||
            (report.failed?.action === "close_tab" && report.failed.tabId === tabId)
          ) {
            state.pendingCloses.delete(tabId);
            state.sentCloses.delete(tabId);
          }
        }
      }
      const restored = store
        .tabs()
        .filter(
          (tab): tab is WorkspaceTab =>
            "place" in tab &&
            tab.place.kind === "chrome" &&
            tab.place.tab === undefined &&
            !state.intents.has(tab.id),
        );
      if (!report.tabControls) {
        const attached = restored.find((tab) => tab.id === store.selectedTabId()) ?? restored[0];
        if (attached) state.intents.set(attached.id, { kind: "attach" });
      }
      setLegacySession(report.tabControls ? null : conversationId);
      setListedSession(report.tabControls ? conversationId : null);
      applyReport(report);
      if (report.tabControls) {
        for (const tab of restored) {
          if (tab.place.kind === "chrome") requestRestored.current(tab.id, tab.place.url);
        }
      }
    },
    [applyReport, cancelOpening, conversationId, store],
  );

  useEffect(() => {
    if (!allowed) {
      setListedSession(null);
      setLegacySession(null);
      return;
    }
    const state = sessions.get(conversationId);
    if (!state) return;
    cancelQueuedOpenings(state, cancelOpening);
    for (const tabId of state.pendingCloses) {
      if (state.sentCloses.has(tabId)) continue;
      state.sentCloses.add(tabId);
      closeChrome(tabId);
    }
  }, [allowed, cancelOpening, closeChrome, conversationId]);

  useEffect(() => {
    const state = sessions.get(conversationId);
    if (state) pruneSession(state, store);
    if (!allowed || !state) return;
    cancelQueuedOpenings(state, cancelOpening);
    if (chromeTabs.length === 0 || listedSession !== conversationId) return;
    if (
      [...state.intents.values()].some(
        (opening) => opening.kind === "attach" && opening.provisional,
      )
    )
      return;
    const failed = store.reconcileChromeTabs(
      chrome.tabs?.filter((tab) => !state.pendingCloses.has(tab.id)),
      [...state.intents].map(([tabId, opening]) => ({
        tabId,
        kind: opening.kind,
        ...(opening.kind !== "attach" ? { hostId: opening.hostId } : {}),
      })),
      chrome.shownTabId,
      state.workspaceCloses,
    );
    for (const tabId of failed) {
      state.intents.delete(tabId);
      toast.error("Couldn't open the Chrome browser tab.");
    }
    for (const tab of store.tabs()) {
      if ("place" in tab && tab.place.kind === "chrome" && tab.place.tab !== undefined) {
        const binding = state.hostBindings.get(tab.id);
        if (binding) binding.hostId = tab.place.tab;
        state.intents.delete(tab.id);
      }
    }
  }, [
    allowed,
    cancelOpening,
    chrome.tabs,
    chrome.shownTabId,
    chromeTabs,
    conversationId,
    listedSession,
    store,
  ]);

  useEffect(() => {
    const closing = sessions.get(conversationId)?.workspaceCloses;
    for (const hostId of closing ?? []) {
      if (!chromeTabs.some((tab) => tab.place.kind === "chrome" && tab.place.tab === hostId)) {
        closing?.delete(hostId);
      }
    }
  }, [chromeTabs, conversationId]);

  useEffect(() => {
    if (!allowed || selected?.place.kind !== "chrome") {
      lastSelection.current = { workspace: null, host: undefined };
      return;
    }
    const host = selected.place.tab;
    const changed =
      lastSelection.current.workspace !== selected.id || lastSelection.current.host !== host;
    lastSelection.current = { workspace: selected.id, host };
    if (changed) {
      setOpen(true);
      if (host !== undefined) select(host);
      else {
        const opening = sessions.get(conversationId)?.intents.get(selected.id);
        if (opening?.kind === "request") selectOpening(opening.key);
      }
      return;
    }
    if (listedSession !== conversationId || host === undefined || selectedHostTabId === host)
      return;
    const shown = chromeTabs.find(
      (tab) => tab.place.kind === "chrome" && tab.place.tab === selectedHostTabId,
    );
    if (shown) store.select(shown.id);
  }, [
    allowed,
    select,
    selectOpening,
    setOpen,
    selectedHostTabId,
    chromeTabs,
    conversationId,
    listedSession,
    selected,
    store,
  ]);

  useEffect(() => {
    if (focusTab !== null && selectedTabId !== focusTab) setFocusTab(null);
  }, [focusTab, selectedTabId]);

  const requestTab = useCallback(
    (tabId: TabId, url?: string, distinct = false, focus = false) => {
      const startUrl = url ? (navigableStartUrl(url) ?? undefined) : undefined;
      let initialized = false;
      let earlyResult: ChromeNewTabResult | undefined;
      const settle = (result: ChromeNewTabResult) => {
        if (!initialized) {
          earlyResult = result;
          return;
        }
        if (result.ok || result.reason === "cancelled") return;
        const openings = sessions.get(conversationId)?.intents;
        const intent = openings?.get(tabId);
        if (result.lost && intent?.kind === "request") {
          openings?.set(tabId, { kind: "lost", hostId: intent.hostId });
          return;
        }
        forgetOpening(conversationId, tabId);
        if (!store.findTab(tabId)) return;
        store.removeChromeTab(tabId, true);
        toast.error("Couldn't open the Chrome browser tab.");
      };
      const opening = openTab({ url: startUrl, distinct }, settle);
      const openings = sessionState(conversationId).intents;
      const joined = [...openings].find(
        ([, existing]) => existing.kind === "request" && existing.key === opening.key,
      );
      if (joined) {
        store.removeChromeTab(tabId);
        store.select(joined[0]);
      } else {
        openings.set(tabId, { kind: "request", ...opening });
      }
      initialized = true;
      if (earlyResult) settle(earlyResult);
      const focusedTabId = joined?.[0] ?? tabId;
      if (focus && startUrl === undefined && store.selectedTabId() === focusedTabId) {
        setFocusTab(focusedTabId);
      }
    },
    [conversationId, openTab, store],
  );

  requestRestored.current = (tabId, url) => requestTab(tabId, url, true);

  const open = (fromNewTab?: TabId, onFailure?: () => void) => {
    if (!allowed || drawing) {
      onFailure?.();
      return;
    }
    const finish = (tabId: TabId | null) => {
      if (tabId === null) {
        onFailure?.();
        return;
      }
      if (!live.current.allowed || live.current.conversationId !== conversationId) {
        forgetOpening(conversationId, tabId);
        store.removeChromeTab(tabId);
        onFailure?.();
        return;
      }
      const tab = store.findTab(tabId);
      if (tab?.place.kind !== "chrome") {
        forgetOpening(conversationId, tabId);
        onFailure?.();
        return;
      }
      if (tab.place.tab === undefined) {
        const openings = sessionState(conversationId).intents;
        const intent = openings.get(tabId);
        const alreadyOpen = store
          .tabs()
          .some((other) => other.id !== tabId && "place" in other && other.place.kind === "chrome");
        if (alreadyOpen && (!intent || intent.kind === "attach")) {
          forgetOpening(conversationId, tabId);
          requestTab(tabId, undefined, false, true);
        } else if (!intent || intent.kind === "attach") {
          openings.set(tabId, { kind: "attach" });
          chrome.setOpen(true);
          setFocusTab(tabId);
        }
      }
      onReveal?.();
    };
    if (fromNewTab !== undefined) {
      finish(store.fillNewTab(fromNewTab, { kind: "chrome" }));
    } else {
      const before = new Set(store.tabs().map((tab) => tab.id));
      const opening = store.open(
        { place: { kind: "chrome" } },
        { opener: "user", disposition: "new" },
      );
      const launchedTab = store.selectedTab();
      const launchedId =
        launchedTab?.place.kind === "chrome" && !before.has(launchedTab.id) ? launchedTab.id : null;
      if (launchedId !== null) {
        sessionState(conversationId).intents.set(launchedId, { kind: "attach", provisional: true });
      }
      const fail = () => {
        const intent =
          launchedId === null ? undefined : sessions.get(conversationId)?.intents.get(launchedId);
        if (launchedId !== null && intent?.kind === "attach" && intent.provisional) {
          forgetOpening(conversationId, launchedId);
          store.removeChromeTab(launchedId);
        }
        onFailure?.();
      };
      void opening
        .then((result) => {
          if (result.ok) finish(result.tabId);
          else {
            fail();
            if ("reason" in result) toast.error(result.reason);
          }
        })
        .catch(() => {
          fail();
          toast.error("Couldn't open the Chrome browser tab.");
        });
    }
  };
  const openRef = useRef(open);
  openRef.current = open;

  const reopen = (tabId: TabId) => {
    const tab = store.findTab(tabId);
    if (!allowed || tab?.place.kind !== "chrome") return;
    requestTab(tabId, tab.place.url, false, true);
  };

  const release = (tab: WorkspaceTab) => {
    if (tab.place.kind !== "chrome") return undefined;
    const state = sessionState(conversationId);
    const initialOpening = state.intents.get(tab.id);
    const initialPlace = store.findTab(tab.id)?.place;
    const binding = state.hostBindings.get(tab.id) ?? {
      hostId:
        tab.place.tab ?? (initialOpening?.kind === "request" ? initialOpening.hostId : undefined),
    };
    if (initialPlace?.kind === "chrome" && initialPlace.tab !== undefined) {
      binding.hostId = initialPlace.tab;
    }
    state.hostBindings.set(tab.id, binding);
    return async () => {
      const current = store.findTab(tab.id)?.place;
      const opening = state.intents.get(tab.id);
      const hostId = (current?.kind === "chrome" ? current.tab : undefined) ?? binding.hostId;
      state.hostBindings.delete(tab.id);
      state.intents.delete(tab.id);
      if (!live.current.allowed || live.current.conversationId !== conversationId) {
        if (hostId !== undefined) {
          state.pendingCloses.add(hostId);
          const saved = readSessionWorkspaceState(conversationId);
          writeSessionWorkspaceState(conversationId, {
            closingChromeBrowserTabs: [...(saved.closingChromeBrowserTabs ?? []), hostId],
          });
        } else if (opening?.kind === "request") {
          state.cancelledOpenings.add(opening.key);
        }
        return true;
      }
      if (hostId !== undefined) {
        if (current?.kind === "chrome") {
          state.workspaceCloses.add(hostId);
        }
        closeChrome(hostId, { whileShown: tab.id === store.selectedTabId() });
      } else if (opening?.kind === "request") {
        cancelOpening(opening.key);
      } else if (
        !store
          .tabs()
          .some((other) => other.id !== tab.id && "place" in other && other.place.kind === "chrome")
      ) {
        chrome.setOpen(false);
      }
      return true;
    };
  };

  useEffect(() => {
    if (!takesLinks) return;
    return registerChromeBrowserLinkHandler(conversationId, (url) => {
      if (!live.current.allowed || live.current.drawing) return false;
      const candidates = store
        .tabs()
        .filter((tab): tab is WorkspaceTab => "place" in tab && tab.place.kind === "chrome");
      const tab =
        candidates.find((candidate) => candidate.id === store.selectedTabId()) ?? candidates[0];
      if (!tab) {
        const state = sessionState(conversationId);
        const queued = {};
        if (url !== null) {
          state.queuedLinkOwner = queued;
          queueChromeBrowserLink(conversationId, url);
        }
        openRef.current(undefined, () => {
          if (url !== null && sessions.get(conversationId)?.queuedLinkOwner === queued) {
            delete state.queuedLinkOwner;
            takeChromeBrowserLink(conversationId);
          }
        });
        return true;
      }
      if (!store.select(tab.id)) return false;
      if (url !== null) {
        sessionState(conversationId).queuedLinkOwner = {};
        queueChromeBrowserLink(conversationId, url);
      }
      live.current.onReveal?.();
      return true;
    });
  }, [conversationId, store, takesLinks]);

  const selectedIntent = selected
    ? sessions.get(conversationId)?.intents.get(selected.id)
    : undefined;
  const attachCanShow =
    selectedIntent?.kind === "attach" &&
    !selectedIntent.provisional &&
    !chromeTabs.some((tab) => tab.id !== selected?.id);
  // An older host shows one page for every Chrome tab, so none waits for its own.
  const waitingForTab =
    selected?.place.kind === "chrome" &&
    legacySession !== conversationId &&
    (selected.place.tab === undefined ? !attachCanShow : chrome.shownTabId !== selected.place.tab);

  return {
    chrome,
    drawing,
    selected,
    waitingForTab,
    focusAddress: selected?.id === focusTab,
    clearFocus: () => setFocusTab(null),
    onTabsChange,
    open,
    reopen,
    release,
  };
}
