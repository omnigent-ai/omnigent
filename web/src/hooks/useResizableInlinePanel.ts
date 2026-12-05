// Resize hook for the always-visible right inline panel (the aside in
// AppShell that holds FilesPanel + SessionRail). Uses a separate
// module-level width store so the inline panel's preferred width doesn't
// bleed into the push-panel store shared by FileViewer / TerminalsPanel /
// ExecutionLogsPanel / FilesPanelDrawer — those open at ~50 % by default
// while the inline panel starts at a compact sidebar width.

import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useReducer,
  useRef,
  useState,
} from "react";
import {
  arrowResizeDelta,
  createResizableWidthStore,
  useResizableWidthSnapshot,
} from "@/hooks/resizableWidthStore";
import { useInputCapabilities } from "@/hooks/useInputCapabilities";
import { useResizeDrag } from "@/hooks/useResizeDrag";
import { readSessionWorkspaceState, writeSessionWorkspaceState } from "@/lib/sessionWorkspaceState";

const MIN_WIDTH_PX = 240;
const MAX_WIDTH_RATIO = 0.99;
/** Comfortable chat-column minimum — held whenever the row has room for it. */
const CHAT_MIN_WIDTH_PX = 480;
/** Hard chat floor on cramped (tablet-width) rows; the chat never goes lower. */
const CHAT_HARD_MIN_WIDTH_PX = 240;
/** Drag travel the rail keeps above its own floor before the chat stops ceding. */
const MIN_DRAG_RANGE_PX = 120;
// The handle is a dedicated flex gutter between chat and panel, outside both
// scroll containers. The painted `w-1` strip is centered in a real layout
// gutter, with tightly bounded overhangs that avoid owning either surface.
const PAINTED_STRIP_PX = 4;
const COARSE_GUTTER_PX = 12;
const FINE_GUTTER_PX = 10;
const CHAT_SLIVER_PX = 6;
const PANEL_SLIVER_PX = 8;

function gutterStyle(isCoarse: boolean): React.CSSProperties {
  const gutter = isCoarse ? COARSE_GUTTER_PX : FINE_GUTTER_PX;
  const inset = (gutter - PAINTED_STRIP_PX) / 2;
  return {
    touchAction: "none",
    boxSizing: "content-box",
    paddingLeft: CHAT_SLIVER_PX + inset,
    paddingRight: PANEL_SLIVER_PX + inset,
    marginLeft: -CHAT_SLIVER_PX,
    marginRight: -PANEL_SLIVER_PX,
    backgroundClip: "content-box",
  };
}

// Default to ~36% of the viewport, clamped to a comfortable working width.
const DEFAULT_RATIO = 0.36;
const DEFAULT_MIN_PX = 420;
const DEFAULT_MAX_PX = 600;
const DEFAULT_SSR_PX = 500;

function defaultWidthPx(): number {
  if (typeof window === "undefined") return DEFAULT_SSR_PX;
  const candidate = Math.round(window.innerWidth * DEFAULT_RATIO);
  return Math.max(DEFAULT_MIN_PX, Math.min(DEFAULT_MAX_PX, candidate));
}

/**
 * The default width once the window grows by it plus `extraPx` (the gutter that opens
 * with the panel), which keeps the chat's width unchanged.
 */
function defaultWidthInWiderWindowPx(extraPx = 0): number {
  if (typeof window === "undefined") return DEFAULT_SSR_PX;
  const candidate = Math.round(
    ((window.innerWidth + extraPx) * DEFAULT_RATIO) / (1 - DEFAULT_RATIO),
  );
  return Math.max(DEFAULT_MIN_PX, Math.min(DEFAULT_MAX_PX, candidate));
}

// Width the panel may not eat into: the sidebar when it's open. Passed down
// from AppShell so opening the sidebar tightens the ceiling instead of
// squeezing the chat.
function clamp(
  w: number,
  minPx = MIN_WIDTH_PX,
  reservedPx = 0,
  chatMinPx = CHAT_MIN_WIDTH_PX,
  chatHardMinPx = CHAT_HARD_MIN_WIDTH_PX,
): number {
  // No viewport ceiling available off the DOM (SSR / node test env) — this runs
  // during render, so guard before reading `window` to avoid a hard throw.
  if (typeof window === "undefined") return Math.max(minPx, w);
  // Reserve the largest possible gutter footprint so a pointer-capability
  // change cannot pull the chat below its floor.
  const available = window.innerWidth - reservedPx - COARSE_GUTTER_PX;
  // On cramped (tablet-width) rows the chat cedes below its comfort minimum,
  // down to its hard floor, before the rail loses MIN_DRAG_RANGE_PX of travel.
  const chatReserve = Math.min(
    chatMinPx,
    Math.max(chatHardMinPx, available - minPx - MIN_DRAG_RANGE_PX),
  );
  // 99vw is the nominal ceiling, but the chat reservation (plus the gap
  // between the two) is the one that actually binds on a normal desktop.
  const ceiling = Math.max(
    0,
    Math.min(window.innerWidth * MAX_WIDTH_RATIO, available - chatReserve),
  );
  // The chat's hard floor beats the panel's comfort minimum: on a cramped
  // viewport the panel yields below `minPx`, and clamping the floor to the
  // ceiling keeps `Math.max` from pushing the width past the chat's cap.
  return Math.max(Math.min(minPx, ceiling), Math.min(w, ceiling));
}

// ---------------------------------------------------------------------------
// Module-level width store (independent of the push-panel store)
// ---------------------------------------------------------------------------

// `preferredWidth` mirrors the persisted user choice; `storedWidth` is the
// effective (viewport-clamped) width. Keeping the preference in
// memory lets the resize handler re-derive the effective width from it —
// restoring the larger choice when space returns — without touching disk.
// Both start null: the active session's saved width is loaded once the hook
// learns its storage key (see loadSession), since width is scoped by the caller.
let currentSessionId: string | null = null;
const widthStore = createResizableWidthStore(null, (value) => {
  if (currentSessionId !== null && value !== null) {
    writeSessionWorkspaceState(currentSessionId, { widthPx: value });
  }
});

// Re-seed the module store from a storage key's saved width. A key with no
// saved width falls back to the viewport-derived default.
function loadSession(sessionId: string | null): void {
  if (sessionId === currentSessionId) return;
  currentSessionId = sessionId;
  widthStore.reset(
    sessionId !== null ? (readSessionWorkspaceState(sessionId).widthPx ?? null) : null,
  );
}

/** Reset all module-level state. Only for use in tests. */
export function resetWidthStoreForTesting(): void {
  currentSessionId = null;
  widthStore.reset(null);
}

// ---------------------------------------------------------------------------
// Hook
// ---------------------------------------------------------------------------

/**
 * Makes the always-visible right inline panel (AppShell aside) resizable via
 * a drag handle on its left edge. Uses its own width store so resizing the
 * inline panel doesn't disturb the push-panel widths (TerminalsPanel etc.).
 *
 * Returns the current pixel width and handle props to spread onto the resize
 * handle element. Drag uses pointer events with capture so touch/stylus work
 * the same as mouse. Callers should not render the handle on mobile.
 *
 * `sessionId` scopes the persisted width. AppShell passes the root session so
 * one agent tree shares a rail width. Pass `null` when there is no active
 * conversation (the panel then uses the default width and resizes are not
 * persisted).
 *
 * `reservedPx` is layout width the panel may not claim — the open sidebar. It
 * tightens the ceiling without touching the persisted preference, so opening
 * the sidebar temporarily shrinks the panel and collapsing it restores the
 * user's width.
 *
 * `enabled` disables manual resizing while the panel is hidden. `persistEnabled`
 * separately disables interaction while the storage key is tentative.
 * `chatMinWidthPx` lets a nested Canvas conversation use its own width floor;
 * a caller-supplied floor is hard, only the default comfort minimum cedes.
 */
export function useResizableInlinePanel(
  sessionId: string | null,
  minWidthPx = MIN_WIDTH_PX,
  reservedPx = 0,
  enabled = true,
  persistEnabled = true,
  chatMinWidthPx?: number,
) {
  const { anyCoarse } = useInputCapabilities();
  const chatMinPx = chatMinWidthPx ?? CHAT_MIN_WIDTH_PX;
  const chatHardMinPx = chatMinWidthPx ?? CHAT_HARD_MIN_WIDTH_PX;
  const raw = useResizableWidthSnapshot(widthStore);
  // On a session switch the module store still holds the previous session's
  // width until the effect below re-seeds it after commit. Derive this render's
  // width straight from the incoming session's saved value so the panel doesn't
  // flash the old width for a frame. Once the effect runs `currentSessionId`
  // catches up and we fall back to the live store value (which the drag and
  // keyboard handlers mutate in place).
  let effectiveRaw = raw;
  if (sessionId !== currentSessionId) {
    effectiveRaw =
      sessionId !== null ? (readSessionWorkspaceState(sessionId).widthPx ?? null) : null;
  }
  // Clamped at render time only — the store keeps the user's preferred width, so
  // a temporary squeeze (sidebar opening) is undone when the space returns.
  const preferredPanelWidth = Math.max(minWidthPx, effectiveRaw ?? defaultWidthPx());
  const resolvedWidth = clamp(
    preferredPanelWidth,
    minWidthPx,
    reservedPx,
    chatMinPx,
    chatHardMinPx,
  );
  // `resolvedWidth` reads `window.innerWidth` at render, but a viewport resize
  // that leaves the stored (no-reserve) width unchanged wouldn't otherwise
  // re-render — so the render-time reserve clamp would go stale and the chat
  // could dip below its minimum on a shrink. This tick forces a recompute on
  // every resize regardless of whether the stored width moved.
  const [, bumpViewport] = useReducer((n: number) => n + 1, 0);
  const minWidthRef = useRef(minWidthPx);
  minWidthRef.current = minWidthPx;
  const reservedRef = useRef(reservedPx);
  reservedRef.current = reservedPx;
  const chatMinRef = useRef(chatMinPx);
  chatMinRef.current = chatMinPx;
  const chatHardMinRef = useRef(chatHardMinPx);
  chatHardMinRef.current = chatHardMinPx;

  // Re-clamp the saved choice to the new viewport (without one, the default tracks it).
  // No `reservedPx` here: the sidebar's squeeze is applied at render time only.
  useEffect(() => {
    function onResize() {
      const preferred = widthStore.getPreferred();
      widthStore.set(
        preferred !== null
          ? clamp(preferred, minWidthRef.current, 0, chatMinRef.current, chatHardMinRef.current)
          : null,
      );
      // Force a re-render even when the stored width is unchanged, so the
      // render-time reserve clamp re-runs against the new viewport.
      bumpViewport();
    }
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, []);

  const pendingClientX = useRef<number | null>(null);
  const pendingFrame = useRef<number | null>(null);
  const cancelPendingMove = useCallback(() => {
    if (pendingFrame.current !== null) cancelAnimationFrame(pendingFrame.current);
    pendingFrame.current = null;
    pendingClientX.current = null;
  }, []);
  const flushPendingMove = useCallback(() => {
    const clientX = pendingClientX.current;
    cancelPendingMove();
    if (clientX !== null) {
      widthStore.set(
        clamp(
          window.innerWidth - clientX,
          minWidthRef.current,
          reservedRef.current,
          chatMinRef.current,
          chatHardMinRef.current,
        ),
      );
    }
  }, [cancelPendingMove]);

  const resizeEnabled = enabled && persistEnabled && resolvedWidth !== 0;
  // Exposed so the rail can suppress its open/close motion mid-drag.
  const [isDragging, setIsDragging] = useState(false);
  const resizeDrag = useResizeDrag({
    enabled: resizeEnabled,
    overlay: true,
    onStart: useCallback(() => {
      loadSession(sessionId);
      widthStore.beginDrag();
      setIsDragging(true);
    }, [sessionId]),
    onCancel: () => {
      cancelPendingMove();
      widthStore.rollbackDrag();
      setIsDragging(false);
    },
    onCommit: () => {
      flushPendingMove();
      widthStore.persist();
      setIsDragging(false);
    },
    onMove: useCallback(
      (event: React.PointerEvent<HTMLElement>) => {
        pendingClientX.current = event.clientX;
        if (pendingFrame.current === null) {
          pendingFrame.current = requestAnimationFrame(flushPendingMove);
        }
      },
      [flushPendingMove],
    ),
  });
  const cancelResizeDrag = resizeDrag.cancelDrag;

  // A session switch removes the old panel identity even when the next
  // session also renders a rail. Abort before re-seeding so a late pointerup
  // cannot persist the old drag into the new conversation.
  // A drag cannot cross a session switch or a tentative width key.
  useLayoutEffect(() => {
    cancelResizeDrag();
  }, [cancelResizeDrag, sessionId, persistEnabled]);
  useEffect(() => {
    loadSession(sessionId);
  }, [sessionId]);

  const onKeyDown = useCallback(
    (e: React.KeyboardEvent) => {
      if (!resizeEnabled) return;
      const delta = arrowResizeDelta(e, "ArrowLeft");
      if (delta === null) return;
      loadSession(sessionId);
      widthStore.set(
        (prev) =>
          clamp(
            (prev ?? resolvedWidth) + delta,
            minWidthRef.current,
            reservedRef.current,
            chatMinRef.current,
            chatHardMinRef.current,
          ),
        true,
      );
    },
    [resizeEnabled, resolvedWidth, sessionId],
  );
  // Recomputed every render: a viewport resize moves the ceiling even when the
  // resolved width stays put, and `bumpViewport` only forces the render.
  const ariaValueMax =
    typeof window === "undefined"
      ? resolvedWidth
      : clamp(Number.POSITIVE_INFINITY, minWidthPx, reservedPx, chatMinPx, chatHardMinPx);
  // Stable identity so consumers memoized on this prop (WorkspacePanel) don't
  // re-render on every parent render — the object only changes when its inputs do.
  const handleProps = useMemo(
    () => ({
      ...resizeDrag.handleProps,
      onKeyDown,
      style: gutterStyle(anyCoarse),
      role: "separator" as const,
      "aria-orientation": "vertical" as const,
      "aria-label": "Resize panel",
      "aria-valuenow": resolvedWidth,
      "aria-valuemin": Math.min(minWidthPx, resolvedWidth),
      "aria-valuemax": ariaValueMax,
      "aria-disabled": !resizeEnabled,
      hidden: !enabled || resolvedWidth === 0,
      tabIndex: resizeEnabled ? 0 : -1,
    }),
    [
      anyCoarse,
      ariaValueMax,
      enabled,
      minWidthPx,
      onKeyDown,
      resizeDrag.handleProps,
      resizeEnabled,
      resolvedWidth,
    ],
  );

  // Read when the panel opens, so a window resized since the last render is measured.
  // The store holds the choice clamped to this viewport; a wider window can fit all of it.
  const widthInWiderWindow = useCallback(() => {
    const chosen = sessionId === currentSessionId ? widthStore.getPreferred() : effectiveRaw;
    // The resize gutter opens with the panel and takes width too, so the window grows by both.
    const gutterPx = anyCoarse ? COARSE_GUTTER_PX : FINE_GUTTER_PX;
    return Math.max(minWidthPx, chosen ?? defaultWidthInWiderWindowPx(gutterPx)) + gutterPx;
  }, [sessionId, effectiveRaw, minWidthPx, anyCoarse]);

  return {
    panelWidth: resolvedWidth,
    /** How much wider the window must get for the panel to leave the chat its width. */
    widthInWiderWindow,
    preferredContentWidth: preferredPanelWidth + chatMinPx + COARSE_GUTTER_PX,
    handleProps,
    isDragging,
  };
}
