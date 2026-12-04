import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";
import { useCanEdit } from "@/hooks/usePermissions";
import type { FileContentResponse } from "@/hooks/useFileContent";

vi.hoisted(() => {
  globalThis.Worker = vi.fn() as unknown as typeof Worker;
});
vi.mock("@/hooks/usePermissions", () => ({ useCanEdit: vi.fn(() => false) }));
vi.mock("react-pdf", () => ({
  pdfjs: { GlobalWorkerOptions: {} },
  Document: ({
    children,
    onLoadSuccess,
  }: {
    children: ReactNode;
    onLoadSuccess: (doc: { numPages: number }) => void;
  }) => (
    <div>
      <p>PDF document</p>
      <button type="button" onClick={() => onLoadSuccess({ numPages: 1 })}>
        Load PDF
      </button>
      {children}
    </div>
  ),
  Page: ({ children, pageNumber }: { children: ReactNode; pageNumber: number }) => (
    <div data-page-number={pageNumber}>
      <span>Selected PDF text</span>
      {children}
    </div>
  ),
}));

import { PdfDocumentViewer, PdfViewer } from "./PdfViewer";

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
});

it("uses explicit project permissions without looking up a synthetic session", () => {
  render(<PdfDocumentViewer data={data} canComment={false} />);
  expect(screen.getByText("PDF document")).toBeInTheDocument();
  expect(useCanEdit).not.toHaveBeenCalled();
});

it("retains session permission lookup for workspace PDFs", () => {
  render(<PdfViewer data={data} conversationId="session" />);
  expect(useCanEdit).toHaveBeenCalledWith("session");
});

it.each([false, true])("gates PDF selection comments with canComment=%s", (canComment) => {
  const select = vi.fn();
  render(<PdfDocumentViewer data={data} canComment={canComment} onSetActiveSelection={select} />);
  fireEvent.click(screen.getByRole("button", { name: "Load PDF" }));
  const text = screen.getByText("Selected PDF text");
  const page = text.closest<HTMLElement>("[data-page-number]")!;
  vi.spyOn(page, "getBoundingClientRect").mockReturnValue(new DOMRect(0, 0, 600, 800));
  const range = document.createRange();
  range.selectNodeContents(text);
  Object.defineProperty(range, "getClientRects", { value: () => [new DOMRect(10, 20, 100, 15)] });
  window.getSelection()!.addRange(range);
  fireEvent.mouseUp(text);
  const add = screen.queryByRole("button", { name: "Add comment" });
  expect(add !== null).toBe(canComment);
  if (add) {
    fireEvent.click(add);
    expect(select).toHaveBeenCalledOnce();
  } else expect(select).not.toHaveBeenCalled();
});
