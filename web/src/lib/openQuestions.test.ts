import { describe, expect, it } from "vitest";
import type { Conversation } from "@/hooks/useConversations";
import { getSessionState } from "@/hooks/useSessionState";
import { statusBucket } from "@/shell/sidebarNav";
import { askingSessionsKey, openQuestions, withOpenQuestions } from "./openQuestions";
import type { Suggestion } from "./proactiveInbox";

const item = (id: string, sourceSessionId: string, kind: Suggestion["kind"] = "decision") =>
  ({ id, kind, sourceSessionId }) as Suggestion;
const row = (id: string, overrides: Partial<Conversation> = {}) =>
  ({ id, status: "idle", ...overrides }) as Conversation;

describe("open questions", () => {
  const items = [item("q2", "b"), item("note", "a", "info"), item("q1", "a"), item("q3", "b")];

  it("finds a session's questions among other items", () => {
    expect(openQuestions(items, "a").map(({ id }) => id)).toEqual(["q1"]);
  });

  it("files a session that asked under Needs attention, even while it goes on working", () => {
    const rows = [row("a", { status: "running" }), row("b"), row("c")];
    const [a, b, c] = withOpenQuestions(rows, askingSessionsKey(items));
    expect(getSessionState(a)).toEqual({ kind: "awaiting", count: 1, questions: 1 });
    expect(getSessionState(b)).toEqual({ kind: "awaiting", count: 2, questions: 2 });
    expect([a, b, c].map((session) => statusBucket(session, false, false))).toEqual([
      "Needs attention",
      "Needs attention",
      "Done",
    ]);
    expect(c).toBe(rows[2]);
  });

  it("keeps the rows as they are while nothing is asked", () => {
    const rows = [row("a")];
    expect(withOpenQuestions(rows, askingSessionsKey([item("note", "a", "info")]))).toBe(rows);
  });

  it("gives equal lists equal keys, so rows aren't derived again", () => {
    expect(askingSessionsKey([...items].reverse())).toBe(askingSessionsKey(items));
  });
});
