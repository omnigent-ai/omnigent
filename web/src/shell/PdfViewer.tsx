// Render a PDF file inline via react-pdf (pdf.js). Mirrors ImageViewer's blob
// lifecycle: build an object URL from the file response, revoke on cleanup, and
// treat a truncated (partial, unparseable) byte stream as an error.
//
// The pages render in a scrollable column fit to the container width, with a
// small toolbar for zoom and page count. This module is lazy-loaded from
// CodeViewer, so the react-pdf/pdf.js bundle and its worker only load when a PDF
// is actually opened.
//
// Comment support: text-layer selections open the comments panel (same flow as
// code/markdown/HTML). Saved comments paint browser-only highlight overlays on
// top of the rendered pages — nothing is written into the PDF bytes.

import { createPortal } from "react-dom";
import { ADD_COMMENT_BUTTON_CLASS_NAME } from "./addCommentButtonStyles";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Document, Page, pdfjs } from "react-pdf";
import "react-pdf/dist/Page/AnnotationLayer.css";
import "react-pdf/dist/Page/TextLayer.css";
import { MessageSquarePlusIcon, MinusIcon, PlusIcon } from "lucide-react";
import { fileContentToBlob, type FileContentResponse } from "@/hooks/useFileContent";
import type { Comment } from "@/hooks/useComments";
import { useCanEdit } from "@/hooks/usePermissions";
import { Button } from "@/components/ui/button";
import { getEmbedRoot } from "@/lib/host";
import { followLinkWithPopupFallback } from "@/lib/openLinkInApp";
import { cn } from "@/lib/utils";
import type { ActiveSelection } from "./codeViewerHelpers";
import {
  commentsMatchOffsets,
  decodePdfAnchor,
  encodePdfAnchor,
  findPageElement,
  getPageNumber,
  getSelectionNormalizedRects,
  highlightRectsForPage,
} from "./pdfCommentHelpers";
import { TruncatedBanner } from "./TruncatedBanner";
import "./pdfViewer.css";

// Point pdf.js at its worker via a real Worker instance, mirroring
// monacoSetup.ts. Only the `new Worker(new URL(..., import.meta.url))` pattern
// gets emitted as a content-hashed asset by BOTH Vite (standalone) and the
// embed library build (which the universe monolith's rspack then re-emits). A
// `workerSrc` string — whether from `?url` or `new URL(...).toString()` — is
// treated as a generic asset and INLINED as a `data:` URL in the embed lib
// build; the browser can't load a module worker from a data: URL, which is why
// managed omnigent failed to render PDFs.
//
// Eager at module scope, but this module is lazy-loaded (only when a PDF opens,
// via CodeViewer) so the worker is created once and reused for the app
// lifetime. It bypasses pdf.js's fake-worker fallback, so a restrictive worker
// CSP or a non-Worker environment (jsdom) throws on import — importing tests
// must mock this module (CodeViewer.test.tsx already mocks ./PdfViewer).
// The app's pdfjs-dist must match react-pdf's; Dependabot skips it (.github/dependabot.yml).
pdfjs.GlobalWorkerOptions.workerPort = new Worker(
  new URL("pdfjs-dist/build/pdf.worker.min.mjs", import.meta.url),
  { type: "module" },
);

const MIN_SCALE = 0.5;
const MAX_SCALE = 3;
const SCALE_STEP = 0.25;
const EMPTY_COMMENTS: Comment[] = [];

interface FloatingAnchor {
  x: number;
  y: number;
  selection: ActiveSelection;
}

export interface PdfViewerProps {
  data: FileContentResponse;
  conversationId: string;
  comments?: Comment[];
  activeSelection?: ActiveSelection | null;
  onSetActiveSelection?: (sel: ActiveSelection | null) => void;
}

/** Workspace PDFs derive commenting access from their session. */
export function PdfViewer(props: PdfViewerProps) {
  const canComment = useCanEdit(props.conversationId);
  return <PdfDocumentViewer {...props} canComment={canComment} />;
}

function centered(message: string, tone: "muted" | "error" = "muted") {
  return (
    <div
      className={
        tone === "error"
          ? "flex items-center justify-center p-8 text-destructive text-ui"
          : "flex items-center justify-center p-8 text-muted-foreground text-ui"
      }
    >
      {message}
    </div>
  );
}

function PdfCommentHighlights({
  page,
  comments,
  activeSelection,
  onCommentClick,
}: {
  page: number;
  comments: Comment[];
  activeSelection: ActiveSelection | null;
  onCommentClick: (comment: Comment) => void;
}) {
  const highlights = highlightRectsForPage(page, comments, activeSelection);
  if (highlights.length === 0) return null;

  return (
    <div className="pdf-comment-layer" aria-hidden>
      {highlights.map((h) =>
        h.rects.map((rect) => (
          <div
            key={`${h.key}-${rect.x}-${rect.y}-${rect.w}-${rect.h}`}
            className={cn("pdf-comment", h.active && "pdf-comment-active")}
            style={{
              left: `${rect.x * 100}%`,
              top: `${rect.y * 100}%`,
              width: `${rect.w * 100}%`,
              height: `${rect.h * 100}%`,
            }}
            onClick={(e) => {
              e.stopPropagation();
              if (h.comment) onCommentClick(h.comment);
            }}
          />
        )),
      )}
    </div>
  );
}

/** Project previews supply their permission level without a session lookup. */
export function PdfDocumentViewer({
  data,
  conversationId,
  comments = EMPTY_COMMENTS,
  activeSelection = null,
  onSetActiveSelection,
  canComment: canEdit,
  selectionActionContainer,
  onTextLayerReady,
}: Omit<PdfViewerProps, "conversationId" | "data"> & {
  data: FileContentResponse | Blob;
  conversationId?: string;
  canComment: boolean;
  selectionActionContainer?: HTMLElement | null;
  onTextLayerReady?: (page: number, element: HTMLElement) => void;
}) {
  const [numPages, setNumPages] = useState(0);
  const [errored, setErrored] = useState(false);
  const [scale, setScale] = useState(1);
  const containerRef = useRef<HTMLDivElement>(null);
  const [containerWidth, setContainerWidth] = useState<number | null>(null);
  const [floating, setFloating] = useState<FloatingAnchor | null>(null);
  const documentVersion = useRef({ data, generation: 0 });
  if (documentVersion.current.data !== data)
    documentVersion.current = { data, generation: documentVersion.current.generation + 1 };
  const generation = documentVersion.current.generation;
  const pageTextReady = useMemo(
    () =>
      onTextLayerReady
        ? Array.from({ length: numPages }, (_, i) => () => {
            if (documentVersion.current.generation !== generation) return;
            const page = containerRef.current?.querySelector<HTMLElement>(
              `[data-page-number="${i + 1}"]`,
            );
            if (page) onTextLayerReady(i + 1, page);
          })
        : [],
    [numPages, onTextLayerReady, generation],
  );

  const commentsRef = useRef(comments);
  commentsRef.current = comments;
  const onSetActiveSelectionRef = useRef(onSetActiveSelection);
  onSetActiveSelectionRef.current = onSetActiveSelection;
  const activeSelectionRef = useRef(activeSelection);
  activeSelectionRef.current = activeSelection;

  // Hand pdf.js a Blob rather than an object URL. A URL string makes pdf.js run
  // its own fetch on the main thread and build request Headers — under the
  // managed (embedded) host that fetch path threw "Failed to construct
  // 'Headers'" and the PDF never rendered. react-pdf reads a Blob via FileReader
  // (no fetch), and — crucially — decodes fresh bytes on each load: pdf.js
  // transfers/detaches the buffer it's handed, so a shared `{ data }` array
  // would fail its second load (StrictMode's double-mount, a retry, a remount)
  // with a detached-ArrayBuffer DataCloneError. The Blob is re-read each time,
  // so every load gets its own buffer. Memoized so the Document only reloads
  // when the file changes. A truncated PDF is a partial byte stream pdf.js can't
  // parse, so show the error/banner UI instead.
  const truncated = !(data instanceof Blob) && !!data.truncated;
  const pdfFile = useMemo(() => {
    if (data instanceof Blob) return data;
    if (truncated) return null;
    return fileContentToBlob(data);
  }, [data, truncated]);

  useEffect(() => {
    setErrored(truncated);
    setNumPages(0);
  }, [data, truncated]);

  // Measure the container so pages fit its width (minus padding) at scale 1.
  useEffect(() => {
    const el = containerRef.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const measure = () => setContainerWidth(el.clientWidth);
    measure();
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  // 32px accounts for the horizontal padding around the page column.
  const pageWidth = useMemo(
    () => (containerWidth ? Math.max(0, containerWidth - 32) * scale : undefined),
    [containerWidth, scale],
  );

  const zoomOut = () => setScale((s) => Math.max(MIN_SCALE, s - SCALE_STEP));
  const zoomIn = () => setScale((s) => Math.min(MAX_SCALE, s + SCALE_STEP));
  const resetZoom = () => setScale(1);

  const handleCommentClick = useCallback((comment: Comment) => {
    onSetActiveSelectionRef.current?.({
      start_index: comment.start_index,
      end_index: comment.end_index,
      anchor_content: comment.anchor_content ?? "",
      comment_id: comment.id,
    });
    setFloating(null);
  }, []);

  // Scroll the page containing the active comment into view.
  useEffect(() => {
    if (!activeSelection) return;
    const anchor = decodePdfAnchor(activeSelection.anchor_content);
    if (!anchor) return;
    const pageEl = containerRef.current?.querySelector(
      `[data-page-number="${anchor.page}"]`,
    ) as HTMLElement | null;
    pageEl?.scrollIntoView({ block: "center" });
  }, [activeSelection]);

  // Drop the native selection once our overlay covers it — otherwise the app
  // theme's ::selection highlight stacks underneath and looks misaligned.
  useEffect(() => {
    if (!activeSelection) return;
    const sel = window.getSelection();
    if (sel && !sel.isCollapsed) sel.removeAllRanges();
  }, [activeSelection]);

  // Capture text-layer selections and show the floating "Add comment" button.
  useEffect(() => {
    const container = containerRef.current;
    if (!container || !onSetActiveSelection) return;

    const handleMouseUp = (e: MouseEvent) => {
      const sel = window.getSelection();
      if (!sel || sel.rangeCount === 0) return;
      const range = sel.getRangeAt(0);

      if (sel.isCollapsed) {
        if (!container.contains(range.commonAncestorContainer)) return;
        // Highlight overlays activate comments on click; don't clear here.
        if ((e.target as Element).closest(".pdf-comment")) return;
        onSetActiveSelectionRef.current?.(null);
        setFloating(null);
        return;
      }

      if (!canEdit) return;
      if (!container.contains(range.commonAncestorContainer)) return;
      const text = sel.toString();
      if (!text.trim()) return;

      const pageEl = findPageElement(range.commonAncestorContainer, container);
      if (!pageEl) return;
      const rects = getSelectionNormalizedRects(range, pageEl);
      if (rects.length === 0) return;

      const page = getPageNumber(pageEl);
      const selection = encodePdfAnchor(page, rects, text);

      const existing = commentsRef.current.find(
        (c) => c.status === "draft" && commentsMatchOffsets(selection, c),
      );
      if (existing) {
        onSetActiveSelectionRef.current?.({
          start_index: existing.start_index,
          end_index: existing.end_index,
          anchor_content: existing.anchor_content ?? "",
          comment_id: existing.id,
        });
        setFloating(null);
        return;
      }

      const firstRect = range.getClientRects()[0] ?? range.getBoundingClientRect();
      // Modal actions stay inside their focus/pointer boundary, in local coordinates.
      const target = selectionActionContainer;
      const bounds = target?.getBoundingClientRect();
      const scaleX = bounds?.width && target?.offsetWidth ? bounds.width / target.offsetWidth : 1;
      const scaleY =
        bounds?.height && target?.offsetHeight ? bounds.height / target.offsetHeight : 1;
      setFloating({
        x:
          target && bounds
            ? (firstRect.left - bounds.left) / scaleX - target.clientLeft + target.scrollLeft
            : firstRect.left,
        y:
          target && bounds
            ? (firstRect.top - 6 - bounds.top) / scaleY - target.clientTop + target.scrollTop
            : firstRect.top - 6,
        selection,
      });
    };

    container.addEventListener("mouseup", handleMouseUp);
    return () => container.removeEventListener("mouseup", handleMouseUp);
  }, [canEdit, onSetActiveSelection, selectionActionContainer]);

  // Dismiss the floating button on mousedown outside or scroll.
  useEffect(() => {
    const handleMouseDown = (e: MouseEvent) => {
      if (!(e.target as HTMLElement).closest("[data-add-comment-btn]")) setFloating(null);
    };
    const handleScroll = () => setFloating(null);
    document.addEventListener("mousedown", handleMouseDown);
    window.addEventListener("scroll", handleScroll, true);
    return () => {
      document.removeEventListener("mousedown", handleMouseDown);
      window.removeEventListener("scroll", handleScroll, true);
    };
  }, []);

  useEffect(() => {
    setFloating(null);
  }, [scale, data]);

  if (errored) {
    const body = centered(
      truncated
        ? "PDF is too large to preview (truncated by the server)."
        : "Unable to render PDF.",
    );
    if (!truncated) return body;
    return (
      <div className="flex h-full flex-col">
        <TruncatedBanner />
        {body}
      </div>
    );
  }

  return (
    <div className="flex h-full flex-col">
      {/* Toolbar: page count + zoom controls. */}
      <div className="flex shrink-0 items-center justify-between gap-2 border-b border-border px-4 py-1.5">
        <span className="text-sm text-muted-foreground tabular-nums">
          {numPages > 0 ? `${numPages} page${numPages === 1 ? "" : "s"}` : ""}
        </span>
        <div className="flex items-center gap-1">
          <Button
            type="button"
            variant="ghost"
            size="icon-sm"
            aria-label="Zoom out"
            disabled={scale <= MIN_SCALE}
            onClick={zoomOut}
          >
            <MinusIcon className="size-4" />
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            aria-label="Reset zoom"
            title="Reset zoom"
            disabled={scale === 1}
            onClick={resetZoom}
            className="w-12 tabular-nums text-muted-foreground"
          >
            {Math.round(scale * 100)}%
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="icon-sm"
            aria-label="Zoom in"
            disabled={scale >= MAX_SCALE}
            onClick={zoomIn}
          >
            <PlusIcon className="size-4" />
          </Button>
        </div>
      </div>

      <div
        ref={containerRef}
        className="pdf-viewer min-h-0 flex-1 overflow-auto bg-muted/30 p-4"
        onClick={(event) => {
          const href = (event.target as Element)
            .closest(".annotationLayer a[href]")
            ?.getAttribute("href");
          if (href) followLinkWithPopupFallback(event, href, conversationId);
        }}
      >
        {pdfFile && (
          <Document
            key={generation}
            file={pdfFile}
            onLoadSuccess={(doc) => setNumPages(doc.numPages)}
            onLoadError={() => setErrored(true)}
            loading={centered("Loading PDF…")}
            error={centered("Unable to render PDF.", "error")}
            // Web links must not navigate the app window away from the session.
            externalLinkTarget="_blank"
            className="flex flex-col items-center gap-4"
          >
            {Array.from({ length: numPages }, (_, i) => {
              const pageNumber = i + 1;
              return (
                <Page
                  key={pageNumber}
                  pageNumber={pageNumber}
                  width={pageWidth}
                  className="shadow-md"
                  loading=""
                  onRenderTextLayerSuccess={pageTextReady[i]}
                >
                  <PdfCommentHighlights
                    page={pageNumber}
                    comments={comments}
                    activeSelection={activeSelection}
                    onCommentClick={handleCommentClick}
                  />
                </Page>
              );
            })}
          </Document>
        )}
      </div>

      {floating &&
        canEdit &&
        onSetActiveSelection &&
        createPortal(
          <button
            data-add-comment-btn
            type="button"
            className={`${selectionActionContainer ? "absolute" : "fixed"} pointer-events-auto z-50 ${ADD_COMMENT_BUTTON_CLASS_NAME}`}
            style={{ left: floating.x, top: floating.y, transform: "translateY(-100%)" }}
            onMouseDown={(e) => e.preventDefault()}
            onClick={() => {
              onSetActiveSelection(floating.selection);
              setFloating(null);
            }}
          >
            <MessageSquarePlusIcon className="size-3.5" />
            Add comment
          </button>,
          selectionActionContainer ?? getEmbedRoot() ?? document.body,
        )}
    </div>
  );
}
