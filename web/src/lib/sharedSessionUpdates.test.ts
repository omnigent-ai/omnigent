// Guards shared-tab watch acknowledgement and discovery through browser transport boundaries.
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import { type OmnigentBackgroundTaskKind, setOmnigentHostConfig } from "./host";
import type { SessionListWireItem } from "./sessionListCache";
import type { SessionUpdatesFrame } from "./sessionUpdatesSocket";
import { SessionUpdatesSocket } from "./sessionUpdatesSocket";
import {
  frameForTab,
  ticketWatchesKey,
  JOIN_TIMEOUT_MS,
  LEADER_SILENCE_MS,
  MEMBER_PRUNE_INTERVAL_MS,
  REJECTION_RETRY_MS,
  SERVER_MAX_WATCHED,
  SharedSessionUpdates,
  type SharedUpdatesEnvironment,
  type TabChannel,
  type UpdatesTransport,
  type TicketWatch,
  type WatchOptions,
} from "./sharedSessionUpdates";

// Several tabs in one test process. The browser pieces a real tab would share
// with the others are stood in for: Web Locks (exclusive, first come first
// served, released when the holder's promise settles), BroadcastChannel
// (delivered to every other tab, never to the sender), and each tab's
// WebSocket, which the test drives by hand to play the server.

type LockCallback = (lock: Lock | null) => unknown;

class FakeLocks {
  private readonly held = new Set<string>();
  private readonly queues = new Map<string, { run: LockCallback; aborted: boolean }[]>();

  request(name: string, options: { signal?: AbortSignal }, callback: LockCallback): Promise<void> {
    return new Promise((resolve, reject) => {
      const waiter = {
        run: (lock: Lock | null) => {
          Promise.resolve(callback(lock)).then(() => {
            this.held.delete(name);
            this.grantNext(name);
            resolve();
          });
        },
        aborted: false,
      };
      options.signal?.addEventListener("abort", () => {
        waiter.aborted = true;
        reject(new DOMException("aborted", "AbortError"));
      });
      const queue = this.queues.get(name) ?? [];
      this.queues.set(name, queue);
      queue.push(waiter);
      this.grantNext(name);
    });
  }

  /** When set, a query reads the locks at once but answers only after this settles. */
  queryDelay: Promise<void> | null = null;

  async query(): Promise<LockManagerSnapshot> {
    const held = [...this.held].map((name) => ({ name, mode: "exclusive" as const }));
    if (this.queryDelay !== null) await this.queryDelay;
    return { held };
  }

  private grantNext(name: string): void {
    if (this.held.has(name)) return;
    const queue = this.queues.get(name) ?? [];
    let next = queue.shift();
    while (next?.aborted) next = queue.shift();
    if (next === undefined) return;
    this.held.add(name);
    next.run({ name, mode: "exclusive" });
  }
}

class FakeChannelHub {
  private readonly channels = new Set<FakeChannel>();

  open(name: string): FakeChannel {
    const channel = new FakeChannel(this, name);
    this.channels.add(channel);
    return channel;
  }

  /** While set, tabs' requests to join wait here, as they do while the leader's tab is busy. */
  heldWatches: (() => void)[] | null = null;
  /**
   * When set, relayed frames arrive in a later task, as a real BroadcastChannel
   * delivers them, so a receiving tab can't run inside the sender's call stack.
   */
  queueFrames = false;

  post(sender: FakeChannel, message: unknown): void {
    const send = () => {
      for (const channel of this.channels) {
        if (channel !== sender && channel.name === sender.name) {
          channel.onmessage?.({ data: structuredClone(message) });
        }
      }
    };
    if (this.queueFrames && (message as { type?: string }).type === "frame") {
      setTimeout(send, 0);
      return;
    }
    if (this.heldWatches !== null && (message as { type?: string }).type === "watch") {
      this.heldWatches.push(send);
      return;
    }
    send();
  }

  releaseWatches(): void {
    const held = this.heldWatches ?? [];
    this.heldWatches = null;
    for (const send of held) send();
  }

  close(channel: FakeChannel): void {
    this.channels.delete(channel);
  }
}

class FakeChannel implements TabChannel {
  onmessage: ((event: { data: unknown }) => void) | null = null;
  private readonly hub: FakeChannelHub;
  readonly name: string;

  constructor(hub: FakeChannelHub, name: string) {
    this.hub = hub;
    this.name = name;
  }

  postMessage(message: unknown): void {
    this.hub.post(this, message);
  }

  close(): void {
    this.hub.close(this);
  }
}

/**
 * One tab's WebSocket: records what the tab asked of it and plays the server.
 *
 * The server normally keeps up: it is watching whatever was last asked for.
 * With `serverLags` set it applies each watch request only when the test
 * pushes the snapshot that answers it, as a real server does.
 */
class FakeTransport implements UpdatesTransport {
  running = false;
  connected = false;
  watched: string[] = [];
  tickets: TicketWatch[] = [];
  board = false;
  setWatchedTickets(tickets: TicketWatch[], options?: { force?: boolean }): void {
    this.setWatched(this.watched, { tickets, forceTickets: options?.force });
  }
  refreshes = 0;
  refreshRouting(): void {
    this.refreshes += 1;
  }
  serverLags = false;
  /** Every watch-set sent to the server, in order. */
  readonly watches: string[][] = [];
  private serverWatched: ReadonlySet<string> = new Set();
  private readonly unanswered: string[][] = [];
  private readonly listeners = new Set<(frame: SessionUpdatesFrame) => void>();
  private readonly statusListeners = new Set<() => void>();

  start(): void {
    this.running = true;
  }

  stop(): void {
    this.running = false;
    this.setConnected(false);
  }

  isConnected(): boolean {
    return this.connected;
  }

  subscribeStatus(listener: () => void): () => void {
    this.statusListeners.add(listener);
    return () => this.statusListeners.delete(listener);
  }

  setWatched(watched: string[], options?: WatchOptions): void {
    const unchanged = [...watched].sort().join(",") === [...this.watched].sort().join(",");
    const ticketsChanged =
      options?.tickets !== undefined &&
      ticketWatchesKey(options.tickets) !== ticketWatchesKey(this.tickets);
    const boardChanged = options?.board !== undefined && options.board !== this.board;
    if (
      unchanged &&
      !ticketsChanged &&
      !boardChanged &&
      options?.force !== true &&
      options?.forceTickets !== true
    )
      return;
    this.watched = watched;
    if (options?.board !== undefined) this.board = options.board;
    if (options?.tickets !== undefined) this.tickets = options.tickets;
    this.watches.push([...watched].sort());
    if (this.serverLags) this.unanswered.push(watched);
    else this.serverWatched = new Set(watched);
  }

  isWatching(id: string): boolean {
    return this.serverWatched.has(id);
  }

  subscribe(listener: (frame: SessionUpdatesFrame) => void): () => void {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  }

  /** The socket opened or closed. */
  setConnected(connected: boolean): void {
    if (this.connected === connected) return;
    this.connected = connected;
    for (const listener of this.statusListeners) listener();
  }

  /** The server pushed a frame. A snapshot answers the oldest watch request still waiting. */
  push(frame: SessionUpdatesFrame): void {
    if (frame.type === "snapshot") {
      const answered = this.unanswered.shift();
      if (answered !== undefined) this.serverWatched = new Set(answered);
    }
    for (const listener of this.listeners) listener(frame);
  }
}

interface Tab {
  updates: SharedSessionUpdates;
  transport: FakeTransport;
  frames: SessionUpdatesFrame[];
}

function row(id: string): SessionListWireItem {
  return { id } as SessionListWireItem;
}

function ids(frame: SessionUpdatesFrame | undefined): string[] {
  if (frame?.type === "snapshot" || frame?.type === "changed") {
    return frame.items.map((item) => item.id);
  }
  return frame?.type === "removed" ? frame.ids : [];
}

describe("SharedSessionUpdates", () => {
  let locks: FakeLocks;
  let hub: FakeChannelHub;
  let tabCount: number;

  function openTab(
    watched: string[],
    environment: Partial<SharedUpdatesEnvironment> | null = {},
    eligibility?: { known: () => boolean; pending: Promise<void> },
  ): Tab {
    tabCount += 1;
    const tabId = `tab-${tabCount}`;
    const transport = new FakeTransport();
    const updates = new SharedSessionUpdates(
      transport,
      () =>
        environment === null || eligibility?.known() === false
          ? null
          : {
              locks: locks as unknown as SharedUpdatesEnvironment["locks"],
              openChannel: (name) => hub.open(name),
              scope: "server-a|user-a",
              tabId,
              ...environment,
            },
      () => (eligibility?.known() === false ? eligibility.pending : null),
    );
    const frames: SessionUpdatesFrame[] = [];
    updates.subscribe((frame) => frames.push(frame));
    updates.setWatched(watched);
    updates.start();
    return { updates, transport, frames };
  }

  /** Let lock grants and the messages they cause settle. */
  async function settle(): Promise<void> {
    await vi.advanceTimersByTimeAsync(0);
  }

  beforeEach(() => {
    vi.useFakeTimers();
    locks = new FakeLocks();
    hub = new FakeChannelHub();
    tabCount = 0;
  });

  afterEach(() => {
    vi.clearAllTimers();
    vi.useRealTimers();
  });

  it.each([
    ["alone", null],
    ["leading the other tabs", {}],
  ] as const)(
    "watches only the server's cap of a long sidebar, its first rows, %s",
    async (_case, environment) => {
      // The server drops ids past its cap; sending them only grows the watch frame.
      const sidebar = Array.from({ length: SERVER_MAX_WATCHED + 100 }, (_, index) => `s${index}`);
      const tab = openTab(sidebar, environment);
      await settle();

      expect(tab.transport.running).toBe(true);
      expect(tab.transport.watched).toEqual(sidebar.slice(0, SERVER_MAX_WATCHED));
    },
  );

  it("opens one socket for two tabs, watching both tabs' sessions", async () => {
    const first = openTab(["a", "b"]);
    await settle();
    const second = openTab(["b", "c"]);
    await settle();

    expect(first.transport.running).toBe(true);
    expect(second.transport.running).toBe(false);
    expect(first.transport.watched.toSorted()).toEqual(["a", "b", "c"]);
  });

  // Real watch acknowledgements must clear coverage even when no readable row remains for a tab.
  it.each(["leader", "follower"])(
    "delivers an authoritative empty snapshot to the %s through the socket",
    async (target) => {
      const wires: BrowserSocket[] = [];
      class BrowserSocket {
        static OPEN = 1;
        readyState = 0;
        onopen: (() => void) | null = null;
        onclose: (() => void) | null = null;
        onmessage: ((event: MessageEvent) => void) | null = null;
        constructor() {
          wires.push(this);
        }
        send() {}
        open() {
          this.readyState = BrowserSocket.OPEN;
          this.onopen?.();
        }
        close() {
          this.readyState = 3;
          this.onclose?.();
        }
        emit(frame: SessionUpdatesFrame) {
          this.onmessage?.({ data: JSON.stringify(frame) } as MessageEvent);
        }
      }
      vi.stubGlobal("WebSocket", BrowserSocket);
      const environment = (tabId: string): SharedUpdatesEnvironment => ({
        locks: locks as unknown as SharedUpdatesEnvironment["locks"],
        openChannel: (name) => hub.open(name),
        scope: "empty-coverage",
        tabId,
      });
      const first = new SharedSessionUpdates(new SessionUpdatesSocket(), () =>
        environment("leader"),
      );
      const second = new SharedSessionUpdates(new SessionUpdatesSocket(), () =>
        environment("follower"),
      );
      // The host task each tab's listener runs in, and any task started inside another.
      let currentTask: OmnigentBackgroundTaskKind | null = null;
      const nestedTasks: OmnigentBackgroundTaskKind[] = [];
      setOmnigentHostConfig({
        runBackgroundTask: (kind, task) => {
          if (currentTask !== null) nestedTasks.push(kind);
          const previousTask = currentTask;
          currentTask = kind;
          try {
            task();
          } finally {
            currentTask = previousTask;
          }
        },
      });
      hub.queueFrames = true;
      const received: SessionUpdatesFrame[] = [];
      const announcements: string[][] = [];
      const receivedIn: (OmnigentBackgroundTaskKind | null)[] = [];
      const watched = target === "leader" ? first : second;
      watched.subscribe((frame, discovered = []) => {
        received.push(frame);
        announcements.push([...discovered]);
        receivedIn.push(currentTask);
      });
      try {
        const firstIds = target === "leader" ? ["card-session"] : ["other"];
        first.setWatched(firstIds);
        first.start();
        await settle();
        const wire = wires[0];
        wire.open();
        second.setWatched(target === "leader" ? ["other"] : ["card-session"]);
        second.start();
        await settle();
        wire.emit({ type: "snapshot", items: firstIds.map(row) });
        await settle();
        if (target === "follower") expect(received).toEqual([]);
        wire.emit({ type: "snapshot", items: [row("card-session"), row("other")] });
        await settle();
        expect(received.at(-1)).toEqual({ type: "snapshot", items: [row("card-session")] });
        received.length = 0;
        receivedIn.length = 0;
        (target === "leader" ? second : first).setWatched(["other", "new-other"]);
        wire.emit({ type: "snapshot", items: [row("other"), row("new-other")] });
        await settle();
        expect(received.at(-1)).toEqual({ type: "snapshot", items: [] });
        watched.setWatched([]);
        wire.emit({ type: "snapshot", items: [row("other"), row("new-other")] });
        wire.emit({ type: "changed", items: [row("card-session")] });
        await settle();
        expect(received.at(-1)).toEqual({ type: "changed", items: [row("card-session")] });
        expect(announcements.at(-1)).toEqual(["card-session"]);
        wire.emit({ type: "heartbeat" });
        await settle();
        expect(received.at(-1)).toEqual({ type: "heartbeat" });
        // Each frame reaches the tab inside one session_update task of its own; a heartbeat in none.
        expect(receivedIn).toEqual([...received.slice(0, -1).map(() => "session_update"), null]);
        expect(nestedTasks).toEqual([]);
      } finally {
        first.stop();
        second.stop();
        setOmnigentHostConfig({});
        vi.unstubAllGlobals();
      }
    },
  );

  it("shares board subscriptions alongside ticket watches and removes the last board interest", async () => {
    const first = openTab([]);
    await settle();
    const second = openTab([]);
    await settle();
    second.updates.setWatchedBoard(true);
    expect(first.transport.board).toBe(true);
    const ticket = { project_id: "project", ticket_id: "ticket" };
    first.updates.setWatchedTickets([ticket]);
    expect(first.transport.board).toBe(true);
    const frame = {
      type: "board_ticket_changed",
      project_id: "project",
      tickets: [{ id: "ticket", stage_id: "open" }],
    } as const;
    first.transport.push({ ...frame, tickets: [...frame.tickets] });
    expect(second.frames.at(-1)).toEqual(frame);
    const ack = { type: "board_subscribed", project_id: "project", active: true } as const;
    first.transport.push(ack);
    expect(second.frames.at(-1)).toEqual(ack);

    second.updates.setWatchedBoard(false);
    expect(first.transport.board).toBe(false);
    expect(first.transport.tickets).toEqual([ticket]);
  });

  it("avoids unchanged follower snapshots but re-acknowledges fresh ticket subscribers", async () => {
    const first = openTab(["a", "b"]);
    await settle();
    const second = openTab(["a", "b"]);
    await settle();
    const ticket = { project_id: "project", ticket_id: "ticket" };
    second.updates.setWatchedTickets([ticket]);
    const before = first.transport.watches.length;
    second.updates.setWatched(["a"]);
    expect(first.transport.watches).toHaveLength(before);
    second.updates.setWatchedTickets([ticket], { force: true });
    expect(first.transport.watches).toHaveLength(before + 1);
    expect(first.transport.tickets).toEqual([ticket]);
    const leaderBefore = first.transport.watches.length;
    first.updates.setWatchedTickets([ticket], { force: true });
    expect(first.transport.watches).toHaveLength(leaderBefore + 1);
    const beforeRemoval = first.transport.watches.length;
    second.updates.setWatchedTickets([]);
    expect(first.transport.watches).toHaveLength(beforeRemoval);
    expect(first.transport.tickets).toEqual([ticket]);
  });

  it("merges ticket watches without evicting a previously acknowledged ticket at the cap", async () => {
    const first = openTab([]);
    await settle();
    const second = openTab([]);
    await settle();
    const tickets = Array.from({ length: 10 }, (_, index) => ({
      project_id: "project",
      ticket_id: String(index),
    }));
    second.updates.setWatchedTickets(tickets);
    expect(first.transport.tickets).toEqual(tickets);
    first.updates.setWatchedTickets([{ project_id: "project", ticket_id: "new" }]);
    expect(first.transport.tickets).toEqual(tickets);
    second.updates.setWatchedTickets([]);
    expect(first.transport.tickets).toEqual([{ project_id: "project", ticket_id: "new" }]);
  });

  it("resets ticket health when a detached socket yields to a capped leader's filtered snapshot", async () => {
    const many = Array.from({ length: SERVER_MAX_WATCHED }, (_, index) => `s${index}`);
    const first = openTab(many);
    await settle();
    first.updates.setWatchedTickets(
      Array.from({ length: 10 }, (_, index) => ({
        project_id: "project",
        ticket_id: String(index),
      })),
    );
    first.transport.setConnected(true);
    const second = openTab(["follower"]);
    await settle();
    const ticket = { project_id: "project", ticket_id: "excluded" };
    second.updates.setWatchedTickets([ticket]);
    second.transport.setConnected(true);
    second.transport.push({ type: "ticket_activity", ...ticket, position: 4 });
    second.frames.length = 0;
    first.updates.setWatched(["leader"]);
    await vi.advanceTimersByTimeAsync(REJECTION_RETRY_MS + 1);
    first.transport.push({ type: "heartbeat" });
    expect(second.transport.running).toBe(true);
    expect(first.transport.tickets).not.toContainEqual(ticket);
    first.transport.push({ type: "snapshot", items: [row("leader")] });
    expect(second.transport.running).toBe(false);
    expect(second.updates.isConnected()).toBe(true);
    expect(second.frames).toContainEqual({ type: "ticket_subscriptions_reset" });
    expect(second.frames).toContainEqual({ type: "snapshot", items: [] });
    second.frames.length = 0;
    first.transport.push({ type: "heartbeat" });
    expect(second.frames).toEqual([{ type: "heartbeat" }]);
    first.updates.setWatchedTickets([]);
    first.transport.push({ type: "ticket_activity", ...ticket, position: 5 });
    expect(second.frames.at(-1)).toEqual({ type: "ticket_activity", ...ticket, position: 5 });
  });

  it("receives fresh board and ticket acknowledgements after the covering snapshot resets health", async () => {
    const first = openTab(["leader"]);
    await settle();
    const second = openTab(["follower"]);
    await settle();
    await vi.advanceTimersByTimeAsync(LEADER_SILENCE_MS);
    const ticket = { project_id: "project", ticket_id: "ticket" };
    second.updates.setWatchedTickets([ticket]);
    second.updates.setWatchedBoard(true);
    const boardAck = { type: "board_subscribed", project_id: "project", active: true } as const;
    second.transport.setConnected(true);
    second.transport.push(boardAck);
    second.transport.push({ type: "ticket_activity", ...ticket, position: 4 });
    first.transport.push({ type: "heartbeat" });
    const watches = first.transport.watches.length;
    expect(first.transport.tickets).toEqual([ticket]);
    expect(first.transport.board).toBe(true);
    second.frames.length = 0;
    first.transport.push({ type: "snapshot", items: [row("leader")] });
    first.transport.push(boardAck);
    expect(second.transport.running).toBe(false);
    expect(second.frames).toEqual([
      { type: "ticket_subscriptions_reset" },
      { type: "snapshot", items: [] },
      boardAck,
    ]);
    // Ticket watermarks follow the snapshot and board acknowledgement.
    first.transport.push({ type: "ticket_activity", ...ticket, position: 4 });
    expect(second.frames.at(-1)).toEqual({ type: "ticket_activity", ...ticket, position: 4 });
    expect(first.transport.watches).toHaveLength(watches);
  });

  it("re-acknowledges its existing own socket when a handoff stalls", async () => {
    const first = openTab(["leader"]);
    await settle();
    const second = openTab(["follower"]);
    await settle();
    await vi.advanceTimersByTimeAsync(LEADER_SILENCE_MS);
    expect(second.transport.running).toBe(true);
    const ticket = { project_id: "project", ticket_id: "ticket" };
    second.updates.setWatchedTickets([ticket]);
    second.transport.setConnected(true);
    second.transport.push({ type: "ticket_activity", ...ticket, position: 4 });
    first.transport.push({ type: "heartbeat" });
    expect(second.transport.running).toBe(true);
    const before = second.transport.watches.length;
    second.frames.length = 0;
    await vi.advanceTimersByTimeAsync(LEADER_SILENCE_MS);
    expect(second.transport.running).toBe(true);
    expect(second.transport.watches).toHaveLength(before + 1);
    expect(second.transport.tickets).toEqual([ticket]);
    expect(second.frames).toEqual([{ type: "ticket_subscriptions_reset" }]);
    second.transport.push({ type: "ticket_activity", ...ticket, position: 4 });
    expect(second.frames.at(-1)).toEqual({ type: "ticket_activity", ...ticket, position: 4 });
  });

  it("sends follower ticket frames through the existing shared connection", async () => {
    const first = openTab([]);
    await settle();
    const second = openTab([]);
    await settle();
    const ticket = { project_id: "project", ticket_id: "ticket" };
    second.updates.setWatchedTickets([ticket]);
    expect(second.transport.running).toBe(false);
    const frame = { type: "ticket_activity" as const, ...ticket, position: 4 };
    first.transport.push(frame);
    expect(second.frames.at(-1)).toEqual(frame);
    second.updates.stop();
    expect(first.transport.tickets).toEqual([]);
  });

  it("gives each tab only the rows it is showing", async () => {
    const first = openTab(["a", "b"]);
    await settle();
    const second = openTab(["b", "c"]);
    await settle();

    first.transport.push({ type: "changed", items: [row("a"), row("b"), row("c")] });

    expect(ids(first.frames.at(-1))).toEqual(["a", "b"]);
    expect(ids(second.frames.at(-1))).toEqual(["b", "c"]);
  });

  it("keeps a late update for a session a tab just stopped showing away from the other tabs", async () => {
    const first = openTab(["a"]);
    await settle();
    const second = openTab(["b"]);
    await settle();
    first.transport.serverLags = true;
    const firstSaw = first.frames.length;
    const secondSaw = second.frames.length;

    // The second tab adds c, then drops b. The server has heard neither yet.
    second.updates.setWatched(["b", "c"]);
    second.updates.setWatched(["c"]);
    first.transport.push({ type: "changed", items: [row("b")] });
    // Its answer to the first request still lists b, and it still watches b after it.
    first.transport.push({ type: "snapshot", items: [row("a"), row("b"), row("c")] });
    first.transport.push({ type: "changed", items: [row("b")] });

    // b is an ordinary watched row on its way out, not a session the server announced.
    expect(first.frames.slice(firstSaw).flatMap(ids)).not.toContain("b");
    expect(second.frames.slice(secondSaw).flatMap(ids)).not.toContain("b");

    // Once the server has answered the request that dropped b, an update for b is an announcement.
    first.transport.push({ type: "snapshot", items: [row("a"), row("c")] });
    first.transport.push({ type: "changed", items: [row("b")] });
    expect(ids(first.frames.at(-1))).toEqual(["b"]);
    expect(ids(second.frames.at(-1))).toEqual(["b"]);
  });

  it("delivers an announcement to every tab though one tab has just started showing that session", async () => {
    const first = openTab(["a"]);
    await settle();
    const second = openTab(["b"]);
    await settle();
    first.transport.serverLags = true;

    // The server announces x, unwatched. Before the frame arrives, the second tab starts showing x.
    second.updates.setWatched(["b", "x"]);
    first.transport.push({ type: "changed", items: [row("x")] });

    // The server wasn't watching x when it sent that, so it is still news to the first tab.
    expect(ids(first.frames.at(-1))).toEqual(["x"]);
    expect(ids(second.frames.at(-1))).toEqual(["x"]);
  });

  it("asks the server to restate a session a second tab starts showing, though the socket already watches it", async () => {
    const first = openTab(["a", "b"]);
    await settle();
    const second = openTab(["a"]);
    await settle();
    const sentBefore = first.transport.watches.length;

    second.updates.setWatched(["a", "b"]);

    // Same union, sent again, and the snapshot it produces reaches the second tab.
    expect(first.transport.watches.length).toBe(sentBefore + 1);
    expect(first.transport.watches.at(-1)).toEqual(["a", "b"]);
    first.transport.push({ type: "snapshot", items: [row("a"), row("b")] });
    expect(ids(second.frames.at(-1))).toEqual(["a", "b"]);
  });

  it("re-sends the watch-set when another tab starts showing a session, so the server restates it", async () => {
    const first = openTab(["a"]);
    await settle();
    const second = openTab(["a"]);
    await settle();
    const sentBefore = first.transport.watches.length;

    // The union is unchanged, but the second tab needs these rows' current state.
    second.updates.setWatched(["a"]);
    expect(first.transport.watches.length).toBe(sentBefore);
    second.updates.setWatched(["a", "b"]);
    expect(first.transport.watches.at(-1)).toEqual(["a", "b"]);
    const afterAdd = first.transport.watches.length;
    second.updates.setWatched(["a"]);
    // Dropping an id narrows the set without asking for a snapshot.
    expect(first.transport.watches.at(-1)).toEqual(["a"]);
    expect(first.transport.watches.length).toBe(afterAdd + 1);
  });

  it("delivers a session the server announces to every tab", async () => {
    const first = openTab(["a"]);
    await settle();
    const second = openTab(["b"]);
    await settle();

    // Not in any watch-set: a session just created or shared with the user.
    first.transport.push({ type: "changed", items: [row("new")] });

    expect(ids(first.frames.at(-1))).toEqual(["new"]);
    expect(ids(second.frames.at(-1))).toEqual(["new"]);
  });

  it("delivers an announcement to a tab that has asked to join and not yet been taken in", async () => {
    // The leader shows the joining tab's row itself, so its socket carries frames about it.
    const first = openTab(["a", "b"]);
    await settle();
    first.transport.setConnected(true);
    // The tab has asked to join; its request has not reached the leader yet.
    hub.heldWatches = [];
    const second = openTab(["b"]);
    await settle();
    const watchesBefore = first.transport.watches.length;
    // The host task each frame reaches the joining tab in. The leader's fake socket runs
    // in none, so any task the joining tab is in is one it started.
    let currentTask: OmnigentBackgroundTaskKind | null = null;
    setOmnigentHostConfig({
      runBackgroundTask: (kind, task) => {
        const previousTask = currentTask;
        currentTask = kind;
        try {
          task();
        } finally {
          currentTask = previousTask;
        }
      },
    });
    onTestFinished(() => setOmnigentHostConfig({}));
    const receivedIn: (OmnigentBackgroundTaskKind | null)[] = [];
    second.updates.subscribe(() => receivedIn.push(currentTask));
    first.transport.push({ type: "snapshot", items: [row("a"), row("b")] });
    first.transport.push({ type: "changed", items: [row("a")] });
    first.transport.push({ type: "changed", items: [row("b")] });
    first.transport.push({ type: "removed", ids: ["b"] });
    first.transport.push({ type: "changed", items: [row("new")] });
    // Not about any row: every tab gets it, as each would on its own socket.
    first.transport.push({ type: "hosts_changed" });

    // Rows reach a tab only once the leader has taken it in, its own included.
    expect(second.frames.map((frame) => [frame.type, ...ids(frame)])).toEqual([
      ["changed", "new"],
      ["hosts_changed"],
    ]);
    first.transport.push({ type: "heartbeat" });
    expect(second.frames.at(-1)).toEqual({ type: "heartbeat" });
    // Each relayed frame starts a session_update task of its own in this tab; a heartbeat none.
    expect(receivedIn).toEqual(["session_update", "session_update", null]);

    // It asked once. Asking again on each frame would make the leader restate every tab's rows.
    expect(hub.heldWatches).toHaveLength(1);
    hub.releaseWatches();
    await settle();
    // Joining makes the leader restate the tab's rows once.
    expect(first.transport.watches.length).toBe(watchesBefore + 1);
    expect(second.transport.running).toBe(false);
    first.transport.push({ type: "changed", items: [row("b")] });
    expect(ids(second.frames.at(-1))).toEqual(["b"]);
  });

  it("mirrors the shared socket's connection state in a tab without one", async () => {
    const first = openTab(["a"]);
    await settle();
    first.transport.setConnected(true);
    const second = openTab(["b"]);
    await settle();
    const changes: boolean[] = [];
    second.updates.subscribeStatus(() => changes.push(second.updates.isConnected()));

    expect(second.updates.isConnected()).toBe(true);
    first.transport.setConnected(false);
    first.transport.setConnected(true);

    expect(changes).toEqual([false, true]);
  });

  it("hands the socket to another tab when the tab holding it closes", async () => {
    const first = openTab(["a"]);
    await settle();
    const second = openTab(["b"]);
    const third = openTab(["c"]);
    await settle();

    first.updates.stop();
    await settle();

    expect(first.transport.running).toBe(false);
    expect(second.transport.running).toBe(true);
    expect(third.transport.running).toBe(false);
    // The closed tab's sessions are gone; the remaining tabs' are watched.
    expect(second.transport.watched.toSorted()).toEqual(["b", "c"]);
    second.transport.push({ type: "changed", items: [row("c")] });
    expect(ids(third.frames.at(-1))).toEqual(["c"]);
  });

  it("still announces a session shared again after a tab on its own socket took over", async () => {
    const many = Array.from({ length: SERVER_MAX_WATCHED }, (_, index) => `s${index}`);
    const first = openTab(many);
    await settle();
    // Too many sessions to share, so this tab runs its own, connected socket.
    const second = openTab(["x", "y"]);
    await settle();
    second.transport.setConnected(true);
    second.transport.push({ type: "snapshot", items: [row("x"), row("y")] });

    // The tab holding the shared socket closes; this tab's socket takes over as it is.
    first.updates.stop();
    await settle();
    expect(second.transport.running).toBe(true);

    // Access to x is revoked: the tab stops watching it, and the server restates the rest.
    second.transport.push({ type: "removed", ids: ["x"] });
    second.updates.setWatched(["y"]);
    second.transport.push({ type: "snapshot", items: [row("y")] });

    // x is shared again, which the server announces on its own.
    second.transport.push({ type: "changed", items: [row("x")] });
    expect(ids(second.frames.at(-1))).toEqual(["x"]);
  });

  it("keeps a tab that joined while the leader was checking which tabs are still open", async () => {
    const first = openTab(["a"]);
    await settle();
    openTab(["b"]);
    await settle();
    let answer: () => void = () => {};
    locks.queryDelay = new Promise<void>((resolve) => {
      answer = resolve;
    });
    // The check reads the open tabs now, and gets its answer later.
    await vi.advanceTimersByTimeAsync(MEMBER_PRUNE_INTERVAL_MS);

    const third = openTab(["c"]);
    await settle();
    expect(first.transport.watched).toContain("c");
    answer();
    await settle();

    // The answer predates the new tab, which is open and still relies on the shared socket.
    expect(first.transport.watched).toContain("c");
    expect(third.transport.running).toBe(false);
    first.transport.push({ type: "changed", items: [row("c")] });
    expect(ids(third.frames.at(-1))).toEqual(["c"]);
  });

  it("stops watching a tab's sessions when it leaves", async () => {
    const first = openTab(["a"]);
    await settle();
    const second = openTab(["b"]);
    await settle();

    second.updates.stop();

    expect(first.transport.watched).toEqual(["a"]);
  });

  it("stops watching the sessions of a tab that closed without saying so", async () => {
    const first = openTab(["a"]);
    await settle();
    openTab(["b"], { tabId: "crashed" });
    await settle();
    expect(first.transport.watched.toSorted()).toEqual(["a", "b"]);

    // A crashed tab posts nothing; the browser just releases its locks.
    const crashed = [...locks["held"]].find((name) => name.endsWith(":crashed"));
    locks["held"].delete(crashed ?? "");
    await vi.advanceTimersByTimeAsync(MEMBER_PRUNE_INTERVAL_MS);

    expect(first.transport.watched).toEqual(["a"]);
  });

  it("falls back to the tab's own socket when the tab holding the shared one goes silent", async () => {
    const first = openTab(["a"]);
    await settle();
    const second = openTab(["b"]);
    await settle();
    expect(second.transport.running).toBe(false);

    // A frozen tab keeps the lock but relays nothing, not even heartbeats.
    await vi.advanceTimersByTimeAsync(LEADER_SILENCE_MS);

    expect(second.transport.running).toBe(true);
    expect(second.transport.watched).toEqual(["b"]);
    second.transport.push({ type: "changed", items: [row("b")] });
    expect(ids(second.frames.at(-1))).toEqual(["b"]);
    expect(first.transport.running).toBe(true);
  });

  it("returns to the shared socket once the silent tab relays again", async () => {
    const first = openTab(["a"]);
    await settle();
    const second = openTab(["b"]);
    await settle();
    await vi.advanceTimersByTimeAsync(LEADER_SILENCE_MS);
    expect(second.transport.running).toBe(true);
    const sentBefore = first.transport.watches.length;

    // The silent tab wakes with an update for the other tab's session.
    first.transport.push({ type: "changed", items: [row("b")] });

    // The union is unchanged, but the returning tab's rows are asked for again.
    expect(first.transport.watches.length).toBe(sentBefore + 1);
    expect(first.transport.watched.toSorted()).toEqual(["a", "b"]);
    // Until that snapshot is relayed, the tab keeps its own socket and its updates.
    expect(second.transport.running).toBe(true);
    second.transport.push({ type: "changed", items: [row("b")] });
    expect(ids(second.frames.at(-1))).toEqual(["b"]);

    first.transport.push({ type: "snapshot", items: [row("a"), row("b")] });

    // The resumed row arrived, and only now is the tab's own socket closed.
    expect(second.frames.at(-1)).toEqual({ type: "snapshot", items: [row("b")] });
    expect(second.transport.running).toBe(false);
  });

  it("keeps relayed heartbeats from tripping the silence fallback", async () => {
    const first = openTab(["a"]);
    await settle();
    const second = openTab(["b"]);
    await settle();

    // The server's heartbeat, every 30 s, for twice the silence window.
    const heartbeat = setInterval(() => first.transport.push({ type: "heartbeat" }), 30_000);
    await vi.advanceTimersByTimeAsync(LEADER_SILENCE_MS * 2);
    clearInterval(heartbeat);

    expect(second.transport.running).toBe(false);
  });

  it("opens the tab's own socket when no tab answers in time", async () => {
    // Another tab holds the lock but never answers, e.g. it is frozen.
    void locks.request("omnigent:session-updates:v1:leader:server-a|user-a", {}, () => {
      return new Promise(() => {});
    });
    const tab = openTab(["a"]);
    await settle();
    expect(tab.transport.running).toBe(false);

    await vi.advanceTimersByTimeAsync(JOIN_TIMEOUT_MS);

    expect(tab.transport.running).toBe(true);
    expect(tab.transport.watched).toEqual(["a"]);
  });

  it("keeps a tab on its own socket when the tabs' sessions exceed the server's watch limit", async () => {
    const many = Array.from({ length: SERVER_MAX_WATCHED }, (_, index) => `s${index}`);
    const first = openTab(many);
    await settle();
    const second = openTab(["extra"]);
    await settle();

    expect(second.transport.running).toBe(true);
    expect(second.transport.watched).toEqual(["extra"]);
    expect(first.transport.watched).toHaveLength(SERVER_MAX_WATCHED);
    expect(first.transport.watched).not.toContain("extra");

    // Once its sessions fit, the tab joins the shared socket.
    second.updates.setWatched(["s0"]);
    first.transport.push({ type: "snapshot", items: many.map(row) });
    expect(second.transport.running).toBe(false);
  });

  it("keeps its own socket through a snapshot taken before the shared socket watched its sessions", async () => {
    const many = Array.from({ length: SERVER_MAX_WATCHED }, (_, index) => `s${index}`);
    const first = openTab(many);
    await settle();
    const second = openTab(["extra"]);
    await settle();
    first.transport.serverLags = true;

    // Room opens up, and the turned-away tab asks again with a session that fits.
    first.updates.setWatched(many.slice(1));
    second.updates.setWatched(["later"]);
    expect(first.transport.watched).toContain("later");

    // The server's answer to the earlier request doesn't have that session yet.
    first.transport.push({ type: "snapshot", items: many.slice(1).map(row) });
    expect(second.transport.running).toBe(true);

    first.transport.push({ type: "snapshot", items: [...many.slice(1), "later"].map(row) });
    expect(second.transport.running).toBe(false);
    expect(ids(second.frames.at(-1))).toEqual(["later"]);
  });

  it("keeps a late update away from other tabs when a tab's own socket takes over mid-request", async () => {
    const many = Array.from({ length: SERVER_MAX_WATCHED }, (_, index) => `s${index}`);
    const first = openTab(many);
    await settle();
    // Too many sessions to share, so this tab runs its own socket.
    const second = openTab(["x", "y"]);
    await settle();
    second.transport.serverLags = true;
    // It stops showing x; the server hasn't answered when the shared socket's tab closes.
    second.updates.setWatched(["y"]);
    first.updates.stop();
    await settle();
    const third = openTab(["z"]);
    await settle();
    const thirdSaw = third.frames.length;

    // Still watching x, the server sends an update for it.
    second.transport.push({ type: "changed", items: [row("x")] });
    expect(third.frames.slice(thirdSaw).flatMap(ids)).not.toContain("x");

    // After the answers to both requests, an update for x is an announcement.
    second.transport.push({ type: "snapshot", items: [row("y")] });
    second.transport.push({ type: "snapshot", items: [row("y"), row("z")] });
    second.transport.push({ type: "changed", items: [row("x")] });
    expect(ids(third.frames.at(-1))).toEqual(["x"]);
  });

  it("asks again after a while, since another tab may have freed room", async () => {
    const most = Array.from({ length: SERVER_MAX_WATCHED - 1 }, (_, index) => `s${index}`);
    const first = openTab(most);
    await settle();
    const second = openTab(["b"]);
    await settle();
    const third = openTab(["c"]);
    await settle();
    expect(third.transport.running).toBe(true);

    // The second tab leaves, and the turned-away tab's own sessions haven't changed.
    second.updates.stop();
    first.transport.push({ type: "heartbeat" });
    expect(first.transport.watched).not.toContain("c");

    await vi.advanceTimersByTimeAsync(REJECTION_RETRY_MS);
    first.transport.push({ type: "heartbeat" });
    expect(first.transport.watched).toContain("c");
    first.transport.push({ type: "snapshot", items: [row("c")] });
    expect(third.transport.running).toBe(false);
  });

  it("never drops the socket-holding tab's own sessions to fit another tab's", async () => {
    const many = Array.from({ length: SERVER_MAX_WATCHED - 1 }, (_, index) => `s${index}`);
    const first = openTab(many);
    await settle();
    openTab(["x", "y"]);
    await settle();

    expect(first.transport.watched.toSorted()).toEqual(many.toSorted());
  });

  it.each([
    ["another user", "server-a|user-b"],
    ["another server", "server-b|user-a"],
  ])("does not share a socket with a tab of %s", async (_label, scope) => {
    const first = openTab(["a"]);
    const other = openTab(["b"], { scope });
    await settle();

    expect(first.transport.running).toBe(true);
    expect(other.transport.running).toBe(true);
    expect(first.transport.watched).toEqual(["a"]);
    first.transport.push({ type: "changed", items: [row("b")] });
    expect(other.frames).toEqual([]);
  });

  it("moves a follower to the group of its new routing key", async () => {
    const leader = openTab(["a"]);
    const followerEnvironment = { scope: "server-a|user-a" };
    const follower = openTab(["b", "c"], followerEnvironment);
    await settle();
    expect(follower.transport.running).toBe(false);
    expect(leader.transport.watched.toSorted()).toEqual(["a", "b", "c"]);

    // The follower's own list resolves a different routing key than the leader's.
    followerEnvironment.scope = "server-a|user-a|host-b";
    follower.updates.refreshRouting();
    await settle();

    expect(follower.transport.running).toBe(true);
    expect(follower.transport.watched.toSorted()).toEqual(["b", "c"]);
    expect(leader.transport.watched).toEqual(["a"]);
    follower.transport.push({ type: "changed", items: [row("b")] });
    expect(follower.frames).toHaveLength(1);
  });

  it("leaves a tab in its group and reconnects its own socket when the scope is unchanged", async () => {
    const leader = openTab(["a"]);
    const follower = openTab(["b"]);
    await settle();

    follower.updates.refreshRouting();
    leader.updates.refreshRouting();
    await settle();

    expect(follower.transport.running).toBe(false);
    expect(leader.transport.watched.toSorted()).toEqual(["a", "b"]);
    expect(leader.transport.refreshes).toBe(1);
  });

  it("reconnects the socket of a tab that doesn't share", async () => {
    const only = openTab(["a"], null);
    only.updates.refreshRouting();
    expect(only.transport.refreshes).toBe(1);
  });

  it("starts sharing, without a restart, once the server's features have loaded", async () => {
    let known = false;
    let loaded: () => void = () => {};
    const eligibility = {
      known: () => known,
      pending: new Promise<void>((resolve) => {
        loaded = resolve;
      }),
    };
    // Both tabs start before the flag can be read, so each opens its own socket.
    const first = openTab(["a"], {}, eligibility);
    const second = openTab(["b"], {}, eligibility);
    await settle();
    first.transport.setConnected(true);
    second.transport.setConnected(true);
    expect(second.transport.running).toBe(true);

    known = true;
    loaded();
    await settle();

    // One tab's socket becomes the shared one; the other keeps its own until its rows are restated.
    expect(first.transport.watched.toSorted()).toEqual(["a", "b"]);
    expect(second.transport.running).toBe(true);
    first.transport.push({ type: "snapshot", items: [row("a"), row("b")] });
    expect(second.transport.running).toBe(false);
    expect(ids(second.frames.at(-1))).toEqual(["b"]);
  });

  it("stays on its own socket when the loaded features don't include sharing", async () => {
    const eligibility = { known: () => false, pending: Promise.resolve() };
    const first = openTab(["a"], {}, eligibility);
    const second = openTab(["b"], {}, eligibility);
    await settle();

    expect(first.transport.running).toBe(true);
    expect(second.transport.running).toBe(true);
    expect(first.transport.watched).toEqual(["a"]);
  });

  it("uses the tab's own socket, unshared, when sharing is unavailable", async () => {
    const shared = openTab(["a"]);
    await settle();
    const alone = openTab(["b"], null);
    await settle();

    expect(alone.transport.running).toBe(true);
    expect(alone.transport.watched).toEqual(["b"]);
    expect(shared.transport.watched).toEqual(["a"]);
    alone.transport.push({ type: "snapshot", items: [row("b")] });
    expect(ids(alone.frames.at(-1))).toEqual(["b"]);

    alone.updates.stop();
    expect(alone.transport.running).toBe(false);
  });

  it("reports disconnected and delivers nothing after stop()", async () => {
    const first = openTab(["a"]);
    await settle();
    first.transport.setConnected(true);
    const second = openTab(["a"]);
    await settle();
    expect(second.updates.isConnected()).toBe(true);

    second.updates.stop();
    first.transport.push({ type: "changed", items: [row("a")] });

    expect(second.updates.isConnected()).toBe(false);
    expect(second.frames).toEqual([]);
  });
});

describe("frameForTab", () => {
  const none: ReadonlySet<string> = new Set();

  it("drops a snapshot taken before the shared socket watched this tab's sessions", () => {
    // Delivered, it would read as "every session this tab shows was removed".
    const snapshot: SessionUpdatesFrame = { type: "snapshot", items: [row("other")] };
    expect(frameForTab(snapshot, new Set(["mine"]), none)).toBeNull();
  });

  it("keeps an empty snapshot for a tab that shows no sessions", () => {
    const snapshot: SessionUpdatesFrame = { type: "snapshot", items: [] };
    expect(frameForTab(snapshot, none, none)).toBe(snapshot);
  });

  it("reports only this tab's sessions as removed", () => {
    const removed: SessionUpdatesFrame = { type: "removed", ids: ["mine", "other"] };
    expect(frameForTab(removed, new Set(["mine"]), none)).toEqual({
      type: "removed",
      ids: ["mine"],
    });
    expect(frameForTab({ type: "removed", ids: ["other"] }, new Set(["mine"]), none)).toBeNull();
  });

  it("passes list-wide notices through to every tab", () => {
    for (const frame of [
      { type: "hosts_changed" },
      { type: "projects_changed" },
      { type: "heartbeat" },
      { type: "access_changed", ids: ["other"] },
    ] satisfies SessionUpdatesFrame[]) {
      expect(frameForTab(frame, new Set(["mine"]), none)).toBe(frame);
    }
  });
});
