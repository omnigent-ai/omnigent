import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
// Guards real PDF annotation permissions, replacement lifetimes and project submissions.
import { factoryKeys } from "@/lib/factoryApi";
import { serve, mount, comment } from "@/projectHome/projectFileViewerTestUtils";
import { encodePdfAnchor } from "./pdfCommentHelpers";
import { useEffect, useRef, type ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";
import type { FileContentResponse } from "@/hooks/useFileContent";

vi.hoisted(() => {
  globalThis.Worker = vi.fn() as unknown as typeof Worker;
});
const { renderedPdfFiles } = vi.hoisted(() => ({ renderedPdfFiles: [] as unknown[] }));
vi.mock("react-pdf", () => ({
  pdfjs: { GlobalWorkerOptions: {} },
  Document: ({
    children,
    file,
    onLoadSuccess,
  }: {
    children: ReactNode;
    file: unknown;
    onLoadSuccess: (doc: { numPages: number }) => void;
  }) => {
    renderedPdfFiles.push(file);
    const loadSuccess = useRef(onLoadSuccess);
    loadSuccess.current = onLoadSuccess;
    useEffect(() => {
      let cancelled = false;
      void Promise.resolve().then(() => {
        if (!cancelled) loadSuccess.current({ numPages: 1 });
      });
      return () => {
        cancelled = true;
      };
    }, [file]);
    return (
      <div>
        <p>PDF document</p>
        {children}
      </div>
    );
  },
  Page: ({ children, pageNumber }: { children: ReactNode; pageNumber: number }) => (
    <div data-page-number={pageNumber}>
      <span>Selected PDF text</span>
      {children}
    </div>
  ),
}));

import { PdfDocumentViewer, PdfViewer } from "./PdfViewer";

function selectPdfRange(text: HTMLElement, rects: DOMRect[]) {
  const range = document.createRange();
  range.selectNodeContents(text);
  Object.defineProperty(range, "getClientRects", { value: () => rects });
  window.getSelection()!.removeAllRanges();
  window.getSelection()!.addRange(range);
  fireEvent.mouseUp(text);
}

const data: FileContentResponse = {
  object: "session.environment.filesystem.file_content",
  path: "document.pdf",
  encoding: "base64",
  content: "JVBERg==",
  content_type: "application/pdf",
  bytes: 4,
};
const onSelect = () => {};

afterEach(() => {
  cleanup();
  window.getSelection()?.removeAllRanges();
  vi.restoreAllMocks();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
  renderedPdfFiles.length = 0;
});

it("uses explicit project read-only permissions without a session provider", async () => {
  render(<PdfDocumentViewer data={data} canComment={false} onSetActiveSelection={onSelect} />);
  selectPdfRange(await screen.findByText("Selected PDF text"), [new DOMRect(10, 20, 100, 15)]);
  expect(screen.queryByRole("button", { name: "Add comment" })).toBeNull();
});

it("passes an already fetched project PDF Blob through without base64 conversion", () => {
  const blob = new Blob(["%PDF"], { type: "application/pdf" });
  render(<PdfDocumentViewer data={blob} canComment={false} />);
  expect(renderedPdfFiles).toContain(blob);
});

it.each([1, 2])("gates workspace PDF annotations with HTTP permission level=%s", async (level) => {
  const state = await serve();
  state.onRequest = (r) =>
    r.url.pathname === "/v1/sessions/session"
      ? Response.json({ id: "session", permission_level: level })
      : undefined;
  const client = mount(
    <PdfViewer data={data} conversationId="session" onSetActiveSelection={onSelect} />,
  );
  const text = await screen.findByText("Selected PDF text");
  await waitFor(() => expect(client.isFetching()).toBe(0));
  const page = text.closest<HTMLElement>("[data-page-number]")!;
  vi.spyOn(page, "getBoundingClientRect").mockReturnValue(new DOMRect(0, 0, 600, 800));
  selectPdfRange(text, [new DOMRect(10, 20, 100, 15)]);
  const add = screen.queryByRole("button", { name: "Add comment" });
  expect(add !== null).toBe(level === 2);
});

it.each([false, true])(
  "posts PDF selections through the project modal (oversized=%s)",
  async (oversized) => {
    const state = await serve();
    Object.assign(state.file, { content_type: "application/pdf", bytes: 4 });
    state.content = new Uint8Array([37, 80, 68, 70]);
    state.comments = oversized
      ? []
      : [
          {
            ...comment,
            ...encodePdfAnchor(1, [{ x: 0.1, y: 0.2, w: 0.3, h: 0.04 }], "Selected PDF text"),
          },
        ];
    const client = mount();
    const dialog = await screen.findByRole("dialog");
    const actions = dialog.querySelector<HTMLElement>("[data-pdf-comment-actions]")!;
    vi.spyOn(actions, "getBoundingClientRect").mockReturnValue(new DOMRect(100, 200, 500, 400));
    Object.defineProperties(actions, {
      offsetWidth: { value: 1000 },
      offsetHeight: { value: 800 },
      clientLeft: { value: 2 },
      clientTop: { value: 3 },
    });
    const text = await screen.findByText(/Selected PDF/, { selector: "[data-page-number] span" });
    text.textContent = oversized ? "Selected text. ".repeat(40) : "Selected PDF text";
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue(
      new DOMRect(300, 300, 600, 800),
    );
    const rects = Array.from(
      { length: oversized ? 20 : 1 },
      (_, index) =>
        new DOMRect(350 + index * 0.1234567, 360 + index * 16.1234567, 123.456789, 15.123456),
    );
    const expected = encodePdfAnchor(
      1,
      rects.map((rect) => ({
        x: (rect.left - 300) / 600,
        y: (rect.top - 300) / 800,
        w: rect.width / 600,
        h: rect.height / 800,
      })),
      text.textContent!,
    );
    expect(expected.anchor_content.length > 2000).toBe(oversized);
    selectPdfRange(text, rects);
    const add = screen.getByRole("button", { name: "Add comment" });
    fireEvent.click(add);
    fireEvent.change(screen.getByLabelText("File comment"), {
      target: { value: "Review this selection" },
    });
    if (!oversized) {
      expect(dialog.querySelectorAll(".pdf-comment")).toHaveLength(2);
      state.content = new Uint8Array([37, 80, 68, 71]);
      await client.invalidateQueries({ queryKey: factoryKeys.file("project", "file") });
      await waitFor(() => expect(dialog.querySelector(".pdf-comment")).toBeNull());
      expect(screen.getByLabelText("File comment")).toHaveValue("Review this selection");
      expect(screen.getByText("Selection:").parentElement).toHaveTextContent("Selected PDF text");
      expect(screen.getByRole("button", { name: "Post comment" })).toBeDisabled();
      selectPdfRange(dialog.querySelector<HTMLElement>("[data-page-number] span")!, rects);
      fireEvent.click(screen.getByRole("button", { name: "Add comment" }));
    }
    if (oversized) {
      expect(screen.getByRole("alert")).toHaveTextContent(
        "Select a smaller range, or clear selection",
      );
      expect(screen.getByRole("button", { name: "Post comment" })).toBeDisabled();
      fireEvent.submit(screen.getByLabelText("File comment").closest("form")!);
      expect(state.posted).toEqual([]);
      fireEvent.click(screen.getByRole("button", { name: "Clear selection" }));
      expect(screen.queryByRole("alert")).toBeNull();
      expect(screen.getByLabelText("File comment")).toHaveValue("Review this selection");
    }
    fireEvent.click(screen.getByRole("button", { name: "Post comment" }));
    await waitFor(() => expect(state.posted).toHaveLength(1));
    expect(state.posted[0]).toEqual({
      body: "Review this selection",
      ...(oversized ? { start_index: 0, end_index: 0, anchor_content: null } : expected),
    });
  },
);
