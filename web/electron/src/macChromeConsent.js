"use strict";

// Whether a session's agent may use this desktop's Mac Chrome, signed in as the
// user. Asked once per session with a native dialog, remembered on this device
// (keyed by server and session), and revocable.

const { readJson, writeJson } = require("./macChrome");

const CONSENT_FILE_VERSION = 1;

function sessionKey(server, sessionId) {
  return `${server}|${sessionId}`;
}

// Answers kept, last used first; a session's is dropped once unused this long.
const MAX_SESSIONS = 1000;
const MAX_AGE_MS = 90 * 24 * 60 * 60 * 1000;
// Use is saved at most this often per session, so actions don't each write the file.
const USE_WRITE_INTERVAL_MS = 24 * 60 * 60 * 1000;
// After a "Don't Allow", the page may ask again only this often: no dialog storms.
const ASK_AGAIN_INTERVAL_MS = 30 * 1000;
// A dialog nobody answers (on another Space, say) counts as unanswered after this, and stops
// holding up the server's other asks; its later answer is still saved.
const ASK_TIMEOUT_MS = 60 * 1000;

/** `promise`'s answer, or `value` once `ms` pass first. */
function orAfter(promise, ms, value) {
  let timer;
  const late = new Promise((resolve) => {
    timer = setTimeout(() => resolve(value), ms);
  });
  return Promise.race([promise, late]).finally(() => clearTimeout(timer));
}

const lastUse = (entry) => Date.parse(entry?.usedAt ?? entry?.at ?? "");

function createMacChromeConsent({
  file,
  showDialog,
  now = Date.now,
  askTimeoutMs = ASK_TIMEOUT_MS,
}) {
  const asking = new Map();
  // One dialog at a time per server, so a page can't stack them up.
  const dialogs = new Map();
  // Bumped by every answer written, so a revoke while a dialog is open wins over its Allow.
  const generations = new Map();
  let state = null;

  function read() {
    if (state) return state;
    // Missing or unreadable: nothing decided yet.
    const value = readJson(file);
    state =
      value.version === CONSENT_FILE_VERSION && value.sessions && typeof value.sessions === "object"
        ? value
        : { version: CONSENT_FILE_VERSION, sessions: {} };
    return state;
  }

  function write() {
    const cutoff = now() - MAX_AGE_MS;
    const kept = Object.entries(state.sessions)
      .filter(([, entry]) => lastUse(entry) >= cutoff)
      .sort(([, a], [, b]) => lastUse(b) - lastUse(a))
      .slice(0, MAX_SESSIONS);
    state = { version: CONSENT_FILE_VERSION, sessions: Object.fromEntries(kept) };
    writeJson(file, state);
  }

  /** `true` or `false` once decided for this session, else `undefined`. */
  function get(server, sessionId) {
    const entry = read().sessions[sessionKey(server, sessionId)];
    return typeof entry?.allowed === "boolean" ? entry.allowed : undefined;
  }

  /** The session's agent used it now: a session in use isn't pruned, however old its answer. */
  function use(server, sessionId) {
    const entry = read().sessions[sessionKey(server, sessionId)];
    if (entry?.allowed !== true) return false;
    if (!(now() - lastUse(entry) < USE_WRITE_INTERVAL_MS)) {
      entry.usedAt = new Date(now()).toISOString();
      write();
    }
    return true;
  }

  function record(server, sessionId, allowed) {
    const key = sessionKey(server, sessionId);
    read().sessions[key] = { allowed, at: new Date(now()).toISOString() };
    generations.set(key, (generations.get(key) ?? 0) + 1);
    write();
    return allowed;
  }

  /**
   * The saved answer, else the user's answer to the dialog, which is saved. Every
   * window gets the session's actions, so concurrent asks share one dialog.
   * `again` asks even after a "Don't Allow", so the user can change their mind.
   */
  function ask(server, sessionId, { window, sessionTitle, again = false } = {}) {
    const saved = get(server, sessionId);
    if (saved === true || (saved === false && !again)) return Promise.resolve(saved);
    const key = sessionKey(server, sessionId);
    if (saved === false && now() - lastUse(read().sessions[key]) < ASK_AGAIN_INTERVAL_MS) {
      return Promise.resolve(false);
    }
    let pending = asking.get(key);
    if (!pending) {
      const askedAt = generations.get(key) ?? 0;
      const before = dialogs.get(server) ?? Promise.resolve();
      pending = (async () => {
        await orAfter(
          before.catch(() => {}),
          askTimeoutMs,
        );
        const allowed = await showDialog({ window, server, sessionId, sessionTitle });
        // A revoke while the dialog was open is the newer answer.
        if ((generations.get(key) ?? 0) !== askedAt) return get(server, sessionId) === true;
        // Only a real answer is remembered: a dialog that failed to show asks again next time.
        if (allowed === true || allowed === false) record(server, sessionId, allowed);
        return allowed === true;
      })().finally(() => {
        asking.delete(key);
        if (dialogs.get(server) === pending) dialogs.delete(server);
      });
      asking.set(key, pending);
      dialogs.set(server, pending);
    }
    return orAfter(pending, askTimeoutMs, false);
  }

  /**
   * Stop the session's agent using the Mac's Chrome: the answer is forgotten,
   * so its next action asks again (and a dialog open now no longer counts).
   */
  function revoke(server, sessionId) {
    const key = sessionKey(server, sessionId);
    generations.set(key, (generations.get(key) ?? 0) + 1);
    if (read().sessions[key]) {
      const { [key]: _forgotten, ...kept } = state.sessions;
      state.sessions = kept;
      write();
    }
    return false;
  }

  /** The session's answer's generation, bumped by every answer and revoke. */
  function generation(server, sessionId) {
    return generations.get(sessionKey(server, sessionId)) ?? 0;
  }

  /**
   * Whether the session's agent still holds the grant it had at `since`: still allowed, and
   * with no revoke in between, even one a later Allow followed.
   */
  function holds(server, sessionId, since) {
    return get(server, sessionId) === true && generation(server, sessionId) === since;
  }

  return { ask, generation, get, holds, revoke, use };
}

/**
 * Bring the asking window (or the app) to the front: an agent's first action can come while
 * the window is hidden, minimized, in another Space or behind Stage Manager, and a sheet there
 * goes unseen. The Dock icon bounces until the question is answered; its id is returned.
 */
function bringForward(window, app) {
  try {
    if (window && !window.isDestroyed?.()) {
      if (window.isMinimized?.()) window.restore();
      window.show?.();
      window.focus?.();
    }
    app?.focus?.({ steal: true });
    return app?.dock?.bounce?.("critical");
  } catch {
    return undefined;
  }
}

/** The consent dialog, as Electron's `dialog.showMessageBox` shows it, on a window in front. */
function macChromeConsentDialog(dialog, { app } = {}) {
  return async ({ window, server, sessionId, sessionTitle }) => {
    const options = {
      type: "question",
      buttons: ["Allow", "Don't Allow"],
      defaultId: 1,
      cancelId: 1,
      message: "Let this session's agent use your Mac's Chrome?",
      detail:
        // The page names its title, so the session's id is shown too: that is what's allowed.
        `${sessionTitle ? `"${sessionTitle}" (session ${sessionId})` : `Session ${sessionId}`} on ${server} wants its agent to browse in ` +
        "Omnigent's Chrome on this Mac, signed in as you on the sites you signed in to there. " +
        "It can open this Mac's localhost, whichever host the session runs on, but never other private network addresses. A session you share with others always uses the app's own browser. You can change this from the session's Chrome browser tab menu.",
    };
    const bounce = bringForward(window, app);
    try {
      const { response } = window
        ? await dialog.showMessageBox(window, options)
        : await dialog.showMessageBox(options);
      return response === 0;
    } finally {
      if (bounce !== undefined) app?.dock?.cancelBounce?.(bounce);
    }
  };
}

module.exports = { createMacChromeConsent, macChromeConsentDialog };
