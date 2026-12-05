import { describe, expect, it } from "vitest";
import type { TicketEvent } from "@/lib/factoryApi";
import {
  agentNoteFoldKeys,
  eventBody,
  eventSummary,
  eventTag,
  groupAgentNotes,
  labelChanges,
  labelsBeforeChanges,
} from "./factoryTicketEvents";

let next = 0;
/** An entry by a person, or with *session* by an agent session. */
function event(
  kind: string,
  payload: Record<string, unknown> = {},
  session: string | null = null,
): TicketEvent {
  next += 1;
  return {
    id: `event-${next}`,
    position: next,
    kind,
    user_id: session === null ? "ann@example.com" : null,
    session_id: session,
    payload,
    created_at: 1_700_000_000,
  };
}

const SHA = "4f2a9c1e8b7d6a5f4e3d2c1b0a9f8e7d6c5b4a39";

describe("activity summaries", () => {
  it.each([
    [event("created"), "filed the ticket"],
    [event("comment", { text: "Hi", audience: "human" }), "commented"],
    [event("comment", { text: "Plan", audience: "agents" }), "left a note for agents"],
    [event("execution", { text: "Tests pass" }), "posted an update"],
    [event("output", { type: "pull_request" }), "linked a pull request"],
    [event("output", { type: "file" }), "added output"],
    [event("ask", { reason: "question", question: "Which?" }), "asked a question"],
    [event("ask", { reason: "product-ok" }), "asked for a person"],
    [event("updated", { stage: { name: "Done" } }), "moved it to Done"],
    [
      event("updated", { stage: { name: "Review" }, previous_stage: { name: "Working" } }),
      "moved it from Working to Review",
    ],
    [
      event("updated", { changes: { title: "New title", description: "More" } }),
      "renamed it to “New title” and edited the description",
    ],
    [event("updated", { changes: { related_ids: ["other"] } }), "changed the related tickets"],
    [event("updated", { changes: { labels: [] } }), "cleared the labels"],
    [
      event("updated", { changes: { labels: [{ key: "approved", value: SHA }] } }),
      "set the labels to approved: 4f2a9c1",
    ],
    [event("updated", {}), "updated the ticket"],
  ])("describes %o as %s", (entry, expected) => {
    expect(eventSummary(entry)).toBe(expected);
  });

  it("says what a label change did when the labels before it are known", () => {
    const change = event("updated", {
      stage: { name: "Review" },
      changes: {
        labels: [
          { key: "assignee", value: "Reviewer" },
          { key: "kind", value: "fix" },
        ],
      },
    });
    const before = [
      { key: "assignee", value: "Engineer" },
      { key: "risk", value: "high" },
    ];
    expect(eventSummary(change, before)).toBe(
      "moved it to Review, assigned it to Reviewer, added kind: fix and removed risk",
    );
  });

  it("words the ask's own label as the ask, and says what ended one", () => {
    const question = { key: "needs-human", value: "Which rollout?" };
    expect(labelChanges([], [question])).toEqual(["raised an ask"]);
    expect(labelChanges([question], [], "comment")).toEqual(["answered the ask"]);
    expect(labelChanges([question], [{ key: "product-ok", value: "" }], "product-ok")).toEqual([
      "added product-ok",
      "settled the ask",
    ]);
    expect(labelChanges([question], [])).toEqual(["cleared the ask"]);
  });

  it("reads an answer as one even when the labels before it aren't loaded", () => {
    const answer = event("updated", { changes: { labels: [] }, cleared_by: "comment" });
    expect(eventSummary(answer)).toBe("answered the ask");
    const signedOff = event("updated", {
      changes: { labels: [{ key: "product-ok", value: "" }] },
      cleared_by: "product-ok",
    });
    expect(eventSummary(signedOff)).toBe("set the labels to product-ok and settled the ask");
    const raised = event("updated", {
      changes: { labels: [{ key: "needs-human", value: "Which rollout?" }] },
    });
    // Without the labels before, an open ask may be old, so the change just lists it.
    expect(eventSummary(raised)).toBe("set the labels to needs-human");
  });

  it("phrases each label change", () => {
    expect(
      labelChanges(
        [
          { key: "assignee", value: "Engineer" },
          { key: "kind", value: "fix" },
          { key: "approved", value: "" },
        ],
        [
          { key: "kind", value: "feature" },
          { key: "approved", value: "" },
          { key: "approved-sha", value: SHA },
        ],
      ),
    ).toEqual(["set kind: feature", "added approved-sha: 4f2a9c1", "unassigned it"]);
  });
});

describe("activity labels before each change", () => {
  it("follows the labels from filing through each change", () => {
    const filed = event("created", { labels: [{ key: "kind", value: "fix" }] });
    const comment = event("comment", { text: "Looking" });
    const first = event("updated", { changes: { labels: [{ key: "risk", value: "low" }] } });
    const second = event("updated", { changes: { labels: [] } });
    const before = labelsBeforeChanges([filed, comment, first, second]);
    expect(before.get(first.id)).toEqual([{ key: "kind", value: "fix" }]);
    expect(before.get(second.id)).toEqual([{ key: "risk", value: "low" }]);
    expect(before.has(comment.id)).toBe(false);
  });

  it("knows nothing before the first recorded labels it was given", () => {
    const change = event("updated", { changes: { labels: [{ key: "kind", value: "fix" }] } });
    expect(labelsBeforeChanges([change]).has(change.id)).toBe(false);
  });
});

describe("activity text, tags and agent notes", () => {
  it("shows a comment's, an update's and a question's text", () => {
    expect(eventBody(event("comment", { text: "Hello" }))).toBe("Hello");
    expect(eventBody(event("execution", { text: "Built" }))).toBe("Built");
    expect(eventBody(event("ask", { question: "Which?" }))).toBe("Which?");
    expect(eventBody(event("updated", { changes: {} }))).toBeNull();
  });

  it("tags final and work updates", () => {
    expect(eventTag(event("comment", { text: "Done", final: true }))).toBe("Final update");
    expect(eventTag(event("execution", { text: "Halfway" }))).toBe("Work update");
    expect(eventTag(event("comment", { text: "Hi" }))).toBeNull();
  });

  it("collects each run of agent notes, and leaves everything else in order", () => {
    const filed = event("created");
    const plan = event("comment", { text: "Plan", audience: "agents" }, "eng-1");
    const step = event("execution", { text: "Step", audience: "agents" }, "eng-1");
    const reply = event("comment", { text: "Thanks", audience: "human" }, "eng-1");
    const last = event("comment", { text: "Wrap up", audience: "agents" }, "eng-1");
    // A person's note for agents is still theirs, so it isn't folded away.
    const person = event("comment", { text: "Agents: check this", audience: "agents" });
    expect(groupAgentNotes([filed, plan, step, reply, last, person])).toEqual([
      filed,
      [plan, step],
      reply,
      [last],
      person,
    ]);
  });

  it("keeps a fold's key as its run grows at either end", () => {
    const [older, middle, newer] = [1, 2, 3].map(() =>
      event("comment", { text: "Note", audience: "agents" }, "eng-1"),
    );
    const first = agentNoteFoldKeys([[middle]], new Map());
    expect(first.get(middle.id)).toBe(middle.id);
    // An earlier page adds a note before it, and a live update one after.
    const grown = agentNoteFoldKeys([[older, middle, newer]], first);
    expect([older, middle, newer].map((note) => grown.get(note.id))).toEqual([
      middle.id,
      middle.id,
      middle.id,
    ]);
  });

  it("keeps the anchored fold key unique when a grown run splits", () => {
    const [older, middle, newer] = [1, 2, 3].map(() =>
      event("comment", { text: "Note", audience: "agents" }, "eng-1"),
    );
    const remembered = agentNoteFoldKeys([[middle]], new Map());
    const grown = agentNoteFoldKeys([[older, middle, newer]], remembered);
    const groups = [[older], [middle, newer]];
    const split = agentNoteFoldKeys(groups, grown);

    expect(split.get(middle.id)).toBe(middle.id);
    expect(split.get(older.id)).toBe(older.id);
    expect(new Set([split.get(older.id), split.get(middle.id)]).size).toBe(2);
    expect(agentNoteFoldKeys(groups, split)).toEqual(split);
  });
});
