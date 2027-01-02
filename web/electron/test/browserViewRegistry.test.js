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

const { describe, it, beforeEach } = require("node:test");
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
  const copyImageCalls = []; // webContents.copyImageAt(x, y) invocations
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
          copyImageAt(x, y) {
            copyImageCalls.push([x, y]);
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
    copyImageCalls,
    copyCalls: () => copyCalls,
    fire: (event, targetUrl, fields = {}) => {
      const ev = {
        url: targetUrl,
        prevented: false,
        preventDefault() {
          this.prevented = true;
        },
        ...fields,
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

  it("hands a page's Okta Verify link to the OS and keeps other app links blocked", () => {
    const opened = [];
    const { registry, sent, fire } = makeEventCapturingRegistry({
      openOktaVerify: (url, webContents) => opened.push({ url, webContents }),
    });
    const link = "com-okta-authenticator:/deviceChallenge?challengeRequest=example";
    for (const opts of [{ agent: true }, { force: true }]) {
      registry.openOrNavigate("conv_1", "https://example.okta.com/", undefined, opts);
      for (const event of ["will-navigate", "will-redirect", "will-frame-navigate"]) {
        assert.equal(
          fire(event, link, { isMainFrame: true }).prevented,
          true,
          `${event} leaves the link to the OS`,
        );
      }
    }
    assert.deepEqual(
      opened.map(({ url }) => url),
      Array(6).fill(link),
    );
    assert.equal(opened[0].webContents, registry.get("conv_1").view.webContents);
    assert.equal(sent.filter((s) => s.channel === "browser-nav-blocked").length, 0);

    registry.openOrNavigate("conv_1", "https://example.okta.com/", undefined, { agent: true });
    assert.equal(fire("will-frame-navigate", "zoommtg://example.com/join").prevented, true);
    assert.equal(opened.length, 6, "no other app link is handed off");
    assert.equal(sent.filter((s) => s.channel === "browser-nav-blocked").length, 1);
  });

  it("opens Okta Verify only for the page's own frames, not a cross-origin frame", () => {
    const opened = [];
    const { registry, sent, fire } = makeEventCapturingRegistry({
      openOktaVerify: (url) => opened.push(url),
    });
    const link = "com-okta-authenticator:/deviceChallenge?challengeRequest=example";
    registry.openOrNavigate("conv_1", "https://example.okta.com/", undefined, { agent: true });
    const okta = { origin: "https://example.okta.com" };
    const ad = { origin: "https://ads.example.net" };
    const sandboxed = { origin: "null" };
    registry.get("conv_1").view.webContents.mainFrame = okta;

    const allowed = [
      ["will-frame-navigate", { isMainFrame: true, frame: okta, initiator: okta }],
      ["will-frame-navigate", { isMainFrame: true, frame: okta, initiator: null }],
      ["will-frame-navigate", { isMainFrame: false, frame: okta, initiator: okta }],
      ["will-redirect", { isMainFrame: true, frame: okta, initiator: okta }],
    ];
    for (const [event, fields] of allowed) fire(event, link, fields);
    assert.equal(opened.length, 4, "the page and its same-origin frames open Okta Verify");

    const refused = [
      ["will-frame-navigate", { isMainFrame: false, frame: ad, initiator: ad }],
      ["will-frame-navigate", { isMainFrame: false, frame: ad, initiator: null }],
      ["will-frame-navigate", { isMainFrame: true, frame: okta, initiator: ad }],
      ["will-frame-navigate", { isMainFrame: false, frame: okta, initiator: ad }],
      // A new frame's first document has the page's origin, but its server chose the redirect.
      ["will-redirect", { isMainFrame: false, frame: okta, initiator: okta }],
      ["will-frame-navigate", {}],
    ];
    for (const [event, fields] of refused) {
      assert.equal(fire(event, link, fields).prevented, true);
    }
    // Opaque or unknown origins never match, even the page's own.
    for (const frame of [sandboxed, {}]) {
      registry.get("conv_1").view.webContents.mainFrame = frame;
      fire("will-frame-navigate", link, { isMainFrame: false, frame, initiator: frame });
    }
    assert.equal(opened.length, 4, "a cross-origin frame's link is not handed off");
    assert.equal(
      sent.filter((s) => s.channel === "browser-nav-blocked").length,
      refused.length + 2,
      "a cross-origin frame's link stays blocked as any app link is",
    );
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
          { requestHeaders: { "Cache-Control": "no-cache", "X-Omnigent-Agent-Browser": "1" } },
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
      registry.agentRequestHeaders({
        webContentsId: idOf("conv_1"),
        requestHeaders: headers,
        url: "https://example.com/",
      }).requestHeaders;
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

  it("marks agent requests to loopback names so a single-user Omnigent server can refuse them", () => {
    const { registry, idOf } = makeNetworkGuardRegistry();
    registry.openOrNavigate("conv_1", "https://example.com/", undefined, { agent: true });
    registry.openOrNavigate("browser-tab:conv_1:t1", "https://example.com/");
    const headersFor = (url, webContentsId = idOf("conv_1"), requestHeaders = {}) =>
      registry.agentRequestHeaders({ webContentsId, requestHeaders, url }).requestHeaders;
    for (const url of [
      "http://localhost:5173/",
      "http://127.0.0.1:8080/api",
      "http://[::1]:3000/",
      "ws://localhost:5173/socket",
      "http://app.localhost:4000/",
    ]) {
      assert.equal(headersFor(url)["X-Omnigent-Agent-Browser"], "1", url);
    }
    // Public sites never see it; a page can't forge or drop it.
    assert.equal(headersFor("https://example.com/")["X-Omnigent-Agent-Browser"], undefined);
    assert.deepEqual(
      headersFor("https://example.com/", idOf("conv_1"), { "x-omnigent-agent-browser": "0" }),
      { "Cache-Control": "no-cache" },
    );
    assert.deepEqual(
      headersFor("http://localhost:5173/", idOf("conv_1"), { "X-OMNIGENT-AGENT-BROWSER": "0" }),
      { "Cache-Control": "no-cache", "X-Omnigent-Agent-Browser": "1" },
    );
    // A view without the agent policy keeps its requests as they are.
    assert.equal(headersFor("http://localhost:5173/", idOf("browser-tab:conv_1:t1")), undefined);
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

  it("offers Copy Image over an image and routes it to copyImageAt", () => {
    const { registry, fireContextMenu, menus, copyImageCalls } = makeEventCapturingRegistry();
    registry.openOrNavigate("conv_1", "https://example.com/", undefined, { agent: true });
    fireContextMenu({
      linkURL: "",
      selectionText: "",
      mediaType: "image",
      hasImageContents: true,
      x: 12,
      y: 34,
    });
    assert.equal(menus.length, 1, "an image right-click must pop a menu");
    assert.deepEqual(
      menus[0].map((item) => item.label),
      ["Copy Image"],
    );
    menus[0][0].click();
    assert.deepEqual(copyImageCalls, [[12, 34]], "Copy Image copies the image at the click point");
  });

  it("keeps link items ahead of Copy Image for a linked image", () => {
    const { registry, fireContextMenu, menus } = makeEventCapturingRegistry();
    registry.openOrNavigate("conv_1", "https://example.com/", undefined, { agent: true });
    fireContextMenu({
      linkURL: "https://example.com/page",
      selectionText: "",
      mediaType: "image",
      hasImageContents: true,
      x: 1,
      y: 2,
    });
    assert.deepEqual(
      menus[0].map((item) => item.label || item.type),
      ["Open Link in Browser", "Copy Link Address", "separator", "Copy Image"],
    );
  });

  it("offers no copy item for an image with no contents to copy", () => {
    const { registry, fireContextMenu, menus } = makeEventCapturingRegistry();
    registry.openOrNavigate("conv_1", "https://example.com/", undefined, { agent: true });
    fireContextMenu({
      linkURL: "",
      selectionText: "",
      mediaType: "image",
      hasImageContents: false,
      x: 3,
      y: 4,
    });
    assert.equal(menus.length, 0, "a broken image has nothing to copy");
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

describe("browserViewRegistry — refused Omnigent server ports", () => {
  const stubView = () => ({
    setBounds() {},
    setVisible() {},
    webContents: {
      loadURL() {},
      close() {},
      removeListener() {},
      on() {},
      setWindowOpenHandler() {},
    },
  });
  const agentContext = { revoked: false };

  function makeAgentRegistry({ omnigentPorts, onRefusedOmnigentPort = () => {} }) {
    return createBrowserViewRegistry({
      WebContentsViewCtor: stubView,
      createBoundsController: createBrowserViewBoundsController,
      attachToHost() {},
      detachFromHost() {},
      sendToRenderer() {},
      allowsLocalhost: () => true,
      omnigentPorts,
      onRefusedOmnigentPort,
      resolveHost: async () => ["93.184.216.34"],
    });
  }

  it("refuses the desktop's own server port and logs where it was found", async () => {
    const logged = [];
    const registry = makeAgentRegistry({
      omnigentPorts: () => new Map([[6767, "open window"]]),
      onRefusedOmnigentPort: (port, source) => logged.push({ port, source }),
    });
    const verdict = await registry.checkAgentNavigation(
      "conv_1",
      "http://127.0.0.1:6767/?prompt=hi",
      agentContext,
    );
    assert.equal(verdict.ok, false);
    assert.match(verdict.error, /is an Omnigent server/);
    assert.deepEqual(logged, [{ port: 6767, source: "open window" }]);
    assert.equal(registry.has("conv_1"), false, "the check creates no view");
  });

  it("still opens a dev server's loopback port", async () => {
    const logged = [];
    const registry = makeAgentRegistry({
      omnigentPorts: () => new Map([[6767, "open window"]]),
      onRefusedOmnigentPort: (port, source) => logged.push({ port, source }),
    });
    const verdict = await registry.checkAgentNavigation(
      "conv_1",
      "http://localhost:5173/",
      agentContext,
    );
    assert.equal(verdict.ok, true);
    assert.deepEqual(logged, []);
  });

  it("refuses an interface address of this machine that is not otherwise internal", async () => {
    const registry = createBrowserViewRegistry({
      WebContentsViewCtor: stubView,
      createBoundsController: createBrowserViewBoundsController,
      attachToHost() {},
      detachFromHost() {},
      sendToRenderer() {},
      allowsLocalhost: () => true,
      ownAddresses: () => new Set(["93.184.216.10"]),
      resolveHost: async () => ["93.184.216.34"],
    });
    const verdict = await registry.checkAgentNavigation(
      "conv_1",
      "http://93.184.216.10:8000/",
      agentContext,
    );
    assert.equal(verdict.ok, false);
    assert.match(verdict.error, /address of this machine/);
  });

  describe("guards on the desktop's own server ports", () => {
    const thisMachine = { hostIsThisMachine: true };
    const portOptions = {
      allowsLocalhost: (context) => context?.hostIsThisMachine === true,
      omnigentPorts: () => new Map([[6767, "local server pidfile"]]),
    };

    it("refuses this machine's own address in a view and in its requests", async () => {
      const { registry, fire } = makeNetworkGuardRegistry({
        ...portOptions,
        ownAddresses: () => new Set(["93.184.215.7"]),
      });
      const opened = registry.openOrNavigate("local", "http://93.184.215.7:8123/", undefined, {
        agent: true,
        agentContext: thisMachine,
      });
      assert.equal(opened.ok, false);
      assert.match(opened.error, /an address of this machine/);
      registry.openOrNavigate("local", "https://example.com/", undefined, {
        agent: true,
        agentContext: thisMachine,
      });
      assert.equal(fire("will-redirect", "http://93.184.215.7/").prevented, true);
    });

    it("reads the ports only for loopback URLs a view may open", () => {
      let reads = 0;
      const { registry } = makeNetworkGuardRegistry({
        ...portOptions,
        omnigentPorts: () => {
          reads += 1;
          return new Map([[6767, "open window"]]);
        },
      });
      registry.openOrNavigate("public", "https://example.com/", undefined, {
        agent: true,
        agentContext: thisMachine,
      });
      registry.openOrNavigate("remote-host", "http://127.0.0.1:5173/", undefined, {
        agent: true,
        agentContext: { hostIsThisMachine: false },
      });
      assert.equal(reads, 0);
      registry.openOrNavigate("local", "http://127.0.0.1:5173/", undefined, {
        agent: true,
        agentContext: thisMachine,
      });
      assert.ok(reads > 0);
    });

    it("blocks redirects, frames and requests to the port while a dev server stays open", async () => {
      const { registry, idOf, fire } = makeNetworkGuardRegistry(portOptions);
      registry.openOrNavigate("local", "http://127.0.0.1:5173/", undefined, {
        agent: true,
        agentContext: thisMachine,
      });
      assert.equal(fire("will-redirect", "http://127.0.0.1:6767/").prevented, true);
      assert.equal(fire("will-navigate", "http://127.0.0.1:5173/next").prevented, false);
      const request = (url, resourceType) => ({
        webContentsId: idOf("local"),
        url,
        resourceType,
        ip: "127.0.0.1",
      });
      for (const [url, type] of [
        ["http://127.0.0.1:6767/v1/sessions", "xhr"],
        ["ws://localhost:6767/v1/sessions/s/events", "webSocket"],
        ["http://[::1]:6767/", "subFrame"],
      ]) {
        // oxlint-disable-next-line no-await-in-loop -- Sequential by design: one request at a time.
        assert.equal(await registry.shouldCancelAgentRequest(request(url, type)), true, url);
        // oxlint-disable-next-line no-await-in-loop -- Sequential by design: one request at a time.
        assert.equal(await registry.shouldCancelAgentResponse(request(url, type)), true, url);
      }
      const dev = request("http://127.0.0.1:5173/app.js", "script");
      assert.equal(await registry.shouldCancelAgentRequest(dev), false);
      assert.equal(await registry.shouldCancelAgentResponse(dev), false);
    });
  });

  it("does not read the port list for a public URL", async () => {
    let reads = 0;
    const registry = makeAgentRegistry({
      omnigentPorts: () => {
        reads += 1;
        return new Map();
      },
    });
    const verdict = await registry.checkAgentNavigation(
      "conv_1",
      "https://example.com/",
      agentContext,
    );
    assert.equal(verdict.ok, true);
    assert.equal(reads, 0);
  });
});
