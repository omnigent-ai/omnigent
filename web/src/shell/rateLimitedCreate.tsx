// A new session the rate limiter refuses (429) was never seen by the server, so
// sending the same create again can't make a second session. The create waits
// out the limit with a countdown and goes again on its own, up to the shared
// retry budget, then gives up with a calm "not created".

import { useEffect, useState } from "react";
import { toast } from "sonner";
import {
  RATE_LIMITED_WAIT_MAX_MS,
  rateLimitedRetryAt,
  type RateLimitedRetries,
} from "@/lib/rateLimitedRetry";
import { formatDuration } from "@/lib/relativeTime";
import { ApiError, parseRetryAfterMs } from "@/lib/sessionsApi";

/** The notice for a create the rate limiter kept refusing: no session was made. */
export function rateLimitedCreateMessage(retryAfterMs: number | null): string {
  const next =
    retryAfterMs !== null && retryAfterMs > 0
      ? `in ${formatDuration(Math.ceil(retryAfterMs / 1_000))}`
      : "shortly";
  return `Rate limited: session not created. Try again ${next}.`;
}

/** "Rate limited, retrying in 3s", counting down to a refused create's next try. */
function CreateRetryCountdown({ retryAt }: { retryAt: number }) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 1_000);
    return () => window.clearInterval(timer);
  }, []);
  const seconds = Math.ceil((retryAt - now) / 1_000);
  return (
    <span>
      {seconds > 0
        ? `Rate limited, retrying in ${formatDuration(seconds)}`
        : "Rate limited, retrying…"}
    </span>
  );
}

/**
 * Send a session create, and send it again while the rate limiter refuses it.
 *
 * Each wait is the shared rate-limited retry's (the longer of `Retry-After` and
 * a growing backoff), shown as a countdown toast. Only a 429 is retried: any
 * other answer, or a network failure, goes back to the caller as before.
 *
 * @param send - Sends the create; called once per try.
 * @param toastId - Identifies this create's countdown toast.
 * @returns The last answer: a success, another failure, or the 429 the
 *   retries ran out on.
 */
export async function createWithRateLimitRetries(
  send: () => Promise<Response>,
  toastId: string,
): Promise<Response> {
  try {
    return await sendRetryingRateLimits(send, toastId, undefined);
  } finally {
    toast.dismiss(toastId);
  }
}

async function sendRetryingRateLimits(
  send: () => Promise<Response>,
  toastId: string,
  retries: RateLimitedRetries | undefined,
): Promise<Response> {
  const response = await send();
  if (response.status !== 429) return response;
  const retryAfterMs = parseRetryAfterMs(response.headers?.get("Retry-After") ?? null);
  const next = rateLimitedRetryAt(
    new ApiError("Too many requests", 429, null, retryAfterMs),
    retries,
  );
  if (next === null) return response;
  toast(<CreateRetryCountdown retryAt={next.at} />, {
    id: toastId,
    duration: Number.POSITIVE_INFINITY,
    testId: "create-rate-limited",
  });
  await new Promise((resolve) => {
    setTimeout(resolve, Math.max(0, next.at - Date.now()));
  });
  // A timer that fired late (a hidden tab, a sleeping laptop) doesn't stretch the budget.
  if (Date.now() - next.since >= RATE_LIMITED_WAIT_MAX_MS) return response;
  return sendRetryingRateLimits(send, toastId, next);
}
