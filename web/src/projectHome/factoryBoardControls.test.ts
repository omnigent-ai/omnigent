import { describe, expect, it } from "vitest";
import { stageAppearance } from "./FactoryStageAppearance";
import { LANE_GAP_PX, LANE_MIN_PX, LANE_STRIP_PX, collapsedLanes } from "./factoryBoardLanes";

const LANES = ["open", "working", "review", "done"];
// Room for exactly two open lanes and two strips.
const TWO_OPEN = 2 * LANE_MIN_PX + 2 * LANE_STRIP_PX + 3 * LANE_GAP_PX;

describe("board lane layout", () => {
  it("keeps every lane open when they fit, or when the board is too narrow to fit them", () => {
    expect([...collapsedLanes(LANES, {}, 4000)]).toEqual([]);
    expect([...collapsedLanes(LANES, {}, 300)]).toEqual([]);
    expect([...collapsedLanes(LANES, {}, null)]).toEqual([]);
  });

  it("collapses lanes from the right until the rest fit, keeping the first open", () => {
    expect([...collapsedLanes(LANES, {}, TWO_OPEN)].sort()).toEqual(["done", "review"]);
    expect([...collapsedLanes(LANES, { done: false }, TWO_OPEN)].sort()).toEqual([
      "review",
      "working",
    ]);
    expect(collapsedLanes(["open", "done"], { done: false }, 430).has("open")).toBe(false);
  });

  it("keeps a person's choices, and counts strips beside the lanes", () => {
    expect([...collapsedLanes(LANES, { working: true }, 4000)]).toEqual(["working"]);
    const threeOpen = TWO_OPEN + LANE_MIN_PX - LANE_STRIP_PX;
    expect([...collapsedLanes(LANES, {}, threeOpen)]).toEqual(["done"]);
    // The folded Finished strip takes room too, so one more lane collapses.
    expect([...collapsedLanes(LANES, {}, threeOpen, 1)].sort()).toEqual(["done", "review"]);
  });
});

describe("stage appearance", () => {
  it.each([
    [{ id: "open" }, "gray", "circle-dashed"],
    [{ id: "review" }, "amber", "eye"],
    [{ id: "build" }, "blue", "circle-dot"],
    [{ id: "done", is_complete: true, outcome: "done" as const }, "green", "circle-check"],
    [{ id: "dropped", is_complete: true, outcome: "cancelled" as const }, "red", "cancelled"],
    [{ id: "open", color: "purple", icon: "rocket" }, "purple", "rocket"],
  ])("draws %o in its stored or default color and icon", (stage, color, icon) => {
    const appearance = stageAppearance(stage);
    expect([appearance.color.value, appearance.icon.value]).toEqual([color, icon]);
  });
});
