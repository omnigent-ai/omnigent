import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { authenticatedFetch } from "@/lib/identity";
import { factoryKeys, type ProjectFile } from "@/lib/factoryApi";
import { LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ } from "@/lib/permissionsApi";
import { ProjectFilesView, projectFolderPaths } from "./ProjectFilesView";
import { FactoryTicketAttachments } from "./FactoryTicketAttachments";
import { ProjectFileViewer } from "./ProjectFileViewer";

vi.mock("@/lib/identity", () => ({
  authenticatedFetch: vi.fn(),
  getCurrentUserId: () => "owner@example.test",
  subscribeIdentity: () => () => {},
}));
vi.mock("@/shell/PdfViewer", () => ({
  PdfDocumentViewer: ({
    data,
    canComment,
    comments,
  }: {
    data: { content_type: string };
    canComment: boolean;
    comments: { anchor_content: string | null }[];
  }) => (
    <p>
      PDF {data.content_type} {String(canComment)}{" "}
      {JSON.stringify(comments.map((comment) => comment.anchor_content))}
    </p>
  ),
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

function serve(override?: (path: string, init?: RequestInit, url?: URL) => Response | undefined) {
  vi.mocked(authenticatedFetch).mockImplementation(async (path, init) => {
    const url = new URL(String(path), "https://example.test");
    const response = override?.(url.pathname, init, url);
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

function show(ui: React.ReactNode) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter>{ui}</MemoryRouter>
    </QueryClientProvider>,
  );
  return client;
}

beforeEach(() => serve());
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("Factory files", () => {
  it("includes inferred parents without duplicating registered folders", () => {
    expect(projectFolderPaths(["design/research", "design", "design/research", ""])).toEqual([
      "design",
      "design/research",
    ]);
  });

  it("lets Viewers browse files and inferred folders without write controls", async () => {
    show(
      <ProjectFilesView
        projectId="project"
        projectName="Example"
        level={LEVEL_READ}
        canEdit={false}
      />,
    );
    expect(await screen.findByRole("button", { name: /Design notes/ })).toBeInTheDocument();
    fireEvent.click(await screen.findByRole("button", { name: /📁 design/ }));
    expect(await screen.findByRole("button", { name: /📁 research/ })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Upload file" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Create folder" })).toBeNull();
    expect(
      vi
        .mocked(authenticatedFetch)
        .mock.calls.every(([, init]) => !init?.method || init.method === "GET"),
    ).toBe(true);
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
    expect(await screen.findByRole("button", { name: /📁 empty/ })).toBeInTheDocument();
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
    expect(screen.queryByRole("button", { name: "Upload file" })).toBeNull();
  });

  it("shows a deleted historical attachment as unavailable", async () => {
    serve((path) =>
      path === `${base}/files/file`
        ? json({ error: { code: "not_found", message: "File not found" } }, 404)
        : undefined,
    );
    show(<FactoryTicketAttachments projectId="project" ticketId="ticket" canEdit={false} />);
    fireEvent.click(await screen.findByRole("button", { name: /Design notes/ }));
    expect(await screen.findByRole("alert")).toHaveTextContent("File not found");
    expect(screen.queryByRole("button", { name: "Download" })).toBeNull();
  });

  it("keeps deleted output history visible when the attachment envelope has no live file", async () => {
    serve((path) =>
      path.endsWith("/attachments")
        ? json(
            page([
              {
                event_id: "deleted",
                position: 3,
                output: { file_id: "gone", title: "Earlier report", filename: "report.txt" },
                file: null,
              },
            ]),
          )
        : undefined,
    );
    show(<FactoryTicketAttachments projectId="project" ticketId="ticket" canEdit={false} />);
    expect(
      await screen.findByText("Earlier report — File no longer available"),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Earlier report/ })).toBeNull();
  });

  it.each(["text/html", "image/svg+xml", "application/octet-stream"])(
    "offers download only for %s",
    async (content_type) => {
      serve((path) =>
        path === `${base}/files/file` ? json({ ...file, content_type }) : undefined,
      );
      show(
        <ProjectFileViewer
          projectId="project"
          fileId="file"
          level={LEVEL_READ}
          onClose={() => {}}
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
    },
  );

  it("renders text as inert text using the returned authorized URL", async () => {
    show(
      <ProjectFileViewer projectId="project" fileId="file" level={LEVEL_READ} onClose={() => {}} />,
    );
    expect(await screen.findByText("<script>unsafe()</script>")).toBeInTheDocument();
    expect(document.querySelector("script")).toBeNull();
    expect(vi.mocked(authenticatedFetch).mock.calls.some(([path]) => path === file.url)).toBe(true);
    expect(screen.queryByRole("button", { name: "Move" })).toBeNull();
    expect(screen.queryByLabelText("File comment")).toBeNull();
  });

  it("uses the stored PDF MIME without a filename extension and tolerates scanned geometry", async () => {
    serve((path) => {
      if (path === `${base}/files/file`) return json({ ...file, content_type: "application/pdf" });
      if (path.endsWith("/comments")) return json(page([comment]));
      if (path.endsWith("/content")) return new Response(new Uint8Array([37, 80, 68, 70]));
      return undefined;
    });
    show(
      <ProjectFileViewer projectId="project" fileId="file" level={LEVEL_READ} onClose={() => {}} />,
    );
    expect(await screen.findByText(/PDF application\/pdf false \[\]/)).toBeInTheDocument();
    expect(screen.getByText("Review this")).toBeInTheDocument();
    expect(screen.queryByText(/__pdf__/)).toBeNull();
  });

  it("keeps newly posted comments visible beyond loaded pages through edit, resolve and deletion", async () => {
    let saved = { ...comment, id: "new-comment", body: "Fresh comment" };
    serve((path, init) => {
      if (path.endsWith("/comments"))
        return json(init?.method === "POST" ? saved : page([], "later"));
      if (path.endsWith("/comments/new-comment")) {
        if (init?.method === "PATCH") saved = { ...saved, ...JSON.parse(init.body as string) };
        return json(saved);
      }
      return undefined;
    });
    const client = show(
      <ProjectFileViewer projectId="project" fileId="file" level={LEVEL_EDIT} onClose={() => {}} />,
    );
    fireEvent.change(await screen.findByLabelText("File comment"), {
      target: { value: "Fresh comment" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Post comment" }));
    expect(await screen.findByText("Fresh comment")).toBeInTheDocument();
    await client.invalidateQueries({
      queryKey: [...factoryKeys.file("project", "file"), "comments"],
    });
    expect(screen.getByText("Fresh comment")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Edit comment" }));
    fireEvent.change(screen.getByLabelText("Edit file comment"), {
      target: { value: "Edited comment" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save comment" }));
    await waitFor(() => expect(screen.queryByLabelText("Edit file comment")).toBeNull());
    expect(screen.getByText("Edited comment")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Resolve" }));
    expect(await screen.findByRole("button", { name: "Reopen" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Delete comment" }));
    await waitFor(() => expect(screen.queryByText("Edited comment")).toBeNull());
    await client.invalidateQueries({
      queryKey: [...factoryKeys.file("project", "file"), "comments"],
    });
    expect(screen.queryByText("Edited comment")).toBeNull();
  });

  it("moves metadata without re-downloading unchanged content or refetching comments", async () => {
    serve((path, init) =>
      path === `${base}/files/file` && init?.method === "PATCH"
        ? json({ ...file, folder: "design" })
        : undefined,
    );
    const client = show(
      <ProjectFileViewer projectId="project" fileId="file" level={LEVEL_EDIT} onClose={() => {}} />,
    );
    await screen.findByText("<script>unsafe()</script>");
    fireEvent.change(screen.getByLabelText("Move to folder"), { target: { value: "design" } });
    fireEvent.click(screen.getByRole("button", { name: "Move" }));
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

  it("pages comments through an empty page and replies with the stored offsets", async () => {
    serve((path, init, url) => {
      if (path.endsWith("/comments")) {
        if (init?.method === "POST") return json({ ...comment, body: "Reply" });
        return json(url?.searchParams.get("after") ? page([comment]) : page([], "comments next"));
      }
      return undefined;
    });
    show(
      <ProjectFileViewer
        projectId="project"
        fileId="file"
        level={LEVEL_MANAGE}
        onClose={() => {}}
      />,
    );
    fireEvent.click(await screen.findByRole("button", { name: "Load more comments" }));
    fireEvent.click(await screen.findByRole("button", { name: "Reply" }));
    fireEvent.change(screen.getByLabelText("File comment"), { target: { value: "Reply" } });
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
      start_index: 17,
      end_index: 25,
      anchor_content: "__pdf__[redacted]",
    });
  });
});
