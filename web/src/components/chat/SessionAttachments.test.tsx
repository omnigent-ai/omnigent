import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { authenticatedFetch } from "@/lib/identity";
import type * as IdentityModule from "@/lib/identity";
import { SessionAttachmentsDialog, SessionAttachmentsPanel } from "./SessionAttachments";

vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  authenticatedFetch: vi.fn(),
}));

const LIST_URL = "/v1/sessions/session_1/resources/files?limit=1000&order=asc";

function storedFile(id: string, filename: string, bytes: number) {
  return { id, name: filename, metadata: { filename, bytes, created_at: 1_700_000_000 } };
}

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status });
}

function renderDialog(onClose = vi.fn()) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={queryClient}>
      <SessionAttachmentsDialog sessionId="session_1" onClose={onClose} />
    </QueryClientProvider>,
  );
}

function renderPanel() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={queryClient}>
      <SessionAttachmentsPanel sessionId="session_1" />
    </QueryClientProvider>,
  );
}

afterEach(() => vi.resetAllMocks());

describe("SessionAttachments", () => {
  it("lists the session's stored files and removes one", async () => {
    let stored = [
      storedFile("file_1", "report-01.zip", 2048),
      storedFile("file_2", "notes.txt", 5),
    ];
    vi.mocked(authenticatedFetch).mockImplementation(async (url, init) => {
      if (url === LIST_URL) return json({ data: stored, has_more: false });
      if (url === "/v1/sessions/session_1/resources/files/file_1" && init?.method === "DELETE") {
        stored = stored.filter((file) => file.id !== "file_1");
        return json({ id: "file_1", deleted: true });
      }
      throw new Error(`unexpected request ${url}`);
    });
    renderDialog();

    const list = await screen.findByRole("list", { name: "Stored attachments" });
    expect(within(list).getByText("report-01.zip")).toBeInTheDocument();
    expect(within(list).getByText(/^2 KB/)).toBeInTheDocument();
    expect(within(list).getByText("notes.txt")).toBeInTheDocument();
    expect(screen.getByText(/messages that include it can no longer open it/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Remove report-01.zip" }));

    await waitFor(() => expect(screen.queryByText("report-01.zip")).toBeNull());
    expect(screen.getByText("notes.txt")).toBeInTheDocument();
    expect(authenticatedFetch).toHaveBeenCalledWith(
      "/v1/sessions/session_1/resources/files/file_1",
      { method: "DELETE" },
    );
  });

  it("keeps the file listed and shows the server's reason when removal fails", async () => {
    vi.mocked(authenticatedFetch).mockImplementation(async (url, init) => {
      if (url === LIST_URL) {
        return json({ data: [storedFile("file_1", "report-01.zip", 10)], has_more: false });
      }
      if (init?.method === "DELETE") return json({ detail: "Edit access required" }, 403);
      throw new Error(`unexpected request ${url}`);
    });
    renderDialog();

    fireEvent.click(await screen.findByRole("button", { name: "Remove report-01.zip" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Couldn’t remove report-01.zip: Edit access required",
    );
    expect(screen.getByText("report-01.zip")).toBeInTheDocument();
  });

  it("offers Retry when the list cannot load", async () => {
    vi.mocked(authenticatedFetch)
      .mockResolvedValueOnce(json({ detail: "Session unavailable" }, 503))
      .mockResolvedValueOnce(json({ data: [], has_more: false }));
    renderDialog();

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Couldn’t load attachments: Session unavailable",
    );
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));

    expect(await screen.findByText("This session has no stored attachments.")).toBeInTheDocument();
  });

  it("removes a file from the inline panel", async () => {
    let stored = [storedFile("file_1", "report-01.zip", 10)];
    vi.mocked(authenticatedFetch).mockImplementation(async (url, init) => {
      if (url === LIST_URL) return json({ data: stored, has_more: false });
      if (init?.method === "DELETE") {
        stored = [];
        return json({ id: "file_1", deleted: true });
      }
      throw new Error(`unexpected request ${url}`);
    });
    renderPanel();

    const panel = screen.getByRole("region", { name: "Session attachments" });
    fireEvent.click(await within(panel).findByRole("button", { name: "Remove report-01.zip" }));

    expect(
      await within(panel).findByText("This session has no stored attachments."),
    ).toBeInTheDocument();
  });
});
