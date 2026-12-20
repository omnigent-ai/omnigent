// Tests for src/macChromeWatch.js, run with `node --test`: an agent-used Mac
// Chrome tab held to the agent navigation policy, against an in-process fake
// DevTools endpoint. Name resolution is injected, so nothing touches DNS.

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");

const { CdpConnection } = require("../src/macChromeCdp");
const {
  CHECKING_ERROR,
  MacChromeWatch,
  UNGUARDED_ERROR,
  UNSEEN_ERROR,
} = require("../src/macChromeWatch");
const { FakeCdpBrowser } = require("./fixtures/fakeCdpBrowser");

const tick = () =>
  new Promise((resolve) => {
    setImmediate(resolve);
  });
const ticks = (count) =>
  Array.from({ length: count }).reduce((before) => before.then(tick), Promise.resolve());

const ADDRESSES = {
  "public.example": ["93.184.215.14"],
  "other.example": ["151.101.1.140"],
  "intranet.corp": ["10.1.2.3"],
  "rebind.example": ["93.184.215.15"],
  // Names that resolve only to loopback, as Okta FastPass's does, and ones that don't.
  "fastpass.authenticatorlocalprod.com": ["127.0.0.1"],
  "127.0.0.1.nip.io": ["127.0.0.1"],
  "10.0.0.1.nip.io": ["10.0.0.1"],
  "mixed.example": ["127.0.0.1", "10.0.0.1"],
};

async function setup({ resolveHost, now } = {}) {
  const lookups = [];
  const browser = new FakeCdpBrowser({
    ipFor: (url) => (new URL(url).hostname === "rebind.example" ? "192.168.1.9" : "93.184.215.14"),
  });
  const connection = new CdpConnection(browser.transport());
  const [targetId] = browser.targets.keys();
  const page = await connection.attachToTarget(targetId);
  const watch = new MacChromeWatch(page, {
    resolveHost:
      resolveHost ??
      (async (hostname) => {
        lookups.push(hostname);
        return ADDRESSES[hostname] ?? [];
      }),
    now,
  });
  await watch.start();
  return { browser, connection, page, targetId, watch, lookups };
}

describe("macChromeWatch — requests", () => {
  it("lets public requests and the Mac's own loopback through, and blocks other private ones", async () => {
    const { browser, targetId } = await setup();
    for (const url of [
      "https://public.example/a.png",
      "http://localhost:3000/",
      "http://127.0.0.1:65151/probe",
      "http://127.0.0.2:8080/",
      "http://[::1]/",
      "https://fastpass.authenticatorlocalprod.com:65151/probe",
      "http://127.0.0.1.nip.io/",
      "ws://localhost:3000/socket",
    ]) {
      // oxlint-disable-next-line no-await-in-loop -- one request per case
      assert.equal((await browser.request(targetId, url)).method, "Fetch.continueRequest", url);
    }
    for (const url of [
      "http://10.0.0.1/",
      "http://192.168.1.1/",
      "http://172.16.0.1/",
      "http://100.64.0.1/",
      "http://[fe80::1]/",
      "http://10.0.0.1.nip.io/",
      "http://mixed.example/",
      "http://169.254.169.254/latest/meta-data/",
      "https://intranet.corp/",
      "https://unresolvable.example/",
      "file:///etc/passwd",
    ]) {
      // oxlint-disable-next-line no-await-in-loop -- one request per case
      const decision = await browser.request(targetId, url);
      assert.equal(decision.method, "Fetch.failRequest", url);
      assert.equal(decision.errorReason, "BlockedByClient", url);
    }
    assert.equal(
      (await browser.request(targetId, "data:text/plain,hi")).method,
      "Fetch.continueRequest",
    );
  });

  it("reuses an origin's verdict for 30 seconds, then judges it again", async () => {
    let clock = 0;
    const { browser, targetId, lookups } = await setup({ now: () => clock });
    await browser.request(targetId, "https://public.example/1");
    await browser.request(targetId, "https://public.example/2");
    assert.deepEqual(lookups, ["public.example"]);
    clock += 31000;
    await browser.request(targetId, "https://public.example/3");
    assert.deepEqual(lookups, ["public.example", "public.example"]);
  });
});

describe("macChromeWatch — documents shown to the agent", () => {
  it("withholds a page loaded before the watch, until it loads again under it", async () => {
    const browser = new FakeCdpBrowser();
    const connection = new CdpConnection(browser.transport());
    const [targetId] = browser.targets.keys();
    browser.navigateTo(browser.targets.get(targetId), "https://public.example/");
    const page = await connection.attachToTarget(targetId);
    const watch = new MacChromeWatch(page, { resolveHost: async () => ["93.184.215.14"] });
    await watch.start();
    assert.equal(watch.documentError(), UNSEEN_ERROR);
    await page.sendCommand("Page.reload");
    await tick();
    assert.equal(watch.documentError(), null);
  });

  it("shows about:blank, and a document Chrome fetched from a public address", async () => {
    const { page, watch } = await setup();
    assert.equal(watch.documentError(), null);
    await page.sendCommand("Page.navigate", { url: "https://public.example/" });
    await tick();
    assert.equal(watch.documentError(), null);
  });

  it("withholds a document Chrome fetched from a private address after the check passed", async () => {
    const { page, watch } = await setup();
    await page.sendCommand("Page.navigate", { url: "https://rebind.example/" });
    await tick();
    assert.match(watch.documentError(), /192\.168\.1\.9|blocked|not allowed/i);
  });

  it("withholds a page that opened a WebSocket to a private host, and says so while checking", async () => {
    let release;
    const { browser, targetId, page, watch } = await setup({
      resolveHost: (hostname) =>
        hostname === "slow.example"
          ? new Promise((resolve) => {
              release = () => resolve(["10.0.0.5"]);
            })
          : Promise.resolve(ADDRESSES[hostname] ?? []),
    });
    await page.sendCommand("Page.navigate", { url: "https://public.example/" });
    await tick();
    browser.webSocket(targetId, "wss://slow.example/socket");
    await tick();
    assert.equal(watch.documentError(), CHECKING_ERROR);
    release();
    await tick();
    await tick();
    assert.match(watch.documentError(), /slow\.example/);
  });
});

describe("macChromeWatch — child frames and workers", () => {
  it("holds a child to the policy before resuming it", async () => {
    const { browser, targetId, watch } = await setup();
    browser.attachChild(targetId, "CHILD1");
    await tick();
    await tick();
    const methods = browser.commands("CHILD1").map((m) => m.method);
    assert.deepEqual(methods, [
      "Fetch.enable",
      "Target.setAutoAttach",
      "Runtime.runIfWaitingForDebugger",
      "Network.enable",
    ]);
    assert.equal(watch.documentError(), null);
    const decision = await browser.request(targetId, "http://10.0.0.1/", { sessionId: "CHILD1" });
    assert.equal(decision.method, "Fetch.failRequest");
  });

  it("leaves a child it can't hold paused, and withholds the page", async () => {
    const { browser, targetId, watch } = await setup();
    browser.failChildCommand = "Fetch.enable";
    browser.attachChild(targetId, "CHILD2");
    await tick();
    await tick();
    const methods = browser.commands("CHILD2").map((m) => m.method);
    assert.ok(!methods.includes("Runtime.runIfWaitingForDebugger"));
    assert.equal(watch.documentError(), UNGUARDED_ERROR);
  });

  it("doesn't ask a dedicated worker for Fetch, and keeps its page usable", async () => {
    const { browser, targetId, watch } = await setup();
    browser.attachChild(targetId, "WORKER1", "worker");
    await tick();
    await tick();
    const methods = browser.commands("WORKER1").map((m) => m.method);
    assert.deepEqual(methods, [
      "Target.setAutoAttach",
      "Runtime.runIfWaitingForDebugger",
      "Network.enable",
    ]);
    assert.equal(watch.documentError(), null);
  });

  for (const type of ["service_worker", "shared_worker"]) {
    it(`holds a new ${type}'s requests before it runs, and watches it once running`, async () => {
      const { browser, targetId, watch } = await setup();
      browser.attachChild(targetId, "SW1", type);
      await ticks(6);
      const methods = browser.commands("SW1").map((m) => m.method);
      assert.deepEqual(methods, [
        "Fetch.enable",
        "Target.setAutoAttach",
        "Runtime.runIfWaitingForDebugger",
        "Network.enable",
      ]);
      assert.equal(watch.documentError(), null);
      const decision = await browser.request(targetId, "http://192.168.1.1/", { sessionId: "SW1" });
      assert.equal(decision.method, "Fetch.failRequest");
    });

    for (const refused of ["Fetch.enable", "Target.setAutoAttach"]) {
      it(`never runs a ${type} whose ${refused} fails, and withholds the page`, async () => {
        const { browser, targetId, watch } = await setup();
        browser.failChildCommand = refused;
        browser.attachChild(targetId, "SW2", type);
        await ticks(6);
        const methods = browser.commands("SW2").map((m) => m.method);
        assert.ok(!methods.includes("Runtime.runIfWaitingForDebugger"), methods.join());
        assert.equal(watch.documentError(), UNGUARDED_ERROR);
      });
    }

    it(`withholds the page when a running ${type}'s responses can't be watched`, async () => {
      const { browser, targetId, watch } = await setup();
      browser.failChildCommand = "Network.enable";
      browser.attachChild(targetId, "SW3", type);
      await ticks(6);
      assert.equal(watch.documentError(), UNGUARDED_ERROR);
    });
  }

  it("stalls a worker sent Network.enable before it runs, as Chrome does", async () => {
    const browser = new FakeCdpBrowser();
    const connection = new CdpConnection(browser.transport(), { commandTimeoutMs: 200 });
    const [targetId] = browser.targets.keys();
    await connection.attachToTarget(targetId);
    browser.attachChild(targetId, "SW4", "service_worker");
    const enable = connection.send("Network.enable", {}, { sessionId: "SW4" });
    const run = connection.send("Runtime.runIfWaitingForDebugger", {}, { sessionId: "SW4" });
    await Promise.all([assert.rejects(enable, /timed out/i), assert.rejects(run, /timed out/i)]);
  });

  it("doesn't count a child that went before its guard was set as one it couldn't hold", async () => {
    const { browser, targetId, watch } = await setup();
    for (const type of ["iframe", "service_worker", "worker"]) {
      // Gone before Chrome answers the first guard command, which then fails.
      browser.attachChild(targetId, `GONE-${type}`, type);
      browser.detachChild(targetId, `GONE-${type}`);
      // oxlint-disable-next-line no-await-in-loop -- one child at a time
      await tick();
      // oxlint-disable-next-line no-await-in-loop -- one child at a time
      await tick();
    }
    assert.equal(watch.documentError(), null);
  });

  it("fails closed when a child's own auto-attach can't be set, until that child goes", async () => {
    const { browser, targetId, watch } = await setup();
    browser.failChildCommand = "Target.setAutoAttach";
    browser.attachChild(targetId, "FRAME3");
    await tick();
    await tick();
    assert.ok(
      !browser.commands("FRAME3").some((m) => m.method === "Runtime.runIfWaitingForDebugger"),
    );
    assert.equal(watch.documentError(), UNGUARDED_ERROR);
    browser.detachChild(targetId, "FRAME3");
    await tick();
    assert.equal(watch.documentError(), null);
  });
});

describe("macChromeWatch — every response, by where Chrome connected", () => {
  it("fetches afresh, so every response says where Chrome connected for it", async () => {
    const { browser, page } = await setup();
    const sent = browser.commands(page.sessionId);
    assert.deepEqual(sent.find((m) => m.method === "Network.setCacheDisabled").params, {
      cacheDisabled: true,
    });
    assert.deepEqual(sent.find((m) => m.method === "Network.setBypassServiceWorker").params, {
      bypass: true,
    });
    const methods = sent.map((m) => m.method);
    assert.ok(methods.indexOf("Network.setBypassServiceWorker") < methods.indexOf("Fetch.enable"));
  });

  it("withholds what came in without an address it could check", async () => {
    const { browser, targetId, page, watch } = await setup();
    await page.sendCommand("Page.navigate", { url: "https://public.example/" });
    await tick();
    browser.emitToPage(targetId, "Network.responseReceived", {
      type: "Script",
      frameId: targetId,
      response: { url: "https://public.example/app.js" },
    });
    await tick();
    assert.match(watch.documentError(), /reported no connected address/);

    const unconnected = new FakeCdpBrowser({ ipFor: () => "" });
    const connection = new CdpConnection(unconnected.transport());
    const [blankId] = unconnected.targets.keys();
    const blankPage = await connection.attachToTarget(blankId);
    const blankWatch = new MacChromeWatch(blankPage, {
      resolveHost: async () => ["93.184.215.14"],
    });
    await blankWatch.start();
    await blankPage.sendCommand("Page.navigate", { url: "https://public.example/" });
    await tick();
    await tick();
    assert.match(blankWatch.documentError(), /reported no connected address/);
  });

  it("follows Chrome's own HSTS upgrade, which has no connection of its own", async () => {
    const { browser, targetId, watch } = await setup();
    browser.emitToPage(targetId, "Network.requestWillBeSent", {
      type: "Document",
      frameId: targetId,
      loaderId: "LHSTS",
      request: { url: "https://public.example/" },
      redirectResponse: {
        url: "http://public.example/",
        status: 307,
        headers: { "Non-Authoritative-Reason": "HSTS" },
      },
    });
    browser.emitToPage(targetId, "Network.responseReceived", {
      type: "Document",
      frameId: targetId,
      loaderId: "LHSTS",
      response: { url: "https://public.example/", remoteIPAddress: "93.184.215.14" },
    });
    browser.emitToPage(targetId, "Page.frameNavigated", {
      frame: { id: targetId, loaderId: "LHSTS", url: "https://public.example/" },
    });
    await tick();
    assert.equal(watch.documentError(), null);
  });

  const response = (url, remoteIPAddress, extra = {}) => ({
    type: "XHR",
    frameId: "Fother",
    loaderId: "Lother",
    response: { url, remoteIPAddress },
    ...extra,
  });

  it("withholds a page whose fetch or script came from a private address", async () => {
    const { browser, targetId, page, watch } = await setup();
    await page.sendCommand("Page.navigate", { url: "https://public.example/" });
    await tick();
    assert.equal(watch.documentError(), null);
    browser.emitToPage(
      targetId,
      "Network.responseReceived",
      response("https://public.example/api", "10.0.0.7"),
    );
    await tick();
    assert.match(watch.documentError(), /10\.0\.0\.7|blocked|not allowed/i);
  });

  it("holds a refused redirect hop against the document it led to", async () => {
    const { browser, targetId, watch } = await setup();
    const page = browser.targets.get(targetId);
    browser.emitToPage(targetId, "Network.requestWillBeSent", {
      type: "Document",
      frameId: page.frameId,
      loaderId: "LREDIRECT",
      request: { url: "https://public.example/landing" },
      redirectResponse: {
        url: "https://public.example/hop",
        remoteIPAddress: "192.168.0.10",
        status: 302,
      },
    });
    browser.emitToPage(targetId, "Network.responseReceived", {
      type: "Document",
      frameId: page.frameId,
      loaderId: "LREDIRECT",
      response: { url: "https://public.example/landing", remoteIPAddress: "93.184.215.14" },
    });
    browser.emitToPage(targetId, "Page.frameNavigated", {
      frame: { id: page.frameId, loaderId: "LREDIRECT", url: "https://public.example/landing" },
    });
    await tick();
    assert.match(watch.documentError(), /192\.168\.0\.10|blocked|not allowed/i);
  });

  it("accepts a private address that is the Mac's proxy", async () => {
    const browser = new FakeCdpBrowser({ ipFor: () => "10.0.0.2" });
    const connection = new CdpConnection(browser.transport());
    const [targetId] = browser.targets.keys();
    const page = await connection.attachToTarget(targetId);
    const watch = new MacChromeWatch(page, {
      resolveHost: async (hostname) =>
        hostname === "proxy.corp" ? ["10.0.0.2"] : ["93.184.215.14"],
      resolveProxy: async () => "PROXY proxy.corp:3128",
    });
    await watch.start();
    await page.sendCommand("Page.navigate", { url: "https://public.example/" });
    await tick();
    await tick();
    assert.equal(watch.documentError(), null);
  });
});
