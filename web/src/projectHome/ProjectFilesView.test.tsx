// Guards file permissions, previews, mutations and navigation through the HTTP adapters.
import { readFileViewPreferences } from "@/lib/fileViewPreferences";
import type { Editor } from "@tiptap/core";
import { SidebarDataProvider } from "@/hooks/useSidebarData";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  BrowserRouter,
  MemoryRouter,
  Routes,
  Route,
  useNavigate,
  useLocation,
} from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useEffect, useLayoutEffect, useMemo, useState } from "react";
import type * as IdentityModule from "@/lib/identity";
import type * as FileContentModule from "@/hooks/useFileContent";
import { fetchFileContent, downloadApiFile } from "@/hooks/useFileContent";
import { authenticatedFetch, getCurrentUserId } from "@/lib/identity";
import { factoryKeys, type ProjectFile } from "@/lib/factoryApi";
import { LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ } from "@/lib/permissionsApi";
import { ApiError } from "@/lib/sessionsApi";
import { ProjectFilesView, projectFolderPaths } from "./ProjectFilesView";
import { FactoryTicketAttachments } from "./FactoryTicketAttachments";
import { ProjectFileViewerHost, ProjectFileViewer } from "./ProjectFileViewer";
import { encodePdfAnchor } from "@/shell/pdfCommentHelpers";
import type { ActiveSelection } from "@/shell/codeViewerHelpers";
import { FileViewerContext } from "@/shell/FileViewerContext";

const { pdfSelectionEffect } = vi.hoisted(() => ({ pdfSelectionEffect: vi.fn() }));

vi.mock("@/hooks/useFileContent", async (importOriginal) => ({
  ...(await importOriginal<typeof FileContentModule>()),
  downloadApiFile: vi.fn(),
}));
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  authenticatedFetch: vi.fn(),
  getCurrentUserId: vi.fn(() => "owner@example.test"),
  subscribeIdentity: () => () => {},
}));
vi.mock("@/shell/PdfViewer", () => ({
  PdfDocumentViewer: ({
    data,
    canComment,
    comments,
    activeSelection,
  }: {
    data: Blob;
    canComment: boolean;
    comments: { anchor_content: string | null }[];
    activeSelection: ActiveSelection | null;
  }) => {
    useEffect(() => {
      if (activeSelection) pdfSelectionEffect();
    }, [activeSelection]);
    return (
      <p>
        PDF {typeof data.arrayBuffer === "function" ? "blob" : "unknown"} {String(canComment)}{" "}
        {JSON.stringify(comments.map((comment) => comment.anchor_content))}
      </p>
    );
  },
}));

const file: ProjectFile = {
  id: "file",
  filename: "[redacted]",
  title: "Design notes",
  description: "",
  kind: "upload",
  content_type: "text/plain",
  bytes: 12,
  ticket_id: null,
  session_id: null,
  user_id: "owner@example.test",
  folder: "",
  created_at: 0,
  url: "/v1/projects/project/files/file/content",
};
const base = "/v1/projects/project";
const page = (data: unknown[], next_cursor: string | null = null) => ({ data, next_cursor });
const json = (value: unknown, status = 200) =>
  new Response(JSON.stringify(value), { status, headers: { "Content-Type": "application/json" } });
const comment = {
  id: "comment",
  conversation_id: "scope",
  path: "file",
  start_index: 17,
  end_index: 25,
  body: "Review this",
  anchor_content: "__pdf__[redacted]",
  status: "draft",
  created_by: "owner@example.test",
  created_at: 0,
  updated_at: 0,
};

function serve(
  override?: (
    path: string,
    init?: RequestInit,
    url?: URL,
  ) => Response | undefined | Promise<Response | undefined>,
) {
  vi.mocked(authenticatedFetch).mockImplementation(async (path, init) => {
    const url = new URL(String(path), "https://example.test");
    const response = await override?.(url.pathname, init, url);
    if (response) return response;
    if (url.pathname === `${base}/files`) return json(page([file]));
    if (url.pathname === `${base}/files/folders`)
      return json(page([{ path: "design/research", created_at: 0 }]));
    if (url.pathname.endsWith("/attachments"))
      return json(
        page([
          {
            event_id: "event",
            position: 1,
            output: { file_id: file.id },
            file: { ...file, ticket_id: "ticket" },
          },
        ]),
      );
    if (url.pathname === `${base}/files/file`) return json(file);
    if (url.pathname.endsWith("/comments")) return json(page([]));
    if (url.pathname.endsWith("/content"))
      return new Response("<script>unsafe()</script>", {
        headers: { "Content-Type": "text/plain" },
      });
    return json({ error: { message: "Missing file", code: "not_found" } }, 404);
  });
}

function show(
  ui: React.ReactNode,
  client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  }),
  initialEntries = ["/"],
) {
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={initialEntries}>
        <SidebarDataProvider identityReady={false}>{ui}</SidebarDataProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return client;
}

function LocationState() {
  return <output data-testid="viewer-url">{useLocation().search}</output>;
}

async function fileAction(name: string) {
  if (!screen.queryByRole("button", { name })) {
    fireEvent.pointerDown(await screen.findByRole("button", { name: "File actions" }), {
      button: 0,
      ctrlKey: false,
    });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Manage file…" }));
  }
  return screen.findByRole("button", { name });
}

async function moveDestination() {
  if (!screen.queryByLabelText("Move to folder")) {
    fireEvent.pointerDown(await screen.findByRole("button", { name: "File actions" }), {
      button: 0,
      ctrlKey: false,
    });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Manage file…" }));
  }
  return screen.getByLabelText("Move to folder");
}

beforeEach(() => {
  window.sessionStorage.clear();
  window.localStorage.removeItem("omnigent:file-view-preferences");
  vi.mocked(getCurrentUserId).mockReturnValue("owner@example.test");
  vi.mocked(downloadApiFile).mockResolvedValue();
  serve();
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("Factory files", () => {
  it("includes inferred parents without duplicating registered folders", () => {
    expect(projectFolderPaths(["design/research", "design", "design/research", ""])).toEqual([
      "design",
      "design/research",
    ]);
  });

  // Hosted permission changes must conceal writes without discarding readable content or edits.
  it.each([
    { source: "files", dirty: false, checkOrdering: false },
    { source: "files", dirty: false, checkOrdering: true },
    { source: "folders", dirty: false },
    { source: "attachments", dirty: false },
    { source: "files", dirty: true },
    { source: "attachments", dirty: true },
    { source: "files", dirty: false, management: "move" },
    { source: "files", dirty: false, management: "delete" },
  ])(
    "lets Viewers browse files and inferred folders without write controls: %j",
    async ({ source, dirty, checkOrdering, management }) => {
      const markdown = dirty || !!management;
      const sourceKey =
        source === "attachments"
          ? factoryKeys.ticketAttachments("project", "ticket")
          : source === "folders"
            ? factoryKeys.folders("project")
            : factoryKeys.fileList("project");
      const sourcePath =
        source === "attachments"
          ? `${base}/tickets/ticket/attachments`
          : source === "folders"
            ? `${base}/files/folders`
            : `${base}/files`;
      const reads = { source: 0, detail: 0, content: 0, comments: 0, saves: 0 };
      let refused = false;
      let holdMetadata = false;
      let finishMetadata: (() => void) | undefined;
      serve(async (path, init) => {
        if (path === sourcePath && (!init?.method || init.method === "GET")) {
          reads.source += 1;
          if (refused)
            return json({ error: { code: "forbidden", message: "Origin list refused" } }, 403);
        }
        if (path === `${base}/files/file`) {
          reads.detail += 1;
          if (holdMetadata)
            await new Promise<void>((resolve) => {
              finishMetadata = resolve;
            });
          return json(
            markdown ? { ...file, filename: "notes.md", content_type: "text/markdown" } : file,
          );
        }
        if (path.endsWith("/content")) {
          reads.content += 1;
          if (markdown)
            return new Response("# Notes\n\nServer text.\n", {
              headers: { "Content-Type": "text/markdown" },
            });
        }
        if (path.endsWith("/comments")) {
          reads.comments += 1;
          return json(
            page([
              {
                ...comment,
                body: "Cached comment",
                start_index: 0,
                end_index: 0,
                anchor_content: null,
              },
            ]),
          );
        }
        if (path === `${base}/files` && init?.method === "POST") {
          reads.saves += 1;
          return json({ error: { code: "forbidden", message: "Save refused" } }, 403);
        }
        return undefined;
      });
      const level = markdown ? LEVEL_EDIT : LEVEL_READ;
      let setLevel!: (next: number) => void;
      function HostedFileSurface() {
        const [currentLevel, updateLevel] = useState(level);
        setLevel = updateLevel;
        return (
          <>
            {checkOrdering && <LocationState />}
            <ProjectFileViewerHost projectId="project" level={currentLevel} />
            {source === "attachments" ? (
              <FactoryTicketAttachments
                projectId="project"
                ticketId="ticket"
                level={currentLevel}
                canEdit={currentLevel === LEVEL_EDIT}
              />
            ) : (
              <ProjectFilesView
                projectId="project"
                projectName="Example"
                level={currentLevel}
                canEdit={currentLevel === LEVEL_EDIT}
              />
            )}
          </>
        );
      }
      const client = show(<HostedFileSurface />);
      expect(await screen.findByRole("button", { name: /Design notes/ })).toBeInTheDocument();
      if (source === "files" && !dirty && !management) {
        fireEvent.click(screen.getByRole("button", { name: /Open folder design/ }));
        expect(
          await screen.findByRole("button", { name: /Open folder research/ }),
        ).toBeInTheDocument();
        expect(screen.queryByRole("button", { name: "Upload" })).toBeNull();
        expect(screen.queryByLabelText("Upload project file")).toBeNull();
        expect(screen.queryByRole("button", { name: "New" })).toBeNull();
        fireEvent.click(screen.getByRole("button", { name: "Example" }));
      }
      fireEvent.click(await screen.findByRole("button", { name: /Design notes/ }));
      const content = await screen.findByText(
        markdown ? "Server text." : "<script>unsafe()</script>",
      );
      await screen.findByText("Cached comment");
      expect(screen.getAllByRole("dialog")).toHaveLength(1);
      if (management) {
        const move = await fileAction("Move");
        fireEvent.change(screen.getByLabelText("Move to folder"), { target: { value: "archive" } });
        let writeControl = move;
        if (management === "delete") {
          fireEvent.click(screen.getByRole("button", { name: "Delete file…" }));
          writeControl = await screen.findByRole("button", { name: "Delete permanently" });
        }
        expect(writeControl).toBeEnabled();
        const writes = () =>
          vi
            .mocked(authenticatedFetch)
            .mock.calls.filter(([, init]) => init?.method && init.method !== "GET").length;
        const before = writes();
        act(() => setLevel(LEVEL_READ));
        await waitFor(() => {
          expect(screen.queryByRole("button", { name: "Delete permanently" })).toBeNull();
          expect(screen.queryByLabelText("Move to folder")).toBeNull();
        });
        expect(screen.queryByRole("heading", { name: "Permanently delete this file?" })).toBeNull();
        expect(screen.getByText("Server text.")).toBeVisible();
        fireEvent.click(writeControl);
        expect(writes()).toBe(before);
        fireEvent.pointerDown(screen.getByRole("button", { name: "File actions" }), {
          button: 0,
          ctrlKey: false,
        });
        expect(screen.queryByRole("menuitem", { name: "Manage file…" })).toBeNull();
        return;
      }
      let editor: Editor | undefined;
      let unsaved: string | undefined;
      if (dirty) {
        editor = (content.closest(".tiptap") as HTMLElement & { editor: Editor }).editor;
        act(() => editor!.commands.focus("end", { scrollIntoView: false }));
        await waitFor(() => expect(editor!.isFocused).toBe(true));
        act(() => editor!.commands.insertContent(" Retain this hosted edit."));
        await screen.findByText("Retry", { exact: true });
        unsaved = editor.getHTML();
        await fileAction("Move");
        expect(screen.getByLabelText("Move to folder")).toBeVisible();
        if (source === "files") {
          fireEvent.click(screen.getByRole("button", { name: "Delete file…" }));
          await screen.findByRole("heading", { name: "Permanently delete this file?" });
        }
      } else {
        expect(screen.queryByLabelText("File comment")).toBeNull();
        fireEvent.pointerDown(screen.getByRole("button", { name: "File actions" }), {
          button: 0,
          ctrlKey: false,
        });
        expect(screen.getByRole("menuitem", { name: "Find in file" })).toBeInTheDocument();
        expect(screen.queryByRole("menuitem", { name: "Manage file…" })).toBeNull();
        if (source !== "folders")
          fireEvent.keyDown(screen.getByRole("menuitem", { name: "Find in file" }), {
            key: "Escape",
          });
      }
      const conceal = async () => {
        await waitFor(() => {
          if (dirty) expect(screen.getByText(/Retain this hosted edit/)).not.toBeVisible();
          else expect(screen.queryByText("<script>unsafe()</script>")).toBeNull();
        });
        expect(screen.queryByText("Cached comment")).toBeNull();
        expect(screen.queryByRole("button", { name: "File actions" })).toBeNull();
        expect(screen.queryByRole("menuitem", { name: "Find in file" })).toBeNull();
        expect(screen.queryByRole("button", { name: "Delete permanently" })).toBeNull();
        expect(screen.queryByRole("textbox", { name: "Move to folder" })).toBeNull();
        expect(screen.queryByLabelText("File comment")).toBeNull();
        if (editor) {
          expect(editor.isDestroyed).toBe(false);
          await waitFor(() => expect(editor!.isEditable).toBe(false));
        }
      };
      const beforeRefusal = { ...reads };
      refused = true;
      await client.invalidateQueries({ queryKey: sourceKey, exact: true });
      await conceal();
      expect(reads).toEqual({ ...beforeRefusal, source: beforeRefusal.source + 1 });
      expect(client.getQueryState(factoryKeys.file("project", "file"))?.status).toBe("success");
      expect(
        client.getQueryState([...factoryKeys.file("project", "file"), "content", "viewer"])?.status,
      ).toBe("success");
      if (dirty && source === "attachments") {
        const beforeListRecovery = { ...reads };
        refused = false;
        await client.invalidateQueries({ queryKey: sourceKey, exact: true });
        await conceal();
        expect(reads).toEqual({ ...beforeListRecovery, source: beforeListRecovery.source + 1 });
      }
      if (dirty && source === "files") {
        const beforePendingRetry = { ...reads };
        holdMetadata = true;
        refused = false;
        fireEvent.click(screen.getByRole("button", { name: "Retry file" }));
        await waitFor(() => expect(finishMetadata).toBeTypeOf("function"));
        refused = true;
        await client.invalidateQueries({ queryKey: sourceKey, exact: true });
        act(() => {
          holdMetadata = false;
          finishMetadata!();
        });
        await waitFor(() =>
          expect(screen.getByRole("button", { name: "Retry file" })).toBeEnabled(),
        );
        await conceal();
        expect(reads).toEqual({
          ...beforePendingRetry,
          source: beforePendingRetry.source + 1,
          detail: beforePendingRetry.detail + 1,
          content: beforePendingRetry.content + 1,
          comments: beforePendingRetry.comments + 1,
        });
      }
      const beforeRetry = { ...reads };
      refused = false;
      fireEvent.click(screen.getByRole("button", { name: "Retry file" }));
      await waitFor(() =>
        expect(
          screen.getByText(dirty ? /Retain this hosted edit/ : "<script>unsafe()</script>"),
        ).toBeVisible(),
      );
      await screen.findByText("Cached comment");
      expect(reads).toEqual({
        ...beforeRetry,
        detail: beforeRetry.detail + 1,
        content: beforeRetry.content + 1,
        comments: beforeRetry.comments + 1,
      });
      if (dirty && source === "attachments")
        expect(client.getQueryState(sourceKey)?.error).toBeNull();
      else expect(client.getQueryState(sourceKey)?.error).toMatchObject({ status: 403 });
      if (editor) {
        expect(editor.isDestroyed).toBe(false);
        expect(editor.getHTML()).toBe(unsaved);
        expect(editor.isEditable).toBe(true);
      }
      const beforeNewRefusal = { ...reads };
      refused = true;
      await client.invalidateQueries({ queryKey: sourceKey, exact: true });
      await conceal();
      expect(reads).toEqual({ ...beforeNewRefusal, source: beforeNewRefusal.source + 1 });
      if (checkOrdering) {
        const reopen = async () => {
          fireEvent.click(screen.getByRole("button", { name: "Close" }));
          // The host closes after Radix's deferred autofocus cleanup, not DOM removal.
          await waitFor(() => {
            expect(screen.queryByRole("dialog")).toBeNull();
            expect(screen.getByTestId("viewer-url")).not.toHaveTextContent("artifact=");
          });
          fireEvent.click(await screen.findByRole("button", { name: /Design notes/ }));
        };
        const beforeStaleSuccess = { ...reads };
        act(() => {
          client.setQueryData(sourceKey, client.getQueryData(sourceKey), { updatedAt: 1 });
        });
        await conceal();
        expect(reads).toEqual(beforeStaleSuccess);
        await reopen();
        await screen.findByRole("button", { name: "Retry file" });
        await conceal();
        refused = false;
        await client.invalidateQueries({ queryKey: sourceKey, exact: true });
        await conceal();
        await reopen();
        expect(await screen.findByText("<script>unsafe()</script>")).toBeVisible();
        expect(screen.queryByRole("button", { name: "Retry file" })).toBeNull();
      }
      if (!dirty)
        expect(
          vi
            .mocked(authenticatedFetch)
            .mock.calls.every(([, init]) => !init?.method || init.method === "GET"),
        ).toBe(true);
    },
  );

  it("keeps a folder implied by files reachable without a placeholder", async () => {
    const archivedFile = { ...file, folder: "archive" };
    serve((path, _init, url) => {
      if (path === `${base}/files`)
        return json(page(url?.searchParams.has("folder") ? [] : [archivedFile]));
      if (path === `${base}/files/folders`) return json(page([]));
      return undefined;
    });
    show(
      <ProjectFilesView
        projectId="project"
        projectName="Example"
        level={LEVEL_READ}
        canEdit={false}
      />,
    );
    fireEvent.click(await screen.findByRole("button", { name: "Open folder archive" }));
    expect(await screen.findByRole("button", { name: /Design notes/ })).toBeInTheDocument();
  });

  it("continues empty filtered file and folder pages using their cursor", async () => {
    serve((path, _init, url) => {
      if (path === `${base}/files`)
        return json(url?.searchParams.get("after") ? page([file]) : page([], "next files"));
      if (path === `${base}/files/folders`)
        return json(
          url?.searchParams.get("after")
            ? page([{ path: "empty", created_at: 0 }])
            : page([], "next folders"),
        );
      return undefined;
    });
    show(<ProjectFilesView projectId="project" projectName="Example" level={LEVEL_EDIT} canEdit />);
    fireEvent.click(await screen.findByRole("button", { name: "Load more files" }));
    expect(await screen.findByRole("button", { name: /Design notes/ })).toBeInTheDocument();
    fireEvent.click(await screen.findByRole("button", { name: "Load more folders" }));
    expect(await screen.findByRole("button", { name: /Open folder empty/ })).toBeInTheDocument();
  });

  it("retries the failed continuation cursor without replacing loaded files", async () => {
    const cursors: (string | null)[] = [];
    let attempts = 0;
    serve((path, _init, url) => {
      if (path !== `${base}/files`) return undefined;
      const cursor = url!.searchParams.get("after");
      cursors.push(cursor);
      if (!cursor) return json(page([file], "next files"));
      return ++attempts === 1
        ? json({ error: { message: "Try again" } }, 500)
        : json(page([{ ...file, id: "next", title: "More notes" }]));
    });
    show(
      <ProjectFilesView
        projectId="project"
        projectName="Example"
        level={LEVEL_READ}
        canEdit={false}
      />,
    );
    fireEvent.click(await screen.findByRole("button", { name: "Load more files" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Try again");
    expect(screen.getByRole("button", { name: /Design notes/ })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Retry files" }));
    expect(await screen.findByRole("button", { name: /More notes/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Design notes/ })).toBeInTheDocument();
    expect(cursors).toEqual([null, "next files", "next files"]);
  });

  it("uploads multipart ticket attachments and displays a lifecycle refusal without retrying", async () => {
    serve((path, init) =>
      path.endsWith("/attachments") && init?.method === "POST"
        ? json({ error: { code: "conflict", message: "Project files are being deleted" } }, 409)
        : undefined,
    );
    show(<FactoryTicketAttachments projectId="project" ticketId="ticket" canEdit />);
    expect(await screen.findByRole("button", { name: /Design notes/ })).toBeInTheDocument();
    const upload = new File(["notes"], "notes.txt", { type: "text/plain" });
    fireEvent.change(screen.getByLabelText("Upload attachment"), { target: { files: [upload] } });
    expect(await screen.findByRole("alert")).toHaveTextContent("Project files are being deleted");
    const calls = vi
      .mocked(authenticatedFetch)
      .mock.calls.filter(([, init]) => init?.method === "POST");
    expect(calls).toHaveLength(1);
    expect(calls[0]![0]).toBe(`${base}/tickets/ticket/attachments`);
    expect((calls[0]![1]!.body as FormData).get("file")).toBe(upload);
    expect(calls[0]![1]!.headers).toBeUndefined();
  });

  it("refreshes the file list after a successful project upload", async () => {
    let uploaded = false;
    const uploadedFile = { ...file, id: "uploaded", title: "Uploaded notes", folder: "design" };
    serve((path, init) => {
      if (path === `${base}/files` && init?.method === "POST") {
        uploaded = true;
        return json(uploadedFile, 201);
      }
      if (path === `${base}/files`) return json(page(uploaded ? [uploadedFile] : [file]));
      return undefined;
    });
    show(<ProjectFilesView projectId="project" projectName="Example" level={LEVEL_EDIT} canEdit />);
    fireEvent.click(await screen.findByRole("button", { name: /Open folder design/ }));
    const upload = new File(["notes"], "notes.ts", { type: "text/plain" });
    const input = screen.getByLabelText("Upload project file");
    expect(input).toHaveAttribute("accept", expect.stringContaining(".ts"));
    fireEvent.change(input, { target: { files: [upload] } });
    expect(await screen.findByRole("button", { name: /Uploaded notes/ })).toBeInTheDocument();
  });

  it("preserves an upload's destination and lifecycle refusal across folder navigation", async () => {
    let finish!: (response: Response) => void;
    const pending = new Promise<Response>((resolve) => {
      finish = resolve;
    });
    serve((path, init) =>
      path === `${base}/files` && init?.method === "POST" ? pending : undefined,
    );
    show(<ProjectFilesView projectId="project" projectName="Example" level={LEVEL_EDIT} canEdit />);
    fireEvent.click(await screen.findByRole("button", { name: /Open folder design/ }));
    const upload = new File(["notes"], "notes.txt", { type: "text/plain" });
    fireEvent.change(screen.getByLabelText("Upload project file"), { target: { files: [upload] } });
    expect(await screen.findByRole("button", { name: "Uploading…" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Example" }));
    expect(screen.getByRole("button", { name: "Uploading…" })).toBeDisabled();
    expect(screen.queryByRole("button", { name: /\/ design/ })).toBeNull();
    finish(json({ error: { code: "conflict", message: "Project files are being deleted" } }, 409));
    expect(await screen.findByRole("alert")).toHaveTextContent("Project files are being deleted");
    const calls = vi
      .mocked(authenticatedFetch)
      .mock.calls.filter(([, init]) => init?.method === "POST");
    expect(calls).toHaveLength(1);
    expect(calls[0]![0]).toBe(`${base}/files`);
    const body = calls[0]![1]!.body as FormData;
    expect(body.get("file")).toBe(upload);
    expect(body.get("folder")).toBe("design");
  });

  it("hides cached files and controls after a permission refusal", async () => {
    const client = show(
      <ProjectFilesView projectId="project" projectName="Example" level={LEVEL_EDIT} canEdit />,
    );
    expect(await screen.findByRole("button", { name: /Design notes/ })).toBeInTheDocument();
    serve((path) =>
      path === `${base}/files`
        ? json({ error: { code: "forbidden", message: "Access removed" } }, 403)
        : undefined,
    );
    await client.invalidateQueries({ queryKey: factoryKeys.files("project") });
    await waitFor(() => expect(screen.queryByRole("button", { name: /Design notes/ })).toBeNull());
    expect(screen.queryByRole("button", { name: "Upload" })).toBeNull();
    expect(screen.queryByLabelText("Upload project file")).toBeNull();
    expect(screen.queryByRole("button", { name: "New" })).toBeNull();
  });

  it.each(["text/plain", "video/mp4"])(
    "hides a loaded %s preview, comments and writes after permission is revoked",
    async (content_type) => {
      let refused = false;
      serve((path) => {
        if (path === `${base}/files/file`) return json({ ...file, content_type });
        if (path.endsWith("/comments")) return json(page([comment]));
        if (path.endsWith("/content") && refused)
          return json({ error: { code: "forbidden", message: "Access removed" } }, 403);
        return undefined;
      });
      const client = show(
        <ProjectFileViewer
          projectId="project"
          fileId="file"
          level={LEVEL_EDIT}
          onClose={() => {}}
          onDeleted={() => {}}
        />,
      );
      if (content_type === "text/plain") await screen.findByText("<script>unsafe()</script>");
      else await waitFor(() => expect(document.querySelector("video")).not.toBeNull());
      expect(await screen.findByText("Review this")).toBeInTheDocument();
      refused = true;
      await client.invalidateQueries({
        queryKey: [...factoryKeys.file("project", "file"), "content"],
      });
      expect(await screen.findByRole("alert")).toHaveTextContent("Access removed");
      expect(screen.queryByText("<script>unsafe()</script>")).toBeNull();
      expect(screen.queryByText("Review this")).toBeNull();
      expect(document.querySelector("video")).toBeNull();
      expect(screen.getByRole("button", { name: "Download" })).toBeDisabled();
      fireEvent.pointerDown(screen.getByRole("button", { name: "File actions" }), {
        button: 0,
        ctrlKey: false,
      });
      expect(screen.getByRole("menuitem", { name: "Find in file" })).toBeInTheDocument();
      expect(screen.queryByRole("menuitem", { name: "Manage file…" })).toBeNull();
      expect(screen.queryByLabelText("File comment")).toBeNull();
    },
  );

  it("keeps controls when preview bytes are missing but metadata remains readable", async () => {
    let contentMissing = false;
    serve((path) => {
      if (path.endsWith("/comments")) return json(page([comment]));
      if (path.endsWith("/content") && contentMissing)
        return json({ error: { code: "not_found", message: "Preview missing" } }, 404);
      return undefined;
    });
    const client = show(
      <ProjectFileViewer
        projectId="project"
        fileId="file"
        level={LEVEL_EDIT}
        onClose={() => {}}
        onDeleted={() => {}}
      />,
    );
    await screen.findByText("<script>unsafe()</script>");
    const metadataReadsBeforeFailure = vi
      .mocked(authenticatedFetch)
      .mock.calls.filter(([path]) => path === `${base}/files/file`).length;
    contentMissing = true;
    await client.invalidateQueries({
      queryKey: [...factoryKeys.file("project", "file"), "content"],
    });
    expect(await screen.findByRole("alert")).toHaveTextContent("Preview missing");
    await waitFor(() =>
      expect(
        vi.mocked(authenticatedFetch).mock.calls.filter(([path]) => path === `${base}/files/file`)
          .length,
      ).toBeGreaterThan(metadataReadsBeforeFailure),
    );
    await waitFor(() =>
      expect(client.getQueryState(factoryKeys.file("project", "file"))?.fetchStatus).toBe("idle"),
    );
    expect(screen.getByRole("heading", { name: "Design notes" })).toBeInTheDocument();
    expect(screen.getByText("Review this")).toBeInTheDocument();
    expect(await fileAction("Move")).toBeInTheDocument();
    expect(screen.getByLabelText("File comment")).toBeInTheDocument();
  });

  it.each([500, 401])(
    "keeps file comment drafts through a transient metadata failure and retry (%i)",
    async (transientStatus) => {
      const sessionPreferences = readFileViewPreferences();
      let metadataFailure: number | null = null;
      serve((path) => {
        if (
          path === "/v1/projects/other-project/files/file" ||
          path === `${base}/files/other-file`
        ) {
          const id = path.split("/").at(-1)!;
          return json({ ...file, id, url: path + "/content" });
        }
        if (path === `${base}/files/file` && metadataFailure)
          return json(
            {
              error: {
                code: metadataFailure === 403 ? "forbidden" : "internal_error",
                message: metadataFailure === 403 ? "Access removed" : "Temporary failure",
              },
            },
            metadataFailure,
          );
        if (path.endsWith("/comments")) return json(page([comment]));
        return undefined;
      });
      const client = show(
        <ProjectFileViewer
          projectId="project"
          fileId="file"
          level={LEVEL_EDIT}
          onClose={() => {}}
          onDeleted={() => {}}
        />,
      );
      await screen.findByText("Review this");
      expect(screen.getByRole("button", { name: "Full screen" })).toBeVisible();
      fireEvent.pointerDown(screen.getByRole("button", { name: "File actions" }), {
        button: 0,
        ctrlKey: false,
      });
      expect(screen.getByRole("menuitem", { name: "Copy link to file" })).toBeVisible();
      fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape", code: "Escape" });
      fireEvent.click(screen.getByRole("button", { name: "Edit comment" }));
      fireEvent.change(screen.getByLabelText("Edit file comment"), {
        target: { value: "Keep this edit" },
      });
      fireEvent.change(screen.getByLabelText("File comment"), {
        target: { value: "Keep this new comment" },
      });

      fireEvent.click(screen.getByRole("button", { name: /comments/i }));
      fireEvent.click(screen.getByRole("button", { name: /comments/i }));
      expect(screen.getByLabelText("File comment")).toHaveValue("Keep this new comment");
      expect(screen.getByLabelText("Edit file comment")).toHaveValue("Keep this edit");

      // A mode change and a fresh mount must keep both unsent forms for this person and file.
      fireEvent.pointerDown(screen.getByRole("button", { name: /View mode:/ }), {
        button: 0,
        ctrlKey: false,
      });
      fireEvent.click(screen.getByRole("menuitem", { name: "Source" }));
      expect(screen.getByLabelText("File comment")).toHaveValue("Keep this new comment");
      expect(readFileViewPreferences()).toEqual(sessionPreferences);
      cleanup();
      show(
        <ProjectFileViewer
          projectId="project"
          fileId="file"
          level={LEVEL_EDIT}
          onClose={() => {}}
          onDeleted={() => {}}
        />,
        client,
      );
      expect(await screen.findByLabelText("Edit file comment")).toHaveValue("Keep this edit");
      expect(screen.getByLabelText("File comment")).toHaveValue("Keep this new comment");
      expect(screen.getByText(/Unanchored/)).toBeInTheDocument();

      for (const [otherOwner, otherProject, otherFile] of [
        ["another@example.test", "project", "file"],
        ["owner@example.test", "other-project", "file"],
        ["owner@example.test", "project", "other-file"],
      ]) {
        cleanup();
        vi.mocked(getCurrentUserId).mockReturnValue(otherOwner);
        show(
          <ProjectFileViewer
            projectId={otherProject!}
            fileId={otherFile!}
            level={LEVEL_EDIT}
            onClose={() => {}}
            onDeleted={() => {}}
          />,
          client,
        );
        // eslint-disable-next-line no-await-in-loop -- Each scope must unmount before the next mounts.
        expect(await screen.findByLabelText("File comment")).toHaveValue("");
        expect(screen.queryByLabelText("Edit file comment")).toBeNull();
      }
      cleanup();
      vi.mocked(getCurrentUserId).mockReturnValue("owner@example.test");
      show(
        <ProjectFileViewer
          projectId="project"
          fileId="file"
          level={LEVEL_EDIT}
          onClose={() => {}}
          onDeleted={() => {}}
        />,
        client,
      );
      expect(await screen.findByLabelText("File comment")).toHaveValue("Keep this new comment");
      expect(screen.getByLabelText("Edit file comment")).toHaveValue("Keep this edit");

      metadataFailure = transientStatus;
      await client.invalidateQueries({ queryKey: factoryKeys.file("project", "file") });
      expect(await screen.findByRole("alert")).toHaveTextContent("Temporary failure");
      if (transientStatus === 401) {
        expect(screen.getByRole("heading", { name: "File" })).toBeInTheDocument();
        expect(screen.queryByLabelText("File comment")).toBeNull();
      } else {
        expect(screen.getByRole("heading", { name: "Design notes" })).toBeInTheDocument();
        expect(screen.getByLabelText("Edit file comment")).toHaveValue("Keep this edit");
        expect(screen.getByLabelText("File comment")).toHaveValue("Keep this new comment");
      }

      metadataFailure = null;
      fireEvent.click(screen.getByRole("button", { name: "Retry file" }));
      await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
      expect(screen.getByLabelText("Edit file comment")).toHaveValue("Keep this edit");
      expect(screen.getByLabelText("File comment")).toHaveValue("Keep this new comment");

      const refuseAndRecover = async (status: number) => {
        metadataFailure = status;
        await client.invalidateQueries({ queryKey: factoryKeys.file("project", "file") });
        expect(await screen.findByRole("alert")).toHaveTextContent(
          status === 403 ? "Access removed" : "Temporary failure",
        );
        expect(screen.getByRole("heading", { name: "File" })).toBeInTheDocument();
        expect(screen.queryByRole("heading", { name: "Design notes" })).toBeNull();
        expect(screen.queryByLabelText("Edit file comment")).toBeNull();
        expect(screen.queryByLabelText("File comment")).toBeNull();
        metadataFailure = null;
        fireEvent.click(screen.getByRole("button", { name: "Retry file" }));
        await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
        expect(screen.getByLabelText("Edit file comment")).toHaveValue("Keep this edit");
        expect(screen.getByLabelText("File comment")).toHaveValue("Keep this new comment");
      };
      await refuseAndRecover(403);
      await refuseAndRecover(404);
    },
  );

  // This journey guards normalized destinations and failed retries through the HTTP adapter.
  it("moves a file, reports failures, and retries without losing the destination", async () => {
    let stored = { ...file };
    let fail = true;
    let release!: () => void;
    const pending = new Promise<void>((resolve) => {
      release = resolve;
    });
    serve(async (path, init) => {
      if (path !== `${base}/files/file`) return undefined;
      if (init?.method === "PATCH") {
        await pending;
        if (fail) return json({ error: { code: "conflict", message: "Try the move again" } }, 409);
        stored = { ...stored, folder: JSON.parse(String(init.body)).folder };
      }
      return json(stored);
    });
    show(<ProjectFilesView projectId="project" projectName="Example" level={LEVEL_EDIT} canEdit />);
    fireEvent.click(await screen.findByRole("button", { name: /Design notes/ }));
    const move = await fileAction("Move");
    expect(move).toBeDisabled();
    const destination = screen.getByRole("textbox", { name: "Move to folder" });
    for (const alias of ["/", " // \\\\ / ", "\u001c \u0085/\u001f"]) {
      fireEvent.change(destination, { target: { value: alias } });
      expect(move).toBeDisabled();
    }
    fireEvent.change(destination, { target: { value: " archive " } });
    fireEvent.click(move);
    await waitFor(() => expect(move).toBeDisabled());
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    fireEvent.pointerDown(document.body, { button: 0, pointerType: "mouse" });
    fireEvent.pointerUp(document.body, { button: 0, pointerType: "mouse" });
    fireEvent.click(document.body);
    release();
    expect(await screen.findByRole("alert")).toHaveTextContent("Try the move again");
    expect(destination).toHaveValue(" archive ");
    fireEvent.click(await fileAction("Delete file…"));
    const confirmation = screen.getByRole("dialog", { name: "Permanently delete this file?" });
    expect(within(confirmation).queryByRole("alert")).toBeNull();
    fireEvent.click(within(confirmation).getByRole("button", { name: "Cancel" }));
    fail = false;
    fireEvent.click(move);
    expect(await screen.findByRole("status")).toHaveTextContent("Moved to archive");
    expect(destination).toHaveValue("archive");
    for (const alias of ["archive/", "/ archive //", "\\archive\\"]) {
      fireEvent.change(destination, { target: { value: alias } });
      expect(move).toBeDisabled();
    }
    fireEvent.change(destination, { target: { value: " archive // cafe\u0301 / " } });
    fireEvent.click(move);
    expect(await screen.findByRole("status")).toHaveTextContent("Moved to archive/café");
    expect(destination).toHaveValue("archive/café");
    expect(move).toBeDisabled();
    fireEvent.change(destination, { target: { value: "" } });
    fireEvent.click(move);
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Moved to root"));
    expect(stored.folder).toBe("");
  });

  // A deferred HTTP refusal guards against hiding errors during modal dismissal.
  it.each([false, true])(
    "keeps a pending delete open through dismissal attempts (hosted: %s)",
    async (hosted) => {
      let finish!: (response: Response) => void;
      const pending = new Promise<Response>((resolve) => {
        finish = resolve;
      });
      serve((path, init) =>
        path === `${base}/files/file` && init?.method === "DELETE" ? pending : undefined,
      );
      show(
        hosted ? (
          <>
            <LocationState />
            <ProjectFileViewerHost projectId="project" level={LEVEL_EDIT} />
          </>
        ) : (
          <ProjectFilesView projectId="project" projectName="Example" level={LEVEL_EDIT} canEdit />
        ),
        undefined,
        hosted ? ["/?artifact=file&comment=comment&full=1&tab=files"] : ["/"],
      );
      if (hosted) await screen.findByRole("heading", { name: "Design notes" });
      else fireEvent.click(await screen.findByRole("button", { name: /Design notes/ }));
      fireEvent.click(await fileAction("Delete file…"));
      const confirmation = screen.getByRole("dialog", { name: "Permanently delete this file?" });
      fireEvent.click(within(confirmation).getByRole("button", { name: "Delete permanently" }));
      await waitFor(() =>
        expect(
          within(confirmation).getByRole("button", { name: "Delete permanently" }),
        ).toBeDisabled(),
      );
      expect(within(confirmation).getByRole("button", { name: "Cancel" })).toBeDisabled();
      expect(
        within(confirmation).getByRole("button", { name: "Delete permanently" }),
      ).toHaveAttribute("aria-busy", "true");
      fireEvent.click(within(confirmation).getByRole("button", { name: "Cancel" }));
      fireEvent.keyDown(confirmation, { key: "Escape" });
      fireEvent.pointerDown(document.body, { button: 0, pointerType: "mouse" });
      fireEvent.pointerUp(document.body, { button: 0, pointerType: "mouse" });
      fireEvent.click(document.body);
      if (hosted) {
        finish(json({ deleted: true }));
        await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
        await waitFor(() =>
          expect(screen.getByTestId("viewer-url")).toHaveTextContent(/^\?tab=files$/),
        );
        return;
      }
      finish(json({ error: { code: "conflict", message: "Deletion did not finish" } }, 500));
      expect(await screen.findByRole("alert")).toHaveTextContent("Deletion did not finish");
      expect(confirmation).toBeVisible();
      expect(within(confirmation).getByRole("alert")).toBeVisible();
      fireEvent.click(within(confirmation).getByRole("button", { name: "Cancel" }));
      expect(await screen.findByRole("heading", { name: "Design notes" })).toBeVisible();
    },
  );

  it("cancels and retries deletion, then refreshes attachment history across a remount", async () => {
    let removed = false;
    let rejectDelete = true;
    let finishDelete!: () => void;
    const pendingDelete = new Promise<void>((resolve) => {
      finishDelete = resolve;
    });
    const attached = { ...file, ticket_id: "ticket" };
    const other = {
      ...attached,
      id: "other",
      title: "Other notes",
      url: `${base}/files/other/content`,
    };
    serve((path, init) => {
      if (path.endsWith("/attachments"))
        return json(
          page([
            {
              event_id: "event",
              output: { file_id: file.id, title: file.title },
              file: removed ? null : attached,
            },
            { event_id: "other-event", output: { file_id: other.id }, file: other },
          ]),
        );
      if (path === `${base}/files/file`) {
        if (init?.method === "DELETE") {
          if (rejectDelete) {
            rejectDelete = false;
            return json({ error: { code: "conflict", message: "Delete could not finish" } }, 409);
          }
          return pendingDelete.then(() => {
            removed = true;
            return json({ deleted: true });
          });
        }
        return json(attached);
      }
      if (path === `${base}/files/other`) return json(other);
      return undefined;
    });
    const client = show(<FactoryTicketAttachments projectId="project" ticketId="ticket" canEdit />);
    fireEvent.click(await screen.findByRole("button", { name: /Design notes/ }));
    fireEvent.click(await fileAction("Delete file…"));
    const confirmation = screen.getByRole("dialog", { name: "Permanently delete this file?" });
    expect(confirmation).toHaveTextContent(file.filename);
    fireEvent.click(within(confirmation).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Delete file…" })).toHaveFocus());
    expect(screen.queryByRole("button", { name: "Delete permanently" })).toBeNull();
    expect(
      vi.mocked(authenticatedFetch).mock.calls.some(([, init]) => init?.method === "DELETE"),
    ).toBe(false);
    fireEvent.click(await fileAction("Delete file…"));
    fireEvent.click(screen.getByRole("button", { name: "Delete permanently" }));
    const retryDialog = screen.getByRole("dialog", { name: "Permanently delete this file?" });
    expect(await within(retryDialog).findByRole("alert")).toHaveTextContent(
      "Delete could not finish",
    );
    expect(removed).toBe(false);
    expect(screen.getAllByRole("alert")).toHaveLength(1);
    expect(screen.getByRole("heading", { name: "Design notes", hidden: true })).toBeInTheDocument();
    fireEvent.click(within(retryDialog).getByRole("button", { name: "Delete permanently" }));
    await waitFor(() =>
      expect(
        vi.mocked(authenticatedFetch).mock.calls.filter(([, init]) => init?.method === "DELETE"),
      ).toHaveLength(2),
    );
    // The cache survives replacing the parent during the pending deletion.
    cleanup();
    show(<FactoryTicketAttachments projectId="project" ticketId="ticket" canEdit />, client);
    fireEvent.click(await screen.findByRole("button", { name: /Other notes/ }));
    const newerDraft = await screen.findByRole("textbox", { name: "File comment" });
    fireEvent.change(newerDraft, { target: { value: "Keep the second file draft" } });
    finishDelete();
    expect(await screen.findByText("Design notes — File no longer available")).toBeInTheDocument();
    expect(screen.getByRole("dialog")).toHaveTextContent("Other notes");
    expect(newerDraft).toHaveValue("Keep the second file draft");
    expect(
      vi.mocked(authenticatedFetch).mock.calls.filter(([, init]) => init?.method === "DELETE"),
    ).toHaveLength(2);
    fireEvent.click(await fileAction("Delete file…"));
    fireEvent.click(screen.getByRole("button", { name: "Delete permanently" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("refreshes a deleted file without disturbing a remounted viewer and its draft", async () => {
    let finishFirstDelete!: () => void;
    const pendingFirstDelete = new Promise<void>((resolve) => {
      finishFirstDelete = resolve;
    });
    const other = {
      ...file,
      id: "other",
      title: "Other notes",
      url: `${base}/files/other/content`,
    };
    const removed = new Set<string>();
    serve(async (path, init) => {
      if (path === `${base}/files`)
        return json(page([file, other].filter((entry) => !removed.has(entry.id))));
      if (path === `${base}/files/file`) {
        if (init?.method === "DELETE") {
          await pendingFirstDelete;
          removed.add(file.id);
          return json({ deleted: true });
        }
        return json(file);
      }
      if (path === `${base}/files/other`) {
        if (init?.method === "DELETE") {
          removed.add(other.id);
          return json({ deleted: true });
        }
        return json(other);
      }
      return undefined;
    });
    const client = show(
      <ProjectFilesView projectId="project" projectName="Example" level={LEVEL_EDIT} canEdit />,
    );
    fireEvent.click(await screen.findByRole("button", { name: /Design notes/ }));
    fireEvent.click(await fileAction("Delete file…"));
    fireEvent.click(screen.getByRole("button", { name: "Delete permanently" }));
    await waitFor(() =>
      expect(
        vi.mocked(authenticatedFetch).mock.calls.filter(([, init]) => init?.method === "DELETE"),
      ).toHaveLength(1),
    );
    // Pending writes block dismissal; a remount establishes the separate cache boundary.
    cleanup();
    show(
      <ProjectFilesView projectId="project" projectName="Example" level={LEVEL_EDIT} canEdit />,
      client,
    );
    fireEvent.click(await screen.findByRole("button", { name: /Other notes/ }));
    const newerDraft = await screen.findByRole("textbox", { name: "File comment" });
    fireEvent.change(newerDraft, { target: { value: "Keep the project file draft" } });
    finishFirstDelete();
    await waitFor(() => expect(screen.queryByRole("button", { name: /Design notes/ })).toBeNull());
    expect(screen.getByRole("dialog")).toHaveTextContent("Other notes");
    expect(newerDraft).toHaveValue("Keep the project file draft");

    fireEvent.click(await fileAction("Delete file…"));
    fireEvent.click(screen.getByRole("button", { name: "Delete permanently" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(removed.has(other.id)).toBe(true);
  });

  it.each([false, true])(
    "creates and removes a folder without replacing newer navigation: %s",
    async (navigateAway) => {
      let finish!: () => void;
      const pending = new Promise<void>((resolve) => {
        finish = resolve;
      });
      let finishCreate!: () => void;
      const pendingCreate = new Promise<void>((resolve) => {
        finishCreate = resolve;
      });
      let paths = ["design/research", "other/nested"];
      serve(async (path, init, url) => {
        if (path !== `${base}/files/folders`) return undefined;
        if (init?.method === "POST") {
          const created = JSON.parse(init.body as string).path as string;
          await pendingCreate;
          paths.push(created);
          return json({ path: created });
        }
        if (init?.method === "DELETE") {
          await pending;
          paths = paths.filter((entry) => entry !== url?.searchParams.get("path"));
          return json({ deleted: true });
        }
        return json(page(paths.map((entry) => ({ path: entry, created_at: 0 }))));
      });
      show(
        <ProjectFilesView projectId="project" projectName="Example" level={LEVEL_EDIT} canEdit />,
      );
      fireEvent.click(await screen.findByRole("button", { name: /Open folder design/ }));
      expect(
        screen.queryByText("Removing a folder placeholder keeps its files and subfolders."),
      ).toBeNull();
      fireEvent.pointerDown(screen.getByRole("button", { name: "New" }), { button: 0 });
      fireEvent.click(await screen.findByRole("menuitem", { name: "Folder…" }));
      await waitFor(() => expect(screen.getByLabelText("New folder name")).toHaveFocus());
      fireEvent.pointerDown(screen.getByRole("button", { name: "New" }), { button: 0 });
      fireEvent.click(await screen.findByRole("menuitem", { name: "Folder…" }));
      await waitFor(() => expect(screen.getByLabelText("New folder name")).toHaveFocus());
      fireEvent.keyDown(screen.getByLabelText("New folder name"), { key: "Escape" });
      expect(screen.queryByLabelText("New folder name")).not.toBeInTheDocument();
      expect(screen.getByRole("button", { name: "New" })).toHaveFocus();
      fireEvent.pointerDown(screen.getByRole("button", { name: "New" }), { button: 0 });
      fireEvent.click(await screen.findByRole("menuitem", { name: "Folder…" }));
      fireEvent.change(screen.getByLabelText("New folder name"), { target: { value: " notes " } });
      fireEvent.click(screen.getByRole("button", { name: "Create folder" }));
      await waitFor(() =>
        expect(screen.getByRole("button", { name: "Create folder" })).toBeDisabled(),
      );
      fireEvent.change(screen.getByLabelText("New folder name"), {
        target: { value: "Newer folder draft" },
      });
      if (navigateAway) {
        fireEvent.click(screen.getByRole("button", { name: "Example" }));
        fireEvent.click(screen.getByRole("button", { name: /Open folder other/ }));
      }
      finishCreate();
      await waitFor(() =>
        expect(screen.getByRole("button", { name: "Create folder" })).toBeEnabled(),
      );
      expect(screen.getByLabelText("New folder name")).toHaveValue("Newer folder draft");
      expect(paths).toContain("design/notes");
      expect(paths).not.toContain("other/notes");
      fireEvent.click(screen.getByRole("button", { name: "Create folder" }));
      await waitFor(() => expect(screen.getByLabelText("New folder name")).toHaveValue(""));
      expect(
        await screen.findByRole("button", { name: /Open folder Newer folder draft/ }),
      ).toBeInTheDocument();
      if (navigateAway) {
        fireEvent.click(screen.getByRole("button", { name: "Example" }));
        fireEvent.click(await screen.findByRole("button", { name: /Open folder design/ }));
      }
      fireEvent.click(await screen.findByRole("button", { name: /Open folder notes/ }));
      fireEvent.click(screen.getByRole("button", { name: "Remove folder placeholder" }));
      await waitFor(() =>
        expect(
          vi.mocked(authenticatedFetch).mock.calls.filter(([, init]) => init?.method === "DELETE"),
        ).toHaveLength(1),
      );
      if (navigateAway) {
        fireEvent.click(screen.getByRole("button", { name: "Example" }));
        fireEvent.click(screen.getByRole("button", { name: /Open folder other/ }));
        fireEvent.click(screen.getByRole("button", { name: /Open folder nested/ }));
      }
      finish();
      if (navigateAway) {
        await waitFor(() =>
          expect(screen.getByRole("button", { name: "Remove folder placeholder" })).toBeEnabled(),
        );
        expect(screen.getByRole("button", { name: /\/ other/ })).toBeInTheDocument();
        expect(screen.getByRole("button", { name: /\/ nested/ })).toBeInTheDocument();
        const calls = vi
          .mocked(authenticatedFetch)
          .mock.calls.filter(([, init]) => init?.method === "DELETE");
        expect(new URL(String(calls[0]![0]), "https://example.test").searchParams.get("path")).toBe(
          "design/notes",
        );
        return;
      }
      await waitFor(() => expect(screen.queryByRole("button", { name: /\/ notes/ })).toBeNull());
      expect(screen.getByRole("button", { name: /\/ design/ })).toBeInTheDocument();
      expect(
        await screen.findByRole("button", { name: /Open folder research/ }),
      ).toBeInTheDocument();
    },
  );

  it("shows a deleted historical attachment as unavailable", async () => {
    serve((path) =>
      path === `${base}/files/file`
        ? json({ error: { code: "not_found", message: "File not found" } }, 404)
        : undefined,
    );
    show(<FactoryTicketAttachments projectId="project" ticketId="ticket" canEdit={false} />);
    expect(screen.queryByLabelText("Upload attachment")).toBeNull();
    fireEvent.click(await screen.findByRole("button", { name: /Design notes/ }));
    expect(await screen.findByRole("alert")).toHaveTextContent("File not found");
    expect(screen.queryByRole("button", { name: "Download" })).toBeNull();
  });

  it("keeps deleted output history visible when the attachment envelope has no live file", async () => {
    serve((path, _init, url) =>
      path.endsWith("/attachments")
        ? json(
            url?.searchParams.get("after")
              ? page([
                  {
                    event_id: "pull-request",
                    output: { type: "pull_request", url: "https://example.test/repo/pull/1" },
                    file: null,
                  },
                  {
                    event_id: "live",
                    position: 4,
                    output: { file_id: file.id },
                    file: { ...file, ticket_id: "ticket" },
                  },
                  {
                    event_id: "deleted",
                    position: 3,
                    output: { file_id: "gone", title: "Earlier report", filename: "report.txt" },
                    file: null,
                  },
                ])
              : page(
                  [{ event_id: "first-pr", output: { type: "pull_request" }, file: null }],
                  "more",
                ),
          )
        : undefined,
    );
    show(<FactoryTicketAttachments projectId="project" ticketId="ticket" canEdit={false} />);
    expect(await screen.findByText("No attachments loaded.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Load more attachments" }));
    expect(
      await screen.findByText("Earlier report — File no longer available"),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Earlier report/ })).toBeNull();
    const section = screen.getByRole("region", { name: "Attachments" });
    expect(section.querySelectorAll("ul")).toHaveLength(1);
    expect(section.querySelectorAll("li")).toHaveLength(2);
    expect(screen.queryByRole("link", { name: "Ticket" })).toBeNull();
  });

  it.each([
    false,
    true,
    "panel",
    "closed",
    "body",
    "unchanged",
    "storage",
    "insecure",
    "refresh-source",
    "refresh-rich",
    "existing-highlight",
  ] as const)(
    "keeps a newly selected range while the previous comment post finishes (reopen=%s)",
    async (reopen) => {
      if (reopen === "insecure")
        vi.stubGlobal("crypto", { getRandomValues: crypto.getRandomValues.bind(crypto) });
      if (reopen === "storage")
        vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
          throw new DOMException("Storage refused", "SecurityError");
        });
      let finish!: (response: Response) => void;
      const pending = new Promise<Response>((resolve) => {
        finish = resolve;
      });
      let saved: typeof comment | null = null;
      const refresh = reopen === "refresh-source" || reopen === "refresh-rich";
      let documentText = refresh ? "alpha tail" : "Release checklist before publishing";
      let submitted: Partial<typeof comment> = {};
      serve((path, init) => {
        if (path === `${base}/files/file`)
          return json({ ...file, filename: "notes.md", content_type: "text/markdown" });
        if (path.endsWith("/content"))
          return new Response(documentText, { headers: { "Content-Type": "text/markdown" } });
        if (!path.endsWith("/comments")) return undefined;
        if (init?.method === "POST") {
          submitted = JSON.parse(init.body as string);
          return pending;
        }
        return json(
          page(
            saved
              ? [saved]
              : reopen === "existing-highlight"
                ? [{ ...comment, start_index: 8, end_index: 17, anchor_content: "checklist" }]
                : [],
          ),
        );
      });
      const client = show(
        <ProjectFileViewer
          projectId="project"
          fileId="file"
          level={LEVEL_EDIT}
          onClose={() => {}}
          onDeleted={() => {}}
        />,
      );
      let text =
        reopen === "existing-highlight"
          ? await waitFor(() => {
              const paragraph = screen.getByRole("dialog").querySelector(".tiptap p");
              expect(paragraph).toHaveTextContent(documentText);
              return paragraph as HTMLElement;
            })
          : await screen.findByText(documentText);
      const selectRange = (start: number, end: number) => {
        const range = document.createRange();
        const walker = document.createTreeWalker(text, NodeFilter.SHOW_TEXT);
        const nodes: Text[] = [];
        while (walker.nextNode()) nodes.push(walker.currentNode as Text);
        const at = (offset: number): [Text, number] => {
          let remaining = offset;
          for (const node of nodes) {
            if (remaining <= node.length) return [node, remaining];
            remaining -= node.length;
          }
          throw new Error("Selection exceeds displayed text");
        };
        range.setStart(...at(start));
        range.setEnd(...at(end));
        range.getBoundingClientRect = () => new DOMRect(0, 0, 50, 20);
        window.getSelection()!.removeAllRanges();
        window.getSelection()!.addRange(range);
        const editor = (text.closest(".tiptap") as HTMLElement & { editor: Editor }).editor;
        act(() => {
          editor.commands.setTextSelection({ from: start + 1, to: end + 1 });
        });
        const native = window.getSelection()!.getRangeAt(0);
        native.getBoundingClientRect = () => new DOMRect(0, 0, 50, 20);
        act(() => {
          editor.emit("selectionUpdate", { editor, transaction: editor.state.tr });
        });
        const add = screen.getByRole("button", { name: "Add comment" });
        expect(add.closest("[data-project-file-selection-actions]")).not.toBeNull();
        expect(screen.getByRole("dialog")).toContainElement(add);
        fireEvent.mouseDown(add);
      };
      // A refresh must remap or detach live draft/reply highlights without losing their text.
      if (reopen === "existing-highlight") {
        selectRange(0, 7);
        fireEvent.change(screen.getByLabelText("File comment"), {
          target: { value: "Keep the original passage" },
        });
        const highlight = screen
          .getByRole("dialog")
          .querySelector('.tiptap [data-comment-id="comment"]');
        expect(highlight).not.toBeNull();
        fireEvent.click(highlight!);
        expect(screen.getByLabelText("File comment")).toHaveValue("Keep the original passage");
        fireEvent.click(screen.getByRole("button", { name: "Post comment" }));
        await waitFor(() => expect(submitted.body).toBe("Keep the original passage"));
        expect(submitted).toMatchObject({
          start_index: 0,
          end_index: 7,
          anchor_content: "Release",
        });
        saved = { ...comment, ...submitted, id: "new-comment" };
        await act(async () => finish(json(saved)));
        return;
      }
      if (refresh) {
        const createRange = document.createRange.bind(document);
        vi.spyOn(document, "createRange").mockImplementation(() => {
          const range = createRange();
          range.getBoundingClientRect = () => new DOMRect(0, 0, 50, 20);
          return range;
        });
        const selection = window.getSelection()!;
        const getRangeAt = selection.getRangeAt.bind(selection);
        vi.spyOn(selection, "getRangeAt").mockImplementation((index) => {
          const range = getRangeAt(index);
          range.getBoundingClientRect = () => new DOMRect(0, 0, 50, 20);
          return range;
        });
        selectRange(0, 5);
        fireEvent.change(screen.getByLabelText("File comment"), {
          target: { value: "Keep draft" },
        });
        if (reopen === "refresh-source") {
          fireEvent.pointerDown(screen.getByRole("button", { name: /View mode:/ }), {
            button: 0,
            ctrlKey: false,
          });
          fireEvent.click(screen.getByRole("menuitem", { name: "Source" }));
        }
        const highlights = () =>
          screen
            .getByRole("dialog")
            .querySelectorAll(".bg-yellow-400\\/25, .md-comment-pending, .md-comment-active");
        expect(highlights().length).toBeGreaterThan(0);
        window.getSelection()!.removeAllRanges();
        documentText = "omega tail";
        await client.invalidateQueries({
          queryKey: [...factoryKeys.file("project", "file"), "content"],
        });
        await screen.findByText("omega tail");
        await waitFor(() => expect(highlights()).toHaveLength(0));
        expect(screen.getByLabelText("File comment")).toHaveValue("Keep draft");
        expect(screen.getByText("Selection:").parentElement).toHaveTextContent("Selection: alpha");
        expect(screen.getByRole("button", { name: "Post comment" })).toBeDisabled();
        if (reopen === "refresh-rich") {
          const editor = (
            screen.getByRole("dialog").querySelector(".tiptap") as HTMLElement & { editor: Editor }
          ).editor;
          act(() => {
            editor.commands.focus("end", { scrollIntoView: false });
          });
          await waitFor(() => expect(editor.isFocused).toBe(true));
          act(() => {
            editor.commands.insertContentAt(editor.state.doc.content.size - 1, "!");
          });
          await screen.findByText(/Unsaved changes —/);
          expect(screen.getByRole("button", { name: "Post comment" })).toBeDisabled();
          expect(highlights()).toHaveLength(0);
          act(() => {
            editor.commands.undo();
          });
        }
        documentText = "prefix alpha tail";
        await client.invalidateQueries({
          queryKey: [...factoryKeys.file("project", "file"), "content"],
        });
        await waitFor(() =>
          expect(screen.getByRole("button", { name: "Post comment" })).toBeEnabled(),
        );
        await waitFor(() => expect(highlights().length).toBeGreaterThan(0));
        fireEvent.click(screen.getByRole("button", { name: "Post comment" }));
        await waitFor(() => expect(submitted.body).toBe("Keep draft"));
        expect(submitted).toMatchObject({ start_index: 7, end_index: 12, anchor_content: "alpha" });
        saved = { ...comment, ...submitted };
        await act(async () => {
          finish(json(saved));
        });
        const card = (await screen.findByText("Keep draft", { selector: "p" })).closest(
          ".rounded-lg",
        )!;
        fireEvent.click(within(card as HTMLElement).getByRole("button", { name: "Reply" }));
        fireEvent.change(screen.getByLabelText("File comment"), {
          target: { value: "Keep reply" },
        });
        documentText = "omega tail";
        await client.invalidateQueries({
          queryKey: [...factoryKeys.file("project", "file"), "content"],
        });
        await waitFor(() => expect(highlights()).toHaveLength(0));
        expect(screen.getByLabelText("File comment")).toHaveValue("Keep reply");
        expect(screen.getByText("Selection:").parentElement).toHaveTextContent("Selection: alpha");
        expect(screen.getByRole("button", { name: "Post comment" })).toBeDisabled();
        if (reopen === "refresh-rich") {
          fireEvent.click(screen.getByRole("button", { name: "Clear selection" }));
          documentText = "beta tail beta";
          await client.invalidateQueries({
            queryKey: [...factoryKeys.file("project", "file"), "content"],
          });
          await waitFor(() =>
            expect(screen.getByRole("dialog").querySelector(".tiptap p")).toHaveTextContent(
              documentText,
            ),
          );
          text = screen.getByRole("dialog").querySelector(".tiptap p") as HTMLElement;
          selectRange(10, 14);
          fireEvent.change(screen.getByLabelText("File comment"), {
            target: { value: "Keep second" },
          });
          const editor = (text.closest(".tiptap") as HTMLElement & { editor: Editor }).editor;
          act(() => {
            editor.commands.focus("end", { scrollIntoView: false });
          });
          await waitFor(() => expect(editor.isFocused).toBe(true));
          act(() => {
            editor.commands.insertContentAt(1, "X ");
          });
          await screen.findByText(/Unsaved changes —/);
          const pendingHighlight = screen.getByRole("dialog").querySelector(".md-comment-pending")!;
          expect(pendingHighlight).not.toBeNull();
          const before = document.createRange();
          before.selectNodeContents(pendingHighlight.parentElement!);
          before.setEndBefore(pendingHighlight);
          expect(before.toString()).toBe("X beta tail ");
          expect(screen.getByLabelText("File comment")).toHaveValue("Keep second");
          act(() => {
            editor.commands.undo();
          });
        }
        return;
      }
      selectRange(0, 2);
      fireEvent.change(screen.getByLabelText("File comment"), { target: { value: "First" } });
      fireEvent.click(screen.getByRole("button", { name: "Post comment" }));
      if (reopen === "storage" || reopen === "insecure") {
        saved = { ...comment, body: "First", start_index: 0, end_index: 2, anchor_content: "Re" };
        await act(async () => {
          finish(json(saved));
        });
        expect(screen.getByLabelText("File comment")).toHaveValue("");
        return;
      }
      if (reopen === "closed") {
        cleanup();
        saved = { ...comment, body: "First", start_index: 0, end_index: 2, anchor_content: "Re" };
        await act(async () => {
          finish(json(saved));
        });
        show(
          <ProjectFileViewer
            projectId="project"
            fileId="file"
            level={LEVEL_EDIT}
            onClose={() => {}}
            onDeleted={() => {}}
          />,
          client,
        );
        expect(await screen.findByText("First", { selector: "p" })).toBeInTheDocument();
        expect(screen.getByLabelText("File comment")).toHaveValue("");
        expect(screen.queryByText(/Comment on selected range/)).toBeNull();
        return;
      }
      if (reopen === "panel") {
        fireEvent.click(screen.getByRole("button", { name: "Hide comments" }));
        saved = { ...comment, body: "First", start_index: 0, end_index: 2, anchor_content: "Re" };
        await act(async () => {
          finish(json(saved));
        });
        fireEvent.click(screen.getByRole("button", { name: "Show comments" }));
        expect(screen.getByLabelText("File comment")).toHaveValue("");
        selectRange(3, 6);
        expect(screen.getByLabelText("File comment")).toHaveValue("");
        return;
      }
      if (reopen === "body") {
        fireEvent.click(screen.getByRole("button", { name: "Hide comments" }));
        fireEvent.click(screen.getByRole("button", { name: "Show comments" }));
        fireEvent.change(screen.getByLabelText("File comment"), { target: { value: "Second" } });
        saved = { ...comment, body: "First", start_index: 0, end_index: 2, anchor_content: "Re" };
        await act(async () => {
          finish(json(saved));
        });
        expect(screen.getByLabelText("File comment")).toHaveValue("Second");
        expect(screen.getByText(/Comment on selected range \(0–2\)/)).toBeInTheDocument();
        return;
      }
      if (reopen === "unchanged") {
        cleanup();
        show(
          <ProjectFileViewer
            projectId="project"
            fileId="file"
            level={LEVEL_EDIT}
            onClose={() => {}}
            onDeleted={() => {}}
          />,
          client,
        );
        await screen.findByText("Release checklist before publishing");
        expect(screen.getByLabelText("File comment")).toHaveValue("First");
        saved = { ...comment, body: "First", start_index: 0, end_index: 2, anchor_content: "Re" };
        await act(async () => {
          finish(json(saved));
        });
        expect(await screen.findByText("First", { selector: "p" })).toBeInTheDocument();
        expect(screen.getByLabelText("File comment")).toHaveValue("");
        return;
      }
      if (reopen === true) {
        cleanup();
        show(
          <ProjectFileViewer
            projectId="project"
            fileId="file"
            level={LEVEL_EDIT}
            onClose={() => {}}
            onDeleted={() => {}}
          />,
          client,
        );
        text = await screen.findByText("Release checklist before publishing");
        expect(screen.getByLabelText("File comment")).toHaveValue("First");
      }
      selectRange(3, 6);
      fireEvent.change(screen.getByLabelText("File comment"), { target: { value: "Second" } });
      saved = { ...comment, body: "First", start_index: 0, end_index: 2, anchor_content: "Re" };
      finish(json(saved));
      expect(await screen.findByText("First")).toBeInTheDocument();
      await waitFor(() => expect(screen.getByLabelText("File comment")).toHaveValue("Second"));
      expect(screen.getByText(/Comment on selected range \(3–6\)/)).toBeInTheDocument();
      window.getSelection()!.removeAllRanges();
      cleanup();
      show(
        <ProjectFileViewer
          projectId="project"
          fileId="file"
          level={LEVEL_EDIT}
          onClose={() => {}}
          onDeleted={() => {}}
        />,
        client,
      );
      expect(await screen.findByText("First")).toBeInTheDocument();
      expect(screen.getByLabelText("File comment")).toHaveValue("Second");
      expect(screen.getByText(/Comment on selected range \(3–6\)/)).toBeInTheDocument();
      documentText = "A new introduction. Release checklist before publishing";
      cleanup();
      const refreshed = show(
        <ProjectFileViewer
          projectId="project"
          fileId="file"
          level={LEVEL_EDIT}
          onClose={() => {}}
          onDeleted={() => {}}
        />,
      );
      expect(await screen.findByText(/Draft is unanchored/)).toBeInTheDocument();
      expect(screen.getByLabelText("File comment")).toHaveValue("Second");
      expect(screen.getByRole("button", { name: "Post comment" })).toBeDisabled();
      const postsBefore = vi
        .mocked(authenticatedFetch)
        .mock.calls.filter(([, init]) => init?.method === "POST").length;
      fireEvent.submit(screen.getByLabelText("File comment").closest("form")!);
      expect(
        vi.mocked(authenticatedFetch).mock.calls.filter(([, init]) => init?.method === "POST"),
      ).toHaveLength(postsBefore);
      documentText = "Release checklist before publishing";
      await refreshed.invalidateQueries({
        queryKey: [...factoryKeys.file("project", "file"), "content"],
      });
      await waitFor(() => expect(screen.queryByText(/Draft is unanchored/)).toBeNull());
      expect(screen.getByText(/Comment on selected range \(3–6\)/)).toBeInTheDocument();
      fireEvent.click(screen.getByText("First"));
      expect(screen.getByText(/Comment on selected range \(3–6\)/)).toBeInTheDocument();
    },
  );

  // A read denial after a failed save must hide server data without discarding local edits.
  it.each([
    "comment",
    "content-push",
    "content-back",
    "content-read",
    "content-read-metadata",
    "content-read-retry",
    "content-read-retry-conflict",
    "content-type-text",
    "content-type-binary",
    "content-rename",
    "content-settings-recovery",
  ])("keeps a new-comment draft when the server refuses the write (%s)", async (surface) => {
    if (surface !== "comment") {
      let readRefused = false;
      let serverText = "# Notes\n\nServer text.\n";
      const readCounts = { metadata: 0, content: 0, comments: 0 };
      let saves = 0;
      let metadata = { ...file, filename: "notes.md", content_type: "text/markdown" };
      let acceptSave = false;
      let savedName: string | undefined;
      serve(async (path, init) => {
        if (path === `${base}/files/file`) readCounts.metadata += 1;
        if (path.endsWith("/content")) readCounts.content += 1;
        if (path.endsWith("/comments")) readCounts.comments += 1;
        if (path === `${base}/files/file`) {
          if (
            readRefused &&
            (surface === "content-read-metadata" || surface.startsWith("content-read-retry"))
          )
            return json({ error: { code: "forbidden", message: "Metadata refused" } }, 403);
          return json(metadata);
        }
        if (path.endsWith("/comments"))
          return readRefused
            ? json({ error: { code: "forbidden", message: "Comments refused" } }, 403)
            : json(page([], "next-page"));
        if (path.endsWith("/content"))
          return new Response(serverText, {
            headers: { "Content-Type": metadata.content_type },
          });
        if (path === `${base}/files` && init?.method === "POST") {
          saves += 1;
          if (acceptSave) {
            const upload = (init.body as FormData).get("file") as File;
            savedName = upload.name;
            serverText = await upload.text();
            return json(metadata);
          }
          return json({ error: { code: "forbidden", message: "Content refused" } }, 403);
        }
        return undefined;
      });
      window.history.replaceState({ idx: 0 }, "", "/earlier");
      window.history.pushState({ idx: 1 }, "", "/elsewhere");
      window.history.pushState({ idx: 2 }, "", "/project");
      let observedPops = 0;
      function HistoryObserver() {
        useLayoutEffect(() => {
          const observe = () => {
            observedPops += 1;
          };
          window.addEventListener("popstate", observe, true);
          return () => window.removeEventListener("popstate", observe, true);
        }, []);
        return null;
      }
      let navigate!: ReturnType<typeof useNavigate>;
      let setHostAuthorized!: (authorized: boolean) => void;
      function ProjectRoute() {
        navigate = useNavigate();
        const [hostAuthorized, setAuthorized] = useState(true);
        setHostAuthorized = setAuthorized;
        if (surface === "content-settings-recovery")
          return (
            <ProjectFileViewerHost
              projectId={hostAuthorized ? "project" : null}
              level={hostAuthorized ? LEVEL_EDIT : null}
            />
          );
        return (
          <ProjectFileViewer
            projectId="project"
            fileId="file"
            level={LEVEL_EDIT}
            onClose={() => {}}
            onDeleted={() => {}}
          />
        );
      }
      const client = new QueryClient({
        defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
      });
      if (surface === "content-settings-recovery")
        window.history.replaceState({ idx: 2 }, "", "/project?artifact=file");
      render(
        <QueryClientProvider client={client}>
          <BrowserRouter>
            <HistoryObserver />
            <SidebarDataProvider identityReady={false}>
              <Routes>
                <Route path="/project" element={<ProjectRoute />} />
                <Route path="/elsewhere" element={<p>Other route</p>} />
              </Routes>
            </SidebarDataProvider>
          </BrowserRouter>
        </QueryClientProvider>,
      );
      const text = await screen.findByText("Server text.");
      const editor = (text.closest(".tiptap") as HTMLElement & { editor: Editor }).editor;
      act(() => {
        editor.commands.focus("end", { scrollIntoView: false });
      });
      await waitFor(() => expect(editor.isFocused).toBe(true));
      act(() => {
        editor.commands.insertContent(" Retain my refused edit.");
      });
      await screen.findByText("Retry");
      if (surface === "content-settings-recovery") {
        const unsaved = editor.getHTML();
        const before = { ...readCounts };
        const savesBefore = saves;
        act(() => setHostAuthorized(false));
        expect(editor.isDestroyed).toBe(false);
        await waitFor(() => expect(editor.isEditable).toBe(false));
        expect(screen.getByText(/Retain my refused edit/)).not.toBeVisible();
        expect(screen.queryByRole("button", { name: "File actions" })).toBeNull();
        expect(screen.queryByLabelText("File comment")).toBeNull();
        expect(editor.getHTML()).toBe(unsaved);
        act(() => setHostAuthorized(true));
        await waitFor(() => expect(screen.getByText(/Retain my refused edit/)).toBeVisible());
        expect(editor.isDestroyed).toBe(false);
        expect(
          (
            screen.getByText(/Retain my refused edit/).closest(".tiptap") as HTMLElement & {
              editor: Editor;
            }
          ).editor,
        ).toBe(editor);
        expect(editor.getHTML()).toBe(unsaved);
        expect(editor.isEditable).toBe(true);
        expect(screen.getByText(/Unsaved changes —/)).toBeVisible();
        expect(readCounts).toEqual(before);
        expect(saves).toBe(savesBefore);
      }
      if (surface === "content-push") {
        const unsaved = editor.getHTML();
        const savesBefore = saves;
        fireEvent.click(screen.getByRole("button", { name: "Open in new tab" }));
        expect(screen.queryByRole("heading", { name: "Unsaved changes" })).toBeNull();
        expect(editor.isDestroyed).toBe(false);
        expect(editor.getHTML()).toBe(unsaved);
        expect(screen.getByText(/Unsaved changes —/)).toBeVisible();
        expect(saves).toBe(savesBefore);
      }
      if (surface.startsWith("content-type") || surface === "content-rename") {
        const unsaved = editor.getHTML();
        metadata = {
          ...metadata,
          filename: surface === "content-type-binary" ? "replacement.pdf" : "renamed.txt",
          content_type:
            surface === "content-type-binary"
              ? "application/pdf"
              : surface === "content-rename"
                ? "text/markdown"
                : "text/plain",
        };
        const before = { ...readCounts };
        await client.invalidateQueries({
          queryKey: factoryKeys.file("project", "file"),
          exact: true,
        });
        expect(readCounts).toEqual({ ...before, metadata: before.metadata + 1 });
        expect(editor.isDestroyed).toBe(false);
        expect(editor.getHTML()).toBe(unsaved);
        expect(
          await screen.findByText(
            "This file was renamed or changed type. Save or discard to see the new version",
          ),
        ).toBeVisible();
        await client.invalidateQueries({
          queryKey: [...factoryKeys.file("project", "file"), "content"],
        });
        expect(editor.isDestroyed).toBe(false);
        expect(editor.getHTML()).toBe(unsaved);
        act(() => navigate("/elsewhere"));
        fireEvent.click(await screen.findByRole("button", { name: "Keep editing" }));
        const savesBefore = saves;
        acceptSave = true;
        fireEvent.click(screen.getByText("Retry", { exact: true }));
        if (surface === "content-type-binary") {
          await screen.findByText("Retry", { exact: true });
          expect(saves).toBe(savesBefore);
          expect(editor.isDestroyed).toBe(false);
          expect(editor.getHTML()).toBe(unsaved);
          expect(screen.getByText(/Retain my refused edit/)).toBeVisible();
        } else {
          await waitFor(() => expect(savedName).toBe("renamed.txt"));
          await waitFor(() =>
            expect(screen.queryByText(/This file was renamed or changed type/)).toBeNull(),
          );
        }
        cleanup();
        window.history.replaceState({}, "", "/");
        return;
      }
      if (surface.startsWith("content-read")) {
        const unsaved = editor.getHTML();
        readRefused = true;
        fireEvent.click(screen.getByRole("button", { name: "Load more comments" }));
        expect(await screen.findByRole("alert")).toHaveTextContent("Comments refused");
        if (surface === "content-read-metadata" || surface.startsWith("content-read-retry")) {
          await client.invalidateQueries({
            queryKey: factoryKeys.file("project", "file"),
            exact: true,
          });
          await waitFor(() =>
            expect(client.getQueryState(factoryKeys.file("project", "file"))?.error).toMatchObject({
              status: 403,
            }),
          );
        }
        expect(editor.isDestroyed).toBe(false);
        await waitFor(() => expect(editor.isEditable).toBe(false));
        expect(screen.getByText(/Retain my refused edit/)).not.toBeVisible();
        expect(screen.queryByLabelText("File comment")).toBeNull();
        if (surface.startsWith("content-read-retry")) {
          const before = { ...readCounts };
          fireEvent.click(screen.getByRole("button", { name: "Retry file" }));
          await waitFor(() => expect(readCounts.metadata).toBe(before.metadata + 1));
          await waitFor(() =>
            expect(screen.getByRole("button", { name: "Retry file" })).toBeEnabled(),
          );
          expect({
            metadata: readCounts.metadata - before.metadata,
            content: readCounts.content - before.content,
            comments: readCounts.comments - before.comments,
          }).toEqual({ metadata: 1, content: 1, comments: 1 });
          expect(screen.getByText(/Retain my refused edit/)).not.toBeVisible();
        }
        readRefused = false;
        if (surface.endsWith("-conflict")) serverText = "# Notes\n\nChanged server text.\n";
        if (surface.startsWith("content-read-retry")) {
          const before = { ...readCounts };
          const savesBefore = saves;
          fireEvent.click(screen.getByRole("button", { name: "Retry file" }));
          await waitFor(() => expect(screen.getByText(/Retain my refused edit/)).toBeVisible());
          expect({
            metadata: readCounts.metadata - before.metadata,
            content: readCounts.content - before.content,
            comments: readCounts.comments - before.comments,
          }).toEqual({ metadata: 1, content: 1, comments: 1 });
          expect(saves).toBe(savesBefore);
          if (surface.endsWith("-conflict")) {
            fireEvent.click(screen.getByRole("button", { name: "Keep mine" }));
          } else {
            expect(screen.getByText(/Unsaved changes —/)).toBeInTheDocument();
            fireEvent.click(screen.getByText("Retry", { exact: true }));
          }
          await waitFor(() => expect(saves).toBe(savesBefore + 1));
          await screen.findByText("Retry", { exact: true });
        } else {
          await client.invalidateQueries({ queryKey: factoryKeys.file("project", "file") });
        }
        await waitFor(() => expect(screen.getByText(/Retain my refused edit/)).toBeVisible());
        expect(editor.getHTML()).toBe(unsaved);
        expect(editor.isDestroyed).toBe(false);
        expect(editor.isEditable).toBe(true);
      }
      const leave = () =>
        surface === "content-back" ? window.history.back() : act(() => navigate("/elsewhere"));
      leave();
      expect(await screen.findByRole("heading", { name: "Unsaved changes" })).toBeInTheDocument();
      if (surface === "content-back") {
        const previousPops = observedPops;
        window.history.back();
        await waitFor(() => {
          expect(observedPops).toBeGreaterThan(previousPops);
          expect(window.location.pathname).toBe("/project");
        });
      }
      fireEvent.click(screen.getByRole("button", { name: "Keep editing" }));
      expect(screen.queryByText("Other route")).toBeNull();
      expect(screen.getByText(/Retain my refused edit/)).toBeInTheDocument();
      await waitFor(() =>
        expect(screen.queryByRole("heading", { name: "Unsaved changes" })).toBeNull(),
      );
      leave();
      fireEvent.click(await screen.findByRole("button", { name: "Discard changes" }));
      expect(await screen.findByText("Other route")).toBeInTheDocument();
      window.history.replaceState({}, "", "/");
      return;
    }
    serve((path, init) =>
      path.endsWith("/comments") && init?.method === "POST"
        ? json({ error: { code: "forbidden", message: "Comment refused" } }, 403)
        : undefined,
    );
    show(
      <ProjectFileViewer
        projectId="project"
        fileId="file"
        level={LEVEL_EDIT}
        onClose={() => {}}
        onDeleted={() => {}}
      />,
    );
    const draft = await screen.findByLabelText("File comment");
    fireEvent.change(draft, { target: { value: "Keep this draft" } });
    fireEvent.click(screen.getByRole("button", { name: "Post comment" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Comment refused");
    expect(draft).toHaveValue("Keep this draft");
  });

  it("blocks a text selection that is too long to quote", async () => {
    const content = "x".repeat(2_001);
    serve((path) =>
      path.endsWith("/content")
        ? new Response(content, { headers: { "Content-Type": "text/plain" } })
        : undefined,
    );
    show(
      <ProjectFileViewer
        projectId="project"
        fileId="file"
        level={LEVEL_EDIT}
        onClose={() => {}}
        onDeleted={() => {}}
      />,
    );
    const text = await screen.findByText(content);
    const range = document.createRange();
    range.selectNodeContents(text);
    range.getBoundingClientRect = () => new DOMRect(0, 0, 50, 20);
    window.getSelection()!.removeAllRanges();
    window.getSelection()!.addRange(range);
    fireEvent.mouseUp(text);
    fireEvent.click(screen.getByRole("button", { name: "Add comment" }));
    expect(screen.getByRole("alert")).toHaveTextContent("Select a smaller range");
    fireEvent.change(screen.getByLabelText("File comment"), { target: { value: "Review" } });
    expect(screen.getByRole("button", { name: "Post comment" })).toBeDisabled();
    window.getSelection()!.removeAllRanges();
  });

  it("clears a revoked image URL when a replacement preview fails", async () => {
    const create = vi
      .fn()
      .mockReturnValueOnce("blob:preview")
      .mockImplementationOnce(() => {
        throw new Error("Preview failed");
      });
    const revoke = vi.fn();
    vi.stubGlobal(
      "URL",
      class extends URL {
        static override createObjectURL = create;
        static override revokeObjectURL = revoke;
      },
    );
    serve((path) =>
      path === `${base}/files/file` ? json({ ...file, content_type: "image/png" }) : undefined,
    );
    const client = show(
      <ProjectFileViewer
        projectId="project"
        fileId="file"
        level={LEVEL_READ}
        onClose={() => {}}
        onDeleted={() => {}}
      />,
    );
    expect(await screen.findByRole("img", { name: "Design notes" })).toHaveAttribute(
      "src",
      "blob:preview",
    );
    await client.invalidateQueries({
      queryKey: [...factoryKeys.file("project", "file"), "content"],
    });
    expect(await screen.findByRole("alert")).toHaveTextContent("Unable to display this file");
    expect(screen.queryByRole("img", { name: "Design notes" })).toBeNull();
    expect(revoke).toHaveBeenCalledWith("blob:preview");
  });

  it.each(["text/html", "image/svg+xml", "application/octet-stream"])(
    "offers download only for %s",
    async (content_type) => {
      serve((path) => {
        if (path === `${base}/files/file`) return json({ ...file, content_type });
        return undefined;
      });
      show(
        <ProjectFileViewer
          projectId="project"
          fileId="file"
          level={LEVEL_READ}
          onClose={() => {}}
          onDeleted={() => {}}
        />,
      );
      expect(
        await screen.findByText("Preview unavailable for this file type. Download to open it."),
      ).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Download" })).toBeInTheDocument();
      expect(vi.mocked(authenticatedFetch).mock.calls.some(([path]) => path === file.url)).toBe(
        false,
      );
      expect(
        screen.getByRole("region", { name: "File preview" }).querySelector("iframe,svg,img"),
      ).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: "Download" }));
      await waitFor(() => expect(downloadApiFile).toHaveBeenCalledWith(file.url, file.filename));
      await waitFor(() => expect(screen.getByRole("button", { name: "Download" })).toBeEnabled());
      vi.mocked(downloadApiFile).mockRejectedValueOnce(new Error("Download refused"));
      fireEvent.click(screen.getByRole("button", { name: "Download" }));
      expect(await screen.findByRole("alert")).toHaveTextContent("Download refused");
      expect(
        screen.getByText("Preview unavailable for this file type. Download to open it."),
      ).toBeInTheDocument();
      vi.mocked(downloadApiFile).mockResolvedValueOnce();
      fireEvent.click(screen.getByRole("button", { name: "Download" }));
      await waitFor(() => expect(downloadApiFile).toHaveBeenCalledTimes(3));
    },
  );

  it("hides cached file details after a managed download confirms revoked access", async () => {
    let metadataDenied = false;
    serve((path) =>
      path === `${base}/files/file` && metadataDenied
        ? json({ error: { code: "forbidden", message: "File refused" } }, 403)
        : undefined,
    );
    vi.mocked(downloadApiFile).mockRejectedValueOnce(
      new ApiError("Download refused", 403, "forbidden"),
    );
    show(
      <ProjectFileViewer
        projectId="project"
        fileId="file"
        level={LEVEL_EDIT}
        onClose={() => {}}
        onDeleted={() => {}}
      />,
    );
    expect(await screen.findByRole("heading", { name: "Design notes" })).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("File comment"), {
      target: { value: "Keep after access loss" },
    });
    expect(screen.getByLabelText("File comment")).toHaveValue("Keep after access loss");
    metadataDenied = true;
    fireEvent.click(screen.getByRole("button", { name: "Download" }));
    expect(await screen.findByRole("heading", { name: "File" })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Design notes" })).toBeNull();
    expect(screen.queryByLabelText("File comment")).toBeNull();

    metadataDenied = false;
    fireEvent.click(screen.getByRole("button", { name: "Retry file" }));
    expect(await screen.findByRole("heading", { name: "Design notes" })).toBeInTheDocument();
    expect(screen.getByLabelText("File comment")).toHaveValue("Keep after access loss");
  });

  it("keeps cached file details when metadata remains readable after a missing download", async () => {
    vi.mocked(downloadApiFile).mockRejectedValueOnce(
      new ApiError("Download missing", 404, "not_found"),
    );
    const client = show(
      <ProjectFileViewer
        projectId="project"
        fileId="file"
        level={LEVEL_EDIT}
        onClose={() => {}}
        onDeleted={() => {}}
      />,
    );
    expect(await screen.findByRole("heading", { name: "Design notes" })).toBeInTheDocument();
    const metadataReadsBeforeDownload = vi
      .mocked(authenticatedFetch)
      .mock.calls.filter(([path]) => path === `${base}/files/file`).length;
    fireEvent.click(screen.getByRole("button", { name: "Download" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Download missing");
    await waitFor(() =>
      expect(
        vi.mocked(authenticatedFetch).mock.calls.filter(([path]) => path === `${base}/files/file`)
          .length,
      ).toBeGreaterThan(metadataReadsBeforeDownload),
    );
    await waitFor(() =>
      expect(client.getQueryState(factoryKeys.file("project", "file"))?.fetchStatus).toBe("idle"),
    );
    expect(screen.getByRole("heading", { name: "Design notes" })).toBeInTheDocument();
    expect(screen.getByLabelText("File comment")).toBeInTheDocument();
  });

  it.each([
    ["text", "text/plain", 2 * 1024 * 1024, true],
    ["text", "text/plain", 2 * 1024 * 1024 + 1, false],
    ["PDF", "application/pdf", 8 * 1024 * 1024, true],
    ["PDF", "application/pdf", 8 * 1024 * 1024 + 1, false],
    ["image", "image/png", 10 * 1024 * 1024, true],
    ["image", "image/png", 10 * 1024 * 1024 + 1, false],
    ["video", "video/mp4", 50 * 1024 * 1024, true],
    ["video", "video/mp4", 50 * 1024 * 1024 + 1, false],
  ])(
    "%s (%s) preview at %i bytes fetches content: %s",
    async (_kind, content_type, bytes, fetchesContent) => {
      serve((path) =>
        path === `${base}/files/file` ? json({ ...file, content_type, bytes }) : undefined,
      );
      show(
        <ProjectFileViewer
          projectId="project"
          fileId="file"
          level={LEVEL_READ}
          onClose={() => {}}
          onDeleted={() => {}}
        />,
      );

      await screen.findByRole("heading", { name: "Design notes" });
      if (fetchesContent) {
        await waitFor(() =>
          expect(vi.mocked(authenticatedFetch).mock.calls.some(([path]) => path === file.url)).toBe(
            true,
          ),
        );
      } else {
        expect(
          await screen.findByText("File is too large to preview. Download to open it."),
        ).toBeInTheDocument();
        expect(vi.mocked(authenticatedFetch).mock.calls.some(([path]) => path === file.url)).toBe(
          false,
        );
      }
    },
  );

  // A lossy decode followed by autosave silently destroys non-UTF-8 uploads.
  it.each([
    ["utf8", "notes.txt", "text/plain"],
    ["bom", "notes.txt", "text/plain"],
    ["invalid", "notes.txt", "text/plain"],
    ["utf8", "page.html", "text/plain"],
    ["invalid", "notes.csv", "text/csv"],
    ["invalid", "notes.tsv", "text/tab-separated-values"],
  ] as const)(
    "renders authorized text safely and preserves its encoding (%s, %s)",
    async (encoding, filename, content_type) => {
      const payload =
        filename === "page.html"
          ? "<strong>Literal project text</strong>"
          : "<script>unsafe()</script>";
      const original =
        encoding === "invalid"
          ? filename.endsWith(".txt")
            ? new Uint8Array([0x63, 0x61, 0x66, 0xe9])
            : new Uint8Array([
                ...new TextEncoder().encode(
                  filename.endsWith(".csv") ? "Name,Value\ncaf" : "Name\tValue\ncaf",
                ),
                0xe9,
                ...new TextEncoder().encode(filename.endsWith(".csv") ? ",1\n" : "\t1\n"),
              ])
          : new TextEncoder().encode((encoding === "bom" ? "\ufeff" : "") + payload);
      serve((path) =>
        path === `${base}/files/file`
          ? json({ ...file, filename, content_type })
          : path.endsWith("/content")
            ? new Response(original, { headers: { "Content-Type": content_type } })
            : undefined,
      );
      const client = show(
        <ProjectFileViewer
          projectId="project"
          fileId="file"
          level={encoding === "invalid" ? LEVEL_EDIT : LEVEL_READ}
          onClose={() => {}}
          onDeleted={() => {}}
        />,
      );
      if (encoding === "invalid") {
        expect(
          await screen.findByText("Preview not available for binary files."),
        ).toBeInTheDocument();
        fireEvent.pointerDown(screen.getByRole("button", { name: /View mode:/ }), {
          button: 0,
          ctrlKey: false,
        });
        expect(screen.getByRole("menuitem", { name: "Source" })).toBeInTheDocument();
        expect(screen.queryByRole("menuitem", { name: "Edit" })).toBeNull();
      } else expect(await screen.findByText(payload)).toBeInTheDocument();
      const cached = client.getQueryData<FileContentModule.FileContentResponse>([
        ...factoryKeys.file("project", "file"),
        "content",
        "viewer",
      ])!;
      const fresh = await fetchFileContent("temp:project-file:project:file", "notes.txt");
      const rawBytes =
        encoding === "invalid"
          ? await Promise.all(
              [cached, fresh].map(async (data) => new Uint8Array(await data.blob!.arrayBuffer())),
            )
          : null;
      for (const data of [cached, fresh]) {
        expect(data.encoding).toBe(encoding === "invalid" ? "base64" : "utf-8");
        if (encoding !== "invalid")
          expect(data.content).toBe((encoding === "bom" ? "\ufeff" : "") + payload);
      }
      if (rawBytes) for (const bytes of rawBytes) expect(bytes).toEqual(original);
      expect(document.querySelector("script")).toBeNull();
      expect(document.querySelector("iframe[srcdoc]")).toBeNull();
      if (encoding !== "invalid") expect(screen.queryByLabelText("File comment")).toBeNull();
    },
  );

  it.each([
    ["csv", "text/csv", ",", LEVEL_READ],
    ["tsv", "text/tab-separated-values", "\t", LEVEL_READ],
    ["csv", "text/csv", ",", LEVEL_EDIT],
    ["tsv", "text/tab-separated-values", "\t", LEVEL_EDIT],
    ["csv", "text/csv", ",", LEVEL_EDIT, "moved"],
    ["csv", "text/csv", ",", LEVEL_EDIT, "missing"],
  ])(
    "reveals a %s comment's source from its link and from Preview (%s, %s, level=%s, resolved=%s)",
    async (extension, mime, separator, level, resolved = "") => {
      const content = `name${separator}city\nRiley${separator}Oslo`;
      const anchored = {
        ...comment,
        start_index: resolved ? 0 : 10,
        end_index: resolved ? 5 : 15,
        anchor_content: resolved === "missing" ? "Morgan" : "Riley",
        status: resolved ? "addressed" : "draft",
      };
      let posted: unknown;
      const second = {
        ...anchored,
        id: "second",
        status: "draft",
        body: "Check the header",
        start_index: 0,
        end_index: 4,
        anchor_content: "name",
      };
      let nextLink!: () => void;
      function LinkNavigation() {
        const navigate = useNavigate();
        useLayoutEffect(() => {
          nextLink = () => navigate("/?comment=second");
        }, [navigate]);
        return null;
      }
      serve((path, init) => {
        if (path.endsWith("/comments") && init?.method === "POST") {
          posted = JSON.parse(String(init.body));
          return json({ ...anchored, ...(posted as object), id: "reply" });
        }
        if (path === `${base}/files/file`)
          return json({ ...file, filename: `people.${extension}`, content_type: mime });
        if (path.endsWith("/content"))
          return new Response(content, { headers: { "Content-Type": mime } });
        if (path.endsWith("/comments")) return json(page([anchored, second]));
        return undefined;
      });
      show(
        <>
          <LinkNavigation />
          <ProjectFileViewer
            projectId="project"
            fileId="file"
            level={level}
            onClose={() => {}}
            onDeleted={() => {}}
          />
        </>,
        undefined,
        ["/?comment=comment"],
      );
      if (resolved) fireEvent.click(await screen.findByRole("button", { name: /^Resolved/ }));
      await screen.findByText("Review this");
      if (resolved) {
        await screen.findByRole("button", { name: "View mode: Source" });
        if (resolved === "moved") {
          await waitFor(() =>
            expect(
              screen.getByRole("dialog").querySelector('[data-line="2"] .bg-yellow-400\\/25'),
            ).toHaveStyle({ left: "calc(0.75rem + 0ch)", width: "5ch" }),
          );
        } else {
          expect(await screen.findByText(/Unanchored/)).toBeVisible();
          expect(screen.getByRole("dialog").querySelector(".bg-yellow-400\\/25")).toBeNull();
        }
        fireEvent.click(screen.getByRole("button", { name: "Reply" }));
        fireEvent.click(screen.getByRole("button", { name: /^Open\s*\d*$/ }));
        fireEvent.change(screen.getByLabelText("File comment"), {
          target: { value: "Resolved reply" },
        });
        if (resolved === "missing") {
          expect(screen.getByRole("button", { name: "Post comment" })).toBeDisabled();
          expect(posted).toBeUndefined();
        } else {
          expect(screen.getByText(/Comment on selected range \(10–15\)/)).toBeVisible();
          fireEvent.click(screen.getByRole("button", { name: "Post comment" }));
          await waitFor(() =>
            expect(posted).toMatchObject({
              start_index: 10,
              end_index: 15,
              anchor_content: "Riley",
            }),
          );
        }
        return;
      }
      await waitFor(() =>
        expect(screen.getByRole("button", { name: "View mode: Source" })).toBeInTheDocument(),
      );
      expect(screen.queryByRole("table")).toBeNull();
      expect(screen.getByRole("dialog").querySelector('[data-line="2"]')).toHaveTextContent(
        "Riley",
      );
      expect(
        screen.getByRole("dialog").querySelector('[data-line="2"] .bg-yellow-400\\/25'),
      ).not.toBeNull();
      fireEvent.pointerDown(screen.getByRole("button", { name: /View mode:/ }), {
        button: 0,
        ctrlKey: false,
      });
      fireEvent.click(screen.getByRole("menuitem", { name: "Preview" }));
      expect(await screen.findByRole("table")).toBeInTheDocument();
      fireEvent.click(screen.getByText("Review this"));
      await waitFor(() =>
        expect(screen.getByRole("button", { name: "View mode: Source" })).toBeInTheDocument(),
      );
      expect(screen.queryByRole("table")).toBeNull();
      expect(screen.getByRole("dialog").querySelector('[data-line="2"]')).toHaveTextContent(
        "Riley",
      );
      fireEvent.pointerDown(screen.getByRole("button", { name: /View mode:/ }), {
        button: 0,
        ctrlKey: false,
      });
      fireEvent.click(screen.getByRole("menuitem", { name: "Preview" }));
      expect(await screen.findByRole("table")).toBeInTheDocument();
      act(() => nextLink());
      await waitFor(() =>
        expect(screen.getByRole("button", { name: "View mode: Source" })).toBeInTheDocument(),
      );
      expect(
        screen.getByRole("dialog").querySelector('[data-line="1"] .bg-yellow-400\\/25'),
      ).not.toBeNull();
      if (level === LEVEL_EDIT) {
        fireEvent.pointerDown(screen.getByRole("button", { name: /View mode:/ }), {
          button: 0,
          ctrlKey: false,
        });
        fireEvent.click(screen.getByRole("menuitem", { name: "Edit" }));
        await waitFor(() =>
          expect(screen.getByRole("button", { name: "View mode: Edit" })).toBeInTheDocument(),
        );
        expect(screen.queryByRole("table")).toBeNull();
      }
    },
  );

  it.each([
    ["![Remote preview](https://images.example.test/preview.png)", "notes.md", "text/markdown"],
    [
      '<img src="https://images.example.test/preview.png" alt="Remote preview">',
      "notes.md",
      "text/markdown",
    ],
    ["![Relative preview](diagrams/example.png)", "notes.md", "text/markdown"],
    ["![Remote preview](https://images.example.test/preview.png)", "NOTES.MD", "text/plain"],
    ["![Relative preview](diagrams/example.png)", "notes.markdown", "text/plain"],
    ["Large preview", "large.md", "text/markdown"],
    ["Small preview", "small.md", "text/markdown"],
    ["Formatted duplicate", "notes.txt", "text/markdown"],
    [
      "[Related notes](/v1/projects/project/files/other/content)\n\n[Download notes](/v1/projects/project/files/other/content?download=1)",
      "notes.md",
      "text/markdown",
    ],
  ])(
    "keeps uploaded Markdown readable without remote image sources: %s (%s, %s)",
    async (image, filename, content_type) => {
      const projectLink = image.startsWith("[Related notes]");
      const formattedDuplicate = filename === "notes.txt";
      const fetchRequest = vi.fn();
      vi.stubGlobal("fetch", fetchRequest);
      serve((path) => {
        if (path === `${base}/files/other`)
          return json({
            ...file,
            id: "other",
            filename: "linked.md",
            title: "Linked notes",
            content_type: "text/markdown",
            url: `${base}/files/other/content`,
          });
        if (path === `${base}/files/other/content`)
          return new Response("# Linked notes\n\nOther project document.", {
            headers: { "Content-Type": "text/markdown" },
          });
        if (path === `${base}/files/file`) return json({ ...file, filename, content_type });
        if (["large.md", "small.md"].includes(filename) && path.endsWith("/comments"))
          return json(
            page([{ ...comment, start_index: 2, end_index: 14, anchor_content: "Shared notes" }]),
          );
        if (formattedDuplicate && path.endsWith("/comments"))
          return json(
            page([{ ...comment, start_index: 2, end_index: 12, anchor_content: "key term" }]),
          );
        if (path.endsWith("/content"))
          return new Response(
            formattedDuplicate
              ? "**key** term\n\nkey term"
              : `# Shared notes\n\nKeep this text.\n\n${image}${filename === "large.md" ? " Plain paragraph.".repeat(18000) : ""}`,
            {
              headers: { "Content-Type": content_type },
            },
          );
        return undefined;
      });
      const viewer = (
        <ProjectFileViewer
          projectId="project"
          fileId="file"
          level={
            image.includes("Relative preview") || projectLink || formattedDuplicate
              ? LEVEL_EDIT
              : LEVEL_READ
          }
          onClose={() => {}}
          onDeleted={() => {}}
        />
      );
      function HostedMarkdown() {
        const [sessionPath, setSessionPath] = useState("");
        const sessionFiles = useMemo(
          () => ({
            openFile: setSessionPath,
            openGithubTab: () => {},
            isChangedPath: () => false,
            conversationId: "session",
            workspaceRoot: null,
            workspaceHome: null,
          }),
          [],
        );
        return (
          <FileViewerContext.Provider value={sessionFiles}>
            <output data-testid="session-file-path">{sessionPath}</output>
            <LocationState />
            <ProjectFileViewerHost projectId="project" level={LEVEL_EDIT} />
            {viewer}
          </FileViewerContext.Provider>
        );
      }
      show(projectLink ? <HostedMarkdown /> : viewer);
      if (formattedDuplicate) {
        fireEvent.click(await screen.findByText("Review this"));
        await waitFor(() => {
          const paragraphs = screen.getByRole("dialog").querySelectorAll(".tiptap p");
          expect(paragraphs).toHaveLength(2);
          expect(
            Array.from(
              paragraphs[0].querySelectorAll('.md-comment-active[data-comment-id="comment"]'),
            )
              .map((node) => node.textContent)
              .join(""),
          ).toBe("key term");
          expect(
            paragraphs[1].querySelector('.md-comment-active[data-comment-id="comment"]'),
          ).toBeNull();
        });
        fireEvent.pointerDown(screen.getByRole("button", { name: /View mode:/ }), {
          button: 0,
          ctrlKey: false,
        });
        fireEvent.click(screen.getByRole("menuitem", { name: "Source" }));
        await waitFor(() =>
          expect(
            screen.getByRole("dialog").querySelector('[data-line="1"] .bg-yellow-400\\/25'),
          ).toHaveStyle({ left: "calc(0.75rem + 2ch)", width: "10ch" }),
        );
        expect(
          screen.getByRole("dialog").querySelector('[data-line="3"] .bg-yellow-400\\/25'),
        ).toBeNull();
        return;
      }
      if (filename === "large.md") await screen.findByRole("button", { name: /View mode:/ });
      else {
        expect(await screen.findByRole("heading", { name: "Shared notes" })).toBeInTheDocument();
        expect(screen.getByText("Keep this text.")).toBeInTheDocument();
      }
      if (projectLink) {
        const anchor = screen.getByRole("link", { name: "Related notes" });
        expect(anchor.closest(".tiptap")).toHaveAttribute("contenteditable", "true");
        fireEvent.click(anchor, { altKey: true });
        expect(screen.getByTestId("viewer-url")).toHaveTextContent("artifact=file");
        const range = document.createRange();
        range.selectNodeContents(anchor);
        window.getSelection()!.removeAllRanges();
        window.getSelection()!.addRange(range);
        fireEvent.click(anchor, { detail: 2 });
        expect(screen.getByTestId("viewer-url")).toHaveTextContent("artifact=file");
        window.getSelection()!.removeAllRanges();
        fireEvent.click(screen.getByRole("link", { name: "Download notes" }));
        expect(screen.getByTestId("viewer-url")).toHaveTextContent("artifact=file");
        expect(screen.getByTestId("session-file-path")).toBeEmptyDOMElement();
        fireEvent.click(anchor, { detail: 1 });
        await waitFor(() =>
          expect(screen.getByTestId("viewer-url")).toHaveTextContent("artifact=other"),
        );
        expect(await screen.findByText("Other project document.")).toBeVisible();
        expect(screen.getByTestId("session-file-path")).toBeEmptyDOMElement();
        return;
      }
      expect(
        document.querySelector('img[src^="https:"], img[src^="http:"], img[srcset]'),
      ).toBeNull();
      expect(fetchRequest.mock.calls.filter(([url]) => url !== "/v1/me")).toEqual([]);
      expect(
        vi
          .mocked(authenticatedFetch)
          .mock.calls.some(([url]) => String(url).includes("/resources/")),
      ).toBe(false);
      fireEvent.pointerDown(screen.getByRole("button", { name: /View mode:/ }), {
        button: 0,
        ctrlKey: false,
      });
      if (image.includes("Relative preview"))
        expect(screen.getByRole("menuitem", { name: "Edit" })).toBeInTheDocument();
      else expect(screen.queryByRole("menuitem", { name: "Edit" })).toBeNull();
      fireEvent.click(screen.getByRole("menuitem", { name: "Source" }));
      expect(screen.queryByRole("heading", { name: "Shared notes" })).toBeNull();
      if (filename === "large.md") {
        await waitFor(() =>
          expect(screen.getByRole("dialog").querySelector('[data-line="1"]')).toHaveTextContent(
            "# Shared notes",
          ),
        );
        expect(
          screen.getByRole("dialog").querySelector('[contenteditable="true"], textarea.inputarea'),
        ).toBeNull();
      } else expect(screen.getByText(/# Shared notes/)).toBeInTheDocument();
      fireEvent.pointerDown(screen.getByRole("button", { name: /View mode:/ }), {
        button: 0,
        ctrlKey: false,
      });
      fireEvent.click(screen.getByRole("menuitem", { name: "Preview" }));
      if (filename !== "large.md") {
        // Preview rendering can outlast the menu's close under concurrent shard load.
        expect(
          await screen.findByRole("heading", { name: "Shared notes" }, { timeout: 2500 }),
        ).toBeInTheDocument();
        if (filename === "small.md") {
          fireEvent.click(await screen.findByText("Review this"));
          await waitFor(() =>
            expect(
              screen
                .getByRole("dialog")
                .querySelector('.tiptap .md-comment-active[data-comment-id="comment"]'),
            ).toHaveTextContent("Shared notes"),
          );
        }
      } else {
        fireEvent.click(await screen.findByText("Review this"));
        await waitFor(() =>
          expect(screen.getByRole("button", { name: "View mode: Source" })).toBeInTheDocument(),
        );
        expect(screen.getByRole("dialog").querySelector('[data-line="1"]')).toHaveTextContent(
          "# Shared notes",
        );
      }
    },
  );

  it("uses the stored PDF MIME without a filename extension and tolerates scanned geometry", async () => {
    serve((path) => {
      if (path === `${base}/files/file`) return json({ ...file, content_type: "application/pdf" });
      if (path.endsWith("/comments")) return json(page([comment]));
      if (path.endsWith("/content")) return new Response(new Uint8Array([37, 80, 68, 70]));
      return undefined;
    });
    show(
      <ProjectFileViewer
        projectId="project"
        fileId="file"
        level={LEVEL_READ}
        onClose={() => {}}
        onDeleted={() => {}}
      />,
    );
    expect(await screen.findByText(/PDF blob false \[\]/)).toBeInTheDocument();
    expect(screen.getByText("Review this")).toBeInTheDocument();
    expect(screen.queryByText(/__pdf__/)).toBeNull();
  });

  it.each([
    { text: "Quote", oversized: false },
    { text: "Quote".repeat(500), oversized: true },
    // Confirmed replacement invalidates old PDF rectangles without losing a reply draft.
    { text: "Quote", oversized: false, refresh: true },
  ])(
    "keeps PDF reply selection stable while typing (oversized=$oversized)",
    async ({ text, oversized, refresh = false }) => {
      let pdfByte = 70;
      let lateComment = false;
      const anchor = encodePdfAnchor(1, [{ x: 0.1, y: 0.2, w: 0.3, h: 0.04 }], text);
      serve((path) => {
        if (path === `${base}/files/file`)
          return json({ ...file, content_type: "application/pdf" });
        if (path.endsWith("/comments"))
          return json(
            page([
              { ...comment, ...anchor },
              ...(lateComment ? [{ ...comment, ...anchor, id: "late", body: "Later page" }] : []),
            ]),
          );
        if (path.endsWith("/content")) return new Response(new Uint8Array([37, 80, 68, pdfByte]));
        return undefined;
      });
      const client = show(
        <ProjectFileViewer
          projectId="project"
          fileId="file"
          level={LEVEL_EDIT}
          onClose={() => {}}
          onDeleted={() => {}}
        />,
      );
      await screen.findByText(/PDF blob true/);
      fireEvent.click(await screen.findByRole("button", { name: "Reply" }));
      await waitFor(() => expect(pdfSelectionEffect).toHaveBeenCalledTimes(1));
      fireEvent.change(screen.getByLabelText("File comment"), { target: { value: "First" } });
      fireEvent.change(screen.getByLabelText("File comment"), { target: { value: "Second" } });
      expect(pdfSelectionEffect).toHaveBeenCalledTimes(1);
      if (refresh) {
        pdfByte = 71;
        await client.invalidateQueries({
          queryKey: [...factoryKeys.file("project", "file"), "content"],
        });
        await waitFor(() =>
          expect(screen.getByRole("button", { name: "Post comment" })).toBeDisabled(),
        );
        expect(screen.getByLabelText("File comment")).toHaveValue("Second");
        expect(screen.getByText("Selection:").parentElement).toHaveTextContent("Quote");
        expect(screen.getByText(/PDF blob true/)).toHaveTextContent("[]");
        expect(screen.getByText("Review this")).toBeInTheDocument();
        lateComment = true;
        await client.invalidateQueries({
          queryKey: [...factoryKeys.file("project", "file"), "comments"],
        });
        expect(await screen.findByText("Later page")).toBeInTheDocument();
        expect(screen.getByText(/PDF blob true/)).toHaveTextContent("[]");
      }
      if (oversized) {
        expect(screen.getByRole("alert")).toHaveTextContent("Select a smaller range");
        expect(screen.getByRole("button", { name: "Post comment" })).toBeDisabled();
        expect(
          vi.mocked(authenticatedFetch).mock.calls.some(([, init]) => init?.method === "POST"),
        ).toBe(false);
      }
    },
  );

  it.each([
    { viewerId: null, createdBy: null, concurrent: false },
    { viewerId: "owner@example.test", createdBy: "owner@example.test", concurrent: true },
    { viewerId: "owner@example.test", createdBy: "owner@example.test", concurrent: "reopen" },
    // A saved edit must be acknowledged across panel lifetimes without erasing newer revisions.
    { viewerId: "owner@example.test", createdBy: "owner@example.test", concurrent: "hidden" },
    { viewerId: "owner@example.test", createdBy: "owner@example.test", concurrent: "restored" },
  ])(
    "keeps newly posted comments visible beyond loaded pages through edit, resolve and deletion: %j",
    async ({ viewerId, createdBy, concurrent }) => {
      vi.mocked(getCurrentUserId).mockReturnValue(viewerId);
      let saved = { ...comment, id: "new-comment", body: "Fresh comment", created_by: createdBy };
      let finishEdit: (() => void) | undefined;
      let delayEdit = true;
      let otherLoaded = false;
      const other = {
        ...comment,
        id: "other-comment",
        body: "Other comment",
        created_by: createdBy,
      };
      serve(async (path, init) => {
        if (path.endsWith("/comments"))
          return json(init?.method === "POST" ? saved : page(otherLoaded ? [other] : [], "later"));
        if (path.endsWith("/comments/new-comment")) {
          if (init?.method === "PATCH") {
            const changes = JSON.parse(init.body as string);
            if (changes.body && delayEdit) {
              await new Promise<void>((resolve) => {
                finishEdit = resolve;
              });
              delayEdit = false;
            }
            saved = { ...saved, ...changes };
          }
          return json(saved);
        }
        return undefined;
      });
      const client = show(
        <ProjectFileViewer
          projectId="project"
          fileId="file"
          level={LEVEL_EDIT}
          onClose={() => {}}
          onDeleted={() => {}}
        />,
      );
      fireEvent.change(await screen.findByLabelText("File comment"), {
        target: { value: "Fresh comment" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Post comment" }));
      expect(await screen.findByText("Fresh comment")).toBeInTheDocument();
      expect(screen.getByLabelText("File comment")).toHaveValue("");
      await client.invalidateQueries({
        queryKey: [...factoryKeys.file("project", "file"), "comments"],
      });
      expect(screen.getByText("Fresh comment")).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "Edit comment" }));
      fireEvent.change(screen.getByLabelText("Edit file comment"), {
        target: { value: "Edited comment" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Save comment" }));
      await waitFor(() => expect(finishEdit).toBeTypeOf("function"));
      if (concurrent === "hidden" || concurrent === "restored") {
        fireEvent.click(screen.getByRole("button", { name: "Hide comments" }));
        if (concurrent === "restored")
          fireEvent.click(screen.getByRole("button", { name: "Show comments" }));
        await act(async () => {
          finishEdit!();
        });
        if (concurrent === "hidden")
          fireEvent.click(screen.getByRole("button", { name: "Show comments" }));
        await waitFor(() => expect(screen.queryByLabelText("Edit file comment")).toBeNull());
        expect(screen.getByText("Edited comment")).toBeInTheDocument();
        fireEvent.click(screen.getByRole("button", { name: "Hide comments" }));
        fireEvent.click(screen.getByRole("button", { name: "Show comments" }));
        expect(screen.queryByLabelText("Edit file comment")).toBeNull();
        return;
      }
      if (concurrent === "reopen") {
        fireEvent.click(screen.getByRole("button", { name: "Hide comments" }));
        fireEvent.click(screen.getByRole("button", { name: "Show comments" }));
        fireEvent.change(screen.getByLabelText("Edit file comment"), {
          target: { value: "Keep reopened edit" },
        });
        fireEvent.change(screen.getByLabelText("Edit file comment"), {
          target: { value: "Edited comment" },
        });
        await act(async () => {
          finishEdit!();
        });
        fireEvent.click(screen.getByRole("button", { name: "Hide comments" }));
        fireEvent.click(screen.getByRole("button", { name: "Show comments" }));
        expect(screen.getByLabelText("Edit file comment")).toHaveValue("Edited comment");
        return;
      }
      if (concurrent) {
        otherLoaded = true;
        await client.invalidateQueries({
          queryKey: [...factoryKeys.file("project", "file"), "comments"],
        });
        const otherCard = (await screen.findByText("Other comment")).closest(".rounded-lg")!;
        fireEvent.click(
          within(otherCard as HTMLElement).getByRole("button", { name: "Edit comment" }),
        );
        fireEvent.change(within(otherCard as HTMLElement).getByLabelText("Edit file comment"), {
          target: { value: "Keep the other draft" },
        });
        finishEdit!();
        await waitFor(() => expect(screen.getByText("Edited comment")).toBeInTheDocument());
        fireEvent.click(screen.getByRole("button", { name: "Hide comments" }));
        fireEvent.click(screen.getByRole("button", { name: "Show comments" }));
        expect(screen.getByLabelText("Edit file comment")).toHaveValue("Keep the other draft");
        return;
      }
      fireEvent.change(screen.getByLabelText("Edit file comment"), {
        target: { value: "Newer comment draft" },
      });
      finishEdit!();
      await waitFor(() =>
        expect(screen.getByRole("button", { name: "Save comment" })).toBeEnabled(),
      );
      expect(screen.getByLabelText("Edit file comment")).toHaveValue("Newer comment draft");
      expect(saved.body).toBe("Edited comment");
      fireEvent.click(screen.getByRole("button", { name: "Save comment" }));
      await waitFor(() => expect(screen.queryByLabelText("Edit file comment")).toBeNull());
      expect(screen.getByText("Newer comment draft")).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "Resolve" }));
      fireEvent.click(screen.getByRole("button", { name: /^Resolved/ }));
      expect(await screen.findByRole("button", { name: "Reopen" })).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "Delete comment" }));
      await waitFor(() => expect(screen.queryByText("Newer comment draft")).toBeNull());
      await client.invalidateQueries({
        queryKey: [...factoryKeys.file("project", "file"), "comments"],
      });
      expect(screen.queryByText("Newer comment draft")).toBeNull();
    },
  );

  it.each([
    { viewerId: null, createdBy: null, level: LEVEL_READ, canEdit: false, canDelete: false },
    {
      viewerId: "owner@example.test",
      createdBy: "owner@example.test",
      level: LEVEL_EDIT,
      canEdit: true,
      canDelete: true,
    },
    {
      viewerId: "owner@example.test",
      createdBy: null,
      level: LEVEL_EDIT,
      canEdit: true,
      canDelete: true,
    },
    {
      viewerId: null,
      createdBy: "other@example.test",
      level: LEVEL_EDIT,
      canEdit: false,
      canDelete: false,
    },
    {
      viewerId: "owner@example.test",
      createdBy: "other@example.test",
      level: LEVEL_EDIT,
      canEdit: false,
      canDelete: false,
    },
    {
      viewerId: "owner@example.test",
      createdBy: "other@example.test",
      level: LEVEL_MANAGE,
      canEdit: false,
      canDelete: true,
    },
    // Resolved cards must retain author editing and restore drafts through the real PATCH path.
    ...[false, true].map((restoreDraft) => ({
      viewerId: "owner@example.test",
      createdBy: "owner@example.test",
      level: LEVEL_EDIT,
      canEdit: true,
      canDelete: true,
      resolved: true,
      restoreDraft,
    })),
  ])("keeps file comment author controls gated: %j", async (row) => {
    const { viewerId, createdBy, level, canEdit, canDelete } = row;
    const resolved = "resolved" in row && row.resolved;
    const restoreDraft = "restoreDraft" in row && row.restoreDraft;
    vi.mocked(getCurrentUserId).mockReturnValue(viewerId);
    let saved = { ...comment, created_by: createdBy };
    serve((path, init) => {
      if (path.endsWith("/comments/comment") && init?.method === "PATCH") {
        saved = { ...saved, ...JSON.parse(init.body as string) };
        return json(saved);
      }
      return path.endsWith("/comments") ? json(page([saved])) : undefined;
    });
    const client = show(
      <ProjectFileViewer
        projectId="project"
        fileId="file"
        level={level}
        onClose={() => {}}
        onDeleted={() => {}}
      />,
    );
    await screen.findByText("Review this");
    if (canEdit) expect(screen.getByRole("button", { name: "Edit comment" })).toBeEnabled();
    else expect(screen.queryByRole("button", { name: "Edit comment" })).toBeNull();
    if (canDelete) expect(screen.getByRole("button", { name: "Delete comment" })).toBeEnabled();
    else expect(screen.queryByRole("button", { name: "Delete comment" })).toBeNull();
    if (level === LEVEL_READ) expect(screen.queryByLabelText("File comment")).toBeNull();
    if (!resolved) return;
    if (restoreDraft) {
      fireEvent.click(await screen.findByRole("button", { name: "Edit comment" }));
      fireEvent.change(screen.getByLabelText("Edit file comment"), {
        target: { value: "Restored resolved edit" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Hide comments" }));
      // Another viewer resolves the comment while this author's edit is stored.
      saved = { ...saved, status: "addressed" };
      await client.invalidateQueries({
        queryKey: [...factoryKeys.file("project", "file"), "comments"],
      });
      fireEvent.click(screen.getByRole("button", { name: "Show comments" }));
    } else {
      fireEvent.click(screen.getByRole("button", { name: "Resolve" }));
      await waitFor(() => expect(saved.status).toBe("addressed"));
    }
    fireEvent.click(screen.getByRole("button", { name: /^Resolved/ }));
    if (restoreDraft) {
      expect(screen.getByLabelText("Edit file comment")).toHaveValue("Restored resolved edit");
    } else {
      fireEvent.click(await screen.findByRole("button", { name: "Edit comment" }));
      fireEvent.change(screen.getByLabelText("Edit file comment"), {
        target: { value: "Edited resolved comment" },
      });
    }
    fireEvent.click(screen.getByRole("button", { name: "Save comment" }));
    const expectedBody = restoreDraft ? "Restored resolved edit" : "Edited resolved comment";
    await waitFor(() => expect(saved.body).toBe(expectedBody));
    await waitFor(() => expect(screen.queryByLabelText("Edit file comment")).toBeNull());
    expect(screen.getByText(expectedBody)).toBeInTheDocument();
  });

  it("moves metadata without re-downloading unchanged content or refetching comments", async () => {
    serve((path, init) =>
      path === `${base}/files/file` && init?.method === "PATCH"
        ? json({ ...file, folder: "design" })
        : undefined,
    );
    const client = show(
      <ProjectFileViewer
        projectId="project"
        fileId="file"
        level={LEVEL_EDIT}
        onClose={() => {}}
        onDeleted={() => {}}
      />,
    );
    await screen.findByText("<script>unsafe()</script>");
    fireEvent.change(await moveDestination(), { target: { value: "design" } });
    fireEvent.click(await fileAction("Move"));
    await waitFor(() =>
      expect(client.getQueryData<ProjectFile>(factoryKeys.file("project", "file"))?.folder).toBe(
        "design",
      ),
    );
    expect(
      vi.mocked(authenticatedFetch).mock.calls.filter(([path]) => path === file.url),
    ).toHaveLength(1);
    expect(
      vi
        .mocked(authenticatedFetch)
        .mock.calls.filter(([path]) => String(path).includes("/comments")),
    ).toHaveLength(1);
  });

  it.each([
    { start_index: 1, end_index: 7, anchor_content: "script" },
    { start_index: 0, end_index: 0, anchor_content: null },
    { start_index: 17, end_index: 25, anchor_content: null },
  ])("pages comments and preserves reply offsets/anchor: %j", async (anchor) => {
    const reply = { ...comment, ...anchor };
    serve((path, init, url) => {
      if (path.endsWith("/comments")) {
        if (init?.method === "POST") return json({ ...comment, body: "Reply" });
        return json(url?.searchParams.get("after") ? page([reply]) : page([], "comments next"));
      }
      return undefined;
    });
    show(
      <ProjectFileViewer
        projectId="project"
        fileId="file"
        level={LEVEL_MANAGE}
        onClose={() => {}}
        onDeleted={() => {}}
      />,
    );
    fireEvent.click(await screen.findByRole("button", { name: "Load more comments" }));
    fireEvent.click(await screen.findByRole("button", { name: "Reply" }));
    if (anchor.start_index === 0 && anchor.end_index === 0 && anchor.anchor_content === null)
      expect(screen.queryByText(/Comment on selected range/)).toBeNull();
    fireEvent.change(screen.getByLabelText("File comment"), { target: { value: "Reply" } });
    const stale = anchor.anchor_content === null && anchor.start_index !== 0;
    if (stale) {
      expect(screen.getByRole("button", { name: "Post comment" })).toBeDisabled();
      fireEvent.click(screen.getByRole("button", { name: "Clear selection" }));
    } else if (anchor.start_index === 0) expect(screen.queryByText(/Unanchored/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Post comment" }));
    await waitFor(() =>
      expect(
        vi.mocked(authenticatedFetch).mock.calls.some(([, init]) => init?.method === "POST"),
      ).toBe(true),
    );
    const [, init] = vi
      .mocked(authenticatedFetch)
      .mock.calls.find(([, request]) => request?.method === "POST")!;
    expect(JSON.parse(init!.body as string)).toEqual({
      body: "Reply",
      ...(stale ? { start_index: 0, end_index: 0, anchor_content: null } : anchor),
    });
  });
});

async function openProjectLinkDialog() {
  fireEvent.pointerDown(screen.getByRole("button", { name: "New" }), { button: 0 });
  fireEvent.click(await screen.findByRole("menuitem", { name: "Link…" }));
  await screen.findByRole("heading", { name: "Add a link" });
}

it("adds an optional-name link through New and uses ordinary row actions", async () => {
  let saved: ProjectFile | undefined;
  const writes: unknown[] = [];
  serve((path, init) => {
    if (path === `${base}/files/links` && init?.method === "POST") {
      const fields = JSON.parse(String(init.body));
      writes.push(fields);
      saved = { ...file, ...fields, id: "link", type: "link", filename: "link", bytes: 0 };
      return json(saved, 201);
    }
    if (path === `${base}/files`) return json(page(saved ? [saved] : []));
    if (path === `${base}/files/link/link` && init?.method === "PATCH") {
      saved = { ...saved!, ...JSON.parse(String(init.body)) };
      return json(saved);
    }
    if (path === `${base}/files/link`) {
      if (init?.method === "DELETE") {
        saved = undefined;
        return json({ deleted: true });
      }
      if (init?.method === "PATCH") saved = { ...saved!, ...JSON.parse(String(init.body)) };
      return json(saved);
    }
    return undefined;
  });
  const client = show(
    <ProjectFilesView projectId="project" projectName="Example" level={LEVEL_EDIT} canEdit />,
  );
  fireEvent.click(await screen.findByRole("button", { name: "Open folder design" }));
  await openProjectLinkDialog();
  await waitFor(() => expect(screen.getByLabelText("URL")).toHaveFocus());
  expect(screen.getByText("Saved in design.")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Add link" })).toBeDisabled();
  fireEvent.change(screen.getByLabelText("URL"), { target: { value: "javascript:alert(1)" } });
  expect(screen.getByRole("button", { name: "Add link" })).toBeDisabled();
  fireEvent.change(screen.getByLabelText("URL"), { target: { value: "https://example.com/doc" } });
  expect(screen.getByLabelText("Name")).toHaveValue("");
  fireEvent.click(screen.getByRole("button", { name: "Add link" }));
  const destination = await screen.findByRole("link", { name: "Open link: example.com" });
  expect(destination).toHaveAttribute("href", "https://example.com/doc");
  expect(destination).toHaveAttribute("rel", "noopener noreferrer");
  expect(writes).toEqual([
    {
      title: "example.com",
      link_url: "https://example.com/doc",
      description: "",
      folder: "design",
    },
  ]);

  fireEvent.pointerDown(screen.getByRole("button", { name: "Actions for example.com" }), {
    button: 0,
  });
  expect(screen.getAllByRole("menuitem").map((item) => item.textContent)).toEqual([
    "Rename…",
    "Move to…",
    "Delete…",
  ]);
  fireEvent.click(screen.getByRole("menuitem", { name: "Rename…" }));
  expect(await screen.findByRole("heading", { name: "Rename link" })).toBeInTheDocument();
  expect(screen.queryByLabelText("URL")).not.toBeInTheDocument();
  fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Planning doc" } });
  saved = { ...saved!, link_url: "https://example.com/current", description: "Changed remotely" };
  await client.invalidateQueries({ queryKey: factoryKeys.file("project", "link"), exact: true });
  await screen.findByText("Changed remotely");
  fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
  expect(await screen.findByRole("link", { name: "Open link: Planning doc" })).toHaveAttribute(
    "href",
    "https://example.com/current",
  );
  expect(saved?.description).toBe("Changed remotely");

  fireEvent.pointerDown(screen.getByRole("button", { name: "Actions for Planning doc" }), {
    button: 0,
  });
  fireEvent.click(screen.getByRole("menuitem", { name: "Move to…" }));
  fireEvent.change(await screen.findByLabelText("Move to folder"), { target: { value: "" } });
  fireEvent.click(await fileAction("Move"));
  await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
  expect(saved?.folder).toBe("");
  fireEvent.click(screen.getByRole("button", { name: "Example" }));
  fireEvent.pointerDown(await screen.findByRole("button", { name: "Actions for Planning doc" }), {
    button: 0,
  });
  fireEvent.click(screen.getByRole("menuitem", { name: "Delete…" }));
  fireEvent.click(await screen.findByRole("button", { name: "Delete permanently" }));
  await waitFor(() =>
    expect(screen.queryByRole("link", { name: "Open link: Planning doc" })).not.toBeInTheDocument(),
  );
  expect(saved).toBeUndefined();
});

it("retains refused and reopened link drafts across delayed saves", async () => {
  let refuse = true;
  let completeSave: ((response: Response) => void) | undefined;
  const writes: unknown[] = [];
  serve((path, init) => {
    if (path === `${base}/files/links` && init?.method === "POST") {
      writes.push(JSON.parse(String(init.body)));
      return refuse
        ? json({ error: { message: "Use an HTTP or HTTPS link", code: "invalid_input" } }, 400)
        : new Promise<Response>((resolve) => {
            completeSave = resolve;
          });
    }
    return undefined;
  });
  const client = show(
    <ProjectFilesView projectId="project" projectName="Example" level={LEVEL_EDIT} canEdit />,
  );
  await openProjectLinkDialog();
  fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Design doc" } });
  fireEvent.change(screen.getByLabelText("URL"), { target: { value: "https://example.com/doc" } });
  fireEvent.click(screen.getAllByRole("button", { name: "Add link" }).at(-1)!);
  await screen.findByText("Use an HTTP or HTTPS link");
  expect(screen.getByLabelText("Name")).toHaveValue("Design doc");
  refuse = false;
  fireEvent.click(screen.getAllByRole("button", { name: "Add link" }).at(-1)!);
  await waitFor(() => expect(screen.getByLabelText("Name")).toBeDisabled());
  expect(screen.getByLabelText("URL")).toBeDisabled();
  await waitFor(() => expect(completeSave).toBeDefined());
  fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
  await waitFor(() => expect(screen.queryByLabelText("URL")).not.toBeInTheDocument());
  await openProjectLinkDialog();
  fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Another draft" } });
  fireEvent.change(screen.getByLabelText("URL"), {
    target: { value: "https://example.com/another" },
  });
  completeSave!(json({ ...file, type: "link", link_url: "https://example.com/doc" }, 201));
  await waitFor(() => expect(client.isMutating()).toBe(0));
  expect(screen.getByLabelText("Name")).toHaveValue("Another draft");
  expect(screen.getByLabelText("URL")).toHaveValue("https://example.com/another");
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  expect(writes).toEqual(
    Array(2).fill({
      title: "Design doc",
      link_url: "https://example.com/doc",
      description: "",
      folder: "",
    }),
  );
});

it("keeps a newer row dialog open when an earlier rename finishes", async () => {
  const links = ["first", "second"].map((id) => ({
    ...file,
    id,
    title: id,
    type: "link",
    link_url: `https://example.com/${id}`,
  }));
  let finish: ((response: Response) => void) | undefined;
  serve((path, init) => {
    if (path === `${base}/files`) return json(page(links));
    if (path === `${base}/files/first/link` && init?.method === "PATCH")
      return new Promise<Response>((resolve) => {
        finish = resolve;
      });
    const link = links.find((entry) => path === `${base}/files/${entry.id}`);
    return link ? json(link) : undefined;
  });
  const client = show(
    <ProjectFilesView projectId="project" projectName="Example" level={LEVEL_EDIT} canEdit />,
  );
  fireEvent.pointerDown(await screen.findByRole("button", { name: "Actions for first" }), {
    button: 0,
  });
  fireEvent.click(screen.getByRole("menuitem", { name: "Rename…" }));
  fireEvent.change(await screen.findByLabelText("Name"), { target: { value: "First renamed" } });
  fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
  await waitFor(() => expect(finish).toBeDefined());
  fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
  fireEvent.pointerDown(await screen.findByRole("button", { name: "Actions for second" }), {
    button: 0,
  });
  fireEvent.click(screen.getByRole("menuitem", { name: "Rename…" }));
  fireEvent.change(await screen.findByLabelText("Name"), { target: { value: "Second draft" } });
  finish!(json({ ...links[0], title: "First renamed" }));
  await waitFor(() => expect(client.isMutating()).toBe(0));
  expect(screen.getByLabelText("Name")).toHaveValue("Second draft");
});

it("lets Rename correct an unsafe stored URL instead of silently disabling the form", async () => {
  const saved = { ...file, type: "link", link_url: "javascript:alert(1)" };
  const closed = vi.fn();
  let updated: unknown;
  serve((path, init) => {
    if (path === `${base}/files/file/link` && init?.method === "PATCH") {
      updated = JSON.parse(String(init.body));
      return json({ ...saved, ...(updated as object) });
    }
    return path === `${base}/files/file` ? json(saved) : undefined;
  });
  show(
    <ProjectFileViewer
      projectId="project"
      fileId="file"
      level={LEVEL_EDIT}
      initialAction="rename"
      onClose={closed}
      onDeleted={vi.fn()}
    />,
  );
  expect(await screen.findByLabelText("URL")).toHaveValue("javascript:alert(1)");
  expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();
  fireEvent.change(screen.getByLabelText("URL"), {
    target: { value: "https://example.com/corrected" },
  });
  fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
  await waitFor(() => expect(closed).toHaveBeenCalledOnce());
  expect(updated).toEqual({
    title: file.title,
    link_url: "https://example.com/corrected",
    description: "",
  });
});

// Saved links must also disappear when an origin list refuses the independently hosted viewer.
it.each([false, true])(
  "opens and edits saved links without content or comment requests (hosted: %s)",
  async (hosted) => {
    let current = {
      ...file,
      type: "link",
      bytes: 0,
      content_type: "application/x.omnigent-link",
      link_url: "https://example.com/doc",
      description: "Existing description",
    };
    let updated: unknown;
    let listRefused = false;
    let metadataFailure = false;
    let metadataRefusal = false;
    serve((path, init) => {
      if (path === `${base}/files/file/link` && init?.method === "PATCH") {
        updated = JSON.parse(String(init.body));
        current = { ...current, ...(updated as object) };
        return json(current);
      }
      if (path === `${base}/files`)
        return listRefused
          ? json({ error: { code: "forbidden", message: "Origin list refused" } }, 403)
          : json(page([current]));
      if (path === `${base}/files/file`)
        return metadataRefusal
          ? json({ error: { code: "forbidden", message: "Link read refused" } }, 403)
          : metadataFailure
            ? json({ error: { code: "temporary_failure", message: "Metadata unavailable" } }, 500)
            : json(current);
      return undefined;
    });
    const client = show(
      <>
        {hosted && <ProjectFileViewerHost projectId="project" level={LEVEL_EDIT} />}
        <ProjectFilesView projectId="project" projectName="Example" level={LEVEL_EDIT} canEdit />
      </>,
    );
    const link = await screen.findByRole("link", { name: "Open link: Design notes" });
    expect(link).toHaveAttribute("href", "https://example.com/doc");
    expect(link).toHaveAttribute("rel", "noopener noreferrer");
    fireEvent.click(screen.getByRole("button", { name: "Design notes" }));
    expect(await screen.findByRole("heading", { name: "Edit link" })).toBeInTheDocument();
    expect(await screen.findByText("Existing description")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Download" })).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Revised title" } });
    fireEvent.change(screen.getByLabelText("URL"), {
      target: { value: "https://example.com/revised" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    await waitFor(() =>
      expect(updated).toEqual({
        title: "Revised title",
        link_url: "https://example.com/revised",
        description: "Existing description",
      }),
    );
    expect(await screen.findByRole("button", { name: "Revised title" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Open link: Revised title" })).toHaveAttribute(
      "href",
      "https://example.com/revised",
    );
    expect(screen.queryByLabelText("Name")).not.toBeInTheDocument();
    if (hosted) {
      fireEvent.click(screen.getByRole("button", { name: "Revised title" }));
      await screen.findByLabelText("Name");
      const count = () => vi.mocked(authenticatedFetch).mock.calls.length;
      fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Keep this link edit" } });
      metadataFailure = true;
      await client.invalidateQueries({
        queryKey: factoryKeys.file("project", "file"),
        exact: true,
      });
      await screen.findByText(/Metadata unavailable/);
      expect(screen.getByLabelText("Name")).toHaveValue("Keep this link edit");
      const beforeFailedRetry = count();
      fireEvent.click(screen.getByRole("button", { name: "Retry file" }));
      await waitFor(() => expect(count()).toBe(beforeFailedRetry + 1));
      await waitFor(() => expect(screen.getByRole("button", { name: "Retry file" })).toBeEnabled());
      expect(screen.getByLabelText("Name")).toHaveValue("Keep this link edit");
      metadataFailure = false;
      fireEvent.click(screen.getByRole("button", { name: "Retry file" }));
      await waitFor(() => expect(screen.queryByRole("button", { name: "Retry file" })).toBeNull());
      expect(screen.getByLabelText("Name")).toHaveValue("Keep this link edit");
      metadataRefusal = true;
      await client.invalidateQueries({
        queryKey: factoryKeys.file("project", "file"),
        exact: true,
      });
      await waitFor(() => expect(screen.queryByLabelText("Name")).toBeNull());
      metadataRefusal = false;
      await act(async () => {
        await client.invalidateQueries({
          queryKey: factoryKeys.file("project", "file"),
          exact: true,
        });
      });
      await waitFor(() =>
        expect(client.getQueryState(factoryKeys.file("project", "file"))?.status).toBe("success"),
      );
      await waitFor(() => expect(screen.queryByText(/Link read refused/)).toBeNull());
      expect(screen.queryByLabelText("Name")).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: "Retry file" }));
      await screen.findByLabelText("Name");
      const beforeRefusal = count();
      listRefused = true;
      await client.invalidateQueries({ queryKey: factoryKeys.fileList("project"), exact: true });
      await waitFor(() => expect(screen.queryByLabelText("Name")).toBeNull());
      expect(screen.queryByDisplayValue("https://example.com/revised")).toBeNull();
      expect(screen.queryByRole("link", { name: /Open link/ })).toBeNull();
      expect(screen.queryByRole("button", { name: "Save changes" })).toBeNull();
      expect(count()).toBe(beforeRefusal + 1);
      const beforeRetry = count();
      fireEvent.click(screen.getByRole("button", { name: "Retry file" }));
      await screen.findByLabelText("Name");
      expect(count()).toBe(beforeRetry + 1);
      expect(client.getQueryState(factoryKeys.fileList("project"))?.error).toMatchObject({
        status: 403,
      });
    }
    expect(
      vi
        .mocked(authenticatedFetch)
        .mock.calls.some(([path]) => /\/(content|comments)$/.test(String(path))),
    ).toBe(false);
  },
);

it.each([
  ["edit", 401, true],
  ["edit", 403, true],
  ["edit", 404, true],
  ["edit", 403, false],
  ["move", 403, true],
] as const)(
  "refetches a denied link %s (%s, read denied: %s)",
  async (action, status, readDenied) => {
    const saved = {
      ...file,
      type: "link",
      link_url: "https://example.com/doc",
      description: "Protected design review description",
    };
    let denied = false;
    let reads = 0;
    serve((path, init) => {
      const writePath = action === "move" ? `${base}/files/file` : `${base}/files/file/link`;
      if (path === writePath && init?.method === "PATCH") {
        denied = true;
        return json({ error: { code: "forbidden", message: "Change refused" } }, status);
      }
      if (path === `${base}/files/file`) {
        reads++;
        return denied && readDenied
          ? json({ error: { code: "not_found", message: "File unavailable" } }, status)
          : json(saved);
      }
      return undefined;
    });
    const client = show(
      <ProjectFileViewer
        projectId="project"
        fileId="file"
        level={LEVEL_EDIT}
        onClose={vi.fn()}
        onDeleted={vi.fn()}
      />,
    );
    expect(await screen.findByRole("link", { name: /Open link:/ })).toBeInTheDocument();
    expect(await screen.findByText(saved.description)).toBeInTheDocument();
    if (action === "move") {
      fireEvent.pointerDown(screen.getByRole("button", { name: `Actions for ${file.title}` }), {
        button: 0,
      });
      fireEvent.click(await screen.findByRole("menuitem", { name: "Move to…" }));
      fireEvent.change(await screen.findByLabelText("Move to folder"), {
        target: { value: "design" },
      });
      fireEvent.click(await fileAction("Move"));
    } else {
      fireEvent.click(screen.getByRole("button", { name: "Edit link" }));
      fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Pending edit" } });
      fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    }
    await waitFor(() => {
      expect(reads).toBe(2);
      expect(client.isFetching()).toBe(0);
    });
    if (!readDenied) {
      expect(screen.getByLabelText("Name")).toHaveValue("Pending edit");
      expect(screen.getByRole("alert")).toHaveTextContent("Change refused");
      return;
    }
    expect(await screen.findByRole("heading", { name: "File" })).toBeInTheDocument();
    expect(screen.queryByText(saved.description)).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Name")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Move to folder")).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /Open link:/ })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Save changes" })).not.toBeInTheDocument();
    denied = false;
    fireEvent.click(screen.getByRole("button", { name: "Retry file" }));
    expect(await screen.findByRole("link", { name: /Open link:/ })).toBeInTheDocument();
    expect(screen.queryByLabelText("Name")).not.toBeInTheDocument();
  },
);

it.each(["https://example.com/doc", "javascript:alert(1)"])(
  "keeps link rows read-only and refuses unsafe opening: %s",
  async (destination) => {
    const saved = {
      ...file,
      type: "link",
      link_url: destination,
      description: "Existing description",
    };
    serve((path) =>
      path === `${base}/files`
        ? json(page([saved]))
        : path === `${base}/files/file`
          ? json(saved)
          : undefined,
    );
    show(
      <ProjectFilesView
        projectId="project"
        projectName="Example"
        level={LEVEL_READ}
        canEdit={false}
      />,
    );
    const name = await screen.findByRole("button", { name: /Design notes/ });
    expect(screen.queryByRole("button", { name: /^Actions for/ })).not.toBeInTheDocument();
    if (destination.startsWith("https:"))
      expect(screen.getByRole("link", { name: "Open link: Design notes" })).toHaveAttribute(
        "rel",
        "noopener noreferrer",
      );
    else expect(screen.queryByRole("link")).not.toBeInTheDocument();
    fireEvent.click(name);
    expect(await screen.findByText("Existing description")).toBeInTheDocument();
    if (!destination.startsWith("https:")) {
      expect(await screen.findByText("This link cannot be opened safely.")).toBeInTheDocument();
      expect(screen.queryByRole("link")).not.toBeInTheDocument();
    }
    expect(screen.queryByLabelText("Name")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Edit link" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Actions for/ })).not.toBeInTheDocument();
  },
);

it.each([405, 501])(
  "disables unsupported saved links across surfaces while keeping uploads available (%s)",
  async (status) => {
    serve((path, init) =>
      path === `${base}/files/links` && init?.method === "POST"
        ? json({ detail: "Method not available" }, status)
        : undefined,
    );
    show(
      <>
        <ProjectFilesView projectId="project" projectName="Example" level={LEVEL_EDIT} canEdit />
        <FactoryTicketAttachments
          projectId="project"
          ticketId="ticket"
          level={LEVEL_EDIT}
          canEdit
        />
      </>,
    );
    await openProjectLinkDialog();
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Document" } });
    fireEvent.change(screen.getByLabelText("URL"), {
      target: { value: "https://example.com/doc" },
    });
    fireEvent.click(screen.getAllByRole("button", { name: "Add link" }).at(-1)!);
    await screen.findAllByText("Saved links are not available on this server. Uploads still work.");
    await waitFor(() =>
      expect(
        screen
          .getAllByRole("button", { name: "Add link" })
          .every((button) => button.hasAttribute("disabled")),
      ).toBe(true),
    );
    expect(screen.getByLabelText("Name")).toHaveValue("Document");
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.getByRole("button", { name: "Upload" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Upload file" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Add link" })).toBeDisabled();
    fireEvent.pointerDown(screen.getByRole("button", { name: "New" }), { button: 0 });
    expect(await screen.findByRole("menuitem", { name: "Link…" })).toHaveAttribute(
      "aria-disabled",
      "true",
    );
    expect(screen.getByRole("menuitem", { name: "Folder…" })).not.toHaveAttribute("aria-disabled");
  },
);
