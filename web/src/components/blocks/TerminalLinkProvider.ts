// Clickable http(s) URLs and workspace file paths in terminal output. The URL
// provider is ported from @xterm/addon-web-links, copyright (c) 2017-2019 The
// xterm.js authors, MIT license (see NOTICE), and extended to follow a URL across
// the hard rows a program leaves at the pane width.

import type { IBufferLine, IBufferRange, ILink, ILinkProvider, Terminal } from "@xterm/xterm";
import { outputFilePathsInLine } from "@/shell/fileCommands/outputFilePath";

// Everything from http:// or https:// up to the first whitespace or quote,
// excluding RFC 3986/1738 unsafe characters, and ending before trailing
// punctuation or the brackets that usually enclose a URL in prose.
const URL_PATTERN = /(https?|HTTPS?):[/]{2}[^\s"'!*(){}|\\^<>`]*[^\s"':,.!?{}|\\^~[\]`()<>]/;

// Rows joined above and below the hovered row are each capped at this many characters.
const MAX_JOINED_LENGTH = 2048;

export type TerminalLinkActivate = (event: MouseEvent, uri: string) => void;

export class TerminalLinkProvider implements ILinkProvider {
  private readonly term: Terminal;
  private readonly activate: TerminalLinkActivate;

  constructor(term: Terminal, activate: TerminalLinkActivate) {
    this.term = term;
    this.activate = activate;
  }

  provideLinks(bufferLineNumber: number, callback: (links: ILink[] | undefined) => void): void {
    callback(computeLinks(this.term, bufferLineNumber - 1, this.activate));
  }
}

function computeLinks(term: Terminal, lineIndex: number, activate: TerminalLinkActivate): ILink[] {
  const [lines, startLineIndex] = logicalLine(term, lineIndex);
  const text = lines.join("");
  const pattern = new RegExp(URL_PATTERN.source, "g");
  const links: ILink[] = [];
  let match: RegExpExecArray | null;
  while ((match = pattern.exec(text))) {
    const uri = match[0];
    if (!isUrl(uri)) continue;
    const range = textRange(term, startLineIndex, match.index, uri.length);
    if (range) links.push({ range, text: uri, activate });
  }
  return links;
}

/** A workspace file a terminal link names, and the line it cites. */
export interface TerminalWorkspaceFileTarget {
  path: string;
  line: number | null;
  endLine?: number;
}

/** How the terminal checks and opens the file paths its output prints. */
export interface TerminalFilePathLinks {
  /** The existing workspace file a printed citation names, or null to leave it plain text. */
  resolve: (citation: string) => Promise<TerminalWorkspaceFileTarget | null>;
  open: (target: TerminalWorkspaceFileTarget) => void;
}

/**
 * Clickable workspace file paths in terminal output, such as `src/app.ts:12:5` from a
 * compiler or `"/ws/app.py", line 3` from a traceback. A path becomes a link only once
 * {@link TerminalFilePathLinks.resolve} confirms the file, so prose and missing files
 * stay plain. xterm asks only for the hovered row, so nothing is checked until then.
 */
export class TerminalFilePathLinkProvider implements ILinkProvider {
  private readonly term: Terminal;
  private readonly links: TerminalFilePathLinks;

  constructor(term: Terminal, links: TerminalFilePathLinks) {
    this.term = term;
    this.links = links;
  }

  provideLinks(bufferLineNumber: number, callback: (links: ILink[] | undefined) => void): void {
    void computeFilePathLinks(this.term, bufferLineNumber - 1, this.links).then(
      (links) => callback(links.length ? links : undefined),
      () => callback(undefined),
    );
  }
}

async function computeFilePathLinks(
  term: Terminal,
  lineIndex: number,
  filePathLinks: TerminalFilePathLinks,
): Promise<ILink[]> {
  const [lines, startLineIndex] = softWrappedLine(term, lineIndex);
  const candidates = outputFilePathsInLine(lines.join("")).flatMap((match) => {
    const range = textRange(term, startLineIndex, match.start, match.end - match.start);
    return range ? [{ range, citation: match.citation }] : [];
  });
  const targets = await Promise.all(
    candidates.map(({ citation }) => filePathLinks.resolve(citation).catch(() => null)),
  );
  return candidates.flatMap(({ range, citation }, index) => {
    const target = targets[index];
    if (!target) return [];
    const activate = (event: MouseEvent) => {
      event.preventDefault();
      filePathLinks.open(target);
    };
    return [{ range, text: citation, activate }];
  });
}

/**
 * The 1-based, end-inclusive buffer range of ``length`` characters at ``offset`` into the
 * logical line starting at ``startLineIndex``, or null when it leaves the buffer.
 */
function textRange(
  term: Terminal,
  startLineIndex: number,
  offset: number,
  length: number,
): IBufferRange | null {
  const [startY, startX] = bufferPosition(term, startLineIndex, 0, offset);
  if (startY === -1 || startX === -1) return null;
  const [endY, endX] = bufferPosition(term, startY, startX, length);
  if (endY === -1 || endX === -1) return null;
  // Only endX keeps its 0-based exclusive value.
  return { start: { x: startX + 1, y: startY + 1 }, end: { x: endX, y: endY + 1 } };
}

/**
 * Rows forming the logical line around ``lineIndex`` and the index of its first row.
 * Expansion stops at whitespace, which ends any URL (a row that trims to nothing
 * counts, so erased wrapped rows never send the scan across the whole scrollback),
 * or at the length cap. Rows are right-trimmed so a URL wrapped early before a wide
 * char still matches; see bufferPosition.
 */
function logicalLine(term: Terminal, lineIndex: number): [string[], number] {
  const buffer = term.buffer.active;
  const current = buffer.getLine(lineIndex);
  if (!current) return [[], lineIndex];
  const currentText = current.translateToString(true);
  const lines = [currentText];
  let topIndex = lineIndex;
  let length = 0;
  if (currentText[0] !== " ") {
    while (length < MAX_JOINED_LENGTH && continuesRowAbove(term, topIndex)) {
      const text = buffer.getLine(topIndex - 1)?.translateToString(true);
      if (!text) break;
      topIndex--;
      length += text.length;
      lines.unshift(text);
      if (text.includes(" ")) break;
    }
  }
  let bottomIndex = lineIndex;
  length = 0;
  while (length < MAX_JOINED_LENGTH && continuesRowAbove(term, bottomIndex + 1)) {
    const text = buffer.getLine(bottomIndex + 1)?.translateToString(true);
    if (!text) break;
    bottomIndex++;
    length += text.length;
    lines.push(text);
    if (text.includes(" ")) break;
  }
  return [lines, topIndex];
}

/**
 * Rows the terminal soft-wrapped into the line around ``lineIndex`` and the index of
 * its first row. Unlike {@link logicalLine}, spaces don't end it, since file names may
 * hold them; a blank row or the length cap does.
 */
function softWrappedLine(term: Terminal, lineIndex: number): [string[], number] {
  const buffer = term.buffer.active;
  if (!buffer.getLine(lineIndex)) return [[], lineIndex];
  const hasText = (index: number) => !!buffer.getLine(index)?.translateToString(true);
  let topIndex = lineIndex;
  for (let length = 0; length < MAX_JOINED_LENGTH; length += term.cols) {
    if (!buffer.getLine(topIndex)?.isWrapped || !hasText(topIndex - 1)) break;
    topIndex--;
  }
  let bottomIndex = lineIndex;
  for (let length = 0; length < MAX_JOINED_LENGTH; length += term.cols) {
    if (!buffer.getLine(bottomIndex + 1)?.isWrapped || !hasText(bottomIndex + 1)) break;
    bottomIndex++;
  }
  const lines: string[] = [];
  for (let index = topIndex; index <= bottomIndex; index++) {
    lines.push(buffer.getLine(index)?.translateToString(true) ?? "");
  }
  return [lines, topIndex];
}

/** Whether the row at ``rowIndex`` continues the logical line of the row above it. */
function continuesRowAbove(term: Terminal, rowIndex: number): boolean {
  const buffer = term.buffer.active;
  const row = buffer.getLine(rowIndex);
  const above = buffer.getLine(rowIndex - 1);
  if (!row || !above) return false;
  return row.isWrapped || continuesFullRowToken(above, row, term.cols);
}

/**
 * Whether ``row`` holds the tail of a token a width-aware program split at the pane
 * edge: ``above`` is one unbroken token filling every column and ``row`` starts with a
 * non-blank. A row holding prose keeps its hard break, so a URL that merely ends at the
 * edge is never glued to the next word; only a lone token exactly as wide as the pane
 * stays ambiguous.
 */
function continuesFullRowToken(above: IBufferLine, row: IBufferLine, cols: number): boolean {
  return (
    /^\S+$/.test(above.translateToString(false, 0, cols)) && /^\S/.test(row.translateToString(true))
  );
}

/**
 * Map an offset into the joined text back to a 0-based buffer position, walking cells
 * from ``column`` of line ``lineIndex``; ``[-1, -1]`` when the walk leaves the buffer.
 */
function bufferPosition(
  term: Terminal,
  lineIndex: number,
  column: number,
  offset: number,
): [number, number] {
  const buffer = term.buffer.active;
  const cell = buffer.getNullCell();
  let line = lineIndex;
  let start = column;
  let remaining = offset;
  while (remaining) {
    const row = buffer.getLine(line);
    if (!row) return [-1, -1];
    for (let i = start; i < row.length; ++i) {
      row.getCell(i, cell);
      const chars = cell.getChars();
      if (cell.getWidth()) {
        remaining -= chars.length || 1;
        // A wide character that did not fit in the last cell wrapped early,
        // leaving an empty cell that the trimmed row text skipped.
        if (i === row.length - 1 && chars === "") {
          const next = buffer.getLine(line + 1);
          if (next?.isWrapped) {
            next.getCell(0, cell);
            if (cell.getWidth() === 2) remaining += 1;
          }
        }
      }
      if (remaining < 0) return [line, i];
    }
    line++;
    start = 0;
  }
  return [line, start];
}

/** Whether the matched text parses as a URL whose origin is spelled as written. */
function isUrl(text: string): boolean {
  try {
    const url = new URL(text);
    const credentials = url.username
      ? `${url.username}${url.password ? `:${url.password}` : ""}@`
      : "";
    const origin = `${url.protocol}//${credentials}${url.host}`;
    return text.toLowerCase().startsWith(origin.toLowerCase());
  } catch {
    return false;
  }
}
