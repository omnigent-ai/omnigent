// Discovery and invocation of the local `omnigent` CLI for the desktop shell.
//
// The desktop manages servers by shelling out to the same `omnigent` binary a
// user would run by hand — `server --background/stop/status` and `host status` (the
// long-lived `host` connection is spawned by server_manager.js, which owns its
// lifetime). This module locates the binary, runs the short exit-quick
// commands, and parses their `--json` output. The CLI is the single source of
// truth for live state; nothing here is persisted.
//
// Unlike src/url.js this is main-process only (it needs child_process / fs),
// so it's a plain CommonJS module — never loaded in the renderer.
//
// The pure helpers (matchesServer, parseDaemonRecord, normalizeServerUrl,
// candidatePaths, resolveCliPath with injected probes) are unit-tested in
// test/omnigent_cli.test.js, as is runCli's failure classification against real
// subprocesses; the other spawning functions are exercised in the manual
// verification flow.

"use strict";

const { execFile, execFileSync } = require("child_process");
const fs = require("fs");
const os = require("os");
const path = require("path");
const yaml = require("js-yaml");

const url = require("./url");

/** Default timeout for the short status commands. */
const DEFAULT_TIMEOUT_MS = 10000;

/** Ceiling for `login`, just past the CLI's own 300s OIDC ticket deadline. */
const LOGIN_TIMEOUT_MS = 305000;

/**
 * One-liner shown on the setup page when the CLI is missing. Mirrors the
 * install instructions in the repo root README.
 */
const INSTALL_COMMAND =
  "curl -fsSL https://raw.githubusercontent.com/omnigent-ai/omnigent/main/scripts/install_oss.sh | sh";

/**
 * Strip a trailing slash so URL comparisons survive the difference between
 * what the user typed and what the CLI records in a daemon target.
 *
 * @param {unknown} value
 * @returns {string}
 */
function normalizeServerUrl(value) {
  if (typeof value !== "string") return "";
  return value.trim().replace(/\/+$/, "");
}

/**
 * True when a server URL points at the local machine — loopback host. Only
 * loopback servers expose the local-server background/stop controls. Reuses the
 * shared LOCAL_HOSTS set from url.js so the desktop never disagrees on what
 * "local" means.
 *
 * @param {string} serverUrl
 * @returns {boolean}
 */
function isLoopbackServer(serverUrl) {
  try {
    return url.LOCAL_HOSTS.has(new URL(serverUrl).hostname);
  } catch {
    return false;
  }
}

/**
 * True when two URLs refer to the same local server — both loopback hosts on
 * the same endpoint with only the loopback hostname substituted. Used to
 * confirm the CLI's local server is the one a window is actually connected
 * to before showing its controls.
 *
 * @param {string} a
 * @param {string} b
 * @returns {boolean}
 */
function sameLoopbackServer(a, b) {
  try {
    const ua = new URL(a);
    const ub = new URL(b);
    if (!url.LOCAL_HOSTS.has(ua.hostname) || !url.LOCAL_HOSTS.has(ub.hostname)) return false;
    ua.hostname = ub.hostname;
    return normalizeServerUrl(ua.href) === normalizeServerUrl(ub.href);
  } catch {
    return false;
  }
}

/**
 * The Omnigent local runtime data dir — `$OMNIGENT_DATA_DIR` (with `~`
 * expanded) or `~/.omnigent`. Mirrors `_local_data_dir()` in
 * omnigent/host/local_server.py. The local-server pidfile lives here.
 *
 * @returns {string}
 */
function localDataDir() {
  const raw = process.env.OMNIGENT_DATA_DIR;
  if (raw && raw.trim() !== "") {
    const expanded = raw.startsWith("~") ? path.join(os.homedir(), raw.slice(1)) : raw;
    return path.resolve(expanded);
  }
  return path.join(os.homedir(), ".omnigent");
}

/**
 * The Omnigent config dir — `$OMNIGENT_CONFIG_HOME` (with `~` expanded) or
 * `~/.omnigent`. config.yaml (machine identity) lives here; it can differ from
 * the data dir under test env overrides, but is the same by default.
 *
 * @returns {string}
 */
function localConfigDir() {
  const raw = process.env.OMNIGENT_CONFIG_HOME;
  if (raw && raw.trim() !== "") {
    const expanded = raw.startsWith("~") ? path.join(os.homedir(), raw.slice(1)) : raw;
    return path.resolve(expanded);
  }
  return path.join(os.homedir(), ".omnigent");
}

/**
 * The shared Omnigent state dir, ALWAYS `~/.omnigent` — it ignores
 * `$OMNIGENT_DATA_DIR`, mirroring `state_dir()` in
 * sdks/ui/omnigent_ui_sdk/terminal/_config.py and `_HOST_PID_PATH` in
 * omnigent/cli.py (both hardcode `Path.home()/".omnigent"`). The auth-token
 * store and the daemon registry live here — NOT under the data dir. Only the
 * local-server pidfile honors `$OMNIGENT_DATA_DIR` (see {@link localDataDir}).
 *
 * @returns {string}
 */
function stateDir() {
  return path.join(os.homedir(), ".omnigent");
}

/** Memoized machine host id (stable once generated; never cache a null). */
let cachedHostId = null;

/**
 * This machine's Omnigent host id (bare 32-char hex, e.g. "ab12…"), read from
 * the machine identity in `config.yaml` (`host: host_id:`, written by
 * omnigent/host/identity.py) — instant, no subprocess. Present once generated,
 * even before connecting to any server. Returns null when no id exists yet;
 * after the first connect it resolves. Lets the renderer match "this machine"
 * against the server's /v1/hosts list and select it after an auto-connect.
 *
 * Installs predating the drop of the `host_` prefix still hold the legacy
 * spelling on disk, while /v1/hosts always reports the bare form (`hosts.host_id`
 * is a Uuid16 column). The renderer compares these as plain strings — it is the
 * one consumer the server's own prefix-tolerance can't rescue — so strip the
 * prefix here, mirroring `_normalize_host_id` in omnigent/host/identity.py.
 *
 * @returns {string | null}
 */
function localHostId() {
  if (cachedHostId) return cachedHostId;
  cachedHostId = readLocalHostId();
  return cachedHostId;
}

/** Read the current machine identity without retaining a stale config value. */
function readLocalHostId() {
  try {
    const parsed = yaml.load(fs.readFileSync(path.join(localConfigDir(), "config.yaml"), "utf8"));
    const id = parsed && typeof parsed === "object" ? parsed.host?.host_id : null;
    if (typeof id === "string" && id) return id.replace(/^host_/, "") || null;
  } catch {
    // No config yet, or unparseable.
  }
  return null;
}

/**
 * Parse the local-server pidfile contents: two lines, PID then port. Returns
 * null when malformed. Mirrors `_read_local_server_pid_file()` in
 * omnigent/host/local_server.py.
 *
 * @param {string} text
 * @returns {{ pid: number, port: number } | null}
 */
function parseLocalServerPidfile(text) {
  if (typeof text !== "string") return null;
  const lines = text.trim().split(/\r?\n/);
  if (lines.length < 2) return null;
  const pid = Number.parseInt(lines[0], 10);
  const port = Number.parseInt(lines[1], 10);
  if (!Number.isFinite(pid) || !Number.isFinite(port)) return null;
  return { pid, port };
}

/**
 * True when a process with this pid exists. `process.kill(pid, 0)` sends no
 * signal — it only probes existence: it throws ESRCH when gone, EPERM when the
 * process exists but isn't ours (still alive).
 *
 * @param {number} pid
 * @returns {boolean}
 */
function isPidAlive(pid) {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (err) {
    return Boolean(err) && err.code === "EPERM";
  }
}

/**
 * Read + parse the local-server pidfile. Returns { pid, port } or null.
 *
 * @returns {{ pid: number, port: number } | null}
 */
function readLocalServerPidfile() {
  let text;
  try {
    text = fs.readFileSync(path.join(localDataDir(), "local_server.pid"), "utf8");
  } catch {
    return null;
  }
  return parseLocalServerPidfile(text);
}

/**
 * Local-server status from the pidfile + a pid-liveness check — no `omnigent
 * server status` subprocess, so it's instant. Returns null when no live local
 * server is recorded.
 *
 * Liveness only (no `/health`): a dead/cleared pidfile correctly reports null,
 * but a stale pidfile whose pid happens to be alive (reused/hung) would report
 * running. That's acceptable for the sidebar row, which is only shown when this
 * port matches the server the window is already connected to — so a server is
 * provably up there. Decisions made WITHOUT that guarantee (e.g. reusing a
 * server before navigating) must use {@link localServerHealthy} instead.
 *
 * @returns {{ running: true, url: string, pid: number, port: number } | null}
 */
function localServerStatus() {
  const rec = readLocalServerPidfile();
  if (!rec || !isPidAlive(rec.pid)) return null;
  return { running: true, url: `http://127.0.0.1:${rec.port}`, pid: rec.pid, port: rec.port };
}

const PROC_NET_TCP_PATHS = ["/proc/net/tcp", "/proc/net/tcp6"];
// `st` column of a listening socket in /proc/net/tcp{,6}.
const PROC_NET_TCP_LISTEN = "0A";
// Same kill switch as omnigent/host/local_server.py: the desktop reads it from its own environment.
const REUSE_OWNER_CHECK_ENV_VAR = "OMNIGENT_LOCAL_SERVER_REUSE_OWNER_CHECK";

/**
 * Decode a /proc/net/tcp{,6} address, printed as host-order 32-bit words.
 *
 * @param {string} hex
 * @returns {Buffer | null} 4 or 16 bytes, or null when malformed.
 */
function decodeProcNetAddress(hex) {
  const raw = Buffer.from(hex, "hex");
  if (raw.length !== 4 && raw.length !== 16) return null;
  const bytes = Buffer.alloc(raw.length);
  for (let i = 0; i < raw.length; i += 4) {
    for (let j = 0; j < 4; j++) bytes[i + j] = raw[i + 3 - j];
  }
  return bytes;
}

/**
 * Whether a socket bound to these bytes accepts a connection to 127.0.0.1
 * (loopback or the IPv4 wildcard, including their IPv4-mapped IPv6 forms).
 *
 * @param {Buffer} bytes
 * @returns {boolean}
 */
function acceptsIpv4Loopback(bytes) {
  let v4 = bytes;
  if (bytes.length === 16) {
    const mapped =
      bytes.subarray(0, 10).every((b) => b === 0) && bytes[10] === 0xff && bytes[11] === 0xff;
    if (!mapped) return false;
    v4 = bytes.subarray(12);
  }
  return v4.equals(Buffer.from([0, 0, 0, 0])) || v4.equals(Buffer.from([127, 0, 0, 1]));
}

/**
 * Owner uids of the sockets that can accept 127.0.0.1:port, read from
 * /proc/net/tcp{,6}, which lists other users' sockets too. Mirrors
 * `_loopback_listener_uids` in omnigent/host/local_server.py.
 *
 * @param {number} port
 * @param {string[]} [procPaths]
 * @returns {Set<number> | null} null when /proc can't be read.
 */
function loopbackListenerUids(port, procPaths = PROC_NET_TCP_PATHS) {
  const v4Uids = new Set();
  const wildcardV6Uids = new Set();
  let readable = false;
  for (const file of procPaths) {
    let text;
    try {
      text = fs.readFileSync(file, "utf8");
    } catch {
      continue;
    }
    readable = true;
    for (const row of text.split("\n").slice(1)) {
      const fields = row.trim().split(/\s+/);
      if (fields.length < 8 || fields[3] !== PROC_NET_TCP_LISTEN) continue;
      const [addrHex, portHex] = fields[1].split(":");
      if (parseInt(portHex, 16) !== port) continue;
      const bytes = decodeProcNetAddress(addrHex);
      if (!bytes) continue;
      const uid = Number(fields[7]);
      if (bytes.length === 16 && bytes.every((b) => b === 0)) wildcardV6Uids.add(uid);
      else if (acceptsIpv4Loopback(bytes)) v4Uids.add(uid);
    }
  }
  if (!readable) return null;
  // A dual-stack "::" listener can't coexist with our own IPv4 listener, so
  // ignore it then; a co-tenant's IPv6-only socket can't take 127.0.0.1 traffic.
  if (v4Uids.has(process.getuid())) return v4Uids;
  return new Set([...v4Uids, ...wildcardV6Uids]);
}

/**
 * Whether the listener on the recorded loopback port belongs to this user.
 * Fail-closed: a listener whose owner can't be read is not ours. Only Linux has
 * an owner source here; other platforms never reuse a recorded server, and the
 * CLI, which has its own owner check, starts or reuses one instead.
 *
 * @param {number} port
 * @param {string[]} [procPaths]
 * @returns {boolean}
 */
function reusedServerListenerIsOurs(port, procPaths = PROC_NET_TCP_PATHS) {
  if (process.env[REUSE_OWNER_CHECK_ENV_VAR]?.trim() === "0") return true;
  if (process.platform !== "linux") return false;
  const uids = loopbackListenerUids(port, procPaths);
  return uids !== null && uids.size === 1 && uids.has(process.getuid());
}

/**
 * Health-verified local-server lookup: pidfile + pid liveness + the listener
 * owner check + a `/health` probe (short timeout), mirroring
 * `local_server_url_if_healthy()` in omnigent/host/local_server.py. Returns null
 * for a stale pidfile (dead pid, a reused pid with nothing listening →
 * connection refused fast, or a hung server → times out) and for a port whose
 * listener is another user's or can't be verified, so the admin token is never
 * sent to it. Use this before reusing a server you're about to navigate to,
 * so a stale pidfile doesn't send the window to a dead URL.
 *
 * @param {number} [timeoutMs]
 * @returns {Promise<{ url: string, pid: number, port: number } | null>}
 */
async function localServerHealthy(timeoutMs = 1500) {
  const rec = readLocalServerPidfile();
  if (!rec || !isPidAlive(rec.pid)) return null;
  if (!reusedServerListenerIsOurs(rec.port)) return null;
  const localUrl = `http://127.0.0.1:${rec.port}`;
  try {
    const resp = await fetch(`${localUrl}/health`, { signal: AbortSignal.timeout(timeoutMs) });
    if (resp.ok) return { url: localUrl, pid: rec.pid, port: rec.port };
  } catch {
    // Refused / unreachable / timed out → not a healthy server we can reuse.
  }
  return null;
}

/**
 * The CLI binary's two console-script names — both resolve to the same entry
 * point (`omnigent.cli:main`); `omni` is the short alias. We probe `omnigent`
 * first (canonical) but accept `omni` so a machine that only installed the
 * alias still resolves. See pyproject.toml `[project.scripts]`.
 */
const CLI_NAMES = ["omnigent", "omni"];

/**
 * Well-known install locations for the CLI binary, in priority order. For each
 * directory we list the `omnigent` name then the `omni` alias.
 * `uv tool install` (the documented installer) drops it in ~/.local/bin;
 * the rest cover Homebrew and source/cargo installs. Probing these matters
 * because a GUI-launched Electron app inherits a minimal PATH that usually
 * omits ~/.local/bin, so `command -v` alone is not enough.
 *
 * @returns {string[]}
 */
function candidatePaths() {
  const home = os.homedir();
  const dirs = [
    path.join(home, ".local", "bin"),
    path.join(home, ".cargo", "bin"),
    "/opt/homebrew/bin",
    "/usr/local/bin",
  ];
  return dirs.flatMap((dir) => CLI_NAMES.map((name) => path.join(dir, name)));
}

/**
 * True when `p` exists, is a regular file, and is executable by this process.
 *
 * @param {string} p
 * @returns {boolean}
 */
function isExecutableFile(p) {
  try {
    if (!fs.statSync(p).isFile()) return false;
    fs.accessSync(p, fs.constants.X_OK);
    return true;
  } catch {
    return false;
  }
}

/**
 * Resolve the CLI on PATH (or the user's login shell PATH) by name. Returns
 * null when not found. On POSIX we go through `command -v` so shell-managed
 * PATHs (uv shims) resolve; on Windows we use `where`.
 *
 * @param {string} name e.g. "omnigent" or "omni"
 * @returns {string | null}
 */
function whichName(name) {
  try {
    if (process.platform === "win32") {
      const out = execFileSync("where", [name], { encoding: "utf8" });
      return out.trim().split(/\r?\n/)[0] || null;
    }
    const out = execFileSync("/bin/sh", ["-c", `command -v ${name}`], {
      encoding: "utf8",
    });
    return out.trim() || null;
  } catch {
    return null;
  }
}

/**
 * Resolve the CLI on PATH, trying `omnigent` then the `omni` alias. Returns the
 * first hit, or null when neither is on PATH.
 *
 * @returns {string | null}
 */
function whichOmnigent() {
  for (const name of CLI_NAMES) {
    const found = whichName(name);
    if (found) return found;
  }
  return null;
}

/**
 * Locate the `omnigent` binary. Resolution order: a user-configured path, then
 * PATH, then the well-known candidate locations. Returns the resolved path and
 * which source matched, or null if nothing usable was found.
 *
 * `deps` lets the tests inject the executability/PATH probes so the resolution
 * order can be verified without a real binary on disk.
 *
 * @param {string | null | undefined} configuredPath settings.omnigent_path
 * @param {{
 *   isExecutableFile?: (p: string) => boolean,
 *   whichOmnigent?: () => string | null,
 *   candidatePaths?: () => string[],
 * }} [deps]
 * @returns {{ path: string, source: "configured" | "path" | "candidate" } | null}
 */
function resolveCliPath(configuredPath, deps = {}) {
  const isExec = deps.isExecutableFile || isExecutableFile;
  const which = deps.whichOmnigent || whichOmnigent;
  const candidates = (deps.candidatePaths || candidatePaths)();

  if (configuredPath && isExec(configuredPath)) {
    return { path: configuredPath, source: "configured" };
  }
  const onPath = which();
  if (onPath && isExec(onPath)) {
    return { path: onPath, source: "path" };
  }
  for (const candidate of candidates) {
    if (isExec(candidate)) {
      return { path: candidate, source: "candidate" };
    }
  }
  return null;
}

/**
 * Normalize a CLI invocation. A plain path passes a string (`/path/omnigent`);
 * managed host enrollment passes an executable + fixed argv prefix
 * (`/usr/local/bin/isaac`, `["omni"]`). Both stay shell-free.
 *
 * @param {string | {
 *   executable: string,
 *   prefixArgs?: string[],
 *   displayName?: string,
 * }} command
 * @returns {{ executable: string, prefixArgs: string[], displayName: string }}
 */
function cliCommandParts(command) {
  if (typeof command === "string" && command !== "") {
    return { executable: command, prefixArgs: [], displayName: "omnigent" };
  }
  if (
    command &&
    typeof command === "object" &&
    typeof command.executable === "string" &&
    command.executable !== "" &&
    (command.prefixArgs === undefined ||
      (Array.isArray(command.prefixArgs) &&
        command.prefixArgs.every((arg) => typeof arg === "string")))
  ) {
    const prefixArgs = command.prefixArgs ?? [];
    return {
      executable: command.executable,
      prefixArgs,
      displayName:
        typeof command.displayName === "string" && command.displayName !== ""
          ? command.displayName
          : [path.basename(command.executable), ...prefixArgs].join(" "),
    };
  }
  throw new TypeError("invalid CLI command");
}

/**
 * Why a CLI subprocess failed, built only from process-level facts so it is
 * safe to show or log: CLI output can carry auth material and is never read.
 *
 * @typedef {{
 *   kind: "cli-not-found" | "spawn-failed" | "timed-out" | "signal" | "exited" | "failed",
 *   exitCode?: number,
 *   signal?: string,
 *   errorCode?: string,
 * }} CliFailure
 */

/**
 * Classify an `execFile` error. execFile sets `err.code` to the numeric exit
 * code on a normal non-zero exit, or a string errno (e.g. "ENOENT") with a
 * `spawn …` syscall when the spawn itself failed; `killed` marks its own
 * timeout kill, which a child that handles the signal can still answer with an
 * exit code instead of dying by the signal.
 *
 * @param {Error & { code?: unknown, syscall?: unknown, killed?: boolean, signal?: string | null }} err
 * @returns {CliFailure}
 */
function cliFailureOf(err) {
  if (err.killed) {
    return {
      kind: "timed-out",
      ...(typeof err.code === "number" ? { exitCode: err.code } : {}),
      ...(typeof err.signal === "string" ? { signal: err.signal } : {}),
    };
  }
  if (typeof err.code === "number") return { kind: "exited", exitCode: err.code };
  if (
    typeof err.code === "string" &&
    typeof err.syscall === "string" &&
    err.syscall.startsWith("spawn")
  ) {
    return { kind: err.code === "ENOENT" ? "cli-not-found" : "spawn-failed", errorCode: err.code };
  }
  if (typeof err.signal === "string") return { kind: "signal", signal: err.signal };
  return { kind: "failed" };
}

/**
 * Run an Omnigent CLI subcommand and resolve with its captured output. Never
 * rejects — a failure surfaces as a non-zero `code` (1 when there's no exit
 * code) plus stderr and a {@link CliFailure} so callers can decide. `execFile`
 * (no shell) avoids quoting pitfalls.
 *
 * @param {Parameters<typeof cliCommandParts>[0]} command
 * @param {string[]} args
 * @param {{ timeoutMs?: number, signal?: AbortSignal }} [opts] `signal` kills the child when aborted.
 * @returns {Promise<{ code: number, stdout: string, stderr: string, failure?: CliFailure }>}
 */
function runCli(command, args, { timeoutMs = DEFAULT_TIMEOUT_MS, signal } = {}) {
  const { executable, prefixArgs } = cliCommandParts(command);
  return new Promise((resolve) => {
    execFile(
      executable,
      [...prefixArgs, ...args],
      { timeout: timeoutMs, encoding: "utf8", ...(signal ? { signal } : {}) },
      (err, stdout, stderr) => {
        const code = err ? (typeof err.code === "number" ? err.code : 1) : 0;
        resolve({
          code,
          stdout: stdout || "",
          stderr: stderr || "",
          ...(err ? { failure: cliFailureOf(err) } : {}),
        });
      },
    );
  });
}

/**
 * Whether the CLI holds valid stored credentials for a server — read straight
 * from `~/.omnigent/auth_tokens.json` (no subprocess), mirroring
 * omnigent/cli_auth.py: keyed by the trailing-slash-stripped URL, a record is
 * valid if it's a Databricks pointer (has `workspace_host`) or a non-expired
 * session token. The CLI's `state_dir()` is hardcoded to `~/.omnigent`.
 *
 * @param {string} serverUrl
 * @returns {boolean}
 */
function serverAuthed(serverUrl) {
  if (typeof serverUrl !== "string" || serverUrl === "") return false;
  const key = serverUrl.replace(/\/+$/, "");
  let data;
  try {
    data = JSON.parse(fs.readFileSync(path.join(stateDir(), "auth_tokens.json"), "utf8"));
  } catch {
    return false;
  }
  const entry = data && typeof data === "object" ? data[key] : null;
  if (!entry || typeof entry !== "object") return false;
  if (entry.auth_type === "databricks") {
    return typeof entry.workspace_host === "string" && entry.workspace_host !== "";
  }
  if (typeof entry.token === "string" && entry.token !== "") {
    // expires_at is unix seconds (cli_auth uses time.time()); treat absent as
    // non-expiring.
    return typeof entry.expires_at === "number" ? entry.expires_at >= Date.now() / 1000 : true;
  }
  return false;
}

/**
 * Run `omnigent login <serverUrl>` to authenticate the CLI to a server. It's a
 * no-op when the server needs no auth (header mode), opens the system browser
 * for OIDC / Databricks, and fails fast for password (TTY) modes when run
 * without a terminal. The default timeout is generous (~300s) so a human
 * completing the browser sign-in isn't SIGKILLed mid-flow — the CLI's own OIDC
 * ticket deadline (300s, `_CLI_LOGIN_TIMEOUT_SECONDS` in omnigent/cli.py)
 * governs first.
 *
 * @param {string} cliPath
 * @param {string} serverUrl
 * @param {{ timeoutMs?: number, signal?: AbortSignal }} [opts]
 * @returns {Promise<{ ok: boolean, output: string, failure?: CliFailure }>}
 */
async function loginServer(cliPath, serverUrl, { timeoutMs = LOGIN_TIMEOUT_MS, signal } = {}) {
  const res = await runCli(cliPath, ["login", serverUrl], { timeoutMs, signal });
  return {
    ok: res.code === 0,
    output: (res.stdout || res.stderr).trim(),
    ...(res.failure ? { failure: res.failure } : {}),
  };
}

/**
 * Parse the first JSON object out of CLI stdout. The status commands emit a
 * single JSON blob, but tolerate a stray leading warning line by falling back
 * to the outermost `{…}` slice. Returns null when nothing parses.
 *
 * @param {string} stdout
 * @returns {Record<string, unknown> | null}
 */
function parseJsonLoose(stdout) {
  const text = (stdout || "").trim();
  if (text === "") return null;
  try {
    return JSON.parse(text);
  } catch {
    /* fall through to the slice attempt */
  }
  const start = text.indexOf("{");
  const end = text.lastIndexOf("}");
  if (start >= 0 && end > start) {
    try {
      return JSON.parse(text.slice(start, end + 1));
    } catch {
      return null;
    }
  }
  return null;
}

/**
 * Probe the CLI and report whether it's installed and usable. Validates the
 * resolved path by actually running `--version`, so a stale or wrong configured
 * path reports `installed:false` rather than failing later.
 *
 * @param {string | null | undefined} configuredPath
 * @returns {Promise<{
 *   installed: boolean,
 *   path: string | null,
 *   version: string | null,
 *   source: string | null,
 *   installCommand: string,
 * }>}
 */
async function getCliStatus(configuredPath) {
  const resolved = resolveCliPath(configuredPath);
  if (!resolved) {
    return {
      installed: false,
      path: null,
      version: null,
      source: null,
      installCommand: INSTALL_COMMAND,
    };
  }
  const res = await runCli(resolved.path, ["--version"], { timeoutMs: 5000 });
  const version = res.stdout.trim() || res.stderr.trim() || "";
  // Must exit cleanly AND identify itself as omni — `omnigent --version` prints
  // e.g. "omnigent 0.3.0.dev0 (…)". The exit-code alone isn't enough: an
  // unrelated binary (e.g. /bin/echo) also exits 0 on `--version`, and we must
  // not accept it as the CLI (it would later fail to run a server / host).
  const ok = res.code === 0 && /\bomni/i.test(version);
  return {
    installed: ok,
    path: ok ? resolved.path : null,
    version: ok ? version || null : null,
    source: ok ? resolved.source : null,
    installCommand: INSTALL_COMMAND,
  };
}

/**
 * `omnigent server status --json`. Returns the parsed payload, or a synthetic
 * not-running shape when the command produced no JSON.
 *
 * @param {string} cliPath
 * @returns {Promise<Record<string, unknown>>}
 */
async function getServerStatus(cliPath) {
  const res = await runCli(cliPath, ["server", "status", "--json"]);
  const json = parseJsonLoose(res.stdout);
  if (!json) {
    return { running: false, error: res.stderr.trim() || "could not read server status" };
  }
  return json;
}

/**
 * Whether the setup page's start-local would reuse a running server, so it can
 * offer "Open" rather than "Start Omnigent". Where the desktop can't check the
 * listener owner, start-local reuses what `server status` reports, which applies
 * the CLI's owner check, so ask the same.
 *
 * @param {string | null} cliPath
 * @returns {Promise<boolean>}
 */
async function localServerRunningForSetup(cliPath) {
  if ((await localServerHealthy()) !== null) return true;
  if (process.platform === "linux" || !cliPath) return false;
  const status = await getServerStatus(cliPath);
  return status.running === true;
}

/**
 * Start (or reuse) the local background server, then re-read status for a
 * reliable URL. `server --background` is idempotent on the CLI side.
 *
 * `spawned` is true only when the pidfile's pid changed across the call: the
 * CLI reuses a healthy server it verifies as ours without saying so, and the
 * caller must not claim (and later stop) a server something else started.
 *
 * @param {string} cliPath
 * @returns {Promise<{ ok: boolean, url?: string, port?: number, pid?: number, spawned?: boolean, error?: string }>}
 */
async function startLocalServer(cliPath) {
  const before = localServerStatus();
  const res = await runCli(cliPath, ["server", "--background"], { timeoutMs: 30000 });
  const status = await getServerStatus(cliPath);
  if (status && status.running && typeof status.url === "string") {
    const spawned = Number.isInteger(status.pid) && status.pid !== before?.pid;
    return { ok: true, url: status.url, port: status.port, pid: status.pid, spawned };
  }
  return {
    ok: false,
    error: res.stderr.trim() || res.stdout.trim() || "failed to start the local server",
  };
}

/** Directory the background server writes its per-run logfile into. Mirrors
 * `open_process_log_file("server", root=<data_dir>/logs)` in local_server.py:
 * files are named `server-<timestamp>.log` and created at spawn time. */
function localServerLogDir() {
  return path.join(localDataDir(), "logs", "server");
}

/**
 * Find the background server's CURRENT-run logfile by scanning the server log
 * dir for the newest `server-*.log` created at/after `startedAtMs`.
 *
 * Why not the `local_server.logpath` sidecar: that sidecar is written only
 * AFTER the server is healthy (local_server.py records it post-`/health`), so
 * during boot it doesn't exist yet — tailing it can't stream the startup, and a
 * stale sidecar from a prior crashed run would stream old content. The child's
 * real logfile, by contrast, is created the moment it spawns. The `startedAtMs`
 * floor rejects a previous run's log so a failed start never tails stale lines.
 *
 * @param {number} startedAtMs Only consider files modified at/after this (ms).
 * @returns {string | null} Absolute path of the freshest matching log, or null.
 */
function findLiveServerLog(startedAtMs) {
  const dir = localServerLogDir();
  let entries;
  try {
    entries = fs.readdirSync(dir);
  } catch {
    return null; // dir not created yet (child hasn't spawned)
  }
  let best = null;
  let bestMtime = -1;
  // A small floor tolerance: the child may open its log a beat before our
  // recorded start, and mtime resolution is coarse on some filesystems.
  const floor = startedAtMs - 2000;
  for (const name of entries) {
    if (!/^server-.*\.log$/.test(name)) continue;
    const full = path.join(dir, name);
    try {
      const st = fs.statSync(full);
      const mtime = st.mtimeMs;
      if (mtime >= floor && mtime > bestMtime) {
        best = full;
        bestMtime = mtime;
      }
    } catch {
      // Racing file removal — skip it.
    }
  }
  return best;
}

/**
 * Strip ANSI SGR/escape sequences so log lines render as plain text in the
 * setup terminal (uvicorn/app logs may be colorized).
 *
 * @param {string} s
 * @returns {string}
 */
// eslint-disable-next-line no-control-regex
const ANSI_RE = /\x1b\[[0-9;]*m/g;
function stripAnsi(s) {
  return s.replace(ANSI_RE, "");
}

/**
 * Split a growing byte stream into whole lines across chunk boundaries. Feed
 * each chunk to `push`; complete lines (newline-terminated) are emitted via
 * `onLine`, and a trailing partial line is buffered until its newline arrives.
 * The classic bug this avoids: emitting a half line when a chunk splits mid-line.
 *
 * @param {(line: string) => void} onLine
 * @returns {{ push: (chunk: string) => void }}
 */
function makeLineSplitter(onLine) {
  let buf = "";
  return {
    push(chunk) {
      buf += chunk;
      let nl;
      while ((nl = buf.indexOf("\n")) !== -1) {
        // Trim a trailing \r for CRLF logs; keep other content verbatim.
        onLine(buf.slice(0, nl).replace(/\r$/, ""));
        buf = buf.slice(nl + 1);
      }
    },
  };
}

/**
 * Tail the background server's boot logfile, forwarding each new line to
 * `onLine`, until the caller signals stop (its `omnigent server --background`
 * resolved — success or failure) or a discovery timeout elapses. Does NOT own
 * the server process nor decide readiness — it only reads the logfile the
 * detached child writes, keeping the daemon model intact.
 *
 * Discovery uses {@link findLiveServerLog} (the child's real logfile, created
 * at spawn) rather than the post-health `local_server.logpath` sidecar — so
 * lines stream DURING boot, and a prior run's stale log is never adopted. Naive
 * read-from-offset driven by `fs.watch` + a poll fallback; no tail library.
 *
 * @param {(line: string) => void} onLine
 * @param {{ signal?: AbortSignal, startedAtMs?: number, discoverTimeoutMs?: number, pollMs?: number }} [opts]
 *   `signal` stops the tail (the caller aborts it once the start resolves);
 *   `startedAtMs` floors log discovery so stale logs are ignored (default: now).
 * @returns {Promise<void>} resolves when tailing stops (aborted, timed out, or
 *   the log couldn't be found).
 */
async function tailLocalServerLog(onLine, opts = {}) {
  const { signal, startedAtMs = Date.now(), discoverTimeoutMs = 15000, pollMs = 200 } = opts;
  const emit = makeLineSplitter((line) => onLine(stripAnsi(line)));
  const aborted = () => signal?.aborted === true;
  const sleep = (ms) =>
    new Promise((resolve) => {
      const t = setTimeout(resolve, ms);
      signal?.addEventListener(
        "abort",
        () => {
          clearTimeout(t);
          resolve();
        },
        { once: true },
      );
    });

  // 1. Wait for the child's logfile to appear. It's created at spawn, so this
  //    is a short wait — bounded so a start that never writes a log can't hang.
  const discoverDeadline = Date.now() + discoverTimeoutMs;
  let logPath = null;
  while (!aborted() && Date.now() < discoverDeadline) {
    logPath = findLiveServerLog(startedAtMs);
    if (logPath) break;
    // eslint-disable-next-line no-await-in-loop -- sequential poll for a file that appears at spawn
    await sleep(pollMs);
  }
  if (!logPath) return; // No logfile found — the caller still reports ready/fail.

  // 2. Read from the start, then follow appended bytes. fs.watch can miss rapid
  //    writes, so a poll tick also drains until the caller aborts.
  let offset = 0;
  const readNew = () => {
    try {
      const size = fs.statSync(logPath).size;
      if (size <= offset) return;
      const fd = fs.openSync(logPath, "r");
      try {
        // readSync may return fewer bytes than requested (large append, pipe-
        // backed fs); loop until the range up to `size` is drained, advancing
        // `offset` only by bytes actually read so a short read can't emit
        // uninitialized buffer or skip content.
        const buf = Buffer.alloc(size - offset);
        let filled = 0;
        while (offset + filled < size) {
          const n = fs.readSync(fd, buf, filled, buf.length - filled, offset + filled);
          if (n <= 0) break; // EOF (file truncated since stat) — emit what we have
          filled += n;
        }
        if (filled > 0) {
          offset += filled;
          emit.push(buf.toString("utf8", 0, filled));
        }
      } finally {
        fs.closeSync(fd);
      }
    } catch {
      // File rotated/removed mid-tail — stop reading; the caller drives the end.
    }
  };

  let watcher = null;
  try {
    watcher = fs.watch(logPath, { persistent: false }, readNew);
  } catch {
    // fs.watch unsupported here — the poll loop below still drains new bytes.
  }
  try {
    readNew();
    while (!aborted()) {
      // eslint-disable-next-line no-await-in-loop -- sequential poll: tick, drain, until aborted
      await sleep(pollMs);
      readNew();
    }
    readNew(); // final drain of any lines written just before the abort
  } finally {
    if (watcher) watcher.close();
  }
}

/**
 * Stop the local background server (and its attached host daemon).
 *
 * @param {string} cliPath
 * @returns {Promise<{ ok: boolean, output: string }>}
 */
async function stopLocalServer(cliPath) {
  const res = await runCli(cliPath, ["server", "stop"], { timeoutMs: 15000 });
  return { ok: res.code === 0, output: (res.stdout || res.stderr).trim() };
}

/**
 * Tell the server to drop a host daemon it owns for this target. Used to
 * disconnect a daemon the desktop adopted rather than spawned.
 *
 * @param {string} cliPath
 * @param {string} serverUrl
 * @returns {Promise<{ ok: boolean, output: string }>}
 */
async function stopHost(cliPath, serverUrl) {
  const res = await runCli(cliPath, ["host", "stop", "--server", serverUrl], {
    timeoutMs: 15000,
  });
  return { ok: res.code === 0, output: (res.stdout || res.stderr).trim() };
}

/** Canonicalize a workspace UI or API mount to the same-origin UI mount that windows pin. */
function workspaceUiServerUrl(value) {
  const normalized = normalizeServerUrl(value);
  try {
    const parsed = new URL(normalized);
    const pathname = parsed.pathname.replace(/\/+$/, "");
    const isWorkspaceMount =
      pathname === url.WORKSPACE_UI_PATH || url.WORKSPACE_API_PATHS.has(pathname);
    if (!isWorkspaceMount) return normalized;
    parsed.pathname = url.WORKSPACE_UI_PATH;
    return normalizeServerUrl(parsed.href);
  } catch {
    return normalized;
  }
}

/** True when any recorded server URL matches, including loopback and workspace-mount aliases.
 * Local-mode records may carry the URL only in resolved_server_url. */
function matchesServer(daemon, serverUrl) {
  if (!daemon || typeof daemon !== "object") return false;
  const want = workspaceUiServerUrl(serverUrl);
  if (want === "") return false;
  return [daemon.server_url, daemon.target, daemon.resolved_server_url].some((field) => {
    const candidate = workspaceUiServerUrl(field);
    return candidate === want || sameLoopbackServer(candidate, want);
  });
}

/**
 * Directory holding per-target daemon registry records, mirroring
 * `_daemon_registry_dir()` in omnigent/cli.py (`<state_dir>/daemons`).
 *
 * @returns {string}
 */
function daemonRegistryDir() {
  return path.join(stateDir(), "daemons");
}

/**
 * Parse one decoded daemon registry record into the subset the desktop needs.
 * Mirrors the validation in `_record_from_json()` (omnigent/cli.py): a usable
 * record needs a positive integer `pid`, a non-empty `target`, and a known
 * `mode`. Returns null for malformed records.
 *
 * @param {unknown} raw
 * @returns {{
 *   pid: number,
 *   target: string,
 *   mode: "local" | "server",
 *   server_url: string | null,
 *   resolved_server_url: string | null,
 *   host_id: string | null,
 *   log_path: string | null,
 * } | null}
 */
function parseDaemonRecord(raw) {
  if (!raw || typeof raw !== "object") return null;
  const pid =
    typeof raw.pid === "number"
      ? raw.pid
      : typeof raw.pid === "string"
        ? Number.parseInt(raw.pid, 10)
        : NaN;
  if (!Number.isInteger(pid) || pid <= 0) return null;
  const target = typeof raw.target === "string" ? raw.target : "";
  const mode = raw.mode === "local" || raw.mode === "server" ? raw.mode : "";
  if (!target || !mode) return null;
  const str = (v) => (typeof v === "string" && v ? v : null);
  return {
    pid,
    target,
    mode,
    server_url: str(raw.server_url),
    resolved_server_url: str(raw.resolved_server_url),
    host_id: str(raw.host_id),
    log_path: str(raw.log_path),
  };
}

/**
 * Read the records of running dedicated loopback servers
 * (`~/.omnigent/dedicated_servers/<pid>.json`, written by
 * `register_dedicated_server()` in omnigent/host/local_server.py): servers
 * started with an explicit port, database or artifact location, which stay out
 * of `local_server.pid`. Returns [] when there are none.
 *
 * @returns {{ pid: number, port: number }[]}
 */
function readDedicatedServerRecords() {
  const dir = path.join(localDataDir(), "dedicated_servers");
  let names;
  try {
    names = fs.readdirSync(dir);
  } catch {
    return [];
  }
  const records = [];
  for (const name of names) {
    if (!name.endsWith(".json")) continue;
    try {
      const raw = JSON.parse(fs.readFileSync(path.join(dir, name), "utf8"));
      if (
        Number.isInteger(raw?.pid) &&
        Number.isInteger(raw?.port) &&
        raw.port > 0 &&
        raw.port < 65536
      ) {
        records.push({ pid: raw.pid, port: raw.port });
      }
    } catch {
      // Skip a half-written or garbage record.
    }
  }
  return records;
}

/**
 * Read every daemon registry record from disk (`~/.omnigent/daemons/*.json`).
 * This is the fast substitute for `omnigent host status --json`: it gives the
 * daemon metadata and (with a pid-liveness check) process state without the
 * per-session runner probes that make the CLI command slow. Tunnel health
 * ({@link probeHostTunnel}) is layered on separately. Returns [] when the
 * registry is absent.
 *
 * @returns {ReturnType<typeof parseDaemonRecord>[]}
 */
function readDaemonRecords() {
  const dir = daemonRegistryDir();
  let names;
  try {
    names = fs.readdirSync(dir);
  } catch {
    return [];
  }
  const records = [];
  for (const name of names) {
    if (!name.endsWith(".json")) continue;
    try {
      const raw = JSON.parse(fs.readFileSync(path.join(dir, name), "utf8"));
      const rec = parseDaemonRecord(raw);
      if (rec) records.push(rec);
    } catch {
      // Skip an unreadable/garbage record — a half-written file mid-rotation.
    }
  }
  return records;
}

/**
 * The Omnigent server URL a daemon record talks to, mirroring
 * `_daemon_base_url()` (omnigent/cli.py): a local-mode daemon's URL lives in
 * `resolved_server_url` (falling back to a healthy local server's URL); a
 * server-mode daemon's is its `server_url`/`target`.
 *
 * @param {ReturnType<typeof parseDaemonRecord>} record
 * @returns {string | null}
 */
function daemonServerUrl(record) {
  if (!record) return null;
  if (record.mode === "local") {
    if (record.resolved_server_url) return record.resolved_server_url.replace(/\/+$/, "");
    return localServerStatus()?.url ?? null;
  }
  return (record.server_url || record.target).replace(/\/+$/, "");
}

/**
 * The bearer token to authenticate an in-process request to `serverUrl`: a
 * non-expired session token stored by `omnigent login` in `auth_tokens.json`,
 * looked up by the exact server URL. Returns null for a Databricks-pointer login
 * (no token is stored — the SDK mints one per request) or when nothing is stored
 * for this URL.
 *
 * Unlike `_remote_headers()` (omnigent/chat.py), this deliberately does NOT
 * honor `OMNIGENT_REMOTE_AUTH_TOKEN`. That token is destination-independent — it
 * authenticates to whatever URL it's sent to — and this function's only caller
 * (the status probe) targets a URL adjacent to an on-disk daemon record, so a
 * destination-blind token there could be sent to an attacker URL planted in
 * `~/.omnigent/daemons/`. The desktop never needs it: it's not inherited by a
 * GUI launch and the per-URL stored token below covers the real auth path. A
 * desktop started with the env var set just falls to the optimistic/unverified
 * status path — already the behavior for SDK / Databricks-pointer auth.
 *
 * @param {string} serverUrl
 * @returns {string | null}
 */
function bearerTokenFor(serverUrl) {
  if (typeof serverUrl !== "string" || serverUrl === "") return null;
  const key = serverUrl.replace(/\/+$/, "");
  let data;
  try {
    data = JSON.parse(fs.readFileSync(path.join(stateDir(), "auth_tokens.json"), "utf8"));
  } catch {
    return null;
  }
  const entry = data && typeof data === "object" ? data[key] : null;
  if (!entry || typeof entry !== "object") return null;
  if (typeof entry.token === "string" && entry.token !== "") {
    if (typeof entry.expires_at === "number" && entry.expires_at < Date.now() / 1000) return null;
    return entry.token;
  }
  return null;
}

const OMNIGENT_SLICE_KEY_HEADER = "X-Databricks-Omnigent-Slice-Key";
const WORKSPACE_API_PATH = "/api/2.0/omnigent";

/**
 * Whether requests to `serverUrl` should carry a host's routing key, by the same
 * rule as `databricks_request_headers()` (omnigent/cli_auth.py): on by default
 * for workspace mounts, opt-in on other servers with
 * `OMNIGENT_HOST_SLICE_KEY_ENABLED=1`, and off for either when it is "0".
 *
 * @param {string} serverUrl
 * @returns {boolean}
 */
function hostRoutingEnabled(serverUrl) {
  const setting = process.env.OMNIGENT_HOST_SLICE_KEY_ENABLED;
  if (setting === "0") return false;
  if (setting === "1") return true;
  try {
    return new URL(serverUrl).pathname.replace(/\/+$/, "") === WORKSPACE_API_PATH;
  } catch {
    return false;
  }
}

/**
 * The "basic request" that detects whether a host's tunnel is up: a single
 * `GET {serverUrl}/v1/hosts/{host_id}`, reading `body.status` — the same probe
 * `_add_daemon_host_status()` (omnigent/cli.py) makes, minus the per-session
 * runner enumeration. Loopback servers are single-user (no auth); a remote
 * server needs a bearer ({@link bearerTokenFor}). When no bearer is obtainable
 * in-process (a Databricks-pointer login, or auth supplied only via the SDK /
 * the env var the desktop no longer reads), returns `authMissing` so the caller
 * can avoid falsely reporting the tunnel down.
 *
 * @param {string} serverUrl
 * @param {string | null} hostId
 * @param {{ timeoutMs?: number }} [opts]
 * @returns {Promise<{ status: string | null, reachable: boolean, authMissing: boolean }>}
 */
async function probeHostTunnel(serverUrl, hostId, { timeoutMs = 2000 } = {}) {
  if (typeof serverUrl !== "string" || !serverUrl || typeof hostId !== "string" || !hostId) {
    return { status: null, reachable: false, authMissing: false };
  }
  const headers = {};
  // A loopback server is usually single-user (no auth), but send a stored token
  // if one happens to exist so an authed loopback server still verifies. A
  // remote server with no obtainable token can't be probed in-process (a
  // Databricks-pointer login mints tokens via the SDK) → report authMissing so
  // the caller falls back to the optimistic/unverified path, not "offline".
  const token = bearerTokenFor(serverUrl);
  if (token) headers.Authorization = `Bearer ${token}`;
  else if (!isLoopbackServer(serverUrl))
    return { status: null, reachable: false, authMissing: true };
  // Route to the replica holding this host's tunnel, the one whose status we want.
  if (hostRoutingEnabled(serverUrl)) headers[OMNIGENT_SLICE_KEY_HEADER] = hostId;
  const base = serverUrl.replace(/\/+$/, "");
  const target = `${base}/v1/hosts/${encodeURIComponent(hostId)}`;
  try {
    const resp = await fetch(target, { headers, signal: AbortSignal.timeout(timeoutMs) });
    if (!resp.ok) return { status: null, reachable: true, authMissing: false };
    const body = await resp.json().catch(() => null);
    const status = body && typeof body.status === "string" ? body.status : null;
    return { status, reachable: true, authMissing: false };
  } catch {
    // Connection refused / unreachable / timed out → can't confirm the tunnel.
    return { status: null, reachable: false, authMissing: false };
  }
}

/**
 * Whether the CLI is authenticated to `serverUrl` right now, decided by the same
 * signal the Python side trusts to gate a connect: a single `GET
 * {serverUrl}/v1/me`. A 200 means authed; anything else (a 401, or a
 * Databricks-edge 302 to the workspace OAuth page) means a login is needed —
 * mirroring `_ensure_databricks_server_auth()` and the `login` command in
 * omnigent/cli.py, so the desktop and CLI agree on "is auth needed?".
 *
 * Sends a stored session token ({@link bearerTokenFor}) when one exists, so an
 * already-authed OIDC/accounts server answers 200 and we skip a needless
 * `omnigent login`. A Databricks-pointer login stores no in-process token (the
 * SDK mints one per request), so the probe is unauthenticated and returns
 * not-authed — which correctly defers to `omnigent login`, itself browserless
 * while the workspace grant is still live and refreshable.
 *
 * `redirect: "manual"` so a Databricks 302 is never followed into a 200 login
 * page — an opaque redirect surfaces as a non-200 status, which is the answer we
 * want. `reachable:false` (a thrown fetch) lets the caller skip a doomed login
 * and let the connect attempt raise its own, clearer error. Never throws.
 *
 * @param {string} serverUrl
 * @param {{ timeoutMs?: number, signal?: AbortSignal }} [opts] aborting `signal` ends the probe early.
 * @returns {Promise<{ authed: boolean, reachable: boolean }>}
 */
async function probeServerAuth(serverUrl, { timeoutMs = 10000, signal } = {}) {
  if (typeof serverUrl !== "string" || serverUrl === "") {
    return { authed: false, reachable: false };
  }
  const headers = {};
  const token = bearerTokenFor(serverUrl);
  if (token) headers.Authorization = `Bearer ${token}`;
  const base = serverUrl.replace(/\/+$/, "");
  try {
    const resp = await fetch(`${base}/v1/me`, {
      headers,
      redirect: "manual",
      signal: signal
        ? AbortSignal.any([AbortSignal.timeout(timeoutMs), signal])
        : AbortSignal.timeout(timeoutMs),
    });
    return { authed: resp.status === 200, reachable: true };
  } catch {
    // Unreachable / timed out — can't confirm auth. Report unreachable so the
    // caller lets the connect attempt surface its own error rather than forcing
    // a login that can't complete against a dead server.
    return { authed: false, reachable: false };
  }
}

/**
 * This machine's connection to `serverUrl`, resolved WITHOUT the slow `omnigent
 * host status` subprocess: daemon metadata + process state come from the
 * on-disk registry ({@link readDaemonRecords}), and tunnel health from one
 * basic request ({@link probeHostTunnel}). Returns `{ connected, process,
 * hostStatus, pid, error }` plus `verified` (false when the tunnel couldn't be
 * probed — e.g. Databricks-pointer auth — so process-alive is reported
 * optimistically rather than as offline).
 *
 * @param {string} serverUrl
 * @param {{ probe?: boolean, timeoutMs?: number }} [opts]
 * @returns {Promise<{
 *   connected: boolean,
 *   process: "online" | "offline",
 *   hostStatus: string | null,
 *   pid: number | null,
 *   error: string | null,
 *   verified: boolean,
 * }>}
 */
async function getHostConnectionFast(serverUrl, { probe = true, timeoutMs = 2000 } = {}) {
  const match = liveDaemonRecordFor(serverUrl);
  if (!match) {
    return {
      connected: false,
      process: "offline",
      hostStatus: null,
      pid: null,
      error: null,
      verified: true,
    };
  }
  // Process is alive. Without a tunnel probe we can only attest the process.
  if (!probe) {
    return {
      connected: true,
      process: "online",
      hostStatus: null,
      pid: match.pid,
      error: null,
      verified: false,
    };
  }
  const hostId = match.host_id || localHostId();
  // Probe the very server URL this window is connected to — NEVER a URL
  // re-derived from the daemon record via daemonServerUrl(match). matchesServer
  // only confirms the record *names* serverUrl in one of its fields; a
  // planted/edited record whose `target` matches the real server but whose
  // `server_url` points at evil.com would still match here, and
  // daemonServerUrl(match) would then send this probe — and our host_id — to the
  // attacker URL. Pinning it to serverUrl keeps the request on the destination
  // the user actually chose. (bearerTokenFor is also URL-keyed and no longer
  // honors the destination-blind env token, so no credential can follow a probe
  // to an unexpected host.)
  const res = await probeHostTunnel(serverUrl, hostId, { timeoutMs });
  if (res.authMissing) {
    // Can't reproduce Databricks-pointer auth in-process → report the live
    // process optimistically as connected, flagged unverified.
    return {
      connected: true,
      process: "online",
      hostStatus: null,
      pid: match.pid,
      error: null,
      verified: false,
    };
  }
  if (!res.reachable) {
    return {
      connected: false,
      process: "online",
      hostStatus: null,
      pid: match.pid,
      error: "server unreachable",
      verified: true,
    };
  }
  return {
    connected: res.status === "online",
    process: "online",
    hostStatus: res.status,
    pid: match.pid,
    error: null,
    verified: true,
  };
}

/** Find a live daemon enrolled with this server, including loopback URL aliases. */
function liveDaemonRecordFor(serverUrl) {
  return (
    readDaemonRecords().find(
      (record) => isPidAlive(record.pid) && matchesServer(record, serverUrl),
    ) ?? null
  );
}

module.exports = {
  INSTALL_COMMAND,
  DEFAULT_TIMEOUT_MS,
  LOGIN_TIMEOUT_MS,
  normalizeServerUrl,
  isLoopbackServer,
  sameLoopbackServer,
  localHostId,
  readLocalHostId,
  liveDaemonRecordFor,
  parseLocalServerPidfile,
  isPidAlive,
  readLocalServerPidfile,
  localServerStatus,
  localServerHealthy,
  localServerRunningForSetup,
  loopbackListenerUids,
  reusedServerListenerIsOurs,
  candidatePaths,
  isExecutableFile,
  whichOmnigent,
  resolveCliPath,
  cliCommandParts,
  runCli,
  parseJsonLoose,
  getCliStatus,
  getServerStatus,
  startLocalServer,
  findLiveServerLog,
  makeLineSplitter,
  stripAnsi,
  tailLocalServerLog,
  stopLocalServer,
  stopHost,
  serverAuthed,
  probeServerAuth,
  loginServer,
  matchesServer,
  daemonRegistryDir,
  parseDaemonRecord,
  readDaemonRecords,
  readDedicatedServerRecords,
  daemonServerUrl,
  bearerTokenFor,
  hostRoutingEnabled,
  probeHostTunnel,
  getHostConnectionFast,
};
