// Parses the file and folder references agents write in markdown links, inline
// code and prose into candidate paths; the chat's file opener checks they exist.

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
export type FileReferenceSource = "link" | "code" | "prose";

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
  /** True when the text has a directory part, so it is not just a file name. */
  hasDirectory: boolean;
}

// Characters that mark a template or placeholder rather than a real path; a
// `$` only before a variable name (`$HOME`, `${id}`), so `routes/$slug.tsx` stays a file.
const PLACEHOLDER = /[<>{}*?|`\n\r\t]|\$[A-Z_{(]|…|\.\.\.$/;
const URL_SCHEME = /^[a-zA-Z][a-zA-Z0-9+.-]*:\/\//;
// A host name as the first segment of a scheme-less URL (`github.com`, `localhost`).
const DOMAIN_NAME = /^(?:localhost|[\w-]+(?:\.[\w-]+)*\.[A-Za-z]{2,})$/;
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
 * code must not look like a command, template or URL; prose needs an
 * extension, a position or a trailing slash.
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

  const anchored = /^(?:\/|~\/|\.\.?\/)/.test(path);
  const hasDirectory = segments.filter(Boolean).length > 1 || anchored;
  const fileName = segments[segments.length - 1];
  if (source === "prose") {
    // Slash-words (`client/server`, `and/or`), fractions (`1/2`) and routes
    // (`/merge`, `/v1/users`) never end like a file, so they are never checked.
    if (!folderHint && !citation.hasPosition && !looksLikeFileName(fileName)) return null;
    // A bare word with a dot (`19.x`, `e.g`, `example.com`) needs a known extension.
    if (!hasDirectory && !EXTENSIONLESS_FILE_NAMES.has(fileName) && !hasKnownExtension(fileName)) {
      return null;
    }
    // Settings (`out=dist/a.js`), quoted keys, `@scope` and email names, `host:port/…`,
    // `github.com/…` and root routes (`/favicon.ico`) name no file here.
    if (/[="@]/.test(path) || path.slice(0, path.lastIndexOf("/") + 1).includes(":")) return null;
    if (segments.length > 1 && DOMAIN_NAME.test(segments[0])) return null;
    if (path.startsWith("/") && segments.filter(Boolean).length < 2) return null;
  }

  const candidates: string[] = [];
  const add = (candidate: string | null) => {
    if (candidate && !candidates.includes(candidate)) candidates.push(candidate);
  };
  const plain = withoutDotSlash(path);
  add(plain);
  add(withoutDiffPrefix(plain));
  return { citation, folderHint, candidates, hasDirectory };
}

/**
 * The file name a bare reference (`cli_auth.py:753`) names, worth finding
 * anywhere in the workspace, or null for a path or a word like `process.env`.
 */
export function bareFileName(reference: FileReference): string | null {
  const [name] = reference.candidates;
  if (!name || reference.hasDirectory || reference.folderHint) return null;
  const fileLike =
    reference.citation.hasPosition || hasKnownExtension(name) || EXTENSIONLESS_FILE_NAMES.has(name);
  return fileLike ? name : null;
}

// A file name: something before a dot, then an extension with a letter in it,
// so `v1.2` and `3.14` are not names but `app.tsx` and `Dockerfile.dev` are.
const FILE_NAME_WITH_EXTENSION = /^[^/\s][^/]*\.[A-Za-z0-9_-]*[A-Za-z][A-Za-z0-9_-]*$/;
const EXTENSIONLESS_FILE_NAMES = new Set([
  "Makefile",
  "Dockerfile",
  "Containerfile",
  "Justfile",
  "justfile",
  "Procfile",
  "Gemfile",
  "Rakefile",
  "Brewfile",
  "Vagrantfile",
  "LICENSE",
  "NOTICE",
  "README",
  "CHANGELOG",
  "CODEOWNERS",
  "OWNERS",
  "BUILD",
  "WORKSPACE",
]);

function looksLikeFileName(name: string): boolean {
  return FILE_NAME_WITH_EXTENSION.test(name) || EXTENSIONLESS_FILE_NAMES.has(name);
}

function hasKnownExtension(name: string): boolean {
  const extension = name.match(/\.([A-Za-z0-9]+)$/)?.[1]?.toLowerCase();
  return !!extension && KNOWN_FILE_EXTENSIONS.has(extension);
}

// Extensions common enough in agent replies that a bare `name.ext` is a file.
const KNOWN_FILE_EXTENSIONS = new Set(
  (
    "ts tsx js jsx mjs cjs py pyi rs go java kt kts scala swift m mm c cc cpp h hpp cs rb php " +
    "sh bash zsh fish ps1 sql proto graphql gql css scss less html vue svelte astro " +
    "md mdx rst txt json jsonc json5 yaml yml toml ini cfg conf lock xml csv tsv " +
    "ipynb png jpg jpeg gif svg webp pdf mp4 webm mov log patch diff bzl bazel jsonnet tf hcl"
  ).split(" "),
);

// ── Prose ────────────────────────────────────────────────────────────────────

/** Where a file reference sits in a run of prose text. */
export interface ProseFileReference {
  start: number;
  end: number;
}

// Wrapping punctuation that is never part of a path at its edges.
const LEADING_WRAPPERS = /^[("'[“‘<]+/;
const TRAILING_PUNCTUATION = /[.,;:!?"'”’>\]]+$/;

/** A whitespace-separated word without the punctuation wrapped around it. */
function trimToken(token: string): { offset: number; text: string } {
  const lead = token.match(LEADING_WRAPPERS)?.[0].length ?? 0;
  let text = token.slice(lead);
  for (;;) {
    const before = text;
    // `notes.md:12.` keeps its position; a bare trailing colon is punctuation.
    text = text.replace(TRAILING_PUNCTUATION, "");
    // A closing paren belongs to the path only when the path opened one.
    if (text.endsWith(")") && countOf(text, "(") < countOf(text, ")")) text = text.slice(0, -1);
    if (text === before) break;
  }
  return { offset: lead, text };
}

function countOf(text: string, char: string): number {
  let count = 0;
  for (const c of text) if (c === char) count += 1;
  return count;
}

/** `Makefile:12`: an extensionless file name with a position, which has no `/` or `.`. */
function isPositionedFileName(token: string): boolean {
  const citation = splitFileCitation(token);
  return citation.hasPosition && EXTENSIONLESS_FILE_NAMES.has(citation.path);
}

/**
 * Finds file and folder references in a run of plain prose text, one word each.
 * shortcut: a prose path with spaces stays text; offer spaced extents if agents write them bare.
 */
export function findProseFileReferences(text: string): ProseFileReference[] {
  const found: ProseFileReference[] = [];
  for (const match of text.matchAll(/\S+/g)) {
    const { offset, text: token } = trimToken(match[0]);
    if (!token.includes("/") && !token.includes(".") && !isPositionedFileName(token)) continue;
    if (!parseFileReference(token, "prose")) continue;
    const start = (match.index ?? 0) + offset;
    found.push({ start, end: start + token.length });
  }
  return found;
}
