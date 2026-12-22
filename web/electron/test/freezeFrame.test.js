// A still of a Browser view's page for the toolbar's More tools menu (src/freezeFrame.js),
// and the design tools channel's `freezeFrame` request for it.

const assert = require("node:assert/strict");
const { afterEach, beforeEach, describe, it } = require("node:test");

const { freezeFrame } = require("../src/freezeFrame");
const { registerDesignToolsIpc } = require("../src/designTools");

const image = (width = 400, height = 300) => ({
  getSize: () => ({ width, height }),
  isEmpty: () => false,
  toDataURL: () => "data:image/png;base64,AAAA",
});

function entryWith({ visible = true, capture = async () => image() } = {}) {
  return {
    view: {
      getVisible: () => visible,
      getBounds: () => ({ x: 100, y: 50, width: 800, height: 600 }),
      webContents: { capturePage: capture },
    },
  };
}

// The capture's deadline timer is unreferenced, so it doesn't keep the process alive: this does,
// so a test awaiting that deadline isn't ended before it fires.
const { setInterval: keepAlive, clearInterval: letGo } = globalThis;
let alive;
beforeEach(() => {
  alive = keepAlive(() => {}, 1000);
});
afterEach(() => letGo(alive));

describe("freezeFrame", () => {
  it("gives the page's image and its view's rect in the app's CSS pixels", async () => {
    const answer = await freezeFrame(entryWith(), { getZoomFactor: () => 2 });
    assert.deepEqual(answer, {
      ok: true,
      png: "data:image/png;base64,AAAA",
      rect: { x: 50, y: 25, width: 400, height: 300 },
      aspect: 0.75,
    });
  });

  it("needs no still for a view that isn't shown, or one that paints nothing", async () => {
    assert.deepEqual(await freezeFrame(entryWith({ visible: false }), {}), {
      ok: false,
      error: "not shown",
    });
    const blank = entryWith({ capture: async () => image(1, 1) });
    assert.deepEqual(await freezeFrame(blank, {}), { ok: false, error: "empty capture" });
  });

  it("gives up on a page that doesn't paint in time", async () => {
    const stuck = entryWith({ capture: () => new Promise(() => {}) });
    const answer = await freezeFrame(stuck, {}, { timeoutMs: 20 });
    assert.deepEqual(answer, { ok: false, error: "capture timed out" });
  });

  it("is a design tools request, for a view in the sender's window", async () => {
    let handler;
    const ipcMain = { handle: (_channel, fn) => (handler = fn) };
    const entry = entryWith();
    const registry = new Map([["v", entry]]);
    const seen = [];
    registerDesignToolsIpc({
      ipcMain,
      gateRegistry: () => ({ registry }),
      tools: {},
      freezeFrame: async (view, sender) => {
        seen.push([view, sender]);
        return { ok: true };
      },
    });
    const sender = { getZoomFactor: () => 1 };
    assert.deepEqual(await handler({ sender }, { op: "freezeFrame", conversationId: "v" }), {
      ok: true,
    });
    assert.deepEqual(seen, [[entry, sender]]);
    assert.deepEqual(await handler({ sender }, { op: "freezeFrame", conversationId: "w" }), {
      ok: false,
      error: "No browser view",
    });
  });
});
