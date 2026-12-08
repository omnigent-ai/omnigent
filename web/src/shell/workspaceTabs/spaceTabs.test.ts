import { PanelsTopLeftIcon } from "lucide-react";
import { describe, expect, it } from "vitest";

import { SPACE_DRAFT_KEY } from "@/spaces/ui/SpaceRailTabs";

import {
  newTabSpaces,
  planRefusedRepair,
  planSpaceTabsSync,
  spaceKeyOfTab,
  spaceTabKey,
  spaceTabPlace,
} from "./spaceTabs";

const BOARD = "space:board";
const REPORT = "space:report";

describe("space tab keys", () => {
  it("names a space's tab as the spaces code does, and the draft by its own key", () => {
    expect(spaceTabKey({ kind: "space", id: "board" })).toBe(BOARD);
    expect(spaceTabKey({ kind: "space" })).toBe(SPACE_DRAFT_KEY);
    expect(spaceTabPlace(BOARD)).toEqual({ kind: "space", id: "board" });
    expect(spaceTabPlace(SPACE_DRAFT_KEY)).toEqual({ kind: "space" });
  });

  it("has no place for a key that isn't a space's", () => {
    expect(spaceTabPlace("sidechat:1")).toBeNull();
    expect(spaceTabPlace("space:")).toBeNull();
  });

  it("reads the key only from space tabs", () => {
    const tab = (place: Parameters<typeof spaceTabKey>[0] | { kind: "files" }) => ({
      id: "t",
      place,
      openedBy: "user" as const,
    });
    expect(spaceKeyOfTab(tab({ kind: "space", id: "board" }))).toBe(BOARD);
    expect(spaceKeyOfTab(tab({ kind: "files" }))).toBeNull();
  });
});

describe("planSpaceTabsSync", () => {
  it("opens a tab for each shown space on a session's first load, and drops stale ones", () => {
    expect(planSpaceTabsSync(null, [BOARD, REPORT], [REPORT, "space:gone"])).toEqual({
      open: [BOARD],
      remove: ["space:gone"],
      hide: [],
      show: [],
    });
  });

  it("opens a tab for a space shown since, and removes the tab of one hidden since", () => {
    const previous = { listed: [BOARD], tabs: [BOARD] };
    expect(planSpaceTabsSync(previous, [REPORT], [BOARD])).toEqual({
      open: [REPORT],
      remove: [BOARD],
      hide: [],
      show: [],
    });
  });

  it("hides the space of a tab the viewer closed, and doesn't open it again meanwhile", () => {
    const previous = { listed: [BOARD, REPORT], tabs: [BOARD, REPORT] };
    const closed = planSpaceTabsSync(previous, [BOARD, REPORT], [REPORT]);
    expect(closed).toEqual({ open: [], remove: [], hide: [BOARD], show: [] });
    // While the hide is on its way the list still has it; nothing changed since, so no tab comes back.
    expect(
      planSpaceTabsSync({ listed: [BOARD, REPORT], tabs: [REPORT] }, [BOARD, REPORT], [REPORT]),
    ).toEqual({ open: [], remove: [], hide: [], show: [] });
  });

  it("shows the space of a tab the viewer brought back", () => {
    const previous = { listed: [REPORT], tabs: [REPORT] };
    expect(planSpaceTabsSync(previous, [REPORT], [REPORT, BOARD])).toEqual({
      open: [],
      remove: [],
      hide: [],
      show: [BOARD],
    });
  });

  it("keeps a tab opened again since its space was hidden elsewhere, for its show to land", () => {
    const previous = { listed: [BOARD], tabs: [] };
    expect(planSpaceTabsSync(previous, [], [BOARD])).toEqual({
      open: [],
      remove: [],
      hide: [],
      show: [BOARD],
    });
  });

  it("changes nothing once the tabs and the shown spaces agree", () => {
    const seen = { listed: [BOARD, SPACE_DRAFT_KEY], tabs: [SPACE_DRAFT_KEY, BOARD] };
    expect(planSpaceTabsSync(seen, seen.listed, seen.tabs)).toEqual({
      open: [],
      remove: [],
      hide: [],
      show: [],
    });
  });
});

describe("planRefusedRepair", () => {
  it("brings back a still shown space's tab and takes away a still hidden one's", () => {
    expect(planRefusedRepair([BOARD, REPORT], [BOARD], [REPORT])).toEqual({
      restore: [BOARD],
      remove: [REPORT],
    });
  });

  it("leaves tabs that already match the list, and refusals named twice once", () => {
    expect(planRefusedRepair([BOARD, BOARD, REPORT], [BOARD], [BOARD])).toEqual({
      restore: [],
      remove: [],
    });
  });
});

describe("newTabSpaces", () => {
  it("lists New space, then each space the session can show, from the Open new items", () => {
    const onSelect = () => undefined;
    const icon = PanelsTopLeftIcon;
    expect(
      newTabSpaces([
        { key: "new-space", label: "Space", icon, onSelect },
        { key: "show-space:board", label: "Board", icon, onSelect },
        { key: "show-space:report", label: "Report", detail: "Hidden", icon, onSelect },
        { key: "something-else", label: "Other", icon, onSelect },
      ]),
    ).toEqual([
      { label: "Space" },
      { id: "board", label: "Board" },
      { id: "report", label: "Report", detail: "Hidden" },
    ]);
  });
});
