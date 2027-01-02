"use strict";

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const fs = require("node:fs");
const path = require("node:path");
const { pathToFileURL } = require("node:url");
const { JSDOM } = require("jsdom");

const {
  createCustomRequestHeadersWindow,
  EDITOR_HEIGHT,
  EDITOR_WIDTH,
} = require("../src/custom_request_headers_window");

const EDITOR_PAGE = "/app/custom-headers/index.html";
const PAGE_DIR = path.join(__dirname, "../custom-headers");

class FakeWebContents extends EventEmitter {
  setWindowOpenHandler(handler) {
    this.windowOpenHandler = handler;
  }
  getURL() {
    return "";
  }
}

class FakeWindow extends EventEmitter {
  constructor(options = {}) {
    super();
    this.options = options;
    this.webContents = new FakeWebContents();
    this.destroyed = false;
    this.visible = false;
    this.focused = false;
    this.loadedFile = null;
  }
  isDestroyed() {
    return this.destroyed;
  }
  isMinimized() {
    return false;
  }
  restore() {}
  show() {
    this.visible = true;
  }
  focus() {
    this.focused = true;
  }
  close() {
    this.destroy();
  }
  destroy() {
    if (this.destroyed) return;
    this.destroyed = true;
    this.emit("closed");
  }
  loadFile(file) {
    this.loadedFile = file;
    return Promise.resolve();
  }
}

function makeEditor({ enabled = true, saved = [] } = {}) {
  const windows = [];
  function BrowserWindow(options) {
    const win = new FakeWindow(options);
    windows.push(win);
    return win;
  }
  const state = { enabled, saved, saves: [] };
  const handlers = new Map();
  const controller = createCustomRequestHeadersWindow({
    BrowserWindow,
    ipcMain: {
      handle: (channel, handler) => handlers.set(channel, handler),
      on: (channel, handler) => handlers.set(channel, handler),
    },
    nativeTheme: { shouldUseDarkColors: false },
    getHeaders: () => state.saved,
    saveHeaders: (headers) => {
      state.saves.push(headers);
      state.saved = headers;
    },
    isEnabled: () => state.enabled,
    editorPage: EDITOR_PAGE,
    preloadPath: "/app/src/custom_request_headers_preload.js",
    platform: "darwin",
  });
  controller.registerIpc();
  return { controller, handlers, state, windows };
}

function eventFor(win, url = pathToFileURL(EDITOR_PAGE).href) {
  return { sender: win.webContents, senderFrame: { url } };
}

describe("Custom Request Headers window", () => {
  it("packages the bundled editor page", () => {
    const packageConfig = require("../package.json");
    assert.ok(packageConfig.build.files.includes("custom-headers/**/*"));
    const html = fs.readFileSync(path.join(PAGE_DIR, "index.html"), "utf8");
    assert.match(html, /default-src 'none'; style-src 'unsafe-inline'; script-src 'self'/);
    assert.ok(fs.existsSync(path.join(PAGE_DIR, "index.js")));
  });

  it("opens a sandboxed shell-owned modal and reuses it", () => {
    const h = makeEditor();
    const parent = new FakeWindow();
    const first = h.controller.open(parent);

    assert.equal(first.options.parent, parent);
    assert.equal(first.options.modal, true);
    assert.equal(first.options.width, EDITOR_WIDTH);
    assert.equal(first.options.height, EDITOR_HEIGHT);
    assert.equal(first.options.webPreferences.contextIsolation, true);
    assert.equal(first.options.webPreferences.nodeIntegration, false);
    assert.equal(first.options.webPreferences.sandbox, true);
    assert.equal(first.loadedFile, EDITOR_PAGE);
    assert.deepEqual(first.webContents.windowOpenHandler(), { action: "deny" });
    const navigation = { prevented: false, preventDefault: () => (navigation.prevented = true) };
    first.webContents.emit("will-navigate", navigation, "https://other.example/");
    assert.equal(navigation.prevented, true);
    first.emit("ready-to-show");
    assert.equal(first.visible, true);

    assert.equal(h.controller.open(parent), first);
    assert.equal(h.windows.length, 1);
    assert.equal(first.focused, true);
  });

  it("does not open while the Debug menu is off", () => {
    const h = makeEditor({ enabled: false });
    assert.equal(h.controller.open(new FakeWindow()), null);
    assert.equal(h.windows.length, 0);
  });

  it("returns the saved headers only to its own bundled page", () => {
    const saved = [{ name: "X-Route-Selector", value: "instance-7" }];
    const h = makeEditor({ saved });
    const editor = h.controller.open(new FakeWindow());
    const get = h.handlers.get("omnigent:custom-request-headers-get");

    assert.deepEqual(get(eventFor(editor)), saved);
    assert.throws(() => get(eventFor(new FakeWindow())), /only be changed from their own window/);
    assert.throws(
      () => get(eventFor(editor, "https://omnigent.example.test/")),
      /only be changed from their own window/,
    );
  });

  it("saves a valid list and reports an invalid one without saving", () => {
    const h = makeEditor();
    const editor = h.controller.open(new FakeWindow());
    const save = h.handlers.get("omnigent:custom-request-headers-save");

    assert.deepEqual(save(eventFor(editor), [{ name: " X-A ", value: " 1 " }]), {
      ok: true,
      headers: [{ name: "X-A", value: "1" }],
    });
    assert.deepEqual(h.state.saves, [[{ name: "X-A", value: "1" }]]);

    assert.deepEqual(save(eventFor(editor), [{ name: "Cookie", value: "a=b" }]), {
      ok: false,
      error: "The Cookie header can't be set here.",
    });
    assert.equal(h.state.saves.length, 1);

    assert.throws(() => save(eventFor(new FakeWindow()), []), /their own window/);
    assert.equal(h.state.saves.length, 1);
  });

  it("refuses to read or save once the Debug menu is off", () => {
    const h = makeEditor();
    const editor = h.controller.open(new FakeWindow());
    h.state.enabled = false;

    assert.throws(() => h.handlers.get("omnigent:custom-request-headers-get")(eventFor(editor)));
    assert.throws(() =>
      h.handlers.get("omnigent:custom-request-headers-save")(eventFor(editor), []),
    );
    assert.deepEqual(h.state.saves, []);
  });

  it("closes only when its own page asks, and with its parent", () => {
    const h = makeEditor();
    const parent = new FakeWindow();
    const editor = h.controller.open(parent);
    const close = h.handlers.get("omnigent:custom-request-headers-close");

    close(eventFor(new FakeWindow()));
    assert.equal(editor.destroyed, false);
    close(eventFor(editor));
    assert.equal(editor.destroyed, true);

    const second = h.controller.open(parent);
    parent.emit("closed");
    assert.equal(second.destroyed, true);
  });
});

describe("Custom Request Headers page", () => {
  const HTML = fs.readFileSync(path.join(PAGE_DIR, "index.html"), "utf8");
  const SCRIPT = fs.readFileSync(path.join(PAGE_DIR, "index.js"), "utf8");

  async function loadPage({ saved = [], save, get } = {}) {
    const dom = new JSDOM(HTML, { runScripts: "outside-only" });
    const calls = { saved: [], closed: 0 };
    dom.window.omnigentCustomRequestHeaders = {
      get: get ?? (async () => saved),
      save: async (headers) => {
        // Copied out of the page's realm so deepEqual compares plain arrays.
        calls.saved.push(JSON.parse(JSON.stringify(headers)));
        return save ? save(headers) : { ok: true, headers };
      },
      close: () => {
        calls.closed += 1;
      },
    };
    dom.window.eval(SCRIPT);
    await settle();
    const { document } = dom.window;
    const byId = (id) => document.getElementById(id);
    const rows = () =>
      [...byId("rows").children].map((row) => ({
        name: row.querySelector(".name"),
        value: row.querySelector(".value"),
        remove: row.querySelector(".remove"),
      }));
    const submit = async () => {
      byId("form").dispatchEvent(
        new dom.window.Event("submit", { cancelable: true, bubbles: true }),
      );
      await settle();
    };
    return { dom, document, calls, byId, rows, submit };
  }

  function settle() {
    return new Promise((resolve) => {
      setImmediate(resolve);
    });
  }

  it("shows the saved headers", async () => {
    const page = await loadPage({ saved: [{ name: "X-Route-Selector", value: "instance-7" }] });
    const [row] = page.rows();
    assert.equal(row.name.value, "X-Route-Selector");
    assert.equal(row.value.value, "instance-7");
    assert.equal(page.byId("empty").hidden, true);
    assert.equal(page.byId("save").disabled, false);
  });

  it("says so when nothing is set", async () => {
    const page = await loadPage();
    assert.equal(page.rows().length, 0);
    assert.equal(page.byId("empty").hidden, false);
  });

  it("adds a row, saves the typed headers and closes", async () => {
    const page = await loadPage();
    page.byId("add").click();
    const [row] = page.rows();
    assert.equal(page.document.activeElement, row.name);
    row.name.value = "X-Route-Selector";
    row.value.value = "instance-7";

    await page.submit();

    assert.deepEqual(page.calls.saved, [[{ name: "X-Route-Selector", value: "instance-7" }]]);
    assert.equal(page.calls.closed, 1);
  });

  it("saves an empty list after the last header is removed", async () => {
    const page = await loadPage({ saved: [{ name: "X-A", value: "1" }] });
    page.rows()[0].remove.click();
    assert.equal(page.byId("empty").hidden, false);

    await page.submit();

    assert.deepEqual(page.calls.saved, [[]]);
    assert.equal(page.calls.closed, 1);
  });

  it("shows why a save was refused and stays open for a fix", async () => {
    const page = await loadPage({
      saved: [{ name: "Cookie", value: "a=b" }],
      save: () => ({ ok: false, error: "The Cookie header can't be set here." }),
    });

    await page.submit();

    assert.equal(page.byId("error").textContent, "The Cookie header can't be set here.");
    assert.equal(page.calls.closed, 0);
    assert.equal(page.byId("save").disabled, false);
  });

  it("stays open for a retry when the save itself fails", async () => {
    const page = await loadPage({
      saved: [{ name: "X-A", value: "1" }],
      save: () => {
        throw new Error("settings.json is unreadable");
      },
    });

    await page.submit();

    assert.equal(page.byId("error").textContent, "Unable to save the headers.");
    assert.equal(page.calls.closed, 0);
    assert.equal(page.byId("save").disabled, false);
  });

  it("keeps Save disabled when the saved headers can't be loaded", async () => {
    const page = await loadPage({
      get: async () => {
        throw new Error("denied");
      },
    });
    assert.equal(page.byId("error").textContent, "Unable to load the saved headers.");
    assert.equal(page.byId("save").disabled, true);
  });

  it("closes without saving on Cancel and on Escape", async () => {
    const page = await loadPage({ saved: [{ name: "X-A", value: "1" }] });
    page.byId("cancel").click();
    page.document.dispatchEvent(
      new page.dom.window.KeyboardEvent("keydown", { key: "Escape", cancelable: true }),
    );
    assert.equal(page.calls.closed, 2);
    assert.deepEqual(page.calls.saved, []);
  });
});
