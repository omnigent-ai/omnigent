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
const { MacChromeTabs } = require("../src/macChromeTabs");
const { createMacChromeHost } = require("../src/macChromeHost");
const { VIEWER_CLOSE } = require("../src/macChromeViewer");
const {
  MAC_CHROME_VIEWER_CHANNELS: CHANNELS,
  askToCopySignIns,
  VIEWER_PORT_MESSAGE,
  registerMacChromeViewerIpc,
} = require("../src/macChromeViewerIpc");

const FAKE_CHROME = path.join(__dirname, "fixtures", "fakeChrome.js");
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

function fakePort() {
  const port = new EventEmitter();
  port.posted = [];
  port.postMessage = (data) => port.posted.push(data);
  port.start = () => {};
  port.close = () => port.emit("closed-by-viewer");
  return port;
}

/** ipcMain, MessageChannelMain and a sender, standing in for Electron's. */
function ipcHarness(owner, options = {}) {
  const handlers = new Map();
  const handed = [];
  const channels = [];
  const tabsByConnection = new WeakMap();
  // macChromeHost.js's surface: the sender's server and Chrome, and that Chrome's tabs.
  const host = {
    events: new EventEmitter(),
    ownerFor: (_event, user) => {
      owner.askedFor = user;
      return owner;
    },
    serverOf: () => "https://omnigent.example.com",
    tabsFor: async (chromeOwner) => {
      const connection = await chromeOwner.ensure();
      const tabs = tabsByConnection.get(connection) ?? new MacChromeTabs(connection);
      tabsByConnection.set(connection, tabs);
      await tabs.start();
      return { connection, tabs };
    },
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
    ...options,
  });
  // A webContents: it posts ports, and navigates, crashes or closes.
  const sender = new EventEmitter();
  sender.postMessage = (channel, message, ports) => handed.push({ channel, message, ports });
  const event = { sender };
  return {
    ipc,
    host,
    sender,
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

  it("opens the profile of the account the page is signed in as", async () => {
    const owner = fakeChromeOwner();
    const harness = ipcHarness(owner);
    await harness.invoke(CHANNELS.attach, { sessionId: "conv_1", userId: "user-1" });
    assert.equal(owner.askedFor, "user-1");
    await harness.invoke(CHANNELS.signInStatus, {});
    assert.equal(owner.askedFor, "local");
  });

  it("says in the session's viewers why a page in an agent's tab didn't load", async () => {
    const owner = fakeChromeOwner();
    const harness = ipcHarness(owner);
    await harness.invoke(CHANNELS.attach, { sessionId: "conv_1" });
    const port = harness.channels[0].port1;
    harness.host.events.emit("agent-tab-blocked", {
      server: "https://omnigent.example.com",
      sessionId: "conv_1",
      url: "http://intranet.example.test/wiki",
      error: "private_address",
    });
    harness.host.events.emit("agent-tab-blocked", {
      server: "https://omnigent.example.com",
      sessionId: "conv_2",
      url: "http://other.example.test/",
    });
    const notices = port.posted
      .filter((data) => typeof data === "string")
      .map((data) => JSON.parse(data))
      .filter((message) => message.type === "notice");
    assert.equal(notices.length, 1);
    assert.match(notices[0].message, /^intranet\.example\.test didn't load/);
  });

  it("holds concurrent attaches to the cap", async () => {
    const owner = fakeChromeOwner();
    const harness = ipcHarness(owner, { maxViewersPerChrome: 2 });
    const replies = await Promise.all(
      // Three panes of one session at once: the fake Chrome has a single tab.
      [1, 2, 3].map(() => harness.invoke(CHANNELS.attach, { sessionId: "conv_1" })),
    );
    assert.deepEqual(replies.map((reply) => reply.status).sort(), ["error", "ok", "ok"]);
    assert.equal(owner.holds, 2);
  });

  it("refuses every channel to a window that isn't a server's own top frame", async () => {
    const userDataPath = fs.mkdtempSync(path.join(os.tmpdir(), "mac-chrome-viewer-sender-"));
    const trusted = new Set();
    const host = createMacChromeHost({
      userDataPath,
      showConsentDialog: async () => false,
      isServerSender: (event) => trusted.has(event.sender),
      platform: "darwin",
    });
    const handlers = new Map();
    registerMacChromeViewerIpc(host, {
      ipcMain: { handle: (channel, handler) => handlers.set(channel, handler) },
      // Never constructed: every channel refuses before it opens a port.
      MessageChannelMain: null,
      confirmCopy: async () => true,
    });
    const mainFrame = { url: "https://omnigent.example.com/" };
    const untrusted = {
      sender: { mainFrame, getURL: () => mainFrame.url },
      senderFrame: mainFrame,
    };
    const server = { sender: { mainFrame, getURL: () => mainFrame.url } };
    trusted.add(server.sender);
    // A server window's subframe, say an embedded page, isn't its own page.
    const subframe = { ...server, senderFrame: { url: "https://omnigent.example.com/frame" } };
    const args = {
      sessionId: "conv_1",
      domains: ["example.com"],
      startUrl: "https://sso.example/",
    };
    try {
      assert.equal(handlers.size, Object.keys(CHANNELS).length);
      for (const [channel, handler] of handlers) {
        for (const event of [untrusted, subframe]) {
          // oxlint-disable-next-line no-await-in-loop -- one refusal at a time
          const reply = await handler(event, args);
          assert.equal(reply.status, "error", channel);
          assert.match(reply.error, /server window/, channel);
        }
      }
    } finally {
      await host.quitAll();
      fs.rmSync(userDataPath, { recursive: true, force: true });
    }
  });

  it("names main's own sites in the copy confirm, and says how many more", async () => {
    const shown = [];
    const dialog = {
      showMessageBox: async (options) => {
        shown.push(options);
        return { response: 1 };
      },
    };
    const sites = Array.from({ length: 10 }, (_, index) => ({
      domain: `site${index}.example`,
      count: 10 - index,
    }));
    assert.equal(
      await askToCopySignIns(dialog, null, {
        sites,
        requested: 12,
        profileName: "Work",
        cookieCount: 55,
      }),
      true,
    );
    assert.match(shown[0].detail, /site0\.example \(10\), .*site7\.example \(3\) and 2 more sites/);
    assert.doesNotMatch(shown[0].detail, /site8\.example/);
    assert.deepEqual(shown[0].buttons, ["Cancel", "Copy"]);
    assert.equal(shown[0].cancelId, 0);
  });

  it("says there's nothing to copy, and copies nothing, when no site has cookies", async () => {
    const shown = [];
    const dialog = {
      showMessageBox: async (options) => {
        shown.push(options);
        return { response: 0 };
      },
    };
    assert.equal(
      await askToCopySignIns(dialog, null, {
        sites: [],
        requested: 3,
        profileName: "Work",
        cookieCount: 0,
      }),
      false,
    );
    assert.deepEqual(shown[0].buttons, ["OK"]);
  });

  it("reaches Chrome for a copy through the host, as the viewer does", async () => {
    const owner = fakeChromeOwner();
    let connect = null;
    const harness = ipcHarness(owner, {
      copySignIns: async (options) => {
        connect = options.connect;
        return { status: "ok" };
      },
    });
    const { tabsFor } = harness.host;
    let viaHost = 0;
    harness.host.tabsFor = async (...args) => {
      viaHost += 1;
      return tabsFor(...args);
    };
    await harness.invoke(CHANNELS.copy, { domains: ["example.com"] });
    const connection = await connect();
    assert.equal(viaHost, 1);
    assert.equal(connection, owner.connection);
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

  it("refuses an attach whose Chrome turned into the sign-in window meanwhile", async () => {
    const owner = fakeChromeOwner();
    const harness = ipcHarness(owner);
    const { tabsFor } = harness.host;
    let headed = false;
    Object.defineProperty(owner, "signingIn", { get: () => headed });
    // The sign-in window opens while this attach is reaching Chrome.
    harness.host.tabsFor = async (...args) => {
      const reached = await tabsFor(...args);
      headed = true;
      return reached;
    };
    assert.deepEqual(await harness.invoke(CHANNELS.attach, { sessionId: "conv_1" }), {
      status: "setting_up",
    });
    assert.equal(harness.handed.length, 0);
    assert.equal(owner.holds, 0);
  });

  it("closes a viewer that finished attaching after the sign-in window opened", async () => {
    const owner = fakeChromeOwner();
    const harness = ipcHarness(owner);
    let headed = false;
    Object.defineProperty(owner, "signingIn", { get: () => headed });
    const { tabsFor } = harness.host;
    harness.host.tabsFor = async (...args) => {
      const reached = await tabsFor(...args);
      // The window opens just as the viewer picks its tab.
      const agentTab = reached.tabs.agentTab.bind(reached.tabs);
      reached.tabs.agentTab = async (sessionId) => {
        headed = true;
        return agentTab(sessionId);
      };
      return reached;
    };
    assert.deepEqual(await harness.invoke(CHANNELS.attach, { sessionId: "conv_1" }), {
      status: "setting_up",
    });
    const port = harness.channels[0].port1;
    assert.deepEqual(port.posted.at(-1), {
      macChromeClose: true,
      code: VIEWER_CLOSE.settingUp,
      reason: "Signing in",
    });
    assert.equal(owner.holds, 0);
  });

  it("drops a window's viewers when it navigates or closes", async () => {
    const owner = fakeChromeOwner();
    const harness = ipcHarness(owner);
    await harness.invoke(CHANNELS.attach, { sessionId: "conv_1" });
    harness.sender.emit("did-start-navigation", { isMainFrame: true, isSameDocument: true });
    assert.equal(owner.holds, 1);
    harness.sender.emit("did-start-navigation", { isMainFrame: true, isSameDocument: false });
    assert.equal(owner.holds, 0);
    await harness.invoke(CHANNELS.attach, { sessionId: "conv_1" });
    assert.equal(owner.holds, 1);
    harness.sender.emit("destroyed");
    assert.equal(owner.holds, 0);
  });

  it("releases Chrome when the window can't take the port", async () => {
    const owner = fakeChromeOwner();
    const harness = ipcHarness(owner);
    harness.sender.postMessage = () => {
      throw new Error("Object has been destroyed");
    };
    assert.equal((await harness.invoke(CHANNELS.attach, { sessionId: "conv_1" })).status, "error");
    assert.equal(owner.holds, 0);
  });

  it("runs a copy and a reset of one Chrome one at a time", async () => {
    const owner = fakeChromeOwner();
    // A copy that reaches Chrome at once; never this Mac's own profile.
    const harness = ipcHarness(owner, {
      copySignIns: async ({ connect }) => {
        await connect().catch(() => {});
        return { status: "ok" };
      },
    });
    const order = [];
    let finishReset;
    owner.reset = () =>
      new Promise((resolve) => {
        order.push("reset started");
        finishReset = () => {
          order.push("reset done");
          resolve();
        };
      });
    owner.ensure = async () => {
      order.push("copy reached Chrome");
      throw new Error("stopped");
    };
    const reset = harness.invoke(CHANNELS.reset);
    const copy = harness.invoke(CHANNELS.copy, { domains: ["example.com"] });
    await until(() => order.length > 0);
    finishReset();
    await reset;
    await copy;
    assert.deepEqual(order.slice(0, 2), ["reset started", "reset done"]);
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
    assert.equal(owner.connection, null);
  });
});
