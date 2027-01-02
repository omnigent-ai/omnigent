const { describe, it } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { PENDING_CHANNEL } = require("../src/browserSecurityKeyNotice");

const PRELOAD = fs.readFileSync(path.join(__dirname, "../src/preload.js"), "utf8");

function loadPreload({ platform = "linux", fullScreen = false } = {}) {
  const exposed = new Map();
  // Each channel's listeners, as ipcRenderer keeps them: several can share a channel.
  const listeners = new Map();
  const windowListeners = new Map();
  const invokes = [];
  const sends = [];
  const attributes = new Set();
  const mainWorldScripts = [];
  let updateStatus = { state: "idle" };
  const ipcRenderer = {
    invoke: async (channel, args, ...rest) => {
      invokes.push({ channel, args, ...(rest.some((arg) => arg !== undefined) ? { rest } : {}) });
      if (channel === "omnigent:get-update-status") return updateStatus;
      if (channel === "omnigent:is-full-screen") return fullScreen;
      return null;
    },
    send: (channel, args) => sends.push({ channel, args }),
    on: (channel, listener) => {
      if (!listeners.has(channel)) listeners.set(channel, new Set());
      listeners.get(channel).add(listener);
    },
    removeListener: (channel, listener) => listeners.get(channel)?.delete(listener),
  };
  vm.runInNewContext(PRELOAD, {
    console,
    File,
    process: { platform },
    document: {
      documentElement: {
        style: { setProperty: () => {} },
        toggleAttribute: (name, force) => {
          if (force) attributes.add(name);
          else attributes.delete(name);
        },
      },
    },
    window: {
      addEventListener: (name, listener) => windowListeners.set(name, listener),
    },
    require: (specifier) => {
      assert.equal(specifier, "electron");
      return {
        contextBridge: {
          exposeInMainWorld: (name, value) => exposed.set(name, value),
          executeInMainWorld: (script) => mainWorldScripts.push(script),
        },
        ipcRenderer,
        webFrame: { getZoomFactor: () => 1 },
        webUtils: { getPathForFile: (file) => file.path },
      };
    },
  });
  return {
    desktop: exposed.get("omnigentDesktop"),
    setStatus: (status) => {
      updateStatus = status;
    },
    emit: (channel, payload) => {
      for (const listener of listeners.get(channel) ?? []) listener({}, payload);
    },
    emitWindow: (name) => windowListeners.get(name)?.(),
    hasAttribute: (name) => attributes.has(name),
    hasListener: (channel) => (listeners.get(channel)?.size ?? 0) > 0,
    invokes,
    mainWorldScripts,
    sends,
  };
}

describe("security-key request observer", () => {
  it("installs the Browser pane's WebAuthn observer except on Windows", () => {
    let paneObserver;
    vm.runInNewContext(
      fs.readFileSync(path.join(__dirname, "../src/browser_view_preload.js"), "utf8"),
      {
        require: () => ({
          contextBridge: { executeInMainWorld: ({ func }) => (paneObserver = func) },
          ipcRenderer: {},
        }),
      },
    );
    for (const platform of ["linux", "darwin"]) {
      const h = loadPreload({ platform });
      assert.equal(h.mainWorldScripts.length, 1);
      const [{ func, args }] = h.mainWorldScripts;
      assert.equal(String(func), String(paneObserver));
      args[0](true);
      assert.deepEqual(h.sends.at(-1), { channel: PENDING_CHANNEL, args: true });
      args[0](false);
      assert.deepEqual(h.sends.at(-1), { channel: PENDING_CHANNEL, args: false });
    }
    assert.deepEqual(loadPreload({ platform: "win32" }).mainWorldScripts, []);
  });
});

describe("floating panel launch notes", () => {
  const NOTE = "omnigent:floating-composer:launch-note";
  const NOTES = "omnigent:floating-composer:launch-notes";
  const WITHDRAW = "omnigent:floating-composer:launch-note-withdraw";
  const SETTLE = "omnigent:floating-composer:launch-note-settle";
  const takerSignals = (h) =>
    h.sends.filter((send) => send.channel === NOTES).map((send) => send.args);
  const show = {
    kind: "show",
    note: { sessionId: "conv_1", stableId: "a".repeat(32), text: "x", files: [] },
  };

  it("tells the shell when the first subscriber comes and the last one goes, once each", () => {
    const h = loadPreload();
    const first = h.desktop.floatingComposer.onLaunchNote(() => {});
    const second = h.desktop.floatingComposer.onLaunchNote(() => {});
    assert.deepEqual(takerSignals(h), [true]);
    first();
    first();
    assert.deepEqual(takerSignals(h), [true], "a second unsubscribe changes nothing");
    assert.equal(h.hasListener(NOTE), true, "the second subscriber still hears notes");
    second();
    second();
    assert.deepEqual(takerSignals(h), [true, false]);
    assert.equal(h.hasListener(NOTE), false);
  });

  it("hands each event to every live subscriber, and none to one that has left", () => {
    const h = loadPreload();
    const heard = [];
    const stopFirst = h.desktop.floatingComposer.onLaunchNote((event) =>
      heard.push(["first", event]),
    );
    h.desktop.floatingComposer.onLaunchNote((event) => heard.push(["second", event]));
    h.emit(NOTE, show);
    stopFirst();
    const withdrawn = { kind: "withdraw", sessionId: "conv_1", stableId: "a".repeat(32) };
    h.emit(NOTE, withdrawn);
    assert.deepEqual(heard, [
      ["first", show],
      ["second", show],
      ["second", withdrawn],
    ]);
  });

  it("subscribes nothing without a callback, and tells the shell nothing", () => {
    const h = loadPreload();
    const stop = h.desktop.floatingComposer.onLaunchNote(undefined);
    stop();
    assert.deepEqual(takerSignals(h), []);
  });

  it("opens a main window with the route and note, never a message", () => {
    const h = loadPreload();
    const note = { sessionId: "conv_1", stableId: "a".repeat(32), text: "Hi", files: [] };
    h.desktop.floatingComposer.openInMainWindow("/c/conv_1", { text: "old" }, note);
    h.desktop.floatingComposer.openInMainWindow("/c/conv_1");
    const opens = h.invokes.filter(
      (invoke) => invoke.channel === "omnigent:floating-composer:open-in-main-window",
    );
    assert.deepEqual(
      opens.map(({ args, rest }) => [args, ...(rest ?? [])]),
      [
        ["/c/conv_1", null, note],
        ["/c/conv_1", null, null],
      ],
    );
  });

  it("sends the shell a launch's withdrawal with its session and note", () => {
    const h = loadPreload();
    h.desktop.floatingComposer.withdrawLaunchNote("conv_1", "a".repeat(32));
    assert.deepEqual(
      h.sends.filter((send) => send.channel === WITHDRAW).map((send) => ({ ...send.args })),
      [{ sessionId: "conv_1", stableId: "a".repeat(32) }],
    );
  });

  it("sends the shell a launch's settlement, which carries no message", () => {
    const h = loadPreload();
    h.desktop.floatingComposer.settleLaunchNote("conv_1", "a".repeat(32));
    assert.deepEqual(
      h.sends.filter((send) => send.channel === SETTLE).map((send) => ({ ...send.args })),
      [{ sessionId: "conv_1", stableId: "a".repeat(32) }],
    );
  });
});

describe("macOS fullscreen titlebar bridge", () => {
  it("tracks native fullscreen state on initial load and shell events", async () => {
    const h = loadPreload({ platform: "darwin", fullScreen: true });
    h.emitWindow("DOMContentLoaded");
    await Promise.resolve();
    assert.equal(h.hasAttribute("data-electron-full-screen"), true);

    h.emit("omnigent:full-screen-changed", false);
    assert.equal(h.hasAttribute("data-electron-full-screen"), false);
  });
});

describe("local folder bridge", () => {
  it("forwards the folder chooser and resolves dropped file paths", async () => {
    const h = loadPreload();
    await h.desktop.chooseDirectory("/Users/me");
    assert.deepEqual(h.invokes.at(-1), { channel: "omnigent:choose-directory", args: "/Users/me" });
    // main, not the preload, decides whether the page may see the path.
    await h.desktop.getPathForFile({ path: "/Users/me/app" });
    assert.deepEqual(h.invokes.at(-1), {
      channel: "omnigent:dropped-file-path",
      args: "/Users/me/app",
    });
  });
});

describe("terminal local paths bridge", () => {
  /** A dropped File; the fake webUtils reads its `path`, as Electron resolves a real drop's. */
  function droppedFile(name, filePath) {
    const file = new File(["x"], name);
    Object.defineProperty(file, "path", { value: filePath });
    return file;
  }

  it("sends main the paths webUtils resolves for the dropped Files, in order", async () => {
    const h = loadPreload();
    const files = [droppedFile("b", "/Users/example/b"), droppedFile("a", "/Users/example/a")];

    await h.desktop.terminalLocalPaths({ requestId: "drop-1", sessionHostId: "host_1", files });

    // Copies in this realm: the preload builds its values in the harness's context.
    assert.deepEqual(JSON.parse(JSON.stringify(h.invokes.at(-1))), {
      channel: "omnigent:terminal-local-paths",
      args: {
        requestId: "drop-1",
        sessionHostId: "host_1",
        paths: ["/Users/example/b", "/Users/example/a"],
      },
    });
  });

  // A string or a plain object could carry a path the user never dropped.
  it("refuses anything but Files without asking main", async () => {
    const h = loadPreload();
    for (const files of [
      undefined,
      [],
      ["/etc/passwd"],
      [{ path: "/etc/passwd" }],
      [droppedFile("a", "/Users/example/a"), "/etc/passwd"],
    ]) {
      // oxlint-disable-next-line no-await-in-loop -- one refusal checked after another.
      const answer = await h.desktop.terminalLocalPaths({
        requestId: "drop-1",
        sessionHostId: "host_1",
        files,
      });
      assert.deepEqual(JSON.parse(JSON.stringify(answer)), {
        ok: false,
        refused: "invalid_request",
      });
    }
    assert.equal(
      h.invokes.filter((invoke) => invoke.channel === "omnigent:terminal-local-paths").length,
      0,
    );
  });

  it("forwards a cancel for the page's own request", () => {
    const h = loadPreload();
    h.desktop.cancelTerminalLocalPaths("drop-1");
    assert.deepEqual(h.sends.at(-1), {
      channel: "omnigent:terminal-local-paths-cancel",
      args: "drop-1",
    });
  });
});

describe("browser action bridge", () => {
  it("forwards typed actions to main", async () => {
    const h = loadPreload();
    const params = { ref: 2, text: "hello" };
    await h.desktop.browserPerformAction("conversation", "type", params);
    const { channel, args } = h.invokes.at(-1);
    assert.equal(channel, "omnigent:browser-perform-action");
    assert.equal(args.conversationId, "conversation");
    assert.equal(args.action, "type");
    assert.deepEqual(args.params, params);
    await h.desktop.browserExecute("conversation", "legacy input");
    assert.equal(h.invokes.at(-1).channel, "omnigent:browser-execute");
    assert.equal(h.invokes.at(-1).args.js, "legacy input");
  });
});

describe("server-page update bridge", () => {
  it("forwards notification preferences and removes its change listener", async () => {
    const h = loadPreload();
    const patch = { mode: "always", soundEnabled: true, soundName: "Ping" };
    await h.desktop.getNotificationSettings();
    await h.desktop.setNotificationSettings(patch);
    await h.desktop.previewNotificationSound("Ping");
    await h.desktop.openNotificationSettings();
    assert.deepEqual(h.invokes, [
      { channel: "omnigent:get-notification-settings", args: undefined },
      { channel: "omnigent:set-notification-settings", args: patch },
      { channel: "omnigent:preview-notification-sound", args: "Ping" },
      { channel: "omnigent:open-notification-settings", args: undefined },
    ]);
    const received = [];
    const unsubscribe = h.desktop.onNotificationModeChanged((mode) => received.push(mode));
    h.emit("omnigent:notification-mode-changed", "always");
    assert.deepEqual(received, ["always"]);
    unsubscribe();
    assert.equal(h.hasListener("omnigent:notification-mode-changed"), false);
  });
  it("hides every shell-owned update prompt state, including download progress", async () => {
    const h = loadPreload();
    async function expectHidden(state, lastError) {
      h.setStatus({ state, lastError });
      const status = await h.desktop.updates.getStatus();
      assert.equal(status.state, "idle");
      assert.equal(status.progress, undefined);
      assert.equal(status.info, undefined);
    }

    await expectHidden("available");
    await expectHidden("downloading");
    await expectHidden("downloaded");
    await expectHidden("error-security", "signature failed");
  });

  it("forwards embedded Browser recent-session input and unsubscribes", () => {
    const h = loadPreload();
    const received = [];
    const unsubscribe = h.desktop.onBrowserRecentSessionInput((input) => received.push(input));

    h.emit("browser-recent-session-input", { type: "keydown", key: "Tab", ctrlKey: true });
    assert.deepEqual(received, [{ type: "keydown", key: "Tab", ctrlKey: true }]);

    unsubscribe();
    assert.equal(h.hasListener("browser-recent-session-input"), false);
  });

  it("lists the app chords a focused page hands over, and forwards them until unsubscribed", async () => {
    const h = loadPreload();
    const chord = { key: "k", metaKey: true, ctrlKey: false, altKey: false, shiftKey: false };
    await h.desktop.browserSetForwardedChords([chord]);
    assert.deepEqual(
      h.invokes
        .filter(({ channel }) => channel === "omnigent:browser-set-forwarded-chords")
        // The preload builds the payload in its own realm; compare its plain values.
        .map(({ args }) => JSON.parse(JSON.stringify(args))),
      [{ chords: [chord] }],
    );

    const received = [];
    const unsubscribe = h.desktop.onBrowserForwardedInput((input) => received.push(input));
    h.emit("browser-forwarded-input", { type: "keydown", key: "k", metaKey: true });
    assert.deepEqual(received, [{ type: "keydown", key: "k", metaKey: true }]);
    unsubscribe();
    assert.equal(h.hasListener("browser-forwarded-input"), false);
  });

  it("asks the main process to cancel a declined recent-session switch", async () => {
    const h = loadPreload();

    await h.desktop.browserCancelRecentSessionSwitch();

    assert.ok(
      h.invokes.some(({ channel }) => channel === "omnigent:browser-cancel-recent-session-switch"),
    );
  });

  it("advertises recent-session switch support to the main process", async () => {
    const h = loadPreload();

    await h.desktop.browserSetRecentSessionSwitchSupported(true);
    await h.desktop.browserSetRecentSessionSwitchSupported(false);

    assert.deepEqual(
      h.invokes
        .filter(({ channel }) => channel === "omnigent:browser-set-recent-session-switch-supported")
        .map(({ args }) => args.supported),
      [true, false],
    );
  });

  it("forwards modifier-clicked link requests and advertises support", async () => {
    const h = loadPreload();
    const received = [];
    const unsubscribe = h.desktop.onBrowserOpenTab((request) => received.push(request));

    h.emit("browser-open-tab", { conversationId: "browser-tab:s:t", url: "https://example.com/" });
    assert.deepEqual(received, [
      { conversationId: "browser-tab:s:t", url: "https://example.com/" },
    ]);
    unsubscribe();
    assert.equal(h.hasListener("browser-open-tab"), false);

    await h.desktop.browserSetOpenTabSupported(true);
    await h.desktop.browserSetOpenTabSupported(false);
    assert.deepEqual(
      h.invokes
        .filter(({ channel }) => channel === "omnigent:browser-set-open-tab-supported")
        .map(({ args }) => args.supported),
      [true, false],
    );
  });
});

describe("desktop command bridge", () => {
  it("forwards menu commands with a validated payload and unsubscribes", () => {
    const h = loadPreload();
    const received = [];
    const unsubscribe = h.desktop.onDesktopCommand((payload) => received.push(payload));

    h.emit("omnigent:desktop-command", {
      command: "close",
      browserViewId: "browser-tab:s:t",
      closingQuits: true,
    });
    h.emit("omnigent:desktop-command", { command: "new-terminal", browserViewId: 7 });
    h.emit("omnigent:desktop-command", {
      command: "quit",
      quitDetail: "The local server will stop.",
    });
    h.emit("omnigent:desktop-command", { command: "quit", quitDetail: 1 });
    h.emit("omnigent:desktop-command", { command: 5 });
    h.emit("omnigent:desktop-command", null);
    assert.deepEqual(JSON.parse(JSON.stringify(received)), [
      {
        command: "close",
        browserViewId: "browser-tab:s:t",
        closingQuits: true,
        quitDetail: null,
      },
      { command: "new-terminal", browserViewId: null, closingQuits: false, quitDetail: null },
      {
        command: "quit",
        browserViewId: null,
        closingQuits: false,
        quitDetail: "The local server will stop.",
      },
      { command: "quit", browserViewId: null, closingQuits: false, quitDetail: null },
    ]);

    unsubscribe();
    assert.equal(h.hasListener("omnigent:desktop-command"), false);
  });

  it("advertises exactly the menu commands main routes to the page", () => {
    const { DESKTOP_COMMANDS } = require("../src/desktopCommands");
    assert.deepEqual([...loadPreload().desktop.desktopCommands], [...DESKTOP_COMMANDS]);
  });

  it("reports command state as plain values and asks main to open a session window, close the window or quit", async () => {
    const h = loadPreload();
    h.desktop.setDesktopCommandState({
      commands: ["close", 3],
      sessionPinned: 1,
      sessionArchived: true,
      pickListFocused: "yes",
    });
    h.desktop.setDesktopCommandState({ commands: ["go-back"], pickListFocused: true });
    h.desktop.setDesktopCommandState(undefined);
    assert.deepEqual(JSON.parse(JSON.stringify(h.sends)), [
      {
        channel: "omnigent:set-desktop-command-state",
        args: {
          commands: ["close", "3"],
          sessionPinned: false,
          sessionArchived: true,
          pickListFocused: false,
        },
      },
      {
        channel: "omnigent:set-desktop-command-state",
        args: {
          commands: ["go-back"],
          sessionPinned: false,
          sessionArchived: false,
          pickListFocused: true,
        },
      },
      {
        channel: "omnigent:set-desktop-command-state",
        args: {
          commands: [],
          sessionPinned: false,
          sessionArchived: false,
          pickListFocused: false,
        },
      },
    ]);

    await h.desktop.closeWindow();
    assert.deepEqual(h.invokes.at(-1), { channel: "omnigent:close-window", args: undefined });

    await h.desktop.openSessionWindow("conv_1");
    assert.deepEqual(h.invokes.at(-1), { channel: "omnigent:open-session-window", args: "conv_1" });

    await h.desktop.confirmQuit({ dontAskAgain: "yes" });
    assert.deepEqual(JSON.parse(JSON.stringify(h.invokes.at(-1))), {
      channel: "omnigent:confirm-quit",
      args: { dontAskAgain: false },
    });
  });
});

describe("browser view bridge", () => {
  it("asks main to focus a re-attached page only when told to", async () => {
    const h = loadPreload();
    await h.desktop.browserSetActive("browser-tab:s:t");
    await h.desktop.browserSetActive("browser-tab:s:t", { focus: true });
    assert.deepEqual(JSON.parse(JSON.stringify(h.invokes.slice(-2))), [
      {
        channel: "omnigent:browser-set-active",
        args: { conversationId: "browser-tab:s:t", focus: false },
      },
      {
        channel: "omnigent:browser-set-active",
        args: { conversationId: "browser-tab:s:t", focus: true },
      },
    ]);
  });

  it("asks main which page has keyboard focus", async () => {
    const h = loadPreload();
    await h.desktop.browserFocusedView();
    assert.equal(h.invokes.at(-1).channel, "omnigent:browser-focused-view");
  });
});

describe("global show shortcut bridge", () => {
  it("reads the saved shortcut and forwards only plain setting values", async () => {
    const h = loadPreload();

    await h.desktop.getGlobalShortcut();
    assert.equal(h.invokes.at(-1).channel, "omnigent:get-global-shortcut");

    await h.desktop.setGlobalShortcut({ enabled: true, accelerator: "Control+Shift+K", extra: 1 });
    assert.deepEqual(JSON.parse(JSON.stringify(h.invokes.at(-1))), {
      channel: "omnigent:set-global-shortcut",
      args: { enabled: true, accelerator: "Control+Shift+K" },
    });
    // Turning off sends no chord, so the shell keeps its saved one.
    await h.desktop.setGlobalShortcut({ enabled: false, extra: 1 });
    assert.deepEqual(JSON.parse(JSON.stringify(h.invokes.at(-1))), {
      channel: "omnigent:set-global-shortcut",
      args: { enabled: false },
    });
    await h.desktop.setGlobalShortcut({ enabled: false, accelerator: "Alt+J" });
    assert.deepEqual(JSON.parse(JSON.stringify(h.invokes.at(-1))).args, {
      enabled: false,
      accelerator: "Alt+J",
    });

    await h.desktop.recordGlobalShortcut();
    assert.equal(h.invokes.at(-1).channel, "omnigent:record-global-shortcut");
    await h.desktop.cancelGlobalShortcutRecording();
    assert.equal(h.invokes.at(-1).channel, "omnigent:cancel-global-shortcut-recording");
  });

  it("lets the floating panel hear that it took the keyboard, until it stops listening", () => {
    const h = loadPreload({ platform: "darwin" });
    const channel = "omnigent:floating-composer:shown";
    assert.equal(typeof h.desktop.floatingComposer.onShown("not a function"), "function");
    assert.equal(h.hasListener(channel), false);
    let heard = 0;
    const unsubscribe = h.desktop.floatingComposer.onShown(() => (heard += 1));
    h.emit(channel);
    assert.equal(heard, 1);
    unsubscribe();
    assert.equal(h.hasListener(channel), false);
  });

  it("forwards the floating panel's ready signal on its own channel", () => {
    const h = loadPreload({ platform: "darwin" });
    h.desktop.floatingComposer.ready();
    assert.equal(h.sends.at(-1).channel, "omnigent:floating-composer:ready");
  });

  it("names the shortcut by id for the shell to check, and drops ids that aren't strings", async () => {
    const h = loadPreload();
    const sent = () => JSON.parse(JSON.stringify(h.invokes.at(-1)));

    await h.desktop.getGlobalShortcut("floatingComposer");
    assert.deepEqual(sent(), { channel: "omnigent:get-global-shortcut", args: "floatingComposer" });
    await h.desktop.setGlobalShortcut({ enabled: false }, "floatingComposer");
    assert.deepEqual(sent(), {
      channel: "omnigent:set-global-shortcut",
      args: { enabled: false },
      rest: ["floatingComposer"],
    });
    await h.desktop.recordGlobalShortcut("floatingComposer");
    assert.deepEqual(sent(), {
      channel: "omnigent:record-global-shortcut",
      args: "floatingComposer",
    });
    await h.desktop.getGlobalShortcut({ id: "floatingComposer" });
    assert.deepEqual(sent(), { channel: "omnigent:get-global-shortcut" });
  });
});

describe("system dictation bridge", () => {
  it("is exposed on macOS only", async () => {
    assert.equal(loadPreload({ platform: "linux" }).desktop.startSystemDictation, undefined);
    assert.equal(loadPreload({ platform: "win32" }).desktop.startSystemDictation, undefined);

    const h = loadPreload({ platform: "darwin" });
    await h.desktop.startSystemDictation();
    assert.deepEqual(h.invokes.at(-1), {
      channel: "omnigent:start-system-dictation",
      args: undefined,
    });
  });
});
