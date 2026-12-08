import { describe, expect, it } from "vitest";
import { commentThreadFence, commentThreadSnapshot } from "@/test/commentThreads";
import { commentThreadEnvelopes, parseCommentThread } from "./commentThreads";

describe("parseCommentThread", () => {
  it("preserves fenced text, unicode, coordinates and replies but drops instructions", () => {
    const snapshot = commentThreadSnapshot({
      comment: {
        ...commentThreadSnapshot().comment,
        body: "```ts\nconst greeting = '你好 👋';\n```",
      },
      replies: [
        {
          author_kind: "agent",
          created_by: "Helper",
          created_at: 1_700_000_000_123_456,
          body: "Résumé ✓",
        },
      ],
      omitted: 3,
    });
    const parsed = parseCommentThread(
      JSON.stringify({
        ...snapshot,
        extra: "Non-display metadata",
        comment: { ...snapshot.comment, instruction: "Hidden comment instruction" },
        replies: snapshot.replies.map((reply) => ({
          ...reply,
          instruction: "Hidden reply instruction",
        })),
      }),
    );
    expect(parsed).toEqual({
      v: 1,
      comment: snapshot.comment,
      replies: snapshot.replies,
      omitted: 3,
    });
    expect(parsed).not.toHaveProperty("instruction");
  });

  it("accepts the latest 20 replies and rejects an oversized window", () => {
    const reply = {
      author_kind: "user" as const,
      created_by: null,
      created_at: 1,
      body: "Follow-up",
    };
    const snapshot = commentThreadSnapshot({ replies: Array.from({ length: 20 }, () => reply) });
    expect(parseCommentThread(JSON.stringify(snapshot))?.replies).toHaveLength(20);
    expect(
      parseCommentThread(JSON.stringify({ ...snapshot, replies: [...snapshot.replies, reply] })),
    ).toBeNull();
  });

  it.each([
    "",
    "{",
    "null",
    "[]",
    "42",
    JSON.stringify({ v: 2 }),
    JSON.stringify({ ...commentThreadSnapshot(), v: 2 }),
  ])("rejects malformed or unknown-version JSON (%s)", (code) => {
    expect(parseCommentThread(code)).toBeNull();
  });

  it.each([
    { instruction: null },
    { omitted: -1 },
    { omitted: 0.5 },
    { replies: null },
    { comment: null },
    ...[
      { id: "" },
      { path: 4 },
      { anchor_content: [] },
      { start_index: -1 },
      { start_index: 30 },
      { end_index: 0.5 },
      { body: null },
      { created_by: 7 },
      { status: "deleted" },
    ].map((change) => ({ comment: { ...commentThreadSnapshot().comment, ...change } })),
    ...[
      null,
      {},
      { author_kind: "tool", created_by: null, created_at: 0, body: "Hi" },
      { author_kind: "agent", created_by: null, created_at: -1, body: "Hi" },
      { author_kind: "user", created_by: 5, created_at: 0, body: "Hi" },
    ].map((reply) => ({ replies: [reply] })),
  ])("validates all display fields (%j)", (change) => {
    expect(
      parseCommentThread(JSON.stringify({ ...commentThreadSnapshot(), ...change })),
    ).toBeNull();
  });
});

describe("commentThreadEnvelopes", () => {
  it("extracts adjacent valid envelopes without changing surrounding text", () => {
    const snapshot = commentThreadSnapshot();
    const fence = commentThreadFence(snapshot);
    const text = `Before\n\n${fence}\n\n${fence}\nAfter`;
    const envelopes = commentThreadEnvelopes(text);
    expect(envelopes).toHaveLength(2);
    for (const envelope of envelopes) {
      expect(text.slice(envelope.start, envelope.end)).toBe(fence);
      expect(envelope.thread).toEqual(parseCommentThread(JSON.stringify(snapshot)));
      expect(envelope.thread).not.toHaveProperty("instruction");
    }
    expect(text.slice(0, envelopes[0]!.start)).toBe("Before\n\n");
    expect(text.slice(envelopes[1]!.end)).toBe("\nAfter");
  });

  it("leaves nested examples and invalid envelopes to ordinary Markdown", () => {
    const fence = commentThreadFence();
    expect(commentThreadEnvelopes(`\`\`\`\`text\n${fence}\n\`\`\`\``)).toEqual([]);
    expect(
      commentThreadEnvelopes(
        `- \`\`\`\`text\n${fence
          .split("\n")
          .map((line) => `  ${line}`)
          .join("\n")}\n  \`\`\`\``,
      ),
    ).toEqual([]);
    expect(commentThreadEnvelopes("```omnigent-comment-thread\n{}\n```")).toEqual([]);
  });
});
