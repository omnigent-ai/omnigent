import { describe, expect, it } from "vitest";
import type { TicketEvent } from "@/lib/factoryApi";
import { askingComments, groupTicketEvents, ticketEventFoldKeys } from "./factoryTicketEvents";

const PERSON = "owner@example.com";

function event(
  position: number,
  kind: string,
  payload: Record<string, unknown>,
  actor: Partial<Pick<TicketEvent, "user_id" | "session_id" | "system">> = {},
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

describe("groupTicketEvents", () => {
  const edit = (position: number, actor = {}) =>
    event(position, "updated", { changes: { description: "Current progress" } }, actor);

  it("keeps a question written for agents in view while plain agent notes fold", () => {
    const agent = { session_id: "worker" };
    const events = [
      event(1, "comment", { text: "Checked the logs", audience: "agents" }, agent),
      event(2, "comment", { text: "Which window?", audience: "agents", ask: true }, agent),
      event(3, "ask", { reason: "question", question: "Which window?" }, agent),
      event(4, "comment", { text: "Retrying", audience: "agents" }, agent),
    ];
    expect(groupTicketEvents(events)).toEqual([[events[0]], events[1], events[2], [events[3]]]);
  });

  it("folds edits at their newest entry and merges adjacent notes without crossing unread", () => {
    const actor = { session_id: "lead" };
    const events = [
      edit(1, actor),
      event(2, "comment", { text: "Reviewing", audience: "agents" }, actor),
      edit(3, actor),
      event(4, "comment", { text: "Checked the result", audience: "agents" }, actor),
      edit(5, actor),
      event(6, "comment", { text: "Ready for review", audience: "agents" }, actor),
    ];
    const grouped = groupTicketEvents(events);
    expect(grouped).toEqual([
      [events[1], events[3]],
      [events[0], events[2], events[4]],
      [events[5]],
    ]);
    const split = groupTicketEvents(events, 4);
    expect(split).toEqual([
      [events[1]],
      [events[0], events[2]],
      [events[3]],
      events[4],
      [events[5]],
    ]);
    expect(groupTicketEvents([events[1], events[3]], 4)).toEqual([[events[1]], [events[3]]]);
    const previousKeys = ticketEventFoldKeys(split, new Map());
    const mergedKeys = ticketEventFoldKeys(grouped, previousKeys);
    expect(mergedKeys.get(events[1].id)).toBe(previousKeys.get(events[1].id));
    expect(mergedKeys.get(events[3].id)).toBe(previousKeys.get(events[1].id));
  });

  it.each([
    { user_id: "reader@example.test" },
    { session_id: "another-session" },
    { system: true },
  ])("keeps edits by different actors separate (%j)", (actor) => {
    const events = [edit(1), edit(2, actor), edit(3), edit(4, actor)];
    expect(groupTicketEvents(events)).toEqual([
      [events[0], events[2]],
      [events[1], events[3]],
    ]);
  });

  it("leaves edits that also rename, relabel, move or relate tickets on their own", () => {
    const events = [
      edit(1),
      event(2, "updated", { changes: { description: "Renamed", title: "New title" } }),
      event(3, "updated", { changes: { description: "Relabeled", labels: [] } }),
      event(4, "updated", {
        changes: { description: "Moved" },
        stage: { name: "Review" },
      }),
      event(5, "updated", { changes: { description: "Related", related_ids: [] } }),
      edit(6),
    ];
    expect(groupTicketEvents(events)).toEqual([...events.slice(1, 5), [events[0], events[5]]]);
  });

  it("splits folds at the unread boundary even when that event is not loaded", () => {
    const events = [edit(1), edit(2), event(4, "comment", { text: "Reviewing" }), edit(5), edit(6)];
    expect(groupTicketEvents(events, 3)).toEqual([
      [events[0], events[1]],
      events[2],
      [events[3], events[4]],
    ]);
    expect(groupTicketEvents([edit(1), edit(2)], 2)).toEqual([edit(1), edit(2)]);
  });

  it("keeps a lone edit's key as earlier pages and newer edits form and extend its fold", () => {
    const events = [edit(1), edit(2), edit(3), event(4, "comment", { text: "Reviewing" }), edit(5)];
    const lone = ticketEventFoldKeys(groupTicketEvents([events[2]]), new Map());
    expect(lone.get(events[2].id)).toBe(events[2].id);
    const folded = ticketEventFoldKeys(groupTicketEvents(events.slice(0, 3)), lone);
    const keys = ticketEventFoldKeys(groupTicketEvents(events), folded);
    for (const entry of [events[0], events[1], events[2], events[4]]) {
      expect(keys.get(entry.id)).toBe(events[2].id);
    }
    expect(keys.get(events[3].id)).toBe(events[3].id);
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
