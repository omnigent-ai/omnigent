"use strict";

// Shows a floating launch's note in the main window routed to its session, or holds it until that
// window's page subscribes. The panel posts the message itself; a note only shows it meanwhile.

/** How long a note waits for its window's page to subscribe before it is dropped. */
const FLOATING_LAUNCH_NOTE_TIMEOUT_MS = 15_000;
/**
 * Sent to a subscribed page with `{ kind: "show", note }`, `{ kind: "settle", … }` or
 * `{ kind: "withdraw", … }`.
 */
const FLOATING_LAUNCH_NOTE_CHANNEL = "omnigent:floating-composer:launch-note";

/**
 * @param {{ timeoutMs?: number, log?: (line: string) => void }} [options]
 */
function createFloatingLaunchNotes(options = {}) {
  const timeoutMs = options.timeoutMs ?? FLOATING_LAUNCH_NOTE_TIMEOUT_MS;
  const log = options.log ?? ((line) => console.log(line));
  /** @type {Map<object, string>} webContents whose page subscribed for notes, with its server */
  const takers = new Map();
  /** @type {WeakSet<object>} windows whose going away drops their notes */
  const watched = new WeakSet();
  /**
   * By stable id. `note` is null once sent: a shown note keeps only what a settle or withdraw
   * needs.
   * @type {Map<string, { contents: object, sessionId: string, serverUrl: string,
   *   note: object | null, timer: object | null }>}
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

  /** Forgets a note, held or sent; a held one's timer stops with it. */
  function forget(stableId, entry) {
    clearTimeout(entry.timer);
    notes.delete(stableId);
  }

  /** Forgets every note of a window, held or sent, when the window goes away. */
  function forgetWindow(contents) {
    for (const [stableId, entry] of notes) {
      if (entry.contents === contents) forget(stableId, entry);
    }
  }

  /**
   * Ends a note the panel is done with: a note already shown gets its settle or withdraw; one still
   * held is dropped unsent. A settle with no posted content is a withdraw.
   */
  function end(sessionId, stableId, payload) {
    const entry = notes.get(stableId);
    if (entry === undefined || entry.sessionId !== sessionId) return;
    forget(stableId, entry);
    if (entry.note === null) send(entry.contents, payload);
  }

  return {
    /**
     * The page subscribed, from `serverUrl`: it is sent the notes queued for that server, in order.
     * Notes queued for any other server are dropped, so they never reach this page.
     */
    addTaker(contents, serverUrl) {
      takers.set(contents, serverUrl);
      for (const [stableId, entry] of notes) {
        if (entry.contents !== contents) continue;
        if (entry.serverUrl !== serverUrl) {
          forget(stableId, entry);
        } else if (entry.note !== null) {
          clearTimeout(entry.timer);
          send(contents, { kind: "show", note: entry.note });
          entry.note = null;
          entry.timer = null;
        }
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
     * Shows a launch's note in a window: sent now to a page subscribed for `serverUrl`, else held
     * until one subscribes. A held note that never gets its page is dropped with one log line.
     *
     * @param {object} contents
     * @param {{ sessionId: string, stableId: string, text: string, files: object[] }} note
     * @param {string} serverUrl The server the launch's window is on.
     */
    deliver(contents, note, serverUrl) {
      if (!watched.has(contents)) {
        watched.add(contents);
        contents.once?.("destroyed", () => forgetWindow(contents));
      }
      if (takers.get(contents) === serverUrl) {
        notes.set(note.stableId, {
          contents,
          sessionId: note.sessionId,
          serverUrl,
          note: null,
          timer: null,
        });
        send(contents, { kind: "show", note });
        return;
      }
      const timer = setTimeout(() => {
        if (notes.get(note.stableId)?.timer !== timer) return;
        notes.delete(note.stableId);
        log("[omnigent] launch note expired unsent; the panel still delivers its message");
      }, timeoutMs);
      timer.unref?.();
      notes.set(note.stableId, {
        contents,
        sessionId: note.sessionId,
        serverUrl,
        note,
        timer,
      });
    },
    /**
     * The panel posted the launch's message: a sent note's settlement goes to the page showing it,
     * with the posted content, and a still-queued one is dropped unsent. Without posted content
     * it's a withdraw.
     *
     * @param {string} sessionId
     * @param {string} stableId
     * @param {{ content: object[], pendingId?: string } | null} posted
     */
    settle(sessionId, stableId, posted) {
      end(
        sessionId,
        stableId,
        posted
          ? { kind: "settle", sessionId, stableId, posted }
          : { kind: "withdraw", sessionId, stableId },
      );
    },
    /**
     * The panel gave up on the launch's message: a sent note's withdrawal goes to the page showing
     * it, and a still-queued one is dropped unsent.
     *
     * @param {string} sessionId
     * @param {string} stableId
     */
    withdraw(sessionId, stableId) {
      end(sessionId, stableId, { kind: "withdraw", sessionId, stableId });
    },
  };
}

module.exports = {
  FLOATING_LAUNCH_NOTE_CHANNEL,
  FLOATING_LAUNCH_NOTE_TIMEOUT_MS,
  createFloatingLaunchNotes,
};
