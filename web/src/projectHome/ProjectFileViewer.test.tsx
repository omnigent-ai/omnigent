import type { ReactNode } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import type * as ProjectTicketsApi from "@/lib/projectTicketsApi";
import { ProjectFileViewerHost } from "./ProjectFileViewer";

const PROJECT = "a".repeat(32);
const REPORT = "b".repeat(32);
const APPENDIX = "c".repeat(32);
const TITLES: Record<string, string> = { [REPORT]: "Weekly report", [APPENDIX]: "Appendix" };

vi.mock("@/lib/projectTicketsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof ProjectTicketsApi>()),
  getProjectFile: vi.fn(async (path: string) => {
    const id = path.split("/").pop()!;
    return { id, title: TITLES[id], filename: `${TITLES[id]}.md` };
  }),
}));

// The viewer itself is out of scope; render a link to the other file so a click can follow it.
vi.mock("@/shell/FileViewer", () => ({
  FileViewer: ({
    path,
    fileLink,
    onOpenInNewTab,
    headerEnd,
  }: {
    path: string;
    fileLink?: string;
    onOpenInNewTab?: () => void;
    headerEnd?: ReactNode;
  }) => (
    <div>
      <p>Viewing {path}</p>
      <p data-testid="file-link">{fileLink}</p>
      <button type="button" onClick={onOpenInNewTab}>
        Open in new tab
      </button>
      {headerEnd}
      <a href={`/v1/projects/${PROJECT}/files/${APPENDIX}/content`}>appendix link</a>
      <a href={`/v1/projects/${PROJECT}/files/${APPENDIX}/content`} download="Appendix.md">
        download appendix
      </a>
    </div>
  ),
}));

function SearchDisplay() {
  return <p data-testid="search">{useLocation().search}</p>;
}

function renderHost(search = `?artifact=${REPORT}`) {
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={[`/projects/${PROJECT}${search}`]}>
        <ProjectFileViewerHost projectId={PROJECT} />
        <SearchDisplay />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const fullScreen = () =>
  document.querySelector('[data-slot="dialog-content"]')?.hasAttribute("data-full-screen");

afterEach(() => {
  window.localStorage.clear();
  vi.unstubAllGlobals();
});

describe("ProjectFileViewerHost", () => {
  it("links to the file on its project page, with no other page state", async () => {
    renderHost(`?tab=files&folder=reports&artifact=${REPORT}`);
    const link = new URL((await screen.findByTestId("file-link")).textContent!);
    expect(link.origin).toBe(window.location.origin);
    expect(link.pathname).toBe(`/projects/${PROJECT}`);
    expect([...link.searchParams]).toEqual([["artifact", REPORT]]);
  });

  it("opens a new tab on the same link, full screen", async () => {
    const open = vi.fn();
    vi.stubGlobal("open", open);
    renderHost();
    fireEvent.click(await screen.findByRole("button", { name: "Open in new tab" }));
    const [href, target, features] = open.mock.calls[0];
    const link = new URL(href);
    expect(link.pathname).toBe(`/projects/${PROJECT}`);
    expect(link.searchParams.get("artifact")).toBe(REPORT);
    expect(link.searchParams.get("full")).toBe("1");
    expect([target, features]).toEqual(["_blank", "noopener"]);
  });

  it("toggles full screen, remembers the choice, and closes from its own button", async () => {
    const first = renderHost();
    await screen.findByText("Viewing Weekly report.md");
    expect(fullScreen()).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Full screen" }));
    expect(fullScreen()).toBe(true);
    expect(screen.getByRole("button", { name: "Exit full screen" })).toBeInTheDocument();
    first.unmount();

    renderHost();
    await screen.findByText("Viewing Weekly report.md");
    expect(fullScreen()).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(screen.queryByText("Viewing Weekly report.md")).not.toBeInTheDocument();
    expect(screen.getByTestId("search")).toHaveTextContent(/^$/);
  });

  it("opens full screen from a new-tab link and drops the flag on close", async () => {
    renderHost(`?artifact=${REPORT}&full=1`);
    await screen.findByText("Viewing Weekly report.md");
    expect(fullScreen()).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(screen.getByTestId("search")).toHaveTextContent(/^$/);
  });

  it("follows a link to another project file and offers Back to the first", async () => {
    renderHost();
    expect(await screen.findByText("Viewing Weekly report.md")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Back to/ })).not.toBeInTheDocument();

    fireEvent.click(screen.getByText("appendix link"));
    expect(await screen.findByText("Viewing Appendix.md")).toBeInTheDocument();

    fireEvent.click(await screen.findByRole("button", { name: "Back to Weekly report" }));
    expect(await screen.findByText("Viewing Weekly report.md")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Back to/ })).not.toBeInTheDocument();
  });

  it("leaves a download link alone so the file is saved, not opened", async () => {
    renderHost();
    expect(await screen.findByText("Viewing Weekly report.md")).toBeInTheDocument();
    const download = screen.getByText("download appendix");
    // fireEvent returns false when a handler called preventDefault.
    expect(fireEvent.click(download)).toBe(true);
    expect(screen.getByText("Viewing Weekly report.md")).toBeInTheDocument();
  });
});
