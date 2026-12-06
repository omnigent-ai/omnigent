import { describe, expect, it } from "vitest";
import type { ProjectTicket } from "@/lib/projectTicketsApi";
import { boardLanes, laneStartsOpen, ticketLane } from "./boardGrouping";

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
  it("names owners, GitHub imports and missing values", () => {
    expect(
      ticketLane(ticket("a", { requested_by: "ann.lee@example.com" }), "owner", null),
    ).toMatchObject({ key: "ann.lee@example.com", label: "Ann", userId: "ann.lee@example.com" });
    expect(
      ticketLane(
        ticket("b", { requested_by: "ann.lee@example.com" }),
        "owner",
        "ann.lee@example.com",
      ).label,
    ).toBe("You");
    expect(ticketLane(ticket("c", { requested_by: "github:octo" }), "owner", null).label).toBe(
      "GitHub: octo",
    );
    expect(ticketLane(ticket("d"), "owner", null)).toMatchObject({
      label: "No owner",
      empty: true,
    });
  });

  it("puts a handed-over ticket in its owner's lane, matching IDs in any letter case", () => {
    const handed = ticket("a", {
      requested_by: "ann.lee@example.com",
      owner_id: "Bob.Ray@example.com",
    });
    expect(ticketLane(handed, "owner", null)).toMatchObject({
      key: "bob.ray@example.com",
      label: "Bob",
      userId: "Bob.Ray@example.com",
    });
    expect(ticketLane(handed, "owner", "bob.ray@example.com").label).toBe("You");
    const lanes = boardLanes(
      [handed, ticket("b", { requested_by: "bob.ray@example.com" })],
      "owner",
      null,
    );
    expect(lanes.map((lane) => [lane.label, lane.tickets.length])).toEqual([["Bob", 2]]);
  });

  it("makes lanes from any label key's values, with a No-key lane last", () => {
    const lanes = boardLanes(
      [
        ticket("1", { labels: [{ key: "epic", value: "Payments" }] }),
        ticket("2", { labels: [{ key: "epic", value: "payments" }] }),
        ticket("3", { labels: [{ key: "epic", value: "search" }] }),
        ticket("4", { labels: [{ key: "team", value: "web" }] }),
      ],
      "label:epic",
      null,
    );
    expect(lanes.map((lane) => [lane.label, lane.tickets.length, lane.empty])).toEqual([
      ["Payments", 2, false],
      ["search", 1, false],
      ["No epic", 1, true],
    ]);
  });

  it("reads assignee and kind labels, case-insensitively", () => {
    const fix = ticket("a", { labels: [{ key: "kind", value: "Fix" }] });
    expect(ticketLane(fix, "kind", null)).toMatchObject({ key: "fix", label: "Fix" });
    expect(ticketLane(fix, "assignee", null)).toMatchObject({ label: "Unassigned", empty: true });
  });
});

describe("boardLanes", () => {
  // Lane order must ignore sizes, asks and load order, which change while people work; a diff
  // that sorts by any of them again reads plausibly, so only a reshuffled board shows it.
  it("keeps owner lanes in one order, you first and No owner last, however tickets change", () => {
    const viewer = "me@example.com";
    const owned = (id: string, owner: string | null, fields: Partial<ProjectTicket> = {}) =>
      ticket(id, { requested_by: owner, ...fields });
    const board = [
      owned("1", "zoe.west@example.com"),
      owned("2", null),
      owned("3", "ann.lee@example.com"),
      owned("4", "Ann.Moss@example.com"),
      owned("5", viewer),
      owned("6", "bo.chen@example.com"),
    ];
    const order = (tickets: ProjectTicket[]) =>
      boardLanes(tickets, "owner", viewer).map((lane) => lane.key);
    const expected = [
      viewer,
      "ann.lee@example.com",
      "ann.moss@example.com",
      "bo.chen@example.com",
      "zoe.west@example.com",
      "",
    ];
    expect(order(board)).toEqual(expected);
    // A bigger lane, an ask waiting on you, a stage move and another load order change nothing.
    const asks = { reason: "owner" as const, responders: [viewer], raised_by_user_id: null };
    const changed = [
      ...board.map((each) => (each.id === "1" ? { ...each, waiting_on: asks } : each)),
      owned("7", "zoe.west@example.com", { stage_id: "done" }),
      owned("8", "zoe.west@example.com"),
    ].reverse();
    expect(order(changed)).toEqual(expected);
    // A new owner's lane takes its place by name; the others keep theirs.
    expect(order([...board, owned("9", "cy.diaz@example.com")])).toEqual([
      viewer,
      "ann.lee@example.com",
      "ann.moss@example.com",
      "bo.chen@example.com",
      "cy.diaz@example.com",
      "zoe.west@example.com",
      "",
    ]);
  });

  // Past the first 8 lanes, one holding an ask on you must start open without moving; the
  // order rule alone puts such a lane last and collapsed, which reading the sort doesn't show.
  it("starts the first 8 lanes open, and any later one with a ticket waiting on you, in place", () => {
    const viewer = "me@example.com";
    const names = ["ann", "bo", "cy", "di", "ed", "fay", "gus", "hal", "ivy", "zoe"];
    const asks = { reason: "owner" as const, responders: [viewer], raised_by_user_id: null };
    const lanes = boardLanes(
      names.map((name) =>
        ticket(name, {
          requested_by: `${name}@example.com`,
          waiting_on: name === "zoe" ? asks : null,
        }),
      ),
      "owner",
      viewer,
    );
    expect(lanes.map((lane) => lane.key.split("@")[0])).toEqual(names);
    expect(lanes.map((lane, index) => (laneStartsOpen(lane, index) ? "open" : "shut"))).toEqual([
      ...Array(8).fill("open"),
      "shut",
      "open",
    ]);
  });

  it("orders kind lanes by name too, with no-value lanes last", () => {
    const kinds = ["ux", "fix", "fix", "feature 10", "feature 9"].map((value, index) =>
      ticket(String(index), { labels: [{ key: "kind", value }] }),
    );
    expect(boardLanes([...kinds, ticket("x")], "kind", null).map((lane) => lane.label)).toEqual([
      "feature 9",
      "feature 10",
      "fix",
      "ux",
      "No kind",
    ]);
  });
});
