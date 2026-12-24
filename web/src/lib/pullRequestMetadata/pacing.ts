// How often an entry is confirmed on its own while it's shown. The browser's clock schedules
// reads; only the host's `read_at` orders answers.

import type { CatalogEntry } from "./types";

export const SECOND_MS = 1000;
export const MINUTE_MS = 60 * SECOND_MS;
export const HOUR_MS = 60 * MINUTE_MS;
export const DAY_MS = 24 * HOUR_MS;

/** Due times round up to this, so pull requests due together share one call. */
export const DUE_STEP_MS = 5 * SECOND_MS;
/** CI asked about less recently than this is read again with the next confirmation. */
export const CI_CONFIRM_MS = 30 * MINUTE_MS;
/** A tab nobody has used for this long checks pending CI every 15 minutes and the rest hourly. */
export const IDLE_AFTER_MS = 3 * MINUTE_MS;
/** A row the user hovers isn't read for it again within this long of this tab's last answer. */
export const HOVER_COOLDOWN_MS = MINUTE_MS;
/** Pending CI is checked this long after its last read, doubling while it stays pending. */
export const PENDING_CI_FIRST_MS = 3 * MINUTE_MS;
export const PENDING_CI_MAX_MS = 15 * MINUTE_MS;
/**
 * The backstop: a shown open pull request is confirmed at least this often in an idle tab,
 * and its review states read at least this often, whatever else says they're current.
 */
export const BACKSTOP_MS = 60 * MINUTE_MS;

/** What the tab asking for a key is doing. */
export interface Activity {
  /** The tab is shown. */
  visible: boolean;
  /** How long since the person last used the tab. */
  idleMs: number;
}

/**
 * How long after an entry's last answer to confirm it on its own, or null for never on its
 * own (closed, merged and missing ones): open pull requests every 15 minutes, drafts
 * every 30, pending CI from 3 minutes doubling to 15. An idle tab watches pending CI every
 * 15 minutes and the rest hourly.
 *
 * @param pendingReads How many reads in a row have found its CI still pending.
 */
export function confirmationInterval(
  entry: CatalogEntry,
  activity: Activity,
  pendingReads = 0,
): number | null {
  if (entry.status === "missing") return null;
  const { state, isDraft, ci } = entry.data;
  // Without a state, it's read as open so it isn't left stale.
  if (state === "MERGED" || state === "CLOSED") return null;
  if (ci?.rollup === "pending")
    return activity.idleMs >= IDLE_AFTER_MS
      ? PENDING_CI_MAX_MS
      : Math.min(PENDING_CI_FIRST_MS * 2 ** pendingReads, PENDING_CI_MAX_MS);
  if (activity.idleMs >= IDLE_AFTER_MS) return BACKSTOP_MS;
  return isDraft ? 30 * MINUTE_MS : 15 * MINUTE_MS;
}

/** `time` rounded up to the next due step. */
export function roundDue(time: number): number {
  return Math.ceil(time / DUE_STEP_MS) * DUE_STEP_MS;
}

/**
 * Whether a confirmation asks the host to read CI with GraphQL: CI isn't known for the head
 * the entry holds, is pending, is still owed by a read the host held back or couldn't make,
 * or wasn't asked about for a while. `askedAt` is on the browser's clock.
 */
export function readsCi(
  entry: CatalogEntry,
  ci: { askedAt?: number; owed?: boolean },
  now: number,
): boolean {
  const known = entry.data.ci;
  if (!known || known.headSha !== entry.data.headSha || known.rollup === "pending") return true;
  return ci.owed === true || ci.askedAt === undefined || now - ci.askedAt >= CI_CONFIRM_MS;
}
