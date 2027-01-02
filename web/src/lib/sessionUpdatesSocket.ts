// Persistent WebSocket client for `WS /v1/sessions/updates`.
//
// Replaces the sidebar's 4 s HTTP poll of `GET /v1/sessions` with a single
// long-lived connection: the client tells the server which session ids it's
// displaying (the "watch-set"), and the server pushes a snapshot followed by
// diffs whenever those sessions change. See the server endpoint docstring in
// `omnigent/server/routes/sessions.py` for the wire protocol.
//
// This module owns only the transport (connect, reconnect, send watch-set,
// dispatch frames). SessionUpdatesProvider wires the parsed frames into the
// TanStack Query cache and derives the watch-set from it.
//
// Identity rides the transport exactly like the terminal-attach WebSocket:
// the browser cannot set `X-Forwarded-Email` on a WebSocket handshake, so we
// rely on the ingress / dev proxy to carry the authenticated identity. The
// id list is NEVER trusted from the client for authorization — the server
// access-checks every watched id against the connection's user.

import {
  getCachedServerInfo,
  isFeatureEnabled,
  resolveServerInfo,
  refreshServerInfoIfStale,
} from "@/lib/capabilities";
import {
  getOmnigentServerIdentity,
  isHostRoutingEnabled,
  resolveWebSocketUrl,
  runHostBackgroundTask,
} from "@/lib/host";
import { getCurrentUserId, resolveIdentity } from "@/lib/identity";
import { randomUUID } from "@/lib/randomUUID";
import { isPageHidden, nextReconnectDelay, RECONNECT_MAX_MS } from "@/lib/reconnectBackoff";
import { subscribeServerRecovered } from "@/lib/serverRestart";
import { SLICE_KEY_PARAM } from "@/lib/routingKey";
import {
  closeReasonRetryAfterMs,
  noteRateLimited,
  rateLimitRefusalCount,
  rateLimitWaitMs,
} from "@/lib/throttleWindow";
import { updatesRoutingKey } from "@/lib/sessionHost";
import type { SessionListWireItem } from "@/lib/sessionListCache";
import {
  SharedSessionUpdates,
  SERVER_MAX_WATCHED_TICKETS,
  type SharedUpdatesEnvironment,
  type TabChannel,
  type UpdatesTransport,
  type TicketWatch,
  type WatchOptions,
  ticketWatchesKey,
} from "@/lib/sharedSessionUpdates";

/** A frame pushed by the server over the updates stream. */
export type SessionUpdatesFrame =
  | { type: "snapshot"; items: SessionListWireItem[]; watched?: string[] }
  | { type: "changed"; items: SessionListWireItem[] }
  | { type: "removed"; ids: string[] }
  // A watched session was newly shared with the viewer; its row may be unchanged.
  | { type: "access_changed"; ids: string[] }
  | { type: "hosts_changed" }
  | { type: "projects_changed" }
  | { type: "heartbeat" }
  // Local control: a different socket now owns this tab's subscriptions.
  | { type: "ticket_subscriptions_reset" }
  | {
      type: "ticket_activity";
      project_id: string;
      ticket_id: string;
      position: number;
      approval_membership?: string | null;
    }
  | { type: "ticket_removed"; project_id: string; ticket_id: string }
  // Sent only to a project's owner on a socket that opted in with `changes`.
  | { type: "settings_changed"; project_id: string };

type FrameListener = (frame: SessionUpdatesFrame) => void;

// The server pushes a heartbeat every 30 s when a watch-set is idle (see
// `_SESSION_UPDATES_HEARTBEAT_INTERVAL_S`). If we go appreciably longer than
// that with no frame of any kind, the connection is silently dead — a
// half-open TCP socket or an idle-reaping proxy that never sent a close. The
// browser's `onclose` may not fire for a long time in that case, which would
// strand the sidebar (push is dead, and the HTTP fallback poll stays suspended
// because we still believe we're connected). This watchdog forces a reconnect
// so liveness is restored. Set to a little over 2× the heartbeat so a single
// late/dropped heartbeat doesn't churn the connection, but two missed in a row
// do. Exported so the watchdog test can advance fake timers to the exact
// threshold rather than hard-coding the literal.
export const HEARTBEAT_WATCHDOG_MS = 70_000;
const WAKE_SILENCE_MS = 50_000;

// The server closes a rate-limited socket with 1013, try again later.
const RATE_LIMITED_CLOSE_CODE = 1013;
/**
 * The server's application close for a project's settings subscription that has ended for
 * good (refused, or the project or Factory is off). A settings socket stops on it and waits
 * for its watchers or project to change, instead of reconnecting.
 */
export const SETTINGS_ENDED_CLOSE_CODE = 4020;
const MAX_FAILED_PROJECT_OPENS = 3;
const FACTORY_UPDATES_PATH = "/v1/factory/updates";
let factoryProjectId: string | null = null;

// A socket must stay open this long before its close resets the backoff ramp
// (and, while hidden, earns the fast retry), so a server that accepts and then
// drops every socket still backs off.
export const HEALTHY_CONNECTION_MS = 5_000;

/** The socket URL parameter that stands in for `PERMISSION_LEVELS_HEADER`. */
const PERMISSION_LEVELS_PARAM = "omnigent_permission_levels";

/**
 * Build the `ws(s)://` URL for the session-updates endpoint.
 *
 * Delegates to the host seam (`resolveWebSocketUrl`), exactly like the
 * terminal-attach socket: standalone builds the URL from the page origin
 * (whether served by the Omnigent server directly or through the Vite dev proxy),
 * and an embedding host rebases it onto its proxied WS surface.
 *
 * When host routing is enabled, append `?omnigent_slice_key=` (a browser
 * WebSocket handshake can't set request headers). The key is
 * {@link updatesRoutingKey}: the modal host (the one backing most of the user's
 * sessions), or the client's stored key when there is none. Discovery events
 * (`hosts_changed`, `projects_changed`, `session_added`) reach only streams on
 * the replica that published them, so the user's streams and the writes that publish them
 * share that replica, which also holds most of their sessions' tunnels.
 *
 * The modal host is resolved once and never changes for the page, so after that
 * every auto-reconnect rebuilds the identical URL (no connection churn). The provider
 * may call `start()` before the modal host resolves (a slow or failing session
 * list must not hold the stream back); it then calls `refreshRouting()` once the
 * host resolves so the socket moves to the resolved key.
 *
 * @returns The fully-qualified WebSocket URL.
 */
function buildUpdatesUrl(path = "/v1/sessions/updates", projectId = factoryProjectId): string {
  if (path === FACTORY_UPDATES_PATH && projectId !== null) {
    const key = encodeURIComponent(projectId);
    return resolveWebSocketUrl(`/v1/projects/${key}/factory/updates?${SLICE_KEY_PARAM}=${key}`);
  }
  // A browser WebSocket can't send PERMISSION_LEVELS_HEADER, so the comment
  // level is advertised as a query parameter; without it commenters read as read.
  const params = new URLSearchParams({ [PERMISSION_LEVELS_PARAM]: "comment" });
  if (isHostRoutingEnabled()) params.set(SLICE_KEY_PARAM, updatesRoutingKey());
  return resolveWebSocketUrl(`${path}?${params.toString()}`);
}

/**
 * The session-updates WebSocket itself. One instance per tab; it runs while
 * the tab is on its own or holds the socket its other tabs share (see
 * `sharedSessionUpdates.ts`).
 */
export class SessionUpdatesSocket implements UpdatesTransport {
  private ws: WebSocket | null = null;
  // The URL the current connection was opened with, to spot a stale routing key.
  private connectedUrl: string | null = null;
  private watched: string[] = [];
  private watchedKey = "";
  private tickets: TicketWatch[] = [];
  private ticketsKey = "";
  private ticketsEnabled = false;
  private readonly listeners = new Set<FrameListener>();
  private readonly statusListeners = new Set<() => void>();
  private connected = false;
  private failedAttempts = 0;
  private failedProjectOpens = 0;
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  // When the pending reconnect was scheduled, and when it is due.
  private reconnectScheduledAt = 0;
  private reconnectDueAt = 0;
  private unsubscribeRecovered: (() => void) | null = null;
  // When the current socket opened; null until its handshake completes.
  private openedAt: number | null = null;
  // The page's 429 count when the current dial started, to see a refusal during its handshake.
  private refusalsAtDial = 0;
  // Set when the pending reconnect timer was scheduled on the hidden cadence.
  private hiddenRetryPending = false;
  // Set once the pending reconnect has waited for a rate-limit window that
  // opened or grew after it was scheduled; it then dials, whatever comes next.
  private redialDeferred = false;
  // Set while the pending reconnect timer is waiting out the page's rate-limit window.
  private waitingOutWindow = false;
  // The page's 429 count when a request got through while the pending reconnect
  // waited: the window those 429s opened doesn't hold it back, a later 429's does.
  private recoveredAtRefusals: number | null = null;
  private watchdogTimer: ReturnType<typeof setTimeout> | null = null;
  private lastFrameAt = 0;
  private started = false;
  // Watch-sets sent on this connection that the server hasn't answered yet, oldest first.
  private unansweredWatches: string[][] = [];
  // The watch-set behind the server's latest snapshot on this connection.
  private serverWatched: ReadonlySet<string> = new Set();
  private snapshotAnswered = false;

  private readonly path: string;
  // Project change kinds this socket opts in to; sent only on a per-project route.
  private readonly changes: readonly string[];

  constructor(path = "/v1/sessions/updates", changes: readonly string[] = []) {
    this.path = path;
    this.changes = changes;
  }

  /** Whether this socket is currently routed to a project (not the root fallback). */
  routesToProject(): boolean {
    return this.routedProjectId !== null;
  }

  // A restart and a rejected upgrade look alike. Retry on the root route with
  // the same watches and backoff, keeping the tab-sharing group project-specific.
  private get routedProjectId(): string | null {
    // A settings socket has no root form, so it keeps retrying the project route.
    const fallsBack =
      this.failedProjectOpens >= MAX_FAILED_PROJECT_OPENS && this.changes.length === 0;
    return this.path === FACTORY_UPDATES_PATH && !fallsBack ? factoryProjectId : null;
  }

  /** Open the connection (idempotent). */
  start(): void {
    if (this.started) return;
    if (this.path === FACTORY_UPDATES_PATH && getCachedServerInfo()?.ticket_activity_push !== true)
      return;
    // A settings socket never dials the root route, so with no project route it stays stopped.
    if (this.changes.length > 0 && this.routedProjectId === null) return;
    this.started = true;
    if (typeof document !== "undefined") {
      document.addEventListener("visibilitychange", this.onVisibilityChange);
    }
    if (typeof window !== "undefined") window.addEventListener("online", this.onOnline);
    this.unsubscribeRecovered = subscribeServerRecovered(this.onServerRecovered);
    if (this.routedProjectId !== null) this.redial();
    else this.connect();
  }

  /** Close the connection and stop reconnecting. */
  stop(): void {
    this.started = false;
    this.failedProjectOpens = 0;
    // A later start() ramps from the base again instead of inheriting a
    // saturated delay from an outage that may be long over.
    this.failedAttempts = 0;
    if (typeof document !== "undefined") {
      document.removeEventListener("visibilitychange", this.onVisibilityChange);
    }
    if (typeof window !== "undefined") window.removeEventListener("online", this.onOnline);
    this.unsubscribeRecovered?.();
    this.unsubscribeRecovered = null;
    this.clearWatchdog();
    this.clearReconnect();
    const ws = this.ws;
    this.ws = null;
    if (ws) {
      // Drop handlers first so the close doesn't schedule a reconnect.
      ws.onopen = null;
      ws.onmessage = null;
      ws.onerror = null;
      ws.onclose = null;
      ws.close();
    }
    this.setConnected(false);
  }

  /**
   * Whether the stream is currently open. Consumers use this to tune their
   * HTTP fallback cadence: a live stream keeps watched rows fresh by push,
   * but list-level discovery still needs occasional reconciliation.
   *
   * @returns `true` when the WebSocket is open.
   */
  isConnected(): boolean {
    return this.connected;
  }

  /**
   * Subscribe to connection-state changes (for ``useSyncExternalStore``).
   *
   * @param listener - Called whenever {@link isConnected} flips.
   * @returns An unsubscribe function.
   */
  subscribeStatus(listener: () => void): () => void {
    this.statusListeners.add(listener);
    return () => this.statusListeners.delete(listener);
  }

  private setConnected(value: boolean): void {
    if (this.connected === value) return;
    this.connected = value;
    for (const listener of this.statusListeners) listener();
  }

  /**
   * Update the set of session ids to watch. Sent to the server immediately
   * when connected. A no-op when the set is unchanged (order-insensitive),
   * so callers can recompute and push freely without churning the server.
   *
   * @param ids - Conversation ids currently displayed.
   * @param options - `force` re-sends an unchanged set, which makes the server
   *   restate it in a snapshot. `tickets` is capped at SERVER_MAX_WATCHED_TICKETS
   *   and updates in the same message; `forceTickets` re-acknowledges unchanged ticket interests.
   */
  setWatched(ids: string[], options?: WatchOptions): void {
    const key = [...ids].sort().join(",");
    const tickets = options?.tickets?.slice(0, SERVER_MAX_WATCHED_TICKETS);
    const ticketsKey = tickets === undefined ? this.ticketsKey : ticketWatchesKey(tickets);
    if (
      key === this.watchedKey &&
      ticketsKey === this.ticketsKey &&
      options?.force !== true &&
      options?.forceTickets !== true
    )
      return;
    this.watchedKey = key;
    this.watched = ids;
    if (tickets !== undefined) {
      if (tickets.length > 0) this.ticketsEnabled = true;
      this.tickets = tickets;
      this.ticketsKey = ticketsKey;
    }
    this.sendWatch();
  }

  setWatchedTickets(tickets: TicketWatch[], options?: { force?: boolean }): void {
    this.setWatched(this.watched, { tickets, forceTickets: options?.force });
  }

  /**
   * Whether the server was watching `id` when it sent the frame now being
   * delivered to subscribers.
   *
   * The server answers every watch request with exactly one snapshot, in
   * order, so the latest snapshot says which request it has reached.
   */
  isWatching(id: string): boolean {
    return this.serverWatched.has(id);
  }

  /**
   * Subscribe to parsed server frames.
   *
   * @param listener - Called for every frame received.
   * @returns An unsubscribe function.
   */
  subscribe(listener: FrameListener): () => void {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  }

  /**
   * Reconnect right away when the routing key changed since this connection
   * opened (the modal host resolves after the socket may already be up), so the
   * stream lands on the replica that receives the user's discovery events.
   * A project switch skips the old route's backoff but still waits out rate limits.
   */
  refreshRouting(): void {
    if (!this.started || this.connectedUrl === buildUpdatesUrl(this.path)) return;
    this.failedProjectOpens = 0;
    if (this.reconnectTimer !== null) {
      if (this.path !== FACTORY_UPDATES_PATH) return;
      this.failedAttempts = 0;
      this.clearReconnect();
      this.redial();
      return;
    }
    this.stop();
    this.start();
  }

  private connect(): void {
    this.openedAt = null;
    this.refusalsAtDial = rateLimitRefusalCount();
    const projectId = this.routedProjectId;
    let ws: WebSocket;
    try {
      this.connectedUrl = buildUpdatesUrl(this.path, projectId);
      ws = new WebSocket(this.connectedUrl);
    } catch (err) {
      // Construction can throw on a malformed URL / blocked context; treat
      // it as a failed open and retry with backoff.
      console.warn("[session-updates] WebSocket construction failed", err);
      this.scheduleReconnect();
      return;
    }
    this.ws = ws;
    // A new connection starts with the server watching nothing.
    this.unansweredWatches = [];
    this.serverWatched = new Set();
    this.snapshotAnswered = false;
    ws.onopen = () => {
      this.openedAt = Date.now();
      this.lastFrameAt = this.openedAt;
      if (projectId !== null) this.failedProjectOpens = 0;
      this.setConnected(true);
      // Start the silence watchdog: from here we expect at least a
      // heartbeat within the window or we treat the link as dead.
      this.armWatchdog();
      this.sendWatch();
    };
    ws.onmessage = (event) => this.handleMessage(event);
    ws.onerror = () => {
      // `onerror` is always followed by `onclose`; let close drive retry.
    };
    ws.onclose = (event) => {
      // A rate-limit close's reason may name how long to wait.
      if (event.code === RATE_LIMITED_CLOSE_CODE) {
        noteRateLimited(closeReasonRetryAfterMs(event.reason));
      }
      if (event.code === SETTINGS_ENDED_CLOSE_CODE && this.changes.length > 0) {
        this.stop();
        return;
      }
      const wasHealthy =
        this.openedAt !== null && Date.now() - this.openedAt >= HEALTHY_CONNECTION_MS;
      this.ws = null;
      this.clearWatchdog();
      this.setConnected(false);
      // Only a connection that stayed up restarts the ramp; one dropped right
      // after opening keeps backing off instead of redialing every 250 ms.
      if (wasHealthy) this.failedAttempts = 0;
      if (!this.started) return;
      this.scheduleReconnect(wasHealthy);
    };
  }

  /**
   * (Re)arm the silence watchdog. Called on connect and on every received
   * frame, so a steady stream of heartbeats / deltas keeps pushing the
   * deadline out; a stall trips {@link handleWatchdogExpiry}.
   */
  private armWatchdog(): void {
    this.clearWatchdog();
    this.watchdogTimer = setTimeout(() => {
      this.watchdogTimer = null;
      this.handleWatchdogExpiry();
    }, HEARTBEAT_WATCHDOG_MS);
  }

  private clearWatchdog(): void {
    if (this.watchdogTimer !== null) {
      clearTimeout(this.watchdogTimer);
      this.watchdogTimer = null;
    }
  }

  /**
   * No frame arrived within the watchdog window — assume the socket is
   * silently dead and force a reconnect. Closing it runs the normal
   * `onclose` path (mark disconnected → schedule reconnect with backoff),
   * which also flips consumers back to their HTTP fallback poll until the
   * stream is live again.
   */
  private handleWatchdogExpiry(): void {
    if (!this.started || this.ws === null) return;
    console.warn(`[session-updates] no frame in ${HEARTBEAT_WATCHDOG_MS} ms; reconnecting`);
    // close() drives onclose → setConnected(false) → scheduleReconnect.
    this.ws.close();
  }

  /**
   * When the page becomes visible, skip the long wait only for a retry
   * scheduled on the hidden cadence (see reconnectBackoff.ts); a retry
   * scheduled while visible keeps its short ramp, so a hide/show flap can't
   * bypass the backoff.
   */
  private readonly onVisibilityChange = (): void => {
    if (document.hidden || !this.started) return;
    if (this.recycleIfSilent()) return;
    if (this.reconnectTimer !== null && this.ws === null && this.hiddenRetryPending) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
      this.hiddenRetryPending = false;
      // Skip the hidden stretch, but not the page's rate-limit window.
      const waitMs = rateLimitWaitMs();
      if (waitMs > 0) {
        this.redialDeferred = true;
        this.waitingOutWindow = true;
        this.reconnectTimer = setTimeout(this.redial, waitMs);
      } else this.connect();
    }
  };

  private readonly onOnline = (): void => {
    this.recycleIfSilent();
  };

  private recycleIfSilent(): boolean {
    if (!this.connected || Date.now() - this.lastFrameAt <= WAKE_SILENCE_MS) return false;
    this.stop();
    this.start();
    return true;
  }

  /**
   * A request got through after refused ones, so the limit may have lifted: a reconnect
   * waiting out the page's rate-limit window goes now, and an ordinary one keeps its
   * backoff (at most the usual cap) but no longer waits out that window.
   */
  private readonly onServerRecovered = (): void => {
    if (this.reconnectTimer === null || this.hiddenRetryPending) return;
    if (this.waitingOutWindow) {
      clearTimeout(this.reconnectTimer);
      this.redial();
      return;
    }
    this.recoveredAtRefusals = rateLimitRefusalCount();
    const usualDueAt = this.reconnectScheduledAt + RECONNECT_MAX_MS;
    if (this.reconnectDueAt <= usualDueAt) return;
    clearTimeout(this.reconnectTimer);
    this.reconnectDueAt = usualDueAt;
    this.reconnectTimer = setTimeout(this.redial, Math.max(0, usualDueAt - Date.now()));
  };

  private clearReconnect(): void {
    if (this.reconnectTimer !== null) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    this.hiddenRetryPending = false;
    this.redialDeferred = false;
    this.waitingOutWindow = false;
    this.recoveredAtRefusals = null;
  }

  private readonly redial = (): void => {
    this.reconnectTimer = null;
    this.hiddenRetryPending = false;
    this.waitingOutWindow = false;
    if (!this.started) return;
    // Another request's 429 may have opened or extended the page's rate-limit
    // window while this retry waited. Wait that out, but only once: other
    // panels' 429s keep extending it, and rechecking every time would hold the
    // socket back for as long as the limit lasts.
    const recovered = this.recoveredAtRefusals === rateLimitRefusalCount();
    const waitMs = this.redialDeferred || recovered ? 0 : rateLimitWaitMs();
    if (waitMs > 0) {
      this.redialDeferred = true;
      this.waitingOutWindow = true;
      this.reconnectTimer = setTimeout(this.redial, waitMs);
      return;
    }
    this.redialDeferred = false;
    this.recoveredAtRefusals = null;
    this.connect();
  };

  /**
   * @param afterHealthyConnection - The closed socket stayed open for
   *   {@link HEALTHY_CONNECTION_MS}. Its retry keeps the visible ramp even while
   *   hidden: the socket is a hidden tab's only feed for notifications.
   */
  private scheduleReconnect(afterHealthyConnection = false): void {
    if (!this.started || this.reconnectTimer !== null) return;
    // Browsers hide an upgrade's 429: a handshake refused for rate limiting keeps the
    // project route and waits out the window (see nextReconnectDelay).
    const failedOpen = this.openedAt === null;
    // Only a 429 noted during this dial marks the failure as a refusal.
    const refusedByLimit = failedOpen && rateLimitRefusalCount() !== this.refusalsAtDial;
    if (this.routedProjectId !== null && failedOpen && !refusedByLimit)
      this.failedProjectOpens += 1;
    this.failedAttempts += 1;
    const hidden = !afterHealthyConnection && isPageHidden();
    this.hiddenRetryPending = hidden;
    const delay = nextReconnectDelay(this.failedAttempts, hidden, true);
    this.waitingOutWindow = false;
    this.reconnectScheduledAt = Date.now();
    this.reconnectDueAt = this.reconnectScheduledAt + delay;
    this.reconnectTimer = setTimeout(this.redial, delay);
  }

  private sendWatch(): void {
    if (this.ws?.readyState === WebSocket.OPEN) {
      this.ws.send(
        JSON.stringify({
          type: "watch",
          session_ids: this.watched,
          ...(this.path === FACTORY_UPDATES_PATH && this.ticketsEnabled
            ? { tickets: this.tickets }
            : {}),
          ...(this.changes.length > 0 && this.routedProjectId !== null
            ? { changes: this.changes }
            : {}),
        }),
      );
      this.unansweredWatches.push(this.watched);
    }
  }

  private handleMessage(event: MessageEvent): void {
    // Any inbound message — even a heartbeat or one we can't parse — proves
    // the link is alive, so push the silence deadline out.
    this.armWatchdog();
    this.lastFrameAt = Date.now();
    if (typeof event.data !== "string") return;
    let frame: SessionUpdatesFrame;
    try {
      frame = JSON.parse(event.data) as SessionUpdatesFrame;
    } catch {
      return;
    }
    if (frame.type === "snapshot") {
      const answered = this.unansweredWatches.shift();
      if (answered !== undefined) {
        this.serverWatched = new Set(answered);
        if (!this.snapshotAnswered) frame = { ...frame, watched: answered };
        this.snapshotAnswered = true;
      }
    }
    const dispatch = () => {
      for (const listener of this.listeners) listener(frame);
    };
    // A heartbeat only proves liveness. Any other frame can make listeners
    // refetch, so it runs as its own host task.
    if (frame.type === "heartbeat") dispatch();
    else runHostBackgroundTask("session_update", dispatch);
  }
}

const SHARED_UPDATES_FEATURE = "shared_session_updates_socket";

/**
 * The part of a socket URL that says which tabs may share it: the endpoint, the
 * routing key, which picks the replica, and the permission levels the socket
 * asks for. A tab whose socket doesn't ask for the comment level, such as one
 * still running an older build, reads a commenter as read, so it never shares
 * with a tab whose socket does. Anything else a host appends (a CSRF token, say)
 * differs between tabs and must not reach a lock or channel name.
 */
function sharingScopeUrl(url: string): string | null {
  let parsed: URL;
  try {
    parsed = new URL(url);
  } catch {
    return null;
  }
  const endpoint = parsed.origin + parsed.pathname;
  const routingKey = parsed.searchParams.get(SLICE_KEY_PARAM);
  const levels = parsed.searchParams.get(PERMISSION_LEVELS_PARAM);
  // A socket that asks for no levels keeps the scope older builds compute.
  return JSON.stringify(levels === null ? [endpoint, routingKey] : [endpoint, routingKey, levels]);
}

/**
 * What this tab needs to share a socket with the browser's other tabs, or
 * null to keep its own: the release flag is off, the browser lacks Web Locks
 * or BroadcastChannel, or the server or the user isn't known.
 */
function sharedUpdatesEnvironment(path = "/v1/sessions/updates"): SharedUpdatesEnvironment | null {
  if (!isFeatureEnabled(getCachedServerInfo() ?? "loading", SHARED_UPDATES_FEATURE)) {
    return null;
  }
  if (typeof navigator === "undefined" || typeof navigator.locks?.request !== "function") {
    return null;
  }
  if (typeof BroadcastChannel === "undefined") return null;
  // An embedding host can proxy several servers behind one origin, and one
  // browser can hold several users' tabs. Only tabs that would open the same
  // socket as the same user may share one.
  const server = getOmnigentServerIdentity();
  const user = getCurrentUserId();
  const socket = sharingScopeUrl(buildUpdatesUrl(path));
  if (server === null || user === null || socket === null) return null;
  return {
    locks: navigator.locks,
    openChannel: (name) => new BroadcastChannel(name) as TabChannel,
    scope: JSON.stringify([server, socket, user]),
    tabId: randomUUID(),
  };
}

/**
 * What a tab that could not share yet is waiting for, or null when nothing is
 * pending. The app renders before the server's features and the signed-in user
 * have loaded, in either order. The user is only asked for once the flag is
 * known to be on, so a server without sharing sees no extra request.
 */
function sharedUpdatesEligibilityPending(): Promise<unknown> | null {
  const identityPending = (): Promise<unknown> | null =>
    isFeatureEnabled(getCachedServerInfo() ?? "loading", SHARED_UPDATES_FEATURE) &&
    getCurrentUserId() === null
      ? resolveIdentity()
      : null;
  if (getCachedServerInfo() === null) return resolveServerInfo().then(identityPending);
  return identityPending();
}

/** The current tab's session-updates connection: its own socket, or a share of another tab's. */
export const sessionUpdatesSocket = new SharedSessionUpdates(
  new SessionUpdatesSocket(),
  () => sharedUpdatesEnvironment(),
  sharedUpdatesEligibilityPending,
);
sessionUpdatesSocket.subscribeStatus(() => {
  if (sessionUpdatesSocket.isConnected()) refreshServerInfoIfStale();
});

/** Factory watches use their own connection and tab-sharing scope. */
export const factoryUpdatesSocket = new SharedSessionUpdates(
  new SessionUpdatesSocket(FACTORY_UPDATES_PATH),
  () => sharedUpdatesEnvironment(FACTORY_UPDATES_PATH),
  sharedUpdatesEligibilityPending,
);

/**
 * An owner board's own per-project connection for settings changes. It is not
 * tab-shared: each tab that shows the owner's board opens one, with no ticket watches.
 */
export const factorySettingsSocket = new SessionUpdatesSocket(FACTORY_UPDATES_PATH, ["settings"]);

/** Move both the transport and its tab-sharing group to the displayed project. */
export function setFactoryUpdatesProject(projectId: string | null): void {
  const route = getCachedServerInfo()?.factory_project_updates ? projectId : null;
  if (factoryProjectId === route) return;
  factoryProjectId = route;
  factoryUpdatesSocket.refreshRouting();
  // Stop first: a started socket reroutes by starting again, which would dial the root route.
  if (route === null) factorySettingsSocket.stop();
  else factorySettingsSocket.refreshRouting();
}

/**
 * Resolve with the first pushed session row matching `match`.
 *
 * The server announces a session on this stream as soon as its row is
 * written — well before a `POST /v1/sessions` that waits on a host runner
 * launch answers with the same id. A caller that knows what it just asked
 * for can use this to learn its own session's id early and open the chat
 * without waiting for the create.
 *
 * The stream carries EVERY session that becomes visible to this user —
 * created in another tab, started by a scheduled task, or just shared with
 * them — and restates rows already on screen on each snapshot. So `match`
 * must identify one specific expected session; "anything new" would hand
 * back somebody else's.
 *
 * @param match - Predicate over each row of a snapshot/changed frame.
 * @param signal - Stops listening when aborted, resolving `null` so the
 *   caller can fall back to its own result.
 * @returns The first matching row, or `null` if aborted before one arrived.
 */
export function nextPushedSession(
  match: (item: SessionListWireItem) => boolean,
  signal: AbortSignal,
): Promise<SessionListWireItem | null> {
  if (signal.aborted) return Promise.resolve(null);
  return new Promise((resolve) => {
    let unsubscribe = () => {};
    const onAbort = () => {
      unsubscribe();
      resolve(null);
    };
    unsubscribe = sessionUpdatesSocket.subscribe((frame) => {
      if (frame.type !== "snapshot" && frame.type !== "changed") return;
      const found = frame.items.find(match);
      if (found === undefined) return;
      unsubscribe();
      signal.removeEventListener("abort", onAbort);
      resolve(found);
    });
    signal.addEventListener("abort", onAbort, { once: true });
  });
}
