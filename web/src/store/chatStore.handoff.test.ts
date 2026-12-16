// The planned stream handoff in the store: proven handoffs, the reconnect a failed proof
// becomes, the connect snapshot at the switch, presence, a pending stop, rate-limit windows,
// the queue deadline and stream-slot use.
import type * as IdentityModule from "@/lib/identity";

import { childSessionsQueryKey } from "@/hooks/useChildSessions";
import { PRESENCE_IDLE_AFTER_MS } from "@/lib/presenceIdle";
import { setSessionHost } from "@/lib/sessionHost";
import { type TerminalInfo, terminalsQueryKey } from "@/lib/terminals";
import { RATE_LIMIT_BASE_MS, resetRateLimitWindowForTests } from "@/lib/throttleWindow";
import { toast } from "sonner";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  HANDOFF_CATCHUP_TIMEOUT_MS,
  HANDOFF_QUEUE_DEADLINE_MS,
  HANDOFF_READY_TIMEOUT_MS,
  SSE_MAX_STREAM_AGE_MS,
  occupyHandoffQueueForTest,
  retryConversationLoad,
  startStreamPump,
  useChatStore,
} from "./chatStore";
import { conversationRegistry } from "./conversationRegistry";
import {
  assistantMessage,
  client,
  defaultFetchHandler,
  fetchMock,
  makeFakeSlotManager,
  mockResponse,
  pushableStream,
  seedSession,
  sse,
  type StreamSink,
} from "./chatStore.testHarness";
import { setStreamSlotManagerForTest } from "./streamSlots";

vi.mock("@/lib/identity", async (importOriginal) => {
  const actual = await importOriginal<typeof IdentityModule>();
  return {
    ...actual,
    getCurrentAuthorId: vi.fn<() => string | null>(() => null),
    getCurrentUserId: vi.fn<() => string | null>(() => null),
    subscribeIdentity: vi.fn(actual.subscribeIdentity),
  };
});

const setState = useChatStore.setState as unknown as Parameters<typeof startStreamPump>[2];
const getState = useChatStore.getState as unknown as Parameters<typeof startStreamPump>[3];

/** One SSE frame carrying a stream position, as the server sends a published event. */
function positioned(
  event: string,
  data: Record<string, unknown>,
  seq: number,
  token = "tok",
): string {
  return `event: ${event}\nid: ${token}-${seq}\ndata: ${JSON.stringify(data)}\n\n`;
}

const ready = (seq: number, token = "tok") => positioned("session.heartbeat", {}, seq, token);

/** A real fetch's abort rejection; jsdom's DOMException is not `instanceof Error` here. */
function abortError(): Error {
  return Object.assign(new Error("aborted"), { name: "AbortError" });
}

interface StreamOpen {
  session: string;
  sink: StreamSink | null;
  idle: boolean;
  signal: AbortSignal | undefined;
  status: number;
  /** The host-routing key the open was addressed to. */
  sliceKey: string | null;
}

const SLICE_KEY = "X-Databricks-Omnigent-Slice-Key";

/**
 * Route stream opens to sinks the test pushes frames into. Aborting an open errors its
 * body, as a real fetch does. `answer` can replace the Nth open's response (e.g. a 429).
 */
function routeStreams(answer?: (index: number) => Response | null): StreamOpen[] {
  const opens: StreamOpen[] = [];
  fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input.toString();
    const match = /\/v1\/sessions\/([^/?]+)\/stream(\?idle=true)?$/.exec(url);
    if (match) {
      const session = match[1]!;
      const idle = match[2] !== undefined;
      const sliceKey = new Headers(init?.headers).get(SLICE_KEY);
      const override = answer?.(opens.length);
      if (override) {
        opens.push({
          session,
          sink: null,
          idle,
          signal: init?.signal ?? undefined,
          status: override.status,
          sliceKey,
        });
        return override;
      }
      const sink = pushableStream();
      init?.signal?.addEventListener("abort", () => sink.error(abortError()));
      opens.push({
        session,
        sink,
        idle,
        signal: init?.signal ?? undefined,
        status: 200,
        sliceKey,
      });
      return mockResponse(null, { bodyStream: sink.stream });
    }
    const response = defaultFetchHandler(input, init);
    // A slim read leaves usage out, as the server says, so callers read it separately.
    if (url.includes("include_usage=false")) {
      return response
        .json()
        .then((body) => mockResponse({ ...(body as object), usage_included: false }));
    }
    return response;
  });
  return opens;
}

/** Catch-up reads issued for `id` so far. */
function reads(id: string): { items: number; slim: number; usage: number } {
  const urls = fetchMock.mock.calls.map(([input]) => String(input));
  const snapshot = (u: string) => u.startsWith(`/v1/sessions/${id}?`);
  return {
    items: urls.filter((u) => u.startsWith(`/v1/sessions/${id}/items`)).length,
    slim: urls.filter((u) => snapshot(u) && u.includes("include_usage=false")).length,
    usage: urls.filter((u) => snapshot(u) && u.includes("include_usage=true")).length,
  };
}

async function settle(ms = 50): Promise<void> {
  await vi.advanceTimersByTimeAsync(ms);
}

/** Keep `sink` alive past the stall guard while advancing `ms`. */
async function advanceWithHeartbeats(sink: StreamSink, ms: number): Promise<void> {
  for (let elapsed = 0; elapsed < ms; elapsed += 15_000) {
    sink.push(sse("session.heartbeat", {}));
    // eslint-disable-next-line no-await-in-loop
    await vi.advanceTimersByTimeAsync(Math.min(15_000, ms - elapsed));
  }
}

/** Start a pump for a viewed conversation whose stream joined at `tok-0`. */
async function startViewed(id: string, opens: StreamOpen[]) {
  seedSession(id, []);
  const controller = new AbortController();
  useChatStore.setState({ conversationId: id, abortController: controller });
  const loop = startStreamPump(id, controller, setState, getState);
  await settle(1);
  opens[0]!.sink!.push(ready(0));
  await settle();
  const stop = async () => {
    controller.abort();
    await settle(20);
    await loop;
  };
  return { controller, loop, stop };
}

/** Keep every one of `sinks` alive past the stall guard while advancing `ms`. */
async function advanceWithHeartbeatsAll(sinks: StreamSink[], ms: number): Promise<void> {
  for (let elapsed = 0; elapsed < ms; elapsed += 15_000) {
    for (const sink of sinks) sink.push(sse("session.heartbeat", {}));
    // eslint-disable-next-line no-await-in-loop
    await vi.advanceTimersByTimeAsync(Math.min(15_000, ms - elapsed));
  }
}

/** Whether any rendered block carries `text`. */
function rendered(text: string): boolean {
  return useChatStore.getState().blocks.some((block) => JSON.stringify(block).includes(text));
}

/** Run the stream to its age cap; the handoff opens the replacement. */
async function reachAgeCap(sink: StreamSink): Promise<void> {
  await advanceWithHeartbeats(sink, SSE_MAX_STREAM_AGE_MS - 1_000);
  await settle(1_000);
}

beforeEach(() => {
  vi.useFakeTimers();
  resetRateLimitWindowForTests();
});
afterEach(() => {
  vi.useRealTimers();
  resetRateLimitWindowForTests();
});

describe("chatStore — planned stream handoff", () => {
  // One text chunk per delta; the markers make repeats and gaps visible.
  const delta = (marker: string, seq: number) =>
    positioned("response.output_text.delta", { delta: `${marker.repeat(34)} ` }, seq);
  const markers = () =>
    useChatStore
      .getState()
      .blocks.flatMap((block) => (block.type === "text_chunk" ? [block.text.trim()[0]] : []));

  const orders: [string, boolean][] = [
    ["stands at the replacement's joining position", false],
    ["has already delivered the next event", true],
  ];

  it.each(orders)(
    "hands an aged stream to its replacement with nothing missed or repeated when the old stream %s",
    async (_name, oldAhead) => {
      const id = `conv_handoff_${oldAhead ? "past" : "at"}`;
      const opens = routeStreams();
      const { stop } = await startViewed(id, opens);
      const old = opens[0]!.sink!;
      await reachAgeCap(old);
      expect(opens).toHaveLength(2);
      expect(opens[0]!.signal?.aborted).toBe(false);
      const before = reads(id);
      // A turn starts streaming on the old connection while the replacement opens.
      old.push(
        positioned("response.created", { id: "resp_1", status: "in_progress", output: [] }, 1),
      );
      old.push(delta("A", 2));
      // A streaming turn's next event can reach the old connection first.
      if (oldAhead) old.push(delta("B", 3));
      await settle();

      // The replacement joined at 2: its in-flight replay restates the turn so far, then
      // its connect snapshot, then the turn goes on.
      const next = opens[1]!.sink!;
      next.push(ready(2));
      next.push(
        positioned("response.created", { id: "resp_1", status: "in_progress", output: [] }, 2),
      );
      next.push(delta("A", 2));
      next.push(
        sse("session.changed_files.invalidated", { session_id: id, environment_id: "default" }),
      );
      next.push(delta("B", 3));
      next.push(delta("C", 4));
      next.push(delta("D", 5));
      await settle(100);

      expect(opens.map((open) => open.signal?.aborted)).toEqual([true, false]);
      expect(markers()).toEqual(["A", "B", "C", "D"]);
      expect(useChatStore.getState().activeResponse).toMatchObject({
        responseId: "resp_1",
        state: "streaming",
      });
      next.push(
        positioned("response.completed", { id: "resp_1", status: "completed", output: [] }, 6),
      );
      await settle();
      // Past the old reconnect follow-ups at 3, 8 and 20 s.
      await advanceWithHeartbeats(next, 25_000);
      const after = reads(id);
      expect(after.items - before.items).toBe(0);
      expect(after.slim - before.slim).toBe(1);
      expect(after.usage - before.usage).toBe(1);
      await stop();
    },
  );

  it("re-arms the age cap on the replacement and hands off again", async () => {
    const id = "conv_handoff_twice";
    const opens = routeStreams();
    const { stop } = await startViewed(id, opens);
    await reachAgeCap(opens[0]!.sink!);
    opens[1]!.sink!.push(ready(0));
    await settle();
    expect(opens[0]!.signal?.aborted).toBe(true);
    await reachAgeCap(opens[1]!.sink!);
    expect(opens).toHaveLength(3);
    opens[2]!.sink!.push(ready(0));
    await settle();
    expect(opens[1]!.signal?.aborted).toBe(true);
    expect(reads(id).items).toBe(0);
    await stop();
  });

  it("delivers a presence flip through the same handoff, then re-reports a flag that changed meanwhile", async () => {
    const id = "conv_handoff_presence";
    let hidden = false;
    const hiddenSpy = vi.spyOn(document, "hidden", "get").mockImplementation(() => hidden);
    const flip = async (nextHidden: boolean) => {
      hidden = nextHidden;
      document.dispatchEvent(new Event("visibilitychange"));
      await settle(1);
    };
    try {
      const opens = routeStreams();
      const { stop } = await startViewed(id, opens);
      await flip(true);
      await advanceWithHeartbeats(opens[0]!.sink!, PRESENCE_IDLE_AFTER_MS + 1_000);
      expect(opens.map((open) => open.idle)).toEqual([false, true]);
      // The tab is shown again before the idle replacement is ready.
      await flip(false);
      opens[1]!.sink!.push(ready(0));
      await settle();
      expect(opens[0]!.signal?.aborted).toBe(true);
      // The adopted stream reports idle while the tab is visible, so it hands off again.
      expect(opens.map((open) => open.idle)).toEqual([false, true, false]);
      opens[2]!.sink!.push(ready(0));
      await settle();
      expect(opens[1]!.signal?.aborted).toBe(true);
      expect(reads(id).items).toBe(0);
      await stop();
    } finally {
      hiddenSpy.mockRestore();
    }
  });

  it("waits for the old stream's in-flight replay before switching at its joining position", async () => {
    const id = "conv_handoff_replay";
    let hidden = true;
    const hiddenSpy = vi.spyOn(document, "hidden", "get").mockImplementation(() => hidden);
    const flip = async (nextHidden: boolean) => {
      hidden = nextHidden;
      document.dispatchEvent(new Event("visibilitychange"));
      await settle(1);
    };
    try {
      // Hidden long enough to report idle before the stream opens.
      await flip(true);
      await settle(PRESENCE_IDLE_AFTER_MS + 1_000);
      const opens = routeStreams();
      // Only the old stream's ready frame has arrived: its replay shares that position.
      const { stop } = await startViewed(id, opens);
      expect(opens[0]!.idle).toBe(true);
      // Shown at once, so the flip hands off before the replay arrives.
      await flip(false);
      await settle(3_500);
      expect(opens.map((open) => open.idle)).toEqual([true, false]);
      const replay = [
        positioned("response.created", { id: "resp_1", status: "in_progress", output: [] }, 0),
        delta("A", 0),
      ];
      const snapshot = sse("session.changed_files.invalidated", {
        session_id: id,
        environment_id: "default",
      });
      // The replacement joins at the same position, with no event between.
      for (const text of [ready(0), ...replay, snapshot]) opens[1]!.sink!.push(text);
      await settle();
      expect(opens[0]!.signal?.aborted).toBe(false);
      // The old stream's replay, then its snapshot, which completes the position: the switch.
      for (const text of [...replay, snapshot]) opens[0]!.sink!.push(text);
      await settle();
      expect(opens[0]!.signal?.aborted).toBe(true);
      opens[1]!.sink!.push(delta("B", 1));
      await settle(100);
      expect(markers()).toEqual(["A", "B"]);
      expect(useChatStore.getState().activeResponse).toMatchObject({
        responseId: "resp_1",
        state: "streaming",
      });
      expect(reads(id).items).toBe(0);
      await stop();
    } finally {
      hidden = false;
      document.dispatchEvent(new Event("visibilitychange"));
      hiddenSpy.mockRestore();
    }
  });

  it("keeps the old stream when the replacement is rate limited and retries after the window", async () => {
    const id = "conv_handoff_limited";
    const limited = routeStreams((index) => {
      if (index !== 1) return null;
      const response = mockResponse(
        { error: { code: "rate_limited" } },
        { ok: false, status: 429 },
      );
      response.headers.set("retry-after", "5");
      return response;
    });
    const { stop } = await startViewed(id, limited);
    await reachAgeCap(limited[0]!.sink!);
    expect(limited.map((open) => open.status)).toEqual([200, 429]);
    expect(limited[0]!.signal?.aborted).toBe(false);
    // No new stream until the window passes.
    await advanceWithHeartbeats(limited[0]!.sink!, 4_500);
    expect(limited).toHaveLength(2);
    await advanceWithHeartbeats(limited[0]!.sink!, 2_500);
    expect(limited).toHaveLength(3);
    limited[2]!.sink!.push(ready(0));
    await settle();
    expect(limited[0]!.signal?.aborted).toBe(true);
    expect(reads(id).items).toBe(0);
    await stop();
  });

  it("floors the retry after a refusal that opened only a short window", async () => {
    const id = "conv_handoff_floor";
    const opens = routeStreams((index) =>
      index === 1 ? mockResponse({}, { ok: false, status: 429 }) : null,
    );
    const { stop } = await startViewed(id, opens);
    await reachAgeCap(opens[0]!.sink!);
    expect(opens).toHaveLength(2);
    await advanceWithHeartbeats(opens[0]!.sink!, RATE_LIMIT_BASE_MS - 100);
    expect(opens).toHaveLength(2);
    await advanceWithHeartbeats(opens[0]!.sink!, 2_000);
    expect(opens).toHaveLength(3);
    await stop();
  });

  type Provoke = (opens: StreamOpen[]) => Promise<void>;
  const childSummary = (id: string, status: string) =>
    sse("session.child_session.updated", {
      conversation_id: id,
      child_session_id: "conv_child",
      child: { id: "conv_child", title: "Child", current_task_status: status },
    });
  // An open replacement that can't prove continuity: each case pushes its first frame,
  // then a summary, both before the proof gives up. One the old stream never caught up
  // with holds nothing it delivered; the others can't be compared with it.
  const behind: [string, Provoke] = [
    "the old stream never reaches the replacement's joining position",
    async (opens) => {
      opens[1]!.sink!.push(ready(7));
      opens[1]!.sink!.push(childSummary(opens[1]!.session, "from the replacement"));
      await settle(HANDOFF_CATCHUP_TIMEOUT_MS + 100);
    },
  ];
  const incomparable: [string, Provoke][] = [
    [
      "the replacement's first frame carries no position",
      async (opens) => {
        opens[1]!.sink!.push(sse("session.heartbeat", {}));
        opens[1]!.sink!.push(childSummary(opens[1]!.session, "from the replacement"));
        await settle();
      },
    ],
    [
      "the replacement joined another topic",
      async (opens) => {
        opens[1]!.sink!.push(ready(0, "other"));
        opens[1]!.sink!.push(childSummary(opens[1]!.session, "from the replacement"));
        await settle();
      },
    ],
  ];
  const unproven = [behind, ...incomparable];

  it.each([behind])(
    "reconnects on the replacement itself, from its first byte, with the full catch-up when %s",
    async (name, provoke) => {
      // Each case its own conversation and item, so nothing carries over between cases.
      const id = `conv_handoff_unproven_${name.replace(/\W+/g, "_")}`;
      const opens = routeStreams();
      const { stop } = await startViewed(id, opens);
      const before = reads(id);
      // Committed on the server, never delivered by the old stream: a gap only a catch-up fills.
      seedSession(id, [assistantMessage(`resp_${id}`, `Committed in the gap of ${id}`)]);
      await reachAgeCap(opens[0]!.sink!);
      await provoke(opens);
      expect(opens[0]!.signal?.aborted).toBe(true);
      await settle(200);
      // One stream for the recycle, the replacement: no second open, so the server sets
      // up one stream (and one connect snapshot), as a reopen would.
      expect(opens).toHaveLength(2);
      expect(opens[1]!.signal?.aborted).toBe(false);
      // Read from its first byte: the summary it sent before the proof gave up applied.
      expect(client.getQueryData(childSessionsQueryKey(id))).toEqual([
        expect.objectContaining({ id: "conv_child", current_task_status: "from the replacement" }),
      ]);
      // The ordinary reconnect catch-up recovered the missed item.
      expect(reads(id).items).toBeGreaterThan(before.items);
      expect(rendered(`Committed in the gap of ${id}`)).toBe(true);
      // And its status follow-ups run.
      const slim = reads(id).slim;
      await advanceWithHeartbeats(opens[1]!.sink!, 25_000);
      expect(reads(id).slim - slim).toBeGreaterThanOrEqual(3);
      expect(opens).toHaveLength(2);
      await stop();
    },
  );

  it("reopens on the new host with the full catch-up when the host moves after the replacement is carried", async () => {
    // Host routing exists only on a Databricks workspace.
    vi.stubEnv("VITE_DATABRICKS_WORKSPACE", "true");
    const id = "conv_handoff_carried_host_moved";
    let host = "host_a";
    setSessionHost(id, host);
    try {
      const opens = routeStreams();
      // Session reads report the current host, as the server does.
      const route = fetchMock.getMockImplementation()!;
      fetchMock.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
        const response = await route(input, init);
        if (!String(input).startsWith(`/v1/sessions/${id}?`)) return response;
        const body = (await response.json()) as object;
        return mockResponse({ ...body, host_id: host });
      });
      const { stop } = await startViewed(id, opens);
      const before = reads(id);
      seedSession(id, [assistantMessage(`resp_${id}`, `Committed in the gap of ${id}`)]);
      await reachAgeCap(opens[0]!.sink!);
      expect(opens.map((open) => open.sliceKey)).toEqual(["host_a", "host_a"]);
      // The session moves the moment the old stream is let go: after the replacement,
      // opened to host_a, is carried and before the reconnect loop takes it.
      opens[0]!.signal!.addEventListener(
        "abort",
        () => {
          host = "host_b";
          setSessionHost(id, host);
        },
        { once: true },
      );
      await behind[1](opens);
      expect(opens[0]!.signal?.aborted).toBe(true);
      // Past any reconnect stagger.
      await settle(6_000);
      // The carried stream to the old host is dropped for a fresh open to the new one.
      expect(opens.map((open) => open.sliceKey)).toEqual(["host_a", "host_a", "host_b"]);
      expect(opens.map((open) => open.signal?.aborted)).toEqual([true, true, false]);
      opens[2]!.sink!.push(ready(0));
      await settle(200);
      // Re-addressed, so the full catch-up runs.
      expect(reads(id).items).toBeGreaterThan(before.items);
      expect(rendered(`Committed in the gap of ${id}`)).toBe(true);
      await advanceWithHeartbeats(opens[2]!.sink!, 25_000);
      expect(opens).toHaveLength(3);
      await stop();
    } finally {
      setSessionHost(id, null);
      vi.unstubAllEnvs();
    }
  });

  it.each(unproven)(
    "reopens with the current presence when the tab is shown while a replacement fails to prove continuity: %s",
    async (name, provoke) => {
      const id = `conv_handoff_unproven_shown_${name.replace(/\W+/g, "_")}`;
      let hidden = false;
      const hiddenSpy = vi.spyOn(document, "hidden", "get").mockImplementation(() => hidden);
      const flip = async (nextHidden: boolean) => {
        hidden = nextHidden;
        document.dispatchEvent(new Event("visibilitychange"));
        await settle(1);
      };
      try {
        const opens = routeStreams();
        const { stop } = await startViewed(id, opens);
        // Hidden long enough to go idle: the flip hands off to an idle replacement.
        await flip(true);
        await advanceWithHeartbeats(opens[0]!.sink!, PRESENCE_IDLE_AFTER_MS + 1_000);
        expect(opens.map((open) => open.idle)).toEqual([false, true]);
        // Shown again while that replacement can't prove continuity.
        await flip(false);
        await provoke(opens);
        // Past any reconnect stagger, as for the fallbacks below.
        await settle(6_000);
        // The idle replacement is dropped for a stream that reports the tab visible.
        expect(opens.map((open) => open.idle)).toEqual([false, true, false]);
        expect(opens.map((open) => open.signal?.aborted)).toEqual([true, true, false]);
        opens[2]!.sink!.push(ready(0));
        await advanceWithHeartbeats(opens[2]!.sink!, 25_000);
        expect(opens).toHaveLength(3);
        await stop();
      } finally {
        hiddenSpy.mockRestore();
      }
    },
  );

  // A replacement that never answers, or can't be compared: reopen, as before the handoff existed.
  const dead: [string, Provoke, ((index: number) => Response | null) | undefined][] = [
    ...incomparable.map(([name, provoke]): [string, Provoke, undefined] => [
      name,
      provoke,
      undefined,
    ]),
    [
      "the replacement sends nothing",
      async () => {
        await settle(HANDOFF_READY_TIMEOUT_MS + 100);
      },
      undefined,
    ],
    [
      "the replacement fails to open",
      async () => {
        await settle();
      },
      (index) => (index === 1 ? mockResponse({}, { ok: false, status: 503 }) : null),
    ],
  ];

  it.each(dead)("reopens with the full catch-up when %s", async (name, provoke, answer) => {
    const id = `conv_handoff_fallback_${name.replace(/\W+/g, "_")}`;
    const opens = routeStreams(answer);
    const { stop } = await startViewed(id, opens);
    const before = reads(id);
    // Committed on the server, never delivered by the old stream: a gap only a catch-up fills.
    seedSession(id, [assistantMessage(`resp_${id}`, `Committed in the gap of ${id}`)]);
    await reachAgeCap(opens[0]!.sink!);
    await provoke(opens);
    expect(opens[0]!.signal?.aborted).toBe(true);
    // The reconnect opens a stream of its own and backfills the gap.
    await settle(6_000);
    expect(opens).toHaveLength(3);
    expect(opens[1]!.signal?.aborted).toBe(true);
    const reconnect = opens.at(-1)!;
    expect(reconnect.sink).not.toBeNull();
    reconnect.sink!.push(sse("session.heartbeat", {}));
    await settle(200);
    expect(reads(id).items).toBeGreaterThan(before.items);
    expect(rendered(`Committed in the gap of ${id}`)).toBe(true);
    await stop();
  });

  it("cancels the replacement's unread copy as soon as the handoff is proven", async () => {
    const tee = ReadableStream.prototype.tee;
    const spares: ReadableStream<Uint8Array>[] = [];
    const teeSpy = vi.spyOn(ReadableStream.prototype, "tee").mockImplementation(function (
      this: ReadableStream<Uint8Array>,
    ) {
      const branches = tee.call(this) as [ReadableStream<Uint8Array>, ReadableStream<Uint8Array>];
      spares.push(branches[1]);
      return branches;
    });
    try {
      const id = "conv_handoff_spare";
      const opens = routeStreams();
      const { stop } = await startViewed(id, opens);
      await reachAgeCap(opens[0]!.sink!);
      expect(spares).toHaveLength(1);
      const cancel = vi.spyOn(spares[0]!, "cancel");
      opens[1]!.sink!.push(ready(0));
      await settle();
      expect(opens[0]!.signal?.aborted).toBe(true);
      expect(cancel).toHaveBeenCalledTimes(1);
      await stop();
    } finally {
      teeSpy.mockRestore();
    }
  });

  it("keeps a queued handoff's old stream when another conversation's replacement opens a rate-limit window", async () => {
    const random = vi.spyOn(Math, "random").mockReturnValue(0.5);
    const viewed = "conv_handoff_window_a";
    const warm = "conv_handoff_window_b";
    const controllerA = new AbortController();
    const controllerB = new AbortController();
    const loops: Promise<void>[] = [];
    try {
      const opens = routeStreams();
      const routed = fetchMock.getMockImplementation()!;
      // The viewed conversation's replacement (the third stream open) stays unanswered until
      // the warm conversation's handoff has queued behind it, then is refused with 429.
      let refuse = (): void => {};
      let streamOpens = 0;
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        if (!/\/stream(\?idle=true)?$/.test(url) || ++streamOpens !== 3) return routed(input, init);
        opens.push({
          session: viewed,
          sink: null,
          idle: false,
          signal: init?.signal ?? undefined,
          status: 429,
          sliceKey: new Headers(init?.headers).get(SLICE_KEY),
        });
        return new Promise<Response>((resolve) => {
          refuse = () => {
            const response = mockResponse(
              { error: { code: "rate_limited" } },
              { ok: false, status: 429 },
            );
            response.headers.set("retry-after", "10");
            resolve(response);
          };
        });
      });
      seedSession(viewed, []);
      seedSession(warm, []);
      useChatStore.setState({ conversationId: viewed });
      conversationRegistry.acquire(warm);
      loops.push(startStreamPump(viewed, controllerA, setState, getState));
      loops.push(startStreamPump(warm, controllerB, setState, getState));
      await settle(1);
      opens[0]!.sink!.push(ready(0));
      opens[1]!.sink!.push(ready(0));
      await settle();
      const sinks = [opens[0]!.sink!, opens[1]!.sink!];
      // Both reach the age cap together; the warm one is staggered, then queues behind the
      // viewed one while its replacement is still unanswered. Then the server refuses it.
      await advanceWithHeartbeatsAll(sinks, SSE_MAX_STREAM_AGE_MS + 3_000);
      refuse();
      await settle();
      expect(opens.map((open) => [open.session, open.status])).toEqual([
        [viewed, 200],
        [warm, 200],
        [viewed, 429],
      ]);
      // The warm conversation opened nothing inside the window and kept its stream.
      expect(opens[1]!.signal?.aborted).toBe(false);
      await advanceWithHeartbeatsAll(sinks, 5_000);
      expect(opens).toHaveLength(3);
      // Once the window passes, both try again: the viewed one first, then the warm one,
      // queued behind it until its handoff completes.
      await advanceWithHeartbeatsAll(sinks, 10_000);
      expect(opens.slice(3).map((open) => open.session)).toEqual([viewed]);
      opens[3]!.sink!.push(ready(0));
      await advanceWithHeartbeatsAll([opens[3]!.sink!, opens[1]!.sink!], 3_000);
      expect(opens[0]!.signal?.aborted).toBe(true);
      expect(opens.slice(4).map((open) => open.session)).toEqual([warm]);
    } finally {
      random.mockRestore();
      controllerA.abort();
      controllerB.abort();
      await settle(20);
      await Promise.all(loops);
    }
  });

  it("reopens instead of overlapping when no stream slot is free", async () => {
    setStreamSlotManagerForTest(makeFakeSlotManager({ capacity: 0 }));
    const id = "conv_handoff_no_slot";
    const opens = routeStreams();
    const { stop } = await startViewed(id, opens);
    await reachAgeCap(opens[0]!.sink!);
    expect(opens[0]!.signal?.aborted).toBe(true);
    // Only the reconnect's open; the handoff never opened a replacement.
    await settle(6_000);
    expect(opens).toHaveLength(2);
    expect(opens[1]!.signal?.aborted).toBe(false);
    await stop();
  });

  it("reopens instead of waiting when the handoff queue stays busy past its deadline", async () => {
    const id = "conv_handoff_queue_deadline";
    const opens = routeStreams();
    const { stop } = await startViewed(id, opens);
    const before = reads(id);
    let release = (): void => {};
    occupyHandoffQueueForTest(
      new Promise<void>((resolve) => {
        release = resolve;
      }),
    );
    try {
      await reachAgeCap(opens[0]!.sink!);
      // Queued behind the busy turn: no replacement yet, and the old stream keeps delivering.
      expect(opens).toHaveLength(1);
      expect(opens[0]!.signal?.aborted).toBe(false);
      await advanceWithHeartbeats(opens[0]!.sink!, HANDOFF_QUEUE_DEADLINE_MS + 100);
      expect(opens[0]!.signal?.aborted).toBe(true);
      // The reconnect opens a stream of its own and backfills the gap.
      await settle(6_000);
      expect(opens).toHaveLength(2);
      opens[1]!.sink!.push(sse("session.heartbeat", {}));
      await settle(200);
      expect(reads(id).items).toBeGreaterThan(before.items);
      // The queued turn, when it comes, opens nothing.
      release();
      await settle(100);
      expect(opens).toHaveLength(2);
      await stop();
    } finally {
      // Never leave the page-wide queue held for later tests.
      release();
    }
  });

  it("opens no replacement once the old stream has ended", async () => {
    const id = "conv_handoff_ended";
    const opens = routeStreams();
    // A background stream: its handoff waits out the reconnect stagger first.
    seedSession(id, []);
    useChatStore.setState({ conversationId: "conv_elsewhere" });
    const controller = new AbortController();
    conversationRegistry.acquire(id);
    const loop = startStreamPump(id, controller, setState, getState);
    await settle(1);
    opens[0]!.sink!.push(ready(0));
    await settle();
    await advanceWithHeartbeats(opens[0]!.sink!, SSE_MAX_STREAM_AGE_MS - 1_000);
    const random = vi.spyOn(Math, "random").mockReturnValue(0.99);
    try {
      await settle(1_000);
      expect(opens).toHaveLength(1);
      // The stream drops while the handoff is staggered.
      opens[0]!.sink!.error(new Error("dropped"));
      await settle(10_000);
      // Exactly one new stream: the reconnect's.
      expect(opens).toHaveLength(2);
      expect(opens[1]!.signal?.aborted).toBe(false);
    } finally {
      random.mockRestore();
    }
    controller.abort();
    await settle(20);
    await loop;
  });

  it("applies a child-session summary both connections carried as if once", async () => {
    const id = "conv_handoff_child";
    const opens = routeStreams();
    const { stop } = await startViewed(id, opens);
    const summary = (status: string) =>
      sse("session.child_session.updated", {
        conversation_id: id,
        child_session_id: "conv_child",
        child: { id: "conv_child", title: "Child", current_task_status: status },
      });
    await reachAgeCap(opens[0]!.sink!);
    // A summary published while both connections are subscribed reaches both, with no
    // position, so the splice passes the replacement's copy too.
    opens[0]!.sink!.push(summary("running"));
    await settle();
    const once = structuredClone(client.getQueryData(childSessionsQueryKey(id)));
    opens[1]!.sink!.push(ready(0));
    await settle();
    expect(opens[0]!.signal?.aborted).toBe(true);
    opens[1]!.sink!.push(summary("running"));
    await settle();
    expect(client.getQueryData(childSessionsQueryKey(id))).toEqual(once);
    expect(once).toHaveLength(1);
    await stop();
  });

  // The replacement joins at 3, and its connect snapshot shows the terminals and viewers as
  // of 3. Event 4 then changes one of them; the snapshot reaches the pump after event 4's
  // copy on the old stream unless the switch happens right at 3.
  const terminal = (session: string, name: string) => ({
    id: `terminal_${name}`,
    type: "terminal",
    name,
    session_id: session,
    metadata: { terminal_name: name, session_key: name, running: true },
  });
  const viewers = (session: string, users: string[]) => ({
    conversation_id: session,
    viewers: users.map((user) => ({ user_id: user, idle: false })),
  });
  const throughJoin = (session: string) => [
    positioned("session.resource.created", { resource: terminal(session, "gone") }, 1),
    positioned("session.resource.created", { resource: terminal(session, "kept") }, 2),
    positioned("session.presence", viewers(session, ["alice", "bob"]), 3),
  ];
  type Change = (session: string) => string;
  const joinedAtThree = (session: string, change: Change) => [
    ready(3),
    sse("session.resource.created", { resource: terminal(session, "gone") }),
    sse("session.resource.created", { resource: terminal(session, "kept") }),
    sse("session.changed_files.invalidated", { session_id: session, environment_id: "default" }),
    sse("session.presence", viewers(session, ["alice", "bob"])),
    change(session),
  ];
  interface Seen {
    terminals: TerminalInfo[] | undefined;
    viewers: unknown;
    changedFilesStale: boolean | undefined;
  }
  const changedFilesKey = (id: string) => ["workspace-changed-files", id];
  const seen = (id: string): Seen =>
    structuredClone({
      terminals: client.getQueryData<TerminalInfo[]>(terminalsQueryKey(id)),
      viewers: useChatStore.getState().viewers,
      changedFilesStale: client.getQueryState(changedFilesKey(id))?.isInvalidated,
    });
  const names = ({ terminals, viewers: present }: Seen) => ({
    terminals: (terminals ?? []).map((info) => info.name),
    viewers: (present as { userId: string }[]).map((viewer) => viewer.userId),
  });
  const changes: [string, Change, ReturnType<typeof names>][] = [
    [
      "a terminal deleted",
      (session) =>
        positioned(
          "session.resource.deleted",
          { resource_id: "terminal_gone", resource_type: "terminal", session_id: session },
          4,
        ),
      { terminals: ["kept"], viewers: ["alice", "bob"] },
    ],
    [
      "the viewers changing",
      (session) => positioned("session.presence", viewers(session, ["alice"]), 4),
      { terminals: ["gone", "kept"], viewers: ["alice"] },
    ],
  ];

  it.each(changes)(
    "switches past the replacement's joining position when the old stream delivers %s there first, ending as a fresh reopen does",
    async (name, change, expected) => {
      const slug = name.replace(/\W+/g, "_");
      // A fresh reopen: the old stream ends after event 4, and the reconnect's stream
      // sends what the replacement does, its changed-files prompt included.
      const reopenId = `conv_handoff_reopen_${slug}`;
      const reopenOpens = routeStreams();
      const reopen = await startViewed(reopenId, reopenOpens);
      for (const text of [...throughJoin(reopenId), change(reopenId)]) {
        reopenOpens[0]!.sink!.push(text);
      }
      await settle();
      reopenOpens[0]!.sink!.error(new Error("dropped"));
      await settle(6_000);
      expect(reopenOpens).toHaveLength(2);
      // Fresh, so only what follows can mark it stale.
      client.setQueryData(changedFilesKey(reopenId), []);
      for (const text of joinedAtThree(reopenId, change)) reopenOpens[1]!.sink!.push(text);
      await settle(1_000);
      const reopened = seen(reopenId);
      expect(names(reopened)).toEqual(expected);
      expect(reopened.changedFilesStale).toBe(true);
      await reopen.stop();

      const id = `conv_handoff_past_${slug}`;
      const opens = routeStreams();
      const { stop } = await startViewed(id, opens);
      for (const text of throughJoin(id)) opens[0]!.sink!.push(text);
      await settle();
      const before = reads(id);
      await reachAgeCap(opens[0]!.sink!);
      // Event 4 reaches the client on the old stream before the replacement's first frame.
      opens[0]!.sink!.push(change(id));
      await settle();
      client.setQueryData(changedFilesKey(id), []);
      for (const text of joinedAtThree(id, change)) opens[1]!.sink!.push(text);
      await settle(1_000);
      // Switched where the old stream stood, dropping the replacement's frames through
      // event 4, its connect snapshot included: no catch-up.
      expect(opens).toHaveLength(2);
      expect(opens.map((open) => open.signal?.aborted)).toEqual([true, false]);
      expect(reads(id).items).toBe(before.items);
      expect(seen(id)).toEqual(reopened);
      await stop();
    },
  );

  it.each(changes)(
    "switches right at the replacement's joining position when %s follows it on the old stream",
    async (name, change, expected) => {
      const id = `conv_handoff_at_join_${name.replace(/\W+/g, "_")}`;
      const opens = routeStreams();
      const { stop } = await startViewed(id, opens);
      const [first, second, atJoin] = throughJoin(id);
      opens[0]!.sink!.push(first!);
      opens[0]!.sink!.push(second!);
      await settle();
      const before = reads(id);
      await reachAgeCap(opens[0]!.sink!);
      // The replacement sends everything before the old stream reaches 3.
      for (const text of joinedAtThree(id, change)) opens[1]!.sink!.push(text);
      await settle();
      expect(opens[0]!.signal?.aborted).toBe(false);
      // Then the old stream delivers 3 and 4 in one chunk: the switch comes between them.
      opens[0]!.sink!.push(atJoin! + change(id));
      await settle(200);
      expect(opens).toHaveLength(2);
      expect(opens.map((open) => open.signal?.aborted)).toEqual([true, false]);
      expect(reads(id).items).toBe(before.items);
      expect(names(seen(id))).toEqual(expected);
      await stop();
    },
  );

  it("applies a receipt the old stream delivered past the joining position once, keeping the next pending message", async () => {
    const id = "conv_handoff_receipt";
    const opens = routeStreams();
    const { stop } = await startViewed(id, opens);
    await advanceWithHeartbeats(opens[0]!.sink!, SSE_MAX_STREAM_AGE_MS - 1_000);
    const text = (body: string) => [{ type: "input_text" as const, text: body }];
    useChatStore.setState({
      pendingUserMessages: [
        { tempId: "temp_a", pendingId: "pending_a", content: text("first"), posted: true },
        { tempId: "temp_b", pendingId: "pending_b", content: text("second"), posted: true },
      ],
    });
    const pending = () => useChatStore.getState().pendingUserMessages.map((p) => p.tempId);
    // The age cap: the replacement opens, joining at 0.
    await settle(1_000);
    expect(opens).toHaveLength(2);
    const receipt = positioned(
      "session.input.consumed",
      {
        data: {
          item_id: "msg_a",
          type: "message",
          data: { role: "user", content: text("first") },
          cleared_pending_id: "pending_a",
        },
      },
      1,
    );
    // A's receipt reaches the client on the old stream before the replacement's first frame.
    opens[0]!.sink!.push(receipt);
    await settle();
    expect(pending()).toEqual(["temp_b"]);
    const snapshot = sse("session.changed_files.invalidated", {
      session_id: id,
      environment_id: "default",
    });
    for (const frame of [ready(0), snapshot, receipt]) opens[1]!.sink!.push(frame);
    await settle(200);
    // Switched past the joining position: the replacement's copy of the receipt was dropped,
    // so it can't clear B as if B were next in line.
    expect(opens.map((open) => open.signal?.aborted)).toEqual([true, false]);
    expect(pending()).toEqual(["temp_b"]);
    await stop();
  });

  // A role restart moves a conversation's work to a fork. The source's stream stays open:
  // `session.superseded` is one positioned, live-only event telling the viewer to follow, and
  // no reconnect restates it. A handoff must deliver it exactly once, as any event, and the
  // stream must neither reopen nor catch up for it.
  const FORK = "conv_role_fork";
  const roleRestart = (id: string, seq: number) =>
    positioned(
      "session.superseded",
      { conversation_id: id, target_conversation_id: FORK, reason: "role_restart" },
      seq,
    );
  const laterEvent = (seq: number) =>
    positioned("response.created", { id: "resp_after", status: "in_progress", output: [] }, seq);
  const pendingInput = (tempId: string) => ({
    tempId,
    pendingId: `pending_${tempId}`,
    content: [{ type: "input_text" as const, text: tempId }],
    posted: true,
  });
  const pendingIds = () => useChatStore.getState().pendingUserMessages.map((p) => p.tempId);

  /** A viewed stream at its age cap with an input just sent; the replacement has opened. */
  async function roleRestartAtAgeCap(id: string) {
    const slots = makeFakeSlotManager();
    setStreamSlotManagerForTest(slots);
    const opens = routeStreams();
    const { stop } = await startViewed(id, opens);
    await advanceWithHeartbeats(opens[0]!.sink!, SSE_MAX_STREAM_AGE_MS - 1_000);
    // Sent just before the age cap: the status reconcile, each minute, reopens a stream
    // whose posted input it finds unanswered, and these checks end before its next run.
    useChatStore.setState({ pendingUserMessages: [pendingInput("typed")] });
    // The age cap: the replacement opens.
    await settle(1_000);
    expect(opens).toHaveLength(2);
    // The overlap's slot.
    expect(slots.heldByTab()).toBe(1);
    return { opens, slots, stop, before: reads(id) };
  }

  /**
   * The restart applied: check it, then take the redirect as the page does and queue a later
   * input, so applying it again would show.
   */
  function followedOnce(): void {
    expect(useChatStore.getState().redirectToConversationId).toBe(FORK);
    expect(pendingIds()).toEqual([]);
    useChatStore.setState({
      redirectToConversationId: null,
      pendingUserMessages: [pendingInput("later")],
    });
  }

  function notAppliedAgain(): void {
    expect(useChatStore.getState().redirectToConversationId).toBeNull();
    expect(pendingIds()).toEqual(["later"]);
  }

  /** Advance `ms`, keeping each connection that is still open alive. */
  async function advanceOpen(opens: StreamOpen[], ms: number): Promise<void> {
    for (let elapsed = 0; elapsed < ms; elapsed += 15_000) {
      for (const open of opens) {
        if (open.sink && !open.signal?.aborted) open.sink.push(sse("session.heartbeat", {}));
      }
      // eslint-disable-next-line no-await-in-loop
      await vi.advanceTimersByTimeAsync(Math.min(15_000, ms - elapsed));
    }
  }

  it("follows a role restart once when the old stream delivers it past the replacement's joining position", async () => {
    const id = "conv_handoff_role_restart_past";
    const { opens, slots, stop, before } = await roleRestartAtAgeCap(id);
    // Published once the replacement had joined at 0, so both connections carry it at 1;
    // the old stream delivers it first.
    opens[0]!.sink!.push(roleRestart(id, 1));
    await settle();
    followedOnce();
    expect(opens.map((open) => open.signal?.aborted)).toEqual([false, false]);
    const snapshot = sse("session.changed_files.invalidated", {
      session_id: id,
      environment_id: "default",
    });
    for (const frame of [ready(0), snapshot, roleRestart(id, 1), laterEvent(2)]) {
      opens[1]!.sink!.push(frame);
    }
    await settle(200);
    // Switched past the joining position: the replacement's copy was dropped, and its next
    // event applied.
    expect(opens.map((open) => open.signal?.aborted)).toEqual([true, false]);
    notAppliedAgain();
    expect(useChatStore.getState().activeResponse?.responseId).toBe("resp_after");
    await advanceOpen(opens, 20_000);
    expect(opens).toHaveLength(2);
    expect(reads(id).items - before.items).toBe(0);
    expect(slots.heldByTab()).toBe(0);
    await stop();
  });

  it("follows a role restart once when it reaches the replacement right after the switch", async () => {
    const id = "conv_handoff_role_restart_after";
    const { opens, slots, stop, before } = await roleRestartAtAgeCap(id);
    // The old stream stands at the replacement's joining position, so it switches at once.
    opens[1]!.sink!.push(ready(0));
    opens[1]!.sink!.push(
      sse("session.changed_files.invalidated", { session_id: id, environment_id: "default" }),
    );
    await settle();
    expect(opens.map((open) => open.signal?.aborted)).toEqual([true, false]);
    opens[1]!.sink!.push(roleRestart(id, 1));
    await settle();
    followedOnce();
    // The stream stays open: no reopen and no catch-up.
    await advanceOpen(opens, 20_000);
    expect(opens).toHaveLength(2);
    expect(opens.map((open) => open.signal?.aborted)).toEqual([true, false]);
    expect(reads(id).items - before.items).toBe(0);
    opens[1]!.sink!.push(laterEvent(2));
    await settle();
    notAppliedAgain();
    expect(useChatStore.getState().activeResponse?.responseId).toBe("resp_after");
    expect(slots.heldByTab()).toBe(0);
    await stop();
  });

  const teardowns: [string, boolean][] = [
    ["with the replacement's copy of it still unread", true],
    ["before the replacement sends anything", false],
  ];

  it.each(teardowns)(
    "follows a role restart once and leaves nothing behind when the stream closes mid-handoff %s",
    async (_name, unread) => {
      const id = `conv_handoff_role_restart_close_${unread ? "unread" : "silent"}`;
      const { opens, slots, stop, before } = await roleRestartAtAgeCap(id);
      opens[0]!.sink!.push(roleRestart(id, 1));
      await settle();
      followedOnce();
      expect(opens.map((open) => open.signal?.aborted)).toEqual([false, false]);
      // The conversation's binding closes while the replacement is unproven, its bytes perhaps
      // already on the way.
      if (unread) {
        for (const frame of [ready(0), roleRestart(id, 1)]) opens[1]!.sink!.push(frame);
      }
      await stop();
      await settle();
      expect(opens.map((open) => open.signal?.aborted)).toEqual([true, true]);
      expect(slots.heldByTab()).toBe(0);
      // Past every handoff deadline, nothing reopens, catches up or applies the restart again.
      await settle(HANDOFF_READY_TIMEOUT_MS + HANDOFF_CATCHUP_TIMEOUT_MS + 25_000);
      expect(opens).toHaveLength(2);
      expect(reads(id).items - before.items).toBe(0);
      notAppliedAgain();
    },
  );

  // A stop waits for its Interrupt to land, tied to the binding's controller, which a
  // handoff keeps; a stream that drops can't confirm it.
  const UNCONFIRMED_STOP =
    "Couldn't confirm the stop reached the agent. If it's still working, press Interrupt again.";

  /** A viewed turn streaming at its age cap, with a stop whose Interrupt is unanswered. */
  async function stopPendingAtAgeCap(id: string) {
    const opens = routeStreams();
    const routed = fetchMock.getMockImplementation()!;
    const interrupts: { signal: AbortSignal | undefined; answer: (response: Response) => void }[] =
      [];
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (!url.endsWith(`/v1/sessions/${id}/events`) || !String(init?.body).includes('"interrupt"'))
        return routed(input, init);
      return new Promise<Response>((resolve) => {
        interrupts.push({ signal: init?.signal ?? undefined, answer: resolve });
      });
    });
    const noticed = vi.spyOn(toast, "info");
    const { controller, stop } = await startViewed(id, opens);
    await advanceWithHeartbeats(opens[0]!.sink!, SSE_MAX_STREAM_AGE_MS - 1_000);
    opens[0]!.sink!.push(
      positioned("response.created", { id: "resp_1", status: "in_progress", output: [] }, 1),
    );
    opens[0]!.sink!.push(
      positioned(
        "session.status",
        { conversation_id: id, status: "running", response_id: "resp_1" },
        2,
      ),
    );
    await settle();
    useChatStore.getState().stop();
    await settle();
    expect(interrupts).toHaveLength(1);
    expect(useChatStore.getState().stopRequested).toBe(true);
    // The age cap: the handoff opens the replacement.
    await settle(1_000);
    expect(opens).toHaveLength(2);
    return { opens, interrupts, noticed, stop, controller };
  }

  type EndStop = (id: string, opens: StreamOpen[], answer: (response: Response) => void) => void;
  const stopEnds: [string, EndStop][] = [
    [
      "a turn-ending event on the replacement",
      (id, opens) =>
        opens[1]!.sink!.push(
          positioned(
            "session.status",
            { conversation_id: id, status: "idle", response_id: "resp_1" },
            3,
          ),
        ),
    ],
    ["the Interrupt's 2xx", (_id, _opens, answer) => answer(mockResponse({ queued: false }))],
  ];

  it.each(stopEnds)(
    "keeps a stop pending through a proven handoff, with no notice, until %s settles it",
    async (name, end) => {
      const id = `conv_handoff_stop_${name.replace(/\W+/g, "_")}`;
      const { opens, interrupts, noticed, stop, controller } = await stopPendingAtAgeCap(id);
      try {
        // The replacement joined where the old stream stands: proven.
        opens[1]!.sink!.push(ready(2));
        await settle();
        expect(opens.map((open) => open.signal?.aborted)).toEqual([true, false]);
        // The binding keeps its controller, the one the stop was pressed on.
        expect(useChatStore.getState().abortController).toBe(controller);
        expect(useChatStore.getState().stopRequested).toBe(true);
        expect(interrupts[0]!.signal?.aborted).toBe(false);
        end(id, opens, interrupts[0]!.answer);
        await settle();
        expect(useChatStore.getState()).toMatchObject({
          stopRequested: false,
          sessionStatus: "idle",
        });
        expect(noticed).not.toHaveBeenCalledWith(UNCONFIRMED_STOP);
        await stop();
      } finally {
        noticed.mockRestore();
      }
    },
  );

  const stopLost: [string, Provoke, boolean[]][] = [
    [
      "is carried into the reconnect",
      async (opens) => {
        opens[1]!.sink!.push(ready(7));
        await settle(HANDOFF_CATCHUP_TIMEOUT_MS + 100);
      },
      [true, false],
    ],
    [
      "reopens",
      async (opens) => {
        opens[1]!.sink!.push(ready(0, "other"));
        await settle(6_000);
      },
      [true, true, false],
    ],
  ];

  it.each(stopLost)(
    "drops a pending stop, saying so, when a replacement that can't prove continuity %s, as a reconnect does",
    async (name, provoke, aborted) => {
      const id = `conv_handoff_stop_${name.replace(/\W+/g, "_")}`;
      const { opens, interrupts, noticed, stop, controller } = await stopPendingAtAgeCap(id);
      try {
        await provoke(opens);
        expect(opens.map((open) => open.signal?.aborted)).toEqual(aborted);
        // The binding keeps its controller, the one the stop was pressed on.
        expect(useChatStore.getState().abortController).toBe(controller);
        expect(useChatStore.getState().stopRequested).toBe(false);
        expect(interrupts[0]!.signal?.aborted).toBe(true);
        expect(noticed).toHaveBeenCalledWith(UNCONFIRMED_STOP);
        await stop();
      } finally {
        noticed.mockRestore();
      }
    },
  );

  it("leaves one stream and one slot when a lift recovery rebinds during a deferred recycle", async () => {
    const slots = makeFakeSlotManager();
    setStreamSlotManagerForTest(slots);
    const id = "conv_handoff_lift";
    seedSession(id, []);
    const opens = routeStreams((index) => {
      if (index !== 1) return null;
      const response = mockResponse(
        { error: { code: "rate_limited" } },
        { ok: false, status: 429 },
      );
      response.headers.set("retry-after", "5");
      return response;
    });
    await useChatStore.getState().switchTo(id);
    await settle(1);
    opens[0]!.sink!.push(ready(0));
    await settle();
    expect(slots.heldByTab()).toBe(1);
    await reachAgeCap(opens[0]!.sink!);
    expect(opens.map((open) => open.status)).toEqual([200, 429]);
    expect(slots.heldByTab()).toBe(1);

    // The limit's lift recovery reloads the conversation before the deferred recycle fires.
    conversationRegistry.peek(id)!.setState({ conversationLoadError: new Error("rate limited") });
    await retryConversationLoad(id);
    await settle(1);
    expect(opens[0]!.signal?.aborted).toBe(true);
    const rebound = opens.at(-1)!;
    rebound.sink!.push(ready(0));
    await settle();
    const opensAtLift = opens.length;
    // The window passes: no burst, no second stream.
    await advanceWithHeartbeats(rebound.sink!, 10_000);
    expect(opens).toHaveLength(opensAtLift);
    expect(opens.filter((open) => open.sink && !open.signal?.aborted)).toHaveLength(1);
    expect(slots.heldByTab()).toBe(1);
    useChatStore.getState().abortController?.abort();
    await settle(20);
  });
});
