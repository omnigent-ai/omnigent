// Cmd/Ctrl+F from the desktop menu: the page's own find when the page claims the key (the
// composer's search, or a terminal's or review's find bar), otherwise the window's find bar.
// The menu accelerator takes the key before the page does, so the page is asked to claim it.
"use strict";

/**
 * @param {boolean} pageClaimed true when a find in the page took the key.
 * @returns {"page" | "findBar"}
 */
function routeFindShortcut(pageClaimed) {
  return pageClaimed ? "page" : "findBar";
}

/**
 * Page script: replay Mod-F where the page would have seen it, and report whether something
 * cancelled it. The composer's CodeMirror content gets it directly, as its keymap listens there;
 * anything else gets it at the window, where the page's find routing listens, so a focused
 * terminal or text field never receives it as typing. A page without a find leaves it alone.
 *
 * @param {boolean} isMac
 * @returns {string}
 */
function pageFindScript(isMac) {
  return `(() => {
    const key = new KeyboardEvent("keydown", {
      key: "f", code: "KeyF", bubbles: true, cancelable: true,
      ctrlKey: ${!isMac}, metaKey: ${isMac},
    });
    const el = document.activeElement;
    if (el && el.matches && el.matches(".cm-content[data-composer-input]")) {
      return !el.dispatchEvent(key);
    }
    return !window.dispatchEvent(key);
  })()`;
}

module.exports = { routeFindShortcut, pageFindScript };
