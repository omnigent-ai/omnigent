import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as capabilities from "./capabilities";
import {
  HIDDEN_RECONNECT_JITTER_MS,
  HIDDEN_RECONNECT_MS,
  RECONNECT_BASE_MS,
  RECONNECT_MAX_MS,
  RECONNECT_STRETCH_AFTER,
} from "./reconnectBackoff";
import { observeServerResponse } from "./serverRestart";
import type * as ServerRestartModule from "./serverRestart";
import type * as SocketModule from "./sessionUpdatesSocket";
import type * as ThrottleModule from "./throttleWindow";
import {
  RATE_LIMIT_WAIT_JITTER,
  noteRateLimited,
  resetRateLimitWindowForTests,
} from "./throttleWindow";
import {
  HEALTHY_CONNECTION_MS,
  HEARTBEAT_WATCHDOG_MS,
  nextPushedSession,
  SessionUpdatesSocket,
  sessionUpdatesSocket,
} from "./sessionUpdatesSocket";

// Minimal stand-in for the browser WebSocket: records sends/closes and lets
// the test drive the lifecycle (open, message) by hand. A real socket can't be
// opened in jsdom, and we need deterministic control over when frames arrive
// relative to the watchdog deadline — so this is the transport-level mock the
// testing guide allows.
class FakeWebSocket {
  static readonly OPEN = 1;
  static instances: FakeWebSocket[] = [];

  readyState = 0; // CONNECTING
  onopen: (() => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  onerror: (() => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  closeCount = 0;
  readonly url: string;

  constructor(url: string) {
    // Plain field assignment, not a TS parameter property — the latter is
    // forbidden by `erasableSyntaxOnly` in tsconfig.app.json.
    this.url = url;
    FakeWebSocket.instances.push(this);
  }

  readonly sent: unknown[] = [];
  send(message: string): void {
    this.sent.push(JSON.parse(message));
  }

  close(code = 1000, reason = ""): void {
    this.closeCount += 1;
    this.readyState = 3; // CLOSED
    this.onclose?.({ code, reason } as CloseEvent);
  }

  /** Test helper: complete the handshake (fires the socket's onopen). */
  open(): void {
    this.readyState = FakeWebSocket.OPEN;
    this.onopen?.();
  }

  /** Test helper: deliver one server text frame. */
  emit(payload: unknown): void {
    this.onmessage?.({ data: JSON.stringify(payload) } as MessageEvent);
  }
}

/** The socket constructed most recently by start()/reconnect. */
function latestWs(): FakeWebSocket {
  const ws = FakeWebSocket.instances.at(-1);
  if (!ws) throw new Error("no WebSocket was constructed");
  return ws;
}

describe("sessionUpdatesSocket heartbeat watchdog", () => {
  beforeEach(async () => {
    vi.useFakeTimers();
    vi.stubGlobal(
      "fetch",
      async () => new Response(JSON.stringify({ ticket_activity_push: true })),
    );
    await capabilities.resolveServerInfo();
    FakeWebSocket.instances = [];
    vi.stubGlobal("WebSocket", FakeWebSocket as unknown as typeof WebSocket);
  });

  afterEach(() => {
    // Tear down the shared singleton's connection + timers so cases don't leak
    // into each other, then restore real timers/globals.
    sessionUpdatesSocket.stop();
    vi.restoreAllMocks();
    vi.clearAllTimers();
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
    vi.useRealTimers();
  });

  // The transport boundary catches flag leaks and accidental reuse of the session endpoint.
  it.each([false, true])("opens the Factory socket only when available: %s", async (enabled) => {
    vi.resetModules();
    vi.stubGlobal(
      "fetch",
      async () =>
        new Response(
          JSON.stringify({
            features: { factory: enabled },
            ticket_activity_push: enabled,
          }),
        ),
    );
    const { resolveServerInfo } = await import("./capabilities");
    const { SessionUpdatesSocket: Transport } = await import("./sessionUpdatesSocket");
    await resolveServerInfo();
    const socket = new Transport("/v1/factory/updates");
    socket.start();
    expect(FakeWebSocket.instances).toHaveLength(enabled ? 1 : 0);
    if (enabled) expect(new URL(latestWs().url).pathname).toBe("/v1/factory/updates");
    socket.stop();
    const sessions = new Transport();
    sessions.setWatchedTickets([{ project_id: "project", ticket_id: "ticket" }]);
    sessions.start();
    latestWs().open();
    expect(latestWs().sent.at(-1)).toEqual({ type: "watch", session_ids: [] });
    sessions.stop();
  });

  it("sends atomic session and ticket changes once and re-acknowledges ticket-only force", () => {
    const socket = new SessionUpdatesSocket("/v1/factory/updates");
    socket.start();
    const ws = latestWs();
    ws.open();
    const before = ws.sent.length;
    const ticket = { project_id: "project", ticket_id: "ticket" };
    socket.setWatched(["session"], { tickets: [ticket] });
    expect(ws.sent).toHaveLength(before + 1);
    expect(ws.sent.at(-1)).toEqual({ type: "watch", session_ids: ["session"], tickets: [ticket] });
    socket.setWatched(["session"], { tickets: [ticket] });
    expect(ws.sent).toHaveLength(before + 1);
    socket.setWatched(["session"], { tickets: [ticket], forceTickets: true });
    expect(ws.sent).toHaveLength(before + 2);
    socket.stop();
  });

  it("retains ticket watches on sidebar changes and reconnect, and explicitly clears the last one", () => {
    const socket = new SessionUpdatesSocket("/v1/factory/updates");
    socket.start();
    const first = latestWs();
    first.open();
    expect(first.sent.at(-1)).toEqual({ type: "watch", session_ids: [] });
    const ticket = { project_id: "project", ticket_id: "ticket" };
    socket.setWatchedTickets([ticket]);
    socket.setWatched(["session"]);
    expect(first.sent.at(-1)).toEqual({
      type: "watch",
      session_ids: ["session"],
      tickets: [ticket],
    });
    first.close();
    vi.advanceTimersByTime(1000);
    latestWs().open();
    expect(latestWs().sent.at(-1)).toEqual({
      type: "watch",
      session_ids: ["session"],
      tickets: [ticket],
    });
    socket.setWatchedTickets([]);
    expect(latestWs().sent.at(-1)).toEqual({
      type: "watch",
      session_ids: ["session"],
      tickets: [],
    });
    socket.stop();
  });

  it("routes an OSS WebSocket by the same host key after reconnecting", async () => {
    vi.resetModules();
    vi.stubEnv("VITE_OMNIGENT_HOST_ROUTING", "true");
    const { resolveModalHost, setSessionHost } = await import("./sessionHost");
    const { sessionUpdatesSocket: socket } = await import("./sessionUpdatesSocket");
    setSessionHost("sess_oss", "host_oss");
    resolveModalHost(["host_oss"]);
    try {
      socket.start();
      const first = latestWs();
      expect(new URL(first.url).searchParams.get("omnigent_slice_key")).toBe("host_oss");
      first.open();
      first.close();
      vi.advanceTimersByTime(RECONNECT_CEILING_MS);
      expect(latestWs()).not.toBe(first);
      expect(latestWs().url).toBe(first.url);
    } finally {
      socket.stop();
      vi.resetModules();
    }
  });

  it("moves an open socket onto the modal host once it resolves", async () => {
    vi.resetModules();
    vi.stubEnv("VITE_OMNIGENT_HOST_ROUTING", "true");
    const { resolveModalHost, setSessionHost } = await import("./sessionHost");
    const { sessionUpdatesSocket: socket } = await import("./sessionUpdatesSocket");
    try {
      socket.start();
      const first = latestWs();
      const clientKey = new URL(first.url).searchParams.get("omnigent_slice_key");
      expect(clientKey).toMatch(/^[0-9a-f]{32}$/);
      first.open();
      socket.setWatched(["sess_open"]);

      // Unchanged key: no churn.
      socket.refreshRouting();
      expect(latestWs()).toBe(first);

      setSessionHost("sess_oss", "host_oss");
      resolveModalHost(["host_oss"]);
      socket.refreshRouting();
      const second = latestWs();
      expect(second).not.toBe(first);
      expect(first.closeCount).toBe(1);
      expect(new URL(second.url).searchParams.get("omnigent_slice_key")).toBe("host_oss");
      second.open();
      expect(second.sent.at(-1)).toEqual({ type: "watch", session_ids: ["sess_open"] });
    } finally {
      socket.stop();
      vi.resetModules();
    }
  });

  it("replaces a socket that is still connecting when the modal host resolves", async () => {
    vi.resetModules();
    vi.stubEnv("VITE_OMNIGENT_HOST_ROUTING", "true");
    const { resolveModalHost, setSessionHost } = await import("./sessionHost");
    const { sessionUpdatesSocket: socket } = await import("./sessionUpdatesSocket");
    try {
      socket.start();
      const first = latestWs();
      socket.setWatched(["sess_open"]);

      setSessionHost("sess_oss", "host_oss");
      resolveModalHost(["host_oss"]);
      socket.refreshRouting();
      const second = latestWs();
      expect(second).not.toBe(first);
      expect(first.closeCount).toBe(1);
      first.open();
      expect(first.sent).toEqual([]);
      second.open();
      expect(second.sent.at(-1)).toEqual({ type: "watch", session_ids: ["sess_open"] });
      expect(second.closeCount).toBe(0);
    } finally {
      socket.stop();
      vi.resetModules();
    }
  });

  it("keeps session backoff when the modal host resolves during a pending retry", async () => {
    vi.resetModules();
    vi.stubEnv("VITE_OMNIGENT_HOST_ROUTING", "true");
    const { resolveModalHost } = await import("./sessionHost");
    const { sessionUpdatesSocket: socket } = await import("./sessionUpdatesSocket");
    vi.spyOn(Math, "random").mockReturnValue(0);
    try {
      socket.start();
      latestWs().close(1006);
      vi.advanceTimersByTime(RECONNECT_BASE_MS / 2);
      latestWs().close(1006);

      resolveModalHost(["host"]);
      socket.refreshRouting();
      vi.advanceTimersByTime(RECONNECT_BASE_MS);
      const retry = latestWs();
      expect(new URL(retry.url).searchParams.get("omnigent_slice_key")).toBe("host");

      retry.close(1006);
      // With minimum jitter the third failure waits twice the base delay.
      vi.advanceTimersByTime(2 * RECONNECT_BASE_MS - 1);
      expect(latestWs()).toBe(retry);
      vi.advanceTimersByTime(1);
      expect(latestWs()).not.toBe(retry);
    } finally {
      socket.stop();
      vi.resetModules();
    }
  });

  it("routes by the per-client key when no modal host was picked", async () => {
    vi.resetModules();
    vi.stubEnv("VITE_OMNIGENT_HOST_ROUTING", "true");
    const { resolveModalHost } = await import("./sessionHost");
    const { sessionUpdatesSocket: socket } = await import("./sessionUpdatesSocket");
    resolveModalHost([]);
    try {
      socket.start();
      const first = latestWs();
      expect(new URL(first.url).searchParams.get("omnigent_slice_key")).toMatch(/^[0-9a-f]{32}$/);
      first.open();
      first.close();
      vi.advanceTimersByTime(RECONNECT_CEILING_MS);
      expect(latestWs()).not.toBe(first);
      expect(latestWs().url).toBe(first.url);
    } finally {
      socket.stop();
      vi.resetModules();
    }
  });

  it("sends no host key when host routing is off, even with a modal host known", async () => {
    vi.resetModules();
    vi.stubEnv("VITE_OMNIGENT_HOST_ROUTING", "false");
    // Workspace mode turns routing on too; the dev config sets it from a workspace server URL.
    vi.stubEnv("VITE_DATABRICKS_WORKSPACE", "false");
    const { resolveModalHost, setSessionHost } = await import("./sessionHost");
    const { sessionUpdatesSocket: socket } = await import("./sessionUpdatesSocket");
    setSessionHost("sess_oss", "host_oss");
    resolveModalHost(["host_oss"]);
    try {
      socket.start();
      const first = latestWs();
      expect(new URL(first.url).searchParams.has("omnigent_slice_key")).toBe(false);
      first.open();
      first.close();
      vi.advanceTimersByTime(RECONNECT_CEILING_MS);
      expect(latestWs()).not.toBe(first);
      expect(new URL(latestWs().url).searchParams.has("omnigent_slice_key")).toBe(false);
    } finally {
      socket.stop();
      vi.resetModules();
    }
  });

  it("advertises the comment permission level in the socket URL", () => {
    // Browsers can't set WebSocket headers; without this the server reports
    // commenters as read in snapshot/changed frames.
    sessionUpdatesSocket.start();
    const url = new URL(latestWs().url);
    expect(url.pathname.endsWith("/v1/sessions/updates")).toBe(true);
    expect(url.searchParams.get("omnigent_permission_levels")).toBe("comment");
  });

  it("forces a reconnect after the watchdog window of total silence", () => {
    sessionUpdatesSocket.start();
    const ws = latestWs();
    ws.open();
    expect(sessionUpdatesSocket.isConnected()).toBe(true);

    // One tick short of the deadline: still alive, not closed.
    vi.advanceTimersByTime(HEARTBEAT_WATCHDOG_MS - 1);
    expect(ws.closeCount).toBe(0);
    expect(sessionUpdatesSocket.isConnected()).toBe(true);

    // Crossing the deadline with zero frames trips the watchdog, which closes
    // the dead socket; onclose flips us to disconnected so consumers resume
    // their HTTP fallback poll.
    vi.advanceTimersByTime(1);
    expect(ws.closeCount).toBe(1);
    expect(sessionUpdatesSocket.isConnected()).toBe(false);

    // The close scheduled a reconnect; after the (jittered, ≤5 s) backoff a
    // fresh socket is constructed — the stream tries to come back, it doesn't
    // just give up.
    const before = FakeWebSocket.instances.length;
    vi.advanceTimersByTime(RECONNECT_CEILING_MS);
    expect(FakeWebSocket.instances.length).toBe(before + 1);
  });

  it("keeps the connection alive when a heartbeat arrives before the deadline", () => {
    sessionUpdatesSocket.start();
    const ws = latestWs();
    ws.open();

    // A heartbeat just before the deadline must reset the watchdog...
    vi.advanceTimersByTime(HEARTBEAT_WATCHDOG_MS - 1);
    ws.emit({ type: "heartbeat" });

    // ...so advancing nearly another full window still doesn't close it. If the
    // watchdog hadn't reset, this second advance would have tripped it.
    vi.advanceTimersByTime(HEARTBEAT_WATCHDOG_MS - 1);
    expect(ws.closeCount).toBe(0);
    expect(sessionUpdatesSocket.isConnected()).toBe(true);

    // It still fires on a genuine stall after the last frame.
    vi.advanceTimersByTime(1);
    expect(ws.closeCount).toBe(1);
    expect(sessionUpdatesSocket.isConnected()).toBe(false);
  });
});

// Reconnect backoff is capped at 5 s + jitter; advancing past 5 s guarantees
// the scheduled reconnect timer has fired regardless of the random jitter.
const RECONNECT_CEILING_MS = 5_001;

function setPageHidden(hidden: boolean): void {
  Object.defineProperty(document, "visibilityState", {
    configurable: true,
    get: () => (hidden ? "hidden" : "visible"),
  });
  Object.defineProperty(document, "hidden", { configurable: true, get: () => hidden });
}

describe("sessionUpdatesSocket visibility-aware reconnect", () => {
  const HIDDEN_FLOOR_MS = HIDDEN_RECONNECT_MS - HIDDEN_RECONNECT_JITTER_MS;

  function fireVisibilityChange(hidden: boolean): void {
    setPageHidden(hidden);
    document.dispatchEvent(new Event("visibilitychange"));
  }

  beforeEach(() => {
    vi.useFakeTimers();
    FakeWebSocket.instances = [];
    vi.stubGlobal("WebSocket", FakeWebSocket as unknown as typeof WebSocket);
    setPageHidden(false);
  });

  afterEach(() => {
    sessionUpdatesSocket.stop();
    resetRateLimitWindowForTests();
    Reflect.deleteProperty(document, "visibilityState");
    Reflect.deleteProperty(document, "hidden");
    vi.clearAllTimers();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it("fires only the retry already pending when the page hides mid-outage", () => {
    sessionUpdatesSocket.start();
    const dialsBefore = FakeWebSocket.instances.length;

    // Arrange one foreground retry scheduled from the visible ramp, then hide.
    // The hidden cadence is attempt-independent, so a single pending retry is
    // enough to show which dial honours it.
    latestWs().close();
    fireVisibilityChange(true);

    // The retry scheduled while visible still fires once after hiding...
    vi.advanceTimersByTime(RECONNECT_CEILING_MS);
    expect(FakeWebSocket.instances.length).toBe(dialsBefore + 1);

    // ...but the retry scheduled while hidden waits the stretched cadence.
    latestWs().close();
    vi.advanceTimersByTime(HIDDEN_FLOOR_MS - 1);
    expect(FakeWebSocket.instances.length).toBe(dialsBefore + 1);
    vi.advanceTimersByTime(HIDDEN_RECONNECT_MS - HIDDEN_FLOOR_MS + 1);
    expect(FakeWebSocket.instances.length).toBe(dialsBefore + 2);
  });

  it("redials a healthy close at once while hidden and stretches only failed reopens", () => {
    sessionUpdatesSocket.start();
    latestWs().open();
    vi.advanceTimersByTime(HEALTHY_CONNECTION_MS);

    // A clean drop while hidden (e.g. the ingress recycle) keeps the visible
    // first-retry delay, so background notifications aren't held back.
    setPageHidden(true);
    const dialsBefore = FakeWebSocket.instances.length;
    latestWs().close();
    vi.advanceTimersByTime(RECONNECT_BASE_MS);
    expect(FakeWebSocket.instances.length).toBe(dialsBefore + 1);

    // That reopen fails before opening, so the next retry waits the hidden cadence.
    latestWs().close();
    vi.advanceTimersByTime(HIDDEN_FLOOR_MS - 1);
    expect(FakeWebSocket.instances.length).toBe(dialsBefore + 1);
    vi.advanceTimersByTime(HIDDEN_RECONNECT_MS - HIDDEN_FLOOR_MS + 1);
    expect(FakeWebSocket.instances.length).toBe(dialsBefore + 2);
  });

  it("stretches retries while hidden when the server drops every socket right after it opens", () => {
    setPageHidden(true);
    sessionUpdatesSocket.start();

    // Accepted, then closed before it proved healthy (e.g. a crash loop): this
    // is a failed connection, so it waits the hidden cadence like a refused one.
    latestWs().open();
    vi.advanceTimersByTime(HEALTHY_CONNECTION_MS - 1);
    latestWs().close();
    vi.advanceTimersByTime(HIDDEN_FLOOR_MS - 1);
    expect(FakeWebSocket.instances.length).toBe(1);
    vi.advanceTimersByTime(HIDDEN_RECONNECT_MS - HIDDEN_FLOOR_MS + 1);
    expect(FakeWebSocket.instances.length).toBe(2);
  });

  it("reconnects at once when the page becomes visible with a hidden retry pending", () => {
    setPageHidden(true);
    sessionUpdatesSocket.start();
    latestWs().close();
    vi.advanceTimersByTime(RECONNECT_CEILING_MS);
    expect(FakeWebSocket.instances.length).toBe(1);

    fireVisibilityChange(false);
    expect(FakeWebSocket.instances.length).toBe(2);
    // The stretched timer was cancelled, not left to dial a second time.
    vi.advanceTimersByTime(HIDDEN_RECONNECT_MS);
    expect(FakeWebSocket.instances.length).toBe(2);
  });

  it("keeps a visible-ramp retry on its short delay across a hide/show flap", () => {
    sessionUpdatesSocket.start();
    const dialsBefore = FakeWebSocket.instances.length;

    // A retry scheduled while visible is pending; a quick hide then show must
    // not short-circuit it, or flapping during an outage would bypass the ramp.
    latestWs().close();
    fireVisibilityChange(true);
    fireVisibilityChange(false);
    expect(FakeWebSocket.instances.length).toBe(dialsBefore);

    // It still fires once, on its own short ramp delay rather than instantly.
    vi.advanceTimersByTime(RECONNECT_CEILING_MS);
    expect(FakeWebSocket.instances.length).toBe(dialsBefore + 1);
  });

  it("does not redial on visibility while a socket is open or still connecting", () => {
    sessionUpdatesSocket.start();
    // Still connecting (no open yet): a visibility flip must not open a second socket.
    fireVisibilityChange(true);
    fireVisibilityChange(false);
    expect(FakeWebSocket.instances.length).toBe(1);

    // And once open, a visibility flip still leaves the single live socket alone.
    latestWs().open();
    fireVisibilityChange(true);
    fireVisibilityChange(false);
    expect(FakeWebSocket.instances.length).toBe(1);
  });

  it("keeps backing off when every socket is dropped right after it opens", () => {
    // An overloaded or crash-looping server can accept each socket and drop it
    // at once. Opening alone must not reset the ramp, or the client redials
    // every 250 ms and each reopen costs the server a full snapshot.
    sessionUpdatesSocket.start();
    for (let i = 0; i < 5; i += 1) {
      latestWs().open();
      latestWs().close();
      vi.advanceTimersByTime(RECONNECT_MAX_MS);
    }
    const dials = FakeWebSocket.instances.length;

    latestWs().open();
    latestWs().close();
    // The sixth failure's delay is the cap, jittered to no less than half.
    vi.advanceTimersByTime(RECONNECT_MAX_MS / 2 - 1);
    expect(FakeWebSocket.instances.length).toBe(dials);
    vi.advanceTimersByTime(RECONNECT_MAX_MS / 2 + 1);
    expect(FakeWebSocket.instances.length).toBe(dials + 1);
  });

  it("waits the retry_after_s a rate-limit close names before redialing", () => {
    vi.spyOn(Math, "random").mockReturnValue(0.5);
    sessionUpdatesSocket.start();
    latestWs().open();
    vi.advanceTimersByTime(HEALTHY_CONNECTION_MS);
    const dials = FakeWebSocket.instances.length;

    // Even a socket that stayed up waits out the server's 8 s, not the base delay.
    latestWs().close(1013, '{"code":"rate_limited","limit":"ws_messages","retry_after_s":8}');
    const waitMs = 8_000 * (1 + 0.5 * RATE_LIMIT_WAIT_JITTER);
    vi.advanceTimersByTime(waitMs - 1);
    expect(FakeWebSocket.instances.length).toBe(dials);
    vi.advanceTimersByTime(1);
    expect(FakeWebSocket.instances.length).toBe(dials + 1);
  });

  it("waits once for a rate-limit window that opens while a redial is pending, then dials", () => {
    vi.spyOn(Math, "random").mockReturnValue(0);
    sessionUpdatesSocket.start();
    latestWs().close();
    const dials = FakeWebSocket.instances.length;

    // Another request is refused with Retry-After: 10 while the first retry waits.
    noteRateLimited(10_000);
    vi.advanceTimersByTime(RECONNECT_BASE_MS);
    expect(FakeWebSocket.instances.length).toBe(dials);
    // The window keeps growing from other panels' 429s; the deferred retry still dials.
    vi.advanceTimersByTime(5_000);
    noteRateLimited(10_000);
    vi.advanceTimersByTime(5_000 - RECONNECT_BASE_MS);
    expect(FakeWebSocket.instances.length).toBe(dials + 1);
  });

  it("waits out the rate-limit window instead of redialing at once when the page shows", () => {
    vi.spyOn(Math, "random").mockReturnValue(0);
    setPageHidden(true);
    sessionUpdatesSocket.start();
    latestWs().open();
    latestWs().close(1013, '{"code":"rate_limited","limit":"ws_connect","retry_after_s":8}');
    const dials = FakeWebSocket.instances.length;

    fireVisibilityChange(false);
    expect(FakeWebSocket.instances.length).toBe(dials);
    vi.advanceTimersByTime(8_000);
    expect(FakeWebSocket.instances.length).toBe(dials + 1);
  });

  it("restarts the ramp from the base once a connection stays up", () => {
    sessionUpdatesSocket.start();
    for (let i = 0; i < 5; i += 1) {
      latestWs().open();
      latestWs().close();
      vi.advanceTimersByTime(RECONNECT_MAX_MS);
    }
    latestWs().open();
    vi.advanceTimersByTime(HEALTHY_CONNECTION_MS);
    const dials = FakeWebSocket.instances.length;

    latestWs().close();
    // A healthy connection's drop retries within the first base delay again.
    vi.advanceTimersByTime(RECONNECT_BASE_MS);
    expect(FakeWebSocket.instances.length).toBe(dials + 1);
  });

  it("drops a pending hidden retry on stop() and ramps from the base after start()", () => {
    setPageHidden(true);
    sessionUpdatesSocket.start();
    latestWs().close();
    // The hidden retry is scheduled 45-60 s out, so nothing redials within the cap.
    vi.advanceTimersByTime(RECONNECT_CEILING_MS);
    expect(FakeWebSocket.instances.length).toBe(1);

    sessionUpdatesSocket.stop();
    // stop() cancels that pending hidden retry: nothing dials even past the cadence.
    vi.advanceTimersByTime(HIDDEN_RECONNECT_MS * 2);
    expect(FakeWebSocket.instances.length).toBe(1);

    // A fresh start() ramps from the base; pin the jitter so an attempt-1 delay
    // fits the advance below while a carried-over attempt-2 delay would not.
    vi.spyOn(Math, "random").mockReturnValue(0.5);
    setPageHidden(false);
    sessionUpdatesSocket.start();
    const dialsBefore = FakeWebSocket.instances.length;
    latestWs().close();
    vi.advanceTimersByTime(RECONNECT_BASE_MS + 1);
    expect(FakeWebSocket.instances.length).toBe(dialsBefore + 1);
  });
});

describe("nextPushedSession", () => {
  beforeEach(() => {
    FakeWebSocket.instances = [];
    vi.stubGlobal("WebSocket", FakeWebSocket as unknown as typeof WebSocket);
  });

  afterEach(() => {
    sessionUpdatesSocket.stop();
    vi.unstubAllGlobals();
  });

  it("waits for the row the caller is expecting, not merely the next new one", async () => {
    sessionUpdatesSocket.start();
    const ws = latestWs();
    ws.open();
    const abort = new AbortController();
    const mine = nextPushedSession((item) => item.id === "conv_mine", abort.signal);

    // A session the caller didn't create lands first — another tab, a
    // scheduled task, one just shared with them. The stream announces those
    // identically, so settling on "something new arrived" would hand back the
    // wrong conversation (and the caller's first message with it).
    ws.emit({ type: "changed", items: [{ id: "conv_theirs" }] });
    ws.emit({ type: "changed", items: [{ id: "conv_mine", agent_id: "ag_1" }] });

    await expect(mine).resolves.toMatchObject({ id: "conv_mine", agent_id: "ag_1" });
  });

  it("resolves null once aborted so the caller falls back to its own result", async () => {
    sessionUpdatesSocket.start();
    latestWs().open();
    const abort = new AbortController();
    const mine = nextPushedSession(() => true, abort.signal);

    abort.abort();
    await expect(mine).resolves.toBeNull();

    // Settled for good: a late frame must not revive it, or a caller that
    // already committed to the authoritative id would be handed a second one.
    latestWs().emit({ type: "changed", items: [{ id: "conv_late" }] });
    await expect(mine).resolves.toBeNull();
  });
});

describe("SessionUpdatesSocket.isWatching", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    FakeWebSocket.instances = [];
    vi.stubGlobal("WebSocket", FakeWebSocket as unknown as typeof WebSocket);
  });

  afterEach(() => {
    vi.clearAllTimers();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it("follows the watch-set the server has reached, not the one last asked for", () => {
    const socket = new SessionUpdatesSocket();
    socket.setWatched(["a"]);
    socket.start();
    // Opening sends the set once; nothing is watched until the server answers.
    latestWs().open();
    expect(socket.isWatching("a")).toBe(false);

    // A second request goes out before the first is answered.
    socket.setWatched(["b"]);
    latestWs().emit({ type: "snapshot", items: [] });
    expect(socket.isWatching("a")).toBe(true);
    expect(socket.isWatching("b")).toBe(false);
    // A delta between the two answers still comes from the first set.
    latestWs().emit({ type: "changed", items: [] });
    expect(socket.isWatching("a")).toBe(true);

    latestWs().emit({ type: "snapshot", items: [] });
    expect(socket.isWatching("a")).toBe(false);
    expect(socket.isWatching("b")).toBe(true);

    // A new connection starts over: the server watches nothing until it answers.
    latestWs().close();
    vi.advanceTimersByTime(60_000);
    latestWs().open();
    expect(socket.isWatching("b")).toBe(false);
    latestWs().emit({ type: "snapshot", items: [] });
    expect(socket.isWatching("b")).toBe(true);
    socket.stop();
  });
});

describe("sharing the updates socket between tabs", () => {
  /** Lock and channel names the page asked for; no lock is ever granted. */
  let names: string[];
  let releaseIdentity: () => void;
  let requestedPaths: string[];

  function stubBrowser(flagOn: boolean, projectUpdates = false): void {
    names = [];
    requestedPaths = [];
    const identityGate = new Promise<void>((resolve) => {
      releaseIdentity = resolve;
    });
    vi.stubGlobal("fetch", async (input: RequestInfo | URL) => {
      const path = new URL(String(input), "http://localhost").pathname;
      requestedPaths.push(path);
      if (path.endsWith("/v1/me")) {
        await identityGate;
        return new Response(JSON.stringify({ user_id: "user-1" }));
      }
      return new Response(
        JSON.stringify({
          features: { shared_session_updates_socket: flagOn, factory: true },
          ticket_activity_push: true,
          factory_project_updates: projectUpdates,
        }),
      );
    });
    vi.stubGlobal("navigator", {
      locks: {
        request: (name: string) => {
          names.push(name);
          return new Promise(() => {});
        },
        query: async () => ({ held: [] }),
      },
    });
    vi.stubGlobal(
      "BroadcastChannel",
      class {
        onmessage = null;
        constructor(name: string) {
          names.push(name);
        }
        postMessage(): void {}
        close(): void {}
      },
    );
    FakeWebSocket.instances = [];
    vi.stubGlobal("WebSocket", FakeWebSocket as unknown as typeof WebSocket);
  }

  /** A fresh page: its own module state, as each browser tab has. */
  async function loadTab(webSocketQuery = "") {
    vi.resetModules();
    const host = await import("./host");
    if (webSocketQuery !== "") {
      host.setOmnigentHostConfig({
        resolveWebSocketUrl: (path) =>
          `wss://embed.example${path}${path.includes("?") ? "&" : "?"}${webSocketQuery}`,
      });
    }
    return import("./sessionUpdatesSocket");
  }

  /** Let the server-info and identity requests, and what waits on them, settle. */
  async function settle(): Promise<void> {
    await vi.advanceTimersByTimeAsync(0);
  }

  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.clearAllTimers();
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
    vi.resetModules();
    vi.useRealTimers();
  });

  it("joins once the signed-in user loads after the server's features", async () => {
    stubBrowser(true);
    const { sessionUpdatesSocket: socket } = await loadTab();
    socket.start();
    await settle();
    // The flag is known but the user is not: the tab is still on its own socket.
    expect(FakeWebSocket.instances).toHaveLength(1);
    expect(names).toEqual([]);

    releaseIdentity();
    await settle();
    expect(names.some((name) => name.includes("user-1"))).toBe(true);
    socket.stop();
  });

  it("keeps a board watch when ticket watches change and forwards board frames", async () => {
    stubBrowser(false, true);
    await loadTab();
    const { resolveServerInfo } = await import("./capabilities");
    const { showFactoryProject, watchFactoryBoard, watchTicketActivity } =
      await import("./ticketActivityUpdates");
    await resolveServerInfo();
    const listener = vi.fn();
    const leave = showFactoryProject("project");
    const stopBoard = watchFactoryBoard(listener);
    const socket = latestWs();
    socket.open();
    expect(new URL(socket.url).pathname).toBe("/v1/projects/project/factory/updates");
    expect(socket.sent.at(-1)).toEqual({ type: "watch", session_ids: [], board: true });
    const stopTicket = watchTicketActivity({ project_id: "project", ticket_id: "ticket" }, vi.fn());
    expect(socket.sent.at(-1)).toMatchObject({ board: true });
    socket.emit({
      type: "board_ticket_changed",
      project_id: "project",
      tickets: [{ id: "ticket", stage_id: "open" }],
    });
    expect(listener.mock.calls[0][0]).toEqual({
      type: "board_ticket_changed",
      project_id: "project",
      tickets: [{ id: "ticket", stage_id: "open" }],
    });
    stopTicket();
    expect(socket.closeCount).toBe(0);
    leave();
    stopBoard();
    expect(socket.closeCount).toBe(1);
  });

  it.each([true, false])(
    "only connects for ticket subscribers and follows project switches with capability %s",
    async (projectUpdates) => {
      stubBrowser(false, projectUpdates);
      await loadTab();
      const { resolveServerInfo } = await import("./capabilities");
      const { showFactoryProject, watchTicketActivity } = await import("./ticketActivityUpdates");
      await resolveServerInfo();
      const leave = showFactoryProject("first");
      vi.advanceTimersByTime(1000);
      expect(FakeWebSocket.instances).toHaveLength(0);

      const ticket = { project_id: "second", ticket_id: "ticket" };
      const unwatch = watchTicketActivity(ticket, vi.fn());
      const first = latestWs();
      first.open();
      expect(new URL(first.url).pathname).toBe(
        projectUpdates ? "/v1/projects/first/factory/updates" : "/v1/factory/updates",
      );
      leave();
      const interim = showFactoryProject("interim");
      vi.advanceTimersByTime(300);
      interim();
      const close = showFactoryProject("second");
      vi.advanceTimersByTime(499);
      expect(FakeWebSocket.instances).toHaveLength(1);
      vi.advanceTimersByTime(1);
      expect(first.closeCount).toBe(projectUpdates ? 1 : 0);
      expect(FakeWebSocket.instances).toHaveLength(projectUpdates ? 2 : 1);
      const current = latestWs();
      if (projectUpdates) {
        const url = new URL(current.url);
        expect(url.pathname).toBe("/v1/projects/second/factory/updates");
        expect(url.search).toBe("?omnigent_slice_key=second");
        current.open();
        expect(current.sent).toEqual([{ type: "watch", session_ids: [], tickets: [ticket] }]);
      }
      const last = watchTicketActivity(ticket, vi.fn());
      unwatch();
      expect(current.closeCount).toBe(0);
      last();
      expect(current.closeCount).toBe(1);
      vi.advanceTimersByTime(1000);
      expect(latestWs()).toBe(current);
      close();
    },
  );

  it("uses the root socket for a ticket subscriber outside a project", async () => {
    stubBrowser(false, true);
    await loadTab();
    const { resolveServerInfo } = await import("./capabilities");
    const { watchTicketActivity } = await import("./ticketActivityUpdates");
    await resolveServerInfo();
    const unwatch = watchTicketActivity({ project_id: "project", ticket_id: "ticket" }, vi.fn());
    expect(new URL(latestWs().url).pathname).toBe("/v1/factory/updates");
    for (let attempt = 0; attempt < 3; attempt++) {
      latestWs().close(1006);
      vi.advanceTimersByTime(60_000);
    }
    expect(FakeWebSocket.instances).toHaveLength(4);
    unwatch();
    expect(latestWs().closeCount).toBe(1);
  });

  it("resumes ticket push on the root socket after three failed project opens", async () => {
    stubBrowser(false, true);
    await loadTab();
    const { resolveServerInfo } = await import("./capabilities");
    const { showFactoryProject, watchTicketActivity } = await import("./ticketActivityUpdates");
    await resolveServerInfo();
    const leave = showFactoryProject("first");
    const ticket = { project_id: "first", ticket_id: "ticket" };
    const listener = vi.fn();
    const unwatch = watchTicketActivity(ticket, listener);
    for (let attempt = 1; attempt <= 3; attempt++) {
      expect(FakeWebSocket.instances).toHaveLength(attempt);
      expect(new URL(latestWs().url).pathname).toBe("/v1/projects/first/factory/updates");
      latestWs().close(1006);
      expect(FakeWebSocket.instances).toHaveLength(attempt);
      vi.advanceTimersByTime(RECONNECT_CEILING_MS);
    }
    const root = latestWs();
    expect(new URL(root.url).pathname).toBe("/v1/factory/updates");
    root.open();
    expect(root.sent).toEqual([{ type: "watch", session_ids: [], tickets: [ticket] }]);
    const activity = { type: "ticket_activity", ...ticket, position: 12 };
    root.emit(activity);
    expect(listener.mock.calls.at(-1)?.[0]).toEqual(activity);

    // A successful root handshake says nothing about the project route.
    root.close();
    vi.advanceTimersByTime(RECONNECT_CEILING_MS);
    expect(latestWs()).not.toBe(root);
    expect(latestWs().url).toBe(root.url);
    unwatch();
    const stop = watchTicketActivity(ticket, listener);
    expect(new URL(latestWs().url).pathname).toBe("/v1/projects/first/factory/updates");
    stop();
    leave();
  });

  it("re-arms project routing when the displayed project changes after fallback", async () => {
    stubBrowser(false, true);
    await loadTab();
    const { resolveServerInfo } = await import("./capabilities");
    const { showFactoryProject, watchTicketActivity } = await import("./ticketActivityUpdates");
    await resolveServerInfo();
    const leave = showFactoryProject("first");
    const unwatch = watchTicketActivity({ project_id: "first", ticket_id: "ticket" }, vi.fn());
    // A successful project handshake breaks the streak, even if it closes immediately.
    latestWs().close(1006);
    vi.advanceTimersByTime(RECONNECT_CEILING_MS);
    latestWs().open();
    latestWs().close();
    vi.advanceTimersByTime(RECONNECT_CEILING_MS);
    for (let attempt = 0; attempt < 3; attempt++) {
      expect(new URL(latestWs().url).pathname).toBe("/v1/projects/first/factory/updates");
      latestWs().close(1006);
      vi.advanceTimersByTime(RECONNECT_CEILING_MS);
    }
    const root = latestWs();
    expect(new URL(root.url).pathname).toBe("/v1/factory/updates");
    root.open();
    root.close(1006);
    const dialsBeforeSwitch = FakeWebSocket.instances.length;
    leave();
    const leaveSecond = showFactoryProject("second");
    const projectDebounceMs = 500;
    vi.advanceTimersByTime(projectDebounceMs - 1);
    expect(latestWs()).toBe(root);
    vi.advanceTimersByTime(1);
    expect(FakeWebSocket.instances).toHaveLength(dialsBeforeSwitch + 1);
    const second = latestWs();
    expect(new URL(second.url).pathname).toBe("/v1/projects/second/factory/updates");

    second.close(1006);
    vi.advanceTimersByTime(RECONNECT_BASE_MS + 1);
    expect(FakeWebSocket.instances).toHaveLength(dialsBeforeSwitch + 2);
    const secondRetry = latestWs();
    expect(secondRetry.url).toBe(second.url);

    const retryAfterSeconds = 8;
    secondRetry.close(
      1013,
      JSON.stringify({
        code: "rate_limited",
        limit: "ws_connect",
        retry_after_s: retryAfterSeconds,
      }),
    );
    leaveSecond();
    const leaveThird = showFactoryProject("third");
    vi.advanceTimersByTime(projectDebounceMs);
    const remainingMs = retryAfterSeconds * 1_000 - projectDebounceMs;
    vi.advanceTimersByTime(remainingMs - 1);
    expect(latestWs()).toBe(secondRetry);
    vi.advanceTimersByTime(1 + remainingMs * RATE_LIMIT_WAIT_JITTER);
    expect(new URL(latestWs().url).pathname).toBe("/v1/projects/third/factory/updates");
    unwatch();
    leaveThird();
  });

  it("gives the Factory socket the same late join, in a group of its own", async () => {
    stubBrowser(true);
    const { factoryUpdatesSocket: factory, sessionUpdatesSocket: sessions } = await loadTab();
    // The Factory socket only opens once the server's capabilities are known.
    const { resolveServerInfo } = await import("./capabilities");
    await resolveServerInfo();
    factory.start();
    await settle();
    // The user is still unknown: the tab runs its own Factory socket meanwhile.
    expect(FakeWebSocket.instances).toHaveLength(1);
    expect(new URL(latestWs().url).pathname).toBe("/v1/factory/updates");
    expect(names).toEqual([]);

    releaseIdentity();
    await settle();
    expect(names.length).toBeGreaterThan(0);
    expect(names.every((name) => name.includes("/v1/factory/updates"))).toBe(true);

    const factoryNames = [...names];
    sessions.start();
    await settle();
    expect(names.slice(factoryNames.length).some((name) => factoryNames.includes(name))).toBe(
      false,
    );
    factory.stop();
    sessions.stop();
  });

  it("keeps its own socket and asks for nothing more while the flag is off", async () => {
    stubBrowser(false);
    const { sessionUpdatesSocket: socket } = await loadTab();
    socket.start();
    releaseIdentity();
    await settle();
    expect(FakeWebSocket.instances).toHaveLength(1);
    expect(names).toEqual([]);
    // The socket itself never asks who is signed in.
    expect(requestedPaths.filter((path) => path.endsWith("/v1/me"))).toEqual([]);
    socket.stop();
  });

  it("groups tabs by endpoint and routing key, never by a host's token", async () => {
    vi.stubEnv("VITE_OMNIGENT_HOST_ROUTING", "true");
    async function namesFor(query: string, hostId: string): Promise<string[]> {
      stubBrowser(true);
      const { sessionUpdatesSocket: socket } = await loadTab(query);
      const { resolveModalHost } = await import("./sessionHost");
      resolveModalHost([hostId]);
      socket.start();
      releaseIdentity();
      await settle();
      // The socket itself still carries the token; only the group name drops it.
      expect(latestWs().url).toContain(query);
      socket.stop();
      // A tab's own lock ends in its random id; the rest name the group.
      return names.filter((name) => !name.includes(":tab:"));
    }

    const first = await namesFor("csrf=token-one", "host_a");
    const second = await namesFor("csrf=token-two", "host_a");
    expect(first.length).toBeGreaterThan(0);
    expect(second).toEqual(first);
    expect(first.join(" ")).not.toContain("token-one");
    expect(first.join(" ")).toContain("host_a");

    // A different routing key is a different replica, so a different group.
    const otherHost = await namesFor("csrf=token-one", "host_b");
    expect(otherHost).not.toEqual(first);
  });

  /**
   * One browser's tabs: a Web Lock has one holder at a time and queues the
   * rest, and a BroadcastChannel message reaches the browser's other channels
   * of the same name. Replaces stubBrowser's stand-ins, which never grant.
   */
  function shareBrowserBetweenTabs(): void {
    const held = new Set<string>();
    const queues = new Map<string, (() => void)[]>();
    const grantNext = (name: string) => {
      if (held.has(name)) return;
      const next = queues.get(name)?.shift();
      if (next === undefined) return;
      held.add(name);
      next();
    };
    vi.stubGlobal("navigator", {
      locks: {
        request: (name: string, options: { signal?: AbortSignal }, callback: () => unknown) =>
          new Promise<void>((resolve, reject) => {
            const run = () => {
              void Promise.resolve(callback()).then(() => {
                held.delete(name);
                grantNext(name);
                resolve();
              });
            };
            options.signal?.addEventListener("abort", () => {
              const queue = queues.get(name) ?? [];
              if (!queue.includes(run)) return;
              queue.splice(queue.indexOf(run), 1);
              reject(new DOMException("aborted", "AbortError"));
            });
            queues.set(name, [...(queues.get(name) ?? []), run]);
            grantNext(name);
          }),
        query: async () => ({ held: [...held].map((name) => ({ name, mode: "exclusive" })) }),
      },
    });
    type Listener = ((event: { data: unknown }) => void) | null;
    const channels = new Set<{ name: string; onmessage: Listener }>();
    vi.stubGlobal(
      "BroadcastChannel",
      class {
        onmessage: Listener = null;
        readonly name: string;
        constructor(name: string) {
          this.name = name;
          channels.add(this);
        }
        postMessage(message: unknown): void {
          for (const channel of channels) {
            if (channel !== this && channel.name === this.name) {
              channel.onmessage?.({ data: structuredClone(message) });
            }
          }
        }
        close(): void {
          channels.delete(this);
        }
      },
    );
  }

  /** A tab still on an older build, whose socket doesn't ask for the comment level. */
  async function loadOlderTab() {
    vi.resetModules();
    const host = await import("./host");
    host.setOmnigentHostConfig({
      resolveWebSocketUrl: (path) => {
        const url = new URL(path, `ws://${window.location.host}`);
        url.searchParams.delete("omnigent_permission_levels");
        return url.toString();
      },
    });
    return import("./sessionUpdatesSocket");
  }

  it.each([
    ["the tab asking for the comment level leads", ["current", "older"]],
    ["the older tab leads", ["older", "current"]],
  ] as const)(
    "never shares a socket with a tab that doesn't ask for the comment level: %s",
    async (_case, order) => {
      stubBrowser(true);
      shareBrowserBetweenTabs();
      releaseIdentity();
      /** Opens a tab on the given build, watching a session of its own. */
      async function openTab(build: "current" | "older") {
        const { sessionUpdatesSocket: socket } =
          build === "current" ? await loadTab() : await loadOlderTab();
        socket.setWatched([`sess_${build}`]);
        socket.start();
        const ws = latestWs();
        ws.open();
        await settle();
        return { build, socket, ws };
      }
      // The second tab starts once the first has settled into its group.
      const tabs = [await openTab(order[0]), await openTab(order[1])];

      // Each tab dialed its own socket, and only the current one asks for the level.
      expect(FakeWebSocket.instances).toHaveLength(2);
      for (const { build, socket, ws } of tabs) {
        const levels = new URL(ws.url).searchParams.get("omnigent_permission_levels");
        expect(levels).toBe(build === "current" ? "comment" : null);
        // The other tab's session never reached this socket, which is still this tab's.
        const other = build === "current" ? "sess_older" : "sess_current";
        const watched = ws.sent.flatMap(
          (frame) => (frame as { session_ids?: string[] }).session_ids ?? [],
        );
        expect(watched).toContain(`sess_${build}`);
        expect(watched).not.toContain(other);
        expect(ws.closeCount).toBe(0);
        socket.stop();
      }
    },
  );
});

describe("sessionUpdatesSocket after many opens that never connect", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    FakeWebSocket.instances = [];
    vi.stubGlobal("WebSocket", FakeWebSocket as unknown as typeof WebSocket);
    setPageHidden(false);
    vi.spyOn(Math, "random").mockReturnValue(1);
  });

  afterEach(() => {
    sessionUpdatesSocket.stop();
    resetRateLimitWindowForTests();
    Reflect.deleteProperty(document, "visibilityState");
    Reflect.deleteProperty(document, "hidden");
    vi.clearAllTimers();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it("slows its redials, and only a success after a 429 brings it back sooner", async () => {
    const answer = (status: number, type = "application/json") =>
      observeServerResponse(() =>
        Promise.resolve(new Response("{}", { status, headers: { "content-type": type } })),
      );
    await answer(200);
    sessionUpdatesSocket.start();
    // A minute of refused upgrades: every reopen fails before it connects.
    for (let failure = 1; failure <= RECONNECT_STRETCH_AFTER; failure += 1) {
      latestWs().close();
      vi.advanceTimersByTime(RECONNECT_MAX_MS);
    }
    const dials = FakeWebSocket.instances.length;

    // The next retry waits past the usual cap.
    latestWs().close();
    vi.advanceTimersByTime(RECONNECT_MAX_MS);
    expect(FakeWebSocket.instances.length).toBe(dials);
    vi.advanceTimersByTime(RECONNECT_MAX_MS);
    expect(FakeWebSocket.instances.length).toBe(dials + 1);

    // A 20 s wait. Successes on routes that never failed say nothing about the socket.
    latestWs().close();
    vi.advanceTimersByTime(1_000);
    await answer(200);
    vi.advanceTimersByTime(RECONNECT_MAX_MS);
    expect(FakeWebSocket.instances.length).toBe(dials + 1);

    // A gateway error on one route, then a success on another, leaves the wait alone.
    await answer(502, "text/html");
    await answer(200);
    vi.advanceTimersByTime(RECONNECT_MAX_MS);
    expect(FakeWebSocket.instances.length).toBe(dials + 1);

    // A 429, then a request that gets through: the limit may have lifted, so the wait
    // goes back to the usual cap, after the page's rate-limit window.
    await answer(429);
    await answer(200);
    vi.advanceTimersByTime(RECONNECT_MAX_MS);
    expect(FakeWebSocket.instances.length).toBe(dials + 2);
  });

  it.each([
    // The socket closes while the window is open, so its own wait is the window's length.
    ["closes while the window is open", true, 1_000],
    // Its short wait is already running when the window opens, and defers into it.
    ["was already waiting when the window opened", false, 1_000],
    // Its short wait is still running when the read gets through, and would then defer.
    ["is still on its short wait when the read gets through", false, 100],
  ])(
    "doesn't wait out a page window that let a request through, when the socket %s",
    async (_case, windowFirst, readAfterMs) => {
      const answer = (status: number, retryAfter?: string) =>
        observeServerResponse(() =>
          Promise.resolve(
            new Response("{}", {
              status,
              headers: {
                "content-type": "application/json",
                ...(retryAfter === undefined ? {} : { "Retry-After": retryAfter }),
              },
            }),
          ),
        );
      sessionUpdatesSocket.start();
      if (windowFirst) await answer(429, "30");
      latestWs().close();
      if (!windowFirst) await answer(429, "30");
      const dials = FakeWebSocket.instances.length;

      // The limit lifts: a read gets through, and the socket dials within its usual cap.
      vi.advanceTimersByTime(readAfterMs);
      await answer(200);
      vi.advanceTimersByTime(RECONNECT_MAX_MS);
      expect(FakeWebSocket.instances.length).toBe(dials + 1);
    },
  );

  it("redials as soon as a request gets through while it waits out the page's rate-limit window", async () => {
    const answer = (status: number, retryAfter?: string) =>
      observeServerResponse(() =>
        Promise.resolve(
          new Response("{}", {
            status,
            headers: {
              "content-type": "application/json",
              ...(retryAfter === undefined ? {} : { "Retry-After": retryAfter }),
            },
          }),
        ),
      );
    sessionUpdatesSocket.start();
    latestWs().close();
    const dials = FakeWebSocket.instances.length;
    // A read is refused with Retry-After: 30 while the socket's first retry waits, so the
    // retry waits out the page's window rather than dialing.
    await answer(429, "30");
    vi.advanceTimersByTime(RECONNECT_MAX_MS);
    expect(FakeWebSocket.instances.length).toBe(dials);

    // The limit lifts: the next read gets through, and the socket dials at once.
    await answer(200);
    expect(FakeWebSocket.instances.length).toBe(dials + 1);
    vi.advanceTimersByTime(60_000);
    expect(FakeWebSocket.instances.length).toBe(dials + 1);
  });

  it("keeps an ordinary reconnect's backoff through repeated refusal-then-success pairs", async () => {
    const answer = (status: number, retryAfter?: string) =>
      observeServerResponse(() =>
        Promise.resolve(
          new Response("{}", {
            status,
            headers: {
              "content-type": "application/json",
              ...(retryAfter === undefined ? {} : { "Retry-After": retryAfter }),
            },
          }),
        ),
      );
    sessionUpdatesSocket.start();
    latestWs().close();
    const dials = FakeWebSocket.instances.length;
    // Two refusal/success pairs while the socket's ordinary first retry is still pending.
    await answer(429, "1");
    await answer(200);
    await answer(429, "1");
    await answer(200);

    // Neither dials at once; the retry still goes by the usual cap.
    expect(FakeWebSocket.instances.length).toBe(dials);
    vi.advanceTimersByTime(RECONNECT_MAX_MS);
    expect(FakeWebSocket.instances.length).toBe(dials + 1);
  });

  it("still waits out a rate-limit window that opens after a request got through", async () => {
    const answer = (status: number, retryAfter?: string) =>
      observeServerResponse(() =>
        Promise.resolve(
          new Response("{}", {
            status,
            headers: {
              "content-type": "application/json",
              ...(retryAfter === undefined ? {} : { "Retry-After": retryAfter }),
            },
          }),
        ),
      );
    sessionUpdatesSocket.start();
    // Enough refused upgrades that the next retry waits the usual cap.
    for (let failure = 1; failure <= 5; failure += 1) {
      latestWs().close();
      vi.advanceTimersByTime(RECONNECT_MAX_MS);
    }
    latestWs().close();
    const dials = FakeWebSocket.instances.length;
    // While it waits, a read is refused and the next gets through.
    await answer(429, "1");
    await answer(200);
    // That window passes, and another read is refused, opening a new 30 s window.
    vi.advanceTimersByTime(2_000);
    await answer(429, "30");

    // The retry waits out the new window instead of dialing into it, then dials.
    vi.advanceTimersByTime(RECONNECT_MAX_MS);
    expect(FakeWebSocket.instances.length).toBe(dials);
    vi.advanceTimersByTime(40_000);
    expect(FakeWebSocket.instances.length).toBe(dials + 1);
  });
});

describe("sessionUpdatesSocket on a project route under a rate limit", () => {
  // A fresh module graph, so the server info and the page's window are this case's own.
  let modules: {
    serverRestart: typeof ServerRestartModule;
    sockets: typeof SocketModule;
    throttle: typeof ThrottleModule;
  };

  beforeEach(async () => {
    vi.useFakeTimers();
    vi.spyOn(Math, "random").mockReturnValue(0);
    vi.stubGlobal(
      "fetch",
      async () =>
        new Response(JSON.stringify({ ticket_activity_push: true, factory_project_updates: true })),
    );
    vi.resetModules();
    const { resolveServerInfo } = await import("./capabilities");
    await resolveServerInfo();
    modules = {
      serverRestart: await import("./serverRestart"),
      sockets: await import("./sessionUpdatesSocket"),
      throttle: await import("./throttleWindow"),
    };
    FakeWebSocket.instances = [];
    vi.stubGlobal("WebSocket", FakeWebSocket as unknown as typeof WebSocket);
    modules.sockets.setFactoryUpdatesProject("first");
  });

  afterEach(() => {
    modules.sockets.setFactoryUpdatesProject(null);
    modules.throttle.resetRateLimitWindowForTests();
    vi.clearAllTimers();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it("still falls back to the root route after three failed opens while a window is open at the dial", async () => {
    const answer = (retryAfter: string) =>
      modules.serverRestart.observeServerResponse(() =>
        Promise.resolve(
          new Response("{}", {
            status: 429,
            headers: { "content-type": "application/json", "Retry-After": retryAfter },
          }),
        ),
      );
    await answer("1");
    const socket = new modules.sockets.SessionUpdatesSocket("/v1/factory/updates");
    try {
      // The first dial waits out the window; another panel's 429 then extends it, and that
      // wait's end dials while the window is still open. No 429 comes during the handshakes.
      socket.start();
      vi.advanceTimersByTime(500);
      await answer("10");
      vi.advanceTimersByTime(500);
      for (let attempt = 1; attempt <= 3; attempt += 1) {
        expect(FakeWebSocket.instances).toHaveLength(attempt);
        expect(new URL(latestWs().url).pathname).toBe("/v1/projects/first/factory/updates");
        latestWs().close(1006);
        vi.advanceTimersByTime(11_000);
      }
      expect(FakeWebSocket.instances).toHaveLength(4);
      expect(new URL(latestWs().url).pathname).toBe("/v1/factory/updates");
    } finally {
      socket.stop();
    }
  });

  it("doesn't count a handshake refused while the page is rate limited as a failed open", async () => {
    const socket = new modules.sockets.SessionUpdatesSocket("/v1/factory/updates");
    try {
      socket.start();
      for (let attempt = 1; attempt <= 4; attempt += 1) {
        // Another request's 429 opens the window while this handshake is pending.
        // oxlint-disable-next-line no-await-in-loop -- each attempt follows the previous close
        await modules.serverRestart.observeServerResponse(() =>
          Promise.resolve(
            new Response("{}", {
              status: 429,
              headers: { "content-type": "application/json", "Retry-After": "1" },
            }),
          ),
        );
        expect(FakeWebSocket.instances).toHaveLength(attempt);
        latestWs().close(1006);
        vi.advanceTimersByTime(RECONNECT_CEILING_MS);
        // Three failed opens would fall back to the root route; a refused one keeps the project's.
        expect(FakeWebSocket.instances).toHaveLength(attempt + 1);
        expect(new URL(latestWs().url).pathname).toBe("/v1/projects/first/factory/updates");
      }
    } finally {
      socket.stop();
    }
  });
});
