import { expect, it } from "vitest";
import { collapsedLanes } from "./factoryBoardLanes";

it("collapses only explicit true choices, regardless of how many lanes are shown", () => {
  const preferences = { first: true, opened: false, removed: true };
  const lanes = ["first", "untouched", "opened"];
  expect(collapsedLanes(lanes, preferences)).toEqual(new Set(["first"]));
  expect(
    collapsedLanes(
      [...lanes, ...Array.from({ length: 20 }, (_, index) => `untouched-${index}`)],
      preferences,
    ),
  ).toEqual(new Set(["first"]));
  expect(collapsedLanes(lanes, {})).toEqual(new Set());
});
