// @vitest-environment node
import { describe, expect, it } from "vitest";
import type { FactoryStage } from "./factoryApi";
import {
  activeStages,
  endStages,
  finishedSummary,
  isEndStage,
  stageOutcome,
  supportsOutcomes,
} from "./factoryStages";

const ids = (stages: FactoryStage[]) => stages.map((stage) => stage.id);

describe("Factory end stages", () => {
  it("reads end stages and outcomes a server reports", () => {
    const stages: FactoryStage[] = [
      { id: "open", name: "Open", is_complete: false, outcome: null },
      { id: "merged", name: "Merged", is_complete: true, outcome: "done" },
      { id: "dropped", name: "Dropped", is_complete: true, outcome: "cancelled" },
    ];
    expect(supportsOutcomes(stages)).toBe(true);
    expect(ids(endStages(stages))).toEqual(["merged", "dropped"]);
    expect(ids(activeStages(stages))).toEqual(["open"]);
    expect(stages.map((stage) => stageOutcome(stages, stage))).toEqual([null, "done", "cancelled"]);
  });

  it("falls back to the last stage, done, on servers without end stages", () => {
    const flagged: FactoryStage[] = [
      { id: "open", name: "Open", is_complete: false },
      { id: "done", name: "Done", is_complete: true },
    ];
    expect(supportsOutcomes(flagged)).toBe(false);
    expect(stageOutcome(flagged, flagged[1])).toBe("done");
    const plain: FactoryStage[] = [
      { id: "open", name: "Open" },
      { id: "done", name: "Done" },
    ];
    expect(ids(endStages(plain))).toEqual(["done"]);
    expect(isEndStage(plain, undefined)).toBe(false);
  });

  it("sums Finished from each end stage's count, in stage order, once every one is counted", () => {
    const ends: FactoryStage[] = [
      { id: "merged", name: "Merged", is_complete: true, outcome: "done" },
      { id: "dropped", name: "Dropped", is_complete: true, outcome: "cancelled" },
    ];
    const counted = new Map([
      ["dropped", { count: 1, more: false }],
      ["merged", { count: 100, more: true }],
    ]);
    expect(finishedSummary(ends, counted)).toEqual({
      total: "101+",
      label: "100+ Merged, 1 Dropped",
    });
    // A stage not yet counted shows only its name, and the total waits for it.
    const partly = new Map([["merged", { count: 2, more: false }]]);
    expect(finishedSummary(ends, partly)).toEqual({ total: undefined, label: "2 Merged, Dropped" });
  });
});
