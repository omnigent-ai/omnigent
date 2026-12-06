import { useState, type FocusEvent, type KeyboardEvent } from "react";

/** Read after a chart's name, so screen reader users know how to move between its points. */
export const CHART_KEYS_HINT =
  "Left and right arrow keys move between points. Home and End go to the first and last.";

const POINT_ATTRIBUTE = "data-chart-point";

function pointIndex(target: EventTarget): number {
  const value = target instanceof Element ? target.getAttribute(POINT_ATTRIBUTE) : null;
  return value === null ? -1 : Number(value);
}

/**
 * Makes a chart one Tab stop: the arrow keys, Home and End move focus between its points, and Tab
 * comes back to the point focused last. *points* are the indexes of the drawn points, in order.
 */
export function useChartPointFocus(points: readonly number[]) {
  const [focused, setFocused] = useState<number | null>(null);
  const tabStop = focused !== null && points.includes(focused) ? focused : points[0];
  return {
    point: (index: number) => ({ [POINT_ATTRIBUTE]: index, tabIndex: index === tabStop ? 0 : -1 }),
    group: {
      onFocus(event: FocusEvent<Element>) {
        const index = pointIndex(event.target);
        if (points.includes(index)) setFocused(index);
      },
      onKeyDown(event: KeyboardEvent<Element>) {
        const position = points.indexOf(pointIndex(event.target));
        if (position < 0) return;
        const next =
          event.key === "Home"
            ? 0
            : event.key === "End"
              ? points.length - 1
              : event.key === "ArrowLeft"
                ? Math.max(0, position - 1)
                : event.key === "ArrowRight"
                  ? Math.min(points.length - 1, position + 1)
                  : null;
        if (next === null) return;
        event.preventDefault();
        event.currentTarget
          .querySelector<HTMLElement | SVGElement>(`[${POINT_ATTRIBUTE}="${points[next]}"]`)
          ?.focus();
      },
    },
  };
}
