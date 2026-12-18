import { describe, expect, it } from "vitest";

import {
  PANE_STRIP_GRIP_ATTRIBUTE,
  paneStripZone,
  zoneMaximizes,
  zoneMoves,
} from "./paneStripGrip";

/** A toolbar row holding a title grip with its icon and name, and a button after it. */
function toolbar() {
  const row = document.createElement("div");
  row.innerHTML = `<span ${PANE_STRIP_GRIP_ATTRIBUTE}><span data-icon></span><span data-name>zsh</span></span><span data-space></span><button></button>`;
  const part = (selector: string) => row.querySelector(selector)!;
  return { row, grip: part(`[${PANE_STRIP_GRIP_ATTRIBUTE}]`), part };
}

describe("paneStripZone", () => {
  it("is the grip over the title, its icon and name included, and the row elsewhere", () => {
    const { row, grip, part } = toolbar();
    expect(paneStripZone(grip)).toBe("grip");
    expect(paneStripZone(part("[data-icon]"))).toBe("grip");
    expect(paneStripZone(part("[data-name]"))).toBe("grip");
    expect(paneStripZone(part("[data-space]"))).toBe("row");
    expect(paneStripZone(row)).toBe("row");
    expect(paneStripZone(null)).toBe("row");
  });

  it("moves from the grip or a whole row, and maximizes from the rest or a whole row", () => {
    expect([zoneMoves("grip"), zoneMoves("row"), zoneMoves("whole")]).toEqual([true, false, true]);
    expect([zoneMaximizes("grip"), zoneMaximizes("row"), zoneMaximizes("whole")]).toEqual([
      false,
      true,
      true,
    ]);
  });
});
