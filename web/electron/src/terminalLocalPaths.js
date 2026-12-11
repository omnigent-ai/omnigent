"use strict";

const path = require("node:path");
const fs = require("node:fs/promises");

/**
 * The own paths of items dropped on a terminal whose session runs on this machine, so the page
 * can type them as a native terminal does. Nothing is read, uploaded or followed: main only
 * checks that each dropped item still exists. Paths come from preload's webUtils, never from
 * the page, and are never logged.
 */

const MAXIMUM_ITEMS = 32;
const STAT_TIMEOUT_MS = 2_000;
const REQUEST_ID = /^[A-Za-z0-9_-]{1,64}$/;
const HOST_ID_LIMIT = 256;

class Refusal extends Error {
  constructor(code) {
    super(code);
    this.code = code;
  }
}

/**
 * @param {{
 *   ipcMain: Electron.IpcMain,
 *   isPinnedOriginSender: (event: Electron.IpcMainInvokeEvent | Electron.IpcMainEvent) => boolean,
 *   serverUrlForEvent: (event: Electron.IpcMainInvokeEvent) => string | null,
 *   isHostThisMachine: (input: { hostId: string, serverUrl: string }) => boolean,
 *   platform?: string,
 *   lstat?: (target: string) => Promise<unknown>,
 *   setTimer?: (callback: () => void, ms: number) => unknown,
 *   clearTimer?: (timer: unknown) => void,
 *   logger?: { debug?: (message: string) => void },
 * }} options
 */
function registerTerminalLocalPaths({
  ipcMain,
  isPinnedOriginSender,
  serverUrlForEvent,
  isHostThisMachine,
  platform = process.platform,
  lstat = (target) => fs.lstat(target),
  setTimer = setTimeout,
  clearTimer = clearTimeout,
  logger = console,
}) {
  /** In-flight requests by sender, so only the page that asked can cancel its own. */
  const inFlight = new Map();
  /** Senders whose navigation and teardown already cancel their requests. */
  const watched = new WeakSet();

  // The whole visible page must be the server's, and the request must come from its main frame.
  const trusted = (event) =>
    isPinnedOriginSender(event) &&
    event.senderFrame != null &&
    event.senderFrame === event.sender?.mainFrame;

  function requestsOf(sender) {
    let requests = inFlight.get(sender.id);
    if (!requests) {
      requests = new Map();
      inFlight.set(sender.id, requests);
    }
    if (!watched.has(sender)) {
      watched.add(sender);
      const cancelAll = () => {
        for (const controller of inFlight.get(sender.id)?.values() ?? []) controller.abort();
      };
      sender.on?.("did-start-navigation", (_event, _url, isInPlace, isMainFrame) => {
        if (isMainFrame && !isInPlace) cancelAll();
      });
      sender.once?.("destroyed", () => {
        cancelAll();
        inFlight.delete(sender.id);
      });
    }
    return requests;
  }

  /** Whether `target` exists, without following it; a slow disk answers no. */
  function exists(target, signal) {
    return new Promise((resolve) => {
      const timer = setTimer(() => resolve(false), STAT_TIMEOUT_MS);
      const done = (found) => {
        clearTimer(timer);
        resolve(found);
      };
      signal.addEventListener("abort", () => done(false), { once: true });
      lstat(target).then(
        () => done(true),
        () => done(false),
      );
    });
  }

  function validRequest(request) {
    if (!request || typeof request !== "object") return null;
    const { requestId, sessionHostId, paths } = request;
    if (typeof requestId !== "string" || !REQUEST_ID.test(requestId)) return null;
    if (
      typeof sessionHostId !== "string" ||
      !sessionHostId ||
      sessionHostId.length > HOST_ID_LIMIT
    ) {
      return null;
    }
    if (!Array.isArray(paths) || paths.length === 0 || paths.length > MAXIMUM_ITEMS) return null;
    if (!paths.every((item) => typeof item === "string")) return null;
    return { requestId, sessionHostId, paths };
  }

  ipcMain.handle("omnigent:terminal-local-paths", async (event, request) => {
    if (!trusted(event)) return { ok: false, refused: "untrusted_sender" };
    if (platform === "win32") return { ok: false, refused: "unsupported_platform" };
    const valid = validRequest(request);
    if (!valid) return { ok: false, refused: "invalid_request" };
    const { requestId, sessionHostId, paths } = valid;
    // An item the page made, or a string, has no path of its own.
    if (paths.some((item) => item === "")) return { ok: false, refused: "no_path" };
    if (!paths.every((item) => path.isAbsolute(item))) {
      return { ok: false, refused: "invalid_request" };
    }
    const serverUrl = serverUrlForEvent(event);
    if (!serverUrl) return { ok: false, refused: "unavailable" };
    const requests = requestsOf(event.sender);
    if (requests.has(requestId)) return { ok: false, refused: "duplicate_request" };
    const controller = new AbortController();
    requests.set(requestId, controller);
    const local = () => isHostThisMachine({ hostId: sessionHostId, serverUrl });
    try {
      if (!local()) throw new Refusal("not_local");
      const found = await Promise.all(paths.map((item) => exists(item, controller.signal)));
      if (controller.signal.aborted) throw new Refusal("cancelled");
      if (!found.every(Boolean)) throw new Refusal("no_path");
      // Asked again after the wait: the same window server, and the host still this machine.
      if (serverUrlForEvent(event) !== serverUrl || !local()) throw new Refusal("changed");
      return { ok: true, paths };
    } catch (error) {
      const code = error instanceof Refusal ? error.code : "failed";
      logger.debug?.(`[omnigent] terminal local paths refused: ${code}`);
      return { ok: false, refused: controller.signal.aborted ? "cancelled" : code };
    } finally {
      requests.delete(requestId);
    }
  });

  ipcMain.on("omnigent:terminal-local-paths-cancel", (event, requestId) => {
    if (!trusted(event) || typeof requestId !== "string") return;
    inFlight.get(event.sender.id)?.get(requestId)?.abort();
  });
}

module.exports = { registerTerminalLocalPaths, MAXIMUM_ITEMS, STAT_TIMEOUT_MS };
