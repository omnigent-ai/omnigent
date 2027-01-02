// Unit tests for Databricks App sign-in (src/databricks-app-session.js): workspace
// discovery, stored-then-browser credentials, and which requests carry the bearer.

"use strict";

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");
const Module = require("node:module");

const electronStub = { shell: {}, safeStorage: { isEncryptionAvailable: () => false }, net: {} };
const origLoad = Module["_load"];
Module["_load"] = function (request, ...rest) {
  if (request === "electron") return electronStub;
  return origLoad.call(this, request, ...rest);
};

const {
  discoverAppWorkspace,
  createDatabricksAppSession,
  createDatabricksAppRequestHook,
} = require("../src/databricks-app-session");
const { isHttpsSubdomainUrl } = require("../src/url");

// Stand-ins for the Databricks App and workspace host rules, which url.test.js covers.
const APP = "https://demo-123.apps.example.test";
const WS = "https://ws.cloud.example";
const isAppUrl = (url) => isHttpsSubdomainUrl(url, ["apps.example.test"]);
const isTrustedOrigin = (origin) => isHttpsSubdomainUrl(origin, ["cloud.example"]);
const NOW = 1_800_000_000_000;
const EXPIRES_AT = NOW / 1000 + 3600;

function response(status, location, body = null) {
  return { status, headers: new Headers(location ? { location } : {}), body };
}

describe("discoverAppWorkspace", () => {
  it("returns the workspace a signed-out App request redirects to", async () => {
    const calls = [];
    const body = {
      cancel: async () => {
        calls.push("cancel");
      },
    };
    const fetchFn = async (url, init) => {
      calls.push({ url, redirect: init.redirect });
      return response(302, `${WS}/oidc/oauth2/v2.0/authorize?client_id=app`, body);
    };
    assert.equal(await discoverAppWorkspace(APP, { fetchFn, isTrustedOrigin }), WS);
    assert.deepEqual(calls, [{ url: `${APP}/`, redirect: "manual" }, "cancel"]);
  });

  it("refuses anything but a redirect to trusted Databricks OAuth endpoints", async () => {
    for (const [status, location] of [
      [200, undefined],
      [302, "/.auth/login"],
      [302, "https://identity.example/oidc/v1/authorize"],
      [302, `${WS.replace("https:", "http:")}/oidc/v1/authorize`],
      [302, `${WS}/login`],
      [401, `${WS}/oidc/v1/authorize`],
    ]) {
      // oxlint-disable-next-line no-await-in-loop -- One case at a time.
      await assert.rejects(
        discoverAppWorkspace(APP, {
          fetchFn: async () => response(status, location),
          isTrustedOrigin,
        }),
        (error) => error.phase === "workspace discovery" && error.status === status,
        `${status} ${location}`,
      );
    }
  });
});

function appSession({ stored, loaded, now = () => NOW } = {}) {
  const calls = { discover: [], login: [], saved: [], stored: [] };
  const session = createDatabricksAppSession({
    isAppUrl,
    discoverWorkspace: async (origin) => {
      calls.discover.push(origin);
      return WS;
    },
    login: async (origin) => {
      calls.login.push(origin);
      return {
        tokens: { access_token: "fresh", refresh_token: "r", expires_at: EXPIRES_AT },
        issuerOrigin: WS,
      };
    },
    storedToken: async (origin, options) => {
      calls.stored.push([origin, options]);
      if (stored instanceof Error) throw stored;
      if (!stored) throw Object.assign(new Error("none"), { errorCode: "NO_STORED_TOKEN" });
      return stored;
    },
    loadToken: () =>
      loaded ?? (stored ? { access_token: stored, expires_at: EXPIRES_AT, workspace: WS } : null),
    saveToken: (...args) => calls.saved.push(args),
    now,
  });
  return { session, calls };
}

describe("Databricks App session", () => {
  it("restores stored credentials without opening the browser", async () => {
    const { session, calls } = appSession({ stored: "kept" });
    assert.equal(await session.ensure(APP, { interactive: false }), APP);
    assert.deepEqual(calls.stored, [[APP, { minValiditySeconds: 120, forceRefresh: false }]]);
    assert.deepEqual(calls.login, []);
    assert.equal(session.authorization(APP), "Bearer kept");
    assert.equal(session.expiresAt(APP), EXPIRES_AT * 1000);
    assert.equal(session.workspaceOrigin(APP), WS);
  });

  it("signs in through the App's workspace when no stored credential is usable", async () => {
    for (const options of [
      { stored: undefined },
      { stored: "kept", loaded: { access_token: "other" } },
    ]) {
      const { session, calls } = appSession(options);
      // oxlint-disable-next-line no-await-in-loop -- One case at a time.
      await session.ensure(APP);
      assert.deepEqual(calls.discover, [APP]);
      assert.deepEqual(calls.login, [WS]);
      assert.deepEqual(calls.saved, [
        [APP, { access_token: "fresh", refresh_token: "r", expires_at: EXPIRES_AT }, WS, WS],
      ]);
      assert.equal(session.authorization(APP), "Bearer fresh");
      assert.equal(session.workspaceOrigin(APP), WS);
    }
  });

  it("skips stored credentials for an explicit browser sign-in", async () => {
    const { session, calls } = appSession({ stored: "kept" });
    await session.ensure(APP, { useStoredCredentials: false });
    assert.deepEqual(calls.stored, []);
    assert.equal(session.authorization(APP), "Bearer fresh");
  });

  it("never opens the browser to renew, or after a transient refresh failure", async () => {
    const transient = Object.assign(new Error("unavailable"), { status: 503 });
    for (const [stored, interactive] of [
      [undefined, false],
      [transient, true],
    ]) {
      const { session, calls } = appSession({ stored });
      // oxlint-disable-next-line no-await-in-loop -- One case at a time.
      await assert.rejects(session.ensure(APP, { interactive }));
      assert.deepEqual(calls.login, []);
      assert.equal(session.authorization(APP), null);
    }
  });

  it("marks a failed browser sign-in as not resumable", async () => {
    const session = createDatabricksAppSession({
      isAppUrl,
      discoverWorkspace: async () => WS,
      login: async () => {
        throw new Error("denied");
      },
      storedToken: async () => {
        throw new Error("none");
      },
    });
    await assert.rejects(session.ensure(APP), (error) => error.resumable === false);
  });

  it("only signs in to Databricks App URLs", async () => {
    const { session, calls } = appSession();
    for (const origin of [WS, "https://server.example", APP.replace("https:", "http:")]) {
      // oxlint-disable-next-line no-await-in-loop -- One case at a time.
      await assert.rejects(session.ensure(origin), /Databricks App URL/);
    }
    assert.deepEqual(calls.stored, []);
    await assert.rejects(createDatabricksAppSession().ensure(APP), /Databricks App URL/);
  });

  it("stops sending an expired or forgotten credential", async () => {
    let clock = NOW;
    const { session } = appSession({ stored: "kept", now: () => clock });
    await session.ensure(APP, { interactive: false });
    clock = EXPIRES_AT * 1000;
    assert.equal(session.authorization(APP), null);
    clock = NOW;
    session.forget(APP);
    assert.equal(session.authorization(APP), null);
    assert.equal(session.expiresAt(APP), null);
    assert.equal(session.workspaceOrigin(APP), null);
  });
});

describe("Databricks App request hook", () => {
  const hook = createDatabricksAppRequestHook({
    authorization: (origin) => (origin === APP ? "Bearer app-token" : null),
    isConnectedWindow: (webContentsId, origin) => webContentsId === 7 && origin === APP,
  });
  const request = (details) => hook({ webContentsId: 7, requestHeaders: {}, ...details });

  it("adds the bearer to the connected window's App requests and top-level loads, replacing any other", () => {
    const bearer = { Authorization: "Bearer app-token" };
    assert.deepEqual(
      request({
        url: `${APP}/v1/sessions`,
        initiatorOrigin: APP,
        requestHeaders: { Accept: "*/*", authorization: "Basic x", Origin: APP },
      }),
      { Accept: "*/*", Origin: APP, ...bearer },
    );
    assert.deepEqual(
      request({ url: `${APP.replace("https:", "wss:")}/v1/stream`, initiatorOrigin: APP }),
      bearer,
    );
    assert.deepEqual(request({ url: `${APP}/`, resourceType: "mainFrame", method: "GET" }), bearer);
    // An integration provider's page returning the window to the App's OAuth callback.
    assert.deepEqual(
      request({
        url: `${APP}/v1/connections/github/callback?code=1`,
        resourceType: "mainFrame",
        method: "GET",
        initiatorOrigin: "https://github.example",
      }),
      bearer,
    );
  });

  it("leaves requests other windows, sites or Apps make untouched", () => {
    for (const details of [
      { url: `${APP}/v1/sessions`, webContentsId: 8, initiatorOrigin: APP },
      { url: `${APP}/v1/sessions`, initiatorOrigin: "https://other.example" },
      {
        url: `${APP}/`,
        resourceType: "mainFrame",
        method: "POST",
        initiatorOrigin: "https://other.example",
      },
      { url: `${APP}/`, resourceType: "subFrame", method: "GET" },
      {
        url: `${APP}/v1/sessions`,
        initiatorOrigin: APP,
        requestHeaders: { origin: "https://other.example" },
      },
      { url: `${APP}/image.png`, resourceType: "image" },
      { url: `${APP}/`, resourceType: "subFrame" },
      { url: "https://other-1.apps.example.test/v1/sessions", initiatorOrigin: APP },
      { url: `${WS}/api/2.0/preview/scim/v2/Me`, initiatorOrigin: APP },
      { url: "not a url" },
    ]) {
      assert.equal(request(details), null, JSON.stringify(details));
    }
  });
});
