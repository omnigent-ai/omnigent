import { type PostEventResponse, retrySession } from "@/lib/sessionsApi";

// One sandbox wake request per session, shared by everything that wakes it
// (Reconnect host, the shared resume behind file links and the Files/Changes/Pull
// Requests tabs, the terminal's Resume, a shell tab's Resume session): a caller
// during the request joins it and gets its answer.
const sandboxWakeRequests = new Map<string, Promise<PostEventResponse>>();

/** Send `retry_session` to wake *sessionId*'s sandbox, or join the one in flight. */
export function wakeSandboxSession(sessionId: string): Promise<PostEventResponse> {
  const running = sandboxWakeRequests.get(sessionId);
  if (running) return running;
  const request = retrySession(sessionId).finally(() => {
    if (sandboxWakeRequests.get(sessionId) === request) sandboxWakeRequests.delete(sessionId);
  });
  sandboxWakeRequests.set(sessionId, request);
  return request;
}

/** Stop joining `request`, a wake its caller gave up waiting for, so the next wake asks again. */
export function abandonSandboxWake(sessionId: string, request: Promise<PostEventResponse>): void {
  if (sandboxWakeRequests.get(sessionId) === request) sandboxWakeRequests.delete(sessionId);
}
