"use client";

// A circular progress indicator: a faint track and an arc that fills clockwise from the top.
// It reads to assistive tech as a progress bar, as `Progress` does.

import * as React from "react";
import * as ProgressPrimitive from "radix-ui/progress";

import { cn } from "@/lib/utils";

const RING_RADIUS = 6;
const RING_CIRCUMFERENCE = 2 * Math.PI * RING_RADIUS;

/** The arc's length for `value` out of `max`, clamped to the ring; 0 shows no arc. */
export function progressRingArc(value: number, max: number): number {
  if (!(max > 0)) return 0;
  return Math.min(Math.max(value / max, 0), 1) * RING_CIRCUMFERENCE;
}

/** `value` out of `max`, which must be positive. Fills with the text color, primary by default. */
function ProgressRing({
  className,
  value,
  max = 100,
  ...props
}: Omit<React.ComponentProps<typeof ProgressPrimitive.Root>, "value" | "max"> & {
  value: number;
  max?: number;
}) {
  const arc = progressRingArc(value, max);
  return (
    <ProgressPrimitive.Root
      data-slot="progress-ring"
      value={Math.min(Math.max(value, 0), max)}
      max={max}
      className={cn("inline-flex size-4 shrink-0 text-primary", className)}
      {...props}
    >
      <svg viewBox="0 0 16 16" fill="none" className="size-full" aria-hidden="true">
        <circle
          cx="8"
          cy="8"
          r={RING_RADIUS}
          stroke="currentColor"
          strokeWidth="2"
          className="text-muted-foreground opacity-40"
        />
        {/* Left out at 0, where a round linecap would still paint a dot. */}
        {arc > 0 && (
          <circle
            data-slot="progress-ring-arc"
            cx="8"
            cy="8"
            r={RING_RADIUS}
            stroke="currentColor"
            strokeWidth="2"
            strokeLinecap="round"
            strokeDasharray={`${arc} ${RING_CIRCUMFERENCE}`}
            transform="rotate(-90 8 8)"
          />
        )}
      </svg>
    </ProgressPrimitive.Root>
  );
}

export { ProgressRing };
