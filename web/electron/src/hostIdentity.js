"use strict";

const https = require("node:https");
const os = require("node:os");
const { performance } = require("node:perf_hooks");
const { canonicalOwnAddress: canonicalIpAddress, isLoopbackName } = require("./browserUrlPolicy");

const SESSION_HOST_PROTOCOL = 1;
const SSH_PREVIEW_PROTOCOL = 1;
const TRUSTED_REMOTE_PREVIEW_PROTOCOL = 1;

/** Local previews remain bound to the session host that received the permission. */
function hasHostLocalAccess(context) {
  return (
    context?.hostIsThisMachine === true ||
    context?.hostIsSshPreview === true ||
    context?.hostIsTrustedRemotePreview === true
  );
}

/** Return whether the host is this machine and its live daemon serves the server.
 * Records without host_id are accepted; host-ID equality routes, enrollment authenticates. */
function isHostThisMachine({ hostId, serverUrl }, cli = require("./omnigent_cli")) {
  if (!hostId || hostId !== cli.readLocalHostId()) return false;
  const record = cli.liveDaemonRecordFor(serverUrl);
  if (record === null || record === undefined) return false;
  const recordHostId = record.host_id?.replace(/^host_/, "");
  return !recordHostId || recordHostId === hostId;
}

/** Cache local identity/enrollment checks for at most one second per host/server pair. */
function createHostThisMachineChecker({ cli, now = () => performance.now() } = {}) {
  const snapshots = new Map();
  return ({ hostId, serverUrl }) => {
    if (!hostId) return false;
    const timestamp = now();
    const key = JSON.stringify([hostId, serverUrl]);
    const cached = snapshots.get(key);
    if (cached && timestamp < cached.expiresAt) return cached.eligible;
    for (const [cachedKey, snapshot] of snapshots) {
      if (timestamp >= snapshot.expiresAt) snapshots.delete(cachedKey);
    }
    const eligible = isHostThisMachine({ hostId, serverUrl }, cli);
    snapshots.set(key, { eligible, expiresAt: timestamp + 1000 });
    return eligible;
  };
}

/** The port of a loopback http(s) URL, or null for any other URL. */
function loopbackServerPort(serverUrl) {
  if (typeof serverUrl !== "string" || !URL.canParse(serverUrl)) return null;
  const parsed = new URL(serverUrl);
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
  if (!isLoopbackName(parsed.hostname)) return null;
  if (parsed.port !== "") return Number(parsed.port);
  return parsed.protocol === "https:" ? 443 : 80;
}

// A server bound to ::1 alone is invisible on 127.0.0.1, so both loopback families are probed.
const LOOPBACK_PROBE_HOSTS = ["127.0.0.1", "[::1]"];
const PROBE_TIMEOUT_MS = 1000;
const MAX_PROBE_TIMEOUT_MS = 8000;
const REPROBE_INTERVAL_MS = 5000;
const UNDETERMINED_RETRY_MS = 500;
// A family whose address can't host a listener refuses as surely as a closed port.
const REFUSED_CODES = new Set(["ECONNREFUSED", "EADDRNOTAVAIL", "EAFNOSUPPORT"]);
const MAX_TLS_PROBE_BODY_BYTES = 64 * 1024;

function isProbeTimeout(err) {
  return (
    err?.name === "TimeoutError" ||
    err?.name === "AbortError" ||
    err?.cause?.name === "TimeoutError" ||
    err?.cause?.code === "UND_ERR_CONNECT_TIMEOUT"
  );
}

/**
 * GET `url` over TLS, answering like `fetch`. The certificate is validated as usual, so a
 * listener with a self-signed certificate rejects the request with a certificate error. Its
 * manifest can't be read then, so the probe can't tell what it is.
 */
function fetchOverTls(url, { signal }) {
  return new Promise((resolve, reject) => {
    const request = https.get(url, { signal }, (res) => {
      const chunks = [];
      let size = 0;
      res.on("data", (chunk) => {
        size += chunk.length;
        if (size > MAX_TLS_PROBE_BODY_BYTES) {
          request.destroy();
          resolve({ ok: false, headers: { get: () => null }, json: async () => null });
          return;
        }
        chunks.push(chunk);
      });
      res.on("end", () => {
        const text = Buffer.concat(chunks).toString("utf8");
        resolve({
          ok: res.statusCode >= 200 && res.statusCode < 300,
          headers: { get: (name) => res.headers[name.toLowerCase()] ?? null },
          json: async () => JSON.parse(text),
        });
      });
      res.on("error", reject);
    });
    request.on("error", reject);
  });
}

/** Probe one loopback family: true (Omnigent answers), false (nothing Omnigent), or null (unknown). */
async function probeLoopbackHost(host, port, { fetchImpl, tlsFetchImpl, timeoutMs }) {
  const target = `${host}:${port}/.well-known/omnigent.json`;
  let response;
  let overTls = false;
  try {
    response = await fetchImpl(`http://${target}`, {
      redirect: "manual",
      signal: AbortSignal.timeout(timeoutMs),
    });
  } catch (err) {
    if (REFUSED_CODES.has(err?.cause?.code)) return false;
    if (isProbeTimeout(err)) return null;
    // A listener that drops a plain HTTP request may speak only TLS, which an Omnigent server
    // never does; asking it over TLS lets such a dev server be told apart.
    try {
      response = await tlsFetchImpl(`https://${target}`, {
        signal: AbortSignal.timeout(timeoutMs),
      });
      overTls = true;
    } catch {
      // A certificate error included: the manifest went unread, so the listener stays unknown.
      return null;
    }
  }
  // A plain-HTTP listener without a manifest may be an Omnigent server older than the manifest
  // route, so only a TLS answer (which no Omnigent server gives) proves the port is something else.
  const notAManifest = !overTls;
  if (
    !response.ok ||
    !(response.headers.get("content-type") ?? "").toLowerCase().includes("json")
  ) {
    return notAManifest;
  }
  try {
    const body = await response.json();
    return typeof body?.manifest_version === "number" || notAManifest;
  } catch {
    return notAManifest;
  }
}

/**
 * Whether an Omnigent server may be answering on loopback `port` over IPv4 or IPv6.
 * True if either family serves an `/.well-known/omnigent.json` manifest with a numeric
 * `manifest_version`, or answers plain HTTP without one: an Omnigent server older than the
 * manifest route answers that way. False only when every family refuses the connection or the
 * listener speaks only TLS, which no Omnigent server does. Null when the probe could not tell
 * (a timeout, a TLS certificate that fails validation, or another error).
 *
 * @param {number} port
 * @param {{ fetchImpl?: typeof fetch, tlsFetchImpl?: typeof fetch, timeoutMs?: number }} [options]
 * @returns {Promise<boolean | null>}
 */
async function probeOmnigentServer(
  port,
  { fetchImpl = fetch, tlsFetchImpl = fetchOverTls, timeoutMs = PROBE_TIMEOUT_MS } = {},
) {
  const answers = await Promise.all(
    LOOPBACK_PROBE_HOSTS.map((host) =>
      probeLoopbackHost(host, port, { fetchImpl, tlsFetchImpl, timeoutMs }),
    ),
  );
  if (answers.includes(true)) return true;
  return answers.includes(null) ? null : false;
}

/**
 * Reader for the ports of the desktop's own Omnigent servers that agent browser views must not
 * open, as a Map of port to where it was found: the loopback servers that windows are pinned to,
 * the background local server's pidfile port, the loopback servers of live host daemons, and
 * live dedicated servers' ports. Local state is read at most once per `ttlMs`.
 *
 * A port leaves the set once an identity probe shows no Omnigent server can be on it: nothing
 * listens there, or the listener speaks only TLS. A plain-HTTP dev server on a port that local
 * state still names stays refused, because it can't be told apart from an older Omnigent server.
 * A port not yet probed, or whose probe could not tell, stays refused. Each port is probed again
 * after five seconds. A probe that could not tell is retried after half a second with twice the timeout, up to eight
 * seconds, so a slow server is told apart without waiting out the interval at the same timeout.
 *
 * @param {{ serverUrls?: () => Iterable<string | null | undefined>, readPidfile?: () => ({ port: number } | null),
 *   cli?: any, now?: () => number, ttlMs?: number,
 *   probe?: (port: number, options: { timeoutMs: number }) => Promise<boolean | null> }} [options]
 * @returns {() => Map<number, string>} each port and the source it was found in
 */
function createOmnigentPortsReader({
  serverUrls = () => [],
  readPidfile = () => null,
  cli = require("./omnigent_cli"),
  now = () => performance.now(),
  ttlMs = 1000,
  probe = probeOmnigentServer,
} = {}) {
  let cached = { ports: [], expiresAt: -Infinity };
  // port -> { omnigent: boolean | null, nextAt: number, inFlight: boolean, timeoutMs: number }
  const probes = new Map();
  const localPorts = () => {
    const timestamp = now();
    if (timestamp < cached.expiresAt) return cached.ports;
    const ports = [];
    try {
      const pidfile = readPidfile();
      if (pidfile && Number.isInteger(pidfile.port) && pidfile.port > 0) {
        ports.push([pidfile.port, "local server pidfile"]);
      }
      for (const record of cli.readDaemonRecords()) {
        if (!cli.isPidAlive(record.pid)) continue;
        const port = loopbackServerPort(cli.daemonServerUrl(record));
        if (port !== null) ports.push([port, `host daemon pid ${record.pid}`]);
      }
      for (const record of cli.readDedicatedServerRecords()) {
        if (cli.isPidAlive(record.pid))
          ports.push([record.port, `dedicated server pid ${record.pid}`]);
      }
    } catch {
      // Unreadable local state: keep the window-derived ports below.
    }
    cached = { ports, expiresAt: timestamp + ttlMs };
    return ports;
  };
  const confirmedAbsent = (port) => {
    const timestamp = now();
    let state = probes.get(port);
    if (!state) {
      state = { omnigent: null, nextAt: -Infinity, inFlight: false, timeoutMs: PROBE_TIMEOUT_MS };
      probes.set(port, state);
    }
    if (!state.inFlight && timestamp >= state.nextAt) {
      state.inFlight = true;
      Promise.resolve()
        .then(() => probe(port, { timeoutMs: state.timeoutMs }))
        .catch(() => null)
        .then((omnigent) => {
          state.omnigent = omnigent;
          const retrySooner = omnigent === null && state.timeoutMs < MAX_PROBE_TIMEOUT_MS;
          if (retrySooner) {
            state.timeoutMs = Math.min(state.timeoutMs * 2, MAX_PROBE_TIMEOUT_MS);
          } else if (omnigent !== null) {
            state.timeoutMs = PROBE_TIMEOUT_MS;
          }
          state.nextAt = now() + (retrySooner ? UNDETERMINED_RETRY_MS : REPROBE_INTERVAL_MS);
          state.inFlight = false;
        });
    }
    return state.omnigent === false;
  };
  return () => {
    const ports = new Map();
    for (const [port, source] of localPorts()) {
      if (!ports.has(port)) ports.set(port, source);
    }
    for (const serverUrl of serverUrls()) {
      const port = loopbackServerPort(serverUrl);
      if (port !== null && !ports.has(port)) ports.set(port, "open window");
    }
    for (const port of [...ports.keys()]) {
      if (confirmedAbsent(port)) ports.delete(port);
    }
    return ports;
  };
}

/**
 * An address as the URL policy compares it: lower case, no brackets or zone, and an IP in the
 * policy's canonical form, so an IPv4-mapped IPv6 address matches its IPv4 whether it is written
 * dotted (`::ffff:203.0.113.7`) or in the hex form the URL parser produces (`::ffff:cb00:7107`).
 * A NAT64 address (`64:ff9b::cb00:7107`) matches its embedded IPv4 too.
 */
function canonicalOwnAddress(address) {
  const value = String(address)
    .toLowerCase()
    .replace(/^\[|\]$/g, "")
    .replace(/%.*$/, "");
  return canonicalIpAddress(value) ?? value;
}

/**
 * Reader for this machine's own interface addresses, which agent browser views must not open:
 * a single-user server bound to a non-loopback interface admits a same-origin page there as
 * it does on loopback. Read again at most every five seconds.
 *
 * @param {{ interfaces?: () => NodeJS.Dict<os.NetworkInterfaceInfo[]>, now?: () => number }} [options]
 * @returns {() => { has(address: string): boolean }}
 */
function createOwnAddressesReader({
  interfaces = () => os.networkInterfaces(),
  now = () => performance.now(),
} = {}) {
  let cached = { addresses: new Set(), expiresAt: -Infinity };
  const current = () => {
    const timestamp = now();
    if (timestamp < cached.expiresAt) return cached.addresses;
    let addresses = cached.addresses;
    try {
      const fresh = new Set();
      for (const entries of Object.values(interfaces())) {
        // Loopback interfaces are already handled as localhost.
        for (const entry of entries ?? []) {
          if (!entry.internal) fresh.add(canonicalOwnAddress(entry.address));
        }
      }
      addresses = fresh;
    } catch {
      // A failed read keeps the last good set: an empty one would let own addresses through.
    }
    cached = { addresses, expiresAt: timestamp + 5000 };
    return addresses;
  };
  const view = { has: (address) => current().has(canonicalOwnAddress(address)) };
  return () => view;
}

module.exports = {
  createHostThisMachineChecker,
  createOmnigentPortsReader,
  createOwnAddressesReader,
  probeOmnigentServer,
  isHostThisMachine,
  SESSION_HOST_PROTOCOL,
  SSH_PREVIEW_PROTOCOL,
  TRUSTED_REMOTE_PREVIEW_PROTOCOL,
  hasHostLocalAccess,
};
