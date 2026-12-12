// A leftward swipe on the open mobile drawer (or the scrim beside it) slides it
// shut, reporting the same progress → settle contract as the native open swipe.

import { useEffect, useLayoutEffect, useRef, type RefObject } from "react";

// Travel (CSS px) before a touch is classified as a horizontal swipe rather
// than a tap or a vertical scroll of the session list.
export const DECIDE_SLOP_PX = 12;
// Fraction of the drawer's width the finger must cover to close on release.
// Mirrors the iOS shell's open threshold so both directions feel the same.
export const SWIPE_SETTLE_FRACTION = 0.33;
// Leftward flick speed (CSS px/ms) that closes regardless of distance. Mirrors
// the iOS shell's 600 pt/s open velocity.
export const SWIPE_FLICK_VELOCITY = 0.6;
// A finger that rested this long before lifting is not flicking.
export const FLICK_MAX_IDLE_MS = 100;
// Flick speed is the finger's travel over this trailing window, so one jittery
// or coalesced touchmove can't read as a flick on its own.
const VELOCITY_WINDOW_MS = 100;
const OWN_TOUCH_SELECTOR =
  'input, textarea, select, [contenteditable]:not([contenteditable="false"]), .xterm';

/**
 * Marks drawer content that owns its own leftward swipe (a session row with a
 * swipe-left action); a touch that starts inside it never closes the drawer.
 */
export const OWNS_LEFT_SWIPE_ATTRIBUTE = "data-owns-left-swipe";

/** Append a touch sample, keeping the newest one at or before the velocity window start. */
export function recordTouchSample(samples: TouchSample[], x: number, time: number): void {
  samples.push({ x, time });
  while (samples.length > 2 && samples[1].time <= time - VELOCITY_WINDOW_MS) samples.shift();
}

export interface TouchSample {
  x: number;
  time: number;
}

/**
 * Average speed (leftward is negative) over the trailing window. `samples[0]` is
 * the newest sample at or before the window start, if the gesture is that old.
 */
export function windowVelocity(samples: TouchSample[]): number {
  const latest = samples.at(-1);
  if (!latest || samples.length < 2) return 0;
  const windowStart = latest.time - VELOCITY_WINDOW_MS;
  const [reference, next] = samples;
  let startX = reference.x;
  let startTime = reference.time;
  if (reference.time < windowStart && next.time > reference.time) {
    // Interpolate where the finger was when the window opened.
    startX +=
      ((next.x - reference.x) * (windowStart - reference.time)) / (next.time - reference.time);
    startTime = windowStart;
  }
  const span = latest.time - startTime;
  return span > 0 ? (latest.x - startX) / span : 0;
}

/** True when `target` sits inside content that can itself scroll horizontally. */
export function startsInHorizontalScroller(target: EventTarget | null, boundary: Element): boolean {
  let node = target instanceof Element ? target : null;
  while (node && node !== boundary) {
    if (node.scrollWidth > node.clientWidth + 1) {
      const { overflowX } = getComputedStyle(node);
      if (overflowX === "auto" || overflowX === "scroll") return true;
    }
    node = node.parentElement;
  }
  return false;
}

/** True when content within `surface` owns the touch gesture. */
export function ignoresSidebarSwipeTouch(target: Element, surface: Element): boolean {
  if (!surface.contains(target)) return true;
  if (target.closest(OWN_TOUCH_SELECTOR)) return true;
  for (let node: Element | null = target; node && node !== surface; node = node.parentElement) {
    if (getComputedStyle(node).position === "fixed") return true;
  }
  return startsInHorizontalScroller(target, surface);
}

export interface SidebarSwipeToCloseOptions {
  /** Listen only while the drawer is open in the mobile drawer layout. */
  enabled: boolean;
  /** The drawer: a swipe may start on it, and its width scales the drag. */
  drawerRef: RefObject<HTMLElement | null>;
  /** The scrim over the exposed chat strip, which a swipe may also start on. */
  scrimRef: RefObject<HTMLElement | null>;
  /** Ancestor containing the surface immediately beside the docked drawer. */
  surfaceSelector?: string;
  /** Extra CSS pixels beyond the drawer edge that may start a close swipe. */
  adjacentEdgeHitPx?: number;
  /**
   * A touch held this long (ms) before moving belongs to the row's long-press
   * gestures (drag-to-reorder, context menu), not to this swipe.
   */
  holdMs: number;
  /** Live open fraction (1 → 0) while dragging; `null` once released. */
  onDragProgress: (progress: number | null) => void;
  /** Release decision: `true` closes the drawer, `false` springs it back open. */
  onSettle: (close: boolean) => void;
}

/** Attach the swipe-left-to-close gesture to an open sidebar drawer. */
export function useSidebarSwipeToClose({
  enabled,
  drawerRef,
  scrimRef,
  surfaceSelector,
  adjacentEdgeHitPx = 0,
  holdMs,
  onDragProgress,
  onSettle,
}: SidebarSwipeToCloseOptions): void {
  // Read callbacks through a ref so per-frame re-renders (each progress update
  // sets state) don't re-subscribe the listeners and drop the gesture mid-drag.
  const callbacks = useRef({ onDragProgress, onSettle });
  useLayoutEffect(() => {
    callbacks.current = { onDragProgress, onSettle };
  });

  useEffect(() => {
    if (!enabled) return;

    let tracking = false;
    let dragging = false;
    let startX = 0;
    let startY = 0;
    let startTime = 0;
    let drawerWidth = 1;
    let progress = 1;
    let samples: TouchSample[] = [];

    const reset = () => {
      tracking = false;
      dragging = false;
      samples = [];
    };
    const recordSample = (x: number, time: number) => recordTouchSample(samples, x, time);

    const onTouchStart = (event: TouchEvent) => {
      // A second finger ends the current drag where it is, like a cancel.
      if (dragging) settle(null);
      reset();
      if (event.touches.length !== 1) return;
      const drawer = drawerRef.current;
      const target =
        event.target instanceof Element
          ? event.target
          : event.target instanceof Node
            ? event.target.parentElement
            : null;
      if (!drawer || !target) return;
      const touch = event.touches[0];
      const onDrawer = drawer.contains(target);
      const onScrim = scrimRef.current?.contains(target) ?? false;
      const bounds = drawer.getBoundingClientRect();
      const surface = surfaceSelector ? drawer.closest(surfaceSelector) : null;
      const besideDrawer =
        !onDrawer &&
        !onScrim &&
        adjacentEdgeHitPx > 0 &&
        surface?.contains(target) === true &&
        touch.clientX >= bounds.right &&
        touch.clientX <= bounds.right + adjacentEdgeHitPx;
      if (!onDrawer && !onScrim && !besideDrawer) return;
      if (onDrawer && startsInHorizontalScroller(target, drawer)) return;
      if (onDrawer && target.closest(`[${OWNS_LEFT_SWIPE_ATTRIBUTE}]`)) return;
      // Dragging the docked sidebar's resize handle leftward narrows it rather than closing it.
      if (onDrawer && target.closest("[data-sidebar-resize-handle]")) return;
      if (besideDrawer && surface && ignoresSidebarSwipeTouch(target, surface)) return;
      tracking = true;
      startX = touch.clientX;
      startY = touch.clientY;
      startTime = event.timeStamp;
      recordSample(startX, startTime);
      drawerWidth = Math.max(1, bounds.width);
      progress = 1;
    };

    const onTouchMove = (event: TouchEvent) => {
      if (!tracking) return;
      if (event.touches.length !== 1) {
        settle(null);
        return;
      }
      const touch = event.touches[0];
      const dx = touch.clientX - startX;
      const dy = touch.clientY - startY;
      recordSample(touch.clientX, event.timeStamp);
      if (!dragging) {
        if (Math.abs(dx) < DECIDE_SLOP_PX && Math.abs(dy) < DECIDE_SLOP_PX) return;
        // Vertical scrolls, rightward swipes, and hold-then-drag belong to
        // the list, the shell's edge swipe, and row long-press respectively.
        if (Math.abs(dy) >= Math.abs(dx) || dx > 0 || event.timeStamp - startTime >= holdMs) {
          tracking = false;
          return;
        }
        dragging = true;
      }
      progress = Math.max(0, Math.min(1, 1 + dx / drawerWidth));
      callbacks.current.onDragProgress(progress);
      if (event.cancelable) event.preventDefault();
    };

    const settle = (event: TouchEvent | null) => {
      if (dragging) {
        const lastMoveTime = samples.at(-1)?.time ?? startTime;
        const flicking =
          event !== null &&
          event.timeStamp - lastMoveTime <= FLICK_MAX_IDLE_MS &&
          windowVelocity(samples) <= -SWIPE_FLICK_VELOCITY;
        const close = flicking || progress <= 1 - SWIPE_SETTLE_FRACTION;
        // A completed drag must not also activate the row under the finger.
        if (event?.cancelable) event.preventDefault();
        callbacks.current.onDragProgress(null);
        callbacks.current.onSettle(close);
      }
      reset();
    };
    const onTouchEnd = (event: TouchEvent) => settle(event);
    const onTouchCancel = () => settle(null);

    const activeOptions: AddEventListenerOptions = { passive: false };
    document.addEventListener("touchstart", onTouchStart, { passive: true });
    document.addEventListener("touchmove", onTouchMove, activeOptions);
    document.addEventListener("touchend", onTouchEnd, activeOptions);
    document.addEventListener("touchcancel", onTouchCancel);
    return () => {
      document.removeEventListener("touchstart", onTouchStart);
      document.removeEventListener("touchmove", onTouchMove, activeOptions);
      document.removeEventListener("touchend", onTouchEnd, activeOptions);
      document.removeEventListener("touchcancel", onTouchCancel);
      if (dragging) callbacks.current.onDragProgress(null);
    };
  }, [enabled, drawerRef, scrimRef, surfaceSelector, adjacentEdgeHitPx, holdMs]);
}
