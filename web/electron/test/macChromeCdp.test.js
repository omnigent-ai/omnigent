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
  const toChrome = new PassThrough();
  const fromChrome = new PassThrough();
  const written = [];
  toChrome.on("data", (chunk) => written.push(chunk));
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
  return { connection, transport, chrome };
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
    assert.deepEqual(sessionEvents, [["Page.frameNavigated", { frame: { id: "F" } }, "S1"]]);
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
