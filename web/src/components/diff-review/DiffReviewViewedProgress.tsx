// The review toolbar's viewed count: a ring that fills as files are marked viewed, and
// "3 / 6 viewed". Assistive tech reads the ring's "3 of 6 files viewed" instead of the text.

import { ProgressRing } from "@/components/ui/progress-ring";

import type { ViewedProgress } from "./viewedFiles";

/** The accessible name for `viewed` of `total` files viewed. */
export function viewedProgressLabel({ viewed, total }: ViewedProgress): string {
  return `${viewed} of ${total} ${total === 1 ? "file" : "files"} viewed`;
}

/** Nothing while the review has no file that can be marked viewed. */
export function DiffReviewViewedProgress({ progress }: { progress: ViewedProgress }) {
  const { viewed, total } = progress;
  if (total === 0) return null;
  return (
    <span
      className="flex items-center gap-1.5 px-1 whitespace-nowrap tabular-nums text-muted-foreground"
      data-testid="diff-review-viewed-progress"
    >
      <ProgressRing
        value={viewed}
        max={total}
        aria-label={viewedProgressLabel(progress)}
        getValueLabel={() => `${viewed} of ${total}`}
      />
      <span aria-hidden="true">
        <span className="font-medium text-foreground">{viewed}</span>
        {" / "}
        <span className="font-medium text-foreground">{total}</span> viewed
      </span>
    </span>
  );
}
