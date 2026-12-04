"use strict";

// Desktop-side port forwards for a session's sandbox.
//
// One forward binds a loopback listener on this machine and, for each
// accepted TCP connection, opens one relay WebSocket to the server route
// shipped in PR #15910 (`WS /v1/sessions/{id}/resources/ports/{port}/
// connect`), which dials 127.0.0.1:{port} on the session runner's host.
// The server authorizes every relay open (owner or direct EDIT / MANAGE);
// this module only moves bytes and owns the local listener lifecycle.
//
// Auth: the relay route is Bearer-only, and the renderer holds no Bearer
// token — its sign-in is the `__Host-ap_session` / `ap_session` cookie,
// whose value IS the same HS256 JWT the server accepts as a Bearer token.
// The main process reads that cookie from the window's own cookie jar
// (via the injected `getBearerToken`) and presents it as the Bearer
// token, with the internal `omnigent://internal` Origin the server
// route requires. When no cookie exists (single-user local runtimes and
// header/proxy deployments, where the server falls back to the local user
// or the proxy's identity header), a fixed placeholder Bearer value is
// sent: the route only requires a non-empty Bearer header there, and
// identity comes from the local fallback / proxy, not the token.
//
// Discovery: the server's `GET /v1/sessions/{id}/resources/ports` route
// lists the loopback TCP ports listening in the session's sandbox (see
// `listListeningPorts` below), so the panel can offer a Forward button
// per discovered port instead of only user-entered ports. Discovery sees
// only TCP LISTEN sockets in the runner's network namespace — it cannot
// name the process behind a port, cannot see UDP, and is empty where the
// runner has no `/proc/net`. The probe on start still tells the panel
// whether anything is listening yet (4407): the listener stays up
// either way, so a dev server started after the forward still works —
// each new connection re-dials the sandbox loopback.

const net = require("node:net");

/** Sentinel Origin the server route requires from non-browser clients. */
const INTERNAL_ORIGIN = "omnigent://internal";
/** Bearer value when no session cookie exists (see the header comment). */
const NO_COOKIE_BEARER = "omnigent-desktop";
/** How far above the requested port a busy-port remap may climb. */
const MAX_REMAP_ATTEMPTS = 100;
/** How long the start probe waits for the relay to answer. */
const PROBE_TIMEOUT_MS = 15_000;
/** Cap on bytes buffered while a relay WebSocket is still opening. */
const MAX_PENDING_BYTES = 1_048_576;

/**
 * User-facing message for a relay WebSocket close.
 *
 * @param {number | undefined} code WebSocket close code, if any.
 * @param {string | undefined} reason Close reason from the server, if any.
 * @returns {string} Message safe to show in the Ports panel.
 */
function portForwardCloseMessage(code, reason) {
  switch (code) {
    case 4406:
      return "That port can't be forwarded from this sandbox.";
    case 4407:
      return "Nothing is listening on that port in this sandbox yet. Start the dev server, then try again.";
    case 4403:
      return "The server refused this forward. Update the desktop app and try again.";
    case 1008:
      return "You're not allowed to forward a port on this session. Check that you're signed in and own it, or have edit access.";
    case 1013:
      return "The session's runner isn't reachable right now. Try again in a moment.";
    case 4500:
      return "The server can't relay ports right now. Try again in a moment.";
    default:
      return reason ? `The forward closed: ${reason}` : "The forward closed unexpectedly.";
  }
}

/** Whether a port number may be forwarded at all. */
function isValidPort(port) {
  return Number.isInteger(port) && port >= 1 && port <= 65535;
}

/**
 * Check a relay URL the renderer built, before the main process dials it.
 * The renderer is not trusted to pick the destination: the URL must be a
 * WebSocket URL on this window's server whose path is exactly this
 * session's port-forward route (a base-path prefix is allowed).
 *
 * @throws {Error} When the URL is not this forward's relay URL.
 */
function validateRelayUrl(relayUrl, serverUrl, sessionId, remotePort) {
  let parsed;
  let server;
  try {
    parsed = new URL(relayUrl);
    server = new URL(serverUrl);
  } catch {
    throw new Error("That forward URL isn't valid.");
  }
  if (parsed.protocol !== "ws:" && parsed.protocol !== "wss:") {
    throw new Error("That forward URL isn't a WebSocket URL.");
  }
  // Origins never match across schemes (`wss://` vs `https://`), so compare
  // the host and require the WebSocket scheme to match the server's.
  const expectedProtocol = server.protocol === "https:" ? "wss:" : "ws:";
  if (parsed.protocol !== expectedProtocol || parsed.host !== server.host) {
    throw new Error("That forward URL isn't on this window's server.");
  }
  const expected = `/v1/sessions/${encodeURIComponent(sessionId)}/resources/ports/${remotePort}/connect`;
  if (!parsed.pathname.endsWith(expected)) {
    throw new Error("That forward URL isn't this session's port-forward route.");
  }
}

/**
 * @param {{
 *   createServer?: typeof net.createServer,
 *   WebSocket?: typeof WebSocket,
 *   getBearerToken?: (serverUrl: string) => Promise<string | null>,
 *   fetch?: typeof fetch,
 *   now?: () => number,
 *   probeTimeoutMs?: number,
 * }} [deps]
 */
function createPortForwards(deps = {}) {
  const createServer = deps.createServer ?? net.createServer;
  const WebSocketCtor = deps.WebSocket ?? require("ws");
  const getBearerToken = deps.getBearerToken ?? (async () => null);
  const fetchImpl = deps.fetch ?? globalThis.fetch;
  const now = deps.now ?? (() => Date.now());
  const probeTimeoutMs = deps.probeTimeoutMs ?? PROBE_TIMEOUT_MS;

  /** @type {Map<string, any>} */
  const forwards = new Map();
  /** @type {Set<(forwards: any[]) => void>} */
  const listeners = new Set();
  let nextId = 1;

  function snapshot(forward) {
    return {
      id: forward.id,
      sessionId: forward.sessionId,
      hostId: forward.hostId,
      remotePort: forward.remotePort,
      localPort: forward.localPort,
      status: forward.status,
      listening: forward.listening,
      error: forward.error,
      connections: forward.connections,
      startedAt: forward.startedAt,
    };
  }

  function list() {
    return [...forwards.values()].map(snapshot);
  }

  function emit() {
    const current = list();
    for (const listener of listeners) listener(current);
  }

  function onChanged(listener) {
    listeners.add(listener);
    return () => {
      listeners.delete(listener);
    };
  }

  function setError(forward, message) {
    forward.error = message;
    forward.status = "error";
    emit();
  }

  async function openRelay(forward, relayUrl) {
    const token = await getBearerToken(forward.serverUrl);
    const ws = new WebSocketCtor(relayUrl, {
      headers: {
        Authorization: `Bearer ${token ?? NO_COOKIE_BEARER}`,
        Origin: INTERNAL_ORIGIN,
      },
    });
    return ws;
  }

  /**
   * Open one relay WebSocket and report what it says. A 4407 close means
   * the port is forwardable but nothing listens yet — not a failure.
   *
   * @returns {Promise<{ listening: boolean }>}
   * @throws {Error} On auth, denial, or runner-unavailable closes.
   */
  async function probeRelay(forward, relayUrl) {
    const ws = await openRelay(forward, relayUrl);
    try {
      return await new Promise((resolve, reject) => {
        const timer = setTimeout(() => {
          ws.close();
          reject(new Error("The server didn't answer the forward probe in time."));
        }, probeTimeoutMs);
        timer.unref?.();
        const onOpen = () => {
          clearTimeout(timer);
          ws.removeListener("close", onClose);
          ws.removeListener("error", onError);
          ws.close();
          resolve({ listening: true });
        };
        const onClose = (code, reason) => {
          clearTimeout(timer);
          const reasonText = Buffer.isBuffer(reason)
            ? reason.toString("utf8")
            : String(reason ?? "");
          if (code === 4407) resolve({ listening: false });
          else reject(new Error(portForwardCloseMessage(code, reasonText || undefined)));
        };
        const onError = (error) => {
          clearTimeout(timer);
          reject(new Error(`Couldn't reach the server: ${error.message}`));
        };
        ws.once("open", onOpen);
        ws.once("close", onClose);
        ws.once("error", onError);
      });
    } catch (error) {
      try {
        ws.close();
      } catch {
        /* already closed */
      }
      throw error;
    }
  }

  /** Bind 127.0.0.1 at the requested port, remapping up while busy. */
  async function bindListener(forward, onConnection) {
    for (let attempt = 0; attempt <= MAX_REMAP_ATTEMPTS; attempt += 1) {
      const port = forward.remotePort + attempt;
      const server = createServer(onConnection);
      try {
        // oxlint-disable-next-line no-await-in-loop -- Ports are tried in order; one at a time.
        await new Promise((resolve, reject) => {
          server.once("error", reject);
          server.listen(port, "127.0.0.1", () => {
            server.removeListener("error", reject);
            resolve();
          });
        });
        forward.localPort = port;
        return server;
      } catch (error) {
        if (error?.code !== "EADDRINUSE") throw error;
      }
    }
    throw new Error(
      `Ports ${forward.remotePort}–${forward.remotePort + MAX_REMAP_ATTEMPTS} are all busy on this computer.`,
    );
  }

  /** Pipe one accepted TCP connection through one relay WebSocket. */
  async function pumpConnection(forward, relayUrl, socket) {
    forward.connections += 1;
    emit();
    let ws = null;
    // Bytes the client sends before the relay WebSocket opens: a browser
    // or curl sends its request immediately on connect, while the relay
    // is still opening, so hold them and flush in order on open instead
    // of dropping the first chunk. Bounded, so a relay that never opens
    // cannot grow this without limit.
    let pending = [];
    let pendingBytes = 0;
    let relayOpen = false;
    const cleanup = () => {
      pending = [];
      pendingBytes = 0;
      forward.connections = Math.max(0, forward.connections - 1);
      try {
        socket.destroy();
      } catch {
        /* already closed */
      }
      try {
        ws?.close();
      } catch {
        /* already closed */
      }
      emit();
    };
    try {
      ws = await openRelay(forward, relayUrl);
    } catch (error) {
      setError(forward, `Couldn't reach the server: ${error.message}`);
      socket.destroy();
      forward.connections = Math.max(0, forward.connections - 1);
      emit();
      return;
    }
    ws.on("open", () => {
      relayOpen = true;
      forward.listening = true;
      forward.error = null;
      if (forward.status === "error") forward.status = "active";
      for (const chunk of pending.splice(0)) {
        try {
          ws.send(chunk);
        } catch {
          cleanup();
          return;
        }
      }
      pendingBytes = 0;
      emit();
    });
    ws.on("message", (data) => {
      socket.write(Buffer.isBuffer(data) ? data : Buffer.from(data));
    });
    ws.on("close", (code, reason) => {
      const reasonText = Buffer.isBuffer(reason) ? reason.toString("utf8") : String(reason ?? "");
      if (code === 4407) {
        forward.listening = false;
        forward.error = portForwardCloseMessage(code, reasonText || undefined);
      } else if (code !== 1000 && code !== 1005) {
        forward.error = portForwardCloseMessage(code, reasonText || undefined);
      }
      cleanup();
    });
    ws.on("error", () => {
      // The close handler reports it; an error without a close still ends the pump.
      cleanup();
    });
    socket.on("data", (data) => {
      if (relayOpen && ws?.readyState === 1) {
        try {
          ws.send(data);
        } catch {
          cleanup();
        }
        return;
      }
      if (ws?.readyState === 3) {
        socket.destroy();
        return;
      }
      pendingBytes += data.length;
      if (pendingBytes > MAX_PENDING_BYTES) {
        cleanup();
        return;
      }
      pending.push(data);
    });
    socket.on("close", cleanup);
    socket.on("error", cleanup);
  }

  /**
   * Start forwarding a sandbox loopback port to this machine.
   *
   * @param {{
   *   scope: string, sessionId: string, hostId: string,
   *   remotePort: number, relayUrl: string, serverUrl: string,
   * }} args
   * @returns {Promise<any>} The forward's snapshot.
   * @throws {Error} On an invalid port/URL, a denied probe, or no free local port.
   */
  async function start(args) {
    const { scope, sessionId, hostId, remotePort, relayUrl, serverUrl } = args;
    if (typeof sessionId !== "string" || !sessionId) {
      throw new Error("A session is required to forward a port.");
    }
    if (!isValidPort(remotePort)) {
      throw new Error("Enter a port between 1 and 65535.");
    }
    validateRelayUrl(relayUrl, serverUrl, sessionId, remotePort);
    for (const existing of forwards.values()) {
      if (
        existing.scope === scope &&
        existing.sessionId === sessionId &&
        existing.remotePort === remotePort
      ) {
        return snapshot(existing);
      }
    }
    const forward = {
      id: `pf-${nextId}`,
      scope,
      sessionId,
      hostId,
      remotePort,
      localPort: remotePort,
      serverUrl,
      status: "starting",
      listening: false,
      error: null,
      connections: 0,
      startedAt: now(),
      server: null,
      sockets: new Set(),
    };
    nextId += 1;
    // Probe first so a denied / signed-out start fails before a listener
    // is bound; a 4407 probe still starts — the dev server may come later.
    const probe = await probeRelay(forward, relayUrl);
    forward.listening = probe.listening;
    if (!probe.listening) {
      forward.error = portForwardCloseMessage(4407);
    }
    forward.server = await bindListener(forward, (socket) => {
      forward.sockets.add(socket);
      socket.on("close", () => forward.sockets.delete(socket));
      void pumpConnection(forward, relayUrl, socket);
    });
    forward.status = "active";
    forwards.set(forward.id, forward);
    emit();
    return snapshot(forward);
  }

  function destroy(forward) {
    forwards.delete(forward.id);
    for (const socket of [...forward.sockets]) {
      try {
        socket.destroy();
      } catch {
        /* already closed */
      }
    }
    forward.sockets.clear();
    try {
      forward.server?.close();
    } catch {
      /* already closed */
    }
  }

  /** Stop one forward by id; a no-op when it is already gone. */
  function stop(id) {
    const forward = forwards.get(id);
    if (!forward) return false;
    destroy(forward);
    emit();
    return true;
  }

  /** Stop every forward for one session in one window scope. */
  function stopForSession(scope, sessionId) {
    let stopped = false;
    for (const forward of [...forwards.values()]) {
      if (forward.scope === scope && forward.sessionId === sessionId) {
        destroy(forward);
        stopped = true;
      }
    }
    if (stopped) emit();
    return stopped;
  }

  /** Stop every forward owned by one window scope (window close). */
  function stopForScope(scope) {
    let stopped = false;
    for (const forward of [...forwards.values()]) {
      if (forward.scope === scope) {
        destroy(forward);
        stopped = true;
      }
    }
    if (stopped) emit();
    return stopped;
  }

  /**
   * List the loopback ports listening in a session's sandbox, via the
   * server's `GET /v1/sessions/{id}/resources/ports` route. Same Bearer
   * token as the relay; no Origin header — `fetch` sends none, and the
   * route rejects browser Origins.
   *
   * @param {{ serverUrl: string, sessionId: string }} args
   * @returns {Promise<number[]>} Sorted listening loopback ports.
   * @throws {Error} On auth, an unknown session, or a runner failure.
   */
  async function listListeningPorts({ serverUrl, sessionId }) {
    if (typeof sessionId !== "string" || !sessionId) {
      throw new Error("A session is required to list its listening ports.");
    }
    let url;
    try {
      url = new URL(`/v1/sessions/${encodeURIComponent(sessionId)}/resources/ports`, serverUrl);
    } catch {
      throw new Error("That server URL isn't valid.");
    }
    const token = await getBearerToken(serverUrl);
    let response;
    try {
      response = await fetchImpl(url.href, {
        headers: { Authorization: `Bearer ${token ?? NO_COOKIE_BEARER}` },
      });
    } catch (error) {
      throw new Error(`Couldn't reach the server: ${error.message}`, { cause: error });
    }
    if (!response.ok) {
      if (response.status === 403) {
        throw new Error(
          "You're not allowed to list listening ports on this session. Check that you're signed in and own it, or have edit access.",
        );
      }
      if (response.status === 404) {
        throw new Error(
          "That session isn't known to the server. Close and reopen it, then try again.",
        );
      }
      if (response.status === 502) {
        throw new Error("The session's runner isn't reachable right now. Try again in a moment.");
      }
      throw new Error(`The server couldn't list listening ports (HTTP ${response.status}).`);
    }
    let body;
    try {
      body = await response.json();
    } catch {
      throw new Error("The server answered with a list of ports that couldn't be read.");
    }
    if (!body || typeof body !== "object" || !Array.isArray(body.ports)) {
      throw new Error("The server answered with a list of ports that couldn't be read.");
    }
    const ports = body.ports.filter((port) => isValidPort(port));
    if (ports.length !== body.ports.length) {
      throw new Error("The server answered with a list of ports that couldn't be read.");
    }
    return [...new Set(ports)].sort((a, b) => a - b);
  }

  /** Synchronous, for quit: refuse new work and kill every listener now. */
  function closeAll() {
    for (const forward of [...forwards.values()]) destroy(forward);
    listeners.clear();
  }

  return {
    start,
    stop,
    stopForSession,
    stopForScope,
    closeAll,
    list,
    listListeningPorts,
    onChanged,
  };
}

module.exports = {
  createPortForwards,
  portForwardCloseMessage,
  validateRelayUrl,
  isValidPort,
  INTERNAL_ORIGIN,
  NO_COOKIE_BEARER,
};
