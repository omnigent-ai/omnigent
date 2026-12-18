// Every preview of a pane placement covers the half of the target pane that the drop splits: for
// each spot a strip drag or a dropped sidebar tab offers in a few layouts, the preview is that
// half, and the pane the commit saves sits on that side of the target.

import { afterEach, describe, expect, it } from "vitest";

import {
  terminalLayoutGeometry,
  terminalLayoutKeys,
  type TerminalLayout,
  type TerminalRect,
} from "@/lib/paneSplitLayout";

import { appPaneDropAt, dropTabAsPane, resetAppPanes } from "./appPanes";
import { moveSplitPane, PANE_SIDES, paneMoveDestinations, paneDropPreviewArea } from "./paneMove";
import { readPaneSplit, resetPaneSplitsCache, updatePaneSplit } from "./paneSplitStore";
import { mainSplitTarget } from "./terminalSplitTarget";

const AGENT = "agent-terminal";
const columns = (first: TerminalLayout, second: TerminalLayout, ratio = 0.5): TerminalLayout => ({
  axis: "columns",
  ratio,
  children: [first, second],
});
const rows = (first: TerminalLayout, second: TerminalLayout, ratio = 0.5): TerminalLayout => ({
  axis: "rows",
  ratio,
  children: [first, second],
});

const LAYOUTS: readonly [string, TerminalLayout][] = [
  ["side by side", columns(AGENT, "b")],
  ["a column beside a stack", columns(AGENT, rows("b", "c"), 0.4)],
  ["a two by two grid", rows(columns(AGENT, "b"), columns("c", "d", 0.3))],
  ["thirds in a row", columns(AGENT, columns("b", "c"), 1 / 3)],
];

let nextSession = 0;
const VIEW = { width: 1000, height: 500 };

function startSession(layout: TerminalLayout): string {
  const conversationId = `placement-${nextSession++}`;
  updatePaneSplit(conversationId, () => ({ layout, focusedKey: AGENT }));
  const root = document.createElement("div");
  root.dataset.splitPanes = conversationId;
  root.getBoundingClientRect = () => new DOMRect(0, 0, VIEW.width, VIEW.height);
  document.body.append(root);
  return conversationId;
}

function landedArea(conversationId: string, key: string) {
  const pane = terminalLayoutGeometry(readPaneSplit(conversationId)!.layout).panes.find(
    (each) => each.key === key,
  );
  return pane && { left: pane.left, top: pane.top, width: pane.width, height: pane.height };
}

type Side = (typeof PANE_SIDES)[number];

/** The half of `targetKey`'s pane on `side`, read from the layout before the drop. */
function targetHalf(layout: TerminalLayout, targetKey: string, side: Side): TerminalRect {
  const { left, top, width, height } = terminalLayoutGeometry(layout).panes.find(
    (each) => each.key === targetKey,
  )!;
  if (side === "left") return { left, top, width: width / 2, height };
  if (side === "right") return { left: left + width / 2, top, width: width / 2, height };
  if (side === "top") return { left, top, width, height: height / 2 };
  return { left, top: top + height / 2, width, height: height / 2 };
}

/**
 * The preview is the target's half on the drop's side, and the saved layout puts the pane
 * there: beside the target on that side, across the same span.
 */
function expectPreviewOfDrop(
  preview: TerminalRect | null | undefined,
  expected: TerminalRect,
  side: Side,
  landed: TerminalRect | undefined,
  target: TerminalRect | undefined,
) {
  expect(preview).toBeTruthy();
  expect(landed).toBeTruthy();
  expect(target).toBeTruthy();
  for (const edge of ["left", "top", "width", "height"] as const) {
    expect(preview![edge]).toBeCloseTo(expected[edge]);
  }
  const pane = landed!;
  const split = target!;
  if (side === "left" || side === "right") {
    const [first, second] = side === "left" ? [pane, split] : [split, pane];
    expect(first.left + first.width).toBeCloseTo(second.left);
    expect(pane.top).toBeCloseTo(split.top);
    expect(pane.height).toBeCloseTo(split.height);
  } else {
    const [first, second] = side === "top" ? [pane, split] : [split, pane];
    expect(first.top + first.height).toBeCloseTo(second.top);
    expect(pane.left).toBeCloseTo(split.left);
    expect(pane.width).toBeCloseTo(split.width);
  }
}

/** A point in `side`'s zone of `targetKey`'s pane, in client pixels of the view. */
function pointInZone(layout: TerminalLayout, targetKey: string, side: Side) {
  const pane = terminalLayoutGeometry(layout).panes.find((each) => each.key === targetKey)!;
  const across = { left: 0.1, right: 0.9, top: 0.5, bottom: 0.5 }[side];
  const down = { left: 0.5, right: 0.5, top: 0.1, bottom: 0.9 }[side];
  return {
    x: ((pane.left + pane.width * across) / 100) * VIEW.width,
    y: ((pane.top + pane.height * down) / 100) * VIEW.height,
  };
}

afterEach(() => {
  document.body.replaceChildren();
  window.localStorage.clear();
  resetPaneSplitsCache();
  resetAppPanes();
});

describe("pane placement previews", () => {
  describe.each(LAYOUTS)("in %s", (_name, layout) => {
    it("previews every strip move as the half of the target it splits", () => {
      for (const key of terminalLayoutKeys(layout)) {
        for (const { targetKey, side } of paneMoveDestinations(layout, key, null)) {
          const conversationId = startSession(layout);
          const preview = paneDropPreviewArea(layout, { kind: "move", key, targetKey, side });
          moveSplitPane(mainSplitTarget(conversationId), { key, targetKey, side }, null);
          expectPreviewOfDrop(
            preview,
            targetHalf(layout, targetKey, side),
            side,
            landedArea(conversationId, key),
            landedArea(conversationId, targetKey),
          );
        }
      }
    });

    it("previews every sidebar tab drop as the half of the target it splits", () => {
      for (const targetKey of terminalLayoutKeys(layout)) {
        for (const side of PANE_SIDES) {
          const conversationId = startSession(layout);
          const drop = appPaneDropAt(conversationId, pointInZone(layout, targetKey, side), AGENT);
          expect(drop).toMatchObject({ targetKey, side });
          expect(dropTabAsPane(conversationId, "files", drop!, AGENT)).toBe(true);
          expectPreviewOfDrop(
            drop!.area,
            targetHalf(layout, targetKey, side),
            side,
            landedArea(conversationId, "app:files"),
            landedArea(conversationId, targetKey),
          );
        }
      }
    });
  });
});
