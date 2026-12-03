/**
 * Remembers the latest copy's mention chips in memory, so a paste of the same text restores them.
 * Only our own copy handlers write it, so no external clipboard content can create a chip.
 */

/** A chip in a copy record: its span in the record's `text`, and the sent marker it stands for. */
export interface MentionCopyChip {
  start: number;
  end: number;
  marker: string;
}

/** What the clipboard holds (`copiedText`), and the clean text to insert in its place (`text`). */
export interface MentionCopyRecord {
  copiedText: string;
  text: string;
  chips: MentionCopyChip[];
}

// The attribute a sent mention pill carries, holding the marker it was sent as.
const MENTION_MARKER_ATTRIBUTE = "data-omnigent-mention";

// shortcut: the record lives in this tab's memory, so a copy pasted in another tab is plain text.
let latestCopy: MentionCopyRecord | null = null;
// Set by a recorder during a copy or cut; the document listeners below read it.
let recordedThisCopy = false;
let copyListening = false;

/** Keep `record` as the latest copy, or clear the copy with null. Every copy overwrites the last. */
export function rememberMentionCopy(record: MentionCopyRecord | null): void {
  listenForCopies();
  recordedThisCopy = true;
  latestCopy = record;
}

/** Drop the record for a programmatic clipboard write, which fires no copy event. */
export function clearMentionCopy(): void {
  latestCopy = null;
}

/**
 * Clears the record on a copy or cut that no recorder handled. The capture listener resets the flag
 * before any recorder runs, so a call made outside a copy can't leave it set. The bubble listener runs
 * after the recorders, which are React's root and CodeMirror's content handlers. Installed once.
 */
function listenForCopies(): void {
  if (copyListening || typeof document === "undefined") return;
  copyListening = true;
  for (const type of ["copy", "cut"]) {
    document.addEventListener(
      type,
      () => {
        recordedThisCopy = false;
      },
      true,
    );
    document.addEventListener(type, () => {
      if (!recordedThisCopy) latestCopy = null;
    });
  }
}

// Only line endings and NBSP are normalized, as the clipboard may rewrite them. Any other difference,
// whitespace included, means the copy changed, and restoring its chips would insert stale text.
const normalizeCopy = (text: string) => text.replace(/\r\n?/g, "\n").replace(/\u00a0/g, " ");

/** The latest copy when `pastedPlain` equals it after normalizing, else null. */
export function matchMentionCopy(pastedPlain: string): MentionCopyRecord | null {
  if (latestCopy === null) return null;
  return normalizeCopy(pastedPlain) === normalizeCopy(latestCopy.copiedText) ? latestCopy : null;
}

// \s covers CRLF and NBSP; used only to map DOM label positions to browser text.
const nonSpace = (text: string) => text.replace(/\s/g, "");

/** Index just past the first `count` non-whitespace characters of `text`, from `from`. */
function skipNonSpace(text: string, from: number, count: number): number {
  let index = from;
  for (let seen = 0; seen < count && index < text.length; index += 1) {
    if (!/\s/.test(text[index]!)) seen += 1;
  }
  return index;
}

/** The first non-whitespace index after the first `count` non-whitespace characters of `text`. */
function afterNonSpace(text: string, count: number): number {
  let index = skipNonSpace(text, 0, count);
  while (index < text.length && /\s/.test(text[index]!)) index += 1;
  return index;
}

/** Whether `node` renders inline: a text node, or an inline-level element other than a `<br>`. */
function rendersInline(node: Node | null | undefined): boolean {
  if (!node) return false;
  if (node.nodeType === Node.TEXT_NODE) return true;
  if (!(node instanceof HTMLElement) || node.tagName === "BR") return false;
  return getComputedStyle(node).display.startsWith("inline");
}

/**
 * The node beside `node` in `step`'s direction, past any whitespace-only text the renderer put there.
 * When there is none, it is the sibling of the inline wrapper around `node`, up to `container`.
 */
function neighbourOf(
  node: Node,
  step: "previousSibling" | "nextSibling",
  container: Element,
): Node | null {
  const sibling = node[step];
  if (sibling?.nodeType === Node.TEXT_NODE && !sibling.textContent?.trim()) {
    return neighbourOf(sibling, step, container);
  }
  if (sibling) return sibling;
  const parent = node.parentNode;
  if (!parent || parent === container || !rendersInline(parent)) return null;
  return neighbourOf(parent, step, container);
}

/** `gap` without the line breaks at an edge that touches an inline neighbour. */
function joinGap(gap: string, leadingInline: boolean, trailingInline: boolean): string {
  let joined = gap;
  if (leadingInline) joined = joined.replace(/^\s*/, (run) => run.replace(/\n/g, ""));
  if (trailingInline) joined = joined.replace(/\s*$/, (run) => run.replace(/\n/g, ""));
  return joined;
}

/**
 * Where a pill's label sits in `browserText`, when the selection covers the whole label. The pill's
 * selected part must read as the full label, so a selection ending or starting inside it counts.
 * Counting non-whitespace characters skips the line breaks Chrome puts around inline pills.
 */
function copiedLabelSpan(
  browserText: string,
  range: Range,
  pill: Element,
): { start: number; end: number } | null {
  const label = nonSpace(pill.textContent ?? "");
  if (label === "") return null;
  // The pill's contents, clipped to the selection's ends.
  const selected = document.createRange();
  selected.selectNodeContents(pill);
  if (selected.compareBoundaryPoints(Range.START_TO_START, range) < 0) {
    selected.setStart(range.startContainer, range.startOffset);
  }
  if (selected.compareBoundaryPoints(Range.END_TO_END, range) > 0) {
    selected.setEnd(range.endContainer, range.endOffset);
  }
  if (nonSpace(selected.toString()) !== label) return null;
  const before = document.createRange();
  before.setStart(range.startContainer, range.startOffset);
  before.setEnd(selected.startContainer, selected.startOffset);
  const start = afterNonSpace(browserText, nonSpace(before.toString()).length);
  const end = skipNonSpace(browserText, start, label.length);
  return nonSpace(browserText.slice(start, end)) === label ? { start, end } : null;
}

/**
 * The copy record for `range` inside a sent user message's `container`: its pills that the
 * selection covers whole. `browserText` is what the copy puts on the clipboard. Null when no
 * pill's label is copied, so a plain copy records nothing.
 */
export function transcriptMentionCopy(
  browserText: string,
  range: Range,
  container: Element,
): MentionCopyRecord | null {
  const spans: { pill: Element; start: number; end: number }[] = [];
  for (const pill of Array.from(container.querySelectorAll(`[${MENTION_MARKER_ATTRIBUTE}]`))) {
    const span = copiedLabelSpan(browserText, range, pill);
    if (span && span.start >= (spans.at(-1)?.end ?? 0)) spans.push({ pill, ...span });
  }
  if (spans.length === 0) return null;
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
    const label = pill.textContent ?? "";
    const marker = pill.getAttribute(MENTION_MARKER_ATTRIBUTE) ?? "";
    chips.push({ start: text.length, end: text.length + label.length, marker });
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

/**
 * Remember what a copy in a sent user message selected, or clear the record when it selects nothing.
 * shortcut: a selection that starts before the user bubble isn't recorded, so it pastes as plain text.
 */
export function recordTranscriptMentionCopy(container: Element): void {
  const selection = window.getSelection();
  if (!selection || selection.isCollapsed || selection.rangeCount === 0) {
    rememberMentionCopy(null);
    return;
  }
  rememberMentionCopy(
    transcriptMentionCopy(selection.toString(), selection.getRangeAt(0), container),
  );
}
