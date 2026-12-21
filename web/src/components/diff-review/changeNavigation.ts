// Stepping through a review's changes: each block of changed lines is a stop, in the order the
// review lists its files, and a file with no text diff to step through is one stop at its header.

import type { FileDiffMetadata } from "@pierre/diffs";
import type { DiffReviewFile } from "./diffReviewModel";
import type { DiffReviewContent } from "./reviewItems";

export interface ChangeStop {
  path: string;
  /** The block's first row: its first deleted line, else its first added one. Absent for a header. */
  line?: number;
  side?: "additions" | "deletions";
  /** The current-version line the block starts at, or 0 for a header, to order stops by. */
  currentLine: number;
}

/** A place in the review: a file and, when known, a current-version line in it. */
export interface ReviewPosition {
  path: string;
  line?: number;
}

/** The change blocks of one file's diff, top to bottom. */
export function fileChangeStops(path: string, fileDiff: FileDiffMetadata): ChangeStop[] {
  const stops: ChangeStop[] = [];
  for (const hunk of fileDiff.hunks) {
    // A side with no lines in the hunk names the line before it, not its first line.
    let deletionLine = hunk.deletionCount === 0 ? hunk.deletionStart + 1 : hunk.deletionStart;
    let additionLine = hunk.additionCount === 0 ? hunk.additionStart + 1 : hunk.additionStart;
    for (const content of hunk.hunkContent) {
      if (content.type === "context") {
        deletionLine += content.lines;
        additionLine += content.lines;
        continue;
      }
      if (content.deletions > 0) {
        stops.push({ path, line: deletionLine, side: "deletions", currentLine: additionLine });
      } else if (content.additions > 0) {
        stops.push({ path, line: additionLine, side: "additions", currentLine: additionLine });
      }
      deletionLine += content.deletions;
      additionLine += content.additions;
    }
  }
  return stops;
}

/**
 * Every stop in the listed files. A file folded away, still loading, binary, without a diff, or
 * shown as a rich preview keeps its fold and is one stop at its header.
 */
export function reviewChangeStops(
  files: readonly DiffReviewFile[],
  contents: ReadonlyMap<string, DiffReviewContent>,
  headerOnly: (path: string) => boolean,
): ChangeStop[] {
  return files.flatMap((file) => {
    const content = contents.get(file.path);
    const blocks =
      !file.isBinary && content?.status === "ready" && !headerOnly(file.path)
        ? fileChangeStops(file.path, content.fileDiff)
        : [];
    return blocks.length > 0 ? blocks : [{ path: file.path, currentLine: 0 }];
  });
}

/**
 * The stop after (`direction` 1) or before (-1) `from`, wrapping past either end; `wrapped`
 * says it did. Without a known place, the first or last stop.
 */
export function adjacentChangeStop(
  stops: readonly ChangeStop[],
  from: ReviewPosition | undefined,
  direction: 1 | -1,
  fileOrder: ReadonlyMap<string, number>,
): { stop: ChangeStop; wrapped: boolean } | undefined {
  if (stops.length === 0) return undefined;
  const edge = direction === 1 ? stops[0]! : stops[stops.length - 1]!;
  const fromFile = from ? fileOrder.get(from.path) : undefined;
  if (!from || fromFile === undefined) return { stop: edge, wrapped: false };
  const fromLine = from.line ?? 0;
  const compare = (stop: ChangeStop) =>
    (fileOrder.get(stop.path) ?? 0) - fromFile || stop.currentLine - fromLine;
  const found =
    direction === 1
      ? stops.find((stop) => compare(stop) > 0)
      : stops.findLast((stop) => compare(stop) < 0);
  return found ? { stop: found, wrapped: false } : { stop: edge, wrapped: true };
}

/** The file after or before `path` among `paths`, wrapping; the first or last without one. */
export function adjacentFile(
  paths: readonly string[],
  path: string | null | undefined,
  direction: 1 | -1,
): string | undefined {
  if (paths.length === 0) return undefined;
  const index = path ? paths.indexOf(path) : -1;
  if (index < 0) return direction === 1 ? paths[0] : paths[paths.length - 1];
  return paths[(index + direction + paths.length) % paths.length];
}
