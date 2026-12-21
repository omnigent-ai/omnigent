import { useCallback, useContext, useEffect, useRef } from "react";
import { useViewerId } from "./useViewerId";
import { SidebarConfigContext, sidebarConfig } from "@/lib/sidebarConfig";
import { revokePermission } from "@/lib/permissionsApi";
// TanStack Query wrapper around `GET /v1/sessions`, plus mutation
// hooks for `PATCH /v1/sessions/{id}` (rename) and
// `DELETE /v1/sessions/{id}`. Rename and delete are optimistic and patch
// the cached lists in place (see `useRenameConversation` /
// `useStopAndDeleteConversation` — a refetch would race the server's
// async search reindex); the remaining mutations invalidate the
// conversations list on success so the sidebar reflects the change.
//
// The session-aliased routes are thin wrappers around the same store
// methods the legacy `/v1/conversations/*` routes use; wire shape is
// unchanged (still `object: "conversation"`), so the local TS types
// keep their conversation-flavored names. A future cleanup PR can
// rename `Conversation` → `Session` once all consumers move.
//
// Server returns descending-by-updated_at to match the sidebar's
// within-group sort and the per-row relative-time pill. The active
// chat's row is held in place via an in-memory override (sidebarNav
// `ActiveChatOverride`) so sends don't reorder it.

import {
  useInfiniteQuery,
  useMutation,
  useMutationState,
  useQuery,
  useQueryClient,
  type QueryClient,
  type MutationKey,
} from "@tanstack/react-query";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { currentPendingOrder, streamPendingStateSince } from "@/lib/pendingStateLedger";
import { authenticatedFetch, getCurrentUserId } from "@/lib/identity";
import { isSupersededWrite, supersededWriteLanded } from "@/lib/supersededWrite";
import { filterSessionScope, sessionVisibility } from "@/lib/sessionVisibility";
import { startTimedInteraction } from "@/lib/analyticsEmit";
import {
  conversationRowFromSession,
  filtersFromConversationQueryKey,
  findCachedListRow,
  lastIdAfterFiltering,
  insertNewRowsIntoPages,
  markRecentlyCreated,
  mergeItemsIntoPages,
  overlayArchivedIntoCaches,
  settleUpdatedAtIntoCaches,
  overlayTitleIntoCaches,
  PIN_WRITE_MUTATION_KEY,
  PINNED_LABEL_KEY,
  filtersFromProjectQueryKey,
  parseProjectSessionsQueryKey,
  PROJECT_LABEL_KEY,
  recentlyCreatedSessions,
  removeIdsFromPages,
  settleOpenSessionRow,
  unmarkRecentlyCreated,
  type ConversationsInfiniteData,
  type SessionListWireItem,
} from "@/lib/sessionListCache";
import { showToast } from "@/components/ui/toast";
import { showActionFailed } from "@/lib/actionFailedToast";
import {
  beginMuteSave,
  clearSessionMuteState,
  hasMuteEntries,
  isSessionMuted,
  muteReadMarker,
  MUTED_LABEL_KEY,
  reconcileMuteLabel,
  setMutedProjects,
  settleMuteSave,
} from "@/lib/sessionMute";
import {
  conversationDisplayLabel,
  isPinOrderUnit,
  readPinnedConversationIds,
  setLegacyPinnedConversationId,
} from "@/shell/sidebarNav";
import { ApiError, apiErrorFromResponse, stopSession } from "@/lib/sessionsApi";
import { isStaleCursorError, useRestartOnStaleCursor } from "@/lib/staleCursor";
import { isRetryableRequestError } from "@/lib/queryRetry";
import { sessionRoutingHostId, setSessionHost, setSessionParent } from "@/lib/sessionHost";
import {
  createProject as apiCreateProject,
  deleteProject as apiDeleteProject,
  deleteProjectTickets,
  clearProjectTickets,
  getProject as apiGetProject,
  listProjects as apiListProjects,
  ProjectMembersNotMovedError,
  type ProjectConfig,
  renameProject as apiRenameProject,
  updateProjectConfig as apiUpdateProjectConfig,
} from "@/lib/projectsApi";
import { releaseConversation, useChatStore } from "@/store/chatStore";
import type { Session, SessionFamily } from "@/lib/types";
import type { SessionPullRequestSummary } from "@/hooks/useSessionPullRequests";
import { useSessionUpdatesConnected } from "./useSessionUpdatesConnected";
import { markConversationSeen } from "./useUnseenConversations";
import { isSessionWorking } from "./useSessionState";

export const CONNECTED_STREAM_REFETCH_INTERVAL_MS = 60_000;
export const DISCONNECTED_STREAM_REFETCH_INTERVAL_MS = 45_000;
export const PROJECTS_REFETCH_INTERVAL_MS = 60_000;

/**
 * Client-side deadline for a *search* page fetch (`?search_query=`). Content
 * search is a substring scan server-side; if its trigram index is ever missing
 * the query can run for tens of seconds, and the palette would otherwise sit on
 * "Searching…" forever (the fetch has no timeout of its own). Aborting here
 * settles the query to a terminal state so the user sees "No results found"
 * rather than an endless spinner. Deliberately shorter than the server's own
 * search `statement_timeout` (see `_SEARCH_STATEMENT_TIMEOUT_MS` in the store)
 * so the client gives up first and the row-limited fast path still has room.
 * Only search fetches are bounded — ordinary (indexed) list pagination is left
 * untouched.
 */
export const SEARCH_FETCH_TIMEOUT_MS = 10_000;

/**
 * Client-side deadline for an ordinary session-list page fetch — plain
 * `?after=` pagination, the pinned scopes, per page. These requests are
 * indexed server-side and normally answer in well under a second, but a slow
 * or stalled backend could otherwise hold the sidebar's spinner open for
 * minutes (the fetch has no timeout of its own). Matches the search deadline:
 * 10 s is generous headroom over the happy path while still ending a hung
 * request, and combined with `retryListFetch`'s ≤3 retries the whole failure
 * window stays bounded — at most four requests times the deadline plus the
 * retry backoff, then the query settles into its normal error/retry UI.
 * Unlike a search timeout, which is terminal (see
 * {@link SEARCH_FETCH_TIMEOUT_MS}), a list timeout surfaces as a retryable
 * gateway-timeout `ApiError` so a transient stall recovers through the
 * existing retry policy.
 */
export const LIST_FETCH_TIMEOUT_MS = 10_000;

/**
 * Deadline signal for one list page fetch, layered on the query's cancellation
 * signal: the deadline ends a hung request while the query signal still
 * aborts a superseded or unmounted page walk. (Search pages replace the query
 * signal with their own timeout instead, see `fetchConversationsPage`.)
 */
function listDeadlineSignal(requestSignal?: AbortSignal): AbortSignal {
  const deadline = AbortSignal.timeout(LIST_FETCH_TIMEOUT_MS);
  if (!requestSignal) return deadline;
  // AbortSignal.any is missing on older Safari and iOS, so forward both aborts
  // by hand (same workaround as the sign-in probe in chatStore).
  const combined = new AbortController();
  const forwardRequestAbort = () => combined.abort(requestSignal.reason);
  const forwardDeadline = () => combined.abort(deadline.reason);
  if (requestSignal.aborted) forwardRequestAbort();
  else requestSignal.addEventListener("abort", forwardRequestAbort, { once: true });
  deadline.addEventListener("abort", forwardDeadline, { once: true });
  return combined.signal;
}

/**
 * Re-raise a list page's deadline abort as a gateway-timeout `ApiError`.
 * `retryListFetch` treats the search timeout's `TimeoutError` as terminal, but
 * a list page that blows its deadline is an ordinary transient failure and
 * must go through the same retry policy as a 5xx.
 */
function listTimeoutError(): ApiError {
  return new ApiError(
    `Session list request timed out after ${LIST_FETCH_TIMEOUT_MS / 1000}s`,
    504,
    null,
  );
}

/**
 * Convert a list page's deadline aborts into the retryable `ApiError`. Applied
 * to both halves of a page read — the fetch (headers) and the `res.json()`
 * body stream: the deadline signal governs both, so a deadline that fires
 * while a slow body is still streaming must surface the same way as one that
 * fires on the headers. The search path never converts — its TimeoutError is
 * terminal.
 */
function rethrowListTimeout(error: unknown, convert: boolean): void {
  if (convert && isAbortTimeout(error)) throw listTimeoutError();
}

/**
 * True for the DOMException a fetch raises when its `AbortSignal.timeout`
 * fires. Used to keep the query layer from retrying a client-side search
 * timeout: retrying would just re-arm the same slow request three more times
 * (React Query's default), turning one hung spinner into a retry storm. A real
 * server/network error still retries normally.
 */
function isAbortTimeout(error: unknown): boolean {
  return error instanceof DOMException && error.name === "TimeoutError";
}

/**
 * Retry policy for session-list fetches: up to 3 retries, and only for failures
 * a retry can fix. A client-side search timeout and a stale cursor are
 * terminal, and so is a 4xx the same request would hit again.
 */
export function retryListFetch(failureCount: number, error: unknown): boolean {
  return (
    failureCount < 3 &&
    !isAbortTimeout(error) &&
    !isStaleCursorError(error) &&
    isRetryableRequestError(error)
  );
}

/**
 * Query key for the archived-project-names scan (see `useArchivedProjectNames`).
 *
 * Deliberately NOT under the `["projects"]` prefix: that scan pages the whole
 * archived session list, so a shared prefix would re-run it on every
 * `invalidateQueries(["projects"])` — including project moves/deletes of
 * *non-archived* sessions that can't change the archived-project set. The
 * mutations that actually change archived membership or a project label
 * invalidate this key explicitly instead.
 */
export const ARCHIVED_PROJECT_NAMES_KEY = ["archived-project-names"] as const;

export type SessionSortBy = "updated_at" | "created_at";
/** `?search_scope=`: `title` and `content` are disjoint groups of one search. */
export type SessionSearchScope = "all" | "title" | "content";

export interface UseConversationsOptions {
  sortBy?: SessionSortBy;
  refreshIntervalMs?: number | false;
  snapshot?: boolean;
  reconcileWhileConnected?: boolean;
  // When false, the query is disabled (no fetch fires). Lets callers mount
  // the hook unconditionally while suppressing the request until it's needed.
  enabled?: boolean;
  /**
   * Which result fields trigger a consumer re-render (passed to the infinite
   * query). Lets a consumer that holds the whole query object avoid re-rendering
   * on the live-updates merge's per-frame result-object churn. Omit to notify on
   * any observed field.
   */
  notifyOnChangeProps?: readonly (keyof ReturnType<typeof useInfiniteQuery>)[];
}

export class BulkConversationMutationError extends Error {
  readonly failed: string[];
  readonly succeeded: string[];
  readonly total: number;

  constructor(
    action: string,
    { failed, succeeded = [], total }: { failed: string[]; succeeded?: string[]; total: number },
  ) {
    super(`Failed to ${action} ${failed.length} of ${total} conversations`);
    this.name = "BulkConversationMutationError";
    this.failed = failed;
    this.succeeded = succeeded;
    this.total = total;
  }
}

/** Mirrors the server's `SessionListItem` / `ConversationObject` shape. */
export interface Conversation {
  family?: SessionFamily | null;
  id: string;
  /** Set on rows the client builds; `GET /v1/sessions` rows don't carry it. */
  object?: "conversation";
  title: string | null;
  created_at: number;
  updated_at: number;
  labels: Record<string, string>;
  permission_level: number | null;
  owner?: string | null;
  runner_id?: string | null;
  /** Host that launched the runner for this session, e.g. ``"host_a1b2"``. */
  host_id?: string | null;
  /**
   * Absolute path the runner cd's into, e.g. ``"/Users/me/repo"``. For
   * worktree sessions this is the isolated worktree dir, not the picked
   * source repo. Powers the new-session directory-conflict hint. ``null``
   * for sessions not bound to a host workspace.
   */
  workspace?: string | null;
  /** Durable identifier of the bound agent, e.g. ``"ag_abc123"``. */
  agent_id?: string;
  /** Human-readable name of the bound agent, e.g. ``"research-agent"``. */
  agent_name?: string | null;
  /** Effective harness, including any per-session override. */
  harness?: string | null;
  /** Outstanding approval prompts — powers the sidebar "needs attention" badge. */
  pending_elicitations_count?: number;
  /**
   * Changes on every park and resolve of the session's prompts, even when the
   * count reads the same. Absent from servers that predate it.
   */
  pending_elicitations_revision?: number;
  /**
   * Work outlives the session's ended turn, such as a background shell or a
   * Codex goal. The sidebar shows the session as working; `status` stays as
   * reported.
   */
  background_work_running?: boolean;
  /**
   * Why a running session's agent is parked on a terminal prompt, e.g.
   * `"permission prompt"`. The sidebar shows the session as needing input even
   * when no web card exists for the prompt.
   */
  blocked_on?: string | null;
  status?: "idle" | "running" | "failed";
  /**
   * Whether the session's runner is reachable, matching `GET /health`.
   * `GET /v1/sessions` and the `WS /v1/sessions/updates` stream include
   * it when the server has a runner-liveness lookup wired. Absent
   * (`undefined`) in focused test routers or older servers.
   */
  runner_online?: boolean | null;
  /**
   * Whether the host that launched this session's runner is reachable —
   * the host tunnel is live even if the runner itself isn't. Distinct
   * from `runner_online`, which is now strict (true only while a runner
   * tunnel is registered): a runner that died on a still-live host reads
   * `runner_online: false`, `host_online: true`. `null` when the session
   * has no `host_id` (not host-bound). Emitted alongside `runner_online`
   * by `GET /v1/sessions`, `GET /v1/sessions/{id}`, the
   * `WS /v1/sessions/updates` stream, and `GET /health`. Used by the
   * open-session view to pick the right message when `runner_online` is
   * false (host up vs. host down), and by the background queue flush to
   * release sends held for an offline host; absent (`undefined`) on older servers.
   */
  host_online?: boolean | null;
  /**
   * Git branch in the session's worktree, e.g. ``"feature/login"``;
   * set only for server-created worktrees. Non-null enables the
   * "delete local branch" checkbox. See designs/SESSION_GIT_WORKTREE.md.
   */
  git_branch?: string | null;
  /**
   * Whether the session is archived. Archived sessions are hidden from
   * the sidebar's default view and surface in the "Archived" section
   * only when "Show archived" is toggled on. Defaults to false.
   */
  archived?: boolean;
  /**
   * Client-only: a `temp:` row shown while `createSession` is in flight (the
   * navigate-first new-chat window). There is no server session behind it yet,
   * so the sidebar disables per-row mutations (rename / delete / archive / pin /
   * move) until it's rekeyed to the real id — otherwise they'd hit
   * `/v1/sessions/temp:*`. Never set on a server row.
   */
  provisional?: boolean;
  /** Client-only composer destination before a nested draft is submitted. */
  nested_draft_source_id?: string;
  /** Client-only project whose new-session composer this ghost row reopens. */
  project_draft_name?: string;
  /**
   * Total review comments (any status) on this session. Together with
   * `comments_updated_at` it forms a change fingerprint: an add or edit
   * bumps the timestamp, a delete changes the count. SessionUpdatesProvider
   * invalidates the `["comments", id]` cache when either changes so the
   * CommentsPanel refreshes on external mutations. Absent on older servers.
   */
  comments_count?: number;
  /**
   * Unix **microseconds** of the most recently mutated comment on this
   * session; absent/null when it has no comments. Compared for change
   * detection only — never displayed. See `comments_count`.
   */
  comments_updated_at?: number | null;
  /**
   * The session's first linked pull request as the server last stored it, so
   * list surfaces show it while the host is offline. Absent on older servers.
   */
  pull_request?: SessionPullRequestSummary | null;
  /**
   * Whether the server has imported the session's PRs from its host, so a
   * missing `pull_request` means "none" rather than "not known yet". Absent on
   * older servers.
   */
  pull_requests_synced?: boolean | null;
  /**
   * Whether the viewer owns this session and has shared it with anyone else.
   * Absent for non-owners and on older servers; treat absent as "not shared".
   */
  shared_with_others?: boolean | null;
  /**
   * The requesting user's "last seen" wall-clock baseline (seconds) for
   * this session, or null/undefined when they've never seen it. Per-viewer,
   * served by the per-user read-state cache; the sidebar's unread dot shows
   * when `updated_at > viewer_last_seen` and the session is finished. The
   * client seeds {@link useUnseenConversations}'s mirror from this on load.
   */
  viewer_last_seen?: number | null;
  /**
   * Whether the requesting user explicitly marked this session unread.
   * Per-viewer; lifts the active-row dot suppression on the client.
   */
  viewer_unread?: boolean;
  /**
   * Epoch-microsecond revision of the requesting user's latest read-state
   * write, so the read-state mirror can apply a newer read or "Mark as
   * unread" from another device and ignore an older value.
   */
  viewer_read_state_revision?: number | null;
  /**
   * Excerpt of the chat content that matched the current `search_query`,
   * centered on the match with `…` marking elided ends. Present only on
   * search responses where the query hit a message body rather than the
   * title, so the search UI (command palette) can show *where* a session
   * matched. Absent on non-search fetches and title-only matches.
   */
  search_snippet?: string | null;
  /**
   * For sub-agent sessions, the id of the direct parent session.
   * `null` / absent for top-level sessions. Included in
   * `WS /v1/sessions/updates` frames so `SessionUpdatesProvider` can
   * invalidate the parent's child-sessions cache when the child changes.
   */
  parent_session_id?: string | null;
  /**
   * First-class project this session is filed under (`projects.id`), or
   * `null`/absent when unfiled. Distinct from the legacy `omni_project`
   * label in `labels`; the sidebar groups a folder's members by EITHER this
   * id OR the label during the dual-read transition.
   */
  project_id?: string | null;
}

export interface ConversationsPage {
  data: Conversation[];
  first_id: string | null;
  last_id: string | null;
  has_more: boolean;
  /** Primary page boundary, before family expansion; absent on older servers. */
  page_boundary?: Pick<Conversation, "id" | "created_at" | "updated_at"> | null;
}

// ── Deleting-session tombstones ───────────────────────────────────────
//
// Delete paints optimistically: the row leaves the sidebar the moment the
// user confirms, long before the server finishes tearing the session down
// (stop, runner resources, worktree, managed sandbox — seconds). Until
// that lands, `GET /v1/sessions` still returns the session, and on the
// search-indexed deployment it keeps returning it for a while after. Any
// list fetch in that window — the reconcile poll, the refetch a WS frame
// schedules, expanding a project folder — would repaint the row the user
// just deleted.
//
// Ids recorded here are filtered out of every list fetch until the delete
// settles: dropped immediately when it fails (the row comes back), or
// after a grace window once it succeeds (the server's async reindex).
const deletingSessionIds = new Set<string>();

/** Grace window for the server's async delete reindex. */
const DELETED_TOMBSTONE_MS = 60_000;

/** Hide these sessions from every list fetch (optimistic delete). */
export function markSessionsDeleting(ids: Iterable<string>): void {
  for (const id of ids) deletingSessionIds.add(id);
}

/** Whether a session has an optimistic delete in flight (tombstoned). */
export function isSessionDeleting(id: string): boolean {
  return deletingSessionIds.has(id);
}

/**
 * Stop hiding sessions — their delete failed, so the rows return.
 * Omit `ids` to release every tombstone at once.
 */
export function unmarkSessionsDeleting(ids?: Iterable<string>): void {
  if (ids === undefined) {
    deletingSessionIds.clear();
    return;
  }
  for (const id of ids) deletingSessionIds.delete(id);
}

/** Release confirmed-delete tombstones once the server has caught up. */
function expireSessionsDeleting(ids: string[]): void {
  setTimeout(() => unmarkSessionsDeleting(ids), DELETED_TOMBSTONE_MS);
}

interface ArchiveTombstone {
  timer?: ReturnType<typeof setTimeout>;
}

const archivingSessions = new Map<string, ArchiveTombstone>();

function markSessionsArchiving(ids: Iterable<string>): Map<string, ArchiveTombstone> {
  const marked = new Map<string, ArchiveTombstone>();
  for (const id of ids) {
    const previous = archivingSessions.get(id);
    if (previous?.timer !== undefined) clearTimeout(previous.timer);
    const entry = {};
    archivingSessions.set(id, entry);
    marked.set(id, entry);
  }
  return marked;
}

function unmarkSessionsArchiving(
  ids?: Iterable<string>,
  marked?: Map<string, ArchiveTombstone>,
): void {
  const targets = ids ?? archivingSessions.keys();
  for (const id of targets) {
    const entry = archivingSessions.get(id);
    if (entry === undefined || (marked !== undefined && marked.get(id) !== entry)) continue;
    if (entry.timer !== undefined) clearTimeout(entry.timer);
    archivingSessions.delete(id);
  }
}

function expireSessionsArchiving(
  marked: Map<string, ArchiveTombstone>,
  ids: Iterable<string>,
): void {
  for (const id of ids) {
    const entry = marked.get(id);
    if (entry === undefined || archivingSessions.get(id) !== entry) continue;
    entry.timer = setTimeout(() => {
      if (archivingSessions.get(id) === entry) archivingSessions.delete(id);
    }, DELETED_TOMBSTONE_MS);
  }
}

export function isSessionArchiving(id: string): boolean {
  return archivingSessions.has(id);
}

// ── Moving-session tombstones ─────────────────────────────────────────
//
// Preserve optimistic membership across stale fetches and frames until the
// server confirms the move.
interface MoveTombstone {
  family?: Conversation["family"];
  /** Target folder name; `null` unfiles. */
  project: string | null;
  projectId: string | null;
  /** Legacy label a label-only target is shown through until the PATCH lands. */
  projectLabel?: string;
}

const movingSessions = new Map<string, MoveTombstone>();

function markSessionMoving(id: string, entry: MoveTombstone): void {
  movingSessions.set(id, entry);
}

function unmarkSessionMoving(id: string, entry?: MoveTombstone): void {
  if (entry === undefined || movingSessions.get(id) === entry) movingSessions.delete(id);
}

/** Give a fetched or streamed row the membership of its in-flight move. */
export function withMoveTombstone<
  T extends {
    id: string;
    project_id?: string | null;
    labels?: Record<string, string>;
    family?: Conversation["family"];
  },
>(row: T): T {
  const entry = movingSessions.get(row.id);
  if (entry === undefined) return row;
  const label = row.labels?.[PROJECT_LABEL_KEY] || undefined;
  if (
    (row.project_id ?? null) === entry.projectId &&
    label === entry.projectLabel &&
    (entry.family === undefined || row.family === entry.family)
  )
    return row;
  const labels = Object.fromEntries(
    Object.entries(row.labels ?? {}).filter(([key]) => key !== PROJECT_LABEL_KEY),
  );
  if (entry.projectLabel !== undefined) labels[PROJECT_LABEL_KEY] = entry.projectLabel;
  return {
    ...row,
    project_id: entry.projectId,
    labels,
    ...(entry.family !== undefined ? { family: entry.family } : {}),
  };
}

// ── Pending-rename titles ─────────────────────────────────────────────
//
// A rename refused with 429 waits out the limit for up to a minute. A list fetch
// or streamed row meanwhile still carries the server's old title; show the newest
// pending one over it until the rename settles.
const pendingTitles = new Map<string, { title: string; seq: number }>();

/** Give a fetched or streamed row the title of its newest rename still pending. */
export function withPendingTitle<T extends { id: string; title?: string | null }>(row: T): T {
  const title = pendingTitles.get(row.id)?.title;
  return title === undefined || row.title === title ? row : { ...row, title };
}

/** Wipe module-level tombstones between tests. */
export function clearSessionTombstones(): void {
  unmarkSessionsDeleting();
  unmarkSessionsArchiving();
  for (const id of [...movingSessions.keys()]) unmarkSessionMoving(id);
  pendingTitles.clear();
  clearSessionMuteState();
}

/**
 * Apply optimistic delete/archive/move state, and the viewer's recorded mute
 * preferences, to a freshly fetched page.
 *
 * @param readMarker - {@link muteReadMarker} captured before the page was requested.
 * @param project - The folder the page is scoped to; rows moving out of it are dropped.
 */
function applySessionTombstones(
  page: ConversationsPage,
  readMarker: number,
  dropArchiving = false,
  originalPage = page,
  project?: string,
): ConversationsPage {
  if (
    deletingSessionIds.size === 0 &&
    archivingSessions.size === 0 &&
    movingSessions.size === 0 &&
    pendingTitles.size === 0 &&
    !hasMuteEntries()
  )
    return page;
  let changed = false;
  let lastDroppedId: string | null = null;
  const data: Conversation[] = [];
  for (const fetched of page.data) {
    if (isSessionDeleting(fetched.id)) {
      changed = true;
      continue;
    }
    const conv = reconcileMuteLabel(withPendingTitle(withMoveTombstone(fetched)), readMarker);
    if (conv !== fetched) changed = true;
    const move = movingSessions.get(conv.id);
    if (project && move !== undefined && move.project !== project) {
      changed = true;
      lastDroppedId = conv.id;
      continue;
    }
    if (!isSessionArchiving(conv.id)) {
      data.push(conv);
      continue;
    }
    changed = true;
    if (dropArchiving) {
      lastDroppedId = conv.id;
    } else {
      data.push(conv.archived === true ? conv : { ...conv, archived: true });
    }
  }
  if (!changed) return page;
  return {
    ...page,
    data,
    first_id: data[0]?.id ?? null,
    // Archived anchors remain valid on legacy row-ID backends.
    last_id: lastIdAfterFiltering(originalPage, data, lastDroppedId),
  };
}

// The recently-created keep-alive map + its mutators live in the leaf
// `sessionListCache` module (so the chat store can arm it on optimistic create
// without an import cycle); re-exported here for existing callers.
// `markRecentlyCreated` is imported above for the undo path, so re-export the
// local binding; `unmarkRecentlyCreated` stays internal.
export { markRecentlyCreated };
export { clearRecentlyCreated } from "@/lib/sessionListCache";

/**
 * Prepend recently-created rows the first page doesn't yet include (the index
 * hasn't caught up). Only the unfiltered, unsearched first page — a create sorts
 * newest-first. Once the fetch returns the row itself, the keep-alive is dropped.
 * Applied before `applySessionTombstones`, so a create-then-delete stays gone.
 */
function withRecentlyCreated(
  page: ConversationsPage,
  after: string | undefined,
  searchQuery: string,
  project: string | undefined,
  includeArchived: boolean,
  queryClient: QueryClient,
  visibility?: "mine" | "shared" | "archived",
): ConversationsPage {
  // Kept-alive rows are active (never archived): your own creates/forks and
  // sessions newly shared with you. Shared fetches skip injection so a share
  // that has since ended can't be restored over the server's answer, and the
  // "mine" tab takes only the viewer's own rows.
  if (
    after !== undefined ||
    searchQuery ||
    project ||
    visibility === "shared" ||
    visibility === "archived" ||
    recentlyCreatedSessions.size === 0
  ) {
    return page;
  }
  const viewerId = visibility ? getCurrentUserId() : null;
  const present = new Set(page.data.map((c) => c.id));
  const inject: Conversation[] = [];
  for (const [id, snapshot] of recentlyCreatedSessions) {
    // Already listed — skip (no duplicate). Don't drop the entry: a sibling
    // list catching up first must not disarm the keep-alive for a still-lagging
    // list; the 60s timer is the sole cleanup.
    if (present.has(id)) continue;
    // Inject the freshest copy: the cache row (kept current by WS overlays)
    // beats the frozen snapshot, so a WS-confirmed title — or archive flag —
    // isn't reverted by re-injecting stale data.
    const row = findCachedConversationRow(queryClient, id) ?? snapshot;
    if (row.archived && !includeArchived) continue;
    if (visibility === "mine" && sessionVisibility(row, viewerId) !== "mine") continue;
    inject.push(row);
  }
  if (inject.length === 0) return page;
  return { ...page, data: [...inject, ...page.data], first_id: inject[0].id };
}

export async function fetchConversationsPage({
  after,
  searchQuery,
  includeArchived,
  project,
  visibility,
  queryClient,
  signal: requestSignal,
  limit = sidebarConfig.sessionPageSize,
  sortBy = "updated_at",
  searchScope = "all",
}: {
  after?: string;
  searchQuery: string;
  searchScope?: SessionSearchScope;
  includeArchived: boolean;
  project?: string;
  visibility?: "mine" | "shared" | "archived";
  queryClient: QueryClient;
  signal?: AbortSignal;
  limit?: number;
  sortBy?: SessionSortBy;
}): Promise<ConversationsPage> {
  // Match the visible order so pagination selects the same session window.
  const params = new URLSearchParams({
    order: "desc",
    sort_by: sortBy,
    limit: String(limit),
    visibility: visibility ?? "all",
    ...(!searchQuery ? { expand_families: "true" } : {}),
  });
  if (after) params.set("after", after);
  if (searchQuery) params.set("search_query", searchQuery);
  if (searchQuery && searchScope !== "all") params.set("search_scope", searchScope);
  // Only request archived rows when the toggle is on, so the default
  // sidebar never pays to fetch them. The server excludes archived
  // sessions unless include_archived=true.
  if (includeArchived) params.set("include_archived", "true");
  // Scope to one project's sessions server-side. A falsy project (`undefined`
  // or `""`) is the "all projects" list, so no param is sent — matching the
  // query key (which drops `project`) and the cache-membership check. This
  // list never requests the server's "unfiled" (`project=`) slice.
  if (project) params.set("project", project);
  // Bound fetches with a client-side deadline (see SEARCH_FETCH_TIMEOUT_MS and
  // LIST_FETCH_TIMEOUT_MS): a search whose server-side index is missing can
  // hang, and a stalled backend would otherwise hold the sidebar's spinner
  // open for minutes. Search keeps its own, shorter-than-server timeout
  // (terminal on expiry, so the abort re-raises untouched); plain list
  // pagination layers the list deadline on the query's cancellation signal and
  // retries a timeout like any other transient failure.
  const url = `/v1/sessions?${params.toString()}`;
  const readMarker = muteReadMarker();
  // Taken before the request, so a stream report that arrives while it is in flight can
  // be told apart from the state this response describes.
  const sinceOrder = currentPendingOrder();
  // Bound fetches with a client-side deadline (see SEARCH_FETCH_TIMEOUT_MS and
  // LIST_FETCH_TIMEOUT_MS): a search whose server-side index is missing can
  // hang, and a stalled backend would otherwise hold the sidebar's spinner
  // open for minutes. Search keeps its own timeout (terminal on expiry);
  // plain list pagination layers the list deadline on the query's cancellation
  // signal and converts an expiry into a retryable gateway-timeout error.
  let res: Response;
  try {
    res = await authenticatedFetch(url, {
      signal: searchQuery
        ? AbortSignal.timeout(SEARCH_FETCH_TIMEOUT_MS)
        : listDeadlineSignal(requestSignal),
    });
  } catch (error) {
    rethrowListTimeout(error, !searchQuery);
    throw error;
  }
  // Carries the server's `code`, so a dead cursor stays recognizable as
  // `stale_cursor` instead of an opaque "400 Bad Request".
  if (!res.ok) throw await apiErrorFromResponse(res);
  // The deadline signal also governs the body stream; a mid-body expiry is
  // converted the same way as the headers.
  let wirePage: ConversationsPage;
  try {
    wirePage = (await res.json()) as ConversationsPage;
  } catch (error) {
    rethrowListTimeout(error, !searchQuery);
    throw error;
  }
  // Main list reads preserve newer streamed pending fields; pinned and project-folder reads are not guarded.
  const page = keepNewerPendingState(wirePage, sinceOrder);
  // Seed the session→host map from every list row, not just sessions the user
  // has opened (which is all `sessionFromWire` covers). Two payoffs: (1) the
  // modal-host pick (`resolveModalHost`, latched on this query's first settle)
  // sees ALL the user's sessions, so it picks the true most-common host rather
  // than whichever single session happened to be fetched individually first;
  // (2) a session-scoped request (`/v1/sessions/{id}/*`) issued before that
  // session's own snapshot loads still keys to the right replica instead of
  // falling back to the modal. host_id is fixed for a session's life, so this
  // can't seed a stale value; a hostless row clears any prior mapping.
  for (const row of page.data) {
    setSessionHost(row.id, sessionRoutingHostId(row.host_id, row.labels));
    setSessionParent(row.id, row.parent_session_id, row.labels);
  }
  return applySessionTombstones(
    withRecentlyCreated(
      page,
      after,
      searchQuery,
      project,
      includeArchived,
      queryClient,
      visibility,
    ),
    readMarker,
    !includeArchived && visibility !== "archived",
    page,
    project,
  );
}

/**
 * Fetch the conversations list with cursor-based pagination.
 *
 * Page size comes from SidebarConfig (default 30), sorted descending by
 * `updated_at` (latest message first). `searchQuery` is forwarded to the server as
 * `?search_query=` so filtering happens server-side; callers should
 * debounce the value before passing it. `includeArchived` controls
 * whether archived sessions are fetched — it's part of the query key
 * so toggling it triggers a refetch.
 *
 * `project` optionally scopes the list to one project's sessions
 * (`?project=`, filtered server-side). It's only woven into the query key
 * when set, so the default sidebar / search callers keep their existing
 * three-element key and cache entry; a non-empty `project` produces a
 * distinct four-element key that refetches when the picker changes. Used by
 * the Archived settings view's project filter.
 */
// Latch so the list_sessions CUJ times only the first full-list fetch per app
// load. `useConversations` is observed by several components sharing one query
// cache, and it also refetches on a background poll / WS reconcile / pagination —
// none of which are the user "open the list" action. A module-scoped flag times
// exactly one fetch regardless of observer count, then stays latched.
let initialListLoadTimed = false;

/**
 * Keep the newer pending state of rows a list read returned.
 *
 * A list read can finish after a stream frame that changed a row it also read, and
 * then restore the older count. A stream report keeps its place over the read only
 * when it arrived after the read started and carries a newer revision. A report from
 * before the read started loses, so a server that reset its revisions still wins.
 *
 * @param page - The page a list read just returned.
 * @param sinceOrder - The stream order taken when the read started.
 * @returns The page, with rows' pending fields replaced where a newer stream report exists.
 */
export function keepNewerPendingState(
  page: ConversationsPage,
  sinceOrder: number,
): ConversationsPage {
  let changed = false;
  const data = page.data.map((row) => {
    const fetchedRevision = row.pending_elicitations_revision;
    if (fetchedRevision === undefined) return row;
    const streamed = streamPendingStateSince(row.id, sinceOrder);
    if (streamed === undefined || streamed.revision <= fetchedRevision) return row;
    changed = true;
    return {
      ...row,
      pending_elicitations_count: streamed.count,
      pending_elicitations_revision: streamed.revision,
    };
  });
  return changed ? { ...page, data } : page;
}

export async function timeInitialConversationLoad(
  pageParam: unknown,
  visibility: "mine" | "shared" | "archived" | undefined,
  fetchPage: () => Promise<ConversationsPage>,
): Promise<ConversationsPage> {
  if (
    initialListLoadTimed ||
    pageParam !== undefined ||
    (visibility !== undefined && visibility !== "mine")
  )
    return fetchPage();
  initialListLoadTimed = true;
  const interaction = startTimedInteraction("list_sessions");
  try {
    const page = await fetchPage();
    interaction.complete();
    return page;
  } catch (error) {
    interaction.fail();
    throw error;
  }
}

export function useConversations(
  searchQuery = "",
  includeArchived = false,
  options: UseConversationsOptions = {},
  project?: string,
  visibility?: "mine" | "shared" | "archived",
) {
  // Live updates arrive over the `WS /v1/sessions/updates` push stream
  // (SessionUpdatesProvider), which patches this cache in place as watched
  // sessions change. The stream only watches ids already present in this
  // tab's cache. Only the visible sidebar list opts into low-rate HTTP
  // reconciliation while connected, so sessions created in another tab / CLI
  // enter the sidebar without making every consumer poll `/v1/sessions`.
  // If the socket is down, all consumers use a safety poll.
  const streamConnected = useSessionUpdatesConnected();
  const queryClient = useQueryClient();
  const { sessionPageSize } = useContext(SidebarConfigContext);
  // Keep the base three-element key for the unfiltered callers (byte-for-byte
  // unchanged, so the sidebar / rename / push-delta paths are untouched); only
  // append `project` for a concrete name; append `visibility` only when set so
  // the "mine"/"shared" tab queries get their own cache entries without
  // disturbing the existing all-sessions key used by every other caller.
  const sortBy = options.sortBy ?? "updated_at";
  const queryKey =
    sortBy === "created_at"
      ? ["conversations", searchQuery, includeArchived, project ?? null, visibility, sortBy]
      : visibility
        ? ["conversations", searchQuery, includeArchived, project ?? null, visibility]
        : project
          ? ["conversations", searchQuery, includeArchived, project]
          : ["conversations", searchQuery, includeArchived];
  const query = useInfiniteQuery({
    queryKey,
    // `signal` aborts a superseded or unmounted list fetch and its remaining page
    // walk. Searches keep their own timeout signal instead (fetchConversationsPage).
    queryFn: async ({ pageParam, signal }) => {
      const fetchPage = () =>
        fetchConversationsPage({
          after: pageParam as string | undefined,
          searchQuery,
          includeArchived,
          project,
          visibility,
          queryClient,
          limit: sessionPageSize,
          sortBy,
          signal,
        });
      return timeInitialConversationLoad(pageParam, visibility, fetchPage);
    },

    initialPageParam: undefined as string | undefined,
    getNextPageParam: (lastPage) =>
      lastPage.has_more ? (lastPage.last_id ?? undefined) : undefined,
    // Data is kept fresh for 30 s so components that mount in quick
    // succession after the initial fetch (AppShell, Sidebar, ChatPage)
    // share the cache instead of each triggering a background refetch.
    // The WS stream handles real-time updates within that window.
    staleTime: options.snapshot ? "static" : 30_000,
    ...(options.snapshot
      ? {
          refetchOnMount: false,
          refetchOnWindowFocus: false,
          refetchOnReconnect: false,
          meta: { snapshot: true },
        }
      : {}),
    // A client-side search timeout is terminal — retrying would just re-arm the
    // same slow request (default 3×) and prolong the spinner.
    // A stale cursor is terminal for that page param too: the row it names is
    // gone, so a retry reissues the same doomed cursor. The restart below
    // recovers it instead.
    retry: retryListFetch,
    refetchInterval: options.snapshot
      ? false
      : (options.refreshIntervalMs ??
        (streamConnected
          ? options.reconcileWhileConnected
            ? CONNECTED_STREAM_REFETCH_INTERVAL_MS
            : false
          : DISCONNECTED_STREAM_REFETCH_INTERVAL_MS)),
    // Lets callers mount the hook unconditionally while suppressing the fetch
    // until it's actually needed (e.g. the sidebar's tab-scoped query is
    // disabled when the user is not on the "mine" or "shared" tab).
    enabled: options.enabled ?? true,
    // Coalesce the live-updates object churn for consumers that opt in (see
    // UseConversationsOptions.notifyOnChangeProps). Mutable copy — the query
    // options type wants a mutable array.
    ...(options.notifyOnChangeProps
      ? { notifyOnChangeProps: [...options.notifyOnChangeProps] }
      : {}),
  });
  // A session deleted between two scroll pages kills the cursor; reload the
  // list from page 1 rather than replacing the sidebar with the raw 400.
  useRestartOnStaleCursor(queryKey);
  return query;
}

/**
 * One palette search group; keyed outside `["conversations"]`, which patches rows
 * live. Dropped once unobserved, so a later search never shows a stale row.
 * Matches archived sessions too unless ``includeArchived`` is false.
 */
export function useSessionSearch(
  searchQuery: string,
  searchScope: SessionSearchScope,
  {
    enabled = true,
    limit = 10,
    includeArchived = true,
  }: { enabled?: boolean; limit?: number; includeArchived?: boolean } = {},
) {
  const queryClient = useQueryClient();
  const queryKey = ["session-search", searchQuery, searchScope, limit, includeArchived];
  const query = useInfiniteQuery({
    queryKey,
    queryFn: ({ pageParam }) =>
      fetchConversationsPage({
        after: pageParam,
        searchQuery,
        searchScope,
        includeArchived,
        queryClient,
        limit,
      }),
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (lastPage) =>
      lastPage.has_more ? (lastPage.last_id ?? undefined) : undefined,
    staleTime: 0,
    gcTime: 0,
    retry: retryListFetch,
    enabled: enabled && searchQuery !== "",
  });
  useRestartOnStaleCursor(queryKey);
  return query;
}

/** PATCH /v1/sessions/{id} — exported for direct unit testing. */
export async function renameConversation(id: string, title: string): Promise<Conversation> {
  const res = await authenticatedFetch(`/v1/sessions/${encodeURIComponent(id)}`, {
    method: "PATCH",
    // A newer rename supersedes this one's rate-limited retry, which would undo it.
    retryRateLimited: true,
    replaces: `session:${id}:title`,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ title }),
  });
  // Prefer the server's structured message (e.g. a storage backend
  // rejecting characters in titles) over the bare status line, so the
  // rename-failed toast tells the user what was wrong with the title.
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as Conversation;
}

/**
 * Archive or unarchive a conversation via `PATCH /v1/sessions/{id}`.
 *
 * Exported for direct unit testing. `archived` is sent as the new
 * desired state, so the same helper handles both archive (`true`) and
 * unarchive (`false`). `deleteWorktree` (archive only) asks the server to
 * remove the session's worktree directory once its teardown runs.
 */
export async function archiveConversation(
  id: string,
  archived: boolean,
  deleteWorktree = false,
): Promise<Conversation> {
  const res = await authenticatedFetch(`/v1/sessions/${encodeURIComponent(id)}`, {
    method: "PATCH",
    // An Undo (or any newer archive/unarchive) supersedes this one's rate-limited retry,
    // which would otherwise archive the session again after it.
    retryRateLimited: true,
    replaces: `session:${id}:archived`,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(
      archived && deleteWorktree ? { archived, delete_worktree: true } : { archived },
    ),
  });
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
  return (await res.json()) as Conversation;
}

/**
 * DELETE /v1/sessions/{id} — exported for direct unit testing.
 *
 * `deleteBranch` opts into worktree cleanup (`?delete_branch=true`):
 * the server removes the worktree directory and deletes its branch.
 * See designs/SESSION_GIT_WORKTREE.md.
 */
export async function deleteConversation(id: string, deleteBranch = false): Promise<void> {
  const query = deleteBranch ? "?delete_branch=true" : "";
  const res = await authenticatedFetch(`/v1/sessions/${encodeURIComponent(id)}${query}`, {
    method: "DELETE",
    retryRateLimited: true,
  });
  // Prefer the server's `error.message` (e.g. runner-offline worktree
  // cleanup) over the bare status line so the delete-failed toast is
  // actionable instead of "404 Not Found".
  if (!res.ok) throw await apiErrorFromResponse(res);
  // Drop any client-side queued messages for the now-deleted session; bound to
  // a dead conversation, they could never flush.
  useChatStore.getState().clearQueuedMessages(id);
  // A deleted conversation must stop pumping and let go of its stream.
  releaseConversation(id);
}

/**
 * Rename a conversation via `PATCH /v1/sessions/{id}`.
 *
 * Optimistic: the new title is overlaid into every cached list/snapshot
 * query in `onMutate`, so the sidebar row repaints on the next frame
 * rather than after the PATCH round-trips (which showed the old name
 * for the request's duration). `onSuccess` re-overlays the
 * server-confirmed row to pick up the authoritative `updated_at`;
 * `onError` restores the pre-rename title.
 *
 * Overlaying in place instead of invalidating is deliberate:
 * `GET /v1/sessions` may serve titles from a search index that catches
 * up to the rename asynchronously (the Databricks deployment lists via
 * search-midtier over WHS), so an immediate refetch races the reindex
 * and loses — the sidebar would keep the old name until the next
 * reconciliation. List membership and ordering converge later via the
 * `WS /v1/sessions/updates` stream and the low-rate reconciliation
 * polls. Callers (the sidebar row) trigger this on blur / Enter in
 * the inline-edit input.
 */
/** The title a session's caches held, by source, for a rename to roll back to. */
interface TitleSnapshot {
  list: string | null | undefined;
  session: string | null | undefined;
  backfill: string | null | undefined;
}

/**
 * Per session, the title before its oldest rename still pending, and how many are pending. A
 * rename that replaced one refused with 429 rolls back past it to this title, since the one it
 * replaced never reached the server. A rename that lands moves it to the server's title, unless
 * a newer rename already landed (`confirmedSeq`, from the order renames were made).
 */
const renameBaselines = new Map<
  string,
  {
    previous: TitleSnapshot;
    pending: number;
    confirmedSeq: number;
    landedAt: number;
    landedSeq: number;
  }
>();
let renameSeq = 0;

/** Record that rename *seq* landed with *title*; false when a newer one already had. */
function confirmRename(id: string, seq: number, title: string | null): boolean {
  const chain = renameBaselines.get(id);
  if (chain === undefined || seq <= chain.confirmedSeq) return false;
  chain.previous = { list: title, session: title, backfill: title };
  chain.confirmedSeq = seq;
  return true;
}

export function useRenameConversation() {
  const queryClient = useQueryClient();

  // Overlay a title into every cache holding a row for this session. Shared
  // with the `session.title` SSE handler so a terminal-side `/rename` and a
  // Web UI rename patch exactly the same caches.
  const overlayTitle = (id: string, title: string | null, updatedAt?: number) =>
    overlayTitleIntoCaches(queryClient, id, title, updatedAt);

  return useMutation({
    mutationFn: ({ id, title }: { id: string; title: string }) => renameConversation(id, title),
    // Paint the new name immediately; snapshot the current title so a
    // failed PATCH can roll back to whatever the caches held before. The
    // sidebar reads from the ["conversations"] lists, so prefer that row's
    // title and fall back to the snapshot / backfill caches.
    onMutate: async ({ id, title }) => {
      // Cancel any in-flight list refetch (the reconcile poll or a WS-triggered
      // fetch) so it can't resolve after this overlay and clobber the new title
      // with the stale search-indexed name.
      await Promise.all([
        queryClient.cancelQueries({ queryKey: ["conversations"] }),
        queryClient.cancelQueries({ queryKey: ["project-sessions"] }),
      ]);
      // Find the row's current title in whichever list cache holds it — the
      // flat sidebar list or a project folder — so a failed PATCH can revert.
      let listTitle: string | null | undefined;
      for (const queryKey of [["conversations"], ["project-sessions"]]) {
        for (const [, data] of queryClient.getQueriesData<ConversationsInfiniteData>({
          queryKey,
        })) {
          const row = data?.pages.flatMap((page) => page.data).find((conv) => conv.id === id);
          if (row) {
            listTitle = row.title;
            break;
          }
        }
        if (listTitle !== undefined) break;
      }
      const previous: TitleSnapshot = {
        list: listTitle,
        session: queryClient.getQueryData<Session>(["session", id])?.title,
        backfill: queryClient.getQueryData<Conversation | null>(["conversation-backfill", id])
          ?.title,
      };
      const chain = renameBaselines.get(id);
      renameBaselines.set(id, {
        previous: chain?.previous ?? previous,
        pending: (chain?.pending ?? 0) + 1,
        confirmedSeq: chain?.confirmedSeq ?? 0,
        landedAt: chain?.landedAt ?? 0,
        landedSeq: chain?.landedSeq ?? 0,
      });
      overlayTitle(id, title);
      renameSeq += 1;
      // A list fetch while this waits out a 429 would bring the old title back.
      pendingTitles.set(id, { title, seq: renameSeq });
      return { snapshot: previous, seq: renameSeq };
    },
    onError: (err, { id, title }, context) => {
      // Superseded by a newer rename, which has painted its title and reports for itself. If
      // this one landed anyway, the server holds its title, so that's what to roll back to,
      // and what to show if the newer ones have all failed already.
      if (isSupersededWrite(err)) {
        if (
          context &&
          supersededWriteLanded(err) &&
          confirmRename(id, context.seq, title) &&
          renameBaselines.get(id)?.pending === 1
        ) {
          overlayTitle(id, title);
        }
        return;
      }
      // Restore the first title we managed to snapshot, from before any rename this one
      // replaced. A snapshotted null (previously-untitled row) is a real value to restore;
      // only skip when we never captured a title at all (all sources undefined).
      const previous = renameBaselines.get(id)?.previous ?? context?.snapshot;
      const restored =
        previous?.list !== undefined
          ? previous.list
          : previous?.session !== undefined
            ? previous.session
            : previous?.backfill;
      if (restored !== undefined) overlayTitle(id, restored);
      // Rolled back: a refresh before an older rename settles mustn't paint this title again.
      if (context && pendingTitles.get(id)?.seq === context.seq) pendingTitles.delete(id);
      // The inline editor has unmounted by the time the PATCH settles, so
      // (like a failed delete) the toast is the only failure signal — without
      // it the row just flickers back to the old name. Keep it until dismiss
      // and carry the server's reason so the user knows what to change.
      showToast(renameFailedToast(title, err), { duration: 0 });
    },
    onSuccess: (updated, _variables, context) => {
      // The PATCH bumps server `updated_at`, which the unseen tracker
      // would otherwise read as new messages even though the user
      // initiated this themselves. Anchor the seen-baseline to the
      // server's new updated_at so the next refetch reports not unseen.
      markConversationSeen(updated.id, updated.updated_at);
      // An answer the server wrote before one already shown arrived late: its title is stale.
      // `updated_at` is in seconds, so within one second the order renames were made decides.
      const chain = renameBaselines.get(updated.id);
      const seq = context?.seq ?? Number.MAX_SAFE_INTEGER;
      if (
        chain !== undefined &&
        (updated.updated_at < chain.landedAt ||
          (updated.updated_at === chain.landedAt && seq < chain.landedSeq))
      ) {
        return;
      }
      if (chain !== undefined) {
        chain.landedAt = updated.updated_at;
        chain.landedSeq = seq;
      }
      // Reconcile with the server-confirmed title + authoritative updated_at.
      overlayTitle(updated.id, updated.title, updated.updated_at);
      if (context) confirmRename(updated.id, context.seq, updated.title);
    },
    onSettled: (_data, _error, { id }) => {
      const chain = renameBaselines.get(id);
      if (chain !== undefined && --chain.pending === 0) {
        renameBaselines.delete(id);
        pendingTitles.delete(id);
      }
    },
  });
}

/**
 * Archive / unarchive a conversation via `PATCH /v1/sessions/{id}`.
 *
 * Optimistic: `onMutate` overlays the new `archived` flag into every cached
 * list (see `overlayArchivedIntoCaches`), so the sidebar — which filters
 * archived rows out client-side — repaints on the next frame instead of after
 * the PATCH round-trips. `onError` reconciles the flag from the server (the
 * row returns to its old section) and toasts. `onSuccess` anchors the unseen
 * tracker (the PATCH bumps server `updated_at`, which would otherwise flag the
 * user's own archive as new activity) and refreshes the project caches, which
 * read the DB directly (no search-index lag).
 */
/**
 * Snapshot of every cache an optimistic archive overlays — the flat lists,
 * the project folders, and the pinned backfill — captured before the overlay
 * so a failed archive rolls back to exactly this state. Mirrors delete's
 * `DeletedListsSnapshot`: restoring the snapshot rather than refetching keeps
 * the rollback off the search-indexed list fetch, which lags the write and
 * would otherwise resurrect a row that DID archive (a bulk partial failure).
 */
interface ArchiveListsSnapshot {
  lists: [readonly unknown[], ConversationsInfiniteData | undefined][];
  pinned: PinnedConversationsResult | undefined;
  family: boolean;
  /** The archived sessions' own fetched rows, such as the sidebar's open-session row. */
  backfill: [string, Conversation | null | undefined][];
}

function snapshotArchiveLists(
  queryClient: QueryClient,
  ids: readonly string[],
): ArchiveListsSnapshot {
  return {
    family: ids.some((id) => !!findCachedConversationRow(queryClient, id)?.family),
    lists: [
      ...queryClient.getQueriesData<ConversationsInfiniteData>({ queryKey: ["conversations"] }),
      ...queryClient.getQueriesData<ConversationsInfiniteData>({ queryKey: ["project-sessions"] }),
    ],
    pinned: queryClient.getQueryData<PinnedConversationsResult>(PINNED_CONVERSATIONS_KEY),
    backfill: ids.map((id) => [
      id,
      queryClient.getQueryData<Conversation | null>(["conversation-backfill", id]),
    ]),
  };
}

function restoreArchiveLists(queryClient: QueryClient, snapshot: ArchiveListsSnapshot): void {
  for (const [key, data] of snapshot.lists) queryClient.setQueryData(key, data);
  queryClient.setQueryData(PINNED_CONVERSATIONS_KEY, snapshot.pinned);
  for (const [id, row] of snapshot.backfill) restoreOpenSessionRow(queryClient, id, row);
}

/**
 * Put back a fetched open-session row that a failed write overlaid. A removal
 * that landed meanwhile sticks: a local delete or leave drops the entry, and a
 * remote one (`SessionUpdatesProvider`) leaves it `null`.
 *
 * @param queryClient - The app QueryClient.
 * @param id - Session whose `["conversation-backfill", id]` row to restore.
 * @param row - The row snapshotted before the write.
 */
function restoreOpenSessionRow(
  queryClient: QueryClient,
  id: string,
  row: Conversation | null | undefined,
): void {
  const key = ["conversation-backfill", id];
  if (row && queryClient.getQueryData<Conversation | null>(key)) {
    queryClient.setQueryData<Conversation | null>(key, row);
  }
}

/**
 * Drop conversations from the pinned backfill cache — a pinned session outside
 * the paginated window lives only there, so the list overlay can't hide it.
 */
function dropFromPinnedCache(queryClient: QueryClient, ids: Iterable<string>): void {
  const drop = new Set(ids);
  queryClient.setQueryData<PinnedConversationsResult>(PINNED_CONVERSATIONS_KEY, (old) =>
    old ? { ...old, conversations: old.conversations.filter((c) => !drop.has(c.id)) } : old,
  );
}

async function paintConversationsArchived(
  queryClient: QueryClient,
  ids: readonly string[],
  archived: boolean,
): Promise<{ snapshot: ArchiveListsSnapshot; marked?: Map<string, ArchiveTombstone> }> {
  await Promise.all([
    queryClient.cancelQueries({ queryKey: ["conversations"] }),
    queryClient.cancelQueries({ queryKey: ["project-sessions"] }),
    queryClient.cancelQueries({ queryKey: PINNED_CONVERSATIONS_KEY }),
    // Cancelling a first fetch would leave the row empty with nothing to refetch it.
    ...ids
      .filter((id) => queryClient.getQueryData(["conversation-backfill", id]) !== undefined)
      .map((id) => queryClient.cancelQueries({ queryKey: ["conversation-backfill", id] })),
  ]);
  const marked = archived ? markSessionsArchiving(ids) : undefined;
  if (!archived) unmarkSessionsArchiving(ids);
  const snapshot = snapshotArchiveLists(queryClient, ids);
  for (const id of ids) overlayArchivedIntoCaches(queryClient, id, archived);
  if (archived) dropFromPinnedCache(queryClient, ids);
  return { snapshot, marked };
}

export function useArchiveConversation() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({
      id,
      archived,
      deleteWorktree = false,
    }: {
      id: string;
      archived: boolean;
      deleteWorktree?: boolean;
    }) => archiveConversation(id, archived, deleteWorktree),
    onMutate: ({ id, archived }) => paintConversationsArchived(queryClient, [id], archived),
    onError: (err, { id, archived }, context) => {
      if (archived && context?.marked !== undefined) {
        const marked = context.marked.get(id);
        const live = archivingSessions.get(id);
        if (live !== undefined && live !== marked) return;
        unmarkSessionsArchiving([id], context.marked);
      }
      // Superseded by a newer archive or unarchive (Undo), which has painted its own state.
      if (isSupersededWrite(err)) return;
      // Roll back to exactly the pre-archive caches, synchronously — so the
      // row (and any dropped pin) returns at once, rather than waiting on a
      // search-indexed refetch that lags the write.
      if (context?.snapshot) restoreArchiveLists(queryClient, context.snapshot);
      reapplyLiveSessionTombstones(queryClient);
      showToast(
        archived
          ? "Couldn't archive the session — it's back in the sidebar."
          : "Couldn't unarchive the session.",
      );
    },
    onSuccess: (updated, { archived }, context) => {
      markConversationSeen(updated.id, updated.updated_at);
      queryClient.setQueryData<Session>(["session", updated.id], (old) =>
        old ? { ...old, archived } : old,
      );
      settleUpdatedAtIntoCaches(queryClient, updated.id, updated.updated_at);
      settleOpenSessionRow(queryClient, updated.id, { archived });
      if (archived && context?.marked !== undefined) {
        expireSessionsArchiving(context.marked, [updated.id]);
      }
      if (context?.snapshot.family) invalidateFamilyLists(queryClient);
      // Archiving/unarchiving the last (or first) non-archived member of a
      // project removes/restores it from the server's project list, and adds
      // or drops it from that project folder's own paginated list. These read
      // the DB directly, so refetching them can't resurrect the archived row.
      void queryClient.invalidateQueries({ queryKey: ["projects"] });
      void queryClient.invalidateQueries({ queryKey: ["project-sessions"] });
      // Archive membership just changed, so the archived-view picker's option
      // set may have gained/lost a project.
      void queryClient.invalidateQueries({ queryKey: ARCHIVED_PROJECT_NAMES_KEY });
    },
  });
}

/**
 * Splice conversations out of every cached sidebar list at once.
 *
 * Covers the global `["conversations", ...]` variants, each project
 * folder's own `["project-sessions", <name>]` list (same page shape), and
 * the sibling Pinned cache the two sweeps above don't reach — a deleted
 * pinned row would otherwise linger there until a reload.
 *
 * Patched in place rather than invalidated: `GET /v1/sessions` may be
 * served from a search index that catches up to the delete asynchronously
 * (the Databricks deployment lists via search-midtier over WHS), so a
 * refetch races the reindex and can resurrect the row (the same race
 * `useRenameConversation` documents for titles).
 *
 * @param queryClient - The app QueryClient.
 * @param ids - Conversation ids to drop from the lists.
 */
function removeConversationsFromLists(queryClient: QueryClient, ids: Set<string>): void {
  for (const queryKey of [["conversations"], ["project-sessions"]]) {
    for (const [key, data] of queryClient.getQueriesData<ConversationsInfiniteData>({
      queryKey,
    })) {
      const { data: next, removed } = removeIdsFromPages(data, ids);
      if (removed) queryClient.setQueryData(key, next);
    }
  }
  queryClient.setQueryData<PinnedConversationsResult>(PINNED_CONVERSATIONS_KEY, (old) =>
    old ? { ...old, conversations: old.conversations.filter((c) => !ids.has(c.id)) } : old,
  );
}

function reapplyLiveSessionTombstones(queryClient: QueryClient): void {
  const archiving = new Set(archivingSessions.keys());
  for (const id of archiving) overlayArchivedIntoCaches(queryClient, id, true);
  if (archiving.size > 0) dropFromPinnedCache(queryClient, archiving);
  if (deletingSessionIds.size > 0) {
    removeConversationsFromLists(queryClient, new Set(deletingSessionIds));
  }
}

/** Every cached list touched by an optimistic delete, as it was before. */
type DeletedListsSnapshot = ArchiveListsSnapshot;

/**
 * Paint a delete before the server confirms it: hide the sessions from
 * every list fetch, then splice their rows out of the cached lists.
 *
 * In-flight list refetches are cancelled first so one can't resolve after
 * the splice and repaint the rows the user just deleted.
 *
 * @param queryClient - The app QueryClient.
 * @param ids - Conversation ids being deleted.
 * @returns The pre-delete cache state, for `restoreDeletedConversations`.
 */
async function paintConversationsDeleted(
  queryClient: QueryClient,
  ids: readonly string[],
): Promise<DeletedListsSnapshot> {
  markSessionsDeleting(ids);
  await Promise.all([
    queryClient.cancelQueries({ queryKey: ["conversations"] }),
    queryClient.cancelQueries({ queryKey: ["project-sessions"] }),
    queryClient.cancelQueries({ queryKey: PINNED_CONVERSATIONS_KEY }),
  ]);
  const snapshot = snapshotArchiveLists(queryClient, ids);
  removeConversationsFromLists(queryClient, new Set(ids));
  return snapshot;
}

/**
 * Put optimistically-removed rows back after a failed delete.
 *
 * Restores the snapshot wholesale (the same rollback shape
 * `useMoveToProject` uses) rather than re-deriving positions, then
 * re-splices whatever DID delete — a bulk delete can fail for only part
 * of its selection. The lists are invalidated afterwards so the server
 * reconciles the window the snapshot froze over.
 *
 * @param queryClient - The app QueryClient.
 * @param snapshot - Cache state captured by `paintConversationsDeleted`.
 * @param failedIds - Conversation ids whose delete failed (rows return).
 * @param deletedIds - Conversation ids that did delete (rows stay gone).
 */
function restoreDeletedConversations(
  queryClient: QueryClient,
  snapshot: DeletedListsSnapshot | undefined,
  failedIds: readonly string[],
  deletedIds: readonly string[] = [],
): void {
  unmarkSessionsDeleting(failedIds);
  if (snapshot) {
    for (const [key, data] of snapshot.lists) queryClient.setQueryData(key, data);
    queryClient.setQueryData(PINNED_CONVERSATIONS_KEY, snapshot.pinned);
    if (deletedIds.length > 0) removeConversationsFromLists(queryClient, new Set(deletedIds));
  }
  void queryClient.invalidateQueries({ queryKey: ["conversations"] });
  void queryClient.invalidateQueries({ queryKey: ["project-sessions"] });
}

/**
 * Drop the caches that only a confirmed delete makes dead: the
 * per-session snapshot and the pinned-row backfill entry (a pinned
 * session would otherwise re-enter the sidebar from the still-fresh
 * `["conversation-backfill", id]` entry the moment it leaves the
 * paginated pages, and stay until a full reload).
 *
 * @param queryClient - The app QueryClient.
 * @param ids - Conversation ids the server confirmed deleted.
 */
function finalizeDeletedConversations(
  queryClient: QueryClient,
  ids: readonly string[],
  snapshot?: DeletedListsSnapshot,
): void {
  for (const id of ids) {
    queryClient.removeQueries({ queryKey: ["conversation-backfill", id] });
    queryClient.removeQueries({ queryKey: ["session", id] });
  }
  expireSessionsDeleting([...ids]);
  if (snapshot?.family) invalidateFamilyLists(queryClient);
  // Deleting the last member of a project empties it, so refresh the
  // project list to drop the now-empty folder. Unlike the conversations
  // list, /v1/sessions/projects reads the DB directly (no search-index
  // lag), so this can't resurrect the deleted rows.
  void queryClient.invalidateQueries({ queryKey: ["projects"] });
  // Deleting an archived session may empty its project of archived members.
  void queryClient.invalidateQueries({ queryKey: ARCHIVED_PROJECT_NAMES_KEY });
}

/**
 * User-facing copy when an optimistic session delete is rolled back.
 *
 * Bare HTTP status lines (`"404 Not Found"`) are not appended — they
 * are what made the runner-offline worktree failure look like a missing
 * session. Structured server messages (409 conflict, etc.) are.
 */
function deleteFailedToast(label: string | null | undefined, err: unknown): string {
  const restored = label
    ? `Couldn't delete ${label} — it's back in the sidebar.`
    : "Couldn't delete the session — it's back in the sidebar.";
  const serverMessage = err instanceof Error ? err.message.trim() : "";
  if (!serverMessage || /^\d{3}\b/.test(serverMessage)) return restored;
  return `${restored} ${serverMessage}`;
}

/**
 * User-facing copy when an optimistic session rename is rolled back.
 *
 * Same status-line policy as {@link deleteFailedToast}: a structured
 * server message (a storage backend rejecting title characters, a
 * permission failure) is appended; a bare `"400 Bad Request"` is not.
 */
function renameFailedToast(title: string, err: unknown): string {
  const reverted = `Couldn't rename the session to "${title}" — its previous name is back.`;
  const serverMessage = err instanceof Error ? err.message.trim() : "";
  if (!serverMessage || /^\d{3}\b/.test(serverMessage)) return reverted;
  return `${reverted} ${serverMessage}`;
}

/**
 * Delete a conversation: stop the running session, then
 * `DELETE /v1/sessions/{id}`.
 *
 * The DELETE route tears down resources (env, terminals) and removes the
 * conversation row, but only the `stop_session` event tears down a
 * host-spawned session's dedicated runner — without it that runner stays
 * connected after the chat is gone. We send the same `stop_session` the
 * Stop action uses first so the live process is terminated as part of the
 * delete.
 *
 * The stop is best-effort: a failure (offline/wedged runner, an
 * already-stopped or never-running session) must not block the
 * delete, so it's swallowed and the DELETE proceeds regardless.
 *
 * Optimistic: the row leaves every cached list in `onMutate`, so the
 * sidebar repaints on the next frame instead of after the stop + DELETE
 * round-trip — server-side teardown (runner resources, worktree, managed
 * sandbox) can take seconds, which is what made delete feel slower than
 * archive. The session is tombstoned for that window so a concurrent list
 * fetch can't repaint the row (see `applySessionTombstones`); `onError`
 * drops the tombstone and refetches, restoring the row. Callers (the
 * sidebar row) are responsible for navigating away from `/c/{id}` if the
 * deleted conversation is the active one.
 */
export function useStopAndDeleteConversation() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ id, deleteBranch = false }: { id: string; deleteBranch?: boolean }) => {
      try {
        await stopSession(id);
      } catch {
        // Best-effort: proceed with delete even if the stop didn't land.
      }
      await deleteConversation(id, deleteBranch);
    },
    onMutate: async ({ id }) => {
      // Snapshot the label before the row leaves the cache — a failure
      // toast fired later can no longer look it up.
      const row = findCachedConversationRow(queryClient, id);
      const snapshot = await paintConversationsDeleted(queryClient, [id]);
      return { label: row ? conversationDisplayLabel(row) : null, snapshot };
    },
    onError: (err, { id }, context) => {
      restoreDeletedConversations(queryClient, context?.snapshot, [id]);
      // The row is back in the sidebar but nothing else marks it as failed
      // (the row unmounted when it was spliced out, taking any in-row error
      // state with it), so the toast is the only failure signal. Keep it
      // until dismiss: a default-duration toast is easy to miss, and the
      // server message (runner offline / delete without branch) is the
      // only hint for what to do next.
      showToast(deleteFailedToast(context?.label, err), { duration: 0 });
    },
    onSuccess: (_data, { id }, context) => {
      finalizeDeletedConversations(queryClient, [id], context?.snapshot);
    },
  });
}

/**
 * Leave a session shared with you — revoking your OWN grant via
 * `DELETE /v1/sessions/{id}/permissions/{viewerId}` — so it drops out of the
 * sidebar. The server allows a self-revoke with only read access; `viewerId`
 * must be the caller's own id (the sidebar reads it from the resolved identity
 * it already uses to decide the row isn't owned).
 *
 * The row is spliced out of the cached list pages in place rather than
 * invalidated, for the same reason delete does it (see
 * `useStopAndDeleteConversation`): `GET /v1/sessions` may be served from a
 * search index that catches up asynchronously, so an immediate refetch can
 * resurrect the row the user just dismissed. Nothing is deleted server-side —
 * only the caller's grant — so the owner re-sharing brings it back.
 *
 * Callers are responsible for navigating away from `/c/{id}` when leaving the
 * session currently being viewed; it 404s for them afterwards.
 */
export function useLeaveSession() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ id, viewerId }: { id: string; viewerId: string }) =>
      revokePermission(id, viewerId),
    onSuccess: (_data, { id }) => {
      // The left session may still be readable by link, so no removed frame is
      // guaranteed; stop the keep-alive from re-injecting it.
      unmarkRecentlyCreated(id);
      const ids = new Set([id]);
      for (const queryKey of [["conversations"], ["project-sessions"]]) {
        for (const [key, data] of queryClient.getQueriesData<ConversationsInfiniteData>({
          queryKey,
        })) {
          const { data: next, removed } = removeIdsFromPages(data, ids);
          if (removed) queryClient.setQueryData(key, next);
        }
      }
      // Drop the per-session caches too, so the row can't re-enter the sidebar
      // from a still-fresh backfill entry once it leaves the paginated pages.
      queryClient.removeQueries({ queryKey: ["conversation-backfill", id] });
      queryClient.removeQueries({ queryKey: ["session", id] });
      queryClient.setQueryData<PinnedConversationsResult>(PINNED_CONVERSATIONS_KEY, (old) =>
        old ? { ...old, conversations: old.conversations.filter((c) => !ids.has(c.id)) } : old,
      );
    },
  });
}

/**
 * Stop a live session via `POST /v1/sessions/{id}/events` with a
 * `stop_session` event. Unlike delete, the conversation row and its
 * transcript are kept — only the running process is terminated (for
 * claude-native sessions the bound runner hard-kills its tmux pane).
 *
 * Invalidates the conversations list on success so the sidebar's
 * session-state badge reflects the now-stopped session. The runner
 * going offline also flips `runnerOnline`, which the row badge reads.
 * Also invalidates the per-session snapshot (`["session", id]`): the
 * header merges snapshot fields over the list row (snapshot winning),
 * so a snapshot left stale at the pre-stop state would clobber the
 * now-stopped state and the header's Stop gate would lag.
 */
export function useStopSession() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => stopSession(id),
    onSuccess: (_data, id) => {
      void queryClient.invalidateQueries({ queryKey: ["conversations"] });
      void queryClient.invalidateQueries({ queryKey: ["session", id] });
    },
  });
}

/**
 * Archive multiple conversations in parallel via `PATCH /v1/sessions/{id}`.
 *
 * Optimistic like the single-session archive: `onMutate` overlays the new flag
 * onto every selected row so the sidebar repaints immediately. Each session is
 * archived independently — individual failures don't block the rest — and
 * `onError` reconciles the whole selection from the server (rows whose PATCH
 * failed snap back). Returns the session IDs that failed.
 */
export function useBulkArchiveConversations() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({
      ids,
      archived,
      deleteWorktreeIds,
    }: {
      ids: string[];
      archived: boolean;
      /** Archived sessions whose worktree should also be removed. */
      deleteWorktreeIds?: ReadonlySet<string>;
    }) => {
      const results = await Promise.allSettled(
        ids.map((id) => archiveConversation(id, archived, deleteWorktreeIds?.has(id) === true)),
      );
      const failed: string[] = [];
      for (let i = 0; i < results.length; i++) {
        const result = results[i];
        // A row an Undo superseded didn't fail: the newer write owns it.
        if (result.status === "rejected") {
          if (!isSupersededWrite(result.reason)) failed.push(ids[i]);
        } else
          markConversationSeen(
            ids[i],
            (results[i] as PromiseFulfilledResult<Conversation>).value.updated_at,
          );
      }
      if (failed.length > 0) {
        throw new BulkConversationMutationError("archive", { failed, total: ids.length });
      }
      return results
        .filter((r): r is PromiseFulfilledResult<Conversation> => r.status === "fulfilled")
        .map((r) => r.value);
    },
    onMutate: ({ ids, archived }) => paintConversationsArchived(queryClient, ids, archived),
    onError: (err, { ids, archived }, context) => {
      // Partial failure: restore the pre-archive caches, then RE-apply the
      // overlay for the ids that DID archive so they stay hidden — only the
      // failed ids return. Restoring from the snapshot rather than refetching
      // ["conversations"] is what stops the search-index lag from resurrecting
      // the successful archives (the exact regression this reconcile guards).
      if (!context?.snapshot) return;
      const failed = new Set(err instanceof BulkConversationMutationError ? err.failed : ids);
      const succeeded = ids.filter((id) => !failed.has(id));
      if (archived && context.marked !== undefined) {
        unmarkSessionsArchiving(failed, context.marked);
        expireSessionsArchiving(context.marked, succeeded);
      }
      restoreArchiveLists(queryClient, context.snapshot);
      if (!archived) {
        for (const id of succeeded) overlayArchivedIntoCaches(queryClient, id, false);
      }
      reapplyLiveSessionTombstones(queryClient);
    },
    onSuccess: (data, { ids, archived }, context) => {
      if (archived && context?.marked !== undefined) {
        expireSessionsArchiving(context.marked, ids);
      }
      // A row an Undo superseded is the Undo's to settle; settling it here would undo the Undo.
      const done = new Set(data.map((row) => row.id));
      for (const id of ids) if (done.has(id)) settleOpenSessionRow(queryClient, id, { archived });
    },
    onSettled: (_data, _error, _variables, context) => {
      if (context?.snapshot.family) invalidateFamilyLists(queryClient);
      // Project caches read the DB directly (no search-index lag), so unlike
      // ["conversations"] they can be refreshed on every settle without
      // racing the reindex and resurrecting an archived row.
      void queryClient.invalidateQueries({ queryKey: ["projects"] });
      void queryClient.invalidateQueries({ queryKey: ["project-sessions"] });
      void queryClient.invalidateQueries({ queryKey: ARCHIVED_PROJECT_NAMES_KEY });
    },
  });
}

/**
 * Unarchive a batch of sessions imperatively — the "Undo" behind the
 * post-archive toast. Runs the same optimistic overlay + reconcile as
 * `useBulkArchiveConversations({ archived: false })`, but as a plain async
 * function rather than a hook: the toast is rendered by the app-level Toaster,
 * outside the row/header/selection component that did the archiving. That
 * component unmounts the moment its row leaves the sidebar (the optimistic
 * overlay), so a mutation observer created there is already gone by the time
 * Undo is clicked and its callbacks would never fire.
 *
 * Takes the full `Conversation` rows, not just ids, because the flag-flip
 * overlay can only un-hide a row that's still in the list cache — and by the
 * time Undo is clicked, a `["conversations"]` refetch (which excludes archived
 * rows) may already have evicted them. So we ALSO arm the recently-created
 * keep-alive with each row (archived cleared), which re-injects it into page 0
 * and holds it there until the lagging search index reflects the unarchive —
 * the additive mirror of the archive tombstone. Archiving bumped `updated_at`,
 * so page 0 is the row's correct home and the injection doesn't duplicate it.
 *
 * Any id whose PATCH fails is dropped from the keep-alive and re-hidden, and a
 * failure toast is shown. Mirrors the bulk hook's partial-failure path.
 */
export async function undoArchiveConversations(
  queryClient: QueryClient,
  conversations: readonly Conversation[],
): Promise<void> {
  if (conversations.length === 0) return;
  const ids = conversations.map((c) => c.id);
  // Un-hide any rows still in the list cache (flag flip). Rows a refetch already
  // evicted aren't here to flip — the keep-alive below covers those.
  await paintConversationsArchived(queryClient, ids, false);
  const restored = conversations.map((conv) => ({ ...conv, archived: false }));
  for (const conv of restored) markRecentlyCreated(conv);
  // Optimistically write the evicted rows straight back into the cached lists
  // so Undo's result is visible on the next frame — the flag flip above only
  // covers rows a refetch hasn't evicted yet, and waiting on the refetch below
  // leaves a visible gap where the user wonders whether Undo worked. Same
  // filter-aware insertion the WS `session_added` path uses, so search lists
  // and non-member variants are untouched.
  const candidates = new Map(restored.map((conv) => [conv.id, conv]));
  for (const [key, data] of queryClient.getQueriesData<ConversationsInfiniteData>({
    queryKey: ["conversations"],
  })) {
    if (!data) continue;
    const { data: next } = insertNewRowsIntoPages(
      data,
      candidates,
      filtersFromConversationQueryKey(key),
      undefined,
      getCurrentUserId(),
    );
    if (next !== data) queryClient.setQueryData(key, next);
  }
  // Refetch the sidebar list to reconcile with the server. The keep-alive
  // armed above holds the rows in page 0 until the search index reflects the
  // unarchive, so a lagging refetch can't drop them.
  void queryClient.invalidateQueries({ queryKey: ["conversations"] });
  try {
    const results = await Promise.allSettled(ids.map((id) => archiveConversation(id, false)));
    const failed: string[] = [];
    for (let i = 0; i < results.length; i++) {
      const result = results[i];
      if (result.status === "fulfilled") markConversationSeen(ids[i], result.value.updated_at);
      // A newer archive replaced this Undo while it waited out a 429; that archive owns the row.
      else if (!isSupersededWrite(result.reason)) failed.push(ids[i]);
    }
    if (failed.length > 0) {
      // The ids that stayed archived: drop them from the keep-alive so they stop
      // being re-injected, and overlay archived=true so they leave the list
      // again. The ids that DID unarchive stay visible.
      for (const id of failed) {
        unmarkRecentlyCreated(id);
        overlayArchivedIntoCaches(queryClient, id, true);
      }
      reapplyLiveSessionTombstones(queryClient);
      showToast(
        failed.length === ids.length
          ? failed.length === 1
            ? "Couldn't restore the session."
            : "Couldn't restore the sessions."
          : "Couldn't restore some sessions.",
      );
    }
  } finally {
    if (conversations.some((row) => row.family)) invalidateFamilyLists(queryClient);
    void queryClient.invalidateQueries({ queryKey: ["projects"] });
    void queryClient.invalidateQueries({ queryKey: ["project-sessions"] });
    void queryClient.invalidateQueries({ queryKey: ARCHIVED_PROJECT_NAMES_KEY });
  }
}

/**
 * Delete multiple conversations in parallel (stop + delete each).
 *
 * Each session is stopped (best-effort) then deleted independently.
 * Optimistic like the single-session delete: every selected row leaves
 * the cached lists in `onMutate` so the sidebar repaints immediately,
 * and only the ones whose delete failed are restored. Returns the
 * succeeded / failed session IDs.
 *
 * `deleteBranchIds` opts individual worktree sessions into git cleanup:
 * a session whose id is in the set is deleted with `?delete_branch=true`
 * (the server removes its worktree and branch). Ids absent from the set
 * — or all ids when it's omitted — delete without touching any branch.
 */
export function useBulkDeleteConversations() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({
      ids,
      deleteBranchIds,
    }: {
      ids: string[];
      deleteBranchIds?: ReadonlySet<string>;
    }) => {
      const results = await Promise.allSettled(
        ids.map(async (id) => {
          try {
            await stopSession(id);
          } catch {
            // Best-effort stop
          }
          await deleteConversation(id, deleteBranchIds?.has(id) ?? false);
        }),
      );
      const succeeded: string[] = [];
      const failed: string[] = [];
      for (let i = 0; i < results.length; i++) {
        if (results[i].status === "fulfilled") succeeded.push(ids[i]);
        else failed.push(ids[i]);
      }
      if (failed.length > 0) {
        throw new BulkConversationMutationError("delete", {
          failed,
          succeeded,
          total: ids.length,
        });
      }
      return { succeeded, failed };
    },
    onMutate: ({ ids }) => paintConversationsDeleted(queryClient, ids),
    onSuccess: (_data, { ids }, context) => {
      finalizeDeletedConversations(queryClient, ids, context);
    },
    onError: (error, { ids }, snapshot) => {
      // Partial failure: the sessions that did delete stay gone; the rest
      // come back. A non-bulk error (nothing reported) restores everything.
      const bulk = error instanceof BulkConversationMutationError ? error : null;
      const failed = bulk ? bulk.failed : [...ids];
      const succeeded = bulk ? bulk.succeeded : [];
      restoreDeletedConversations(queryClient, snapshot, failed, succeeded);
      if (succeeded.length > 0) finalizeDeletedConversations(queryClient, succeeded, snapshot);
      showToast(
        failed.length === 1
          ? "Couldn't delete 1 session — it's back in the sidebar."
          : `Couldn't delete ${failed.length} sessions — they're back in the sidebar.`,
      );
    },
  });
}

/**
 * Stop multiple live sessions in parallel.
 *
 * Each session is stopped independently — individual failures don't
 * block the rest. Returns arrays of succeeded/failed IDs.
 */
export function useBulkStopSessions() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (ids: string[]) => {
      const results = await Promise.allSettled(ids.map((id) => stopSession(id)));
      const succeeded: string[] = [];
      const failed: string[] = [];
      for (let i = 0; i < results.length; i++) {
        if (results[i].status === "fulfilled") succeeded.push(ids[i]);
        else failed.push(ids[i]);
      }
      if (failed.length > 0) {
        throw new BulkConversationMutationError("stop", {
          failed,
          succeeded,
          total: ids.length,
        });
      }
      return { succeeded, failed };
    },
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: ["conversations"] });
    },
  });
}

/**
 * Move multiple sessions to a project (or remove from all projects when
 * `project=""`). Each session is moved independently; partial failures don't
 * block the rest.
 */
export function useBulkMoveToProject() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ ids, project }: { ids: string[]; project: string }) => {
      const results = await Promise.allSettled(
        ids.map((id) => moveConversationToProject(id, project)),
      );
      const failed: string[] = [];
      for (let i = 0; i < results.length; i++) {
        const result = results[i];
        // A row a newer move superseded didn't fail: the newer write owns it.
        if (result.status === "rejected" && !isSupersededWrite(result.reason)) failed.push(ids[i]);
      }
      if (failed.length > 0) {
        throw new BulkConversationMutationError("move", { failed, total: ids.length });
      }
      return results
        .filter((r): r is PromiseFulfilledResult<Conversation> => r.status === "fulfilled")
        .map((r) => r.value);
    },
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: ["conversations"] });
      void queryClient.invalidateQueries({ queryKey: ["projects"] });
      void queryClient.invalidateQueries({ queryKey: ["project-sessions"] });
      void queryClient.invalidateQueries({ queryKey: ARCHIVED_PROJECT_NAMES_KEY });
    },
  });
}

// ── Pinned hooks ──────────────────────────────────────────────────────────────

// The reserved `conversation_labels` pinned key lives in the leaf cache module
// (see sessionListCache) so membership checks can read it without a value
// import cycle; re-exported here for the existing consumers.
export { PINNED_LABEL_KEY };

// TanStack Query key for the server-authoritative pinned-session list.
// Deliberately NOT under the ["conversations"] prefix: the list mutations do
// prefix-matched `getQueriesData(["conversations"])` sweeps (and
// `filtersFromConversationQueryKey`, which throws on a non-list key) plus
// `invalidateQueries(["conversations"])`. A pinned key nested under that prefix
// would be swept into those loops — the throw aborted the toggle's cache patch,
// so a pinned row didn't move until a refetch. A sibling key keeps it isolated.
export const PINNED_CONVERSATIONS_KEY = ["pinned-conversations"] as const;

/**
 * Result of the pinned-session query. `conversations` includes authorized
 * family context; `filterHonored` says whether the server actually applied the
 * `?pinned=true` filter (see {@link fetchPinnedConversations}).
 */
export interface PinnedConversationsResult {
  conversations: Conversation[];
  /**
   * False when the server ignored the `pinned` query param — i.e. a
   * pre-upgrade server that predates server-side pins. Such a server returns
   * an ordinary (unfiltered) session page whose rows carry no `omnigent.pinned`
   * label. The sidebar reads this to keep the one-time localStorage→server pin
   * migration inert until the server can actually store pins, so a
   * UI-before-server upgrade can't wipe local pins.
   */
  filterHonored: boolean;
  filterHonoredByScope?: { mine: boolean; shared?: boolean };
  /**
   * True when at least one requested scope failed (its fetch errored or blew
   * its deadline). The rows from the scope that succeeded are still returned —
   * a failed scope is never reported as an empty pin list. Consumers that
   * act on the whole set destructively (the one-time localStorage pin
   * migration, pin reorder) must stay inert while this is set, and the query
   * keeps refetching until a complete result lands. Absent on a fully
   * successful result; when every requested scope fails, the promise rejects
   * instead so the query's retry policy and error UI apply.
   */
  partial?: boolean;
}

/**
 * Fetch every pinned session (the `omnigent.pinned` label) via
 * `GET /v1/sessions?pinned=true`, independent of the sidebar's paginated
 * window. Pins now live on the server (a session label) so they follow the
 * user across devices; this query is the source of truth for which sessions
 * are pinned and supplies the rows for any pin that sits outside the loaded
 * list. Family members can fill a page, so each scope follows all pinned pages.
 *
 * A pre-upgrade server doesn't know the `pinned` param and silently ignores
 * it (FastAPI drops unknown query params), returning an ordinary session page.
 * We defend against that by keeping only rows that actually carry the
 * `omnigent.pinned` label and reporting `filterHonored: false` whenever the
 * server handed back rows that aren't pinned — the signal the sidebar uses to
 * skip the destructive localStorage migration against an old server.
 */
async function fetchPinnedScope(
  visibility: "mine" | "shared",
  limit: number,
): Promise<PinnedConversationsResult> {
  const params = new URLSearchParams({
    order: "desc",
    sort_by: "updated_at",
    limit: String(limit),
    visibility,
    pinned: "true",
    expand_families: "true",
  });
  const byId = new Map<string, Conversation>();
  let after: string | undefined;
  for (;;) {
    if (after) params.set("after", after);
    // Each page advances the raw session cursor, including members of large
    // families. Bounded by the list deadline like the sidebar's pages (see
    // LIST_FETCH_TIMEOUT_MS) — an unbounded pin page would stall the whole
    // pinned query.
    const readMarker = muteReadMarker();
    let wirePage: ConversationsPage;
    try {
      // eslint-disable-next-line no-await-in-loop
      const res = await authenticatedFetch(`/v1/sessions?${params.toString()}`, {
        signal: listDeadlineSignal(),
      });
      // eslint-disable-next-line no-await-in-loop
      if (!res.ok) throw await apiErrorFromResponse(res);
      // eslint-disable-next-line no-await-in-loop
      wirePage = (await res.json()) as ConversationsPage;
    } catch (error) {
      rethrowListTimeout(error, true);
      throw error;
    }
    const page = applySessionTombstones(wirePage, readMarker, true);
    for (const row of page.data) byId.set(row.id, row);
    if (
      !page.has_more ||
      !page.last_id ||
      page.last_id === after ||
      page.data.some((row) => row.labels?.[PINNED_LABEL_KEY] == null && !row.family)
    )
      break;
    after = page.last_id;
  }
  const rows = [...byId.values()];
  const conversations = rows.filter(
    (c) => c.labels?.[PINNED_LABEL_KEY] != null || c.family?.pinned,
  );
  // Honored iff the server returned nothing, or everything it returned is
  // actually pinned. An old server returns unfiltered rows (none pinned), so a
  // non-empty raw page with fewer pinned rows means the filter was ignored.
  //
  // Ambiguity: an EMPTY page is treated as honored, but "new server, no pins"
  // and "old server, zero sessions" are indistinguishable here — we infer
  // honored-ness from row contents rather than an explicit capability marker.
  // This is safe in practice: an old server returns an empty page only when the
  // account has no sessions at all, so any leftover localStorage pin ids point
  // at sessions that no longer exist. The migration's PATCH to those ids 404s,
  // the write is recorded as failed, and the id is RETAINED in localStorage
  // (not cleared) — so no pin is lost even in this corner. Closing the window
  // fully would need a server capability flag; deferred since pins haven't
  // shipped yet.
  const filterHonored =
    rows.length === 0 ||
    rows.every((row) => row.labels?.[PINNED_LABEL_KEY] != null || !!row.family);
  // Keep ownership-dependent filtering in the reactive query selector.
  return { conversations, filterHonored };
}

export async function fetchPinnedConversations(
  sharedEnabled = true,
  limit = sidebarConfig.pinCap,
): Promise<PinnedConversationsResult> {
  // The scopes settle independently: one slow or failed scope must not hide or
  // delay the other scope's pins. A rejected scope's rows are unknown — never
  // an empty pin list — so the surviving scope's rows are returned with
  // `partial: true`. Only when every requested scope fails does this reject,
  // leaving the query's retry policy and error state in charge.
  const [mineSettled, sharedSettled] = await Promise.allSettled([
    fetchPinnedScope("mine", limit),
    sharedEnabled ? fetchPinnedScope("shared", limit) : Promise.resolve(undefined),
  ]);
  // Nothing succeeded — reject with the mine scope's failure (the shared scope's,
  // if any, is equally terminal).
  if (
    mineSettled.status === "rejected" &&
    (sharedSettled.status === "rejected" || !sharedEnabled)
  ) {
    throw mineSettled.reason;
  }
  const mine = mineSettled.status === "fulfilled" ? mineSettled.value : undefined;
  const shared = sharedSettled.status === "fulfilled" ? sharedSettled.value : undefined;
  const partial = mine === undefined || (sharedEnabled && shared === undefined);
  const byId = new Map(
    [...(mine?.conversations ?? []), ...(shared?.conversations ?? [])].map((row) => [row.id, row]),
  );
  return {
    conversations: [...byId.values()].sort(
      (a, b) =>
        Number(b.family?.pinned_at ?? b.labels[PINNED_LABEL_KEY] ?? 0) -
          Number(a.family?.pinned_at ?? a.labels[PINNED_LABEL_KEY] ?? 0) ||
        b.id.localeCompare(a.id),
    ),
    // `filterHonored` means "the server applies the pinned filter" — a
    // capability question, not a completeness one — so it is computed from the
    // scopes that answered and assumed for a scope that failed (the caller
    // gates the destructive localStorage migration and pin reorder on
    // `partial` instead; a genuinely old server shows up in the scopes that
    // DID answer).
    filterHonored:
      (mine?.filterHonored ?? true) && (sharedEnabled ? (shared?.filterHonored ?? true) : true),
    filterHonoredByScope: {
      mine: mine?.filterHonored ?? true,
      ...(sharedEnabled ? { shared: shared?.filterHonored ?? true } : {}),
    },
    ...(partial ? { partial: true } : {}),
  };
}

/** Server-authoritative list of the viewer's pinned sessions. */
export function usePinnedConversations(sharedEnabled = true, limit = sidebarConfig.pinCap) {
  const viewerId = useViewerId();
  const query = useQuery<PinnedConversationsResult>({
    queryKey: PINNED_CONVERSATIONS_KEY,
    retry: retryListFetch,
    queryFn: () => fetchPinnedConversations(sharedEnabled, limit),
    select: (data) =>
      sharedEnabled
        ? data
        : {
            ...data,
            conversations: filterSessionScope(data.conversations, "mine", viewerId),
          },
    staleTime: 30_000,
    // A partial result is a success with a scope missing, so the retry policy
    // never ran for the failed scope — keep refetching (briefly paused) until
    // the full set lands, instead of silently hiding that scope's pins.
    refetchInterval: (q) => (q.state.data?.partial ? 5_000 : false),
  });
  const { refetch } = query;
  const previousSharedEnabled = useRef(sharedEnabled);
  useEffect(() => {
    if (sharedEnabled !== previousSharedEnabled.current) void refetch();
    previousSharedEnabled.current = sharedEnabled;
  }, [sharedEnabled, refetch]);
  return query;
}

/**
 * PATCH the pinned label on a session. The value is the Pinned section's sort
 * key: the epoch-ms pin time, or a drag-to-reorder position; an empty string
 * signals unpin — the server deletes the label row rather than persisting an
 * empty value (labels are upsert-only). An optional `pinnedAt` lets the
 * localStorage migration preserve each legacy pin's relative order.
 */
export async function setConversationPinned(
  id: string,
  pinned: boolean,
  pinnedAt: number = Date.now(),
): Promise<Conversation> {
  const res = await authenticatedFetch(`/v1/sessions/${encodeURIComponent(id)}`, {
    method: "PATCH",
    retryRateLimited: true,
    replaces: `session:${id}:label:${PINNED_LABEL_KEY}`,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      labels: { [PINNED_LABEL_KEY]: pinned ? String(pinnedAt) : "" },
    }),
  });
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
  return (await res.json()) as Conversation;
}

/**
 * Locate the fullest cached copy of a session row across the sidebar's list
 * caches: the pinned section, every `["conversations", ...]` variant, and the
 * `["project-sessions", name]` folder lists (a filed session outside the main
 * window lives only in its folder's cache). Used by the pin and move overlays
 * to read the row's current fields before patching them optimistically.
 */
function findCachedConversationRow(queryClient: QueryClient, id: string): Conversation | undefined {
  return (
    queryClient
      .getQueryData<PinnedConversationsResult>(PINNED_CONVERSATIONS_KEY)
      ?.conversations.find((c) => c.id === id) ??
    findCachedListRow(queryClient, id) ??
    queryClient.getQueryData<Conversation | null>(["conversation-backfill", id]) ??
    cachedSessionRow(queryClient, id)
  );
}

function cachedSessionRow(queryClient: QueryClient, id: string): Conversation | undefined {
  const session = queryClient.getQueryData<Session>(["session", id]);
  return session ? conversationRowFromSession(session) : undefined;
}

function invalidateFamilyLists(queryClient: QueryClient) {
  for (const queryKey of [["conversations"], ["project-sessions"], PINNED_CONVERSATIONS_KEY]) {
    void queryClient.invalidateQueries({ queryKey });
  }
}

// Pin, unpin, and reorder writes share a mutation key, and a new one is refused
// while another is in flight, so each write's rollback and reconcile see only
// their own changes. The check runs in `onMutate`, where the starting mutation
// already counts as pending.
function refuseOverlappingPinWrite(queryClient: QueryClient) {
  if (queryClient.isMutating({ mutationKey: PIN_WRITE_MUTATION_KEY }) > 1) {
    const message = "Still saving your pins. Try again in a moment.";
    showToast(message);
    throw new Error(message);
  }
}

// Restore only the pin label across rendered caches (each row's own copy).
function restorePinLabelInCaches(queryClient: QueryClient, id: string, pin: string | undefined) {
  overlayLabelIntoCaches(queryClient, id, PINNED_LABEL_KEY, pin);
}

// Apply a pin/unpin to every cache that renders the row. `labels` is the
// authoritative label map to write; membership in the Pinned section is
// driven by the PINNED_CONVERSATIONS_KEY cache, so that patch is what makes
// the row visibly move.
function patchPinnedCaches(
  queryClient: QueryClient,
  id: string,
  labels: Record<string, string>,
  pinned: boolean,
  includeShared: boolean,
  viewerId: string | null,
) {
  const existing = findCachedConversationRow(queryClient, id);
  // The pin toggle only changes `labels`; overlay just that so it can't
  // clobber other fields (e.g. blank `updated_at`) on the list rows.
  const itemsById = new Map([[id, { id, labels } satisfies SessionListWireItem]]);
  for (const [key, data] of queryClient.getQueriesData<ConversationsInfiniteData>({
    queryKey: ["conversations"],
  })) {
    const { data: next } = mergeItemsIntoPages(
      data,
      itemsById,
      filtersFromConversationQueryKey(key),
    );
    if (next !== data) queryClient.setQueryData(key, next);
  }
  queryClient.setQueryData<Conversation | null>(["conversation-backfill", id], (old) =>
    old ? { ...old, labels } : old,
  );
  queryClient.setQueryData<Session>(["session", id], (old) => (old ? { ...old, labels } : old));
  // Add the row on pin (its label carries the pin timestamp the sidebar sorts
  // by) built from the existing row + labels; drop it on unpin.
  queryClient.setQueryData<PinnedConversationsResult>(PINNED_CONVERSATIONS_KEY, (old) => {
    // Preserve the query's `filterHonored` flag; the toggle only mutates the
    // list. If the query hasn't loaded yet, an optimistic patch implies the
    // server can store pins, so treat it as honored.
    const prev = old ?? { conversations: [], filterHonored: true };
    const rest = prev.conversations.filter(
      (c) => c.id !== id && (includeShared || sessionVisibility(c, viewerId) === "mine"),
    );
    if (!pinned) return { ...prev, conversations: rest };
    // Prefer the full cached row (keeps title/updated_at); fall back to a
    // minimal row when the session isn't in any loaded cache (rare — the pin
    // affordance lives on a visible row). The pinned query refetch fills the
    // rest in later.
    const row: Conversation = existing
      ? { ...existing, labels }
      : ({ id, object: "conversation", labels } as Conversation);
    if (!includeShared && (!existing || sessionVisibility(row, viewerId) !== "mine")) {
      return { ...prev, conversations: rest };
    }
    return { ...prev, conversations: [...rest, row] };
  });
}

/**
 * Pin / unpin a session via `PATCH /v1/sessions/{id}` (the `omnigent.pinned`
 * label). Overlays only the `labels` field onto cached rows and patches the
 * pinned-list query directly (adding the row on pin, removing it on unpin)
 * rather than invalidating it. `GET /v1/sessions?pinned=true` is served from a
 * label index that catches up to the write asynchronously (same reindex lag the
 * rename / delete hooks document), so an immediate refetch races it and would
 * return the pre-toggle set — the Pinned section would flip back until a manual
 * refresh. The query's `staleTime` converges it later.
 *
 * The PATCH returns a `SessionResponse` snapshot, which carries `labels` but
 * NOT `updated_at` (only the list endpoint's `SessionListItem` has it). So the
 * row inserted into the pinned cache is built from the existing cached row (for
 * its `updated_at`, `title`, etc.) with the server-confirmed `labels` overlaid
 * — never from the raw PATCH response, which would leave the row without a
 * timestamp until the pinned query refetched (a blank time field on the new
 * row). For the same reason the list overlay carries only `labels`, so pinning
 * can't blank an existing row's timestamp.
 *
 * Old-server fallback: when the server can't store pins (`filterHonored` is
 * false — a pre-upgrade server that ignores `?pinned=true`), a PATCH would
 * persist a bare `omnigent.pinned` key that the upgraded server discards on
 * read (it only surfaces the caller's per-user `omnigent.pinned.<user>` key),
 * so the pin would silently vanish on the server upgrade. Instead we write the
 * pin to localStorage — the same store the pre-upgrade UI used — so it survives
 * and later migrates through `useMigrateLocalPinsToServer` like any other
 * pre-upgrade pin. The optimistic cache patch still runs, and the sidebar
 * unions localStorage pins into the Pinned section, so it shows immediately.
 */
export function useTogglePinnedConversation() {
  const { pinCap, pinsIncludeShared, sharedAvailable } = useContext(SidebarConfigContext);
  const includeShared = pinsIncludeShared && sharedAvailable;
  const viewerId = getCurrentUserId();
  const queryClient = useQueryClient();

  // Whether the server can store pins. Sourced from the pinned query's
  // `filterHonored`; defaults to true when the query hasn't loaded (a manual
  // toggle implies a reachable, working server — the same assumption the cache
  // patch below makes).
  const serverCanStorePins = (): boolean =>
    queryClient.getQueryData<PinnedConversationsResult>(PINNED_CONVERSATIONS_KEY)?.filterHonored ??
    true;

  // Locate the fullest cached row for an id, so the pinned insert keeps a real
  // `updated_at` (the PATCH snapshot lacks it).
  const findRow = (id: string): Conversation | undefined =>
    findCachedConversationRow(queryClient, id);

  const patch = (id: string, labels: Record<string, string>, pinned: boolean) =>
    patchPinnedCaches(queryClient, id, labels, pinned, includeShared, viewerId);

  return useMutation({
    mutationKey: PIN_WRITE_MUTATION_KEY,
    // `pinnedAt` overrides the pin's sort value; the Pinned section's drag-to-reorder sets it.
    mutationFn: ({ id, pinned, pinnedAt }: { id: string; pinned: boolean; pinnedAt?: number }) => {
      // Against an old server, persist the pin locally instead of PATCHing a
      // bare key it would store but the upgraded server would drop on read.
      if (!serverCanStorePins()) {
        // Throws if the local write fails (e.g. storage full) — a sync throw
        // here rejects the mutation, so `onError` rolls back the optimistic
        // patch rather than reporting a success that won't survive a reload.
        setLegacyPinnedConversationId(id, pinned);
        // Resolve with a minimal snapshot; the optimistic patch already moved
        // the row and there's no server row to reconcile.
        const labels = pinned ? { [PINNED_LABEL_KEY]: String(Date.now()) } : {};
        return Promise.resolve({ id, object: "conversation", labels } as Conversation);
      }
      return setConversationPinned(id, pinned, pinnedAt);
    },
    // Move the row immediately — don't wait for the PATCH round-trip. Without
    // this the row lingers in its project folder (or the flat list) until the
    // network resolves, which reads as lag. Snapshot the pinned cache so a
    // failed PATCH rolls back.
    onMutate: ({ id, pinned, pinnedAt }) => {
      refuseOverlappingPinWrite(queryClient);
      const existing = findRow(id);
      if (
        pinned &&
        !includeShared &&
        (!existing || sessionVisibility(existing, viewerId) !== "mine")
      ) {
        const message = "Only your sessions can be pinned.";
        showToast(message);
        throw new Error(message);
      }
      const cachedPins =
        queryClient.getQueryData<PinnedConversationsResult>(PINNED_CONVERSATIONS_KEY);
      const pinIds = new Set([
        ...(cachedPins?.conversations
          .filter(isPinOrderUnit)
          .filter((row) => includeShared || sessionVisibility(row, viewerId) === "mine")
          .map((row) => row.id) ?? []),
        ...readPinnedConversationIds().filter((pinId) => {
          const row = findRow(pinId);
          return includeShared || (row && sessionVisibility(row, viewerId) === "mine");
        }),
      ]);
      if (pinned && !pinIds.has(id) && pinIds.size >= pinCap) {
        const message = `You can pin up to ${pinCap} sessions. Unpin a session first.`;
        showToast(message);
        throw new Error(message);
      }
      const prevPinned =
        queryClient.getQueryData<PinnedConversationsResult>(PINNED_CONVERSATIONS_KEY);
      const base = findRow(id)?.labels ?? {};
      const labels: Record<string, string> = pinned
        ? { ...base, [PINNED_LABEL_KEY]: String(pinnedAt ?? Date.now()) }
        : Object.fromEntries(Object.entries(base).filter(([k]) => k !== PINNED_LABEL_KEY));
      if (!existing?.family) patch(id, labels, pinned);
      return { prevPinned, prevPin: base[PINNED_LABEL_KEY] };
    },
    onError: (_err, { id, pinned }, ctx) => {
      // No context: `onMutate` refused the write and already said why.
      if (!ctx) return;
      // Restore this row's pin and membership without reverting other preferences.
      restorePinLabelInCaches(queryClient, id, ctx.prevPin);
      if (ctx.prevPinned !== undefined) {
        const previousPinned = ctx.prevPinned;
        const previousIndex = previousPinned.conversations.findIndex((row) => row.id === id);
        const previousRow = previousPinned.conversations[previousIndex];
        const restoredRow = findRow(id) ?? previousRow;
        queryClient.setQueryData<PinnedConversationsResult>(PINNED_CONVERSATIONS_KEY, (current) => {
          const conversations = (current?.conversations ?? []).filter((row) => row.id !== id);
          if (previousRow && restoredRow) {
            conversations.splice(Math.min(previousIndex, conversations.length), 0, restoredRow);
          }
          return {
            filterHonored: current?.filterHonored ?? previousPinned.filterHonored,
            conversations,
          };
        });
      }
      // The row snaps back, so say why (e.g. an Undo re-pin that didn't save).
      showToast(pinned ? "Couldn't pin the session." : "Couldn't unpin the session.");
    },
    onSuccess: (updated, { pinned }) => {
      if (updated.family || findRow(updated.id)?.family) {
        invalidateFamilyLists(queryClient);
        return;
      }

      // No `markConversationSeen` here: a pin PATCH writes only the label row,
      // never conversations.updated_at (unlike rename/archive/move, which bump
      // it and need the anchor to suppress that self-bump). Anchoring here would
      // instead mark a session with genuine unread activity as read on pin.
      //
      // Reconcile only the pin label (authoritative timestamp) onto the
      // currently cached labels. Don't invalidate the pinned query — the
      // `?pinned=true` label index lags the write, so a refetch would
      // momentarily revert the toggle; the query's `staleTime` converges it
      // later. And don't write this PATCH snapshot's labels wholesale: a
      // drag-drop files the row and unpins it in one gesture, and the unpin
      // usually resolves first — its snapshot predates the move's optimistic
      // project label, so wholesale it would erase that label and bounce the
      // row into the flat list until the move landed.
      const base = findRow(updated.id)?.labels ?? updated.labels;
      const pinValue = updated.labels[PINNED_LABEL_KEY] ?? base[PINNED_LABEL_KEY];
      const labels = pinned
        ? { ...base, ...(pinValue !== undefined ? { [PINNED_LABEL_KEY]: pinValue } : {}) }
        : Object.fromEntries(Object.entries(base).filter(([k]) => k !== PINNED_LABEL_KEY));
      patch(updated.id, labels, pinned);
    },
  });
}

/**
 * Rewrite the pin sort value of already-pinned sessions (drag-to-reorder in the
 * Pinned section). Every write is applied optimistically to all caches; once
 * the PATCHes settle, each row is reconciled to what the server stored — the
 * new value if its write landed, its previous value if not — so a failed or
 * partly failed batch leaves the caches matching the persisted order.
 */
export function useReorderPinnedConversations() {
  const { pinsIncludeShared, sharedAvailable } = useContext(SidebarConfigContext);
  const includeShared = pinsIncludeShared && sharedAvailable;
  const viewerId = getCurrentUserId();
  const queryClient = useQueryClient();
  const apply = (id: string, pinnedAt: string) => {
    const base = findCachedConversationRow(queryClient, id)?.labels ?? {};
    patchPinnedCaches(
      queryClient,
      id,
      { ...base, [PINNED_LABEL_KEY]: pinnedAt },
      true,
      includeShared,
      viewerId,
    );
  };
  return useMutation({
    mutationKey: PIN_WRITE_MUTATION_KEY,
    mutationFn: (writes: { id: string; pinnedAt: number }[]) =>
      Promise.allSettled(writes.map((w) => setConversationPinned(w.id, true, w.pinnedAt))),
    onMutate: (writes) => {
      refuseOverlappingPinWrite(queryClient);
      const previous = writes.map(
        (w) => findCachedConversationRow(queryClient, w.id)?.labels?.[PINNED_LABEL_KEY],
      );
      for (const w of writes) apply(w.id, String(w.pinnedAt));
      return { previous };
    },
    onSuccess: (results, writes, ctx) => {
      results.forEach((result, index) => {
        const { id } = writes[index];
        if (result.status === "fulfilled") {
          const value = result.value.labels[PINNED_LABEL_KEY];
          if (value !== undefined) apply(id, value);
          return;
        }
        const previous = ctx?.previous[index];
        if (previous !== undefined) {
          apply(id, previous);
          return;
        }
        // No server-side pin label before (e.g. a legacy local pin still
        // migrating): drop the optimistic one rather than keep the unsaved slot.
        const base = findCachedConversationRow(queryClient, id)?.labels ?? {};
        const labels = Object.fromEntries(
          Object.entries(base).filter(([k]) => k !== PINNED_LABEL_KEY),
        );
        patchPinnedCaches(queryClient, id, labels, false, includeShared, viewerId);
      });
      if (results.some((r) => r.status === "rejected")) {
        showToast("Couldn't save the pinned order.");
      }
      if (writes.some(({ id }) => findCachedConversationRow(queryClient, id)?.family)) {
        invalidateFamilyLists(queryClient);
      }
    },
  });
}

// ── Mute hooks ────────────────────────────────────────────────────────────────

/**
 * Set or clear one label on every cached copy of a session row, leaving its
 * other labels as each cache has them.
 */
function overlayLabelIntoCaches(
  queryClient: QueryClient,
  id: string,
  key: string,
  value: string | undefined,
) {
  const withLabel = (labels: Record<string, string> | undefined) => {
    const rest = Object.fromEntries(Object.entries(labels ?? {}).filter(([k]) => k !== key));
    return value === undefined ? rest : { ...rest, [key]: value };
  };
  for (const [listKey, filtersOf] of [
    [["conversations"], filtersFromConversationQueryKey],
    [["project-sessions"], filtersFromProjectQueryKey],
  ] as const) {
    for (const [cacheKey, data] of queryClient.getQueriesData<ConversationsInfiniteData>({
      queryKey: listKey,
    })) {
      const row = data?.pages.flatMap((page) => page.data).find((c) => c.id === id);
      if (!row) continue;
      const { data: next } = mergeItemsIntoPages(
        data,
        new Map([[id, { id, labels: withLabel(row.labels) } satisfies SessionListWireItem]]),
        filtersOf(cacheKey),
      );
      if (next !== data) queryClient.setQueryData(cacheKey, next);
    }
  }
  queryClient.setQueryData<PinnedConversationsResult>(PINNED_CONVERSATIONS_KEY, (old) =>
    old
      ? {
          ...old,
          conversations: old.conversations.map((c) =>
            c.id === id ? { ...c, labels: withLabel(c.labels) } : c,
          ),
        }
      : old,
  );
  queryClient.setQueryData<Conversation | null>(["conversation-backfill", id], (old) =>
    old ? { ...old, labels: withLabel(old.labels) } : old,
  );
  queryClient.setQueryData<Session>(["session", id], (old) =>
    old ? { ...old, labels: withLabel(old.labels) } : old,
  );
}

/**
 * Mute / unmute a session for the viewer via `PATCH /v1/sessions/{id}` (the
 * `omnigent.muted` label; an empty value deletes it). The preference is
 * recorded in the mute store (see `@/lib/sessionMute`) and painted into the
 * cached rows; a failed save restores the previous preference. Like a pin, the
 * write leaves `updated_at` alone, so it never changes the row's read state.
 */
export function useSetConversationMuted() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ id, muted }: { id: string; muted: boolean }) => {
      const res = await authenticatedFetch(`/v1/sessions/${encodeURIComponent(id)}`, {
        method: "PATCH",
        retryRateLimited: true,
        replaces: `session:${id}:label:${MUTED_LABEL_KEY}`,
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ labels: { [MUTED_LABEL_KEY]: muted ? "1" : "" } }),
      });
      if (!res.ok) throw await apiErrorFromResponse(res);
      return (await res.json()) as { labels?: Record<string, string> };
    },
    onMutate: ({ id, muted }) => {
      const previous = isSessionMuted({
        id,
        labels: findCachedConversationRow(queryClient, id)?.labels,
      });
      // Serialize each session's writes so a rollback restores a saved value.
      if (!beginMuteSave(id, muted)) {
        const message = "Still saving. Try again in a moment.";
        showToast(message);
        throw new Error(message);
      }
      overlayLabelIntoCaches(queryClient, id, MUTED_LABEL_KEY, muted ? "1" : undefined);
      return { previous };
    },
    onError: (_err, { muted }, ctx) => {
      // No context: `onMutate` refused the write and already said why.
      if (!ctx) return;
      showToast(muted ? "Couldn't mute the session." : "Couldn't unmute the session.");
    },
    onSettled: (saved, error, { id, muted }, ctx) => {
      if (!ctx) return;
      // A failure restores the previous value; otherwise the server's echo wins.
      let value = muted;
      if (error) value = ctx.previous;
      else if (saved?.labels) value = !!saved.labels[MUTED_LABEL_KEY];
      settleMuteSave(id, value);
      overlayLabelIntoCaches(queryClient, id, MUTED_LABEL_KEY, value ? "1" : undefined);
    },
  });
}

// ── Project hooks ─────────────────────────────────────────────────────────────

// The reserved `conversation_labels` project key lives in the leaf cache
// module (see sessionListCache) so the cache membership checks can read it
// without a value import cycle; re-exported here for the existing consumers.
export { PROJECT_LABEL_KEY };

/** Whether automations are enabled for the caller; false while server info loads. */
export function useAutomationsEnabled(): boolean {
  const serverInfo = useServerInfo();
  return serverInfo !== "loading" && serverInfo.automations_enabled !== false;
}

/**
 * A sidebar project folder. During the label→first-class transition a folder
 * is keyed by `name` (the union key that merges a first-class project and a
 * legacy label-project of the same name into one folder). `id` is the
 * first-class project id when one exists, or `null` for a label-only project
 * (which has no `projects` row yet). Operations that need an id
 * (rename/delete/file) use it, promoting label-only projects on demand.
 */
export interface ProjectSummary {
  id: string | null;
  name: string;
  /** Chosen emoji icon (a unicode grapheme), or null/absent for the default
      folder glyph. Sourced from the project's `config.icon`. */
  icon?: string | null;
  /** Whether the viewer muted every session in the project (`config.muted`). */
  muted?: boolean;
}

async function fetchProjects(signal?: AbortSignal): Promise<ProjectSummary[]> {
  const res = await authenticatedFetch("/v1/sessions/projects", { signal });
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
  return (await res.json()) as ProjectSummary[];
}

/**
 * Fetch the caller's projects from `GET /v1/sessions/projects`, which
 * dual-reads first-class projects (with id, incl. empty ones) and legacy
 * label-projects (id=null), unioned by name and sorted.
 */
export function useProjects({
  enabled = true,
  subscribed = true,
}: { enabled?: boolean; subscribed?: boolean } = {}) {
  return useQuery<ProjectSummary[]>({
    queryKey: ["projects"],
    queryFn: ({ signal }) => fetchProjects(signal),
    staleTime: 30_000,
    // A `projects_changed` push reaches only the updates streams on the replica
    // that handled the write, so this poll picks up projects made elsewhere.
    refetchInterval: PROJECTS_REFETCH_INTERVAL_MS,
    enabled,
    subscribed,
  });
}

/** Feed the viewer's muted projects to the mute store every mute check reads. */
export function useSyncMutedProjects(): void {
  const { data } = useProjects();
  const viewerId = useViewerId();
  useEffect(() => {
    // Mounted at the app root, so an unexpected reply must not throw.
    if (Array.isArray(data)) setMutedProjects(data, viewerId);
  }, [data, viewerId]);
}

/**
 * Fetch the names of every project that has at least one ARCHIVED session,
 * paging through all archived sessions server-side.
 *
 * The Archived settings picker can't source options from `useProjects()`:
 * `list_projects` (GET /v1/sessions/projects) omits projects whose every
 * session is archived — exactly the population this page filters. And deriving
 * options from only the archived list's loaded first page would miss
 * archived-only projects whose sessions sit on later pages. So page through the
 * whole archived set (a larger page size keeps the request count low) and
 * collect the distinct `omni_project` labels present on archived rows.
 *
 * Exported for direct unit testing.
 *
 * @param signal - Aborts the walk, e.g. when a newer reconcile supersedes it.
 */
export async function fetchAllArchivedProjectNames(signal?: AbortSignal): Promise<string[]> {
  const names = new Set<string>();
  // First-class memberships to resolve to names once the scan is done.
  const memberProjectIds = new Set<string>();
  let after: string | undefined;
  for (;;) {
    const params = new URLSearchParams({
      order: "desc",
      sort_by: "updated_at",
      limit: "100",
      visibility: "archived",
      // Preserve archive inclusion on older servers that ignore visibility.
      include_archived: "true",
    });
    if (after) params.set("after", after);
    // Sequential by necessity: each page's request needs the previous page's
    // cursor (`after`), so these awaits can't be parallelized.
    // eslint-disable-next-line no-await-in-loop
    const res = await authenticatedFetch(`/v1/sessions?${params.toString()}`, { signal });
    if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
    // eslint-disable-next-line no-await-in-loop
    const page = (await res.json()) as ConversationsPage;
    for (const conv of page.data) {
      // Keep active rows out even if a server ignores the visibility filter.
      if (conv.archived !== true) continue;
      const name = conv.labels?.[PROJECT_LABEL_KEY];
      if (name) names.add(name);
      // Dual-read, like the sidebar's grouping: a session born filed (or
      // moved) carries first-class `project_id` and no legacy label.
      if (conv.project_id) memberProjectIds.add(conv.project_id);
    }
    if (!page.has_more || !page.last_id) break;
    after = page.last_id;
  }
  if (memberProjectIds.size > 0) {
    // One list call resolves every collected id; an id with no surviving
    // project row (deleted project) is silently dropped.
    const projects = await apiListProjects();
    for (const project of projects) {
      if (memberProjectIds.has(project.id)) names.add(project.name);
    }
  }
  return [...names].sort((a, b) => a.localeCompare(b));
}

/**
 * Project names that have archived sessions — the option set for the Archived
 * view's project filter.
 *
 * Deliberately a standalone key (`ARCHIVED_PROJECT_NAMES_KEY`), NOT under the
 * `["projects"]` prefix, so the expensive full-list scan isn't dragged along
 * by unrelated `invalidateQueries(["projects"])` calls. The mutations that actually change
 * archived membership or a project label invalidate this key explicitly to keep
 * the picker in sync. Only fetched while the Archived settings view is mounted
 * (its sole caller), so the scan never runs for users who don't open it.
 */
export function useArchivedProjectNames() {
  return useQuery<string[]>({
    queryKey: ARCHIVED_PROJECT_NAMES_KEY,
    queryFn: ({ signal }) => fetchAllArchivedProjectNames(signal),
    staleTime: 60_000,
  });
}

/**
 * Resolve a project NAME to its first-class id, creating the `projects` row on
 * demand when only a legacy label-project of that name exists (or nothing does).
 * This is how filing/renaming a label-only folder promotes it to first-class.
 *
 * Create-on-demand races: two concurrent moves to the same new name can both
 * see no existing project and both POST; the second gets a 409. Treat that as
 * benign — re-list and return the id the winner created.
 */
export async function resolveOrCreateProjectId(name: string): Promise<string> {
  const projects = await apiListProjects();
  const existing = projects.find((p) => p.name === name);
  if (existing) return existing.id;
  try {
    return (await apiCreateProject(name)).id;
  } catch (err) {
    // The create may have lost a race (a concurrent move created the same
    // name → 409) or genuinely failed (500 / network). Distinguish the two by
    // re-listing: if the row now exists, a racer won — use it. Otherwise the
    // create really failed, so rethrow the ORIGINAL error rather than a generic
    // message, so the true cause (status, network) isn't masked.
    const after = await apiListProjects();
    const created = after.find((p) => p.name === name);
    if (created) return created.id;
    throw err;
  }
}

/**
 * {@link resolveOrCreateProjectId}, then refresh the cached project list so
 * pickers and the sidebar show a project it just created.
 */
export function useResolveOrCreateProjectId(): (name: string) => Promise<string> {
  const queryClient = useQueryClient();
  return useCallback(
    async (name: string) => {
      const id = await resolveOrCreateProjectId(name);
      void queryClient.invalidateQueries({ queryKey: ["projects"] });
      return id;
    },
    [queryClient],
  );
}

/**
 * File a session into a project (by name) or unfile it (`project === ""`), via
 * the first-class `project_id` membership on `PATCH /v1/sessions/{id}`. A
 * non-empty name is resolved to its project id (creating the row on demand for
 * a label-only folder); `""` clears membership. Exported for the new-session
 * flow, which files a freshly created session under the picked project name.
 *
 * The legacy `omni_project` label is cleared in the same PATCH: during the
 * dual-read transition the sidebar groups a folder by `project_id` OR that
 * label, so leaving a stale label would keep the session in its old
 * label-folder (and make it match two folders at once). First-class
 * `project_id` is the single source of truth after a move.
 */
export async function moveConversationToProject(
  id: string,
  project: string,
): Promise<Conversation> {
  const projectId = project === "" ? "" : await resolveOrCreateProjectId(project);
  const res = await authenticatedFetch(`/v1/sessions/${encodeURIComponent(id)}`, {
    method: "PATCH",
    // A newer move supersedes this one's rate-limited retry, which would undo it.
    retryRateLimited: true,
    replaces: `session:${id}:project`,
    headers: { "Content-Type": "application/json" },
    // "" clears membership (unfile); a non-empty id files into that project.
    // Clear the legacy label either way so the two representations don't diverge.
    body: JSON.stringify({ project_id: projectId, labels: { [PROJECT_LABEL_KEY]: "" } }),
  });
  // Typed, so a failure message can tell a rate limit from other refusals.
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as Conversation;
}

/** Move one session while shielding its optimistic membership from stale frames. */
export function useMoveToNest() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ id, destination }: { id: string; destination: Conversation | null }) => {
      const response = await authenticatedFetch(`/v1/sessions/${encodeURIComponent(id)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ nest_source_id: destination?.id ?? null }),
      });
      if (!response.ok) throw await apiErrorFromResponse(response);
      return (await response.json()) as Conversation;
    },
    onMutate: async ({ id, destination }) => {
      await Promise.all(
        ["conversations", "project-sessions"].map((key) =>
          queryClient.cancelQueries({ queryKey: [key] }),
        ),
      );
      const row = findCachedConversationRow(queryClient, id);
      if (!row) return;
      const projectId = destination ? (destination.project_id ?? null) : (row.project_id ?? null);
      const projectLabel = (destination ?? row).labels[PROJECT_LABEL_KEY];
      const project =
        queryClient.getQueryData<ProjectSummary[]>(["projects"])?.find((p) => p.id === projectId)
          ?.name ??
        projectLabel ??
        null;
      const move: MoveTombstone = {
        project,
        projectId,
        projectLabel,
        family: destination?.family ?? null,
      };
      markSessionMoving(id, move);
      const moved = withMoveTombstone(row);
      const queries = ["conversations", "project-sessions"].flatMap((key) =>
        queryClient.getQueriesData<ConversationsInfiniteData>({ queryKey: [key] }),
      );
      const backfill = queryClient.getQueryData<Conversation | null>(["conversation-backfill", id]);
      const pins = queryClient.getQueryData<PinnedConversationsResult>(PINNED_CONVERSATIONS_KEY);
      for (const [key, data] of queries) {
        const inProject = key[0] === "project-sessions";
        const scope = inProject ? parseProjectSessionsQueryKey(key) : null;
        const globallyVisible = queries.some(
          ([windowKey, window]) =>
            windowKey[0] === "conversations" &&
            (windowKey[5] ?? "updated_at") === scope?.sortBy &&
            scope?.archived === (row.archived === true) &&
            window?.pages.some((page) => page.data.some((item) => item.id === id)),
        );
        const targetLoaded = queries.some(
          ([targetKey, target]) =>
            targetKey[0] === "project-sessions" &&
            targetKey[1] === project &&
            target &&
            parseProjectSessionsQueryKey(targetKey).sortBy === scope?.sortBy &&
            parseProjectSessionsQueryKey(targetKey).archived === scope?.archived,
        );
        if (inProject && key[1] !== project && !globallyVisible && !targetLoaded) continue;
        const filters = inProject
          ? filtersFromProjectQueryKey(key)
          : filtersFromConversationQueryKey(key);
        const items = new Map([[id, moved]]);
        let next = mergeItemsIntoPages(data, items, filters).data;
        if (inProject && key[1] === project && !globallyVisible)
          next = insertNewRowsIntoPages(next, items, filters).data;
        if (next !== data) queryClient.setQueryData(key, next);
      }
      queryClient.setQueryData(["conversation-backfill", id], backfill ? moved : backfill);
      if (pins)
        queryClient.setQueryData(PINNED_CONVERSATIONS_KEY, {
          ...pins,
          conversations: pins.conversations.map((c) => (c.id === id ? moved : c)),
        });
      return { queries, backfill, pins, move };
    },
    onError: (error, { id }, previous) => {
      showToast(error.message);
      if (!previous) return;
      unmarkSessionMoving(id, previous.move);
      for (const [key, data] of previous.queries) if (data) queryClient.setQueryData(key, data);
      restoreOpenSessionRow(queryClient, id, previous.backfill);
      queryClient.setQueryData(PINNED_CONVERSATIONS_KEY, previous.pins);
    },
    onSuccess: (updated, _variables, previous) => {
      if (!previous) return;
      previous.move.family = updated.family ?? null;
      previous.move.projectId = updated.project_id ?? null;
      previous.move.projectLabel = updated.labels?.[PROJECT_LABEL_KEY] || undefined;
      previous.move.project =
        queryClient
          .getQueryData<ProjectSummary[]>(["projects"])
          ?.find((project) => project.id === updated.project_id)?.name ??
        previous.move.projectLabel ??
        null;
    },
    onSettled: async (_data, _error, { id }, previous) => {
      await Promise.all(
        [
          ["conversations"],
          ["project-sessions"],
          ["projects"],
          ["session", id],
          PINNED_CONVERSATIONS_KEY,
        ].map((queryKey) => queryClient.invalidateQueries({ queryKey })),
      );
      if (previous) unmarkSessionMoving(id, previous.move);
    },
  });
}

/**
 * Move a session to a project (or remove it from all projects when `project=""`).
 *
 * Optimistic: the sidebar derives folder grouping from each row's `project_id`
 * (or legacy `omni_project` label), so `onMutate` overlays the new membership
 * onto every cached copy of the row and it regroups on the next frame — rather
 * than after the PATCH + list refetches round-trip, which parked the row in
 * its old section for the whole request (multi-second against a slow server).
 * The target is read from the cached `["projects"]` list, the same data the
 * move UI rendered its targets from: a first-class target overlays its id, and
 * a label-only folder (cached with a null id — its first-class row is created
 * over the network inside the mutation) overlays the legacy label instead,
 * which the sidebar dual-reads into the same folder. Only a name absent from
 * the cache (a brand-new project) skips the overlay and regroups on the
 * reconcile below — there is no folder to regroup into yet.
 *
 * `onSuccess` still invalidates: membership pagination, project counts, and
 * ordering are server-owned, and those refetches start after the PATCH commits
 * so they confirm (not clobber) the overlay. `onError` restores the snapshot.
 */
export function useMoveToProject() {
  const queryClient = useQueryClient();

  // Write a membership (project_id + labels) onto the row in every list cache
  // that may hold it, plus the pinned-row backfill cache. Fields are overlaid
  // in place. Folder-page membership is a move: the target folder's cache
  // gains the row when nothing else could render it there (a row outside the
  // flat window has no other source — the sidebar unions folder pages with
  // the window's members), and folders the row just left drop it, but only
  // while it stays visible somewhere else — a briefly-stale old folder beats
  // the row vanishing from the sidebar until the reconcile refetches land.
  const overlayMembership = (
    row: Conversation,
    projectId: string | null | undefined,
    labels: Record<string, string>,
    targetProjectName: string | null,
  ) => {
    const id = row.id;
    const itemsById = new Map<string, SessionListWireItem>([
      [id, { id, project_id: projectId, labels }],
    ]);
    // Sort and archive slices have independent loaded windows.
    const windowScopes = new Set<string>();
    for (const [key, data] of queryClient.getQueriesData<ConversationsInfiniteData>({
      queryKey: ["conversations"],
    })) {
      const { data: next, found } = mergeItemsIntoPages(
        data,
        itemsById,
        filtersFromConversationQueryKey(key),
      );
      if (found.has(id) && next?.pages.some((page) => page.data.some((c) => c.id === id))) {
        windowScopes.add(
          `${key[5] === "created_at" ? "created_at" : "updated_at"}:${row.archived === true}`,
        );
      }
      if (next !== data) queryClient.setQueryData(key, next);
    }
    // Target folder cache: overlay the row's fields if already present, and
    // insert a deep row (outside the flat window) into the first page.
    const visibleScopes = new Set(windowScopes);
    if (targetProjectName !== null) {
      for (const [targetKey, targetData] of queryClient.getQueriesData<ConversationsInfiniteData>({
        queryKey: ["project-sessions", targetProjectName],
      })) {
        if (!targetData) continue;
        const { sortBy, archived } = parseProjectSessionsQueryKey(targetKey);
        const filters = filtersFromProjectQueryKey(targetKey);
        const scope = `${sortBy}:${archived}`;
        const { data: merged, found } = mergeItemsIntoPages(targetData, itemsById, filters);
        if (filters.includeArchived !== (row.archived === true)) {
          if (merged !== targetData) queryClient.setQueryData(targetKey, merged);
          continue;
        }
        let next = merged ?? targetData;
        const [first, ...rest] = next.pages;
        if (!found.has(id) && !windowScopes.has(scope) && first) {
          next = {
            ...next,
            pages: [
              { ...first, data: [{ ...row, project_id: projectId, labels }, ...first.data] },
              ...rest,
            ],
          };
        }
        if (next !== targetData) queryClient.setQueryData(targetKey, next);
        if (found.has(id) || first !== undefined) visibleScopes.add(scope);
      }
    }
    for (const [key, data] of queryClient.getQueriesData<ConversationsInfiniteData>({
      queryKey: ["project-sessions"],
    })) {
      const { project, sortBy, archived } = parseProjectSessionsQueryKey(key);
      const scope = `${sortBy}:${archived}`;
      if (project === targetProjectName || !visibleScopes.has(scope)) continue;
      const { data: next, removed } = removeIdsFromPages(data, new Set([id]));
      if (removed) queryClient.setQueryData(key, next);
    }
    queryClient.setQueryData<Conversation | null>(["conversation-backfill", id], (old) =>
      old ? { ...old, project_id: projectId, labels } : old,
    );
  };

  return useMutation({
    mutationFn: ({ id, project }: { id: string; project: string }) =>
      moveConversationToProject(id, project),
    onMutate: async ({ id, project }) => {
      // `""` unfiles (no id needed); a file target must exist in the cached
      // projects list for the overlay to be truthful about the outcome — an
      // uncached name (brand-new project) has no folder to regroup into.
      const target =
        project === ""
          ? null
          : (queryClient
              .getQueryData<ProjectSummary[]>(["projects"])
              ?.find((p) => p.name === project) ?? undefined);
      if (target === undefined) return undefined;
      // Cancel in-flight list refetches so a response that started before the
      // overlay can't resolve after it and snap the row back to its old spot.
      await Promise.all([
        queryClient.cancelQueries({ queryKey: ["conversations"] }),
        queryClient.cancelQueries({ queryKey: ["project-sessions"] }),
      ]);
      const row = findCachedConversationRow(queryClient, id);
      if (!row || row.family) return undefined;
      // Wholesale snapshots for rollback: the overlay also drops the row from
      // other folders' pages, which a field-level revert couldn't restore.
      const previous = {
        conversations: queryClient.getQueriesData<ConversationsInfiniteData>({
          queryKey: ["conversations"],
        }),
        projectSessions: queryClient.getQueriesData<ConversationsInfiniteData>({
          queryKey: ["project-sessions"],
        }),
        backfill: queryClient.getQueryData<Conversation | null>(["conversation-backfill", id]),
      };
      const baseLabels = Object.fromEntries(
        Object.entries(row.labels).filter(([labelKey]) => labelKey !== PROJECT_LABEL_KEY),
      );
      // A label-only folder has no first-class id to overlay yet, so its
      // membership is written through the legacy label — the sidebar
      // dual-reads it into the same folder the eventual PATCH files into.
      const labels =
        target !== null && target.id === null
          ? { ...baseLabels, [PROJECT_LABEL_KEY]: project }
          : baseLabels;
      overlayMembership(row, target?.id ?? null, labels, project === "" ? null : project);
      const move: MoveTombstone = {
        project: project === "" ? null : project,
        projectId: target?.id ?? null,
        projectLabel: labels[PROJECT_LABEL_KEY],
      };
      markSessionMoving(id, move);
      return { ...previous, move };
    },
    onError: (err, { id, project }, previous) => {
      // Superseded by a newer move, which has painted its own placement.
      if (isSupersededWrite(err)) {
        if (previous !== undefined) unmarkSessionMoving(id, previous.move);
        return;
      }
      // No caller shows its own failure, and the session snaps back to where it was.
      showActionFailed(
        project === "" ? "remove the session from its project" : `move the session to ${project}`,
        err,
      );
      if (previous === undefined) return;
      unmarkSessionMoving(id, previous.move);
      for (const [key, data] of [...previous.conversations, ...previous.projectSessions]) {
        if (data !== undefined) queryClient.setQueryData(key, data);
      }
      restoreOpenSessionRow(queryClient, id, previous.backfill);
    },
    onSuccess: (updated, { id, project }, previous) => {
      markConversationSeen(updated.id, updated.updated_at);
      // Filing can promote a label-only folder to first-class inside the
      // mutation. Seed the confirmed id into the cached projects list before
      // the refetches race: a conversations refetch can land first with the
      // row's legacy label already cleared, and an id-less cached folder
      // couldn't claim that row by `project_id` — it would flash into the
      // flat list until the projects refetch landed.
      const confirmedId = updated.project_id;
      if (project !== "" && confirmedId != null) {
        queryClient.setQueryData<ProjectSummary[]>(["projects"], (old) =>
          old?.map((p) => (p.name === project && p.id === null ? { ...p, id: confirmedId } : p)),
        );
      }
      // Reads issued from here on postdate the commit, so the guard holds the
      // confirmed membership only until the lists below have refetched.
      if (previous !== undefined) {
        previous.move.projectId = confirmedId ?? null;
        previous.move.projectLabel = undefined;
      }
      void Promise.all([
        queryClient.invalidateQueries({ queryKey: ["conversations"] }),
        // Moving into/out of a project changes both folders' paginated lists.
        queryClient.invalidateQueries({ queryKey: ["project-sessions"] }),
      ]).finally(() => {
        if (previous !== undefined) unmarkSessionMoving(id, previous.move);
      });
      void queryClient.invalidateQueries({ queryKey: ["projects"] });
      // Moving an archived session relabels which project owns it, shifting the
      // archived-view picker's option set.
      void queryClient.invalidateQueries({ queryKey: ARCHIVED_PROJECT_NAMES_KEY });
    },
  });
}

/**
 * Collect every session id filed under a project, paging through the
 * server-side `?project=` filter (archived included). Used by "Delete project"
 * so it removes ALL members, not just those in the loaded sidebar window.
 */
async function fetchAllProjectSessions(project: string): Promise<Conversation[]> {
  const members = new Map<string, Conversation>();
  let after: string | undefined;
  for (;;) {
    const params = new URLSearchParams({
      order: "desc",
      sort_by: "updated_at",
      limit: "100",
      visibility: "all",
      include_archived: "true",
      project,
    });
    if (after) params.set("after", after);
    // Sequential by necessity: each page's request needs the previous page's
    // cursor (`after`), so these awaits can't be parallelized.
    // eslint-disable-next-line no-await-in-loop
    const res = await authenticatedFetch(`/v1/sessions?${params.toString()}`);
    if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
    // eslint-disable-next-line no-await-in-loop
    const page = (await res.json()) as ConversationsPage;
    for (const conv of page.data) members.set(conv.id, conv);
    if (!page.has_more || !page.last_id) break;
    after = page.last_id;
  }
  return [...members.values()];
}

// Long enough for the network to return after a wake and a quick create to commit.
export const DROPPED_CREATE_LOOKUP_WINDOW_MS = 30_000;
const DROPPED_CREATE_LOOKUP_INTERVAL_MS = 2_000;

function pauseUnlessAborted(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    if (signal.aborted) {
      resolve();
      return;
    }
    const done = () => {
      clearTimeout(timer);
      signal.removeEventListener("abort", done);
      resolve();
    };
    const timer = setTimeout(done, ms);
    signal.addEventListener("abort", done, { once: true });
  });
}

/**
 * Find the caller's newest session matching `match` after its create request
 * failed in transport; the server still finishes it, possibly later. Asks until
 * a match, a non-retryable answer, the lookup window ends, or `signal` aborts.
 */
export async function findDroppedCreateSession(
  match: (row: Conversation) => boolean,
  signal: AbortSignal,
): Promise<Conversation | null> {
  const params = new URLSearchParams({
    order: "desc",
    sort_by: "created_at",
    limit: "20",
    visibility: "mine",
  });
  const lookup = new AbortController();
  const endLookup = () => lookup.abort();
  const windowTimer = setTimeout(endLookup, DROPPED_CREATE_LOOKUP_WINDOW_MS);
  if (signal.aborted) endLookup();
  else signal.addEventListener("abort", endLookup, { once: true });
  try {
    while (!lookup.signal.aborted) {
      try {
        // eslint-disable-next-line no-await-in-loop
        const res = await authenticatedFetch(`/v1/sessions?${params.toString()}`, {
          signal: listDeadlineSignal(lookup.signal),
        });
        if (res.ok) {
          // eslint-disable-next-line no-await-in-loop
          const page = (await res.json()) as ConversationsPage;
          const found = page.data.find(match);
          if (found !== undefined) return found;
        } else {
          // eslint-disable-next-line no-await-in-loop
          const failure = await apiErrorFromResponse(res);
          if (!isRetryableRequestError(failure)) return null;
        }
      } catch (error) {
        // A body that isn't JSON won't become JSON on a retry; a dropped,
        // timed-out or ended request may recover, and the loop condition decides.
        if (error instanceof SyntaxError) return null;
      }
      // eslint-disable-next-line no-await-in-loop
      await pauseUnlessAborted(DROPPED_CREATE_LOOKUP_INTERVAL_MS, lookup.signal);
    }
    return null;
  } finally {
    clearTimeout(windowTimer);
    signal.removeEventListener("abort", endLookup);
  }
}

/**
 * Fetch up to `limit` session ids filed under a project (archived included),
 * server-side via the `?project=` filter. A single page — enough to answer
 * "is this session the project's last member?" reliably (unaffected by the
 * sidebar's loaded window or pin-precedence placement). Default `limit=2` is
 * the minimum that distinguishes "only this one" from "more than one".
 */
export async function fetchProjectSessionIds(project: string, limit = 2): Promise<string[]> {
  const params = new URLSearchParams({
    order: "desc",
    sort_by: "updated_at",
    limit: String(limit),
    include_archived: "true",
    visibility: "all",
    project,
  });
  const res = await authenticatedFetch(`/v1/sessions?${params.toString()}`);
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
  const page = (await res.json()) as ConversationsPage;
  return page.data.map((conv) => conv.id);
}

/** One page of the viewer's sessions in a project, newest-first. */
async function fetchProjectSessionsPage(
  project: string,
  after?: string,
  limit = 20,
  sortBy: SessionSortBy = "updated_at",
  archived = false,
  signal?: AbortSignal,
): Promise<ConversationsPage> {
  const params = new URLSearchParams({
    order: "desc",
    sort_by: sortBy,
    limit: String(limit),
    visibility: archived ? "all" : "mine",
    project,
    expand_families: "true",
  });
  // The all+project path resolves owned first-class projects on older servers too.
  if (archived) params.set("include_archived", "true");
  if (after) params.set("after", after);
  // Requests are sequential because each page supplies the next cursor.
  for (;;) {
    const readMarker = muteReadMarker();
    // eslint-disable-next-line no-await-in-loop
    const res = await authenticatedFetch(`/v1/sessions?${params.toString()}`, { signal });
    // Carries the server's code, so a dead cursor stays recognizable.
    // eslint-disable-next-line no-await-in-loop
    if (!res.ok) throw await apiErrorFromResponse(res);
    // eslint-disable-next-line no-await-in-loop
    const fetched = (await res.json()) as ConversationsPage;
    const page = applySessionTombstones(fetched, readMarker, !archived, fetched, project);
    if (!archived) return page;
    const data = page.data.filter((row) => row.archived === true);
    if (data.length || !page.has_more || !page.last_id) return { ...page, data };
    // Skip live-only pages so an empty folder can still reach later archives.
    params.set("after", page.last_id);
  }
}

/**
 * Cursor-paginated list of the sessions filed under one project, fetched
 * server-side via `?project=` so a folder shows ALL its members regardless of
 * how far the global sidebar list has been scrolled. `archived` selects the
 * archived slice in its own cache. `enabled` gates the fetch so a
 * collapsed folder costs nothing — pass the folder's expanded state.
 *
 * Archived pages filter a compatible mixed slice, advancing past live-only pages.
 * Folders keep their own 20-row pages and infinite-scroll sentinel,
 * independently of the global list's configured page size.
 */
export function useProjectSessions(
  project: string,
  enabled: boolean,
  sortBy: SessionSortBy = "updated_at",
  archived = false,
) {
  const queryKey = ["project-sessions", project, sortBy, archived];
  const query = useInfiniteQuery({
    queryKey,
    // `signal` aborts a superseded refetch and its remaining page walk.
    queryFn: ({ pageParam, signal }) =>
      fetchProjectSessionsPage(
        project,
        pageParam as string | undefined,
        20,
        sortBy,
        archived,
        signal,
      ),
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (lastPage) =>
      lastPage.has_more ? (lastPage.last_id ?? undefined) : undefined,
    retry: retryListFetch,
    enabled,
  });
  // A session deleted mid-scroll kills the folder's cursor; reload the folder
  // from page 1 rather than collapsing it into an error.
  useRestartOnStaleCursor(queryKey);
  return query;
}

/** Archive a session AND detach it from its project (clear project_id + the
 * legacy omni_project label) in a single PATCH — used by "Delete project". */
async function archiveAndUnfileConversation(id: string): Promise<Conversation> {
  const res = await authenticatedFetch(`/v1/sessions/${encodeURIComponent(id)}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    // project_id="" clears first-class membership; the empty omni_project label
    // value removes the legacy label row, so the session is fully detached.
    body: JSON.stringify({ archived: true, project_id: "", labels: { [PROJECT_LABEL_KEY]: "" } }),
  });
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
  return (await res.json()) as Conversation;
}

export type DeleteProjectResult =
  | { status: "deleted"; succeeded: string[]; failed: string[] }
  | { status: "needs_running_confirmation"; runningCount: number }
  | { status: "needs_ticket_confirmation"; ticketCount: number | "unknown" };

/**
 * Delete a project: archive AND unfile every member session, then delete the
 * first-class `projects` row (when the folder has one). Sessions are never
 * deleted — they are detached (project_id + omni_project label cleared) and
 * archived, so they leave the sidebar but keep their history. Accepts the
 * folder's `{ id, name }`: `name` drives the member sweep (dual-read
 * `?project=`), `id` deletes the container (skipped for a label-only folder,
 * which has none). Throws a `BulkConversationMutationError` if any member
 * failed (e.g. a shared session the user can't modify), leaving those in place.
 *
 * Archiving a working member stops its agent, so unless `stopRunning` is set
 * a project with working members is left untouched and the result reports how
 * many are working, for the caller to confirm (as every other archive path
 * does through `useArchivePrompt`).
 */
export function useDeleteProject() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({
      id,
      name,
      stopRunning = false,
      deleteTickets = false,
      onTicketProgress,
    }: Pick<ProjectSummary, "id" | "name"> & {
      stopRunning?: boolean;
      deleteTickets?: boolean;
      onTicketProgress?: (remaining: number) => void;
    }): Promise<DeleteProjectResult> => {
      const members = await fetchAllProjectSessions(name);
      if (!stopRunning) {
        const runningCount = members.filter(isSessionWorking).length;
        if (runningCount > 0) return { status: "needs_running_confirmation", runningCount };
      }
      const preview = id !== null ? await deleteProjectTickets(id, true) : null;
      if (!deleteTickets && preview && (preview.remaining === "unknown" || preview.remaining > 0)) {
        return { status: "needs_ticket_confirmation", ticketCount: preview.remaining };
      }
      const ids = members.map((member) => member.id);
      const representatives = new Map(
        members
          .filter(
            (member) =>
              !member.family?.representative_id || member.family.representative_id === member.id,
          )
          .map((member) => [member.id, archiveAndUnfileConversation(member.id)]),
      );
      const results = await Promise.allSettled(
        members.map(async (member) => {
          const representativeId = member.family?.representative_id ?? member.id;
          const unfile = representatives.get(representativeId);
          if (!unfile) throw new Error("Family representative is unavailable");
          const representative = await unfile;
          return member.id === representativeId
            ? representative
            : archiveConversation(member.id, true);
        }),
      );
      const succeeded: string[] = [];
      const failed: string[] = [];
      for (let i = 0; i < results.length; i++) {
        if (results[i].status === "fulfilled") {
          succeeded.push(ids[i]);
          markConversationSeen(
            ids[i],
            (results[i] as PromiseFulfilledResult<Conversation>).value.updated_at,
          );
        } else {
          failed.push(ids[i]);
        }
      }
      if (failed.length > 0) {
        throw new BulkConversationMutationError("archive and unfile", {
          failed,
          succeeded,
          total: ids.length,
        });
      }
      // All members detached — remove the first-class container if present.
      // (A label-only folder has no row; clearing the labels above already
      // makes it vanish from the project list.)
      if (id !== null) {
        if (deleteTickets && preview?.remaining !== "unknown") {
          await clearProjectTickets(id, onTicketProgress);
        }
        await apiDeleteProject(id);
      }
      return { status: "deleted", succeeded, failed };
    },
    onSettled: (result, _error, variables) => {
      // Nothing was written while the caller is still confirming.
      if (
        result?.status === "needs_running_confirmation" ||
        result?.status === "needs_ticket_confirmation"
      )
        return;
      if (variables.deleteTickets && variables.id !== null) {
        void queryClient.invalidateQueries({ queryKey: ["factory", variables.id] });
      }
      // Refresh regardless of partial failure so the sidebar reflects whatever
      // was actually archived.
      void queryClient.invalidateQueries({ queryKey: ["conversations"] });
      void queryClient.invalidateQueries({ queryKey: ["projects"] });
      void queryClient.invalidateQueries({ queryKey: ["project-sessions"] });
      // Deleting a project archives its members, growing the archived set.
      void queryClient.invalidateQueries({ queryKey: ARCHIVED_PROJECT_NAMES_KEY });
    },
  });
}

/**
 * Create an empty first-class project (`POST /v1/projects`). This is the
 * capability the label model can't express — a project with no members. The
 * server rejects a duplicate name (409); the error message is surfaced to the
 * caller for inline display.
 */
export function useCreateProject() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({
      name,
      config,
      factoryEnabled = false,
    }: {
      name: string;
      config?: ProjectConfig;
      factoryEnabled?: boolean;
    }) => apiCreateProject(name, config, factoryEnabled, { retryRateLimited: true }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["projects"] });
    },
  });
}

export const PROJECT_HEADER_RENAME_KEY = ["project-rename", "header"] as const;

// Consumed navigation stays consumed across title remounts and expires with the mutation.
const handledProjectRenameNavigation = new WeakMap<object, { current: boolean }>();

// Attempts keep invocation order; only successful saves can own cache updates.
let projectRenameAttempt = 0;
const successfulProjectRenameVersions = new Map<string, number>();

interface ProjectRenameVariables {
  id: string | null;
  oldName: string;
  newName: string;
}

/** Header rename outcomes stay with the query client when its title unmounts. */
export function useProjectRenames() {
  return useMutationState({
    filters: { mutationKey: PROJECT_HEADER_RENAME_KEY, exact: true },
    select: (mutation) => {
      const { state } = mutation;
      let navigationHandled = handledProjectRenameNavigation.get(mutation);
      if (!navigationHandled) {
        navigationHandled = { current: false };
        handledProjectRenameNavigation.set(mutation, navigationHandled);
      }
      const target = state.variables as ProjectRenameVariables | undefined;
      return {
        target,
        status: state.status,
        projectId: (state.data as string | undefined) ?? target?.id ?? null,
        error: state.error,
        navigationHandled,
      };
    },
  });
}

/** Resolve this tab's unfinished header rename by id while its old route is still open. */
export function useProjectNameResolution(
  projectName: string,
  projects: ProjectSummary[] | undefined,
): ProjectSummary | undefined {
  const renames = useProjectRenames();
  const namedProject = projects?.find((project) => project.name === projectName);
  if (namedProject) return namedProject;
  const rename = renames
    .filter(
      (operation) =>
        !operation.navigationHandled.current &&
        operation.target?.oldName === projectName &&
        operation.projectId !== null &&
        (operation.status === "pending" ||
          operation.status === "success" ||
          operation.error instanceof ProjectMembersNotMovedError),
    )
    .at(-1);
  if (!rename) return namedProject;
  return projects?.find((project) => project.id === rename.projectId) ?? namedProject;
}

/**
 * Rename a project. A first-class project renames its row via
 * `PATCH /v1/projects/{id}`; a label-only folder (`id === null`) is promoted on
 * demand — a row created under the new name.
 *
 * Either way, the folder's members are swept via the dual-read
 * `?project=<oldName>` and re-filed onto the target `project_id` with their
 * legacy `omni_project` label cleared. That keeps the rename coherent across
 * both membership representations during the transition: a first-class row's
 * members that were still matched by the legacy label don't get stranded in an
 * `oldName` folder, and nothing ends up matching two folders at once.
 */
export function useRenameProject({ mutationKey }: { mutationKey?: MutationKey } = {}) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey,
    mutationFn: async ({ id, oldName, newName }: ProjectRenameVariables) => {
      projectRenameAttempt += 1;
      const version = projectRenameAttempt;
      // The target project id: rename the existing row (first-class), or
      // create one on demand (label-only folder being promoted).
      let projectId = id;
      if (projectId !== null) {
        await apiRenameProject(projectId, newName);
      } else {
        projectId = (await apiCreateProject(newName)).id;
      }
      const savedProjectId = projectId;
      successfulProjectRenameVersions.set(
        savedProjectId,
        Math.max(successfulProjectRenameVersions.get(savedProjectId) ?? 0, version),
      );
      const cacheSavedName = () => {
        if (successfulProjectRenameVersions.get(savedProjectId) !== version) return;
        queryClient.setQueryData<ProjectSummary[]>(["projects"], (projects) =>
          projects?.map((project) =>
            project.id === projectId ? { ...project, name: newName } : project,
          ),
        );
      };
      // Reconcile the folder's members either way. During the dual-read
      // transition a member can still sit in the oldName folder via the legacy
      // omni_project label; re-file each onto project_id and clear that label so
      // the rename is coherent for both membership representations and nothing
      // is left behind in an oldName folder.
      // The name is saved by now, so callers can tell this failure from a refused rename.
      const membersNotMoved = (error: unknown): never => {
        cacheSavedName();
        throw new ProjectMembersNotMovedError(
          error instanceof Error ? error.message : String(error),
        );
      };
      const members = await fetchAllProjectSessions(oldName).catch(membersNotMoved);
      const moves = await Promise.allSettled(
        members
          .filter(
            (member) =>
              !member.family?.representative_id || member.family.representative_id === member.id,
          )
          .map(async ({ id: sid }) => {
            const res = await authenticatedFetch(`/v1/sessions/${encodeURIComponent(sid)}`, {
              method: "PATCH",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({
                project_id: projectId,
                labels: { [PROJECT_LABEL_KEY]: "" },
              }),
            });
            // Surface a failed re-file: a resolved-but-4xx/5xx response would
            // otherwise report success while leaving members behind.
            if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
          }),
      );
      const failedMove = moves.find((move) => move.status === "rejected");
      if (failedMove?.status === "rejected") membersNotMoved(failedMove.reason);
      cacheSavedName();
      // Return the resolved id so a caller promoting a label-only folder can
      // target the just-created row for a follow-up write instead of passing
      // the stale `null` and re-creating it (which 409s on the duplicate name).
      return projectId;
    },
    // A failed re-file can follow a successful rename, so refetch either way.
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: ["conversations"] });
      void queryClient.invalidateQueries({ queryKey: ["projects"] });
      void queryClient.invalidateQueries({ queryKey: ["project-sessions"] });
      void queryClient.invalidateQueries({ queryKey: ARCHIVED_PROJECT_NAMES_KEY });
    },
  });
}

/**
 * Fetch one project's full record (including its `config`) from
 * `GET /v1/projects/{id}`. Used by the settings editor to seed its fields, and
 * by the composer to read a project's stored session defaults. Disabled when
 * `id` is `null` (a label-only folder has no first-class row to read).
 */
export function useProjectConfig(id: string | null) {
  return useQuery<ProjectConfig>({
    queryKey: ["project-config", id],
    queryFn: async () => (await apiGetProject(id as string)).config ?? {},
    enabled: id !== null,
    staleTime: 30_000,
  });
}

/**
 * Replace a project's stored `config` defaults (`PATCH /v1/projects/{id}`).
 * A label-only folder (`id === null`) is promoted on demand — a row created
 * under its name — so its defaults can be stored, mirroring `useRenameProject`.
 * Passing `config: {}` clears the stored defaults.
 */
export function useUpdateProjectConfig() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({
      id,
      name,
      config,
    }: {
      id: string | null;
      name: string;
      config: ProjectConfig;
    }) => {
      const projectId = id ?? (await apiCreateProject(name)).id;
      return apiUpdateProjectConfig(projectId, config);
    },
    onSuccess: (project) => {
      // Seed the fresh config into the cache (not just invalidate) so the
      // composer's prefill reads the just-saved defaults on the very next visit
      // — the prefill settles once and would otherwise latch onto the stale
      // cached value during the 30s staleTime window while a refetch is still
      // in flight.
      queryClient.setQueryData<ProjectConfig>(["project-config", project.id], project.config ?? {});
      // Upsert the projects list too, so a just-promoted label-only folder
      // resolves to its NEW first-class id immediately (name → id is how the
      // composer keys the config lookup); a stale `id: null` would resolve the
      // config to `{}` and drop the saved defaults on that first visit.
      queryClient.setQueryData<ProjectSummary[]>(["projects"], (prev) => {
        if (!prev) return prev;
        const summary = {
          id: project.id,
          name: project.name,
          icon: project.config?.icon,
          muted: project.config?.muted === true,
        };
        return prev.some((p) => p.name === project.name)
          ? prev.map((p) => (p.name === project.name ? summary : p))
          : [...prev, summary];
      });
      void queryClient.invalidateQueries({ queryKey: ["project-config"] });
      void queryClient.invalidateQueries({ queryKey: ["projects"] });
    },
  });
}
