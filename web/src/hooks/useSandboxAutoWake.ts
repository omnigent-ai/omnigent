import { useEffect, useRef } from "react";

const wakeRequests = new Set<(sessionId: string) => void>();

/**
 * Whether an explicit host-requiring view action (such as picking Files,
 * Changes, or Pull Requests) may press Reconnect host for the user: the
 * sandbox is asleep, no turn is running, the viewer can edit, and no launch is
 * already under way.
 */
export function canAutoWakeSandbox({
  asleep,
  launching,
  canEdit,
  status,
}: {
  asleep: boolean;
  launching: boolean;
  canEdit: boolean;
  status: string;
}): boolean {
  return asleep && !launching && canEdit && status === "idle";
}

/** Ask the open session's view to wake its asleep sandbox, as picking the Files tab does. */
export function requestSandboxWake(sessionId: string): void {
  for (const listener of wakeRequests) listener(sessionId);
}

/**
 * Wake the open session's asleep sandbox only when an explicit host-requiring
 * action asks via {@link requestSandboxWake} (for example picking Files,
 * Changes, or Pull Requests). Merely opening a session to read messages leaves
 * the sandbox asleep.
 *
 * @param canWake Whether waking is allowed now; `null` while the session or
 *   its liveness is still loading, in which case an explicit request waits
 *   until eligibility resolves for this session.
 * @param wake Starts the wake; joins one already running.
 */
export function useSandboxAutoWake(
  sessionId: string | undefined,
  canWake: boolean | null,
  wake: () => void,
): void {
  const latest = useRef({ canWake, wake });
  latest.current = { canWake, wake };
  // Session-scoped explicit intent recorded while eligibility is still loading.
  const pendingSessionId = useRef<string | null>(null);
  if (pendingSessionId.current !== null && pendingSessionId.current !== sessionId) {
    pendingSessionId.current = null;
  }

  useEffect(() => {
    if (!sessionId) return;
    const onRequest = (requested: string) => {
      if (requested !== sessionId) return;
      if (latest.current.canWake === null) {
        pendingSessionId.current = sessionId;
        return;
      }
      pendingSessionId.current = null;
      if (latest.current.canWake) latest.current.wake();
    };
    wakeRequests.add(onRequest);
    return () => {
      wakeRequests.delete(onRequest);
      if (pendingSessionId.current === sessionId) {
        pendingSessionId.current = null;
      }
    };
  }, [sessionId]);

  useEffect(() => {
    if (!sessionId || pendingSessionId.current !== sessionId || canWake === null) return;
    pendingSessionId.current = null;
    if (canWake) latest.current.wake();
  }, [sessionId, canWake]);
}
