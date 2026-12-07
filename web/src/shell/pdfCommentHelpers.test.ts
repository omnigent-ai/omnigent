import { describe, expect, it } from "vitest";
import {
  PDF_ANCHOR_PREFIX,
  commentsMatchOffsets,
  decodePdfAnchor,
  displayAnchorContent,
  encodePdfAnchor,
  highlightRectsForPage,
  isPdfAnchor,
} from "./pdfCommentHelpers";
import type { Comment } from "@/hooks/useComments";

function makeComment(overrides: Partial<Comment> = {}): Comment {
  return {
    id: "c1",
    conversation_id: "s1",
    path: "doc.pdf",
    start_index: 0,
    end_index: 5,
    body: "note",
    status: "draft",
    created_at: 0,
    updated_at: 0,
    anchor_content: null,
    created_by: null,
    ...overrides,
  };
}

describe("encodePdfAnchor / decodePdfAnchor", () => {
  it("accepts finite PDF geometry that extends outside the page box", () => {
    const selection = encodePdfAnchor(1, [{ x: -0.01, y: 0.2, w: 1.02, h: 0.04 }], "Quote");
    expect(decodePdfAnchor(selection.anchor_content)?.rects).toEqual([
      { x: -0.01, y: 0.2, w: 1.02, h: 0.04 },
    ]);
  });

  const rects = [{ x: 0.1, y: 0.2, w: 0.3, h: 0.04 }];

  it("round-trips page, rects, and text", () => {
    const sel = encodePdfAnchor(2, rects, "Hello PDF");
    expect(sel.anchor_content.startsWith(PDF_ANCHOR_PREFIX)).toBe(true);
    expect(decodePdfAnchor(sel.anchor_content)).toEqual({
      page: 2,
      rects,
      text: "Hello PDF",
    });
  });

  it("end_index is greater than start_index", () => {
    const sel = encodePdfAnchor(1, rects, "Hi");
    expect(sel.end_index).toBeGreaterThan(sel.start_index);
  });

  it.each([
    "[redacted]",
    "{}",
    "null",
    '{"page":0,"text":"quote","rects":[{"x":0,"y":0,"w":1,"h":1}]}',
    '{"page":1.5,"text":"quote","rects":[{"x":0,"y":0,"w":1,"h":1}]}',
    '{"page":1,"text":7,"rects":[{"x":0,"y":0,"w":1,"h":1}]}',
    '{"page":1,"text":"quote"}',
    '{"page":1,"text":"quote","rects":{}}',
    '{"page":1,"text":"quote","rects":[null]}',
    '{"page":1,"text":"quote","rects":[{"x":0,"y":0,"w":"bad","h":1}]}',
    '{"page":1,"text":"quote","rects":[{"x":1e309,"y":0,"w":1,"h":1}]}',
  ])("ignores invalid or redacted PDF geometry: %s", (payload) => {
    const anchor = PDF_ANCHOR_PREFIX + payload;
    expect(decodePdfAnchor(anchor)).toBeNull();
    const comment = makeComment({ anchor_content: anchor, start_index: 20, end_index: 30 });
    expect(highlightRectsForPage(1, [comment], null)).toEqual([]);
  });
});

describe("displayAnchorContent", () => {
  it("keeps readable PDF text when scanned geometry is missing and hides internal payloads", () => {
    expect(displayAnchorContent('__pdf__{"page":1,"text":"Readable quote"}')).toBe(
      "Readable quote",
    );
    expect(displayAnchorContent("__pdf__[redacted]")).toBe("");
    expect(displayAnchorContent("__pdf__null")).toBe("");
  });

  it("returns the selected text for PDF anchors", () => {
    const sel = encodePdfAnchor(1, [{ x: 0, y: 0, w: 1, h: 0.1 }], "Hello");
    expect(displayAnchorContent(sel.anchor_content)).toBe("Hello");
  });

  it("passes through plain-text anchors unchanged", () => {
    expect(displayAnchorContent("plain anchor")).toBe("plain anchor");
  });
});

describe("isPdfAnchor", () => {
  it("detects the PDF prefix", () => {
    expect(isPdfAnchor(`${PDF_ANCHOR_PREFIX}{}`)).toBe(true);
    expect(isPdfAnchor("plain")).toBe(false);
    expect(isPdfAnchor(null)).toBe(false);
  });
});

describe("highlightRectsForPage", () => {
  it("returns saved comments and the pending selection on the matching page", () => {
    const anchor = encodePdfAnchor(1, [{ x: 0.1, y: 0.2, w: 0.3, h: 0.04 }], "Hello");
    const comment = makeComment({
      start_index: anchor.start_index,
      end_index: anchor.end_index,
      anchor_content: anchor.anchor_content,
    });
    const pending = encodePdfAnchor(1, [{ x: 0.5, y: 0.6, w: 0.1, h: 0.02 }], "World");

    const saved = highlightRectsForPage(1, [comment], null);
    expect(saved).toHaveLength(1);
    expect(saved[0]!.comment?.id).toBe("c1");

    const withPending = highlightRectsForPage(1, [comment], pending);
    expect(withPending).toHaveLength(2);
    expect(withPending.some((h) => h.key === "pending")).toBe(true);
  });

  it("marks the active saved comment", () => {
    const anchor = encodePdfAnchor(2, [{ x: 0, y: 0, w: 1, h: 0.1 }], "Hi");
    const comment = makeComment({
      start_index: anchor.start_index,
      end_index: anchor.end_index,
      anchor_content: anchor.anchor_content,
    });
    const active = highlightRectsForPage(2, [comment], { ...anchor, comment_id: "c1" });
    expect(active[0]!.active).toBe(true);
  });

  it("does not add a pending overlay for a selected addressed comment", () => {
    const anchor = encodePdfAnchor(1, [{ x: 0.1, y: 0.2, w: 0.3, h: 0.04 }], "Hello");
    const addressed = makeComment({
      status: "addressed",
      start_index: anchor.start_index,
      end_index: anchor.end_index,
      anchor_content: anchor.anchor_content,
    });

    const highlights = highlightRectsForPage(1, [addressed], {
      ...anchor,
      comment_id: addressed.id,
    });

    expect(highlights).toHaveLength(1);
    expect(highlights[0]).toMatchObject({ key: addressed.id, active: true, comment: addressed });
  });

  it("keeps an addressed anchor clickable while a same-range draft stays pending", () => {
    const anchor = encodePdfAnchor(1, [{ x: 0.1, y: 0.2, w: 0.3, h: 0.04 }], "Hello");
    const addressed = makeComment({
      status: "addressed",
      start_index: anchor.start_index,
      end_index: anchor.end_index,
      anchor_content: anchor.anchor_content,
    });

    const highlights = highlightRectsForPage(1, [addressed], anchor);

    expect(highlights.find((h) => h.key === "c1")?.active).toBe(false);
    expect(highlights.find((h) => h.key === "pending")?.active).toBe(true);
  });
});

describe("commentsMatchOffsets", () => {
  it("matches on start and end indices", () => {
    expect(
      commentsMatchOffsets({ start_index: 1, end_index: 5 }, { start_index: 1, end_index: 5 }),
    ).toBe(true);
    expect(
      commentsMatchOffsets({ start_index: 1, end_index: 5 }, { start_index: 2, end_index: 5 }),
    ).toBe(false);
  });
});
