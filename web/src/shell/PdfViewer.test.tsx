import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { authenticatedFetch } from "@/lib/identity";
import { followLinkWithPopupFallback } from "@/lib/openLinkInApp";
import type * as OpenLinkInAppModule from "@/lib/openLinkInApp";
import { ProjectFileViewer } from "@/projectHome/ProjectFileViewer";
import { encodePdfAnchor } from "./pdfCommentHelpers";
import { useEffect, useRef, type ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";
import { useCanEdit } from "@/hooks/usePermissions";
import type { FileContentResponse } from "@/hooks/useFileContent";

vi.hoisted(() => {
  globalThis.Worker = vi.fn() as unknown as typeof Worker;
});
const { renderedPdfFiles } = vi.hoisted(() => ({ renderedPdfFiles: [] as unknown[] }));
vi.mock("@/lib/identity", () => ({
  authenticatedFetch: vi.fn(),
  getCurrentUserId: () => "owner@example.test",
  subscribeIdentity: () => () => {},
}));
vi.mock("@/hooks/usePermissions", () => ({ useCanEdit: vi.fn(() => false) }));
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
afterEach(() => {
  cleanup();
  window.getSelection()?.removeAllRanges();
  vi.restoreAllMocks();
  vi.clearAllMocks();
  renderedPdfFiles.length = 0;
});

it("uses explicit project permissions without looking up a synthetic session", () => {
  render(<PdfDocumentViewer data={data} canComment={false} />);
  expect(screen.getByText("PDF document")).toBeInTheDocument();
  expect(useCanEdit).not.toHaveBeenCalled();
});

it("passes an already fetched project PDF Blob through without base64 conversion", () => {
  const blob = new Blob(["%PDF"], { type: "application/pdf" });
  render(<PdfDocumentViewer data={blob} canComment={false} />);
  expect(renderedPdfFiles).toContain(blob);
});

it("retains session permission lookup for workspace PDFs", () => {
  render(<PdfViewer data={data} conversationId="session" />);
  expect(useCanEdit).toHaveBeenCalledWith("session");
});

it.each([
  ["session", <PdfViewer key="session" data={data} conversationId="session" />, "session"],
  ["project", <PdfDocumentViewer key="project" data={data} canComment={false} />, undefined],
])("sends %s PDF web link clicks through the shared link handler", async (_, viewer, session) => {
  render(viewer);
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

it.each([false, true])("gates PDF selection comments with canComment=%s", async (canComment) => {
  const select = vi.fn();
  render(<PdfDocumentViewer data={data} canComment={canComment} onSetActiveSelection={select} />);
  const text = await screen.findByText("Selected PDF text");
  const page = text.closest<HTMLElement>("[data-page-number]")!;
  vi.spyOn(page, "getBoundingClientRect").mockReturnValue(new DOMRect(0, 0, 600, 800));
  selectPdfRange(text, [new DOMRect(10, 20, 100, 15)]);
  const add = screen.queryByRole("button", { name: "Add comment" });
  expect(add !== null).toBe(canComment);
  if (add) {
    fireEvent.click(add);
    expect(select).toHaveBeenCalledOnce();
  } else expect(select).not.toHaveBeenCalled();
});

it.each([false, true])(
  "posts PDF selections through the project modal (oversized=%s)",
  async (oversized) => {
    const posted: unknown[] = [];
    vi.mocked(authenticatedFetch).mockImplementation(async (path, init) => {
      const pathname = new URL(String(path), "https://example.test").pathname;
      if (pathname.endsWith("/content")) return new Response(new Uint8Array([37, 80, 68, 70]));
      let result: unknown;
      if (pathname.endsWith("/comments")) {
        if (init?.method === "POST") {
          const write = JSON.parse(init.body as string);
          posted.push(write);
          result = {
            id: "comment",
            created_by: "owner@example.test",
            created_at: 0,
            status: "draft",
            ...write,
          };
        } else result = { data: [], next_cursor: null };
      } else
        result = {
          id: "file",
          filename: "document.pdf",
          title: "Project PDF",
          description: "",
          kind: "upload",
          content_type: "application/pdf",
          bytes: 4,
          folder: "",
          ticket_id: null,
          user_id: "owner@example.test",
          session_id: null,
          created_at: 0,
          url: "/v1/projects/project/files/file/content",
        };
      return new Response(JSON.stringify(result), {
        headers: { "Content-Type": "application/json" },
      });
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <ProjectFileViewer
            projectId="project"
            fileId="file"
            level={2}
            onClose={() => {}}
            onDeleted={() => {}}
          />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    const dialog = await screen.findByRole("dialog");
    const actions = dialog.querySelector<HTMLElement>("[data-pdf-comment-actions]")!;
    vi.spyOn(actions, "getBoundingClientRect").mockReturnValue(new DOMRect(100, 200, 500, 400));
    Object.defineProperties(actions, {
      offsetWidth: { value: 1000 },
      offsetHeight: { value: 800 },
      clientLeft: { value: 2 },
      clientTop: { value: 3 },
    });
    const text = await within(dialog).findByText("Selected PDF text");
    text.textContent = oversized ? "Selected text. ".repeat(40) : "Selected PDF text";
    const page = text.closest<HTMLElement>("[data-page-number]")!;
    vi.spyOn(page, "getBoundingClientRect").mockReturnValue(new DOMRect(300, 300, 600, 800));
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
    expect(dialog).toContainElement(add);
    expect(add).toHaveStyle({ left: "498px", top: "305px" });
    expect(add).toHaveClass("absolute", "pointer-events-auto");
    add.focus();
    expect(add).toHaveFocus();
    fireEvent.click(add);
    fireEvent.change(screen.getByLabelText("File comment"), {
      target: { value: "Review this selection" },
    });
    expect(
      screen.getByText(`Comment on selected range (${expected.start_index}–${expected.end_index})`),
    ).toBeInTheDocument();
    if (oversized) {
      expect(screen.getByRole("alert")).toHaveTextContent(
        "Select a smaller range, or clear selection",
      );
      expect(screen.getByRole("button", { name: "Post comment" })).toBeDisabled();
      fireEvent.submit(screen.getByLabelText("File comment").closest("form")!);
      expect(posted).toEqual([]);
      fireEvent.click(screen.getByRole("button", { name: "Clear selection" }));
      expect(screen.queryByRole("alert")).toBeNull();
      expect(screen.getByLabelText("File comment")).toHaveValue("Review this selection");
    }
    fireEvent.click(screen.getByRole("button", { name: "Post comment" }));
    await waitFor(() => expect(posted).toHaveLength(1));
    expect(posted[0]).toEqual({
      body: "Review this selection",
      ...(oversized ? { start_index: 0, end_index: 0, anchor_content: null } : expected),
    });
  },
);
