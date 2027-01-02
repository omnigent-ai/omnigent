import { describe, expect, it } from "vitest";

import { FIT_VIEW, MAX_ZOOM, clampView, panView, zoomView } from "./desktopZoom";

// A 4:3 desktop letterboxed in a 1000x500 pane renders 666.67x500, centered.
const VIEWPORT = { width: 1000, height: 500 };
const ASPECT = 4 / 3;

describe("desktopZoom", () => {
  it("fits the whole render at zoom 1", () => {
    expect(clampView({ zoom: 1, x: 300, y: -40 }, VIEWPORT, ASPECT)).toEqual(FIT_VIEW);
  });

  it("zooms around the anchor so the point under it stays put", () => {
    const view = zoomView(FIT_VIEW, 2, { x: 500, y: 250 }, VIEWPORT, ASPECT);
    expect(view).toEqual({ zoom: 2, x: 500, y: 250 });
  });

  it("keeps the viewport on the image, not the letterbox, when panning", () => {
    const zoomed = { zoom: 2, x: 500, y: 250 };
    // At 2x the image spans x 333.33..1666.67 of the 2000px render.
    const left = panView(zoomed, 10_000, 10_000, VIEWPORT, ASPECT);
    expect(left.x).toBeCloseTo(1000 / 3);
    expect(left.y).toBe(0);
    const right = panView(zoomed, -10_000, -10_000, VIEWPORT, ASPECT);
    expect(right.x).toBeCloseTo(1000 / 3 + 1333.33 - 1000, 1);
    expect(right.y).toBe(500);
  });

  it("centers an axis whose zoomed image is still narrower than the pane", () => {
    // At 1.2x the image is 800px wide in a 1000px pane, inside a 1200px render.
    expect(panView({ zoom: 1.2, x: 100, y: 0 }, 50, 0, VIEWPORT, ASPECT).x).toBe(100);
  });

  it("stays between fit and the maximum zoom", () => {
    const center = { x: 500, y: 250 };
    expect(zoomView(FIT_VIEW, 0.5, center, VIEWPORT, ASPECT)).toEqual(FIT_VIEW);
    expect(zoomView(FIT_VIEW, 100, center, VIEWPORT, ASPECT).zoom).toBe(MAX_ZOOM);
  });
});
