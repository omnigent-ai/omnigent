import type * as IdentityModule from "@/lib/identity";

import { childSessionsQueryKey } from "@/hooks/useChildSessions";
import { PRESENCE_IDLE_AFTER_MS } from "@/lib/presenceIdle";
import { RATE_LIMIT_BASE_MS, resetRateLimitWindowForTests } from "@/lib/throttleWindow";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  HANDOFF_CATCHUP_TIMEOUT_MS,
  HANDOFF_READY_TIMEOUT_MS,
  SSE_MAX_STREAM_AGE_MS,
  retryConversationLoad,
  startStreamPump,
  useChatStore,
} from "./chatStore";
import { conversationRegistry } from "./conversationRegistry";
import {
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
  sink: StreamSink | null;
  idle: boolean;
  signal: AbortSignal | undefined;
  status: number;
}

/**
 * Route stream opens to sinks the test pushes frames into. Aborting an open errors its
 * body, as a real fetch does. `answer` can replace the Nth open's response (e.g. a 429).
 */
function routeStreams(answer?: (index: number) => Response | null): StreamOpen[] {
  const opens: StreamOpen[] = [];
  fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input.toString();
    const match = /\/v1\/sessions\/[^/?]+\/stream(\?idle=true)?$/.exec(url);
    if (match) {
      const idle = match[1] !== undefined;
      const override = answer?.(opens.length);
      if (override) {
        opens.push({
          sink: null,
          idle,
          signal: init?.signal ?? undefined,
          status: override.status,
        });
        return override;
      }
      const sink = pushableStream();
      init?.signal?.addEventListener("abort", () => sink.error(abortError()));
      opens.push({ sink, idle, signal: init?.signal ?? undefined, status: 200 });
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
  it("hands an aged stream to its replacement with nothing missed or repeated", async () => {
    const id = "conv_handoff";
    const opens = routeStreams();
    const { stop } = await startViewed(id, opens);
    const old = opens[0]!.sink!;
    // One text chunk per delta; the markers make repeats and gaps visible.
    const delta = (marker: string, seq: number) =>
      positioned("response.output_text.delta", { delta: `${marker.repeat(34)} ` }, seq);
    const markers = () =>
      useChatStore
        .getState()
        .blocks.flatMap((block) => (block.type === "text_chunk" ? [block.text.trim()[0]] : []));

    await reachAgeCap(old);
    expect(opens).toHaveLength(2);
    expect(opens[0]!.signal?.aborted).toBe(false);
    const before = reads(id);
    // A turn starts streaming on the old connection while the replacement opens.
    old.push(
      positioned("response.created", { id: "resp_1", status: "in_progress", output: [] }, 1),
    );
    old.push(delta("A", 2));
    await settle();

    // The replacement joined at 2: its in-flight replay restates the turn so far.
    const next = opens[1]!.sink!;
    next.push(ready(2));
    next.push(
      positioned("response.created", { id: "resp_1", status: "in_progress", output: [] }, 2),
    );
    next.push(delta("A", 2));
    next.push(
      sse("session.changed_files.invalidated", { session_id: id, environment_id: "default" }),
    );
    // Both connections carry the next event; the old one delivers it first.
    old.push(delta("B", 3));
    next.push(delta("B", 3));
    next.push(delta("C", 4));
    next.push(delta("D", 5));
    await settle(100);

    expect(opens[0]!.signal?.aborted).toBe(true);
    expect(opens[1]!.signal?.aborted).toBe(false);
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
  });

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
    vi.spyOn(document, "hidden", "get").mockImplementation(() => hidden);
    const flip = async (nextHidden: boolean) => {
      hidden = nextHidden;
      document.dispatchEvent(new Event("visibilitychange"));
      await settle(1);
    };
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

  type Fallback = (opens: StreamOpen[]) => Promise<void>;
  const fallbacks: [string, Fallback, ((index: number) => Response | null) | undefined][] = [
    [
      "the replacement's first frame carries no position",
      async (opens) => {
        opens[1]!.sink!.push(sse("session.heartbeat", {}));
        await settle();
      },
      undefined,
    ],
    [
      "the replacement joined another topic",
      async (opens) => {
        opens[1]!.sink!.push(ready(0, "other"));
        await settle();
      },
      undefined,
    ],
    [
      "the old stream never reaches the replacement's joining position",
      async (opens) => {
        opens[1]!.sink!.push(ready(7));
        await settle(HANDOFF_CATCHUP_TIMEOUT_MS + 100);
      },
      undefined,
    ],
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

  it.each(fallbacks)("reopens with the full catch-up when %s", async (_name, provoke, answer) => {
    const id = "conv_handoff_fallback";
    const opens = routeStreams(answer);
    const { stop } = await startViewed(id, opens);
    const before = reads(id);
    await reachAgeCap(opens[0]!.sink!);
    await provoke(opens);
    expect(opens[0]!.signal?.aborted).toBe(true);
    // The reconnect opens a stream of its own and backfills the gap.
    await settle(6_000);
    const reconnect = opens.at(-1)!;
    expect(reconnect.sink).not.toBeNull();
    reconnect.sink!.push(sse("session.heartbeat", {}));
    await settle(200);
    expect(reads(id).items).toBeGreaterThan(before.items);
    await stop();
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
    await settle(1_000);
    expect(opens).toHaveLength(1);
    // The stream drops while the handoff is staggered.
    opens[0]!.sink!.error(new Error("dropped"));
    await settle(10_000);
    // Exactly one new stream: the reconnect's.
    expect(opens).toHaveLength(2);
    expect(opens[1]!.signal?.aborted).toBe(false);
    random.mockRestore();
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
