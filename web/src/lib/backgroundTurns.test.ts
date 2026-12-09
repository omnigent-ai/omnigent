import { describe, expect, it } from "vitest";
import { ANSWER_WINDOW_S, automaticInputKind, foldBackgroundTurns } from "./backgroundTurns";
import type { Bubble, RenderItem } from "./renderItems";

const TICKET = "0123456789abcdef0123456789abcdef";

function user(itemId: string, text: string): Bubble {
  return { kind: "user", itemId, content: [{ type: "input_text", text }] };
}

function ticketUpdate(itemId: string, ticketId = TICKET): Bubble {
  return user(
    itemId,
    `Automatic ticket update for project p1. Use the orchestrator skill to handle it.\n\nTicket ${ticketId} · comment\n{"text": "hi"}`,
  );
}

function assistant(stableId: string, items: RenderItem[] = [], withText = true): Bubble {
  const reply: RenderItem[] = withText
    ? [{ kind: "text", itemId: null, text: "noted", final: true }]
    : [];
  return {
    kind: "assistant",
    responseId: stableId,
    stableId,
    lifecycle: "completed",
    error: null,
    items: [...reply, ...items],
  };
}

function toolCall(name: string, args: Record<string, unknown>): RenderItem {
  return {
    kind: "tool",
    itemId: null,
    execution: {
      name,
      arguments: args,
      argsSummary: "",
      callId: "call",
      agentName: "agent",
      executedBy: "client",
      output: null,
    },
    output: null,
    state: "output-available",
    startedAt: null,
    duration: undefined,
  };
}

describe("automaticInputKind", () => {
  it("classifies each automatic input and leaves a person's message alone", () => {
    expect(automaticInputKind(ticketUpdate("t"))).toBe("ticket_update");
    expect(automaticInputKind(user("m", "[Message from session abc123]\nDone."))).toBe(
      "session_message",
    );
    expect(automaticInputKind(user("s", "[System: timer reminder fired]"))).toBe("system");
    expect(automaticInputKind(user("h", "What's the status?"))).toBeNull();
  });

  it("counts a queued ticket update but not a queued person's message", () => {
    expect(automaticInputKind({ ...ticketUpdate("t"), pending: true } as Bubble)).toBe(
      "ticket_update",
    );
    const queued = { ...user("h", "What's the status?"), pending: true } as Bubble;
    expect(automaticInputKind(queued)).toBeNull();
  });
});

describe("foldBackgroundTurns", () => {
  it("keeps the owner's setup update and the Lead's reply to it in view", () => {
    const setupUpdate: Bubble = {
      ...user("su", "[System: Setup update]\nAccepted QA.\n- QA: applied"),
      automatic: "setup_update",
    } as Bubble;
    expect(automaticInputKind(setupUpdate)).toBeNull();
    const bubbles = [ticketUpdate("t1"), assistant("r1"), setupUpdate, assistant("r2")];
    const folded = foldBackgroundTurns(bubbles);
    expect(folded.slice(1)).toEqual([setupUpdate, bubbles[3]]);
    expect(folded[0]!.kind).toBe("background_updates");
  });

  it("folds consecutive automatic turns between a person's turns into one row", () => {
    const bubbles = [
      user("h1", "Start the work"),
      assistant("a1"),
      ticketUpdate("t1"),
      assistant("a2"),
      user("m1", "[Message from session abc123]\nHanded off."),
      assistant("a3"),
      user("h2", "Thanks"),
      assistant("a4"),
    ];
    const rows = foldBackgroundTurns(bubbles);
    expect(rows.map((row) => row.kind)).toEqual([
      "user",
      "assistant",
      "background_updates",
      "user",
      "assistant",
    ]);
    const folded = rows[2] as Extract<Bubble, { kind: "background_updates" }>;
    expect(folded).toMatchObject({ itemId: "t1", updateCount: 2, ticketCount: 1 });
    expect(folded.bubbles).toEqual(bubbles.slice(2, 6));
  });

  it("keeps a turn that asks the person something visible", () => {
    const asks = assistant("a2", [
      toolCall("mcp__omnigent__sys_ticket_update", { labels: [{ key: "needs-human" }] }),
    ]);
    const posts = assistant("a3", [toolCall("mcp__omnigent__sys_user_inbox_post", {})]);
    const clears = assistant("a4", [toolCall("mcp__omnigent__sys_ticket_update", { labels: [] })]);
    const rows = foldBackgroundTurns([
      ticketUpdate("t1"),
      asks,
      ticketUpdate("t2"),
      posts,
      ticketUpdate("t3"),
      clears,
    ]);
    expect(rows.map((row) => row.kind)).toEqual([
      "user",
      "assistant",
      "user",
      "assistant",
      "background_updates",
    ]);
  });

  it("keeps the reply to a person that lands after queued automatic inputs", () => {
    const toolsOnly = assistant("a1", [toolCall("Skill", {})], false);
    const rows = foldBackgroundTurns([
      user("h1", "Please acknowledge"),
      toolsOnly,
      ticketUpdate("t1"),
      ticketUpdate("t2"),
      assistant("a2"),
      ticketUpdate("t3"),
      assistant("a3"),
    ]);
    expect(rows.map((row) => row.kind)).toEqual([
      "user",
      "assistant",
      "background_updates",
      "user",
      "assistant",
      "background_updates",
    ]);
  });

  it("keeps a ticket event that marks a ticket needs-human visible", () => {
    const marked = user(
      "t2",
      `Automatic ticket update for project p1. Use the orchestrator skill to handle it.\n\nTicket ${TICKET} · updated\n{"changes": {"labels": [{"key": "needs-human"}]}}`,
    );
    const rows = foldBackgroundTurns([
      ticketUpdate("t1"),
      assistant("a1"),
      marked,
      assistant("a2"),
    ]);
    expect(rows.map((row) => row.kind)).toEqual(["background_updates", "user", "assistant"]);
  });

  it("folds queued ticket updates and keeps a new needs-human ticket visible", () => {
    const created = user(
      "t3",
      `Automatic ticket update for project p1. Use the orchestrator skill to handle it.\n\nTicket ${TICKET} · created\n{"title": "Cover", "labels": [{"key": "needs-human", "value": "Which cover?"}]}`,
    );
    const queued = { ...ticketUpdate("t4"), pending: true } as Bubble;
    const rows = foldBackgroundTurns([ticketUpdate("t1"), assistant("a1"), created, queued]);
    expect(rows.map((row) => row.kind)).toEqual([
      "background_updates",
      "user",
      "background_updates",
    ]);
  });

  it("folds digest turns and keeps a batch that marks a ticket needs-human visible", () => {
    const other = "fedcba9876543210fedcba9876543210";
    const digest = user(
      "d1",
      `Ticket update digest for project p1. Nothing here asked to wake you.\n\nDigest of 2 background updates (agent notes, outputs and edits). Read a ticket only if a line needs action:\n- ${TICKET} "A": agent note\n- ${other} "B": output`,
    );
    const batch = user(
      "b1",
      `Automatic ticket update for project p1. Use the orchestrator skill to handle it.\n\nTicket ${TICKET} · comment\n{"text": "hi"}\n\nTicket ${other} · updated\n{"changes": {"labels": [{"key": "needs-human"}]}}`,
    );
    const rows = foldBackgroundTurns([digest, assistant("a1"), batch, assistant("a2")]);
    expect(rows.map((row) => row.kind)).toEqual(["background_updates", "user", "assistant"]);
    expect(rows[0]).toMatchObject({ updateCount: 1, ticketCount: 2 });
  });

  it("keeps an answer that comes after a progress note, inside the answer window", () => {
    // The person asks; the agent posts a progress note, then answers minutes later in
    // a turn another session's message started, after a ticket update it narrates.
    const at = (bubble: Bubble, createdAtS: number) => ({ ...bubble, createdAtS }) as Bubble;
    const rows = foldBackgroundTurns([
      at(ticketUpdate("t0"), 900),
      at(assistant("a0"), 900),
      at(user("h1", "Can other people see my messages?"), 1000),
      at(assistant("note"), 1010),
      at(ticketUpdate("t1"), 1060),
      at(assistant("a1"), 1065),
      at(ticketUpdate("t2"), 1070),
      at(assistant("tools", [toolCall("Bash", {})], false), 1075),
      at(user("m1", "[Message from session abc123]\nDone."), 1180),
      at(assistant("answer"), 1185),
      at(ticketUpdate("t3"), 1000 + ANSWER_WINDOW_S + 1),
      at(assistant("later"), 1000 + ANSWER_WINDOW_S + 5),
    ]);
    expect(rows.map((row) => row.kind)).toEqual([
      "background_updates",
      "user",
      "assistant",
      "user",
      "assistant",
      // A turn with no text still folds inside the window.
      "background_updates",
      "user",
      "assistant",
      // Past the window, the agent's notes on updates fold again.
      "background_updates",
    ]);
    expect(rows[8]).toMatchObject({ itemId: "t3" });
  });

  it("falls back to the first-reply rule when times aren't known", () => {
    const rows = foldBackgroundTurns([
      user("h1", "What's the status?"),
      assistant("note"),
      ticketUpdate("t1"),
      assistant("a1"),
    ]);
    expect(rows.map((row) => row.kind)).toEqual(["user", "assistant", "background_updates"]);
  });

  it("leaves a session that never receives ticket updates unchanged", () => {
    const bubbles = [user("m1", "[Message from session abc123]\nDo the task."), assistant("a1")];
    expect(foldBackgroundTurns(bubbles)).toBe(bubbles);
  });
});
