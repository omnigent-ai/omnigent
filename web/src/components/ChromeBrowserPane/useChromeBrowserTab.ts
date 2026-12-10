import { useCallback, useRef, useState } from "react";
import {
  type ChromeBrowserTabsReport,
  queueChromeBrowserNewTab,
  wakeChromeBrowserPane,
} from "@/lib/chromeBrowserCommands";
import {
  isPersistableBrowserUrl,
  readSessionWorkspaceState,
  writeSessionWorkspaceState,
} from "@/lib/sessionWorkspaceState";
import type { ChromeBrowserTab } from "./chromeBrowserProtocol";

export const CHROME_BROWSER_LABEL = "Chrome browser";

/** A new tab asked of the host that hasn't opened yet; the rail shows it meanwhile. */
export interface OpeningChromeTab {
  key: string;
  /** A restored tab's last title; empty for a new one. */
  title: string;
  /** Shown once it opens, rather than the tab the host shows by then. */
  show: boolean;
  /** Taken off the rail before it opened; it closes once it does. */
  cancelled: boolean;
  /** A blank tab, which a further request for a blank tab joins. */
  blank: boolean;
  /** Sent to the host, on a connection that may since have gone. */
  sent: boolean;
}

/** How a requested new tab ended. */
export type ChromeNewTabResult =
  { ok: true } | { ok: false; reason: "failed" | "unsupported" | "cancelled" };

interface RailState {
  conversationId: string;
  open: boolean;
  /** Undefined until a host that opens and closes tabs lists them. */
  tabs?: ChromeBrowserTab[];
  /** The tab the host shows. */
  shown: string | null;
  /** The tab the user picked, until the host shows it or can't. */
  pick: string | null;
  /** Tabs closed here whose close the host hasn't carried out. */
  closing: string[];
  opening: OpeningChromeTab[];
}

function readRailState(conversationId: string): RailState {
  const saved = readSessionWorkspaceState(conversationId);
  return {
    conversationId,
    open: saved.chromeBrowserOpen === true,
    tabs: saved.chromeBrowserTabs,
    shown: saved.shownChromeBrowserTab ?? null,
    pick: null,
    closing: saved.closingChromeBrowserTabs ?? [],
    opening: [],
  };
}

/**
 * *reported* in the rail's order: Chrome lists tabs in its own order, which changes between
 * connections, so tabs keep their place and new ones go at the end.
 */
function inRailOrder(
  previous: ChromeBrowserTab[] | undefined,
  reported: ChromeBrowserTab[],
): ChromeBrowserTab[] {
  const place = new Map((previous ?? []).map((tab, index) => [tab.id, index]));
  const known = reported.filter((tab) => place.has(tab.id));
  known.sort((a, b) => (place.get(a.id) ?? 0) - (place.get(b.id) ?? 0));
  return [...known, ...reported.filter((tab) => !place.has(tab.id))];
}

function sameRail(a: RailState, b: RailState): boolean {
  return JSON.stringify(a) === JSON.stringify(b);
}

let lastOpeningKey = 0;

/**
 * A session's Chrome browser in the workspace rail, remembered per session: whether it is
 * open and, once the host lists them, its Chrome tabs, each shown as a rail tab.
 */
export function useChromeBrowserTab(conversationId: string) {
  const [state, setState] = useState(() => readRailState(conversationId));
  // Reload on a session switch during render, so its first frame never shows the last one's tab.
  let current = state;
  if (state.conversationId !== conversationId) {
    current = readRailState(conversationId);
    setState(current);
  }
  // Commands in one event, such as Close all tabs, each build on the one before.
  const latestRef = useRef(current);
  if (latestRef.current.conversationId !== conversationId) latestRef.current = current;
  // Who waits on each requested new tab, by opening key.
  const waitersRef = useRef(new Map<string, ((result: ChromeNewTabResult) => void)[]>());

  const update = useCallback(
    (change: (previous: RailState) => RailState) => {
      const previous =
        latestRef.current.conversationId === conversationId
          ? latestRef.current
          : readRailState(conversationId);
      const next = change(previous);
      if (next === previous || sameRail(next, previous)) return;
      latestRef.current = next;
      writeSessionWorkspaceState(conversationId, {
        chromeBrowserOpen: next.open,
        chromeBrowserTabs: next.tabs,
        shownChromeBrowserTab: next.shown,
        closingChromeBrowserTabs: next.closing,
      });
      setState(next);
    },
    [conversationId],
  );

  const settle = useCallback((results: [string, ChromeNewTabResult][]) => {
    for (const [key, result] of results) {
      const waiters = waitersRef.current.get(key) ?? [];
      waitersRef.current.delete(key);
      for (const waiter of waiters) waiter(result);
    }
  }, []);

  const setOpen = useCallback(
    (open: boolean) => update((previous) => ({ ...previous, open })),
    [update],
  );
  const select = useCallback(
    (id: string) =>
      update((previous) => ({
        ...previous,
        pick: id,
        opening: previous.opening.map((tab) => ({ ...tab, show: false })),
      })),
    [update],
  );
  /** Show a new tab still opening, as soon as the host opens it. */
  const selectOpening = useCallback(
    (key: string) =>
      update((previous) => ({
        ...previous,
        pick: null,
        opening: previous.opening.map((tab) => ({ ...tab, show: tab.key === key })),
      })),
    [update],
  );
  /** The pane sent the oldest new tab not sent yet. */
  const markNewTabSent = useCallback(
    () =>
      update((previous) => {
        const index = previous.opening.findIndex((tab) => !tab.sent);
        if (index === -1) return previous;
        const opening = [...previous.opening];
        opening[index] = { ...opening[index], sent: true };
        return { ...previous, opening };
      }),
    [update],
  );

  /**
   * Ask the host for a tab, blank or at *url*, shown once it opens. A blank one joins a
   * blank one still opening, so repeated requests while the host is away open one tab.
   */
  const openTab = useCallback(
    (
      options: { url?: string; title?: string } = {},
      onResult?: (result: ChromeNewTabResult) => void,
    ) => {
      let key = "";
      let queued = false;
      update((previous) => {
        const joined =
          options.url === undefined && previous.opening.find((tab) => tab.blank && !tab.cancelled);
        key = joined ? joined.key : `opening-${++lastOpeningKey}`;
        queued = !joined;
        const opening = previous.opening.map((tab) => ({ ...tab, show: tab.key === key }));
        return {
          ...previous,
          open: true,
          pick: null,
          opening: joined
            ? opening
            : [
                ...opening,
                {
                  key,
                  title: options.title ?? "",
                  show: true,
                  cancelled: false,
                  blank: options.url === undefined,
                  sent: false,
                },
              ],
        };
      });
      if (onResult) waitersRef.current.set(key, [...(waitersRef.current.get(key) ?? []), onResult]);
      if (queued) queueChromeBrowserNewTab(conversationId, options.url);
    },
    [conversationId, update],
  );

  /**
   * Take a tab off the rail until the host reports it gone. The tab before it, else after it,
   * is shown next, as Browser pages do; closing the last closes the Chrome browser.
   */
  const close = useCallback(
    (id: string) => {
      update((previous) => {
        const listed = (previous.tabs ?? []).filter((tab) => !previous.closing.includes(tab.id));
        const index = listed.findIndex((tab) => tab.id === id);
        if (index === -1) return previous;
        let pick = previous.pick === id ? null : previous.pick;
        if (highlightedTabId(previous) === id) {
          pick = (listed[index - 1] ?? listed[index + 1])?.id ?? null;
        }
        const stillOpening = previous.opening.some((tab) => !tab.cancelled);
        return {
          ...previous,
          open: previous.open && (listed.length > 1 || stillOpening),
          pick,
          closing: [...previous.closing, id],
        };
      });
      // Recorded first, so a live pane reads the close from the session's state.
      wakeChromeBrowserPane(conversationId);
    },
    [conversationId, update],
  );

  /** Take a tab still opening off the rail; it closes once the host opens it. */
  const cancelOpening = useCallback(
    (key: string) => {
      update((previous) => {
        const opening = previous.opening.map((tab) =>
          tab.key === key ? { ...tab, cancelled: true, show: false } : tab,
        );
        const listed = (previous.tabs ?? []).filter((tab) => !previous.closing.includes(tab.id));
        const stillOpening = opening.some((tab) => !tab.cancelled);
        return {
          ...previous,
          open: previous.open && (listed.length > 0 || stillOpening),
          opening,
        };
      });
      settle([[key, { ok: false, reason: "cancelled" }]]);
    },
    [settle, update],
  );

  /** The pane dropped the queued new tabs: the host can't take them. */
  const dropOpening = useCallback(() => {
    const dropped = latestRef.current.opening.map((tab) => tab.key);
    update((previous) => ({ ...previous, opening: [] }));
    settle(dropped.map((key) => [key, { ok: false, reason: "failed" }]));
  }, [settle, update]);

  /** Take the pane's report of the session's tabs. */
  const applyReport = useCallback(
    (report: ChromeBrowserTabsReport) => {
      const results: [string, ChromeNewTabResult][] = [];
      const restore: string[] = [];
      let wake = false;
      update((previous) => {
        if (!report.tabControls) {
          for (const tab of previous.opening)
            results.push([tab.key, { ok: false, reason: "unsupported" }]);
          return {
            ...previous,
            tabs: undefined,
            shown: null,
            pick: null,
            closing: [],
            opening: [],
          };
        }
        let { opening, closing, pick } = previous;
        const listed = new Set(report.tabs.map((tab) => tab.id));
        // New tabs sent on an earlier connection got no answer on it. Each took the place of a
        // tab the host now has that the rail didn't, in order; one with none never opened.
        if (report.firstOfConnection && opening.some((tab) => tab.sent)) {
          const known = new Set((previous.tabs ?? []).map((tab) => tab.id));
          const appeared = report.tabs.filter((tab) => !known.has(tab.id)).map((tab) => tab.id);
          for (const tab of opening.filter((each) => each.sent)) {
            // A tab taken off the rail meanwhile is left alone: the rail can't tell which it is.
            if (tab.cancelled) continue;
            const id = appeared.shift();
            if (id === undefined) {
              results.push([tab.key, { ok: false, reason: "failed" }]);
            } else {
              if (tab.show) pick = id;
              results.push([tab.key, { ok: true }]);
            }
          }
          opening = opening.filter((tab) => !tab.sent);
        }
        // After a Stop or a Chrome restart the host has none of the saved tabs, so reopen them
        // at their pages, as Browser pages restore, in place of the host's blank tab.
        const saved = (previous.tabs ?? []).filter((tab) => !closing.includes(tab.id));
        if (
          report.firstOfConnection &&
          saved.length > 0 &&
          !saved.some((tab) => listed.has(tab.id))
        ) {
          const restorable = saved.filter((tab) => isPersistableBrowserUrl(tab.url));
          if (restorable.length > 0) {
            opening = [
              ...opening.map((tab) => ({ ...tab, show: false })),
              ...restorable.map((tab) => ({
                key: `opening-${++lastOpeningKey}`,
                title: tab.title,
                show: tab.id === previous.shown,
                cancelled: false,
                blank: false,
                sent: false,
              })),
            ];
            restore.push(...restorable.map((tab) => tab.url));
            const blanks = report.tabs.filter((tab) => tab.url === "about:blank");
            closing = [...closing, ...blanks.map((tab) => tab.id)];
            wake = blanks.length > 0;
          }
        }
        const [oldest, ...later] = opening;
        if (report.openedTabId !== undefined && oldest !== undefined) {
          opening = later;
          if (oldest.cancelled) {
            closing = [...closing, report.openedTabId];
            wake = true;
          } else {
            if (oldest.show) pick = report.openedTabId;
            results.push([oldest.key, { ok: true }]);
          }
        }
        if (report.failed?.action === "new_tab" && opening.length > 0) {
          results.push([opening[0].key, { ok: false, reason: "failed" }]);
          opening = opening.slice(1);
        }
        const failedTab = report.failed?.tabId;
        // The host kept a tab it couldn't close, so it goes back on the rail.
        if (report.failed?.action === "close_tab" && failedTab !== undefined) {
          closing = closing.filter((id) => id !== failedTab);
        }
        if (report.failed?.action === "select_tab" && failedTab === pick) pick = null;
        closing = closing.filter((id) => listed.has(id));
        // A pick is done once the host shows it, unless new tabs would still take its place.
        if (
          pick !== null &&
          (!listed.has(pick) || (pick === report.shownTabId && opening.length === 0))
        ) {
          pick = null;
        }
        return {
          ...previous,
          tabs: inRailOrder(previous.tabs, report.tabs),
          shown: report.shownTabId,
          pick,
          closing,
          opening,
        };
      });
      for (const url of restore) queueChromeBrowserNewTab(conversationId, url);
      if (wake) wakeChromeBrowserPane(conversationId);
      settle(results);
    },
    [conversationId, settle, update],
  );

  const tabs = current.tabs?.filter((tab) => !current.closing.includes(tab.id));
  const opening = current.opening.filter((tab) => !tab.cancelled);
  const highlighted = highlightedTabId(current);
  return {
    open: current.open,
    setOpen,
    /** The session's Chrome tabs, without those closing; undefined until a host lists them. */
    tabs,
    /** New tabs the host hasn't opened yet. */
    opening,
    /** The Chrome tab the rail shows as selected, or null while a new tab is. */
    selectedTabId: highlighted,
    /** The new tab the rail shows as selected, while it opens. */
    selectedOpeningKey:
      highlighted === null ? (opening.find((tab) => tab.show)?.key ?? null) : null,
    /** The tab the user picked, for the pane to switch to; null keeps the host's. */
    pickedTabId: current.pick,
    select,
    selectOpening,
    markNewTabSent,
    openTab,
    close,
    cancelOpening,
    dropOpening,
    applyReport,
  };
}

/** The Chrome tab the rail highlights: the user's pick, else a new tab opening, else the host's. */
function highlightedTabId(state: RailState): string | null {
  const tabs = (state.tabs ?? []).filter((tab) => !state.closing.includes(tab.id));
  const listed = (id: string | null) => id !== null && tabs.some((tab) => tab.id === id);
  if (listed(state.pick)) return state.pick;
  if (state.opening.some((tab) => tab.show && !tab.cancelled)) return null;
  if (listed(state.shown)) return state.shown;
  return tabs[0]?.id ?? null;
}
