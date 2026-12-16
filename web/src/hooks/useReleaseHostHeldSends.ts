import { useEffect, useRef } from "react";
import { useSessionHostOnline } from "@/hooks/RunnerHealthProvider";
import { HOST_HOLD_RECHECK_MS, hostHoldRelease } from "@/lib/hostHeldSends";
import { useChatStore } from "@/store/chatStore";

/**
 * Release a session's sends that were held because its host was offline,
 * once the host is back, or after HOST_HOLD_RECHECK_MS if it never read offline.
 * The queue flush then sends them in order.
 *
 * @param sessionId The open session, or `null` while none (or a temp id) is open.
 */
export function useReleaseHostHeldSends(sessionId: string | null): void {
  const hostOnline = useSessionHostOnline(sessionId ?? undefined);
  const hasHeldSends = useChatStore((s) =>
    s.queuedMessages.some((m) => m.conversationId === sessionId && m.waitingForHost),
  );
  const releaseHostHeldMessages = useChatStore((s) => s.releaseHostHeldMessages);
  const seenOffline = useRef<{ sessionId: string | null; offline: boolean }>({
    sessionId: null,
    offline: false,
  });

  useEffect(() => {
    if (sessionId === null || !hasHeldSends) return;
    if (seenOffline.current.sessionId !== sessionId) {
      seenOffline.current = { sessionId, offline: false };
    }
    if (hostOnline === false) seenOffline.current.offline = true;
    const release = hostHoldRelease(hostOnline, seenOffline.current.offline);
    if (release === "hold") return;
    if (release === "release") {
      seenOffline.current.offline = false;
      releaseHostHeldMessages(sessionId);
      return;
    }
    const timer = window.setTimeout(() => releaseHostHeldMessages(sessionId), HOST_HOLD_RECHECK_MS);
    return () => window.clearTimeout(timer);
  }, [sessionId, hasHeldSends, hostOnline, releaseHostHeldMessages]);
}
