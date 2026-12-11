import { useCallback, useRef, useState } from "react";
import {
  type ChromeBrowserTabsReport,
  queueChromeBrowserNewTab,
  queueChromeBrowserClose,
  resetChromeBrowserCommandsForTests,
} from "@/lib/chromeBrowserCommands";
import { randomUUID } from "@/lib/randomUUID";
import {
  isPersistableBrowserUrl,
  readSessionWorkspaceState,
  type RestoringChromeBrowserTab,
  writeSessionWorkspaceState,
} from "@/lib/sessionWorkspaceState";
import type { ChromeBrowserTab } from "./chromeBrowserProtocol";

export const CHROME_BROWSER_LABEL = "Chrome browser";

/** A new tab asked of the host that hasn't opened yet; the rail shows it meanwhile. */
export interface OpeningChromeTab {
  key: string;
  /** Names it to the host, which opens one tab for it, so it is safe to send again. */
  requestId: string;
  /** A restored tab's last title; empty for a new one. */
  title: string;
  /** Shown once it opens, rather than the tab the host shows by then. */
  show: boolean;
  /** Taken off the rail before it opened; it closes once it does. */
  cancelled: boolean;
  /** A blank tab, which a further request for a blank tab joins. */
  blank: boolean;
  /** The address asked for; none for a blank tab. */
  url?: string;
  /** Sent to the host, on a connection that may since have gone. */
  sent: boolean;
  /** A remembered page the host refused on this connection; tried again on the next. */
  failed: boolean;
  /** The remembered tab this one reopens, after the host lost the session's tabs. */
  restoreId?: string;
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
  /** The host's name for this generation of the session's tabs, as it last said. */
  generation?: string;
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
  /** Remembered pages being reopened, each with its request, until each does; kept across reloads. */
  restoring: RestoringChromeBrowserTab[];
  /** Which of those was shown. */
  restoringShown: string | null;
  /**
   * The host's own blank tabs, closed once a reopened page stands in for them; one the user
   * has since used is no longer one.
   */
  replacing: string[];
  /** The last tab, closed while shown: the Chrome browser closes once the host replaces it. */
  closingLast: string | null;
}

/** How long closing the last tab waits for the host before the Chrome browser closes anyway. */
const CLOSE_LAST_WAIT_MS = 10_000;

/** A session's new tabs still opening, kept while another session is shown. */
const pendingBySession = new Map<
  string,
  Pick<RailState, "opening" | "replacing" | "closingLast">
>();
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
    generation: saved.chromeBrowserTabsGeneration,
    pick: null,
    pickInFlight: null,
    closing: saved.closingChromeBrowserTabs ?? [],
    // A reload keeps only the new tabs taken off the rail, by request, so their tabs still close.
    opening:
      pendingBySession.get(conversationId)?.opening ??
      (saved.cancelledChromeBrowserRequests ?? []).map(cancelledOpening),
    restoring: saved.restoringChromeBrowserTabs ?? [],
    restoringShown: saved.restoringShownChromeBrowserTab ?? null,
    replacing:
      pendingBySession.get(conversationId)?.replacing ?? saved.replacingChromeBrowserTabs ?? [],
    closingLast: pendingBySession.get(conversationId)?.closingLast ?? null,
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

/**
 * The request reopening the remembered tab *tabId*, on its *attempt*th try. Named after the
 * tab, so every window and device of the session asks the same and the host opens it once.
 */
function restoreRequestId(tabId: string, attempt: number): string {
  // Within the host's id rule: its characters, and at most 64 of them.
  return `restore-${tabId.replace(/[^A-Za-z0-9_-]/g, "_").slice(0, 40)}-${attempt}`;
}

/** The request for *tab*'s next try, once the host answered its last one with no tab. */
function nextRestoreRequestId(tab: RestoringChromeBrowserTab): string {
  const tried = Number(/-(\d+)$/.exec(tab.requestId ?? "")?.[1] ?? -1);
  return restoreRequestId(tab.id, tried + 1);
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
  return tab.url === "about:blank" || tab.url === "";
}

/** A new tab taken off the rail before a reload, known only by its request. */
function cancelledOpening(requestId: string): OpeningChromeTab {
  return {
    key: `opening-${++lastOpeningKey}`,
    requestId,
    title: "",
    show: false,
    cancelled: true,
    blank: false,
    sent: true,
    failed: false,
  };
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
        chromeBrowserTabsGeneration: next.generation,
        closingChromeBrowserTabs: next.closing,
        restoringChromeBrowserTabs: next.restoring,
        restoringShownChromeBrowserTab: next.restoringShown,
        replacingChromeBrowserTabs: next.replacing,
        cancelledChromeBrowserRequests: next.opening
          .filter((tab) => tab.cancelled)
          .map((tab) => tab.requestId),
      });
      pendingBySession.set(conversationId, {
        opening: next.opening,
        replacing: next.replacing,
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
        const needless =
          onScreen && !supersedes && !previous.opening.some((tab) => !tab.failed && !tab.cancelled);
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
      const requestId = randomUUID();
      update((previous) => {
        const joined =
          options.url === undefined && previous.opening.find((tab) => tab.blank && !tab.cancelled);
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
                  blank: options.url === undefined,
                  url: options.url,
                  sent: false,
                  failed: false,
                },
              ],
        };
      });
      if (onResult) newTabWaiters.set(key, [...(newTabWaiters.get(key) ?? []), onResult]);
      if (queued) {
        queueChromeBrowserNewTab(conversationId, options.url, requestId, { userAsked: true });
      }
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
        // A remembered page taken off the rail isn't reopened again.
        const restoreId = previous.opening.find((tab) => tab.key === key)?.restoreId;
        const restoring = previous.restoring.filter((tab) => tab.id !== restoreId);
        const listed = (previous.tabs ?? []).filter((tab) => !previous.closing.includes(tab.id));
        const stillOpening = opening.some((tab) => !tab.cancelled);
        return {
          ...previous,
          open: previous.open && (listed.length > 0 || stillOpening),
          opening,
          restoring,
        };
      });
      settle([[key, { ok: false, reason: "cancelled" }]]);
    },
    [settle, update],
  );

  /**
   * The pane dropped the queued new tabs: the host can't take them. One taken off the rail
   * after it was sent stays, unseen, so a later connection's answer still closes its tab.
   */
  const dropOpening = useCallback(() => {
    const kept = (tab: OpeningChromeTab) => tab.cancelled && tab.sent;
    const dropped = latestRef.current.opening.filter((tab) => !kept(tab)).map((tab) => tab.key);
    update((previous) => ({ ...previous, opening: previous.opening.filter(kept) }));
    settle(dropped.map((key) => [key, { ok: false, reason: "failed" }]));
  }, [settle, update]);

  /** Take the pane's report of the session's tabs. */
  const applyReport = useCallback(
    (report: ChromeBrowserTabsReport) => {
      const results: [string, ChromeNewTabResult][] = [];
      // New tabs to ask the host for, again or for the first time.
      const resend: OpeningChromeTab[] = [];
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
          };
        }
        let { opening, closing, pick, restoring, restoringShown, replacing } = previous;
        const listed = new Set(report.tabs.map((tab) => tab.id));
        // A stand-in the user has used since, or that is gone, is theirs: it never closes.
        const blank = new Set(report.tabs.filter(isBlankTab).map((tab) => tab.id));
        replacing = replacing.filter((id) => blank.has(id));
        // How a new tab ends once the host says which tab it opened as.
        const finish = (tab: OpeningChromeTab, id: string) => {
          if (tab.cancelled) {
            // Only while unused: blank, or still at the page asked for. One known only by its
            // request, after a reload, closes only while blank. A tab in use since stays.
            const now = report.tabs.find((each) => each.id === id);
            const unused =
              now !== undefined &&
              (isBlankTab(now) || (tab.url !== undefined && sameAddress(now.url, tab.url)));
            if (unused) {
              closing = [...closing, id];
              wake = true;
            }
            return;
          }
          if (tab.show) pick = id;
          results.push([tab.key, { ok: true }]);
          if (tab.restoreId !== undefined) {
            restoring = restoring.filter((each) => each.id !== tab.restoreId);
            if (restoring.length === 0) restoringShown = null;
            // A reopened page stands in for the host's blank tab.
            closing = [...closing, ...replacing.filter((each) => each !== id)];
            wake = wake || replacing.length > 0;
            replacing = [];
          }
        };
        // How a new tab ends when the host opened none for it.
        const fail = (tab: OpeningChromeTab): OpeningChromeTab | null => {
          if (tab.restoreId === undefined || tab.cancelled) {
            results.push([tab.key, { ok: false, reason: "failed" }]);
            return null;
          }
          // A remembered page stays on the rail, where it can be closed, and is tried again on
          // the next connection, as a new request: this one has its answer.
          restoring = restoring.map((each) =>
            each.id === tab.restoreId ? { ...each, requestId: nextRestoreRequestId(each) } : each,
          );
          return { ...tab, sent: false, failed: true, show: false };
        };
        const answers = report.requests;
        if (report.firstOfConnection) {
          const saved = (previous.tabs ?? []).filter((tab) => !closing.includes(tab.id));
          // The host names each generation of the session's tabs. Under a new one it lost them,
          // as after a Stop or a Chrome restart; under the same one, they were closed, as from
          // another window, and stay closed. A host that couldn't name one is taken at its word
          // that the tabs are gone, so remembered pages aren't dropped for good.
          const newGeneration =
            report.tabsGeneration === undefined || report.tabsGeneration !== previous.generation;
          const lostAll =
            newGeneration && saved.length > 0 && !saved.some((tab) => listed.has(tab.id));
          // A new connection shows whichever tab the host attached first, which needn't be the
          // one the rail showed, as after the pane was hidden: the rail asks for that one back,
          // unless the user has asked for another since.
          const showingNew = opening.some((tab) => tab.show && !tab.cancelled);
          if (
            pick === null &&
            !showingNew &&
            previous.shown !== null &&
            previous.shown !== report.shownTabId &&
            listed.has(previous.shown)
          ) {
            pick = previous.shown;
          }
          // Sent on an earlier connection, unanswered: asked again by the same id, which opens
          // no second tab. A refused page is tried again below. One taken off the rail isn't
          // asked again, but is kept until an answer says which tab to close, however late.
          opening = opening.flatMap((tab) => {
            // One taken off the rail waits for its answer, which closes its tab, below. With every
            // saved tab gone and no answer for it now, the host has none left to give.
            if (tab.cancelled) {
              return lostAll && answers.opened[tab.requestId] === undefined ? [] : [tab];
            }
            if (!tab.sent && !tab.failed) return [tab];
            if (tab.failed) return [];
            resend.push(tab);
            return [{ ...tab, sent: false }];
          });
          // After a Stop or a Chrome restart the host has none of the saved tabs, so reopen
          // them at their pages, as Browser pages restore, with any still being reopened. They
          // stay remembered, with their requests, until each reopens, even across a reload.
          if (lostAll) {
            const lost = saved.filter(
              (tab) =>
                isPersistableBrowserUrl(tab.url) && !restoring.some((each) => each.id === tab.id),
            );
            restoring = [...restoring, ...lost];
            if (lost.some((tab) => tab.id === previous.shown)) restoringShown = previous.shown;
          }
          if (restoring.length === 0) restoringShown = null;
          const named = restoring.map((tab) => ({
            ...tab,
            requestId: tab.requestId ?? restoreRequestId(tab.id, 0),
          }));
          restoring = named;
          const underway = new Set(opening.map((tab) => tab.restoreId));
          const again = named.filter((tab) => !underway.has(tab.id));
          if (again.length > 0) {
            const reopening = again.map((tab) => ({
              key: `opening-${++lastOpeningKey}`,
              requestId: tab.requestId,
              title: tab.title,
              show: tab.id === restoringShown,
              cancelled: false,
              blank: false,
              url: tab.url,
              sent: false,
              failed: false,
              restoreId: tab.id,
            }));
            // A new tab the user asked for since stays the one shown; else the page shown before.
            const userShown = opening.some((tab) => tab.show && !tab.cancelled);
            opening = userShown
              ? [...opening, ...reopening.map((tab) => ({ ...tab, show: false }))]
              : [...opening.map((tab) => ({ ...tab, show: false })), ...reopening];
            resend.push(...reopening);
            // The host's blank tab stood in for the lost ones; a blank tab the user asked for
            // stays.
            const asked = new Set(Object.values(answers.opened));
            if (lostAll) replacing = [...blank].filter((id) => !asked.has(id));
          }
        }
        // The host names the tab each request opened, on any connection, so new tabs are
        // settled by that alone. A failed remembered page waits for the next connection.
        opening = opening.flatMap((tab) => {
          if (tab.failed) return [tab];
          const opened = answers.opened[tab.requestId];
          if (opened !== undefined) {
            finish(tab, opened);
            return [];
          }
          if (!answers.failed.includes(tab.requestId)) return [tab];
          return fail(tab) ?? [];
        });
        // Only what is still waiting is asked for: the rest has its answer already.
        const waiting = new Set(opening.filter((tab) => !tab.failed).map((tab) => tab.requestId));
        resend.splice(0, resend.length, ...resend.filter((tab) => waiting.has(tab.requestId)));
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
              // Refused or cancelled new tabs won't take its place.
              !opening.some((tab) => !tab.failed && !tab.cancelled)))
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
          generation: report.tabsGeneration ?? previous.generation,
          pick,
          closing,
          opening,
          restoring,
          restoringShown,
          replacing,
        };
      });
      for (const tab of resend) queueChromeBrowserNewTab(conversationId, tab.url, tab.requestId);
      if (wake) {
        for (const id of latestRef.current.closing) {
          if (!closingBefore.includes(id)) queueChromeBrowserClose(conversationId, id);
        }
      }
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
