import { type FileDiffMetadata, parsePatchFiles } from "@pierre/diffs";

import type { ReviewThread } from "@/lib/pullRequestReviewThreads";

export interface ReviewSuggestionSource {
  line: number;
  lines: string[];
  original: boolean;
}

/** A suggestion replaces its entire range, including unchanged lines within it. */
export function reviewSuggestionDiff(
  path: string,
  source: ReviewSuggestionSource,
  replacement: string,
): FileDiffMetadata {
  const added = replacement === "" ? [] : replacement.split(/\r?\n/);
  const patch = [
    "diff --git a/suggestion b/suggestion",
    "--- a/suggestion",
    "+++ b/suggestion",
    `@@ -${source.line},${source.lines.length} +${added.length ? source.line : source.line - 1},${added.length} @@`,
    ...source.lines.map((line) => `-${line}`),
    ...added.map((line) => `+${line}`),
    "",
  ].join("\n");
  const diff = parsePatchFiles(patch)[0].files[0];
  diff.name = path;
  // This card contains only the replacement range, without expandable surrounding context.
  diff.hunks[0].collapsedBefore = 0;
  return diff;
}

/** Read only a complete range from one side of a patch or an expanded file. */
function reviewRangeLines(
  file: FileDiffMetadata,
  side: ReviewThread["side"],
  start: number,
  end: number,
): string[] | null {
  if (!Number.isSafeInteger(start) || !Number.isSafeInteger(end) || start < 1 || end < start)
    return null;
  const left = side === "LEFT";
  const lines = left ? file.deletionLines : file.additionLines;
  let index = start - 1;
  if (file.isPartial) {
    const hunk = file.hunks.find((value) => {
      const offset = left ? value.deletionStart : value.additionStart;
      const count = left ? value.deletionCount : value.additionCount;
      return start >= offset && end < offset + count;
    });
    if (!hunk) return null;
    index =
      (left ? hunk.deletionLineIndex : hunk.additionLineIndex) +
      start -
      (left ? hunk.deletionStart : hunk.additionStart);
  }
  const selected = lines.slice(index, index + end - start + 1);
  return selected.length === end - start + 1
    ? selected.map((line) => line.replace(/\r?\n$/, ""))
    : null;
}

/** Prefer the displayed revision; label a comment's saved snippet as original context. */
export function reviewSuggestionSource(
  thread: ReviewThread,
  file: FileDiffMetadata | undefined,
): ReviewSuggestionSource | null {
  if (
    thread.subject_type !== "LINE" ||
    (thread.side !== "LEFT" && thread.side !== "RIGHT") ||
    (thread.start_side && thread.start_side !== thread.side)
  )
    return null;
  const end = thread.line;
  if (
    file &&
    !thread.outdated &&
    end !== null &&
    (file.name === thread.path || file.prevName === thread.path)
  ) {
    const start = thread.start_line ?? end;
    const lines = reviewRangeLines(file, thread.side, start, end);
    if (lines) return { line: start, lines, original: false };
  }
  // Older hosts omit the original range, so its length cannot be inferred safely.
  if (!thread.original_line || thread.original_start_line === undefined || !thread.diff_hunk)
    return null;
  try {
    const hunk = thread.diff_hunk.endsWith("\n") ? thread.diff_hunk : `${thread.diff_hunk}\n`;
    const original = parsePatchFiles(
      `diff --git a/review b/review\n--- a/review\n+++ b/review\n${hunk}`,
    )[0]?.files[0];
    if (!original) return null;
    const start = thread.original_start_line ?? thread.original_line;
    const lines = reviewRangeLines(original, thread.side, start, thread.original_line);
    return lines ? { line: start, lines, original: true } : null;
  } catch {
    return null;
  }
}
