import { describe, expect, it } from "vitest";

import type { Conversation } from "@/hooks/useConversations";
import { collectInboxItems, type InboxSource } from "@/lib/inbox";

import {
  keepUnloadedPendingInput,
  pendingInputTargets,
  retainedItemsBySession,
  spacePendingInputItems,
} from "./spacePendingInput";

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

  it("lists a child session whose prompts only its parent's row mirrors, and keeps a child's own row", () => {
    const parent = row("parent", 3, 40);
    const ownRow = row("own_child", 1, 10);
    const prompt = (id: string, target?: string) => ({
      elicitation_id: id,
      params: {
        message: "Run it?",
        mode: "form",
        ...(target ? { target_session_id: target } : {}),
      },
    });
    const items = bySession([
      {
        row: parent,
        pendingElicitations: [prompt("e1"), prompt("e2", "child"), prompt("e3", "child")],
      },
      { row: ownRow, pendingElicitations: [prompt("e4")] },
    ]);
    const targets = pendingInputTargets([parent, ownRow], items);
    expect(targets.get("child")?.rowId).toBe("parent");
    expect(targets.get("child")?.items.map((item) => item.elicitation.elicitationId)).toEqual([
      "e2",
      "e3",
    ]);
    expect(targets.get("own_child")?.rowId).toBe("own_child");
    expect(spacePendingInputItems([parent, ownRow], items)).toEqual([
      { sessionId: "parent", kind: "permission", count: 3, since: 40 },
      { sessionId: "child", kind: "permission", count: 2, since: 40 },
      { sessionId: "own_child", kind: "permission", count: 1, since: 10 },
    ]);
  });

  it("keeps a waiting row's last prompts while its snapshot reloads, and drops rows that stop waiting", () => {
    const items = bySession([
      {
        row: row("a", 1, 1),
        pendingElicitations: [{ elicitation_id: "e1", params: { mode: "form" } }],
      },
      {
        row: row("b", 1, 1),
        pendingElicitations: [{ elicitation_id: "e2", params: { mode: "form" } }],
      },
    ]);
    const kept = retainedItemsBySession(
      [row("a", 1, 2), row("b", 0, 2), row("c", 1, 2)],
      {},
      items,
    );
    expect(Object.keys(kept)).toEqual(["a"]);
    expect(kept.a).toBe(items.a);
    const replaced = retainedItemsBySession([row("a", 1, 3)], { a: [] }, kept);
    expect(replaced).toEqual({ a: [] });
    expect(retainedItemsBySession([row("a", 1, 3, { archived: true })], {}, kept)).toEqual({});
  });
});

describe("keepUnloadedPendingInput", () => {
  const entry = (sessionId: string, rowId = sessionId) => ({
    item: { sessionId, kind: "question" as const, count: 1, since: 1 },
    rowId,
  });

  it("keeps a session whose row is outside the loaded window", () => {
    const kept = keepUnloadedPendingInput([entry("w1")], [], [row("other", 0, 1)]);
    expect(kept).toEqual([entry("w1")]);
  });

  it("drops a session whose row is loaded and has no prompts left, and keeps the listed ones", () => {
    const kept = keepUnloadedPendingInput(
      [entry("w1"), entry("w2")],
      [entry("w2")],
      [row("w1", 0, 1), row("w2", 1, 1)],
    );
    expect(kept).toEqual([entry("w2")]);
  });

  it("keeps a child session while its parent's row is outside the loaded window", () => {
    const kept = keepUnloadedPendingInput([entry("child", "parent")], [], [row("elsewhere", 0, 1)]);
    expect(kept).toEqual([entry("child", "parent")]);
  });

  it("drops a child session once its parent's loaded row no longer mirrors its prompt", () => {
    const kept = keepUnloadedPendingInput([entry("child", "parent")], [], [row("parent", 0, 1)]);
    expect(kept).toEqual([]);
  });
});
