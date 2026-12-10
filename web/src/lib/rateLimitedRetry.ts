// When to retry a user's action that the server refused with 429. A 429 means
// the server didn't accept the request, so retrying it can't duplicate it.

import { queryRetryDelay } from "./queryRetry";
import type { ApiError } from "./sessionsApi";

/** Most automatic retries of one rate-limited action. */
export const RATE_LIMITED_RETRIES_MAX = 4;
/** Longest a rate-limited action waits, from its first refusal, before it gives up. */
export const RATE_LIMITED_WAIT_MAX_MS = 60_000;

/** A rate-limited action's automatic retries so far, and when its first refusal came. */
export interface RateLimitedRetries {
  retries: number;
  since?: number;
}

/**
 * When to retry an action the server refused with 429, or `null` to give up.
 *
 * Waits the longer of the growing jittered backoff and the `Retry-After` hint:
 * a hint alone (often 1 s) would retry at a fixed rate however long the limit
 * lasts.
 *
 * @param err - The 429.
 * @param prior - Earlier retries of this action, if any.
 * @param now - Clock, for tests.
 * @returns The retry time (epoch ms) and the updated count, or `null` once
 *   another wait would pass the retry or time budget.
 */
export function rateLimitedRetryAt(
  err: ApiError,
  prior: RateLimitedRetries | undefined,
  now: number = Date.now(),
): { at: number; retries: number; since: number } | null {
  const retries = prior?.retries ?? 0;
  const since = prior?.since ?? now;
  if (retries >= RATE_LIMITED_RETRIES_MAX) return null;
  const delay = Math.max(queryRetryDelay(retries, null), queryRetryDelay(retries, err));
  if (now + delay - since >= RATE_LIMITED_WAIT_MAX_MS) return null;
  return { at: now + delay, retries: retries + 1, since };
}
