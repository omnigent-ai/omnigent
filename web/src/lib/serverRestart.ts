import { noteAnswered, noteRateLimited, parseRetryAfterMs } from "./throttleWindow";

// Gateway failures and dropped connections can mark a server restart. Structured
// application errors, including a runner's 503, keep their original meaning.
export const SERVER_RESTART_MESSAGE = "Omnigent is restarting. Your session will resume shortly.";
export const SERVER_RESTART_EVENT = "omnigent:server-restart";
export const SERVER_ANSWER_EVENT = "omnigent:server-answer";

export function isRestartResponse(response: Response): boolean {
  return (
    [502, 503, 504].includes(response.status) &&
    !response.headers?.get("content-type")?.toLowerCase().includes("json")
  );
}

export function isNetworkFailure(error: unknown): boolean {
  return (
    error instanceof TypeError &&
    /failed to fetch|networkerror|network error|load failed/i.test(error.message)
  );
}

const recoveryListeners = new Set<() => void>();
// Requests since the last success that were refused (429), hit a restart, or got no answer.
let failuresSinceSuccess = 0;

/**
 * Call *listener* when a request succeeds after earlier ones failed: a rate limit
 * lifted, or a restarted server is back. Successes with no failure before them don't count.
 */
export function subscribeServerRecovered(listener: () => void): () => void {
  recoveryListeners.add(listener);
  return () => {
    recoveryListeners.delete(listener);
  };
}

export function notifyServerAnswer(restarting: boolean): void {
  if (typeof window !== "undefined") {
    window.dispatchEvent(new Event(restarting ? SERVER_RESTART_EVENT : SERVER_ANSWER_EVENT));
  }
}

// HTTP application requests are observed once: authenticatedFetch, direct identity
// reads, resolveServerInfo and accountsApi. WebSocket channels recover separately
// and neither count toward nor reset this streak.
export async function observeServerResponse(
  request: () => Promise<Response>,
  signal?: AbortSignal | null,
): Promise<Response> {
  try {
    const response = await request();
    if (!signal?.aborted) {
      const restarting = isRestartResponse(response);
      notifyServerAnswer(restarting);
      // Every 429 is a rate limit, whatever its body, and holds back the page's retries.
      if (response.status === 429) {
        failuresSinceSuccess += 1;
        noteRateLimited(parseRetryAfterMs(response.headers?.get("Retry-After") ?? null));
      } else if (response.ok) {
        noteAnswered();
        const recovered = failuresSinceSuccess > 0;
        failuresSinceSuccess = 0;
        if (recovered) for (const listener of recoveryListeners) listener();
      } else if (restarting) {
        failuresSinceSuccess += 1;
      }
    }
    return response;
  } catch (error) {
    if (!signal?.aborted && isNetworkFailure(error)) {
      failuresSinceSuccess += 1;
      notifyServerAnswer(true);
    }
    throw error;
  }
}
