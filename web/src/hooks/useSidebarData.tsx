import { replaceEqualDeep, useQueryClient } from "@tanstack/react-query";
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
  type ReactNode,
} from "react";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled } from "@/lib/capabilities";
import {
  DEFAULT_SIDEBAR_VIEW,
  readSidebarViewPreferences,
  sidebarBaseOrdering,
  writeSidebarViewPreferences,
  type SidebarShowField,
  type SidebarViewPreferences,
} from "@/lib/sidebarViewPreferences";
import { parseProjectSessionsQueryKey, recentlyCreatedSessions } from "@/lib/sessionListCache";
import { customSortOrder, isPinOrderUnit, sidebarSortBy } from "@/shell/sidebarNav";
import type { SessionFilter } from "@/lib/sessionFilterPreferences";
import {
  dedupeSessionRows,
  mergeScopeRows,
  type ScopeCacheData,
  sessionRowsPage,
} from "@/lib/sidebarData";
import {
  applyLocalElicitationResolutions,
  observeSessionPendingCounts,
  useLocalElicitationResolutions,
} from "@/lib/localElicitationResolutions";
import {
  sidebarConfig,
  SidebarConfigContext,
  PinCapacityContext,
  type SidebarConfig,
} from "@/lib/sidebarConfig";
import {
  filterSessionScope,
  sessionVisibility,
  viewerFromOwnedRows,
} from "@/lib/sessionVisibility";
import { useIdentityReady, useViewerId } from "./useViewerId";
import { sumPendingApprovals } from "@/lib/inbox";
import { useInterruptedRuns } from "./useInterruptedRuns";
import { useAutomationInbox } from "./useAutomationInbox";
import { useProactiveInbox } from "./useProactiveInbox";
import { useCommentInbox } from "./useCommentInbox";
import {
  usePinnedConversations,
  PINNED_CONVERSATIONS_KEY,
  type Conversation,
  type SessionSortBy,
  type useConversations,
} from "./useConversations";
import { useScopeCache } from "./useScopeCache";

export type SidebarListQuery = Pick<
  ReturnType<typeof useConversations>,
  "data" | "error" | "isError" | "isLoading" | "isFetching" | "isFetchingNextPage" | "hasNextPage"
> & { fetchNextPage: () => unknown; refetch?: () => unknown };

/** Apply `apply` to every page's rows; returns `data` itself when no row changed. */
function overlayPageRows(
  data: ScopeCacheData | undefined,
  apply: (rows: Conversation[]) => Conversation[],
): ScopeCacheData | undefined {
  if (!data) return data;
  let changed = false;
  const pages = data.pages.map((page) => {
    const rows = apply(page.data);
    if (rows === page.data) return page;
    changed = true;
    return { ...page, data: rows };
  });
  return changed ? { ...data, pages } : data;
}

/** Pinned-query counterpart of `overlayPageRows`. */
function overlayPinnedRows<Data extends { conversations: Conversation[] }>(
  data: Data | undefined,
  apply: (rows: Conversation[]) => Conversation[],
): Data | undefined {
  if (!data) return data;
  const conversations = apply(data.conversations);
  return conversations === data.conversations ? data : { ...data, conversations };
}

function useSidebarSources(config: SidebarConfig, identityReady: boolean) {
  const client = useQueryClient();
  const serverInfo = useServerInfo();
  const [storedView, setView] = useState(readSidebarViewPreferences);
  // The last saved view, so updates made in one commit build on each other.
  const latestView = useRef(storedView);
  const groupingUi = isFeatureEnabled(serverInfo, "sidebar_grouping_ui");
  const view = groupingUi ? storedView : DEFAULT_SIDEBAR_VIEW;
  const sortBy: SessionSortBy = sidebarSortBy(sidebarBaseOrdering(view));
  const customOrder = useMemo(
    () => (view.ordering === "custom" && view.custom ? customSortOrder(view.custom) : null),
    [view],
  );
  const updateView = useCallback(
    (patch: Partial<SidebarViewPreferences>) => {
      const previous = latestView.current;
      const next = { ...previous, ...patch };
      latestView.current = next;
      writeSidebarViewPreferences(next);
      if (sidebarBaseOrdering(next) !== sidebarBaseOrdering(previous)) {
        const nextSortBy = sidebarSortBy(sidebarBaseOrdering(next));
        // Clear the destination snapshots before observers switch to the selected order.
        for (const queryKey of [["conversations", "", false, null], ["project-sessions"]]) {
          void client.invalidateQueries({ queryKey, refetchType: "none" });
          void client.resetQueries({
            queryKey,
            predicate: ({ queryKey: key }) =>
              (key[0] === "conversations"
                ? (key[5] ?? "updated_at")
                : parseProjectSessionsQueryKey(key).sortBy) === nextSortBy,
          });
        }
        void client.resetQueries({ queryKey: PINNED_CONVERSATIONS_KEY });
      }
      setView(next);
    },
    [client],
  );
  const [selectedView, registerView] = useState<SessionFilter | null>(null);
  const viewNeedsShared = selectedView === "all" || selectedView === "shared";
  const sharedActive = config.sharedAvailable && (viewNeedsShared || config.inboxIncludesShared);
  const pinsIncludeShared = config.sharedAvailable && config.pinsIncludeShared;
  const mine = useScopeCache(
    "mine",
    config.mineRefreshMs,
    true,
    config.maxRefreshSessions,
    selectedView === "mine" || selectedView === "all" ? selectedView : null,
    config.sessionPageSize,
    sortBy,
  );
  const shared = useScopeCache(
    "shared",
    config.sharedRefreshMs,
    sharedActive,
    config.maxRefreshSessions,
    viewNeedsShared ? selectedView : null,
    config.sessionPageSize,
    sortBy,
  );
  const pinned = usePinnedConversations(pinsIncludeShared, config.pinCap);
  const [folders, setFolders] = useState<Map<string, Conversation[]>>(() => new Map());
  const registerFolder = useCallback((name: string, rows: Conversation[] | null) => {
    setFolders((previous) => {
      if (rows === null && !previous.has(name)) return previous;
      if (rows !== null && replaceEqualDeep(previous.get(name), rows) === previous.get(name))
        return previous;
      const next = new Map(previous);
      if (rows === null) next.delete(name);
      else next.set(name, rows);
      return next;
    });
  }, []);
  const [summaryWatches, setSummaryWatches] = useState<Map<string, string[]>>(() => new Map());
  const registerSummarySessions = useCallback((key: string, ids: string[] | null) => {
    setSummaryWatches((previous) => {
      if (ids === null && !previous.has(key)) return previous;
      if (ids !== null && replaceEqualDeep(previous.get(key), ids) === previous.get(key))
        return previous;
      const next = new Map(previous);
      if (ids === null) next.delete(key);
      else next.set(key, ids);
      return next;
    });
  }, []);
  const summarySessionIds = useMemo(
    () => [...new Set([...summaryWatches.values()].flat())].sort(),
    [summaryWatches],
  );
  const rawMineRows = useMemo(() => mine.data?.pages.flatMap((p) => p.data) ?? [], [mine.data]);
  const rawSharedRows = useMemo(
    () => (sharedActive ? (shared.data?.pages.flatMap((p) => p.data) ?? []) : []),
    [shared.data, sharedActive],
  );
  const pinnedRows = pinned.data?.conversations;
  const resolvedViewerId = useViewerId();
  // While /v1/me is retried, owner-level mine and folder rows with one owner name the viewer.
  const viewerId = useMemo(
    () =>
      resolvedViewerId ?? viewerFromOwnedRows([...rawMineRows, ...[...folders.values()].flat()]),
    [resolvedViewerId, rawMineRows, folders],
  );
  // Answers the server has not yet reflected are subtracted from the derived rows below.
  // Observation reads the raw counts, so the server's own count drops release them.
  const localResolutions = useLocalElicitationResolutions();
  const applyLocalResolutions = useCallback(
    (rows: Conversation[]) => applyLocalElicitationResolutions(rows, localResolutions),
    [localResolutions],
  );
  const rawLoadedRows = useMemo(
    () =>
      dedupeSessionRows([
        ...(pinnedRows ?? []),
        ...(sharedActive
          ? [...folders.values()].flat()
          : filterSessionScope([...folders.values()].flat(), "mine", viewerId)),
        ...rawMineRows,
        ...rawSharedRows,
      ]).filter((row) => !row.archived),
    [rawMineRows, rawSharedRows, pinnedRows, folders, sharedActive, viewerId],
  );
  useEffect(() => {
    observeSessionPendingCounts(rawLoadedRows);
  }, [rawLoadedRows]);
  const loadedRows = useMemo(
    () => applyLocalResolutions(rawLoadedRows),
    [applyLocalResolutions, rawLoadedRows],
  );
  const mineRows = useMemo(
    () => applyLocalResolutions(rawMineRows),
    [applyLocalResolutions, rawMineRows],
  );
  const sharedRows = useMemo(
    () => applyLocalResolutions(rawSharedRows),
    [applyLocalResolutions, rawSharedRows],
  );
  const mineData = useMemo(
    () => overlayPageRows(mine.data, applyLocalResolutions),
    [mine.data, applyLocalResolutions],
  );
  const sharedData = useMemo(
    () => overlayPageRows(shared.data, applyLocalResolutions),
    [shared.data, applyLocalResolutions],
  );
  const pinnedData = useMemo(
    () => overlayPinnedRows(pinned.data, applyLocalResolutions),
    [pinned.data, applyLocalResolutions],
  );
  // A session created in Custom's cutoff second looks like history by its
  // timestamp, so save it at the top while this tab still knows it is new.
  // Build on the latest save: the sidebar may have placed a fork this commit.
  useLayoutEffect(() => {
    const order = view.ordering === "custom" ? latestView.current.custom : undefined;
    if (!order) return;
    const saved = new Set(order.ids);
    const arrivals = loadedRows.filter(
      (row) =>
        row.created_at === order.since && recentlyCreatedSessions.has(row.id) && !saved.has(row.id),
    );
    if (arrivals.length > 0)
      updateView({ custom: { ...order, ids: [...arrivals.map((row) => row.id), ...order.ids] } });
  }, [view, loadedRows, updateView]);
  const inboxRows = useMemo(
    () =>
      config.inboxIncludesShared
        ? loadedRows
        : loadedRows.filter((row) => sessionVisibility(row, viewerId) === "mine"),
    [loadedRows, config.inboxIncludesShared, viewerId],
  );
  // The server's counts, before answers in flight are subtracted.
  const serverInboxRows = useMemo(
    () =>
      config.inboxIncludesShared
        ? rawLoadedRows
        : rawLoadedRows.filter((row) => sessionVisibility(row, viewerId) === "mine"),
    [rawLoadedRows, config.inboxIncludesShared, viewerId],
  );
  const comments = useCommentInbox(inboxRows);
  const automationInbox = useAutomationInbox(identityReady);
  const interruptedRuns = useInterruptedRuns(inboxRows);
  const proactiveInbox = useProactiveInbox(identityReady);
  const inboxCount =
    sumPendingApprovals(inboxRows) +
    comments.items.length +
    automationInbox.items.length +
    interruptedRuns.items.length +
    proactiveInbox.unreadCount;
  // The server stops counting unread suggestions at its limit.
  const inboxCountCapped = proactiveInbox.unreadCountCapped;
  const watchedIds = useMemo(() => loadedRows.map((row) => row.id), [loadedRows]);
  const mineCursor = mine.data?.pages.at(-1)?.last_id;
  const sharedCursor = shared.data?.pages.at(-1)?.last_id;
  const mineBoundary = mine.data?.boundary;
  const sharedBoundary = shared.data?.boundary;
  const merged = useMemo(
    () =>
      mergeScopeRows(
        mineRows,
        sharedRows,
        mine.hasNextPage,
        sharedActive && shared.hasNextPage,
        mineCursor,
        sharedCursor,
        sortBy,
        mineBoundary,
        sharedBoundary,
      ),
    [
      mineRows,
      sharedRows,
      mine.hasNextPage,
      shared.hasNextPage,
      sharedActive,
      mineCursor,
      sharedCursor,
      sortBy,
      mineBoundary,
      sharedBoundary,
    ],
  );
  const hasNextPage = mine.hasNextPage || (sharedActive && shared.hasNextPage);
  const { fetchNextPage: fetchMinePage } = mine;
  const { fetchNextPage: fetchSharedPage } = shared;
  const fetchNextPage = useCallback(async () => {
    // A load is one action, even when both scopes have another page.
    await Promise.allSettled([
      ...(mine.hasNextPage ? [fetchMinePage()] : []),
      ...(sharedActive && shared.hasNextPage ? [fetchSharedPage()] : []),
    ]);
  }, [mine.hasNextPage, fetchMinePage, sharedActive, shared.hasNextPage, fetchSharedPage]);
  const mixedData = useMemo(
    () =>
      mine.data || (sharedActive && shared.data)
        ? { pages: [sessionRowsPage(merged.rows, hasNextPage)], pageParams: [undefined] }
        : undefined,
    [mine.data, shared.data, sharedActive, merged.rows, hasNextPage],
  );
  // With Default grouping, All lists "Shared with me" above Sessions, so each
  // section can show every row its scope loaded. Lists mixing both scopes (other
  // groupings, the flag-off sidebar, the Inbox) stop where both are complete.
  const splitShared = groupingUi && view.grouping === "default";
  const allData = useMemo(
    () =>
      splitShared && mixedData
        ? { pages: [sessionRowsPage(merged.loaded, hasNextPage)], pageParams: [undefined] }
        : mixedData,
    [splitShared, mixedData, merged.loaded, hasNextPage],
  );
  const all: SidebarListQuery = {
    data: allData,
    hasNextPage,
    fetchNextPage,
    refetch: () =>
      Promise.allSettled([mine.refetch(), ...(sharedActive ? [shared.refetch()] : [])]),
    isLoading: mine.isLoading || (sharedActive && shared.isLoading),
    isFetching: mine.isFetching || (sharedActive && shared.isFetching),
    isFetchingNextPage: mine.isFetchingNextPage || (sharedActive && shared.isFetchingNextPage),
    isError: mine.isError || (sharedActive && shared.isError),
    error: mine.error ?? (sharedActive ? shared.error : null),
  };
  const mixed: SidebarListQuery = splitShared ? { ...all, data: mixedData } : all;
  const loadedData = useMemo(
    () =>
      mine.data !== undefined || (sharedActive && shared.data !== undefined)
        ? { pages: [sessionRowsPage(loadedRows)], pageParams: [undefined] }
        : undefined,
    [mine.data, shared.data, sharedActive, loadedRows],
  );
  const mineView = { ...mine, data: mineData };
  const sharedView = { ...shared, data: sharedData };
  // Only the session list shows the saved own list. Every other reader of the
  // lists above (agents, directories, inbox, notifications) waits for fetched rows.
  const savedMineData = useMemo(
    () => overlayPageRows(mine.savedData, applyLocalResolutions),
    [mine.savedData, applyLocalResolutions],
  );
  const savedAllData = useMemo(() => {
    if (!savedMineData) return undefined;
    const savedMerged = mergeScopeRows(
      savedMineData.pages.flatMap((page) => page.data),
      sharedRows,
      false,
      sharedActive && shared.hasNextPage,
      undefined,
      sharedCursor,
      sortBy,
      undefined,
      sharedBoundary,
    );
    const rows = splitShared ? savedMerged.loaded : savedMerged.rows;
    return { pages: [sessionRowsPage(rows, hasNextPage)], pageParams: [undefined] };
  }, [
    savedMineData,
    sharedRows,
    sharedActive,
    shared.hasNextPage,
    sharedCursor,
    sortBy,
    sharedBoundary,
    splitShared,
    hasNextPage,
  ]);
  const sessionList = savedMineData
    ? { mine: { ...mineView, data: savedMineData }, all: { ...all, data: savedAllData } }
    : { mine: mineView, all };
  return {
    config,
    view,
    updateView,
    sortBy,
    customOrder,
    identityReady,
    viewerId,
    resolvedViewerId,
    sharedAvailable: config.sharedAvailable,
    sharedActive,
    selectedView,
    registerView,
    pinsIncludeShared,
    mine: mineView,
    shared: sharedView,
    all,
    /** The Mine and All lists the sidebar shows, with the saved list standing in. */
    sessionList,
    splitShared,
    inbox: config.inboxIncludesShared ? mixed : mineView,
    pinned: { ...pinned, data: pinnedData },
    loadedRows,
    loadedData,
    serverLoadedRows: rawLoadedRows,
    inboxRows,
    serverInboxRows,
    inboxCount,
    inboxCountIncomplete: automationInbox.hasNextPage,
    inboxCountCapped,
    comments,
    automationInbox,
    interruptedRuns,
    proactiveInbox,
    watchedIds,
    summarySessionIds,
    registerSummarySessions,
    registerFolder,
    applyLocalResolutions,
    watermark: merged.watermark,
  };
}

export const SidebarDataContext = createContext<ReturnType<typeof useSidebarSources> | null>(null);

/** The loaded rows (`undefined` until the first list loads) behind `useLoadedConversations`. */
export interface LoadedRowsSnapshot {
  rows: readonly Conversation[] | undefined;
  isLoading: boolean;
}

interface SnapshotStore<T> {
  get: () => T;
  subscribe: (listener: () => void) => () => void;
  publish: (next: T) => void;
}

function createSnapshotStore<T>(initial: T, same: (a: T, b: T) => boolean): SnapshotStore<T> {
  let snapshot = initial;
  const listeners = new Set<() => void>();
  return {
    get: () => snapshot,
    subscribe: (listener) => {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    publish: (next) => {
      if (same(next, snapshot)) return;
      snapshot = next;
      for (const listener of listeners) listener();
    },
  };
}

type LoadedRowsStore = SnapshotStore<LoadedRowsSnapshot>;
const createLoadedRowsStore = (initial: LoadedRowsSnapshot): LoadedRowsStore =>
  createSnapshotStore(initial, (a, b) => a.rows === b.rows && a.isLoading === b.isLoading);

type SidebarData = ReturnType<typeof useSidebarSources>;
const SidebarDataStoreContext = createContext<SnapshotStore<SidebarData | null>>(
  createSnapshotStore<SidebarData | null>(null, Object.is),
);

/**
 * Select from the sidebar data (``null`` without a provider), re-rendering only
 * when the selection changes by ``isEqual``, not on every row update.
 */
export function useSidebarDataSelector<T>(
  select: (data: SidebarData | null) => T,
  isEqual: (a: T, b: T) => boolean = Object.is,
): T {
  const store = useContext(SidebarDataStoreContext);
  const last = useRef<{ source: SidebarData | null; select: unknown; value: T } | null>(null);
  const snapshot = () => {
    const source = store.get();
    const cached = last.current;
    if (cached && cached.source === source && cached.select === select) return cached.value;
    const next = select(source);
    const value = cached && isEqual(cached.value, next) ? cached.value : next;
    last.current = { source, select, value };
    return value;
  };
  return useSyncExternalStore(store.subscribe, snapshot);
}

const NO_LOADED_ROWS = createLoadedRowsStore({ rows: undefined, isLoading: false });
const LoadedRowsStoreContext = createContext<LoadedRowsStore>(NO_LOADED_ROWS);

export function SidebarDataProvider({
  children,
  config = sidebarConfig,
  identityReady = true,
}: {
  children: ReactNode;
  config?: SidebarConfig;
  identityReady?: boolean;
}) {
  const data = useSidebarSources(config, identityReady);
  const rows = data.loadedData === undefined ? undefined : data.loadedRows;
  const isLoading = data.loadedData === undefined && data.all.isLoading;
  const [rowsStore] = useState(() => createLoadedRowsStore({ rows, isLoading }));
  useLayoutEffect(() => rowsStore.publish({ rows, isLoading }), [rowsStore, rows, isLoading]);
  const [dataStore] = useState(() => createSnapshotStore<SidebarData | null>(data, Object.is));
  useLayoutEffect(() => dataStore.publish(data), [dataStore, data]);
  return (
    <SidebarConfigContext.Provider value={config}>
      <LoadedRowsStoreContext.Provider value={rowsStore}>
        <SidebarDataStoreContext.Provider value={dataStore}>
          <SidebarDataContext.Provider value={data}>
            <PinCapacityContext.Provider
              value={
                (data.pinned.data?.conversations.filter(isPinOrderUnit).length ?? 0) >=
                config.pinCap
              }
            >
              {children}
            </PinCapacityContext.Provider>
          </SidebarDataContext.Provider>
        </SidebarDataStoreContext.Provider>
      </LoadedRowsStoreContext.Provider>
    </SidebarConfigContext.Provider>
  );
}

export function IdentityAwareSidebarDataProvider({
  children,
  config = sidebarConfig,
}: {
  children: ReactNode;
  config?: SidebarConfig;
}) {
  const identityReady = useIdentityReady();
  return (
    <SidebarDataProvider config={config} identityReady={identityReady}>
      {children}
    </SidebarDataProvider>
  );
}

export function useSidebarData() {
  const value = useContext(SidebarDataContext);
  if (!value) throw new Error("SidebarDataProvider is required");
  return value;
}

/** Read shared rows without mounting another session-list query. */
export function useLoadedConversations() {
  const { loadedData: data, serverLoadedRows: serverRows, all } = useSidebarData();
  return { data, serverRows, isLoading: data === undefined && all.isLoading };
}

/**
 * Select from the loaded rows, re-rendering only when the selected value changes.
 * Reading the whole list re-renders on every row update, e.g. any session's turn
 * start or end. Without a SidebarDataProvider the rows are ``undefined``.
 */
export function useLoadedConversationsSelector<T>(select: (snapshot: LoadedRowsSnapshot) => T): T {
  const store = useContext(LoadedRowsStoreContext);
  return useSyncExternalStore(store.subscribe, () => select(store.get()));
}

/** One loaded row by id; re-renders only when that row changes. */
export function useLoadedConversation(id: string | null | undefined): Conversation | undefined {
  return useLoadedConversationsSelector((snapshot) =>
    id ? snapshot.rows?.find((row) => row.id === id) : undefined,
  );
}

/** Loaded rows when a SidebarDataProvider is mounted, else ``undefined``. */
export function useOptionalLoadedConversations() {
  return useContext(SidebarDataContext)?.loadedData;
}

/** The sidebar's viewer, inferred while `/v1/me` retries, else the resolved viewer. */
export function useSidebarViewerId(): string | null {
  const resolvedViewerId = useViewerId();
  return useContext(SidebarDataContext)?.viewerId ?? resolvedViewerId;
}

/** The sidebar's "Show" row metadata when a SidebarDataProvider is mounted, else none. */
export function useOptionalSidebarShow(): readonly SidebarShowField[] {
  return useContext(SidebarDataContext)?.view.show ?? DEFAULT_SIDEBAR_VIEW.show;
}

/** The caller's own sessions when a SidebarDataProvider is mounted, else ``undefined``. */
export function useOptionalMineSessions() {
  return useContext(SidebarDataContext)?.mine;
}

/** Register the mounted sidebar's persisted selection; unmount releases its demand. */
export function useSidebarView(view: SessionFilter) {
  const { registerView } = useSidebarData();
  useLayoutEffect(() => {
    registerView(view);
    return () => registerView(null);
  }, [view, registerView]);
}
