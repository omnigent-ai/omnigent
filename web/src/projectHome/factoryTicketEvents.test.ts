import { describe, expect, it } from "vitest";
import type { TicketEvent } from "@/lib/factoryApi";
import { askingComments, eventSummary, groupAgentNotes } from "./factoryTicketEvents";

const PERSON = "owner@example.com";

function event(
  position: number,
  kind: string,
  payload: Record<string, unknown>,
  actor: Partial<Pick<TicketEvent, "user_id" | "session_id">> = {},
): TicketEvent {
  return {
    id: `event-${position}`,
    position,
    kind,
    user_id: PERSON,
    session_id: null,
    payload,
    created_at: 1_700_000_000 + position,
    ...actor,
  };
}

// One write stores a question as the comment with `ask: true`, then its ask.
const question = (position: number, text: string) => [
  event(position, "comment", { text, audience: "human", ask: true }),
  event(position + 1, "ask", { reason: "question", question: text.trim().slice(0, 500) }),
];

describe("groupAgentNotes", () => {
  it("keeps a question written for agents in view while plain agent notes fold", () => {
    const agent = { session_id: "worker" };
    const events = [
      event(1, "comment", { text: "Checked the logs", audience: "agents" }, agent),
      event(2, "comment", { text: "Which window?", audience: "agents", ask: true }, agent),
      event(3, "ask", { reason: "question", question: "Which window?" }, agent),
      event(4, "comment", { text: "Retrying", audience: "agents" }, agent),
    ];
    expect(groupAgentNotes(events)).toEqual([[events[0]], events[1], events[2], [events[3]]]);
  });
});

describe("askingComments", () => {
  it("pairs a question comment with the ask its write raised, even when the ask is capped", () => {
    const long = `  ${"Which release window should we use? ".repeat(20)}`;
    const events = [event(0, "created", {}), ...question(1, long)];
    expect(askingComments(events)).toEqual(new Map([["event-1", events[2]]]));
  });

  it("leaves an ask without a matching comment on its own", () => {
    const events = [
      event(0, "updated", { changes: { labels: [{ key: "needs-human", value: "" }] } }),
      event(1, "ask", { reason: "question", question: "Ship it?" }),
      event(2, "comment", { text: "Ship it?", audience: "human" }),
      event(3, "ask", { reason: "question", question: "Ship it?" }),
      // An output between the comment and the ask means they weren't written together.
      event(4, "comment", { text: "Ready?", audience: "human", ask: true }),
      event(5, "output", { type: "pull_request", url: "https://github.com/example/repo/pull/7" }),
      event(6, "ask", { reason: "question", question: "Ready?" }),
      event(7, "comment", { text: "Ready now?", audience: "human", ask: true }),
      event(8, "ask", { reason: "question", question: "Ready now?" }, { session_id: "worker" }),
      event(9, "comment", { text: "A different question", audience: "human", ask: true }),
      event(10, "ask", { reason: "question", question: "Ready now?" }),
    ];
    expect(askingComments(events)).toEqual(new Map());
  });

  it("pairs each raise of a re-raised ask with its own comment", () => {
    const events = [
      ...question(1, "Which window?"),
      event(3, "updated", { changes: { labels: [] }, cleared_by: "comment" }),
      ...question(4, "Which window now?"),
      event(6, "ask", { reason: "product-ok", question: "Which window now?" }),
    ];
    expect(askingComments(events)).toEqual(
      new Map([
        ["event-1", events[1]],
        ["event-4", events[4]],
      ]),
    );
  });
});

describe("eventSummary", () => {
  it.each([
    ["label", "cleared the ask"],
    ["product-ok", "settled the ask"],
  ])("says an ask ended by %s was %s", (clearedBy, phrase) => {
    const removal = event(4, "updated", { changes: { labels: [] }, cleared_by: clearedBy });
    expect(eventSummary(removal, [{ key: "needs-human", value: "Which region?" }])).toBe(phrase);
  });
});
