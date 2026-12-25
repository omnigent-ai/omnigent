import { useCallback, useRef, useState } from "react";

import { useInputCapabilities } from "@/hooks/useInputCapabilities";
import { arrowResizeDelta } from "@/hooks/resizableWidthStore";
import { useResizeDrag } from "@/hooks/useResizeDrag";

// Width of the painted separator strip (the consumer's `w-1` element).
const PAINTED_WIDTH_PX = 4;

// Invisible hit padding: 44px total for coarse pointers, 24px for fine. "content"
// biases it past the boundary (taps on a terminal list's status badges must still
// select the row); "list" keeps it over the list so a press on a diff gutter
// beside it still starts a line selection.
const PADS = {
  content: { coarse: { left: 12, right: 28 }, fine: { left: 6, right: 14 } },
  list: { coarse: { left: 28, right: 12 }, fine: { left: 14, right: 6 } },
} as const;

export function useResizableColumn(
  defaultWidth = 176,
  minWidth = 100,
  maxWidth = 480,
  enabled = true,
  padToward: keyof typeof PADS = "content",
) {
  const { anyCoarse } = useInputCapabilities();
  const [width, setWidth] = useState(defaultWidth);
  const containerRef = useRef<HTMLElement | null>(null);
  const pad = PADS[padToward][anyCoarse ? "coarse" : "fine"];

  const clamp = useCallback(
    (w: number) => Math.max(minWidth, Math.min(maxWidth, w)),
    [minWidth, maxWidth],
  );

  // Cancellation restores the pre-drag width: onMove applies each pointermove
  // live, so an abort (Escape, blur, …) must undo those writes rather than
  // silently keeping the dragged width.
  const dragStartWidth = useRef(defaultWidth);
  const resizeDrag = useResizeDrag({
    enabled,
    onStart: useCallback(() => {
      dragStartWidth.current = width;
    }, [width]),
    onCancel: useCallback(() => {
      setWidth(clamp(dragStartWidth.current));
    }, [clamp]),
    onMove: useCallback(
      (e: React.PointerEvent) => {
        if (!containerRef.current) return;
        const left = containerRef.current.getBoundingClientRect().left;
        setWidth(clamp(e.clientX - left));
      },
      [clamp],
    ),
  });

  const onKeyDown = useCallback(
    (e: React.KeyboardEvent) => {
      // Keyboard resize obeys the same gate as pointer drags: a handle inside
      // a closed (aria-hidden) panel must not resize the off-screen column.
      if (!enabled) return;
      // Vertical separator between columns: ArrowRight widens the left
      // column, ArrowLeft narrows it, with the same clamps as dragging.
      const delta = arrowResizeDelta(e, "ArrowRight");
      if (delta !== null) setWidth((w) => clamp(w + delta));
    },
    [clamp, enabled],
  );

  return {
    /** Pixel width for the left column (apply as inline style). */
    width,
    /** Attach to the flex-row container to anchor drag calculations. */
    containerRef,
    /**
     * Spread onto the resize handle. Render the handle as a direct child of
     * the (overflow-hidden, relative) split row — NOT inside the scrollable
     * list panel, where the invisible pad would be clipped and add horizontal
     * overflow — absolutely positioned with `left: width`. The negative
     * margin then aligns the painted strip's right edge to the boundary,
     * with the invisible pad straddling it.
     */
    handleProps: {
      ...resizeDrag.handleProps,
      onKeyDown,
      role: "separator" as const,
      // Focusable only while resizing is possible: a tabbable separator
      // inside an aria-hidden closed panel is an ARIA violation, and a
      // keyboard user could otherwise focus an invisible handle.
      tabIndex: enabled ? 0 : -1,
      "aria-orientation": "vertical" as const,
      "aria-label": "Resize terminal list",
      "aria-valuenow": width,
      "aria-valuemin": minWidth,
      "aria-valuemax": maxWidth,
      style: {
        touchAction: "none",
        boxSizing: "content-box",
        paddingLeft: pad.left,
        paddingRight: pad.right,
        marginLeft: -(pad.left + PAINTED_WIDTH_PX),
        backgroundClip: "content-box",
      } as const,
    },
  };
}
