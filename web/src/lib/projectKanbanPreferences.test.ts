// Storage for the project board's per-device card placements: parsing, the size cap, and clearing.

import { afterEach, describe, expect, it } from "vitest";
import {
  parseProjectKanbanPlacements,
  PROJECT_KANBAN_PLACEMENT_LIMIT,
  PROJECT_KANBAN_PLACEMENTS_STORAGE_KEY,
  readProjectKanbanPlacements,
  writeProjectKanbanPlacements,
  type ProjectKanbanPlacement,
} from "./projectKanbanPreferences";

afterEach(() => localStorage.clear());

const placement = (placedAt: number): ProjectKanbanPlacement => ({
  lane: "Done",
  key: "[]",
  readStateOf: "session",
  flaggedUnread: false,
  placedAt,
});

describe("project kanban placements", () => {
  it("ignores unreadable storage and malformed entries", () => {
    expect(parseProjectKanbanPlacements("")).toEqual({});
    expect(parseProjectKanbanPlacements("not json")).toEqual({});
    expect(parseProjectKanbanPlacements("[]")).toEqual({});
    expect(
      parseProjectKanbanPlacements(
        JSON.stringify({
          kept: placement(1),
          unknownLane: { ...placement(1), lane: "Archived" },
          noKey: { lane: "Done", readStateOf: "session", flaggedUnread: false, placedAt: 1 },
          noReadState: { lane: "Done", key: "[]", placedAt: 1 },
        }),
      ),
    ).toEqual({ kept: placement(1) });
  });

  it("keeps only the newest placements and clears storage when none remain", () => {
    const many = Object.fromEntries(
      Array.from({ length: PROJECT_KANBAN_PLACEMENT_LIMIT + 2 }, (_, index) => [
        `s${index}`,
        placement(index),
      ]),
    );
    writeProjectKanbanPlacements(many);
    const kept = readProjectKanbanPlacements();
    expect(Object.keys(kept)).toHaveLength(PROJECT_KANBAN_PLACEMENT_LIMIT);
    expect(kept.s0).toBeUndefined();
    expect(kept[`s${PROJECT_KANBAN_PLACEMENT_LIMIT + 1}`]).toEqual(
      placement(PROJECT_KANBAN_PLACEMENT_LIMIT + 1),
    );

    writeProjectKanbanPlacements({});
    expect(localStorage.getItem(PROJECT_KANBAN_PLACEMENTS_STORAGE_KEY)).toBeNull();
  });
});
