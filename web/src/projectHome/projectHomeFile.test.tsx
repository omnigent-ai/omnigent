import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import type * as Identity from "@/lib/identity";
import { authenticatedFetch } from "@/lib/identity";
import type { ProjectFile } from "@/lib/projectTicketsApi";
import { isHtmlProjectFile, ProjectHomePageView } from "./projectHomeFile";
import { ProjectHomeTabs } from "./ProjectSummary";

const PAGE_HTML = "<html><head></head><body><h1>Factory status</h1></body></html>";

vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof Identity>()),
  authenticatedFetch: vi.fn(async () => new Response(PAGE_HTML, { status: 200 })),
}));

const PAGE: ProjectFile = {
  id: "f1",
  filename: "status.html",
  title: "Factory status",
  bytes: 64,
  content_type: "text/html",
  created_at: 1_700_000_000,
  kind: "artifact",
  ticket_id: null,
  url: "/v1/projects/p1/files/f1/content",
  in_project: true,
  folder: "",
};

function renderHome(canChoose: boolean, onStopUsing = vi.fn()) {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter>
        <ProjectHomePageView
          projectId="p1"
          file={PAGE}
          canChoose={canChoose}
          onStopUsing={onStopUsing}
          renderToolbar={(controls) => (
            <ProjectHomeTabs view="home" onChange={() => {}} showHome end={controls} />
          )}
        />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return onStopUsing;
}

afterEach(() => vi.clearAllMocks());

describe("project Home page", () => {
  it("takes only HTML files", () => {
    expect(isHtmlProjectFile({ filename: "status.html", content_type: "text/html" })).toBe(true);
    expect(isHtmlProjectFile({ filename: "status.HTM", content_type: null })).toBe(true);
    expect(isHtmlProjectFile({ filename: "notes.md", content_type: "text/markdown" })).toBe(false);
  });

  it("renders the file in an opaque-origin sandbox", async () => {
    renderHome(false);
    const frame = await screen.findByTitle("Factory status");
    expect(frame.tagName).toBe("IFRAME");
    const sandbox = frame.getAttribute("sandbox") ?? "";
    expect(sandbox).toContain("allow-scripts");
    expect(sandbox).not.toContain("allow-same-origin");
    expect(frame.getAttribute("srcdoc")).toContain("<h1>Factory status</h1>");
    // A member sees the page but can't change it.
    expect(screen.queryByRole("button", { name: "Home page options" })).toBeNull();
    const toolbar = screen.getByRole("tablist", { name: "Project views" }).parentElement!;
    expect(within(toolbar).getByText("Factory status")).toBeVisible();
    expect(within(toolbar).getByText(/status\.html/)).toBeVisible();
    expect(toolbar.querySelector("time")).not.toBeNull();
    expect(within(toolbar).getByRole("button", { name: "Refresh Home page" })).toBeVisible();
    expect(within(toolbar).getByRole("button", { name: "Open" })).toBeVisible();
  });

  it("refreshes in place to the file's latest version, still sandboxed", async () => {
    renderHome(false);
    const frame = await screen.findByTitle("Factory status");
    expect(frame.getAttribute("srcdoc")).toContain("<h1>Factory status</h1>");
    expect(screen.getByTestId("project-home").querySelector("time")).not.toBeNull();
    // An agent re-saves the file; Refresh shows the new version without a page reload.
    vi.mocked(authenticatedFetch).mockImplementationOnce(
      async () => new Response(PAGE_HTML.replace("Factory status", "Build 2"), { status: 200 }),
    );
    const calls = vi.mocked(authenticatedFetch).mock.calls.length;
    await userEvent.click(screen.getByRole("button", { name: "Refresh Home page" }));
    await waitFor(() =>
      expect(screen.getByTitle("Factory status").getAttribute("srcdoc")).toContain(
        "<h1>Build 2</h1>",
      ),
    );
    expect(vi.mocked(authenticatedFetch).mock.calls.length).toBeGreaterThan(calls);
    expect(screen.getByTitle("Factory status").getAttribute("sandbox")).not.toContain(
      "allow-same-origin",
    );
  });

  it("lets the owner stop using it", async () => {
    const onStopUsing = renderHome(true);
    await screen.findByTitle("Factory status");
    await userEvent.click(screen.getByRole("button", { name: "Home page options" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Stop using as Home page" }));
    await waitFor(() => expect(onStopUsing).toHaveBeenCalledOnce());
  });
});
