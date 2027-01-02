// Databricks App sign-in. A company IdP may refuse an App's SSO inside an embedded
// window, so the shell signs in to the App's workspace in the system browser and
// sends that token as a bearer credential on the App window's own requests.

"use strict";

const {
  runInteractiveLogin,
  getValidStoredToken,
  saveDatabricksAppToken,
  loadTokens,
  isTrustedDatabricksOrigin,
} = require("./databricks-oauth");
const { isTransientRenewalError } = require("./databricks-auth");
const { requestTargetOrigin } = require("./custom_request_headers");
const { DATABRICKS_APPS_HOST_SUFFIX, isDatabricksAppServerUrl } = require("./url");

/** webRequest URL patterns for every Databricks App page, API and socket request. */
const DATABRICKS_APP_REQUEST_URLS = ["https", "wss"].map(
  (scheme) => `${scheme}://*.${DATABRICKS_APPS_HOST_SUFFIX}/*`,
);
const DISCOVERY_TIMEOUT_MS = 8_000;
// Refresh a stored token that expires within this window rather than adopt it.
const MIN_TOKEN_VALIDITY_SECONDS = 120;

/**
 * The workspace that signs users in to a Databricks App: a signed-out request
 * redirects to that workspace's OAuth endpoints.
 *
 * @param {string} appOrigin The App's HTTPS origin.
 * @param {{
 *   signal?: AbortSignal,
 *   fetchFn?: typeof fetch,
 *   isTrustedOrigin?: (origin: string) => boolean,
 * }} [options]
 * @returns {Promise<string>} The workspace origin.
 */
async function discoverAppWorkspace(
  appOrigin,
  { signal, fetchFn = fetch, isTrustedOrigin = isTrustedDatabricksOrigin } = {},
) {
  const timeout = AbortSignal.timeout(DISCOVERY_TIMEOUT_MS);
  const response = await fetchFn(`${appOrigin}/`, {
    redirect: "manual",
    signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
  });
  // Only the redirect's headers matter; release the connection.
  await response.body?.cancel().catch(() => {});
  let target = null;
  try {
    target = new URL(response.headers.get("location"), appOrigin);
  } catch {
    /* No usable redirect. */
  }
  if (
    response.status >= 300 &&
    response.status < 400 &&
    target &&
    isTrustedOrigin(target.origin) &&
    target.pathname.startsWith("/oidc/")
  ) {
    return target.origin;
  }
  throw Object.assign(
    new Error(`Databricks App did not redirect to its workspace sign-in (HTTP ${response.status})`),
    { phase: "workspace discovery", status: response.status },
  );
}

/**
 * Credentials for the Databricks Apps windows connect to, kept in memory for
 * the request hook and persisted by databricks-oauth.js for restore.
 */
function createDatabricksAppSession({
  isAppUrl = isDatabricksAppServerUrl,
  discoverWorkspace = discoverAppWorkspace,
  login = runInteractiveLogin,
  storedToken = getValidStoredToken,
  saveToken = saveDatabricksAppToken,
  loadToken = loadTokens,
  now = Date.now,
} = {}) {
  const credentials = new Map();

  /**
   * Make sure `appOrigin` has a live credential, signing in through the system
   * browser only for an interactive connect without usable stored credentials.
   * Same contract as ensureDatabricksSession in databricks-session.js; `refresh`
   * replaces a stored token the App rejected even if it has not expired.
   *
   * @param {string} appOrigin
   * @param {{
   *   interactive?: boolean,
   *   useStoredCredentials?: boolean,
   *   refresh?: boolean,
   *   signal?: AbortSignal,
   * }} [opts]
   * @returns {Promise<string>} `appOrigin`.
   */
  async function ensure(
    appOrigin,
    { interactive = true, useStoredCredentials = true, refresh = false, signal } = {},
  ) {
    signal?.throwIfAborted();
    if (!isAppUrl(appOrigin)) {
      throw new Error("App sign-in requires an HTTPS Databricks App URL");
    }
    if (!interactive || useStoredCredentials) {
      try {
        const accessToken = await storedToken(appOrigin, {
          minValiditySeconds: MIN_TOKEN_VALIDITY_SECONDS,
          forceRefresh: refresh,
        });
        signal?.throwIfAborted();
        const stored = loadToken(appOrigin);
        const expiresAt = stored?.access_token === accessToken ? stored.expires_at : null;
        if (typeof expiresAt !== "number") throw new Error("stored App token has no expiry");
        credentials.set(appOrigin, {
          accessToken,
          expiresAt: expiresAt * 1000,
          workspaceOrigin: stored.workspace ?? stored.issuer,
        });
        return appOrigin;
      } catch (error) {
        signal?.throwIfAborted();
        if (!interactive || isTransientRenewalError(error)) throw error;
        console.log("[omnigent] databricks app: stored credentials unusable", {
          origin: appOrigin,
        });
      }
    }
    // Silent reconnects reuse stored credentials; a failure before those exist can't resume.
    const notResumable = (error) => {
      if (error && typeof error === "object") error.resumable = false;
      throw error;
    };
    const workspaceOrigin = await discoverWorkspace(appOrigin, { signal }).catch(notResumable);
    signal?.throwIfAborted();
    console.log("[omnigent] databricks app: signing in through workspace", {
      origin: appOrigin,
      workspaceOrigin,
    });
    const { tokens, issuerOrigin } = await login(workspaceOrigin, { signal }).catch(notResumable);
    signal?.throwIfAborted();
    saveToken(appOrigin, tokens, issuerOrigin, workspaceOrigin);
    credentials.set(appOrigin, {
      accessToken: tokens.access_token,
      expiresAt: tokens.expires_at * 1000,
      workspaceOrigin,
    });
    return appOrigin;
  }

  return {
    ensure,
    /** The `Authorization` value for requests to `origin`, or null. */
    authorization(origin) {
      const credential = credentials.get(origin);
      // Without it the App redirects to its workspace's sign-in, where the shell renews.
      return credential && credential.expiresAt > now() ? `Bearer ${credential.accessToken}` : null;
    },
    /** When the in-memory credential for `origin` expires (epoch ms), or null. */
    expiresAt(origin) {
      return credentials.get(origin)?.expiresAt ?? null;
    },
    /** The workspace whose sign-in the App at `origin` redirects to, or null. */
    workspaceOrigin(origin) {
      return credentials.get(origin)?.workspaceOrigin ?? null;
    },
    forget(origin) {
      credentials.delete(origin);
    },
  };
}

function headerValue(headers, name) {
  const entry = Object.entries(headers ?? {}).find(([key]) => key.toLowerCase() === name);
  return entry ? entry[1] : null;
}

/**
 * Adds an App's credential to the connected window's top-level GET loads of that App, as a
 * SameSite=Lax cookie would be sent, and to other requests the App's own page starts.
 *
 * @param {{
 *   authorization: (origin: string) => string | null,
 *   isConnectedWindow: (webContentsId: number | undefined, origin: string) => boolean,
 * }} deps
 * @returns {(details: Electron.OnBeforeSendHeadersListenerDetails) => Record<string, string> | null}
 */
function createDatabricksAppRequestHook({ authorization, isConnectedWindow }) {
  return (details) => {
    const origin = requestTargetOrigin(details.url);
    const credential = origin ? authorization(origin) : null;
    if (!credential || !isConnectedWindow(details.webContentsId, origin)) return null;
    // An integration's OAuth callback is a top-level GET that the provider's page starts.
    if (details.resourceType !== "mainFrame" || details.method !== "GET") {
      if (details.initiatorOrigin !== origin) return null;
      const pageOrigin = headerValue(details.requestHeaders, "origin");
      if (pageOrigin !== null && pageOrigin !== origin) return null;
    }
    const kept = Object.entries(details.requestHeaders ?? {}).filter(
      ([name]) => name.toLowerCase() !== "authorization",
    );
    return Object.fromEntries([...kept, ["Authorization", credential]]);
  };
}

module.exports = {
  DATABRICKS_APP_REQUEST_URLS,
  discoverAppWorkspace,
  createDatabricksAppSession,
  createDatabricksAppRequestHook,
};
