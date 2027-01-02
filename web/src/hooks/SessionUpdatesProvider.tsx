import { SidebarDataContext } from "./useSidebarData";
import {
  ARCHIVED_PROJECT_NAMES_KEY,
  type Conversation,
  PINNED_CONVERSATIONS_KEY,
  type PinnedConversationsResult,
  type ProjectSummary,
} from "./useConversations";
// App-level wiring for the `WS /v1/sessions/updates` push stream.
//
// Mounted once near the app root. It:
//   1. opens the shared session-updates WebSocket for the tab's lifetime,
//   2. derives the watch-set from whatever conversation ids are currently
//      cached across the sidebar's `["conversations", ...]` query variants,
//      and pushes it to the socket, and
//   3. applies incoming snapshot/changed/removed frames back into that cache
//      — patching field changes (status, runner, title, …) in place and
//      falling back to a paced refetch of only the lists whose membership a
//      change may have moved, which the server's list shape can't reconstruct
//      locally.
//
// This replaces the old 4 s list poll; `useConversations` keeps low-rate
// HTTP reconciliation so new sessions from other tabs / CLIs are still
// discovered while the socket handles watched-row freshness.

import {
  type ReactNode,
  createContext,
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
} from "react";
import { hashKey, type QueryClient, useQueryClient } from "@tanstack/react-query";
import { reducedUiPollingEnabled, subscribeServerInfo } from "@/lib/capabilities";
import { getCurrentUserId } from "@/lib/identity";
import { useActiveConversationId } from "@/hooks/useActiveConversationId";
import { useReducedUiPolling } from "@/hooks/useReducedUiPolling";
import {
  childSessionsQueryKey,
  refreshChildSessions,
  type ChildSessionInfo,
} from "@/hooks/useChildSessions";
import {
  isSessionArchiving,
  isSessionDeleting,
  markRecentlyCreated,
  withMoveTombstone,
  withPendingTitle,
} from "@/hooks/useConversations";
import { muteReadMarker, onMuteRecheck, reconcileMuteLabel } from "@/lib/sessionMute";
import { sessionBelongsToProject } from "@/shell/sidebarNav";
import { compareSessionRows } from "@/lib/sidebarData";
import {
  type ConversationsInfiniteData,
  type MembershipChange,
  type SessionListWireItem,
  collectConversationIds,
  filtersFromConversationQueryKey,
  filtersFromProjectQueryKey,
  insertNewRowsIntoPages,
  LIST_ROW_QUERY_ROOTS,
  mergeItemsIntoPages,
  nullsToUndefined,
  parseProjectSessionsQueryKey,
  refreshRecentlyCreated,
  removeIdsFromPages,
  settleOpenSessionRow,
  unmarkRecentlyCreated,
} from "@/lib/sessionListCache";
import { createListReconcileScheduler } from "@/lib/listReconcileScheduler";
import {
  type CachedList,
  listReconcileTargets,
  projectNamesResolver,
} from "@/lib/listReconcileTargets";
import { resolveModalHost, sessionRoutingHostId } from "@/lib/sessionHost";
import { sessionVisibility } from "@/lib/sessionVisibility";
import { sessionUpdatesSocket } from "@/lib/sessionUpdatesSocket";
import { SERVER_MAX_WATCHED } from "@/lib/sharedSessionUpdates";
import { forgetStreamLiveness, noteStreamLiveness } from "@/lib/livenessLedger";
import { noteStreamPendingState } from "@/lib/pendingStateLedger";
import { isTempConvId } from "@/lib/tempConversationId";

// Coalesce bursts of watch-set recomputes into one push. 250 ms is short
// enough to feel live, long enough to batch the flurry of cache writes a
// single frame can trigger.
const DEBOUNCE_MS = 250;

/** Rows in the current connection's latest snapshot, after the server's watch cap. */
export const StreamedSessionIdsContext = createContext<ReadonlySet<string>>(new Set());

/**
 * How long an unchanged sub-agent row stops snapshots from refetching its
 * parent's child list, which bounds how long a missed new sibling stays hidden.
 */
export const CHILD_ROW_RECHECK_MS = 5 * 60_000;

/** Query hash of the Archived view's project-picker scan. */
const ARCHIVED_PROJECT_NAMES_HASH = hashKey(ARCHIVED_PROJECT_NAMES_KEY);

/** Ids every page of a list holds. */
function listIds(data: ConversationsInfiniteData | undefined): Set<string> {
  return new Set(collectConversationIds([data]));
}

/**
 * Overlay wire items onto every cached session list: each `["conversations", ...]`
 * variant and each project folder's own `["project-sessions", ...]` list.
 *
 * @param queryClient - The app QueryClient.
 * @param items - Wire items from a snapshot/changed frame.
 * @param activeId - The open session, which is never inserted when it is
 *   another user's, and never counts as a new session.
 * @param snapshotArchived - Last streamed archived flag per session, so a
 *   frozen Archived snapshot row reports its flip only once.
 * @returns Query hashes of the lists the local patch couldn't settle, which
 *   need a server refetch.
 */
function applyItemsToCache(
  queryClient: QueryClient,
  items: SessionListWireItem[],
  activeId: string | undefined,
  viewerId: string | null | undefined,
  snapshotArchived: Map<string, boolean>,
  ticketOnlyIds: ReadonlySet<string>,
  discoveredIds: ReadonlySet<string>,
): Set<string> {
  // Frames are full rows with explicit nulls; convert null → undefined so a
  // cleared field overlays the cache in the same shape GET /v1/sessions
  // produces (absent), without tripping the permission_level === null sentinel.
  const itemsById = new Map<string, SessionListWireItem>();
  // The server re-reads a row just before pushing it, so it counts as read on arrival.
  const readMarker = muteReadMarker();
  for (const item of items) {
    if (isSessionDeleting(item.id)) continue;
    // A kept-alive row's own copy stands in once no cache holds the row, so it
    // follows the stream too, or a remote move would restore it where it was.
    // It takes the server's row: reads overlay pending writes, which a failed
    // archive or move must not leave behind in it.
    refreshRecentlyCreated(nullsToUndefined(item));
    itemsById.set(
      item.id,
      nullsToUndefined(
        reconcileMuteLabel(
          withPendingTitle(
            withMoveTombstone(isSessionArchiving(item.id) ? { ...item, archived: true } : item),
          ),
          readMarker,
        ),
      ),
    );
  }
  // The open session is always in the watch-set, so its row arrives with every
  // snapshot whether or not the server lists it. Another user's open session
  // (e.g. opened by a link shared only through a group) is never inserted: list
  // membership is the server's call, re-read on an access_changed frame or when
  // the session's permission changes.
  const activeItem = activeId === undefined ? undefined : itemsById.get(activeId);
  const excludedFromDiscovery = (id: string) => ticketOnlyIds.has(id) && !discoveredIds.has(id);
  const skipInsert = (id: string) =>
    excludedFromDiscovery(id) ||
    isSessionDeleting(id) ||
    (id === activeId &&
      activeItem !== undefined &&
      sessionVisibility(
        { owner: activeItem.owner, permission_level: activeItem.permission_level ?? null },
        viewerId ?? null,
      ) === "shared");
  const foundAnywhere = new Set<string>();
  const lists: CachedList[] = [];
  const changes = new Map<string, MembershipChange>();
  const noteChanges = (listChanges: Map<string, MembershipChange>) => {
    for (const [id, change] of listChanges) {
      const seen = changes.get(id);
      if (seen) for (const field of change.fields) seen.fields.add(field);
      else changes.set(id, { row: change.row, fields: new Set(change.fields) });
    }
  };
  // A frozen Archived snapshot row still says archived after a streamed unarchive.
  // Report that flip only when the stream's archived value changes, not on every frame.
  const noteSnapshotChanges = (listChanges: Map<string, MembershipChange>) => {
    for (const [id, change] of listChanges) {
      const fields = new Set(change.fields);
      if (fields.has("archived") && snapshotArchived.get(id) === (change.row.archived === true)) {
        fields.delete("archived");
      }
      if (fields.size > 0) noteChanges(new Map([[id, { row: change.row, fields }]]));
    }
  };
  const entries = queryClient.getQueriesData<ConversationsInfiniteData>({
    queryKey: ["conversations"],
  });
  for (const [key, data] of entries) {
    const filters = filtersFromConversationQueryKey(key, queryClient.getQueryData(["projects"]));
    const snapshot =
      queryClient.getQueryCache().find({ queryKey: key, exact: true })?.meta?.snapshot === true;
    const {
      data: merged,
      found,
      needsRefetch,
      changes: listChanges,
    } = mergeItemsIntoPages(data, itemsById, filters);
    for (const id of found) foundAnywhere.add(id);
    if (snapshot) noteSnapshotChanges(listChanges);
    else noteChanges(listChanges);
    // The Archived scope is read for membership but never patched or inserted into.
    if (key[4] === "archived") {
      // A snapshot never refetches, so its frozen rows can't ask for one.
      lists.push({
        queryHash: hashKey(key),
        filters,
        ids: listIds(data),
        needsRefetch: needsRefetch && !snapshot,
      });
      continue;
    }
    // Surface a brand-new watched session (a create here or elsewhere, a share)
    // at the top now, instead of after the debounced refetch (which lags the
    // search index). An unfiled row is fully placed → mark it found so it skips
    // that refetch. A filed row is placed by its folder's own list below; while
    // no cached folder list takes it, it stays missing so its folder still
    // reconciles via the scheduled refetch.
    const missingHere = new Map([...itemsById].filter(([id]) => !found.has(id)));
    const { data: next, inserted } = insertNewRowsIntoPages(
      merged,
      missingHere,
      filters,
      skipInsert,
      viewerId,
    );
    for (const row of inserted) {
      if (row.project_id == null) foundAnywhere.add(row.id);
      // Keep the new row in the list-fetch until the search index catches up,
      // so the create-path refetch (or any reconcile) can't drop it before it's
      // queryable — otherwise it flashes in and out. Mirrors the delete tombstone.
      markRecentlyCreated(row);
    }
    if (next !== data) queryClient.setQueryData(key, next);
    lists.push({ queryHash: hashKey(key), filters, ids: listIds(next), needsRefetch });
  }
  // Each project folder fetches its own ["project-sessions", <name>] list, so
  // streamed field updates (pending_elicitations_count → "Needs response",
  // status, runner_online, …) must overlay those caches too — otherwise a
  // filed session's row stays frozen at fetch time. Each unsearched folder
  // cache retains its own live or archived slice.
  const projectEntries = queryClient.getQueriesData<ConversationsInfiniteData>({
    queryKey: ["project-sessions"],
  });
  const projects = queryClient.getQueryData<ProjectSummary[]>(["projects"]);
  for (const [key, data] of projectEntries) {
    const filters = filtersFromProjectQueryKey(key);
    const {
      data: merged,
      found,
      needsRefetch,
      changes: listChanges,
    } = mergeItemsIntoPages(data, itemsById, filters);
    for (const id of found) foundAnywhere.add(id);
    noteChanges(listChanges);
    // Insert sessions newly filed under this folder (a create, a fork, a remote
    // move) at their sort positions now instead of on its next refetch; the
    // archived slice takes none. The keep-alive holds each one while the folder's
    // fetch lags the write. It covers only the first page, so one sorting below
    // that page stays missing and the folder refetches.
    const { project: folderName, sortBy } = parseProjectSessionsQueryKey(key);
    const folder = {
      id: projects?.find((p) => p.name === folderName)?.id ?? null,
      name: folderName,
    };
    const missingHere = new Map(
      [...itemsById].filter(
        ([id, wire]) => !found.has(id) && sessionBelongsToProject(wire, folder, viewerId ?? null),
      ),
    );
    const { data: next, inserted } = insertNewRowsIntoPages(
      merged,
      missingHere,
      filters,
      skipInsert,
      viewerId,
      (a, b) => compareSessionRows(a, b, sortBy),
    );
    for (const row of inserted) {
      foundAnywhere.add(row.id);
      markRecentlyCreated(row);
    }
    if (next !== data) queryClient.setQueryData(key, next);
    lists.push({
      queryHash: hashKey(key),
      filters,
      folder: folderName,
      ids: listIds(next),
      needsRefetch,
    });
  }
  queryClient.setQueryData<PinnedConversationsResult>(PINNED_CONVERSATIONS_KEY, (previous) => {
    if (!previous) return previous;
    let changed = false;
    const conversations = previous.conversations
      .map((row) => {
        const item = itemsById.get(row.id);
        if (!item) return row;
        foundAnywhere.add(row.id);
        changed = true;
        // Keep optimistic standalone pins; family updates carry canonical labels.
        return {
          ...row,
          ...item,
          labels:
            row.family || item.family
              ? (item.labels ?? row.labels)
              : {
                  ...(item.labels ?? row.labels),
                  ["omnigent.pinned"]: row.labels["omnigent.pinned"],
                },
        };
      })
      .filter(
        (row) => !row.archived && (row.family?.pinned || row.labels["omnigent.pinned"] != null),
      );
    return changed ? { ...previous, conversations } : previous;
  });
  // The open session's fetched sidebar row sits outside every list, so a remote
  // change (archive, rename, an approval) reaches it only here.
  for (const item of itemsById.values()) settleOpenSessionRow(queryClient, item.id, item);

  // A watched id absent from every page is a new session whose sort position
  // can't be placed locally. Sub-agent children are watched for their tree
  // views, but no list ever holds them. The open session's updated_at bumps on
  // open before the initial list fetch returns, so it can look missing without
  // being new; useSession covers it and ActiveChatOverride keeps it listed.
  const newRows = new Map<string, Conversation>();
  for (const item of itemsById.values()) {
    if (
      excludedFromDiscovery(item.id) ||
      item.parent_session_id != null ||
      foundAnywhere.has(item.id) ||
      item.id === activeId
    ) {
      continue;
    }
    newRows.set(item.id, {
      object: "conversation",
      title: null,
      created_at: 0,
      updated_at: 0,
      labels: {},
      permission_level: null,
      ...item,
    });
  }
  for (const item of itemsById.values()) {
    if (item.archived !== undefined) snapshotArchived.set(item.id, item.archived === true);
  }
  const targets = listReconcileTargets({
    lists,
    changes,
    newRows,
    projectNamesOf: projectNamesResolver(queryClient.getQueryData<ProjectSummary[]>(["projects"])),
    viewerId: viewerId ?? null,
  });
  for (const { row, fields } of changes.values()) {
    // Archiving, unarchiving or refiling an archived session elsewhere can add
    // or remove a project from the Archived view's picker.
    if (fields.has("archived") || (fields.has("project") && row.archived === true)) {
      targets.add(ARCHIVED_PROJECT_NAMES_HASH);
    }
  }
  return targets;
}

/** Query hashes of the caches holding a session's row: list pages, Pinned, and its fetched row. */
function queriesHoldingSession(queryClient: QueryClient, id: string): Set<string> {
  const cache = queryClient.getQueryCache();
  const hashes = new Set<string>();
  for (const root of LIST_ROW_QUERY_ROOTS) {
    for (const query of cache.findAll({ queryKey: [root] })) {
      const data = query.state.data as ConversationsInfiniteData | undefined;
      if (data?.pages.some((page) => page.data.some((row) => row.id === id))) {
        hashes.add(query.queryHash);
      }
    }
  }
  const pinned = cache.find<PinnedConversationsResult>({
    queryKey: PINNED_CONVERSATIONS_KEY,
    exact: true,
  });
  if (pinned?.state.data?.conversations.some((row) => row.id === id)) {
    hashes.add(pinned.queryHash);
  }
  const backfill = cache.find({ queryKey: ["conversation-backfill", id], exact: true });
  if (backfill?.state.data) hashes.add(backfill.queryHash);
  return hashes;
}

/**
 * Remove ids from every cached `["conversations", ...]` variant.
 *
 * @param queryClient - The app QueryClient.
 * @param ids - Conversation ids to evict.
 * @returns Query hashes of the lists that dropped a row, which refetch to fill
 *   the gap.
 */
function removeIdsFromCache(queryClient: QueryClient, ids: string[]): Set<string> {
  const idSet = new Set(ids);
  const removedFrom = new Set<string>();
  // Both the global lists and each project folder's own list (same page shape).
  for (const queryKey of [["conversations"], ["project-sessions"]]) {
    const entries = queryClient.getQueriesData<ConversationsInfiniteData>({ queryKey });
    for (const [key, data] of entries) {
      const { data: next, removed } = removeIdsFromPages(data, idSet);
      if (removed) {
        queryClient.setQueryData(key, next);
        removedFrom.add(hashKey(key));
      }
    }
  }
  // A deleted archived session can take its project's last member with it.
  if (removedFrom.size > 0) removedFrom.add(ARCHIVED_PROJECT_NAMES_HASH);
  return removedFrom;
}

/**
 * Open the session-updates stream and keep the conversations cache in sync
 * with it for as long as the app is mounted.
 *
 * @param children - The app subtree.
 */
export function SessionUpdatesProvider({ children }: { children: ReactNode }) {
  const reducedPolling = useReducedUiPolling();
  const reducedPollingRef = useRef(reducedPolling);
  reducedPollingRef.current = reducedPolling;
  const queryClient = useQueryClient();
  const [streamedIds, setStreamedIds] = useState<ReadonlySet<string>>(new Set());
  // Retain card-only exclusions until a local list, route or child list names the id.
  const ticketOnlyIdsRef = useRef(new Set<string>());
  const sidebarData = useContext(SidebarDataContext);
  const identityReady = sidebarData?.identityReady ?? true;
  const sidebarIds = sidebarData?.watchedIds;
  const summarySessionIds = sidebarData?.summarySessionIds;
  const summarySessionIdsRef = useRef(summarySessionIds);
  summarySessionIdsRef.current = summarySessionIds;
  const summaryOnlyIdsRef = useRef(new Set<string>());
  const sidebarIdsRef = useRef(sidebarIds);
  sidebarIdsRef.current = sidebarIds;

  // Last comments fingerprint (`count:updated_at`) seen per session id.
  // A frame whose fingerprint differs from the recorded one means a comment
  // was added, edited, addressed, or deleted somewhere else (another user,
  // the agent's update_comment tool), so the cached comment list is stale.
  // First sight of a session also invalidates: a mutation landing between
  // the comments query's fetch and the socket's first frame would otherwise
  // be swallowed as "baseline" and never surface (a real race on page load
  // when the WS connects slowly). The map survives reconnects so the next
  // snapshot catches changes missed while disconnected.
  const commentsFingerprintsRef = useRef(new Map<string, string>());

  // Last streamed row (as JSON) per sub-agent and when it was recorded; snapshots
  // refetch a parent's child list only for new, changed or expired rows.
  // Cleared on disconnect, so the snapshot after a reconnect refetches every list.
  const childRowFingerprintsRef = useRef(new Map<string, { row: string; at: number }>());

  // Last streamed archived flag per session, for the frozen Archived snapshot.
  const snapshotArchivedRef = useRef(new Map<string, boolean>());

  // Last permission level streamed for the open session, so a change to it
  // (a share upgraded or revoked) reconciles list membership.
  const activePermissionRef = useRef<{ id: string; level: number | null } | null>(null);

  // The frame handler is installed once (effect deps are [queryClient]) but
  // the active route changes over the socket's lifetime. Keep the current
  // active id in a ref so the handler always reads the latest without
  // re-subscribing the socket on every navigation.
  const activeId = useActiveConversationId();
  const activeIdRef = useRef(activeId);
  activeIdRef.current = activeId;

  // Recompute the watch-set from the cache and push it to the socket.
  // setWatched no-ops when the id-set is unchanged, so in-place field
  // patches (and navigation between already-watched sessions) don't bounce
  // a new watch-set back to the server.
  const pushWatched = useCallback(() => {
    const entries = queryClient.getQueriesData<ConversationsInfiniteData>({
      queryKey: ["conversations"],
    });
    // Project folders fetch their members into their own caches; include those
    // ids so the server streams liveness (e.g. pending-elicitation "Needs
    // response") for filed sessions that aren't in the global loaded window.
    const projectEntries = queryClient.getQueriesData<ConversationsInfiniteData>({
      queryKey: ["project-sessions"],
    });
    const ids = sidebarIdsRef.current
      ? [...sidebarIdsRef.current]
      : collectConversationIds([...entries, ...projectEntries].map(([, data]) => data));
    // Union in the open session. A directly-opened child / sub-agent
    // session is filtered out of the sidebar list, so it's absent from
    // every cached conversations page and wouldn't otherwise be watched —
    // leaving the open-session view with no streamed liveness for it.
    // Adding it here makes the stream push runner_online / host_online for
    // the open session even when it's off-sidebar.
    const active = activeIdRef.current;
    if (active && !ids.includes(active)) ids.push(active);
    for (const id of ids) ticketOnlyIdsRef.current.delete(id);
    // Mounted ticket cards and readable checks share fetched session rows.
    // Ignore inactive queries so leaving the board also releases its watches.
    for (const query of queryClient
      .getQueryCache()
      .findAll({ queryKey: ["conversation-backfill"] })) {
      const id = query.queryKey[1];
      if (
        reducedPollingRef.current &&
        query.meta?.sessionUpdates &&
        query.isActive() &&
        typeof id === "string" &&
        !ids.includes(id)
      ) {
        ids.push(id);
        ticketOnlyIdsRef.current.add(id);
      }
    }
    // Include all child session ids from the sub-agent tree caches so the
    // server streams status changes for them. When a child's changed frame
    // arrives below, we invalidate its parent's child_sessions query key,
    // giving the tree views push-style freshness without polling.
    const childEntries = queryClient.getQueriesData<ChildSessionInfo[]>({
      queryKey: ["conversation"],
    });
    for (const [key, childSessions] of childEntries) {
      // Only ["conversation", <id>, "child_sessions"] entries carry child lists.
      if (Array.isArray(key) && key[2] === "child_sessions" && Array.isArray(childSessions)) {
        for (const child of childSessions) {
          ticketOnlyIdsRef.current.delete(child.id);
          if (!ids.includes(child.id)) ids.push(child.id);
        }
      }
    }
    // Roster-only rows receive updates without being discovered as new list members.
    if (summarySessionIdsRef.current?.length) {
      const listed = new Set(ids);
      summaryOnlyIdsRef.current = new Set(
        summarySessionIdsRef.current.filter((id) => !listed.has(id)),
      );
      ids.push(...summaryOnlyIdsRef.current);
    } else {
      summaryOnlyIdsRef.current.clear();
    }
    const prioritized = [
      ...new Set([...(active ? [active] : []), ...(summarySessionIdsRef.current ?? []), ...ids]),
    ];
    sessionUpdatesSocket.setWatched(
      prioritized.filter((id) => !isTempConvId(id)).slice(0, SERVER_MAX_WATCHED),
    );
  }, [queryClient]);

  // Navigating to an off-sidebar child changes the open session without
  // touching the conversations cache, so the cache subscription below
  // won't fire. Re-push on activeId change so the open session joins the
  // watch-set (and an already-watched id no-ops via setWatched).
  useEffect(() => {
    pushWatched();
  }, [pushWatched, activeId, sidebarIds, summarySessionIds, reducedPolling]);

  // Start on identity alone so a slow or failing list cannot delay pushes. The
  // first successful own list latches the modal host; routing refreshes only if
  // its key changes. An error settle must not latch (it would pin a null key).
  useEffect(() => {
    if (!identityReady) return;
    let cacheUnsub: (() => void) | null = null;
    const tryResolveAndStart = (): boolean => {
      // Only the user's own unarchived, unfiltered list decides the modal host:
      // shared, archived, search and project rows are not this user's home hosts.
      const ownLists = queryClient
        .getQueryCache()
        .getAll()
        .filter(
          (q) =>
            Array.isArray(q.queryKey) &&
            q.queryKey[0] === "conversations" &&
            q.queryKey[1] === "" &&
            q.queryKey[2] === false &&
            q.queryKey[3] == null &&
            (q.queryKey[4] == null || q.queryKey[4] === "mine") &&
            q.state.status === "success",
        );
      if (ownLists.length === 0) return false;
      // The unfiltered list also holds shared rows; only the viewer's own count.
      const viewerId = getCurrentUserId();
      const ownHostIds = ownLists.flatMap((q) => {
        const pages = (q.state.data as ConversationsInfiniteData | undefined)?.pages ?? [];
        return pages.flatMap((page) =>
          page.data
            .filter((row) => sessionVisibility(row, viewerId) === "mine")
            .map((row) => sessionRoutingHostId(row.host_id, row.labels)),
        );
      });
      resolveModalHost(ownHostIds.filter((id): id is string => id !== null));
      sessionUpdatesSocket.refreshRouting();
      return true;
    };
    // Already succeeded (cache warm from a prior mount)? Latch immediately.
    // Otherwise wait for the first success, then latch once and unsubscribe.
    const latched = tryResolveAndStart();
    // After the latch attempt, so a warm cache opens the socket on the final key.
    sessionUpdatesSocket.start();
    if (!latched) {
      cacheUnsub = queryClient.getQueryCache().subscribe(() => {
        if (tryResolveAndStart()) cacheUnsub?.();
      });
    }

    // Reconcile the session lists against the server when a frame shows a
    // change no local patch can place: only the lists the frame named, or
    // every list for changes the client can't attribute (a share changing, the
    // periodic round while frames starve the polls). Paced so a busy stream
    // can't stack refetch rounds against a slow server.
    const reconciler = createListReconcileScheduler((scope) =>
      scope === "all"
        ? Promise.all([
            queryClient.invalidateQueries({
              queryKey: ["conversations"],
              predicate: (query) => query.meta?.snapshot !== true,
            }),
            // Converge each project folder's own list too (new/archived/relabeled
            // members the local field-patch can't place).
            queryClient.invalidateQueries({ queryKey: ["project-sessions"] }),
            // Another client archiving/relabeling/deleting can add or remove a
            // project from the Archived view's picker; only local mutations
            // invalidate this scan otherwise.
            queryClient.invalidateQueries({ queryKey: ARCHIVED_PROJECT_NAMES_KEY }),
          ])
        : queryClient.invalidateQueries({
            predicate: (query) => scope.has(query.queryHash) && query.meta?.snapshot !== true,
          }),
    );
    // Unlike query intervals, stream frames keep arriving in background tabs.
    const syncActivityPause = () =>
      reconciler.setActivityPaused(
        reducedUiPollingEnabled() && document.visibilityState === "hidden",
      );
    syncActivityPause();
    document.addEventListener("visibilitychange", syncActivityPause);
    const unsubscribePolling = subscribeServerInfo(syncActivityPause);

    // See commentsFingerprintsRef: invalidate `["comments", id]` (prefix —
    // covers the per-file variants too) when a session's fingerprint moves.
    const syncCommentsFingerprints = (items: SessionListWireItem[]) => {
      const changedIds = new Set<string>();
      for (const item of items) {
        // `?? 0` folds the wire `null` (no comments) and an older server's
        // absent field into the same baseline shape.
        const fingerprint = `${item.comments_count ?? 0}:${item.comments_updated_at ?? 0}`;
        const previous = commentsFingerprintsRef.current.get(item.id);
        commentsFingerprintsRef.current.set(item.id, fingerprint);
        if (previous !== fingerprint) changedIds.add(item.id);
      }
      // Each invalidation scans the cache, even for sessions with no comments.
      if (changedIds.size === 1) {
        const [id] = changedIds;
        void queryClient.invalidateQueries({ queryKey: ["comments", id] });
      } else if (changedIds.size > 1) {
        void queryClient.invalidateQueries({
          queryKey: ["comments"],
          predicate: ({ queryKey }) =>
            typeof queryKey[1] === "string" && changedIds.has(queryKey[1]),
        });
      }
    };

    let projectsDirty = false;
    const refreshProjects = () => {
      if (!projectsDirty || queryClient.isMutating({ mutationKey: ["project-order"] }) > 0) return;
      projectsDirty = false;
      void queryClient.invalidateQueries({ queryKey: ["projects"] });
      void queryClient.invalidateQueries({ queryKey: ["project-order"] });
    };
    // Replay changes after all saves, including their settlement refetches, finish.
    const unsubscribeMutations = queryClient.getMutationCache().subscribe(refreshProjects);
    // A saved mute masked disagreeing data while the index caught up; re-read it now.
    const unsubscribeMuteRecheck = onMuteRecheck((id) => {
      const targets = queriesHoldingSession(queryClient, id);
      if (targets.size > 0) reconciler.schedule(targets);
    });

    const unsubscribeStatus = sessionUpdatesSocket.subscribeStatus(() => {
      if (!sessionUpdatesSocket.isConnected()) {
        childRowFingerprintsRef.current.clear();
        setStreamedIds(new Set());
      }
    });

    const removeSessions = (ids: string[]) => {
      forgetStreamLiveness(ids);
      setStreamedIds((previous) => new Set([...previous].filter((id) => !ids.includes(id))));
      for (const id of ids) {
        commentsFingerprintsRef.current.delete(id);
        childRowFingerprintsRef.current.delete(id);
        snapshotArchivedRef.current.delete(id);
        // A revoked share or a deletion must not be re-injected by the
        // keep-alive once the refetch correctly leaves it out.
        unmarkRecentlyCreated(id);
      }
      queryClient.setQueryData<PinnedConversationsResult>(PINNED_CONVERSATIONS_KEY, (previous) =>
        previous
          ? {
              ...previous,
              conversations: previous.conversations.filter((row) => !ids.includes(row.id)),
            }
          : previous,
      );
      // The open session's fetched sidebar row sits outside every list. Cancel
      // its request first so a late response can't bring the row back.
      for (const id of ids) {
        const backfillKey = ["conversation-backfill", id];
        if (queryClient.getQueryState(backfillKey) === undefined) continue;
        void queryClient.cancelQueries({ queryKey: backfillKey, exact: true });
        queryClient.setQueryData<Conversation | null>(backfillKey, null);
      }
      reconciler.schedule(removeIdsFromCache(queryClient, ids));
    };

    const unsubscribeFrames = sessionUpdatesSocket.subscribe((frame, discovered = []) => {
      switch (frame.type) {
        case "heartbeat":
          return;
        case "hosts_changed":
          void queryClient.invalidateQueries({ queryKey: ["hosts"] });
          void queryClient.invalidateQueries({ queryKey: ["host-file-mentions"] });
          void queryClient.invalidateQueries({ queryKey: ["session-agent"] });
          return;
        case "projects_changed":
          // Another client created/renamed/deleted a project (or changed its
          // config/icon). Only the mutating client invalidates locally, so
          // refresh the project-row caches here to converge without a reload.
          projectsDirty = true;
          refreshProjects();
          void queryClient.invalidateQueries({ queryKey: ["project-config"] });
          return;
        case "access_changed":
          // The server decides whether the session now belongs in Shared.
          reconciler.schedule();
          return;
        case "removed":
          removeSessions(frame.ids);
          return;
        case "snapshot":
        case "changed": {
          const items = summaryOnlyIdsRef.current.size
            ? frame.items.filter(
                (item) => !summaryOnlyIdsRef.current.has(item.id) || discovered.includes(item.id),
              )
            : frame.items;
          if (frame.type === "snapshot" && frame.watched !== undefined) {
            const present = new Set(frame.items.map((item) => item.id));
            const gone = frame.watched.filter(
              (id) => !present.has(id) && id !== activeIdRef.current,
            );
            if (gone.length > 0) removeSessions(gone);
          }
          noteStreamPendingState(items);
          noteStreamLiveness(items);
          syncCommentsFingerprints(items);
          if (frame.type === "snapshot") {
            // A snapshot restates the full watch-set, so fingerprints for
            // sessions outside it are de-watched leftovers — prune them to
            // keep the map bounded. A pruned session that re-enters the
            // watch-set re-baselines via the first-sight invalidation.
            const watchedIds = new Set(frame.items.map((item) => item.id));
            setStreamedIds((previous) =>
              watchedIds.size === previous.size && [...watchedIds].every((id) => previous.has(id))
                ? previous
                : watchedIds,
            );
            for (const id of commentsFingerprintsRef.current.keys()) {
              if (!watchedIds.has(id)) commentsFingerprintsRef.current.delete(id);
            }
            for (const id of childRowFingerprintsRef.current.keys()) {
              if (!watchedIds.has(id)) childRowFingerprintsRef.current.delete(id);
            }
          }
          // Child rows carry parent_session_id; refetch the parent's child list
          // when a row changed so tree views pick up status without polling.
          const parentIds = new Set<string>();
          const now = Date.now();
          const fingerprints = new Map<string, string>();
          const findParentList = (parentId: string) =>
            queryClient
              .getQueryCache()
              .find({ queryKey: childSessionsQueryKey(parentId), exact: true });
          for (const item of items) {
            if (!item.parent_session_id) continue;
            const fingerprint = JSON.stringify(item);
            fingerprints.set(item.id, fingerprint);
            const parentList = findParentList(item.parent_session_id);
            const seen = childRowFingerprintsRef.current.get(item.id);
            // Expiry re-reads membership a discovery push may have missed. A list not
            // mounted with data is never skipped (see below), and a failed list retries
            // on later frames without restarting a retry in flight.
            const retrying = parentList?.state.status === "error";
            if (
              seen?.row === fingerprint &&
              now - seen.at < CHILD_ROW_RECHECK_MS &&
              parentList?.isActive() &&
              parentList.state.data !== undefined &&
              (!retrying || parentList.state.fetchStatus === "fetching")
            ) {
              continue;
            }
            parentIds.add(item.parent_session_id);
          }
          // A refetched list re-reads all its rows, so restamp them together. Invalidation
          // only marks an unmounted list stale and joins a first fetch, so wait for data.
          for (const item of items) {
            if (!item.parent_session_id || !parentIds.has(item.parent_session_id)) continue;
            const parentList = findParentList(item.parent_session_id);
            if (parentList?.isActive() && parentList.state.data !== undefined) {
              childRowFingerprintsRef.current.set(item.id, {
                row: fingerprints.get(item.id)!,
                at: now,
              });
            } else {
              childRowFingerprintsRef.current.delete(item.id);
            }
          }
          for (const parentId of parentIds) refreshChildSessions(queryClient, parentId);
          const targets = applyItemsToCache(
            queryClient,
            items,
            activeIdRef.current,
            getCurrentUserId(),
            snapshotArchivedRef.current,
            ticketOnlyIdsRef.current,
            new Set(discovered),
          );
          // Reconcile list membership when the open session's permission
          // changes (e.g. its owner shares it with the viewer directly, or
          // revokes a direct share while a link share remains), not on every
          // activity update. The refetch is authoritative, so the keep-alive
          // must not re-inject the row over it.
          const active = activeIdRef.current;
          const activeItem = active ? items.find((item) => item.id === active) : undefined;
          let activePermissionChanged = false;
          if (active && activeItem) {
            const level = activeItem.permission_level ?? null;
            const seen = activePermissionRef.current;
            activePermissionChanged = seen?.id === active && seen.level !== level;
            activePermissionRef.current = { id: active, level };
            if (activePermissionChanged) unmarkRecentlyCreated(active);
          }
          if (activePermissionChanged) reconciler.schedule();
          else if (targets.size > 0) reconciler.schedule(targets);
          // A targeted round doesn't count as the periodic full one.
          reconciler.noteActivity();
          return;
        }
      }
    });

    // Recompute the watch-set from the cache whenever a conversations query
    // changes (initial fetch, fallback refetch, pagination, our own splices).
    let watchTimer: ReturnType<typeof setTimeout> | null = null;
    const scheduleWatch = () => {
      if (watchTimer !== null) return;
      watchTimer = setTimeout(() => {
        watchTimer = null;
        pushWatched();
      }, DEBOUNCE_MS);
    };

    pushWatched();
    const cache = queryClient.getQueryCache();
    const unsubscribeCache = cache.subscribe((event) => {
      const key = event.query.queryKey;
      // Recompute the watch-set when either the global list or a project
      // folder's list changes (fetch, pagination, splice) so newly loaded
      // folder members join the stream's watch-set.
      if (Array.isArray(key) && (key[0] === "conversations" || key[0] === "project-sessions")) {
        scheduleWatch();
      }
      // Also recompute when a child-sessions list loads so the tree nodes
      // join the watch-set and the server starts streaming their status.
      if (Array.isArray(key) && key[0] === "conversation" && key[2] === "child_sessions") {
        scheduleWatch();
      }
      if (key[0] === "conversation-backfill" && event.query.meta?.sessionUpdates) {
        scheduleWatch();
      }
    });

    return () => {
      unsubscribeStatus();
      unsubscribeFrames();
      unsubscribeMutations();
      unsubscribeMuteRecheck();
      unsubscribeCache();
      unsubscribePolling();
      document.removeEventListener("visibilitychange", syncActivityPause);
      reconciler.dispose();
      if (watchTimer !== null) clearTimeout(watchTimer);
      sessionUpdatesSocket.stop();
    };
  }, [identityReady, queryClient, pushWatched]);

  return (
    <StreamedSessionIdsContext.Provider value={streamedIds}>
      {children}
    </StreamedSessionIdsContext.Provider>
  );
}
