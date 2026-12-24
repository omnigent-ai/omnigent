import { splitWorkspaceFileCitation } from "@/components/ai-elements/streamdown-security";
import { looksLikeWorkspaceFilePath } from "@/hooks/useWorkspaceChangedFiles";

/** A path under the pointer in plain output; links and inline code carry their own paths. */
export function outputFilePathAtOffset(text: string, offset: number): string | null {
  if (offset < 0 || offset > text.length) return null;

  // Limit quoted-value matching to the pointer's line, keeping offsets relative to the full text.
  const lineStart = text.lastIndexOf("\n", Math.max(0, offset - 1)) + 1;
  const lineEnd = text.indexOf("\n", offset);
  const line = text.slice(lineStart, lineEnd === -1 ? text.length : lineEnd);

  // Try quoted values first so spaces and embedded colons stay intact.
  for (const match of line.matchAll(/`[^`\n]+`|"[^"\n]+"|'[^'\n]+'/g)) {
    const start = lineStart + match.index;
    if (offset > start && offset < start + match[0].length) {
      const quoted = match[0].slice(1, -1);
      if (isOutputFilePath(quoted)) return quoted;
    }
  }

  // Expand around the pointer to find an unquoted token, then trim trailing sentence punctuation.
  const boundary = /[\s`"'<>()[\]{},;]/;
  let start = offset;
  let end = offset;
  while (start > 0 && !boundary.test(text[start - 1])) start--;
  while (end < text.length && !boundary.test(text[end])) end++;
  let candidate = text.slice(start, end).replace(/[.:?!]+$/, "");

  // Separate grep/compiler messages from path:line[:column]:message or line-range citations.
  const diagnostic = candidate.match(/^(.+?:\d+(?::\d+|-\d+)?):(.+)$/);
  if (diagnostic) {
    const prefix = diagnostic[1];
    const positionSuffix = prefix.slice(splitWorkspaceFileCitation(prefix).path.length);
    // The final numeric field of a line/column citation stays part of the target.
    const hasTerminalColumn = /^:\d+$/.test(positionSuffix) && /^\d+$/.test(diagnostic[2]);
    if (!hasTerminalColumn) candidate = prefix;
  }

  // A pointer on the removed diagnostic message should keep the native context menu.
  if (offset > start + candidate.length) return null;

  return isOutputFilePath(candidate) ? candidate : null;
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
