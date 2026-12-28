import { describe, expect, it } from "vitest";

import { scrollToNearestWithin } from "./scrollParent";

// A 100px-tall scroller at the top of the viewport, scrolled 50px, inside a page scrolled 12px sideways.
function revealRow(rowTop: number, rowHeight: number) {
  const page = document.createElement("div");
  const scroller = document.createElement("div");
  const row = document.createElement("div");
  page.append(scroller);
  scroller.append(row);
  page.scrollLeft = 12;
  scroller.scrollTop = 50;
  Object.defineProperty(scroller, "clientHeight", { value: 100 });
  scroller.getBoundingClientRect = () => DOMRect.fromRect({ y: 0, height: 100 });
  row.getBoundingClientRect = () => DOMRect.fromRect({ y: rowTop, height: rowHeight });
  scrollToNearestWithin(row, scroller);
  return { scrollTop: scroller.scrollTop, pageScrollLeft: page.scrollLeft };
}

describe("scrollToNearestWithin", () => {
  it("scrolls up to a row above the view", () => {
    expect(revealRow(-30, 20).scrollTop).toBe(20);
  });

  it("scrolls down just far enough to show a row below the view", () => {
    expect(revealRow(90, 20).scrollTop).toBe(60);
  });

  it("leaves a fully visible row alone", () => {
    expect(revealRow(10, 20).scrollTop).toBe(50);
  });

  it("keeps the top of a row taller than the view in sight", () => {
    expect(revealRow(20, 200).scrollTop).toBe(70);
  });

  it("moves no ancestor", () => {
    expect(revealRow(-30, 20).pageScrollLeft).toBe(12);
  });
});
