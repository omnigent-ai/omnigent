// Markdown list editing in the composer. Space after a typed marker starts or re-marks an
// item, a newline continues the list, and Tab and Shift+Tab nest an item under the one
// above or move it back out. Numbered lists stay in sequence through each edit.

import remarkGfm from "remark-gfm";
import remarkParse from "remark-parse";
import { unified } from "unified";

const LIST_ITEM = /^([ \t]*)([-*+•]|\d+[.)])([ \t]+)/;
// The part of a line before the caret: an item's prefix and its text so far.
const LIST_ITEM_BEFORE_CARET = /^([ \t]*)([-*+•]|\d+[.)])([ \t]+)(.*)$/;
// A marker just typed at the start of a line, or as the only text of an item.
const TYPED_MARKER = /^([ \t]*)([-*+]|\d+[.)])$/;
const TYPED_MARKER_IN_EMPTY_ITEM = /^([ \t]*)(?:[-*+•]|\d+[.)])[ \t]+([-*+]|\d+[.)])$/;

const TAB_STOP = 4;

// Stands in for the text of an empty item, which Markdown can otherwise read as a paragraph
// continuation or a heading underline, though the user is about to type into it.
const EMPTY_ITEM_PLACEHOLDER = "x";

const parser = unified().use(remarkParse).use(remarkGfm);

/** The parts of a parsed tree this reads. */
interface MarkdownNode {
  type: string;
  ordered?: boolean | null;
  position?: { start: { offset?: number }; end: { offset?: number } };
  children?: MarkdownNode[];
}

/** A draft's Markdown tree, with each node placed on a line of the draft. */
interface ParsedLines {
  root: MarkdownNode;
  lineStarts: number[];
}

/** A list item with the list holding it and that list's own parent. */
interface PlacedListItem {
  item: MarkdownNode;
  list: MarkdownNode;
  listParent: MarkdownNode;
}

interface ListItemPrefix {
  marker: string;
  /** The column of the marker, with tabs expanded. */
  column: number;
  /** The column where the item's text starts. */
  contentColumn: number;
  /** Characters in the indent and marker, the part an edit rewrites. */
  prefixLength: number;
  /** Characters before the item's text. */
  contentOffset: number;
}

/** A replacement of `[start, end)` and the selection to restore after it. */
export interface ComposerListEdit {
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
    column,
    contentColumn: startsPastMarker ? markerEnd + 1 : textColumn,
    prefixLength: indent!.length + marker!.length,
    contentOffset: whole!.length,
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

function parseLines(lines: readonly string[]): ParsedLines {
  const lineStarts: number[] = [];
  let offset = 0;
  const filled = lines.map((line) => {
    lineStarts.push(offset);
    const prefix = listItemPrefix(line);
    const text =
      prefix && prefix.contentOffset === line.length ? line + EMPTY_ITEM_PLACEHOLDER : line;
    offset += text.length + 1;
    return text;
  });
  return { root: parser.parse(filled.join("\n")) as MarkdownNode, lineStarts };
}

/** The line holding *offset* of the parsed text. */
function lineAt(parsed: ParsedLines, offset: number): number {
  let low = 0;
  let high = parsed.lineStarts.length - 1;
  while (low < high) {
    const middle = Math.ceil((low + high) / 2);
    if (parsed.lineStarts[middle]! <= offset) low = middle;
    else high = middle - 1;
  }
  return low;
}

function firstLine(parsed: ParsedLines, node: MarkdownNode): number {
  return lineAt(parsed, node.position?.start.offset ?? 0);
}

function lastLine(parsed: ParsedLines, node: MarkdownNode): number {
  return lineAt(parsed, node.position?.end.offset ?? 0);
}

/**
 * The prefix of the item at *node*, or null unless its marker opens its line (not an item
 * after a quote marker or another item's marker on the same line).
 */
function linePrefix(
  lines: readonly string[],
  parsed: ParsedLines,
  node: MarkdownNode | undefined,
): ListItemPrefix | null {
  const offset = node?.position?.start.offset;
  if (offset === undefined) return null;
  const index = lineAt(parsed, offset);
  const line = lines[index]!;
  const prefix = listItemPrefix(line);
  const opensLine = parsed.lineStarts[index]! + leadingWhitespace(line).length === offset;
  return prefix && opensLine ? prefix : null;
}

/** The list item whose marker opens line *index*, with its list and that list's parent. */
function listItemOn(
  lines: readonly string[],
  parsed: ParsedLines,
  index: number,
): PlacedListItem | null {
  const offset = parsed.lineStarts[index]! + leadingWhitespace(lines[index]!).length;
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
  return visit(parsed.root, parsed.root);
}

/** Whether *list* is numbered all alike (`1.` `1.` `1.`), a convention edits keep. */
function numberedAlike(lines: readonly string[], parsed: ParsedLines, list: MarkdownNode): boolean {
  if (!list.ordered) return false;
  const first = linePrefix(lines, parsed, list.children?.[0])?.marker;
  return first !== undefined && first === linePrefix(lines, parsed, list.children?.[1])?.marker;
}

/** Whether line *index* lies in a code block, where list markers are only text. */
function insideCode(parsed: ParsedLines, index: number): boolean {
  const visit = (node: MarkdownNode): boolean =>
    (node.children ?? []).some(
      (child) =>
        child.position !== undefined &&
        firstLine(parsed, child) <= index &&
        lastLine(parsed, child) >= index &&
        (child.type === "code" || visit(child)),
    );
  return visit(parsed.root);
}

interface CodeLines {
  /** The line opening the code block. */
  first: number;
  last: number;
  /** The content column of the list item holding the code. */
  containerColumn: number;
}

/** The code blocks inside *item*, whose prefix is *prefix*. */
function codeWithin(
  lines: readonly string[],
  parsed: ParsedLines,
  item: MarkdownNode,
  prefix: ListItemPrefix,
): CodeLines[] {
  const blocks: CodeLines[] = [];
  const visit = (node: MarkdownNode, containerColumn: number) => {
    if (node.type === "code" && node.position) {
      blocks.push({
        first: firstLine(parsed, node),
        last: lastLine(parsed, node),
        containerColumn,
      });
      return;
    }
    for (const child of node.children ?? []) {
      const column =
        child.type === "listItem"
          ? (linePrefix(lines, parsed, child)?.contentColumn ?? containerColumn)
          : containerColumn;
      visit(child, column);
    }
  };
  visit(item, prefix.contentColumn);
  return blocks;
}

/** The leading whitespace of *line* up to *column*, the indentation its list containers own. */
function structuralIndent(line: string, column: number): string {
  const indent = leadingWhitespace(line);
  let length = 0;
  while (length < indent.length && columnAfter(indent.slice(0, length)) < column) length += 1;
  return indent.slice(0, length);
}

/**
 * Give *item* the indent and marker *prefix*, in place. Its later lines keep their place
 * under its text; in code, only the lists' indentation moves.
 */
function rewriteItem(lines: string[], parsed: ParsedLines, item: MarkdownNode, prefix: string) {
  const first = firstLine(parsed, item);
  const line = lines[first]!;
  const current = listItemPrefix(line)!;
  const codeBlocks = codeWithin(lines, parsed, item, current);
  lines[first] = prefix + line.slice(current.prefixLength);
  const columnShift = listItemPrefix(lines[first]!)!.contentColumn - current.contentColumn;
  if (columnShift === 0) return;
  const minimumColumn = columnAfter(leadingWhitespace(prefix)) + 1;
  for (let index = first + 1; index <= lastLine(parsed, item); index += 1) {
    const bodyLine = lines[index]!;
    if (!bodyLine.trim()) continue;
    const code = codeBlocks.find((block) => index > block.first && index <= block.last);
    const indent = code
      ? structuralIndent(bodyLine, code.containerColumn)
      : leadingWhitespace(bodyLine);
    const column = Math.max(minimumColumn, columnAfter(indent) + columnShift);
    lines[index] = " ".repeat(column) + bodyLine.slice(indent.length);
  }
}

/**
 * Number the item on line *index* and the rest of its list after the item before it. A list
 * numbered all alike (`1.` `1.` `1.`) is left alone unless *evenIfAlike*.
 */
function renumberFrom(lines: string[], index: number, evenIfAlike = false) {
  if (!isOrderedMarker(listItemPrefix(lines[index]!)?.marker ?? "")) return;
  const parsed = parseLines(lines);
  const placed = listItemOn(lines, parsed, index);
  if (!placed?.list.ordered) return;
  if (!evenIfAlike && numberedAlike(lines, parsed, placed.list)) return;
  const siblings = placed.list.children ?? [];
  const markers = siblings.map((sibling) => linePrefix(lines, parsed, sibling)?.marker);
  const position = siblings.indexOf(placed.item);
  const previous = position > 0 ? markers[position - 1] : undefined;
  if (position > 0 && previous === undefined) return;
  let number = Number.parseInt(previous ?? markers[0] ?? "", 10) + (previous ? 1 : 0);
  if (Number.isNaN(number)) return;
  for (let sibling = position; sibling < siblings.length; sibling += 1, number += 1) {
    const marker = markers[sibling];
    if (!marker) return;
    const renumbered = `${number}${marker.at(-1)}`;
    if (renumbered === marker) continue;
    const node = siblings[sibling]!;
    const line = lines[firstLine(parsed, node)]!;
    rewriteItem(lines, parsed, node, leadingWhitespace(line) + renumbered);
  }
}

/** Where a moved item lands: its new prefix, and whether that list is numbered all alike. */
interface Destination {
  prefix: string;
  alike: boolean;
}

/** The marker after *marker* in a list, kept as it is in a list numbered all alike. */
function nextMarker(marker: string, alike: boolean): string {
  return alike ? marker : followingMarker(marker);
}

/**
 * Where the item nests under the item before it in its list: indented to that item's
 * content column, or continuing its child list. Null for a list's first item.
 */
function nestedDestination(
  lines: readonly string[],
  parsed: ParsedLines,
  placed: PlacedListItem,
  item: ListItemPrefix,
): Destination | null {
  const siblings = placed.list.children ?? [];
  const index = siblings.indexOf(placed.item);
  if (index < 1) return null;
  const previous = siblings[index - 1]!;
  const childList = previous.children?.at(-1);
  if (childList?.type === "list") {
    const child = linePrefix(lines, parsed, childList.children?.at(-1));
    const alike = numberedAlike(lines, parsed, childList);
    return child && { prefix: " ".repeat(child.column) + nextMarker(child.marker, alike), alike };
  }
  const sibling = linePrefix(lines, parsed, previous);
  if (!sibling) return null;
  const marker = isOrderedMarker(item.marker) ? `1${item.marker.at(-1)}` : item.marker;
  return { prefix: " ".repeat(sibling.contentColumn) + marker, alike: false };
}

/**
 * Where the nested item lands at its parent's level, continuing the parent's list. Null
 * for an item that isn't nested in another.
 */
function parentLevelDestination(
  lines: readonly string[],
  parsed: ParsedLines,
  placed: PlacedListItem,
): Destination | null {
  if (placed.listParent.type !== "listItem") return null;
  const parent = linePrefix(lines, parsed, placed.listParent);
  if (!parent) return null;
  const parentList = listItemOn(lines, parsed, firstLine(parsed, placed.listParent))?.list;
  const alike = parentList !== undefined && numberedAlike(lines, parsed, parentList);
  return { prefix: " ".repeat(parent.column) + nextMarker(parent.marker, alike), alike };
}

/**
 * Nest the item on line *index*, or move it out when *outdent*, with its nested lines and
 * its siblings selected through *lastSelected*, each following the one before. Renumbers
 * the lists they left and joined. Returns the last line moved, or null if none can move.
 */
function moveItems(
  lines: string[],
  parsed: ParsedLines,
  index: number,
  lastSelected: number,
  outdent: boolean,
): number | null {
  const item = listItemPrefix(lines[index]!);
  if (!item) return null;
  const placed = listItemOn(lines, parsed, index);
  if (!placed) return null;
  const destination = outdent
    ? parentLevelDestination(lines, parsed, placed)
    : nestedDestination(lines, parsed, placed, item);
  if (destination === null) return null;
  const siblings = placed.list.children ?? [];
  let end = siblings.indexOf(placed.item) + 1;
  while (
    end < siblings.length &&
    firstLine(parsed, siblings[end]!) <= lastSelected &&
    linePrefix(lines, parsed, siblings[end])
  ) {
    end += 1;
  }
  const moving = siblings.slice(siblings.indexOf(placed.item), end);
  const next = siblings[end];
  const nextPrefix = linePrefix(lines, parsed, next);
  const indent = leadingWhitespace(destination.prefix);
  let marker = destination.prefix.slice(indent.length);
  for (const sibling of moving) {
    rewriteItem(lines, parsed, sibling, indent + marker);
    marker = nextMarker(marker, destination.alike);
  }
  // Outdenting leaves the later items under the moved one, as a new list: indented at least
  // to its text, and numbered from 1, since a later number can't interrupt that text.
  const restartsNext = outdent && next && nextPrefix && isOrderedMarker(nextPrefix.marker);
  if (outdent && next) {
    const movedText = listItemPrefix(lines[firstLine(parsed, moving.at(-1)!)]!)!.contentColumn;
    for (const left of siblings.slice(end)) {
      const prefix = linePrefix(lines, parsed, left);
      if (!prefix) break;
      const leftMarker = left === next && restartsNext ? `1${prefix.marker.at(-1)}` : prefix.marker;
      if (prefix.column >= movedText && leftMarker === prefix.marker) continue;
      const line = lines[firstLine(parsed, left)]!;
      const leftIndent =
        prefix.column >= movedText ? leadingWhitespace(line) : " ".repeat(movedText);
      rewriteItem(lines, parsed, left, leftIndent + leftMarker);
    }
  }
  renumberFrom(lines, index);
  if (next) renumberFrom(lines, firstLine(parsed, next), Boolean(restartsNext));
  return lastLine(parsed, moving.at(-1)!);
}

interface LinePosition {
  line: number;
  column: number;
}

function linePosition(value: string, offset: number): LinePosition {
  const lineStart = value.lastIndexOf("\n", offset - 1) + 1;
  return { line: value.slice(0, lineStart).split("\n").length - 1, column: offset - lineStart };
}

/** Where *position* on a rewritten line lands: a caret inside an item's prefix moves to its text. */
function movedOffset(before: readonly string[], after: readonly string[], position: LinePosition) {
  const offset = after.slice(0, position.line).reduce((sum, line) => sum + line.length + 1, 0);
  const old = before[position.line]!;
  const line = after[position.line]!;
  if (old === line) return offset + position.column;
  const prefix = listItemPrefix(old);
  if (prefix && position.column < prefix.contentOffset) {
    return offset + listItemPrefix(line)!.contentOffset;
  }
  return offset + Math.min(line.length, Math.max(0, position.column + line.length - old.length));
}

/** The smallest replacement turning *before* into *after*, so the edit is one undo step. */
function replacement(
  before: string,
  after: string,
  selectionStart: number,
  selectionEnd: number,
): ComposerListEdit {
  const limit = Math.min(before.length, after.length);
  let start = 0;
  while (start < limit && before[start] === after[start]) start += 1;
  let common = 0;
  while (
    common < limit - start &&
    before[before.length - 1 - common] === after[after.length - 1 - common]
  ) {
    common += 1;
  }
  return {
    start,
    end: before.length - common,
    text: after.slice(start, after.length - common),
    selectionStart,
    selectionEnd,
  };
}

/**
 * The edit Tab (Shift+Tab when *outdent*) makes on the selected list items, moving their
 * nested lines too. Null when no item can move, so the key keeps its usual meaning.
 */
export function composerListIndentEdit(
  value: string,
  selectionStart: number,
  selectionEnd: number,
  outdent: boolean,
): ComposerListEdit | null {
  const before = value.split("\n");
  const start = linePosition(value, selectionStart);
  const end = linePosition(value, selectionEnd);
  // A selection ending at the start of a line doesn't take that line.
  const endsBeforeLine = end.line > start.line && end.column === 0;
  const lastSelected = endsBeforeLine ? end.line - 1 : end.line;
  const lines = [...before];
  let moved = false;
  let movedThrough = -1;
  // Parsed once, and again only after a move changes the lines.
  let parsed: ParsedLines | null = null;
  for (let index = start.line; index <= lastSelected; index += 1) {
    // A selected child already moved with its parent.
    if (index <= movedThrough || !listItemPrefix(lines[index]!)) continue;
    parsed ??= parseLines(lines);
    const last = moveItems(lines, parsed, index, lastSelected, outdent);
    if (last === null) continue;
    parsed = null;
    moved = true;
    movedThrough = last;
  }
  if (!moved) return null;
  const after = lines.join("\n");
  const endOffset = endsBeforeLine
    ? lines.slice(0, end.line).join("\n").length + 1
    : movedOffset(before, lines, end);
  return replacement(value, after, movedOffset(before, lines, start), endOffset);
}

/**
 * The edit a newline makes in a list item: continue the list, or on an empty item move a
 * nested item out a level and end a top-level list. Null outside a list item.
 */
export function composerListNewlineEdit(
  value: string,
  selectionStart: number,
  selectionEnd: number,
): ComposerListEdit | null {
  const lineStart = value.lastIndexOf("\n", selectionStart - 1) + 1;
  const lineEndIndex = value.indexOf("\n", selectionEnd);
  const lineEnd = lineEndIndex < 0 ? value.length : lineEndIndex;
  const match = value.slice(lineStart, selectionStart).match(LIST_ITEM_BEFORE_CARET);
  if (!match) return null;
  const lineIndex = linePosition(value, selectionStart).line;
  const draftLines = value.split("\n");
  const parsed = parseLines(draftLines);
  if (insideCode(parsed, lineIndex)) return null;
  const [, indent, marker, spacing, content] = match;
  const suffix = value.slice(selectionEnd, lineEnd);
  if (selectionStart === selectionEnd && !content!.trim() && !suffix.trim()) {
    return (
      composerListIndentEdit(value, selectionStart, selectionEnd, true) ?? {
        start: lineStart,
        end: lineEnd,
        text: "",
        selectionStart: lineStart,
        selectionEnd: lineStart,
      }
    );
  }
  const placed = listItemOn(draftLines, parsed, lineIndex);
  const alike = placed !== null && numberedAlike(draftLines, parsed, placed.list);
  // Keep the typed bullet so the draft stays valid Markdown.
  const inserted = `\n${indent}${nextMarker(marker!, alike)}${spacing}`;
  const caret = selectionStart + inserted.length;
  const continued = value.slice(0, selectionStart) + inserted + value.slice(selectionEnd);
  if (!isOrderedMarker(marker!)) {
    return {
      start: selectionStart,
      end: selectionEnd,
      text: inserted,
      selectionStart: caret,
      selectionEnd: caret,
    };
  }
  const lines = continued.split("\n");
  renumberFrom(lines, linePosition(continued, caret).line, false);
  return replacement(value, lines.join("\n"), caret, caret);
}

/**
 * The edit Space makes after a marker typed at a line's start, starting an item, or typed as
 * an empty item's only text, swapping that item's marker in place. Null anywhere else.
 */
export function composerListStartEdit(
  value: string,
  selectionStart: number,
  selectionEnd: number,
): ComposerListEdit | null {
  if (selectionStart !== selectionEnd) return null;
  const lineStart = value.lastIndexOf("\n", selectionStart - 1) + 1;
  const prefix = value.slice(lineStart, selectionStart);
  const typed = prefix.match(TYPED_MARKER);
  const swapped = typed ? null : prefix.match(TYPED_MARKER_IN_EMPTY_ITEM);
  if (swapped) {
    const lineEndIndex = value.indexOf("\n", selectionStart);
    const rest = value.slice(selectionStart, lineEndIndex < 0 ? value.length : lineEndIndex);
    if (rest.trim()) return null;
  }
  const match = typed ?? swapped;
  if (!match) return null;
  if (insideCode(parseLines(value.split("\n")), linePosition(value, selectionStart).line)) {
    return null;
  }
  const [, indent, marker] = match;
  const text = `${typed ? indent || "  " : indent}${marker} `;
  const caret = lineStart + text.length;
  return {
    start: lineStart,
    end: selectionStart,
    text,
    selectionStart: caret,
    selectionEnd: caret,
  };
}
