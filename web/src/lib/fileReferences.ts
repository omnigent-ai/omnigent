// Parses the file and folder references agents write in markdown links and
// inline code into candidate paths; the chat's file opener checks they exist.

// ── Positions ────────────────────────────────────────────────────────────────

/** A cited path with the line position split off. */
export interface FileCitation {
  path: string;
  line: number | null;
  column?: number;
  /** Last line of a cited range; only set when it follows `line`. */
  endLine?: number;
  hasPosition: boolean;
}

// `:12`, `:12:5`, `:12-18` (hyphen or en dash), or `:580,1116` (first line kept).
const COLON_POSITION_SUFFIX = /:(\d+)(?::(\d+)|[-–](\d+)|(?:,\d+)+)?$/;
// `#L12`, `#L12C5`, `#L12-L18`, `#L12-18`; a range's end column is discarded.
const HASH_POSITION_SUFFIX = /#L(\d+)(?:C(\d+))?(?:-L?(\d+)(?:C\d+)?)?$/i;

/** Splits a trailing line position off `text`, keeping the path as written. */
export function splitFileCitation(text: string): FileCitation {
  const match = text.match(COLON_POSITION_SUFFIX) ?? text.match(HASH_POSITION_SUFFIX);
  if (!match || match.index === undefined) return { path: text, line: null, hasPosition: false };
  const rawLine = Number(match[1]);
  const line = Number.isSafeInteger(rawLine) && rawLine > 0 ? rawLine : null;
  const column = Number(match[2]);
  const endLine = Number(match[3]);
  return {
    path: text.slice(0, match.index),
    line,
    ...(Number.isSafeInteger(column) && column > 0 ? { column } : {}),
    ...(line !== null && Number.isSafeInteger(endLine) && endLine > line ? { endLine } : {}),
    hasPosition: true,
  };
}

/** File name plus cited position, or null when the text has no directory. */
export function shortFileCitationLabel(text: string): string | null {
  const { path } = splitFileCitation(text);
  const trimmed = path.replace(/\/+$/, "");
  const slash = trimmed.lastIndexOf("/");
  if (slash < 0 || slash === trimmed.length - 1) return null;
  return text.slice(slash + 1);
}

// A position written after the reference: `` `a.py` (lines 104–106) ``, `(line 7)`.
const TRAILING_LINE_NOTE = /^\s*\((?:lines?|L)\s*(\d+)(?:\s*[-–]\s*L?(\d+))?\)/i;

/** The line position a parenthesized note right after a reference cites, if any. */
export function trailingLineNote(text: string): { line: number; endLine?: number } | null {
  const match = text.match(TRAILING_LINE_NOTE);
  if (!match) return null;
  const line = Number(match[1]);
  const endLine = Number(match[2]);
  if (!Number.isSafeInteger(line) || line <= 0) return null;
  return { line, ...(Number.isSafeInteger(endLine) && endLine > line ? { endLine } : {}) };
}

// ── References ───────────────────────────────────────────────────────────────

/** Where the reference text came from; it decides how much shape evidence is needed. */
export type FileReferenceSource = "link" | "code";

/** A parsed file or folder reference, before anything checks that it exists. */
export interface FileReference {
  citation: FileCitation;
  /** Written with a trailing slash, so it can only name a folder. */
  folderHint: boolean;
  /**
   * Paths to try, in order, with the position and trailing slash removed.
   * Still as the agent wrote them (relative, `~/`, `../` or absolute).
   */
  candidates: string[];
}

// Characters that mark a template or placeholder rather than a real path; a
// `$` only before a variable name (`$HOME`, `${id}`), so `routes/$slug.tsx` stays a file.
const PLACEHOLDER = /[<>{}*?|`\n\r\t]|\$[A-Z_{(]|…|\.\.\.$/;
const URL_SCHEME = /^[a-zA-Z][a-zA-Z0-9+.-]*:\/\//;
const WINDOWS_PATH = /^[A-Za-z]:[\\/]|^\\\\/;
// A shell command that names a path (`python scripts/x.py`, `cat src/a.ts`), not a path.
const COMMAND_PREFIX =
  /^(?:git|python3?|node|np[mx]|pnpm|yarn|uv|pip|cat|less|head|tail|rg|grep|sed|awk|cd|ls|mv|cp|rm|mkdir|touch|chmod|bash|sh|zsh|source|vim?|nano|code|open|make|cargo|go|just|pytest|docker|kubectl|curl|claude|codex)\s/;

/** `a/` and `b/` are the old/new sides of a unified diff, not real folders. */
function withoutDiffPrefix(path: string): string | null {
  return /^[ab]\/[^/]/.test(path) ? path.slice(2) : null;
}

/** Drops leading `./` segments, which name the working folder itself. */
function withoutDotSlash(path: string): string {
  let result = path;
  while (result.startsWith("./")) result = result.slice(2);
  return result;
}

/** Inline code as a path: surrounding whitespace and one pair of quotes removed. */
export function inlineCodePathText(raw: string): string {
  return raw.trim().replace(/^(["'])(.*)\1$/, "$2");
}

/**
 * Parses `text` as one file or folder reference, or returns null when its
 * shape can't name a local path. A link target is an explicit claim; inline
 * code must not look like a command, template or URL.
 */
export function parseFileReference(raw: string, source: FileReferenceSource): FileReference | null {
  const text = source === "link" ? raw : inlineCodePathText(raw);
  if (!text || text.length > 1024) return null;
  if (URL_SCHEME.test(text) || WINDOWS_PATH.test(text) || text.includes("\\")) return null;
  if (source !== "link" && PLACEHOLDER.test(text)) return null;

  const citation = splitFileCitation(text);
  // A `#` or `?` left after the position is a URL fragment or query, not a file.
  if (/[?#]/.test(citation.path)) return null;
  const folderHint = citation.path.length > 1 && citation.path.endsWith("/");
  const path = citation.path.replace(/(.)\/+$/, "$1");
  // A link to `~` names the home folder; in inline code it is just a tilde.
  if (!path || path === "/" || path === "." || path === "..") return null;
  if (path === "~" && source !== "link") return null;
  // A segment that starts or ends with whitespace is prose or a command line
  // (`see docs`, `a / b`), never a real directory name.
  const segments = path.split("/");
  if (segments.some((segment) => segment !== segment.trim())) return null;
  if (source !== "link" && /(^|\s)(?:-{1,2}\w|--(?=\s|$))/.test(path)) return null; // command flags
  if (source !== "link" && COMMAND_PREFIX.test(path)) return null;

  const candidates: string[] = [];
  const add = (candidate: string | null) => {
    if (candidate && !candidates.includes(candidate)) candidates.push(candidate);
  };
  const plain = withoutDotSlash(path);
  add(plain);
  add(withoutDiffPrefix(plain));
  return { citation, folderHint, candidates };
}
