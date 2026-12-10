// Marks on the project page's entry points to something only the viewer can sort out.

import { cn } from "@/lib/utils";

/**
 * The app's dot for something waiting, as on the Files panel's tabs. In the corner of an icon
 * button (`relative`) or inline beside a label; the entry point's name says what it marks.
 */
export function AttentionDot({
  corner = false,
  className,
}: {
  corner?: boolean;
  className?: string;
}) {
  return (
    <span
      aria-hidden
      data-testid="attention-dot"
      className={cn(
        "size-1.5 shrink-0 rounded-full bg-primary",
        corner && "absolute top-0.5 right-0.5",
        className,
      )}
    />
  );
}
