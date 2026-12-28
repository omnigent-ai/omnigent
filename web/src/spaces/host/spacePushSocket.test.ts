import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// Guards shared Space push subscriptions, recovery, and terminal shutdown. The owner key and URL are injected.

import { noteRoutingKey, spaceRoutingKey } from "../api/spaceApi";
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
  onclose: ((event: { code: number; reason?: string }) => void) | null = null;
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
  drop(code: number, reason?: string): void {
    this.onclose?.({ code, reason });
  }
  /** The subscribes this socket sent, most recent last. */
  subscribes(): Record<string, unknown>[] {
    return this.sent.filter((message) => message.type === "subscribe");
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
        JSON.stringify({ type: "snapshot", collections: { cards: [{ id: "a", version: "1" }] } }),
      ),
    ).toEqual({
      kind: "snapshot",
      collections: { cards: [{ id: "a", version: "1" }] },
      partial: false,
    });
    expect(
      parseSpacePushFrame(
        JSON.stringify({
          type: "changed",
          scope: "viewer",
          changed: { cards: [{ id: "a", version: "2", deleted: false }] },
        }),
      ),
    ).toEqual({
      kind: "changed",
      scope: "viewer",
      changed: { cards: [{ id: "a", version: "2", deleted: false }] },
    });
  });

  it("returns null for anything else", () => {
    expect(parseSpacePushFrame("not json")).toBeNull();
    expect(parseSpacePushFrame(JSON.stringify({ type: "mystery" }))).toBeNull();
    expect(
      parseSpacePushFrame(JSON.stringify({ type: "snapshot", collections: { cards: [{}] } })),
    ).toBeNull();
    expect(parseSpacePushFrame(JSON.stringify({ type: "snapshot" }))).toBeNull();
    expect(
      parseSpacePushFrame(JSON.stringify({ type: "changed", changed: { cards: [{}] } })),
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

  it("subscribes with its revision and the collections watched so far, then reports live at the first snapshot", () => {
    const log = listenerLog();
    const subscription = hub.subscribe(
      "app-1",
      { revisionId: "rev-7", hidden: false },
      log.listener,
    );
    subscription?.watchCollection("cards", 50);
    lastSocket().open();
    expect(lastSocket().sent).toEqual([
      { type: "subscribe", revision_id: "rev-7", collections: [{ name: "cards", limit: 50 }] },
    ]);

    lastSocket().receive({ type: "snapshot", collections: { cards: [{ id: "a", version: "1" }] } });
    expect(log.live).toEqual([true]);
    // A later reconciliation of one collection reaches the frames marked partial.
    lastSocket().receive({
      type: "snapshot",
      collections: { cards: [{ id: "a", version: "2" }] },
      partial: true,
    });
    expect(log.frames).toEqual([
      { kind: "snapshot", collections: { cards: [{ id: "a", version: "1" }] }, partial: false },
      { kind: "snapshot", collections: { cards: [{ id: "a", version: "2" }] }, partial: true },
    ]);
  });

  it("sends a fresh subscribe on the open socket when a new collection is watched", () => {
    const subscription = hub.subscribe(
      "app-1",
      { revisionId: "r1", hidden: false },
      listenerLog().listener,
    );
    lastSocket().open();
    lastSocket().receive({ type: "snapshot", collections: {} });
    expect(lastSocket().subscribes()).toHaveLength(1);

    subscription?.watchCollection("notes", 20);
    subscription?.watchCollection("notes", 20);
    expect(lastSocket().subscribes()).toEqual([
      { type: "subscribe", revision_id: "r1", collections: [] },
      { type: "subscribe", revision_id: "r1", collections: [{ name: "notes", limit: 20 }] },
    ]);
  });

  it("covers each collection at its largest limit, so a smaller watch does not resubscribe", () => {
    const subscription = hub.subscribe(
      "app-1",
      { revisionId: "r1", hidden: false },
      listenerLog().listener,
    );
    lastSocket().open();
    lastSocket().receive({ type: "snapshot", collections: {} });
    subscription?.watchCollection("cards", 50);
    subscription?.watchCollection("cards", 10);
    expect(lastSocket().subscribes()).toEqual([
      { type: "subscribe", revision_id: "r1", collections: [] },
      { type: "subscribe", revision_id: "r1", collections: [{ name: "cards", limit: 50 }] },
    ]);
    subscription?.watchCollection("cards", 80);
    expect(lastSocket().subscribes().at(-1)).toEqual({
      type: "subscribe",
      revision_id: "r1",
      collections: [{ name: "cards", limit: 80 }],
    });
  });

  it("brings a parked space back for a visible frame that joins it", async () => {
    const hidden = hub.subscribe(
      "app-1",
      { revisionId: "r1", hidden: true },
      listenerLog().listener,
    );
    lastSocket().open();
    lastSocket().receive({ type: "snapshot", collections: {} });
    for (let elapsed = 0; elapsed < PARK_AFTER_HIDDEN_MS; elapsed += 30_000) {
      // oxlint-disable-next-line no-await-in-loop -- each heartbeat waits on the fake clock in turn
      await vi.advanceTimersByTimeAsync(30_000);
      lastSocket().receive({ type: "heartbeat" });
    }
    expect(lastSocket().closes).toEqual([1000]);
    expect(opened).toHaveLength(1);

    const joined = listenerLog();
    hub.subscribe("app-1", { revisionId: "r1", hidden: false }, joined.listener);
    expect(opened).toHaveLength(2);
    lastSocket().open();
    lastSocket().receive({ type: "snapshot", collections: { cards: [{ id: "a", version: "2" }] } });
    expect(joined.frames.at(-1)).toEqual({
      kind: "snapshot",
      collections: { cards: [{ id: "a", version: "2" }] },
      partial: false,
    });
    hidden?.release();
  });

  it("keeps existing frames subscribed when the owner key changes, and reconnects them with the new key", () => {
    const first = listenerLog();
    const subscription = hub.subscribe(
      "app-1",
      { revisionId: "r1", hidden: false },
      first.listener,
    );
    subscription?.watchCollection("cards", 50);
    lastSocket().open();
    lastSocket().receive({ type: "snapshot", collections: { cards: [{ id: "a", version: "1" }] } });

    keys["app-1"] = KEY_B;
    const second = listenerLog();
    hub.subscribe("app-1", { revisionId: "r1", hidden: false }, second.listener);
    expect(first.live.at(-1)).toBe(false);
    expect(opened).toHaveLength(2);
    expect(opened[1]?.url).toBe(`ws://test/app-1?key=${KEY_B}`);

    lastSocket().open();
    expect(lastSocket().subscribes().at(-1)).toEqual({
      type: "subscribe",
      revision_id: "r1",
      collections: [{ name: "cards", limit: 50 }],
    });
    lastSocket().receive({ type: "snapshot", collections: { cards: [{ id: "a", version: "2" }] } });
    const expected = {
      kind: "snapshot",
      collections: { cards: [{ id: "a", version: "2" }] },
      partial: false,
    };
    expect(first.frames.at(-1)).toEqual(expected);
    expect(second.frames.at(-1)).toEqual(expected);
    expect(first.live.at(-1)).toBe(true);
  });

  it("reconnects with the owner key learned since the last socket", async () => {
    const subscription = hub.subscribe(
      "app-1",
      { revisionId: "r1", hidden: false },
      listenerLog().listener,
    );
    subscription?.watchCollection("cards", 50);
    lastSocket().open();
    lastSocket().receive({ type: "snapshot", collections: {} });

    keys["app-1"] = KEY_B;
    lastSocket().drop(1006);
    await vi.advanceTimersByTimeAsync(1_000);
    expect(opened.at(-1)?.url).toBe(`ws://test/app-1?key=${KEY_B}`);
  });

  it("backs off further across short-lived connections instead of restarting the ramp at each snapshot", async () => {
    hub.subscribe("app-1", { revisionId: "r1", hidden: false }, listenerLog().listener);
    lastSocket().open();
    lastSocket().receive({ type: "snapshot", collections: {} });
    lastSocket().drop(1006);
    await vi.advanceTimersByTimeAsync(300);
    expect(opened).toHaveLength(2);

    // The second connection also drops at once, so its failure count keeps climbing: the retry waits longer.
    lastSocket().open();
    lastSocket().receive({ type: "snapshot", collections: {} });
    lastSocket().drop(1006);
    await vi.advanceTimersByTimeAsync(240);
    expect(opened).toHaveLength(2);
    await vi.advanceTimersByTimeAsync(300);
    expect(opened).toHaveLength(3);
  });

  it("sends a fresh subscribe on the open socket when a joining frame brings a new revision", () => {
    hub.subscribe("app-1", { revisionId: "r1", hidden: false }, listenerLog().listener);
    lastSocket().open();
    lastSocket().receive({ type: "snapshot", collections: {} });

    hub.subscribe("app-1", { revisionId: "r2", hidden: false }, listenerLog().listener);
    expect(lastSocket().subscribes().at(-1)).toEqual({
      type: "subscribe",
      revision_id: "r2",
      collections: [],
    });
  });

  it("does not reopen a refused space for a frame that mounts after the others left", () => {
    const first = hub.subscribe(
      "app-1",
      { revisionId: "r1", hidden: false },
      listenerLog().listener,
    );
    lastSocket().open();
    lastSocket().drop(4404);
    first?.release();

    hub.subscribe("app-1", { revisionId: "r1", hidden: false }, listenerLog().listener);
    expect(opened).toHaveLength(1);
  });

  it("gives a frame that joins a live space its live state at once", () => {
    const first = listenerLog();
    hub.subscribe("app-1", { revisionId: "r1", hidden: false }, first.listener);
    lastSocket().open();
    lastSocket().receive({ type: "snapshot", collections: {} });

    const second = listenerLog();
    hub.subscribe("app-1", { revisionId: "r1", hidden: false }, second.listener);
    expect(second.live).toEqual([true]);
    expect(opened).toHaveLength(1);
  });

  it("recovers a change whose notice was lost during a disconnect through the reconnect snapshot", async () => {
    const log = listenerLog();
    const subscription = hub.subscribe("app-1", { revisionId: "r1", hidden: false }, log.listener);
    subscription?.watchCollection("cards", 50);
    const first = lastSocket();
    first.open();
    first.receive({ type: "snapshot", collections: { cards: [{ id: "a", version: "1" }] } });
    first.receive({
      type: "changed",
      scope: "shared",
      changed: { cards: [{ id: "a", version: "2", deleted: false }] },
    });

    // The socket drops; the server changes record "a" again, and that notice never reaches the frame.
    first.drop(1006);
    expect(log.live).toEqual([true, false]);
    await vi.advanceTimersByTimeAsync(1_000);
    expect(opened).toHaveLength(2);
    const second = lastSocket();
    second.open();
    expect(second.sent).toEqual([
      { type: "subscribe", revision_id: "r1", collections: [{ name: "cards", limit: 50 }] },
    ]);

    // The reconnect's snapshot names the version the lost notice would have carried.
    second.receive({ type: "snapshot", collections: { cards: [{ id: "a", version: "3" }] } });
    expect(log.frames.at(-1)).toEqual({
      kind: "snapshot",
      collections: { cards: [{ id: "a", version: "3" }] },
      partial: false,
    });
    expect(log.live.at(-1)).toBe(true);
  });

  it("counts a silent socket as dead after the heartbeat window, and reconnects", async () => {
    hub.subscribe("app-1", { revisionId: "r1", hidden: false }, listenerLog().listener);
    const first = lastSocket();
    first.open();
    first.receive({ type: "snapshot", collections: {} });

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
    socket.receive({ type: "snapshot", collections: {} });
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
    lastSocket().receive({ type: "snapshot", collections: {} });
    lastSocket().drop(code);

    expect(log.live.at(-1)).toBe(false);
    await vi.advanceTimersByTimeAsync(120_000);
    expect(opened).toHaveLength(1);

    hub.subscribe("app-1", { revisionId: "r1", hidden: false }, listenerLog().listener);
    expect(opened).toHaveLength(1);
  });

  it("waits on a replaced revision without refusing the space, and reconnects for the new one", async () => {
    const log = listenerLog();
    hub.subscribe("app-1", { revisionId: "r1", hidden: false }, log.listener);
    lastSocket().open();
    lastSocket().receive({ type: "snapshot", collections: {} });
    lastSocket().drop(4412, "r1");

    expect(log.live.at(-1)).toBe(false);
    await vi.advanceTimersByTimeAsync(120_000);
    expect(opened).toHaveLength(1);
    // Another frame of the old revision opens nothing; a frame of the new one does.
    hub.subscribe("app-1", { revisionId: "r1", hidden: false }, listenerLog().listener);
    expect(opened).toHaveLength(1);
    hub.subscribe("app-1", { revisionId: "r2", hidden: false }, listenerLog().listener);
    expect(opened).toHaveLength(2);
    lastSocket().open();
    expect(lastSocket().subscribes().at(-1)).toMatchObject({ revision_id: "r2" });

    // A frame of r3 subscribes on the open socket before the close refusing r2 arrives: the close
    // names r2, so the channel, already on r3, reconnects with it.
    hub.subscribe("app-1", { revisionId: "r3", hidden: false }, listenerLog().listener);
    lastSocket().drop(4412, "r2");
    await vi.advanceTimersByTimeAsync(120_000);
    expect(opened).toHaveLength(3);
    lastSocket().open();
    expect(lastSocket().subscribes().at(-1)).toMatchObject({ revision_id: "r3" });

    // r3's snapshot retires the refusal of r2. The frames still subscribed keep the channel, so a
    // rollback to r2 moves it there, and a later drop reconnects with r2.
    lastSocket().receive({ type: "snapshot", collections: {} });
    hub.subscribe("app-1", { revisionId: "r2", hidden: false }, listenerLog().listener);
    expect(lastSocket().subscribes().at(-1)).toMatchObject({ revision_id: "r2" });
    lastSocket().drop(1006);
    await vi.advanceTimersByTimeAsync(120_000);
    expect(opened).toHaveLength(4);
    lastSocket().open();
    expect(lastSocket().subscribes().at(-1)).toMatchObject({ revision_id: "r2" });

    // A close refusing r2 arrives after r4 joined, so a retry is scheduled; a stale r2 frame joins
    // before it fires, so the retry connects nothing. A later r4 frame still connects.
    hub.subscribe("app-1", { revisionId: "r4", hidden: false }, listenerLog().listener);
    lastSocket().drop(4412, "r2");
    hub.subscribe("app-1", { revisionId: "r2", hidden: false }, listenerLog().listener);
    await vi.advanceTimersByTimeAsync(120_000);
    expect(opened).toHaveLength(4);
    const recovered = listenerLog();
    hub.subscribe("app-1", { revisionId: "r4", hidden: false }, recovered.listener);
    expect(opened).toHaveLength(5);
    lastSocket().open();
    expect(lastSocket().subscribes().at(-1)).toMatchObject({ revision_id: "r4" });
    // The reconnect works: its snapshot reaches the frames, which are live again.
    lastSocket().receive({ type: "snapshot", collections: { cards: [] } });
    for (const subscriber of [recovered, log]) {
      expect(subscriber.frames.at(-1)).toMatchObject({ kind: "snapshot" });
      expect(subscriber.live.at(-1)).toBe(true);
    }
  });

  it("ends push on a revoked frame, passing a resync to the frames and reconnecting nothing", async () => {
    const log = listenerLog();
    hub.subscribe("app-1", { revisionId: "r1", hidden: false }, log.listener);
    lastSocket().open();
    lastSocket().receive({ type: "snapshot", collections: {} });
    lastSocket().receive({ type: "revoked" });

    expect(log.frames.at(-1)).toEqual({ kind: "resync" });
    expect(log.live.at(-1)).toBe(false);
    expect(lastSocket().closes).toEqual([1000]);
    await vi.advanceTimersByTimeAsync(120_000);
    expect(opened).toHaveLength(1);
  });

  it("parks the socket once every frame has been hidden for five minutes, and resubscribes its collections on resume", async () => {
    const subscription = hub.subscribe(
      "app-1",
      { revisionId: "r1", hidden: false },
      listenerLog().listener,
    );
    subscription?.watchCollection("cards", 50);
    lastSocket().open();
    lastSocket().receive({ type: "snapshot", collections: {} });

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
    expect(lastSocket().sent).toEqual([
      { type: "subscribe", revision_id: "r1", collections: [{ name: "cards", limit: 50 }] },
    ]);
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

  it("reconnects at once with the new key and same collections when the space moved, then backs off if that fails", async () => {
    noteRoutingKey("moving", KEY);
    hub = new SpacePushHub({
      url: (appId, key) => `ws://test/${appId}?key=${key}`,
      open: (url) => {
        const socket = new FakeSocket();
        opened.push({ url, socket });
        return socket;
      },
    });
    const subscription = hub.subscribe(
      "moving",
      { revisionId: "r1", hidden: false },
      listenerLog().listener,
    );
    subscription?.watchCollection("cards", 50);
    const first = lastSocket();
    first.open();
    first.receive({ type: "snapshot", collections: {} });

    first.drop(4409, KEY_B);
    await vi.advanceTimersByTimeAsync(500);
    expect(opened).toHaveLength(2);
    expect(opened[1]?.url).toBe(`ws://test/moving?key=${KEY_B}`);
    const moved = lastSocket();
    moved.open();
    expect(moved.sent).toEqual([
      { type: "subscribe", revision_id: "r1", collections: [{ name: "cards", limit: 50 }] },
    ]);

    // The prompt reconnect failed before a snapshot: this drop follows the ordinary backoff.
    moved.drop(4409, "invalid");
    expect(spaceRoutingKey("moving")).toBe(KEY_B);
    await vi.advanceTimersByTimeAsync(500);
    expect(opened).toHaveLength(3);
    expect(moved.closes).toEqual([]);
  });
});
