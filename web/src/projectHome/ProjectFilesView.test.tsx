import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as api from "@/lib/projectTicketsApi";
import type { ProjectFile } from "@/lib/projectTicketsApi";
import { childFolders, parentFolder, ProjectFilesView } from "./ProjectFilesView";

vi.mock("@/lib/projectTicketsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof api>()),
  listProjectLibrary: vi.fn(),
  createProjectFolder: vi.fn(async (_projectId: string, path: string) => path),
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
        <ProjectFilesView projectId="p" projectName="Launch" />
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
    await user.click(await screen.findByRole("button", { name: "New folder" }));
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
