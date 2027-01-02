// @vitest-environment node
import { describe, expect, it } from "vitest";

import type { Bubble } from "./renderItems";
import {
  isSideChatCommand,
  sideChatHasAnswer,
  sideChatSendToMainPrompt,
  supportsSideChat,
  usesNativeSideChatFork,
} from "./sideChat";

describe("isSideChatCommand", () => {
  it("matches a /side command with a question", () => {
    expect(isSideChatCommand("/side why is the sky blue?")).toBe(true);
  });

  it("ignores near-misses so ordinary messages still reach the chat", () => {
    expect(isSideChatCommand("/sidebar tweak")).toBe(false); // needs the space
    expect(isSideChatCommand("/side")).toBe(false); // no question
    expect(isSideChatCommand("/side   ")).toBe(false); // blank question
    expect(isSideChatCommand("ask /side later")).toBe(false); // not a command
    expect(isSideChatCommand("")).toBe(false);
  });
});

describe("supportsSideChat", () => {
  it("enables side chat for every harness (generic fork-and-continue)", () => {
    expect(supportsSideChat("codex-native", true)).toBe(true);
    expect(supportsSideChat("claude-native", true)).toBe(true);
    expect(supportsSideChat("codex-sdk", true)).toBe(true);
  });

  it("is off when there is no harness", () => {
    expect(supportsSideChat(null, true)).toBe(false);
    expect(supportsSideChat(undefined, true)).toBe(false);
    expect(supportsSideChat("", true)).toBe(false);
  });

  it("is off for a viewer who can't start side chats", () => {
    expect(supportsSideChat("claude-native", false)).toBe(false);
  });
});

describe("usesNativeSideChatFork", () => {
  it("is on only for codex-native (its in-process ephemeral fork)", () => {
    expect(usesNativeSideChatFork("codex-native")).toBe(true);
    expect(usesNativeSideChatFork("claude-native")).toBe(false);
    expect(usesNativeSideChatFork("codex-sdk")).toBe(false);
    expect(usesNativeSideChatFork(null)).toBe(false);
  });
});

function assistantBubble(texts: { text: string; phase?: "commentary" | "final_answer" }[]): Bubble {
  return {
    kind: "assistant",
    responseId: "r1",
    stableId: "a1",
    lifecycle: "completed",
    error: null,
    items: texts.map(({ text, phase }, index) => ({
      kind: "text",
      itemId: `t${index}`,
      text,
      final: true,
      ...(phase ? { phase } : {}),
    })),
  } as Bubble;
}

describe("sideChatHasAnswer", () => {
  it("is false until the side chat has a final text reply", () => {
    expect(sideChatHasAnswer([])).toBe(false);
    expect(sideChatHasAnswer([assistantBubble([{ text: "  " }])])).toBe(false);
    expect(sideChatHasAnswer([assistantBubble([{ text: "Looking", phase: "commentary" }])])).toBe(
      false,
    );
  });

  it("is true once the side chat has answered", () => {
    expect(sideChatHasAnswer([assistantBubble([{ text: "Use option B." }])])).toBe(true);
  });
});

describe("sideChatSendToMainPrompt", () => {
  it("names the main session and the tool", () => {
    expect(sideChatSendToMainPrompt("sess-main-1")).toBe(
      "Please write a short summary of this side chat and send it to the main chat " +
        "(session sess-main-1) with sys_session_message.",
    );
  });
});
