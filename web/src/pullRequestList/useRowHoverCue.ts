// A rest on a list row tells the pull request metadata catalog the user is looking at it, so it
// confirms that row now instead of on its slow schedule. Where the catalog doesn't serve the
// list, or the list isn't active, nothing tracks rests: a list notes only the pointer's row.

import { useEffect, useMemo, useRef } from "react";

import { createRowReadAhead, type RowReadAhead } from "./rowReadAhead";

/** How long the pointer or keyboard must rest on a row before the catalog reads it. */
export const ROW_HOVER_CUE_MS = 300;

/**
 * The row rests that call `hoverRow`, or null where it's null. Turning it off, live, or the list
 * going away ends a rest still under its delay.
 */
export function useRowHoverCue(hoverRow: ((url: string) => void) | null): RowReadAhead | null {
  const latest = useRef(hoverRow);
  latest.current = hoverRow;
  const enabled = hoverRow !== null;
  const rests = useMemo(() => {
    if (!enabled) return null;
    const tracker = createRowReadAhead({
      delayMs: ROW_HOVER_CUE_MS,
      setTimer: (work, ms) => {
        const handle = setTimeout(work, ms);
        return () => clearTimeout(handle);
      },
      start: (url) => {
        latest.current?.(url);
        // A read once started runs to its end.
        return () => {};
      },
    });
    // A hidden tab starts no rest, nor resumes one: shown again, the row needs a new one.
    const shown = () => document.visibilityState !== "hidden";
    return {
      ...tracker,
      pointerEnter: (url: string) => {
        if (shown()) tracker.pointerEnter(url);
      },
      focus: (url: string | null) => {
        if (url === null || shown()) tracker.focus(url);
      },
    };
  }, [enabled]);
  useEffect(() => {
    if (!rests) return undefined;
    // Hiding the tab ends a rest still under its delay; shown again, the row needs a new one.
    const onVisibility = () => {
      if (document.visibilityState === "hidden") rests.endAll();
    };
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      document.removeEventListener("visibilitychange", onVisibility);
      rests.endAll();
    };
  }, [rests]);
  return rests;
}

/** What a list spreads on the element holding its rows: the pointer's, and focus while on. */
export interface RowHoverHandlers {
  onPointerOver: (event: { pointerType: string; target: EventTarget }) => void;
  onPointerLeave: () => void;
  /** Delegated focus: focus inside a row rests the keyboard there. */
  onFocus?: (event: { target: EventTarget }) => void;
  /** Focus leaving the list ends the keyboard's rest. */
  onBlur?: (event: { currentTarget: EventTarget; relatedTarget: EventTarget | null }) => void;
}

/** The row, carrying `data-pull-request-row`, that holds `target`; null outside a row. */
function rowUrlOf(target: EventTarget): string | null {
  const row = (target as Element).closest?.("[data-pull-request-row]");
  return row?.getAttribute("data-pull-request-row") ?? null;
}

/**
 * Pointer and focus handlers that hover the rows of a list. Where `hoverRow` is null they only
 * note the row under the pointer, so a rest starts there once it isn't; no focus handler and no
 * timer.
 */
export function useRowHoverHandlers(hoverRow: ((url: string) => void) | null): RowHoverHandlers {
  const rests = useRowHoverCue(hoverRow);
  const pointerRow = useRef<string | null>(null);
  // Turning on, as the host's capabilities arrive, picks up a pointer already on a row.
  useEffect(() => {
    if (rests && pointerRow.current) rests.pointerEnter(pointerRow.current);
  }, [rests]);
  return useMemo(() => {
    const pointer = {
      onPointerOver: (event: { pointerType: string; target: EventTarget }) => {
        if (event.pointerType === "touch") return;
        const url = rowUrlOf(event.target);
        const before = pointerRow.current;
        if (url === before) return;
        pointerRow.current = url;
        if (before) rests?.pointerLeave(before);
        if (url) rests?.pointerEnter(url);
      },
      onPointerLeave: () => {
        const before = pointerRow.current;
        pointerRow.current = null;
        if (before) rests?.pointerLeave(before);
      },
    };
    if (!rests) return pointer;
    return {
      ...pointer,
      onFocus: (event: { target: EventTarget }) => rests.focus(rowUrlOf(event.target)),
      onBlur: (event: { currentTarget: EventTarget; relatedTarget: EventTarget | null }) => {
        const list = event.currentTarget as Node;
        if (!list.contains(event.relatedTarget as Node | null)) rests.focus(null);
      },
    };
  }, [rests]);
}
