// The quick view beside a status board: the session the `session` search param names, in a
// resizable panel that closes with its ✕ or Escape. Project boards and the Overview share it.

import { useCallback, useEffect } from "react";
import { useResizablePanel } from "@/hooks/useResizablePanel";
import { isKeyOwningOverlayOpen } from "@/lib/hotkeys";
import { useReplaceSearchParams, useSearchParams } from "@/lib/routing";
import { PROJECT_PANEL_SESSION_PARAM } from "./projectHomeNavigation";
import { ProjectSessionPanel } from "./ProjectSessionPanel";

const SESSION_PANEL_DEFAULT_WIDTH_VW = 40;
const SESSION_PANEL_MIN_WIDTH_PX = 360;

/**
 * The session the board's quick view shows, and how to close it. Phones have no room beside the
 * board, so their cards open the full session and this reads nothing.
 */
export function useBoardQuickView(isMobile: boolean): {
  panelSessionId: string | null;
  closePanel: () => void;
} {
  const [searchParams] = useSearchParams();
  const panelSessionId = isMobile ? null : searchParams.get(PROJECT_PANEL_SESSION_PARAM);
  const replaceSearchParams = useReplaceSearchParams();
  const closePanel = useCallback(() => {
    const next = new URLSearchParams(searchParams);
    next.delete(PROJECT_PANEL_SESSION_PARAM);
    replaceSearchParams(next);
  }, [searchParams, replaceSearchParams]);
  useEffect(() => {
    if (panelSessionId === null) return;
    function closeOnEscape(event: globalThis.KeyboardEvent) {
      if (event.key === "Escape" && !event.defaultPrevented && !isKeyOwningOverlayOpen()) {
        closePanel();
      }
    }
    window.addEventListener("keydown", closeOnEscape);
    return () => window.removeEventListener("keydown", closeOnEscape);
  }, [panelSessionId, closePanel]);
  return { panelSessionId, closePanel };
}

/** A session's quick-view panel beside the board. */
export function BoardQuickView({ sessionId, onClose }: { sessionId: string; onClose: () => void }) {
  const { panelWidth, handleProps } = useResizablePanel(
    true,
    SESSION_PANEL_DEFAULT_WIDTH_VW,
    SESSION_PANEL_MIN_WIDTH_PX,
    "projectSessionPanelWidthPx",
  );
  return (
    <aside
      aria-label="Session quick view"
      // It closes on Escape, so page-wide Escape shortcuts leave keys inside it alone.
      data-escape-owner=""
      className="relative flex shrink-0 flex-col pt-1 pr-4 pb-4"
      style={{ width: panelWidth }}
    >
      <div
        {...handleProps}
        aria-label="Resize session panel"
        className="group/resize absolute inset-y-0 -left-2 z-10 flex w-2 cursor-col-resize items-center justify-center outline-none"
      >
        <span className="h-9 w-0.5 rounded-full bg-muted-foreground/30 opacity-0 group-hover/resize:opacity-100 group-focus-visible/resize:opacity-100" />
      </div>
      <ProjectSessionPanel sessionId={sessionId} onClose={onClose} />
    </aside>
  );
}
