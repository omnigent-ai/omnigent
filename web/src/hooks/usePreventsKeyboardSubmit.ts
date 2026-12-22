// Decided by the device, not the layout alone: the mobile layout reaches tablet widths, where a
// desktop browser window still has a hardware keyboard.

import { useSyncExternalStore } from "react";

import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";

/** Touch-primary devices (phones, tablets), whose on-screen Enter is the only newline key. */
export const COARSE_POINTER_QUERY = "(pointer: coarse)";
/** Phone widths, where Enter stays a newline whatever the pointer. */
export const PHONE_WIDTH_QUERY = "(max-width: 767.98px)";

function subscribe(callback: () => void): () => void {
  if (typeof window === "undefined" || !window.matchMedia) return () => {};
  const queries = [COARSE_POINTER_QUERY, PHONE_WIDTH_QUERY].map((query) =>
    window.matchMedia(query),
  );
  for (const mql of queries) mql.addEventListener("change", callback);
  return () => {
    for (const mql of queries) mql.removeEventListener("change", callback);
  };
}

function matches(query: string): boolean {
  if (typeof window === "undefined" || !window.matchMedia) return false;
  return window.matchMedia(query).matches;
}

function getSnapshot(): number {
  // One number, so React sees a change when either query flips.
  return (matches(COARSE_POINTER_QUERY) ? 1 : 0) | (matches(PHONE_WIDTH_QUERY) ? 2 : 0);
}

/**
 * True when plain Enter should insert a newline: in the mobile layout, on a touch-primary device
 * or at phone width. False elsewhere, so the caller's own send-key policy applies. SSR-safe.
 */
export function usePreventsKeyboardSubmit(): boolean {
  const mobileLayout = useIsMobileViewport();
  const state = useSyncExternalStore(subscribe, getSnapshot, () => 0);
  const coarsePointer = (state & 1) !== 0;
  const phoneWidth = (state & 2) !== 0;
  return mobileLayout && (coarsePointer || phoneWidth);
}
