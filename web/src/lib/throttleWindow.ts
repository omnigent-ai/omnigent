// One rate-limit window per page. Every 429 opens or extends it: for the
// response's Retry-After when it sends one, otherwise for a jittered backoff
// that doubles each time a retry is turned away again and starts over after a
// success. Query retries and stream and socket reconnects wait it out, so the
// page's panels back off together instead of each on its own short clock.

/** First wait for a 429 without a Retry-After, before jitter. */
export const RATE_LIMIT_BASE_MS = 1_000;
/** Longest wait for a 429 without a Retry-After, before jitter. */
export const RATE_LIMIT_MAX_MS = 30_000;
/** Longest Retry-After honored; a larger hint is capped here. */
export const RETRY_AFTER_MAX_MS = 60_000;
/** Extra wait added on top of the window, as a fraction of what remains. */
export const RATE_LIMIT_WAIT_JITTER = 0.25;

let limitedUntil = 0;
// 429s without a Retry-After that each came after the previous window passed.
let refusals = 0;

const IMF_FIXDATE =
  /^(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun), \d{2} (?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) \d{4} \d{2}:\d{2}:\d{2} GMT$/;

/**
 * Parse a `Retry-After` header, either delta-seconds or an HTTP date.
 *
 * @param value - The header value, or `null` when absent.
 * @param now - Clock for the HTTP-date form.
 * @returns Milliseconds to wait, or `null` when absent or malformed.
 */
export function parseRetryAfterMs(value: string | null, now: number = Date.now()): number | null {
  if (value === null) return null;
  const trimmed = value.trim();
  if (/^\d+$/.test(trimmed)) return Number(trimmed) * 1_000;
  // Only IMF-fixdate, the form RFC 9110 requires senders to use. Date.parse
  // accepts far more ("-1", "Mon 1", "January 1, 2027"), and a misread hint
  // would skip or stretch the backoff; anything else falls back to it.
  if (!IMF_FIXDATE.test(trimmed)) return null;
  const date = Date.parse(trimmed);
  return Number.isNaN(date) ? null : Math.max(0, date - now);
}

/**
 * The wait a rate-limit WebSocket close (1013) asks for in its reason, e.g.
 * `{"code":"rate_limited","limit":"ws_connect","retry_after_s":5}`.
 *
 * @param reason - The close reason.
 * @returns Milliseconds to wait, or `null` when the reason names none.
 */
export function closeReasonRetryAfterMs(reason: string): number | null {
  try {
    const seconds = (JSON.parse(reason) as { retry_after_s?: unknown }).retry_after_s;
    return typeof seconds === "number" && Number.isFinite(seconds) && seconds > 0
      ? seconds * 1_000
      : null;
  } catch {
    return null;
  }
}

/**
 * Open or extend the window for a rate-limited answer.
 *
 * @param retryAfterMs - The answer's requested wait, or `null` when it gave none.
 */
export function noteRateLimited(retryAfterMs: number | null): void {
  const now = Date.now();
  let waitMs: number;
  if (retryAfterMs !== null && retryAfterMs > 0) {
    waitMs = Math.min(retryAfterMs, RETRY_AFTER_MAX_MS);
  } else {
    // A 429 inside the open window belongs to the same burst; only a retry
    // that is turned away again lengthens the wait.
    if (now >= limitedUntil) refusals += 1;
    const base = Math.min(RATE_LIMIT_BASE_MS * 2 ** (refusals - 1), RATE_LIMIT_MAX_MS);
    waitMs = base / 2 + Math.random() * base;
  }
  limitedUntil = Math.max(limitedUntil, now + waitMs);
}

/** A request got through, so a 429 after the window starts the backoff over. */
export function noteAnswered(): void {
  // A success inside the window can be a request sent before the limit hit.
  if (Date.now() >= limitedUntil) refusals = 0;
}

/**
 * How long a retry or reconnect should still wait for the window.
 *
 * @returns The remaining wait stretched by up to {@link RATE_LIMIT_WAIT_JITTER}, so
 *   retries sharing the window don't all fire at its end; 0 when none is open.
 */
export function rateLimitWaitMs(): number {
  const remaining = limitedUntil - Date.now();
  return remaining > 0 ? remaining * (1 + Math.random() * RATE_LIMIT_WAIT_JITTER) : 0;
}

/** Close the window and forget past refusals (tests only). */
export function resetRateLimitWindowForTests(): void {
  limitedUntil = 0;
  refusals = 0;
}
