import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { useCanEdit } from "@/hooks/usePermissions";
import type { FileContentResponse } from "@/hooks/useFileContent";

vi.hoisted(() => {
  globalThis.Worker = vi.fn() as unknown as typeof Worker;
});
vi.mock("@/hooks/usePermissions", () => ({ useCanEdit: vi.fn(() => false) }));
vi.mock("react-pdf", () => ({
  pdfjs: { GlobalWorkerOptions: {} },
  Document: () => <p>PDF document</p>,
  Page: () => null,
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
