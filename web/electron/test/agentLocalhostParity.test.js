// One table of localhost cases, run with `node --test` against both the in-app browser's
// agent guard (browserViewRegistry.js) and Mac Chrome's (macChromeWatch.js): Mac Chrome's
// localhost rule must be the in-app browser's, case for case.

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");

const { createBrowserViewRegistry } = require("../src/browserViewRegistry");
const { createBrowserViewBoundsController } = require("../src/browserViewBounds");
const { requestVerdict, responseVerdict } = require("../src/macChromeWatch");

// The Mac's own name resolution: dev.example is a public name that resolves to loopback.
const DNS = {
  "public.example": ["93.184.215.14"],
  "dev.example": ["127.0.0.1"],
};
const resolveHost = async (hostname) => DNS[hostname] ?? [];
const resolveProxy = async () => "DIRECT";

// [url, connected address, allowed for a host that may open localhost, allowed for one that may not]
const CASES = [
  ["http://localhost:3000/", "127.0.0.1", true, false],
  ["http://127.0.0.1:3000/", "127.0.0.1", true, false],
  ["http://[::1]:3000/", "::1", true, false],
  ["http://app.localhost:3000/", "127.0.0.1", true, false],
  ["ws://localhost:3000/socket", "127.0.0.1", true, false],
  ["http://127.0.0.2:3000/", "127.0.0.2", false, false],
  ["http://10.0.0.1/", "10.0.0.1", false, false],
  ["http://169.254.169.254/latest/meta-data/", "169.254.169.254", false, false],
  ["http://dev.example:3000/", "127.0.0.1", false, false],
  ["https://public.example/", "93.184.215.14", true, true],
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

/** Mac Chrome's guard, under the same localhost rule. */
function macChrome(eligible) {
  const policy = { resolveHost, resolveProxy, allowLocalhost: eligible };
  return {
    request: async (url) => (await requestVerdict(url, policy)).ok,
    response: async (url, ip) => (await responseVerdict({ url, remoteIPAddress: ip }, policy)).ok,
  };
}

describe("agent localhost: Mac Chrome follows the in-app browser case for case", () => {
  for (const eligible of [true, false]) {
    for (const [url, ip, allowedIfEligible, allowedOtherwise] of CASES) {
      const expected = eligible ? allowedIfEligible : allowedOtherwise;
      it(`${eligible ? "a host that may" : "a host that may not"} open localhost: ${url}`, async () => {
        const inApp = inAppBrowser(eligible);
        const mac = macChrome(eligible);
        assert.equal(await inApp.request(url), expected, "in-app request");
        assert.equal(await mac.request(url), expected, "Mac Chrome request");
        const httpUrl = url.replace(/^ws/, "http");
        assert.equal(
          await inApp.response(httpUrl, ip),
          await mac.response(httpUrl, ip),
          "responses agree",
        );
        if (expected)
          assert.equal(await mac.response(httpUrl, ip), true, "its response is allowed");
      });
    }
  }
});
