// Tests for src/macChromeViewerIpc.js, run with `node --test`: a pane's viewer
// attach against a real child-process fake Chrome (test/fixtures/fakeChrome.js)
// owned by MacChrome, and the ⋯ menu's sign-in and reset over IPC.

const { describe, it, afterEach } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { EventEmitter } = require("node:events");

const { MacChrome } = require("../src/macChrome");
const { VIEWER_CLOSE } = require("../src/macChromeViewer");
const {
  MAC_CHROME_VIEWER_CHANNELS: CHANNELS,
  VIEWER_PORT_MESSAGE,
  registerMacChromeViewerIpc,
} = require("../src/macChromeViewerIpc");

const FAKE_CHROME = path.join(__dirname, "fixtures", "fakeChrome.js");
// The fake's only tab.
const TAB = "A".repeat(32);
const owners = [];

afterEach(async () => {
  await Promise.all(owners.splice(0).map((owner) => owner.quit()));
});

function fakeChromeOwner() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "mac-chrome-viewer-ipc-"));
  const configPath = path.join(dir, "config.json");
  fs.writeFileSync(configPath, JSON.stringify({}));
  const executablePath = path.join(dir, "chrome");
  fs.writeFileSync(
    executablePath,
    `#!/bin/sh\nFAKE_CHROME_CONFIG='${configPath}' exec '${process.execPath}' '${FAKE_CHROME}' "$@"\n`,
    { mode: 0o755 },
  );
  const userDataPath = path.join(dir, "userData");
  fs.mkdirSync(userDataPath);
  const owner = new MacChrome({
    userDataPath,
    server: "https://omnigent.example.com",
    user: "user@example.com",
    platform: "darwin",
    executablePath,
    launchTimeoutMs: 5000,
    stopGraceMs: 2000,
    killGraceMs: 2000,
  });
  owners.push(owner);
  return owner;
}

function fakeTabs() {
  const tabs = new EventEmitter();
  tabs.sessionTabs = () => [{ targetId: TAB }];
  tabs.ensureSessionTab = async () => TAB;
  tabs.setShownTab = () => {};
  return tabs;
}

function fakePort() {
  const port = new EventEmitter();
  port.posted = [];
  port.postMessage = (data) => port.posted.push(data);
  port.start = () => {};
  port.close = () => port.emit("closed-by-viewer");
  return port;
}

/** ipcMain, MessageChannelMain and a sender, standing in for Electron's. */
function ipcHarness(owner) {
  const handlers = new Map();
  const handed = [];
  const channels = [];
  // macChromeHost.js's surface: the sender's server and Chrome, and that Chrome's tabs.
  const host = {
    ownerFor: () => owner,
    serverOf: () => "https://omnigent.example.com",
    tabsFor: async (chromeOwner) => ({ connection: await chromeOwner.ensure(), tabs: fakeTabs() }),
  };
  const ipc = registerMacChromeViewerIpc(host, {
    ipcMain: { handle: (channel, handler) => handlers.set(channel, handler) },
    MessageChannelMain: class {
      port1 = fakePort();
      port2 = { pane: true };
      constructor() {
        channels.push(this);
      }
    },
  });
  const event = {
    sender: { postMessage: (channel, message, ports) => handed.push({ channel, message, ports }) },
  };
  return {
    ipc,
    handed,
    channels,
    invoke: (channel, args) => handlers.get(channel)(event, args),
  };
}

const until = async (check, ms = 3000) => {
  const deadline = Date.now() + ms;
  while (!check()) {
    if (Date.now() > deadline) throw new Error("timed out");
    // oxlint-disable-next-line no-await-in-loop -- polls a fake child process
    await new Promise((resolve) => {
      setTimeout(resolve, 10);
    });
  }
};

describe("macChromeViewerIpc", () => {
  it("launches the Mac Chrome and streams the session's tab to a fresh port", async () => {
    const owner = fakeChromeOwner();
    const harness = ipcHarness(owner);
    const reply = await harness.invoke(CHANNELS.attach, { sessionId: "conv_1" });
    assert.equal(reply.status, "ok");
    assert.equal(harness.handed.length, 1);
    assert.equal(harness.handed[0].channel, VIEWER_PORT_MESSAGE);
    assert.deepEqual(harness.handed[0].message, { attachId: reply.attachId });
    assert.deepEqual(harness.handed[0].ports, [harness.channels[0].port2]);
    const port = harness.channels[0].port1;
    // The still on attach, then the screencast's first frame.
    await until(() => port.posted.filter((data) => data instanceof ArrayBuffer).length >= 2);
    const ready = port.posted
      .filter((data) => typeof data === "string")
      .map((data) => JSON.parse(data))
      .find((message) => message.type === "ready");
    assert.equal(ready.tab_controls, true);
    assert.equal(owner.holds, 1);
    port.emit("close");
    assert.equal(owner.holds, 0);
  });

  it("refuses a malformed session id", async () => {
    const harness = ipcHarness(fakeChromeOwner());
    const reply = await harness.invoke(CHANNELS.attach, { sessionId: "../x" });
    assert.equal(reply.status, "error");
    assert.equal(harness.handed.length, 0);
  });

  it("closes viewers with the setting-up code while the sign-in window is open", async () => {
    const owner = fakeChromeOwner();
    const harness = ipcHarness(owner);
    await harness.invoke(CHANNELS.attach, { sessionId: "conv_1" });
    const port = harness.channels[0].port1;
    const headed = new EventEmitter();
    owner.signInHeaded = async () => headed;
    const started = await harness.invoke(CHANNELS.signInStart, {
      startUrl: "https://sso.example/",
    });
    assert.equal(started.status, "started");
    assert.deepEqual(port.posted.at(-1), {
      macChromeClose: true,
      code: VIEWER_CLOSE.settingUp,
      reason: "Signing in",
    });
    assert.deepEqual(await harness.invoke(CHANNELS.attach, { sessionId: "conv_1" }), {
      status: "setting_up",
    });
    assert.equal((await harness.invoke(CHANNELS.signInStatus)).status, "running");
    assert.deepEqual(await harness.invoke(CHANNELS.signInCancel), { status: "ok" });
    assert.equal((await harness.invoke(CHANNELS.signInStatus)).status, "idle");
  });

  it("says setting up when the owner refuses for a sign-in window", async () => {
    const owner = fakeChromeOwner();
    const harness = ipcHarness(owner);
    owner.ensure = async () => {
      throw Object.assign(new Error("Signing in"), { reason: "signing_in" });
    };
    assert.deepEqual(await harness.invoke(CHANNELS.attach, { sessionId: "conv_1" }), {
      status: "setting_up",
    });
    assert.equal(owner.holds, 0);
  });

  it("resets: closes viewers so they reattach, and deletes the profile", async () => {
    const owner = fakeChromeOwner();
    const harness = ipcHarness(owner);
    await harness.invoke(CHANNELS.attach, { sessionId: "conv_1" });
    const port = harness.channels[0].port1;
    assert.ok(fs.existsSync(owner.paths.root));
    fs.mkdirSync(owner.paths.profile, { recursive: true });
    fs.writeFileSync(path.join(owner.paths.profile, "Local State"), "{}");
    assert.deepEqual(await harness.invoke(CHANNELS.reset), { status: "ok" });
    assert.equal(port.posted.at(-1).code, VIEWER_CLOSE.failed);
    assert.equal(fs.existsSync(owner.paths.profile), false);
    assert.equal(owner.status().state, "stopped");
  });
});
