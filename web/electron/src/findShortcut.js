// Cmd/Ctrl+F from the desktop menu: the composer's own search when its editor has focus,
// otherwise the window's find bar. The menu accelerator takes the key before the page does,
// so the page is asked to claim it.
"use strict";

/**
 * @param {boolean} composerClaimed true when the composer's editor took the key.
 * @returns {"composer" | "findBar"}
 */
function routeFindShortcut(composerClaimed) {
  return composerClaimed ? "composer" : "findBar";
}

/**
 * Page script: when the focused element is the composer's CodeMirror content, dispatch a
 * Mod-F keydown there. CodeMirror's keymap opens its search panel and cancels the event,
 * which is how the script learns the composer claimed the key. Any other focus returns false.
 *
 * @param {boolean} isMac
 * @returns {string}
 */
function composerFindScript(isMac) {
  return `(() => {
    const el = document.activeElement;
    if (!el || !el.matches || !el.matches(".cm-content[data-composer-input]")) return false;
    const key = new KeyboardEvent("keydown", {
      key: "f", code: "KeyF", bubbles: true, cancelable: true,
      ctrlKey: ${!isMac}, metaKey: ${isMac},
    });
    return !el.dispatchEvent(key);
  })()`;
}

module.exports = { routeFindShortcut, composerFindScript };
