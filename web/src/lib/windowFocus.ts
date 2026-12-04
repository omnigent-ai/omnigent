// Whether this app window has the person's attention: focused and not hidden. Focus is
// tracked from focus and blur events and from any pointer or key interaction, the same rules
// the session notifications use, because a polled `document.hasFocus()` can report the
// desktop app's focused window as unfocused.
import { useSyncExternalStore } from "react";

import { isNativeShell } from "@/lib/nativeBridge";

let focused: boolean | null = null;
let attached = false;
const listeners = new Set<() => void>();

/** The starting guess. The desktop app's `document.hasFocus()` can say a focused window
 * isn't, so there a visible window starts focused until a blur says otherwise. */
function initialFocus(): boolean {
  if (isNativeShell()) return document.visibilityState !== "hidden";
  return typeof document.hasFocus === "function" ? document.hasFocus() : true;
}

function setFocused(next: boolean): void {
  if (focused === next) return;
  focused = next;
  for (const listener of listeners) listener();
}

function attach(): void {
  if (attached || typeof window === "undefined") return;
  attached = true;
  focused = initialFocus();
  window.addEventListener("focus", () => setFocused(true));
  window.addEventListener("blur", () => setFocused(false));
  // Interacting with the page means this window is focused, even if no focus event fired.
  window.addEventListener("pointerdown", () => setFocused(true), true);
  window.addEventListener("keydown", () => setFocused(true), true);
}

export function isAppWindowFocused(): boolean {
  if (typeof window === "undefined") return true;
  attach();
  return focused !== false && document.visibilityState !== "hidden";
}

export function subscribeAppWindowFocus(listener: () => void): () => void {
  if (typeof window === "undefined") return () => {};
  attach();
  listeners.add(listener);
  document.addEventListener("visibilitychange", listener);
  return () => {
    listeners.delete(listener);
    document.removeEventListener("visibilitychange", listener);
  };
}

/** Re-renders when this window gains or loses the person's attention. */
export function useAppWindowFocused(): boolean {
  return useSyncExternalStore(subscribeAppWindowFocus, isAppWindowFocused, () => true);
}
