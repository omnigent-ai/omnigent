// Sign in to a Databricks App with its workspace's OAuth tokens.
//
// An App sends signed-out requests through its workspace's SSO, which a company
// IdP may refuse inside an embedded window. The shell instead signs in to that
// workspace in the system browser (databricks-oauth.js) and sends the access
// token as a bearer credential on the App window's own requests.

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
const { isDatabricksAppServerUrl } = require("./url");

/** webRequest URL patterns for every Databricks App page, API and socket request. */
const DATABRICKS_APP_REQUEST_URLS = [
  "https://*.databricksapps.com/*",
  "wss://*.databricksapps.com/*",
];
const DISCOVERY_TIMEOUT_MS = 8_000;
// Refresh a stored token renewal could not replace before it expires.
const MIN_TOKEN_VALIDITY_SECONDS = 120;

/**
 * The workspace that signs users in to a Databricks App: a signed-out request
 * redirects to that workspace's OAuth endpoints.
 *
 * @param {string} appOrigin The App's HTTPS origin.
 * @param {{ signal?: AbortSignal, fetchFn?: typeof fetch }} [options]
 * @returns {Promise<string>} The workspace origin.
 */
async function discoverAppWorkspace(appOrigin, { signal, fetchFn = fetch } = {}) {
  const timeout = AbortSignal.timeout(DISCOVERY_TIMEOUT_MS);
  const response = await fetchFn(`${appOrigin}/`, {
    redirect: "manual",
    signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
  });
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
    isTrustedDatabricksOrigin(target.origin) &&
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
   * Same contract as ensureDatabricksSession in databricks-session.js.
   *
   * @param {string} appOrigin
   * @param {{ interactive?: boolean, useStoredCredentials?: boolean, signal?: AbortSignal }} [opts]
   * @returns {Promise<string>} `appOrigin`.
   */
  async function ensure(
    appOrigin,
    { interactive = true, useStoredCredentials = true, signal } = {},
  ) {
    signal?.throwIfAborted();
    if (!isDatabricksAppServerUrl(appOrigin)) {
      throw new Error("App sign-in requires an HTTPS Databricks App URL");
    }
    if (!interactive || useStoredCredentials) {
      try {
        const accessToken = await storedToken(appOrigin, {
          minValiditySeconds: MIN_TOKEN_VALIDITY_SECONDS,
        });
        signal?.throwIfAborted();
        const stored = loadToken(appOrigin);
        const expiresAt = stored?.access_token === accessToken ? stored.expires_at : null;
        if (typeof expiresAt !== "number") throw new Error("stored App token has no expiry");
        credentials.set(appOrigin, { accessToken, expiresAt: expiresAt * 1000 });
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
    saveToken(appOrigin, tokens, issuerOrigin);
    credentials.set(appOrigin, {
      accessToken: tokens.access_token,
      expiresAt: tokens.expires_at * 1000,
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
 * Request hook adding an App's bearer credential to requests a window connected
 * to that App makes to it. Requests another site starts, including from a frame
 * inside the App's page, never carry it.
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
    const credential = origin && isDatabricksAppServerUrl(origin) ? authorization(origin) : null;
    if (!credential || !isConnectedWindow(details.webContentsId, origin)) return null;
    if (details.initiatorOrigin !== undefined && details.initiatorOrigin !== origin) return null;
    const pageOrigin = headerValue(details.requestHeaders, "origin");
    if (pageOrigin !== null && pageOrigin !== origin) return null;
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
