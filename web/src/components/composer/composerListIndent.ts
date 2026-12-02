// Tab and Shift+Tab on a Markdown list item in the composer: nest it under the item
// above, or move it back out to its parent's level.

import remarkGfm from "remark-gfm";
import remarkParse from "remark-parse";
import { unified } from "unified";

const LIST_ITEM = /^([ \t]*)([-*•]|\d+[.)])([ \t]+)/;

const TAB_STOP = 4;

// Stands in for the text of an empty item, which Markdown can otherwise read as a paragraph
// continuation or a heading underline, though the user is about to type into it.
const EMPTY_ITEM_PLACEHOLDER = "x";

const parser = unified().use(remarkParse).use(remarkGfm);

/** The parts of a parsed tree this reads. */
interface MarkdownNode {
  type: string;
  position?: { start: { offset?: number }; end: { offset?: number } };
  children?: MarkdownNode[];
}

/** A list item with the list holding it and that list's own parent. */
interface PlacedListItem {
  item: MarkdownNode;
  list: MarkdownNode;
  listParent: MarkdownNode;
}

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
  const [whole, indent, marker, spacing] = match;
  const column = columnAfter(indent!);
  const markerEnd = columnAfter(marker!, column);
  const textColumn = columnAfter(spacing!, markerEnd);
  // An empty item, or text set five columns out (indented code), starts one past the marker.
  const startsPastMarker = line.length === whole!.length || textColumn - markerEnd > TAB_STOP;
  return {
    marker: marker!,
    spacing: spacing!,
    column,
    contentColumn: startsPastMarker ? markerEnd + 1 : textColumn,
    prefixLength: indent!.length + marker!.length,
  };
}

function leadingWhitespace(line: string): string {
  return line.match(/^[ \t]*/)![0];
}

function isOrderedMarker(marker: string): boolean {
  return /^\d/.test(marker);
}

/** The marker of the item after one marked *marker* in the same list. */
function followingMarker(marker: string): string {
  return isOrderedMarker(marker) ? `${Number.parseInt(marker, 10) + 1}${marker.at(-1)}` : marker;
}

interface CodeRange {
  start: number;
  end: number;
  /** The content column of the list item holding the code. */
  containerColumn: number;
}

/** The code blocks inside *item*, whose prefix in *value* is *prefix*. */
function codeRangesWithin(value: string, item: MarkdownNode, prefix: ListItemPrefix): CodeRange[] {
  const ranges: CodeRange[] = [];
  const visit = (node: MarkdownNode, containerColumn: number) => {
    const start = node.position?.start.offset;
    const end = node.position?.end.offset;
    if (node.type === "code" && start !== undefined && end !== undefined) {
      ranges.push({ start, end, containerColumn });
      return;
    }
    for (const child of node.children ?? []) {
      const column =
        child.type === "listItem"
          ? (linePrefix(value, child)?.contentColumn ?? containerColumn)
          : containerColumn;
      visit(child, column);
    }
  };
  visit(item, prefix.contentColumn);
  return ranges;
}

/** The leading whitespace of *line* up to *column*, the indentation its list containers own. */
function structuralIndent(line: string, column: number): string {
  const indent = leadingWhitespace(line);
  let length = 0;
  while (length < indent.length && columnAfter(indent.slice(0, length)) < column) length += 1;
  return indent.slice(0, length);
}

/** The list item whose marker starts at *offset*, with its list and that list's parent. */
function listItemAt(root: MarkdownNode, offset: number): PlacedListItem | null {
  const visit = (node: MarkdownNode, parent: MarkdownNode): PlacedListItem | null => {
    for (const child of node.children ?? []) {
      const start = child.position?.start.offset;
      const end = child.position?.end.offset;
      if (start === undefined || end === undefined || offset < start || offset >= end) continue;
      if (child.type === "listItem" && start === offset) {
        return { item: child, list: node, listParent: parent };
      }
      return visit(child, node);
    }
    return null;
  };
  return visit(root, root);
}

/**
 * The prefix of the item at *node*, or null unless its marker opens a line of *value*
 * (an item after a quote marker or another item's marker on the same line).
 */
function linePrefix(value: string, node: MarkdownNode | undefined): ListItemPrefix | null {
  const offset = node?.position?.start.offset;
  if (offset === undefined) return null;
  const lineStart = value.lastIndexOf("\n", offset - 1) + 1;
  const lineEnd = value.indexOf("\n", offset);
  const line = value.slice(lineStart, lineEnd < 0 ? value.length : lineEnd);
  const prefix = listItemPrefix(line);
  return prefix && lineStart + leadingWhitespace(line).length === offset ? prefix : null;
}

/**
 * The prefix nesting the item under the item before it in its list: indented to that
 * item's content column, or continuing its child list. Null for a list's first item.
 */
function nestedPrefix(value: string, placed: PlacedListItem, item: ListItemPrefix): string | null {
  const siblings = placed.list.children ?? [];
  const index = siblings.indexOf(placed.item);
  if (index < 1) return null;
  const previous = siblings[index - 1]!;
  const childList = previous.children?.at(-1);
  if (childList?.type === "list") {
    const child = linePrefix(value, childList.children?.at(-1));
    return child && " ".repeat(child.column) + followingMarker(child.marker);
  }
  const sibling = linePrefix(value, previous);
  if (!sibling) return null;
  const marker = isOrderedMarker(item.marker) ? `1${item.marker.at(-1)}` : item.marker;
  return " ".repeat(sibling.contentColumn) + marker;
}

/**
 * The prefix that moves a nested item to its parent's level, continuing the parent's list.
 * Null for an item that isn't nested in another.
 */
function parentLevelPrefix(value: string, placed: PlacedListItem): string | null {
  if (placed.listParent.type !== "listItem") return null;
  const parent = linePrefix(value, placed.listParent);
  return parent && " ".repeat(parent.column) + followingMarker(parent.marker);
}

/**
 * The edit Tab (or Shift+Tab when *outdent*) makes on the list item holding the selection,
 * or null when the key should keep its usual meaning: no list item, a selection across
 * lines, the first item of a list, or a top-level item. The item's nested lines move with it.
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
  const line = value.slice(lineStart, lineEnd);
  const item = listItemPrefix(line);
  if (!item) return null;
  const contentOffset = item.prefixLength + item.spacing.length;
  const placeholder = line.length === contentOffset ? EMPTY_ITEM_PLACEHOLDER : "";
  const parsed = value.slice(0, lineEnd) + placeholder + value.slice(lineEnd);
  const placed = listItemAt(
    parser.parse(parsed) as MarkdownNode,
    lineStart + leadingWhitespace(line).length,
  );
  if (!placed) return null;
  const prefix = outdent ? parentLevelPrefix(parsed, placed) : nestedPrefix(parsed, placed, item);
  if (prefix === null) return null;

  const shift = prefix.length - item.prefixLength;
  // A caret inside the marker lands where the item's text starts.
  const moved = (position: number) =>
    position - lineStart < contentOffset ? lineStart + contentOffset + shift : position + shift;
  const selection = { selectionStart: moved(selectionStart), selectionEnd: moved(selectionEnd) };
  const itemEnd = (placed.item.position?.end.offset ?? 0) - placeholder.length;
  if (itemEnd <= lineEnd) {
    return { start: lineStart, end: lineStart + item.prefixLength, text: prefix, ...selection };
  }
  // The item's later lines keep their place under its text.
  const bodyEndIndex = value.indexOf("\n", itemEnd);
  const bodyEnd = bodyEndIndex < 0 ? value.length : bodyEndIndex;
  const rewritten = listItemPrefix(prefix + line.slice(item.prefixLength))!;
  const columnShift = rewritten.contentColumn - item.contentColumn;
  const minimumColumn = prefix.length - prefix.trimStart().length + 1;
  const codeRanges = codeRangesWithin(parsed, placed.item, item);
  let bodyLineStart = lineEnd + 1 + placeholder.length;
  const body = value
    .slice(lineEnd + 1, bodyEnd)
    .split("\n")
    .map((bodyLine) => {
      const offset = bodyLineStart;
      bodyLineStart += bodyLine.length + 1;
      if (!bodyLine.trim()) return bodyLine;
      // In code, only the lists' indentation moves; the whitespace after it is code.
      const code = codeRanges.find((range) => offset > range.start && offset < range.end);
      const indent = code
        ? structuralIndent(bodyLine, code.containerColumn)
        : leadingWhitespace(bodyLine);
      const column = Math.max(minimumColumn, columnAfter(indent) + columnShift);
      return " ".repeat(column) + bodyLine.slice(indent.length);
    });
  return {
    start: lineStart,
    end: bodyEnd,
    text: [prefix + value.slice(lineStart + item.prefixLength, lineEnd), ...body].join("\n"),
    ...selection,
  };
}
