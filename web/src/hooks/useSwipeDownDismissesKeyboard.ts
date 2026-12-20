// While the on-screen keyboard is up, a downward swipe on the transcript hides
// the keyboard instead of scrolling, like a native iOS chat. The transcript
// scrolls in an inner element, so UIKit's interactive dismissal can't reach it.

import { useEffect } from "react";

import { DRAG_TOUCH_SENSOR_OPTIONS } from "@/lib/dragSensorOptions";
import { isTextEntry } from "@/lib/hotkeys";
import {
  getIOSKeyboardViewportHeight,
  isIOSShell,
  onNativeKeyboardViewportChanged,
} from "@/lib/nativeBridge";

import { isTouchClient } from "./useTouchClient";
import { EDGE_EXCLUSION_PX } from "./useSidebarSwipeToOpen";

/** A downward drag this long (px) hides the keyboard. */
export const KEYBOARD_DISMISS_DRAG_PX = 28;
// Below this inset (px) the iOS viewport shows only floating hardware-keyboard controls.
const KEYBOARD_INSET_THRESHOLD_PX = 80;
// A still hold this long (ms) before moving belongs to text selection and long-press menus.
const HOLD_MS = DRAG_TOUCH_SENSOR_OPTIONS.activationConstraint.delay;

export interface TouchPoint {
  x: number;
  y: number;
}

/** Whether a drag from `start` to `current` is a mostly vertical downward swipe that hides the keyboard. */
export function shouldDismissKeyboardOnDrag(
  start: TouchPoint,
  current: TouchPoint,
  keyboardOpen: boolean,
): boolean {
  if (!keyboardOpen) return false;
  const dx = current.x - start.x;
  const dy = current.y - start.y;
  return dy >= KEYBOARD_DISMISS_DRAG_PX && dy >= 2 * Math.abs(dx);
}

/** The focused element when it takes typed text, so the on-screen keyboard is showing for it. */
function focusedTextEntry(): HTMLElement | null {
  const active = document.activeElement;
  return active instanceof HTMLElement && isTextEntry(active) ? active : null;
}

/** Whether a touch client shows its on-screen keyboard for a focused text field. */
export function isSoftKeyboardOpen(): boolean {
  if (!focusedTextEntry() || !isTouchClient()) return false;
  // iPad hardware keyboards focus fields without a docked keyboard; the iOS viewport tells them apart.
  if (!isIOSShell()) return true;
  const viewport = window.visualViewport;
  const visibleHeight =
    getIOSKeyboardViewportHeight() ?? (viewport ? viewport.offsetTop + viewport.height : null);
  if (visibleHeight === null) return true;
  return window.innerHeight - visibleHeight > KEYBOARD_INSET_THRESHOLD_PX;
}

/** Make a downward swipe on `scrollEl` hide the on-screen keyboard instead of scrolling. */
export function useSwipeDownDismissesKeyboard(scrollEl: HTMLElement | null): void {
  useEffect(() => {
    if (!scrollEl) return;

    let attached = false;
    let tracking = false;
    let dismissing = false;
    let start: TouchPoint = { x: 0, y: 0 };
    let startTime = 0;

    const onTouchStart = (event: TouchEvent) => {
      tracking = false;
      dismissing = false;
      if (event.touches.length !== 1) return;
      const touch = event.touches[0];
      // The left edge belongs to the sidebar's edge swipe.
      if (touch.clientX < EDGE_EXCLUSION_PX) return;
      tracking = true;
      start = { x: touch.clientX, y: touch.clientY };
      startTime = event.timeStamp;
    };

    const onTouchMove = (event: TouchEvent) => {
      if (dismissing) {
        if (event.cancelable) event.preventDefault();
        return;
      }
      if (!tracking) return;
      const touch = event.touches[0];
      if (event.touches.length !== 1 || !touch || event.timeStamp - startTime >= HOLD_MS) {
        tracking = false;
        return;
      }
      const current = { x: touch.clientX, y: touch.clientY };
      const dx = current.x - start.x;
      const dy = current.y - start.y;
      // Upward and sideways drags keep scrolling and the sidebar swipe.
      if (dy < 0 || Math.abs(dx) > dy) {
        tracking = false;
        return;
      }
      // Hold the transcript still while a downward drag may still become a dismissal:
      // WebKit ignores preventDefault once a scroll has started.
      if (event.cancelable) event.preventDefault();
      if (!shouldDismissKeyboardOnDrag(start, current, isSoftKeyboardOpen())) return;
      dismissing = true;
      focusedTextEntry()?.blur();
    };

    const onTouchEnd = () => {
      tracking = false;
      dismissing = false;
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
      tracking = false;
      dismissing = false;
      scrollEl.removeEventListener("touchstart", onTouchStart);
      scrollEl.removeEventListener("touchmove", onTouchMove, listenerOptions);
      scrollEl.removeEventListener("touchend", onTouchEnd);
      scrollEl.removeEventListener("touchcancel", onTouchEnd);
    };

    // Listen only while the keyboard is open; a dismissing swipe keeps its listeners until the finger lifts.
    const sync = () => {
      const open = isSoftKeyboardOpen();
      if (open && !attached) attach();
      else if (!open && attached && !dismissing) detach();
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
