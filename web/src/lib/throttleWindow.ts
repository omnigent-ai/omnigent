// One rate-limit window per page. Every 429 opens or extends it for the
// longer of the response's Retry-After and a jittered backoff that doubles
// each time a retry is turned away again and starts over after a success.
// Query retries and stream and socket reconnects wait it out, so the page's
// panels back off together instead of each on its own short clock.
// Three 429s in a row mark the page rate limited until a request gets through.

/** First backoff after a 429, before jitter. */
export const RATE_LIMIT_BASE_MS = 1_000;
/** Longest backoff after 429s in a row, before jitter. */
export const RATE_LIMIT_MAX_MS = 30_000;
/** Longest Retry-After honored; a larger hint is capped here. */
export const RETRY_AFTER_MAX_MS = 60_000;
/** Extra wait added on top of the window, as a fraction of what remains. */
export const RATE_LIMIT_WAIT_JITTER = 0.25;
/** 429s in a row, with no success between them, before the page counts as rate limited. */
export const RATE_LIMITED_AFTER_REFUSALS = 3;

/** Longest a rate-limited action waits, from its first refusal, before it gives up. */
export const RATE_LIMITED_WAIT_MAX_MS = 60_000;

/**
 * How long before the time budget ends its last try comes, so a timer that fires a
 * little late still sends it: the callers send nothing once the budget has passed.
 */
export const RATE_LIMITED_FINAL_TRY_LEAD_MS = 1_000;

/**
 * When a rate-limited action makes its last try, once its next wait would end past
 * the time budget: at the budget's edge, unless the server's hint (or a second
 * without one) already reaches past it. Refused at the edge, the next call gives up.
 *
 * @param since - When the budget started: the action's first refusal.
 * @param retryAfterMs - The latest refusal's `Retry-After`, or 0 when it gave none.
 * @param now - Clock, for tests.
 * @returns The last try's time (epoch ms), or `null` to give up.
 */
export function rateLimitedFinalTryAt(
  since: number,
  retryAfterMs: number,
  now: number = Date.now(),
): number | null {
  const edge = since + RATE_LIMITED_WAIT_MAX_MS - RATE_LIMITED_FINAL_TRY_LEAD_MS;
  return now + Math.max(retryAfterMs, RATE_LIMIT_BASE_MS) > edge ? null : edge;
}

let limitedUntil = 0;
// How long the latest window was; the backoff decays only after that long quiet.
let lastWindowMs = 0;
// 429s that each came after the previous window passed.
let refusals = 0;
// Every 429 since the last success; a scattered 429 among successes isn't a limit.
let refusalsInARow = 0;
// Every 429 the page has seen, so a caller can tell whether its request was one.
let refusalCount = 0;
let pageRateLimited = false;
const rateLimitListeners = new Set<(rateLimited: boolean) => void>();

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
  // A 429 inside the open window belongs to the same burst; only a retry
  // that is turned away again lengthens the wait, with or without a hint.
  if (now >= limitedUntil) refusals += 1;
  const base = Math.min(RATE_LIMIT_BASE_MS * 2 ** (refusals - 1), RATE_LIMIT_MAX_MS);
  const backoffMs = base / 2 + Math.random() * base;
  // A short hint (a proxy's `Retry-After: 1`) can't undercut the backoff.
  const hintMs = retryAfterMs !== null ? Math.min(retryAfterMs, RETRY_AFTER_MAX_MS) : 0;
  const windowMs = Math.max(hintMs, backoffMs);
  if (now + windowMs > limitedUntil) {
    limitedUntil = now + windowMs;
    lastWindowMs = windowMs;
  }
  refusalCount += 1;
  refusalsInARow += 1;
  if (refusalsInARow >= RATE_LIMITED_AFTER_REFUSALS) setPageRateLimited(true);
  for (const listener of windowListeners) listener();
}

const windowListeners = new Set<() => void>();

/** Call *listener* on each 429, after it opened or lengthened the page's wait. */
export function subscribeRateLimitRefusals(listener: () => void): () => void {
  windowListeners.add(listener);
  return () => {
    windowListeners.delete(listener);
  };
}

const rateLimitRecoveries = new Set<() => Promise<boolean>>();

/**
 * Let the page's rate-limit recovery retry a read that lives outside the query cache.
 *
 * @param retry - Tries the read again; resolves true when it was refused with 429 again.
 * @returns Unregister, once the read has recovered or left the screen.
 */
export function registerRateLimitRecovery(retry: () => Promise<boolean>): () => void {
  rateLimitRecoveries.add(retry);
  return () => {
    rateLimitRecoveries.delete(retry);
  };
}

/** Retry the registered reads one at a time; resolves true at the first new 429. */
export async function runRateLimitRecoveries(): Promise<boolean> {
  for (const retry of [...rateLimitRecoveries]) {
    // Sequential by design: stop at the first read the server refuses again.
    // oxlint-disable-next-line no-await-in-loop
    if (rateLimitRecoveries.has(retry) && (await retry())) return true;
  }
  return false;
}

/**
 * A request got through: the page no longer counts as rate limited. The backoff
 * starts over only after a full window's length of quiet past the window, since
 * one success can be a request sent before the limit hit or to a route it spares.
 */
export function noteAnswered(): void {
  refusalsInARow = 0;
  if (Date.now() >= limitedUntil + lastWindowMs) refusals = 0;
  setPageRateLimited(false);
}

/** Stop marking the page rate limited once its wait passed and nothing it retried was refused. */
export function clearPageRateLimited(): void {
  refusalsInARow = 0;
  setPageRateLimited(false);
}

function setPageRateLimited(rateLimited: boolean): void {
  if (pageRateLimited === rateLimited) return;
  pageRateLimited = rateLimited;
  for (const listener of rateLimitListeners) listener(rateLimited);
}

/** How many 429s the page has seen; it grows by one for each. */
export function rateLimitRefusalCount(): number {
  return refusalCount;
}

/** Whether the page's requests keep being refused with 429. */
export function isPageRateLimited(): boolean {
  return pageRateLimited;
}

/**
 * Hear when the page becomes rate limited, and when a request gets through again.
 *
 * @param listener - Called with `true` once 429s keep coming, then `false` on the next success.
 * @returns Unsubscribe.
 */
export function subscribePageRateLimit(listener: (rateLimited: boolean) => void): () => void {
  rateLimitListeners.add(listener);
  return () => rateLimitListeners.delete(listener);
}

/** What's left of the window, without jitter, for showing when the next retry comes. */
export function rateLimitRemainingMs(): number {
  return Math.max(0, limitedUntil - Date.now());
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
  lastWindowMs = 0;
  refusals = 0;
  refusalsInARow = 0;
  pageRateLimited = false;
  rateLimitListeners.clear();
  rateLimitRecoveries.clear();
}
