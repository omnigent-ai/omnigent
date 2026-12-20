import type * as IdentityModule from "@/lib/identity";

import { getAskUserQuestionDraft } from "@/lib/askUserQuestionDrafts";
import type {
  AnyBlock,
  ElicitationBlock,
  NativeToolBlock,
  TextDone,
  UserMessageBlock,
} from "@/lib/blocks";
import type { ConversationItem } from "@/lib/conversationItems";
import { getSessionSlim, INITIAL_WINDOW_ITEMS, OLDER_HISTORY_PAGE_ITEMS } from "@/lib/sessionsApi";
import { beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import {
  ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS,
  handleSessionEvent,
  isStaleTempConvId,
  isTempConvId,
  reloadConversation,
  releaseConversation,
  useChatStore,
  withoutFailedInputs,
  type PendingUserMessage,
} from "./chatStore";
import { conversationRegistry } from "./conversationRegistry";

import {
  assistantMessage,
  client,
  closeOpenEmptyStreams,
  defaultFetchHandler,
  emptyStream,
  fetchMock,
  mockResponse,
  nativeToolItem,
  openEmptyStreams,
  pushableStream,
  regionSignature,
  saveRegionDraft,
  seedPendingElicitations,
  seedPendingInputs,
  seedSession,
  seedSessionItems,
  seedSessionSnapshot,
  sessionLabels,
  sessionPendingInputs,
  sse,
  tick,
  userMessage,
} from "./chatStore.testHarness";

vi.mock("@/lib/identity", async (importOriginal) => {
  const actual = await importOriginal<typeof IdentityModule>();
  return {
    ...actual,
    getCurrentAuthorId: vi.fn<() => string | null>(() => null),
    getCurrentUserId: vi.fn<() => string | null>(() => null),
    subscribeIdentity: vi.fn(actual.subscribeIdentity),
  };
});

describe("isTempConvId", () => {
  it("recognizes client-only temp conversation ids and rejects real ones", () => {
    expect(isTempConvId("temp:0a1b2c3d")).toBe(true);
    expect(isTempConvId("temp:ffffffff")).toBe(true);
    expect(isTempConvId("conv_abc123")).toBe(false);
    expect(isTempConvId("pend_conv_1")).toBe(false); // sidebar-only skeleton id
    expect(isTempConvId(null)).toBe(false);
    expect(isTempConvId(undefined)).toBe(false);
  });

  it("isStaleTempConvId: true for a temp id with no live entry, false once live", () => {
    // No entry → stale (a reloaded/foreign temp URL that can't be re-created).
    expect(isStaleTempConvId("temp:00001111")).toBe(true);
    // A live entry (mid-create) is NOT stale.
    conversationRegistry.acquire("temp:00001111");
    expect(isStaleTempConvId("temp:00001111")).toBe(false);
    // Real ids and empties are never stale-temp.
    expect(isStaleTempConvId("conv_real")).toBe(false);
    expect(isStaleTempConvId(null)).toBe(false);
  });
});

describe("withoutFailedInputs", () => {
  const text = (value: string) => [{ type: "input_text" as const, text: value }];
  const failed = [
    { pendingId: "pending_a", content: text("retry this") },
    { pendingId: "pending_b", content: text("again") },
  ];

  it.each<[string, PendingUserMessage, boolean]>([
    ["a replayed bubble by its id", { tempId: "pending_b", content: text("other") }, false],
    [
      "an accepted follow-up by its id",
      { tempId: "tmp_1", pendingId: "pending_a", content: text("x") },
      false,
    ],
    [
      "this tab's accepted first message by text",
      { tempId: "tmp_1", content: text("again"), posted: true },
      false,
    ],
    ["a send still in flight", { tempId: "tmp_1", content: text("again") }, true],
    [
      "a follow-up whose id names nothing failed",
      { tempId: "tmp_1", pendingId: "pending_c", content: text("again"), posted: true },
      true,
    ],
  ])("drops %s only when it matches", (_case, message, kept) => {
    expect(withoutFailedInputs([message], failed)).toEqual(kept ? [message] : []);
  });

  it("matches one bubble per failed input", () => {
    const twin = { tempId: "tmp_1", content: text("again"), posted: true };
    const later = { tempId: "tmp_2", content: text("again"), posted: true };
    expect(withoutFailedInputs([twin, later], failed)).toEqual([later]);
  });
});

describe("test harness teardown", () => {
  it("settles a parked SSE reader, which aborting alone cannot do", async () => {
    // Guards the `afterEach` contract. The default `/stream` mock stays open (so
    // background retention is exercised faithfully), but `mockResponse` returns a
    // plain object with no fetch plumbing — so aborting the store's controller
    // never errors the body, and `parseSseStream` would stay parked on
    // `reader.read()` for the whole run. Closing the stream is what settles it.
    seedSession("conv_teardown", []);
    await useChatStore.getState().switchTo("conv_teardown");
    expect(openEmptyStreams.size).toBeGreaterThan(0);

    // What `conversationRegistry.clear()` does, and all it does.
    useChatStore.getState().abortController?.abort();
    const stream = emptyStream();
    const reader = stream.getReader();
    let settled = false;
    void reader.read().then(() => {
      settled = true;
    });
    await tick();
    // Still parked: the abort above has no relationship to this stream.
    expect(settled).toBe(false);

    closeOpenEmptyStreams();
    await tick();
    // Closing settled it, and the registry of open streams is empty.
    expect(settled).toBe(true);
    expect(openEmptyStreams.size).toBe(0);
  });
});

describe("chatStore — lazy subtree usage", () => {
  function snapshot(id: string, fields: Record<string, unknown> = {}): Response {
    return mockResponse({
      id,
      agent_id: "agent_xyz",
      status: "idle",
      created_at: 0,
      usage_included: false,
      total_cost_usd: null,
      usage_by_model: null,
      ...fields,
    });
  }

  function routeUsage(
    id: string,
    readUsage: () => Response | Promise<Response>,
    metadata: Response | Promise<Response> = snapshot(id),
  ): void {
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://test.local");
      if (url.pathname === `/v1/sessions/${encodeURIComponent(id)}`) {
        if (url.searchParams.get("include_usage") === "true") return readUsage();
        if (url.searchParams.get("include_usage") === "false") return metadata;
      }
      return defaultFetchHandler(input, init);
    });
  }

  function usage(id: string, cost: number, inputTokens = 100): Response {
    return mockResponse({
      id,
      total_cost_usd: cost,
      usage_by_model: { "model-a": { input_tokens: inputTokens, total_cost_usd: cost } },
    });
  }

  it("finishes binding before usage, then hydrates the full cost and model map", async () => {
    seedSession("conv_usage", [userMessage("resp_1", "hello")]);
    let finishUsage!: (response: Response) => void;
    const pending = new Promise<Response>((resolve) => {
      finishUsage = resolve;
    });
    routeUsage("conv_usage", () => pending);

    await useChatStore.getState().switchTo("conv_usage");

    expect(useChatStore.getState().loadingConversation).toBe(false);
    expect(useChatStore.getState().conversationLoadError).toBeNull();
    expect(useChatStore.getState().blocks).toHaveLength(1);
    expect(useChatStore.getState().sessionCostUsd).toBeNull();
    expect(useChatStore.getState().sessionUsageByModel).toBeNull();
    // Unknown while the read runs is loading, not unavailable.
    expect(useChatStore.getState().sessionUsageLoading).toBe(true);

    finishUsage(usage("conv_usage", 3.5));
    await tick();

    expect(useChatStore.getState().sessionUsageLoading).toBe(false);
    expect(useChatStore.getState().sessionCostUsd).toBe(3.5);
    expect(useChatStore.getState().sessionUsageByModel).toEqual({
      "model-a": {
        inputTokens: 100,
        outputTokens: null,
        totalTokens: null,
        cacheReadInputTokens: null,
        cacheCreationInputTokens: null,
        totalCostUsd: 3.5,
      },
    });
  });

  it("keeps the metadata query independent of a held usage snapshot", async () => {
    let finishUsage!: (response: Response) => void;
    const pending = new Promise<Response>((resolve) => {
      finishUsage = resolve;
    });
    const readUsage = vi.fn(() => pending);
    routeUsage("conv_usage", readUsage, snapshot("conv_usage", { status: "running" }));

    await useChatStore.getState().switchTo("conv_usage");
    await tick();

    expect(readUsage).toHaveBeenCalledOnce();
    expect(client.getQueryState(["session", "conv_usage"])?.fetchStatus).toBe("idle");
    const readMetadata = vi.fn(() => getSessionSlim("conv_usage"));
    const metadata = await client.fetchQuery({
      queryKey: ["session", "conv_usage"],
      queryFn: readMetadata,
      staleTime: 0,
      retry: false,
    });
    expect(readMetadata).toHaveBeenCalledOnce();
    expect(metadata.status).toBe("running");
    const cachedMetadata = client.getQueryData(["session", "conv_usage"]);
    expect(cachedMetadata).toEqual(metadata);
    expect(useChatStore.getState().loadingConversation).toBe(false);
    expect(useChatStore.getState().sessionCostUsd).toBeNull();

    finishUsage(
      snapshot("conv_usage", {
        agent_id: "agent_old",
        status: "failed",
        usage_included: true,
        total_cost_usd: 3.5,
      }),
    );
    await tick();

    expect(client.getQueryData(["session", "conv_usage"])).toBe(cachedMetadata);
    expect(useChatStore.getState().sessionStatus).toBe("running");
    expect(useChatStore.getState().boundAgentId).toBe("agent_xyz");
    expect(useChatStore.getState().sessionCostUsd).toBe(3.5);
    expect(readUsage).toHaveBeenCalledOnce();
  });

  it("keeps a usage failure non-blocking and unknown without retries", async () => {
    const readUsage = vi.fn(() => Promise.reject(new Error("Usage read unavailable")));
    routeUsage("conv_usage", readUsage);

    await useChatStore.getState().switchTo("conv_usage");
    await tick();

    expect(useChatStore.getState().loadingConversation).toBe(false);
    expect(useChatStore.getState().conversationLoadError).toBeNull();
    expect(useChatStore.getState().sessionCostUsd).toBeNull();
    expect(useChatStore.getState().sessionUsageByModel).toBeNull();
    expect(useChatStore.getState().sessionUsageLoading).toBe(false);
    expect(readUsage).toHaveBeenCalledOnce();
  });

  it("preserves streamed usage that arrives before a delayed metadata snapshot", async () => {
    let finishSnapshot!: (response: Response) => void;
    const pending = new Promise<Response>((resolve) => {
      finishSnapshot = resolve;
    });
    routeUsage(
      "conv_usage",
      () => mockResponse({ id: "conv_usage", total_cost_usd: null, usage_by_model: null }),
      pending,
    );
    const binding = useChatStore.getState().switchTo("conv_usage");
    await tick();
    handleSessionEvent({
      type: "session_usage",
      conversationId: "conv_usage",
      totalCostUsd: 8,
    });

    finishSnapshot(snapshot("conv_usage"));
    await binding;
    await tick();

    expect(useChatStore.getState().sessionCostUsd).toBe(8);
  });

  it("does not overwrite newer streamed cost or model usage with a slow read", async () => {
    let finishUsage!: (response: Response) => void;
    const pending = new Promise<Response>((resolve) => {
      finishUsage = resolve;
    });
    routeUsage("conv_usage", () => pending);
    await useChatStore.getState().switchTo("conv_usage");
    const liveModels = {
      "model-a": {
        inputTokens: 500,
        outputTokens: null,
        totalTokens: null,
        cacheReadInputTokens: null,
        cacheCreationInputTokens: null,
        totalCostUsd: 8,
      },
    };
    handleSessionEvent({
      type: "session_usage",
      conversationId: "conv_usage",
      totalCostUsd: 8,
      usageByModel: liveModels,
    });

    finishUsage(usage("conv_usage", 3.5));
    await tick();

    expect(useChatStore.getState().sessionCostUsd).toBe(8);
    expect(useChatStore.getState().sessionUsageByModel).toEqual(liveModels);
  });

  it.each(["cost", "models"])(
    "preserves a reaffirmed %s field during reconnect without blocking the other field",
    async (field) => {
      let finishUsage!: (response: Response) => void;
      const pending = new Promise<Response>((resolve) => {
        finishUsage = resolve;
      });
      const readUsage = vi
        .fn()
        .mockReturnValueOnce(usage("conv_usage", 8))
        .mockReturnValue(pending);
      routeUsage("conv_usage", readUsage);
      await useChatStore.getState().switchTo("conv_usage");
      await tick();
      const knownModels = useChatStore.getState().sessionUsageByModel!;
      expect(useChatStore.getState().sessionCostUsd).toBe(8);

      await useChatStore.getState().switchTo("conv_other");
      await useChatStore.getState().switchTo("conv_usage");
      await tick();
      expect(readUsage).toHaveBeenCalledTimes(2);
      handleSessionEvent({
        type: "session_usage",
        conversationId: "conv_usage",
        ...(field === "cost" ? { totalCostUsd: 8 } : { usageByModel: knownModels }),
      });

      finishUsage(usage("conv_usage", 3.5));
      await tick();

      expect(useChatStore.getState().sessionCostUsd).toBe(field === "cost" ? 8 : 3.5);
      expect(useChatStore.getState().sessionUsageByModel!["model-a"]!.totalCostUsd).toBe(
        field === "models" ? 8 : 3.5,
      );
    },
  );

  it("allows cost and model hydration after a token-only stream update", async () => {
    let finishUsage!: (response: Response) => void;
    const pending = new Promise<Response>((resolve) => {
      finishUsage = resolve;
    });
    routeUsage("conv_usage", () => pending);
    await useChatStore.getState().switchTo("conv_usage");
    handleSessionEvent({
      type: "session_usage",
      conversationId: "conv_usage",
      contextTokens: 42,
      contextWindow: 200_000,
    });

    finishUsage(usage("conv_usage", 3.5));
    await tick();

    expect(useChatStore.getState().tokensUsed).toBe(42);
    expect(useChatStore.getState().contextWindow).toBe(200_000);
    expect(useChatStore.getState().sessionCostUsd).toBe(3.5);
    expect(useChatStore.getState().sessionUsageByModel!["model-a"]!.totalCostUsd).toBe(3.5);
  });

  it("hydrates the original background conversation and deduplicates a revisit", async () => {
    let finishUsage!: (response: Response) => void;
    const pending = new Promise<Response>((resolve) => {
      finishUsage = resolve;
    });
    const readUsage = vi.fn(() => pending);
    routeUsage("conv_usage", readUsage);
    await useChatStore.getState().switchTo("conv_usage");
    await useChatStore.getState().switchTo("conv_other");
    await useChatStore.getState().switchTo("conv_usage");
    await tick();
    expect(readUsage).toHaveBeenCalledOnce();
    await useChatStore.getState().switchTo("conv_other");

    finishUsage(usage("conv_usage", 3.5));
    await tick();

    expect(useChatStore.getState().sessionCostUsd).toBeNull();
    expect(conversationRegistry.peek("conv_usage")!.getState().sessionCostUsd).toBe(3.5);
  });

  it("refreshes usage independently on a retained conversation's reconnect reconciliation", async () => {
    const readUsage = vi.fn(() => usage("conv_usage", 3.5));
    routeUsage("conv_usage", readUsage);
    await useChatStore.getState().switchTo("conv_usage");
    await tick();
    expect(useChatStore.getState().sessionCostUsd).toBe(3.5);

    await useChatStore.getState().switchTo("conv_other");
    readUsage.mockImplementation(() => usage("conv_usage", 8));
    await useChatStore.getState().switchTo("conv_usage");
    await tick();

    expect(readUsage).toHaveBeenCalledTimes(2);
    expect(useChatStore.getState().sessionCostUsd).toBe(8);
  });

  it("clears a cached cost once the server hides it, keeping token usage", async () => {
    const readUsage = vi.fn(() => usage("conv_usage", 3.5));
    routeUsage("conv_usage", readUsage);
    await useChatStore.getState().switchTo("conv_usage");
    await tick();
    expect(useChatStore.getState().sessionCostUsd).toBe(3.5);

    await useChatStore.getState().switchTo("conv_other");
    readUsage.mockImplementation(() =>
      mockResponse({
        id: "conv_usage",
        cost_hidden: true,
        usage_by_model: { "model-a": { input_tokens: 200 } },
      }),
    );
    await useChatStore.getState().switchTo("conv_usage");
    await tick();

    expect(useChatStore.getState().sessionCostUsd).toBeNull();
    expect(useChatStore.getState().sessionUsageByModel?.["model-a"]?.inputTokens).toBe(200);

    handleSessionEvent({ type: "session_usage", conversationId: "conv_usage", totalCostUsd: 8 });
    expect(useChatStore.getState().sessionCostUsd).toBe(8);
    handleSessionEvent({
      type: "session_usage",
      conversationId: "conv_usage",
      costHidden: true,
      usageByModel: {
        "model-a": {
          inputTokens: 300,
          outputTokens: null,
          totalTokens: null,
          cacheReadInputTokens: null,
          cacheCreationInputTokens: null,
          totalCostUsd: null,
        },
      },
    });

    expect(useChatStore.getState().sessionCostUsd).toBeNull();
    expect(useChatStore.getState().sessionUsageByModel?.["model-a"]?.inputTokens).toBe(300);

    await useChatStore.getState().switchTo("conv_other");
    let finishUsage!: (response: Response) => void;
    const pending = new Promise<Response>((resolve) => {
      finishUsage = resolve;
    });
    const readHiddenUsage = vi.fn(() => pending);
    routeUsage("conv_usage", readHiddenUsage, snapshot("conv_usage", { cost_hidden: true }));
    client.setQueryData(["agent_costs", "conv_usage"], new Map([["child", { costUsd: 0.4 }]]));
    client.setQueryData(["agent_costs", "conv_unsupported"], null);

    await useChatStore.getState().switchTo("conv_usage");
    await tick();

    expect(readHiddenUsage).toHaveBeenCalledOnce();
    expect(client.getQueryData(["agent_costs", "conv_usage"])).toEqual(new Map());
    expect(client.getQueryData(["agent_costs", "conv_unsupported"])).toBeNull();
    finishUsage(
      mockResponse({
        id: "conv_usage",
        cost_hidden: true,
        usage_by_model: { "model-a": { input_tokens: 400 } },
      }),
    );
    await tick();

    expect(useChatStore.getState().sessionCostUsd).toBeNull();
    expect(useChatStore.getState().sessionUsageByModel?.["model-a"]).toMatchObject({
      inputTokens: 400,
      totalCostUsd: null,
    });
  });

  it("clears cached per-model costs from hidden metadata when the usage read fails", async () => {
    routeUsage("conv_usage", () => usage("conv_usage", 3.5));
    await useChatStore.getState().switchTo("conv_usage");
    await tick();
    expect(useChatStore.getState().sessionUsageByModel?.["model-a"]?.totalCostUsd).toBe(3.5);

    await useChatStore.getState().switchTo("conv_other");
    routeUsage(
      "conv_usage",
      () => Promise.reject(new Error("usage unavailable")),
      snapshot("conv_usage", { cost_hidden: true }),
    );
    await useChatStore.getState().switchTo("conv_usage");
    await tick();

    expect(useChatStore.getState().sessionCostUsd).toBeNull();
    expect(useChatStore.getState().sessionUsageByModel?.["model-a"]).toMatchObject({
      inputTokens: 100,
      totalCostUsd: null,
    });
  });

  it("clears cached per-model costs on a hiding-only usage event", async () => {
    routeUsage("conv_usage", () => usage("conv_usage", 3.5));
    await useChatStore.getState().switchTo("conv_usage");
    await tick();
    expect(useChatStore.getState().sessionUsageByModel?.["model-a"]?.totalCostUsd).toBe(3.5);
    client.setQueryData(["agent_costs", "conv_usage"], new Map([["child", { costUsd: 0.4 }]]));

    handleSessionEvent({ type: "session_usage", conversationId: "conv_usage", costHidden: true });

    expect(client.getQueryData(["agent_costs", "conv_usage"])).toEqual(new Map());
    expect(useChatStore.getState().sessionCostUsd).toBeNull();
    expect(useChatStore.getState().sessionUsageByModel?.["model-a"]).toMatchObject({
      inputTokens: 100,
      totalCostUsd: null,
    });
  });

  describe("periodic usage reconciliation", () => {
    beforeEach(() => {
      vi.useFakeTimers();
    });

    const drainAsync = () => vi.advanceTimersByTimeAsync(0);

    async function advanceReconcileInterval(): Promise<void> {
      const heartbeat = new TextEncoder().encode(sse("session.heartbeat", {}));
      /* oxlint-disable no-await-in-loop */
      for (
        let elapsed = 0;
        elapsed < ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS;
        elapsed += 15_000
      ) {
        for (const stream of openEmptyStreams) stream.enqueue(heartbeat);
        await drainAsync();
        await vi.advanceTimersByTimeAsync(15_000);
      }
      /* oxlint-enable no-await-in-loop */
      await drainAsync();
    }

    function streamOpenCount(): number {
      return fetchMock.mock.calls.filter(([input]) => String(input).endsWith("/stream")).length;
    }

    function metadataSnapshotCount(): number {
      return fetchMock.mock.calls.filter(([input]) => {
        const url = new URL(String(input), "http://test.local");
        return (
          url.pathname === "/v1/sessions/conv_usage" &&
          url.searchParams.get("include_usage") === "false"
        );
      }).length;
    }

    it("recovers missed usage while the stream stays heartbeat-alive", async () => {
      const readUsage = vi
        .fn()
        .mockReturnValueOnce(usage("conv_usage", 3.5))
        .mockReturnValue(usage("conv_usage", 8, 500));
      routeUsage("conv_usage", readUsage);
      await useChatStore.getState().switchTo("conv_usage");
      await drainAsync();
      expect(useChatStore.getState().sessionCostUsd).toBe(3.5);
      await vi.advanceTimersByTimeAsync(2_000);
      client.setQueryData(["agent_costs", "conv_usage"], new Map());
      client.setQueryData(["agent_costs", "conv_unsupported"], null);

      await advanceReconcileInterval();
      await vi.advanceTimersByTimeAsync(2_000);

      expect(streamOpenCount()).toBe(1);
      expect(readUsage).toHaveBeenCalledTimes(2);
      expect(useChatStore.getState().sessionCostUsd).toBe(8);
      // A total recovered outside the live stream still refreshes per-agent costs,
      // except from a server that has no breakdown.
      expect(client.getQueryState(["agent_costs", "conv_usage"])?.isInvalidated).toBe(true);
      expect(client.getQueryState(["agent_costs", "conv_unsupported"])?.isInvalidated).toBe(false);
      expect(useChatStore.getState().sessionUsageByModel?.["model-a"]).toMatchObject({
        inputTokens: 500,
        totalCostUsd: 8,
      });
    });

    it("deduplicates pending usage without blocking periodic status reconciliation", async () => {
      let finishUsage!: (response: Response) => void;
      const pending = new Promise<Response>((resolve) => {
        finishUsage = resolve;
      });
      const readUsage = vi
        .fn()
        .mockReturnValueOnce(usage("conv_usage", 3.5))
        .mockReturnValue(pending);
      routeUsage("conv_usage", readUsage);
      await useChatStore.getState().switchTo("conv_usage");
      await drainAsync();
      const initialSnapshots = metadataSnapshotCount();

      await advanceReconcileInterval();
      expect(readUsage).toHaveBeenCalledTimes(2);
      // A background re-read keeps the settled answer instead of loading again.
      expect(useChatStore.getState().sessionUsageLoading).toBe(false);
      handleSessionEvent({
        type: "session_status",
        conversationId: "conv_usage",
        status: "running",
      });
      expect(useChatStore.getState().sessionStatus).toBe("running");

      await advanceReconcileInterval();

      expect(streamOpenCount()).toBe(1);
      expect(metadataSnapshotCount()).toBe(initialSnapshots + 2);
      expect(readUsage).toHaveBeenCalledTimes(2);
      expect(useChatStore.getState().sessionStatus).toBe("idle");
      expect(useChatStore.getState().loadingConversation).toBe(false);
      expect(useChatStore.getState().sessionCostUsd).toBe(3.5);

      finishUsage(usage("conv_usage", 8));
      await drainAsync();
      expect(useChatStore.getState().sessionCostUsd).toBe(8);
    });

    it.each(["cost", "models"])(
      "preserves a reaffirmed live %s field during periodic usage hydration",
      async (field) => {
        let finishUsage!: (response: Response) => void;
        const pending = new Promise<Response>((resolve) => {
          finishUsage = resolve;
        });
        const readUsage = vi
          .fn()
          .mockReturnValueOnce(usage("conv_usage", 8))
          .mockReturnValue(pending);
        routeUsage("conv_usage", readUsage);
        await useChatStore.getState().switchTo("conv_usage");
        await drainAsync();
        const knownModels = useChatStore.getState().sessionUsageByModel!;

        await advanceReconcileInterval();
        expect(readUsage).toHaveBeenCalledTimes(2);
        handleSessionEvent({
          type: "session_usage",
          conversationId: "conv_usage",
          ...(field === "cost" ? { totalCostUsd: 8 } : { usageByModel: knownModels }),
        });
        finishUsage(usage("conv_usage", 3.5));
        await drainAsync();

        expect(streamOpenCount()).toBe(1);
        expect(useChatStore.getState().sessionCostUsd).toBe(field === "cost" ? 8 : 3.5);
        expect(useChatStore.getState().sessionUsageByModel?.["model-a"]?.totalCostUsd).toBe(
          field === "models" ? 8 : 3.5,
        );
      },
    );

    it("does not refresh usage for a retained background conversation", async () => {
      const readUsage = vi.fn(() => usage("conv_usage", 3.5));
      routeUsage("conv_usage", readUsage);
      await useChatStore.getState().switchTo("conv_usage");
      await useChatStore.getState().switchTo("conv_other");
      await drainAsync();
      const initialSnapshots = metadataSnapshotCount();

      await advanceReconcileInterval();

      expect(streamOpenCount()).toBe(2);
      expect(readUsage).toHaveBeenCalledOnce();
      expect(metadataSnapshotCount()).toBe(initialSnapshots);
      expect(useChatStore.getState().sessionCostUsd).toBeNull();
      expect(conversationRegistry.peek("conv_usage")?.getState().sessionCostUsd).toBe(3.5);
    });
  });

  it("does not apply a late usage result to an evicted and recreated conversation", async () => {
    let finishUsage!: (response: Response) => void;
    const pending = new Promise<Response>((resolve) => {
      finishUsage = resolve;
    });
    const readUsage = vi.fn().mockReturnValueOnce(pending).mockReturnValue(usage("conv_usage", 8));
    routeUsage("conv_usage", readUsage);
    await useChatStore.getState().switchTo("conv_usage");
    releaseConversation("conv_usage");
    await useChatStore.getState().switchTo("conv_other");
    await useChatStore.getState().switchTo("conv_usage");
    await tick();
    expect(useChatStore.getState().sessionCostUsd).toBe(8);

    finishUsage(usage("conv_usage", 3.5));
    await tick();

    expect(useChatStore.getState().sessionCostUsd).toBe(8);
  });

  it.each([undefined, true])(
    "uses included snapshot usage without another request (%s)",
    async (included) => {
      const readUsage = vi.fn(() => usage("conv_usage", 99));
      routeUsage(
        "conv_usage",
        readUsage,
        snapshot("conv_usage", { usage_included: included, total_cost_usd: 3.5 }),
      );

      await useChatStore.getState().switchTo("conv_usage");
      await tick();

      expect(useChatStore.getState().sessionCostUsd).toBe(3.5);
      expect(readUsage).not.toHaveBeenCalled();
    },
  );
});

describe("chatStore — switchTo", () => {
  it("hydrates blocks from the session snapshot when switching to a real conv id", async () => {
    const items: ConversationItem[] = [
      userMessage("resp_1", "hello"),
      assistantMessage("resp_1", "hi there"),
    ];
    seedSession("conv_abc", items);

    await useChatStore.getState().switchTo("conv_abc");

    const state = useChatStore.getState();
    expect(state.conversationId).toBe("conv_abc");
    expect(state.blocks.length).toBe(2);
    expect(state.blocks[0]!.type).toBe("user_message");
    expect(state.blocks[1]!.type).toBe("text_done");
    const user = state.blocks[0] as UserMessageBlock;
    expect(user.content).toEqual([{ type: "input_text", text: "hello" }]);
    expect(state.loadingConversation).toBe(false);
    expect(state.conversationLoadError).toBeNull();
  });

  it("settles a shell in a stale pending snapshot by its persisted identity", async () => {
    const id = "conv_shell_bind";
    seedSession(id, [
      {
        id: "shell",
        response_id: "resp_shell",
        status: "completed",
        type: "terminal_command",
        kind: "input",
        input: "ls",
        submission: { pending_id: "pending_shell" },
      },
    ]);
    const content = [{ type: "input_text", text: "!ls" }];
    sessionPendingInputs.set(id, [
      { pending_id: "pending_shell", content },
      { pending_id: "pending_later", content },
    ]);
    await useChatStore.getState().switchTo(id);
    expect(useChatStore.getState().pendingUserMessages.map((p) => p.tempId)).toEqual([
      "pending_later",
    ]);
  });

  it("paints a backgrounded conversation instantly from its live entry, no rebind", async () => {
    // The feature: switching away no longer tears the stream down, so switching
    // back paints from the retained entry without a hydrating placeholder or a
    // stream re-open. A background snapshot check revalidates the paint (see
    // the stale-revisit test below), but the paint itself never waits on it.
    seedSession("conv_a", [userMessage("resp_a", "in a")]);
    seedSession("conv_b", [userMessage("resp_b", "in b")]);

    await useChatStore.getState().switchTo("conv_a");
    expect(useChatStore.getState().blocks).toHaveLength(1);
    const streamOpens = () =>
      fetchMock.mock.calls.filter(([input]) => String(input).includes("/stream")).length;
    const opensAfterA = streamOpens();

    await useChatStore.getState().switchTo("conv_b");
    const opensAfterB = streamOpens();

    await useChatStore.getState().switchTo("conv_a");
    // Painted from the live entry the moment switchTo returns: conv_a's
    // transcript is right there, with no hydrating placeholder.
    expect(useChatStore.getState().conversationId).toBe("conv_a");
    expect(useChatStore.getState().blocks).toHaveLength(1);
    expect(useChatStore.getState().loadingConversation).toBe(false);
    // And no stream was re-opened to get it — the retained pump is reused.
    expect(streamOpens()).toBe(opensAfterB);
    expect(opensAfterB).toBe(opensAfterA + 1); // only conv_b's first bind opened one

    // The background revalidation must not duplicate the already-painted
    // transcript (itemId dedupe): still exactly one block after it settles.
    await tick();
    await tick();
    expect(useChatStore.getState().blocks).toHaveLength(1);
  });

  it("reloads a replaced conversation in place only when it is on screen", async () => {
    seedSession("conv_background", [userMessage("resp_bg", "background prompt")]);
    seedSession("conv_open", [userMessage("resp_old", "first prompt")]);
    await useChatStore.getState().switchTo("conv_background");
    await useChatStore.getState().switchTo("conv_open");

    await reloadConversation("conv_background");
    expect(useChatStore.getState().conversationId).toBe("conv_open");
    expect(conversationRegistry.peek("conv_background")).toBeUndefined();

    seedSession("conv_open", [
      userMessage("resp_new_1", "first prompt"),
      userMessage("resp_new_2", "follow-up"),
    ]);
    conversationRegistry.peek("conv_open")!.setState({
      pendingUserMessages: [
        { tempId: "pend_unsent", content: [{ type: "input_text", text: "not acknowledged yet" }] },
      ],
    });
    await reloadConversation("conv_open");
    expect(useChatStore.getState().conversationId).toBe("conv_open");
    expect(useChatStore.getState().pendingUserMessages.map((p) => p.tempId)).toEqual([
      "pend_unsent",
    ]);
    const contents = useChatStore
      .getState()
      .blocks.map((block) => (block as UserMessageBlock).content);
    expect(contents).toEqual([
      [{ type: "input_text", text: "first prompt" }],
      [{ type: "input_text", text: "follow-up" }],
    ]);
  });

  it("stamps a background session's runner launch without touching the open conversation", async () => {
    seedSession("conv_cell", []);
    seedSession("conv_open", []);
    await useChatStore.getState().switchTo("conv_cell");
    await useChatStore.getState().switchTo("conv_open");

    useChatStore.getState().markRunnerLaunched("conv_cell");

    expect(conversationRegistry.peek("conv_cell")!.getState().runnerLaunchedAt).toEqual(
      expect.any(Number),
    );
    expect(conversationRegistry.peek("conv_open")!.getState().runnerLaunchedAt).toBeNull();
    expect(useChatStore.getState().conversationId).toBe("conv_open");
    expect(useChatStore.getState().runnerLaunchedAt).toBeNull();
  });

  it("scopes the background-task pill state to the active conversation", async () => {
    seedSession("conv_with_task", []);
    seedSession("conv_empty", []);

    await useChatStore.getState().switchTo("conv_with_task");
    handleSessionEvent({
      type: "session_status",
      conversationId: "conv_with_task",
      status: "idle",
      backgroundTaskCount: 1,
      backgroundTasks: [{ description: "Wait for CI" }],
    });
    expect(useChatStore.getState().backgroundTaskCount).toBe(1);

    await useChatStore.getState().switchTo("conv_empty");
    expect(useChatStore.getState().backgroundTaskCount).toBe(0);

    await useChatStore.getState().switchTo("conv_with_task");
    expect(useChatStore.getState().backgroundTaskCount).toBe(1);
    expect(useChatStore.getState().backgroundTasks).toEqual([{ description: "Wait for CI" }]);
  });

  it("restores the background agents a waiting snapshot names", async () => {
    seedSession("conv_waiting_agent", []);
    const routed = fetchMock.getMockImplementation()!;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      if (
        String(input).split("?")[0] === "/v1/sessions/conv_waiting_agent" &&
        (init?.method ?? "GET") === "GET"
      ) {
        return mockResponse({
          id: "conv_waiting_agent",
          agent_id: "agent_xyz",
          // The server's wire shape for the hold: collapsed status plus the agents.
          status: "running",
          background_agents: [{ id: "a1", type: "subagent", description: "Audit" }],
          created_at: 0,
          items: [],
        });
      }
      return routed(input, init);
    });

    await useChatStore.getState().switchTo("conv_waiting_agent");

    const state = useChatStore.getState();
    expect(state.sessionStatus).toBe("waiting");
    expect(state.backgroundAgents).toEqual([{ id: "a1", type: "subagent", description: "Audit" }]);
    // The turn is over, so the composer sends rather than queueing.
    expect(state.status).toBe("idle");
  });

  it("revalidates a retained live conversation on revisit, recovering items its stream never delivered", async () => {
    // The stale-revisit bug: a session stream can be open yet deliver nothing
    // (on a sharded deployment an unkeyed open routes to the wrong replica and
    // silently misses every event). The retained entry then never learns about
    // committed items, and — because the entry still counts as live — a revisit
    // used to paint the stale transcript and skip the refetch entirely, leaving
    // a finished sub-agent's conversation empty until a full page reload.
    seedSession("conv_child", []);
    seedSession("conv_parent", [userMessage("resp_p", "dispatch the worker")]);

    // Visit the child while it has no committed items; its stream stays open
    // but delivers nothing (the default mock — an eventless live tail).
    await useChatStore.getState().switchTo("conv_child");
    expect(useChatStore.getState().blocks).toHaveLength(0);

    // Return to the parent; the child entry stays retained and "live".
    await useChatStore.getState().switchTo("conv_parent");

    // The child finishes server-side: its reply commits as an item, but the
    // eventless stream never tells the entry about it.
    seedSession("conv_child", [assistantMessage("resp_w", "Worker result ready.")]);

    // Revisit the child: paint is instant (stale), then the background
    // revalidation fetches the committed snapshot and splices the reply in —
    // no page reload, no rebind.
    await useChatStore.getState().switchTo("conv_child");
    await vi.waitFor(() => {
      const texts = useChatStore
        .getState()
        .blocks.filter((b): b is TextDone => b.type === "text_done")
        .map((b) => b.fullText);
      expect(texts).toContain("Worker result ready.");
    });
  });

  it("shares snapshot completion tombstones with a retained live stream", async () => {
    const sink = pushableStream();
    seedSession("conv_native_revisit", []);
    seedSession("conv_other", []);
    const base = fetchMock.getMockImplementation()!;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/sessions/conv_native_revisit/stream") {
        return mockResponse(null, { bodyStream: sink.stream });
      }
      return base(input, init);
    });

    await useChatStore.getState().switchTo("conv_native_revisit");
    sink.push(
      sse("response.output_text.delta", {
        delta: "stale preview",
        message_id: "message_revisit",
        index: 0,
      }),
    );
    await tick();
    expect(useChatStore.getState().blocks.map((block) => block.ctx.itemId)).toContain(
      "live:message_revisit",
    );

    await useChatStore.getState().switchTo("conv_other");
    const completed = assistantMessage("resp_revisit", "authoritative", "message_revisit");
    seedSession("conv_native_revisit", [completed]);

    await useChatStore.getState().switchTo("conv_native_revisit");
    await vi.waitFor(() => {
      expect(useChatStore.getState().blocks.map((block) => block.ctx.itemId)).toEqual([
        completed.id,
      ]);
    });

    sink.push(
      sse("response.output_text.delta", {
        delta: "late preview",
        message_id: "message_revisit",
        index: 1,
      }),
    );
    await tick();
    expect(useChatStore.getState().blocks.map((block) => block.ctx.itemId)).toEqual([completed.id]);
  });

  it("commits a message sent in a backgrounded conversation, in transcript order", async () => {
    // End-to-end version of the interleaving regression, through the real pump.
    //
    // The renderer appends `pendingUserMessages` AFTER committed `blocks`
    // (ChatPage's `mergePendingBubbles`), so an optimistic bubble is always
    // visually last. That is correct while it is in flight, and becomes a bug if
    // it never commits: `session.input.consumed` is the ONLY thing that promotes
    // it into `blocks`. Drop that event for a background conversation and the
    // user message stays pinned below assistant output that arrived after it —
    // which reads as scrambled ordering when the user switches back.
    const sink = pushableStream();
    seedSession("conv_bgsend", []);
    seedSession("conv_other", []);
    const base = fetchMock.getMockImplementation()!;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/sessions/conv_bgsend/stream")
        return mockResponse(null, { bodyStream: sink.stream });
      return base(input, init);
    });

    await useChatStore.getState().switchTo("conv_bgsend");
    await useChatStore.getState().send("hello from bg", "agent_xyz");
    // Optimistic bubble is pending: nothing committed yet.
    expect(useChatStore.getState().pendingUserMessages).toHaveLength(1);

    // The user navigates away; conv_bgsend keeps its stream.
    await useChatStore.getState().switchTo("conv_other");

    // The runner commits the message, then streams its reply — the order the
    // user should see on return.
    sink.push(
      sse("session.input.consumed", {
        // Nested envelope, as the server sends it (see `parseEvent`).
        data: {
          item_id: "item_bg_user",
          type: "message",
          data: { role: "user", content: [{ type: "input_text", text: "hello from bg" }] },
        },
      }),
    );
    sink.push(sse("response.created", { id: "resp_bg", status: "in_progress", output: [] }));
    // Past the reducer's flush threshold so the text lands as a block.
    sink.push(sse("response.output_text.delta", { delta: `${"z".repeat(34)} ` }));
    await tick();
    await tick();

    // Back to the backgrounded conversation.
    await useChatStore.getState().switchTo("conv_bgsend");
    const state = useChatStore.getState();

    // The bubble was promoted, so nothing trails the transcript...
    expect(state.pendingUserMessages).toEqual([]);
    // ...and the user message sits BEFORE the assistant reply that followed it.
    const kinds = state.blocks.map((b) => b.type);
    expect(kinds[0]).toBe("user_message");
    expect(state.blocks[0]!.ctx.itemId).toBe("item_bg_user");
    expect(kinds.slice(1)).not.toContain("user_message");

    sink.close();
  });

  it("re-binds a retained conversation whose stream ended, instead of painting it stale", async () => {
    // Registry membership alone does not mean "current". A clean server close
    // (`[DONE]`) ends the pump for good and clears `abortController`, but does
    // not release the entry — so treating "has an entry" as live meant returning
    // to the conversation repainted whatever it held when the stream died and
    // never reopened it: permanently stale until the next send.
    const sink = pushableStream();
    seedSession("conv_dead", [userMessage("resp_d", "first")]);
    seedSession("conv_away", []);
    const base = fetchMock.getMockImplementation()!;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/sessions/conv_dead/stream")
        return mockResponse(null, { bodyStream: sink.stream });
      return base(input, init);
    });

    await useChatStore.getState().switchTo("conv_dead");
    expect(useChatStore.getState().blocks).toHaveLength(1);

    // The server closes the stream deliberately; the pump stops for good.
    sink.push("data: [DONE]\n\n");
    sink.close();
    await tick();
    await tick();
    expect(conversationRegistry.peek("conv_dead")!.getState().abortController).toBeNull();

    await useChatStore.getState().switchTo("conv_away");
    // Meanwhile the conversation gained an item the dead stream never delivered.
    seedSession("conv_dead", [
      userMessage("resp_d", "first"),
      assistantMessage("resp_d", "second"),
    ]);

    await useChatStore.getState().switchTo("conv_dead");
    // Re-bound: the fresh snapshot is here, exactly once.
    expect(useChatStore.getState().blocks).toHaveLength(2);
    expect(useChatStore.getState().blocks.map((b) => b.type)).toEqual([
      "user_message",
      "text_done",
    ]);
    expect(useChatStore.getState().abortController).not.toBeNull();
  });

  it("keeps an unsent bubble when re-binding a conversation whose stream died", async () => {
    // The re-bind starts from a clean entry so the snapshot can't duplicate a
    // stale transcript — but a send the server never acknowledged exists nowhere
    // else, so dropping the entry wholesale would lose the user's message.
    seedSession("conv_rebind_keep", []);
    await useChatStore.getState().switchTo("conv_rebind_keep");
    const entry = conversationRegistry.peek("conv_rebind_keep")!;
    // A dead stream (cleared controller) holding an unsettled optimistic bubble.
    entry.setState({
      abortController: null,
      pendingUserMessages: [{ tempId: "pend_keep", content: [{ type: "input_text", text: "hi" }] }],
    });
    await useChatStore.getState().switchTo(null);

    await useChatStore.getState().switchTo("conv_rebind_keep");

    expect(useChatStore.getState().pendingUserMessages.map((p) => p.tempId)).toEqual(["pend_keep"]);
  });

  it("reconciles a backgrounded conversation's stale approval card on tab focus", async () => {
    // `bindStream` registers a visibilitychange reconcile per stream, so every
    // LIVE conversation gets one — not just the visible one. Gating the apply on
    // the active conversation made a background reconcile fetch the snapshot and
    // then discard it, leaving a card that was answered elsewhere stuck pending
    // until a page refresh.
    seedSession("conv_vis_elic", []);
    seedPendingElicitations("conv_vis_elic", [
      {
        type: "response.elicitation_request",
        elicitation_id: "elic_vis",
        params: {
          mode: "form",
          message: "Approve while hidden?",
          phase: "tool_call_approval",
          policy_name: "test_policy",
          content_preview: "",
        },
      },
    ]);
    seedSession("conv_vis_other", []);

    await useChatStore.getState().switchTo("conv_vis_elic");
    const cardOf = (id: string) =>
      conversationRegistry
        .peek(id)!
        .getState()
        .blocks.filter((b): b is ElicitationBlock => b.type === "elicitation");
    expect(cardOf("conv_vis_elic")[0]!.status).toBe("pending");

    // Background it, then the prompt is answered on another surface.
    saveRegionDraft("elic_vis");
    await useChatStore.getState().switchTo("conv_vis_other");
    seedPendingElicitations("conv_vis_elic", []);

    // Tab regains focus: every live stream's listener reconciles.
    document.dispatchEvent(new Event("visibilitychange"));
    await tick();
    await tick();

    const reconciled = cardOf("conv_vis_elic");
    expect(reconciled).toHaveLength(1);
    expect(reconciled[0]!.status).toBe("responded");
    expect(reconciled[0]!.response).toEqual({ action: "auto_resolved" });
    expect(getAskUserQuestionDraft("elic_vis", regionSignature)).toBeDefined();
  });

  it("does not abort a conversation's stream when switching away", async () => {
    const sink = pushableStream();
    seedSession("conv_a", []);
    seedSession("conv_b", []);
    const base = fetchMock.getMockImplementation()!;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/sessions/conv_a/stream")
        return mockResponse(null, { bodyStream: sink.stream });
      return base(input, init);
    });

    await useChatStore.getState().switchTo("conv_a");
    const aController = useChatStore.getState().abortController;
    expect(aController).not.toBeNull();

    await useChatStore.getState().switchTo("conv_b");
    // conv_a keeps pumping in the background — that is the whole point.
    expect(aController!.signal.aborted).toBe(false);

    sink.close();
  });

  it("keeps each conversation's transcript separate across switches", async () => {
    seedSession("conv_a", [userMessage("resp_a", "in a")]);
    seedSession("conv_b", [userMessage("resp_b", "in b"), assistantMessage("resp_b", "reply b")]);

    await useChatStore.getState().switchTo("conv_a");
    await useChatStore.getState().switchTo("conv_b");
    expect(useChatStore.getState().blocks).toHaveLength(2);
    await useChatStore.getState().switchTo("conv_a");
    expect(useChatStore.getState().blocks).toHaveLength(1);
  });

  it("hydrates pendingUserMessages from the snapshot's pending_inputs (native rebind)", async () => {
    // The core fix: a native web message that hasn't round-tripped
    // through the transcript yet is replayed by the server in
    // pending_inputs. switchTo (which resets pendingUserMessages) must
    // re-hydrate the optimistic bubble from it — otherwise navigating
    // away and back loses the message until it persists.
    seedSession("conv_native", []);
    seedPendingInputs("conv_native", [
      { pending_id: "pending_srv1", content: [{ type: "input_text", text: "queued msg" }] },
      {
        pending_id: "pending_loop",
        content: [{ type: "input_text", text: "check CI" }],
        origin: "loop",
      },
    ]);

    await useChatStore.getState().switchTo("conv_native");

    const state = useChatStore.getState();
    // Keyed by the server pending id so a later consumed event drops it
    // by id, and content is replayed verbatim so the bubble renders. Marked
    // replayed: the session accepted it, so it counts as the latest request.
    expect(state.pendingUserMessages).toEqual([
      {
        tempId: "pending_srv1",
        content: [{ type: "input_text", text: "queued msg" }],
        replayed: true,
      },
      {
        tempId: "pending_loop",
        content: [{ type: "input_text", text: "check CI" }],
        replayed: true,
        origin: "loop",
      },
    ]);
  });

  it.each([
    [[{ pending_id: "pending_first", content: [{ type: "input_text", text: "first" }] }], true],
    [[], false],
  ])(
    "a reopened tab sends follow-ups to the server while a ready startup has saved inputs (%#)",
    async (pendingInputs, durable) => {
      seedSession("conv_native", []);
      sessionLabels.set("conv_native", { "omnigent.startup": "ready" });
      seedPendingInputs("conv_native", pendingInputs);

      await useChatStore.getState().switchTo("conv_native");
      useChatStore.setState({ sessionStatus: "running" });
      useChatStore.getState().enqueueMessage("reopened follow-up");
      await tick();

      const posts = fetchMock.mock.calls.filter(
        ([url, init]) => String(url).endsWith("/events") && init?.method === "POST",
      );
      expect(useChatStore.getState().startupPending).toBe(durable);
      expect(posts).toHaveLength(durable ? 1 : 0);
      expect(useChatStore.getState().queuedMessages).toHaveLength(durable ? 0 : 1);
    },
  );

  it("drops a snapshot pending_input whose message already committed (no resume re-inject)", async () => {
    // Regression: a native pending_inputs entry whose message DID
    // round-trip into history (or a ghost the TUI never accepted that
    // lingers until its server-side TTL) must NOT replay as a second
    // bubble on a cold-load resume — that is the "initial prompt got
    // re-injected on resume" report. The committed item is the single
    // source of truth; the stale pending copy is dropped.
    seedSession("conv_native", [userMessage("resp1", "the initial prompt")]);
    seedPendingInputs("conv_native", [
      {
        pending_id: "pending_stale",
        content: [{ type: "input_text", text: "the initial prompt" }],
      },
      {
        pending_id: "pending_live",
        content: [{ type: "input_text", text: "a genuinely queued msg" }],
      },
    ]);

    await useChatStore.getState().switchTo("conv_native");

    // Only the not-yet-committed entry survives; the one already in
    // history is dropped so the message renders exactly once.
    expect(useChatStore.getState().pendingUserMessages).toEqual([
      {
        tempId: "pending_live",
        content: [{ type: "input_text", text: "a genuinely queued msg" }],
        replayed: true,
      },
    ]);
  });

  it("keeps a pending_input matching a committed message that the transcript reformatted", async () => {
    // The native transcript can prepend markers/blockquotes, so the
    // committed text is a superset of the POSTed text. Containment (not
    // equality) still dedupes it, so the optimistic bubble doesn't
    // double up with the reformatted committed copy.
    seedSession("conv_native", [userMessage("resp1", "[Attached: a.png]\n\nthe initial prompt")]);
    seedPendingInputs("conv_native", [
      {
        pending_id: "pending_stale",
        content: [{ type: "input_text", text: "the initial prompt" }],
      },
    ]);

    await useChatStore.getState().switchTo("conv_native");

    expect(useChatStore.getState().pendingUserMessages).toEqual([]);
  });

  it("keeps an image-only pending_input that has no text to dedupe on", async () => {
    // An image-only message carries no text, so it can't be matched
    // against committed history. It must be kept — dropping it would
    // lose the user's upload bubble on resume.
    seedSession("conv_native", [userMessage("resp1", "some committed text")]);
    seedPendingInputs("conv_native", [
      {
        pending_id: "pending_img",
        content: [{ type: "input_image", file_id: "file_xyz", filename: "a.png" }],
      },
    ]);

    await useChatStore.getState().switchTo("conv_native");

    expect(useChatStore.getState().pendingUserMessages).toEqual([
      {
        tempId: "pending_img",
        content: [{ type: "input_image", file_id: "file_xyz", filename: "a.png" }],
        replayed: true,
      },
    ]);
  });

  // The session.status handler keys off isNativeTerminalSession to decide
  // whether to clear the optimistic bubble on idle (see that handler's
  // test). It must be true for every registered native wrapper and false otherwise,
  // or the host-restart "bubble disappears" fix mis-fires.
  // ``isNativeTerminalSession`` gates the optimistic-bubble clear; the companion
  // ``nativeVendorOwnsModel`` hides the composer model/effort chip for native
  // wrappers whose model is chosen inside the vendor TUI (qwen/goose/pi/cursor/
  // opencode) — claude/codex keep it (they expose an Omnigent model picker).
  it.each([
    ["claude-code-native-ui", true, false],
    ["codex-native-ui", true, false],
    ["pi-native-ui", true, true],
    ["qwen-native-ui", true, true],
    ["goose-native-ui", true, true],
    ["some-other-wrapper", false, false],
    [null, false, false],
  ])(
    "switchTo derives native flags from wrapper=%s",
    async (wrapper, expectedNative, expectedVendorOwnsModel) => {
      seedSession("conv_wrap", []);
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        if (url.split("?")[0] === "/v1/sessions/conv_wrap" && (init?.method ?? "GET") === "GET") {
          return mockResponse({
            id: "conv_wrap",
            agent_id: "agent_xyz",
            status: "idle",
            created_at: 0,
            items: [],
            labels: wrapper === null ? {} : { "omnigent.wrapper": wrapper },
          });
        }
        return defaultFetchHandler(input, init);
      });

      await useChatStore.getState().switchTo("conv_wrap");

      expect(useChatStore.getState().isNativeTerminalSession).toBe(expectedNative);
      expect(useChatStore.getState().nativeVendorOwnsModel).toBe(expectedVendorOwnsModel);
    },
  );

  it.each([
    ["nessie", undefined, "Nessie ran into an error during this turn."],
    [
      "Release Reviewer (fork ag_copy)",
      undefined,
      "Release Reviewer ran into an error during this turn.",
    ],
    ["claude-native-ui", "Usage limit reached", "Usage limit reached"],
  ])(
    "hydrates a failed session headline for agent_name=%s, title=%s",
    async (agentName, title, expectedTitle) => {
      seedSession("conv_named_error", []);
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        if (
          url.split("?")[0] === "/v1/sessions/conv_named_error" &&
          (init?.method ?? "GET") === "GET"
        ) {
          return mockResponse({
            id: "conv_named_error",
            agent_id: "ag_custom",
            agent_name: agentName,
            status: "failed",
            created_at: 0,
            items: [],
            last_task_error: {
              code: "executor_error",
              message: "The turn failed.",
              agent_name: agentName,
              title,
            },
          });
        }
        return defaultFetchHandler(input, init);
      });

      await useChatStore.getState().switchTo("conv_named_error");

      expect(useChatStore.getState().boundAgentName).toBe(agentName);
      expect(useChatStore.getState().blocks.find((block) => block.type === "error")).toMatchObject({
        title: expectedTitle,
        code: "executor_error",
        message: "The turn failed.",
      });
    },
  );

  it.each(["claude-native-ui", undefined])(
    "does not attribute an old snapshot error to the new binding (saved name=%s)",
    async (failureAgentName) => {
      seedSession("conv_switched_error", []);
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input).split("?")[0];
        if (url === "/v1/sessions/conv_switched_error" && (init?.method ?? "GET") === "GET") {
          return mockResponse({
            id: "conv_switched_error",
            agent_id: "ag_codex",
            agent_name: "codex-native-ui",
            status: "failed",
            created_at: 0,
            items: [],
            last_task_error: {
              code: "native_turn_error",
              message: "Claude's original diagnostic.",
              agent_name: failureAgentName,
            },
          });
        }
        return defaultFetchHandler(input, init);
      });

      await useChatStore.getState().switchTo("conv_switched_error");

      expect(useChatStore.getState().boundAgentName).toBe("codex-native-ui");
      const error = useChatStore.getState().blocks.find((block) => block.type === "error");
      expect(error?.message).toBe("Claude's original diagnostic.");
      expect(error?.title).toBe(
        failureAgentName ? "Claude Code ran into an error during this turn." : undefined,
      );
    },
  );

  it("refetches the session snapshot even when a stale cached session exists", async () => {
    client.setQueryData(["session", "conv_abc"], {
      id: "conv_abc",
      agentId: "agent_xyz",
      status: "idle",
      createdAt: 0,
      items: [userMessage("resp_old", "stale cached message")],
    });
    seedSession("conv_abc", [userMessage("resp_new", "fresh server message")]);

    await useChatStore.getState().switchTo("conv_abc");

    const sessionFetches = fetchMock.mock.calls.filter(
      ([u, init]) =>
        String(u).split("?")[0] === "/v1/sessions/conv_abc" && (init?.method ?? "GET") === "GET",
    );
    // One GET proves bindStream refetched instead of trusting the
    // pre-populated React Query session cache.
    expect(sessionFetches).toHaveLength(1);
    expect(String(sessionFetches[0]?.[0])).toContain("refresh_state=true");

    const blocks = useChatStore.getState().blocks;
    // The server snapshot has one message; seeing any other count would
    // mean stale cached data was reused or hydration duplicated blocks.
    expect(blocks).toHaveLength(1);
    expect((blocks[0] as UserMessageBlock).content).toEqual([
      { type: "input_text", text: "fresh server message" },
    ]);
  });

  it("hydrates from paginated session items instead of the capped session snapshot", async () => {
    const fullItems: ConversationItem[] = [
      userMessage("resp_1", "first user"),
      assistantMessage("resp_1", "first assistant"),
      userMessage("resp_2", "second user"),
      assistantMessage("resp_2", "second assistant"),
    ];
    seedSessionSnapshot("conv_long", [assistantMessage("resp_2", "snapshot tail only")]);
    seedSessionItems("conv_long", fullItems);

    await useChatStore.getState().switchTo("conv_long");

    const blocks = useChatStore.getState().blocks;
    expect(blocks).toHaveLength(4);
    expect((blocks[0] as UserMessageBlock).content).toEqual([
      { type: "input_text", text: "first user" },
    ]);
    expect(blocks[1]).toMatchObject({ type: "text_done", fullText: "first assistant" });
    expect((blocks[2] as UserMessageBlock).content).toEqual([
      { type: "input_text", text: "second user" },
    ]);
    expect(blocks[3]).toMatchObject({ type: "text_done", fullText: "second assistant" });
    expect(useChatStore.getState().hasMoreHistory).toBe(false);
  });

  it("hydrates pending elicitations from the session snapshot after refresh", async () => {
    seedSession("conv_waiting", [userMessage("resp_1", "please do risky thing")]);
    seedPendingElicitations("conv_waiting", [
      {
        type: "response.elicitation_request",
        elicitation_id: "elicit_waiting",
        params: {
          mode: "form",
          message: "Codex wants to run **date**",
          requestedSchema: null,
          phase: "codex_command_approval",
          policy_name: "codex_native_command_approval",
          content_preview: "date",
          command: "date",
          cwd: "/tmp/workspace",
          reason: "needs current time",
          target_session_id: "conv_child_waiting",
        },
      },
    ]);

    await useChatStore.getState().switchTo("conv_waiting");

    const blocks = useChatStore.getState().blocks;
    const elicitation = blocks.find(
      (b): b is ElicitationBlock =>
        b.type === "elicitation" && b.elicitationId === "elicit_waiting",
    );
    expect(elicitation).toBeDefined();
    expect(elicitation?.status).toBe("pending");
    expect(elicitation?.targetSessionId).toBe("conv_child_waiting");
    expect(elicitation?.message).toBe("Codex wants to run **date**");
    expect(elicitation?.codexCommand).toEqual({
      command: "date",
      cwd: "/tmp/workspace",
      reason: "needs current time",
      execPolicyAmendment: null,
    });

    await useChatStore.getState().submitApproval("elicit_waiting", "accept");

    const childCalls = fetchMock.mock.calls.filter(([u]) =>
      String(u).endsWith("/v1/sessions/conv_child_waiting/elicitations/elicit_waiting/resolve"),
    );
    const parentCalls = fetchMock.mock.calls.filter(([u]) =>
      String(u).endsWith("/v1/sessions/conv_waiting/elicitations/elicit_waiting/resolve"),
    );
    expect(childCalls).toHaveLength(1);
    expect(parentCalls).toHaveLength(0);
  });

  it("hydrates pending elicitations even when the stream response stalls", async () => {
    seedSession("conv_waiting", [userMessage("resp_1", "please do risky thing")]);
    seedPendingElicitations("conv_waiting", [
      {
        type: "response.elicitation_request",
        elicitation_id: "elicit_waiting",
        params: {
          mode: "form",
          message: "Approve stalled stream command?",
          requestedSchema: null,
          phase: "codex_command_approval",
          policy_name: "codex_native_command_approval",
          content_preview: "date",
          command: "date",
          cwd: "/tmp/workspace",
          reason: "needs current time",
        },
      },
    ]);
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.match(/\/v1\/sessions\/[^/]+\/stream$/)) {
        return new Promise<Response>((_, reject) => {
          init?.signal?.addEventListener(
            "abort",
            () => reject(new DOMException("aborted", "AbortError")),
            { once: true },
          );
        });
      }
      return defaultFetchHandler(input, init);
    });

    await Promise.race([
      useChatStore.getState().switchTo("conv_waiting"),
      new Promise<never>((_, reject) => {
        setTimeout(() => reject(new Error("switchTo timed out waiting for stalled stream")), 200);
      }),
    ]);

    const elicitation = useChatStore
      .getState()
      .blocks.find(
        (b): b is ElicitationBlock =>
          b.type === "elicitation" && b.elicitationId === "elicit_waiting",
      );
    expect(elicitation?.status).toBe("pending");
    expect(elicitation?.message).toBe("Approve stalled stream command?");
  });

  it("replaces an answered question card with the copy hydration rebuilt", async () => {
    // The user answered a question live; the tool call it gated then
    // persisted, so a rebind's hydration rebuilds the same card from the
    // items. Both copies rendering would show the exchange twice — and
    // they can't pair on ids, since the live elicitation id is never
    // persisted.
    const questions = {
      questions: [
        { question: "Which library?", options: [{ label: "date-fns" }], multiSelect: false },
      ],
    };
    seedSession("conv_answered", [userMessage("resp_1", "pick one")]);
    await useChatStore.getState().switchTo("conv_answered");
    useChatStore.setState((s) => ({
      blocks: [
        ...s.blocks,
        {
          type: "elicitation",
          ctx: { agent: null, depth: 0, turn: 0, timestamp: 0, responseId: "resp_1", itemId: null },
          elicitationId: "elicit_claude_native_deadbeef",
          message: "Claude wants to call **AskUserQuestion**",
          phase: "pre_tool_use",
          policyName: "claude_native_permission",
          contentPreview: "",
          requestedSchema: {},
          status: "responded",
          response: { action: "accept", content: { "Which library?": "date-fns" } },
          askUserQuestion: questions,
        } satisfies ElicitationBlock,
      ],
    }));
    seedSession("conv_answered", [
      userMessage("resp_1", "pick one"),
      {
        id: "fc_ask",
        response_id: "resp_1",
        type: "function_call",
        status: "completed",
        name: "AskUserQuestion",
        arguments: JSON.stringify(questions),
        call_id: "call_ask",
      },
      {
        id: "fco_ask",
        response_id: "resp_1",
        type: "function_call_output",
        status: "completed",
        call_id: "call_ask",
        output: 'Your questions have been answered: "Which library?"="date-fns".',
      },
    ]);

    // The stream died (idle disconnect): the send-triggered rebind
    // re-hydrates the window alongside the live blocks.
    useChatStore.setState({ abortController: null });
    await useChatStore.getState().send("thanks", "agent_xyz");

    const cards = useChatStore
      .getState()
      .blocks.filter((b): b is ElicitationBlock => b.type === "elicitation");
    expect(cards).toHaveLength(1);
    expect(cards[0]!.ctx.itemId).toBe("fc_ask:answer");
  });

  it("hydrates only the initial window and flags that older history remains", async () => {
    // Longer than the initial window so the loaded window is a strict subset.
    const total = INITIAL_WINDOW_ITEMS + OLDER_HISTORY_PAGE_ITEMS + 5;
    const fullItems = Array.from({ length: total }, (_, idx) =>
      userMessage(`resp_${idx.toString().padStart(4, "0")}`, `message ${idx}`),
    );
    seedSessionSnapshot("conv_big", fullItems.slice(-INITIAL_WINDOW_ITEMS));
    seedSessionItems("conv_big", fullItems);

    await useChatStore.getState().switchTo("conv_big");

    const state = useChatStore.getState();
    // Only the initial window is hydrated. If bind regressed to loading the
    // whole transcript this would be `total` — the slow-open bug this
    // windowing fixes.
    expect(state.blocks).toHaveLength(INITIAL_WINDOW_ITEMS);
    // Newest item is the last block: proves we fetched the tail
    // (order=desc) and reversed to chronological, not the convo head.
    expect(state.blocks.at(-1)).toMatchObject({
      type: "user_message",
      ctx: { itemId: `msg_resp_${(total - 1).toString().padStart(4, "0")}_user` },
    });
    // Older items remain, so scroll-up loading is armed. `false` here
    // would strand the user with no way to reach earlier turns.
    expect(state.hasMoreHistory).toBe(true);
    // Exactly ONE request on bind. More than one means the open resumed
    // fetching history the reader never asked for.
    const itemFetches = fetchMock.mock.calls.filter(([u]) =>
      String(u).startsWith("/v1/sessions/conv_big/items"),
    );
    expect(itemFetches).toHaveLength(1);
    expect(String(itemFetches[0]![0])).toContain("order=desc");
  });

  it.each([false, true])(
    "loadMoreHistory prepends the correct page (scoped pane: %s)",
    async (scoped) => {
      const total = INITIAL_WINDOW_ITEMS + OLDER_HISTORY_PAGE_ITEMS + 5;
      const fullItems = Array.from({ length: total }, (_, idx) =>
        userMessage(`resp_${idx.toString().padStart(4, "0")}`, `message ${idx}`),
      );
      seedSessionSnapshot("conv_big", fullItems.slice(-INITIAL_WINDOW_ITEMS));
      seedSessionItems("conv_big", fullItems);

      await useChatStore.getState().switchTo("conv_big");
      // Precondition: bind loaded exactly the initial window.
      expect(useChatStore.getState().blocks).toHaveLength(INITIAL_WINDOW_ITEMS);

      if (scoped) await useChatStore.getState().switchTo(null);
      await useChatStore.getState().loadMoreHistory(scoped ? "conv_big" : undefined);

      const state = conversationRegistry.peek("conv_big")!.getState();
      if (scoped) expect(useChatStore.getState().blocks).toHaveLength(0);
      // Window + one older page. A wrong older-page cursor — e.g. the pre-fix
      // bug that fetched the convo head — would yield the wrong count or
      // duplicate blocks.
      expect(state.blocks).toHaveLength(INITIAL_WINDOW_ITEMS + OLDER_HISTORY_PAGE_ITEMS);
      // The older page sits before the original, oldest item first. Its first
      // block is index `total - WINDOW - PAGE` (= 5): proves the prepend order
      // and the descending+after cursor math are correct.
      expect(state.blocks[0]).toMatchObject({
        type: "user_message",
        ctx: {
          itemId: `msg_resp_${(total - INITIAL_WINDOW_ITEMS - OLDER_HISTORY_PAGE_ITEMS)
            .toString()
            .padStart(4, "0")}_user`,
        },
      });
      // 5 still-older items remain, so more is flagged.
      expect(state.hasMoreHistory).toBe(true);
    },
  );

  it("applies a scroll-up page that resolves after navigating away and back", async () => {
    // This used to be "drops a stale page": navigating away destroyed the window
    // and re-hydrated it on return, so an in-flight cursor-relative page was
    // relative to a window that no longer existed. The conversation now keeps its
    // window across navigation, so the page is still valid when it lands and must
    // be applied rather than discarded.
    const total = INITIAL_WINDOW_ITEMS + OLDER_HISTORY_PAGE_ITEMS;
    const itemsA = Array.from({ length: total }, (_, idx) =>
      userMessage(`a_${idx.toString().padStart(4, "0")}`, `a ${idx}`),
    );
    seedSession("conv_a", itemsA);
    seedSession("conv_b", []);

    await useChatStore.getState().switchTo("conv_a");
    const windowIds = useChatStore.getState().blocks.map((b) => b.ctx.itemId);
    expect(windowIds).toHaveLength(INITIAL_WINDOW_ITEMS);

    // Hold the scroll-up page open across the navigation round trip.
    let releasePage: (() => void) | null = null;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (/\/v1\/sessions\/conv_a\/items\?.*after=/.test(url) && releasePage === null) {
        return new Promise<Response>((resolve) => {
          releasePage = () => resolve(defaultFetchHandler(input, init));
        });
      }
      return defaultFetchHandler(input, init);
    });

    const inFlight = useChatStore.getState().loadMoreHistory();
    await useChatStore.getState().switchTo("conv_b");
    await useChatStore.getState().switchTo("conv_a");
    releasePage!();
    await inFlight;

    const state = useChatStore.getState();
    // Prepended onto the window it was fetched against, which is still current.
    expect(state.blocks.map((b) => b.ctx.itemId)).toEqual([
      ...itemsA.slice(0, OLDER_HISTORY_PAGE_ITEMS).map((item) => item.id),
      ...windowIds,
    ]);
    expect(state.oldestItemId).toBe(itemsA[0]!.id);
    expect(state.hasMoreHistory).toBe(false);
    expect(state.loadingMoreHistory).toBe(false);
  });

  it("loadMoreHistory dedupes a page overlapping blocks kept across a rebind", async () => {
    const total = INITIAL_WINDOW_ITEMS + OLDER_HISTORY_PAGE_ITEMS * 2;
    const items = Array.from({ length: total }, (_, idx) =>
      userMessage(`r_${idx.toString().padStart(4, "0")}`, `r ${idx}`),
    );
    seedSession("conv_re", items);

    await useChatStore.getState().switchTo("conv_re");
    await useChatStore.getState().loadMoreHistory();
    expect(useChatStore.getState().blocks).toHaveLength(
      INITIAL_WINDOW_ITEMS + OLDER_HISTORY_PAGE_ITEMS,
    );

    // The stream died (idle disconnect): the send-triggered rebind
    // re-hydrates the newest window, resetting the cursor to its top while
    // the scrolled-up blocks stay rendered.
    useChatStore.setState({ abortController: null });
    await useChatStore.getState().send("hello again", "agent_xyz");
    expect(useChatStore.getState().oldestItemId).toBe(items.at(-INITIAL_WINDOW_ITEMS)!.id);

    // This page (older than the rewound cursor) fully overlaps the blocks
    // kept across the rebind — without itemId dedupe each would render twice.
    await useChatStore.getState().loadMoreHistory();
    expect(useChatStore.getState().blocks.map((b) => b.ctx.itemId)).toEqual(
      items.slice(OLDER_HISTORY_PAGE_ITEMS).map((item) => item.id),
    );

    // The cursor advanced through the overlap, so the oldest page loads next.
    await useChatStore.getState().loadMoreHistory();
    expect(useChatStore.getState().blocks.map((b) => b.ctx.itemId)).toEqual(
      items.map((item) => item.id),
    );
  });

  it("clears loadingMoreHistory when a rebind hydration voids the in-flight page", async () => {
    const total = INITIAL_WINDOW_ITEMS + OLDER_HISTORY_PAGE_ITEMS;
    const items = Array.from({ length: total }, (_, idx) =>
      userMessage(`lh_${idx.toString().padStart(4, "0")}`, `lh ${idx}`),
    );
    seedSession("conv_lh", items);

    await useChatStore.getState().switchTo("conv_lh");
    const windowIds = useChatStore.getState().blocks.map((b) => b.ctx.itemId);

    // Defer ONLY the scroll-up page; the rebind's cursorless fetches stay live.
    let releaseStalePage: (() => void) | null = null;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (/\/v1\/sessions\/conv_lh\/items\?.*after=/.test(url) && releaseStalePage === null) {
        return new Promise<Response>((resolve) => {
          releaseStalePage = () => resolve(defaultFetchHandler(input, init));
        });
      }
      return defaultFetchHandler(input, init);
    });

    const stalePage = useChatStore.getState().loadMoreHistory();
    expect(useChatStore.getState().loadingMoreHistory).toBe(true);

    // The stream died on idle; the send-triggered rebind hydration voids
    // the in-flight page (generation bump) while it is still unresolved.
    useChatStore.setState({ abortController: null });
    await useChatStore.getState().send("hello again", "agent_xyz");
    releaseStalePage!();
    await stalePage;

    // The voided page's stale early-return skips its own flag clear, so the
    // hydration must clear it — stuck true makes every future loadMoreHistory
    // no-op on the loadingMoreHistory guard (scroll-up dead permanently).
    expect(useChatStore.getState().loadingMoreHistory).toBe(false);

    // Scroll-up still works: the older page actually fetches and prepends.
    await useChatStore.getState().loadMoreHistory();
    expect(useChatStore.getState().blocks.map((b) => b.ctx.itemId)).toEqual([
      ...items.slice(0, OLDER_HISTORY_PAGE_ITEMS).map((item) => item.id),
      ...windowIds,
    ]);
  });

  it("keeps each conversation's own effort across a warm A→B→A switch", async () => {
    // `sessionReasoningEffort` is a single app-global sticky pick, so it cannot answer
    // "what is THIS conversation at" once a warm switch skips hydration: cold
    // opening B set it to B's value, and returning to still-live A mirrored no
    // effort field and returned without a bind — so A displayed B's effort.
    // `sessionReasoningEffort` is conversation-scoped, so each keeps its own.
    seedSession("conv_eff_a", []);
    seedSession("conv_eff_b", []);
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const path = url.split("?")[0];
      if (
        (path === "/v1/sessions/conv_eff_a" || path === "/v1/sessions/conv_eff_b") &&
        (init?.method ?? "GET") === "GET"
      ) {
        return mockResponse({
          id: path.split("/").pop(),
          agent_id: "agent_xyz",
          status: "idle",
          created_at: 0,
          items: [],
          labels: { "omnigent.wrapper": "claude-code-native-ui" },
          reasoning_effort: path.endsWith("conv_eff_a") ? "high" : "low",
        });
      }
      return defaultFetchHandler(input, init);
    });

    await useChatStore.getState().switchTo("conv_eff_a");
    expect(useChatStore.getState().sessionReasoningEffort).toBe("high");

    // Cold-open B at a different effort. This moves the app-global sticky pick.
    await useChatStore.getState().switchTo("conv_eff_b");
    expect(useChatStore.getState().sessionReasoningEffort).toBe("low");

    // Warm switch back: no bind, so the projection is the only source of truth.
    await useChatStore.getState().switchTo("conv_eff_a");
    expect(useChatStore.getState().sessionReasoningEffort).toBe("high");
    // And B still holds its own.
    expect(conversationRegistry.peek("conv_eff_b")!.getState().sessionReasoningEffort).toBe("low");
  });

  // An SDK session (claude-sdk / codex) has no wrapper label; its effort control
  // is gated on the harness catalog's declared family. The catalog must only
  // gate display — never hold up hydration or erase the server's saved value.
  function sdkSessionFetch(id: string, reasoningEffort: string | null) {
    return (input: RequestInfo | URL, init?: RequestInit): Response | Promise<Response> => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.split("?")[0] === `/v1/sessions/${id}` && (init?.method ?? "GET") === "GET") {
        return mockResponse({
          id,
          agent_id: "agent_xyz",
          status: "idle",
          created_at: 0,
          items: [],
          labels: {},
          harness: "claude-sdk",
          reasoning_effort: reasoningEffort,
        });
      }
      return defaultFetchHandler(input, init);
    };
  }

  it.each(["anthropic", "none", "unavailable"])(
    "hydrates an SDK session's saved effort without a catalog, but waits for %s before PATCHing",
    async (family) => {
      seedSession("conv_sdk_eff", []);
      let catalogRequests = 0;
      let resolveCatalog!: (response: Response) => void;
      const catalogResponse = new Promise<Response>((resolve) => {
        resolveCatalog = resolve;
      });
      onTestFinished(() => client.clear());
      const session = sdkSessionFetch("conv_sdk_eff", "high");
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input).split("?")[0] === "/v1/harnesses") {
          catalogRequests += 1;
          return catalogResponse;
        }
        return session(input, init);
      });

      await useChatStore.getState().switchTo("conv_sdk_eff");

      // The transcript settled and the server's value is shown; the catalog was
      // only prefetched in the background for the next lookup.
      expect(useChatStore.getState().sessionReasoningEffort).toBe("high");
      expect(catalogRequests).toBe(1);
      fetchMock.mockClear();

      const picked = vi.fn();
      const pick = useChatStore.getState().setEffort("max").then(picked);
      const patches = () =>
        fetchMock.mock.calls
          .filter(
            ([u, init]) => String(u) === "/v1/sessions/conv_sdk_eff" && init?.method === "PATCH",
          )
          .map(([, init]) => JSON.parse(String(init?.body)) as Record<string, unknown>);
      await tick();
      expect(patches()).toEqual([]);
      expect(picked).not.toHaveBeenCalled();

      resolveCatalog(
        family === "unavailable"
          ? mockResponse({ error: "catalog down" }, { ok: false, status: 503 })
          : mockResponse({ data: [{ id: "claude-sdk", capabilities: { effort: family } }] }),
      );
      await pick;
      expect(catalogRequests).toBe(1);
      expect(patches()).toEqual(family === "anthropic" ? [{ reasoning_effort: "max" }] : []);
      expect(useChatStore.getState().sessionReasoningEffort).toBe(
        family === "anthropic" ? "max" : null,
      );
    },
  );

  it.each(["fails", "never resolves"])(
    "keeps PATCHing an SDK session's effort when the catalog refresh %s but a cached catalog exists",
    async (refresh) => {
      seedSession("conv_sdk_stale", []);
      // A catalog the picker already rendered from, now past its staleTime.
      client.setQueryData(
        ["harness-labels"],
        {
          labels: {},
          setupSteps: {},
          acpHarnesses: new Set<string>(),
          effortFamilies: { "claude-sdk": "anthropic" },
        },
        { updatedAt: Date.now() - 60_000 },
      );
      const session = sdkSessionFetch("conv_sdk_stale", null);
      const refreshCatalog = vi.fn(() =>
        refresh === "never resolves"
          ? new Promise<Response>(() => {})
          : mockResponse({ error: "catalog down" }, { ok: false, status: 503 }),
      );
      onTestFinished(() => client.clear());
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input).split("?")[0] === "/v1/harnesses") {
          return refreshCatalog();
        }
        return session(input, init);
      });
      await useChatStore.getState().switchTo("conv_sdk_stale");
      fetchMock.mockClear();

      const picked = vi.fn();
      const pick = useChatStore.getState().setEffort("high").then(picked);

      const patches = () =>
        fetchMock.mock.calls
          .filter(
            ([u, init]) => String(u) === "/v1/sessions/conv_sdk_stale" && init?.method === "PATCH",
          )
          .map(([, init]) => JSON.parse(String(init?.body)) as Record<string, unknown>);
      await vi.waitFor(() => {
        expect(patches()).toEqual([expect.objectContaining({ reasoning_effort: "high" })]);
        expect(picked).toHaveBeenCalledOnce();
      });
      await pick;
      expect(refreshCatalog).toHaveBeenCalledOnce();
      if (refresh === "never resolves") {
        expect(client.getQueryState(["harness-labels"])?.fetchStatus).toBe("fetching");
      }
      expect(useChatStore.getState().sessionReasoningEffort).toBe("high");
    },
  );

  it("loadMoreHistory settles on the conversation that scrolled, not the visible one", async () => {
    // Backgrounding is not staleness. Resolving the target after the await left
    // `loadingMoreHistory: true` pinned on the scrolling conversation — and since
    // a live entry is never re-bound on return, that guard then no-oped EVERY
    // future scroll-up: dead history until a page refresh.
    // One full window plus one page, so there is genuinely more to scroll to.
    const items: ConversationItem[] = Array.from(
      { length: INITIAL_WINDOW_ITEMS + OLDER_HISTORY_PAGE_ITEMS },
      (_, idx) => userMessage(`bh_${idx.toString().padStart(4, "0")}`, `bh ${idx}`),
    );
    seedSession("conv_scroll", items);
    seedSession("conv_visible", []);
    await useChatStore.getState().switchTo("conv_scroll");
    const windowIds = useChatStore.getState().blocks.map((b) => b.ctx.itemId);

    let releasePage: (() => void) | null = null;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (/\/v1\/sessions\/conv_scroll\/items\?.*after=/.test(url) && releasePage === null) {
        return new Promise<Response>((resolve) => {
          releasePage = () => resolve(defaultFetchHandler(input, init));
        });
      }
      return defaultFetchHandler(input, init);
    });

    const page = useChatStore.getState().loadMoreHistory();
    expect(conversationRegistry.peek("conv_scroll")!.getState().loadingMoreHistory).toBe(true);

    // Switch away while the page is still open, then let it land.
    await useChatStore.getState().switchTo("conv_visible");
    releasePage!();
    await page;

    const scrolled = conversationRegistry.peek("conv_scroll")!.getState();
    // The flag cleared, so scroll-up still works when the user returns...
    expect(scrolled.loadingMoreHistory).toBe(false);
    // ...and the page landed on the conversation it belongs to, in order.
    expect(scrolled.blocks.map((b) => b.ctx.itemId)).toEqual([
      ...items.slice(0, OLDER_HISTORY_PAGE_ITEMS).map((item) => item.id),
      ...windowIds,
    ]);
    // The visible conversation gained nothing.
    expect(useChatStore.getState().blocks).toEqual([]);
  });

  it("does not run flat session items through the nested snapshot flattener", async () => {
    seedSessionSnapshot("conv_native", []);
    seedSessionItems("conv_native", [nativeToolItem("resp_native")]);

    await useChatStore.getState().switchTo("conv_native");

    const native = useChatStore
      .getState()
      .blocks.find((block): block is NativeToolBlock => block.type === "native_tool");
    if (native === undefined) {
      throw new Error("expected native tool block");
    }
    expect(native.toolType).toBe("mcp_call");
    expect(native.data).toMatchObject({
      type: "mcp_call",
      name: "read_database",
      data: { rows: 3 },
    });
  });

  it("keeps hidden item ids in order while older history is loaded", async () => {
    const items = Array.from({ length: INITIAL_WINDOW_ITEMS + 2 }, (_, index) => ({
      ...userMessage(`item_${index}`, `Message ${index}`),
      ...(index % 2 === 0 ? { is_meta: true } : {}),
    }));
    seedSession("conv_hidden_pages", items);
    await useChatStore.getState().switchTo("conv_hidden_pages");
    expect(useChatStore.getState().loadedItemIds).toEqual(
      items.slice(-INITIAL_WINDOW_ITEMS).map((item) => item.id),
    );
    await useChatStore.getState().loadMoreHistory();
    expect(useChatStore.getState().loadedItemIds).toEqual(items.map((item) => item.id));
    expect(useChatStore.getState().blocks.length).toBeLessThan(items.length);
  });

  it("keeps undelivered messages a failure re-read found while the bind snapshot was out", async () => {
    // The bind's snapshot predates the launch failure; both failure re-reads
    // land first.
    seedSession("conv_bind_failed");
    const lost = { type: "input_text" as const, text: "Summarize the open PRs" };
    const normalFetch = fetchMock.getMockImplementation()!;
    let answerBind: (() => void) | null = null;
    let snapshotGets = 0;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (
        url.split("?")[0] === "/v1/sessions/conv_bind_failed" &&
        (init?.method ?? "GET") === "GET"
      ) {
        snapshotGets += 1;
        if (snapshotGets === 1) {
          return new Promise<Response>((resolve) => {
            answerBind = () => resolve(normalFetch(input, init) as Response);
          });
        }
        return Promise.resolve(
          mockResponse({
            id: "conv_bind_failed",
            agent_id: "agent_xyz",
            status: "failed",
            created_at: 0,
            items: [],
            labels: { "omnigent.startup": "failed" },
            pending_elicitations: [],
            pending_inputs: [],
            failed_inputs: [{ pending_id: "pending_first", content: [lost] }],
          }),
        );
      }
      return normalFetch(input, init);
    });

    const bind = useChatStore.getState().switchTo("conv_bind_failed");
    await vi.waitFor(() => expect(answerBind).not.toBeNull());
    for (let report = 0; report < 2; report += 1) {
      handleSessionEvent(
        {
          type: "session_sandbox_status",
          conversationId: "conv_bind_failed",
          stage: "failed",
          error: "managed host did not come online",
        },
        "conv_bind_failed",
      );
    }
    await vi.waitFor(() => expect(useChatStore.getState().failedInputs).toHaveLength(1));
    answerBind!();
    await bind;

    expect(useChatStore.getState().failedInputs).toEqual([
      { pendingId: "pending_first", content: [lost] },
    ]);
  });

  it("keeps a live status that arrives while the bind snapshot is in flight", async () => {
    // A turn starting during page load must not read as idle: a send then would
    // not count as steering the running turn.
    seedSession("conv_race");
    const normalFetch = fetchMock.getMockImplementation()!;
    let answerSnapshot: (() => void) | null = null;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.split("?")[0] === "/v1/sessions/conv_race" && (init?.method ?? "GET") === "GET") {
        return new Promise<Response>((resolve) => {
          answerSnapshot = () => resolve(normalFetch(input, init) as Response);
        });
      }
      return normalFetch(input, init);
    });

    const bind = useChatStore.getState().switchTo("conv_race");
    await vi.waitFor(() => expect(answerSnapshot).not.toBeNull());
    handleSessionEvent(
      { type: "session_status", conversationId: "conv_race", status: "running" },
      "conv_race",
    );
    answerSnapshot!();
    await bind;

    expect(useChatStore.getState().sessionStatus).toBe("running");
  });

  it("stays idle when a whole turn runs while the bind snapshot is in flight", async () => {
    // The snapshot was read mid-turn; the live edges that followed it end idle.
    seedSession("conv_turn_in_fetch");
    const sink = pushableStream();
    const normalFetch = fetchMock.getMockImplementation()!;
    let answerSnapshot: (() => void) | null = null;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/sessions/conv_turn_in_fetch/stream") {
        return mockResponse(null, { bodyStream: sink.stream });
      }
      if (
        url.split("?")[0] === "/v1/sessions/conv_turn_in_fetch" &&
        (init?.method ?? "GET") === "GET"
      ) {
        return new Promise<Response>((resolve) => {
          answerSnapshot = () =>
            resolve(
              mockResponse({
                id: "conv_turn_in_fetch",
                agent_id: "agent_xyz",
                status: "running",
                active_response_id: "resp_mid",
                created_at: 0,
                items: [],
                labels: {},
              }),
            );
        });
      }
      return normalFetch(input, init);
    });

    const bind = useChatStore.getState().switchTo("conv_turn_in_fetch");
    await vi.waitFor(() => expect(answerSnapshot).not.toBeNull());
    const statusEdge = (status: string) =>
      sse("session.status", {
        conversation_id: "conv_turn_in_fetch",
        status,
        response_id: "resp_mid",
      });
    sink.push(statusEdge("running"));
    await vi.waitFor(() => expect(useChatStore.getState().sessionStatus).toBe("running"));
    sink.push(statusEdge("idle"));
    await vi.waitFor(() => expect(useChatStore.getState().sessionStatus).toBe("idle"));
    answerSnapshot!();
    await bind;

    expect(useChatStore.getState().sessionStatus).toBe("idle");
    expect(useChatStore.getState().status).not.toBe("streaming");
    expect(useChatStore.getState().activeResponse?.state).not.toBe("streaming");
  });

  it("keeps a live turn that starts while a waiting bind snapshot is in flight", async () => {
    // The snapshot still names the turn that finished; the live edge names the new one.
    seedSession("conv_new_turn_in_fetch");
    const sink = pushableStream();
    const normalFetch = fetchMock.getMockImplementation()!;
    let answerSnapshot: (() => void) | null = null;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/sessions/conv_new_turn_in_fetch/stream") {
        return mockResponse(null, { bodyStream: sink.stream });
      }
      if (
        url.split("?")[0] === "/v1/sessions/conv_new_turn_in_fetch" &&
        (init?.method ?? "GET") === "GET"
      ) {
        return new Promise<Response>((resolve) => {
          answerSnapshot = () =>
            resolve(
              mockResponse({
                id: "conv_new_turn_in_fetch",
                agent_id: "agent_xyz",
                status: "waiting",
                active_response_id: "resp_finished",
                created_at: 0,
                items: [],
                labels: {},
              }),
            );
        });
      }
      return normalFetch(input, init);
    });

    const bind = useChatStore.getState().switchTo("conv_new_turn_in_fetch");
    await vi.waitFor(() => expect(answerSnapshot).not.toBeNull());
    sink.push(
      sse("session.status", {
        conversation_id: "conv_new_turn_in_fetch",
        status: "running",
        response_id: "resp_live",
      }),
    );
    await vi.waitFor(() =>
      expect(useChatStore.getState().activeResponse?.responseId).toBe("resp_live"),
    );
    answerSnapshot!();
    await bind;

    expect(useChatStore.getState().sessionStatus).toBe("running");
    expect(useChatStore.getState().activeResponse?.responseId).toBe("resp_live");
  });

  it("opens the session SSE stream during bind", async () => {
    seedSession("conv_abc");

    await useChatStore.getState().switchTo("conv_abc");

    const streamCall = fetchMock.mock.calls.find(([u]) =>
      String(u).endsWith("/v1/sessions/conv_abc/stream"),
    );
    expect(streamCall).toBeDefined();
  });

  it("switching to the same conversation is a no-op (blocks preserved, no stream re-open)", async () => {
    const block: AnyBlock = {
      type: "user_message",
      ctx: {
        agent: null,
        depth: 0,
        turn: 0,
        timestamp: 0,
        responseId: "resp_1",
        itemId: "msg_keep",
      },
      content: [{ type: "input_text", text: "preserved" }],
    };
    useChatStore.setState({ conversationId: "conv_abc", blocks: [block] });

    await useChatStore.getState().switchTo("conv_abc");

    expect(useChatStore.getState().blocks).toEqual([block]);
    expect(useChatStore.getState().conversationId).toBe("conv_abc");
    // Same-id guard must short-circuit BEFORE the stream open, otherwise
    // every URL-effect-driven re-call would churn a fresh connection.
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("aborts a conversation's stream when it is released, not when switched away", async () => {
    // Switch-away used to abort (see "does not abort a conversation's stream
    // when switching away"). Release — conversation deleted, or evicted from the
    // registry — is what tears the stream down now.
    const controller = new AbortController();
    useChatStore.setState({
      conversationId: "conv_abc",
      abortController: controller,
    });
    seedSession("conv_def");

    await useChatStore.getState().switchTo("conv_def");
    expect(controller.signal.aborted).toBe(false);
    expect(useChatStore.getState().conversationId).toBe("conv_def");

    releaseConversation("conv_abc");
    expect(controller.signal.aborted).toBe(true);
  });

  it("shows the hydrating placeholder while a COLD conversation binds", async () => {
    // `loadingConversation` unmounts the chat surface during hydration. It has
    // to be set for a cold entry: the composer would otherwise mount against
    // empty session-scoped state (`llmModel` / `sessionModelOverride` null) and
    // resolve its model label from the sticky cross-session pick — painting the
    // PREVIOUS conversation's model until the snapshot lands.
    const seen: boolean[] = [];
    const unsubscribe = useChatStore.subscribe((s) => seen.push(s.loadingConversation));
    // Hold every request so the hydrating window stays open to observe.
    fetchMock.mockImplementation(() => new Promise<Response>(() => {}));
    void useChatStore.getState().switchTo("conv_cold_hydrate");
    await tick();
    unsubscribe();

    expect(seen).toContain(true);
    expect(useChatStore.getState().loadingConversation).toBe(true);
  });

  it("does NOT show the placeholder when returning to a live conversation", async () => {
    // The converse, and the whole point of keeping streams open: a revisit
    // repaints the entry's own settled state, so flashing a spinner over an
    // already-current transcript would undo the snappiness this buys.
    seedSession("conv_warm", [userMessage("resp_w", "already here")]);
    await useChatStore.getState().switchTo("conv_warm");
    seedSession("conv_elsewhere", []);
    await useChatStore.getState().switchTo("conv_elsewhere");

    const seen: boolean[] = [];
    const unsubscribe = useChatStore.subscribe((s) => seen.push(s.loadingConversation));
    await useChatStore.getState().switchTo("conv_warm");
    unsubscribe();

    expect(seen).not.toContain(true);
    expect(useChatStore.getState().loadingConversation).toBe(false);
    // And it painted from the live entry, not from a refetch.
    expect(useChatStore.getState().blocks).toHaveLength(1);
  });

  it("switching to null clears state without opening a stream", async () => {
    const block: AnyBlock = {
      type: "user_message",
      ctx: {
        agent: null,
        depth: 0,
        turn: 0,
        timestamp: 0,
        responseId: "resp_1",
        itemId: "msg_x",
      },
      content: [{ type: "input_text", text: "x" }],
    };
    useChatStore.setState({
      conversationId: "conv_abc",
      blocks: [block],
      pendingUserMessages: [
        { tempId: "pend_unacked", content: [{ type: "input_text", text: "still waiting" }] },
      ],
    });

    await useChatStore.getState().switchTo(null);

    const state = useChatStore.getState();
    expect(state.conversationId).toBeNull();
    expect(state.blocks).toEqual([]);
    // Pending sends from the prior conversation must not leak into a
    // fresh chat surface — otherwise the user opens / and sees a
    // ghost bubble from the conv they just left.
    expect(state.pendingUserMessages).toEqual([]);
    expect(state.loadingConversation).toBe(false);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("ignores stale snapshot if a second switchTo races ahead", async () => {
    seedSession("conv_def", [
      userMessage("resp_def", "def turn"),
      assistantMessage("resp_def", "def reply"),
    ]);
    seedSession("conv_other");

    const first = useChatStore.getState().switchTo("conv_def");
    const second = useChatStore.getState().switchTo("conv_other");
    await Promise.all([first, second]);

    expect(useChatStore.getState().conversationId).toBe("conv_other");
    expect(useChatStore.getState().blocks).toEqual([]);
  });
});
