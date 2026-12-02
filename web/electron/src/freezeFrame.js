"use strict";

// A still of a Browser view's page, for the toolbar's More tools menu. The page is a native
// view over the app, so the app's menu shows only once the view is hidden; the app shows this
// still in the page's place meanwhile, so the page doesn't go blank behind the menu.

/** How long the page may take to paint before the menu opens without its still. */
const CAPTURE_TIMEOUT_MS = 1500;

/** A rejection after `ms`, with the timer it set (cleared once the capture answers). */
function deadline(ms) {
  let timer;
  const late = new Promise((_resolve, reject) => {
    timer = setTimeout(() => reject(new Error("capture timed out")), ms);
    timer.unref?.();
  });
  return { late, clear: () => clearTimeout(timer) };
}

/**
 * Entry `entry`'s page as a PNG data URL, its view's rect in the app page `sender`'s CSS
 * pixels, and the image's height over its width (docked DevTools take the rest); or why not.
 */
async function freezeFrame(entry, sender, { timeoutMs = CAPTURE_TIMEOUT_MS } = {}) {
  const view = entry.view;
  // A view that isn't shown needs no stand-in (and paints nothing).
  if (view.getVisible?.() === false) return { ok: false, error: "not shown" };
  const { late, clear } = deadline(timeoutMs);
  try {
    const image = await Promise.race([view.webContents.capturePage(), late]);
    const size = image.getSize();
    if (image.isEmpty() || size.width < 2 || size.height < 2) {
      return { ok: false, error: "empty capture" };
    }
    let zoom = 1;
    try {
      zoom = sender.getZoomFactor?.() || 1;
    } catch {
      /* torn down: unzoomed */
    }
    const bounds = view.getBounds?.() ?? { x: 0, y: 0, width: 0, height: 0 };
    return {
      ok: true,
      png: image.toDataURL(),
      rect: {
        x: bounds.x / zoom,
        y: bounds.y / zoom,
        width: bounds.width / zoom,
        height: bounds.height / zoom,
      },
      aspect: size.height / size.width,
    };
  } catch (error) {
    return { ok: false, error: error && error.message ? error.message : String(error) };
  } finally {
    clear();
  }
}

module.exports = { freezeFrame };
