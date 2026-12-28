// Databricks browser-auth lifecycle. Embedded SSO never participates in this mode.
"use strict";

const { isDatabricksAppServerUrl, isDatabricksOAuthServerUrl } = require("./url");

const DATABRICKS_BROWSER_AUTH_KEY = "DatabricksBrowserAuthEnabled";

function readDatabricksAuthMode({
  platform = process.platform,
  registerDefaults,
  getUserDefault,
} = {}) {
  if (platform !== "darwin" || !registerDefaults || !getUserDefault) return "browser";
  try {
    // NSUserDefaults otherwise returns false for both missing and explicitly false keys.
    registerDefaults({ [DATABRICKS_BROWSER_AUTH_KEY]: true });
    return getUserDefault(DATABRICKS_BROWSER_AUTH_KEY, "boolean") === false
      ? "embedded"
      : "browser";
  } catch {
    return "browser";
  }
}

function usesDatabricksBrowserAuth(url, mode, isAppUrl = isDatabricksAppServerUrl) {
  return mode === "browser" && (isDatabricksOAuthServerUrl(url) || isAppUrl(url));
}

function isDatabricksLoginUrl(rawUrl, origin, appWorkspace = null) {
  try {
    const url = new URL(rawUrl);
    const p = url.pathname.toLowerCase();
    // A Databricks App sends a signed-out request to its own workspace's OAuth endpoints.
    if (url.origin !== origin) return url.origin === appWorkspace && p.startsWith("/oidc/");
    return (
      p === "/login" ||
      p.startsWith("/login/") ||
      p === "/login.html" ||
      p.startsWith("/oidc/") ||
      p.startsWith("/.auth/")
    );
  } catch {
    return false;
  }
}

function cookieMatchesOrigin(cookie, origin) {
  const host = new URL(origin).hostname;
  const domain = (cookie.domain ?? "").replace(/^\./, "");
  return (
    cookie.name === "DBAUTH" &&
    (host === domain || (!cookie.hostOnly && host.endsWith(`.${domain}`)))
  );
}

// The workspace rejected a freshly minted session: the stored credentials need a browser sign-in.
const SESSION_REJECTED = "SESSION_REJECTED";
// The workspace IP access list refused a request (e.g. off the VPN): retried.
const IP_ACL_BLOCKED = "IP_ACL_BLOCKED";
const sessionRejected = (message) =>
  Object.assign(new Error(message), { errorCode: SESSION_REJECTED });
// Session-create timed out or its response was cut off (databricks-session.js).
const SESSION_TRANSPORT = "SESSION_TRANSPORT";

/** Whether an HTTP error response is the workspace IP access list refusing this network. */
function isIpAclRefusal(status, body) {
  return status === 403 && /is blocked by Databricks IP ACL/.test(body);
}

/** Whether a renewal failure is worth retrying: no response, HTTP 5xx/429, or an IP ACL block. */
function isTransientRenewalError(error) {
  if (!error || typeof error !== "object") return false;
  if (error.errorCode === IP_ACL_BLOCKED || error.errorCode === SESSION_TRANSPORT) return true;
  const { status } = error;
  if (status != null) return status === 429 || (status >= 500 && status <= 599);
  const message = typeof error.message === "string" ? error.message : "";
  return (
    error.name === "TimeoutError" ||
    (error.name === "TypeError" && (message === "fetch failed" || message === "terminated")) ||
    message.startsWith("net::ERR_")
  );
}

/** One session owns the request guard; each window owns its renewal lifecycle. */
function createDatabricksAuth({
  session,
  ensureSession,
  getWindow,
  getOrigin,
  onAuthRequired,
  isSetupUrl = () => false,
  isAppOrigin = isDatabricksAppServerUrl,
  getAppCredentialExpiry = () => null,
  getAppWorkspace = () => null,
  now = Date.now,
  setTimeoutFn = setTimeout,
  clearTimeoutFn = clearTimeout,
}) {
  const connections = new Map();
  const renewals = new Map();
  const rejectedWindows = new Map();

  function current(ctx) {
    return (
      connections.get(ctx.win) === ctx &&
      !ctx.win.isDestroyed() &&
      getOrigin(ctx.win) === ctx.origin
    );
  }

  function detach(win) {
    const ctx = connections.get(win);
    if (!ctx) return;
    connections.delete(win);
    clearTimeoutFn(ctx.timer);
    ctx.webContents.removeListener("did-navigate", ctx.onNavigate);
    ctx.webContents.removeListener("did-navigate-in-page", ctx.onNavigateInPage);
  }

  function rejectConnection(win) {
    detach(win);
    if (win.isDestroyed() || rejectedWindows.has(win)) return;
    const webContents = win.webContents;
    const guard = (event, url) => {
      if (!isSetupUrl(url)) event.preventDefault();
    };
    rejectedWindows.set(win, { webContents, guard });
    // Stop renderer redirects before they can interrupt the selector's pending load.
    webContents.on("will-navigate", guard);
    webContents.on("will-redirect", guard);
  }

  function reset(win) {
    detach(win);
    const rejected = rejectedWindows.get(win);
    if (rejected) {
      rejected.webContents.removeListener("will-navigate", rejected.guard);
      rejected.webContents.removeListener("will-redirect", rejected.guard);
      rejectedWindows.delete(win);
    }
  }

  function fail(ctx, error) {
    if (!current(ctx)) return;
    rejectConnection(ctx.win);
    onAuthRequired(ctx.win, ctx.serverUrl, error, { returnUrl: ctx.returnUrl });
  }

  async function schedule(ctx) {
    const generation = ++ctx.scheduleGeneration;
    clearTimeoutFn(ctx.timer);
    let expiries;
    if (isAppOrigin(ctx.origin)) {
      const expiresAt = getAppCredentialExpiry(ctx.origin);
      if (typeof expiresAt !== "number") throw new Error("Databricks App credential is missing");
      expiries = [expiresAt];
    } else {
      const cookies = await session.cookies.get({ url: ctx.serverUrl, name: "DBAUTH" });
      if (!current(ctx) || generation !== ctx.scheduleGeneration) return;
      if (!cookies.length) throw new Error("Databricks session cookie is missing");
      expiries = cookies.map((c) => c.expirationDate * 1000).filter(Number.isFinite);
      // Session cookies have no local expiry timestamp; removal and auth rejection still recover.
      if (!expiries.length) return;
    }
    const remaining = Math.min(...expiries) - now();
    if (remaining <= 0) throw new Error("Databricks session credential is expired");
    const delay = Math.max(
      1000,
      Math.min(2_147_483_647, remaining - Math.min(60_000, remaining / 5)),
    );
    ctx.timer = setTimeoutFn(() => {
      void renew(ctx, { reason: "cookie expiry" });
    }, delay);
    ctx.timer?.unref?.();
  }

  function renew(
    ctx,
    { reload = false, refresh = false, reason = "cookie renewal", superseded = () => false } = {},
  ) {
    if (!current(ctx)) return Promise.resolve();
    if (reload) ctx.reloadVersion = ctx.navigationVersion;
    if (ctx.pending) {
      ctx.supersededChecks.push(superseded);
      return ctx.pending;
    }
    ctx.supersededChecks = [superseded];
    clearTimeoutFn(ctx.timer);
    console.log("[omnigent] databricks auth: silent renewal", {
      origin: ctx.origin,
      reason,
      shared: renewals.has(ctx.origin),
      reload,
    });
    const pending =
      renewals.get(ctx.origin) ??
      Promise.resolve().then(() =>
        ensureSession(session, ctx.origin, { interactive: false, refresh }),
      );
    renewals.set(ctx.origin, pending);
    ctx.pending = pending
      .then(async () => {
        if (!current(ctx)) return;
        await schedule(ctx);
        if (!current(ctx)) return;
        if (ctx.reloadVersion !== ctx.navigationVersion) return;
        // The cookie is renewed and verified by here, so how the reload itself
        // lands is not a credential signal. A newer navigation supersedes this
        // one with ERR_ABORTED, and a genuine load failure is the window's
        // did-fail-load fallback to report — neither means sign-in is required.
        try {
          await ctx.win.loadURL(ctx.returnUrl);
        } catch (error) {
          console.warn("[omnigent] databricks auth: recovery reload did not land", {
            origin: ctx.origin,
            code: error.code,
          });
        }
      })
      .catch(async (error) => {
        const replaced = () => ctx.supersededChecks.every((check) => check());
        if (replaced() && current(ctx)) {
          // Newer page loads replaced every waiting check: retry on the usual schedule instead.
          console.warn("[omnigent] databricks auth: renewal failed after a newer page load", {
            origin: ctx.origin,
            code: error?.errorCode,
          });
          // A joining caller still needs the original renewal failure's retry semantics.
          await schedule(ctx).catch(() => undefined);
        }
        if (!replaced()) fail(ctx, error);
      })
      .finally(() => {
        if (renewals.get(ctx.origin) === pending) renewals.delete(ctx.origin);
        ctx.pending = null;
        ctx.reloadVersion = null;
      });
    return ctx.pending;
  }

  /**
   * Renew `win`'s session without reloading. Resolves whether the window is still
   * connected afterwards, or returns null when the window has no live connection.
   * A failed renewal goes to `onAuthRequired` unless `superseded()`, and that of every
   * other caller sharing the renewal, reports that a newer page replaced theirs.
   */
  function checkSession(win, reason, superseded) {
    const ctx = connections.get(win);
    if (!ctx || !current(ctx)) return null;
    return renew(ctx, { reason, superseded }).then(() => current(ctx));
  }

  function recover(win) {
    const ctx = connections.get(win);
    if (!ctx || !current(ctx)) return;
    if (!ctx.pending && now() - ctx.lastRejectedAt < 15_000) {
      fail(
        ctx,
        sessionRejected("Databricks rejected the renewed session; sign in again in your browser"),
      );
      return;
    }
    ctx.lastRejectedAt = now();
    // The server refused the current credential, so a cached token that looks valid isn't.
    void renew(ctx, { reload: true, refresh: true, reason: "blocked workspace login" });
  }

  async function attach(win, serverUrl, loadUrl = serverUrl) {
    const origin = new URL(serverUrl).origin;
    if (!usesDatabricksBrowserAuth(origin, "browser", isAppOrigin) || getOrigin(win) !== origin) {
      throw new Error("Browser session renewal requires a pinned Databricks workspace");
    }
    reset(win);
    const ctx = {
      win,
      webContents: win.webContents,
      origin,
      serverUrl,
      returnUrl: loadUrl,
      timer: null,
      pending: null,
      supersededChecks: [],
      scheduleGeneration: 0,
      navigationVersion: 0,
      reloadVersion: null,
      lastRejectedAt: -Infinity,
    };
    const remember = (url) => {
      if (!current(ctx)) return;
      try {
        if (new URL(url).origin !== origin) return;
        if (isDatabricksLoginUrl(url, origin)) {
          fail(
            ctx,
            sessionRejected("Workspace authentication is required; sign in again in your browser"),
          );
          return;
        }
      } catch {
        return;
      }
      ctx.returnUrl = url;
      ctx.navigationVersion++;
    };
    ctx.onNavigate = (_event, url) => remember(url);
    ctx.onNavigateInPage = (_event, url, isMainFrame) => {
      if (isMainFrame) remember(url);
    };
    connections.set(win, ctx);
    win.webContents.on("did-navigate", ctx.onNavigate);
    win.webContents.on("did-navigate-in-page", ctx.onNavigateInPage);
    try {
      await schedule(ctx);
    } catch (error) {
      if (connections.get(win) === ctx) detach(win);
      throw error;
    }
  }

  const onCookieChanged = (_event, cookie, cause, removed) => {
    for (const ctx of connections.values()) {
      if (!current(ctx) || ctx.pending || !cookieMatchesOrigin(cookie, ctx.origin)) continue;
      // Chromium removes the old cookie before inserting its replacement.
      if (removed && (cause === "overwrite" || cause === "expired-overwrite")) continue;
      if (removed) void renew(ctx, { reason: `cookie removed (${cause})` });
      else void schedule(ctx).catch((error) => fail(ctx, error));
    }
  };
  session.cookies.on("changed", onCookieChanged);

  session.webRequest.onBeforeRequest((details, callback) => {
    const win = getWindow(details.webContentsId);
    // Unpinning revokes IPC trust, not this boundary: late redirects must not replace setup.
    if (win && rejectedWindows.has(win)) {
      const document = details.resourceType === "mainFrame" || details.resourceType === "subFrame";
      callback(document && !isSetupUrl(details.url) ? { cancel: true } : {});
      return;
    }
    const origin = win && getOrigin(win);
    if (!origin) {
      callback({});
      return;
    }
    const login = isDatabricksLoginUrl(details.url, origin, getAppWorkspace(origin));
    let foreignDocument = false;
    try {
      foreignDocument =
        details.resourceType === "mainFrame" && new URL(details.url).origin !== origin;
    } catch {
      /* Invalid requests fail in Chromium. */
    }
    if (!login && !foreignDocument) {
      callback({});
      return;
    }
    callback({ cancel: true });
    if (login) recover(win);
    else {
      const ctx = connections.get(win);
      if (ctx)
        fail(
          ctx,
          new Error(
            "Workspace navigation left the authenticated origin; reconnect in your browser",
          ),
        );
    }
  });

  return {
    attach,
    detach,
    rejectConnection,
    reset,
    checkSession,
    recover,
    /** Resolves once any renewal already running for `origin` has finished. */
    async whenSettled(origin) {
      await renewals.get(origin)?.catch(() => {});
    },
    dispose() {
      for (const win of connections.keys()) detach(win);
      for (const win of rejectedWindows.keys()) reset(win);
      session.cookies.removeListener("changed", onCookieChanged);
      session.webRequest.onBeforeRequest(null);
    },
  };
}

module.exports = {
  DATABRICKS_BROWSER_AUTH_KEY,
  readDatabricksAuthMode,
  usesDatabricksBrowserAuth,
  isDatabricksLoginUrl,
  cookieMatchesOrigin,
  isIpAclRefusal,
  isTransientRenewalError,
  SESSION_REJECTED,
  IP_ACL_BLOCKED,
  SESSION_TRANSPORT,
  createDatabricksAuth,
};
