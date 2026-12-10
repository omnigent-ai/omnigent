// Which connected Databricks workspace a browser page on a shared Databricks
// host belongs to, from what each host publishes about itself.

"use strict";

/** Where a Databricks host states its type, account and (a workspace's) id, without sign-in. */
const CONFIG_PATH = "/.well-known/databricks-config";
/** Long enough for a slow host to answer, so the answer is at hand for the next page that asks. */
const FETCH_TIMEOUT_MS = 4000;
/** How long one page's question may take in all: under the 1.5 s a page gives the app to answer. */
const ANSWER_BUDGET_MS = 1200;
const KNOWN_TTL_MS = 60 * 60 * 1000;
/** A host that didn't answer is asked again soon: it may only have been unreachable. */
const UNKNOWN_TTL_MS = 60 * 1000;
const MAX_CACHED_HOSTS = 64;
const MAX_CONFIG_BYTES = 16 * 1024;
const ID_RE = /^[A-Za-z0-9-]{1,64}$/;

/**
 * @param {unknown} config A host's parsed config document.
 * @returns {{ hostType: string, accountId: string, workspaceId: string | null } | null}
 *   null when the document doesn't name an account.
 */
function parseHostIdentity(config) {
  if (!config || typeof config !== "object") return null;
  const { host_type: hostType, account_id: accountId, workspace_id: workspaceId } = config;
  if (typeof hostType !== "string" || typeof accountId !== "string") return null;
  if (!ID_RE.test(accountId)) return null;
  const workspace =
    typeof workspaceId === "string" || typeof workspaceId === "number" ? String(workspaceId) : null;
  if (workspace !== null && !ID_RE.test(workspace)) return null;
  return { hostType, accountId, workspaceId: workspace };
}

/**
 * A response's body as text, or null once it is longer than `maxBytes`; the
 * rest is not read.
 *
 * @param {Response} response
 * @param {number} maxBytes
 * @returns {Promise<string | null>}
 */
async function readText(response, maxBytes) {
  const chunks = [];
  let size = 0;
  for await (const chunk of response.body) {
    size += chunk.byteLength;
    if (size > maxBytes) return null;
    chunks.push(chunk);
  }
  return Buffer.concat(chunks).toString("utf8");
}

/**
 * Reads and remembers what Databricks hosts publish about themselves.
 *
 * @param {{
 *   isDatabricksHost: (origin: string) => boolean,
 *   fetchFn?: typeof fetch,
 *   now?: () => number,
 *   fetchTimeoutMs?: number,
 * }} options Only an origin `isDatabricksHost` accepts is ever contacted.
 * @returns {{ identityOf: (origin: string) => Promise<ReturnType<typeof parseHostIdentity>> }}
 */
function createDatabricksHostIdentities({
  isDatabricksHost,
  fetchFn = fetch,
  now = Date.now,
  fetchTimeoutMs = FETCH_TIMEOUT_MS,
}) {
  /** @type {Map<string, { identity: Promise<ReturnType<typeof parseHostIdentity>>, until: number }>} */
  const cache = new Map();

  async function read(origin) {
    try {
      const response = await fetchFn(`${origin}${CONFIG_PATH}`, {
        credentials: "omit",
        // The document must come from the host itself, not from wherever it points.
        redirect: "error",
        signal: AbortSignal.timeout(fetchTimeoutMs),
      });
      if (!response.ok) return null;
      const text = await readText(response, MAX_CONFIG_BYTES);
      return text === null ? null : parseHostIdentity(JSON.parse(text));
    } catch {
      return null;
    }
  }

  function identityOf(origin) {
    if (!isDatabricksHost(origin)) return Promise.resolve(null);
    const cached = cache.get(origin);
    if (cached && cached.until > now()) return cached.identity;
    cache.delete(origin);
    const entry = { identity: read(origin), until: now() + KNOWN_TTL_MS };
    cache.set(origin, entry);
    void entry.identity.then((identity) => {
      if (identity === null) entry.until = now() + UNKNOWN_TTL_MS;
    });
    // Oldest first: a page can only add its own host, so this bounds what pages make us keep.
    while (cache.size > MAX_CACHED_HOSTS) cache.delete(cache.keys().next().value);
    return entry.identity;
  }

  return { identityOf };
}

/**
 * The connected workspaces a page's host is the shared front door for: the
 * host says it serves a whole account, and each workspace says it is in that account.
 *
 * @param {string} pageOrigin The page's origin, as the browser reported it.
 * @param {string[]} connectedOrigins Origins of the servers the app is connected to.
 * @param {(origin: string) => Promise<ReturnType<typeof parseHostIdentity>>} identityOf
 * @param {number} [budgetMs] How long the whole answer may take; none are found once it runs out.
 * @returns {Promise<{ origin: string, workspaceId: string }[]>}
 */
async function connectedWorkspacesBehind(
  pageOrigin,
  connectedOrigins,
  identityOf,
  budgetMs = ANSWER_BUDGET_MS,
) {
  const find = async () => {
    // The page's host first: a page that isn't on a shared host must not make the app ask its servers.
    const front = await identityOf(pageOrigin);
    if (front === null || front.hostType !== "unified") return [];
    const others = connectedOrigins.filter((origin) => origin !== pageOrigin);
    const workspaces = await Promise.all(others.map(identityOf));
    return workspaces.flatMap((workspace, index) =>
      workspace !== null &&
      workspace.hostType === "workspace" &&
      workspace.workspaceId !== null &&
      workspace.accountId === front.accountId
        ? [{ origin: others[index], workspaceId: workspace.workspaceId }]
        : [],
    );
  };
  // Lookups still running when the budget ends carry on, and answer the next page from the cache.
  let timer;
  const outOfTime = new Promise((resolve) => {
    timer = setTimeout(() => resolve([]), budgetMs);
  });
  try {
    return await Promise.race([find(), outOfTime]);
  } finally {
    clearTimeout(timer);
  }
}

/**
 * The workspace id a page's address names (`?o=<id>`), else null. Only the
 * page's own address counts: one on another host could have been made up.
 *
 * @param {string} pageOrigin
 * @param {unknown} pageUrl The address the page sent, e.g. ``"https://front.example.com/c/abc?o=123"``.
 * @returns {string | null}
 */
function pageWorkspaceId(pageOrigin, pageUrl) {
  if (typeof pageUrl !== "string") return null;
  let url;
  try {
    url = new URL(pageUrl);
  } catch {
    return null;
  }
  const id = url.searchParams.get("o");
  return url.origin === pageOrigin && id !== null && ID_RE.test(id) ? id : null;
}

module.exports = {
  createDatabricksHostIdentities,
  connectedWorkspacesBehind,
  pageWorkspaceId,
  parseHostIdentity,
  CONFIG_PATH,
  KNOWN_TTL_MS,
  UNKNOWN_TTL_MS,
  MAX_CACHED_HOSTS,
  MAX_CONFIG_BYTES,
  ANSWER_BUDGET_MS,
};
