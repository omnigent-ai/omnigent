import type { RenderItem } from "@/lib/renderItems";

export type TaskMarkerItem = Extract<RenderItem, { kind: "subagent_activity" }>;

export type TurnSegment =
  | { kind: "work" | "text"; items: RenderItem[]; startIndex: number }
  | { kind: "exempt"; item: RenderItem; index: number }
  // A task marker outlines the turn: it stays in view, and the work on either side folds apart.
  | { kind: "marker"; item: TaskMarkerItem; index: number };

/**
 * A run of only notices folds with the nearest work between the same task
 * markers, earlier first. With no work there to fold into, the notices stay
 * visible where they landed.
 */
export function foldNoticeRuns(segments: TurnSegment[]): TurnSegment[] {
  const isNoticeRun = (segment: TurnSegment): boolean =>
    segment.kind === "work" && segment.items.every((item) => item.kind === "subagent_activity");
  const folded: TurnSegment[] = [];
  for (let start = 0; start < segments.length;) {
    let end = start;
    let firstWork: Extract<TurnSegment, { items: RenderItem[] }> | undefined;
    while (end < segments.length && segments[end].kind !== "marker") {
      const segment = segments[end++];
      if (!firstWork && segment.kind === "work" && !isNoticeRun(segment)) firstWork = segment;
    }
    let earlierWork: typeof firstWork;
    const leadingNotices: RenderItem[][] = [];
    for (let index = start; index < end; index++) {
      const segment = segments[index];
      if (segment.kind !== "work") {
        folded.push(segment);
        continue;
      }
      if (isNoticeRun(segment)) {
        if (earlierWork) {
          for (const item of segment.items) earlierWork.items.push(item);
        } else if (firstWork) {
          leadingNotices.push(segment.items);
        } else {
          segment.items.forEach((item, offset) =>
            folded.push({ kind: "exempt", item, index: segment.startIndex + offset }),
          );
        }
        continue;
      }
      if (leadingNotices.length > 0) {
        // Separate leading runs were prepended in arrival order, reversing the runs.
        const workItems = segment.items.slice();
        segment.items.length = 0;
        for (let leading = leadingNotices.length - 1; leading >= 0; leading--) {
          for (const item of leadingNotices[leading]) segment.items.push(item);
        }
        for (const item of workItems) segment.items.push(item);
        leadingNotices.length = 0;
      }
      earlierWork = segment;
      folded.push(segment);
    }
    if (end < segments.length) folded.push(segments[end]);
    start = end + 1;
  }
  return folded;
}
