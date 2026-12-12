import { runInNewContext } from "node:vm";

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { SpaceInitContext } from "./spaceProtocol";
import { SPACE_CONNECT_MESSAGE_TYPE, SPACE_LIMITS, parseFrameMessage } from "./spaceProtocol";
import { buildOmnigentSdkBootstrapScript } from "./omnigentSdkRuntimeSource";
import type {
  OmnigentActionReceipt,
  OmnigentClient,
  OmnigentSdk,
  OmnigentWatchSnapshot,
} from "./omnigentSdkTypes";

interface PortMessage {
  data: unknown;
}

/** In-memory stand-in for one MessagePort; delivery is asynchronous like the real one. */
class FakePort {
  peer: FakePort | null = null;
  onmessage: ((event: PortMessage) => void) | null = null;
  readonly posted: unknown[] = [];
  closed = false;
  /** Makes the next `failSends` sends throw synchronously, as a real port does for uncloneable data. */
  sendError: Error | null = null;
  failSends = 0;

  postMessage(data: unknown): void {
    if (this.failSends > 0 && this.sendError) {
      this.failSends -= 1;
      throw this.sendError;
    }
    this.posted.push(data);
    const target = this.peer;
    void Promise.resolve().then(() => {
      if (target && !target.closed) {
        target.onmessage?.({ data });
      }
    });
  }

  close(): void {
    this.closed = true;
  }
}

function createPortPair(): [FakePort, FakePort] {
  const host = new FakePort();
  const frame = new FakePort();
  host.peer = frame;
  frame.peer = host;
  return [host, frame];
}

interface WindowMessage {
  source: unknown;
  data: unknown;
  ports: FakePort[];
}

interface FakeFrameWindow {
  parent: { postMessage: (data: unknown) => void; parent?: unknown };
  addEventListener: (type: string, listener: (event: WindowMessage) => void) => void;
  removeEventListener: (type: string, listener: (event: WindowMessage) => void) => void;
  omnigent?: OmnigentSdk;
}

const FRAME_ID = "omnigent-space-test";
const NONCE = "nonce-123";

const CONTEXT: SpaceInitContext = {
  protocol: 1,
  app: { id: "app-1", name: "Team board" },
  revisionId: "rev-1",
  viewer: { id: "1001", displayName: "viewer@example.com" },
  capabilities: ["data.read", "data.write"],
  permissions: { writeData: true, publish: false },
  colorScheme: "dark",
};

/**
 * Runs the exact bootstrap script the host injects, against a stand-in frame window. The
 * frame's real globals (a cross-origin sandbox) do not exist in jsdom, so the test supplies
 * the window the script talks to and plays the host's side of the handshake.
 */
function loadRuntime(
  dom: {
    document?: Document;
    MutationObserver?: typeof MutationObserver;
    globals?: Record<string, unknown>;
    /** The frame's timer, for a test that needs to see what the runtime throws from one. */
    setTimeout?: typeof setTimeout;
    /** The frame's random source for jitter; 0.5 leaves every delay at its base. */
    random?: () => number;
  } = {},
) {
  // Listeners by event type: messages reach the host's handler, errors reach the report listeners.
  const listeners = new Map<string, Set<(event: WindowMessage) => void>>();
  const parentPosted: unknown[] = [];
  const parent: FakeFrameWindow["parent"] = { postMessage: (data) => parentPosted.push(data) };
  parent.parent = parent;
  const frameWindow: FakeFrameWindow = {
    ...dom.globals,
    parent,
    addEventListener: (type, listener) => {
      const set = listeners.get(type) ?? new Set<(event: WindowMessage) => void>();
      set.add(listener);
      listeners.set(type, set);
    },
    removeEventListener: (type, listener) => listeners.get(type)?.delete(listener),
  };
  const script = buildOmnigentSdkBootstrapScript({ frameId: FRAME_ID, nonce: NONCE });
  // The SDK ships as source text injected into the frame; evaluate that text, not a re-import.
  runInNewContext(script, {
    window: frameWindow,
    document: dom.document ?? { visibilityState: "visible" },
    MutationObserver: dom.MutationObserver,
    Object,
    Date,
    Promise,
    Error,
    Map,
    Set,
    Uint8Array,
    AbortController,
    crypto,
    TextEncoder,
    setTimeout: dom.setTimeout ?? setTimeout,
    clearTimeout,
    Math: Object.create(Math, { random: { value: dom.random ?? (() => 0.5) } }),
  });
  const sdk = frameWindow.omnigent;
  if (!sdk) {
    throw new Error("The runtime did not install window.omnigent");
  }
  const dispatch = (type: string, event: unknown) =>
    listeners.get(type)?.forEach((listener) => listener(event as WindowMessage));
  const deliver = (event: WindowMessage) => dispatch("message", event);
  const connectHost = (context: SpaceInitContext = CONTEXT) => {
    const [hostPort, framePort] = createPortPair();
    deliver({
      source: parent,
      data: { type: SPACE_CONNECT_MESSAGE_TYPE, frameId: FRAME_ID, nonce: NONCE },
      ports: [framePort],
    });
    // A copy per connect: the runtime updates the scheme it was given, and tests must not share it.
    hostPort.postMessage({ v: 1, kind: "init", context: structuredClone(context) });
    return hostPort;
  };
  return { sdk, frameWindow, parent, parentPosted, deliver, dispatch, connectHost };
}

type Runtime = ReturnType<typeof loadRuntime>;

// Uploaded apps call the SDK from untyped JavaScript; Reflect.apply calls it the same way.
const callUntyped = (method: (...args: never[]) => unknown, target: unknown, args: unknown[]) =>
  Reflect.apply(method, target, args);

async function connected(runtime: Runtime, context?: SpaceInitContext) {
  const hostPort = runtime.connectHost(context);
  const client = await runtime.sdk.connect();
  return { hostPort, client };
}

function requestsOn(hostPort: FakePort, frameSentBefore: number): unknown[] {
  // The frame's messages arrive in the frame port's log, reachable through the pair.
  return hostPort.peer ? hostPort.peer.posted.slice(frameSentBefore) : [];
}

function respond(hostPort: FakePort, response: Record<string, unknown>): void {
  hostPort.postMessage({ v: 1, kind: "response", ...response });
}

function progressRequestsOn(port: FakePort): unknown[] {
  return (port.peer?.posted ?? []).filter(
    (message) =>
      typeof message === "object" &&
      message !== null &&
      "method" in message &&
      message.method === "agent.v1.progress",
  );
}

// The ID of the latest frame request with this method, for a test that sends other frames after it.
function requestIdOf(port: FakePort, method: string): string {
  const sent = port.peer?.posted ?? [];
  for (let index = sent.length - 1; index >= 0; index -= 1) {
    const message = sent[index];
    if (
      typeof message === "object" &&
      message !== null &&
      "method" in message &&
      message.method === method &&
      "id" in message &&
      typeof message.id === "string"
    ) {
      return message.id;
    }
  }
  throw new Error(`The frame has not sent ${method}`);
}

/** The newest request of a method that is still open: neither answered by the host nor cancelled by the frame. */
function outstandingRequestId(port: FakePort, method: string): string | undefined {
  const settled = new Set<unknown>([
    ...port.posted.map((message) => (message as { id?: unknown }).id),
    ...(port.peer?.posted ?? [])
      .filter((message) => (message as { kind?: string }).kind === "cancel")
      .map((message) => (message as { id?: unknown }).id),
  ]);
  const open = (port.peer?.posted ?? []).filter(
    (message) => methodOf(message) === method && !settled.has((message as { id?: unknown }).id),
  );
  return (open.at(-1) as { id?: string } | undefined)?.id;
}

function lastFrameMessage(hostPort: FakePort): unknown {
  const sent = hostPort.peer?.posted ?? [];
  return sent[sent.length - 1];
}

function lastRequestId(hostPort: FakePort): string {
  const last = lastFrameMessage(hostPort);
  if (typeof last !== "object" || last === null || !("id" in last) || typeof last.id !== "string") {
    throw new Error("The frame has not sent a request");
  }
  return last.id;
}

interface ChangeAnswer {
  cursor: string;
  changed: string[];
  resync: boolean;
  more: boolean;
}
const RESYNC_ANSWER: ChangeAnswer = {
  cursor: "c1.app-1.0.0.0",
  changed: [],
  resync: true,
  more: false,
};

function methodOf(message: unknown): unknown {
  return typeof message === "object" && message !== null && "method" in message
    ? message.method
    : undefined;
}

function requestsWithMethod(hostPort: FakePort, method: string): Record<string, unknown>[] {
  return (hostPort.peer?.posted ?? []).filter(
    (message): message is Record<string, unknown> => methodOf(message) === method,
  );
}

/** The refusals a host or server gives for a change check it does not support. */
function refusalOf(refusal: "unsupported" | "invalid-argument" | "unavailable") {
  if (refusal === "unsupported") {
    return { code: "UNSUPPORTED", message: "No change feed." };
  }
  if (refusal === "unavailable") {
    return { code: "UNAVAILABLE", message: "Temporarily unavailable." };
  }
  return { code: "INVALID_ARGUMENT", message: "Unknown method." };
}

/** Answers the change check a watch's first read waits for; "unsupported" plays a host without the feed. */
async function answerChangeCheck(
  hostPort: FakePort,
  answer: ChangeAnswer | "unsupported" | "invalid-argument" | "unavailable" = RESYNC_ANSWER,
) {
  if (
    lastFrameMessage(hostPort) === undefined ||
    methodOf(lastFrameMessage(hostPort)) !== "data.v1.changes"
  ) {
    throw new Error("The frame has not sent a change check");
  }
  const id = lastRequestId(hostPort);
  respond(
    hostPort,
    typeof answer === "string"
      ? { id, ok: false, error: refusalOf(answer) }
      : { id, ok: true, result: answer },
  );
  await vi.advanceTimersByTimeAsync(0);
}

/** Lets the feed run `count` periodic checks, `stepMs` apart, answering each with no change. */
async function answerPeriodicChecks(
  hostPort: FakePort,
  count: number,
  stepMs = 30_000,
): Promise<void> {
  if (count === 0) {
    return;
  }
  await vi.advanceTimersByTimeAsync(stepMs);
  await answerChangeCheck(hostPort, { ...RESYNC_ANSWER, resync: false, changed: [] });
  return answerPeriodicChecks(hostPort, count - 1, stepMs);
}

/** Advances `stepMs` at a time until `done` holds, for at most `maxSteps` steps. */
async function advanceUntil(done: () => boolean, stepMs: number, maxSteps: number): Promise<void> {
  if (done() || maxSteps === 0) {
    return;
  }
  await vi.advanceTimersByTimeAsync(stepMs);
  return advanceUntil(done, stepMs, maxSteps - 1);
}

/** Runs `step` once per tick, `stepMs` apart, for `count` ticks, letting each tick's work settle first. */
async function tick(count: number, stepMs: number, step: () => void): Promise<void> {
  if (count === 0) {
    return;
  }
  await vi.advanceTimersByTimeAsync(stepMs);
  step();
  return tick(count - 1, stepMs, step);
}

/** Answers the newest request of a method; a request already answered is left alone. */
function answerLatest(
  hostPort: FakePort,
  method: string,
  outcome: { ok: true; result: unknown } | { ok: false; error: { code: string; message: string } },
): void {
  const latest = requestsWithMethod(hostPort, method).at(-1);
  if (latest) {
    respond(hostPort, { id: latest.id, ...outcome });
  }
}

/** Advances in 1 s ticks: the feed answers no change, and every list read fails as UNAVAILABLE. */
async function failReadsWhileFeedIsHealthy(hostPort: FakePort, ticks: number): Promise<void> {
  if (ticks === 0) {
    return;
  }
  await vi.advanceTimersByTimeAsync(1_000);
  answerLatest(hostPort, "data.v1.changes", {
    ok: true,
    result: { ...RESYNC_ANSWER, resync: false, changed: [] },
  });
  answerLatest(hostPort, "data.v1.list", {
    ok: false,
    error: { code: "UNAVAILABLE", message: "down" },
  });
  await vi.advanceTimersByTimeAsync(0);
  return failReadsWhileFeedIsHealthy(hostPort, ticks - 1);
}

/** Advances in 1 s ticks: every change check fails, and every list read answers with an empty page. */
async function succeedReadsWhileChecksFail(hostPort: FakePort, ticks: number): Promise<void> {
  if (ticks === 0) {
    return;
  }
  await vi.advanceTimersByTimeAsync(1_000);
  answerLatest(hostPort, "data.v1.changes", {
    ok: false,
    error: { code: "UNAVAILABLE", message: "down" },
  });
  answerLatest(hostPort, "data.v1.list", { ok: true, result: { items: [], nextCursor: null } });
  await vi.advanceTimersByTimeAsync(0);
  return succeedReadsWhileChecksFail(hostPort, ticks - 1);
}

/** Advances in 1 s ticks: every list read fails, and each tick brings a change or a resync. */
async function failReadsWhileChangesArrive(hostPort: FakePort, ticks: number): Promise<void> {
  if (ticks === 0) {
    return;
  }
  await vi.advanceTimersByTimeAsync(1_000);
  const notice =
    ticks % 2 === 0
      ? { ...RESYNC_ANSWER, resync: false, changed: ["cards"] }
      : { ...RESYNC_ANSWER, resync: true, changed: [] };
  answerLatest(hostPort, "data.v1.changes", { ok: true, result: notice });
  answerLatest(hostPort, "data.v1.list", {
    ok: false,
    error: { code: "UNAVAILABLE", message: "down" },
  });
  await vi.advanceTimersByTimeAsync(0);
  return failReadsWhileChangesArrive(hostPort, ticks - 1);
}

/** Answers every list read the frame has sent so far with an empty page. */
async function answerListReads(hostPort: FakePort) {
  for (const request of requestsWithMethod(hostPort, "data.v1.list")) {
    respond(hostPort, { id: request.id, ok: true, result: { items: [], nextCursor: null } });
  }
  await vi.advanceTimersByTimeAsync(0);
}

// The injected SDK source is evaluated and fed host messages; each case asserts what it computes.
describe("omnigent SDK runtime", () => {
  it("removes WebRTC, which the frame's CSP does not cover, before the space's script runs", () => {
    const FakePeerConnection = function FakePeerConnection() {};
    const { frameWindow } = loadRuntime({
      globals: {
        RTCPeerConnection: FakePeerConnection,
        webkitRTCPeerConnection: FakePeerConnection,
      },
    });
    const globals = frameWindow as unknown as Record<string, unknown>;

    expect(globals.RTCPeerConnection).toBeUndefined();
    expect(globals.webkitRTCPeerConnection).toBeUndefined();
    // The space cannot put it back.
    expect(Reflect.set(globals, "RTCPeerConnection", FakePeerConnection)).toBe(false);
    expect(globals.RTCPeerConnection).toBeUndefined();
  });

  describe("connect", () => {
    it("greets the host and resolves with the context from a trusted connect", async () => {
      const runtime = loadRuntime();
      expect(runtime.parentPosted).toEqual([
        { type: "omnigentSpace:hello", frameId: FRAME_ID, nonce: NONCE },
      ]);

      const { client } = await connected(runtime);

      expect(client.context).toEqual({
        app: { id: "app-1", name: "Team board" },
        revisionId: "rev-1",
        viewer: { id: "1001", displayName: "viewer@example.com" },
        // Changing shared records includes one's own.
        permissions: { writeData: true, writeOwnData: true, publish: false },
        preview: false,
      });
      expect(client.capabilities).toEqual(["data.read", "data.write"]);
      expect(client.ui.colorScheme).toBe("dark");
      expect("create" in client.sessions).toBe(false);
      expect(Object.isFrozen(client.context)).toBe(true);
    });

    describe("with fake timers", () => {
      beforeEach(() => {
        vi.useFakeTimers();
      });
      afterEach(() => {
        vi.useRealTimers();
      });

      it.each([
        { label: "a wrong nonce", source: "parent", nonce: "other" },
        { label: "an untrusted source", source: "stranger", nonce: NONCE },
      ])("ignores a connect with $label and times out UNAVAILABLE", async ({ source, nonce }) => {
        const runtime = loadRuntime();
        const [, framePort] = createPortPair();
        runtime.deliver({
          source: source === "parent" ? runtime.parent : {},
          data: { type: SPACE_CONNECT_MESSAGE_TYPE, frameId: FRAME_ID, nonce },
          ports: [framePort],
        });
        const result = runtime.sdk.connect({ timeoutMs: 500 });
        await Promise.all([
          expect(result).rejects.toMatchObject({ name: "OmnigentError", code: "UNAVAILABLE" }),
          vi.advanceTimersByTimeAsync(500),
        ]);
        expect(framePort.onmessage).toBeNull();
      });
    });
  });

  describe("calls", () => {
    it("rejects a call whose capability is not granted with UNSUPPORTED and sends nothing", async () => {
      const runtime = loadRuntime();
      const { hostPort, client } = await connected(runtime, {
        ...CONTEXT,
        capabilities: ["data.read"],
      });
      const sentBefore = hostPort.peer?.posted.length ?? 0;

      await expect(client.data.collection("cards").create({ title: "x" })).rejects.toMatchObject({
        code: "UNSUPPORTED",
      });
      expect(requestsOn(hostPort, sentBefore)).toEqual([]);
    });

    it("sends navigation calls with omitted options that the host accepts", async () => {
      const runtime = loadRuntime();
      const { hostPort, client } = await connected(runtime, { ...CONTEXT, capabilities: [] });
      // What the host receives is a structured clone, which keeps undefined properties; each
      // call must still pass the host's own parser.
      const accepted = () => parseFrameMessage(structuredClone(lastFrameMessage(hostPort)));
      void client.navigation.newSession({ prompt: "hi" }).catch(() => undefined);
      expect(accepted()).toMatchObject({ ok: true });
      void client.navigation.openSession("s1").catch(() => undefined);
      expect(accepted()).toMatchObject({ ok: true });
      void client.navigation
        .newAutomation({ name: "Daily", prompt: "Check it", schedule: "FREQ=DAILY" })
        .catch(() => undefined);
      expect(accepted()).toMatchObject({ ok: true });
      expect(lastFrameMessage(hostPort)).not.toHaveProperty("params.display");
      void client.navigation.openUrl("https://example.com/docs").catch(() => undefined);
      expect(accepted()).toMatchObject({ ok: true });
      expect(lastFrameMessage(hostPort)).toMatchObject({
        method: "navigation.v1.openUrl",
        params: { url: "https://example.com/docs" },
      });
    });

    it("sends navigation calls without any granted capability and resolves with the host result", async () => {
      const runtime = loadRuntime();
      const { hostPort, client } = await connected(runtime, { ...CONTEXT, capabilities: [] });

      const opened = client.navigation.newSession({ prompt: "Summarize the card" });
      expect(lastFrameMessage(hostPort)).toMatchObject({
        kind: "request",
        method: "navigation.v1.newSession",
        params: { prompt: "Summarize the card" },
      });
      respond(hostPort, { id: lastRequestId(hostPort), ok: true, result: { opened: true } });
      await expect(opened).resolves.toEqual({ opened: true });

      const session = client.navigation.openSession("s1");
      expect(lastFrameMessage(hostPort)).toMatchObject({
        method: "navigation.v1.openSession",
        params: { sessionId: "s1" },
      });
      respond(hostPort, {
        id: lastRequestId(hostPort),
        ok: false,
        error: { code: "PERMISSION_DENIED", message: "no click" },
      });
      await expect(session).rejects.toMatchObject({ code: "PERMISSION_DENIED", retryable: false });

      const panel = client.navigation.newSession({ prompt: "Refresh", display: "panel" });
      expect(lastFrameMessage(hostPort)).toMatchObject({
        params: { prompt: "Refresh", display: "panel" },
      });
      respond(hostPort, { id: lastRequestId(hostPort), ok: true, result: { opened: true } });
      await expect(panel).resolves.toEqual({ opened: true });

      const besideBoard = client.navigation.openSession("s2", { display: "panel" });
      expect(lastFrameMessage(hostPort)).toMatchObject({
        params: { sessionId: "s2", display: "panel" },
      });
      respond(hostPort, { id: lastRequestId(hostPort), ok: true, result: { opened: true } });
      await expect(besideBoard).resolves.toEqual({ opened: true });

      const action = client.agent.request("run_card", { cardId: "c1" });
      expect(lastFrameMessage(hostPort)).toMatchObject({
        method: "agent.v1.request",
        params: { action: "run_card", params: { cardId: "c1" }, operationId: expect.any(String) },
      });
      respond(hostPort, {
        id: lastRequestId(hostPort),
        ok: true,
        result: { actionId: "a1", delivery: "sent" },
      });
      const receipt = await action;
      expect(receipt).toMatchObject({ actionId: "a1", id: "a1", delivery: "sent" });
      expect(typeof receipt.watch).toBe("function");

      const automation = client.navigation.newAutomation({
        name: "Daily",
        prompt: "Refresh",
        schedule: "FREQ=DAILY",
      });
      expect(lastFrameMessage(hostPort)).toMatchObject({
        method: "navigation.v1.newAutomation",
        params: { name: "Daily", prompt: "Refresh", schedule: "FREQ=DAILY" },
      });
      respond(hostPort, { id: lastRequestId(hostPort), ok: true, result: { opened: true } });
      await expect(automation).resolves.toEqual({ opened: true });
    });

    it("sends the idempotency key as the operation ID and resolves with the host result", async () => {
      const runtime = loadRuntime();
      const { hostPort, client } = await connected(runtime);
      const document = {
        id: "c1",
        value: { title: "x" },
        version: "v1",
        createdAt: "2026-01-01T00:00:00Z",
        updatedAt: "2026-01-01T00:00:00Z",
        createdBy: "1001",
        updatedBy: "1001",
      };

      const result = client.data
        .collection("cards")
        .create({ title: "x" }, { idempotencyKey: "add-card-1" });
      expect(lastFrameMessage(hostPort)).toEqual({
        v: 1,
        kind: "request",
        id: expect.any(String),
        method: "data.v1.create",
        params: { collection: "cards", value: { title: "x" }, operationId: "add-card-1" },
        deadlineMs: 15_000,
      });
      respond(hostPort, { id: lastRequestId(hostPort), ok: true, result: document });

      await expect(result).resolves.toEqual(document);
    });

    it("refuses an idempotency key the host would refuse", async () => {
      const runtime = loadRuntime();
      const { client } = await connected(runtime);
      await Promise.all(
        ["_starts-with-punctuation", "has space", ""].map((key) =>
          expect(
            client.data.collection("cards").create({ title: "x" }, { idempotencyKey: key }),
          ).rejects.toMatchObject({ code: "INVALID_ARGUMENT" }),
        ),
      );
    });

    it("preserves an error code the SDK does not know", async () => {
      const runtime = loadRuntime();
      const { hostPort, client } = await connected(runtime);

      const result = client.data.collection("cards").get("c1");
      respond(hostPort, {
        id: lastRequestId(hostPort),
        ok: false,
        error: { code: "FUTURE_CODE", message: "Stored record failed validation" },
      });

      await expect(result).rejects.toMatchObject({
        code: "FUTURE_CODE",
        message: "Stored record failed validation",
        retryable: false,
      });
    });

    it("exposes the server's request ID on the error, apart from its message", async () => {
      const runtime = loadRuntime();
      const { hostPort, client } = await connected(runtime);

      const result = client.data.collection("cards").get("c1");
      respond(hostPort, {
        id: lastRequestId(hostPort),
        ok: false,
        error: { code: "NOT_FOUND", message: "No such card", requestId: "req-1" },
      });

      await expect(result).rejects.toMatchObject({
        code: "NOT_FOUND",
        message: "No such card",
        requestId: "req-1",
      });
    });

    it("says a change whose outcome is unknown may have been applied, and keeps its key for a retry", async () => {
      const runtime = loadRuntime();
      const { hostPort, client } = await connected(runtime);

      const result = client.data
        .collection("cards")
        .create({ title: "x" }, { idempotencyKey: "add-1" });
      respond(hostPort, {
        id: lastRequestId(hostPort),
        ok: false,
        error: {
          code: "UNAVAILABLE",
          message: "Omnigent could not reach the server.",
          mayHaveApplied: true,
        },
      });

      await expect(result).rejects.toMatchObject({
        code: "UNAVAILABLE",
        retryable: false,
        operationId: "add-1",
        message:
          "Omnigent could not reach the server. The change may still have been applied; retry with the same idempotency key.",
      });

      // Retrying with the failed call's key sends that key, and the original result comes back.
      const retry = client.data
        .collection("cards")
        .create({ title: "x" }, { idempotencyKey: "add-1" });
      expect(lastFrameMessage(hostPort)).toMatchObject({ params: { operationId: "add-1" } });
      respond(hostPort, {
        id: lastRequestId(hostPort),
        ok: true,
        result: { id: "c1", value: { title: "x" }, version: "v1" },
      });
      await expect(retry).resolves.toMatchObject({ id: "c1" });
    });

    it("does not add that note to a refused change", async () => {
      const runtime = loadRuntime();
      const { hostPort, client } = await connected(runtime);

      const result = client.data.collection("cards").create({ title: "x" });
      respond(hostPort, {
        id: lastRequestId(hostPort),
        ok: false,
        error: { code: "PERMISSION_DENIED", message: "Read-only now." },
      });

      await expect(result).rejects.toMatchObject({ message: "Read-only now." });
    });

    it("cancels and rejects CANCELLED when the caller aborts", async () => {
      const runtime = loadRuntime();
      const { hostPort, client } = await connected(runtime);
      const controller = new AbortController();

      const result = client.data.collection("cards").get("c1", { signal: controller.signal });
      const requestId = lastRequestId(hostPort);
      controller.abort();

      await expect(result).rejects.toMatchObject({ code: "CANCELLED" });
      expect(lastFrameMessage(hostPort)).toEqual({ v: 1, kind: "cancel", id: requestId });
    });

    describe("with fake timers", () => {
      beforeEach(() => {
        vi.useFakeTimers();
      });
      afterEach(() => {
        vi.useRealTimers();
      });

      it("times out a mutation with DEADLINE_EXCEEDED, cancels it, and keeps its operation ID for a retry", async () => {
        const runtime = loadRuntime();
        const { hostPort, client } = await connected(runtime);

        const result = client.data
          .collection("cards")
          .replace(
            "c1",
            { title: "y" },
            { ifVersion: "v1", idempotencyKey: "edit-1", timeoutMs: 1_000 },
          );
        const requestId = lastRequestId(hostPort);
        await Promise.all([
          expect(result).rejects.toMatchObject({
            code: "DEADLINE_EXCEEDED",
            operationId: "edit-1",
            retryable: false,
          }),
          vi.advanceTimersByTimeAsync(1_000),
        ]);
        expect(lastFrameMessage(hostPort)).toEqual({ v: 1, kind: "cancel", id: requestId });
      });
    });
  });

  describe("input integrity", () => {
    it.each([
      { label: "NaN", value: { order: Number.NaN } },
      { label: "Infinity", value: { order: Number.POSITIVE_INFINITY } },
      { label: "undefined", value: { owner: undefined } },
      { label: "a Date", value: { due: new Date(0) } },
    ])(
      "rejects a document containing $label with INVALID_ARGUMENT before sending",
      async ({ value }) => {
        const runtime = loadRuntime();
        const { hostPort, client } = await connected(runtime);
        const cards = client.data.collection("cards");
        const sentBefore = hostPort.peer?.posted.length ?? 0;

        await expect(callUntyped(cards.create, cards, [value])).rejects.toMatchObject({
          code: "INVALID_ARGUMENT",
        });
        await expect(
          callUntyped(cards.replace, cards, ["c1", value, { ifVersion: "v1" }]),
        ).rejects.toMatchObject({
          code: "INVALID_ARGUMENT",
        });
        expect(requestsOn(hostPort, sentBefore)).toEqual([]);
      },
    );

    it.each([
      {
        label: "an uncloneable value",
        error: new DOMException("Could not clone", "DataCloneError"),
        code: "INVALID_ARGUMENT",
      },
      { label: "a closed port", error: new Error("Port is closed"), code: "UNAVAILABLE" },
    ])("reports a send that throws for $label as $code", async ({ error, code }) => {
      const runtime = loadRuntime();
      const { hostPort, client } = await connected(runtime);
      const framePort = hostPort.peer;
      if (!framePort) {
        throw new Error("The frame port is not connected");
      }
      framePort.sendError = error;
      framePort.failSends = 1;

      await expect(client.data.collection("cards").get("c1")).rejects.toMatchObject({
        name: "OmnigentError",
        code,
      });
    });

    it("forwards a cursor and a version longer than an identifier unchanged", async () => {
      const runtime = loadRuntime();
      const { hostPort, client } = await connected(runtime);
      const cards = client.data.collection("cards");
      const cursor = "c".repeat(SPACE_LIMITS.maxIdentifierLength * 3);
      const ifVersion = "v".repeat(SPACE_LIMITS.maxIdentifierLength * 3);

      // Both calls are cancelled and awaited, so none outlives the test.
      const controller = new AbortController();
      const listed = cards.list({ cursor }, { signal: controller.signal });
      expect(lastFrameMessage(hostPort)).toMatchObject({
        method: "data.v1.list",
        params: { cursor },
      });
      const replaced = cards.replace(
        "c1",
        { title: "x" },
        { ifVersion, signal: controller.signal },
      );
      expect(lastFrameMessage(hostPort)).toMatchObject({
        method: "data.v1.replace",
        params: { ifVersion },
      });
      controller.abort();
      await expect(listed).rejects.toMatchObject({ code: "CANCELLED" });
      await expect(replaced).rejects.toMatchObject({ code: "CANCELLED" });
    });

    it.each([
      { label: "no page", page: undefined },
      { label: "an empty page", page: {} },
      { label: "an undefined cursor", page: { cursor: undefined } },
      { label: "a null cursor", page: { cursor: null } },
    ])("loads the first page when list gets $label", async ({ page }) => {
      const runtime = loadRuntime();
      const { hostPort, client } = await connected(runtime);
      const cards = client.data.collection("cards");

      // The call is cancelled and awaited, so it does not outlive the test.
      const controller = new AbortController();
      const listed = cards.list(page, { signal: controller.signal });
      const sent = lastFrameMessage(hostPort) as {
        method?: unknown;
        params?: Record<string, unknown>;
      };
      expect(sent.method).toBe("data.v1.list");
      expect(sent.params).toMatchObject({ collection: "cards" });
      expect(Object.hasOwn(sent.params ?? {}, "cursor")).toBe(false);
      controller.abort();
      await expect(listed).rejects.toMatchObject({ code: "CANCELLED" });
    });

    it.each([
      { label: "an empty string", cursor: "" },
      { label: "a number", cursor: 7 },
      { label: "a cursor longer than 4096 characters", cursor: "c".repeat(4097) },
    ])("rejects $label as the cursor before sending", async ({ cursor }) => {
      const runtime = loadRuntime();
      const { hostPort, client } = await connected(runtime);
      const cards = client.data.collection("cards");
      const sentBefore = hostPort.peer?.posted.length ?? 0;

      // The invalid value does not typecheck; uploaded apps call the SDK untyped anyway.
      await expect(callUntyped(cards.list, cards, [{ cursor }])).rejects.toMatchObject({
        code: "INVALID_ARGUMENT",
        message: "cursor must be a non-empty string of at most 4096 characters",
      });
      expect(requestsOn(hostPort, sentBefore)).toEqual([]);
    });

    describe("with fake timers", () => {
      beforeEach(() => {
        vi.useFakeTimers();
      });
      afterEach(() => {
        vi.useRealTimers();
      });

      it("releases the slot and deadline of each send that throws", async () => {
        const runtime = loadRuntime();
        const { hostPort, client } = await connected(runtime);
        const framePort = hostPort.peer;
        if (!framePort) {
          throw new Error("The frame port is not connected");
        }
        const cards = client.data.collection("cards");
        framePort.sendError = new Error("Port is closed");
        framePort.failSends = SPACE_LIMITS.maxInFlightRequests;

        for (let attempt = 0; attempt < SPACE_LIMITS.maxInFlightRequests; attempt += 1) {
          // Each failed send must settle before the next call, so the calls run one at a time.
          // oxlint-disable-next-line no-await-in-loop
          await expect(cards.get("c1", { timeoutMs: 1_000 })).rejects.toMatchObject({
            code: "UNAVAILABLE",
          });
        }
        const sentAfterFailures = framePort.posted.length;
        await vi.advanceTimersByTimeAsync(5_000);
        expect(framePort.posted).toHaveLength(sentAfterFailures);

        void cards.get("c2");
        expect(lastFrameMessage(hostPort)).toMatchObject({
          kind: "request",
          method: "data.v1.get",
          params: { id: "c2" },
        });
      });
    });
  });

  describe("host push", () => {
    let client: OmnigentClient;
    let hostPort: FakePort;
    const snapshots: OmnigentWatchSnapshot[] = [];
    // The frame reads host messages asynchronously, so each one settles before the test goes on.
    const pushEvent = async (event: Record<string, unknown>) => {
      hostPort.postMessage({ v: 1, kind: "event", ...event });
      await vi.advanceTimersByTimeAsync(0);
    };
    const listsOf = (collection: string) =>
      requestsWithMethod(hostPort, "data.v1.list").filter(
        (request) => (request.params as { collection: string }).collection === collection,
      );
    const answerLatestList = (items: unknown[]) => {
      const request = listsOf("cards").at(-1);
      if (!request) throw new Error("no list request");
      respond(hostPort, { id: request.id, ok: true, result: { items, nextCursor: null } });
    };

    beforeEach(async () => {
      snapshots.length = 0;
      answeredLists.clear();
      vi.useFakeTimers();
      const runtime = loadRuntime();
      ({ client, hostPort } = await connected(runtime));
    });
    afterEach(() => {
      vi.useRealTimers();
    });

    it("stops periodic change checks while push is live, and reads a watch once when it starts", async () => {
      await pushEvent({ event: "space.push", live: true });
      client.data.collection("cards").watch((snapshot) => snapshots.push(snapshot));

      expect(requestsWithMethod(hostPort, "data.v1.changes")).toHaveLength(0);
      expect(listsOf("cards")).toHaveLength(1);
      await vi.advanceTimersByTimeAsync(120_000);
      expect(requestsWithMethod(hostPort, "data.v1.changes")).toHaveLength(0);
    });

    const answerEveryList = (items: unknown[]) => {
      for (const request of requestsWithMethod(hostPort, "data.v1.list")) {
        if (answeredLists.has(request.id)) continue;
        answeredLists.add(request.id);
        respond(hostPort, { id: request.id, ok: true, result: { items, nextCursor: null } });
      }
    };
    const answeredLists = new Set<unknown>();
    const snapshotOf = (collections: Record<string, { id: string; version: string }[]>) =>
      pushEvent({ event: "space.snapshot", collections });

    it("sends no change checks and no reads for a five-watch page whose snapshot matches, under live push", async () => {
      await pushEvent({ event: "space.push", live: true });
      const names = ["cards", "notes", "tasks", "people", "events"];
      for (const name of names) {
        client.data.collection(name).watch(() => undefined);
      }
      answerEveryList([{ id: "a", value: {}, version: "1" }]);
      await vi.advanceTimersByTimeAsync(0);
      await snapshotOf(
        Object.fromEntries(names.map((name) => [name, [{ id: "a", version: "1" }]])),
      );
      const readsBefore = requestsWithMethod(hostPort, "data.v1.list").length;

      // Thirty-one minutes is past the fallback's five-minute safety read, so a read here would show.
      for (let minute = 0; minute < 31; minute += 1) {
        // oxlint-disable-next-line no-await-in-loop -- each minute passes on the fake clock in turn
        await vi.advanceTimersByTimeAsync(60_000);
      }
      expect(requestsWithMethod(hostPort, "data.v1.changes")).toHaveLength(0);
      expect(requestsWithMethod(hostPort, "data.v1.list")).toHaveLength(readsBefore);
    });

    it("re-reads only the watch whose snapshot differs, and keeps showing its records while it waits", async () => {
      await pushEvent({ event: "space.push", live: true });
      const cardsSeen: OmnigentWatchSnapshot[] = [];
      client.data.collection("cards").watch((snapshot) => cardsSeen.push(snapshot));
      client.data.collection("notes").watch(() => undefined);
      answerEveryList([{ id: "a", value: {}, version: "1" }]);
      await vi.advanceTimersByTimeAsync(0);
      const cardsReads = listsOf("cards").length;
      const notesReads = listsOf("notes").length;

      await snapshotOf({
        cards: [{ id: "a", version: "2" }],
        notes: [{ id: "a", version: "1" }],
      });

      expect(listsOf("cards")).toHaveLength(cardsReads + 1);
      expect(listsOf("notes")).toHaveLength(notesReads);
      expect(cardsSeen.at(-1)?.items.map((item) => item.version)).toEqual(["1"]);
    });

    it("recovers a change whose notice was lost during a disconnect through the reconnect snapshot", async () => {
      await pushEvent({ event: "space.push", live: true });
      const seen: OmnigentWatchSnapshot[] = [];
      client.data.collection("cards").watch((snapshot) => seen.push(snapshot));
      answerEveryList([{ id: "a", value: { title: "old" }, version: "1" }]);
      await vi.advanceTimersByTimeAsync(0);
      // The socket drops; the server changes a record meanwhile and the change notice never arrives.
      await pushEvent({ event: "space.push", live: false });
      await pushEvent({ event: "space.push", live: true });
      const readsBefore = listsOf("cards").length;

      await snapshotOf({ cards: [{ id: "a", version: "2" }] });
      expect(listsOf("cards")).toHaveLength(readsBefore + 1);
      answerLatestList([{ id: "a", value: { title: "new" }, version: "2" }]);
      await vi.advanceTimersByTimeAsync(0);
      expect(seen.at(-1)?.items).toEqual([expect.objectContaining({ id: "a", version: "2" })]);
    });

    it("restores the five-minute safety read once push goes down", async () => {
      await pushEvent({ event: "space.push", live: true });
      client.data.collection("cards").watch(() => undefined);
      answerEveryList([{ id: "a", value: {}, version: "1" }]);
      await vi.advanceTimersByTimeAsync(0);
      const reads = listsOf("cards").length;

      await pushEvent({ event: "space.push", live: false });
      // Five minutes plus the jitter the safety interval allows.
      await vi.advanceTimersByTimeAsync(331_000);
      expect(listsOf("cards").length).toBeGreaterThan(reads);
    });

    it("reads a watch created after push takes over from a page that started hidden", async () => {
      await pushEvent({ event: "ui.visibility", hidden: true });
      client.data.collection("cards").watch(() => undefined);
      // Push goes live without a snapshot, as when the frame joins a channel that is already live.
      await pushEvent({ event: "space.push", live: true });
      await pushEvent({ event: "ui.visibility", hidden: false });
      await vi.advanceTimersByTimeAsync(0);
      expect(listsOf("cards")).toHaveLength(1);

      const cards: OmnigentWatchSnapshot[] = [];
      client.data.collection("notes").watch((snapshot) => cards.push(snapshot));
      answerEveryList([{ id: "n1", value: {}, version: "1" }]);
      await vi.advanceTimersByTimeAsync(0);
      expect(cards.at(-1)?.status).toBe("live");
      expect(cards.at(-1)?.items.map((item) => item.id)).toEqual(["n1"]);
    });

    it("suppresses an unsupported feed's interval reads while push is live, and restores them when push ends", async () => {
      client.data.collection("cards").watch(() => undefined);
      await answerChangeCheck(hostPort, "unsupported");
      // The first read is still in flight when push goes live; its answer must not arm another read.
      await pushEvent({ event: "space.push", live: true });
      answerEveryList([{ id: "a", value: {}, version: "1" }]);
      await snapshotOf({ cards: [{ id: "a", version: "1" }] });
      // The snapshot marks the first read dirty, so the read it leads to is answered too.
      answerEveryList([{ id: "a", value: {}, version: "1" }]);
      await vi.advanceTimersByTimeAsync(0);
      answerEveryList([{ id: "a", value: {}, version: "1" }]);
      await vi.advanceTimersByTimeAsync(0);
      const readsWhileLive = listsOf("cards").length;

      // Hiding and showing the page under live push reads nothing the stream already covers.
      await pushEvent({ event: "ui.visibility", hidden: true });
      await pushEvent({ event: "ui.visibility", hidden: false });
      expect(listsOf("cards")).toHaveLength(readsWhileLive);

      await vi.advanceTimersByTimeAsync(10_000);
      expect(listsOf("cards")).toHaveLength(readsWhileLive);

      await pushEvent({ event: "space.push", live: false });
      await vi.advanceTimersByTimeAsync(10_000);
      expect(listsOf("cards").length).toBeGreaterThan(readsWhileLive);
    });

    it("re-reads after a deletion notice that arrives while a read is in flight", async () => {
      await pushEvent({ event: "space.push", live: true });
      client.data.collection("cards").watch((snapshot) => snapshots.push(snapshot));
      answerEveryList([]);
      await vi.advanceTimersByTimeAsync(0);

      // A create notice starts a read, which is still in flight when the record is deleted.
      await pushEvent({
        event: "space.changes",
        changed: ["cards"],
        resync: false,
        entries: { cards: [{ id: "a", version: "1", deleted: false }] },
      });
      const inFlight = listsOf("cards").length;
      await pushEvent({
        event: "space.changes",
        changed: ["cards"],
        resync: false,
        entries: { cards: [{ id: "a", version: "1", deleted: true }] },
      });
      expect(listsOf("cards")).toHaveLength(inFlight);

      // The stale read lands with the record; the deletion must still be read back.
      answerEveryList([{ id: "a", value: {}, version: "1" }]);
      await vi.advanceTimersByTimeAsync(0);
      answerEveryList([]);
      await vi.advanceTimersByTimeAsync(0);
      expect(snapshots.at(-1)?.items).toEqual([]);
    });

    it("keeps a failed read's retry backoff when push goes down before it runs", async () => {
      await pushEvent({ event: "space.push", live: true });
      client.data.collection("cards").watch(() => undefined);
      answerEveryList([{ id: "a", value: {}, version: "1" }]);
      await vi.advanceTimersByTimeAsync(0);
      await snapshotOf({ cards: [{ id: "a", version: "1" }] });
      // The last successful read is now older than the five-minute safety interval.
      await vi.advanceTimersByTimeAsync(6 * 60_000);

      // A pushed change makes the watch read, and that read fails: its retry waits out the backoff.
      await pushEvent({
        event: "space.changes",
        changed: ["cards"],
        resync: false,
        entries: { cards: [{ id: "a", version: "2", deleted: false }] },
      });
      const failing = listsOf("cards").at(-1);
      respond(hostPort, {
        id: failing?.id,
        ok: false,
        error: { code: "UNAVAILABLE", message: "down" },
      });
      await vi.advanceTimersByTimeAsync(0);
      const readsAfterFailure = listsOf("cards").length;

      await pushEvent({ event: "space.push", live: false });
      await vi.advanceTimersByTimeAsync(3_000);
      expect(listsOf("cards")).toHaveLength(readsAfterFailure);

      await vi.advanceTimersByTimeAsync(3_000);
      expect(listsOf("cards")).toHaveLength(readsAfterFailure + 1);
      answerEveryList([{ id: "a", value: { title: "back" }, version: "2" }]);
      await vi.advanceTimersByTimeAsync(0);
    });

    it("returns to periodic checks when push goes down", async () => {
      await pushEvent({ event: "space.push", live: true });
      client.data.collection("cards").watch(() => undefined);
      await pushEvent({ event: "space.push", live: false });

      expect(requestsWithMethod(hostPort, "data.v1.changes")).toHaveLength(1);
    });

    it("reads a watch only when a pushed entry differs from the record it holds", async () => {
      await pushEvent({ event: "space.push", live: true });
      client.data.collection("cards").watch((snapshot) => snapshots.push(snapshot));
      answerLatestList([{ id: "a", value: {}, version: "1" }]);
      await vi.advanceTimersByTimeAsync(0);
      const reads = listsOf("cards").length;

      await pushEvent({
        event: "space.changes",
        changed: ["cards"],
        resync: false,
        entries: { cards: [{ id: "a", version: "1", deleted: false }] },
      });
      expect(listsOf("cards")).toHaveLength(reads);

      await pushEvent({
        event: "space.changes",
        changed: ["cards"],
        resync: false,
        entries: { cards: [{ id: "a", version: "2", deleted: false }] },
      });
      expect(listsOf("cards")).toHaveLength(reads + 1);

      await pushEvent({
        event: "space.changes",
        changed: ["cards"],
        resync: false,
        entries: { cards: [{ id: "never-held", version: "1", deleted: true }] },
      });
      expect(listsOf("cards")).toHaveLength(reads + 1);
    });

    it("compares a snapshot only over the prefix each watch's own limit covers", async () => {
      await pushEvent({ event: "space.push", live: true });
      const small = [] as number[];
      client.data.collection("cards").watch(() => undefined, { limit: 10 });
      client.data.collection("cards").watch(() => undefined, { limit: 50 });
      const records = Array.from({ length: 30 }, (_, index) => ({
        id: `r${index}`,
        value: {},
        version: "1",
      }));
      for (const request of requestsWithMethod(hostPort, "data.v1.list")) {
        const limit = (request.params as { limit: number }).limit;
        small.push(limit);
        respond(hostPort, {
          id: request.id,
          ok: true,
          result: { items: records.slice(0, limit), nextCursor: null },
        });
      }
      await vi.advanceTimersByTimeAsync(0);
      const readsBefore = requestsWithMethod(hostPort, "data.v1.list").length;

      await snapshotOf({
        cards: records.map((record) => ({ id: record.id, version: record.version })),
      });
      expect(requestsWithMethod(hostPort, "data.v1.list")).toHaveLength(readsBefore);
    });
    const lastRequest = (method: string) => {
      const sent = requestsWithMethod(hostPort, method);
      const request = sent.at(-1);
      if (!request) throw new Error(`no ${method} request`);
      return request;
    };
    const answerLast = (method: string, response: Record<string, unknown>) =>
      respond(hostPort, { id: lastRequest(method).id, ...response });

    it("queues a replace on a pending create and sends it with the created record's ID and version", async () => {
      await pushEvent({ event: "space.push", live: true });
      client.data.collection("cards").watch((snapshot) => snapshots.push(snapshot));
      answerLatestList([{ id: "a", value: {}, version: "1" }]);
      await vi.advanceTimersByTimeAsync(0);

      const created = client.data.collection("cards").create({ title: "New" });
      const pendingId = snapshots.at(-1)?.pending?.[0]?.id ?? "";
      const replaced = client.data
        .collection("cards")
        .replace(pendingId, { title: "Edited" }, { ifVersion: "pending" });
      const outcomes = Promise.allSettled([created, replaced]);
      expect(requestsWithMethod(hostPort, "data.v1.replace")).toHaveLength(0);

      answerLast("data.v1.create", {
        ok: true,
        result: { id: "card-9", version: "1", value: { title: "New" } },
      });
      await vi.advanceTimersByTimeAsync(0);
      expect(requestsWithMethod(hostPort, "data.v1.replace")).toHaveLength(1);
      expect(lastRequest("data.v1.replace").params).toMatchObject({
        id: "card-9",
        ifVersion: "1",
        value: { title: "Edited" },
      });

      answerLast("data.v1.replace", {
        ok: true,
        result: { id: "card-9", version: "2", value: { title: "Edited" } },
      });
      await outcomes;
      await vi.advanceTimersByTimeAsync(0);
      expect(snapshots.at(-1)?.items.map((item) => [item.id, item.version])).toEqual([
        ["a", "1"],
        ["card-9", "2"],
      ]);
    });

    it("queues a delete behind a replace on the same pending create, one write at a time", async () => {
      await pushEvent({ event: "space.push", live: true });
      client.data.collection("cards").watch((snapshot) => snapshots.push(snapshot));
      answerLatestList([{ id: "a", value: {}, version: "1" }]);
      await vi.advanceTimersByTimeAsync(0);

      const created = client.data.collection("cards").create({ title: "New" });
      const pendingId = snapshots.at(-1)?.pending?.[0]?.id ?? "";
      const replaced = client.data
        .collection("cards")
        .replace(pendingId, { title: "Edited" }, { ifVersion: "pending" });
      const deleted = client.data.collection("cards").delete(pendingId, { ifVersion: "pending" });
      const outcomes = Promise.allSettled([created, replaced, deleted]);

      answerLast("data.v1.create", { ok: true, result: { id: "card-9", version: "1", value: {} } });
      await vi.advanceTimersByTimeAsync(0);
      expect(requestsWithMethod(hostPort, "data.v1.delete")).toHaveLength(0);

      answerLast("data.v1.replace", {
        ok: true,
        result: { id: "card-9", version: "2", value: {} },
      });
      await vi.advanceTimersByTimeAsync(0);
      expect(lastRequest("data.v1.delete").params).toMatchObject({ id: "card-9", ifVersion: "2" });

      answerLast("data.v1.delete", { ok: true, result: { id: "card-9", version: "2" } });
      await outcomes;
      await vi.advanceTimersByTimeAsync(0);
      expect(snapshots.at(-1)?.items.map((item) => item.id)).toEqual(["a"]);
    });

    it("fails queued writes with the create's error, sends none, and rolls them back", async () => {
      await pushEvent({ event: "space.push", live: true });
      client.data.collection("cards").watch((snapshot) => snapshots.push(snapshot));
      answerLatestList([{ id: "a", value: {}, version: "1" }]);
      await vi.advanceTimersByTimeAsync(0);

      const created = client.data.collection("cards").create({ title: "New" });
      const pendingId = snapshots.at(-1)?.pending?.[0]?.id ?? "";
      const replaced = client.data
        .collection("cards")
        .replace(pendingId, { title: "Edited" }, { ifVersion: "pending" });
      const outcomes = Promise.allSettled([created, replaced]);

      answerLast("data.v1.create", { ok: false, error: { code: "CONFLICT", message: "taken" } });
      const settled = await outcomes;
      expect(settled.map((result) => result.status)).toEqual(["rejected", "rejected"]);
      expect(requestsWithMethod(hostPort, "data.v1.replace")).toHaveLength(0);
      expect(snapshots.at(-1)?.items.map((item) => item.id)).toEqual(["a"]);
    });

    it("shows a write at once and settles it with the server's record", async () => {
      await pushEvent({ event: "space.push", live: true });
      client.data.collection("cards").watch((snapshot) => snapshots.push(snapshot));
      answerLatestList([{ id: "a", value: { title: "A" }, version: "1" }]);
      await vi.advanceTimersByTimeAsync(0);

      const write = client.data.collection("cards").create({ title: "New" });
      // The pending create is listed apart from the settled records, so a typed listener never sees it in items.
      const current = snapshots.at(-1);
      expect(current?.items.map((item) => item.value)).toEqual([{ title: "A" }]);
      expect(current?.pending).toEqual([
        { id: expect.stringMatching(/^pending-/), value: { title: "New" } },
      ]);

      respond(hostPort, {
        id: lastRequestId(hostPort),
        ok: true,
        result: { id: "card-9", version: "1", value: { title: "New" } },
      });
      await write;
      await vi.advanceTimersByTimeAsync(0);
      const settled = snapshots.at(-1);
      expect(settled?.items.map((item) => item.id)).toEqual(["a", "card-9"]);
      expect(settled?.pending).toEqual([]);
    });

    it("queues a replace on a pending create and sends it with the created record's ID and version", async () => {
      await pushEvent({ event: "space.push", live: true });
      client.data.collection("cards").watch((snapshot) => snapshots.push(snapshot));
      answerLatestList([{ id: "a", value: {}, version: "1" }]);
      await vi.advanceTimersByTimeAsync(0);

      const created = client.data.collection("cards").create({ title: "New" });
      const pendingId = snapshots.at(-1)?.pending?.[0]?.id ?? "";
      const replaced = client.data
        .collection("cards")
        .replace(pendingId, { title: "Edited" }, { ifVersion: "pending" });
      const outcomes = Promise.allSettled([created, replaced]);
      expect(requestsWithMethod(hostPort, "data.v1.replace")).toHaveLength(0);

      answerLast("data.v1.create", {
        ok: true,
        result: { id: "card-9", version: "1", value: { title: "New" } },
      });
      await vi.advanceTimersByTimeAsync(0);
      expect(requestsWithMethod(hostPort, "data.v1.replace")).toHaveLength(1);
      expect(lastRequest("data.v1.replace").params).toMatchObject({
        id: "card-9",
        ifVersion: "1",
        value: { title: "Edited" },
      });

      answerLast("data.v1.replace", {
        ok: true,
        result: { id: "card-9", version: "2", value: { title: "Edited" } },
      });
      await outcomes;
      await vi.advanceTimersByTimeAsync(0);
      expect(snapshots.at(-1)?.items.map((item) => [item.id, item.version])).toEqual([
        ["a", "1"],
        ["card-9", "2"],
      ]);
    });

    it("queues a delete behind a replace on the same pending create, one write at a time", async () => {
      await pushEvent({ event: "space.push", live: true });
      client.data.collection("cards").watch((snapshot) => snapshots.push(snapshot));
      answerLatestList([{ id: "a", value: {}, version: "1" }]);
      await vi.advanceTimersByTimeAsync(0);

      const created = client.data.collection("cards").create({ title: "New" });
      const pendingId = snapshots.at(-1)?.pending?.[0]?.id ?? "";
      const replaced = client.data
        .collection("cards")
        .replace(pendingId, { title: "Edited" }, { ifVersion: "pending" });
      const deleted = client.data.collection("cards").delete(pendingId, { ifVersion: "pending" });
      const outcomes = Promise.allSettled([created, replaced, deleted]);

      answerLast("data.v1.create", { ok: true, result: { id: "card-9", version: "1", value: {} } });
      await vi.advanceTimersByTimeAsync(0);
      expect(requestsWithMethod(hostPort, "data.v1.delete")).toHaveLength(0);

      answerLast("data.v1.replace", {
        ok: true,
        result: { id: "card-9", version: "2", value: {} },
      });
      await vi.advanceTimersByTimeAsync(0);
      expect(lastRequest("data.v1.delete").params).toMatchObject({ id: "card-9", ifVersion: "2" });

      answerLast("data.v1.delete", { ok: true, result: { id: "card-9", version: "2" } });
      await outcomes;
      await vi.advanceTimersByTimeAsync(0);
      expect(snapshots.at(-1)?.items.map((item) => item.id)).toEqual(["a"]);
    });

    it("fails queued writes with the create's error, sends none, and rolls them back", async () => {
      await pushEvent({ event: "space.push", live: true });
      client.data.collection("cards").watch((snapshot) => snapshots.push(snapshot));
      answerLatestList([{ id: "a", value: {}, version: "1" }]);
      await vi.advanceTimersByTimeAsync(0);

      const created = client.data.collection("cards").create({ title: "New" });
      const pendingId = snapshots.at(-1)?.pending?.[0]?.id ?? "";
      const replaced = client.data
        .collection("cards")
        .replace(pendingId, { title: "Edited" }, { ifVersion: "pending" });
      const outcomes = Promise.allSettled([created, replaced]);

      answerLast("data.v1.create", { ok: false, error: { code: "CONFLICT", message: "taken" } });
      const settled = await outcomes;
      expect(settled.map((result) => result.status)).toEqual(["rejected", "rejected"]);
      expect(requestsWithMethod(hostPort, "data.v1.replace")).toHaveLength(0);
      expect(snapshots.at(-1)?.items.map((item) => item.id)).toEqual(["a"]);
    });

    it("lets a listener queue a write on a pending create before the create answers", async () => {
      await pushEvent({ event: "space.push", live: true });
      let queued: Promise<unknown> | null = null;
      let queuing = false;
      client.data.collection("cards").watch((snapshot) => {
        const pending = snapshot.pending?.find((item) => item.id.startsWith("pending-"));
        // Set before the call: the queued write re-enters this listener while the create is pending.
        if (pending && !queuing) {
          queuing = true;
          queued = client.data
            .collection("cards")
            .replace(pending.id, { title: "Edited" }, { ifVersion: "pending" });
        }
      });
      answerLatestList([]);
      await vi.advanceTimersByTimeAsync(0);
      const created = client.data.collection("cards").create({ title: "New" });
      const outcomes = Promise.allSettled([created, queued ?? Promise.resolve()]);

      answerLast("data.v1.create", {
        ok: true,
        result: { id: "card-9", version: "1", value: { title: "New" } },
      });
      await vi.advanceTimersByTimeAsync(0);
      expect(lastRequest("data.v1.replace").params).toMatchObject({ id: "card-9", ifVersion: "1" });
      answerLast("data.v1.replace", {
        ok: true,
        result: { id: "card-9", version: "2", value: { title: "Edited" } },
      });
      const settled = await outcomes;
      expect(settled.map((result) => result.status)).toEqual(["fulfilled", "fulfilled"]);
    });

    it("keeps a settled record's version and metadata while a replace is pending", async () => {
      await pushEvent({ event: "space.push", live: true });
      client.data.collection("cards").watch((snapshot) => snapshots.push(snapshot));
      answerLatestList([
        {
          id: "a",
          value: { title: "A" },
          version: "3",
          createdAt: "t0",
          updatedAt: "t1",
          createdBy: "u",
          updatedBy: "u",
        },
      ]);
      await vi.advanceTimersByTimeAsync(0);

      const write = client.data
        .collection("cards")
        .replace("a", { title: "B" }, { ifVersion: "3" });
      const shown = snapshots.at(-1)?.items[0];
      expect(shown).toMatchObject({
        id: "a",
        value: { title: "B" },
        version: "3",
        createdAt: "t0",
      });

      respond(hostPort, {
        id: lastRequestId(hostPort),
        ok: true,
        result: {
          id: "a",
          version: "4",
          value: { title: "B" },
          createdAt: "t0",
          updatedAt: "t2",
          createdBy: "u",
          updatedBy: "u",
        },
      });
      await write;
      await vi.advanceTimersByTimeAsync(0);
      expect(snapshots.at(-1)?.items[0]?.version).toBe("4");
    });

    it("keeps a queued delete removed at every step, from the create's answer to the replace's", async () => {
      await pushEvent({ event: "space.push", live: true });
      client.data.collection("cards").watch((snapshot) => snapshots.push(snapshot));
      answerLatestList([{ id: "a", value: {}, version: "1" }]);
      await vi.advanceTimersByTimeAsync(0);

      const created = client.data.collection("cards").create({ title: "New" });
      const pendingId = snapshots.at(-1)?.pending?.[0]?.id ?? "";
      const replaced = client.data
        .collection("cards")
        .replace(pendingId, { title: "Edited" }, { ifVersion: "pending" });
      const deleted = client.data.collection("cards").delete(pendingId, { ifVersion: "pending" });
      const outcomes = Promise.allSettled([created, replaced, deleted]);
      const ids = () => snapshots.at(-1)?.items.map((item) => item.id);
      expect(ids()).toEqual(["a"]);

      answerLast("data.v1.create", { ok: true, result: { id: "card-9", version: "1", value: {} } });
      await vi.advanceTimersByTimeAsync(0);
      expect(ids()).toEqual(["a"]);

      answerLast("data.v1.replace", {
        ok: true,
        result: { id: "card-9", version: "2", value: {} },
      });
      await vi.advanceTimersByTimeAsync(0);
      expect(ids()).toEqual(["a"]);
      answerLast("data.v1.delete", { ok: true, result: { id: "card-9", version: "2" } });
      await outcomes;
      await vi.advanceTimersByTimeAsync(0);
      expect(ids()).toEqual(["a"]);
    });

    it("answers the caller before a watch shows the settled record", async () => {
      await pushEvent({ event: "space.push", live: true });
      client.data.collection("cards").watch((snapshot) => snapshots.push(snapshot));
      answerLatestList([]);
      await vi.advanceTimersByTimeAsync(0);

      const write = client.data.collection("cards").create({ title: "New" });
      let watchedBeforeAnswer: boolean | null = null;
      write.then(() => {
        watchedBeforeAnswer = (snapshots.at(-1)?.items ?? []).some((item) => item.id === "card-9");
      });
      answerLast("data.v1.create", { ok: true, result: { id: "card-9", version: "1", value: {} } });
      await write;
      expect(watchedBeforeAnswer).toBe(false);

      await vi.advanceTimersByTimeAsync(0);
      expect(snapshots.at(-1)?.items.map((item) => item.id)).toEqual(["card-9"]);
    });

    it("never shows a pending create in items, so a typed listener reading each version is safe", async () => {
      await pushEvent({ event: "space.push", live: true });
      const seen: OmnigentWatchSnapshot[] = [];
      client.data.collection("cards").watch((snapshot) => {
        // Reads each settled record's version as the typed API promises; a pending create would fail here.
        snapshot.items.forEach((item) => item.version.slice(0, 8));
        seen.push(snapshot);
      });
      answerLatestList([{ id: "a", value: {}, version: "1" }]);
      await vi.advanceTimersByTimeAsync(0);

      const write = client.data.collection("cards").create({ title: "New" });
      expect(seen.at(-1)?.items.map((item) => item.id)).toEqual(["a"]);
      expect(seen.at(-1)?.pending).toHaveLength(1);
      answerLast("data.v1.create", { ok: true, result: { id: "card-9", version: "1", value: {} } });
      await write;
      await vi.advanceTimersByTimeAsync(0);
      expect(seen.at(-1)?.pending).toEqual([]);
    });

    it("updates a pending create's value when a queued replace follows it, and removes it on a queued delete", async () => {
      await pushEvent({ event: "space.push", live: true });
      client.data.collection("cards").watch((snapshot) => snapshots.push(snapshot));
      answerLatestList([{ id: "a", value: {}, version: "1" }]);
      await vi.advanceTimersByTimeAsync(0);

      const created = client.data.collection("cards").create({ title: "New" });
      const pendingId = snapshots.at(-1)?.pending?.[0]?.id ?? "";
      const replaced = client.data
        .collection("cards")
        .replace(pendingId, { title: "Edited" }, { ifVersion: "pending" });
      expect(snapshots.at(-1)?.pending).toEqual([{ id: pendingId, value: { title: "Edited" } }]);
      expect(snapshots.at(-1)?.items.map((item) => item.id)).toEqual(["a"]);
      const outcomes = Promise.allSettled([created, replaced]);

      answerLast("data.v1.create", {
        ok: true,
        result: { id: "card-9", version: "1", value: { title: "Edited" } },
      });
      await vi.advanceTimersByTimeAsync(0);
      answerLast("data.v1.replace", {
        ok: true,
        result: { id: "card-9", version: "2", value: { title: "Edited" } },
      });
      await outcomes;
      await vi.advanceTimersByTimeAsync(0);
      expect(snapshots.at(-1)?.pending).toEqual([]);
      expect(snapshots.at(-1)?.items.map((item) => [item.id, item.version])).toEqual([
        ["a", "1"],
        ["card-9", "2"],
      ]);
    });

    it("drops a failed create from pending and re-reads its collection", async () => {
      await pushEvent({ event: "space.push", live: true });
      client.data.collection("cards").watch((snapshot) => snapshots.push(snapshot));
      answerLatestList([{ id: "a", value: {}, version: "1" }]);
      await vi.advanceTimersByTimeAsync(0);
      const reads = listsOf("cards").length;

      const write = client.data.collection("cards").create({ title: "New" });
      expect(snapshots.at(-1)?.pending).toHaveLength(1);
      const outcome = write.then(
        () => "ok",
        (error: unknown) => error,
      );
      answerLast("data.v1.create", { ok: false, error: { code: "CONFLICT", message: "taken" } });
      await outcome;

      expect(snapshots.at(-1)?.pending).toEqual([]);
      expect(listsOf("cards")).toHaveLength(reads + 1);
    });

    it("keeps a newer read whichever arrives first, the write's answer or the read that follows it", async () => {
      await pushEvent({ event: "space.push", live: true });
      client.data.collection("cards").watch((snapshot) => snapshots.push(snapshot));
      answerLatestList([{ id: "a", value: {}, version: "1" }]);
      await vi.advanceTimersByTimeAsync(0);
      // Replies are delivered as microtasks, so flushing them sends the refresh without firing the settlement timer.
      const flush = async () => {
        for (let turn = 0; turn < 10; turn += 1) {
          // oxlint-disable-next-line no-await-in-loop -- each microtask turn runs in order
          await Promise.resolve();
        }
      };

      // The read after the answer arrives before the settlement: a newer peer version must survive it.
      const first = client.data
        .collection("cards")
        .replace("a", { title: "B" }, { ifVersion: "1" });
      answerLast("data.v1.replace", {
        ok: true,
        result: { id: "a", version: "2", value: { title: "B" } },
      });
      await flush();
      answerLatestList([{ id: "a", value: { title: "peer" }, version: "3" }]);
      await first;
      await vi.advanceTimersByTimeAsync(0);
      expect(snapshots.at(-1)?.items.map((item) => [item.id, item.version])).toEqual([["a", "3"]]);

      // The settlement comes first; the read that follows it replaces the settled record with the newer version.
      const second = client.data
        .collection("cards")
        .replace("a", { title: "C" }, { ifVersion: "3" });
      answerLast("data.v1.replace", {
        ok: true,
        result: { id: "a", version: "4", value: { title: "C" } },
      });
      await second;
      await vi.advanceTimersByTimeAsync(0);
      expect(snapshots.at(-1)?.items.map((item) => [item.id, item.version])).toEqual([["a", "4"]]);
      await flush();
      answerLatestList([{ id: "a", value: { title: "peer2" }, version: "5" }]);
      await vi.advanceTimersByTimeAsync(0);
      expect(snapshots.at(-1)?.items.map((item) => [item.id, item.version])).toEqual([["a", "5"]]);
    });

    it("keeps a full first page at its limit when a create settles into it", async () => {
      await pushEvent({ event: "space.push", live: true });
      client.data.collection("cards").watch((snapshot) => snapshots.push(snapshot), { limit: 1 });
      answerLatestList([{ id: "a", value: {}, version: "1" }]);
      await vi.advanceTimersByTimeAsync(0);

      const created = client.data.collection("cards").create({ title: "New" });
      answerLast("data.v1.create", { ok: true, result: { id: "card-9", version: "1", value: {} } });
      await created;
      await vi.advanceTimersByTimeAsync(0);
      expect(snapshots.at(-1)?.items.map((item) => item.id)).toEqual(["a"]);
      expect(snapshots.at(-1)?.pending).toEqual([]);
    });

    it("rolls a failed write back and re-reads its collection", async () => {
      await pushEvent({ event: "space.push", live: true });
      client.data.collection("cards").watch((snapshot) => snapshots.push(snapshot));
      answerLatestList([{ id: "a", value: { title: "A" }, version: "1" }]);
      await vi.advanceTimersByTimeAsync(0);
      const reads = listsOf("cards").length;

      const write = client.data.collection("cards").delete("a", { ifVersion: "1" });
      expect(snapshots.at(-1)?.items).toEqual([]);
      respond(hostPort, {
        id: lastRequestId(hostPort),
        ok: false,
        error: { code: "CONFLICT", message: "changed" },
      });
      await expect(write).rejects.toThrow();

      expect(snapshots.at(-1)?.items.map((item) => item.id)).toEqual(["a"]);
      expect(listsOf("cards").length).toBe(reads + 1);
    });
    it("keeps every watch of a collection on the same pending state when a listener queues writes", async () => {
      await pushEvent({ event: "space.push", live: true });
      const first: OmnigentWatchSnapshot[] = [];
      const second: OmnigentWatchSnapshot[] = [];
      let queued = false;
      client.data.collection("cards").watch((snapshot) => {
        first.push(snapshot);
        const pending = snapshot.pending?.[0];
        // The listener queues a replace and a delete on the pending create while the create is unanswered.
        if (pending && !queued) {
          queued = true;
          void client.data
            .collection("cards")
            .replace(pending.id, { title: "Edited" }, { ifVersion: "pending" })
            .catch(() => undefined);
          void client.data
            .collection("cards")
            .delete(pending.id, { ifVersion: "pending" })
            .catch(() => undefined);
        }
      });
      client.data.collection("cards").watch((snapshot) => second.push(snapshot));
      answerEveryList([]);
      await vi.advanceTimersByTimeAsync(0);

      void client.data
        .collection("cards")
        .create({ title: "New" })
        .catch(() => undefined);
      await vi.advanceTimersByTimeAsync(0);
      expect(second.at(-1)?.pending).toEqual(first.at(-1)?.pending);
      expect(second.at(-1)?.items).toEqual(first.at(-1)?.items);
    });
    it("keeps a settled create that a read sent before its answer does not reflect", async () => {
      await pushEvent({ event: "space.push", live: true });
      client.data.collection("cards").watch((snapshot) => snapshots.push(snapshot));
      answerEveryList([]);
      await vi.advanceTimersByTimeAsync(0);

      const first = client.data.collection("cards").create({ title: "one" });
      answerLast("data.v1.create", { ok: true, result: { id: "card-1", version: "1", value: {} } });
      await first;
      await vi.advanceTimersByTimeAsync(0);
      // The read this create's answer started is still in flight when the second create answers.
      const staleRead = listsOf("cards").at(-1);
      const second = client.data.collection("cards").create({ title: "two" });
      answerLast("data.v1.create", { ok: true, result: { id: "card-2", version: "1", value: {} } });
      await second;
      await vi.advanceTimersByTimeAsync(0);
      expect(snapshots.at(-1)?.items.map((item) => item.id)).toEqual(["card-1", "card-2"]);

      // The earlier read lands without the second record; the second answer is reapplied over it.
      respond(hostPort, {
        id: staleRead?.id,
        ok: true,
        result: { items: [{ id: "card-1", value: {}, version: "1" }], nextCursor: null },
      });
      await vi.advanceTimersByTimeAsync(0);
      expect(snapshots.at(-1)?.items.map((item) => item.id)).toEqual(["card-1", "card-2"]);
    });

    it("keeps a queued delete off the pending list when the create's continuation writes before it settles", async () => {
      await pushEvent({ event: "space.push", live: true });
      client.data.collection("cards").watch((snapshot) => snapshots.push(snapshot));
      answerEveryList([]);
      await vi.advanceTimersByTimeAsync(0);

      const created = client.data.collection("cards").create({ title: "New" });
      const pendingId = snapshots.at(-1)?.pending?.[0]?.id ?? "";
      void client.data
        .collection("cards")
        .delete(pendingId, { ifVersion: "pending" })
        .catch(() => undefined);
      const continued = created.then(() => {
        // A write from the caller's continuation emits before the create has settled.
        void client.data
          .collection("cards")
          .create({ title: "Other" })
          .catch(() => undefined);
      });
      answerLast("data.v1.create", { ok: true, result: { id: "card-9", version: "1", value: {} } });
      await continued;
      expect(snapshots.at(-1)?.pending?.map((entry) => entry.value)).toEqual([{ title: "Other" }]);
    });

    it("publishes a delete to a watch that is reconnecting", async () => {
      await pushEvent({ event: "space.push", live: true });
      client.data.collection("cards").watch((snapshot) => snapshots.push(snapshot));
      answerEveryList([{ id: "a", value: {}, version: "1" }]);
      await vi.advanceTimersByTimeAsync(0);

      // A pushed change starts a read, and that read fails: the watch is reconnecting, with its records.
      await pushEvent({
        event: "space.changes",
        changed: ["cards"],
        resync: false,
        entries: { cards: [{ id: "a", version: "2", deleted: false }] },
      });
      const failing = listsOf("cards").at(-1);
      respond(hostPort, {
        id: failing?.id,
        ok: false,
        error: { code: "UNAVAILABLE", message: "down" },
      });
      await vi.advanceTimersByTimeAsync(0);
      expect(snapshots.at(-1)?.status).toBe("reconnecting");

      void client.data
        .collection("cards")
        .delete("a", { ifVersion: "1" })
        .catch(() => undefined);
      expect(snapshots.at(-1)?.items).toEqual([]);
    });
    it("keeps a caller-supplied ID in pending, and gives only a server-assigned create a pending- ID", async () => {
      await pushEvent({ event: "space.push", live: true });
      client.data.collection("cards").watch((snapshot) => snapshots.push(snapshot));
      answerEveryList([]);
      await vi.advanceTimersByTimeAsync(0);

      void client.data
        .collection("cards")
        .create({ title: "named" }, { id: "card-mine" })
        .catch(() => undefined);
      void client.data
        .collection("cards")
        .create({ title: "server" })
        .catch(() => undefined);
      await vi.advanceTimersByTimeAsync(0);
      const ids = snapshots.at(-1)?.pending?.map((entry) => entry.id) ?? [];
      expect(ids[0]).toBe("card-mine");
      expect(ids[1]?.startsWith("pending-")).toBe(true);
    });
    it("does not replay a settled create past a page's limit when a read lands", async () => {
      await pushEvent({ event: "space.push", live: true });
      client.data.collection("cards").watch((snapshot) => snapshots.push(snapshot), { limit: 1 });
      answerEveryList([]);
      await vi.advanceTimersByTimeAsync(0);

      // A pushed change starts a read; a local create settles into the empty page before that read lands.
      await pushEvent({
        event: "space.changes",
        changed: ["cards"],
        resync: false,
        entries: { cards: [{ id: "peer", version: "1", deleted: false }] },
      });
      const staleRead = listsOf("cards").at(-1);
      void client.data
        .collection("cards")
        .create({ title: "own" })
        .catch(() => undefined);
      answerLast("data.v1.create", { ok: true, result: { id: "own", version: "1", value: {} } });
      await vi.advanceTimersByTimeAsync(0);

      respond(hostPort, {
        id: staleRead?.id,
        ok: true,
        result: { items: [{ id: "peer", value: {}, version: "1" }], nextCursor: null },
      });
      await vi.advanceTimersByTimeAsync(0);
      expect(snapshots.at(-1)?.items.map((item) => item.id)).toEqual(["peer"]);
      answerEveryList([{ id: "peer", value: {}, version: "1" }]);
      await vi.advanceTimersByTimeAsync(0);
      expect(snapshots.at(-1)?.items.map((item) => item.id)).toEqual(["peer"]);
    });

    it("does not append a settled create to a page that has a continuation, even under its limit", async () => {
      await pushEvent({ event: "space.push", live: true });
      client.data.collection("cards").watch((snapshot) => snapshots.push(snapshot), { limit: 3 });
      await vi.advanceTimersByTimeAsync(0);
      // The first page is short of its limit but names a continuation: records past it exist.
      respond(hostPort, {
        id: listsOf("cards").at(-1)?.id,
        ok: true,
        result: {
          items: [
            { id: "r1", value: {}, version: "1" },
            { id: "r2", value: {}, version: "1" },
          ],
          nextCursor: "c1",
        },
      });
      await vi.advanceTimersByTimeAsync(0);
      expect(snapshots.at(-1)?.items.map((item) => item.id)).toEqual(["r1", "r2"]);

      const readsBefore = listsOf("cards").length;
      void client.data
        .collection("cards")
        .create({ title: "own" })
        .catch(() => undefined);
      answerLast("data.v1.create", { ok: true, result: { id: "own", version: "1", value: {} } });
      await vi.advanceTimersByTimeAsync(0);
      expect(snapshots.at(-1)?.items.map((item) => item.id)).toEqual(["r1", "r2"]);
      // The read the answer started is the only one: settlement does not add a second.
      expect(listsOf("cards")).toHaveLength(readsBefore + 1);
    });

    it("rejects a queued write with CANCELLED when its caller aborts while the create is unanswered", async () => {
      await pushEvent({ event: "space.push", live: true });
      client.data.collection("cards").watch((snapshot) => snapshots.push(snapshot));
      answerEveryList([]);
      await vi.advanceTimersByTimeAsync(0);

      const created = client.data.collection("cards").create({ title: "New" });
      const pendingId = snapshots.at(-1)?.pending?.[0]?.id ?? "";
      const controller = new AbortController();
      const replaced = client.data
        .collection("cards")
        .replace(
          pendingId,
          { title: "Edited" },
          { ifVersion: "pending", signal: controller.signal },
        );
      const replacedOutcome = replaced.then(
        () => "ok",
        (error: { code?: string }) => error.code,
      );
      controller.abort();
      expect(await replacedOutcome).toBe("CANCELLED");
      expect(snapshots.at(-1)?.pending?.map((entry) => entry.value)).toEqual([{ title: "New" }]);

      const createdOutcome = created.then(
        () => "ok",
        () => "failed",
      );
      answerLast("data.v1.create", { ok: false, error: { code: "CONFLICT", message: "taken" } });
      expect(await createdOutcome).toBe("failed");
      expect(requestsWithMethod(hostPort, "data.v1.replace")).toHaveLength(0);
      expect(snapshots.at(-1)?.pending).toEqual([]);
    });
    it("keeps the followers of a cancelled queued write, and sends them after a successful create", async () => {
      await pushEvent({ event: "space.push", live: true });
      client.data.collection("cards").watch((snapshot) => snapshots.push(snapshot));
      answerEveryList([]);
      await vi.advanceTimersByTimeAsync(0);

      const created = client.data.collection("cards").create({ title: "New" });
      const pendingId = snapshots.at(-1)?.pending?.[0]?.id ?? "";
      const controller = new AbortController();
      const cancelled = client.data
        .collection("cards")
        .replace(
          pendingId,
          { title: "Cancelled" },
          { ifVersion: "pending", signal: controller.signal },
        );
      const cancelledOutcome = cancelled.then(
        () => "ok",
        (error: { code?: string }) => error.code,
      );
      const kept = client.data
        .collection("cards")
        .replace(pendingId, { title: "Kept" }, { ifVersion: "pending" });
      const keptOutcome = kept.then(
        () => "ok",
        (error: { code?: string }) => error.code,
      );
      controller.abort();
      expect(await cancelledOutcome).toBe("CANCELLED");

      const later = client.data
        .collection("cards")
        .replace(pendingId, { title: "Later" }, { ifVersion: "pending" });
      const laterOutcome = later.then(
        () => "ok",
        (error: { code?: string }) => error.code,
      );
      const createdOutcome = created.then(
        () => "ok",
        () => "failed",
      );
      answerLast("data.v1.create", { ok: true, result: { id: "card-9", version: "1", value: {} } });
      await createdOutcome;
      await vi.advanceTimersByTimeAsync(0);
      expect(requestsWithMethod(hostPort, "data.v1.replace")).toHaveLength(1);
      expect(lastRequest("data.v1.replace").params).toMatchObject({
        id: "card-9",
        ifVersion: "1",
        value: { title: "Kept" },
      });

      answerLast("data.v1.replace", {
        ok: true,
        result: { id: "card-9", version: "2", value: { title: "Kept" } },
      });
      await vi.advanceTimersByTimeAsync(0);
      expect(lastRequest("data.v1.replace").params).toMatchObject({
        id: "card-9",
        ifVersion: "2",
        value: { title: "Later" },
      });
      answerLast("data.v1.replace", {
        ok: true,
        result: { id: "card-9", version: "3", value: { title: "Later" } },
      });
      expect(await keptOutcome).toBe("ok");
      expect(await laterOutcome).toBe("ok");
    });

    it("resolves a write to a pending entry the caller still sees after the create answers", async () => {
      await pushEvent({ event: "space.push", live: true });
      client.data.collection("cards").watch((snapshot) => snapshots.push(snapshot));
      answerEveryList([]);
      await vi.advanceTimersByTimeAsync(0);

      const created = client.data.collection("cards").create({ title: "New" });
      const pendingId = snapshots.at(-1)?.pending?.[0]?.id ?? "";
      answerLast("data.v1.create", { ok: true, result: { id: "card-9", version: "1", value: {} } });
      await created;

      // The settlement has not run yet, so the watch still lists the temporary entry.
      const replaced = client.data
        .collection("cards")
        .replace(pendingId, { title: "Edited" }, { ifVersion: "pending" });
      const outcome = replaced.then(
        () => "ok",
        (error: { code?: string }) => error.code,
      );
      await vi.advanceTimersByTimeAsync(0);
      expect(lastRequest("data.v1.replace").params).toMatchObject({ id: "card-9", ifVersion: "1" });
      answerLast("data.v1.replace", {
        ok: true,
        result: { id: "card-9", version: "2", value: { title: "Edited" } },
      });
      expect(await outcome).toBe("ok");
    });
    it("refuses an already-aborted write without showing it or reconciling the watch", async () => {
      await pushEvent({ event: "space.push", live: true });
      client.data.collection("cards").watch((snapshot) => snapshots.push(snapshot));
      answerEveryList([{ id: "a", value: {}, version: "1" }]);
      await vi.advanceTimersByTimeAsync(0);
      const before = snapshots.at(-1);
      const reads = listsOf("cards").length;
      const emittedBefore = snapshots.length;

      const controller = new AbortController();
      controller.abort();
      const refused = client.data
        .collection("cards")
        .delete("a", { ifVersion: "1", signal: controller.signal });
      const outcome = refused.then(
        () => "ok",
        (error: { code?: string }) => error.code,
      );
      expect(await outcome).toBe("CANCELLED");
      await vi.advanceTimersByTimeAsync(0);

      expect(requestsWithMethod(hostPort, "data.v1.delete")).toHaveLength(0);
      expect(listsOf("cards")).toHaveLength(reads);
      expect(snapshots.at(-1)?.status).toBe("live");
      expect(snapshots.at(-1)?.items).toEqual(before?.items);
      // Nothing was shown while the write was refused: no snapshot dropped the record.
      expect(
        snapshots
          .slice(emittedBefore)
          .every((snapshot) => snapshot.items.map((item) => item.id).join() === "a"),
      ).toBe(true);
    });
    it("sends a follower released by a cancellation with the answered create's ID and version", async () => {
      await pushEvent({ event: "space.push", live: true });
      client.data.collection("cards").watch((snapshot) => snapshots.push(snapshot));
      answerEveryList([]);
      await vi.advanceTimersByTimeAsync(0);

      void client.data
        .collection("cards")
        .create({ title: "New" })
        .catch(() => undefined);
      const pendingId = snapshots.at(-1)?.pending?.[0]?.id ?? "";
      const controller = new AbortController();
      const first = client.data
        .collection("cards")
        .replace(pendingId, { title: "A" }, { ifVersion: "pending", signal: controller.signal });
      void first.catch(() => undefined);
      const second = client.data
        .collection("cards")
        .replace(pendingId, { title: "B" }, { ifVersion: "pending" });
      const secondOutcome = second.then(
        () => "ok",
        (error: { code?: string }) => error.code,
      );
      // The create answers, and the first replacement is cancelled before the answer is processed.
      answerLast("data.v1.create", { ok: true, result: { id: "card-9", version: "1", value: {} } });
      controller.abort();
      await vi.advanceTimersByTimeAsync(0);
      expect(lastRequest("data.v1.replace").params).toMatchObject({
        id: "card-9",
        ifVersion: "1",
        value: { title: "B" },
      });

      answerLast("data.v1.replace", {
        ok: true,
        result: { id: "card-9", version: "2", value: { title: "B" } },
      });
      expect(await secondOutcome).toBe("ok");
      await vi.advanceTimersByTimeAsync(0);
      expect(snapshots.at(-1)?.items.map((item) => [item.id, item.version, item.value])).toEqual([
        ["card-9", "2", { title: "B" }],
      ]);
    });

    it("lists a create in pending while the watch's first read is still unanswered", async () => {
      await pushEvent({ event: "space.push", live: true });
      client.data.collection("cards").watch((snapshot) => snapshots.push(snapshot));
      await vi.advanceTimersByTimeAsync(0);
      expect(snapshots.at(-1)?.status).toBe("loading");

      void client.data
        .collection("cards")
        .create({ title: "New" })
        .catch(() => undefined);
      await vi.advanceTimersByTimeAsync(0);
      expect(snapshots.at(-1)?.status).toBe("loading");
      expect(snapshots.at(-1)?.pending?.map((entry) => entry.value)).toEqual([{ title: "New" }]);
    });
    it("releases a follower when its predecessor is cancelled just after it is ready to send", async () => {
      await pushEvent({ event: "space.push", live: true });
      client.data.collection("cards").watch((snapshot) => snapshots.push(snapshot));
      answerEveryList([]);
      await vi.advanceTimersByTimeAsync(0);

      const created = client.data.collection("cards").create({ title: "New" });
      void created.catch(() => undefined);
      const pendingId = snapshots.at(-1)?.pending?.[0]?.id ?? "";
      const controller = new AbortController();
      const first = client.data
        .collection("cards")
        .replace(pendingId, { title: "A" }, { ifVersion: "pending", signal: controller.signal });
      void first.catch(() => undefined);
      const second = client.data
        .collection("cards")
        .replace(pendingId, { title: "B" }, { ifVersion: "pending" });
      const secondOutcome = second.then(
        () => "ok",
        (error: { code?: string }) => error.code,
      );
      created.then(() => undefined).then(() => controller.abort());
      answerLast("data.v1.create", { ok: true, result: { id: "card-9", version: "1", value: {} } });
      await vi.advanceTimersByTimeAsync(0);
      expect(lastRequest("data.v1.replace").params).toMatchObject({
        id: "card-9",
        ifVersion: "1",
        value: { title: "B" },
      });
      answerLast("data.v1.replace", {
        ok: true,
        result: { id: "card-9", version: "2", value: { title: "B" } },
      });
      expect(await secondOutcome).toBe("ok");
    });

    it("does not let a read held while the page was hidden overwrite a newer answer with its older data", async () => {
      await pushEvent({ event: "space.push", live: true });
      client.data.collection("cards").watch((snapshot) => snapshots.push(snapshot));
      answerEveryList([{ id: "a", value: {}, version: "1" }]);
      await vi.advanceTimersByTimeAsync(0);

      await pushEvent({
        event: "space.changes",
        changed: ["cards"],
        resync: false,
        entries: { cards: [{ id: "a", version: "1", deleted: false }] },
      });
      const held = listsOf("cards").at(-1);
      await pushEvent({ event: "ui.visibility", hidden: true });
      respond(hostPort, {
        id: held?.id,
        ok: false,
        error: { code: "UNAVAILABLE", message: "down" },
      });
      await vi.advanceTimersByTimeAsync(0);

      const replaced = client.data
        .collection("cards")
        .replace("a", { title: "B" }, { ifVersion: "1" });
      answerLast("data.v1.replace", {
        ok: true,
        result: { id: "a", version: "2", value: { title: "B" } },
      });
      await replaced;
      await vi.advanceTimersByTimeAsync(0);

      // The held read is sent after the answer, and returns a newer peer version.
      await pushEvent({ event: "ui.visibility", hidden: false });
      const retried = listsOf("cards").at(-1);
      respond(hostPort, {
        id: retried?.id,
        ok: true,
        result: { items: [{ id: "a", value: { title: "peer" }, version: "3" }], nextCursor: null },
      });
      await vi.advanceTimersByTimeAsync(0);
      expect(snapshots.at(-1)?.items.map((item) => [item.id, item.version])).toEqual([["a", "3"]]);
    });
  });

  describe("watch", () => {
    const RUNNING_ITEM = {
      id: "a1",
      status: "running",
      reason: null,
      action: "run_card",
      params: {},
      summary: null,
    };
    let client: OmnigentClient;
    let hostPort: FakePort;
    const snapshots: OmnigentWatchSnapshot[] = [];

    beforeEach(async () => {
      snapshots.length = 0;
      vi.useFakeTimers();
      const runtime = loadRuntime();
      ({ client, hostPort } = await connected(runtime));
    });
    afterEach(() => {
      vi.useRealTimers();
    });

    const listRequests = () =>
      (hostPort.peer?.posted ?? []).filter(
        (message) =>
          typeof message === "object" &&
          message !== null &&
          "method" in message &&
          message.method === "data.v1.list",
      );

    it("reports loading, then the first page live, and polls no faster than once a second", async () => {
      client.data
        .collection("cards")
        .watch((snapshot) => snapshots.push(snapshot), { intervalMs: 10 });
      await answerChangeCheck(hostPort, "unsupported");
      respond(hostPort, {
        id: lastRequestId(hostPort),
        ok: true,
        result: { items: [], nextCursor: null },
      });
      await vi.advanceTimersByTimeAsync(0);

      expect(snapshots.map((snapshot) => snapshot.status)).toEqual(["loading", "live"]);
      await vi.advanceTimersByTimeAsync(999);
      expect(listRequests()).toHaveLength(1);
      await vi.advanceTimersByTimeAsync(1);
      expect(listRequests()).toHaveLength(2);
    });

    it("reports reconnecting after a failed poll, stale after repeated failures, and stops when disposed", async () => {
      const watch = client.data
        .collection("cards")
        .watch((snapshot) => snapshots.push(snapshot), { intervalMs: 1_000 });
      await answerChangeCheck(hostPort, "unsupported");
      const failPoll = async (advanceMs: number) => {
        await vi.advanceTimersByTimeAsync(advanceMs);
        respond(hostPort, {
          id: lastRequestId(hostPort),
          ok: false,
          error: { code: "UNAVAILABLE", message: "down" },
        });
        await vi.advanceTimersByTimeAsync(0);
      };

      await failPoll(0);
      expect(snapshots[snapshots.length - 1]).toMatchObject({ status: "reconnecting", items: [] });
      await failPoll(2_000);
      await failPoll(4_000);
      expect(snapshots[snapshots.length - 1]).toMatchObject({
        status: "stale",
        error: { code: "UNAVAILABLE" },
      });

      watch.dispose();
      const requestsAtDispose = listRequests().length;
      await vi.advanceTimersByTimeAsync(60_000);
      expect(listRequests()).toHaveLength(requestsAtDispose);
    });

    it("marks watch reads so the host can tell them from one-shot reads", async () => {
      client.data.collection("cards").watch(() => undefined);
      await answerChangeCheck(hostPort);
      expect(lastFrameMessage(hostPort)).toMatchObject({ method: "data.v1.list", watch: true });
      void client.data
        .collection("cards")
        .list({})
        .catch(() => undefined);
      await vi.advanceTimersByTimeAsync(0);
      expect(lastFrameMessage(hostPort)).not.toHaveProperty("watch");
    });

    describe("with a page cached by an earlier frame", () => {
      const cachedContext: SpaceInitContext = {
        ...CONTEXT,
        cachedReads: [
          {
            method: "data.v1.list",
            params: { collection: "cards", limit: 100 },
            result: { items: [{ id: "c1" }], nextCursor: "n1" },
            readAt: "2026-01-02T03:04:05.000Z",
            expiresAt: "2999-01-01T00:00:00.000Z",
          },
        ],
      };
      beforeEach(async () => {
        const runtime = loadRuntime();
        ({ client, hostPort } = await connected(runtime, cachedContext));
      });

      it("shows it as a cached live snapshot, then replaces it with the fresh read", async () => {
        client.data.collection("cards").watch((snapshot) => snapshots.push(snapshot));
        await answerChangeCheck(hostPort);
        respond(hostPort, {
          id: lastRequestId(hostPort),
          ok: true,
          result: { items: [{ id: "c2" }], nextCursor: null },
        });
        await vi.advanceTimersByTimeAsync(0);

        expect(snapshots[0]).toEqual({
          status: "live",
          items: [{ id: "c1" }],
          pending: [],
          nextCursor: "n1",
          updatedAt: "2026-01-02T03:04:05.000Z",
          error: null,
          cached: true,
        });
        expect(snapshots[1]).toMatchObject({ status: "live", items: [{ id: "c2" }] });
        expect(snapshots[1]).not.toHaveProperty("cached");
        expect(listRequests()).toHaveLength(1);
      });

      it("does not show the cached items as valid when the fresh read fails", async () => {
        client.data.collection("cards").watch((snapshot) => snapshots.push(snapshot));
        await answerChangeCheck(hostPort);
        respond(hostPort, {
          id: lastRequestId(hostPort),
          ok: false,
          error: { code: "PERMISSION_DENIED", message: "no" },
        });
        await vi.advanceTimersByTimeAsync(0);

        expect(snapshots[1]).toMatchObject({ status: "stale", items: [], nextCursor: null });
        expect(snapshots[1]).not.toHaveProperty("cached");
      });

      it("ignores a cached page with no items, starting loading as without a cache", async () => {
        const runtime = loadRuntime();
        ({ client, hostPort } = await connected(runtime, {
          ...cachedContext,
          cachedReads: [
            {
              method: "data.v1.list",
              params: { collection: "cards", limit: 100 },
              result: { items: [], nextCursor: null },
              readAt: "2026-01-02T03:04:05.000Z",
              expiresAt: "2999-01-01T00:00:00.000Z",
            },
          ],
        }));
        client.data.collection("cards").watch((snapshot) => snapshots.push(snapshot));
        expect(snapshots).toEqual([
          {
            status: "loading",
            items: [],
            pending: [],
            nextCursor: null,
            updatedAt: null,
            error: null,
          },
        ]);
      });

      const startCards = () =>
        client.data.collection("cards").watch((snapshot) => snapshots.push(snapshot));
      const answerPoll = async (result: unknown) => {
        respond(hostPort, { id: lastRequestId(hostPort), ...(result as object) });
        await vi.advanceTimersByTimeAsync(0);
      };
      const emptyLoading = {
        status: "loading",
        items: [],
        pending: [],
        nextCursor: null,
        updatedAt: null,
        error: null,
      };

      it("gives the seed to one watch only, so a recreated watch starts loading", async () => {
        const first = startCards();
        await answerChangeCheck(hostPort, "unsupported");
        await answerPoll({ ok: true, result: { items: [{ id: "c2" }], nextCursor: null } });
        first.dispose();
        snapshots.length = 0;
        startCards();
        expect(snapshots).toEqual([emptyLoading]);
      });

      it.each([
        ["a delete", () => client.data.collection("cards").delete("c1", { ifVersion: "v1" })],
        ["a create", () => client.data.collection("cards").create({ title: "t" })],
        [
          "a replace",
          () => client.data.collection("cards").replace("c1", { title: "t" }, { ifVersion: "v1" }),
        ],
      ])("drops every seed once the client sends %s", async (_label, write) => {
        void write().catch(() => undefined);
        await vi.advanceTimersByTimeAsync(0);
        startCards();
        expect(snapshots).toEqual([emptyLoading]);
      });

      it("ignores a seed that expired before the watch started", async () => {
        vi.setSystemTime(new Date("2999-01-01T00:00:01.000Z"));
        startCards();
        expect(snapshots).toEqual([emptyLoading]);
      });

      it.each([[undefined], ["soon"]])("ignores a seed whose expiry is %s", async (expiresAt) => {
        const runtime = loadRuntime();
        const seed = { ...cachedContext.cachedReads?.[0], expiresAt } as never;
        ({ client, hostPort } = await connected(runtime, {
          ...cachedContext,
          cachedReads: [seed],
        }));
        startCards();
        expect(snapshots).toEqual([emptyLoading]);
      });

      it("spends a seed only on the watch with its collection and limit", () => {
        client.data.collection("notes").watch((snapshot) => snapshots.push(snapshot));
        client.data
          .collection("cards")
          .watch((snapshot) => snapshots.push(snapshot), { limit: 10 });
        startCards();
        expect(snapshots.map((snapshot) => snapshot.items.length)).toEqual([0, 0, 1]);
        expect(snapshots.map((snapshot) => snapshot.cached)).toEqual([undefined, undefined, true]);
        expect(snapshots.slice(0, 2).every((snapshot) => !("cached" in snapshot))).toBe(true);
      });
    });

    describe("change feed", () => {
      it("holds the first read until the change check, sent with no cursor, has answered", async () => {
        client.data.collection("cards").watch(() => undefined);

        expect(lastFrameMessage(hostPort)).toMatchObject({ method: "data.v1.changes", params: {} });
        expect(requestsWithMethod(hostPort, "data.v1.list")).toHaveLength(0);
        await answerChangeCheck(hostPort);
        expect(requestsWithMethod(hostPort, "data.v1.list")).toHaveLength(1);
      });

      it("re-reads only the collections a change check names", async () => {
        client.data.collection("cards").watch(() => undefined);
        client.data.collection("notes").watch(() => undefined);
        await answerChangeCheck(hostPort);
        await answerListReads(hostPort);
        const reads = requestsWithMethod(hostPort, "data.v1.list").length;

        await vi.advanceTimersByTimeAsync(30_000);
        await answerChangeCheck(hostPort, {
          ...RESYNC_ANSWER,
          resync: false,
          cursor: "c1.app-1.1.0",
          changed: ["cards"],
        });

        const lists = requestsWithMethod(hostPort, "data.v1.list");
        expect(lists).toHaveLength(reads + 1);
        expect(lists[lists.length - 1]).toMatchObject({ params: { collection: "cards" } });
      });

      it("sends the cursor of the last answer with the next check", async () => {
        client.data.collection("cards").watch(() => undefined);
        await answerChangeCheck(hostPort, { ...RESYNC_ANSWER, cursor: "c1.app-1.4.0" });

        await vi.advanceTimersByTimeAsync(30_000);

        expect(lastFrameMessage(hostPort)).toMatchObject({
          method: "data.v1.changes",
          params: { since: "c1.app-1.4.0" },
        });
      });

      it("re-reads every watch on a resync", async () => {
        client.data.collection("cards").watch(() => undefined);
        client.data.collection("notes").watch(() => undefined);
        await answerChangeCheck(hostPort);
        await answerListReads(hostPort);

        await vi.advanceTimersByTimeAsync(30_000);
        await answerChangeCheck(hostPort, RESYNC_ANSWER);

        expect(requestsWithMethod(hostPort, "data.v1.list")).toHaveLength(4);
      });

      it("checks again at once while the answer says more follows", async () => {
        client.data.collection("cards").watch(() => undefined);
        await answerChangeCheck(hostPort, { ...RESYNC_ANSWER, more: true });

        await vi.advanceTimersByTimeAsync(0);

        expect(requestsWithMethod(hostPort, "data.v1.changes")).toHaveLength(2);
      });

      it("reads each watch at the safety interval while the feed is live", async () => {
        client.data.collection("cards").watch(() => undefined, { intervalMs: 1_000 });
        await answerChangeCheck(hostPort);
        await answerListReads(hostPort); // read at 0; the safety read is due at 300 s
        // Nine idle checks, each answered with no change, keep the feed live until 270 s.
        await answerPeriodicChecks(hostPort, 9);
        await vi.advanceTimersByTimeAsync(29_000);
        expect(requestsWithMethod(hostPort, "data.v1.list")).toHaveLength(1);
        await vi.advanceTimersByTimeAsync(1_000);
        expect(requestsWithMethod(hostPort, "data.v1.list")).toHaveLength(2);
      });

      it("returns a watch to its own interval when a working feed stops answering", async () => {
        client.data.collection("cards").watch(() => undefined, { intervalMs: 1_000 });
        await answerChangeCheck(hostPort);
        await answerListReads(hostPort);
        // Its next read was the 60 s safety read; the feed stops answering at 3 s.
        await vi.advanceTimersByTimeAsync(30_000);
        await answerChangeCheck(hostPort, "unsupported");
        // Its interval has long passed since the last read at 0, so it reads at once.
        expect(requestsWithMethod(hostPort, "data.v1.list")).toHaveLength(2);

        await answerListReads(hostPort);
        await vi.advanceTimersByTimeAsync(1_000);

        expect(requestsWithMethod(hostPort, "data.v1.list")).toHaveLength(3);
      });

      it("keeps a watch's safety read on time while change checks keep failing", async () => {
        const cardSnapshots: { items: { id: string }[] }[] = [];
        client.data.collection("cards").watch((snapshot) => cardSnapshots.push(snapshot));
        await answerChangeCheck(hostPort);
        await answerListReads(hostPort); // read at 0; the safety read is due at 300 s
        // The check at 30 s fails; a failing check must not move the safety read.
        await vi.advanceTimersByTimeAsync(30_000);
        await answerChangeCheck(hostPort, "unavailable");
        await vi.advanceTimersByTimeAsync(269_000);
        expect(requestsWithMethod(hostPort, "data.v1.list")).toHaveLength(1);
        await vi.advanceTimersByTimeAsync(1_000);
        expect(requestsWithMethod(hostPort, "data.v1.list")).toHaveLength(2);
        // The safety read's records reach the page even though its checks kept failing.
        respond(hostPort, {
          id: outstandingRequestId(hostPort, "data.v1.list"),
          ok: true,
          result: { items: [{ id: "card-3", version: "1", value: {} }], nextCursor: null },
        });
        await vi.advanceTimersByTimeAsync(0);
        expect(cardSnapshots.at(-1)?.items.map((item) => item.id)).toEqual(["card-3"]);
      });

      it("restores the 300 s safety read from the last read once the feed recovers", async () => {
        const startedAt = Date.now();
        client.data.collection("cards").watch(() => undefined, { intervalMs: 120_000 });
        await answerChangeCheck(hostPort);
        await answerListReads(hostPort); // read at 0; the safety read is due at 300 s
        // The feed fails from 30 s, and the 300 s read completes while it is still failing.
        await vi.advanceTimersByTimeAsync(30_000);
        await answerChangeCheck(hostPort, "unavailable");
        await vi.advanceTimersByTimeAsync(270_000);
        await answerListReads(hostPort); // read at 300 s: the next safety read is due at 600 s
        // Advance until a check is outstanding, then answer it: the feed recovers with a new cursor.
        let outstandingCheckId: string | undefined;
        await advanceUntil(
          () => {
            outstandingCheckId = outstandingRequestId(hostPort, "data.v1.changes");
            return outstandingCheckId !== undefined;
          },
          1_000,
          30,
        );
        expect(outstandingCheckId).toBeDefined();
        respond(hostPort, {
          id: outstandingCheckId,
          ok: true,
          result: { ...RESYNC_ANSWER, resync: false, cursor: "c1.app-1.9.0", changed: [] },
        });
        await vi.advanceTimersByTimeAsync(0);
        // The answer was accepted: the next check, after the idle interval, asks from its cursor.
        await vi.advanceTimersByTimeAsync(30_000);
        expect(requestsWithMethod(hostPort, "data.v1.changes").at(-1)).toMatchObject({
          params: { since: "c1.app-1.9.0" },
        });
        // The next read still comes 300 s after the last read.
        const reads = requestsWithMethod(hostPort, "data.v1.list").length;

        // The safety read is due 300 s after the read at 300 s, so 600 s after the start.
        await vi.advanceTimersByTimeAsync(startedAt + 600_000 - 1 - Date.now());
        expect(requestsWithMethod(hostPort, "data.v1.list")).toHaveLength(reads);
        await vi.advanceTimersByTimeAsync(1);
        expect(requestsWithMethod(hostPort, "data.v1.list")).toHaveLength(reads + 1);
      });

      it("keeps a failing watch's retry backoff while changes and resyncs keep arriving", async () => {
        client.data.collection("cards").watch(() => undefined, { intervalMs: 1_000 });
        await answerChangeCheck(hostPort);
        // One change at 30 s opens the fast window, so checks keep coming every 3 s for two minutes.
        await vi.advanceTimersByTimeAsync(30_000);
        await answerChangeCheck(hostPort, {
          ...RESYNC_ANSWER,
          resync: false,
          cursor: "c1.app-1.1.0",
          changed: ["cards"],
        });
        const changesBefore = requestsWithMethod(hostPort, "data.v1.changes").length;

        // Every list read fails while a change or a resync keeps arriving.
        await failReadsWhileChangesArrive(hostPort, 15);

        // The changes kept coming, and the backed-off retries (2 s, 4 s, 8 s) made at most four reads in 15 s.
        expect(
          requestsWithMethod(hostPort, "data.v1.changes").length - changesBefore,
        ).toBeGreaterThanOrEqual(4);
        expect(requestsWithMethod(hostPort, "data.v1.list").length).toBeLessThanOrEqual(5);
      });

      it("keeps the 300 s safety read while every change check fails and every list read succeeds", async () => {
        client.data.collection("cards").watch(() => undefined, { intervalMs: 120_000 });
        await answerChangeCheck(hostPort);
        await answerListReads(hostPort); // read at 0; the safety read is due at 300 s

        await succeedReadsWhileChecksFail(hostPort, 310);

        expect(requestsWithMethod(hostPort, "data.v1.list")).toHaveLength(2); // at 0 and 300 s
      });

      it("coalesces changes that arrive during an outstanding read into one follow-up read", async () => {
        const cardSnapshots: { items: { id: string }[] }[] = [];
        client.data.collection("cards").watch((snapshot) => cardSnapshots.push(snapshot));
        await answerChangeCheck(hostPort);
        await answerListReads(hostPort);
        const first = requestsWithMethod(hostPort, "data.v1.list").length;

        // A change for cards arrives at 30 s; its read is still in flight when two more arrive.
        await vi.advanceTimersByTimeAsync(30_000);
        await answerChangeCheck(hostPort, {
          ...RESYNC_ANSWER,
          resync: false,
          cursor: "c1.app-1.1.0",
          changed: ["cards"],
        });
        expect(requestsWithMethod(hostPort, "data.v1.list")).toHaveLength(first + 1);
        // A change takes checks to the fast cadence, so the next arrives 3 s later.
        await vi.advanceTimersByTimeAsync(3_000);
        await answerChangeCheck(hostPort, {
          ...RESYNC_ANSWER,
          resync: false,
          cursor: "c1.app-1.2.0",
          changed: ["cards"],
        });
        await vi.advanceTimersByTimeAsync(3_000);
        await answerChangeCheck(hostPort, {
          ...RESYNC_ANSWER,
          resync: false,
          cursor: "c1.app-1.3.0",
          changed: ["cards"],
        });
        expect(requestsWithMethod(hostPort, "data.v1.list")).toHaveLength(first + 1);

        await answerListReads(hostPort);
        expect(requestsWithMethod(hostPort, "data.v1.list")).toHaveLength(first + 2);
        const followUp = requestsWithMethod(hostPort, "data.v1.list").at(-1);
        respond(hostPort, {
          id: followUp?.id,
          ok: true,
          result: { items: [{ id: "card-9", version: "1", value: {} }], nextCursor: null },
        });
        await vi.advanceTimersByTimeAsync(0);
        expect(cardSnapshots.at(-1)?.items.map((item) => item.id)).toEqual(["card-9"]);
        await answerListReads(hostPort);
        expect(requestsWithMethod(hostPort, "data.v1.list")).toHaveLength(first + 2);
      });

      it("keeps a failing watch's retry backoff while change checks answer healthily", async () => {
        client.data.collection("cards").watch(() => undefined, { intervalMs: 1_000 });
        await answerChangeCheck(hostPort);
        await answerListReads(hostPort); // last read at 0; the safety read is due at 300 s

        // 300 s: the safety read fails, then retries back off (2 s, 4 s, ...), though checks stay healthy.
        await failReadsWhileFeedIsHealthy(hostPort, 310);

        // Reads at 0 and 300, then backed-off retries at 302 and 306 s; an unchanged check adds none.
        expect(requestsWithMethod(hostPort, "data.v1.list")).toHaveLength(4);
      });

      it("stops a watch refused for good while a change for it is pending, even after a resync", async () => {
        client.data.collection("cards").watch(() => undefined);
        client.data.collection("notes").watch(() => undefined);
        await answerChangeCheck(hostPort);
        await answerListReads(hostPort);
        expect(requestsWithMethod(hostPort, "data.v1.list")).toHaveLength(2);

        // A change for cards at 30 s starts a read; a second change arrives while it is in flight.
        await vi.advanceTimersByTimeAsync(30_000);
        await answerChangeCheck(hostPort, {
          ...RESYNC_ANSWER,
          resync: false,
          cursor: "c1.app-1.1.0",
          changed: ["cards"],
        });
        await vi.advanceTimersByTimeAsync(3_000);
        await answerChangeCheck(hostPort, {
          ...RESYNC_ANSWER,
          resync: false,
          cursor: "c1.app-1.2.0",
          changed: ["cards"],
        });
        const refused = requestsWithMethod(hostPort, "data.v1.list").find(
          (request) =>
            (request.params as { collection: string }).collection === "cards" &&
            request.id !== undefined &&
            requestsWithMethod(hostPort, "data.v1.list").indexOf(request) === 2,
        );
        expect(requestsWithMethod(hostPort, "data.v1.list")).toHaveLength(3);
        respond(hostPort, {
          id: refused?.id,
          ok: false,
          error: { code: "PERMISSION_DENIED", message: "no" },
        });
        await vi.advanceTimersByTimeAsync(0);
        expect(requestsWithMethod(hostPort, "data.v1.list")).toHaveLength(3);

        // A later resync re-reads only the watch that still runs.
        await vi.advanceTimersByTimeAsync(3_000);
        await answerChangeCheck(hostPort, RESYNC_ANSWER);
        const lists = requestsWithMethod(hostPort, "data.v1.list");
        expect(lists).toHaveLength(4);
        expect(
          lists.filter(
            (request) => (request.params as { collection: string }).collection === "cards",
          ),
        ).toHaveLength(2);
      });

      it("stops checking, and reads deferred watches, when the first check is refused for good", async () => {
        client.data.collection("cards").watch(() => undefined);
        expect(lastFrameMessage(hostPort)).toMatchObject({ method: "data.v1.changes" });
        respond(hostPort, {
          id: lastRequestId(hostPort),
          ok: false,
          error: { code: "PERMISSION_DENIED", message: "no" },
        });
        await vi.advanceTimersByTimeAsync(0);

        expect(requestsWithMethod(hostPort, "data.v1.list")).toHaveLength(1);
        await vi.advanceTimersByTimeAsync(60_000);
        expect(requestsWithMethod(hostPort, "data.v1.changes")).toHaveLength(1);
      });

      it("reads deferred watches after a transient failure of the first check, and checks again", async () => {
        client.data.collection("cards").watch(() => undefined);
        respond(hostPort, {
          id: lastRequestId(hostPort),
          ok: false,
          error: { code: "UNAVAILABLE", message: "down" },
        });
        await vi.advanceTimersByTimeAsync(0);

        expect(requestsWithMethod(hostPort, "data.v1.list")).toHaveLength(1);
        await vi.advanceTimersByTimeAsync(6_000);
        expect(requestsWithMethod(hostPort, "data.v1.changes")).toHaveLength(2);
      });

      it.each(["unsupported", "invalid-argument"] as const)(
        "keeps each watch on its own interval when the host predates the feed (%s)",
        async (refusal) => {
          client.data.collection("cards").watch(() => undefined, { intervalMs: 1_000 });
          await answerChangeCheck(hostPort, refusal);
          await answerListReads(hostPort);

          await vi.advanceTimersByTimeAsync(1_000);
          expect(requestsWithMethod(hostPort, "data.v1.list")).toHaveLength(2);

          // Once refused, the change check is not sent again, however long the watch runs.
          await vi.advanceTimersByTimeAsync(30_000);
          expect(requestsWithMethod(hostPort, "data.v1.changes")).toHaveLength(1);
        },
      );

      it("stops checking once its last watch is disposed", async () => {
        const watch = client.data.collection("cards").watch(() => undefined);
        await answerChangeCheck(hostPort);
        await answerListReads(hostPort);
        watch.dispose();
        const checks = requestsWithMethod(hostPort, "data.v1.changes").length;

        await vi.advanceTimersByTimeAsync(60_000);

        expect(requestsWithMethod(hostPort, "data.v1.changes")).toHaveLength(checks);
      });

      it("sends about two change checks and one list a minute for a page with five watches while idle", async () => {
        const snapshotsOfA: { items: unknown[] }[] = [];
        client.data.collection("a").watch((snapshot) => snapshotsOfA.push(snapshot));
        ["b", "c", "d", "e"].forEach((name) => client.data.collection(name).watch(() => undefined));
        await answerChangeCheck(hostPort);
        await answerListReads(hostPort);
        const sentBefore = requestsOn(hostPort, 0).length;

        // Five minutes idle, each check answered with no change.
        await tick(10, 30_000, () => {
          answerLatest(hostPort, "data.v1.changes", {
            ok: true,
            result: { ...RESYNC_ANSWER, resync: false, changed: [] },
          });
        });
        const methods = requestsOn(hostPort, sentBefore).map(methodOf);
        const perMinute = (method: string) => methods.filter((sent) => sent === method).length / 5;
        expect(perMinute("data.v1.changes")).toBe(2);
        expect(perMinute("data.v1.list")).toBe(1);

        // The safety reads still deliver: the page of collection a arrives to its listener.
        const readOfA = requestsWithMethod(hostPort, "data.v1.list")
          .filter((request) => (request.params as { collection: string }).collection === "a")
          .at(-1);
        respond(hostPort, {
          id: readOfA?.id,
          ok: true,
          result: { items: [{ id: "a-1", version: "1", value: {} }], nextCursor: null },
        });
        await vi.advanceTimersByTimeAsync(0);
        expect(snapshotsOfA.at(-1)?.items.map((item) => (item as { id: string }).id)).toEqual([
          "a-1",
        ]);
      });

      it("sends no change check while the tab is hidden, and checks at once when it shows", async () => {
        const hiddenDocument = {
          visibilityState: "hidden",
          listeners: [] as (() => void)[],
          addEventListener(type: string, listener: () => void) {
            if (type === "visibilitychange") this.listeners.push(listener);
          },
        };
        const hidden = await connected(
          loadRuntime({ document: hiddenDocument as unknown as Document }),
        );
        hidden.client.data.collection("cards").watch(() => undefined);

        await vi.advanceTimersByTimeAsync(10 * 60_000);
        expect(requestsWithMethod(hidden.hostPort, "data.v1.changes")).toHaveLength(0);
        expect(requestsWithMethod(hidden.hostPort, "data.v1.list")).toHaveLength(0);

        hiddenDocument.visibilityState = "visible";
        hiddenDocument.listeners.forEach((listener) => listener());
        await vi.advanceTimersByTimeAsync(0);
        expect(requestsWithMethod(hidden.hostPort, "data.v1.changes")).toHaveLength(1);
      });

      it("reads only once both the host and the document show the page, and then delivers the overdue read", async () => {
        const document = {
          visibilityState: "visible",
          listeners: [] as (() => void)[],
          addEventListener(type: string, listener: () => void) {
            if (type === "visibilitychange") this.listeners.push(listener);
          },
        };
        const partial = await connected(loadRuntime({ document: document as unknown as Document }));
        const partialSnapshots: { items: { id: string }[] }[] = [];
        partial.client.data
          .collection("cards")
          .watch((snapshot) => partialSnapshots.push(snapshot));
        await answerChangeCheck(partial.hostPort);
        await answerListReads(partial.hostPort); // read at 0; the safety read is due at 300 s

        const sentBeforeHiding = partial.hostPort.peer?.posted.length ?? 0;
        document.visibilityState = "hidden";
        document.listeners.forEach((listener) => listener());
        partial.hostPort.postMessage({ v: 1, kind: "event", event: "ui.visibility", hidden: true });
        // Six minutes hidden: the safety read is overdue, but nothing is read.
        await vi.advanceTimersByTimeAsync(6 * 60_000);
        const sentWhileHidden = partial.hostPort.peer?.posted.length ?? 0;
        expect(requestsOn(partial.hostPort, sentBeforeHiding).map(methodOf)).toEqual([]);

        // The host shows the page, but the document stays hidden: still nothing is read.
        partial.hostPort.postMessage({
          v: 1,
          kind: "event",
          event: "ui.visibility",
          hidden: false,
        });
        await vi.advanceTimersByTimeAsync(0);
        expect(partial.hostPort.peer?.posted.slice(sentWhileHidden)).toEqual([]);

        // The document shows too: the change check and the overdue read go out at once.
        document.visibilityState = "visible";
        document.listeners.forEach((listener) => listener());
        await vi.advanceTimersByTimeAsync(0);
        expect(requestsOn(partial.hostPort, sentWhileHidden).map(methodOf)).toEqual([
          "data.v1.changes",
          "data.v1.list",
        ]);
        const readOfCards = requestsWithMethod(partial.hostPort, "data.v1.list").at(-1);
        respond(partial.hostPort, {
          id: readOfCards?.id,
          ok: true,
          result: { items: [{ id: "card-7", version: "1", value: {} }], nextCursor: null },
        });
        await vi.advanceTimersByTimeAsync(0);
        expect(partialSnapshots.at(-1)?.items.map((item) => item.id)).toEqual(["card-7"]);
      });

      it("reads a change that arrived while hidden as soon as the page shows, without another check", async () => {
        const document = {
          visibilityState: "visible",
          listeners: [] as (() => void)[],
          addEventListener(type: string, listener: () => void) {
            if (type === "visibilitychange") this.listeners.push(listener);
          },
        };
        const pending = await connected(loadRuntime({ document: document as unknown as Document }));
        const cardSnapshots: { items: { id: string }[] }[] = [];
        pending.client.data.collection("cards").watch((snapshot) => cardSnapshots.push(snapshot));
        await answerChangeCheck(pending.hostPort);
        await answerListReads(pending.hostPort); // read at 0; the safety read is due at 300 s

        // A check is outstanding when the page is hidden; its answer reports a change to cards.
        await vi.advanceTimersByTimeAsync(30_000);
        const checkId = outstandingRequestId(pending.hostPort, "data.v1.changes");
        document.visibilityState = "hidden";
        document.listeners.forEach((listener) => listener());
        respond(pending.hostPort, {
          id: checkId,
          ok: true,
          result: { ...RESYNC_ANSWER, resync: false, cursor: "c1.app-1.1.0", changed: ["cards"] },
        });
        await vi.advanceTimersByTimeAsync(1_000);
        expect(requestsWithMethod(pending.hostPort, "data.v1.list")).toHaveLength(1);

        // Shown again, well before the safety deadline: the held read goes out at once.
        const sentBeforeShowing = requestsWithMethod(pending.hostPort, "data.v1.list").length;
        document.visibilityState = "visible";
        document.listeners.forEach((listener) => listener());
        await vi.advanceTimersByTimeAsync(0);
        expect(requestsWithMethod(pending.hostPort, "data.v1.list")).toHaveLength(
          sentBeforeShowing + 1,
        );

        respond(pending.hostPort, {
          id: outstandingRequestId(pending.hostPort, "data.v1.list"),
          ok: true,
          result: { items: [{ id: "card-8", version: "1", value: {} }], nextCursor: null },
        });
        await vi.advanceTimersByTimeAsync(0);
        expect(cardSnapshots.at(-1)?.items.map((item) => item.id)).toEqual(["card-8"]);
      });

      it.each([
        [0, 27_000],
        [0.999, 32_994],
      ])(
        "spreads the idle check with random %s to %s ms, within 10 % of 30 s",
        async (random, dueMs) => {
          const early = await connected(loadRuntime({ random: () => random }));
          early.client.data.collection("cards").watch(() => undefined);
          await answerChangeCheck(early.hostPort);
          await answerListReads(early.hostPort);

          await vi.advanceTimersByTimeAsync(dueMs - 1);
          expect(requestsWithMethod(early.hostPort, "data.v1.changes")).toHaveLength(1);
          await vi.advanceTimersByTimeAsync(1);
          expect(requestsWithMethod(early.hostPort, "data.v1.changes")).toHaveLength(2);
        },
      );

      it("checks every 30 s while idle, and every 3 s for two minutes after a change", async () => {
        client.data.collection("cards").watch(() => undefined);
        await answerChangeCheck(hostPort);
        await answerListReads(hostPort);
        await vi.advanceTimersByTimeAsync(29_999);
        expect(requestsWithMethod(hostPort, "data.v1.changes")).toHaveLength(1);
        await vi.advanceTimersByTimeAsync(1);
        expect(requestsWithMethod(hostPort, "data.v1.changes")).toHaveLength(2);

        // The change at 30 s starts the fast window, which ends at 150 s.
        await answerChangeCheck(hostPort, {
          ...RESYNC_ANSWER,
          resync: false,
          cursor: "c1.app-1.1.0",
          changed: ["cards"],
        });
        await answerListReads(hostPort);
        const beforeFast = requestsWithMethod(hostPort, "data.v1.changes").length;
        await answerPeriodicChecks(hostPort, 40, 3_000);
        expect(requestsWithMethod(hostPort, "data.v1.changes")).toHaveLength(beforeFast + 40);

        await vi.advanceTimersByTimeAsync(29_999);
        expect(requestsWithMethod(hostPort, "data.v1.changes")).toHaveLength(beforeFast + 40);
        await vi.advanceTimersByTimeAsync(1);
        expect(requestsWithMethod(hostPort, "data.v1.changes")).toHaveLength(beforeFast + 41);
      });

      it("keeps checking every 3 s while an open action's progress answers come every second", async () => {
        const cardSnapshots: { items: { id: string }[] }[] = [];
        client.data.collection("cards").watch((snapshot) => cardSnapshots.push(snapshot));
        await answerChangeCheck(hostPort);
        await answerListReads(hostPort);
        const progress = client.agent.watch(() => undefined, { intervalMs: 1_000 });
        const item = { id: "a1", status: "running", reason: null, action: "run", params: {} };
        const beforeFast = requestsWithMethod(hostPort, "data.v1.changes").length;

        // Progress answers every second; checks still run every 3 s (at 4, 7 and 10 s).
        // The check at 7 s reports an outside change to cards, which must still reach its listener.
        let ticks = 0;
        await tick(10, 1_000, () => {
          ticks += 1;
          answerLatest(hostPort, "agent.v1.progress", { ok: true, result: { items: [item] } });
          const check = outstandingRequestId(hostPort, "data.v1.changes");
          if (check !== undefined) {
            respond(hostPort, {
              id: check,
              ok: true,
              result: {
                ...RESYNC_ANSWER,
                resync: false,
                cursor: `c1.app-1.${ticks}.0`,
                changed: ticks === 7 ? ["cards"] : [],
              },
            });
          }
        });
        expect(requestsWithMethod(hostPort, "data.v1.changes")).toHaveLength(beforeFast + 3);
        respond(hostPort, {
          id: outstandingRequestId(hostPort, "data.v1.list"),
          ok: true,
          result: { items: [{ id: "card-7", version: "1", value: {} }], nextCursor: null },
        });
        await vi.advanceTimersByTimeAsync(0);
        expect(cardSnapshots.at(-1)?.items.map((entry) => entry.id)).toEqual(["card-7"]);
        progress.dispose();
      });

      it("keeps the idle cadence while an action watch's first progress reads keep failing", async () => {
        client.data.collection("cards").watch(() => undefined);
        await answerChangeCheck(hostPort);
        await answerListReads(hostPort);
        const progress = client.agent.watch(() => undefined, { actionIds: ["a1"] });
        respond(hostPort, {
          id: requestIdOf(hostPort, "agent.v1.progress"),
          ok: false,
          error: { code: "UNAVAILABLE", message: "down" },
        });
        await vi.advanceTimersByTimeAsync(0);
        // The progress watch keeps its own retry: the next read comes 6 s after the failure (2 x 3 s).
        const progressReads = requestsWithMethod(hostPort, "agent.v1.progress").length;
        await vi.advanceTimersByTimeAsync(5_999);
        expect(requestsWithMethod(hostPort, "agent.v1.progress")).toHaveLength(progressReads);
        await vi.advanceTimersByTimeAsync(1);
        expect(requestsWithMethod(hostPort, "agent.v1.progress")).toHaveLength(progressReads + 1);
        const before = requestsWithMethod(hostPort, "data.v1.changes").length;

        // A minute of 3 s ticks: the feed is idle, so its checks come at 30 s and 60 s only.
        await tick(20, 3_000, () => {
          answerLatest(hostPort, "data.v1.changes", {
            ok: true,
            result: { ...RESYNC_ANSWER, resync: false, changed: [] },
          });
        });
        expect(requestsWithMethod(hostPort, "data.v1.changes")).toHaveLength(before + 2);
        progress.dispose();
      });

      it("returns checks to the idle cadence once an open action watch is refused for good", async () => {
        client.data.collection("cards").watch(() => undefined);
        await answerChangeCheck(hostPort);
        await answerListReads(hostPort);
        const progress = client.agent.watch(() => undefined, { actionIds: ["a1"] });
        const pending = { id: "a1", status: "running", reason: null, action: "run", params: {} };
        const answerOpen = () => {
          answerLatest(hostPort, "agent.v1.progress", { ok: true, result: { items: [pending] } });
          answerLatest(hostPort, "data.v1.changes", {
            ok: true,
            result: { ...RESYNC_ANSWER, resync: false, changed: [] },
          });
        };
        const beforeFast = requestsWithMethod(hostPort, "data.v1.changes").length;
        await tick(5, 3_000, answerOpen);
        // While the action is open, checks come every 3 s.
        expect(
          requestsWithMethod(hostPort, "data.v1.changes").length - beforeFast,
        ).toBeGreaterThanOrEqual(3);

        // The host refuses the next progress read for good.
        // The watch's next progress read may not be sent yet: wait until one is outstanding.
        let progressId = outstandingRequestId(hostPort, "agent.v1.progress");
        await advanceUntil(
          () => {
            progressId = outstandingRequestId(hostPort, "agent.v1.progress");
            return progressId !== undefined;
          },
          1_000,
          10,
        );
        expect(progressId).toBeDefined();
        respond(hostPort, {
          id: progressId,
          ok: false,
          error: { code: "PERMISSION_DENIED", message: "no" },
        });
        await vi.advanceTimersByTimeAsync(0);
        // A check already scheduled at the fast cadence may still run once; after that, idle.
        await tick(20, 3_000, () =>
          answerLatest(hostPort, "data.v1.changes", {
            ok: true,
            result: { ...RESYNC_ANSWER, resync: false, changed: [] },
          }),
        );
        const idleFrom = requestsWithMethod(hostPort, "data.v1.changes").length;
        // Two minutes of 3 s ticks: idle checks 30 s apart make four.
        await tick(40, 3_000, () =>
          answerLatest(hostPort, "data.v1.changes", {
            ok: true,
            result: { ...RESYNC_ANSWER, resync: false, changed: [] },
          }),
        );
        expect(requestsWithMethod(hostPort, "data.v1.changes")).toHaveLength(idleFrom + 4);
        progress.dispose();
      });

      it("keeps change checks running while this page keeps writing", async () => {
        client.data.collection("cards").watch(() => undefined);
        const noteSnapshots: { items: { id: string }[] }[] = [];
        client.data.collection("notes").watch((snapshot) => noteSnapshots.push(snapshot));
        await answerChangeCheck(hostPort);
        await answerListReads(hostPort);
        const notesReads = () =>
          requestsWithMethod(hostPort, "data.v1.list").filter(
            (request) => (request.params as { collection: string }).collection === "notes",
          ).length;
        const notesBefore = notesReads();
        let writes = 0;
        let notified = false;
        let answeredCheckId: unknown = undefined;

        // A write every second for nine seconds; an outside change to notes arrives mid-stream.
        await tick(9, 1_000, () => {
          writes += 1;
          void client.data.collection("cards").create({ title: `write ${writes}` });
          respond(hostPort, {
            id: lastRequestId(hostPort),
            ok: true,
            result: { id: `card-${writes}`, version: "1" },
          });
          // Answer only a check sent since the last answer, so a change is never given to a settled check.
          const latestCheck = requestsWithMethod(hostPort, "data.v1.changes").at(-1);
          if (latestCheck === undefined || latestCheck.id === answeredCheckId) {
            return;
          }
          answeredCheckId = latestCheck.id;
          const changed = !notified && writes >= 5;
          notified = notified || changed;
          respond(hostPort, {
            id: latestCheck.id,
            ok: true,
            result: {
              ...RESYNC_ANSWER,
              resync: false,
              cursor: `c1.app-1.${writes}.0`,
              changed: changed ? ["notes"] : [],
            },
          });
        });

        expect(notified).toBe(true);
        expect(notesReads()).toBe(notesBefore + 1);
        const noteRead = requestsWithMethod(hostPort, "data.v1.list")
          .filter((request) => (request.params as { collection: string }).collection === "notes")
          .at(-1);
        respond(hostPort, {
          id: noteRead?.id,
          ok: true,
          result: { items: [{ id: "note-1", version: "1", value: {} }], nextCursor: null },
        });
        await vi.advanceTimersByTimeAsync(0);
        expect(noteSnapshots.at(-1)?.items.map((item) => item.id)).toEqual(["note-1"]);
      });

      it("waits on an initially hidden context until the host shows the page", async () => {
        const runtime = loadRuntime();
        const { client: hiddenAtConnect, hostPort: port } = await connected(runtime, {
          ...CONTEXT,
          hidden: true,
        });
        hiddenAtConnect.data.collection("cards").watch(() => undefined);

        await vi.advanceTimersByTimeAsync(60_000);
        expect(requestsWithMethod(port, "data.v1.changes")).toHaveLength(0);

        port.postMessage({ v: 1, kind: "event", event: "ui.visibility", hidden: false });
        await vi.advanceTimersByTimeAsync(0);
        expect(requestsWithMethod(port, "data.v1.changes")).toHaveLength(1);
      });

      it("reads an own write at once for a watch that is backing off a failed read", async () => {
        const cardSnapshots: { items: { id: string }[] }[] = [];
        client.data
          .collection("cards")
          .watch((snapshot) => cardSnapshots.push(snapshot), { intervalMs: 1_000 });
        await answerChangeCheck(hostPort);
        // The first read fails transiently, so the watch backs off for two seconds.
        respond(hostPort, {
          id: requestIdOf(hostPort, "data.v1.list"),
          ok: false,
          error: { code: "UNAVAILABLE", message: "down" },
        });
        await vi.advanceTimersByTimeAsync(500);
        const readsBefore = requestsWithMethod(hostPort, "data.v1.list").length;

        const write = client.data.collection("cards").create({ title: "Written during backoff" });
        respond(hostPort, {
          id: lastRequestId(hostPort),
          ok: true,
          result: { id: "card-5", version: "1" },
        });
        await write;
        await vi.advanceTimersByTimeAsync(0);

        // The read goes out at once, not at the backoff deadline 1.5 s later.
        expect(requestsWithMethod(hostPort, "data.v1.list")).toHaveLength(readsBefore + 1);
        respond(hostPort, {
          id: requestIdOf(hostPort, "data.v1.list"),
          ok: true,
          result: { items: [{ id: "card-5", version: "1", value: {} }], nextCursor: null },
        });
        await vi.advanceTimersByTimeAsync(0);
        expect(cardSnapshots.at(-1)?.items.map((item) => item.id)).toEqual(["card-5"]);
      });

      it("sends one change check the moment a write from this page lands, and re-reads only its collection", async () => {
        const cardSnapshots: { items: { id: string }[] }[] = [];
        client.data.collection("cards").watch((snapshot) => cardSnapshots.push(snapshot));
        client.data.collection("notes").watch(() => undefined);
        await answerChangeCheck(hostPort);
        await answerListReads(hostPort);
        const cardsReads = () =>
          requestsWithMethod(hostPort, "data.v1.list").filter(
            (request) => (request.params as { collection: string }).collection === "cards",
          ).length;
        const notesReads = () =>
          requestsWithMethod(hostPort, "data.v1.list").filter(
            (request) => (request.params as { collection: string }).collection === "notes",
          ).length;
        const cardsBefore = cardsReads();
        const notesBefore = notesReads();

        const write = client.data.collection("cards").create({ title: "New card" });
        respond(hostPort, {
          id: lastRequestId(hostPort),
          ok: true,
          result: { id: "card-1", version: "1" },
        });
        await write;
        await vi.advanceTimersByTimeAsync(0);
        const latestCardsRead = requestsWithMethod(hostPort, "data.v1.list")
          .filter((request) => (request.params as { collection: string }).collection === "cards")
          .at(-1);
        respond(hostPort, {
          id: latestCardsRead?.id,
          ok: true,
          result: { items: [{ id: "card-1", version: "1", value: {} }], nextCursor: null },
        });
        await vi.advanceTimersByTimeAsync(0);
        expect(cardSnapshots.at(-1)?.items.map((item) => item.id)).toEqual(["card-1"]);

        expect(cardsReads()).toBe(cardsBefore + 1);
        expect(notesReads()).toBe(notesBefore);
        // The write also starts the fast cadence, so the next check comes 3 s later.
        const checks = requestsWithMethod(hostPort, "data.v1.changes").length;
        await vi.advanceTimersByTimeAsync(3_000);
        expect(requestsWithMethod(hostPort, "data.v1.changes")).toHaveLength(checks + 1);
      });

      it("sends no poll while Omnigent keeps the page off screen, and polls at once when it shows", async () => {
        const seen: { status: string }[] = [];
        client.data.collection("cards").watch((snapshot) => seen.push(snapshot));
        await answerChangeCheck(hostPort);
        await answerListReads(hostPort);
        const sentBefore = requestsOn(hostPort, 0).length;

        hostPort.postMessage({ v: 1, kind: "event", event: "ui.visibility", hidden: true });
        // Long past the change check, the safety read and every backoff.
        await vi.advanceTimersByTimeAsync(10 * 60_000);
        expect(requestsOn(hostPort, sentBefore)).toEqual([]);
        // Waiting is not failing: the watch still shows what it last read.
        expect(seen.at(-1)?.status).toBe("live");

        hostPort.postMessage({ v: 1, kind: "event", event: "ui.visibility", hidden: false });
        await vi.advanceTimersByTimeAsync(0);
        expect(requestsOn(hostPort, sentBefore).map(methodOf)).toContain("data.v1.changes");
        // The feed carries on from there at its usual pace.
        const checks = requestsWithMethod(hostPort, "data.v1.changes").length;
        answerLatest(hostPort, "data.v1.changes", {
          ok: true,
          result: { ...RESYNC_ANSWER, resync: false, changed: [] },
        });
        await vi.advanceTimersByTimeAsync(30_000);
        expect(requestsWithMethod(hostPort, "data.v1.changes")).toHaveLength(checks + 1);
      });

      it("checks at once when the page shows again after a short time off screen", async () => {
        client.data.collection("cards").watch(() => undefined);
        await answerChangeCheck(hostPort);
        await answerListReads(hostPort);
        const item = { id: "a1", status: "pending", reason: null, action: "run", params: {} };
        const progress = client.agent.watch(() => undefined, { intervalMs: 30_000 });
        respond(hostPort, { id: lastRequestId(hostPort), ok: true, result: { items: [item] } });
        await vi.advanceTimersByTimeAsync(0);
        const sentBefore = requestsOn(hostPort, 0).length;

        // Off screen for a second: the next change check and progress read are still to come.
        hostPort.postMessage({ v: 1, kind: "event", event: "ui.visibility", hidden: true });
        await vi.advanceTimersByTimeAsync(1_000);
        expect(requestsOn(hostPort, sentBefore)).toEqual([]);
        hostPort.postMessage({ v: 1, kind: "event", event: "ui.visibility", hidden: false });
        await vi.advanceTimersByTimeAsync(0);

        // Both ask now, rather than waiting out the times they were set before the page left.
        expect(requestsOn(hostPort, sentBefore).map(methodOf).sort()).toEqual([
          "agent.v1.progress",
          "data.v1.changes",
        ]);
        progress.dispose();
      });

      it("asks again, without failing, for a poll Omnigent turned away as the page left the screen", async () => {
        const seen: { status: string }[] = [];
        client.data.collection("cards").watch((snapshot) => seen.push(snapshot));
        await answerChangeCheck(hostPort);
        await answerListReads(hostPort);
        // The next change check is on its way when the page is taken off screen.
        await vi.advanceTimersByTimeAsync(30_000);
        const checks = requestsWithMethod(hostPort, "data.v1.changes").length;
        hostPort.postMessage({ v: 1, kind: "event", event: "ui.visibility", hidden: true });
        answerLatest(hostPort, "data.v1.changes", {
          ok: false,
          error: { code: "UNAVAILABLE", message: "This space is not on screen." },
        });
        await vi.advanceTimersByTimeAsync(60_000);
        expect(requestsWithMethod(hostPort, "data.v1.changes")).toHaveLength(checks);
        expect(seen.at(-1)?.status).toBe("live");

        hostPort.postMessage({ v: 1, kind: "event", event: "ui.visibility", hidden: false });
        await vi.advanceTimersByTimeAsync(0);
        expect(requestsWithMethod(hostPort, "data.v1.changes")).toHaveLength(checks + 1);
        expect(seen.at(-1)?.status).toBe("live");
      });

      it("reads once, not twice, when the page shows again where a read was already waiting", async () => {
        // A host from before the change feed: the watch reads at its own interval.
        client.data.collection("cards").watch(() => undefined, { intervalMs: 1_000 });
        await answerChangeCheck(hostPort, "unsupported");
        await answerListReads(hostPort);
        hostPort.postMessage({ v: 1, kind: "event", event: "ui.visibility", hidden: true });
        // Its next read comes due off screen, and waits there.
        await vi.advanceTimersByTimeAsync(5_000);
        const readsBefore = requestsWithMethod(hostPort, "data.v1.list").length;

        hostPort.postMessage({ v: 1, kind: "event", event: "ui.visibility", hidden: false });
        await vi.advanceTimersByTimeAsync(0);
        expect(requestsWithMethod(hostPort, "data.v1.list")).toHaveLength(readsBefore + 1);
        await answerListReads(hostPort);
        await vi.advanceTimersByTimeAsync(0);

        // The read that waited is the one for the return: its answer starts no second one.
        expect(requestsWithMethod(hostPort, "data.v1.list")).toHaveLength(readsBefore + 1);
      });

      it("drops a waiting poll whose watch was disposed while the page was off screen", async () => {
        const watch = client.data.collection("cards").watch(() => undefined);
        await answerChangeCheck(hostPort);
        await answerListReads(hostPort);
        hostPort.postMessage({ v: 1, kind: "event", event: "ui.visibility", hidden: true });
        await vi.advanceTimersByTimeAsync(60_000);
        const sentBefore = requestsOn(hostPort, 0).length;
        watch.dispose();

        hostPort.postMessage({ v: 1, kind: "event", event: "ui.visibility", hidden: false });
        await vi.advanceTimersByTimeAsync(60_000);

        expect(requestsOn(hostPort, sentBefore).map(methodOf).filter(Boolean)).toEqual([]);
      });
    });

    it("follows the viewer's action progress, and reads it again at once on refresh", async () => {
      const progressRequests = () =>
        (hostPort.peer?.posted ?? []).filter(
          (message) =>
            typeof message === "object" &&
            message !== null &&
            "method" in message &&
            message.method === "agent.v1.progress",
        );
      const updates: { status: string; items: unknown[] }[] = [];
      const watch = client.agent.watch((snapshot) => updates.push(snapshot), { intervalMs: 3_000 });
      expect(lastFrameMessage(hostPort)).toMatchObject({
        method: "agent.v1.progress",
        params: { actionIds: [] },
      });
      const item = {
        id: "a1",
        status: "running",
        reason: null,
        action: "run_card",
        params: {},
        summary: null,
      };
      respond(hostPort, { id: lastRequestId(hostPort), ok: true, result: { items: [item] } });
      await vi.advanceTimersByTimeAsync(0);
      expect(updates.map((update) => update.status)).toEqual(["loading", "live"]);
      expect(updates[1].items).toEqual([item]);

      watch.refresh();
      expect(progressRequests()).toHaveLength(2);
      watch.dispose();
      await vi.advanceTimersByTimeAsync(60_000);
      expect(progressRequests()).toHaveLength(2);
    });

    it.each(["sent", "merged"] as const)(
      "reconciles pending progress after a %s receipt across APIs",
      async (delivery) => {
        const pending = { ...RUNNING_ITEM, status: "pending" };
        const viewer: { status: string; items: { id: string; status: string }[] }[] = [];
        const single: { action: { id: string; status: string } | null }[] = [];
        const viewerWatch = client.agent.watch((snapshot) => viewer.push(snapshot));
        respond(hostPort, {
          id: requestIdOf(hostPort, "agent.v1.progress"),
          ok: true,
          result: { items: [pending] },
        });
        await vi.advanceTimersByTimeAsync(0);
        const singleWatch = client.agent.watch("a1", (snapshot) => single.push(snapshot));
        respond(hostPort, {
          id: requestIdOf(hostPort, "agent.v1.progress"),
          ok: true,
          result: { items: [pending] },
        });
        await vi.advanceTimersByTimeAsync(0);
        const request = client.agent.request("run_card", {});
        const staleRead = requestIdOf(hostPort, "agent.v1.progress");
        const progressBeforeReceipt = requestsWithMethod(hostPort, "agent.v1.progress").length;
        respond(hostPort, {
          id: requestIdOf(hostPort, "agent.v1.request"),
          ok: true,
          result: { actionId: "a1", delivery },
        });
        const receipt = await request;
        expect(viewer[viewer.length - 1].items[0].status).toBe("queued");
        expect(single[single.length - 1].action?.status).toBe("queued");
        const viewerRead = requestsWithMethod(hostPort, "agent.v1.progress")
          .slice(progressBeforeReceipt)
          .filter((message) => (message.params as { actionIds: string[] }).actionIds.length === 0)
          .at(-1);
        expect(viewerRead).toBeDefined();
        expect(viewerRead?.id).not.toBe(staleRead);
        const viewerUpdates = viewer.length;
        respond(hostPort, { id: viewerRead?.id, ok: true, result: { items: [pending] } });
        await vi.advanceTimersByTimeAsync(0);
        expect(viewer).toHaveLength(viewerUpdates + 1);
        expect(viewer[viewer.length - 1].items[0].status).toBe("queued");
        const progress = client.agent.progress(["a1"]);
        respond(hostPort, {
          id: requestIdOf(hostPort, "agent.v1.progress"),
          ok: true,
          result: { items: [pending] },
        });
        expect((await progress).items[0].status).toBe("queued");
        const receiptUpdates: { action: { status: string } | null }[] = [];
        const receiptWatch = receipt.watch((snapshot) => receiptUpdates.push(snapshot));
        respond(hostPort, {
          id: requestIdOf(hostPort, "agent.v1.progress"),
          ok: true,
          result: { items: [pending] },
        });
        await vi.advanceTimersByTimeAsync(0);
        expect(receiptUpdates[receiptUpdates.length - 1].action?.status).toBe("queued");
        receiptWatch.refresh();
        respond(hostPort, {
          id: requestIdOf(hostPort, "agent.v1.progress"),
          ok: true,
          result: { items: [RUNNING_ITEM] },
        });
        await vi.advanceTimersByTimeAsync(0);
        const afterConfirmation = client.agent.progress(["a1"]);
        respond(hostPort, {
          id: requestIdOf(hostPort, "agent.v1.progress"),
          ok: true,
          result: { items: [pending] },
        });
        expect((await afterConfirmation).items[0].status).toBe("queued");
        viewerWatch.dispose();
        singleWatch.dispose();
        receiptWatch.dispose();
      },
    );

    it("keeps a delivered correction when overlapping watches observe different progress", async () => {
      const pending = { ...RUNNING_ITEM, status: "pending" };
      const firstUpdates: { action: { status: string } | null }[] = [];
      const secondUpdates: { status: string; action: { status: string } | null }[] = [];
      const first = client.agent.watch("a1", (snapshot) => firstUpdates.push(snapshot));
      const firstRead = requestIdOf(hostPort, "agent.v1.progress");
      const second = client.agent.watch("a1", (snapshot) => secondUpdates.push(snapshot));
      const secondRead = requestIdOf(hostPort, "agent.v1.progress");
      respond(hostPort, { id: firstRead, ok: true, result: { items: [pending] } });
      respond(hostPort, { id: secondRead, ok: true, result: { items: [pending] } });
      await vi.advanceTimersByTimeAsync(0);

      const progressBeforeReceipt = requestsWithMethod(hostPort, "agent.v1.progress").length;
      const request = client.agent.request("run_card", {});
      respond(hostPort, {
        id: requestIdOf(hostPort, "agent.v1.request"),
        ok: true,
        result: { actionId: "a1", delivery: "sent" },
      });
      await request;
      expect(secondUpdates.at(-1)?.action?.status).toBe("queued");
      const refreshes = requestsWithMethod(hostPort, "agent.v1.progress").slice(
        progressBeforeReceipt,
      );
      expect(refreshes).toHaveLength(2);
      respond(hostPort, { id: refreshes[0].id, ok: true, result: { items: [RUNNING_ITEM] } });
      await vi.advanceTimersByTimeAsync(0);
      expect(firstUpdates.at(-1)?.action?.status).toBe("running");

      const beforeReemit = secondUpdates.length;
      hostPort.postMessage({ v: 1, kind: "event", event: "agent.starting", starting: true });
      hostPort.postMessage({ v: 1, kind: "event", event: "agent.starting", starting: false });
      await vi.advanceTimersByTimeAsync(0);
      expect(secondUpdates).toHaveLength(beforeReemit + 1);
      expect(secondUpdates.at(-1)).toMatchObject({
        status: "loading",
        action: { status: "queued" },
      });
      first.dispose();
      second.dispose();
    });

    it("keeps pending progress for a starting receipt", async () => {
      const updates: { items: { status: string }[] }[] = [];
      const watch = client.agent.watch((snapshot) => updates.push(snapshot));
      const request = client.agent.request("run_card", {});
      respond(hostPort, {
        id: requestIdOf(hostPort, "agent.v1.request"),
        ok: true,
        result: { actionId: "a1", delivery: "starting" },
      });
      await request;
      respond(hostPort, {
        id: requestIdOf(hostPort, "agent.v1.progress"),
        ok: true,
        result: { items: [{ ...RUNNING_ITEM, status: "pending" }] },
      });
      await vi.advanceTimersByTimeAsync(0);
      expect(updates[updates.length - 1].items[0].status).toBe("pending");
      watch.dispose();
    });

    it("keeps the correction when an action finishes unreported", async () => {
      const status = "finished_unreported";
      const request = client.agent.request("run_card", {});
      respond(hostPort, {
        id: requestIdOf(hostPort, "agent.v1.request"),
        ok: true,
        result: { actionId: "a1", delivery: "sent" },
      });
      await request;
      const confirmed = client.agent.progress(["a1"]);
      respond(hostPort, {
        id: requestIdOf(hostPort, "agent.v1.progress"),
        ok: true,
        result: { items: [{ ...RUNNING_ITEM, status }] },
      });
      expect((await confirmed).items[0].status).toBe(status);
      const later = client.agent.progress(["a1"]);
      respond(hostPort, {
        id: requestIdOf(hostPort, "agent.v1.progress"),
        ok: true,
        result: { items: [{ ...RUNNING_ITEM, status: "pending" }] },
      });
      expect((await later).items[0].status).toBe("queued");
    });

    it("expires the sent-receipt correction", async () => {
      const request = client.agent.request("run_card", {});
      respond(hostPort, {
        id: requestIdOf(hostPort, "agent.v1.request"),
        ok: true,
        result: { actionId: "a1", delivery: "sent" },
      });
      await request;
      vi.setSystemTime(Date.now() + 60_001);
      const progress = client.agent.progress(["a1"]);
      respond(hostPort, {
        id: requestIdOf(hostPort, "agent.v1.progress"),
        ok: true,
        result: { items: [{ ...RUNNING_ITEM, status: "pending" }] },
      });
      expect((await progress).items[0].status).toBe("pending");
    });

    it("bounds remembered sent receipts", async () => {
      await Array.from({ length: 101 }, (_, index) => index).reduce(async (previous, index) => {
        await previous;
        const request = client.agent.request("run_card", {});
        respond(hostPort, {
          id: requestIdOf(hostPort, "agent.v1.request"),
          ok: true,
          result: { actionId: `a${index}`, delivery: "sent" },
        });
        await request;
      }, Promise.resolve());
      const progress = client.agent.progress(["a0", "a100"]);
      respond(hostPort, {
        id: requestIdOf(hostPort, "agent.v1.progress"),
        ok: true,
        result: {
          items: [
            { ...RUNNING_ITEM, id: "a0", status: "pending" },
            { ...RUNNING_ITEM, id: "a100", status: "pending" },
          ],
        },
      });
      expect((await progress).items.map((item) => item.status)).toEqual(["pending", "queued"]);
    });

    it("refreshes all action watches before clearing session starting", async () => {
      const actionSnapshots: { status: string; items: { status: string }[] }[] = [];
      const watch = client.agent.watch((snapshot) => actionSnapshots.push(snapshot));
      const pending = { ...RUNNING_ITEM, status: "pending" };
      respond(hostPort, {
        id: requestIdOf(hostPort, "agent.v1.progress"),
        ok: true,
        result: { items: [pending] },
      });
      await vi.advanceTimersByTimeAsync(0);
      const single = client.agent.watch("a1", () => undefined);
      respond(hostPort, {
        id: requestIdOf(hostPort, "agent.v1.progress"),
        ok: true,
        result: { items: [pending] },
      });
      await vi.advanceTimersByTimeAsync(0);
      hostPort.postMessage({ v: 1, kind: "event", event: "agent.starting", starting: true });
      await vi.advanceTimersByTimeAsync(0);
      hostPort.postMessage({ v: 1, kind: "event", event: "agent.starting", starting: false });
      await vi.advanceTimersByTimeAsync(0);
      expect(client.agent.starting()).toBe(true);
      await expect(client.agent.request("run_card", {})).rejects.toMatchObject({
        code: "UNAVAILABLE",
      });
      expect(requestsWithMethod(hostPort, "agent.v1.request")).toHaveLength(0);
      expect(actionSnapshots.map((snapshot) => snapshot.status)).toEqual([
        "loading",
        "live",
        "loading",
      ]);
      expect(actionSnapshots[actionSnapshots.length - 1].items[0].status).toBe("pending");
      const requests = progressRequestsOn(hostPort).slice(-2) as { id: string }[];
      expect(requests).toHaveLength(2);
      respond(hostPort, { id: requests[0].id, ok: true, result: { items: [pending] } });
      await vi.advanceTimersByTimeAsync(0);
      expect(client.agent.starting()).toBe(true);
      expect(actionSnapshots[actionSnapshots.length - 1].items[0].status).toBe("pending");
      respond(hostPort, { id: requests[1].id, ok: true, result: { items: [pending] } });
      await vi.advanceTimersByTimeAsync(0);
      expect(client.agent.starting()).toBe(false);
      expect(actionSnapshots.filter((snapshot) => snapshot.status === "live")).toHaveLength(2);
      watch.dispose();
      single.dispose();
    });

    it("waits for a watch added while session-start refresh is in flight", async () => {
      const first = client.agent.watch(() => undefined);
      hostPort.postMessage({ v: 1, kind: "event", event: "agent.starting", starting: true });
      hostPort.postMessage({ v: 1, kind: "event", event: "agent.starting", starting: false });
      await vi.advanceTimersByTimeAsync(0);
      const firstRead = requestIdOf(hostPort, "agent.v1.progress");
      const beforeAdded = progressRequestsOn(hostPort).length;
      const addedSnapshots: string[] = [];
      const added = client.agent.watch("a1", (snapshot) => addedSnapshots.push(snapshot.status));
      expect(progressRequestsOn(hostPort).slice(beforeAdded)).toHaveLength(1);
      expect(addedSnapshots).toEqual(["loading"]);
      const addedRead = requestIdOf(hostPort, "agent.v1.progress");
      respond(hostPort, { id: firstRead, ok: true, result: { items: [] } });
      await vi.advanceTimersByTimeAsync(0);
      expect(client.agent.starting()).toBe(true);
      respond(hostPort, { id: addedRead, ok: true, result: { items: [RUNNING_ITEM] } });
      await vi.advanceTimersByTimeAsync(0);
      expect(client.agent.starting()).toBe(false);
      expect(addedSnapshots).toEqual(["loading", "live"]);
      first.dispose();
      added.dispose();
    });

    it("releases the starting guard when a refreshed watch errors or is disposed", async () => {
      const watch = client.agent.watch(() => undefined);
      hostPort.postMessage({ v: 1, kind: "event", event: "agent.starting", starting: true });
      hostPort.postMessage({ v: 1, kind: "event", event: "agent.starting", starting: false });
      await vi.advanceTimersByTimeAsync(0);
      expect(client.agent.starting()).toBe(true);
      respond(hostPort, {
        id: requestIdOf(hostPort, "agent.v1.progress"),
        ok: false,
        error: { code: "UNAVAILABLE", message: "down" },
      });
      await vi.advanceTimersByTimeAsync(0);
      expect(client.agent.starting()).toBe(false);
      hostPort.postMessage({ v: 1, kind: "event", event: "agent.starting", starting: true });
      hostPort.postMessage({ v: 1, kind: "event", event: "agent.starting", starting: false });
      await vi.advanceTimersByTimeAsync(0);
      watch.dispose();
      expect(client.agent.starting()).toBe(false);
    });

    it("preserves cancellation for an action while the session is starting", async () => {
      hostPort.postMessage({ v: 1, kind: "event", event: "agent.starting", starting: true });
      await vi.advanceTimersByTimeAsync(0);
      const controller = new AbortController();
      controller.abort();
      await expect(
        client.agent.request("run_card", {}, { signal: controller.signal }),
      ).rejects.toMatchObject({ code: "CANCELLED" });
      expect(requestsWithMethod(hostPort, "agent.v1.request")).toHaveLength(0);
      client.dispose();
      await expect(client.agent.request("run_card", {})).rejects.toMatchObject({
        code: "DISPOSED",
      });
    });

    it("bounds the starting guard even when a new watch arrives near the deadline", async () => {
      const first = client.agent.watch(() => undefined);
      hostPort.postMessage({ v: 1, kind: "event", event: "agent.starting", starting: true });
      hostPort.postMessage({ v: 1, kind: "event", event: "agent.starting", starting: false });
      await vi.advanceTimersByTimeAsync(14_000);
      const added = client.agent.watch("a1", () => undefined);
      expect(client.agent.starting()).toBe(true);
      await vi.advanceTimersByTimeAsync(SPACE_LIMITS.defaultDeadlineMs - 14_000);
      expect(client.agent.starting()).toBe(false);
      first.dispose();
      added.dispose();
    });

    it("does not clear a newer session start when an older refresh finishes", async () => {
      const watch = client.agent.watch(() => undefined);
      hostPort.postMessage({ v: 1, kind: "event", event: "agent.starting", starting: true });
      hostPort.postMessage({ v: 1, kind: "event", event: "agent.starting", starting: false });
      await vi.advanceTimersByTimeAsync(0);
      const old = requestIdOf(hostPort, "agent.v1.progress");
      hostPort.postMessage({ v: 1, kind: "event", event: "agent.starting", starting: true });
      await vi.advanceTimersByTimeAsync(0);
      respond(hostPort, { id: old, ok: true, result: { items: [] } });
      await vi.advanceTimersByTimeAsync(0);
      expect(client.agent.starting()).toBe(true);
      hostPort.postMessage({ v: 1, kind: "event", event: "agent.starting", starting: false });
      await vi.advanceTimersByTimeAsync(0);
      respond(hostPort, {
        id: requestIdOf(hostPort, "agent.v1.progress"),
        ok: true,
        result: { items: [] },
      });
      await vi.advanceTimersByTimeAsync(0);
      expect(client.agent.starting()).toBe(false);
      watch.dispose();
    });

    it("keeps one poll running when its listener refreshes the watch", async () => {
      const progressRequests = () =>
        (hostPort.peer?.posted ?? []).filter(
          (message) =>
            typeof message === "object" &&
            message !== null &&
            "method" in message &&
            message.method === "agent.v1.progress",
        );
      let refreshed = false;
      let watch: { refresh: () => void; dispose: () => void } | null = null;
      watch = client.agent.watch(
        (snapshot) => {
          if (snapshot.status === "live" && !refreshed) {
            refreshed = true;
            watch?.refresh();
          }
        },
        { intervalMs: 3_000 },
      );
      respond(hostPort, {
        id: lastRequestId(hostPort),
        ok: true,
        result: { items: [RUNNING_ITEM] },
      });
      await vi.advanceTimersByTimeAsync(0);
      // The listener's refresh asked again; that answer is still on its way.
      expect(progressRequests()).toHaveLength(2);
      await vi.advanceTimersByTimeAsync(10_000);
      expect(progressRequests()).toHaveLength(2);

      respond(hostPort, {
        id: lastRequestId(hostPort),
        ok: true,
        result: { items: [RUNNING_ITEM] },
      });
      await vi.advanceTimersByTimeAsync(3_000);
      expect(progressRequests()).toHaveLength(3);
      watch.dispose();
    });

    describe("cadence while no action is open", () => {
      const progressRequests = () => progressRequestsOn(hostPort);
      const answer = async (items: unknown[]) => {
        respond(hostPort, { id: lastRequestId(hostPort), ok: true, result: { items } });
        await vi.advanceTimersByTimeAsync(0);
      };

      it("checks the viewer's progress every 30 s while none is open, and at the requested cadence once one is", async () => {
        const watch = client.agent.watch(() => undefined, { intervalMs: 3_000 });
        await answer([]);
        expect(progressRequests()).toHaveLength(1);

        await vi.advanceTimersByTimeAsync(29_000);
        expect(progressRequests()).toHaveLength(1);
        await vi.advanceTimersByTimeAsync(1_000);
        expect(progressRequests()).toHaveLength(2);

        // An action seen open brings the requested cadence back.
        await answer([RUNNING_ITEM]);
        await vi.advanceTimersByTimeAsync(3_000);
        expect(progressRequests()).toHaveLength(3);

        // Once it has finished, the watch goes back to the idle cadence.
        await answer([{ ...RUNNING_ITEM, status: "done" }]);
        await vi.advanceTimersByTimeAsync(3_000);
        expect(progressRequests()).toHaveLength(3);
        await vi.advanceTimersByTimeAsync(27_000);
        expect(progressRequests()).toHaveLength(4);
        watch.dispose();
      });

      it("brings the requested cadence back at once when this page queues an action", async () => {
        const watch = client.agent.watch(() => undefined, { intervalMs: 3_000 });
        await answer([]);
        expect(progressRequests()).toHaveLength(1);

        // The watch polls while the request is still waiting for its response.
        const request = client.agent.request("run_card", {});
        expect(progressRequests()).toHaveLength(2);
        respond(hostPort, {
          id: requestIdOf(hostPort, "agent.v1.request"),
          ok: true,
          result: { actionId: "a1", delivery: "sent" },
        });
        await request;
        // The receipt refreshes the watch again to reconcile a preceding snapshot.
        expect(progressRequests()).toHaveLength(3);
        await answer([RUNNING_ITEM]);
        await vi.advanceTimersByTimeAsync(3_000);
        expect(progressRequests()).toHaveLength(4);
        watch.dispose();
      });

      it("wakes the viewer's watch when the server accepted a request whose response failed", async () => {
        const watch = client.agent.watch(() => undefined, { intervalMs: 3_000 });
        await answer([]);

        const request = client.agent.request("run_card", {});
        expect(progressRequests()).toHaveLength(2);
        respond(hostPort, {
          id: requestIdOf(hostPort, "agent.v1.request"),
          ok: false,
          error: { code: "UNAVAILABLE", message: "connection lost" },
        });
        await expect(request).rejects.toMatchObject({ code: "UNAVAILABLE" });

        await answer([RUNNING_ITEM]);
        await vi.advanceTimersByTimeAsync(3_000);
        expect(progressRequests()).toHaveLength(3);
        watch.dispose();
      });

      it("holds the requested cadence for a bounded window after a request, then returns to idle", async () => {
        const watch = client.agent.watch(() => undefined, { intervalMs: 3_000 });
        await answer([]);
        const request = client.agent.request("run_card", {});
        respond(hostPort, {
          id: requestIdOf(hostPort, "agent.v1.request"),
          ok: true,
          result: { actionId: "a1", delivery: "sent" },
        });
        await request;
        // The receipt refreshes once; an empty answer still keeps the requested cadence.
        await answer([]);
        await vi.advanceTimersByTimeAsync(3_000);
        expect(progressRequests()).toHaveLength(4);

        // Answers at 3 s to 57 s each schedule the next poll 3 s later, all inside the 60 s window.
        const withinWindow = Array.from({ length: 19 }, () => 0);
        await withinWindow.reduce(async (previous) => {
          await previous;
          const before = progressRequests().length;
          await answer([]);
          await vi.advanceTimersByTimeAsync(3_000);
          expect(progressRequests()).toHaveLength(before + 1);
        }, Promise.resolve());

        // Answered at 60 s the window has closed, so the next poll waits for the idle cadence.
        await answer([]);
        const before = progressRequests().length;
        await vi.advanceTimersByTimeAsync(3_000);
        expect(progressRequests()).toHaveLength(before);
        await vi.advanceTimersByTimeAsync(27_000);
        expect(progressRequests()).toHaveLength(before + 1);
        watch.dispose();
      });

      it("keeps the requested cadence for a watch created right after an unawaited request", async () => {
        const request = client.agent.request("run_card", {});
        const watch = client.agent.watch(() => undefined, { intervalMs: 3_000 });
        respond(hostPort, {
          id: requestIdOf(hostPort, "agent.v1.request"),
          ok: true,
          result: { actionId: "a1", delivery: "sent" },
        });
        await request;
        // The receipt refreshes the first read; an empty answer keeps the requested cadence.
        await answer([]);
        await vi.advanceTimersByTimeAsync(3_000);
        expect(progressRequests()).toHaveLength(3);
        watch.dispose();
      });

      it("keeps the requested cadence until every watched action has settled", async () => {
        const watch = client.agent.watch(() => undefined, {
          actionIds: ["a1", "a2"],
          intervalMs: 3_000,
        });
        // a2 is not in the answer yet, so it counts as open.
        await answer([{ id: "a1", status: "done" }]);
        await vi.advanceTimersByTimeAsync(3_000);
        expect(progressRequests()).toHaveLength(2);

        await answer([
          { id: "a1", status: "done" },
          { id: "a2", status: "running" },
        ]);
        await vi.advanceTimersByTimeAsync(3_000);
        expect(progressRequests()).toHaveLength(3);

        await answer([
          { id: "a1", status: "done" },
          { id: "a2", status: "failed" },
        ]);
        await vi.advanceTimersByTimeAsync(3_000);
        expect(progressRequests()).toHaveLength(3);
        await vi.advanceTimersByTimeAsync(27_000);
        expect(progressRequests()).toHaveLength(4);
        watch.dispose();
      });

      it.each([["not_found"], ["a status a newer server reports"]])(
        "treats a watched action reported as %s as finished",
        async (status) => {
          const watch = client.agent.watch(() => undefined, {
            actionIds: ["a1"],
            intervalMs: 3_000,
          });
          await answer([{ id: "a1", status }]);
          await vi.advanceTimersByTimeAsync(3_000);
          expect(progressRequests()).toHaveLength(1);
          await vi.advanceTimersByTimeAsync(27_000);
          expect(progressRequests()).toHaveLength(2);
          watch.dispose();
        },
      );

      it("keeps the requested cadence for an action watched by id until that action settles", async () => {
        const watch = client.agent.watch(() => undefined, { actionIds: ["a1"], intervalMs: 3_000 });
        // An action the answer does not name yet counts as open.
        await answer([]);
        await vi.advanceTimersByTimeAsync(3_000);
        expect(progressRequests()).toHaveLength(2);

        await answer([{ ...RUNNING_ITEM, status: "failed" }]);
        await vi.advanceTimersByTimeAsync(3_000);
        expect(progressRequests()).toHaveLength(2);
        await vi.advanceTimersByTimeAsync(27_000);
        expect(progressRequests()).toHaveLength(3);
        watch.dispose();
      });

      it("delivers an action read that was outstanding across a hide and show, without sending another", async () => {
        const visibleDocument = {
          visibilityState: "visible",
          listeners: [] as (() => void)[],
          addEventListener(type: string, listener: () => void) {
            if (type === "visibilitychange") this.listeners.push(listener);
          },
        };
        const runtime = await connected(
          loadRuntime({ document: visibleDocument as unknown as Document }),
        );
        const readSnapshots: { status: string; items: unknown[] }[] = [];
        const watch = runtime.client.agent.watch((snapshot) => readSnapshots.push(snapshot), {
          actionIds: ["a1"],
        });
        const readId = requestIdOf(runtime.hostPort, "agent.v1.progress");
        const sentBefore = requestsWithMethod(runtime.hostPort, "agent.v1.progress").length;

        visibleDocument.visibilityState = "hidden";
        visibleDocument.listeners.forEach((listener) => listener());
        visibleDocument.visibilityState = "visible";
        visibleDocument.listeners.forEach((listener) => listener());
        await vi.advanceTimersByTimeAsync(0);
        expect(requestsWithMethod(runtime.hostPort, "agent.v1.progress")).toHaveLength(sentBefore);

        respond(runtime.hostPort, { id: readId, ok: true, result: { items: [ITEM] } });
        await vi.advanceTimersByTimeAsync(0);
        expect(readSnapshots.at(-1)).toMatchObject({ status: "live" });
        expect(readSnapshots.at(-1)?.items).toEqual([ITEM]);
        watch.dispose();
      });

      it("delivers a collection read that answers while the page is hidden", async () => {
        const hiddenLater = {
          visibilityState: "visible",
          listeners: [] as (() => void)[],
          addEventListener(type: string, listener: () => void) {
            if (type === "visibilitychange") this.listeners.push(listener);
          },
        };
        const runtime = await connected(
          loadRuntime({ document: hiddenLater as unknown as Document }),
        );
        const cardSnapshots: { items: { id: string }[] }[] = [];
        runtime.client.data
          .collection("cards")
          .watch((snapshot) => cardSnapshots.push(snapshot), { intervalMs: 1_000 });
        await answerChangeCheck(runtime.hostPort);
        const readId = outstandingRequestId(runtime.hostPort, "data.v1.list");
        const readsBefore = requestsWithMethod(runtime.hostPort, "data.v1.list").length;

        hiddenLater.visibilityState = "hidden";
        hiddenLater.listeners.forEach((listener) => listener());
        respond(runtime.hostPort, {
          id: readId,
          ok: true,
          result: { items: [{ id: "card-2", version: "1", value: {} }], nextCursor: null },
        });
        await vi.advanceTimersByTimeAsync(0);

        expect(cardSnapshots.at(-1)?.items.map((item) => item.id)).toEqual(["card-2"]);
        expect(requestsWithMethod(runtime.hostPort, "data.v1.list")).toHaveLength(readsBefore);
      });

      it("delivers a successful action read that answers while the page is hidden", async () => {
        const hiddenLater = {
          visibilityState: "visible",
          listeners: [] as (() => void)[],
          addEventListener(type: string, listener: () => void) {
            if (type === "visibilitychange") this.listeners.push(listener);
          },
        };
        const runtime = await connected(
          loadRuntime({ document: hiddenLater as unknown as Document }),
        );
        const readSnapshots: { status: string; items: unknown[] }[] = [];
        const watch = runtime.client.agent.watch((snapshot) => readSnapshots.push(snapshot), {
          actionIds: ["a1"],
        });
        const readId = requestIdOf(runtime.hostPort, "agent.v1.progress");
        const sentBefore = requestsWithMethod(runtime.hostPort, "agent.v1.progress").length;

        hiddenLater.visibilityState = "hidden";
        hiddenLater.listeners.forEach((listener) => listener());
        respond(runtime.hostPort, { id: readId, ok: true, result: { items: [ITEM] } });
        await vi.advanceTimersByTimeAsync(0);

        expect(readSnapshots.at(-1)?.items).toEqual([ITEM]);
        expect(requestsWithMethod(runtime.hostPort, "agent.v1.progress")).toHaveLength(sentBefore);
        watch.dispose();
      });

      it("sends no action read while the tab is hidden, and reads at once when it shows", async () => {
        const hiddenDocument = {
          visibilityState: "hidden",
          listeners: [] as (() => void)[],
          addEventListener(type: string, listener: () => void) {
            if (type === "visibilitychange") this.listeners.push(listener);
          },
        };
        const hidden = loadRuntime({ document: hiddenDocument as unknown as Document });
        const { client: hiddenClient, hostPort: hiddenPort } = await connected(hidden);
        const watch = hiddenClient.agent.watch(() => undefined, { intervalMs: 3_000 });

        await vi.advanceTimersByTimeAsync(10 * 60_000);
        expect(progressRequestsOn(hiddenPort)).toHaveLength(0);

        hiddenDocument.visibilityState = "visible";
        hiddenDocument.listeners.forEach((listener) => listener());
        await vi.advanceTimersByTimeAsync(0);
        expect(progressRequestsOn(hiddenPort)).toHaveLength(1);
        watch.dispose();
      });
    });

    interface WatchedAction {
      status: string;
      action: unknown;
    }
    const ITEM = { id: "a1", status: "done", reason: null, summary: "Done", sessionId: null };

    it.each([
      [
        "watch(listener, { actionIds })",
        (c: OmnigentClient, l: (snapshot: WatchedAction) => void) =>
          c.agent.watch(l, { actionIds: ["a1"] }),
      ],
      [
        "watch(actionId, listener)",
        (c: OmnigentClient, l: (snapshot: WatchedAction) => void) => c.agent.watch("a1", l),
      ],
      [
        "watch(listener, actionId)",
        (c: OmnigentClient, l: (snapshot: WatchedAction) => void) => c.agent.watch(l, "a1"),
      ],
      [
        "watch(receipt, listener)",
        (c: OmnigentClient, l: (snapshot: WatchedAction) => void) =>
          c.agent.watch({ actionId: "a1", delivery: "sent" } as OmnigentActionReceipt, l),
      ],
      [
        "watch(listener, { actionId })",
        (c: OmnigentClient, l: (snapshot: WatchedAction) => void) =>
          c.agent.watch(l, { actionId: "a1" }),
      ],
    ])("follows one action with %s, with that action on the snapshot", async (_form, start) => {
      const updates: WatchedAction[] = [];
      const watch = start(client, (snapshot) => updates.push(snapshot)) as { dispose: () => void };

      expect(lastFrameMessage(hostPort)).toMatchObject({
        method: "agent.v1.progress",
        params: { actionIds: ["a1"] },
      });
      respond(hostPort, { id: lastRequestId(hostPort), ok: true, result: { items: [ITEM] } });
      await vi.advanceTimersByTimeAsync(0);
      expect(updates.map((update) => update.status)).toEqual(["loading", "live"]);
      expect(updates[1].action).toEqual(ITEM);
      watch.dispose();
    });

    it("follows the action a receipt names through receipt.watch", async () => {
      const request = client.agent.request("run_card", {});
      respond(hostPort, {
        id: lastRequestId(hostPort),
        ok: true,
        result: { actionId: "a1", delivery: "sent" },
      });
      const receipt = await request;

      const watch = receipt.watch(() => undefined);

      expect(lastFrameMessage(hostPort)).toMatchObject({
        method: "agent.v1.progress",
        params: { actionIds: ["a1"] },
      });
      watch.dispose();
    });

    it("sends one key per logical request, and the caller's key on a retry", async () => {
      const sentKey = () =>
        (lastFrameMessage(hostPort) as { params: { operationId?: unknown } }).params.operationId;
      const first = client.agent.request("run_card", {});
      const firstKey = sentKey();
      respond(hostPort, { id: lastRequestId(hostPort), ok: true, result: { actionId: "a1" } });
      await first;
      const second = client.agent.request("run_card", {});
      const secondKey = sentKey();
      respond(hostPort, { id: lastRequestId(hostPort), ok: true, result: { actionId: "a2" } });
      await second;
      expect(typeof firstKey).toBe("string");
      expect(secondKey).not.toBe(firstKey);

      // A timed-out request names its key, so asking again with it is the same request.
      const timedOut = client.agent.request("run_card", {}, { timeoutMs: 100 });
      const key = sentKey();
      const failure = timedOut.catch((error: unknown) => error);
      await vi.advanceTimersByTimeAsync(150);
      expect(await failure).toMatchObject({ code: "DEADLINE_EXCEEDED", operationId: key });
      const retry = client.agent.request("run_card", {}, { idempotencyKey: String(key) });
      expect(sentKey()).toBe(key);
      respond(hostPort, { id: lastRequestId(hostPort), ok: true, result: { actionId: "a3" } });
      await retry;
    });

    it("explains the call and snapshot shape when watch is used without a listener", () => {
      expect(() => callUntyped(client.agent.watch, client.agent, ["a1"])).toThrow(
        /client\.agent\.watch\(function \(snapshot\).*actionIds.*items holds one/,
      );
      expect(() =>
        callUntyped(client.data.collection("cards").watch, client.data.collection("cards"), []),
      ).toThrow(/collection\.watch\(function \(snapshot\)/);
    });
  });
});

// The injected SDK runs against a real DOM; each case asserts the controls it changes.
describe("omnigent SDK pending input", () => {
  const SESSIONS_CONTEXT: SpaceInitContext = { ...CONTEXT, capabilities: ["sessions.read"] };
  const waiting = { sessionId: "s1", kind: "permission", count: 2, since: 1700000000 };
  const NO_CHANGE = { answeredSessionIds: [] };

  it("tells each listener which sessions the viewer answered", async () => {
    const runtime = loadRuntime();
    const { hostPort, client } = await connected(runtime, SESSIONS_CONTEXT);
    const listener = vi.fn();
    client.sessions.onPendingInputChange(listener);
    await vi.waitFor(() =>
      expect(lastFrameMessage(hostPort)).toMatchObject({ method: "sessions.v1.pendingInput" }),
    );
    respond(hostPort, { id: lastRequestId(hostPort), ok: true, result: { items: [waiting] } });
    await vi.waitFor(() => expect(listener).toHaveBeenCalledWith([waiting], NO_CHANGE));
    hostPort.postMessage({
      v: 1,
      kind: "event",
      event: "sessions.pendingInput",
      items: [],
      answered: ["s1"],
    });
    await vi.waitFor(() =>
      expect(listener).toHaveBeenLastCalledWith([], { answeredSessionIds: ["s1"] }),
    );
  });

  it("subscribes once, hands every listener the host's reports, and stops calling after unsubscribe", async () => {
    const runtime = loadRuntime();
    const { hostPort, client } = await connected(runtime, SESSIONS_CONTEXT);
    const first = vi.fn();
    const second = vi.fn();

    const stopFirst = client.sessions.onPendingInputChange(first);
    client.sessions.onPendingInputChange(second);
    await vi.waitFor(() =>
      expect(lastFrameMessage(hostPort)).toMatchObject({
        method: "sessions.v1.pendingInput",
        params: { subscribe: true },
      }),
    );
    expect(
      requestsOn(hostPort, 0).filter((sent) => JSON.stringify(sent).includes("pendingInput")),
    ).toHaveLength(1);
    respond(hostPort, { id: lastRequestId(hostPort), ok: true, result: { items: [waiting] } });
    await vi.waitFor(() => expect(second).toHaveBeenCalledWith([waiting], NO_CHANGE));
    expect(first).toHaveBeenCalledWith([waiting], NO_CHANGE);

    stopFirst();
    hostPort.postMessage({ v: 1, kind: "event", event: "sessions.pendingInput", items: [] });
    await vi.waitFor(() => expect(second).toHaveBeenLastCalledWith([], NO_CHANGE));
    expect(first).toHaveBeenCalledTimes(1);
  });

  describe("while the viewer decides whether to let the space see their sessions", () => {
    beforeEach(() => {
      vi.useFakeTimers();
    });
    afterEach(() => {
      vi.useRealTimers();
    });

    it("holds a session call's deadline until the decision, then runs it from a full deadline", async () => {
      const runtime = loadRuntime();
      const { hostPort, client } = await connected(runtime, SESSIONS_CONTEXT);
      let outcome = "pending";
      client.sessions.list({ limit: 5 }, { timeoutMs: 1_000 }).then(
        () => {
          outcome = "listed";
        },
        (error: { code: string }) => {
          outcome = error.code;
        },
      );
      await vi.advanceTimersByTimeAsync(0);

      hostPort.postMessage({ v: 1, kind: "event", event: "sessions.consent", pending: true });
      await vi.advanceTimersByTimeAsync(5_000);
      expect(outcome).toBe("pending");

      hostPort.postMessage({ v: 1, kind: "event", event: "sessions.consent", pending: false });
      await vi.advanceTimersByTimeAsync(999);
      expect(outcome).toBe("pending");
      await vi.advanceTimersByTimeAsync(1);
      expect(outcome).toBe("DEADLINE_EXCEEDED");
    });

    it("keeps a session call that starts meanwhile without a deadline until the decision", async () => {
      const runtime = loadRuntime();
      const { hostPort, client } = await connected(runtime, SESSIONS_CONTEXT);
      hostPort.postMessage({ v: 1, kind: "event", event: "sessions.consent", pending: true });
      let outcome = "pending";
      client.sessions.list({ limit: 5 }, { timeoutMs: 1_000 }).then(
        () => {
          outcome = "listed";
        },
        (error: { code: string }) => {
          outcome = error.code;
        },
      );
      await vi.advanceTimersByTimeAsync(5_000);
      expect(outcome).toBe("pending");

      hostPort.postMessage({ v: 1, kind: "event", event: "sessions.consent", pending: false });
      await vi.advanceTimersByTimeAsync(1_000);
      expect(outcome).toBe("DEADLINE_EXCEEDED");
    });

    it.each(["summary", "list", "forProject"] as const)(
      "holds a tickets.%s call's deadline, started before or during the decision",
      async (method) => {
        const runtime = loadRuntime();
        const { hostPort, client } = await connected(runtime, {
          ...CONTEXT,
          capabilities: ["tickets.read"],
          ticketsAvailable: true,
        });
        const outcomes = { before: "pending", during: "pending" };
        const start = (key: "before" | "during") =>
          (method === "summary"
            ? client.tickets.summary({ timeoutMs: 1_000 })
            : method === "list"
              ? client.tickets.list({}, { timeoutMs: 1_000 })
              : client.tickets.forProject("project-2").list({}, { timeoutMs: 1_000 })
          ).then(
            () => {
              outcomes[key] = "read";
            },
            (error: { code: string }) => {
              outcomes[key] = error.code;
            },
          );

        start("before");
        await vi.advanceTimersByTimeAsync(0);
        hostPort.postMessage({ v: 1, kind: "event", event: "sessions.consent", pending: true });
        await vi.advanceTimersByTimeAsync(0);
        start("during");
        // Well past the ordinary deadline, both still wait for the viewer.
        await vi.advanceTimersByTimeAsync(20_000);
        expect(outcomes).toEqual({ before: "pending", during: "pending" });

        hostPort.postMessage({ v: 1, kind: "event", event: "sessions.consent", pending: false });
        await vi.advanceTimersByTimeAsync(1_000);
        expect(outcomes).toEqual({ before: "DEADLINE_EXCEEDED", during: "DEADLINE_EXCEEDED" });
      },
    );

    it("does not hold a data call's deadline", async () => {
      const runtime = loadRuntime();
      const { hostPort, client } = await connected(runtime);
      hostPort.postMessage({ v: 1, kind: "event", event: "sessions.consent", pending: true });
      let outcome = "pending";
      client.data
        .collection("cards")
        .get("c1", { timeoutMs: 1_000 })
        .then(
          () => {
            outcome = "read";
          },
          (error: { code: string }) => {
            outcome = error.code;
          },
        );
      await vi.advanceTimersByTimeAsync(1_000);
      expect(outcome).toBe("DEADLINE_EXCEEDED");
    });
  });

  it("never hands a listener an older report after a newer one", async () => {
    const runtime = loadRuntime();
    const { hostPort, client } = await connected(runtime, SESSIONS_CONTEXT);
    client.sessions.onPendingInputChange(() => undefined);
    await vi.waitFor(() =>
      expect(lastFrameMessage(hostPort)).toMatchObject({ method: "sessions.v1.pendingInput" }),
    );
    respond(hostPort, { id: lastRequestId(hostPort), ok: true, result: { items: [waiting] } });
    await new Promise((resolve) => {
      setTimeout(resolve, 0);
    });

    // A listener added now gets the current report on the next tick, unless a newer one comes first.
    const late = vi.fn();
    client.sessions.onPendingInputChange(late);
    hostPort.postMessage({ v: 1, kind: "event", event: "sessions.pendingInput", items: [] });
    await vi.waitFor(() => expect(late).toHaveBeenCalledWith([], NO_CHANGE));
    await new Promise((resolve) => {
      setTimeout(resolve, 5);
    });

    expect(late.mock.calls).toEqual([[[], NO_CHANGE]]);
  });

  it("tells onError when the viewer did not allow it", async () => {
    // What the runtime throws from a timer (a subscriber's failing handler) lands here.
    const uncaught: unknown[] = [];
    const frameSetTimeout = ((handler: () => void, ms?: number) =>
      setTimeout(() => {
        try {
          handler();
        } catch (error) {
          uncaught.push(error);
        }
      }, ms)) as typeof setTimeout;
    const runtime = loadRuntime({ setTimeout: frameSetTimeout });
    const { hostPort, client } = await connected(runtime, SESSIONS_CONTEXT);
    const listener = vi.fn();
    const onError = vi.fn();

    // The first subscriber's handler throws; the second still hears the failure.
    const thrown = new Error("handler bug");
    const failing = vi.fn(() => {
      throw thrown;
    });
    client.sessions.onPendingInputChange(vi.fn(), failing);
    client.sessions.onPendingInputChange(listener, onError);
    await vi.waitFor(() =>
      expect(lastFrameMessage(hostPort)).toMatchObject({ method: "sessions.v1.pendingInput" }),
    );
    respond(hostPort, {
      id: lastRequestId(hostPort),
      ok: false,
      error: { code: "PERMISSION_DENIED", message: "Not allowed" },
    });

    await vi.waitFor(() =>
      expect(onError).toHaveBeenCalledWith(expect.objectContaining({ code: "PERMISSION_DENIED" })),
    );
    expect(failing).toHaveBeenCalled();
    expect(listener).not.toHaveBeenCalled();
    await vi.waitFor(() => expect(uncaught).toEqual([thrown]));
  });

  it("sends only the session and the anchor's box, and resolves when the host says it closed", async () => {
    const runtime = loadRuntime();
    const { hostPort, client } = await connected(runtime, SESSIONS_CONTEXT);
    const anchor = {
      getBoundingClientRect: () => ({ left: 4, top: 8, width: 60, height: 20 }),
    } as unknown as Element;

    const shown = client.sessions.showPendingInput("s1", { anchor });
    await vi.waitFor(() =>
      expect(lastFrameMessage(hostPort)).toMatchObject({ method: "sessions.v1.showPendingInput" }),
    );
    // Nothing about the prompt or an answer goes either way: just whose UI, and beside what.
    expect((lastFrameMessage(hostPort) as { params: unknown }).params).toEqual({
      sessionId: "s1",
      rect: { x: 4, y: 8, width: 60, height: 20 },
    });
    respond(hostPort, { id: lastRequestId(hostPort), ok: true, result: { token: "t1" } });
    let settled: unknown = null;
    void shown.then((result) => {
      settled = result;
    });
    // Another token's close leaves this one open.
    hostPort.postMessage({
      v: 1,
      kind: "event",
      event: "sessions.pendingInputClosed",
      token: "other",
      answered: true,
    });
    await new Promise((resolve) => {
      setTimeout(resolve, 0);
    });
    expect(settled).toBeNull();
    hostPort.postMessage({
      v: 1,
      kind: "event",
      event: "sessions.pendingInputClosed",
      token: "t1",
      answered: true,
    });

    await expect(shown).resolves.toEqual({ answered: true });
  });

  describe("focus after the answer UI closes", () => {
    // Focus waits for the space to settle its re-render, so a negative check waits past that.
    const FOCUS_SETTLE_MS = 150;
    /** A stand-in element the viewer clicked, whose focus the runtime can return to. */
    function focusableTrigger() {
      return { isConnected: true, focus: vi.fn() };
    }
    const anchor = {
      getBoundingClientRect: () => ({ left: 0, top: 0, width: 1, height: 1 }),
    } as unknown as Element;

    async function showFrom(trigger: ReturnType<typeof focusableTrigger> | null) {
      const document = { visibilityState: "visible", activeElement: trigger as unknown };
      const runtime = loadRuntime({ document: document as unknown as Document });
      const { hostPort, client } = await connected(runtime, SESSIONS_CONTEXT);
      const shown = client.sessions.showPendingInput("s1", { anchor });
      await vi.waitFor(() =>
        expect(lastFrameMessage(hostPort)).toMatchObject({
          method: "sessions.v1.showPendingInput",
        }),
      );
      respond(hostPort, { id: lastRequestId(hostPort), ok: true, result: { token: "t1" } });
      await new Promise((resolve) => {
        setTimeout(resolve, 0);
      });
      return { hostPort, client, shown, document };
    }

    it("focuses the element that opened it when the host asks for focus back", async () => {
      const trigger = focusableTrigger();
      const { hostPort, shown } = await showFrom(trigger);

      hostPort.postMessage({
        v: 1,
        kind: "event",
        event: "sessions.pendingInputClosed",
        token: "t1",
        answered: true,
      });
      await expect(shown).resolves.toEqual({ answered: true });
      hostPort.postMessage({
        v: 1,
        kind: "event",
        event: "sessions.pendingInputFocus",
        token: "t1",
      });
      await vi.waitFor(() => expect(trigger.focus).toHaveBeenCalledTimes(1));
    });

    it("focuses the supplied anchor when document.body remained active on open", async () => {
      const body = { isConnected: true, focus: vi.fn() };
      const anchorButton = {
        isConnected: true,
        focus: vi.fn(),
        getBoundingClientRect: () => ({ left: 10, top: 20, width: 40, height: 20 }),
      };
      const document = {
        visibilityState: "visible",
        body,
        activeElement: body as unknown,
      };
      const runtime = loadRuntime({ document: document as unknown as Document });
      const { hostPort, client } = await connected(runtime, SESSIONS_CONTEXT);
      const shown = client.sessions.showPendingInput("s1", {
        anchor: anchorButton as unknown as Element,
      });
      await vi.waitFor(() =>
        expect(lastFrameMessage(hostPort)).toMatchObject({
          method: "sessions.v1.showPendingInput",
        }),
      );
      respond(hostPort, { id: lastRequestId(hostPort), ok: true, result: { token: "t1" } });
      await new Promise((resolve) => {
        setTimeout(resolve, 0);
      });

      hostPort.postMessage({
        v: 1,
        kind: "event",
        event: "sessions.pendingInputClosed",
        token: "t1",
        answered: false,
      });
      await expect(shown).resolves.toEqual({ answered: false });
      hostPort.postMessage({
        v: 1,
        kind: "event",
        event: "sessions.pendingInputFocus",
        token: "t1",
      });
      await vi.waitFor(() => expect(anchorButton.focus).toHaveBeenCalledTimes(1));
      expect(body.focus).not.toHaveBeenCalled();
    });

    it("leaves focus alone when the close did not come from the viewer's focus", async () => {
      const trigger = focusableTrigger();
      const { hostPort, shown } = await showFrom(trigger);

      hostPort.postMessage({
        v: 1,
        kind: "event",
        event: "sessions.pendingInputClosed",
        token: "t1",
        answered: false,
      });

      await expect(shown).resolves.toEqual({ answered: false });
      await new Promise((resolve) => {
        setTimeout(resolve, FOCUS_SETTLE_MS);
      });
      expect(trigger.focus).not.toHaveBeenCalled();
    });

    it("focuses the control now at the anchor's spot when the one that opened it was re-rendered on close", async () => {
      const replacement = { isConnected: true, focus: vi.fn(), closest: () => replacement };
      const opener = { isConnected: true, focus: vi.fn() };
      const document = {
        visibilityState: "visible",
        activeElement: opener as unknown,
        elementFromPoint: vi.fn(() => replacement),
      };
      const runtime = loadRuntime({ document: document as unknown as Document });
      const { hostPort, client } = await connected(runtime, SESSIONS_CONTEXT);
      const shown = client.sessions.showPendingInput("s1", {
        anchor: {
          getBoundingClientRect: () => ({ left: 10, top: 20, width: 40, height: 20 }),
        } as unknown as Element,
      });
      // Replace the opener in the close continuation, as templates do when redrawing after close.
      const redrawn = shown.then(() => {
        opener.isConnected = false;
      });
      await vi.waitFor(() =>
        expect(lastFrameMessage(hostPort)).toMatchObject({
          method: "sessions.v1.showPendingInput",
        }),
      );
      respond(hostPort, { id: lastRequestId(hostPort), ok: true, result: { token: "t1" } });
      await new Promise((resolve) => {
        setTimeout(resolve, 0);
      });

      hostPort.postMessage({
        v: 1,
        kind: "event",
        event: "sessions.pendingInputClosed",
        token: "t1",
        answered: false,
      });
      await expect(shown).resolves.toEqual({ answered: false });
      await redrawn;

      // Once the redraw has replaced the opener, the host asks the frame to restore focus.
      hostPort.postMessage({
        v: 1,
        kind: "event",
        event: "sessions.pendingInputFocus",
        token: "t1",
      });
      await vi.waitFor(() => expect(replacement.focus).toHaveBeenCalledTimes(1));
      expect(opener.focus).not.toHaveBeenCalled();
      expect(document.elementFromPoint).toHaveBeenCalledWith(30, 30);
    });

    it("does not focus an element that has left the document", async () => {
      const trigger = { isConnected: false, focus: vi.fn() };
      const { hostPort, shown } = await showFrom(trigger);

      hostPort.postMessage({
        v: 1,
        kind: "event",
        event: "sessions.pendingInputClosed",
        token: "t1",
        answered: true,
      });
      await expect(shown).resolves.toEqual({ answered: true });
      hostPort.postMessage({
        v: 1,
        kind: "event",
        event: "sessions.pendingInputFocus",
        token: "t1",
      });
      await new Promise((resolve) => {
        setTimeout(resolve, 0);
      });
      expect(trigger.focus).not.toHaveBeenCalled();
    });

    it("leaves focus where the viewer moved it before the restore runs", async () => {
      const trigger = focusableTrigger();
      const other = focusableTrigger();
      const { hostPort, document, shown } = await showFrom(trigger);

      hostPort.postMessage({
        v: 1,
        kind: "event",
        event: "sessions.pendingInputClosed",
        token: "t1",
        answered: false,
      });
      await expect(shown).resolves.toEqual({ answered: false });
      document.activeElement = other;
      hostPort.postMessage({
        v: 1,
        kind: "event",
        event: "sessions.pendingInputFocus",
        token: "t1",
      });
      await new Promise((resolve) => {
        setTimeout(resolve, 0);
      });
      expect(trigger.focus).not.toHaveBeenCalled();
      expect(other.focus).not.toHaveBeenCalled();
    });

    it("ignores a stale focus restoration event delivered after the client is disposed", async () => {
      const trigger = focusableTrigger();
      const { hostPort, client, shown } = await showFrom(trigger);

      hostPort.postMessage({
        v: 1,
        kind: "event",
        event: "sessions.pendingInputClosed",
        token: "t1",
        answered: false,
      });
      await expect(shown).resolves.toEqual({ answered: false });
      client.dispose();
      hostPort.postMessage({
        v: 1,
        kind: "event",
        event: "sessions.pendingInputFocus",
        token: "t1",
      });
      await new Promise((resolve) => {
        setTimeout(resolve, 0);
      });
      expect(trigger.focus).not.toHaveBeenCalled();
    });
  });

  it("settles an open answer UI as not answered when the client is disposed", async () => {
    const runtime = loadRuntime();
    const { hostPort, client } = await connected(runtime, SESSIONS_CONTEXT);
    const anchor = {
      getBoundingClientRect: () => ({ left: 0, top: 0, width: 1, height: 1 }),
    } as unknown as Element;

    const shown = client.sessions.showPendingInput("s1", { anchor });
    await vi.waitFor(() =>
      expect(lastFrameMessage(hostPort)).toMatchObject({ method: "sessions.v1.showPendingInput" }),
    );
    respond(hostPort, { id: lastRequestId(hostPort), ok: true, result: { token: "t1" } });
    await new Promise((resolve) => {
      setTimeout(resolve, 0);
    });
    client.dispose();

    await expect(shown).resolves.toEqual({ answered: false });
  });

  it("refuses to show without an anchor element, sending nothing", async () => {
    const runtime = loadRuntime();
    const { hostPort, client } = await connected(runtime, SESSIONS_CONTEXT);
    const sentBefore = hostPort.peer?.posted.length ?? 0;

    await expect(
      callUntyped(client.sessions.showPendingInput, client.sessions, ["s1", {}]),
    ).rejects.toMatchObject({ code: "INVALID_ARGUMENT" });
    expect(requestsOn(hostPort, sentBefore)).toEqual([]);
  });

  it("offers no way to answer", async () => {
    const runtime = loadRuntime();
    const { client } = await connected(runtime, SESSIONS_CONTEXT);

    expect(Object.keys(client.sessions).sort()).toEqual([
      "canList",
      "list",
      "onPendingInputChange",
      "pendingInput",
      "pendingInputChip",
      "showPendingInput",
    ]);
  });

  it("pendingInputChip tracks live pending state, updates its label, and opens showPendingInput on click", async () => {
    const doc = document.implementation.createHTMLDocument("space");
    const runtime = loadRuntime({ document: doc });
    const { hostPort, client } = await connected(runtime, SESSIONS_CONTEXT);
    const onClose = vi.fn();
    const chip = client.sessions.pendingInputChip("s1", { onClose });
    doc.body.appendChild(chip);

    expect(chip.tagName).toBe("BUTTON");
    expect(chip.hidden).toBe(true);
    await vi.waitFor(() =>
      expect(lastFrameMessage(hostPort)).toMatchObject({ method: "sessions.v1.pendingInput" }),
    );
    respond(hostPort, {
      id: lastRequestId(hostPort),
      ok: true,
      result: { items: [{ sessionId: "s1", kind: "permission", count: 1, since: 10 }] },
    });
    await vi.waitFor(() => expect(chip.hidden).toBe(false));
    expect(chip.textContent).toBe("Needs approval");

    // Clicking the chip requests showPendingInput anchored to the chip itself.
    chip.click();
    await vi.waitFor(() =>
      expect(lastFrameMessage(hostPort)).toMatchObject({
        method: "sessions.v1.showPendingInput",
        params: expect.objectContaining({ sessionId: "s1" }),
      }),
    );
    respond(hostPort, { id: lastRequestId(hostPort), ok: true, result: { token: "chip-t1" } });
    await new Promise<void>((resolve) => {
      setTimeout(resolve, 0);
    });
    hostPort.postMessage({
      v: 1,
      kind: "event",
      event: "sessions.pendingInputClosed",
      token: "chip-t1",
      answered: true,
    });
    await vi.waitFor(() => expect(onClose).toHaveBeenCalledWith({ answered: true }));

    // A later update flips to a question, then hides the chip once cleared.
    hostPort.postMessage({
      v: 1,
      kind: "event",
      event: "sessions.pendingInput",
      items: [{ sessionId: "s1", kind: "question", count: 1, since: 20 }],
    });
    await vi.waitFor(() => expect(chip.textContent).toBe("Needs answer"));
    expect(chip.hidden).toBe(false);

    hostPort.postMessage({ v: 1, kind: "event", event: "sessions.pendingInput", items: [] });
    await vi.waitFor(() => expect(chip.hidden).toBe(true));
    chip.remove();
  });

  it("pendingInputChip with alwaysShow stays visible without subscribing and forwards errors on click", async () => {
    const doc = document.implementation.createHTMLDocument("space");
    const runtime = loadRuntime({ document: doc });
    const { hostPort, client } = await connected(runtime, SESSIONS_CONTEXT);
    const sentBefore = hostPort.peer?.posted.length ?? 0;
    const onError = vi.fn();
    const chip = client.sessions.pendingInputChip("s2", {
      label: "Needs approval",
      alwaysShow: true,
      onError,
    });
    doc.body.appendChild(chip);

    expect(chip.hidden).toBe(false);
    expect(chip.textContent).toBe("Needs approval");
    // alwaysShow does not subscribe (and therefore does not ask for consent) until clicked.
    expect(requestsOn(hostPort, sentBefore)).toEqual([]);

    chip.click();
    await vi.waitFor(() =>
      expect(lastFrameMessage(hostPort)).toMatchObject({
        method: "sessions.v1.showPendingInput",
        params: expect.objectContaining({ sessionId: "s2" }),
      }),
    );
    respond(hostPort, {
      id: lastRequestId(hostPort),
      ok: false,
      error: { code: "PERMISSION_DENIED", message: "Viewer declined", retryable: false },
    });
    await vi.waitFor(() =>
      expect(onError).toHaveBeenCalledWith(expect.objectContaining({ code: "PERMISSION_DENIED" })),
    );
    chip.remove();
  });

  it("pendingInputChip prunes chips removed after mounting while keeping chips mounted asynchronously", async () => {
    const doc = document.implementation.createHTMLDocument("space");
    const runtime = loadRuntime({ document: doc, MutationObserver });
    const { hostPort, client } = await connected(runtime, SESSIONS_CONTEXT);

    // 1. Mount and remove an alwaysShow chip in the same tick, before any scan.
    const detached = client.sessions.pendingInputChip("s1", {
      label: "Needs response",
      alwaysShow: true,
    });
    doc.body.appendChild(detached);
    detached.remove();

    // 2. Create a default chip, wait across microtasks/timers before mounting it.
    const delayed = client.sessions.pendingInputChip("s1");
    await new Promise<void>((resolve) => {
      setTimeout(resolve, 0);
    });
    doc.body.appendChild(delayed);
    await vi.waitFor(() =>
      expect(lastFrameMessage(hostPort)).toMatchObject({ method: "sessions.v1.pendingInput" }),
    );
    respond(hostPort, {
      id: lastRequestId(hostPort),
      ok: true,
      result: { items: [{ sessionId: "s1", kind: "question", count: 1, since: 30 }] },
    });

    // The delayed-mount chip still receives live updates; the removed chip was pruned.
    await vi.waitFor(() => expect(delayed.hidden).toBe(false));
    expect(delayed.textContent).toBe("Needs answer");
    expect(detached.textContent).toBe("Needs response");
    delayed.remove();
  });

  it("pendingInputChip disables itself in preview or without sessions.read capability", async () => {
    const doc = document.implementation.createHTMLDocument("space");
    const runtime = loadRuntime({ document: doc });
    const { hostPort, client } = await connected(runtime, {
      ...SESSIONS_CONTEXT,
      capabilities: ["data.read", "data.write"],
    });
    const sentBefore = hostPort.peer?.posted.length ?? 0;
    const chip = client.sessions.pendingInputChip("s1", {
      label: "Needs approval",
      alwaysShow: true,
    });
    expect(chip.disabled).toBe(true);
    expect(chip.hidden).toBe(false);
    chip.click();
    expect(requestsOn(hostPort, sentBefore)).toEqual([]);

    // Preview mode also disables the chip even when sessions.read is granted.
    const previewDoc = document.implementation.createHTMLDocument("preview");
    const previewRuntime = loadRuntime({ document: previewDoc });
    const { hostPort: previewPort, client: previewClient } = await connected(previewRuntime, {
      ...SESSIONS_CONTEXT,
      preview: true,
    });
    const previewSentBefore = previewPort.peer?.posted.length ?? 0;
    const previewChip = previewClient.sessions.pendingInputChip("s1", {
      label: "Needs approval",
      alwaysShow: true,
    });
    expect(previewChip.disabled).toBe(true);
    expect(previewChip.hidden).toBe(false);
    previewChip.click();
    expect(requestsOn(previewPort, previewSentBefore)).toEqual([]);
  });
});

describe("omnigent SDK permission guards", () => {
  const READ_ONLY_REASON = "You can view this space but not change it.";
  const ACTION_REASON = "Running actions needs Can edit access to this space.";

  // A fresh document per case, so one runtime's listeners never see another case's page.
  function page(html: string) {
    const doc = document.implementation.createHTMLDocument("space");
    doc.body.innerHTML = html;
    const runtime = loadRuntime({ document: doc, MutationObserver });
    const byId = <T extends HTMLElement>(id: string) => doc.getElementById(id) as T;
    return { doc, runtime, byId };
  }

  async function observed() {
    await new Promise((resolve) => {
      setTimeout(resolve, 0);
    });
  }

  const MARKED = [
    '<button id="add" data-omnigent-requires="write">Add</button>',
    '<input id="title" data-omnigent-requires="write" value="Sample">',
    '<input id="done" type="checkbox" data-omnigent-requires="write">',
    '<button id="run" data-omnigent-requires="action" title="Run it">Run</button>',
    '<div id="card" data-omnigent-requires="write" draggable="true" contenteditable="true">Card</div>',
    '<button id="open">Open</button>',
  ].join("");

  it("disables marked controls for a read-only viewer and shows why", async () => {
    const { runtime, byId } = page(MARKED);
    const { client } = await connected(runtime, {
      ...CONTEXT,
      permissions: { writeData: false, publish: false },
    });

    expect(client.can("write")).toBe(false);
    expect(client.can("action")).toBe(false);
    expect(client.ui.blockedReason("write")).toBe(READ_ONLY_REASON);
    const add = byId<HTMLButtonElement>("add");
    expect(add.disabled).toBe(true);
    expect(add.getAttribute("aria-disabled")).toBe("true");
    expect(add.title).toBe(READ_ONLY_REASON);
    // A text field stays selectable, so the viewer can still quote it.
    const title = byId<HTMLInputElement>("title");
    expect(title.readOnly).toBe(true);
    expect(title.disabled).toBe(false);
    expect(byId<HTMLInputElement>("done").disabled).toBe(true);
    expect(byId("run").title).toBe(ACTION_REASON);
    const card = byId("card");
    expect(card.getAttribute("contenteditable")).toBe("false");
    expect(card.getAttribute("draggable")).toBe("false");
    expect(byId<HTMLButtonElement>("open").disabled).toBe(false);
    expect(byId("open").hasAttribute("data-omnigent-blocked")).toBe(false);

    const clicked = vi.fn();
    card.addEventListener("click", clicked);
    card.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true }));
    expect(clicked).not.toHaveBeenCalled();
  });

  it("reports an empty selection once, however many clicks select nothing", async () => {
    const { doc, runtime } = page("<p>Nothing to select</p>");
    const { hostPort } = await connected(runtime);
    const selections = () =>
      (hostPort.peer?.posted ?? []).filter(
        (message) => (message as { method?: string }).method === "ui.v1.selection",
      ).length;

    // Each click's report runs before the next click, as with a person clicking.
    doc.dispatchEvent(new MouseEvent("mouseup", { bubbles: true }));
    await observed();
    doc.dispatchEvent(new MouseEvent("mouseup", { bubbles: true }));
    await observed();
    doc.dispatchEvent(new MouseEvent("mouseup", { bubbles: true }));
    await observed();

    expect(selections()).toBe(1);
  });

  it("keeps controls blocked when the page re-enables them or adds new ones", async () => {
    const { doc, runtime, byId } = page(MARKED);
    await connected(runtime, { ...CONTEXT, permissions: { writeData: false, publish: false } });

    byId<HTMLButtonElement>("add").disabled = false;
    const added = doc.createElement("button");
    added.setAttribute("data-omnigent-requires", "action");
    doc.body.appendChild(added);
    await observed();

    expect(byId<HTMLButtonElement>("add").disabled).toBe(true);
    expect(added.disabled).toBe(true);
    expect(added.title).toBe(ACTION_REASON);
  });

  it("lets a read-only viewer keep their own records while shared writes stay blocked", async () => {
    const { runtime, byId } = page(
      '<button id="save" data-omnigent-requires="own-write">Save my progress</button>' +
        '<button id="add" data-omnigent-requires="write">Add lesson</button>',
    );
    const { client } = await connected(runtime, {
      ...CONTEXT,
      permissions: { writeData: false, writeOwnData: true, publish: false },
    });

    expect(client.can("own-write")).toBe(true);
    expect(client.can("write")).toBe(false);
    expect(byId<HTMLButtonElement>("save").disabled).toBe(false);
    expect(byId<HTMLButtonElement>("add").disabled).toBe(true);
    expect(client.context.permissions.writeOwnData).toBe(true);
  });

  it("blocks own-write too for a viewer of a space without per-viewer collections", async () => {
    const { runtime, byId } = page(
      '<button id="save" data-omnigent-requires="own-write">Save</button>',
    );
    const { client } = await connected(runtime, {
      ...CONTEXT,
      permissions: { writeData: false, publish: false },
    });

    expect(client.can("own-write")).toBe(false);
    expect(byId<HTMLButtonElement>("save").disabled).toBe(true);
  });

  it("blocks only what the viewer lacks", async () => {
    const { runtime, byId } = page(MARKED);
    const { client } = await connected(runtime, {
      ...CONTEXT,
      permissions: { writeData: true, publish: false },
    });

    expect(client.can("write")).toBe(true);
    expect(client.ui.blockedReason("write")).toBeNull();
    expect(byId<HTMLButtonElement>("add").disabled).toBe(false);
    expect(byId<HTMLInputElement>("title").readOnly).toBe(false);
    expect(byId<HTMLButtonElement>("run").disabled).toBe(true);
  });

  it("treats a revision without data.write as unable to change records", async () => {
    const { runtime, byId } = page(MARKED);
    const { client } = await connected(runtime, {
      ...CONTEXT,
      capabilities: ["data.read"],
      permissions: { writeData: true, publish: true },
    });

    expect(client.ui.blockedReason("write")).toBe("This space cannot change its records.");
    expect(byId<HTMLButtonElement>("add").disabled).toBe(true);
    expect(client.can("action")).toBe(true);
    expect(byId<HTMLButtonElement>("run").disabled).toBe(false);
    expect(byId("run").title).toBe("Run it");
  });
});

// The bootstrap builder's output string is the observable.
describe("omnigent SDK while the space session starts", () => {
  function page(html: string) {
    const doc = document.implementation.createHTMLDocument("space");
    doc.body.innerHTML = html;
    const runtime = loadRuntime({ document: doc, MutationObserver });
    return { doc, runtime };
  }

  // The stand-in port delivers on the next microtask, as a real one does asynchronously.
  async function delivered() {
    await Promise.resolve();
    await Promise.resolve();
  }

  it("says the session is starting, holds clicks on action controls and lets go after", async () => {
    const { doc, runtime } = page(
      '<button id="run" data-omnigent-requires="action">Run</button><button id="other">Other</button>',
    );
    const { hostPort, client } = await connected(runtime, {
      ...CONTEXT,
      permissions: { writeData: true, publish: true },
    });
    const changes: boolean[] = [];
    const stop = client.agent.onStarting((starting) => changes.push(starting));
    const clicks: string[] = [];
    for (const id of ["run", "other"]) {
      doc.getElementById(id)?.addEventListener("click", () => clicks.push(id));
    }

    expect(client.agent.starting()).toBe(false);
    hostPort.postMessage({ v: 1, kind: "event", event: "agent.starting", starting: true });
    await delivered();
    expect(client.agent.starting()).toBe(true);
    expect(doc.documentElement.hasAttribute("data-omnigent-session-starting")).toBe(true);
    doc.getElementById("run")?.click();
    doc.getElementById("other")?.click();
    // Only the control that runs an action waits; the page's own disabled state is untouched.
    expect(clicks).toEqual(["other"]);
    expect((doc.getElementById("run") as HTMLButtonElement).disabled).toBe(false);

    hostPort.postMessage({ v: 1, kind: "event", event: "agent.starting", starting: false });
    await delivered();
    expect(client.agent.starting()).toBe(false);
    expect(doc.documentElement.hasAttribute("data-omnigent-session-starting")).toBe(false);
    doc.getElementById("run")?.click();
    expect(clicks).toEqual(["other", "run"]);
    expect(changes).toEqual([true, false]);

    stop();
    hostPort.postMessage({ v: 1, kind: "event", event: "agent.starting", starting: true });
    await delivered();
    expect(changes).toEqual([true, false]);
  });

  it("ignores a malformed starting event", async () => {
    const { runtime } = page("");
    const { hostPort, client } = await connected(runtime);
    hostPort.postMessage({ v: 1, kind: "event", event: "agent.starting", starting: "yes" });
    hostPort.postMessage({ v: 1, kind: "event", event: "other", starting: true });
    await delivered();
    expect(client.agent.starting()).toBe(false);
  });
});

// Selections reach the host on every route a viewer makes one: a mouse release, a touch lift, a
// keyboard change that never releases a key, or a selection handle dragged after a long press.
describe("omnigent SDK selection reports", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  // A detached document's Selection stand-in: it keeps one selected range, as a browser does.
  function selectionOf() {
    let range: Range | null = null;
    return {
      rect: { left: 0, top: 0, width: 0, height: 0 },
      get rangeCount() {
        return range ? 1 : 0;
      },
      get isCollapsed() {
        return range === null || range.collapsed;
      },
      toString: () => (range ? range.toString() : ""),
      getRangeAt: () => {
        if (range === null) throw new Error("The selection has no range");
        return range;
      },
      removeAllRanges: () => {
        range = null;
      },
      addRange: (next: Range) => {
        range = next;
      },
    };
  }

  // The frame's window has getSelection, which the runtime reads through window.
  function page(html: string) {
    const doc = document.implementation.createHTMLDocument("space");
    doc.body.innerHTML = html;
    const selection = selectionOf();
    const runtime = loadRuntime({
      document: doc,
      MutationObserver,
      globals: { getSelection: () => selection },
    });
    return { doc, runtime, selection };
  }

  // Selects `text` as the page's own code would, without any pointer or key event.
  function selectText(doc: Document, selection: ReturnType<typeof selectionOf>, text: string) {
    const walker = doc.createTreeWalker(doc.body, NodeFilter.SHOW_TEXT);
    let node = walker.nextNode();
    while (node && !(node.textContent ?? "").includes(text)) {
      node = walker.nextNode();
    }
    if (!node) throw new Error(`No text node holds ${text}`);
    const range = doc.createRange();
    const start = (node.textContent ?? "").indexOf(text);
    range.setStart(node, start);
    range.setEnd(node, start + text.length);
    Object.assign(range, { getBoundingClientRect: () => ({ ...selection.rect }) });
    selection.removeAllRanges();
    selection.addRange(range);
  }

  function lastSelectionRect(hostPort: FakePort): unknown {
    const reports = (hostPort.peer?.posted ?? []).filter(
      (message) => (message as { method?: string }).method === "ui.v1.selection",
    );
    const last = reports.at(-1) as { params: { selection: { rect: unknown } | null } } | undefined;
    return last?.params.selection?.rect;
  }

  function selectionReports(hostPort: FakePort): string[] {
    return (hostPort.peer?.posted ?? [])
      .filter((message) => (message as { method?: string }).method === "ui.v1.selection")
      .map((message) => {
        const selection = (message as { params: { selection: { text: string } | null } }).params
          .selection;
        return selection === null ? "" : selection.text;
      });
  }

  it("reports a changing selection once, 250 ms after its last change", async () => {
    const { doc, runtime, selection } = page("<p>Quarterly signups climbed sharply</p>");
    const { hostPort } = await connected(runtime);

    const change = (text: string) => {
      selectText(doc, selection, text);
      doc.dispatchEvent(new Event("selectionchange"));
    };
    change("Quarterly");
    await vi.advanceTimersByTimeAsync(200);
    change("Quarterly signups");
    await vi.advanceTimersByTimeAsync(200);
    change("Quarterly signups climbed");
    // Only 200 ms have passed since the last change, so nothing is reported yet.
    await vi.advanceTimersByTimeAsync(200);
    expect(selectionReports(hostPort)).toEqual([]);

    await vi.advanceTimersByTimeAsync(49);
    expect(selectionReports(hostPort)).toEqual([]);
    await vi.advanceTimersByTimeAsync(1);
    expect(selectionReports(hostPort)).toEqual(["Quarterly signups climbed"]);
  });

  it.each(["pointerup", "touchend"])(
    "reports a pending selection on %s without waiting for the pause",
    async (release) => {
      const { doc, runtime, selection } = page("<p>Quarterly signups climbed sharply</p>");
      const { hostPort } = await connected(runtime);

      selectText(doc, selection, "signups climbed");
      doc.dispatchEvent(new Event("selectionchange"));
      doc.dispatchEvent(new Event(release, { bubbles: true }));
      await vi.advanceTimersByTimeAsync(0);

      expect(selectionReports(hostPort)).toEqual(["signups climbed"]);
      await vi.advanceTimersByTimeAsync(400);
      expect(selectionReports(hostPort)).toEqual(["signups climbed"]);
    },
  );

  it("reports a selection once for a mouse gesture, however many of its events see it", async () => {
    const { doc, runtime, selection } = page("<p>Quarterly signups climbed sharply</p>");
    const { hostPort } = await connected(runtime);

    doc.dispatchEvent(new Event("pointerdown", { bubbles: true }));
    selectText(doc, selection, "signups climbed");
    doc.dispatchEvent(new Event("selectionchange"));
    await vi.advanceTimersByTimeAsync(400);
    doc.dispatchEvent(new Event("pointerup", { bubbles: true }));
    doc.dispatchEvent(new MouseEvent("mouseup", { bubbles: true }));
    await vi.advanceTimersByTimeAsync(400);

    expect(selectionReports(hostPort)).toEqual(["signups climbed"]);
  });

  it("reports the final selection of a mouse gesture once, when the release comes after a changing selection", async () => {
    const { doc, runtime, selection } = page("<p>Quarterly signups climbed sharply</p>");
    const { hostPort } = await connected(runtime);

    doc.dispatchEvent(new Event("pointerdown", { bubbles: true }));
    selectText(doc, selection, "Quarterly");
    doc.dispatchEvent(new Event("selectionchange"));
    await vi.advanceTimersByTimeAsync(300);
    expect(selectionReports(hostPort)).toEqual(["Quarterly"]);

    selectText(doc, selection, "Quarterly signups climbed");
    doc.dispatchEvent(new Event("selectionchange"));
    await vi.advanceTimersByTimeAsync(100);
    doc.dispatchEvent(new Event("pointerup", { bubbles: true }));
    doc.dispatchEvent(new MouseEvent("mouseup", { bubbles: true }));
    await vi.advanceTimersByTimeAsync(400);

    expect(selectionReports(hostPort)).toEqual(["Quarterly", "Quarterly signups climbed"]);
  });

  it("does not repeat a selection while the page keeps reporting the same one", async () => {
    const { doc, runtime, selection } = page("<p>Quarterly signups climbed sharply</p>");
    const { hostPort } = await connected(runtime);

    // The page re-applies the same range three times, as a re-rendered selection would.
    const reapply = () => {
      selectText(doc, selection, "signups climbed");
      doc.dispatchEvent(new Event("selectionchange"));
    };
    reapply();
    await vi.advanceTimersByTimeAsync(300);
    reapply();
    await vi.advanceTimersByTimeAsync(300);
    reapply();
    await vi.advanceTimersByTimeAsync(300);
    // The same range at new coordinates, as after a scroll, is still the same selection.
    selection.rect = { left: 10, top: 140, width: 80, height: 16 };
    reapply();
    await vi.advanceTimersByTimeAsync(400);

    expect(selectionReports(hostPort)).toEqual(["signups climbed"]);
  });

  it("reports the same selection again after a new mouse gesture, so the host can show its actions again", async () => {
    const { doc, runtime, selection } = page("<p>Quarterly signups climbed sharply</p>");
    const { hostPort } = await connected(runtime);

    selectText(doc, selection, "signups climbed");
    doc.dispatchEvent(new Event("selectionchange"));
    await vi.advanceTimersByTimeAsync(400);
    doc.dispatchEvent(new Event("pointerdown", { bubbles: true }));
    doc.dispatchEvent(new MouseEvent("mouseup", { bubbles: true }));
    await vi.advanceTimersByTimeAsync(0);

    expect(selectionReports(hostPort)).toEqual(["signups climbed", "signups climbed"]);
  });

  it("reports an empty selection once when the selection changes to nothing", async () => {
    const { doc, runtime, selection } = page("<p>Quarterly signups climbed sharply</p>");
    const { hostPort } = await connected(runtime);

    selectText(doc, selection, "signups climbed");
    doc.dispatchEvent(new Event("selectionchange"));
    await vi.advanceTimersByTimeAsync(400);
    selection.removeAllRanges();
    doc.dispatchEvent(new Event("selectionchange"));
    await vi.advanceTimersByTimeAsync(300);
    doc.dispatchEvent(new Event("selectionchange"));
    await vi.advanceTimersByTimeAsync(300);

    expect(selectionReports(hostPort)).toEqual(["signups climbed", ""]);
  });

  it("does not cancel a pending report when the page scrolls", async () => {
    const { doc, runtime, selection } = page("<p>Quarterly signups climbed sharply</p>");
    const { hostPort } = await connected(runtime);

    selectText(doc, selection, "signups climbed");
    doc.dispatchEvent(new Event("selectionchange"));
    await vi.advanceTimersByTimeAsync(100);
    doc.dispatchEvent(new Event("scroll"));
    await vi.advanceTimersByTimeAsync(400);

    expect(selectionReports(hostPort)).toEqual(["signups climbed"]);
  });

  it("does not dismiss shown actions when the page scrolls, however often", async () => {
    const { doc, runtime, selection } = page("<p>Quarterly signups climbed sharply</p>");
    const { hostPort } = await connected(runtime);

    selectText(doc, selection, "signups climbed");
    doc.dispatchEvent(new Event("selectionchange"));
    await vi.advanceTimersByTimeAsync(400);
    doc.dispatchEvent(new Event("scroll"));
    await vi.advanceTimersByTimeAsync(600);
    doc.dispatchEvent(new Event("scroll"));
    await vi.advanceTimersByTimeAsync(600);
    doc.dispatchEvent(new Event("scroll"));
    await vi.advanceTimersByTimeAsync(600);

    expect(selectionReports(hostPort)).toEqual(["signups climbed"]);
  });

  it.each(["ArrowLeft", "ArrowDown", " "])(
    "does not dismiss the actions when a %s key scrolls the page",
    async (key) => {
      const { doc, runtime, selection } = page("<p>Quarterly signups climbed sharply</p>");
      const { hostPort } = await connected(runtime);

      selectText(doc, selection, "signups climbed");
      doc.dispatchEvent(new Event("selectionchange"));
      await vi.advanceTimersByTimeAsync(400);
      doc.dispatchEvent(new KeyboardEvent("keydown", { key, bubbles: true }));
      doc.dispatchEvent(new Event("scroll"));
      await vi.advanceTimersByTimeAsync(400);

      expect(selectionReports(hostPort)).toEqual(["signups climbed"]);
    },
  );

  it("reports the rectangle a scroll moved the selection to, once the pause ends", async () => {
    const { doc, runtime, selection } = page("<p>Quarterly signups climbed sharply</p>");
    const { hostPort } = await connected(runtime);

    selection.rect = { left: 10, top: 20, width: 80, height: 16 };
    selectText(doc, selection, "signups climbed");
    doc.dispatchEvent(new Event("selectionchange"));
    await vi.advanceTimersByTimeAsync(100);
    // The scroll moves the selection's rectangle before its pause ends.
    selection.rect = { left: 10, top: 140, width: 80, height: 16 };
    doc.dispatchEvent(new Event("scroll"));
    await vi.advanceTimersByTimeAsync(400);

    expect(selectionReports(hostPort)).toEqual(["signups climbed"]);
    expect(lastSelectionRect(hostPort)).toEqual({ x: 10, y: 140, width: 80, height: 16 });
  });

  it("keeps a pending selection when a Shift+arrow key extends it and the page scrolls to reveal it", async () => {
    const { doc, runtime, selection } = page("<p>Quarterly signups climbed sharply</p>");
    const { hostPort } = await connected(runtime);

    doc.dispatchEvent(
      new KeyboardEvent("keydown", { key: "ArrowDown", shiftKey: true, bubbles: true }),
    );
    selectText(doc, selection, "signups climbed");
    doc.dispatchEvent(new Event("selectionchange"));
    await vi.advanceTimersByTimeAsync(100);
    doc.dispatchEvent(new Event("scroll"));
    doc.dispatchEvent(new KeyboardEvent("keyup", { key: "Shift", shiftKey: false, bubbles: true }));
    await vi.advanceTimersByTimeAsync(0);

    expect(selectionReports(hostPort)).toEqual(["signups climbed"]);
  });

  it("reports a pending selection on a Shift release, and not again when nothing is pending", async () => {
    const { doc, runtime, selection } = page("<p>Quarterly signups climbed sharply</p>");
    const { hostPort } = await connected(runtime);

    selectText(doc, selection, "signups climbed");
    doc.dispatchEvent(new Event("selectionchange"));
    doc.dispatchEvent(new KeyboardEvent("keyup", { key: "Shift", shiftKey: false, bubbles: true }));
    await vi.advanceTimersByTimeAsync(0);
    expect(selectionReports(hostPort)).toEqual(["signups climbed"]);

    doc.dispatchEvent(new KeyboardEvent("keyup", { key: "Shift", shiftKey: false, bubbles: true }));
    await vi.advanceTimersByTimeAsync(400);
    expect(selectionReports(hostPort)).toEqual(["signups climbed"]);
  });

  it("dismisses the actions on Escape, and cancels a report still waiting for its pause", async () => {
    const { doc, runtime, selection } = page("<p>Quarterly signups climbed sharply</p>");
    const { hostPort } = await connected(runtime);

    selectText(doc, selection, "signups climbed");
    doc.dispatchEvent(new Event("selectionchange"));
    await vi.advanceTimersByTimeAsync(100);
    doc.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    await vi.advanceTimersByTimeAsync(400);

    expect(selectionReports(hostPort)).toEqual([""]);
  });

  it("keeps Escape's dismissal through a pointer or mouse release that ends the gesture", async () => {
    const { doc, runtime, selection } = page("<p>Quarterly signups climbed sharply</p>");
    const { hostPort } = await connected(runtime);

    doc.dispatchEvent(new Event("pointerdown", { bubbles: true }));
    selectText(doc, selection, "signups climbed");
    doc.dispatchEvent(new Event("selectionchange"));
    await vi.advanceTimersByTimeAsync(100);
    doc.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    doc.dispatchEvent(new Event("pointerup", { bubbles: true }));
    doc.dispatchEvent(new MouseEvent("mouseup", { bubbles: true }));
    await vi.advanceTimersByTimeAsync(400);

    expect(selectionReports(hostPort)).toEqual([""]);
  });

  it("does not reopen actions Escape dismissed when the page reapplies the same range, but reports a different one", async () => {
    const { doc, runtime, selection } = page("<p>Quarterly signups climbed sharply</p>");
    const { hostPort } = await connected(runtime);

    selectText(doc, selection, "signups climbed");
    doc.dispatchEvent(new Event("selectionchange"));
    await vi.advanceTimersByTimeAsync(400);
    doc.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    await vi.advanceTimersByTimeAsync(400);
    // A new Range object over the same boundary points, as a re-rendering page creates.
    selectText(doc, selection, "signups climbed");
    doc.dispatchEvent(new Event("selectionchange"));
    await vi.advanceTimersByTimeAsync(400);
    expect(selectionReports(hostPort)).toEqual(["signups climbed", ""]);

    selectText(doc, selection, "Quarterly");
    doc.dispatchEvent(new Event("selectionchange"));
    await vi.advanceTimersByTimeAsync(400);
    expect(selectionReports(hostPort)).toEqual(["signups climbed", "", "Quarterly"]);
  });
});

describe("buildOmnigentSdkBootstrapScript", () => {
  it("escapes markup in its configuration so it cannot close the script element", () => {
    const script = buildOmnigentSdkBootstrapScript({ frameId: "</script><img>", nonce: NONCE });

    expect(script).not.toContain("</script>");
    expect(script).toContain("\\u003c/script>\\u003cimg>");
  });
});

describe("space design theme", () => {
  // The frame's theme style element, which the bootstrap writes the app's token values into.
  function themeDocument() {
    const elements: Record<string, { textContent: string }> = { "omni-theme": { textContent: "" } };
    const document = {
      visibilityState: "visible",
      getElementById: (id: string) => elements[id] ?? null,
    };
    return { document: document as unknown as Document, style: elements["omni-theme"] };
  }
  const settle = () =>
    new Promise<void>((resolve) => {
      setTimeout(resolve, 0);
    });

  it("writes the theme the host sends with the context, and reports its scheme", async () => {
    const { document, style } = themeDocument();
    const runtime = loadRuntime({ document });
    const { client } = await connected(runtime, {
      ...CONTEXT,
      colorScheme: "light",
      theme: { colorScheme: "light", tokens: { "--omni-bg": "#ffffff", "--omni-text": "#111111" } },
    });
    expect(style.textContent).toBe(
      ":root{--omni-bg:#ffffff;--omni-text:#111111;--omni-scheme:light;}",
    );
    expect(client.ui.colorScheme).toBe("light");
  });

  it("keeps the scheme the host resolved at connect, even when the theme's root disagrees", async () => {
    const { document, style } = themeDocument();
    const runtime = loadRuntime({ document });
    const { client } = await connected(runtime, {
      ...CONTEXT,
      colorScheme: "dark",
      theme: { colorScheme: "light", tokens: { "--omni-bg": "#ffffff" } },
    });
    expect(client.ui.colorScheme).toBe("dark");
    expect(style.textContent).toContain("--omni-scheme:light;");
  });

  it("follows a theme change the host sends after connecting", async () => {
    const { document, style } = themeDocument();
    const runtime = loadRuntime({ document });
    const { client, hostPort } = await connected(runtime);
    expect(client.ui.colorScheme).toBe("dark");

    hostPort.postMessage({
      v: 1,
      kind: "event",
      event: "ui.theme",
      theme: { colorScheme: "light", tokens: { "--omni-accent": "#df3c85" } },
    });
    await settle();

    expect(client.ui.colorScheme).toBe("light");
    expect(style.textContent).toBe(":root{--omni-accent:#df3c85;--omni-scheme:light;}");
  });

  it("applies only the token names the host lists and values that cannot end a declaration", async () => {
    const { document, style } = themeDocument();
    const runtime = loadRuntime({ document });
    const { hostPort } = await connected(runtime);

    hostPort.postMessage({
      v: 1,
      kind: "event",
      event: "ui.theme",
      theme: {
        colorScheme: "dark",
        tokens: {
          "--omni-bg": "red;}body{display:none",
          "--omni-text": "url(https://example.test/x.png)",
          "--omni-link": "<b>",
          "--omni-evil": "#000000",
          "--omni-danger": "#c8324c",
          // Escapes can spell url( without the characters, so a backslash is refused outright.
          "--omni-hover": "u\\72l(https://example.test/x.png)",
        },
      },
    });
    await settle();

    expect(style.textContent).toBe(":root{--omni-danger:#c8324c;--omni-scheme:dark;}");
  });

  it("keeps a non-ASCII font family name the app uses", async () => {
    const { document, style } = themeDocument();
    const runtime = loadRuntime({ document });
    const { hostPort } = await connected(runtime);

    hostPort.postMessage({
      v: 1,
      kind: "event",
      event: "ui.theme",
      theme: { colorScheme: "light", tokens: { "--omni-font": '"游ゴシック", sans-serif' } },
    });
    await settle();

    expect(style.textContent).toBe(
      ':root{--omni-font:"游ゴシック", sans-serif;--omni-scheme:light;}',
    );
  });
});

describe("omnigent SDK error reports", () => {
  const reportsOf = (runtime: Runtime) =>
    runtime.parentPosted.filter(
      (message): message is Record<string, unknown> =>
        typeof message === "object" && message !== null && "category" in message,
    );

  it("reports a script error by its error name, with no message, stack or URL", () => {
    const runtime = loadRuntime();

    runtime.dispatch("error", {
      error: new TypeError("secret record text at https://example.test/private"),
      message: "secret record text",
    });

    expect(reportsOf(runtime)).toEqual([
      {
        type: "omnigentSpace:report",
        frameId: FRAME_ID,
        nonce: NONCE,
        category: "script_error",
        detail: "TypeError",
      },
    ]);
    expect(JSON.stringify(runtime.parentPosted)).not.toContain("secret");
  });

  it("reports an error the SDK does not name as other, and a rejection by its reason's name", () => {
    const runtime = loadRuntime();

    runtime.dispatch("error", { error: { name: "CustomThing", message: "x" } });
    runtime.dispatch("error", {});
    runtime.dispatch("unhandledrejection", { reason: new RangeError("late") });

    expect(reportsOf(runtime).map((report) => report.detail)).toEqual([
      "other",
      "other",
      "RangeError",
    ]);
  });

  it("reports a policy violation by the directive's base name, never the blocked URI", () => {
    const runtime = loadRuntime();

    runtime.dispatch("securitypolicyviolation", {
      violatedDirective: "script-src-elem",
      blockedURI: "https://evil.example.test/steal.js",
    });
    runtime.dispatch("securitypolicyviolation", { violatedDirective: "sandbox" });

    expect(reportsOf(runtime)).toMatchObject([
      { category: "policy_blocked", detail: "script-src" },
      { category: "policy_blocked", detail: "other" },
    ]);
    expect(JSON.stringify(runtime.parentPosted)).not.toContain("evil.example.test");
  });

  it("sends at most five reports from one document", () => {
    const runtime = loadRuntime();

    for (let index = 0; index < 8; index += 1) {
      runtime.dispatch("error", { error: new Error(`failure ${index}`) });
    }

    expect(reportsOf(runtime)).toHaveLength(5);
  });
});

// The injected SDK's ticket reads: granted only in a bound Home space with `tickets.read`.
describe("omnigent SDK tickets", () => {
  const BOUND_CONTEXT: SpaceInitContext = {
    ...CONTEXT,
    capabilities: ["tickets.read"],
    ticketsAvailable: true,
  };
  const page = {
    items: [
      { id: "t1", number: 7, title: "Synthetic", stageId: "open", needsInput: false, updatedAt: 1 },
    ],
    nextCursor: null,
  };

  it("reads the bound project's ticket page through the host", async () => {
    const runtime = loadRuntime();
    const { hostPort, client } = await connected(runtime, BOUND_CONTEXT);
    expect(client.tickets.canRead).toBe(true);

    const pending = client.tickets.list({ stageId: "open", limit: 5 });
    await vi.waitFor(() =>
      expect(lastFrameMessage(hostPort)).toMatchObject({
        method: "tickets.v1.list",
        params: { stageId: "open", limit: 5 },
      }),
    );
    respond(hostPort, { id: lastRequestId(hostPort), ok: true, result: page });

    await expect(pending).resolves.toEqual(page);
  });

  it("is not readable without a project, and the host answers the call UNSUPPORTED", async () => {
    const runtime = loadRuntime();
    const { hostPort, client } = await connected(runtime, {
      ...CONTEXT,
      capabilities: ["tickets.read"],
    });
    expect(client.tickets.canRead).toBe(false);

    const pending = client.tickets.summary();
    await vi.waitFor(() =>
      expect(lastFrameMessage(hostPort)).toMatchObject({ method: "tickets.v1.summary" }),
    );
    respond(hostPort, {
      id: lastRequestId(hostPort),
      ok: false,
      error: { code: "UNSUPPORTED", message: "Tickets are available only in a Home space." },
    });

    await expect(pending).rejects.toMatchObject({ code: "UNSUPPORTED" });
  });

  it("reads a named project's tickets with its ID, and says when the host can read named projects", async () => {
    const runtime = loadRuntime();
    const { hostPort, client } = await connected(runtime, {
      ...CONTEXT,
      capabilities: ["tickets.read"],
      ticketProjectsAvailable: true,
    });
    expect(client.tickets.canRead).toBe(false);
    expect(client.tickets.canReadProjects).toBe(true);

    const project = client.tickets.forProject("project-2");
    expect(Object.isFrozen(project)).toBe(true);
    const pending = project.list({ stageId: "open", limit: 5 });
    await vi.waitFor(() =>
      expect(lastFrameMessage(hostPort)).toMatchObject({
        method: "tickets.v1.list",
        params: { stageId: "open", limit: 5, projectId: "project-2" },
      }),
    );
    respond(hostPort, { id: lastRequestId(hostPort), ok: true, result: page });
    await expect(pending).resolves.toEqual(page);

    const summary = project.summary();
    await vi.waitFor(() =>
      expect(lastFrameMessage(hostPort)).toMatchObject({
        method: "tickets.v1.summary",
        params: { projectId: "project-2" },
      }),
    );
    respond(hostPort, { id: lastRequestId(hostPort), ok: true, result: { stages: [] } });
    await expect(summary).resolves.toEqual({ stages: [] });
  });

  it("does not offer named projects without both the capability and the host's flag", async () => {
    const runtime = loadRuntime();
    const withoutFlag = await connected(runtime, { ...CONTEXT, capabilities: ["tickets.read"] });
    expect(withoutFlag.client.tickets.canReadProjects).toBe(false);

    const withoutCapability = await connected(loadRuntime(), {
      ...CONTEXT,
      capabilities: ["data.read"],
      ticketProjectsAvailable: true,
    });
    expect(withoutCapability.client.tickets.canReadProjects).toBe(false);
  });

  it.each(["", "project 2", "project/2", ".", "..", "x".repeat(129), 7, null])(
    "refuses the project ID %j locally, without sending a call",
    async (projectId) => {
      const runtime = loadRuntime();
      const { hostPort, client } = await connected(runtime, {
        ...CONTEXT,
        capabilities: ["tickets.read"],
        ticketProjectsAvailable: true,
      });
      const sentBefore = hostPort.peer?.posted.length ?? 0;

      let thrown: unknown;
      try {
        client.tickets.forProject(projectId as unknown as string);
      } catch (error) {
        thrown = error;
      }

      expect(thrown).toMatchObject({ code: "INVALID_ARGUMENT" });
      expect(requestsOn(hostPort, sentBefore)).toEqual([]);
    },
  );

  it("refuses ticket calls locally without the tickets.read capability", async () => {
    const runtime = loadRuntime();
    const { hostPort, client } = await connected(runtime, {
      ...BOUND_CONTEXT,
      capabilities: ["data.read"],
    });
    expect(client.tickets.canRead).toBe(false);
    const sentBefore = hostPort.peer?.posted.length ?? 0;

    await expect(client.tickets.list()).rejects.toMatchObject({ code: "UNSUPPORTED" });
    expect(requestsOn(hostPort, sentBefore)).toEqual([]);
  });
});
