// The design-tool platform (core/designPlatform.ts) for the Chrome browser tab, whose page is
// frames: Draw works on a still of the frame, and its screenshot is that still with the marks,
// at the frame's own resolution. Annotate works on the live frame, asking the host what's on
// the page and which components rendered it (chromeBrowserDesignChannel.ts): the layer's
// coordinates are the frame as shown, scaled to the page's CSS pixels for the host and back
// for the layer. Its element screenshot is cut from the live frame.
import type {
  DesignPage,
  DesignPlatform,
} from "@/components/BrowserPane/designTools/core/designPlatform";
import type { CssRect, Shape } from "@/components/BrowserPane/designTools/core/designToolsStore";
import { drawingScreenshot } from "@/components/BrowserPane/designTools/desktopCapture";
import type { LayerRect } from "@/components/BrowserPane/designTools/layerParts";
import type { ChromeBrowserDesignChannel } from "./chromeBrowserDesignChannel";
import { fitPage } from "./chromeBrowserProtocol";

export const PAGE_TOOLS_UNAVAILABLE = "Only Draw works on this browser's page.";
const NO_FRAME_TO_CAPTURE = "There's no page on screen to capture.";
const NOT_ON_SCREEN = "The element isn't on screen.";
// Room round an element's screenshot, in the page's CSS pixels, as the desktop app leaves.
const ELEMENT_SHOT_PAD = 8;

/** The frame Draw marks up, and the size (CSS pixels) it's shown at, which marks are in. */
export interface FrameStill {
  image: HTMLCanvasElement;
  viewport: { width: number; height: number };
}

/** A copy of what `frame` shows now, or null when it shows nothing. */
export function copyFrame(frame: HTMLCanvasElement | null): HTMLCanvasElement | null {
  if (!frame || frame.width < 1 || frame.height < 1) return null;
  const still = frame.ownerDocument.createElement("canvas");
  still.width = frame.width;
  still.height = frame.height;
  const context = still.getContext("2d");
  if (!context) return null;
  context.drawImage(frame, 0, 0);
  return still;
}

/** The largest rect with `size`'s shape that fits in `stage`, centered in it. */
export function fitFrame(stage: LayerRect, size: { width: number; height: number }): LayerRect {
  const { width, height } = fitPage(size, stage);
  if (width <= 0 || height <= 0) return { left: stage.left, top: stage.top, width: 0, height: 0 };
  return {
    left: stage.left + (stage.width - width) / 2,
    top: stage.top + (stage.height - height) / 2,
    width,
    height,
  };
}

/**
 * `shapes` with every point scaled by `factor`, for a still shown at a new size. Only where
 * marks are moves: line width and text size stay as drawn on screen, as in the Browser pane.
 */
export function scaleShapes(shapes: readonly Shape[], factor: number): Shape[] {
  return shapes.map((shape) => ({
    ...shape,
    points: shape.points.map(({ x, y }) => ({ x: x * factor, y: y * factor })),
  }));
}

/** The live page as Annotate sees it: where its frame is shown, and the page's own size. */
export interface LivePage {
  /** The canvas the frames are painted on, at the frame's resolution. */
  frame: HTMLCanvasElement | null;
  /** Where the frame is shown, in the layer's coordinates. */
  rect: LayerRect;
  /** The page's size in CSS pixels, which the host's answers are in. */
  page: { width: number; height: number };
}

/** Page CSS pixels per layer pixel; null while the page isn't shown. */
function pageScale(live: LivePage | null): number | null {
  if (!live || live.rect.width <= 0 || live.page.width <= 0) return null;
  return live.page.width / live.rect.width;
}

const isFiniteNumber = (value: unknown): value is number =>
  typeof value === "number" && Number.isFinite(value);

/** A hit's answer with its rect in the layer's pixels; anything else (it's the page's) as it came. */
function scaledAnswer(answer: string, scale: number): string {
  let value: unknown;
  try {
    value = JSON.parse(answer);
  } catch {
    return answer;
  }
  if (!value || typeof value !== "object" || !("rect" in value)) return answer;
  const rect = (value as { rect?: Partial<CssRect> }).rect;
  if (!rect || ![rect.x, rect.y, rect.width, rect.height].every(isFiniteNumber)) return answer;
  const { x, y, width, height } = rect as CssRect;
  return JSON.stringify({
    ...value,
    rect: { x: x / scale, y: y / scale, width: width / scale, height: height / scale },
  });
}

const WHEEL_MODIFIER_BITS: Record<string, number> = { alt: 1, control: 2, meta: 4, shift: 8 };

/** Annotate's page: the host's answers about the page `live()` shows. */
function annotatePage(
  channel: ChromeBrowserDesignChannel,
  live: () => LivePage | null,
): DesignPage {
  return {
    hitTest: async (x, y) => {
      const scale = pageScale(live());
      if (scale === null) return "null";
      const answer = await channel.request({ op: "hit_test", x: x * scale, y: y * scale });
      return scaledAnswer(answer, scale);
    },
    // Names only (no sources), from a host that can ask the page's own world for them.
    react: async (target) =>
      channel.supports("react") ? channel.request({ op: "react", key: target.key }) : "null",
    // The wheel turned over Annotate: it scrolls what's under it in Chrome, as the wheel would.
    scroll: async (x, y, dx, dy, modifiers = []) => {
      const scale = pageScale(live());
      if (scale === null) return "";
      channel.sendInput({
        type: "mouse",
        event: "wheel",
        x: x * scale,
        y: y * scale,
        button: "none",
        buttons: 0,
        modifiers: modifiers.reduce((mask, key) => mask | (WHEEL_MODIFIER_BITS[key] ?? 0), 0),
        delta_x: dx * scale,
        delta_y: dy * scale,
      });
      return "";
    },
  };
}

/** The live frame round an element (`rect`, in the layer's pixels), as a PNG file. */
async function elementShot(live: LivePage | null, rect: CssRect): Promise<File> {
  const scale = pageScale(live);
  const frame = live?.frame;
  if (scale === null || !live || !frame || frame.width < 1) throw new Error(NO_FRAME_TO_CAPTURE);
  const density = frame.width / live.page.width;
  const left = Math.max(0, rect.x * scale - ELEMENT_SHOT_PAD);
  const top = Math.max(0, rect.y * scale - ELEMENT_SHOT_PAD);
  const right = Math.min(live.page.width, (rect.x + rect.width) * scale + ELEMENT_SHOT_PAD);
  const bottom = Math.min(live.page.height, (rect.y + rect.height) * scale + ELEMENT_SHOT_PAD);
  if (right - left < 2 || bottom - top < 2) throw new Error(NOT_ON_SCREEN);
  const canvas = frame.ownerDocument.createElement("canvas");
  canvas.width = Math.round((right - left) * density);
  canvas.height = Math.round((bottom - top) * density);
  const context = canvas.getContext("2d");
  if (!context) throw new Error(NO_FRAME_TO_CAPTURE);
  context.drawImage(
    frame,
    left * density,
    top * density,
    canvas.width,
    canvas.height,
    0,
    0,
    canvas.width,
    canvas.height,
  );
  const blob = await new Promise<Blob | null>((resolve) => {
    canvas.toBlob(resolve, "image/png");
  });
  if (!blob) throw new Error(NO_FRAME_TO_CAPTURE);
  return new File([blob], "design-element.png", { type: "image/png" });
}

/**
 * The platform of a tab whose Draw still is what `still()` returns, and whose live page is
 * `live()`'s. Annotate works where `channel`'s host answers hit tests.
 */
export function chromeBrowserDesignPlatform(
  still: () => FrameStill | null,
  live: () => LivePage | null = () => null,
  channel: ChromeBrowserDesignChannel | null = null,
): DesignPlatform {
  const page = channel ? annotatePage(channel, live) : null;
  return {
    page: async () => (page && channel?.supports("hit_test") ? page : PAGE_TOOLS_UNAVAILABLE),
    capture: {
      screenshot: async (_tabId, marks) => {
        const shot = still();
        if (!shot) throw new Error(NO_FRAME_TO_CAPTURE);
        const { image, viewport } = shot;
        return drawingScreenshot(
          { png: image.toDataURL("image/png"), width: image.width, height: image.height, viewport },
          marks,
        );
      },
      element: async (_tabId, rect) => {
        if (!channel) throw new Error(PAGE_TOOLS_UNAVAILABLE);
        return elementShot(live(), rect);
      },
    },
  };
}
