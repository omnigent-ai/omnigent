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
  // Re-renders on every resize, so the separator's maximum follows the viewport.
  const [, setViewportVersion] = useState(0);
  useEffect(() => {
    function onResize() {
      setStoredWidth((prev) => clamp(preferredWidth ?? prev ?? DEFAULT_WIDTH_PX));
      setViewportVersion((version) => version + 1);
    }
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, []);

  // Removes the drag's document listeners; set while a drag is live.
  const stopFollowing = useRef<(() => void) | null>(null);

  const endDrag = useCallback((released: boolean) => {
    if (activePointerId.current === null) return;
    activePointerId.current = null;
    stopFollowing.current?.();
    stopFollowing.current = null;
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

  const moveTo = useCallback((clientX: number) => {
    // Left panel: width is the pointer's distance from the viewport's left edge.
    setStoredWidth(clamp(clientX));
    const below = onCollapseRef.current && clientX < MIN_WIDTH_PX ? Math.max(0, clientX) : null;
    collapsingWidthRef.current = below;
    setCollapsingWidth(below);
  }, []);

  const onPointerDown = useCallback(
    (e: React.PointerEvent<HTMLElement>) => {
      if (activePointerId.current !== null || e.button !== 0) return;
      e.preventDefault();
      const pointerId = e.pointerId;
      // Capture keeps the resize cursor while the pointer leaves the thin strip;
      // it throws for a pointer the browser no longer tracks.
      try {
        e.currentTarget.setPointerCapture?.(pointerId);
      } catch {
        // The document listeners below still follow the drag.
      }
      activePointerId.current = pointerId;
      dragStartWidth.current = storedWidth ?? DEFAULT_WIDTH_PX;
      setResizing(true);
      document.body.style.cursor = "col-resize";
      document.body.style.userSelect = "none";

      // The drag follows the document from press to release, so it still ends
      // when the handle unmounts mid-drag, as when the sidebar closes under it.
      const ours = (event: PointerEvent) => event.pointerId === pointerId;
      const onMove = (event: PointerEvent) => {
        if (!ours(event)) return;
        // A mouse released where no pointerup reaches the page ends the drag.
        if ((event.buttons & 1) === 0) endDrag(true);
        else moveTo(event.clientX);
      };
      const onUp = (event: PointerEvent) => {
        if (ours(event)) endDrag(true);
      };
      // A cancelled pointer, lost capture (the handle went away) or a blurred
      // window never collapses the sidebar.
      const onLost = (event: PointerEvent) => {
        if (ours(event)) endDrag(false);
      };
      const onBlur = () => endDrag(false);
      document.addEventListener("pointermove", onMove, true);
      document.addEventListener("pointerup", onUp, true);
      document.addEventListener("pointercancel", onLost, true);
      document.addEventListener("lostpointercapture", onLost, true);
      window.addEventListener("blur", onBlur);
      stopFollowing.current = () => {
        document.removeEventListener("pointermove", onMove, true);
        document.removeEventListener("pointerup", onUp, true);
        document.removeEventListener("pointercancel", onLost, true);
        document.removeEventListener("lostpointercapture", onLost, true);
        window.removeEventListener("blur", onBlur);
      };
    },
    [endDrag, moveTo],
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
      onKeyDown,
      role: "separator" as const,
      "aria-orientation": "vertical" as const,
      "aria-label": "Resize sidebar",
      "aria-valuenow": Math.round(width),
      "aria-valuemin": MIN_WIDTH_PX,
      "aria-valuemax": Math.round(ceiling()),
      tabIndex: 0,
    },
  };
}
