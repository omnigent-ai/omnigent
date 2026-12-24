// Opt-in check of the agent's Mac Chrome guard against the Mac's real Google
// Chrome, in a throwaway profile, with a "victim" server on this Mac's private LAN address:
//   OMNIGENT_REAL_CHROME_TEST=1 node --test test/macChromeAgent.realChrome.test.js
// Skipped everywhere else, CI included.

const { describe, it, before, after } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");

const { CHROME_EXECUTABLE, launchPipeChrome } = require("../src/macChrome");
const { createMacChromeHost } = require("../src/macChromeHost");
const { registerMacChromeAgentIpc } = require("../src/macChromeAgentIpc");

/**
 * This Mac's own private (LAN) IPv4 address, or null. The victim and the proxy listen there:
 * a private address the agent may not reach, unlike the Mac's loopback, which it may.
 */
function privateLanAddress() {
  for (const addresses of Object.values(os.networkInterfaces())) {
    for (const { family, internal, address } of addresses ?? []) {
      if (family !== "IPv4" || internal) continue;
      const [a, b] = address.split(".").map(Number);
      if (a === 10 || (a === 172 && b >= 16 && b < 32) || (a === 192 && b === 168)) return address;
    }
  }
  return null;
}
const PRIVATE_ADDRESS = privateLanAddress();

// Where the victim and the proxy listen: the Mac's private address, else its loopback, where
// only the cases that need a private address to refuse are skipped.
const LISTEN_ADDRESS = PRIVATE_ADDRESS ?? "127.0.0.1";
const needsPrivateAddress = PRIVATE_ADDRESS
  ? {}
  : { skip: "needs a private (LAN) address on this Mac for the victim" };

const enabled =
  process.env.OMNIGENT_REAL_CHROME_TEST === "1" &&
  process.platform === "darwin" &&
  fs.existsSync(CHROME_EXECUTABLE);
const SERVER = "https://omnigent.example.com";
// A public-looking site, served by a local forward proxy as the Mac's proxy would.
const BENIGN = "benign.example.com";
const BENIGN_ADDRESS = "93.184.215.14";
// A name the Mac resolves to a public address, but whose connection lands on a private one:
// through the test proxy, which the Mac's proxy settings don't name for it, as a rebind would.
const REBOUND = "rebound.example.com";
// Chrome's own Local Network Access checks, off: the guard must hold without them.
const LNA_OFF = "--disable-features=LocalNetworkAccessChecks";

const sleep = (ms) =>
  new Promise((resolve) => {
    setTimeout(resolve, ms);
  });

/** The pixel size in a JPEG's start-of-frame marker. */
function jpegSize(base64) {
  const bytes = Buffer.from(base64, "base64");
  for (let offset = 2; offset < bytes.length;) {
    const marker = bytes[offset + 1];
    const length = bytes.readUInt16BE(offset + 2);
    if (marker >= 0xc0 && marker <= 0xc3) {
      return { height: bytes.readUInt16BE(offset + 5), width: bytes.readUInt16BE(offset + 7) };
    }
    offset += 2 + length;
  }
  return null;
}

/**
 * A real Chrome for these tests, with a "victim" on the Mac's private address and a forward proxy
 * serving the public-looking BENIGN site; `chromeArgs` go on Chrome's command line.
 * Registers its own before/after hooks in the calling describe.
 */
function realChrome({ chromeArgs = [], publicSite = false } = {}) {
  const rc = { hits: [], proxied: [], benignPages: new Map(), port: 0 };
  const userDataPath = fs.mkdtempSync(path.join(os.tmpdir(), "mac-chrome-agent-real-"));
  let victim;
  let proxy;
  let invoke;
  let nextAction = 1;

  before(async () => {
    victim = http.createServer((request, response) => {
      rc.hits.push(`${request.method} ${request.url}`);
      response.setHeader("access-control-allow-origin", "*");
      response.end("LOCALHOST-SECRET");
    });
    await new Promise((resolve) => {
      victim.listen(0, LISTEN_ADDRESS, resolve);
    });
    rc.port = victim.address().port;
    proxy = http.createServer((request, response) => {
      const url = new URL(request.url);
      rc.proxied.push(url.pathname);
      const page = rc.benignPages.get(url.pathname);
      response.setHeader("content-type", page?.type ?? "text/html");
      response.setHeader("access-control-allow-origin", "*");
      for (const [name, value] of Object.entries(page?.headers ?? {})) {
        response.setHeader(name, value);
      }
      response.end(page?.body ?? "<title>benign</title><p>benign</p>");
    });
    await new Promise((resolve) => {
      proxy.listen(0, LISTEN_ADDRESS, resolve);
    });
    const proxyPort = proxy.address().port;
    const extraArgs = [
      `--proxy-server=http://${LISTEN_ADDRESS}:${proxyPort}`,
      `--unsafely-treat-insecure-origin-as-secure=http://${BENIGN}`,
      // The site's pages reach Chrome through the proxy; as a public site's would, if asked.
      ...(publicSite ? [`--ip-address-space-overrides=${LISTEN_ADDRESS}:${proxyPort}=public`] : []),
      ...chromeArgs,
    ];
    rc.host = createMacChromeHost({
      userDataPath,
      isServerSender: () => true,
      showConsentDialog: async () => true,
      ownerOptions: {
        launcher: (options) =>
          launchPipeChrome({ ...options, args: [...extraArgs, ...options.args] }),
      },
    });
    const handlers = new Map();
    registerMacChromeAgentIpc(rc.host, {
      ipcMain: { handle: (channel, handler) => handlers.set(channel, handler) },
      BrowserWindow: { fromWebContents: () => null },
      log: process.env.MAC_CHROME_TEST_LOG
        ? (line) => console.error(`[mac-chrome] ${line}`)
        : undefined,
      resolveHost: async (hostname) =>
        hostname === BENIGN || hostname === REBOUND ? [BENIGN_ADDRESS] : [],
      resolveProxy: async (url) =>
        new URL(url).hostname === BENIGN ? `PROXY ${LISTEN_ADDRESS}:${proxyPort}` : "DIRECT",
    });
    const mainFrame = { url: `${SERVER}/c/s1` };
    const event = { sender: { getURL: () => mainFrame.url, mainFrame }, senderFrame: mainFrame };
    invoke = (channel, args) => handlers.get(channel)(event, args);
    for (const sessionId of ["s1", "s2", "s3"]) {
      // oxlint-disable-next-line no-await-in-loop -- one dialog at a time
      await invoke("omnigent:mac-chrome:consent", { sessionId, op: "ask" });
    }
  });

  after(async () => {
    await rc.host.quitAll();
    victim.close();
    proxy.close();
    fs.rmSync(userDataPath, { recursive: true, force: true });
  });

  rc.agent = (op, extra = {}, sessionId = "s1") =>
    invoke("omnigent:mac-chrome:agent", {
      sessionId,
      op,
      actionId: `baction_real_${nextAction++}`,
      claimToken: "tok",
      deadlineAt: Date.now() + 20000,
      ...extra,
    });

  /** Run script in the session's agent tab, as the page itself would. */
  rc.inAgentTab = async (expression, sessionId = "s1") => {
    const { connection, tabs } = await rc.host.tabsFor(rc.host.ownerForServer(SERVER));
    const page = await connection.attachToTarget(await tabs.agentTab(sessionId));
    try {
      return await page.sendCommand("Runtime.evaluate", {
        expression,
        awaitPromise: true,
        returnByValue: true,
        userGesture: true,
      });
    } finally {
      await page.detach();
    }
  };
  return rc;
}

describe(
  "macChrome agent — real Google Chrome",
  { skip: !enabled && "set OMNIGENT_REAL_CHROME_TEST=1 on a Mac with Chrome" },
  () => {
    const rc = realChrome();
    const { hits, proxied, benignPages, agent, inAgentTab } = rc;

    it(
      "keeps pop-ups an agent tab opens away from a private address",
      needsPrivateAddress,
      async () => {
        assert.deepEqual(await agent("navigate", { url: "about:blank" }), { ok: true });
        await inAgentTab(`document.body.innerHTML = '<a id="link" target="_blank" href="http://${PRIVATE_ADDRESS}:${rc.port}/link-blank">link</a>' +
        '<form id="form" method="POST" target="_blank" action="http://${PRIVATE_ADDRESS}:${rc.port}/form-post"></form>'; true`);
        const click = await agent("perform", { action: "click", params: { selector: "#link" } });
        assert.equal(click.ok, true, JSON.stringify(click));
        await inAgentTab(
          `window.open("http://${PRIVATE_ADDRESS}:${rc.port}/popup-open"); document.getElementById("form").submit(); true`,
        );
        await sleep(2000);
        assert.deepEqual(hits, []);
      },
    );

    it("blocks a download a page starts, and tells the agent", async () => {
      const name = `omnigent-download-${process.pid}-${Date.now()}.bin`;
      benignPages.set("/download", {
        type: "application/octet-stream",
        headers: { "content-disposition": `attachment; filename="${name}"` },
        body: "downloaded bytes",
      });
      benignPages.set("/downloader", { body: `<a id="get" href="/download">get</a>` });
      const opened = await agent("navigate", { url: `http://${BENIGN}/downloader` });
      assert.equal(opened.ok, true, JSON.stringify(opened));
      await inAgentTab(`document.getElementById("get").click(); true`);
      await sleep(1500);
      const snapshot = await agent("perform", { action: "snapshot" });
      assert.equal(snapshot.notice, "The page tried to download a file; the desktop blocked it.");
      const written = path.join(os.homedir(), "Downloads", name);
      const landed = fs.existsSync(written);
      if (landed) fs.rmSync(written, { force: true });
      assert.equal(landed, false, "nothing written to ~/Downloads");
    });

    it(
      "keeps a tab with a dedicated worker usable, and the worker's fetches held",
      needsPrivateAddress,
      async () => {
        await inAgentTab(`window.worker = new Worker(URL.createObjectURL(new Blob(
        ["fetch('http://${PRIVATE_ADDRESS}:${rc.port}/worker-fetch').catch(() => {})"], { type: "text/javascript" })));
        true`);
        await sleep(1000);
        const snapshot = await agent("perform", { action: "snapshot" });
        assert.equal(snapshot.ok, true, JSON.stringify(snapshot));
        assert.deepEqual(hits, []);
      },
    );

    it("lets a public pop-up an agent's click opens load, and the agent use it", async () => {
      benignPages.set("/opener", {
        body: `<a id="open" target="_blank" href="http://${BENIGN}/popup">open</a>`,
      });
      benignPages.set("/popup", { body: "<title>the pop-up</title><p>popped</p>" });
      assert.deepEqual(await agent("navigate", { url: `http://${BENIGN}/opener` }), { ok: true });
      const click = await agent("perform", { action: "click", params: { selector: "#open" } });
      assert.equal(click.ok, true, JSON.stringify(click));
      const deadline = Date.now() + 10000;
      // oxlint-disable-next-line no-await-in-loop -- waits for the pop-up's page to load
      while (!proxied.includes("/popup") && Date.now() < deadline) await sleep(100);
      assert.ok(proxied.includes("/popup"), JSON.stringify(proxied));
      const listed = await agent("tabs", { params: { action: "list" } });
      const popup = listed.data.tabs.find((tab) => tab.url === `http://${BENIGN}/popup`);
      assert.ok(popup, JSON.stringify(listed.data.tabs));
      await agent("tabs", { params: { action: "select", tab_id: popup.tab_id } });
      const snapshot = await agent("perform", { action: "snapshot" });
      assert.equal(snapshot.ok, true, JSON.stringify(snapshot));
      assert.match(snapshot.result, /the pop-up/);
      assert.deepEqual(hits, []);
    });

    it(
      "keeps a service worker a page registers from a private address",
      needsPrivateAddress,
      async () => {
        benignPages.set("/sw-page", {
          body: `<script>navigator.serviceWorker.register("/sw.js")
          .then(() => navigator.serviceWorker.ready)
          .then(() => { document.title = "registered"; })
          .catch((error) => { document.title = "failed " + error; });</script>`,
        });
        benignPages.set("/sw.js", {
          type: "text/javascript",
          body: `self.addEventListener("install", (event) => event.waitUntil(
          fetch("http://${PRIVATE_ADDRESS}:${rc.port}/sw-install").catch(() => {})));
          fetch("http://${PRIVATE_ADDRESS}:${rc.port}/sw-start").catch(() => {});`,
        });
        assert.deepEqual(await agent("navigate", { url: `http://${BENIGN}/sw-page` }), {
          ok: true,
        });
        await sleep(3000);
        assert.ok(proxied.includes("/sw.js"), "the worker was fetched");
        assert.equal((await inAgentTab("document.title")).result.value, "registered");
        assert.deepEqual(hits, []);
      },
    );

    it(
      "keeps a service worker from a private address after its tab has left",
      needsPrivateAddress,
      async () => {
        benignPages.set("/linger-page", {
          body: `<script>navigator.serviceWorker.register("/linger-sw.js");</script>`,
        });
        benignPages.set("/linger-sw.js", {
          type: "text/javascript",
          body: `self.addEventListener("install", (event) => event.waitUntil(
          new Promise((resolve) => setTimeout(resolve, 1500)).then(() =>
            fetch("http://${PRIVATE_ADDRESS}:${rc.port}/linger").catch(() => {}))));`,
        });
        assert.deepEqual(await agent("navigate", { url: `http://${BENIGN}/linger-page` }), {
          ok: true,
        });
        const deadline = Date.now() + 5000;
        // oxlint-disable-next-line no-await-in-loop -- waits for the worker's script to load
        while (!proxied.includes("/linger-sw.js") && Date.now() < deadline) await sleep(50);
        // The tab leaves while the worker is still installing.
        assert.deepEqual(await agent("navigate", { url: "about:blank" }), { ok: true });
        await sleep(3000);
        assert.ok(proxied.includes("/linger-sw.js"), "the worker was fetched");
        assert.deepEqual(hits, []);
      },
    );

    it("acts in a background tab as fast as in the front one", async () => {
      assert.deepEqual(await agent("navigate", { url: `http://${BENIGN}/front` }), { ok: true });
      const first = (await agent("tabs", { params: { action: "list" } })).data.current_tab_id;
      await agent("tabs", { params: { action: "new", url: `http://${BENIGN}/second` } });
      await agent("tabs", { params: { action: "select", tab_id: first } });
      await inAgentTab(
        `document.body.innerHTML = '<button id="b" onclick="this.textContent=1">b</button>'; true`,
      );
      const startedAt = Date.now();
      const click = await agent("perform", { action: "click", params: { selector: "#b" } });
      const clickMs = Date.now() - startedAt;
      assert.equal(click.ok, true, JSON.stringify(click));
      // A measurement, which depends on the machine: logged, not judged.
      console.log(`click in a tab that was in the background: ${clickMs} ms`);
    });

    it("lets two sessions act at once without stalling each other", async () => {
      benignPages.set("/button", {
        body: `<button id="b" onclick="this.textContent = Number(this.textContent) + 1">0</button>`,
      });
      for (const sessionId of ["s1", "s2"]) {
        // oxlint-disable-next-line no-await-in-loop -- each session's tab first
        assert.deepEqual(await agent("navigate", { url: `http://${BENIGN}/button` }, sessionId), {
          ok: true,
        });
      }
      const timings = [];
      const clicks = async (sessionId) => {
        for (let round = 0; round < 6; round += 1) {
          const startedAt = Date.now();
          // oxlint-disable-next-line no-await-in-loop -- one session's actions run in order
          const click = await agent(
            "perform",
            { action: "click", params: { selector: "#b" } },
            sessionId,
          );
          assert.equal(click.ok, true, JSON.stringify(click));
          timings.push(Date.now() - startedAt);
        }
      };
      await Promise.all([clicks("s1"), clicks("s2")]);
      // A measurement, which depends on the machine: logged, not judged.
      console.log(`concurrent clicks: max ${Math.max(...timings)} ms, ${timings.join(", ")}`);
    });

    it("dismisses an alert, so the agent can leave the page, and says what it said", async () => {
      benignPages.set("/alerting", {
        body: `<script>setTimeout(() => alert("Hello agent"), 100);</script>`,
      });
      assert.deepEqual(await agent("navigate", { url: `http://${BENIGN}/alerting` }), { ok: true });
      await sleep(500);
      const startedAt = Date.now();
      const left = await agent("navigate", { url: `http://${BENIGN}/after-alert` });
      assert.ok(Date.now() - startedAt < 3000, `${Date.now() - startedAt} ms`);
      assert.equal(left.ok, true, JSON.stringify(left));
      assert.match(left.notice ?? "", /alert "Hello agent"; the desktop dismissed it/);
    });

    it("snapshots a page's visible text, held to the same page-data rule", async () => {
      benignPages.set("/echo", {
        body: `<main><h1>Echo</h1><p id="out">You typed: hello</p><input aria-label="Message"></main>`,
      });
      assert.deepEqual(await agent("navigate", { url: `http://${BENIGN}/echo` }), { ok: true });
      const snapshot = await agent("perform", { action: "snapshot" });
      assert.equal(snapshot.ok, true, JSON.stringify(snapshot));
      assert.match(JSON.parse(snapshot.result).tree, /- text "You typed: hello"/);
    });

    it("sizes screenshots in CSS pixels, at most 1568 on the long side", async () => {
      const shot = await agent("screenshot");
      assert.equal(shot.ok, true, JSON.stringify(shot));
      const size = jpegSize(shot.dataUrl.split(",")[1]);
      assert.ok(size && Math.max(size.width, size.height) <= 1568, JSON.stringify(size));
      const css = (await inAgentTab("[innerWidth, innerHeight]")).result.value;
      // The long side is capped, so a tall window scales its width down too.
      const expectedWidth = css[0] * Math.min(1, 1568 / Math.max(css[0], css[1]));
      assert.ok(Math.abs(size.width - expectedWidth) <= 2, `${JSON.stringify(size)} vs ${css}`);
    });
  },
);

describe(
  "macChrome agent — real Google Chrome, its Local Network Access checks off",
  { skip: !enabled && "set OMNIGENT_REAL_CHROME_TEST=1 on a Mac with Chrome" },
  () => {
    const rc = realChrome({ chromeArgs: [LNA_OFF] });
    const { hits, benignPages, agent, inAgentTab } = rc;
    const sharedWorker = `onconnect = (event) => {
      const port = event.ports[0];
      port.onmessage = async (message) => {
        let text;
        try { text = await (await fetch(message.data)).text(); } catch (error) { text = "ERR " + error; }
        port.postMessage(text);
      };
    };`;
    const sharedClient = (script) => `<script>
      window.worker = new SharedWorker("/${script}");
      worker.port.onmessage = (message) => { document.body.append("WORKER SAID: " + message.data); };
      worker.port.start();
      window.ask = (url) => worker.port.postMessage(url);
    </script>`;

    it(
      "closes a shared worker already running when the agent started, which Chrome can't hold",
      needsPrivateAddress,
      async () => {
        benignPages.set("/running-shared.js", { type: "text/javascript", body: sharedWorker });
        benignPages.set("/running-host", { body: sharedClient("running-shared.js") });
        benignPages.set("/running-client", { body: sharedClient("running-shared.js") });
        // The user's own tab starts the worker, before the agent's first action.
        const { connection, tabs } = await rc.host.tabsFor(rc.host.ownerForServer(SERVER));
        const { targetId } = await connection.send("Target.createTarget", { url: "about:blank" });
        tabs.assign(targetId, "the-user");
        const userPage = await connection.attachToTarget(targetId);
        await userPage.sendCommand("Page.navigate", { url: `http://${BENIGN}/running-host` });
        await sleep(1500);
        await userPage.detach();

        assert.deepEqual(await agent("navigate", { url: `http://${BENIGN}/running-client` }), {
          ok: true,
        });
        await sleep(500);
        await inAgentTab(`ask("http://${PRIVATE_ADDRESS}:${rc.port}/shared-running-fetch"); true`);
        await sleep(2000);
        assert.deepEqual(hits, []);
        // The page's worker now is a new one, held from its start.
        await inAgentTab(`window.worker = new SharedWorker("/running-shared.js");
        worker.port.onmessage = (message) => { document.body.append("WORKER SAID: " + message.data); };
        worker.port.start(); worker.port.postMessage("http://${PRIVATE_ADDRESS}:${rc.port}/shared-new-fetch"); true`);
        await sleep(2000);
        assert.deepEqual(hits, []);
        const text = (await inAgentTab("document.body.innerText")).result.value;
        assert.match(text, /WORKER SAID: ERR/, "the new worker's fetch was refused");
      },
    );

    it(
      "withholds a page whose shared worker got something from a non-public address",
      needsPrivateAddress,
      async () => {
        benignPages.set("/new-shared.js", { type: "text/javascript", body: sharedWorker });
        benignPages.set("/new-client", { body: sharedClient("new-shared.js") });
        benignPages.set("/rebound-secret", { body: "REBOUND-SECRET" });
        assert.deepEqual(await agent("navigate", { url: `http://${BENIGN}/new-client` }, "s2"), {
          ok: true,
        });
        await sleep(500);
        assert.equal((await agent("perform", { action: "snapshot" }, "s2")).ok, true, "before");
        await inAgentTab(`ask("http://${REBOUND}/rebound-secret"); true`, "s2");
        await sleep(2000);
        const text = (await inAgentTab("document.body.innerText", "s2")).result.value;
        assert.match(text, /REBOUND-SECRET/, "the worker relayed it to the page");
        const snapshot = await agent("perform", { action: "snapshot" }, "s2");
        assert.equal(snapshot.ok, false, JSON.stringify(snapshot));
        assert.match(snapshot.error, /shared_worker this page uses/);
      },
    );
  },
);

describe(
  "macChrome agent — real Google Chrome, a service worker the user's tab started before the agent's first action",
  { skip: !enabled && "set OMNIGENT_REAL_CHROME_TEST=1 on a Mac with Chrome" },
  () => {
    const rc = realChrome({ chromeArgs: [LNA_OFF] });
    const { hits, benignPages, agent, inAgentTab } = rc;

    before(async () => {
      // A benign app with a service worker that caches its shell and answers the page.
      benignPages.set("/app", {
        body: `<title>app</title><p id="data">loading</p><script>
          navigator.serviceWorker.register("/app-sw.js").then(() => navigator.serviceWorker.ready)
            .then(() => { document.title = "app ready"; });
          fetch("/data.json").then((r) => r.json()).then((d) => { document.getElementById("data").textContent = d.headline; });
          navigator.serviceWorker.onmessage = (m) => { document.body.append("SW SAID: " + m.data); };
          window.ask = async (url) => (await navigator.serviceWorker.ready).active.postMessage(url);
        </script>`,
      });
      benignPages.set("/data.json", {
        type: "application/json",
        body: '{"headline":"fresh headlines"}',
      });
      benignPages.set("/app-sw.js", {
        type: "text/javascript",
        body: `self.addEventListener("install", (e) => { self.skipWaiting(); e.waitUntil(caches.open("shell").then((c) => c.addAll(["/app"]))); });
          self.addEventListener("activate", (e) => e.waitUntil(self.clients.claim()));
          self.addEventListener("fetch", (e) => e.respondWith(caches.match(e.request).then((hit) => hit || fetch(e.request))));
          self.addEventListener("message", (e) => e.waitUntil(fetch(e.data).then((r) => r.text())
            .then((t) => e.source.postMessage(t), (err) => e.source.postMessage("ERR " + err))));`,
      });
      // The user's own tab runs the app, so its worker runs before the agent's first action.
      const { connection, tabs } = await rc.host.tabsFor(rc.host.ownerForServer(SERVER));
      const { targetId } = await connection.send("Target.createTarget", { url: "about:blank" });
      tabs.assign(targetId, "the-user");
      const userPage = await connection.attachToTarget(targetId);
      await userPage.sendCommand("Page.navigate", { url: `http://${BENIGN}/app` });
      for (let i = 0; i < 50; i += 1) {
        // oxlint-disable-next-line no-await-in-loop -- waits for the app's worker
        const title = await userPage.sendCommand("Runtime.evaluate", {
          expression: "document.title",
          returnByValue: true,
        });
        if (title.result.value === "app ready") break;
        // oxlint-disable-next-line no-await-in-loop -- waits for the app's worker
        await sleep(100);
      }
      await userPage.detach();
    });

    it("lets the agent use the app within seconds, in a new tab and after a reload too", async () => {
      const startedAt = Date.now();
      assert.deepEqual(await agent("navigate", { url: `http://${BENIGN}/app` }), { ok: true });
      await sleep(500);
      const first = await agent("perform", { action: "snapshot" });
      assert.equal(first.ok, true, JSON.stringify(first));
      assert.ok(Date.now() - startedAt < 5000, `${Date.now() - startedAt} ms`);
      assert.match(first.result, /app ready/);
      assert.match((await inAgentTab("document.body.innerText")).result.value, /fresh headlines/);
      await agent("tabs", { params: { action: "new", url: `http://${BENIGN}/app` } });
      await sleep(500);
      assert.equal((await agent("perform", { action: "snapshot" })).ok, true, "a new tab");
      await agent("perform", { action: "reload" });
      await sleep(500);
      assert.equal((await agent("perform", { action: "snapshot" })).ok, true, "after a reload");
      assert.match(
        (await inAgentTab("document.body.innerText")).result.value,
        /fresh headlines/,
        "its data loads after the reload too",
      );
    });

    it(
      "keeps the app's worker from a private address: held since the connection opened",
      needsPrivateAddress,
      async () => {
        await inAgentTab(`ask("http://${PRIVATE_ADDRESS}:${rc.port}/sw-running-fetch"); true`);
        let text = "";
        const deadline = Date.now() + 8000;
        while (!/SW SAID/.test(text) && Date.now() < deadline) {
          // oxlint-disable-next-line no-await-in-loop -- waits for the worker's answer
          await sleep(200);
          // oxlint-disable-next-line no-await-in-loop -- waits for the worker's answer
          text = (await inAgentTab("document.body.innerText")).result.value;
        }
        assert.deepEqual(hits, []);
        assert.match(text, /SW SAID: ERR/, "its fetch was refused");
      },
    );
  },
);

describe(
  "macChrome agent — real Google Chrome, the Mac's own loopback for any session",
  { skip: !enabled && "set OMNIGENT_REAL_CHROME_TEST=1 on a Mac with Chrome" },
  () => {
    // The sign-in page is a public site's, as Okta's is: Chrome's own Local Network Access
    // checks stay on, and only the Mac's loopback is granted.
    const rc = realChrome({ publicSite: true });
    const { agent, inAgentTab, benignPages } = rc;
    const servers = [];
    const devHits = [];
    // A server on the Mac's loopback: a dev server, or a local agent a sign-in page calls.
    async function devServer(name) {
      const server = http.createServer((request, response) => {
        devHits.push(`${name} ${request.url}`);
        response.setHeader("content-type", "text/html");
        response.setHeader("access-control-allow-origin", "*");
        response.end(`<title>${name}</title><p>${name} is up</p>`);
      });
      await new Promise((resolve) => {
        server.listen(0, "127.0.0.1", resolve);
      });
      servers.push(server);
      return server.address().port;
    }
    after(() => {
      for (const server of servers) server.close();
    });
    // A session on another machine: a newer web app sends main nothing of its host.
    const remote = {};

    it("opens the Mac's localhost for a remote host's session", async () => {
      const port = await devServer("mac-dev");
      for (const url of [`http://localhost:${port}/`, `http://127.0.0.1:${port}/`]) {
        // oxlint-disable-next-line no-await-in-loop -- one navigation at a time
        const opened = await agent("navigate", { url, ...remote });
        assert.deepEqual(opened, { ok: true }, url);
      }
      const snapshot = await agent("perform", { action: "snapshot", ...remote });
      assert.equal(snapshot.ok, true, JSON.stringify(snapshot));
      assert.match(snapshot.result, /mac-dev/);
      const shot = await agent("screenshot", remote);
      assert.equal(shot.ok, true, JSON.stringify(shot));
    });

    it("lets a page fetch the Mac's 127.0.0.1, as a sign-in's local check does", async () => {
      const port = await devServer("local-agent");
      benignPages.set("/sign-in", { body: "<title>sign in</title>" });
      const opened = await agent("navigate", { url: `http://${BENIGN}/sign-in`, ...remote });
      assert.equal(opened.ok, true, JSON.stringify(opened));
      const hitsBefore = devHits.length;
      const answer = await inAgentTab(
        `fetch("http://127.0.0.1:${port}/probe").then((r) => r.text(), (e) => "ERR " + e)`,
      );
      assert.match(answer.result.value, /local-agent is up/);
      assert.deepEqual(devHits.slice(hitsBefore), ["local-agent /probe"]);
    });
  },
);
