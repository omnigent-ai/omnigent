// The spaces shown beside a session, as tabs of its tabs sidebar. The spaces code's own panel
// state (`useSpaceRailTabState`) still decides which space shows and when it fills the screen,
// so space links, requests and the URL's full screen space work as they do in the classic
// sidebar; this hook keeps that state and the sidebar's tabs in step.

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
  planRefusedRepair,
  planSpaceTabsSync,
  spaceKeyOfTab,
  spaceTabKey,
  spaceTabPlace,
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

  // The session's shown spaces and its space tabs follow each other's changes.
  const seenRef = useRef<{ conversationId: string; seen: SpaceTabsSeen } | null>(null);
  const listedSignature = spaceRail.loading
    ? null
    : spaceRail.tabs.map((tab) => tab.key).join("\n");
  const tabsSignature = tabs.flatMap((tab) => spaceKeyOfTab(tab) ?? []).join("\n");
  const closeSpace = spaceRail.close;
  const newItems = spaceRail.newItems;
  const spaceRows = useMemo(() => newTabSpaces(newItems), [newItems]);
  // Hidden spaces are named only among the New tab page's rows.
  const namesRef = useRef(new Map<string, string>());
  namesRef.current = new Map([
    ...spaceRows.flatMap((row) =>
      row.id === undefined ? [] : [[spaceRailKey(row.id), row.label] as const],
    ),
    ...spaceRail.tabs.map((tab) => [tab.key, tab.label] as const),
  ]);
  // Spaces whose hide or show the server refused, by session, until that session's tabs are
  // repaired from its list; a refusal can arrive after the viewer moved to another session.
  const refusedRef = useRef(new Map<string, Set<string>>());
  const [refusals, setRefusals] = useState(0);
  const queryClient = useQueryClient();
  const refused = useCallback(
    (sessionId: string, key: string, message: string) => {
      toast.error(message);
      const keys = refusedRef.current.get(sessionId) ?? new Set<string>();
      refusedRef.current.set(sessionId, keys.add(key));
      setRefusals((count) => count + 1);
      invalidateSpaces(queryClient);
    },
    [queryClient],
  );
  useEffect(() => {
    if (pending || listedSignature === null) return;
    const split = (signature: string) => (signature === "" ? [] : signature.split("\n"));
    const listed = split(listedSignature);
    const tabKeys = split(tabsSignature);
    const refusedKeys = refusedRef.current.get(conversationId);
    if (refusedKeys !== undefined) {
      refusedRef.current.delete(conversationId);
      const repair = planRefusedRepair(refusedKeys, listed, tabKeys);
      for (const key of repair.restore) {
        const place = spaceTabPlace(key);
        if (place === null || place.id === undefined) continue;
        if (!store.restoreClosedSpaceTab(place.id))
          void store.open(
            { place },
            { opener: "restore", disposition: "background", position: "end" },
          );
      }
      const gone = repair.remove.flatMap((key) => spaceTabPlace(key)?.id ?? []);
      if (gone.length > 0) store.removeSpaceTabs(gone);
      // The repaired tabs are compared with the list on the next run, as the viewer's own would be.
      if (repair.restore.length > 0 || gone.length > 0) return;
    }
    const previous =
      seenRef.current?.conversationId === conversationId ? seenRef.current.seen : null;
    seenRef.current = { conversationId, seen: { listed, tabs: tabKeys } };
    const plan = planSpaceTabsSync(previous, listed, tabKeys);
    for (const key of plan.open) {
      const place = spaceTabPlace(key);
      if (place === null) continue;
      void store.open({ place }, { opener: "restore", disposition: "background", position: "end" });
    }
    const removed = plan.remove.flatMap((key) => {
      const place = spaceTabPlace(key);
      return place === null ? [] : [place.id];
    });
    if (removed.length > 0) store.removeSpaceTabs(removed);
    // Closing a tab hides its space here, or cancels the New space draft's build.
    const nameOf = (key: string) => namesRef.current.get(key) ?? "the space";
    for (const key of plan.hide) {
      const message = `Couldn't hide ${nameOf(key)} from this session`;
      closeSpace(key, { onHideFailed: () => refused(conversationId, key, message) });
    }
    for (const key of plan.show) {
      const spaceId = spaceIdFromRailKey(key);
      if (spaceId === null) {
        setSpaceDraft(conversationId, true);
        continue;
      }
      const message = `Couldn't show ${nameOf(key)} in this session`;
      showSpaceInSession({
        spaceId,
        sessionId: conversationId,
        shown: true,
        handlesActions: false,
      }).catch(() => refused(conversationId, key, message));
    }
  }, [
    pending,
    listedSignature,
    tabsSignature,
    conversationId,
    store,
    closeSpace,
    showSpaceInSession,
    refused,
    refusals,
  ]);

  // The viewer's own choice of a space tab is the spaces code's choice too.
  const syncedRef = useRef<string | null>(null);
  const selectSpace = spaceRail.select;
  const railSelected = spaceRail.selected;
  useEffect(() => {
    const marker = selectedSpaceKey === null ? null : `${conversationId}\n${selectedSpaceKey}`;
    if (marker === syncedRef.current) return;
    syncedRef.current = marker;
    if (selectedSpaceKey !== null && selectedSpaceKey !== railSelected)
      selectSpace(selectedSpaceKey);
  }, [conversationId, selectedSpaceKey, railSelected, selectSpace]);

  // And the spaces code's choice, from a request or a link, selects its tab.
  useEffect(() => {
    const request = showRequestRef.current;
    // A request made in this commit's effects waits for the render with its choice.
    if (request === null || request.sequence !== renderedRequest || railSelected === null) return;
    const target = tabs.find((tab) => spaceKeyOfTab(tab) === railSelected);
    const current = store.selectedTabId();
    // The viewer chose another tab meanwhile: theirs stands.
    if (current !== request.from && current !== target?.id) {
      showRequestRef.current = null;
      return;
    }
    if (target === undefined) return;
    showRequestRef.current = null;
    syncedRef.current = `${conversationId}\n${railSelected}`;
    if (current !== target.id) store.select(target.id);
  }, [renderedRequest, railSelected, tabs, store, conversationId]);

  const fullScreen = canFullScreen && maximized && selectedSpaceKey !== null;
  const names = new Map(spaceRail.tabs.map((tab) => [tab.key, tab.label]));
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
