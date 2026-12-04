// Only chips recorded in this tab can be restored, and only for the recorded plain text.

export interface MentionCopyChip {
  start: number;
  end: number;
  marker: string;
}

export interface MentionCopyRecord {
  /** Normalized text/plain placed on the clipboard. */
  copiedText: string;
  /** Clean text to insert, with chip offsets into it. */
  text: string;
  chips: MentionCopyChip[];
}

let latestCopy: MentionCopyRecord | null = null;
const normalizeCopy = (text: string) => text.replace(/\r\n?/g, "\n").replace(/\u00a0/g, " ");

export function rememberMentionCopy(record: MentionCopyRecord): void {
  latestCopy = {
    ...record,
    copiedText: normalizeCopy(record.copiedText),
    text: record.text.replace(/\u00a0/g, " "),
  };
}

export function clearMentionCopy(): void {
  latestCopy = null;
}

// Capture on window runs before descendant handlers that stop propagation.
if (typeof window !== "undefined") {
  window.addEventListener("copy", clearMentionCopy, true);
  window.addEventListener("cut", clearMentionCopy, true);
}

export function matchMentionCopy(text: string): MentionCopyRecord | null {
  return latestCopy && normalizeCopy(text) === latestCopy.copiedText ? latestCopy : null;
}

// Chrome adds whitespace around inline-flex pills; count the other characters to map DOM offsets.
const nonSpace = (text: string) => text.replace(/\s/g, "");

function skipNonSpace(text: string, start: number, count: number): number {
  let index = start;
  for (let seen = 0; seen < count && index < text.length; index += 1) {
    if (!/\s/.test(text[index]!)) seen += 1;
  }
  return index;
}

function rendersInline(node: Node | null): boolean {
  if (!node) return false;
  if (node.nodeType === Node.TEXT_NODE) return true;
  return (
    node instanceof HTMLElement &&
    node.tagName !== "BR" &&
    getComputedStyle(node).display.startsWith("inline")
  );
}

function neighbourOf(
  node: Node,
  direction: "previousSibling" | "nextSibling",
  container: Element,
): Node | null {
  const sibling = node[direction];
  if (sibling?.nodeType === Node.TEXT_NODE && !sibling.textContent?.trim()) {
    return neighbourOf(sibling, direction, container);
  }
  if (sibling) return sibling;
  const parent = node.parentNode;
  if (!parent || parent === container || !rendersInline(parent)) return null;
  return neighbourOf(parent, direction, container);
}

function joinGap(gap: string, afterInline: boolean, beforeInline: boolean): string {
  let joined = gap;
  if (afterInline) joined = joined.replace(/^\s*/, (run) => run.replace(/\n/, ""));
  if (beforeInline) joined = joined.replace(/\s*$/, (run) => run.replace(/\n(?=[^\n]*$)/, ""));
  return joined;
}

function copiedLabelSpan(
  browserText: string,
  range: Range,
  pill: Element,
): { start: number; end: number } | null {
  const label = pill.textContent ?? "";
  if (!label || !range.intersectsNode(pill)) return null;
  const selected = document.createRange();
  selected.selectNodeContents(pill);
  if (selected.compareBoundaryPoints(Range.START_TO_START, range) < 0) {
    selected.setStart(range.startContainer, range.startOffset);
  }
  if (selected.compareBoundaryPoints(Range.END_TO_END, range) > 0) {
    selected.setEnd(range.endContainer, range.endOffset);
  }
  if (selected.toString() !== label) return null;
  const before = document.createRange();
  before.setStart(range.startContainer, range.startOffset);
  before.setEnd(selected.startContainer, selected.startOffset);
  const preceding = nonSpace(before.toString());
  let start = skipNonSpace(browserText, 0, preceding.length);
  if (nonSpace(browserText.slice(0, start)) !== preceding) return null;
  while (start < browserText.length && /\s/.test(browserText[start]!)) start += 1;
  const end = skipNonSpace(browserText, start, nonSpace(label).length);
  return normalizeCopy(browserText.slice(start, end)) === normalizeCopy(label)
    ? { start, end }
    : null;
}

export function transcriptMentionCopy(
  browserText: string,
  range: Range,
  container: Element,
): MentionCopyRecord | null {
  const spans: { pill: Element; start: number; end: number }[] = [];
  for (const pill of container.querySelectorAll("[data-omnigent-mention]")) {
    const span = copiedLabelSpan(browserText, range, pill);
    if (span && span.start >= (spans.at(-1)?.end ?? 0)) spans.push({ pill, ...span });
  }
  if (!spans.length) return null;
  let text = "";
  let cursor = 0;
  let previous: Element | null = null;
  const chips: MentionCopyChip[] = [];
  for (const { pill, start, end } of spans) {
    text += joinGap(
      browserText.slice(cursor, start),
      previous !== null && rendersInline(neighbourOf(previous, "nextSibling", container)),
      rendersInline(neighbourOf(pill, "previousSibling", container)),
    );
    const label = pill.textContent!;
    chips.push({
      start: text.length,
      end: text.length + label.length,
      marker: pill.getAttribute("data-omnigent-mention")!,
    });
    text += label;
    cursor = end;
    previous = pill;
  }
  text += joinGap(
    browserText.slice(cursor),
    previous !== null && rendersInline(neighbourOf(previous, "nextSibling", container)),
    false,
  );
  return { copiedText: browserText, text, chips };
}

export function recordTranscriptMentionCopy(container: Element): void {
  const selection = window.getSelection();
  if (!selection || selection.isCollapsed || selection.rangeCount !== 1) return;
  const record = transcriptMentionCopy(selection.toString(), selection.getRangeAt(0), container);
  if (record) rememberMentionCopy(record);
}
