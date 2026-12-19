const { test } = require("node:test");
const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const {
  currentBrowserPage,
  nativeBrowserPreviewEnabled,
  openNativeBrowserWindow,
} = require("../src/nativeBrowserWindow");

test("the preview requires an explicit switch on an unpackaged macOS 26+ shell", () => {
  const input = { packaged: false, platform: "darwin", systemVersion: "26.7.3", requested: true };
  assert.ok(nativeBrowserPreviewEnabled(input));
  for (const override of [
    { packaged: true },
    { platform: "linux" },
    { systemVersion: "15.7" },
    { requested: false },
  ]) {
    assert.equal(nativeBrowserPreviewEnabled({ ...input, ...override }), false);
  }
});

test("only the current user-owned web page can seed a native window", () => {
  const registry = (url, agentContext = null, destroyed = false) => ({
    activeConversationId: () => "current",
    get: (id) =>
      id === "current" && {
        agentContext,
        view: { webContents: { getURL: () => url, isDestroyed: () => destroyed } },
      },
  });
  const page = "https://browser.example/page";
  assert.equal(currentBrowserPage(registry(page)), page);
  assert.equal(currentBrowserPage(registry(page, { revoked: false })), "");
  assert.equal(currentBrowserPage(registry(page, null, true)), "");
  assert.equal(currentBrowserPage(registry("file:///test.html")), "");
  assert.equal(currentBrowserPage(registry("https://user:secret@browser.example/")), "");
  assert.equal(currentBrowserPage(undefined), "");
});

test("mount before showing the window and dispose of a failed mount", () => {
  const handle = Buffer.alloc(8);
  const events = [];
  let fail = false;
  class Window extends EventEmitter {
    getNativeWindowHandle() {
      return handle;
    }
    isDestroyed() {
      return false;
    }
    show() {
      events.push("show");
    }
    destroy() {
      events.push("destroy");
    }
  }
  const options = {
    BrowserWindow: Window,
    initialUrl: "https://browser.example/page",
    dialog: { showErrorBox: (_title, error) => events.push(error) },
    loadAddon: () => ({
      mount(view, _host, url) {
        assert.equal(view, handle);
        assert.equal(url, options.initialUrl);
        events.push("mount");
        if (fail) throw new Error("mount failed");
      },
    }),
  };
  openNativeBrowserWindow(options).emit("closed");
  fail = true;
  assert.equal(openNativeBrowserWindow(options), null);
  assert.deepEqual(events, ["mount", "show", "mount", "destroy", "mount failed"]);
});
