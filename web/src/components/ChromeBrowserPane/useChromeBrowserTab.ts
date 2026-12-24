import { useCallback, useRef, useState } from "react";
import {
  type ChromeBrowserTabsReport,
  queueChromeBrowserNewTab,
  queueChromeBrowserClose,
  resetChromeBrowserCommandsForTests,
} from "@/lib/chromeBrowserCommands";
import { randomUUID } from "@/lib/randomUUID";
import { readSessionWorkspaceState, writeSessionWorkspaceState } from "@/lib/sessionWorkspaceState";
import { browserPageLabel } from "@/lib/browserPageLabel";
import { type ChromeBrowserTab, isNewTabUrl } from "./chromeBrowserProtocol";

export const CHROME_BROWSER_LABEL = "Chrome browser";

/** A new tab asked of the host that hasn't opened yet; the rail shows it meanwhile. */
export interface OpeningChromeTab {
  key: string;
  /** Names it to the host, whose answer on the connection says which tab it opened. */
  requestId: string;
  /** Empty: a new tab has no title yet. */
  title: string;
  /** Shown once it opens, rather than the tab the host shows by then. */
  show: boolean;
  /** Taken off the rail before it opened; it closes once it does. */
  cancelled: boolean;
  /** A blank tab, which a further request for a blank tab joins; one asked for apart isn't. */
  blank: boolean;
  /** The address asked for; none for a blank tab. */
  url?: string;
  /** Sent to the host, whose answer comes on that connection only. */
  sent: boolean;
}

/** How a requested new tab ended; `tabId` is the host tab it opened. */
export type ChromeNewTabResult =
  { ok: true; tabId: string } | { ok: false; reason: "failed" | "unsupported" | "cancelled" };

interface RailState {
  conversationId: string;
  open: boolean;
  /** Undefined until a host that opens and closes tabs lists them. */
  tabs?: ChromeBrowserTab[];
  /** The tab the host shows. */
  shown: string | null;
  /** The tab the user picked, until the host shows it or can't. */
  pick: string | null;
  /**
   * An earlier pick still on its way to the host when the user picked the tab on screen
   * again; that later pick waits for this one to land, then switches back.
   */
  pickInFlight: string | null;
  /** Tabs closed here whose close the host hasn't carried out. */
  closing: string[];
  opening: OpeningChromeTab[];
  /** The last tab, closed while shown: the Chrome browser closes once the host replaces it. */
  closingLast: string | null;
  /** The host listed its tabs since they were read from storage, which keeps only some. */
  reported: boolean;
}

/** How long closing the last tab waits for the host before the Chrome browser closes anyway. */
const CLOSE_LAST_WAIT_MS = 10_000;

/** A session's new tabs still opening, kept while another session is shown. */
const pendingBySession = new Map<string, Pick<RailState, "opening" | "closingLast">>();
/** What to undo when the host refuses a close, by session and tab. */
const closeRefusedHandlers = new Map<string, () => void>();
const MAX_CLOSE_REFUSED_HANDLERS = 200;
/** Who waits on each requested new tab, by opening key. */
const newTabWaiters = new Map<string, ((result: ChromeNewTabResult) => void)[]>();

/** Forget what every session's rail holds in memory, with its queued requests, as a reload does. */
export function resetChromeBrowserTabsForTests(): void {
  resetChromeBrowserCommandsForTests();
  pendingBySession.clear();
  newTabWaiters.clear();
  closeRefusedHandlers.clear();
}

function readRailState(conversationId: string): RailState {
  const saved = readSessionWorkspaceState(conversationId);
  return {
    conversationId,
    open: saved.chromeBrowserOpen === true,
    tabs: saved.chromeBrowserTabs,
    shown: saved.shownChromeBrowserTab ?? null,
    pick: null,
    pickInFlight: null,
    closing: saved.closingChromeBrowserTabs ?? [],
    // A new tab is answered only on the connection that asked, so none outlives a reload.
    opening: pendingBySession.get(conversationId)?.opening ?? [],
    closingLast: pendingBySession.get(conversationId)?.closingLast ?? null,
    reported: false,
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

/** Whether two addresses name the same page, ignoring the part after `#`. */
function sameAddress(a: string, b: string): boolean {
  try {
    const left = new URL(a);
    const right = new URL(b);
    left.hash = "";
    right.hash = "";
    return left.href === right.href;
  } catch {
    return a === b;
  }
}

/** A tab showing nothing yet, as the host opens one. */
function isBlankTab(tab: ChromeBrowserTab): boolean {
  return isNewTabUrl(tab.url);
}

function sameRail(a: RailState, b: RailState): boolean {
  return JSON.stringify(a) === JSON.stringify(b);
}

let lastOpeningKey = 0;

/** A Chrome browser entry in the rail: a Chrome tab, a new one opening, or the single tab. */
export type ChromeRailTab =
  | { kind: "tab"; key: string; id: string; label: string }
  | { kind: "opening"; key: string; openingKey: string; label: string }
  | { kind: "single"; key: "chrome-browser"; label: string };

/**
 * The rail tabs for a session's Chrome browser. Once the host lists tabs, each is a tab, and
 * so is each new tab until the host opens it. Until then, or with a host that can't open or
 * close tabs, one tab stands for the Chrome browser. None while it isn't *allowed* and open.
 */
export function deriveChromeRailTabs(
  chromeBrowser: Pick<ReturnType<typeof useChromeBrowserTab>, "open" | "tabs" | "opening">,
  allowed: boolean,
): ChromeRailTab[] {
  if (!allowed || !chromeBrowser.open) return [];
  const openingTabs = chromeBrowser.opening.map((tab): ChromeRailTab => ({
    kind: "opening",
    key: `chrome-opening:${tab.key}`,
    openingKey: tab.key,
    label: tab.title.trim() || "New tab",
  }));
  if (chromeBrowser.tabs && chromeBrowser.tabs.length > 0) {
    return [
      ...chromeBrowser.tabs.map((tab): ChromeRailTab => ({
        kind: "tab",
        key: `chrome-tab:${tab.id}`,
        id: tab.id,
        label: browserPageLabel(tab, "New tab"),
      })),
      ...openingTabs,
    ];
  }
  if (openingTabs.length > 0 && chromeBrowser.tabs !== undefined) return openingTabs;
  return [{ kind: "single", key: "chrome-browser", label: CHROME_BROWSER_LABEL }, ...openingTabs];
}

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
      pendingBySession.set(conversationId, {
        opening: next.opening,
        closingLast: next.closingLast,
      });
      setState(next);
    },
    [conversationId],
  );

  const settle = useCallback((results: [string, ChromeNewTabResult][]) => {
    for (const [key, result] of results) {
      const waiters = newTabWaiters.get(key) ?? [];
      newTabWaiters.delete(key);
      for (const waiter of waiters) waiter(result);
    }
  }, []);

  const setOpen = useCallback(
    (open: boolean) => update((previous) => ({ ...previous, open })),
    [update],
  );
  const select = useCallback(
    (id: string) =>
      update((previous) => {
        const onScreen = id === previous.shown;
        // Picking the tab on screen while another pick is on its way to the host undoes that
        // one once it lands, so it is kept, with the pick it waits for.
        const supersedes = onScreen && previous.pick !== null && previous.pick !== id;
        // Otherwise the tab on screen needs no switch, unless a new tab would take its place.
        const needless = onScreen && !supersedes && !previous.opening.some((tab) => !tab.cancelled);
        return {
          ...previous,
          pick: needless ? null : id,
          pickInFlight: supersedes ? previous.pick : null,
          opening: previous.opening.map((tab) => ({ ...tab, show: false })),
        };
      }),
    [update],
  );
  /** Show a new tab still opening, as soon as the host opens it. */
  const selectOpening = useCallback(
    (key: string) =>
      update((previous) => ({
        ...previous,
        pick: null,
        pickInFlight: null,
        opening: previous.opening.map((tab) => ({ ...tab, show: tab.key === key })),
      })),
    [update],
  );
  /** The pane sent the new tab with *requestId*. */
  const markNewTabSent = useCallback(
    (requestId: string) =>
      update((previous) => {
        const index = previous.opening.findIndex((tab) => tab.requestId === requestId);
        if (index === -1) return previous;
        const opening = [...previous.opening];
        opening[index] = { ...opening[index], sent: true };
        return { ...previous, opening };
      }),
    [update],
  );

  /**
   * Ask the host for a tab, blank or at *url*, shown once it opens; returns its opening key.
   * A blank one joins a blank one still opening, so repeated requests while the host is away
   * open one tab.
   */
  const openTab = useCallback(
    (
      /** `separate`: a tab of its own, never joining a blank one still opening. */
      options: { url?: string; title?: string; separate?: boolean } = {},
      onResult?: (result: ChromeNewTabResult) => void,
    ) => {
      let key = "";
      let queued = false;
      const requestId = randomUUID();
      update((previous) => {
        const joined =
          options.url === undefined &&
          !options.separate &&
          previous.opening.find((tab) => tab.blank && !tab.cancelled);
        key = joined ? joined.key : `opening-${++lastOpeningKey}`;
        queued = !joined;
        const opening = previous.opening.map((tab) => ({ ...tab, show: tab.key === key }));
        return {
          ...previous,
          open: true,
          // A new tab keeps the Chrome browser open, whatever closing its last tab would do.
          closingLast: null,
          pick: null,
          pickInFlight: null,
          opening: joined
            ? opening
            : [
                ...opening,
                {
                  key,
                  requestId,
                  title: options.title ?? "",
                  show: true,
                  cancelled: false,
                  blank: options.url === undefined && !options.separate,
                  url: options.url,
                  sent: false,
                },
              ],
        };
      });
      if (onResult) newTabWaiters.set(key, [...(newTabWaiters.get(key) ?? []), onResult]);
      if (queued) queueChromeBrowserNewTab(conversationId, options.url, requestId);
      return key;
    },
    [conversationId, update],
  );

  /**
   * Take a tab off the rail until the host reports it gone. The tab before it, else after it,
   * is shown next, as Browser pages do; closing the last closes the Chrome browser.
   */
  const close = useCallback(
    (id: string, options: { whileShown?: boolean; onRefused?: () => void } = {}) => {
      if (options.onRefused) {
        closeRefusedHandlers.set(`${conversationId}\n${id}`, options.onRefused);
        // Most closes succeed and are never answered with a refusal; keep only recent ones.
        const oldest = closeRefusedHandlers.keys().next().value;
        if (closeRefusedHandlers.size > MAX_CLOSE_REFUSED_HANDLERS && oldest !== undefined) {
          closeRefusedHandlers.delete(oldest);
        }
      }
      let waiting = false;
      update((previous) => {
        const listed = (previous.tabs ?? []).filter((tab) => !previous.closing.includes(tab.id));
        const index = listed.findIndex((tab) => tab.id === id);
        if (index === -1) return previous;
        let pick = previous.pick === id ? null : previous.pick;
        if (highlightedTabId(previous) === id) {
          pick = (listed[index - 1] ?? listed[index + 1])?.id ?? null;
        }
        const last = listed.length === 1 && !previous.opening.some((tab) => !tab.cancelled);
        // On screen, the last tab's pane hears whether the host closed it, so the Chrome
        // browser stays until it has, and the tab comes back if it couldn't.
        waiting = last && options.whileShown === true;
        return {
          ...previous,
          open: previous.open && (!last || waiting),
          pick,
          closing: [...previous.closing, id],
          closingLast: waiting ? id : previous.closingLast,
        };
      });
      queueChromeBrowserClose(conversationId, id);
      if (waiting) {
        setTimeout(
          () =>
            update((previous) =>
              previous.closingLast === id
                ? { ...previous, open: false, closingLast: null }
                : previous,
            ),
          CLOSE_LAST_WAIT_MS,
        );
      }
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
        return { ...previous, open: previous.open && (listed.length > 0 || stillOpening), opening };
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
      let wake = false;
      const closingBefore = latestRef.current.closing;
      if (report.failed?.action === "close_tab" && report.failed.tabId !== undefined) {
        const key = `${conversationId}\n${report.failed.tabId}`;
        const undo = closeRefusedHandlers.get(key);
        closeRefusedHandlers.delete(key);
        undo?.();
      }
      update((previous) => {
        if (!report.tabControls) {
          for (const tab of previous.opening)
            results.push([tab.key, { ok: false, reason: "unsupported" }]);
          return {
            ...previous,
            tabs: undefined,
            shown: null,
            pick: null,
            pickInFlight: null,
            closing: [],
            opening: [],
            reported: true,
          };
        }
        let { opening, closing, pick } = previous;
        const listed = new Set(report.tabs.map((tab) => tab.id));
        if (report.firstOfConnection) {
          // A request is answered only on the connection that sent it, so one sent on an earlier
          // connection never will be. Its tab, if it opened, is listed like any other.
          opening = opening.filter((tab) => {
            if (!tab.sent) return true;
            if (!tab.cancelled) results.push([tab.key, { ok: false, reason: "failed" }]);
            return false;
          });
        }
        const answers = report.requests;
        // The host names the tab each request opened, so new tabs are settled by that alone.
        opening = opening.flatMap((tab) => {
          const opened = answers.opened[tab.requestId];
          if (opened !== undefined) {
            if (tab.cancelled) {
              // Taken off the rail before it opened: it closes, while unused, blank or still at
              // the page asked for. A tab in use since stays.
              const now = report.tabs.find((each) => each.id === opened);
              const unused =
                now !== undefined &&
                (isBlankTab(now) || (tab.url !== undefined && sameAddress(now.url, tab.url)));
              if (unused) {
                closing = [...closing, opened];
                wake = true;
              }
              return [];
            }
            if (tab.show) pick = opened;
            results.push([tab.key, { ok: true, tabId: opened }]);
            return [];
          }
          if (!answers.failed.includes(tab.requestId)) return [tab];
          if (!tab.cancelled) results.push([tab.key, { ok: false, reason: "failed" }]);
          return [];
        });
        const failedTab = report.failed?.tabId;
        let { open, closingLast } = previous;
        // The host kept a tab it couldn't close, so it goes back on the rail.
        if (report.failed?.action === "close_tab" && failedTab !== undefined) {
          closing = closing.filter((id) => id !== failedTab);
          if (closingLast === failedTab) closingLast = null;
        }
        // The host shows another tab in place of the last one closed: the close went through.
        if (
          closingLast !== null &&
          report.shownTabId !== null &&
          report.shownTabId !== closingLast &&
          !listed.has(closingLast)
        ) {
          open = false;
          closingLast = null;
        }
        if (report.failed?.action === "select_tab" && failedTab === pick) pick = null;
        // The earlier pick has landed, failed or gone: the later one may now go.
        let { pickInFlight } = previous;
        if (
          pickInFlight !== null &&
          (report.shownTabId === pickInFlight ||
            !listed.has(pickInFlight) ||
            (report.failed?.action === "select_tab" && failedTab === pickInFlight))
        ) {
          pickInFlight = null;
        }
        closing = closing.filter((id) => listed.has(id));
        // A pick is done once the host shows it, unless new tabs would still take its place.
        if (
          pick !== null &&
          (!listed.has(pick) ||
            (pick === report.shownTabId &&
              pickInFlight === null &&
              // Cancelled new tabs won't take its place.
              !opening.some((tab) => !tab.cancelled)))
        ) {
          pick = null;
        }
        return {
          ...previous,
          open,
          closingLast,
          pickInFlight,
          tabs: inRailOrder(previous.tabs, report.tabs),
          shown: report.shownTabId,
          pick,
          closing,
          opening,
          reported: true,
        };
      });
      if (wake) {
        for (const id of latestRef.current.closing) {
          if (!closingBefore.includes(id)) queueChromeBrowserClose(conversationId, id);
        }
      }
      settle(results);
    },
    [conversationId, settle, update],
  );

  /** The rail as of the last change, which a render may not show yet. */
  const latest = useCallback(() => railView(latestRef.current), []);
  return {
    ...railView(current),
    latest,
    setOpen,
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

/** What the rail shows of `state`. */
function railView(state: RailState) {
  const opening = state.opening.filter((tab) => !tab.cancelled);
  const highlighted = highlightedTabId(state);
  return {
    open: state.open,
    /** The session's Chrome tabs, without those closing; undefined until a host lists them. */
    tabs: state.tabs?.filter((tab) => !state.closing.includes(tab.id)),
    /** The tabs asked to close that the host hasn't closed yet. */
    closing: state.closing,
    /** New tabs the host hasn't opened yet. */
    opening,
    /** Whether `tabs` is the host's list rather than the saved one, which keeps only some. */
    reported: state.reported,
    /** The Chrome tab the rail shows as selected, or null while a new tab is. */
    selectedTabId: highlighted,
    /** The new tab the rail shows as selected, while it opens. */
    selectedOpeningKey:
      highlighted === null ? (opening.find((tab) => tab.show)?.key ?? null) : null,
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
