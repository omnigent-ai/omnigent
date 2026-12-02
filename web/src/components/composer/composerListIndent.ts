// Tab and Shift+Tab on a Markdown list item in the composer: nest it under the item
// above, or move it back out to its parent's level.

const LIST_ITEM = /^([ \t]*)([-*•]|\d+[.)])([ \t]+)/;

interface ListItemPrefix {
  indent: string;
  marker: string;
  spacing: string;
}

/** A replacement of `[start, end)` and the selection to restore after it. */
export interface ComposerListIndentEdit {
  start: number;
  end: number;
  text: string;
  selectionStart: number;
  selectionEnd: number;
}

function listItemPrefix(line: string): ListItemPrefix | null {
  const match = line.match(LIST_ITEM);
  if (!match) return null;
  const [, indent, marker, spacing] = match;
  return { indent: indent!, marker: marker!, spacing: spacing! };
}

function leadingWhitespace(line: string): number {
  return line.length - line.trimStart().length;
}

function isOrderedMarker(marker: string): boolean {
  return /^\d/.test(marker);
}

/** The marker of the item after one marked *marker* in the same list. */
function followingMarker(marker: string): string {
  return isOrderedMarker(marker) ? `${Number.parseInt(marker, 10) + 1}${marker.at(-1)}` : marker;
}

/**
 * The prefix that nests an item at *level* under the closest earlier item at its level.
 * The new indent is that item's content column, so numbered children stay nested in
 * Markdown; an existing child list sets the indent and continues its numbering instead.
 * Null for the first item at its level, which has nothing to nest under.
 */
function nestedPrefix(linesAbove: string[], item: ListItemPrefix): string | null {
  const level = item.indent.length;
  let child: { level: number; marker: string } | null = null;
  for (const line of linesAbove) {
    if (!line.trim()) continue;
    const lineLevel = leadingWhitespace(line);
    const other = listItemPrefix(line);
    if (!other) {
      // Unindented text ends the list; indented text continues an item.
      if (lineLevel === 0) return null;
      continue;
    }
    if (lineLevel > level) {
      if (child === null || lineLevel < child.level)
        child = { level: lineLevel, marker: other.marker };
      continue;
    }
    if (lineLevel < level) return null;
    if (child !== null) return " ".repeat(child.level) + followingMarker(child.marker);
    const indent = " ".repeat(level + other.marker.length + other.spacing.length);
    return indent + (isOrderedMarker(item.marker) ? `1${item.marker.at(-1)}` : item.marker);
  }
  return null;
}

/**
 * The prefix that moves a nested item to its parent's level, continuing the parent's list.
 * Null for an item with no parent above it.
 */
function parentLevelPrefix(linesAbove: string[], item: ListItemPrefix): string | null {
  const level = item.indent.length;
  for (const line of linesAbove) {
    if (!line.trim()) continue;
    const other = listItemPrefix(line);
    if (!other) {
      if (leadingWhitespace(line) === 0) return null;
      continue;
    }
    if (other.indent.length < level) return other.indent + followingMarker(other.marker);
  }
  return null;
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
  const oldPrefixLength = item.indent.length + item.marker.length;
  const contentOffset = oldPrefixLength + item.spacing.length;
  const shift = prefix.length - oldPrefixLength;
  // A caret inside the marker lands where the item's text starts.
  const moved = (position: number) =>
    position - lineStart < contentOffset ? lineStart + contentOffset + shift : position + shift;
  return {
    start: lineStart,
    end: lineStart + oldPrefixLength,
    text: prefix,
    selectionStart: moved(selectionStart),
    selectionEnd: moved(selectionEnd),
  };
}
