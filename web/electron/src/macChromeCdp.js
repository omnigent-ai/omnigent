"use strict";

// One persistent CDP connection to a Mac Chrome, with flattened page sessions
// multiplexed on it. The transport is a seam: `createPipeTransport` speaks
// `--remote-debugging-pipe` (NUL-delimited JSON on fds 3/4); anything with the
// same `{ send, close, onMessage, onClose }` shape (for example a WebSocket) fits.

const { EventEmitter } = require("node:events");

const DEFAULT_COMMAND_TIMEOUT_MS = 30000;
// A full-page PNG at 2x can run to tens of MB of base64; a frame larger than this is garbage.
const MAX_PIPE_MESSAGE_BYTES = 256 * 1024 * 1024;
const PAGE_SESSION_GONE_ERROR = "The page's debugging session has ended";

class CdpError extends Error {
  constructor(method, error) {
    super(typeof error?.message === "string" ? error.message : `${method} failed`);
    this.name = "CdpError";
    this.method = method;
    if (error?.code !== undefined) this.code = error.code;
    if (error?.data !== undefined) this.data = error.data;
  }
}

/**
 * Frame CDP messages over Chrome's debugging pipe: Chrome reads commands from
 * `writable` (its fd 3) and writes replies and events to `readable` (its fd 4).
 *
 * @param {{ writable: import("node:stream").Writable, readable: import("node:stream").Readable,
 *   maxMessageBytes?: number }} pipe
 */
function createPipeTransport({ writable, readable, maxMessageBytes = MAX_PIPE_MESSAGE_BYTES }) {
  const messageListeners = [];
  const closeListeners = [];
  let pending = [];
  let pendingBytes = 0;
  let closed = false;

  const deliver = (text) => {
    for (const listener of messageListeners) listener(text);
  };
  const finish = (reason) => {
    if (closed) return;
    closed = true;
    pending = [];
    readable.removeListener("data", onData);
    for (const listener of closeListeners) listener(reason);
  };
  // Split on NUL bytes without copying whole chunks: only a message spanning chunks is concatenated.
  function onData(chunk) {
    let start = 0;
    let end = chunk.indexOf(0);
    if (end === -1) {
      pending.push(chunk);
      pendingBytes += chunk.length;
      if (pendingBytes > maxMessageBytes) finish("Chrome sent an oversized DevTools message");
      return;
    }
    if (pending.length > 0) {
      pending.push(chunk.subarray(0, end));
      const message = Buffer.concat(pending).toString("utf8");
      pending = [];
      pendingBytes = 0;
      deliver(message);
      start = end + 1;
      end = chunk.indexOf(0, start);
    }
    while (end !== -1) {
      deliver(chunk.toString("utf8", start, end));
      // A listener may have closed the transport.
      if (closed) return;
      start = end + 1;
      end = chunk.indexOf(0, start);
    }
    if (start < chunk.length && !closed) {
      pending.push(chunk.subarray(start));
      pendingBytes = chunk.length - start;
    }
  }

  readable.on("data", onData);
  readable.once("end", () => finish("Chrome closed its DevTools pipe"));
  readable.once("close", () => finish("Chrome closed its DevTools pipe"));
  readable.on("error", (error) => finish(`DevTools pipe error: ${error.message}`));
  writable.on("error", (error) => finish(`DevTools pipe error: ${error.message}`));

  return {
    send(text) {
      if (closed) throw new Error("The DevTools pipe is closed");
      writable.write(`${text}\0`);
    },
    close() {
      if (closed) return;
      finish("closed");
      writable.destroy();
      readable.destroy();
    },
    onMessage(listener) {
      messageListeners.push(listener);
    },
    onClose(listener) {
      if (closed) listener("closed");
      else closeListeners.push(listener);
    },
  };
}

/**
 * One attached page target, shaped like Electron's `webContents.debugger` so
 * `browserInput.js` and `agentBrowserActions.js` can drive it unchanged:
 * `sendCommand`, `on("message", (event, method, params, sessionId))`,
 * `on("detach", (event, reason))`, `isAttached`, `attach` and `detach`.
 */
class CdpPageSession extends EventEmitter {
  constructor(connection, sessionId, targetId) {
    super();
    this.connection = connection;
    this.sessionId = sessionId;
    this.targetId = targetId;
    this.attached = true;
  }

  sendCommand(method, params = {}, options) {
    if (!this.attached) return Promise.reject(new Error(PAGE_SESSION_GONE_ERROR));
    const timeoutMs = options && typeof options === "object" ? options.timeoutMs : undefined;
    return this.connection.send(method, params, { sessionId: this.sessionId, timeoutMs });
  }

  isAttached() {
    return this.attached;
  }

  // Attached from creation; a detached session can't come back, so callers attach a fresh one.
  attach() {
    if (!this.attached) throw new Error(PAGE_SESSION_GONE_ERROR);
  }

  async detach() {
    if (!this.attached) return;
    const sent = this.connection
      .send("Target.detachFromTarget", { sessionId: this.sessionId })
      .catch(() => {});
    this.markDetached("detached");
    await sent;
  }

  markDetached(reason) {
    if (!this.attached) return;
    this.attached = false;
    this.connection.sessions.delete(this.sessionId);
    this.emit("detach", {}, reason);
  }
}

/**
 * Numbered commands, replies matched by id, events routed by `sessionId`.
 * Emits `event` (method, params, sessionId) for every event and `close` (reason) once.
 */
class CdpConnection extends EventEmitter {
  constructor(transport, { commandTimeoutMs = DEFAULT_COMMAND_TIMEOUT_MS } = {}) {
    super();
    this.transport = transport;
    this.commandTimeoutMs = commandTimeoutMs;
    this.nextId = 1;
    this.pending = new Map();
    this.sessions = new Map();
    this.closed = false;
    this.closeReason = null;
    transport.onMessage((text) => this.receive(text));
    transport.onClose((reason) => this.finish(reason));
  }

  /** Send `method`; resolves with its `result`, rejects with a `CdpError`, a timeout or a close. */
  send(method, params = {}, { sessionId, timeoutMs: requestedTimeoutMs } = {}) {
    const timeoutMs = requestedTimeoutMs ?? this.commandTimeoutMs;
    if (this.closed) {
      return Promise.reject(new Error(`DevTools connection closed: ${this.closeReason}`));
    }
    const id = this.nextId++;
    const message = { id, method, params };
    if (sessionId) message.sessionId = sessionId;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error(`${method} timed out after ${timeoutMs} ms`));
      }, timeoutMs);
      // Registered before writing, so a reply delivered synchronously still finds it.
      this.pending.set(id, { method, resolve, reject, timer });
      try {
        this.transport.send(JSON.stringify(message));
      } catch (error) {
        clearTimeout(timer);
        this.pending.delete(id);
        reject(error);
      }
    });
  }

  /** Attach to a page target with a flattened session on this connection. */
  async attachToTarget(targetId) {
    const { sessionId } = await this.send("Target.attachToTarget", { targetId, flatten: true });
    // The target may have closed between the reply and now.
    const existing = this.sessions.get(sessionId);
    if (existing) return existing;
    const session = new CdpPageSession(this, sessionId, targetId);
    this.sessions.set(sessionId, session);
    return session;
  }

  receive(text) {
    let message;
    try {
      message = JSON.parse(text);
    } catch {
      return;
    }
    if (message === null || typeof message !== "object") return;
    if (message.id !== undefined) {
      const entry = this.pending.get(message.id);
      if (!entry) return;
      this.pending.delete(message.id);
      clearTimeout(entry.timer);
      if (message.error) entry.reject(new CdpError(entry.method, message.error));
      else entry.resolve(message.result ?? {});
      return;
    }
    if (typeof message.method !== "string") return;
    const { method, params = {}, sessionId } = message;
    // Listener faults must not stop the reader or the other listeners.
    try {
      this.emit("event", method, params, sessionId);
    } catch {
      /* a listener's own bug */
    }
    const session = sessionId ? this.sessions.get(sessionId) : null;
    if (session) {
      try {
        session.emit("message", {}, method, params, sessionId);
      } catch {
        /* a listener's own bug */
      }
    }
    if (method === "Target.detachedFromTarget") {
      this.sessions.get(params.sessionId)?.markDetached("target_closed");
    }
  }

  finish(reason) {
    if (this.closed) return;
    this.closed = true;
    this.closeReason = reason;
    for (const entry of this.pending.values()) {
      clearTimeout(entry.timer);
      entry.reject(new Error(`DevTools connection closed: ${reason}`));
    }
    this.pending.clear();
    for (const session of [...this.sessions.values()]) session.markDetached("chrome_exited");
    this.emit("close", reason);
  }

  close() {
    this.transport.close();
    this.finish("closed");
  }
}

module.exports = {
  CdpConnection,
  CdpError,
  CdpPageSession,
  DEFAULT_COMMAND_TIMEOUT_MS,
  PAGE_SESSION_GONE_ERROR,
  createPipeTransport,
};
