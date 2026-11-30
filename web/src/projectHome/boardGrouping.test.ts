import { describe, expect, it } from "vitest";
import type { ProjectTicket } from "@/lib/projectTicketsApi";
import { boardLanes, ticketLane } from "./boardGrouping";

function ticket(id: string, fields: Partial<ProjectTicket> = {}): ProjectTicket {
  return {
    id,
    project_id: "project",
    title: id,
    description: "",
    stage_id: "open",
    labels: [],
    latest_update: "",
    comment_count: 0,
    created_at: 0,
    updated_at: 0,
    ...fields,
  };
}

describe("ticketLane", () => {
  it("names requesters, GitHub imports and missing values", () => {
    expect(
      ticketLane(ticket("a", { requested_by: "ann.lee@example.com" }), "requester", null),
    ).toMatchObject({ key: "ann.lee@example.com", label: "Ann", userId: "ann.lee@example.com" });
    expect(
      ticketLane(
        ticket("b", { requested_by: "ann.lee@example.com" }),
        "requester",
        "ann.lee@example.com",
      ).label,
    ).toBe("You");
    expect(ticketLane(ticket("c", { requested_by: "github:octo" }), "requester", null).label).toBe(
      "GitHub: octo",
    );
    expect(ticketLane(ticket("d"), "requester", null)).toMatchObject({
      label: "No requester",
      empty: true,
    });
  });

  it("reads assignee and kind labels, case-insensitively", () => {
    const fix = ticket("a", { labels: [{ key: "kind", value: "Fix" }] });
    expect(ticketLane(fix, "kind", null)).toMatchObject({ key: "fix", label: "Fix" });
    expect(ticketLane(fix, "assignee", null)).toMatchObject({ label: "Unassigned", empty: true });
  });
});

describe("boardLanes", () => {
  it("puts lanes waiting on the viewer first, then the biggest, and no-value lanes last", () => {
    const viewer = "me@example.com";
    const lanes = boardLanes(
      [
        ticket("1", { labels: [{ key: "kind", value: "ux" }] }),
        ticket("2", { labels: [{ key: "kind", value: "fix" }] }),
        ticket("3", { labels: [{ key: "kind", value: "fix" }] }),
        ticket("4"),
        ticket("5", {
          labels: [{ key: "kind", value: "perf" }],
          waiting_on: { reason: "owner", responders: [viewer], raised_by_user_id: null },
        }),
      ],
      "kind",
      viewer,
    );
    expect(lanes.map((lane) => [lane.label, lane.tickets.length])).toEqual([
      ["perf", 1],
      ["fix", 2],
      ["ux", 1],
      ["No kind", 1],
    ]);
    expect(lanes[0]!.needsViewer).toBe(true);
  });
});
