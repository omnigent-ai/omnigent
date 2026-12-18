// Tests for src/macChromeViewer.js, run with `node --test`: the Chrome browser
// tab's local view of a Mac Chrome over a MessagePort. Chrome is an in-process
// fake behind a real CdpConnection, so page sessions route as they do over the pipe.

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");

const { CdpConnection } = require("../src/macChromeCdp");
const {
  ACK_TIMEOUT_MS,
  VIEWER_CLOSE,
  VIEWER_INPUT_METHODS,
  attachMacChromeViewer,
  keyEventParams,
  mouseEventParams,
} = require("../src/macChromeViewer");

const TAB_A = "A".repeat(32);
const TAB_B = "B".repeat(32);
const JPEG = Buffer.from("jpeg-bytes").toString("base64");

/** A Chrome that answers what the viewer asks; `hold(method)` keeps that method's replies until `release`. */
function fakeChrome() {
  const commands = [];
  const held = new Map();
  let nextSession = 1;
  let onMessage = () => {};
  let onClose = () => {};
  const sessionsByTarget = new Map();
  const titles = { [TAB_A]: "Page A", [TAB_B]: "Page B" };
  const transport = {
    send(text) {
      const message = JSON.parse(text);
      commands.push(message);
      const result = answer(message);
      const deliver = () => onMessage(JSON.stringify({ id: message.id, result }));
      if (held.has(message.method)) held.get(message.method).push(deliver);
      else queueMicrotask(deliver);
    },
    close() {},
    onMessage: (listener) => {
      onMessage = listener;
    },
    onClose: (listener) => {
      onClose = listener;
    },
  };
  function answer({ method, params, sessionId }) {
    switch (method) {
      case "Target.attachToTarget": {
        const session = `S${nextSession++}`;
        sessionsByTarget.set(params.targetId, session);
        return { sessionId: session };
      }
      case "Target.getTargets":
        return {
          targetInfos: Object.entries(titles).map(([targetId, title]) => ({
            targetId,
            type: "page",
            title,
            url: `https://${title.replace(" ", "-").toLowerCase()}.example/`,
          })),
        };
      case "Page.getNavigationHistory": {
        const target = [...sessionsByTarget].find(([, session]) => session === sessionId)?.[0];
        return {
          currentIndex: 0,
          entries: [{ id: 1, url: `https://${target}.example/`, title: titles[target] }],
        };
      }
      case "Page.getLayoutMetrics":
        return { cssVisualViewport: { clientWidth: 640, clientHeight: 480 } };
      case "Page.captureScreenshot":
        return { data: JPEG };
      default:
        return {};
    }
  }
  return {
    connection: new CdpConnection(transport),
    commands,
    sent: (method) => commands.filter((command) => command.method === method),
    sessionOf: (targetId) => sessionsByTarget.get(targetId),
    event: (method, params, sessionId) =>
      onMessage(JSON.stringify({ method, params, ...(sessionId && { sessionId }) })),
    hold: (method) => held.set(method, []),
    release(method) {
      const waiting = held.get(method) ?? [];
      held.delete(method);
      for (const deliver of waiting) deliver();
    },
    exit: () => onClose("chrome_exited"),
  };
}

/** The session's tab ownership, as `macChromeTabs.js` keeps it. */
function fakeTabs(owned = [TAB_A, TAB_B]) {
  const tabs = new EventEmitter();
  tabs.owned = [...owned];
  tabs.shown = null;
  tabs.opened = [];
  tabs.closed = [];
  tabs.sessionTabs = () => tabs.owned.map((targetId) => ({ targetId, openedByPage: false }));
  tabs.ensureSessionTab = async () => {
    if (tabs.owned.length === 0) tabs.owned.push("C".repeat(32));
    return tabs.owned[0];
  };
  tabs.openTab = async () => {
    tabs.opened.push("about:blank");
    tabs.owned.push(TAB_B);
    return TAB_B;
  };
  tabs.closeTab = async (_sessionId, targetId) => {
    tabs.closed.push(targetId);
    tabs.owned = tabs.owned.filter((id) => id !== targetId);
  };
  tabs.setShownTab = (_sessionId, targetId) => {
    tabs.shown = targetId;
  };
  tabs.shownTab = () => tabs.shown;
  return tabs;
}

/** A MessagePortMain: `posted` holds what the viewer sent, `send` delivers a pane message. */
function fakePort() {
  const port = new EventEmitter();
  port.posted = [];
  port.closed = false;
  port.postMessage = (data) => port.posted.push(data);
  port.start = () => {};
  port.close = () => {
    port.closed = true;
  };
  port.send = (message) => port.emit("message", { data: JSON.stringify(message) });
  port.json = () =>
    port.posted.filter((data) => typeof data === "string").map((data) => JSON.parse(data));
  port.frames = () => port.posted.filter((data) => data instanceof ArrayBuffer);
  return port;
}

const settle = async (rounds = 8) => {
  for (let round = 0; round < rounds; round += 1) {
    // oxlint-disable-next-line no-await-in-loop -- each round lets one hop of replies land
    await new Promise((resolve) => {
      setImmediate(resolve);
    });
  }
};

async function attached({ tabs = fakeTabs(), now } = {}) {
  const chrome = fakeChrome();
  const port = fakePort();
  const viewer = await attachMacChromeViewer({
    connection: chrome.connection,
    tabs,
    sessionId: "conv_1",
    port,
    ...(now && { now }),
  });
  await settle();
  return { chrome, port, tabs, viewer };
}

function frameHeader(buffer) {
  const view = new DataView(buffer);
  const length = view.getUint32(0, false);
  return JSON.parse(Buffer.from(buffer, 4, length).toString("utf8"));
}

describe("macChromeViewer attach", () => {
  it("shows the session's tab, says ready with tab controls, and sends a still at once", async () => {
    const { chrome, port } = await attached();
    const [ready] = port.json().filter((message) => message.type === "ready");
    assert.deepEqual(ready, {
      type: "ready",
      read_only: false,
      tab_controls: true,
      tab_requests: true,
      design_ops: [],
    });
    assert.ok(
      port.json().some((message) => message.type === "profile" && message.status === "ready"),
    );
    const state = port.json().find((message) => message.type === "state");
    assert.equal(state.tab_id, TAB_A);
    assert.deepEqual(
      state.tabs.map((tab) => tab.id),
      [TAB_A, TAB_B],
    );
    assert.deepEqual(chrome.sent("Target.activateTarget")[0].params, { targetId: TAB_A });
    assert.deepEqual(chrome.sent("Page.startScreencast")[0].params, {
      format: "jpeg",
      quality: 85,
      everyNthFrame: 1,
    });
    const [still] = port.frames();
    assert.deepEqual(frameHeader(still), { seq: 1, width: 640, height: 480 });
  });

  it("opens a blank tab for a session that has none", async () => {
    const tabs = fakeTabs([]);
    const { chrome } = await attached({ tabs });
    assert.equal(chrome.sent("Target.attachToTarget")[0].params.targetId, "C".repeat(32));
  });
});

describe("macChromeViewer frame pacing", () => {
  it("acks Chrome's frames only through the one the pane drew", async () => {
    const { chrome, port } = await attached();
    const session = chrome.sessionOf(TAB_A);
    for (const ackId of [11, 12, 13]) {
      chrome.event(
        "Page.screencastFrame",
        { data: JPEG, sessionId: ackId, metadata: { deviceWidth: 640, deviceHeight: 480 } },
        session,
      );
    }
    await settle();
    assert.equal(port.frames().length, 4);
    assert.equal(chrome.sent("Page.screencastFrameAck").length, 0);
    // The still was seq 1, so the frames are 2-4; drawing seq 3 acks the first two.
    port.send({ type: "frame_ack", seq: 3 });
    await settle();
    assert.deepEqual(
      chrome.sent("Page.screencastFrameAck").map((command) => command.params.sessionId),
      [11, 12],
    );
  });

  it("acks a frame the pane never drew once it is a second old", async () => {
    let clock = 1000;
    const { chrome, viewer } = await attached({ now: () => clock });
    chrome.event("Page.screencastFrame", { data: JPEG, sessionId: 7 }, chrome.sessionOf(TAB_A));
    await settle();
    clock += ACK_TIMEOUT_MS + 1;
    viewer.ackStale();
    await settle();
    assert.deepEqual(
      chrome.sent("Page.screencastFrameAck").map((command) => command.params.sessionId),
      [7],
    );
    viewer.close();
  });

  it("keeps the viewport at the launch's 2x and coalesces a resize storm", async () => {
    const { chrome, port } = await attached();
    const startsBefore = chrome.sent("Page.startScreencast").length;
    for (const width of [500, 600, 700, 800, 900]) {
      port.send({ type: "resize", width, height: 400, device_scale_factor: 2 });
    }
    await settle(20);
    const overrides = chrome.sent("Emulation.setDeviceMetricsOverride");
    assert.deepEqual(overrides.at(-1).params, {
      width: 900,
      height: 400,
      deviceScaleFactor: 0,
      mobile: false,
    });
    // At most one restart is queued behind the one running.
    assert.ok(chrome.sent("Page.startScreencast").length - startsBefore <= 2);
  });

  it("clamps the viewport to sane bounds", async () => {
    const { chrome, port } = await attached();
    port.send({ type: "resize", width: 10, height: 99999 });
    await settle(20);
    const [override] = chrome.sent("Emulation.setDeviceMetricsOverride");
    assert.equal(override.params.width, 200);
    assert.equal(override.params.height, 2160);
  });
});

describe("macChromeViewer input", () => {
  it("sends only the allowlisted Input methods, with checked fields", async () => {
    const { chrome, port } = await attached();
    const before = chrome.commands.length;
    port.send({ type: "mouse", event: "down", x: 10, y: 20, button: "left", buttons: 1 });
    port.send({ type: "key", event: "down", key: "a", code: "KeyA", key_code: 65, text: "a" });
    port.send({ type: "text", text: "hello" });
    // Not pane input: never reaches Chrome.
    port.send({ type: "cdp", method: "Runtime.evaluate", params: { expression: "1" } });
    port.send({ type: "mouse", event: "down", x: "10", y: 20, button: "left" });
    port.send({ type: "mouse", event: "down", x: 1e9, y: 20, button: "left" });
    port.send({ type: "mouse", event: "down", x: 1, y: 2, button: "back" });
    port.send({ type: "navigate", url: "file:///etc/passwd" });
    await settle();
    const sent = chrome.commands.slice(before).map((command) => command.method);
    assert.deepEqual(sent, [
      "Input.dispatchMouseEvent",
      "Input.dispatchKeyEvent",
      "Input.insertText",
    ]);
    assert.ok(sent.every((method) => VIEWER_INPUT_METHODS.includes(method)));
  });

  it("maps pane messages as the runner does", () => {
    assert.deepEqual(
      mouseEventParams({ event: "up", x: 1, y: 2, button: "right", buttons: 99, click_count: 9 }),
      {
        type: "mouseReleased",
        x: 1,
        y: 2,
        button: "right",
        buttons: 0,
        modifiers: 0,
        clickCount: 1,
      },
    );
    assert.equal(keyEventParams({ event: "down", key: "Enter", code: "Enter" }).type, "rawKeyDown");
    assert.equal(keyEventParams({ event: "down", key: "x".repeat(65) }).key, "");
    assert.equal(keyEventParams({ event: "press" }), null);
  });

  it("keeps one pointer move in flight, sends the newest, and sums wheel turns", async () => {
    const { chrome, port } = await attached();
    chrome.hold("Input.dispatchMouseEvent");
    const before = chrome.sent("Input.dispatchMouseEvent").length;
    for (const x of [1, 2, 3]) port.send({ type: "mouse", event: "move", x, y: 0 });
    for (const deltaY of [10, 20, 30]) {
      port.send({ type: "mouse", event: "wheel", x: 5, y: 5, delta_x: 0, delta_y: deltaY });
    }
    await settle();
    const inFlight = chrome.sent("Input.dispatchMouseEvent").slice(before);
    assert.deepEqual(
      inFlight.map((command) => [command.params.type, command.params.x, command.params.deltaY]),
      [
        ["mouseMoved", 1, undefined],
        ["mouseWheel", 5, 10],
      ],
    );
    chrome.release("Input.dispatchMouseEvent");
    await settle();
    const all = chrome.sent("Input.dispatchMouseEvent").slice(before);
    assert.deepEqual(
      all.map((command) => [command.params.type, command.params.x, command.params.deltaY]),
      [
        ["mouseMoved", 1, undefined],
        ["mouseWheel", 5, 10],
        ["mouseMoved", 3, undefined],
        ["mouseWheel", 5, 50],
      ],
    );
  });

  it("flushes waiting wheel turns before a press, and drops a waiting move", async () => {
    const { chrome, port } = await attached();
    chrome.hold("Input.dispatchMouseEvent");
    const before = chrome.sent("Input.dispatchMouseEvent").length;
    port.send({ type: "mouse", event: "move", x: 1, y: 0 });
    port.send({ type: "mouse", event: "move", x: 2, y: 0 });
    port.send({ type: "mouse", event: "wheel", x: 5, y: 5, delta_y: 10 });
    port.send({ type: "mouse", event: "wheel", x: 5, y: 5, delta_y: 15 });
    port.send({ type: "mouse", event: "down", x: 9, y: 9, button: "left", buttons: 1 });
    await settle();
    chrome.release("Input.dispatchMouseEvent");
    await settle();
    assert.deepEqual(
      chrome
        .sent("Input.dispatchMouseEvent")
        .slice(before)
        .map((command) => [command.params.type, command.params.x]),
      [
        ["mouseMoved", 1],
        ["mouseWheel", 5],
        ["mouseWheel", 5],
        ["mousePressed", 9],
      ],
    );
  });
});

describe("macChromeViewer tabs", () => {
  it("switches tabs: stops the old screencast, activates the new tab, streams it with a still", async () => {
    const { chrome, port, tabs } = await attached();
    const oldSession = chrome.sessionOf(TAB_A);
    const framesBefore = port.frames().length;
    port.send({ type: "select_tab", id: TAB_B });
    await settle(20);
    const newSession = chrome.sessionOf(TAB_B);
    assert.ok(
      chrome.sent("Page.stopScreencast").some((command) => command.sessionId === oldSession),
    );
    assert.deepEqual(chrome.sent("Target.activateTarget").at(-1).params, { targetId: TAB_B });
    assert.ok(
      chrome.sent("Page.startScreencast").some((command) => command.sessionId === newSession),
    );
    assert.equal(port.frames().length, framesBefore + 1);
    assert.equal(tabs.shown, TAB_B);
    assert.equal(
      port
        .json()
        .filter((message) => message.type === "state")
        .at(-1).tab_id,
      TAB_B,
    );
  });

  it("refuses a tab the session doesn't own", async () => {
    const { port } = await attached({ tabs: fakeTabs([TAB_A]) });
    port.send({ type: "select_tab", id: TAB_B });
    await settle();
    const notice = port.json().find((message) => message.type === "notice");
    assert.equal(notice.failed_tab_action, "select_tab");
    assert.equal(notice.tab_id, TAB_B);
  });

  it("opens one tab per request id and reports it in state", async () => {
    const { chrome, port, tabs } = await attached({ tabs: fakeTabs([TAB_A]) });
    port.send({ type: "new_tab", url: "https://example.com/", request_id: "r1" });
    await settle(20);
    port.send({ type: "new_tab", url: "https://example.com/", request_id: "r1" });
    await settle(20);
    assert.deepEqual(tabs.opened, ["about:blank"]);
    const state = port
      .json()
      .filter((message) => message.type === "state")
      .at(-1);
    assert.deepEqual(state.opened_requests, { r1: TAB_B });
    assert.equal(state.tab_id, TAB_B);
    // Opened blank, then navigated in the shown tab.
    assert.deepEqual(
      chrome.sent("Page.navigate").map((command) => [command.sessionId, command.params.url]),
      [[chrome.sessionOf(TAB_B), "https://example.com/"]],
    );
  });

  it("fails a new tab whose page isn't http(s)", async () => {
    const { port, tabs } = await attached();
    port.send({ type: "new_tab", url: "chrome://settings", request_id: "r2" });
    await settle(20);
    assert.deepEqual(tabs.opened, []);
    const state = port
      .json()
      .filter((message) => message.type === "state")
      .at(-1);
    assert.deepEqual(state.failed_requests, ["r2"]);
  });

  it("shows another of the session's tabs once the shown one closes", async () => {
    const { chrome, port, tabs } = await attached();
    port.send({ type: "close_tab", id: TAB_A });
    await settle(20);
    assert.deepEqual(tabs.closed, [TAB_A]);
    chrome.event("Target.detachedFromTarget", { sessionId: chrome.sessionOf(TAB_A) });
    await settle(20);
    assert.equal(
      port
        .json()
        .filter((message) => message.type === "state")
        .at(-1).tab_id,
      TAB_B,
    );
  });
});

describe("macChromeViewer close", () => {
  it("tells the pane when Chrome exits, so it reconnects", async () => {
    const { chrome, port } = await attached();
    chrome.exit();
    await settle();
    assert.deepEqual(port.posted.at(-1), {
      macChromeClose: true,
      code: VIEWER_CLOSE.failed,
      reason: "Mac Chrome exited",
    });
    assert.equal(port.closed, true);
  });

  it("stops the screencast and detaches when the pane closes its port", async () => {
    const { chrome, port, viewer } = await attached();
    let closedWith = null;
    viewer.once("closed", (code) => {
      closedWith = code;
    });
    port.emit("close");
    await settle();
    assert.equal(closedWith, VIEWER_CLOSE.normal);
    assert.ok(chrome.sent("Target.detachFromTarget").length > 0);
  });
});
