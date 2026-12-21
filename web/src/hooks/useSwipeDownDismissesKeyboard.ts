// While the on-screen keyboard is up, dragging the transcript down closes it. The iOS app hands
// the drag to UIKit, so the keyboard follows the finger from the composer down; elsewhere a
// downward swipe closes it instead of scrolling.

import { useEffect } from "react";

import { isFeatureEnabled } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { DRAG_TOUCH_SENSOR_OPTIONS } from "@/lib/dragSensorOptions";
import { isTextEntry } from "@/lib/hotkeys";
import {
  getIOSKeyboardViewportHeight,
  isIOSShell,
  onNativeKeyboardViewportChanged,
  setNativeInteractiveKeyboardDismiss,
  supportsNativeInteractiveKeyboardDismiss,
} from "@/lib/nativeBridge";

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
// Subpixel layout noise (px) while the keyboard moves.
const INSET_NOISE_PX = 2;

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

/** Distance (CSS px) from the composer's top edge down to the top of the keyboard. */
export function composerDismissPadding(composerTop: number, keyboardTop: number): number {
  return Math.max(0, Math.round(keyboardTop - composerTop));
}

/** Keep UIKit's interactive dismissal starting at the composer's top edge, as in native chat apps. */
function trackNativeDismissPadding(scrollEl: HTMLElement): () => void {
  let lastPadding = -1;
  let keyboardWasOpen = false;
  // A finger is down: the keyboard may be following it, so don't read it as closed or move the padding.
  let touching = false;
  // The docked keyboard's inset while fully open, to tell a keyboard the finger moved from one at rest.
  let openInset = 0;
  // A touch ended with the keyboard partway down, so UIKit is closing it (or bringing it back).
  let dragClosing = false;
  let disposed = false;
  let observed: HTMLElement | null = null;
  const observer = new ResizeObserver(() => sync());
  // The shell takes its new height a frame after the keyboard moves (useIOSViewportLock), carrying
  // the composer up without resizing it, so measure again once that layout lands.
  observer.observe(scrollEl.closest<HTMLElement>(".app-shell") ?? scrollEl);
  const sync = () => {
    if (touching || disposed) return;
    // The composer may mount later or be portaled out of the chat surface.
    const composer =
      scrollEl.closest("[data-chat-surface]")?.querySelector<HTMLElement>("[data-chat-composer]") ??
      document.querySelector<HTMLElement>("[data-chat-composer]");
    if (composer !== observed) {
      if (observed) observer.unobserve(observed);
      if (composer) observer.observe(composer);
      observed = composer;
    }
    const inset = getIOSNativeKeyboardInset();
    const keyboardOpen = inset > KEYBOARD_INSET_THRESHOLD_PX;
    // UIKit's dismissal leaves the field focused, and a tap on a focused field won't reopen the keyboard.
    // Other closes (a hardware keyboard connecting, rotation) keep focus, so typing can go on.
    if (keyboardWasOpen && !keyboardOpen && dragClosing) focusedTextEntry()?.blur();
    // Back at full height, a peek has ended; closed, the drag's close is done.
    if (!keyboardOpen || inset >= openInset - INSET_NOISE_PX) dragClosing = false;
    if (keyboardOpen && !dragClosing) openInset = inset;
    keyboardWasOpen = keyboardOpen;
    const keyboardTop = getIOSKeyboardViewportHeight();
    const padding =
      composer && keyboardTop !== null
        ? composerDismissPadding(composer.getBoundingClientRect().top, keyboardTop)
        : 0;
    // Subpixel layout noise while the keyboard moves must not resend the padding.
    if (Math.abs(padding - lastPadding) < INSET_NOISE_PX) return;
    lastPadding = padding;
    setNativeInteractiveKeyboardDismiss(padding);
  };
  const onTouchStart = () => {
    touching = true;
  };
  const onTouchEnd = (event: TouchEvent) => {
    touching = event.touches.length > 0;
    if (!touching && keyboardWasOpen) {
      dragClosing = getIOSNativeKeyboardInset() < openInset - INSET_NOISE_PX;
    }
    sync();
  };
  const touchOptions: AddEventListenerOptions = { capture: true, passive: true };
  sync();
  const unsubscribe = onNativeKeyboardViewportChanged(sync);
  document.addEventListener("touchstart", onTouchStart, touchOptions);
  document.addEventListener("touchend", onTouchEnd, touchOptions);
  document.addEventListener("touchcancel", onTouchEnd, touchOptions);
  return () => {
    disposed = true;
    unsubscribe();
    document.removeEventListener("touchstart", onTouchStart, touchOptions);
    document.removeEventListener("touchend", onTouchEnd, touchOptions);
    document.removeEventListener("touchcancel", onTouchEnd, touchOptions);
    observer.disconnect();
    setNativeInteractiveKeyboardDismiss(null);
  };
}

/** Make a downward swipe on `scrollEl` close the on-screen keyboard instead of scrolling. */
export function useSwipeDownDismissesKeyboard(scrollEl: HTMLElement | null): void {
  const enabled = isFeatureEnabled(useServerInfo(), "swipe_dismiss_keyboard");
  useEffect(() => {
    if (!scrollEl || !enabled) return;
    // The iOS app dismisses natively: the keyboard follows the finger from the composer down.
    if (supportsNativeInteractiveKeyboardDismiss()) return trackNativeDismissPadding(scrollEl);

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

    // A focus change queued before cleanup must not reattach the listeners after it.
    let disposed = false;
    // Listen only while the keyboard is open; a dismissing swipe keeps its listeners until the finger lifts.
    const sync = () => {
      if (disposed) return;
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
      disposed = true;
      unsubscribeNative();
      document.removeEventListener("focusin", scheduleSync);
      document.removeEventListener("focusout", scheduleSync);
      window.visualViewport?.removeEventListener("resize", sync);
      if (attached) detach();
    };
  }, [scrollEl, enabled]);
}
