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

/** What a list spreads on the element holding its rows: rest handlers, or none while off. */
export interface RowHoverHandlers {
  onPointerOver: (event: { pointerType: string; target: EventTarget }) => void;
  onPointerLeave: () => void;
  /** Delegated focus: focus inside a row rests the keyboard there. */
  onFocus: (event: { target: EventTarget }) => void;
  /** Focus leaving the list ends the keyboard's rest. */
  onBlur: (event: { currentTarget: EventTarget; relatedTarget: EventTarget | null }) => void;
}

/** The row, carrying `data-pull-request-row`, that holds `target`; null outside a row. */
function rowUrlOf(target: EventTarget): string | null {
  const row = (target as Element).closest?.("[data-pull-request-row]");
  return row?.getAttribute("data-pull-request-row") ?? null;
}

/**
 * Pointer and focus handlers that hover the rows of a list; undefined where `hoverRow` is
 * null, so a list with the catalog off attaches nothing.
 */
export function useRowHoverHandlers(
  hoverRow: ((url: string) => void) | null,
): RowHoverHandlers | undefined {
  const rests = useRowHoverCue(hoverRow);
  return useMemo(() => {
    if (!rests) return undefined;
    let resting: string | null = null;
    return {
      onPointerOver: (event) => {
        if (event.pointerType === "touch") return;
        const url = rowUrlOf(event.target);
        if (url === resting) return;
        if (resting) rests.pointerLeave(resting);
        resting = url;
        if (url) rests.pointerEnter(url);
      },
      onPointerLeave: () => {
        if (resting) rests.pointerLeave(resting);
        resting = null;
      },
      onFocus: (event) => rests.focus(rowUrlOf(event.target)),
      onBlur: (event) => {
        const list = event.currentTarget as Node;
        if (!list.contains(event.relatedTarget as Node | null)) rests.focus(null);
      },
    };
  }, [rests]);
}
