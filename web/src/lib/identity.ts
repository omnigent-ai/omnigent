/**
 * User identity discovery and request header injection.
 *
 * On app load, calls ``GET /v1/me`` to discover the current user.
 * All subsequent API calls use ``authenticatedFetch`` which injects
 * the ``X-Forwarded-Email`` header so session routes know who's
 * making the request.
 *
 * When OIDC or accounts auth is active, the server returns 401 with
 * a ``login_url`` if the user is unauthenticated. The frontend
 * redirects to that URL — for accounts mode this is the SPA route
 * ``/login`` (LoginPage), for OIDC it's the server-side
 * ``/auth/login`` redirect. In header mode the server reports no
 * ``login_url`` (single-user, no login), so 401s are never turned
 * into a login redirect.
 */

import { isNetworkFailure, observeServerResponse } from "./serverRestart";
import { supersededWriteError } from "./supersededWrite";
import {
  parseRetryAfterMs,
  RATE_LIMIT_BASE_MS,
  RATE_LIMIT_MAX_MS,
  RATE_LIMITED_WAIT_MAX_MS,
  rateLimitedFinalTryAt,
  rateLimitWaitMs,
} from "./throttleWindow";
import { stripBasePath, withBasePath } from "./basePath";
import { isAdminViewEnabled } from "./adminView";
import { WRONG_REPLICA_CODE } from "./apiError";
import { getCachedServerInfo, transientWriteRetriesEnabled } from "./capabilities";
import {
  getOmnigentHostConfig,
  hostFetch,
  isDatabricksWorkspace,
  isHostRoutingEnabled,
  type UploadProgressListener,
} from "./host";
import { clientRoutingKey, projectRoutingKey, SLICE_KEY_HEADER } from "./routingKey";
import {
  clearHostKeyless,
  getSessionHost,
  getSessionHostRouting,
  isHostKeyless,
  markHostKeyless,
  setSessionHost,
  updatesRoutingKey,
} from "@/lib/sessionHost";

// Single-user sentinel from `GET /v1/me` (server's RESERVED_USER_LOCAL);
// not a real actor, so never used as an author label.
const RESERVED_USER_LOCAL = "local";

let currentUserId: string | null = null;

export { WRONG_REPLICA_CODE };

/**
 * Classify a request URL for slice-key routing. A host-scoped request must key
 * by its OWN host (or send nothing) — never by the modal fallback, which would
 * route it to a guessed replica. Returns a discriminated result so the caller
 * can tell the two null-looking cases apart:
 *
 * - ``/v1/hosts/{host_id}/...`` → ``{scoped: true, hostId}`` from the path.
 * - ``/v1/sessions/{session_id}/...`` → ``{scoped: true, hostId}`` from
 *   {@link getSessionHost}; ``hostId`` is ``null`` when the session hasn't been
 *   loaded yet → send the client's own key, not the modal host (a wrong guess
 *   for a specific session); a wrong_replica miss resolves the host and
 *   re-addresses.
 * - ``/v1/skills`` → the query's ``host_id`` or the host for ``session_id``.
 * - everything else (session lists, ``/v1/sessions/projects``,
 *   ``/v1/sessions/updates``, ``/health``) is a cross-host / DB-backed read →
 *   ``{scoped: false}``, which any replica can serve.
 *
 * The host-scoped families are an ALLOWLIST of what exists today (verified:
 * ``/v1/sessions/{id}/agent`` is under the sessions prefix, and
 * ``/v1/runners/{id}`` isn't called from the client). A new host-scoped route
 * must be added here to key by its own host; the regression test pins the known
 * families so a matcher change is a conscious edit.
 */
type UrlHostScope = { scoped: true; hostId: string | null } | { scoped: false };

// Routes under /v1/sessions/ whose next segment is not a session id. Read as a
// session id, they would look up a host that can't exist.
const SESSION_COLLECTION_ROUTES = new Set(["orchestrated", "projects", "updates"]);

function skillsParamsForUrl(url: string): URLSearchParams | null {
  const match = url.match(/\/v1\/skills(?:\?([^#]*))?(?:#.*)?$/);
  return match ? new URLSearchParams(match[1] ?? "") : null;
}

function hostScopeForUrl(url: string): UrlHostScope {
  const skills = skillsParamsForUrl(url);
  if (skills) {
    const sessionId = skills.get("session_id");
    return {
      scoped: true,
      hostId: sessionId ? getSessionHost(sessionId) : skills.get("host_id") || null,
    };
  }
  const hostMatch = url.match(/\/v1\/hosts\/([^/?#]+)/);
  if (hostMatch) return { scoped: true, hostId: decodeURIComponent(hostMatch[1]) };
  const sessionMatch = url.match(/\/v1\/sessions\/([^/?#]+)/);
  if (sessionMatch) {
    const sessionId = decodeURIComponent(sessionMatch[1]);
    if (!SESSION_COLLECTION_ROUTES.has(sessionId))
      return { scoped: true, hostId: getSessionHost(sessionId) };
  }
  return { scoped: false };
}

// ── Session host-resolve chokepoint ─────────────────────────────────────────
//
// A session's runner tunnel lives on the replica keyed by its host_id, so a
// session-scoped request must carry that key on the FIRST attempt. The key comes
// from the session→host map (`getSessionHost`), which is seeded when a session
// object is parsed. But on a fresh page load, ChatPage's resource hooks fire
// their requests (`/resources/terminals`, `/resources/environments/...`,
// `/items`, ...) concurrently with — and often before — the session snapshot
// that would seed the map. Those early requests would read a null host and fall
// back to the modal host (a best-effort guess = possibly the WRONG host) → land
// on the wrong replica → 400 wrong_replica → keyless re-address. That wastes a
// round-trip and, worse, conscripts the keyless fallback (whose real job is the
// genuine wrong-replica case: an old CLI that dialed its tunnel keyless) to paper
// over "we hadn't learned the host yet."
//
// So before a session SUB-path request whose host is still unknown, bootstrap the
// map from a host-AGNOSTIC session snapshot (GET /v1/sessions/{id}, which reads
// the conversation store and returns 200 on any replica), THEN let the request
// key correctly. This generalizes the same host-first-resolve `bindStream` already
// does for the SSE stream (store/chatStore.ts). The resolver is injected (not
// imported) so identity.ts keeps no import dependency on sessionsApi.ts, which
// imports `authenticatedFetch` from here — importing back would be a cycle.

/** Options for resolving a session's routing host. */
export interface SessionHostResolveOptions {
  /** Refresh a hostless snapshot after a managed host has been assigned. */
  force?: boolean;
}

type SessionHostResolver = (
  sessionId: string,
  options?: SessionHostResolveOptions,
) => Promise<void>;
let _sessionHostResolver: SessionHostResolver | null = null;

/**
 * Register the bootstrap host resolver (a thin wrapper over `getSessionSlim`,
 * wired at the app entry — main.tsx / embed.tsx — NOT in a data module, so unit
 * tests that partially-mock this module needn't stub the export). Null (the
 * default) disables the gate, so a caller that never registers — or any
 * pre-registration request — simply keeps the prior modal-fallback +
 * keyless-retry behavior.
 */
export function setSessionHostResolver(resolver: SessionHostResolver | null): void {
  _sessionHostResolver = resolver;
}

// Concurrent-dedup: the ~4 session-scoped requests ChatPage fires in one tick
// share ONE in-flight resolve (cleared on settle) rather than each firing a
// snapshot.
const _hostResolveInFlight = new Map<string, Promise<void>>();
const _hostRefreshInFlight = new Map<string, Promise<void>>();
// Avoid repeated lookups for hostless sessions. A managed launch can assign
// its host later, so an explicit routing miss may force a fresh lookup.
const _hostResolveAttempted = new Set<string>();

// A session SUB-path: /v1/sessions/{id}/<something>. The `\/[^?#]` after the id
// (a slash then a real path char) is what separates a sub-path from the BARE
// snapshot the bootstrap itself GETs — /v1/sessions/{id} and
// /v1/sessions/{id}?query do NOT match, so the resolver can't recurse into
// itself. The list (/v1/sessions?query) and create (POST /v1/sessions) have no
// /{id} and also don't match.
const SESSION_SUBPATH_RE = /\/v1\/sessions\/([^/?#]+)\/[^?#]/;
const SESSION_ROOT_RE = /\/v1\/sessions\/([^/?#]+)(?:[?#]|$)/;

/**
 * The session whose host a wrong_replica miss should refresh: a sub-path's, or a
 * root mutation's (e.g. an archive PATCH). A root GET is the host lookup itself,
 * so it never triggers another lookup.
 */
function sessionIdForRecovery(url: string, method: string | undefined): string | null {
  const subpathSessionId = sessionIdForHostResolve(url);
  if (subpathSessionId !== null) return subpathSessionId;
  const verb = (method ?? "GET").toUpperCase();
  if (verb === "GET" || verb === "HEAD") return null;
  const match = url.match(SESSION_ROOT_RE);
  if (match === null) return null;
  const sessionId = decodeURIComponent(match[1]);
  return SESSION_COLLECTION_ROUTES.has(sessionId) ? null : sessionId;
}

/**
 * Bootstrap the session→host map for one session id so its host-scoped traffic
 * keys correctly on the first attempt. Returns the in-flight resolve to await,
 * or `null` when there's nothing to do — callers only await a non-null result.
 *
 * Normal lookups require an embedded fetcher or OSS host routing and run once
 * per session/page. A routing miss may force a fresh hostless lookup, including
 * workspace dev mode. Known hosts are reused; resolver failures are ignored.
 *
 * Concurrent callers in one tick share ONE resolve: the first creates the
 * promise synchronously through the `.set()`, the rest read and await it. Both
 * the HTTP chokepoint ({@link beginSessionHostResolve}) and the terminal-attach
 * WS route through here, so a terminal that mounts alongside its first HTTP
 * request joins that request's resolve rather than firing a second snapshot.
 */
export function resolveSessionHost(
  sessionId: string,
  options: SessionHostResolveOptions = {},
): Promise<void> | null {
  const canResolve =
    getOmnigentHostConfig().fetcher != null ||
    (isDatabricksWorkspace() ? options.force === true : isHostRoutingEnabled());
  if (_sessionHostResolver === null || !canResolve) return null;
  if (getSessionHost(sessionId) !== null) return null;
  const refresh = _hostRefreshInFlight.get(sessionId);
  if (refresh !== undefined) return refresh;
  if (!options.force && _hostResolveAttempted.has(sessionId)) return null;
  const pending = options.force ? _hostRefreshInFlight : _hostResolveInFlight;
  let inFlight = pending.get(sessionId);
  if (inFlight === undefined) {
    const resolver = _sessionHostResolver;
    // A pre-provisioning lookup may still be running; finish it before forcing
    // a fresh read, while concurrent routing misses share this refresh.
    const lookup = options.force
      ? Promise.resolve(_hostResolveInFlight.get(sessionId)).then(() =>
          resolver(sessionId, { force: true }),
        )
      : resolver(sessionId);
    inFlight = lookup
      .then(() => {
        _hostResolveAttempted.add(sessionId);
      })
      .catch(() => {
        // Best-effort — leave the map unseeded and fall through to modal/keyless.
        // Keep managed lookups one-shot; OSS retries on the next request.
        if (isDatabricksWorkspace()) {
          _hostResolveAttempted.add(sessionId);
        }
      })
      .finally(() => {
        pending.delete(sessionId);
      });
    pending.set(sessionId, inFlight);
  }
  return inFlight;
}

function sessionIdForHostResolve(url: string): string | null {
  const skillsSessionId = skillsParamsForUrl(url)?.get("session_id");
  if (skillsSessionId) return skillsSessionId;
  const match = url.match(SESSION_SUBPATH_RE);
  return match === null ? null : decodeURIComponent(match[1]);
}

/**
 * Before a session sub-path request whose host is unknown, bootstrap the
 * session→host map so the key stamps correctly on the first attempt. Returns
 * the in-flight resolve to await, or `null` when there's nothing to do — the
 * caller only awaits a non-null result, so the common no-op path adds NO
 * microtask hop (a fetch still dispatches synchronously, as before the gate).
 */
function beginSessionHostResolve(url: string, method: string | undefined): Promise<void> | null {
  const sessionId = sessionIdForRecovery(url, method);
  return sessionId === null ? null : resolveSessionHost(sessionId);
}

// Requests whose target host lives in a JSON body, not the URL, so
// {@link hostScopeForUrl} can't see it: the session create (POST /v1/sessions)
// and the host-mediated local import (POST /v1/imports/local[/stream]).
const BODY_HOST_KEYED_RE = /\/v1\/(?:sessions(?:\?|$)|imports\/local(?:[/?]|$))/;
// A managed fork, or a move onto a new sandbox, keys like a managed create: its
// launch must run where its own new host connects, never on the source
// session's replica.
const FORK_RE = /\/v1\/sessions\/[^/?#]+\/fork(?:\?|$)/;
const MANAGED_HOST_MOVE_RE = /\/v1\/sessions\/[^/?#]+\/managed-host(?:\?|$)/;

function isManagedLaunchRequest(url: string, body: BodyInit | null | undefined): boolean {
  if (typeof body !== "string") return false;
  if (MANAGED_HOST_MOVE_RE.test(url)) return true;
  if (!FORK_RE.test(url)) return false;
  try {
    return (JSON.parse(body) as { host_type?: unknown }).host_type === "managed";
  } catch {
    return false;
  }
}

/**
 * Recover the target host_id from a JSON request body for a body-host-keyed
 * request ({@link isBodyHostKeyedRequest}), a managed fork, or a move onto a
 * new sandbox, or null when the body names none.
 *
 * These requests carry the host in the body, not the URL, so left unkeyed they
 * round-robin and can miss the replica holding that host's runner tunnel. A
 * session create fails "runner is offline" (the server notifies the runner
 * inline over its pod-local tunnel); an import fails "host is not connected"
 * (the import reads the host's transcripts over that same tunnel). Keying by the
 * body host_id pins both to the right replica like every other host-scoped
 * request. A managed-sandbox create's ``host_id`` is the id it chose for its
 * new sandbox host, so the launch runs where that host's tunnel will land.
 * A managed fork's or move's ``host_id`` is the same choice. Multipart creates
 * carry the same routing fields in their metadata part. Creates, forks and moves
 * without a host ID carry the client's own key.
 */
function hostIdFromBody(url: string, body: BodyInit | null | undefined): string | null {
  const metadata = body instanceof FormData ? body.get("metadata") : body;
  if (typeof metadata !== "string") return null;
  if (!BODY_HOST_KEYED_RE.test(url) && !FORK_RE.test(url) && !MANAGED_HOST_MOVE_RE.test(url)) {
    return null;
  }
  try {
    const hostId = (JSON.parse(metadata) as { host_id?: unknown }).host_id;
    return typeof hostId === "string" && hostId ? hostId : null;
  } catch {
    return null;
  }
}

/**
 * Whether this request is keyable only by its own body host_id, never the modal.
 *
 * The modal host is a cache-affinity hint for reads, but these requests have a
 * side effect pinned to a replica and must key by their OWN target host:
 *
 * - A managed create keys by the host_id it chose for its sandbox host. One
 *   without a host_id carries the client's own key: if the new host connects
 *   elsewhere, its first message must resolve the assigned host and re-address
 *   after wrong_replica. A create that names a host keeps that key.
 * - A local import reads the chosen host's transcripts over its tunnel, which is
 *   registered on the replica keyed by that host_id — never the importing user's
 *   modal host (null / a different host for a fresh user), which is why an
 *   unkeyed import lands off-replica and 409s "host is not connected".
 *
 * Multipart creates can launch on a host during creation, so they use the same
 * routing rule as JSON creates.
 */
function isBodyHostKeyedRequest(url: string, body: BodyInit | null | undefined): boolean {
  return (typeof body === "string" || body instanceof FormData) && BODY_HOST_KEYED_RE.test(url);
}

const SCHEDULED_TASK_WRITE_RE = /\/v1\/scheduled-tasks(?:\/[^/?#]+(?:\/clone)?)?(?:[?#]|$)/;

// A scheduled-task create, edit or clone naming a connected host is validated
// against that host's workspace over its tunnel, so it routes to the host's replica.
function scheduledTaskHostId(url: string, init: RequestInit | undefined): string | null {
  const verb = (init?.method ?? "GET").toUpperCase();
  if ((verb !== "POST" && verb !== "PATCH") || typeof init?.body !== "string") return null;
  if (!SCHEDULED_TASK_WRITE_RE.test(url)) return null;
  try {
    const hostId = (JSON.parse(init.body) as { host_id?: unknown }).host_id;
    return typeof hostId === "string" && hostId ? hostId : null;
  } catch {
    return null;
  }
}

// Admin flag from the same `/v1/me` probe. Mode-agnostic (the shared
// `users.is_admin` column), so the SPA can gate admin chrome in EVERY
// auth mode — including OIDC/SSO, where the accounts-only `/auth/me`
// endpoint doesn't exist. Defaults false until the probe resolves.
let currentIsAdmin = false;
let identityResolved = false;
let identityPromise: Promise<string | null> | null = null;

/** Who the latest settled `/v1/me` probe says is signed in. */
export type IdentityStatus =
  | { kind: "unknown" }
  | { kind: "signedIn"; userId: string | null }
  | { kind: "signedOut" }
  | { kind: "unreachable" };

let identityStatus: IdentityStatus = { kind: "unknown" };

/** The latest settled identity probe's answer, for state that belongs to one account. */
export function getIdentityStatus(): IdentityStatus {
  return identityStatus;
}
// A `/v1/me` that fails in transit says nothing about the viewer, so it is
// retried rather than cached. Retries run only while `subscribeIdentity` has
// listeners, so an unwatched probe never leaves a timer behind.
const IDENTITY_RETRY_INITIAL_MS = 1_000;
const IDENTITY_RETRY_MAX_MS = 30_000;
const identityListeners = new Set<() => void>();
let identityRetryPending = false;
let identityRetryDelayMs = IDENTITY_RETRY_INITIAL_MS;
let identityRetryAfter = 0;
let identityRetryTimer: ReturnType<typeof setTimeout> | null = null;
// Cache the server-provided login URL on the first /v1/me probe so
// later session-expiry redirects in authenticatedFetch hit the right
// path per provider — "/login" for accounts, "/auth/login" for OIDC.
// Hardcoding "/login" here previously sent OIDC users to an accounts
// password form that had no connection to their IdP.
let serverLoginUrl: string | null = null;
// Set the moment we hand the browser to the login page. Assigning
// `location.href` starts a navigation but does NOT stop this document:
// requests already in flight keep landing, and every 401 among them used
// to re-assign the same URL, so one logged-out page load queued ~28
// navigations. Boot also reads this to skip mounting the app when the
// session is already on its way out (see `isLoginRedirectPending`).
let loginRedirectPending = false;

/**
 * Hand the browser to `loginUrl`, at most once per document.
 *
 * :param loginUrl: Login path from the capabilities probe or `/v1/me`.
 * :returns: True if this call started the navigation, False if one was
 *     already under way.
 */
function redirectToLogin(loginUrl: string): boolean {
  if (loginRedirectPending) return false;
  loginRedirectPending = true;
  const returnTo = encodeURIComponent(window.location.pathname + window.location.search);
  window.location.href = `${withBasePath(loginUrl)}?return_to=${returnTo}`;
  return true;
}

/**
 * Whether a login redirect is under way.
 *
 * The navigation is asynchronous, so this document keeps running until
 * the login page commits. Boot checks this before mounting React —
 * otherwise the app renders and fans its queries out against a session
 * we already know is invalid, and each one 401s behind the pending
 * navigation. Always false in header mode, which has no login page.
 */
export function isLoginRedirectPending(): boolean {
  return loginRedirectPending;
}

/**
 * Whether the current page IS the login or register page, so we
 * shouldn't trigger another redirect on top of it. Without this,
 * an unauthed user landing on ``/login`` would hit /v1/me → 401 →
 * redirect to /login → reload → redirect → infinite loop. Same
 * for ``/register?invite=...`` — invitees redeeming an invite
 * arrive unauthed by design.
 *
 * Matches both the SPA routes (``/login``, ``/register``) and the
 * OIDC server-side path (``/auth/login``) so the guard covers
 * every mode.
 */
function isOnLoginPath(): boolean {
  // Compare against base-relative paths so the guard still recognizes the
  // login/register pages when served under a subpath proxy (e.g.
  // `/proxy/6767/login`).
  const path = stripBasePath(window.location.pathname);
  return path === "/login" || path === "/register" || path.startsWith("/auth/login");
}

/**
 * Whether a non-2xx `/v1/me` status may change on retry. 5xx, 408, and 429
 * come from an overloaded server or the gateway in front of it. The built-in
 * handlers never return 403, so a 403 comes from the gateway and may be lifted.
 * A 401 or any other 4xx is the server's answer (signed out, route missing).
 */
function isTransientIdentityStatus(status: number): boolean {
  return status >= 500 || status === 403 || status === 408 || status === 429;
}

/**
 * Probe ``GET /v1/me`` once and record the identity it reports.
 *
 * :returns: True when the outcome is final, False when the request failed
 *     in a way a retry can fix.
 */
async function probeIdentity(): Promise<boolean> {
  try {
    const res = await observeServerResponse(() =>
      hostFetch("/v1/me", undefined, { hostless: true }),
    );
    if (res.status === 401) {
      identityStatus = { kind: "signedOut" };
      // OIDC / accounts mode: server requires authentication.
      // Redirect to the login URL provided in the response body —
      // unless we're already there (avoid an infinite reload loop
      // when the LoginPage itself calls resolveIdentity).
      try {
        const data = (await res.json()) as {
          user_id: null;
          login_url?: string;
        };
        if (data.login_url) {
          serverLoginUrl = data.login_url;
          if (!getOmnigentHostConfig().fetcher && !isOnLoginPath()) {
            redirectToLogin(data.login_url);
          }
        }
      } catch {
        // Response body was not JSON — still a signed-out answer.
      }
      return true;
    }
    if (res.ok) {
      const data = (await res.json()) as {
        user_id: string | null;
        is_admin?: boolean;
      };
      currentUserId = data.user_id;
      currentIsAdmin = data.is_admin ?? false;
      identityStatus = { kind: "signedIn", userId: data.user_id };
      return true;
    }
    if (isTransientIdentityStatus(res.status)) {
      identityStatus = { kind: "unreachable" };
      return false;
    }
    // Another refusal, such as a server without this route: nobody is signed in.
    identityStatus = { kind: "signedOut" };
    return true;
  } catch {
    identityStatus = { kind: "unreachable" };
    // Server unreachable, connection dropped, or the body was cut off.
    return false;
  }
}

function cancelIdentityRetry(): void {
  if (identityRetryTimer === null) return;
  clearTimeout(identityRetryTimer);
  identityRetryTimer = null;
}

function scheduleIdentityRetry(): void {
  if (!identityRetryPending || identityRetryTimer !== null || identityListeners.size === 0) {
    return;
  }
  identityRetryTimer = setTimeout(
    () => {
      identityRetryTimer = null;
      void resolveIdentity();
    },
    identityRetryAfter ? Math.max(0, identityRetryAfter - Date.now()) : identityRetryDelayMs,
  );
}

/**
 * Fetch the current user identity from the server.
 * Called once on app load; subsequent calls return the cached value.
 * A transient failure permits an immediate retry; repeated failures back off
 * for direct callers and while {@link subscribeIdentity} has listeners.
 *
 * When the server returns 401 with a ``login_url`` (OIDC mode),
 * redirects the browser to the login page.
 */
export async function resolveIdentity(): Promise<string | null> {
  if (identityResolved) return currentUserId;
  if (identityPromise) return identityPromise;
  if (Date.now() < identityRetryAfter) {
    scheduleIdentityRetry();
    return currentUserId;
  }
  cancelIdentityRetry();
  const attempt = probeIdentity().then((final) => {
    identityPromise = null;
    if (final) {
      identityResolved = true;
      identityRetryPending = false;
      identityRetryAfter = 0;
      cancelIdentityRetry();
    } else {
      if (identityRetryPending) {
        identityRetryDelayMs = Math.min(identityRetryDelayMs * 2, IDENTITY_RETRY_MAX_MS);
        identityRetryAfter = Date.now() + identityRetryDelayMs;
      }
      identityRetryPending = true;
      scheduleIdentityRetry();
    }
    for (const listener of identityListeners) listener();
    return currentUserId;
  });
  identityPromise = attempt;
  return attempt;
}

/**
 * Watch the viewer identity. The listener runs after each ``/v1/me`` probe
 * settles; while any listener is attached, a transient failure is retried
 * with backoff.
 *
 * :param listener: Called with no arguments; read {@link getCurrentUserId}.
 * :returns: A function that detaches the listener.
 */
export function subscribeIdentity(listener: () => void): () => void {
  identityListeners.add(listener);
  scheduleIdentityRetry();
  return () => {
    identityListeners.delete(listener);
    if (identityListeners.size === 0) cancelIdentityRetry();
  };
}

/** Return the cached user ID (null before resolveIdentity completes). */
export function getCurrentUserId(): string | null {
  return currentUserId;
}

/** How long fetchSignedInUserId waits for the server's answer, its body included. */
export const SIGNED_IN_TIMEOUT_MS = 10_000;

/**
 * Ask the server who is signed in now, bypassing the cache (another window can sign in
 * as someone else). Null when signed out; undefined when the server can't say in time.
 */
export async function fetchSignedInUserId(): Promise<string | null | undefined> {
  const controller = new AbortController();
  let timer: ReturnType<typeof setTimeout> | undefined;
  const timedOut = new Promise<undefined>((resolve) => {
    timer = setTimeout(() => {
      controller.abort();
      resolve(undefined);
    }, SIGNED_IN_TIMEOUT_MS);
  });
  const answer = (async () => {
    const res = await observeServerResponse(
      () => hostFetch("/v1/me", { signal: controller.signal }, { hostless: true }),
      controller.signal,
    );
    if (res.status === 401) return null;
    if (!res.ok) return undefined;
    const data = (await res.json()) as { user_id?: string | null };
    return data.user_id ?? null;
  })().catch(() => undefined);
  try {
    return await Promise.race([answer, timedOut]);
  } finally {
    clearTimeout(timer);
  }
}

/**
 * Whether the current user has admin access enabled in this browser.
 * Mode-agnostic — usable to gate admin chrome under header, accounts,
 * AND OIDC. Returns false before `resolveIdentity` completes.
 */
export function getCurrentIsAdmin(): boolean {
  return currentIsAdmin && (getCachedServerInfo()?.admin_view === false || isAdminViewEnabled());
}

/** The account's role, used to keep the admin-view switch available while off. */
export function getCurrentAdminEligibility(): boolean {
  return currentIsAdmin;
}

/**
 * Viewer id for labeling own optimistic bubbles, the client analog of
 * the server's `attribution_user`. Returns null before identity
 * resolves and for the `"local"` sentinel, so those stay unlabeled.
 */
export function getCurrentAuthorId(): string | null {
  if (currentUserId === null || currentUserId === RESERVED_USER_LOCAL) {
    return null;
  }
  return currentUserId;
}

/**
 * Fetch wrapper that injects ``X-Forwarded-Email`` on every request.
 * Drop-in replacement for ``window.fetch`` — same signature.
 *
 * When a request returns 401 (session expired in OIDC mode),
 * redirects to the login page.
 */
/**
 * The `error` object of the server's wrong-replica signal
 * ({@link WRONG_REPLICA_CODE}), or `null` for any other response. Gated on 400
 * first so the body is only read on the rare failure; reads a CLONE so the
 * original response body stays intact for the caller.
 *
 * @param res The response to inspect.
 * @returns The JSON body's `error` when it carries `code === "wrong_replica"`.
 */
async function _wrongReplicaError(res: Response): Promise<{ slice_key?: unknown } | null> {
  if (res.status !== 400) return null;
  try {
    const body = (await res.clone().json()) as {
      error?: { code?: string; slice_key?: unknown };
    };
    return body.error?.code === WRONG_REPLICA_CODE ? body.error : null;
  } catch {
    // Non-JSON / empty body — not the structured wrong_replica error.
    return null;
  }
}

async function _isWrongReplica(res: Response): Promise<boolean> {
  return (await _wrongReplicaError(res)) !== null;
}

/** Return the nonempty host key named by a 400 wrong_replica response. */
async function _wrongReplicaResendKey(res: Response): Promise<string | null> {
  const sliceKey = (await _wrongReplicaError(res))?.slice_key;
  return typeof sliceKey === "string" && sliceKey !== "" ? sliceKey : null;
}

/** A request through `authenticatedFetch`, with an optional upload-progress listener. */
export interface AuthenticatedRequestInit extends RequestInit {
  /** Told how much of the body each request this call sends has uploaded. */
  onUploadProgress?: UploadProgressListener;
  /** Leave routing refusals to a caller that owns its replay-safety policy. */
  retryRouting?: boolean;
  /**
   * Send the request again when a rate limiter refuses it (429), after the page's
   * rate-limit window and a backoff that doubles with each retry, until
   * {@link RATE_LIMITED_WAIT_MAX_MS} from the first refusal, then return the last 429.
   * A 429 means the request wasn't taken, so sending it again can't apply it twice,
   * but a late resend can still act after something newer: a write opts in only
   * where that's safe, or where `replaces` lets a newer write supersede it.
   * Reads are never retried here.
   */
  retryRateLimited?: boolean;
  /**
   * What this write replaces, such as `session:<id>:title`, or one key per field
   * when it sets several. A newer write sharing any key supersedes this one while
   * it waits out a rate limit, since its retry would land after the newer write and
   * undo it; this one then rejects with a superseded-write error. A write without a
   * key retries on its own. With `transient_write_retries` on, a write with a key
   * also rides out a 502, 503, 504 or a lost connection the same way, since it only
   * sets fields; a write without one is never sent again after those.
   */
  replaces?: string | readonly string[];
  /**
   * `false` for a keyed write that isn't safe to send twice, because the server
   * appends something each time it applies it. It still supersedes and is superseded
   * by key, and still retries a 429, but is never sent again after a 502, 503, 504
   * or a lost connection. Defaults to `true` for a write with `replaces`.
   */
  replaySafe?: boolean;
}

export async function authenticatedFetch(
  input: RequestInfo | URL,
  options?: AuthenticatedRequestInit,
): Promise<Response> {
  const send = () =>
    observeServerResponse(() => fetchWithIdentity(input, options), options?.signal);
  const method = (options?.method ?? "GET").toUpperCase();
  const retries = options?.retryRateLimited === true && method !== "GET" && method !== "HEAD";
  if (!retries) return send();
  const replaces = options?.replaces;
  const keys = replaces === undefined ? [] : typeof replaces === "string" ? [replaces] : replaces;
  if (keys.length === 0) return sendRetryingRateLimits(send, options?.signal, null);
  // This write replaces what an older one sharing a key set: if that one is still
  // retrying, its retry would land after this write and undo it.
  replacementSeq += 1;
  const write = { keys, seq: replacementSeq, replaySafe: options?.replaySafe !== false };
  for (const key of keys) {
    latestReplacements.set(key, write.seq);
    waitingReplacements.get(key)?.abort(supersededWriteError());
  }
  try {
    return await sendRetryingRateLimits(send, options?.signal, write);
  } finally {
    for (const key of keys) {
      if (latestReplacements.get(key) === write.seq) latestReplacements.delete(key);
    }
  }
}

/** A write that names what it replaces, by key, and its place among such writes. */
interface ReplacementWrite {
  keys: readonly string[];
  seq: number;
  /** Whether it may be sent again after a 502, 503, 504 or a lost connection. */
  replaySafe: boolean;
}

/** Whether a newer write sharing one of its keys has gone out since *write*. */
function isReplaced(write: ReplacementWrite): boolean {
  return write.keys.some((key) => latestReplacements.get(key) !== write.seq);
}

/** The latest replacement write sent for each key, by its sequence number. */
const latestReplacements = new Map<string, number>();
/** Stops the wait of a replacement write that is waiting to retry, by its key. */
const waitingReplacements = new Map<string, AbortController>();
let replacementSeq = 0;

/** Gateway answers a write that names what it replaces rides out with `transient_write_retries`. */
const TRANSIENT_WRITE_STATUSES: ReadonlySet<number> = new Set([502, 503, 504]);

/** One try's outcome: the server's answer, or a lost connection a keyed write may ride out. */
type TryOutcome = { response: Response } | { lostConnection: unknown };

/**
 * Send one try. With `transient_write_retries` on, a write that names what it replaces
 * reports a lost connection as an outcome to retry rather than throwing it.
 */
async function sendTry(
  send: () => Promise<Response>,
  write: ReplacementWrite | null,
  signal: AbortSignal | null | undefined,
): Promise<TryOutcome> {
  try {
    return { response: await send() };
  } catch (error) {
    if (write?.replaySafe === true && !signal?.aborted && isNetworkFailure(error)) {
      if (transientWriteRetriesEnabled()) return { lostConnection: error };
    }
    throw error;
  }
}

/** Whether a rate limiter refused the try (429), which every opted-in write retries. */
function isRateLimited(outcome: TryOutcome): boolean {
  return "response" in outcome && outcome.response.status === 429;
}

/**
 * Whether to send again: after a 429, which means the write wasn't taken, and, with
 * `transient_write_retries` on, after a 502, 503, 504 or a lost connection when the write
 * names what it replaces and doesn't opt out with `replaySafe: false`. Such a write sets
 * fields, so sending it twice has the effect of sending it once, and a newer write to the
 * same fields supersedes it while it waits.
 */
function shouldRetry(outcome: TryOutcome, write: ReplacementWrite | null): boolean {
  if (!("response" in outcome)) return true;
  if (isRateLimited(outcome)) return true;
  return (
    write?.replaySafe === true &&
    TRANSIENT_WRITE_STATUSES.has(outcome.response.status) &&
    transientWriteRetriesEnabled()
  );
}

/** Send, and while a rate limiter refuses it, send again once the page's window passes. */
async function sendRetryingRateLimits(
  send: () => Promise<Response>,
  signal: AbortSignal | null | undefined,
  write: ReplacementWrite | null,
): Promise<Response> {
  let outcome = await sendTry(send, write, signal);
  const since = Date.now();
  // The minute's budget ends the retries; the doubling backoff fits at most 7 in it, then
  // one last try at its edge.
  for (let retry = 0; shouldRetry(outcome, write); retry += 1) {
    const retryAfterMs =
      "response" in outcome
        ? parseRetryAfterMs(outcome.response.headers?.get("Retry-After") ?? null)
        : null;
    // eslint-disable-next-line no-await-in-loop -- each retry waits out the window first
    if (!(await waitToRetry(write, since, retry, retryAfterMs, signal))) break;
    // The feature may have turned off during the wait: then only a 429 is sent again.
    if (!isRateLimited(outcome) && !transientWriteRetriesEnabled()) break;
    // eslint-disable-next-line no-await-in-loop -- the retry itself
    outcome = await sendTry(() => sendRetry(send, write), write, signal);
  }
  if (!("response" in outcome)) throw outcome.lostConnection;
  return outcome.response;
}

/**
 * Send a retry. If a newer write with the same key went out while it was in
 * flight, its answer is reported as superseded, since the newer write owns the
 * outcome: an ordinary error would roll it back, and a late success would paint
 * this write's older value over it.
 */
async function sendRetry(
  send: () => Promise<Response>,
  write: ReplacementWrite | null,
): Promise<Response> {
  if (write === null) return send();
  const superseded = () => isReplaced(write);
  let response: Response;
  try {
    response = await send();
  } catch (error) {
    if (superseded()) throw supersededWriteError();
    throw error;
  }
  // An answer to retry is handled by the next wait, which checks the same thing.
  if (!shouldRetry({ response }, write) && superseded()) throw supersededWriteError(response.ok);
  return response;
}

/**
 * Wait for a write's next retry. A newer write sharing one of its keys stops the
 * wait (see `authenticatedFetch`), rejecting with a superseded-write error.
 *
 * @returns `false` when the minute's budget ends the retries.
 */
async function waitToRetry(
  write: ReplacementWrite | null,
  since: number,
  retry: number,
  retryAfterMs: number | null,
  signal: AbortSignal | null | undefined,
): Promise<boolean> {
  if (write === null) return waitOutRateLimitWindow(since, retry, retryAfterMs, [signal]);
  // Superseded while its last try was in flight: don't take the newer write's place as the
  // one waiting, or a write after that would stop this one instead of the newer.
  if (isReplaced(write)) throw supersededWriteError();
  const waiting = new AbortController();
  for (const key of write.keys) waitingReplacements.set(key, waiting);
  let more: boolean;
  try {
    more = await waitOutRateLimitWindow(since, retry, retryAfterMs, [signal, waiting.signal]);
  } finally {
    for (const key of write.keys) {
      if (waitingReplacements.get(key) === waiting) waitingReplacements.delete(key);
    }
  }
  // One that went out while this one's last try was in flight replaces it too, even when
  // the budget would end the retries: giving up with a 429 would roll back the newer write.
  if (isReplaced(write)) throw supersededWriteError();
  return more;
}

/**
 * Wait out the page's rate-limit window, or the write's own backoff if that's
 * longer. The backoff doubles with each retry (about 1, 2, 4, 8, 16 then 30 s),
 * so the retries reach through the minute: the window's own backoff starts over
 * whenever another request gets through, which would spend them in its first
 * seconds. If another response's 429 lengthened the window meanwhile, wait that
 * out too, but only once, like the session-updates socket's redial: other
 * panels' 429s keep lengthening it, and waiting on each one could spend the
 * whole budget without ever retrying. A wait that would end past the budget is
 * cut to its edge for one last try, as for a message send (`rateLimitedRetryAt`).
 *
 * @param since - When the budget started: the first refusal.
 * @param retry - How many retries came before this one.
 * @param retryAfterMs - The latest failure's `Retry-After`, or `null` when it gave none.
 * @param signals - Each stops the wait, rejecting with its reason.
 * @returns `false` when even the last try would come past the budget, which a
 *   timer that fired late (a hidden tab, a sleeping laptop) can't stretch either.
 */
async function waitOutRateLimitWindow(
  since: number,
  retry: number,
  retryAfterMs: number | null,
  signals: readonly (AbortSignal | null | undefined)[],
): Promise<boolean> {
  // When this refusal's own hint runs out, so a last try after a wait has served it doesn't
  // count it again.
  const hintEndsAt = Date.now() + (retryAfterMs ?? 0);
  const backoff = Math.min(RATE_LIMIT_BASE_MS * 2 ** retry, RATE_LIMIT_MAX_MS);
  // The failure's own Retry-After is a floor too: a 429 already holds the page's window that
  // long, but a 502/503/504 doesn't open it.
  const waitMs = Math.max(
    rateLimitWaitMs(),
    retryAfterMs ?? 0,
    backoff / 2 + Math.random() * backoff,
  );
  if (!(await waitWithinBudget(waitMs, since, signals))) {
    return waitForFinalTry(since, hintEndsAt, signals);
  }
  const deferMs = rateLimitWaitMs();
  if (deferMs > 0 && !(await waitWithinBudget(deferMs, since, signals))) {
    return waitForFinalTry(since, hintEndsAt, signals);
  }
  return Date.now() - since <= RATE_LIMITED_WAIT_MAX_MS;
}

/**
 * Wait for the last try at the budget's edge. It doesn't wait out the page's window,
 * which other panels' 429s keep lengthening, only what's left of this write's own
 * `Retry-After`, which ends at `hintEndsAt`.
 *
 * @returns `false` when even that try would come past the budget, including after a
 *   timer that fired late.
 */
async function waitForFinalTry(
  since: number,
  hintEndsAt: number,
  signals: readonly (AbortSignal | null | undefined)[],
): Promise<boolean> {
  const at = rateLimitedFinalTryAt(since, Math.max(0, hintEndsAt - Date.now()));
  if (at === null) return false;
  await waitUnlessAborted(at - Date.now(), signals);
  for (const signal of signals) signal?.throwIfAborted();
  return Date.now() - since <= RATE_LIMITED_WAIT_MAX_MS;
}

/** Wait `waitMs`, unless that would end past the budget that started at `since`. */
async function waitWithinBudget(
  waitMs: number,
  since: number,
  signals: readonly (AbortSignal | null | undefined)[],
): Promise<boolean> {
  // A wait that ends past the budget gives up now rather than after it.
  if (Date.now() + waitMs - since > RATE_LIMITED_WAIT_MAX_MS) return false;
  await waitUnlessAborted(waitMs, signals);
  for (const signal of signals) signal?.throwIfAborted();
  return true;
}

/** Resolve after `ms`, or as soon as one of `signals` aborts. */
function waitUnlessAborted(
  ms: number,
  signals: readonly (AbortSignal | null | undefined)[],
): Promise<void> {
  return new Promise((resolve) => {
    if (signals.some((signal) => signal?.aborted)) {
      resolve();
      return;
    }
    const done = () => {
      clearTimeout(timer);
      for (const signal of signals) signal?.removeEventListener("abort", done);
      resolve();
    };
    const timer = setTimeout(done, ms);
    for (const signal of signals) signal?.addEventListener("abort", done, { once: true });
  });
}

async function fetchWithIdentity(
  input: RequestInfo | URL,
  options?: AuthenticatedRequestInit,
): Promise<Response> {
  const {
    onUploadProgress,
    retryRouting = true,
    retryRateLimited: _retry,
    replaces: _replaces,
    ...init
  } = options ?? {};
  const headers = new Headers(init?.headers);
  if (currentUserId && currentUserId !== RESERVED_USER_LOCAL && !headers.has("X-Forwarded-Email")) {
    headers.set("X-Forwarded-Email", currentUserId);
  }
  // Route host-scoped requests with that host's key; other requests may use
  // the modal host for cache affinity. An explicit caller header wins.
  // OSS ingress deployments opt in to this routing.
  const url = typeof input === "string" ? input : input.toString();
  // A retried attempt re-sends the whole body, so its progress restarts from zero.
  const retryAttempt = (requestInit: RequestInit, routing: { unkeyed?: boolean } = {}) => {
    onUploadProgress?.(0, null);
    return hostFetch(url, requestInit, { ...routing, onUploadProgress });
  };
  // Resolve this session's host BEFORE deriving the slice key below, so a fresh
  // session sub-path request keys to the right replica on the first attempt
  // instead of guessing the modal host and self-healing via the keyless retry.
  // Null (the common case: warm map, non-session route, or standalone) means no
  // bootstrap is needed — we skip the await so the fetch still dispatches in the
  // same tick, exactly as before the gate.
  const hostResolve = beginSessionHostResolve(url, init?.method);
  if (hostResolve !== null) await hostResolve;
  // Whether WE (not the caller) stamped a host's slice key on this request; only
  // then is a keyless re-address meaningful on a wrong-replica (wrong_replica) response.
  let stampedSliceKey = false;
  // The host this request is FOR, even when we deliberately send it keyless
  // (demoted). Lets the retry logic below demote/un-demote the right host.
  let derivedHostId: string | null = null;
  // Sent without a key because its host's tunnels connected without one.
  let unkeyed = false;
  // Session-plane writes announce projects_changed in-process to the updates socket.
  // A wrong_replica reply to either is returned as-is.
  let hostless = false;
  const callerKeyed = headers.has(SLICE_KEY_HEADER);
  if (!callerKeyed && isHostRoutingEnabled()) {
    const scope = hostScopeForUrl(url);
    if (isManagedLaunchRequest(url, init?.body)) {
      derivedHostId = hostIdFromBody(url, init?.body);
    } else if (scope.scoped) {
      derivedHostId = scope.hostId;
    } else if (isBodyHostKeyedRequest(url, init?.body)) {
      derivedHostId = hostIdFromBody(url, init?.body);
    } else if (scheduledTaskHostId(url, init) !== null) {
      derivedHostId = scheduledTaskHostId(url, init);
    } else {
      hostless = true;
    }
    // Skip keying a host we've already PROVEN routes keyless (its tunnels dialed
    // in without a key → they live on the default replica). This spares the long
    // tail of control paths (approve/stop/interrupt/…) from each needing a
    // server-side wrong-replica guard: once demoted, every request for this host
    // goes keyless from the start and reaches the tunnel first try. A demoted
    // host that still returns wrong_replica keyless is un-demoted below.
    if (derivedHostId && (!isDatabricksWorkspace() || !isHostKeyless(derivedHostId))) {
      headers.set(SLICE_KEY_HEADER, derivedHostId);
      stampedSliceKey = true;
    } else if (derivedHostId) {
      unkeyed = true;
    } else if (hostless) {
      headers.set(SLICE_KEY_HEADER, projectRoutingKey(url, init.method) ?? updatesRoutingKey());
    } else if (!headers.has(SLICE_KEY_HEADER)) {
      headers.set(SLICE_KEY_HEADER, clientRoutingKey());
    }
  }
  const recoverySessionId = sessionIdForRecovery(url, init?.method);
  const sentRouting = recoverySessionId === null ? null : getSessionHostRouting(recoverySessionId);
  // Bypass the browser HTTP cache for all API calls. Session
  // endpoints (GET /v1/sessions/{id}) carry volatile in-memory state
  // (pending_elicitations) that changes between fetches without any
  // URL change. Without no-store the browser may serve a stale
  // cached response — e.g. one captured before an elicitation was
  // published — causing the ApprovalCard to vanish on navigate-back.
  let res = await hostFetch(
    url,
    {
      ...init,
      headers,
      cache: "no-store",
    },
    { unkeyed, onUploadProgress },
  );

  // After a host switch this page can still key a session by its old host, which
  // neither that key nor the default replica reaches; follow the host the refusal
  // names. A managed launch stays keyed by the new host it launches.
  const resendKey =
    retryRouting &&
    isDatabricksWorkspace() &&
    !callerKeyed &&
    recoverySessionId !== null &&
    !isManagedLaunchRequest(url, init?.body)
      ? await _wrongReplicaResendKey(res)
      : null;
  const sentKey = unkeyed ? null : headers.get(SLICE_KEY_HEADER);
  if (recoverySessionId !== null && resendKey !== null && resendKey !== sentKey) {
    init?.signal?.throwIfAborted();
    // Correct only the original owner, preserving newer host and ancestry observations.
    const currentRouting = getSessionHostRouting(recoverySessionId);
    if (
      sentRouting !== null &&
      currentRouting.revision === sentRouting.revision &&
      currentRouting.ownerId === sentRouting.ownerId
    ) {
      setSessionHost(sentRouting.ownerId ?? recoverySessionId, resendKey);
    }
    // A keyless miss shows the default replica doesn't hold this host; don't retry it.
    if (sentKey === null) clearHostKeyless(resendKey);
    const keyedHeaders = new Headers(headers);
    keyedHeaders.set(SLICE_KEY_HEADER, resendKey);
    res = await retryAttempt({ ...init, headers: keyedHeaders, cache: "no-store" }, {});
    if (res.ok) clearHostKeyless(resendKey);
    derivedHostId = resendKey;
    stampedSliceKey = sentKey !== null;
    unkeyed = false;
  }

  // Wrong-replica fallback: a keyed request that reached the wrong replica comes
  // back 400 wrong_replica. Re-address ONCE with the key removed so it routes by
  // the default (client and host may be out of sync on which sharding strategy
  // the host registered under, so we can't know up front — try keyed, then fall
  // back). Only when WE stamped the key; a genuinely-offline runner returns
  // runner_unavailable and is not re-addressed here.
  if (retryRouting && isDatabricksWorkspace() && stampedSliceKey && (await _isWrongReplica(res))) {
    // Fresh Headers for the retry — mutating the first request's `headers`
    // object in place would also clear the key on the already-sent request
    // (callers/tests hold it by reference).
    const retryHeaders = new Headers(headers);
    retryHeaders.delete(SLICE_KEY_HEADER);
    res = await retryAttempt(
      {
        ...init,
        headers: retryHeaders,
        cache: "no-store",
      },
      { unkeyed: true },
    );
    // Only a successful keyless retry proves this host uses the default replica.
    // Failed retries must preserve the host key for subsequent requests.
    if (derivedHostId && res.ok) {
      markHostKeyless(derivedHostId);
    }
  } else if (
    retryRouting &&
    derivedHostId === null &&
    !hostless &&
    !callerKeyed &&
    isDatabricksWorkspace() &&
    (await _isWrongReplica(res))
  ) {
    // A session request whose host was unknown missed. Refresh its host (the first
    // managed message can outlive provisioning) and try that host's key; then try
    // the unkeyed default replica, which holds hosts whose tunnels connected
    // without a key.
    const sessionId = sessionIdForRecovery(url, init?.method);
    let hostId: string | null = null;
    let demoted = false;
    if (sessionId !== null) {
      init?.signal?.throwIfAborted();
      await resolveSessionHost(sessionId, { force: true });
      init?.signal?.throwIfAborted();
      hostId = getSessionHost(sessionId);
      demoted = hostId !== null && isHostKeyless(hostId);
      if (hostId !== null && !demoted) {
        const retryHeaders = new Headers(headers);
        retryHeaders.set(SLICE_KEY_HEADER, hostId);
        res = await retryAttempt({ ...init, headers: retryHeaders, cache: "no-store" }, {});
      }
    }
    if (await _isWrongReplica(res)) {
      const retryHeaders = new Headers(headers);
      retryHeaders.delete(SLICE_KEY_HEADER);
      res = await retryAttempt(
        { ...init, headers: retryHeaders, cache: "no-store" },
        { unkeyed: true },
      );
      if (hostId !== null && res.ok) {
        markHostKeyless(hostId);
      } else if (hostId !== null && demoted && (await _isWrongReplica(res))) {
        // The default replica missed too, so the demotion is stale: try the host's key.
        clearHostKeyless(hostId);
        const keyedHeaders = new Headers(headers);
        keyedHeaders.set(SLICE_KEY_HEADER, hostId);
        res = await retryAttempt({ ...init, headers: keyedHeaders, cache: "no-store" }, {});
      }
    }
  } else if (
    retryRouting &&
    isDatabricksWorkspace() &&
    derivedHostId &&
    unkeyed &&
    isHostKeyless(derivedHostId) &&
    (await _isWrongReplica(res))
  ) {
    // Keyless was the demoted host's route and still missed, so keying is the fix
    // (e.g. it re-registered keyed). Clear the demotion and re-send THIS request
    // once keyed; a keyed miss is returned as-is.
    clearHostKeyless(derivedHostId);
    const keyedHeaders = new Headers(headers);
    keyedHeaders.set(SLICE_KEY_HEADER, derivedHostId);
    res = await retryAttempt({ ...init, headers: keyedHeaders, cache: "no-store" }, {});
  }

  if (
    // When embedded, the host owns auth (e.g. cookie/session via
    // workspaceFetch) and a 401 should surface to the caller, not
    // trigger web's standalone OIDC redirect.
    !getOmnigentHostConfig().fetcher &&
    res.status === 401 &&
    !input.toString().includes("/v1/me") &&
    !input.toString().includes("/auth/") &&
    !isOnLoginPath()
  ) {
    // Session expired or cookie invalid — redirect to login IFF the
    // server actually has a login page. Don't redirect on /auth/*
    // paths (the LoginPage POSTs /auth/login and handles 401 itself)
    // or when we're already on a login page (avoid the loop).
    //
    // Source the login URL from the capabilities probe (/v1/info →
    // login_url): "/login" for accounts, "/auth/login" for OIDC, and
    // **null for header mode (no login)**. In header mode a stray 401
    // must NOT bounce the user to a phantom /login form — header is
    // the default for a bare local server, so we surface the 401 to
    // the caller instead. (serverLoginUrl from the /v1/me probe is a
    // fallback for the brief window before capabilities resolves.)
    // Once-only (see redirectToLogin): a burst of 401s from one page load
    // all reach here, and re-assigning the same URL per failure just piles
    // up navigations to a page we're already going to.
    const loginUrl = getCachedServerInfo()?.login_url ?? serverLoginUrl;
    if (loginUrl) redirectToLogin(loginUrl);
  }
  return res;
}

// A light authenticated read the SPA already makes at boot. It reaches the same
// auth edge as the stream and the sends, so its answer speaks for them.
const SIGN_IN_PROBE_PATH = "/v1/me";

/**
 * Whether the sign-in has expired, judged from one request that does not follow
 * redirects. A redirect to a login page or a 401/403 means a retry cannot renew the
 * sign-in. The edge answers an invalid session with a redirect, never an HTML 200,
 * so a 200 (such as a maintenance page) reads as not expired. A failed probe also
 * reads as not expired, and the caller keeps retrying.
 */
export async function isSignInExpired(signal?: AbortSignal): Promise<boolean> {
  try {
    const res = await observeServerResponse(
      () =>
        hostFetch(
          SIGN_IN_PROBE_PATH,
          { redirect: "manual", cache: "no-store", signal },
          { hostless: true },
        ),
      signal,
    );
    return res.type === "opaqueredirect" || res.status === 401 || res.status === 403;
  } catch {
    return false;
  }
}
