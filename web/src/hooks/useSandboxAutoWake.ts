import { useCallback, useEffect, useRef } from "react";

const wakeRequests = new Set<(sessionId: string, onRejected?: () => void) => boolean>();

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
  const pending = useRef<{ sessionId: string; onRejected: Set<() => void> } | null>(null);

  useEffect(() => {
    if (!sessionId) return;
    const onRequest = (requested: string, onRejected?: () => void): boolean => {
      if (requested !== sessionId) return false;
      if (latest.current.canWake === null) {
        pending.current ??= { sessionId, onRejected: new Set() };
        if (onRejected) pending.current.onRejected.add(onRejected);
        return true;
      }
      const previous = pending.current;
      pending.current = null;
      if (!latest.current.canWake) {
        if (previous) for (const reject of previous.onRejected) reject();
        return false;
      }
      latest.current.wake();
      return true;
    };
    wakeRequests.add(onRequest);
    return () => {
      wakeRequests.delete(onRequest);
      if (pending.current?.sessionId === sessionId) {
        for (const onRejected of pending.current.onRejected) onRejected();
        pending.current = null;
      }
    };
  }, [sessionId]);

  useEffect(() => {
    if (!sessionId || pending.current?.sessionId !== sessionId || canWake === null) return;
    const request = pending.current;
    pending.current = null;
    if (canWake) latest.current.wake();
    else for (const onRejected of request.onRejected) onRejected();
  }, [sessionId, canWake]);
}

/** A typed prompt longer than this many characters warms its session's asleep sandbox. */
export const SANDBOX_PREWARM_PROMPT_CHARS = 5;

/**
 * Wake the session's asleep sandbox once per draft and mounted composer when its own edit
 * passes {@link SANDBOX_PREWARM_PROMPT_CHARS}; a restored or recalled draft doesn't, nor does
 * text `skip` accepts. A skipped edit, a refused request, or emptying `draftText` as a send
 * does, lets a later edit ask again.
 */
export function useSandboxPrewarmOnTyping(
  sessionId: string | null,
  draftText: string,
  skip?: (typedText: string) => boolean,
): (typedText: string) => void {
  // The session the current draft has already asked to warm.
  const requestedFor = useRef<{ sessionId: string } | null>(null);
  const latestSkip = useRef(skip);
  latestSkip.current = skip;
  const draftEmpty = draftText.trim() === "";
  useEffect(() => {
    if (draftEmpty) requestedFor.current = null;
  }, [draftEmpty]);
  return useCallback(
    (typedText: string) => {
      if (!sessionId || requestedFor.current?.sessionId === sessionId) return;
      const trimmed = typedText.trim();
      if (trimmed.length <= SANDBOX_PREWARM_PROMPT_CHARS || latestSkip.current?.(trimmed)) return;
      const request = { sessionId };
      requestedFor.current = request;
      const onRejected = () => {
        if (requestedFor.current === request) requestedFor.current = null;
      };
      for (const listener of wakeRequests) {
        if (listener(sessionId, onRejected)) return;
      }
      onRejected();
    },
    [sessionId],
  );
}
