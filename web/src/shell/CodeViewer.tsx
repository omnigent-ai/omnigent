import {
  useProjectFileScope,
  ProjectFileScopeContext,
  isViewerLinkActivation,
} from "@/projectHome/projectFileViewerScope";
// Syntax-highlighted file body with find-in-file, text-selection comments,
// and interleaved comment indicators.
//
// Comment UX:
//   The user selects any text in the code view. A floating "Add Comment"
//   button appears near the end of the selection. Clicking it calls
//   onSetActiveSelection with the absolute content offsets and the selected
//   text as anchor_content. The parent (FileViewer) opens CommentsPanel.
//
//   Existing comments highlight the lines they span. Clicking inside a
//   highlighted range navigates to that comment in CommentsPanel.

import { useFileViewer, type FilePosition } from "./FileViewerContext";
import { isFilePositionPending } from "./filePositionState";
import { createPortal } from "react-dom";
import { ADD_COMMENT_BUTTON_CLASS_NAME } from "./addCommentButtonStyles";
import { Button } from "@/components/ui/button";
import {
  createContext,
  isValidElement,
  lazy,
  Suspense,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ComponentPropsWithoutRef,
  type ReactElement,
  type ReactNode,
  type RefObject,
  type UIEvent,
} from "react";
import {
  AtSignIcon,
  ChevronDownIcon,
  ChevronUpIcon,
  MessageSquarePlusIcon,
  SearchIcon,
  XIcon,
} from "lucide-react";
import { useChatStore } from "@/store/chatStore";
import type { BundledLanguage, ThemedToken } from "shiki";
import { highlightCode } from "@/components/ai-elements/code-block";
import { normalizeExplicitMathDelimiters } from "@/components/ai-elements/mathMarkdown";
import ReactMarkdown, { type Components, type Options } from "react-markdown";
import remarkGfm from "remark-gfm";
import remarkEmoji from "remark-emoji";
import rehypeRaw from "rehype-raw";
import rehypeSanitize, { defaultSchema } from "rehype-sanitize";
import { rehypeGithubAlerts } from "rehype-github-alerts";
import rehypeSlug from "rehype-slug";
import { createMathPlugin } from "@streamdown/math";
import { ExternalPreviewLink } from "./ExternalPreviewLink";
import { MermaidPreview } from "./MermaidPreview";
import { VegaLiteChart } from "@/components/charts/VegaLiteChart";
import { isVegaLitePath } from "@/components/charts/vegaLiteSpec";
import type { Comment } from "@/hooks/useComments";
import {
  type FileContentResponse,
  fileContentToBlob,
  type useFileContent,
} from "@/hooks/useFileContent";
import { useCanComment, useCanEdit } from "@/hooks/usePermissions";
import { canCommentLevel, isEditorLevel } from "@/lib/permissionsApi";
import { cn } from "@/lib/utils";
import { WorkspaceFileLink } from "@/components/blocks/ChatMarkdown";
import { MarkdownRichTextViewer } from "./MarkdownRichTextViewer";
import { isWorkspaceRelativeSrc, resolveWorkspacePath } from "./TipTapWorkspaceImage";
import {
  type ActiveSelection,
  type SaveStatus,
  detectLang,
  getSelectionOffsets,
  indexToLine,
  createLruCache,
  hasRawHtmlNode,
  isBinaryPath,
  isDrawioPath,
  isImageFile,
  isModelFile,
  isNotebookPath,
  isMarkdownTooLargeForCommentablePreview,
  isPdfFile,
  rehypeChunkBlocks,
} from "./codeViewerHelpers";
import { NotebookPreview } from "./NotebookPreview";
import { DrawioPreview } from "./DrawioPreview";
import { DataTablePreview } from "./DataTablePreview";
import { isDataTablePath, isSpreadsheetPath } from "./dataTable";
import { SpreadsheetPreview } from "./SpreadsheetPreview";
import { useScrollRestore } from "./useScrollRestore";
import { PreviewSearchBar } from "./PreviewSearchBar";
import { renderLineTokens } from "./codeViewerRendering";
import { HtmlCommentViewer } from "./HtmlCommentViewer";
import { PreviewCommentBanner } from "./PreviewCommentBanner";
import {
  MarkdownPreviewComments,
  type MarkdownPreviewCommentsProps,
} from "./MarkdownPreviewComments";
import { rehypeSourceOffsets } from "./markdownPreviewSource";
import { TruncatedBanner } from "./TruncatedBanner";
import { useLightbox } from "@/components/ImageLightbox";
import { getEmbedRoot } from "@/lib/host";
import { hasCommandModifier } from "@/lib/hotkeys";
import { isImeCompositionKeyEvent } from "@/lib/ime";
import { MarkdownTableOfContents } from "./MarkdownTableOfContents";
import { VideoPlayer } from "@/components/VideoPlayer";
import { isVideoFile } from "@/lib/video";

// Lazy-load Monaco so small Markdown and preview surfaces avoid its bundle.
const MonacoCodeEditor = lazy(() =>
  import("./MonacoCodeEditor").then((m) => ({ default: m.MonacoCodeEditor })),
);

// react-pdf + pdf.js (worker) is heavy; load it only when a PDF is actually
// viewed so it never enters the initial bundle.
const ProjectPdfViewer = lazy(() =>
  import("./PdfViewer").then((module) => ({ default: module.PdfDocumentViewer })),
);
const PdfViewer = lazy(() => import("./PdfViewer").then((m) => ({ default: m.PdfViewer })));

// three.js (+ its loaders) is heavy; load the 3D model viewer only when a
// model file is actually opened so it stays out of the main bundle (same
// lazy strategy as Monaco).
const ModelViewer = lazy(() => import("./ModelViewer").then((m) => ({ default: m.ModelViewer })));

// ---------------------------------------------------------------------------
// MarkdownPreview — read-only render of Markdown content via react-markdown + GFM
// ---------------------------------------------------------------------------

// Width of the line-number gutter — must match the `w-12` Tailwind class on the gutter div.
const GUTTER_WIDTH = 48;
const EMPTY_COMMENTS: Comment[] = [];

// Same TeX math config as chat (see streamdown-security.ts): only `$$…$$` opens
// math so a lone `$` stays prose. Wraps remark-math + rehype-katex, whose plugin
// tuples slot straight into react-markdown, so the preview renders formulas the
// way the chat surface already does.
const MATH_PLUGIN = createMathPlugin({ singleDollarTextMath: false });

// GFM covers tables, task lists, strikethrough, and autolinks; remark-emoji
// renders GitHub-style `:shortcode:` emoji as their unicode glyphs so docs read
// the same here as on GitHub. remark-math parses `$$…$$` into math nodes.
const MARKDOWN_REMARK_PLUGINS = [remarkGfm, remarkEmoji, MATH_PLUGIN.remarkPlugin];

// rehype-github-alerts turns `> [!NOTE]` blockquotes into GitHub's
// `<div class="markdown-alert markdown-alert-note">…` callout markup (GFM
// itself leaves them as plain blockquotes). We keep only the alert's div/p
// classes and drop its inline <svg> octicon in sanitize below; the icon is
// redrawn from CSS (see `.markdown-alert` in index.css) so the sanitized
// output stays a tiny, fixed class surface rather than arbitrary SVG.
const ALERT_CLASS = /^markdown-alert(-\w+)?$/;
const ALERT_TITLE_CLASS = /^markdown-alert-title$/;
// Extend the default (GitHub-derived) sanitize schema minimally: allow `class`
// on the alert wrapper div (markdown-alert*) and its title p (markdown-alert-
// title) only for those exact tokens. Everything else — <script>, event
// handlers, javascript: URLs, arbitrary classes — is still stripped, so raw
// HTML in a .md file stays safe to render inline. Keep hast-util-sanitize's
// default `clobberPrefix: "user-content-"`: heading IDs derive from untrusted
// markdown (rehype-slug), and the prefix keeps them from clobbering named DOM
// access or app-owned ids. The TOC reads `el.id` off the rendered DOM, so it
// works regardless of the prefix.
// Allow common img attributes (alt, width, height, align, valign) that GitHub supports.
const MARKDOWN_SANITIZE_SCHEMA = {
  ...defaultSchema,
  attributes: {
    ...defaultSchema.attributes,
    div: [...(defaultSchema.attributes?.div ?? []), ["className", ALERT_CLASS]],
    p: [...(defaultSchema.attributes?.p ?? []), ["className", ALERT_TITLE_CLASS]],
    img: [...(defaultSchema.attributes?.img ?? []), "alt", "width", "height", "align", "valign"],
  },
};

/** rehype-raw re-parses the whole tree through parse5, so skip it when there is no raw HTML. */
function rehypeRawWhenPresent() {
  const transform = rehypeRaw();
  return (tree: Parameters<typeof transform>[0], file: Parameters<typeof transform>[1]) =>
    hasRawHtmlNode(tree) ? transform(tree, file) : tree;
}

// Markdown files routinely embed raw HTML that GitHub renders — <details>,
// <sub>/<sup>, <kbd>, <br>, <div align>, inline <img> — which react-markdown
// drops by default, showing the escaped tags as literal text. rehype-raw parses
// that HTML; rehype-sanitize then strips anything unsafe (<script>, event
// handlers, javascript: URLs) so this stays safe to render inline without an
// iframe. Order matters: alerts transform before sanitize, slug adds IDs to
// headings, and sanitize runs after raw parsing and GFM — only KaTeX comes
// later, rendering math from the already-sanitized tree.
const MARKDOWN_SANITIZED_REHYPE_PLUGINS: NonNullable<Options["rehypePlugins"]> = [
  rehypeRawWhenPresent,
  rehypeSlug,
  rehypeGithubAlerts,
  [rehypeSanitize, MARKDOWN_SANITIZE_SCHEMA],
];
// After sanitize: sanitize neutralises the untrusted markdown/HTML, leaving the
// `language-math` code nodes as plain text; KaTeX then renders that trusted
// output. Running KaTeX before sanitize would strip its MathML/spans as unknown.
const MARKDOWN_REHYPE_PLUGINS: NonNullable<Options["rehypePlugins"]> = [
  ...MARKDOWN_SANITIZED_REHYPE_PLUGINS,
  MATH_PLUGIN.rehypePlugin,
];

// Commentable previews also record each text node's raw-source range, after
// sanitize (so only this plugin sets the attributes) and before KaTeX.
const MARKDOWN_COMMENTABLE_REHYPE_PLUGINS: Options["rehypePlugins"] = [
  ...MARKDOWN_SANITIZED_REHYPE_PLUGINS,
  rehypeSourceOffsets,
  MATH_PLUGIN.rehypePlugin,
];
// Deferred previews also chunk their blocks (last, so sanitize can't strip the wrappers).
const MARKDOWN_CHUNKED_REHYPE_PLUGINS = [...MARKDOWN_REHYPE_PLUGINS, rehypeChunkBlocks];

// Tailwind Preflight applies `img { height: auto }`, which overrides the HTML
// `width`/`height` *attributes* (presentational hints lose to any author CSS).
// GitHub honors explicit dimensions, so mirror them onto an inline style —
// which does win the cascade — for the one image being rendered. This runs
// after sanitize (React components render the already-sanitized tree), so it
// adds no attack surface. Only literal integer pixel values are forwarded.
// Path of the previewed file, so a relative link resolves against its directory.
const MarkdownPreviewPathContext = createContext<string | null>(null);

/**
 * Anchor for the Markdown preview. A link to another workspace file (`notes.md`,
 * `../docs/`) opens in the FileViewer: as a plain anchor the browser resolves it
 * against the app URL (`/c/<id>` → `/c/notes.md`) and loads a session that
 * doesn't exist. URLs and `mailto:` links open outside the app window (see
 * ExternalPreviewLink); in-page `#` links keep their href.
 */
function MarkdownPreviewLink({
  href,
  children,
  node: _node,
  ...props
}: ComponentPropsWithoutRef<"a"> & { node?: unknown }) {
  const openFile = useFileViewer();
  const filePath = useContext(MarkdownPreviewPathContext);
  if (href && !isWorkspaceRelativeSrc(href)) {
    return (
      <ExternalPreviewLink href={href} {...props}>
        {children}
      </ExternalPreviewLink>
    );
  }
  if (!href || href.startsWith("#")) {
    return (
      <a href={href} {...props}>
        {children}
      </a>
    );
  }
  const target = filePath === null ? "" : resolveWorkspacePath(filePath, href);
  if (!openFile || !target) {
    return (
      <span className={props.className} title={href}>
        {children}
      </span>
    );
  }
  // No href, so a modified or middle click can't open the bogus app URL either.
  return (
    <a
      {...props}
      role="button"
      tabIndex={0}
      title={props.title ?? href}
      className={cn("cursor-pointer", props.className)}
      onClick={() => openFile(target)}
      onKeyDown={(e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          openFile(target);
        }
      }}
    >
      {children}
    </a>
  );
}

const MARKDOWN_COMPONENTS: Components = {
  a: MarkdownPreviewLink,
  pre({ children, ...props }) {
    const child = isValidElement(children) ? children : null;
    if (
      isValidElement<{ className?: string; children?: ReactNode }>(child) &&
      // Match case-insensitively so a cased fence (```Mermaid) renders a diagram
      // in the read-only preview too, matching the editor's detection.
      child.props.className?.split(/\s+/).some((c) => c.toLowerCase() === "language-mermaid")
    ) {
      return <MermaidPreview source={String(child.props.children ?? "")} />;
    }
    return <pre {...props}>{children}</pre>;
  },
  img({ node: _node, width, height, style, ...props }) {
    const px = (v: string | number | undefined) =>
      typeof v === "number" || (typeof v === "string" && /^\d+$/.test(v)) ? `${v}px` : undefined;
    const sized = {
      ...style,
      width: px(width) ?? style?.width,
      height: px(height) ?? style?.height,
    };
    return <img {...props} style={sized} />;
  },
};

// Parsing a large document takes hundreds of ms and a session switch remounts its preview,
// so keep the last few built previews (capped by count and by total source characters).
const MARKDOWN_CACHE_MIN_CHARS = 64 * 1024;
const MARKDOWN_CACHE_MAX_ENTRIES = 4;
const MARKDOWN_CACHE_MAX_CHARS = 4 * 1024 * 1024;
const cachedMarkdown = createLruCache<ReactElement>(
  MARKDOWN_CACHE_MAX_ENTRIES,
  MARKDOWN_CACHE_MAX_CHARS,
);

type MarkdownRenderMode = "plain" | "chunked" | "commentable";

const MARKDOWN_REHYPE_PLUGINS_BY_MODE: Record<
  MarkdownRenderMode,
  NonNullable<Options["rehypePlugins"]>
> = {
  plain: MARKDOWN_REHYPE_PLUGINS,
  chunked: MARKDOWN_CHUNKED_REHYPE_PLUGINS,
  commentable: MARKDOWN_COMMENTABLE_REHYPE_PLUGINS,
};

function renderMarkdown(content: string, mode: MarkdownRenderMode): ReactElement {
  const render = () =>
    // ReactMarkdown is hook-free, so its element tree can outlive this mount.
    ReactMarkdown({
      remarkPlugins: MARKDOWN_REMARK_PLUGINS,
      rehypePlugins: MARKDOWN_REHYPE_PLUGINS_BY_MODE[mode],
      components: MARKDOWN_COMPONENTS,
      children: normalizeExplicitMathDelimiters(content),
    });
  return content.length < MARKDOWN_CACHE_MIN_CHARS
    ? render()
    : cachedMarkdown(`${mode}:${content}`, render);
}

function MarkdownPreview({
  content,
  path,
  rootRef,
  onScroll,
  tocOpen,
  onTocOpenChange,
  deferOffscreen = false,
  sourceOffsets = false,
}: {
  content: string;
  /** Skip layout of off-screen blocks; large documents otherwise lay out in full on open. */
  deferOffscreen?: boolean;
  /** Tag rendered text with its raw-source range so selections can be commented on. */
  sourceOffsets?: boolean;
  /** Workspace path of the previewed file, e.g. ``"docs/README.md"``. */
  path: string | null;
  rootRef?: RefObject<HTMLDivElement | null>;
  onScroll?: (event: UIEvent<HTMLElement>) => void;
  tocOpen: boolean;
  onTocOpenChange: (open: boolean) => void;
}) {
  // Rewrite `\(…\)`/`\[…\]` to `$$…$$` as chat does; remark-math only honours `$`.
  // Memoized so resizes and toolbar re-renders skip re-parsing the document.
  const markdown = useMemo(
    () =>
      renderMarkdown(content, deferOffscreen ? "chunked" : sourceOffsets ? "commentable" : "plain"),
    [content, deferOffscreen, sourceOffsets],
  );
  return (
    <div className="flex h-full">
      <div
        ref={rootRef}
        data-preview-scroll
        onScroll={onScroll}
        className={cn(
          "markdown-preview flex-1 px-6 py-4 overflow-auto prose dark:prose-invert prose-sm max-w-none",
          // A chunk contains its edge blocks' margins, so margins no longer collapse across
          // chunks: drop each last block's bottom margin and the first block's top margin.
          deferOffscreen &&
            "[&>[data-md-chunk]]:[content-visibility:auto] [&>[data-md-chunk]:first-child>:first-child]:mt-0 [&>[data-md-chunk]>:last-child]:mb-0",
        )}
      >
        <MarkdownPreviewPathContext.Provider value={path}>
          {markdown}
        </MarkdownPreviewPathContext.Provider>
      </div>
      {tocOpen && (
        <aside className="w-64 shrink-0">
          <MarkdownTableOfContents
            content={content}
            containerRef={rootRef}
            open={tocOpen}
            onClose={() => onTocOpenChange(false)}
          />
        </aside>
      )}
    </div>
  );
}

// Markdown / notebook / data-table / spreadsheet preview with find-in-file. The preview is React-owned
// DOM, so PreviewSearchBar highlights matches via the CSS Custom Highlight API
// (no node mutation). `contentVersion` = content string, so the match ranges
// recompute when the rendered document changes.
function PreviewWithSearch({
  content,
  path,
  kind,
  encoding = "utf-8",
  truncated,
  searchOpen,
  onSearchHandled,
  searchInputRef,
  scrollKey,
  scrollReady,
  tocOpen,
  onTocOpenChange,
  commentHint,
  commentLayer,
  deferOffscreen,
  renderedContent,
}: {
  renderedContent?: ReactNode;
  content: string;
  deferOffscreen?: boolean;
  /** Workspace path of the previewed file, for resolving relative links. */
  path: string | null;
  kind: "markdown" | "notebook" | "table" | "spreadsheet";
  /** How the server sent *content*; a data table or spreadsheet decodes base64. */
  encoding?: "utf-8" | "base64";
  truncated: boolean;
  searchOpen: boolean;
  onSearchHandled: () => void;
  searchInputRef: RefObject<HTMLInputElement | null>;
  /** Persist/restore the preview's scroll position under this cache key. */
  scrollKey: string | null;
  /** True once the file content backing the preview is present. */
  scrollReady: boolean;
  tocOpen: boolean;
  onTocOpenChange: (open: boolean) => void;
  /**
   * When present, shows a banner pointing users at the editor for commenting.
   * Used for large Markdown, whose preview is not commentable.
   */
  commentHint?: { conversationId: string; onSwitchToEdit: () => void };
  /** When present, Markdown text selections in the preview can be commented on. */
  commentLayer?: Omit<MarkdownPreviewCommentsProps, "rootRef" | "content">;
}) {
  const previewRef = useRef<HTMLDivElement>(null);
  // A spreadsheet reads its file before its table (the scroller) mounts.
  const [spreadsheetScroller, setSpreadsheetScroller] = useState(false);
  // The preview div (not the FileViewer content area) is the real scroller
  // here, so scroll persistence attaches to it directly.
  const handleScroll = useScrollRestore(
    previewRef,
    scrollKey,
    scrollReady && (kind !== "spreadsheet" || spreadsheetScroller),
  );
  // A table re-renders its rows on sort and filter without new content, so it
  // says when find must look again.
  const [tableRowsVersion, setTableRowsVersion] = useState(0);
  // New content (even emptied, with no rows left to report) also invalidates find.
  const tableSearchVersion = useMemo(
    () => [content, tableRowsVersion],
    [content, tableRowsVersion],
  );
  const handleTableRowsChange = useCallback(
    () => setTableRowsVersion((version) => version + 1),
    [],
  );
  const bar = (
    <PreviewSearchBar
      containerRef={previewRef}
      contentVersion={kind === "table" || kind === "spreadsheet" ? tableSearchVersion : content}
      open={searchOpen}
      onClose={onSearchHandled}
      inputRef={searchInputRef}
    />
  );
  const preview =
    kind === "spreadsheet" ? (
      <SpreadsheetPreview
        content={content}
        encoding={encoding}
        path={path ?? ""}
        truncated={truncated}
        rootRef={previewRef}
        onScroll={handleScroll}
        onRowsChange={handleTableRowsChange}
        onScrollerChange={setSpreadsheetScroller}
      />
    ) : kind === "table" ? (
      <DataTablePreview
        content={content}
        encoding={encoding}
        path={path ?? ""}
        truncated={truncated}
        rootRef={previewRef}
        onScroll={handleScroll}
        onRowsChange={handleTableRowsChange}
      />
    ) : kind === "notebook" ? (
      <NotebookPreview content={content} rootRef={previewRef} onScroll={handleScroll} />
    ) : (
      <MarkdownPreview
        content={content}
        path={path}
        rootRef={previewRef}
        onScroll={handleScroll}
        tocOpen={tocOpen}
        onTocOpenChange={onTocOpenChange}
        deferOffscreen={deferOffscreen}
        sourceOffsets={!!commentLayer && !truncated}
      />
    );
  // The find bar sits above the preview; a truncated preview also shows the
  // banner. The bar renders nothing when closed, so layout is unchanged then.
  return (
    <div className="flex h-full flex-col">
      {bar}
      {/* A spreadsheet can't show part of a file, and says so itself. */}
      {truncated && kind !== "spreadsheet" && <TruncatedBanner />}
      {/* A truncated file can't be edited (or commented on) in the editor
          either, so the hint would send the user to a dead end — suppress it. */}
      {commentHint && !truncated && (
        <PreviewCommentBanner
          conversationId={commentHint.conversationId}
          onSwitchToEdit={commentHint.onSwitchToEdit}
        />
      )}
      <div className="min-h-0 flex-1">
        {renderedContent ? (
          <div ref={previewRef} className="h-full overflow-auto p-6" onScroll={handleScroll}>
            {renderedContent}
          </div>
        ) : (
          preview
        )}
      </div>
      {kind === "markdown" && commentLayer && !truncated && !renderedContent && (
        <MarkdownPreviewComments {...commentLayer} rootRef={previewRef} content={content} />
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// ImageViewer — render an image file via a blob URL
// ---------------------------------------------------------------------------

// A subtle checkerboard so transparent regions of PNG/WebP/SVG are visible
// against either light or dark backgrounds.
const CHECKERBOARD_STYLE: React.CSSProperties = {
  backgroundImage:
    "linear-gradient(45deg, rgba(128,128,128,0.15) 25%, transparent 25%)," +
    "linear-gradient(-45deg, rgba(128,128,128,0.15) 25%, transparent 25%)," +
    "linear-gradient(45deg, transparent 75%, rgba(128,128,128,0.15) 75%)," +
    "linear-gradient(-45deg, transparent 75%, rgba(128,128,128,0.15) 75%)",
  backgroundSize: "16px 16px",
  backgroundPosition: "0 0, 0 8px, 8px -8px, -8px 0",
};

function ImageViewer({ data, path }: { data: FileContentResponse; path: string }) {
  const [url, setUrl] = useState<string | null>(null);
  const [errored, setErrored] = useState(false);
  const { open } = useLightbox();

  // Create the object URL in an effect and revoke it on cleanup so the blob is
  // released when the file changes or the viewer unmounts (avoids a leak).
  useEffect(() => {
    // A truncated image is a partial (corrupt) byte stream — mounting it would
    // flash a broken-image icon before onError fires. Skip the blob and go
    // straight to the error/banner UI.
    if (data.truncated) {
      setUrl(null);
      setErrored(true);
      return;
    }
    setErrored(false);
    const objectUrl = URL.createObjectURL(fileContentToBlob(data));
    setUrl(objectUrl);
    return () => URL.revokeObjectURL(objectUrl);
  }, [data]);

  const filename = path.split("/").pop() ?? path;

  const body = errored ? (
    <div className="flex items-center justify-center p-8 text-muted-foreground text-ui">
      {data.truncated
        ? "Image is too large to preview (truncated by the server)."
        : "Unable to render image."}
    </div>
  ) : (
    <div className="flex min-h-0 flex-1 items-center justify-center overflow-auto p-4">
      {url && (
        <img
          src={url}
          alt={filename}
          onError={() => setErrored(true)}
          onClick={() => open({ src: url, alt: filename })}
          className="max-h-full max-w-full cursor-zoom-in object-contain"
          style={CHECKERBOARD_STYLE}
          title="Click to zoom"
        />
      )}
    </div>
  );

  if (!data.truncated) return body;
  return (
    <div className="flex h-full flex-col">
      <TruncatedBanner />
      {body}
    </div>
  );
}

// ---------------------------------------------------------------------------
// CodeViewer — syntax-highlighted file body with interleaved comment threads
// ---------------------------------------------------------------------------

function ProjectMarkdownLink({
  href,
  children,
  node: _node,
  ...props
}: ComponentPropsWithoutRef<"a"> & { node?: unknown; "data-omnigent-file"?: string }) {
  const project = useContext(ProjectFileScopeContext);
  const target = props["data-omnigent-file"] ?? href;
  if (!target || (props["data-omnigent-file"] && !/^\/[^?#]*v1\/projects\//i.test(target)))
    return <span>{children}</span>;
  return (
    <WorkspaceFileLink
      {...props}
      data-omnigent-file={undefined}
      href={target}
      onClick={(event) => {
        if (!isViewerLinkActivation(event, event.currentTarget)) return;
        if (project?.onOpenLink?.(target)) {
          event.preventDefault();
          event.stopPropagation();
        }
      }}
    >
      {children}
    </WorkspaceFileLink>
  );
}

const ProjectMarkdown = lazy(() =>
  import("@/projectHome/FactoryTicketMarkdown").then((module) => ({
    default: module.TicketMarkdown,
  })),
);

export interface CodeViewerProps {
  position?: FilePosition;
  conversationId: string;
  path: string;
  fileQuery: ReturnType<typeof useFileContent>;
  onPdfTextLayerReady?: (page: number, element: HTMLElement) => void;
  comments: Comment[];
  /** Addressed comments are available for temporarily revealing a selected anchor. */
  addressedComments?: Comment[];
  /** Highlights the selection range in the code. */
  activeSelection: ActiveSelection | null;
  /**
   * Called when the user finishes a text selection or clicks a comment
   * indicator. Passes the absolute offsets and anchor text so the parent
   * can open the CommentsPanel.
   */
  onSetActiveSelection: (
    sel: { start_index: number; end_index: number; anchor_content: string } | null,
  ) => void;
  panelOpen: boolean;
  /** Stop media in a hidden rail without unmounting unsaved editor state. */
  mediaActive?: boolean;
  searchOpen: boolean;
  setSearchOpen: (open: boolean) => void;
  /**
   * Whether the viewer is the surface the user is working in, so Cmd+F opens
   * this file's find rather than the chat's. Unset means always.
   */
  ownsFindShortcut?: () => boolean;
  /**
   * Bumped by FileViewer on each Cmd+F. Forwarded to the Monaco editor so a
   * press with the find widget already open refocuses its input.
   */
  searchFocusNonce?: number;
  searchInputRef: RefObject<HTMLInputElement | null>;
  viewMode: "editor" | "preview" | "source" | "diff";
  /** FileViewer keeps this choice stable across autosaves for the current file. */
  markdownSourceFallback: boolean;
  /** Latched per file visit: Markdown above the comment limit renders chunked, with editable Source. */
  markdownOverCommentLimit?: boolean;
  /** Soft-wrap long lines in the Monaco editor; the Shiki source view always wraps. */
  wrapLines?: boolean;
  onDirtyChange?: (isDirty: boolean) => void;
  /**
   * Forwarded to the Monaco editor only — it reports its auto-save lifecycle so
   * FileViewer can render a status chip. The markdown editor carries its own
   * save status in its toolbar, so it doesn't use this.
   */
  onSaveStatusChange?: (status: SaveStatus) => void;
  /** Forwarded to MarkdownRichTextViewer → MarkdownCommentPlugin. */
  pendingBodyRef?: RefObject<string>;
  /** Whether the TOC panel is open (for markdown preview). */
  tocOpen?: boolean;
  /** Callback to toggle TOC panel. */
  onTocToggle?: () => void;
  /**
   * Switches a large markdown file to Source. When set, the large-file preview
   * (which skips Preview commenting) shows a banner pointing users there.
   */
  onRequestEditMode?: () => void;
  /** Whether the session's agent opens an attached workspace path. */
  attachToAgent?: boolean;
}

/** Download name for a chart file, e.g. ``"sales"`` for ``"charts/sales.vl.json"``. */
function chartDownloadName(path: string): string {
  const name = path.split("/").pop() ?? path;
  return name.replace(/\.(vl|vega-lite)\.json$/i, "") || "chart";
}

export function CodeViewer(props: CodeViewerProps) {
  const projectFile = useProjectFileScope(props.conversationId);
  // Project files carry their level in the scope; a session lookup would miss them.
  return projectFile ? (
    <CodeViewerBody
      {...props}
      canEdit={isEditorLevel(projectFile.level)}
      canComment={canCommentLevel(projectFile.level)}
    />
  ) : (
    <SessionCodeViewer {...props} />
  );
}

function SessionCodeViewer(props: CodeViewerProps) {
  const canEdit = useCanEdit(props.conversationId);
  const canComment = useCanComment(props.conversationId);
  return <CodeViewerBody {...props} canEdit={canEdit} canComment={canComment} />;
}

function CodeViewerBody({
  canEdit,
  canComment,
  onPdfTextLayerReady,
  position,
  conversationId,
  path,
  fileQuery,
  comments,
  addressedComments = EMPTY_COMMENTS,
  activeSelection,
  onSetActiveSelection,
  panelOpen,
  mediaActive = panelOpen,
  searchOpen,
  setSearchOpen,
  ownsFindShortcut,
  searchFocusNonce,
  searchInputRef,
  viewMode,
  markdownSourceFallback,
  markdownOverCommentLimit,
  wrapLines = false,
  onDirtyChange,
  onSaveStatusChange,
  pendingBodyRef,
  tocOpen = false,
  onTocToggle,
  onRequestEditMode,
  attachToAgent = false,
}: CodeViewerProps & { canEdit: boolean; canComment: boolean }) {
  const projectFile = useProjectFileScope(conversationId);
  const projectPdf = useMemo(
    () =>
      projectFile && fileQuery.data && isPdfFile(path, fileQuery.data.content_type)
        ? fileContentToBlob(fileQuery.data)
        : null,
    [projectFile, fileQuery.data, path],
  );
  const projectMedia = useMemo(
    () =>
      projectFile &&
      fileQuery.data &&
      !fileQuery.isError &&
      isVideoFile(path, fileQuery.data.content_type)
        ? fileContentToBlob(fileQuery.data)
        : null,
    [projectFile, fileQuery.data, fileQuery.isError, path],
  );
  const [projectVideoUrl, setProjectVideoUrl] = useState<string | null>(null);
  useEffect(() => {
    if (!projectMedia) {
      setProjectVideoUrl(null);
      return;
    }
    const url = URL.createObjectURL(projectMedia);
    setProjectVideoUrl(url);
    return () => URL.revokeObjectURL(url);
  }, [projectMedia]);
  const activeCommentId = activeSelection?.comment_id;
  const previewComments = useMemo(
    () => [...comments, ...addressedComments.filter((c) => c.id === activeCommentId)],
    [comments, addressedComments, activeCommentId],
  );

  const [tokenLines, setTokenLines] = useState<ThemedToken[][] | null>(null);

  // Find-in-file state — hooks must appear before early returns.
  const [searchQuery, setSearchQuery] = useState("");
  const [currentMatchIdx, setCurrentMatchIdx] = useState(0);
  const matchLineRefs = useRef<Map<number, HTMLDivElement>>(new Map());

  // Floating "Add Comment" button state — viewport coordinates.
  const [selectionAnchor, setSelectionAnchor] = useState<{
    x: number;
    y: number;
    start_index: number;
    end_index: number;
    anchor_content: string;
  } | null>(null);

  const codeContainerRef = useRef<HTMLDivElement>(null);
  // Set to true by Cmd/Ctrl+A so the copy handler can write raw content
  // (preserving newlines and excluding gutter line numbers).
  const selectAllPendingRef = useRef(false);
  // Stable refs so the mouseup handler can access current values without
  // being recreated on every change (avoids stale closure bugs).
  const commentsRef = useRef(comments);
  useEffect(() => {
    commentsRef.current = comments;
  }, [comments]);
  const onSetActiveSelectionRef = useRef(onSetActiveSelection);
  useEffect(() => {
    onSetActiveSelectionRef.current = onSetActiveSelection;
  }, [onSetActiveSelection]);
  const canCommentRef = useRef(canComment);
  useEffect(() => {
    canCommentRef.current = canComment;
  }, [canComment]);
  useEffect(() => {
    if (!canComment) setSelectionAnchor(null);
  }, [canComment]);

  const content = fileQuery.data?.content ?? "";
  // Server returns only a prefix for very large files. Editing + saving a
  // truncated buffer would overwrite the rest of the real file, so editors
  // must drop to read-only when this is set.
  const truncated = fileQuery.data?.truncated ?? false;
  const lang = detectLang(path);
  // Preview is chunked and not commentable above the comment limit, even when the
  // rich editor still opens the file (up to 1 MiB).
  const largeMarkdownPreview = useMemo(
    () =>
      markdownSourceFallback ||
      (markdownOverCommentLimit ?? isMarkdownTooLargeForCommentablePreview(lang, content)),
    [markdownSourceFallback, markdownOverCommentLimit, lang, content],
  );
  // Large Markdown edits in the virtualized code editor and shares its save/permission rules.
  // Markdown above the comment limit has an editable Monaco source, even when the rich
  // editor still opens it; smaller Markdown keeps its read-only highlighted source.
  const showMonaco =
    !projectFile && viewMode !== "preview" && (largeMarkdownPreview || lang !== "markdown");
  // HTML, markdown, and notebook previews render through their own surfaces and
  // never read the Shiki tokens, so skipping them avoids a wasted full-file pass.
  const isHtmlPreview = viewMode === "preview" && lang === "html";
  const isMarkdownOrNotebookPreview =
    viewMode === "preview" && (lang === "markdown" || isNotebookPath(path));
  const isDataTablePreview = viewMode === "preview" && isDataTablePath(path);
  // Excel and Parquet have no text to show, so they open on the table in every mode but diff.
  const isSpreadsheetPreview = viewMode !== "diff" && isSpreadsheetPath(path);
  // FileViewer offers preview for chart files only while the chart feature is on.
  const isChartPreview = viewMode === "preview" && isVegaLitePath(path);
  const isDrawioPreview = viewMode === "preview" && isDrawioPath(path);
  const isRenderedPreview =
    isHtmlPreview ||
    isDrawioPreview ||
    isMarkdownOrNotebookPreview ||
    isDataTablePreview ||
    isSpreadsheetPreview ||
    isChartPreview;
  // Only the Shiki DOM path needs the per-line split; skip it for Monaco and
  // rendered previews, which never render these lines.
  const rawLines = useMemo(
    () => (showMonaco || isRenderedPreview ? [] : content.split("\n")),
    [content, showMonaco, isRenderedPreview],
  );

  // The cited line (or range) highlighted in the Shiki view, clamped to the file.
  const citedLines = position
    ? {
        start: Math.min(Math.max(1, position.line), rawLines.length),
        end: Math.min(Math.max(position.line, position.endLine ?? position.line), rawLines.length),
      }
    : null;

  const revealedPositionRef = useRef<FilePosition | undefined>(undefined);
  useEffect(() => {
    if (
      !position ||
      !isFilePositionPending(position) ||
      showMonaco ||
      viewMode !== "source" ||
      fileQuery.data === undefined
    )
      return;
    if (revealedPositionRef.current === position) return;
    const index = Math.min(Math.max(1, position.line), rawLines.length) - 1;
    const line = matchLineRefs.current.get(index);
    if (!line) return;
    line.scrollIntoView({ block: "center" });
    revealedPositionRef.current = position;
  }, [position, showMonaco, viewMode, fileQuery.data, rawLines]);

  // "Attach to agent" delivers a "[Attached: path:start-end]" marker the
  // composer reads - FileViewer passes ``attachToAgent`` only for sessions
  // whose agent opens that path (same gate as the "@"-mention feature).
  // Attaching feeds the agent, so comment-only collaborators don't get it.
  // ``!!path`` mirrors the Monaco hook's guard: without it an empty path would
  // emit a malformed ``[Attached: :start-end]`` marker. ``path`` is typed
  // non-optional here, but the guard keeps the two surfaces in lockstep.
  const canAttachToAgent = canEdit && !!path && attachToAgent;

  // Kick off Shiki highlighting whenever content or language changes.
  useEffect(() => {
    if (showMonaco) return; // Monaco does its own highlighting.
    if (viewMode === "editor" && lang === "markdown") return;
    if (isRenderedPreview) {
      // Drop stale tokens so a later switch to source view can't briefly render
      // the previous file's highlighted text.
      setTokenLines(null);
      return;
    }
    let cancelled = false;
    setTokenLines(null);
    if (!content) return;
    const cached = highlightCode(content, lang as BundledLanguage, (result) => {
      if (!cancelled) setTokenLines(result.tokens);
    });
    if (cached) setTokenLines(cached.tokens);
    return () => {
      cancelled = true;
    };
  }, [content, lang, viewMode, showMonaco, isRenderedPreview]);

  // Scroll to the line containing the active selection when it changes
  // (e.g. user clicked a comment in the panel).
  useEffect(() => {
    if (activeSelection == null) return;
    const lineNum = indexToLine(activeSelection.start_index, rawLines);
    matchLineRefs.current.get(lineNum - 1)?.scrollIntoView({ block: "center", behavior: "smooth" });
  }, [activeSelection]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    setCurrentMatchIdx(0);
  }, [searchQuery]);
  useEffect(() => {
    if (!searchOpen) setSearchQuery("");
  }, [searchOpen]);

  // Scroll the current search match into view.
  useEffect(() => {
    if (!searchQuery.trim()) return;
    const matches = rawLines
      .map((line, i) => (line.toLowerCase().includes(searchQuery.toLowerCase()) ? i : -1))
      .filter((i) => i !== -1);
    if (matches.length === 0) return;
    const idx = matches[currentMatchIdx % matches.length];
    matchLineRefs.current.get(idx)?.scrollIntoView({ block: "center", behavior: "smooth" });
  }, [searchQuery, currentMatchIdx]); // eslint-disable-line react-hooks/exhaustive-deps

  const isMarkdownEditor =
    !projectFile && viewMode === "editor" && lang === "markdown" && !markdownSourceFallback;

  // Markdown editor mode has its own find bar (MarkdownSearchBar), driven by the
  // shared `searchOpen` toggle. Cmd+F opens it and Escape closes it; the bar
  // also handles Escape while its input is focused, but this covers the case
  // where focus is in the editor body.
  useEffect(() => {
    if (!panelOpen || !isMarkdownEditor) return;
    const handler = (e: KeyboardEvent) => {
      if (hasCommandModifier(e) && e.key === "f") {
        if (ownsFindShortcut && !ownsFindShortcut()) return;
        e.preventDefault();
        setSearchOpen(true);
        setTimeout(() => searchInputRef.current?.focus(), 0);
      } else if (e.key === "Escape" && searchOpen) {
        e.preventDefault();
        setSearchOpen(false);
      }
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, [panelOpen, isMarkdownEditor, searchOpen, setSearchOpen, searchInputRef, ownsFindShortcut]);

  // Open search on Cmd+F / Ctrl+F in the Shiki source view.
  useEffect(() => {
    // Skip in Monaco mode (Monaco owns Cmd+F) and markdown editor mode (handled
    // above with its own find bar). A chart or a drawn diagram has no text to find.
    if (!panelOpen || isMarkdownEditor || showMonaco || isChartPreview || isDrawioPreview) return;
    const handler = (e: KeyboardEvent) => {
      if (hasCommandModifier(e) && e.key === "f") {
        // Beside the chat, Cmd+F belongs to whichever surface the user is in.
        if (ownsFindShortcut && !ownsFindShortcut()) return;
        e.preventDefault();
        setSearchOpen(true);
        setTimeout(() => searchInputRef.current?.focus(), 0);
      } else if ((e.metaKey || e.ctrlKey) && e.key === "a") {
        const container = codeContainerRef.current;
        if (!container) return;
        // Don't intercept when an input or textarea has focus (let the browser handle it).
        const active = document.activeElement;
        if (active instanceof HTMLInputElement || active instanceof HTMLTextAreaElement) return;
        e.preventDefault();
        const selection = window.getSelection();
        if (!selection) return;
        const range = document.createRange();
        range.selectNodeContents(container);
        selection.removeAllRanges();
        selection.addRange(range);
        selectAllPendingRef.current = true;
      } else if (e.key === "Escape" && searchOpen) {
        e.preventDefault();
        setSearchOpen(false);
        setSearchQuery("");
      }
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, [
    panelOpen,
    isMarkdownEditor,
    showMonaco,
    isChartPreview,
    isDrawioPreview,
    searchOpen,
    setSearchOpen,
    searchInputRef,
    ownsFindShortcut,
  ]);

  // In Monaco mode the custom search bar isn't rendered; the editor mirrors its
  // native find widget to `searchOpen` (open when set, close when cleared). This
  // resets the flag when find is closed from within Monaco (Escape or the
  // widget's ✕) so the toolbar toggle stays in sync with the visible widget.
  const handleSearchHandled = useCallback(() => setSearchOpen(false), [setSearchOpen]);

  // Show "Add Comment" button after the user finishes a text selection
  // within the code container. A plain click (collapsed selection) clears
  // the active comment highlight unless the user clicked a comment gutter icon.
  useEffect(() => {
    const container = codeContainerRef.current;
    if (!container) return;
    const handleMouseUp = (e: MouseEvent) => {
      const sel = window.getSelection();
      if (!sel || sel.rangeCount === 0) return;
      const range = sel.getRangeAt(0);

      if (sel.isCollapsed) {
        // Plain click — gutter onClick handles its own comments; skip here.
        if ((e.target as Element).closest("[data-gutter-comment]")) return;
        // Check if the caret landed inside a comment range.
        if (container.contains(range.commonAncestorContainer)) {
          const offsets = getSelectionOffsets(range, container, rawLines);
          if (offsets) {
            const clicked = commentsRef.current.find(
              (c) => c.start_index <= offsets.start_index && offsets.start_index < c.end_index,
            );
            if (clicked) {
              onSetActiveSelectionRef.current({
                start_index: clicked.start_index,
                end_index: clicked.end_index,
                anchor_content: clicked.anchor_content ?? "",
              });
              return;
            }
          }
        }
        onSetActiveSelectionRef.current(null);
        return;
      }

      // Non-collapsed selection — show the "Add Comment" button.
      if (!canCommentRef.current) return;
      if (!container.contains(range.commonAncestorContainer)) return;
      const anchor_content = sel.toString();
      if (!anchor_content.trim()) return;
      const offsets = getSelectionOffsets(range, container, rawLines);
      if (!offsets) return;
      // Use the first client rect so multi-line selections anchor to the
      // start of the selection rather than the bounding box of all lines.
      const firstRect = range.getClientRects()[0] ?? range.getBoundingClientRect();
      // Left-align with the selection start, but never inside the gutter.
      const containerLeft = container.getBoundingClientRect().left;
      setSelectionAnchor({
        x: Math.max(firstRect.left, containerLeft + GUTTER_WIDTH),
        y: firstRect.top - 6,
        ...offsets,
        anchor_content,
      });
    };
    container.addEventListener("mouseup", handleMouseUp);
    return () => container.removeEventListener("mouseup", handleMouseUp);
  }, [rawLines, viewMode]);

  // Dismiss the floating buttons on any mousedown outside of them, or on any
  // scroll. Both the "Add comment" and "Attach to agent" buttons must be
  // exempted from the mousedown dismiss — otherwise a click on "Attach to
  // agent" clears the anchor and unmounts the portal before its own onClick
  // runs. The buttons are ``position: fixed`` at captured viewport coords, so
  // a scroll leaves them hovering over unrelated lines while the anchor's
  // char offsets still point at the original selection; clear on scroll
  // (capture phase, since scroll doesn't bubble) so a stale span can't be
  // attached. Monaco does the equivalent via ``onDidScrollChange``.
  useEffect(() => {
    const handleMouseDown = (e: MouseEvent) => {
      if (!(e.target as HTMLElement).closest("[data-add-comment-btn], [data-attach-agent-btn]")) {
        setSelectionAnchor(null);
      }
    };
    const handleScroll = () => setSelectionAnchor(null);
    document.addEventListener("mousedown", handleMouseDown);
    window.addEventListener("scroll", handleScroll, true);
    return () => {
      document.removeEventListener("mousedown", handleMouseDown);
      window.removeEventListener("scroll", handleScroll, true);
    };
  }, []);

  // Switching renderer (Shiki↔Monaco), view mode (preview↔editor), or file
  // invalidates the captured viewport coords + char offsets, so drop the
  // floating buttons rather than re-render them at a stale position.
  useEffect(() => {
    setSelectionAnchor(null);
  }, [showMonaco, viewMode, path]);

  // When Cmd/Ctrl+A selected the entire container, intercept the copy event
  // and write the raw file content so line numbers and flex-layout artifacts
  // are excluded and newlines are preserved exactly.
  useEffect(() => {
    const handleCopy = (e: ClipboardEvent) => {
      if (!selectAllPendingRef.current) return;
      selectAllPendingRef.current = false;
      e.preventDefault();
      e.clipboardData?.setData("text/plain", content);
    };
    // Clear the flag on any mousedown so a manual selection won't accidentally
    // trigger the raw-content override.
    const clearFlag = () => {
      selectAllPendingRef.current = false;
    };
    document.addEventListener("copy", handleCopy);
    document.addEventListener("mousedown", clearFlag);
    return () => {
      document.removeEventListener("copy", handleCopy);
      document.removeEventListener("mousedown", clearFlag);
    };
  }, [content]);

  if (projectFile && fileQuery.isError)
    return (
      <div role="alert">
        {fileQuery.error instanceof Error ? fileQuery.error.message : String(fileQuery.error)}
        <Button
          variant="outline"
          disabled={fileQuery.isFetching}
          onClick={() => void fileQuery.refetch()}
        >
          Retry preview
        </Button>
      </div>
    );
  if (projectFile && isVideoFile(path, fileQuery.data?.content_type))
    return projectVideoUrl && mediaActive ? (
      <video
        src={projectVideoUrl}
        controls
        aria-label={projectFile.file.title || path}
        className="max-h-full max-w-full"
      />
    ) : null;
  if (isVideoFile(path, fileQuery.data?.content_type)) {
    if (!mediaActive) return null;
    return (
      <div className="flex h-full items-center justify-center overflow-auto p-4">
        <VideoPlayer
          conversationId={conversationId}
          path={path}
          title={path.split("/").pop() ?? path}
        />
      </div>
    );
  }
  if (fileQuery.isLoading) {
    return (
      <div className="flex items-center justify-center p-8 text-muted-foreground text-ui">
        Loading…
      </div>
    );
  }
  // A failed refresh keeps the loaded content (and any unsaved edits) on screen.
  if (fileQuery.isLoadingError) {
    return (
      <div className="p-8 text-destructive text-ui">
        Error loading file:{" "}
        {fileQuery.error instanceof Error ? fileQuery.error.message : String(fileQuery.error)}
      </div>
    );
  }
  if (fileQuery.data && isImageFile(path, fileQuery.data.content_type)) {
    return <ImageViewer data={fileQuery.data} path={projectFile?.file.title || path} />;
  }
  if (fileQuery.data && isPdfFile(path, fileQuery.data.content_type)) {
    return (
      <Suspense
        fallback={
          <div className="flex items-center justify-center p-8 text-muted-foreground text-ui">
            Loading…
          </div>
        }
      >
        {projectPdf ? (
          <ProjectPdfViewer
            data={projectPdf}
            selectionActionContainer={projectFile?.portalContainer}
            onTextLayerReady={onPdfTextLayerReady}
            canComment={canComment}
            comments={previewComments}
            activeSelection={activeSelection}
            onSetActiveSelection={canComment ? onSetActiveSelection : undefined}
          />
        ) : (
          <PdfViewer
            data={fileQuery.data}
            conversationId={conversationId}
            comments={previewComments}
            activeSelection={activeSelection}
            onSetActiveSelection={onSetActiveSelection}
          />
        )}
      </Suspense>
    );
  }
  if (fileQuery.data && isModelFile(path, fileQuery.data.content_type)) {
    return (
      <Suspense
        fallback={
          <div className="flex items-center justify-center p-8 text-muted-foreground text-ui">
            Loading 3D preview…
          </div>
        }
      >
        <ModelViewer data={fileQuery.data} path={path} conversationId={conversationId} />
      </Suspense>
    );
  }
  // Project binary bytes are held in a Blob, not the table decoder's base64 string.
  if (projectFile && isDataTablePreview && fileQuery.data?.encoding === "base64") {
    return (
      <div className="flex items-center justify-center p-8 text-muted-foreground text-ui">
        Preview not available for binary files.
      </div>
    );
  }
  // Before the binary notice: a data file in another encoding, or a workbook or
  // Parquet file, usually arrives as base64 (but may arrive as UTF-8 text).
  if (isSpreadsheetPreview && fileQuery.data) {
    return (
      <PreviewWithSearch
        key={`${conversationId}:${path}`}
        content={content}
        path={path}
        kind="spreadsheet"
        encoding={fileQuery.data.encoding}
        truncated={truncated}
        searchOpen={searchOpen}
        onSearchHandled={handleSearchHandled}
        searchInputRef={searchInputRef}
        scrollKey={conversationId && path ? `viewer-preview:${conversationId}:${path}` : null}
        scrollReady
        tocOpen={false}
        onTocOpenChange={() => {}}
      />
    );
  }
  if (isDataTablePreview && fileQuery.data) {
    return (
      <PreviewWithSearch
        key={`${conversationId}:${path}`}
        content={fileQuery.data.tableContent ?? content}
        path={path}
        kind="table"
        encoding={fileQuery.data.tableContent === undefined ? fileQuery.data.encoding : "base64"}
        truncated={truncated}
        searchOpen={searchOpen}
        onSearchHandled={handleSearchHandled}
        searchInputRef={searchInputRef}
        scrollKey={conversationId && path ? `viewer-preview:${conversationId}:${path}` : null}
        scrollReady
        tocOpen={false}
        onTocOpenChange={() => {}}
      />
    );
  }
  if (fileQuery.data?.encoding === "base64" || isBinaryPath(path)) {
    return (
      <div className="flex items-center justify-center p-8 text-muted-foreground text-ui">
        Preview not available for binary files.
      </div>
    );
  }

  if (isMarkdownEditor) {
    return (
      <MarkdownRichTextViewer
        content={content}
        conversationId={conversationId}
        path={path}
        // Cached content counts: a failed refresh must not leave the previous
        // file's editor mounted (and saving) under this path.
        isSettled={fileQuery.data !== undefined}
        truncated={truncated}
        onDirtyChange={onDirtyChange}
        comments={projectFile ? previewComments : comments}
        activeSelection={activeSelection}
        onSetActiveSelection={onSetActiveSelection}
        pendingBodyRef={pendingBodyRef}
        searchOpen={searchOpen}
        onSearchHandled={handleSearchHandled}
        searchInputRef={searchInputRef}
      />
    );
  }

  // HTML preview gets its own comment-enabled viewer (selection capture +
  // highlights relayed over a bridge into the still-sandboxed iframe), so it
  // owns the truncated banner internally.
  if (isHtmlPreview) {
    return (
      <HtmlCommentViewer
        // A different file, or the same path in another conversation, starts at 100% zoom.
        key={`${conversationId}:${path}`}
        conversationId={conversationId}
        scrollKey={conversationId && path ? `html-preview:${conversationId}:${path}` : null}
        content={content}
        truncated={truncated}
        comments={previewComments}
        activeSelection={activeSelection}
        onSetActiveSelection={onSetActiveSelection}
        selectionActionContainer={projectFile?.portalContainer}
      />
    );
  }

  if (isChartPreview) {
    return (
      <div data-preview-scroll className="h-full overflow-auto px-6 py-4">
        {truncated ? (
          <p className="text-muted-foreground text-ui">
            This file is too large to draw as a chart. View its source instead.
          </p>
        ) : (
          <VegaLiteChart spec={content} filename={chartDownloadName(path)} />
        )}
      </div>
    );
  }

  if (isDrawioPreview) {
    return truncated ? (
      <p className="px-6 py-4 text-muted-foreground text-ui">
        This file is too large to draw as a diagram. View its source instead.
      </p>
    ) : (
      // A different file starts from its own first page rather than the last file's drawing.
      <DrawioPreview key={`${conversationId}:${path}`} content={content} path={path} />
    );
  }

  if (isMarkdownOrNotebookPreview) {
    const isNotebook = isNotebookPath(path);
    return (
      <PreviewWithSearch
        content={content}
        path={path}
        kind={isNotebook ? "notebook" : "markdown"}
        truncated={truncated}
        searchOpen={searchOpen}
        onSearchHandled={handleSearchHandled}
        searchInputRef={searchInputRef}
        scrollKey={conversationId && path ? `viewer-preview:${conversationId}:${path}` : null}
        scrollReady={fileQuery.data !== undefined}
        tocOpen={tocOpen}
        onTocOpenChange={(open) => !open && onTocToggle?.()}
        deferOffscreen={largeMarkdownPreview}
        renderedContent={
          projectFile ? (
            <Suspense fallback={<p>Loading Markdown…</p>}>
              <div
                data-project-document={projectFile.projectId}
                data-project-file={projectFile.file.id}
              >
                <ProjectMarkdown linkComponent={ProjectMarkdownLink}>{content}</ProjectMarkdown>
              </div>
            </Suspense>
          ) : undefined
        }
        commentHint={
          !projectFile && !isNotebook && largeMarkdownPreview && onRequestEditMode
            ? { conversationId, onSwitchToEdit: onRequestEditMode }
            : undefined
        }
        commentLayer={
          !projectFile && !isNotebook && !largeMarkdownPreview
            ? {
                conversationId,
                comments: previewComments,
                activeSelection,
                onSetActiveSelection,
                pendingBodyRef,
              }
            : undefined
        }
      />
    );
  }

  if (showMonaco) {
    return (
      <Suspense
        fallback={
          <div className="flex items-center justify-center p-8 text-muted-foreground text-ui">
            Loading…
          </div>
        }
      >
        <MonacoCodeEditor
          position={position}
          content={content}
          conversationId={conversationId}
          path={path}
          isSettled={fileQuery.data !== undefined}
          truncated={truncated}
          largeMarkdown={markdownSourceFallback}
          wrapLines={wrapLines}
          onDirtyChange={onDirtyChange}
          onSaveStatusChange={onSaveStatusChange}
          searchOpen={searchOpen}
          searchFocusNonce={searchFocusNonce}
          onSearchHandled={handleSearchHandled}
          comments={comments}
          activeSelection={activeSelection}
          onSetActiveSelection={onSetActiveSelection}
          pendingBodyRef={pendingBodyRef}
          attachToAgent={attachToAgent}
        />
      </Suspense>
    );
  }

  // Compute matches for the current search query.
  const matches = searchQuery.trim()
    ? rawLines
        .map((line, i) => (line.toLowerCase().includes(searchQuery.toLowerCase()) ? i : -1))
        .filter((i) => i !== -1)
    : [];
  const safeMatchIdx = matches.length > 0 ? currentMatchIdx % matches.length : 0;

  // Build a map: line number → first comment starting on that line.
  const commentByLine = new Map<number, Comment>();
  for (const c of comments) {
    const ln = indexToLine(c.start_index, rawLines);
    if (!commentByLine.has(ln)) commentByLine.set(ln, c);
  }

  // Precompute absolute start offset of each line for character-level highlighting.
  const lineStarts: number[] = [];
  {
    let off = 0;
    for (const l of rawLines) {
      lineStarts.push(off);
      off += l.length + 1;
    }
  }

  return (
    <>
      {/* Read-only source view (e.g. markdown source) can also be truncated. */}
      {truncated && <TruncatedBanner />}
      {/* Find-in-file search bar */}
      {searchOpen && (
        <div className="sticky top-0 z-10 flex items-center gap-2 border-b border-border bg-card/90 px-3 py-1.5 backdrop-blur">
          <SearchIcon className="size-3.5 shrink-0 text-muted-foreground" />
          <input
            ref={searchInputRef}
            type="text"
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            onKeyDown={(e) => {
              // IME composition keys (CJK input) confirm text, not find.
              if (isImeCompositionKeyEvent(e)) return;
              if (e.key === "Enter" && matches.length > 0) {
                e.preventDefault();
                if (e.shiftKey) {
                  setCurrentMatchIdx((i) => (i - 1 + matches.length) % matches.length);
                } else {
                  setCurrentMatchIdx((i) => (i + 1) % matches.length);
                }
              }
            }}
            placeholder="Find…"
            className="min-w-0 flex-1 bg-transparent text-sm outline-none"
          />
          <span className="shrink-0 text-sm text-muted-foreground">
            {searchQuery.trim()
              ? matches.length > 0
                ? `${safeMatchIdx + 1} / ${matches.length}`
                : "No results"
              : ""}
          </span>
          <button
            type="button"
            aria-label="Previous match"
            className="rounded p-0.5 text-muted-foreground hover:bg-muted disabled:opacity-40"
            disabled={matches.length === 0}
            onClick={() => setCurrentMatchIdx((i) => (i - 1 + matches.length) % matches.length)}
          >
            <ChevronUpIcon className="size-3.5" />
          </button>
          <button
            type="button"
            aria-label="Next match"
            className="rounded p-0.5 text-muted-foreground hover:bg-muted disabled:opacity-40"
            disabled={matches.length === 0}
            onClick={() => setCurrentMatchIdx((i) => (i + 1) % matches.length)}
          >
            <ChevronDownIcon className="size-3.5" />
          </button>
          <button
            type="button"
            aria-label="Close search"
            className="rounded p-0.5 text-muted-foreground hover:bg-muted"
            onClick={() => {
              setSearchOpen(false);
              setSearchQuery("");
            }}
          >
            <XIcon className="size-3.5" />
          </button>
        </div>
      )}

      {/* GitHub Light/Dark backgrounds match the shiki themes used by highlightCode */}
      <div ref={codeContainerRef} className="font-mono text-sm bg-white dark:bg-[#0d1117]">
        {rawLines.map((rawLine, idx) => {
          const lineNum = idx + 1;
          const isMatchLine =
            searchQuery.trim() !== "" &&
            rawLines[idx].toLowerCase().includes(searchQuery.toLowerCase());
          const isCurrentMatch = isMatchLine && matches[safeMatchIdx] === idx;
          const commentOnLine = commentByLine.get(lineNum);
          const lineAbsStart = lineStarts[idx] ?? 0;
          const overlapsSelection = (start: number, end: number) =>
            start <= lineAbsStart + rawLine.length && end > lineAbsStart;
          const isActiveRange =
            activeSelection != null &&
            overlapsSelection(activeSelection.start_index, activeSelection.end_index);
          const tokens = tokenLines?.[idx] ?? null;

          // Column offsets within this line for character-level highlight overlay.
          const selStartCol = isActiveRange
            ? Math.max(0, activeSelection!.start_index - lineAbsStart)
            : 0;
          const selEndCol = isActiveRange
            ? Math.min(rawLine.length, activeSelection!.end_index - lineAbsStart)
            : 0;

          // Per-comment overlays for this line (shown whenever comments exist).
          const commentOverlays = comments
            .filter((c) => overlapsSelection(c.start_index, c.end_index))
            .map((c) => ({
              id: c.id,
              startCol: Math.max(0, c.start_index - lineAbsStart),
              endCol: Math.min(rawLine.length, c.end_index - lineAbsStart),
              isSelected:
                activeSelection?.start_index === c.start_index &&
                activeSelection?.end_index === c.end_index,
            }))
            .filter((o) => o.endCol > o.startCol);
          const hasAnyHighlight = commentOverlays.length > 0 || isActiveRange;

          return (
            <div
              key={lineNum}
              ref={(el) => {
                if (el) matchLineRefs.current.set(idx, el);
                else matchLineRefs.current.delete(idx);
              }}
              className={cn(
                (isCurrentMatch ||
                  (citedLines && lineNum >= citedLines.start && lineNum <= citedLines.end)) &&
                  "bg-yellow-200/40 dark:bg-yellow-700/30",
              )}
            >
              <div className="flex items-stretch">
                {/* Gutter — line number; MessageCircleIcon when a comment starts here */}
                <div
                  data-gutter-comment={commentOnLine ? true : undefined}
                  className={cn(
                    "relative w-12 shrink-0 select-none border-r border-border text-sm",
                    "flex items-center justify-end px-2 py-0.5 leading-5",
                    commentOnLine
                      ? "cursor-pointer text-yellow-500 dark:text-yellow-400 hover:bg-muted/60"
                      : "text-muted-foreground/50",
                    hasAnyHighlight && "bg-yellow-500/10 dark:bg-yellow-400/15",
                  )}
                  onClick={() => {
                    if (commentOnLine) {
                      onSetActiveSelection({
                        start_index: commentOnLine.start_index,
                        end_index: commentOnLine.end_index,
                        anchor_content: commentOnLine.anchor_content ?? "",
                      });
                    }
                  }}
                >
                  <span>{lineNum}</span>
                </div>

                {/* Line content — data-line attribute used for offset computation */}
                <div
                  data-line={lineNum}
                  className="relative flex-1 overflow-hidden whitespace-pre-wrap break-all pl-3 py-0.5 leading-5"
                >
                  {/* Character-level highlight overlays (monospace: 1ch per character).
                      All comments show a dim base color; the active selection/comment
                      is rendered on top in a stronger color.
                      Known limitation: `ch` equals the advance width of "0" in the
                      font, so tabs, wide Unicode, and proportional glyphs can cause
                      slight misalignment with the actual text. Acceptable for v1. */}
                  {commentOverlays.map((o) => (
                    <span
                      key={o.id}
                      aria-hidden
                      className={cn(
                        "absolute inset-y-0 pointer-events-none",
                        o.isSelected
                          ? "bg-yellow-400/25 dark:bg-yellow-400/25"
                          : "bg-yellow-200/40 dark:bg-yellow-400/20",
                      )}
                      style={{
                        left: `calc(0.75rem + ${o.startCol}ch)`,
                        width: `${o.endCol - o.startCol}ch`,
                      }}
                    />
                  ))}
                  {/* New selection (not yet saved as a comment) gets the active color. */}
                  {isActiveRange &&
                    selEndCol > selStartCol &&
                    !comments.some(
                      (c) =>
                        c.start_index === activeSelection!.start_index &&
                        c.end_index === activeSelection!.end_index,
                    ) && (
                      <span
                        aria-hidden
                        className="absolute inset-y-0 bg-yellow-400/25 dark:bg-yellow-400/25 pointer-events-none"
                        style={{
                          left: `calc(0.75rem + ${selStartCol}ch)`,
                          width: `${selEndCol - selStartCol}ch`,
                        }}
                      />
                    )}
                  {tokens !== null
                    ? renderLineTokens(tokens, isMatchLine ? searchQuery : "", isCurrentMatch)
                    : rawLine}
                </div>
              </div>
            </div>
          );
        })}
      </div>

      {/* Floating selection actions — rendered into document.body so that
          CSS transforms on ancestor elements don't break fixed positioning. */}
      {selectionAnchor &&
        createPortal(
          <div
            className="fixed z-50 flex items-center gap-1"
            style={{
              // Clamp so the (one- or two-) button group can't clip off the
              // right edge near the viewport boundary. Width is an estimate of
              // the rendered buttons ("Add comment" ≈ 130px, + "Attach to
              // agent" ≈ 150px).
              left: Math.min(
                selectionAnchor.x,
                Math.max(8, window.innerWidth - (canAttachToAgent ? 288 : 138)),
              ),
              top: selectionAnchor.y,
              transform: "translateY(-100%)",
            }}
          >
            <button
              data-add-comment-btn
              type="button"
              className={ADD_COMMENT_BUTTON_CLASS_NAME}
              onClick={() => {
                onSetActiveSelection({
                  start_index: selectionAnchor.start_index,
                  end_index: selectionAnchor.end_index,
                  anchor_content: selectionAnchor.anchor_content,
                });
                setSelectionAnchor(null);
                window.getSelection()?.removeAllRanges();
              }}
            >
              <MessageSquarePlusIcon className="size-3.5" />
              Add comment
            </button>
            {canAttachToAgent && (
              <button
                data-attach-agent-btn
                type="button"
                className={ADD_COMMENT_BUTTON_CLASS_NAME}
                onClick={() => {
                  // Convert the selection's char offsets to a 1-based inclusive
                  // line span. ``end_index`` is exclusive, so step back one char
                  // (clamped) before mapping so a trailing newline doesn't bleed
                  // into the next line.
                  const startLine = indexToLine(selectionAnchor.start_index, rawLines);
                  const endLine = indexToLine(
                    Math.max(selectionAnchor.start_index, selectionAnchor.end_index - 1),
                    rawLines,
                  );
                  useChatStore.getState().addComposerAttachment({
                    path,
                    isDir: false,
                    lineRange: { start: startLine, end: endLine },
                  });
                  setSelectionAnchor(null);
                  window.getSelection()?.removeAllRanges();
                }}
              >
                <AtSignIcon className="size-3.5" />
                Attach to agent
              </button>
            )}
          </div>,
          projectFile?.portalContainer ?? getEmbedRoot() ?? document.body,
        )}
    </>
  );
}
