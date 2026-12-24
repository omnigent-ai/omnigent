// A rest on a list row tells the pull request metadata catalog the user is looking at it, so it
// confirms that row now instead of on its slow schedule. Where the catalog doesn't serve the
// list, or the list isn't active, nothing tracks rests and no handler is attached.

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
  const rests = useMemo(
    () =>
      enabled
        ? createRowReadAhead({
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
          })
        : null,
    [enabled],
  );
  useEffect(() => () => rests?.endAll(), [rests]);
  return rests;
}

/** What a list spreads on the element holding its rows: hover handlers, or none while off. */
export interface RowHoverPointer {
  onPointerOver: (event: { pointerType: string; target: EventTarget }) => void;
  onPointerLeave: () => void;
}

/**
 * Pointer handlers that hover the rows, carrying `data-pull-request-row`, of a list; undefined
 * where `hoverRow` is null, so a list with the catalog off attaches nothing.
 */
export function useRowHoverPointer(
  hoverRow: ((url: string) => void) | null,
): RowHoverPointer | undefined {
  const rests = useRowHoverCue(hoverRow);
  return useMemo(() => {
    if (!rests) return undefined;
    let resting: string | null = null;
    return {
      onPointerOver: (event) => {
        if (event.pointerType === "touch") return;
        const row = (event.target as Element).closest?.("[data-pull-request-row]");
        const url = row?.getAttribute("data-pull-request-row") ?? null;
        if (url === resting) return;
        if (resting) rests.pointerLeave(resting);
        resting = url;
        if (url) rests.pointerEnter(url);
      },
      onPointerLeave: () => {
        if (resting) rests.pointerLeave(resting);
        resting = null;
      },
    };
  }, [rests]);
}
