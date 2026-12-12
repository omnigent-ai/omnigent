import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// The hub's own edges: the owner key lookup and the URL resolver are injected in every case below.
vi.mock("../api/spaceApi", () => ({ spaceRoutingKey: () => undefined }));
vi.mock("@/lib/host", () => ({ resolveWebSocketUrl: (path: string) => path }));

import {
  HEARTBEAT_DEAD_MS,
  PARK_AFTER_HIDDEN_MS,
  parseSpacePushFrame,
  SpacePushHub,
  type SpacePushFrame,
  type SpacePushSocket,
  type SpacePushSubscriber,
} from "./spacePushSocket";

const KEY = "0123456789abcdef0123456789abcdef";
const KEY_B = "fedcba9876543210fedcba9876543210";

class FakeSocket implements SpacePushSocket {
  onopen: ((event: unknown) => void) | null = null;
  onmessage: ((event: { data: unknown }) => void) | null = null;
  onclose: ((event: { code: number }) => void) | null = null;
  onerror: ((event: unknown) => void) | null = null;
  readonly sent: Record<string, unknown>[] = [];
  readonly closes: number[] = [];

  send(data: string): void {
    this.sent.push(JSON.parse(data) as Record<string, unknown>);
  }
  close(code?: number): void {
    this.closes.push(code ?? 1000);
  }
  open(): void {
    this.onopen?.({});
  }
  receive(frame: unknown): void {
    this.onmessage?.({ data: JSON.stringify(frame) });
  }
  drop(code: number): void {
    this.onclose?.({ code });
  }
}

interface Opened {
  url: string;
  socket: FakeSocket;
}

function listenerLog() {
  const frames: (SpacePushFrame | { kind: "resync" })[] = [];
  const live: boolean[] = [];
  const listener: SpacePushSubscriber = {
    onFrame: (frame) => frames.push(frame),
    onLive: (value) => live.push(value),
  };
  return { frames, live, listener };
}

describe("parseSpacePushFrame", () => {
  it("parses each frame the contract names", () => {
    expect(parseSpacePushFrame(JSON.stringify({ type: "heartbeat" }))).toEqual({
      kind: "heartbeat",
    });
    expect(parseSpacePushFrame(JSON.stringify({ type: "revoked" }))).toEqual({ kind: "revoked" });
    expect(
      parseSpacePushFrame(
        JSON.stringify({
          type: "changed",
          scope: "viewer",
          cursor: "c2",
          changed: { cards: [{ id: "a", version: "2", deleted: false }] },
        }),
      ),
    ).toEqual({
      kind: "changed",
      scope: "viewer",
      cursor: "c2",
      changed: { cards: [{ id: "a", version: "2", deleted: false }] },
    });
  });

  it("returns null for anything else", () => {
    expect(parseSpacePushFrame("not json")).toBeNull();
    expect(parseSpacePushFrame(JSON.stringify({ type: "mystery" }))).toBeNull();
    expect(
      parseSpacePushFrame(JSON.stringify({ type: "snapshot", cursor: 3, changed: {} })),
    ).toBeNull();
    expect(
      parseSpacePushFrame(
        JSON.stringify({ type: "changed", cursor: "c", changed: { cards: [{}] } }),
      ),
    ).toBeNull();
    expect(parseSpacePushFrame(42)).toBeNull();
  });
});

describe("SpacePushHub", () => {
  let opened: Opened[];
  let keys: Record<string, string | undefined>;
  let hub: SpacePushHub;

  const lastSocket = (): FakeSocket => {
    const entry = opened.at(-1);
    if (!entry) throw new Error("no socket opened");
    return entry.socket;
  };

  beforeEach(() => {
    vi.useFakeTimers();
    opened = [];
    keys = { "app-1": KEY, "app-2": KEY_B };
    hub = new SpacePushHub({
      url: (appId, key) => `ws://test/${appId}?key=${key}`,
      open: (url) => {
        const socket = new FakeSocket();
        opened.push({ url, socket });
        return socket;
      },
      routingKeyOf: (appId) => keys[appId],
    });
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("opens nothing for a space with no owner key yet", () => {
    keys["app-none"] = undefined;
    const subscription = hub.subscribe(
      "app-none",
      { revisionId: "r1", hidden: false },
      listenerLog().listener,
    );
    expect(subscription).toBeNull();
    expect(opened).toHaveLength(0);
  });

  it("holds one socket per space, shared by its frames, and closes it with the last", () => {
    const first = listenerLog();
    const second = listenerLog();
    const one = hub.subscribe("app-1", { revisionId: "r1", hidden: false }, first.listener);
    const two = hub.subscribe("app-1", { revisionId: "r1", hidden: false }, second.listener);
    expect(opened).toHaveLength(1);
    expect(opened[0]?.url).toBe(`ws://test/app-1?key=${KEY}`);

    one?.release();
    expect(lastSocket().closes).toHaveLength(0);
    two?.release();
    expect(lastSocket().closes).toEqual([1000]);
  });

  it("subscribes with its revision and no cursor, then reports live at the first snapshot", () => {
    const log = listenerLog();
    hub.subscribe("app-1", { revisionId: "rev-7", hidden: false }, log.listener);
    const socket = lastSocket();
    socket.open();
    expect(socket.sent).toEqual([{ type: "subscribe", revision_id: "rev-7", since: null }]);

    socket.receive({ type: "snapshot", cursor: "c1", resync: true, changed: { cards: [] } });
    expect(log.live).toEqual([true]);
    expect(log.frames).toEqual([
      { kind: "snapshot", cursor: "c1", resync: true, changed: { cards: [] } },
    ]);
  });

  it("gives a frame that joins a live space its live state at once", () => {
    const first = listenerLog();
    hub.subscribe("app-1", { revisionId: "r1", hidden: false }, first.listener);
    lastSocket().open();
    lastSocket().receive({ type: "snapshot", cursor: "c1", resync: false, changed: {} });

    const second = listenerLog();
    hub.subscribe("app-1", { revisionId: "r1", hidden: false }, second.listener);
    expect(second.live).toEqual([true]);
    expect(opened).toHaveLength(1);
  });

  it("resubscribes from the last cursor after a drop, and resyncs the reconnect", async () => {
    const log = listenerLog();
    hub.subscribe("app-1", { revisionId: "r1", hidden: false }, log.listener);
    const first = lastSocket();
    first.open();
    first.receive({ type: "snapshot", cursor: "c1", resync: false, changed: {} });
    first.receive({
      type: "changed",
      scope: "shared",
      cursor: "c2",
      changed: { cards: [{ id: "a", version: "2", deleted: false }] },
    });

    first.drop(1006);
    expect(log.live).toEqual([true, false]);
    await vi.advanceTimersByTimeAsync(1_000);
    expect(opened).toHaveLength(2);
    const second = lastSocket();
    second.open();
    expect(second.sent).toEqual([{ type: "subscribe", revision_id: "r1", since: "c2" }]);

    second.receive({ type: "snapshot", cursor: "c3", resync: false, changed: {} });
    expect(log.frames.at(-1)).toEqual({
      kind: "snapshot",
      cursor: "c3",
      resync: true,
      changed: {},
    });
  });

  it("counts a silent socket as dead after the heartbeat window, and reconnects", async () => {
    hub.subscribe("app-1", { revisionId: "r1", hidden: false }, listenerLog().listener);
    const first = lastSocket();
    first.open();
    first.receive({ type: "snapshot", cursor: "c1", resync: false, changed: {} });

    await vi.advanceTimersByTimeAsync(HEARTBEAT_DEAD_MS - 1);
    expect(first.closes).toHaveLength(0);
    await vi.advanceTimersByTimeAsync(1);
    expect(first.closes).toEqual([4000]);
    await vi.advanceTimersByTimeAsync(1_000);
    expect(opened).toHaveLength(2);
  });

  it("keeps a socket alive while heartbeats arrive", async () => {
    hub.subscribe("app-1", { revisionId: "r1", hidden: false }, listenerLog().listener);
    const socket = lastSocket();
    socket.open();
    socket.receive({ type: "snapshot", cursor: "c1", resync: false, changed: {} });
    for (let beat = 0; beat < 10; beat += 1) {
      // oxlint-disable-next-line no-await-in-loop -- each heartbeat waits on the fake clock in turn
      await vi.advanceTimersByTimeAsync(30_000);
      socket.receive({ type: "heartbeat" });
    }
    expect(socket.closes).toHaveLength(0);
    expect(opened).toHaveLength(1);
  });

  it.each([4404, 4403])("stops push for the page on close code %i, with no retry", async (code) => {
    const log = listenerLog();
    hub.subscribe("app-1", { revisionId: "r1", hidden: false }, log.listener);
    lastSocket().open();
    lastSocket().receive({ type: "snapshot", cursor: "c1", resync: false, changed: {} });
    lastSocket().drop(code);

    expect(log.live.at(-1)).toBe(false);
    await vi.advanceTimersByTimeAsync(120_000);
    expect(opened).toHaveLength(1);

    hub.subscribe("app-1", { revisionId: "r1", hidden: false }, listenerLog().listener);
    expect(opened).toHaveLength(1);
  });

  it("reconnects at once with the same key and cursor when the space moved, then backs off if that fails", async () => {
    hub.subscribe("app-1", { revisionId: "r1", hidden: false }, listenerLog().listener);
    const first = lastSocket();
    first.open();
    first.receive({ type: "snapshot", cursor: "c5", resync: false, changed: {} });

    first.drop(4409);
    await vi.advanceTimersByTimeAsync(500);
    expect(opened).toHaveLength(2);
    expect(opened[1]?.url).toBe(`ws://test/app-1?key=${KEY}`);
    const moved = lastSocket();
    moved.open();
    expect(moved.sent).toEqual([{ type: "subscribe", revision_id: "r1", since: "c5" }]);

    // The prompt reconnect failed before a snapshot: this drop follows the ordinary backoff.
    moved.drop(4409);
    await vi.advanceTimersByTimeAsync(500);
    expect(opened).toHaveLength(3);
    expect(moved.closes).toEqual([]);
  });

  it("ends push on a revoked frame, passing a resync to the frames and reconnecting nothing", async () => {
    const log = listenerLog();
    hub.subscribe("app-1", { revisionId: "r1", hidden: false }, log.listener);
    lastSocket().open();
    lastSocket().receive({ type: "snapshot", cursor: "c1", resync: false, changed: {} });
    lastSocket().receive({ type: "revoked" });

    expect(log.frames.at(-1)).toEqual({ kind: "resync" });
    expect(log.live.at(-1)).toBe(false);
    expect(lastSocket().closes).toEqual([1000]);
    await vi.advanceTimersByTimeAsync(120_000);
    expect(opened).toHaveLength(1);
  });

  it("parks the socket once every frame has been hidden for five minutes, and resumes from its cursor", async () => {
    const log = listenerLog();
    const subscription = hub.subscribe("app-1", { revisionId: "r1", hidden: false }, log.listener);
    lastSocket().open();
    lastSocket().receive({ type: "snapshot", cursor: "c4", resync: false, changed: {} });

    subscription?.setHidden(true);
    // The server keeps heartbeating while the frame is hidden, so only the park timer can close it.
    for (let elapsed = 0; elapsed < PARK_AFTER_HIDDEN_MS - 30_000; elapsed += 30_000) {
      // oxlint-disable-next-line no-await-in-loop -- each heartbeat waits on the fake clock in turn
      await vi.advanceTimersByTimeAsync(30_000);
      lastSocket().receive({ type: "heartbeat" });
    }
    await vi.advanceTimersByTimeAsync(30_000);
    expect(lastSocket().closes).toEqual([1000]);
    expect(opened).toHaveLength(1);

    subscription?.setHidden(false);
    expect(opened).toHaveLength(2);
    lastSocket().open();
    expect(lastSocket().sent).toEqual([{ type: "subscribe", revision_id: "r1", since: "c4" }]);
  });

  it("keeps the socket while one of its frames is visible", async () => {
    const visible = hub.subscribe(
      "app-1",
      { revisionId: "r1", hidden: false },
      listenerLog().listener,
    );
    hub.subscribe("app-1", { revisionId: "r1", hidden: true }, listenerLog().listener);
    lastSocket().open();
    await vi.advanceTimersByTimeAsync(PARK_AFTER_HIDDEN_MS * 2);
    expect(lastSocket().closes).toHaveLength(0);
    visible?.release();
  });
});
