"use strict";

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const vm = require("node:vm");
const {
  createArcaConnectFlow,
  CONTENT_WIDTH,
  CONFIRM_CHANNEL,
  RESIZE_CHANNEL,
  POPUP_WIDTH,
  POPUP_SHADOW_INSET,
  SUCCESS_CONTENT_HEIGHT,
  MIN_CONTENT_HEIGHT,
  RUNNING_CONTENT_HEIGHT,
  MAX_CONTENT_HEIGHT,
} = require("../src/arca_connect_window");
const fs = require("node:fs");
const path = require("node:path");
const { JSDOM } = require("jsdom");

/** Load the console page with a fake bridge; jsdom has no layout, so scrollHeight is stubbed. */
function renderConsole(t, { scrollHeight }) {
  const dom = new JSDOM(
    fs.readFileSync(path.join(__dirname, "../arca-connect/index.html"), "utf8"),
    {
      runScripts: "outside-only",
    },
  );
  t.after(() => dom.window.close());
  const page = {
    document: dom.window.document,
    events: {},
    sizes: [],
    confirmations: 0,
    cancellations: 0,
  };
  // Electron supplies this bridge; no remote process is launched by a renderer test.
  dom.window.arcaConnect = {
    confirm() {
      page.confirmations += 1;
    },
    cancel() {
      page.cancellations += 1;
    },
    resizeToContent: (size) => page.sizes.push(size),
  };
  page.terminalSelection = "";
  dom.window.Terminal = class Terminal {
    constructor() {
      page.terminal = this;
    }
    attachCustomKeyEventHandler(handler) {
      this.keyHandler = handler;
    }
    hasSelection() {
      return page.terminalSelection !== "";
    }
    loadAddon() {}
    open() {}
    write() {}
  };
  dom.window.ResizeObserver = class ResizeObserver {
    observe() {}
  };
  dom.window.FitAddon = {
    FitAddon: class FitAddon {
      fit() {}
    },
  };
  for (const event of ["Init", "Started", "Output", "Done"]) {
    dom.window.arcaConnect[`on${event}`] = (listener) => {
      page.events[event] = listener;
    };
  }
  dom.window.requestAnimationFrame = (callback) => {
    callback();
    return 1;
  };
  dom.window.cancelAnimationFrame = () => {};
  Object.defineProperty(page.document.documentElement, "scrollHeight", { value: scrollHeight });
  dom.window.eval(fs.readFileSync(path.join(__dirname, "../arca-connect/console.js"), "utf8"));
  return page;
}

for (const copy of [
  {
    name: "ordinary connection",
    reason: null,
    title: "Connect your Arca instance?",
    intro: "Allow ",
    button: "Connect",
  },
  {
    name: "preview reconnect",
    reason: "preview-reconnect",
    title: "Reconnect Arca for this preview?",
    intro: "To load this preview, allow ",
    button: "Reconnect",
  },
]) {
  it(`renders consent, sign-in, retry, and completion for ${copy.name}`, (t) => {
    const { document, events, sizes } = renderConsole(t, { scrollHeight: 360 });
    const confirm = document.getElementById("confirm");
    const command = document.getElementById("command");
    events.Init({
      serverUrl: "https://account.databricks.com/omnigent?o=123",
      command: "host command",
      reason: copy.reason,
    });
    assert.equal(document.getElementById("title").textContent, copy.title);
    assert.equal(document.getElementById("intro").textContent, copy.intro);
    assert.equal(document.getElementById("title").nextElementSibling.id, "console");
    assert.equal(confirm.textContent, copy.button);
    assert.equal(document.activeElement, confirm);
    document.getElementById("command-toggle").focus();
    document.defaultView.dispatchEvent(new document.defaultView.Event("focus"));
    assert.equal(document.activeElement, confirm);
    assert.equal(sizes.at(-1).height, 360);
    assert.equal(sizes.at(-1).phase, "asking");
    confirm.click();
    events.Started({ login: false, command: "host command" });
    assert.equal(document.querySelector(".connection-band").nextElementSibling.id, "console");
    assert.equal(confirm.disabled, true);
    // The console can go straight from the connect to sign-in.
    events.Started({ login: true, command: "login command" });
    assert.equal(command.textContent, "login command");
    assert.equal(confirm.textContent, "Signing in…");
    assert.equal(confirm.disabled, true);
    events.Started({ login: false, command: "host command" });
    assert.equal(command.textContent, "host command");
    assert.equal(confirm.textContent, "Connecting…");
    events.Done({ ok: true });
    assert.equal(confirm.hidden, true);
    assert.equal(document.getElementById("dismiss-countdown").textContent, "Dismissing in 10s…");
    assert.equal(
      document.getElementById("status").textContent,
      "Your host should appear online shortly.",
    );
  });
}

it("lets copy shortcuts copy a terminal selection instead of sending ^C", (t) => {
  const page = renderConsole(t, { scrollHeight: 360 });
  page.events.Started({ login: false, command: "host command" });
  const passesToTerminal = (event) =>
    page.terminal.keyHandler({ altKey: false, shiftKey: false, ...event });

  assert.equal(passesToTerminal({ ctrlKey: true, key: "c" }), true);
  page.terminalSelection = "Error: OMNIGENT_AUTH_REQUIRED";
  assert.equal(passesToTerminal({ ctrlKey: true, key: "c" }), false);
  assert.equal(passesToTerminal({ metaKey: true, key: "c" }), false);
  assert.equal(passesToTerminal({ ctrlKey: true, key: "C" }), false);
  assert.equal(passesToTerminal({ ctrlKey: true, shiftKey: true, key: "C" }), true);
  assert.equal(passesToTerminal({ ctrlKey: true, altKey: true, key: "c" }), true);
  assert.equal(passesToTerminal({ ctrlKey: true, key: "v" }), true);
  assert.equal(passesToTerminal({ key: "c" }), true);
});

it("keeps the status line selectable although the page disables selection", (t) => {
  const { document } = renderConsole(t, { scrollHeight: 360 });
  const userSelect = (element) => document.defaultView.getComputedStyle(element).userSelect;
  assert.equal(userSelect(document.body), "none");
  assert.equal(userSelect(document.getElementById("status")), "text");
});

it("applies the selected appearance through supported style tokens only", (t) => {
  const { document } = renderConsole(t, { scrollHeight: 360 });
  const { world, flow } = flowHarness();
  void flow.run(null, "https://example.test");
  const entrypoint = path.basename(world.windows[0].options.webPreferences.preload);
  let bridge;
  let receive;
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../src", entrypoint), "utf8"), {
    document,
    CSS: { supports: (_property, value) => !value.includes("invalid") },
    require(name) {
      assert.equal(name, "electron");
      return {
        contextBridge: {
          exposeInMainWorld: (_name, value) => {
            bridge = value;
          },
        },
        ipcRenderer: {
          on: (_channel, callback) => {
            receive = callback;
          },
        },
      };
    },
  });
  bridge.onInit(() => {});
  receive(null, {
    appearance: {
      colorScheme: "dark",
      tokens: {
        "--brand-accent": "#123456",
        "--card-solid": "#181f25",
        "--text-ui": "16px",
        "--text-sm": "15px",
        "--popover": "invalid",
        "--background-image": "url(https://example.test/image.png)",
      },
    },
  });
  const style = document.documentElement.style;
  assert.equal(style.colorScheme, "dark");
  assert.equal(style.getPropertyValue("--brand-accent"), "#123456");
  assert.equal(style.getPropertyValue("--card-solid"), "#181f25");
  assert.equal(style.getPropertyValue("--text-ui"), "16px");
  assert.equal(style.getPropertyValue("--text-sm"), "15px");
  assert.equal(style.getPropertyValue("--popover"), "");
  assert.equal(style.getPropertyValue("--background-image"), "");
});

it("preserves literal arguments and whitespace when coloring command updates", (t) => {
  const { document, events } = renderConsole(t, { scrollHeight: 360 });
  const command = document.getElementById("command");
  const serverUrl = "https://example.test/<b>server</b>";
  const connectCommand =
    "runner connect  --server 'https://example.test/a?x=1&y=2'\t--label 'a quoted value' && { printf '<b>literal</b>' ; }\n";
  events.Init({ serverUrl, command: connectCommand });
  assert.equal(command.textContent, connectCommand);
  const toggle = document.getElementById("command-toggle");
  assert.equal(toggle.getAttribute("aria-expanded"), "false");
  toggle.click();
  assert.equal(toggle.getAttribute("aria-expanded"), "true");
  assert.equal(toggle.getAttribute("aria-label"), "Collapse command");
  assert.equal(document.getElementById("command-row").dataset.expanded, "true");
  assert.equal(command.textContent, connectCommand);
  toggle.click();
  assert.equal(toggle.getAttribute("aria-expanded"), "false");
  assert.equal(toggle.getAttribute("aria-label"), "Expand command");
  assert.equal(document.getElementById("command-row").dataset.expanded, "false");
  assert.equal(document.getElementById("server").textContent, serverUrl);
  assert.equal(document.querySelector("b"), null);
  assert.equal(command.querySelector(".command-name").textContent, "runner");
  assert.deepEqual(
    Array.from(command.querySelectorAll(".command-flag"), (span) => span.textContent),
    ["--server", "--label"],
  );
  assert.equal(
    command.querySelector(".command-url").textContent,
    "'https://example.test/a?x=1&y=2'",
  );
  assert.ok(
    Array.from(command.querySelectorAll(".command-muted")).some(
      (span) => span.textContent === "'<b>literal</b>'",
    ),
  );

  const loginCommand = 'runner login --server "https://example.test/"';
  events.Started({ login: true, command: loginCommand });
  assert.equal(command.textContent, loginCommand);
  assert.equal(command.querySelector(".command-url").textContent, '"https://example.test/"');
  assert.equal(command.querySelector(".command-muted"), null);

  const incompleteCommand = "runner connect --label 'unfinished";
  events.Started({ login: false, command: incompleteCommand });
  assert.equal(command.textContent, incompleteCommand);
});

it("resizes the terminal only while connecting", (t) => {
  const { document, events, sizes } = renderConsole(t, { scrollHeight: 320 });
  Object.defineProperty(document.defaultView.screen, "availHeight", { value: 1000 });
  const handle = document.getElementById("resize-handle");
  const resize = (key) =>
    handle.dispatchEvent(new document.defaultView.KeyboardEvent("keydown", { key }));
  resize("ArrowUp");
  assert.equal(document.body.style.getPropertyValue("--popup-height"), "");
  events.Started({ login: false, command: "runner connect" });
  resize("ArrowUp");
  assert.equal(document.body.style.getPropertyValue("--popup-height"), "352px");
  assert.equal(handle.getAttribute("aria-valuenow"), "352");
  assert.equal(sizes.at(-1).height, 352);
  for (let step = 0; step < 20; step += 1) resize("ArrowUp");
  assert.equal(sizes.at(-1).height, 800);
  assert.equal(sizes.at(-1).interactive, true);
  assert.equal(handle.getAttribute("aria-valuemax"), "800");
  for (let step = 0; step < 20; step += 1) resize("ArrowDown");
  assert.equal(sizes.at(-1).height, 320);
  events.Done({ ok: false, error: "Connection timed out." });
  resize("ArrowUp");
  assert.equal(document.body.style.getPropertyValue("--popup-height"), "320px");
});

it("counts down on success and dismisses the popup after ten seconds", (t) => {
  const page = renderConsole(t, { scrollHeight: 320 });
  const { document, events } = page;
  const window = document.defaultView;
  let elapsed = 0;
  let tick;
  let cleared = false;
  window.Date.now = () => elapsed;
  window.setInterval = (callback) => {
    tick = callback;
    return 1;
  };
  window.clearInterval = () => {
    cleared = true;
  };
  events.Done({ ok: true });
  const countdown = document.getElementById("dismiss-countdown");
  assert.equal(countdown.textContent, "Dismissing in 10s…");
  elapsed = 1000;
  tick();
  assert.equal(countdown.textContent, "Dismissing in 9s…");
  assert.equal(page.cancellations, 0);
  countdown.dispatchEvent(new window.MouseEvent("mouseenter"));
  assert.equal(countdown.textContent, "Dismiss");
  elapsed = 2000;
  tick();
  assert.equal(countdown.textContent, "Dismiss");
  countdown.dispatchEvent(new window.MouseEvent("mouseleave"));
  assert.equal(countdown.textContent, "Dismissing in 8s…");
  elapsed = 10000;
  tick();
  assert.equal(page.cancellations, 1);
  assert.equal(cleared, true);
  events.Done({ ok: true });
  cleared = false;
  countdown.click();
  assert.equal(page.cancellations, 2);
  assert.equal(cleared, true);
});

it("offers retry and cancel after a failure and cancellation while connecting", (t) => {
  const page = renderConsole(t, { scrollHeight: 320 });
  const { document, events } = page;
  const cancel = document.getElementById("cancel");
  const retry = document.getElementById("confirm");
  events.Started({ login: false, command: "runner connect" });
  events.Done({ ok: false, error: "Connection timed out." });
  assert.equal(retry.hidden, false);
  assert.equal(retry.textContent.trim(), "Retry");
  assert.ok(retry.querySelector("svg"));
  assert.equal(cancel.textContent, "Cancel");
  retry.click();
  assert.equal(page.confirmations, 1);
  assert.equal(page.cancellations, 0);
  events.Started({ login: false, command: "runner connect" });
  assert.equal(document.body.dataset.result, undefined);
  assert.equal(cancel.textContent, "Cancel connection");
  cancel.click();
  assert.equal(page.cancellations, 1);
  events.Done({ ok: false, error: "Connection timed out." });
  cancel.click();
  assert.equal(page.cancellations, 2);
  assert.equal(page.confirmations, 1);
});

/** A fake Electron world: BrowserWindow + ipcMain + a controllable connect. */
function flowHarness({ workArea } = {}) {
  const world = {
    windows: [],
    ipc: new EventEmitter(),
    connects: [],
    logins: [],
    contextMenuWindows: [],
  };

  class FakeWindow extends EventEmitter {
    constructor(options) {
      super();
      this.options = options;
      this.webContents = new EventEmitter();
      this.webContents.id = 100 + world.windows.length;
      this.webContents.sent = [];
      this.webContents.send = (channel, payload) => {
        this.webContents.sent.push([channel, payload]);
      };
      this.destroyed = false;
      this.shown = 0;
      this.focused = 0;
      this.contentSize = null;
      world.windows.push(this);
    }
    setContentSize(width, height) {
      this.contentSize = [width, height];
    }
    setBounds(bounds, animate) {
      this.contentSize = [bounds.width, bounds.height];
      this.bounds = bounds;
      this.resizeAnimated = animate;
    }
    setPosition(x, y) {
      this.position = [x, y];
    }
    getContentBounds() {
      return { x: 0, y: 0, width: this.contentSize?.[0], height: this.contentSize?.[1] };
    }
    loadFile() {
      // The page "loads" immediately: fire the init + show hooks.
      this.webContents.emit("did-finish-load");
      this.emit("ready-to-show");
    }
    isDestroyed() {
      return this.destroyed;
    }
    show() {
      this.shown += 1;
    }
    focus() {
      this.focused += 1;
    }
    setTitle(title) {
      this.title = title;
    }
    close() {
      this.destroyed = true;
      this.emit("closed");
    }
  }
  const flow = createArcaConnectFlow({
    BrowserWindow: FakeWindow,
    screen: workArea
      ? {
          getPrimaryDisplay: () => ({ workArea }),
          getDisplayMatching: () => ({ workArea }),
        }
      : undefined,
    ipcMain: {
      on: (channel, fn) => world.ipc.on(channel, fn),
    },
    pagePath: "/bundle/arca-connect/index.html",
    preloadPath: "/bundle/src/arca_connect_preload.js",
    commandLine: (url) => `arca ssh isaac omni host --server ${url} …`,
    loginCommandLine: (url) => `arca ssh isaac omni login ${url}`,
    attachContextMenu: (win) => {
      world.contextMenuWindows.push(win);
      win.webContents.on("context-menu", () => {});
    },
    startLogin: (serverUrl) => {
      const login = {
        serverUrl,
        canceled: false,
        cancel() {
          this.canceled = true;
        },
      };
      login.promise = new Promise((resolve) => {
        login.finish = resolve;
      });
      world.logins.push(login);
      return login;
    },
    startConnect: (serverUrl, onOutput) => {
      const connect = {
        serverUrl,
        onOutput,
        canceled: false,
        cancel() {
          this.canceled = true;
        },
      };
      connect.promise = new Promise((resolve) => {
        connect.finish = resolve;
      });
      world.connects.push(connect);
      return connect;
    },
  });

  /** Emit a preload→main message as if it came from `win`'s webContents. */
  world.sendFrom = (win, channel, payload) =>
    world.ipc.emit(channel, { sender: { id: win.webContents.id } }, payload);
  return { world, flow };
}

describe("arca connect console flow", () => {
  it("centers consent over the parent and removes its scrim when connecting", async () => {
    const { world, flow } = flowHarness();
    const parent = new EventEmitter();
    const removedStyles = [];
    parent.webContents = {
      insertCSS: async () => "consent-scrim",
      removeInsertedCSS: async (key) => removedStyles.push(key),
    };
    let bounds = { x: 140, y: 80, width: 1400, height: 900 };
    parent.getContentBounds = () => bounds;
    void flow.run(parent, "https://example.test");
    const win = world.windows[0];
    world.sendFrom(win, RESIZE_CHANNEL, { height: 540 });
    assert.deepEqual(win.contentSize, [CONTENT_WIDTH, 540]);
    assert.deepEqual(win.position, [560, 260]);
    bounds = { x: 240, y: 120, width: 1200, height: 800 };
    parent.emit("move");
    assert.deepEqual(win.position, [560, 250]);
    world.sendFrom(win, CONFIRM_CHANNEL);
    await Promise.resolve();
    await Promise.resolve();
    assert.deepEqual(removedStyles, ["consent-scrim"]);
    win.close();
    assert.equal(parent.listenerCount("move"), 0);
    assert.equal(parent.listenerCount("resize"), 0);
  });

  it("does not share another workspace's in-flight identity", async () => {
    const { world, flow } = flowHarness();
    const server = "https://account.databricks.com/omnigent?o=123";
    const first = flow.run(null, server);
    const win = world.windows[0];
    world.sendFrom(win, "arca-connect:confirm");
    const second = await flow.run(null, server.replace("123", "456"));
    assert.equal(second.ok, false);
    assert.equal(second.identity, undefined);
    assert.equal(world.windows.length, 1);
    assert.equal(world.connects.length, 1);
    const identity = { serverUrl: server, hostId: "a".repeat(32) };
    world.connects[0].finish({ ok: true, identity });
    assert.deepEqual((await first).identity, identity);
  });

  it("signs in under the Connect consent, then retries the identical target only once", async () => {
    const { world, flow } = flowHarness();
    const url = "https://account.databricks.com/omnigent?o=123";
    const result = flow.run(null, url);
    const win = world.windows[0];
    world.ipc.emit("arca-connect:confirm", { sender: { id: 9999 } });
    assert.equal(world.connects.length, 0);
    world.sendFrom(win, "arca-connect:confirm");
    world.connects[0].finish({ ok: false, authError: true });
    await Promise.resolve();
    assert.equal(world.logins.length, 1);
    assert.equal(world.logins[0].serverUrl, url);
    const started = win.webContents.sent.filter(([channel]) => channel === "arca-connect:started");
    assert.deepEqual(started.at(-1)[1], {
      login: true,
      command: `arca ssh isaac omni login ${url}`,
    });
    assert.equal(
      win.webContents.sent.some(([channel]) => channel === "arca-connect:done"),
      false,
    );
    world.sendFrom(win, "arca-connect:confirm");
    assert.equal(world.logins.length, 1);
    world.logins[0].finish({ ok: true });
    await Promise.resolve();
    assert.equal(world.connects[1].serverUrl, url);
    world.connects[1].finish({ ok: false, authError: true, error: "still rejected" });
    await Promise.resolve();
    win.close();
    assert.equal((await result).error, "still rejected");
    assert.equal(world.logins.length, 1);
  });

  it("shows a failed sign-in and doesn't retry the host", async () => {
    const { world, flow } = flowHarness();
    const result = flow.run(null, "https://account.databricks.com/omnigent?o=123");
    const win = world.windows[0];
    world.sendFrom(win, "arca-connect:confirm");
    world.connects[0].finish({ ok: false, authError: true });
    await Promise.resolve();
    world.logins[0].finish({ ok: false, authError: true, error: "sign-in timed out" });
    await Promise.resolve();
    win.close();
    assert.equal((await result).error, "sign-in timed out");
    assert.equal(world.connects.length, 1);
    const done = win.webContents.sent.filter(([channel]) => channel === "arca-connect:done");
    assert.deepEqual(done.at(-1)[1], { ok: false, error: "sign-in timed out" });
  });

  it("cancels remote login without starting a host after a late successful exit", async () => {
    const { world, flow } = flowHarness();
    const result = flow.run(null, "https://account.databricks.com/omnigent?o=123");
    const win = world.windows[0];
    world.sendFrom(win, "arca-connect:confirm");
    world.connects[0].finish({ ok: false, authError: true });
    await Promise.resolve();
    win.close();
    assert.equal(world.logins[0].canceled, true);
    world.logins[0].finish({ ok: true });
    assert.equal((await result).canceled, true);
    assert.equal(world.connects.length, 1);
  });
  it("shows the command, runs only after confirm, streams output, resolves the result", async () => {
    const { world, flow } = flowHarness();
    const resultPromise = flow.run(null, "https://srv.example.com");
    const win = world.windows[0];

    const init = win.webContents.sent.find(([c]) => c === "arca-connect:init");
    assert.equal(init[1].command, "arca ssh isaac omni host --server https://srv.example.com …");
    assert.equal(init[1].reason, null);
    assert.equal(world.connects.length, 0); // nothing ran yet — consent first

    world.sendFrom(win, "arca-connect:confirm");
    assert.equal(world.connects.length, 1);
    world.sendFrom(win, "arca-connect:resize", { height: 420, phase: "running" });
    assert.deepEqual(win.contentSize, [
      POPUP_WIDTH + POPUP_SHADOW_INSET * 2,
      420 + POPUP_SHADOW_INSET * 2,
    ]);
    world.connects[0].onOutput("booting…\n");
    assert.ok(
      win.webContents.sent.some(([c, p]) => c === "arca-connect:output" && p === "booting…\n"),
    );

    world.connects[0].finish({ ok: true });
    assert.deepEqual(await resultPromise, { ok: true, shownInConsole: true });
    const done = win.webContents.sent.find(([c]) => c === "arca-connect:done");
    assert.deepEqual(done[1], { ok: true, error: null });
    world.sendFrom(win, RESIZE_CHANNEL, { height: SUCCESS_CONTENT_HEIGHT });
    assert.deepEqual(win.contentSize, [
      POPUP_WIDTH + POPUP_SHADOW_INSET * 2,
      SUCCESS_CONTENT_HEIGHT + POPUP_SHADOW_INSET * 2,
    ]);
    assert.equal(win.destroyed, false); // stays open so the output is readable
  });

  it("gives each console window the shell's context menu", () => {
    const { world, flow } = flowHarness();
    void flow.run(null, "https://srv.example.com");
    world.windows[0].close();
    void flow.run(null, "https://srv.example.com");
    assert.deepEqual(world.contextMenuWindows, world.windows);
    assert.equal(world.windows.length, 2);
  });

  it("labels preview recovery as a reconnect before asking consent", () => {
    const { world, flow } = flowHarness();
    void flow.run(null, "https://srv.example.com", { reason: "preview-reconnect" });
    const win = world.windows[0];
    const init = win.webContents.sent.find(([channel]) => channel === "arca-connect:init");
    assert.equal(win.options.title, "Reconnect Arca");
    assert.equal(init[1].reason, "preview-reconnect");
    assert.equal(world.connects.length, 0);
  });

  it("updates consent copy when a preview reattaches before confirmation", () => {
    const { world, flow } = flowHarness();
    void flow.run(null, "https://srv.example.com");
    const win = world.windows[0];
    void flow.run(null, "https://srv.example.com", { reason: "preview-reconnect" });
    const init = win.webContents.sent.filter(([channel]) => channel === "arca-connect:init").at(-1);
    assert.equal(win.title, "Reconnect Arca");
    assert.equal(init[1].reason, "preview-reconnect");
    assert.equal(world.windows.length, 1);
  });

  it("uses content bounds and honors only its renderer's measured height", () => {
    const { world, flow } = flowHarness({
      workArea: { x: 0, y: 0, width: 1440, height: 1000 },
    });
    void flow.run(null, "https://srv.example.com/a/very/long/path");
    const win = world.windows[0];
    assert.equal(win.options.useContentSize, true);
    assert.equal(win.options.height, MIN_CONTENT_HEIGHT);
    assert.equal(win.options.resizable, false);

    world.sendFrom(win, "arca-connect:resize", { height: 100, phase: "running" });
    assert.deepEqual(win.contentSize, [CONTENT_WIDTH, MIN_CONTENT_HEIGHT]);
    world.sendFrom(win, RESIZE_CHANNEL, { height: 5000 });
    assert.deepEqual(win.contentSize, [CONTENT_WIDTH, MAX_CONTENT_HEIGHT]);
    world.sendFrom(win, "arca-connect:confirm");
    world.sendFrom(win, RESIZE_CHANNEL, { height: 100 });
    assert.deepEqual(win.contentSize, [
      POPUP_WIDTH + POPUP_SHADOW_INSET * 2,
      RUNNING_CONTENT_HEIGHT + POPUP_SHADOW_INSET * 2,
    ]);
    world.sendFrom(win, "arca-connect:resize", { height: 412, phase: "asking" });
    assert.deepEqual(win.contentSize, [
      POPUP_WIDTH + POPUP_SHADOW_INSET * 2,
      412 + POPUP_SHADOW_INSET * 2,
    ]);
    world.sendFrom(win, RESIZE_CHANNEL, { height: 5000, phase: "asking", interactive: true });
    assert.deepEqual(win.contentSize, [
      POPUP_WIDTH + POPUP_SHADOW_INSET * 2,
      800 + POPUP_SHADOW_INSET * 2,
    ]);
    assert.equal(win.resizeAnimated, false);
    assert.equal(win.bounds.y + win.bounds.height - POPUP_SHADOW_INSET, 984);
    world.ipc.emit("arca-connect:resize", { sender: { id: 9999 } }, { height: 333 });
    assert.deepEqual(win.contentSize, [
      POPUP_WIDTH + POPUP_SHADOW_INSET * 2,
      800 + POPUP_SHADOW_INSET * 2,
    ]);
  });

  it("Close still works after the run finished (routing outlives the result)", async () => {
    const { world, flow } = flowHarness();
    const resultPromise = flow.run(null, "https://srv.example.com");
    const win = world.windows[0];
    world.sendFrom(win, "arca-connect:confirm");
    world.connects[0].finish({ ok: true });
    await resultPromise; // the run settled — the console is now just a report

    world.sendFrom(win, "arca-connect:cancel"); // the "Close" button
    assert.equal(win.destroyed, true);
  });

  it("ignores confirm from a foreign webContents (a server page can't consent)", () => {
    const { world, flow } = flowHarness();
    void flow.run(null, "https://srv.example.com");
    world.ipc.emit("arca-connect:confirm", { sender: { id: 9999 } });
    assert.equal(world.connects.length, 0);
  });

  it("resolves a silent cancel when closed before confirming", async () => {
    const { world, flow } = flowHarness();
    const resultPromise = flow.run(null, "https://srv.example.com");
    world.sendFrom(world.windows[0], "arca-connect:cancel");
    const result = await resultPromise;
    assert.equal(result.ok, false);
    // Declining is a deliberate choice, not a failure — flagged so the
    // picker doesn't render an error for it.
    assert.equal(result.canceled, true);
    assert.match(result.error, /wasn't approved/);
  });

  it("flags a failed run as already shown in the console", async () => {
    const { world, flow } = flowHarness();
    const resultPromise = flow.run(null, "https://srv.example.com");
    world.sendFrom(world.windows[0], "arca-connect:confirm");
    world.connects[0].finish({ ok: false, error: "Couldn't reach the Arca instance." });
    await Promise.resolve();
    world.windows[0].close();
    const result = await resultPromise;
    assert.equal(result.ok, false);
    assert.equal(result.shownInConsole, true);
  });

  it("retries a failed connection in the same console and shares its final outcome", async () => {
    const { world, flow } = flowHarness();
    const serverUrl = "https://example.test";
    const result = flow.run(null, serverUrl);
    const win = world.windows[0];
    world.sendFrom(win, CONFIRM_CHANNEL);
    world.connects[0].finish({ ok: false, error: "Connection timed out." });
    await Promise.resolve();
    const reattached = flow.run(null, serverUrl);
    world.ipc.emit(CONFIRM_CHANNEL, { sender: { id: 9999 } });
    assert.equal(world.connects.length, 1);
    world.sendFrom(win, CONFIRM_CHANNEL);
    world.sendFrom(win, CONFIRM_CHANNEL);
    assert.equal(world.connects.length, 2);
    assert.equal(world.windows.length, 1);
    assert.equal(world.connects[1].serverUrl, serverUrl);
    assert.deepEqual(win.webContents.sent.at(-1)[1], {
      login: false,
      command: world.windows[0].webContents.sent[0][1].command,
    });
    win.close();
    assert.equal(world.connects[1].canceled, true);
    world.connects[1].finish({ ok: true });
    assert.equal((await result).canceled, true);
    assert.equal((await reattached).canceled, true);
  });

  it("kills the command when the console is closed mid-run", async () => {
    const { world, flow } = flowHarness();
    const resultPromise = flow.run(null, "https://srv.example.com");
    const win = world.windows[0];
    world.sendFrom(win, "arca-connect:confirm");
    win.close();
    assert.equal(world.connects[0].canceled, true);
    const result = await resultPromise;
    assert.equal(result.canceled, true);
  });

  it("re-attaches to an in-flight console instead of refusing", async () => {
    const { world, flow } = flowHarness();
    const first = flow.run(null, "https://srv.example.com");
    const win = world.windows[0];
    world.sendFrom(win, "arca-connect:confirm");

    // A refreshed SPA clicks again: same console focused, same outcome shared.
    const second = flow.run(null, "https://srv.example.com");
    assert.equal(world.windows.length, 1);
    assert.equal(win.focused, 1);

    world.connects[0].finish({ ok: true });
    assert.deepEqual(await first, { ok: true, shownInConsole: true });
    assert.deepEqual(await second, { ok: true, shownInConsole: true });

    // After settling, a new run opens a fresh console.
    void flow.run(null, "https://srv.example.com");
    assert.equal(world.windows.length, 2);
  });
});
