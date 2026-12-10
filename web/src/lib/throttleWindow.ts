// One rate-limit window per page. Every 429 opens or extends it for the
// longer of the response's Retry-After and a jittered backoff that doubles
// each time a retry is turned away again and starts over after a success.
// Query retries and stream and socket reconnects wait it out, so the page's
// panels back off together instead of each on its own short clock.
//
// Its non-retryable variant is a ban: once an administrator has blocked this
// user, the page sends nothing more until it is reloaded.

/** First backoff after a 429, before jitter. */
export const RATE_LIMIT_BASE_MS = 1_000;
/** Longest backoff after 429s in a row, before jitter. */
export const RATE_LIMIT_MAX_MS = 30_000;
/** Longest Retry-After honored; a larger hint is capped here. */
export const RETRY_AFTER_MAX_MS = 60_000;
/** Extra wait added on top of the window, as a fraction of what remains. */
export const RATE_LIMIT_WAIT_JITTER = 0.25;

let limitedUntil = 0;
// 429s that each came after the previous window passed.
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
  // A 429 inside the open window belongs to the same burst; only a retry
  // that is turned away again lengthens the wait, with or without a hint.
  if (now >= limitedUntil) refusals += 1;
  const base = Math.min(RATE_LIMIT_BASE_MS * 2 ** (refusals - 1), RATE_LIMIT_MAX_MS);
  const backoffMs = base / 2 + Math.random() * base;
  // A short hint (a proxy's `Retry-After: 1`) can't undercut the backoff.
  const hintMs = retryAfterMs !== null ? Math.min(retryAfterMs, RETRY_AFTER_MAX_MS) : 0;
  limitedUntil = Math.max(limitedUntil, now + Math.max(hintMs, backoffMs));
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

/** Close the window, forget past refusals and lift a ban (tests only). */
export function resetRateLimitWindowForTests(): void {
  limitedUntil = 0;
  refusals = 0;
  blockedMessage = null;
  blockedListeners.clear();
  banCheck = null;
}

/** The `error.code` of a ban 403. */
export const USER_BLOCKED_CODE = "user_blocked";
/** The ban 403's `detail`, and its message when the server names none. */
export const USER_BLOCKED_DETAIL = "Execution is temporarily disabled by an administrator.";
/** The close code of a blocked user's WebSocket. */
export const USER_BLOCKED_CLOSE_CODE = 4004;

let blockedMessage: string | null = null;
const blockedListeners = new Set<(message: string) => void>();

/**
 * The ban message in a 403 body, matched by `error.code` or by the `detail`
 * text servers without the code send.
 *
 * @param body - The parsed response body.
 * @returns The message to show, or `null` for any other 403.
 */
export function userBlockedMessage(body: unknown): string | null {
  if (body === null || typeof body !== "object") return null;
  const { detail, error } = body as {
    detail?: unknown;
    error?: { code?: unknown; message?: unknown };
  };
  if (error?.code === USER_BLOCKED_CODE) {
    return typeof error.message === "string" && error.message.trim() !== ""
      ? error.message
      : USER_BLOCKED_DETAIL;
  }
  return detail === USER_BLOCKED_DETAIL ? USER_BLOCKED_DETAIL : null;
}

/**
 * Block the page's traffic: an administrator disabled this user. Only a reload lifts it.
 *
 * @param message - The server's message, shown to the user.
 */
export function noteUserBlocked(message: string): void {
  if (blockedMessage !== null) return;
  blockedMessage = message;
  for (const listener of blockedListeners) listener(message);
}

/** How long a ban check may wait for the server before it gives up. */
export const USER_BLOCKED_CHECK_TIMEOUT_MS = 10_000;

let banCheck: Promise<void> | null = null;

/** The ban message in *response*'s body, or `null` when it isn't a ban 403. */
export async function userBlockedMessageOf(response: Response): Promise<string | null> {
  if (response.status !== 403) return null;
  try {
    return userBlockedMessage(await response.clone().json());
  } catch {
    return null;
  }
}

/**
 * Check a ban 403 with the server, and block the page if it confirms. Any 403
 * can carry a runner's answer (a proxied file read, say), so only *confirm*'s
 * answer, from a server-owned endpoint the ban also refuses, blocks the page,
 * and its message is the one shown.
 *
 * @param response - A 403 the page received.
 * @param confirm - Reads the server-owned endpoint; aborts on its signal.
 */
export async function noteIfUserBlocked(
  response: Response,
  confirm: (signal: AbortSignal) => Promise<Response>,
): Promise<void> {
  if (blockedMessage !== null || banCheck !== null) return;
  if ((await userBlockedMessageOf(response)) === null) return;
  if (blockedMessage !== null || banCheck !== null) return;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), USER_BLOCKED_CHECK_TIMEOUT_MS);
  banCheck = (async () => {
    try {
      const message = await userBlockedMessageOf(await confirm(controller.signal));
      if (message !== null) noteUserBlocked(message);
    } catch {
      // An unanswered check leaves the page as it is; the next ban 403 checks again.
    } finally {
      clearTimeout(timer);
      banCheck = null;
    }
  })();
  await banCheck;
}

/** The ban's message while the page is blocked, else `null`. */
export function userBlocked(): string | null {
  return blockedMessage;
}

/**
 * The answer a blocked page gives its own requests instead of sending them: the
 * server's ban 403, so callers handle it as they would the real one.
 *
 * @returns The ban response, or `null` when the page isn't blocked.
 */
export function userBlockedResponse(): Response | null {
  if (blockedMessage === null) return null;
  const body = {
    detail: blockedMessage,
    error: { code: USER_BLOCKED_CODE, message: blockedMessage },
  };
  return new Response(JSON.stringify(body), {
    status: 403,
    headers: { "content-type": "application/json" },
  });
}

/**
 * Call *listener* once the page is blocked.
 *
 * @returns A function that removes the listener.
 */
export function subscribeUserBlocked(listener: (message: string) => void): () => void {
  blockedListeners.add(listener);
  return () => {
    blockedListeners.delete(listener);
  };
}
