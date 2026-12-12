import type * as IdentityModule from "@/lib/identity";
import {
  acceptedFirstInput,
  noteSessionCreatedHere,
  onFirstInputAccepted,
  resetSessionCreations,
} from "@/lib/sessionCreations";

import { getCurrentUserId } from "@/lib/identity";
import {
  clearSessionDrafts,
  getSessionDraft,
  promoteSessionDraft,
  setSessionDraft,
} from "@/lib/sessionDrafts";
import { RATE_LIMITED_WAIT_MAX_MS } from "@/lib/rateLimitedRetry";
import { latestActivityErrorState } from "@/lib/sessionError";
import { getSessionSlim } from "@/lib/sessionsApi";
import {
  clearUnsentSends,
  peekQueuedSends,
  peekUnsentSend,
  peekUnsentSends,
  rememberUnsentSend,
} from "@/lib/unsentSends";
import { continuePlanMessage, stopPlanMessage } from "@/lib/workflow";
import {
  RATE_LIMITED_AFTER_REFUSALS,
  noteAnswered,
  noteRateLimited,
  resetRateLimitWindowForTests,
} from "@/lib/throttleWindow";
import { RateLimitBanner } from "@/components/RateLimitBanner";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render } from "@testing-library/react";
import { createElement } from "react";
import { trackPlanStop, usePlanStops } from "@/store/planStops";
import { sentXhrs } from "@/test/fetchBackedXhr";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import {
  beginLocalConversation,
  handleSessionEvent,
  holdsInitialDraft,
  isRateLimitHeld,
  hydrateLocalConversation,
  isTempConvId,
  releaseConversation,
  retryConversationLoad,
  SESSION_READ_TIMEOUT_MS,
  settleLaunchNote,
  showLaunchNote,
  withdrawLaunchNote,
  useChatStore,
  type PendingUserMessage,
  type QueuedMessage,
} from "./chatStore";
import { conversationRegistry } from "./conversationRegistry";
import { setStreamSlotManagerForTest } from "./streamSlots";
import { uploadProgressKey, useUploadProgressStore } from "./uploadProgress";

import {
  assistantMessage,
  client,
  closeOpenEmptyStreams,
  conv,
  defaultFetchHandler,
  fetchMock,
  holdNextSessionSnapshot,
  makeFakeSlotManager,
  mockResponse,
  pushableStream,
  readConversationRows,
  seedConversationsCache,
  seedSession,
  sse,
  tick,
  userMessage,
  type StreamSink,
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

describe("chatStore — send (first-send ordering)", () => {
  it("creates session → binds stream → posts message (in order)", async () => {
    seedSession("conv_new");
    const invalidateSpy = vi.spyOn(client, "invalidateQueries");

    let navigatedTo: string | null = null;
    await useChatStore.getState().send("hi", "agent_xyz", undefined, {
      onConversationCreated: (id) => {
        navigatedTo = id;
      },
    });

    // Order of fetch calls during first send: POST /v1/sessions →
    // GET /v1/runners → PATCH /v1/sessions/{id} →
    // GET /v1/sessions/{id}/stream → metadata/items hydration →
    // POST /v1/sessions/{id}/events.
    const calls = fetchMock.mock.calls.map(([u, init]) => ({
      url: String(u),
      method: (init as RequestInit | undefined)?.method ?? "GET",
    }));
    expect(calls[0]).toEqual({ url: "/v1/sessions", method: "POST" });
    expect(calls[1]).toEqual({ url: "/v1/runners", method: "GET" });
    expect(calls[2]).toEqual({ url: "/v1/sessions/conv_new", method: "PATCH" });
    expect(calls[3]?.url).toBe("/v1/sessions/conv_new/stream");
    const metadataIndex = calls.findIndex(
      (call) => call.url.split("?")[0] === "/v1/sessions/conv_new" && call.method === "GET",
    );
    const itemsIndex = calls.findIndex((call) =>
      call.url.startsWith("/v1/sessions/conv_new/items"),
    );
    const eventIndex = calls.findIndex(
      (call) => call.url === "/v1/sessions/conv_new/events" && call.method === "POST",
    );
    expect(metadataIndex).toBeGreaterThan(3);
    expect(itemsIndex).toBeGreaterThan(3);
    expect(eventIndex).toBeGreaterThan(Math.max(metadataIndex, itemsIndex));

    // POST /v1/sessions body: durable agent_id (NOT name) + empty initial_items.
    const createBody = JSON.parse((fetchMock.mock.calls[0]![1] as RequestInit).body as string);
    expect(createBody).toEqual({ agent_id: "agent_xyz", initial_items: [] });

    // POST /v1/events body: a user message event.
    const bindBody = JSON.parse((fetchMock.mock.calls[2]![1] as RequestInit).body as string);
    expect(bindBody).toEqual({ runner_id: "runner_ui_test" });

    const eventBody = JSON.parse(
      (fetchMock.mock.calls[eventIndex]![1] as RequestInit).body as string,
    );
    expect(eventBody).toEqual({
      type: "message",
      data: {
        role: "user",
        content: [{ type: "input_text", text: "hi" }],
        stable_id: expect.any(String),
      },
    });

    expect(navigatedTo).toBe("conv_new");
    expect(useChatStore.getState().conversationId).toBe("conv_new");

    // The user's input lands in `pendingUserMessages` (sidecar) with
    // a client-side tempId. It migrates into `blocks` via FIFO when
    // `session.input.consumed` arrives on the stream — that step is
    // covered separately in the handleSessionEvent tests.
    const state = useChatStore.getState();
    expect(state.pendingUserMessages).toHaveLength(1);
    expect(state.pendingUserMessages[0]!.content).toEqual([{ type: "input_text", text: "hi" }]);
    expect(state.pendingUserMessages[0]!.tempId).toMatch(/^pend_/);
    // No premature insertion into `blocks` — those are reserved for
    // server-acked + streamed content, plus snapshot hydration.
    expect(state.blocks.filter((b) => b.type === "user_message")).toHaveLength(0);

    expect(invalidateSpy).toHaveBeenCalledTimes(2);
    expect(invalidateSpy.mock.calls.map(([arg]) => arg)).toEqual([
      { queryKey: ["conversations"] },
      { queryKey: ["conversations"] },
    ]);
  });

  it("serializes rapid-fire sends so POSTs reach the server in submission order", async () => {
    // Existing, already-bound conversation: send() skips session-create and
    // the stream rebind, so the only network call is POST /events.
    useChatStore.setState({
      conversationId: "conv_x",
      abortController: new AbortController(),
      status: "idle",
    });

    // Control /events resolution: each POST returns a deferred promise so the
    // test can hold the first one open and observe whether the next fires.
    const eventBodies: string[] = [];
    const resolvers: (() => void)[] = [];
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/sessions/conv_x/events" && init?.method === "POST") {
        eventBodies.push(init.body as string);
        return new Promise<Response>((resolve) => {
          resolvers.push(() => resolve(mockResponse({ queued: true, item_id: "ci_mock" })));
        });
      }
      return defaultFetchHandler(input, init);
    });

    const textOf = (body: string): string =>
      (JSON.parse(body).data.content[0] as { text: string }).text;

    // Fire three sends WITHOUT awaiting — simulates rapid Enter presses.
    const p1 = useChatStore.getState().send("1", "agent_xyz");
    const p2 = useChatStore.getState().send("2", "agent_xyz");
    const p3 = useChatStore.getState().send("3", "agent_xyz");

    await tick();
    // Serialization invariant: only the first POST is in flight; the second
    // and third are blocked on the prior send's completion. Without
    // serialization all three concurrent POSTs would already have fired,
    // and the server could accept them out of order.
    expect(eventBodies.map(textOf)).toEqual(["1"]);

    resolvers[0]!(); // complete send 1's POST → unblocks send 2
    await tick();
    expect(eventBodies.map(textOf)).toEqual(["1", "2"]);

    resolvers[1]!(); // complete send 2's POST → unblocks send 3
    await tick();
    expect(eventBodies.map(textOf)).toEqual(["1", "2", "3"]);

    resolvers[2]!();
    await Promise.all([p1, p2, p3]);

    // Final delivery order is exactly submission order.
    expect(eventBodies.map(textOf)).toEqual(["1", "2", "3"]);
  });

  it("serializes a second send issued while a NEW chat's session is still being created", async () => {
    // The narrowest ordering window, and the one a per-conversation chain
    // opens: the first send from `/` has no conversation id, so it takes a slot
    // under the new-session key. `ensureBoundSession` then publishes the real id
    // to the store BEFORE that send's POST — so a second send fired in that
    // window pins the real id and would key on an EMPTY chain, overtaking the
    // first. The first send's slot has to reach the real id before the id
    // becomes visible to anyone else.
    const eventBodies: string[] = [];
    const resolvers: (() => void)[] = [];
    seedSession("conv_new");
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/sessions/conv_new/events" && init?.method === "POST") {
        eventBodies.push(init.body as string);
        return new Promise<Response>((resolve) => {
          resolvers.push(() => resolve(mockResponse({ queued: true, item_id: "ci_mock" })));
        });
      }
      return defaultFetchHandler(input, init);
    });
    const textOf = (body: string): string =>
      (JSON.parse(body).data.content[0] as { text: string }).text;

    // Hold the bind's snapshot GET so `ensureBoundSession` parks INSIDE
    // `bindStream` — after it published the real id to the store, but before
    // the first send reaches its POST. That is the window, and it lasts as long
    // as the bind's network work does.
    let releaseSnapshot: (() => void) | null = null;
    const baseHandler = fetchMock.getMockImplementation()!;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      // Only the FIRST snapshot GET is held; later ones (the second send's
      // rebind check) pass through, so the latch isolates the window under test.
      if (
        /^\/v1\/sessions\/conv_new(\?|$)/.test(url) &&
        (init?.method ?? "GET") === "GET" &&
        releaseSnapshot === null
      ) {
        return new Promise<Response>((resolve) => {
          releaseSnapshot = () => resolve(baseHandler(input, init) as Promise<Response>);
        });
      }
      return baseHandler(input, init);
    });

    // First send from the landing route (conversationId === null).
    const p1 = useChatStore.getState().send("first", "agent_xyz");
    await tick();
    await tick();
    await tick();
    // The id is visible to any other send, but the first send is still parked
    // in its bind and has not reached `rekey` yet.
    expect(useChatStore.getState().conversationId).toBe("conv_new");
    expect(releaseSnapshot).not.toBeNull();

    // Second send now resolves `conv_new` as its own submit-time target.
    const p2 = useChatStore.getState().send("second", "agent_xyz");
    await tick();
    await tick();

    // The first send is still parked in its bind, so ITS post hasn't fired.
    // The second must not overtake it: pre-fix it keyed an empty chain (the
    // first send's slot was still under the new-session key) and fired here,
    // reaching the server before "first".
    expect(eventBodies.map(textOf)).toEqual([]);

    releaseSnapshot!();
    await tick();
    await tick();
    // The bind finished; the first send's POST goes out first, alone.
    expect(eventBodies.map(textOf)).toEqual(["first"]);

    // Releasing the first POST hands the chain to the second, which then runs
    // its own bind check + upload before posting.
    resolvers[0]!();
    /* oxlint-disable no-await-in-loop */
    for (let i = 0; i < 6; i++) await tick();
    /* oxlint-enable no-await-in-loop */
    expect(eventBodies.map(textOf)).toEqual(["first", "second"]);

    resolvers[1]!();
    await Promise.all([p1, p2]);
    // Delivery order is submission order.
    expect(eventBodies.map(textOf)).toEqual(["first", "second"]);
  });

  it("keeps a new chat's second message behind its rate-limited first", async () => {
    // Both sends start before the new chat's session exists, so neither knows its id yet.
    const eventBodies: string[] = [];
    seedSession("conv_new");
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/sessions/conv_new/events" && init?.method === "POST") {
        eventBodies.push(init.body as string);
        if (eventBodies.length === 1) {
          return Promise.resolve(
            new Response(
              JSON.stringify({ error: { code: "rate_limited", message: "Too many requests" } }),
              { status: 429, headers: { "Content-Type": "application/json", "Retry-After": "1" } },
            ),
          );
        }
        return mockResponse({ queued: true, item_id: "ci_mock" });
      }
      return defaultFetchHandler(input, init);
    });
    const textOf = (body: string): string =>
      (JSON.parse(body).data.content[0] as { text: string }).text;

    await Promise.all([
      useChatStore.getState().send("first", "agent_xyz"),
      useChatStore.getState().send("second", "agent_xyz"),
    ]);

    expect(eventBodies.map(textOf)).toEqual(["first"]);
    expect(useChatStore.getState().queuedMessages.map((m) => [m.text, m.conversationId])).toEqual([
      ["first", "conv_new"],
      ["second", "conv_new"],
    ]);
  });

  it("keeps three sends ordered across a new chat's id publication", async () => {
    // The chain has to migrate as ONE unit, carrying its already-queued
    // followers. Send 2 queues under the new-session key (before the id exists);
    // send 3 arrives after the id is published, so it keys the real id directly.
    // Moving only the creating send's slot left send 3 waiting on send 1 rather
    // than on send 2 — so both became runnable at once.
    //
    // The invariant is strict serialization, asserted by leaving send 2's POST
    // UNRESOLVED: send 3 must not reach the wire until send 2's has returned.
    // (Asserting only the final array can't catch this — with both in flight
    // the mock's microtask order still happens to append them in sequence,
    // while against a real server the two are racing.)
    const eventBodies: string[] = [];
    const resolvers: (() => void)[] = [];
    seedSession("conv_new");
    const baseHandler = fetchMock.getMockImplementation()!;
    let releaseSnapshot: (() => void) | null = null;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/sessions/conv_new/events" && init?.method === "POST") {
        eventBodies.push(init.body as string);
        return new Promise<Response>((resolve) => {
          resolvers.push(() => resolve(mockResponse({ queued: true, item_id: "ci_mock" })));
        });
      }
      // Hold the first bind's snapshot so send 1 parks inside `bindStream` with
      // the id already published — the window both followers land in.
      if (
        /^\/v1\/sessions\/conv_new(\?|$)/.test(url) &&
        (init?.method ?? "GET") === "GET" &&
        releaseSnapshot === null
      ) {
        return new Promise<Response>((resolve) => {
          releaseSnapshot = () => resolve(baseHandler(input, init) as Promise<Response>);
        });
      }
      return baseHandler(input, init);
    });
    const textOf = (body: string): string =>
      (JSON.parse(body).data.content[0] as { text: string }).text;

    // Sends 1 and 2 are submitted in the SAME tick, from the landing route: no
    // id exists yet, so both take slots under the new-session key. This has to
    // be synchronous — `rekey` fires as soon as `createSession` returns, so any
    // await here would let send 2 key the real id and miss the case under test.
    const p1 = useChatStore.getState().send("1", "agent_xyz");
    const p2 = useChatStore.getState().send("2", "agent_xyz");
    /* oxlint-disable no-await-in-loop */
    for (let i = 0; i < 3; i++) await tick();
    /* oxlint-enable no-await-in-loop */
    // The id is now visible, and send 1 is parked in its bind.
    expect(useChatStore.getState().conversationId).toBe("conv_new");
    expect(releaseSnapshot).not.toBeNull();
    // Send 3 resolves the real id and must queue behind send 2, not send 1.
    const p3 = useChatStore.getState().send("3", "agent_xyz");
    await tick();
    await tick();
    expect(eventBodies.map(textOf)).toEqual([]);

    releaseSnapshot!();
    /* oxlint-disable no-await-in-loop */
    for (let i = 0; i < 4; i++) await tick();
    /* oxlint-enable no-await-in-loop */
    // Send 1 posts alone — the followers are still chained behind it.
    expect(eventBodies.map(textOf)).toEqual(["1"]);

    // Release ONLY send 1. Send 2 may now post; send 3 must stay parked, because
    // its predecessor's POST has not returned. Pre-fix, send 3 waited on send 1
    // too, so it posts here alongside send 2 — two writes racing on one session.
    resolvers[0]!();
    /* oxlint-disable no-await-in-loop */
    for (let i = 0; i < 10; i++) await tick();
    /* oxlint-enable no-await-in-loop */
    expect(eventBodies.map(textOf)).toEqual(["1", "2"]);

    // Only now that send 2's POST has returned may send 3 go out.
    resolvers[1]!();
    /* oxlint-disable no-await-in-loop */
    for (let i = 0; i < 10; i++) await tick();
    /* oxlint-enable no-await-in-loop */
    expect(eventBodies.map(textOf)).toEqual(["1", "2", "3"]);

    resolvers[2]!();
    await Promise.all([p1, p2, p3]);
    expect(eventBodies.map(textOf)).toEqual(["1", "2", "3"]);
  });

  it("does not apply prior session config while creating a brand-new session", async () => {
    seedSession("conv_new");
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/sessions" && init?.method === "POST") {
        const body = init?.body;
        const parsed = body
          ? (JSON.parse(body as string) as { agent_id: string })
          : { agent_id: "?" };
        return mockResponse({
          id: "conv_new",
          agent_id: parsed.agent_id,
          status: "idle",
          created_at: 0,
          items: [],
          labels: { "omnigent.wrapper": "claude-code-native-ui" },
        });
      }
      return defaultFetchHandler(input, init);
    });
    useChatStore.setState({
      sessionModelOverride: "opus",
      sessionReasoningEffort: "max",
    });

    await useChatStore.getState().send("hi", "agent_xyz");

    // This fallback create path has no create-composer selection of its own.
    // Prior session state must affect neither the create POST nor a follow-up PATCH.
    const calls = fetchMock.mock.calls.map(([u, init]) => ({
      url: String(u),
      method: (init as RequestInit | undefined)?.method ?? "GET",
      body: (init as RequestInit | undefined)?.body
        ? JSON.parse((init as RequestInit).body as string)
        : undefined,
    }));
    expect(calls[0]).toMatchObject({
      url: "/v1/sessions",
      method: "POST",
      body: {
        agent_id: "agent_xyz",
        initial_items: [],
      },
    });
    expect(calls[0]?.body).not.toHaveProperty("model_override");
    expect(calls[0]?.body).not.toHaveProperty("reasoning_effort");
    expect(calls[1]).toMatchObject({ url: "/v1/runners", method: "GET" });
    expect(
      calls.some(
        (call) =>
          call.url === "/v1/sessions/conv_new" &&
          call.method === "PATCH" &&
          ("reasoning_effort" in (call.body ?? {}) || "model_override" in (call.body ?? {})),
      ),
    ).toBe(false);
  });

  it("existing-session send only posts an event (no createSession, no stream open)", async () => {
    // Simulate a session already bound: state has conversationId +
    // abortController set. send must NOT createSession or openStream.
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
    });

    await useChatStore.getState().send("follow up", "agent_xyz");

    const calls = fetchMock.mock.calls.map(([u, init]) => ({
      url: String(u),
      method: (init as RequestInit | undefined)?.method ?? "GET",
    }));
    expect(calls).toEqual([{ url: "/v1/sessions/conv_existing/events", method: "POST" }]);
  });

  it.each([false, true])(
    "settles a shell before its POST answers (response lost: %s)",
    async (lost) => {
      useChatStore.setState({
        conversationId: "conv_existing",
        abortController: new AbortController(),
      });
      let finishPost!: (value: Response) => void;
      let failPost!: (reason: Error) => void;
      const pending = new Promise<Response>((resolve, reject) => {
        finishPost = resolve;
        failPost = reject;
      });
      let postedStableId: string | undefined;
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        if (
          String(input).endsWith("/v1/sessions/conv_existing/events") &&
          init?.method === "POST"
        ) {
          postedStableId = JSON.parse(init.body as string).data.stable_id;
          return pending;
        }
        return defaultFetchHandler(input, init);
      });
      const sending = useChatStore.getState().send("!ls", "agent_xyz");
      await vi.waitFor(() => expect(postedStableId).toBeDefined());
      expect(useChatStore.getState().pendingUserMessages[0]).toMatchObject({
        stableId: postedStableId,
      });
      handleSessionEvent({
        type: "terminal_command",
        itemId: "shell",
        responseId: "resp_shell",
        kind: "input",
        input: "ls",
        stdout: null,
        stderr: null,
        submission: { pendingId: "pending_shell", stableId: postedStableId },
      });
      expect(useChatStore.getState().pendingUserMessages).toEqual([]);
      if (lost) failPost(new TypeError("Failed to fetch"));
      else finishPost(mockResponse({ queued: true, pending_id: "pending_shell" }, { status: 202 }));
      await sending;
      expect(useChatStore.getState().pendingUserMessages).toEqual([]);
      expect(useChatStore.getState().failedSendDraft).toBeNull();
    },
  );

  it("invalidates conversations after every postEvent (existing-session sidebar reorder)", async () => {
    // Without this, the sender's chat lags 0-4 s behind their own message.
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
    });
    const invalidateSpy = vi.spyOn(client, "invalidateQueries");

    await useChatStore.getState().send("follow up", "agent_xyz");

    const conversationInvalidations = invalidateSpy.mock.calls.filter(
      ([arg]) =>
        typeof arg === "object" &&
        arg !== null &&
        "queryKey" in arg &&
        Array.isArray((arg as { queryKey: unknown[] }).queryKey) &&
        (arg as { queryKey: unknown[] }).queryKey[0] === "conversations",
    );
    expect(conversationInvalidations).toHaveLength(1);
  });

  it("rebinds the SSE stream before posting when the controller was cleared (idle disconnect)", async () => {
    // Post-disconnect state: session is still selected, but the pump
    // already exited (e.g. idle proxy closed the connection) and
    // cleared abortController. `send` must rebind before POSTing or
    // the response events publish into an empty subscriber set.
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: null,
    });

    await useChatStore.getState().send("after disconnect", "agent_xyz");

    const calls = fetchMock.mock.calls.map(([u, init]) => ({
      url: String(u),
      method: (init as RequestInit | undefined)?.method ?? "GET",
    }));
    // Order: open stream → metadata/items hydration → POST event.
    // Asserting position (not just presence) is the proof that the
    // rebind happened BEFORE the POST.
    expect(calls[0]?.url).toBe("/v1/sessions/conv_existing/stream");
    const metadataIndex = calls.findIndex(
      (call) => call.url.split("?")[0] === "/v1/sessions/conv_existing" && call.method === "GET",
    );
    const itemsIndex = calls.findIndex((call) =>
      call.url.startsWith("/v1/sessions/conv_existing/items"),
    );
    const eventIndex = calls.findIndex(
      (call) => call.url === "/v1/sessions/conv_existing/events" && call.method === "POST",
    );
    expect(metadataIndex).toBeGreaterThan(0);
    expect(itemsIndex).toBeGreaterThan(0);
    expect(eventIndex).toBeGreaterThan(Math.max(metadataIndex, itemsIndex));

    // The optimistic bubble survives — the POST succeeded.
    expect(useChatStore.getState().pendingUserMessages).toHaveLength(1);
  });

  it("tears the old pump down before rebinding after a failed snapshot", async () => {
    // A snapshot failure leaves `conversationLoadError` set while the pump it
    // opened is STILL RUNNING — `bindStream` catches the error without aborting
    // its controller. Rebinding blind then replaced the stored controller and
    // left two subscribers on one entry, so any delta with no item id to dedupe
    // on (live claude-native text) applied twice.
    seedSession("conv_two_subs", []);
    let failSnapshot = true;
    const openedStreams: AbortSignal[] = [];
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/sessions/conv_two_subs/stream") {
        if (init?.signal) openedStreams.push(init.signal);
        return mockResponse(null, { bodyStream: pushableStream().stream });
      }
      // Fail only the FIRST snapshot GET, so the bind errors with its pump live.
      // A 404 isn't retried, so the bind fails at once.
      if (url.split("?")[0] === "/v1/sessions/conv_two_subs" && (init?.method ?? "GET") === "GET") {
        if (failSnapshot) {
          failSnapshot = false;
          return mockResponse({}, { ok: false, status: 404 });
        }
      }
      return defaultFetchHandler(input, init);
    });

    await useChatStore.getState().switchTo("conv_two_subs");
    const entry = conversationRegistry.peek("conv_two_subs")!;
    // The failed bind: error recorded, but its pump is still open.
    expect(entry.getState().conversationLoadError).not.toBeNull();
    expect(openedStreams).toHaveLength(1);
    expect(openedStreams[0]!.aborted).toBe(false);

    // Sending rebinds, because the entry is not stream-current.
    await useChatStore.getState().send("after a failed load", "agent_xyz");

    // The first pump was aborted rather than orphaned — one live subscriber.
    expect(openedStreams).toHaveLength(2);
    expect(openedStreams[0]!.aborted).toBe(true);
    expect(openedStreams[1]!.aborted).toBe(false);
    expect(entry.getState().conversationLoadError).toBeNull();
  });

  describe("a session snapshot that fails to load", () => {
    afterEach(() => {
      vi.useRealTimers();
      vi.unstubAllEnvs();
    });

    /**
     * Answer the session's next `request` GETs with `statuses` (`"hang"` never
     * answers), and open its streams on sinks the test writes to. Returns both
     * requests' GETs.
     */
    function failSnapshots(
      id: string,
      statuses: (number | "hang")[],
      request: "metadata" | "items" = "metadata",
    ): { gets: Record<"metadata" | "items", string[]>; streams: StreamSink[] } {
      const gets = { metadata: [] as string[], items: [] as string[] };
      const streams: StreamSink[] = [];
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        const path = url.split("?")[0];
        if (path === `/v1/sessions/${id}/stream`) {
          const sink = pushableStream();
          streams.push(sink);
          init?.signal?.addEventListener("abort", () =>
            sink.error(new DOMException("aborted", "AbortError")),
          );
          return mockResponse(null, { bodyStream: sink.stream });
        }
        const requested =
          path === `/v1/sessions/${id}`
            ? "metadata"
            : path === `/v1/sessions/${id}/items`
              ? "items"
              : null;
        if (requested !== null && (init?.method ?? "GET") === "GET") {
          gets[requested].push(url);
          const status = requested === request ? statuses.shift() : undefined;
          if (status === "hang") return new Promise<Response>(() => {});
          if (status !== undefined) return mockResponse({}, { ok: false, status });
        }
        return defaultFetchHandler(input, init);
      });
      return { gets, streams };
    }

    /** One chunk of a native reply's live preview. */
    function previewDelta(delta: string, index: number): string {
      return sse("response.output_text.delta", { delta, message_id: "m1", index });
    }

    it.each([
      ["a failed", "metadata", 503, 0],
      ["a failed", "items", 503, 0],
      ["an unanswered", "metadata", "hang", SESSION_READ_TIMEOUT_MS],
      ["an unanswered", "items", "hang", SESSION_READ_TIMEOUT_MS],
    ] as const)("retries %s %s request on its own", async (_label, request, answer, waitMs) => {
      vi.useFakeTimers();
      seedSession("conv_flaky", []);
      const { gets } = failSnapshots("conv_flaky", [answer], request);

      const switched = useChatStore.getState().switchTo("conv_flaky");
      await vi.advanceTimersByTimeAsync(100 + waitMs);
      const entry = conversationRegistry.peek("conv_flaky")!;
      expect(entry.getState()).toMatchObject({
        loadingConversation: true,
        conversationLoadError: null,
      });
      await vi.advanceTimersByTimeAsync(2_000);

      expect(entry.getState()).toMatchObject({
        loadingConversation: false,
        conversationLoadError: null,
      });
      expect(gets[request]).toHaveLength(2);
      expect(gets[request === "metadata" ? "items" : "metadata"]).toHaveLength(1);
      await switched;
    });

    it("lets a first load that is slow but progressing succeed on a longer retry", async () => {
      vi.useFakeTimers();
      seedSession("conv_slow_load", []);
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        const path = url.split("?")[0];
        if (
          path === "/v1/sessions/conv_slow_load" ||
          path === "/v1/sessions/conv_slow_load/items"
        ) {
          // Each answer arrives 20 s in, past the first read deadline but within the retry's.
          return new Promise<Response>((resolve) => {
            setTimeout(() => resolve(defaultFetchHandler(input, init)), 20_000);
          });
        }
        return defaultFetchHandler(input, init);
      });

      const switched = useChatStore.getState().switchTo("conv_slow_load");
      await vi.advanceTimersByTimeAsync(60_000);
      await switched;

      expect(conversationRegistry.peek("conv_slow_load")!.getState()).toMatchObject({
        loadingConversation: false,
        conversationLoadError: null,
      });
    });

    it("leaves another caller's read in flight when a load that joined it times out", async () => {
      vi.useFakeTimers();
      seedSession("conv_joined_load", []);
      // Another caller's read of the same session, which the server never answers.
      void client.fetchQuery({
        queryKey: ["session", "conv_joined_load"],
        queryFn: () => new Promise(() => {}),
      });

      void useChatStore.getState().switchTo("conv_joined_load");
      await vi.advanceTimersByTimeAsync(SESSION_READ_TIMEOUT_MS + 100);

      expect(client.isFetching({ queryKey: ["session", "conv_joined_load"], exact: true })).toBe(1);
    });

    it("recovers a load stuck on a shared read that never answers, even past a transient 503", async () => {
      vi.useFakeTimers();
      seedSession("conv_stuck_join", []);
      // Another caller's read of the same session, which the server never answers.
      void client.fetchQuery({
        queryKey: ["session", "conv_stuck_join"],
        queryFn: () => new Promise(() => {}),
      });
      // The first direct read after the timeout gets a temporary 503; later reads succeed.
      let directReads = 0;
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const path = String(input).split("?")[0];
        if (path === "/v1/sessions/conv_stuck_join" && (init?.method ?? "GET") === "GET") {
          directReads += 1;
          if (directReads === 1) return mockResponse({}, { ok: false, status: 503 });
        }
        return defaultFetchHandler(input, init);
      });

      void useChatStore.getState().switchTo("conv_stuck_join");
      await vi.advanceTimersByTimeAsync(SESSION_READ_TIMEOUT_MS - 1_000);
      expect(conversationRegistry.peek("conv_stuck_join")!.getState()).toMatchObject({
        loadingConversation: true,
      });

      await vi.advanceTimersByTimeAsync(SESSION_READ_TIMEOUT_MS);
      expect(directReads).toBeGreaterThanOrEqual(2);
      expect(conversationRegistry.peek("conv_stuck_join")!.getState()).toMatchObject({
        loadingConversation: false,
        conversationLoadError: null,
      });
    });

    it("reads a session once when its load joins a shared read that answers", async () => {
      vi.useFakeTimers();
      seedSession("conv_shared_read", []);
      void client.fetchQuery({
        queryKey: ["session", "conv_shared_read"],
        queryFn: () => getSessionSlim("conv_shared_read", { refreshState: true }),
      });

      void useChatStore.getState().switchTo("conv_shared_read");
      await vi.advanceTimersByTimeAsync(100);

      const sessionReads = fetchMock.mock.calls.filter(
        ([input]) => String(input).split("?")[0] === "/v1/sessions/conv_shared_read",
      );
      expect(sessionReads).toHaveLength(1);
    });

    it("fails a missing session at once", async () => {
      seedSession("conv_missing", []);
      const { gets } = failSnapshots("conv_missing", [404, 404, 404]);

      await useChatStore.getState().switchTo("conv_missing");

      const error = conversationRegistry.peek("conv_missing")!.getState().conversationLoadError;
      expect(error).toMatchObject({ status: 404 });
      expect(gets.metadata).toHaveLength(1);
    });

    it("brings back a rate-limited conversation whose reload is refused again, with no click", async () => {
      vi.useFakeTimers();
      onTestFinished(resetRateLimitWindowForTests);
      seedSession("conv_limited", []);
      // The session read is refused with 429 until the limit lifts.
      let limited = true;
      let refusedReads = 0;
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input.toString();
        const path = url.split("?")[0];
        if (path === "/v1/sessions/conv_limited/stream") {
          const sink = pushableStream();
          init?.signal?.addEventListener("abort", () =>
            sink.error(new DOMException("aborted", "AbortError")),
          );
          return mockResponse(null, { bodyStream: sink.stream });
        }
        if (limited && path === "/v1/sessions/conv_limited" && (init?.method ?? "GET") === "GET") {
          refusedReads += 1;
          return mockResponse({}, { ok: false, status: 429 });
        }
        return defaultFetchHandler(input, init);
      });
      const switched = useChatStore.getState().switchTo("conv_limited");
      await vi.advanceTimersByTimeAsync(120_000);
      await switched;
      const entry = conversationRegistry.peek("conv_limited")!;
      expect(entry.getState().conversationLoadError).toMatchObject({ status: 429 });

      const view = render(
        createElement(
          QueryClientProvider,
          { client: new QueryClient() },
          createElement(RateLimitBanner),
        ),
      );
      onTestFinished(() => view.unmount());
      // Requests on routes the limit spares keep getting through, so the page is
      // never marked limited again after the first lift.
      const spareRoutesAnswer = async (seconds: number) => {
        /* oxlint-disable no-await-in-loop */
        for (let second = 0; second < seconds; second += 1) {
          act(() => noteAnswered());
          await act(async () => {
            await vi.advanceTimersByTimeAsync(1_000);
          });
        }
        /* oxlint-enable no-await-in-loop */
      };
      act(() => {
        for (let refusal = 0; refusal < RATE_LIMITED_AFTER_REFUSALS; refusal += 1) {
          noteRateLimited(null);
        }
      });
      // The lift's reload is refused again, past its own retries, while the limit holds...
      const refusedBeforeLift = refusedReads;
      await spareRoutesAnswer(120);
      expect(refusedReads).toBeGreaterThan(refusedBeforeLift + 2);
      // ...and once it lifts, a later paced try loads the conversation.
      limited = false;
      await spareRoutesAnswer(120);
      expect(entry.getState().conversationLoadError).toBeNull();
      expect(entry.getState().loadingConversation).toBe(false);
    });

    it("loads again in place once the retries run out", async () => {
      vi.useFakeTimers();
      seedSession("conv_down", []);
      const { gets, streams } = failSnapshots("conv_down", [503, 503, 503]);

      const switched = useChatStore.getState().switchTo("conv_down");
      await vi.advanceTimersByTimeAsync(10_000);
      await switched;
      const entry = conversationRegistry.peek("conv_down")!;
      expect(entry.getState().conversationLoadError).not.toBeNull();
      expect(gets.metadata).toHaveLength(3);
      // The stream stays up meanwhile, partway through a reply.
      streams[0]!.push(previewDelta("Hello ", 0));
      streams[0]!.push(previewDelta("wor", 1));
      // Later chunks commit on the next animation frame.
      await vi.advanceTimersByTimeAsync(20);
      const preview = () =>
        entry
          .getState()
          .blocks.filter((block) => block.ctx.itemId === "live:m1")
          .map((block) => (block.type === "text_done" ? block.fullText : block.type));
      expect(preview()).toEqual(["Hello wor"]);

      await retryConversationLoad("conv_down");
      expect(streams).toHaveLength(2);
      // A new stream replays the reply so far as one cumulative chunk.
      streams[1]!.push(previewDelta("Hello world!", 2));
      await vi.advanceTimersByTimeAsync(10);

      expect(entry.getState().conversationLoadError).toBeNull();
      expect(gets.metadata).toHaveLength(4);
      expect(preview()).toEqual(["Hello world!"]);
    });

    it("loads again in place when retried before buffered chunks commit", async () => {
      vi.useFakeTimers();
      seedSession("conv_down_frame", []);
      const { streams } = failSnapshots("conv_down_frame", [503, 503, 503]);

      const switched = useChatStore.getState().switchTo("conv_down_frame");
      await vi.advanceTimersByTimeAsync(10_000);
      await switched;
      const entry = conversationRegistry.peek("conv_down_frame")!;
      const preview = () =>
        entry
          .getState()
          .blocks.filter((block) => block.ctx.itemId === "live:m1")
          .map((block) => (block.type === "text_done" ? block.fullText : block.type));
      streams[0]!.push(previewDelta("Hello ", 0));
      streams[0]!.push(previewDelta("wor", 1));
      // Both chunks are read, but no frame has committed the second yet.
      await vi.advanceTimersByTimeAsync(1);
      expect(preview()).toEqual(["Hello "]);

      await retryConversationLoad("conv_down_frame");
      // Let the replaced pump unwind before the new stream replays the reply.
      await vi.advanceTimersByTimeAsync(20);
      streams[1]!.push(previewDelta("Hello world!", 2));
      await vi.advanceTimersByTimeAsync(20);

      expect(entry.getState().conversationLoadError).toBeNull();
      expect(preview()).toEqual(["Hello world!"]);
    });

    it("shows only the replayed reply when retried right after a chunk arrives", async () => {
      // Holds whether chunks commit on arrival or on the next frame: a retry
      // must never let the replaced stream's latest chunk reach the new preview.
      vi.useFakeTimers();
      seedSession("conv_down_late", []);
      const { streams } = failSnapshots("conv_down_late", [503, 503, 503]);

      const switched = useChatStore.getState().switchTo("conv_down_late");
      await vi.advanceTimersByTimeAsync(10_000);
      await switched;
      const entry = conversationRegistry.peek("conv_down_late")!;
      streams[0]!.push(previewDelta("Hello ", 0));
      await vi.advanceTimersByTimeAsync(20);
      streams[0]!.push(previewDelta("wor", 1));
      await vi.advanceTimersByTimeAsync(1);

      await retryConversationLoad("conv_down_late");
      await vi.advanceTimersByTimeAsync(20);
      streams[1]!.push(previewDelta("Hello world!", 2));
      await vi.advanceTimersByTimeAsync(20);

      const preview = entry
        .getState()
        .blocks.filter((block) => block.ctx.itemId === "live:m1")
        .map((block) => (block.type === "text_done" ? block.fullText : block.type));
      expect(entry.getState().conversationLoadError).toBeNull();
      expect(preview).toEqual(["Hello world!"]);
    });

    it("keeps the stream slot while the replacing bind waits on the session's host", async () => {
      vi.stubEnv("VITE_OMNIGENT_HOST_ROUTING", "true");
      const slots = makeFakeSlotManager();
      setStreamSlotManagerForTest(slots);
      seedSession("conv_hostless", []);
      let retrying = false;
      let answerHost: (() => void) | null = null;
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.split("?")[0] === "/v1/sessions/conv_hostless/stream") {
          // Like a real fetch, the body errors once its request is aborted.
          const body = new ReadableStream<Uint8Array>({
            start(controller) {
              init?.signal?.addEventListener("abort", () => {
                controller.error(new DOMException("Aborted", "AbortError"));
              });
            },
          });
          return mockResponse(null, { bodyStream: body });
        }
        if (
          url.split("?")[0] === "/v1/sessions/conv_hostless" &&
          (init?.method ?? "GET") === "GET"
        ) {
          if (!retrying) return mockResponse({}, { ok: false, status: 404 });
          if (answerHost === null) {
            // The replacing bind looks up the session's host first; hold it.
            return new Promise<Response>((resolve) => {
              answerHost = () => resolve(defaultFetchHandler(input, init));
            });
          }
        }
        return defaultFetchHandler(input, init);
      });
      await useChatStore.getState().switchTo("conv_hostless");
      expect(slots.heldByTab()).toBe(1);

      retrying = true;
      const retried = retryConversationLoad("conv_hostless");
      // The replaced pump exits while the new bind waits on the host lookup.
      await new Promise<void>((resolve) => {
        setTimeout(resolve, 50);
      });
      answerHost!();
      await retried;

      expect(
        conversationRegistry.peek("conv_hostless")!.getState().conversationLoadError,
      ).toBeNull();
      expect(slots.heldByTab()).toBe(1);
    });

    it("stops retrying once the session is closed", async () => {
      vi.useFakeTimers();
      seedSession("conv_closed", []);
      const { gets } = failSnapshots("conv_closed", [503, 503, 503]);

      const switched = useChatStore.getState().switchTo("conv_closed");
      await vi.advanceTimersByTimeAsync(100);
      releaseConversation("conv_closed");
      await vi.advanceTimersByTimeAsync(10_000);
      await switched;

      expect(gets.metadata).toHaveLength(1);
    });
  });

  it("degrades gracefully when stream rebind fails — message still posts", async () => {
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: null,
    });
    // Make the stream-open call fail. With graceful degradation,
    // bindStream logs the failure but doesn't block — send proceeds
    // to post the message. The user sees history in read-only mode
    // and the message reaches the server even without a live stream.
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/v1/sessions/conv_existing/stream")) {
        return mockResponse({}, { ok: false, status: 500 });
      }
      return defaultFetchHandler(input, init);
    });

    await useChatStore.getState().send("still lands", "agent_xyz");

    // The message was posted — an /events POST should have fired.
    const eventPosts = fetchMock.mock.calls.filter(([u, init]) => {
      return String(u).endsWith("/events") && (init as RequestInit | undefined)?.method === "POST";
    });
    expect(eventPosts).toHaveLength(1);
  });

  it("pushes the optimistic message bubble before any await", async () => {
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
      pendingUserMessages: [],
    });

    const sendPromise = useChatStore.getState().send("hi", "agent_xyz");
    // The optimistic bubble is pushed synchronously, before any network
    // call resolves, so the user sees their message immediately.
    expect(useChatStore.getState().pendingUserMessages).toHaveLength(1);
    await sendPromise;
  });

  it.each([
    { native: true, status: "running" as const, expected: true },
    { native: true, status: "idle" as const, expected: undefined },
    { native: true, status: "waiting" as const, expected: undefined },
    { native: false, status: "running" as const, expected: undefined },
  ])(
    "marks the bubble sentMidTurn=$expected for native=$native, status=$status",
    async ({ native, status, expected }) => {
      // Only a native session holds a mid-turn message until its agent reads
      // it; `waiting` means the turn already ended.
      useChatStore.setState({
        conversationId: "conv_existing",
        abortController: new AbortController(),
        isNativeTerminalSession: native,
        sessionStatus: status,
        pendingUserMessages: [],
      });

      const sendPromise = useChatStore.getState().send("steer", "agent_xyz");
      expect(useChatStore.getState().pendingUserMessages[0]?.sentMidTurn).toBe(expected);
      await sendPromise;
    },
  );

  it("marks a pinned send from the target conversation's turn, not the visible one", async () => {
    // A queued Send now is pinned to its own conversation, which may not be on screen.
    seedSession("conv_target");
    seedSession("conv_visible");
    await useChatStore.getState().switchTo("conv_target");
    await useChatStore.getState().switchTo("conv_visible");
    useChatStore.setState({ isNativeTerminalSession: true, sessionStatus: "idle" });
    conversationRegistry.peek("conv_target")!.setState({
      isNativeTerminalSession: true,
      sessionStatus: "running",
    });

    const sendPromise = useChatStore.getState().send("steer", "agent_xyz", undefined, {
      pinnedConversationId: "conv_target",
    });
    const target = conversationRegistry.peek("conv_target")!.getState();
    expect(target.pendingUserMessages.at(-1)?.sentMidTurn).toBe(true);
    expect(useChatStore.getState().pendingUserMessages).toEqual([]);
    await sendPromise;
  });

  it("rolls back the optimistic message bubble when postEvent throws", async () => {
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
      pendingUserMessages: [],
    });
    fetchMock.mockImplementation((input, init) => {
      const url = String(input);
      if (url.endsWith("/v1/sessions/conv_existing/events")) {
        return mockResponse({ error: "boom" }, { ok: false, status: 500 });
      }
      return defaultFetchHandler(input, init);
    });

    await useChatStore.getState().send("hi", "agent_xyz");
    // The bubble pushed before the POST is removed on failure — no server
    // idle will fire to reconcile it.
    expect(useChatStore.getState().pendingUserMessages).toEqual([]);
  });

  it("ends a plan's Stop in progress once the session takes another message", async () => {
    onTestFinished(() => usePlanStops.setState({ requests: {}, settledStops: {} }));
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
      pendingUserMessages: [],
    });
    await trackPlanStop("conv_existing", async () => ({}));
    fetchMock.mockImplementation((input, init) => {
      if (String(input).endsWith("/v1/sessions/conv_existing/events")) {
        return mockResponse({ error: "boom" }, { ok: false, status: 500 });
      }
      return defaultFetchHandler(input, init);
    });

    // A message the session never took leaves the run stopping.
    await useChatStore.getState().send("Keep the logs", "agent_xyz");
    expect(usePlanStops.getState().requests.conv_existing).toMatchObject({ sent: true });

    fetchMock.mockImplementation(defaultFetchHandler);
    await useChatStore.getState().send(continuePlanMessage(null), "agent_xyz");
    expect(usePlanStops.getState().requests.conv_existing).toBeUndefined();
  });

  it("places a native Stop's message once the session's receipt names its item", async () => {
    onTestFinished(() => usePlanStops.setState({ requests: {}, settledStops: {} }));
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
      pendingUserMessages: [],
    });
    await trackPlanStop("conv_existing", async () => ({ pendingId: "pending_stop" }));
    expect(usePlanStops.getState().requests.conv_existing).not.toHaveProperty("itemId");

    handleSessionEvent({
      type: "session_input_consumed",
      itemId: "item_stop",
      itemType: "message",
      clearedPendingId: "pending_stop",
      data: { role: "user", content: [{ type: "input_text", text: stopPlanMessage(null) }] },
    });
    expect(usePlanStops.getState().requests.conv_existing).toMatchObject({
      sent: true,
      itemId: "item_stop",
    });

    // A background session's stream places only that session's Stop.
    await trackPlanStop("conv_background", async () => ({ pendingId: "pending_background" }));
    await trackPlanStop("conv_existing", async () => ({ pendingId: "pending_background" }));
    handleSessionEvent(
      {
        type: "session_input_consumed",
        itemId: "item_background",
        itemType: "message",
        clearedPendingId: "pending_background",
        data: { role: "user", content: [{ type: "input_text", text: stopPlanMessage(null) }] },
      },
      "conv_background",
    );
    expect(usePlanStops.getState().requests.conv_background).toMatchObject({
      itemId: "item_background",
    });
    expect(usePlanStops.getState().requests.conv_existing).not.toHaveProperty("itemId");
  });

  it("keeps a plan's Stop when a message sent before it lands after it", async () => {
    onTestFinished(() => usePlanStops.setState({ requests: {}, settledStops: {} }));
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
      pendingUserMessages: [],
    });
    let landMessage: (() => void) | undefined;
    fetchMock.mockImplementation((input, init) => {
      if (String(input).endsWith("/v1/sessions/conv_existing/events")) {
        return new Promise<Response>((resolve) => {
          landMessage = () => resolve(defaultFetchHandler(input, init));
        });
      }
      return defaultFetchHandler(input, init);
    });

    const sending = useChatStore.getState().send("Keep the logs", "agent_xyz");
    await vi.waitFor(() => expect(landMessage).toBeDefined());
    await trackPlanStop("conv_existing", async () => ({}));
    landMessage!();
    await sending;
    expect(usePlanStops.getState().requests.conv_existing).toMatchObject({ sent: true });
  });

  it("surfaces a visible error block with friendly copy when the runner is unavailable (503)", async () => {
    // The fresh-send failure mode: POST /events 503s because a host-bound
    // runner never came online. Before this, finalizeActive was a no-op (no
    // activeResponse) so the user was left on a silent, empty composer. Now
    // the failure must render as an error block explaining what happened.
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
      status: "idle",
      sessionStatus: "running",
      blocks: [],
      pendingUserMessages: [],
    });
    fetchMock.mockImplementation((input, init) => {
      const url = String(input);
      if (url.endsWith("/v1/sessions/conv_existing/events")) {
        // Exact AP error wire shape: {"error": {"code", "message"}} @ 503.
        return mockResponse(
          { error: { code: "runner_unavailable", message: "No runner bound for session" } },
          { ok: false, status: 503 },
        );
      }
      return defaultFetchHandler(input, init);
    });

    await useChatStore.getState().send("hi", "agent_xyz");

    const state = useChatStore.getState();
    // Optimistic bubble rolled back, turn settled to idle.
    expect(state.pendingUserMessages).toEqual([]);
    expect(state.status).toBe("idle");
    expect(state.sessionStatus).toBe("idle");
    // Use friendly copy for the no-context fallback, but retain its code.
    const errorBlocks = state.blocks.filter((b) => b.type === "error");
    expect(errorBlocks).toHaveLength(1);
    expect(errorBlocks[0]).toMatchObject({
      type: "error",
      message: "The runner didn't come online in time. Please try again.",
      code: "runner_unavailable",
    });
  });

  describe("a rate-limited send (429)", () => {
    const rateLimited = () =>
      new Response(
        JSON.stringify({ error: { code: "rate_limited", message: "Too many requests" } }),
        {
          status: 429,
          headers: { "Content-Type": "application/json", "Retry-After": "1" },
        },
      );

    function idleSession(queuedMessages: QueuedMessage[] = []) {
      useChatStore.setState({
        conversationId: "conv_existing",
        boundAgentId: "agent_xyz",
        abortController: new AbortController(),
        status: "idle",
        sessionStatus: "idle",
        blocks: [],
        pendingUserMessages: [],
        queuedMessages,
      });
    }

    /** Answer the session's message POSTs from *answers* in turn, recording each. */
    function answerPosts(answers: (() => Response)[]): unknown[] {
      const posts: unknown[] = [];
      fetchMock.mockImplementation((input, init) => {
        if (String(input).endsWith("/v1/sessions/conv_existing/events")) {
          posts.push(JSON.parse(String(init?.body)));
          return Promise.resolve(answers[posts.length - 1]!());
        }
        return defaultFetchHandler(input, init);
      });
      return posts;
    }

    it("waits in the queue and resends under the same id on its own", async () => {
      vi.useFakeTimers();
      onTestFinished(() => {
        vi.useRealTimers();
      });
      const random = vi.spyOn(Math, "random").mockReturnValue(0);
      onTestFinished(() => random.mockRestore());
      idleSession();
      const posts = answerPosts([
        rateLimited,
        rateLimited,
        () => mockResponse({ queued: true, item_id: "item_1" }),
      ]);

      await useChatStore.getState().send("hi", "agent_xyz");

      let state = useChatStore.getState();
      expect(state.queuedMessages).toEqual([
        expect.objectContaining({
          text: "hi",
          rateLimit: expect.objectContaining({ retries: 1, resendAt: expect.any(Number) }),
        }),
      ]);
      expect(state.blocks.filter((b) => b.type === "error")).toEqual([]);
      expect(state.failedSendDraft).toBeFalsy();
      // Held: an idle flush sends nothing before the wait is over.
      useChatStore.getState().maybeFlushQueuedHead();
      expect(posts).toHaveLength(1);

      // Held until its wait is over; ChatPage's level-triggered flush effect runs on the release.
      const passWait = async (waitMs: number) => {
        await vi.advanceTimersByTimeAsync(waitMs - 1);
        useChatStore.getState().maybeFlushQueuedHead();
        expect(useChatStore.getState().queuedMessages[0]?.rateLimit?.resendAt).not.toBeNull();
        await vi.advanceTimersByTimeAsync(1);
        useChatStore.getState().maybeFlushQueuedHead();
        await vi.advanceTimersByTimeAsync(0);
      };
      // Retry-After 1 s outlasts the first backoff (0.5 s here); the second waits the backoff's 1 s.
      await passWait(1_000);
      await vi.waitFor(() => expect(posts).toHaveLength(2));
      await passWait(1_000);
      await vi.waitFor(() => expect(posts).toHaveLength(3));
      state = useChatStore.getState();
      expect(state.queuedMessages).toEqual([]);
      expect(state.blocks.filter((b) => b.type === "error")).toEqual([]);
      const ids = posts.map((post) => (post as { data: { stable_id: string } }).data.stable_id);
      expect(new Set(ids).size).toBe(1);
    });

    it("resends a refused send held behind a turn only a snapshot reported", async () => {
      vi.useFakeTimers();
      onTestFinished(() => {
        vi.useRealTimers();
      });
      const random = vi.spyOn(Math, "random").mockReturnValue(0);
      onTestFinished(() => random.mockRestore());
      idleSession();
      // A finished turn the page opened on still reads "running"; the server is idle.
      useChatStore.setState({ sessionStatus: "running" });
      const posts = answerPosts([
        rateLimited,
        () => mockResponse({ queued: true, item_id: "item_1" }),
      ]);

      await useChatStore.getState().send("hi", "agent_xyz");

      expect(useChatStore.getState().sessionStatus).toBe("idle");
      await vi.advanceTimersByTimeAsync(1_000);
      useChatStore.getState().maybeFlushQueuedHead();
      await vi.waitFor(() => expect(posts).toHaveLength(2));
      expect(useChatStore.getState().queuedMessages).toEqual([]);
    });

    it("keeps a refused send behind a turn its stream reported until that turn ends", async () => {
      vi.useFakeTimers();
      onTestFinished(() => {
        vi.useRealTimers();
      });
      const random = vi.spyOn(Math, "random").mockReturnValue(0);
      onTestFinished(() => random.mockRestore());
      idleSession();
      handleSessionEvent({
        type: "session_status",
        conversationId: "conv_existing",
        status: "running",
      });
      const posts = answerPosts([
        rateLimited,
        () => mockResponse({ queued: true, item_id: "item_1" }),
      ]);

      await useChatStore.getState().send("hi", "agent_xyz");
      await vi.advanceTimersByTimeAsync(1_000);
      useChatStore.getState().maybeFlushQueuedHead();
      await vi.advanceTimersByTimeAsync(0);

      expect(useChatStore.getState().sessionStatus).toBe("running");
      expect(posts).toHaveLength(1);
      handleSessionEvent({
        type: "session_status",
        conversationId: "conv_existing",
        status: "idle",
      });
      useChatStore.getState().maybeFlushQueuedHead();
      await vi.waitFor(() => expect(posts).toHaveLength(2));
    });

    it("queues a rate-limited /compact for its resend instead of retrying the request too", async () => {
      vi.useFakeTimers();
      onTestFinished(() => {
        vi.useRealTimers();
      });
      const random = vi.spyOn(Math, "random").mockReturnValue(0);
      onTestFinished(() => random.mockRestore());
      idleSession();
      useChatStore.setState({ sessionHarness: "codex-native" });
      const posts = answerPosts([rateLimited, () => mockResponse({ queued: false })]);

      const sending = useChatStore.getState().send("/compact", "agent_xyz");
      await vi.advanceTimersByTimeAsync(0);

      // One POST so far: the queue owns the retry, so the request isn't sent again under it.
      expect(posts).toEqual([{ type: "compact", data: {} }]);
      expect(useChatStore.getState().queuedMessages).toEqual([
        expect.objectContaining({
          text: "/compact",
          rateLimit: expect.objectContaining({ retries: 1, resendAt: expect.any(Number) }),
        }),
      ]);

      await vi.advanceTimersByTimeAsync(1_000);
      useChatStore.getState().maybeFlushQueuedHead();
      await vi.waitFor(() => expect(posts).toHaveLength(2));
      expect(posts[1]).toEqual({ type: "compact", data: {} });
      await vi.waitFor(() => expect(useChatStore.getState().queuedMessages).toEqual([]));
      await sending;
    });

    it("keeps a send that was waiting its turn behind the refused one", async () => {
      vi.useFakeTimers();
      onTestFinished(() => {
        vi.useRealTimers();
      });
      const random = vi.spyOn(Math, "random").mockReturnValue(0);
      onTestFinished(() => random.mockRestore());
      idleSession();
      const posts = answerPosts([
        rateLimited,
        () => mockResponse({ queued: true, item_id: "item_a" }),
        () => mockResponse({ queued: true, item_id: "item_c" }),
        () => mockResponse({ queued: true, item_id: "item_b" }),
      ]);
      const sentText = () =>
        posts.map(
          (post) => (post as { data: { content: { text: string }[] } }).data.content[0]!.text,
        );

      // B is sent while A is still out (steering), so it waits on A's turn in the send chain.
      const first = useChatStore.getState().send("A", "agent_xyz");
      const second = useChatStore.getState().send("B", "agent_xyz");
      await Promise.all([first, second]);

      expect(sentText()).toEqual(["A"]);
      expect(useChatStore.getState().queuedMessages.map((m) => m.text)).toEqual(["A", "B"]);

      // A's wait ends; its resend goes first, and B only after it.
      await vi.advanceTimersByTimeAsync(1_000);
      useChatStore.getState().maybeFlushQueuedHead();
      await vi.waitFor(() => expect(sentText()).toEqual(["A", "A"]));
      // While A's turn runs, B is only an ordinary queued message: it holds back no new send.
      await useChatStore.getState().send("C", "agent_xyz");
      expect(sentText()).toEqual(["A", "A", "C"]);
      expect(useChatStore.getState().queuedMessages.map((m) => m.text)).toEqual(["B"]);
      // The turn A started ends; the queue's flush then sends B.
      useChatStore.setState({ status: "idle", sessionStatus: "idle" });
      useChatStore.getState().maybeFlushQueuedHead();
      await vi.waitFor(() => expect(sentText()).toEqual(["A", "A", "C", "B"]));
      expect(useChatStore.getState().queuedMessages).toEqual([]);
    });

    it("releases a send held behind a refused one once that one goes", async () => {
      vi.useFakeTimers();
      onTestFinished(() => {
        vi.useRealTimers();
      });
      const random = vi.spyOn(Math, "random").mockReturnValue(0);
      onTestFinished(() => random.mockRestore());
      idleSession();
      const posts = answerPosts([
        rateLimited,
        () => mockResponse({ queued: true, item_id: "item_a" }),
        () => mockResponse({ queued: true, item_id: "item_b" }),
      ]);
      const sentText = () =>
        posts.map(
          (post) => (post as { data: { content: { text: string }[] } }).data.content[0]!.text,
        );
      await Promise.all([
        useChatStore.getState().send("A", "agent_xyz"),
        useChatStore.getState().send("B", "agent_xyz"),
      ]);
      await vi.advanceTimersByTimeAsync(1_000);
      useChatStore.getState().maybeFlushQueuedHead();
      await vi.waitFor(() => expect(sentText()).toEqual(["A", "A"]));

      // While A's turn runs, B is an ordinary queued message again: in the queue, sendable now.
      useChatStore.setState({ sessionStatus: "running" });
      const queue = useChatStore.getState().queuedMessages;
      expect(queue.map((m) => m.text)).toEqual(["B"]);
      expect(isRateLimitHeld(queue[0]!, queue)).toBe(false);
      useChatStore.getState().steerMessage(queue[0]!.queueId);
      await vi.waitFor(() => expect(sentText()).toEqual(["A", "A", "B"]));
    });

    it("doesn't resend a waiting message the user removed", async () => {
      vi.useFakeTimers();
      onTestFinished(() => {
        vi.useRealTimers();
      });
      idleSession([
        {
          ...released("q_a", "A", 1),
          rateLimit: { retries: 1, since: Date.now(), resendAt: Date.now() + 2_000, order: 1 },
        },
      ]);
      const posts = answerPosts([() => mockResponse({ queued: true, item_id: "item_a" })]);

      useChatStore.getState().dequeueMessage("q_a");
      await vi.advanceTimersByTimeAsync(5_000);
      useChatStore.getState().maybeFlushQueuedHead();
      await vi.advanceTimersByTimeAsync(0);

      expect(posts).toEqual([]);
      expect(useChatStore.getState().queuedMessages).toEqual([]);
    });

    it("keeps a send waiting its turn behind a refused message that ran out of retries", async () => {
      idleSession();
      const posts = answerPosts([
        () =>
          new Response(JSON.stringify({ error: { code: "rate_limited", message: "Slow down" } }), {
            status: 429,
            headers: { "Content-Type": "application/json", "Retry-After": "120" },
          }),
        () => mockResponse({ queued: true, item_id: "item_a" }),
      ]);

      await Promise.all([
        useChatStore.getState().send("A", "agent_xyz"),
        useChatStore.getState().send("B", "agent_xyz"),
      ]);

      // A waits for the user's Retry, and B waits behind it instead of going first.
      expect(posts).toHaveLength(1);
      let queued = useChatStore.getState().queuedMessages;
      expect(queued.map((m) => [m.text, m.requiresRetry === true])).toEqual([
        ["A", true],
        ["B", false],
      ]);
      // The user's Retry of A isn't held back by B.
      useChatStore.getState().steerMessage(queued[0]!.queueId);
      await vi.waitFor(() => expect(posts).toHaveLength(2));
      queued = useChatStore.getState().queuedMessages;
      expect(queued.map((m) => m.text)).toEqual(["B"]);
    });

    it("keeps a refused message's retries when it waited its turn behind another", async () => {
      idleSession([
        { queueId: "q_w", text: "W", conversationId: "conv_existing", agentId: "agent_xyz" },
        released("q_x", "X", 1),
      ]);
      useChatStore.setState((s) => ({
        queuedMessages: s.queuedMessages.map((m) =>
          m.queueId === "q_x" ? { ...m, rateLimit: { ...m.rateLimit!, retries: 3 } } : m,
        ),
      }));
      answerPosts([rateLimited, rateLimited]);

      // Send now on W, then on X, before W is answered.
      useChatStore.getState().steerMessage("q_w");
      useChatStore.getState().steerMessage("q_x");

      await vi.waitFor(() => expect(useChatStore.getState().queuedMessages).toHaveLength(2));
      const x = useChatStore.getState().queuedMessages.find((m) => m.text === "X");
      // X keeps its first refusal's place and counts its earlier retries.
      expect(x?.rateLimit).toMatchObject({ retries: 4, order: 1 });
    });

    it("keeps a refused message's retries and place when its resend finds the host offline", async () => {
      idleSession([released("q_a", "A", 1), released("q_b", "B", 2)]);
      answerPosts([
        () =>
          mockResponse(
            { error: { code: "host_offline", message: "The host for this session is offline." } },
            { ok: false, status: 503 },
          ),
      ]);

      useChatStore.getState().maybeFlushQueuedHead();

      await vi.waitFor(() =>
        expect(useChatStore.getState().queuedMessages[0]?.waitingForHost).toBe(true),
      );
      const queued = useChatStore.getState().queuedMessages;
      expect(queued.map((m) => m.text)).toEqual(["A", "B"]);
      expect(queued[0]).toMatchObject({
        stableId: released("q_a", "A", 1).stableId,
        rateLimit: { retries: 1, order: 1, resendAt: null },
      });
    });

    it("lets a send that owns its failures post past a rate-limit hold instead of queueing it", async () => {
      idleSession([
        {
          ...released("q_held", "held", 1),
          requiresRetry: true,
          rateLimit: {
            retries: 4,
            since: Date.now(),
            resendAt: null,
            order: 1,
          },
        },
      ]);
      const posts = answerPosts([() => mockResponse({ queued: true, item_id: "item_side" })]);
      const onError = vi.fn();

      await useChatStore.getState().send("side question", "agent_xyz", undefined, { onError });

      expect(posts).toHaveLength(1);
      expect(onError).not.toHaveBeenCalled();
      expect(useChatStore.getState().queuedMessages.map((m) => m.text)).toEqual(["held"]);
    });

    it("sends a held message whose deadline passed even if its release never ran", async () => {
      // E.g. the queue was taken out (a side chat closing) when the release timer fired.
      idleSession([
        {
          ...released("q_a", "A", 1),
          rateLimit: { retries: 1, since: Date.now(), resendAt: Date.now() - 1_000, order: 1 },
        },
      ]);
      const posts = answerPosts([() => mockResponse({ queued: true, item_id: "item_a" })]);

      useChatStore.getState().maybeFlushQueuedHead();

      await vi.waitFor(() => expect(posts).toHaveLength(1));
      expect(useChatStore.getState().queuedMessages).toEqual([]);
    });

    it("releases a deadline that passed while its queue was taken out", async () => {
      idleSession([
        {
          ...released("q_a", "A", 1),
          rateLimit: { retries: 1, since: Date.now(), resendAt: Date.now() + 1_000, order: 1 },
        },
      ]);
      useChatStore.setState({ sessionStatus: "running" });
      const posts = answerPosts([() => mockResponse({ queued: true, item_id: "item_a" })]);
      // A side chat closing takes its queue out, and A's release timer fires meanwhile.
      const taken = useChatStore.getState().clearQueuedMessages("conv_existing");
      const realNow = Date.now.bind(Date);
      const clock = vi.spyOn(Date, "now").mockImplementation(() => realNow() + 2_000);
      onTestFinished(() => clock.mockRestore());

      useChatStore.getState().restoreQueuedMessages(taken);

      expect(useChatStore.getState().queuedMessages[0]?.rateLimit?.resendAt).toBeNull();
      // So its Send now works while the turn runs.
      useChatStore.getState().steerMessage("q_a");
      await vi.waitFor(() => expect(posts).toHaveLength(1));
    });

    it("bulk-steers a message waiting for its Retry before one dragged above it", async () => {
      idleSession([
        { queueId: "q_b", text: "B", conversationId: "conv_existing", agentId: "agent_xyz" },
        {
          ...released("q_a", "A", 1),
          requiresRetry: true,
          rateLimit: {
            retries: 4,
            since: Date.now(),
            resendAt: null,
            order: 1,
          },
        },
      ]);
      const posts = answerPosts([
        () => mockResponse({ queued: true, item_id: "item_a" }),
        () => mockResponse({ queued: true, item_id: "item_b" }),
      ]);

      useChatStore.getState().steerAllQueuedMessages("conv_existing");

      await vi.waitFor(() => expect(posts).toHaveLength(2));
      expect(
        posts.map(
          (post) => (post as { data: { content: { text: string }[] } }).data.content[0]!.text,
        ),
      ).toEqual(["A", "B"]);
    });

    it("doesn't resend on its own once the wait outlasted the retry budget", async () => {
      // Released late (a sleeping laptop, a long turn ahead): its first refusal is past 60 s.
      idleSession([
        {
          ...released("q_a", "A", 1),
          rateLimit: { retries: 1, since: Date.now() - 61_000, resendAt: null, order: 1 },
        },
      ]);
      const posts = answerPosts([() => mockResponse({ queued: true, item_id: "item_a" })]);

      useChatStore.getState().maybeFlushQueuedHead();

      await vi.waitFor(() =>
        expect(useChatStore.getState().queuedMessages[0]?.requiresRetry).toBe(true),
      );
      const state = useChatStore.getState();
      expect(posts).toEqual([]);
      expect(state.queuedMessages[0]).toMatchObject({
        text: "A",
        stableId: released("q_a", "A", 1).stableId,
        rateLimit: { order: 1, resendAt: null },
      });
      expect(state.blocks.filter((b) => b.type === "error")).toEqual([
        expect.objectContaining({
          level: "info",
          title: "Rate limited: not sent. Try again shortly.",
        }),
      ]);
      // The user's Retry starts a fresh budget and sends it.
      useChatStore.getState().steerMessage(state.queuedMessages[0]!.queueId);
      await vi.waitFor(() => expect(posts).toHaveLength(1));
    });

    it("doesn't resend on its own once its uploads outlasted the retry budget", async () => {
      const file = new File(["x"], "a.png", { type: "image/png" });
      idleSession([
        {
          ...released("q_a", "A", 1),
          files: [file],
          rateLimit: { retries: 1, since: Date.now() - 59_000, resendAt: null, order: 1 },
        },
      ]);
      let releaseUpload = () => {};
      const uploadReleased = new Promise<void>((resolve) => {
        releaseUpload = resolve;
      });
      let uploads = 0;
      const posts: unknown[] = [];
      fetchMock.mockImplementation((input, init) => {
        const url = String(input);
        if (url.endsWith("/v1/sessions/conv_existing/resources/files")) {
          uploads += 1;
          return uploadReleased.then(() =>
            mockResponse({
              id: "file_slow",
              name: "a.png",
              metadata: { filename: "a.png", bytes: 1, created_at: 0 },
            }),
          );
        }
        if (url.endsWith("/v1/sessions/conv_existing/events")) {
          posts.push(JSON.parse(String(init?.body)));
          return Promise.resolve(mockResponse({ queued: true, item_id: "item_a" }));
        }
        return defaultFetchHandler(input, init);
      });

      useChatStore.getState().maybeFlushQueuedHead();
      await vi.waitFor(() => expect(uploads).toBe(1));
      // The upload finishes once the first refusal is past 60 s old.
      const realNow = Date.now.bind(Date);
      const clock = vi.spyOn(Date, "now").mockImplementation(() => realNow() + 2_000);
      onTestFinished(() => clock.mockRestore());
      releaseUpload();

      await vi.waitFor(() =>
        expect(useChatStore.getState().queuedMessages[0]?.requiresRetry).toBe(true),
      );
      expect(posts).toEqual([]);
      expect(useChatStore.getState().queuedMessages[0]).toMatchObject({
        text: "A",
        files: [file],
        rateLimit: { order: 1, resendAt: null },
      });
    });

    it("keeps the session's background work when a spent resend stays queued", async () => {
      // The turn ahead outlasted the budget and ended with background work still running.
      idleSession([
        {
          ...released("q_a", "A", 1),
          rateLimit: { retries: 1, since: Date.now() - 61_000, resendAt: null, order: 1 },
        },
      ]);
      useChatStore.setState({
        sessionStatus: "waiting",
        backgroundTaskCount: 1,
        backgroundTasks: [{ description: "Wait for CI" }],
        backgroundAgents: [{ id: "a1", description: "Audit" }],
      });
      const posts = answerPosts([() => mockResponse({ queued: true, item_id: "item_a" })]);

      useChatStore.getState().maybeFlushQueuedHead();

      await vi.waitFor(() =>
        expect(useChatStore.getState().queuedMessages[0]?.requiresRetry).toBe(true),
      );
      expect(posts).toEqual([]);
      expect(useChatStore.getState()).toMatchObject({
        status: "idle",
        sessionStatus: "waiting",
        backgroundTaskCount: 1,
        backgroundTasks: [{ description: "Wait for CI" }],
        backgroundAgents: [{ id: "a1", description: "Audit" }],
      });
    });

    it("keeps a send waiting its turn behind a refused message about to resend", async () => {
      // A's wait is over (released) but its resend hasn't taken its turn yet.
      idleSession([released("q_a", "A", 1)]);
      const posts = answerPosts([() => mockResponse({ queued: true, item_id: "item_b" })]);

      await useChatStore.getState().send("B", "agent_xyz");

      expect(posts).toEqual([]);
      expect(useChatStore.getState().queuedMessages.map((m) => m.text)).toEqual(["A", "B"]);
    });

    it("doesn't steer a message past one waiting for its Retry", async () => {
      idleSession([
        {
          ...released("q_a", "A", 1),
          requiresRetry: true,
          rateLimit: {
            retries: 4,
            since: Date.now(),
            resendAt: null,
            order: 1,
          },
        },
        { queueId: "q_b", text: "B", conversationId: "conv_existing", agentId: "agent_xyz" },
      ]);
      const posts = answerPosts([() => mockResponse({ queued: true, item_id: "item_b" })]);

      useChatStore.getState().steerMessage("q_b");
      await tick();

      expect(posts).toEqual([]);
      expect(useChatStore.getState().queuedMessages.map((m) => m.queueId)).toEqual(["q_a", "q_b"]);
    });

    it("keeps sends waiting their turn in order behind a message held for its host", async () => {
      idleSession();
      const hostOffline = () =>
        mockResponse(
          { error: { code: "host_offline", message: "The host for this session is offline." } },
          { ok: false, status: 503 },
        );
      answerPosts([hostOffline, hostOffline]);

      await Promise.all([
        useChatStore.getState().send("A", "agent_xyz"),
        useChatStore.getState().send("B", "agent_xyz"),
      ]);

      expect(useChatStore.getState().queuedMessages.map((m) => [m.text, m.waitingForHost])).toEqual(
        [
          ["A", true],
          ["B", true],
        ],
      );
    });

    it("gives up at once when the limiter's wait outlasts the budget", async () => {
      idleSession();
      answerPosts([
        () =>
          new Response(JSON.stringify({ error: { code: "rate_limited", message: "Slow down" } }), {
            status: 429,
            headers: { "Content-Type": "application/json", "Retry-After": "120" },
          }),
      ]);

      await useChatStore.getState().send("hi", "agent_xyz");

      const state = useChatStore.getState();
      const message = "Rate limited: not sent. Try again in 2m.";
      // Kept in the queue for the user's Retry, with nothing handed to the composer.
      expect(state.queuedMessages).toEqual([
        expect.objectContaining({
          text: "hi",
          requiresRetry: true,
          rateLimit: expect.objectContaining({ resendAt: null }),
        }),
      ]);
      expect(state.blocks.filter((b) => b.type === "error")).toEqual([
        expect.objectContaining({ level: "info", title: message, message, code: "rate_limited" }),
      ]);
      expect(latestActivityErrorState(state.blocks)).toBeNull();
      expect(state.failedSendDraft).toBeFalsy();
      expect(state.status).toBe("idle");
    });

    const released = (queueId: string, text: string, order: number): QueuedMessage => ({
      queueId,
      text,
      conversationId: "conv_existing",
      agentId: "agent_xyz",
      stableId: queueId.padEnd(32, "0"),
      rateLimit: { retries: 1, since: Date.now(), resendAt: null, order },
    });

    it("keeps refused messages in order when the first is refused again", async () => {
      idleSession([released("q_a", "first", 1), released("q_b", "second", 2)]);
      answerPosts([rateLimited]);

      useChatStore.getState().maybeFlushQueuedHead();

      await vi.waitFor(() =>
        expect(useChatStore.getState().queuedMessages.map((m) => m.text)).toEqual([
          "first",
          "second",
        ]),
      );
      expect(useChatStore.getState().queuedMessages[0]?.rateLimit).toMatchObject({
        retries: 2,
        resendAt: expect.any(Number),
      });
    });

    it("reads as an ordinary failure when a resend fails for another reason", async () => {
      // B waited behind A, so it carries a later refusal order.
      idleSession([
        released("q_a", "hi", 1),
        {
          queueId: "q_b",
          text: "B",
          conversationId: "conv_existing",
          agentId: "agent_xyz",
          rateLimit: { retries: 0, resendAt: null, order: 2 },
        },
      ]);
      const posts = answerPosts([
        () => mockResponse({}, { ok: false, status: 503 }),
        () => mockResponse({ queued: true, item_id: "item_a" }),
      ]);

      useChatStore.getState().maybeFlushQueuedHead();

      await vi.waitFor(() =>
        expect(useChatStore.getState().queuedMessages[0]?.requiresRetry).toBe(true),
      );
      let queued = useChatStore.getState().queuedMessages;
      expect(queued.map((m) => m.text)).toEqual(["hi", "B"]);
      // Reads as an ordinary failure but keeps its place: B can't go first...
      expect(queued[0]?.rateLimit).toMatchObject({ failed: true, order: 1 });
      useChatStore.getState().steerMessage("q_b");
      await tick();
      expect(posts).toHaveLength(1);
      // ...and A's own Retry still sends it, under its id.
      useChatStore.getState().steerMessage(queued[0]!.queueId);
      await vi.waitFor(() => expect(posts).toHaveLength(2));
      expect((posts[1] as { data: { stable_id: string } }).data.stable_id).toBe(
        released("q_a", "hi", 1).stableId,
      );
      queued = useChatStore.getState().queuedMessages;
      expect(queued.map((m) => m.text)).toEqual(["B"]);
    });

    it("keeps a queued message for the user's Retry once its retry budget runs out", async () => {
      const stableId = "a".repeat(32);
      idleSession([
        {
          queueId: "q_held",
          text: "hi",
          conversationId: "conv_existing",
          agentId: "agent_xyz",
          stableId,
          rateLimit: {
            retries: 4,
            since: Date.now() - RATE_LIMITED_WAIT_MAX_MS + 1_000,
            resendAt: null,
            order: 1,
          },
        },
      ]);
      const posts = answerPosts([rateLimited, rateLimited]);

      useChatStore.getState().maybeFlushQueuedHead();

      await vi.waitFor(() =>
        expect(useChatStore.getState().queuedMessages[0]?.requiresRetry).toBe(true),
      );
      let state = useChatStore.getState();
      expect(posts).toHaveLength(1);
      expect(state.queuedMessages).toEqual([
        expect.objectContaining({ text: "hi", stableId, requiresRetry: true }),
      ]);
      expect(state.failedSendDraft).toBeFalsy();
      expect(state.blocks.filter((b) => b.type === "error")).toEqual([
        expect.objectContaining({ level: "info", code: "rate_limited" }),
      ]);
      expect(latestActivityErrorState(state.blocks)).toBeNull();

      // The user's Retry starts a fresh budget: refused again, it waits for another try.
      useChatStore.getState().steerMessage(state.queuedMessages[0]!.queueId);
      await vi.waitFor(() => expect(posts).toHaveLength(2));
      await vi.waitFor(() =>
        expect(useChatStore.getState().queuedMessages[0]?.rateLimit).toMatchObject({
          retries: 1,
          resendAt: expect.any(Number),
        }),
      );
      state = useChatStore.getState();
      expect(state.queuedMessages[0]).toMatchObject({ text: "hi", stableId });
      expect(state.queuedMessages[0]?.requiresRetry).toBeFalsy();
    });

    it("takes back a message's not-sent notice once the user's Retry delivers it", async () => {
      const stableId = "b".repeat(32);
      idleSession([
        {
          queueId: "q_held",
          text: "hi",
          conversationId: "conv_existing",
          agentId: "agent_xyz",
          stableId,
          rateLimit: {
            retries: 4,
            since: Date.now() - RATE_LIMITED_WAIT_MAX_MS + 1_000,
            resendAt: null,
            order: 1,
          },
        },
      ]);
      const posts = answerPosts([
        rateLimited,
        () => mockResponse({ queued: true, item_id: stableId }),
      ]);
      const notices = () => useChatStore.getState().blocks.filter((b) => b.type === "error");

      useChatStore.getState().maybeFlushQueuedHead();
      await vi.waitFor(() =>
        expect(useChatStore.getState().queuedMessages[0]?.requiresRetry).toBe(true),
      );
      expect(notices()).toEqual([expect.objectContaining({ level: "info", code: "rate_limited" })]);

      useChatStore.getState().steerMessage(useChatStore.getState().queuedMessages[0]!.queueId);
      await vi.waitFor(() => expect(posts).toHaveLength(2));
      handleSessionEvent({
        type: "session_input_consumed",
        itemId: stableId,
        itemType: "message",
        data: { role: "user", content: [{ type: "input_text", text: "hi" }] },
      });

      expect(useChatStore.getState().queuedMessages).toEqual([]);
      expect(notices()).toEqual([]);
    });
  });

  it("holds a send whose host is offline and sends it once released", async () => {
    // The server refuses (and records nothing) only because this client asks to
    // hold: the message must wait in the queue, not land back in the composer.
    useChatStore.setState({
      conversationId: "conv_existing",
      boundAgentId: "agent_xyz",
      abortController: new AbortController(),
      status: "idle",
      sessionStatus: "idle",
      blocks: [],
      pendingUserMessages: [],
      queuedMessages: [],
    });
    const holdHeaders: (string | null)[] = [];
    let hostBack = false;
    fetchMock.mockImplementation((input, init) => {
      const url = String(input);
      if (url.endsWith("/v1/sessions/conv_existing/events")) {
        holdHeaders.push(new Headers(init?.headers).get("x-omnigent-hold-when-host-offline"));
        if (!hostBack) {
          return mockResponse(
            {
              error: {
                code: "host_offline",
                message:
                  "The host for this session is offline. Your message will be sent when it reconnects.",
              },
            },
            { ok: false, status: 503 },
          );
        }
        return mockResponse({ queued: true, item_id: "item_1" });
      }
      return defaultFetchHandler(input, init);
    });

    await useChatStore.getState().send("hi", "agent_xyz");

    let state = useChatStore.getState();
    expect(holdHeaders).toEqual(["on"]);
    expect(state.failedSendDraft).toBeFalsy();
    expect(state.queuedMessages).toHaveLength(1);
    expect(state.queuedMessages[0]).toMatchObject({
      text: "hi",
      conversationId: "conv_existing",
      waitingForHost: true,
    });
    expect(state.blocks.filter((b) => b.type === "error")).toMatchObject([
      { code: "host_offline" },
    ]);

    // Still held: an idle flush must not post it into the offline host.
    useChatStore.getState().maybeFlushQueuedHead();
    expect(holdHeaders).toHaveLength(1);

    hostBack = true;
    useChatStore.getState().releaseHostHeldMessages("conv_existing");
    // ChatPage's level-triggered flush effect runs on the queue change.
    useChatStore.getState().maybeFlushQueuedHead();
    await vi.waitFor(() => expect(holdHeaders).toEqual(["on", "on"]));
    expect(useChatStore.getState().queuedMessages).toEqual([]);
  });

  // waitingForHost must also bypass enqueueMessage's startupPending direct send.
  it.each([false, true])(
    "doesn't post anything when queueing a message for an offline host (startupPending: %s)",
    (startupPending) => {
      useChatStore.setState({
        conversationId: "conv_existing",
        boundAgentId: "agent_xyz",
        abortController: new AbortController(),
        status: "idle",
        sessionStatus: "idle",
        startupPending,
        blocks: [],
        pendingUserMessages: [],
        // Queued mid-turn before the host dropped; the composer holds it while unreachable.
        queuedMessages: [
          { queueId: "q_earlier", text: "earlier", conversationId: "conv_existing" },
        ],
      });
      const posts: string[] = [];
      fetchMock.mockImplementation((input, init) => {
        if (String(input).endsWith("/v1/sessions/conv_existing/events")) {
          posts.push(String(init?.body));
          return mockResponse({ queued: true, item_id: "item_1" });
        }
        return defaultFetchHandler(input, init);
      });

      useChatStore
        .getState()
        .enqueueMessage("hi", undefined, undefined, undefined, { waitingForHost: true });

      // "earlier" waits too: refused while offline, it would be re-held behind "hi".
      useChatStore.getState().maybeFlushQueuedHead();

      expect(posts).toEqual([]);
      expect(useChatStore.getState().queuedMessages.map((m) => m.text)).toEqual(["earlier", "hi"]);
    },
  );

  it("sends nothing early while a conversation has a message waiting for its host", () => {
    const sendSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({
      conversationId: "conv_existing",
      boundAgentId: "agent_xyz",
      status: "idle",
      sessionStatus: "idle",
      send: sendSpy,
      queuedMessages: [
        { queueId: "q_before", text: "before", conversationId: "conv_existing" },
        {
          queueId: "q_held",
          text: "held",
          conversationId: "conv_existing",
          waitingForHost: true,
        },
        { queueId: "q_after", text: "after", conversationId: "conv_existing" },
      ],
    });

    // "before" too: refused while offline, it would be re-held behind "held".
    for (const queueId of ["q_before", "q_held", "q_after"]) {
      useChatStore.getState().steerMessage(queueId);
    }
    useChatStore.getState().steerAllQueuedMessages("conv_existing");
    useChatStore.getState().maybeFlushQueuedHead();

    expect(sendSpy).not.toHaveBeenCalled();
    expect(useChatStore.getState().queuedMessages.map((m) => m.text)).toEqual([
      "before",
      "held",
      "after",
    ]);
  });

  it("queues a message for an offline host without posting it until released", async () => {
    useChatStore.setState({
      conversationId: "conv_existing",
      boundAgentId: "agent_xyz",
      abortController: new AbortController(),
      status: "idle",
      sessionStatus: "idle",
      blocks: [],
      pendingUserMessages: [],
      queuedMessages: [],
    });
    const posts: string[] = [];
    fetchMock.mockImplementation((input, init) => {
      if (String(input).endsWith("/v1/sessions/conv_existing/events")) {
        posts.push(String(init?.body));
        return mockResponse({ queued: true, item_id: "item_1" });
      }
      return defaultFetchHandler(input, init);
    });

    useChatStore
      .getState()
      .enqueueMessage("hi", undefined, undefined, undefined, { waitingForHost: true });
    useChatStore.getState().maybeFlushQueuedHead();

    expect(posts).toEqual([]);
    expect(useChatStore.getState().queuedMessages).toMatchObject([
      { text: "hi", conversationId: "conv_existing", waitingForHost: true },
    ]);
    expect(useChatStore.getState().blocks).toEqual([]);

    useChatStore.getState().releaseHostHeldMessages("conv_existing");
    useChatStore.getState().maybeFlushQueuedHead();
    await vi.waitFor(() => expect(posts).toHaveLength(1));
    expect(JSON.parse(posts[0])).toMatchObject({ type: "message" });
    expect(useChatStore.getState().queuedMessages).toEqual([]);
  });

  it("surfaces the server's runner-unavailable cause verbatim when it names one", async () => {
    // Preserve the server's phase-specific detail in the error block.
    const causefulDetail =
      "The host launched runner runner_token_abc123 for this session, but it " +
      "never connected to the server within 30s — the runner process may be " +
      "hung or unable to reach the server. Check the runner log on the host.";
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
      status: "idle",
      sessionStatus: "running",
      blocks: [],
      pendingUserMessages: [],
    });
    fetchMock.mockImplementation((input, init) => {
      const url = String(input);
      if (url.endsWith("/v1/sessions/conv_existing/events")) {
        return mockResponse(
          { error: { code: "runner_unavailable", message: causefulDetail } },
          { ok: false, status: 503 },
        );
      }
      return defaultFetchHandler(input, init);
    });

    await useChatStore.getState().send("hi", "agent_xyz");

    const errorBlocks = useChatStore.getState().blocks.filter((b) => b.type === "error");
    expect(errorBlocks).toHaveLength(1);
    expect(errorBlocks[0]).toMatchObject({
      type: "error",
      message: causefulDetail,
      code: "runner_unavailable",
    });
  });

  it.each(["hi", "/compact"])("reports direct send failure (%s)", async (text) => {
    // A generic failure (not runner_unavailable) must still become visible,
    // using the server-provided message and code so it isn't swallowed.
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
      sessionHarness: "codex-native",
      status: "idle",
      blocks: [],
      pendingUserMessages: [],
    });
    fetchMock.mockImplementation((input, init) => {
      const url = String(input);
      if (url.endsWith("/v1/sessions/conv_existing/events")) {
        return mockResponse(
          { error: { code: "internal_error", message: "boom on the server" } },
          { ok: false, status: 500 },
        );
      }
      return defaultFetchHandler(input, init);
    });

    await useChatStore.getState().send(text, "agent_xyz");

    expect(fetchMock).toHaveBeenCalledWith(
      "/v1/sessions/conv_existing/events",
      expect.objectContaining({
        body: expect.stringContaining(`"type":"${text === "/compact" ? "compact" : "message"}"`),
      }),
    );
    expect(useChatStore.getState().status).toBe("idle");
    expect(useChatStore.getState().pendingUserMessages).toEqual([]);
    expect(useChatStore.getState().failedSendDraft).toMatchObject({ text });

    const errorBlocks = useChatStore.getState().blocks.filter((b) => b.type === "error");
    expect(errorBlocks).toHaveLength(1);
    expect(errorBlocks[0]).toMatchObject({
      type: "error",
      message: "boom on the server",
      code: "internal_error",
    });
  });

  it("routes a send failure to opts.onError and suppresses the default error block + draft", async () => {
    // A caller that owns its failure UX (e.g. a codex `/side`, whose error
    // belongs to the side-chat tab) passes onError. The failure must reach it,
    // and the default surfacing — a parent error block and a restored
    // failedSendDraft — must be suppressed so the parent chat stays clean.
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
      status: "idle",
      sessionStatus: "running",
      blocks: [],
      pendingUserMessages: [],
      failedSendDraft: null,
    });
    fetchMock.mockImplementation((input, init) => {
      const url = String(input);
      if (url.endsWith("/v1/sessions/conv_existing/events")) {
        return mockResponse(
          { error: { code: "invalid_input", message: "host too old for side chat" } },
          { ok: false, status: 400 },
        );
      }
      return defaultFetchHandler(input, init);
    });

    const seen: string[] = [];
    await useChatStore.getState().send("/side why", "agent_xyz", undefined, {
      onError: (message) => seen.push(message),
    });

    const state = useChatStore.getState();
    expect(seen).toEqual(["host too old for side chat"]);
    // Default surfacing suppressed: no error block, no restored draft.
    expect(state.blocks.filter((b) => b.type === "error")).toHaveLength(0);
    expect(state.failedSendDraft).toBeNull();
    // Bubble still rolled back and status still settled.
    expect(state.pendingUserMessages).toEqual([]);
    expect(state.status).toBe("idle");
  });

  it("settles optimistic pending state when an input policy denies the send", async () => {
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

    await useChatStore.getState().send("blocked by policy", "agent_xyz");

    const state = useChatStore.getState();
    // A denied INPUT policy does not persist the user message, so no
    // session.input.consumed can promote or remove the optimistic bubble.
    // The POST response itself must settle the pending entry.
    expect(state.pendingUserMessages).toEqual([]);
    // The denied POST is terminal for this attempted turn; leaving the
    // local streaming flag or sessionStatus live would keep the active
    // sidebar row running without a server turn to finish it.
    expect(state.status).toBe("idle");
    expect(state.sessionStatus).toBe("idle");
  });

  it.each([
    ["accepts", { queued: false }, ["conv_existing"]],
    ["denies", { queued: false, denied: true }, []],
  ])(
    "reports a created session's first message accepted only when the server %s it",
    async (_case, reply, expected) => {
      useChatStore.setState({
        conversationId: "conv_existing",
        abortController: new AbortController(),
        status: "idle",
        sessionStatus: "idle",
      });
      noteSessionCreatedHere("conv_existing", "first");
      const accepted: string[] = [];
      const stop = onFirstInputAccepted((sessionId) => accepted.push(sessionId));
      fetchMock.mockImplementation((input, init) => {
        if (String(input).endsWith("/v1/sessions/conv_existing/events")) {
          return mockResponse(reply);
        }
        return defaultFetchHandler(input, init);
      });
      try {
        await useChatStore.getState().send("first", "agent_xyz");
        expect(accepted).toEqual(expected);
      } finally {
        stop();
        resetSessionCreations();
      }
    },
  );

  it("reports the text the server accepted, not the text the session was created with", async () => {
    // The first send is refused; the viewer then sends something else, which is accepted. That
    // message is the session's first accepted input, and it carries none of the first one.
    useChatStore.setState({
      conversationId: "conv_existing",
      abortController: new AbortController(),
      status: "idle",
      sessionStatus: "idle",
    });
    noteSessionCreatedHere("conv_existing", "space request");
    const accepted: [string, string | null][] = [];
    const stop = onFirstInputAccepted((sessionId, text) => accepted.push([sessionId, text]));
    let reply: Record<string, unknown> = { queued: false, denied: true };
    fetchMock.mockImplementation((input, init) => {
      if (String(input).endsWith("/v1/sessions/conv_existing/events")) {
        return mockResponse(reply);
      }
      return defaultFetchHandler(input, init);
    });
    try {
      await useChatStore.getState().send("space request", "agent_xyz");
      expect(accepted).toEqual([]);
      reply = { queued: false };
      await useChatStore.getState().send("something else", "agent_xyz");
      expect(accepted).toEqual([["conv_existing", "something else"]]);
      expect(acceptedFirstInput("conv_existing")).toBe("something else");
    } finally {
      stop();
      resetSessionCreations();
    }
  });

  it("does not settle a later active chat when an old denied send resolves after navigation", async () => {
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

    const sendPromise = useChatStore.getState().send("blocked by policy", "agent_xyz");
    await tick();
    // The POST for conv_existing is paused; if it resolves after
    // navigation, its cleanup must not mutate the newly active chat.
    expect(resolvePost).not.toBeNull();
    seedSession("conv_other");
    await useChatStore.getState().switchTo("conv_other");
    useChatStore.setState({
      pendingUserMessages: [
        { tempId: "pend_other", content: [{ type: "input_text", text: "other pending" }] },
      ],
      status: "streaming",
      sessionStatus: "running",
    });

    resolvePost!();
    await sendPromise;

    const state = useChatStore.getState();
    // These values belong to conv_other. A stale denied POST from
    // conv_existing must leave them byte-for-byte intact.
    expect(state.conversationId).toBe("conv_other");
    expect(state.pendingUserMessages).toEqual([
      { tempId: "pend_other", content: [{ type: "input_text", text: "other pending" }] },
    ]);
    expect(state.status).toBe("streaming");
    expect(state.sessionStatus).toBe("running");
  });

  it("duplicate-bind: navigation-triggered switchTo after first send is a no-op", async () => {
    // After send creates a session, it sets conversationId and calls
    // bindStream. The caller's onConversationCreated navigates to
    // /c/:newId, which makes ChatPage's URL effect call switchTo(newId).
    // That call must hit the same-id guard, NOT open a second stream.
    seedSession("conv_new");

    await useChatStore.getState().send("hi", "agent_xyz", undefined, {
      onConversationCreated: () => {
        // Synchronous: model the URL-effect calling switchTo here. It
        // should return immediately via the conversationId === id guard
        // (which `send` set before invoking this callback).
        void useChatStore.getState().switchTo("conv_new");
      },
    });

    const streamOpens = fetchMock.mock.calls.filter(([u]) =>
      String(u).endsWith("/v1/sessions/conv_new/stream"),
    );
    expect(streamOpens).toHaveLength(1);
  });
});

describe("chatStore — navigate-first first send (B1/B2 regressions)", () => {
  // Drives the navigate-first flow directly (NewChatDialog owns createSession;
  // these exercise the store side): begin a client-only conversation, then
  // hydrate it onto a real id, which fires the first-message `send` internally.
  const noopNavigate = () => {};

  // hydrateLocalConversation fires `void send(...)`; flush enough microtasks +
  // the timer-based fetch acks for it to settle.
  async function settle() {
    await tick();
    await tick();
  }

  it.each([
    {
      project: { id: "proj_alpha", name: "Alpha" },
      expected: { project_id: "proj_alpha", labels: {} },
    },
    {
      project: { id: null, name: "Legacy" },
      expected: { labels: { omni_project: "Legacy" } },
    },
  ])("keeps project placement across the provisional-to-real rekey", ({ project, expected }) => {
    seedSession("conv_real");
    seedConversationsCache([]);

    const begun = beginLocalConversation("hello there", undefined, undefined, project)!;
    expect(readConversationRows()).toEqual([
      expect.objectContaining({ id: begun.tempConvId, provisional: true, ...expected }),
    ]);

    hydrateLocalConversation(
      begun.tempConvId,
      "conv_real",
      "agent_xyz",
      "hello there",
      undefined,
      begun.pendingMsgTempId,
      null,
      noopNavigate,
      undefined,
      project,
    );

    expect(readConversationRows()).toEqual([
      expect.objectContaining({ id: "conv_real", ...expected }),
    ]);
    expect(readConversationRows()[0]?.provisional).toBeUndefined();
  });

  it("happy path: reuses the bubble (no duplicate), stays streaming, arms the latch", async () => {
    seedSession("conv_real");
    const begun = beginLocalConversation("hello there", undefined);
    expect(begun).not.toBeNull();
    const { tempConvId, pendingMsgTempId } = begun!;
    expect(isTempConvId(tempConvId)).toBe(true);
    // One optimistic bubble is shown under the temp id, entry pre-streaming.
    expect(useChatStore.getState().pendingUserMessages).toHaveLength(1);

    hydrateLocalConversation(
      tempConvId,
      "conv_real",
      "agent_xyz",
      "hello there",
      undefined,
      pendingMsgTempId,
      null,
      noopNavigate,
    );
    await settle();

    const state = useChatStore.getState();
    // The bubble was reused, not duplicated.
    expect(state.pendingUserMessages).toHaveLength(1);
    expect(state.pendingUserMessages[0]!.tempId).toBe(pendingMsgTempId);
    // The hydrating send armed the latch, so the stranded-latch watchdog is live.
    const real = conversationRegistry.peek("conv_real")!.getState();
    expect(real.sendLatchedAt).not.toBeNull();
    // Exactly one POST /events for the real session (reuse ⇒ no second bubble/POST).
    const posts = fetchMock.mock.calls.filter(
      ([u, init]) =>
        String(u) === "/v1/sessions/conv_real/events" &&
        (init as RequestInit | undefined)?.method === "POST",
    );
    expect(posts).toHaveLength(1);
  });

  it.each<[string | null, string]>([
    ["pending_first", "review"],
    [null, "review"],
    ["pending_first", "tools:review"],
    [null, "tools:review"],
  ])(
    "binds an accepted managed first input (%s, %s) without posting or retaining an unsent draft",
    async (clearedPendingId, name) => {
      seedSession("conv_real");
      const { tempConvId, pendingMsgTempId } = beginLocalConversation(
        "/review the parser",
        undefined,
      )!;
      hydrateLocalConversation(
        tempConvId,
        "conv_real",
        "agent_xyz",
        "/review the parser",
        undefined,
        pendingMsgTempId,
        null,
        noopNavigate,
        undefined,
        undefined,
        true,
      );
      await settle();

      const posts = fetchMock.mock.calls.filter(
        ([u, init]) => String(u).endsWith("/events") && init?.method === "POST",
      );
      expect(posts).toHaveLength(0);
      expect(fetchMock.mock.calls.some(([u]) => String(u).endsWith("/conv_real/stream"))).toBe(
        true,
      );
      expect(useChatStore.getState().pendingUserMessages).toEqual([
        expect.objectContaining({ posted: true, initialDraft: undefined }),
      ]);
      handleSessionEvent({
        type: "slash_command",
        kind: "skill",
        name,
        arguments: "the parser",
        output: null,
        agentName: "claude-native-ui",
        itemId: "managed_command",
        responseId: "managed_response",
        clearedPendingId,
      });
      expect(useChatStore.getState().pendingUserMessages).toEqual([]);
    },
  );

  it("B1: a failed first message settles to idle (not stuck streaming)", async () => {
    seedSession("conv_real");
    fetchMock.mockImplementation((input, init) => {
      const url = String(input);
      if (url === "/v1/sessions/conv_real/events") {
        return mockResponse(
          { error: { code: "internal_error", message: "boom" } },
          {
            ok: false,
            status: 500,
          },
        );
      }
      return defaultFetchHandler(input, init);
    });

    const { tempConvId, pendingMsgTempId } = beginLocalConversation("hi", undefined)!;
    hydrateLocalConversation(
      tempConvId,
      "conv_real",
      "agent_xyz",
      "hi",
      undefined,
      pendingMsgTempId,
      null,
      noopNavigate,
    );
    await settle();

    const real = conversationRegistry.peek("conv_real")!.getState();
    // Without the fix the entry stays "streaming" forever with no latch; the
    // fix arms the latch on the hydrating send and runs the failure-settle.
    expect(real.status).toBe("idle");
    expect(real.pendingUserMessages).toEqual([]);
    // The failure is surfaced, not swallowed.
    expect(real.blocks.filter((b) => b.type === "error")).toHaveLength(1);
  });

  it("B1: a policy-denied first message settles to idle", async () => {
    seedSession("conv_real");
    fetchMock.mockImplementation((input, init) => {
      const url = String(input);
      if (url === "/v1/sessions/conv_real/events") {
        return mockResponse({ queued: false, denied: true });
      }
      return defaultFetchHandler(input, init);
    });

    const { tempConvId, pendingMsgTempId } = beginLocalConversation("blocked", undefined)!;
    hydrateLocalConversation(
      tempConvId,
      "conv_real",
      "agent_xyz",
      "blocked",
      undefined,
      pendingMsgTempId,
      null,
      noopNavigate,
    );
    await settle();

    const real = conversationRegistry.peek("conv_real")!.getState();
    expect(real.status).toBe("idle");
    expect(real.sessionStatus).toBe("idle");
    expect(real.pendingUserMessages).toEqual([]);
  });

  it("B2: a bind failure after navigate-away settles the real session, not the visible one", async () => {
    // The real session's snapshot fails, so ensureBoundSession rethrows the
    // load error BEFORE postedSessionId is assigned — the catch's B2 path.
    // A 404 isn't retried, so the bind fails at once.
    seedSession("conv_visible");
    fetchMock.mockImplementation((input, init) => {
      const url = String(input);
      const path = url.split("?")[0];
      if (path === "/v1/sessions/conv_real" && (init?.method ?? "GET") === "GET") {
        return mockResponse({}, { ok: false, status: 404 });
      }
      return defaultFetchHandler(input, init);
    });

    const { tempConvId, pendingMsgTempId } = beginLocalConversation("hi", undefined)!;
    // User navigates to another chat before the create resolves.
    useChatStore.setState({
      conversationId: "conv_visible",
      abortController: new AbortController(),
      status: "idle",
      blocks: [],
      pendingUserMessages: [],
    });
    conversationRegistry.setActive("conv_visible");

    hydrateLocalConversation(
      tempConvId,
      "conv_real",
      "agent_xyz",
      "hi",
      undefined,
      pendingMsgTempId,
      null,
      noopNavigate,
    );
    await settle();

    const visible = useChatStore.getState();
    // The visible conversation is untouched — no stray error block or status flip.
    expect(visible.conversationId).toBe("conv_visible");
    expect(visible.blocks.filter((b) => b.type === "error")).toHaveLength(0);
    expect(visible.status).toBe("idle");
    // The real (background) session carried the failure and settled to idle.
    const real = conversationRegistry.peek("conv_real")!.getState();
    expect(real.status).toBe("idle");
    expect(real.pendingUserMessages).toEqual([]);
    expect(real.blocks.filter((b) => b.type === "error")).toHaveLength(1);
  });

  it("does not promote the visible store when the route already left the temp chat", () => {
    seedSession("conv_real");
    const { tempConvId, pendingMsgTempId } = beginLocalConversation("hi", undefined)!;
    const navigate = vi.fn();

    hydrateLocalConversation(
      tempConvId,
      "conv_real",
      "agent_xyz",
      "hi",
      undefined,
      pendingMsgTempId,
      null,
      navigate,
      () => false,
    );

    expect(navigate).not.toHaveBeenCalled();
    expect(useChatStore.getState().conversationId).toBe(tempConvId);
  });

  it("a pinned background send does not consume the visible conversation's retry id", async () => {
    seedSession("conv_target");
    seedSession("conv_visible");
    await useChatStore.getState().switchTo("conv_target");
    await useChatStore.getState().switchTo("conv_visible");
    useChatStore.setState({ pendingRetryStableId: "retry_visible" });

    await useChatStore.getState().send("background first message", "agent_xyz", undefined, {
      pinnedConversationId: "conv_target",
    });

    expect(useChatStore.getState().pendingRetryStableId).toBe("retry_visible");
    const post = fetchMock.mock.calls.find(
      ([url, init]) =>
        String(url) === "/v1/sessions/conv_target/events" &&
        (init as RequestInit | undefined)?.method === "POST",
    );
    expect(post).toBeDefined();
    const body = JSON.parse((post![1] as RequestInit).body as string);
    expect(body.data.stable_id).not.toBe("retry_visible");
  });
});

describe("chatStore — a floating-panel launch's note", () => {
  const ID_A = "a".repeat(32);
  const ID_B = "b".repeat(32);
  const bubbleTexts = () =>
    useChatStore
      .getState()
      .pendingUserMessages.map((p) => p.content.map((b) => ("text" in b ? b.text : "")).join(""));
  const note = (stableId: string) => ({ stableId, text: "Fix the build", files: [] });

  it("keeps its bubble and Working through a snapshot that doesn't hold the message yet", async () => {
    seedSession("conv_note");
    const releaseSnapshot = holdNextSessionSnapshot("conv_note");
    showLaunchNote("conv_note", note(ID_A));
    expect(bubbleTexts()).toEqual(["Fix the build"]);
    expect(holdsInitialDraft(useChatStore.getState())).toBe(true);

    releaseSnapshot();
    await vi.waitFor(() => expect(useChatStore.getState().loadingConversation).toBe(false));
    expect(bubbleTexts()).toEqual(["Fix the build"]);
    expect(holdsInitialDraft(useChatStore.getState())).toBe(true);
  });

  /** Seeds a Claude-native session, whose transcript names items its own way. */
  const seedNativeSession = (id: string) => {
    seedSession(id);
    fetchMock.mockImplementation((input, init) =>
      String(input).split("?")[0] === `/v1/sessions/${id}` && (init?.method ?? "GET") === "GET"
        ? mockResponse({
            id,
            agent_id: "agent_xyz",
            status: "idle",
            created_at: 0,
            harness: "claude-native",
            labels: { "omnigent.wrapper": "claude-native-ui" },
          })
        : defaultFetchHandler(input, init),
    );
  };
  /** The bodies of the messages posted to a session, in order. */
  const postedBodies = (id: string) =>
    fetchMock.mock.calls
      .filter(([u, init]) => String(u) === `/v1/sessions/${id}/events` && init?.method === "POST")
      .map(([, init]) => String((init as RequestInit).body));

  const launchCopyCases = [
    {
      case: "a web session, whose copy carries the stable id",
      copyFirst: true,
      native: false,
      files: [],
      text: "Fix the build",
      posted: { content: [{ type: "input_text" as const, text: "Fix the build" }] },
      copy: { itemId: ID_A, clearedPendingId: null, text: "Fix the build" },
    },
    {
      case: "a Claude-native session, whose copy has its own item id and an attachment prefix",
      copyFirst: true,
      native: true,
      files: [new File(["notes"], "notes.txt", { type: "text/plain" })],
      text: "Fix the build",
      posted: {
        content: [
          { type: "input_file" as const, file_id: "file_1", filename: "notes.txt" },
          { type: "input_text" as const, text: "Fix the build" },
        ],
        pendingId: "pending_native",
      },
      copy: {
        itemId: "native_item",
        clearedPendingId: "pending_native",
        text: "[Attached: notes.txt]\nFix the build",
      },
    },
    {
      case: "a Claude-native attachment alone",
      native: true,
      files: [new File(["notes"], "notes.txt", { type: "text/plain" })],
      text: "",
      posted: {
        content: [{ type: "input_file" as const, file_id: "file_1", filename: "notes.txt" }],
        pendingId: "pending_files",
      },
      copy: {
        itemId: "native_files",
        clearedPendingId: "pending_files",
        text: "[Attached: notes.txt]",
      },
    },
  ];

  it.each(launchCopyCases)(
    "settles the panel's message into the window's own posted bubble, then one copy replaces it ($case)",
    async ({ native, files, text, posted, copy }) => {
      if (native) seedNativeSession("conv_copy");
      else seedSession("conv_copy");
      showLaunchNote("conv_copy", { stableId: ID_A, text, files });
      await vi.waitFor(() => expect(useChatStore.getState().loadingConversation).toBe(false));
      expect(useChatStore.getState().isNativeTerminalSession).toBe(native);

      // A prompt typed while the panel's message is held queues behind it.
      void useChatStore.getState().send("Next prompt", "agent_xyz");
      expect(useChatStore.getState().queuedMessages.map((m) => m.text)).toEqual(["Next prompt"]);

      // The panel's post went through: the bubble is now the window's own posted send.
      settleLaunchNote("conv_copy", ID_A, posted);
      expect(holdsInitialDraft(useChatStore.getState())).toBe(false);
      expect(useChatStore.getState().pendingUserMessages).toHaveLength(1);

      handleSessionEvent(
        {
          type: "session_input_consumed",
          itemId: copy.itemId,
          itemType: "message",
          clearedPendingId: copy.clearedPendingId,
          data: { role: "user", content: [{ type: "input_text", text: copy.text }] },
        },
        "conv_copy",
      );

      expect(useChatStore.getState().pendingUserMessages).toEqual([]);
      const committed = useChatStore.getState().blocks.filter((b) => b.type === "user_message");
      expect(committed.map((b) => b.ctx.itemId)).toEqual([copy.itemId]);

      // The turn ends, and the prompt that waited behind the held message goes out.
      handleSessionEvent(
        { type: "session_status", conversationId: "conv_copy", status: "idle" },
        "conv_copy",
      );
      useChatStore.getState().maybeFlushQueuedHead();
      await vi.waitFor(() =>
        expect(postedBodies("conv_copy").some((body) => body.includes("Next prompt"))).toBe(true),
      );
    },
  );

  it.each(launchCopyCases.filter((c) => c.copyFirst))(
    "takes a copy that lands before the panel's settle into the one bubble; the settle is then a no-op ($case)",
    ({ native, files, text, posted, copy }) => {
      if (native) seedNativeSession("conv_early");
      else seedSession("conv_early");
      showLaunchNote("conv_early", { stableId: ID_A, text, files });

      // The server's copy reaches the window while the panel's reply is still on its way.
      handleSessionEvent(
        {
          type: "session_input_consumed",
          itemId: copy.itemId,
          itemType: "message",
          clearedPendingId: copy.clearedPendingId,
          data: { role: "user", content: [{ type: "input_text", text: copy.text }] },
        },
        "conv_early",
      );

      expect(useChatStore.getState().pendingUserMessages).toEqual([]);
      expect(holdsInitialDraft(useChatStore.getState())).toBe(false);
      const committed = useChatStore.getState().blocks.filter((b) => b.type === "user_message");
      expect(committed.map((b) => b.ctx.itemId)).toEqual([copy.itemId]);

      // The panel's settle lands after the copy: it finds no bubble and changes nothing.
      settleLaunchNote("conv_early", ID_A, posted);
      expect(useChatStore.getState().pendingUserMessages).toEqual([]);
      expect(holdsInitialDraft(useChatStore.getState())).toBe(false);
      expect(useChatStore.getState().status).toBe("idle");
      const after = useChatStore.getState().blocks.filter((b) => b.type === "user_message");
      expect(after.map((b) => b.ctx.itemId)).toEqual([copy.itemId]);
    },
  );

  it("drops a held note on Stop, without restoring its message as a draft", () => {
    seedSession("conv_stop_note");
    showLaunchNote("conv_stop_note", note(ID_B));

    useChatStore.getState().stop();

    expect(bubbleTexts()).toEqual([]);
    expect(useChatStore.getState().failedSendDraft).toBeNull();
    expect(holdsInitialDraft(useChatStore.getState())).toBe(false);
  });

  it("leaves with the panel's withdrawal, and no committed copy stands in for it", () => {
    seedSession("conv_withdrawn");
    showLaunchNote("conv_withdrawn", note(ID_B));
    expect(bubbleTexts()).toEqual(["Fix the build"]);

    withdrawLaunchNote("conv_withdrawn", ID_B);

    expect(bubbleTexts()).toEqual([]);
    expect(holdsInitialDraft(useChatStore.getState())).toBe(false);
  });
});

describe("chatStore — cancel first message during session creation", () => {
  beforeEach(clearSessionDrafts);
  afterEach(clearSessionDrafts);

  it("cancels the server-owned input when Stop preceded the create response", async () => {
    seedSession("conv_cancelled");
    const { tempConvId, pendingMsgTempId } = beginLocalConversation(
      "cancel saved input",
      undefined,
    )!;
    useChatStore.getState().stop();
    hydrateLocalConversation(
      tempConvId,
      "conv_cancelled",
      "agent_xyz",
      "cancel saved input",
      undefined,
      pendingMsgTempId,
      null,
      () => {},
      undefined,
      undefined,
      true,
    );
    await tick();
    await tick();
    const posts = fetchMock.mock.calls.filter(([, init]) => init?.method === "POST");
    expect(posts).toHaveLength(1);
    expect(String(posts[0]![0])).toBe("/v1/sessions/conv_cancelled/events");
    expect(JSON.parse(String(posts[0]![1]?.body))).toMatchObject({ type: "interrupt" });
    expect(useChatStore.getState().failedSendDraft?.text).toBe("cancel saved input");
  });

  it("cancels locally and restores the original text and raw attachments immediately", () => {
    const file = new File(["unfinished instructions"], "instructions.txt", { type: "text/plain" });
    const { tempConvId } = beginLocalConversation("this prompt needs correcting", [file])!;

    useChatStore.getState().stop();

    expect(fetchMock).not.toHaveBeenCalled();
    expect(useChatStore.getState()).toMatchObject({
      conversationId: tempConvId,
      status: "idle",
      pendingUserMessages: [],
      failedSendDraft: {
        conversationId: tempConvId,
        text: "this prompt needs correcting",
        files: [file],
      },
    });
    expect(useChatStore.getState().failedSendDraft?.files[0]).toBe(file);
    expect(getSessionDraft(tempConvId)).toEqual({
      text: "this prompt needs correcting",
      files: [file],
    });
    expect(getSessionDraft(tempConvId)?.files[0]).toBe(file);
  });

  it.each([
    { label: "plain message", text: "do not send this", skill: null },
    {
      label: "slash command",
      text: "/review unfinished",
      skill: { name: "review", args: "unfinished" },
    },
  ])("binds the real session without dispatching the canceled $label", async ({ text, skill }) => {
    seedSession("conv_cancelled");
    const file = new File(["attachment"], "notes.txt", { type: "text/plain" });
    const { tempConvId, pendingMsgTempId } = beginLocalConversation(text, [file])!;
    const navigate = vi.fn();
    useChatStore.getState().stop();

    // NewChatDialog promotes the draft before handing off the created session.
    promoteSessionDraft(tempConvId, "conv_cancelled");
    hydrateLocalConversation(
      tempConvId,
      "conv_cancelled",
      "agent_xyz",
      text,
      [file],
      pendingMsgTempId,
      skill,
      navigate,
    );
    await tick();
    await tick();

    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "POST")).toEqual([]);
    expect(
      fetchMock.mock.calls.filter(([url]) => String(url) === "/v1/sessions/conv_cancelled/stream"),
    ).toHaveLength(1);
    expect(navigate).toHaveBeenCalledWith("/c/conv_cancelled", { replace: true });
    expect(useChatStore.getState()).toMatchObject({
      conversationId: "conv_cancelled",
      status: "idle",
      loadingConversation: false,
      pendingUserMessages: [],
      failedSendDraft: { conversationId: "conv_cancelled", text, files: [file] },
    });
    expect(useChatStore.getState().abortController?.signal.aborted).toBe(false);
    expect(getSessionDraft(tempConvId)).toBeUndefined();
    expect(getSessionDraft("conv_cancelled")).toEqual({ text, files: [file] });
  });

  it("preserves a newer draft and does not navigate away from another conversation", async () => {
    seedSession("conv_cancelled");
    seedSession("conv_other");
    const { tempConvId, pendingMsgTempId } = beginLocalConversation(
      "cancel this initial prompt",
      undefined,
    )!;
    const newerFile = new File(["correction"], "correction.txt", { type: "text/plain" });
    const newerDraft = { text: "use these corrected instructions", files: [newerFile] };
    setSessionDraft(tempConvId, newerDraft);

    useChatStore.getState().stop();
    expect(getSessionDraft(tempConvId)).toEqual(newerDraft);
    await useChatStore.getState().switchTo("conv_other");
    const otherDraft = { text: "unrelated work", files: [] };
    setSessionDraft("conv_other", otherDraft);
    const navigate = vi.fn();

    promoteSessionDraft(tempConvId, "conv_cancelled");
    hydrateLocalConversation(
      tempConvId,
      "conv_cancelled",
      "agent_xyz",
      "cancel this initial prompt",
      undefined,
      pendingMsgTempId,
      null,
      navigate,
    );
    await tick();
    await tick();

    expect(navigate).not.toHaveBeenCalled();
    expect(useChatStore.getState()).toMatchObject({
      conversationId: "conv_other",
      status: "idle",
      pendingUserMessages: [],
      failedSendDraft: null,
    });
    expect(getSessionDraft("conv_other")).toEqual(otherDraft);
    expect(getSessionDraft("conv_cancelled")).toEqual(newerDraft);
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "POST")).toEqual([]);
    expect(conversationRegistry.peek("conv_cancelled")?.getState()).toMatchObject({
      status: "idle",
      pendingUserMessages: [],
      failedSendDraft: { conversationId: "conv_cancelled" },
    });
  });
});

describe("chatStore — upload progress, Cancel and Retry", () => {
  const conversationId = "conv_existing";
  const eventsUrl = `/v1/sessions/${conversationId}/events`;
  // One macrotask lets every microtask the mocked upload and POST queued run first.
  const flush = () =>
    new Promise<void>((resolve) => {
      setTimeout(resolve, 20);
    });
  const callsTo = (suffix: string, method: string) =>
    fetchMock.mock.calls.filter(
      ([input, init]) => String(input).endsWith(suffix) && init?.method === method,
    );
  const postedContents = () =>
    callsTo(eventsUrl, "POST").map(([, init]) => JSON.parse(init!.body as string).data.content);
  const pendingFileId = (message: PendingUserMessage) =>
    (message.content[0] as { file_id: string }).file_id;

  beforeEach(() => {
    useUploadProgressStore.setState({ uploads: {} });
    useChatStore.setState({ conversationId, abortController: new AbortController() });
  });

  it("shows an upload's progress on its attachment, and Cancel keeps the message on its bubble", async () => {
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith("/resources/files")) return new Promise<Response>(() => {});
      return defaultFetchHandler(input, init);
    });
    const file = new File(["x".repeat(100)], "big.zip", { type: "application/zip" });
    void useChatStore.getState().send("read this", "agent_xyz", [file]);
    await flush();

    const message = useChatStore.getState().pendingUserMessages[0]!;
    const key = uploadProgressKey(message.tempId, pendingFileId(message));
    sentXhrs.at(-1)!.progress(40, 100);
    const upload = useUploadProgressStore.getState().uploads[key];
    expect(upload).toMatchObject({ name: "big.zip", size: 100, loaded: 40, total: 100 });

    upload!.cancel!();
    await flush();

    expect(postedContents()).toEqual([]);
    expect(useUploadProgressStore.getState().uploads).toEqual({});
    expect(useChatStore.getState().pendingUserMessages).toEqual([]);
    expect(useChatStore.getState().blocks.some((b) => b.type === "error")).toBe(false);
    // Parked on its bubble with the reason; the composer is not touched.
    expect(useChatStore.getState().failedSendDraft).toBeNull();
    expect(useChatStore.getState().failedUploads).toHaveLength(1);
    expect(useChatStore.getState().failedUploads[0]!.uploadFailure!.message).toBe(
      "Upload cancelled",
    );
    expect(useChatStore.getState().failedUploads[0]!.content).toEqual([
      { type: "input_file", file_id: pendingFileId(message), filename: "big.zip" },
      { type: "input_text", text: "read this" },
    ]);
  });

  it("drops Cancel at the fence: a message that may have posted is never restored", async () => {
    let answerUpload: (response: Response) => void = () => {};
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/resources/files")) {
        return new Promise<Response>((resolve) => {
          answerUpload = resolve;
        });
      }
      if (url.endsWith(eventsUrl) && init?.method === "POST")
        return new Promise<Response>(() => {});
      return defaultFetchHandler(input, init);
    });
    const file = new File(["bytes"], "notes.txt", { type: "text/plain" });
    void useChatStore.getState().send("read this", "agent_xyz", [file]);
    await flush();
    const message = useChatStore.getState().pendingUserMessages[0]!;
    const cancel =
      useUploadProgressStore.getState().uploads[
        uploadProgressKey(message.tempId, pendingFileId(message))
      ]!.cancel!;

    answerUpload(mockResponse({ id: "file_notes" }));
    await flush();
    // The POST is out and unanswered: Cancel is gone from the chip and does nothing.
    expect(callsTo(eventsUrl, "POST")).toHaveLength(1);
    expect(useUploadProgressStore.getState().uploads).toEqual({});
    cancel();
    await flush();

    expect(callsTo(eventsUrl, "POST")).toHaveLength(1);
    expect(useChatStore.getState().failedSendDraft).toBeNull();
    expect(useChatStore.getState().pendingUserMessages).toHaveLength(1);
  });

  it("Retry re-uploads the same File and posts the message once", async () => {
    let uploads = 0;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/resources/files") && init?.method === "POST") {
        uploads += 1;
        return uploads === 1
          ? mockResponse({ detail: "Upload interrupted" }, { ok: false, status: 500 })
          : mockResponse({ id: "file_retried" });
      }
      return defaultFetchHandler(input, init);
    });
    const file = new File(["bytes"], "notes.txt", { type: "text/plain" });
    await useChatStore.getState().send("read this", "agent_xyz", [file]);

    const failed = useChatStore.getState().failedUploads;
    expect(failed).toHaveLength(1);
    expect(failed[0]!.uploadFailure).toMatchObject({ message: "Upload interrupted" });
    expect(postedContents()).toEqual([]);

    failed[0]!.uploadFailure!.retry();
    // A second press of either button does nothing once the first has acted.
    failed[0]!.uploadFailure!.remove();
    await flush();

    expect(uploads).toBe(2);
    const uploadBodies = callsTo("/resources/files", "POST").map(
      ([, init]) => (init!.body as FormData).get("file") as File,
    );
    expect(uploadBodies.map((body) => body.name)).toEqual(["notes.txt", "notes.txt"]);
    expect(postedContents()).toEqual([
      [
        { type: "input_file", file_id: "file_retried", filename: "notes.txt" },
        { type: "input_text", text: "read this" },
      ],
    ]);
    expect(useChatStore.getState().failedUploads).toEqual([]);
    expect(useChatStore.getState().failedSendDraft).toBeNull();
  });
});

describe("chatStore — a stopped upload keeps its message until the user acts", () => {
  const conversationId = "conv_existing";
  const eventsUrl = `/v1/sessions/${conversationId}/events`;
  const flush = () =>
    new Promise<void>((resolve) => {
      setTimeout(resolve, 20);
    });
  const pendingFileId = (message: PendingUserMessage) =>
    (message.content[0] as { file_id: string }).file_id;
  const failingUploads = (input: RequestInfo | URL, init?: RequestInit) => {
    if (String(input).endsWith("/resources/files")) {
      return mockResponse({ detail: "Upload interrupted" }, { ok: false, status: 500 });
    }
    return defaultFetchHandler(input, init);
  };
  /** Sends `text` with `file`, whose upload fails, and returns the parked message. */
  async function parkFailedUpload(text: string, file: File) {
    fetchMock.mockImplementation(failingUploads);
    await useChatStore.getState().send(text, "agent_xyz", [file]);
    const parked = useChatStore.getState().failedUploads[0];
    expect(parked?.uploadFailure).toBeDefined();
    return parked!;
  }

  beforeEach(() => {
    useUploadProgressStore.setState({ uploads: {} });
    useChatStore.setState({ conversationId, abortController: new AbortController() });
  });

  afterEach(() => {
    vi.mocked(getCurrentUserId).mockReturnValue(null);
  });

  it("a Cancel after the uploads finish names the message, not a file", async () => {
    const file = new File(["bytes"], "notes.txt", { type: "text/plain" });
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) =>
      String(input).endsWith("/resources/files")
        ? mockResponse({ id: "file_done" })
        : defaultFetchHandler(input, init),
    );
    let releasePost: () => void = () => {};
    const held = new Promise<null>((resolve) => {
      releasePost = () => resolve(null);
    });
    void useChatStore.getState().send("read this", "agent_xyz", [file], { beforePost: () => held });
    await flush();
    const message = useChatStore.getState().pendingUserMessages[0]!;
    const cancel =
      useUploadProgressStore.getState().uploads[
        uploadProgressKey(message.tempId, pendingFileId(message))
      ]!.cancel!;

    cancel();
    releasePost();
    await flush();

    expect(callsToEvents()).toHaveLength(0);
    expect(useChatStore.getState().failedUploads[0]?.uploadFailure).toMatchObject({
      message: "Upload cancelled",
    });
    expect(useChatStore.getState().failedUploads[0]?.uploadFailure?.fileId).toBeUndefined();

    useChatStore.getState().failedUploads[0]!.uploadFailure!.remove();
    await flush();
    expect(
      fetchMock.mock.calls.some(
        ([input, init]) =>
          String(input).endsWith("/resources/files/file_done") && init?.method === "DELETE",
      ),
    ).toBe(true);
  });

  it("a Cancel during the cleanup of a real failure keeps the server's reason", async () => {
    const first = new File(["one"], "one.txt", { type: "text/plain" });
    const second = new File(["two"], "two.txt", { type: "text/plain" });
    let releaseCleanup: () => void = () => {};
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/resources/files") && init?.method === "POST") {
        return fetchMock.mock.calls.filter(
          ([u, i]) => String(u).endsWith("/resources/files") && i?.method === "POST",
        ).length === 1
          ? mockResponse({ id: "file_one" })
          : mockResponse({ detail: "Unsupported attachment type" }, { ok: false, status: 415 });
      }
      if (url.includes("/resources/files/") && init?.method === "DELETE") {
        return new Promise<Response>((resolve) => {
          releaseCleanup = () => resolve(mockResponse({ deleted: true }));
        });
      }
      return defaultFetchHandler(input, init);
    });
    void useChatStore.getState().send("read these", "agent_xyz", [first, second]);
    await flush();
    const message = useChatStore.getState().pendingUserMessages[0]!;
    const cancel =
      useUploadProgressStore.getState().uploads[
        uploadProgressKey(message.tempId, pendingFileId(message))
      ]!.cancel!;

    // The second file failed; the first one's cleanup is still running when Cancel is pressed.
    await flush();
    cancel();
    releaseCleanup();
    await flush();

    expect(useChatStore.getState().failedUploads[0]?.uploadFailure).toMatchObject({
      message: "Unsupported attachment type",
    });
  });

  it("a parked upload survives switching away and the stream ending, and Retry still works", async () => {
    seedSession("conv_other");
    const file = new File(["bytes"], "notes.txt", { type: "text/plain" });
    const parked = await parkFailedUpload("read this", file);
    const uploadsBefore = callsTo("/resources/files", "POST").length;

    await useChatStore.getState().switchTo("conv_other");
    const entry = conversationRegistry.peek(conversationId)!;
    entry.getState().abortController?.abort();
    entry.setState({ abortController: null });
    await useChatStore.getState().switchTo(conversationId);

    const back = useChatStore.getState().failedUploads;
    expect(back).toHaveLength(1);
    expect(back[0]!.uploadFailure!.message).toBe(parked.uploadFailure!.message);
    expect(back[0]!.content).toContainEqual(expect.objectContaining({ type: "input_file" }));

    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) =>
      String(input).endsWith("/resources/files")
        ? mockResponse({ id: "file_back" })
        : defaultFetchHandler(input, init),
    );
    back[0]!.uploadFailure!.retry();
    await flush();
    expect(callsTo("/resources/files", "POST").length).toBe(uploadsBefore + 1);
    expect(postedContents()).toEqual([
      [
        { type: "input_file", file_id: "file_back", filename: "notes.txt" },
        { type: "input_text", text: "read this" },
      ],
    ]);
  });

  it("a Cancel after the batch, then another send of the same File, then Remove: the other send's file is intact", async () => {
    const shared = new File(["shared"], "shared.txt", { type: "text/plain" });
    const deleted: string[] = [];
    const posted: string[] = [];
    let uploads = 0;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/resources/files") && init?.method === "POST") {
        uploads += 1;
        return mockResponse({ id: `file_${uploads}` });
      }
      if (url.includes("/resources/files/") && init?.method === "DELETE") {
        deleted.push(url.split("/").at(-1)!);
        return mockResponse({ deleted: true });
      }
      if (url.endsWith(eventsUrl) && init?.method === "POST") {
        const content = JSON.parse(init.body as string).data.content as { file_id?: string }[];
        posted.push(...content.flatMap((b) => (b.file_id ? [b.file_id] : [])));
        return mockResponse({ queued: true, item_id: "item" });
      }
      return defaultFetchHandler(input, init);
    });
    // The batch finishes, the POST waits on `beforePost`, and Cancel lands.
    void useChatStore.getState().send("first", "agent_xyz", [shared], {
      beforePost: () => new Promise<string | null>(() => {}),
    });
    await flush();
    const first = useChatStore.getState().pendingUserMessages[0]!;
    useUploadProgressStore.getState().uploads[
      uploadProgressKey(first.tempId, pendingFileId(first))
    ]!.cancel!();
    await flush();
    // Another send of the same File posts its own upload, not the parked one.
    await useChatStore.getState().send("second", "agent_xyz", [shared]);
    useChatStore.getState().failedUploads[0]!.uploadFailure!.remove();
    await flush();

    expect(posted).toEqual(["file_2"]);
    expect(deleted).toEqual(["file_1"]);
  });

  it("a send refused before its POST deletes the uploads it made, instead of orphaning them", async () => {
    const file = new File(["bytes"], "refused.txt", { type: "text/plain" });
    const deleted: string[] = [];
    let uploads = 0;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/resources/files") && init?.method === "POST") {
        uploads += 1;
        return mockResponse({ id: `file_${uploads}` });
      }
      if (url.includes("/resources/files/") && init?.method === "DELETE") {
        deleted.push(url.split("/").at(-1)!);
        return mockResponse({ deleted: true });
      }
      return defaultFetchHandler(input, init);
    });

    await useChatStore.getState().send("refused", "agent_xyz", [file], {
      beforePost: () => Promise.resolve("Held by the owner"),
    });

    expect(uploads).toBe(1);
    expect(deleted).toEqual(["file_1"]);
  });

  it("Remove drops the message and leaves the composer's own draft alone", async () => {
    const file = new File(["bytes"], "notes.txt", { type: "text/plain" });
    const parked = await parkFailedUpload("read this", file);
    const composerDraft = { conversationId, text: "typed since", files: [] };
    useChatStore.setState({ failedSendDraft: { ...composerDraft, serverRefused: false } });

    parked.uploadFailure!.remove();

    expect(useChatStore.getState().failedUploads).toEqual([]);
    expect(useChatStore.getState().failedSendDraft).toMatchObject(composerDraft);
  });

  it("Cancel with an owner's onError hands the failure to that owner, as any failure", async () => {
    let answerUpload: (response: Response) => void = () => {};
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith("/resources/files")) {
        return new Promise<Response>((resolve) => {
          answerUpload = resolve;
        });
      }
      return defaultFetchHandler(input, init);
    });
    const file = new File(["bytes"], "notes.txt", { type: "text/plain" });
    const onError = vi.fn();
    void useChatStore.getState().send("read this", "agent_xyz", [file], { onError });
    await flush();
    const message = useChatStore.getState().pendingUserMessages[0]!;
    const cancel =
      useUploadProgressStore.getState().uploads[
        uploadProgressKey(message.tempId, pendingFileId(message))
      ]!.cancel!;

    cancel();
    answerUpload(mockResponse({ id: "file_late" }));
    await flush();

    expect(onError).toHaveBeenCalledTimes(1);
    expect(useChatStore.getState().failedUploads).toEqual([]);
    expect(useChatStore.getState().failedSendDraft).toBeNull();
  });

  it("Retry whose POST fails takes the ordinary failure path and is not parked", async () => {
    const file = new File(["bytes"], "notes.txt", { type: "text/plain" });
    const parked = await parkFailedUpload("read this", file);
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/resources/files")) return mockResponse({ id: "file_retry" });
      if (url.endsWith(eventsUrl) && init?.method === "POST") {
        return mockResponse({ detail: "Runner offline" }, { ok: false, status: 503 });
      }
      return defaultFetchHandler(input, init);
    });

    parked.uploadFailure!.retry();
    await flush();

    // Once the POST starts, the message belongs to the ordinary send path, as a send without files.
    expect(useChatStore.getState().failedUploads).toEqual([]);
    expect(useChatStore.getState().failedSendDraft).toMatchObject({ text: "read this" });
  });

  it("Retry whose POST response is lost, then confirmed delivered, is not parked and deletes nothing", async () => {
    const file = new File(["bytes"], "notes.txt", { type: "text/plain" });
    const parked = await parkFailedUpload("read this", file);
    let stableIdSent = "";
    let answerPost: (error: Error) => void = () => {};
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/resources/files")) return mockResponse({ id: "file_kept" });
      if (url.endsWith(eventsUrl) && init?.method === "POST") {
        stableIdSent = JSON.parse(init.body as string).data.stable_id;
        return new Promise<Response>((_resolve, reject) => {
          answerPost = reject;
        });
      }
      return defaultFetchHandler(input, init);
    });

    parked.uploadFailure!.retry();
    await flush();
    // The consumed event proves delivery while the POST's answer is still missing.
    handleSessionEvent(
      {
        type: "session_input_consumed",
        itemId: stableIdSent,
        data: { user_authored: true },
      } as never,
      conversationId,
    );
    answerPost(new TypeError("Failed to fetch"));
    await flush();

    expect(useChatStore.getState().failedUploads).toEqual([]);
    expect(useChatStore.getState().failedSendDraft).toBeNull();
    expect(fetchMock.mock.calls.some(([, init]) => init?.method === "DELETE")).toBe(false);
  });

  it("Retry held for a host that is offline is held only, and Remove is not offered", async () => {
    const file = new File(["bytes"], "notes.txt", { type: "text/plain" });
    const parked = await parkFailedUpload("read this", file);
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/resources/files")) return mockResponse({ id: "file_held" });
      if (url.endsWith(eventsUrl) && init?.method === "POST") {
        return mockResponse(
          { error: { code: "host_offline", message: "The host is offline." } },
          { ok: false, status: 503 },
        );
      }
      return defaultFetchHandler(input, init);
    });

    parked.uploadFailure!.retry();
    await flush();

    expect(useChatStore.getState().failedUploads).toEqual([]);
    expect(useChatStore.getState().queuedMessages).toHaveLength(1);
    expect(useChatStore.getState().queuedMessages[0]).not.toHaveProperty("uploadFailure");
  });

  it("a rebind with a live parked entry leaves the composer untouched", async () => {
    vi.mocked(getCurrentUserId).mockReturnValue("user_a");
    seedSession("conv_other");
    const file = new File(["bytes"], "notes.txt", { type: "text/plain" });
    const parked = await parkFailedUpload("read this", file);
    rememberUnsentSend(conversationId, {
      stableId: parked.uploadFailure!.stableId,
      text: "read this",
      authorId: "user_a",
    });

    await useChatStore.getState().switchTo("conv_other");
    const entry = conversationRegistry.peek(conversationId)!;
    entry.getState().abortController?.abort();
    entry.setState({ abortController: null });
    await useChatStore.getState().switchTo(conversationId);

    expect(useChatStore.getState().failedSendDraft).toBeNull();
    expect(useChatStore.getState().failedUploads).toHaveLength(1);
  });

  it("Retry does not clear the composer's own restored-send tracker", async () => {
    const file = new File(["bytes"], "notes.txt", { type: "text/plain" });
    const parked = await parkFailedUpload("read this", file);
    useChatStore.setState({ pendingRetryStableId: "composer-held" });
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) =>
      String(input).endsWith("/resources/files")
        ? mockResponse({ id: "file_retry" })
        : defaultFetchHandler(input, init),
    );

    parked.uploadFailure!.retry();

    expect(useChatStore.getState().pendingRetryStableId).toBe("composer-held");
    await flush();
    expect(callsToEvents()).toHaveLength(1);
  });

  it("a parked message keeps its reload record until Remove settles it", async () => {
    clearUnsentSends();
    vi.mocked(getCurrentUserId).mockReturnValue("user_a");
    const file = new File(["bytes"], "notes.txt", { type: "text/plain" });
    const parked = await parkFailedUpload("read this", file);
    expect(peekUnsentSend(conversationId)).not.toBeNull();

    parked.uploadFailure!.remove();

    expect(peekUnsentSend(conversationId)).toBeNull();
  });

  function callsTo(suffix: string, method: string) {
    return fetchMock.mock.calls.filter(
      ([input, init]) => String(input).endsWith(suffix) && init?.method === method,
    );
  }
  function postedContents() {
    return callsTo(eventsUrl, "POST").map(
      ([, init]) => JSON.parse(init!.body as string).data.content,
    );
  }
  function callsToEvents() {
    return fetchMock.mock.calls.filter(
      ([input, init]) => String(input).endsWith(eventsUrl) && init?.method === "POST",
    );
  }
});

describe("chatStore — reload records and unsent-work invariants", () => {
  const conversationId = "conv_existing";
  const flush = () =>
    new Promise<void>((resolve) => {
      setTimeout(resolve, 20);
    });
  const failingUpload = (input: RequestInfo | URL, init?: RequestInit) =>
    String(input).endsWith("/resources/files") && init?.method === "POST"
      ? mockResponse({ detail: "Upload interrupted" }, { ok: false, status: 500 })
      : defaultFetchHandler(input, init);

  beforeEach(() => {
    clearUnsentSends();
    conversationRegistry.clear();
    vi.mocked(getCurrentUserId).mockReturnValue("user_a");
    seedSession("conv_other");
    useUploadProgressStore.setState({ uploads: {} });
    useChatStore.setState({ conversationId, abortController: new AbortController() });
  });
  afterEach(() => {
    vi.mocked(getCurrentUserId).mockReturnValue(null);
    clearUnsentSends();
  });

  /** Parks `text` with a failing upload, and returns it. */
  async function park(text: string, name: string) {
    fetchMock.mockImplementation(failingUpload);
    await useChatStore
      .getState()
      .send(text, "agent_xyz", [new File(["b"], name, { type: "text/plain" })]);
    return useChatStore.getState().failedUploads.at(-1)!;
  }
  /** Sends `text` with no files; the POST succeeds. */
  async function sendOk(text: string) {
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) =>
      defaultFetchHandler(input, init),
    );
    await useChatStore.getState().send(text, "agent_xyz", []);
  }
  /** Drops the in-memory state, as a reload does; the sessionStorage records survive. */
  async function reload() {
    conversationRegistry.clear();
    useChatStore.setState({
      conversationId: null,
      blocks: [],
      pendingUserMessages: [],
      failedUploads: [],
      failedSendDraft: null,
      queuedMessages: [],
    });
    await useChatStore.getState().switchTo(conversationId);
    await flush();
  }

  it("park A, send B successfully, reload: A's text is recoverable", async () => {
    await park("msg-a. one", "a.txt");
    await sendOk("msg-b. two");
    await reload();
    expect(useChatStore.getState().failedSendDraft?.text).toContain("msg-a. one");
  });

  it("park A, park B, reload: both messages are recoverable", async () => {
    await park("msg-a. one", "a.txt");
    await park("msg-b. two", "b.txt");
    await reload();
    const text = useChatStore.getState().failedSendDraft?.text ?? "";
    expect(text).toContain("msg-a. one");
    expect(text).toContain("msg-b. two");
  });

  it("Remove A leaves B's record alone", async () => {
    const a = await park("msg-a. one", "a.txt");
    await park("msg-b. two", "b.txt");
    a.uploadFailure!.remove();
    expect(peekUnsentSends(conversationId).map((r) => r.text)).toEqual(["msg-b. two"]);
  });

  type Action =
    | "sendOk"
    | "sendFails"
    | "sendHeld"
    | "sendLateCancel"
    | "sendShared"
    | "ownedRefusedBeforePost"
    | "refusedBeforePost"
    | "cancel"
    | "retry"
    | "remove"
    | "switchAway"
    | "deadStream"
    | "reload"
    | "hostOffline"
    | "ownedFailSend";
  const sequences: Action[][] = [
    ["sendOk"],
    ["sendFails"],
    ["sendFails", "retry"],
    ["sendFails", "remove"],
    ["sendHeld", "cancel"],
    ["sendHeld", "cancel", "retry"],
    ["sendHeld", "cancel", "remove"],
    ["sendFails", "sendOk"],
    ["sendFails", "sendFails", "reload"],
    ["sendFails", "sendOk", "reload"],
    ["sendFails", "switchAway"],
    ["sendFails", "deadStream", "reload"],
    ["sendFails", "hostOffline", "retry"],
    ["hostOffline"],
    ["ownedFailSend"],
    ["sendFails", "sendHeld", "cancel", "remove"],
    ["sendFails", "retry", "sendFails", "remove"],
    ["sendHeld", "cancel", "reload"],
    ["sendFails", "remove", "reload"],
    ["sendFails", "sendFails", "remove", "sendOk", "reload"],
    // A Cancel after the batch finished, then another send of the same File, then Remove.
    ["sendLateCancel", "cancel", "sendShared", "remove"],
    ["sendLateCancel", "cancel", "remove"],
    ["sendLateCancel", "cancel", "sendShared", "reload"],
    // An owned send held before its POST keeps its uploads for its owner's retry.
    ["ownedRefusedBeforePost", "sendShared"],
    ["ownedRefusedBeforePost", "sendShared", "remove"],
    // A parkable send refused before its POST restores to the composer and removes its uploads.
    ["refusedBeforePost"],
    ["refusedBeforePost", "sendShared", "remove"],
  ];

  it.each(sequences)("keeps every unsent message owned exactly once: %s", async (...actions) => {
    let seq = 0;
    const sharedFile = new File(["shared"], "shared.txt", { type: "text/plain" });
    const sent: string[] = [];
    const removed: { text: string; at: number }[] = [];
    const postLog: { text: string; at: number; fileIds: string[] }[] = [];
    const deletes: string[] = [];
    const ownerHeld: string[] = [];
    let uploadMode: "ok" | "fail" | "hold" = "ok";
    let postMode: "ok" | "host_offline" = "ok";
    let postSeq = 0;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/resources/files") && init?.method === "POST") {
        if (uploadMode === "fail")
          return mockResponse({ detail: "Upload interrupted" }, { ok: false, status: 500 });
        if (uploadMode === "hold") return new Promise<Response>(() => {});
        return mockResponse({ id: `file_${++postSeq}` });
      }
      if (url.endsWith(`/v1/sessions/${conversationId}/events`) && init?.method === "POST") {
        const body = JSON.parse(init.body as string).data.content as {
          type: string;
          text?: string;
          file_id?: string;
        }[];
        const text = body.find((block) => block.type === "input_text")?.text ?? "";
        if (postMode === "host_offline")
          return mockResponse(
            { error: { code: "host_offline", message: "offline" } },
            { ok: false, status: 503 },
          );
        postLog.push({
          text,
          at: ++postSeq,
          fileIds: body.flatMap((b) => (b.file_id ? [b.file_id] : [])),
        });
        return mockResponse({ queued: true, item_id: `item_${postSeq}` });
      }
      if (url.includes("/resources/files/") && init?.method === "DELETE") {
        deletes.push(url.split("/").at(-1)!);
        return mockResponse({ deleted: true });
      }
      return defaultFetchHandler(input, init);
    });
    const message = () => `msg-${++seq}. text`;
    const pendingProgress = () =>
      Object.values(useUploadProgressStore.getState().uploads).filter((u) => u.cancel);

    const step = async (action: Action): Promise<void> => {
      uploadMode = "ok";
      postMode = "ok";
      switch (action) {
        case "sendOk": {
          const text = message();
          sent.push(text);
          await useChatStore.getState().send(text, "agent_xyz", []);
          break;
        }
        case "sendFails": {
          const text = message();
          sent.push(text);
          uploadMode = "fail";
          await useChatStore
            .getState()
            .send(text, "agent_xyz", [new File(["x"], `f${seq}.txt`, { type: "text/plain" })]);
          break;
        }
        case "ownedRefusedBeforePost": {
          const text = message();
          sent.push(text);
          await useChatStore.getState().send(text, "agent_xyz", [sharedFile], {
            beforePost: () => Promise.resolve("Held by the owner"),
            onError: () => ownerHeld.push(text),
          });
          break;
        }
        case "refusedBeforePost": {
          const text = message();
          sent.push(text);
          await useChatStore.getState().send(text, "agent_xyz", [sharedFile], {
            beforePost: () => Promise.resolve("Held by the owner"),
          });
          break;
        }
        case "sendShared": {
          const text = message();
          sent.push(text);
          // Queues behind a held send in this conversation, so it is not awaited here.
          void useChatStore.getState().send(text, "agent_xyz", [sharedFile]);
          await flush();
          break;
        }
        case "sendLateCancel": {
          // The uploads finish, and the POST waits on `beforePost`: Cancel lands after the batch.
          const text = message();
          sent.push(text);
          void useChatStore.getState().send(text, "agent_xyz", [sharedFile], {
            beforePost: () => new Promise<string | null>(() => {}),
          });
          await flush();
          break;
        }
        case "sendHeld": {
          const text = message();
          sent.push(text);
          uploadMode = "hold";
          void useChatStore
            .getState()
            .send(text, "agent_xyz", [new File(["x"], `h${seq}.txt`, { type: "text/plain" })]);
          await flush();
          break;
        }
        case "cancel":
          for (const upload of pendingProgress()) upload.cancel!();
          await flush();
          break;
        case "retry": {
          const parked = useChatStore.getState().failedUploads[0];
          parked?.uploadFailure?.retry();
          await flush();
          break;
        }
        case "remove": {
          const parked = useChatStore.getState().failedUploads[0];
          if (parked !== undefined) {
            const text = parked.content.find((b) => b.type === "input_text")?.text ?? "";
            parked.uploadFailure!.remove();
            removed.push({ text, at: postSeq });
          }
          break;
        }
        case "switchAway":
          await useChatStore.getState().switchTo("conv_other");
          await useChatStore.getState().switchTo(conversationId);
          await flush();
          break;
        case "deadStream": {
          await useChatStore.getState().switchTo("conv_other");
          const entry = conversationRegistry.peek(conversationId)!;
          entry.getState().abortController?.abort();
          entry.setState({ abortController: null });
          await useChatStore.getState().switchTo(conversationId);
          await flush();
          break;
        }
        case "reload":
          await reload();
          break;
        case "hostOffline": {
          const text = message();
          sent.push(text);
          postMode = "host_offline";
          await useChatStore.getState().send(text, "agent_xyz", []);
          break;
        }
        case "ownedFailSend": {
          const text = message();
          sent.push(text);
          uploadMode = "fail";
          await useChatStore
            .getState()
            .send(text, "agent_xyz", [new File(["x"], `o${seq}.txt`, { type: "text/plain" })], {
              onError: () => ownerHeld.push(text),
            });
          break;
        }
      }
      await flush();
    };
    await actions.reduce<Promise<void>>(
      (previous, action) => previous.then(() => step(action)),
      Promise.resolve(),
    );

    // Owners of a message: the POST, the parked list, the composer's draft, a queue, or a record.
    const parked = useChatStore.getState().failedUploads;
    const queued = [
      ...useChatStore.getState().queuedMessages.map((m) => m.text),
      ...peekQueuedSends(conversationId).map((m) => m.text),
    ];
    const records = peekUnsentSends(conversationId).map((r) => r.text);
    const composer = useChatStore.getState().failedSendDraft?.text ?? "";
    const has = (texts: string[], marker: string) => texts.some((t) => t.includes(marker));
    const removedTexts = removed.map((r) => r.text);
    const posted = new Set(postLog.map((p) => p.text));
    for (const text of sent) {
      const marker = text.split(".")[0]!;
      const isPosted = has([...posted], marker);
      const owners = [
        has(
          parked.map((p) => p.content.find((b) => b.type === "input_text")?.text ?? ""),
          marker,
        ),
        composer.includes(marker),
        has([...queued, ...ownerHeld], marker),
      ].filter(Boolean).length;
      const recorded = has(records, marker);
      if (removedTexts.some((t) => t.includes(marker))) {
        // Removed: no owner remains, and it never posts after its removal.
        expect(owners, `removed ${marker} still owned`).toBe(0);
        expect(recorded, `removed ${marker} still recorded`).toBe(false);
        const removal = removed.find((r) => r.text.includes(marker))!;
        expect(
          postLog.some((p) => p.text.includes(marker) && p.at > removal.at),
          `removed ${marker} posted`,
        ).toBe(false);
        continue;
      }
      if (isPosted) {
        expect(owners, `posted ${marker} still owned`).toBe(0);
        expect(recorded, `posted ${marker} still recorded`).toBe(false);
        continue;
      }
      expect(owners, `${marker} has ${owners} owners`).toBeLessThanOrEqual(1);
      expect(owners > 0 || recorded, `${marker} lost`).toBe(true);
    }
    // Nothing delivered is removable or deleted: no DELETE names a posted file.
    const postedFiles = postLog.flatMap((p) => p.fileIds);
    expect(deletes.filter((id) => postedFiles.includes(id))).toEqual([]);
  });
});

describe("chatStore — first message during native model startup", () => {
  const sessionId = "conv_native_startup";
  const original = "unfinished first prompt";
  let harness = "claude-native";
  let sandboxStage: string | null = null;
  let failedSnapshotReads = 0;
  let snapshotModel: string | null = null;

  beforeEach(() => {
    harness = "claude-native";
    sandboxStage = null;
    failedSnapshotReads = 0;
    snapshotModel = null;
    clearSessionDrafts();
    seedSession(sessionId);
    fetchMock.mockImplementation((input, init) => {
      if (String(input).split("?")[0] === `/v1/sessions/${sessionId}`) {
        if (failedSnapshotReads > 0) {
          failedSnapshotReads -= 1;
          return mockResponse({}, { ok: false, status: 500 });
        }
        return mockResponse({
          id: sessionId,
          agent_id: "agent_xyz",
          status: "idle",
          created_at: 0,
          harness,
          labels: {
            "omnigent.wrapper":
              harness === "claude-native" ? "claude-code-native-ui" : "codex-native-ui",
          },
          llm_model: snapshotModel,
          sandbox_status: sandboxStage === null ? null : { stage: sandboxStage, error: null },
        });
      }
      return defaultFetchHandler(input, init);
    });
  });
  afterEach(clearSessionDrafts);

  function begin(files?: File[]): void {
    const { tempConvId, pendingMsgTempId } = beginLocalConversation(
      original,
      files,
      undefined,
      undefined,
      { modelOverride: harness === "claude-native" ? "haiku" : "gpt-5.6", harness },
    )!;
    hydrateLocalConversation(
      tempConvId,
      sessionId,
      "agent_xyz",
      original,
      files,
      pendingMsgTempId,
      null,
      () => {},
    );
  }

  function reportModel(): void {
    handleSessionEvent(
      { type: "session_model", conversationId: sessionId, model: "haiku" },
      sessionId,
    );
  }

  function reportSandbox(
    stage: "provisioning" | "ready" | "failed",
    error: string | null = null,
  ): void {
    handleSessionEvent(
      { type: "session_sandbox_status", conversationId: sessionId, stage, error },
      sessionId,
    );
  }

  function eventBodies(): { type: string; data: Record<string, unknown> }[] {
    return fetchMock.mock.calls
      .filter(([url, init]) => String(url).endsWith("/events") && init?.method === "POST")
      .map(([, init]) => JSON.parse(init.body as string));
  }

  async function settle(): Promise<void> {
    await tick();
    await tick();
  }

  it("keeps the first draft local until the model reports, then hands Interrupt to the runner", async () => {
    begin();
    await settle();
    expect(useChatStore.getState()).toMatchObject({
      conversationId: sessionId,
      sessionModelSeeded: true,
      pendingUserMessages: [{ initialDraft: { text: original, files: [] } }],
    });
    expect(eventBodies()).toEqual([]);

    handleSessionEvent({ type: "session_status", conversationId: sessionId, status: "idle" });
    expect(useChatStore.getState().pendingUserMessages[0]?.initialDraft).toBeDefined();
    reportModel();
    await settle();

    expect(eventBodies()).toEqual([
      {
        type: "message",
        data: expect.objectContaining({ content: [{ type: "input_text", text: original }] }),
      },
    ]);
    expect(useChatStore.getState().pendingUserMessages[0]?.initialDraft).toBeUndefined();
    expect(useChatStore.getState().status).toBe("streaming");
    useChatStore.getState().stop();
    await settle();
    expect(eventBodies().at(-1)?.type).toBe("interrupt");
    expect(useChatStore.getState().failedSendDraft).toBeNull();
  });

  it("cancels and restores repeated corrected drafts before native startup finishes", async () => {
    begin();
    await settle();
    const cancelAndExpectDraft = (text: string) => {
      useChatStore.getState().stop();
      expect(useChatStore.getState().failedSendDraft).toMatchObject({
        conversationId: sessionId,
        text,
        files: [],
      });
      expect(eventBodies()).toEqual([]);
    };
    const correctAndCancel = async (text: string) => {
      setSessionDraft(sessionId, { text: "", files: [] });
      useChatStore.setState({ failedSendDraft: null });
      const sending = useChatStore.getState().send(text, "agent_xyz");
      await settle();
      cancelAndExpectDraft(text);
      await sending;
    };
    cancelAndExpectDraft(original);
    await correctAndCancel("first correction");
    await correctAndCancel("second correction");

    const corrected = useChatStore.getState().send("final correction", "agent_xyz");
    reportModel();
    await corrected;
    expect(eventBodies()).toEqual([
      {
        type: "message",
        data: expect.objectContaining({
          content: [{ type: "input_text", text: "final correction" }],
        }),
      },
    ]);
  });

  it("does not wait for Codex's first-turn model report or own its subsequent sends locally", async () => {
    harness = "codex-native";
    begin();
    await settle();

    expect(eventBodies()).toHaveLength(1);
    expect(useChatStore.getState().sessionModelSeeded).toBe(true);
    expect(useChatStore.getState().pendingUserMessages[0]?.initialDraft).toBeUndefined();
    useChatStore.getState().stop();
    await settle();
    expect(eventBodies().at(-1)?.type).toBe("interrupt");
    expect(useChatStore.getState().failedSendDraft).toBeNull();

    const following = useChatStore.getState().send("a later Codex message", "agent_xyz");
    expect(useChatStore.getState().pendingUserMessages[0]?.initialDraft).toBeUndefined();
    await following;
    expect(eventBodies().at(-1)?.type).toBe("message");
  });

  it("waits on the background conversation's model rather than the visible conversation", async () => {
    begin();
    await settle();
    seedSession("conv_other");
    await useChatStore.getState().switchTo("conv_other");
    reportModel();
    await settle();

    expect(eventBodies()).toHaveLength(1);
    expect(useChatStore.getState()).toMatchObject({
      conversationId: "conv_other",
      pendingUserMessages: [],
      status: "idle",
      failedSendDraft: null,
    });
    expect(conversationRegistry.peek(sessionId)?.getState().pendingUserMessages[0]?.posted).toBe(
      true,
    );
  });

  it.each([false, true])(
    "does not dispatch or restore a canceled draft when binding settles (failed=%s)",
    async (failed) => {
      const baseFetch = fetchMock.getMockImplementation()!;
      let releaseBind!: () => void;
      fetchMock.mockImplementation((input, init) => {
        if (String(input).split("?")[0] === `/v1/sessions/${sessionId}`) {
          return new Promise<Response>((resolve) => {
            releaseBind = () =>
              resolve(
                failed ? mockResponse({}, { ok: false, status: 500 }) : baseFetch(input, init),
              );
          });
        }
        return baseFetch(input, init);
      });
      begin();
      await settle();
      useChatStore.getState().stop();
      setSessionDraft(sessionId, { text: "newer correction", files: [] });
      useChatStore.setState({ failedSendDraft: null });
      releaseBind();
      await settle();

      expect(eventBodies()).toEqual([]);
      expect(getSessionDraft(sessionId)?.text).toBe("newer correction");
      expect(useChatStore.getState().failedSendDraft).toBeNull();
      expect(useChatStore.getState().blocks.filter((b) => b.type === "error")).toEqual([]);
    },
  );

  it("a held first message whose upload fails restores its text, files and error without a stop", async () => {
    const file = new File(["notes"], "notes.txt", { type: "text/plain" });
    const baseFetch = fetchMock.getMockImplementation()!;
    let releaseUpload!: () => void;
    fetchMock.mockImplementation((input, init) => {
      if (String(input).endsWith("/resources/files")) {
        return new Promise<Response>((resolve) => {
          releaseUpload = () => resolve(mockResponse({}, { ok: false, status: 500 }));
        });
      }
      return baseFetch(input, init);
    });
    begin([file]);
    await settle();
    reportModel();
    await settle();
    releaseUpload();
    await settle();

    // The held first message keeps the ordinary failure path: its text and file come back
    // into the composer draft with the error shown, and nothing is posted.
    expect(eventBodies()).toEqual([]);
    expect(useChatStore.getState().failedSendDraft).toMatchObject({
      text: original,
      files: [file],
    });
    expect(useChatStore.getState().blocks.some((b) => b.type === "error")).toBe(true);
  });

  it.each([false, true])(
    "never posts an initial message canceled during upload (failed=%s)",
    async (failed) => {
      const file = new File(["notes"], "notes.txt", { type: "text/plain" });
      const baseFetch = fetchMock.getMockImplementation()!;
      let releaseUpload!: () => void;
      fetchMock.mockImplementation((input, init) => {
        if (String(input).endsWith("/resources/files")) {
          return new Promise<Response>((resolve) => {
            releaseUpload = () =>
              resolve(
                failed
                  ? mockResponse({}, { ok: false, status: 500 })
                  : mockResponse({ id: "file_uploaded" }),
              );
          });
        }
        return baseFetch(input, init);
      });
      begin([file]);
      await settle();
      reportModel();
      await settle();
      expect(releaseUpload).toBeDefined();

      useChatStore.getState().stop();
      expect(useChatStore.getState().failedSendDraft?.files[0]).toBe(file);
      releaseUpload();
      await settle();

      expect(eventBodies()).toEqual([]);
      expect(useChatStore.getState().failedSendDraft).toMatchObject({
        text: original,
        files: [file],
      });
      expect(useChatStore.getState().blocks.filter((b) => b.type === "error")).toEqual([]);
    },
  );

  it("restores the draft when native startup fails without dispatching", async () => {
    begin();
    await settle();
    handleSessionEvent({ type: "session_status", conversationId: sessionId, status: "failed" });
    await settle();

    expect(eventBodies()).toEqual([]);
    expect(useChatStore.getState()).toMatchObject({
      status: "idle",
      pendingUserMessages: [],
      failedSendDraft: { conversationId: sessionId, text: original, files: [] },
    });
    expect(useChatStore.getState().blocks.some((b) => b.type === "error")).toBe(true);
  });

  it("bounds the model wait and restores the draft instead of silently sending it", async () => {
    vi.useFakeTimers();
    begin();
    await vi.advanceTimersByTimeAsync(0);
    expect(eventBodies()).toEqual([]);
    await vi.advanceTimersByTimeAsync(180_000);

    expect(eventBodies()).toEqual([]);
    expect(useChatStore.getState()).toMatchObject({
      status: "idle",
      pendingUserMessages: [],
      failedSendDraft: { conversationId: sessionId, text: original, files: [] },
    });
    expect(useChatStore.getState().blocks).toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          type: "error",
          message: expect.stringContaining("model did not finish starting"),
        }),
      ]),
    );
  });

  it("does not count a sandbox launch against the model wait", async () => {
    sandboxStage = "provisioning";
    vi.useFakeTimers();
    begin();
    await vi.advanceTimersByTimeAsync(10 * 60_000);
    expect(eventBodies()).toEqual([]);
    expect(useChatStore.getState().pendingUserMessages[0]?.initialDraft).toBeDefined();
    expect(useChatStore.getState().blocks.filter((b) => b.type === "error")).toEqual([]);

    reportSandbox("ready");
    await vi.advanceTimersByTimeAsync(179_000);
    expect(useChatStore.getState().pendingUserMessages[0]?.initialDraft).toBeDefined();
    reportModel();
    await vi.advanceTimersByTimeAsync(0);
    expect(eventBodies()).toEqual([
      {
        type: "message",
        data: expect.objectContaining({ content: [{ type: "input_text", text: original }] }),
      },
    ]);
  });

  it("bounds the model wait once the sandbox is up", async () => {
    sandboxStage = "provisioning";
    vi.useFakeTimers();
    begin();
    await vi.advanceTimersByTimeAsync(10 * 60_000);
    reportSandbox("ready");
    await vi.advanceTimersByTimeAsync(180_000);

    expect(eventBodies()).toEqual([]);
    expect(useChatStore.getState().failedSendDraft).toMatchObject({ text: original });
    expect(useChatStore.getState().blocks).toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          type: "error",
          message: expect.stringContaining("model did not finish starting"),
        }),
      ]),
    );
  });

  it.each(["claude-native", "codex-native"])(
    "restores the %s draft with the reason when the sandbox launch fails",
    async (nativeHarness) => {
      harness = nativeHarness;
      sandboxStage = "provisioning";
      begin();
      await settle();
      reportSandbox("failed", "quota exceeded");
      await settle();

      expect(eventBodies()).toEqual([]);
      expect(useChatStore.getState()).toMatchObject({
        status: "idle",
        pendingUserMessages: [],
        failedSendDraft: { conversationId: sessionId, text: original, files: [] },
      });
      expect(useChatStore.getState().blocks).toEqual(
        expect.arrayContaining([
          expect.objectContaining({
            type: "error",
            message: "The session's managed sandbox failed to launch: quota exceeded",
          }),
        ]),
      );
    },
  );

  it("sends the held message when a reconnect shows the launch ended while the stream was down", async () => {
    sandboxStage = "connecting";
    begin();
    await settle();
    reportModel();
    await settle();
    expect(eventBodies()).toEqual([]);

    // `ready` is not replayed: one sent while the stream reconnects (re-addressing
    // to the host's replica) only shows up in the reconnect snapshot.
    sandboxStage = null;
    closeOpenEmptyStreams();

    await vi.waitFor(() =>
      expect(eventBodies()).toEqual([
        {
          type: "message",
          data: expect.objectContaining({ content: [{ type: "input_text", text: original }] }),
        },
      ]),
    );
    expect(useChatStore.getState().sandboxStatus).toBeNull();
  });

  it("sends the held message soon after load when the launch ended before the stream subscribed", async () => {
    sandboxStage = "connecting";
    vi.useFakeTimers();
    begin();
    await vi.advanceTimersByTimeAsync(0);
    reportModel();
    // The 3 s re-read still sees the launch, as one dropped for a racing event would.
    await vi.advanceTimersByTimeAsync(3_000);
    expect(eventBodies()).toEqual([]);

    // A `ready` sent between the page's first snapshot and its stream subscribing.
    sandboxStage = null;
    await vi.advanceTimersByTimeAsync(5_000);

    expect(eventBodies()).toEqual([
      {
        type: "message",
        data: expect.objectContaining({ content: [{ type: "input_text", text: original }] }),
      },
    ]);
    expect(useChatStore.getState().sandboxStatus).toBeNull();
  });

  it("re-reads a launch seen at load while another conversation is on screen", async () => {
    sandboxStage = "connecting";
    vi.useFakeTimers();
    begin();
    await vi.advanceTimersByTimeAsync(0);
    reportModel();
    seedSession("conv_other");
    await Promise.all([
      useChatStore.getState().switchTo("conv_other"),
      vi.advanceTimersByTimeAsync(0),
    ]);

    // A `ready` sent between the page's first snapshot and its stream subscribing.
    sandboxStage = null;
    await vi.advanceTimersByTimeAsync(3_000);

    expect(eventBodies()).toEqual([
      {
        type: "message",
        data: expect.objectContaining({ content: [{ type: "input_text", text: original }] }),
      },
    ]);
    expect(conversationRegistry.peek(sessionId)?.getState().sandboxStatus).toBeNull();
  });

  it("re-reads a launch after an off-screen reconnect whose own snapshot read failed", async () => {
    sandboxStage = "connecting";
    vi.useFakeTimers();
    begin();
    await vi.advanceTimersByTimeAsync(0);
    reportModel();
    // Past the first open's re-reads, which still see the launch.
    await vi.advanceTimersByTimeAsync(30_000);
    seedSession("conv_other");
    await Promise.all([
      useChatStore.getState().switchTo("conv_other"),
      vi.advanceTimersByTimeAsync(0),
    ]);
    expect(eventBodies()).toEqual([]);

    // `ready` lands while the stream is down, and the reconnect's own read fails.
    sandboxStage = null;
    failedSnapshotReads = 1;
    closeOpenEmptyStreams();
    // Up to 3 s of background reconnect jitter, then the first 3 s re-read.
    await vi.advanceTimersByTimeAsync(6_000);

    expect(eventBodies()).toEqual([
      {
        type: "message",
        data: expect.objectContaining({ content: [{ type: "input_text", text: original }] }),
      },
    ]);
  });

  it("restores the draft if the sandbox launch never reports an end", async () => {
    harness = "codex-native";
    sandboxStage = "provisioning";
    vi.useFakeTimers();
    begin();
    await vi.advanceTimersByTimeAsync(20 * 60_000);

    expect(eventBodies()).toEqual([]);
    expect(useChatStore.getState().failedSendDraft).toMatchObject({ text: original });
    expect(useChatStore.getState().blocks).toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          type: "error",
          message: expect.stringContaining("sandbox did not finish launching"),
        }),
      ]),
    );
  });

  it("keeps a Codex first message local until its sandbox is ready", async () => {
    // Codex doesn't report its model before a prompt, so only the launch holds it.
    harness = "codex-native";
    sandboxStage = "provisioning";
    begin();
    await settle();
    expect(eventBodies()).toEqual([]);
    expect(useChatStore.getState().pendingUserMessages[0]?.initialDraft).toBeDefined();

    reportSandbox("ready");
    await settle();
    expect(eventBodies()).toEqual([
      {
        type: "message",
        data: expect.objectContaining({ content: [{ type: "input_text", text: original }] }),
      },
    ]);
  });

  it("keeps a queued follow-up behind a first message held past the stranded-send bound", async () => {
    harness = "codex-native";
    sandboxStage = "provisioning";
    seedConversationsCache([conv(sessionId, "idle")]);
    vi.useFakeTimers();
    begin();
    await vi.advanceTimersByTimeAsync(0);
    useChatStore.getState().enqueueMessage("follow-up", undefined);
    await vi.advanceTimersByTimeAsync(4 * 60_000);
    useChatStore.getState().maybeFlushQueuedHead();
    reportSandbox("ready");
    await vi.advanceTimersByTimeAsync(0);

    expect(eventBodies().map((body) => body.data.content)).toEqual([
      [{ type: "input_text", text: original }],
    ]);
    expect(useChatStore.getState().queuedMessages.map((m) => m.text)).toEqual(["follow-up"]);
  });

  it("releases a queued follow-up only once the dispatched first message itself stalls", async () => {
    harness = "codex-native";
    sandboxStage = "provisioning";
    seedConversationsCache([conv(sessionId, "idle")]);
    // The first POST never settles once the sandbox is up.
    const respond = fetchMock.getMockImplementation()!;
    fetchMock.mockImplementation((input, init) => {
      const body = init?.method === "POST" ? JSON.parse(String(init.body ?? "{}")) : {};
      if (String(input).endsWith("/events") && body.data?.content?.[0]?.text === original) {
        return new Promise<Response>(() => {});
      }
      return respond(input, init);
    });
    const sentTexts = () =>
      eventBodies().map((body) => (body.data.content as { text?: string }[])[0]?.text);
    vi.useFakeTimers();
    begin();
    await vi.advanceTimersByTimeAsync(0);
    useChatStore.getState().enqueueMessage("follow-up", undefined);
    await vi.advanceTimersByTimeAsync(359_000);
    reportSandbox("ready");
    await vi.advanceTimersByTimeAsync(2_000);
    useChatStore.getState().maybeFlushQueuedHead();
    await vi.advanceTimersByTimeAsync(0);
    expect(sentTexts()).toEqual([original]);

    // The stranded-send bound counts from the dispatch, not from the hold.
    await vi.advanceTimersByTimeAsync(180_000);
    useChatStore.getState().maybeFlushQueuedHead();
    await vi.advanceTimersByTimeAsync(0);
    expect(sentTexts()).toEqual([original, "follow-up"]);
  });

  it.each([
    ["send now", "stop"],
    ["send now", "failed launch"],
    ["steer all", "stop"],
    ["steer all", "failed launch"],
    ["steer all", "ready"],
  ] as const)(
    "keeps a follow-up queued through %s while the first message is held, then %s",
    async (entry, outcome) => {
      harness = "codex-native";
      sandboxStage = "provisioning";
      const queuedTexts = () => useChatStore.getState().queuedMessages.map((m) => m.text);
      const sentTexts = () =>
        eventBodies().map((body) => (body.data.content as { text?: string }[])[0]?.text);
      begin();
      await settle();
      useChatStore.getState().enqueueMessage("follow-up", undefined);
      const [queued] = useChatStore.getState().queuedMessages;
      if (entry === "send now") useChatStore.getState().steerMessage(queued!.queueId);
      else useChatStore.getState().steerAllQueuedMessages(sessionId);
      await settle();
      expect(queuedTexts()).toEqual(["follow-up"]);

      if (outcome === "stop") useChatStore.getState().stop();
      else if (outcome === "failed launch") reportSandbox("failed", "quota exceeded");
      else reportSandbox("ready");
      await settle();

      // The page drains the queue whenever the store settles (ChatPage's level-triggered
      // flush); however the hold ended, that must neither lose the follow-up nor send it first.
      useChatStore.getState().maybeFlushQueuedHead();
      await settle();
      expect(queuedTexts()).toEqual(["follow-up"]);
      expect(sentTexts()).toEqual(outcome === "ready" ? [original] : []);
      if (outcome !== "ready") {
        expect(useChatStore.getState().failedSendDraft).toMatchObject({ text: original });
        expect(useChatStore.getState().queuedMessages[0]?.requiresRetry).toBe(true);
      }
    },
  );

  it("queues a direct send behind a first message still held for startup", async () => {
    harness = "codex-native";
    sandboxStage = "provisioning";
    begin();
    await settle();
    void useChatStore.getState().send("follow-up", "agent_xyz");
    await settle();

    expect(eventBodies()).toEqual([]);
    expect(useChatStore.getState().queuedMessages.map((m) => m.text)).toEqual(["follow-up"]);
    expect(useChatStore.getState().pendingUserMessages).toHaveLength(1);
  });

  it("turns away a pinned side chat while the first message is still held", async () => {
    // A side chat forks the agent's thread, which doesn't exist until the first message lands.
    harness = "codex-native";
    sandboxStage = "provisioning";
    vi.useFakeTimers();
    begin();
    await vi.advanceTimersByTimeAsync(0);
    const onError = vi.fn();
    void useChatStore.getState().send("/side what changed?", "agent_xyz", undefined, {
      pinnedConversationId: sessionId,
      onError,
    });
    await vi.advanceTimersByTimeAsync(4 * 60_000);

    expect(eventBodies()).toEqual([]);
    expect(onError).toHaveBeenCalledWith(expect.stringContaining("still starting"));
  });

  it.each(["a sandbox launch", "a model start"] as const)(
    "steers only the first queued message while %s holds sends, keeping the rest in place",
    async (cause) => {
      // Claude holds a message until it reports its model, with or without a launch.
      if (cause === "a sandbox launch") {
        harness = "codex-native";
        sandboxStage = "provisioning";
      }
      begin();
      await settle();
      useChatStore.getState().stop();
      await settle();
      const queued = ["second", "third"].map((text, index) => ({
        queueId: `q_held_${index}`,
        stableId: `stable_held_${index}`,
        text,
        conversationId: sessionId,
      }));
      useChatStore.setState({ queuedMessages: queued });
      useChatStore.getState().steerAllQueuedMessages(sessionId);
      await settle();

      expect(eventBodies()).toEqual([]);
      expect(useChatStore.getState().pendingUserMessages).toMatchObject([
        { initialDraft: { text: "second" } },
      ]);
      expect(useChatStore.getState().queuedMessages).toEqual([queued[1]]);
      expect(useChatStore.getState().blocks.filter((b) => b.type === "error")).toEqual([]);
    },
  );

  it("hands a held-time send with its own error handler back to it", async () => {
    harness = "codex-native";
    sandboxStage = "provisioning";
    begin();
    await settle();
    const onError = vi.fn();
    void useChatStore.getState().send("second", "agent_xyz", undefined, {
      stableId: "stable_second",
      pinnedConversationId: sessionId,
      onError,
    });
    await settle();

    expect(onError).toHaveBeenCalledWith(expect.stringContaining("still starting"));
    expect(eventBodies()).toEqual([]);
    expect(useChatStore.getState().queuedMessages).toEqual([]);
  });

  it("queues a pinned send to another held session that has no handler", async () => {
    harness = "codex-native";
    sandboxStage = "provisioning";
    begin();
    await settle();
    conversationRegistry.acquire("conv_child").setState({
      pendingUserMessages: [
        {
          tempId: "pend_child",
          content: [{ type: "input_text", text: "child first" }],
          initialDraft: { text: "child first", files: [] },
          createdAtS: 0,
        },
      ],
    });
    void useChatStore.getState().send("child second", "agent_xyz", undefined, {
      pinnedConversationId: "conv_child",
    });
    await settle();

    expect(eventBodies()).toEqual([]);
    expect(useChatStore.getState().queuedMessages).toMatchObject([
      { conversationId: "conv_child", text: "child second" },
    ]);
    expect(conversationRegistry.peek("conv_child")?.getState().failedSendDraft).toBeNull();
  });

  it("sends the draft once a status snapshot carries the model report the stream missed", async () => {
    vi.useFakeTimers();
    begin();
    await vi.advanceTimersByTimeAsync(0);
    snapshotModel = "haiku";
    await vi.advanceTimersByTimeAsync(60_000);

    expect(eventBodies()).toEqual([
      {
        type: "message",
        data: expect.objectContaining({ content: [{ type: "input_text", text: original }] }),
      },
    ]);
    expect(useChatStore.getState()).toMatchObject({ llmModel: "haiku", sessionModelSeeded: false });
  });

  /** Park matching requests until `release` answers them or their signal aborts. */
  function parkRequests(matches: (url: string, init?: RequestInit) => boolean): {
    release: () => void;
  } {
    const baseFetch = fetchMock.getMockImplementation()!;
    const parked: (() => void)[] = [];
    fetchMock.mockImplementation((input, init) =>
      matches(String(input), init)
        ? new Promise<Response>((resolve, reject) => {
            init?.signal?.addEventListener("abort", () =>
              reject(new DOMException("aborted", "AbortError")),
            );
            parked.push(() => resolve(baseFetch(input, init)));
          })
        : baseFetch(input, init),
    );
    return { release: () => parked.splice(0).forEach((answer) => answer()) };
  }

  /**
   * Start the session, then switch away with its stream unopened, so only the
   * model-wait deadline can read its snapshot.
   */
  async function beginInBackground(): Promise<void> {
    vi.useFakeTimers();
    parkRequests((url) => url === `/v1/sessions/${sessionId}/stream`);
    begin();
    await vi.advanceTimersByTimeAsync(0);
    seedSession("conv_other");
    const switching = useChatStore.getState().switchTo("conv_other");
    await vi.advanceTimersByTimeAsync(0);
    await switching;
  }

  const parkSnapshots = () =>
    parkRequests(
      (url, init) =>
        url.split("?")[0] === `/v1/sessions/${sessionId}` && (init?.method ?? "GET") === "GET",
    );

  it("re-reads the snapshot at the model-wait deadline before failing the draft", async () => {
    await beginInBackground();
    snapshotModel = "haiku";
    await vi.advanceTimersByTimeAsync(179_000);
    expect(eventBodies()).toEqual([]);
    await vi.advanceTimersByTimeAsync(1_000);

    expect(eventBodies()).toHaveLength(1);
    expect(conversationRegistry.peek(sessionId)?.getState()).toMatchObject({
      llmModel: "haiku",
      sessionModelSeeded: false,
    });
    expect(useChatStore.getState().failedSendDraft).toBeNull();
  });

  it("sends once when the live report lands during the deadline re-read", async () => {
    await beginInBackground();
    const snapshots = parkSnapshots();
    await vi.advanceTimersByTimeAsync(180_000);
    expect(eventBodies()).toEqual([]);

    reportModel();
    await vi.advanceTimersByTimeAsync(0);
    expect(eventBodies()).toHaveLength(1);
    snapshotModel = "stale-model";
    snapshots.release();
    await vi.advanceTimersByTimeAsync(0);

    expect(eventBodies()).toHaveLength(1);
    expect(conversationRegistry.peek(sessionId)?.getState()).toMatchObject({
      llmModel: "haiku",
      failedSendDraft: null,
    });
  });

  it("restores the draft when the deadline re-read times out", async () => {
    await beginInBackground();
    parkSnapshots();
    await vi.advanceTimersByTimeAsync(180_000);
    expect(conversationRegistry.peek(sessionId)?.getState().failedSendDraft).toBeNull();
    await vi.advanceTimersByTimeAsync(15_000);

    expect(eventBodies()).toEqual([]);
    const state = conversationRegistry.peek(sessionId)?.getState();
    expect(state).toMatchObject({
      pendingUserMessages: [],
      failedSendDraft: { conversationId: sessionId, text: original, files: [] },
    });
    expect(state?.blocks).toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          type: "error",
          message: expect.stringContaining("model did not finish starting"),
        }),
      ]),
    );
  });

  it("gives the model a fresh deadline after a launch during the deadline re-read", async () => {
    await beginInBackground();
    const snapshots = parkSnapshots();
    await vi.advanceTimersByTimeAsync(180_000);
    reportSandbox("provisioning");
    reportSandbox("ready");
    snapshots.release();
    await vi.advanceTimersByTimeAsync(179_000);

    const state = conversationRegistry.peek(sessionId)?.getState();
    expect(eventBodies()).toEqual([]);
    expect(state?.failedSendDraft).toBeNull();
    expect(state?.pendingUserMessages[0]?.initialDraft).toBeDefined();
    reportModel();
    await vi.advanceTimersByTimeAsync(0);
    expect(eventBodies()).toHaveLength(1);
  });

  it("abandons the waiting send when its conversation is disposed", async () => {
    begin();
    await settle();
    conversationRegistry.release(sessionId);
    reportModel();
    await settle();

    expect(eventBodies()).toEqual([]);
    expect(conversationRegistry.peek(sessionId)).toBeUndefined();
  });
});

describe("chatStore — sending during a model switch", () => {
  const sessionId = "conv_model_switch_send";

  beforeEach(clearSessionDrafts);
  afterEach(clearSessionDrafts);

  async function beginModelSwitch(): Promise<() => Promise<void>> {
    seedSession(sessionId, [
      userMessage("previous", "hello"),
      assistantMessage("previous", "hello"),
    ]);
    let releasePatch!: (response: Response) => void;
    fetchMock.mockImplementation((input, init) => {
      if (String(input).split("?")[0] === `/v1/sessions/${sessionId}`) {
        if (init?.method === "PATCH") {
          return new Promise<Response>((resolve) => {
            releasePatch = resolve;
          });
        }
        return mockResponse({
          id: sessionId,
          agent_id: "agent_xyz",
          status: "idle",
          created_at: 0,
          harness: "claude-native",
          labels: { "omnigent.wrapper": "claude-code-native-ui" },
          llm_model: "haiku",
        });
      }
      return defaultFetchHandler(input, init);
    });
    await useChatStore.getState().switchTo(sessionId);
    expect(useChatStore.getState()).toMatchObject({
      status: "idle",
      sessionModelSeeded: false,
      llmModel: "haiku",
    });
    const changingModel = useChatStore.getState().setModel("sonnet", { expectConfirmation: true });
    await tick();
    expect(useChatStore.getState().pendingModelChange).toBe("sonnet");
    return async () => {
      handleSessionEvent(
        { type: "session_model", conversationId: sessionId, model: "sonnet" },
        sessionId,
      );
      releasePatch(mockResponse({ id: sessionId, model_override: "sonnet" }));
      await changingModel;
    };
  }

  function eventBodies(): { type: string; data: Record<string, unknown> }[] {
    return fetchMock.mock.calls
      .filter(([url, init]) => String(url).endsWith("/events") && init?.method === "POST")
      .map(([, init]) => JSON.parse(init.body as string));
  }

  it("keeps an existing session's message local until the model switch is confirmed", async () => {
    const confirmModel = await beginModelSwitch();
    const sending = useChatStore.getState().send("use the new model", "agent_xyz");
    await tick();
    expect(eventBodies()).toEqual([]);

    await confirmModel();
    await sending;
    expect(eventBodies()).toEqual([
      {
        type: "message",
        data: expect.objectContaining({
          content: [{ type: "input_text", text: "use the new model" }],
        }),
      },
    ]);
    expect(useChatStore.getState().pendingUserMessages[0]?.initialDraft).toBeUndefined();
  });

  it("restores a stopped draft and sends only its correction after the model switch", async () => {
    const confirmModel = await beginModelSwitch();
    const sending = useChatStore.getState().send("unfinished instructions", "agent_xyz");
    await tick();
    useChatStore.getState().stop();
    await sending;

    expect(useChatStore.getState()).toMatchObject({
      status: "idle",
      pendingUserMessages: [],
      pendingModelChange: "sonnet",
      failedSendDraft: { conversationId: sessionId, text: "unfinished instructions", files: [] },
    });
    expect(getSessionDraft(sessionId)).toEqual({ text: "unfinished instructions", files: [] });
    expect(eventBodies()).toEqual([]);

    setSessionDraft(sessionId, { text: "", files: [] });
    useChatStore.setState({ failedSendDraft: null });
    const corrected = useChatStore.getState().send("corrected instructions", "agent_xyz");
    await tick();
    expect(eventBodies()).toEqual([]);
    const correctedPending = useChatStore.getState().pendingUserMessages;
    handleSessionEvent(
      {
        type: "slash_command",
        kind: "command",
        name: "model",
        arguments: "sonnet",
        output: null,
        agentName: "claude-native-ui",
        itemId: "item_model_switch",
        responseId: "response_model_switch",
      },
      sessionId,
    );
    expect(useChatStore.getState().pendingUserMessages).toEqual(correctedPending);
    await confirmModel();
    await corrected;

    expect(eventBodies()).toEqual([
      {
        type: "message",
        data: expect.objectContaining({
          content: [{ type: "input_text", text: "corrected instructions" }],
        }),
      },
    ]);
  });

  it("still interrupts an active response while restoring a model-switch draft", async () => {
    const confirmModel = await beginModelSwitch();
    useChatStore.setState({
      status: "streaming",
      sessionStatus: "running",
      activeResponse: { responseId: "response_active", state: "streaming", error: null },
    });
    const sending = useChatStore.getState().send("unfinished steering instructions", "agent_xyz");
    await tick();
    useChatStore.getState().stop();
    await sending;

    // The turn settles once the server takes the interrupt.
    await vi.waitFor(() =>
      expect(useChatStore.getState()).toMatchObject({
        status: "idle",
        sessionStatus: "idle",
        pendingUserMessages: [],
        activeResponse: { responseId: "response_active", state: "cancelled" },
        failedSendDraft: {
          conversationId: sessionId,
          text: "unfinished steering instructions",
          files: [],
        },
      }),
    );
    await confirmModel();
    await tick();
    expect(eventBodies()).toEqual([expect.objectContaining({ type: "interrupt" })]);
  });
});
