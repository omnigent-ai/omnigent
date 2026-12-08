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
