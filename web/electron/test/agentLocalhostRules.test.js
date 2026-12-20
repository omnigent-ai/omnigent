// One table of localhost cases, run with `node --test` against both the in-app browser's
// agent guard (browserViewRegistry.js) and Mac Chrome's (macChromeWatch.js). The in-app
// browser opens localhost only for a host that may; Mac Chrome always opens the Mac's own
// loopback, whichever host the session runs on, and neither opens other private addresses.

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");

const { createBrowserViewRegistry } = require("../src/browserViewRegistry");
const { createBrowserViewBoundsController } = require("../src/browserViewBounds");
const { requestVerdict, responseVerdict } = require("../src/macChromeWatch");

// The Mac's own name resolution. dev.example and fastpass.authenticatorlocalprod.com are
// names that resolve to loopback (as Okta FastPass's does), as does 127.0.0.1.nip.io.
const DNS = {
  "public.example": ["93.184.215.14"],
  "dev.example": ["127.0.0.1"],
  "fastpass.authenticatorlocalprod.com": ["127.0.0.1"],
  "127.0.0.1.nip.io": ["127.0.0.1"],
  "10.0.0.1.nip.io": ["10.0.0.1"],
  "192.168.1.1.nip.io": ["192.168.1.1"],
  "mixed.example": ["127.0.0.1", "10.0.0.1"],
};
const resolveHost = async (hostname) => DNS[hostname] ?? [];
const resolveProxy = async () => "DIRECT";

// [url, connected address, in-app for a host that may open localhost, in-app for one that
// may not, Mac Chrome for any host]
const CASES = [
  ["http://localhost:3000/", "127.0.0.1", true, false, true],
  ["http://127.0.0.1:3000/", "127.0.0.1", true, false, true],
  ["http://127.0.0.1:65151/", "127.0.0.1", true, false, true],
  ["http://[::1]:3000/", "::1", true, false, true],
  ["http://app.localhost:3000/", "127.0.0.1", true, false, true],
  ["http://localhost.:3000/", "127.0.0.1", false, false, true],
  ["http://app.localhost.:3000/", "127.0.0.1", false, false, true],
  ["ws://localhost:3000/socket", "127.0.0.1", true, false, true],
  ["http://127.0.0.2:3000/", "127.0.0.2", false, false, true],
  ["http://dev.example:3000/", "127.0.0.1", false, false, true],
  ["https://fastpass.authenticatorlocalprod.com:65151/", "127.0.0.1", false, false, true],
  ["http://127.0.0.1.nip.io/", "127.0.0.1", false, false, true],
  ["http://10.0.0.1/", "10.0.0.1", false, false, false],
  ["http://192.168.1.1/", "192.168.1.1", false, false, false],
  ["http://169.254.169.254/latest/meta-data/", "169.254.169.254", false, false, false],
  ["http://10.0.0.1.nip.io/", "10.0.0.1", false, false, false],
  ["http://192.168.1.1.nip.io/", "192.168.1.1", false, false, false],
  ["http://mixed.example/", "127.0.0.1", false, false, false],
  ["https://public.example/", "93.184.215.14", true, true, true],
];

/** The in-app browser's guard, for one agent view whose host may open localhost or not. */
function inAppBrowser(eligible) {
  let nextId = 1;
  const registry = createBrowserViewRegistry({
    WebContentsViewCtor: () => ({
      setBounds() {},
      webContents: {
        id: nextId++,
        loadURL() {},
        close() {},
        removeListener() {},
        on() {},
        setWindowOpenHandler() {},
      },
    }),
    createBoundsController: createBrowserViewBoundsController,
    attachToHost() {},
    detachFromHost() {},
    sendToRenderer() {},
    getHostZoomFactor: () => 1,
    partitionScope: "parity",
    resolveHost: async (hostname) => resolveHost(hostname),
    resolveProxy,
    allowsLocalhost: (context) => context?.eligible === true,
  });
  registry.openOrNavigate("s", "https://public.example/", undefined, {
    agent: true,
    agentContext: { eligible },
  });
  const webContentsId = registry.get("s").view.webContents.id;
  return {
    request: async (url) =>
      !(await registry.shouldCancelAgentRequest({ webContentsId, url, resourceType: "xhr" })),
    response: async (url, ip) =>
      !(await registry.shouldCancelAgentResponse({
        webContentsId,
        url,
        ip,
        resourceType: "xhr",
        statusCode: 200,
      })),
  };
}

/** Mac Chrome's guard: the same policy, with the Mac's loopback always allowed. */
function macChrome() {
  const policy = { resolveHost, resolveProxy };
  return {
    request: async (url) => (await requestVerdict(url, policy)).ok,
    response: async (url, ip) => (await responseVerdict({ url, remoteIPAddress: ip }, policy)).ok,
  };
}

describe("agent localhost: the in-app browser by its host's rule, Mac Chrome always the Mac's own", () => {
  for (const eligible of [true, false]) {
    for (const [url, ip, allowedIfEligible, allowedOtherwise, allowedOnMac] of CASES) {
      const expected = eligible ? allowedIfEligible : allowedOtherwise;
      it(`${eligible ? "a host that may" : "a host that may not"} open localhost: ${url}`, async () => {
        const inApp = inAppBrowser(eligible);
        const mac = macChrome();
        assert.equal(await inApp.request(url), expected, "in-app request");
        assert.equal(await mac.request(url), allowedOnMac, "Mac Chrome request");
        const httpUrl = url.replace(/^ws/, "http");
        if (expected) assert.equal(await inApp.response(httpUrl, ip), true, "in-app response");
        if (allowedOnMac) {
          assert.equal(await mac.response(httpUrl, ip), true, "Mac Chrome response");
        }
      });
    }
  }

  it("holds Mac Chrome's absolute *.localhost names to a direct route, as the relative ones", async () => {
    const proxied = { resolveHost, resolveProxy: async () => "PROXY proxy.example:3128" };
    for (const url of ["http://app.localhost./", "http://app.localhost/"]) {
      // oxlint-disable-next-line no-await-in-loop -- one name at a time
      assert.equal((await requestVerdict(url, proxied)).ok, false, url);
      // oxlint-disable-next-line no-await-in-loop -- one name at a time
      assert.equal((await requestVerdict(url, { resolveHost, resolveProxy })).ok, true, url);
    }
  });

  it("refuses on Mac Chrome a public name whose connection landed on another private address", async () => {
    const mac = macChrome();
    for (const ip of ["10.0.0.1", "192.168.1.1", "169.254.169.254", "100.64.0.1"]) {
      // oxlint-disable-next-line no-await-in-loop -- one address at a time
      assert.equal(await mac.response("https://public.example/", ip), false, ip);
    }
    // Landing on the Mac's own loopback is the Mac's localhost, which it may open.
    assert.equal(await mac.response("https://public.example/", "127.0.0.1"), true);
  });
});
