import { useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { useCallback, useSyncExternalStore } from "react";
import { getOmnigentPollIntervals } from "@/lib/host";
import { authenticatedFetch } from "@/lib/identity";
import { setSessionParent } from "@/lib/sessionHost";
import { isTempConvId } from "@/lib/tempConversationId";

/**
 * Maximum depth of sub-agent nesting the Agents rail renders, counted
 * in levels below the root ("main") session: 1 = children,
 * 2 = grandchildren, 3 = great-grandchildren. Deeper descendants are
 * neither fetched nor rendered.
 */
export const MAX_TREE_DEPTH = 3;

/**
 * Optional staleness-floor poll for every child list in the Agents rail's tree,
 * in both its list and graph views, behind the watch-set push. An embedding host
 * can set it via OmnigentHostConfig; absent that (standalone, or the value unset)
 * no interval is passed and pushes alone apply.
 */
export function treePollArgs(): [] | [number] {
  const pollMs = treePollMs();
  return pollMs === undefined ? [] : [pollMs];
}

/** {@link treePollArgs} as one value, for a call that passes further arguments. */
export function treePollMs(): number | undefined {
  const seconds = getOmnigentPollIntervals()?.childSessions;
  return seconds && seconds > 0 ? seconds * 1000 : undefined;
}

export interface ChildSessionError {
  code: string;
  message: string;
}

/**
 * UI-facing child (sub-agent) session record.
 *
 * Mirrors the ``ChildSessionSummary`` schema returned by
 * ``GET /v1/sessions/{id}/child_sessions``. Only the fields the UI
 * renders or addresses are surfaced — extra wire fields are
 * tolerated and ignored.
 */
export interface ChildSessionInfo {
  /** Child conversation/session identifier, e.g. ``"conv_child123"``. */
  id: string;
  /** Full title, ``"{tool}:{session_name}"``, e.g. ``"researcher:auth"``. */
  title: string | null;
  /** Human-readable task-derived label, e.g. ``"Investigate auth flow"``. */
  task_summary: string | null;
  /** Sub-agent type prefix, e.g. ``"researcher"``. */
  tool: string | null;
  /** Sub-agent instance name suffix, e.g. ``"auth"``. */
  session_name: string | null;
  /** Session-scoped labels from the child conversation. */
  labels?: Record<string, string>;
  /** Status of the latest task, e.g. ``"completed"``. */
  current_task_status: string | null;
  /** Durable error details from the latest failed child run. */
  last_task_error?: ChildSessionError | null;
  /** True when the latest task is in an active (queued/in_progress) state. */
  busy: boolean;
  /**
   * Single-line preview of the most recent message in the child's
   * conversation, truncated to ~150 chars with a trailing ellipsis.
   * ``null`` when the child has no message items yet.
   */
  last_message_preview: string | null;
  /**
   * Number of approval / input prompts the child is currently blocked
   * on. ``> 0`` means the sub-agent is parked awaiting user input, and
   * the Agents rail renders an "awaiting input" badge for it.
   */
  pending_elicitations_count: number;
  /**
   * Model the intelligent router picked for this sub-agent, e.g.
   * ``"databricks-claude-sonnet-5"``. ``null``/absent when the child was
   * not routed (routing off, or a server that predates the field).
   */
  routed_model?: string | null;
}

/**
 * A row of a ``child_sessions`` or ``descendants`` listing as the server sends it.
 * Field set matches the server's ``ChildSessionSummary`` Pydantic
 * model. Extra wire fields are silently ignored.
 */
export interface ChildSessionWire {
  id: string;
  title: string | null;
  task_summary?: string | null;
  tool: string | null;
  session_name: string | null;
  labels?: Record<string, string>;
  current_task_status: string | null;
  last_task_error?: ChildSessionError | null;
  busy: boolean;
  last_message_preview?: string | null;
  pending_elicitations_count?: number;
  routed_model?: string | null;
  /** Set on rows of a ``descendants`` listing: the row's own parent. */
  parent_session_id?: string | null;
  /** Set on rows of a ``descendants`` listing: levels below the requested session. */
  depth?: number;
}

export interface ChildSessionsResponse {
  object: "list";
  data: ChildSessionWire[];
  last_id?: string | null;
  has_more?: boolean;
}

const CHILD_SESSIONS_PAGE_SIZE = "100";

/** True for the server's 400 `stale_cursor`: the list changed under a page cursor. */
export async function isStaleCursorResponse(res: Response): Promise<boolean> {
  if (res.status !== 400) return false;
  const body = (await res
    .clone()
    .json()
    .catch(() => null)) as { error?: { code?: unknown } } | null;
  return body?.error?.code === "stale_cursor";
}

async function fetchChildSessionRows(
  sessionId: string,
  after: string | null,
  rows: ChildSessionWire[],
  restarted: boolean,
  signal?: AbortSignal,
): Promise<ChildSessionWire[]> {
  // A host transport can deliver a buffered page even after the refresh was cancelled.
  signal?.throwIfAborted();
  // The first page keeps the plain URL; later pages continue after its last row.
  const query =
    after === null ? "" : `?${new URLSearchParams({ limit: CHILD_SESSIONS_PAGE_SIZE, after })}`;
  const res = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(sessionId)}/child_sessions${query}`,
    { signal },
  );
  // The list changed between pages: read it again once.
  if (after !== null && !restarted && (await isStaleCursorResponse(res))) {
    return fetchChildSessionRows(sessionId, null, [], true, signal);
  }
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
  const json = (await res.json()) as ChildSessionsResponse;
  rows.push(...json.data);
  return json.has_more && json.last_id
    ? fetchChildSessionRows(sessionId, json.last_id, rows, restarted, signal)
    : rows;
}

/**
 * TanStack Query key for a session's child sessions.
 *
 * Exported so the SSE handler can invalidate the same cache entry
 * on ``session.created`` events (live updates).
 */
export function childSessionsQueryKey(conversationId: string): readonly unknown[] {
  return ["conversation", conversationId, "child_sessions"];
}

/** True for any key built by ``childSessionsQueryKey``. */
function isChildSessionsQueryKey(key: readonly unknown[]): boolean {
  return key.length === 3 && key[0] === "conversation" && key[2] === "child_sessions";
}

/**
 * Walk the cached child-session lists to test whether ``targetId`` is
 * a known descendant of ``rootId``.
 *
 * Synchronous and cache-only — never fetches. Used by AppShell's
 * sticky root resolution: when the user clicks a row the rail just
 * rendered, every ancestor's child list is already cached, so
 * membership here means "the rail listed this session under that
 * root" and the root can be held steady while the target's snapshot
 * loads.
 *
 * @param queryClient - The app QueryClient holding child-session caches.
 * @param rootId - Root session whose cached tree to walk, e.g. ``"conv_root"``.
 * @param targetId - Session to look for, e.g. ``"conv_grandchild"``.
 * @param maxDepth - Levels below the root to examine, e.g. ``MAX_TREE_DEPTH``.
 * @returns True when ``targetId`` appears in the cached tree under ``rootId``.
 */
export function cachedTreeContains(
  queryClient: QueryClient,
  rootId: string,
  targetId: string,
  maxDepth: number,
): boolean {
  return findCachedDescendant(queryClient, rootId, targetId, maxDepth) !== null;
}

/**
 * Find ``targetId``'s summary in the cached child-session lists under
 * ``rootId``. Synchronous and cache-only, like ``cachedTreeContains``.
 *
 * @param queryClient - The app QueryClient holding child-session caches.
 * @param rootId - Root session whose cached tree to walk, e.g. ``"conv_root"``.
 * @param targetId - Session to look for, e.g. ``"conv_grandchild"``.
 * @param maxDepth - Levels below the root to examine, e.g. ``MAX_TREE_DEPTH``.
 * @returns The cached summary, or ``null`` when no cached list holds it.
 */
export function findCachedDescendant(
  queryClient: QueryClient,
  rootId: string,
  targetId: string,
  maxDepth: number,
): ChildSessionInfo | null {
  const visited = new Set([rootId]);
  let frontier = [rootId];
  for (let depth = 0; depth < maxDepth && frontier.length > 0; depth++) {
    const next: string[] = [];
    for (const id of frontier) {
      const children = queryClient.getQueryData<ChildSessionInfo[]>(childSessionsQueryKey(id));
      if (!children) continue;
      for (const child of children) {
        if (child.id === targetId) return child;
        if (visited.has(child.id)) continue;
        visited.add(child.id);
        next.push(child.id);
      }
    }
    frontier = next;
  }
  return null;
}

/**
 * Sentinel value used in place of a session id for the rail/panel's
 * "main" entry. The panel resolves it to the currently-viewed parent
 * conversation id at runtime so the same code path serves both main
 * and child sessions.
 */
export const MAIN_EXECUTION_LOG_KEY = "main";

/**
 * Stable tab id for an execution-log entry, used as the panel's
 * Tabs trigger value and as the message between the rail and the
 * panel. Format is ``executionLog:<id>``, where ``<id>`` is either
 * ``"main"`` (the parent session) or a child session id.
 */
export function executionLogTabKey(idOrMain: string): string {
  return `executionLog:${idOrMain}`;
}

function parseChildSessionError(value: unknown): ChildSessionError | null {
  if (!value || typeof value !== "object") return null;
  const record = value as Record<string, unknown>;
  if (typeof record.code !== "string" || typeof record.message !== "string") return null;
  if (!record.code || !record.message) return null;
  return { code: record.code, message: record.message };
}

/**
 * The UI's record of one ``child_sessions`` or ``descendants`` row, with absent optional
 * fields filled in. A ``descendants`` row's tree position is left to the caller.
 */
export function childSessionInfoFromWire(row: ChildSessionWire): ChildSessionInfo {
  return {
    id: row.id,
    title: row.title,
    task_summary: row.task_summary ?? null,
    tool: row.tool,
    session_name: row.session_name,
    labels: row.labels ?? {},
    current_task_status: row.current_task_status,
    last_task_error: parseChildSessionError(row.last_task_error),
    busy: row.busy,
    last_message_preview: row.last_message_preview ?? null,
    pending_elicitations_count: row.pending_elicitations_count ?? 0,
    routed_model: row.routed_model ?? null,
  };
}

/** One array for every list without rows: callers compare lists by identity across renders. */
const NO_CHILD_SESSIONS: ChildSessionInfo[] = [];

/** Notes that a spawn or push named a sub-agent under a session whose list was not being read. */
function subAgentNamedKey(parentId: string): readonly unknown[] {
  return ["conversation", parentId, "sub_agent_named"];
}

interface UseChildSessionsResult {
  children: ChildSessionInfo[];
  isLoading: boolean;
  error: Error | null;
}

/**
 * Fetch every child session of a parent session, following the pages.
 *
 * Exported for unit testing of the HTTP-shape contract; production
 * code should call ``useChildSessions``.
 */
export async function fetchChildSessions(
  sessionId: string,
  signal?: AbortSignal,
): Promise<ChildSessionInfo[]> {
  const rows = await fetchChildSessionRows(sessionId, null, [], false, signal);
  signal?.throwIfAborted();
  // Children run on this session's runner: record the link so their
  // session-scoped requests key by this session's host before their own
  // snapshot loads.
  for (const row of rows) setSessionParent(row.id, sessionId);
  return rows.map(childSessionInfoFromWire);
}

// Consuming Query's signal would also cancel on the last unmount. A push can
// arrive just before navigation, and this list doesn't refresh on remount.
const childListReads = new WeakMap<QueryClient, Map<string, AbortController>>();

async function readChildList(client: QueryClient, parentId: string): Promise<ChildSessionInfo[]> {
  let reads = childListReads.get(client);
  if (!reads) {
    reads = new Map();
    childListReads.set(client, reads);
  }
  // Shared observers join one query. Only a replacement read supersedes it.
  reads.get(parentId)?.abort();
  const controller = new AbortController();
  reads.set(parentId, controller);
  try {
    return await fetchChildSessions(parentId, controller.signal);
  } finally {
    if (reads.get(parentId) === controller) reads.delete(parentId);
  }
}

/**
 * Live child-session list for a conversation, served by
 * ``GET /v1/sessions/{id}/child_sessions``.
 *
 * The ``session.created`` handler in ``chatStore.ts`` invalidates
 * this query key on each spawn so newly-created child sessions
 * appear without waiting for the next poll or a manual refresh.
 *
 * :param conversationId: Parent session/conversation identifier,
 *     or ``null`` to disable the query.
 * :param pollMs: Optional poll interval in milliseconds. When set,
 *     the query refetches every ``pollMs`` ms (paused while the
 *     tab is backgrounded). The execution-logs panel passes a value
 *     here so the dropdown updates when new sub-agents spawn;
 *     callers that just need a snapshot (the rail card) can omit it.
 * :param options.fetchWhenEmpty: ``false`` holds the list without requesting
 *     it while it has no rows, for a tree row whose tree listing shows no
 *     sub-agents. The list is requested once it has rows or
 *     ``refreshChildSessions`` names a sub-agent in it, before or after
 *     the row mounts.
 */
export function useChildSessions(
  conversationId: string | null,
  pollMs?: number | null,
  { fetchWhenEmpty = true }: { fetchWhenEmpty?: boolean } = {},
): UseChildSessionsResult {
  const sessionId = isTempConvId(conversationId) ? null : conversationId;
  const queryClient = useQueryClient();
  const { data, isLoading, error } = useQuery({
    queryKey:
      sessionId === null
        ? ["conversation", null, "child_sessions"]
        : childSessionsQueryKey(sessionId),
    queryFn: () => readChildList(queryClient, sessionId as string),
    enabled: (query) =>
      sessionId !== null &&
      (fetchWhenEmpty ||
        (query.state.data?.length ?? 0) > 0 ||
        queryClient.getQueryData(subAgentNamedKey(sessionId)) === true),
    staleTime: 60_000,
    retry: false,
    refetchOnMount: false,
    refetchInterval: pollMs ?? false,
  });
  return {
    children: data ?? NO_CHILD_SESSIONS,
    isLoading,
    error: (error as Error | null) ?? null,
  };
}

/**
 * Refetch a parent's child list after a spawn or a pushed change to one of its rows.
 *
 * A tree row with no sub-agents holds its list without requesting it (see
 * ``useChildSessions``), so invalidation alone skips that row's first sub-agent.
 * Naming the parent first lets a row that holds the list, or mounts later,
 * request it. The note is dropped with the cache's other idle entries.
 *
 * @param queryClient - The app QueryClient holding child-session caches.
 * @param parentId - Session whose child list changed, e.g. ``"conv_parent"``.
 */
export function refreshChildSessions(queryClient: QueryClient, parentId: string): void {
  const queryKey = childSessionsQueryKey(parentId);
  if (!queryClient.getQueryCache().find({ queryKey, exact: true })?.isActive()) {
    queryClient.setQueryData(subAgentNamedKey(parentId), true);
  }
  void queryClient.invalidateQueries({ queryKey });
}

/**
 * Summary of ``targetId`` as listed under ``ancestorId``'s spawn tree.
 *
 * Direct children come from ``useChildSessions`` (fetched when not yet
 * cached); deeper descendants are read from lists the Agents rail has
 * cached. Re-renders when any cached child-session list changes.
 *
 * @param ancestorId - Session whose tree to search, e.g. ``"conv_root"``;
 *   ``null`` disables the lookup.
 * @param targetId - Descendant to find, e.g. ``"conv_child123"``.
 * @returns The descendant's summary, or ``null`` while unknown.
 */
export function useDescendantSession(
  ancestorId: string | null,
  targetId: string,
): ChildSessionInfo | null {
  const queryClient = useQueryClient();
  useChildSessions(ancestorId);
  const subscribe = useCallback(
    (onChange: () => void) =>
      queryClient.getQueryCache().subscribe((event) => {
        if (event.type === "updated" && isChildSessionsQueryKey(event.query.queryKey)) onChange();
      }),
    [queryClient],
  );
  // Cached rows keep their identity until their list changes, so the
  // snapshot is stable between unrelated cache events.
  return useSyncExternalStore(subscribe, () =>
    ancestorId === null
      ? null
      : findCachedDescendant(queryClient, ancestorId, targetId, MAX_TREE_DEPTH),
  );
}
