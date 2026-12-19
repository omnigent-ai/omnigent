export interface FileCitation {
  path: string;
  line: number | null;
  column?: number;
  endLine?: number;
  hasPosition: boolean;
}

const COLON_POSITION_SUFFIX = /:(\d+)(?::(\d+)|[-–](\d+)|(?:,\d+)+)?$/;
const HASH_POSITION_SUFFIX = /#L(\d+)(?:C(\d+))?(?:-L?(\d+)(?:C\d+)?)?$/i;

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

export function shortFileCitationLabel(text: string): string | null {
  const { path } = splitFileCitation(text);
  const trimmed = path.replace(/\/+$/, "");
  const slash = trimmed.lastIndexOf("/");
  if (slash < 0 || slash === trimmed.length - 1) return null;
  return text.slice(slash + 1);
}

const TRAILING_LINE_NOTE = /^\s*\((?:lines?|L)\s*(\d+)(?:\s*[-–]\s*L?(\d+))?\)/i;

export function trailingLineNote(text: string): { line: number; endLine?: number } | null {
  const match = text.match(TRAILING_LINE_NOTE);
  if (!match) return null;
  const line = Number(match[1]);
  const endLine = Number(match[2]);
  if (!Number.isSafeInteger(line) || line <= 0) return null;
  return { line, ...(Number.isSafeInteger(endLine) && endLine > line ? { endLine } : {}) };
}

export type FileReferenceSource = "link" | "code" | "prose";

export interface FileReference {
  text: string;
  citation: FileCitation;
  folderHint: boolean;
  candidates: string[];
  hasDirectory: boolean;
  candidateCitations?: FileCitation[];
  candidateFolderHints?: boolean[];
}

const PLACEHOLDER = /[<>{}*?|$`\n\r\t]|…|\.\.\.$/;
const URL_SCHEME = /^[a-zA-Z][a-zA-Z0-9+.-]*:\/\//;
const WINDOWS_PATH = /^[A-Za-z]:[\\/]|^\\\\/;
const FILE_NAME_WITH_EXTENSION = /^[^/\s][^/]*\.[A-Za-z0-9_-]*[A-Za-z][A-Za-z0-9_-]*$/;
const COMMAND_PREFIX =
  /^(?:git|python3?|node|npx?|pnpm|yarn|uv|pip|cat|less|head|tail|rg|grep|sed|awk|cd|ls|mv|cp|rm|mkdir|touch|chmod|bash|sh|zsh|source|vim?|nano|code|open|make|cargo|go|just|pytest|docker|kubectl|curl|claude|codex)\s/;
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

function withoutDiffPrefix(path: string): string | null {
  return /^[ab]\/[^/]/.test(path) ? path.slice(2) : null;
}

function withoutDotSlash(path: string): string {
  let result = path;
  while (result.startsWith("./")) result = result.slice(2);
  return result;
}

function fileUriPath(text: string): string | null {
  let url: URL;
  try {
    url = new URL(text);
  } catch {
    return null;
  }
  if (url.protocol !== "file:" || url.hostname || url.search) return null;
  let path: string;
  try {
    path = decodeURIComponent(url.pathname);
  } catch {
    return null;
  }
  if (/[?#]/.test(path) || splitFileCitation(path).hasPosition) return null;
  return path + url.hash;
}

export function parseFileReference(raw: string, source: FileReferenceSource): FileReference | null {
  let text = source === "link" ? raw : raw.trim();
  if (source !== "link") text = text.replace(/^(["'])(.*)\1$/, "$2");
  if (!text || text.length > 1024) return null;
  if (/^file:/i.test(text)) {
    const path = fileUriPath(text);
    if (path === null) return null;
    text = path;
  }
  if (URL_SCHEME.test(text) || WINDOWS_PATH.test(text) || text.includes("\\")) return null;
  if (source !== "link" && PLACEHOLDER.test(text)) return null;

  const citation = splitFileCitation(text);
  if (/[?#]/.test(citation.path)) return null;
  const folderHint = citation.path.length > 1 && citation.path.endsWith("/");
  const path = citation.path.replace(/(.)\/+$/, "$1");
  if (!path || path === "/" || path === "~" || path === "." || path === "..") return null;
  const segments = path.split("/");
  if (segments.some((segment) => segment !== segment.trim())) return null;
  if (source !== "link" && /(^|\s)(?:-{1,2}\w|--(?=\s|$))/.test(path)) return null; // command flags
  if (source !== "link" && COMMAND_PREFIX.test(path)) return null;

  const anchored = /^(?:\/|~\/|\.\.?\/)/.test(path);
  const hasDirectory = segments.filter(Boolean).length > 1 || anchored;
  const fileName = segments[segments.length - 1];

  if (source === "code" && !hasDirectory && !folderHint && !looksLikeFileName(fileName)) {
    return null;
  }
  if (source === "prose") {
    if (/\s/.test(path) && !anchored) return null;
    const strong = folderHint || citation.hasPosition || looksLikeFileName(fileName);
    if (!strong && (/\s/.test(path) || !(anchored && segments.filter(Boolean).length >= 3))) {
      return null;
    }
    if (!hasDirectory && !EXTENSIONLESS_FILE_NAMES.has(fileName) && !hasKnownExtension(fileName)) {
      return null;
    }
  }

  const candidates: string[] = [];
  const add = (candidate: string | null) => {
    if (candidate && !candidates.includes(candidate)) candidates.push(candidate);
  };
  const plain = withoutDotSlash(path);
  add(plain);
  add(withoutDiffPrefix(plain));
  return { text: raw, citation, folderHint, candidates, hasDirectory };
}

export function worthSearching(reference: FileReference): boolean {
  if (reference.folderHint || reference.candidates[0]?.startsWith("/")) return false;
  if (reference.candidates[0]?.startsWith("~") || reference.candidates[0]?.startsWith("..")) {
    return false;
  }
  if (reference.hasDirectory || reference.citation.hasPosition) return true;
  return hasKnownExtension(reference.candidates[0] ?? "");
}

function hasKnownExtension(name: string): boolean {
  const extension = name.match(/\.([A-Za-z0-9]+)$/)?.[1]?.toLowerCase();
  return !!extension && KNOWN_FILE_EXTENSIONS.has(extension);
}

const KNOWN_FILE_EXTENSIONS = new Set(
  (
    "ts tsx js jsx mjs cjs py pyi rs go java kt kts scala swift m mm c cc cpp h hpp cs rb php " +
    "sh bash zsh fish ps1 sql proto graphql gql css scss less html vue svelte astro " +
    "md mdx rst txt json jsonc json5 yaml yml toml ini cfg conf lock xml csv tsv " +
    "ipynb png jpg jpeg gif svg webp pdf mp4 webm mov log patch diff bzl bazel jsonnet tf hcl"
  ).split(" "),
);

export interface ProseFileReference {
  start: number;
  extents: { end: number; reference: FileReference }[];
}

const LEADING_WRAPPERS = /^[("'[“‘<]+/;
const TRAILING_PUNCTUATION = /[.,;:!?"'”’>\]]+$/;
const MAX_SPACE_EXTENSIONS = 6;
const CLAUSE_END = /[.,;:!?)"'”’]$/;

function trimToken(token: string): { offset: number; text: string } {
  const lead = token.match(LEADING_WRAPPERS)?.[0].length ?? 0;
  let text = token.slice(lead);
  for (;;) {
    const before = text;
    text = text.replace(TRAILING_PUNCTUATION, "");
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

export function mergeProseExtents(
  text: string,
  lengths: number[],
): { reference: FileReference; candidateLengths: number[] } | null {
  const parsed = lengths
    .map((length) => ({ length, reference: parseFileReference(text.slice(0, length), "prose") }))
    .filter((extent): extent is { length: number; reference: FileReference } => !!extent.reference);
  if (!parsed.length) return null;
  const candidates: string[] = [];
  const candidateCitations: FileCitation[] = [];
  const candidateFolderHints: boolean[] = [];
  const candidateLengths: number[] = [];
  for (const { length, reference } of parsed) {
    for (const candidate of reference.candidates) {
      if (candidates.includes(candidate)) continue;
      candidates.push(candidate);
      candidateCitations.push(reference.citation);
      candidateFolderHints.push(reference.folderHint);
      candidateLengths.push(length);
    }
  }
  return {
    reference: {
      ...parsed[0].reference,
      text,
      candidates,
      candidateCitations,
      candidateFolderHints,
    },
    candidateLengths,
  };
}

function isPositionedFileName(token: string): boolean {
  const citation = splitFileCitation(token);
  return citation.hasPosition && EXTENSIONLESS_FILE_NAMES.has(citation.path);
}

export function findProseFileReferences(text: string): ProseFileReference[] {
  const tokens = [...text.matchAll(/\S+/g)].map((match) => ({
    start: match.index ?? 0,
    raw: match[0],
  }));
  const found: ProseFileReference[] = [];
  for (let index = 0; index < tokens.length; index += 1) {
    const { offset, text: token } = trimToken(tokens[index].raw);
    if (!token || (!token.includes("/") && !token.includes(".") && !isPositionedFileName(token))) {
      continue;
    }
    const start = tokens[index].start + offset;
    const reference = parseFileReference(token, "prose");
    const extents: ProseFileReference["extents"] = [];
    if (/^(?:\/|~\/|\.\.?\/)/.test(token) && !CLAUSE_END.test(tokens[index].raw)) {
      let last = index;
      while (
        last + 1 < tokens.length &&
        last - index < MAX_SPACE_EXTENSIONS &&
        !text.slice(tokens[last].start, tokens[last + 1].start).includes("\n")
      ) {
        last += 1;
        const joined = text.slice(start, tokens[last].start + tokens[last].raw.length);
        const trimmed = trimToken(joined).text;
        const extended = parseFileReference(trimmed, "prose");
        if (extended) extents.unshift({ end: start + trimmed.length, reference: extended });
        if (CLAUSE_END.test(tokens[last].raw)) break;
      }
    }
    if (reference) extents.push({ end: start + token.length, reference });
    if (!extents.length) continue;
    found.push({ start, extents });
    while (index + 1 < tokens.length && tokens[index + 1].start < extents[0].end) index += 1;
  }
  return found;
}
