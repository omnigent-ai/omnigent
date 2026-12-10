import { useCallback, useRef, useState } from "react";
import {
  readSessionWorkspaceState,
  type SavedChromeBrowserTab,
  writeSessionWorkspaceState,
} from "@/lib/sessionWorkspaceState";

export const CHROME_BROWSER_LABEL = "Chrome browser";

/** What the pane last learned of the session's tabs, for the rail. */
export interface ChromeBrowserTabsReport {
  tabs: SavedChromeBrowserTab[];
  /** The tab on screen, or the one the rail asked for while the host switches to it. */
  shownTabId: string | null;
  /** Whether the host opens and closes tabs; an older one leaves the rail one Chrome browser tab. */
  tabControls: boolean;
}

interface RailState {
  conversationId: string;
  open: boolean;
  /** Undefined until a host that opens and closes tabs lists them. */
  tabs?: SavedChromeBrowserTab[];
  /** The tab the rail asked for; null follows the host. */
  selected: string | null;
  closing: string[];
}

function readRailState(conversationId: string): RailState {
  const saved = readSessionWorkspaceState(conversationId);
  return {
    conversationId,
    open: saved.chromeBrowserOpen === true,
    tabs: saved.chromeBrowserTabs,
    selected: saved.selectedChromeBrowserTab ?? null,
    closing: saved.closingChromeBrowserTabs ?? [],
  };
}

/**
 * *reported* in the rail's order: Chrome lists tabs in its own order, which changes between
 * connections, so tabs keep their place and new ones go at the end.
 */
function inRailOrder(
  previous: SavedChromeBrowserTab[] | undefined,
  reported: SavedChromeBrowserTab[],
): SavedChromeBrowserTab[] {
  const place = new Map((previous ?? []).map((tab, index) => [tab.id, index]));
  const known = reported.filter((tab) => place.has(tab.id));
  known.sort((a, b) => (place.get(a.id) ?? 0) - (place.get(b.id) ?? 0));
  return [...known, ...reported.filter((tab) => !place.has(tab.id))];
}

function sameTabs(a: SavedChromeBrowserTab[] | undefined, b: SavedChromeBrowserTab[] | undefined) {
  return JSON.stringify(a) === JSON.stringify(b);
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
      if (next === previous) return;
      latestRef.current = next;
      writeSessionWorkspaceState(conversationId, {
        chromeBrowserOpen: next.open,
        chromeBrowserTabs: next.tabs,
        selectedChromeBrowserTab: next.selected,
        closingChromeBrowserTabs: next.closing,
      });
      setState(next);
    },
    [conversationId],
  );

  const setOpen = useCallback(
    (open: boolean) => update((previous) => ({ ...previous, open })),
    [update],
  );
  const select = useCallback(
    (id: string | null) => update((previous) => ({ ...previous, selected: id })),
    [update],
  );
  /** Take the pane's latest list, which also settles closes the host has carried out. */
  const applyReport = useCallback(
    (report: ChromeBrowserTabsReport) =>
      update((previous) => {
        if (!report.tabControls) {
          if (previous.tabs === undefined && previous.closing.length === 0) return previous;
          return { ...previous, tabs: undefined, selected: null, closing: [] };
        }
        const tabs = inRailOrder(previous.tabs, report.tabs);
        const listed = new Set(tabs.map((tab) => tab.id));
        const closing = previous.closing.filter((id) => listed.has(id));
        const selected =
          report.shownTabId !== null && !closing.includes(report.shownTabId)
            ? report.shownTabId
            : previous.selected;
        if (
          sameTabs(previous.tabs, tabs) &&
          selected === previous.selected &&
          closing.length === previous.closing.length
        ) {
          return previous;
        }
        return { ...previous, tabs, selected, closing };
      }),
    [update],
  );
  /**
   * Take *id* off the rail until the host reports it gone. The tab after it, else before
   * it, is selected next, as the host shows; closing the last closes the Chrome browser tab.
   */
  const close = useCallback(
    (id: string) =>
      update((previous) => {
        const listed = (previous.tabs ?? []).filter((tab) => !previous.closing.includes(tab.id));
        const index = listed.findIndex((tab) => tab.id === id);
        if (index === -1) return previous;
        const shownId = listed.find((tab) => tab.id === previous.selected)?.id ?? listed[0].id;
        const selected =
          shownId === id
            ? (listed[index + 1]?.id ?? listed[index - 1]?.id ?? null)
            : previous.selected;
        return {
          ...previous,
          open: previous.open && listed.length > 1,
          selected,
          closing: [...previous.closing, id],
        };
      }),
    [update],
  );

  const tabs = current.tabs?.filter((tab) => !current.closing.includes(tab.id));
  return {
    open: current.open,
    setOpen,
    /** The session's Chrome tabs, without those closing; undefined until a host lists them. */
    tabs,
    /** The Chrome tab the rail shows as selected. */
    selectedTabId: tabs?.find((tab) => tab.id === current.selected)?.id ?? tabs?.[0]?.id ?? null,
    /** The tab the rail asked the pane to show; null follows the host. */
    requestedTabId: current.selected,
    /** Tabs closed here whose close the host hasn't carried out. */
    closing: current.closing,
    select,
    applyReport,
    close,
  };
}
