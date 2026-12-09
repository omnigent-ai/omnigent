// A Pull Requests list row read ahead while the user rests on it, by pointer or keyboard, so
// opening it shows its Changes at once. One row at a time: the latest rest wins, and a row the
// user moved away from lets go of what it hasn't sent.

/** How long the pointer or the keyboard must rest on a row before it counts as interest. */
export const ROW_READ_AHEAD_DELAY_MS = 150;
/** At most this many rows start reading ahead a minute in a window, however fast the user moves. */
export const ROW_READ_AHEAD_PER_MINUTE = 12;

/** What rested on the row: the pointer, or the keyboard's active row. */
export type RowReadAheadTrigger = "pointer" | "keyboard";

/**
 * Start reading `url` ahead; returns the way to end it, null when it doesn't start, or
 * `"not_ready"` while the row's own read hasn't answered, to try again once it changes.
 */
export type RowReadAheadStart = (
  url: string,
  trigger: RowReadAheadTrigger,
) => (() => void) | null | "not_ready";

/** What the list tells the read-ahead: where the pointer and the keyboard rest. */
export interface RowReadAhead {
  pointerEnter: (url: string) => void;
  pointerLeave: (url: string) => void;
  /** The row the keyboard acts on while the list has focus, or null. */
  focus: (url: string | null) => void;
  /** The rows changed: a lasting rest on a row that wasn't ready tries again. */
  rowsChanged: () => void;
  /**
   * `url` stopped reading ahead elsewhere, as when another list's row took the window: forget
   * it, so the next rest on it starts again.
   */
  dropped: (url: string) => void;
  /** End every interest, as when the window hides or the list goes away. */
  endAll: () => void;
}

export function createRowReadAhead({
  start,
  setTimer,
  delayMs = ROW_READ_AHEAD_DELAY_MS,
}: {
  start: RowReadAheadStart;
  setTimer: (work: () => void, ms: number) => () => void;
  delayMs?: number;
}): RowReadAhead {
  let pointer: string | null = null;
  let focused: string | null = null;
  let pending: { url: string; cancel: () => void } | null = null;
  let current: { url: string; end: () => void } | null = null;
  // A rest that lasted on a row whose own read hadn't answered yet, with its place in the window.
  let waiting: { url: string; trigger: RowReadAheadTrigger; interest: number } | null = null;

  const held = (url: string) => pointer === url || focused === url;

  const begin = (url: string, trigger: RowReadAheadTrigger, interest: number) => {
    waiting = null;
    const end = start(url, trigger);
    if (end === "not_ready") waiting = { url, trigger, interest };
    else if (end) current = { url, end };
  };

  const endCurrent = () => {
    current?.end();
    current = null;
  };

  /** A rest on `url`: once it lasts, it replaces whatever row reads ahead now. */
  const rest = (url: string, trigger: RowReadAheadTrigger) => {
    pending?.cancel();
    pending = null;
    if (current?.url === url) return;
    waiting = null;
    pending = {
      url,
      cancel: setTimer(() => {
        pending = null;
        if (!held(url)) return;
        endCurrent();
        begin(url, trigger, noteWindowInterest());
      }, delayMs),
    };
  };

  /** Neither the pointer nor the keyboard rests on `url` any more: it lets go. */
  const letGo = (url: string) => {
    if (held(url)) return;
    if (pending?.url === url) {
      pending.cancel();
      pending = null;
    }
    if (waiting?.url === url) waiting = null;
    if (current?.url === url) endCurrent();
  };

  return {
    pointerEnter: (url) => {
      pointer = url;
      rest(url, "pointer");
    },
    pointerLeave: (url) => {
      if (pointer === url) pointer = null;
      letGo(url);
    },
    focus: (url) => {
      const before = focused;
      focused = url;
      if (url !== null && url !== before) rest(url, "keyboard");
      if (before !== null && before !== url) letGo(before);
    },
    rowsChanged: () => {
      // A rest in any list since this one began is newer interest, so this one stays waiting.
      if (waiting && held(waiting.url) && waiting.interest === windowInterest) {
        begin(waiting.url, waiting.trigger, waiting.interest);
      }
    },
    dropped: (url) => {
      if (current?.url === url) current = null;
    },
    endAll: () => {
      pending?.cancel();
      pending = null;
      waiting = null;
      pointer = null;
      focused = null;
      endCurrent();
    },
  };
}

/**
 * Whether another row may start reading ahead at `now`, given when the last ones started: at
 * most {@link ROW_READ_AHEAD_PER_MINUTE} in any minute. Keeps only the starts that still count.
 */
export function rowReadAheadAllowedAt(starts: number[], now: number): boolean {
  while (starts.length > 0 && starts[0]! <= now - 60_000) starts.shift();
  return starts.length < ROW_READ_AHEAD_PER_MINUTE;
}

// When this window's rows last started reading ahead, whichever list they were in: a list that
// remounts, as switching tabs does, never starts the allowance over.
const windowStarts: number[] = [];

/** Count a row starting to read ahead at `now`, if this window's allowance has room for it. */
export function takeRowReadAhead(now: number): boolean {
  if (!rowReadAheadAllowedAt(windowStarts, now)) return false;
  windowStarts.push(now);
  return true;
}

// The window's one row reading ahead, whichever list started it: its release.
let windowRow: (() => void) | null = null;
// Counts the rests that lasted in this window, whichever list they were in; the latest wins.
let windowInterest = 0;
const noteWindowInterest = () => {
  windowInterest += 1;
  return windowInterest;
};

/**
 * Make a row the window's one row reading ahead: the row before it, in any list, lets go of
 * what it hasn't sent. Returns the way to let go of this one.
 */
export function claimWindowRow(release: () => void): () => void {
  const previous = windowRow;
  windowRow = null;
  previous?.();
  const own = () => {
    if (windowRow === own) windowRow = null;
    release();
  };
  windowRow = own;
  return own;
}

/** Forget this window's rows read ahead, for tests. */
export function resetRowReadAheadForTests(): void {
  windowStarts.length = 0;
  windowRow = null;
  windowInterest = 0;
}

/** What one rest did: read the row's Changes ahead, or why it didn't. */
export type RowReadAheadOutcome = "started" | "capped" | "held";

/**
 * The console line a bug report carries for one read-ahead: closed values only, never the
 * repository, the pull request or an account.
 */
export function formatRowReadAhead(record: {
  trigger: RowReadAheadTrigger;
  outcome: RowReadAheadOutcome;
  /** How many of the row's files and patch reads it sent; the rest were cached and fresh. */
  reads: number;
}): string {
  return `[omnigent] pull request row read ahead trigger=${record.trigger} outcome=${record.outcome} reads=${record.reads}`;
}
