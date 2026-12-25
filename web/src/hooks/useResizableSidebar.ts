// Resize hook for the always-visible left sidebar (the conversations aside in
// AppShell/Sidebar). Mirrors useResizableInlinePanel's persistence + keyboard
// behavior, but for the inline-start panel: the drag handle lives on the
// sidebar's inline-end edge, so the live width tracks the cursor's distance
// from the viewport's inline-start edge. It keeps its own module-level store +
// preference key so resizing the sidebar never disturbs the right rail's
// inline-panel width (and vice versa).
//
// Unlike the inline panel this has no "boost" machinery — nothing auto-widens
// the sidebar — so the store is just a persisted, viewport-clamped width.

import { useCallback, useEffect, useReducer, useRef, useState } from "react";
import {
  arrowResizeDelta,
  createPersistedWidthStore,
  useResizableWidthSnapshot,
} from "@/hooks/resizableWidthStore";
import { useInputCapabilities } from "@/hooks/useInputCapabilities";
import { useResizeDrag } from "@/hooks/useResizeDrag";
import { isDesktopLayout, subscribeMobileViewport } from "@/hooks/useIsMobileViewport";
import { SWIPE_SETTLE_FRACTION } from "./useSidebarSwipeToClose";

// The default gives conversation titles room before truncating. The floor keeps
// controls usable; the viewport-relative ceiling preserves the main content.
const DEFAULT_WIDTH_PX = 320;
const MIN_WIDTH_PX = 220;
const MAX_WIDTH_RATIO = 0.5;
// Dragging the edge this far below the floor collapses a sidebar that allows it,
// matching how far a close swipe has to travel.
const COLLAPSE_BELOW_PX = MIN_WIDTH_PX * (1 - SWIPE_SETTLE_FRACTION);
const PAINTED_STRIP_PX = 4; // must match the handle's `w-1` class
const COARSE_GUTTER_PX = 8;
const FINE_GUTTER_PX = 6;
const INWARD_SLIVER_PX = 8;
const OUTWARD_SLIVER_PX = 10;

function gutterStyle(coarsePointer: boolean): React.CSSProperties {
  const gutter = coarsePointer ? COARSE_GUTTER_PX : FINE_GUTTER_PX;
  const inset = (gutter - PAINTED_STRIP_PX) / 2;
  // Absolutely right-anchored box: a negative inline-start margin is absorbed by
  // the auto left inset, so anchor with a negative end inset instead. The hit box
  // spans [seam − INWARD_SLIVER − inset, seam + OUTWARD_SLIVER + inset].
  return {
    touchAction: "none",
    boxSizing: "content-box",
    paddingInlineStart: INWARD_SLIVER_PX - PAINTED_STRIP_PX + inset,
    paddingInlineEnd: OUTWARD_SLIVER_PX + inset,
    insetInlineEnd: -(OUTWARD_SLIVER_PX + inset),
    backgroundClip: "content-box",
  };
}

function ceiling(): number {
  // No viewport available off the DOM (SSR / node test env) — this runs during
  // render, so guard before reading ``window`` to avoid a hard throw.
  return typeof window === "undefined" ? Infinity : window.innerWidth * MAX_WIDTH_RATIO;
}

function clamp(w: number): number {
  return Math.max(MIN_WIDTH_PX, Math.min(w, ceiling()));
}

// ---------------------------------------------------------------------------
// Module-level width store (independent of the inline panel / push-panel stores)
// ---------------------------------------------------------------------------

const widthStore = createPersistedWidthStore("sidebarWidthPx");

/** Reset module-level state. Only for use in tests. */
export function resetSidebarWidthStoreForTesting(): void {
  widthStore.resetForTesting();
}

// ---------------------------------------------------------------------------
// Hook
// ---------------------------------------------------------------------------

/**
 * Makes the desktop left sidebar resizable via a drag handle on its right
 * edge. Persists the chosen width across reloads and re-clamps on viewport
 * resize so the sidebar can't overflow a shrunken window.
 *
 * Returns the current pixel width and handle props to spread onto the resize
 * handle element. Pointer events drive the drag, so mouse, pen and touch all
 * resize. Callers render the handle on desktop and beside a docked mobile
 * sidebar, not on the phone overlay drawer.
 *
 * With `onCollapse`, the drag may continue below the minimum width: the live
 * width follows the pointer, and releasing far enough below the floor calls
 * `onCollapse` and keeps the width the drag started from.
 */
export function useResizableSidebar({ onCollapse }: { onCollapse?: () => void } = {}) {
  const { anyCoarse } = useInputCapabilities();
  const raw = useResizableWidthSnapshot(widthStore);
  const width = clamp(raw ?? DEFAULT_WIDTH_PX);
  const [, bumpViewport] = useReducer((version: number) => version + 1, 0);
  // Below the floor while dragging toward a collapse; null otherwise.
  const [collapsingWidth, setCollapsingWidth] = useState<number | null>(null);
  const collapsingWidthRef = useRef<number | null>(null);
  const onCollapseRef = useRef(onCollapse);
  onCollapseRef.current = onCollapse;
  // Mirrors the drag for rendering, so the open/close width animation can
  // stay off while the user drags the edge.
  const [resizing, setResizing] = useState(false);

  // Re-clamp on viewport resize so a shrunken window pulls the sidebar back
  // under the ceiling; widening re-derives from the persisted preference so the
  // user's chosen width springs back when space returns.
  // Re-renders on every resize, so the separator's maximum follows the viewport.
  useEffect(() => {
    function onResize() {
      widthStore.set((prev) => clamp(widthStore.getPreferred() ?? prev ?? DEFAULT_WIDTH_PX));
      bumpViewport();
    }
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, []);

  const dragDirection = useRef<"ltr" | "rtl">("ltr");
  // Ends the drag as a release; set from useResizeDrag below.
  const commitResizeDragRef = useRef<() => void>(() => {});
  const resizeDrag = useResizeDrag({
    onStart: useCallback((event: React.PointerEvent<HTMLElement>) => {
      widthStore.beginDrag();
      setResizing(true);
      dragDirection.current =
        getComputedStyle(event.currentTarget).direction === "rtl" ? "rtl" : "ltr";
    }, []),
    onCancel: useCallback(() => {
      setResizing(false);
      // A cancelled pointer, lost capture (the handle went away) or a blurred
      // window never collapses the sidebar.
      collapsingWidthRef.current = null;
      setCollapsingWidth(null);
      widthStore.rollbackDrag();
    }, []),
    onCommit: useCallback(() => {
      setResizing(false);
      const collapseAt = collapsingWidthRef.current;
      collapsingWidthRef.current = null;
      setCollapsingWidth(null);
      if (collapseAt !== null && collapseAt <= COLLAPSE_BELOW_PX) {
        // Reopening restores the width the user had, not the floor.
        widthStore.rollbackDrag();
        onCollapseRef.current?.();
      }
      widthStore.persist();
    }, []),
    onMove: useCallback((e: React.PointerEvent<HTMLElement>) => {
      // A mouse released where no pointerup reaches the page ends the drag.
      if ((e.buttons & 1) === 0) {
        commitResizeDragRef.current();
        return;
      }
      const inlineStartDistance =
        dragDirection.current === "rtl" ? window.innerWidth - e.clientX : e.clientX;
      widthStore.set(clamp(inlineStartDistance));
      const below =
        onCollapseRef.current && inlineStartDistance < MIN_WIDTH_PX
          ? Math.max(0, inlineStartDistance)
          : null;
      collapsingWidthRef.current = below;
      setCollapsingWidth(below);
    }, []),
    observeHandleRemoval: true,
  });
  commitResizeDragRef.current = resizeDrag.commitDrag;

  // Cancel when the md breakpoint flips mid-drag: the handle hides but pointer
  // capture persists, so a later release would persist an unintended width.
  const cancelResizeDrag = resizeDrag.cancelDrag;
  useEffect(
    () =>
      subscribeMobileViewport(() => {
        if (!isDesktopLayout()) cancelResizeDrag();
      }),
    [cancelResizeDrag],
  );

  const onKeyDown = useCallback(
    (e: React.KeyboardEvent) => {
      // Right edge of a left panel: ArrowRight widens, ArrowLeft narrows.
      const delta = arrowResizeDelta(e, "ArrowRight");
      if (delta !== null) widthStore.set((prev) => clamp((prev ?? width) + delta), true);
    },
    [width],
  );

  return {
    /** Current sidebar width in px: viewport-clamped, or below the floor mid-collapse. */
    width: collapsingWidth ?? width,
    /** True while the user drags the resize handle. */
    resizing,
    handleProps: {
      ...resizeDrag.handleProps,
      onKeyDown,
      role: "separator" as const,
      "aria-orientation": "vertical" as const,
      "aria-label": "Resize sidebar",
      "aria-valuenow": Math.round(width),
      "aria-valuemin": MIN_WIDTH_PX,
      "aria-valuemax": Math.round(Math.max(MIN_WIDTH_PX, ceiling())),
      tabIndex: 0,
      style: gutterStyle(anyCoarse),
    },
  };
}
