// Inline metadata for HTML files treated as local Space drafts:
// - `<meta name="omnigent-space-id" content="...">` links a file to a Space across renames.
// - `<script type="application/json" id="omnigent-space-manifest">` optionally declares Space
//   capabilities, collections, rules, actions, and starter records.

import type { SpaceAutomation, SpaceConstraint, SpaceRecordDefaults } from "@/spaces/api/spaceApi";
import type { SpaceCapability } from "@/spaces/sdk/spaceProtocol";
import { MAX_SPACE_NAME_LENGTH } from "./SpaceTemplateGallery";

/** Matches the server's `MAX_HTML_BYTES` (1 MiB) and `SPACE_ID_PATTERN`. */
export const MAX_SPACE_HTML_BYTES = 1024 * 1024;
export const SPACE_ID_META_NAME = "omnigent-space-id";
export const SPACE_MANIFEST_SCRIPT_ID = "omnigent-space-manifest";
export const SPACE_ID_PATTERN = /^[a-z0-9][a-z0-9_-]{0,63}$/;
export const COLLECTION_NAME_PATTERN = /^[a-z0-9][a-z0-9_-]{0,63}$/;

const KNOWN_CAPABILITIES = new Set<string>([
  "data.read",
  "data.write",
  "sessions.read",
  "tickets.read",
]);

// Only classic/module JavaScript script types execute in the browser.
const EXECUTABLE_SCRIPT_TYPES = new Set([
  "",
  "module",
  "text/javascript",
  "application/javascript",
  "text/ecmascript",
  "application/ecmascript",
  "text/jscript",
]);

// HTML elements whose content is raw text, RCDATA, or inert (trailing `/>` does NOT close them).
const HTML_OPAQUE_CONTAINERS = new Set([
  "script",
  "style",
  "textarea",
  "title",
  "iframe",
  "xmp",
  "noembed",
  "noframes",
  "noscript",
]);

// Foreign-content roots where a trailing `/>` does self-close the element.
const FOREIGN_OPAQUE_CONTAINERS = new Set(["svg", "math"]);

const SDK_USAGE_PATTERN =
  /\bwindow\.omnigent\b|\bomnigent\.connect\s*\(|\bomnigent\.isOmnigentError\s*\(/;

export interface HtmlSpaceAction {
  name: string;
  description: string;
  params?: Record<string, unknown>;
}

export interface HtmlSpaceManifest {
  name?: string;
  capabilities: SpaceCapability[];
  collections: Record<string, Record<string, unknown>>;
  collection_scopes?: Record<string, "shared" | "viewer">;
  collection_defaults?: SpaceRecordDefaults;
  guide?: string;
  constraints?: SpaceConstraint[];
  actions?: HtmlSpaceAction[];
  automation?: SpaceAutomation;
}

export interface HtmlSpaceManifestResult {
  manifest: HtmlSpaceManifest | null;
  error: string | null;
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function parseDocument(html: string): Document {
  return new DOMParser().parseFromString(html, "text/html");
}

/** Reads a valid Space ID from `<meta name="omnigent-space-id" content="...">`, or null. */
export function readHtmlSpaceId(html: string): string | null {
  if (!html.toLowerCase().includes(SPACE_ID_META_NAME)) return null;
  const doc = parseDocument(html);
  for (const meta of doc.querySelectorAll("meta[name]")) {
    if (meta.getAttribute("name")?.trim().toLowerCase() !== SPACE_ID_META_NAME) continue;
    const value = meta.getAttribute("content")?.trim() ?? "";
    if (SPACE_ID_PATTERN.test(value)) return value;
  }
  return null;
}

function isTagBoundary(ch: string | undefined): boolean {
  return ch === undefined || ch === ">" || ch === "/" || /\s/.test(ch);
}

// Follows HTML5 script data / escaped / double-escaped states so `<!-- <script> ... </script>`
// inside a script body never terminates the element early at an inner `</script>` string literal.
function findScriptEnd(html: string, lower: string, from: number): number {
  let state: "data" | "escaped" | "double-escaped" = "data";
  let i = from;
  const len = lower.length;
  while (i < len) {
    if (state === "data") {
      if (lower.startsWith("<!--", i)) {
        state = "escaped";
        i += 4;
        continue;
      }
      if (lower.startsWith("</script", i) && isTagBoundary(lower[i + 8])) {
        const closeEnd = html.indexOf(">", i + 8);
        return closeEnd === -1 ? len : closeEnd + 1;
      }
      i += 1;
      continue;
    }
    if (lower.startsWith("-->", i)) {
      state = "data";
      i += 3;
      continue;
    }
    if (state === "escaped") {
      if (lower.startsWith("<script", i) && isTagBoundary(lower[i + 7])) {
        state = "double-escaped";
        i += 7;
        continue;
      }
      if (lower.startsWith("</script", i) && isTagBoundary(lower[i + 8])) {
        const closeEnd = html.indexOf(">", i + 8);
        return closeEnd === -1 ? len : closeEnd + 1;
      }
      i += 1;
      continue;
    }
    // double-escaped: `</script>` returns to escaped without closing the element.
    if (lower.startsWith("</script", i) && isTagBoundary(lower[i + 8])) {
      state = "escaped";
      i += 8;
      continue;
    }
    i += 1;
  }
  return len;
}

function findClosingTagEnd(html: string, lower: string, tagName: string, from: number): number {
  if (tagName === "script") return findScriptEnd(html, lower, from);
  const token = `</${tagName}`;
  let searchFrom = from;
  while (searchFrom < lower.length) {
    const at = lower.indexOf(token, searchFrom);
    if (at === -1) return html.length;
    if (isTagBoundary(lower[at + token.length])) {
      const closeEnd = html.indexOf(">", at + token.length);
      return closeEnd === -1 ? html.length : closeEnd + 1;
    }
    searchFrom = at + token.length;
  }
  return html.length;
}

// Walks raw HTML outside comments, RCDATA/raw-text blocks, and inert <template> subtrees so tag
// edits never alter user text inside <textarea>, <title>, <script>, or nested <template> blocks.
function findRawHtmlTagRanges(
  html: string,
  matchTag: (tagName: string, rawTag: string) => boolean,
): { start: number; end: number; tagName: string }[] {
  const ranges: { start: number; end: number; tagName: string }[] = [];
  const lower = html.toLowerCase();
  let index = 0;
  let templateDepth = 0;
  while (index < html.length) {
    const open = html.indexOf("<", index);
    if (open === -1) break;
    if (html.startsWith("<!--", open)) {
      const end = html.indexOf("-->", open + 4);
      index = end === -1 ? html.length : end + 3;
      continue;
    }
    const end = findTagClose(html, open);
    if (end === -1) break;
    const rawTag = html.slice(open, end + 1);
    const closeMatch = /^<\s*\/\s*([a-zA-Z][a-zA-Z0-9-]*)\b/.exec(rawTag);
    if (closeMatch) {
      if (closeMatch[1].toLowerCase() === "template" && templateDepth > 0) {
        templateDepth -= 1;
      }
      index = end + 1;
      continue;
    }
    const nameMatch = /^<\s*([a-zA-Z][a-zA-Z0-9-]*)\b/.exec(rawTag);
    if (nameMatch) {
      const tagName = nameMatch[1].toLowerCase();
      if (templateDepth === 0 && matchTag(tagName, rawTag)) {
        ranges.push({ start: open, end: end + 1, tagName });
      }
      if (tagName === "plaintext") break;
      if (tagName === "template") {
        // In HTML `<template/>` still opens a template element; only `</template>` closes it.
        templateDepth += 1;
        index = end + 1;
        continue;
      }
      if (HTML_OPAQUE_CONTAINERS.has(tagName)) {
        index = findClosingTagEnd(html, lower, tagName, end + 1);
        continue;
      }
      if (FOREIGN_OPAQUE_CONTAINERS.has(tagName) && !rawTag.endsWith("/>")) {
        index = findClosingTagEnd(html, lower, tagName, end + 1);
        continue;
      }
    }
    index = end + 1;
  }
  return ranges;
}

function findTagClose(html: string, open: number): number {
  let quote: string | null = null;
  for (let i = open + 1; i < html.length; i += 1) {
    const ch = html[i];
    if (quote) {
      if (ch === quote) quote = null;
    } else if (ch === '"' || ch === "'") {
      quote = ch;
    } else if (ch === ">") {
      return i;
    }
  }
  return -1;
}

// Parses actual attributes of a raw opening tag with quote awareness so `data-name=...` or
// `name="omnigent-space-id"` inside another attribute's value is never mistaken for `name`.
function getTagAttributeValue(rawTag: string, targetName: string): string | null {
  const openMatch = /^<\s*[a-zA-Z][a-zA-Z0-9-]*/.exec(rawTag);
  if (!openMatch) return null;
  let i = openMatch[0].length;
  const end = rawTag.length;
  while (i < end) {
    while (i < end && /[\s/]/.test(rawTag[i])) i += 1;
    if (i >= end || rawTag[i] === ">") break;
    const nameStart = i;
    while (i < end && !/[\s=/>]/.test(rawTag[i])) i += 1;
    const attrName = rawTag.slice(nameStart, i).toLowerCase();
    while (i < end && /\s/.test(rawTag[i])) i += 1;
    let value = "";
    if (i < end && rawTag[i] === "=") {
      i += 1;
      while (i < end && /\s/.test(rawTag[i])) i += 1;
      if (i < end && (rawTag[i] === '"' || rawTag[i] === "'")) {
        const quote = rawTag[i];
        i += 1;
        const valStart = i;
        while (i < end && rawTag[i] !== quote) i += 1;
        value = rawTag.slice(valStart, i);
        if (i < end && rawTag[i] === quote) i += 1;
      } else {
        const valStart = i;
        while (i < end && !/[\s>]/.test(rawTag[i])) i += 1;
        value = rawTag.slice(valStart, i);
      }
    }
    if (attrName === targetName) return value;
  }
  return null;
}

function isSpaceIdMetaTag(tagName: string, rawTag: string): boolean {
  if (tagName !== "meta") return false;
  return getTagAttributeValue(rawTag, "name")?.trim().toLowerCase() === SPACE_ID_META_NAME;
}

function startsWithLineBreak(html: string, offset: number): boolean {
  return html[offset] === "\n" || (html[offset] === "\r" && html[offset + 1] === "\n");
}

function insertAfterTag(html: string, offset: number, tag: string, eol: string): string {
  // Compact single-line tags (`<head><title>…`) take the meta tag inline so removing it during
  // comparison leaves no synthetic whitespace behind.
  if (!startsWithLineBreak(html, offset)) {
    return `${html.slice(0, offset)}${tag}${html.slice(offset)}`;
  }
  const indent = detectLineIndentAfter(html, offset);
  return `${html.slice(0, offset)}${eol}${indent}${tag}${html.slice(offset)}`;
}

/**
 * Inserts or replaces `<meta name="omnigent-space-id" content="...">` in the HTML while keeping
 * existing formatting, doctype, and line endings intact.
 */
export function writeHtmlSpaceId(html: string, spaceId: string): string {
  if (!SPACE_ID_PATTERN.test(spaceId)) {
    throw new Error(`Invalid space ID: ${spaceId}`);
  }
  const eol = html.includes("\r\n") ? "\r\n" : "\n";
  const tag = `<meta name="${SPACE_ID_META_NAME}" content="${spaceId}" />`;
  const existing = findRawHtmlTagRanges(html, isSpaceIdMetaTag);
  if (existing.length > 0) {
    // Replace the first tag and drop any duplicates from back to front.
    let next = html;
    for (let i = existing.length - 1; i >= 1; i -= 1) {
      next = removeTagOrItsLine(next, existing[i].start, existing[i].end);
    }
    return next.slice(0, existing[0].start) + tag + next.slice(existing[0].end);
  }
  const head = findRawHtmlTagRanges(html, (name) => name === "head")[0];
  if (head) {
    return insertAfterTag(html, head.end, tag, eol);
  }
  const htmlTag = findRawHtmlTagRanges(html, (name) => name === "html")[0];
  if (htmlTag) {
    return insertAfterTag(html, htmlTag.end, tag, eol);
  }
  const doctype = /^\s*<!doctype[^>]*>/i.exec(html);
  if (doctype) {
    return insertAfterTag(html, doctype[0].length, tag, eol);
  }
  return `${tag}${eol}${html}`;
}

function detectLineIndentAfter(html: string, offset: number): string {
  const rest = html.slice(offset);
  const match = /^(?:\r?\n)([ \t]+)\S/.exec(rest);
  return match ? match[1] : "  ";
}

function removeTagOrItsLine(html: string, start: number, end: number): string {
  const lineStart = html.lastIndexOf("\n", start - 1) + 1;
  const beforeOnLine = html.slice(lineStart, start);
  const nextNewline = html.indexOf("\n", end);
  const lineEnd = nextNewline === -1 ? html.length : nextNewline;
  const afterOnLine = html.slice(end, lineEnd).replace(/\r$/, "");
  if (/^[ \t]*$/.test(beforeOnLine) && /^[ \t]*$/.test(afterOnLine)) {
    const cutEnd = nextNewline === -1 ? html.length : nextNewline + 1;
    // Trim the preceding line break when removing a standalone line at EOF.
    if (nextNewline === -1 && lineStart > 0) {
      const cutStart = html[lineStart - 2] === "\r" ? lineStart - 2 : lineStart - 1;
      return html.slice(0, cutStart);
    }
    return html.slice(0, lineStart) + html.slice(cutEnd);
  }
  return html.slice(0, start) + html.slice(end);
}

/** Strips `<meta name="omnigent-space-id">` tags and normalizes line endings for equality checks. */
export function normalizeHtmlForSpaceCompare(html: string): string {
  const normalized = html.replace(/\r\n/g, "\n");
  const metas = findRawHtmlTagRanges(normalized, isSpaceIdMetaTag);
  let stripped = normalized;
  for (let i = metas.length - 1; i >= 0; i -= 1) {
    stripped = removeTagOrItsLine(stripped, metas[i].start, metas[i].end);
  }
  return stripped;
}

/** Whether local HTML matches a published Space revision, ignoring Space ID meta and line endings. */
export function htmlMatchesPublishedSpace(localHtml: string, publishedHtml: string): boolean {
  return normalizeHtmlForSpaceCompare(localHtml) === normalizeHtmlForSpaceCompare(publishedHtml);
}

/** Picks a default Space name from manifest `name`, `<title>`, or the filename stem. */
export function deriveHtmlSpaceName(html: string, path: string, manifestName?: string): string {
  const fromManifest = manifestName?.trim();
  if (fromManifest) return fromManifest.slice(0, MAX_SPACE_NAME_LENGTH);
  const title = parseDocument(html).title.trim().replace(/\s+/g, " ");
  if (title) return title.slice(0, MAX_SPACE_NAME_LENGTH);
  const fileName = path.split("/").pop()?.trim() ?? "";
  const stem = fileName.replace(/\.html?$/i, "").trim();
  return (stem || "Untitled space").slice(0, MAX_SPACE_NAME_LENGTH);
}

const REGEX_PRECEDING_KEYWORDS = new Set([
  "return",
  "throw",
  "case",
  "delete",
  "void",
  "typeof",
  "yield",
  "await",
  "in",
  "of",
  "instanceof",
  "new",
  "else",
  "do",
]);

const REGEX_PRECEDING_PUNCT = new Set([
  "(",
  "[",
  "{",
  ",",
  ";",
  ":",
  "=",
  "!",
  "&",
  "|",
  "?",
  "+",
  "-",
  "*",
  "%",
  "^",
  "~",
  "<",
  ">",
]);

function skipJsRegexLiteral(source: string, start: number): number {
  let i = start + 1;
  let inClass = false;
  const len = source.length;
  while (i < len) {
    const ch = source[i];
    if (ch === "\\") {
      i += 2;
      continue;
    }
    if (ch === "\n" || ch === "\r") return start + 1;
    if (inClass) {
      if (ch === "]") inClass = false;
      i += 1;
      continue;
    }
    if (ch === "[") {
      inClass = true;
      i += 1;
      continue;
    }
    if (ch === "/") {
      i += 1;
      while (i < len && /[a-z]/i.test(source[i])) i += 1;
      return i;
    }
    i += 1;
  }
  return len;
}

// Strips JS comments, string/template literal text, and regex literals so inert text like
// `"window.omnigent"` or `/window.omnigent/` (and quotes inside `/"/`) never misclassify HTML.
function stripJsCommentsAndStrings(source: string): string {
  let out = "";
  let i = 0;
  let canStartRegex = true;
  const len = source.length;
  while (i < len) {
    const ch = source[i];
    const next = source[i + 1];
    if (/\s/.test(ch)) {
      out += ch;
      i += 1;
      continue;
    }
    if (ch === "/" && next === "/") {
      i += 2;
      while (i < len && source[i] !== "\n") i += 1;
      out += " ";
      continue;
    }
    if (ch === "/" && next === "*") {
      i += 2;
      while (i < len && !(source[i] === "*" && source[i + 1] === "/")) i += 1;
      i = Math.min(len, i + 2);
      out += " ";
      continue;
    }
    if (ch === "/" && canStartRegex) {
      i = skipJsRegexLiteral(source, i);
      out += " ";
      canStartRegex = false;
      continue;
    }
    if (ch === '"' || ch === "'") {
      i += 1;
      while (i < len && source[i] !== ch) {
        i += source[i] === "\\" ? 2 : 1;
      }
      i = Math.min(len, i + 1);
      out += " ";
      canStartRegex = false;
      continue;
    }
    if (ch === "`") {
      i += 1;
      let exprDepth = 0;
      while (i < len) {
        if (exprDepth === 0) {
          if (source[i] === "\\") {
            i += 2;
            continue;
          }
          if (source[i] === "`") {
            i += 1;
            break;
          }
          if (source[i] === "$" && source[i + 1] === "{") {
            exprDepth = 1;
            out += " ";
            i += 2;
            continue;
          }
          i += 1;
        } else {
          if (source[i] === "{") exprDepth += 1;
          else if (source[i] === "}") exprDepth -= 1;
          if (exprDepth > 0) out += source[i];
          else out += " ";
          i += 1;
        }
      }
      canStartRegex = false;
      continue;
    }
    if (/[A-Za-z_$]/.test(ch)) {
      const start = i;
      i += 1;
      while (i < len && /[A-Za-z0-9_$]/.test(source[i])) i += 1;
      const ident = source.slice(start, i);
      out += ident;
      canStartRegex = REGEX_PRECEDING_KEYWORDS.has(ident);
      continue;
    }
    if (/[0-9]/.test(ch)) {
      const start = i;
      i += 1;
      while (i < len && /[0-9a-fA-FxXoObB._eE]/.test(source[i])) i += 1;
      out += source.slice(start, i);
      canStartRegex = false;
      continue;
    }
    if ((ch === "+" && next === "+") || (ch === "-" && next === "-")) {
      out += ch + next;
      i += 2;
      canStartRegex = false;
      continue;
    }
    out += ch;
    canStartRegex = REGEX_PRECEDING_PUNCT.has(ch) || ch === "/";
    i += 1;
  }
  return out;
}

/** Whether the HTML uses the Space SDK or carries a Space manifest script. */
export function htmlUsesSpaceSdk(html: string): boolean {
  const lower = html.toLowerCase();
  if (!lower.includes("omnigent")) return false;
  const doc = parseDocument(html);
  if (doc.getElementById(SPACE_MANIFEST_SCRIPT_ID)) return true;
  for (const script of doc.querySelectorAll("script")) {
    const rawType = script.getAttribute("type")?.trim().toLowerCase() ?? "";
    const mimeType = rawType.split(";")[0].trim();
    if (!EXECUTABLE_SCRIPT_TYPES.has(mimeType)) continue;
    if (SDK_USAGE_PATTERN.test(stripJsCommentsAndStrings(script.textContent ?? ""))) return true;
  }
  return false;
}

/** Parses an optional `<script type="application/json" id="omnigent-space-manifest">` block. */
export function readHtmlSpaceManifest(html: string): HtmlSpaceManifestResult {
  if (!html.toLowerCase().includes(SPACE_MANIFEST_SCRIPT_ID)) {
    return { manifest: null, error: null };
  }
  const doc = parseDocument(html);
  const element = doc.getElementById(SPACE_MANIFEST_SCRIPT_ID);
  if (!element || element.tagName !== "SCRIPT") {
    return { manifest: null, error: null };
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(element.textContent ?? "");
  } catch {
    return { manifest: null, error: "The omnigent-space-manifest script contains invalid JSON." };
  }
  if (!isPlainObject(parsed)) {
    return { manifest: null, error: "The omnigent-space-manifest must be a JSON object." };
  }
  const capabilities: SpaceCapability[] = [];
  if (parsed.capabilities !== undefined) {
    if (!Array.isArray(parsed.capabilities)) {
      return { manifest: null, error: "Manifest capabilities must be an array of strings." };
    }
    for (const item of parsed.capabilities) {
      if (typeof item !== "string" || !KNOWN_CAPABILITIES.has(item)) {
        return { manifest: null, error: `Unknown manifest capability: ${String(item)}` };
      }
      if (!capabilities.includes(item as SpaceCapability)) {
        capabilities.push(item as SpaceCapability);
      }
    }
  }
  const collections: Record<string, Record<string, unknown>> = {};
  if (parsed.collections !== undefined) {
    if (!isPlainObject(parsed.collections)) {
      return { manifest: null, error: "Manifest collections must be an object." };
    }
    for (const [name, schema] of Object.entries(parsed.collections)) {
      if (!COLLECTION_NAME_PATTERN.test(name) || !isPlainObject(schema)) {
        return { manifest: null, error: `Invalid manifest collection: ${name}` };
      }
      collections[name] = schema;
    }
  }
  let collectionScopes: Record<string, "shared" | "viewer"> | undefined;
  if (parsed.collection_scopes !== undefined) {
    if (!isPlainObject(parsed.collection_scopes)) {
      return { manifest: null, error: "Manifest collection_scopes must be an object." };
    }
    collectionScopes = {};
    for (const [name, scope] of Object.entries(parsed.collection_scopes)) {
      if (scope !== "shared" && scope !== "viewer") {
        return {
          manifest: null,
          error: `Invalid collection scope for ${name}: ${String(scope)}`,
        };
      }
      collectionScopes[name] = scope;
    }
  }
  let collectionDefaults: SpaceRecordDefaults | undefined;
  if (parsed.collection_defaults !== undefined) {
    if (!isPlainObject(parsed.collection_defaults)) {
      return { manifest: null, error: "Manifest collection_defaults must be an object." };
    }
    collectionDefaults = {};
    for (const [name, rows] of Object.entries(parsed.collection_defaults)) {
      if (!Array.isArray(rows)) {
        return { manifest: null, error: `Manifest collection_defaults.${name} must be an array.` };
      }
      const parsedRows: { id: string; value: unknown }[] = [];
      for (const row of rows) {
        if (!isPlainObject(row) || typeof row.id !== "string" || !("value" in row)) {
          return {
            manifest: null,
            error: `Each default record in ${name} must have an id and value.`,
          };
        }
        parsedRows.push({ id: row.id, value: row.value });
      }
      collectionDefaults[name] = parsedRows;
    }
  }
  const name =
    typeof parsed.name === "string" && parsed.name.trim() ? parsed.name.trim() : undefined;
  const guide = typeof parsed.guide === "string" ? parsed.guide : undefined;
  const constraints = Array.isArray(parsed.constraints)
    ? (parsed.constraints as SpaceConstraint[])
    : undefined;
  const actions = Array.isArray(parsed.actions) ? (parsed.actions as HtmlSpaceAction[]) : undefined;
  const automation = isPlainObject(parsed.automation)
    ? (parsed.automation as unknown as SpaceAutomation)
    : undefined;
  return {
    manifest: {
      ...(name !== undefined ? { name } : {}),
      capabilities,
      collections,
      ...(collectionScopes !== undefined ? { collection_scopes: collectionScopes } : {}),
      ...(collectionDefaults !== undefined ? { collection_defaults: collectionDefaults } : {}),
      ...(guide !== undefined ? { guide } : {}),
      ...(constraints !== undefined ? { constraints } : {}),
      ...(actions !== undefined ? { actions } : {}),
      ...(automation !== undefined ? { automation } : {}),
    },
    error: null,
  };
}
