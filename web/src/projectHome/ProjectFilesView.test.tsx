// Guards read-only project viewing, comment permissions and HTTP lifecycle contracts.
import { act, cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { useState } from "react";
import { useLocation } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { onlineManager } from "@tanstack/react-query";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import userEvent from "@testing-library/user-event";
import { readProjectFileDraft } from "./projectFileDrafts";
import { factoryKeys } from "@/lib/factoryApi";
import { FileViewer } from "@/shell/FileViewer";
import { ProjectFilesView } from "./ProjectFilesView";
import { ProjectFileViewerHost } from "./ProjectFileViewer";
import { FactoryTicketAttachments } from "./FactoryTicketAttachments";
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

afterEach(() => onlineManager.setOnline(true));

describe("Factory files", () => {
  // Persisted Edit preferences must never enable document writes or suppress comment permissions.
  it.each([
    ["notes.md", "text/markdown", false, 1],
    ["notes.md", "text/markdown", false, 2],
    ["notes.txt", "text/plain", false, 2],
    ["notes.md", "text/markdown", true, 2],
  ] as const)(
    "keeps project content read-only: %s (%s), large=%s, level=%s",
    async (filename, mime, large, level) => {
      const state = await serve();
      Object.assign(state.file, { filename, content_type: mime });
      if (large) state.content = "Release checklist. ".repeat(15000);
      window.localStorage.setItem(
        "omnigent:file-view-preferences",
        '{"previewableViewMode":"editor"}',
      );
      mount(view(level));
      if (filename.endsWith(".md")) {
        fireEvent.pointerDown(await screen.findByRole("button", { name: /View mode:/ }), {
          button: 0,
        });
        expect(screen.queryByRole("menuitem", { name: "Edit" })).toBeNull();
        fireEvent.keyDown(document, { key: "Escape" });
        await mode("Source");
      }
      await waitFor(() =>
        expect(screen.getByRole("dialog").querySelector("[data-line]")).not.toBeNull(),
      );
      expect(document.querySelector(".tiptap,.monaco-editor,[contenteditable=true]")).toBeNull();
      fireEvent.keyDown(screen.getByRole("dialog"), { key: "s", ctrlKey: true });
      expect(!!screen.queryByLabelText("File comment")).toBe(level >= 2);
      if (level >= 2) {
        fill("File comment", "Still allowed to comment");
        click("Post comment");
        await waitFor(() => expect(state.posted).toHaveLength(1));
      }
      expect(
        state.requests.filter((r) => r.method === "POST" && r.url.pathname.endsWith("/files")),
      ).toEqual([]);
    },
  );

  it.each(["files", "folders", "attachments", "text", "video", "move", "delete", "factory-off"])(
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
      let turnOff!: () => void;
      function Surface() {
        const [available, setAvailable] = useState(true);
        turnOff = () => setAvailable(false);
        const [level, setLevel] = useState(origin ? 1 : 2);
        downgrade = () => setLevel(1);
        const scope = { projectId: "project", level, canEdit: false };
        return (
          <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, factory_available: available }}>
            <ProjectFileViewerHost
              projectId={available ? "project" : null}
              level={available ? level : null}
            />
            {origin &&
              (source === "attachments" ? (
                <FactoryTicketAttachments {...scope} ticketId="ticket" />
              ) : (
                <ProjectFilesView {...scope} projectName="Example" />
              ))}
          </CapabilitiesProvider>
        );
      }
      const client = mount(<Surface />, undefined, origin ? ["/"] : ["/?artifact=file"]);
      if (origin) fireEvent.click(await screen.findByRole("button", { name: /Design notes/ }));
      await screen.findByRole("heading", { name: "Design notes" });
      if (source === "video")
        await waitFor(() => expect(document.querySelector("video")).not.toBeNull());
      else await screen.findByText(state.content as string);
      if (source === "factory-off") {
        fill("File comment", "Draft before Factory turns off");
        await waitFor(() => expect(client.isFetching()).toBe(0));
        act(() => {
          onlineManager.setOnline(false);
          turnOff();
        });
        const before = state.requests.filter((r) =>
          r.url.pathname.startsWith("/v1/projects/"),
        ).length;
        await act(async () => {
          onlineManager.setOnline(true);
          await new Promise((resolve) => {
            setTimeout(resolve, 0);
          });
        });
        await waitFor(() => expect(client.isFetching()).toBe(0));
        expect(
          state.requests.filter((r) => r.url.pathname.startsWith("/v1/projects/")),
        ).toHaveLength(before);
        expect(screen.queryByRole("dialog")).toBeNull();
        return;
      }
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
        if (source === "text") {
          state.metadataStatus = 500;
          click("Retry file");
          await waitFor(() => expect(button("Retry file")).toBeEnabled());
          expect(screen.queryByText(state.content as string)).toBeNull();
          expect(screen.queryByLabelText("File comment")).toBeNull();
          expect(writes(state)).toEqual([]);
          state.metadataStatus = 200;
          click("Retry file");
          expect(await screen.findByText(state.content as string)).toBeVisible();
        }
      }
      expect(document.querySelector("video")).toBeNull();
      expect(screen.queryByRole("menuitem", { name: "Manage file…" })).toBeNull();
      expect(writes(state)).toEqual([]);
    },
  );

  it.each([404, 500])(
    "keeps preview and download recovery separate from readable metadata: %s",
    async (status) => {
      const state = await serve();
      state.file.content_type = "text/plain";
      state.file.filename = "notes.txt";
      state.contentStatus = status;
      mount();
      await screen.findByRole("alert");
      expect(screen.getByRole("heading", { name: "Design notes" })).toBeVisible();
      if (status === 500) {
        state.contentStatus = 200;
        click("Retry preview");
        expect(await screen.findByText(state.content as string)).toBeVisible();
        expect(writes(state)).toEqual([]);
        return;
      }
      expect(await manage()).toBeVisible();
      expect(screen.getByLabelText("File comment")).toBeVisible();
      click("Download");
      await waitFor(() =>
        expect(state.requests.filter((r) => r.url.pathname.endsWith("/content"))).toHaveLength(2),
      );
      expect(screen.getByRole("heading", { name: "Design notes" })).toBeVisible();
      await waitFor(() => expect(screen.getAllByRole("alert")).toHaveLength(2));
      state.contentStatus = 200;
      const downloads = captureDownloads();
      click("Download");
      await waitFor(() => expect(downloads).toHaveLength(1));
      expect(screen.getAllByRole("alert")).toHaveLength(1);
      expect(writes(state)).toEqual([]);
    },
  );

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

  // Source keeps saved UTF-8 coordinates while table Preview decodes the original bytes.
  it.each([
    ["notes.txt", false],
    ["notes.csv", false],
    ["notes.csv", true],
    ["notes.tsv", false],
    ["notes.tsv", true],
  ] as const)(
    "keeps Source decoding and original data-file Preview bytes: %s utf16=%s",
    async (filename, utf16) => {
      const state = await serve();
      state.file.filename = filename;
      state.file.content_type = filename.endsWith("csv")
        ? "text/csv"
        : filename.endsWith("tsv")
          ? "text/tab-separated-values"
          : "text/plain";
      state.content = utf16
        ? new Uint8Array([
            255,
            254,
            ...Array.from("name\ncafé\n", (c) => [c.charCodeAt(0), 0]).flat(),
          ])
        : new Uint8Array([110, 97, 109, 101, 10, 99, 97, 102, 233, 10]);
      const client = mount();
      if (filename !== "notes.txt") {
        await mode("Preview");
        expect(await screen.findByRole("cell", { name: "café" })).toBeVisible();
      }
      await mode("Source");
      await waitFor(() =>
        expect(
          client.getQueryData<{ content: string }>([...key, "content", "viewer"])?.content,
        ).toBe(new TextDecoder().decode(state.content as Uint8Array)),
      );
      fireEvent.pointerDown(screen.getByRole("button", { name: /View mode:/ }), { button: 0 });
      expect(await screen.findByRole("menuitem", { name: "Source" })).toBeVisible();
      expect(screen.queryByRole("menuitem", { name: "Edit" })).toBeNull();
      expect(writes(state)).toEqual([]);
    },
  );

  // BOM decoding must preserve saved offsets when a resolved comment is selected.
  it.each([false, true])(
    "keeps text inert and existing BOM-file comment coordinates stable: %s",
    async (bom) => {
      const state = await serve();
      state.file.filename = bom ? "notes.txt" : "page.html";
      state.file.content_type = "text/plain";
      state.content = bom ? "\ufeffAlpha Beta" : "<strong>Literal project text</strong>";
      if (bom)
        state.comments = [
          {
            ...comment,
            status: "addressed",
            start_index: 6,
            end_index: 10,
            anchor_content: "Beta",
          },
        ];
      const client = mount(view(1));
      if (bom) {
        const panel = await screen.findByTestId("comments-panel");
        fireEvent.click(within(panel).getByRole("button", { name: /^Resolved/ }));
        fireEvent.click(await screen.findByText("Review this"));
        const line = document.querySelector('[data-line="1"]')!;
        expect(line.textContent?.slice(6, 10)).toBe("Beta");
        await waitFor(() =>
          expect(line.querySelector('span[aria-hidden="true"]')).toHaveStyle({
            left: "calc(0.75rem + 6ch)",
            width: "4ch",
          }),
        );
        expect(
          client.getQueryData<{ content: string }>([...key, "content", "viewer"])?.content,
        ).toBe("Alpha Beta");
        return;
      }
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

  it.each(["highlight", "collapsed", "clear"])(
    "keeps a typed comment anchor through %s navigation",
    async (action) => {
      const state = await serve();
      state.comments = [{ ...comment }];
      mount();
      await select(0, 7);
      fill("File comment", "Keep original");
      if (action === "highlight") fireEvent.click(screen.getByText("Review this"));
      else if (action === "clear") click("Clear selection");
      else {
        const line = document.querySelector('[data-line="1"]')!;
        const text = document.createTreeWalker(line, NodeFilter.SHOW_TEXT).nextNode()!;
        window.getSelection()!.collapse(text, 0);
        fireEvent.mouseUp(line);
      }
      await mode("Preview");
      click("Post comment");
      await waitFor(() => expect(state.posted).toHaveLength(1));
      expect(state.posted[0]).toMatchObject({
        body: "Keep original",
        start_index: 0,
        end_index: action === "clear" ? 0 : 7,
        anchor_content: action === "clear" ? null : "Release",
      });
    },
  );

  // Explicit Reply changes the intended target, unlike passive comment navigation.
  it.each(["draft", "addressed"] as const)(
    "keeps a typed body and reveals the composer on %s Reply",
    async (status) => {
      const state = await serve();
      state.comments = [{ ...comment, status }];
      mount();
      await select(0, 7);
      fill("File comment", "Reply to checklist");
      if (status === "addressed")
        fireEvent.click(
          within(screen.getByTestId("comments-panel")).getByRole("button", { name: /^Resolved/ }),
        );
      click("Reply");
      await waitFor(() => expect(screen.getByLabelText("File comment")).toHaveFocus());
      click("Post comment");
      await waitFor(() => expect(state.posted).toHaveLength(1));
      expect(state.posted[0]).toMatchObject({
        body: "Reply to checklist",
        start_index: 8,
        end_index: 17,
        anchor_content: "checklist",
      });
    },
  );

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

  // Read failures must remain distinct from an empty list, including after a loaded page.
  it("retries failed comment reads without losing loaded pages", async () => {
    const state = await serve();
    state.comments = [{ ...comment }];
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
    fill("File comment", "Posted without a loaded page");
    click("Post comment");
    await waitFor(() => expect(state.posted).toHaveLength(1));
    await waitFor(() => expect(screen.getByLabelText("File comment")).toHaveValue(""));
    expect(screen.getByText("Posted without a loaded page", { selector: "p" })).toBeVisible();
    expect(screen.getByRole("alert")).toHaveTextContent("Comments offline");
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

  // A failed recovery must not remount the composer and erase either kind of draft.
  it("keeps file comment drafts through a transient metadata failure and retry", async () => {
    const state = await serve();
    state.comments = [{ ...comment }];
    const client = mount();
    await screen.findByText("Review this");
    fill("File comment", "Keep new draft");
    click("Edit comment");
    fill("Edit file comment", "Keep edited draft");
    state.metadataStatus = 500;
    await client.invalidateQueries({ queryKey: key, exact: true });
    await screen.findByRole("button", { name: "Retry file" });
    click("Retry file");
    await waitFor(() => expect(button("Retry file")).toBeEnabled());
    expect(screen.getByLabelText("File comment")).toHaveValue("Keep new draft");
    expect(screen.getByLabelText("Edit file comment")).toHaveValue("Keep edited draft");
    state.metadataStatus = 200;
    click("Retry file");
    await waitFor(() => expect(screen.queryByRole("button", { name: "Retry file" })).toBeNull());
    click("Hide comments");
    expect(screen.queryByRole("textbox", { name: "File comment" })).toBeNull();
    click("Show comments");
    expect(screen.getByLabelText("File comment")).toHaveValue("Keep new draft");
    expect(screen.getByLabelText("Edit file comment")).toHaveValue("Keep edited draft");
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

  // A completed post clears its anchor and body without erasing a newer draft.
  it.each([false, true])(
    "clears only the submitted body when selection changes during a post: newer=%s",
    async (newer) => {
      const state = await serve();
      const client = mount();
      const finish = holdRequest(state, "POST", "/comments");
      await select(0, 7);
      fill("File comment", "Submitted body");
      click("Post comment");
      if (newer) {
        await select(18, 24);
        fill("File comment", "Newer body");
      }
      await act(async () => finish());
      await waitFor(() => expect(client.isMutating()).toBe(0));
      expect(screen.getByLabelText("File comment")).toHaveValue(newer ? "Newer body" : "");
      expect(!!screen.queryByRole("button", { name: "Clear selection" })).toBe(newer);
      fill("File comment", "Next comment");
      click("Post comment");
      await waitFor(() => expect(state.posted).toHaveLength(2));
      expect(state.posted[1]).toMatchObject({
        start_index: newer ? 18 : 0,
        end_index: newer ? 24 : 0,
        anchor_content: newer ? "before" : null,
      });
    },
  );

  // A renderer's early return can silently bypass Preview's shared search controls.
  it.each([true, false])(
    "finds text and exposes only supported Preview actions: project=%s",
    async (project) => {
      vi.spyOn(Range.prototype, "getBoundingClientRect").mockReturnValue(new DOMRect());
      const state = await serve();
      state.content = "# Search guide\n\nFirst needle, then another needle.";
      state.onRequest = (request) =>
        request.url.pathname.endsWith("/filesystem/notes.md")
          ? json({
              path: "notes.md",
              content_type: "text/markdown",
              encoding: "utf-8",
              content: state.content,
            })
          : undefined;
      mount(
        project ? undefined : (
          <FileViewer
            open
            conversationId="session"
            path="notes.md"
            permissionLevel={1}
            onClose={() => {}}
          />
        ),
      );
      await mode("Preview");
      await screen.findByRole("heading", { name: "Search guide" });
      expect(!!screen.queryByRole("button", { name: "Show table of contents" })).toBe(!project);
      fireEvent.pointerDown(button(project ? "File actions" : "View settings"), { button: 0 });
      fireEvent.click(await screen.findByRole("menuitem", { name: /Find in file/i }));
      const search = await screen.findByPlaceholderText("Find…");
      fireEvent.change(search, { target: { value: "needle" } });
      await screen.findByText("1 / 2");
      click("Next match");
      expect(screen.getByText("2 / 2")).toBeVisible();
      fireEvent.keyDown(search, { key: "Escape" });
      await waitFor(() => expect(screen.queryByPlaceholderText("Find…")).toBeNull());
    },
  );

  // Closing a menu must not return focus to its trigger while Find is accepting input.
  it("keeps Find focused after the File actions menu closes", async () => {
    vi.spyOn(Range.prototype, "getBoundingClientRect").mockReturnValue(new DOMRect());
    const state = await serve();
    state.content = "# Search guide\n\nFind the needle here.";
    mount();
    await mode("Preview");
    await screen.findByRole("heading", { name: "Search guide" }, { timeout: 2500 });
    fireEvent.pointerDown(button("File actions"), { button: 0 });
    fireEvent.click(await screen.findByRole("menuitem", { name: /Find in file/i }));
    const search = await screen.findByPlaceholderText("Find…");
    await waitFor(() =>
      expect(screen.queryByRole("menuitem", { name: /Find in file/i })).toBeNull(),
    );
    await userEvent.keyboard("needle");
    expect(search).toHaveFocus();
    expect(search).toHaveValue("needle");
    await screen.findByText("1 / 1");
  });

  it("uses ordinary browser links while retaining toolbar file sharing", async () => {
    const state = await serve();
    state.content =
      "[External guide](https://example.com/guide)\n\n[Project download](/v1/projects/project/files/other/content?download=1)";
    state.comments = [comment];
    vi.stubGlobal("__OMNIGENT_BASE_PATH__", "/proxy/6767");
    userEvent.setup();
    const opened: string[] = [];
    vi.spyOn(window, "open").mockImplementation((url) => {
      opened.push(String(url));
      return null;
    });
    mount(view(1));
    await mode("Preview");
    const external = await screen.findByRole("link", { name: "External guide" });
    expect(external).toHaveAttribute("href", "https://example.com/guide");
    const download = screen.getByRole("link", { name: "Project download" });
    expect(download).toHaveAttribute(
      "href",
      "/proxy/6767/v1/projects/project/files/other/content?download=1",
    );
    expect(fireEvent.click(download)).toBe(true);
    expect(state.requests.some((row) => row.url.pathname.endsWith("/files/other"))).toBe(false);
    expect(screen.queryByRole("button", { name: "Copy link to comment" })).toBeNull();
    fireEvent.pointerDown(button("File actions"), { button: 0 });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Copy link to file" }));
    const copied = new URL(await navigator.clipboard.readText());
    expect(copied.pathname).toBe("/proxy/6767/projects/project");
    expect(copied.searchParams.get("artifact")).toBe("file");
    click("Open in new tab");
    expect(new URL(opened[0]).searchParams.get("full")).toBe("1");
  });
});

// These cases cross real renderers; mapped positions, not callback counts, establish the contract.
describe("project document anchors", () => {
  it.each([
    ["csv", 1],
    ["tsv", 1],
    ["csv", 2],
    ["tsv", 2],
  ] as const)("reveals table anchors in Source with permission %s/%s", async (extension, level) => {
    const state = await serve();
    const separator = extension === "csv" ? "," : "\t";
    state.content = `name${separator}city\nRiley${separator}Oslo`;
    Object.assign(state.file, {
      filename: `people.${extension}`,
      content_type: extension === "csv" ? "text/csv" : "text/tab-separated-values",
    });
    state.comments = [{ ...comment, start_index: 10, end_index: 15, anchor_content: "Riley" }];
    mount(view(level));
    fireEvent.click(await screen.findByText("Review this"));
    await waitFor(() =>
      expect(
        screen.getByRole("dialog").querySelector('[data-line="2"] .bg-yellow-400\\/25'),
      ).not.toBeNull(),
    );
    await mode("Preview");
    fireEvent.click(screen.getByText("Review this"));
    await screen.findByRole("button", { name: "View mode: Source" });
    fireEvent.pointerDown(screen.getByRole("button", { name: /View mode:/ }), { button: 0 });
    expect(screen.queryByRole("menuitem", { name: "Edit" })).toBeNull();
  });
  it.each(["Riley", "Morgan", null])(
    "reanchors a paged resolved quote or detaches an unavailable range: %s",
    async (quote) => {
      const missing = quote !== "Riley";
      const state = await serve();
      state.content = "name,city\nRiley,Oslo";
      Object.assign(state.file, { filename: "people.csv", content_type: "text/csv" });
      state.comments = [{ ...comment, status: "addressed", anchor_content: quote }];
      state.onRequest = (r) =>
        r.method === "GET" && r.url.pathname.endsWith("/comments")
          ? json(
              page(
                r.url.searchParams.has("after") ? state.comments : [],
                r.url.searchParams.has("after") ? null : "next",
              ),
            )
          : undefined;
      mount();
      fireEvent.click(await screen.findByRole("button", { name: "Load more comments" }));
      fireEvent.click(await screen.findByRole("button", { name: /^Resolved/ }));
      fireEvent.click(await screen.findByRole("button", { name: "Reply" }));
      fireEvent.click(screen.getByRole("button", { name: /^Open\s*\d*$/ }));
      fill("File comment", "Resolved reply");
      if (missing) {
        expect(screen.getByRole("button", { name: "Post comment" })).toBeDisabled();
      } else {
        click("Post comment");
        await waitFor(() => expect(state.posted[0]?.anchor_content).toBe("Riley"));
        expect(state.posted[0]).toMatchObject({ start_index: 10, end_index: 15 });
      }
    },
  );
  it.each(["Source"])(
    "detaches a live selection on refresh and restores it by quote in %s",
    async (display) => {
      const state = await serve();
      state.content = "alpha tail";
      const client = mount();
      await select(0, 5);
      fill("File comment", "Keep draft");
      await mode(display);
      const dialog = screen.getByRole("dialog");
      const highlights = () =>
        dialog.querySelectorAll(".md-comment-pending,.md-comment-active,.bg-yellow-400\\/25");
      expect(highlights().length).toBeGreaterThan(0);
      state.content = "omega tail";
      await client.invalidateQueries({ queryKey: [...key, "content"] });
      await waitFor(() => expect(highlights()).toHaveLength(0));
      expect(screen.getByLabelText("File comment")).toHaveValue("Keep draft");
      expect(screen.getByRole("button", { name: "Post comment" })).toBeDisabled();
      state.content = "prefix alpha tail";
      await client.invalidateQueries({ queryKey: [...key, "content"] });
      await waitFor(() =>
        expect(screen.getByRole("button", { name: "Post comment" })).toBeEnabled(),
      );
      click("Post comment");
      await waitFor(() =>
        expect(state.posted[0]).toMatchObject({
          body: "Keep draft",
          start_index: 7,
          end_index: 12,
          anchor_content: "alpha",
        }),
      );
    },
  );
  // Source quotes include Markdown syntax that the rendered-text matcher never sees.
  it.each([
    ["# Heading\n\nBody", "# Heading"],
    ["**key**\n\n`**key**`", "**key**"],
  ])(
    "keeps raw Markdown Source anchors for existing comments and new drafts: %s",
    async (source, quote) => {
      const state = await serve();
      state.content = source;
      state.comments = [
        { ...comment, start_index: 0, end_index: quote.length, anchor_content: quote },
      ];
      mount();
      fireEvent.click(await screen.findByText("Review this"));
      await mode("Source");

      await waitFor(() =>
        expect(
          screen.getByRole("dialog").querySelector('[data-line="1"] .bg-yellow-400\\/25'),
        ).not.toBeNull(),
      );
      const line = screen.getByRole("dialog").querySelector('[data-line="1"]')!;
      const range = document.createRange();
      range.selectNodeContents(line);
      Object.defineProperty(range, "getClientRects", { value: () => [new DOMRect(0, 0, 100, 20)] });
      window.getSelection()!.removeAllRanges();
      window.getSelection()!.addRange(range);
      fireEvent.mouseUp(line);
      fireEvent.click(await screen.findByRole("button", { name: "Add comment" }));
      fill("File comment", "Source quote");
      expect(button("Post comment")).toBeEnabled();
      click("Post comment");
      await waitFor(() =>
        expect(state.posted[0]).toMatchObject({
          start_index: 0,
          end_index: quote.length,
          anchor_content: quote,
        }),
      );
    },
  );

  it("uses the Markdown MIME for duplicate quotes in Source", async () => {
    const state = await serve();
    state.file.filename = "notes.txt";
    state.content = "**key** term\n\nkey term";
    state.comments = [{ ...comment, start_index: 2, end_index: 12, anchor_content: "key term" }];
    mount();
    fireEvent.click(await screen.findByText("Review this"));
    await mode("Source");
    expect(
      screen.getByRole("dialog").querySelector('[data-line="1"] .bg-yellow-400\\/25'),
    ).not.toBeNull();
  });
  it("refuses a quoted selection larger than the comment contract", async () => {
    const state = await serve();
    state.content = "Q".repeat(2001);
    mount();
    await select(0, 2001);
    fill("File comment", "Too large");
    expect(screen.getByRole("button", { name: "Post comment" })).toBeDisabled();
    fireEvent.submit(screen.getByLabelText("File comment").closest("form")!);
    expect(state.posted).toEqual([]);
  });
});

// Reopen/refresh and delayed completion must never erase a different local revision.
describe("project comment draft lifetimes", () => {
  it.each([500, 401, 403, 404])(
    "retains new and edit drafts across metadata refusal and Retry: %s",
    async (status) => {
      const state = await serve();
      state.comments = [{ ...comment }];
      const client = mount();
      fireEvent.click(await screen.findByRole("button", { name: "Edit comment" }));
      fill("Edit file comment", "Keep edit");
      fill("File comment", "Keep new comment");
      cleanup();
      mount(undefined, client);
      expect(await screen.findByLabelText("Edit file comment")).toHaveValue("Keep edit");
      expect(screen.getByLabelText("File comment")).toHaveValue("Keep new comment");
      if (status === 500) {
        expect(readProjectFileDraft("project", "file", "other@example.test")).toBeNull();
        const emptyScope = async (projectId: string, fileId: string) => {
          cleanup();
          mount(view(2, fileId, projectId), client);
          expect(await screen.findByLabelText("File comment")).toHaveValue("");
        };
        await emptyScope("other-project", "file");
        await emptyScope("project", "other");
        cleanup();
        mount(undefined, client);
      }
      state.metadataStatus = status;
      await client.invalidateQueries({ queryKey: key, exact: true });
      await screen.findByRole("alert");
      if (status !== 500) expect(screen.queryByLabelText("File comment")).toBeNull();
      state.metadataStatus = 200;
      click("Retry file");
      expect(await screen.findByLabelText("Edit file comment")).toHaveValue("Keep edit");
      expect(screen.getByLabelText("File comment")).toHaveValue("Keep new comment");
      const finish = status === 500 ? holdRequest(state, "DELETE") : null;
      await manage();
      click("Delete file…");
      fireEvent.click(await screen.findByRole("button", { name: "Delete permanently" }));
      if (finish) {
        cleanup();
        mount(view(2, "other"), client);
        await screen.findByLabelText("File comment");
        fill("File comment", "New file draft");
        await act(async () => finish());
        await waitFor(() => expect(client.isMutating()).toBe(0));
        expect(readProjectFileDraft("project", "other", OWNER)?.body).toBe("New file draft");
      }
      await waitFor(() => expect(readProjectFileDraft("project", "file", OWNER)).toBeNull());
    },
  );
  it.each(["panel", "closed", "reopened", "new-body", "new-range", "refused"])(
    "acknowledges only its submitted POST revision: %s",
    async (lifetime) => {
      const draftBody = lifetime === "new-body" ? "Newer" : "First";
      const state = await serve();
      if (lifetime === "panel") state.comments = [{ ...comment }];
      state.writeStatus = lifetime === "refused" ? 403 : 200;
      const finish = holdRequest(state, "POST", "/comments");
      const client = mount();
      if (lifetime === "panel") {
        fireEvent.click(await screen.findByRole("button", { name: "Edit comment" }));
        fill("Edit file comment", "Keep edit after posting");
      }
      await select(0, 7);
      fill("File comment", "First");
      click("Post comment");
      if (lifetime.startsWith("new")) {
        if (lifetime === "new-range") await select(3, 6);
        else fill("File comment", "Newer");
      }
      if (lifetime === "panel") click("Hide comments");
      else {
        cleanup();
        if (lifetime !== "closed") {
          mount(undefined, client);
          expect(await screen.findByLabelText("File comment")).toHaveValue(draftBody);
        }
      }
      await act(async () => finish());
      await waitFor(() => expect(client.isMutating()).toBe(0));
      if (lifetime === "closed") mount(undefined, client);
      if (lifetime === "panel") click("Show comments");
      expect(await screen.findByLabelText("File comment")).toHaveValue(
        lifetime.startsWith("new") || lifetime === "refused" ? draftBody : "",
      );
      if (lifetime === "panel") {
        // A retained edit keeps the draft record alive after the new comment is posted.
        cleanup();
        mount(undefined, client);
        expect(await screen.findByLabelText("Edit file comment")).toHaveValue(
          "Keep edit after posting",
        );
        expect(screen.getByLabelText("File comment")).toHaveValue("");
        expect(screen.queryByRole("button", { name: "Clear selection" })).toBeNull();
      }
    },
  );
  it.each(["hidden", "reopened", "newer", "ABA"])(
    "acknowledges a successful edit after its card unmounts: %s",
    async (lifetime) => {
      const state = await serve();
      state.comments = [{ ...comment }];
      const finish = holdRequest(state, "PATCH", "/comments/comment");
      const client = mount();
      await screen.findByLabelText("File comment");
      fill("File comment", "Keep new form");
      fireEvent.click(await screen.findByRole("button", { name: "Edit comment" }));
      fill("Edit file comment", "Submitted edit");
      click("Save comment");
      click("Hide comments");
      if (lifetime !== "hidden") {
        click("Show comments");
        const input = screen.getByLabelText("Edit file comment");
        if (lifetime === "newer" || lifetime === "ABA") {
          fireEvent.change(input, { target: { value: "Newer edit" } });
          if (lifetime === "ABA") fireEvent.change(input, { target: { value: "Submitted edit" } });
        }
      }
      await act(async () => finish());
      await waitFor(() => expect(client.isMutating()).toBe(0));
      if (lifetime === "hidden") click("Show comments");
      expect(screen.getByLabelText("File comment")).toHaveValue("Keep new form");
      if (lifetime === "hidden" || lifetime === "reopened")
        await waitFor(() => expect(screen.queryByLabelText("Edit file comment")).toBeNull());
      else
        expect(screen.getByLabelText("Edit file comment")).toHaveValue(
          lifetime === "newer" ? "Newer edit" : "Submitted edit",
        );
    },
  );
});
