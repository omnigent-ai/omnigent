// TanStack Query hooks for the runner's filesystem resources API.
//
// Two separate endpoints, two separate hooks:
//
//   useWorkspaceChangedFiles — calls `/changes` (registry-backed,
//     flat list of every file created/modified/deleted since session start).
//     Used by the flat "changed files" view in FilesPanel.
//
//   useWorkspaceAllFiles — calls `/filesystem` (directory listing, on-disk
//     state, no change annotations).  Used by the folder tree view in
//     FilesPanel.
//
// Both hooks return `available: false` on 404 so the UI can degrade
// gracefully when the runner has no OS environment for the session
// (e.g. cloud-only agents).

import { useCallback, useEffect, useMemo, useRef, useSyncExternalStore } from "react";
import {
  type DefaultOptions,
  type Query,
  type QueryClient,
  type UseQueryResult,
  useQueries,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { useSessionHostOnline, useSessionRunnerOnline } from "@/hooks/RunnerHealthProvider";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled } from "@/lib/capabilities";
import { useConversationEntryValue } from "@/hooks/useConversationEntryState";
import { useSession } from "@/hooks/useSession";
import { livenessRowFromSession, useSessionLiveness } from "@/hooks/useSessionLiveness";
import { apiErrorFromResponse } from "@/lib/apiError";
import { authenticatedFetch } from "@/lib/identity";
import { isRetryableRequestError } from "@/lib/queryRetry";
import { listDirectoryViaWorkspaceApi, searchFilesViaWorkspaceApi } from "@/lib/workspaceApi";
import { isTempConvId } from "@/lib/tempConversationId";
import { useChatStore } from "@/store/chatStore";

/** True while this session’s agent loop is live, including visible grid panes. */
export function useSessionActive(conversationId: string | undefined): boolean {
  // Other sessions switching or streaming must not refresh this session's observers.
  const focusedActive = useChatStore((s) =>
    s.conversationId === conversationId
      ? s.sessionStatus === "running" || s.sessionStatus === "waiting"
      : undefined,
  );
  const gridEnabled = isFeatureEnabled(useServerInfo(), "grid_sessions_display_ui");
  // Select only the status: the whole entry state changes on every streamed frame.
  const scopedStatus = useConversationEntryValue(
    gridEnabled ? (conversationId ?? null) : null,
    (state) => state.sessionStatus,
  );
  return (
    !!conversationId &&
    (focusedActive ?? (gridEnabled && (scopedStatus === "running" || scopedStatus === "waiting")))
  );
}

/**
 * Whether the workspace file panel can be served for this session.
 *
 * `false` only when we *know* neither source can answer: the runner is
 * offline AND the host is offline or not host-bound. While either liveness
 * is still unknown the query is allowed to fire — an offline runner with a
 * live host is served over the host tunnel, and if the host turns out to be
 * down the query just 503s and shows the reconnect hint anyway.
 *
 * Returns `false` to disable the query, or `true`/`undefined` (unknown)
 * to let it run — matching the tri-state semantics the query `enabled`
 * gates expect.
 */
export function useWorkspaceServeable(conversationId: string | undefined): boolean | undefined {
  const runnerOnline = useSessionRunnerOnline(conversationId);
  const hostOnline = useSessionHostOnline(conversationId);
  if (runnerOnline !== false) return runnerOnline; // online or unknown → serve
  // Runner known-offline: block only when the host is *known* unavailable
  // (`false` down, `null` not host-bound). While host liveness is still
  // `undefined` (e.g. a stream push flipped the runner before host resolved),
  // stay unknown so the query fires — the host may serve it.
  if (hostOnline === undefined) return undefined;
  return hostOnline === true;
}

/**
 * Fire one query invalidation when the session transitions active → idle.
 *
 * Polling stops the instant `sessionActive` flips to false, but the agent's
 * final file writes may not yet be in the last polled snapshot (last poll
 * was up to 10s ago, registry may have been updated since). A trailing
 * invalidate refetches once so the panel reflects end-of-turn state without
 * the user having to reload the page.
 */
export function useTrailingInvalidate(
  conversationId: string | undefined,
  sessionActive: boolean,
  /** A query-key prefix, or the function that invalidates the session's data. */
  invalidate: string | ((queryClient: QueryClient, conversationId: string) => void),
) {
  const queryClient = useQueryClient();
  const prev = useRef<{ id: string | undefined; active: boolean }>({
    id: conversationId,
    active: sessionActive,
  });
  useEffect(() => {
    const sameSession = prev.current.id === conversationId;
    const justWentIdle = sameSession && prev.current.active && !sessionActive;
    prev.current = { id: conversationId, active: sessionActive };
    if (!justWentIdle || !conversationId) return;
    if (typeof invalidate === "function") invalidate(queryClient, conversationId);
    else void queryClient.invalidateQueries({ queryKey: [invalidate, conversationId] });
  }, [conversationId, sessionActive, queryClient, invalidate]);
}

const turnEndedAt = new Map<string, number>();
const turnEndListeners = new Set<() => void>();

function subscribeTurnEnds(listener: () => void): () => void {
  turnEndListeners.add(listener);
  return () => turnEndListeners.delete(listener);
}

/** When this tab last saw the session's agent turn end, or 0 before it has. */
export function useSessionTurnEndedAt(conversationId: string | undefined): number {
  return useSyncExternalStore(subscribeTurnEnds, () =>
    conversationId ? (turnEndedAt.get(conversationId) ?? 0) : 0,
  );
}

function invalidateChangedFilesAfterTurn(queryClient: QueryClient, conversationId: string): void {
  turnEndedAt.set(conversationId, Date.now());
  turnEndListeners.forEach((listener) => listener());
  void queryClient.invalidateQueries({ queryKey: ["workspace-changed-files", conversationId] });
}

// The primary workspace environment is always "default".  Terminals also each
// expose an environment (id: "terminal_<name>_<session_key>"), but the files
// panel and file viewer target the primary workspace only.
const DEFAULT_ENVIRONMENT_ID = "default";

interface WorkspaceQueryOptions {
  enabled?: boolean;
  /** Leave out what Git ignores, where the host can tell (see `WorkspaceFile.ignored`). */
  hideIgnored?: boolean;
  /** Search only Git's index, never walking the disk; see `FileSearchOptions.indexedOnly`. */
  indexedOnly?: boolean;
}

/** The end of a listing's query key: listings that hide ignored files are cached apart. */
const ignoredKey = (hideIgnored: boolean) => (hideIgnored ? [{ hideIgnored: true }] : []);

// ── Changed files (flat, registry-backed) ────────────────────────────────────

export interface WorkspaceChangedFile {
  path: string;
  name: string;
  repository_root?: string;
  /** Change status: "created", "modified", or "deleted". */
  status: "created" | "modified" | "deleted";
  bytes: number | null;
  modified_at: number | null;
  /** Lines added, or null when unknown (binary, rename, numstat unavailable). */
  lines_added: number | null;
  /** Lines removed, or null when unknown. */
  lines_removed: number | null;
  /** An untracked file's own lines; absent from runners that don't count them. */
  untracked_lines?: number | null;
}

export interface WorkspaceChangedFilesResult {
  available: boolean;
  data: WorkspaceChangedFile[];
}

/**
 * The session's runner is not currently connected: bound but offline (the
 * server's `runner_unavailable` error, HTTP 503), or not bound yet while its
 * sandbox launches (HTTP 409). For host-bound sessions this is
 * recoverable — sending a message wakes the runner — so callers render a
 * "reconnect" hint instead of a raw error. Distinct from a 404 (no OS
 * environment at all, e.g. a cloud-only agent), which degrades to
 * `available: false`.
 */
export class RunnerOfflineError extends Error {
  constructor() {
    super("runner offline");
    this.name = "RunnerOfflineError";
  }
}

/**
 * The requested path lies outside everything this session can browse.
 *
 * Only raised for a confined agent (one whose sandbox declares path grants);
 * an unconfined session can browse anywhere its shell can read. Carries the
 * reachable roots so the panel can say what IS available rather than showing
 * an empty tree that reads as "this directory is empty".
 */
export class PathUnreachableError extends Error {
  readonly reachableRoots: string[];

  constructor(message: string, reachableRoots: string[]) {
    super(message);
    this.name = "PathUnreachableError";
    this.reachableRoots = reachableRoots;
  }
}

// ── Runner-boot retry policy ──────────────────────────────────────────────────
//
// A runner that is still connecting answers 503 (``runner_unavailable``).
// Retry only while session liveness says that connection is imminent; a 503
// from a stale or dead runner will not clear because of a background GET.

/**
 * Max retry attempts for a still-connecting runner. With the backoff schedule
 * below (1s, 2s, 4s, 8s, then 15s cap) this spans ~2 minutes.
 */
export const MAX_RUNNER_OFFLINE_RETRIES = 12;

/** Capped exponential backoff: 1s, 2s, 4s, 8s, then 15s for every later try. */
export function runnerOfflineRetryDelay(attemptIndex: number): number {
  return Math.min(1000 * 2 ** attemptIndex, 15_000);
}

/**
 * Retry only the runner-offline case (a new session whose runner is still
 * connecting) so it resolves before any error UI; other failures (e.g. 500s)
 * surface immediately rather than being delayed.
 */
export function shouldRetryRunnerOffline(failureCount: number, error: Error): boolean {
  return error instanceof RunnerOfflineError && failureCount <= MAX_RUNNER_OFFLINE_RETRIES;
}

/**
 * Whether retrying a runner-offline response can plausibly succeed.
 */
function useRunnerRecovering(conversationId: string | undefined): boolean {
  const { session, isLoading } = useSession(conversationId);
  const turnActive = useSessionActive(conversationId);
  const liveness = useSessionLiveness(conversationId, livenessRowFromSession(session), {
    turnActive,
  });
  return isLoading || liveness.kind === "starting";
}

/**
 * The `retry` option for a runner-backed query: retry a runner-offline error
 * only while `allowed`, read when each retry is decided. TanStack keeps the
 * `retry` a fetch started with for its whole chain, so a gate captured in that
 * closure kept its page-load value ("snapshot still loading → retry") and
 * retried an asleep sandbox for two minutes.
 */
export function useRunnerOfflineRetry(allowed: boolean) {
  const allowedRef = useRef(allowed);
  allowedRef.current = allowed;
  return useCallback(
    (failureCount: number, error: Error) =>
      allowedRef.current && shouldRetryRunnerOffline(failureCount, error),
    [],
  );
}

/**
 * Whether the session's resumable managed sandbox is asleep (`host_asleep`):
 * neither its runner nor its host can serve the workspace until a message
 * wakes it.
 */
export function useWorkspaceAsleep(conversationId: string | undefined): boolean {
  const { session } = useSession(conversationId);
  const turnActive = useSessionActive(conversationId);
  const liveness = useSessionLiveness(conversationId, livenessRowFromSession(session), {
    turnActive,
  });
  return liveness.kind === "host_asleep";
}

/** Whether `res` is the app's runner-offline 503 response. */
export async function isRunnerUnavailable503(res: Response): Promise<boolean> {
  if (res.status !== 503) return false;
  try {
    const body = (await res.json()) as { error?: { code?: string } };
    return body?.error?.code === "runner_unavailable";
  } catch {
    // Non-JSON body (gateway/front-door 503) → not the app error.
    return false;
  }
}

// `conflict` is a generic code (an agent bundle that fails to load answers it too), so the
// unbound-runner 409 is told apart by its message, as the harness wrappers do.
const UNBOUND_RUNNER_MESSAGE_FRAGMENT = "not bound to a runner";

/** Whether `res` says no runner is connected: offline (503) or not bound yet (409). */
export async function isRunnerNotConnected(res: Response): Promise<boolean> {
  if (res.status !== 503 && res.status !== 409) return false;
  // Read a copy, so a caller can still read the error body when this returns false.
  const copy = res.clone();
  if (copy.status === 503) return isRunnerUnavailable503(copy);
  try {
    const body = (await copy.json()) as { error?: { code?: string; message?: string } };
    return (
      body?.error?.code === "conflict" &&
      (body.error.message ?? "").includes(UNBOUND_RUNNER_MESSAGE_FRAGMENT)
    );
  } catch {
    return false;
  }
}

interface ChangedFilesResponse {
  object: "list";
  data: {
    path: string;
    name: string;
    repository_root?: string;
    status: "created" | "modified" | "deleted";
    bytes: number | null;
    modified_at: number | null;
    lines_added: number | null;
    lines_removed: number | null;
    untracked_lines?: number | null;
  }[];
  has_more: boolean;
}

async function fetchWorkspaceChangedFiles(
  conversationId: string,
  signal?: AbortSignal,
): Promise<WorkspaceChangedFilesResult> {
  const res = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(conversationId)}/resources/environments/${DEFAULT_ENVIRONMENT_ID}/changes`,
    { signal },
  );
  if (res.status === 404) {
    return { available: false, data: [] };
  }
  // No runner is connected: throw the typed error so the panel shows its
  // reconnect hint. The hook retries it, so a runner that is still starting
  // connects before the hint shows.
  if (await isRunnerNotConnected(res)) {
    throw new RunnerOfflineError();
  }
  // Proxied runner failures arrive as a 502 `{detail}`, not `{error}`.
  if (!res.ok) throw await apiErrorFromResponse(res);
  const json = (await res.json()) as ChangedFilesResponse;
  const data: WorkspaceChangedFile[] = json.data.map((e) => ({
    path: e.path,
    name: e.name,
    repository_root: e.repository_root,
    status: e.status,
    bytes: e.bytes,
    modified_at: e.modified_at,
    lines_added: e.lines_added ?? null,
    lines_removed: e.lines_removed ?? null,
    untracked_lines: e.untracked_lines ?? null,
  }));
  return { available: true, data };
}

/**
 * Fetch files changed in the local workspace during the current session.
 *
 * Backed by the runner's filesystem registry (watchdog).  Returns every
 * file created, modified, or deleted since the session began, regardless
 * of directory depth.  Returns `available: false` when the runner has no
 * OS environment for this session (404).
 */
export function useWorkspaceChangedFiles(
  conversationId: string | undefined,
  options: WorkspaceQueryOptions = {},
) {
  const queryEnabled = options.enabled ?? true;
  const serveable = useWorkspaceServeable(conversationId);
  const retry = useRunnerOfflineRetry(useRunnerRecovering(conversationId));
  const environmentQuery = useWorkspaceEnvironment(conversationId, {
    enabled: queryEnabled,
  });
  const sessionActive = useSessionActive(conversationId);
  useTrailingInvalidate(conversationId, sessionActive, invalidateChangedFilesAfterTurn);
  return useQuery({
    queryKey: ["workspace-changed-files", conversationId],
    queryFn: ({ signal }) => fetchWorkspaceChangedFiles(conversationId!, signal),
    enabled:
      queryEnabled &&
      !!conversationId &&
      serveable !== false &&
      environmentQuery.data?.available === true,
    retry,
    retryDelay: runnerOfflineRetryDelay,
    // No polling: the SSE ``session.changed_files.invalidated`` event
    // (runner-emitted after file-mutating tools, throttled) drives
    // refetches via chatStore, and ``useTrailingInvalidate`` backstops
    // the final state at end-of-turn. The cold GET on mount bootstraps.
    staleTime: 5_000,
  });
}

// ── All files (directory listing, on-disk state) ──────────────────────────────

export interface WorkspaceFile {
  path: string;
  name: string;
  type: "file" | "directory";
  bytes: number | null;
  modified_at: number | null;
  /**
   * For a listed directory whose only entry is a directory, and so on: the
   * deepest directory of that chain, when the host reports it.
   */
  leaf_directory_path?: string;
  /** Git ignores the entry; only hosts that can tell report it. */
  ignored?: true;
}

export interface WorkspaceAllFilesResult {
  available: boolean;
  data: WorkspaceFile[];
  /** The host left out what Git ignores; without it, `data` lists everything. */
  ignoredHidden?: true;
}

interface FilesystemListResponse {
  object: "list";
  data: {
    id: string;
    name: string;
    path: string;
    type: string;
    bytes: number | null;
    modified_at: number | null;
    leaf_directory_path?: string;
    ignored?: true;
  }[];
  has_more: boolean;
  last_id?: string | null;
  /** True when the server stopped scanning before it covered the tree. */
  truncated?: boolean;
}

/**
 * Normalize a raw filesystem list payload into `WorkspaceFile[]` whose paths
 * are relative to the browsed location.
 *
 * The two wire forms of a location disagree about the shape they list back: a
 * RELATIVE target is echoed as a prefix on every entry (``"reports"`` yields
 * ``"reports/summary.md"``) while an absolute one is not (``"summary.md"``).
 * Stripping the relative prefix makes them interchangeable, so the panel can
 * choose the wire form on authorization grounds alone.
 *
 * @param json Raw list payload.
 * @param target Location that was listed, ``""`` for the workspace root.
 * @param prefix Path re-attached to every entry, for callers whose paths must
 *   stay relative to a shallower root than the directory they listed.
 */
function mapFilesystemEntries(
  json: FilesystemListResponse,
  target = "",
  prefix = "",
): WorkspaceFile[] {
  const echoed = target && !target.startsWith("/") ? `${target}/` : "";
  // An entry's path, and a directory chain's end, both come back in the listed location's shape.
  const rebased = (path: string) =>
    joinBrowseLocation(
      prefix,
      echoed && path.startsWith(echoed) ? path.slice(echoed.length) : path,
    );
  return json.data.map((e) => ({
    path: rebased(e.path),
    name: e.name,
    type: e.type === "directory" ? "directory" : "file",
    bytes: e.bytes,
    modified_at: e.modified_at,
    ...(e.leaf_directory_path ? { leaf_directory_path: rebased(e.leaf_directory_path) } : {}),
    ...(e.ignored ? { ignored: true as const } : {}),
  }));
}

/** A workspace directory listed through the workspace API, or null to list through REST. */
async function listViaWorkspaceApi(
  conversationId: string,
  location: string,
  maxEntries: number,
  hideIgnored = false,
  signal?: AbortSignal,
): Promise<(FilesystemListResponse & { ignoredHidden?: true }) | null> {
  // The workspace API only lists inside the workspace.
  if (browseLocationBase(location)) return null;
  const listed = await listDirectoryViaWorkspaceApi(conversationId, location, maxEntries, signal, {
    hideIgnored,
  });
  return (
    listed && {
      object: "list",
      data: listed.data,
      has_more: listed.hasMore,
      ...(listed.ignoredHidden && { ignoredHidden: true as const }),
    }
  );
}

/** The most entries the filesystem endpoint returns in one page. */
const LISTING_PAGE_SIZE = 1000;
/** Where a folder listing stops, so a runaway folder can't stall the tree. */
export const LISTING_ENTRY_LIMIT = 50_000;

/** A folder's entries; `cutOff` marks a listing that stopped with more entries past it. */
export type WorkspaceListing = WorkspaceFile[] & { readonly cutOff?: true };

/** Whether a folder's listing stopped short, so the tree can't show what lies past it. */
export function listingCutOff(entries: readonly WorkspaceFile[]): boolean {
  return (entries as Readonly<WorkspaceListing>).cutOff === true;
}

/** A listing's entries, marked cut off when the listing reported more past them. */
function listingEntries(json: FilesystemListResponse, target = "", prefix = ""): WorkspaceListing {
  const entries: WorkspaceListing = mapFilesystemEntries(json, target, prefix);
  // An own property, which query caching keeps rather than sharing the array away.
  return json.has_more ? Object.assign(entries, { cutOff: true as const }) : entries;
}

/**
 * A whole folder listing, read a page at a time through the `after` cursor, so a
 * folder of thousands of entries lists all of them, up to {@link LISTING_ENTRY_LIMIT}.
 * `fetchPage` returns null when the folder can't be listed at all, which fails the
 * listing on a later page; a listing that stops early keeps `has_more`. Once `signal`
 * aborts, no further page is asked for.
 */
export async function readListingPages(
  fetchPage: (after: string | null) => Promise<FilesystemListResponse>,
  signal?: AbortSignal,
): Promise<FilesystemListResponse>;
export async function readListingPages(
  fetchPage: (after: string | null) => Promise<FilesystemListResponse | null>,
  signal?: AbortSignal,
): Promise<FilesystemListResponse | null>;
export async function readListingPages(
  fetchPage: (after: string | null) => Promise<FilesystemListResponse | null>,
  signal?: AbortSignal,
): Promise<FilesystemListResponse | null> {
  const first = await fetchPage(null);
  if (first === null) return null;
  const data = [...first.data];
  // A server whose cursor entry was deleted starts its listing over, resending what it gave.
  const held = new Set(first.data.map((entry) => entry.id));
  let page = first;
  let truncated = first.truncated ?? false;
  // A server that hands back a cursor already asked for is cycling.
  const requested = new Set<string>();
  // Each request needs the cursor returned by the previous page.
  /* oxlint-disable no-await-in-loop */
  while (page.has_more && data.length < LISTING_ENTRY_LIMIT) {
    // A page that names no cursor to continue from would only repeat itself.
    if (page.data.length === 0 || !page.last_id) break;
    const after = page.last_id;
    requested.add(after);
    // Nobody waits for the listing any more, as when the session changed or the tree closed.
    signal?.throwIfAborted();
    const next = await fetchPage(after);
    // Half a folder would read as the whole of it.
    if (next === null) throw new Error("the folder was removed while it was being listed");
    // A page ending on a cursor already asked for repeats entries the listing holds.
    if (next.last_id && requested.has(next.last_id)) break;
    page = next;
    truncated ||= next.truncated ?? false;
    const fresh = next.data.filter((entry) => !held.has(entry.id));
    // A page of only entries already held would never end the listing; the rest stays unread.
    if (fresh.length === 0) break;
    for (const entry of fresh) held.add(entry.id);
    data.push(...fresh);
  }
  /* oxlint-enable no-await-in-loop */
  // Exactly the limit, so the tree can tell a listing that stopped there.
  const overLimit = data.length > LISTING_ENTRY_LIMIT;
  if (overLimit) data.length = LISTING_ENTRY_LIMIT;
  return {
    ...first,
    data,
    has_more: overLimit || page.has_more,
    last_id: overLimit ? (data.at(-1)?.id ?? null) : page.last_id,
    truncated,
  };
}

/** One page of a folder listing through REST, `after` the previous page's last entry. */
function listingPageUrl(conversationId: string, target: string, after: string | null): string {
  const segment = browseLocationSegment(target);
  const params = new URLSearchParams({ limit: String(LISTING_PAGE_SIZE), order: "asc" });
  const base = browseLocationBase(target);
  if (base) params.set("base", base);
  if (after) params.set("after", after);
  return `/v1/sessions/${encodeURIComponent(conversationId)}/resources/environments/${DEFAULT_ENVIRONMENT_ID}/filesystem${segment ? `/${segment}` : ""}?${params}`;
}

async function fetchWorkspaceAllFiles(
  conversationId: string,
  location = "",
  hideIgnored = false,
  signal?: AbortSignal,
): Promise<WorkspaceAllFilesResult> {
  const viaApi = await listViaWorkspaceApi(
    conversationId,
    location,
    LISTING_ENTRY_LIMIT,
    hideIgnored,
    signal,
  );
  if (viaApi) {
    const data = listingEntries(viaApi, location);
    return viaApi.ignoredHidden
      ? { available: true, data, ignoredHidden: true }
      : { available: true, data };
  }
  const json = await readListingPages(
    async (after) =>
      readAllFilesPage(
        await authenticatedFetch(listingPageUrl(conversationId, location, after), { signal }),
      ),
    signal,
  );
  if (json === null) return { available: false, data: [] };
  return { available: true, data: listingEntries(json, location) };
}

/**
 * Reads one page of the browsed folder's listing; null when the session has no
 * filesystem. A later page that fails fails the whole listing.
 */
async function readAllFilesPage(res: Response): Promise<FilesystemListResponse | null> {
  if (res.status === 404) return null;
  // The caller asked for somewhere this session may not browse. Surfaced as a
  // typed error so the panel can name what IS reachable instead of rendering
  // an empty tree that looks like an empty directory.
  if (res.status === 403) {
    const body = (await res.json().catch(() => ({}))) as {
      error?: { message?: string; reachable_roots?: string[] };
      detail?: string;
    };
    throw new PathUnreachableError(
      body.error?.message ?? body.detail ?? "Path is outside this session's reach",
      body.error?.reachable_roots ?? [],
    );
  }
  // See fetchWorkspaceChangedFiles: only the app's own codes (not an
  // infra/front-door 503) mean no runner is connected, and the hook
  // retries so a still-connecting new session resolves before the hint.
  if (await isRunnerNotConnected(res)) {
    throw new RunnerOfflineError();
  }
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
  return (await res.json()) as FilesystemListResponse;
}

/**
 * Fetch all files in the workspace root directory (on-disk state).
 *
 * Backed by a directory listing of the runner's OS environment cwd.
 * Returns top-level entries only (no recursive walk).  Returns
 * `available: false` when the runner has no OS environment for this
 * session (404).
 */
/**
 * What a listing asked to leave out Git-ignored files says about them: `"hidden"` when its host
 * left them out, `"included"` when it listed everything, `"unknown"` until it has answered.
 */
export type ListingIgnoredFiles = "hidden" | "included" | "unknown";

/**
 * Read {@link ListingIgnoredFiles} from a listing query. Only a fresh answer counts: rows kept
 * from the other ignored-files choice, a failure, or no answer yet say nothing about this one.
 */
export function listingIgnoredFiles(
  listing: Pick<UseQueryResult<WorkspaceAllFilesResult>, "status" | "data" | "isPlaceholderData">,
): ListingIgnoredFiles {
  if (listing.status !== "success" || listing.isPlaceholderData) return "unknown";
  if (listing.data?.available !== true) return "unknown";
  return listing.data.ignoredHidden === true ? "hidden" : "included";
}

export function useWorkspaceAllFiles(
  conversationId: string | undefined,
  options: WorkspaceQueryOptions = {},
  location = "",
) {
  const queryEnabled = options.enabled ?? true;
  const hideIgnored = options.hideIgnored ?? false;
  const serveable = useWorkspaceServeable(conversationId);
  const retry = useRunnerOfflineRetry(useRunnerRecovering(conversationId));
  const environmentQuery = useWorkspaceEnvironment(conversationId, {
    enabled: queryEnabled,
  });
  const sessionActive = useSessionActive(conversationId);
  useTrailingInvalidate(conversationId, sessionActive, "workspace-all-files");
  return useQuery({
    queryKey: ["workspace-all-files", conversationId, location, ...ignoredKey(hideIgnored)],
    queryFn: ({ signal }) => fetchWorkspaceAllFiles(conversationId!, location, hideIgnored, signal),
    enabled:
      queryEnabled &&
      !!conversationId &&
      serveable !== false &&
      environmentQuery.data?.available === true,
    retry,
    retryDelay: runnerOfflineRetryDelay,
    // Keep the tree warm on revisits: within staleTime a return to a
    // previously-loaded conversation/location paints its cached tree with no
    // loading flash. Freshness on turn-completion is still handled by
    // useTrailingInvalidate above. Never carry another conversation's tree under
    // this key: stale files fed the folder tree's default-expansion cache. Only
    // showing or hiding ignored files keeps this session's tree up meanwhile.
    placeholderData: (previous, previousQuery) =>
      previousQuery?.queryKey[1] === conversationId && previousQuery?.queryKey[2] === location
        ? previous
        : undefined,
    staleTime: 30_000,
  });
}

/**
 * Encode a browse location into the filesystem route's path segment.
 *
 * A location is either workspace-relative (``"src/shell"``, the historical
 * contract) or absolute (``"/etc"``). Absolute locations keep their leading
 * slash — that is what marks them absolute — but it is sent percent-encoded:
 * a literal ``//`` in the URL is what proxies collapse, which would silently
 * turn ``/etc`` back into a workspace-relative ``etc``. Interior slashes stay
 * literal so the path is still readable in logs.
 *
 * @param location Browse location, ``""`` for the workspace root.
 * @returns The encoded path segment to append to a filesystem route.
 */
export function browseLocationSegment(location: string): string {
  if (location === "" || location === "/") return "";
  // A per-segment-encoded path with LITERAL slash separators and NO leading
  // "%2F" — for BOTH workspace-relative and host-absolute locations. An
  // absolute location's leading slash is stripped here and re-added by the
  // server, exactly as the host filesystem endpoint does; its base is named
  // out of band via `?base=host` (see `browseLocationBase`). A "%2F" leading
  // marker would decode to a "//" that reverse proxies — the Databricks Apps
  // front door among them — merge back to a single "/", silently turning an
  // absolute path into a workspace-relative one and listing a nonexistent
  // path under the workspace.
  return location.replace(/^\//, "").split("/").map(encodeURIComponent).join("/");
}

/**
 * The `base` query value naming how a browse location's `{path}` is rooted:
 * `"host"` for an absolute path on the host, `null` for a workspace-relative
 * one (the default, omitted from the URL).
 *
 * @param location Browse location, ``""`` for the workspace root.
 * @returns ``"host"`` when absolute, else ``null``.
 */
export function browseLocationBase(location: string): "host" | null {
  return location.startsWith("/") ? "host" : null;
}

/**
 * The Go to File query a tree rooted at ``location`` starts with: the folder's
 * workspace-relative path, e.g. ``src/shell/``. The workspace root and a folder
 * outside the workspace, which the finder doesn't search, start empty.
 */
export function finderQueryPrefix(location: string): string {
  if (location === "" || location.startsWith("/") || /^[A-Za-z]:[\\/]/.test(location)) return "";
  return `${location.replace(/\/+$/, "")}/`;
}

/**
 * Join a browse location with a path relative to it.
 *
 * @param location Current browse location, ``""`` for the workspace root.
 * @param relative Path relative to that location, e.g. ``"src/app.ts"``.
 * @returns The combined location.
 */
export function joinBrowseLocation(location: string, relative: string): string {
  if (!relative) return location;
  if (!location) return relative;
  return location === "/" ? `/${relative}` : `${location}/${relative}`;
}

/**
 * Express a browsed absolute path as a location relative to the workspace,
 * falling back to the absolute form when it lies outside.
 *
 * The two forms are not interchangeable on the wire: the server authorizes an
 * absolute location at owner level (it can name any path on the host) but a
 * relative one at the viewer's normal read level. Sending a subfolder of the
 * workspace in absolute form would therefore refuse every collaborator, even
 * though the folder sits inside the workspace they can already list.
 *
 * @param browsed Absolute path being browsed, or ``null`` for the root.
 * @param workspaceRoot Absolute workspace root, or ``null`` when unknown.
 * @returns ``""`` for the root, a relative path when inside, else absolute.
 */
export function relativizeToWorkspace(
  browsed: string | null,
  workspaceRoot: string | null,
): string {
  if (!browsed) return "";
  if (!workspaceRoot) return browsed;
  const root = workspaceRoot.replace(/\/$/, "");
  if (browsed === root) return "";
  // The separator guard keeps a sibling like "/work/project-old" from being
  // read as a child of "/work/project".
  return browsed.startsWith(`${root}/`) ? browsed.slice(root.length + 1) : browsed;
}

// ── Recursive file search ──────────────────────────────────────────────────────

export interface WorkspaceFileSearchResult {
  files: WorkspaceFile[];
  /**
   * True when the server gave up before covering the whole tree, so a file
   * missing from `files` may still exist. The UI must not present that as a
   * definitive "no match".
   */
  truncated: boolean;
  /** True when the server returned its full result limit, so more matches may exist. */
  hasMore: boolean;
  /**
   * True when the workspace couldn't be searched (no OS environment, or the runner
   * is unavailable). `files` is then empty, which doesn't mean nothing matched.
   */
  unavailable: boolean;
}

/**
 * A search without what Git ignores couldn't run: only the workspace API's search leaves those
 * out, and it didn't answer. It fails rather than coming back empty, so it's retried.
 */
export class IgnoredFilesSearchError extends Error {
  constructor() {
    super("The files can’t be searched without what Git ignores right now.");
    this.name = "IgnoredFilesSearchError";
  }
}

// One cap for both routes, so the API and REST return the same matches.
const FILE_SEARCH_LIMIT = 500;

export async function fetchWorkspaceFileSearch(
  conversationId: string,
  query: string,
  include: string,
  exclude: string,
  location: string,
  signal?: AbortSignal,
  hideIgnored = false,
  indexedOnly = false,
): Promise<WorkspaceFileSearchResult> {
  // The workspace API only searches inside the workspace.
  if (!browseLocationBase(location)) {
    const viaApi = await searchFilesViaWorkspaceApi(
      conversationId,
      query,
      {
        path: location,
        include,
        exclude,
        limit: FILE_SEARCH_LIMIT,
        includeGitIgnored: !hideIgnored,
        indexedOnly,
      },
      signal,
    );
    if (viaApi) {
      return {
        // Already relative to `location`; stripping it again would break a nested same-named folder.
        files: mapFilesystemEntries({
          object: "list",
          data: viaApi.data,
          has_more: viaApi.hasMore,
        }),
        truncated: viaApi.truncated,
        hasMore: viaApi.hasMore,
        unavailable: false,
      };
    }
  }
  // REST would bring back what Git ignores, which the tree leaves out.
  if (hideIgnored) throw new IgnoredFilesSearchError();
  const params = new URLSearchParams({ limit: String(FILE_SEARCH_LIMIT) });
  if (query) params.set("q", query);
  if (include) params.set("include", include);
  if (exclude) params.set("exclude", exclude);
  const segment = browseLocationSegment(location);
  const base = browseLocationBase(location);
  if (base) params.set("base", base);
  const res = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(conversationId)}/resources/environments/${DEFAULT_ENVIRONMENT_ID}/search${segment ? `/${segment}` : ""}?${params}`,
    { signal },
  );
  // 404 means the runner has no OS environment for this session (cloud-only
  // agent).  Mirror the behaviour of useWorkspaceAllFiles: return empty
  // results rather than surfacing an error.
  const unavailable = { files: [], truncated: false, hasMore: false, unavailable: true };
  if (res.status === 404) return unavailable;
  if (await isRunnerNotConnected(res)) return unavailable;
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
  const json = (await res.json()) as FilesystemListResponse;
  return {
    files: mapFilesystemEntries(json, location),
    truncated: !!json.truncated,
    hasMore: !!json.has_more,
    unavailable: false,
  };
}

/**
 * Search for files recursively in the workspace by name/path substring,
 * optionally scoped by include/exclude glob filters (VSCode-style).
 *
 * Calls the server-side ``/search`` endpoint which covers the whole workspace
 * so results include files in unexpanded subdirectories.  The result carries
 * ``truncated`` when the server stopped early, so an empty ``files`` is not
 * proof of absence.  The query is disabled when ``query`` is empty — the
 * include/exclude globs only narrow an active text query, they do not search
 * on their own.
 *
 * @param conversationId Session/conversation id, or undefined when not ready.
 * @param query Free-text name/path substring; required for the query to fire.
 * @param include Comma-separated include globs, e.g. ``"*.ts, src/**"``.
 * @param exclude Comma-separated exclude globs, e.g. ``"**\/node_modules"``.
 */
export function useWorkspaceFileSearch(
  conversationId: string | undefined,
  query: string,
  include: string | undefined = undefined,
  exclude: string | undefined = undefined,
  options: WorkspaceQueryOptions = {},
  location = "",
) {
  const serveable = useWorkspaceServeable(conversationId);
  const trimmed = query.trim();
  const trimmedInclude = include?.trim() ?? "";
  const trimmedExclude = exclude?.trim() ?? "";
  // Only the API's search leaves ignored files out; without it, the search says so instead.
  const hideIgnored = options.hideIgnored ?? false;
  const indexedOnly = options.indexedOnly ?? false;
  return useQuery({
    queryKey: [
      "workspace-file-search",
      conversationId,
      trimmed,
      trimmedInclude,
      trimmedExclude,
      location,
      ...ignoredKey(hideIgnored),
      ...(indexedOnly ? [{ indexedOnly: true }] : []),
    ],
    // React Query aborts the signal when a newer query replaces this one.
    queryFn: ({ signal }) =>
      fetchWorkspaceFileSearch(
        conversationId!,
        trimmed,
        trimmedInclude,
        trimmedExclude,
        location,
        signal,
        hideIgnored,
        indexedOnly,
      ),
    enabled:
      (options.enabled ?? true) && !!conversationId && trimmed.length > 0 && serveable !== false,
    staleTime: 5_000,
    placeholderData: (prev) => prev,
  });
}

// ── Directory contents (lazy, on-demand) ──────────────────────────────────────

async function fetchWorkspaceDirectory(
  conversationId: string,
  dirPath: string,
  location = "",
  hideIgnored = false,
  signal?: AbortSignal,
): Promise<WorkspaceFile[]> {
  const target = joinBrowseLocation(location, dirPath);
  const viaApi = await listViaWorkspaceApi(
    conversationId,
    target,
    LISTING_ENTRY_LIMIT,
    hideIgnored,
    signal,
  );
  // The tree addresses children relative to the location it is rooted at.
  if (viaApi) return listingEntries(viaApi, target, dirPath);
  const json = await readListingPages(async (after) => {
    const res = await authenticatedFetch(listingPageUrl(conversationId, target, after), {
      signal,
    });
    if (!res.ok) throw await apiErrorFromResponse(res);
    return (await res.json()) as FilesystemListResponse;
  }, signal);
  // The tree addresses children relative to the location it is rooted at, one
  // level shallower than the directory just listed.
  return listingEntries(json, target, dirPath);
}

// ── Path existence check (parent-directory listing) ──────────────────────────

/**
 * Heuristic gate: does this inline-code string look like a workspace-relative
 * file path worth verifying against the filesystem?
 *
 * Keeps us from firing a directory listing for every backtick span (`git
 * status`, `useState`, `npm test`, …). A candidate must have a parent segment
 * before its first slash, not be absolute (absolute forms are collapsed or
 * kept host-absolute by {@link resolveChatFilePath}, which marks its results
 * trusted so they bypass this gate), not be a URL or carry a query/fragment,
 * and not have whitespace
 * before its first slash (which marks a command like `git diff src/app`
 * rather than a path). Every slash-delimited segment must be non-empty and
 * not a `.`/`..` traversal segment (rejects `a/`, `a//b`, `../x`). Spaces
 * *inside* a segment are allowed — `docs/Design Notes.md` is a real filename
 * and segments are URL-encoded when listed.
 */
export function looksLikeWorkspaceFilePath(text: string): boolean {
  if (!text) return false;
  if (text.startsWith("/")) return false; // absolute forms go through resolveChatFilePath
  if (text.includes("://")) return false; // URLs (http://, file://, …)
  if (text.includes("?") || text.includes("#")) return false; // query/fragment → not a plain path
  const slash = text.indexOf("/");
  if (slash <= 0) return false; // need a parent segment before the first slash
  // Whitespace before the first slash means a command, not a path.
  if (/\s/.test(text.slice(0, slash))) return false;
  const segments = text.split("/");
  // Need at least parent + basename, every segment non-empty (rejects "a/",
  // "a//b"), and no "."/".." traversal segments.
  if (segments.length < 2) return false;
  return segments.every((seg) => seg !== "" && seg !== "." && seg !== "..");
}

/** A chat-cited path resolved to a form the filesystem API can open. */
export interface ChatFileResolution {
  /**
   * Workspace-relative path (``src/app.ts``), or host-absolute path with its
   * leading slash (``/etc/hosts``) when the file lies outside the workspace
   * root. Both forms are what the FileViewer / filesystem API accept — the
   * absolute one rides the same ``base=host`` wire form the files panel's
   * outside-workspace browsing uses.
   */
  path: string;
  /**
   * True when resolution proved the path's shape by collapsing an absolute or
   * ``~``-relative form, so the existence check's path-shape heuristic
   * ({@link looksLikeWorkspaceFilePath}) must not re-gate it.
   */
  trusted: boolean;
}

/**
 * Resolve a path mentioned in chat to an openable form, or null.
 *
 * The agent writes paths in several shapes — plain relative
 * (``src/app.tsx``), absolute (``/home/u/ws/foo.md``), or home-relative
 * (``~/ws/foo.md``). This maps each onto what the filesystem API speaks:
 *
 *  - plain relative → returned unchanged apart from any leading ``./`` (the
 *    caller's path-shape heuristic still gates it).
 *  - ``~``-prefixed → expanded with ``home``, then resolved like an absolute.
 *  - absolute under ``root`` → stripped to workspace-relative, matching the
 *    changed-files list and relative filesystem routes.
 *  - absolute OUTSIDE ``root`` → kept host-absolute. The FileViewer and the
 *    filesystem API already open such paths via ``base=host`` (the files
 *    panel's browse-anywhere plumbing), so an agent-cited file outside the
 *    workspace is openable exactly as far as the session's reach allows —
 *    the existence check still confirms it before anything linkifies.
 *
 * Returns null when the path is the workspace root itself (a directory),
 * ``~``-relative with no ``home`` to expand, or absolute while the root is
 * still unknown (inside/outside can't be told apart yet; the caller re-runs
 * once the environment metadata loads).
 *
 * The returned path is always free of empty/``.``/``..`` segments: interior
 * traversal (``/root/ws/../etc/hosts``) could land the normalized fetch /
 * FileViewer URL somewhere other than the cited text claims — those resolve
 * to null instead. URLs and paths carrying a query/fragment (``?``/``#``)
 * are rejected up-front (mirroring {@link looksLikeWorkspaceFilePath}) so an
 * absolute span like ``/root/ws/foo.md#L12`` doesn't strip to ``foo.md#L12``
 * and fire a doomed existence check that can never match a real file.
 *
 * @param text Raw path string from an inline-code span or link href.
 * @param root Absolute workspace root, e.g. ``"/home/u/ws"``, or null.
 * @param home Absolute runner home, e.g. ``"/home/u"``, or null.
 * @returns The resolved path and its trust marker, or null if unresolvable.
 */
export function resolveChatFilePath(
  text: string,
  root: string | null,
  home: string | null,
): ChatFileResolution | null {
  if (!text) return null;
  // URLs / query / fragment can never name a workspace file. Reject before
  // any stripping so a "trusted" absolute path doesn't carry these markers
  // past the existence-check heuristic and trigger a fetch that can't match.
  if (text.includes("://") || text.includes("?") || text.includes("#")) return null;
  // Windows paths (`C:\x`, `\\host\x`) would otherwise pass as one relative segment.
  if (/^[A-Za-z]:/.test(text) || text.includes("\\")) return null;
  let p = text;
  if (home && (p === "~" || p.startsWith("~/"))) {
    // Strip a trailing slash off home so "/" home (root user) doesn't
    // double up: "/" + "/ws" → "//ws".
    p = home.replace(/\/+$/, "") + p.slice(1);
  }
  if (!p.startsWith("/")) {
    // A leading "./" names the working folder itself, so it cannot traverse.
    const rel = p.replace(/^(\.\/)+/, "");
    // A leftover "~" means home-relative with no home to expand → unresolvable.
    if (rel.startsWith("~")) return null;
    return hasUnsafeSegments(rel) ? null : { path: rel, trusted: false };
  }
  // Absolute: with the root unknown, inside and outside the workspace are
  // indistinguishable — resolve nothing rather than guess (re-resolved once
  // the environment metadata loads).
  if (!root) return null;
  const normRoot = root.replace(/\/+$/, "");
  if (p === normRoot || p === "/") return null; // a directory, not a file
  const prefix = `${normRoot}/`;
  if (p.startsWith(prefix)) {
    const rel = p.slice(prefix.length);
    // The stripped tail may still contain interior traversal (e.g.
    // "/root/ws/../etc/hosts" → "../etc/hosts"). Reject it so the resolved
    // path can't escape the workspace via a normalized fetch/FileViewer URL.
    return hasUnsafeSegments(rel) ? null : { path: rel, trusted: true };
  }
  // Outside the workspace: keep the host-absolute form (leading slash marks
  // it for base=host routing). Same canonical-form bar as the relative case.
  return hasUnsafeSegments(p.slice(1)) ? null : { path: p, trusted: true };
}

/**
 * True when a relative path has any empty, ``.``, or ``..`` segment — i.e. it
 * is non-canonical and could traverse outside its base once resolved.
 */
function hasUnsafeSegments(rel: string): boolean {
  return rel.split("/").some((seg) => seg === "" || seg === "." || seg === "..");
}

/** A bounded parent-directory listing and whether more entries remain. */
export interface DirListingPage {
  files: WorkspaceFile[];
  /** True when the listing was truncated (`has_more`), so a file missing
   * from `files` may simply live past the page limit — absence unproven. */
  truncated: boolean;
  /** True when kept from an earlier listing while the runner was unavailable. */
  fromCache?: true;
}

const FILE_EXISTENCE_SCAN_LIMIT = 10_000;

async function fetchDirEntriesTolerant(
  conversationId: string,
  dirPath: string,
): Promise<DirListingPage | null> {
  // An empty dirPath is the workspace root — its listing lives at the bare
  // ``/filesystem`` endpoint, not ``/filesystem/`` (a root-level file like
  // ``foo.md`` resolves to a "" parent). A leading slash marks a
  // host-absolute parent (an agent-cited file outside the workspace); it
  // rides the shared slash-merge-safe wire form: slashless segment plus
  // ``base=host`` (see ``browseLocationSegment``). Entries of an absolute
  // listing echo back base-relative names, so the listed dir is re-attached
  // below and callers compare full paths uniformly.
  const viaApi = await listViaWorkspaceApi(conversationId, dirPath, FILE_EXISTENCE_SCAN_LIMIT);
  if (viaApi) return { files: mapFilesystemEntries(viaApi), truncated: viaApi.has_more };
  const base = `/v1/sessions/${encodeURIComponent(conversationId)}/resources/environments/${DEFAULT_ENVIRONMENT_ID}/filesystem`;
  const params = new URLSearchParams({ order: "asc" });
  const hostBase = browseLocationBase(dirPath);
  if (hostBase) params.set("base", hostBase);
  const segment = browseLocationSegment(dirPath);
  const files: WorkspaceFile[] = [];
  let after: string | null = null;
  // Each request needs the cursor returned by the previous page.
  /* oxlint-disable no-await-in-loop */
  while (files.length < FILE_EXISTENCE_SCAN_LIMIT) {
    params.set("limit", String(Math.min(1000, FILE_EXISTENCE_SCAN_LIMIT - files.length)));
    if (after) params.set("after", after);
    let body: FilesystemListResponse;
    let page: WorkspaceFile[];
    try {
      const res = await authenticatedFetch(
        segment === "" ? `${base}?${params}` : `${base}/${segment}?${params}`,
      );
      // A missing or inaccessible parent proves absence only before a listing
      // begins. If it changes between pages, the result is inconclusive.
      if (res.status === 404 || res.status === 403) {
        return files.length ? { files, truncated: true } : { files: [], truncated: false };
      }
      if (await isRunnerNotConnected(res)) return files.length ? { files, truncated: true } : null;
      if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
      body = (await res.json()) as FilesystemListResponse;
      page = mapFilesystemEntries(body, "", hostBase ? dirPath : "");
    } catch (error) {
      if (files.length) return { files, truncated: true };
      throw error;
    }
    files.push(...page);
    if (!body.has_more) return { files, truncated: false };
    if (!page.length || !body.last_id || body.last_id === after) {
      return { files, truncated: true };
    }
    after = body.last_id;
  }
  /* oxlint-enable no-await-in-loop */
  return { files, truncated: true };
}

// Existence rarely changes and is checked per cited path, so a parent listing is reused for 30s.
const EXISTENCE_LISTING_STALE_MS = 30_000;

/**
 * The directory listed to check ``path``: "" (the workspace root) for a root-level file,
 * and for an absolute path its parent with the leading slash kept ("/etc/hosts" → "/etc",
 * "/foo" → "/") so the fetch routes via base=host.
 */
export function existenceParentDir(path: string): string {
  if (path.startsWith("/")) return path.slice(0, path.lastIndexOf("/")) || "/";
  return path.includes("/") ? path.slice(0, path.lastIndexOf("/")) : "";
}

/** The tolerant parent listing behind every existence check, cached per directory. */
function existenceListingQuery(
  queryClient: QueryClient,
  conversationId: string,
  parentDir: string,
) {
  // Distinct prefix from `useWorkspaceDirectory` ("workspace-dir") because this
  // query tolerates 404 and that one throws — they must not share a cache
  // entry with conflicting queryFns.
  const queryKey = ["workspace-dir-listing", conversationId, parentDir];
  return {
    queryKey,
    queryFn: async (): Promise<DirListingPage | null> => {
      const listing = await fetchDirEntriesTolerant(conversationId, parentDir);
      if (listing) return listing;
      // An unavailable runner keeps the last listing's hits, so a verified file stays a
      // link; marked truncated, its misses no longer prove absence.
      const cached = queryClient.getQueryData<DirListingPage | null>(queryKey);
      return cached ? { ...cached, truncated: true, fromCache: true } : null;
    },
  };
}

/** What the session's health reports, read where {@link useWorkspaceFileExists} would. */
export interface WorkspaceAvailability {
  /** {@link useWorkspaceServeable}: false only when nothing can serve the workspace. */
  serveable: boolean | undefined;
  /** {@link useSessionRunnerOnline}: undefined until health is known. */
  runnerOnline: boolean | undefined;
}

/**
 * Whether a parent listing shows ``path`` (workspace-relative or host-absolute) names an
 * existing file, for checks made outside React. Shares {@link useWorkspaceFileExists}'s
 * cache, so a path chat already verified costs no request; a failed listing is false.
 * Nothing is requested while the workspace can't be served.
 */
export async function fetchWorkspaceFileExists(
  queryClient: QueryClient,
  conversationId: string,
  path: string,
  { serveable, runnerOnline }: WorkspaceAvailability,
): Promise<boolean> {
  if (serveable === false) return false;
  let listing: DirListingPage | null;
  try {
    listing = await queryClient.fetchQuery({
      ...existenceListingQuery(queryClient, conversationId, existenceParentDir(path)),
      // A listing the runner couldn't give (none yet, or one kept from before) is
      // checked again once the runner is back, and reused for the interval until then.
      staleTime: (query) =>
        (!query.state.data || query.state.data.fromCache) && runnerOnline === true
          ? 0
          : EXISTENCE_LISTING_STALE_MS,
    });
  } catch {
    return false;
  }
  return listing?.files.some((entry) => entry.path === path && entry.type === "file") ?? false;
}

/** Result of {@link useWorkspaceFileExists}. */
export interface WorkspaceFileExistence {
  /** True when the parent listing confirms `path` names an existing file. */
  exists: boolean;
  /** True when the parent listing shows `path` names a directory instead. */
  isDirectory: boolean;
  /**
   * True only when a parent listing actually completed successfully for the
   * current inputs and fully answered the question, so `exists: false` means
   * "verified absent". False while the query is loading, disabled (no
   * conversation, workspace not serveable), errored, answered by an
   * unavailable runner, skipped because the candidate isn't path-shaped, or
   * when a truncated (`has_more`) page missed the file (it may live past the
   * page limit) — in all of those the check never ran to a verified answer,
   * so callers must not treat the file as known-missing. An earlier completed
   * listing still answers while the workspace is unavailable.
   */
  settled: boolean;
}

/**
 * Check whether `path` names an existing *file* the session can open, or a
 * directory (reported separately so a folder never reads as missing).
 *
 * Backed by a bounded listing of the path's PARENT directory, shared across
 * sibling files via the React Query cache. A directory beyond the scan limit
 * cannot prove absence. Reports `exists: false` while loading, when `path` is
 * null or not path-shaped, or when the runner has no OS environment.
 *
 * A host-absolute `path` (leading slash — a file outside the workspace root)
 * lists its absolute parent via the ``base=host`` wire form; the entries echo
 * back absolute, so the same comparison applies.
 *
 * @param conversationId Session/conversation id, or undefined when not ready.
 * @param path Candidate workspace-relative or host-absolute path, or null to
 *   disable the check.
 * @param trusted When true, skip the {@link looksLikeWorkspaceFilePath}
 *   heuristic — the caller already proved the path's shape by resolving an
 *   absolute/home-relative form against the root (see
 *   {@link resolveChatFilePath}). Such a path may be a bare basename
 *   (``foo.md``, no interior slash) that the heuristic would reject.
 */
export function useWorkspaceFileExists(
  conversationId: string | undefined,
  path: string | null,
  trusted = false,
): WorkspaceFileExistence {
  const serveable = useWorkspaceServeable(conversationId);
  const runnerOnline = useSessionRunnerOnline(conversationId);
  const candidate = path && (trusted || looksLikeWorkspaceFilePath(path)) ? path : null;
  const queryClient = useQueryClient();
  const parentDir = candidate ? existenceParentDir(candidate) : null;
  const query = useQuery(
    workspaceDirListingQuery(
      conversationId,
      parentDir,
      !!conversationId && parentDir !== null && serveable !== false,
      queryClient,
      runnerOnline,
    ),
  );
  // No candidate = the check was SKIPPED (not path-shaped and untrusted),
  // not run-and-found-nothing — it must never read as "verified absent".
  if (!candidate) return { exists: false, isDirectory: false, settled: false };
  const verdict = workspaceListingVerdict(query.data, candidate);
  return { ...verdict, settled: query.isSuccess && verdict.settled };
}

/** {@link existenceListingQuery} for a hook: enabled only with a session and directory. */
export function workspaceDirListingQuery(
  conversationId: string | undefined,
  parentDir: string | null,
  enabled: boolean,
  queryClient: QueryClient,
  runnerOnline: boolean | null | undefined,
) {
  return {
    ...existenceListingQuery(queryClient, conversationId ?? "", parentDir ?? ""),
    enabled: enabled && !!conversationId && parentDir !== null,
    // A kept listing goes stale once the runner reports online and re-lists at the next
    // natural trigger.
    staleTime: (query: Query<DirListingPage | null>) =>
      query.state.data?.fromCache && runnerOnline === true ? 0 : EXISTENCE_LISTING_STALE_MS,
  };
}

/**
 * What the latest parent listing (or null before one loaded) says about `path`.
 * A hit settles even a truncated page, but a miss on one doesn't — the file may
 * lie past the limit. Callers settle a miss only when the query succeeded: a
 * failed refresh keeps the earlier hits but proves nothing absent.
 */
export function workspaceListingVerdict(
  listing: DirListingPage | null | undefined,
  path: string,
): WorkspaceFileExistence {
  const entry = listing?.files.find((e) => e.path === path);
  return {
    exists: entry?.type === "file",
    isDirectory: entry?.type === "directory",
    settled: !!listing && (!!entry || !listing.truncated),
  };
}

// ── Default environment (working folder root) ─────────────────────────────────

export interface WorkspaceEnvironment {
  /** Whether the default filesystem environment exists for this session. */
  available: boolean;
  /** Absolute path to the workspace root, or null if not available. */
  root: string | null;
  /**
   * Absolute path to the runner's home directory, or null when the server
   * doesn't report it. Used to expand a leading ``~`` in agent-mentioned
   * paths before resolving them against {@link root}.
   */
  home: string | null;
  /**
   * What this session's file browsing can reach.
   *
   * ``unconfined`` reports that no OS-level sandbox is applied, so the
   * session's shell already reads anything the runner can and the panel may
   * navigate anywhere. ``roots`` always names the declared grants, workspace
   * first — the anchor the panel opens at, not a ceiling when unconfined.
   * ``null`` while the environment metadata is still loading, or when an
   * older server doesn't report it.
   */
  reachable: WorkspaceReach | null;
}

/** A path this session's file tools may reach, and how. */
export interface WorkspaceReachRoot {
  path: string;
  access: "read" | "write";
  origin: "cwd" | "read_paths" | "write_paths" | "write_files";
}

export interface WorkspaceReach {
  unconfined: boolean;
  roots: WorkspaceReachRoot[];
}

async function fetchWorkspaceEnvironment(conversationId: string): Promise<WorkspaceEnvironment> {
  const res = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(conversationId)}/resources/environments/${DEFAULT_ENVIRONMENT_ID}`,
  );
  if (res.status === 404) {
    return { available: false, root: null, home: null, reachable: null };
  }
  if (await isRunnerNotConnected(res)) {
    throw new RunnerOfflineError();
  }
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
  const json = (await res.json()) as {
    metadata?: { root?: string; home?: string; reachable?: WorkspaceReach };
  };
  const root = json.metadata?.root ?? null;
  const home = json.metadata?.home ?? null;
  return {
    available: root !== null,
    root,
    home,
    reachable: json.metadata?.reachable ?? null,
  };
}

/**
 * Fetch the default environment resource for a session.
 *
 * Returns the workspace root path from the environment's metadata, or
 * ``null`` when the runner has no filesystem configured for this session
 * (``metadata.root`` absent in the 200 response).
 */
export function useWorkspaceEnvironment(
  rawConversationId: string | undefined,
  options: WorkspaceQueryOptions = {},
) {
  // A `temp:*` id (navigate-first new-chat window) has no server workspace —
  // normalize to undefined so nothing (env, and the changed/all-files queries
  // that gate on its result) hits `/v1/sessions/temp:*/resources/*`.
  const conversationId = isTempConvId(rawConversationId) ? undefined : rawConversationId;
  const serveable = useWorkspaceServeable(conversationId);
  const retry = useRunnerOfflineRetry(useRunnerRecovering(conversationId));
  return useQuery({
    queryKey: ["workspace-environment", conversationId],
    queryFn: () => fetchWorkspaceEnvironment(conversationId!),
    enabled: (options.enabled ?? true) && !!conversationId && serveable !== false,
    retry,
    retryDelay: runnerOfflineRetryDelay,
    staleTime: 60_000,
  });
}

/**
 * Fetch the contents of a specific workspace directory on demand.
 *
 * Used by the folder tree view to lazily load subdirectory children
 * when the user expands a directory node.  The query is disabled when
 * `dirPath` is null (collapsed or not yet requested).
 */
export function useWorkspaceDirectory(
  conversationId: string | undefined,
  dirPath: string | null,
  location = "",
) {
  const serveable = useWorkspaceServeable(conversationId);
  const retry = useFolderListingRetry();
  return useQuery({
    ...workspaceDirectoryQuery(conversationId ?? "", dirPath ?? "", location),
    retry,
    enabled: !!conversationId && !!dirPath && serveable !== false,
  });
}

/** The query for one directory's listing, shared by the tree and prefetch so they share a cache. */
export function workspaceDirectoryQuery(
  conversationId: string,
  dirPath: string,
  location = "",
  refreshToken = 0,
  hideIgnored = false,
) {
  return {
    queryKey: [
      "workspace-dir",
      conversationId,
      dirPath,
      location,
      ...(refreshToken === 0 ? [] : [refreshToken]),
      ...ignoredKey(hideIgnored),
    ],
    queryFn: ({ signal }: { signal: AbortSignal }) =>
      fetchWorkspaceDirectory(conversationId, dirPath, location, hideIgnored, signal),
    staleTime: 5_000,
  };
}

/** A query client's default `retry`: a count, a yes/no, a decision per failure, or unset. */
type ClientRetry = NonNullable<DefaultOptions<Error>["queries"]>["retry"];

/**
 * A folder listing's `retry` option: a refusal, such as a folder outside the session's reach,
 * answers the same way every time, so it shows at once. Anything another attempt might change
 * (a server or network failure, throttling) follows the client's own retry policy.
 *
 * @param clientRetry - The query client's default `retry`; `undefined` is TanStack's 3 tries.
 */
export function folderListingRetry(
  clientRetry: ClientRetry,
): (failureCount: number, error: Error) => boolean {
  return (failureCount, error) => {
    if (!isRetryableRequestError(error)) return false;
    if (typeof clientRetry === "function") return clientRetry(failureCount, error);
    if (typeof clientRetry === "number") return failureCount < clientRetry;
    return clientRetry ?? failureCount < 3;
  };
}

/**
 * Why a folder listing was refused, e.g. that the folder is outside what the session can open,
 * or `null` for a failure another attempt might change, whose status line says nothing useful.
 */
export function folderListingRefusal(error: Error | null | undefined): string | null {
  return error && !isRetryableRequestError(error) ? error.message : null;
}

/** {@link folderListingRetry} over the current query client's default. */
export function useFolderListingRetry(): (failureCount: number, error: Error) => boolean {
  const clientRetry: ClientRetry = useQueryClient().getDefaultOptions().queries?.retry;
  return useMemo(() => folderListingRetry(clientRetry), [clientRetry]);
}

/** How many entries of one folder the breadcrumb picker reads, a page at a time. */
export const FOLDER_PICKER_ENTRY_LIMIT = 5_000;
const FOLDER_PAGE_SIZE = 1000;

/** A folder's entries in name order, and whether more lie past them. */
export interface WorkspaceFolderListing {
  entries: WorkspaceFile[];
  hasMore: boolean;
}

/**
 * Read a folder page by page, up to `limit` entries, keeping whether more remain.
 *
 * :param dirPath: The folder, relative to `location`; ``""`` for `location` itself.
 * :param location: The browse location entries are addressed from, ``""`` for the root.
 */
export async function fetchWorkspaceFolderListing(
  conversationId: string,
  dirPath: string,
  location = "",
  limit = FOLDER_PICKER_ENTRY_LIMIT,
): Promise<WorkspaceFolderListing> {
  const target = joinBrowseLocation(location, dirPath);
  const viaApi = await listViaWorkspaceApi(conversationId, target, limit);
  if (viaApi) {
    return { entries: mapFilesystemEntries(viaApi, target, dirPath), hasMore: viaApi.has_more };
  }
  const params = new URLSearchParams({ order: "asc" });
  const base = browseLocationBase(target);
  if (base) params.set("base", base);
  const url = `/v1/sessions/${encodeURIComponent(conversationId)}/resources/environments/${DEFAULT_ENVIRONMENT_ID}/filesystem/${browseLocationSegment(target)}`;
  const entries: WorkspaceFile[] = [];
  let after: string | null = null;
  // Each page needs the cursor the previous one returned.
  /* oxlint-disable no-await-in-loop */
  while (entries.length < limit) {
    params.set("limit", String(Math.min(FOLDER_PAGE_SIZE, limit - entries.length)));
    if (after) params.set("after", after);
    const res = await authenticatedFetch(`${url}?${params}`);
    if (!res.ok) throw await apiErrorFromResponse(res);
    const body = (await res.json()) as FilesystemListResponse;
    entries.push(...mapFilesystemEntries(body, target, dirPath));
    if (!body.has_more) return { entries, hasMore: false };
    // A cursor that doesn't move would loop; say more remain instead.
    if (!body.data.length || !body.last_id || body.last_id === after) break;
    after = body.last_id;
  }
  /* oxlint-enable no-await-in-loop */
  return { entries, hasMore: true };
}

/** The breadcrumb picker's query for one folder, read to {@link FOLDER_PICKER_ENTRY_LIMIT}. */
export function workspaceFolderListingQuery(
  conversationId: string,
  dirPath: string,
  location = "",
) {
  return {
    queryKey: ["workspace-folder-listing", conversationId, dirPath, location],
    queryFn: () => fetchWorkspaceFolderListing(conversationId, dirPath, location),
    staleTime: 5_000,
  };
}

/** One expanded lazy directory's fetched children + load/error state. */
export interface DirectoryResult {
  data: WorkspaceFile[] | undefined;
  isLoading: boolean;
  isError: boolean;
  /** Why the listing failed, when it did. */
  error?: Error | null;
}

/**
 * Batched form of {@link useWorkspaceDirectory}: subscribe to the listings of
 * many expanded lazy directories at once, keyed by path.
 *
 * The virtualized tree flattens the visible node list from a central place, so
 * it can't call one hook per rendered row (rows come and go with scrolling, and
 * a scrolled-off row unmounting would drop its fetch). Fetching here — once,
 * for every currently-expanded lazy dir — keeps the queries alive regardless of
 * which rows are windowed in, and shares the same cache entries as the singular
 * hook (identical query keys).
 */
export function useWorkspaceDirectories(
  conversationId: string | undefined,
  dirPaths: string[],
  location = "",
  refreshToken = 0,
  hideIgnored = false,
): Map<string, DirectoryResult> {
  const serveable = useWorkspaceServeable(conversationId);
  const enabled = !!conversationId && serveable !== false;
  const queryClient = useQueryClient();
  const retry = useFolderListingRetry();
  // `combine` lets TanStack memoize the assembled Map. Its recompute gate is a
  // reference check on the combine fn (`combine !== lastCombine`), so the
  // callback must be stable — an inline closure is a fresh fn every render and
  // defeats the gate, rebuilding the Map (and re-running the tree's flatten
  // memo + widening effect) on every render, including every scroll frame.
  // Keyed on `dirPaths`, which the caller holds stable at its widening fixpoint.
  const combine = useCallback(
    (
      results: {
        data?: WorkspaceFile[];
        isLoading: boolean;
        isError: boolean;
        error: Error | null;
      }[],
    ) => {
      const map = new Map<string, DirectoryResult>();
      dirPaths.forEach((dirPath, i) => {
        map.set(dirPath, {
          data: results[i]?.data,
          isLoading: results[i]?.isLoading ?? false,
          isError: results[i]?.isError ?? false,
          error: results[i]?.error ?? null,
        });
      });
      return map;
    },
    [dirPaths],
  );
  return useQueries({
    queries: dirPaths.map((dirPath) => ({
      ...workspaceDirectoryQuery(
        conversationId ?? "",
        dirPath,
        location,
        refreshToken,
        hideIgnored,
      ),
      // useQueries starts a fresh observer per key, so the folder's other listing comes from
      // the cache: showing or hiding ignored files keeps its rows up meanwhile.
      placeholderData: () =>
        queryClient.getQueryData<WorkspaceFile[]>(
          workspaceDirectoryQuery(
            conversationId ?? "",
            dirPath,
            location,
            refreshToken,
            !hideIgnored,
          ).queryKey,
        ),
      retry,
      enabled,
    })),
    combine,
  });
}
