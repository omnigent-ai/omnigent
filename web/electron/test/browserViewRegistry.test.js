// Tests for the per-conversation browser-view registry (src/browserViewRegistry.js),
// run with `node --test` (no extra deps). The registry is a pure factory — all
// Electron deps are injected — so we drive it with stub views + spies.
//
// The load-bearing case is the FIRST-navigate activation signal: on a fresh
// conversation, openOrNavigate creates the view DETACHED (activeConversationId
// is null), so no `browser-host-active-changed` fires. Without the
// `browser-view-created` emit the React pane would never learn a view exists,
// never mount its placeholder, and never call setActive — the pane would stay
// invisible (the bug this test guards against).

const { describe, it, beforeEach, afterEach } = require("node:test");
const assert = require("node:assert/strict");

const { createBrowserViewRegistry, agentPartition } = require("../src/browserViewRegistry");
const { DESKTOP_OPEN_PORTS } = require("../src/desktopOpenServer");
const { createBrowserViewBoundsController } = require("../src/browserViewBounds");

/** Build a registry with spy-backed injected deps. Returns the registry plus
 *  the recorded renderer sends / attach / detach calls for assertions. */
function makeRegistry() {
  const sent = []; // { channel, payload }
  const attached = [];
  const detached = [];
  const visibilityAtAttach = [];
  const visibilityAtDetach = [];
  const visibility = []; // booleans passed to any view's setVisible, in order
  const makeStubView = () => ({
    setBounds() {},
    setVisible(v) {
      visibility.push(v);
    },
    webContents: {
      loadURL() {},
      close() {},
      removeListener() {},
      on() {},
      setWindowOpenHandler() {},
    },
  });
  const registry = createBrowserViewRegistry({
    WebContentsViewCtor: () => makeStubView(),
    createBoundsController: createBrowserViewBoundsController,
    attachToHost: (view) => {
      visibilityAtAttach.push(visibility.at(-1));
      attached.push(view);
    },
    detachFromHost: (view) => {
      visibilityAtDetach.push(visibility.at(-1));
      detached.push(view);
    },
    sendToRenderer: (channel, payload) => sent.push({ channel, payload }),
    getHostZoomFactor: () => 1,
  });
  return { registry, sent, attached, detached, visibility, visibilityAtAttach, visibilityAtDetach };
}

describe("browserViewRegistry — view cap", () => {
  it("opens 20 views per window by default and refuses the 21st until one closes", () => {
    const { registry, sent } = makeRegistry();
    assert.equal(registry.cap, 20);
    const ids = Array.from({ length: 20 }, (_, index) => `browser-tab:conv_1:tab${index}`);
    for (const id of ids) {
      assert.equal(registry.openOrNavigate(id, "https://example.com").ok, true, id);
    }
    assert.equal(registry.size(), 20);

    const refused = registry.openOrNavigate("browser-tab:conv_1:extra", "https://example.com");
    assert.deepEqual(refused, {
      ok: false,
      error: "browser view cap reached — close one",
      cap: 20,
    });
    assert.equal(registry.has("browser-tab:conv_1:extra"), false);
    assert.equal(sent.filter((s) => s.channel === "browser-view-created").length, 20);

    registry.close(ids[0]);
    assert.equal(
      registry.openOrNavigate("browser-tab:conv_1:extra", "https://example.com").ok,
      true,
    );
    assert.equal(registry.size(), 20);
  });
});

describe("browserViewRegistry — first-navigate activation signal", () => {
  let ctx;
  beforeEach(() => {
    ctx = makeRegistry();
  });

  it("keeps the agent view and two user tabs independent through switch and close", () => {
    const ids = ["conv_1", "browser-tab:conv_1:first", "browser-tab:conv_1:second"];
    for (const id of ids) ctx.registry.openOrNavigate(id, "https://example.com");
    const views = ids.map((id) => ctx.registry.get(id).view);
    assert.equal(new Set(views).size, 3);
    ctx.registry.setActive(ids[1]);
    ctx.registry.setActive(ids[2]);
    assert.deepEqual(ctx.detached, [views[1]]);
    ctx.registry.close(ids[1]);
    assert.equal(ctx.registry.get(ids[1]), null);
    assert.equal(ctx.registry.get(ids[0]).view, views[0]);
    assert.equal(ctx.registry.get(ids[2]).view, views[2]);
    assert.equal(ctx.registry.activeConversationId(), ids[2]);
  });

  it("emits browser-view-created on first openOrNavigate for a fresh conversation", () => {
    const r = ctx.registry.openOrNavigate("conv_1", "https://example.com");
    assert.equal(r.ok, true);
    assert.equal(r.created, true);
    const created = ctx.sent.filter((s) => s.channel === "browser-view-created");
    assert.equal(created.length, 1, "exactly one create event");
    assert.deepEqual(created[0].payload, { conversationId: "conv_1" });
  });

  it("creates the view DETACHED when the conversation isn't active (no attach, no host-active event)", () => {
    ctx.registry.openOrNavigate("conv_1", "https://example.com");
    // Fresh conversation → activeConversationId stayed null → never attached.
    assert.equal(ctx.attached.length, 0, "view is created detached");
    assert.equal(ctx.registry.activeConversationId(), null);
    const active = ctx.sent.filter((s) => s.channel === "browser-host-active-changed");
    assert.equal(active.length, 0, "no host-active event on detached create");
  });

  it("does NOT re-emit browser-view-created on a subsequent navigate of the same conversation", () => {
    ctx.registry.openOrNavigate("conv_1", "https://example.com");
    ctx.registry.openOrNavigate("conv_1", "https://example.org");
    const created = ctx.sent.filter((s) => s.channel === "browser-view-created");
    assert.equal(created.length, 1, "create fires once, on first create only");
  });

  it("setActive after create attaches the view and fires host-active-changed", () => {
    ctx.registry.openOrNavigate("conv_1", "https://example.com");
    const r = ctx.registry.setActive("conv_1");
    assert.equal(r.ok, true);
    assert.equal(ctx.attached.length, 1, "setActive attaches the view");
    assert.equal(ctx.registry.activeConversationId(), "conv_1");
    const active = ctx.sent.filter(
      (s) => s.channel === "browser-host-active-changed" && s.payload.conversationId === "conv_1",
    );
    assert.equal(active.length, 1);
  });

  it("hides before removing and restores retained views before attaching", () => {
    for (const target of [null, "browser-tab:conv_1:docs", "missing"]) {
      ctx = makeRegistry();
      ctx.registry.openOrNavigate("conv_1", "https://example.com");
      ctx.registry.openOrNavigate("browser-tab:conv_1:docs", "https://docs.example.com");
      ctx.registry.setActive("conv_1");
      ctx.registry.setActive(target);
      assert.deepEqual(ctx.visibilityAtDetach, [false]);
      ctx.registry.setActive("conv_1");
      assert.ok(ctx.visibilityAtAttach.every((visible) => visible === true));
    }
    ctx.registry.get("conv_1").view.setVisible = () => {
      throw new Error("destroyed");
    };
    const removed = ctx.detached.length;
    ctx.registry.setActive(null);
    assert.equal(ctx.detached.length, removed + 1);
  });

  it("has() reports view existence for the re-mount probe", () => {
    assert.equal(ctx.registry.has("conv_1"), false);
    ctx.registry.openOrNavigate("conv_1", "https://example.com");
    assert.equal(ctx.registry.has("conv_1"), true);
  });

  it("full first-navigate path: create signal → setActive → attached + bounds synced", () => {
    // Mirrors what BrowserPane does: it learns of the view from the create
    // event, mounts the placeholder, then setActive attaches + syncs bounds.
    // (the pane's onBrowserViewCreated listener)
    ctx.sent.length = 0;
    ctx.registry.openOrNavigate("conv_1", "https://example.com");
    const sawCreate = ctx.sent.find((s) => s.channel === "browser-view-created");
    assert.ok(sawCreate, "pane would receive the create event");

    // Pane reacts: setActive(conversationId) then a resize (bounds).
    ctx.registry.setActive("conv_1");
    const entry = ctx.registry.get("conv_1");
    assert.ok(entry, "entry resolvable for resize");
    entry.boundsController.setRendererBounds({
      x: 10,
      y: 20,
      width: 300,
      height: 400,
      devicePixelRatio: 1,
    });
    assert.equal(ctx.attached.length, 1, "view attached to host");
  });

  it("close() detaches any design-mode console listener stored on the entry", () => {
    ctx.registry.openOrNavigate("conv_1", "https://example.com");
    const entry = ctx.registry.get("conv_1");
    // Simulate what browserIpc's enable-design-mode handler does: stash a
    // listener + its webContents on the entry. close() must detach it so a
    // destroyed view leaves no dangling console-message listener.
    let removed = null;
    const handler = () => {};
    entry.designModeListener = handler;
    entry.designModeWebContents = {
      removeListener: (evt, fn) => {
        removed = { evt, fn };
      },
    };
    const r = ctx.registry.close("conv_1");
    assert.equal(r.removed, true);
    assert.deepEqual(removed, { evt: "console-message", fn: handler });
    assert.equal(entry.designModeListener, null);
    assert.equal(entry.designModeWebContents, null);
  });
});

function makeRecentSessionInputRegistry({
  isHostFocused = () => true,
  supportsRecentSessionSwitch = true,
  focusHost = () => {},
} = {}) {
  const listeners = new Map();
  const sent = [];
  const webContents = {
    loadURL() {},
    close() {},
    removeListener() {},
    on(name, listener) {
      listeners.set(name, listener);
    },
    setWindowOpenHandler() {},
  };
  const registry = createBrowserViewRegistry({
    WebContentsViewCtor: () => ({ setBounds() {}, webContents }),
    createBoundsController: createBrowserViewBoundsController,
    attachToHost() {},
    detachFromHost() {},
    sendToRenderer: (channel, payload) => sent.push({ channel, payload }),
    isHostFocused,
    focusHost,
    platform: "darwin",
  });
  registry.openOrNavigate("conv_1", "https://example.com");
  registry.setActive("conv_1");
  registry.setRecentSessionSwitchSupported(supportsRecentSessionSwitch);
  return { registry, listeners, sent };
}

describe("browserViewRegistry — app chords a page hands to the shell", () => {
  const COMMAND_K = { key: "k", metaKey: true, ctrlKey: false, altKey: false, shiftKey: false };

  function press(listeners, input) {
    let prevented = false;
    listeners.get("before-input-event")(
      { preventDefault: () => (prevented = true) },
      { type: "keyDown", ...input },
    );
    return prevented;
  }

  it("takes no key from a page until the renderer lists its chords", () => {
    const { listeners, sent } = makeRecentSessionInputRegistry({
      supportsRecentSessionSwitch: false,
    });
    assert.equal(press(listeners, { key: "k", code: "KeyK", meta: true }), false);
    assert.deepEqual(
      sent.filter((item) => item.channel === "browser-forwarded-input"),
      [],
    );
  });

  it("hands a listed chord to the focused shell, and other keys to the page", () => {
    let focused = 0;
    const { registry, listeners, sent } = makeRecentSessionInputRegistry({
      supportsRecentSessionSwitch: false,
      focusHost: () => (focused += 1),
    });
    assert.deepEqual(registry.setForwardedChords([COMMAND_K]), { ok: true, count: 1 });
    const forwarded = () => sent.filter((item) => item.channel === "browser-forwarded-input");

    assert.equal(press(listeners, { key: "k", code: "KeyK", meta: true }), true);
    assert.equal(focused, 1);
    assert.deepEqual(forwarded()[0].payload, {
      type: "keydown",
      key: "k",
      code: "KeyK",
      ctrlKey: false,
      shiftKey: false,
      altKey: false,
      metaKey: true,
      repeat: false,
    });
    assert.equal(press(listeners, { key: "j", code: "KeyJ", meta: true }), false);
    assert.equal(
      press(listeners, { key: "k", code: "KeyK", meta: true, isComposing: true }),
      false,
    );

    // An empty list, which main sets when the renderer is replaced, hands every key back.
    registry.setForwardedChords([]);
    assert.equal(press(listeners, { key: "k", code: "KeyK", meta: true }), false);
    assert.equal(forwarded().length, 1);
  });

  it("holds the list through a navigation, restoring it only when the old renderer stays", () => {
    const { registry, listeners } = makeRecentSessionInputRegistry({
      supportsRecentSessionSwitch: false,
      focusHost: () => {},
    });
    const commandK = () => press(listeners, { key: "k", code: "KeyK", meta: true });
    registry.setForwardedChords([COMMAND_K]);

    // A navigation superseded by another still restores the first list.
    registry.holdForwardedChords();
    registry.holdForwardedChords();
    assert.equal(commandK(), false);
    registry.releaseForwardedChords(true);
    assert.equal(commandK(), true);
    registry.releaseForwardedChords(true);
    assert.equal(commandK(), true);

    // A new document drops the held list, and a later stop doesn't bring it back.
    registry.holdForwardedChords();
    registry.releaseForwardedChords(false);
    registry.releaseForwardedChords(true);
    assert.equal(commandK(), false);

    // An update during a navigation waits: it applies if the old renderer stays...
    registry.holdForwardedChords();
    assert.deepEqual(registry.setForwardedChords([COMMAND_K]), { ok: true, count: 1 });
    assert.equal(commandK(), false);
    registry.releaseForwardedChords(true);
    assert.equal(commandK(), true);
    registry.holdForwardedChords();
    registry.setForwardedChords([]);
    registry.releaseForwardedChords(true);
    assert.equal(commandK(), false);

    // ...and goes with it when a new document replaces it.
    registry.holdForwardedChords();
    registry.setForwardedChords([COMMAND_K]);
    registry.releaseForwardedChords(false);
    assert.equal(commandK(), false);
    registry.setForwardedChords([COMMAND_K]);
    assert.equal(commandK(), true);
  });
});

describe("browserViewRegistry — recent-session input forwarding", () => {
  it("leaves page shortcuts untouched until the renderer advertises support", () => {
    const { listeners, sent } = makeRecentSessionInputRegistry({
      supportsRecentSessionSwitch: false,
    });
    const forward = listeners.get("before-input-event");
    const prevented = [];
    const event = () => ({ preventDefault: () => prevented.push(true) });

    forward(event(), { type: "keyDown", key: "Tab", code: "Tab", control: true });
    forward(event(), { type: "keyDown", key: "Escape", code: "Escape", control: true });

    assert.equal(prevented.length, 0);
    assert.equal(sent.filter((item) => item.channel === "browser-recent-session-input").length, 0);
  });

  it("forwards Ctrl+Tab, Control release, and Escape from an embedded page", () => {
    const { listeners, sent } = makeRecentSessionInputRegistry();
    const forward = listeners.get("before-input-event");
    const prevented = [];
    const event = () => ({ preventDefault: () => prevented.push(true) });
    forward(event(), { type: "keyDown", key: "Tab", code: "Tab", control: false });
    forward(event(), {
      type: "keyDown",
      key: "Tab",
      code: "Tab",
      control: true,
      shift: true,
    });
    forward(event(), {
      type: "keyDown",
      key: "Escape",
      code: "Escape",
      control: true,
    });
    forward(event(), {
      type: "keyUp",
      key: "Control",
      code: "ControlLeft",
      control: false,
    });
    forward(event(), { type: "keyDown", key: "Tab", code: "Tab", control: true });
    forward(event(), {
      type: "keyUp",
      key: "Control",
      code: "ControlLeft",
      control: false,
    });

    const forwarded = sent.filter((item) => item.channel === "browser-recent-session-input");
    assert.deepEqual(
      forwarded.map((item) => [item.payload.type, item.payload.key, item.payload.shiftKey]),
      [
        ["keydown", "Tab", true],
        ["keydown", "Escape", false],
        ["keydown", "Tab", false],
        ["keyup", "Control", false],
      ],
    );
    assert.equal(prevented.length, 3, "claim Tab and Escape keydowns, not Control release");
  });

  it("clears a pending switch on focus loss without intercepting a later Escape", () => {
    let hostFocused = true;
    const { listeners, sent } = makeRecentSessionInputRegistry({
      isHostFocused: () => hostFocused,
    });
    const forward = listeners.get("before-input-event");
    const blur = listeners.get("blur");
    const prevented = [];
    const event = () => ({ preventDefault: () => prevented.push(true) });

    forward(event(), { type: "keyDown", key: "Tab", code: "Tab", control: true });
    hostFocused = false;
    blur();
    const countAfterBlur = sent.length;
    forward(event(), { type: "keyDown", key: "Escape", code: "Escape", control: false });

    assert.equal(prevented.length, 1, "only Ctrl+Tab is claimed");
    assert.equal(sent.length, countAfterBlur, "ordinary Escape is not forwarded");
    assert.equal(sent.at(-1).payload.key, "Escape", "focus loss cancels the renderer switcher");
  });

  it("leaves later page input alone when the renderer declines the switch", () => {
    const { registry, listeners, sent } = makeRecentSessionInputRegistry();
    const forward = listeners.get("before-input-event");
    const prevented = [];
    const event = () => ({ preventDefault: () => prevented.push(true) });

    forward(event(), { type: "keyDown", key: "Tab", code: "Tab", control: true });
    registry.cancelRecentSessionSwitch();
    const countAfterCancellation = sent.length;
    forward(event(), { type: "keyDown", key: "Escape", code: "Escape", control: false });

    assert.equal(prevented.length, 1, "only Ctrl+Tab is claimed");
    assert.equal(sent.length, countAfterCancellation, "ordinary Escape is not forwarded");
  });

  it("releases a pending switch when renderer support ends", () => {
    const { registry, listeners, sent } = makeRecentSessionInputRegistry();
    const forward = listeners.get("before-input-event");
    const prevented = [];
    const event = () => ({ preventDefault: () => prevented.push(true) });

    forward(event(), { type: "keyDown", key: "Tab", code: "Tab", control: true });
    registry.setRecentSessionSwitchSupported(false);
    const countAfterUnsubscribe = sent.length;
    forward(event(), { type: "keyDown", key: "Escape", code: "Escape", control: false });

    assert.equal(prevented.length, 1, "only Ctrl+Tab is claimed");
    assert.equal(sent.length, countAfterUnsubscribe, "ordinary Escape is not forwarded");
  });
});

// Build a registry whose stub views record every loadURL call, so we can
// assert the agent-navigation allowlist blocks BEFORE loadURL is reached.
function makeLoadTrackingRegistry() {
  const loaded = []; // urls passed to loadURL
  const registry = createBrowserViewRegistry({
    WebContentsViewCtor: () => ({
      setBounds() {},
      webContents: {
        loadURL(u) {
          loaded.push(u);
        },
        close() {},
        removeListener() {},
        on() {},
        setWindowOpenHandler() {},
      },
    }),
    createBoundsController: createBrowserViewBoundsController,
    attachToHost() {},
    detachFromHost() {},
    sendToRenderer() {},
    getHostZoomFactor: () => 1,
  });
  return { registry, loaded };
}

describe("browserViewRegistry — agent-navigation allowlist", () => {
  it("rejects agent navigation to file:// and never calls loadURL", () => {
    const { registry, loaded } = makeLoadTrackingRegistry();
    const r = registry.openOrNavigate("conv_1", "file:///home/user/.ssh/id_rsa", undefined, {
      agent: true,
    });
    assert.equal(r.ok, false);
    assert.match(r.error, /navigation blocked/);
    assert.equal(loaded.length, 0, "loadURL must not run on a rejected agent nav");
  });

  it("rejects agent navigation to the cloud-metadata IP (169.254.169.254)", () => {
    const { registry, loaded } = makeLoadTrackingRegistry();
    const r = registry.openOrNavigate(
      "conv_1",
      "http://169.254.169.254/latest/meta-data/",
      undefined,
      {
        agent: true,
      },
    );
    assert.equal(r.ok, false);
    assert.equal(loaded.length, 0);
  });

  it("rejects agent navigation to localhost", () => {
    const { registry, loaded } = makeLoadTrackingRegistry();
    const r = registry.openOrNavigate("conv_1", "http://localhost:6767/health", undefined, {
      agent: true,
    });
    assert.equal(r.ok, false);
    assert.equal(loaded.length, 0);
  });

  it("allows agent navigation to a normal public https URL (loadURL runs)", () => {
    const { registry, loaded } = makeLoadTrackingRegistry();
    const r = registry.openOrNavigate("conv_1", "https://example.com/", undefined, {
      agent: true,
    });
    assert.equal(r.ok, true);
    assert.deepEqual(loaded, ["https://example.com/"]);
  });

  it("does NOT gate a direct registry call without opts.agent — file:// still loads", () => {
    // Direct registry calls can omit opts.agent; renderer IPC always sets it.
    const { registry, loaded } = makeLoadTrackingRegistry();
    const r = registry.openOrNavigate("conv_1", "file:///tmp/report.html", undefined, {
      force: true,
    });
    assert.equal(r.ok, true);
    assert.deepEqual(loaded, ["file:///tmp/report.html"]);
  });
});

// A stub view that captures the webContents event handlers (will-navigate /
// will-redirect / will-frame-navigate) and the window-open handler, so tests
// can fire a redirect and assert whether it was cancelled (preventDefault).
function makeEventCapturingRegistry(extra = {}) {
  const sent = []; // { channel, payload }
  const loaded = []; // loadURL targets on the created view
  const clipboardWrites = []; // copyTextToClipboard payloads
  const externalOpens = []; // openUrlExternal payloads
  const menus = []; // showContextMenu item lists
  let copyCalls = 0; // webContents.copy() invocations
  let handlers; // { [event]: fn } for the single created view
  let windowOpenHandler;
  let nextWebContentsId = 1;
  const registry = createBrowserViewRegistry({
    WebContentsViewCtor: () => {
      handlers = {};
      return {
        setBounds() {},
        webContents: {
          id: nextWebContentsId++,
          loadURL(url) {
            loaded.push(url);
          },
          close() {},
          copy() {
            copyCalls += 1;
          },
          removeListener() {},
          on(event, fn) {
            handlers[event] = fn;
          },
          setWindowOpenHandler(fn) {
            windowOpenHandler = fn;
          },
        },
      };
    },
    createBoundsController: createBrowserViewBoundsController,
    attachToHost() {},
    detachFromHost() {},
    sendToRenderer: (channel, payload) => sent.push({ channel, payload }),
    getHostZoomFactor: () => 1,
    openUrlExternal: (url) => externalOpens.push(url),
    copyTextToClipboard: (text) => clipboardWrites.push(text),
    showContextMenu: (items) => menus.push(items),
    ...extra,
  });
  return {
    registry,
    sent,
    loaded,
    clipboardWrites,
    externalOpens,
    menus,
    copyCalls: () => copyCalls,
    fire: (event, targetUrl, details = {}) => {
      const ev = {
        ...details,
        url: targetUrl,
        prevented: false,
        preventDefault() {
          this.prevented = true;
        },
      };
      handlers[event](ev, targetUrl);
      return ev;
    },
    fireContextMenu: (params) => handlers["context-menu"]({}, params),
    windowOpen: (url, disposition) => windowOpenHandler({ url, disposition }),
  };
}

describe("browserViewRegistry — redirect/nav guard (SSRF: allowlist on every hop)", () => {
  it("invalidates continuations on page-initiated navigation, but not redirects", () => {
    const { registry, fire, windowOpen, loaded } = makeEventCapturingRegistry();
    registry.openOrNavigate("conv", "https://example.com", undefined, { agent: true });
    const pending = registry.beginAgentNavigation("conv");
    fire("will-redirect", "https://example.com/redirect");
    assert.equal(pending(), true);
    fire("will-navigate", "https://example.com/newer");
    assert.equal(pending(), false);
    assert.equal(registry.beginAgentNavigation("conv", pending.retryToken), null);

    const popupPending = registry.beginAgentNavigation("conv");
    registry.setOpenTabSupported(true);
    windowOpen("https://example.com/background", "background-tab");
    assert.equal(popupPending(), true, "a separate tab does not supersede this view");
    windowOpen("https://example.com/popup", "foreground-tab");
    assert.equal(loaded.at(-1), "https://example.com/popup");
    assert.equal(popupPending(), false);
    assert.equal(registry.beginAgentNavigation("conv", popupPending.retryToken), null);
  });

  it("uses the same live Arca context for initial URL, redirect, frame and popup", () => {
    let eligible = true;
    const context = { serverTarget: "selected-server", sourceHostId: "actual-host" };
    const { registry, fire, windowOpen, loaded } = makeEventCapturingRegistry({
      allowsLocalhost: (ctx) => eligible && ctx === context,
    });
    assert.equal(
      registry.openOrNavigate("arca", "http://localhost:5173", undefined, {
        agent: true,
        agentContext: context,
      }).ok,
      true,
    );
    for (const event of ["will-navigate", "will-redirect", "will-frame-navigate"]) {
      assert.equal(fire(event, "http://127.0.0.1:5173").prevented, false);
      assert.equal(fire(event, "http://169.254.169.254").prevented, true);
      assert.equal(fire(event, "http://192.168.1.1").prevented, true);
    }
    const before = loaded.length;
    windowOpen("http://[::1]:5173");
    assert.equal(loaded.length, before + 1);
    windowOpen("file:///tmp/test");
    windowOpen("http://10.0.0.1");
    assert.equal(loaded.length, before + 1);
    eligible = false;
    assert.equal(fire("will-redirect", "http://localhost:5173").prevented, true);
    windowOpen("http://localhost:5173");
    assert.equal(loaded.length, before + 1);
    assert.equal(
      registry.openOrNavigate("unknown", "http://localhost:5173", undefined, {
        agent: true,
        agentContext: context,
      }).ok,
      false,
    );
    assert.equal(registry.has("unknown"), false);
  });

  it("does not carry a previous Arca context into another navigation or registry", () => {
    const context = {};
    const options = { allowsLocalhost: (ctx) => ctx === context };
    const first = makeEventCapturingRegistry(options);
    const second = makeEventCapturingRegistry();
    assert.equal(
      first.registry.openOrNavigate("same-id", "http://localhost", undefined, {
        agent: true,
        agentContext: context,
      }).ok,
      true,
    );
    assert.equal(
      second.registry.openOrNavigate("same-id", "http://localhost", undefined, {
        agent: true,
        agentContext: context,
      }).ok,
      false,
    );
    first.registry.openOrNavigate("same-id", "https://example.com", undefined, { agent: true });
    assert.equal(first.fire("will-redirect", "http://localhost").prevented, true);
    first.registry.openOrNavigate("same-id", "http://localhost", undefined, { force: true });
    assert.equal(first.fire("will-redirect", "http://10.0.0.1").prevented, false);
  });
  it("blocks a policy-enforced will-redirect to the cloud-metadata IP", () => {
    const { registry, sent, fire } = makeEventCapturingRegistry();
    // A registry call with opts.agent enables policy enforcement.
    registry.openOrNavigate("conv_1", "https://example.com/", undefined, { agent: true });
    // The server 302s to the metadata endpoint — the guard must cancel it.
    const ev = fire("will-redirect", "http://169.254.169.254/latest/meta-data/");
    assert.equal(ev.prevented, true, "will-redirect to metadata must be preventDefault'd");
    const blocked = sent.filter((s) => s.channel === "browser-nav-blocked");
    assert.equal(blocked.length, 1, "a browser-nav-blocked signal is emitted");
    assert.match(blocked[0].payload.error, /navigation blocked/);
  });

  it("blocks a policy-enforced will-navigate to a loopback host", () => {
    const { registry, fire } = makeEventCapturingRegistry();
    registry.openOrNavigate("conv_1", "https://example.com/", undefined, { agent: true });
    const ev = fire("will-navigate", "http://127.0.0.1:8080/");
    assert.equal(ev.prevented, true);
  });

  it("blocks a policy-enforced will-navigate to an RFC-1918 private host", () => {
    const { registry, fire } = makeEventCapturingRegistry();
    registry.openOrNavigate("conv_1", "https://example.com/", undefined, { agent: true });
    const ev = fire("will-navigate", "http://10.1.2.3/admin");
    assert.equal(ev.prevented, true);
  });

  it("allows a policy-enforced redirect between normal public https hosts", () => {
    const { registry, sent, fire } = makeEventCapturingRegistry();
    registry.openOrNavigate("conv_1", "https://example.com/", undefined, { agent: true });
    const ev = fire("will-redirect", "https://cdn.example.net/asset");
    assert.equal(ev.prevented, false, "a normal https→https redirect must not be blocked");
    assert.equal(sent.filter((s) => s.channel === "browser-nav-blocked").length, 0);
  });

  it("does NOT block redirects for a direct registry navigation without opts.agent", () => {
    const { registry, fire } = makeEventCapturingRegistry();
    registry.openOrNavigate("conv_1", "https://intranet.example.com/", undefined, {
      force: true,
    });
    const ev = fire("will-redirect", "http://10.0.0.5/sso/callback");
    assert.equal(
      ev.prevented,
      false,
      "direct registry navigation without opts.agent leaves enforcement off",
    );
  });

  it("a direct registry navigation without opts.agent clears prior enforcement", () => {
    const { registry, fire } = makeEventCapturingRegistry();
    registry.openOrNavigate("conv_1", "https://example.com/", undefined, { agent: true });
    registry.openOrNavigate("conv_1", "https://intranet.example.com/", undefined, {
      force: true,
    });
    const ev = fire("will-redirect", "http://192.168.1.10/");
    assert.equal(ev.prevented, false, "the later direct registry navigation cleared enforcement");
  });
});

// DNS and proxy stubs for the network-layer guard; lookups record their
// partition argument.
function makeNetworkGuardRegistry({ proxy = "DIRECT", ...extra } = {}) {
  const lookups = [];
  const dnsTable = {
    "lvh.me": ["127.0.0.1"],
    "localtest.me": ["127.0.0.1"],
    "127.0.0.1.nip.io": ["127.0.0.1"],
    "169-254-169-254.nip.io": ["169.254.169.254"],
    "rebind.example": ["93.184.215.14"],
    "example.com": ["93.184.215.14"],
    "cdn.example.net": ["93.184.215.15"],
    "proxy.corp": ["10.0.0.2"],
  };
  const ctx = makeEventCapturingRegistry({
    partitionScope: "w-test",
    resolveHost: async (hostname, partition) => {
      lookups.push({ hostname, partition });
      return dnsTable[hostname] ?? [];
    },
    resolveProxy: async () => proxy,
    ...extra,
  });
  const idOf = (viewId) => ctx.registry.get(viewId).view.webContents.id;
  return { ...ctx, lookups, idOf };
}

describe("browserViewRegistry — network-layer agent guard (DNS + connected address)", () => {
  it("scopes loopback document access to the eligible view, including frames", async () => {
    const { registry, idOf, fire } = makeNetworkGuardRegistry({
      allowsLocalhost: (context) => context?.hostIsThisMachine === true,
    });
    registry.openOrNavigate("local", "http://127.0.0.1:5173", undefined, {
      agent: true,
      agentContext: { hostIsThisMachine: true },
    });
    assert.equal(fire("will-redirect", "http://192.168.1.1").prevented, true);
    registry.openOrNavigate("local", "https://example.com", undefined, {
      agent: true,
      agentContext: { hostIsThisMachine: true },
    });
    const frame = {
      webContentsId: idOf("local"),
      url: "http://127.0.0.1:5173",
      resourceType: "subFrame",
      ip: "127.0.0.1",
    };
    assert.equal(await registry.shouldCancelAgentRequest(frame), false);
    assert.equal(await registry.shouldCancelAgentResponse(frame), false);
    assert.equal(fire("will-frame-navigate", frame.url).prevented, false);
    // A pane allowed to load a local server still can't hand a conversation to the main window.
    for (const port of DESKTOP_OPEN_PORTS) {
      for (const route of ["open-conversation", "status"]) {
        const handoff = { ...frame, url: `http://127.0.0.1:${port}/${route}`, resourceType: "xhr" };
        // oxlint-disable-next-line no-await-in-loop -- Sequential by design: one request at a time.
        assert.equal(await registry.shouldCancelAgentRequest(handoff), true, handoff.url);
      }
    }
    registry.openOrNavigate("remote", "https://example.com", undefined, { agent: true });
    assert.equal(
      await registry.shouldCancelAgentRequest({ ...frame, webContentsId: idOf("remote") }),
      true,
    );
  });

  it("allows this-machine loopback subresources and workers while refusing LAN and metadata", async () => {
    const { registry, idOf, lookups } = makeNetworkGuardRegistry({
      allowsLocalhost: (context) => context?.hostIsThisMachine === true,
    });
    registry.openOrNavigate("local", "https://example.com/", undefined, {
      agent: true,
      agentContext: { hostIsThisMachine: true },
    });
    registry.openOrNavigate("remote", "https://example.com/", undefined, { agent: true });
    const partition = agentPartition("w-test", "local");
    await Promise.all(
      ["localhost", "127.0.0.1", "[::1]"].flatMap((host) =>
        ["xhr", "script", "image", "webSocket"].map(async (resourceType) => {
          const url = `${resourceType === "webSocket" ? "ws" : "http"}://${host}:5173/x`;
          const ip = host === "[::1]" ? "::1" : "127.0.0.1";
          const local = { webContentsId: idOf("local"), resourceType, url, ip };
          const label = `${resourceType} ${url}`;
          assert.equal(
            await registry.shouldCancelAgentRequest(local),
            false,
            `${label}: local request`,
          );
          assert.equal(
            await registry.shouldCancelAgentResponse(local),
            false,
            `${label}: local response`,
          );
          const worker = { ...local, webContentsId: undefined };
          assert.equal(
            await registry.shouldCancelAgentRequest(worker, partition),
            false,
            `${label}: worker request`,
          );
          assert.equal(
            await registry.shouldCancelAgentResponse(worker, partition),
            false,
            `${label}: worker response`,
          );
          const remote = { ...local, webContentsId: idOf("remote") };
          assert.equal(
            await registry.shouldCancelAgentRequest(remote),
            true,
            `${label}: remote request`,
          );
          assert.equal(
            await registry.shouldCancelAgentResponse(remote),
            true,
            `${label}: remote response`,
          );
        }),
      ),
    );
    await Promise.all(
      ["192.168.1.1", "169.254.169.254"].map(async (ip) => {
        const request = {
          webContentsId: idOf("local"),
          url: `http://${ip}/x`,
          resourceType: "xhr",
          ip,
        };
        assert.equal(await registry.shouldCancelAgentRequest(request), true);
        assert.equal(await registry.shouldCancelAgentResponse(request), true);
        const worker = { ...request, webContentsId: undefined };
        assert.equal(await registry.shouldCancelAgentRequest(worker, partition), true);
        assert.equal(await registry.shouldCancelAgentResponse(worker, partition), true);
      }),
    );
    assert.deepEqual(lookups, [], "eligible subresources add no DNS lookups");
  });

  it("revokes loopback requests and worker access before the blank page commits", async () => {
    const { registry, idOf } = makeNetworkGuardRegistry({
      allowsLocalhost: (context) => context?.hostIsThisMachine === true,
    });
    const context = { hostIsThisMachine: true };
    registry.openOrNavigate("local", "https://example.com/", undefined, {
      agent: true,
      agentContext: context,
    });
    const entry = registry.get("local");
    let commitBlank;
    entry.view.webContents.loadURL = (url) => {
      assert.equal(url, "about:blank");
      return new Promise((resolve) => {
        commitBlank = resolve;
      });
    };
    const revocation = registry.revokeAgentView("local");
    assert.equal(context.revoked, true);
    assert.equal(entry.agentContext, context, "blank navigation is still pending");
    const partition = agentPartition("w-test", "local");
    try {
      await Promise.all(
        [idOf("local"), undefined].flatMap((webContentsId) =>
          ["xhr", "webSocket"].map(async (resourceType) => {
            const request = {
              webContentsId,
              resourceType,
              url: `${resourceType === "webSocket" ? "ws" : "http"}://127.0.0.1:5173/x`,
            };
            assert.equal(await registry.shouldCancelAgentRequest(request, partition), true);
            const response =
              resourceType === "webSocket"
                ? { ...request, statusCode: 101 }
                : { ...request, ip: "127.0.0.1" };
            assert.equal(await registry.shouldCancelAgentResponse(response, partition), true);
          }),
        ),
      );
      const publicWorker = {
        resourceType: "xhr",
        url: "https://example.com/asset",
        ip: "93.184.215.14",
      };
      assert.equal(await registry.shouldCancelAgentRequest(publicWorker, partition), false);
      assert.equal(await registry.shouldCancelAgentResponse(publicWorker, partition), false);
    } finally {
      commitBlank();
      assert.deepEqual(await revocation, { ok: true });
    }
    assert.equal(entry.agentContext, null);
  });

  it("refuses an agent first hop to a name that resolves to loopback", async () => {
    const { registry, lookups } = makeNetworkGuardRegistry();
    const verdict = await registry.checkAgentNavigation("conv_1", "http://lvh.me:8899/", null);
    assert.equal(verdict.ok, false);
    assert.match(verdict.error, /does not resolve to a public address/);
    assert.deepEqual(lookups, [
      { hostname: "lvh.me", partition: agentPartition("w-test", "conv_1") },
    ]);
    assert.equal(registry.has("conv_1"), false, "the check creates no view");
  });

  it("cancels a policy-enforced redirect or frame request to a loopback alias", async () => {
    const { registry, sent, idOf } = makeNetworkGuardRegistry();
    registry.openOrNavigate("conv_1", "https://example.com/", undefined, { agent: true });
    const webContentsId = idOf("conv_1");
    assert.equal(
      await registry.shouldCancelAgentRequest({ webContentsId, url: "https://example.com/" }),
      false,
    );
    assert.equal(
      await registry.shouldCancelAgentRequest({ webContentsId, url: "https://cdn.example.net/x" }),
      false,
    );
    assert.equal(
      await registry.shouldCancelAgentRequest({ webContentsId, url: "http://lvh.me:8899/" }),
      true,
    );
    const blocked = sent.filter((s) => s.channel === "browser-nav-blocked");
    assert.equal(blocked.length, 1);
    assert.equal(blocked[0].payload.conversationId, "conv_1");
  });

  it("guards all subresource types with DNS and connected-IP rules", async () => {
    const { registry, lookups, idOf } = makeNetworkGuardRegistry();
    const entry = registry.openOrNavigate("conv_1", "https://example.com/", undefined, {
      agent: true,
    }).entry;
    entry.view.webContents.close = () => assert.fail("network enforcement must keep the view");
    const webContentsId = idOf("conv_1");
    const resourceTypes = [
      "xhr",
      "script",
      "image",
      "stylesheet",
      "font",
      "media",
      "ping",
      "other",
    ];
    const request = { webContentsId, url: "https://example.com/x.js", resourceType: "xhr" };
    await Promise.all(
      resourceTypes.map(async (resourceType) => {
        const smoke = { ...request, resourceType };
        assert.equal(await registry.shouldCancelAgentRequest(smoke), false, resourceType);
        assert.equal(
          await registry.shouldCancelAgentResponse({ ...smoke, ip: "127.0.0.1" }),
          true,
          `${resourceType}: private connected IP`,
        );
      }),
    );
    await Promise.all(
      [
        ["http://127.0.0.1:8899/x", true],
        ["http://192.168.1.1/x", true],
        ["http://169.254.169.254/x", true],
        ["ws://localhost/live", true],
        ["https://93.184.215.14/x", false],
      ].map(async ([url, cancel]) => {
        assert.equal(await registry.shouldCancelAgentRequest({ ...request, url }), cancel, url);
      }),
    );
    await Promise.all(
      ["93.184.215.14", "127.0.0.1", "192.168.1.1", "169.254.169.254", undefined].map(
        async (ip) => {
          assert.equal(
            await registry.shouldCancelAgentResponse({ ...request, ip }),
            ip !== "93.184.215.14",
            `connected IP: ${ip}`,
          );
        },
      ),
    );
    assert.deepEqual(
      lookups,
      resourceTypes.map(() => ({
        hostname: "example.com",
        partition: agentPartition("w-test", "conv_1"),
      })),
      "named subresources resolve through their owning partition; IP literals skip DNS",
    );
    assert.equal(registry.get("conv_1"), entry);
  });

  it("attributes worker requests to the strictest partition owner and guards orphaned workers", async () => {
    const context = { sourceHostId: "arca-host" };
    const { registry, lookups } = makeNetworkGuardRegistry({
      allowsLocalhost: (ctx) => ctx === context,
    });
    const partition = agentPartition("w-test", "conv_1");
    const local = {
      webContentsId: 0,
      url: "http://localhost:5173/worker.js",
      resourceType: "script",
      ip: "127.0.0.1",
    };
    const publicRequest = { ...local, url: "https://example.com/worker.js", ip: "93.184.215.14" };
    const open = (id, agentContext) =>
      registry.openOrNavigate(id, "https://example.com/", undefined, { agent: true, agentContext });
    open("conv_1", context);
    assert.equal(await registry.shouldCancelAgentRequest(local, partition), false);
    assert.equal(await registry.shouldCancelAgentResponse(local, partition), false);
    registry.openOrNavigate("browser-tab:conv_1:t1", null);
    assert.equal(
      await registry.shouldCancelAgentRequest(local, partition),
      true,
      "a never-navigated tab is public-only",
    );
    open("browser-tab:conv_1:t1", context);
    assert.equal(
      await registry.shouldCancelAgentRequest(local, partition),
      false,
      "eligible navigation grants worker loopback access",
    );
    open("browser-tab:conv_1:t1", null);
    // Dedicated, shared, and service workers may report zero or no view ID.
    await Promise.all(
      [0, undefined, 999].map(async (webContentsId) => {
        const request = { ...local, webContentsId };
        assert.equal(await registry.shouldCancelAgentRequest(request, partition), true);
        assert.equal(await registry.shouldCancelAgentResponse(request, partition), true);
        assert.deepEqual(
          registry.agentRequestHeaders({ ...request, requestHeaders: {} }, partition),
          { requestHeaders: { "Cache-Control": "no-cache" } },
        );
      }),
    );
    assert.equal(await registry.shouldCancelAgentRequest(publicRequest, partition), false);
    assert.equal(await registry.shouldCancelAgentResponse(publicRequest, partition), false);
    const differentPartition = agentPartition("w-test", "different");
    assert.equal(
      await registry.shouldCancelAgentRequest(local, differentPartition),
      true,
      "another partition cannot borrow loopback access",
    );
    registry.closeAll();
    assert.equal(await registry.shouldCancelAgentRequest(local, partition), true);
    assert.equal(await registry.shouldCancelAgentResponse(local, partition), true);
    assert.equal(await registry.shouldCancelAgentRequest(publicRequest, partition), false);
    assert.equal(await registry.shouldCancelAgentResponse(publicRequest, partition), false);
    assert.deepEqual(lookups, [
      { hostname: "example.com", partition },
      { hostname: "example.com", partition },
    ]);
  });

  it("preflights every method and WebSocket to private-resolving names in the owning partition", async () => {
    const { registry, lookups, idOf } = makeNetworkGuardRegistry();
    registry.openOrNavigate("conv_1", "https://example.com/", undefined, { agent: true });
    const aliases = ["lvh.me", "localtest.me", "127.0.0.1.nip.io", "169-254-169-254.nip.io"];
    const methods = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"];
    const requests = [
      ...methods.map((method) => ({ hostname: "localtest.me", method, resourceType: "xhr" })),
      ...aliases
        .filter((hostname) => hostname !== "localtest.me")
        .map((hostname) => ({
          hostname,
          method: "GET",
          resourceType: "xhr",
        })),
      { hostname: "localtest.me", method: "POST", resourceType: "ping" },
      { hostname: "lvh.me", method: "GET", resourceType: "webSocket" },
    ];
    await Promise.all(
      requests.map(async ({ hostname, method, resourceType }) => {
        const url = `${resourceType === "webSocket" ? "ws" : "http"}://${hostname}/request`;
        assert.equal(
          await registry.shouldCancelAgentRequest({
            webContentsId: idOf("conv_1"),
            url,
            method,
            resourceType,
          }),
          true,
          `${method} ${resourceType} ${hostname}`,
        );
      }),
    );
    assert.deepEqual(
      lookups.map((lookup) => lookup.hostname).sort(),
      requests.map((request) => request.hostname).sort(),
    );
    assert.ok(lookups.every((lookup) => lookup.partition === agentPartition("w-test", "conv_1")));
    assert.equal(
      await registry.shouldCancelAgentRequest({
        webContentsId: idOf("conv_1"),
        url: "https://example.com/post",
        method: "POST",
        resourceType: "xhr",
      }),
      false,
      "public unsafe methods remain available",
    );
    const worker = { url: "http://localtest.me/post", method: "POST", resourceType: "xhr" };
    assert.equal(
      await registry.shouldCancelAgentRequest(worker, agentPartition("w-test", "conv_1")),
      true,
      "worker POST uses its partition resolver",
    );
    assert.deepEqual(lookups.at(-1), {
      hostname: "localtest.me",
      partition: agentPartition("w-test", "conv_1"),
    });
  });

  it("rechecks DNS for WebSocket upgrades without an IP while missing HTTP endpoints fail closed", async () => {
    let addresses = ["93.184.215.14"];
    const resolvedPartitions = [];
    const { registry, idOf } = makeNetworkGuardRegistry({
      resolveHost: async (_hostname, partition) => {
        resolvedPartitions.push(partition);
        return addresses;
      },
    });
    registry.openOrNavigate("conv_1", "https://example.com/", undefined, { agent: true });
    const socket = {
      webContentsId: idOf("conv_1"),
      url: "wss://example.com/live",
      resourceType: "webSocket",
      statusCode: 101,
    };
    assert.equal(
      await registry.shouldCancelAgentRequest(socket),
      false,
      "public WebSocket preflight",
    );
    assert.equal(
      await registry.shouldCancelAgentResponse(socket),
      false,
      "a public upgrade can omit its IP",
    );
    assert.equal(resolvedPartitions.length, 2, "DNS is checked before and after the handshake");
    addresses = ["127.0.0.1"];
    assert.equal(
      await registry.shouldCancelAgentResponse(socket),
      true,
      "rebinding seen by the response resolver is rejected",
    );
    assert.ok(
      resolvedPartitions.every((partition) => partition === agentPartition("w-test", "conv_1")),
    );
    addresses = ["169.254.169.254"];
    assert.equal(
      await registry.shouldCancelAgentResponse({
        ...socket,
        url: "ws://169-254-169-254.nip.io/live",
      }),
      true,
      "a public-only view refuses metadata-resolving WebSocket upgrades",
    );
    addresses = ["192.168.1.1"];
    assert.equal(
      await registry.shouldCancelAgentResponse(socket),
      true,
      "LAN-resolving upgrades are rejected",
    );
    addresses = ["93.184.215.14"];
    assert.equal(
      await registry.shouldCancelAgentResponse({ ...socket, ip: "127.0.0.1" }),
      true,
      "an available private endpoint is still rejected",
    );
    assert.equal(
      await registry.shouldCancelAgentResponse({ ...socket, resourceType: "xhr" }),
      true,
      "HTTP responses still need an IP",
    );
    const beforeLiterals = resolvedPartitions.length;
    await Promise.all(
      ["127.0.0.1", "192.168.1.1", "169.254.169.254"].map(async (host) => {
        assert.equal(
          await registry.shouldCancelAgentResponse({ ...socket, url: `ws://${host}/live` }),
          true,
          `public-only WebSocket literal ${host}`,
        );
      }),
    );
    assert.equal(resolvedPartitions.length, beforeLiterals, "private literals fail before DNS");
    assert.equal(
      await registry.shouldCancelAgentResponse({ ...socket, statusCode: 200 }),
      true,
      "only an actual upgrade uses the DNS fallback",
    );
  });

  it("cancels an agent response whose connected address is internal or missing", async () => {
    const { registry, sent, idOf } = makeNetworkGuardRegistry();
    registry.openOrNavigate("conv_1", "http://rebind.example/", undefined, { agent: true });
    const response = (ip) =>
      registry.shouldCancelAgentResponse({
        webContentsId: idOf("conv_1"),
        url: "http://rebind.example/",
        ip,
      });
    // A DNS answer that changed to loopback after the request check is still
    // refused, as is a response with no connected address to judge.
    const cancels = await Promise.all(["93.184.215.14", "127.0.0.1", undefined].map(response));
    assert.deepEqual(cancels, [false, true, true]);
    assert.equal(sent.filter((s) => s.channel === "browser-nav-blocked").length, 2);
  });

  it("exempts an internal connected address only when it is the configured proxy's IP", async () => {
    const proxyLookups = [];
    const { registry, idOf, lookups } = makeNetworkGuardRegistry({
      resolveProxy: async (url, partition) => {
        proxyLookups.push({ url, partition });
        return "PROXY proxy.corp:3128; DIRECT";
      },
    });
    registry.openOrNavigate("conv_1", "http://rebind.example/", undefined, { agent: true });
    const response = (ip) =>
      registry.shouldCancelAgentResponse({
        webContentsId: idOf("conv_1"),
        url: "http://rebind.example/",
        ip,
      });
    // The endpoint metadata cannot distinguish this direct connection from the configured proxy.
    assert.deepEqual(await Promise.all(["10.0.0.2", "127.0.0.1"].map(response)), [false, true]);
    const partition = agentPartition("w-test", "conv_1");
    const socket = {
      webContentsId: idOf("conv_1"),
      url: "wss://rebind.example/live",
      resourceType: "webSocket",
      statusCode: 101,
      ip: "10.0.0.2",
    };
    assert.equal(await registry.shouldCancelAgentResponse(socket, partition), false);
    assert.equal(
      await registry.shouldCancelAgentResponse({ ...socket, webContentsId: 0 }, partition),
      false,
      "an unattributed worker resolves its proxy in the owning partition",
    );
    assert.deepEqual(proxyLookups, [
      { url: "http://rebind.example/", partition },
      { url: "http://rebind.example/", partition },
      { url: "https://rebind.example/live", partition },
      { url: "https://rebind.example/live", partition },
    ]);
    assert.deepEqual(
      lookups,
      Array.from({ length: 4 }, () => ({ hostname: "proxy.corp", partition })),
    );
  });

  it("accepts a *.localhost response only from loopback on a direct route", async () => {
    const context = { hostIsThisMachine: true };
    const responsesOn = async (route, ips) => {
      const proxyLookups = [];
      const { registry, idOf } = makeNetworkGuardRegistry({
        allowsLocalhost: (ctx) => ctx === context,
        resolveProxy: async (url) => {
          proxyLookups.push(url);
          return route;
        },
      });
      const url = "http://spog.dev.localhost:5173/";
      registry.openOrNavigate("conv_1", url, undefined, { agent: true, agentContext: context });
      const webContentsId = idOf("conv_1");
      const cancels = await Promise.all(
        ips.map((ip) => registry.shouldCancelAgentResponse({ webContentsId, url, ip })),
      );
      return { cancels, proxyLookups };
    };
    const direct = await responsesOn("DIRECT", ["127.0.0.1", "::1", "10.0.0.2", "93.184.215.14"]);
    assert.deepEqual(direct.cancels, [false, false, true, true]);
    // Only loopback responses reach the route check.
    assert.deepEqual(direct.proxyLookups, [
      "http://spog.dev.localhost:5173/",
      "http://spog.dev.localhost:5173/",
    ]);
    // A local proxy answers from loopback but resolves the name on its own network.
    const localProxy = await responsesOn("PROXY 127.0.0.1:3128", ["127.0.0.1"]);
    assert.deepEqual(localProxy.cancels, [true]);
    // A remote proxy's address gets no proxy exemption for *.localhost.
    const remoteProxy = await responsesOn("PROXY proxy.corp:3128; DIRECT", ["10.0.0.2"]);
    assert.deepEqual(remoteProxy.cancels, [true]);
  });

  it("sends *.localhost requests and IP-less upgrades only on a direct route for an eligible view", async () => {
    const context = { hostIsThisMachine: true };
    const verdictsOn = async (resolveProxy, viewId = "local") => {
      const { registry, idOf, lookups } = makeNetworkGuardRegistry({
        allowsLocalhost: (ctx) => ctx === context,
        resolveProxy,
      });
      registry.openOrNavigate("local", "http://spog.dev.localhost:5173/", undefined, {
        agent: true,
        agentContext: context,
      });
      registry.openOrNavigate("remote", "https://example.com/", undefined, { agent: true });
      const webContentsId = idOf(viewId);
      const page = { webContentsId, url: "http://spog.dev.localhost:5173/", resourceType: "xhr" };
      const socket = { webContentsId, url: "ws://spog.dev.localhost:5173/hmr" };
      const worker = { ...page, webContentsId: undefined };
      const verdicts = {
        request: await registry.shouldCancelAgentRequest(page),
        workerRequest: await registry.shouldCancelAgentRequest(
          worker,
          agentPartition("w-test", viewId),
        ),
        socketRequest: await registry.shouldCancelAgentRequest(socket),
        upgrade: await registry.shouldCancelAgentResponse({
          ...socket,
          resourceType: "webSocket",
          statusCode: 101,
        }),
        exactLocalhost: await registry.shouldCancelAgentRequest({
          ...page,
          url: "http://localhost:5173/",
        }),
      };
      assert.deepEqual(lookups, [], "no DNS lookup for *.localhost");
      return verdicts;
    };
    const directLookups = [];
    const direct = async (url) => {
      directLookups.push(url);
      return "DIRECT";
    };
    assert.deepEqual(
      await verdictsOn(direct),
      {
        request: false,
        workerRequest: false,
        socketRequest: false,
        upgrade: false,
        exactLocalhost: false,
      },
      "Chromium connects a direct *.localhost to loopback",
    );
    // WebSockets are looked up by their own scheme, which picks their proxy.
    assert.deepEqual(directLookups, [
      "http://spog.dev.localhost:5173/",
      "http://spog.dev.localhost:5173/",
      "ws://spog.dev.localhost:5173/hmr",
      "ws://spog.dev.localhost:5173/hmr",
    ]);
    // An `https=`-only proxy rule carries WebSockets but not plain HTTP.
    assert.deepEqual(
      await verdictsOn(async (url) =>
        new URL(url).protocol === "ws:" ? "PROXY 127.0.0.1:3128" : "DIRECT",
      ),
      {
        request: false,
        workerRequest: false,
        socketRequest: true,
        upgrade: true,
        exactLocalhost: false,
      },
    );
    assert.deepEqual(
      await verdictsOn(direct, "remote"),
      {
        request: true,
        workerRequest: true,
        socketRequest: true,
        upgrade: true,
        exactLocalhost: true,
      },
      "an ineligible view never opens *.localhost",
    );
    const unsafeRoutes = {
      empty: async () => "",
      "proxy fallback": async () => "DIRECT; PROXY proxy.corp:3128",
      unparsable: async () => "BOGUS",
      "lookup failure": async () => {
        throw new Error("no route");
      },
    };
    const verdicts = await Promise.all(
      Object.entries(unsafeRoutes).map(async ([label, route]) => [label, await verdictsOn(route)]),
    );
    // Exact localhost keeps its existing request-stage behaviour.
    const refused = {
      request: true,
      workerRequest: true,
      socketRequest: true,
      upgrade: true,
      exactLocalhost: false,
    };
    assert.deepEqual(
      verdicts,
      Object.keys(unsafeRoutes).map((label) => [label, refused]),
    );
  });

  it("forces policy-enforced network requests past the HTTP cache", () => {
    const { registry, idOf } = makeNetworkGuardRegistry();
    registry.openOrNavigate("conv_1", "https://example.com/", undefined, { agent: true });
    registry.openOrNavigate("browser-tab:conv_1:t1", "https://example.com/");
    const requestHeaders = { Accept: "text/html", "cache-control": "max-age=0" };
    const agentHeaders = (headers) =>
      registry.agentRequestHeaders({ webContentsId: idOf("conv_1"), requestHeaders: headers })
        .requestHeaders;
    // Existing directives are kept; no-cache is added once, matched case-insensitively.
    assert.deepEqual(agentHeaders(requestHeaders), {
      Accept: "text/html",
      "Cache-Control": "max-age=0, no-cache",
    });
    assert.deepEqual(agentHeaders({ "Cache-Control": "no-store" }), {
      "Cache-Control": "no-store, no-cache",
    });
    assert.deepEqual(agentHeaders({ "cache-control": "No-Cache, no-store" }), {
      "Cache-Control": "No-Cache, no-store",
    });
    assert.deepEqual(
      registry.agentRequestHeaders({
        webContentsId: idOf("browser-tab:conv_1:t1"),
        requestHeaders,
      }),
      {},
      "the direct registry tab without opts.agent keeps normal caching",
    );
  });

  it("leaves direct unenforced views and unattributed requests without a partition alone", async () => {
    const { registry, lookups, idOf } = makeNetworkGuardRegistry();
    registry.openOrNavigate("conv_1", "http://intranet.example/", undefined, { force: true });
    const webContentsId = idOf("conv_1");
    const partition = agentPartition("w-test", "conv_1");
    const request = { webContentsId, url: "http://lvh.me:8899/", ip: "127.0.0.1" };
    assert.equal(await registry.shouldCancelAgentRequest(request, partition), false);
    assert.equal(await registry.shouldCancelAgentResponse(request, partition), false);
    const stray = { ...request, webContentsId: 999 };
    assert.equal(await registry.shouldCancelAgentRequest(stray), false);
    assert.equal(await registry.shouldCancelAgentResponse(stray), false);
    assert.deepEqual(lookups, []);
  });

  it("guards unattributed requests with a partition even when its direct owner is unenforced", async () => {
    const { registry, lookups, idOf } = makeNetworkGuardRegistry();
    registry.openOrNavigate("conv_1", "http://intranet.example/", undefined, { force: true });
    const partition = agentPartition("w-test", "conv_1");
    const request = { webContentsId: 999, url: "http://lvh.me:8899/", ip: "127.0.0.1" };
    assert.notEqual(request.webContentsId, idOf("conv_1"));
    assert.equal(await registry.shouldCancelAgentRequest(request, partition), true);
    assert.equal(await registry.shouldCancelAgentResponse(request, partition), true);
    assert.deepEqual(lookups, [{ hostname: "lvh.me", partition }]);
  });

  it("keeps the Arca loopback exception for exact hosts but not DNS aliases", async () => {
    const context = { sourceHostId: "arca-host" };
    const { registry, idOf } = makeNetworkGuardRegistry({
      allowsLocalhost: (ctx) => ctx === context,
    });
    registry.openOrNavigate("arca", "http://localhost:5173/", undefined, {
      agent: true,
      agentContext: context,
    });
    const webContentsId = idOf("arca");
    await Promise.all(
      [
        ["http://localhost:5173/", "127.0.0.1"],
        ["http://127.0.0.1:5173/", "127.0.0.1"],
        ["http://[::1]:5173/", "::1"],
        ["ws://localhost:5173/live", "127.0.0.1"],
        ["wss://[::1]:5173/live", "::1"],
      ].map(async ([url, ip]) => {
        const request = { webContentsId, url, ip, resourceType: "other" };
        assert.equal(await registry.shouldCancelAgentRequest(request), false, url);
        assert.equal(await registry.shouldCancelAgentResponse(request), false, url);
      }),
    );
    const alias = { webContentsId, url: "http://lvh.me:5173/", ip: "127.0.0.1" };
    assert.equal(await registry.shouldCancelAgentRequest(alias), true);
    assert.equal(await registry.shouldCancelAgentResponse(alias), true);
  });
});

describe("browserViewRegistry — child window.open is denied (S3)", () => {
  it("never opens a window: every window.open target is answered with deny", () => {
    const { registry, windowOpen } = makeEventCapturingRegistry();
    registry.openOrNavigate("conv_1", "https://example.com/", undefined, { agent: true });
    assert.deepEqual(windowOpen("https://evil.example.com/popup"), { action: "deny" });
    assert.deepEqual(windowOpen("https://example.com/ok"), { action: "deny" });
  });

  it("navigates the SAME view in place for an http(s) link target", () => {
    const { registry, windowOpen, loaded } = makeEventCapturingRegistry();
    registry.openOrNavigate("conv_1", "https://example.com/", undefined, { agent: true });
    loaded.length = 0; // ignore the initial openOrNavigate load
    assert.deepEqual(windowOpen("https://example.com/linked-page"), { action: "deny" });
    assert.deepEqual(loaded, ["https://example.com/linked-page"]);
  });

  it("blocks a policy-enforced window.open to an internal host (no in-place nav)", () => {
    const { registry, windowOpen, loaded, sent } = makeEventCapturingRegistry();
    registry.openOrNavigate("conv_1", "https://example.com/", undefined, { agent: true });
    loaded.length = 0;
    assert.deepEqual(windowOpen("http://169.254.169.254/latest/meta-data/"), {
      action: "deny",
    });
    assert.deepEqual(loaded, [], "no in-place navigation to a blocked host");
    const blocked = sent.filter((s) => s.channel === "browser-nav-blocked");
    assert.equal(blocked.length, 1, "the SSRF block surfaces to the renderer");
  });

  it("still denies non-web schemes with no in-place nav", () => {
    const { registry, windowOpen, loaded } = makeEventCapturingRegistry();
    registry.openOrNavigate("conv_1", "https://example.com/", undefined, { agent: true });
    loaded.length = 0;
    assert.deepEqual(windowOpen("file:///etc/passwd"), { action: "deny" });
    assert.deepEqual(windowOpen("javascript:alert(1)"), { action: "deny" });
    assert.deepEqual(loaded, []);
  });

  it("asks a supporting renderer for a new tab for a Cmd/Ctrl-clicked link only", () => {
    const { registry, windowOpen, loaded, sent } = makeEventCapturingRegistry();
    const viewId = "browser-tab:conv_1:tab_1";
    registry.openOrNavigate(viewId, "https://example.com/", undefined, { agent: true });
    const openTabRequests = () => sent.filter((s) => s.channel === "browser-open-tab");
    loaded.length = 0;

    assert.deepEqual(windowOpen("https://example.com/older-ui", "background-tab"), {
      action: "deny",
    });
    assert.deepEqual(loaded, ["https://example.com/older-ui"], "an older UI keeps in-place loads");

    registry.setOpenTabSupported(true);
    loaded.length = 0;
    assert.deepEqual(windowOpen("https://example.com/new-tab", "background-tab"), {
      action: "deny",
    });
    assert.deepEqual(windowOpen("https://example.com/blank-target", "foreground-tab"), {
      action: "deny",
    });
    assert.deepEqual(windowOpen("https://example.com/new-window", "new-window"), {
      action: "deny",
    });
    assert.deepEqual(loaded, [
      "https://example.com/blank-target",
      "https://example.com/new-window",
    ]);
    assert.deepEqual(openTabRequests(), [
      {
        channel: "browser-open-tab",
        payload: { conversationId: viewId, url: "https://example.com/new-tab" },
      },
    ]);

    registry.setOpenTabSupported(false);
    loaded.length = 0;
    windowOpen("https://example.com/after-reload", "background-tab");
    assert.deepEqual(loaded, ["https://example.com/after-reload"]);
    assert.equal(openTabRequests().length, 1);
  });

  it("applies the popup policy before forwarding a Cmd/Ctrl-clicked link", () => {
    const { registry, windowOpen, loaded, sent } = makeEventCapturingRegistry();
    registry.openOrNavigate("conv_1", "https://example.com/", undefined, { agent: true });
    registry.setOpenTabSupported(true);
    loaded.length = 0;
    windowOpen("http://169.254.169.254/latest/meta-data/", "background-tab");
    windowOpen("file:///etc/passwd", "background-tab");
    assert.deepEqual(loaded, []);
    assert.deepEqual(
      sent.map((s) => s.channel).filter((channel) => channel.startsWith("browser-")),
      ["browser-view-created", "browser-nav-blocked"],
    );
  });
});

describe("browserViewRegistry — pane context menu", () => {
  it("offers Open Link in Browser + Copy Link Address over a link", () => {
    const { registry, fireContextMenu, menus, externalOpens, clipboardWrites } =
      makeEventCapturingRegistry();
    registry.openOrNavigate("conv_1", "https://example.com/", undefined, { agent: true });
    fireContextMenu({ linkURL: "https://example.com/page", selectionText: "" });
    assert.equal(menus.length, 1);
    assert.deepEqual(
      menus[0].map((item) => item.label),
      ["Open Link in Browser", "Copy Link Address"],
    );
    menus[0][0].click();
    menus[0][1].click();
    assert.deepEqual(externalOpens, ["https://example.com/page"]);
    assert.deepEqual(clipboardWrites, ["https://example.com/page"]);
  });

  it("omits Open Link in Browser for a non-web link but still offers Copy Link Address", () => {
    const { registry, fireContextMenu, menus } = makeEventCapturingRegistry();
    registry.openOrNavigate("conv_1", "https://example.com/", undefined, { agent: true });
    fireContextMenu({ linkURL: "javascript:alert(1)", selectionText: "" });
    assert.deepEqual(
      menus[0].map((item) => item.label),
      ["Copy Link Address"],
    );
  });

  it("offers Copy over selected text and routes it to webContents.copy()", () => {
    const { registry, fireContextMenu, menus, copyCalls } = makeEventCapturingRegistry();
    registry.openOrNavigate("conv_1", "https://example.com/", undefined, { agent: true });
    fireContextMenu({ linkURL: "", selectionText: "hello" });
    assert.deepEqual(
      menus[0].map((item) => item.label),
      ["Copy"],
    );
    menus[0][0].click();
    assert.equal(copyCalls(), 1);
  });

  it("shows nothing over dead space", () => {
    const { registry, fireContextMenu, menus } = makeEventCapturingRegistry();
    registry.openOrNavigate("conv_1", "https://example.com/", undefined, { agent: true });
    fireContextMenu({ linkURL: "", selectionText: "   " });
    assert.equal(menus.length, 0);
  });
});

describe("browserViewRegistry — overlay suppression (#3980)", () => {
  let ctx;
  beforeEach(() => {
    ctx = makeRegistry();
  });

  it("toggles setVisible on the active view when suppressed/unsuppressed", () => {
    ctx.registry.openOrNavigate("conv_1", "https://example.com");
    ctx.registry.setActive("conv_1");
    ctx.visibility.length = 0; // ignore any visibility calls during attach
    ctx.registry.setSuppressed(true);
    assert.deepEqual(ctx.visibility, [false], "suppress hides the active view");
    ctx.registry.setSuppressed(false);
    assert.deepEqual(ctx.visibility, [false, true], "unsuppress shows it again");
    assert.equal(ctx.registry.isSuppressed(), false);
  });

  it("keeps a view hidden when it becomes active while suppression is on (sticky)", () => {
    // Suppress with nothing active, then attach a view — it must attach hidden.
    ctx.registry.openOrNavigate("conv_1", "https://example.com");
    ctx.registry.setSuppressed(true);
    ctx.visibility.length = 0;
    ctx.registry.setActive("conv_1");
    assert.deepEqual(ctx.visibilityAtAttach, [false]);
    assert.ok(
      ctx.visibility.includes(false) && !ctx.visibility.includes(true),
      "a view attaching under active suppression stays hidden",
    );
  });

  it("is a no-op (no throw) when no view is active", () => {
    assert.deepEqual(ctx.registry.setSuppressed(true), { ok: true });
    assert.equal(ctx.registry.isSuppressed(), true);
    assert.equal(ctx.visibility.length, 0, "nothing to toggle with no active view");
  });
});

describe("browserViewRegistry — local files", () => {
  const fs = require("node:fs");
  const os = require("node:os");
  const path = require("node:path");
  const { pathToFileURL } = require("node:url");
  const { createLocalFileGrants } = require("../src/browserLocalFiles");

  let site;
  beforeEach(() => {
    site = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "registry-local-")));
    fs.writeFileSync(path.join(site, "index.html"), "<p>home</p>");
    fs.writeFileSync(path.join(site, "about.html"), "<p>about</p>");
  });
  afterEach(() => fs.rmSync(site, { recursive: true, force: true }));

  function localRegistry(extra = {}) {
    let next = 0;
    const localFiles = createLocalFileGrants({
      randomId: () => `grant${++next}`,
      homeDir: () => path.join(os.tmpdir(), "registry-local-home"),
      tempDir: () => path.join(os.tmpdir(), "registry-local-temp"),
    });
    return { ...makeEventCapturingRegistry({ localFiles, ...extra }), localFiles };
  }
  const fileUrl = (name) => pathToFileURL(path.join(site, name)).href;

  it("opens a local file only after the confirmation approves it", async () => {
    const { registry } = localRegistry();
    const asked = [];
    const refused = await registry.openLocalFile("conv", fileUrl("index.html"), async (grant) => {
      asked.push(grant);
      return false;
    });
    assert.deepEqual(refused, {
      ok: false,
      cancelled: true,
      error: "Opening the local file was cancelled.",
    });
    assert.deepEqual(asked, [
      {
        filePath: path.join(site, "index.html"),
        root: site,
        scope: "folder",
        signal: asked[0].signal,
      },
    ]);
    const opened = await registry.openLocalFile("conv", fileUrl("index.html"), async () => true);
    assert.deepEqual(opened, { ok: true, url: "omnigent-local://grant1/index.html" });
    assert.equal(registry.displayUrl("conv", opened.url), fileUrl("index.html"));
  });

  it("keeps the typed address's query and hash", async () => {
    const { registry } = localRegistry();
    const typed = `${fileUrl("index.html")}?tab=2#notes`;
    const opened = await registry.openLocalFile("conv", typed, async () => true);
    assert.deepEqual(opened, { ok: true, url: "omnigent-local://grant1/index.html?tab=2#notes" });
    assert.equal(registry.displayUrl("conv", opened.url), typed);
  });

  it("reuses a grant for files it covers within the session, and asks again elsewhere", async () => {
    const { registry } = localRegistry();
    await registry.openLocalFile("conv", fileUrl("index.html"), async () => true);
    const noPrompt = async () => assert.fail("a covered file must not ask again");
    assert.deepEqual(await registry.openLocalFile("conv", fileUrl("about.html"), noPrompt), {
      ok: true,
      url: "omnigent-local://grant1/about.html",
    });
    // A session's tabs share its partition, and so its grants.
    assert.equal(
      (await registry.openLocalFile("browser-tab:conv:t1", fileUrl("about.html"), noPrompt)).url,
      "omnigent-local://grant1/about.html",
    );
    let asked = 0;
    await registry.openLocalFile("other", fileUrl("index.html"), async () => ++asked > 0);
    assert.equal(asked, 1, "another session has its own grants");
  });

  it("shows one confirmation at a time and treats a failed prompt as cancel", async () => {
    const { registry } = localRegistry();
    let answer;
    let asking;
    const asked = new Promise((resolve) => {
      asking = resolve;
    });
    const first = registry.openLocalFile("conv", fileUrl("index.html"), () => {
      asking();
      return new Promise((resolve) => {
        answer = resolve;
      });
    });
    await asked;
    assert.deepEqual(
      await registry.openLocalFile("conv", fileUrl("about.html"), async () =>
        assert.fail("a second prompt must not open"),
      ),
      {
        ok: false,
        error: "Another local file is waiting for your answer.",
      },
    );
    answer(true);
    assert.equal((await first).ok, true);
    const failed = await registry.openLocalFile("other", fileUrl("index.html"), async () => {
      throw new Error("dialog failed");
    });
    assert.equal(failed.cancelled, true);
  });

  it("grants nothing for an answer to a request replaced by another navigation", async () => {
    const { registry } = localRegistry();
    let current = true;
    const late = await registry.openLocalFile(
      "conv",
      fileUrl("index.html"),
      async () => {
        current = false;
        return true;
      },
      { isCurrent: () => current },
    );
    assert.equal(late.cancelled, true, "the superseded request itself opens nothing");
    let asked = 0;
    const next = await registry.openLocalFile("conv", fileUrl("index.html"), async () => {
      asked += 1;
      return true;
    });
    assert.deepEqual(next, { ok: true, url: "omnigent-local://grant1/index.html" });
    assert.equal(asked, 1, "the next request asks again, so the replaced answer granted nothing");
  });

  it("lets a retry for the file being asked about join the open prompt", async (t) => {
    const { registry, localFiles } = localRegistry();
    // A file outside the site's folder grant, so its requests reach the prompt.
    const elsewhere = fs.mkdtempSync(path.join(os.tmpdir(), "registry-local-elsewhere-"));
    t.after(() => fs.rmSync(elsewhere, { recursive: true, force: true }));
    fs.writeFileSync(path.join(elsewhere, "page.html"), "<p>elsewhere</p>");
    const elsewhereUrl = pathToFileURL(path.join(elsewhere, "page.html")).href;
    // Lets a test wait until a retry has checked its file, so the retry is at the prompt.
    const checked = [];
    const inspect = localFiles.inspect;
    localFiles.inspect = async (url) => {
      const result = await inspect(url);
      checked.splice(0).forEach((resolve) => resolve());
      return result;
    };
    const retryChecked = () =>
      new Promise((resolve) => {
        checked.push(resolve);
      });
    const settle = () =>
      new Promise((resolve) => {
        setImmediate(resolve);
      });
    // A request that shows the prompt, answered by the test.
    const prompted = (url, isCurrent) => {
      let answer;
      let asking;
      const asked = new Promise((resolve) => {
        asking = resolve;
      });
      let prompts = 0;
      const request = registry.openLocalFile(
        "conv",
        url,
        () => {
          prompts += 1;
          asking();
          return new Promise((resolve) => {
            answer = resolve;
          });
        },
        { isCurrent },
      );
      return { request, asked, answer: (approved) => answer(approved), prompts: () => prompts };
    };
    const noPrompt = async () => assert.fail("a retry for the open prompt must not ask again");

    // A retry supersedes the request during the answer; the approval is kept for the retry.
    let firstCurrent = true;
    const first = prompted(fileUrl("index.html"), () => firstCurrent);
    await first.asked;
    firstCurrent = false;
    let retryCurrent = true;
    const reached = retryChecked();
    const retry = registry.openLocalFile("conv", fileUrl("index.html"), noPrompt, {
      isCurrent: () => retryCurrent,
    });
    await reached;
    await settle();
    first.answer(true);
    assert.equal((await first.request).cancelled, true);
    assert.deepEqual(await retry, { ok: true, url: "omnigent-local://grant1/index.html" });
    assert.equal(first.prompts(), 1);

    // The retry is itself replaced before the answer: nothing is granted, so both requests
    // cancel and the next request asks again.
    let staleCurrent = true;
    const stale = prompted(elsewhereUrl, () => staleCurrent);
    await stale.asked;
    staleCurrent = false;
    let staleRetryCurrent = true;
    const staleReached = retryChecked();
    const staleRetry = registry.openLocalFile("conv", elsewhereUrl, noPrompt, {
      isCurrent: () => staleRetryCurrent,
    });
    await staleReached;
    await settle();
    staleRetryCurrent = false;
    stale.answer(true);
    assert.equal((await stale.request).cancelled, true);
    assert.equal((await staleRetry).cancelled, true);
    const next = prompted(elsewhereUrl, () => true);
    // Settles on the prompt, or on the request itself if a grant wrongly let it through.
    const first_outcome = await Promise.race([next.asked.then(() => "asks again"), next.request]);
    assert.equal(
      first_outcome,
      "asks again",
      "nothing was granted, so the next request asks again",
    );
    next.answer(true);
    assert.deepEqual(await next.request, { ok: true, url: "omnigent-local://grant2/page.html" });
    assert.equal(next.prompts(), 1);
    assert.equal((await registry.openLocalFile("conv", fileUrl("index.html"), noPrompt)).ok, true);
  });
  it("doesn't ask when the request is superseded before the prompt", async () => {
    const { registry } = localRegistry();
    let asked = 0;
    const approve = async () => ++asked > 0;
    const result = await registry.openLocalFile("conv", fileUrl("index.html"), approve, {
      isCurrent: () => false,
    });
    assert.equal(result.cancelled, true);
    assert.equal(asked, 0, "no confirmation for an abandoned request");
    await registry.openLocalFile("conv", fileUrl("index.html"), approve);
    assert.equal(asked, 1, "nothing was granted");
  });

  it("returns the file check's error without asking", async () => {
    const { registry } = localRegistry();
    const result = await registry.openLocalFile(
      "conv",
      pathToFileURL(path.join(site, "missing.html")).href,
      async () => assert.fail("must not ask"),
    );
    assert.match(result.error, /File not found/);
  });

  // A request whose dialog the test answers. `shown` records each grant a dialog received.
  function promptedRequest(registry, url, { requestedBy = "user", isCurrent = () => true } = {}) {
    let answer;
    let asking;
    const asked = new Promise((resolve) => {
      asking = resolve;
    });
    const shown = [];
    const request = registry.openLocalFile(
      "conv",
      url,
      (grant) => {
        shown.push(grant);
        asking();
        return new Promise((resolve) => {
          answer = resolve;
        });
      },
      { isCurrent, requestedBy },
    );
    return { request, asked, shown, answer: (approved) => answer(approved) };
  }
  const settle = () =>
    new Promise((resolve) => {
      setImmediate(resolve);
    });
  const NO_PROMPT = async () => assert.fail("this request must not prompt");

  // An agent's request, answered once it prompts. A request that never prompts settles first,
  // so a grant that skips the prompt fails the test rather than hanging it.
  async function agentAnswered(registry, url, approved) {
    const request = promptedRequest(registry, url, { requestedBy: "agent" });
    const outcome = await Promise.race([
      request.asked.then(() => "prompted"),
      request.request.then(() => "settled"),
    ]);
    if (outcome === "prompted") request.answer(approved);
    return {
      prompted: outcome === "prompted",
      result: await request.request,
      shown: request.shown,
    };
  }

  it("holds an agent back after the user declines its prompt, but not the user", async (t) => {
    let clock = 1_000;
    const { registry } = localRegistry({ now: () => clock });
    const apart = fs.mkdtempSync(path.join(os.tmpdir(), "registry-local-apart-"));
    t.after(() => fs.rmSync(apart, { recursive: true, force: true }));
    fs.writeFileSync(path.join(apart, "note.html"), "<p>apart</p>");
    const apartUrl = pathToFileURL(path.join(apart, "note.html")).href;

    const declined = promptedRequest(registry, fileUrl("index.html"), { requestedBy: "agent" });
    await declined.asked;
    declined.answer(false);
    assert.equal((await declined.request).cancelled, true);

    assert.deepEqual(
      await registry.openLocalFile("conv", fileUrl("about.html"), NO_PROMPT, {
        requestedBy: "agent",
      }),
      { ok: false, error: "Local files can't be opened for the agent right now." },
    );
    const user = promptedRequest(registry, apartUrl);
    await user.asked;
    user.answer(true);
    assert.equal((await user.request).ok, true, "the user's own request is not held back");

    clock += 60_000;
    const later = await agentAnswered(registry, fileUrl("index.html"), true);
    assert.equal(later.prompted, true, "after the cooldown the agent prompts again");
    assert.equal(later.result.ok, true);
  });

  it("does not hold an agent back after the user declines a request of the user's own", async () => {
    const { registry } = localRegistry();
    const user = promptedRequest(registry, fileUrl("index.html"));
    await user.asked;
    user.answer(false);
    await user.request;
    const agent = await agentAnswered(registry, fileUrl("about.html"), true);
    assert.equal(agent.prompted, true);
    assert.equal(agent.result.ok, true);
  });

  it("prompts an agent for a file that can't open, and answers every outcome the same way", async () => {
    fs.writeFileSync(path.join(site, ".draft.html"), "<p>hidden</p>");
    fs.writeFileSync(path.join(site, "notes.txt"), "plain text");
    // Each answer runs in its own session, since a declined agent prompt holds the agent back.
    const missing = await agentAnswered(localRegistry().registry, fileUrl("missing.html"), true);
    const hidden = await agentAnswered(localRegistry().registry, fileUrl(".draft.html"), false);
    const plain = await agentAnswered(localRegistry().registry, fileUrl("notes.txt"), true);
    const outcomes = [missing, hidden, plain];
    assert.deepEqual(
      outcomes.map((outcome) => outcome.prompted),
      [true, true, true],
      "a file that can't open still gets the prompt",
    );
    assert.deepEqual(
      outcomes.map((outcome) => outcome.shown[0].filePath),
      [
        path.join(site, "missing.html"),
        path.join(site, ".draft.html"),
        path.join(site, "notes.txt"),
      ],
      "the prompt names the path the request gave",
    );
    assert.deepEqual(
      outcomes.map((outcome) => outcome.shown[0].scope),
      ["file", "file", "file"],
    );
    assert.deepEqual(
      outcomes.map((outcome) => outcome.result.ok),
      [false, false, false],
      "nothing opens, and nothing is granted",
    );
  });
  it("joins an agent's same-path retry to its prompt, even for a file that can't open", async () => {
    const { registry } = localRegistry();
    const first = promptedRequest(registry, fileUrl("missing.html"), { requestedBy: "agent" });
    await first.asked;
    const retry = registry.openLocalFile("conv", fileUrl("missing.html"), NO_PROMPT, {
      requestedBy: "agent",
    });
    first.answer(true);
    assert.equal((await first.request).ok, false);
    assert.equal((await retry).ok, false);
    assert.equal(first.shown.length, 1, "the retry shares the one prompt");
  });

  it("opens a file an agent names when a grant already covers it, without a prompt", async () => {
    const { registry } = localRegistry();
    const user = promptedRequest(registry, fileUrl("index.html"));
    await user.asked;
    user.answer(true);
    await user.request;
    assert.deepEqual(
      await registry.openLocalFile("conv", fileUrl("about.html"), NO_PROMPT, {
        requestedBy: "agent",
      }),
      { ok: true, url: "omnigent-local://grant1/about.html" },
    );
  });

  it("refuses another agent-named file while a prompt waits, without looking at the disk", async () => {
    const { registry } = localRegistry();
    const first = promptedRequest(registry, fileUrl("index.html"), { requestedBy: "agent" });
    await first.asked;
    assert.deepEqual(
      await registry.openLocalFile("conv", fileUrl("missing.html"), NO_PROMPT, {
        requestedBy: "agent",
      }),
      { ok: false, error: "Another local file is waiting for your answer." },
    );
    first.answer(false);
    await first.request;
  });

  it("closes a prompt once its only request is superseded, and an answer then grants nothing", async () => {
    const { registry } = localRegistry();
    let current = true;
    const first = promptedRequest(registry, fileUrl("index.html"), {
      requestedBy: "agent",
      isCurrent: () => current,
    });
    await first.asked;
    const dialog = first.shown[0].signal;
    current = false;
    registry.beginAgentNavigation("conv");
    await settle();
    assert.equal(dialog.aborted, true, "the dialog closes");
    first.answer(true);
    assert.equal((await first.request).cancelled, true, "an aborted dialog approves nothing");
    // An abort is not a decline, so the agent is not held back.
    const next = await agentAnswered(registry, fileUrl("index.html"), true);
    assert.equal(next.prompted, true);
    assert.equal(next.result.ok, true);
  });

  it("keeps the prompt open for a retry that supersedes it in the same turn", async () => {
    const { registry } = localRegistry();
    let current = true;
    const first = promptedRequest(registry, fileUrl("index.html"), {
      requestedBy: "agent",
      isCurrent: () => current,
    });
    await first.asked;
    const dialog = first.shown[0].signal;
    current = false;
    registry.beginAgentNavigation("conv");
    const retry = registry.openLocalFile("conv", fileUrl("index.html"), NO_PROMPT, {
      requestedBy: "agent",
    });
    await settle();
    assert.equal(dialog.aborted, false, "the retry is waiting on this prompt");
    first.answer(true);
    assert.equal((await first.request).cancelled, true);
    assert.equal((await retry).ok, true);
    assert.equal(first.shown.length, 1);
  });

  it("closes the prompt when its view closes", async () => {
    const { registry } = localRegistry();
    const first = promptedRequest(registry, fileUrl("index.html"));
    await first.asked;
    registry.close("conv");
    assert.equal(first.shown[0].signal.aborted, true);
    first.answer(true);
    assert.equal((await first.request).cancelled, true);
  });

  it("keeps an approval that arrives late, while its request still wants the file", async () => {
    const { registry } = localRegistry();
    const late = promptedRequest(registry, fileUrl("index.html"), { requestedBy: "agent" });
    await late.asked;
    await new Promise((resolve) => {
      setTimeout(resolve, 30);
    });
    late.answer(true);
    assert.equal((await late.request).ok, true);
  });

  it("loads granted local pages and blocks ungranted ones on every hop", async () => {
    const { registry, fire, windowOpen, loaded, sent } = localRegistry();
    const { url } = await registry.openLocalFile("conv", fileUrl("index.html"), async () => true);
    assert.equal(registry.openOrNavigate("conv", url, undefined, { agent: true }).ok, true);
    const hereAgent = { agentRequested: true, hostIsThisMachine: true };
    assert.deepEqual(await registry.checkAgentNavigation("conv", url, hereAgent), { ok: true });
    // A session that moved to another host keeps the grant, but its agent can't use it.
    const movedAgent = { agentRequested: true, hostIsThisMachine: false };
    assert.match(
      (await registry.checkAgentNavigation("conv", url, movedAgent)).error,
      /can't show files from this computer/,
    );
    // A tunneled localhost preview doesn't reach this computer's files either.
    const tunneled = await Promise.all(
      [
        { agentRequested: true, hostIsSshPreview: true, sourceHostId: "host-1" },
        { agentRequested: true, hostIsTrustedRemotePreview: true },
      ].map((context) => registry.checkAgentNavigation("conv", url, context)),
    );
    for (const verdict of tunneled) {
      assert.match(verdict.error, /can't show files from this computer/);
    }
    assert.deepEqual(
      await registry.checkAgentNavigation("conv", url, movedAgent, { requestedBy: "user" }),
      { ok: true },
      "the user's own tab keeps its grant",
    );
    assert.equal(fire("will-navigate", "omnigent-local://grant1/about.html").prevented, false);
    loaded.length = 0;
    assert.deepEqual(windowOpen("omnigent-local://grant1/about.html"), { action: "deny" });
    assert.deepEqual(loaded, ["omnigent-local://grant1/about.html"], "opens in place");

    const forged = "omnigent-local://guessed/index.html";
    assert.equal(fire("will-navigate", forged).prevented, true);
    assert.equal(fire("will-frame-navigate", forged, { isMainFrame: false }).prevented, true);
    assert.match(sent.at(-1).payload.error, /was not opened in this session's browser tabs/);
    assert.equal((await registry.checkAgentNavigation("conv", forged)).ok, false);
    assert.equal(registry.openOrNavigate("conv", forged, undefined, { agent: true }).ok, false);
    assert.equal(
      (await registry.checkAgentNavigation("other", url)).ok,
      false,
      "another session cannot open this session's grant",
    );
  });

  it("guards local pages even in a view without the agent URL policy", () => {
    const { registry, fire } = localRegistry();
    registry.openOrNavigate("conv", "https://intranet.example.com/", undefined, { force: true });
    assert.equal(fire("will-navigate", "http://10.1.2.3/").prevented, false);
    assert.equal(fire("will-navigate", "omnigent-local://guessed/index.html").prevented, true);
  });

  it("lets Chromium's PDF viewer load its subframes under the URL policy", () => {
    const { registry, fire } = localRegistry();
    registry.openOrNavigate("conv", "https://example.com/guide.pdf", undefined, { agent: true });
    const viewer = "chrome-extension://mhjfbmdgcfjbbpaeojofohoefgiehjai/index.html";
    assert.equal(fire("will-frame-navigate", viewer, { isMainFrame: false }).prevented, false);
    assert.equal(fire("will-frame-navigate", viewer, { isMainFrame: true }).prevented, true);
    assert.equal(
      fire("will-frame-navigate", "chrome-extension://other/index.html", { isMainFrame: false })
        .prevented,
      true,
    );
  });
});
