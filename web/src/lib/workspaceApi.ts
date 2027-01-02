// Client for the workspace API (`omnigent.api.workspace.v1alpha1`), which reads
// and searches a session's workspace files through its host; see viaWorkspaceApi.

import { Code, ConnectError, createClient, type Client } from "@connectrpc/connect";
import { createConnectTransport } from "@connectrpc/connect-web";
import { base64Encode } from "@bufbuild/protobuf/wire";
import type { MessageInitShape } from "@bufbuild/protobuf";
import {
  ComparisonKind,
  ContentEncoding,
  EntryType,
  FileSearchMode,
  FileSearchSource,
  NestedRepositoryHandling,
  SearchOrder,
  WorkspaceService,
  type ComparisonSchema,
  type Entry,
  type FileMetadata,
  type ListBranchCommitsResponse,
  type ListRepositoryRefsResponse,
  type ListWorkingCopyChangesResponse,
  type ResolveRepositoryContextResponse,
  type WorkingCopyBase,
  PullRequestFailureSchema,
} from "@/gen/omnigent/api/workspace/v1alpha1/workspace_pb";
import type { FileContentResponse } from "@/hooks/useFileContent";
import { ApiError } from "@/lib/apiError";
import type { ContentSearchResult } from "@/lib/contentSearch";
import type { RevisionSpec } from "@/lib/customComparison";
import { getCachedServerInfo, isFeatureEnabled } from "@/lib/capabilities";
import { authenticatedFetch } from "@/lib/identity";
import { splitGlobList } from "@/lib/globList";
import { workspaceSocketBridge, type WorkspaceSocketRequest } from "@/lib/nativeBridge";
import { type Route, workspaceRoutesFor } from "@/lib/workspaceRoutes";

export type WorkspaceClient = Client<typeof WorkspaceService>;
export type { Route };
export type Method = keyof typeof WorkspaceService.method;
/** What a Git comparison compares; see `Comparison` in workspace.proto. */
export type ComparisonInit = MessageInitShape<typeof ComparisonSchema>;

/** The server's grant to read one session's workspace from its host's socket. */
interface DirectGrant {
  hostId: string;
  socketPath: string;
  token: string;
  /** When the host stops accepting the token, in this machine's clock (the host's). */
  expiresAtMs: number;
}

/** A session's grant request, and the grant once it arrives. */
interface GrantEntry {
  pending: Promise<DirectGrant>;
  grant?: DirectGrant;
}

// Renew a grant this long before the host would refuse it.
const GRANT_RENEW_MARGIN_MS = 30_000;
// A grant request that takes longer is abandoned, so the next read asks again.
const GRANT_TIMEOUT_MS = 10_000;
// A route that failed for a session is skipped for this long, then tried again.
const ROUTE_RETRY_MS = 5 * 60_000;
// Answers about the request itself, not failures of the route that carried it.
const ANSWER_CODES: ReadonlySet<Code> = new Set([Code.NotFound, Code.InvalidArgument]);
// Also answers for reads refused on the file's current state, e.g. a moved base.
const FILE_STATE_ANSWER_CODES: ReadonlySet<Code> = new Set([
  ...ANSWER_CODES,
  Code.FailedPrecondition,
]);
// The host is briefly away, e.g. reconnecting: try the next route, keep this one.
const TRANSIENT_CODES = new Set([Code.Unavailable]);
// Every host with the workspace API serves these, so they need no capability check.
const BASELINE_METHODS = new Set<Method>(["listDirectory", "readFile"]);
// A capability check that takes longer is abandoned, failing the route.
const CAPABILITIES_TIMEOUT_MS = 10_000;

/** A route's answer to GetCapabilities, shared by the calls that wait for it. */
interface CapabilitiesEntry {
  pending: Promise<ReadonlySet<string>>;
  expiresAtMs: number;
}

const grants = new Map<string, GrantEntry>();
const failedUntil = new Map<string, number>();
// Kept apart from grants, which a failed direct call drops.
const capabilities = new Map<string, CapabilitiesEntry>();
const unsupportedUntil = new Map<string, number>();

/** A failed direct route is retried as soon as a read brings an SSH alias it didn't have. */
/**
 * A method's answer the client can't use, e.g. a stream cut short: the route
 * skips that method for a while and keeps serving the rest.
 */
class UnusableAnswerError extends Error {}

function routeKey(route: Route, sessionId: string, sshTarget?: string | null): string {
  return route === "direct" ? `direct:${sessionId}:${sshTarget ?? ""}` : `${route}:${sessionId}`;
}

function routesFor(sessionId: string, sshTarget?: string | null): Route[] {
  return enabledWorkspaceRoutes().filter(
    (route) => (failedUntil.get(routeKey(route, sessionId, sshTarget)) ?? 0) <= Date.now(),
  );
}

function sessionPath(sessionId: string): string {
  return `/v1/sessions/${encodeURIComponent(sessionId)}/workspace`;
}

/** Settle with `promise`, or reject as soon as `signal` aborts. */
function abortable<T>(promise: Promise<T>, signal?: AbortSignal | null): Promise<T> {
  if (!signal) return promise;
  if (signal.aborted) return Promise.reject(signal.reason);
  return new Promise<T>((resolve, reject) => {
    const onAbort = () => reject(signal.reason);
    signal.addEventListener("abort", onAbort, { once: true });
    void promise.then(resolve, reject).finally(() => signal.removeEventListener("abort", onAbort));
  });
}

async function requestGrant(sessionId: string): Promise<DirectGrant> {
  const res = await authenticatedFetch(`${sessionPath(sessionId)}/direct-access`, {
    method: "POST",
    signal: AbortSignal.timeout(GRANT_TIMEOUT_MS),
  });
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
  const body = (await res.json()) as {
    host_id: string;
    socket_path: string;
    token: string;
    expires_at: number;
  };
  return {
    hostId: body.host_id,
    socketPath: body.socket_path,
    token: body.token,
    expiresAtMs: body.expires_at * 1000,
  };
}

/** The session's current grant; concurrent reads share one request for it. */
function directGrant(sessionId: string): Promise<DirectGrant> {
  const cached = grants.get(sessionId);
  if (cached && (!cached.grant || cached.grant.expiresAtMs - GRANT_RENEW_MARGIN_MS > Date.now())) {
    return cached.pending;
  }
  const entry: GrantEntry = { pending: requestGrant(sessionId) };
  entry.pending.then(
    (grant) => {
      entry.grant = grant;
    },
    () => {
      if (grants.get(sessionId) === entry) grants.delete(sessionId);
    },
  );
  grants.set(sessionId, entry);
  return entry.pending;
}

function directClient(
  grant: DirectGrant,
  send: (request: WorkspaceSocketRequest) => Promise<{
    status: number;
    headers: Record<string, string>;
    body: Uint8Array;
  }>,
  sshTarget?: string | null,
): WorkspaceClient {
  return createClient(
    WorkspaceService,
    createConnectTransport({
      // Only the path reaches the socket; the shell picks the socket.
      baseUrl: "http://workspace.socket",
      useBinaryFormat: true,
      fetch: async (input, init) => {
        const headers = Object.fromEntries(new Headers(init?.headers).entries());
        headers.authorization = `Bearer ${grant.token}`;
        // The shell can't cancel its call, so a cancelled read just stops waiting.
        const response = await abortable(
          send({
            hostId: grant.hostId,
            ...(sshTarget ? { sshTarget } : {}),
            socketPath: grant.socketPath,
            path: new URL(String(input)).pathname,
            headers,
            body: (init?.body as Uint8Array | undefined) ?? new Uint8Array(),
          }),
          init?.signal,
        );
        return new Response(response.body as Uint8Array<ArrayBuffer>, {
          status: response.status,
          headers: response.headers,
        });
      },
    }),
  );
}

function serverClient(sessionId: string): WorkspaceClient {
  return createClient(
    WorkspaceService,
    createConnectTransport({
      baseUrl: sessionPath(sessionId),
      useBinaryFormat: true,
      // Session-scoped, so it rides the host's routing key like the file routes.
      fetch: (input, init) => authenticatedFetch(input, init),
    }),
  );
}

async function callOn<T>(
  route: Route,
  sessionId: string,
  call: (client: WorkspaceClient) => Promise<T>,
  signal?: AbortSignal,
  sshTarget?: string | null,
  answerCodes: ReadonlySet<Code> = ANSWER_CODES,
): Promise<T> {
  if (route === "server") return call(serverClient(sessionId));
  const send = workspaceSocketBridge();
  if (!send) throw new Error("The desktop shell can't reach local sockets");
  const pending = directGrant(sessionId);
  try {
    const grant = await abortable(pending, signal);
    return await call(directClient(grant, send, sshTarget));
  } catch (error) {
    // The host accepted the token if it answered about the request or method, unless
    // the token predates a pull request the session has linked since.
    const answered =
      error instanceof ConnectError &&
      (answerCodes.has(error.code) || error.code === Code.Unimplemented) &&
      !pullRequestNotGranted(error);
    // Drop only the grant this read used; a parallel read may have renewed it.
    if (!answered && !signal?.aborted && grants.get(sessionId)?.pending === pending) {
      grants.delete(sessionId);
    }
    throw error;
  }
}

/** The proto's method name, e.g. "SearchFiles", as GetCapabilities lists it. */
function capabilityName(method: Method): string {
  return WorkspaceService.method[method].name;
}

/**
 * The methods a route's host serves. Concurrent calls share one check, which
 * runs on its own deadline so that one caller cancelling can't fail it for the rest.
 */
function routeCapabilities(
  route: Route,
  sessionId: string,
  sshTarget?: string | null,
): Promise<ReadonlySet<string>> {
  const key = routeKey(route, sessionId, sshTarget);
  const cached = capabilities.get(key);
  if (cached && cached.expiresAtMs > Date.now()) return cached.pending;
  const entry: CapabilitiesEntry = {
    pending: callOn(
      route,
      sessionId,
      async (client) => {
        const controller = new AbortController();
        const deadline = setTimeout(() => controller.abort(), CAPABILITIES_TIMEOUT_MS);
        try {
          const response = await client.getCapabilities({}, { signal: controller.signal });
          return new Set(response.capabilities);
        } catch (error) {
          // A host without the capability query serves only the baseline methods.
          if (error instanceof ConnectError && error.code === Code.Unimplemented) {
            return new Set<string>();
          }
          throw error;
        } finally {
          clearTimeout(deadline);
        }
      },
      undefined,
      sshTarget,
    ),
    expiresAtMs: Date.now() + ROUTE_RETRY_MS,
  };
  entry.pending.catch(() => {
    if (capabilities.get(key) === entry) capabilities.delete(key);
  });
  capabilities.set(key, entry);
  return entry.pending;
}

const NO_CAPABILITIES: ReadonlySet<string> = new Set();
// Failures of the route that carried GetCapabilities, not answers from its host.
const ROUTE_FAILURE_CODES: ReadonlySet<Code> = new Set([
  Code.Unavailable,
  Code.Canceled,
  Code.DeadlineExceeded,
  Code.Unauthenticated,
  Code.Unknown,
]);

/**
 * A route's capabilities for a baseline method that only uses optional features: a host
 * that answers GetCapabilities with an error still serves the method, just without them,
 * for as long as an Unimplemented answer would be kept. A route that can't be reached
 * fails, so the caller moves on to the next one.
 */
async function optionalCapabilities(
  route: Route,
  sessionId: string,
  sshTarget: string | null | undefined,
  signal: AbortSignal | undefined,
): Promise<ReadonlySet<string>> {
  try {
    return await abortable(routeCapabilities(route, sessionId, sshTarget), signal);
  } catch (error) {
    signal?.throwIfAborted();
    if (!(error instanceof ConnectError) || ROUTE_FAILURE_CODES.has(error.code)) throw error;
    capabilities.set(routeKey(route, sessionId, sshTarget), {
      pending: Promise.resolve(NO_CAPABILITIES),
      expiresAtMs: Date.now() + ROUTE_RETRY_MS,
    });
    return NO_CAPABILITIES;
  }
}

function concat(chunks: Uint8Array[]): Uint8Array {
  const bytes = new Uint8Array(chunks.reduce((total, chunk) => total + chunk.length, 0));
  let offset = 0;
  for (const chunk of chunks) {
    bytes.set(chunk, offset);
    offset += chunk.length;
  }
  return bytes;
}

/** A file stream's messages: metadata first, then the bytes in order. */
type FileMessages = AsyncIterable<{ metadata?: FileMetadata; data: Uint8Array }>;

/** Collect a ReadFile or ReadBaseFile stream into the REST file payload. */
async function collectFile(path: string, messages: FileMessages): Promise<FileContentResponse> {
  let metadata: FileMetadata | undefined;
  const chunks: Uint8Array[] = [];
  for await (const message of messages) {
    metadata ??= message.metadata;
    chunks.push(message.data);
  }
  if (!metadata) throw new ConnectError("The workspace API sent no file metadata", Code.Internal);
  const bytes = concat(chunks);
  // The same payload the REST route sends, so every viewer reads it unchanged.
  const text = metadata.encoding === ContentEncoding.UTF8;
  return {
    object: "session.environment.filesystem.file_content",
    path,
    content_type: metadata.contentType || null,
    encoding: text ? "utf-8" : "base64",
    // Keep a leading BOM, as REST does.
    content: text
      ? new TextDecoder("utf-8", { ignoreBOM: true }).decode(bytes)
      : base64Encode(bytes),
    bytes: Number(metadata.size),
    truncated: metadata.truncated,
  };
}

/** One directory entry, in the REST listing's shape. */
export interface ListedEntry {
  id: string;
  name: string;
  path: string;
  type: "file" | "directory";
  bytes: number | null;
  modified_at: number | null;
  /** The deepest directory of a single-child chain, when the host reports it. */
  leaf_directory_path?: string;
  /** Git ignores the entry, as a host offering the "gitignore" feature reports. */
  ignored?: true;
}

/** How a directory is listed. */
export interface ListDirectoryOptions {
  signal?: AbortSignal;
  /** Leave out entries Git ignores, where the host can tell; others list them all. */
  hideIgnored?: boolean;
  /** Ask the host to report each single-folder chain's end, where it offers that. */
  collapseSingleChildDirectories?: boolean;
}

const LIST_PAGE_SIZE = 1000;
/** The ListDirectory feature that fills each entry's `leaf_directory_path`. */
const DIRECTORY_CHAINS = "list_directory.collapse_single_child_directories";
/** The ListDirectory feature that marks, and can leave out, what Git ignores. */
const IGNORED_FEATURE = "gitignore";

async function listDirectory(
  client: WorkspaceClient,
  path: string,
  maxEntries: number,
  { signal, hideIgnored = false, collapseSingleChildDirectories = false }: ListDirectoryOptions,
): Promise<{ data: ListedEntry[]; hasMore: boolean }> {
  const data: ListedEntry[] = [];
  // A host whose token's entry was deleted starts its listing over, resending what it gave.
  const held = new Set<string>();
  let pageToken = "";
  // A host that hands back a token already asked for is cycling; stop before asking again.
  const requested = new Set<string>();
  // Each page needs the token the previous one returned.
  /* oxlint-disable no-await-in-loop */
  do {
    requested.add(pageToken);
    const page = await client.listDirectory(
      {
        path,
        pageSize: Math.min(LIST_PAGE_SIZE, maxEntries - data.length),
        pageToken,
        collapseSingleChildDirectories,
        hideIgnored,
      },
      { signal },
    );
    // A page ending on a token already asked for resends one the listing holds; stop before keeping it.
    if (page.nextPageToken && requested.has(page.nextPageToken)) break;
    const fresh = page.entries.filter((entry) => !held.has(entry.path));
    for (const entry of fresh) held.add(entry.path);
    data.push(...fresh.map(listedEntry));
    pageToken = page.nextPageToken;
    // A page that adds nothing would never end the listing; report the rest as more.
    if (fresh.length === 0) break;
  } while (pageToken && data.length < maxEntries);
  /* oxlint-enable no-await-in-loop */
  // A host may ignore the page size; keep to the caller's limit and report the rest as more.
  const overLimit = data.length > maxEntries;
  if (overLimit) data.length = maxEntries;
  return { data, hasMore: overLimit || pageToken !== "" };
}

interface CallOptions {
  signal?: AbortSignal;
  sshTarget?: string | null;
  /** Optional features of `method` the call relies on, e.g. "search_files.substring". */
  features?: readonly string[];
  /** Optional features the call uses when the route's host lists them; `call` is told which. */
  usesFeatures?: readonly string[];
  /** Codes that answer the request rather than fail the route. */
  answerCodes?: ReadonlySet<Code>;
  /** Throw an answer to the caller, for methods REST can't answer instead. */
  throwAnswers?: boolean;
  /**
   * A failure sets only this method aside on the route, for an optional method whose caller
   * reads another way, so a slow or failed answer doesn't stop the route's other reads.
   */
  setsAsideOnly?: boolean;
}

/**
 * Call the workspace API on the first route that works, or return null so the
 * caller uses REST.
 *
 * Tries the host's local socket first (desktop shell only, with a short-lived
 * token the server grants the session's owner), then the server. A route that
 * fails is skipped for the session for a while. A route whose host doesn't
 * serve `method`, or gives an answer the client can't use, is skipped for that
 * method only, so the host keeps serving the rest. An error answer also
 * returns null, since REST reports it in the shape callers expect, unless
 * `throwAnswers` is set.
 */
async function viaWorkspaceApi<T>(
  sessionId: string,
  method: Method,
  call: (client: WorkspaceClient, served: ReadonlySet<string>) => Promise<T>,
  {
    signal,
    sshTarget,
    features = [],
    usesFeatures = [],
    answerCodes = ANSWER_CODES,
    throwAnswers = false,
    setsAsideOnly = false,
  }: CallOptions = {},
): Promise<T | null> {
  const checked = !BASELINE_METHODS.has(method) || features.length > 0;
  // Each route's attempt must finish before the next is tried.
  /* oxlint-disable no-await-in-loop */
  for (const route of routesFor(sessionId, sshTarget)) {
    const key = routeKey(route, sessionId, sshTarget);
    const unsupportedKey = `${key}:${method}`;
    if ((unsupportedUntil.get(unsupportedKey) ?? 0) > Date.now()) continue;
    try {
      let served: ReadonlySet<string> = NO_CAPABILITIES;
      if (checked) {
        served = await abortable(routeCapabilities(route, sessionId, sshTarget), signal);
        const required = [capabilityName(method), ...features];
        if (!required.every((name) => served.has(name))) continue;
      } else if (usesFeatures.length > 0) {
        served = await optionalCapabilities(route, sessionId, sshTarget, signal);
      }
      return await callOn(
        route,
        sessionId,
        (client) => call(client, served),
        signal,
        sshTarget,
        answerCodes,
      );
    } catch (error) {
      signal?.throwIfAborted();
      if (error instanceof UnusableAnswerError) {
        unsupportedUntil.set(unsupportedKey, Date.now() + ROUTE_RETRY_MS);
        continue;
      }
      const code = error instanceof ConnectError ? error.code : null;
      if (code !== null && answerCodes.has(code)) {
        if (throwAnswers) throw error;
        return null;
      }
      if (code !== null && TRANSIENT_CODES.has(code)) continue;
      // A restarted host refuses the old token; the next read gets a new one.
      if (route === "direct" && code === Code.Unauthenticated) {
        // A restarted host may serve other methods, so its capabilities are read again.
        capabilities.delete(key);
        continue;
      }
      // The host listed a method it doesn't serve, e.g. one the server turned off.
      if ((checked && code === Code.Unimplemented) || setsAsideOnly) {
        unsupportedUntil.set(unsupportedKey, Date.now() + ROUTE_RETRY_MS);
        continue;
      }
      failedUntil.set(key, Date.now() + ROUTE_RETRY_MS);
    }
  }
  /* oxlint-enable no-await-in-loop */
  return null;
}

/**
 * List a workspace directory through the workspace API, in the REST listing's
 * shape and order (ascending by path), reading pages up to `maxEntries`. Where the
 * route's host offers it, each directory whose only entry is a directory carries the
 * end of that chain as `leaf_directory_path`, so the tree shows "a/b/c" on one row.
 *
 * :param sessionId: The session whose workspace to list.
 * :param path: Workspace-relative directory, ``""`` for the root.
 * :param maxEntries: Stop after this many entries, e.g. ``1000``; must be positive.
 * :param options: ``hideIgnored`` leaves out what Git ignores, where the host can tell.
 * :returns: The entries, whether more remain and whether Git-ignored ones were left
 *     out, or null when the caller should list through REST (see :func:`readFileViaWorkspaceApi`).
 */
export function listDirectoryViaWorkspaceApi(
  sessionId: string,
  path: string,
  maxEntries: number,
  signal?: AbortSignal,
  { hideIgnored = false }: Omit<ListDirectoryOptions, "signal"> = {},
): Promise<{ data: ListedEntry[]; hasMore: boolean; ignoredHidden?: true } | null> {
  // The host reads a page size of 0 as its default, so a 0 limit would still return entries.
  if (!(maxEntries > 0)) return Promise.reject(new RangeError("maxEntries must be positive"));
  return viaWorkspaceApi(
    sessionId,
    "listDirectory",
    async (client, served) => {
      // Only a host offering the feature leaves ignored entries out; others list them all.
      const ignoredHidden = hideIgnored && served.has(IGNORED_FEATURE);
      const listed = await listDirectory(client, path, maxEntries, {
        signal,
        hideIgnored: ignoredHidden,
        collapseSingleChildDirectories: served.has(DIRECTORY_CHAINS),
      });
      return ignoredHidden ? { ...listed, ignoredHidden: true as const } : listed;
    },
    { signal, usesFeatures: [DIRECTORY_CHAINS, ...(hideIgnored ? [IGNORED_FEATURE] : [])] },
  );
}

// The host's reader says this only when it holds the session's workspace and the path
// isn't a readable regular file there. Any other NotFound, e.g. "The session's workspace
// is not on this host", or a host that words it differently, still falls back to REST.
const MISSING_FILE = /^Path .+ not found$/;

/**
 * Read a workspace file through the workspace API, on the first route that
 * works (see :func:`viaWorkspaceApi`).
 *
 * :param sessionId: The session whose workspace to read.
 * :param path: Workspace-relative path, e.g. ``"src/main.py"``.
 * :param sshTarget: An SSH alias the desktop may try for a host on another
 *     machine it has no destination for, e.g. from the host's provider.
 * :returns: The REST route's payload, or null when the caller should read
 *     through REST: no route is enabled or working, or the API answered with
 *     any other error, e.g. a link out of the workspace, which REST may follow
 *     for the owner, or a workspace the host doesn't hold, which the runner may.
 * :raises ApiError: 404 when the host holds the workspace but not the file.
 *     REST reads that same workspace on that host, so asking it would cost a
 *     second trip for the same 404.
 */
export async function readFileViaWorkspaceApi(
  sessionId: string,
  path: string,
  signal?: AbortSignal,
  sshTarget?: string | null,
): Promise<FileContentResponse | null> {
  try {
    return await viaWorkspaceApi(
      sessionId,
      "readFile",
      (client) => collectFile(path, client.readFile({ path }, { signal })),
      { signal, sshTarget, throwAnswers: true },
    );
  } catch (error) {
    if (!(error instanceof ConnectError)) throw error;
    // REST answers a missing file with this status and text, so callers see the same error.
    if (error.code === Code.NotFound && MISSING_FILE.test(error.rawMessage)) {
      throw new ApiError("404 Not Found", 404, null);
    }
    return null;
  }
}

function listedEntry(entry: Entry): ListedEntry {
  return {
    // The REST listing's entry id is its path.
    id: entry.path,
    name: entry.name,
    path: entry.path,
    type: entry.type === EntryType.DIRECTORY ? "directory" : "file",
    bytes: entry.size === undefined ? null : Number(entry.size),
    modified_at: entry.modifyTime ? Number(entry.modifyTime.seconds) : null,
    ...(entry.leafDirectoryPath ? { leaf_directory_path: entry.leafDirectoryPath } : {}),
    ...(entry.ignored ? { ignored: true as const } : {}),
  };
}

/** File search matches, in the REST search's shape. */
export interface FoundEntries {
  /** Paths relative to the searched directory, as the REST search reports them. */
  data: ListedEntry[];
  /** The search returned its limit, so more entries may match. */
  hasMore: boolean;
  /** Some files weren't searched, so a missing file may still exist. */
  truncated: boolean;
}

/**
 * Whether a search left out files its source covers. Git's index never lists untracked files,
 * so an index-only search leaving them out is complete; a failed untracked listing isn't.
 */
function leftFilesOut(response: {
  indexIncomplete: boolean;
  untrackedUnavailable: boolean;
  source: FileSearchSource;
}): boolean {
  const untrackedLeftOutByChoice = response.source === FileSearchSource.GIT_INDEX;
  return response.indexIncomplete || (response.untrackedUnavailable && !untrackedLeftOutByChoice);
}

export interface FileSearchOptions {
  /** Workspace-relative directory to search under, ``""`` for the root. */
  path: string;
  /** Comma-separated globs, e.g. ``"*.{js,ts}, src/**"``. */
  include: string;
  exclude: string;
  /** Maximum entries, 1 to 500. */
  limit: number;
  /** Search what Git ignores too, as REST does; only when searching the working tree. */
  includeGitIgnored?: boolean;
  /**
   * Search only Git's index, never walking the disk, so a large checkout answers at once:
   * untracked and ignored files are left out, and the result says files may be missing.
   * Otherwise the working tree is searched, untracked files included.
   */
  indexedOnly?: boolean;
}

/**
 * Search workspace file and directory paths through the workspace API, with
 * the REST ``/search`` route's case-insensitive substring match.
 *
 * :param query: Substring of an entry's path; not blank.
 * :returns: The matches, or null when the caller should search through REST:
 *     see :func:`viaWorkspaceApi`, or the host's file list is still being built.
 */
export function searchFilesViaWorkspaceApi(
  sessionId: string,
  query: string,
  {
    path,
    include,
    exclude,
    limit,
    includeGitIgnored = true,
    indexedOnly = false,
  }: FileSearchOptions,
  signal?: AbortSignal,
): Promise<FoundEntries | null> {
  return viaWorkspaceApi(
    sessionId,
    "searchFiles",
    async (client) => {
      const response = await client.searchFiles(
        {
          query,
          mode: FileSearchMode.SUBSTRING,
          maximumResults: limit,
          path,
          include: splitGlobList(include),
          exclude: splitGlobList(exclude),
          // Named either way: a host's default is Git's index alone.
          source: indexedOnly ? FileSearchSource.GIT_INDEX : FileSearchSource.WORKING_TREE,
          // The REST search walks ignored files too, so by default they stay findable.
          includeGitIgnored,
        },
        { signal },
      );
      // The file list is still being built: REST answers now instead of a partial list.
      if (response.refreshing) return null;
      return {
        data: response.results.flatMap((result) =>
          result.entry ? [listedEntry(result.entry)] : [],
        ),
        hasMore: response.truncated,
        truncated: leftFilesOut(response),
      };
    },
    { signal, features: ["search_files.substring"] },
  );
}

export interface RankedWorkspaceFile {
  /** Path relative to the searched directory. */
  entry: ListedEntry;
  /** Higher is better; zero when a blank query lists files in path order. */
  score: number;
  /** UTF-16 indices of the path's matched characters, ascending, for highlighting. */
  matchedIndices: number[];
}

export interface RankedWorkspaceFiles {
  files: RankedWorkspaceFile[];
  /** More files matched than were returned. */
  hasMore: boolean;
  /** Some files weren't searched, so a missing file may still exist. */
  truncated: boolean;
}

export interface RankedFileSearchOptions {
  /** Workspace-relative directory to search under, ``""`` for the root. */
  path: string;
  /** Maximum files, 1 to 10,000. */
  limit: number;
  /** Also rank files Git ignores. */
  includeGitIgnored: boolean;
}

/**
 * Rank workspace files against a fuzzy query through the workspace API, best
 * first. A blank query lists files in path order, for a picker's first view.
 *
 * :returns: The files, or null when the caller should use another route: see
 *     :func:`viaWorkspaceApi`, or the host doesn't rank paths ("search_files.fuzzy",
 *     plus "search_files.browse" for a blank query), or its file list is being built.
 */
export function rankFilesViaWorkspaceApi(
  sessionId: string,
  query: string,
  { path, limit, includeGitIgnored }: RankedFileSearchOptions,
  signal?: AbortSignal,
): Promise<RankedWorkspaceFiles | null> {
  const blank = query.trim() === "";
  return viaWorkspaceApi(
    sessionId,
    "searchFiles",
    async (client) => {
      const response = await client.searchFiles(
        {
          query,
          mode: FileSearchMode.FUZZY,
          maximumResults: limit,
          path,
          includeGitIgnored,
          // Ranking is for typing, so it never waits on walking the disk.
          source: FileSearchSource.GIT_INDEX,
        },
        { signal },
      );
      if (response.refreshing) return null;
      return {
        files: response.results.flatMap((result) =>
          result.entry
            ? [
                {
                  entry: listedEntry(result.entry),
                  score: result.score,
                  matchedIndices: result.matchedIndices,
                },
              ]
            : [],
        ),
        hasMore: response.truncated,
        truncated: leftFilesOut(response),
      };
    },
    {
      signal,
      features: blank ? ["search_files.fuzzy", "search_files.browse"] : ["search_files.fuzzy"],
    },
  );
}

export interface TextSearchPriority {
  /** Workspace-relative files searched first, the most important first; 16 at most are used. */
  focusedPaths: string[];
  /** What changed folders are measured against; the last commit by default. */
  changedAgainst?: ComparisonKind;
}

export interface TextSearchOptions {
  caseSensitive: boolean;
  /** Read the query as a ripgrep regular expression. */
  regex: boolean;
  /** Comma-separated globs; an include also searches files ignore rules skip. */
  include: string;
  exclude: string;
  /**
   * Search these first, then the folders with the most changes, then the rest.
   * A host without "text_search_priority" ignores it and returns matches in walk order.
   */
  priority?: TextSearchPriority;
}

/**
 * Search workspace file contents through the workspace API, in the REST
 * content search's shape. The host streams matches; this collects them.
 *
 * :param query: One line, 1 to 4096 characters, and not blank.
 * :returns: The matches, or null when the caller should search through REST:
 *     content search is off, no route serves it, or the search is invalid,
 *     which REST reports with its own message.
 */
export function searchTextViaWorkspaceApi(
  sessionId: string,
  query: string,
  { caseSensitive, regex, include, exclude, priority }: TextSearchOptions,
  signal?: AbortSignal,
): Promise<ContentSearchResult | null> {
  const info = getCachedServerInfo() ?? "loading";
  // The direct route skips the server, so the server's switch is checked here.
  if (!isFeatureEnabled(info, "workspace_content_search")) return Promise.resolve(null);
  return viaWorkspaceApi(
    sessionId,
    "searchText",
    async (client) => {
      const result: ContentSearchResult = { matches: [], truncated: false, warning: null };
      let done = false;
      const stream = client.searchText(
        {
          query,
          caseSensitive,
          regularExpression: regex,
          include,
          exclude,
          ...(priority && {
            order: SearchOrder.PRIORITY,
            focusedPaths: priority.focusedPaths,
            changedAgainst: priority.changedAgainst,
          }),
        },
        { signal },
      );
      for await (const message of stream) {
        for (const match of message.matches) {
          result.matches.push({
            path: match.path,
            line: Number(match.line),
            column: match.column,
            text: match.text,
            match_start: match.matchStart,
            match_end: match.matchEnd,
          });
        }
        if (message.done) {
          done = true;
          result.truncated = message.truncated;
          result.warning = message.warning || null;
        }
      }
      // A stream cut short would pass for a complete answer.
      if (!done) throw new UnusableAnswerError("The content search ended early");
      return result;
    },
    { signal },
  );
}

// Git comparisons. Each returns null when no route serves the method, so the
// caller can say the comparison is unavailable. REST can't answer instead, so a
// request the host rejects throws its ConnectError, whose message says why.
const GIT_OPTIONS = { throwAnswers: true } as const;

/** The feature a request naming a repository folder needs; an older host would answer for the workspace. */
const REPOSITORY_FEATURE = "comparison.repository";

function repositoryFeatures(repository: string): string[] {
  return repository ? [REPOSITORY_FEATURE] : [];
}

/** The optional features a comparison relies on: a host may serve the method without them. */
function comparisonFeatures(comparison: ComparisonInit, repository: string): string[] {
  return [
    ...(comparison.kind === ComparisonKind.REVISIONS ? ["revision_comparison"] : []),
    ...repositoryFeatures(repository),
  ];
}

/**
 * Resolve a comparison's base and head commits. `repository`, a folder relative to the
 * workspace such as a worktree inside it, compares that repository; empty for the workspace.
 */
export function resolveWorkingCopyBaseViaWorkspaceApi(
  sessionId: string,
  comparison: ComparisonInit,
  signal?: AbortSignal,
  repository = "",
): Promise<WorkingCopyBase | null> {
  return viaWorkspaceApi(
    sessionId,
    "resolveWorkingCopyBase",
    async (client) => {
      const response = await client.resolveWorkingCopyBase({ comparison, repository }, { signal });
      if (!response.base) throw new UnusableAnswerError("The workspace API sent no base");
      return response.base;
    },
    { ...GIT_OPTIONS, signal, features: comparisonFeatures(comparison, repository) },
  );
}

/** List the files a comparison changes, with its resolved base; paths are `repository`'s. */
export function listWorkingCopyChangesViaWorkspaceApi(
  sessionId: string,
  comparison: ComparisonInit,
  signal?: AbortSignal,
  repository = "",
  nestedRepositories = NestedRepositoryHandling.AS_GITLINK,
): Promise<ListWorkingCopyChangesResponse | null> {
  return viaWorkspaceApi(
    sessionId,
    "listWorkingCopyChanges",
    // Every reader of this listing reads a snapshot's head side from the snapshot, so it
    // asks for one; a host without snapshots ignores the field and lists the working tree.
    // Only a caller that can list a nested repository another way asks to be told of one.
    (client) =>
      client.listWorkingCopyChanges(
        { comparison, repository, fromSnapshot: true, nestedRepositories },
        { signal },
      ),
    { ...GIT_OPTIONS, signal, features: comparisonFeatures(comparison, repository) },
  );
}

/** Lists working-copy comparisons from a snapshot commit instead of the working tree. */
export const WORKING_COPY_SNAPSHOT_FEATURE = "comparison.working_copy_snapshot";

/**
 * Whether the session's host lists the working copy from snapshot commits, so its
 * uncommitted changes come from the host rather than the runner's walk of the working tree.
 */
export async function servesWorkingCopySnapshotsViaWorkspaceApi(
  sessionId: string,
  signal?: AbortSignal,
): Promise<boolean> {
  const served = await viaWorkspaceApi(sessionId, "listWorkingCopyChanges", async () => true, {
    ...GIT_OPTIONS,
    signal,
    features: [WORKING_COPY_SNAPSHOT_FEATURE],
  });
  return served === true;
}

/** One file of a comparison's patch: its `diff --git` text, or none when over the host's limit. */
export interface ComparisonFilePatch {
  path: string;
  /** Null when the patch isn't UTF-8, or the file's patch is over the host's limit. */
  patch: string | null;
}

/** One page of a comparison's patch, and where the next one starts; empty when it's the last. */
export interface ComparisonPatchPage {
  files: ComparisonFilePatch[];
  nextStartAfter: string;
}

const patchText = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true });

/**
 * Read one page of the patch between two commits of a listed comparison.
 *
 * :returns: Null when no route's host serves the method, or the host refused this
 *     comparison, e.g. a snapshot no longer kept; the caller then reads files one by one.
 */
export function readComparisonPatchViaWorkspaceApi(
  sessionId: string,
  request: { base: string; head: string; startAfter: string; ignoreWhitespace: boolean },
  signal?: AbortSignal,
  repository = "",
): Promise<ComparisonPatchPage | null> {
  return viaWorkspaceApi(
    sessionId,
    "readComparisonPatch",
    async (client) => {
      const files: ComparisonFilePatch[] = [];
      let nextStartAfter: string | null = null;
      for await (const message of client.readComparisonPatch(
        { ...request, repository },
        { signal },
      )) {
        // Parts after the page's end, or a second end, make the page unusable.
        if (nextStartAfter !== null) throw new UnusableAnswerError("The patch page went on");
        if (message.part.case === "file") {
          const { path, patch, tooLarge } = message.part.value;
          let text: string | null = null;
          if (!tooLarge) {
            try {
              text = patchText.decode(patch);
            } catch {
              text = null; // not UTF-8: that file is read whole instead
            }
          }
          files.push({ path, patch: text });
        } else if (message.part.case === "page") {
          nextStartAfter = message.part.value.nextStartAfter;
        }
      }
      // Skips this method on the route only; its other reads keep it.
      if (nextStartAfter === null) throw new UnusableAnswerError("The patch page ended early");
      // The next page starts after this one's last file, or the caller could ask without end.
      if (nextStartAfter && nextStartAfter !== files.at(-1)?.path) {
        throw new UnusableAnswerError("The patch page's cursor isn't its last file");
      }
      return { files, nextStartAfter };
    },
    {
      signal,
      answerCodes: FILE_STATE_ANSWER_CODES,
      features: repositoryFeatures(repository),
      // A patch past the host's deadline leaves the route to read the files whole.
      setsAsideOnly: true,
    },
  );
}

/**
 * Read a file's content at a commit, in the REST file payload's shape.
 *
 * :param file: The commit, path and blob, e.g. a ChangedFile's ``base_object``.
 * :raises ConnectError: FailedPrecondition when the path no longer has that
 *     blob, e.g. the base moved since the changes were listed.
 */
export function readBaseFileViaWorkspaceApi(
  sessionId: string,
  file: { commit: string; path: string; object: string },
  signal?: AbortSignal,
  repository = "",
): Promise<FileContentResponse | null> {
  return viaWorkspaceApi(
    sessionId,
    "readBaseFile",
    (client) => collectFile(file.path, client.readBaseFile({ ...file, repository }, { signal })),
    {
      ...GIT_OPTIONS,
      signal,
      answerCodes: FILE_STATE_ANSWER_CODES,
      features: repositoryFeatures(repository),
    },
  );
}

/**
 * Read a symlink's own text, without following it.
 *
 * :raises ConnectError: FailedPrecondition when the path isn't a symlink.
 */
export function readLinkTextViaWorkspaceApi(
  sessionId: string,
  path: string,
  signal?: AbortSignal,
): Promise<Uint8Array | null> {
  return viaWorkspaceApi(
    sessionId,
    "readLinkText",
    async (client) => (await client.readLinkText({ path }, { signal })).target,
    { ...GIT_OPTIONS, signal, answerCodes: FILE_STATE_ANSWER_CODES },
  );
}

/** Branch and tag names to offer as a comparison's base or head. */
export function listRepositoryRefsViaWorkspaceApi(
  sessionId: string,
  signal?: AbortSignal,
  repository = "",
): Promise<ListRepositoryRefsResponse | null> {
  return viaWorkspaceApi(
    sessionId,
    "listRepositoryRefs",
    (client) => client.listRepositoryRefs({ repository }, { signal }),
    { ...GIT_OPTIONS, signal, features: repositoryFeatures(repository) },
  );
}

/**
 * The commits `range.head` (HEAD when empty) has beyond its merge base with `range.base`, newest
 * first. A named head is asked of a host that lists one; an older one would list HEAD's.
 */
export function listBranchCommitsViaWorkspaceApi(
  sessionId: string,
  range: RevisionSpec,
  signal?: AbortSignal,
  repository = "",
): Promise<ListBranchCommitsResponse | null> {
  return viaWorkspaceApi(
    sessionId,
    "listBranchCommits",
    (client) =>
      client.listBranchCommits(
        // The Commits list shows the working copy's snapshot, where the host keeps one.
        {
          baseRevision: range.base,
          headRevision: range.head,
          repository,
          includeWorkingCopy: true,
        },
        { signal },
      ),
    {
      ...GIT_OPTIONS,
      signal,
      features: [
        ...(range.head ? ["branch_commits", "branch_commits.head"] : ["branch_commits"]),
        ...repositoryFeatures(repository),
      ],
    },
  );
}

/** The checked-out branch, where it pushes, and the remotes. */
export function resolveRepositoryContextViaWorkspaceApi(
  sessionId: string,
  signal?: AbortSignal,
): Promise<ResolveRepositoryContextResponse | null> {
  return viaWorkspaceApi(
    sessionId,
    "resolveRepositoryContext",
    (client) => client.resolveRepositoryContext({}, { signal }),
    { ...GIT_OPTIONS, signal },
  );
}

// A pull request call's refusals are its answer: a denied caller, a moved head or bad
// input is shown as is, never retried on another route or through REST.
const PULL_REQUEST_ANSWER_CODES: ReadonlySet<Code> = new Set([
  ...ANSWER_CODES,
  Code.FailedPrecondition,
  Code.PermissionDenied,
]);
/** The routes this app's flags and shell turn on, most direct first, whatever has failed. */
export function enabledWorkspaceRoutes(): Route[] {
  return workspaceRoutesFor(getCachedServerInfo() ?? "loading");
}
/** The machine-readable reason a refused pull request call carries, e.g. "pull_request_changed". */
export function pullRequestFailureReason(error: unknown): string | null {
  if (!(error instanceof ConnectError)) return null;
  return error.findDetails(PullRequestFailureSchema)[0]?.reason ?? null;
}
/**
 * The direct host refused a pull request its token doesn't list, e.g. one linked
 * after the token was signed. The host checks this before it acts.
 */
function pullRequestNotGranted(error: unknown): boolean {
  return (
    error instanceof ConnectError &&
    error.code === Code.FailedPrecondition &&
    pullRequestFailureReason(error) === "pull_request_not_granted"
  );
}
/**
 * Read through a pull request method of the workspace API, on the first route whose
 * host lists it for this caller.
 *
 * Resolves `null` when no route serves the method, or the route is away, so the
 * caller reads through REST. A refusal (see `PULL_REQUEST_ANSWER_CODES`) is thrown,
 * and no other route is tried. Only for reads: a read is safe to repeat elsewhere.
 * A pull request the direct token doesn't list gets one fresh token and one retry.
 */
export async function callPullRequestMethod<T>(
  sessionId: string,
  method: Method,
  call: (client: WorkspaceClient) => Promise<T>,
  { signal }: { signal?: AbortSignal } = {},
): Promise<T | null> {
  const options = { signal, answerCodes: PULL_REQUEST_ANSWER_CODES, throwAnswers: true };
  try {
    return await viaWorkspaceApi(sessionId, method, call, options);
  } catch (error) {
    // The refusal dropped the token, so the same route is tried with a fresh one.
    if (!pullRequestNotGranted(error)) throw error;
    return viaWorkspaceApi(sessionId, method, call, options);
  }
}
/** A route of the session whose host answered its capability check. */
export interface ServingRoute {
  route: Route;
  /** Names this route for the session; it stays the same when the session moves to another host. */
  key: string;
  served: ReadonlySet<string>;
}
/** The session's routes that answered their capability check, and why the rest didn't. */
export interface RouteAnswers {
  /** In the order calls try them. */
  serving: ServingRoute[];
  /** One per route that couldn't say what it serves, such as one that's away. */
  failures: unknown[];
}
/**
 * Whether no route answered because the session's host isn't connected, e.g. a stopped
 * sandbox, as the last route tried says. A refusal, such as a confined session's, isn't.
 */
export function hostOffline({ serving, failures }: RouteAnswers): boolean {
  const failure = failures.at(-1);
  return (
    serving.length === 0 && failure instanceof ConnectError && failure.code === Code.Unavailable
  );
}
/**
 * Ask each of the session's routes what its host serves, sharing the cached capability
 * checks that calls make. With `enough`, the answers stop at the first route, in call order,
 * that it accepts: a later route's check isn't waited for.
 */
export async function servingRoutes(
  sessionId: string,
  signal?: AbortSignal,
  enough?: (route: ServingRoute) => boolean,
): Promise<RouteAnswers> {
  const pending = routesFor(sessionId).map(async (route) => {
    try {
      const served = await abortable(routeCapabilities(route, sessionId), signal);
      return { route, key: routeKey(route, sessionId), served };
    } catch (error) {
      signal?.throwIfAborted();
      return { error };
    }
  });
  // A check left unawaited after an early answer may still throw its cancel.
  for (const answer of pending) answer.catch(() => {});
  const answers: RouteAnswers = { serving: [], failures: [] };
  // In call order: a route is taken only once every route before it has answered.
  const take = async (index: number): Promise<RouteAnswers> => {
    if (index === pending.length) return answers;
    const settled = await pending[index];
    if ("error" in settled) answers.failures.push(settled.error);
    else {
      answers.serving.push(settled);
      if (enough?.(settled)) return answers;
    }
    return take(index + 1);
  };
  return take(0);
}
/** The name `GetCapabilities` lists `method` by, e.g. "GetPullRequest". */
export function workspaceMethodName(method: Method): string {
  return capabilityName(method);
}
/**
 * A write whose route failed after the request left, so the host may have acted on it.
 * It's never sent again: the caller re-reads to see whether it landed.
 */
export class PullRequestMaybeSentError extends Error {
  constructor(cause: unknown) {
    super("This may have been sent. Refresh to check.", { cause });
    this.name = "PullRequestMaybeSentError";
  }
}
/**
 * Send a pull request write through the workspace API, at most once.
 *
 * The route is the first whose host lists `method` for this caller. A failure before
 * the request is sent, such as a route that can't say what it serves, moves on to the
 * next route. The same goes for an answer that the host didn't act on: `UNIMPLEMENTED`,
 * or a direct token the host refused before dispatch (expired, or not listing the pull
 * request), which gets one fresh grant on the same route. A refusal is thrown as is.
 * Any other failure, a cancel after the request left included, is thrown as
 * {@link PullRequestMaybeSentError}, and the write isn't
 * retried anywhere, REST included, since many writes (comments, reactions) would land
 * twice. That includes a connection refused after the capability check: neither route
 * tells it apart from one dropped mid-call, so it stays on the safe side.
 *
 * Resolves `null` only when no route served the method and nothing was sent, so the
 * caller writes through REST.
 */
export async function callPullRequestWrite<T>(
  sessionId: string,
  method: Method,
  call: (client: WorkspaceClient) => Promise<T>,
  { signal }: { signal?: AbortSignal } = {},
): Promise<T | null> {
  // Each route's attempt must settle before the next is tried.
  /* oxlint-disable no-await-in-loop */
  for (const route of routesFor(sessionId)) {
    const key = routeKey(route, sessionId);
    if ((unsupportedUntil.get(`${key}:${method}`) ?? 0) > Date.now()) continue;
    let served: ReadonlySet<string>;
    try {
      served = await abortable(routeCapabilities(route, sessionId), signal);
    } catch {
      signal?.throwIfAborted();
      continue; // nothing was sent
    }
    if (!served.has(capabilityName(method))) continue;
    for (let attempt = 0; ; attempt++) {
      // Set once the request is handed to the route; before that, nothing was sent.
      let sent = false;
      const send = (client: WorkspaceClient) => {
        sent = true;
        return call(client);
      };
      try {
        return await callOn(route, sessionId, send, signal, null, PULL_REQUEST_ANSWER_CODES);
      } catch (error) {
        if (!sent) {
          signal?.throwIfAborted();
          break; // no grant or no shell, so nothing was sent
        }
        // Cancelling stops the wait, not the host, which may still act on the request.
        if (signal?.aborted) throw new PullRequestMaybeSentError(error);
        const code = error instanceof ConnectError ? error.code : null;
        // Refused before dispatch, and the refusal dropped the token: one fresh one.
        if (route === "direct" && pullRequestNotGranted(error) && attempt === 0) continue;
        if (code !== null && PULL_REQUEST_ANSWER_CODES.has(code)) throw error;
        if (code === Code.Unimplemented) {
          unsupportedUntil.set(`${key}:${method}`, Date.now() + ROUTE_RETRY_MS);
          break; // the host answered without acting
        }
        // The host checks a direct token before it dispatches, so a refused one sent nothing.
        if (route === "direct" && code === Code.Unauthenticated && attempt === 0) {
          // A restarted host may serve other methods, so its capabilities are read again.
          capabilities.delete(key);
          continue;
        }
        if (code === Code.Unauthenticated) throw error;
        throw new PullRequestMaybeSentError(error);
      }
    }
  }
  /* oxlint-enable no-await-in-loop */
  return null;
}
