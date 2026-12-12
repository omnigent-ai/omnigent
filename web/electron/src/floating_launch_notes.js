"use strict";

// Shows a floating launch's note in the main window routed to its session, or holds it until that
// window's page subscribes. The panel posts the message itself; a note only shows it meanwhile.

/** How long a note waits for its window's page to subscribe before it is dropped. */
const FLOATING_LAUNCH_NOTE_TIMEOUT_MS = 15_000;
/** Sent to a subscribed page with `{ kind: "show", note }` or `{ kind: "withdraw", … }`. */
const FLOATING_LAUNCH_NOTE_CHANNEL = "omnigent:floating-composer:launch-note";

/**
 * @param {{ timeoutMs?: number, log?: (line: string) => void }} [options]
 */
function createFloatingLaunchNotes(options = {}) {
  const timeoutMs = options.timeoutMs ?? FLOATING_LAUNCH_NOTE_TIMEOUT_MS;
  const log = options.log ?? ((line) => console.log(line));
  /** @type {Set<object>} webContents whose page subscribed for notes */
  const takers = new Set();
  /** @type {WeakSet<object>} windows whose going away drops their notes */
  const watched = new WeakSet();
  /**
   * By stable id. `note` is null once sent: a shown note keeps only what a withdraw needs.
   * @type {Map<string, { contents: object, sessionId: string, note: object | null, timer: object | null }>}
   */
  const notes = new Map();

  function send(contents, payload) {
    if (contents.isDestroyed?.()) return;
    try {
      contents.send(FLOATING_LAUNCH_NOTE_CHANNEL, payload);
    } catch {
      // The page went between the check and the send; nothing else waits on the note.
    }
  }

  /** Forgets every note of a window, held or sent, when the window goes away. */
  function forgetWindow(contents) {
    for (const [stableId, entry] of notes) {
      if (entry.contents !== contents) continue;
      clearTimeout(entry.timer);
      notes.delete(stableId);
    }
  }

  return {
    /** The page subscribed: it is sent the notes queued for its window, in order. */
    addTaker(contents) {
      takers.add(contents);
      for (const entry of notes.values()) {
        if (entry.contents !== contents || entry.note === null) continue;
        clearTimeout(entry.timer);
        send(contents, { kind: "show", note: entry.note });
        entry.note = null;
        entry.timer = null;
      }
    },
    /** The page unsubscribed. Notes already sent stay with it; queued ones keep waiting. */
    forgetTaker(contents) {
      takers.delete(contents);
    },
    /** @returns {boolean} */
    isTaker(contents) {
      return takers.has(contents);
    },
    /**
     * Shows a launch's note in a window: sent now to a subscribed page, else held until it
     * subscribes. A held note that never gets its page is dropped with one log line.
     *
     * @param {object} contents
     * @param {{ sessionId: string, stableId: string, text: string, files: object[] }} note
     */
    deliver(contents, note) {
      if (!watched.has(contents)) {
        watched.add(contents);
        contents.once?.("destroyed", () => forgetWindow(contents));
      }
      if (takers.has(contents)) {
        notes.set(note.stableId, { contents, sessionId: note.sessionId, note: null, timer: null });
        send(contents, { kind: "show", note });
        return;
      }
      const timer = setTimeout(() => {
        if (notes.get(note.stableId)?.timer !== timer) return;
        notes.delete(note.stableId);
        log("[omnigent] launch note expired unsent; the panel still delivers its message");
      }, timeoutMs);
      timer.unref?.();
      notes.set(note.stableId, { contents, sessionId: note.sessionId, note, timer });
    },
    /**
     * Takes a note back once the panel gives up on its message: a held note is forwarded to the
     * page showing it, and a queued one is dropped.
     *
     * @param {string} sessionId
     * @param {string} stableId
     */
    withdraw(sessionId, stableId) {
      const entry = notes.get(stableId);
      if (entry === undefined || entry.sessionId !== sessionId) return;
      notes.delete(stableId);
      clearTimeout(entry.timer);
      if (entry.note === null) send(entry.contents, { kind: "withdraw", sessionId, stableId });
    },
  };
}

module.exports = {
  FLOATING_LAUNCH_NOTE_CHANNEL,
  FLOATING_LAUNCH_NOTE_TIMEOUT_MS,
  createFloatingLaunchNotes,
};
