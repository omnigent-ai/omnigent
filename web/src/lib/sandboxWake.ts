import { type PostEventResponse, retrySession } from "@/lib/sessionsApi";

// One wake request per session; joiners share its answer, and only its creator releases it.
const sandboxWakeRequests = new Map<string, Promise<PostEventResponse>>();

/**
 * Send `retry_session` to wake *sessionId*'s sandbox, or join the one in flight. A joiner
 * gets its own promise of the same answer, so {@link abandonSandboxWake} ignores it.
 */
export function wakeSandboxSession(sessionId: string): Promise<PostEventResponse> {
  const running = sandboxWakeRequests.get(sessionId);
  if (running) {
    const joined = running.then();
    // Its caller may wait on it later; the creator's caller already handles the answer.
    joined.catch(() => {});
    return joined;
  }
  const request = retrySession(sessionId).finally(() => {
    if (sandboxWakeRequests.get(sessionId) === request) sandboxWakeRequests.delete(sessionId);
  });
  sandboxWakeRequests.set(sessionId, request);
  return request;
}

/**
 * Stop sharing `request`, a wake its creator gave up waiting for, so the next wake asks again.
 * A joiner's promise releases nothing.
 */
export function abandonSandboxWake(sessionId: string, request: Promise<PostEventResponse>): void {
  if (sandboxWakeRequests.get(sessionId) === request) sandboxWakeRequests.delete(sessionId);
}
