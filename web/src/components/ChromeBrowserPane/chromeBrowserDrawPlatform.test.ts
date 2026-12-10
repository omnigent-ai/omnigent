// Guards the Chrome tab's Draw platform: where the still sits, copying the frame, and the
// screenshot composited at the frame's own resolution, through the real compositor.
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Shape } from "@/components/BrowserPane/designTools/core/designToolsStore";
import { fakeImageDecoding, pixelAt, pngSize } from "@/test/decodedImages";
import {
  chromeBrowserDrawPlatform,
  copyFrame,
  fitFrame,
  PAGE_TOOLS_UNAVAILABLE,
  scaleShapes,
} from "./chromeBrowserDrawPlatform";

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

const PEN: Shape = {
  kind: "pen",
  color: "#f00",
  points: [
    { x: 10, y: 20 },
    { x: 30, y: 40 },
  ],
};

function canvasOf(width: number, height: number): HTMLCanvasElement {
  const canvas = document.createElement("canvas");
  canvas.width = width;
  canvas.height = height;
  return canvas;
}

describe("fitFrame", () => {
  it("fits the frame's shape in the stage, centered", () => {
    const stage = { left: 10, top: 20, width: 800, height: 800 };
    expect(fitFrame(stage, { width: 1600, height: 1000 })).toEqual({
      left: 10,
      top: 170,
      width: 800,
      height: 500,
    });
  });

  it("has no room in an empty stage or for an empty frame", () => {
    const stage = { left: 10, top: 20, width: 0, height: 300 };
    expect(fitFrame(stage, { width: 100, height: 100 })).toMatchObject({ width: 0, height: 0 });
    expect(fitFrame({ ...stage, width: 300 }, { width: 0, height: 0 })).toMatchObject({
      width: 0,
    });
  });
});

describe("scaleShapes", () => {
  it("scales every point, keeping the rest of each mark", () => {
    expect(scaleShapes([PEN, { ...PEN, kind: "text", text: "here" }], 0.5)).toEqual([
      {
        ...PEN,
        points: [
          { x: 5, y: 10 },
          { x: 15, y: 20 },
        ],
      },
      {
        ...PEN,
        kind: "text",
        text: "here",
        points: [
          { x: 5, y: 10 },
          { x: 15, y: 20 },
        ],
      },
    ]);
  });
});

describe("copyFrame", () => {
  it("copies the frame at its own pixel size", () => {
    const frame = canvasOf(1280, 800);
    const context = frame.getContext("2d");
    if (!context) throw new Error("no 2D context");
    context.fillStyle = "#ff0000";
    context.fillRect(0, 0, 1280, 800);

    const still = copyFrame(frame);
    // Painting the frame again afterwards leaves the still as it was.
    context.fillStyle = "#0000ff";
    context.fillRect(0, 0, 1280, 800);

    expect(still).not.toBe(frame);
    expect([still?.width, still?.height]).toEqual([1280, 800]);
    expect([...(still?.getContext("2d")?.getImageData(640, 400, 1, 1).data ?? [])]).toEqual([
      255, 0, 0, 255,
    ]);
  });

  it("has nothing to copy before a frame is painted", () => {
    expect(copyFrame(null)).toBeNull();
    expect(copyFrame(canvasOf(0, 0))).toBeNull();
  });
});

describe("chromeBrowserDrawPlatform", () => {
  it("screenshots the still at its resolution, with marks in the size it's shown at", async () => {
    const capture = fakeImageDecoding();
    // A blue page with a green corner, shown at a quarter of its size.
    const image = canvasOf(2560, 1600);
    const page = image.getContext("2d");
    if (!page) throw new Error("no 2D context");
    page.fillStyle = "#0000ff";
    page.fillRect(0, 0, 2560, 1600);
    page.fillStyle = "#00ff00";
    page.fillRect(2400, 1500, 160, 100);
    const platform = chromeBrowserDrawPlatform(() => ({
      image,
      viewport: { width: 640, height: 400 },
    }));

    const file = await platform.capture.screenshot("tab", [PEN]);

    expect([file.name, file.type]).toEqual(["design-drawing.png", "image/png"]);
    expect(await pngSize(file)).toEqual({ width: 2560, height: 1600 });
    // The page fills the shot at its own pixels, and the pen line, drawn from (10, 20) to
    // (30, 40) where it was shown a quarter size, crosses (80, 120) in them.
    const [shot] = capture.encoded;
    if (!shot) throw new Error("nothing was encoded");
    expect(pixelAt(shot, 1000, 1000)).toEqual([0, 0, 255, 255]);
    expect(pixelAt(shot, 2500, 1550)).toEqual([0, 255, 0, 255]);
    expect(pixelAt(shot, 80, 120)).toEqual([255, 0, 0, 255]);
  });

  it("refuses page tools and a screenshot without a still", async () => {
    const platform = chromeBrowserDrawPlatform(() => null);
    await expect(platform.page("tab")).resolves.toBe(PAGE_TOOLS_UNAVAILABLE);
    await expect(platform.capture.screenshot("tab", [PEN])).rejects.toThrow("no page on screen");
    await expect(
      platform.capture.element("tab", { x: 0, y: 0, width: 1, height: 1 }),
    ).rejects.toThrow(PAGE_TOOLS_UNAVAILABLE);
  });
});
