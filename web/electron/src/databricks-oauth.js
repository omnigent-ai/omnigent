// Databricks OAuth (PKCE + loopback) for the desktop shell.
//
// Runs the RFC 8252 native-app authorization-code flow against a Databricks
// workspace's OIDC endpoints in the user's SYSTEM browser (never an embedded
// webview), and holds the resulting access/refresh tokens. databricks-session.js
// exchanges the access token for a DBAUTH web-session cookie. This lets the shell
// stop driving Databricks login inside its own BrowserWindow, which SSO providers
// and Databricks itself are locking down.
//
// The OAuth client is a public, first-party Databricks app (client_id "omnigent",
// PKCE, no secret) registered as a published connector. Optional env:
//   OMNIGENT_DATABRICKS_OAUTH_CLIENT_ID      (default "omnigent"; override for a custom test app)
//   OMNIGENT_DATABRICKS_OAUTH_CLIENT_SECRET  (only for a CONFIDENTIAL test app; unset for the public
//                                        "omnigent" client, which authenticates with PKCE alone)
//   OMNIGENT_DATABRICKS_OAUTH_SCOPES    (default "all-apis offline_access")
//   OMNIGENT_DATABRICKS_OAUTH_FORCE_REFRESH=1  (testing: treat the stored access token as always
//                                        expired, so the refresh path runs on every connect/reload)
//
// The authorize request goes directly to the entered origin's /oidc/v1/authorize.
// A workspace host yields a workspace-scoped token; an account/SPOG host yields an
// account-scoped token, and the workspace is then chosen from the account
// workspaces API (see databricks-session.js). Account-first entry via the SISU
// login host (target=ACCOUNT, for generic multi-account login) is a follow-up.

"use strict";

const { diagnostics } = require("./diagnostics");

const crypto = require("node:crypto");
const { shell } = require("electron");
const { base64url, makePkce, runLoopbackAuthorization } = require("./loopback-oauth");
const { createTokenStore } = require("./token_store");
const { isIpAclRefusal, IP_ACL_BLOCKED } = require("./databricks-auth");

// The loopback redirect every published client registers. Not configurable: the
// port is ephemeral per RFC 8252 (Databricks ignores it), and pinning a host,
// port, or path could only diverge from the registration or squat a fixed port.
const REDIRECT_BASE = "http://localhost";
const DEFAULT_SCOPES = "all-apis offline_access";
// Public first-party OAuth client (PKCE, no secret), registered as a published
// connector. Overridable via env so a custom app integration can be used for
// testing before the published "omnigent" connector exists.
const OAUTH_CLIENT_ID = (process.env.OMNIGENT_DATABRICKS_OAUTH_CLIENT_ID || "omnigent").trim();
// The shipped "omnigent" client is public (PKCE, no secret). A confidential
// custom app used for testing needs its secret sent on token/refresh; unset for
// a public client, so this is omitted and PKCE alone authenticates.
const OAUTH_CLIENT_SECRET = (process.env.OMNIGENT_DATABRICKS_OAUTH_CLIENT_SECRET || "").trim();
// Bound on how long we wait for the human to finish logging in in the browser.
const AUTH_TIMEOUT_MS = 300_000;
// Per-request network timeout for the token endpoint (and other back-channel
// calls) so a stalled socket can't hang the awaited connect flow.
const NETWORK_TIMEOUT_MS = 20_000;
// Treat the access token as expired this long before its real expiry, so a
// re-mint never races the clock (and a slightly-early refresh is harmless).
const EXPIRY_SKEW_SECONDS = 300;

// Hostname suffixes that mark a trusted Databricks origin. The leading dot stops
// look-alikes (evil-databricks.com, databricks.com.attacker.net) from matching.
// Covers workspace hosts (…cloud.databricks.com, …gcp.databricks.com) and account
// hosts (accounts.…databricks.com) since all end in one of these.
const TRUSTED_HOST_SUFFIXES = [".databricks.com", ".azuredatabricks.net"];

/** Read the optional OAuth config from the environment. */
function config() {
  return {
    scopes: (process.env.OMNIGENT_DATABRICKS_OAUTH_SCOPES ?? DEFAULT_SCOPES).trim(),
  };
}

/**
 * True when `url` is an https URL on a trusted Databricks host. The OAuth issuer
 * (`iss`) is validated with this before we POST the code+verifier to it or adopt
 * it as the workspace origin, so a spoofed redirect can't steer token traffic to
 * an attacker host.
 */
function isTrustedDatabricksOrigin(url) {
  try {
    const { protocol, hostname } = new URL(url);
    return protocol === "https:" && TRUSTED_HOST_SUFFIXES.some((s) => hostname.endsWith(s));
  } catch {
    return false;
  }
}

// ── Token store (~/.omnigent, encrypted at rest via safeStorage) ─────────────

const tokenStore = createTokenStore({
  fileName: "databricks_oauth_tokens.json",
  label: "Databricks tokens",
});
const saveTokens = tokenStore.save;
const loadTokens = tokenStore.load;
const deleteStoredToken = tokenStore.remove;

/** Mark only the cached access token expired, preserving its refresh grant. */
function expireStoredAccessToken(origin) {
  const entry = loadTokens(origin);
  if (!entry || typeof entry.access_token !== "string") return false;
  saveTokens(origin, { ...entry, expires_at: 0 });
  return true;
}

/** Remove the cached refresh credential without revoking the server-side grant. */
function removeStoredRefreshToken(origin) {
  const entry = loadTokens(origin);
  if (!entry || typeof entry.refresh_token !== "string" || !entry.refresh_token) return false;
  saveTokens(origin, { ...entry, refresh_token: undefined });
  return true;
}

/**
 * Persist a token keyed by the WORKSPACE origin it is used against. For an
 * account-first (SPOG) login the token is account-scoped; ``account`` records
 * the account origin+id so a later silent refresh hits the account token
 * endpoint. Keying by the workspace origin (not the issuer) is what lets the
 * session-expiry path — which only knows the workspace — find and refresh it.
 *
 * @param {string} workspaceOrigin
 * @param {{ access_token: string, refresh_token?: string, expires_at: number }} tokens
 * @param {{ origin: string, id: string } | null} account
 */
function saveWorkspaceToken(workspaceOrigin, tokens, account) {
  saveTokens(workspaceOrigin, {
    access_token: tokens.access_token,
    refresh_token: tokens.refresh_token,
    expires_at: tokens.expires_at,
    account: account ?? undefined,
  });
}

/**
 * Persist a workspace token keyed by the Databricks App origin it signs in to,
 * so signing out of the App leaves the workspace's own credentials alone.
 *
 * @param {string} appOrigin
 * @param {{ access_token: string, refresh_token?: string, expires_at: number }} tokens
 * @param {string} issuerOrigin The origin that issued the tokens and refreshes them.
 * @param {string} workspaceOrigin The workspace whose sign-in the App redirects to.
 */
function saveDatabricksAppToken(appOrigin, tokens, issuerOrigin, workspaceOrigin) {
  for (const origin of [issuerOrigin, workspaceOrigin]) {
    if (!isTrustedDatabricksOrigin(origin)) {
      throw new Error(`refusing to store a token for an untrusted origin: ${origin}`);
    }
  }
  saveTokens(appOrigin, {
    access_token: tokens.access_token,
    refresh_token: tokens.refresh_token,
    expires_at: tokens.expires_at,
    issuer: issuerOrigin,
    workspace: workspaceOrigin,
  });
}

// ── OAuth token endpoint ─────────────────────────────────────────────────────

async function postToken(tokenUrl, body, { signal } = {}) {
  signal?.throwIfAborted();
  const endpoint = new URL(tokenUrl);
  console.log("[omnigent] databricks oauth: token request", {
    origin: endpoint.origin,
    path: endpoint.pathname,
    grantType: body.get("grant_type"),
    clientId: OAUTH_CLIENT_ID,
    hasClientSecret: Boolean(OAUTH_CLIENT_SECRET),
  });
  const resp = await fetch(tokenUrl, {
    method: "POST",
    headers: {
      "Content-Type": "application/x-www-form-urlencoded",
      Accept: "application/json",
    },
    body: body.toString(),
    // A token endpoint answers with JSON, so never forward this request's grant,
    // verifier, or client secret to a redirect target. A 3xx fails below instead.
    redirect: "manual",
    signal: signal
      ? AbortSignal.any([signal, AbortSignal.timeout(NETWORK_TIMEOUT_MS)])
      : AbortSignal.timeout(NETWORK_TIMEOUT_MS),
  });
  const text = await resp.text();
  signal?.throwIfAborted();
  let json;
  try {
    json = JSON.parse(text);
  } catch {
    /* Never include an unstructured token response in diagnostics. */
  }
  const code = json?.error_code ?? json?.error;
  let errorCode =
    typeof code === "string" && /^[a-zA-Z][a-zA-Z0-9_]{0,63}$/.test(code) ? code : undefined;
  if (isIpAclRefusal(resp.status, text)) errorCode = IP_ACL_BLOCKED;
  const id = resp.headers?.get("x-databricks-request-id") ?? resp.headers?.get("x-request-id");
  const requestId = typeof id === "string" && /^[a-zA-Z0-9._:-]{1,128}$/.test(id) ? id : undefined;
  diagnostics.record("databricks_token", {
    origin: endpoint.origin,
    phase: body.get("grant_type"),
    status: resp.status,
    code: errorCode,
    requestId,
    outcome: resp.ok ? "accepted" : "rejected",
  });
  console.log("[omnigent] databricks oauth: token response", {
    origin: endpoint.origin,
    status: resp.status,
    errorCode,
    requestId,
  });
  if (!resp.ok) {
    const err = new Error(`token endpoint ${resp.status}${errorCode ? `: ${errorCode}` : ""}`);
    err.phase = "token exchange";
    err.status = resp.status;
    err.errorCode = errorCode;
    err.requestId = requestId;
    throw err;
  }
  if (!json || typeof json !== "object")
    throw new Error("token endpoint returned a non-JSON response");
  const accessToken = json.access_token;
  if (typeof accessToken !== "string" || accessToken === "") {
    throw new Error("token endpoint returned no access_token");
  }
  const expiresIn = typeof json.expires_in === "number" ? json.expires_in : 3600;
  return {
    access_token: accessToken,
    refresh_token: typeof json.refresh_token === "string" ? json.refresh_token : undefined,
    expires_at: Math.floor(Date.now() / 1000) + Math.max(0, expiresIn - EXPIRY_SKEW_SECONDS),
  };
}

// The code exchange targets the issuer that produced the code; caller persists.
async function exchangeCode(issuerOrigin, code, verifier, redirectUri, signal) {
  const body = new URLSearchParams({
    grant_type: "authorization_code",
    code,
    redirect_uri: redirectUri,
    client_id: OAUTH_CLIENT_ID,
    code_verifier: verifier,
  });
  if (OAUTH_CLIENT_SECRET) body.set("client_secret", OAUTH_CLIENT_SECRET);
  return postToken(`${issuerOrigin}/oidc/v1/token`, body, { signal });
}

/**
 * Token endpoint for a refresh. A workspace-scoped token refreshes at the
 * workspace's own endpoint; an account-scoped (SPOG) token must refresh at the
 * account endpoint WITH the account id in the path — the accounts host serves
 * every account, and a refresh carries no code for the server to resolve it
 * from (mirrors genie-one-desktop's account OIDC discovery).
 */
function refreshEndpoint(workspaceOrigin, { account, issuer }) {
  if (account) return `${account.origin}/oidc/accounts/${account.id}/v1/token`;
  if (issuer === undefined) return `${workspaceOrigin}/oidc/v1/token`;
  if (!isTrustedDatabricksOrigin(issuer)) {
    throw new Error(`refusing to refresh at an untrusted issuer: ${issuer}`);
  }
  return `${new URL(issuer).origin}/oidc/v1/token`;
}

// One in-flight refresh per store key. Single-use (rotating) refresh tokens
// can't be spent twice: without this, concurrent windows on one origin would
// each POST the same token, and all but one would get invalid_grant — revoking
// the whole grant. Sharing one promise also makes the persist single-writer.
const inflightRefresh = new Map();

async function doRefresh(workspaceOrigin, entry) {
  const endpoint = refreshEndpoint(workspaceOrigin, entry);
  const body = new URLSearchParams({
    grant_type: "refresh_token",
    refresh_token: entry.refresh_token,
    client_id: OAUTH_CLIENT_ID,
  });
  if (OAUTH_CLIENT_SECRET) body.set("client_secret", OAUTH_CLIENT_SECRET);
  console.log(
    `[omnigent] databricks oauth: refreshing token for ${workspaceOrigin} at ${endpoint}`,
  );
  let minted;
  try {
    minted = await postToken(endpoint, body);
  } catch (e) {
    // A dead/consumed grant (reuse detection, or past max lifetime) — clear it so
    // we fall to a fresh login instead of looping on a token the server rejects.
    if (e.status === 400 || e.status === 401) {
      deleteStoredToken(workspaceOrigin);
      console.warn(
        `[omnigent] databricks oauth: grant dead (HTTP ${e.status}) for ${workspaceOrigin}; ` +
          "cleared stored token, will require a fresh login",
      );
    }
    throw e;
  }
  const rotated = typeof minted.refresh_token === "string" && minted.refresh_token !== "";
  const next = {
    access_token: minted.access_token,
    // Rotating servers return a fresh refresh_token (the old one is now spent);
    // non-rotating servers omit it, so keep the working one.
    refresh_token: minted.refresh_token ?? entry.refresh_token,
    expires_at: minted.expires_at,
    account: entry.account,
    issuer: entry.issuer,
    workspace: entry.workspace,
  };
  saveTokens(workspaceOrigin, next);
  console.log(
    `[omnigent] databricks oauth: refreshed ${workspaceOrigin} ` +
      `(refresh_token rotated=${rotated}, valid ~${Math.max(0, next.expires_at - Math.floor(Date.now() / 1000))}s)`,
  );
  return next;
}

function refreshStoredToken(workspaceOrigin, entry) {
  const key = tokenStore.key(workspaceOrigin);
  const existing = inflightRefresh.get(key);
  if (existing) return existing;
  const p = doRefresh(workspaceOrigin, entry).finally(() => inflightRefresh.delete(key));
  inflightRefresh.set(key, p);
  return p;
}

/**
 * A valid access token for a workspace origin from the store alone — no browser.
 * Returns the stored token if still valid, else refreshes (rotating the refresh
 * token when the server does). Throws if there is nothing stored, or the refresh
 * fails — the caller decides whether to fall back to an interactive login.
 *
 * @param {string} workspaceOrigin
 * @param {{ minValiditySeconds?: number, forceRefresh?: boolean }} [options]
 *   Refresh a token that expires sooner, or one the server already rejected.
 * @returns {Promise<string>} A bearer access token.
 */
async function getValidStoredToken(
  workspaceOrigin,
  { minValiditySeconds = 0, forceRefresh: rejected = false } = {},
) {
  const entry = loadTokens(workspaceOrigin);
  if (!entry || typeof entry.access_token !== "string") {
    throw Object.assign(new Error(`no stored Databricks token for ${workspaceOrigin}`), {
      errorCode: "NO_STORED_TOKEN",
    });
  }
  const now = Math.floor(Date.now() / 1000);
  // Testing lever: OMNIGENT_DATABRICKS_OAUTH_FORCE_REFRESH=1 treats the stored
  // access token as always expired, so the refresh path runs on every connect
  // and every session-expiry reload — no waiting for real expiry to exercise it.
  const forceRefresh = rejected || process.env.OMNIGENT_DATABRICKS_OAUTH_FORCE_REFRESH === "1";
  if (
    !forceRefresh &&
    typeof entry.expires_at === "number" &&
    entry.expires_at > now + minValiditySeconds
  ) {
    console.log(
      `[omnigent] databricks oauth: using cached token for ${workspaceOrigin} ` +
        `(valid ~${entry.expires_at - now}s)`,
    );
    return entry.access_token;
  }
  if (typeof entry.refresh_token === "string" && entry.refresh_token) {
    console.log(
      `[omnigent] databricks oauth: ${forceRefresh ? "FORCE_REFRESH" : "token expired"} for ` +
        `${workspaceOrigin} → refreshing`,
    );
    return (await refreshStoredToken(workspaceOrigin, entry)).access_token;
  }
  throw Object.assign(
    new Error(
      `stored Databricks token for ${workspaceOrigin} needs refreshing but has no refresh token`,
    ),
    { errorCode: "NO_REFRESH_TOKEN" },
  );
}

// ── Interactive browser login (loopback redirect) ───────────────────────────

// Fail fast on unavailable clients before opening the browser; the shell shows a retry.
const PREFLIGHT_TIMEOUT_MS = 8_000;

/**
 * Whether the OAuth client is accepted at ``origin``'s authorize endpoint.
 *
 * Probed server-side (no cookies), so a REGISTERED client always answers with a
 * 3xx redirect to a login/SSO challenge, while an unavailable/unregistered
 * client answers 4xx (or a non-redirect error). Node's fetch in the main process
 * can read that status directly (unlike a renderer's opaque redirects).
 *
 * An unavailable connector or a transient probe failure is a connection error,
 * not permission to switch authentication mechanisms.
 *
 * @param {string} origin
 * @param {{ signal?: AbortSignal }} [options]
 * @returns {Promise<boolean>}
 */
async function probeOAuthClientAvailable(origin, { signal } = {}) {
  signal?.throwIfAborted();
  const { scopes } = config();
  const query = new URLSearchParams({
    response_type: "code",
    client_id: OAUTH_CLIENT_ID,
    redirect_uri: REDIRECT_BASE,
    scope: scopes,
    state: "preflight",
    code_challenge: base64url(crypto.createHash("sha256").update("preflight").digest()),
    code_challenge_method: "S256",
  }).toString();
  try {
    const resp = await fetch(`${origin}/oidc/v1/authorize?${query}`, {
      method: "GET",
      redirect: "manual",
      signal: signal
        ? AbortSignal.any([signal, AbortSignal.timeout(PREFLIGHT_TIMEOUT_MS)])
        : AbortSignal.timeout(PREFLIGHT_TIMEOUT_MS),
    });
    // A redirect (Node reports 3xx here; some stacks surface a manual redirect
    // as an opaqueredirect with status 0) is the login challenge → client OK.
    const ok = (resp.status >= 300 && resp.status < 400) || resp.type === "opaqueredirect";
    console.log("[omnigent] databricks oauth: authorize preflight", {
      origin,
      clientId: OAUTH_CLIENT_ID,
      status: resp.status,
      accepted: ok,
    });
    if (!ok) {
      console.warn(
        `[omnigent] databricks oauth: authorize preflight for client ${OAUTH_CLIENT_ID} ` +
          `returned HTTP ${resp.status} (not a login challenge) — treating client as unavailable`,
      );
    }
    return ok;
  } catch (e) {
    signal?.throwIfAborted();
    console.warn(`[omnigent] databricks oauth: authorize preflight failed: ${e.message}`);
    return false;
  }
}

async function runInteractiveLogin(origin, { signal } = {}) {
  signal?.throwIfAborted();
  const { scopes } = config();
  console.log("[omnigent] databricks oauth: interactive login", {
    origin,
    clientId: OAUTH_CLIENT_ID,
    scopes,
    hasClientSecret: Boolean(OAUTH_CLIENT_SECRET),
  });
  // Fail before opening a browser that cannot complete this client's login.
  if (!(await probeOAuthClientAvailable(origin, { signal }))) {
    signal?.throwIfAborted();
    throw new Error(`OAuth client ${OAUTH_CLIENT_ID} not available at ${origin}`);
  }
  signal?.throwIfAborted();
  const { verifier, challenge } = makePkce();
  const base = new URL(REDIRECT_BASE);
  const { params, redirectUri } = await runLoopbackAuthorization({
    hostname: base.hostname,
    callbackPath: base.pathname,
    // Databricks matches the registration ignoring the ephemeral port.
    redirectUri: (port) => `${base.protocol}//${base.hostname}:${port}`,
    authorizeUrl: (uri, state) => {
      const authQuery = new URLSearchParams({
        response_type: "code",
        client_id: OAUTH_CLIENT_ID,
        redirect_uri: uri,
        scope: scopes,
        state,
        code_challenge: challenge,
        code_challenge_method: "S256",
      }).toString();
      // Authorize directly against the entered origin. A workspace host issues a
      // workspace-scoped token; an account/SPOG host issues an account-scoped one
      // (the workspace is chosen afterward from the account workspaces API).
      return `${origin}/oidc/v1/authorize?${authQuery}`;
    },
    openExternal: (url) => shell.openExternal(url),
    onOpened: () => console.log("[omnigent] databricks oauth: opened system browser for sign-in"),
    pages: {
      received: [
        "Databricks sign-in received",
        "Return to Omnigent to finish connecting, then close this tab.",
      ],
      failed: [
        "Databricks sign-in was not completed",
        "Close this tab and try connecting again in Omnigent.",
      ],
      incomplete: [
        "Databricks sign-in could not be completed",
        "Close this tab and try connecting again in Omnigent.",
      ],
    },
    signal,
    timeoutMs: AUTH_TIMEOUT_MS,
  });
  const callback = { code: params.get("code"), iss: params.get("iss") };

  signal?.throwIfAborted();
  // The origin the token was issued by comes from the issuer (iss, RFC 9207) when
  // present — an account host for an account-scoped token, the workspace host for
  // a workspace-scoped one. Fall back to the entered origin when absent.
  let issuerOrigin = origin;
  if (callback.iss) {
    if (!isTrustedDatabricksOrigin(callback.iss)) {
      throw new Error(`authorization issuer is not a trusted Databricks origin: ${callback.iss}`);
    }
    issuerOrigin = new URL(callback.iss).origin;
  }
  console.log("[omnigent] databricks oauth: validated callback", {
    enteredOrigin: origin,
    issuerOrigin,
    hasIssuer: Boolean(callback.iss),
  });
  const tokens = await exchangeCode(issuerOrigin, callback.code, verifier, redirectUri, signal);
  return { tokens, issuerOrigin };
}

/** Resolves once any refresh already running for `origin` has persisted or failed. */
async function whenRefreshSettled(origin) {
  await inflightRefresh.get(tokenStore.key(origin))?.catch(() => {});
}

module.exports = {
  deleteStoredToken,
  whenRefreshSettled,
  runInteractiveLogin,
  getValidStoredToken,
  expireStoredAccessToken,
  removeStoredRefreshToken,
  saveWorkspaceToken,
  saveDatabricksAppToken,
  loadTokens,
  isTrustedDatabricksOrigin,
};
