// Routing and input validation for the controller API. No Cloudflare APIs
// here, so `node --test` can run it.

const MAX_FIELD = 8192;
const ENV_NAME = /^[A-Za-z_][A-Za-z0-9_]*$/;
const SUB_ACTIONS = new Set(["start", "keepalive"]);

export const json = (body, status = 200) =>
  Response.json(body, { status, headers: { "cache-control": "no-store" } });

/** The launcher picks the ID (`cf-` + 32 hex), so a retried reservation is idempotent. */
export const validSandboxId = (id) => typeof id === "string" && /^cf-[0-9a-f]{32}$/.test(id);

/**
 * Whether Omnigent would accept this as a host ID: dashes are ignored, an
 * optional `<prefix>_` is allowed, and the rest is 32 hex characters. The ID
 * is only checked, never rewritten: the launch token resolves for exactly the
 * ID the server chose.
 */
export function validHostId(id) {
  if (typeof id !== "string") return false;
  const undashed = id.replaceAll("-", "");
  const cut = undashed.lastIndexOf("_");
  const tail = cut < 0 ? undashed : undashed.slice(cut + 1);
  const prefix = cut < 0 ? "" : undashed.slice(0, cut);
  return /^[0-9a-fA-F]{32}$/.test(tail) && /^[A-Za-z_]*$/.test(prefix);
}

/** @returns {{action: string, id?: string} | {status: 404 | 405}} */
export function route(method, path) {
  if (path === "/healthz") return method === "GET" ? { action: "health" } : { status: 405 };
  if (path === "/v1/sandboxes") return method === "POST" ? { action: "reserve" } : { status: 405 };
  const match = path.match(/^\/v1\/sandboxes\/([^/]+)(?:\/([a-z]+))?$/);
  if (!match || !validSandboxId(match[1])) return { status: 404 };
  const [, id, sub] = match;
  if (!sub) {
    if (method === "GET") return { action: "get", id };
    if (method === "DELETE") return { action: "terminate", id };
    return { status: 405 };
  }
  if (!SUB_ACTIONS.has(sub)) return { status: 404 };
  return method === "POST" ? { action: sub, id } : { status: 405 };
}

const text = (value) =>
  typeof value === "string" && value.length > 0 && value.length <= MAX_FIELD && !/[\0\r\n]/.test(value);

/**
 * Check a start request and turn it into the container's environment.
 *
 * `origin` is the one Omnigent server this controller launches hosts for
 * (the OMNIGENT_ORIGIN variable). A stolen controller token then cannot be
 * used to start hosts that work for some other server.
 *
 * @returns {{ok: true, hostId: string, hostName: string, env: Record<string, string>} | {ok: false, error: string}}
 */
export function planStart(body, origin) {
  if (!body || typeof body !== "object" || Array.isArray(body)) return { ok: false, error: "invalid request" };
  for (const key of ["host_id", "host_name", "server_url", "launch_token"]) {
    if (!text(body[key])) return { ok: false, error: `invalid ${key}` };
  }
  if (!validHostId(body.host_id)) return { ok: false, error: "invalid host_id" };
  let server;
  try {
    server = new URL(body.server_url);
  } catch {
    return { ok: false, error: "invalid server_url" };
  }
  if (server.origin !== origin || server.username || server.password || server.search || server.hash) {
    return { ok: false, error: "server_url is not the server this controller is deployed for" };
  }

  const env = {};
  const extra = body.env ?? {};
  if (typeof extra !== "object" || Array.isArray(extra)) return { ok: false, error: "invalid env" };
  for (const [name, value] of Object.entries(extra)) {
    // OMNIGENT_ names are the host's own identity and are set below.
    if (!ENV_NAME.test(name) || name.startsWith("OMNIGENT_")) return { ok: false, error: "invalid env name" };
    if (typeof value !== "string" || value.length > MAX_FIELD || value.includes("\0")) {
      return { ok: false, error: `invalid env value for ${name}` };
    }
    env[name] = value;
  }

  const config = body.host_config;
  if (config !== undefined && config !== null) {
    if (typeof config !== "object" || Array.isArray(config)) return { ok: false, error: "invalid host_config" };
    if (Object.keys(config).length > 0) env.OMNIGENT_HOST_CONFIG_JSON = JSON.stringify(config);
  }

  const repo = body.repo;
  if (repo !== undefined && repo !== null) {
    if (typeof repo !== "object" || Array.isArray(repo) || !text(repo.url) || !text(repo.name)) {
      return { ok: false, error: "invalid repo" };
    }
    if (repo.branch !== undefined && repo.branch !== null && !text(repo.branch)) {
      return { ok: false, error: "invalid repo" };
    }
    env.OMNIGENT_REPO_URL = repo.url;
    env.OMNIGENT_REPO_NAME = repo.name;
    if (repo.branch) env.OMNIGENT_REPO_BRANCH = repo.branch;
  }

  env.OMNIGENT_HOST_TOKEN = body.launch_token;
  env.OMNIGENT_HOST_ID = body.host_id;
  env.OMNIGENT_HOST_NAME = body.host_name;
  env.OMNIGENT_SERVER = body.server_url;
  return { ok: true, hostId: body.host_id, hostName: body.host_name, env };
}

/** The path start_host.sh ends up in; returned to the server as the agent's working directory. */
export function workspacePath(body) {
  const name = body?.repo?.name;
  return typeof name === "string" && /^[A-Za-z0-9][A-Za-z0-9._-]*$/.test(name)
    ? `/sandbox/workspace/${name}`
    : body?.repo
      ? "/sandbox/workspace/repo"
      : "/sandbox/workspace";
}
