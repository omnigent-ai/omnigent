import * as capabilities from "@/lib/capabilities";
import type * as IdentityModule from "@/lib/identity";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  RECONNECT_STATUS_CATCHUP_DELAYS_MS,
  SSE_MAX_STREAM_AGE_MS,
  startStreamPump,
  useChatStore,
} from "./chatStore";

import {
  assistantMessage,
  defaultFetchHandler,
  fetchMock,
  mockResponse,
  pushableStream,
  seedSession,
  sse,
  type StreamSink,
} from "./chatStore.testHarness";

const SESSION = "conv_planned_reopen";
const SNAPSHOT_PATH = `/v1/sessions/${SESSION}`;

const setState = useChatStore.setState as unknown as Parameters<typeof startStreamPump>[2];
const getState = useChatStore.getState as unknown as Parameters<typeof startStreamPump>[3];

let serverInfo: capabilities.ServerInfo;

function setGate(enabled: boolean): void {
  serverInfo.features = { ...serverInfo.features, stream_driven_refresh: enabled };
}

async function drainAsync(rounds: number): Promise<void> {
  /* oxlint-disable no-await-in-loop */
  for (let i = 0; i < rounds; i += 1) await Promise.resolve();
  /* oxlint-enable no-await-in-loop */
}

interface StreamRoute {
  sinks: StreamSink[];
  /** Session snapshot reads so far, from the backfill and the status re-reads. */
  snapshotReads: () => number;
  /** Fail the next `count` snapshot reads. */
  failSnapshotReads: (count: number) => void;
}

/**
 * Route stream opens to sinks whose bodies the attempt's abort severs, like the
 * real fetch, answering each open with `epochs[i]` (null sends no header).
 */
function routeStreams(epochs: readonly (string | null)[]): StreamRoute {
  const sinks: StreamSink[] = [];
  let reads = 0;
  let failuresLeft = 0;
  fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input.toString();
    if (/\/v1\/sessions\/[^/]+\/stream$/.test(url)) {
      const sink = pushableStream();
      sinks.push(sink);
      init?.signal?.addEventListener("abort", () =>
        sink.error(new DOMException("aborted", "AbortError")),
      );
      const response = mockResponse(null, { bodyStream: sink.stream });
      const epoch = epochs[sinks.length - 1];
      if (epoch) response.headers.set("x-omnigent-stream-epoch", epoch);
      return response;
    }
    if (url.split("?")[0] === SNAPSHOT_PATH && (init?.method ?? "GET") === "GET") {
      reads += 1;
      if (failuresLeft > 0) {
        failuresLeft -= 1;
        return Promise.reject(new Error("temporary snapshot outage"));
      }
    }
    return defaultFetchHandler(input, init);
  });
  return {
    sinks,
    snapshotReads: () => reads,
    failSnapshotReads: (count) => {
      failuresLeft = count;
    },
  };
}

async function advanceWithHeartbeats(sink: () => StreamSink, durationMs: number): Promise<void> {
  /* oxlint-disable no-await-in-loop */
  for (let elapsed = 0; elapsed < durationMs; elapsed += 15_000) {
    sink().push(sse("session.heartbeat", {}));
    await drainAsync(2);
    await vi.advanceTimersByTimeAsync(Math.min(15_000, durationMs - elapsed));
  }
  /* oxlint-enable no-await-in-loop */
}

interface ReopenReads {
  /** Snapshot reads from the stream's end to a second after the reopen: the backfill's own. */
  backfill: number;
  /** Snapshot reads in the rest of the catch-up window. */
  afterBackfill: number;
}

/**
 * Open a stream, end it the way `end` says once it is nearly max-age, and count
 * the snapshot reads after the reopen, up to just past the last catch-up delay
 * and before the next periodic reconcile.
 */
async function reopenAndCountReads(
  route: StreamRoute,
  end: "max-age" | "drop",
  beforeReopen: () => void = () => {},
): Promise<ReopenReads> {
  const controller = new AbortController();
  useChatStore.setState({
    conversationId: SESSION,
    abortController: controller,
    sessionStatus: "idle",
    blocks: [],
  });
  const loop = startStreamPump(SESSION, controller, setState, getState);
  try {
    await vi.advanceTimersByTimeAsync(1);
    expect(route.sinks).toHaveLength(1);
    await advanceWithHeartbeats(() => route.sinks[0]!, SSE_MAX_STREAM_AGE_MS - 1_000);
    expect(route.sinks).toHaveLength(1);
    beforeReopen();
    const beforeEnd = route.snapshotReads();
    if (end === "drop") route.sinks[0]!.error();
    await vi.advanceTimersByTimeAsync(end === "drop" ? 1 : 1_001);
    expect(route.sinks).toHaveLength(2);
    await advanceWithHeartbeats(() => route.sinks[1]!, 1_000);
    const afterBackfillStart = route.snapshotReads();
    const lastCatchup = RECONNECT_STATUS_CATCHUP_DELAYS_MS.at(-1)!;
    await advanceWithHeartbeats(() => route.sinks[1]!, lastCatchup + 1_000);
    return {
      backfill: afterBackfillStart - beforeEnd,
      afterBackfill: route.snapshotReads() - afterBackfillStart,
    };
  } finally {
    controller.abort();
    await vi.advanceTimersByTimeAsync(20);
    await loop;
  }
}

beforeEach(async () => {
  fetchMock.mockImplementation((input, init) =>
    String(input) === "/v1/info"
      ? mockResponse({ features: {} })
      : defaultFetchHandler(input, init),
  );
  serverInfo = await capabilities.resolveServerInfo();
  fetchMock.mockImplementation(defaultFetchHandler);
  setGate(true);
  seedSession(SESSION, []);
  vi.useFakeTimers();
});

afterEach(() => {
  vi.useRealTimers();
  setGate(false);
  vi.restoreAllMocks();
});

// The shared harness resets this stub after every test.
vi.mock("@/lib/identity", async (importOriginal) => {
  const actual = await importOriginal<typeof IdentityModule>();
  return {
    ...actual,
    getCurrentAuthorId: vi.fn<() => string | null>(() => null),
    getCurrentUserId: vi.fn<() => string | null>(() => null),
    subscribeIdentity: vi.fn(actual.subscribeIdentity),
  };
});

describe("chatStore — planned stream reopen", () => {
  const catchups = RECONNECT_STATUS_CATCHUP_DELAYS_MS.length;

  it("keeps the backfill but skips the status catch-ups after a same-epoch max-age reopen", async () => {
    const reads = await reopenAndCountReads(routeStreams(["epoch-a", "epoch-a"]), "max-age");
    expect(reads.backfill).toBeGreaterThan(0);
    expect(reads.afterBackfill).toBe(0);
  });

  it("runs the status catch-ups after a same-epoch max-age reopen while off", async () => {
    setGate(false);
    const reads = await reopenAndCountReads(routeStreams(["epoch-a", "epoch-a"]), "max-age");
    expect(reads.backfill).toBeGreaterThan(0);
    expect(reads.afterBackfill).toBe(catchups);
  });

  it.each([
    ["a changed epoch", ["epoch-a", "epoch-b"]],
    ["a missing epoch on the reopen", ["epoch-a", null]],
    ["a missing epoch on the first open", [null, "epoch-a"]],
    ["no epoch on either open", [null, null]],
  ] as const)("runs the status catch-ups after a max-age reopen with %s", async (_, epochs) => {
    const reads = await reopenAndCountReads(routeStreams(epochs), "max-age");
    expect(reads.afterBackfill).toBe(catchups);
  });

  it("runs the status catch-ups after a same-epoch drop", async () => {
    const reads = await reopenAndCountReads(routeStreams(["epoch-a", "epoch-a"]), "drop");
    expect(reads.afterBackfill).toBe(catchups);
  });

  it("reads as it does while off when a same-epoch planned reopen's backfill fails", async () => {
    const failedReopen = async (): Promise<ReopenReads> => {
      const route = routeStreams(["epoch-a", "epoch-a"]);
      return reopenAndCountReads(route, "max-age", () => route.failSnapshotReads(1));
    };
    const on = await failedReopen();
    setGate(false);
    const off = await failedReopen();
    // The first catch-up also retries the owed backfill.
    expect(off.afterBackfill).toBeGreaterThanOrEqual(catchups);
    expect(on).toEqual(off);
  });

  it.each([
    ["on", true],
    ["off", false],
  ] as const)(
    "clears Working… from the reopen backfill when the turn ends in the recycle gap (%s)",
    async (_, enabled) => {
      setGate(enabled);
      const route = routeStreams(["epoch-a", "epoch-a"]);
      const finalItem = assistantMessage("resp_live", "All done");
      let serverStatus: "running" | "idle" = "running";
      const routed = fetchMock.getMockImplementation()!;
      fetchMock.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
        const response = await routed(input, init);
        const url = typeof input === "string" ? input : input.toString();
        if (url.split("?")[0] !== SNAPSHOT_PATH || (init?.method ?? "GET") !== "GET") {
          return response;
        }
        const body = (await response.json()) as Record<string, unknown>;
        return mockResponse({
          ...body,
          status: serverStatus,
          active_response_id: serverStatus === "running" ? "resp_live" : null,
        });
      });
      const controller = new AbortController();
      useChatStore.setState({
        conversationId: SESSION,
        abortController: controller,
        status: "streaming",
        sessionStatus: "running",
        activeResponse: { responseId: "resp_live", state: "streaming", error: null },
        blocks: [],
      });
      const loop = startStreamPump(SESSION, controller, setState, getState);
      try {
        await vi.advanceTimersByTimeAsync(1);
        await advanceWithHeartbeats(() => route.sinks[0]!, SSE_MAX_STREAM_AGE_MS - 1_000);
        expect(useChatStore.getState().sessionStatus).toBe("running");
        // The turn ends on the server with none of its events reaching the closing stream.
        serverStatus = "idle";
        seedSession(SESSION, [finalItem]);
        await vi.advanceTimersByTimeAsync(1_001);
        expect(route.sinks).toHaveLength(2);
        await advanceWithHeartbeats(() => route.sinks[1]!, 1_000);
        const state = useChatStore.getState();
        expect(state.sessionStatus).toBe("idle");
        expect(state.activeResponse?.state).toBe("completed");
        expect(state.blocks.some((block) => block.ctx.itemId === finalItem.id)).toBe(true);
      } finally {
        controller.abort();
        await vi.advanceTimersByTimeAsync(20);
        await loop;
      }
    },
  );

  it("treats only the next open as planned", async () => {
    const route = routeStreams(["epoch-a", "epoch-a", "epoch-a"]);
    const controller = new AbortController();
    useChatStore.setState({
      conversationId: SESSION,
      abortController: controller,
      sessionStatus: "idle",
      blocks: [],
    });
    const loop = startStreamPump(SESSION, controller, setState, getState);
    try {
      await vi.advanceTimersByTimeAsync(1);
      await advanceWithHeartbeats(() => route.sinks[0]!, SSE_MAX_STREAM_AGE_MS - 1_000);
      await vi.advanceTimersByTimeAsync(1_001);
      expect(route.sinks).toHaveLength(2);
      // The planned reopen's catch-ups were skipped; a drop after it is not planned.
      await advanceWithHeartbeats(() => route.sinks[1]!, 30_000);
      route.sinks[1]!.error();
      await vi.advanceTimersByTimeAsync(2);
      expect(route.sinks).toHaveLength(3);
      await advanceWithHeartbeats(() => route.sinks[2]!, 1_000);
      const afterBackfill = route.snapshotReads();
      await advanceWithHeartbeats(
        () => route.sinks[2]!,
        RECONNECT_STATUS_CATCHUP_DELAYS_MS.at(-1)! + 1_000,
      );
      expect(route.snapshotReads() - afterBackfill).toBe(catchups);
    } finally {
      controller.abort();
      await vi.advanceTimersByTimeAsync(20);
      await loop;
    }
  });
});
