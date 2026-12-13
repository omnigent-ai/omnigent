// When to retry a user's action that the server refused with 429. A 429 means
// the server didn't accept the request, so retrying it can't duplicate it.

import { QUERY_RETRY_BASE_MS, queryRetryDelay } from "./queryRetry";
import type { ApiError } from "./sessionsApi";

import { RATE_LIMITED_WAIT_MAX_MS } from "./throttleWindow";

export { RATE_LIMITED_WAIT_MAX_MS };

/**
 * How long before the time budget ends its last try comes, so a timer that fires a
 * little late still sends it: the callers send nothing once the budget has passed.
 */
export const RATE_LIMITED_FINAL_TRY_LEAD_MS = 1_000;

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
 * lasts. Only the time budget ends the retries. A wait that would end past it
 * is cut to the budget's edge, for one last try, when the hint (or a second
 * without one) still allows it.
 *
 * @param err - The 429.
 * @param prior - Earlier retries of this action, if any.
 * @param now - Clock, for tests.
 * @returns The retry time (epoch ms) and the updated count, or `null` once
 *   even the last try would come past the time budget.
 */
export function rateLimitedRetryAt(
  err: ApiError,
  prior: RateLimitedRetries | undefined,
  now: number = Date.now(),
): { at: number; retries: number; since: number } | null {
  const retries = prior?.retries ?? 0;
  const since = prior?.since ?? now;
  const delay = Math.max(queryRetryDelay(retries, null), queryRetryDelay(retries, err));
  if (now + delay - since < RATE_LIMITED_WAIT_MAX_MS) {
    return { at: now + delay, retries: retries + 1, since };
  }
  // The next wait would end past the budget: one last try at its edge instead, unless
  // the hint (or a second) reaches past it. Refused at the edge, the next gives up.
  const edge = since + RATE_LIMITED_WAIT_MAX_MS - RATE_LIMITED_FINAL_TRY_LEAD_MS;
  if (now + Math.max(err.retryAfterMs ?? 0, QUERY_RETRY_BASE_MS) > edge) return null;
  return { at: edge, retries: retries + 1, since };
}
