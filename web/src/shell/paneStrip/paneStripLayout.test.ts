// @vitest-environment node
import { describe, expect, it } from "vitest";

import {
  PANE_STRIP_MIN_WIDTH,
  paneStripLayout,
  paneStripMinWidth,
  paneStripShownWidth,
  STRIP_BUTTON_WIDTH,
  STRIP_GAP,
  STRIP_ICON_WIDTH,
  STRIP_PADDING,
  type PaneStripParts,
} from "./paneStripLayout";

// Every row a pane kind draws: maximized or not, with or without Close, and the lone shell with
// its status and Show chat.
const ROWS: readonly [string, PaneStripParts][] = [
  ["split pane", { actions: 4, restore: false }],
  ["maximized pane", { actions: 3, restore: true }],
  ["agent pane without Close", { actions: 3, restore: false }],
  ["lone splittable pane", { actions: 2, restore: false }],
  ["identity-only pane", { actions: 0, restore: false }],
  ["lone shell", { actions: 0, restore: false, fixed: [72, STRIP_BUTTON_WIDTH] }],
  // Its Chat/Terminal switch and its task preview at their least.
  ["chat pane showing tasks", { actions: 3, restore: false, fixed: [74, 68] }],
];

describe("paneStripLayout", () => {
  it("keeps a split's floor at icon, title, Restore and one action's room", () => {
    expect(PANE_STRIP_MIN_WIDTH).toBe(STRIP_PADDING + 22 + 48 + 20 + 20 + 3 * STRIP_GAP);
  });

  it.each(ROWS)("never draws past the width at or above its floor: %s", (_name, parts) => {
    const floor = paneStripMinWidth(parts);
    for (let width = floor; width <= 900; width += 1) {
      const layout = paneStripLayout(width, parts);
      expect(layout.compact, `at ${width}`).toBe(false);
      expect(paneStripShownWidth(layout, parts), `at ${width}`).toBeLessThanOrEqual(width);
      // Identity stays at or above the floor.
      expect(layout.title, `at ${width}`).toBe(true);
    }
  });

  it.each(ROWS)(
    "below the floor keeps only the controls, still inside the row: %s",
    (_name, parts) => {
      const floor = paneStripMinWidth(parts);
      const controls = paneStripShownWidth(
        { compact: true, title: false, actions: 0, icon: false },
        parts,
      );
      for (let width = 0; width < floor; width += 1) {
        const layout = paneStripLayout(width, parts);
        expect(layout.compact, `at ${width}`).toBe(true);
        expect(layout.actions, `at ${width}`).toBe(0);
        // Narrower than its controls, the row shows just them and overflows.
        const shown = paneStripShownWidth(layout, parts);
        if (width >= controls) expect(shown, `at ${width}`).toBeLessThanOrEqual(width);
        else expect(shown, `at ${width}`).toBe(controls);
      }
    },
  );

  it.each(ROWS)(
    "below the floor keeps the icon only while it fits beside the controls: %s",
    (_name, parts) => {
      const controls = paneStripShownWidth(
        { compact: true, title: false, actions: 0, icon: false },
        parts,
      );
      const withIcon = controls + STRIP_ICON_WIDTH + STRIP_GAP;
      for (let width = 0; width < paneStripMinWidth(parts); width += 1) {
        const layout = paneStripLayout(width, parts);
        expect(layout.icon, `at ${width}`).toBe(width >= withIcon);
        // Kept, the icon never pushes the controls out of the row.
        if (layout.icon) {
          expect(paneStripShownWidth(layout, parts), `at ${width}`).toBeLessThanOrEqual(width);
        }
      }
    },
  );

  it("folds Close first, then Maximize, Split down and Split right", () => {
    const parts = { actions: 4, restore: false };
    const floor = paneStripMinWidth(parts);
    const step = STRIP_BUTTON_WIDTH + STRIP_GAP;
    expect(paneStripLayout(floor, parts).actions).toBe(0);
    expect(paneStripLayout(floor + step - 1, parts).actions).toBe(0);
    expect(paneStripLayout(floor + step, parts).actions).toBe(1);
    expect(paneStripLayout(floor + 3 * step, parts).actions).toBe(3);
    expect(paneStripLayout(floor + 4 * step, parts).actions).toBe(4);
    expect(paneStripLayout(2000, parts).actions).toBe(4);
  });

  it("gives a maximized pane's actions the room the label used to take", () => {
    const parts = { actions: 1, restore: true };
    const floor = paneStripMinWidth(parts);
    const step = STRIP_BUTTON_WIDTH + STRIP_GAP;
    expect(paneStripLayout(floor + step - 1, parts).actions).toBe(0);
    expect(paneStripLayout(floor + step, parts).actions).toBe(1);
  });
});
