"use strict";

// One persistent CDP connection to a Mac Chrome, with flattened page sessions
// multiplexed on it. The transport is a seam: `createPipeTransport` speaks
// `--remote-debugging-pipe` (NUL-delimited JSON on fds 3/4); anything with the
// same `{ send, close, onMessage, onClose }` shape (for example a WebSocket) fits.

const { EventEmitter } = require("node:events");
const { StepRefusal, stepRefusal, stepTaken } = require("./macChromeStep");

const DEFAULT_COMMAND_TIMEOUT_MS = 30000;
// A full-page PNG at 2x can run to tens of MB of base64; a frame larger than this is garbage.
const MAX_PIPE_MESSAGE_BYTES = 256 * 1024 * 1024;
// Chrome drains commands as fast as it reads them; a backlog this large means it stopped reading.
const MAX_PIPE_WRITE_BUFFER_BYTES = 64 * 1024 * 1024;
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

// Listener faults must not stop the reader, the other listeners or the lifecycle that emitted
// them: each listener is called on its own (a once listener's wrapper still removes it).
function emitSafely(emitter, event, ...args) {
  for (const listener of emitter.rawListeners(event)) {
    try {
      listener.apply(emitter, args);
    } catch {
      /* a listener's own bug */
    }
  }
}

/**
 * Frame CDP messages over Chrome's debugging pipe: Chrome reads commands from
 * `writable` (its fd 3) and writes replies and events to `readable` (its fd 4).
 *
 * @param {{ writable: import("node:stream").Writable, readable: import("node:stream").Readable,
 *   maxMessageBytes?: number, maxWriteBufferBytes?: number }} pipe
 */
function createPipeTransport({
  writable,
  readable,
  maxMessageBytes = MAX_PIPE_MESSAGE_BYTES,
  maxWriteBufferBytes = MAX_PIPE_WRITE_BUFFER_BYTES,
}) {
  const messageListeners = [];
  const closeListeners = [];
  let pending = [];
  let pendingBytes = 0;
  let closed = false;

  const deliver = (text) => {
    for (const listener of messageListeners) {
      if (closed) return;
      try {
        listener(text);
      } catch {
        /* a listener's own bug: the others still hear it */
      }
    }
  };
  const finish = (reason) => {
    if (closed) return;
    closed = true;
    pending = [];
    pendingBytes = 0;
    readable.removeListener("data", onData);
    // Whatever ended the transport, release both ends of the pipe.
    writable.destroy();
    readable.destroy();
    for (const listener of closeListeners) listener(reason);
  };
  const oversized = () => finish("Chrome sent an oversized DevTools message");

  // Split on NUL bytes without copying whole chunks: only a message spanning chunks is concatenated.
  function onData(chunk) {
    if (closed) return;
    let start = 0;
    let end = chunk.indexOf(0);
    if (end === -1) {
      pending.push(chunk);
      pendingBytes += chunk.length;
      if (pendingBytes > maxMessageBytes) oversized();
      return;
    }
    if (pending.length > 0) {
      if (pendingBytes + end > maxMessageBytes) {
        oversized();
        return;
      }
      pending.push(chunk.subarray(0, end));
      const message = Buffer.concat(pending).toString("utf8");
      pending = [];
      pendingBytes = 0;
      deliver(message);
      if (closed) return;
      start = end + 1;
      end = chunk.indexOf(0, start);
    }
    while (end !== -1) {
      if (end - start > maxMessageBytes) {
        oversized();
        return;
      }
      deliver(chunk.toString("utf8", start, end));
      // A listener may have closed the transport.
      if (closed) return;
      start = end + 1;
      end = chunk.indexOf(0, start);
    }
    if (start < chunk.length) {
      pending.push(chunk.subarray(start));
      pendingBytes = chunk.length - start;
      if (pendingBytes > maxMessageBytes) oversized();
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
      // Fail the command rather than queue without bound behind a Chrome that stopped reading.
      if (writable.writableLength > maxWriteBufferBytes) {
        throw new Error("Chrome is not reading its DevTools pipe");
      }
      writable.write(`${text}\0`);
    },
    close() {
      finish("closed");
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
 * One attached page target, with the debugger surface of Electron's
 * `webContents.debugger`: `sendCommand(method, params, sessionId?)`,
 * `on("message", (event, method, params, sessionId))`,
 * `on("detach", (event, reason))`, `isAttached`, `attach` and `detach`.
 */
class CdpPageSession extends EventEmitter {
  constructor(connection, sessionId, targetId) {
    super();
    this.connection = connection;
    this.sessionId = sessionId;
    this.targetId = targetId;
    this.attached = true;
    // Sessions this page attached itself (iframes, workers), which `sendCommand` may address.
    this.childSessions = new Set();
  }

  /** As in Electron, `sessionId` names one of this page's child sessions; it defaults to the page. */
  sendCommand(method, params = {}, sessionId) {
    if (!this.attached) return Promise.reject(new Error(PAGE_SESSION_GONE_ERROR));
    const target = sessionId || this.sessionId;
    if (target !== this.sessionId && !this.childSessions.has(target)) {
      return Promise.reject(new Error(`Session ${target} does not belong to this page`));
    }
    return this.connection.send(method, params, { sessionId: target });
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
    for (const child of this.childSessions) {
      this.connection.childOwners.delete(child);
      this.connection.childParents.delete(child);
    }
    this.childSessions.clear();
    emitSafely(this, "detach", {}, reason);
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
    // Child session id → the page session that owns it.
    this.childOwners = new Map();
    // Child session id → the session that attached it (the page, or another child).
    this.childParents = new Map();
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
    // An agent step's side effect goes out only while the step may still act (macChromeStep.js).
    const refused = stepRefusal(method, params);
    if (refused) return Promise.reject(new StepRefusal(refused));
    const taken = stepTaken(method, params);
    const id = this.nextId++;
    const message = { id, method, params };
    if (sessionId) message.sessionId = sessionId;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error(`${method} timed out after ${timeoutMs} ms`));
      }, timeoutMs);
      // Registered before writing, so a reply delivered synchronously still finds it.
      this.pending.set(id, {
        method,
        resolve: taken
          ? (value) => {
              taken();
              resolve(value);
            }
          : resolve,
        reject,
        timer,
      });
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
    // Chrome announced the session before this reply; gone since if the tab closed.
    return this.adoptSession(sessionId);
  }

  /**
   * The page session Chrome attached, by its id: one `attachToTarget` made, or one
   * browser-level auto-attach made by itself (a pop-up held paused until it is guarded).
   */
  adoptSession(sessionId) {
    // A page's own frame or worker is that page's, never a page session of its own.
    if (this.childOwners.has(sessionId)) {
      throw new Error("That session is one of a page's frames or workers");
    }
    const session = this.closed ? null : this.sessions.get(sessionId);
    if (!session) throw new Error(PAGE_SESSION_GONE_ERROR);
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
    // Chrome announces every page session it attaches here, before any reply naming it, and
    // its detach below: the sessions are Chrome's own record, with nothing to remember after.
    if (
      method === "Target.attachedToTarget" &&
      !sessionId &&
      params.sessionId &&
      params.targetInfo?.type === "page" &&
      !this.sessions.has(params.sessionId)
    ) {
      this.sessions.set(
        params.sessionId,
        new CdpPageSession(this, params.sessionId, params.targetInfo.targetId),
      );
    }
    emitSafely(this, "event", method, params, sessionId);
    const owner = sessionId
      ? (this.sessions.get(sessionId) ?? this.childOwners.get(sessionId))
      : null;
    // A child is registered before listeners hear of it, so they can command it at once.
    if (method === "Target.attachedToTarget" && owner && params.sessionId) {
      owner.childSessions.add(params.sessionId);
      this.childOwners.set(params.sessionId, owner);
      this.childParents.set(params.sessionId, sessionId);
    }
    // As Electron's webContents.debugger does, the page's own events carry "" for their session.
    if (owner) {
      emitSafely(
        owner,
        "message",
        {},
        method,
        params,
        sessionId === owner.sessionId ? "" : sessionId,
      );
    }
    if (method === "Target.detachedFromTarget" && params.sessionId) {
      this.dropSession(params.sessionId);
    }
  }

  dropSession(sessionId) {
    const page = this.sessions.get(sessionId);
    if (page) {
      page.markDetached("target_closed");
      return;
    }
    const owner = this.childOwners.get(sessionId);
    if (owner) {
      // Its own children (a frame's workers) go with it.
      for (const [child, parent] of [...this.childParents]) {
        if (parent === sessionId) this.dropSession(child);
      }
      owner.childSessions.delete(sessionId);
      this.childOwners.delete(sessionId);
      this.childParents.delete(sessionId);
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
    emitSafely(this, "close", reason);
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
