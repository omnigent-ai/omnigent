// Guards when a Lead's newest reply leaves a question open for the owner, and which of its
// Factory blocks the chat can pin.
import { describe, expect, it, vi } from "vitest";
import { type AnyBlock, type BlockContext, LIVE_ITEM_PREFIX } from "./blocks";
import type * as FactoryFencesModule from "./factoryFences";
import { parseFactoryFence } from "./factoryFences";
import {
  newestReplyItemFences,
  openFactoryQuestion,
  openFactoryQuestionReply,
} from "./factoryReply";

// Counts each parse of a Factory block, so a test can tell a cached text from a parsed one.
vi.mock("./factoryFences", async (importOriginal) => {
  const actual = await importOriginal<typeof FactoryFencesModule>();
  return { ...actual, parseFactoryFence: vi.fn(actual.parseFactoryFence) };
});

const ctx: BlockContext = {
  agent: null,
  depth: 0,
  turn: 0,
  timestamp: 0,
  responseId: "r1",
  itemId: null,
};
const user = (text: string): AnyBlock => ({
  type: "user_message",
  ctx,
  content: [{ type: "input_text", text }],
});
const text = (fullText: string, extra: object = {}): AnyBlock =>
  ({
    type: "text_done",
    ctx,
    fullText,
    hasCodeBlocks: fullText.includes("```"),
    ...extra,
  }) as AnyBlock;
const marker = (type: "response_start" | "response_end"): AnyBlock => ({ type, ctx }) as AnyBlock;
const toolGroup: AnyBlock = { type: "tool_group", ctx, executions: [], iteration: 0 };
const ask = (question: string) =>
  `Next up.\n\n\`\`\`factory-question\nQuestion: ${question}\nSuggested answer: Owners\n\`\`\`\n`;
const TEAM = '```factory-team\n{"roles": [{"id": "orchestrator", "summary": "Leads"}]}\n```';

const quoted = (markdown: string) => markdown.replace(/^/gm, "> ");
const listed = (markdown: string) => `- ${markdown.replace(/\n(?=.)/g, "\n  ")}`;

describe("openFactoryQuestion", () => {
  it.each([
    ["at the top level", ask("Who is it for?")],
    ["in a quote", quoted(ask("Who is it for?"))],
    ["in a list item", listed(ask("Who is it for?"))],
  ])("reads the question the newest reply ends on %s, past its turn markers", (_case, reply) => {
    const blocks = [user("/setup-project"), marker("response_start"), text(reply)];
    expect(openFactoryQuestion([...blocks, marker("response_end")], 0)).toEqual({
      kind: "question",
      question: "Who is it for?",
      suggestion: "Owners",
    });
  });

  it("stays open past a notice that the owner's answer didn't send, but not past another error", () => {
    const failed = (extra: object) =>
      ({ type: "error", ctx, message: "Network down", ...extra }) as AnyBlock;
    const reply = [user("/setup-project"), text(ask("Who is it for?"))];
    const unsent = failed({ unansweredSend: { stableId: "s1" } });
    expect(openFactoryQuestion([...reply, unsent], 0)).toMatchObject({
      question: "Who is it for?",
    });
    expect(openFactoryQuestion([...reply, failed({})], 0)).toBeNull();
  });

  it("waits for a native reply's posted message, not its live preview", () => {
    const at = (itemId: string) => ({ ctx: { ...ctx, itemId } });
    const preview = text(ask("Who is it for?"), at(`${LIVE_ITEM_PREFIX}m1`));
    expect(openFactoryQuestion([user("Go"), preview, marker("response_end")], 0)).toBeNull();
    const posted = text(ask("Who is it for?"), at("m1"));
    expect(openFactoryQuestion([user("Go"), posted, marker("response_end")], 0)).toMatchObject({
      question: "Who is it for?",
    });
  });

  it.each<[string, AnyBlock[], number]>([
    ["the owner's sent answer hasn't posted yet", [text(ask("Who?"))], 1],
    ["the owner answered", [text(ask("Who?")), user("Owners")], 0],
    ["a newer reply has no question", [text(ask("Who?")), user("Owners"), text("Thanks.")], 0],
    ["text follows the block", [text(`${ask("Who?")}\nAny thoughts?`)], 0],
    ["the agent kept working after it", [text(ask("Who?")), toolGroup], 0],
    [
      "the text is still streaming",
      [{ type: "text_chunk", ctx, text: ask("Who?") } as AnyBlock],
      0,
    ],
    ["the turn was interrupted", [text(ask("Who?"), { interrupted: true })], 0],
    ["the native preview is missing output", [text(ask("Who?"), { previewInterrupted: true })], 0],
    ["the reply ends on another block", [text(`${ask("Who?")}\n${TEAM}`)], 0],
    ["the block doesn't parse", [text("```factory-question\nWho?\n```")], 0],
    ["the block never closes", [text("```factory-question\nQuestion: Who?\n")], 0],
    ["the block is in an unclosed HTML comment", [text(`<!--\n${ask("Who?")}`)], 0],
    ["the block is inside a longer fence", [text(`\`\`\`\`markdown\n${ask("Who?")}\`\`\`\``)], 0],
    ["there's no reply", [], 0],
  ])("is null when %s", (_case, blocks, pending) => {
    expect(openFactoryQuestion(blocks, pending)).toBeNull();
  });
});

describe("openFactoryQuestionReply", () => {
  it("is the reply that ends on the open question, or null when none is open", () => {
    const reply = ask("Who is it for?");
    const ending = { ...text(reply), ctx: { ...ctx, itemId: "msg_2" } } as AnyBlock;
    const blocks = [user("Go"), text("Reading."), ending, marker("response_end")];
    expect(openFactoryQuestionReply(blocks, 0)).toEqual({
      itemId: "msg_2",
      text: reply,
      repeatsQuestion: false,
    });
    expect(openFactoryQuestionReply(blocks, 1)).toBeNull();
    expect(openFactoryQuestionReply([user("Go"), text(reply)], 0)).toEqual({
      itemId: null,
      text: reply,
      repeatsQuestion: false,
    });
    expect(openFactoryQuestionReply([user("Go"), text("Thanks.")], 0)).toBeNull();
  });

  it("says when the reply holds the open question's block more than once", () => {
    const twice = `${ask("Who is it for?")}\n${ask("Who is it for?")}`;
    const other = `${ask("Who reviews?")}\n${ask("Who is it for?")}`;
    expect(openFactoryQuestionReply([user("Go"), text(twice)], 0)?.repeatsQuestion).toBe(true);
    expect(openFactoryQuestionReply([user("Go"), text(other)], 0)?.repeatsQuestion).toBe(false);
  });
});

describe("newestReplyItemFences", () => {
  const at = (itemId: string) => ({ ctx: { ...ctx, itemId } });
  const team = (title: string) =>
    `\`\`\`factory-team\n${JSON.stringify({ title, roles: [{ id: "orchestrator", summary: "Leads" }] })}\n\`\`\``;
  const parses = vi.mocked(parseFactoryFence);

  it("pairs the newest reply's blocks with their text items, leaving out text without one", () => {
    const blocks = [
      text(TEAM, at("earlier")),
      user("Go"),
      text(TEAM, at("t1")),
      toolGroup,
      text(ask("Ship it?"), at("t2")),
      text(TEAM),
    ];
    expect(newestReplyItemFences(blocks).map(({ itemId, fence }) => [itemId, fence.kind])).toEqual([
      ["t1", "team"],
      ["t2", "question"],
    ]);
  });

  it("starts the newest reply after a shell command, as the transcript does", () => {
    const command: AnyBlock = {
      type: "terminal_command",
      ctx,
      kind: "input",
      input: "git status",
      stdout: null,
      stderr: null,
    };
    const blocks = [user("Go"), text(TEAM, at("t1")), command];
    expect(newestReplyItemFences(blocks)).toEqual([]);
    const after = [...blocks, text(ask("Ship it?"), at("t2"))];
    expect(newestReplyItemFences(after).map(({ itemId }) => itemId)).toEqual(["t2"]);
  });

  it("parses each of a long reply's texts once, for the pins and the open question alike", () => {
    const texts = Array.from({ length: 20 }, (_, index) =>
      text(team(`Team ${index}`), at(`t${index}`)),
    );
    const reply = [user("Go"), ...texts];
    expect(newestReplyItemFences(reply)).toHaveLength(20);
    parses.mockClear();
    newestReplyItemFences(reply);
    expect(openFactoryQuestion(reply, 0)).toBeNull();
    expect(parses).not.toHaveBeenCalled();
  });

  it("keeps a Factory text's parse for its re-created block, however many plain texts pass", () => {
    const kept = team("Kept across a reload");
    newestReplyItemFences([user("Go"), text(kept, at("t1"))]);
    const plain = Array.from({ length: 20 }, (_, index) => text(`Step ${index}.`, at(`p${index}`)));
    newestReplyItemFences([user("Go"), ...plain]);
    parses.mockClear();
    expect(newestReplyItemFences([user("Go"), text(kept, at("t1"))])).toMatchObject([
      { itemId: "t1", fence: { kind: "team", title: "Kept across a reload" } },
    ]);
    expect(parses).not.toHaveBeenCalled();
  });
});
