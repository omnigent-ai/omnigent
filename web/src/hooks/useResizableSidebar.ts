// Resize hook for the always-visible left sidebar (the conversations aside in
// AppShell/Sidebar). Mirrors useResizableInlinePanel's persistence + keyboard
// behavior, but for a LEFT-edge panel: the drag handle lives on the sidebar's
// right edge, so the live width tracks the cursor's distance from the
// viewport's left edge (``e.clientX``) and ArrowRight grows / ArrowLeft
// shrinks. It keeps its own module-level store + preference key so resizing the
// sidebar never disturbs the right rail's inline-panel width (and vice versa).
//
// Unlike the inline panel this has no "boost" machinery — nothing auto-widens
// the sidebar — so the store is just a persisted, viewport-clamped width.

import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from "react";
import { readPanelSizePreference, writePanelSizePreference } from "@/lib/panelSizePreferences";
import { SWIPE_SETTLE_FRACTION } from "./useSidebarSwipeToClose";

// Default 320px (20rem) — wider than the old fixed ``md:w-64`` (256px) sidebar
// so conversation titles have more room before truncating. The floor keeps the
// search box + "New session" button usable; the viewport-relative ceiling keeps
// the sidebar from consuming more than half of the desktop layout.
const DEFAULT_WIDTH_PX = 320;
const MIN_WIDTH_PX = 220;
const MAX_WIDTH_RATIO = 0.5;
// Dragging the edge this far below the floor collapses a sidebar that allows it,
// matching how far a close swipe has to travel.
const COLLAPSE_BELOW_PX = MIN_WIDTH_PX * (1 - SWIPE_SETTLE_FRACTION);

function clamp(w: number): number {
  // No viewport available off the DOM (SSR / node test env) — this runs during
  // render, so guard before reading ``window`` to avoid a hard throw.
  if (typeof window === "undefined") return Math.max(MIN_WIDTH_PX, w);
  const ceiling = window.innerWidth * MAX_WIDTH_RATIO;
  return Math.max(MIN_WIDTH_PX, Math.min(w, ceiling));
}

// ---------------------------------------------------------------------------
// Module-level width store (independent of the inline panel / push-panel stores)
// ---------------------------------------------------------------------------

// ``preferredWidth`` mirrors the persisted user choice; ``storedWidth`` is the
// effective (viewport-clamped) width. Keeping the preference in memory lets a
// viewport-resize re-derive the effective width from it — springing back to the
// larger choice when space returns — without ever touching disk.
let preferredWidth: number | null = readPanelSizePreference("sidebarWidthPx");
let storedWidth: number | null = preferredWidth;
const listeners = new Set<() => void>();

function persistWidth(value: number | null) {
  preferredWidth = value;
  writePanelSizePreference("sidebarWidthPx", value);
}

function setStoredWidthRaw(value: number | null, persist = false) {
  if (value === storedWidth) return;
  storedWidth = value;
  if (persist) persistWidth(value);
  for (const l of listeners) l();
}

function setStoredWidth(next: number | ((prev: number | null) => number), persist = false) {
  setStoredWidthRaw(typeof next === "function" ? next(storedWidth) : next, persist);
}

function subscribe(cb: () => void): () => void {
  listeners.add(cb);
  return () => listeners.delete(cb);
}

function getSnapshot(): number | null {
  return storedWidth;
}

function getServerSnapshot(): number | null {
  return null;
}

/** Reset module-level state. Only for use in tests. */
export function resetSidebarWidthStoreForTesting(): void {
  preferredWidth = readPanelSizePreference("sidebarWidthPx");
  setStoredWidthRaw(preferredWidth);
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
  const raw = useSyncExternalStore(subscribe, getSnapshot, getServerSnapshot);
  const width = clamp(raw ?? DEFAULT_WIDTH_PX);
  // The pointer driving the current drag, so a second finger can't take it over.
  const activePointerId = useRef<number | null>(null);
  const dragStartWidth = useRef<number | null>(null);
  // Below the floor while dragging toward a collapse; null otherwise.
  const [collapsingWidth, setCollapsingWidth] = useState<number | null>(null);
  const collapsingWidthRef = useRef<number | null>(null);
  const onCollapseRef = useRef(onCollapse);
  onCollapseRef.current = onCollapse;
  // Mirrors the active drag for rendering, so the open/close width animation can
  // stay off while the user drags the edge.
  const [resizing, setResizing] = useState(false);

  // Re-clamp on viewport resize so a shrunken window pulls the sidebar back
  // under the ceiling; widening re-derives from the persisted preference so the
  // user's chosen width springs back when space returns.
  useEffect(() => {
    function onResize() {
      setStoredWidth((prev) => clamp(preferredWidth ?? prev ?? DEFAULT_WIDTH_PX));
    }
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, []);

  const endDrag = useCallback((released: boolean) => {
    if (activePointerId.current === null) return;
    activePointerId.current = null;
    setResizing(false);
    const collapseAt = collapsingWidthRef.current;
    collapsingWidthRef.current = null;
    setCollapsingWidth(null);
    if (released && collapseAt !== null && collapseAt <= COLLAPSE_BELOW_PX) {
      // Reopening restores the width the user had, not the floor.
      setStoredWidth(dragStartWidth.current ?? DEFAULT_WIDTH_PX);
      onCollapseRef.current?.();
    }
    // Persist once on release to avoid a synchronous localStorage write per move.
    persistWidth(storedWidth);
    document.body.style.cursor = "";
    document.body.style.userSelect = "";
  }, []);

  const onPointerDown = useCallback((e: React.PointerEvent<HTMLElement>) => {
    if (activePointerId.current !== null || e.button !== 0) return;
    e.preventDefault();
    // Capture routes the rest of the drag to the handle even when the finger or
    // cursor leaves its thin strip. It throws for a pointer the browser no longer
    // tracks; the drag still works while the pointer stays on the handle.
    try {
      e.currentTarget.setPointerCapture?.(e.pointerId);
    } catch {
      // Keep dragging without capture.
    }
    activePointerId.current = e.pointerId;
    dragStartWidth.current = storedWidth ?? DEFAULT_WIDTH_PX;
    setResizing(true);
    document.body.style.cursor = "col-resize";
    document.body.style.userSelect = "none";
  }, []);

  const onPointerMove = useCallback((e: React.PointerEvent<HTMLElement>) => {
    if (e.pointerId !== activePointerId.current) return;
    // Left panel: width is the pointer's distance from the viewport's left edge.
    setStoredWidth(clamp(e.clientX));
    const below = onCollapseRef.current && e.clientX < MIN_WIDTH_PX ? Math.max(0, e.clientX) : null;
    collapsingWidthRef.current = below;
    setCollapsingWidth(below);
  }, []);

  const onPointerUp = useCallback(
    (e: React.PointerEvent<HTMLElement>) => {
      if (e.pointerId === activePointerId.current) endDrag(true);
    },
    [endDrag],
  );

  // A cancelled or stolen pointer never collapses the sidebar.
  const onPointerCancel = useCallback(
    (e: React.PointerEvent<HTMLElement>) => {
      if (e.pointerId === activePointerId.current) endDrag(false);
    },
    [endDrag],
  );

  const onKeyDown = useCallback(
    (e: React.KeyboardEvent) => {
      const step = 20;
      // Right edge of a left panel: ArrowRight widens, ArrowLeft narrows.
      if (e.key === "ArrowRight") {
        e.preventDefault();
        setStoredWidth((prev) => clamp((prev ?? width) + step), true);
      } else if (e.key === "ArrowLeft") {
        e.preventDefault();
        setStoredWidth((prev) => clamp((prev ?? width) - step), true);
      }
    },
    [width],
  );

  useEffect(() => () => endDrag(false), [endDrag]);

  return {
    /** Current sidebar width in px: viewport-clamped, or below the floor mid-collapse. */
    width: collapsingWidth ?? width,
    /** True while the user drags the resize handle. */
    resizing,
    handleProps: {
      onPointerDown,
      onPointerMove,
      onPointerUp,
      onPointerCancel,
      onLostPointerCapture: onPointerCancel,
      onKeyDown,
      role: "separator" as const,
      "aria-orientation": "vertical" as const,
      "aria-label": "Resize sidebar",
      tabIndex: 0,
    },
  };
}
