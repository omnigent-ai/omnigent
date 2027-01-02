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

const BACKWARD_REFERENCE = new RegExp(
  [
    // "above" ending a clause: "See above.", "in my update above.", but not "stayed well above."
    String.raw`\b(?!(?:was|were|stayed|stays|remained|remains|rose|rises|went|goes|well|just|slightly|far|still|or|and)\s)\w+\s+above(?=\s*(?:[.,;:!)]|$))`,
    String.raw`\b(?:shown|printed|displayed|listed|posted|noted|mentioned|described|see)\s+above\b(?!\s*[\d$%€£]|\s+(?:the\s+)?(?:threshold|baseline|limit|average|target|sla|budget|expected|normal)\b)`,
    // A noun then a verb, so comparisons like "results above the baseline" don't match.
    String.raw`\b(?:output|report|results?|logs?|summary|update|message)\s+above\s+(?:shows?|has|have|lists?|contains?|confirms?|is|are|was|were)\b`,
    // `[^\S\n]` keeps long blank runs linear; `\s` would rescan them from each newline.
    String.raw`(?:^|[.!?]\s+|\n[^\S\n]*)above(?:\s+(?:is|are)\b|\s*:)`,
    // Directions to scroll, not a description of scrolling ("fixed scrolling up in the chat").
    String.raw`\bscroll(?:ing)?\s+up\b(?=\s*(?:to\b|for\b|[.,;:!)]|$))`,
  ].join("|"),
  "i",
);

/** Whether a message sends the reader back to earlier output ("printed above", "scroll up"). */
export function pointsBackward(text: string): boolean {
  return BACKWARD_REFERENCE.test(text);
}

/** The work run just before each finished message that points back, past cards and task markers. */
export function backReferencedWork(segments: TurnSegment[]): Set<TurnSegment> {
  const referenced = new Set<TurnSegment>();
  segments.forEach((segment, index) => {
    if (segment.kind !== "text") return;
    // A later message in the same run points past the first one, not to the work.
    const first = segment.items.find((item) => item.kind === "text" && item.text.trim());
    if (first?.kind !== "text" || !first.final || !pointsBackward(first.text)) return;
    const target = segments
      .slice(0, index)
      .findLast((earlier) => earlier.kind === "work" || earlier.kind === "text");
    if (target?.kind === "work") referenced.add(target);
  });
  return referenced;
}
