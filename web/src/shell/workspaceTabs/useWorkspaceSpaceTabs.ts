// Keeps the spaces code's panel state (`useSpaceRailTabState`), which still decides which space
// shows and when it fills the screen, in step with the tabs sidebar's space tabs.

import { type ReactNode, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";

import { useSpaceRailTabState } from "@/spaces/ui/SpaceRailTabs";
import { invalidateSpaces, useShowSpaceInSession } from "@/spaces/ui/spaceQueries";
import { setSpaceDraft } from "@/spaces/ui/spaceDrafts";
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
  render: (tab: WorkspaceTab, selected: boolean, toolbar: HTMLElement | null) => ReactNode;
  /** Whether the selected tab is a space filling the window, which shows alone. */
  fullScreen: boolean;
  /** A space's name, for its tab's title; undefined until the session's spaces load. */
  nameOf: (place: WorkspacePlace) => string | undefined;
  /** New space, and the spaces the session can show, for the New tab page. */
  newTabSpaces: readonly NewTabSpace[];
}

interface ShowRequest {
  /** The tab selected when the spaces code asked to show its chosen space. */
  from: TabId | null;
  /** Counts the requests, so one is taken only in a render that has its choice. */
  sequence: number;
}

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

  // The spaces code shows its chosen space by asking for it; the tab is selected once both the
  // choice has rendered and the tab exists, which can take a render or two after the request.
  const showRequestRef = useRef<ShowRequest | null>(null);
  const requestCountRef = useRef(0);
  const [renderedRequest, setRenderedRequest] = useState(0);
  const onShow = useCallback(() => {
    const sequence = ++requestCountRef.current;
    showRequestRef.current = { from: store.selectedTabId(), sequence };
    setRenderedRequest(sequence);
  }, [store]);

  const spaceRail = useSpaceRailTabState(conversationId, {
    readOnly,
    showing: selectedSpaceKey !== null,
    onShow,
    onReveal,
    // A drawer or a grid cell can't fill the window, so its spaces always show docked.
    maximized: canFullScreen && maximized,
    onMaximizedChange: (next, options) => {
      if (!canFullScreen || next === maximized) return;
      if (next && options?.keepSidebar && onMaximizeKeepingSidebar) onMaximizeKeepingSidebar();
      else onToggleMaximized();
    },
    routed,
    panelOpen: open,
  });

  // The session's shown spaces and its space tabs follow each other's changes. Until a list
  // arrives (still loading, or the first fetch failed) saved space tabs are left alone.
  const seenRef = useRef<{ conversationId: string; seen: SpaceTabsSeen } | null>(null);
  // The space tab selection last told to the spaces code, or taken from it.
  const syncedRef = useRef<string | null>(null);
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
      void store
        .open({ place }, { opener: "restore", disposition: "background", position: "end" })
        .then((result) => {
          if (!result.ok && "reason" in result)
            toast.error(`Couldn't open a tab for ${name}. ${result.reason}`);
        });
    },
    [store],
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
    if (removed.length > 0) {
      store.removeSpaceTabs(removed);
      // The spaces code asked to show a space, such as the one built from the New space draft
      // being removed: the tab the strip lands on meanwhile isn't told to it, so its request wins.
      const landed = store.selectedTab();
      const landedKey = landed ? spaceKeyOfTab(landed) : null;
      if (landedKey !== null && showRequestRef.current !== null)
        syncedRef.current = `${conversationId}\n${landedKey}`;
    }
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
  ]);

  const selectSpaceRef = useRef(spaceRail.select);
  selectSpaceRef.current = spaceRail.select;
  const railSelected = spaceRail.selected;

  // The spaces code's choice, from a request or a link, selects its tab. Runs before the strip's
  // own choice is told to it below, so a pick the strip made meanwhile can't undo the request.
  useEffect(() => {
    const request = showRequestRef.current;
    // A request made in this commit's effects waits for the render with its choice.
    if (request === null || request.sequence !== renderedRequest || railSelected === null) return;
    const target = tabs.find((tab) => spaceKeyOfTab(tab) === railSelected);
    const current = store.selectedTabId();
    // The viewer chose another tab meanwhile: theirs stands. A tab the strip picked for itself,
    // where none was selected or the selected one went (as on first load), isn't their choice.
    const fromStays = request.from !== null && tabs.some((tab) => tab.id === request.from);
    if (fromStays && current !== request.from && current !== target?.id) {
      showRequestRef.current = null;
      return;
    }
    if (target === undefined) return;
    showRequestRef.current = null;
    syncedRef.current = `${conversationId}\n${railSelected}`;
    if (current !== target.id) store.select(target.id);
    // On the selected tab too, so a viewer's pick while the request waits for its tab ends it.
  }, [renderedRequest, railSelected, tabs, store, conversationId, selectedTabId]);

  // The viewer's own choice of a space tab is the spaces code's choice too, once no request of its
  // own is waiting for its tab.
  useEffect(() => {
    // The store moved on since this render, such as a removal landing; the next render tells.
    if (store.selectedTabId() !== selectedTabId) return;
    if (showRequestRef.current !== null) return;
    const marker = selectedSpaceKey === null ? null : `${conversationId}\n${selectedSpaceKey}`;
    if (marker === syncedRef.current) return;
    syncedRef.current = marker;
    if (selectedSpaceKey !== null && selectedSpaceKey !== railSelected)
      selectSpaceRef.current(selectedSpaceKey);
  }, [conversationId, selectedSpaceKey, railSelected, store, selectedTabId]);

  const fullScreen = canFullScreen && maximized && selectedSpaceKey !== null;
  const renderSpace = spaceRail.render;
  return {
    render: (tab, selected, toolbar) => {
      const key = spaceKeyOfTab(tab);
      if (key === null) return null;
      const tabFullScreen = selected && fullScreen;
      return renderSpace(key, {
        fullScreen: tabFullScreen,
        toolbar: tabFullScreen ? toolbar : null,
      });
    },
    fullScreen,
    nameOf: (place) => (place.kind === "space" ? names.get(spaceTabKey(place)) : undefined),
    newTabSpaces: spaceRows,
  };
}
