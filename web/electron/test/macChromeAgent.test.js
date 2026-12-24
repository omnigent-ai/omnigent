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

function setup({ consentAnswers = [], executablePath, resolveHost, resolveProxy, launcher } = {}) {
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
  it("navigates, refusing private addresses before Chrome is asked", async () => {
    const { agent, allow, browsers } = setup();
    await allow("s1");
    assert.deepEqual(await agent("s1", "navigate", { url: "https://public.example/" }), {
      ok: true,
    });
    const [browser] = browsers;
    const navigations = () => browser.sent.filter((m) => m.method === "Page.navigate").length;
    for (const url of [
      "http://10.0.0.1/",
      "http://192.168.1.1/",
      "http://169.254.169.254/latest/meta-data/",
      "https://unknown.example/",
    ]) {
      // oxlint-disable-next-line no-await-in-loop -- one refusal per case
      const result = await agent("s1", "navigate", { url });
      assert.equal(result.ok, false, url);
      assert.match(result.error, /blocked/, url);
    }
    assert.equal(navigations(), 1);
  });

  it("reports a history step only once the tab is at its entry, or a reload's new page, and loaded", async () => {
    const { agent, allow, browsers } = setup();
    await allow("s1");
    await agent("s1", "navigate", { url: "https://public.example/" });
    await agent("s1", "navigate", { url: "https://second.example/" });
    const [browser] = browsers;
    // Chrome takes the commands, and the tab stays where it was.
    browser.ignoreHistory = true;
    for (const action of ["go_back", "reload"]) {
      // oxlint-disable-next-line no-await-in-loop -- one step at a time
      const stayed = await agent("s1", "perform", { action });
      assert.deepEqual(
        stayed,
        { ok: false, error: "the page stayed where it was; take a snapshot to see where it is" },
        action,
      );
    }
    browser.ignoreHistory = false;
    const back = await agent("s1", "perform", { action: "go_back" });
    assert.equal(back.ok, true, JSON.stringify(back));
    assert.equal(JSON.parse(back.result).url, "https://public.example/");
    assert.equal((await agent("s1", "perform", { action: "reload" })).ok, true);
    // A load that never finishes isn't a step that happened.
    browser.hangLoads = true;
    const slow = await agent("s1", "perform", { action: "reload", deadlineAt: Date.now() + 1500 });
    assert.deepEqual(slow, {
      ok: false,
      error: "the page didn't finish loading in time; take a snapshot to see where it is",
    });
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

  it("holds a pop-up from an agent tab before its first request, so it can't reach a private address", async () => {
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
    for (const url of ["http://192.168.1.1/form-post", "http://10.0.0.1/link-blank"]) {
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
        ["http://192.168.1.1/", "Fetch.failRequest"],
        ["http://127.0.0.1:65151/", "Fetch.continueRequest"],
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

describe("macChrome agent — the Mac's own loopback, for any session", () => {
  // The Mac resolves these to loopback (as Okta FastPass's name does) or to a private address.
  const LOOPBACK_DNS = {
    "fastpass.authenticatorlocalprod.com": ["127.0.0.1"],
    "127.0.0.1.nip.io": ["127.0.0.1"],
    "10.0.0.1.nip.io": ["10.0.0.1"],
    "mixed.example": ["127.0.0.1", "10.0.0.1"],
  };
  const resolveHost = async (hostname) => LOOPBACK_DNS[hostname] ?? ADDRESSES[hostname] ?? [];
  // A remote host's session (an SSH or managed host's): a newer web app sends main nothing of
  // its host, whichever it is.
  const remote = {};

  it("grants Chrome's loopback permission, and no other local network one, before the agent loads anything", async () => {
    const { agent, allow, browsers } = setup();
    await allow("s1");
    await agent("s1", "navigate", { url: "https://public.example/" });
    const [browser] = browsers;
    const grants = browser.sent.filter((m) => m.method === "Browser.setPermission");
    assert.deepEqual(
      grants.map((m) => m.params),
      [{ permission: { name: "loopback-network" }, setting: "granted" }],
    );
    const granted = browser.sent.indexOf(grants[0]);
    assert.ok(granted < browser.sent.findIndex((m) => m.method === "Page.navigate"));
  });

  it("runs an older web app's localhost navigation in its embedded browser, so it learns no host", async () => {
    const { agent, allow, browsers } = setup();
    await allow("s1");
    // An older web app sends the session's host; it would take a loaded localhost page as
    // proof that host is its managed one.
    const legacy = {
      hostOptions: { sessionHostProtocol: 1, sourceHostId: "remote-host", rememberedHostId: "m" },
    };
    const refused = await agent("s1", "navigate", { url: "http://localhost:3000/", ...legacy });
    assert.equal(refused.ok, false);
    assert.equal(refused.unavailable, true, "the relay runs it embedded");
    assert.match(refused.error, /reload it to open localhost there/);
    assert.equal(browsers[0]?.sent.filter((m) => m.method === "Page.navigate").length ?? 0, 0);
    // Its other pages run on the Mac's Chrome; a newer web app's localhost does too.
    assert.deepEqual(await agent("s1", "navigate", { url: "https://public.example/", ...legacy }), {
      ok: true,
    });
    assert.deepEqual(await agent("s1", "navigate", { url: "http://localhost:3000/" }), {
      ok: true,
    });
  });

  it("opens the Mac's localhost for a remote host's session", async () => {
    const { agent, allow, browsers } = setup({ resolveHost });
    await allow("s1");
    for (const url of [
      "http://localhost:3000/",
      "http://127.0.0.1:65151/",
      "http://[::1]:8080/",
      "https://fastpass.authenticatorlocalprod.com:65151/",
      "http://127.0.0.1.nip.io/",
    ]) {
      // oxlint-disable-next-line no-await-in-loop -- one navigation at a time
      assert.deepEqual(await agent("s1", "navigate", { url, ...remote }), { ok: true }, url);
    }
    const navigated = browsers[0].sent.filter((m) => m.method === "Page.navigate");
    assert.equal(navigated.length, 5);
    const snapshot = await agent("s1", "perform", { action: "snapshot", ...remote });
    assert.equal(snapshot.ok, true);
    const opened = await agent("s1", "tabs", {
      params: { action: "new", url: "http://localhost:4000/" },
      ...remote,
    });
    assert.equal(opened.ok, true, JSON.stringify(opened));
  });

  it("lets an agent tab's page and its worker fetch the Mac's loopback, by address or by a name that resolves only to it", async () => {
    const { agent, allow, browsers } = setup({ resolveHost });
    await allow("s1");
    await agent("s1", "navigate", { url: "https://public.example/", ...remote });
    const [browser] = browsers;
    const tab = [...browser.targets.values()].find((p) => p.url === "https://public.example/");
    for (const url of [
      "http://127.0.0.1:65151/probe",
      "http://localhost:65111/probe",
      "https://fastpass.authenticatorlocalprod.com:65151/probe",
      "ws://127.0.0.1:65151/socket",
    ]) {
      // oxlint-disable-next-line no-await-in-loop -- one request at a time
      assert.equal((await browser.request(tab.targetId, url)).method, "Fetch.continueRequest", url);
    }
    // Its response from the Mac's loopback leaves the page readable.
    const snapshot = await agent("s1", "perform", { action: "snapshot", ...remote });
    assert.equal(snapshot.ok, true);
    // Its worker's too, and no other private address.
    announceWorker(browser, "SW", { url: "https://public.example/sw.js" });
    await tick();
    await tick();
    const ask = async (url) => (await browser.request("SW-T", url, { sessionId: "SW" })).method;
    assert.equal(await ask("http://127.0.0.1:65151/probe"), "Fetch.continueRequest");
    assert.equal(await ask("http://192.168.1.1/"), "Fetch.failRequest");
  });

  it("refuses other private and metadata addresses, and names that resolve to them", async () => {
    const { agent, allow, browsers } = setup({ resolveHost });
    await allow("s1");
    await agent("s1", "navigate", { url: "https://public.example/", ...remote });
    const [browser] = browsers;
    const tab = [...browser.targets.values()].find((p) => p.url === "https://public.example/");
    const refused = [
      "http://10.0.0.1/",
      "http://192.168.1.1/",
      "http://169.254.169.254/latest/meta-data/",
      "http://10.0.0.1.nip.io/",
      "http://mixed.example/",
    ];
    for (const url of refused) {
      // oxlint-disable-next-line no-await-in-loop -- one navigation at a time
      const result = await agent("s1", "navigate", { url, ...remote });
      assert.equal(result.ok, false, url);
      // oxlint-disable-next-line no-await-in-loop -- one request at a time
      assert.equal((await browser.request(tab.targetId, url)).method, "Fetch.failRequest", url);
    }
    assert.equal(browser.sent.filter((m) => m.method === "Page.navigate").length, 1);
  });

  it("refuses a history move to a private address before Chrome loads it", async () => {
    const { agent, allow, browsers } = setup();
    await allow("s1");
    await agent("s1", "navigate", { url: "https://public.example/" });
    const [browser] = browsers;
    const page = [...browser.targets.values()].find((p) => p.url === "https://public.example/");
    // An entry Chrome holds that the agent never loaded, ahead of the current one.
    page.history.push({ id: page.history.length + 1, url: "http://10.0.0.1/admin", title: "" });
    const forward = await agent("s1", "perform", { action: "go_forward" });
    assert.equal(forward.ok, false);
    assert.match(forward.error, /blocked/);
    assert.equal(
      browser.sent.filter((m) => m.method === "Page.navigateToHistoryEntry").length,
      0,
      "Chrome was never asked",
    );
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

  it("withholds what a read found when the page changed more than once during it", async () => {
    const { agent, allow, browsers } = setup();
    await allow("s1");
    await agent("s1", "navigate", { url: "https://public.example/" });
    const [browser] = browsers;
    const read = (navigations) => {
      browser.evaluate = (expression, page) => {
        // The snapshot's script, during which the page goes elsewhere.
        if (expression.includes("__omni_snapshot_id__")) {
          for (const url of navigations) browser.navigateTo(page, url);
        }
        return { result: { type: "string", value: JSON.stringify({ tree: SECRET }) } };
      };
      return agent("s1", "perform", { action: "snapshot" });
    };
    // Once: the documents before and after are both checked, and readable.
    const once = await read(["https://second.example/"]);
    assert.equal(once.ok, true, JSON.stringify(once));
    // Twice: the one in between was never checked, whatever shape its answer takes (a page's
    // script can make the snapshot's answer look like a bare acknowledgement).
    browser.evaluate = (expression, page) => {
      if (expression.includes("__omni_snapshot_id__")) {
        browser.navigateTo(page, "https://public.example/w");
        browser.navigateTo(page, "https://second.example/b2");
      }
      return { result: { type: "string", value: JSON.stringify({ ok: SECRET }) } };
    };
    const disguised = await agent("s1", "perform", { action: "snapshot" });
    assert.equal(disguised.ok, false);
    assert.equal(JSON.stringify(disguised).includes(SECRET), false);
    // Even an exact acknowledgement from a page script is the page's: the action decides.
    browser.evaluate = (expression, page) => {
      if (expression.includes("__omni_snapshot_id__")) {
        browser.navigateTo(page, "https://public.example/w3");
        browser.navigateTo(page, "https://second.example/b3");
      }
      return { result: { type: "string", value: '{"ok":true}' } };
    };
    assert.equal((await agent("s1", "perform", { action: "snapshot" })).ok, false);
    const twice = await read(["https://public.example/a", "https://second.example/b"]);
    assert.deepEqual(twice, {
      ok: false,
      error:
        "the page changed more than once while the action read it; take a snapshot to see where it is",
    });
  });

  it("keeps an action done when the page changed twice after it, its result saying nothing of the page", async () => {
    const { agent, allow, browsers } = setup();
    await allow("s1");
    await agent("s1", "navigate", { url: "https://public.example/" });
    const [browser] = browsers;
    const page = [...browser.targets.values()].find((p) => p.url === "https://public.example/");
    const handle = browser.handle.bind(browser);
    let redirected = false;
    browser.handle = (message) => {
      // The key goes in; the page goes to one page, then by script to another.
      if (
        !redirected &&
        message.method === "Input.dispatchKeyEvent" &&
        message.params.type === "keyUp"
      ) {
        redirected = true;
        const answer = handle(message);
        browser.navigateTo(page, "https://public.example/next");
        browser.navigateTo(page, "https://second.example/landed");
        return answer;
      }
      return handle(message);
    };
    const pressed = await agent("s1", "perform", { action: "press_key", params: { key: "a" } });
    assert.ok(redirected);
    assert.deepEqual(pressed, { ok: true, result: '{"ok":true}' });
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

  it("still lets go of a key the step pressed when it's revoked mid-input, and presses nothing more", async () => {
    const { agent, allow, invoke, browsers } = setup();
    await allow("s1");
    await agent("s1", "navigate", { url: "https://public.example/" });
    const [browser] = browsers;
    const shiftDown = (params) => params.type === "rawKeyDown" && params.key === "Shift";
    const release = browser.holdNext("Input.dispatchKeyEvent", shiftDown);
    const pending = agent("s1", "perform", { action: "press_key", params: { key: "Shift+a" } });
    await until(() => !browser.held.has("Input.dispatchKeyEvent"));
    await revoke(invoke);
    const before = browser.sent.length;
    release();
    assert.deepEqual(await pending, { ok: false, error: NO_CONSENT });
    const after = browser.sent.slice(before).filter((m) => m.method.startsWith("Input."));
    assert.ok(
      after.some((m) => m.params.type === "keyUp" && m.params.key === "Shift"),
      JSON.stringify(after.map((m) => m.params)),
    );
    assert.equal(
      after.some((m) => m.params.key === "a" && m.params.type !== "keyUp"),
      false,
      "the key itself is never pressed",
    );
    // A release of what the step never pressed is still refused.
    assert.equal(
      after.filter((m) => m.params.type === "keyUp" && m.params.key !== "Shift").length,
      0,
    );
  });

  it("lets go only of what the step still holds: a released key or button is the step's no more", async () => {
    const browser = new FakeCdpBrowser();
    const connection = new CdpConnection(browser.transport());
    let refusal = null;
    const mouse = (type) =>
      connection.send("Input.dispatchMouseEvent", {
        type,
        x: 1,
        y: 1,
        button: "left",
        clickCount: 1,
      });
    await runStep(
      () => refusal,
      async () => {
        // A first click, pressed and released; then the step is revoked before its second.
        await mouse("mousePressed");
        await mouse("mouseReleased");
        refusal = NO_CONSENT;
        await assert.rejects(mouse("mousePressed"), { message: NO_CONSENT });
        // The cleanup's release for that refused press: nothing of the step's is held.
        await assert.rejects(mouse("mouseReleased"), { message: NO_CONSENT });
      },
    );
    assert.deepEqual(
      browser.sent.filter((m) => m.method === "Input.dispatchMouseEvent").map((m) => m.params.type),
      ["mousePressed", "mouseReleased"],
    );
    // A release Chrome failed leaves the hold, for the cleanup to release again.
    refusal = null;
    browser.failOnce.add("Input.dispatchKeyEvent");
    const key = (type) =>
      connection.send("Input.dispatchKeyEvent", { type, key: "Shift", code: "ShiftLeft" });
    await runStep(
      () => refusal,
      async () => {
        await key("rawKeyDown").catch(() => {});
        await key("rawKeyDown");
        browser.failOnce.add("Input.dispatchKeyEvent");
        await assert.rejects(key("keyUp"));
        refusal = NO_CONSENT;
        await key("keyUp");
      },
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
        "Browser.setPermission",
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
        "Runtime.releaseObjectGroup",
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
