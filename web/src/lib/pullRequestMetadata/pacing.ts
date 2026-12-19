// How often an entry is confirmed while someone looks at it. The browser's clock schedules
// reads; only the host's `read_at` orders their answers.

import type { CatalogEntry } from "./types";

export const SECOND_MS = 1000;
export const MINUTE_MS = 60 * SECOND_MS;
export const HOUR_MS = 60 * MINUTE_MS;
export const DAY_MS = 24 * HOUR_MS;

/** Due times round up to this, so pull requests due together share one call. */
export const DUE_STEP_MS = 5 * SECOND_MS;
/** CI asked about less recently than this is read again. */
export const CI_CONFIRM_MS = 5 * MINUTE_MS;
/** An open pull request's review states are read again this often while shown. */
export const REVIEWS_REFRESH_MS = 10 * MINUTE_MS;
/** An idle tab confirms this many times less often. */
export const IDLE_FACTOR = 4;
export const IDLE_AFTER_MS = 3 * MINUTE_MS;

/** What the tab asking for a key is doing. */
export interface Activity {
  /** The tab is shown. */
  visible: boolean;
  /** How long since the person last used the tab. */
  idleMs: number;
}

/**
 * How long after an entry's last answer to confirm it, or null for never automatically:
 * merged pull requests change only on Refresh, opening them, or a mutation's answer.
 */
export function confirmationInterval(entry: CatalogEntry, activity: Activity): number | null {
  const base = baseInterval(entry);
  if (base === null) return null;
  return activity.idleMs >= IDLE_AFTER_MS ? base * IDLE_FACTOR : base;
}

function baseInterval(entry: CatalogEntry): number | null {
  if (entry.status === "missing") return 10 * MINUTE_MS;
  const { state, isDraft, ci, updatedAt } = entry.data;
  if (state === "MERGED") return null;
  if (state === "CLOSED") return DAY_MS;
  if (ci?.rollup === "pending") return 30 * SECOND_MS;
  if (isDraft) return 15 * MINUTE_MS;
  // Without an update time, treat it as recently active so it isn't left stale.
  const age = updatedAt === undefined ? 0 : Date.now() - updatedAt;
  if (age < HOUR_MS) return MINUTE_MS;
  if (age < DAY_MS) return 5 * MINUTE_MS;
  return 15 * MINUTE_MS;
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
