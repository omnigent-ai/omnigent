// Cmd/Ctrl+F routing: the composer claims the key only when its CodeMirror content has focus.
"use strict";

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");

const { routeFindShortcut, composerFindScript } = require("../src/findShortcut");

// Runs the page script against a stub DOM. `claimed` is what CodeMirror does with the event:
// it cancels a keydown it handles, which makes dispatchEvent return false.
function runScript(activeElement, isMac, claimed) {
  const dispatched = [];
  const document = { activeElement };
  // `new` on a function that returns an object yields that object.
  function KeyboardEvent(type, init) {
    return { type, init };
  }
  const stub = activeElement && {
    matches: (selector) =>
      selector === ".cm-content[data-composer-input]" && activeElement.isComposer,
    dispatchEvent: (event) => {
      dispatched.push(event);
      return !claimed;
    },
  };
  if (stub) document.activeElement = stub;
  const result = vm.runInNewContext(composerFindScript(isMac), { document, KeyboardEvent });
  return { result, dispatched };
}

describe("routeFindShortcut", () => {
  it("hands the key to the composer when it claimed it, else to the find bar", () => {
    assert.equal(routeFindShortcut(true), "composer");
    assert.equal(routeFindShortcut(false), "findBar");
  });
});

describe("composerFindScript", () => {
  it("dispatches Ctrl+F off the Mac and Cmd+F on it", () => {
    const off = runScript({ isComposer: true }, false, true);
    assert.equal(off.dispatched[0].init.key, "f");
    assert.equal(off.dispatched[0].init.ctrlKey, true);
    assert.equal(off.dispatched[0].init.metaKey, false);

    const on = runScript({ isComposer: true }, true, true);
    assert.equal(on.dispatched[0].init.metaKey, true);
    assert.equal(on.dispatched[0].init.ctrlKey, false);
  });

  it("reports the key claimed when the composer cancels it", () => {
    assert.equal(runScript({ isComposer: true }, false, true).result, true);
  });

  it("reports the key unclaimed when the composer leaves it alone", () => {
    assert.equal(runScript({ isComposer: true }, false, false).result, false);
  });

  it("does not touch other focus targets", () => {
    const other = runScript({ isComposer: false }, false, true);
    assert.equal(other.result, false);
    assert.equal(other.dispatched.length, 0);
  });
});
