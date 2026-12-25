// Tests for src/macChromeCdp.js, run with `node --test`: pipe framing, command
// and reply matching, and event routing to flattened page sessions, over
// in-memory streams standing in for Chrome's fds 3/4.

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");
const { PassThrough } = require("node:stream");

const {
  CdpConnection,
  CdpError,
  PAGE_SESSION_GONE_ERROR,
  createPipeTransport,
} = require("../src/macChromeCdp");

/** A connection whose Chrome side is `chrome`: `sent()` parses what the app wrote, `write` feeds bytes back. */
function pipePair(options = {}) {
  const toChrome = new PassThrough(options.toChrome);
  const fromChrome = new PassThrough();
  const written = [];
  // `reading: false` stands in for a Chrome that stopped reading its pipe.
  if (options.reading !== false) toChrome.on("data", (chunk) => written.push(chunk));
  const transport = createPipeTransport({
    writable: toChrome,
    readable: fromChrome,
    ...options.transport,
  });
  const connection = new CdpConnection(transport, options.connection);
  const chrome = {
    sent: () =>
      Buffer.concat(written)
        .toString("utf8")
        .split("\0")
        .filter(Boolean)
        .map((text) => JSON.parse(text)),
    raw: () => Buffer.concat(written),
    write: (data) => fromChrome.write(data),
    send: (message) => fromChrome.write(`${JSON.stringify(message)}\0`),
    end: () => fromChrome.end(),
  };
  return { connection, transport, chrome, toChrome, fromChrome };
}

const tick = () =>
  new Promise((resolve) => {
    setImmediate(resolve);
  });

describe("macChromeCdp — pipe framing", () => {
  it("writes each command as one NUL-terminated JSON message with increasing ids", async () => {
    const { connection, chrome } = pipePair();
    connection.send("Browser.getVersion").catch(() => {});
    connection.send("Page.navigate", { url: "about:blank" }, { sessionId: "S" }).catch(() => {});
    await tick();
    const raw = chrome.raw().toString("utf8");
    assert.equal(raw.split("\0").length, 3, "two messages, each ended by NUL");
    assert.ok(raw.endsWith("\0"));
    assert.deepEqual(chrome.sent(), [
      { id: 1, method: "Browser.getVersion", params: {} },
      { id: 2, method: "Page.navigate", params: { url: "about:blank" }, sessionId: "S" },
    ]);
    connection.close();
  });

  it("parses several messages in one chunk and one message across chunks", async () => {
    const { connection, chrome } = pipePair();
    const first = connection.send("A");
    const second = connection.send("B");
    const third = connection.send("C");
    const text = `${JSON.stringify({ id: 1, result: { n: 1 } })}\0${JSON.stringify({ id: 2, result: { n: 2 } })}\0${JSON.stringify({ id: 3, result: { word: "naïve ✓" } })}\0`;
    const bytes = Buffer.from(text, "utf8");
    // Cut inside the last reply's multi-byte "✓".
    const cut = bytes.lastIndexOf(Buffer.from("✓", "utf8")) + 1;
    chrome.write(bytes.subarray(0, cut));
    await tick();
    chrome.write(bytes.subarray(cut, cut + 1));
    await tick();
    chrome.write(bytes.subarray(cut + 1));
    assert.deepEqual(await first, { n: 1 });
    assert.deepEqual(await second, { n: 2 });
    assert.deepEqual(await third, { word: "naïve ✓" });
    connection.close();
  });

  it("closes, failing pending commands, when a message outgrows the cap", async () => {
    const { connection, chrome } = pipePair({ transport: { maxMessageBytes: 16 } });
    const pending = connection.send("Big");
    chrome.write("x".repeat(32));
    await assert.rejects(pending, /oversized DevTools message/);
    assert.equal(connection.closed, true);
  });

  it("ends the connection when Chrome closes its end of the pipe", async () => {
    const { connection, chrome } = pipePair();
    const closed = new Promise((resolve) => {
      connection.once("close", resolve);
    });
    const pending = connection.send("Never.answered");
    chrome.end();
    assert.match(await closed, /closed its DevTools pipe/);
    await assert.rejects(pending, /DevTools connection closed/);
    await assert.rejects(connection.send("After.close"), /DevTools connection closed/);
  });
});

describe("macChromeCdp — commands", () => {
  it("matches replies by id, whatever order they arrive in", async () => {
    const { connection, chrome } = pipePair();
    const first = connection.send("First");
    const second = connection.send("Second");
    chrome.send({ id: 2, result: { which: "second" } });
    chrome.send({ id: 1, result: { which: "first" } });
    assert.deepEqual(await first, { which: "first" });
    assert.deepEqual(await second, { which: "second" });
    connection.close();
  });

  it("tells every listener of an event, though one of them throws", async () => {
    const { connection, chrome } = pipePair();
    const heard = [];
    connection.on("event", () => {
      throw new Error("a listener's bug");
    });
    connection.on("event", (method) => heard.push(`on ${method}`));
    connection.once("event", (method) => heard.push(`once ${method}`));
    chrome.send({ method: "Page.one", params: {} });
    chrome.send({ method: "Page.two", params: {} });
    await tick();
    assert.deepEqual(heard, ["on Page.one", "once Page.one", "on Page.two"]);
    connection.close();
  });

  it("rejects a protocol error as a CdpError carrying its code and message", async () => {
    const { connection, chrome } = pipePair();
    const pending = connection.send("Nope.method");
    chrome.send({ id: 1, error: { code: -32601, message: "'Nope.method' wasn't found" } });
    const error = await pending.catch((caught) => caught);
    assert.ok(error instanceof CdpError);
    assert.equal(error.message, "'Nope.method' wasn't found");
    assert.equal(error.code, -32601);
    assert.equal(error.method, "Nope.method");
    connection.close();
  });

  it("times a command out and ignores its late reply", async () => {
    const { connection, chrome } = pipePair();
    const pending = connection.send("Slow", {}, { timeoutMs: 20 });
    await assert.rejects(pending, /Slow timed out after 20 ms/);
    chrome.send({ id: 1, result: {} });
    await tick();
    assert.equal(connection.pending.size, 0);
    connection.close();
  });

  it("ignores frames that aren't JSON objects", async () => {
    const { connection, chrome } = pipePair();
    const pending = connection.send("Ok");
    chrome.write("not json\0null\0");
    chrome.send({ id: 1, result: { fine: true } });
    assert.deepEqual(await pending, { fine: true });
    connection.close();
  });
});

describe("macChromeCdp — page sessions", () => {
  async function attached() {
    const pair = pipePair();
    const attaching = pair.connection.attachToTarget("T1");
    await tick();
    assert.deepEqual(pair.chrome.sent().at(-1).params, { targetId: "T1", flatten: true });
    // As Chrome does, the session is announced before the reply names it.
    pair.chrome.send({
      method: "Target.attachedToTarget",
      params: { sessionId: "S1", targetInfo: { targetId: "T1", type: "page" } },
    });
    pair.chrome.send({ id: 1, result: { sessionId: "S1" } });
    return { ...pair, session: await attaching };
  }

  it("sends a page session's commands with its sessionId, like webContents.debugger", async () => {
    const { connection, chrome, session } = await attached();
    assert.equal(session.isAttached(), true);
    session.attach("1.3");
    const answer = session.sendCommand("Runtime.evaluate", { expression: "1+1" });
    await tick();
    assert.deepEqual(chrome.sent().at(-1), {
      id: 2,
      method: "Runtime.evaluate",
      params: { expression: "1+1" },
      sessionId: "S1",
    });
    chrome.send({ id: 2, sessionId: "S1", result: { result: { value: 2 } } });
    assert.deepEqual(await answer, { result: { value: 2 } });
    connection.close();
  });

  it("routes events to their session with Electron's (event, method, params, sessionId) arguments", async () => {
    const { connection, chrome, session } = await attached();
    const sessionEvents = [];
    const allEvents = [];
    session.on("message", (_event, method, params, sessionId) =>
      sessionEvents.push([method, params, sessionId]),
    );
    connection.on("event", (method, _params, sessionId) => allEvents.push([method, sessionId]));
    chrome.send({ method: "Page.frameNavigated", params: { frame: { id: "F" } }, sessionId: "S1" });
    chrome.send({ method: "Page.frameNavigated", params: {}, sessionId: "OTHER" });
    chrome.send({ method: "Target.targetCreated", params: {} });
    await tick();
    // Electron's webContents.debugger gives the page's own events "" for their session.
    assert.deepEqual(sessionEvents, [["Page.frameNavigated", { frame: { id: "F" } }, ""]]);
    assert.deepEqual(allEvents, [
      ["Page.frameNavigated", "S1"],
      ["Page.frameNavigated", "OTHER"],
      ["Target.targetCreated", undefined],
    ]);
    connection.close();
  });

  it("keeps reading when a listener throws", async () => {
    const { connection, chrome, session } = await attached();
    session.on("message", () => {
      throw new Error("listener bug");
    });
    chrome.send({ method: "Page.loadEventFired", params: {}, sessionId: "S1" });
    const pending = connection.send("Still.works");
    chrome.send({ id: 2, result: { ok: true } });
    assert.deepEqual(await pending, { ok: true });
    connection.close();
  });

  it("detaches when Chrome reports the target gone, refusing later commands", async () => {
    const { connection, chrome, session } = await attached();
    const detached = new Promise((resolve) => {
      session.once("detach", (_event, reason) => resolve(reason));
    });
    chrome.send({ method: "Target.detachedFromTarget", params: { sessionId: "S1" } });
    assert.equal(await detached, "target_closed");
    assert.equal(session.isAttached(), false);
    assert.throws(() => session.attach(), new RegExp(PAGE_SESSION_GONE_ERROR));
    await assert.rejects(session.sendCommand("Page.reload"), new RegExp(PAGE_SESSION_GONE_ERROR));
    assert.equal(connection.sessions.size, 0);
    connection.close();
  });

  it("detaches every session when the connection closes", async () => {
    const { connection, session } = await attached();
    const reasons = [];
    session.on("detach", (_event, reason) => reasons.push(reason));
    connection.close();
    assert.deepEqual(reasons, ["chrome_exited"]);
  });

  it("detach() tells Chrome and stops routing", async () => {
    const { connection, chrome, session } = await attached();
    const detaching = session.detach();
    await tick();
    assert.deepEqual(chrome.sent().at(-1), {
      id: 2,
      method: "Target.detachFromTarget",
      params: { sessionId: "S1" },
    });
    chrome.send({ id: 2, result: {} });
    await detaching;
    assert.equal(session.isAttached(), false);
    connection.close();
  });
});

describe("macChromeCdp — framing edge cases", () => {
  it("delivers nothing more once a listener closes the transport on a message spanning chunks", async () => {
    const toChrome = new PassThrough();
    const fromChrome = new PassThrough();
    const transport = createPipeTransport({ writable: toChrome, readable: fromChrome });
    const received = [];
    transport.onMessage((text) => {
      received.push(text);
      transport.close();
    });
    fromChrome.write("A-first-");
    await tick();
    fromChrome.write("half\0B\0");
    await tick();
    assert.deepEqual(received, ["A-first-half"]);
  });

  it("enforces the size cap on the chunk that ends a message", async () => {
    const { connection, chrome } = pipePair({ transport: { maxMessageBytes: 16 } });
    const pending = connection.send("Big");
    chrome.write("x".repeat(10));
    await tick();
    chrome.write(`${"x".repeat(10)}\0`);
    await assert.rejects(pending, /oversized DevTools message/);
  });

  it("enforces the size cap on a whole message inside one chunk", async () => {
    const { connection, chrome } = pipePair({ transport: { maxMessageBytes: 16 } });
    const pending = connection.send("Big");
    chrome.write(`${"x".repeat(32)}\0`);
    await assert.rejects(pending, /oversized DevTools message/);
  });

  it("destroys both streams when Chrome ends the pipe", async () => {
    const { connection, chrome, toChrome, fromChrome } = pipePair();
    const closed = new Promise((resolve) => {
      connection.once("close", resolve);
    });
    chrome.end();
    await closed;
    assert.equal(toChrome.destroyed, true);
    assert.equal(fromChrome.destroyed, true);
  });

  it("fails a command instead of queuing without bound behind a Chrome that stopped reading", async () => {
    const { connection } = pipePair({
      reading: false,
      toChrome: { highWaterMark: 16 },
      transport: { maxWriteBufferBytes: 64 },
    });
    connection.send("First.command", { padding: "x".repeat(100) }).catch(() => {});
    await assert.rejects(connection.send("Second.command"), /not reading its DevTools pipe/);
    connection.close();
  });
});

describe("macChromeCdp — session edge cases", () => {
  async function attachedSession() {
    const pair = pipePair();
    const attaching = pair.connection.attachToTarget("T1");
    await tick();
    pair.chrome.send({
      method: "Target.attachedToTarget",
      params: { sessionId: "S1", targetInfo: { targetId: "T1", type: "page" } },
    });
    pair.chrome.send({ id: 1, result: { sessionId: "S1" } });
    return { ...pair, session: await attaching };
  }

  it("still delivers replies and closes when a detach listener throws", async () => {
    const { connection, chrome, session } = await attachedSession();
    session.on("detach", () => {
      throw new Error("listener bug");
    });
    const pending = connection.send("After.detach");
    // The detach event and the reply in one chunk.
    chrome.write(
      `${JSON.stringify({ method: "Target.detachedFromTarget", params: { sessionId: "S1" } })}\0${JSON.stringify({ id: 2, result: { ok: true } })}\0`,
    );
    assert.deepEqual(await pending, { ok: true });
    const closed = new Promise((resolve) => {
      connection.once("close", resolve);
    });
    chrome.end();
    assert.match(await closed, /closed its DevTools pipe/);
  });

  it("refuses a session Chrome dropped before its attach reply was handled", async () => {
    const { connection, chrome } = pipePair();
    const attaching = connection.attachToTarget("T1");
    await tick();
    chrome.write(
      `${JSON.stringify({ method: "Target.attachedToTarget", params: { sessionId: "S9", targetInfo: { targetId: "T1", type: "page" } } })}\0${JSON.stringify({ method: "Target.detachedFromTarget", params: { sessionId: "S9" } })}\0${JSON.stringify({ id: 1, result: { sessionId: "S9" } })}\0`,
    );
    await assert.rejects(attaching, new RegExp(PAGE_SESSION_GONE_ERROR));
    assert.equal(connection.sessions.size, 0);
    connection.close();
  });

  it("takes Electron's sessionId as sendCommand's third argument, limited to this page's sessions", async () => {
    const { connection, chrome, session } = await attachedSession();
    session.sendCommand("Page.reload", {}, "S1").catch(() => {});
    await tick();
    assert.equal(chrome.sent().at(-1).sessionId, "S1");
    await assert.rejects(
      session.sendCommand("Page.reload", {}, "OTHER"),
      /does not belong to this page/,
    );

    // A child session this page attached (an iframe) is addressable, and its events reach the page.
    const events = [];
    session.on("message", (_event, method, _params, sessionId) => events.push([method, sessionId]));
    chrome.send({
      method: "Target.attachedToTarget",
      params: { sessionId: "CHILD", targetInfo: { type: "iframe" } },
      sessionId: "S1",
    });
    chrome.send({ method: "Runtime.executionContextCreated", params: {}, sessionId: "CHILD" });
    await tick();
    assert.deepEqual(events, [
      ["Target.attachedToTarget", ""],
      ["Runtime.executionContextCreated", "CHILD"],
    ]);
    session.sendCommand("Runtime.enable", {}, "CHILD").catch(() => {});
    await tick();
    assert.equal(chrome.sent().at(-1).sessionId, "CHILD");

    chrome.send({ method: "Target.detachedFromTarget", params: { sessionId: "CHILD" } });
    await tick();
    assert.equal(session.isAttached(), true, "a child detaching leaves the page attached");
    await assert.rejects(session.sendCommand("Runtime.enable", {}, "CHILD"), /does not belong/);
    connection.close();
  });

  it("lets a listener command a child session from its own attach event", async () => {
    const { connection, chrome, session } = await attachedSession();
    let sent = null;
    session.on("message", (_event, method, params) => {
      if (method === "Target.attachedToTarget") {
        sent = session.sendCommand("Runtime.runIfWaitingForDebugger", {}, params.sessionId);
      }
    });
    chrome.send({
      method: "Target.attachedToTarget",
      params: { sessionId: "WORKER", waitingForDebugger: true },
      sessionId: "S1",
    });
    await tick();
    assert.ok(sent, "the listener ran");
    assert.equal(chrome.sent().at(-1).sessionId, "WORKER");
    chrome.send({ id: chrome.sent().at(-1).id, result: {} });
    await sent;
    connection.close();
  });

  it("forgets a child's own children when it detaches", async () => {
    const { connection, chrome, session } = await attachedSession();
    chrome.send({
      method: "Target.attachedToTarget",
      params: { sessionId: "FRAME" },
      sessionId: "S1",
    });
    chrome.send({
      method: "Target.attachedToTarget",
      params: { sessionId: "WORKER" },
      sessionId: "FRAME",
    });
    await tick();
    assert.ok(session.childSessions.has("WORKER"));
    chrome.send({ method: "Target.detachedFromTarget", params: { sessionId: "FRAME" } });
    await tick();
    assert.equal(session.childSessions.has("FRAME"), false);
    assert.equal(session.childSessions.has("WORKER"), false);
    assert.equal(connection.childOwners.has("WORKER"), false);
    await assert.rejects(session.sendCommand("Runtime.enable", {}, "WORKER"), /does not belong/);
    connection.close();
  });

  it("adopts a session Chrome auto-attached, routing its events and detach like any page's", async () => {
    const { connection, chrome } = pipePair();
    chrome.send({
      method: "Target.attachedToTarget",
      params: {
        sessionId: "POPUP",
        targetInfo: { targetId: "P1", type: "page" },
        waitingForDebugger: true,
      },
    });
    await tick();
    const popup = connection.adoptSession("POPUP");
    assert.equal(connection.adoptSession("POPUP"), popup, "adopted once");
    const events = [];
    popup.on("message", (_event, method, _params, sessionId) => events.push([method, sessionId]));
    popup.sendCommand("Runtime.runIfWaitingForDebugger").catch(() => {});
    await tick();
    assert.deepEqual(chrome.sent().at(-1), {
      id: 1,
      method: "Runtime.runIfWaitingForDebugger",
      params: {},
      sessionId: "POPUP",
    });
    chrome.send({
      method: "Page.frameNavigated",
      params: { frame: { id: "F" } },
      sessionId: "POPUP",
    });
    chrome.send({ method: "Target.detachedFromTarget", params: { sessionId: "POPUP" } });
    await tick();
    assert.deepEqual(events, [["Page.frameNavigated", ""]]);
    assert.equal(popup.isAttached(), false);
    chrome.send({ method: "Target.detachedFromTarget", params: { sessionId: "GONE" } });
    await tick();
    assert.throws(() => connection.adoptSession("GONE"), new RegExp(PAGE_SESSION_GONE_ERROR));
    connection.close();
  });

  it("never brings back a session that ended, nor one Chrome never announced", async () => {
    const { connection, chrome } = pipePair();
    chrome.send({
      method: "Target.attachedToTarget",
      params: { sessionId: "POPUP", targetInfo: { targetId: "P1", type: "page" } },
    });
    await tick();
    const popup = connection.adoptSession("POPUP");
    void popup.detach();
    assert.throws(() => connection.adoptSession("POPUP"), new RegExp(PAGE_SESSION_GONE_ERROR));
    assert.throws(() => connection.adoptSession("NEVER"), new RegExp(PAGE_SESSION_GONE_ERROR));
    assert.equal(connection.sessions.size, 0, "nothing kept for the sessions that went");
    connection.close();
  });

  it("won't adopt one of a page's frames or workers as a page", async () => {
    const { connection, chrome } = await attachedSession();
    chrome.send({
      method: "Target.attachedToTarget",
      params: { sessionId: "FRAME" },
      sessionId: "S1",
    });
    await tick();
    assert.throws(() => connection.adoptSession("FRAME"), /frames or workers/);
    chrome.send({ method: "Target.detachedFromTarget", params: { sessionId: "FRAME" } });
    await tick();
    assert.throws(() => connection.adoptSession("FRAME"), new RegExp(PAGE_SESSION_GONE_ERROR));
    connection.close();
  });
});
