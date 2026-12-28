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
  /** @type {Map<object, string>} webContents whose page subscribed for notes, with its server */
  const takers = new Map();
  /** @type {WeakSet<object>} windows whose going away drops their notes */
  const watched = new WeakSet();
  /** @type {WeakSet<object>} panels whose going away withdraws the notes they delivered */
  const watchedOwners = new WeakSet();
  /**
   * By stable id. `note` is null once sent: a shown note keeps only what a withdraw needs. `settled`
   * marks a queued note whose message was posted: it is sent on subscribe, then dropped.
   * @type {Map<string, { contents: object, owner: object | undefined, sessionId: string,
   *   serverUrl: string, note: object | null, timer: object | null, settled: boolean }>}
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

  /** Drops the notes a predicate picks, without telling anyone. */
  function forgetWhere(predicate) {
    for (const [stableId, entry] of [...notes]) {
      if (!predicate(entry)) continue;
      clearTimeout(entry.timer);
      notes.delete(stableId);
    }
  }

  /** Withdraws the notes a predicate picks: a shown one is taken back from its page, a held one dropped. */
  function withdrawWhere(predicate) {
    for (const [stableId, entry] of [...notes]) {
      if (!predicate(entry)) continue;
      clearTimeout(entry.timer);
      notes.delete(stableId);
      if (entry.note === null) {
        send(entry.contents, { kind: "withdraw", sessionId: entry.sessionId, stableId });
      }
    }
  }

  /**
   * The panel that delivers notes: when it goes away or reloads, the notes it hasn't settled are
   * withdrawn with it. A settled note's message is posted, so it still waits for its page.
   */
  function watchOwner(owner) {
    if (watchedOwners.has(owner)) return;
    watchedOwners.add(owner);
    const gone = () => withdrawWhere((entry) => entry.owner === owner && !entry.settled);
    owner.on?.("destroyed", gone);
    owner.on?.("render-process-gone", gone);
    owner.on?.("did-navigate", gone);
  }

  return {
    /**
     * The page subscribed, from `serverUrl`: it is sent the notes queued for that server, in order.
     * Notes queued for any other server are dropped, so they never reach this page.
     */
    addTaker(contents, serverUrl) {
      takers.set(contents, serverUrl);
      for (const [stableId, entry] of [...notes]) {
        if (entry.contents !== contents) continue;
        if (entry.serverUrl !== serverUrl) {
          clearTimeout(entry.timer);
          notes.delete(stableId);
        } else if (entry.note !== null) {
          clearTimeout(entry.timer);
          send(contents, { kind: "show", note: entry.note });
          if (entry.settled) {
            notes.delete(stableId);
          } else {
            entry.note = null;
            entry.timer = null;
          }
        }
      }
    },
    /**
     * The page unsubscribed. Its shown notes stay until its document is replaced, so a withdraw
     * still reaches it.
     */
    forgetTaker(contents) {
      takers.delete(contents);
    },
    /**
     * The document was replaced or went away: its shown notes leave with it, so no later withdraw
     * reaches a document that isn't showing them. Queued ones wait for a page of their server.
     */
    forgetDocument(contents) {
      takers.delete(contents);
      forgetWhere((entry) => entry.contents === contents && entry.note === null);
    },
    /** @returns {boolean} */
    isTaker(contents) {
      return takers.has(contents);
    },
    /**
     * Shows a launch's note in a window: sent now to a page subscribed for `serverUrl`, else held
     * until one subscribes. A note for a page subscribed to another server is dropped at once. A
     * held note that never gets its page is dropped with one log line.
     *
     * @param {object} contents
     * @param {{ sessionId: string, stableId: string, text: string, files: object[] }} note
     * @param {string} serverUrl The server the launch's window is on.
     * @param {object} [owner] The panel that delivers the note.
     */
    deliver(contents, note, serverUrl, owner) {
      if (!watched.has(contents)) {
        watched.add(contents);
        contents.on?.("destroyed", () => {
          takers.delete(contents);
          forgetWhere((entry) => entry.contents === contents);
        });
      }
      if (owner !== undefined) watchOwner(owner);
      const subscribed = takers.get(contents);
      if (subscribed !== undefined && subscribed !== serverUrl) return;
      if (subscribed === serverUrl) {
        notes.set(note.stableId, {
          contents,
          owner,
          sessionId: note.sessionId,
          serverUrl,
          note: null,
          timer: null,
          settled: false,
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
        owner,
        sessionId: note.sessionId,
        serverUrl,
        note,
        timer,
        settled: false,
      });
    },
    /**
     * The panel's message was posted, so the copy takes the note's place. A shown note is dropped
     * here; a queued one still goes out when its page subscribes, then is dropped.
     *
     * @param {string} sessionId
     * @param {string} stableId
     * @param {object} sender The panel that delivered the note.
     */
    settle(sessionId, stableId, sender) {
      const entry = notes.get(stableId);
      if (entry === undefined || entry.sessionId !== sessionId || entry.owner !== sender) return;
      if (entry.note === null) notes.delete(stableId);
      else entry.settled = true;
    },
    /**
     * The panel gave up on the launch's message: a sent note's withdrawal goes to the page showing
     * it, and a still-queued one is dropped unsent.
     *
     * @param {string} sessionId
     * @param {string} stableId
     * @param {object} sender The panel that delivered the note.
     */
    withdraw(sessionId, stableId, sender) {
      const entry = notes.get(stableId);
      if (entry === undefined || entry.sessionId !== sessionId || entry.owner !== sender) return;
      clearTimeout(entry.timer);
      notes.delete(stableId);
      if (entry.note === null) send(entry.contents, { kind: "withdraw", sessionId, stableId });
    },
  };
}

module.exports = {
  FLOATING_LAUNCH_NOTE_CHANNEL,
  FLOATING_LAUNCH_NOTE_TIMEOUT_MS,
  createFloatingLaunchNotes,
};
