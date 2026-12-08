import type * as IdentityModule from "@/lib/identity";
import { describe, expect, it, vi } from "vitest";

import { buildBubbles } from "@/lib/renderItems";
import { type FrameScheduler, pumpStreamEvents, useChatStore } from "@/store/chatStore";
import { pushableStream, sse, tick } from "@/store/chatStore.testHarness";
import { ottoTranscriptView } from "./ottoChat";
import { ottoHidesBlock } from "./ottoSessionPresentation";

vi.mock("@/lib/identity", async (importOriginal) => {
  const actual = await importOriginal<typeof IdentityModule>();
  return {
    ...actual,
    getCurrentAuthorId: vi.fn<() => string | null>(() => null),
    getCurrentUserId: vi.fn<() => string | null>(() => null),
    subscribeIdentity: vi.fn(actual.subscribeIdentity),
  };
});

const SESSION = "otto_session";
const setState = useChatStore.setState as unknown as Parameters<typeof pumpStreamEvents>[3];
const getState = useChatStore.getState as unknown as Parameters<typeof pumpStreamEvents>[4];

/** A frame scheduler the test flushes by hand, so every streamed frame lands before a check. */
function manualScheduler(): { scheduler: FrameScheduler; fire: () => void } {
  let pending: (() => void) | null = null;
  return {
    scheduler: {
      schedule: (callback) => {
        pending = callback;
      },
      cancel: () => {
        pending = null;
      },
    },
    fire: () => {
      const callback = pending;
      pending = null;
      callback?.();
    },
  };
}

function consumed(itemId: string, data: Record<string, unknown>, createdBy?: string): string {
  return sse("session.input.consumed", {
    data: {
      item_id: itemId,
      type: "message",
      data: { role: "user", ...data },
      ...(createdBy ? { created_by: createdBy } : {}),
    },
  });
}

const delta = (text: string) => sse("response.output_text.delta", { delta: text });
const created = (id: string) => sse("response.created", { id, status: "in_progress", output: [] });
const completed = (id: string) =>
  sse("response.completed", { id, status: "completed", output: [] });
const outputItem = (item: Record<string, unknown>) => sse("response.output_item.done", { item });

/** What Otto's chat shows from the streamed rows alone, before its items poll catches up. */
function shownNow(): string {
  const state = useChatStore.getState();
  const hides = ottoHidesBlock(ottoTranscriptView([]), state.automaticResponseIds);
  return JSON.stringify(
    buildBubbles(
      state.blocks.filter((block) => !hides(block)),
      state.activeResponse,
    ),
  );
}

describe("Otto's chat while a background turn streams", () => {
  it("never shows its work, shows what Otto tells the person at once, and streams the person's turns", async () => {
    useChatStore.setState({
      conversationId: SESSION,
      blocks: [],
      activeResponse: null,
      status: "idle",
      automaticResponseIds: [],
    });
    const sink = pushableStream();
    const controller = new AbortController();
    const manual = manualScheduler();
    void pumpStreamEvents(SESSION, sink.stream, controller, setState, getState, manual.scheduler);
    const shown: string[] = [];
    const step = async (frame: string) => {
      sink.push(frame);
      await tick();
      manual.fire();
      shown.push(shownNow());
    };

    // The person's own turn streams live.
    await step(
      consumed(
        "asked",
        { content: [{ type: "input_text", text: "What needs me today?" }] },
        "person@example.com",
      ),
    );
    await step(created("resp_person"));
    await step(delta("Two things need you today, and both are small ones. "));
    expect(shown.at(-1)).toContain("Two things need you today");
    await step(completed("resp_person"));

    // A background turn: the doorbell, notes, a tool call, a tell, then more notes.
    await step(
      consumed("bell", {
        content: [{ type: "input_text", text: "You have new mail." }],
        is_meta: true,
      }),
    );
    await step(created("resp_background"));
    await step(delta("Checking the Lead's reply before I say anything to anyone. "));
    await step(
      outputItem({
        type: "function_call",
        id: "runner_call",
        call_id: "toolu_mail",
        name: "assistant_mail",
        arguments: "{}",
        status: "completed",
        response_id: "resp_background",
      }),
    );
    await step(
      outputItem({
        type: "function_call_output",
        id: "runner_output",
        call_id: "toolu_mail",
        output: "{}",
        response_id: "resp_background",
      }),
    );
    await step(
      outputItem({
        type: "message",
        id: "told",
        role: "assistant",
        origin: "tell_person",
        response_id: "task_told",
        content: [{ type: "output_text", text: "The Lead replied: the build is queued." }],
      }),
    );
    expect(shown.at(-1)).toContain("The Lead replied: the build is queued.");
    await step(delta("Noting that for later; nothing else to send right now. "));
    await step(completed("resp_background"));

    for (const frame of shown) {
      expect(frame).not.toContain("Checking the Lead's reply");
      expect(frame).not.toContain("Noting that for later");
      expect(frame).not.toContain("assistant_mail");
      expect(frame).not.toContain("You have new mail");
    }
    expect(shown.at(-1)).toContain("Two things need you today");
    expect(shown.at(-1)).toContain("The Lead replied: the build is queued.");
    controller.abort();
  });
});
