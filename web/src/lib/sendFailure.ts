import { queryRetryDelay } from "./queryRetry";
import { formatDuration } from "./relativeTime";
import { ApiError } from "./sessionsApi";

/** Most automatic resends of one rate-limited message. */
export const RATE_LIMITED_RESENDS_MAX = 4;
/** Longest a rate-limited message waits, from its first refusal, before it gives up. */
export const RATE_LIMITED_WAIT_MAX_MS = 60_000;

/** A rate-limited message's automatic resends so far, and when its first refusal came. */
export interface RateLimitedResends {
  resends: number;
  since?: number;
}

/**
 * When to resend a message the server refused with 429, or `null` to give up.
 *
 * Waits the longer of the growing jittered backoff and the `Retry-After` hint:
 * a hint alone (often 1 s) would resend at a fixed rate however long the limit
 * lasts.
 *
 * @param err - The 429.
 * @param prior - Earlier resends of this message, if any.
 * @param now - Clock, for tests.
 * @returns The resend time (epoch ms) and the updated count, or `null` once
 *   another wait would pass the resend or time budget.
 */
export function rateLimitedResendAt(
  err: ApiError,
  prior: RateLimitedResends | undefined,
  now: number = Date.now(),
): { resendAt: number; resends: number; since: number } | null {
  const resends = prior?.resends ?? 0;
  const since = prior?.since ?? now;
  if (resends >= RATE_LIMITED_RESENDS_MAX) return null;
  const delay = Math.max(queryRetryDelay(resends, null), queryRetryDelay(resends, err));
  if (now + delay - since >= RATE_LIMITED_WAIT_MAX_MS) return null;
  return { resendAt: now + delay, resends: resends + 1, since };
}

// Mirrors the server's ErrorCode.RUNNER_UNAVAILABLE (omnigent/errors.py) —
// the 503 returned by POST /events when a host-bound runner never connects
// within the connect-grace + relaunch window.
const RUNNER_UNAVAILABLE_CODE = "runner_unavailable";

// Replace only the server's no-context fallback; preserve phase-specific detail.
const RUNNER_UNAVAILABLE_TERSE_MESSAGE = "No runner bound for session";

/**
 * Turn a thrown send failure into user-facing banner text + a code.
 *
 * Keep the runner-unavailable code and any phase-specific detail. Replace
 * only the server's no-context message with friendly copy.
 *
 * A 429 is a rate limiter turning the message away before the session saw it,
 * so it is `throttled` rather than a failure: the text says it wasn't sent and
 * names the `Retry-After` wait, promising none when the limiter sent none. It is
 * short enough for a card headline in a narrow chat column.
 */
export function describeSendFailure(err: unknown): {
  message: string;
  code: string;
  throttled?: true;
} {
  if (err instanceof ApiError && err.status === 429) {
    const retryAfterMs = err.retryAfterMs ?? 0;
    const next =
      retryAfterMs > 0 ? `in ${formatDuration(Math.ceil(retryAfterMs / 1_000))}` : "shortly";
    return {
      message: `Rate limited: not sent. Try again ${next}.`,
      code: err.code ?? "",
      throttled: true,
    };
  }
  if (err instanceof ApiError && err.code === RUNNER_UNAVAILABLE_CODE) {
    const informative = err.message && err.message !== RUNNER_UNAVAILABLE_TERSE_MESSAGE;
    return {
      message: informative
        ? err.message
        : "The runner didn't come online in time. Please try again.",
      code: RUNNER_UNAVAILABLE_CODE,
    };
  }
  if (err instanceof ApiError) {
    return { message: err.message, code: err.code ?? "" };
  }
  return { message: err instanceof Error ? err.message : String(err), code: "" };
}
