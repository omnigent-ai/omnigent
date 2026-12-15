// Guards the Chrome tab's design platform: where Draw's still sits, copying the frame, and the
// screenshot composited at the frame's own resolution, through the real compositor; Annotate's
// hit tests and wheel turns scaled between the frame as shown and the page, and its element
// screenshot cut from the live frame.
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Shape } from "@/components/BrowserPane/designTools/core/designToolsStore";
import { fakeImageDecoding, pixelAt, pngSize } from "@/test/decodedImages";
import { ChromeBrowserDesignChannel } from "./chromeBrowserDesignChannel";
import type { ChromeBrowserClientMessage } from "./chromeBrowserProtocol";
import {
  chromeBrowserDesignPlatform,
  copyFrame,
  fitFrame,
  PAGE_TOOLS_UNAVAILABLE,
  scaleShapes,
} from "./chromeBrowserDesignPlatform";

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

describe("chromeBrowserDesignPlatform", () => {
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
    const platform = chromeBrowserDesignPlatform(() => ({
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
    const platform = chromeBrowserDesignPlatform(() => null);
    await expect(platform.page("tab")).resolves.toBe(PAGE_TOOLS_UNAVAILABLE);
    await expect(platform.capture.screenshot("tab", [PEN])).rejects.toThrow("no page on screen");
    await expect(
      platform.capture.element("tab", { x: 0, y: 0, width: 1, height: 1 }),
    ).rejects.toThrow(PAGE_TOOLS_UNAVAILABLE);
  });
});

describe("chromeBrowserDesignPlatform's Annotate", () => {
  // A 1280x800 page shown at half its size, its frames at 2x.
  const frame = canvasOf(2560, 1600);
  const live = {
    frame,
    rect: { left: 10, top: 20, width: 640, height: 400 },
    page: { width: 1280, height: 800 },
  };

  function connected(answer = (message: ChromeBrowserClientMessage) => message) {
    const sent: ChromeBrowserClientMessage[] = [];
    const design = new ChromeBrowserDesignChannel((message) => {
      sent.push(answer(message));
      return true;
    });
    design.connect(["hit_test"]);
    return {
      design,
      sent,
      platform: chromeBrowserDesignPlatform(
        () => null,
        () => live,
        design,
      ),
    };
  }

  it("hit-tests the page at the point shown, and gives the element back where it's shown", async () => {
    const { design, sent, platform } = connected();
    const page = await platform.page("tab");
    if (typeof page === "string") throw new Error(page);

    const hit = page.hitTest(100, 50);
    expect(sent).toEqual([{ type: "design", id: "d1", op: "hit_test", x: 200, y: 100 }]);
    design.answer({
      type: "design_result",
      id: "d1",
      result: JSON.stringify({
        element: { tag: "button" },
        rect: { x: 180, y: 90, width: 80, height: 24 },
        key: "e1",
      }),
    });

    expect(JSON.parse(await hit)).toEqual({
      element: { tag: "button" },
      rect: { x: 90, y: 45, width: 40, height: 12 },
      key: "e1",
    });
    // An answer that isn't a hit (nothing there, or not the page's usual reply) passes as it is.
    const nothing = page.hitTest(1, 1);
    design.answer({ type: "design_result", id: "d2", result: "null" });
    await expect(nothing).resolves.toBe("null");
  });

  it("asks the host for the components round a keyed element, where it can", async () => {
    const { design, sent, platform } = connected();
    const page = await platform.page("tab");
    if (typeof page === "string" || !page.react) throw new Error("no React on the page");

    // A host that only hit-tests: nothing is asked.
    await expect(page.react({ key: "1-e7" })).resolves.toBe("null");
    expect(sent).toEqual([]);

    design.connect(["hit_test", "react"]);
    const names = page.react({ key: "1-e7" }, { brief: true });
    expect(sent).toEqual([{ type: "design", id: "d1", op: "react", key: "1-e7" }]);
    design.answer({ type: "design_result", id: "d1", result: '{"components":["SaveButton"]}' });
    await expect(names).resolves.toBe('{"components":["SaveButton"]}');
  });

  it("turns the wheel in Chrome where it was turned over the frame, with its keys", async () => {
    const { sent, platform } = connected();
    const page = await platform.page("tab");
    if (typeof page === "string") throw new Error(page);

    await page.scroll(100, 50, 0, 30, ["control", "shift"]);

    expect(sent).toEqual([
      {
        type: "mouse",
        event: "wheel",
        x: 200,
        y: 100,
        button: "none",
        buttons: 0,
        modifiers: 2 | 8,
        delta_x: 0,
        delta_y: 60,
      },
    ]);
  });

  it("cuts the element's screenshot from the live frame, at its resolution", async () => {
    const capture = fakeImageDecoding();
    const context = frame.getContext("2d");
    if (!context) throw new Error("no 2D context");
    context.fillStyle = "#0000ff";
    context.fillRect(0, 0, 2560, 1600);
    // The element: page (200, 100) to (280, 124), green in the frame's own pixels.
    context.fillStyle = "#00ff00";
    context.fillRect(400, 200, 160, 48);
    const { platform } = connected();

    const file = await platform.capture.element("tab", { x: 100, y: 50, width: 40, height: 12 });

    expect([file.name, file.type]).toEqual(["design-element.png", "image/png"]);
    // 8 page pixels of room round it, at the frame's 2x.
    expect(await pngSize(file)).toEqual({ width: 192, height: 80 });
    const [shot] = capture.encoded;
    if (!shot) throw new Error("nothing was encoded");
    expect(pixelAt(shot, 4, 4)).toEqual([0, 0, 255, 255]);
    expect(pixelAt(shot, 96, 40)).toEqual([0, 255, 0, 255]);
  });

  it("has no element screenshot of a page that isn't shown, or off its edges", async () => {
    const { design } = connected();
    const hidden = chromeBrowserDesignPlatform(
      () => null,
      () => null,
      design,
    );
    await expect(
      hidden.capture.element("tab", { x: 0, y: 0, width: 10, height: 10 }),
    ).rejects.toThrow("no page on screen");
    const { platform } = connected();
    await expect(
      platform.capture.element("tab", { x: 700, y: 10, width: 10, height: 10 }),
    ).rejects.toThrow("isn't on screen");
  });

  it("offers Annotate only while the host answers hit tests", async () => {
    const { design, platform } = connected();
    await expect(platform.page("tab")).resolves.not.toBe(PAGE_TOOLS_UNAVAILABLE);
    // The stream came back from a runner that doesn't.
    design.connect([]);
    await expect(platform.page("tab")).resolves.toBe(PAGE_TOOLS_UNAVAILABLE);
  });
});
