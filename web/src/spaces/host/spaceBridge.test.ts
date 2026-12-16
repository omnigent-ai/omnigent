import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { waitFor } from "@testing-library/react";

import type {
  SpaceActionRequest,
  SpacePageRequest,
  SpacePort,
  StartSpaceBridgeOptions,
} from "./spaceBridge";
import { BridgeError, startSpaceBridge } from "./spaceBridge";
import { SpaceApiError } from "../api/spaceApi";
import type { SpaceInitContext } from "../sdk/spaceProtocol";
import { SPACE_LIMITS } from "../sdk/spaceProtocol";
import { createSpaceWatchCache } from "./spaceWatchCache";

type Listener = (event: MessageEvent) => void;

/** Host side of one port: records what the bridge posts and lets the test speak as the frame. */
class FakeHostPort implements SpacePort {
  readonly posted: unknown[] = [];
  readonly listeners = new Set<Listener>();
  closed = false;

  postMessage(message: unknown): void {
    this.posted.push(message);
  }
  addEventListener(_type: "message", listener: Listener): void {
    this.listeners.add(listener);
  }
  removeEventListener(_type: "message", listener: Listener): void {
    this.listeners.delete(listener);
  }
  close(): void {
    this.closed = true;
  }
  fromFrame(data: unknown): void {
    this.listeners.forEach((listener) => listener(new MessageEvent("message", { data })));
  }
  responseFor(id: string): unknown {
    return this.posted.find(
      (message) =>
        typeof message === "object" && message !== null && "id" in message && message.id === id,
    );
  }
}

const CONTEXT: SpaceInitContext = {
  protocol: 1,
  app: { id: "app-1", name: "Team board" },
  revisionId: "rev-1",
  viewer: { id: "1001", displayName: "viewer@example.com" },
  capabilities: ["data.read", "data.write"],
  permissions: { writeData: true, publish: false },
  colorScheme: "light",
};

type CallRpc = StartSpaceBridgeOptions["callRpc"];

function start(overrides: Partial<StartSpaceBridgeOptions> = {}) {
  const port = new FakeHostPort();
  const callRpc = vi.fn<CallRpc>();
  const bridge = startSpaceBridge({ port, context: CONTEXT, callRpc, ...overrides });
  return { port, callRpc: vi.mocked(overrides.callRpc ?? callRpc), bridge };
}

const request = (id: string, method: string, params: Record<string, unknown>) => ({
  v: 1,
  kind: "request",
  id,
  method,
  params,
  deadlineMs: 5_000,
});

const serverDocument = {
  id: "c1",
  value: { title: "x" },
  version: "v2",
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-02T00:00:00Z",
  created_by: "1001",
  updated_by: "1002",
};

const sdkDocument = {
  id: "c1",
  value: { title: "x" },
  version: "v2",
  createdAt: "2026-01-01T00:00:00Z",
  updatedAt: "2026-01-02T00:00:00Z",
  createdBy: "1001",
  updatedBy: "1002",
};

// The bridge is driven through a stand-in port; the RPC route is the network edge.
describe("startSpaceBridge", () => {
  it("sends the context, then translates a list call to the route shape and the page back", async () => {
    const callRpc = vi
      .fn<CallRpc>()
      .mockResolvedValue({ items: [serverDocument], next_cursor: "cursor-2" });
    const { port } = start({ callRpc });

    expect(port.posted[0]).toEqual({ v: 1, kind: "init", context: CONTEXT });
    port.fromFrame(
      request("r1", "data.v1.list", { collection: "cards", limit: 10, cursor: "cursor-1" }),
    );

    await waitFor(() =>
      expect(port.responseFor("r1")).toEqual({
        v: 1,
        kind: "response",
        id: "r1",
        ok: true,
        result: { items: [sdkDocument], nextCursor: "cursor-2" },
      }),
    );
    expect(callRpc).toHaveBeenCalledWith(
      "data.v1.list",
      { collection: "cards", limit: 10, cursor: "cursor-1" },
      expect.any(AbortSignal),
    );
  });

  it("sends a change check with its cursor and answers with the moved collections", async () => {
    const callRpc = vi.fn<CallRpc>().mockResolvedValue({
      cursor: "c1.app-1.3.0",
      changed: ["cards"],
      resync: false,
      more: true,
    });
    const { port } = start({ callRpc });

    port.fromFrame(request("r1", "data.v1.changes", { since: "c1.app-1.2.0" }));

    await waitFor(() =>
      expect(port.responseFor("r1")).toEqual({
        v: 1,
        kind: "response",
        id: "r1",
        ok: true,
        result: { cursor: "c1.app-1.3.0", changed: ["cards"], resync: false, more: true },
      }),
    );
    expect(callRpc).toHaveBeenCalledWith(
      "data.v1.changes",
      { since: "c1.app-1.2.0" },
      expect.any(AbortSignal),
    );
  });

  it("sends a first change check with no cursor, and refuses unknown parameters", async () => {
    const callRpc = vi.fn<CallRpc>().mockResolvedValue({
      cursor: "c1.app-1.0.0",
      changed: [],
      resync: true,
      more: false,
    });
    const { port } = start({ callRpc });

    port.fromFrame(request("r1", "data.v1.changes", {}));
    port.fromFrame(request("r2", "data.v1.changes", { collection: "cards" }));

    await waitFor(() => expect(port.responseFor("r1")).toMatchObject({ ok: true }));
    expect(callRpc).toHaveBeenCalledWith("data.v1.changes", {}, expect.any(AbortSignal));
    expect(port.responseFor("r2")).toMatchObject({
      ok: false,
      error: { code: "INVALID_ARGUMENT" },
    });
  });

  it("answers a malformed change check as an internal error rather than passing it on", async () => {
    const callRpc = vi
      .fn<CallRpc>()
      .mockResolvedValue({ cursor: "c1.app-1.0.0", changed: "cards" });
    const { port } = start({ callRpc });

    port.fromFrame(request("r1", "data.v1.changes", {}));

    await waitFor(() =>
      expect(port.responseFor("r1")).toMatchObject({ ok: false, error: { code: "INTERNAL" } }),
    );
  });

  it("sends a replace with its expected version and operation ID in the route shape", async () => {
    const callRpc = vi.fn<CallRpc>().mockResolvedValue(serverDocument);
    const { port } = start({ callRpc });

    port.fromFrame(
      request("r1", "data.v1.replace", {
        collection: "cards",
        id: "c1",
        value: { title: "x" },
        ifVersion: "v1",
        operationId: "edit-1",
      }),
    );

    await waitFor(() =>
      expect(port.responseFor("r1")).toMatchObject({ ok: true, result: sdkDocument }),
    );
    expect(callRpc).toHaveBeenCalledWith(
      "data.v1.replace",
      {
        collection: "cards",
        id: "c1",
        value: { title: "x" },
        if_version: "v1",
        operation_id: "edit-1",
      },
      expect.any(AbortSignal),
    );
  });

  it("rejects an unexpected parameter without calling the server", async () => {
    const { port, callRpc } = start();

    port.fromFrame(
      request("r1", "data.v1.get", { collection: "cards", id: "c1", url: "https://example.com" }),
    );

    await waitFor(() =>
      expect(port.responseFor("r1")).toMatchObject({
        ok: false,
        error: { code: "INVALID_ARGUMENT" },
      }),
    );
    expect(callRpc).not.toHaveBeenCalled();
  });

  it("rejects a document value that is not supported JSON without calling the server", () => {
    const { port, callRpc } = start();

    port.fromFrame(
      request("r1", "data.v1.create", {
        collection: "cards",
        value: { due: new Date(0) },
        operationId: "o1",
      }),
    );

    expect(port.responseFor("r1")).toMatchObject({
      ok: false,
      error: { code: "INVALID_ARGUMENT" },
    });
    expect(callRpc).not.toHaveBeenCalled();
  });

  it("answers UNSUPPORTED for a capability the revision was not granted", () => {
    const { port, callRpc } = start({ context: { ...CONTEXT, capabilities: ["data.read"] } });

    port.fromFrame(
      request("r1", "data.v1.delete", {
        collection: "cards",
        id: "c1",
        ifVersion: "v1",
        operationId: "o1",
      }),
    );

    expect(port.responseFor("r1")).toMatchObject({ ok: false, error: { code: "UNSUPPORTED" } });
    expect(callRpc).not.toHaveBeenCalled();
  });

  it("refuses a request beyond the in-flight budget", () => {
    const callRpc = vi.fn<CallRpc>().mockImplementation(
      (_method, _params, signal) =>
        new Promise((_resolve, reject) => {
          signal.addEventListener("abort", () => reject(new Error("aborted")));
        }),
    );
    const { port, bridge } = start({ callRpc });

    for (let index = 0; index <= SPACE_LIMITS.maxInFlightRequests; index += 1) {
      port.fromFrame(request(`r${index}`, "data.v1.get", { collection: "cards", id: "c1" }));
    }

    expect(callRpc).toHaveBeenCalledTimes(SPACE_LIMITS.maxInFlightRequests);
    expect(port.responseFor(`r${SPACE_LIMITS.maxInFlightRequests}`)).toMatchObject({
      ok: false,
      error: { code: "RESOURCE_EXHAUSTED" },
    });
    bridge.dispose();
  });

  it("aborts the server call when the frame cancels and sends no response", async () => {
    let signal: AbortSignal | undefined;
    const callRpc = vi.fn<CallRpc>().mockImplementation((_method, _params, callSignal) => {
      signal = callSignal;
      return new Promise((_resolve, reject) => {
        callSignal.addEventListener("abort", () => reject(new Error("aborted")));
      });
    });
    const { port } = start({ callRpc });

    port.fromFrame(request("r1", "data.v1.get", { collection: "cards", id: "c1" }));
    port.fromFrame({ v: 1, kind: "cancel", id: "r1" });
    await Promise.resolve();

    expect(signal?.aborted).toBe(true);
    expect(port.responseFor("r1")).toBeUndefined();
  });

  it("answers a new call that reuses a cancelled call's ID with its own result", async () => {
    const finish: ((value: unknown) => void)[] = [];
    // Each call ignores its abort and settles when the test says, as a slow server would.
    const callRpc = vi.fn<CallRpc>().mockImplementation(
      () =>
        new Promise((resolve) => {
          finish.push(resolve);
        }),
    );
    const { port } = start({ callRpc });

    port.fromFrame(request("r1", "data.v1.get", { collection: "cards", id: "c1" }));
    port.fromFrame({ v: 1, kind: "cancel", id: "r1" });
    port.fromFrame(request("r1", "data.v1.get", { collection: "cards", id: "c2" }));
    await waitFor(() => expect(finish).toHaveLength(2));

    // The cancelled call settles while the new one is still waiting: it answers nothing.
    finish[0]({ id: "c1", value: { n: 1 }, version: "v1" });
    await new Promise((resolve) => {
      setTimeout(resolve, 0);
    });
    expect(port.responseFor("r1")).toBeUndefined();

    finish[1]({ id: "c2", value: { n: 2 }, version: "v2" });
    await waitFor(() =>
      expect(port.responseFor("r1")).toMatchObject({ ok: true, result: { id: "c2" } }),
    );
  });

  it("reports a published revision change once and refuses later calls", async () => {
    const onRevisionChanged = vi.fn<() => void>();
    const callRpc = vi.fn<CallRpc>().mockRejectedValue(
      new SpaceApiError({
        status: 409,
        code: "CONFLICT",
        message: "The app was republished",
        details: { reason: "REVISION_CHANGED", published_revision: "rev-2" },
      }),
    );
    const { port } = start({ callRpc, onRevisionChanged });

    port.fromFrame(request("r1", "data.v1.get", { collection: "cards", id: "c1" }));
    await waitFor(() =>
      expect(port.responseFor("r1")).toMatchObject({
        ok: false,
        error: { code: "REVISION_CHANGED" },
      }),
    );
    port.fromFrame(request("r2", "data.v1.get", { collection: "cards", id: "c1" }));

    expect(port.responseFor("r2")).toMatchObject({
      ok: false,
      error: { code: "REVISION_CHANGED" },
    });
    expect(onRevisionChanged).toHaveBeenCalledTimes(1);
    expect(callRpc).toHaveBeenCalledTimes(1);
  });

  it("passes through a server error code it does not know instead of mapping the status", async () => {
    const callRpc = vi.fn<CallRpc>().mockRejectedValue(
      new SpaceApiError({
        status: 409,
        code: "FUTURE_CODE",
        message: "Stored record failed validation",
      }),
    );
    const { port } = start({ callRpc });

    port.fromFrame(request("r1", "data.v1.get", { collection: "cards", id: "c1" }));

    await waitFor(() =>
      expect(port.responseFor("r1")).toMatchObject({
        ok: false,
        error: { code: "FUTURE_CODE", message: "Stored record failed validation" },
      }),
    );
  });

  it("keeps the request ID out of the message the space shows", async () => {
    const callRpc = vi.fn<CallRpc>().mockRejectedValue(
      new SpaceApiError({
        status: 400,
        code: "CONSTRAINT_VIOLATION",
        message: "In progress holds at most 5 cards.",
        requestId: "18161a30-aaaa",
      }),
    );
    const { port } = start({ callRpc });

    port.fromFrame(request("r1", "data.v1.get", { collection: "cards", id: "c1" }));

    await waitFor(() =>
      expect(port.responseFor("r1")).toMatchObject({
        ok: false,
        error: {
          code: "CONSTRAINT_VIOLATION",
          message: "In progress holds at most 5 cards.",
          requestId: "18161a30-aaaa",
        },
      }),
    );
  });

  it.each([
    ["a lost response", new TypeError("Failed to fetch")],
    [
      "a gateway timeout",
      new SpaceApiError({ status: 504, code: "UNAVAILABLE", message: "timed out" }),
    ],
    [
      "a server failure",
      new SpaceApiError({ status: 500, code: "INTERNAL", message: "storage hiccup" }),
    ],
  ])(
    "says a change whose outcome is unknown may have been applied after %s",
    async (_, failure) => {
      const callRpc = vi.fn<CallRpc>().mockRejectedValue(failure);
      const { port } = start({ callRpc });

      port.fromFrame(
        request("r1", "data.v1.create", {
          collection: "cards",
          value: { title: "x" },
          operationId: "add-1",
        }),
      );

      await waitFor(() =>
        expect(port.responseFor("r1")).toMatchObject({
          ok: false,
          error: { mayHaveApplied: true },
        }),
      );
    },
  );

  it.each([
    [
      "a refused change",
      new SpaceApiError({ status: 403, code: "PERMISSION_DENIED", message: "no" }),
      "data.v1.create",
    ],
    [
      "a change the space refused as busy before it wrote",
      new SpaceApiError({
        status: 503,
        code: "UNAVAILABLE",
        message: "Other changes kept the space busy",
        details: { reason: "busy", retryable: true },
      }),
      "data.v1.create",
    ],
    ["a failed read", new TypeError("Failed to fetch"), "data.v1.get"],
  ])("does not say %s may have been applied", async (_, failure, method) => {
    const callRpc = vi.fn<CallRpc>().mockRejectedValue(failure);
    const { port } = start({ callRpc });

    port.fromFrame(
      method === "data.v1.get"
        ? request("r1", method, { collection: "cards", id: "c1" })
        : request("r1", method, {
            collection: "cards",
            value: { title: "x" },
            operationId: "add-1",
          }),
    );

    await waitFor(() => expect(port.responseFor("r1")).toMatchObject({ ok: false }));
    expect(port.responseFor("r1")).not.toHaveProperty("error.mayHaveApplied");
  });

  it("says a change the server answered may have been applied, though its result was unreadable", async () => {
    const callRpc = vi.fn<CallRpc>().mockResolvedValue({ unexpected: true });
    const { port } = start({ callRpc });

    port.fromFrame(
      request("r1", "data.v1.create", {
        collection: "cards",
        value: { title: "x" },
        operationId: "add-1",
      }),
    );

    await waitFor(() =>
      expect(port.responseFor("r1")).toMatchObject({
        ok: false,
        error: { code: "INTERNAL", mayHaveApplied: true },
      }),
    );
  });

  it("says a change that ran past its deadline may have been applied, and a read need not", async () => {
    vi.useFakeTimers();
    try {
      const callRpc = vi.fn<CallRpc>(
        (_method, _params, signal) =>
          new Promise((_resolve, reject) => {
            signal.addEventListener("abort", () =>
              reject(new DOMException("aborted", "AbortError")),
            );
          }),
      );
      const { port } = start({ callRpc });

      port.fromFrame(
        request("r1", "data.v1.create", {
          collection: "cards",
          value: { title: "x" },
          operationId: "add-1",
        }),
      );
      port.fromFrame(request("r2", "data.v1.get", { collection: "cards", id: "c1" }));
      await vi.advanceTimersByTimeAsync(5_000);

      expect(port.responseFor("r1")).toMatchObject({
        ok: false,
        error: { code: "DEADLINE_EXCEEDED", mayHaveApplied: true },
      });
      expect(port.responseFor("r2")).toMatchObject({
        ok: false,
        error: { code: "DEADLINE_EXCEEDED" },
      });
      expect(port.responseFor("r2")).not.toHaveProperty("error.mayHaveApplied");
    } finally {
      vi.useRealTimers();
    }
  });

  it("refuses a call to start a session, which no host supports", async () => {
    const callRpc = vi.fn<CallRpc>();
    const { port } = start({ callRpc });

    port.fromFrame(request("r1", "sessions.v1.create", { initialPrompt: "hi" }));

    await waitFor(() => expect(port.responseFor("r1")).toMatchObject({ ok: false }));
    expect(callRpc).not.toHaveBeenCalled();
  });

  describe("the viewer's decision on letting the space see their sessions", () => {
    const SESSIONS_READ_CONTEXT = {
      ...CONTEXT,
      capabilities: ["data.read" as const, "sessions.read" as const],
    };
    // Answers only when the bridge aborts the call, as the viewer's list read would at its deadline.
    const neverAnswers = (_request: unknown, signal: AbortSignal) =>
      new Promise<never>((_resolve, reject) => {
        signal.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
      });
    const sessionRequest = (id: string, method: string, deadlineMs: number) => ({
      v: 1,
      kind: "request",
      id,
      method,
      params: method === "sessions.v1.list" ? { limit: 5 } : {},
      deadlineMs,
    });

    beforeEach(() => {
      vi.useFakeTimers();
    });
    afterEach(() => {
      vi.useRealTimers();
    });

    it("holds a session call's deadline while the decision is open, then runs it from a full deadline", async () => {
      const listSessions = vi.fn(neverAnswers);
      const { port, bridge } = start({ context: SESSIONS_READ_CONTEXT, listSessions });
      port.fromFrame(sessionRequest("r1", "sessions.v1.list", 1_000));

      bridge.setConsentPending(true);
      await vi.advanceTimersByTimeAsync(5_000);
      expect(port.responseFor("r1")).toBeUndefined();

      bridge.setConsentPending(false);
      await vi.advanceTimersByTimeAsync(999);
      expect(port.responseFor("r1")).toBeUndefined();
      await vi.advanceTimersByTimeAsync(1);
      expect(port.responseFor("r1")).toMatchObject({
        ok: false,
        error: { code: "DEADLINE_EXCEEDED" },
      });
    });

    it("holds a session call that starts while the decision is open", async () => {
      const listSessions = vi.fn(neverAnswers);
      const { port, bridge } = start({ context: SESSIONS_READ_CONTEXT, listSessions });
      bridge.setConsentPending(true);
      port.fromFrame(sessionRequest("r1", "sessions.v1.list", 1_000));

      await vi.advanceTimersByTimeAsync(5_000);
      expect(port.responseFor("r1")).toBeUndefined();
      bridge.setConsentPending(false);
      await vi.advanceTimersByTimeAsync(1_000);
      expect(port.responseFor("r1")).toMatchObject({
        ok: false,
        error: { code: "DEADLINE_EXCEEDED" },
      });
    });

    it("holds a ticket call's deadline while a decision is open, as it does a session call's", async () => {
      const read = vi.fn(neverAnswers);
      const { port, bridge } = start({
        context: { ...CONTEXT, capabilities: ["tickets.read" as const] },
        tickets: { read },
      });
      bridge.setConsentPending(true);
      port.fromFrame(sessionRequest("r1", "tickets.v1.list", 1_000));

      await vi.advanceTimersByTimeAsync(5_000);
      expect(port.responseFor("r1")).toBeUndefined();
      bridge.setConsentPending(false);
      await vi.advanceTimersByTimeAsync(999);
      expect(port.responseFor("r1")).toBeUndefined();
      await vi.advanceTimersByTimeAsync(1);
      expect(port.responseFor("r1")).toMatchObject({
        ok: false,
        error: { code: "DEADLINE_EXCEEDED" },
      });
    });

    it("keeps a data call's deadline running while the decision is open", async () => {
      const callRpc = vi.fn<CallRpc>((_method, _params, signal) => neverAnswers(undefined, signal));
      const { port, bridge } = start({ context: SESSIONS_READ_CONTEXT, callRpc });
      bridge.setConsentPending(true);
      port.fromFrame({
        ...request("r1", "data.v1.get", { collection: "cards", id: "c1" }),
        deadlineMs: 1_000,
      });

      await vi.advanceTimersByTimeAsync(1_000);
      expect(port.responseFor("r1")).toMatchObject({
        ok: false,
        error: { code: "DEADLINE_EXCEEDED" },
      });
    });

    it("tells the frame when the decision opens and when it is made, once each", () => {
      const { port, bridge } = start({ context: SESSIONS_READ_CONTEXT });
      const consentEvents = () =>
        port.posted.filter(
          (message) =>
            typeof message === "object" &&
            message !== null &&
            (message as { event?: string }).event === "sessions.consent",
        );

      bridge.setConsentPending(true);
      bridge.setConsentPending(true);
      bridge.setConsentPending(false);
      expect(consentEvents()).toEqual([
        { v: 1, kind: "event", event: "sessions.consent", pending: true },
        { v: 1, kind: "event", event: "sessions.consent", pending: false },
      ]);
    });
  });

  describe("navigation", () => {
    it("opens a New session page without any capability and without calling the server", () => {
      const openPage = vi.fn((_request: SpacePageRequest) => true);
      const { port, callRpc } = start({ context: { ...CONTEXT, capabilities: [] }, openPage });

      port.fromFrame(request("r1", "navigation.v1.newSession", { prompt: "Summarize the card" }));

      expect(openPage).toHaveBeenCalledWith({
        kind: "newSession",
        prompt: "Summarize the card",
        display: "tab",
      });
      expect(port.responseFor("r1")).toEqual({
        v: 1,
        kind: "response",
        id: "r1",
        ok: true,
        result: { opened: true },
      });
      expect(callRpc).not.toHaveBeenCalled();
    });

    it("opens New session without a prompt when the space gives none", () => {
      const openPage = vi.fn((_request: SpacePageRequest) => true);
      const { port } = start({ openPage });

      port.fromFrame(request("r1", "navigation.v1.newSession", {}));

      expect(openPage).toHaveBeenCalledWith({ kind: "newSession", prompt: "", display: "tab" });
      expect(port.responseFor("r1")).toMatchObject({ ok: true });
    });

    it("opens a prefilled automation with its RRULE schedule", () => {
      const openPage = vi.fn((_request: SpacePageRequest) => true);
      const { port } = start({ openPage });

      port.fromFrame(
        request("r1", "navigation.v1.newAutomation", {
          name: " Daily refresh ",
          prompt: "Refresh the board",
          schedule: "FREQ=WEEKLY;BYDAY=MO,TU;BYHOUR=9;BYMINUTE=0",
        }),
      );

      expect(openPage).toHaveBeenCalledWith({
        kind: "newAutomation",
        name: "Daily refresh",
        prompt: "Refresh the board",
        schedule: "FREQ=WEEKLY;BYDAY=MO,TU;BYHOUR=9;BYMINUTE=0",
        display: "tab",
      });
      expect(port.responseFor("r1")).toMatchObject({ ok: true, result: { opened: true } });
    });

    it("opens a session by ID", () => {
      const openPage = vi.fn((_request: SpacePageRequest) => true);
      const { port } = start({ openPage });

      port.fromFrame(request("r1", "navigation.v1.openSession", { sessionId: "abc_123-def" }));

      expect(openPage).toHaveBeenCalledWith({
        kind: "openSession",
        sessionId: "abc_123-def",
        display: "tab",
      });
      expect(port.responseFor("r1")).toMatchObject({ ok: true, result: { opened: true } });
    });

    it("opens an external https URL", () => {
      const openPage = vi.fn((_request: SpacePageRequest) => true);
      const { port } = start({ openPage });

      port.fromFrame(
        request("r1", "navigation.v1.openUrl", {
          url: "https://example.com/issues/123?tab=all#top",
        }),
      );

      expect(openPage).toHaveBeenCalledWith({
        kind: "openUrl",
        url: "https://example.com/issues/123?tab=all#top",
      });
      expect(port.responseFor("r1")).toMatchObject({ ok: true, result: { opened: true } });
    });

    it.each([
      "http://example.com/plain",
      "javascript:alert(1)",
      "data:text/html,hello",
      "blob:https://example.com/1234",
      "file:///etc/passwd",
      "/relative/path",
      "example.com/no-scheme",
      "https://user:pass@example.com/secret",
      "https://user@example.com/secret",
      "https://example.com/bad\nline",
      "\nhttps://example.com/leading-newline",
      "https://example.com/trailing-tab\t",
      `https://example.com/${"a".repeat(SPACE_LIMITS.maxExternalUrlLength)}`,
      "",
    ])("refuses non-https, relative, or credentialed URL %j", (url) => {
      const openPage = vi.fn((_request: SpacePageRequest) => true);
      const { port } = start({ openPage });

      port.fromFrame(request("r1", "navigation.v1.openUrl", { url }));

      expect(openPage).not.toHaveBeenCalled();
      expect(port.responseFor("r1")).toMatchObject({
        ok: false,
        error: { code: "INVALID_ARGUMENT" },
      });
    });

    it("refuses navigation.v1.openUrl when navigation is off (preview mode)", () => {
      const { port } = start({ openPage: undefined });

      port.fromFrame(request("r1", "navigation.v1.openUrl", { url: "https://example.com/docs" }));

      expect(port.responseFor("r1")).toMatchObject({
        ok: false,
        error: { code: "PERMISSION_DENIED" },
      });
    });

    it.each([
      [
        "navigation.v1.newSession",
        { prompt: "Refresh", display: "panel" },
        { kind: "newSession", display: "panel" },
      ],
      ["navigation.v1.newSession", { display: "page" }, { kind: "newSession", display: "page" }],
      [
        "navigation.v1.openSession",
        { sessionId: "s1", display: "panel" },
        { kind: "openSession", display: "panel" },
      ],
      [
        "navigation.v1.newAutomation",
        { name: "Daily", prompt: "Refresh", display: "page" },
        { kind: "newAutomation", display: "page" },
      ],
    ])("passes the display the space chose for %s", (method, params, expected) => {
      const openPage = vi.fn((_request: SpacePageRequest) => true);
      const { port } = start({ openPage });

      port.fromFrame(request("r1", method, params));

      expect(openPage).toHaveBeenCalledWith(expect.objectContaining(expected));
      expect(port.responseFor("r1")).toMatchObject({ ok: true });
    });

    it.each([
      ["the host did not open the page", vi.fn((_request: SpacePageRequest) => false)],
      ["the host cannot open pages", undefined],
    ])("answers PERMISSION_DENIED when %s", (_case, openPage) => {
      const { port } = start({ openPage });

      port.fromFrame(request("r1", "navigation.v1.newSession", { prompt: "Summarize the card" }));

      expect(port.responseFor("r1")).toMatchObject({
        ok: false,
        error: { code: "PERMISSION_DENIED" },
      });
    });

    it.each([
      [
        "a prompt over the length limit",
        "navigation.v1.newSession",
        { prompt: "x".repeat(SPACE_LIMITS.maxSessionPromptLength + 1) },
      ],
      [
        "an extra parameter",
        "navigation.v1.newSession",
        { prompt: "hi", url: "https://example.com" },
      ],
      ["a session ID with a path", "navigation.v1.openSession", { sessionId: "../settings" }],
      ["an unknown display", "navigation.v1.newSession", { prompt: "hi", display: "popup" }],
      [
        "an automation in a panel",
        "navigation.v1.newAutomation",
        { name: "Daily", prompt: "Hi", display: "panel" },
      ],
      [
        "an automation without a prompt",
        "navigation.v1.newAutomation",
        { name: "Daily", prompt: " " },
      ],
      [
        "an automation schedule that is not an RRULE",
        "navigation.v1.newAutomation",
        { name: "Daily", prompt: "Hi", schedule: "0 9 * * *" },
      ],
    ])("rejects %s without opening a page", (_case, method, params) => {
      const openPage = vi.fn((_request: SpacePageRequest) => true);
      const { port } = start({ openPage });

      port.fromFrame(request("r1", method, params));

      expect(port.responseFor("r1")).toMatchObject({
        ok: false,
        error: { code: "INVALID_ARGUMENT" },
      });
      expect(openPage).not.toHaveBeenCalled();
    });
  });

  describe("actions", () => {
    it("hands a declared action to the host and answers with its receipt, without any capability", async () => {
      const requestAction = vi.fn((_request: SpaceActionRequest, _signal: AbortSignal) =>
        Promise.resolve({ actionId: "a1", delivery: "sent" }),
      );
      const { port, callRpc } = start({ context: { ...CONTEXT, capabilities: [] }, requestAction });

      port.fromFrame(
        request("r1", "agent.v1.request", { action: "run_card", params: { cardId: "c1" } }),
      );

      await waitFor(() => expect(port.responseFor("r1")).toBeDefined());
      expect(requestAction).toHaveBeenCalledWith(
        { action: "run_card", params: { cardId: "c1" } },
        expect.any(AbortSignal),
      );
      expect(port.responseFor("r1")).toEqual({
        v: 1,
        kind: "response",
        id: "r1",
        ok: true,
        result: { actionId: "a1", delivery: "sent" },
      });
      expect(callRpc).not.toHaveBeenCalled();
    });

    it("passes the host's refusal to the frame", async () => {
      const requestAction = vi.fn(() =>
        Promise.reject(
          new BridgeError(
            "PERMISSION_DENIED",
            "Running actions on this space needs Can edit space access.",
          ),
        ),
      );
      const { port } = start({ requestAction });

      port.fromFrame(request("r1", "agent.v1.request", { action: "run_card" }));

      await waitFor(() => expect(port.responseFor("r1")).toBeDefined());
      expect(port.responseFor("r1")).toMatchObject({
        ok: false,
        error: {
          code: "PERMISSION_DENIED",
          message: "Running actions on this space needs Can edit space access.",
        },
      });
    });

    it.each([
      ["an action name that is not an identifier", { action: "Run Card" }],
      ["params that are not an object", { action: "run_card", params: ["c1"] }],
      ["an extra parameter", { action: "run_card", session: "s1" }],
      ["an operation ID with a space", { action: "run_card", operationId: "req 1" }],
      ["an operation ID starting with punctuation", { action: "run_card", operationId: "_req" }],
      [
        "an operation ID over the length limit",
        { action: "run_card", operationId: "r".repeat(129) },
      ],
      ["params over the size limit", { action: "run_card", params: { notes: "x".repeat(9000) } }],
      // Fewer characters than the limit, but more UTF-8 bytes.
      [
        "multibyte params over the size limit",
        { action: "run_card", params: { notes: "é".repeat(5000) } },
      ],
    ])("rejects %s without asking the host", async (_case, params) => {
      const requestAction = vi.fn(() => Promise.resolve({}));
      const { port } = start({ requestAction });

      port.fromFrame(request("r1", "agent.v1.request", params));

      await waitFor(() => expect(port.responseFor("r1")).toBeDefined());
      expect(port.responseFor("r1")).toMatchObject({
        ok: false,
        error: { code: "INVALID_ARGUMENT" },
      });
      expect(requestAction).not.toHaveBeenCalled();
    });

    it("says an action whose delivery failed after it was queued may have been applied", async () => {
      const uncertain = Object.assign(
        new BridgeError("UNAVAILABLE", "The session stopped answering"),
        {
          notSent: false,
        },
      );
      const requestAction = vi.fn(() => Promise.reject(uncertain));
      const { port } = start({ requestAction });

      port.fromFrame(
        request("r1", "agent.v1.request", { action: "run_card", operationId: "req-1" }),
      );

      await waitFor(() =>
        expect(port.responseFor("r1")).toMatchObject({
          ok: false,
          error: { code: "UNAVAILABLE", mayHaveApplied: true },
        }),
      );
    });

    it("does not say an action refused before it was sent may have been applied", async () => {
      const refused = Object.assign(new BridgeError("UNAVAILABLE", "The session is not running"), {
        notSent: true,
      });
      const requestAction = vi.fn(() => Promise.reject(refused));
      const { port } = start({ requestAction });

      port.fromFrame(
        request("r1", "agent.v1.request", { action: "run_card", operationId: "req-1" }),
      );

      await waitFor(() => expect(port.responseFor("r1")).toMatchObject({ ok: false }));
      expect(port.responseFor("r1")).not.toHaveProperty("error.mayHaveApplied");
    });

    it("passes the frame's idempotency key to the host, and aborts it when the frame cancels", async () => {
      let signal: AbortSignal | undefined;
      const requestAction = vi.fn((_request: SpaceActionRequest, given: AbortSignal) => {
        signal = given;
        return new Promise<Record<string, unknown>>(() => {});
      });
      const { port } = start({ requestAction });

      port.fromFrame(
        request("r1", "agent.v1.request", { action: "run_card", operationId: "req-1" }),
      );
      await waitFor(() => expect(requestAction).toHaveBeenCalled());
      expect(requestAction.mock.calls[0][0]).toEqual({
        action: "run_card",
        params: {},
        operationId: "req-1",
      });
      expect(signal?.aborted).toBe(false);

      port.fromFrame({ v: 1, kind: "cancel", id: "r1" });
      await waitFor(() => expect(signal?.aborted).toBe(true));
    });

    it("answers UNSUPPORTED when the host cannot run actions", async () => {
      const { port } = start({});

      port.fromFrame(request("r1", "agent.v1.request", { action: "run_card" }));

      await waitFor(() => expect(port.responseFor("r1")).toBeDefined());
      expect(port.responseFor("r1")).toMatchObject({ ok: false, error: { code: "UNSUPPORTED" } });
    });

    it("reads action progress from the host for the given actions or the viewer’s tracked ones", async () => {
      const item = { id: "a1", status: "running" };
      const actionProgress = vi.fn((_ids: string[], _signal: AbortSignal) =>
        Promise.resolve([item]),
      );
      const { port, callRpc } = start({
        context: { ...CONTEXT, capabilities: [] },
        actionProgress,
      });

      port.fromFrame(request("r1", "agent.v1.progress", { actionIds: ["a1"] }));
      port.fromFrame(request("r2", "agent.v1.progress", {}));

      await waitFor(() => expect(port.responseFor("r2")).toBeDefined());
      expect(port.responseFor("r1")).toMatchObject({ ok: true, result: { items: [item] } });
      expect(actionProgress.mock.calls.map((call) => call[0])).toEqual([["a1"], []]);
      expect(callRpc).not.toHaveBeenCalled();
    });

    it("passes what the viewer selected, and its clearing, to the host without any capability", async () => {
      const onSelection = vi.fn();
      const { port, callRpc } = start({ context: { ...CONTEXT, capabilities: [] }, onSelection });
      const selection = {
        text: "Fix login",
        rect: { x: 10, y: 20, width: 80, height: 16 },
        occurrence: 2,
        ref: "cards/c1#title",
        label: "Card",
      };

      port.fromFrame(request("r1", "ui.v1.selection", { selection }));
      port.fromFrame(request("r2", "ui.v1.selection", { selection: null }));

      await waitFor(() => expect(port.responseFor("r2")).toBeDefined());
      expect(onSelection.mock.calls).toEqual([[selection], [null]]);
      expect(port.responseFor("r1")).toMatchObject({ ok: true, result: { shown: true } });
      expect(callRpc).not.toHaveBeenCalled();
    });

    it.each([
      ["empty text", { text: "  ", rect: { x: 0, y: 0, width: 0, height: 0 }, occurrence: 1 }],
      [
        "a rect that is not numbers",
        { text: "a", rect: { x: "left", y: 0, width: 0, height: 0 }, occurrence: 1 },
      ],
      [
        "an occurrence below one",
        { text: "a", rect: { x: 0, y: 0, width: 0, height: 0 }, occurrence: 0 },
      ],
    ])("rejects a selection with %s", async (_case, selection) => {
      const onSelection = vi.fn();
      const { port } = start({ onSelection });

      port.fromFrame(request("r1", "ui.v1.selection", { selection }));

      await waitFor(() => expect(port.responseFor("r1")).toBeDefined());
      expect(port.responseFor("r1")).toMatchObject({
        ok: false,
        error: { code: "INVALID_ARGUMENT" },
      });
      expect(onSelection).not.toHaveBeenCalled();
    });

    it.each([
      ["IDs that are not a list", { actionIds: "a1" }],
      ["an ID that is not an action ID", { actionIds: ["A 1"] }],
      ["more than 20 IDs", { actionIds: Array.from({ length: 21 }, (_, index) => `a${index}`) }],
    ])("rejects progress for %s", async (_case, params) => {
      const actionProgress = vi.fn(() => Promise.resolve([]));
      const { port } = start({ actionProgress });

      port.fromFrame(request("r1", "agent.v1.progress", params));

      await waitFor(() => expect(port.responseFor("r1")).toBeDefined());
      expect(port.responseFor("r1")).toMatchObject({
        ok: false,
        error: { code: "INVALID_ARGUMENT" },
      });
      expect(actionProgress).not.toHaveBeenCalled();
    });
  });

  describe("session list", () => {
    const session = {
      id: "s1",
      title: "Fix login",
      status: "running",
      harness: "claude-native",
      agentName: null,
      createdAt: 1,
      updatedAt: 2,
      unread: false,
      needsInput: true,
      backgroundWork: false,
    };
    const READ_CONTEXT = {
      ...CONTEXT,
      capabilities: ["data.read" as const, "sessions.read" as const],
    };

    it("answers from the host with the viewer list, not the RPC route", async () => {
      const listSessions = vi
        .fn<NonNullable<StartSpaceBridgeOptions["listSessions"]>>()
        .mockResolvedValue({
          items: [session],
          nextCursor: null,
        });
      const { port, callRpc } = start({ context: READ_CONTEXT, listSessions });

      port.fromFrame(request("r1", "sessions.v1.list", { limit: 10 }));

      await waitFor(() =>
        expect(port.responseFor("r1")).toMatchObject({
          ok: true,
          result: { items: [session], nextCursor: null },
        }),
      );
      expect(listSessions).toHaveBeenCalledWith({ limit: 10 }, expect.any(AbortSignal));
      expect(callRpc).not.toHaveBeenCalled();
    });

    it("answers PERMISSION_DENIED when the viewer does not allow it", async () => {
      const listSessions = vi
        .fn<NonNullable<StartSpaceBridgeOptions["listSessions"]>>()
        .mockResolvedValue(null);
      const { port } = start({ context: READ_CONTEXT, listSessions });

      port.fromFrame(request("r1", "sessions.v1.list", {}));

      await waitFor(() =>
        expect(port.responseFor("r1")).toMatchObject({
          ok: false,
          error: { code: "PERMISSION_DENIED" },
        }),
      );
      expect(listSessions).toHaveBeenCalledWith({ limit: 50 }, expect.any(AbortSignal));
    });

    it.each([
      ["without the sessions.read capability", CONTEXT, { limit: 10 }, "UNSUPPORTED"],
      [
        "with a limit over the page size",
        READ_CONTEXT,
        { limit: SPACE_LIMITS.maxListLimit + 1 },
        "INVALID_ARGUMENT",
      ],
    ])("refuses a list %s without asking the host", async (_case, context, params, code) => {
      const listSessions = vi.fn<NonNullable<StartSpaceBridgeOptions["listSessions"]>>();
      const { port } = start({ context, listSessions });

      port.fromFrame(request("r1", "sessions.v1.list", params));

      await waitFor(() =>
        expect(port.responseFor("r1")).toMatchObject({ ok: false, error: { code } }),
      );
      expect(listSessions).not.toHaveBeenCalled();
    });
  });

  describe("pending input", () => {
    const READ_CONTEXT = {
      ...CONTEXT,
      capabilities: ["data.read" as const, "sessions.read" as const],
    };
    const waiting = { sessionId: "s1", kind: "question" as const, count: 1, since: 1700000000 };
    type PendingInputHost = NonNullable<StartSpaceBridgeOptions["pendingInput"]>;
    const host = (overrides: Partial<PendingInputHost> = {}): PendingInputHost => ({
      read: vi.fn<PendingInputHost["read"]>().mockResolvedValue([waiting]),
      show: vi.fn<PendingInputHost["show"]>().mockResolvedValue({ token: "t1" }),
      ...overrides,
    });
    const events = (port: FakeHostPort, event: string) =>
      port.posted.filter(
        (message) =>
          typeof message === "object" &&
          message !== null &&
          (message as { event?: string }).event === event,
      );

    it("answers which sessions wait, and tells a subscribed frame only when that changes", async () => {
      const pendingInput = host();
      const { port, bridge } = start({ context: READ_CONTEXT, pendingInput });

      // Before subscribing, changes aren't pushed.
      bridge.setPendingInput([]);
      expect(events(port, "sessions.pendingInput")).toEqual([]);

      port.fromFrame(request("r1", "sessions.v1.pendingInput", { subscribe: true }));
      await waitFor(() =>
        expect(port.responseFor("r1")).toMatchObject({ ok: true, result: { items: [waiting] } }),
      );
      bridge.setPendingInput([waiting]);
      expect(events(port, "sessions.pendingInput")).toEqual([]);
      bridge.setPendingInput([]);
      bridge.setPendingInput([]);
      expect(events(port, "sessions.pendingInput")).toEqual([
        { v: 1, kind: "event", event: "sessions.pendingInput", items: [], answered: [] },
      ]);
    });

    it("names the sessions the viewer answered, and tells the frame again when only that changes", async () => {
      const pendingInput = host();
      const { port, bridge } = start({ context: READ_CONTEXT, pendingInput });
      port.fromFrame(request("r1", "sessions.v1.pendingInput", { subscribe: true }));
      await waitFor(() =>
        expect(port.responseFor("r1")).toMatchObject({ ok: true, result: { items: [waiting] } }),
      );
      // Cleared in the session: the report names it as answered, once.
      bridge.setPendingInput([], [waiting.sessionId]);
      bridge.setPendingInput([], [waiting.sessionId]);
      // When items stay identical and only answered metadata changes, the frame is notified again.
      bridge.setPendingInput([], []);
      // Pushed out of the loaded rows without an answer: the report names nothing.
      bridge.setPendingInput([waiting]);
      bridge.setPendingInput([]);
      expect(events(port, "sessions.pendingInput")).toEqual([
        {
          v: 1,
          kind: "event",
          event: "sessions.pendingInput",
          items: [],
          answered: [waiting.sessionId],
        },
        { v: 1, kind: "event", event: "sessions.pendingInput", items: [], answered: [] },
        { v: 1, kind: "event", event: "sessions.pendingInput", items: [waiting], answered: [] },
        { v: 1, kind: "event", event: "sessions.pendingInput", items: [], answered: [] },
      ]);
    });

    it("answers PERMISSION_DENIED when the viewer does not allow it", async () => {
      const pendingInput = host({
        read: vi.fn<PendingInputHost["read"]>().mockResolvedValue(null),
      });
      const { port, bridge } = start({ context: READ_CONTEXT, pendingInput });

      port.fromFrame(request("r1", "sessions.v1.pendingInput", { subscribe: true }));

      await waitFor(() =>
        expect(port.responseFor("r1")).toMatchObject({
          ok: false,
          error: { code: "PERMISSION_DENIED" },
        }),
      );
      bridge.setPendingInput([]);
      expect(events(port, "sessions.pendingInput")).toEqual([]);
    });

    it("asks the host to show a session's answer UI beside the anchor, and says when it closes", async () => {
      const pendingInput = host();
      const { port, bridge } = start({ context: READ_CONTEXT, pendingInput });
      const rect = { x: 10, y: 20, width: 80, height: 24 };

      port.fromFrame(request("r1", "sessions.v1.showPendingInput", { sessionId: "s1", rect }));

      await waitFor(() =>
        expect(port.responseFor("r1")).toMatchObject({ ok: true, result: { token: "t1" } }),
      );
      expect(pendingInput.show).toHaveBeenCalledWith(
        { sessionId: "s1", rect },
        expect.any(AbortSignal),
      );
      bridge.pendingInputClosed("t1", true);
      bridge.returnPendingInputFocus("t1");
      expect(events(port, "sessions.pendingInputClosed")).toEqual([
        { v: 1, kind: "event", event: "sessions.pendingInputClosed", token: "t1", answered: true },
      ]);
      expect(events(port, "sessions.pendingInputFocus")).toEqual([
        { v: 1, kind: "event", event: "sessions.pendingInputFocus", token: "t1" },
      ]);
    });

    it.each([
      [
        "without the sessions.read capability",
        CONTEXT,
        "sessions.v1.pendingInput",
        {},
        "UNSUPPORTED",
      ],
      [
        "with an unknown parameter, such as an answer",
        READ_CONTEXT,
        "sessions.v1.pendingInput",
        { answer: "yes" },
        "INVALID_ARGUMENT",
      ],
      [
        "without an anchor box",
        READ_CONTEXT,
        "sessions.v1.showPendingInput",
        { sessionId: "s1" },
        "INVALID_ARGUMENT",
      ],
      [
        "with an answer alongside the anchor",
        READ_CONTEXT,
        "sessions.v1.showPendingInput",
        { sessionId: "s1", rect: { x: 0, y: 0, width: 1, height: 1 }, action: "accept" },
        "INVALID_ARGUMENT",
      ],
      [
        "with a malformed session ID",
        READ_CONTEXT,
        "sessions.v1.showPendingInput",
        { sessionId: "../s1", rect: { x: 0, y: 0, width: 1, height: 1 } },
        "INVALID_ARGUMENT",
      ],
    ])(
      "refuses a call %s without asking the host",
      async (_case, context, method, params, code) => {
        const pendingInput = host();
        const { port } = start({ context, pendingInput });

        port.fromFrame(request("r1", method, params));

        await waitFor(() =>
          expect(port.responseFor("r1")).toMatchObject({ ok: false, error: { code } }),
        );
        expect(pendingInput.read).not.toHaveBeenCalled();
        expect(pendingInput.show).not.toHaveBeenCalled();
      },
    );

    it("refuses both calls where the host can't answer them", async () => {
      const { port } = start({ context: READ_CONTEXT });

      port.fromFrame(request("r1", "sessions.v1.pendingInput", {}));
      port.fromFrame(
        request("r2", "sessions.v1.showPendingInput", {
          sessionId: "s1",
          rect: { x: 0, y: 0, width: 1, height: 1 },
        }),
      );

      await waitFor(() =>
        expect(port.responseFor("r2")).toMatchObject({ ok: false, error: { code: "UNSUPPORTED" } }),
      );
      expect(port.responseFor("r1")).toMatchObject({ ok: false, error: { code: "UNSUPPORTED" } });
    });
  });

  it("closes the port after too many malformed messages", () => {
    const onClosed = vi.fn<NonNullable<StartSpaceBridgeOptions["onClosed"]>>();
    const { port } = start({ onClosed });

    for (let index = 0; index <= SPACE_LIMITS.maxProtocolViolations; index += 1) {
      port.fromFrame({ garbage: index });
    }

    expect(port.closed).toBe(true);
    expect(onClosed).toHaveBeenCalledWith("protocol_violations");
  });

  it("tells the frame when the space session starts and stops starting, once each", () => {
    const { port, bridge } = start();
    bridge.setAgentStarting(false);
    bridge.setAgentStarting(true);
    bridge.setAgentStarting(true);
    bridge.setAgentStarting(false);
    const events = port.posted.filter(
      (message) =>
        typeof message === "object" &&
        message !== null &&
        "kind" in message &&
        message.kind === "event",
    );
    expect(events).toEqual([
      { v: 1, kind: "event", event: "agent.starting", starting: true },
      { v: 1, kind: "event", event: "agent.starting", starting: false },
    ]);
    bridge.dispose();
    bridge.setAgentStarting(true);
    expect(
      port.posted.filter((message) => (message as { kind?: string }).kind === "event"),
    ).toHaveLength(2);
  });

  it("tells the frame when it goes off screen and comes back, once each", () => {
    const { port, bridge } = start();
    const visibilityEvents = () =>
      port.posted.filter((message) => (message as { event?: string }).event === "ui.visibility");
    bridge.setHidden(false);
    bridge.setHidden(true);
    bridge.setHidden(true);
    bridge.setHidden(false);
    expect(visibilityEvents()).toEqual([
      { v: 1, kind: "event", event: "ui.visibility", hidden: true },
      { v: 1, kind: "event", event: "ui.visibility", hidden: false },
    ]);
    bridge.dispose();
    bridge.setHidden(true);
    expect(visibilityEvents()).toHaveLength(2);
  });

  it("refuses a parked frame's calls without reaching the server, and serves it again once shown", async () => {
    const callRpc = vi.fn<CallRpc>().mockResolvedValue({ items: [], next_cursor: null });
    const { port, bridge } = start({ callRpc });

    bridge.setParked(true);
    port.fromFrame(request("r1", "data.v1.list", { collection: "cards" }));
    expect(port.responseFor("r1")).toMatchObject({ ok: false, error: { code: "UNAVAILABLE" } });
    expect(callRpc).not.toHaveBeenCalled();

    bridge.setParked(false);
    port.fromFrame(request("r2", "data.v1.list", { collection: "cards" }));
    await waitFor(() => expect(port.responseFor("r2")).toMatchObject({ ok: true }));
    expect(callRpc).toHaveBeenCalledTimes(1);
  });

  it("serves a frame that is off screen but not parked, so its own reads and writes still work", async () => {
    const callRpc = vi.fn<CallRpc>().mockResolvedValue({ items: [], next_cursor: null });
    const { port, bridge } = start({ callRpc });

    bridge.setHidden(true);
    port.fromFrame(request("r1", "data.v1.list", { collection: "cards" }));
    await waitFor(() => expect(port.responseFor("r1")).toMatchObject({ ok: true }));
    expect(callRpc).toHaveBeenCalledTimes(1);
  });

  it("lets a call the frame made before it was parked finish", async () => {
    let finish: (page: { items: never[]; next_cursor: null }) => void = () => {};
    const callRpc = vi.fn<CallRpc>().mockImplementation(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    const { port, bridge } = start({ callRpc });
    port.fromFrame(request("r1", "data.v1.list", { collection: "cards" }));

    bridge.setParked(true);
    finish({ items: [], next_cursor: null });

    await waitFor(() => expect(port.responseFor("r1")).toMatchObject({ ok: true }));
  });

  it("sends the app's look once with the context, then only when it changes", () => {
    const theme = { colorScheme: "dark" as const, tokens: { "--omni-bg": "#0e0b19" } };
    const { port, bridge } = start({ context: { ...CONTEXT, theme } });
    const themeEvents = () =>
      port.posted.filter((message) => (message as { event?: string }).event === "ui.theme");
    expect(port.posted).toContainEqual(
      expect.objectContaining({ kind: "init", context: expect.objectContaining({ theme }) }),
    );
    // A scheme change is sent once; its duplicate is not.
    bridge.setTheme(theme);
    bridge.setTheme({ ...theme, colorScheme: "light" });
    bridge.setTheme({ ...theme, colorScheme: "light" });
    expect(themeEvents()).toEqual([
      {
        v: 1,
        kind: "event",
        event: "ui.theme",
        theme: { colorScheme: "light", tokens: { "--omni-bg": "#0e0b19" } },
      },
    ]);
    // A palette change with the scheme unchanged is a new look, sent once.
    bridge.setTheme({ colorScheme: "light", tokens: { "--omni-bg": "#1e1a2b" } });
    bridge.setTheme({ colorScheme: "light", tokens: { "--omni-bg": "#1e1a2b" } });
    expect(themeEvents()).toHaveLength(2);
    expect(themeEvents()[1]).toMatchObject({
      theme: { colorScheme: "light", tokens: { "--omni-bg": "#1e1a2b" } },
    });
    bridge.dispose();
    bridge.setTheme(theme);
    expect(themeEvents()).toHaveLength(2);
  });

  it("reports a watch's first page with its limit, and not one-shot or later reads", async () => {
    const onWatchRead = vi.fn();
    const callRpc = vi.fn<CallRpc>().mockResolvedValue({ items: [], next_cursor: null });
    const { port } = start({ callRpc, onWatchRead });

    port.fromFrame({
      ...request("w1", "data.v1.list", { collection: "cards", limit: 25 }),
      watch: true,
    });
    port.fromFrame(request("r1", "data.v1.list", { collection: "notes", limit: 10 }));
    port.fromFrame({
      ...request("w2", "data.v1.list", { collection: "cards", limit: 25, cursor: "c1" }),
      watch: true,
    });
    await waitFor(() => expect(port.responseFor("w2")).toMatchObject({ ok: true }));

    expect(onWatchRead).toHaveBeenCalledTimes(1);
    expect(onWatchRead).toHaveBeenCalledWith("cards", 25);
  });

  it("delivers a push snapshot to the frame as its own event", () => {
    const { port, bridge } = start();
    bridge.deliverSnapshot({ cards: [{ id: "a", version: "1" }] });
    expect(port.posted.at(-1)).toMatchObject({
      kind: "event",
      event: "space.snapshot",
      collections: { cards: [{ id: "a", version: "1" }] },
      partial: false,
    });
    // A partial one says so, so the frame reconciles only the collections it names.
    bridge.deliverSnapshot({ cards: [{ id: "a", version: "2" }] }, true);
    expect(port.posted.at(-1)).toMatchObject({ event: "space.snapshot", partial: true });
  });

  describe("watch cache", () => {
    const listPage = { items: [serverDocument], next_cursor: null };
    const watchList = (id: string, extra: Record<string, unknown> = {}) => ({
      ...request(id, "data.v1.list", { collection: "cards", limit: 100, ...extra }),
      watch: true,
    });
    const cacheContext = {
      origin: "https://omnigent.example.com",
      viewerId: "1001",
      appId: "app-1",
      revisionId: "rev-1",
      capabilities: ["data.read", "data.write"],
      permissions: { writeData: true, publish: false },
      sessionId: null,
    };
    const keptPage = {
      method: "data.v1.list",
      params: { collection: "cards", limit: 100 },
      result: { items: [sdkDocument], nextCursor: null },
    };

    it("keeps a watch's first page and nothing a one-shot read returns", async () => {
      const cache = createSpaceWatchCache();
      const callRpc = vi.fn<CallRpc>().mockResolvedValue(listPage);
      const { port } = start({ callRpc, watchCache: { cache, context: cacheContext } });

      port.fromFrame(request("r1", "data.v1.list", { collection: "cards", limit: 100 }));
      await waitFor(() => expect(port.responseFor("r1")).toMatchObject({ ok: true }));
      expect(cache.readsFor(cacheContext)).toEqual([]);

      port.fromFrame(watchList("r2", { cursor: "next" }));
      await waitFor(() => expect(port.responseFor("r2")).toMatchObject({ ok: true }));
      expect(cache.readsFor(cacheContext)).toEqual([]);

      port.fromFrame(watchList("r3"));
      await waitFor(() => expect(port.responseFor("r3")).toMatchObject({ ok: true }));
      expect(cache.readsFor(cacheContext)).toEqual([
        { ...keptPage, readAt: expect.any(String), expiresAt: expect.any(String) },
      ]);
    });

    it("forgets a page read while a write was pending once the write settles", async () => {
      const cache = createSpaceWatchCache();
      let finishWrite: (value: unknown) => void = () => undefined;
      const callRpc = vi
        .fn<CallRpc>()
        .mockImplementationOnce(
          () =>
            new Promise((resolve) => {
              finishWrite = resolve;
            }),
        )
        .mockResolvedValueOnce(listPage);
      const { port } = start({ callRpc, watchCache: { cache, context: cacheContext } });

      port.fromFrame(
        request("r1", "data.v1.create", { collection: "cards", value: {}, operationId: "op-1" }),
      );
      await waitFor(() => expect(callRpc).toHaveBeenCalledTimes(1));
      port.fromFrame(watchList("r2"));
      await waitFor(() => expect(port.responseFor("r2")).toMatchObject({ ok: true }));
      // The read began after the write was sent, so it is kept while the write is pending.
      expect(cache.readsFor(cacheContext)).toHaveLength(1);

      finishWrite(serverDocument);
      await waitFor(() => expect(port.responseFor("r1")).toMatchObject({ ok: true }));
      expect(cache.readsFor(cacheContext)).toEqual([]);
    });

    it("does not keep a page the frame is refused for its size, and forgets the older one", async () => {
      const cache = createSpaceWatchCache();
      cache.store(cacheContext, keptPage as never, cache.begin(cacheContext));
      const huge = {
        ...serverDocument,
        value: { text: "x".repeat(SPACE_LIMITS.maxMessageBytes) },
      };
      const callRpc = vi.fn<CallRpc>().mockResolvedValue({ items: [huge], next_cursor: null });
      const { port } = start({ callRpc, watchCache: { cache, context: cacheContext } });

      port.fromFrame(watchList("r1"));
      await waitFor(() =>
        expect(port.responseFor("r1")).toMatchObject({
          ok: false,
          error: { code: "RESOURCE_EXHAUSTED" },
        }),
      );
      expect(cache.readsFor(cacheContext)).toEqual([]);
    });

    describe("a kept read that ends without a page", () => {
      const hangUntilAborted: CallRpc = (_method, _params, signal) =>
        new Promise((_resolve, reject) => {
          signal.addEventListener("abort", () => reject(new Error("aborted")));
        });
      const cancel = (port: FakeHostPort, id: string) =>
        port.fromFrame({ v: 1, kind: "cancel", id });
      const keepOlderPage = (cache: ReturnType<typeof createSpaceWatchCache>) =>
        cache.store(cacheContext, keptPage as never, cache.begin(cacheContext));

      it("forgets the older page when the frame cancels the read, as its deadline does", async () => {
        const cache = createSpaceWatchCache();
        keepOlderPage(cache);
        const callRpc = vi.fn<CallRpc>(hangUntilAborted);
        const { port } = start({ callRpc, watchCache: { cache, context: cacheContext } });

        port.fromFrame(watchList("r1"));
        await waitFor(() => expect(callRpc).toHaveBeenCalledTimes(1));
        cancel(port, "r1");

        await waitFor(() => expect(cache.readsFor(cacheContext)).toEqual([]));
      });

      it("keeps a newer page stored after the cancelled read began", async () => {
        const cache = createSpaceWatchCache();
        keepOlderPage(cache);
        const callRpc = vi.fn<CallRpc>(hangUntilAborted);
        const { port } = start({ callRpc, watchCache: { cache, context: cacheContext } });

        port.fromFrame(watchList("r1"));
        await waitFor(() => expect(callRpc).toHaveBeenCalledTimes(1));
        cache.store(
          cacheContext,
          { ...keptPage, result: { items: [{ id: "newer" }], nextCursor: null } } as never,
          cache.begin(cacheContext),
        );
        cancel(port, "r1");
        // Let the aborted read settle before looking.
        await new Promise((resolve) => {
          setTimeout(resolve, 0);
        });

        expect(cache.readsFor(cacheContext)[0].result.items).toEqual([{ id: "newer" }]);
      });

      it("keeps the page when the bridge is disposed with the read in flight", async () => {
        const cache = createSpaceWatchCache();
        keepOlderPage(cache);
        const callRpc = vi.fn<CallRpc>(hangUntilAborted);
        const { port, bridge } = start({ callRpc, watchCache: { cache, context: cacheContext } });

        port.fromFrame(watchList("r1"));
        await waitFor(() => expect(callRpc).toHaveBeenCalledTimes(1));
        bridge.dispose();
        await waitFor(() => expect(port.responseFor("r1")).toMatchObject({ ok: false }));

        expect(cache.readsFor(cacheContext)).toHaveLength(1);
      });
    });

    it("does not keep an empty page", async () => {
      const cache = createSpaceWatchCache();
      const callRpc = vi.fn<CallRpc>().mockResolvedValue({ items: [], next_cursor: null });
      const { port } = start({ callRpc, watchCache: { cache, context: cacheContext } });

      port.fromFrame(watchList("r1"));
      await waitFor(() => expect(port.responseFor("r1")).toMatchObject({ ok: true }));
      expect(cache.readsFor(cacheContext)).toEqual([]);
    });

    it("drops the kept page when the fresh read fails", async () => {
      const cache = createSpaceWatchCache();
      const callRpc = vi
        .fn<CallRpc>()
        .mockResolvedValueOnce(listPage)
        .mockRejectedValueOnce(
          new SpaceApiError({ status: 403, code: "PERMISSION_DENIED", message: "no access" }),
        );
      const { port } = start({ callRpc, watchCache: { cache, context: cacheContext } });

      port.fromFrame(watchList("r1"));
      await waitFor(() => expect(cache.readsFor(cacheContext)).toHaveLength(1));
      port.fromFrame(watchList("r2"));
      await waitFor(() => expect(port.responseFor("r2")).toMatchObject({ ok: false }));
      expect(cache.readsFor(cacheContext)).toEqual([]);
    });

    it("forgets the space's kept pages on a write, even a failed one, and ignores a read racing it", async () => {
      const cache = createSpaceWatchCache();
      cache.store(cacheContext, keptPage as never, cache.begin(cacheContext));
      let finishList: (page: unknown) => void = () => undefined;
      const callRpc = vi
        .fn<CallRpc>()
        .mockImplementationOnce(
          () =>
            new Promise((resolve) => {
              finishList = resolve;
            }),
        )
        .mockRejectedValueOnce(
          new SpaceApiError({ status: 409, code: "CONFLICT", message: "conflict" }),
        );
      const { port } = start({ callRpc, watchCache: { cache, context: cacheContext } });

      port.fromFrame(watchList("r1"));
      await waitFor(() => expect(callRpc).toHaveBeenCalledTimes(1));
      port.fromFrame(
        request("r2", "data.v1.create", { collection: "cards", value: {}, operationId: "op-1" }),
      );
      await waitFor(() => expect(port.responseFor("r2")).toMatchObject({ ok: false }));
      expect(cache.readsFor(cacheContext)).toEqual([]);

      finishList(listPage);
      await waitFor(() => expect(port.responseFor("r1")).toMatchObject({ ok: true }));
      expect(cache.readsFor(cacheContext)).toEqual([]);
    });
  });
});

describe("ticket reads", () => {
  const BOUND_CONTEXT = {
    ...CONTEXT,
    capabilities: ["data.read" as const, "tickets.read" as const],
    ticketsAvailable: true,
  };
  const summary = { stages: [{ id: "open", name: "Open", outcome: null, count: 3, more: false }] };
  const page = {
    items: [
      {
        id: "t1",
        number: 7,
        title: "Synthetic ticket",
        stageId: "open",
        needsInput: false,
        updatedAt: 1_700_000_000,
      },
    ],
    nextCursor: null,
  };

  it("answers summary and list from the host's bound-project read", async () => {
    const read = vi
      .fn<NonNullable<StartSpaceBridgeOptions["tickets"]>["read"]>()
      .mockResolvedValueOnce(summary)
      .mockResolvedValueOnce(page);
    const { port, callRpc } = start({ context: BOUND_CONTEXT, tickets: { read } });

    port.fromFrame(request("r1", "tickets.v1.summary", {}));
    port.fromFrame(request("r2", "tickets.v1.list", { stageId: "open", limit: 5, cursor: "c1" }));

    await waitFor(() => expect(port.responseFor("r2")).toMatchObject({ ok: true, result: page }));
    expect(port.responseFor("r1")).toMatchObject({ ok: true, result: summary });
    expect(read).toHaveBeenNthCalledWith(1, { kind: "summary" }, expect.any(AbortSignal));
    expect(read).toHaveBeenNthCalledWith(
      2,
      { kind: "list", limit: 5, stageId: "open", cursor: "c1" },
      expect.any(AbortSignal),
    );
    expect(callRpc).not.toHaveBeenCalled();
  });

  it("defaults the list limit and refuses a limit over the page size", async () => {
    const read = vi.fn<NonNullable<StartSpaceBridgeOptions["tickets"]>["read"]>(async () => page);
    const { port } = start({ context: BOUND_CONTEXT, tickets: { read } });

    port.fromFrame(request("r1", "tickets.v1.list", {}));
    port.fromFrame(
      request("r2", "tickets.v1.list", { limit: SPACE_LIMITS.maxTicketListLimit + 1 }),
    );

    await waitFor(() => expect(port.responseFor("r1")).toMatchObject({ ok: true, result: page }));
    expect(read).toHaveBeenCalledWith({ kind: "list", limit: 20 }, expect.any(AbortSignal));
    expect(port.responseFor("r2")).toMatchObject({
      ok: false,
      error: { code: "INVALID_ARGUMENT" },
    });
    expect(read).toHaveBeenCalledOnce();
  });

  it("passes a named project to the reader, and leaves it out when none is named", async () => {
    const read = vi.fn<NonNullable<StartSpaceBridgeOptions["tickets"]>["read"]>(async () => page);
    const { port } = start({ context: BOUND_CONTEXT, tickets: { read } });

    port.fromFrame(request("r1", "tickets.v1.list", { projectId: "project-2", limit: 5 }));
    port.fromFrame(request("r2", "tickets.v1.summary", { projectId: "project-2" }));
    port.fromFrame(request("r3", "tickets.v1.summary", {}));

    await waitFor(() => expect(port.responseFor("r3")).toMatchObject({ ok: true }));
    expect(read).toHaveBeenNthCalledWith(
      1,
      { kind: "list", limit: 5, projectId: "project-2" },
      expect.any(AbortSignal),
    );
    expect(read).toHaveBeenNthCalledWith(
      2,
      { kind: "summary", projectId: "project-2" },
      expect.any(AbortSignal),
    );
    expect(read).toHaveBeenNthCalledWith(3, { kind: "summary" }, expect.any(AbortSignal));
  });

  it("refuses a malformed or oversized project ID before reading", async () => {
    const read = vi.fn<NonNullable<StartSpaceBridgeOptions["tickets"]>["read"]>(async () => page);
    const { port } = start({ context: BOUND_CONTEXT, tickets: { read } });

    // `.` and `..` are path segments: the lookup would leave the one-project route.
    const malformed = ["", "project 1", "project/1", ".", "..", "x".repeat(129), 7];
    malformed.forEach((projectId, index) =>
      port.fromFrame(request(`r${index}`, "tickets.v1.list", { projectId })),
    );

    await waitFor(() =>
      expect(port.responseFor(`r${malformed.length - 1}`)).toMatchObject({
        ok: false,
        error: { code: "INVALID_ARGUMENT" },
      }),
    );
    malformed.forEach((_projectId, index) =>
      expect(port.responseFor(`r${index}`)).toMatchObject({
        ok: false,
        error: { code: "INVALID_ARGUMENT" },
      }),
    );
    expect(read).not.toHaveBeenCalled();
  });

  it("still refuses other unknown ticket parameters", async () => {
    const read = vi.fn<NonNullable<StartSpaceBridgeOptions["tickets"]>["read"]>(async () => page);
    const { port } = start({ context: BOUND_CONTEXT, tickets: { read } });

    port.fromFrame(request("r1", "tickets.v1.summary", { stage: "open" }));

    await waitFor(() =>
      expect(port.responseFor("r1")).toMatchObject({
        ok: false,
        error: { code: "INVALID_ARGUMENT" },
      }),
    );
    expect(read).not.toHaveBeenCalled();
  });

  it("answers UNSUPPORTED without reaching the RPC route when no project is bound", async () => {
    const callRpc = vi.fn<CallRpc>();
    const { port } = start({
      context: { ...BOUND_CONTEXT, ticketsAvailable: undefined },
      tickets: undefined,
      callRpc,
    });

    port.fromFrame(request("r1", "tickets.v1.summary", {}));

    await waitFor(() =>
      expect(port.responseFor("r1")).toMatchObject({
        ok: false,
        error: { code: "UNSUPPORTED" },
      }),
    );
    expect(callRpc).not.toHaveBeenCalled();
  });

  it("answers UNSUPPORTED without the tickets.read capability", async () => {
    const read = vi.fn<NonNullable<StartSpaceBridgeOptions["tickets"]>["read"]>(async () => page);
    const { port } = start({
      context: { ...CONTEXT, ticketsAvailable: true },
      tickets: { read },
    });

    port.fromFrame(request("r1", "tickets.v1.list", {}));

    await waitFor(() =>
      expect(port.responseFor("r1")).toMatchObject({
        ok: false,
        error: { code: "UNSUPPORTED", message: expect.stringContaining("tickets.read") },
      }),
    );
    expect(read).not.toHaveBeenCalled();
  });

  it("passes the reader's error code through to the frame", async () => {
    const read = vi
      .fn<NonNullable<StartSpaceBridgeOptions["tickets"]>["read"]>()
      .mockRejectedValue(new BridgeError("PERMISSION_DENIED", "No access to this project."));
    const { port } = start({ context: BOUND_CONTEXT, tickets: { read } });

    port.fromFrame(request("r1", "tickets.v1.summary", {}));

    await waitFor(() =>
      expect(port.responseFor("r1")).toMatchObject({
        ok: false,
        error: { code: "PERMISSION_DENIED", message: "No access to this project." },
      }),
    );
  });
});

describe("bridge reports", () => {
  it("reports the wire code of a data call the server refused", async () => {
    const onRpcFailed = vi.fn<(code: string) => void>();
    const callRpc = vi
      .fn<CallRpc>()
      .mockRejectedValue(
        new SpaceApiError({ status: 404, code: "NOT_FOUND", message: "Not found" }),
      );
    const { port } = start({ callRpc, onRpcFailed });

    port.fromFrame(request("r1", "data.v1.get", { collection: "cards", id: "c1" }));

    await waitFor(() => expect(port.responseFor("r1")).toBeDefined());
    expect(onRpcFailed).toHaveBeenCalledExactlyOnceWith("NOT_FOUND");
  });

  it("reports a call that never got an answer as UNAVAILABLE", async () => {
    const onRpcFailed = vi.fn<(code: string) => void>();
    const callRpc = vi.fn<CallRpc>().mockRejectedValue(new TypeError("Failed to fetch"));
    const { port } = start({ callRpc, onRpcFailed });

    port.fromFrame(request("r1", "data.v1.get", { collection: "cards", id: "c1" }));

    await waitFor(() => expect(port.responseFor("r1")).toBeDefined());
    expect(onRpcFailed).toHaveBeenCalledExactlyOnceWith("UNAVAILABLE");
  });

  it("does not report a call whose deadline ended", async () => {
    const onRpcFailed = vi.fn<(code: string) => void>();
    // Answers only when the bridge aborts it, as a real request does at its deadline.
    const callRpc = vi.fn<CallRpc>(
      (_method, _params, signal) =>
        new Promise((_resolve, reject) => {
          signal.addEventListener("abort", () =>
            reject(new DOMException("The call was aborted.", "AbortError")),
          );
        }),
    );
    const { port } = start({ callRpc, onRpcFailed });

    port.fromFrame({
      ...request("r1", "data.v1.get", { collection: "cards", id: "c1" }),
      deadlineMs: 100,
    });

    await waitFor(() =>
      expect(port.responseFor("r1")).toMatchObject({ error: { code: "DEADLINE_EXCEEDED" } }),
    );
    expect(onRpcFailed).not.toHaveBeenCalled();
  });

  it("does not report a revision change as a failed call", async () => {
    const onRpcFailed = vi.fn<(code: string) => void>();
    const onRevisionChanged = vi.fn<() => void>();
    const callRpc = vi.fn<CallRpc>().mockRejectedValue(
      new SpaceApiError({
        status: 409,
        code: "CONFLICT",
        message: "The app was republished",
        details: { reason: "REVISION_CHANGED", published_revision: "rev-2" },
      }),
    );
    const { port } = start({ callRpc, onRpcFailed, onRevisionChanged });
    port.fromFrame(request("r1", "data.v1.get", { collection: "cards", id: "c1" }));
    await waitFor(() => expect(port.responseFor("r1")).toBeDefined());

    expect(onRevisionChanged).toHaveBeenCalledOnce();
    expect(onRpcFailed).not.toHaveBeenCalled();
  });
});
