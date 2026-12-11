import { useCallback, useEffect, useId, useMemo, useRef, useState, type RefObject } from "react";
import { MinusIcon } from "lucide-react";
import { useQuery, useQueryClient } from "@tanstack/react-query";

import { ComposerFloatingTray } from "@/components/ComposerFloatingTray";
import { isKeyOwningOverlayOpen } from "@/lib/hotkeys";
import { isImeCompositionKeyEvent } from "@/lib/ime";
import { getSessionContextBreakdown } from "@/lib/sessionsApi";
import { ComposerContextBreakdown } from "./ComposerContextBreakdown";
import { CONTEXT_TRAY_ID } from "./ComposerContextRing";

/**
 * Open state for a session's context tray and the ring that toggles it. The
 * tray is session-local, so a conversation switch starts closed.
 */
export function useComposerContextTray(sessionId: string | null) {
  // Keyed by session, so a switch is closed on its first render rather than after an effect.
  const [openFor, setOpenFor] = useState<string | null>(null);
  const ringRef = useRef<HTMLButtonElement | null>(null);
  const open = sessionId != null && openFor === sessionId;
  const setOpen = useCallback((next: boolean) => setOpenFor(next ? sessionId : null), [sessionId]);
  const toggle = useCallback(
    () => setOpenFor((current) => (current === sessionId ? null : sessionId)),
    [sessionId],
  );
  const close = useCallback((restoreFocus: boolean) => {
    setOpenFor(null);
    if (restoreFocus) ringRef.current?.focus();
  }, []);
  return { open, setOpen, toggle, close, ringRef };
}

/**
 * Context-usage tray docked above the composer card, beside the slash menu's
 * slot. Escape and the collapse control close it and hand focus back to the
 * ring; a click anywhere else closes it.
 *
 * @param anchorRef - The ring that toggles the tray; clicks on it are its own.
 * @param onClose - Closes the tray; ``restoreFocus`` asks for focus on the ring.
 */
export function ComposerContextTray({
  sessionId,
  turnActive,
  contextWindow,
  tokensUsed,
  anchorRef,
  onClose,
}: {
  sessionId: string;
  turnActive: boolean;
  contextWindow: number;
  tokensUsed: number;
  anchorRef: RefObject<HTMLElement | null>;
  onClose: (restoreFocus: boolean) => void;
}) {
  const trayRef = useRef<HTMLDivElement>(null);
  const titleId = useId();
  useEffect(() => {
    // Composed paths see through an embed's shadow root, where targets are retargeted.
    const isOwn = (event: Event) => {
      const path = event.composedPath();
      return [trayRef.current, anchorRef.current].some(
        (node) => node != null && path.includes(node),
      );
    };
    const onPointerDown = (event: PointerEvent) => {
      if (!isOwn(event)) onClose(false);
    };
    // Captured ahead of the composer's own Escape handling (stop a turn, close a dock).
    const onKeyDown = (event: KeyboardEvent) => {
      if (
        event.key !== "Escape" ||
        event.defaultPrevented ||
        !isOwn(event) ||
        isImeCompositionKeyEvent({ nativeEvent: event }) ||
        isKeyOwningOverlayOpen(trayRef.current)
      )
        return;
      event.preventDefault();
      event.stopPropagation();
      onClose(true);
    };
    document.addEventListener("pointerdown", onPointerDown, true);
    document.addEventListener("keydown", onKeyDown, true);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown, true);
      document.removeEventListener("keydown", onKeyDown, true);
    };
  }, [anchorRef, onClose]);

  return (
    <ComposerFloatingTray
      ref={trayRef}
      id={CONTEXT_TRAY_ID}
      role="region"
      aria-labelledby={titleId}
      data-escape-owner=""
      data-testid="composer-context-tray"
      className="bottom-full mb-2 overflow-hidden px-4 pt-2.5 pb-3"
    >
      <div className="max-h-[min(30rem,60vh)] min-h-0 overflow-y-auto">
        <div className="mb-2 flex items-center justify-between gap-2">
          <h2 id={titleId} className="text-sm text-muted-foreground">
            Context usage
          </h2>
          <button
            type="button"
            aria-label="Close context usage"
            className="-mr-1.5 flex size-6 items-center justify-center rounded-md text-muted-foreground hover:bg-muted hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50"
            onClick={() => onClose(true)}
          >
            <MinusIcon aria-hidden="true" className="size-4" />
          </button>
        </div>
        <ContextBreakdownLoader
          sessionId={sessionId}
          turnActive={turnActive}
          contextWindow={contextWindow}
          tokensUsed={tokensUsed}
        />
      </div>
    </ComposerFloatingTray>
  );
}

/** Fetches the breakdown only while the tray is mounted, i.e. open. */
function ContextBreakdownLoader({
  sessionId,
  turnActive,
  contextWindow,
  tokensUsed,
}: {
  sessionId: string;
  turnActive: boolean;
  contextWindow: number;
  tokensUsed: number;
}) {
  const queryClient = useQueryClient();
  // A new measured total or window keys a new breakdown; turn boundaries refetch below.
  const queryKey = useMemo(
    () => ["session-context-breakdown", sessionId, tokensUsed, contextWindow] as const,
    [sessionId, tokensUsed, contextWindow],
  );
  const breakdown = useQuery({
    queryKey,
    queryFn: ({ signal }) => getSessionContextBreakdown(sessionId, { signal }),
    // Keep this session's last breakdown on screen while a new total's one loads.
    placeholderData: (previous, previousQuery) =>
      previousQuery?.queryKey[1] === sessionId ? previous : undefined,
    staleTime: 0,
    retry: false,
  });
  const { refetch } = breakdown;
  const latestKey = useRef(queryKey);
  latestKey.current = queryKey;
  const wasTurnActive = useRef(turnActive);
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  useEffect(() => {
    // Refresh when a turn starts and once it settles, not per transcript entry.
    if (wasTurnActive.current !== turnActive) {
      // A request still in flight was read before the boundary: drop it rather than join it.
      void queryClient.cancelQueries({ queryKey: latestKey.current, exact: true }).then(() => {
        if (mounted.current) void refetch();
      });
    }
    wasTurnActive.current = turnActive;
  }, [turnActive, refetch, queryClient]);
  return (
    <ComposerContextBreakdown
      contextWindow={contextWindow}
      tokensUsed={tokensUsed}
      breakdown={breakdown.data}
      status={breakdown.status}
    />
  );
}
