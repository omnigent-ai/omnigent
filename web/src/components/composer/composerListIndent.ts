// Tab and Shift+Tab on a Markdown list item in the composer: nest it under the item
// above, or move it back out to its parent's level.

const LIST_ITEM = /^([ \t]*)([-*•]|\d+[.)])([ \t]+)/;

const TAB_STOP = 4;

interface ListItemPrefix {
  marker: string;
  spacing: string;
  /** The column of the marker, with tabs expanded. */
  column: number;
  /** The column where the item's text starts. */
  contentColumn: number;
  /** Characters in the indent and marker, the part an edit rewrites. */
  prefixLength: number;
}

/** A replacement of `[start, end)` and the selection to restore after it. */
export interface ComposerListIndentEdit {
  start: number;
  end: number;
  text: string;
  selectionStart: number;
  selectionEnd: number;
}

/** The column after `text` when it starts at *column*, with tab stops as Markdown counts them. */
function columnAfter(text: string, column = 0): number {
  let next = column;
  for (const character of text) {
    next = character === "\t" ? next + TAB_STOP - (next % TAB_STOP) : next + 1;
  }
  return next;
}

function listItemPrefix(line: string): ListItemPrefix | null {
  const match = line.match(LIST_ITEM);
  if (!match) return null;
  const [, indent, marker, spacing] = match;
  const column = columnAfter(indent!);
  return {
    marker: marker!,
    spacing: spacing!,
    column,
    contentColumn: columnAfter(marker! + spacing!, column),
    prefixLength: indent!.length + marker!.length,
  };
}

function leadingWhitespace(line: string): string {
  return line.match(/^[ \t]*/)![0];
}

function indentColumn(line: string): number {
  return columnAfter(leadingWhitespace(line));
}

function isOrderedMarker(marker: string): boolean {
  return /^\d/.test(marker);
}

/** The marker of the item after one marked *marker* in the same list. */
function followingMarker(marker: string): string {
  return isOrderedMarker(marker) ? `${Number.parseInt(marker, 10) + 1}${marker.at(-1)}` : marker;
}

/**
 * The prefix nesting *item* under the previous item at its level: indented to that item's
 * content column, or continuing its existing child list. Null for a list's first item.
 */
function nestedPrefix(linesAbove: string[], item: ListItemPrefix): string | null {
  let child: { column: number; marker: string } | null = null;
  for (const line of linesAbove) {
    if (!line.trim()) continue;
    const lineColumn = indentColumn(line);
    const other = listItemPrefix(line);
    if (!other) {
      // Unindented text ends the list; indented text continues an item.
      if (lineColumn === 0) return null;
      continue;
    }
    if (lineColumn > item.column) {
      if (child === null || lineColumn < child.column)
        child = { column: lineColumn, marker: other.marker };
      continue;
    }
    if (lineColumn < item.column) return null;
    if (child !== null) return " ".repeat(child.column) + followingMarker(child.marker);
    const marker = isOrderedMarker(item.marker) ? `1${item.marker.at(-1)}` : item.marker;
    return " ".repeat(other.contentColumn) + marker;
  }
  return null;
}

/**
 * The prefix that moves a nested item to its parent's level, continuing the parent's list.
 * Null for an item with no parent above it.
 */
function parentLevelPrefix(linesAbove: string[], item: ListItemPrefix): string | null {
  for (const line of linesAbove) {
    if (!line.trim()) continue;
    const other = listItemPrefix(line);
    if (!other) {
      if (indentColumn(line) === 0) return null;
      continue;
    }
    if (other.column < item.column) return " ".repeat(other.column) + followingMarker(other.marker);
  }
  return null;
}

/** The lines after an item that belong to it (deeper lines, and blank lines between them). */
function itemBody(linesBelow: string[], item: ListItemPrefix): string[] {
  let count = 0;
  for (const [index, line] of linesBelow.entries()) {
    if (!line.trim()) continue;
    if (indentColumn(line) <= item.column) break;
    count = index + 1;
  }
  return linesBelow.slice(0, count);
}

/**
 * The edit Tab (or Shift+Tab when *outdent*) makes on the list item holding the selection,
 * or null when the key should keep its usual meaning: no list item, a selection across
 * lines, the first item of a list, or a top-level item.
 */
export function composerListIndentEdit(
  value: string,
  selectionStart: number,
  selectionEnd: number,
  outdent: boolean,
): ComposerListIndentEdit | null {
  const lineStart = value.lastIndexOf("\n", selectionStart - 1) + 1;
  const lineEndIndex = value.indexOf("\n", selectionStart);
  const lineEnd = lineEndIndex < 0 ? value.length : lineEndIndex;
  if (selectionEnd > lineEnd) return null;
  const item = listItemPrefix(value.slice(lineStart, lineEnd));
  if (!item) return null;
  const linesAbove =
    lineStart === 0
      ? []
      : value
          .slice(0, lineStart - 1)
          .split("\n")
          .reverse();
  const prefix = outdent ? parentLevelPrefix(linesAbove, item) : nestedPrefix(linesAbove, item);
  if (prefix === null) return null;
  const shift = prefix.length - item.prefixLength;
  const contentOffset = item.prefixLength + item.spacing.length;
  // A caret inside the marker lands where the item's text starts.
  const moved = (position: number) =>
    position - lineStart < contentOffset ? lineStart + contentOffset + shift : position + shift;
  const selection = { selectionStart: moved(selectionStart), selectionEnd: moved(selectionEnd) };
  const body = lineEndIndex < 0 ? [] : itemBody(value.slice(lineEnd + 1).split("\n"), item);
  if (body.length === 0) {
    return { start: lineStart, end: lineStart + item.prefixLength, text: prefix, ...selection };
  }
  // The item's own nested lines move with it, keeping their place under its text.
  const columnShift = columnAfter(item.spacing, prefix.length) - item.contentColumn;
  const minimumColumn = prefix.length - prefix.trimStart().length + 1;
  const bodyText = body.map((line) => {
    if (!line.trim()) return line;
    const indent = leadingWhitespace(line);
    const column = Math.max(minimumColumn, columnAfter(indent) + columnShift);
    return " ".repeat(column) + line.slice(indent.length);
  });
  const bodyLength = body.reduce((length, line) => length + 1 + line.length, 0);
  return {
    start: lineStart,
    end: lineEnd + bodyLength,
    text: [prefix + value.slice(lineStart + item.prefixLength, lineEnd), ...bodyText].join("\n"),
    ...selection,
  };
}
