import { rateLimitWaitMs } from "@/lib/throttleWindow";

// Reconnect backoff shared by the session-updates WebSocket and the chat SSE
// pump. Visible retries jitter to 50–100% of the capped 250 ms → 5 s delay; a
// hidden page has nothing to refresh, so every retry waits a stretched 45–60 s.

export const RECONNECT_BASE_MS = 250;
export const RECONNECT_MAX_MS = 5_000;
// The updates socket can't see a refused upgrade's 429 (it reads as a dropped
// connection). After about a minute of opens that never stayed up, its cap
// stretches toward 30 s; a short outage such as a restart never gets there.
export const RECONNECT_STRETCH_AFTER = 20;
export const RECONNECT_STRETCHED_MAX_MS = 30_000;
export const HIDDEN_RECONNECT_MS = 60_000;
// Spread hidden retries over the last quarter of the window so tabs that were
// hidden together don't redial together.
export const HIDDEN_RECONNECT_JITTER_MS = 15_000;

/** Whether the document is hidden (always `false` outside a DOM). */
export function isPageHidden(): boolean {
  return typeof document !== "undefined" && document.hidden;
}

/**
 * Delay before the next reconnect. Visible pages back off from the base,
 * doubling per failure up to the cap; while `hidden`, every retry waits the
 * stretched cadence.
 *
 * @param failedAttempts - Consecutive failed opens so far, starting at 1.
 * @param hidden - Whether the page is hidden; defaults to the live document state.
 * @param stretch - Let the cap grow past {@link RECONNECT_MAX_MS} after
 *   {@link RECONNECT_STRETCH_AFTER} failures in a row.
 * @returns The jittered delay in milliseconds, never shorter than the page's
 *   open rate-limit window.
 */
export function nextReconnectDelay(
  failedAttempts: number,
  hidden = isPageHidden(),
  stretch = false,
): number {
  return Math.max(ownReconnectDelay(failedAttempts, hidden, stretch), rateLimitWaitMs());
}

/**
 * Delay before a reconnect on the caller's own schedule, with the shared
 * jitter, hidden-page stretch and rate-limit window.
 *
 * @param scheduledMs - The caller's delay for this attempt, before jitter.
 * @param hidden - Whether the page is hidden; defaults to the live document state.
 * @returns The jittered delay in milliseconds, never shorter than the page's
 *   open rate-limit window.
 */
export function scheduledReconnectDelay(scheduledMs: number, hidden = isPageHidden()): number {
  return Math.max(
    hidden ? hiddenReconnectDelay() : jitterReconnectDelay(scheduledMs),
    rateLimitWaitMs(),
  );
}

function ownReconnectDelay(failedAttempts: number, hidden: boolean, stretch: boolean): number {
  if (hidden) return hiddenReconnectDelay();
  const beyond = stretch ? Math.max(0, failedAttempts - RECONNECT_STRETCH_AFTER) : 0;
  const cap = Math.min(RECONNECT_MAX_MS * 2 ** beyond, RECONNECT_STRETCHED_MAX_MS);
  return jitterReconnectDelay(Math.min(RECONNECT_BASE_MS * 2 ** (failedAttempts - 1), cap));
}

function hiddenReconnectDelay(): number {
  return HIDDEN_RECONNECT_MS - Math.random() * HIDDEN_RECONNECT_JITTER_MS;
}

function jitterReconnectDelay(base: number): number {
  return base / 2 + Math.random() * (base / 2);
}

/**
 * Wait out the next reconnect delay. Ends early when `signal` aborts and, for
 * a wait scheduled while hidden, within the first visible-ramp delay after the
 * page becomes visible, instead of sitting out the stretch.
 *
 * @param failedAttempts - Consecutive failed opens so far, starting at 1.
 * @param signal - Aborting it ends the wait immediately.
 * @returns Resolves when the caller should reconnect.
 */
export function awaitReconnectDelay(failedAttempts: number, signal: AbortSignal): Promise<void> {
  const hidden = isPageHidden();
  return new Promise((resolve) => {
    const finish = (): void => {
      clearTimeout(timer);
      signal.removeEventListener("abort", finish);
      if (hidden) document.removeEventListener("visibilitychange", onVisibilityChange);
      resolve();
    };
    const onVisibilityChange = (): void => {
      if (document.hidden) return;
      // Every waiting pump wakes on this one event; a short jittered delay
      // keeps them from redialing a just-failing server in the same tick.
      document.removeEventListener("visibilitychange", onVisibilityChange);
      clearTimeout(timer);
      timer = setTimeout(finish, nextReconnectDelay(1, false));
    };
    let timer = setTimeout(finish, nextReconnectDelay(failedAttempts, hidden));
    signal.addEventListener("abort", finish, { once: true });
    if (hidden) document.addEventListener("visibilitychange", onVisibilityChange);
    // Register first, then re-check: an abort that fired before the listener
    // was attached never dispatches to it.
    if (signal.aborted) finish();
  });
}
