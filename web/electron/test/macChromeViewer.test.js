// Tests for src/macChromeViewer.js, run with `node --test`: the Chrome browser
// tab's local view of a Mac Chrome over a MessagePort. Chrome is an in-process
// fake behind a real CdpConnection, so page sessions route as they do over the pipe.

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");

const { CdpConnection } = require("../src/macChromeCdp");
const { MacChromeTabs } = require("../src/macChromeTabs");
const { runStep } = require("../src/macChromeStep");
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
  // Targets Chrome refuses to attach to, as with a tab that closed meanwhile.
  const refusedAttach = new Set();
  let nextSession = 1;
  let onMessage = () => {};
  let onClose = () => {};
  const sessionsByTarget = new Map();
  const titles = { [TAB_A]: "Page A", [TAB_B]: "Page B" };
  // A tab's address, when not its own `https://<id>.example/`, and what Runtime.evaluate answers.
  const urls = {};
  const page = { evaluate: null };
  const transport = {
    send(text) {
      const message = JSON.parse(text);
      commands.push(message);
      const refused =
        message.method === "Target.attachToTarget" && refusedAttach.has(message.params.targetId);
      const result = refused ? null : answer(message);
      const reply = refused
        ? { id: message.id, error: { code: -32602, message: "No target with given id found" } }
        : { id: message.id, result };
      // As Chrome does, an attach is announced before its reply; the connection registers it then.
      const announce =
        message.method === "Target.attachToTarget" && !refused
          ? () =>
              onMessage(
                JSON.stringify({
                  method: "Target.attachedToTarget",
                  params: {
                    sessionId: result.sessionId,
                    targetInfo: { targetId: message.params.targetId, type: "page" },
                    waitingForDebugger: false,
                  },
                }),
              )
          : () => {};
      const deliver = () => {
        announce();
        onMessage(JSON.stringify(reply));
      };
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
      case "Target.createTarget": {
        const targetId = `N${String(Object.keys(titles).length).padStart(31, "0")}`;
        titles[targetId] = `Page ${targetId.slice(-1)}`;
        return { targetId };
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
          entries: [
            { id: 1, url: urls[target] ?? `https://${target}.example/`, title: titles[target] },
          ],
        };
      }
      case "Page.getLayoutMetrics":
        // Chrome reports both; the layout viewport excludes classic scrollbars, as the visual one does.
        return {
          cssLayoutViewport: { clientWidth: 640, clientHeight: 480 },
          cssVisualViewport: { clientWidth: 640, clientHeight: 480 },
        };
      case "Page.captureScreenshot":
        return { data: JPEG };
      case "Runtime.evaluate":
        return { result: { value: page.evaluate } };
      default:
        return {};
    }
  }
  return {
    connection: new CdpConnection(transport),
    commands,
    urls,
    page,
    sent: (method) => commands.filter((command) => command.method === method),
    sessionOf: (targetId) => sessionsByTarget.get(targetId),
    event: (method, params, sessionId) =>
      onMessage(JSON.stringify({ method, params, ...(sessionId && { sessionId }) })),
    hold: (method) => held.set(method, []),
    refuseAttach: (targetId) => refusedAttach.add(targetId),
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
  tabs.agentTab = async () => tabs.shown ?? tabs.owned[0] ?? tabs.ensureSessionTab();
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

const until = async (check, ms = 2000) => {
  const deadline = Date.now() + ms;
  while (!check()) {
    if (Date.now() > deadline) throw new Error("timed out");
    // oxlint-disable-next-line no-await-in-loop -- polls the viewer's own timer
    await new Promise((resolve) => {
      setTimeout(resolve, 5);
    });
  }
};

const settle = async (rounds = 8) => {
  for (let round = 0; round < rounds; round += 1) {
    // oxlint-disable-next-line no-await-in-loop -- each round lets one hop of replies land
    await new Promise((resolve) => {
      setImmediate(resolve);
    });
  }
};

async function attached({
  tabs = fakeTabs(),
  now,
  viewport,
  chrome = fakeChrome(),
  openOktaVerify,
  wallPollMs,
} = {}) {
  const port = fakePort();
  const viewer = await attachMacChromeViewer({
    connection: chrome.connection,
    tabs,
    sessionId: "conv_1",
    port,
    ...(now && { now }),
    ...(viewport && { viewport }),
    ...(openOktaVerify && { openOktaVerify }),
    ...(wallPollMs && { wallPollMs }),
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
    const chrome = fakeChrome();
    const tabs = new MacChromeTabs(chrome.connection);
    await tabs.start();
    const { port } = await attached({ tabs, chrome });
    const [created] = tabs.sessionTabs("conv_1").map((tab) => tab.targetId ?? tab);
    assert.ok(created);
    assert.equal(chrome.sent("Target.attachToTarget")[0].params.targetId, created);
    assert.equal(
      port
        .json()
        .filter((message) => message.type === "state")
        .at(-1).tab_id,
      created,
    );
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
    // Sizes past sane bounds are clamped.
    port.send({ type: "resize", width: 10, height: 99999 });
    await settle(20);
    const clamped = chrome.sent("Emulation.setDeviceMetricsOverride").at(-1).params;
    assert.deepEqual([clamped.width, clamped.height], [200, 2160]);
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
    // Mapped as the runner maps them: a release has no buttons held and one click.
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
  });

  it("runs Mac editing commands for Cmd and Option chords", () => {
    assert.deepEqual(
      keyEventParams({ event: "down", key: "a", code: "KeyA", modifiers: 4, text: "a" }),
      {
        type: "rawKeyDown",
        key: "a",
        code: "KeyA",
        windowsVirtualKeyCode: 0,
        modifiers: 4,
        commands: ["selectAll"],
      },
    );
    assert.deepEqual(
      keyEventParams({ event: "down", key: "Z", code: "KeyZ", modifiers: 12 }).commands,
      ["redo"],
    );
    assert.deepEqual(
      keyEventParams({ event: "down", key: "ArrowLeft", code: "ArrowLeft", modifiers: 1 }).commands,
      ["moveWordLeft"],
    );
    assert.equal(keyEventParams({ event: "up", key: "a", modifiers: 4 }).commands, undefined);
    // Cut and copy would go to headless Chrome's own clipboard, not the Mac's.
    for (const key of ["c", "x"]) {
      assert.equal(keyEventParams({ event: "down", key, modifiers: 4 }).commands, undefined);
    }
    assert.equal(
      keyEventParams({ event: "down", key: "a", modifiers: 0, text: "a" }).commands,
      undefined,
    );
    assert.equal(keyEventParams({ event: "down", key: "Enter", code: "Enter" }).type, "rawKeyDown");
    assert.equal(keyEventParams({ event: "down", key: "x".repeat(65) }).key, "");
    assert.equal(keyEventParams({ event: "press" }), null);
  });

  it("always sends a release, even with the input cap reached", async () => {
    const { chrome, port } = await attached();
    chrome.hold("Input.dispatchMouseEvent");
    chrome.hold("Input.dispatchKeyEvent");
    for (let index = 0; index < 70; index += 1) {
      port.send({ type: "key", event: "down", key: "a", code: "KeyA", text: "a" });
    }
    port.send({ type: "key", event: "up", key: "a", code: "KeyA" });
    port.send({ type: "mouse", event: "up", x: 1, y: 1, button: "left" });
    await settle();
    const keys = chrome.sent("Input.dispatchKeyEvent");
    assert.equal(keys.length, 65);
    assert.equal(keys.at(-1).params.type, "keyUp");
    assert.equal(chrome.sent("Input.dispatchMouseEvent").at(-1).params.type, "mouseReleased");
    chrome.release("Input.dispatchKeyEvent");
    chrome.release("Input.dispatchMouseEvent");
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

  it("ends on the latest pick when the user picks again while a switch is under way", async () => {
    const { chrome, port, tabs } = await attached();
    chrome.hold("Page.stopScreencast");
    port.send({ type: "select_tab", id: TAB_B });
    await settle();
    // Back to A before the switch to B has left A.
    port.send({ type: "select_tab", id: TAB_A });
    await settle();
    chrome.release("Page.stopScreencast");
    await settle(40);
    chrome.release("Page.stopScreencast");
    await settle(40);
    assert.equal(tabs.shown, TAB_A);
    assert.deepEqual(chrome.sent("Target.activateTarget").at(-1).params, { targetId: TAB_A });
    assert.equal(
      port
        .json()
        .filter((message) => message.type === "state")
        .at(-1).tab_id,
      TAB_A,
    );
  });

  it("still loads a new tab's page when a later pick shows another tab first", async () => {
    const { chrome, port, tabs } = await attached({ tabs: fakeTabs([TAB_A]) });
    // A resize is under way, so the new tab's switch waits behind it.
    chrome.hold("Emulation.setDeviceMetricsOverride");
    port.send({ type: "resize", width: 900, height: 600 });
    await settle();
    port.send({ type: "new_tab", url: "https://example.com/new", request_id: "r1" });
    await settle();
    port.send({ type: "select_tab", id: TAB_A });
    await settle();
    chrome.release("Emulation.setDeviceMetricsOverride");
    await settle(40);
    chrome.release("Emulation.setDeviceMetricsOverride");
    await settle(40);
    assert.equal(tabs.shown, TAB_A);
    // The new tab got its page in a session of its own, though it isn't shown.
    const [navigate] = chrome.sent("Page.navigate");
    assert.equal(navigate.params.url, "https://example.com/new");
    assert.equal(navigate.sessionId, chrome.sessionOf(TAB_B));
    const state = port
      .json()
      .filter((message) => message.type === "state")
      .at(-1);
    assert.deepEqual([state.tab_id, state.opened_requests], [TAB_A, { r1: TAB_B }]);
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
    const tabs = fakeTabs([TAB_A]);
    // The first request's tab is still opening when the same request comes again.
    let finishOpening;
    const opening = new Promise((resolve) => {
      finishOpening = resolve;
    });
    const openTab = tabs.openTab;
    tabs.openTab = async (...args) => {
      await opening;
      return openTab(...args);
    };
    const { chrome, port } = await attached({ tabs });
    port.send({ type: "new_tab", url: "https://example.com/", request_id: "r1" });
    port.send({ type: "new_tab", url: "https://example.com/", request_id: "r1" });
    await settle();
    finishOpening();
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
});

describe("macChromeViewer with the real tab ownership", () => {
  it("shows the tab the agent works in, and leaves the agent there", async () => {
    const chrome = fakeChrome();
    const tabs = new MacChromeTabs(chrome.connection);
    await tabs.start();
    const first = await tabs.ensureSessionTab("conv_1");
    const second = await tabs.openTab("conv_1");
    tabs.markUsed("conv_1", second);
    assert.notEqual(first, second);
    const { port } = await attached({ tabs, chrome });
    assert.equal(
      port
        .json()
        .filter((message) => message.type === "state")
        .at(-1).tab_id,
      second,
    );
    assert.equal(await tabs.agentTab("conv_1"), second);
  });
});

describe("macChromeViewer following the agent", () => {
  it("switches to the tab the agent picks", async () => {
    const chrome = fakeChrome();
    const tabs = new MacChromeTabs(chrome.connection);
    await tabs.start();
    const first = await tabs.ensureSessionTab("conv_1");
    const { port } = await attached({ tabs, chrome });
    assert.equal(
      port
        .json()
        .filter((message) => message.type === "state")
        .at(-1).tab_id,
      first,
    );
    // The agent opens a tab and works there (macChromeAgent.js's choose()).
    const second = await tabs.openTab("conv_1");
    tabs.setShownTab("conv_1", second);
    tabs.markUsed("conv_1", second);
    await settle(30);
    assert.equal(
      port
        .json()
        .filter((message) => message.type === "state")
        .at(-1).tab_id,
      second,
    );
    assert.deepEqual(chrome.sent("Target.activateTarget").at(-1).params, { targetId: second });
  });

  it("follows an agent's tab pick even once that step's guard refuses", async () => {
    const chrome = fakeChrome();
    const tabs = new MacChromeTabs(chrome.connection);
    await tabs.start();
    await tabs.ensureSessionTab("conv_1");
    const { port } = await attached({ tabs, chrome });
    const second = await tabs.openTab("conv_1");
    // The agent's step picks the tab, then its grant is revoked before the view has switched.
    let revoked = false;
    runStep(
      () => (revoked ? "revoked" : null),
      () => {
        tabs.setShownTab("conv_1", second);
        revoked = true;
      },
    );
    await settle(30);
    assert.equal(port.closed, false);
    assert.equal(
      port
        .json()
        .filter((message) => message.type === "state")
        .at(-1).tab_id,
      second,
    );
    assert.ok(
      chrome.sent("Page.startScreencast").some((c) => c.sessionId === chrome.sessionOf(second)),
    );
  });

  it("keeps the user's own tab pick while it is under way", async () => {
    const chrome = fakeChrome();
    const tabs = new MacChromeTabs(chrome.connection);
    await tabs.start();
    const first = await tabs.ensureSessionTab("conv_1");
    const second = await tabs.openTab("conv_1");
    tabs.setShownTab("conv_1", first);
    const { port } = await attached({ tabs, chrome });
    port.send({ type: "select_tab", id: second });
    // Something else changes the session's tabs before the pick lands.
    tabs.emit("changed", "conv_1");
    await settle(30);
    assert.equal(
      port
        .json()
        .filter((message) => message.type === "state")
        .at(-1).tab_id,
      second,
    );
    assert.equal(await tabs.agentTab("conv_1"), second);
  });
});

describe("macChromeViewer layout", () => {
  it("lays the page out at the pane's size before the first picture", async () => {
    const { chrome, port } = await attached({ viewport: { width: 700, height: 500 } });
    const override = chrome.commands.findIndex(
      (command) => command.method === "Emulation.setDeviceMetricsOverride",
    );
    const firstStart = chrome.commands.findIndex(
      (command) => command.method === "Page.startScreencast",
    );
    assert.ok(override !== -1 && override < firstStart);
    assert.deepEqual(chrome.commands[override].params, {
      width: 700,
      height: 500,
      deviceScaleFactor: 0,
      mobile: false,
    });
    // The pane's resize at ready repeats that size, which restarts nothing.
    port.send({ type: "resize", width: 700, height: 500, device_scale_factor: 2 });
    await settle(20);
    assert.equal(chrome.sent("Page.startScreencast").length, 1);
  });

  it("re-applies the viewport on navigation without restarting the screencast", async () => {
    const { chrome } = await attached({ viewport: { width: 700, height: 500 } });
    for (let round = 0; round < 2; round += 1) {
      chrome.event("Page.frameNavigated", { frame: { id: "F" } }, chrome.sessionOf(TAB_A));
      // oxlint-disable-next-line no-await-in-loop -- one navigation after the other, as a redirect chain
      await settle();
    }
    assert.equal(chrome.sent("Emulation.setDeviceMetricsOverride").length, 3);
    assert.equal(chrome.sent("Page.startScreencast").length, 1);
  });

  it("sizes a still as the screencast's frames, scrollbars included", async () => {
    const { chrome, port, viewer } = await attached();
    chrome.event(
      "Page.screencastFrame",
      { data: JPEG, sessionId: 1, metadata: { deviceWidth: 655, deviceHeight: 480 } },
      chrome.sessionOf(TAB_A),
    );
    await settle();
    await viewer.still();
    await settle();
    assert.deepEqual(frameHeader(port.frames().at(-1)), { seq: 3, width: 655, height: 480 });
  });

  it("sends state again when the tabs change during a read", async () => {
    const { chrome, port, tabs } = await attached();
    const before = port.json().filter((message) => message.type === "state").length;
    chrome.hold("Target.getTargets");
    tabs.emit("changed", "conv_1");
    tabs.emit("changed", "conv_1");
    await settle();
    chrome.release("Target.getTargets");
    await settle(20);
    assert.equal(port.json().filter((message) => message.type === "state").length, before + 2);
  });
});

describe("macChromeViewer recovering from a lost tab", () => {
  it("closes for the pane to reattach when a tab can't be shown", async () => {
    const { chrome, port } = await attached();
    chrome.refuseAttach(TAB_B);
    port.send({ type: "select_tab", id: TAB_B });
    await settle(20);
    assert.equal(port.posted.at(-1).macChromeClose, true);
    assert.equal(port.posted.at(-1).code, VIEWER_CLOSE.failed);
    assert.equal(port.closed, true);
  });

  it("shows another tab once when the shown one closes, however many say so", async () => {
    const chrome = fakeChrome();
    const tabs = new MacChromeTabs(chrome.connection);
    await tabs.start();
    const first = await tabs.ensureSessionTab("conv_1");
    const second = await tabs.openTab("conv_1");
    tabs.setShownTab("conv_1", first);
    const { port } = await attached({ tabs, chrome });
    const attachesOf = (targetId) =>
      chrome.sent("Target.attachToTarget").filter((command) => command.params.targetId === targetId)
        .length;
    // The close, the tab list's change and the page's detach each ask for another tab.
    port.send({ type: "close_tab", id: first });
    await settle(5);
    chrome.event("Target.detachedFromTarget", { sessionId: chrome.sessionOf(first) });
    await settle(30);
    assert.equal(attachesOf(second), 1);
    assert.equal(
      port
        .json()
        .filter((message) => message.type === "state")
        .at(-1).tab_id,
      second,
    );
  });
});

describe("macChromeViewer notices", () => {
  it("answers a page's dialog, which a screencast can't show, and says so", async () => {
    const { chrome, port } = await attached();
    const session = chrome.sessionOf(TAB_A);
    chrome.event("Page.javascriptDialogOpening", { type: "alert", message: "hi" }, session);
    chrome.event("Page.javascriptDialogOpening", { type: "confirm", message: "sure?" }, session);
    await settle();
    assert.deepEqual(
      chrome.sent("Page.handleJavaScriptDialog").map((command) => command.params.accept),
      [true, false],
    );
    assert.deepEqual(
      port
        .json()
        .filter((message) => message.type === "notice")
        .map((message) => message.message),
      [
        "The page opened a dialog (alert), which was accepted.",
        "The page opened a dialog (confirm), which was dismissed.",
      ],
    );
  });

  it("says when the shown page's download was blocked, its frames' too, and no other tab's", async () => {
    const { chrome, port } = await attached();
    chrome.event(
      "Page.frameAttached",
      { frameId: "CHILD_A", parentFrameId: TAB_A },
      chrome.sessionOf(TAB_A),
    );
    await settle();
    const notices = () =>
      port
        .json()
        .filter((message) => message.type === "notice")
        .map((message) => message.message);
    const rows = [
      [TAB_B, 0],
      ["CHILD_OF_B", 0],
      [TAB_A, 1],
      ["CHILD_A", 1],
    ];
    for (const [frameId, more] of rows) {
      const before = notices().length;
      chrome.event("Browser.downloadWillBegin", { frameId, guid: frameId });
      // oxlint-disable-next-line no-await-in-loop -- one download at a time
      await settle();
      assert.equal(notices().length - before, more, frameId);
    }
    assert.equal(notices()[0], "The page tried to download a file; the desktop blocked it.");
  });
});

describe("macChromeViewer sign-ins it can't finish in the picture", () => {
  const notices = (port) =>
    port
      .json()
      .filter((message) => message.type === "notice")
      .map((message) => message.message);

  it("hands the shown page's Okta Verify link to this Mac, and no other link", async () => {
    const asked = [];
    const { chrome, port, viewer } = await attached({
      openOktaVerify: async (url) => {
        asked.push(url);
        return "opened";
      },
    });
    const session = chrome.sessionOf(TAB_A);
    const link = "com-okta-authenticator:/deviceChallenge?challengeRequest=abc";
    for (const url of ["zoommtg://zoom.us/join", "https://example.com/next", link]) {
      chrome.event(
        "Page.frameRequestedNavigation",
        { url, reason: "initialFrameNavigation" },
        session,
      );
    }
    await settle();
    assert.deepEqual(asked, [link]);
    assert.deepEqual(notices(port), ["Opening Okta Verify on this Mac…"]);
    viewer.close();
  });

  it("tells the pane when an Okta page refuses this Chrome profile, and when it stops", async () => {
    const chrome = fakeChrome();
    chrome.urls[TAB_A] = "https://example.okta.com/oauth2/v1/authorize?x=1";
    chrome.page.evaluate = "managed_profile";
    const { port, viewer } = await attached({ chrome, wallPollMs: 5 });
    const walls = () => port.json().filter((message) => message.type === "sign_in_wall");
    await until(() => walls().length === 1);
    chrome.page.evaluate = null;
    await until(() => walls().length === 2);
    assert.deepEqual(
      walls().map((message) => message.reason),
      ["managed_profile", null],
    );
    const [evaluate] = chrome.sent("Runtime.evaluate");
    assert.equal(evaluate.params.returnByValue, true);
    viewer.close();
  });

  it("never reads a page off the walls' sites", async () => {
    const { chrome, port, viewer } = await attached({ wallPollMs: 5 });
    await new Promise((resolve) => {
      setTimeout(resolve, 50);
    });
    assert.deepEqual(chrome.sent("Runtime.evaluate"), []);
    assert.deepEqual(
      port.json().filter((message) => message.type === "sign_in_wall"),
      [],
    );
    viewer.close();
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
