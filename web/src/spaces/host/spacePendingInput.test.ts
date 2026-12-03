import { describe, expect, it } from "vitest";

import type { Conversation } from "@/hooks/useConversations";
import { collectInboxItems, type InboxSource } from "@/lib/inbox";

import { spacePendingInputItems } from "./spacePendingInput";

const row = (id: string, count: number, updatedAt: number, extra: Partial<Conversation> = {}) =>
  ({ id, pending_elicitations_count: count, updated_at: updatedAt, ...extra }) as Conversation;

/** Each session's own prompts, as the frame builds them from its snapshot. */
const bySession = (sources: InboxSource[]) =>
  Object.fromEntries(sources.map((source) => [source.row.id, collectInboxItems([source])]));

describe("spacePendingInputItems", () => {
  it("lists waiting sessions newest first with their oldest prompt's kind, and nothing of the prompt", () => {
    const question = row("s_question", 2, 20);
    const permission = row("s_permission", 1, 30);
    const sources: InboxSource[] = [
      {
        row: question,
        pendingElicitations: [
          {
            elicitation_id: "e1",
            params: {
              message: "Pick a region",
              mode: "form",
              requested_schema: {},
              ask_user_question: { questions: [{ question: "Pick a region", options: [] }] },
            },
          },
          { elicitation_id: "e2", params: { message: "Run it?", mode: "form" } },
        ],
      },
      {
        row: permission,
        pendingElicitations: [
          { elicitation_id: "e3", params: { message: "Run it?", mode: "form" } },
        ],
      },
    ];
    const items = bySession(sources);

    const listed = spacePendingInputItems(
      [question, permission, row("s_idle", 0, 40), row("s_archived", 1, 50, { archived: true })],
      items,
    );

    expect(listed).toEqual([
      { sessionId: "s_permission", kind: "permission", count: 1, since: 30 },
      { sessionId: "s_question", kind: "question", count: 2, since: 20 },
    ]);
    expect(JSON.stringify(listed)).not.toMatch(/Pick a region|Run it/);
  });

  it("says other until a session's prompts have loaded, and a sign-in page is other", () => {
    const signIn = row("s_url", 1, 10);
    const items = bySession([
      {
        row: signIn,
        pendingElicitations: [
          {
            elicitation_id: "e1",
            params: { message: "Sign in", mode: "url", url: "https://example.com" },
          },
        ],
      },
    ]);

    expect(spacePendingInputItems([signIn, row("s_loading", 1, 5)], items)).toEqual([
      { sessionId: "s_url", kind: "other", count: 1, since: 10 },
      { sessionId: "s_loading", kind: "other", count: 1, since: 5 },
    ]);
  });
});
