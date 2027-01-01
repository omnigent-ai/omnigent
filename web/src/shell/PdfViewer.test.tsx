import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
// Guards real PDF annotation permissions, replacement lifetimes and project submissions.
import { factoryKeys } from "@/lib/factoryApi";
import { followLinkWithPopupFallback } from "@/lib/openLinkInApp";
import type * as OpenLinkInAppModule from "@/lib/openLinkInApp";
import { serve, mount, comment } from "@/projectHome/projectFileViewerTestUtils";
import { encodePdfAnchor } from "./pdfCommentHelpers";
import { useEffect, useRef, type ReactNode } from "react";
import { afterEach, beforeAll, expect, it, vi } from "vitest";
import type { FileContentResponse } from "@/hooks/useFileContent";

vi.hoisted(() => {
  globalThis.Worker = vi.fn() as unknown as typeof Worker;
});
const { renderedPdfFiles, pdfText } = vi.hoisted(() => ({
  renderedPdfFiles: [] as unknown[],
  pdfText: { value: "Selected PDF text", elementBoundary: false },
}));
vi.mock("@/lib/openLinkInApp", async (importOriginal) => ({
  ...(await importOriginal<typeof OpenLinkInAppModule>()),
  followLinkWithPopupFallback: vi.fn((event: Event) => event.preventDefault()),
}));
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
  Page: ({
    children,
    pageNumber,
    onRenderTextLayerSuccess,
  }: {
    children: ReactNode;
    pageNumber: number;
    onRenderTextLayerSuccess?: () => void;
  }) => {
    const ready = useRef(onRenderTextLayerSuccess);
    ready.current = onRenderTextLayerSuccess;
    useEffect(() => {
      void Promise.resolve().then(() => ready.current?.());
    }, []);
    return (
      <div data-page-number={pageNumber}>
        <div className="react-pdf__Page__textContent">
          <span data-pdf-selection>
            {pdfText.elementBoundary ? (
              <>
                <span>{pdfText.value.slice(0, 9)}</span>
                <span>{pdfText.value.slice(9)}</span>
              </>
            ) : (
              pdfText.value
            )}
          </span>
        </div>
        {children}
      </div>
    );
  },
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

beforeAll(async () => {
  await import("./FileViewer");
});

afterEach(() => {
  cleanup();
  window.getSelection()?.removeAllRanges();
  vi.restoreAllMocks();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
  renderedPdfFiles.length = 0;
  pdfText.value = "Selected PDF text";
  pdfText.elementBoundary = false;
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

it.each([
  ["session", <PdfViewer key="session" data={data} conversationId="session" />, "session"],
  ["project", <PdfDocumentViewer key="project" data={data} canComment={false} />, undefined],
])("sends %s PDF web link clicks through the shared link handler", async (_, viewer, session) => {
  await serve();
  mount(viewer);
  const page = (await screen.findByText("Selected PDF text")).closest("[data-page-number]")!;
  page.insertAdjacentHTML(
    "beforeend",
    '<div class="annotationLayer"><a href="https://review.example.test/pulls/1">Open pull request</a></div>',
  );
  fireEvent.click(screen.getByText("Open pull request"));
  expect(followLinkWithPopupFallback).toHaveBeenCalledWith(
    expect.objectContaining({ type: "click" }),
    "https://review.example.test/pulls/1",
    session,
  );
});

it.each([
  { oversized: false, overlap: false, elementBoundary: false, reopen: false },
  { oversized: true, overlap: false, elementBoundary: false, reopen: false },
  { oversized: false, overlap: true, elementBoundary: false, reopen: false },
  { oversized: false, overlap: false, elementBoundary: true, reopen: false },
  { oversized: false, overlap: false, elementBoundary: false, reopen: true },
])(
  "posts PDF selections through the project modal (oversized=$oversized, overlap=$overlap, elementBoundary=$elementBoundary, reopen=$reopen)",
  async ({ oversized, overlap, elementBoundary, reopen }) => {
    const sourceText = overlap ? "banana" : "Selected PDF text";
    pdfText.value = sourceText;
    pdfText.elementBoundary = elementBoundary;
    const state = await serve();
    Object.assign(state.file, { content_type: "application/pdf", bytes: 4 });
    state.content = new Uint8Array([37, 80, 68, 70]);
    state.comments = oversized
      ? []
      : [
          {
            ...comment,
            ...encodePdfAnchor(
              1,
              [{ x: 0.1, y: 0.075, w: 0.05, h: 0.02 }],
              overlap ? "ana" : "PDF",
            ),
          },
        ];
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue(
      new DOMRect(300, 300, 600, 800),
    );
    const nativeRange = document.createRange.bind(document);
    vi.spyOn(document, "createRange").mockImplementation(() => {
      const range = nativeRange();
      Object.defineProperty(range, "getClientRects", {
        configurable: true,
        value: () =>
          range.toString() === "ana" && range.startOffset !== 3
            ? [new DOMRect(650, 600, 30, 16)]
            : range.toString() === "PDF" || (range.toString() === "ana" && range.startOffset === 3)
              ? [new DOMRect(360, 360, 30, 16)]
              : [new DOMRect(350, 360, 123.456789, 15.123456)],
      });
      return range;
    });
    const client = mount();
    const dialog = await screen.findByRole("dialog");
    const actions = dialog.querySelector<HTMLElement>("[data-pdf-comment-actions]")!;
    Object.defineProperty(actions, "getBoundingClientRect", {
      value: () => new DOMRect(100, 200, 500, 400),
    });
    Object.defineProperties(actions, {
      offsetWidth: { value: 1000 },
      offsetHeight: { value: 800 },
      clientLeft: { value: 2 },
      clientTop: { value: 3 },
    });
    const text = await waitFor(() => {
      const element = dialog.querySelector<HTMLElement>("[data-pdf-selection]");
      expect(element).not.toBeNull();
      return element!;
    });
    if (oversized) text.textContent = "Selected text. ".repeat(40);
    const rects = Array.from(
      { length: oversized ? 20 : 1 },
      (_, index) =>
        new DOMRect(350 + index * 0.1234567, 360 + index * 16.1234567, 123.456789, 15.123456),
    );
    // Element-boundary ranges also include a span box beside the text's own box.
    if (elementBoundary) rects.push(new DOMRect(350, 360, 123.456789, 16.123456));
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
    expect(add).toHaveClass("absolute");
    expect(add.style.left).toBe("498px");
    expect(add.style.top).toBe("305px");
    fireEvent.click(add);
    fireEvent.change(screen.getByLabelText("File comment"), {
      target: { value: "Review this selection" },
    });
    if (reopen) {
      cleanup();
      pdfText.value = "Replacement document text";
      state.content = new Uint8Array([37, 80, 68, 72]);
      const freshClient = mount();
      await screen.findByText(pdfText.value);
      await waitFor(() => expect(freshClient.isFetching()).toBe(0));
      expect
        .soft({
          body: (screen.getByLabelText("File comment") as HTMLTextAreaElement).value,
          selection: screen.queryByRole("button", { name: "Clear selection" }) !== null,
        })
        .toEqual({ body: "Review this selection", selection: false });
    }
    if (!oversized && !reopen) {
      await waitFor(() =>
        expect(dialog.querySelectorAll(".pdf-comment")).toHaveLength(elementBoundary ? 3 : 2),
      );
      state.content = new Uint8Array([37, 80, 68, 71]);
      await client.invalidateQueries({ queryKey: factoryKeys.file("project", "file") });
      await waitFor(() => expect(dialog.querySelector(".pdf-comment")).toBeNull());
      expect(screen.getByLabelText("File comment")).toHaveValue("Review this selection");
      expect(screen.getByText("Selection:").parentElement).toHaveTextContent(sourceText);
      expect(screen.getByRole("button", { name: "Post comment" })).toBeDisabled();
      const replacementText = await waitFor(() => {
        const element = dialog.querySelector<HTMLElement>("[data-pdf-selection]");
        expect(element).not.toBeNull();
        return element!;
      });
      selectPdfRange(replacementText, rects);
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
      ...(oversized || reopen ? { start_index: 0, end_index: 0, anchor_content: null } : expected),
    });
    if (!oversized && !reopen) {
      // A fresh viewer must re-check saved quotes, rather than trust a new mount's baseline.
      cleanup();
      pdfText.value = "Replacement document text";
      state.content = new Uint8Array([37, 80, 68, 72]);
      const reopened = mount();
      const fresh = await screen.findByRole("dialog");
      await waitFor(() =>
        expect(fresh.querySelector("[data-pdf-selection]")).toHaveTextContent(pdfText.value),
      );
      await waitFor(() => expect(reopened.isFetching()).toBe(0));
      expect(fresh.querySelector(".pdf-comment")).toBeNull();
      expect(
        screen.getAllByText("Unanchored — the selected text is no longer available."),
      ).toHaveLength(2);
      // A remote comment on an in-place replacement must validate against the new page.
      pdfText.value = sourceText;
      state.comments.push({
        ...comment,
        ...expected,
        id: "remote-current",
        body: "Remote replacement review",
      });
      state.content = new Uint8Array([37, 80, 68, 73]);
      await reopened.invalidateQueries({ queryKey: factoryKeys.file("project", "file") });
      await waitFor(() => expect(fresh.querySelector(".pdf-comment")).not.toBeNull());
      expect(
        screen.getByText("Remote replacement review").closest(".rounded-lg"),
      ).not.toHaveTextContent("Unanchored");
      cleanup();
      state.comments = state.comments.filter((c) => c.id !== "remote-current");
      pdfText.value = sourceText;
      state.content = new Uint8Array([37, 80, 68, 70]);
      mount();
      await waitFor(() =>
        expect(document.querySelectorAll(".pdf-comment")).toHaveLength(elementBoundary ? 3 : 2),
      );
    }
  },
);
