// The review toolbar's file count, after its filters. A review whose files can be marked
// shows a ring that fills as files are viewed and "3 / 6 viewed" over all its markable files,
// with "4 shown" while filters or a search list fewer; any other review shows "6 files".

import { ProgressRing } from "@/components/ui/progress-ring";
import { cn } from "@/lib/utils";

import type { ViewedProgress } from "./viewedFiles";

/** "1 file" or "6 files". */
function filesLabel(count: number): string {
  return `${count} ${count === 1 ? "file" : "files"}`;
}

/** The accessible name for `viewed` of `total` files viewed. */
function viewedProgressLabel({ viewed, total }: ViewedProgress): string {
  return `${viewed} of ${total} ${total === 1 ? "file" : "files"} viewed`;
}

export function DiffReviewFileCount({
  fileCount,
  allFileCount = fileCount,
  viewed,
  leadsToolbar = true,
}: {
  /** The files the list shows. */
  fileCount: number;
  /** Every file in the review, whatever the filters list. */
  allFileCount?: number;
  /** Absent, or with no file to mark, shows the plain count. */
  viewed?: ViewedProgress;
  /** First in the toolbar, it's inset to line up with the buttons' glyphs; after them, it isn't. */
  leadsToolbar?: boolean;
}) {
  const inset = leadsToolbar && "pl-1";
  if (!viewed || viewed.total === 0) {
    return (
      <span
        className={cn("whitespace-nowrap text-muted-foreground", inset)}
        data-testid="diff-review-file-count"
      >
        {filesLabel(fileCount)}
      </span>
    );
  }
  const filtered = fileCount < allFileCount;
  return (
    <span
      className={cn(
        "flex items-center gap-1.5 whitespace-nowrap tabular-nums text-muted-foreground",
        inset,
      )}
      data-testid="diff-review-file-count"
    >
      <ProgressRing
        value={viewed.viewed}
        max={viewed.total}
        aria-label={viewedProgressLabel(viewed)}
        getValueLabel={() => `${viewed.viewed} of ${viewed.total}`}
      />
      <span aria-hidden="true" data-testid="diff-review-viewed-progress">
        <span className="font-medium text-foreground">{viewed.viewed}</span>
        {" / "}
        <span className="font-medium text-foreground">{viewed.total}</span> viewed
        {filtered && ` · ${fileCount} shown`}
      </span>
      {filtered && <span className="sr-only">{filesLabel(fileCount)} shown</span>}
    </span>
  );
}
