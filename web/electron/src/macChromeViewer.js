"use strict";

// POC: the Chrome browser tab's local view of a Mac Chrome tab. It speaks the
// runner's viewer protocol (omnigent/runner/chrome_browser.py) over an Electron
// MessagePort instead of the server's WebSocket attach: JSON strings for text
// frames, ArrayBuffers in the runner's binary frame layout for pictures.
// Speed choices follow SP2K (design §6): JPEG q85 at the launch's 2x, Chrome
// acked only after the pane has drawn a frame, a still after attach, resize and
// navigation, and the pane's own rAF move coalescing.

const QUALITY = 85;
const ACK_TIMEOUT_MS = 1000;
const MIN_VIEWPORT = 200;
const MAX_VIEWPORT_WIDTH = 3840;
const MAX_VIEWPORT_HEIGHT = 2160;
const MOUSE_EVENT_TYPES = {
  move: "mouseMoved",
  down: "mousePressed",
  up: "mouseReleased",
  wheel: "mouseWheel",
};
const MOUSE_BUTTONS = new Set(["none", "left", "middle", "right"]);

const finite = (value) =>
  typeof value === "number" && Number.isFinite(value) && Math.abs(value) <= 100000 ? value : null;
const smallInt = (value, maximum) =>
  Number.isInteger(value) && value >= 0 && value <= maximum ? value : 0;
const shortText = (value) => (typeof value === "string" && value.length <= 64 ? value : "");

/** The runner's mouse_event_params, in JS. */
function mouseEventParams(message) {
  const type = MOUSE_EVENT_TYPES[message.event];
  const x = finite(message.x);
  const y = finite(message.y);
  const button = message.button ?? "none";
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

/** The runner's key_event_params, in JS. */
function keyEventParams(message) {
  if (message.event !== "down" && message.event !== "up") return null;
  const text = shortText(message.text);
  const type = message.event === "up" ? "keyUp" : text ? "keyDown" : "rawKeyDown";
  const params = {
    type,
    key: shortText(message.key),
    code: shortText(message.code),
    windowsVirtualKeyCode: smallInt(message.key_code, 255),
    modifiers: smallInt(message.modifiers, 15),
  };
  if (type === "keyDown") params.text = text;
  return params;
}

/** `[u32 BE header length][JSON header][JPEG]`, as the runner's encode_frame. */
function encodeFrame(seq, width, height, jpeg) {
  const header = Buffer.from(JSON.stringify({ seq, width, height }), "utf8");
  const out = new Uint8Array(4 + header.length + jpeg.length);
  new DataView(out.buffer).setUint32(0, header.length, false);
  out.set(header, 4);
  out.set(jpeg, 4 + header.length);
  return out.buffer;
}

/**
 * Attach a local view of `targetId` on `connection` to `port` (a MessagePortMain).
 * Resolves with `{ close }` once the page session is attached and streaming.
 */
async function attachMacChromeViewer({ connection, targetId, port, log = () => {}, onClose }) {
  const page = await connection.attachToTarget(targetId);
  let seq = 0;
  let unacked = [];
  let viewport = null;
  let loading = false;
  let closed = false;
  let screencasting = false;
  let chain = Promise.resolve();
  const waiting = new Set();
  let statePending = false;

  const post = (data) => {
    if (closed) return;
    try {
      port.postMessage(data);
    } catch (error) {
      log(`mac chrome viewer: ${error.message}`);
    }
  };
  const sendJson = (payload) => post(JSON.stringify(payload));
  const cdp = (method, params = {}) => page.sendCommand(method, params);

  // Restart and still requests coalesce so a resize storm keeps at most one of each.
  const serially = (kind, fn) => {
    if (waiting.has(kind)) return chain;
    waiting.add(kind);
    chain = chain
      .then(() => {
        waiting.delete(kind);
        return closed ? null : fn();
      })
      .catch((error) => log(`mac chrome viewer ${kind}: ${error.message}`));
    return chain;
  };

  const ackThrough = (through) => {
    while (unacked.length > 0 && unacked[0].seq <= through) {
      const { ackId } = unacked.shift();
      stats.acks += 1;
      cdp("Page.screencastFrameAck", { sessionId: ackId }).catch(() => {});
    }
  };
  // POC: frames and acks per second, logged while frames flow.
  const stats = { frames: 0, acks: 0, bytes: 0, since: Date.now() };
  const statsTimer = setInterval(() => {
    const seconds = (Date.now() - stats.since) / 1000;
    if (stats.frames > 0) {
      log(
        `Mac Chrome viewer ${(stats.frames / seconds).toFixed(1)} fps sent, ${(stats.acks / seconds).toFixed(1)} fps drawn, ${Math.round(stats.bytes / stats.frames / 1024)} KB/frame`,
      );
    }
    Object.assign(stats, { frames: 0, acks: 0, bytes: 0, since: Date.now() });
  }, 5000);
  // A pane that never draws (hidden) must not stall Chrome for good.
  const ackTimer = setInterval(() => {
    if (unacked.length > 0 && Date.now() - unacked[0].at > ACK_TIMEOUT_MS) {
      ackThrough(unacked[0].seq);
    }
  }, ACK_TIMEOUT_MS / 2);

  const startScreencast = async () => {
    screencasting = true;
    await cdp("Page.startScreencast", { format: "jpeg", quality: QUALITY, everyNthFrame: 1 });
  };
  const restart = () =>
    serially("restart", async () => {
      screencasting = false;
      unacked = [];
      await cdp("Page.stopScreencast").catch(() => {});
      await startScreencast();
    });
  // Screencast emits only on repaint, so a still shows the page at once.
  const still = () =>
    serially("still", async () => {
      const metrics = await cdp("Page.getLayoutMetrics").catch(() => null);
      const shot = await cdp("Page.captureScreenshot", { format: "jpeg", quality: QUALITY });
      const width = Math.round(metrics?.cssVisualViewport?.clientWidth ?? viewport?.[0] ?? 0);
      const height = Math.round(metrics?.cssVisualViewport?.clientHeight ?? viewport?.[1] ?? 0);
      seq += 1;
      post(encodeFrame(seq, width, height, Buffer.from(shot.data, "base64")));
    });
  const applyViewport = async () => {
    if (!viewport) return;
    // DSF 0 keeps the launch's 2x; headless screencasts ignore an emulated scale anyway.
    await cdp("Emulation.setDeviceMetricsOverride", {
      width: viewport[0],
      height: viewport[1],
      deviceScaleFactor: 0,
      mobile: false,
    });
  };

  const sendState = async () => {
    if (statePending) return;
    statePending = true;
    try {
      const history = await cdp("Page.getNavigationHistory");
      const entries = history.entries ?? [];
      const index = history.currentIndex ?? 0;
      const current = entries[index] ?? {};
      sendJson({
        type: "state",
        url: current.url ?? "",
        title: current.title ?? "",
        can_go_back: index > 0,
        can_go_forward: index < entries.length - 1,
        loading,
        tab_id: targetId,
        opened_by_page: false,
        tabs: [{ id: targetId, title: current.title ?? "", url: current.url ?? "" }],
        opened_requests: {},
        failed_requests: [],
      });
    } catch {
      /* between documents; the next event sends state */
    } finally {
      statePending = false;
    }
  };

  let lastNavigationRestart = 0;
  page.on("message", (_event, method, params) => {
    if (closed) return;
    if (method === "Page.screencastFrame") {
      if (!screencasting) return;
      seq += 1;
      unacked.push({ seq, ackId: params.sessionId, at: Date.now() });
      const metadata = params.metadata ?? {};
      stats.frames += 1;
      stats.bytes += Math.floor((params.data?.length ?? 0) * 0.75);
      post(
        encodeFrame(
          seq,
          Math.round(metadata.deviceWidth ?? 0),
          Math.round(metadata.deviceHeight ?? 0),
          Buffer.from(params.data, "base64"),
        ),
      );
      return;
    }
    if (method === "Page.frameStartedLoading" || method === "Page.frameStoppedLoading") {
      loading = method === "Page.frameStartedLoading";
      void sendState();
    } else if (method === "Page.frameNavigated" && !params.frame?.parentId) {
      void sendState();
      // A cross-process navigation resets the surface size; reapply it, at most once a second.
      if (Date.now() - lastNavigationRestart > 1000) {
        lastNavigationRestart = Date.now();
        void applyViewport()
          .then(restart)
          .then(still)
          .catch(() => {});
      }
    } else if (method === "Page.navigatedWithinDocument" || method === "Page.loadEventFired") {
      void sendState();
    }
  });

  const navigateHistory = async (delta) => {
    const history = await cdp("Page.getNavigationHistory");
    const entry = history.entries?.[history.currentIndex + delta];
    if (entry) await cdp("Page.navigateToHistoryEntry", { entryId: entry.id });
  };

  const onMessage = (data) => {
    if (closed || typeof data !== "string") return;
    let message;
    try {
      message = JSON.parse(data);
    } catch {
      return;
    }
    switch (message?.type) {
      case "frame_ack":
        if (Number.isSafeInteger(message.seq)) ackThrough(message.seq);
        return;
      case "resize": {
        const width = finite(message.width);
        const height = finite(message.height);
        if (width === null || height === null) return;
        viewport = [
          Math.max(MIN_VIEWPORT, Math.min(MAX_VIEWPORT_WIDTH, Math.round(width))),
          Math.max(MIN_VIEWPORT, Math.min(MAX_VIEWPORT_HEIGHT, Math.round(height))),
        ];
        void applyViewport()
          .then(restart)
          .then(still)
          .catch((error) => log(`mac chrome viewer resize: ${error.message}`));
        return;
      }
      case "mouse": {
        const params = mouseEventParams(message);
        if (params) cdp("Input.dispatchMouseEvent", params).catch(() => {});
        return;
      }
      case "key": {
        const params = keyEventParams(message);
        if (params) cdp("Input.dispatchKeyEvent", params).catch(() => {});
        return;
      }
      case "text":
        if (typeof message.text === "string" && message.text.length <= 65536) {
          cdp("Input.insertText", { text: message.text }).catch(() => {});
        }
        return;
      case "navigate":
        if (typeof message.url === "string" && /^https?:\/\//i.test(message.url)) {
          cdp("Page.navigate", { url: message.url }).catch(() => {});
        }
        return;
      case "back":
        navigateHistory(-1).catch(() => {});
        return;
      case "forward":
        navigateHistory(1).catch(() => {});
        return;
      case "reload":
        cdp("Page.reload").catch(() => {});
        return;
      default:
    }
  };

  const close = (code = 1000, reason = "") => {
    if (closed) return;
    post({ macChromeClose: true, code, reason });
    closed = true;
    clearInterval(ackTimer);
    clearInterval(statsTimer);
    try {
      port.close();
    } catch {
      /* already closed */
    }
    cdp("Page.stopScreencast").catch(() => {});
    page.detach().catch(() => {});
    onClose?.();
  };

  port.on("message", (event) => onMessage(event?.data));
  port.on("close", () => close());
  page.on("detach", (_event, reason) =>
    close(reason === "target_closed" ? 1000 : 1011, `Mac Chrome ${reason}`),
  );
  port.start();

  await cdp("Page.enable");
  await connection.send("Target.activateTarget", { targetId }).catch(() => {});
  await sendState();
  sendJson({ type: "ready", read_only: false, tab_controls: false, tab_requests: false });
  await startScreencast();
  void still();
  return { close };
}

module.exports = { attachMacChromeViewer, encodeFrame, keyEventParams, mouseEventParams };
