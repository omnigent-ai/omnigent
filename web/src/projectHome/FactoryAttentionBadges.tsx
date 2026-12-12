// Marks on the project page's entry points to something waiting on the viewer: a dot or a count.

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

/** The app's waiting count, in the Inbox counter's shape; *label* is how it reads aloud. */
export function AttentionCount({
  count,
  label,
  className,
}: {
  count: number;
  label: string;
  className?: string;
}) {
  if (count === 0) return null;
  return (
    <>
      <span
        aria-hidden
        data-testid="attention-count"
        className={cn(
          "inline-flex h-4 min-w-4 items-center justify-center rounded-full bg-primary px-1 text-[0.75em] font-medium text-primary-foreground tabular-nums",
          className,
        )}
      >
        {count}
      </span>
      <span className="sr-only">{label}</span>
    </>
  );
}
