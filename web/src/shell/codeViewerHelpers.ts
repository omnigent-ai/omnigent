// Pure helpers for CodeViewer: file-type detection and DOM→offset mapping.
// No React imports — these are plain functions, easy to unit-test in isolation.

import type { Element as HastElement, ElementContent, Root } from "hast";
import type { BundledLanguage } from "shiki";
import type { ResolvedThemeMode } from "@/components/theme/themeMode";
import { isVegaLitePath } from "@/components/charts/vegaLiteSpec";
import { isVideoFile } from "@/lib/video";

import { isDataTablePath, isSpreadsheetPath } from "./dataTable";

// ---------------------------------------------------------------------------
// Shared selection type
// ---------------------------------------------------------------------------

/**
 * Describes an active comment selection: absolute byte offsets in the raw
 * file content and the verbatim anchor substring.
 *
 * Exported from here so CodeViewer, CommentsPanel, MonacoDiffViewer, and
 * FileViewer all reference the same shape — no duplicate local definitions.
 */
export interface ActiveSelection {
  start_index: number;
  end_index: number;
  anchor_content: string;
  /** Present when the selection activates a saved comment rather than a new draft. */
  comment_id?: string;
}

/**
 * Auto-save lifecycle, surfaced from the editor up to the FileViewer toolbar
 * status chip (the editor no longer renders its own Save button).
 *   • idle    — clean, nothing to show.
 *   • unsaved — dirty and online; an auto-save is debouncing (user is typing).
 *   • saving  — a write is in flight.
 *   • saved   — write just landed; transient, the chip clears itself.
 *   • error   — the last write failed.
 *   • offline — dirty but the runner is down, so the save is deferred.
 */
export type SaveStatus = "idle" | "unsaved" | "saving" | "saved" | "error" | "offline";

/**
 * Monaco's `renderSideBySideInlineBreakpoint` default. Below this the editor
 * collapses split into inline regardless of the `renderSideBySide` option.
 * FileViewer hides the split/unified toggle when the measured content-area
 * width is below this threshold.
 */
export const MONACO_SPLIT_BREAKPOINT = 900;

/**
 * Panel width AppShell boosts to when a file opens so the diff content area
 * reliably clears `MONACO_SPLIT_BREAKPOINT`. The extra ~20px accounts for the
 * panel border, scrollbar, and any chrome that sits between the rail edge and
 * the Monaco editor surface.
 */
export const SPLIT_DIFF_MIN_WIDTH = 920;

/** Maximum UTF-8 byte size for opening Markdown in the rich editor. */
export const MAX_RICH_MARKDOWN_BYTES = 1024 * 1024;

/** Maximum UTF-8 byte size for opening Markdown in the rendered preview. */
export const MAX_PREVIEW_MARKDOWN_BYTES = 1024 * 1024;

/** Above this UTF-8 byte size, Preview uses chunks without comment anchors and shows the edit hint. */
export const MAX_COMMENTABLE_PREVIEW_MARKDOWN_BYTES = 256 * 1024;

export function isMarkdownTooLargeForCommentablePreview(lang: string, content: string): boolean {
  return (
    lang === "markdown" &&
    new TextEncoder().encode(content).byteLength > MAX_COMMENTABLE_PREVIEW_MARKDOWN_BYTES
  );
}

/** Above the rich-editor ceiling, Markdown opens in Preview when available, otherwise in Source. */
export function isMarkdownTooLargeForRichView(lang: string, content: string): boolean {
  return (
    lang === "markdown" && new TextEncoder().encode(content).byteLength > MAX_RICH_MARKDOWN_BYTES
  );
}

/** Markdown above the preview ceiling has no Preview option and opens in Source. */
export function isMarkdownTooLargeForPreview(lang: string, content: string): boolean {
  return (
    lang === "markdown" && new TextEncoder().encode(content).byteLength > MAX_PREVIEW_MARKDOWN_BYTES
  );
}

interface HastNode {
  type: string;
  children?: readonly HastNode[];
}

/** True when a rehype tree holds raw HTML that rehype-raw must parse. */
export function hasRawHtmlNode(node: HastNode): boolean {
  return node.type === "raw" || (node.children?.some(hasRawHtmlNode) ?? false);
}

/** Top-level elements per `content-visibility` chunk of a deferred Markdown preview. */
export const MARKDOWN_CHUNK_BLOCKS = 32;
const MARKDOWN_BLOCK_ESTIMATE_REM = 2.5;

/**
 * Rehype plugin: wrap every run of {@link MARKDOWN_CHUNK_BLOCKS} top-level elements in
 * `<div data-md-chunk>` so one `content-visibility` box covers many blocks, not one each.
 */
export function rehypeChunkBlocks() {
  return (tree: Root) => {
    const chunks: HastElement[] = [];
    let current: ElementContent[] = [];
    let blocks = 0;
    const flush = () => {
      if (current.length === 0) return;
      chunks.push({
        type: "element",
        tagName: "div",
        properties: {
          dataMdChunk: "",
          style: `contain-intrinsic-size:auto ${blocks * MARKDOWN_BLOCK_ESTIMATE_REM}rem`,
        },
        children: current,
      });
      current = [];
      blocks = 0;
    };
    // A Markdown tree has no doctype, so every root child can sit inside a div.
    for (const node of tree.children as ElementContent[]) {
      current.push(node);
      if (node.type === "element") blocks += 1;
      if (blocks === MARKDOWN_CHUNK_BLOCKS) flush();
    }
    flush();
    tree.children = chunks;
  };
}

/**
 * LRU of built values bounded by entry count and by the total length of their keys (for a
 * rendered preview the key holds its source, so this caps the source kept alive). A build
 * that throws caches nothing; a key longer than `maxSize` is built but not kept.
 */
export function createLruCache<V>(maxEntries: number, maxSize: number) {
  const entries = new Map<string, V>();
  let size = 0;
  return (key: string, build: () => V): V => {
    if (entries.has(key)) {
      const hit = entries.get(key) as V;
      entries.delete(key);
      entries.set(key, hit);
      return hit;
    }
    const value = build();
    if (key.length > maxSize) return value;
    entries.set(key, value);
    size += key.length;
    for (const oldest of entries.keys()) {
      if (entries.size <= maxEntries && size <= maxSize) break;
      entries.delete(oldest);
      size -= oldest.length;
    }
    return value;
  };
}

export type PreviewableViewMode = "editor" | "preview" | "source";

/**
 * Resolve the surface a file opens on. Markdown opens in the rich editor on every
 * visit, and a mode picked during the visit applies only to it. Markdown above the rich
 * ceiling opens in Preview where Preview is available and otherwise in source; HTML and notebooks have no rich editor, so "editor" means Preview.
 */
export function resolveFileViewMode({
  isPreviewable,
  lang,
  largeMarkdown,
  markdownVisitMode,
  deepLinkedComment,
  previewHidesComments = false,
  preference,
}: {
  isPreviewable: boolean;
  lang: string;
  largeMarkdown: boolean;
  /** Preview/Source picked during this visit to a large Markdown file. */
  markdownVisitMode?: PreviewableViewMode;
  /** A ?comment= link targets this file and needs a surface that shows anchors. */
  deepLinkedComment: boolean;
  /** The preview can't show comment anchors (a data table or chart), so such a link opens source. */
  previewHidesComments?: boolean;
  preference: PreviewableViewMode;
}): PreviewableViewMode {
  if (!isPreviewable) return "source";
  if (deepLinkedComment && previewHidesComments) return "source";
  // Markdown ignores the shared preference: a Source pick on one file (or on an
  // HTML file) must not make every later Markdown file open in Source.
  if (lang === "markdown" && markdownVisitMode) {
    // An Edit picked before the size resolved means editable source for large files.
    return largeMarkdown && markdownVisitMode === "editor" ? "source" : markdownVisitMode;
  }
  if (lang === "markdown" && largeMarkdown) return deepLinkedComment ? "source" : "preview";
  if (lang === "markdown") return "editor";
  return preference === "editor" ? "preview" : preference;
}

// ---------------------------------------------------------------------------
// File-type helpers
// ---------------------------------------------------------------------------

const BINARY_EXTENSIONS = new Set([
  "db",
  "sqlite",
  "sqlite3",
  "png",
  "jpg",
  "jpeg",
  "gif",
  "bmp",
  "ico",
  "webp",
  "avif",
  "pdf",
  "zip",
  "tar",
  "gz",
  "bz2",
  "xz",
  "7z",
  "exe",
  "dll",
  "so",
  "dylib",
  "bin",
  "woff",
  "woff2",
  "ttf",
  "otf",
  "eot",
  "mp3",
  "mp4",
  "wav",
  "ogg",
  "webm",
  "pyc",
  "pyo",
  "pyd",
]);

export function isBinaryPath(path: string): boolean {
  const ext = path.split(".").pop()?.toLowerCase() ?? "";
  return BINARY_EXTENSIONS.has(ext);
}

/** Jupyter notebooks get a read-only rendered preview (with raw-JSON source as
 * the escape hatch), so they are previewable like markdown/html. */
export function isNotebookPath(path: string): boolean {
  return path.toLowerCase().endsWith(".ipynb");
}

/** draw.io diagrams preview as a drawing, with their XML as the source. */
export function isDrawioPath(path: string): boolean {
  const lower = path.toLowerCase();
  return lower.endsWith(".drawio") || lower.endsWith(".dio");
}

// Image formats the browser can render directly via an <img> tag. SVG is
// included but is only ever rendered through a blob URL (never inlined into
// the DOM), so scripts embedded in it cannot execute.
const IMAGE_EXTENSIONS = new Set([
  "png",
  "jpg",
  "jpeg",
  "gif",
  "bmp",
  "ico",
  "webp",
  "avif",
  "svg",
]);

/**
 * Return true if `path` should be previewed as an image.
 *
 * MIME-first: when the server supplies a `content_type` it is authoritative
 * (handles files with missing or misleading extensions). Falls back to the
 * file extension when no content type is available (e.g. `guess_type`
 * returned null).
 */
export function isImageFile(path: string, contentType?: string | null): boolean {
  if (contentType) return contentType.startsWith("image/");
  const ext = path.split(".").pop()?.toLowerCase() ?? "";
  return IMAGE_EXTENSIONS.has(ext);
}

/**
 * Return true if `path` should be previewed as a PDF.
 *
 * MIME-first: when the server supplies a `content_type` it is authoritative
 * (handles files with missing or misleading extensions). Falls back to the
 * `.pdf` extension when no content type is available (e.g. `guess_type`
 * returned null).
 */
export function isPdfFile(path: string, contentType?: string | null): boolean {
  if (contentType) return contentType === "application/pdf";
  return path.split(".").pop()?.toLowerCase() === "pdf";
}

// 3D model formats we render in an interactive WebGL preview (three.js). Scoped
// deliberately to the four loaders we ship — STL, 3MF, OBJ, glTF/GLB — and
// nothing else.
export type ModelFormat = "stl" | "3mf" | "obj" | "gltf";

// Model file extensions → the loader format they select. The GLTF loader sniffs
// the container (JSON vs binary), so .gltf and .glb share one format.
const MODEL_EXTENSION_FORMATS: Record<string, ModelFormat> = {
  stl: "stl",
  "3mf": "3mf",
  obj: "obj",
  gltf: "gltf",
  glb: "gltf",
};

// MIME types servers commonly report for these formats → the loader format.
// Extension-driven `guess_type` and some toolchains disagree on the canonical
// value (STL in particular has several historical types), so match a small
// explicit set rather than a `model/` prefix. Generic types
// (`application/octet-stream`, `text/plain`) are deliberately absent so they
// fall through to the extension.
const MODEL_CONTENT_TYPE_FORMATS: Record<string, ModelFormat> = {
  "model/stl": "stl",
  "application/sla": "stl",
  "application/vnd.ms-pki.stl": "stl",
  "model/3mf": "3mf",
  "application/vnd.ms-package.3dmanufacturing-3dmodel+xml": "3mf",
  "model/obj": "obj",
  "model/gltf+json": "gltf",
  "model/gltf-binary": "gltf",
};

/**
 * Resolve the 3D-model loader format for `path` / `contentType`, or `null` if
 * it isn't a previewable model.
 *
 * This is the SINGLE source of truth shared by both the dispatch decision
 * (`isModelFile`) and the loader selection in `ModelViewer` — so what routes
 * into the viewer is exactly what the parser accepts, with no divergence.
 *
 * MIME-first: a recognized model content type wins and picks the loader
 * (handles files with missing or misleading extensions). Falls back to the
 * file extension otherwise — which is what carries the ambiguous cases, since
 * binary STL/3MF are often served as `application/octet-stream` and ASCII OBJ
 * as `text/plain` (neither of which is a model MIME).
 */
export function getModelFormat(path: string, contentType?: string | null): ModelFormat | null {
  if (contentType) {
    const type = contentType.split(";")[0].trim().toLowerCase();
    const byMime = MODEL_CONTENT_TYPE_FORMATS[type];
    if (byMime) return byMime;
  }
  const ext = path.split(".").pop()?.toLowerCase() ?? "";
  return MODEL_EXTENSION_FORMATS[ext] ?? null;
}

/**
 * Return true if `path` should be previewed as an interactive 3D model.
 *
 * Thin wrapper over `getModelFormat` so detection and loader selection can
 * never disagree.
 */
export function isModelFile(path: string, contentType?: string | null): boolean {
  return getModelFormat(path, contentType) !== null;
}

/** Options for the preview predicates; Vega-Lite charts preview only while `vega_lite_charts` is on. */
export interface RichPreviewOptions {
  chartsEnabled: boolean;
}

/** HTML, notebooks, delimited tables, draw.io diagrams and Vega-Lite charts: a preview with a Preview/Source toggle. */
export function hasPreviewSourceToggle(
  path: string,
  { chartsEnabled }: RichPreviewOptions,
): boolean {
  return (
    detectLang(path) === "html" ||
    isNotebookPath(path) ||
    isDataTablePath(path) ||
    isDrawioPath(path) ||
    (chartsEnabled && isVegaLitePath(path))
  );
}

/** Whether the app's file viewer shows `path` as something other than plain source text. */
export function hasRichPreview(
  path: string,
  contentType: string | null | undefined,
  options: RichPreviewOptions,
): boolean {
  return (
    detectLang(path) === "markdown" ||
    hasPreviewSourceToggle(path, options) ||
    isImageFile(path, contentType) ||
    isPdfFile(path, contentType) ||
    isVideoFile(path, contentType) ||
    isModelFile(path, contentType) ||
    isSpreadsheetPath(path) ||
    isBinaryPath(path)
  );
}

/**
 * Theme-derived appearance for the 3D model preview, keyed by the app's
 * resolved light/dark mode.
 *
 * Mirrors `resolvedThemeToMonaco`: one pure map from the concrete theme mode to
 * the values the viewer needs, so every model format shares a single source of
 * theme truth instead of hardcoding a neutral scene. WebGL wants numeric colors
 * (`0xRRGGBB`), and the values track the app's `--background`/`--foreground`
 * tokens so the canvas sits flush with the surrounding panel in both modes.
 *
 *   • `background`       — canvas clear color (the panel background per mode).
 *   • `stlMaterial`      — default surface for STL (which carries no material);
 *                          a mid-grey that reads against the mode's background.
 *   • `ambientIntensity` — hemisphere fill; higher in dark so the mesh stays
 *                          legible against the dark background.
 *   • `keyIntensity`     — directional key light, likewise boosted in dark.
 */
export interface ModelViewerTheme {
  background: number;
  stlMaterial: number;
  ambientIntensity: number;
  keyIntensity: number;
}

const MODEL_VIEWER_THEMES: Record<ResolvedThemeMode, ModelViewerTheme> = {
  // Light: white canvas (matches `--background: #fff`), a neutral grey surface,
  // and moderate lights.
  light: {
    background: 0xffffff,
    stlMaterial: 0x9aa0a6,
    ambientIntensity: 1.0,
    keyIntensity: 1.2,
  },
  // Dark: the app's dark panel color (`--background: #0e1013`), a lighter grey
  // surface, and brighter lights so the mesh doesn't sink into the background.
  dark: {
    background: 0x0e1013,
    stlMaterial: 0xc4c9ce,
    ambientIntensity: 1.5,
    keyIntensity: 1.6,
  },
};

/**
 * Map the app's resolved palette to the 3D model preview's appearance.
 *
 * @param resolved Concrete mode from `normalizeResolvedTheme`, e.g. `"dark"`.
 * @returns The background/material/light values for that mode.
 */
export function modelViewerTheme(resolved: ResolvedThemeMode): ModelViewerTheme {
  return MODEL_VIEWER_THEMES[resolved];
}

/** The Shiki language for each file extension the viewer highlights. */
export const LANGUAGE_BY_EXTENSION: Readonly<Record<string, BundledLanguage>> = {
  js: "javascript",
  jsx: "jsx",
  ts: "typescript",
  tsx: "tsx",
  py: "python",
  rs: "rust",
  go: "go",
  java: "java",
  scala: "scala",
  sc: "scala",
  kt: "kotlin",
  kts: "kotlin",
  groovy: "groovy",
  gradle: "groovy",
  clj: "clojure",
  cljs: "clojure",
  cljc: "clojure",
  ex: "elixir",
  exs: "elixir",
  erl: "erlang",
  hrl: "erlang",
  hs: "haskell",
  ml: "ocaml",
  mli: "ocaml",
  rb: "ruby",
  php: "php",
  swift: "swift",
  dart: "dart",
  lua: "lua",
  pl: "perl",
  pm: "perl",
  r: "r",
  jl: "julia",
  cs: "csharp",
  c: "c",
  cpp: "cpp",
  cc: "cpp",
  cxx: "cpp",
  h: "c",
  hpp: "cpp",
  hh: "cpp",
  m: "objective-c",
  mm: "objective-c",
  css: "css",
  scss: "scss",
  less: "less",
  html: "html",
  htm: "html",
  xml: "xml",
  svg: "xml",
  drawio: "xml",
  dio: "xml",
  vue: "vue",
  svelte: "svelte",
  astro: "astro",
  json: "json",
  jsonc: "json",
  yaml: "yaml",
  yml: "yaml",
  toml: "toml",
  ini: "ini",
  cfg: "ini",
  md: "markdown",
  markdown: "markdown",
  // MDX opens in the Markdown views, which show its JSX as inert text.
  mdx: "markdown",
  tex: "latex",
  sh: "bash",
  bash: "bash",
  zsh: "bash",
  ps1: "powershell",
  bat: "bat",
  cmd: "bat",
  sql: "sql",
  graphql: "graphql",
  gql: "graphql",
  proto: "proto",
  dockerfile: "dockerfile",
  diff: "diff",
  patch: "diff",
  csv: "csv",
  cmake: "cmake",
};

export function detectLang(path: string): BundledLanguage | "text" {
  const ext = path.split(".").pop()?.toLowerCase() ?? "";
  // Files commonly identified by name rather than extension.
  const base = path.split(/[/\\]/).pop()?.toLowerCase() ?? "";
  if (base === "dockerfile") return "dockerfile";
  if (base === "makefile") return "make";
  if (base === "cmakelists.txt") return "cmake";
  return LANGUAGE_BY_EXTENSION[ext] ?? "text";
}

// ---------------------------------------------------------------------------
// HTML preview helpers
// ---------------------------------------------------------------------------

/**
 * Sandbox flags for the HTML artifact preview iframe.
 *
 * - `allow-scripts` — run the page's JavaScript (without this, JS in rendered
 *   HTML is silently dropped — see issue #778).
 * - `allow-popups` + `allow-popups-to-escape-sandbox` — let links/`window.open`
 *   open a new browsing context that is NOT itself sandboxed, so clicking a
 *   link actually navigates a real tab (see issue #777).
 * - `allow-forms` / `allow-modals` — typical interactive artifacts submit forms
 *   and call `alert`/`confirm`.
 *
 * NOTE: we deliberately omit `allow-same-origin`. The iframe is fed via
 * `srcDoc`, which would otherwise inherit the embedder's origin — combining
 * that with `allow-scripts` would let untrusted artifact code reach into the
 * parent app (cookies, storage, DOM). Withholding it gives the document an
 * opaque origin, so scripts run fully sandboxed away from the host page.
 *
 * Accepted trade-offs from these flags: `allow-popups-to-escape-sandbox` lets
 * artifact JS spawn fully-capable new windows (phishing / window-spam surface),
 * and `allow-modals` lets it raise blocking `alert`/`confirm`/`prompt` dialogs.
 * Neither can reach app data (the opaque origin still applies / the spawned
 * window's `opener` is the opaque frame), so these are bounded nuisance risks
 * we accept in exchange for links and interactive artifacts behaving normally.
 */
export const HTML_PREVIEW_SANDBOX =
  "allow-scripts allow-popups allow-popups-to-escape-sandbox allow-forms allow-modals";

/**
 * In-frame handler for same-page links: a srcdoc document resolves `#x` against its
 * embedder, so with `<base target="_blank">` the host page would open in a new window.
 * A capture-phase listener on `window` only arranges for `finish` to run last: a
 * listener added to `window` during a dispatch joins the end of its bubble-phase list,
 * so every handler the artifact registered beforehand — at any level, by any means —
 * has run and may have cancelled the click before the preview decides, and none of
 * them sees a modified event, element or document. `finish` then navigates this
 * document to the fragment, which scrolls, styles `:target`, fires `hashchange` and
 * re-scrolls on a repeat click like a native anchor.
 */
const SAME_PAGE_ANCHOR_SCRIPT = `<script>(function () {
  function activatedLink(event) {
    const path = event.composedPath ? event.composedPath() : [];
    for (let i = 0; i < path.length; i++) {
      if (path[i].matches && path[i].matches("a[href],area[href]")) return path[i];
    }
    const target = event.target;
    return target && target.closest ? target.closest("a[href],area[href]") : null;
  }
  function fragmentHref(anchor) {
    // Clean the href as URL parsing does: ASCII tab/newline go anywhere, other C0 controls
    // and spaces only at the ends; a non-breaking space stays and makes a relative path.
    const href = anchor.getAttribute("href").replace(/[\\t\\n\\r]/g, "").replace(/^[\\u0000-\\u0020]+|[\\u0000-\\u0020]+$/g, "");
    return href.charAt(0) === "#" ? href : "";
  }
  function arrange(event) {
    if (event.type === "auxclick" && event.button !== 1) return;
    const anchor = activatedLink(event);
    const href = anchor ? fragmentHref(anchor) : "";
    if (!href) return;
    function finish(later) {
      if (later !== event) return;
      window.removeEventListener(event.type, finish);
      if (event.defaultPrevented) return;
      // Plain, modifier and middle clicks alike, and links with their own target: a new window
      // could only show the host page or a blank page, never this document.
      event.preventDefault();
      location.assign(location.href.split("#")[0] + href);
    }
    window.addEventListener(event.type, finish);
    // Propagation stopped below window (accepted) would leave the finisher behind: drop it.
    setTimeout(function () { window.removeEventListener(event.type, finish); }, 0);
  }
  window.addEventListener("click", arrange, true);
  window.addEventListener("auxclick", arrange, true);
})();</script>`;

/** Markup `prepareHtmlPreviewDoc` places at the start of `<head>`. */
export const HTML_PREVIEW_HEAD = '<base target="_blank">' + SAME_PAGE_ANCHOR_SCRIPT;

/** Whitespace as the HTML tokenizer defines it. */
const TOKENIZER_SPACE = " \t\n\f\r";

/** Characters that end a tag name in the tokenizer: whitespace, `/` and `>`. */
const TAG_NAME_END = `${TOKENIZER_SPACE}/>`;

/** Whether `html` has the tag opener `name` (e.g. `</script`) at `at`, delimited as the tokenizer requires. */
function hasTagAt(html: string, at: number, name: string): boolean {
  const next = html.charAt(at + name.length);
  return (
    next !== "" &&
    TAG_NAME_END.includes(next) &&
    html.slice(at, at + name.length).toLowerCase() === name
  );
}

/**
 * Index just past the `>` that ends the tag whose name ends at `from`, or -1 when
 * the tag is still open at end of input (the parser then drops it and everything
 * after it). Attribute states follow the tokenizer: a quote delimits a value only
 * right after `=`, and inside an unquoted value quotes and `=` are plain text.
 */
function tagEnd(html: string, from: number): number {
  let state: "name" | "beforeValue" | "unquoted" = "name";
  for (let i = from; i < html.length; i++) {
    const c = html.charAt(i);
    if (c === ">") return i + 1;
    if (state === "beforeValue" && (c === '"' || c === "'")) {
      const close = html.indexOf(c, i + 1);
      if (close === -1) return -1;
      i = close;
      state = "name";
    } else if (TOKENIZER_SPACE.includes(c)) {
      if (state === "unquoted") state = "name";
    } else if (state === "name") {
      if (c === "=") state = "beforeValue";
    } else {
      state = "unquoted";
    }
  }
  return -1;
}

/**
 * Index just past the end tag that closes a `<script>` whose start tag ended at
 * `from`, or -1 when the element is still open at end of input. Follows the
 * tokenizer's script states: `<!--` enters the escaped state and a `<script`
 * inside it the double-escaped state, where `</script>` only steps back to the
 * escaped state instead of closing the element; `-->` returns to plain script data.
 */
function scriptEnd(html: string, from: number): number {
  let state: "data" | "escaped" | "double" = "data";
  for (let i = from; i < html.length; i++) {
    const c = html.charAt(i);
    if (c === "-" && state !== "data") {
      let j = i + 1;
      while (html.charAt(j) === "-") j++;
      if (j - i >= 2 && html.charAt(j) === ">") {
        state = "data";
        i = j;
      } else {
        i = j - 1;
      }
    } else if (c !== "<") {
      continue;
    } else if (state === "data" && html.startsWith("<!--", i)) {
      // `<!--` followed only by dashes and `>` is already back in plain script data.
      let j = i + 4;
      while (html.charAt(j) === "-") j++;
      if (html.charAt(j) === ">") {
        i = j;
      } else {
        state = "escaped";
        i += 3;
      }
    } else if (hasTagAt(html, i, "</script")) {
      if (state !== "double") return tagEnd(html, i + 8);
      state = "escaped";
      i += 7;
    } else if (state === "escaped" && hasTagAt(html, i, "<script")) {
      state = "double";
      i += 6;
    }
  }
  return -1;
}

/**
 * End offset of the first real `<head>`/`<html>` start tag, or -1: comments and
 * `<script>` elements are skipped whole so nothing is inserted into them, and
 * anything still open at end of input swallows the rest, as in the parser. The
 * scan only moves forward because artifact text is processed on the host page.
 */
export function startTagEnd(html: string, tag: "head" | "html"): number {
  for (let i = html.indexOf("<"); i !== -1; i = html.indexOf("<", i)) {
    if (html.startsWith("<!--", i)) {
      // An empty comment may close abruptly (`<!-->`, `<!--->`); otherwise `-->` or `--!>` ends it.
      let j = i + 4;
      while (html.charAt(j) === "-") j++;
      if (html.charAt(j) === ">") {
        i = j + 1;
        continue;
      }
      const terminator = /--!?>/g;
      terminator.lastIndex = i + 4;
      const match = terminator.exec(html);
      if (!match) return -1;
      i = match.index + match[0].length;
    } else if (hasTagAt(html, i, "<script")) {
      const open = tagEnd(html, i + 7);
      if (open === -1) return -1;
      const close = scriptEnd(html, open);
      if (close === -1) return -1;
      i = close;
    } else if (hasTagAt(html, i, "<head") || hasTagAt(html, i, "<html")) {
      const end = tagEnd(html, i + 5);
      if (end === -1) return -1;
      if (html.slice(i + 1, i + 5).toLowerCase() === tag) return end;
      i = end;
    } else {
      i += 1;
    }
  }
  return -1;
}

/**
 * Prepare HTML artifact content for the preview iframe: force every link to
 * open in a new tab (issue #777: "We should always make it open in a new
 * window") while same-page `#fragment` links keep scrolling the preview.
 *
 * We inject `<base target="_blank">` (with the anchor script) rather than
 * rewriting individual anchors so it covers links created at runtime by scripts
 * too. Placement matters: a
 * `<base>` (or anything) before the `<!DOCTYPE>` would push the document into
 * quirks mode and change how the artifact renders, so we insert *inside* the
 * existing `<head>`/`<html>` when present and only fall back to prepending for
 * bare fragments that have no doctype to displace.
 *
 * The matcher is a small forward-only scanner, NOT a full HTML parser: parsing
 * and re-serializing untrusted artifact content could subtly alter how it
 * renders. Comments and `<script>` blocks are skipped so a look-alike tag inside
 * them is not mistaken for the real one; a literal in other text (a `<style>` or
 * `<title>`) is still matched textually, which can only mis-place the markup
 * *inside the sandboxed preview* — never affect the host app's security.
 */
export function prepareHtmlPreviewDoc(html: string): string {
  const headEnd = startTagEnd(html, "head");
  if (headEnd !== -1) {
    // Skip only if our markup is already right after <head> (prepared twice). A loose
    // `includes` check would false-positive on the literal appearing in artifact content
    // and leave the document without a real <base>.
    if (html.startsWith(HTML_PREVIEW_HEAD, headEnd)) return html;
    return html.slice(0, headEnd) + HTML_PREVIEW_HEAD + html.slice(headEnd);
  }

  // No <head>: create one right after <html> so the markup still lands inside
  // the document head (after the doctype, preserving standards mode). A second
  // pass matches the <head> we created above, so this path is idempotent too.
  const htmlEnd = startTagEnd(html, "html");
  if (htmlEnd !== -1) {
    return `${html.slice(0, htmlEnd)}<head>${HTML_PREVIEW_HEAD}</head>${html.slice(htmlEnd)}`;
  }

  // Bare fragment (no <html>/<head>, hence no doctype to displace) — the browser
  // wraps it in an implicit head, so leading head markup is safe.
  if (html.startsWith(HTML_PREVIEW_HEAD)) return html;
  return HTML_PREVIEW_HEAD + html;
}

/**
 * Open an HTML artifact in its own browser tab, isolated from the host app.
 *
 * Renders the (untrusted, agent-generated) artifact inside a sandboxed iframe
 * within a blank, app-controlled tab, so it runs in an opaque origin — the same
 * isolation as the in-app preview, just full-window. We deliberately do NOT use
 * a `blob:` or `data:` document: a top-level page there inherits the app's own
 * origin, which would let artifact JS read the app's storage and issue
 * credentialed same-origin requests to our API. The sandboxed-iframe shell
 * avoids that — the artifact cannot reach this shell tab, its `window.opener`,
 * or the host app.
 *
 * `opener` is injectable so this is unit-testable without a real browser window.
 * Returns `false` if the popup was blocked (the caller can surface feedback).
 */
export function openHtmlArtifactInNewTab(
  content: string,
  filename: string,
  opener: Pick<Window, "open"> = window,
): boolean {
  const win = opener.open("about:blank", "_blank");
  if (!win) return false; // popup blocked by the browser
  // Sever the back-reference to us (defense in depth): the shell tab never
  // needs its `opener`, and nulling it removes any tab-nabbing vector if the
  // tab is ever navigated away. Safe because the tab is same-origin (about:blank
  // inherits our origin), so we can still touch its document below.
  win.opener = null;
  const doc = win.document;
  doc.title = filename;
  doc.body.style.margin = "0";
  // oxlint-disable-next-line iframe-missing-sandbox -- sandbox set via setAttribute below
  const frame = doc.createElement("iframe");
  // No `allow-same-origin`: the artifact runs in an opaque origin, isolated from
  // this shell tab and the host app.
  frame.setAttribute("sandbox", HTML_PREVIEW_SANDBOX);
  frame.srcdoc = prepareHtmlPreviewDoc(content);
  frame.style.cssText = "position:fixed;inset:0;height:100%;width:100%;border:0";
  doc.body.appendChild(frame);
  return true;
}

// ---------------------------------------------------------------------------
// DOM → absolute character offset helpers
// ---------------------------------------------------------------------------

/** Walk up from `node` to find the nearest ancestor with `data-line`. */
function findLineElement(node: Node, container: HTMLElement): HTMLElement | null {
  let el: Node | null = node;
  while (el && el !== container) {
    if (el instanceof HTMLElement && el.dataset.line) return el;
    el = el.parentElement;
  }
  return null;
}

/**
 * Compute absolute character offsets for a DOM `Range` within a code
 * container whose line elements carry `data-line` attributes.
 *
 * The within-line column offset is derived from DOM geometry —
 * `preRange.toString().length` counts the characters before the selection
 * boundary inside the line element — so duplicate text on the same line is
 * handled correctly without any string searching.
 *
 * Returns `null` if either boundary can't be resolved to a `data-line`
 * element (e.g. the selection escaped the code container).
 */
export function getSelectionOffsets(
  range: Range,
  codeContainer: HTMLElement,
  rawLines: string[],
): { start_index: number; end_index: number } | null {
  const startLineEl = findLineElement(range.startContainer, codeContainer);
  const endLineEl = findLineElement(range.endContainer, codeContainer);
  if (!startLineEl || !endLineEl) return null;

  const startLineNum = parseInt(startLineEl.dataset.line ?? "0", 10);
  const endLineNum = parseInt(endLineEl.dataset.line ?? "0", 10);
  if (!startLineNum || !endLineNum) return null;

  // Measure how many characters precede the selection boundary within the
  // line element. Because the element contains only token spans (no gutter),
  // toString() gives the exact column offset.
  const preStartRange = document.createRange();
  preStartRange.selectNodeContents(startLineEl);
  preStartRange.setEnd(range.startContainer, range.startOffset);
  const startColOffset = preStartRange.toString().length;

  const preEndRange = document.createRange();
  preEndRange.selectNodeContents(endLineEl);
  preEndRange.setEnd(range.endContainer, range.endOffset);
  const endColOffset = preEndRange.toString().length;

  // Sum preceding line lengths (+1 for the \n on each line) to get absolute offsets.
  let start_index = 0;
  for (let i = 0; i < startLineNum - 1; i++) start_index += (rawLines[i]?.length ?? 0) + 1;
  start_index += startColOffset;

  let end_index = 0;
  for (let i = 0; i < endLineNum - 1; i++) end_index += (rawLines[i]?.length ?? 0) + 1;
  end_index += endColOffset;

  return { start_index, end_index };
}

/** Return the 1-based line number that contains `index` in `rawLines`. */
export function indexToLine(index: number, rawLines: string[]): number {
  let remaining = index;
  for (let i = 0; i < rawLines.length; i++) {
    if (remaining <= rawLines[i].length) return i + 1;
    remaining -= rawLines[i].length + 1;
  }
  return rawLines.length;
}

/** Return true if the line at `lineIdx` (0-based) overlaps [start, end). */
export function lineOverlapsSelection(
  lineIdx: number,
  rawLines: string[],
  start: number,
  end: number,
): boolean {
  if (lineIdx < 0 || lineIdx >= rawLines.length) return false;
  let lineStart = 0;
  for (let i = 0; i < lineIdx; i++) lineStart += rawLines[i].length + 1;
  const lineEnd = lineStart + rawLines[lineIdx].length;
  return start <= lineEnd && end > lineStart;
}

/** Files a diff can't show as text: images, PDFs, video, 3D models, other binaries. */
export function hasNoTextDiff(path: string): boolean {
  return (
    isBinaryPath(path) ||
    isImageFile(path) ||
    isPdfFile(path) ||
    isVideoFile(path) ||
    isModelFile(path)
  );
}
