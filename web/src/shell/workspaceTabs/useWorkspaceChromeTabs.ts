import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { toast } from "sonner";

import { useChromeBrowserTab } from "@/components/ChromeBrowserPane/useChromeBrowserTab";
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

interface ChromeOpening {
  key: string;
  requestId: string;
  hostId?: string;
}

const openingsBySession = new Map<string, Map<TabId, ChromeOpening>>();
const cancelledBySession = new Map<string, Set<string>>();
const pendingClosesBySession = new Map<string, Set<string>>();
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
  const [focusTab, setFocusTab] = useState<TabId | null>(null);
  const live = useRef({ allowed, drawing, onReveal, conversationId });
  live.current = { allowed, drawing, onReveal, conversationId };
  const chromeTabs = useMemo(() => tabs.filter((tab) => tab.place.kind === "chrome"), [tabs]);
  const hostBindings = useRef({ conversationId, tabs: new Map<TabId, string>() });
  if (hostBindings.current.conversationId !== conversationId) {
    hostBindings.current = { conversationId, tabs: new Map() };
  }
  if (allowed) {
    for (const tab of chromeTabs) {
      if (tab.place.kind === "chrome" && tab.place.tab !== undefined) {
        hostBindings.current.tabs.set(tab.id, tab.place.tab);
      }
    }
  }
  const selected = chromeTabs.find((tab) => tab.id === selectedTabId);
  const lastSelection = useRef<{ workspace: TabId | null; host: string | undefined }>({
    workspace: null,
    host: undefined,
  });

  useEffect(() => {
    setListedSession(null);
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
        opening.hostId = report.requests.opened[opening.requestId] ?? opening.hostId;
        if (opening.hostId !== undefined) hostBindings.current.tabs.set(tabId, opening.hostId);
      }
      if (report.tabControls) {
        const pending = pendingClosesBySession.get(conversationId);
        for (const tabId of pending ?? []) {
          if (
            !report.tabs.some((tab) => tab.id === tabId) ||
            (report.failed?.action === "close_tab" && report.failed.tabId === tabId)
          ) {
            pending?.delete(tabId);
          }
        }
        if (pending?.size === 0) pendingClosesBySession.delete(conversationId);
      }
      setListedSession(report.tabControls ? conversationId : null);
      applyReport(report);
    },
    [applyReport, conversationId],
  );

  useEffect(() => {
    if (!allowed) {
      setListedSession(null);
      return;
    }
    const cancelled = cancelledBySession.get(conversationId);
    cancelledBySession.delete(conversationId);
    for (const key of cancelled ?? []) cancelOpening(key);
    for (const tabId of pendingClosesBySession.get(conversationId) ?? []) closeChrome(tabId);
  }, [allowed, cancelOpening, closeChrome, conversationId]);

  useEffect(() => {
    if (!allowed || chromeTabs.length === 0 || listedSession !== conversationId) return;
    const pending = pendingClosesBySession.get(conversationId);
    store.reconcileChromeTabs(
      chrome.tabs?.filter((tab) => !pending?.has(tab.id)),
      [...(openingsBySession.get(conversationId) ?? [])].map(([tabId, opening]) => ({
        tabId,
        hostId: opening.hostId,
      })),
    );
    for (const tab of store.tabs()) {
      if ("place" in tab && tab.place.kind === "chrome" && tab.place.tab !== undefined) {
        hostBindings.current.tabs.set(tab.id, tab.place.tab);
        forgetOpening(conversationId, tab.id);
      }
    }
  }, [allowed, chrome.tabs, chromeTabs.length, conversationId, listedSession, store]);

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
        if (opening !== undefined) selectOpening(opening.key);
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

  const requestTab = useCallback(
    (tabId: TabId, url?: string) => {
      const startUrl = url ? (navigableStartUrl(url) ?? undefined) : undefined;
      const opening = openTab({ url: startUrl }, (result) => {
        if (result.ok || result.reason === "cancelled") return;
        forgetOpening(conversationId, tabId);
        if (!store.findTab(tabId)) return;
        store.removeChromeTab(tabId, true);
        toast.error("Couldn't open the Chrome browser tab.");
      });
      const openings = openingsBySession.get(conversationId) ?? new Map<TabId, ChromeOpening>();
      const joined = [...openings].find(([, existing]) => existing.key === opening.key);
      if (joined) {
        store.removeChromeTab(tabId);
        store.select(joined[0]);
      } else {
        openings.set(tabId, opening);
        openingsBySession.set(conversationId, openings);
      }
    },
    [conversationId, openTab, store],
  );

  // A reopen while Chrome is unavailable waits for the flag and ownership to return.
  useEffect(() => {
    if (!allowed) return;
    for (const tab of chromeTabs) {
      if (
        tab.place.kind === "chrome" &&
        tab.place.tab === undefined &&
        tab.place.url !== undefined &&
        !openingsBySession.get(conversationId)?.has(tab.id)
      ) {
        requestTab(tab.id, tab.place.url);
      }
    }
  }, [allowed, chromeTabs, conversationId, requestTab]);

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
      const alreadyOpen = store
        .tabs()
        .some((tab) => tab.id !== tabId && "place" in tab && tab.place.kind === "chrome");
      if (alreadyOpen) requestTab(tabId);
      else {
        chrome.setOpen(true);
        setFocusTab(tabId);
      }
      onReveal?.();
    };
    if (fromNewTab !== undefined) {
      finish(store.fillNewTab(fromNewTab, { kind: "chrome" }));
    } else {
      void store
        .open({ place: { kind: "chrome" } }, { opener: "user", disposition: "new" })
        .then((result) => {
          if (result.ok) finish(result.tabId);
          else {
            onFailure?.();
            if ("reason" in result) toast.error(result.reason);
          }
        })
        .catch(() => {
          onFailure?.();
          toast.error("Couldn't open the Chrome browser tab.");
        });
    }
  };
  const openRef = useRef(open);
  openRef.current = open;

  const reopen = (tabId: TabId) => {
    const tab = store.findTab(tabId);
    if (!allowed || tab?.place.kind !== "chrome") return;
    requestTab(tabId, tab.place.url);
  };

  const release = (tab: WorkspaceTab) => {
    if (tab.place.kind !== "chrome") return undefined;
    const bindings = hostBindings.current.tabs;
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
        } else if (opening) {
          const cancelled = cancelledBySession.get(conversationId) ?? new Set<string>();
          cancelled.add(opening.key);
          cancelledBySession.set(conversationId, cancelled);
        }
        return true;
      }
      if (hostId !== undefined) {
        closeChrome(hostId, { whileShown: tab.id === store.selectedTabId() });
      } else if (opening !== undefined) {
        cancelOpening(opening.key);
      } else {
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

  return {
    chrome,
    drawing,
    selected,
    focusAddress: selected?.id === focusTab,
    clearFocus: () => setFocusTab(null),
    onTabsChange,
    open,
    reopen,
    release,
  };
}
