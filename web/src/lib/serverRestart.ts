import {
  noteAnswered,
  noteIfUserBlocked,
  noteRateLimited,
  parseRetryAfterMs,
} from "./throttleWindow";
import { hostFetch } from "./host";

// A ban 403 is checked against the user's own record, which the server serves
// itself and the ban also refuses, so a runner's answer can't block the page.
const confirmUserBlocked = (signal: AbortSignal) =>
  hostFetch("/v1/me", { cache: "no-store", redirect: "manual", signal }, { hostless: true });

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
      notifyServerAnswer(isRestartResponse(response));
      // Every 429 is a rate limit, whatever its body, and holds back the page's retries.
      if (response.status === 429) {
        noteRateLimited(parseRetryAfterMs(response.headers?.get("Retry-After") ?? null));
      } else if (response.status === 403) {
        // A ban stops the page's traffic; any other 403 keeps its usual handling.
        void noteIfUserBlocked(response, confirmUserBlocked);
      } else if (response.ok) {
        noteAnswered();
      }
    }
    return response;
  } catch (error) {
    if (!signal?.aborted && isNetworkFailure(error)) {
      notifyServerAnswer(true);
    }
    throw error;
  }
}
