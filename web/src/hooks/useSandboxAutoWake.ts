import { useCallback, useEffect, useRef } from "react";

import { isSlashCommandText } from "@/components/SlashCommandMenu";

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

/** A typed prompt longer than this many characters warms its session's asleep sandbox. */
export const SANDBOX_PREWARM_PROMPT_CHARS = 5;

/**
 * Wake the session's asleep sandbox once per draft when the composer's own edit passes
 * {@link SANDBOX_PREWARM_PROMPT_CHARS}; a restored draft, recalled prompt or slash command
 * doesn't. Emptying `draftText` (as a send does) lets the next draft ask again.
 */
export function useSandboxPrewarmOnTyping(
  sessionId: string | null,
  draftText: string,
): (typedText: string) => void {
  // The session the current draft has already asked to warm.
  const requestedFor = useRef<string | null>(null);
  const draftEmpty = draftText.trim() === "";
  useEffect(() => {
    if (draftEmpty) requestedFor.current = null;
  }, [draftEmpty]);
  return useCallback(
    (typedText: string) => {
      if (!sessionId || requestedFor.current === sessionId) return;
      const trimmed = typedText.trim();
      if (trimmed.length <= SANDBOX_PREWARM_PROMPT_CHARS || isSlashCommandText(trimmed)) return;
      requestedFor.current = sessionId;
      requestSandboxWake(sessionId);
    },
    [sessionId],
  );
}
