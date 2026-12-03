import { ProjectPanelLayout } from "./ProjectPanelLayout";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as api from "@/lib/projectTicketsApi";
import type { ProjectFile } from "@/lib/projectTicketsApi";
import * as conversations from "@/hooks/useConversations";
import * as projectsApi from "@/lib/projectsApi";
import { childFolders, parentFolder, ProjectFilesView } from "./ProjectFilesView";

vi.mock("@/hooks/useConversations", async (importOriginal) => ({
  ...(await importOriginal<typeof conversations>()),
  useProjects: vi.fn(() => ({ data: [] })),
}));
vi.mock("@/lib/projectsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof projectsApi>()),
  getProject: vi.fn(async () => ({ id: "p", config: { model: "m", home_page: "old" } })),
  updateProjectConfig: vi.fn(async () => ({})),
}));

vi.mock("@/lib/projectTicketsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof api>()),
  listProjectLibrary: vi.fn(),
  createProjectFolder: vi.fn(async (_projectId: string, path: string) => path),
  saveProjectLink: vi.fn(),
  updateProjectFile: vi.fn(),
  uploadProjectFile: vi.fn(),
}));

function file(id: string, folder: string, fields: Partial<ProjectFile> = {}): ProjectFile {
  return {
    id,
    filename: `${id}.md`,
    title: id,
    bytes: 2048,
    content_type: "text/markdown",
    created_at: 1_700_000_000,
    kind: "artifact",
    ticket_id: null,
    url: `/v1/projects/p/files/${id}/content`,
    in_project: true,
    folder,
    ...fields,
  };
}

function Location() {
  return <output aria-label="location">{useLocation().search}</output>;
}

function renderView(entry = "/projects/Launch?tab=files") {
  render(
    <QueryClientProvider
      client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
    >
      <MemoryRouter initialEntries={[entry]}>
        <ProjectPanelLayout title="Files" onClose={() => {}}>
          <ProjectFilesView projectId="p" projectName="Launch" />
        </ProjectPanelLayout>
        <Location />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.mocked(api.listProjectLibrary).mockResolvedValue({
    files: [
      file("notes", ""),
      file("spec", "design"),
      file("evidence", "design", { ticket_id: "t1" }),
    ],
    folders: ["design", "design/research"],
  });
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("Home page", () => {
  it("lets the owner make an HTML file the project's Home page", async () => {
    vi.mocked(conversations.useProjects).mockReturnValue({
      data: [{ id: "p", name: "Launch", owner_user_id: null, home_page: "notes" }],
    } as unknown as ReturnType<typeof conversations.useProjects>);
    vi.mocked(api.listProjectLibrary).mockResolvedValue({
      files: [
        file("notes", "", { filename: "notes.html", content_type: "text/html" }),
        file("status", "", { filename: "status.html", content_type: "text/html" }),
        file("plan", ""),
      ],
      folders: [],
    });
    renderView();
    const rows = await screen.findAllByTestId("project-file-row");
    // The current Home page is marked, and only HTML files can become it.
    expect(within(rows[0]).getByText("Home page")).toBeInTheDocument();
    await userEvent.click(within(rows[2]).getByRole("button", { name: "Actions for plan" }));
    expect(screen.queryByRole("menuitem", { name: /Home page/ })).toBeNull();
    await userEvent.keyboard("{Escape}");
    await userEvent.click(within(rows[1]).getByRole("button", { name: "Actions for status" }));
    await userEvent.click(await screen.findByRole("menuitem", { name: "Use as Home page" }));
    await waitFor(() =>
      expect(projectsApi.updateProjectConfig).toHaveBeenCalledWith("p", {
        model: "m",
        home_page: "status",
      }),
    );
  });

  it("offers no Home page choice to a member", async () => {
    vi.mocked(conversations.useProjects).mockReturnValue({
      data: [{ id: "p", name: "Launch", owner_user_id: "owner@example.com" }],
    } as unknown as ReturnType<typeof conversations.useProjects>);
    vi.mocked(api.listProjectLibrary).mockResolvedValue({
      files: [file("status", "", { filename: "status.html", content_type: "text/html" })],
      folders: [],
    });
    renderView();
    const [row] = await screen.findAllByTestId("project-file-row");
    await userEvent.click(within(row).getByRole("button", { name: "Actions for status" }));
    expect(await screen.findByRole("menuitem", { name: "Rename…" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: /Home page/ })).toBeNull();
  });
});

describe("folder paths", () => {
  it("finds a path's parent and a folder's direct children", () => {
    expect(parentFolder("design/research")).toBe("design");
    expect(parentFolder("design")).toBe("");
    expect(childFolders(["design", "design/research", "launch", "launch/a/b"], "")).toEqual([
      "design",
      "launch",
    ]);
  });
});

describe("ProjectFilesView", () => {
  it("keeps actions in the title bar and navigates folders from the panel picker", async () => {
    const user = userEvent.setup();
    renderView();
    const heading = await screen.findByRole("heading", { name: "Files (5)" });
    const header = heading.parentElement!;
    expect(within(header).getByRole("button", { name: "Upload" })).toBeVisible();
    expect(within(header).getByRole("button", { name: "New" })).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Folders" }));
    const picker = screen.getByRole("dialog", { name: "Choose folder" });
    await user.click(within(picker).getByRole("button", { name: "design" }));
    expect(screen.queryByRole("dialog", { name: "Choose folder" })).toBeNull();
    expect(screen.getByLabelText("location")).toHaveTextContent("folder=design");
    expect(screen.getByRole("region", { name: "Files in this folder" })).toHaveTextContent("spec");
  });

  it("shows the open folder's subfolders and files, and opens a folder in the link", async () => {
    const user = userEvent.setup();
    renderView();
    const list = await screen.findByRole("region", { name: "Files in this folder" });
    expect(await within(list).findAllByTestId("project-folder-row")).toHaveLength(1);
    expect(within(list).getByText("notes")).toBeInTheDocument();
    expect(within(list).queryByText("spec")).toBeNull();
    // The tree names the project at the top and nests folders.
    const tree = screen.getByRole("navigation", { name: "Folders" });
    expect(within(tree).getByRole("button", { name: "Launch" })).toHaveAttribute(
      "aria-current",
      "page",
    );

    await user.click(within(list).getByRole("button", { name: /^design/ }));
    expect(screen.getByLabelText("location")).toHaveTextContent("folder=design");
    expect(within(list).getByText("spec")).toBeInTheDocument();
    // A ticket's file filed here can go back to its ticket only.
    await user.click(screen.getByRole("button", { name: "Actions for evidence" }));
    expect(await screen.findByRole("menuitem", { name: "Keep on its ticket only" })).toBeVisible();
  });

  it("creates a folder inside the open one", async () => {
    const user = userEvent.setup();
    renderView("/projects/Launch?tab=files&folder=design");
    await user.click(await screen.findByRole("button", { name: "New" }));
    await user.click(await screen.findByRole("menuitem", { name: "Folder…" }));
    await user.type(screen.getByRole("textbox", { name: "Name" }), "specs");
    await user.click(screen.getByRole("button", { name: "Create" }));
    await waitFor(() => expect(api.createProjectFolder).toHaveBeenCalledWith("p", "design/specs"));
  });

  it("moves a file to the folder picked", async () => {
    const user = userEvent.setup();
    vi.mocked(api.updateProjectFile).mockResolvedValue(file("notes", "design/research"));
    renderView();
    await user.click(await screen.findByRole("button", { name: "Actions for notes" }));
    await user.click(await screen.findByRole("menuitem", { name: "Move to…" }));
    await user.click(screen.getByRole("radio", { name: "research" }));
    await user.click(screen.getByRole("button", { name: "Move here" }));
    await waitFor(() =>
      expect(api.updateProjectFile).toHaveBeenCalledWith("p", "notes", {
        folder: "design/research",
      }),
    );
  });

  it("opens a saved link in a new tab and offers no download", async () => {
    vi.mocked(api.listProjectLibrary).mockResolvedValue({
      files: [
        file("guide", "", {
          kind: "link",
          title: "Onboarding guide",
          bytes: 0,
          content_type: "text/uri-list",
          link_url: "https://docs.google.com/document/d/abc/edit",
        }),
        // A link whose address isn't a web link never renders as one.
        file("unsafe", "", { kind: "link", title: "Unsafe", link_url: "javascript:alert(1)" }),
      ],
      folders: [],
    });
    renderView();
    const link = await screen.findByRole("link", { name: /Onboarding guide/ });
    expect(link).toHaveAttribute("href", "https://docs.google.com/document/d/abc/edit");
    expect(link).toHaveAttribute("target", "_blank");
    expect(link).toHaveAttribute("rel", "noopener noreferrer");
    expect(within(link).getByText("Google Doc")).toBeInTheDocument();
    expect(within(link).queryByText(/\bB$/)).toBeNull();
    expect(screen.queryByRole("link", { name: /Unsafe/ })).toBeNull();
  });

  it("adds a link to the open folder", async () => {
    const user = userEvent.setup();
    vi.mocked(api.saveProjectLink).mockResolvedValue(file("guide", "design", { kind: "link" }));
    renderView("/projects/Launch?tab=files&folder=design");
    await user.click(await screen.findByRole("button", { name: "New" }));
    await user.click(await screen.findByRole("menuitem", { name: "Link…" }));
    const add = screen.getByRole("button", { name: "Add link" });
    await user.type(screen.getByRole("textbox", { name: "Link" }), "javascript:alert(1)");
    expect(add).toBeDisabled();
    await user.clear(screen.getByRole("textbox", { name: "Link" }));
    await user.type(screen.getByRole("textbox", { name: "Link" }), "https://wiki.example.com/x");
    await user.type(screen.getByRole("textbox", { name: "Name" }), "Runbook");
    await user.click(add);
    await waitFor(() =>
      expect(api.saveProjectLink).toHaveBeenCalledWith("p", {
        url: "https://wiki.example.com/x",
        title: "Runbook",
        folder: "design",
      }),
    );
  });

  it("uploads into the open folder", async () => {
    const user = userEvent.setup();
    vi.mocked(api.uploadProjectFile).mockResolvedValue(file("plan", "design"));
    renderView("/projects/Launch?tab=files&folder=design");
    await screen.findByText("spec");
    const doc = new File(["# Plan"], "plan.md", { type: "text/markdown" });
    await user.upload(screen.getByTestId("project-files-upload"), doc);
    await waitFor(() => expect(api.uploadProjectFile).toHaveBeenCalledWith("p", doc, "design"));
  });
});
