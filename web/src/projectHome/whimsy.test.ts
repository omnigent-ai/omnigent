import { describe, expect, it } from "vitest";
import type { TicketStage } from "@/lib/projectTicketsApi";
import { finishedTotal, milestoneStages, milestoneToShow } from "./ProjectMilestoneNote";
import { emptyLaneLine } from "./ProjectTicketBoard";

const stage = (overrides: Partial<TicketStage>) =>
  ({ id: "review", name: "Review", is_complete: false, ...overrides }) as TicketStage;

describe("milestoneToShow", () => {
  it("shows the highest milestone reached that hasn't been dismissed", () => {
    expect(milestoneToShow(9, 0)).toBeNull();
    expect(milestoneToShow(10, 0)).toBe(10);
    expect(milestoneToShow(140, 10)).toBe(100);
    expect(milestoneToShow(140, 100)).toBeNull();
    expect(milestoneToShow(300, 0)).toBe(250);
  });

  it("stays hidden while the count is unknown", () => {
    expect(milestoneToShow(null, 0)).toBeNull();
  });
});

describe("milestoneStages", () => {
  const boardStage = (id: string, outcome: TicketStage["outcome"]): TicketStage => ({
    id,
    name: id,
    instructions: "",
    is_complete: outcome !== null,
    outcome,
  });

  it("counts every done end stage and skips cancelled ones", () => {
    const stages = [
      boardStage("open", null),
      boardStage("merged", "done"),
      boardStage("cancelled", "cancelled"),
      boardStage("shipped", "done"),
    ];
    expect(milestoneStages(stages).map((lane) => lane.id)).toEqual(["merged", "shipped"]);
  });

  it("treats an end stage without an outcome, from an older server, as done", () => {
    expect(
      milestoneStages([boardStage("open", null), boardStage("done", undefined)]).map(
        (lane) => lane.id,
      ),
    ).toEqual(["done"]);
    expect(milestoneStages(undefined)).toEqual([]);
  });

  it("adds the done lanes' totals once every lane has one", () => {
    const done = [boardStage("merged", "done"), boardStage("shipped", "done")];
    expect(finishedTotal(done, { merged: 6, shipped: 4 })).toBe(10);
    expect(finishedTotal(done, { merged: 6 })).toBeNull();
    expect(finishedTotal(done, { merged: 6, shipped: null })).toBeNull();
    expect(finishedTotal([], {})).toBeNull();
  });
});

describe("emptyLaneLine", () => {
  it("names the lane without implying work is late", () => {
    expect(emptyLaneLine(stage({}), false)).toBe("Nothing in Review right now.");
    expect(emptyLaneLine(stage({ id: "open", name: "Open" }), true)).toBe("Nothing new right now.");
    expect(emptyLaneLine(stage({ id: "done", name: "Done", is_complete: true }), false)).toBe(
      "Nothing finished yet.",
    );
  });
});
