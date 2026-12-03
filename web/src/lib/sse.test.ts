// Vitest cases for `parseEvent` — the raw-SSE-JSON → typed-event mapping —
// and `withStallGuard` — the byte-level silence watchdog.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { parseEvent, parseSseStream, withStallGuard } from "./sse";
import type {
  ElicitationResolved,
  MessageDone,
  ReasoningDone,
  SessionStatusEvent,
  SessionSupersededEvent,
  StreamEvent,
  TextDelta,
  ToolResult,
} from "./events";

describe("parseSseStream", () => {
  function byteStream(input: string, chunkSize: number): ReadableStream<Uint8Array> {
    const bytes = new TextEncoder().encode(input);
    let offset = 0;
    return new ReadableStream({
      pull(controller) {
        if (offset === bytes.length) {
          controller.close();
          return;
        }
        const end = Math.min(offset + chunkSize, bytes.length);
        controller.enqueue(bytes.subarray(offset, end));
        offset = end;
      },
    });
  }

  async function collectEvents(
    stream: ReadableStream<Uint8Array>,
    result = { sawDone: false },
  ): Promise<StreamEvent[]> {
    const events: StreamEvent[] = [];
    for await (const event of parseSseStream(stream, result)) events.push(event);
    return events;
  }

  it.each([16_384, 65_536])(
    "scans a fragmented %i-character tool result in linear work",
    async (outputLength) => {
      const output = "x".repeat(outputLength);
      const item = {
        type: "function_call_output",
        id: "output-large",
        response_id: "response-large",
        call_id: "call-large",
        output,
      };
      const input = `event: response.output_item.done\ndata: ${JSON.stringify({ item })}\n\n`;
      const stream = byteStream(input, 64);
      const originalIndexOf = String.prototype.indexOf;
      const originalIncludes = String.prototype.includes;
      let scannedCharacters = 0;
      const scanNewline = (text: string, from = 0): number => {
        const index = originalIndexOf.call(text, "\n", from);
        scannedCharacters += (index === -1 ? text.length : index + 1) - from;
        return index;
      };
      const indexOfSpy = vi.spyOn(String.prototype, "indexOf").mockImplementation(function (
        this: string,
        search,
        from,
      ) {
        return search === "\n" ? scanNewline(this, from) : originalIndexOf.call(this, search, from);
      });
      const includesSpy = vi.spyOn(String.prototype, "includes").mockImplementation(function (
        this: string,
        search,
        from,
      ) {
        return search === "\n"
          ? scanNewline(this, from) !== -1
          : originalIncludes.call(this, search, from);
      });
      let events: StreamEvent[];
      try {
        events = await collectEvents(stream);
      } finally {
        indexOfSpy.mockRestore();
        includesSpy.mockRestore();
      }
      expect(events).toEqual([
        {
          type: "tool_result",
          callId: item.call_id,
          output,
          itemId: item.id,
          responseId: item.response_id,
        } satisfies ToolResult,
      ]);
      expect(scannedCharacters).toBeLessThanOrEqual(input.length * 2);
    },
  );

  it.each([1, 2, 7, 64, 4096])(
    "preserves CRLF, UTF-8, malformed-frame recovery and DONE with %i-byte chunks",
    async (chunkSize) => {
      const input = [
        'data: {"delta":"orphan"}',
        "event: response.output_text.delta",
        "data: malformed",
        'data: {"delta":"unpaired"}',
        "event: response.output_text.delta",
        "",
        'data: {"delta":"cleared"}',
        "event: unsupported",
        "data: {}",
        "event: response.output_text.delta",
        `data: ${JSON.stringify({ delta: "hé😀" })}`,
        "",
        "event: response.output_text.delta",
        'data: {"delta":"after"}',
        "",
        "data: [DONE]",
        "",
        "event: response.output_text.delta",
        'data: {"delta":"too late"}',
        "",
      ].join("\r\n");
      const result = { sawDone: false };
      const events = await collectEvents(byteStream(input, chunkSize), result);
      expect(events).toMatchObject([
        { type: "text_delta", delta: "hé😀" },
        { type: "text_delta", delta: "after" },
      ]);
      expect(result.sawDone).toBe(true);
    },
  );

  it("preserves the order of a large batch of events in one transport chunk", async () => {
    const deltas = Array.from({ length: 2000 }, (_value, index) => `delta-${index}`);
    const input =
      deltas
        .map((delta) => `event: response.output_text.delta\ndata: ${JSON.stringify({ delta })}\n\n`)
        .join("") + "data: [DONE]\n";
    const result = { sawDone: false };
    const events = await collectEvents(byteStream(input, input.length), result);
    expect(events.map((event) => (event.type === "text_delta" ? event.delta : event.type))).toEqual(
      deltas,
    );
    expect(result.sawDone).toBe(true);
  });

  it("emits complete data lines at EOF but ignores an unterminated trailing line", async () => {
    const input =
      'event: response.output_text.delta\ndata: {"delta":"complete"}\n\n' +
      'event: response.output_text.delta\ndata: {"delta":"partial"}';
    const result = { sawDone: false };
    expect(await collectEvents(byteStream(input, 7), result)).toMatchObject([
      { type: "text_delta", delta: "complete" },
    ]);
    expect(result.sawDone).toBe(false);
  });

  it.each(["done", "consumer"])("cancels the source after %s termination", async (termination) => {
    const cancel = vi.fn();
    const input =
      'event: response.output_text.delta\ndata: {"delta":"first"}\n\n' +
      (termination === "done" ? "data: [DONE]\n" : "");
    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(new TextEncoder().encode(input));
      },
      cancel,
    });
    const result = { sawDone: false };
    const events: StreamEvent[] = [];
    for await (const event of parseSseStream(stream, result)) {
      events.push(event);
      if (termination === "consumer") break;
    }
    expect(events).toMatchObject([{ type: "text_delta", delta: "first" }]);
    expect(result.sawDone).toBe(termination === "done");
    expect(cancel).toHaveBeenCalledTimes(1);
  });
});

describe("withStallGuard", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  /** An upstream byte stream the test feeds, plus a cancel probe. */
  function upstream(): {
    stream: ReadableStream<Uint8Array>;
    push: (s: string) => void;
    cancelled: () => boolean;
  } {
    let ctrl: ReadableStreamDefaultController<Uint8Array> | null = null;
    let cancelled = false;
    const stream = new ReadableStream<Uint8Array>({
      start(c) {
        ctrl = c;
      },
      cancel() {
        cancelled = true;
      },
    });
    return {
      stream,
      push: (s) => ctrl!.enqueue(new TextEncoder().encode(s)),
      cancelled: () => cancelled,
    };
  }

  it("passes chunks through while bytes flow, then trips on silence", async () => {
    const up = upstream();
    let stalled = 0;
    const reader = withStallGuard(up.stream, {
      stallMs: 1_000,
      onStall: () => (stalled += 1),
    }).getReader();

    // Bytes inside the window pass through and re-arm the timer.
    up.push("a");
    expect(new TextDecoder().decode((await reader.read()).value)).toBe("a");
    await vi.advanceTimersByTimeAsync(900);
    up.push("b");
    expect(new TextDecoder().decode((await reader.read()).value)).toBe("b");
    expect(stalled).toBe(0);

    // Silence past the window: the upstream is cancelled and the guarded
    // stream ends cleanly (done, not an error) — the same shape as a
    // transport drop, which consumers answer with a reconnect.
    const pending = reader.read();
    await vi.advanceTimersByTimeAsync(1_100);
    expect((await pending).done).toBe(true);
    expect(stalled).toBe(1);
    expect(up.cancelled()).toBe(true);
  });

  it("propagates a consumer cancel upstream without tripping", async () => {
    const up = upstream();
    let stalled = 0;
    const guarded = withStallGuard(up.stream, { stallMs: 1_000, onStall: () => (stalled += 1) });

    await guarded.cancel();
    expect(up.cancelled()).toBe(true);

    // The armed timer was cleared: silence after cancel is not a stall.
    await vi.advanceTimersByTimeAsync(5_000);
    expect(stalled).toBe(0);
  });
});

describe("parseEvent — response.failed", () => {
  const response = {
    id: "resp_failed",
    status: "failed",
    model: "polly",
    error: { code: "ValueError", message: "The harness failed." },
  };

  it("preserves the failure source alongside the response's agent identity", () => {
    expect(parseEvent("response.failed", { source: "harness", response })).toMatchObject({
      type: "response_failed",
      source: "harness",
      response,
    });
  });

  it("does not invent a source when the server omits it", () => {
    const event = parseEvent("response.failed", { response });
    expect(event).toMatchObject({ type: "response_failed", response });
    expect(event).not.toHaveProperty("source");
  });
});

describe("parseEvent — response.output_text.delta", () => {
  it("parses a plain delta with no streaming identifiers", () => {
    // Ordinary in-process task streaming: only `delta` is present, and
    // the native-scoping fields stay undefined so downstream treats it
    // as response-scoped (not message-scoped) text.
    const ev = parseEvent("response.output_text.delta", { delta: "Hi" });
    expect(ev).toEqual({
      type: "text_delta",
      delta: "Hi",
      messageId: undefined,
      index: undefined,
      final: undefined,
    } satisfies TextDelta);
  });

  it("threads message_id / index / final for claude-native streaming", () => {
    const ev = parseEvent("response.output_text.delta", {
      delta: "Hel",
      message_id: "m1",
      index: 0,
      final: false,
    });
    // All three native fields surface so the store can scope, order, and
    // finalize the in-flight buffer. index 0 and final false must NOT be
    // coerced to undefined (they're meaningful falsy values).
    expect(ev).toEqual({
      type: "text_delta",
      delta: "Hel",
      messageId: "m1",
      index: 0,
      final: false,
    } satisfies TextDelta);
  });

  it("ignores wrong-typed streaming identifiers rather than poisoning the buffer", () => {
    const ev = parseEvent("response.output_text.delta", {
      delta: "x",
      message_id: 7,
      index: "0",
      final: "yes",
    });
    // A malformed field is dropped (left undefined), so the delta still
    // renders as plain text instead of keying a buffer on garbage.
    expect(ev).toEqual({
      type: "text_delta",
      delta: "x",
      messageId: undefined,
      index: undefined,
      final: undefined,
    } satisfies TextDelta);
  });

  it("returns null when delta is not a string", () => {
    expect(parseEvent("response.output_text.delta", { delta: { text: "bad" } })).toBeNull();
  });
});

describe("parseEvent — response.output_item.done (message)", () => {
  it("carries the native preview id finalized by the item", () => {
    const ev = parseEvent("response.output_item.done", {
      message_id: "codex:thread_1:turn_1:agentMessage:item_1",
      item: {
        id: "it_1",
        type: "message",
        response_id: "resp_1",
        content: [{ type: "output_text", text: "done" }],
      },
    });
    expect(ev).toEqual({
      type: "message_done",
      content: [{ type: "output_text", text: "done" }],
      itemId: "it_1",
      responseId: "resp_1",
      messageId: "codex:thread_1:turn_1:agentMessage:item_1",
    } satisfies MessageDone);
  });

  it("carries a known assistant phase and drops an unknown one", () => {
    const item = { id: "it_1", type: "message", response_id: "resp_1", content: [] };
    const known = parseEvent("response.output_item.done", {
      item: { ...item, phase: "final_answer" },
    });
    expect(known).toMatchObject({ type: "message_done", phase: "final_answer" });
    const unknown = parseEvent("response.output_item.done", {
      item: { ...item, phase: "summary" },
    });
    expect(unknown).not.toHaveProperty("phase");
  });
});

describe("parseEvent — response.output_item.done (reasoning)", () => {
  it("parses a persisted reasoning item into reasoning_done", () => {
    // A settled thought mirrored by a native harness (claude-native
    // thinking blocks) or persisted by an SDK turn. Content/summary
    // blocks join with "\n\n", matching the history path
    // (`itemsToBlocks.reasoningToBlock`).
    const ev = parseEvent("response.output_item.done", {
      item: {
        id: "it_1",
        type: "reasoning",
        response_id: "resp_1",
        model: "claude-native-ui",
        summary: [{ type: "summary_text", text: "a summary" }],
        content: [
          { type: "reasoning_text", text: "first thought" },
          { type: "reasoning_text", text: "second thought" },
        ],
      },
    });
    expect(ev).toEqual({
      type: "reasoning_done",
      text: "first thought\n\nsecond thought",
      summary: "a summary",
      itemId: "it_1",
      responseId: "resp_1",
    } satisfies ReasoningDone);
  });

  it("drops a reasoning item with no readable text (redacted)", () => {
    // Redacted reasoning carries only encrypted content — nothing a
    // user could read on any surface, so no dead section is emitted.
    const ev = parseEvent("response.output_item.done", {
      item: {
        id: "it_1",
        type: "reasoning",
        response_id: "resp_1",
        summary: [],
        content: null,
        encrypted_content: "opaque",
      },
    });
    expect(ev).toBeNull();
  });
});

describe("parseEvent — session.superseded", () => {
  it("parses the carrier + redirect target", () => {
    const ev = parseEvent("session.superseded", {
      conversation_id: "conv_old",
      target_conversation_id: "conv_new",
      reason: "clear",
    });
    expect(ev).toEqual({
      type: "session_superseded",
      conversationId: "conv_old",
      targetConversationId: "conv_new",
      reason: "clear",
    } satisfies SessionSupersededEvent);
  });

  it.each(["rewind", "role_restart"] as const)("keeps a %s reason", (reason) => {
    const ev = parseEvent("session.superseded", {
      conversation_id: "conv_old",
      target_conversation_id: "conv_new",
      reason,
    });
    expect(ev).toMatchObject({ type: "session_superseded", reason });
  });

  it("returns null when the target conversation id is missing", () => {
    expect(parseEvent("session.superseded", { conversation_id: "conv_old" })).toBeNull();
  });

  it("returns null when the carrier conversation id is missing", () => {
    expect(parseEvent("session.superseded", { target_conversation_id: "conv_new" })).toBeNull();
  });
});

describe("parseEvent — session.status (blocked_on)", () => {
  function blockedOn(data: Record<string, unknown>): string | undefined {
    const ev = parseEvent("session.status", {
      conversation_id: "conv_a",
      status: "running",
      ...data,
    });
    return (ev as SessionStatusEvent | null)?.blockedOn;
  }

  it("threads the reason so the indicator can name what the agent is parked on", () => {
    expect(blockedOn({ blocked_on: "permission prompt" })).toBe("permission prompt");
  });

  it("leaves it undefined when absent (the session is not parked)", () => {
    expect(blockedOn({})).toBeUndefined();
  });

  it("ignores an empty or non-string reason rather than rendering a blank one", () => {
    expect(blockedOn({ blocked_on: "" })).toBeUndefined();
    expect(blockedOn({ blocked_on: 7 })).toBeUndefined();
  });
});

describe("parseEvent — session.status (background_task_count)", () => {
  function bgCount(data: Record<string, unknown>): number | undefined {
    const ev = parseEvent("session.status", { conversation_id: "conv_a", status: "idle", ...data });
    return (ev as SessionStatusEvent | null)?.backgroundTaskCount;
  }

  it("threads a positive count so the indicator can show 'N background tasks still running'", () => {
    expect(bgCount({ background_task_count: 3 })).toBe(3);
  });

  it("keeps an explicit 0 (authoritative clear) rather than collapsing it to undefined", () => {
    // A Stop hook reporting zero remaining shells must reach the store as `0`
    // so the sticky tally clears; `undefined` would leave a finished shell's
    // indicator stuck on screen.
    expect(bgCount({ background_task_count: 0 })).toBe(0);
  });

  it("leaves the count undefined when the field is absent (no information)", () => {
    // The PTY-activity `idle` carries no count; absent must stay sticky-safe
    // (undefined), distinct from an authoritative 0.
    expect(bgCount({})).toBeUndefined();
  });

  it("ignores a non-numeric or negative count", () => {
    expect(bgCount({ background_task_count: "2" })).toBeUndefined();
    expect(bgCount({ background_task_count: -1 })).toBeUndefined();
  });
});

describe("parseEvent — session.status (background_tasks detail)", () => {
  function bgTasks(data: Record<string, unknown>) {
    const ev = parseEvent("session.status", { conversation_id: "conv_a", status: "idle", ...data });
    return (ev as SessionStatusEvent | null)?.backgroundTasks;
  }

  it("threads the per-shell detail so the UI can list the shells", () => {
    expect(
      bgTasks({
        background_task_count: 2,
        background_tasks: [
          {
            id: "a",
            type: "shell",
            status: "running",
            description: "Wait for CI",
            command: "sleep 120",
          },
          { description: "Build check" },
        ],
      }),
    ).toEqual([
      {
        id: "a",
        type: "shell",
        status: "running",
        description: "Wait for CI",
        command: "sleep 120",
      },
      { description: "Build check" },
    ]);
  });

  it("drops non-object entries and entries with no usable string field", () => {
    expect(
      bgTasks({ background_tasks: ["garbage", 5, null, { description: "keep me" }, { id: 42 }] }),
    ).toEqual([{ description: "keep me" }]);
  });

  it("leaves detail undefined when absent, not an array, or empty after filtering", () => {
    expect(bgTasks({})).toBeUndefined();
    expect(bgTasks({ background_tasks: "nope" })).toBeUndefined();
    expect(bgTasks({ background_tasks: [] })).toBeUndefined();
    expect(bgTasks({ background_tasks: ["junk", 1] })).toBeUndefined();
  });
});

describe("parseEvent — session.status (background_agents)", () => {
  function agents(status: string, data: Record<string, unknown>) {
    const ev = parseEvent("session.status", { conversation_id: "conv_a", status, ...data });
    return (ev as SessionStatusEvent | null)?.backgroundAgents;
  }

  it("names the agents a claude-native waiting edge waits on", () => {
    expect(
      agents("waiting", {
        background_agents: [{ id: "a1", type: "subagent", description: "Audit" }, "junk"],
      }),
    ).toEqual([{ id: "a1", type: "subagent", description: "Audit" }]);
  });

  it("ignores agents on any edge other than waiting", () => {
    expect(agents("running", { background_agents: [{ id: "a1" }] })).toBeUndefined();
    expect(agents("waiting", {})).toBeUndefined();
  });
});

describe("parseEvent — session.mcp_startup", () => {
  it("parses a per-server startup map for the MCP startup band", () => {
    const ev = parseEvent("session.mcp_startup", {
      conversation_id: "conv_a",
      servers: {
        safe: { status: "failed", error: "handshake failed" },
        "storage-console": { status: "starting", error: null },
      },
    });
    expect(ev).toEqual({
      type: "session_mcp_startup",
      conversationId: "conv_a",
      servers: {
        safe: { status: "failed", error: "handshake failed" },
        "storage-console": { status: "starting", error: null },
      },
    });
  });

  it("skips entries with unknown statuses instead of dropping the frame", () => {
    // A partial map still updates the band; a bogus status must not reach
    // the store where it would render an unknown state.
    const ev = parseEvent("session.mcp_startup", {
      conversation_id: "conv_a",
      servers: {
        ok: { status: "ready" },
        bad: { status: "exploded" },
      },
    });
    expect(ev).toEqual({
      type: "session_mcp_startup",
      conversationId: "conv_a",
      servers: { ok: { status: "ready", error: null } },
    });
  });

  it("rejects frames without a conversation id or servers map", () => {
    expect(parseEvent("session.mcp_startup", { servers: {} })).toBeNull();
    expect(
      parseEvent("session.mcp_startup", { conversation_id: "conv_a", servers: "nope" }),
    ).toBeNull();
  });
});

describe("parseEvent — response.output_item.done error level", () => {
  it("lifts level: info onto the error event and omits it otherwise", () => {
    const item = {
      id: "err_1",
      response_id: "resp_1",
      type: "error",
      source: "harness",
      code: "codex_thread_reset",
      message: "Codex started a fresh thread.",
    };
    const info = parseEvent("response.output_item.done", { item: { ...item, level: "info" } });
    expect(info).toMatchObject({
      type: "error",
      error: { code: "codex_thread_reset", level: "info" },
    });
    const plain = parseEvent("response.output_item.done", { item });
    const plainError = plain?.type === "error" ? plain.error : null;
    expect(plainError).not.toBeNull();
    expect(plainError).not.toHaveProperty("level");
  });

  it("keeps a classified item's title, cause and remediation for the live card", () => {
    const message =
      'Pi model error: 404 {"type":"error","error":{"type":"not_found_error",' +
      '"message":"model: anthropic/claude-opus-4-8"}}';
    const item = {
      id: "err_2",
      response_id: "resp_2",
      type: "error",
      source: "execution",
      code: "RuntimeError",
      message,
      title: "Model unavailable",
      cause: message,
      remediation: "Choose a different model with the model picker or /model.",
    };
    const ev = parseEvent("response.output_item.done", { item });
    expect(ev).toMatchObject({
      type: "error",
      source: "execution",
      itemId: "err_2",
      responseId: "resp_2",
      error: {
        code: "RuntimeError",
        message,
        title: "Model unavailable",
        cause: message,
        remediation: item.remediation,
      },
    });
    const error = ev?.type === "error" ? ev.error : null;
    expect(error).not.toHaveProperty("level");
  });
});

describe("parseEvent — response.compaction.in_progress", () => {
  it("threads started_at so the elapsed counter anchors to the true start", () => {
    // The server stamps every re-announcement of a long compaction with the
    // FIRST report's wall-clock time; parse must surface it or the spinner
    // restarts from each event's receive time (and from ~0 after a reload).
    const ev = parseEvent("response.compaction.in_progress", { started_at: 1_700_000_123 });
    expect(ev).toEqual({ type: "compaction_in_progress", startedAtS: 1_700_000_123 });
  });

  it("omits startedAtS when the emitter does not track a start", () => {
    const ev = parseEvent("response.compaction.in_progress", {});
    expect(ev).toEqual({ type: "compaction_in_progress" });
  });
});

describe("parseEvent — response.elicitation_resolved", () => {
  it("keeps the verdict the server delivered", () => {
    // A prompt answered on another surface (native terminal popup, second
    // tab, approve page) resolves with a real verdict. Dropping it here is
    // what forced every such card to the ambiguous "Resolved elsewhere"
    // pill instead of Approved/Rejected.
    const ev = parseEvent("response.elicitation_resolved", {
      elicitation_id: "elic_1",
      action: "accept",
    });
    expect(ev).toEqual({
      type: "elicitation_resolved",
      elicitationId: "elic_1",
      action: "accept",
    } satisfies ElicitationResolved);
  });

  it("omits a missing or unknown action rather than inventing one", () => {
    // Tool-result auto-resolves publish no action; a malformed value must
    // not leak through as a fake verdict.
    const noAction = parseEvent("response.elicitation_resolved", {
      elicitation_id: "elic_2",
    });
    expect(noAction).toEqual({
      type: "elicitation_resolved",
      elicitationId: "elic_2",
    } satisfies ElicitationResolved);
    const junkAction = parseEvent("response.elicitation_resolved", {
      elicitation_id: "elic_3",
      action: "explode",
    });
    expect(junkAction).toEqual({
      type: "elicitation_resolved",
      elicitationId: "elic_3",
    } satisfies ElicitationResolved);
  });

  it("keeps the unanswered reason on a verdict-less clear", () => {
    // The server's deferred clear (hook stopped waiting, nobody answered)
    // says why there is no verdict; dropping it rendered the same
    // "Resolved elsewhere" pill as an answer given on another surface.
    const ev = parseEvent("response.elicitation_resolved", {
      elicitation_id: "elic_4",
      reason: "unanswered",
    });
    expect(ev).toEqual({
      type: "elicitation_resolved",
      elicitationId: "elic_4",
      reason: "unanswered",
    } satisfies ElicitationResolved);
    const junkReason = parseEvent("response.elicitation_resolved", {
      elicitation_id: "elic_5",
      reason: "because",
    });
    expect(junkReason).toEqual({
      type: "elicitation_resolved",
      elicitationId: "elic_5",
    } satisfies ElicitationResolved);
    // A verdict and a no-verdict reason are exclusive: the verdict wins.
    const both = parseEvent("response.elicitation_resolved", {
      elicitation_id: "elic_6",
      action: "decline",
      reason: "unanswered",
    });
    expect(both).toEqual({
      type: "elicitation_resolved",
      elicitationId: "elic_6",
      action: "decline",
    } satisfies ElicitationResolved);
  });
});

describe("parseEvent — a2ui.action.accepted", () => {
  it("parses the transient action-accepted event", () => {
    expect(
      parseEvent("a2ui.action.accepted", {
        type: "a2ui.action.accepted",
        instance_id: "inst_1",
        action_id: "act_1",
        component_id: "submit",
        revision: 3,
        action_cursor: 4,
      }),
    ).toEqual({
      type: "a2ui_action_accepted",
      instanceId: "inst_1",
      actionId: "act_1",
      componentId: "submit",
      revision: 3,
      actionCursor: 4,
    });
  });

  it("drops a frame without an instance or cursor", () => {
    expect(parseEvent("a2ui.action.accepted", { component_id: "submit" })).toBeNull();
  });
});
