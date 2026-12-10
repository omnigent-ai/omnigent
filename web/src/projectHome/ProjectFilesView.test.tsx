// Guards project viewer permissions, lossless rendering, live edits and HTTP lifecycle contracts.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { useState } from "react";
import { BrowserRouter, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import { factoryKeys } from "@/lib/factoryApi";
import { ProjectFilesView } from "./ProjectFilesView";
import { ProjectFileViewerHost } from "./ProjectFileViewer";
import { FactoryTicketAttachments } from "./FactoryTicketAttachments";
import { FileViewerContext } from "@/shell/FileViewerContext";
import { SidebarDataProvider } from "@/hooks/useSidebarData";
import { writeOpenLinksInApp } from "@/lib/linkOpenPreferences";
import { captureDownloads } from "@/test/downloadTestHelpers";
import {
  holdRequest,
  view,
  OWNER,
  key,
  comment,
  page,
  json,
  serve,
  mount,
  mode,
  editor,
  edit,
  select,
  manage,
  writes,
} from "./projectFileViewerTestUtils";

const button = (name: string | RegExp) => screen.getByRole("button", { name });
const click = (name: string | RegExp) => fireEvent.click(button(name));
const fill = (label: string, value: string) =>
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
function URLState() {
  return <output data-testid="url">{useLocation().search}</output>;
}

const paths: string[] = [];
const navigation = {
  openFile: (p: string) => paths.push(p),
  openGithubTab: () => {},
  isChangedPath: () => false,
  conversationId: "session",
  workspaceRoot: null,
  workspaceHome: null,
};

describe("Factory files", () => {
  it.each(["files", "folders", "attachments", "text", "video", "move", "delete"])(
    "enforces the hosted permission boundary: %s",
    async (source) => {
      const state = await serve();
      const origin = ["files", "folders", "attachments"].includes(source);
      const management = source === "move" || source === "delete";
      if (!management)
        Object.assign(state.file, {
          filename: "notes.txt",
          content_type: source === "video" ? "video/mp4" : "text/plain",
        });
      let downgrade!: () => void;
      function Surface() {
        const [level, setLevel] = useState(origin ? 1 : 2);
        downgrade = () => setLevel(1);
        const scope = { projectId: "project", level, canEdit: false };
        return (
          <>
            <ProjectFileViewerHost projectId="project" level={level} />
            {origin &&
              (source === "attachments" ? (
                <FactoryTicketAttachments {...scope} ticketId="ticket" />
              ) : (
                <ProjectFilesView {...scope} projectName="Example" />
              ))}
          </>
        );
      }
      const client = mount(<Surface />, undefined, origin ? ["/"] : ["/?artifact=file"]);
      if (origin) fireEvent.click(await screen.findByRole("button", { name: /Design notes/ }));
      await screen.findByRole("heading", { name: "Design notes" });
      if (source === "video")
        await waitFor(() => expect(document.querySelector("video")).not.toBeNull());
      else await screen.findByText(state.content as string);
      if (management) {
        await manage();
        fill("Move to folder", "archive");
        if (source === "delete") click("Delete file…");
        const oldControl = button(source === "move" ? "Move" : "Delete permanently");
        expect(oldControl).toBeEnabled();
        act(downgrade);
        expect(screen.queryByLabelText("Move to folder")).toBeNull();
        expect(screen.queryByRole("button", { name: "Delete permanently" })).toBeNull();
        fireEvent.click(oldControl);
        expect(screen.getByText(state.content as string)).toBeVisible();
      } else {
        if (origin) state.originStatus = 403;
        else state.metadataStatus = 403;
        const refusalKey =
          source === "attachments"
            ? factoryKeys.ticketAttachments("project", "ticket")
            : source === "folders"
              ? factoryKeys.folders("project")
              : source === "files"
                ? factoryKeys.fileList("project")
                : key;
        await client.invalidateQueries({ queryKey: refusalKey, exact: true });
        await screen.findByRole("heading", { name: "File" });
        expect(screen.queryByText(state.content as string)).toBeNull();
      }
      expect(document.querySelector("video")).toBeNull();
      expect(screen.queryByRole("menuitem", { name: "Manage file…" })).toBeNull();
      expect(writes(state)).toEqual([]);
    },
  );

  it("treats missing preview bytes and missing downloads separately from readable metadata", async () => {
    const state = await serve();
    state.file.content_type = "text/plain";
    state.file.filename = "notes.txt";
    state.contentStatus = 404;
    mount();
    await screen.findByRole("alert");
    expect(screen.getByRole("heading", { name: "Design notes" })).toBeVisible();
    expect(await manage()).toBeVisible();
    expect(screen.getByLabelText("File comment")).toBeVisible();
    click("Download");
    await waitFor(() =>
      expect(state.requests.filter((r) => r.url.pathname.endsWith("/content"))).toHaveLength(2),
    );
    expect(screen.getByRole("heading", { name: "Design notes" })).toBeVisible();
    expect(writes(state)).toEqual([]);
  });

  it.each([
    ["text/plain", 2],
    ["application/pdf", 8],
    ["image/png", 10],
    ["video/mp4", 50],
  ] as const)("keeps the %s preview byte budget at %s MiB", async (mime, limit) => {
    const state = await serve();
    Object.assign(state.file, { content_type: mime, bytes: limit * 1024 * 1024 });
    mount();
    await waitFor(() =>
      expect(state.requests.some((r) => r.url.pathname.endsWith("/content"))).toBe(true),
    );
    cleanup();
    state.file.bytes += 1;
    state.requests.length = 0;
    mount();
    expect(
      await screen.findByText("File is too large to preview. Download to open it."),
    ).toBeVisible();
    expect(state.requests.some((r) => r.url.pathname.endsWith("/content"))).toBe(false);
  });

  it.each(["text/html", "image/svg+xml", "application/octet-stream"])(
    "keeps unsupported uploaded bytes inert: %s",
    async (mime) => {
      const state = await serve();
      state.file.content_type = mime;
      state.content = "<script>unsafe()</script>";
      mount();
      expect(
        await screen.findByText("Preview unavailable for this file type. Download to open it."),
      ).toBeVisible();
      expect(document.querySelector("script,iframe[srcdoc],svg script")).toBeNull();
      expect(state.requests.some((r) => r.url.pathname.endsWith("/content"))).toBe(false);
      const downloads = captureDownloads();
      click("Download");
      await waitFor(() => expect(downloads.map(([, name]) => name)).toEqual([state.file.filename]));
      expect(state.requests.filter((r) => r.url.pathname.endsWith("/content"))).toHaveLength(1);
    },
  );

  it.each(["notes.txt", "notes.csv", "notes.tsv"])(
    "refuses lossy edit decoding: %s",
    async (filename) => {
      const state = await serve();
      state.file.filename = filename;
      state.file.content_type = filename.endsWith("csv")
        ? "text/csv"
        : filename.endsWith("tsv")
          ? "text/tab-separated-values"
          : "text/plain";
      state.content = new Uint8Array([99, 97, 102, 233]);
      mount();
      expect(await screen.findByText("Preview not available for binary files.")).toBeVisible();
      fireEvent.pointerDown(screen.getByRole("button", { name: /View mode:/ }), { button: 0 });
      expect(await screen.findByRole("menuitem", { name: "Source" })).toBeVisible();
      expect(screen.queryByRole("menuitem", { name: "Edit" })).toBeNull();
      expect(writes(state)).toEqual([]);
    },
  );

  it.each([false, true])(
    "preserves UTF-8 text and BOM without executing a misleading HTML filename: %s",
    async (bom) => {
      const state = await serve();
      state.file.filename = bom ? "notes.txt" : "page.html";
      state.file.content_type = "text/plain";
      state.content = (bom ? "\ufeff" : "") + "<strong>Literal project text</strong>";
      const client = mount(view(1));
      expect(await screen.findByText(/Literal project text/)).toBeVisible();
      expect(document.querySelector("iframe[srcdoc],script")).toBeNull();
      expect(client.getQueryData<{ content: string }>([...key, "content", "viewer"])?.content).toBe(
        state.content,
      );
    },
  );

  it.each([
    ["![Remote](https://images.example.test/a.png)", "notes.md", "text/markdown"],
    ['<img src="https://images.example.test/a.png">', "notes.md", "text/markdown"],
    ["![Relative](diagrams/a.png)", "notes.md", "text/markdown"],
    ["![Remote](https://images.example.test/a.png)", "NOTES.MD", "text/plain"],
    ["![Relative](diagrams/a.png)", "notes.markdown", "text/plain"],
    ["![Project](/v1/projects/project/files/other/content)", "notes.md", "text/markdown"],
  ])("isolates Markdown images and read-only Source: %s", async (image, filename, mime) => {
    const state = await serve();
    Object.assign(state.file, { filename, content_type: mime });
    state.content = `# Shared notes\n\n${image}`;
    mount(view(1));
    await screen.findByText("Shared notes", { selector: "h1" }, { timeout: 2500 });
    expect(document.querySelector("img[src],iframe[srcdoc]")).toBeNull();
    expect(state.requests.some((r) => r.url.hostname === "images.example.test")).toBe(false);
  });

  it("keeps a typed comment anchored to its original text when another highlight is clicked", async () => {
    const state = await serve();
    state.comments = [{ ...comment }];
    mount();
    await select(0, 7);
    fill("File comment", "Keep original");
    fireEvent.click(
      screen.getByRole("dialog").querySelector('.tiptap [data-comment-id="comment"]')!,
    );
    click("Post comment");
    await waitFor(() => expect(state.posted).toHaveLength(1));
    expect(state.posted[0]).toMatchObject({
      body: "Keep original",
      start_index: 0,
      end_index: 7,
      anchor_content: "Release",
    });
  });

  it.each([
    [OWNER, 2, true, true],
    [null, 2, true, true],
    ["other@example.test", 2, false, false],
    ["other@example.test", 3, false, true],
    [OWNER, 1, false, false],
  ] as const)(
    "gates author controls: author=%s level=%s",
    async (author, level, canEdit, canDelete) => {
      const state = await serve();
      state.comments = [{ ...comment, created_by: author as string }];
      mount(view(level));
      await screen.findByText("Review this");
      expect(!!screen.queryByRole("button", { name: "Edit comment" })).toBe(canEdit);
      expect(!!screen.queryByRole("button", { name: "Delete comment" })).toBe(canDelete);
      expect(!!screen.queryByLabelText("File comment")).toBe(level >= 2);
    },
  );

  it("keeps created comments beyond loaded pages visible through edit, resolution and deletion", async () => {
    const state = await serve();
    state.onRequest = (r) =>
      r.method === "GET" && r.url.pathname.endsWith("/comments")
        ? json(page([], "later"))
        : undefined;
    mount();
    await screen.findByLabelText("File comment");
    fill("File comment", "Fresh comment");
    click("Post comment");
    await screen.findByText("Fresh comment", { selector: "p" });
    expect(state.posted[0]).toMatchObject({ start_index: 0, end_index: 0, anchor_content: null });
    click("Edit comment");
    fill("Edit file comment", "Edited comment");
    click("Save comment");
    await screen.findByText("Edited comment", { selector: "p" });
    click("Resolve");
    fireEvent.click(await screen.findByRole("button", { name: /^Resolved/ }));
    click("Edit comment");
    fill("Edit file comment", "Resolved edit");
    click("Save comment");
    await screen.findByText("Resolved edit", { selector: "p" });
    click("Delete comment");
    await waitFor(() => expect(state.comments).toEqual([]));
    await waitFor(() => expect(screen.queryByText("Resolved edit")).toBeNull());
  });

  it("holds pending deletion through Escape and removes the hosted artifact URL only after closing", async () => {
    const state = await serve();
    const finish = holdRequest(state, "DELETE");
    mount(
      <>
        <URLState />
        <ProjectFileViewerHost projectId="project" level={2} />
      </>,
      undefined,
      ["/?artifact=file&comment=comment"],
    );
    await manage();
    click("Delete file…");
    let confirm = await screen.findByRole("button", { name: "Delete permanently" });
    fireEvent.click(
      within(confirm.closest<HTMLElement>('[role="dialog"]')!).getByRole("button", {
        name: "Cancel",
      }),
    );
    expect(writes(state)).toEqual([]);
    click("Delete file…");
    confirm = await screen.findByRole("button", { name: "Delete permanently" });
    fireEvent.click(confirm);
    fireEvent.keyDown(document, { key: "Escape" });
    expect(confirm).toBeDisabled();
    await act(async () => {
      finish();
    });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await waitFor(() =>
      expect(screen.getByTestId("url")).not.toHaveTextContent(/artifact=|comment=/),
    );
  });

  it.each([
    ["https://example.com/doc", 1],
    ["javascript:alert(1)", 1],
    ["javascript:alert(1)", 2],
  ] as const)(
    "gates and safely corrects saved links: %s / level %s",
    async (destination, level) => {
      const state = await serve();
      Object.assign(state.file, {
        type: "link",
        link_url: destination,
        description: "Keep description",
        content_type: "application/x.omnigent-link",
      });
      state.onRequest = (r) => {
        if (r.method !== "PATCH") return undefined;
        Object.assign(state.file, JSON.parse(String(r.body)));
        return json(state.file);
      };
      mount(
        <ProjectFilesView
          projectId="project"
          projectName="Example"
          level={level}
          canEdit={level === 2}
        />,
      );
      if (level === 1) {
        fireEvent.click(await screen.findByRole("button", { name: /Design notes/ }));
        await screen.findByText("Keep description");
        expect(screen.queryByRole("button", { name: "Edit link" })).toBeNull();
        expect(screen.queryByRole("button", { name: /Actions for/ })).toBeNull();
        expect(!!screen.queryByRole("link", { name: /Open link/ })).toBe(
          destination.startsWith("https:"),
        );
        expect(state.requests.some((r) => /\/(content|comments)$/.test(r.url.pathname))).toBe(
          false,
        );
      } else {
        fireEvent.pointerDown(
          await screen.findByRole("button", { name: "Actions for Design notes" }),
          { button: 0 },
        );
        fireEvent.click(await screen.findByRole("menuitem", { name: "Rename…" }));
        await screen.findByLabelText("Name");
        fill("Name", "Revised title");
        fill("URL", "https://example.com/revised");
        click("Save changes");
        await screen.findByRole("button", { name: "Revised title" });
        expect(state.file.description).toBe("Keep description");
      }
    },
  );

  it.each([401, 403, 404, "readable", "move"])(
    "refetches a refused link write and conceals only refused reads: %s",
    async (refusal) => {
      const status = typeof refusal === "number" ? refusal : 403;
      const state = await serve();
      Object.assign(state.file, {
        type: "link",
        link_url: "https://example.com/doc",
        description: "Protected description",
        content_type: "application/x.omnigent-link",
      });
      state.onRequest = (r) => {
        if (r.method === "PATCH") {
          state.metadataStatus = refusal === "readable" ? 200 : status;
          return json({ error: { message: "Change refused", code: "forbidden" } }, status);
        }
        return undefined;
      };
      mount();
      if (refusal === "move") {
        fireEvent.pointerDown(
          await screen.findByRole("button", { name: "Actions for Design notes" }),
          { button: 0 },
        );
        fireEvent.click(await screen.findByRole("menuitem", { name: "Move to…" }));
        fill("Move to folder", "archive");
        click("Move");
      } else {
        fireEvent.click(await screen.findByRole("button", { name: "Edit link" }));
        fill("Name", "Pending edit");
        click("Save changes");
      }
      if (refusal === "readable") {
        await screen.findByRole("alert");
        expect(screen.getByLabelText("Name")).toHaveValue("Pending edit");
        return;
      }
      expect(await screen.findByRole("heading", { name: "File" })).toBeVisible();
      expect(screen.queryByText("Protected description")).toBeNull();
      expect(screen.queryByLabelText("Name")).toBeNull();
      state.metadataStatus = 200;
      click("Retry file");
      await screen.findByRole("link", { name: /Open link/ });
      expect(screen.queryByLabelText("Name")).toBeNull();
    },
  );

  // Each input is a distinct refusal or navigation boundary that previously lost an editor buffer.
  it.each([
    "push",
    "back",
    "content-read",
    "metadata-read",
    "retry",
    "conflict",
    "plain-type",
    "binary-type",
    "rename",
    "settings",
  ])("keeps the same dirty editor through %s", async (surface) => {
    const state = await serve();
    state.writeStatus = 403;
    window.history.replaceState({ idx: 0 }, "", "/earlier");
    window.history.pushState({ idx: 1 }, "", "/project?artifact=file");
    let navigate!: ReturnType<typeof useNavigate>;
    let authorize!: (value: boolean) => void;
    function Surface() {
      navigate = useNavigate();
      const [allowed, setAllowed] = useState(true);
      authorize = setAllowed;
      if (surface !== "settings") return view();
      return (
        <ProjectFileViewerHost projectId={allowed ? "project" : null} level={allowed ? 2 : null} />
      );
    }
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <BrowserRouter>
          <SidebarDataProvider identityReady={false}>
            <Routes>
              <Route path="/project" element={<Surface />} />
              <Route path="/elsewhere" element={<p>Other route</p>} />
              <Route path="/earlier" element={<p>earlier</p>} />
            </Routes>
          </SidebarDataProvider>
        </BrowserRouter>
      </QueryClientProvider>,
    );
    const current = await edit();
    await screen.findByText("Retry", { exact: true });
    const buffer = current.getHTML();
    const before = writes(state).length;
    if (surface === "push") {
      const opened: string[] = [];
      vi.spyOn(window, "open").mockImplementation((url) => {
        opened.push(String(url));
        return null;
      });
      click("Open in new tab");
      expect(opened).toHaveLength(1);
      expect(screen.queryByRole("heading", { name: "Unsaved changes" })).toBeNull();
      expect(writes(state)).toHaveLength(before);
    } else if (surface === "settings") {
      act(() => authorize(false));
      await waitFor(() => expect(current.isEditable).toBe(false));
      expect(screen.getByText(/Retain my edit/)).not.toBeVisible();
      expect(current.isDestroyed).toBe(false);
      act(() => authorize(true));
      await waitFor(() => expect(current.isEditable).toBe(true));
      expect(editor()).toBe(current);
      expect(current.getHTML()).toBe(buffer);
    } else if (["plain-type", "binary-type", "rename"].includes(surface)) {
      Object.assign(state.file, {
        filename: surface === "binary-type" ? "renamed.pdf" : "renamed.txt",
        content_type:
          surface === "binary-type"
            ? "application/pdf"
            : surface === "rename"
              ? "text/markdown"
              : "text/plain",
      });
      await client.invalidateQueries({ queryKey: key, exact: true });
      await screen.findByText(/This file was renamed or changed type/);
      expect(current.getHTML()).toBe(buffer);
      expect(current.isDestroyed).toBe(false);
      state.writeStatus = 200;
      fireEvent.click(screen.getByText("Retry", { exact: true }));
      if (surface === "binary-type") {
        await screen.findByText("Retry", { exact: true });
        expect(writes(state)).toHaveLength(before);
        expect(current.getHTML()).toBe(buffer);
      } else await waitFor(() => expect(state.savedName).toBe("renamed.txt"));
      return;
    } else if (surface !== "back") {
      if (surface === "content-read") state.commentStatus = 403;
      else state.metadataStatus = 403;
      await client.invalidateQueries({
        queryKey: surface === "content-read" ? [...key, "comments"] : key,
      });
      await waitFor(() => expect(current.isEditable).toBe(false));
      expect(current.getHTML()).toBe(buffer);
      expect(current.isDestroyed).toBe(false);
      expect(screen.getByText(/Retain my edit/)).not.toBeVisible();
      if (["retry", "conflict"].includes(surface)) {
        const reads = state.requests.length;
        click("Retry file");
        await waitFor(() =>
          expect(screen.getByRole("button", { name: "Retry file" })).toBeEnabled(),
        );
        expect(state.requests.slice(reads).filter((r) => r.method === "GET")).toHaveLength(3);
        expect(writes(state)).toHaveLength(before);
      }
      state.metadataStatus = 200;
      state.commentStatus = 200;
      if (surface === "conflict") state.content = "Other writer's replacement";
      click("Retry file");
      await waitFor(() => expect(current.isEditable).toBe(true));
      if (surface === "conflict") {
        fireEvent.click(await screen.findByRole("button", { name: "Keep mine" }));
        await screen.findByText("Retry", { exact: true });
      }
    }
    const leave = () =>
      surface === "back" ? window.history.back() : act(() => navigate("/elsewhere"));
    leave();
    const keep = await screen.findByRole("button", { name: "Keep editing" });
    fireEvent.click(keep);
    expect(current.getHTML()).toBe(buffer);
    expect(current.isDestroyed).toBe(false);
    await waitFor(() =>
      expect(screen.queryByRole("heading", { name: "Unsaved changes" })).toBeNull(),
    );
    leave();
    fireEvent.click(await screen.findByRole("button", { name: "Discard changes" }));
    await screen.findByText(/Other route|earlier/);
  });

  // Read failures must remain distinct from an empty list, including after a loaded page.
  it("retries failed comment reads without losing loaded pages", async () => {
    const state = await serve();
    let phase = "initial";
    state.onRequest = (r) => {
      if (r.method !== "GET" || !r.url.pathname.endsWith("/comments")) return undefined;
      if (
        phase === "initial" ||
        phase === "reload" ||
        (phase === "page" && r.url.searchParams.has("after"))
      )
        return json({ error: { code: "unavailable", message: "Comments offline" } }, 500);
      return json(
        r.url.searchParams.has("after")
          ? page([{ ...comment, id: "second", body: "Second page" }])
          : page(
              state.comments.length ? state.comments : [comment],
              phase === "posted" ? null : "next",
            ),
      );
    };
    mount();
    expect(await screen.findByRole("alert")).toHaveTextContent("Comments offline");
    expect(screen.queryByText("No open comments.")).toBeNull();
    phase = "page";
    click("Retry comments");
    await screen.findByText("Review this");
    click("Load more comments");
    expect(await screen.findByRole("alert")).toHaveTextContent("Comments offline");
    expect(screen.getByText("Review this")).toBeVisible();
    phase = "done";
    click("Retry comments");
    await screen.findByText("Second page");
    expect(screen.getByText("Review this")).toBeVisible();
    phase = "reload";
    fill("File comment", "Saved before reload failed");
    click("Post comment");
    expect(await screen.findByRole("alert")).toHaveTextContent("Comments offline");
    expect(screen.getByText("Saved before reload failed")).toBeVisible();
    phase = "posted";
    click("Retry comments");
    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
    expect(screen.queryByText("Second page")).toBeNull();
    expect(screen.getByText("Saved before reload failed")).toBeVisible();
  });

  // All comment writes share their failure presentation; a refusal must keep editable text.
  it.each(["add", "edit", "resolve", "reopen", "delete"])(
    "shows refused comment writes and keeps their drafts: %s",
    async (action) => {
      const state = await serve();
      state.comments =
        action === "add"
          ? []
          : [{ ...comment, status: action === "reopen" ? "addressed" : "draft" }];
      state.writeStatus = action === "add" ? 403 : 500;
      if (action === "add" || action === "edit") {
        const NativePromise = globalThis.Promise;
        vi.stubGlobal("Promise", class<T> extends NativePromise<T> {});
      }
      mount();
      await screen.findByLabelText("File comment");
      if (action === "reopen") fireEvent.click(button(/^Resolved/));
      if (action === "add") {
        fill("File comment", "Keep new draft");
        click("Post comment");
      } else if (action === "edit") {
        click("Edit comment");
        fill("Edit file comment", "Keep edited draft");
        click("Save comment");
      } else
        click(action === "resolve" ? "Resolve" : action === "reopen" ? "Reopen" : "Delete comment");
      expect(await screen.findByRole("alert")).toHaveTextContent("Request refused");
      if (action === "add")
        expect(screen.getByLabelText("File comment")).toHaveValue("Keep new draft");
      else if (action === "edit")
        expect(screen.getByLabelText("Edit file comment")).toHaveValue("Keep edited draft");
      else expect(screen.getByText("Review this")).toBeVisible();
    },
  );

  // A selection change does not make the submitted body a new draft; a real edit does.
  it.each([false, true])(
    "clears only the submitted body when selection changes during a post: newer=%s",
    async (newer) => {
      const state = await serve();
      const client = mount();
      const finish = holdRequest(state, "POST", "/comments");
      await select(0, 7);
      fill("File comment", "Submitted body");
      click("Post comment");
      await select(18, 24);
      if (newer) fill("File comment", "Newer body");
      await act(async () => finish());
      await waitFor(() => expect(client.isMutating()).toBe(0));
      expect(screen.getByLabelText("File comment")).toHaveValue(newer ? "Newer body" : "");
    },
  );

  // The replacement endpoint must accept deleting every character without creating another file.
  it("saves an empty document as a replacement", async () => {
    const state = await serve();
    mount();
    const current = await edit();
    act(() => void current.commands.clearContent());
    await waitFor(() => expect(state.content).toBe(""));
    const form = writes(state).at(-1)!.body as FormData;
    expect(form.get("replace_id")).toBe("file");
    expect((form.get("file") as File).size).toBe(0);
  });

  // A renderer's early return can silently bypass Preview's shared search controls.
  it("finds text through File actions in project Markdown Preview", async () => {
    vi.spyOn(Range.prototype, "getBoundingClientRect").mockReturnValue(new DOMRect());
    const state = await serve();
    state.content = "# Search guide\n\nFirst needle, then another needle.";
    mount();
    await mode("Preview");
    await screen.findByRole("heading", { name: "Search guide" });
    fireEvent.pointerDown(button("File actions"), { button: 0 });
    fireEvent.click(await screen.findByRole("menuitem", { name: /Find in file/i }));
    const search = await screen.findByPlaceholderText("Find…");
    fireEvent.change(search, { target: { value: "needle" } });
    await screen.findByText("1 / 2");
    click("Next match");
    expect(screen.getByText("2 / 2")).toBeVisible();
    fireEvent.keyDown(search, { key: "Escape" });
    await waitFor(() => expect(screen.queryByPlaceholderText("Find…")).toBeNull());
  });

  it("routes same-project links in real Markdown Edit before the session-file fallback", async () => {
    const state = await serve();
    state.content =
      "[External guide](https://example.com/guide)\n\n[Relative notes](notes.txt)\n\n[Related notes](/v1/projects/project/files/other/content)\n\n[Download](/v1/projects/project/files/other/content?download=1)";
    paths.length = 0;
    const embedded: string[] = [];
    const external: string[] = [];
    vi.stubGlobal("omnigentDesktop", {
      kind: "electron",
      browserOpenOrNavigate: async (id: string) => {
        embedded.push(id);
        return { ok: true };
      },
    });
    vi.spyOn(window, "open").mockImplementation((url) => {
      external.push(String(url));
      return null;
    });
    writeOpenLinksInApp(true);
    mount(
      <FileViewerContext.Provider value={navigation}>
        <URLState />
        <ProjectFileViewerHost projectId="project" level={2} />
      </FileViewerContext.Provider>,
      undefined,
      ["/?artifact=file&comment=comment"],
    );
    await mode("Edit");
    fireEvent.click(await screen.findByText("External guide"));
    await waitFor(() => expect(external).toEqual(["https://example.com/guide"]));
    expect(embedded).toEqual([]);
    fireEvent.click(await screen.findByText("Relative notes"));
    expect(paths).toEqual([]);
    expect(screen.getByTestId("url")).toHaveTextContent("comment=comment");
    const link = await screen.findByText("Related notes");
    fireEvent.click(link);
    await waitFor(() =>
      expect(state.requests.some((r) => r.url.pathname.endsWith("/files/other"))).toBe(true),
    );
    expect(screen.getByTestId("url")).toHaveTextContent("artifact=other");
    expect(paths).toEqual([]);
  });
});
