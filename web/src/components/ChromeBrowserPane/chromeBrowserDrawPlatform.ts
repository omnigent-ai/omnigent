// The design-tool platform (core/designPlatform.ts) for the Chrome browser tab, whose page is
// frames: there's no page document to work in, so only Draw works, on a still of the frame.
// Its screenshot is that still with the marks, at the frame's own resolution.
import type { DesignPlatform } from "@/components/BrowserPane/designTools/core/designPlatform";
import type { Shape } from "@/components/BrowserPane/designTools/core/designToolsStore";
import { drawingScreenshot } from "@/components/BrowserPane/designTools/desktopCapture";
import type { LayerRect } from "@/components/BrowserPane/designTools/layerParts";
import { fitPage } from "./chromeBrowserProtocol";

export const PAGE_TOOLS_UNAVAILABLE = "Only Draw works on this browser's page.";
const NO_FRAME_TO_CAPTURE = "There's no page on screen to capture.";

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

/** The platform of a tab whose page is the frame `still()` returns. */
export function chromeBrowserDrawPlatform(still: () => FrameStill | null): DesignPlatform {
  return {
    page: async () => PAGE_TOOLS_UNAVAILABLE,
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
      element: async () => {
        throw new Error(PAGE_TOOLS_UNAVAILABLE);
      },
    },
  };
}
