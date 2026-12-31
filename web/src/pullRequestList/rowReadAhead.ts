// A Pull Requests list row read ahead while the user rests on it, by pointer or keyboard, so
// opening it shows its Changes at once. One row per list: the latest rest that lasts wins, and a
// row the user moved away from lets go of what it hasn't sent.

/** How long the pointer or the keyboard must rest on a row before it counts as interest. */
export const ROW_READ_AHEAD_DELAY_MS = 150;
/** At most this many rows start reading ahead a minute in a window, however fast the user moves. */
export const ROW_READ_AHEAD_PER_MINUTE = 12;

/** What rested on the row: the pointer, or the keyboard's active row. */
export type RowReadAheadTrigger = "pointer" | "keyboard";

/** Start reading `url` ahead; returns the way to end it, or null when it doesn't start. */
export type RowReadAheadStart = (url: string, trigger: RowReadAheadTrigger) => (() => void) | null;

/** What the list tells the read-ahead: where the pointer and the keyboard rest. */
export interface RowReadAhead {
  pointerEnter: (url: string) => void;
  pointerLeave: (url: string) => void;
  /** The row the keyboard acts on while the list has focus, or null. */
  focus: (url: string | null) => void;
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
  // Each source's row, and its rest still under the delay; neither cancels the other's.
  const resting: Record<RowReadAheadTrigger, string | null> = { pointer: null, keyboard: null };
  const waits: Record<RowReadAheadTrigger, (() => void) | null> = { pointer: null, keyboard: null };
  let current: { url: string; end: () => void } | null = null;

  const held = (url: string) => resting.pointer === url || resting.keyboard === url;
  const endCurrent = () => {
    current?.end();
    current = null;
  };

  /** `source` moves to `url`, or off every row; a rest that lasts replaces the current row. */
  const move = (source: RowReadAheadTrigger, url: string | null) => {
    const before = resting[source];
    if (before === url) return;
    resting[source] = url;
    waits[source]?.();
    waits[source] = null;
    if (url !== null && current?.url !== url) {
      waits[source] = setTimer(() => {
        waits[source] = null;
        if (resting[source] !== url || current?.url === url) return;
        endCurrent();
        const end = start(url, source);
        if (end) current = { url, end };
      }, delayMs);
    }
    if (before !== null && current?.url === before && !held(before)) endCurrent();
  };

  return {
    pointerEnter: (url) => move("pointer", url),
    pointerLeave: (url) => {
      if (resting.pointer === url) move("pointer", null);
    },
    focus: (url) => move("keyboard", url),
    endAll: () => {
      for (const source of ["pointer", "keyboard"] as const) {
        waits[source]?.();
        waits[source] = null;
        resting[source] = null;
      }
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

/** Forget this window's allowance, for tests. */
export function resetRowReadAheadForTests(): void {
  windowStarts.length = 0;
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
