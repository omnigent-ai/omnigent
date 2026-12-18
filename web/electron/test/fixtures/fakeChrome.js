"use strict";

// A stand-in Google Chrome for macChrome's tests: it speaks CDP over
// `--remote-debugging-pipe` (commands on fd 3, replies and events on fd 4,
// NUL-delimited JSON). `FAKE_CHROME_CONFIG` names a JSON file of behaviours;
// `record` there receives this process's argv, env keys and pid.

const fs = require("node:fs");
const net = require("node:net");

// `node --test` with no file list runs everything under test/; only a test that launches this
// stand-in sets the config, so a bare run of it has nothing to do.
if (!process.env.FAKE_CHROME_CONFIG) process.exit(0);

const config = JSON.parse(fs.readFileSync(process.env.FAKE_CHROME_CONFIG, "utf8"));
const launches = config.record ? readRecord().length : 0;
const behaviour = { ...config, ...(config.perLaunch?.[launches] ?? {}) };

function readRecord() {
  try {
    return JSON.parse(fs.readFileSync(config.record, "utf8"));
  } catch {
    return [];
  }
}

if (config.record) {
  // The /bin/sh wrapper and macOS add their own few variables.
  const shellAdded = new Set(["PWD", "OLDPWD", "SHLVL", "_", "__CF_USER_TEXT_ENCODING"]);
  const env = Object.keys(process.env).filter(
    (key) => !key.startsWith("FAKE_CHROME_") && !shellAdded.has(key),
  );
  const entries = readRecord();
  const userDataDir = process.argv.find((arg) => arg.startsWith("--user-data-dir="))?.slice(16);
  // What the profile held when this Chrome started, e.g. whether a reset had deleted it yet.
  let profileEntries;
  try {
    profileEntries = userDataDir ? fs.readdirSync(userDataDir) : [];
  } catch {
    profileEntries = [];
  }
  entries.push({ argv: process.argv.slice(2), env, pid: process.pid, profileEntries });
  fs.writeFileSync(config.record, JSON.stringify(entries));
}
process.stderr.write(`fake chrome ${launches} starting\n`);
if (behaviour.ignoreSigterm) process.on("SIGTERM", () => {});
if (behaviour.exitImmediately !== undefined) {
  process.stderr.write("fake chrome: refusing to start\n");
  process.exit(behaviour.exitImmediately);
}

// The app's "pipe" stdio entries are sockets; fs streams on them would block exit in the threadpool.
const output = new net.Socket({ fd: 4, readable: false, writable: true });
const input = new net.Socket({ fd: 3, readable: true, writable: false });
const write = (message) => output.write(`${JSON.stringify(message)}\0`);
const targetId = "A".repeat(32);
let nextSession = 1;
let pagesOpen = true;

function reply(message) {
  const { id, method, params = {}, sessionId } = message;
  switch (method) {
    case "Browser.getVersion":
      if (behaviour.hangGetVersion) return undefined;
      return write({ id, result: { product: "HeadlessChrome/999.0.0.0", protocolVersion: "1.3" } });
    case "Target.getTargets":
      // What headless Chrome shows when it opens its profile picker instead of a tab.
      if (behaviour.noPageTarget || !pagesOpen) {
        return write({
          id,
          result: {
            targetInfos: [{ targetId, type: "browser_ui", url: "chrome://profile-picker/" }],
          },
        });
      }
      return write({
        id,
        result: { targetInfos: [{ targetId, type: "page", url: "about:blank", attached: false }] },
      });
    case "Target.attachToTarget": {
      const session = `SESSION${nextSession++}`;
      // The attach event and the reply in one write, as Chrome often sends them.
      return output.write(
        `${JSON.stringify({ method: "Target.attachedToTarget", params: { sessionId: session, targetInfo: { targetId: params.targetId, type: "page" } } })}\0${JSON.stringify({ id, result: { sessionId: session } })}\0`,
      );
    }
    // Enough of a page for the viewer (macChromeViewer.js): one frame per screencast start.
    case "Page.startScreencast":
      write({ id, sessionId, result: {} });
      return write({
        method: "Page.screencastFrame",
        params: {
          data: Buffer.from("fake-jpeg").toString("base64"),
          sessionId: 1,
          metadata: { deviceWidth: 1280, deviceHeight: 800 },
        },
        sessionId,
      });
    case "Page.captureScreenshot":
      return write({
        id,
        sessionId,
        result: { data: Buffer.from("fake-still").toString("base64") },
      });
    case "Page.getNavigationHistory":
      return write({
        id,
        sessionId,
        result: { currentIndex: 0, entries: [{ id: 1, url: "about:blank", title: "" }] },
      });
    case "Page.enable":
    case "Page.stopScreencast":
    case "Page.screencastFrameAck":
    case "Page.getLayoutMetrics":
    case "Emulation.setDeviceMetricsOverride":
    case "Target.activateTarget":
    case "Target.detachFromTarget":
    case "Input.dispatchMouseEvent":
      return write({ id, sessionId, result: {} });
    case "Runtime.evaluate":
      write({ method: "Runtime.consoleAPICalled", params: { type: "log" }, sessionId });
      return write({
        id,
        sessionId,
        result: { result: { type: "string", value: `ran ${params.expression}` } },
      });
    case "Fake.split": {
      // One reply delivered in three writes, splitting a multi-byte character.
      const text = `${JSON.stringify({ id, result: { text: "héllo ✓".repeat(params.repeat ?? 1) } })}\0`;
      const bytes = Buffer.from(text, "utf8");
      const cut = bytes.indexOf(Buffer.from("✓", "utf8")) + 1;
      output.write(bytes.subarray(0, cut));
      setTimeout(() => output.write(bytes.subarray(cut, cut + 3)), 5);
      setTimeout(() => output.write(bytes.subarray(cut + 3)), 10);
      return undefined;
    }
    case "Fake.detach":
      write({ id, result: {} });
      return write({
        method: "Target.detachedFromTarget",
        params: { sessionId: params.sessionId },
      });
    case "Target.setDiscoverTargets":
      // Chrome refusing discovery, as it might one that's shutting down.
      if (behaviour.failDiscover) {
        return write({ id, error: { code: -32000, message: "discovery refused" } });
      }
      // The user closes the sign-in window before discovery has answered.
      if (behaviour.closeBeforeDiscover) {
        pagesOpen = false;
        write({ method: "Target.targetDestroyed", params: { targetId } });
      }
      // ...or before discovery started, so Chrome has no destruction left to report.
      if (behaviour.closedUnreported) pagesOpen = false;
      return write({ id, result: {} });
    case "Fake.closeAllPages":
      // The user closed the sign-in window; Chrome on macOS keeps running. A managed
      // sign-in reopens in a new profile's window shortly after (`reopenAfterMs`).
      pagesOpen = false;
      write({ id, result: {} });
      write({ method: "Target.targetDestroyed", params: { targetId } });
      if (params.reopenAfterMs !== undefined) {
        setTimeout(() => {
          pagesOpen = true;
          write({
            method: "Target.targetCreated",
            params: { targetInfo: { targetId, type: "page" } },
          });
        }, params.reopenAfterMs);
      }
      return undefined;
    case "Fake.hang":
      return undefined;
    case "Fake.closePipe":
      // Close the DevTools pipe but keep running, as a wedged Chrome might.
      input.destroy();
      output.destroy();
      return undefined;
    case "Browser.close":
      write({ id, result: {} });
      if (!behaviour.ignoreBrowserClose) output.end(() => process.exit(0));
      return undefined;
    default:
      return write({ id, error: { code: -32601, message: `'${method}' wasn't found` } });
  }
}

let pending = Buffer.alloc(0);
input.on("data", (chunk) => {
  pending = Buffer.concat([pending, chunk]);
  let end = pending.indexOf(0);
  while (end !== -1) {
    reply(JSON.parse(pending.subarray(0, end).toString("utf8")));
    pending = pending.subarray(end + 1);
    end = pending.indexOf(0);
  }
});
// Like Chrome, exit once the app's end of the pipe closes.
input.on("end", () => {
  if (!behaviour.ignorePipeClose) process.exit(0);
});
if (behaviour.crashAfterMs !== undefined) {
  setTimeout(() => process.exit(behaviour.crashCode ?? 1), behaviour.crashAfterMs);
}
// Stay alive while the pipe is open.
setInterval(() => {}, 60000);
