import type { CommentThreadSnapshot } from "@/lib/commentThreads";

/** Wire snapshot shared by parser, Markdown, and preview scenarios. */
export function commentThreadSnapshot(overrides: Partial<CommentThreadSnapshot> = {}) {
  return {
    v: 1 as const,
    comment: {
      id: "comment-1",
      path: "src/example.ts",
      anchor_content: "const result = compute();",
      start_index: 0,
      end_index: 25,
      body: "Please explain this check.",
      created_by: null,
      status: "draft" as const,
    },
    replies: [],
    omitted: 0,
    ...overrides,
    instruction: "Answer in-thread with reply_to_comment(comment_id='comment-1', body=...).",
  };
}

export function commentThreadFence(snapshot = commentThreadSnapshot()) {
  // Match the server formatter's protection from attachment-marker preprocessing.
  const encoded = JSON.stringify(snapshot, null, 2).replaceAll("[Attached", "\\u005bAttached");
  return `\`\`\`omnigent-comment-thread\n${encoded}\n\`\`\``;
}
