// Standing invariants for the chat store's stream lifecycle and history paging:
// who owns a stream slot, which of a snapshot and a live event wins, and what
// counts as a reader asking for older history.

import { act, fireEvent, render } from "@testing-library/react";
import { createElement } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { HistoryAutoLoader } from "@/components/chat/chatBubbleParts";
import type * as IdentityModule from "@/lib/identity";
import {
  ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS,
  bindConversationForTest,
  retryConversationLoad,
  startStreamPump,
  useChatStore,
} from "@/store/chatStore";
import {
  defaultFetchHandler,
  fetchMock,
  makeFakeSlotManager,
  mockResponse,
  pushableStream,
  seedSession,
  sse,
  type StreamSink,
} from "@/store/chatStore.testHarness";
import { conversationRegistry } from "@/store/conversationRegistry";
import { setStreamSlotManagerForTest } from "@/store/streamSlots";

// The store harness resets the viewer identity after each test, so it must be a mock.
vi.mock("@/lib/identity", async (importOriginal) => {
  const actual = await importOriginal<typeof IdentityModule>();
  return {
    ...actual,
    getCurrentAuthorId: vi.fn<() => string | null>(() => null),
    getCurrentUserId: vi.fn<() => string | null>(() => null),
  };
});

const stickContext = vi.hoisted(() => ({
  scrollRef: { current: null as HTMLElement | null },
  contentRef: { current: null as HTMLElement | null },
  isAtBottom: false,
  scrollToBottom: () => {},
  state: { isAtBottom: false, escapedFromLock: true },
}));
vi.mock("use-stick-to-bottom", () => ({ useStickToBottomContext: () => stickContext }));

/** Run the fake clock forward a millisecond at a time so chained async work settles. */
async function drainAsync(turns = 25): Promise<void> {
  /* oxlint-disable no-await-in-loop */
  for (let i = 0; i < turns; i += 1) {
    await vi.advanceTimersByTimeAsync(1);
  }
  /* oxlint-enable no-await-in-loop */
}

/** Advance the clock while the stream keeps heartbeating, so its stall guard stays quiet. */
async function advanceWithHeartbeats(sink: StreamSink, durationMs: number): Promise<void> {
  /* oxlint-disable no-await-in-loop */
  for (let elapsed = 0; elapsed < durationMs; elapsed += 15_000) {
    sink.push(sse("session.heartbeat", {}));
    await drainAsync(2);
    await vi.advanceTimersByTimeAsync(15_000);
  }
  /* oxlint-enable no-await-in-loop */
}

function requestUrl(input: RequestInfo | URL): string {
  return typeof input === "string" ? input : input.toString();
}

/** Open a stream on a sink the test holds; an aborted request errors its sink. */
function openStreamOnSink(init: RequestInit | undefined, sinks: StreamSink[]): Response {
  const sink = pushableStream();
  sinks.push(sink);
  init?.signal?.addEventListener("abort", () =>
    sink.error(new DOMException("aborted", "AbortError")),
  );
  return mockResponse(null, { bodyStream: sink.stream });
}

describe("stream slot ownership across a replaced stream", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  it("keeps the replacement's slot when the replaced stream closes afterwards", async () => {
    const slots = makeFakeSlotManager({ capacity: 2 });
    setStreamSlotManagerForTest(slots);
    const id = "conv_slot_swap";
    seedSession(id, []);
    const streams: StreamSink[] = [];
    // The first load fails past its retries, leaving a stream to replace.
    let failedLoads = 3;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const path = requestUrl(input).split("?")[0];
      if (path === `/v1/sessions/${id}/stream`) return openStreamOnSink(init, streams);
      if (path === `/v1/sessions/${id}` && (init?.method ?? "GET") === "GET" && failedLoads > 0) {
        failedLoads -= 1;
        return mockResponse({}, { ok: false, status: 503 });
      }
      return defaultFetchHandler(input, init);
    });

    const switched = useChatStore.getState().switchTo(id);
    await vi.advanceTimersByTimeAsync(10_000);
    await switched;
    const entry = conversationRegistry.peek(id)!;
    expect(entry.getState().conversationLoadError).not.toBeNull();
    expect(streams).toHaveLength(1);
    expect(slots.heldByTab()).toBe(1);

    await retryConversationLoad(id);
    // The replaced pump unwinds only now, after the replacement took the slot over.
    await drainAsync();

    expect(streams).toHaveLength(2);
    expect(entry.getState().conversationLoadError).toBeNull();
    expect(slots.heldByTab()).toBe(1);

    // The slot still follows the replacement: it goes back when that stream ends.
    entry.getState().abortController!.abort();
    await drainAsync();
    expect(slots.heldByTab()).toBe(0);
  });
});

describe("a status snapshot against newer live events", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  it.each([
    {
      scenario: "a turn that started after an idle snapshot was requested",
      local: { sessionStatus: "idle" as const },
      live: { status: "running", response_id: "resp_new" },
      staleSnapshot: { status: "idle" },
      expected: { sessionStatus: "running", activeResponseId: "resp_new" },
    },
    {
      scenario: "a turn that ended after a running snapshot was requested",
      local: { sessionStatus: "idle" as const, status: "idle" as const, activeResponse: null },
      live: { status: "idle" },
      staleSnapshot: { status: "running", active_response_id: "resp_stale" },
      expected: { sessionStatus: "idle", activeResponseId: null },
    },
  ])("keeps $scenario", async ({ local, live, staleSnapshot, expected }) => {
    const id = "conv_snapshot_race";
    seedSession(id, []);
    const streams: StreamSink[] = [];
    let answerSnapshot: ((response: Response) => void) | null = null;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = requestUrl(input);
      if (url === `/v1/sessions/${id}/stream`) return openStreamOnSink(init, streams);
      if (url.startsWith(`/v1/sessions/${id}?`) && (init?.method ?? "GET") === "GET") {
        return new Promise<Response>((resolve) => {
          answerSnapshot = resolve;
        });
      }
      return defaultFetchHandler(input, init);
    });
    const controller = new AbortController();
    const bound = bindConversationForTest(id, { abortController: controller, ...local });
    const loop = startStreamPump(id, controller, bound.set, bound.get);
    await drainAsync();
    const sink = streams[0]!;

    // The periodic reconcile asks for a snapshot, which stays unanswered.
    await advanceWithHeartbeats(sink, ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS);
    expect(answerSnapshot).not.toBeNull();

    sink.push(sse("session.status", { conversation_id: id, ...live }));
    await drainAsync();

    // The snapshot describes the session as it was before that live event.
    answerSnapshot!(
      mockResponse({
        id,
        agent_id: "agent_xyz",
        created_at: 0,
        items: [],
        labels: {},
        ...staleSnapshot,
      }),
    );
    await drainAsync();

    expect(bound.get().sessionStatus).toBe(expected.sessionStatus);
    expect(bound.get().activeResponse?.responseId ?? null).toBe(expected.activeResponseId);

    controller.abort();
    await drainAsync(2);
    await loop;
  });
});

describe("HistoryAutoLoader scroll intent", () => {
  const originalLoadMoreHistory = useChatStore.getState().loadMoreHistory;
  let scrollRoot: HTMLElement;
  let metrics: { scrollTop: number };
  let loadMoreHistory: ReturnType<typeof vi.fn<() => Promise<void>>>;

  /** Move the pane the way layout code does: an offset write and a scroll event, no input. */
  function scrollProgrammatically(scrollTop: number): void {
    metrics.scrollTop = scrollTop;
    fireEvent.scroll(scrollRoot);
  }

  /** Land a page of older history: a new oldest item, and the load flag cleared. */
  function settlePage(oldestItemId: string): void {
    act(() => {
      useChatStore.setState({ loadingMoreHistory: false, oldestItemId });
    });
  }

  beforeEach(() => {
    loadMoreHistory = vi.fn(async () => {
      useChatStore.setState({ loadingMoreHistory: true });
    });
    useChatStore.setState({
      conversationId: "conv_history",
      hasMoreHistory: true,
      loadingMoreHistory: false,
      oldestItemId: "item_9",
      historyGeneration: 0,
      loadMoreHistory,
    });
    // Far below the load threshold, as a transcript opened at its bottom is.
    metrics = { scrollTop: 5_000 };
    scrollRoot = document.createElement("div");
    Object.defineProperty(scrollRoot, "scrollTop", {
      configurable: true,
      get: () => metrics.scrollTop,
      set: (value: number) => {
        metrics.scrollTop = value;
      },
    });
    stickContext.scrollRef.current = scrollRoot;
  });

  afterEach(() => {
    stickContext.scrollRef.current = null;
    useChatStore.setState({ loadMoreHistory: originalLoadMoreHistory });
  });

  it("never fetches for scroll movement the reader did not make", () => {
    render(createElement(HistoryAutoLoader, { rowCount: 1 }));

    // Layout moves the pane to the very top, in steps and then at once.
    for (const scrollTop of [3_000, 900, 0]) scrollProgrammatically(scrollTop);
    // A prepend that settles while the pane sits at the top is not a request either.
    settlePage("item_8");
    scrollProgrammatically(0);

    expect(loadMoreHistory).not.toHaveBeenCalled();
  });

  it("fetches once when the reader's own scrolling reaches the top, then waits for more input", () => {
    const view = render(createElement(HistoryAutoLoader, { rowCount: 1 }));

    // The reader starts scrolling up while still far from the top: nothing to load yet.
    fireEvent.wheel(scrollRoot, { deltaY: -120 });
    scrollProgrammatically(4_000);
    expect(loadMoreHistory).not.toHaveBeenCalled();

    // The same gesture carries the pane into the load zone.
    scrollProgrammatically(2_000);
    scrollProgrammatically(600);
    expect(loadMoreHistory).toHaveBeenCalledTimes(1);

    // The page lands with a new row; movement alone asks for nothing further.
    view.rerender(createElement(HistoryAutoLoader, { rowCount: 2 }));
    settlePage("item_8");
    scrollProgrammatically(300);
    scrollProgrammatically(0);
    expect(loadMoreHistory).toHaveBeenCalledTimes(1);
  });

  it("arms the request from several small upward ticks and fetches once at the top", () => {
    render(createElement(HistoryAutoLoader, { rowCount: 1 }));

    // Trackpad ticks of -20 and -30 are each an upward scroll, none of them one large flick.
    const ticks = [-20, -30, -20, -30, -20];
    const positions = [4_000, 3_200, 2_100, 900, 600];
    ticks.forEach((deltaY, index) => {
      fireEvent.wheel(scrollRoot, { deltaY });
      scrollProgrammatically(positions[index]!);
    });

    expect(loadMoreHistory).toHaveBeenCalledTimes(1);
  });

  it("withdraws the request when the reader turns back down before reaching the top", () => {
    render(createElement(HistoryAutoLoader, { rowCount: 1 }));

    fireEvent.wheel(scrollRoot, { deltaY: -120 });
    fireEvent.wheel(scrollRoot, { deltaY: 120 });
    scrollProgrammatically(600);

    expect(loadMoreHistory).not.toHaveBeenCalled();
  });
});
