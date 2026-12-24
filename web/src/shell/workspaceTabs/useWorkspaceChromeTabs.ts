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

const openingsBySession = new Map<string, Map<TabId, ChromeOpening>>();
const cancelledBySession = new Map<string, Set<string>>();
const pendingClosesBySession = new Map<string, Set<string>>();
const workspaceClosesBySession = new Map<string, Set<string>>();
const sentClosesBySession = new Map<string, Set<string>>();
let queuedLinkOwners = new WeakMap<WorkspaceTabsStore, object>();

function forgetOpening(conversationId: string, tabId: TabId) {
  const openings = openingsBySession.get(conversationId);
  openings?.delete(tabId);
  if (openings?.size === 0) openingsBySession.delete(conversationId);
}

export function resetWorkspaceChromeTabsForTests() {
  openingsBySession.clear();
  cancelledBySession.clear();
  pendingClosesBySession.clear();
  workspaceClosesBySession.clear();
  sentClosesBySession.clear();
  queuedLinkOwners = new WeakMap();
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
  const hostBindings = useMemo(
    () => ({ conversationId, tabs: new Map<TabId, string>() }),
    [conversationId],
  );
  useEffect(() => {
    if (!allowed) return;
    for (const tab of chromeTabs) {
      if (tab.place.kind === "chrome" && tab.place.tab !== undefined) {
        hostBindings.tabs.set(tab.id, tab.place.tab);
      }
    }
  }, [allowed, chromeTabs, hostBindings]);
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
      if (!live.current.allowed || live.current.conversationId !== conversationId) return;
      for (const [tabId, opening] of openingsBySession.get(conversationId) ?? []) {
        if (opening.kind !== "request") continue;
        opening.hostId = report.requests.opened[opening.requestId] ?? opening.hostId;
        if (opening.hostId !== undefined) hostBindings.tabs.set(tabId, opening.hostId);
      }
      if (report.tabControls) {
        const pending = pendingClosesBySession.get(conversationId);
        for (const tabId of pending ?? []) {
          if (
            !report.tabs.some((tab) => tab.id === tabId) ||
            (report.failed?.action === "close_tab" && report.failed.tabId === tabId)
          ) {
            pending?.delete(tabId);
            sentClosesBySession.get(conversationId)?.delete(tabId);
          }
        }
        if (pending?.size === 0) {
          pendingClosesBySession.delete(conversationId);
          sentClosesBySession.delete(conversationId);
        }
      }
      setLegacySession(report.tabControls ? null : conversationId);
      setListedSession(report.tabControls ? conversationId : null);
      applyReport(report);
    },
    [applyReport, conversationId, hostBindings],
  );

  useEffect(() => {
    if (!allowed) {
      setListedSession(null);
      setLegacySession(null);
      return;
    }
    const cancelled = cancelledBySession.get(conversationId);
    cancelledBySession.delete(conversationId);
    for (const key of cancelled ?? []) cancelOpening(key);
    const pending = pendingClosesBySession.get(conversationId);
    if (pending?.size) {
      const sent = sentClosesBySession.get(conversationId) ?? new Set<string>();
      sentClosesBySession.set(conversationId, sent);
      for (const tabId of pending) {
        if (sent.has(tabId)) continue;
        sent.add(tabId);
        closeChrome(tabId);
      }
    }
  }, [allowed, cancelOpening, closeChrome, conversationId]);

  useEffect(() => {
    if (!allowed || chromeTabs.length === 0 || listedSession !== conversationId) return;
    const openings = openingsBySession.get(conversationId);
    if (
      [...(openings?.values() ?? [])].some(
        (opening) => opening.kind === "attach" && opening.provisional,
      )
    )
      return;
    const pending = pendingClosesBySession.get(conversationId);
    const failed = store.reconcileChromeTabs(
      chrome.tabs?.filter((tab) => !pending?.has(tab.id)),
      [...(openings ?? [])].map(([tabId, opening]) => ({
        tabId,
        kind: opening.kind,
        ...(opening.kind !== "attach" ? { hostId: opening.hostId } : {}),
      })),
      chrome.shownTabId,
      workspaceClosesBySession.get(conversationId),
    );
    for (const tabId of failed) {
      forgetOpening(conversationId, tabId);
      toast.error("Couldn't open the Chrome browser tab.");
    }
    for (const tab of store.tabs()) {
      if ("place" in tab && tab.place.kind === "chrome" && tab.place.tab !== undefined) {
        hostBindings.tabs.set(tab.id, tab.place.tab);
        forgetOpening(conversationId, tab.id);
      }
    }
    for (const tabId of openingsBySession.get(conversationId)?.keys() ?? []) {
      if (!store.findTab(tabId)) forgetOpening(conversationId, tabId);
    }
  }, [
    allowed,
    chrome.tabs,
    chrome.shownTabId,
    chromeTabs.length,
    conversationId,
    hostBindings,
    listedSession,
    store,
  ]);

  useEffect(() => {
    const closing = workspaceClosesBySession.get(conversationId);
    for (const hostId of closing ?? []) {
      if (!chromeTabs.some((tab) => tab.place.kind === "chrome" && tab.place.tab === hostId)) {
        closing?.delete(hostId);
      }
    }
    if (closing?.size === 0) workspaceClosesBySession.delete(conversationId);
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
        const opening = openingsBySession.get(conversationId)?.get(selected.id);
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
        const openings = openingsBySession.get(conversationId);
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
      const openings = openingsBySession.get(conversationId) ?? new Map<TabId, ChromeOpening>();
      const joined = [...openings].find(
        ([, existing]) => existing.kind === "request" && existing.key === opening.key,
      );
      if (joined) {
        store.removeChromeTab(tabId);
        store.select(joined[0]);
      } else {
        openings.set(tabId, { kind: "request", ...opening });
        openingsBySession.set(conversationId, openings);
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

  // A pending tab without an in-memory request must ask the host again after reload.
  useEffect(() => {
    if (!allowed) return;
    for (const tab of chromeTabs) {
      if (
        tab.place.kind === "chrome" &&
        tab.place.tab === undefined &&
        !openingsBySession.get(conversationId)?.has(tab.id)
      ) {
        requestTab(tab.id, tab.place.url, true);
      }
    }
  }, [allowed, chromeTabs, conversationId, requestTab, store]);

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
        store.removeChromeTab(tabId);
        onFailure?.();
        return;
      }
      const tab = store.findTab(tabId);
      if (tab?.place.kind !== "chrome") {
        onFailure?.();
        return;
      }
      if (tab.place.tab === undefined) {
        const openings = openingsBySession.get(conversationId) ?? new Map<TabId, ChromeOpening>();
        const intent = openings.get(tabId);
        const alreadyOpen = store
          .tabs()
          .some((other) => other.id !== tabId && "place" in other && other.place.kind === "chrome");
        if (alreadyOpen && (!intent || intent.kind === "attach")) {
          forgetOpening(conversationId, tabId);
          requestTab(tabId, undefined, false, true);
        } else if (!intent || intent.kind === "attach") {
          openings.set(tabId, { kind: "attach" });
          openingsBySession.set(conversationId, openings);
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
        const openings = openingsBySession.get(conversationId) ?? new Map<TabId, ChromeOpening>();
        openings.set(launchedId, { kind: "attach", provisional: true });
        openingsBySession.set(conversationId, openings);
      }
      const fail = () => {
        const intent =
          launchedId === null ? undefined : openingsBySession.get(conversationId)?.get(launchedId);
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
    const bindings = hostBindings.tabs;
    const originalPlace = tab.place;
    return async () => {
      const current = store.findTab(tab.id)?.place;
      const opening = openingsBySession.get(conversationId)?.get(tab.id);
      const hostId =
        (current?.kind === "chrome" ? current.tab : undefined) ??
        bindings.get(tab.id) ??
        originalPlace.tab;
      bindings.delete(tab.id);
      forgetOpening(conversationId, tab.id);
      if (!live.current.allowed || live.current.conversationId !== conversationId) {
        if (hostId !== undefined) {
          const pending = pendingClosesBySession.get(conversationId) ?? new Set<string>();
          pending.add(hostId);
          pendingClosesBySession.set(conversationId, pending);
          const saved = readSessionWorkspaceState(conversationId);
          writeSessionWorkspaceState(conversationId, {
            closingChromeBrowserTabs: [...(saved.closingChromeBrowserTabs ?? []), hostId],
          });
        } else if (opening?.kind === "request") {
          const cancelled = cancelledBySession.get(conversationId) ?? new Set<string>();
          cancelled.add(opening.key);
          cancelledBySession.set(conversationId, cancelled);
        }
        return true;
      }
      if (hostId !== undefined) {
        if (current?.kind === "chrome") {
          const closing = workspaceClosesBySession.get(conversationId) ?? new Set<string>();
          closing.add(hostId);
          workspaceClosesBySession.set(conversationId, closing);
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
        const queued = {};
        if (url !== null) {
          queuedLinkOwners.set(store, queued);
          queueChromeBrowserLink(conversationId, url);
        }
        openRef.current(undefined, () => {
          if (url !== null && queuedLinkOwners.get(store) === queued) {
            queuedLinkOwners.delete(store);
            takeChromeBrowserLink(conversationId);
          }
        });
        return true;
      }
      if (!store.select(tab.id)) return false;
      if (url !== null) {
        queuedLinkOwners.set(store, {});
        queueChromeBrowserLink(conversationId, url);
      }
      live.current.onReveal?.();
      return true;
    });
  }, [conversationId, store, takesLinks]);

  const selectedIntent = selected
    ? openingsBySession.get(conversationId)?.get(selected.id)
    : undefined;
  const attachCanShow =
    selectedIntent?.kind === "attach" &&
    !selectedIntent.provisional &&
    !chromeTabs.some((tab) => tab.id !== selected?.id);
  const waitingForTab =
    selected?.place.kind === "chrome" &&
    (selected.place.tab === undefined
      ? !attachCanShow
      : legacySession !== conversationId && chrome.shownTabId !== selected.place.tab);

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
