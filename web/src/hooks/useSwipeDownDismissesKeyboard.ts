// While the on-screen keyboard is up, a downward swipe on the transcript closes
// the keyboard instead of scrolling. The transcript scrolls in an inner element,
// so UIKit's interactive keyboard dismissal can't reach it.

import { useEffect } from "react";

import { DRAG_TOUCH_SENSOR_OPTIONS } from "@/lib/dragSensorOptions";
import { isTextEntry } from "@/lib/hotkeys";
import { isIOSShell, onNativeKeyboardViewportChanged } from "@/lib/nativeBridge";

import {
  getIOSNativeKeyboardInset,
  KEYBOARD_INSET_THRESHOLD_PX,
} from "./useIOSNativeKeyboardInset";
import { EDGE_EXCLUSION_PX } from "./useSidebarSwipeToOpen";
import { isTouchClient } from "./useTouchClient";

/** A downward drag this long (px) closes the keyboard. */
export const KEYBOARD_DISMISS_DRAG_PX = 28;
/** Movement (px) before a touch is classified, so landing jitter never blocks a scroll. */
export const KEYBOARD_DISMISS_SLOP_PX = 8;
// A still hold this long (ms) before moving belongs to text selection and long-press menus.
const HOLD_MS = DRAG_TOUCH_SENSOR_OPTIONS.activationConstraint.delay;

export interface TouchPoint {
  x: number;
  y: number;
}

/** Whether a drag points down within about 27° of vertical, the only direction that closes the keyboard. */
export function isKeyboardDismissDirection(start: TouchPoint, current: TouchPoint): boolean {
  const dy = current.y - start.y;
  return dy > 0 && dy >= 2 * Math.abs(current.x - start.x);
}

/** Whether a drag from `start` to `current` is a downward swipe long enough to close the keyboard. */
export function shouldDismissKeyboardOnDrag(
  start: TouchPoint,
  current: TouchPoint,
  keyboardOpen: boolean,
): boolean {
  return (
    keyboardOpen &&
    isKeyboardDismissDirection(start, current) &&
    current.y - start.y >= KEYBOARD_DISMISS_DRAG_PX
  );
}

/** The focused element when it takes typed text, so the on-screen keyboard is showing for it. */
function focusedTextEntry(): HTMLElement | null {
  const active = document.activeElement;
  return active instanceof HTMLElement && isTextEntry(active) ? active : null;
}

/**
 * Whether a touch client shows its on-screen keyboard for a focused text field. Only the iOS
 * app measures the keyboard; elsewhere any focused field counts as an open keyboard.
 */
export function isSoftKeyboardOpen(): boolean {
  if (!focusedTextEntry() || !isTouchClient()) return false;
  return !isIOSShell() || getIOSNativeKeyboardInset() > KEYBOARD_INSET_THRESHOLD_PX;
}

/** Whether a touch starts in a field the user may be typing in or scrolling, such as a question card's input. */
function startsInTextEntry(target: EventTarget | null): boolean {
  if (!(target instanceof Element)) return false;
  if (document.activeElement?.contains(target)) return true;
  const field = target.closest("input, textarea, [contenteditable]");
  return field instanceof HTMLElement && isTextEntry(field);
}

/** Make a downward swipe on `scrollEl` close the on-screen keyboard instead of scrolling. */
export function useSwipeDownDismissesKeyboard(scrollEl: HTMLElement | null): void {
  useEffect(() => {
    if (!scrollEl) return;

    let attached = false;
    // "pending" until the touch passes the slop, then "holding" while it can still dismiss.
    let phase: "idle" | "pending" | "holding" | "dismissing" = "idle";
    let start: TouchPoint = { x: 0, y: 0 };
    let startTime = 0;

    const onTouchStart = (event: TouchEvent) => {
      phase = "idle";
      if (event.touches.length !== 1) return;
      const touch = event.touches[0];
      // The left edge belongs to the sidebar's edge swipe.
      if (touch.clientX < EDGE_EXCLUSION_PX || startsInTextEntry(event.target)) return;
      phase = "pending";
      start = { x: touch.clientX, y: touch.clientY };
      startTime = event.timeStamp;
    };

    const onTouchMove = (event: TouchEvent) => {
      if (phase === "idle") return;
      if (phase === "dismissing") {
        if (event.cancelable) event.preventDefault();
        return;
      }
      const touch = event.touches[0];
      if (event.touches.length !== 1 || !touch) {
        phase = "idle";
        return;
      }
      const current = { x: touch.clientX, y: touch.clientY };
      if (phase === "pending") {
        const moved = Math.max(Math.abs(current.x - start.x), Math.abs(current.y - start.y));
        if (moved < KEYBOARD_DISMISS_SLOP_PX) return;
        // A hold before moving is a long press, not a swipe.
        if (event.timeStamp - startTime >= HOLD_MS) {
          phase = "idle";
          return;
        }
      }
      // Anything that can't close the keyboard scrolls normally for the rest of the touch.
      if (!isKeyboardDismissDirection(start, current)) {
        phase = "idle";
        return;
      }
      phase = "holding";
      // WebKit ignores preventDefault once a scroll has started, so hold from the first classified move.
      if (event.cancelable) event.preventDefault();
      if (!shouldDismissKeyboardOnDrag(start, current, isSoftKeyboardOpen())) return;
      phase = "dismissing";
      focusedTextEntry()?.blur();
    };

    const onTouchEnd = () => {
      phase = "idle";
      sync();
    };

    const listenerOptions: AddEventListenerOptions = { passive: false };
    const attach = () => {
      attached = true;
      scrollEl.addEventListener("touchstart", onTouchStart, { passive: true });
      scrollEl.addEventListener("touchmove", onTouchMove, listenerOptions);
      scrollEl.addEventListener("touchend", onTouchEnd);
      scrollEl.addEventListener("touchcancel", onTouchEnd);
    };
    const detach = () => {
      attached = false;
      phase = "idle";
      scrollEl.removeEventListener("touchstart", onTouchStart);
      scrollEl.removeEventListener("touchmove", onTouchMove, listenerOptions);
      scrollEl.removeEventListener("touchend", onTouchEnd);
      scrollEl.removeEventListener("touchcancel", onTouchEnd);
    };

    // Listen only while the keyboard is open; a dismissing swipe keeps its listeners until the finger lifts.
    const sync = () => {
      const open = isSoftKeyboardOpen();
      if (open && !attached) attach();
      else if (!open && attached && phase !== "dismissing") detach();
    };
    // Focus moves settle after focusin/focusout dispatch.
    const scheduleSync = () => queueMicrotask(sync);

    sync();
    const unsubscribeNative = onNativeKeyboardViewportChanged(sync);
    document.addEventListener("focusin", scheduleSync);
    document.addEventListener("focusout", scheduleSync);
    window.visualViewport?.addEventListener("resize", sync);
    return () => {
      unsubscribeNative();
      document.removeEventListener("focusin", scheduleSync);
      document.removeEventListener("focusout", scheduleSync);
      window.visualViewport?.removeEventListener("resize", sync);
      if (attached) detach();
    };
  }, [scrollEl]);
}
