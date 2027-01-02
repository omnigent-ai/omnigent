import type * as IdentityModule from "@/lib/identity";

import { withUncommittedUserBubbles } from "@/components/chat/chatBubbleParts";
import type { AnyBlock, ElicitationBlock, ToolGroup } from "@/lib/blocks";
import { orderedTranscriptItemIds } from "@/lib/blocks";
import { itemsToBlocks } from "@/lib/itemsToBlocks";
import { buildBubbles } from "@/lib/renderItems";
import { describe, expect, it, vi } from "vitest";
import {
  bindConversationForTest,
  handleSessionEvent,
  pumpStreamEvents,
  releaseConversation,
  useChatStore,
  type FrameScheduler,
} from "./chatStore";

import {
  defaultFetchHandler,
  fetchMock,
  holdNextSessionSnapshot,
  mockResponse,
  pushableStream,
  seedSession,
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

describe("chatStore — pumpStreamEvents frame batching", () => {
  /** A 35-char delta (> the reducer's 30-char flush threshold) so each
   * one flushes exactly one text_chunk; `marker` makes chunks orderable. */
  function delta(marker: string): string {
    return sse("response.output_text.delta", { delta: `${marker.repeat(34)} ` });
  }

  /** A FrameScheduler whose pending flush the test fires by hand. */
  function manualScheduler(): {
    scheduler: FrameScheduler;
    fire: () => void;
    pending: () => boolean;
  } {
    let cb: (() => void) | null = null;
    return {
      scheduler: {
        schedule: (c) => {
          cb = c;
        },
        cancel: () => {
          cb = null;
        },
      },
      fire: () => {
        const c = cb;
        cb = null;
        if (c) c();
      },
      pending: () => cb !== null,
    };
  }

  const setState = useChatStore.setState as unknown as Parameters<typeof pumpStreamEvents>[3];
  const getState = useChatStore.getState as unknown as Parameters<typeof pumpStreamEvents>[4];

  it.each([
    { section: "still open", speakFirst: false, closeWithText: false, onScreen: false },
    { section: "closed by text", speakFirst: false, closeWithText: true, onScreen: false },
    { section: "already on screen", speakFirst: false, closeWithText: false, onScreen: true },
    { section: "after text in the reply", speakFirst: true, closeWithText: false, onScreen: false },
  ])(
    "tags a streamed thought with its item when the item arrives (section $section)",
    async ({ speakFirst, closeWithText, onScreen }) => {
      const question = userMessage("resp_question", "Question");
      useChatStore.setState({ conversationId: "conv_thought", blocks: itemsToBlocks([question]) });
      const sink = pushableStream();
      const manual = manualScheduler();
      const pump = pumpStreamEvents(
        "conv_thought",
        sink.stream,
        new AbortController(),
        setState,
        getState,
        manual.scheduler,
      );
      sink.push(sse("response.created", { id: "resp_thought", status: "in_progress", output: [] }));
      if (speakFirst) sink.push(sse("response.output_text.delta", { delta: "Let me check. " }));
      sink.push(sse("response.reasoning.started", {}));
      sink.push(sse("response.reasoning_text.delta", { delta: "plan the answer\n" }));
      if (closeWithText) sink.push(sse("response.output_text.delta", { delta: "Answer" }));
      if (onScreen) {
        await vi.waitFor(() => expect(manual.pending()).toBe(true));
        manual.fire();
        expect(useChatStore.getState().blocks.map((block) => block.type)).toContain(
          "reasoning_start",
        );
      }
      sink.push(
        sse("response.output_item.done", {
          item: {
            id: "rs_thought",
            type: "reasoning",
            status: "completed",
            response_id: "resp_thought",
            content: [{ type: "reasoning_text", text: "plan the answer\n" }],
            summary: [],
          },
        }),
      );
      sink.push("data: [DONE]\n\n");
      sink.close();
      await pump;

      // The thought still renders once, from its deltas, now tagged with the persisted item,
      // while its block identity stays in flight for reconnect and dedupe.
      const blocks = useChatStore.getState().blocks;
      expect(blocks.filter((block) => block.type === "reasoning_block")).toEqual([]);
      expect(blocks.find((block) => block.type === "reasoning_start")).toMatchObject({
        ctx: { itemId: null },
        streamedItemId: "rs_thought",
      });
      const bubbles = buildBubbles(blocks, null);
      expect(bubbles.find((bubble) => bubble.kind === "assistant")?.itemIds).toContain(
        "rs_thought",
      );
      // Placed the way the transcript does, from the fetched order extended by live blocks.
      const placed = withUncommittedUserBubbles(
        bubbles,
        [],
        [
          {
            pendingId: "pending_first",
            content: [],
            precedingItemIds: ["rs_thought", question.id],
            followingItemIds: [],
          },
        ],
        null,
        [],
        orderedTranscriptItemIds(useChatStore.getState().loadedItemIds, blocks),
      );
      expect(
        placed.map((bubble) => (bubble.kind === "assistant" ? "reply" : bubble.itemId)),
      ).toEqual([question.id, "reply", "pending_first"]);
    },
  );

  it("coalesces multiple buffered blocks into one in-order append per frame", async () => {
    useChatStore.setState({ conversationId: "conv_batch", blocks: [] });
    const sink = pushableStream();
    const controller = new AbortController();
    const manual = manualScheduler();
    void pumpStreamEvents(
      "conv_batch",
      sink.stream,
      controller,
      setState,
      getState,
      manual.scheduler,
    );

    // Open the response and stream three chunks. The first content block
    // flushes synchronously (snappy first paint); the next two buffer.
    sink.push(sse("response.created", { id: "resp_b", status: "in_progress", output: [] }));
    sink.push(delta("A"));
    sink.push(delta("B"));
    sink.push(delta("C"));
    await tick();

    // Only response_start + the first chunk have committed; B and C wait
    // in the frame buffer (proves they were NOT flushed one-per-block).
    const mid = useChatStore.getState().blocks;
    const midChunks = mid.filter((b) => b.type === "text_chunk");
    // 1 = first-content sync flush only. If 3, batching is broken (each
    // chunk committed immediately); if 0, the first-paint flush is broken.
    expect(midChunks).toHaveLength(1);
    expect(manual.pending()).toBe(true);

    // Fire one frame → B and C land together, after A, in arrival order.
    manual.fire();
    const after = useChatStore.getState().blocks;
    const chunkText = (b: AnyBlock) => (b.type === "text_chunk" ? b.text.trim()[0] : null);
    const order = after.map(chunkText).filter((c): c is string => c !== null);
    // Exactly A,B,C in order — coalesced append preserved arrival order.
    expect(order).toEqual(["A", "B", "C"]);

    controller.abort();
  });

  it("settles an approval resolved before its buffered card reaches the store", async () => {
    useChatStore.setState({ conversationId: "conv_fast_elicitation", blocks: [] });
    const sink = pushableStream();
    const controller = new AbortController();
    const manual = manualScheduler();
    void pumpStreamEvents(
      "conv_fast_elicitation",
      sink.stream,
      controller,
      setState,
      getState,
      manual.scheduler,
    );

    sink.push(sse("response.created", { id: "resp_fast", status: "in_progress", output: [] }));
    sink.push(delta("A"));
    await tick();

    sink.push(
      sse("response.elicitation_request", {
        elicitation_id: "elic_fast",
        params: {
          mode: "form",
          message: "Approve fast operation?",
          phase: "codex_mcp_elicitation",
          policy_name: "codex_native_mcp_elicitation",
          content_preview: "",
        },
      }),
    );
    sink.push(
      sse("response.elicitation_resolved", {
        elicitation_id: "elic_fast",
      }),
    );
    await tick();

    expect(manual.pending()).toBe(true);
    manual.fire();

    const card = useChatStore
      .getState()
      .blocks.find(
        (block): block is ElicitationBlock =>
          block.type === "elicitation" && block.elicitationId === "elic_fast",
      );
    expect(card?.status).toBe("responded");
    expect(card?.response).toEqual({ action: "auto_resolved" });

    controller.abort();
  });

  it("appends live command output to the running tool card", async () => {
    useChatStore.setState({ conversationId: "conv_tool_delta", blocks: [] });
    const sink = pushableStream();
    const controller = new AbortController();
    void pumpStreamEvents("conv_tool_delta", sink.stream, controller, setState, getState);

    sink.push(sse("response.created", { id: "resp_tool", status: "in_progress", output: [] }));
    sink.push(
      sse("response.output_item.done", {
        item: {
          id: "item_call",
          type: "function_call",
          response_id: "resp_tool",
          call_id: "call_123",
          name: "shell",
          arguments: '{"command":"pytest"}',
          status: "in_progress",
        },
      }),
    );
    sink.push(
      sse("response.function_call_output.delta", {
        call_id: "call_123",
        delta: "collecting ",
      }),
    );
    sink.push(
      sse("response.function_call_output.delta", {
        call_id: "call_123",
        delta: "tests...",
      }),
    );
    await tick();

    const group = useChatStore
      .getState()
      .blocks.find((b): b is ToolGroup => b.type === "tool_group");
    expect(group?.executions[0]?.output).toBe("collecting tests...");

    controller.abort();
  });

  it("keeps response_start/response_end lifecycle intact through batching", async () => {
    useChatStore.setState({
      conversationId: "conv_life",
      blocks: [],
      activeResponse: null,
      status: "idle",
    });
    const sink = pushableStream();
    const controller = new AbortController();
    const manual = manualScheduler();
    void pumpStreamEvents(
      "conv_life",
      sink.stream,
      controller,
      setState,
      getState,
      manual.scheduler,
    );

    sink.push(sse("response.created", { id: "resp_life", status: "in_progress", output: [] }));
    sink.push(delta("Z"));
    await tick();
    // response_start landed and flipped the store into the streaming
    // lifecycle synchronously (not deferred to a frame).
    expect(useChatStore.getState().activeResponse).toEqual({
      responseId: "resp_life",
      state: "streaming",
      error: null,
    });
    expect(useChatStore.getState().status).toBe("streaming");

    sink.push(
      sse("response.completed", {
        id: "resp_life",
        status: "completed",
        output: [
          {
            type: "message",
            role: "assistant",
            content: [{ type: "output_text", text: "Z done" }],
          },
        ],
      }),
    );
    sink.close();
    await tick();
    await tick();

    const blocks = useChatStore.getState().blocks;
    // response_end is force-flushed before the terminal side effects, so
    // the lifecycle markers bracket the content in order.
    expect(blocks[0]!.type).toBe("response_start");
    expect(blocks.at(-1)!.type).toBe("response_end");
    // activeResponse settled to completed and the send flag cleared —
    // the response_end branch ran after the buffer was flushed.
    expect(useChatStore.getState().activeResponse?.state).toBe("completed");
    expect(useChatStore.getState().status).toBe("idle");

    controller.abort();
  });

  it("a stale wrapper response_end does NOT downgrade a newer turn's activeResponse", async () => {
    // Hermes-native first-turn spinner bug: the runner opens an empty wrapper
    // response that completes AFTER the forwarder's per-turn id (hermes_turn_1)
    // has already taken over activeResponse. The wrapper's response_end must be
    // ignored for lifecycle — otherwise it finalizes the LIVE turn to
    // "completed", stopping its tool cards streaming (the "no spinner" bug).
    useChatStore.setState({
      conversationId: "conv_stale",
      blocks: [],
      activeResponse: null,
      status: "idle",
      sessionStatus: "idle",
    });
    const sink = pushableStream();
    const controller = new AbortController();
    const manual = manualScheduler();
    void pumpStreamEvents(
      "conv_stale",
      sink.stream,
      controller,
      setState,
      getState,
      manual.scheduler,
    );

    // 1) The empty wrapper response opens → activeResponse adopts its id.
    sink.push(sse("response.created", { id: "resp_wrap", status: "in_progress", output: [] }));
    await tick();
    expect(useChatStore.getState().activeResponse).toEqual({
      responseId: "resp_wrap",
      state: "streaming",
      error: null,
    });

    // 2) The forwarder's per-turn running edge takes over activeResponse.
    handleSessionEvent({
      type: "session_status",
      conversationId: "conv_stale",
      status: "running",
      responseId: "hermes_turn_1",
    });
    expect(useChatStore.getState().activeResponse).toEqual({
      responseId: "hermes_turn_1",
      state: "streaming",
      error: null,
    });

    // 3) The stale wrapper completes (empty). Its response_end targets
    //    resp_wrap, which is no longer the active response, so it must NOT
    //    touch activeResponse.
    sink.push(sse("response.completed", { id: "resp_wrap", status: "completed", output: [] }));
    sink.close();
    await tick();
    await tick();

    // The live turn is still streaming — its cards keep their spinner.
    expect(useChatStore.getState().activeResponse).toEqual({
      responseId: "hermes_turn_1",
      state: "streaming",
      error: null,
    });

    controller.abort();
  });

  it("dedupes a stream block whose itemId already exists (snapshot collision)", async () => {
    // Seed a block as if the snapshot hydrated item "fc_dup" already.
    const seeded: AnyBlock = {
      type: "text_done",
      ctx: { agent: null, depth: 0, turn: 0, timestamp: 0, responseId: "resp_d", itemId: "fc_dup" },
      fullText: "seeded",
      hasCodeBlocks: false,
    };
    useChatStore.setState({ conversationId: "conv_dup", blocks: [seeded] });
    const sink = pushableStream();
    const controller = new AbortController();
    const manual = manualScheduler();
    void pumpStreamEvents(
      "conv_dup",
      sink.stream,
      controller,
      setState,
      getState,
      manual.scheduler,
    );

    // Stream a function_call output item carrying the SAME item id.
    sink.push(sse("response.created", { id: "resp_d", status: "in_progress", output: [] }));
    sink.push(
      sse("response.output_item.done", {
        item: {
          type: "function_call",
          id: "fc_dup",
          call_id: "call_1",
          name: "DoThing",
          arguments: "{}",
          response_id: "resp_d",
        },
      }),
    );
    await tick();
    manual.fire();

    const withId = useChatStore.getState().blocks.filter((b) => b.ctx.itemId === "fc_dup");
    // Still exactly one block for "fc_dup": the stream copy was skipped.
    // If 2, the snapshot-collision dedup regressed and the tool would
    // render twice.
    expect(withId).toHaveLength(1);
    expect(withId[0]!.type).toBe("text_done");

    controller.abort();
  });

  it("stamps a persisted message's id onto the streamed text in the buffer instead of duplicating it", async () => {
    // Regression: the relay persists each streamed text segment at a
    // tool-call boundary and publishes it as output_item.done(message)
    // so clients learn its store-assigned id (#3146). The tool_call has
    // already closed the streamed text id-less by then, so the
    // reducer's open-section dedupe can't catch the event — the pump
    // must match it back to the streamed text_done by content and stamp
    // the id in place, not append a second copy.
    useChatStore.setState({ conversationId: "conv_stamp", blocks: [] });
    const sink = pushableStream();
    const controller = new AbortController();
    const manual = manualScheduler();
    void pumpStreamEvents(
      "conv_stamp",
      sink.stream,
      controller,
      setState,
      getState,
      manual.scheduler,
    );

    const segment = "Got it — dispatching to all three vendors now.";
    sink.push(sse("response.created", { id: "resp_s", status: "in_progress", output: [] }));
    sink.push(sse("response.output_text.delta", { delta: segment }));
    // claude-sdk tool call: the reducer closes the streamed text
    // (id-less text_done) and yields the tool group.
    sink.push(
      sse("response.output_item.done", {
        item: {
          type: "function_call",
          id: "fc_s",
          call_id: "call_s",
          name: "sys_session_send",
          arguments: "{}",
          response_id: "resp_s",
        },
      }),
    );
    // The relay's mid-turn flush publish: the persisted copy of the
    // exact text that just streamed.
    sink.push(
      sse("response.output_item.done", {
        item: {
          id: "msg_seg1",
          response_id: "resp_s",
          type: "message",
          status: "completed",
          role: "assistant",
          content: [{ type: "output_text", text: segment }],
          model: "polly",
        },
      }),
    );
    await tick();
    manual.fire();

    const blocks = useChatStore.getState().blocks;
    const dones = blocks.filter((b) => b.type === "text_done");
    // Exactly one rendered copy of the segment. If 2, the mid-turn
    // duplication regressed: the persisted copy appended next to the
    // streamed one ("◆ agent + same text" after the tool call).
    expect(dones).toHaveLength(1);
    expect(dones[0]!.type === "text_done" && dones[0]!.fullText).toBe(segment);
    // The streamed block now carries the persisted item's id, so
    // reconnect reconciliation (itemId-keyed) won't splice the
    // persisted copy in as a duplicate — the original #3146 hole.
    expect(dones[0]!.ctx.itemId).toBe("msg_seg1");
    // The text keeps its streamed position ABOVE the tool call; an
    // appended copy would render below it.
    const types = blocks.map((b) => b.type);
    expect(types.indexOf("text_done")).toBeLessThan(types.indexOf("tool_group"));

    controller.abort();
  });

  it("stamps the persisted message's id onto streamed text already committed to the store", async () => {
    // Same scenario as above, but the frame flush fires BETWEEN the
    // tool call and the persisted-message publish, so the id-less
    // streamed text_done is already in state.blocks (not the frame
    // buffer) when the message event arrives. The pump must stamp it
    // in place via the store path.
    useChatStore.setState({ conversationId: "conv_stamp2", blocks: [] });
    const sink = pushableStream();
    const controller = new AbortController();
    const manual = manualScheduler();
    void pumpStreamEvents(
      "conv_stamp2",
      sink.stream,
      controller,
      setState,
      getState,
      manual.scheduler,
    );

    const segment = "All three workers are live. Dispatching now.";
    sink.push(sse("response.created", { id: "resp_s2", status: "in_progress", output: [] }));
    sink.push(sse("response.output_text.delta", { delta: segment }));
    sink.push(
      sse("response.output_item.done", {
        item: {
          type: "function_call",
          id: "fc_s2",
          call_id: "call_s2",
          name: "sys_os_shell",
          arguments: "{}",
          response_id: "resp_s2",
        },
      }),
    );
    await tick();
    // Commit the buffered id-less text_done + tool_group to the store
    // before the persisted-message event arrives.
    manual.fire();
    const committedAt = useChatStore
      .getState()
      .blocks.findIndex((b) => b.type === "text_done" && !b.ctx.itemId);
    // Setup check: the streamed text committed id-less (the state the
    // relay's publish must reconcile against).
    expect(committedAt).toBeGreaterThanOrEqual(0);

    sink.push(
      sse("response.output_item.done", {
        item: {
          id: "msg_seg2",
          response_id: "resp_s2",
          type: "message",
          status: "completed",
          role: "assistant",
          content: [{ type: "output_text", text: segment }],
          model: "polly",
        },
      }),
    );
    await tick();
    manual.fire();

    const blocks = useChatStore.getState().blocks;
    const dones = blocks.filter((b) => b.type === "text_done");
    // One copy, stamped in place at its original index — not appended.
    expect(dones).toHaveLength(1);
    expect(dones[0]!.ctx.itemId).toBe("msg_seg2");
    expect(blocks.findIndex((b) => b.type === "text_done")).toBe(committedAt);

    controller.abort();
  });

  it("appends a persisted message whose text never streamed (non-streamed harness)", async () => {
    // The stamp path must not swallow real content: a message item
    // whose text has no streamed counterpart (no matching id-less
    // text_done) is new content and must render.
    useChatStore.setState({ conversationId: "conv_nostream", blocks: [] });
    const sink = pushableStream();
    const controller = new AbortController();
    const manual = manualScheduler();
    void pumpStreamEvents(
      "conv_nostream",
      sink.stream,
      controller,
      setState,
      getState,
      manual.scheduler,
    );

    sink.push(sse("response.created", { id: "resp_ns", status: "in_progress", output: [] }));
    sink.push(
      sse("response.output_item.done", {
        item: {
          id: "msg_ns",
          response_id: "resp_ns",
          type: "message",
          status: "completed",
          role: "assistant",
          content: [{ type: "output_text", text: "Non-streamed reply." }],
          model: "polly",
        },
      }),
    );
    await tick();
    manual.fire();

    const dones = useChatStore.getState().blocks.filter((b) => b.type === "text_done");
    // The message rendered (no streamed copy existed to stamp). If 0,
    // the stamp branch wrongly consumed a message with no streamed
    // counterpart and dropped real content.
    expect(dones).toHaveLength(1);
    expect(dones[0]!.type === "text_done" && dones[0]!.fullText).toBe("Non-streamed reply.");
    expect(dones[0]!.ctx.itemId).toBe("msg_ns");

    controller.abort();
  });

  it("drops a buffered block whose item a snapshot merge committed before the flush", async () => {
    useChatStore.setState({ conversationId: "conv_bufdup", blocks: [] });
    const sink = pushableStream();
    const controller = new AbortController();
    const manual = manualScheduler();
    void pumpStreamEvents(
      "conv_bufdup",
      sink.stream,
      controller,
      setState,
      getState,
      manual.scheduler,
    );

    // First content flushes synchronously; the function_call lands in the
    // frame buffer, where the push-time dedupe has already passed it
    // (nothing was committed under "fc_buf" yet).
    sink.push(sse("response.created", { id: "resp_bd", status: "in_progress", output: [] }));
    sink.push(delta("A"));
    sink.push(
      sse("response.output_item.done", {
        item: {
          type: "function_call",
          id: "fc_buf",
          call_id: "call_b",
          name: "DoThing",
          arguments: "{}",
          response_id: "resp_bd",
        },
      }),
    );
    await tick();
    expect(manual.pending()).toBe(true);
    expect(useChatStore.getState().blocks.some((b) => b.ctx.itemId === "fc_buf")).toBe(false);

    // A snapshot merge (bind hydration / reconnect reconcile) commits the
    // same item while it sits in the buffer — merges read only
    // `state.blocks`, so they cannot see the buffered copy.
    const merged: AnyBlock = {
      type: "text_done",
      ctx: {
        agent: null,
        depth: 0,
        turn: 0,
        timestamp: 0,
        responseId: "resp_bd",
        itemId: "fc_buf",
      },
      fullText: "merged copy",
      hasCodeBlocks: false,
    };
    useChatStore.setState((s) => ({ blocks: [...s.blocks, merged] }));

    // The flush must re-check at commit time and drop the buffered copy —
    // without that, "fc_buf" renders twice (merge insert + buffer append).
    manual.fire();
    const withId = useChatStore.getState().blocks.filter((b) => b.ctx.itemId === "fc_buf");
    expect(withId).toHaveLength(1);
    // The committed copy is the merge's, proving the buffered one was dropped.
    expect(withId[0]!.type).toBe("text_done");

    controller.abort();
  });

  it("flushes the buffered tail on clean EOF without a response_end", async () => {
    useChatStore.setState({ conversationId: "conv_eof", blocks: [] });
    const sink = pushableStream();
    const controller = new AbortController();
    const manual = manualScheduler();
    const done = pumpStreamEvents(
      "conv_eof",
      sink.stream,
      controller,
      setState,
      getState,
      manual.scheduler,
    );

    // Stream content, then close WITHOUT a response.completed — models an
    // idle proxy disconnect mid-response. B and C are buffered (A flushed
    // synchronously as first content) and no frame is ever fired.
    sink.push(sse("response.created", { id: "resp_eof", status: "in_progress", output: [] }));
    sink.push(delta("A"));
    sink.push(delta("B"));
    sink.push(delta("C"));
    await tick();
    expect(useChatStore.getState().blocks.filter((b) => b.type === "text_chunk")).toHaveLength(1);
    sink.close();
    await done;

    // The clean-EOF flush committed the buffered tail — all three chunks
    // present in order. If the buffer were just dropped in `finally`, B
    // and C (the last tokens of the turn) would be silently lost.
    const order = useChatStore
      .getState()
      .blocks.filter((b): b is Extract<AnyBlock, { type: "text_chunk" }> => b.type === "text_chunk")
      .map((b) => b.text.trim()[0]);
    expect(order).toEqual(["A", "B", "C"]);
  });

  it("lands a pending frame on its OWN conversation, never the visible one", async () => {
    // A buffered frame that fires after the user switches away must not paint
    // onto the newly-visible conversation. That used to be enforced by flush()
    // bailing on a conversationId mismatch — and it dropped the blocks. Now the
    // buffer belongs to conv_old's entry, so the blocks are kept AND the visible
    // conversation is untouched.
    const { set: setOld, get: getOld } = bindConversationForTest("conv_old");
    const sink = pushableStream();
    const controller = new AbortController();
    const manual = manualScheduler();
    void pumpStreamEvents("conv_old", sink.stream, controller, setOld, getOld, manual.scheduler);

    sink.push(sse("response.created", { id: "resp_old", status: "in_progress", output: [] }));
    sink.push(delta("A")); // first content → sync flush onto conv_old
    sink.push(delta("B")); // buffered, frame pending
    sink.push(delta("C")); // buffered, frame pending
    await tick();
    expect(manual.pending()).toBe(true);

    // The user navigates to another conversation. conv_old keeps its stream.
    bindConversationForTest("conv_new");

    manual.fire();
    expect(useChatStore.getState().conversationId).toBe("conv_new");
    // conv_new is untouched...
    expect(useChatStore.getState().blocks).toEqual([]);
    // ...and conv_old kept its own buffered output rather than discarding it.
    expect(getOld().blocks.length).toBeGreaterThan(0);
  });
});

describe("chatStore — native reply ordering", () => {
  const setState = useChatStore.setState as unknown as Parameters<typeof pumpStreamEvents>[3];
  const getState = useChatStore.getState as unknown as Parameters<typeof pumpStreamEvents>[4];

  function renderedOrder(): string[] {
    const state = useChatStore.getState();
    return withUncommittedUserBubbles(
      buildBubbles(state.blocks, state.activeResponse),
      state.pendingUserMessages,
      [],
      null,
    ).map((bubble) => (bubble.kind === "assistant" ? "reply" : bubble.kind));
  }

  it("keeps a sent message above its reply when the reply's preview streams before the receipt", async () => {
    useChatStore.setState({
      conversationId: "conv_native_order",
      abortController: new AbortController(),
      isNativeTerminalSession: true,
    });
    await useChatStore.getState().send("This is turn 1", "agent_xyz");
    const sink = pushableStream();
    const pump = pumpStreamEvents(
      "conv_native_order",
      sink.stream,
      new AbortController(),
      setState,
      getState,
    );

    sink.push(sse("response.output_text.delta", { message_id: "m1", index: 0, delta: "ast-1" }));
    await tick();
    expect(renderedOrder()).toEqual(["user", "reply"]);

    sink.push(
      sse("session.input.consumed", {
        type: "session.input.consumed",
        data: {
          item_id: "msg_turn_1",
          type: "message",
          data: { role: "user", content: [{ type: "input_text", text: "This is turn 1" }] },
        },
      }),
    );
    await tick();
    expect(useChatStore.getState().pendingUserMessages).toEqual([]);
    expect(renderedOrder()).toEqual(["user", "reply"]);

    sink.push(
      sse("response.output_item.done", {
        message_id: "m1",
        item: {
          id: "msg_reply_1",
          type: "message",
          role: "assistant",
          status: "completed",
          content: [{ type: "output_text", text: "ast-1" }],
        },
      }),
    );
    await tick();
    expect(renderedOrder()).toEqual(["user", "reply"]);

    sink.push("data: [DONE]\n\n");
    sink.close();
    await pump;
  });

  function transcript(): string[] {
    const state = useChatStore.getState();
    return withUncommittedUserBubbles(
      buildBubbles(state.blocks, state.activeResponse),
      state.pendingUserMessages,
      [],
      null,
    ).map((bubble) => {
      if (bubble.kind === "user") {
        return `you: ${bubble.content.map((c) => ("text" in c ? c.text : "")).join("")}`;
      }
      if (bubble.kind !== "assistant") return bubble.kind;
      const texts = bubble.items.flatMap((item) => (item.kind === "text" ? [item.text] : []));
      return `reply: ${texts.join(" ")}`;
    });
  }

  function replyClaims(): (string | undefined)[] {
    return useChatStore
      .getState()
      .blocks.flatMap((block) => (block.type === "text_done" ? [block.answersPendingSend] : []))
      .filter((claim) => claim !== undefined);
  }

  const preview = (messageId: string, text: string) =>
    sse("response.output_text.delta", { message_id: messageId, index: 0, delta: text });
  const consumed = (itemId: string, text: string, origin?: string) =>
    sse("session.input.consumed", {
      type: "session.input.consumed",
      data: {
        item_id: itemId,
        type: "message",
        data: {
          role: "user",
          content: [{ type: "input_text", text }],
          ...(origin !== undefined ? { origin } : {}),
        },
      },
    });
  const replyDone = (messageId: string, itemId: string, text: string) =>
    sse("response.output_item.done", {
      message_id: messageId,
      item: {
        id: itemId,
        type: "message",
        role: "assistant",
        status: "completed",
        content: [{ type: "output_text", text }],
      },
    });
  const sessionStatus = (status: "running" | "idle") =>
    sse("session.status", { conversation_id: "conv_native_turns", status });

  /** A native session whose first turn has been answered and gone idle. */
  async function afterFirstTurn() {
    useChatStore.setState({
      conversationId: "conv_native_turns",
      abortController: new AbortController(),
      isNativeTerminalSession: true,
      blocks: [],
      pendingUserMessages: [],
      activeResponse: null,
      status: "idle",
      sessionStatus: "idle",
    });
    const sink = pushableStream();
    const pump = pumpStreamEvents(
      "conv_native_turns",
      sink.stream,
      new AbortController(),
      setState,
      getState,
    );
    await useChatStore.getState().send("turn 1", "agent_xyz");
    sink.push(consumed("msg_turn_1", "turn 1"));
    sink.push(preview("m1", "ast-1"));
    sink.push(replyDone("m1", "msg_reply_1", "ast-1"));
    sink.push(sessionStatus("idle"));
    await tick();
    expect(transcript()).toEqual(["you: turn 1", "reply: ast-1"]);
    return {
      sink,
      finish: async () => {
        sink.push("data: [DONE]\n\n");
        sink.close();
        await pump;
      },
    };
  }

  const storedMessage = (
    id: string,
    responseId: string,
    role: "user" | "assistant",
    text: string,
  ) => ({
    id,
    response_id: responseId,
    type: "message" as const,
    role,
    status: "completed" as const,
    content: [{ type: role === "user" ? "input_text" : "output_text", text }],
  });

  it.each([
    { receiptFirst: true, interrupted: false, recoveredFirst: false },
    { receiptFirst: false, interrupted: false, recoveredFirst: false },
    { receiptFirst: false, interrupted: true, recoveredFirst: false },
    { receiptFirst: false, interrupted: true, recoveredFirst: true },
  ])(
    "starts a new turn for a later send whose reply streams before its receipt (receipt first: $receiptFirst, missed chunk: $interrupted, reconcile first: $recoveredFirst)",
    async ({ receiptFirst, interrupted, recoveredFirst }) => {
      const { sink, finish } = await afterFirstTurn();
      await useChatStore.getState().send("turn 2", "agent_xyz");
      if (interrupted) {
        sink.push(sse("response.output_text.delta", { message_id: "m2", index: 0, delta: "ast" }));
        sink.push(sse("response.output_text.delta", { message_id: "m2", index: 2, delta: "-2" }));
        await vi.waitFor(() =>
          expect(useChatStore.getState().blocks).toContainEqual(
            expect.objectContaining({ fullText: "ast-2", previewInterrupted: true }),
          ),
        );
      } else {
        sink.push(preview("m2", "ast-2"));
      }
      await tick();
      const answered = ["you: turn 1", "reply: ast-1", "you: turn 2", "reply: ast-2"];
      expect(transcript()).toEqual(answered);

      let releaseReconcile: (() => void) | undefined;
      if (interrupted) {
        // Settling an interrupted preview reconciles with the server; hold it past the receipt.
        seedSession("conv_native_turns", [
          storedMessage("msg_turn_1", "resp_1", "user", "turn 1"),
          storedMessage("msg_reply_1", "resp_1", "assistant", "ast-1"),
          storedMessage("msg_turn_2", "resp_2", "user", "turn 2"),
          storedMessage("msg_reply_2", "resp_2", "assistant", "ast-2"),
        ] as Parameters<typeof seedSession>[1]);
        releaseReconcile = holdNextSessionSnapshot("conv_native_turns");
      }
      const receipt = consumed("msg_turn_2", "turn 2");
      const done = replyDone("m2", "msg_reply_2", "ast-2");
      const receiptLanded = () => expect(useChatStore.getState().pendingUserMessages).toEqual([]);
      const replyLanded = () =>
        expect(useChatStore.getState().blocks.map((block) => block.ctx.itemId)).toContain(
          "msg_reply_2",
        );
      const settle = async (event: string, landed: () => void) => {
        sink.push(event);
        await vi.waitFor(landed);
        expect(transcript()).toEqual(answered);
      };
      const reconcile = async () => {
        const beforeReconcile = useChatStore.getState().failedInputs;
        releaseReconcile!();
        // The reconcile replaces failedInputs from the snapshot.
        await vi.waitFor(() =>
          expect(useChatStore.getState().failedInputs).not.toBe(beforeReconcile),
        );
        expect(transcript()).toEqual(answered);
      };
      if (receiptFirst) {
        await settle(receipt, receiptLanded);
        await settle(done, replyLanded);
      } else {
        await settle(done, replyLanded);
        // The snapshot acknowledges the send before its receipt arrives.
        if (recoveredFirst) await reconcile();
        await settle(receipt, receiptLanded);
      }
      if (releaseReconcile !== undefined && !recoveredFirst) await reconcile();
      expect(useChatStore.getState().pendingUserMessages).toEqual([]);
      expect(replyClaims()).toEqual([]);
      await finish();
    },
  );

  it.each([
    { droppedBy: "send reply", event: null },
    {
      droppedBy: "policy event",
      event: sse("response.policy_denied", { reason: "blocked", phase: "input" }),
    },
    {
      droppedBy: "session rotation",
      event: sse("session.superseded", {
        conversation_id: "conv_native_turns",
        target_conversation_id: "conv_native_next",
      }),
    },
    {
      droppedBy: "side chat",
      event: sse("session.btw_sidechat", {
        conversation_id: "conv_native_turns",
        question: "turn 2",
        answer: "aside",
        truncated: false,
      }),
    },
  ])(
    "releases the reply claimed by a send dropped without a receipt (dropped by: $droppedBy)",
    async ({ event }) => {
      const { sink, finish } = await afterFirstTurn();
      let denyPost: (() => void) | undefined;
      if (event === null) {
        fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
          if (String(input).endsWith("/v1/sessions/conv_native_turns/events")) {
            return new Promise<Response>((resolve) => {
              denyPost = () => resolve(mockResponse({ queued: false, denied: true }));
            });
          }
          return defaultFetchHandler(input, init);
        });
      }
      const sending = useChatStore.getState().send("turn 2", "agent_xyz");
      sink.push(preview("m2", "ast-2"));
      await vi.waitFor(() => expect(replyClaims()).toHaveLength(1));

      if (event === null) {
        await vi.waitFor(() => expect(denyPost).toBeDefined());
        denyPost!();
        await sending;
      } else {
        await sending;
        sink.push(event);
        await vi.waitFor(() => expect(useChatStore.getState().pendingUserMessages).toEqual([]));
      }
      expect(useChatStore.getState().pendingUserMessages).toEqual([]);
      expect(replyClaims()).toEqual([]);
      await finish();
    },
  );

  it("keeps a message sent mid-turn below the rest of the running reply", async () => {
    const { sink, finish } = await afterFirstTurn();
    await useChatStore.getState().send("turn 2", "agent_xyz");
    sink.push(sessionStatus("running"));
    sink.push(consumed("msg_turn_2", "turn 2"));
    sink.push(preview("m2", "ast-2"));
    await tick();
    await useChatStore.getState().send("steer", "agent_xyz");
    sink.push(replyDone("m2", "msg_reply_2", "ast-2"));
    sink.push(preview("m3", "ast-2b"));
    await tick();
    expect(transcript()).toEqual([
      "you: turn 1",
      "reply: ast-1",
      "you: turn 2",
      "reply: ast-2 ast-2b",
      "you: steer",
    ]);
    expect(replyClaims()).toEqual([]);
    await finish();
  });

  it("leaves a reply owed to input typed in the terminal below that input", async () => {
    const { sink, finish } = await afterFirstTurn();
    sink.push(consumed("msg_typed", "typed in the terminal"));
    await tick();
    await useChatStore.getState().send("turn 3", "agent_xyz");
    sink.push(preview("m2", "ast-typed"));
    await tick();
    expect(transcript()).toEqual([
      "you: turn 1",
      "reply: ast-1",
      "you: typed in the terminal",
      "reply: ast-typed",
      "you: turn 3",
    ]);
    expect(replyClaims()).toEqual([]);
    await finish();
  });

  it.each([{ merged: false }, { merged: true }])(
    "gives the reply to input the agent received before the pending send (already merged: $merged)",
    async ({ merged }) => {
      const { sink, finish } = await afterFirstTurn();
      await useChatStore.getState().send("turn 2", "agent_xyz");
      sink.push(preview("m2", "ast-loop"));
      await tick();
      if (merged) {
        // A snapshot merge can insert the mirrored item before its receipt arrives.
        const loopItem = {
          ...storedMessage("msg_loop", "resp_loop", "user", "check CI"),
          origin: "loop",
        };
        useChatStore.setState((s) => ({
          blocks: [
            ...s.blocks,
            ...itemsToBlocks([loopItem as Parameters<typeof itemsToBlocks>[0][0]]),
          ],
        }));
      }
      sink.push(consumed("msg_loop", "check CI", "loop"));
      await tick();
      expect(transcript()).toEqual([
        "you: turn 1",
        "reply: ast-1",
        "you: check CI",
        "reply: ast-loop",
        "you: turn 2",
      ]);
      expect(replyClaims()).toEqual([]);
      await finish();
    },
  );

  it("keeps the reply below a send when the previous turn's interrupt record lands first", async () => {
    const { sink, finish } = await afterFirstTurn();
    await useChatStore.getState().send("turn 2", "agent_xyz");
    sink.push(consumed("msg_interrupt", "[Request interrupted by user]"));
    sink.push(preview("m2", "ast-2"));
    await tick();
    const answered = [
      "you: turn 1",
      "reply: ast-1",
      "you: [Request interrupted by user]",
      "you: turn 2",
      "reply: ast-2",
    ];
    expect(transcript()).toEqual(answered);
    sink.push(consumed("msg_turn_2", "turn 2"));
    await tick();
    expect(transcript()).toEqual(answered);
    await finish();
  });
});

describe("chatStore — pumpStreamEvents end reasons", () => {
  const setState = useChatStore.setState as unknown as Parameters<typeof pumpStreamEvents>[3];
  const getState = useChatStore.getState as unknown as Parameters<typeof pumpStreamEvents>[4];
  // Commit synchronously so each pushed frame lands without waiting a frame.
  const immediate: FrameScheduler = { schedule: (cb) => cb(), cancel: () => {} };

  it("returns 'server_closed' when the stream ends with the [DONE] sentinel", async () => {
    useChatStore.setState({ conversationId: "conv_done", blocks: [] });
    const sink = pushableStream();
    const done = pumpStreamEvents(
      "conv_done",
      sink.stream,
      new AbortController(),
      setState,
      getState,
      immediate,
    );
    sink.push("data: [DONE]\n\n");
    sink.close();
    // [DONE] = deliberate server close → the loop must NOT reconnect.
    expect(await done).toBe("server_closed");
  });

  it("returns 'dropped' when the byte stream closes without [DONE]", async () => {
    useChatStore.setState({ conversationId: "conv_eof2", blocks: [] });
    const sink = pushableStream();
    const done = pumpStreamEvents(
      "conv_eof2",
      sink.stream,
      new AbortController(),
      setState,
      getState,
      immediate,
    );
    sink.close();
    // Bare close (idle proxy FIN) reads as a transport drop → reconnectable.
    expect(await done).toBe("dropped");
  });

  it("returns 'dropped' when the stream errors (e.g. net::ERR_HTTP2_PROTOCOL_ERROR)", async () => {
    useChatStore.setState({ conversationId: "conv_err", blocks: [] });
    const sink = pushableStream();
    const done = pumpStreamEvents(
      "conv_err",
      sink.stream,
      new AbortController(),
      setState,
      getState,
      immediate,
    );
    sink.error(new Error("net::ERR_HTTP2_PROTOCOL_ERROR"));
    expect(await done).toBe("dropped");
  });

  it("leaves session lifecycle untouched on a dropped connection", async () => {
    // Model a turn in flight. The pump must NOT flip it to failed on a
    // drop — the reconnect loop owns lifecycle, so a recycle stays silent.
    useChatStore.setState({
      conversationId: "conv_keep",
      blocks: [],
      status: "streaming",
      sessionStatus: "running",
      activeResponse: { responseId: "resp_k", state: "streaming", error: null },
    });
    const sink = pushableStream();
    const done = pumpStreamEvents(
      "conv_keep",
      sink.stream,
      new AbortController(),
      setState,
      getState,
      immediate,
    );
    sink.error();
    expect(await done).toBe("dropped");
    const st = useChatStore.getState();
    expect(st.sessionStatus).toBe("running");
    expect(st.status).toBe("streaming");
    expect(st.activeResponse).toEqual({ responseId: "resp_k", state: "streaming", error: null });
  });

  it("keeps pumping when the user switches to another conversation", async () => {
    // Switching away used to end the pump ("switched"), because one shared
    // `blocks` array meant a background pump would corrupt the visible
    // transcript. Each conversation now owns its state, so backgrounding is not
    // a reason to stop — it is the entire feature. Only disposal ends the pump.
    const { set: setA, get: getA } = bindConversationForTest("conv_sw_a");
    const sink = pushableStream();
    const done = pumpStreamEvents(
      "conv_sw_a",
      sink.stream,
      new AbortController(),
      setA,
      getA,
      immediate,
    );
    sink.push(sse("response.created", { id: "resp_sw", status: "in_progress", output: [] }));
    await tick();
    bindConversationForTest("conv_sw_b");
    // A 34-char + trailing-space delta flushes a chunk, so the next for-await
    // iteration runs the pump's liveness guard — which conv_sw_a still passes.
    sink.push(sse("response.output_text.delta", { delta: `${"z".repeat(34)} ` }));
    await tick();
    // Still running: the delta landed on conv_sw_a, not on the visible one.
    expect(getA().blocks.length).toBeGreaterThan(0);
    expect(useChatStore.getState().blocks).toEqual([]);
    sink.push("data: [DONE]\n\n");
    sink.close();
    expect(await done).toBe("server_closed");
  });

  it("returns 'switched' once its conversation is evicted", async () => {
    // The end reason survives for the case it now describes: the entry is gone
    // (evicted or deleted), so there is nowhere to write and nothing to reopen.
    const { set: setA, get: getA } = bindConversationForTest("conv_sw_gone");
    const sink = pushableStream();
    const done = pumpStreamEvents(
      "conv_sw_gone",
      sink.stream,
      new AbortController(),
      setA,
      getA,
      immediate,
    );
    sink.push(sse("response.created", { id: "resp_sw", status: "in_progress", output: [] }));
    await tick();
    releaseConversation("conv_sw_gone");
    sink.push(sse("response.output_text.delta", { delta: `${"z".repeat(34)} ` }));
    expect(await done).toBe("switched");
  });

  it("returns 'aborted' when the controller aborts mid-stream", async () => {
    const controller = new AbortController();
    useChatStore.setState({ conversationId: "conv_abrt2", blocks: [] });
    const sink = pushableStream();
    const done = pumpStreamEvents(
      "conv_abrt2",
      sink.stream,
      controller,
      setState,
      getState,
      immediate,
    );
    sink.push(sse("response.created", { id: "resp_abrt", status: "in_progress", output: [] }));
    await tick();
    controller.abort();
    sink.push(sse("response.output_text.delta", { delta: `${"z".repeat(34)} ` }));
    expect(await done).toBe("aborted");
  });
});
