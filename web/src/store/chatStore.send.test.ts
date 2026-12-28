import type * as IdentityModule from "@/lib/identity";

import type { ErrorBlock, UserMessageBlock } from "@/lib/blocks";
import { itemsToBlocks } from "@/lib/itemsToBlocks";
import { serializeReplyDraft, type StoredReplyDraft } from "@/lib/replyDraft";
import { latestActivityErrorState } from "@/lib/sessionError";
import { trackPlanStop, usePlanStops } from "@/store/planStops";
import { toast } from "sonner";
import { describe, expect, it, onTestFinished, vi } from "vitest";
import {
  committedItemProvesDelivery,
  handleSessionEvent,
  initChatStore,
  isStaleCompletedResponse,
  SEND_STILL_SENDING_AFTER_MS,
  useChatStore,
  type PendingUserMessage,
} from "./chatStore";
import { conversationRegistry } from "./conversationRegistry";

import {
  assistantMessage,
  client,
  conv,
  defaultFetchHandler,
  fetchMock,
  mockResponse,
  readConversationRows,
  seedConversationsCache,
  seedSession,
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

describe("chatStore — sendSlashCommand", () => {
  /** Parse the JSON body of the single POST /events call. */
  function lastEventBody(): { type: string; data: Record<string, unknown> } {
    const post = fetchMock.mock.calls.find(
      ([u, init]) =>
        String(u).endsWith("/events") && (init as RequestInit | undefined)?.method === "POST",
    );
    if (!post) throw new Error("no POST /events call recorded");
    return JSON.parse((post[1] as RequestInit).body as string);
  }

  it("posts a slash_command event with the skill name and arguments", async () => {
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
    });

    await useChatStore.getState().sendSlashCommand("grill-me", "review this plan", "agent_xyz");

    // The wire shape must match the REPL's: type=slash_command, kind=skill,
    // name without leading slash, and the raw argument text. A regression to
    // a plaintext message would set type="message" and fail here.
    expect(lastEventBody()).toEqual({
      type: "slash_command",
      data: { kind: "skill", name: "grill-me", arguments: "review this plan" },
    });
  });

  it("sends empty arguments when the skill is invoked with no args", async () => {
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
    });

    await useChatStore.getState().sendSlashCommand("deslop", "", "agent_xyz");

    expect(lastEventBody().data).toEqual({ kind: "skill", name: "deslop", arguments: "" });
  });

  it("ends a plan's Stop in progress once the session takes the command, not when it refuses it", async () => {
    onTestFinished(() => usePlanStops.setState({ requests: {}, settledStops: {} }));
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
    });
    await trackPlanStop("conv_existing", async () => ({}));
    fetchMock.mockImplementation((input, init) => {
      if (String(input).endsWith("/v1/sessions/conv_existing/events")) {
        return mockResponse({ error: "boom" }, { ok: false, status: 500 });
      }
      return defaultFetchHandler(input, init);
    });
    await useChatStore.getState().sendSlashCommand("workflow", "Fix the tests", "agent_xyz");
    expect(usePlanStops.getState().requests.conv_existing).toMatchObject({ sent: true });

    fetchMock.mockImplementation(defaultFetchHandler);
    await useChatStore.getState().sendSlashCommand("workflow", "Fix the tests", "agent_xyz");
    expect(usePlanStops.getState().requests.conv_existing).toBeUndefined();
  });

  it("sets streaming status and pushes an optimistic echo of the typed command", async () => {
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
      status: "idle",
    });

    // Hold the POST open so we can observe state between send and ack.
    let resolvePost: () => void = () => {};
    fetchMock.mockImplementation((input, init) => {
      const url = String(input);
      if (url.endsWith("/v1/sessions/conv_existing/events")) {
        return new Promise<Response>((resolve) => {
          resolvePost = () => resolve(mockResponse({ queued: true, item_id: "ci_mock" }));
        });
      }
      return defaultFetchHandler(input, init);
    });

    const p = useChatStore.getState().sendSlashCommand("grill-me", "review this", "agent_xyz");
    await tick();

    // The typed "/name args" renders immediately as an optimistic bubble —
    // while this POST is held the server may still be booting a runner and
    // resolving the skill (the skill-first-session case), and without the
    // echo the chat sat on the empty state until the receipt arrived. The
    // pump's slash_command case pops this entry when the receipt lands.
    expect(useChatStore.getState().status).toBe("streaming");
    const pending = useChatStore.getState().pendingUserMessages;
    expect(pending).toHaveLength(1);
    expect(pending[0]!.content).toEqual([{ type: "input_text", text: "/grill-me review this" }]);

    resolvePost();
    await p;
  });

  it("settles local working state when an input policy denies a slash command", async () => {
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
      status: "idle",
      sessionStatus: "running",
    });
    fetchMock.mockImplementation((input, init) => {
      const url = String(input);
      if (url.endsWith("/v1/sessions/conv_existing/events")) {
        return mockResponse({ queued: false, denied: true });
      }
      return defaultFetchHandler(input, init);
    });

    await useChatStore.getState().sendSlashCommand("grill-me", "", "agent_xyz");

    const state = useChatStore.getState();
    // A denied command publishes no receipt, so nothing would ever pop the
    // optimistic echo — the denial path must roll it back itself (a stuck
    // entry here means a phantom "/grill-me" bubble lingers after the
    // denial), and reset the local streaming flag + sessionStatus because
    // the server will not start a response turn.
    expect(state.pendingUserMessages).toEqual([]);
    expect(state.status).toBe("idle");
    expect(state.sessionStatus).toBe("idle");
  });

  it("does not settle a later active chat when an old denied slash command resolves", async () => {
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
      status: "idle",
      sessionStatus: "idle",
    });
    let resolvePost: (() => void) | null = null;
    fetchMock.mockImplementation((input, init) => {
      const url = String(input);
      if (url.endsWith("/v1/sessions/conv_existing/events")) {
        return new Promise<Response>((resolve) => {
          resolvePost = () => resolve(mockResponse({ queued: false, denied: true }));
        });
      }
      return defaultFetchHandler(input, init);
    });

    const sendPromise = useChatStore.getState().sendSlashCommand("grill-me", "", "agent_xyz");
    await tick();
    // The old slash POST is still unresolved. Navigating away before it
    // denies should make the eventual cleanup a no-op for the new chat.
    expect(resolvePost).not.toBeNull();
    seedSession("conv_other");
    await useChatStore.getState().switchTo("conv_other");
    useChatStore.setState({
      status: "streaming",
      sessionStatus: "running",
    });

    resolvePost!();
    await sendPromise;

    const state = useChatStore.getState();
    // A stale slash denial from conv_existing must not idle the
    // currently active conv_other state.
    expect(state.conversationId).toBe("conv_other");
    expect(state.status).toBe("streaming");
    expect(state.sessionStatus).toBe("running");
  });

  it("rolls back a denied slash command and returns its quoted draft on the conversation that sent it", async () => {
    // The converse of the test above: settling must be routed, not skipped. The
    // denial has to land on the sending conversation even once it is
    // backgrounded, or its echo hangs there forever with nothing to pop it (a
    // denied command publishes no receipt).
    seedSession("conv_slash_bg", []);
    seedSession("conv_slash_other", []);
    let resolvePost: (() => void) | null = null;
    fetchMock.mockImplementation((input, init) => {
      const url = String(input);
      if (url.endsWith("/v1/sessions/conv_slash_bg/events")) {
        return new Promise<Response>((resolve) => {
          resolvePost = () => resolve(mockResponse({ queued: false, denied: true }));
        });
      }
      return defaultFetchHandler(input, init);
    });

    await useChatStore.getState().switchTo("conv_slash_bg");
    const replyDraft: StoredReplyDraft = {
      version: 1,
      quotes: [{ before: "Context first", text: "Use the filler pattern" }],
      text: "/grill-me review this",
    };
    const sending = useChatStore
      .getState()
      .sendSlashCommand("grill-me", "review this", "agent_xyz", { replyDraft });
    await tick();
    expect(conversationRegistry.peek("conv_slash_bg")!.getState().pendingUserMessages).toHaveLength(
      1,
    );

    await useChatStore.getState().switchTo("conv_slash_other");
    resolvePost!();
    await sending;

    // The sender's echo rolled back and its status settled...
    const sender = conversationRegistry.peek("conv_slash_bg")!.getState();
    expect(sender.pendingUserMessages).toEqual([]);
    expect(sender.status).toBe("idle");
    expect(sender.sessionStatus).toBe("idle");
    // A denied skill never ran, so its quoted draft goes back to the sender's composer...
    expect(sender.failedSendDraft).toEqual({
      conversationId: "conv_slash_bg",
      text: serializeReplyDraft(replyDraft),
      files: [],
      replyDraft,
    });
    // ...without disturbing the conversation now on screen.
    expect(useChatStore.getState().conversationId).toBe("conv_slash_other");
    expect(useChatStore.getState().failedSendDraft).toBeNull();
  });

  it.each([
    [
      "returns its quoted draft when the server refuses it",
      { error: { code: "invalid_request" } },
      400,
      true,
    ],
    [
      "withholds its quoted draft when a lost runner may have run it",
      { error: { code: "runner_unavailable" } },
      503,
      false,
    ],
    ["withholds its quoted draft when delivery is unknown", { error: "boom" }, 500, false],
  ])("rolls back a failed slash command and %s", async (_case, errorBody, status, restored) => {
    // Same for a thrown POST: the old code skipped the rollback entirely once
    // the sender was backgrounded, stranding the echo and leaving `status`
    // pinned at "streaming" for that conversation.
    seedSession("conv_slash_fail", []);
    seedSession("conv_slash_elsewhere", []);
    let rejectPost: (() => void) | null = null;
    fetchMock.mockImplementation((input, init) => {
      const url = String(input);
      if (url.endsWith("/v1/sessions/conv_slash_fail/events")) {
        return new Promise<Response>((resolve) => {
          rejectPost = () => resolve(mockResponse(errorBody, { ok: false, status }));
        });
      }
      return defaultFetchHandler(input, init);
    });

    await useChatStore.getState().switchTo("conv_slash_fail");
    const replyDraft: StoredReplyDraft = {
      version: 1,
      quotes: [{ before: "Context first", text: "Use the filler pattern" }],
      text: "/deslop tighten it",
    };
    const sending = useChatStore
      .getState()
      .sendSlashCommand("deslop", "tighten it", "agent_xyz", { replyDraft });
    await tick();

    await useChatStore.getState().switchTo("conv_slash_elsewhere");
    rejectPost!();
    await sending;

    const sender = conversationRegistry.peek("conv_slash_fail")!.getState();
    expect(sender.pendingUserMessages).toEqual([]);
    expect(sender.status).toBe("idle");
    expect(sender.failedSendDraft).toEqual(
      restored
        ? {
            conversationId: "conv_slash_fail",
            text: serializeReplyDraft(replyDraft),
            files: [],
            replyDraft,
          }
        : null,
    );
    expect(useChatStore.getState().failedSendDraft).toBeNull();
  });

  it("creates and binds a brand-new session before posting the slash_command", async () => {
    // First-message-is-a-skill path: no conversation yet. Must create the
    // session + bind the stream (like send) before POSTing.
    seedSession("conv_new");

    let createdId: string | null = null;
    await useChatStore.getState().sendSlashCommand("grill-me", "", "agent_xyz", {
      onConversationCreated: (id) => {
        createdId = id;
      },
    });

    expect(createdId).toBe("conv_new");
    const calls = fetchMock.mock.calls.map(([u, init]) => ({
      url: String(u),
      method: (init as RequestInit | undefined)?.method ?? "GET",
    }));
    // Session created, runner bound, stream opened, then the event posted.
    expect(calls[0]).toMatchObject({ url: "/v1/sessions", method: "POST" });
    // The runner-discovery GET proves bindOnlyOnlineRunner ran — without it
    // the POST /events would queue into a session with no executor. (If this
    // step were dropped the create + callback would still fire, so assert it
    // explicitly rather than relying on createdId.)
    expect(calls.some((c) => c.url === "/v1/runners" && c.method === "GET")).toBe(true);
    expect(calls.some((c) => c.url === "/v1/sessions/conv_new/stream")).toBe(true);
    expect(calls.at(-1)).toMatchObject({
      url: "/v1/sessions/conv_new/events",
      method: "POST",
    });
  });

  it("resets the streaming status when the POST fails", async () => {
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
      status: "idle",
    });
    fetchMock.mockImplementation((input, init) => {
      const url = String(input);
      if (url.endsWith("/v1/sessions/conv_existing/events")) {
        return mockResponse({ error: "boom" }, { ok: false, status: 500 });
      }
      return defaultFetchHandler(input, init);
    });

    await useChatStore.getState().sendSlashCommand("grill-me", "", "agent_xyz");
    // No server idle will fire for a failed POST, so the action resets its
    // own local streaming flag.
    expect(useChatStore.getState().status).toBe("idle");
    // And rolls back the optimistic echo — no receipt will ever pop it.
    expect(useChatStore.getState().pendingUserMessages).toEqual([]);
  });

  it("restores a quoted slash command when its stream rebind snapshot fails before posting", async () => {
    seedSession("conv_slash_rebind", []);
    await useChatStore.getState().switchTo("conv_slash_rebind");
    const entry = conversationRegistry.peek("conv_slash_rebind")!;
    // The stream dropped, so the send must rebind before it posts.
    entry.getState().abortController?.abort();
    entry.setState({ abortController: null });
    let eventPosts = 0;
    fetchMock.mockImplementation((input, init) => {
      const url = String(input);
      if (url.endsWith("/v1/sessions/conv_slash_rebind/events")) eventPosts += 1;
      if (
        url.split("?")[0] === "/v1/sessions/conv_slash_rebind" &&
        (init?.method ?? "GET") === "GET"
      ) {
        return Promise.reject(new TypeError("Failed to fetch"));
      }
      return defaultFetchHandler(input, init);
    });
    const replyDraft: StoredReplyDraft = {
      version: 1,
      quotes: [{ before: "Context first", text: "Use the filler pattern" }],
      text: "/deslop tighten it",
    };

    // Fake timers skip the snapshot load's retry backoff (two retries, at most 1.5 s + 3 s).
    vi.useFakeTimers();
    onTestFinished(() => {
      vi.useRealTimers();
    });
    const sending = useChatStore
      .getState()
      .sendSlashCommand("deslop", "tighten it", "agent_xyz", { replyDraft });
    await vi.advanceTimersByTimeAsync(10_000);
    await sending;

    const state = entry.getState();
    expect(eventPosts).toBe(0);
    expect(state.failedSendDraft).toEqual({
      conversationId: "conv_slash_rebind",
      text: serializeReplyDraft(replyDraft),
      files: [],
      replyDraft,
    });
    expect(state.pendingUserMessages).toEqual([]);
    expect(state.status).toBe("idle");
  });
});

describe("chatStore — send while streaming (queueing)", () => {
  it("posts the queued event without resetting activeResponse or status", async () => {
    // Simulate an in-flight response: status streaming, an active
    // bubble bound to resp_in_flight. Sending another message must
    // queue server-side and leave the in-flight bubble's lifecycle
    // untouched (any reset would flicker its rendered state from
    // "streaming" → null → "streaming" on the next response.created).
    useChatStore.setState({
      conversationId: "conv_abc",
      abortController: new AbortController(),
      status: "streaming",
      activeResponse: { responseId: "resp_in_flight", state: "streaming", error: null },
    });

    await useChatStore.getState().send("queue me", "agent_xyz");

    const events = fetchMock.mock.calls.filter(([u]) =>
      String(u).endsWith("/v1/sessions/conv_abc/events"),
    );
    expect(events).toHaveLength(1);
    const body = JSON.parse((events[0]![1] as RequestInit).body as string);
    expect(body).toEqual({
      type: "message",
      data: {
        role: "user",
        content: [{ type: "input_text", text: "queue me" }],
        stable_id: expect.any(String),
      },
    });

    const state = useChatStore.getState();
    expect(state.status).toBe("streaming");
    expect(state.activeResponse).toEqual({
      responseId: "resp_in_flight",
      state: "streaming",
      error: null,
    });

    // Queued message goes into the pending sidecar; nothing touches
    // `blocks` until session.input.consumed promotes it. Keeping it off
    // `blocks` is what lets the still-streaming response 1 keep appending
    // its events cleanly at the tail.
    expect(state.pendingUserMessages).toHaveLength(1);
    expect(state.pendingUserMessages[0]!.content).toEqual([
      { type: "input_text", text: "queue me" },
    ]);
    expect(state.blocks.filter((b) => b.type === "user_message")).toHaveLength(0);
  });

  it("rolls back the pending entry when the queue POST fails", async () => {
    useChatStore.setState({
      conversationId: "conv_abc",
      abortController: new AbortController(),
      status: "streaming",
      activeResponse: { responseId: "resp_in_flight", state: "streaming", error: null },
    });
    fetchMock.mockImplementationOnce(() => mockResponse({}, { ok: false, status: 500 }));

    await useChatStore.getState().send("flaky", "agent_xyz");

    const state = useChatStore.getState();
    // The pending entry inserted optimistically must be removed on
    // failure — otherwise a phantom bubble lingers for a message the
    // server never accepted.
    expect(state.pendingUserMessages).toEqual([]);
    // Active response state is unchanged — failures while queueing
    // must not poison the still-streaming prior response's lifecycle.
    expect(state.status).toBe("streaming");
    expect(state.activeResponse).toEqual({
      responseId: "resp_in_flight",
      state: "streaming",
      error: null,
    });
  });

  it("removes only the queued pending entry when policy denies a send during an in-flight response", async () => {
    useChatStore.setState({
      conversationId: "conv_abc",
      abortController: new AbortController(),
      status: "streaming",
      sessionStatus: "running",
      activeResponse: { responseId: "resp_in_flight", state: "streaming", error: null },
    });
    fetchMock.mockImplementation((input, init) => {
      const url = String(input);
      if (url.endsWith("/v1/sessions/conv_abc/events")) {
        return mockResponse({ queued: false, denied: true });
      }
      return defaultFetchHandler(input, init);
    });

    await useChatStore.getState().send("blocked queue item", "agent_xyz");

    const state = useChatStore.getState();
    // The denied queued message was never persisted, so its optimistic
    // bubble must disappear even though the previous response is still live.
    expect(state.pendingUserMessages).toEqual([]);
    // The denied branch of `send` only settles status when NOT already
    // streaming, so the POST-return path leaves the prior turn's
    // running/streaming state intact here.
    expect(state.status).toBe("streaming");
    expect(state.sessionStatus).toBe("running");
    expect(state.activeResponse).toEqual({
      responseId: "resp_in_flight",
      state: "streaming",
      error: null,
    });

    // The deny publishes no session-status pair at all: the agent never ran,
    // so there is no turn to report. The live turn streaming alongside it is
    // therefore untouched — no stray idle to fold its bubble, and no
    // client-side revive needed to undo one.
    expect(state.sessionStatus).toBe("running");
    expect(state.activeResponse).toEqual({
      responseId: "resp_in_flight",
      state: "streaming",
      error: null,
    });
  });

  it("finalizes a streaming turn on a bare idle edge (no response id)", () => {
    // Most idle publishes carry no response_id (the PTY-activity relay,
    // orchestration teardown). Leaving the turn "streaming" hid the
    // settled turn's "Worked for" fold and Fork action until a reload.
    useChatStore.setState({
      conversationId: "conv_abc",
      status: "streaming",
      sessionStatus: "running",
      activeResponse: { responseId: "resp_a", state: "streaming", error: null },
    });
    handleSessionEvent({
      type: "session_status",
      conversationId: "conv_abc",
      status: "idle",
    });
    const state = useChatStore.getState();
    expect(state.status).toBe("idle");
    expect(state.activeResponse).toEqual({
      responseId: "resp_a",
      state: "completed",
      error: null,
      completedAt: expect.any(Number),
    });
  });

  it("finalizes a streaming turn to failed on a bare failed edge", () => {
    useChatStore.setState({
      conversationId: "conv_abc",
      status: "streaming",
      sessionStatus: "running",
      activeResponse: { responseId: "resp_a", state: "streaming", error: null },
    });
    handleSessionEvent({
      type: "session_status",
      conversationId: "conv_abc",
      status: "failed",
    });
    expect(useChatStore.getState().activeResponse?.state).toBe("failed");
  });

  it("opens a transient /btw overlay and drops the optimistic bubble", () => {
    // A /btw side chat is ephemeral: it must show in the overlay (never a
    // transcript block) and clear the stuck "queued" /btw bubble.
    useChatStore.setState({
      conversationId: "conv_abc",
      pendingUserMessages: [
        {
          tempId: "t1",
          content: [{ type: "input_text", text: "/btw hi" }],
        } satisfies PendingUserMessage,
      ],
      btwSidechat: null,
    });
    handleSessionEvent({
      type: "session_btw_sidechat",
      conversationId: "conv_abc",
      question: "/btw hi",
      answer: "Hi! What would you like to know?",
      truncated: false,
    });
    const state = useChatStore.getState();
    expect(state.btwSidechat).toEqual({
      question: "/btw hi",
      answer: "Hi! What would you like to know?",
      truncated: false,
    });
    expect(state.pendingUserMessages).toEqual([]);
  });

  it("dismissBtwSidechat clears the /btw overlay", () => {
    useChatStore.setState({
      conversationId: "conv_abc",
      btwSidechat: { question: "/btw hi", answer: "Hi!", truncated: false },
    });
    useChatStore.getState().dismissBtwSidechat();
    expect(useChatStore.getState().btwSidechat).toBeNull();
  });

  it("drops a runner_disconnected error card once the runner reports a live status", () => {
    // A deploy-time tunnel drop lights a "connection to the host dropped"
    // card; the runner's next status edge proves it is reachable again, so
    // the stale card must go instead of sitting beside a live turn.
    useChatStore.setState({
      conversationId: "conv_abc",
      sessionStatus: "running",
      blocks: [],
    });
    handleSessionEvent({
      type: "session_status",
      conversationId: "conv_abc",
      status: "failed",
      error: { code: "runner_disconnected", message: "Runner disconnected unexpectedly." },
    });
    expect(useChatStore.getState().blocks.filter((b) => b.type === "error")).toHaveLength(1);

    handleSessionEvent({
      type: "session_status",
      conversationId: "conv_abc",
      status: "running",
    });
    expect(useChatStore.getState().blocks.filter((b) => b.type === "error")).toHaveLength(0);
  });

  it("keeps a genuine failure card across a later live status edge", () => {
    useChatStore.setState({
      conversationId: "conv_abc",
      sessionStatus: "running",
      blocks: [],
    });
    handleSessionEvent({
      type: "session_status",
      conversationId: "conv_abc",
      status: "failed",
      error: { code: "executor_error", message: "boom" },
    });
    handleSessionEvent({
      type: "session_status",
      conversationId: "conv_abc",
      status: "running",
    });
    const errorBlocks = useChatStore.getState().blocks.filter((b) => b.type === "error");
    expect(errorBlocks).toHaveLength(1);
    expect(errorBlocks[0]).toMatchObject({ code: "executor_error", message: "boom" });
  });

  it.each(["session_recovery_failed", "executor_error"])(
    "supersedes the disconnect only for automatic resume exhaustion, received %s",
    (code) => {
      useChatStore.setState({
        conversationId: "conv_abc",
        sessionStatus: "running",
        blocks: [],
      });
      for (const errorCode of ["runner_disconnected", code]) {
        handleSessionEvent({
          type: "session_status",
          conversationId: "conv_abc",
          status: "failed",
          responseId: "resp_interrupted",
          error: { code: errorCode, message: errorCode },
        });
      }
      const errors = useChatStore.getState().blocks.filter((block) => block.type === "error");
      expect(errors.map((block) => block.code)).toEqual(
        code === "session_recovery_failed" ? [code] : ["runner_disconnected", code],
      );
    },
  );

  it("stops reporting a status-only relaunch failure as the latest error after a resume", () => {
    // A failed resume, then a successful one that adds no items.
    useChatStore.setState({
      conversationId: "conv_abc",
      sessionStatus: "idle",
      blocks: itemsToBlocks([userMessage("resp_a", "hi"), assistantMessage("resp_a", "Done.")]),
    });
    handleSessionEvent({
      type: "session_status",
      conversationId: "conv_abc",
      status: "failed",
      error: { code: "required_terminal_exited", message: "Required terminal exited." },
    });
    let state = useChatStore.getState();
    expect(latestActivityErrorState(state.blocks, null, state.sessionStatus)).toBe("error");

    for (const status of ["idle", "running", "idle"] as const) {
      handleSessionEvent({ type: "session_status", conversationId: "conv_abc", status });
    }
    state = useChatStore.getState();
    expect(state.blocks.at(-1)).toMatchObject({
      type: "error",
      code: "required_terminal_exited",
      fromSessionStatus: true,
    });
    expect(latestActivityErrorState(state.blocks, null, state.sessionStatus)).toBeNull();
  });

  it("preserves a cancelled turn across a bare idle edge", () => {
    // The user's interrupt verdict must survive the trailing idle the
    // teardown publishes.
    useChatStore.setState({
      conversationId: "conv_abc",
      status: "idle",
      sessionStatus: "running",
      activeResponse: { responseId: "resp_a", state: "cancelled", error: null },
    });
    handleSessionEvent({
      type: "session_status",
      conversationId: "conv_abc",
      status: "idle",
    });
    expect(useChatStore.getState().activeResponse?.state).toBe("cancelled");
  });

  it("surfaces a failed send without settling the live turn", async () => {
    // A send that fails while a turn is streaming used to roll its optimistic
    // bubble back and stop there — no error block, no status change. That
    // silence is why a message that never reaches the agent looks like it was
    // never typed. The error must show; the live turn must not be touched.
    useChatStore.setState({
      conversationId: "conv_abc",
      boundAgentId: "agent_xyz",
      abortController: new AbortController(),
      status: "streaming",
      sessionStatus: "running",
      activeResponse: { responseId: "resp_in_flight", state: "streaming", error: null },
      blocks: [],
      pendingUserMessages: [],
    });
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/sessions/conv_abc/events" && init?.method === "POST") {
        return Promise.reject(new Error("network down"));
      }
      return defaultFetchHandler(input, init);
    });

    await useChatStore.getState().send("does this vanish?", "agent_xyz");

    const state = useChatStore.getState();
    const errorBlocks = state.blocks.filter((b) => b.type === "error");
    expect(errorBlocks).toHaveLength(1);
    expect(errorBlocks[0]).toMatchObject({ type: "error", message: "network down" });
    // The optimistic bubble rolls back — no server record will reconcile it.
    expect(state.pendingUserMessages).toHaveLength(0);
    // The in-flight turn keeps its lifecycle: not failed, not settled.
    expect(state.activeResponse).toEqual({
      responseId: "resp_in_flight",
      state: "streaming",
      error: null,
    });
    expect(state.status).toBe("streaming");
  });

  it("isStaleCompletedResponse: only an old finalize is stale", () => {
    const base = { responseId: "r", error: null } as const;
    expect(
      isStaleCompletedResponse({
        activeResponse: { ...base, state: "completed", completedAt: Date.now() - 60_000 },
      }),
    ).toBe(true);
    expect(
      isStaleCompletedResponse({
        activeResponse: { ...base, state: "completed", completedAt: Date.now() - 1_000 },
      }),
    ).toBe(false);
    // No stamp (legacy snapshot) and non-completed states are never stale.
    expect(isStaleCompletedResponse({ activeResponse: { ...base, state: "completed" } })).toBe(
      false,
    );
    expect(
      isStaleCompletedResponse({
        activeResponse: { ...base, state: "streaming", completedAt: Date.now() - 60_000 },
      }),
    ).toBe(false);
    expect(isStaleCompletedResponse({ activeResponse: null })).toBe(false);
  });
});

describe("chatStore — background-shell tally (claude-native)", () => {
  it("adopts the shell count from a Stop-derived waiting status", () => {
    useChatStore.setState({ conversationId: "conv_abc", backgroundTaskCount: 0 });
    handleSessionEvent({
      type: "session_status",
      conversationId: "conv_abc",
      status: "waiting",
      backgroundTaskCount: 2,
    });
    const state = useChatStore.getState();
    expect(state.sessionStatus).toBe("waiting");
    expect(state.backgroundTaskCount).toBe(2);
  });

  it("keeps the sticky shell count when a trailing PTY idle lands", () => {
    // The claude-native turn-end sequence: the Stop hook publishes
    // waiting(+count), then ~1s later the PTY-activity watcher publishes a
    // bare `idle` once the pane quiesces. That trailing idle carries no
    // count and must NOT wipe the "N background tasks still running" signal — only
    // the status settles to idle.
    useChatStore.setState({
      conversationId: "conv_abc",
      sessionStatus: "waiting",
      backgroundTaskCount: 2,
      activeResponse: null,
    });
    handleSessionEvent({
      type: "session_status",
      conversationId: "conv_abc",
      status: "idle",
    });
    const state = useChatStore.getState();
    expect(state.sessionStatus).toBe("idle");
    expect(state.backgroundTaskCount).toBe(2);
  });

  it("clears the shell count on a hard failure", () => {
    useChatStore.setState({
      conversationId: "conv_abc",
      sessionStatus: "waiting",
      backgroundTaskCount: 2,
      activeResponse: null,
    });
    handleSessionEvent({
      type: "session_status",
      conversationId: "conv_abc",
      status: "failed",
    });
    expect(useChatStore.getState().backgroundTaskCount).toBe(0);
  });

  it("clears the shell count when a Stop hook reports zero remaining shells", () => {
    // The shell finished: the next turn-end Stop hook carries an authoritative
    // `background_task_count: 0` (an explicit count, not an absent field), which
    // must drop the "N background tasks still running" indicator. The earlier
    // sticky-on-idle behavior — which only existed to survive the countless
    // trailing PTY idle — must NOT swallow this authoritative zero.
    useChatStore.setState({
      conversationId: "conv_abc",
      sessionStatus: "waiting",
      backgroundTaskCount: 1,
      activeResponse: null,
    });
    handleSessionEvent({
      type: "session_status",
      conversationId: "conv_abc",
      status: "idle",
      backgroundTaskCount: 0,
    });
    const state = useChatStore.getState();
    expect(state.sessionStatus).toBe("idle");
    expect(state.backgroundTaskCount).toBe(0);
  });

  it("keeps a waiting edge's background agents until the next edge", () => {
    useChatStore.setState({
      conversationId: "conv_abc",
      sessionStatus: "idle",
      backgroundAgents: [],
      activeResponse: null,
    });
    handleSessionEvent({
      type: "session_status",
      conversationId: "conv_abc",
      status: "waiting",
      backgroundAgents: [{ id: "a1", description: "Audit" }],
    });
    expect(useChatStore.getState().sessionStatus).toBe("waiting");
    expect(useChatStore.getState().backgroundAgents).toEqual([{ id: "a1", description: "Audit" }]);

    // The agent finished, so Claude went idle.
    handleSessionEvent({ type: "session_status", conversationId: "conv_abc", status: "idle" });
    expect(useChatStore.getState().backgroundAgents).toEqual([]);
  });

  it("adopts the per-shell detail alongside an authoritative count", () => {
    useChatStore.setState({
      conversationId: "conv_abc",
      backgroundTaskCount: 0,
      backgroundTasks: [],
    });
    handleSessionEvent({
      type: "session_status",
      conversationId: "conv_abc",
      status: "waiting",
      backgroundTaskCount: 2,
      backgroundTasks: [{ description: "Wait for CI" }, { description: "Build check" }],
    });
    expect(useChatStore.getState().backgroundTasks).toEqual([
      { description: "Wait for CI" },
      { description: "Build check" },
    ]);
  });

  it("keeps the sticky detail when a trailing PTY idle (no count) lands", () => {
    useChatStore.setState({
      conversationId: "conv_abc",
      sessionStatus: "waiting",
      backgroundTaskCount: 1,
      backgroundTasks: [{ description: "Wait for CI" }],
      activeResponse: null,
    });
    handleSessionEvent({ type: "session_status", conversationId: "conv_abc", status: "idle" });
    expect(useChatStore.getState().backgroundTasks).toEqual([{ description: "Wait for CI" }]);
  });

  it("clears the detail to [] when a count-only edge arrives (older runner)", () => {
    // An authoritative count with no detail (an older runner) is authoritative
    // for the detail too: it clears to [] so the expanded list never shows
    // stale names beside a fresh count.
    useChatStore.setState({
      conversationId: "conv_abc",
      sessionStatus: "waiting",
      backgroundTaskCount: 1,
      backgroundTasks: [{ description: "stale" }],
      activeResponse: null,
    });
    handleSessionEvent({
      type: "session_status",
      conversationId: "conv_abc",
      status: "idle",
      backgroundTaskCount: 2,
    });
    expect(useChatStore.getState().backgroundTasks).toEqual([]);
  });

  it("clears the detail on an authoritative zero and on a failure", () => {
    useChatStore.setState({
      conversationId: "conv_abc",
      sessionStatus: "waiting",
      backgroundTaskCount: 1,
      backgroundTasks: [{ description: "Wait for CI" }],
      activeResponse: null,
    });
    handleSessionEvent({
      type: "session_status",
      conversationId: "conv_abc",
      status: "idle",
      backgroundTaskCount: 0,
    });
    expect(useChatStore.getState().backgroundTasks).toEqual([]);

    useChatStore.setState({
      conversationId: "conv_abc",
      backgroundTaskCount: 1,
      backgroundTasks: [{ description: "Wait for CI" }],
      activeResponse: null,
    });
    handleSessionEvent({ type: "session_status", conversationId: "conv_abc", status: "failed" });
    expect(useChatStore.getState().backgroundTasks).toEqual([]);
  });

  it("frees the local send lifecycle on a Stop-derived waiting edge (with responseId)", () => {
    // Regression: the claude/cursor-native Stop hook posts the turn-end
    // `waiting` edge WITH the ended turn's `response_id`. It must finalize the
    // local `status` to idle (the turn is done) so the composer sends the next
    // message instead of queuing it — while `sessionStatus` stays `waiting` and
    // the shell count sticks, keeping the "Working…" spinner lit.
    useChatStore.setState({
      conversationId: "conv_abc",
      status: "streaming",
      sessionStatus: "running",
      backgroundTaskCount: 0,
      activeResponse: { responseId: "resp_1", state: "streaming", error: null },
    });
    handleSessionEvent({
      type: "session_status",
      conversationId: "conv_abc",
      status: "waiting",
      responseId: "resp_1",
      backgroundTaskCount: 1,
    });
    const state = useChatStore.getState();
    expect(state.status).toBe("idle");
    expect(state.activeResponse?.state).toBe("completed");
    expect(state.sessionStatus).toBe("waiting");
    expect(state.backgroundTaskCount).toBe(1);
  });

  it("frees the local send lifecycle on a waiting edge whose id doesn't match", () => {
    // A `waiting` edge that carries no id (or a stale one) with no tracked
    // response must still free the send lifecycle so a message isn't stranded.
    useChatStore.setState({
      conversationId: "conv_abc",
      status: "streaming",
      sessionStatus: "running",
      backgroundTaskCount: 0,
      activeResponse: { responseId: "resp_1", state: "streaming", error: null },
    });
    handleSessionEvent({
      type: "session_status",
      conversationId: "conv_abc",
      status: "waiting",
      backgroundTaskCount: 1,
    });
    const state = useChatStore.getState();
    expect(state.status).toBe("idle");
    expect(state.sessionStatus).toBe("waiting");
    // The stale streaming bubble is finalized so it doesn't linger spinning —
    // no future edge names this id to close it.
    expect(state.activeResponse?.state).toBe("completed");
  });

  it("keeps the sticky shell count when a new turn starts (running edge)", () => {
    // A `running` edge with no count means a fresh turn began, but shells
    // launched earlier keep running across the turn boundary — so the tally
    // persists and the composer pill stays lit alongside the "Working…"
    // shimmer. (The PTY `running` carries no count; the next Stop hook
    // re-reports authoritatively.) Mirrors the server's `_publish_status`.
    useChatStore.setState({
      conversationId: "conv_abc",
      sessionStatus: "idle",
      backgroundTaskCount: 2,
      activeResponse: null,
    });
    handleSessionEvent({
      type: "session_status",
      conversationId: "conv_abc",
      status: "running",
    });
    const state = useChatStore.getState();
    expect(state.sessionStatus).toBe("running");
    expect(state.backgroundTaskCount).toBe(2);
  });

  it("keeps the sticky shell count when the user sends a new turn", async () => {
    // Asking another question while shells run must not blink the pill off: the
    // shells keep running across the new turn, so the tally persists and the
    // pill stays up alongside the "Working…" shimmer. The next Stop hook
    // re-reports it authoritatively.
    seedSession("conv_abc");
    useChatStore.setState({ conversationId: "conv_abc", status: "idle" });
    // Bind the stream first (a real, open session the user is looking at) so the
    // follow-up send below takes the already-bound path and does NOT re-hydrate
    // the count from the snapshot.
    await useChatStore.getState().send("first question", "agent_xyz");
    // A prior turn ended with a background shell still running.
    useChatStore.setState({
      sessionStatus: "waiting",
      backgroundTaskCount: 2,
      status: "idle",
      activeResponse: null,
    });
    await useChatStore.getState().send("another question", "agent_xyz");
    expect(useChatStore.getState().backgroundTaskCount).toBe(2);
  });
});

describe("chatStore — send (cross-session routing)", () => {
  it("delivers a queued send to the session it was composed in, not the now-active session", async () => {
    // Repro for the cross-session message-routing leak.
    //
    // Session B's host is online but its runner is not started (daemon
    // restart), so B's first message POST blocks server-side while the
    // server relaunches a runner. A second message typed into B queues
    // behind the first on the module-level send chain. While the chain is
    // stalled the user navigates to a different, already-running session A.
    //
    // The queued second message MUST still be delivered to session B — the
    // session it was composed in. The bug routed it to A because the POST
    // target was re-resolved from the live `conversationId` only AFTER the
    // chain unblocked, by which point the user had switched to A.
    seedSession("conv_a"); // the running session the user switches to
    useChatStore.setState({
      conversationId: "conv_b",
      abortController: new AbortController(),
      status: "idle",
    });

    // Capture every /events POST (url + message text). Hold B's FIRST
    // /events POST open to model the no-runner relaunch wait; that open
    // POST is what keeps the send chain stalled while the user switches.
    interface EventPost {
      sessionId: string;
      text: string;
    }
    const eventPosts: EventPost[] = [];
    let releaseFirstPost: () => void = () => {};
    let firstPostHeld = false;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      const match = url.match(/^\/v1\/sessions\/([^/]+)\/events$/);
      if (match && init?.method === "POST") {
        const text = (JSON.parse(init.body as string).data.content[0] as { text: string }).text;
        eventPosts.push({ sessionId: match[1]!, text });
        if (!firstPostHeld) {
          firstPostHeld = true;
          return new Promise<Response>((resolve) => {
            releaseFirstPost = () => resolve(mockResponse({ queued: true, item_id: "ci_b1" }));
          });
        }
        return mockResponse({ queued: true, item_id: "ci_mock" });
      }
      return defaultFetchHandler(input, init);
    });

    // Two messages typed into B, no await — msg2 queues behind msg1.
    const p1 = useChatStore.getState().send("msg1", "agent_xyz");
    const p2 = useChatStore.getState().send("msg2", "agent_xyz");
    await tick();

    // Only msg1 is in flight (held open); msg2 is parked on the chain. If
    // both had fired, serialization is broken and the repro is invalid.
    expect(eventPosts).toEqual([{ sessionId: "conv_b", text: "msg1" }]);

    // User navigates to the running session while B's first POST is stalled.
    await useChatStore.getState().switchTo("conv_a");
    expect(useChatStore.getState().conversationId).toBe("conv_a");

    // B's first message finally lands → the chain releases msg2.
    releaseFirstPost();
    await Promise.all([p1, p2]);

    // msg2 was composed in B and must be delivered to B's events endpoint,
    // never to the now-active session A. Failure here (sessionId "conv_a")
    // is the cross-session leak: a message meant for B injected into A.
    const msg2 = eventPosts.find((p) => p.text === "msg2");
    expect(msg2).toBeDefined();
    expect(msg2!.sessionId).toBe("conv_b");

    // And A received nothing — no stray message leaked into the running session.
    expect(eventPosts.filter((p) => p.sessionId === "conv_a")).toEqual([]);
  });

  it("an in-flight send that fails after a switch does not clobber the now-active session", async () => {
    // Companion to the routing fix (Copilot review): a send to session B can
    // still be in flight when the user switches to A. If B's POST then fails,
    // its catch must NOT reset A's status/activeResponse. The vehicle is a
    // *first* send (B idle → alreadyStreaming=false), so the catch's
    // status-reset branch is live; a queued send would have alreadyStreaming
    // =true and skip it, masking the bug.
    seedSession("conv_a");
    useChatStore.setState({
      conversationId: "conv_b",
      abortController: new AbortController(),
      status: "idle",
    });

    // Hold B's POST open so it is still in flight across the switch, then
    // resolve it as a 500 so postEvent throws into the catch.
    let failPost: () => void = () => {};
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/sessions/conv_b/events" && init?.method === "POST") {
        return new Promise<Response>((resolve) => {
          failPost = () => resolve(mockResponse({}, { ok: false, status: 500 }));
        });
      }
      return defaultFetchHandler(input, init);
    });

    const p1 = useChatStore.getState().send("msg1", "agent_xyz");
    await tick();

    // Switch to A, then simulate A having its own in-flight streaming turn.
    await useChatStore.getState().switchTo("conv_a");
    const aResponse = { responseId: "resp_a", state: "streaming" as const, error: null };
    useChatStore.setState({
      status: "streaming",
      sessionStatus: "running",
      activeResponse: aResponse,
    });

    // B's POST fails (500) → postEvent throws → send's catch runs.
    failPost();
    await p1;

    const state = useChatStore.getState();
    // A's UI is untouched by B's failed send. Without the catch-block guard,
    // finalizeActive("failed") + set({status:"idle"}) would run against the
    // active store (A), flipping status to "idle" and activeResponse.state to
    // "failed".
    expect(state.conversationId).toBe("conv_a");
    expect(state.status).toBe("streaming");
    expect(state.sessionStatus).toBe("running");
    expect(state.activeResponse).toEqual(aResponse);
  });
});

describe("chatStore — send (file attachments)", () => {
  it("refreshes the pending entry with real file_ids after upload", async () => {
    // Claude-native's session.input.consumed is text-only, so the
    // consumed handler merges pending file blocks with server text;
    // pending must already carry real ids or the bubble renders the
    // chip forever.
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
    });

    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/v1/sessions/conv_existing/resources/files")) {
        return mockResponse({
          id: "file_real_abc123",
          name: "photo.png",
          metadata: { filename: "photo.png", bytes: 10, created_at: 0 },
        });
      }
      return defaultFetchHandler(input, init);
    });

    const file = new File(["fake-bytes"], "photo.png", { type: "image/png" });
    await useChatStore.getState().send("look at this", "agent_xyz", [file]);

    const state = useChatStore.getState();
    expect(state.pendingUserMessages).toHaveLength(1);
    // Real upload id, not "pending:photo.png".
    expect(state.pendingUserMessages[0]!.content).toEqual([
      { type: "input_image", file_id: "file_real_abc123", filename: "photo.png" },
      { type: "input_text", text: "look at this" },
    ]);
  });

  it("gives same-named attachments distinct optimistic ids", async () => {
    // Pasted screenshots all arrive named "image.png". The optimistic
    // "pending:" placeholder must key on File identity, not the name, or the
    // two blocks collide on one id — React dedupes on the shared render key
    // and strands a ghost chip until a refresh swaps in the server ids.
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
    });

    // Hold the upload open so we can inspect the optimistic bubble before
    // real ids land.
    let releaseUpload: () => void = () => {};
    const uploadGate = new Promise<void>((resolve) => {
      releaseUpload = resolve;
    });
    let uploadSeq = 0;
    fetchMock.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/v1/sessions/conv_existing/resources/files")) {
        await uploadGate;
        uploadSeq += 1;
        return mockResponse({
          id: `file_real_${uploadSeq}`,
          name: "image.png",
          metadata: { filename: "image.png", bytes: 10, created_at: 0 },
        });
      }
      return defaultFetchHandler(input, init);
    });

    const a = new File(["a"], "image.png", { type: "image/png" });
    const b = new File(["b"], "image.png", { type: "image/png" });
    const sendPromise = useChatStore.getState().send("two shots", "agent_xyz", [a, b]);

    // Optimistic bubble, before the upload resolves: two image blocks with
    // distinct placeholder ids so both chips render.
    const optimistic = useChatStore.getState().pendingUserMessages[0]!.content;
    const imageIds = optimistic
      .filter((c) => c.type === "input_image")
      .map((c) => (c as { file_id: string }).file_id);
    expect(imageIds).toHaveLength(2);
    expect(new Set(imageIds).size).toBe(2);

    releaseUpload();
    await sendPromise;
  });

  it("preserves the real file_id through a text-only consumed event", async () => {
    // End-to-end claude-native: upload → text-only consumed event →
    // promoted bubble must carry the real id so UserBubble takes the
    // <img> branch instead of the chip.
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
    });

    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/v1/sessions/conv_existing/resources/files")) {
        return mockResponse({
          id: "file_real_xyz789",
          name: "screenshot.png",
          metadata: { filename: "screenshot.png", bytes: 10, created_at: 0 },
        });
      }
      return defaultFetchHandler(input, init);
    });

    const file = new File(["bytes"], "screenshot.png", { type: "image/png" });
    await useChatStore.getState().send("whats going on", "agent_xyz", [file]);

    handleSessionEvent({
      type: "session_input_consumed",
      itemId: "msg_persisted_1",
      itemType: "message",
      data: {
        role: "user",
        content: [
          {
            type: "input_text",
            text: "[Attached: /tmp/uploads/screenshot.png]\n\nwhats going on",
          },
        ],
      },
    });

    const state = useChatStore.getState();
    expect(state.pendingUserMessages).toEqual([]);
    const promoted = state.blocks[0] as UserMessageBlock;
    expect(promoted.type).toBe("user_message");
    expect(promoted.ctx.itemId).toBe("msg_persisted_1");
    // input_text still carries "[Attached: ...]"; ChatPage strips it
    // via ATTACHED_RE at render time.
    expect(promoted.content).toEqual([
      { type: "input_image", file_id: "file_real_xyz789", filename: "screenshot.png" },
      {
        type: "input_text",
        text: "[Attached: /tmp/uploads/screenshot.png]\n\nwhats going on",
      },
    ]);
  });

  it("promotes real file_ids on the sending conversation when the upload outlives a switch", async () => {
    // The upload can be slow, so the user may background the conversation while
    // it is in flight. The refresh must target the conversation that SENT the
    // attachment: resolving it late from the visible conversation left the
    // sender's bubble on `pending:<filename>` ids, and claude-native's text-only
    // `session.input.consumed` then falls back to those placeholders — committing
    // an attachment the server never gave an id.
    seedSession("conv_upload", []);
    seedSession("conv_visible", []);
    let releaseUpload: () => void = () => {};
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/v1/sessions/conv_upload/resources/files")) {
        return new Promise<Response>((resolve) => {
          releaseUpload = () =>
            resolve(
              mockResponse({
                id: "file_real_bg",
                name: "bg.png",
                metadata: { filename: "bg.png", bytes: 10, created_at: 0 },
              }),
            );
        });
      }
      return defaultFetchHandler(input, init);
    });

    await useChatStore.getState().switchTo("conv_upload");
    const file = new File(["bytes"], "bg.png", { type: "image/png" });
    const sending = useChatStore.getState().send("with a picture", "agent_xyz", [file]);
    await tick();

    // Navigate away while the upload is still open.
    await useChatStore.getState().switchTo("conv_visible");
    releaseUpload();
    await sending;

    // The sender's bubble carries the real id...
    const sender = conversationRegistry.peek("conv_upload")!.getState();
    expect(sender.pendingUserMessages[0]!.content).toEqual([
      { type: "input_image", file_id: "file_real_bg", filename: "bg.png" },
      { type: "input_text", text: "with a picture" },
    ]);
    // ...and the conversation the user is looking at was never touched.
    expect(useChatStore.getState().pendingUserMessages).toEqual([]);
  });

  it("does not hand the upload to the interrupt marker that precedes it", async () => {
    // Steering mid-tool-use makes Claude write its own "[Request interrupted
    // by user...]" record BEFORE the steering message, and the forwarder
    // mirrors both back as consumed events. The marker was never queued
    // here, so the FIFO-head fallback must not pop the optimistic bubble for
    // it — otherwise the marker renders as raw user text beside the
    // screenshots and the real message lands as a blank bubble.
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
    });

    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/v1/sessions/conv_existing/resources/files")) {
        return mockResponse({
          id: "file_real_shot",
          name: "shot.png",
          metadata: { filename: "shot.png", bytes: 10, created_at: 0 },
        });
      }
      return defaultFetchHandler(input, init);
    });

    const file = new File(["bytes"], "shot.png", { type: "image/png" });
    await useChatStore.getState().send("", "agent_xyz", [file]);

    handleSessionEvent({
      type: "session_input_consumed",
      itemId: "msg_interrupt",
      itemType: "message",
      data: {
        role: "user",
        content: [{ type: "input_text", text: "[Request interrupted by user for tool use]" }],
      },
    });

    // Marker committed bare, optimistic bubble untouched.
    const afterMarker = useChatStore.getState();
    expect(afterMarker.pendingUserMessages).toHaveLength(1);
    const marker = afterMarker.blocks[0] as UserMessageBlock;
    expect(marker.content).toEqual([
      { type: "input_text", text: "[Request interrupted by user for tool use]" },
    ]);

    handleSessionEvent({
      type: "session_input_consumed",
      itemId: "msg_steer",
      itemType: "message",
      data: {
        role: "user",
        content: [{ type: "input_text", text: "[Attached: /tmp/uploads/shot.png]" }],
      },
    });

    // The upload landed on the message that actually queued it.
    const state = useChatStore.getState();
    expect(state.pendingUserMessages).toEqual([]);
    const steered = state.blocks[1] as UserMessageBlock;
    expect(steered.ctx.itemId).toBe("msg_steer");
    expect(steered.content).toEqual([
      { type: "input_image", file_id: "file_real_shot", filename: "shot.png" },
      { type: "input_text", text: "[Attached: /tmp/uploads/shot.png]" },
    ]);
  });

  it("keeps the optimistic bubble's stable key on the native path (no pending_id adoption)", async () => {
    // The native POST returns a pending_id, but the optimistic bubble
    // must KEEP its client temp id as its React key — swapping to the
    // server id mid-send remounts the bubble (a visible flink). The
    // image (real upload id) stays on the entry regardless.
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
    });

    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/v1/sessions/conv_existing/resources/files")) {
        return mockResponse({
          id: "file_real_native",
          name: "diagram.png",
          metadata: { filename: "diagram.png", bytes: 10, created_at: 0 },
        });
      }
      // Native message POST hands back a pending_id (no item_id).
      if (url.endsWith("/v1/sessions/conv_existing/events")) {
        return mockResponse({ queued: true, pending_id: "pending_native_1" });
      }
      return defaultFetchHandler(input, init);
    });

    const file = new File(["bytes"], "diagram.png", { type: "image/png" });
    await useChatStore.getState().send("draw this", "agent_xyz", [file]);

    // The bubble keeps its client temp id (stable key) — NOT the server
    // pending id — and carries the real-id image.
    const afterSend = useChatStore.getState();
    expect(afterSend.pendingUserMessages).toHaveLength(1);
    expect(afterSend.pendingUserMessages[0]!.tempId).toMatch(/^pend_/);
    expect(afterSend.pendingUserMessages[0]!.content).toEqual([
      { type: "input_image", file_id: "file_real_native", filename: "diagram.png" },
      { type: "input_text", text: "draw this" },
    ]);

    // Text-only consume (transcript round-trip). clearedPendingId names
    // the server id, which the optimistic bubble does not carry, so the
    // FIFO head path promotes it — and still merges the image.
    handleSessionEvent({
      type: "session_input_consumed",
      itemId: "msg_native_1",
      itemType: "message",
      clearedPendingId: "pending_native_1",
      data: {
        role: "user",
        content: [{ type: "input_text", text: "[Attached: /tmp/diagram.png]\n\ndraw this" }],
      },
    });

    const state = useChatStore.getState();
    expect(state.pendingUserMessages).toEqual([]);
    const promoted = state.blocks[0] as UserMessageBlock;
    // The image survived the promotion — merged ahead of the text-only
    // transcript content.
    expect(promoted.content).toEqual([
      { type: "input_image", file_id: "file_real_native", filename: "diagram.png" },
      { type: "input_text", text: "[Attached: /tmp/diagram.png]\n\ndraw this" },
    ]);
  });

  it("reuses a prior upload when re-sending the same File after a failed post", async () => {
    // send()'s first attempt uploads then fails at the post; the caller retries
    // with the same File. The upload must not run twice (which would orphan the
    // first blob) — the second send reuses the cached file_id.
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
    });
    let uploads = 0;
    let failPost = true;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/v1/sessions/conv_existing/resources/files")) {
        uploads += 1;
        return mockResponse({
          id: "file_dedupe_send",
          name: "photo.png",
          metadata: { filename: "photo.png", bytes: 10, created_at: 0 },
        });
      }
      if (url.endsWith("/v1/sessions/conv_existing/events") && init?.method === "POST") {
        if (failPost) return mockResponse({}, { ok: false, status: 500 });
      }
      return defaultFetchHandler(input, init);
    });

    const file = new File(["fake-bytes"], "photo.png", { type: "image/png" });
    await useChatStore.getState().send("look at this", "agent_xyz", [file]);
    expect(uploads).toBe(1);

    // Retry with the SAME File object → cached upload is reused.
    failPost = false;
    await useChatStore.getState().send("look at this", "agent_xyz", [file]);
    expect(uploads).toBe(1);
  });

  it.each(["foreground", "background"])(
    "releases a failed %s upload batch's quota and reuploads its files on retry",
    async (path) => {
      seedConversationsCache([conv("conv_active", "running"), conv("conv_existing", "idle")]);
      useChatStore.setState({
        conversationId: path === "foreground" ? "conv_existing" : "conv_active",
        abortController: new AbortController(),
      });
      const stored = new Set<string>();
      const deleted: string[] = [];
      const posted: unknown[] = [];
      let uploads = 0;
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.endsWith("/v1/sessions/conv_existing/resources/files") && init?.method === "POST") {
          uploads += 1;
          if (stored.size === 2) {
            return mockResponse({ detail: "Attachment quota reached" }, { ok: false, status: 413 });
          }
          const id = `file_${uploads}`;
          stored.add(id);
          return mockResponse({ id });
        }
        if (url.includes("/resources/files/") && init?.method === "DELETE") {
          const id = url.split("/").at(-1)!;
          deleted.push(id);
          stored.delete(id);
          return mockResponse({ deleted: true });
        }
        if (url.endsWith("/v1/sessions/conv_existing/events") && init?.method === "POST") {
          posted.push(JSON.parse(init.body as string).data.content);
        }
        return defaultFetchHandler(input, init);
      });
      const files = ["first.zip", "second.zip", "third.zip"].map(
        (name) => new File(["content"], name, { type: "application/zip" }),
      );
      const submit = async (batch: File[]) => {
        if (path === "foreground") {
          await useChatStore.getState().send("read these", "agent_xyz", batch);
        } else {
          initChatStore(client);
          useChatStore.setState({
            queuedMessages: [
              {
                queueId: "q_batch",
                conversationId: "conv_existing",
                text: "read these",
                files: batch,
              },
            ],
          });
          useChatStore.getState().flushBackgroundQueues();
          await tick();
          await tick();
        }
      };

      await submit(files);

      expect(uploads).toBe(3);
      expect(deleted.sort()).toEqual(["file_1", "file_2"]);
      expect(stored.size).toBe(0);
      expect(posted).toEqual([]);
      if (path === "foreground") {
        // The failed batch waits on its bubble until the user removes it.
        const parked = useChatStore.getState().failedUploads;
        expect(parked).toHaveLength(1);
        parked[0]!.uploadFailure!.remove();
        expect(useChatStore.getState().failedSendDraft).toBeNull();
        expect(useChatStore.getState().failedUploads).toEqual([]);
      } else {
        expect(useChatStore.getState().queuedMessages[0]?.files).toEqual(files);
      }

      await submit([files[0]!]);
      await submit([files[1]!]);

      expect(uploads).toBe(5);
      expect([...stored]).toEqual(["file_4", "file_5"]);
      expect(posted).toEqual([
        [
          { type: "input_file", file_id: "file_4", filename: "first.zip" },
          { type: "input_text", text: "read these" },
        ],
        [
          { type: "input_file", file_id: "file_5", filename: "second.zip" },
          { type: "input_text", text: "read these" },
        ],
      ]);
    },
  );

  it("keeps previously posted attachments when a later upload batch fails", async () => {
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
    });
    const uploaded: string[] = [];
    const deleted: string[] = [];
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/v1/sessions/conv_existing/resources/files") && init?.method === "POST") {
        const name = ((init.body as FormData).get("file") as File).name;
        uploaded.push(name);
        if (name === "rejected.zip") {
          return mockResponse({ detail: "Attachment quota reached" }, { ok: false, status: 413 });
        }
        return mockResponse({ id: `file_${uploaded.length}` });
      }
      if (url.includes("/resources/files/") && init?.method === "DELETE") {
        deleted.push(url.split("/").at(-1)!);
        return mockResponse({ deleted: true });
      }
      return defaultFetchHandler(input, init);
    });
    const files = ["posted.zip", "new.zip", "rejected.zip"].map(
      (name) => new File(["content"], name, { type: "application/zip" }),
    );

    await useChatStore.getState().send("first", "agent_xyz", [files[0]!]);
    await useChatStore.getState().send("second", "agent_xyz", files);
    // Removing the parked batch must leave the delivered message's resource alone.
    useChatStore.getState().failedUploads[0]!.uploadFailure!.remove();
    await useChatStore.getState().send("reuse posted", "agent_xyz", [files[0]!]);

    expect(uploaded).toEqual(["posted.zip", "new.zip", "rejected.zip"]);
    expect(deleted).toEqual(["file_2"]);
    expect(useChatStore.getState().pendingUserMessages.at(-1)?.content).toContainEqual({
      type: "input_file",
      file_id: "file_1",
      filename: "posted.zip",
    });
  });

  it("keeps an overlapping send's attachment when an earlier upload batch fails", async () => {
    vi.useFakeTimers();
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
    });
    const deleted: string[] = [];
    const posted: unknown[] = [];
    let uploads = 0;
    let rejectUpload!: () => void;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/v1/sessions/conv_existing/resources/files") && init?.method === "POST") {
        if (((init.body as FormData).get("file") as File).name === "rejected.zip") {
          return new Promise<Response>((resolve) => {
            rejectUpload = () =>
              resolve(
                mockResponse({ detail: "Attachment quota reached" }, { ok: false, status: 413 }),
              );
          });
        }
        uploads += 1;
        return mockResponse({ id: `file_${uploads}` });
      }
      if (url.includes("/resources/files/") && init?.method === "DELETE") {
        deleted.push(url.split("/").at(-1)!);
        return mockResponse({ deleted: true });
      }
      if (url.endsWith("/v1/sessions/conv_existing/events") && init?.method === "POST") {
        posted.push(JSON.parse(init.body as string).data.content);
      }
      return defaultFetchHandler(input, init);
    });
    const shared = new File(["content"], "shared.zip", { type: "application/zip" });
    const rejected = new File(["content"], "rejected.zip", { type: "application/zip" });

    const firstSend = useChatStore.getState().send("first", "agent_xyz", [shared, rejected]);
    await vi.advanceTimersByTimeAsync(1);
    expect(rejectUpload).toBeDefined();
    expect(uploads).toBe(1);

    const secondSend = useChatStore.getState().send("second", "agent_xyz", [shared]);
    await vi.advanceTimersByTimeAsync(1);
    expect(posted).toEqual([]);
    await vi.advanceTimersByTimeAsync(180_000);
    await secondSend;

    expect(uploads).toBe(2);
    expect(posted).toEqual([
      [
        { type: "input_file", file_id: "file_2", filename: "shared.zip" },
        { type: "input_text", text: "second" },
      ],
    ]);
    rejectUpload();
    await firstSend;

    expect(deleted).toEqual(["file_1"]);
  });

  it("continues failed-batch cleanup after a deletion fails and preserves the upload error", async () => {
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
    });
    const deleted: string[] = [];
    let uploads = 0;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/v1/sessions/conv_existing/resources/files") && init?.method === "POST") {
        uploads += 1;
        return uploads === 3
          ? mockResponse({ detail: "Attachment quota reached" }, { ok: false, status: 413 })
          : mockResponse({ id: `file_${uploads}` });
      }
      if (url.includes("/resources/files/") && init?.method === "DELETE") {
        const id = url.split("/").at(-1)!;
        deleted.push(id);
        return id === "file_1"
          ? mockResponse({ detail: "Cleanup unavailable" }, { ok: false, status: 503 })
          : mockResponse({ deleted: true });
      }
      return defaultFetchHandler(input, init);
    });
    const files = ["first.zip", "second.zip", "third.zip"].map(
      (name) => new File(["content"], name, { type: "application/zip" }),
    );
    const onError = vi.fn();

    await useChatStore.getState().send("read these", "agent_xyz", files, { onError });

    expect(deleted.sort()).toEqual(["file_1", "file_2"]);
    expect(onError).toHaveBeenCalledWith("Attachment quota reached");
  });

  it("keeps a rejected upload's message on its bubble until the user removes it", async () => {
    // A 415 on an unsupported attachment keeps the typed text on its bubble with the
    // server's reason, not "415". Nothing is restored to the composer.
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
    });
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/v1/sessions/conv_existing/resources/files")) {
        return mockResponse(
          {
            detail:
              "Unsupported attachment type 'application/zip'. Only images, " +
              "PDF, and text/code files can be attached.",
          },
          { ok: false, status: 415 },
        );
      }
      return defaultFetchHandler(input, init);
    });

    const zip = new File([new Uint8Array(4)], "photos.zip", { type: "application/zip" });
    await useChatStore.getState().send("summarize these photos", "agent_xyz", [zip]);

    const state = useChatStore.getState();
    // Never reached the server, so nothing is in the transcript's pending queue either.
    expect(state.pendingUserMessages).toEqual([]);
    expect(state.failedSendDraft).toBeNull();
    expect(state.blocks.some((b) => b.type === "error")).toBe(false);
    expect(state.failedUploads).toHaveLength(1);
    expect(state.failedUploads[0]!.uploadFailure!.message).toContain(
      "Unsupported attachment type 'application/zip'",
    );
    expect(state.failedUploads[0]!.content[0]).toMatchObject({ type: "input_file" });

    expect(state.failedUploads[0]!.content).toContainEqual({
      type: "input_text",
      text: "summarize these photos",
    });

    state.failedUploads[0]!.uploadFailure!.remove();
    expect(useChatStore.getState().failedUploads).toEqual([]);
    expect(useChatStore.getState().failedSendDraft).toBeNull();
  });

  it("keeps quote provenance client-side and returns it with a failed send", async () => {
    const replyDraft: StoredReplyDraft = {
      version: 1,
      quotes: [{ before: "intro\n> authored\ncontinued", text: "Actual Reply card" }],
      text: "Answer\n\n",
    };
    const text = serializeReplyDraft(replyDraft);
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
    });
    let posted: unknown;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith("/v1/sessions/conv_existing/events") && init?.method === "POST") {
        posted = JSON.parse(String(init.body));
        return mockResponse({ detail: "temporarily unavailable" }, { ok: false, status: 503 });
      }
      return defaultFetchHandler(input, init);
    });
    await useChatStore.getState().send(text, "agent_xyz", undefined, { replyDraft });
    expect(posted).toEqual({
      type: "message",
      data: {
        role: "user",
        content: [{ type: "input_text", text }],
        stable_id: expect.any(String),
      },
    });
    expect(useChatStore.getState().failedSendDraft).toMatchObject({ text, replyDraft, files: [] });
  });
});

describe("chatStore — delivered-but-unacked send", () => {
  // A network failure on the send POST only proves the acknowledgement was lost;
  // the committed item arriving under the send's stable id proves delivery.

  const errorCards = () =>
    useChatStore.getState().blocks.filter((block): block is ErrorBlock => block.type === "error");

  it.each([
    ["message", () => useChatStore.getState().send("summarize the deploy status", "agent_xyz")],
    [
      "slash command",
      () => useChatStore.getState().sendSlashCommand("grill-me", "review this", "agent_xyz"),
    ],
  ])("marks a %s as still sending while its POST goes unanswered", async (_kind, sendInput) => {
    vi.useFakeTimers();
    onTestFinished(() => {
      vi.useRealTimers();
    });
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
    });
    let answerPost: () => void = () => {};
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith("/v1/sessions/conv_existing/events") && init?.method === "POST") {
        // Rejects on abort like a real fetch, so the settled send shows it was never cancelled.
        return new Promise<Response>((resolve, reject) => {
          init.signal?.addEventListener("abort", () => reject(init.signal?.reason));
          answerPost = () => resolve(mockResponse({ queued: true, item_id: "ci_mock" }));
        });
      }
      return defaultFetchHandler(input, init);
    });
    const pending = () => useChatStore.getState().pendingUserMessages;

    const sent = sendInput();
    await vi.advanceTimersByTimeAsync(SEND_STILL_SENDING_AFTER_MS - 1);
    expect(pending()).toHaveLength(1);
    expect(pending()[0]!.stillSending).toBeUndefined();
    await vi.advanceTimersByTimeAsync(1);
    expect(pending()[0]!.stillSending).toBe(true);

    answerPost();
    await sent;
    expect(pending()).toEqual([expect.objectContaining({ posted: true })]);
  });

  it("retracts the failed-send draft and card when its message commits under the send's stable id", async () => {
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
    });
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith("/v1/sessions/conv_existing/events") && init?.method === "POST") {
        return Promise.reject(new TypeError("Failed to fetch"));
      }
      return defaultFetchHandler(input, init);
    });
    await useChatStore.getState().send("summarize the deploy status", "agent_xyz");
    const draft = useChatStore.getState().failedSendDraft;
    expect(draft).toMatchObject({ text: "summarize the deploy status", serverRefused: false });
    const stableId = draft?.stableId;
    expect(stableId).toBeTruthy();
    expect(errorCards()).toEqual([
      expect.objectContaining({ message: "Failed to fetch", unansweredSend: { stableId } }),
    ]);

    handleSessionEvent({
      type: "session_input_consumed",
      itemId: stableId!,
      itemType: "message",
      data: {
        role: "user",
        content: [{ type: "input_text", text: "summarize the deploy status" }],
      },
    });

    expect(useChatStore.getState().failedSendDraft).toBeNull();
    expect(errorCards()).toEqual([]);
    const last = useChatStore.getState().blocks.at(-1) as UserMessageBlock;
    expect(last.type).toBe("user_message");
    expect(last.ctx.itemId).toBe(stableId);
  });

  /** Fail every events POST for conv_existing as a dropped connection does. */
  function dropEventPosts(): void {
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith("/v1/sessions/conv_existing/events") && init?.method === "POST") {
        return Promise.reject(new TypeError("Load failed"));
      }
      return defaultFetchHandler(input, init);
    });
  }

  /** Commit a native transcript mirror, which carries its own item id. */
  function commitMirror(itemId: string, text: string): void {
    handleSessionEvent({
      type: "session_input_consumed",
      itemId,
      itemType: "message",
      data: { role: "user", content: [{ type: "input_text", text }] },
      createdBy: "user@example.com",
    });
  }

  it("retracts a native send's failure card once its transcript mirror commits", async () => {
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
      isNativeTerminalSession: true,
    });
    commitMirror("0".repeat(32), "file a single PR");
    dropEventPosts();
    await useChatStore.getState().send("file a single PR", "agent_xyz");
    expect(errorCards()).toEqual([
      expect.objectContaining({
        message: "Load failed",
        unansweredSend: { stableId: expect.any(String), text: "file a single PR" },
      }),
    ]);

    // Only the send's own mirror counts: not other text, not text that merely
    // ends the same way, and not a late copy of the earlier message.
    commitMirror("1".repeat(32), "something else");
    commitMirror("2".repeat(32), "please file a single PR");
    commitMirror("0".repeat(32), "file a single PR");
    expect(errorCards()).toHaveLength(1);
    commitMirror("3".repeat(32), "[Attached: /tmp/notes.md]\n\nfile a single PR");
    expect(errorCards()).toEqual([]);
  });

  it("lets one native mirror retract only one of two identical failure cards", async () => {
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
      isNativeTerminalSession: true,
    });
    dropEventPosts();
    await useChatStore.getState().send("ship it", "agent_xyz");
    await useChatStore.getState().send("ship it", "agent_xyz");
    expect(errorCards()).toHaveLength(2);

    commitMirror("1".repeat(32), "ship it");
    expect(errorCards()).toHaveLength(1);
    commitMirror("2".repeat(32), "ship it");
    expect(errorCards()).toEqual([]);
  });

  it("flips a restored draft to delivered and stops the stable-id reuse", () => {
    const stableId = "a".repeat(32);
    useChatStore.setState({
      conversationId: "conv_existing",
      restoredSendDraft: {
        conversationId: "conv_existing",
        stableId,
        text: "resend me",
        files: [],
        delivered: false,
      },
      pendingRetryStableId: stableId,
    });

    handleSessionEvent({
      type: "session_input_consumed",
      itemId: stableId,
      itemType: "message",
      data: { role: "user", content: [{ type: "input_text", text: "resend me" }] },
    });

    expect(useChatStore.getState().restoredSendDraft).toMatchObject({ stableId, delivered: true });
    expect(useChatStore.getState().pendingRetryStableId).toBeNull();
  });

  it("hands back no draft or card when the message committed before the send failure settled", async () => {
    const stableId = "b".repeat(32);
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
    });
    // The committed item beats the fetch rejection through (stream raced ahead).
    handleSessionEvent({
      type: "session_input_consumed",
      itemId: stableId,
      itemType: "message",
      data: {
        role: "user",
        content: [{ type: "input_text", text: "summarize the deploy status" }],
      },
    });
    // send() reuses this as the stable id, pinning the send to the committed item.
    useChatStore.setState({ pendingRetryStableId: stableId });
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith("/v1/sessions/conv_existing/events") && init?.method === "POST") {
        return Promise.reject(new TypeError("Failed to fetch"));
      }
      return defaultFetchHandler(input, init);
    });

    await useChatStore.getState().send("summarize the deploy status", "agent_xyz");

    expect(useChatStore.getState().failedSendDraft).toBeNull();
    expect(useChatStore.getState().pendingUserMessages).toEqual([]);
    expect(errorCards()).toEqual([]);
  });

  it("marks the draft server-refused when the POST is answered with an Omnigent error", async () => {
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
    });
    // The server persisted the message, then the runner rejected the forward.
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith("/v1/sessions/conv_existing/events") && init?.method === "POST") {
        return mockResponse(
          { error: { code: "runner_unavailable", message: "Runner rejected the message: busy" } },
          { ok: false, status: 503 },
        );
      }
      return defaultFetchHandler(input, init);
    });

    await useChatStore.getState().send("summarize the deploy status", "agent_xyz");

    expect(useChatStore.getState().failedSendDraft).toMatchObject({
      text: "summarize the deploy status",
      serverRefused: true,
    });
    // An answered refusal is a real failure: its card names no send to retract it.
    expect(errorCards()).toHaveLength(1);
    expect(errorCards()[0]).not.toHaveProperty("unansweredSend");
  });

  // A runner's refusal as the server records it on the session and returns it with the 503.
  const runnerRefusal = {
    code: "runner_rejected_event",
    message:
      "runner_credentials_unavailable: Host credential service could not supply credentials.",
    title: "The host couldn't get workspace credentials, so this turn didn't start.",
    remediation: "Check the host's workspace sign-in, then send the message again.",
  };

  function refuseSends(statusBeforeAnswer: boolean): () => void {
    const publishRefusal = () =>
      handleSessionEvent({
        type: "session_status",
        conversationId: "conv_existing",
        status: "failed",
        error: runnerRefusal,
      });
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith("/v1/sessions/conv_existing/events") && init?.method === "POST") {
        if (statusBeforeAnswer) publishRefusal();
        return mockResponse(
          {
            error: {
              code: "runner_unavailable",
              message: `Runner rejected the message: ${runnerRefusal.message}`,
              session_error: runnerRefusal,
            },
          },
          { ok: false, status: 503 },
        );
      }
      return defaultFetchHandler(input, init);
    });
    return publishRefusal;
  }

  it.each([
    ["before", "idle", true, false],
    ["after", "idle", false, false],
    ["before", "streaming", true, true],
    ["after", "streaming", false, true],
  ])(
    "shows a runner's refusal once when its failed status arrives %s the POST answer (%s)",
    async (_order, _turn, statusBeforeAnswer, midTurn) => {
      useChatStore.setState({
        conversationId: "conv_existing",
        abortController: new AbortController(),
        ...(midTurn
          ? {
              status: "streaming" as const,
              activeResponse: { responseId: "resp_in_flight", state: "streaming", error: null },
            }
          : {}),
      });
      const publishRefusal = refuseSends(statusBeforeAnswer);

      await useChatStore.getState().send("summarize the deploy status", "agent_xyz");
      if (!statusBeforeAnswer) publishRefusal();

      expect(errorCards()).toEqual([expect.objectContaining(runnerRefusal)]);
      expect(useChatStore.getState().failedSendDraft).toMatchObject({
        text: "summarize the deploy status",
        serverRefused: true,
      });
    },
  );

  it.each([
    ["arrived", true],
    ["was missed", false],
  ])(
    "shows a later turn's failure after a refused send whose status %s",
    async (_status, statusDelivered) => {
      useChatStore.setState({
        conversationId: "conv_existing",
        abortController: new AbortController(),
      });
      const publishRefusal = refuseSends(false);
      await useChatStore.getState().send("summarize the deploy status", "agent_xyz");
      if (statusDelivered) publishRefusal();

      useChatStore.setState({
        status: "streaming",
        activeResponse: { responseId: "resp_later", state: "streaming", error: null },
      });
      publishRefusal();

      expect(errorCards()).toEqual([
        expect.objectContaining(runnerRefusal),
        expect.objectContaining({ ...runnerRefusal, fromSessionStatus: true }),
      ]);
    },
  );

  it.each([
    ["before", true],
    ["after", false],
  ])(
    "shows a refused slash command once mid-turn when its status arrives %s the POST answer",
    async (_order, statusBeforeAnswer) => {
      useChatStore.setState({
        conversationId: "conv_existing",
        abortController: new AbortController(),
        status: "streaming",
        activeResponse: { responseId: "resp_in_flight", state: "streaming", error: null },
      });
      const publishRefusal = refuseSends(statusBeforeAnswer);

      await useChatStore.getState().sendSlashCommand("grill-me", "review this", "agent_xyz");
      if (!statusBeforeAnswer) publishRefusal();

      expect(errorCards()).toEqual([expect.objectContaining(runnerRefusal)]);
    },
  );

  it("shows a card for each refused send with the same reason", async () => {
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
    });
    refuseSends(true);

    await useChatStore.getState().send("summarize the deploy status", "agent_xyz");
    useChatStore.setState({ failedSendDraft: null });
    await useChatStore.getState().send("summarize the deploy status", "agent_xyz");

    expect(errorCards()).toEqual([
      expect.objectContaining(runnerRefusal),
      expect.objectContaining(runnerRefusal),
    ]);
  });

  it("still hands back a server-refused draft whose persisted item is in the transcript", async () => {
    const stableId = "e".repeat(32);
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
      // A snapshot merge already rendered the persisted item; the server then
      // answers the retry POST with a refusal, so the message still never ran.
      blocks: itemsToBlocks([{ ...userMessage("refused_retry", "resend me"), id: stableId }]),
      pendingRetryStableId: stableId,
    });
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith("/v1/sessions/conv_existing/events") && init?.method === "POST") {
        return mockResponse(
          { error: { code: "runner_unavailable", message: "Runner rejected the message: busy" } },
          { ok: false, status: 503 },
        );
      }
      return defaultFetchHandler(input, init);
    });

    await useChatStore.getState().send("resend me", "agent_xyz");

    // Persistence is not delivery for a refused send: the draft comes back.
    expect(useChatStore.getState().failedSendDraft).toMatchObject({
      text: "resend me",
      stableId,
      serverRefused: true,
    });
  });

  // The body of the events POST `send()` issued for conv_existing.
  function postedEvent(): { data: { stable_id: string; content: { text?: string }[] } } {
    const call = fetchMock.mock.calls.find(
      ([input, init]) =>
        String(input).endsWith("/v1/sessions/conv_existing/events") &&
        (init as RequestInit | undefined)?.method === "POST",
    );
    expect(call).toBeDefined();
    return JSON.parse((call![1] as RequestInit).body as string);
  }

  function armRestoredDraft(
    stableId: string,
    restored: { files?: File[]; replyDraft?: StoredReplyDraft; serverRefused?: boolean } = {},
  ): void {
    const { serverRefused } = restored;
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
      restoredSendDraft: {
        conversationId: "conv_existing",
        stableId,
        text: "resend me",
        files: restored.files ?? [],
        ...(restored.replyDraft ? { replyDraft: restored.replyDraft } : {}),
        ...(serverRefused !== undefined ? { serverRefused } : {}),
        delivered: false,
      },
      pendingRetryStableId: stableId,
    });
  }

  it("resends an untouched restored draft under its original stable id", async () => {
    const stableId = "c".repeat(32);
    armRestoredDraft(stableId);

    await useChatStore.getState().send("resend me", "agent_xyz");

    // Same body, same id: the server dedupes it to the item it already holds.
    expect(postedEvent().data.stable_id).toBe(stableId);
    expect(useChatStore.getState().pendingRetryStableId).toBeNull();
  });

  it("keeps a refused draft whose untouched retry fails before the server answers", async () => {
    const stableId = "b".repeat(32);
    armRestoredDraft(stableId, { serverRefused: true });
    // The refused attempt's item is already in the transcript (the server
    // persists before it forwards); the retry then dies on the network.
    useChatStore.setState({
      blocks: itemsToBlocks([{ ...userMessage("refused_first", "resend me"), id: stableId }]),
    });
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith("/v1/sessions/conv_existing/events") && init?.method === "POST") {
        return Promise.reject(new TypeError("Failed to fetch"));
      }
      return defaultFetchHandler(input, init);
    });

    await useChatStore.getState().send("resend me", "agent_xyz");

    // That item is the first attempt's trace, not proof this retry was taken:
    // the draft comes back, still refused, under the same id.
    expect(postedEvent().data.stable_id).toBe(stableId);
    expect(useChatStore.getState().failedSendDraft).toMatchObject({
      text: "resend me",
      stableId,
      serverRefused: true,
    });
  });

  it("hands back no draft when a refused retry is acknowledged before its POST dies", async () => {
    const stableId = "f".repeat(32);
    armRestoredDraft(stableId, { serverRefused: true });
    useChatStore.setState({
      blocks: itemsToBlocks([{ ...userMessage("refused_first", "resend me"), id: stableId }]),
    });
    // The retry's POST stays in flight until the test fails it.
    let failPost!: (reason: Error) => void;
    const pending = new Promise<Response>((_resolve, reject) => {
      failPost = reject;
    });
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith("/v1/sessions/conv_existing/events") && init?.method === "POST") {
        return pending;
      }
      return defaultFetchHandler(input, init);
    });

    const sending = useChatStore.getState().send("resend me", "agent_xyz");
    await vi.waitFor(() => expect(postedEvent().data.stable_id).toBe(stableId));
    // The runner took the retry: its acknowledgement arrives over the stream
    // before the POST settles, and then the POST's own answer is lost.
    handleSessionEvent({
      type: "session_input_consumed",
      itemId: stableId,
      itemType: "message",
      data: { role: "user", content: [{ type: "input_text", text: "resend me" }] },
    });
    failPost(new TypeError("Failed to fetch"));
    await sending;

    // The live acknowledgement outranks the carried-over refusal: nothing is
    // restored for a prompt the runner has confirmed taking.
    const state = useChatStore.getState();
    expect(state.failedSendDraft).toBeNull();
    expect(state.restoredSendDraft).toBeNull();
    expect(state.pendingRetryStableId).toBeNull();
  });

  /**
   * Fail the events POST on the network while a reconnect snapshot has already
   * put the send's item in the transcript, and answer the follow-up snapshot
   * fetch with `verdict`.
   */
  function failPostWithItemInTranscript(
    stableId: string,
    verdict: () => Response | Promise<Response>,
  ): void {
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
      blocks: itemsToBlocks([{ ...userMessage("persisted_mid_send", "resend me"), id: stableId }]),
      pendingRetryStableId: stableId,
    });
    let posted = false;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/v1/sessions/conv_existing/events") && init?.method === "POST") {
        posted = true;
        return Promise.reject(new TypeError("Failed to fetch"));
      }
      // Only the snapshot fetched AFTER the failed POST carries the verdict.
      if (
        posted &&
        url.split("?")[0] === "/v1/sessions/conv_existing" &&
        (init?.method ?? "GET") === "GET"
      ) {
        return verdict();
      }
      return defaultFetchHandler(input, init);
    });
  }

  it("restores a refused draft when the mid-send snapshot predates the rejection", async () => {
    const stableId = "a".repeat(32);
    // The snapshot merged mid-send saw the persisted item; the runner refused
    // it afterwards and the 503 never arrived. A fresh snapshot knows.
    failPostWithItemInTranscript(stableId, () =>
      mockResponse({
        id: "conv_existing",
        agent_id: "agent_xyz",
        status: "failed",
        created_at: 0,
        items: [],
        last_task_error: {
          code: "runner_rejected_event",
          message: "Runner rejected the message: busy",
          item_id: stableId,
        },
      }),
    );

    await useChatStore.getState().send("resend me", "agent_xyz");

    expect(useChatStore.getState().failedSendDraft).toMatchObject({
      text: "resend me",
      stableId,
      serverRefused: true,
    });
  });

  it("hands back no draft when a fresh snapshot shows the send was taken", async () => {
    const stableId = "b".repeat(32);
    failPostWithItemInTranscript(stableId, () =>
      mockResponse({
        id: "conv_existing",
        agent_id: "agent_xyz",
        status: "running",
        created_at: 0,
        items: [],
      }),
    );

    await useChatStore.getState().send("resend me", "agent_xyz");

    expect(useChatStore.getState().failedSendDraft).toBeNull();
  });

  it("restores the draft unsettled when the verdict fetch fails too", async () => {
    const stableId = "c".repeat(32);
    failPostWithItemInTranscript(stableId, () => {
      throw new TypeError("Failed to fetch");
    });

    await useChatStore.getState().send("resend me", "agent_xyz");

    // Nothing affirmative either way: the text comes back, flagged so the
    // composer does not drop it on the stale item, and the next live
    // acknowledgement or snapshot settles it.
    const draft = useChatStore.getState().failedSendDraft;
    expect(draft).toMatchObject({
      text: "resend me",
      stableId,
      serverRefused: false,
      unsettled: true,
    });
    expect(committedItemProvesDelivery(useChatStore.getState().blocks, draft!)).toBe(false);
  });

  it("hands back no draft when the acknowledgement lands during the verdict fetch", async () => {
    const stableId = "d".repeat(32);
    let verdictRequested = false;
    let failVerdict!: (reason: Error) => void;
    const pendingVerdict = new Promise<Response>((_resolve, reject) => {
      failVerdict = reject;
    });
    failPostWithItemInTranscript(stableId, () => {
      verdictRequested = true;
      return pendingVerdict;
    });

    const sending = useChatStore.getState().send("resend me", "agent_xyz");
    await vi.waitFor(() => expect(verdictRequested).toBe(true));
    // The runner took the send after all: its acknowledgement arrives over the
    // stream while the verdict request is still out, which then fails too.
    handleSessionEvent({
      type: "session_input_consumed",
      itemId: stableId,
      itemType: "message",
      data: { role: "user", content: [{ type: "input_text", text: "resend me" }] },
    });
    failVerdict(new TypeError("Failed to fetch"));
    await sending;

    const state = useChatStore.getState();
    expect(state.failedSendDraft).toBeNull();
    expect(state.restoredSendDraft).toBeNull();
    expect(state.pendingRetryStableId).toBeNull();
  });

  it("mints a fresh stable id when the restored draft was edited before the resend", async () => {
    const stableId = "d".repeat(32);
    armRestoredDraft(stableId);

    await useChatStore.getState().send("resend me, but edited", "agent_xyz");

    // The server would dedupe the old id to the ORIGINAL text and run the edit
    // without persisting it, so an edited resend must not reuse the id.
    const posted = postedEvent();
    expect(posted.data.content[0]?.text).toBe("resend me, but edited");
    expect(posted.data.stable_id).toMatch(/^[0-9a-f]{32}$/);
    expect(posted.data.stable_id).not.toBe(stableId);
    expect(useChatStore.getState().pendingRetryStableId).toBeNull();
  });

  it("mints a fresh stable id when a restored attachment was dropped before the resend", async () => {
    const stableId = "e".repeat(32);
    armRestoredDraft(stableId, { files: [new File(["notes"], "notes.txt")] });

    // Same text, but the restored attachment is gone: not the same message.
    await useChatStore.getState().send("resend me", "agent_xyz");

    expect(postedEvent().data.stable_id).not.toBe(stableId);
  });

  it("mints a fresh stable id when the reply metadata changed before the resend", async () => {
    const stableId = "f".repeat(32);
    armRestoredDraft(stableId);
    const replyDraft: StoredReplyDraft = {
      version: 1,
      quotes: [{ before: "", text: "quoted card" }],
      text: "resend me",
    };

    await useChatStore.getState().send("resend me", "agent_xyz", undefined, { replyDraft });

    expect(postedEvent().data.stable_id).not.toBe(stableId);
  });

  it("drops the restoration tracker once the restored draft is submitted", async () => {
    const stableId = "a".repeat(32);
    armRestoredDraft(stableId);

    await useChatStore.getState().send("resend me, but edited", "agent_xyz");

    // The composer no longer holds the restored text, so delivery evidence for
    // the old send must not arm a retraction against whatever comes next.
    expect(useChatStore.getState().restoredSendDraft).toBeNull();
    handleSessionEvent({
      type: "session_input_consumed",
      itemId: stableId,
      itemType: "message",
      data: { role: "user", content: [{ type: "input_text", text: "resend me" }] },
    });
    expect(useChatStore.getState().restoredSendDraft).toBeNull();
    expect(useChatStore.getState().pendingRetryStableId).toBeNull();
  });

  it("drops the restoration tracker when the restored draft is queued instead", () => {
    const stableId = "b".repeat(32);
    armRestoredDraft(stableId);

    useChatStore.getState().enqueueMessage("resend me, but edited");

    expect(useChatStore.getState().restoredSendDraft).toBeNull();
    expect(useChatStore.getState().pendingRetryStableId).toBeNull();
  });
});

describe("chatStore — stop", () => {
  it("posts {type: 'interrupt'} to the events endpoint without aborting the local stream", async () => {
    const controller = new AbortController();
    useChatStore.setState({
      conversationId: "conv_abc",
      abortController: controller,
    });

    useChatStore.getState().stop();
    await tick();

    const events = fetchMock.mock.calls.filter(([u]) =>
      String(u).endsWith("/v1/sessions/conv_abc/events"),
    );
    expect(events).toHaveLength(1);
    const body = JSON.parse((events[0]![1] as RequestInit).body as string);
    expect(body).toEqual({ type: "interrupt", data: {} });
    // Local stream stays open after stop — only switchTo / unload
    // tears it down.
    expect(controller.signal.aborted).toBe(false);
  });

  it("keeps the turn stopping until the server takes the interrupt, then clears it", async () => {
    useChatStore.setState({
      conversationId: "conv_abc",
      pendingUserMessages: [
        {
          tempId: "pend_1",
          content: [{ type: "input_text", text: "stop me" }],
        },
      ],
      activeResponse: { responseId: "resp_1", state: "streaming", error: null },
      status: "streaming",
      sessionStatus: "running",
    });
    seedConversationsCache([conv("conv_abc", "running")]);

    useChatStore.getState().stop();

    // Until the server takes it, the agent is still working.
    expect(useChatStore.getState()).toMatchObject({
      stopRequested: true,
      status: "streaming",
      sessionStatus: "running",
      activeResponse: { state: "streaming" },
    });
    await vi.waitFor(() => expect(useChatStore.getState().stopRequested).toBe(false));
    const state = useChatStore.getState();
    expect(state.pendingUserMessages).toEqual([]);
    expect(state.status).toBe("idle");
    expect(state.sessionStatus).toBe("idle");
    expect(state.activeResponse).toEqual({
      responseId: "resp_1",
      state: "cancelled",
      error: null,
    });
    expect(readConversationRows()[0]?.status).toBe("idle");
  });

  it("leaves a non-streaming activeResponse untouched on stop", async () => {
    // Pins the `state === "streaming"` guard: stop() still clears the working
    // state, but must NOT overwrite a non-streaming activeResponse (dropping the
    // guard would clobber a completed response with a cancelled decoration).
    useChatStore.setState({
      conversationId: "conv_abc",
      pendingUserMessages: [
        { tempId: "pend_1", content: [{ type: "input_text", text: "stop me" }] },
      ],
      activeResponse: { responseId: "resp_1", state: "completed", error: null },
      status: "streaming",
      sessionStatus: "running",
    });
    seedConversationsCache([conv("conv_abc", "running")]);

    useChatStore.getState().stop();

    await vi.waitFor(() => expect(useChatStore.getState().stopRequested).toBe(false));
    const state = useChatStore.getState();
    expect(state.pendingUserMessages).toEqual([]);
    expect(state.status).toBe("idle");
    expect(state.sessionStatus).toBe("idle");
    // Untouched — the guard skipped the cancelled overwrite.
    expect(state.activeResponse).toEqual({
      responseId: "resp_1",
      state: "completed",
      error: null,
    });
    expect(readConversationRows()[0]?.status).toBe("idle");
  });

  it("no-op when no session is bound", () => {
    useChatStore.getState().stop();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  describe("when the interrupt doesn't land", () => {
    function runningTurn() {
      useChatStore.setState({
        conversationId: "conv_abc",
        activeResponse: { responseId: "resp_1", state: "streaming", error: null },
        status: "streaming",
        sessionStatus: "running",
      });
    }

    /** Answer the session's interrupt POSTs with *answer*, counting them. */
    function answerInterrupts(answer: () => Response | Promise<Response>): { posts: number } {
      const seen = { posts: 0 };
      fetchMock.mockImplementation((input, init) => {
        if (String(input).endsWith("/v1/sessions/conv_abc/events")) {
          seen.posts += 1;
          return Promise.resolve(answer());
        }
        return defaultFetchHandler(input, init);
      });
      return seen;
    }

    it("gives the turn back with a notice when the interrupt fails", async () => {
      const shown = vi.spyOn(toast, "error");
      onTestFinished(() => shown.mockRestore());
      runningTurn();
      answerInterrupts(() => mockResponse({}, { ok: false, status: 500 }));

      useChatStore.getState().stop();

      await vi.waitFor(() => expect(useChatStore.getState().stopRequested).toBe(false));
      expect(useChatStore.getState()).toMatchObject({
        status: "streaming",
        sessionStatus: "running",
        activeResponse: { state: "streaming" },
      });
      expect(shown).toHaveBeenCalledWith(
        "The stop didn't reach the agent, so it's still working. Try again.",
      );
    });

    it("says calmly that a rate-limited interrupt didn't reach the agent", async () => {
      const shown = vi.spyOn(toast, "warning");
      onTestFinished(() => shown.mockRestore());
      runningTurn();
      // A wait past the retry budget: the request layer gives up at once.
      answerInterrupts(
        () =>
          new Response(JSON.stringify({ error: { code: "rate_limited", message: "slow down" } }), {
            status: 429,
            headers: { "Content-Type": "application/json", "Retry-After": "120" },
          }),
      );

      useChatStore.getState().stop();

      await vi.waitFor(() => expect(useChatStore.getState().stopRequested).toBe(false));
      expect(useChatStore.getState().sessionStatus).toBe("running");
      expect(shown).toHaveBeenCalledWith(
        "Rate limited: the stop didn't reach the agent, so it's still working. Try again shortly.",
      );
    });

    it("sends one interrupt however often Stop is pressed while it waits", async () => {
      runningTurn();
      let accept = () => {};
      const seen = answerInterrupts(
        () =>
          new Promise<Response>((resolve) => {
            accept = () => resolve(mockResponse({ queued: false }));
          }),
      );

      useChatStore.getState().stop();
      await vi.waitFor(() => expect(seen.posts).toBe(1));
      useChatStore.getState().stop();
      await tick();

      expect(seen.posts).toBe(1);
      accept();
      await vi.waitFor(() => expect(useChatStore.getState().sessionStatus).toBe("idle"));
    });

    it("resends a rate-limited stop on its own and stops once it lands", async () => {
      vi.useFakeTimers();
      onTestFinished(() => {
        vi.useRealTimers();
      });
      runningTurn();
      const seen = answerInterrupts(() =>
        seen.posts === 1
          ? new Response(
              JSON.stringify({ error: { code: "rate_limited", message: "slow down" } }),
              {
                status: 429,
                headers: { "Content-Type": "application/json", "Retry-After": "1" },
              },
            )
          : mockResponse({ queued: false }),
      );

      useChatStore.getState().stop();
      await vi.waitFor(() => expect(seen.posts).toBe(1));
      expect(useChatStore.getState().stopRequested).toBe(true);
      await vi.advanceTimersByTimeAsync(3_000);

      expect(seen.posts).toBe(2);
      expect(useChatStore.getState()).toMatchObject({
        stopRequested: false,
        sessionStatus: "idle",
      });
    });

    it("gives up on a stop whose resend timer fired past its budget", async () => {
      vi.useFakeTimers();
      onTestFinished(() => {
        vi.useRealTimers();
      });
      const warned = vi.spyOn(toast, "warning");
      onTestFinished(() => warned.mockRestore());
      runningTurn();
      const seen = answerInterrupts(
        () =>
          new Response(JSON.stringify({ error: { code: "rate_limited", message: "slow down" } }), {
            status: 429,
            headers: { "Content-Type": "application/json", "Retry-After": "1" },
          }),
      );

      useChatStore.getState().stop();
      await vi.waitFor(() => expect(seen.posts).toBe(1));
      // The refusal is handled and its resend scheduled (at least 1 s out).
      await vi.advanceTimersByTimeAsync(100);
      // A sleeping laptop: the clock moves past the budget before the timer runs.
      const realNow = Date.now.bind(Date);
      const clock = vi.spyOn(Date, "now").mockImplementation(() => realNow() + 61_000);
      onTestFinished(() => clock.mockRestore());
      await vi.advanceTimersByTimeAsync(5_000);

      expect(seen.posts).toBe(1);
      expect(useChatStore.getState().stopRequested).toBe(false);
      expect(warned).toHaveBeenCalledTimes(1);
    });

    it("doesn't resend a refused interrupt once its turn has ended", async () => {
      vi.useFakeTimers();
      onTestFinished(() => {
        vi.useRealTimers();
      });
      const warned = vi.spyOn(toast, "warning");
      onTestFinished(() => warned.mockRestore());
      runningTurn();
      const seen = answerInterrupts(
        () =>
          new Response(JSON.stringify({ error: { code: "rate_limited", message: "slow down" } }), {
            status: 429,
            headers: { "Content-Type": "application/json", "Retry-After": "1" },
          }),
      );

      useChatStore.getState().stop();
      await vi.waitFor(() => expect(seen.posts).toBe(1));
      handleSessionEvent({ type: "session_status", conversationId: "conv_abc", status: "idle" });
      await vi.advanceTimersByTimeAsync(10_000);

      // A resend now could only stop the next turn.
      expect(seen.posts).toBe(1);
      expect(useChatStore.getState().stopRequested).toBe(false);
      expect(warned).not.toHaveBeenCalled();
    });

    it("keeps a refused stop through a parked turn's waiting edge", async () => {
      vi.useFakeTimers();
      onTestFinished(() => {
        vi.useRealTimers();
      });
      runningTurn();
      const seen = answerInterrupts(
        () =>
          new Response(JSON.stringify({ error: { code: "rate_limited", message: "slow down" } }), {
            status: 429,
            headers: { "Content-Type": "application/json", "Retry-After": "1" },
          }),
      );

      useChatStore.getState().stop();
      await vi.waitFor(() => expect(seen.posts).toBe(1));
      // Parked on async work; it can resume, so the user's stop still stands.
      handleSessionEvent({ type: "session_status", conversationId: "conv_abc", status: "waiting" });
      await vi.advanceTimersByTimeAsync(5_000);

      expect(seen.posts).toBeGreaterThan(1);
      expect(useChatStore.getState().stopRequested).toBe(true);
    });

    /** Refuse the session's interrupts with a 429 and accept its messages, counting both. */
    function refuseInterrupts(): { interrupts: number; messages: number } {
      const seen = { interrupts: 0, messages: 0 };
      fetchMock.mockImplementation((input, init) => {
        if (String(input).endsWith("/v1/sessions/conv_abc/events")) {
          if (String(init?.body ?? "").includes('"interrupt"')) {
            seen.interrupts += 1;
            return Promise.resolve(
              new Response(
                JSON.stringify({ error: { code: "rate_limited", message: "slow down" } }),
                {
                  status: 429,
                  headers: { "Content-Type": "application/json", "Retry-After": "1" },
                },
              ),
            );
          }
          seen.messages += 1;
          return Promise.resolve(mockResponse({ queued: false }));
        }
        return defaultFetchHandler(input, init);
      });
      return seen;
    }

    it("drops a refused stop once the user starts the next turn from waiting", async () => {
      vi.useFakeTimers();
      onTestFinished(() => {
        vi.useRealTimers();
      });
      runningTurn();
      const seen = refuseInterrupts();

      useChatStore.getState().stop();
      await vi.waitFor(() => expect(seen.interrupts).toBe(1));
      handleSessionEvent({ type: "session_status", conversationId: "conv_abc", status: "waiting" });
      expect(useChatStore.getState().stopRequested).toBe(true);
      await useChatStore.getState().send("next task", "agent_xyz");
      await vi.advanceTimersByTimeAsync(10_000);

      // A resend now could only stop the turn the user just started.
      expect(seen.messages).toBe(1);
      expect(seen.interrupts).toBe(1);
      expect(useChatStore.getState().stopRequested).toBe(false);
    });

    it("drops a refused stop once a later turn is running", async () => {
      vi.useFakeTimers();
      onTestFinished(() => {
        vi.useRealTimers();
      });
      runningTurn();
      const seen = refuseInterrupts();

      useChatStore.getState().stop();
      await vi.waitFor(() => expect(seen.interrupts).toBe(1));
      handleSessionEvent({
        type: "session_status",
        conversationId: "conv_abc",
        status: "running",
        responseId: "resp_2",
      });
      await vi.advanceTimersByTimeAsync(10_000);

      expect(seen.interrupts).toBe(1);
      expect(useChatStore.getState().stopRequested).toBe(false);
    });

    it("drops a stop sent before its turn's id once a later turn runs", async () => {
      vi.useFakeTimers();
      onTestFinished(() => {
        vi.useRealTimers();
      });
      // Just sent: the latch is on, but no response id has arrived yet.
      useChatStore.setState({
        conversationId: "conv_abc",
        activeResponse: null,
        status: "streaming",
        sessionStatus: "idle",
      });
      const seen = refuseInterrupts();

      useChatStore.getState().stop();
      await vi.waitFor(() => expect(seen.interrupts).toBe(1));
      handleSessionEvent({
        type: "session_status",
        conversationId: "conv_abc",
        status: "running",
        responseId: "resp_1",
      });
      handleSessionEvent({ type: "session_status", conversationId: "conv_abc", status: "waiting" });
      // Another client starts the next turn.
      handleSessionEvent({
        type: "session_status",
        conversationId: "conv_abc",
        status: "running",
        responseId: "resp_2",
      });
      await vi.advanceTimersByTimeAsync(10_000);

      expect(seen.interrupts).toBe(1);
      expect(useChatStore.getState().stopRequested).toBe(false);
    });

    it("drops a stop, saying so, when its turn comes back from waiting as one it can't confirm", async () => {
      vi.useFakeTimers();
      onTestFinished(() => {
        vi.useRealTimers();
      });
      const noticed = vi.spyOn(toast, "info");
      onTestFinished(() => noticed.mockRestore());
      // A native turn whose status edges name no response.
      useChatStore.setState({
        conversationId: "conv_abc",
        activeResponse: null,
        status: "idle",
        sessionStatus: "running",
      });
      const seen = refuseInterrupts();

      useChatStore.getState().stop();
      await vi.waitFor(() => expect(seen.interrupts).toBe(1));
      handleSessionEvent({ type: "session_status", conversationId: "conv_abc", status: "waiting" });
      expect(useChatStore.getState().stopRequested).toBe(true);
      // A bare running edge: the same turn resuming, or another client's next one.
      handleSessionEvent({ type: "session_status", conversationId: "conv_abc", status: "running" });
      await vi.advanceTimersByTimeAsync(10_000);

      expect(seen.interrupts).toBe(1);
      expect(useChatStore.getState().stopRequested).toBe(false);
      expect(noticed).toHaveBeenCalledWith(
        "Couldn't confirm the stop reached the agent. If it's still working, press Interrupt again.",
      );
    });

    it("keeps a stop through waiting when its own turn resumes", async () => {
      vi.useFakeTimers();
      onTestFinished(() => {
        vi.useRealTimers();
      });
      useChatStore.setState({
        conversationId: "conv_abc",
        activeResponse: { responseId: "resp_1", state: "streaming", error: null },
        status: "streaming",
        sessionStatus: "running",
      });
      const seen = refuseInterrupts();

      useChatStore.getState().stop();
      await vi.waitFor(() => expect(seen.interrupts).toBe(1));
      handleSessionEvent({
        type: "session_status",
        conversationId: "conv_abc",
        status: "waiting",
        responseId: "resp_1",
      });
      handleSessionEvent({
        type: "session_status",
        conversationId: "conv_abc",
        status: "running",
        responseId: "resp_1",
      });
      await vi.advanceTimersByTimeAsync(3_000);

      expect(useChatStore.getState().stopRequested).toBe(true);
      expect(seen.interrupts).toBeGreaterThanOrEqual(2);
    });

    it("ties a stop to the running turn, not a finished one still on screen", async () => {
      vi.useFakeTimers();
      onTestFinished(() => {
        vi.useRealTimers();
      });
      // Turn A finished and stays on screen; another client's turn B runs, its id not yet seen.
      useChatStore.setState({
        conversationId: "conv_abc",
        activeResponse: { responseId: "resp_a", state: "completed", error: null },
        status: "idle",
        sessionStatus: "running",
      });
      const seen = refuseInterrupts();

      useChatStore.getState().stop();
      await vi.waitFor(() => expect(seen.interrupts).toBe(1));
      handleSessionEvent({
        type: "session_status",
        conversationId: "conv_abc",
        status: "running",
        responseId: "resp_b",
      });
      // B is the turn the stop was for: it keeps stopping and goes again.
      await vi.advanceTimersByTimeAsync(3_000);
      expect(useChatStore.getState().stopRequested).toBe(true);
      expect(seen.interrupts).toBeGreaterThanOrEqual(2);
      const sent = seen.interrupts;
      // Only a later turn C ends it.
      handleSessionEvent({
        type: "session_status",
        conversationId: "conv_abc",
        status: "running",
        responseId: "resp_c",
      });
      await vi.advanceTimersByTimeAsync(10_000);

      expect(useChatStore.getState().stopRequested).toBe(false);
      expect(seen.interrupts).toBe(sent);
    });

    it("doesn't carry a stop pressed after its turn ended into another client's turn", async () => {
      vi.useFakeTimers();
      onTestFinished(() => {
        vi.useRealTimers();
      });
      // Reopened after its turn ended: only background work is left, with no turn id.
      useChatStore.setState({
        conversationId: "conv_abc",
        activeResponse: null,
        status: "idle",
        sessionStatus: "waiting",
        backgroundTaskCount: 1,
      });
      const seen = refuseInterrupts();

      useChatStore.getState().stop();
      await vi.waitFor(() => expect(seen.interrupts).toBe(1));
      expect(useChatStore.getState().stopRequested).toBe(true);
      // Another client starts the next turn while the stop waits out its limit.
      handleSessionEvent({
        type: "session_status",
        conversationId: "conv_abc",
        status: "running",
        responseId: "resp_2",
      });
      await vi.advanceTimersByTimeAsync(10_000);

      expect(seen.interrupts).toBe(1);
      expect(useChatStore.getState().stopRequested).toBe(false);
    });

    it("leaves a newer stop alone when an older interrupt fails late", async () => {
      const failed = vi.spyOn(toast, "error");
      onTestFinished(() => failed.mockRestore());
      runningTurn();
      const answers: ((response: Response) => void)[] = [];
      const seen = answerInterrupts(
        () =>
          new Promise<Response>((resolve) => {
            answers.push(resolve);
          }),
      );

      useChatStore.getState().stop();
      await vi.waitFor(() => expect(seen.posts).toBe(1));
      handleSessionEvent({ type: "session_status", conversationId: "conv_abc", status: "idle" });
      // The next turn starts, and the user stops it too.
      useChatStore.setState({
        status: "streaming",
        sessionStatus: "running",
        activeResponse: { responseId: "resp_2", state: "streaming", error: null },
      });
      useChatStore.getState().stop();
      await vi.waitFor(() => expect(seen.posts).toBe(2));
      answers[0]!(mockResponse({}, { ok: false, status: 500 }));
      await tick();
      await tick();

      expect(useChatStore.getState().stopRequested).toBe(true);
      expect(failed).not.toHaveBeenCalled();
      answers[1]!(mockResponse({ queued: false }));
      await vi.waitFor(() => expect(useChatStore.getState().sessionStatus).toBe("idle"));
    });

    it("leaves a turn that ended on its own, and its next one, alone", async () => {
      runningTurn();
      let accept = () => {};
      answerInterrupts(
        () =>
          new Promise<Response>((resolve) => {
            accept = () => resolve(mockResponse({ queued: false }));
          }),
      );

      useChatStore.getState().stop();
      handleSessionEvent({ type: "session_status", conversationId: "conv_abc", status: "idle" });
      expect(useChatStore.getState().stopRequested).toBe(false);
      // A new turn starts before the old interrupt's answer arrives.
      useChatStore.setState({
        status: "streaming",
        sessionStatus: "running",
        activeResponse: { responseId: "resp_2", state: "streaming", error: null },
      });
      accept();
      await tick();
      await tick();

      expect(useChatStore.getState()).toMatchObject({
        sessionStatus: "running",
        activeResponse: { responseId: "resp_2", state: "streaming" },
      });
    });
  });
});
