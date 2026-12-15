import { ApiError, WRONG_REPLICA_CODE } from "@/lib/apiError";
import { isNetworkFailure } from "@/lib/serverRestart";
import { rateLimitWaitMs } from "@/lib/throttleWindow";

// Pacing for automatic query retries. The delay doubles from 1 s up to 30 s and
// is jittered to 50–150% of that, so clients that failed together (a pod
// restart, a throttling burst) don't come back together. A server's
// Retry-After wins, stretched by up to a quarter for the same reason.

export const QUERY_RETRY_BASE_MS = 1_000;
export const QUERY_RETRY_MAX_MS = 30_000;
/** Longest Retry-After wait; a larger hint is capped here, before jitter. */
export const QUERY_RETRY_AFTER_MAX_MS = 60_000;
/** Extra wait added on top of a Retry-After, as a fraction of it. */
export const RETRY_AFTER_JITTER = 0.25;

// Client errors that a retry can fix: request timeout, too early, throttled.
const RETRYABLE_CLIENT_STATUSES = new Set([408, 425, 429]);
// Refusals the same request meets again: no session, no access, no such route.
const LASTING_REFUSAL_STATUSES = new Set([401, 403, 404]);
// A gateway's answer while the server is briefly away: a pod rolling, a proxy blip.
const GATEWAY_STATUSES = new Set([502, 503, 504]);

/** Retries for a transient failure while `transient_read_retries` is off, as before it. */
export const QUERY_QUICK_RETRIES = 3;
/**
 * Retries for a transient failure with `transient_read_retries` on: as many as the
 * doubling schedule fits in the 60 s read budget (1 + 2 + 4 + 8 + 16 s).
 */
export const QUERY_READ_BUDGET_RETRIES = 5;
/** Retries for a 500 or another server error: a real bug shouldn't be retried for a minute. */
export const QUERY_SERVER_ERROR_RETRIES = 2;

// Whether the server's info turns on `transient_read_retries`; read at each failure.
// The server-info module sets it, since it already depends on this one.
let transientReadRetries: () => boolean = () => false;

/**
 * Say where to read `transient_read_retries` from.
 *
 * @param enabled - Whether the flag is on right now.
 */
export function readTransientReadRetriesFrom(enabled: () => boolean): void {
  transientReadRetries = enabled;
}

/**
 * The HTTP status a failed request got, from an {@link ApiError} or from the bare
 * status line (`${res.status} ${res.statusText}`) many reads throw.
 */
function requestStatus(error: unknown): number | null {
  if (error instanceof ApiError) return error.status;
  if (!(error instanceof Error)) return null;
  const statusLine = /^([45]\d\d)(?: |$)/.exec(error.message);
  return statusLine ? Number(statusLine[1]) : null;
}

/**
 * Whether repeating a failed request can succeed.
 *
 * @param error - The query's error.
 * @returns `false` for a client error the same request will hit again (bad
 *   input, missing session, no access, a ban); `true` for 5xx, throttling,
 *   `wrong_replica`, network failures, and errors without a status.
 */
export function isRetryableRequestError(error: unknown): boolean {
  // A 400 `wrong_replica` is routing, not the request: it clears once Dicer
  // finishes reassigning keys, e.g. while pods roll.
  if (error instanceof ApiError && error.code === WRONG_REPLICA_CODE) return true;
  const status = requestStatus(error);
  return status === null || status >= 500 || RETRYABLE_CLIENT_STATUSES.has(status);
}

/**
 * Whether a failure says the server is briefly unreachable or busy, not that the
 * request is wrong: a gateway's 502, 503 or 504, a dropped connection, a request
 * timeout, throttling, or `wrong_replica`. Such a read rides out the read budget.
 */
export function isTransientRequestError(error: unknown): boolean {
  if (error instanceof ApiError && error.code === WRONG_REPLICA_CODE) return true;
  const status = requestStatus(error);
  if (status === null) return isNetworkFailure(error);
  return GATEWAY_STATUSES.has(status) || RETRYABLE_CLIENT_STATUSES.has(status);
}

/**
 * Whether a query retries after failure number `failureCount + 1`; the default
 * `retry` for every query.
 *
 * - A client error (4xx other than 408, 425 and 429) or a ban: never.
 * - A transient failure ({@link isTransientRequestError}): 3 times, or through the
 *   60 s read budget with `transient_read_retries` on.
 * - A 500 or another server error: twice.
 * - An error without a status: 3 times, as before.
 *
 * @param failureCount - Failures so far, starting at 0.
 * @param error - The latest failure.
 */
export function shouldRetryQuery(failureCount: number, error: unknown): boolean {
  if (!isRetryableRequestError(error)) return false;
  if (isTransientRequestError(error)) {
    const retries = transientReadRetries() ? QUERY_READ_BUDGET_RETRIES : QUERY_QUICK_RETRIES;
    return failureCount < retries;
  }
  if (requestStatus(error) !== null) return failureCount < QUERY_SERVER_ERROR_RETRIES;
  return failureCount < QUERY_QUICK_RETRIES;
}

// The shared rule, and per-query rules that defer to it (`narrowSharedRetry`,
// `deferToSharedRetry`).
const sharedRetryRules = new WeakSet<object>([shouldRetryQuery]);

/**
 * A query's own `retry` that stops where {@link shouldRetryQuery} does, and sooner
 * on `terminal`. Its reads that gave up on a transient failure are re-read by the
 * recovery pass too, like reads on the shared rule.
 *
 * @param terminal - Failures that a retry can't fix for this query.
 */
export function narrowSharedRetry(
  terminal: (error: unknown) => boolean,
): (failureCount: number, error: unknown) => boolean {
  const retry = (failureCount: number, error: unknown): boolean =>
    !terminal(error) && shouldRetryQuery(failureCount, error);
  sharedRetryRules.add(retry);
  return retry;
}

/**
 * A query's own `retry` that decides the failures `own` answers for, and leaves the
 * rest (`own` returns `undefined`) to {@link shouldRetryQuery}. Its reads that gave
 * up on a transient failure are re-read by the recovery pass too.
 *
 * The pass re-reads any transient failure that gave up, so `own` should decide only
 * failures that aren't transient (`isTransientRequestError`).
 *
 * @param own - This query's decision for a failure, or `undefined` for the shared rule's.
 */
export function deferToSharedRetry(
  own: (failureCount: number, error: unknown) => boolean | undefined,
): (failureCount: number, error: unknown) => boolean {
  const retry = (failureCount: number, error: unknown): boolean =>
    own(failureCount, error) ?? shouldRetryQuery(failureCount, error);
  sharedRetryRules.add(retry);
  return retry;
}

/** Whether a query's `retry` is the shared rule or one that defers to it. */
export function followsSharedRetry(retry: unknown): boolean {
  return typeof retry === "function" && sharedRetryRules.has(retry);
}

/**
 * Whether the server refused a request for good: no session, no access, or no
 * such route. A read that hits one stops polling and hides what it showed.
 *
 * @param error - The query's or request's error.
 * @returns `true` for an `ApiError` with status 401, 403 or 404.
 */
export function isLastingRefusal(error: unknown): error is ApiError & { status: 401 | 403 | 404 } {
  return error instanceof ApiError && LASTING_REFUSAL_STATUSES.has(error.status);
}

/**
 * Delay before retry number `failureCount + 1`; the default `retryDelay` for
 * every query.
 *
 * @param failureCount - Failures so far, starting at 0.
 * @param error - The failure, whose Retry-After takes precedence.
 * @returns The jittered delay in milliseconds, never shorter than the page's
 *   open rate-limit window.
 */
export function queryRetryDelay(failureCount: number, error: unknown): number {
  return Math.max(ownRetryDelay(failureCount, error), rateLimitWaitMs());
}

function ownRetryDelay(failureCount: number, error: unknown): number {
  if (error instanceof ApiError && error.retryAfterMs !== null) {
    // Every throttled client got the same hint; stretch it by up to a quarter
    // so they don't all return in the same second.
    const wait = Math.min(error.retryAfterMs, QUERY_RETRY_AFTER_MAX_MS);
    return wait + Math.random() * wait * RETRY_AFTER_JITTER;
  }
  const base = Math.min(QUERY_RETRY_BASE_MS * 2 ** failureCount, QUERY_RETRY_MAX_MS);
  return base / 2 + Math.random() * base;
}

/**
 * Default query options shared by the standalone app and the embed. Chat-tuned:
 * 30 s fresh, no window-focus refetch (noisy for chat), paced retries.
 */
export const APP_QUERY_DEFAULTS = {
  staleTime: 30_000,
  refetchOnWindowFocus: false,
  retry: shouldRetryQuery,
  retryDelay: queryRetryDelay,
} as const;
