import { splitWorkspaceFileCitation } from "@/components/ai-elements/streamdown-security";
import { looksLikeWorkspaceFilePath } from "@/hooks/useWorkspaceChangedFiles";

// A backtick-, double- or single-quoted value, which may hold spaces and colons.
const QUOTED_VALUE = /`[^`\n]+`|"[^"\n]+"|'[^'\n]+'/g;
// The characters that end an unquoted path token.
const TOKEN_BOUNDARY_CHARS = "\\s`\"'<>()[\\]{},;";
const TOKEN_BOUNDARY = new RegExp(`[${TOKEN_BOUNDARY_CHARS}]`);
const UNQUOTED_TOKEN = new RegExp(`[^${TOKEN_BOUNDARY_CHARS}]+`, "g");

/**
 * The quoted values in ``line`` that ``accept`` takes, with the offset of each opening quote.
 * A rejected opening quote, such as a contraction's apostrophe, doesn't pair with the next one.
 */
function* acceptedQuotedValues(
  line: string,
  accept: (value: string) => boolean,
): Generator<{ index: number; value: string }> {
  const pattern = new RegExp(QUOTED_VALUE);
  let match: RegExpExecArray | null;
  while ((match = pattern.exec(line))) {
    const value = match[0].slice(1, -1);
    if (accept(value)) yield { index: match.index, value };
    else pattern.lastIndex = match.index + 1;
  }
}

/** A path under the pointer in plain output; links and inline code carry their own paths. */
export function outputFilePathAtOffset(text: string, offset: number): string | null {
  if (offset < 0 || offset > text.length) return null;

  // Limit quoted-value matching to the pointer's line, keeping offsets relative to the full text.
  const lineStart = text.lastIndexOf("\n", Math.max(0, offset - 1)) + 1;
  const lineEnd = text.indexOf("\n", offset);
  const line = text.slice(lineStart, lineEnd === -1 ? text.length : lineEnd);

  // Try quoted values first so spaces and embedded colons stay intact.
  for (const { index, value } of acceptedQuotedValues(line, isOutputFilePath)) {
    const start = lineStart + index;
    if (offset > start && offset < start + value.length + 2) return value;
  }

  // Expand around the pointer to find an unquoted token, then trim trailing sentence punctuation.
  let start = offset;
  let end = offset;
  while (start > 0 && !TOKEN_BOUNDARY.test(text[start - 1])) start--;
  while (end < text.length && !TOKEN_BOUNDARY.test(text[end])) end++;
  const candidate = citationInToken(text.slice(start, end));

  // A pointer on the removed diagnostic message should keep the native context menu.
  if (offset > start + candidate.length) return null;

  return isOutputFilePath(candidate) ? candidate : null;
}

/** A token's leading path citation, without sentence punctuation or a grep/compiler message. */
function citationInToken(token: string): string {
  const candidate = token.replace(/[.:?!]+$/, "");
  // Separate grep/compiler messages from path:line[:column]:message or line-range citations.
  const diagnostic = candidate.match(/^(.+?:\d+(?::\d+|-\d+)?):(.+)$/);
  if (!diagnostic) return candidate;
  const prefix = diagnostic[1];
  const positionSuffix = prefix.slice(splitWorkspaceFileCitation(prefix).path.length);
  // The final numeric field of a line/column citation stays part of the target.
  const hasTerminalColumn = /^:\d+$/.test(positionSuffix) && /^\d+$/.test(diagnostic[2]);
  return hasTerminalColumn ? candidate : prefix;
}

/** A file path cited in one line of output: its `[start, end)` offsets and its citation text. */
export interface OutputFilePathMatch {
  start: number;
  end: number;
  /** The path with any cited position, e.g. `src/app.ts:12:5`. */
  citation: string;
}

// The line a Python traceback names after a quoted path: `File "/ws/app.py", line 12`.
const TRACEBACK_LINE = /^, line (\d+)/;
// git diff's file headers, whose paths carry an `a/` or `b/` side prefix that isn't on disk.
const DIFF_HEADER = /^(?:diff --git |--- |\+\+\+ )/;

/** How many leading characters of a diff header's path are git's `a/` or `b/` side prefix. */
function diffSidePrefixLength(inDiffHeader: boolean, path: string): number {
  return inDiffHeader && /^[ab]\/./.test(path) ? 2 : 0;
}

/**
 * Every file path cited in one line of plain output, such as a terminal row, in order.
 * Quoted paths may contain spaces; a leading `./` is accepted (`./src/app.ts:3`).
 */
export function outputFilePathsInLine(line: string): OutputFilePathMatch[] {
  const matches: OutputFilePathMatch[] = [];
  const quotedSpans: [number, number][] = [];
  const inDiffHeader = DIFF_HEADER.test(line);
  const isCitation = (path: string) =>
    !(inDiffHeader && path === "/dev/null") &&
    isOutputFilePathCitation(path.slice(diffSidePrefixLength(inDiffHeader, path)));
  for (const { index, value } of acceptedQuotedValues(line, isCitation)) {
    const prefixLength = diffSidePrefixLength(inDiffHeader, value);
    const quoted = value.slice(prefixLength);
    const start = index + 1 + prefixLength;
    const end = start + quoted.length;
    const tracebackLine = line.slice(end + 1).match(TRACEBACK_LINE);
    const citation =
      tracebackLine && !splitWorkspaceFileCitation(quoted).hasPosition
        ? `${quoted}:${tracebackLine[1]}`
        : quoted;
    matches.push({ start, end, citation });
    quotedSpans.push([index, end + 1]);
  }
  for (const token of line.matchAll(UNQUOTED_TOKEN)) {
    const start = token.index;
    if (quotedSpans.some(([spanStart, spanEnd]) => start >= spanStart && start < spanEnd)) continue;
    const tokenCitation = citationInToken(token[0]);
    if (isCitation(tokenCitation)) {
      const prefixLength = diffSidePrefixLength(inDiffHeader, tokenCitation);
      const citation = tokenCitation.slice(prefixLength);
      matches.push({ start: start + prefixLength, end: start + tokenCitation.length, citation });
    }
  }
  return matches.sort((left, right) => left.start - right.start);
}

/** {@link isOutputFilePath}, also accepting the `./` prefix tools print before relative paths. */
function isOutputFilePathCitation(text: string): boolean {
  return isOutputFilePath(text.replace(/^(?:\.\/)+/, ""));
}

/**
 * Whether a path with spaces names one file, as `/tmp/Design Notes.md` does, rather than a
 * command line (`/usr/bin/python3 script.py`, `/bin/sh -c ./run.sh`), a message
 * (`/tmp/x.txt: permission denied`) or a list (`/tmp/a.txt and /tmp/b.txt`).
 */
function isSpacedFileName(path: string, segments: string[], fileName: boolean): boolean {
  if (!fileName) return false;
  const words = path.split(/\s+/);
  // A flag or a second path after the first word starts a command's arguments or a list.
  if (words.slice(1).some((word) => /^(?:-|\.{0,2}\/|~\/)/.test(word))) return false;
  // An earlier word that already names a file is followed by prose or another path.
  if (words.slice(0, -1).some((word) => /\.[A-Za-z][\w-]*:?$/.test(word))) return false;
  // A spaced name straight inside a bin directory is a program and its arguments.
  const spaced = segments.findIndex((segment) => /\s/.test(segment));
  return !(spaced > 0 && /^s?bin$/.test(segments[spaced - 1]));
}

/**
 * Recognize path-shaped output without treating text containing a URL as a file. Prose such as
 * `and/or`, `1/2`, `/clear` and `Node.js` isn't a path: a relative path needs a file name, an
 * absolute one a second segment or a file name, and a bare name a cited position or a leading dot.
 */
export function isOutputFilePath(text: string): boolean {
  if (!text || text.includes("://")) return false;
  const { path, hasPosition } = splitWorkspaceFileCitation(text);
  const segments = path.split("/");
  const name = segments[segments.length - 1] ?? "";
  // Dotfiles are lowercase (`.gitignore`, `.env`), which keeps prose like `.NET 8` out.
  const dotfile = /^\.[a-z][\w.-]*$/.test(name);
  const fileName = dotfile || /^[^.].*\.[A-Za-z][\w-]*$/.test(name);
  if (/\s/.test(path) && !isSpacedFileName(path, segments, fileName)) return false;
  if (path.startsWith("/") || path.startsWith("~/")) {
    return segments.filter(Boolean).length >= 2 || fileName;
  }
  if (segments.length >= 2) return fileName && looksLikeWorkspaceFilePath(path);
  return dotfile || (fileName && hasPosition);
}
