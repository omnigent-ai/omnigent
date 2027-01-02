// Guards which keys cancel a sent prompt and which prompts Ctrl+C may put back in the composer.
import { afterEach, describe, expect, it, vi } from "vitest";

import type { AnyBlock, UserMessageBlock } from "@/lib/blocks";
import * as identity from "@/lib/identity";

import { isCancelSentPromptKey, unansweredPromptText } from "./cancelSentPrompt";

const CTX = { agent: null, depth: 0, turn: 0, timestamp: 0, responseId: "", itemId: null };

function prompt(text: string, extra: Partial<UserMessageBlock> = {}): UserMessageBlock {
  return {
    type: "user_message",
    ctx: { ...CTX, itemId: "item_1" },
    content: [{ type: "input_text", text }],
    ...extra,
  };
}

const KEY = {
  key: "c",
  code: "KeyC",
  ctrlKey: true,
  metaKey: false,
  altKey: false,
  shiftKey: false,
};

describe("isCancelSentPromptKey", () => {
  it("matches Ctrl+C, including a non-Latin layout's KeyC", () => {
    expect(isCancelSentPromptKey(KEY)).toBe(true);
    expect(isCancelSentPromptKey({ ...KEY, key: "C" })).toBe(true);
    expect(isCancelSentPromptKey({ ...KEY, key: "с" })).toBe(true);
  });

  it.each([
    { ctrlKey: false },
    { metaKey: true },
    { altKey: true },
    { shiftKey: true },
    { key: "v", code: "KeyV" },
    { key: "j", code: "KeyC" },
  ])("ignores %j", (change) => {
    expect(isCancelSentPromptKey({ ...KEY, ...change })).toBe(false);
  });
});

describe("unansweredPromptText", () => {
  afterEach(() => vi.restoreAllMocks());

  const reasoning: AnyBlock = { type: "reasoning_chunk", ctx: CTX, text: "thinking" };
  const answer: AnyBlock = { type: "text_chunk", ctx: CTX, text: "Sure" };

  it("returns the latest prompt when the agent has not answered", () => {
    expect(unansweredPromptText([answer, prompt("fix the bug")], [])).toBe("fix the bug");
    expect(unansweredPromptText([prompt("fix the bug"), reasoning], [])).toBe("fix the bug");
  });

  it("returns null once the agent has produced output", () => {
    expect(unansweredPromptText([prompt("fix the bug"), answer], [])).toBeNull();
  });

  it("returns null while a sent prompt is still pending delivery", () => {
    const pending = [{ text: "next" }] as unknown as Parameters<typeof unansweredPromptText>[1];
    expect(unansweredPromptText([prompt("fix the bug")], pending)).toBeNull();
  });

  it("skips prompts the viewer cannot edit back", () => {
    vi.spyOn(identity, "getCurrentUserId").mockReturnValue("user-a");
    expect(
      unansweredPromptText(
        [prompt("mine", { ctx: { ...CTX, itemId: "i", createdBy: "user-a" } })],
        [],
      ),
    ).toBe("mine");
    expect(
      unansweredPromptText(
        [prompt("theirs", { ctx: { ...CTX, itemId: "i", createdBy: "user-b" } })],
        [],
      ),
    ).toBeNull();
    expect(
      unansweredPromptText([prompt("unsaved", { ctx: { ...CTX, itemId: null } })], []),
    ).toBeNull();
    expect(unansweredPromptText([prompt("every hour", { origin: "loop" })], [])).toBeNull();
    const fromSession = "[Message from session 9b8b26c8edfd40d781c0d13a04fa5c0b]\nrun the tests";
    expect(unansweredPromptText([prompt(fromSession)], [])).toBeNull();
    expect(
      unansweredPromptText(
        [prompt(fromSession, { ctx: { ...CTX, itemId: "i", createdBy: "user-a" } })],
        [],
      ),
    ).toBeNull();
    expect(unansweredPromptText([prompt("[System: session resumed]")], [])).toBeNull();
    expect(unansweredPromptText([prompt("   ")], [])).toBeNull();
    expect(unansweredPromptText([], [])).toBeNull();
  });

  it.each(["input_image", "input_file"] as const)(
    "returns null for a prompt with an %s attachment, which only its text could restore",
    (type) => {
      const attached = prompt("look at this");
      attached.content.push({ type, file_id: "file_1" });
      expect(unansweredPromptText([attached], [])).toBeNull();
    },
  );
});
