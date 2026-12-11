// Keeps the spaces code's panel state (`useSpaceRailTabState`), which still decides which space
// shows and when it fills the screen, in step with the tabs sidebar's space tabs.

import { type ReactNode, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";

import { useSpaceRailTabState } from "@/spaces/ui/SpaceRailTabs";
import { invalidateSpaces, useShowSpaceInSession } from "@/spaces/ui/spaceQueries";
import { setSpaceDraft } from "@/spaces/ui/spaceDrafts";
import { clearSpaceRailRequest, endSpaceOpening, useSpaceRailRequest } from "@/lib/spaceRailTabs";
import { spaceIdFromRailKey, spaceRailKey } from "@/spaces/host/spaceSession";

import type { NewTabSpace } from "./newTabEntries";
import {
  type SpaceTabsSeen,
  newTabSpaces,
  planSpaceTabsSync,
  spaceKeyOfTab,
  spaceTabKey,
  spaceTabPlace,
  withRequested,
} from "./spaceTabs";
import type { TabId, WorkspacePlace } from "./workspacePlace";
import type { WorkspaceTab } from "./workspaceTab";
import type { WorkspaceTabsStore } from "./workspaceTabsStore";

export interface WorkspaceSpaceTabsOptions {
  conversationId: string;
  store: WorkspaceTabsStore;
  /** The session's tabs, in strip order. */
  tabs: readonly WorkspaceTab[];
  selectedTabId: TabId | null;
  /** The session is still starting; its tabs aren't compared with its spaces yet. */
  pending: boolean;
  readOnly: boolean;
  /** Whether the sidebar is on screen, so a shown space tab is seen. */
  open: boolean;
  /** The page's own sidebar, which names its full screen space in the URL; not a grid cell's. */
  routed: boolean;
  /** Whether the sidebar can fill the window (not in a drawer or a grid cell). */
  canFullScreen: boolean;
  maximized: boolean;
  onToggleMaximized: () => void;
  /** Fills the window leaving the left sidebar as it is, for a space opened from the sidebar. */
  onMaximizeKeepingSidebar?: () => void;
  onReveal?: () => void;
}

export interface WorkspaceSpaceTabs {
  /** The space tab's body; `toolbar` is where a full screen space puts its controls. */
  /** `shown`: the tab is on screen, not only selected (the sidebar can be closed). */
  render: (
    tab: WorkspaceTab,
    selected: boolean,
    shown: boolean,
    toolbar: HTMLElement | null,
  ) => ReactNode;
  /** Whether the selected tab is a space filling the window, which shows alone. */
  fullScreen: boolean;
  /** A space's name, for its tab's title; undefined until the session's spaces load. */
  nameOf: (place: WorkspacePlace) => string | undefined;
  /** New space, and the spaces the session can show, for the New tab page. */
  newTabSpaces: readonly NewTabSpace[];
}

/** A space the spaces code asked to show before the strip had its tab. */
interface PendingSpace {
  conversationId: string;
  key: string;
}

/** The strip as last seen, to tell the viewer's picks from the strip's own. */
interface SeenStrip {
  conversationId: string;
  selectedTabId: TabId | null;
  selectedSpaceKey: string | null;
  tabIds: ReadonlySet<TabId>;
}

const noShow = () => {};

export function useWorkspaceSpaceTabs({
  conversationId,
  store,
  tabs,
  selectedTabId,
  pending,
  readOnly,
  open,
  routed,
  canFullScreen,
  maximized,
  onToggleMaximized,
  onMaximizeKeepingSidebar,
  onReveal,
}: WorkspaceSpaceTabsOptions): WorkspaceSpaceTabs {
  const selectedTab = tabs.find((tab) => tab.id === selectedTabId);
  const selectedSpaceKey = selectedTab ? spaceKeyOfTab(selectedTab) : null;
  const { mutateAsync: showSpaceInSession } = useShowSpaceInSession();

  // The strip owns which space is selected. The spaces code asks for its choice (a link, or a
  // space asking to be seen); a choice whose tab hasn't opened yet waits for it.
  const pendingRef = useRef<PendingSpace | null>(null);
  // The tab this hook selected for the spaces code, which isn't the viewer's pick.
  const requestedTabRef = useRef<TabId | null>(null);
  const selectForSpaces = useCallback(
    (tabId: TabId) => {
      pendingRef.current = null;
      if (store.selectedTabId() === tabId) return;
      requestedTabRef.current = tabId;
      store.select(tabId);
    },
    [store],
  );
  // Spaces whose tab the strip refused (it was full), as `conversationId\nkey`.
  const refusedRef = useRef(new Set<string>());
  // A space that can't get a tab ends its request and its opening screen, which would wait on.
  const giveUp = useCallback((sessionId: string, key: string) => {
    if (pendingRef.current?.conversationId === sessionId && pendingRef.current.key === key)
      pendingRef.current = null;
    const request = useSpaceRailRequest.getState().requested;
    if (request?.conversationId === sessionId && request.key === key) clearSpaceRailRequest();
    const spaceId = spaceIdFromRailKey(key);
    if (spaceId !== null) endSpaceOpening(spaceId);
  }, []);
  const onRequestSelect = useCallback(
    (key: string) => {
      const target = store.tabs().find((tab) => "place" in tab && spaceKeyOfTab(tab) === key);
      if (target === undefined) {
        if (refusedRef.current.has(`${conversationId}\n${key}`)) giveUp(conversationId, key);
        else pendingRef.current = { conversationId, key };
        return false;
      }
      selectForSpaces(target.id);
      return true;
    },
    [store, conversationId, selectForSpaces, giveUp],
  );
  const endPending = useCallback(() => {
    pendingRef.current = null;
    // The spaces code would otherwise ask again for the space its request named.
    if (useSpaceRailRequest.getState().requested?.conversationId === conversationId)
      clearSpaceRailRequest();
  }, [conversationId]);

  // Leaving full screen toggles the window, so a second leave before it re-renders would enter
  // it again: the spaces code and a closed space tab can both leave in one change.
  const leavingRef = useRef(false);
  useEffect(() => {
    leavingRef.current = false;
  }, [maximized]);
  const leaveFullScreen = useCallback(() => {
    if (leavingRef.current) return;
    leavingRef.current = true;
    onToggleMaximized();
  }, [onToggleMaximized]);

  const spaceRail = useSpaceRailTabState(conversationId, {
    readOnly,
    showing: selectedSpaceKey !== null,
    onShow: noShow,
    selection: { selected: selectedSpaceKey, onRequestSelect },
    onReveal,
    // A drawer or a grid cell can't fill the window, so its spaces always show docked.
    maximized: canFullScreen && maximized,
    onMaximizedChange: (next, options) => {
      if (!canFullScreen || next === maximized) return;
      if (!next) leaveFullScreen();
      else if (options?.keepSidebar && onMaximizeKeepingSidebar) onMaximizeKeepingSidebar();
      else onToggleMaximized();
    },
    routed,
    panelOpen: open,
  });

  // The session's shown spaces and its space tabs follow each other's changes. Until a list
  // arrives (still loading, or the first fetch failed) saved space tabs are left alone.
  const seenRef = useRef<{ conversationId: string; seen: SpaceTabsSeen } | null>(null);
  const listedSignature =
    spaceRail.loading || !spaceRail.listKnown
      ? null
      : spaceRail.tabs.map((tab) => tab.key).join("\n");
  const tabsSignature = tabs.flatMap((tab) => spaceKeyOfTab(tab) ?? []).join("\n");
  const closeSpaceRef = useRef(spaceRail.close);
  closeSpaceRef.current = spaceRail.close;
  const newItems = spaceRail.newItems;
  const spaceRows = useMemo(() => newTabSpaces(newItems), [newItems]);
  // Hidden spaces are named only among the New tab page's rows.
  const names = new Map([
    ...spaceRows.flatMap((row) =>
      row.id === undefined ? [] : [[spaceRailKey(row.id), row.label] as const],
    ),
    ...spaceRail.tabs.map((tab) => [tab.key, tab.label] as const),
  ]);
  const namesRef = useRef(names);
  namesRef.current = names;

  // Each space's latest requested visibility, by session, while its hides or shows are pending:
  // the tabs follow the list as it will be, so a pending request can't undo a newer choice. Once
  // they settle the server's list stands, and a refused one's tab comes back or goes.
  const requestsRef = useRef(new Map<string, Map<string, { shown: boolean; pending: number }>>());
  const [settled, setSettled] = useState(0);
  const queryClient = useQueryClient();
  const track = useCallback(
    (sessionId: string, key: string, shown: boolean, refusal: string) => {
      const requests = requestsRef.current.get(sessionId) ?? new Map();
      requestsRef.current.set(sessionId, requests);
      const request = requests.get(key) ?? { shown, pending: 0 };
      requests.set(key, { shown, pending: request.pending + 1 });
      return (ok: boolean) => {
        const current = requests.get(key);
        if (current === undefined) return;
        // A refusal matters only if nothing newer was asked for since.
        if (!ok && current.pending === 1) toast.error(refusal);
        if (current.pending > 1) requests.set(key, { ...current, pending: current.pending - 1 });
        else requests.delete(key);
        if (!ok) invalidateSpaces(queryClient);
        setSettled((count) => count + 1);
      };
    },
    [queryClient],
  );
  // A space shown beside the session gets a tab, its closed one if kept; a full strip says so.
  const openSpaceTab = useCallback(
    (key: string) => {
      const place = spaceTabPlace(key);
      if (place === null) return;
      if (place.id !== undefined && store.restoreClosedSpaceTab(place.id)) return;
      const name = namesRef.current.get(key) ?? "the space";
      // The open settles later, maybe after a switch to another session.
      const sessionId = conversationId;
      const refusal = `${sessionId}\n${key}`;
      refusedRef.current.delete(refusal);
      void store
        .open({ place }, { opener: "restore", disposition: "background", position: "end" })
        .then((result) => {
          if (result.ok) return;
          refusedRef.current.add(refusal);
          giveUp(sessionId, key);
          if ("reason" in result) toast.error(`Couldn't open a tab for ${name}. ${result.reason}`);
        });
    },
    [store, conversationId, giveUp],
  );
  useEffect(() => {
    if (pending || listedSignature === null) return;
    const split = (signature: string) => (signature === "" ? [] : signature.split("\n"));
    const serverListed = split(listedSignature);
    const expected = () =>
      withRequested(
        serverListed,
        new Map(
          [...(requestsRef.current.get(conversationId) ?? [])].map(([key, { shown }]) => [
            key,
            shown,
          ]),
        ),
      );
    const listed = expected();
    // A space the session no longer shows can't get a tab, so nothing waits for it.
    const waiting = pendingRef.current;
    if (waiting?.conversationId === conversationId && !listed.includes(waiting.key)) endPending();
    const tabKeys = split(tabsSignature);
    const previous =
      seenRef.current?.conversationId === conversationId ? seenRef.current.seen : null;
    seenRef.current = { conversationId, seen: { listed, tabs: tabKeys } };
    const plan = planSpaceTabsSync(previous, listed, tabKeys);
    for (const key of plan.open) openSpaceTab(key);
    // The New space draft's place has no id; `undefined` is how the store names it.
    const removed = plan.remove.flatMap((key) => {
      const place = spaceTabPlace(key);
      return place === null ? [] : [place.id];
    });
    if (removed.length > 0) store.removeSpaceTabs(removed);
    const nameOf = (key: string) => namesRef.current.get(key) ?? "the space";
    // Closing a tab hides its space here, or cancels the New space draft's build.
    for (const key of plan.hide) {
      const settle =
        spaceIdFromRailKey(key) === null
          ? undefined
          : track(conversationId, key, false, `Couldn't hide ${nameOf(key)} from this session`);
      closeSpaceRef.current(key, { onHideSettled: settle });
    }
    for (const key of plan.show) {
      const spaceId = spaceIdFromRailKey(key);
      if (spaceId === null) {
        setSpaceDraft(conversationId, true);
        continue;
      }
      const settle = track(
        conversationId,
        key,
        true,
        `Couldn't show ${nameOf(key)} in this session`,
      );
      showSpaceInSession({
        spaceId,
        sessionId: conversationId,
        shown: true,
        handlesActions: false,
      }).then(
        () => settle(true),
        () => settle(false),
      );
    }
    // What was just asked for counts as seen, so a refusal landing next is a change.
    seenRef.current = { conversationId, seen: { listed: expected(), tabs: tabKeys } };
  }, [
    pending,
    listedSignature,
    tabsSignature,
    conversationId,
    store,
    showSpaceInSession,
    track,
    settled,
    openSpaceTab,
    endPending,
  ]);

  // The viewer's pick of another tab ends any request still waiting: a move from a tab still
  // there to one already there, or to one the viewer opened. The strip's own moves, such as
  // selecting the first space tab to arrive or the next one after a removal, don't. Otherwise a
  // waiting space's tab selects once it opens.
  const seenStripRef = useRef<SeenStrip | null>(null);
  const fullScreenOnRef = useRef(false);
  fullScreenOnRef.current = canFullScreen && maximized;
  useEffect(() => {
    const seen = seenStripRef.current;
    seenStripRef.current = {
      conversationId,
      selectedTabId,
      selectedSpaceKey,
      tabIds: new Set(tabs.map((tab) => tab.id)),
    };
    if (pendingRef.current !== null && pendingRef.current.conversationId !== conversationId)
      pendingRef.current = null;
    if (seen === null || seen.conversationId !== conversationId) return;
    // A selected space's tab that closes gives the screen back, unless another space takes its
    // place, as when the spaces code sees the space go.
    const closedSpace =
      seen.selectedSpaceKey !== null &&
      seen.selectedTabId !== selectedTabId &&
      !tabs.some((tab) => tab.id === seen.selectedTabId);
    if (closedSpace && selectedSpaceKey === null && fullScreenOnRef.current) leaveFullScreen();
    // This hook's own selection may land a render after it asked for it.
    const requested = requestedTabRef.current;
    if (selectedTabId === requested) requestedTabRef.current = null;
    const viewerPicked =
      selectedTabId !== seen.selectedTabId &&
      selectedTabId !== null &&
      selectedTabId !== requested &&
      (seen.tabIds.has(selectedTabId) || selectedTab?.openedBy !== "restore") &&
      tabs.some((tab) => tab.id === seen.selectedTabId);
    if (viewerPicked) {
      endPending();
      return;
    }
    const waiting = pendingRef.current;
    const target = waiting && tabs.find((tab) => spaceKeyOfTab(tab) === waiting.key);
    if (target) selectForSpaces(target.id);
  }, [
    tabs,
    selectedTab,
    selectedTabId,
    selectedSpaceKey,
    conversationId,
    endPending,
    selectForSpaces,
    leaveFullScreen,
  ]);

  const fullScreen = canFullScreen && maximized && selectedSpaceKey !== null;
  const renderSpace = spaceRail.render;
  return {
    render: (tab, selected, shown, toolbar) => {
      const key = spaceKeyOfTab(tab);
      if (key === null) return null;
      const tabFullScreen = selected && fullScreen;
      return renderSpace(key, {
        shown,
        fullScreen: tabFullScreen,
        toolbar: tabFullScreen ? toolbar : null,
      });
    },
    fullScreen,
    nameOf: (place) => (place.kind === "space" ? names.get(spaceTabKey(place)) : undefined),
    newTabSpaces: spaceRows,
  };
}
