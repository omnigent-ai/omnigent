import type { Conversation, ConversationsPage } from "@/hooks/useConversations";
import {
  askUserQuestionSignature,
  clearAskUserQuestionDraft,
  saveAskUserQuestionDraft,
} from "@/lib/askUserQuestionDrafts";
import type { ElicitationBlock } from "@/lib/blocks";
import type { ConversationItem } from "@/lib/conversationItems";
import type { McpServerStartup } from "@/lib/events";
import { getCurrentAuthorId } from "@/lib/identity";
import { resetLocalElicitationResolutionsForTests } from "@/lib/localElicitationResolutions";
import { resetRateLimitWindowForTests } from "@/lib/throttleWindow";
import { QueryClient, type InfiniteData } from "@tanstack/react-query";
import { afterEach, beforeEach, vi } from "vitest";
import { initChatStore, resetPendingInterruptsForTests, useChatStore } from "./chatStore";
import { conversationRegistry } from "./conversationRegistry";
import {
  resetStreamSlotManager,
  setStreamSlotManagerForTest,
  type StreamSlot,
  type StreamSlotManager,
} from "./streamSlots";

// The real `send` action, captured before any test stubs it via
// setState({ send: spy }). Zustand's setState permanently overwrites the
// action, so beforeEach restores this so a later test (e.g. cross-path
// ordering) exercises the genuine send() path rather than a leftover spy.
const realSend = useChatStore.getState().send;

// Stub the viewer-identity lookup for deterministic author stamping on
// optimistic sends. Defaults to null — the same value the real module
// returns before identity resolves / in single-user mode — so tests
// don't pick up ambient identity. A `vi.fn` (not the real impl) so
// per-test `mockReturnValue` works; reset in afterEach so a stubbed
// identity never leaks across tests.
function userMessage(responseId: string, text: string): ConversationItem {
  return {
    id: `msg_${responseId}_user`,
    response_id: responseId,
    type: "message",
    role: "user",
    status: "completed",
    content: [{ type: "input_text", text }],
  };
}

function assistantMessage(
  responseId: string,
  text: string,
  streamMessageId?: string,
): ConversationItem {
  return {
    id: `msg_${responseId}_asst`,
    response_id: responseId,
    type: "message",
    role: "assistant",
    status: "completed",
    model: "test-agent",
    content: [{ type: "output_text", text }],
    ...(streamMessageId !== undefined ? { stream_message_id: streamMessageId } : {}),
  };
}

function nativeToolItem(responseId: string): ConversationItem {
  return {
    id: `nt_${responseId}`,
    response_id: responseId,
    type: "mcp_call",
    status: "completed",
    name: "read_database",
    data: { rows: 3 },
  };
}

// Controllers of every open `emptyStream`, closed in `afterEach`.
//
// Aborting the store's `AbortController` does NOT settle a parked
// `reader.read()`: `mockResponse` hands back a plain object, so there is no
// fetch plumbing tying the signal to the stream (a real fetch errors the body on
// abort). Without closing these explicitly, `parseSseStream` stays parked on the
// read forever and the pump outlives the test — `conversationRegistry.clear()`
// aborts the controller, which is not enough.
const openEmptyStreams = new Set<ReadableStreamDefaultController<Uint8Array>>();

// A stream that delivers no events and stays open, like a real idle session
// stream between turns (the server holds it and emits heartbeats). Never
// closing keeps it OPEN — `switchTo`/`ensureBoundSession` treat a stream that
// ended as no longer current and re-bind, so a mock that closed immediately
// would make every entry look dead and defeat background retention.
//
// Deliberately not `data: [DONE]`: in production that sentinel means a
// clean server-side close, which is terminal by design.
function emptyStream(): ReadableStream<Uint8Array> {
  let own: ReadableStreamDefaultController<Uint8Array> | null = null;
  return new ReadableStream({
    start(controller) {
      own = controller;
      openEmptyStreams.add(controller);
    },
    cancel() {
      // The consumer let go first, so this one needs no closing. Drop only its
      // own controller — the set holds every other live stream's too.
      if (own !== null) openEmptyStreams.delete(own);
    },
  });
}

/** Close every open `emptyStream` so parked readers settle. */
function closeOpenEmptyStreams(): void {
  for (const controller of openEmptyStreams) {
    try {
      controller.close();
    } catch {
      // Already closed or errored — nothing to do.
    }
  }
  openEmptyStreams.clear();
}

function mockResponse(
  body: unknown,
  init?: {
    ok?: boolean;
    status?: number;
    bodyStream?: ReadableStream<Uint8Array> | null;
    contentType?: string;
  },
): Response {
  return {
    ok: init?.ok ?? true,
    status: init?.status ?? 200,
    statusText: "OK",
    // Stream responses default to the SSE content type the pump's
    // non-SSE-answer guard expects; JSON handlers don't care.
    headers: new Headers({
      "content-type":
        init?.contentType ?? (init?.bodyStream ? "text/event-stream" : "application/json"),
    }),
    json: async () => body,
    text: async () => JSON.stringify(body),
    body: init?.bodyStream ?? null,
  } as unknown as Response;
}

function streamResponse(): Response {
  return mockResponse(null, { bodyStream: emptyStream() });
}

/** A byte stream the test pushes SSE frames into, then closes or errors. */
interface StreamSink {
  stream: ReadableStream<Uint8Array>;
  push: (frame: string) => void;
  close: () => void;
  error: (err?: unknown) => void;
}

function pushableStream(): StreamSink {
  let ctrl: ReadableStreamDefaultController<Uint8Array> | null = null;
  const enc = new TextEncoder();
  const stream = new ReadableStream<Uint8Array>({
    start(c) {
      ctrl = c;
    },
  });
  return {
    stream,
    push: (frame) => ctrl!.enqueue(enc.encode(frame)),
    close: () => ctrl!.close(),
    error: (err) => ctrl!.error(err ?? new Error("stream dropped")),
  };
}

/** Serialize one SSE frame. */
function sse(event: string, data: Record<string, unknown>): string {
  return `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;
}

let client: QueryClient;
const fetchMock = vi.fn();
let sessionSnapshots: Map<string, ConversationItem[]>;
let sessionItems: Map<string, ConversationItem[]>;
let sessionPendingElicitations: Map<string, Record<string, unknown>[]>;
let sessionPendingInputs: Map<
  string,
  { pending_id: string; content: unknown[]; created_by?: string }[]
>;
// Per-session cost-control switch the snapshot/PATCH handlers serve;
// absent key = unset (the wire field comes back null).
let sessionCostControlOverrides: Map<string, "on" | "off">;
let sessionSubagentRoutingOverrides: Map<string, "on" | "off">;
// Per-session labels the snapshot/PATCH handlers serve.
let sessionLabels: Map<string, Record<string, string>>;
// Per-session MCP startup map the GET snapshot handler serves; absent key =
// settled round (the server evicts its cache entry, so the wire field is null).
let sessionMcpStartup: Map<string, Record<string, McpServerStartup>>;
let sessionTerminalPending: Map<string, boolean>;
// Per-session A2UI `open_surfaces` the GET snapshot handler serves (wire shape);
// null as a server sends when its registry read fails.
let sessionOpenSurfaces: Map<string, Record<string, unknown>[] | null>;

/** Hold the next GET of `id`'s session snapshot until the returned release
 *  runs. The response is built when the request is made, so it reflects the
 *  server state at that moment. */
function holdNextSessionSnapshot(id: string): () => void {
  const route = fetchMock.getMockImplementation()!;
  let release!: () => void;
  const held = new Promise<void>((resolve) => {
    release = resolve;
  });
  let holdNext = true;
  const snapshotUrl = new RegExp(`^/v1/sessions/${id}(?:\\?.*)?$`);
  fetchMock.mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input.toString();
    if (holdNext && snapshotUrl.test(url) && (init?.method ?? "GET") === "GET") {
      holdNext = false;
      const response = route(input, init);
      await held;
      return response;
    }
    return route(input, init);
  });
  return release;
}

/** Default fetch router: dispatch by URL. Tests override per-call as needed. */
function defaultFetchHandler(input: RequestInfo | URL, init?: RequestInit): Response {
  const url = typeof input === "string" ? input : input.toString();
  // Path without the query string: getSessionSlim appends
  // ?include_items=false&include_liveness=false, which must not leak into
  // the matched session id below.
  const path = url.split("?")[0]!;
  if (url.match(/\/v1\/sessions\/[^/]+\/stream$/)) return streamResponse();
  const itemsMatch = url.match(/^\/v1\/sessions\/([^/]+)\/items(?:\?.*)?$/);
  if (itemsMatch) {
    const sessionId = itemsMatch[1]!;
    const parsedUrl = new URL(url, "http://test.local");
    const limit = Number(parsedUrl.searchParams.get("limit") ?? "100");
    const order = parsedUrl.searchParams.get("order") ?? "asc";
    const after = parsedUrl.searchParams.get("after");
    const before = parsedUrl.searchParams.get("before");
    const allItems = sessionItems.get(sessionId) ?? sessionSnapshots.get(sessionId) ?? [];
    // Faithful copy of the server's position-cursor query: position ==
    // chronological index. after/before are relative to the sort
    // direction; the page is `limit` items after sorting + filtering.
    const posOf = (id: string) => allItems.findIndex((item) => item.id === id);
    let pool = allItems.map((item, pos) => ({ item, pos }));
    if (after !== null) {
      const a = posOf(after);
      pool = pool.filter((p) => (order === "asc" ? p.pos > a : p.pos < a));
    }
    if (before !== null) {
      const b = posOf(before);
      pool = pool.filter((p) => (order === "asc" ? p.pos < b : p.pos > b));
    }
    pool.sort((x, y) => (order === "asc" ? x.pos - y.pos : y.pos - x.pos));
    const data = pool.slice(0, limit).map((p) => p.item);
    return mockResponse({
      object: "list",
      data,
      first_id: data[0]?.id ?? null,
      last_id: data.at(-1)?.id ?? null,
      has_more: pool.length > limit,
    });
  }
  if (url.match(/\/v1\/sessions\/[^/]+\/events$/)) {
    return mockResponse({ queued: true, item_id: "ci_mock" });
  }
  // URL-based elicitation resolve endpoint (the approve button's
  // target). Returns the {queued: false} ack the server sends.
  if (url.match(/\/v1\/sessions\/[^/]+\/elicitations\/[^/]+\/resolve$/)) {
    return mockResponse({ queued: false });
  }
  if (url === "/v1/runners") {
    return mockResponse({
      data: [
        {
          runner_id: "runner_ui_test",
          online: true,
          harnesses: ["openai-agents"],
        },
      ],
    });
  }
  // GET /v1/sessions/{id} — snapshot used by bindStream for items + agentId.
  const snapshotMatch = path.match(/^\/v1\/sessions\/([^/]+)$/);
  if (snapshotMatch && init?.method === "PATCH") {
    const sessionId = snapshotMatch[1]!;
    const body = init.body
      ? (JSON.parse(init.body as string) as {
          runner_id?: string;
          cost_control_mode_override?: "on" | "off" | null;
          subagent_routing_override?: "on" | "off" | null;
          collaboration_mode?: string;
          approval_mode?: string;
          permission_mode?: string;
        })
      : {};
    const labels = { ...(sessionLabels.get(sessionId) ?? {}) };
    // Echo a cost-switch write back like the real server does, so the
    // store's canonical refresh sees the persisted value.
    if ("cost_control_mode_override" in body) {
      if (body.cost_control_mode_override == null) {
        sessionCostControlOverrides.delete(sessionId);
      } else {
        sessionCostControlOverrides.set(sessionId, body.cost_control_mode_override);
      }
    }
    if ("subagent_routing_override" in body) {
      if (body.subagent_routing_override == null) {
        sessionSubagentRoutingOverrides.delete(sessionId);
      } else {
        sessionSubagentRoutingOverrides.set(sessionId, body.subagent_routing_override);
      }
    }
    if ("collaboration_mode" in body && typeof body.collaboration_mode === "string") {
      labels["omnigent.codex_native.collaboration_mode"] = body.collaboration_mode;
      sessionLabels.set(sessionId, labels);
    }
    if ("approval_mode" in body && typeof body.approval_mode === "string") {
      labels["omnigent.codex_native.approval_mode"] = body.approval_mode;
      sessionLabels.set(sessionId, labels);
    }
    if ("permission_mode" in body && typeof body.permission_mode === "string") {
      labels["omnigent.claude_native.permission_mode"] = body.permission_mode;
      sessionLabels.set(sessionId, labels);
    }
    return mockResponse({
      id: sessionId,
      agent_id: "agent_xyz",
      runner_id: body.runner_id ?? null,
      status: "idle",
      created_at: 0,
      items: sessionSnapshots.get(sessionId) ?? [],
      labels,
      cost_control_mode_override: sessionCostControlOverrides.get(sessionId) ?? null,
      subagent_routing_override: sessionSubagentRoutingOverrides.get(sessionId) ?? null,
    });
  }
  if (snapshotMatch && (init?.method ?? "GET") === "GET") {
    const sessionId = snapshotMatch[1]!;
    return mockResponse({
      id: sessionId,
      agent_id: "agent_xyz",
      status: "idle",
      created_at: 0,
      items: sessionSnapshots.get(sessionId) ?? [],
      labels: sessionLabels.get(sessionId) ?? {},
      pending_elicitations: sessionPendingElicitations.get(sessionId) ?? [],
      pending_inputs: sessionPendingInputs.get(sessionId) ?? [],
      cost_control_mode_override: sessionCostControlOverrides.get(sessionId) ?? null,
      subagent_routing_override: sessionSubagentRoutingOverrides.get(sessionId) ?? null,
      mcp_startup: sessionMcpStartup.get(sessionId) ?? null,
      terminal_pending: sessionTerminalPending.get(sessionId) ?? false,
      open_surfaces: sessionOpenSurfaces.has(sessionId) ? sessionOpenSurfaces.get(sessionId) : [],
    });
  }
  if (url === "/v1/sessions" && init?.method === "POST") {
    const parsed = init?.body
      ? (JSON.parse(init.body as string) as { agent_id: string })
      : { agent_id: "?" };
    return mockResponse({
      id: "conv_new",
      agent_id: parsed.agent_id,
      status: "idle",
      created_at: 0,
      items: [],
    });
  }
  throw new Error(`Unhandled fetch in test: ${init?.method ?? "GET"} ${url}`);
}

/** Minimal sidebar Conversation row with a given status. */
function conv(id: string, status: Conversation["status"]): Conversation {
  return {
    id,
    object: "conversation",
    title: null,
    created_at: 0,
    updated_at: 0,
    labels: {},
    permission_level: null,
    status,
  };
}

/** Seed the sidebar conversations infinite-query cache (default "" search variant). */
function seedConversationsCache(convs: Conversation[]): void {
  client.setQueryData<InfiniteData<ConversationsPage>>(["conversations", "", false], {
    pages: [
      {
        data: convs,
        first_id: convs[0]?.id ?? null,
        last_id: convs.at(-1)?.id ?? null,
        has_more: false,
      },
    ],
    pageParams: [undefined],
  });
}

/** Flatten the seeded conversations cache back to its rows. */
function readConversationRows(): Conversation[] {
  const data = client.getQueryData<InfiniteData<ConversationsPage>>(["conversations", "", false]);
  return data?.pages.flatMap((p) => p.data) ?? [];
}

/**
 * Deterministic origin-wide slot manager for tests (jsdom has no
 * `navigator.locks`). `capacity` total slots, of which `externallyHeld` model
 * other tabs' holds; the rest are grantable to this tab.
 */
interface FakeSlotManager extends StreamSlotManager {
  heldByTab: () => number;
  setCapacity: (n: number) => void;
  setExternallyHeld: (n: number) => void;
}
function makeFakeSlotManager(
  opts: { capacity?: number; externallyHeld?: number } = {},
): FakeSlotManager {
  let capacity = opts.capacity ?? 100;
  let externallyHeld = opts.externallyHeld ?? 0;
  let held = 0;
  return {
    tryAcquire: (): Promise<StreamSlot | null> => {
      if (externallyHeld + held >= capacity) return Promise.resolve(null);
      held += 1;
      let released = false;
      return Promise.resolve({
        release: () => {
          if (!released) {
            released = true;
            held -= 1;
          }
          return Promise.resolve();
        },
      });
    },
    heldByTab: () => held,
    setCapacity: (n) => {
      capacity = n;
    },
    setExternallyHeld: (n) => {
      externallyHeld = n;
    },
  };
}

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  sessionSnapshots = new Map();
  sessionItems = new Map();
  sessionPendingElicitations = new Map();
  sessionPendingInputs = new Map();
  sessionCostControlOverrides = new Map();
  sessionSubagentRoutingOverrides = new Map();
  sessionLabels = new Map();
  sessionMcpStartup = new Map();
  sessionTerminalPending = new Map();
  sessionOpenSurfaces = new Map();
  initChatStore(client);
  // Generous, deterministic slots for tests that aren't about the cap; the
  // dedicated stream-slot tests install their own small-capacity manager.
  setStreamSlotManagerForTest(makeFakeSlotManager());
  useChatStore.setState({
    conversationId: null,
    blocks: [],
    pendingUserMessages: [],
    settledShellInputs: [],
    settledCommandIds: [],
    queuedMessages: [],
    activeResponse: null,
    status: "idle",
    sessionStatus: "idle",
    isNativeTerminalSession: false,
    loadingConversation: false,
    conversationLoadError: null,
    costControlModeOverride: null,
    subagentRoutingOverride: null,
    codexPlanMode: false,
    abortController: null,
    streamBudgetExceeded: false,
    streamBudgetBannerDismissed: false,
    // Restore the real send action; a prior test may have stubbed it.
    send: realSend,
  });
  fetchMock.mockReset();
  fetchMock.mockImplementation(defaultFetchHandler);
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  useChatStore.getState().abortController?.abort();
  // Every live entry owns an open stream now (the default mock never closes),
  // so tear the registry down or its pumps outlive the test and leak into the
  // next one's fetch mock.
  conversationRegistry.clear();
  // Aborting is not enough on its own: the mocked Response has no fetch
  // plumbing, so nothing errors the body and `parseSseStream` stays parked on
  // `reader.read()`. Close the streams so those reads actually settle.
  closeOpenEmptyStreams();
  resetStreamSlotManager();
  resetLocalElicitationResolutionsForTests();
  // A 429 one test answered must not hold back the next one's retries.
  resetRateLimitWindowForTests();
  resetPendingInterruptsForTests();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  // Reset the stubbed viewer identity to the default (null) so a value set
  // in one test doesn't leak into the next.
  vi.mocked(getCurrentAuthorId).mockReturnValue(null);
});

/** Yield to the microtask queue so background pump kicks off. */
const tick = () =>
  new Promise<void>((resolve) => {
    setTimeout(resolve, 0);
  });

/** Seed the session snapshot returned by GET /v1/sessions/{id}. */
function seedSession(id: string, items: ConversationItem[] = []): void {
  sessionSnapshots.set(id, items);
  sessionItems.set(id, items);
}

function seedSessionSnapshot(id: string, items: ConversationItem[] = []): void {
  sessionSnapshots.set(id, items);
}

function seedSessionItems(id: string, items: ConversationItem[] = []): void {
  sessionItems.set(id, items);
}

function seedPendingElicitations(id: string, events: Record<string, unknown>[]): void {
  sessionPendingElicitations.set(id, events);
}

function seedOpenSurfaces(id: string, surfaces: Record<string, unknown>[] | null): void {
  sessionOpenSurfaces.set(id, surfaces);
}

function seedPendingInputs(
  id: string,
  inputs: { pending_id: string; content: unknown[]; created_by?: string; origin?: string }[],
): void {
  sessionPendingInputs.set(id, inputs);
}

const regionSignature = askUserQuestionSignature([
  { question: "Pick a region", options: [], multiSelect: false },
]);
const savedRegionDrafts = new Set<string>();

afterEach(() => {
  for (const elicitationId of savedRegionDrafts) clearAskUserQuestionDraft(elicitationId);
  savedRegionDrafts.clear();
});

function saveRegionDraft(elicitationId: string): void {
  savedRegionDrafts.add(elicitationId);
  saveAskUserQuestionDraft(elicitationId, regionSignature, {
    currentIndex: 0,
    selections: { "Pick a region": "" },
    customSelected: { "Pick a region": true },
    customInputs: { "Pick a region": "eu-west" },
  });
}

function elicitationBlock(id: string): ElicitationBlock {
  return {
    type: "elicitation",
    ctx: {
      agent: null,
      depth: 0,
      turn: 0,
      timestamp: 0,
      responseId: "resp_1",
      itemId: null,
    },
    elicitationId: id,
    message: "Approve?",
    phase: "tool_call",
    policyName: "test_policy",
    contentPreview: "",
    requestedSchema: {},
    status: "pending",
    response: null,
  };
}

export {
  assistantMessage,
  client,
  closeOpenEmptyStreams,
  conv,
  defaultFetchHandler,
  elicitationBlock,
  emptyStream,
  fetchMock,
  holdNextSessionSnapshot,
  makeFakeSlotManager,
  mockResponse,
  nativeToolItem,
  openEmptyStreams,
  pushableStream,
  readConversationRows,
  regionSignature,
  saveRegionDraft,
  seedConversationsCache,
  seedOpenSurfaces,
  seedPendingElicitations,
  seedPendingInputs,
  seedSession,
  seedSessionItems,
  seedSessionSnapshot,
  sessionCostControlOverrides,
  sessionLabels,
  sessionMcpStartup,
  sessionPendingInputs,
  sessionSnapshots,
  sessionSubagentRoutingOverrides,
  sessionTerminalPending,
  sse,
  tick,
  userMessage,
  type StreamSink,
};
