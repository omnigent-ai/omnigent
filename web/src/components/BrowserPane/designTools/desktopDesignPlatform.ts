// The desktop app's design-tool platform (core/designPlatform.ts), one per Browser view while
// its toolbar is mounted. Each page operation (React's with the bridge the app ships) is a
// request to main; screenshots are main's captures of the page alone.
import type { DesignPage, DesignPlatform } from "./core/designPlatform";
import type { CssRect, Shape } from "./core/designToolsStore";
import { drawingScreenshot, elementScreenshot } from "./desktopCapture";
import type { DesignOverlay } from "./desktopOverlay";

/** The platform of the Browser view `overlay` shows its tools on. */
export function desktopDesignPlatform(overlay: DesignOverlay): DesignPlatform {
  const result = async (op: string, args: Record<string, unknown>) =>
    (await overlay.request(op, args)).result ?? "";
  const page: DesignPage = {
    hitTest: (x, y) => result("hitTest", { x, y }),
    scroll: (x, y, dx, dy, modifiers = []) =>
      result("scroll", { x, y, dx, dy, ...(modifiers.length > 0 ? { modifiers } : {}) }),
    // A main that doesn't know these (an older app) refuses them: then there's no React.
    react: async (target, options) => {
      try {
        return await result("react", { target, ...(options?.brief ? { brief: true } : {}) });
      } catch {
        return "null";
      }
    },
    reactParent: (key) => result("reactParent", { key }).catch(() => "null"),
    elementRect: (key) => result("elementRect", { key }).catch(() => "null"),
  };
  return {
    page: async () => page,
    capture: {
      screenshot: async (_tabId: string, marks: readonly Shape[]) =>
        drawingScreenshot(await overlay.capture(), marks),
      element: (_tabId: string, rect: CssRect) => elementScreenshot(overlay, rect),
    },
  };
}
