"use strict";

// The Chrome browser tab's local view of the desktop's Mac Chrome. It speaks the
// runner's viewer protocol (omnigent/runner/chrome_browser.py) over an Electron
// MessagePort instead of the server's WebSocket attach: JSON strings for text
// messages, ArrayBuffers in the runner's binary frame layout for pictures, so
// the pane draws them exactly as it draws the server's.
//
// Pacing follows SP2K's local view: JPEG q85 at the launch's 2x, Chrome acked
// only once the pane has drawn a frame, a still after attach, load, resize and
// tab switch, and coalesced pointer moves and wheel turns. Only three `Input.*`
// methods, with checked fields, ever reach Chrome from the pane.

const { EventEmitter } = require("node:events");
const { outsideStep } = require("./macChromeStep");
const { isOktaVerifyLink, signInWallsFor, wallCheckExpression } = require("./oktaVerify");

const VIEWER_JPEG_QUALITY = 85;
// A hidden or stalled pane must not stop Chrome painting for good.
const ACK_TIMEOUT_MS = 1000;
// How often the shown page is checked for a sign-in this profile can't finish, while it is on one
// of their sites: the identity provider shows it without navigating.
const SIGN_IN_WALL_POLL_MS = 2000;
const MIN_VIEWPORT = 200;
const MAX_VIEWPORT_WIDTH = 3840;
const MAX_VIEWPORT_HEIGHT = 2160;
const MAX_INPUTS_IN_FLIGHT = 64;
const MAX_INSERT_TEXT_BYTES = 64 * 1024;
const MAX_KEY_STRING = 64;
const COORDINATE_LIMIT = 100000;
const TARGET_ID_RE = /^[A-Za-z0-9]{1,64}$/;
const REQUEST_ID_RE = /^[A-Za-z0-9._:-]{1,128}$/;
// Bounded per connection: a pane sends one id per tab it asks for.
const MAX_TAB_REQUESTS = 256;
const BLANK_URL = "about:blank";

/** The only CDP methods pane input may call. */
const VIEWER_INPUT_METHODS = Object.freeze([
  "Input.dispatchMouseEvent",
  "Input.dispatchKeyEvent",
  "Input.insertText",
]);

/** Close codes the pane already knows from the server's attach. */
const VIEWER_CLOSE = Object.freeze({
  normal: 1000,
  failed: 1011,
  notConfigured: 4404,
  settingUp: 4409,
});

const MOUSE_EVENT_TYPES = {
  move: "mouseMoved",
  down: "mousePressed",
  up: "mouseReleased",
  wheel: "mouseWheel",
};
const MOUSE_BUTTONS = new Set(["none", "left", "middle", "right"]);

const finite = (value) =>
  typeof value === "number" && Number.isFinite(value) && Math.abs(value) <= COORDINATE_LIMIT
    ? value
    : null;
const smallInt = (value, maximum) =>
  Number.isInteger(value) && value >= 0 && value <= maximum ? value : 0;
const shortText = (value) =>
  typeof value === "string" && value.length <= MAX_KEY_STRING ? value : "";

/** The runner's `mouse_event_params`: a pane `mouse` message as `Input.dispatchMouseEvent` params. */
function mouseEventParams(message) {
  const type = MOUSE_EVENT_TYPES[message?.event];
  const x = finite(message?.x);
  const y = finite(message?.y);
  const button = message?.button ?? "none";
  if (!type || x === null || y === null || !MOUSE_BUTTONS.has(button)) return null;
  const params = {
    type,
    x,
    y,
    button,
    buttons: smallInt(message.buttons, 31),
    modifiers: smallInt(message.modifiers, 15),
  };
  if (type === "mousePressed" || type === "mouseReleased") {
    params.clickCount = smallInt(message.click_count, 3) || 1;
  }
  if (type === "mouseWheel") {
    params.deltaX = finite(message.delta_x) ?? 0;
    params.deltaY = finite(message.delta_y) ?? 0;
  }
  return params;
}

const MODIFIER_ALT = 1;
const MODIFIER_META = 4;
const MODIFIER_SHIFT = 8;
// Headless Chrome on macOS runs no editing commands for Cmd and Option chords; name them.
const MAC_EDITING_COMMANDS = {
  [MODIFIER_META]: {
    // No cut or copy: headless Chrome's clipboard isn't the Mac's, so the text would be lost.
    a: "selectAll",
    z: "undo",
    ArrowLeft: "moveToBeginningOfLine",
    ArrowRight: "moveToEndOfLine",
    ArrowUp: "moveToBeginningOfDocument",
    ArrowDown: "moveToEndOfDocument",
    Backspace: "deleteToBeginningOfLine",
  },
  [MODIFIER_META | MODIFIER_SHIFT]: {
    z: "redo",
    ArrowLeft: "moveToBeginningOfLineAndModifySelection",
    ArrowRight: "moveToEndOfLineAndModifySelection",
    ArrowUp: "moveToBeginningOfDocumentAndModifySelection",
    ArrowDown: "moveToEndOfDocumentAndModifySelection",
  },
  [MODIFIER_ALT]: {
    ArrowLeft: "moveWordLeft",
    ArrowRight: "moveWordRight",
    Backspace: "deleteWordBackward",
  },
  [MODIFIER_ALT | MODIFIER_SHIFT]: {
    ArrowLeft: "moveWordLeftAndModifySelection",
    ArrowRight: "moveWordRightAndModifySelection",
  },
};

/** The editing command a Mac chord stands for, if any. */
function macEditingCommand(key, modifiers) {
  const byKey = MAC_EDITING_COMMANDS[modifiers];
  if (!byKey) return null;
  return byKey[key.length === 1 ? key.toLowerCase() : key] ?? null;
}

/** The runner's `key_event_params`: a pane `key` message as `Input.dispatchKeyEvent` params. */
function keyEventParams(message) {
  if (message?.event !== "down" && message?.event !== "up") return null;
  const text = shortText(message.text);
  const type = message.event === "up" ? "keyUp" : text ? "keyDown" : "rawKeyDown";
  // No nativeVirtualKeyCode: on macOS it names another key and can fire Chrome shortcuts.
  const params = {
    type,
    key: shortText(message.key),
    code: shortText(message.code),
    windowsVirtualKeyCode: smallInt(message.key_code, 255),
    modifiers: smallInt(message.modifiers, 15),
  };
  if (type === "keyDown") params.text = text;
  const command = type === "keyUp" ? null : macEditingCommand(params.key, params.modifiers);
  if (command) {
    // The command does the edit; the chord's own text would type a character too.
    params.type = "rawKeyDown";
    delete params.text;
    params.commands = [command];
  }
  return params;
}

function insertTextParams(message) {
  const text = message?.text;
  if (typeof text !== "string" || Buffer.byteLength(text, "utf8") > MAX_INSERT_TEXT_BYTES) {
    return null;
  }
  return { text };
}

/** A pane size in CSS pixels, clamped to what the viewer lays a page out at; null if not one. */
function clampViewport(width, height) {
  const w = finite(width);
  const h = finite(height);
  if (w === null || h === null || w <= 0 || h <= 0) return null;
  return [
    Math.max(MIN_VIEWPORT, Math.min(MAX_VIEWPORT_WIDTH, Math.round(w))),
    Math.max(MIN_VIEWPORT, Math.min(MAX_VIEWPORT_HEIGHT, Math.round(h))),
  ];
}

/** `[u32 BE header length][JSON header][JPEG]`, as the runner's `encode_frame`. */
function encodeFrame(seq, width, height, jpeg) {
  const header = Buffer.from(JSON.stringify({ seq, width, height }), "utf8");
  const out = new Uint8Array(4 + header.length + jpeg.length);
  new DataView(out.buffer).setUint32(0, header.length, false);
  out.set(header, 4);
  out.set(jpeg, 4 + header.length);
  return out.buffer;
}

/** A user-typed or linked page the pane may open: http(s) only. */
function viewerNavigableUrl(raw) {
  if (typeof raw !== "string" || raw.length > 8192) return null;
  try {
    const url = new URL(raw);
    return url.protocol === "http:" || url.protocol === "https:" ? url.href : null;
  } catch {
    return null;
  }
}

/**
 * Pane input on its way to Chrome: one pointer move in flight with the newest
 * waiting, wheel turns summed while one is in flight, and both flushed before a
 * press, key or text so it lands where it was aimed. A port of SP2K's
 * `sandboxInputCoalescer.ts`; `send` must not reject.
 */
class ViewerInputCoalescer {
  constructor(send) {
    this.send = send;
    this.moves = { inFlight: false, next: null };
    this.wheels = { inFlight: false, next: null };
  }

  mouse(params) {
    if (params.type === "mouseMoved") return this.coalesced(this.moves, params, (_, next) => next);
    if (params.type === "mouseWheel") {
      return this.coalesced(this.wheels, params, (queued, next) => ({
        ...next,
        deltaX: queued.deltaX + next.deltaX,
        deltaY: queued.deltaY + next.deltaY,
      }));
    }
    // A press or release supersedes a waiting move; its own position is where it lands.
    this.moves.next = null;
    this.flushWheels();
    return this.send("Input.dispatchMouseEvent", params);
  }

  key(params) {
    this.flushWheels();
    return this.send("Input.dispatchKeyEvent", params);
  }

  text(params) {
    this.flushWheels();
    return this.send("Input.insertText", params);
  }

  // Scrolling between a press and its release can move the target and lose the click.
  flushWheels() {
    const next = this.wheels.next;
    if (!next) return;
    this.wheels.next = null;
    void this.send("Input.dispatchMouseEvent", next);
  }

  coalesced(slot, params, merge) {
    if (slot.inFlight) {
      slot.next = slot.next ? merge(slot.next, params) : params;
      return Promise.resolve();
    }
    slot.inFlight = true;
    return this.send("Input.dispatchMouseEvent", params).finally(() => {
      slot.inFlight = false;
      const next = slot.next;
      slot.next = null;
      if (next) void this.coalesced(slot, next, merge);
    });
  }
}

/** Tab ids from a tabs object's `sessionTabs`, which may list ids or `{ targetId }` records. */
function tabIdsOf(listed) {
  return (Array.isArray(listed) ? listed : [])
    .map((entry) => (typeof entry === "string" ? entry : entry?.targetId))
    .filter((id) => typeof id === "string" && TARGET_ID_RE.test(id));
}

function openedByPageOf(listed, targetId) {
  const entry = (Array.isArray(listed) ? listed : []).find(
    (candidate) => typeof candidate === "object" && candidate?.targetId === targetId,
  );
  return entry?.openedByPage === true;
}

/**
 * One pane's view of one session's tabs on a Mac Chrome connection.
 *
 * `tabs` is the session's tab ownership on that connection (`macChromeTabs.js`):
 * `sessionTabs(sessionId)`, `ensureSessionTab(sessionId)`, `openTab(sessionId, url)`,
 * `closeTab(sessionId, targetId)`, `setShownTab(sessionId, targetId)`,
 * `agentTab(sessionId)`, and `changed` events naming a session.
 *
 * Emits `closed` (code, reason) once.
 */
class MacChromeViewer extends EventEmitter {
  constructor({
    connection,
    tabs,
    sessionId,
    port,
    log = () => {},
    quality = VIEWER_JPEG_QUALITY,
    viewport = null,
    now = Date.now,
    // Opens an Okta Verify link on this Mac (oktaVerify.js); absent, the link stays Chrome's.
    openOktaVerify = null,
    wallPollMs = SIGN_IN_WALL_POLL_MS,
  }) {
    super();
    this.connection = connection;
    this.tabs = tabs;
    this.sessionId = sessionId;
    this.port = port;
    this.log = log;
    this.quality = quality;
    this.now = now;
    this.openOktaVerify = openOktaVerify;
    this.wallPollMs = wallPollMs;
    // The shown page's address, and the sign-in wall it shows as last told to the pane.
    this.pageUrl = "";
    this.signInWall = null;
    this.wallTimer = null;

    this.closed = false;
    this.page = null;
    this.targetId = null;
    this.seq = 0;
    this.unacked = [];
    this.screencasting = false;
    this.loading = false;
    // The pane's size when it attached, so the first picture is already at that size.
    this.viewport = clampViewport(viewport?.width, viewport?.height);
    // Stills report the screencast's own size, which counts classic scrollbars.
    this.frameSize = null;
    this.inputsInFlight = 0;
    this.input = new ViewerInputCoalescer((method, params) => this.sendInput(method, params));
    // Restarts and stills are serialized and coalesced: a resize storm keeps at most one of each.
    this.chain = Promise.resolve();
    this.queued = new Set();
    this.stateInFlight = false;
    this.stateAgain = false;
    // Set while this viewer switches tabs, when the shown tab is about to change under it.
    this.showing = 0;
    // The tab last asked for, which the shown one (`targetId`) catches up to as switches run.
    this.requestedTarget = null;
    this.shownFrames = new Set();
    this.replacing = null;
    this.requests = { opened: new Map(), failed: new Set(), pending: new Set() };

    this.onPageMessage = (_event, method, params) => this.pageEvent(method, params);
    this.onPageDetach = (_event, reason) => this.pageDetached(reason);
    // An agent's step announces its tab picks synchronously; the user's view follows them on its
    // own account, so the step's guard (a revoke, its deadline) never stops the view's commands.
    this.onTabsChanged = (changedSessionId) => {
      if (changedSessionId === this.sessionId) outsideStep(() => this.tabsChanged());
    };
    this.onConnectionClose = () => this.close(VIEWER_CLOSE.failed, "Mac Chrome exited");
    this.onBrowserEvent = (method, params, eventSessionId) =>
      this.browserEvent(method, params, eventSessionId);
    this.ackTimer = null;
  }

  /** Attach to the session's shown tab and start streaming; rejects if it can't. */
  async start() {
    this.port.on("message", (event) => this.receive(event?.data));
    this.port.on("close", () => this.close());
    this.port.start();
    this.connection.on("close", this.onConnectionClose);
    this.connection.on("event", this.onBrowserEvent);
    this.tabs.on?.("changed", this.onTabsChanged);
    this.ackTimer = setInterval(() => this.ackStale(), ACK_TIMEOUT_MS / 2);
    this.wallTimer = setInterval(() => void this.checkSignInWall(), this.wallPollMs);
    this.wallTimer.unref?.();
    // A viewer never keeps the app alive on its own.
    this.ackTimer.unref?.();
    // The tab the agent acts in (shown, else last used, else first), so opening the pane moves neither.
    await this.show(await this.tabs.agentTab(this.sessionId));
    this.sendJson({
      type: "ready",
      read_only: false,
      tab_controls: true,
      tab_requests: true,
      design_ops: [],
    });
    // The Mac's sign-ins are the user's own to manage, so its profile never asks for setup.
    this.sendJson({ type: "profile", status: "ready" });
    return this;
  }

  post(data) {
    if (this.closed) return;
    try {
      this.port.postMessage(data);
    } catch (error) {
      this.log(`Mac Chrome viewer: ${error.message}`);
    }
  }

  sendJson(payload) {
    this.post(JSON.stringify(payload));
  }

  cdp(method, params = {}) {
    if (!this.page) return Promise.reject(new Error("No tab is shown"));
    return this.page.sendCommand(method, params);
  }

  /**
   * Pane input only: the three allowlisted methods, with a cap on what's in flight. A release
   * always goes, so nothing stays pressed in a page that stopped answering.
   */
  sendInput(method, params) {
    if (!VIEWER_INPUT_METHODS.includes(method)) return Promise.resolve();
    const release = params.type === "mouseReleased" || params.type === "keyUp";
    if (!release && this.inputsInFlight >= MAX_INPUTS_IN_FLIGHT) return Promise.resolve();
    this.inputsInFlight += 1;
    return this.cdp(method, params)
      .catch(() => {})
      .finally(() => {
        this.inputsInFlight -= 1;
      });
  }

  serially(kind, task) {
    if (this.queued.has(kind)) return this.chain;
    this.queued.add(kind);
    this.chain = this.chain
      .then(() => {
        this.queued.delete(kind);
        return this.closed ? null : task();
      })
      .catch((error) => this.log(`Mac Chrome viewer ${kind}: ${error.message}`));
    return this.chain;
  }

  /** Show `targetId`: Chrome stalls hidden tabs' timers, so the shown one is activated. */
  async show(targetId) {
    this.showing += 1;
    try {
      await this.showTab(targetId);
    } finally {
      this.showing -= 1;
    }
  }

  async showTab(targetId) {
    const previous = this.page;
    this.stopScreencastState();
    if (previous) {
      previous.off("message", this.onPageMessage);
      previous.off("detach", this.onPageDetach);
      await previous.sendCommand("Page.stopScreencast").catch(() => {});
      await previous.detach().catch(() => {});
    }
    this.page = null;
    this.targetId = targetId;
    // The shown page's frames, its main frame (the target's id) and child frames, for downloads.
    this.shownFrames = new Set([targetId]);
    const page = await this.connection.attachToTarget(targetId);
    if (this.closed || this.targetId !== targetId) {
      await page.detach().catch(() => {});
      return;
    }
    this.page = page;
    page.on("message", this.onPageMessage);
    page.on("detach", this.onPageDetach);
    this.tabs.setShownTab?.(this.sessionId, targetId);
    await this.cdp("Page.enable");
    // Frames already loaded; later ones are heard as they attach.
    const tree = await this.cdp("Page.getFrameTree").catch(() => null);
    this.noteFrames(tree?.frameTree);
    await this.connection.send("Target.activateTarget", { targetId }).catch(() => {});
    await this.applyViewport();
    await this.startScreencast();
    await this.captureStill();
    await this.sendState();
  }

  stopScreencastState() {
    this.screencasting = false;
    this.frameSize = null;
    // Frames of a tab no longer shown are never drawn; Chrome forgets them with the session.
    this.unacked = [];
  }

  async startScreencast() {
    this.screencasting = true;
    await this.cdp("Page.startScreencast", {
      format: "jpeg",
      quality: this.quality,
      everyNthFrame: 1,
    });
  }

  // A screencast's frame size is fixed when it starts, so a new size restarts it.
  restart() {
    return this.serially("restart", async () => {
      this.stopScreencastState();
      await this.cdp("Page.stopScreencast").catch(() => {});
      await this.startScreencast();
    });
  }

  // Screencasts emit only on repaint; a still shows the page at once. Stills aren't acked.
  still() {
    return this.serially("still", () => this.captureStill());
  }

  async captureStill() {
    const metrics = await this.cdp("Page.getLayoutMetrics").catch(() => null);
    const shot = await this.cdp("Page.captureScreenshot", {
      format: "jpeg",
      quality: this.quality,
    });
    const width = Math.round(
      this.frameSize?.[0] ?? this.viewport?.[0] ?? metrics?.cssLayoutViewport?.clientWidth ?? 0,
    );
    const height = Math.round(
      this.frameSize?.[1] ?? this.viewport?.[1] ?? metrics?.cssLayoutViewport?.clientHeight ?? 0,
    );
    this.seq += 1;
    this.post(encodeFrame(this.seq, width, height, Buffer.from(shot?.data ?? "", "base64")));
  }

  async applyViewport() {
    if (!this.viewport) return;
    // DSF 0 keeps the launch's 2x: headless screencasts ignore an emulated scale.
    await this.cdp("Emulation.setDeviceMetricsOverride", {
      width: this.viewport[0],
      height: this.viewport[1],
      deviceScaleFactor: 0,
      mobile: false,
    });
  }

  /** The shown tab's state and the session's tab list; a call during a read runs once after it. */
  async sendState() {
    if (this.stateInFlight) {
      this.stateAgain = true;
      return;
    }
    this.stateInFlight = true;
    this.stateAgain = false;
    try {
      const listed = this.tabs.sessionTabs(this.sessionId);
      const ids = tabIdsOf(listed);
      const { targetInfos = [] } = await this.connection.send("Target.getTargets");
      const infoById = new Map(targetInfos.map((info) => [info.targetId, info]));
      const history = await this.cdp("Page.getNavigationHistory").catch(() => null);
      if (this.closed) return;
      const entries = history?.entries ?? [];
      const index = history?.currentIndex ?? 0;
      const shownInfo = infoById.get(this.targetId) ?? {};
      const current = entries[index] ?? {};
      this.pageUrl = current.url ?? shownInfo.url ?? "";
      this.sendJson({
        type: "state",
        url: current.url ?? shownInfo.url ?? "",
        title: current.title ?? shownInfo.title ?? "",
        can_go_back: index > 0,
        can_go_forward: index < entries.length - 1,
        loading: this.loading,
        tab_id: this.targetId,
        opened_by_page: openedByPageOf(listed, this.targetId),
        tabs: ids
          .filter((id) => infoById.has(id))
          .map((id) => ({
            id,
            title: infoById.get(id).title ?? "",
            url: infoById.get(id).url ?? "",
          })),
        opened_requests: Object.fromEntries(this.requests.opened),
        failed_requests: [...this.requests.failed],
      });
    } catch (error) {
      if (!this.closed) this.log(`Mac Chrome viewer state: ${error.message}`);
    } finally {
      this.stateInFlight = false;
      if (this.stateAgain && !this.closed) void this.sendState();
    }
  }

  noteFrames(node) {
    if (!node?.frame?.id) return;
    this.shownFrames.add(node.frame.id);
    for (const child of node.childFrames ?? []) this.noteFrames(child);
  }

  pageEvent(method, params) {
    if (this.closed) return;
    if (method === "Page.frameAttached" && typeof params?.frameId === "string") {
      this.shownFrames.add(params.frameId);
      return;
    }
    if (method === "Page.frameDetached" && params?.frameId !== this.targetId) {
      this.shownFrames.delete(params?.frameId);
      return;
    }
    if (method === "Page.screencastFrame") {
      if (!this.screencasting) return;
      this.seq += 1;
      this.unacked.push({ seq: this.seq, ackId: params.sessionId, at: this.now() });
      const metadata = params.metadata ?? {};
      if (metadata.deviceWidth && metadata.deviceHeight) {
        this.frameSize = [metadata.deviceWidth, metadata.deviceHeight];
      }
      this.post(
        encodeFrame(
          this.seq,
          Math.round(metadata.deviceWidth ?? 0),
          Math.round(metadata.deviceHeight ?? 0),
          Buffer.from(params.data ?? "", "base64"),
        ),
      );
      return;
    }
    if (method === "Page.frameStartedLoading" || method === "Page.frameStoppedLoading") {
      this.loading = method === "Page.frameStartedLoading";
      void this.sendState();
    } else if (method === "Page.frameNavigated" && !params?.frame?.parentId) {
      void this.sendState();
      // A cross-process navigation resets the surface size; the screencast keeps running.
      void this.applyViewport().catch(() => {});
    } else if (method === "Page.loadEventFired") {
      void this.sendState();
      void this.still();
    } else if (method === "Page.navigatedWithinDocument") {
      void this.sendState();
    } else if (method === "Page.javascriptDialogOpening") {
      this.answerDialog(params);
    } else if (method === "Page.frameRequestedNavigation") {
      void this.handOffAppLink(params?.url);
    }
  }

  // Headless Chrome can't ask to open another app, so an Okta sign-in would wait for good:
  // the shown page's Okta Verify link, and no other app link, opens on this Mac.
  async handOffAppLink(url) {
    if (!this.openOktaVerify || !isOktaVerifyLink(url)) return;
    const opened = await this.openOktaVerify(url).catch(() => "failed");
    if (opened === "opened") this.notice("Opening Okta Verify on this Mac…");
  }

  /** Tell the pane when the shown page refuses this Chrome profile, and when it stops. */
  async checkSignInWall() {
    if (this.closed || !this.page) return;
    const walls = signInWallsFor(this.pageUrl);
    let wall = null;
    if (walls.length > 0) {
      const result = await this.cdp("Runtime.evaluate", {
        expression: wallCheckExpression(walls),
        returnByValue: true,
      }).catch(() => undefined);
      if (result === undefined) return;
      wall = typeof result?.result?.value === "string" ? result.result.value : null;
    }
    if (this.closed || wall === this.signInWall) return;
    this.signInWall = wall;
    this.sendJson({ type: "sign_in_wall", reason: wall });
  }

  // A screencast can't show a dialog and an open one stops the page, so it's answered as the
  // runner's viewer does. In an agent's tab the agent's guard may answer first; that's the same.
  answerDialog(params) {
    const kind = typeof params?.type === "string" ? params.type : "dialog";
    const accept = kind === "alert" || kind === "beforeunload";
    this.cdp("Page.handleJavaScriptDialog", { accept }).catch(() => {});
    this.notice(
      `The page opened a dialog (${kind}), which was ${accept ? "accepted" : "dismissed"}.`,
    );
  }

  // Chrome refuses every download (macChromeAgent.js); the agent hears of one in its own tabs,
  // and the pane says so for the tab it shows, which the agent may never have used.
  browserEvent(method, params, sessionId) {
    if (this.closed || sessionId || method !== "Browser.downloadWillBegin") return;
    if (this.shownFrames.has(params?.frameId)) {
      this.notice("The page tried to download a file; the desktop blocked it.");
    }
  }

  /** Acknowledge Chrome's frames up to `through`, which the pane has drawn. */
  ackThrough(through) {
    while (this.unacked.length > 0 && this.unacked[0].seq <= through) {
      const { ackId } = this.unacked.shift();
      this.cdp("Page.screencastFrameAck", { sessionId: ackId }).catch(() => {});
    }
  }

  ackStale() {
    const oldest = this.unacked[0];
    if (oldest && this.now() - oldest.at > ACK_TIMEOUT_MS) this.ackThrough(oldest.seq);
  }

  resize(message) {
    const viewport = clampViewport(message.width, message.height);
    if (viewport === null) return;
    // The size the pane attached with is already applied; the ready-time resize repeats it.
    if (this.viewport?.[0] === viewport[0] && this.viewport?.[1] === viewport[1]) return;
    this.viewport = viewport;
    this.frameSize = null;
    // State, then the restarted screencast, then a still at the new size.
    void this.serially("viewport", () => this.applyViewport())
      .then(() => this.sendState())
      .then(() => this.restart())
      .then(() => this.still());
  }

  async navigateHistory(delta) {
    const history = await this.cdp("Page.getNavigationHistory");
    const entry = history.entries?.[history.currentIndex + delta];
    if (entry) await this.cdp("Page.navigateToHistoryEntry", { entryId: entry.id });
  }

  failTabAction(action, tabId, message) {
    const payload = { type: "notice", message, failed_tab_action: action };
    if (tabId) payload.tab_id = tabId;
    this.sendJson(payload);
  }

  ownsTab(targetId) {
    return tabIdsOf(this.tabs.sessionTabs(this.sessionId)).includes(targetId);
  }

  switchTo(targetId) {
    this.requestedTarget = targetId;
    // Counted from the moment it's queued, so an agent's pick seen meanwhile doesn't undo it.
    this.showing += 1;
    return this.serially(`show:${targetId}`, () => {
      // Asked for something else since: that switch, queued after this one, shows it.
      if (this.requestedTarget !== targetId) return null;
      // A tab that can't be shown leaves nothing to stream: the pane reattaches.
      return this.show(targetId).catch((error) => {
        this.close(VIEWER_CLOSE.failed, `Mac Chrome tab: ${error.message}`);
      });
    }).finally(() => {
      this.showing -= 1;
    });
  }

  async selectTab(id) {
    if (typeof id !== "string" || !this.ownsTab(id)) {
      this.failTabAction("select_tab", typeof id === "string" ? id : null, "That tab is gone.");
      return;
    }
    // Against the latest pick, not the shown tab: a switch still under way is about to change it.
    if (id !== (this.requestedTarget ?? this.targetId)) await this.switchTo(id);
  }

  async newTab(message) {
    const requestId =
      typeof message.request_id === "string" && REQUEST_ID_RE.test(message.request_id)
        ? message.request_id
        : null;
    // A request asked again on this connection opens no second tab, even while the first opens.
    const { opened, failed, pending } = this.requests;
    if (requestId && (opened.has(requestId) || failed.has(requestId) || pending.has(requestId))) {
      void this.sendState();
      return;
    }
    if (requestId) pending.add(requestId);
    const url = message.url === undefined ? BLANK_URL : viewerNavigableUrl(message.url);
    try {
      if (url === null) throw new Error("Only http and https pages open here.");
      // Tabs open blank and then load the page, like a typed address. The load is the request's
      // own: a later pick may show another tab first, and this one still gets its page.
      const targetId = await this.tabs.openTab(this.sessionId);
      if (requestId) this.remember(this.requests.opened, requestId, targetId);
      await this.switchTo(targetId);
      if (url !== BLANK_URL) await this.navigateTab(targetId, url);
    } catch (error) {
      if (requestId) this.remember(this.requests.failed, requestId);
      this.failTabAction("new_tab", null, `The tab couldn't open: ${error.message}`);
      void this.sendState();
    } finally {
      if (requestId) pending.delete(requestId);
    }
  }

  /** Load `url` in the session's tab `targetId`, through the shown page or a session of its own. */
  async navigateTab(targetId, url) {
    if (this.targetId === targetId && this.page) {
      await this.cdp("Page.navigate", { url });
      return;
    }
    const page = await this.connection.attachToTarget(targetId);
    try {
      await page.sendCommand("Page.navigate", { url });
    } finally {
      await page.detach().catch(() => {});
    }
  }

  remember(collection, requestId, targetId) {
    if (collection.size >= MAX_TAB_REQUESTS) {
      collection.delete(collection.keys().next().value);
    }
    if (collection instanceof Map) collection.set(requestId, targetId);
    else collection.add(requestId);
  }

  async closeTab(id) {
    if (typeof id !== "string" || !this.ownsTab(id)) {
      this.failTabAction("close_tab", typeof id === "string" ? id : null, "That tab is gone.");
      return;
    }
    try {
      await this.tabs.closeTab(this.sessionId, id);
    } catch (error) {
      this.failTabAction("close_tab", id, `The tab couldn't close: ${error.message}`);
      return;
    }
    if (id === this.targetId) await this.showAnother().catch(() => {});
    else void this.sendState();
  }

  /**
   * Show another tab in place of one that went. A close, the tab list's change and the page's
   * detach all ask for this; they share one switch rather than reattaching three times.
   */
  showAnother() {
    if (this.replacing) return this.replacing;
    const gone = this.targetId;
    this.showing += 1;
    this.replacing = (async () => {
      const remaining = tabIdsOf(this.tabs.sessionTabs(this.sessionId)).filter((id) => id !== gone);
      const next = remaining[0] ?? (await this.tabs.ensureSessionTab(this.sessionId));
      await this.switchTo(next);
    })().finally(() => {
      this.showing -= 1;
      this.replacing = null;
    });
    return this.replacing;
  }

  tabsChanged() {
    if (this.closed) return;
    // An agent may have closed the shown tab; else only the list changed.
    if (this.targetId && !this.ownsTab(this.targetId)) {
      void this.showAnother().catch((error) =>
        this.close(VIEWER_CLOSE.failed, `Mac Chrome tab: ${error.message}`),
      );
      return;
    }
    void this.sendState();
    // An agent that opened or picked another tab is followed, unless this viewer is switching.
    if (this.showing > 0) return;
    void Promise.resolve(this.tabs.agentTab(this.sessionId))
      .then((wanted) => {
        if (
          !this.closed &&
          this.showing === 0 &&
          wanted !== this.targetId &&
          this.ownsTab(wanted)
        ) {
          return this.switchTo(wanted);
        }
        return null;
      })
      .catch(() => {});
  }

  /** Say something about the page in a notice, as the runner's viewer does. */
  notice(message) {
    this.sendJson({ type: "notice", message });
  }

  pageDetached(reason) {
    if (this.closed) return;
    this.page = null;
    this.stopScreencastState();
    if (reason === "chrome_exited") {
      this.close(VIEWER_CLOSE.failed, "Mac Chrome exited");
      return;
    }
    void this.showAnother().catch((error) =>
      this.close(VIEWER_CLOSE.failed, `Mac Chrome tab: ${error.message}`),
    );
  }

  receive(data) {
    if (this.closed || typeof data !== "string" || data.length > 2 * MAX_INSERT_TEXT_BYTES) return;
    let message;
    try {
      message = JSON.parse(data);
    } catch {
      return;
    }
    if (message === null || typeof message !== "object") return;
    this.handle(message);
  }

  handle(message) {
    switch (message.type) {
      case "frame_ack":
        if (Number.isSafeInteger(message.seq)) this.ackThrough(message.seq);
        return;
      case "resize":
        this.resize(message);
        return;
      case "mouse": {
        const params = mouseEventParams(message);
        if (params) void this.input.mouse(params);
        return;
      }
      case "key": {
        const params = keyEventParams(message);
        if (params) void this.input.key(params);
        return;
      }
      case "text": {
        const params = insertTextParams(message);
        if (params) void this.input.text(params);
        return;
      }
      case "navigate": {
        const url = viewerNavigableUrl(message.url);
        if (url) this.cdp("Page.navigate", { url }).catch(() => {});
        return;
      }
      case "back":
        this.navigateHistory(-1).catch(() => {});
        return;
      case "forward":
        this.navigateHistory(1).catch(() => {});
        return;
      case "reload":
        this.cdp("Page.reload").catch(() => {});
        return;
      case "select_tab":
        void this.selectTab(message.id);
        return;
      case "new_tab":
        void this.newTab(message);
        return;
      case "close_tab":
        void this.closeTab(message.id);
        return;
      default:
    }
  }

  /** Stop streaming; tells the pane why, unless the pane itself closed the port. */
  close(code = VIEWER_CLOSE.normal, reason = "") {
    if (this.closed) return;
    this.post({ macChromeClose: true, code, reason });
    this.closed = true;
    clearInterval(this.ackTimer);
    clearInterval(this.wallTimer);
    this.connection.off("close", this.onConnectionClose);
    this.connection.off("event", this.onBrowserEvent);
    this.tabs.off?.("changed", this.onTabsChanged);
    try {
      this.port.close();
    } catch {
      /* already closed */
    }
    const page = this.page;
    this.page = null;
    if (page) {
      page.off("message", this.onPageMessage);
      page.off("detach", this.onPageDetach);
      page.sendCommand("Page.stopScreencast").catch(() => {});
      page.detach().catch(() => {});
    }
    this.emit("closed", code, reason);
  }
}

/** Attach a local view of the session's tabs to `port` (a MessagePortMain); resolves once streaming. */
async function attachMacChromeViewer(options) {
  const viewer = new MacChromeViewer(options);
  try {
    return await viewer.start();
  } catch (error) {
    viewer.close(VIEWER_CLOSE.failed, error.message);
    throw error;
  }
}

module.exports = {
  ACK_TIMEOUT_MS,
  MAX_INPUTS_IN_FLIGHT,
  MacChromeViewer,
  VIEWER_CLOSE,
  VIEWER_INPUT_METHODS,
  VIEWER_JPEG_QUALITY,
  ViewerInputCoalescer,
  attachMacChromeViewer,
  clampViewport,
  encodeFrame,
  keyEventParams,
  mouseEventParams,
  viewerNavigableUrl,
};
