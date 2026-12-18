// PDF comment anchoring: encode page-relative highlight geometry and selected
// text into the existing Comment fields. Highlights are browser-only overlays
// (not written into the PDF bytes); anchor_content carries the geometry the
// viewer needs to repaint them after reload.

import type { Comment } from "@/hooks/useComments";
import type { ActiveSelection } from "./codeViewerHelpers";
import { findTextRanges } from "./previewSearch";

/** Prefix that marks anchor_content as a PDF geometry payload, not raw text. */
export const PDF_ANCHOR_PREFIX = "__pdf__";

/** Rectangle relative to the page container (0–1 fractions). */
export interface PdfNormalizedRect {
  x: number;
  y: number;
  w: number;
  h: number;
}

export interface PdfAnchorData {
  page: number;
  rects: PdfNormalizedRect[];
  text: string;
}

export function isPdfAnchor(anchorContent: string | null | undefined): boolean {
  return !!anchorContent?.startsWith(PDF_ANCHOR_PREFIX);
}

function parsePdfAnchorPayload(anchorContent: string | null | undefined): unknown {
  if (!isPdfAnchor(anchorContent)) return null;
  try {
    return JSON.parse(anchorContent!.slice(PDF_ANCHOR_PREFIX.length));
  } catch {
    return null;
  }
}

export function decodePdfAnchor(anchorContent: string | null | undefined): PdfAnchorData | null {
  const anchor = parsePdfAnchorPayload(anchorContent) as Partial<PdfAnchorData> | null;
  if (
    !anchor ||
    !Number.isInteger(anchor.page) ||
    anchor.page! < 1 ||
    typeof anchor.text !== "string" ||
    !Array.isArray(anchor.rects)
  )
    return null;
  if (
    !anchor.rects.every(
      (rect) =>
        rect &&
        [rect.x, rect.y, rect.w, rect.h].every(
          (value) => typeof value === "number" && Number.isFinite(value),
        ),
    )
  )
    return null;
  return anchor as PdfAnchorData;
}

/** Human-readable anchor text for the comments panel and agent messages. */
export function displayAnchorContent(anchorContent: string | null | undefined): string {
  if (!isPdfAnchor(anchorContent)) return anchorContent?.trim() ?? "";
  const anchor = parsePdfAnchorPayload(anchorContent);
  return anchor && typeof anchor === "object" && "text" in anchor && typeof anchor.text === "string"
    ? anchor.text
    : "";
}

function computePdfStartIndex(page: number, rects: PdfNormalizedRect[]): number {
  const first = rects[0];
  if (!first) return (page - 1) * 1_000_000;
  const xPart = Math.round(first.x * 10_000);
  const yPart = Math.round(first.y * 10_000);
  return (page - 1) * 1_000_000 + yPart * 10_000 + xPart;
}

/** Build an ActiveSelection from a PDF text-layer selection. */
export function encodePdfAnchor(
  page: number,
  rects: PdfNormalizedRect[],
  text: string,
): ActiveSelection {
  const data: PdfAnchorData = { page, rects, text };
  const start_index = computePdfStartIndex(page, rects);
  return {
    start_index,
    end_index: start_index + text.length,
    anchor_content: PDF_ANCHOR_PREFIX + JSON.stringify(data),
  };
}

export function getSelectionNormalizedRects(
  range: Range,
  pageEl: HTMLElement,
): PdfNormalizedRect[] {
  const pageRect = pageEl.getBoundingClientRect();
  if (pageRect.width <= 0 || pageRect.height <= 0) return [];
  const rects: PdfNormalizedRect[] = [];
  for (let i = 0; i < range.getClientRects().length; i++) {
    const r = range.getClientRects()[i]!;
    if (r.width <= 0 || r.height <= 0) continue;
    rects.push({
      x: (r.left - pageRect.left) / pageRect.width,
      y: (r.top - pageRect.top) / pageRect.height,
      w: r.width / pageRect.width,
      h: r.height / pageRect.height,
    });
  }
  return rects;
}

/** Revalidate saved geometry against the current PDF's rendered text. */
export function pdfAnchorMatchesPage(anchor: PdfAnchorData, page: HTMLElement): boolean {
  const layer = page.querySelector(".react-pdf__Page__textContent");
  if (!layer || !anchor.rects.length) return false;
  const bounds = (rects: PdfNormalizedRect[]) => ({
    left: Math.min(...rects.map((rect) => rect.x)),
    top: Math.min(...rects.map((rect) => rect.y)),
    right: Math.max(...rects.map((rect) => rect.x + rect.w)),
    bottom: Math.max(...rects.map((rect) => rect.y + rect.h)),
  });
  const saved = bounds(anchor.rects);
  const quote = anchor.text.replace(/\r?\n/g, "");
  return findTextRanges(layer, quote, true).some((range) => {
    if (range.toString() !== quote) return false;
    const rects = getSelectionNormalizedRects(range, page);
    if (!rects.length) return false;
    const current = bounds(rects);
    return (
      current.left < saved.right &&
      current.right > saved.left &&
      current.top < saved.bottom &&
      current.bottom > saved.top
    );
  });
}

/** Walk up from a selection node to the react-pdf page root (`[data-page-number]`). */
export function findPageElement(node: Node, container: HTMLElement): HTMLElement | null {
  let el: Node | null = node.nodeType === Node.TEXT_NODE ? node.parentElement : (node as Element);
  while (el && el !== container) {
    if (el instanceof HTMLElement && el.hasAttribute("data-page-number")) return el;
    el = el.parentElement;
  }
  return null;
}

export function getPageNumber(pageEl: HTMLElement): number {
  return parseInt(pageEl.getAttribute("data-page-number") ?? "1", 10);
}

export function commentsMatchOffsets(
  a: { start_index: number; end_index: number },
  b: { start_index: number; end_index: number },
): boolean {
  return a.start_index === b.start_index && a.end_index === b.end_index;
}

/** Collect highlight rects for a comment or pending selection on a given page. */
export function highlightRectsForPage(
  page: number,
  comments: Comment[],
  activeSelection: ActiveSelection | null,
): { key: string; rects: PdfNormalizedRect[]; active: boolean; comment?: Comment }[] {
  const out: {
    key: string;
    rects: PdfNormalizedRect[];
    active: boolean;
    comment?: Comment;
  }[] = [];

  for (const c of comments) {
    const anchor = decodePdfAnchor(c.anchor_content);
    if (!anchor || anchor.page !== page) continue;
    const active = activeSelection?.comment_id === c.id;
    out.push({ key: c.id, rects: anchor.rects, active, comment: c });
  }

  if (activeSelection && activeSelection.comment_id == null) {
    const pending = decodePdfAnchor(activeSelection.anchor_content);
    const alreadySaved = comments.some(
      (c) => c.status === "draft" && commentsMatchOffsets(activeSelection, c),
    );
    if (pending && pending.page === page && !alreadySaved) {
      out.push({ key: "pending", rects: pending.rects, active: true });
    }
  }

  return out;
}
