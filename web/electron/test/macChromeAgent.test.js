// Tests for the desktop's agent actions on its Mac Chrome, run with `node --test`:
// src/macChromeHost.js, src/macChromeAgentIpc.js and src/macChromeAgent.js
// behind a stand-in ipcMain, with the real MacChrome owner launching an
// in-process fake DevTools endpoint through its launcher seam.

const { describe, it, afterEach, mock } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const { createMacChromeHost } = require("../src/macChromeHost");
const { registerMacChromeAgentIpc } = require("../src/macChromeAgentIpc");
const { CdpConnection } = require("../src/macChromeCdp");
const { createMacChromeAgent } = require("../src/macChromeAgent");
const { MacChromeTabs } = require("../src/macChromeTabs");
const { UNCHECKED_METHODS, runStep } = require("../src/macChromeStep");
const { FakeCdpBrowser, fakeLauncher } = require("./fixtures/fakeCdpBrowser");

const SERVER = "https://omnigent.example.com";
const hosts = [];

afterEach(async () => {
  await Promise.all(hosts.splice(0).map((host) => host.quitAll()));
});

const ADDRESSES = { "public.example": ["93.184.215.14"], "second.example": ["93.184.215.20"] };

let nextAction = 1;

function setup({
  consentAnswers = [],
  executablePath,
  resolveHost,
  resolveProxy,
  launcher,
  localhost,
} = {}) {
  const userDataPath = fs.mkdtempSync(path.join(os.tmpdir(), "mac-chrome-agent-"));
  const browsers = [];
  const dialogs = [];
  const host = createMacChromeHost({
    userDataPath,
    platform: "darwin",
    isServerSender: (event) => event.trusted === true,
    showConsentDialog: async (options) => {
      dialogs.push(options);
      return consentAnswers.length > 0 ? consentAnswers.shift() : true;
    },
    ownerOptions: {
      executablePath: executablePath ?? process.execPath,
      launcher: launcher ?? fakeLauncher(browsers),
    },
  });
  hosts.push(host);
  const handlers = new Map();
  const ipcMain = { handle: (channel, handler) => handlers.set(channel, handler) };
  registerMacChromeAgentIpc(host, {
    ipcMain,
    BrowserWindow: { fromWebContents: () => null },
    resolveHost:
      resolveHost ??
      (async (hostname) => {
        if (hostname === "slow.example") {
          await new Promise((resolve) => {
            setTimeout(resolve, 1000);
          });
          return ["93.184.215.30"];
        }
        return ADDRESSES[hostname] ?? [];
      }),
    resolveProxy,
    localhost,
  });
  const event = (url = `${SERVER}/c/abc`, trusted = true) => {
    const mainFrame = { url };
    return { trusted, sender: { getURL: () => url, mainFrame }, senderFrame: mainFrame };
  };
  const invoke = (channel, args, from = event()) => handlers.get(channel)(from, args);
  const agent = (sessionId, op, extra = {}) =>
    invoke("omnigent:mac-chrome:agent", {
      sessionId,
      op,
      actionId: `baction_${nextAction++}`,
      claimToken: "tok",
      deadlineAt: Date.now() + 5000,
      ...extra,
    });
  // Only main's dialog allows a session: these tests answer it.
  const allow = (sessionId) => invoke("omnigent:mac-chrome:consent", { sessionId, op: "ask" });
  return { host, invoke, agent, allow, browsers, dialogs, event, userDataPath };
}

/** A page's worker Chrome announces at browser level: paused if new, else already running. */
function announceWorker(
  browser,
  sid,
  { type = "service_worker", url = "https://public.example/sw.js", running = false } = {},
) {
  browser.sessions.set(sid, {
    targetId: `${sid}-T`,
    child: true,
    type,
    resumed: running,
    stalled: false,
    waiting: [],
  });
  browser.emit({
    method: "Target.attachedToTarget",
    params: {
      sessionId: sid,
      targetInfo: { targetId: `${sid}-T`, type, url },
      waitingForDebugger: !running,
    },
  });
}

const tick = () =>
  new Promise((resolve) => {
    setImmediate(resolve);
  });

describe("macChrome agent IPC — who may use it", () => {
  it("answers only a server window's own page", async () => {
    const { invoke, event } = setup();
    assert.throws(
      () => invoke("omnigent:mac-chrome:device-id", {}, event(`${SERVER}/`, false)),
      /server window/,
    );
    const framed = event();
    framed.senderFrame = { url: `${SERVER}/frame` };
    assert.throws(() => invoke("omnigent:mac-chrome:device-id", {}, framed), /own page/);
    const id = await invoke("omnigent:mac-chrome:device-id", {});
    assert.match(id, /^mac-[0-9a-f-]{36}$/);
    assert.equal(await invoke("omnigent:mac-chrome:device-id", {}), id, "minted once");
  });

  it("refuses actions until the session's consent is given, without launching Chrome", async () => {
    const { agent, browsers, allow } = setup();
    const refused = await agent("s1", "navigate", { url: "https://public.example/" });
    assert.deepEqual(refused, {
      ok: false,
      error: "this session's agent may not use your Mac's Chrome",
    });
    assert.equal(browsers.length, 0);
    await allow("s1");
    assert.deepEqual(await agent("s1", "navigate", { url: "https://public.example/" }), {
      ok: true,
    });
    assert.equal(browsers.length, 1);
  });

  it("asks consent once through the dialog, and revokes it", async () => {
    const { invoke, dialogs } = setup({ consentAnswers: [true] });
    const consent = (op) =>
      invoke("omnigent:mac-chrome:consent", { sessionId: "s1", op, sessionTitle: "T" });
    assert.equal(await consent("get"), null);
    assert.equal(await consent("ask"), true);
    assert.equal(await consent("ask"), true);
    assert.equal(dialogs.length, 1);
    assert.equal(dialogs[0].server, SERVER);
    await consent("revoke");
    assert.equal(await consent("get"), null, "forgotten, so the next action asks again");
  });

  it("refuses malformed session ids", async () => {
    const { agent } = setup();
    const result = await agent("../etc", "navigate", { url: "https://public.example/" });
    assert.equal(result.ok, false);
    assert.match(result.error, /valid sessionId/);
  });
});

describe("macChrome agent — actions in the session's own tabs", () => {
  it("navigates, refusing private and the Mac's own addresses before Chrome is asked", async () => {
    const { agent, allow, browsers } = setup();
    await allow("s1");
    assert.deepEqual(await agent("s1", "navigate", { url: "https://public.example/" }), {
      ok: true,
    });
    const [browser] = browsers;
    const navigations = () => browser.sent.filter((m) => m.method === "Page.navigate").length;
    for (const url of ["http://localhost:8080/", "http://10.0.0.1/", "https://unknown.example/"]) {
      // oxlint-disable-next-line no-await-in-loop -- one refusal per case
      const result = await agent("s1", "navigate", { url });
      assert.equal(result.ok, false, url);
      assert.match(result.error, /blocked/, url);
    }
    assert.equal(navigations(), 1);
  });

  it("brings the session's tab to the front only when it is hidden, as a hidden tab is throttled", async () => {
    const { agent, allow, browsers } = setup();
    await allow("s1");
    await agent("s1", "navigate", { url: "https://public.example/" });
    const [browser] = browsers;
    const activations = () => browser.sent.filter((m) => m.method === "Target.activateTarget");
    assert.equal(activations().length, 0, "visible: nothing to do");
    for (const page of browser.targets.values()) page.hidden = true;
    await agent("s1", "navigate", { url: "https://second.example/" });
    assert.equal(activations().length, 1);
    const activate = browser.sent.indexOf(activations()[0]);
    const navigate = browser.sent.findLastIndex((m) => m.method === "Page.navigate");
    assert.ok(activate < navigate, "before it acts");
  });

  it("opens each tab in a window of its own, so sessions never hide each other's", async () => {
    const { agent, allow, browsers } = setup();
    await allow("s1");
    await allow("s2");
    await agent("s1", "navigate", { url: "https://public.example/" });
    await agent("s2", "navigate", { url: "https://second.example/" });
    const created = browsers[0].sent.filter((m) => m.method === "Target.createTarget");
    assert.ok(created.length > 0);
    assert.ok(created.every((m) => m.params.newWindow === true));
  });

  it("keeps each session in its own tab", async () => {
    const { agent, allow, browsers } = setup();
    await allow("s1");
    await allow("s2");
    await agent("s1", "navigate", { url: "https://public.example/" });
    await agent("s2", "navigate", { url: "https://second.example/" });
    const [browser] = browsers;
    const urls = [...browser.targets.values()].map((page) => page.url).sort();
    assert.deepEqual(urls, ["https://public.example/", "https://second.example/"]);
    const listed = await agent("s1", "tabs", { params: { action: "list" } });
    assert.equal(listed.ok, true);
    assert.deepEqual(
      listed.data.tabs.map((tab) => tab.url),
      ["https://public.example/"],
    );
  });

  it("takes a JPEG screenshot at CSS size, capped for the model", async () => {
    const { agent, allow, browsers } = setup();
    await allow("s1");
    await agent("s1", "navigate", { url: "https://public.example/" });
    const shot = await agent("s1", "screenshot");
    assert.equal(shot.ok, true);
    assert.match(shot.dataUrl, /^data:image\/jpeg;base64,/);
    const capture = browsers[0].sent.find((m) => m.method === "Page.captureScreenshot");
    assert.equal(capture.params.format, "jpeg");
    assert.equal(capture.params.quality, 80);
    assert.equal(capture.params.clip.width, 1600);
    // CSS pixels: the 2x launch's device pixels are divided out.
    assert.equal(capture.params.clip.scale, 1568 / 1600 / 2);
  });

  it("runs a snapshot's page script, and goes back in history", async () => {
    const { agent, allow, browsers } = setup();
    await allow("s1");
    await agent("s1", "navigate", { url: "https://public.example/" });
    await agent("s1", "navigate", { url: "https://second.example/" });
    browsers[0].evaluate = () => ({
      result: { type: "string", value: '{"url":"https://second.example/","refs":[]}' },
    });
    const snapshot = await agent("s1", "perform", { action: "snapshot" });
    assert.deepEqual(snapshot, { ok: true, result: '{"url":"https://second.example/","refs":[]}' });
    const back = await agent("s1", "perform", { action: "go_back" });
    assert.equal(back.ok, true);
    assert.equal(JSON.parse(back.result).url, "https://public.example/");
  });

  it("opens, selects and closes only the session's tabs", async () => {
    const { agent, allow } = setup();
    await allow("s1");
    await allow("s2");
    const first = (await agent("s1", "tabs", { params: { action: "list" } })).data.current_tab_id;
    const opened = await agent("s1", "tabs", {
      params: { action: "new", url: "https://second.example/" },
    });
    assert.equal(opened.ok, true);
    assert.equal(opened.data.url, "https://second.example/");
    const other = (await agent("s2", "tabs", { params: { action: "list" } })).data.current_tab_id;
    const stolen = await agent("s1", "tabs", { params: { action: "close", tab_id: other } });
    assert.equal(stolen.ok, false);
    const refusedNew = await agent("s1", "tabs", {
      params: { action: "new", url: "http://192.168.0.1/" },
    });
    assert.equal(refusedNew.ok, false);
    const selected = await agent("s1", "tabs", { params: { action: "select", tab_id: first } });
    assert.deepEqual(selected, { ok: true, data: { tab_id: first } });
    const closed = await agent("s1", "tabs", {
      params: { action: "close", tab_id: opened.data.tab_id },
    });
    assert.deepEqual(closed, {
      ok: true,
      data: { closed_tab_id: opened.data.tab_id, current_tab_id: first },
    });
  });

  it("withholds a page Chrome fetched from a private address", async () => {
    const { agent, allow, browsers } = setup();
    await allow("s1");
    await agent("s1", "navigate", { url: "https://public.example/" });
    const listTabs = async () =>
      (await agent("s1", "tabs", { params: { action: "list" } })).data.tabs;
    assert.equal((await listTabs())[0].url, "https://public.example/");
    const [browser] = browsers;
    browser.ipFor = () => "10.9.9.9";
    await agent("s1", "perform", { action: "reload" });
    const snapshot = await agent("s1", "perform", { action: "snapshot" });
    assert.equal(snapshot.ok, false);
    const shot = await agent("s1", "screenshot");
    assert.equal(shot.ok, false);
    // Nor does the tab list name it: a page script could put what it got in its title.
    const [listed] = await listTabs();
    assert.deepEqual(
      { url: listed.url, title: listed.title, withheld: listed.withheld },
      { url: "", title: "", withheld: true },
    );
  });

  it("never acts in the user's sign-in window", async () => {
    const { agent, allow, host, browsers } = setup();
    await allow("s1");
    const owner = host.ownerForServer(SERVER);
    await owner.signInHeaded("https://accounts.google.com/");
    const result = await agent("s1", "navigate", { url: "https://public.example/" });
    // The relay runs it in the embedded browser instead, saying why.
    assert.deepEqual(result, {
      ok: false,
      error: "Chrome is open for sign-in; try again once its window closes",
      unavailable: true,
    });
    assert.equal(
      browsers.at(-1).sent.some((m) => m.method === "Page.navigate"),
      false,
    );
  });

  it("says a navigation failed when Chrome dies before the page loads", async () => {
    const { agent, allow, browsers } = setup();
    await allow("s1");
    await agent("s1", "navigate", { url: "https://public.example/" });
    browsers[0].hangNavigation = true;
    const navigating = agent("s1", "navigate", { url: "https://second.example/" });
    await new Promise((resolve) => {
      setTimeout(resolve, 100);
    });
    browsers[0].close("crashed");
    const result = await navigating;
    assert.equal(result.ok, false);
    assert.match(result.error, /tab closed before the page loaded/);
  });

  it("starts fresh tabs after Chrome restarts", async () => {
    const { agent, allow, browsers, host } = setup();
    await allow("s1");
    await agent("s1", "navigate", { url: "https://public.example/" });
    const { tabs } = await host.tabsFor(host.ownerForServer(SERVER));
    const reset = new Promise((resolve) => {
      tabs.once("reset", resolve);
    });
    browsers[0].close("crashed");
    assert.deepEqual(await reset, ["s1"]);
    assert.deepEqual(await agent("s1", "navigate", { url: "https://second.example/" }), {
      ok: true,
    });
    assert.equal(browsers.length, 2);
  });
});

describe("macChrome agent — pop-ups an agent's click opens", () => {
  // Long enough for a pop-up's guard to settle.
  const settle = () =>
    new Promise((resolve) => {
      setTimeout(resolve, 20);
    });

  it("holds a pop-up from an agent tab before its first request, so it can't reach the Mac's localhost", async () => {
    const { agent, allow, browsers } = setup();
    await allow("s1");
    await agent("s1", "navigate", { url: "https://public.example/" });
    const [browser] = browsers;
    const opener = [...browser.targets.values()].find(
      (page) => page.url === "https://public.example/",
    );
    const decisions = [];
    const original = browser.decide.bind(browser);
    browser.decide = (id, method, params, sessionId) => {
      decisions.push(method);
      return original(id, method, params, sessionId);
    };
    for (const url of ["http://127.0.0.1:8080/form-post", "http://localhost:3000/link-blank"]) {
      browser.openPopup(opener.targetId, url);
      // oxlint-disable-next-line no-await-in-loop -- one pop-up at a time
      await settle();
    }
    assert.deepEqual(browser.unguardedRequests, []);
    assert.deepEqual(decisions, ["Fetch.failRequest", "Fetch.failRequest"]);
  });

  it("lets a public pop-up from an agent tab load once guarded, and makes it the session's", async () => {
    const { agent, allow, browsers } = setup();
    await allow("s1");
    await agent("s1", "navigate", { url: "https://public.example/" });
    const [browser] = browsers;
    const opener = [...browser.targets.values()].find(
      (page) => page.url === "https://public.example/",
    );
    const popup = browser.openPopup(opener.targetId, "https://second.example/");
    await settle();
    assert.deepEqual(browser.unguardedRequests, []);
    assert.equal(popup.url, "https://second.example/");
    const listed = await agent("s1", "tabs", { params: { action: "list" } });
    assert.ok(listed.data.tabs.some((tab) => tab.tab_id === popup.targetId));
    const sent = browser.sent.filter((m) => m.sessionId && browser.sessions.get(m.sessionId)?.auto);
    const methods = sent.map((m) => m.method);
    assert.ok(
      methods.indexOf("Fetch.enable") < methods.indexOf("Runtime.runIfWaitingForDebugger"),
      "held before it runs",
    );
    await agent("s1", "tabs", { params: { action: "select", tab_id: popup.targetId } });
    const snapshot = await agent("s1", "perform", { action: "snapshot" });
    assert.equal(snapshot.ok, true, JSON.stringify(snapshot));
  });

  it("holds a page's service worker at browser level for its whole life, whichever tab started it", async () => {
    const { agent, allow, browsers } = setup();
    await allow("s1");
    await agent("s1", "navigate", { url: "https://public.example/" });
    const [browser] = browsers;
    assert.deepEqual(
      browser.autoAttach.filter.map((entry) => entry.type ?? "*"),
      ["page", "service_worker", "shared_worker", "*"],
    );
    for (const type of ["service_worker", "shared_worker"]) {
      const sid = `BW-${type}`;
      browser.sessions.set(sid, {
        targetId: `${sid}-T`,
        child: true,
        type,
        resumed: false,
        stalled: false,
        waiting: [],
      });
      browser.emit({
        method: "Target.attachedToTarget",
        params: {
          sessionId: sid,
          targetInfo: { targetId: `${sid}-T`, type, url: "https://public.example/sw.js" },
          waitingForDebugger: true,
        },
      });
      // oxlint-disable-next-line no-await-in-loop -- one worker at a time
      await settle();
      // oxlint-disable-next-line no-await-in-loop -- one worker at a time
      await settle();
      const methods = browser.commands(sid).map((m) => m.method);
      assert.deepEqual(
        methods,
        [
          "Fetch.enable",
          "Runtime.runIfWaitingForDebugger",
          "Network.enable",
          "Network.setCacheDisabled",
        ],
        type,
      );
      for (const [url, expected] of [
        ["http://127.0.0.1:9/", "Fetch.failRequest"],
        ["https://public.example/data", "Fetch.continueRequest"],
      ]) {
        // oxlint-disable-next-line no-await-in-loop -- one request at a time
        const decision = await browser.request(`${sid}-T`, url, { sessionId: sid });
        assert.equal(decision.method, expected, `${type} ${url}`);
      }
    }
  });

  it("closes a worker already running when the agent started, and withholds its origin", async () => {
    const { agent, allow, browsers } = setup();
    await allow("s1");
    await allow("s2");
    await agent("s1", "navigate", { url: "https://public.example/" });
    await agent("s2", "navigate", { url: "https://second.example/" });
    const [browser] = browsers;
    // Chrome doesn't hold a running worker's requests, so nothing is enabled on it.
    announceWorker(browser, "RUNNING", { type: "shared_worker", running: true });
    await settle();
    await settle();
    assert.deepEqual(browser.commands("RUNNING"), []);
    assert.ok(
      browser.sent.some(
        (m) => m.method === "Target.closeTarget" && m.params.targetId === "RUNNING-T",
      ),
    );
    const refused = await agent("s1", "perform", { action: "snapshot" });
    assert.match(refused.error, /was running before the agent's network policy/);
    assert.equal((await agent("s2", "perform", { action: "snapshot" })).ok, true, "another origin");
  });

  it("withholds the agent's pages of a worker's origin once it gets what the agent may not see", async () => {
    const { agent, allow, browsers } = setup();
    await allow("s1");
    await allow("s2");
    await agent("s1", "navigate", { url: "https://public.example/" });
    await agent("s2", "navigate", { url: "https://second.example/" });
    const [browser] = browsers;
    announceWorker(browser, "SHARED", { type: "shared_worker" });
    await settle();
    await settle();
    // The worker's fetch connected to a private address (a DNS answer that changed after the check).
    browser.emit({
      method: "Network.responseReceived",
      params: {
        type: "Fetch",
        response: { url: "https://public.example/data", remoteIPAddress: "10.0.0.5" },
      },
      sessionId: "SHARED",
    });
    await settle();
    await settle();
    const refused = await agent("s1", "perform", { action: "snapshot" });
    assert.equal(refused.ok, false);
    assert.match(refused.error, /shared_worker this page uses got something/);
    assert.ok(
      browser.sent.some(
        (m) => m.method === "Target.closeTarget" && m.params.targetId === "SHARED-T",
      ),
      "the worker is closed",
    );
    assert.equal(
      (await agent("s2", "perform", { action: "snapshot" })).ok,
      true,
      "another origin's page",
    );
    // Gone, it feeds no new document; the page it may have fed stays withheld until it reloads.
    browser.emit({ method: "Target.detachedFromTarget", params: { sessionId: "SHARED" } });
    await settle();
    assert.equal((await agent("s1", "perform", { action: "snapshot" })).ok, false);
    assert.deepEqual(await agent("s1", "navigate", { url: "https://public.example/again" }), {
      ok: true,
    });
    assert.equal((await agent("s1", "perform", { action: "snapshot" })).ok, true);
  });

  it("stops a service worker that ran before the hold, and keeps its site withheld for the run", async () => {
    const { agent, allow, browsers } = setup();
    await allow("s1");
    await agent("s1", "navigate", { url: "https://second.example/" });
    const [browser] = browsers;
    const scriptURL = "https://public.example/sw.js";
    browser.serviceWorkers.push({ versionId: "7", scriptURL, runningStatus: "running" });
    announceWorker(browser, "RUNNING-SW", { url: scriptURL, running: true });
    await settle();
    await settle();
    // Detached first: while attached, Chrome keeps it running and restarts it on that session.
    const detach = browser.sent.findIndex(
      (m) => m.method === "Target.detachFromTarget" && m.params.sessionId === "RUNNING-SW",
    );
    // Chrome lists its versions only after ServiceWorker.enable's reply.
    await new Promise((resolve) => {
      setTimeout(resolve, 50);
    });
    const stop = browser.sent.findIndex((m) => m.method === "ServiceWorker.stopWorker");
    assert.ok(detach >= 0 && stop > detach, "detached, then stopped");
    assert.equal(browser.sent[stop].params.versionId, "7");
    assert.equal(browser.serviceWorkers[0].runningStatus, "stopped");
    // Chrome never holds that version's requests, even restarted: its site stays withheld.
    assert.deepEqual(await agent("s1", "navigate", { url: "https://public.example/app" }), {
      ok: true,
    });
    const refused = await agent("s1", "perform", { action: "snapshot" });
    assert.match(refused.error, /service_worker this page uses was running/);
  });

  it("waits for Chrome's list of service worker versions before it calls one stopped", async () => {
    const { agent, allow, browsers } = setup();
    await allow("s1");
    await agent("s1", "navigate", { url: "https://second.example/" });
    const [browser] = browsers;
    browser.serviceWorkerSnapshotDelayMs = 100;
    const scriptURL = "https://public.example/sw.js";
    browser.serviceWorkers.push({ versionId: "9", scriptURL, runningStatus: "running" });
    // A held worker that gets something the agent may not see is stopped, then released.
    announceWorker(browser, "HELD-SW", { url: scriptURL });
    await settle();
    await settle();
    browser.emit({
      method: "Network.responseReceived",
      params: {
        type: "Fetch",
        response: { url: "https://public.example/x", remoteIPAddress: "10.0.0.5" },
      },
      sessionId: "HELD-SW",
    });
    await new Promise((resolve) => {
      setTimeout(resolve, 40);
    });
    assert.equal(
      browser.sent.some((m) => m.method === "ServiceWorker.stopWorker"),
      false,
      "nothing known yet",
    );
    await agent("s1", "navigate", { url: "https://public.example/app" });
    assert.match(
      (await agent("s1", "perform", { action: "snapshot" })).error,
      /service_worker this page uses got something/,
      "still withheld before Chrome's list came",
    );
    await new Promise((resolve) => {
      setTimeout(resolve, 150);
    });
    assert.ok(browser.sent.some((m) => m.method === "ServiceWorker.stopWorker"));
    // Stopped, it feeds no new document.
    assert.deepEqual(await agent("s1", "navigate", { url: "https://public.example/again" }), {
      ok: true,
    });
    assert.equal((await agent("s1", "perform", { action: "snapshot" })).ok, true);
  });

  it("stops every worker when Chrome's list of versions doesn't come", async () => {
    const { agent, allow, browsers } = setup();
    await allow("s1");
    await agent("s1", "navigate", { url: "https://second.example/" });
    const [browser] = browsers;
    browser.serviceWorkerSnapshotDelayMs = null;
    browser.serviceWorkers.push({
      versionId: "10",
      scriptURL: "https://public.example/sw.js",
      runningStatus: "running",
    });
    announceWorker(browser, "HELD-SW2", { url: "https://public.example/sw.js" });
    await settle();
    await settle();
    browser.emit({
      method: "Network.responseReceived",
      params: {
        type: "Fetch",
        response: { url: "https://public.example/x", remoteIPAddress: "10.0.0.5" },
      },
      sessionId: "HELD-SW2",
    });
    await new Promise((resolve) => {
      setTimeout(resolve, 1300);
    });
    assert.ok(browser.sent.some((m) => m.method === "ServiceWorker.stopAllWorkers"));
    assert.equal(browser.serviceWorkers[0].runningStatus, "stopped");
  });

  it("puts the agent's hold on a Chrome connection before anything else uses it", async () => {
    const { host, browsers } = setup();
    await host.tabsFor(host.ownerForServer(SERVER));
    const browserCommands = browsers[0].sent.filter((m) => !m.sessionId).map((m) => m.method);
    const attach = browserCommands.indexOf("Target.setAutoAttach");
    assert.ok(attach >= 0, "the hold is on with no agent action yet");
    assert.ok(attach < browserCommands.indexOf("Target.setDiscoverTargets"), "before the tabs");
  });

  it("keeps a service worker's site withheld while it won't stop", async () => {
    const { agent, allow, browsers } = setup();
    await allow("s1");
    await agent("s1", "navigate", { url: "https://second.example/" });
    const [browser] = browsers;
    const scriptURL = "https://public.example/sw.js";
    browser.serviceWorkers.push({
      versionId: "8",
      scriptURL,
      runningStatus: "running",
      stuck: true,
    });
    announceWorker(browser, "STUCK-SW", { url: scriptURL, running: true });
    await settle();
    await settle();
    assert.deepEqual(await agent("s1", "navigate", { url: "https://public.example/app" }), {
      ok: true,
    });
    const refused = await agent("s1", "perform", { action: "snapshot" });
    assert.match(refused.error, /service_worker this page uses was running/);
  });

  it("dismisses a dialog the page opens, and tells the agent what it said", async () => {
    const { agent, allow, browsers } = setup();
    await allow("s1");
    await agent("s1", "navigate", { url: "https://public.example/" });
    const [browser] = browsers;
    const [page] = [...browser.targets.values()].filter((p) => p.url === "https://public.example/");
    browser.emitToPage(page.targetId, "Page.javascriptDialogOpening", {
      type: "alert",
      message: "Hi there",
    });
    await settle();
    const handled = browser.sent.find((m) => m.method === "Page.handleJavaScriptDialog");
    assert.deepEqual(handled.params, { accept: false });
    const snapshot = await agent("s1", "perform", { action: "snapshot" });
    assert.equal(snapshot.ok, true);
    assert.equal(snapshot.notice, 'The page showed alert "Hi there"; the desktop dismissed it.');
    assert.equal((await agent("s1", "perform", { action: "snapshot" })).notice, undefined, "once");
  });

  it("leaves a worker paused, never running, when its hold can't be set", async () => {
    const { agent, allow, browsers } = setup();
    await allow("s1");
    await agent("s1", "navigate", { url: "https://public.example/" });
    const [browser] = browsers;
    browser.failChildCommand = "Fetch.enable";
    browser.sessions.set("BW-FAIL", {
      targetId: "BW-FAIL-T",
      child: true,
      type: "service_worker",
      resumed: false,
      stalled: false,
      waiting: [],
    });
    browser.emit({
      method: "Target.attachedToTarget",
      params: {
        sessionId: "BW-FAIL",
        targetInfo: {
          targetId: "BW-FAIL-T",
          type: "service_worker",
          url: "https://public.example/sw.js",
        },
        waitingForDebugger: true,
      },
    });
    await settle();
    await settle();
    assert.ok(
      !browser.commands("BW-FAIL").some((m) => m.method === "Runtime.runIfWaitingForDebugger"),
    );
  });

  it("lets go of anything else Chrome held for it, such as an extension's service worker", async () => {
    const { agent, allow, browsers } = setup();
    await allow("s1");
    await agent("s1", "navigate", { url: "https://public.example/" });
    const [browser] = browsers;
    browser.sessions.set("EXT1", {
      targetId: "EXT-T",
      child: true,
      type: "service_worker",
      waiting: [],
    });
    browser.emit({
      method: "Target.attachedToTarget",
      params: {
        sessionId: "EXT1",
        targetInfo: {
          targetId: "EXT-T",
          type: "service_worker",
          url: "chrome-extension://abcdef/background.js",
        },
        waitingForDebugger: true,
      },
    });
    await settle();
    await settle();
    assert.ok(browser.commands("EXT1").some((m) => m.method === "Runtime.runIfWaitingForDebugger"));
    assert.ok(
      browser.sent.some(
        (m) => m.method === "Target.detachFromTarget" && m.params.sessionId === "EXT1",
      ),
    );
  });

  it("turns pop-up holding on again after a failure, before it uses a tab", async () => {
    const browser = new FakeCdpBrowser();
    browser.failOnce.add("Target.setAutoAttach");
    const connection = new CdpConnection(browser.transport());
    const tabs = new MacChromeTabs(connection);
    await tabs.start();
    const agent = createMacChromeAgent(connection, tabs, {
      resolveHost: async () => ["93.184.215.14"],
    });
    const result = await agent.navigate("s1", "https://public.example/", {
      deadlineAt: Date.now() + 5000,
    });
    assert.deepEqual(result, { ok: true });
    assert.equal(browser.autoAttach?.waitForDebuggerOnStart, true);
  });

  it("resumes at once a page no agent tab opened", async () => {
    const { agent, allow, browsers } = setup();
    await allow("s1");
    await agent("s1", "navigate", { url: "https://public.example/" });
    const [browser] = browsers;
    const page = browser.openPopup(undefined, "https://second.example/");
    await settle();
    assert.equal(page.paused, false);
    assert.equal(page.url, "https://second.example/");
  });
});

describe("macChrome agent — time limits and refusals", () => {
  it("refuses an action whose time is already up, sending Chrome nothing", async () => {
    const { agent, allow, browsers } = setup();
    await allow("s1");
    await agent("s1", "navigate", { url: "https://public.example/" });
    const navigations = () => browsers[0].sent.filter((m) => m.method === "Page.navigate").length;
    const late = await agent("s1", "navigate", {
      url: "https://second.example/",
      deadlineAt: Date.now() - 1,
    });
    assert.deepEqual(late, {
      ok: false,
      error: "the browser action ran out of time before it could start; nothing was done",
    });
    assert.equal(navigations(), 1);
  });

  it("stops before navigating when the policy check outlasts the action", async () => {
    const { agent, allow, browsers } = setup();
    await allow("s1");
    await agent("s1", "navigate", { url: "https://public.example/" });
    const navigations = () => browsers[0].sent.filter((m) => m.method === "Page.navigate").length;
    // slow.example's lookup takes a second; the deadline passes while it runs, not before.
    const result = await agent("s1", "navigate", {
      url: "https://slow.example/",
      deadlineAt: Date.now() + 500,
    });
    assert.deepEqual(result, {
      ok: false,
      error: "the browser action ran out of time; it stopped before going on",
    });
    assert.equal(navigations(), 1);
  });

  it("refuses data: and blob: pages", async () => {
    const { agent, allow } = setup();
    await allow("s1");
    for (const url of [
      "data:text/html,<script>alert(1)</script>",
      "blob:https://public.example/x",
    ]) {
      // oxlint-disable-next-line no-await-in-loop -- one refusal per case
      const result = await agent("s1", "navigate", { url });
      assert.equal(result.ok, false, url);
      assert.match(result.error, /only http\/https/, url);
    }
  });

  it("opens and selects the tab it names, even when the viewer shows another", async () => {
    const { agent, allow, host, browsers } = setup();
    await allow("s1");
    await agent("s1", "navigate", { url: "https://public.example/" });
    const { tabs } = await host.tabsFor(host.ownerForServer(SERVER), SERVER);
    const shown = (await agent("s1", "tabs", { params: { action: "list" } })).data.current_tab_id;
    tabs.setShownTab("s1", shown);
    const opened = await agent("s1", "tabs", {
      params: { action: "new", url: "https://second.example/" },
    });
    const page = browsers[0].targets.get(opened.data.tab_id);
    assert.equal(page.url, "https://second.example/");
    assert.equal(browsers[0].targets.get(shown).url, "https://public.example/");
    assert.equal(
      await tabs.agentTab("s1"),
      opened.data.tab_id,
      "the viewer follows the agent's tab",
    );
    await agent("s1", "tabs", { params: { action: "select", tab_id: shown } });
    assert.equal(await tabs.agentTab("s1"), shown);
  });
});

describe("macChrome agent IPC — leases, users and availability", () => {
  it("has no renderer path that allows a session", async () => {
    const { invoke, dialogs } = setup();
    await assert.rejects(
      invoke("omnigent:mac-chrome:consent", { sessionId: "s1", op: "allow" }),
      /Unknown consent operation/,
    );
    assert.equal(await invoke("omnigent:mac-chrome:consent", { sessionId: "s1", op: "get" }), null);
    assert.equal(dialogs.length, 0);
  });

  it("runs only an action carrying the server's claim, and each only once", async () => {
    const { agent, allow } = setup();
    await allow("s1");
    const unclaimed = await agent("s1", "navigate", {
      url: "https://public.example/",
      claimToken: undefined,
    });
    assert.match(unclaimed.error, /needs the server's claim/);
    const first = await agent("s1", "navigate", {
      url: "https://public.example/",
      actionId: "baction_once",
    });
    assert.deepEqual(first, { ok: true });
    const again = await agent("s1", "navigate", {
      url: "https://public.example/",
      actionId: "baction_once",
    });
    assert.deepEqual(again, { ok: false, error: "that browser action already ran" });
  });

  it("runs each step of a claim once, in order, and refuses an unknown op before spending one", async () => {
    const { agent, allow } = setup();
    await allow("s1");
    const step = (n) => agent("s1", "screenshot", { actionId: "baction_steps", step: n });
    assert.deepEqual(await agent("s1", "nonsense", { actionId: "baction_steps", step: 1 }), {
      ok: false,
      error: "Unknown Mac Chrome operation nonsense",
    });
    assert.equal((await step(1)).ok, true, "an unknown op spent nothing");
    assert.equal((await step(2)).ok, true);
    assert.equal((await step(2)).error, "that browser action already ran");
    assert.equal((await step(1)).error, "that browser action already ran", "only forward");
    assert.equal((await step(3)).ok, true);
  });

  it("holds every step to the first one's deadline, at most the server's 30 s", async () => {
    const { agent, allow } = setup();
    await allow("s1");
    const startedAt = Date.now();
    const first = await agent("s1", "screenshot", {
      actionId: "baction_late",
      step: 1,
      deadlineAt: startedAt + 10 * 60 * 1000,
    });
    assert.equal(first.ok, true);
    const now = mock.method(Date, "now", () => startedAt + 31 * 1000);
    try {
      const later = await agent("s1", "screenshot", {
        actionId: "baction_late",
        step: 2,
        deadlineAt: startedAt + 10 * 60 * 1000,
      });
      assert.equal(later.ok, false);
      assert.match(later.error, /ran out of time/);
    } finally {
      now.mock.restore();
    }
  });

  it("says Chrome can't run here, so the relay uses the embedded browser", async () => {
    const { agent, allow, invoke } = setup({ executablePath: "/nonexistent/Google Chrome" });
    assert.deepEqual(await invoke("omnigent:mac-chrome:available", {}), {
      ok: false,
      reason: "chrome_not_installed",
    });
    await allow("s1");
    const result = await agent("s1", "navigate", { url: "https://public.example/" });
    assert.equal(result.ok, false);
    assert.equal(result.unavailable, true);
  });

  it("falls back to the embedded browser while Chrome fails to start, saying why", async () => {
    const { agent, allow } = setup({
      launcher: () => {
        throw new Error("spawn EACCES");
      },
    });
    await allow("s1");
    const failed = await agent("s1", "navigate", { url: "https://public.example/" });
    assert.equal(failed.unavailable, true);
    assert.match(failed.error, /spawn EACCES/);
    const backingOff = await agent("s1", "navigate", { url: "https://public.example/" });
    assert.equal(backingOff.unavailable, true);
    assert.match(backingOff.error, /isn't running \(Chrome did not start: spawn EACCES\)/);
  });

  it("keeps each of a server's users in their own Chrome profile", async () => {
    const { agent, allow, browsers } = setup();
    await allow("s1");
    await allow("s2");
    await agent("s1", "navigate", { url: "https://public.example/", userId: "ada@example.com" });
    await agent("s2", "navigate", { url: "https://public.example/", userId: "bob@example.com" });
    assert.equal(browsers.length, 2);
  });

  it("caps the users a server's page can name, each a Chrome profile of its own", async () => {
    const { host } = setup();
    for (let index = 0; index < 8; index += 1)
      host.ownerForServer(SERVER, `user${index}@example.com`);
    assert.ok(host.ownerForServer(SERVER, "user0@example.com"), "a known user still gets theirs");
    assert.throws(() => host.ownerForServer(SERVER, "ninth@example.com"), {
      reason: "too_many_users",
    });
    assert.ok(host.ownerForServer("https://other.example.com", "ninth@example.com"), "per server");
  });

  it("tells the viewer when it blocked a request in an agent's tab", async () => {
    const { agent, allow, browsers, host } = setup();
    await allow("s1");
    await agent("s1", "navigate", { url: "https://public.example/" });
    const blocked = new Promise((resolve) => {
      host.events.once("agent-tab-blocked", resolve);
    });
    const [browser] = browsers;
    const page = [...browser.targets.values()].find((p) => p.url === "https://public.example/");
    await browser.request(page.targetId, "http://192.168.1.1/admin");
    const event = await blocked;
    assert.equal(event.server, SERVER);
    assert.equal(event.sessionId, "s1");
    assert.equal(event.url, "http://192.168.1.1/admin");
  });
});

describe("macChrome agent — localhost, by the in-app browser's rule", () => {
  // main.js's hooks, stubbed: the session's host is this Mac ("mac"), an SSH host the user
  // allowed ("devbox"), a remote host the user trusts ("remote"), or another machine
  // ("elsewhere").
  function localhostHooks({ allowPreview = false } = {}) {
    const calls = [];
    return {
      calls,
      getAgentContextForEvent: (_event, opts) => ({
        sourceHostId: opts?.sourceHostId ?? null,
        ...(opts?.sourceHostId === "mac" ? { hostIsThisMachine: true } : {}),
        ...(opts?.sourceHostId === "devbox" ? { hostIsSshPreview: true } : {}),
        ...(opts?.sourceHostId === "remote" ? { hostIsTrustedRemotePreview: true } : {}),
      }),
      allowsLocalhost: (_event, context) =>
        context.hostIsThisMachine === true ||
        context.hostIsSshPreview === true ||
        context.hostIsTrustedRemotePreview === true,
      recoverAgentNavigationForEvent: async () => {
        calls.push("recover");
        return false;
      },
      requestPreviewHostForEvent: async () => {
        calls.push("ask ssh");
        return allowPreview;
      },
      requestTrustedRemoteHostForEvent: async () => {
        calls.push("ask trust");
        return false;
      },
      getAgentNavigationHintForEvent: () => "Trust the host in Settings, then retry.",
    };
  }
  const hostOptions = (sourceHostId) => ({
    sessionHostProtocol: 1,
    sshPreviewProtocol: 1,
    trustedRemotePreviewProtocol: 1,
    sourceHostId,
  });

  it("opens this Mac's localhost, and an allowed SSH or trusted host's forwarded one", async () => {
    const { agent, allow } = setup({ localhost: localhostHooks() });
    await allow("s1");
    await allow("s2");
    await allow("s3");
    for (const [sessionId, host, markers] of [
      ["s1", "mac", { hostIsThisMachine: true }],
      // As the in-app browser reports it, so the relay doesn't remember it as a managed host.
      ["s2", "devbox", { sshPreviewHost: true }],
      ["s3", "remote", { trustedRemotePreviewHost: true }],
    ]) {
      // oxlint-disable-next-line no-await-in-loop -- one session at a time
      const opened = await agent(sessionId, "navigate", {
        url: "http://localhost:3000/",
        hostOptions: hostOptions(host),
      });
      assert.deepEqual(opened, { ok: true, ...markers }, host);
      // oxlint-disable-next-line no-await-in-loop -- one session at a time
      const snapshot = await agent(sessionId, "perform", {
        action: "snapshot",
        hostOptions: hostOptions(host),
      });
      assert.equal(snapshot.ok, true, host);
    }
  });

  it("refuses another machine's session the Mac's localhost, recovering as the in-app browser does", async () => {
    const hooks = localhostHooks();
    const { agent, allow, browsers } = setup({ localhost: hooks });
    await allow("s1");
    const refused = await agent("s1", "navigate", {
      url: "http://localhost:3000/",
      hostOptions: hostOptions("elsewhere"),
    });
    assert.equal(refused.ok, false);
    assert.match(refused.error, /localhost.*Trust the host in Settings, then retry\./);
    assert.equal(refused.localhostBlocked, undefined, "not passed to the renderer");
    assert.deepEqual(hooks.calls, ["recover", "ask ssh", "ask trust"]);
    assert.equal(browsers[0].sent.filter((m) => m.method === "Page.navigate").length, 0);
    // Other private addresses stay refused even for this Mac's own session.
    const lan = await agent("s1", "navigate", {
      url: "http://192.168.1.10/",
      hostOptions: hostOptions("mac"),
    });
    assert.equal(lan.ok, false);
  });

  it("hands the session's managed-host hints to the in-app recovery and hint, as browserIpc does", async () => {
    const hooks = localhostHooks();
    const seen = [];
    hooks.recoverAgentNavigationForEvent = async (_event, _url, ...hints) => {
      seen.push(["recover", ...hints.slice(0, 3)]);
      return false;
    };
    hooks.getAgentNavigationHintForEvent = (_event, _url, ...hints) => {
      seen.push(["hint", ...hints.slice(0, 3)]);
      return null;
    };
    const { agent, allow } = setup({ localhost: hooks });
    await allow("s1");
    const refused = await agent("s1", "navigate", {
      url: "http://localhost:3000/",
      hostOptions: {
        ...hostOptions("elsewhere"),
        rememberedHostId: "managed-1",
        sourceIsManagedHost: true,
      },
    });
    assert.equal(refused.ok, false);
    assert.deepEqual(seen, [
      ["recover", "elsewhere", "managed-1", true],
      ["hint", "elsewhere", "managed-1", true],
    ]);
  });

  it("tells the renderer to check the session's host again once the user allows the preview", async () => {
    const { agent, allow } = setup({ localhost: localhostHooks({ allowPreview: true }) });
    await allow("s1");
    const answer = await agent("s1", "navigate", {
      url: "http://localhost:3000/",
      hostOptions: hostOptions("elsewhere"),
    });
    assert.equal(answer.ok, false);
    assert.equal(answer.retryWithFreshHost, true);
    assert.match(answer.navigationRetryToken, /^[0-9a-f-]{36}$/);
  });

  it("asks the localhost rule for every request, so a host no longer allowed is refused at once", async () => {
    const hooks = localhostHooks();
    let trusted = true;
    hooks.allowsLocalhost = (_event, context) => trusted && context.hostIsSshPreview === true;
    const { agent, allow, browsers } = setup({ localhost: hooks });
    await allow("s1");
    assert.deepEqual(
      await agent("s1", "navigate", {
        url: "http://localhost:3000/",
        hostOptions: hostOptions("devbox"),
      }),
      { ok: true, sshPreviewHost: true },
    );
    const [browser] = browsers;
    const tab = [...browser.targets.values()].find((p) => p.url === "http://localhost:3000/");
    assert.equal(
      (await browser.request(tab.targetId, "http://localhost:3000/poll")).method,
      "Fetch.continueRequest",
    );
    // The user removes the host: the page's next request is refused, with no agent action between.
    trusted = false;
    assert.equal(
      (await browser.request(tab.targetId, "http://localhost:3000/poll")).method,
      "Fetch.failRequest",
    );
  });

  it("lets a worker open localhost only for its own origin's pages, and only while they may", async () => {
    const hooks = localhostHooks();
    let trusted = true;
    hooks.allowsLocalhost = (_event, context) => trusted && context.hostIsThisMachine === true;
    const { agent, allow, browsers } = setup({ localhost: hooks });
    await allow("s1");
    await allow("s2");
    await agent("s1", "navigate", {
      url: "http://localhost:3000/",
      hostOptions: hostOptions("mac"),
    });
    // Another session's page, which may not open localhost, doesn't change this worker's rule.
    await agent("s2", "navigate", {
      url: "https://public.example/",
      hostOptions: hostOptions("elsewhere"),
    });
    const [browser] = browsers;
    announceWorker(browser, "DEV-SW", { url: "http://localhost:3000/sw.js" });
    announceWorker(browser, "OTHER-SW", { url: "https://other.example/sw.js" });
    await tick();
    await tick();
    const ask = async (sid, url) =>
      (await browser.request(`${sid}-T`, url, { sessionId: sid })).method;
    assert.equal(await ask("DEV-SW", "http://localhost:3000/api"), "Fetch.continueRequest");
    assert.equal(
      await ask("OTHER-SW", "http://localhost:3000/api"),
      "Fetch.failRequest",
      "no page of its own",
    );
    trusted = false;
    assert.equal(await ask("DEV-SW", "http://localhost:3000/api"), "Fetch.failRequest", "at once");
  });

  it("keeps refusing a tab whose previous host's page it couldn't clear", async () => {
    const { agent, allow, browsers } = setup({ localhost: localhostHooks() });
    await allow("s1");
    await agent("s1", "navigate", {
      url: "http://localhost:3000/",
      hostOptions: hostOptions("mac"),
    });
    const [browser] = browsers;
    browser.failNavigationTo = "about:blank";
    const moved = await agent("s1", "perform", {
      action: "snapshot",
      hostOptions: hostOptions("elsewhere"),
    });
    assert.deepEqual(moved, { ok: false, error: "Unable to clear the previous browser page" });
    const again = await agent("s1", "perform", {
      action: "snapshot",
      hostOptions: hostOptions("elsewhere"),
    });
    assert.deepEqual(again, {
      ok: false,
      error: "The previous browser page is no longer available",
    });
    // Its localhost is off meanwhile, whatever the host.
    const tab = [...browser.targets.values()].find((p) => p.url === "http://localhost:3000/");
    assert.equal(
      (await browser.request(tab.targetId, "http://localhost:3000/x")).method,
      "Fetch.failRequest",
    );
    // Once Chrome can clear it, a navigation goes on from the blank page.
    browser.failNavigationTo = null;
    assert.deepEqual(
      await agent("s1", "navigate", {
        url: "https://public.example/",
        hostOptions: hostOptions("elsewhere"),
      }),
      { ok: true },
    );
  });

  it("clears a page from the session's previous host's localhost when its host changes", async () => {
    const { agent, allow, browsers } = setup({ localhost: localhostHooks() });
    await allow("s1");
    assert.deepEqual(
      await agent("s1", "navigate", {
        url: "http://localhost:3000/",
        hostOptions: hostOptions("mac"),
      }),
      { ok: true, hostIsThisMachine: true },
    );
    const listTabs = async (host) =>
      (await agent("s1", "tabs", { params: { action: "list" }, hostOptions: hostOptions(host) }))
        .data.tabs;
    assert.equal((await listTabs("mac"))[0].url, "http://localhost:3000/");
    // Listed under the new host, the previous host's page isn't named either.
    const [listed] = await listTabs("elsewhere");
    assert.deepEqual(
      { url: listed.url, title: listed.title, withheld: listed.withheld },
      { url: "", title: "", withheld: true },
    );
    const moved = await agent("s1", "perform", {
      action: "snapshot",
      hostOptions: hostOptions("elsewhere"),
    });
    assert.deepEqual(moved, {
      ok: false,
      error: "Session host changed; the previous browser page is no longer available",
    });
    const blanked = browsers[0].sent.filter(
      (m) => m.method === "Page.navigate" && m.params.url === "about:blank",
    );
    assert.equal(blanked.length, 1);
    // A navigation goes on from there, under the new host's rule.
    assert.deepEqual(
      await agent("s1", "navigate", {
        url: "https://public.example/",
        hostOptions: hostOptions("elsewhere"),
      }),
      { ok: true },
    );
  });

  it("refuses a history move to a page the session may no longer open, before Chrome loads it", async () => {
    const hooks = localhostHooks();
    let trusted = true;
    hooks.allowsLocalhost = (_event, context) => trusted && context.hostIsSshPreview === true;
    const { agent, allow, browsers } = setup({ localhost: hooks });
    await allow("s1");
    const devbox = { hostOptions: hostOptions("devbox") };
    await agent("s1", "navigate", { url: "http://localhost:3000/", ...devbox });
    await agent("s1", "navigate", { url: "https://public.example/", ...devbox });
    const [browser] = browsers;
    const historyMoves = () =>
      browser.sent.filter((m) => ["Page.navigateToHistoryEntry", "Page.reload"].includes(m.method))
        .length;
    trusted = false;
    const back = await agent("s1", "perform", { action: "go_back", ...devbox });
    assert.equal(back.ok, false);
    assert.match(back.error, /localhost/);
    assert.equal(historyMoves(), 0, "Chrome was never asked");
    // Allowed, it goes back; then a reload of that page is refused once it no longer is.
    trusted = true;
    const allowed = await agent("s1", "perform", { action: "go_back", ...devbox });
    assert.equal(allowed.ok, true);
    assert.equal(JSON.parse(allowed.result).url, "http://localhost:3000/");
    trusted = false;
    const reload = await agent("s1", "perform", { action: "reload", ...devbox });
    assert.equal(reload.ok, false);
    assert.equal(historyMoves(), 1);
  });
});

describe("macChrome agent — page data only from a document the agent may read", () => {
  const settle = () =>
    new Promise((resolve) => {
      setTimeout(resolve, 20);
    });
  const SECRET = "secret-7f3a";

  // A page the watch withholds (Chrome connected to a private address for it), whose title,
  // URL and dialogs carry SECRET.
  async function withheldPage() {
    const ctx = setup();
    await ctx.allow("s1");
    await ctx.agent("s1", "navigate", { url: "https://public.example/" });
    const [browser] = ctx.browsers;
    browser.titleFor = (url) => `Title ${SECRET} of ${url}`;
    await ctx.agent("s1", "navigate", { url: `https://public.example/${SECRET}` });
    const readable = await ctx.agent("s1", "perform", { action: "reload" });
    assert.match(readable.result, new RegExp(SECRET), "named while it may be read");
    browser.ipFor = () => "10.9.9.9";
    await ctx.agent("s1", "perform", { action: "reload" });
    const page = [...browser.targets.values()].find((p) => p.url.includes(SECRET));
    const dialog = (message) => {
      browser.emitToPage(page.targetId, "Page.javascriptDialogOpening", {
        type: "alert",
        message,
      });
      return settle();
    };
    return { ...ctx, browser, page, dialog };
  }

  const actions = [
    ["snapshot", (agent) => agent("s1", "perform", { action: "snapshot" })],
    ["screenshot", (agent) => agent("s1", "screenshot")],
    ["click", (agent) => agent("s1", "perform", { action: "click", params: { ref: 1 } })],
    ["type", (agent) => agent("s1", "perform", { action: "type", params: { ref: 1, text: "x" } })],
    ["press_key", (agent) => agent("s1", "perform", { action: "press_key", params: { key: "a" } })],
    [
      "scroll",
      (agent) => agent("s1", "perform", { action: "scroll", params: { direction: "down" } }),
    ],
    ["hover", (agent) => agent("s1", "perform", { action: "hover", params: { ref: 1 } })],
    ["check", (agent) => agent("s1", "perform", { action: "check", params: { ref: 1 } })],
    [
      "select_option",
      (agent) =>
        agent("s1", "perform", { action: "select_option", params: { ref: 1, value: "a" } }),
    ],
    ["check_page", (agent) => agent("s1", "perform", { action: "check_page" })],
    ["reload", (agent) => agent("s1", "perform", { action: "reload" })],
    ["go_back", (agent) => agent("s1", "perform", { action: "go_back" })],
    ["go_forward", (agent) => agent("s1", "perform", { action: "go_forward" })],
    ["navigate", (agent) => agent("s1", "navigate", { url: "https://second.example/" })],
    ["tabs list", (agent) => agent("s1", "tabs", { params: { action: "list" } })],
    ["tabs new", (agent) => agent("s1", "tabs", { params: { action: "new" } })],
  ];

  it("returns nothing of a withheld document from any action, its dialogs included", async () => {
    for (const [name, run] of actions) {
      // oxlint-disable-next-line no-await-in-loop -- one page per action, one at a time
      const { agent, dialog } = await withheldPage();
      // oxlint-disable-next-line no-await-in-loop -- the dialog before the action it tells of
      await dialog(`dialog ${SECRET}`);
      // oxlint-disable-next-line no-await-in-loop -- one action at a time
      const result = await run(agent);
      assert.equal(
        JSON.stringify(result).includes(SECRET),
        false,
        `${name}: ${JSON.stringify(result)}`,
      );
    }
  });

  it("refuses a history move that loads a withheld page, naming nothing of it", async () => {
    const { agent, browser } = await withheldPage();
    browser.ipFor = () => "93.184.215.14";
    await agent("s1", "perform", { action: "reload" });
    browser.ipFor = () => "10.9.9.9";
    const reload = await agent("s1", "perform", { action: "reload" });
    assert.equal(reload.ok, false);
    assert.equal(reload.result, undefined);
    assert.equal(JSON.stringify(reload).includes(SECRET), false);
  });

  it("tells a withheld page's dialogs only by kind, and at most three of any page's", async () => {
    const withheld = await withheldPage();
    await withheld.dialog(`alert ${SECRET}`);
    const refused = await withheld.agent("s1", "perform", { action: "snapshot" });
    assert.equal(refused.ok, false);
    assert.equal(refused.notice, "The page showed a dialog (alert); the desktop dismissed it.");
    const { agent, allow, browsers } = setup();
    await allow("s1");
    await agent("s1", "navigate", { url: "https://public.example/" });
    const [browser] = browsers;
    const [page] = [...browser.targets.values()].filter((p) => p.url === "https://public.example/");
    for (let n = 1; n <= 5; n += 1) {
      browser.emitToPage(page.targetId, "Page.javascriptDialogOpening", {
        type: "alert",
        message: `n${n}`,
      });
    }
    await settle();
    const told = await agent("s1", "perform", { action: "snapshot" });
    assert.equal(
      told.notice,
      'The page showed alert "n1", alert "n2", alert "n3", 2 more dialogs; the desktop dismissed it.',
    );
    assert.equal(browser.sent.filter((m) => m.method === "Page.handleJavaScriptDialog").length, 5);
  });

  it("runs nothing for a session whose consent is revoked while Chrome starts, even allowed again", async () => {
    for (const allowedAgain of [false, true]) {
      const browsers = [];
      let release;
      const released = new Promise((resolve) => {
        release = resolve;
      });
      // Chrome starts only once released: its pipe carries nothing until then.
      const deferred = fakeLauncher(browsers);
      const launcher = (options) => {
        const launched = deferred(options);
        const { send } = launched.transport;
        launched.transport.send = (text) => {
          void released.then(() => send(text));
        };
        return launched;
      };
      const { agent, allow, invoke } = setup({ launcher });
      // oxlint-disable-next-line no-await-in-loop -- one case at a time
      await allow("s1");
      const pending = agent("s1", "navigate", { url: "https://public.example/" });
      // oxlint-disable-next-line no-await-in-loop -- Chrome is starting
      await settle();
      // oxlint-disable-next-line no-await-in-loop -- the revoke lands while it starts
      await invoke("omnigent:mac-chrome:consent", { sessionId: "s1", op: "revoke" });
      // oxlint-disable-next-line no-await-in-loop -- a new grant doesn't revive the old step
      if (allowedAgain) await allow("s1");
      release();
      // oxlint-disable-next-line no-await-in-loop -- one case at a time
      const result = await pending;
      assert.deepEqual(
        result,
        { ok: false, error: "this session's agent may not use your Mac's Chrome" },
        `allowed again: ${allowedAgain}`,
      );
      assert.equal(
        browsers.some((b) => b.sent.some((m) => m.method === "Page.navigate")),
        false,
      );
    }
  });

  it("refuses every download, and tells the agent one was blocked without naming it", async () => {
    const { agent, allow, browsers } = setup();
    await allow("s1");
    await agent("s1", "navigate", { url: "https://public.example/" });
    const [browser] = browsers;
    const denied = browser.sent.findIndex((m) => m.method === "Browser.setDownloadBehavior");
    assert.deepEqual(browser.sent[denied].params, { behavior: "deny", eventsEnabled: true });
    const firstNavigate = browser.sent.findIndex((m) => m.method === "Page.navigate");
    assert.ok(denied < firstNavigate, "before the agent loads anything");
    const [page] = [...browser.targets.values()].filter((p) => p.url === "https://public.example/");
    for (const guid of ["g1", "g2"]) {
      browser.emit({
        method: "Browser.downloadWillBegin",
        params: {
          frameId: page.frameId,
          guid,
          url: `https://public.example/${SECRET}.zip`,
          suggestedFilename: `${SECRET}.zip`,
        },
      });
    }
    await settle();
    const told = await agent("s1", "perform", { action: "snapshot" });
    assert.equal(told.ok, true);
    assert.equal(told.notice, "The page tried to download 2 files; the desktop blocked them.");
    assert.equal((await agent("s1", "perform", { action: "snapshot" })).notice, undefined, "once");
  });

  it("refuses a claim's later step once its session was revoked, even if allowed again", async () => {
    const { agent, allow, invoke, browsers } = setup();
    await allow("s1");
    const claim = { actionId: "baction_regrant", claimToken: "tok" };
    const first = await agent("s1", "navigate", {
      url: "https://public.example/",
      ...claim,
      step: 1,
    });
    assert.equal(first.ok, true);
    await invoke("omnigent:mac-chrome:consent", { sessionId: "s1", op: "revoke" });
    await allow("s1");
    const navigations = browsers[0].sent.filter((m) => m.method === "Page.navigate").length;
    const later = await agent("s1", "navigate", {
      url: "https://second.example/",
      ...claim,
      step: 2,
    });
    assert.deepEqual(later, {
      ok: false,
      error: "this session's agent may not use your Mac's Chrome",
    });
    assert.equal(browsers[0].sent.filter((m) => m.method === "Page.navigate").length, navigations);
    // A new claim, under the new grant, runs.
    assert.equal((await agent("s1", "navigate", { url: "https://second.example/" })).ok, true);
  });
});

describe("macChrome agent — a step's guard, checked as each command goes out", () => {
  const NO_CONSENT = "this session's agent may not use your Mac's Chrome";
  const until = async (condition) => {
    for (let i = 0; i < 200 && !condition(); i += 1) {
      // oxlint-disable-next-line no-await-in-loop -- polls until the step reaches it
      await new Promise((resolve) => {
        setTimeout(resolve, 5);
      });
    }
    assert.ok(condition(), "the step reached its wait");
  };
  // A DNS answer for held.example that comes only once released.
  function heldDns() {
    let release;
    const released = new Promise((resolve) => {
      release = resolve;
    });
    const dns = { waiting: false, release };
    dns.resolveHost = async (hostname) => {
      if (hostname !== "held.example") return ADDRESSES[hostname] ?? [];
      dns.waiting = true;
      await released;
      return ["93.184.215.40"];
    };
    return dns;
  }
  const revoke = (invoke) =>
    invoke("omnigent:mac-chrome:consent", { sessionId: "s1", op: "revoke" });
  const sentOf = (browser, method) => browser.sent.filter((m) => m.method.startsWith(method));

  it("sends no navigation revoked while its DNS answer was awaited", async () => {
    const dns = heldDns();
    const { agent, allow, invoke, browsers } = setup({ resolveHost: dns.resolveHost });
    await allow("s1");
    await agent("s1", "navigate", { url: "https://public.example/" });
    const pending = agent("s1", "navigate", { url: "https://held.example/" });
    await until(() => dns.waiting);
    await revoke(invoke);
    const before = sentOf(browsers[0], "Page.navigate").length;
    dns.release();
    assert.deepEqual(await pending, { ok: false, error: NO_CONSENT });
    assert.equal(sentOf(browsers[0], "Page.navigate").length, before);
  });

  it("sends no input revoked while its tab was attached", async () => {
    const { agent, allow, invoke, browsers } = setup();
    await allow("s1");
    await allow("s2");
    await agent("s2", "navigate", { url: "https://public.example/" });
    const [browser] = browsers;
    const release = browser.holdNext("Target.attachToTarget");
    const pending = agent("s1", "perform", { action: "click", params: { ref: 1 } });
    await until(() => !browser.held.has("Target.attachToTarget"));
    await revoke(invoke);
    release();
    assert.deepEqual(await pending, { ok: false, error: NO_CONSENT });
    assert.equal(sentOf(browser, "Input.").length, 0);
  });

  it("opens no tab revoked while its URL's DNS answer was awaited", async () => {
    const dns = heldDns();
    const { agent, allow, invoke, browsers } = setup({ resolveHost: dns.resolveHost });
    await allow("s1");
    await agent("s1", "navigate", { url: "https://public.example/" });
    const pending = agent("s1", "tabs", {
      params: { action: "new", url: "https://held.example/" },
    });
    await until(() => dns.waiting);
    await revoke(invoke);
    const before = sentOf(browsers[0], "Target.createTarget").length;
    dns.release();
    assert.deepEqual(await pending, { ok: false, error: NO_CONSENT });
    assert.equal(sentOf(browsers[0], "Target.createTarget").length, before);
  });

  it("sends no localhost retry revoked while the user's recovery dialog was open", async () => {
    let answer;
    const answered = new Promise((resolve) => {
      answer = resolve;
    });
    let recovered = false;
    let asking = false;
    const localhost = {
      getAgentContextForEvent: (_event, opts) => ({ sourceHostId: opts?.sourceHostId ?? null }),
      allowsLocalhost: () => recovered,
      recoverAgentNavigationForEvent: async () => {
        asking = true;
        await answered;
        recovered = true;
        return true;
      },
    };
    const { agent, allow, invoke, browsers } = setup({ localhost });
    await allow("s1");
    await agent("s1", "navigate", { url: "https://public.example/" });
    const pending = agent("s1", "navigate", {
      url: "http://localhost:3000/",
      hostOptions: { sourceHostId: "elsewhere" },
    });
    await until(() => asking);
    await revoke(invoke);
    answer();
    assert.deepEqual(await pending, { ok: false, error: NO_CONSENT });
    assert.equal(
      browsers[0].sent.some(
        (m) => m.method === "Page.navigate" && m.params.url.includes("localhost"),
      ),
      false,
    );
  });

  // Every DevTools method name in the agent's code, read from its source (an event's name too:
  // Chrome sends those, so checking them changes nothing).
  const SOURCES = [
    "macChromeAgent.js",
    "macChromeWatch.js",
    "macChromeTabs.js",
    "macChromeCdp.js",
    "browserInput.js",
    "agentBrowserActions.js",
  ];
  const sentMethods = [
    ...new Set(
      SOURCES.flatMap((file) =>
        [
          ...fs
            .readFileSync(path.join(__dirname, "..", "src", file), "utf8")
            .matchAll(
              /"((?:Page|Input|Target|Runtime|DOM|Emulation|Browser|Fetch|Network|ServiceWorker|Accessibility)\.[a-z][A-Za-z]+)"/g,
            ),
        ].map((match) => match[1]),
      ),
    ),
  ].sort();

  it("checks every side-effecting command a step sends, and only reads and the hold go unchecked", async () => {
    assert.deepEqual(
      [...UNCHECKED_METHODS].sort(),
      [
        "Browser.getVersion",
        "Browser.setDownloadBehavior",
        "Fetch.continueRequest",
        "Fetch.enable",
        "Fetch.failRequest",
        "Network.enable",
        "Network.setBypassServiceWorker",
        "Network.setCacheDisabled",
        "Page.enable",
        "Page.getFrameTree",
        "Page.getLayoutMetrics",
        "Page.getNavigationHistory",
        "Page.handleJavaScriptDialog",
        "Runtime.enable",
        "ServiceWorker.enable",
        "ServiceWorker.stopAllWorkers",
        "ServiceWorker.stopWorker",
        "Target.attachToTarget",
        "Target.detachFromTarget",
        "Target.getTargetInfo",
        "Target.getTargets",
        "Target.setAutoAttach",
        "Target.setDiscoverTargets",
      ],
      "an unchecked command is a reviewed choice",
    );
    const checked = sentMethods.filter((method) => !UNCHECKED_METHODS.has(method));
    for (const method of [
      "Page.navigate",
      "Page.reload",
      "Page.navigateToHistoryEntry",
      "Input.dispatchMouseEvent",
      "Input.dispatchKeyEvent",
      "Input.insertText",
      "Target.createTarget",
      "Target.closeTarget",
      "Target.activateTarget",
      "Runtime.evaluate",
      "Runtime.callFunctionOn",
    ]) {
      assert.ok(checked.includes(method), `${method} is sent, and checked`);
    }
    const browser = new FakeCdpBrowser();
    const connection = new CdpConnection(browser.transport());
    for (const method of checked) {
      // oxlint-disable-next-line no-await-in-loop -- one command at a time
      await assert.rejects(
        runStep(
          () => NO_CONSENT,
          () => connection.send(method, {}),
        ),
        { message: NO_CONSENT },
        method,
      );
    }
    assert.deepEqual(
      browser.sent.map((m) => m.method),
      [],
      "none reached Chrome",
    );
    // A step that may act sends them; and outside any step nothing is checked.
    await runStep(
      () => null,
      () => connection.send("Target.getTargets"),
    );
    await runStep(
      () => NO_CONSENT,
      () => connection.send("Page.getFrameTree"),
    ).catch(() => {});
    await connection.send("Target.activateTarget", { targetId: "nope" }).catch(() => {});
    assert.deepEqual(
      browser.sent.map((m) => m.method),
      ["Target.getTargets", "Page.getFrameTree", "Target.activateTarget"],
    );
  });
});
