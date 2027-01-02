"use strict";

const { describe, it } = require("node:test");
const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const {
  DATABRICKS_BROWSER_AUTH_KEY,
  readDatabricksAuthMode,
  usesDatabricksBrowserAuth,
  isDatabricksLoginUrl,
  isTransientRenewalError,
  IP_ACL_BLOCKED,
  SESSION_TRANSPORT,
  createDatabricksAuth,
} = require("../src/databricks-auth");
const { isHttpsSubdomainUrl } = require("../src/url");

const ORIGIN = "https://workspace.cloud.databricks.com";
// A stand-in for the Databricks App host rule, which url.test.js covers.
const APP = "https://demo-123.apps.example.test";
const isAppUrl = (url) => isHttpsSubdomainUrl(url, ["apps.example.test"]);
const TARGET = `${ORIGIN}/omnigent/c/chat`;
const NOW = 1_800_000_000_000;
const cookie = () => ({
  name: "DBAUTH",
  domain: new URL(ORIGIN).hostname,
  hostOnly: true,
  path: "/",
  value: "test-session",
  expirationDate: NOW / 1000 + 3600,
});
const drain = () =>
  new Promise((resolve) => {
    setImmediate(resolve);
  });

function harness({
  mode = "browser",
  ensureSession,
  loadRejection,
  appExpiry = () => null,
  appWorkspace = () => null,
} = {}) {
  const timers = new Map();
  const calls = { renew: [], load: [], errors: [] };
  let jar = [cookie()];
  let guard;
  const cookies = Object.assign(new EventEmitter(), { get: async () => jar });
  const session = {
    cookies,
    webRequest: {
      onBeforeRequest: (fn) => {
        guard = fn;
      },
    },
  };
  const windows = new Map();
  const auth = createDatabricksAuth({
    session,
    getWindow: (id) =>
      [...windows.keys()].find((win) => !win.isDestroyed() && win.webContents.id === id),
    getOrigin: (win) =>
      usesDatabricksBrowserAuth(windows.get(win), mode, isAppUrl) ? windows.get(win) : null,
    isSetupUrl: (url) => url === "file:///setup/index.html",
    onAuthRequired: (win, url, error) => calls.errors.push({ win, url, error }),
    ensureSession: async (...args) => {
      calls.renew.push(args);
      if (ensureSession) return ensureSession(...args);
      jar = [cookie()];
      return ORIGIN;
    },
    isAppOrigin: isAppUrl,
    getAppCredentialExpiry: appExpiry,
    getAppWorkspace: appWorkspace,
    now: () => NOW,
    setTimeoutFn: (fn, delay) => {
      const id = {};
      timers.set(id, { fn, delay });
      return id;
    },
    clearTimeoutFn: (id) => timers.delete(id),
  });
  let nextId = 0;
  function window(origin = ORIGIN) {
    const wc = Object.assign(new EventEmitter(), { id: ++nextId });
    const win = {
      webContents: wc,
      isDestroyed: () => false,
      loadURL: async (url) => {
        calls.load.push({ win, url });
        if (loadRejection) throw loadRejection;
      },
    };
    windows.set(win, origin);
    return win;
  }
  function request(win, url, resourceType = "mainFrame") {
    let result;
    guard({ webContentsId: win.webContents.id, url, resourceType }, (value) => {
      result = value;
    });
    return result;
  }
  return {
    auth,
    window,
    windows,
    calls,
    timers,
    request,
    session,
    removeCookie(cause = "expired") {
      jar = [];
      cookies.emit("changed", {}, cookie(), cause, true);
    },
    setCookie(value) {
      jar = [value];
      cookies.emit("changed", {}, value, "explicit", false);
    },
  };
}

describe("Databricks authentication mode", () => {
  it("registers a true default without overriding an explicit false preference", () => {
    const calls = [];
    assert.equal(
      readDatabricksAuthMode({
        platform: "darwin",
        registerDefaults: (value) => calls.push(value),
        getUserDefault: (key, type) => {
          calls.push([key, type]);
          return false;
        },
      }),
      "embedded",
    );
    assert.deepEqual(calls, [
      { [DATABRICKS_BROWSER_AUTH_KEY]: true },
      [DATABRICKS_BROWSER_AUTH_KEY, "boolean"],
    ]);
  });
  it("defaults to browser mode when the preference is absent or true", () => {
    for (const value of [undefined, true]) {
      let registered;
      assert.equal(
        readDatabricksAuthMode({
          platform: "darwin",
          registerDefaults: (defaults) => {
            registered = defaults;
          },
          getUserDefault: (key) => value ?? registered[key],
        }),
        "browser",
      );
    }
  });
  it("does not implicitly roll back when reading preferences fails", () => {
    assert.equal(
      readDatabricksAuthMode({
        platform: "darwin",
        registerDefaults() {
          throw new Error("unavailable");
        },
        getUserDefault: () => false,
      }),
      "browser",
    );
    assert.equal(
      readDatabricksAuthMode({ platform: "linux", getUserDefault: () => false }),
      "browser",
    );
  });
  it("limits browser mode to HTTPS Databricks workspace/account URLs", () => {
    for (const url of [
      ORIGIN,
      "https://accounts.cloud.databricks.com",
      "https://adb-1.2.azuredatabricks.net/omnigent",
    ]) {
      assert.equal(usesDatabricksBrowserAuth(url, "browser"), true);
      assert.equal(usesDatabricksBrowserAuth(url, "embedded"), false);
    }
    for (const url of [
      "http://localhost:8000",
      "https://server.example",
      "https://notdatabricks.com",
      `http://${new URL(ORIGIN).host}`,
      `${ORIGIN}:8443`,
      null,
    ]) {
      assert.equal(usesDatabricksBrowserAuth(url, "browser", isAppUrl), false);
    }
  });
  it("uses browser mode for a Databricks App unless embedded sign-in is selected", () => {
    assert.equal(usesDatabricksBrowserAuth(`${APP}/omnigent`, "browser", isAppUrl), true);
    assert.equal(usesDatabricksBrowserAuth(`${APP}/omnigent`, "embedded", isAppUrl), false);
    assert.equal(usesDatabricksBrowserAuth(`${APP}/omnigent`, "browser"), false);
  });
  it("recognizes workspace auth gates without classifying app authentication as platform SSO", () => {
    for (const path of [
      "/login",
      "/login/sso?o=1",
      "/login.html",
      "/oidc/v1/authorize",
      "/.auth/callback",
    ]) {
      assert.equal(isDatabricksLoginUrl(`${ORIGIN}${path}`, ORIGIN), true);
    }
    for (const url of [TARGET, `${ORIGIN}/auth/callback`, "https://server.example/login"]) {
      assert.equal(isDatabricksLoginUrl(url, ORIGIN), false);
    }
  });
  it("treats a Databricks App's redirect to its workspace's OAuth as its sign-in gate", () => {
    const app = { app: true, appWorkspace: ORIGIN };
    const signIn = `${ORIGIN}/oidc/oauth2/v2.0/authorize?x=1`;
    const returningTo = (path) =>
      `${ORIGIN}/oidc/v1/authorize?redirect_uri=${encodeURIComponent(`${APP}${path}`)}`;
    assert.equal(isDatabricksLoginUrl(signIn, APP, app), true);
    assert.equal(isDatabricksLoginUrl(returningTo("/.auth/callback"), APP, app), true);
    const handoff = { ...app, handoff: true };
    assert.equal(isDatabricksLoginUrl(returningTo("/.auth/callback"), APP, handoff), true);
    assert.equal(isDatabricksLoginUrl(signIn, APP, handoff), false, "a step of the consent");
    assert.equal(isDatabricksLoginUrl(signIn, APP, { app: true }), false, "without a workspace");
    assert.equal(isDatabricksLoginUrl(`${APP}/.auth/callback`, APP, { app: true }), true);
    for (const url of [
      `${ORIGIN}/login`,
      `${ORIGIN}/omnigent`,
      "https://other.cloud.example/oidc/v1/authorize",
      "https://accounts.cloud.databricks.com/oidc/v1/authorize",
      "https://server.example/oidc/v1/authorize",
      `${APP}/v1/sessions`,
      // The App's own routes, such as an Omnigent server's sign-in page.
      `${APP}/login`,
      `${APP}/login/sso`,
      `${APP}/login.html`,
      `${APP}/oidc/callback`,
      // An integration's consent at the same workspace.
      returningTo("/v1/connections/databricks/callback"),
    ]) {
      assert.equal(isDatabricksLoginUrl(url, APP, app), false, url);
    }
    // A workspace never treats another workspace's OAuth endpoints as its own gate.
    assert.equal(
      isDatabricksLoginUrl("https://other.cloud.example/oidc/v1/authorize", ORIGIN),
      false,
    );
  });
});

describe("Databricks browser session lifecycle", () => {
  it("renews before cookie expiry without navigation or opening authentication", async (t) => {
    const h = harness();
    t.after(() => h.auth.dispose());
    const win = h.window();
    await h.auth.attach(win, `${ORIGIN}/omnigent`, TARGET);
    assert.equal(h.calls.renew.length, 0);
    const scheduled = [...h.timers.values()][0];
    assert.equal(scheduled.delay, 3_540_000);
    scheduled.fn();
    await drain();
    assert.equal(h.calls.renew.length, 1);
    assert.equal(h.calls.renew[0][2].interactive, false);
    assert.deepEqual(h.calls.load, []);
  });
  it("renews a removed cookie once for concurrent windows, without reloading them", async (t) => {
    const h = harness();
    t.after(() => h.auth.dispose());
    await h.auth.attach(h.window(), `${ORIGIN}/omnigent`);
    await h.auth.attach(h.window(), `${ORIGIN}/omnigent`);
    h.removeCookie();
    await drain();
    assert.equal(h.calls.renew.length, 1);
    assert.deepEqual(h.calls.load, []);
    assert.deepEqual(h.calls.errors, []);
  });
  it("does not renew merely because a cookie is being overwritten", async (t) => {
    const h = harness();
    t.after(() => h.auth.dispose());
    await h.auth.attach(h.window(), `${ORIGIN}/omnigent`);
    h.removeCookie("overwrite");
    h.setCookie(cookie());
    await drain();
    assert.equal(h.calls.renew.length, 0);
  });
  it("blocks login documents and API redirects before embedded SSO loads", async (t) => {
    const h = harness();
    t.after(() => h.auth.dispose());
    const win = h.window();
    await h.auth.attach(win, `${ORIGIN}/omnigent`, TARGET);
    assert.deepEqual(h.request(win, `${ORIGIN}/login/sso`), { cancel: true });
    assert.deepEqual(h.request(win, `${ORIGIN}/login.html`, "xhr"), { cancel: true });
    await drain();
    assert.equal(h.calls.renew.length, 1);
    assert.deepEqual(h.calls.load, [{ win, url: TARGET }]);
  });
  it("requires explicit browser sign-in when silent renewal fails, never an embedded reload", async (t) => {
    const h = harness({
      ensureSession: async () => {
        throw new Error("no stored token");
      },
    });
    t.after(() => h.auth.dispose());
    const win = h.window();
    await h.auth.attach(win, `${ORIGIN}/omnigent`);
    h.removeCookie();
    await drain();
    assert.equal(h.calls.errors.length, 1);
    assert.match(h.calls.errors[0].error.message, /no stored token/);
    assert.deepEqual(h.calls.load, []);
    assert.equal(h.timers.size, 0);
  });
  it("checks a window's session in place and reports a refused renewal unless a newer page replaced it", async (t) => {
    let blocked = false;
    const h = harness({
      ensureSession: async () => {
        if (blocked) {
          throw Object.assign(new Error("blocked"), { status: 403, errorCode: IP_ACL_BLOCKED });
        }
        return ORIGIN;
      },
    });
    t.after(() => h.auth.dispose());
    const win = h.window();
    assert.equal(h.auth.checkSession(win, "test"), null);
    await h.auth.attach(win, `${ORIGIN}/omnigent`, TARGET);
    assert.equal(await h.auth.checkSession(win, "test"), true);
    blocked = true;
    assert.equal(await h.auth.checkSession(win, "test", () => true), true);
    assert.deepEqual(h.calls.errors, []);
    assert.equal(h.timers.size, 1);
    assert.equal(await h.auth.checkSession(win, "test"), false);
    assert.equal(h.calls.renew.length, 3);
    assert.deepEqual(h.calls.load, []);
    assert.deepEqual(
      h.calls.errors.map(({ url, error }) => [url, error.errorCode]),
      [[`${ORIGIN}/omnigent`, IP_ACL_BLOCKED]],
    );
  });
  it("keeps a newer page when a superseded check cannot reschedule after cookie removal", async (t) => {
    let refuse;
    const h = harness({
      ensureSession: () =>
        new Promise((_resolve, reject) => {
          refuse = () =>
            reject(Object.assign(new Error("blocked"), { status: 403, errorCode: IP_ACL_BLOCKED }));
        }),
    });
    t.after(() => h.auth.dispose());
    const win = h.window();
    await h.auth.attach(win, `${ORIGIN}/omnigent`, TARGET);
    let superseded = false;
    const checked = h.auth.checkSession(win, "test", () => superseded);
    await drain();
    superseded = true;
    h.removeCookie();
    refuse();

    assert.equal(await checked, true);
    assert.deepEqual(h.calls.errors, []);
    assert.deepEqual(h.calls.load, []);
    assert.equal(h.calls.renew.length, 1);
  });
  it("reports a refused renewal that a blocked login joined after a superseded check", async (t) => {
    let refuse;
    const h = harness({
      ensureSession: () =>
        new Promise((_resolve, reject) => {
          refuse = () =>
            reject(Object.assign(new Error("blocked"), { status: 403, errorCode: IP_ACL_BLOCKED }));
        }),
    });
    t.after(() => h.auth.dispose());
    const win = h.window();
    await h.auth.attach(win, `${ORIGIN}/omnigent`, TARGET);
    const checked = h.auth.checkSession(win, "test", () => true);
    h.request(win, `${ORIGIN}/login`);
    await drain();
    refuse();
    assert.equal(await checked, false);
    assert.equal(h.calls.renew.length, 1);
    assert.deepEqual(
      h.calls.errors.map(({ error }) => error.errorCode),
      [IP_ACL_BLOCKED],
    );
  });
  for (const cookiePresent of [true, false]) {
    it(`reports the refused renewal to a caller joining rescheduling with cookie ${cookiePresent ? "present" : "missing"}`, async (t) => {
      const h = harness({
        ensureSession: async () => {
          throw Object.assign(new Error("blocked"), { status: 403, errorCode: IP_ACL_BLOCKED });
        },
      });
      t.after(() => h.auth.dispose());
      const win = h.window();
      await h.auth.attach(win, `${ORIGIN}/omnigent`, TARGET);
      const readCookies = h.session.cookies.get;
      let releaseCookies;
      h.session.cookies.get = (...args) =>
        new Promise((resolve) => {
          releaseCookies = () => resolve(readCookies(...args));
        });
      const checked = h.auth.checkSession(win, "test", () => true);
      await drain();
      h.request(win, `${ORIGIN}/login`);
      if (!cookiePresent) h.removeCookie();
      releaseCookies();
      assert.equal(await checked, false);
      assert.equal(h.calls.renew.length, 1);
      assert.deepEqual(
        h.calls.errors.map(({ error }) => error.errorCode),
        [IP_ACL_BLOCKED],
      );
      assert.equal(isTransientRenewalError(h.calls.errors[0].error), true);
    });
  }
  it("keeps a rejected window blocked after unpinning until a new connection begins", async (t) => {
    const h = harness({
      ensureSession: async () => {
        throw new Error("expired without a refresh token");
      },
    });
    t.after(() => h.auth.dispose());
    const win = h.window();
    await h.auth.attach(win, `${ORIGIN}/omnigent`);
    h.removeCookie();
    await drain();
    h.auth.detach(win);
    h.windows.set(win, null);
    assert.deepEqual(h.request(win, `${ORIGIN}/login/sso`), { cancel: true });
    assert.deepEqual(h.request(win, "https://identity.example/login"), { cancel: true });
    assert.deepEqual(h.request(win, `${ORIGIN}/login`, "subFrame"), { cancel: true });
    assert.deepEqual(h.request(win, "file:///setup/index.html"), {});
    let blocked = 0;
    const event = {
      preventDefault: () => {
        blocked++;
      },
    };
    win.webContents.emit("will-navigate", event, `${ORIGIN}/login/sso`);
    win.webContents.emit("will-redirect", event, "https://identity.example/login");
    win.webContents.emit("will-navigate", event, "file:///setup/index.html");
    assert.equal(blocked, 2);
    h.auth.reset(win);
    assert.equal(win.webContents.listenerCount("will-navigate"), 0);
    assert.equal(win.webContents.listenerCount("will-redirect"), 0);
    h.windows.set(win, "https://server.example");
    assert.deepEqual(h.request(win, "https://server.example/"), {});
  });

  // A navigation outcome is not a credential signal: the cookie was already
  // renewed and verified before the reload starts.
  for (const [label, loadRejection] of [
    [
      "superseded by a newer navigation",
      Object.assign(new Error("ERR_ABORTED (-3) loading 'https://workspace...'"), {
        errno: -3,
        code: "ERR_ABORTED",
      }),
    ],
    [
      "failed to load",
      Object.assign(new Error("ERR_CONNECTION_REFUSED (-102)"), {
        errno: -102,
        code: "ERR_CONNECTION_REFUSED",
      }),
    ],
  ]) {
    it(`keeps the renewed connection when the recovery reload is ${label}`, async (t) => {
      const h = harness({ loadRejection });
      t.after(() => h.auth.dispose());
      const win = h.window();
      await h.auth.attach(win, `${ORIGIN}/omnigent`, TARGET);
      h.request(win, `${ORIGIN}/login`);
      await drain();
      assert.equal(h.calls.renew.length, 1);
      assert.deepEqual(
        h.calls.load.map((l) => l.url),
        [TARGET],
      );
      // Renewal succeeded, so the user must not be sent back to the selector...
      assert.deepEqual(h.calls.errors, []);
      // ...and the connection stays attached with its next renewal armed.
      assert.equal(h.timers.size, 1);
    });
  }

  it("stops repeated rejection rather than entering a renewal/reload loop", async (t) => {
    const h = harness();
    t.after(() => h.auth.dispose());
    const win = h.window();
    await h.auth.attach(win, `${ORIGIN}/omnigent`);
    h.request(win, `${ORIGIN}/login`);
    await drain();
    h.request(win, `${ORIGIN}/login`);
    await drain();
    assert.equal(h.calls.renew.length, 1);
    assert.equal(h.calls.errors.length, 1);
    assert.equal(h.calls.errors[0].error.errorCode, "SESSION_REJECTED");
  });
  it("does not use an arbitrary foreign navigation as an expiry signal", async (t) => {
    const h = harness();
    t.after(() => h.auth.dispose());
    const win = h.window();
    await h.auth.attach(win, `${ORIGIN}/omnigent`);
    assert.deepEqual(h.request(win, "https://another.example/"), { cancel: true });
    await drain();
    assert.equal(h.calls.renew.length, 0);
    assert.equal(h.calls.errors.length, 1);
  });
  it("does not interfere with third-party subresources or other auth modes", async (t) => {
    const h = harness();
    t.after(() => h.auth.dispose());
    const win = h.window();
    await h.auth.attach(win, `${ORIGIN}/omnigent`);
    assert.deepEqual(h.request(win, "https://another.example/image.png", "image"), {});
    h.windows.set(win, "https://server.example");
    assert.deepEqual(h.request(win, "https://identity.example/login"), {});
    const legacy = harness({ mode: "embedded" });
    t.after(() => legacy.auth.dispose());
    assert.deepEqual(legacy.request(legacy.window(), `${ORIGIN}/login/sso`), {});
    assert.equal(legacy.calls.renew.length, 0);
  });
  it("does not overwrite navigation completed while renewal was in flight", async (t) => {
    let resolve;
    const h = harness({
      ensureSession: () =>
        new Promise((r) => {
          resolve = r;
        }),
    });
    t.after(() => h.auth.dispose());
    const win = h.window();
    await h.auth.attach(win, `${ORIGIN}/omnigent`, TARGET);
    h.request(win, `${ORIGIN}/login`);
    await drain();
    win.webContents.emit("did-navigate", {}, `${ORIGIN}/omnigent/c/another-chat`);
    resolve(ORIGIN);
    await drain();
    assert.deepEqual(h.calls.load, []);
  });
  it("detaches safely after the BrowserWindow has destroyed its webContents", async (t) => {
    const h = harness();
    t.after(() => h.auth.dispose());
    const win = h.window();
    await h.auth.attach(win, `${ORIGIN}/omnigent`);
    const wc = win.webContents;
    win.isDestroyed = () => true;
    win.webContents = null;
    h.auth.detach(win);
    assert.equal(h.timers.size, 0);
    assert.equal(wc.listenerCount("did-navigate"), 0);
  });

  it("disposes pending recovery on server switch without navigating the new server", async (t) => {
    let resolve;
    const h = harness({
      ensureSession: () =>
        new Promise((r) => {
          resolve = r;
        }),
    });
    t.after(() => h.auth.dispose());
    const win = h.window();
    await h.auth.attach(win, `${ORIGIN}/omnigent`);
    h.request(win, `${ORIGIN}/login`);
    await drain();
    h.auth.detach(win);
    h.windows.set(win, "https://server.example");
    resolve(ORIGIN);
    await drain();
    assert.equal(h.timers.size, 0);
    assert.deepEqual(h.calls.load, []);
    assert.deepEqual(h.calls.errors, []);
  });
  it("renews a Databricks App's token before expiry and when the App redirects to sign-in", async (t) => {
    let expiry = NOW + 3_600_000;
    const h = harness({
      appExpiry: (origin) => (origin === APP ? expiry : null),
      appWorkspace: (origin) => (origin === APP ? ORIGIN : null),
    });
    t.after(() => h.auth.dispose());
    const win = h.window(APP);
    await h.auth.attach(win, `${APP}/`, `${APP}/c/chat`);
    assert.equal([...h.timers.values()][0].delay, 3_540_000);
    expiry = NOW + 5_400_000;
    [...h.timers.values()][0].fn();
    await drain();
    assert.deepEqual(h.calls.renew[0].slice(1), [APP, { interactive: false, refresh: false }]);
    assert.deepEqual(h.calls.load, [], "a scheduled renewal does not reload the App");
    assert.equal([...h.timers.values()][0].delay, 5_340_000);
    h.calls.renew.length = 0;
    h.removeCookie();
    await drain();
    assert.equal(h.calls.renew.length, 0, "workspace cookies are not the App's credential");
    for (const url of [
      "https://other.cloud.example/oidc/.well-known/openid-configuration",
      "https://accounts.cloud.databricks.com/oidc/v1/authorize",
    ]) {
      assert.deepEqual(h.request(win, url, "xhr"), {}, url);
    }
    await drain();
    assert.equal(
      h.calls.renew.length,
      0,
      "other Databricks OAuth endpoints are not the App's gate",
    );

    expiry = NOW + 7_200_000;
    const signIn = `${ORIGIN}/oidc/oauth2/v2.0/authorize?client_id=app`;
    assert.deepEqual(h.request(win, signIn), { cancel: true });
    await drain();
    assert.deepEqual(h.calls.renew[0].slice(1), [APP, { interactive: false, refresh: true }]);
    assert.deepEqual(h.calls.load, [{ win, url: `${APP}/c/chat` }]);
    assert.equal([...h.timers.values()][0].delay, 7_140_000);

    assert.deepEqual(h.request(win, "https://identity.example/sso"), { cancel: true });
    assert.equal(h.calls.errors.length, 1);
  });
  it("leaves a Databricks App's own routes and integration sign-ins to the App", async (t) => {
    const h = harness({ appExpiry: () => NOW + 3_600_000, appWorkspace: () => ORIGIN });
    t.after(() => h.auth.dispose());
    const win = h.window(APP);
    await h.auth.attach(win, `${APP}/`);
    for (const path of ["/login", "/login/sso", "/login.html", "/oidc/callback"]) {
      assert.deepEqual(h.request(win, `${APP}${path}`), {}, path);
      win.webContents.emit("did-navigate", {}, `${APP}${path}`);
      assert.equal(h.auth.isLoginUrl(`${APP}${path}`, APP), false, path);
    }
    const returningTo = (url, path) => `${url}?redirect_uri=${encodeURIComponent(`${APP}${path}`)}`;
    // Connect GitHub, then Databricks at the App's own workspace, each signing in on the way.
    for (const url of [
      returningTo(
        "https://github.example/login/oauth/authorize",
        "/v1/connections/github/callback",
      ),
      "https://github.example/login",
      `${APP}/v1/connections/github/callback?code=1`,
      returningTo(`${ORIGIN}/oidc/v1/authorize`, "/v1/connections/databricks/callback"),
      `${ORIGIN}/oidc/v1/consent`,
      `${ORIGIN}/login.html`,
      "https://identity.example/sso",
      `${APP}/v1/connections/databricks/callback?code=1`,
    ]) {
      assert.deepEqual(h.request(win, url), {}, url);
    }
    await drain();
    assert.deepEqual(h.calls.renew, []);
    assert.deepEqual(h.calls.errors, []);
    assert.deepEqual(h.request(win, `${APP}/.auth/callback`), { cancel: true });
    await drain();
    assert.equal(h.calls.renew.length, 1);
    assert.deepEqual(h.request(win, "https://identity.example/sso"), { cancel: true });
    assert.equal(h.calls.errors.length, 1, "the App left outside an integration's sign-in");
  });
  it("forces a refresh when the App refuses its token during an ordinary renewal", async (t) => {
    const waiting = [];
    const h = harness({
      appExpiry: () => NOW + 3_600_000,
      appWorkspace: () => ORIGIN,
      ensureSession: () =>
        new Promise((resolve) => {
          waiting.push(resolve);
        }),
    });
    t.after(() => h.auth.dispose());
    const refreshes = () => h.calls.renew.map(([, , options]) => options.refresh);
    const signIn = `${ORIGIN}/oidc/oauth2/v2.0/authorize?client_id=app`;
    const first = h.window(APP);
    const second = h.window(APP);
    await h.auth.attach(first, `${APP}/`);
    await h.auth.attach(second, `${APP}/`);
    [...h.timers.values()][0].fn();
    await drain();
    // The same window joins its running renewal; the other window would share it.
    assert.deepEqual(h.request(first, signIn), { cancel: true });
    assert.deepEqual(h.request(second, signIn), { cancel: true });
    await drain();
    assert.deepEqual(refreshes(), [false]);
    waiting.shift()(APP);
    await drain();
    assert.deepEqual(refreshes(), [false, true]);
    let settled = false;
    void h.auth.whenSettled(APP).then(() => {
      settled = true;
    });
    await drain();
    assert.equal(settled, false, "sign-out waits for the forced refresh");
    waiting.shift()(APP);
    await drain();
    assert.equal(settled, true);
    assert.deepEqual(refreshes(), [false, true], "both windows share one forced refresh");
    assert.deepEqual(new Set(h.calls.load.map(({ win }) => win)), new Set([first, second]));
    assert.equal(h.calls.load.length, 2);
    assert.deepEqual(h.calls.errors, []);
  });
  it("refuses to attach a Databricks App without a live credential", async (t) => {
    for (const expiry of [null, NOW - 1]) {
      const h = harness({ appExpiry: () => expiry });
      t.after(() => h.auth.dispose());
      const win = h.window(APP);
      // oxlint-disable-next-line no-await-in-loop -- One case at a time.
      await assert.rejects(h.auth.attach(win, `${APP}/`), /App credential is missing|expired/);
      assert.equal(h.timers.size, 0);
      assert.deepEqual(h.request(win, `${ORIGIN}/oidc/v1/authorize`), { cancel: true });
      // oxlint-disable-next-line no-await-in-loop -- One case at a time.
      await drain();
      assert.equal(h.calls.renew.length, 0, "a detached window is not renewed");
    }
  });
});

describe("transient renewal error classification", () => {
  it("retries only network, timeout, server-side, and IP access list failures", () => {
    // The shapes fetch rejects with for a refused connection and an AbortSignal.timeout.
    const refused = Object.assign(new TypeError("fetch failed"), {
      cause: Object.assign(new Error("connect ECONNREFUSED 127.0.0.1:1"), { code: "ECONNREFUSED" }),
    });
    const timedOut = new DOMException("The operation was aborted due to timeout", "TimeoutError");
    const failure = (message, props) => Object.assign(new Error(message), props);
    for (const [error, transient] of [
      [refused, true],
      [timedOut, true],
      [new TypeError("fetch failed"), true],
      [new Error("net::ERR_NAME_NOT_RESOLVED"), true],
      [failure("Databricks session creation timed out", { errorCode: SESSION_TRANSPORT }), true],
      [failure("Databricks session response aborted", { errorCode: SESSION_TRANSPORT }), true],
      [new Error("Databricks session response aborted"), false],
      [failure("token endpoint 503", { status: 503 }), true],
      [failure("token endpoint 429", { status: 429 }), true],
      [failure("HTTP 403", { status: 403, errorCode: IP_ACL_BLOCKED }), true],
      [failure("no stored Databricks token", { errorCode: "NO_STORED_TOKEN" }), false],
      [failure("token endpoint 400", { status: 400, errorCode: "invalid_grant" }), false],
      [failure("token endpoint 401", { status: 401 }), false],
      [failure("net::ERR_FAILED", { status: 403 }), false],
      [new Error("Databricks session creation redirected to authentication"), false],
      [new Error("fetch failed"), false],
      [failure("Workspace selection cancelled", { name: "AbortError" }), false],
      [new TypeError("Invalid URL"), false],
      ["net::ERR_FAILED", false],
      [null, false],
    ]) {
      assert.equal(isTransientRenewalError(error), transient, String(error?.message ?? error));
    }
  });
});
