// Cmd/Ctrl+F routing: the menu asks the page whether one of its finds claims the key.
"use strict";

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");
const { JSDOM } = require("jsdom");

const { routeFindShortcut, pageFindScript } = require("../src/findShortcut");

const PAGE = `<!doctype html>
  <div class="cm-content" data-composer-input contenteditable="true" tabindex="0"></div>
  <div data-terminal-id="terminal_bash_s1"><textarea class="xterm-helper-textarea"></textarea></div>
  <button id="other">Other</button>`;

/**
 * A page focused on `focus`. `pageFind` stands in for the page's find routing, a capture
 * listener on the window that cancels the keys it takes; `composerFind` for CodeMirror's keymap.
 */
function renderPage(t, { focus, pageFind = null, composerFind = false }) {
  const dom = new JSDOM(PAGE, { runScripts: "outside-only" });
  t.after(() => dom.window.close());
  const { document } = dom.window;
  const seen = { composer: [], terminal: [] };
  const composer = document.querySelector(".cm-content");
  const terminal = document.querySelector("textarea");
  composer.addEventListener("keydown", (event) => {
    seen.composer.push(event);
    if (composerFind) event.preventDefault();
  });
  terminal.addEventListener("keydown", (event) => seen.terminal.push(event));
  if (pageFind) {
    dom.window.addEventListener(
      "keydown",
      (event) => {
        if (pageFind(event)) event.preventDefault();
      },
      true,
    );
  }
  ({ composer, terminal, other: document.getElementById("other") })[focus].focus();
  const run = (isMac) => dom.window.eval(pageFindScript(isMac));
  return { run, seen };
}

describe("routeFindShortcut", () => {
  it("leaves the key to the page when it claimed it, else opens the find bar", () => {
    assert.equal(routeFindShortcut(true), "page");
    assert.equal(routeFindShortcut(false), "findBar");
  });
});

describe("pageFindScript", () => {
  it("lets the composer's search claim the key in its editor", (t) => {
    const page = renderPage(t, { focus: "composer", composerFind: true });
    assert.equal(page.run(true), true);
    assert.equal(page.seen.composer.length, 1);
  });

  it("lets a terminal's find claim the key without typing it into the terminal", (t) => {
    const keys = [];
    const page = renderPage(t, {
      focus: "terminal",
      pageFind: (event) => {
        keys.push({ meta: event.metaKey, ctrl: event.ctrlKey, key: event.key });
        return true;
      },
    });
    assert.equal(page.run(true), true);
    assert.deepEqual(keys, [{ meta: true, ctrl: false, key: "f" }]);
    assert.equal(page.seen.terminal.length, 0);
  });

  it("sends Ctrl+F off the Mac", (t) => {
    const keys = [];
    const page = renderPage(t, {
      focus: "other",
      pageFind: (event) => keys.push({ meta: event.metaKey, ctrl: event.ctrlKey }) > 0,
    });
    assert.equal(page.run(false), true);
    assert.deepEqual(keys, [{ meta: false, ctrl: true }]);
  });

  it("reports the key unclaimed when the page's finds leave it alone", (t) => {
    // Off the Mac a focused terminal's shell owns Ctrl+F, so the page's routing passes on it.
    const page = renderPage(t, { focus: "terminal", pageFind: () => false });
    assert.equal(page.run(false), false);
    assert.equal(page.seen.terminal.length, 0);
  });

  it("reports the key unclaimed by an older page with no find of its own", (t) => {
    const page = renderPage(t, { focus: "other" });
    assert.equal(page.run(true), false);
    const composerPage = renderPage(t, { focus: "composer" });
    assert.equal(composerPage.run(true), false);
  });

  it("leaves the key to an older page's file find, even with focus in a terminal", (t) => {
    // An older page's file viewer claims Cmd+F whenever it was the last surface opened or used,
    // even with focus in a terminal. The menu can't tell, so that page opens the file's find.
    const page = renderPage(t, {
      focus: "terminal",
      pageFind: (event) => event.metaKey && event.key === "f",
    });
    assert.equal(page.run(true), true);
    assert.equal(page.seen.terminal.length, 0);
  });
});
