// Guards project document viewing and editing, comment permissions and HTTP lifecycle contracts.
import { act, cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { useState } from "react";
import { useLocation, useNavigationType } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { onlineManager, QueryClient } from "@tanstack/react-query";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import userEvent from "@testing-library/user-event";
import { readProjectFileDraft, saveProjectFileDraft } from "./projectFileDrafts";
import { SLICE_KEY_PARAM } from "@/lib/routingKey";
import { factoryKeys } from "@/lib/factoryApi";
import { FileViewer, PROJECT_COMMENT_LINK_MAX_PAGES } from "@/shell/FileViewer";
import { ProjectFilesView } from "./ProjectFilesView";
import { ProjectFileViewerHost } from "./ProjectFileViewer";
import { FactoryTicketAttachments } from "./FactoryTicketAttachments";
import { FileViewerContext } from "@/shell/FileViewerContext";
import { basenamedRouting, RoutingProvider } from "@/lib/routing";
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
  const { search, hash } = useLocation();
  return (
    <output data-testid="url" data-navigation={useNavigationType()}>
      {search + hash}
    </output>
  );
}

afterEach(() => {
  onlineManager.setOnline(true);
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

const paths: string[] = [];
const navigation = {
  openFile: (p: string) => paths.push(p),
  openGithubTab: () => {},
  isChangedPath: () => false,
  conversationId: "session",
  workspaceRoot: null,
  workspaceHome: null,
};

function stubIntersectionObservers() {
  const observers: {
    active: boolean;
    callback: IntersectionObserverCallback;
    root: Element | Document | null;
  }[] = [];
  vi.stubGlobal(
    "IntersectionObserver",
    class {
      private record: (typeof observers)[number];
      constructor(callback: IntersectionObserverCallback, options?: IntersectionObserverInit) {
        this.record = { active: true, callback, root: options?.root ?? null };
        observers.push(this.record);
      }
      observe() {}
      disconnect() {
        this.record.active = false;
      }
    },
  );
  const active = () => observers.findLast((observer) => observer.active);
  return {
    active,
    intersect: () =>
      active()?.callback(
        [{ isIntersecting: true } as IntersectionObserverEntry],
        {} as IntersectionObserver,
      ),
  };
}

describe("Factory files", () => {
  it("uses the shared empty state", async () => {
    await serve();
    mount(
      <ProjectFilesView projectId="project" projectName="Example" canEdit={false} level={2} />,
      undefined,
      ["/?folder=design%2Fresearch"],
    );
    expect(await screen.findByText("This folder is empty.")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Saved project files: uploads and ticket attachments. Files that the Lead and roles write in their working folders are in their sessions.",
      ),
    ).toBeInTheDocument();
  });

  const readableLead = {
    active_session_id: "session-lead",
    active_session: {
      id: "session-lead",
      title: "Lead",
      state: "idle",
      pending_elicitations_count: 0,
      blocked_on: null,
      updated_at: 0,
    },
  };
  it.each([
    { roster: "a readable session", session: readableLead, canEdit: true, linked: true },
    { roster: "a readable session", session: readableLead, canEdit: false, linked: true },
    {
      roster: "no session",
      session: { active_session_id: null, active_session: null },
      canEdit: true,
      linked: false,
    },
    // Only the server's readable summary links; a bare id may name an unreadable session.
    {
      roster: "an id without its readable session",
      session: { active_session_id: "session-lead" },
      canEdit: true,
      linked: false,
    },
  ])(
    "offers the cached Lead session for $roster with edit access $canEdit",
    async ({ session, canEdit, linked }) => {
      const state = await serve();
      const client = new QueryClient();
      client.setQueryData(
        factoryKeys.identities("project"),
        page([{ id: "lead", name: "Lead", is_lead: true, ...session }]),
      );
      mount(
        <ProjectFilesView projectId="project" projectName="Example" canEdit={canEdit} level={2} />,
        client,
      );
      await screen.findByRole("button", { name: /Design notes/ });
      const link = screen.queryByRole("link", { name: "Open the Lead's session" });
      if (linked) expect(link).toHaveAttribute("href", "/c/session-lead");
      else expect(link).not.toBeInTheDocument();
      expect(state.requests.some(({ url }) => url.pathname.endsWith("/identities"))).toBe(false);
    },
  );

  it("keeps the unsupported-server state unchanged", async () => {
    const state = await serve();
    state.onRequest = ({ url }) =>
      url.pathname.endsWith("/files")
        ? json({ error: { code: "not_found", message: "Not found" } }, 404)
        : undefined;
    mount(<ProjectFilesView projectId="project" projectName="Example" canEdit level={2} />);
    await screen.findByText("Files are not available on this server.");
    expect(screen.queryByText(/Saved project files:/)).not.toBeInTheDocument();
  });

  it.each(["files", "folders"])(
    "does not call a folder empty while more %s remain to load",
    async (source) => {
      const state = await serve();
      state.onRequest = ({ url }) => {
        if (url.pathname.endsWith(`/${source}`))
          return json(page(source === "files" ? [state.file] : [], "older"));
        return undefined;
      };
      const client = mount(
        <ProjectFilesView projectId="project" projectName="Example" canEdit={false} level={2} />,
        undefined,
        ["/?folder=design%2Fresearch"],
      );
      await screen.findByRole("button", { name: `Load more ${source}` });
      await waitFor(() => expect(client.isFetching()).toBe(0));
      expect(screen.queryByText("This folder is empty.")).toBeNull();
    },
  );

  it("bounds automatic loading and preserves a fallback after a sparse page", async () => {
    const observer = stubIntersectionObservers();
    const state = await serve();
    let releaseFailedPage!: () => void;
    const failedPageHeld = new Promise<void>((resolve) => {
      releaseFailedPage = resolve;
    });
    let secondPageRequests = 0;
    state.onRequest = async (request) => {
      if (!request.url.pathname.endsWith("/files")) return undefined;
      const after = request.url.searchParams.get("after");
      if (!after) return json(page([state.file], "second"));
      if (after === "second") {
        secondPageRequests += 1;
        if (secondPageRequests === 1) {
          await failedPageHeld;
          return json({ error: { code: "unavailable", message: "Page unavailable" } }, 500);
        }
        return json(page([{ ...state.file, id: "second", title: "Second file" }], "third"));
      }
      if (after === "third")
        return json(
          page([{ ...state.file, id: "sparse", title: "Other folder", folder: "other" }], "fourth"),
        );
      return json(page([{ ...state.file, id: "third", title: "Third file" }]));
    };
    mount(<ProjectFilesView projectId="project" projectName="Example" canEdit={false} level={2} />);
    await screen.findByRole("button", { name: /Design notes/ });
    expect(screen.getByRole("button", { name: "Load more files" })).toHaveClass("sr-only");
    await waitFor(() => expect(observer.active()).toBeDefined());
    const filesRegion = screen.getByRole("region", { name: "Project files" });
    const scrollRoot = within(filesRegion).getByRole("navigation", {
      name: "Folder path",
    }).parentElement;
    expect(scrollRoot).toHaveClass("overflow-auto");
    expect(observer.active()!.root).toBe(scrollRoot);

    act(observer.intersect);
    await waitFor(() => expect(secondPageRequests).toBe(1));
    await act(async () => {
      observer.intersect();
      await Promise.resolve();
    });
    expect(secondPageRequests).toBe(1);
    await act(async () => releaseFailedPage());
    await screen.findByRole("button", { name: "Retry files" });

    scrollRoot!.scrollTop = 20;
    await act(async () => {
      fireEvent.scroll(scrollRoot!);
      observer.intersect();
      await Promise.resolve();
    });
    expect(secondPageRequests).toBe(1);
    click("Retry files");
    await screen.findByRole("button", { name: /Second file/ });
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Load more files" })).not.toHaveClass("sr-only"),
    );
    expect(secondPageRequests).toBe(2);

    Object.defineProperties(scrollRoot!, {
      clientHeight: { configurable: true, value: 100 },
      scrollHeight: { configurable: true, value: 200 },
    });
    expect(screen.getByRole("button", { name: "Load more files" })).not.toHaveClass("sr-only");
    Object.defineProperty(scrollRoot!, "clientHeight", { configurable: true, value: 300 });
    expect(screen.getByRole("button", { name: "Load more files" })).not.toHaveClass("sr-only");

    const observerBeforeUpwardScroll = observer.active();
    scrollRoot!.scrollTop = 10;
    fireEvent.scroll(scrollRoot!);
    expect(observer.active()).toBe(observerBeforeUpwardScroll);

    scrollRoot!.scrollTop = 30;
    fireEvent.scroll(scrollRoot!);
    await waitFor(() => expect(observer.active()).not.toBe(observerBeforeUpwardScroll));
    act(observer.intersect);
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Load more files" })).not.toHaveClass("sr-only"),
    );
    expect(screen.queryByRole("button", { name: /Other folder/ })).toBeNull();

    click("Load more files");
    await screen.findByRole("button", { name: /Third file/ });
    const fileRequests = () =>
      state.requests.filter((request) => request.url.pathname.endsWith("/files"));
    expect(fileRequests()).toHaveLength(5);
    await act(async () => {
      observer.intersect();
      await Promise.resolve();
    });
    expect(fileRequests()).toHaveLength(5);
    expect(screen.queryByRole("button", { name: "Load more files" })).toBeNull();
  });

  it("keeps access-loss paging errors explicitly retryable without automatic retry", async () => {
    const observer = stubIntersectionObservers();
    const state = await serve();
    let pageStatus = 403;
    let pageRequests = 0;
    state.onRequest = (request) => {
      if (!request.url.pathname.endsWith("/files")) return undefined;
      if (!request.url.searchParams.has("after")) return json(page([state.file], "next"));
      pageRequests += 1;
      return pageStatus === 200
        ? json(page([{ ...state.file, id: "recovered", title: "Recovered file" }]))
        : json({ error: { code: "forbidden", message: "Access refused" } }, pageStatus);
    };
    mount(<ProjectFilesView projectId="project" projectName="Example" canEdit={false} level={2} />);
    await screen.findByRole("button", { name: /Design notes/ });
    await waitFor(() => expect(observer.active()).toBeDefined());

    act(observer.intersect);
    expect(await screen.findByRole("button", { name: "Retry files" })).not.toHaveClass("sr-only");
    expect(pageRequests).toBe(1);
    await act(async () => {
      observer.intersect();
      await Promise.resolve();
    });
    expect(pageRequests).toBe(1);

    click("Retry files");
    await waitFor(() => expect(pageRequests).toBe(2));
    expect(await screen.findByRole("button", { name: "Retry files" })).not.toHaveClass("sr-only");
    pageStatus = 200;
    click("Retry files");
    await screen.findByRole("button", { name: /Recovered file/ });
    expect(pageRequests).toBe(3);
  });

  it("resets rows, cursors and observer scope when the project changes", async () => {
    const observer = stubIntersectionObservers();
    const state = await serve();
    state.onRequest = (request) => {
      if (!request.url.pathname.endsWith("/files")) return undefined;
      const projectId = request.url.pathname.split("/")[3];
      const after = request.url.searchParams.get("after");
      const title = projectId === "project-a" ? "Project A file" : "Project B file";
      if (!after)
        return json(
          page([{ ...state.file, id: `${projectId}-first`, title }], `${projectId}-next`),
        );
      return json(page([{ ...state.file, id: `${projectId}-second`, title: `${title} 2` }]));
    };
    let selectProject!: (projectId: string) => void;
    function Surface() {
      const [projectId, setProjectId] = useState("project-a");
      selectProject = setProjectId;
      return (
        <ProjectFilesView projectId={projectId} projectName={projectId} canEdit={false} level={2} />
      );
    }
    mount(<Surface />);
    await screen.findByRole("button", { name: /Project A file/ });
    await waitFor(() => expect(observer.active()).toBeDefined());
    act(observer.intersect);
    await screen.findByRole("button", { name: /Project A file 2/ });

    act(() => selectProject("project-b"));
    await screen.findByRole("button", { name: /Project B file/ });
    expect(screen.queryByRole("button", { name: /Project A file/ })).toBeNull();
    await waitFor(() => expect(observer.active()).toBeDefined());
    act(observer.intersect);
    await screen.findByRole("button", { name: /Project B file 2/ });

    const projectBRequests = state.requests.filter(
      (request) =>
        request.url.pathname === "/v1/projects/project-b/files" && request.method === "GET",
    );
    expect(projectBRequests.map((request) => request.url.searchParams.get("after"))).toEqual([
      null,
      "project-b-next",
    ]);
  });

  // Persisted Edit preferences must never enable document writes or suppress comment permissions.
  // Held HTTP reads expose link effects that otherwise miss readiness or outlive a refusal.
  it.each(["content", "refusal"] as const)(
    "resolves comment links only while readable after a held %s response",
    async (held) => {
      const state = await serve();
      Object.assign(state.file, { filename: "notes.txt", content_type: "text/plain" });
      state.content = held === "content" ? "" : "Release checklist before publishing";
      let release!: () => void;
      const pending = new Promise<void>((resolve) => {
        release = resolve;
      });
      let pageHeld = false;
      state.onRequest = async (request) => {
        if (held === "content" && request.url.pathname.endsWith("/content")) await pending;
        if (!request.url.pathname.endsWith("/comments")) return undefined;
        const cursor = request.url.searchParams.get("after");
        if (!cursor) return json(page([], "held"));
        if (held === "refusal" && cursor === "held") {
          pageHeld = true;
          await pending;
          return json(page([], "target"));
        }
        return json(page([{ ...comment, status: "addressed", body: "Delayed linked review" }]));
      };
      const client = mount(
        <>
          <ProjectFilesView projectId="project" projectName="Example" canEdit={false} level={2} />
          <ProjectFileViewerHost projectId="project" level={2} />
        </>,
        undefined,
        ["/?artifact=file&comment=comment"],
      );
      if (held === "refusal") {
        await waitFor(() => expect(pageHeld).toBe(true));
        state.originStatus = 403;
        await client.invalidateQueries({ queryKey: factoryKeys.fileList("project"), exact: true });
        await screen.findByRole("heading", { name: "File" });
      } else {
        await waitFor(() =>
          expect(client.getQueryState([...key, "comments"])?.status).toBe("success"),
        );
      }
      await act(async () => {
        release();
      });
      if (held === "content") {
        expect(await screen.findByText("Delayed linked review")).toBeVisible();
      } else {
        await waitFor(() => expect(client.isFetching({ queryKey: [...key, "comments"] })).toBe(0));
        expect(state.requests.filter((r) => r.url.pathname.endsWith("/comments"))).toHaveLength(2);
        expect(screen.queryByText("Delayed linked review")).toBeNull();
      }
    },
  );

  it.each([
    ["notes.md", "text/markdown", false, 1, "upload"],
    ["notes.md", "text/markdown", false, 2, "artifact"],
    ["notes.md", "text/markdown", false, 2, "upload"],
    ["notes.txt", "text/plain", false, 2, "upload"],
    ["example.ts", "application/octet-stream", false, 2, "upload"],
    ["notes.md", "text/markdown", true, 2, "upload"],
  ] as const)(
    "opens project content read-only until an explicit Edit: %s (%s), large=%s, level=%s, kind=%s",
    async (filename, mime, large, level, kind) => {
      const state = await serve();
      Object.assign(state.file, { filename, content_type: mime, kind });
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
      expect(!!screen.queryByRole("button", { name: "Edit" })).toBe(
        level >= 2 && state.file.kind === "upload",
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

  it.each([
    ["UTF-8 BOM", "\ufeffAlpha\nBeta\n", true],
    ["CRLF", "Alpha\r\nBeta\r\n", true],
    ["mixed CRLF and LF", "Alpha\r\nBeta\n", false],
  ] as const)("preserves %s in project files", async (_format, original, canEdit) => {
    const state = await serve();
    const encoder = new TextEncoder();
    state.content = encoder.encode(original);
    state.onRequest = ({ method }) =>
      method === "PUT" ? json({ ...state.file, revision: "second" }) : undefined;
    mount();
    if (!canEdit) {
      expect(await screen.findByText(/Alpha/)).toBeVisible();
      expect(screen.queryByRole("button", { name: "Edit" })).toBeNull();
      return;
    }
    fireEvent.click(await screen.findByRole("button", { name: "Edit" }));
    expect(screen.getByLabelText("Document text")).toHaveValue("Alpha\nBeta\n");
    fill("Document text", "Alpha\nZeta\n");
    expect(button("Save")).toBeEnabled();
    fill("Document text", "Alpha\nBeta\n");
    expect(button("Save")).toBeDisabled();

    fill("Document text", "Alpha\nZeta\n");
    click("Save");
    await screen.findByRole("button", { name: "Edit" });
    const saved = await new Response(writes(state)[0].body).arrayBuffer();
    expect([...new Uint8Array(saved)]).toEqual([...encoder.encode(original.replace("B", "Z"))]);
  });

  it("saves raw Markdown against the opened revision and keeps a conflicting draft", async () => {
    const state = await serve();
    state.content = "# Original notes";
    state.onRequest = ({ method }) => {
      if (method !== "PUT") return;
      if (writes(state).length === 1) return json({ ...state.file, revision: "second" });
      return json(
        { error: { message: "The file changed; reload it before saving", revision: "third" } },
        409,
      );
    };
    const client = mount();
    fireEvent.click(await screen.findByRole("button", { name: "Edit" }));
    expect(screen.getByLabelText("Document text")).toHaveValue(state.content);
    fill("Document text", "# Revised notes");
    click("Close");
    fireEvent.click(await screen.findByRole("button", { name: "Keep editing" }));
    click("Save");
    expect(await screen.findByRole("heading", { name: "Revised notes" })).toBeVisible();
    expect(writes(state)[0]).toMatchObject({
      method: "PUT",
      url: { pathname: state.file.url },
      body: "# Revised notes",
    });
    expect(writes(state)[0].headers.get("If-Match")).toBe('"first"');
    expect(client.getQueryData(key)).toMatchObject({ revision: "second" });

    click("Edit");
    fill("Document text", "My draft");
    state.file.revision = "third";
    state.content = "Latest version";
    await client.invalidateQueries({ queryKey: key, exact: true });
    click("Save");
    await screen.findByText(/changed since you opened it/i);
    expect(writes(state)[1].headers.get("If-Match")).toBe('"second"');
    expect(screen.getByLabelText("Document text")).toHaveValue("My draft");
    expect(button("Save")).toBeDisabled();
    userEvent.setup();
    click("Copy my text");
    await waitFor(async () => expect(await navigator.clipboard.readText()).toBe("My draft"));
    click("Reload latest");
    expect(await screen.findByText("Latest version")).toBeVisible();
    click("Edit");
    fill("Document text", "Discard this");
    click("Cancel");
    expect(await screen.findByText("Latest version")).toBeVisible();
    expect(writes(state)).toHaveLength(2);
  });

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
      if (origin) {
        const open = await screen.findByRole("button", { name: /Design notes/ });
        expect(screen.queryByRole("button", { name: /^Delete / })).toBeNull();
        fireEvent.click(open);
      }
      await screen.findByRole("heading", { name: "Design notes" });
      if (source === "video") {
        fireEvent.click(await screen.findByRole("button", { name: /^Play video:/ }));
        await waitFor(() => expect(document.querySelector("video")).not.toBeNull());
      } else await screen.findByText(state.content as string);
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
        if (source === "delete") click("Delete file");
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
    ["text/html", 2],
    ["application/pdf", 8],
    ["image/png", 10],
    ["video/mp4", 50],
  ] as const)("keeps the %s preview byte budget at %s MiB", async (mime, limit) => {
    const state = await serve();
    Object.assign(state.file, { content_type: mime, bytes: limit * 1024 * 1024 });
    mount();
    // A video's bytes load on Play, not with the preview.
    if (mime.startsWith("video/"))
      fireEvent.click(await screen.findByRole("button", { name: /^Play video:/ }));
    await waitFor(() =>
      expect(state.requests.some((r) => r.url.pathname.endsWith("/content"))).toBe(true),
    );
    cleanup();
    state.file.bytes += 1;
    state.requests.length = 0;
    state.onRequest = (request) =>
      request.url.pathname.endsWith("/comments")
        ? json(
            request.url.searchParams.get("after")
              ? page([{ ...comment, status: "addressed", body: "Review without preview" }])
              : page([], "target"),
          )
        : undefined;
    mount(undefined, undefined, ["/?comment=comment"]);
    expect(
      await screen.findByText("File is too large to preview. Download to open it."),
    ).toBeVisible();
    expect(state.requests.some((r) => r.url.pathname.endsWith("/content"))).toBe(false);
    expect(await screen.findByText("Review without preview")).toBeVisible();
    expect(state.requests.filter((r) => r.url.pathname.endsWith("/comments"))).toHaveLength(2);
  });

  it("previews uploaded HTML in the shared sandbox", async () => {
    const state = await serve();
    state.file.content_type = "text/html";
    state.content = "<h1>Project preview</h1><script>unsafe()</script>";
    mount();
    const frame = await screen.findByTitle("HTML preview");
    expect(frame.tagName).toBe("IFRAME");
    expect(frame.getAttribute("srcdoc")).toContain(state.content);
    expect(frame).toHaveAttribute("sandbox");
    const sandbox = frame.getAttribute("sandbox")!;
    expect(sandbox).not.toContain("allow-same-origin");
    expect(sandbox).not.toContain("allow-top-navigation");
    expect(
      screen.queryByText("Preview unavailable for this file type. Download to open it."),
    ).toBeNull();
  });

  it.each(["image/svg+xml", "application/octet-stream"])(
    "keeps unsupported uploaded bytes inert: %s",
    async (mime) => {
      const state = await serve();
      state.file.content_type = mime;
      if (mime === "application/octet-stream") state.file.filename = "data.bin";
      state.content = "<script>unsafe()</script>";
      mount();
      expect(
        await screen.findByText("Preview unavailable for this file type. Download to open it."),
      ).toBeVisible();
      expect(screen.queryByRole("button", { name: "Edit" })).toBeNull();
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
      expect(screen.queryByRole("button", { name: "Edit" })).toBeNull();
      if (filename !== "notes.txt") {
        // Source must replace the table, and Preview must bring it back.
        await waitFor(() => expect(screen.queryByRole("cell", { name: "café" })).toBeNull());
        await mode("Preview");
        expect(await screen.findByRole("cell", { name: "café" })).toBeVisible();
        await mode("Source");
        await waitFor(() => expect(screen.queryByRole("cell", { name: "café" })).toBeNull());
      }
      fireEvent.pointerDown(screen.getByRole("button", { name: /View mode:/ }), { button: 0 });
      expect(await screen.findByRole("menuitem", { name: "Source" })).toBeVisible();
      expect(screen.queryByRole("menuitem", { name: "Edit" })).toBeNull();
      expect(writes(state)).toEqual([]);
    },
  );

  // BOM decoding must preserve saved comment offsets, including resolved deep links.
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
      const client = mount(view(1), undefined, [bom ? "/?comment=comment" : "/"]);
      if (bom) {
        expect(await screen.findByText("Review this")).toBeVisible();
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

  it.each(["mounted", "reopened"])(
    "keeps created comments beyond loaded pages visible through edit, resolution and deletion: %s",
    async (lifetime) => {
      const state = await serve();
      state.onRequest = (r) =>
        r.method === "GET" && r.url.pathname.endsWith("/comments")
          ? json(page([], "later"))
          : undefined;
      state.content += "\n\n[Related notes](/v1/projects/project/files/other/content)";
      vi.spyOn(window, "open").mockReturnValue(null);
      const viewer = (
        <>
          <URLState />
          <ProjectFileViewerHost projectId="project" level={2} />
        </>
      );
      const client = mount(viewer, undefined, ["/?artifact=file"]);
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
      if (lifetime === "reopened") {
        click(/^Open\s*\d*$/);
        fill("File comment", "Draft cleared after reopening");
        click(/^Resolved/);
      }
      const finish = holdRequest(state, "DELETE", "/comments/created-1");
      click("Delete comment");
      click("Edit comment");
      fill("Edit file comment", "Edit during deletion");
      if (lifetime === "reopened") {
        cleanup();
        mount(viewer, client, ["/?artifact=file"]);
        expect(await screen.findByLabelText("File comment")).toHaveValue(
          "Draft cleared after reopening",
        );
        fill("File comment", "");
        click(/^Resolved/);
        expect(screen.getByLabelText("Edit file comment")).toHaveValue("Edit during deletion");
      }
      await act(async () => finish());
      await waitFor(() => expect(client.isMutating()).toBe(0));
      const draft = readProjectFileDraft("project", "file", OWNER);
      expect
        .soft([draft?.edits["created-1"], draft?.editRevisions?.["created-1"]])
        .toEqual([undefined, undefined]);
      await waitFor(() => expect(state.comments).toEqual([]));
      await waitFor(() => expect(screen.queryByText("Resolved edit")).toBeNull());
      fireEvent.click(await screen.findByRole("link", { name: "Related notes" }));
      expect(window.open).not.toHaveBeenCalled();
      await waitFor(() => expect(screen.getByTestId("url")).toHaveTextContent("artifact=other"));
    },
  );

  it("confirms a file row deletion and keeps the row after a refusal", async () => {
    const state = await serve();
    const filename = `résumé-${"a".repeat(160)}-設計.md`;
    Object.assign(state.file, { filename, title: "" });
    state.onRequest = ({ method }) =>
      method === "DELETE"
        ? json({ error: { code: "forbidden", message: "File is protected" } }, 403)
        : undefined;
    mount(<ProjectFilesView projectId="project" projectName="Example" canEdit level={2} />);
    const remove = await screen.findByRole("button", { name: `Delete ${filename}` });
    screen.getByTitle(filename).focus();
    await userEvent.tab();
    expect(remove).toHaveFocus();
    await userEvent.keyboard("{Enter}");
    expect(screen.getByRole("dialog")).toHaveAccessibleDescription(
      `${filename} will be permanently deleted. This cannot be undone.`,
    );
    expect(writes(state)).toEqual([]);
    click("Delete permanently");
    expect(await screen.findByRole("alert")).toHaveTextContent("File is protected");
    click("Cancel");
    await waitFor(() => expect(remove).toHaveFocus());
    state.onRequest = undefined;
    fireEvent.click(remove);
    click("Delete permanently");
    await waitFor(() => expect(remove).not.toBeInTheDocument());
    expect(screen.getByRole("button", { name: "Open folder design" })).toBeInTheDocument();
    expect(screen.queryByText("This folder is empty.")).toBeNull();
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("closes a hosted file opened while its row deletion was pending", async () => {
    const state = await serve();
    const finish = holdRequest(state, "DELETE");
    const client = mount(
      <ProjectFilesView projectId="project" projectName="Example" canEdit level={2} />,
    );
    fireEvent.click(await screen.findByRole("button", { name: "Delete notes.md" }));
    click("Delete permanently");
    cleanup();
    mount(<ProjectFileViewerHost projectId="project" level={2} />, client, ["/?artifact=file"]);
    await screen.findByRole("heading", { name: "Design notes" });
    await act(async () => finish());
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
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
    click("Delete file");
    let confirm = await screen.findByRole("button", { name: "Delete permanently" });
    fireEvent.click(
      within(confirm.closest<HTMLElement>('[role="dialog"]')!).getByRole("button", {
        name: "Cancel",
      }),
    );
    expect(writes(state)).toEqual([]);
    click("Delete file");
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

  const savedFileUrl = `${window.location.origin}/v1/projects/project/files/other/content`;
  async function savedLink(
    destination: string,
    surface: "row" | "details" = "row",
    basePath = "/workspace/omnigent",
  ) {
    const state = await serve();
    Object.assign(state.file, {
      type: "link",
      link_url: destination,
      content_type: "application/x.omnigent-link",
    });
    mount(
      <RoutingProvider value={basenamedRouting(basePath)}>
        <ProjectFilesView projectId="project" projectName="Example" level={1} canEdit={false} />
      </RoutingProvider>,
    );
    if (surface === "details") {
      fireEvent.click(await screen.findByRole("button", { name: /Design notes/ }));
      return screen.findByRole("link", { name: /^Open link:/ });
    }
    return screen.findByRole("link", { name: "Open link: Design notes" });
  }

  it.each(["row", "details"] as const)(
    "opens the saved link %s anchor in a viewer tab under the host mount on a plain click",
    async (surface) => {
      const opened = vi.spyOn(window, "open").mockReturnValue(null);
      const link = await savedLink(savedFileUrl, surface);
      expect(link).toHaveAttribute("href", savedFileUrl);
      expect(fireEvent.click(link, { button: 0 })).toBe(false);
      expect(opened).toHaveBeenCalledExactlyOnceWith(
        `${window.location.origin}/workspace/omnigent/projects/project?projectId=project&artifact=other`,
        "_blank",
        "noopener,noreferrer",
      );
    },
  );

  it("opens saved content in the viewer without a base path", async () => {
    const opened = vi.spyOn(window, "open").mockReturnValue(null);
    const link = await savedLink(savedFileUrl, "row", "");
    expect(fireEvent.click(link)).toBe(false);
    expect(opened).toHaveBeenCalledExactlyOnceWith(
      `${window.location.origin}/projects/project?projectId=project&artifact=other`,
      "_blank",
      "noopener,noreferrer",
    );
  });

  it("leaves modified, non-primary and already handled content clicks alone", async () => {
    const opened = vi.spyOn(window, "open").mockReturnValue(null);
    const link = await savedLink(savedFileUrl);
    for (const options of [
      { ctrlKey: true },
      { metaKey: true },
      { shiftKey: true },
      { altKey: true },
      { button: 1 },
    ]) {
      expect(fireEvent.click(link, options)).toBe(true);
    }
    const handled = new MouseEvent("click", { bubbles: true, cancelable: true, button: 0 });
    handled.preventDefault();
    fireEvent(link, handled);
    expect(opened).not.toHaveBeenCalled();
    expect(link).toHaveAttribute("href", savedFileUrl);
  });

  it("keeps native navigation for an ordinary saved link", async () => {
    const opened = vi.spyOn(window, "open").mockReturnValue(null);
    const link = await savedLink("https://example.com/document");
    expect(fireEvent.click(link)).toBe(true);
    expect(opened).not.toHaveBeenCalled();
    expect(link).toHaveAttribute("href", "https://example.com/document");
    expect(link).toHaveAttribute("target", "_blank");
    expect(link).toHaveAttribute("rel", "noopener noreferrer");
  });

  it.each([
    ["https://example.com/doc", 1],
    [savedFileUrl, 1],
    ["javascript:alert(1)", 1],
    ["javascript:alert(1)", 2],
  ] as const)(
    "gates and safely corrects saved links: %s / level %s",
    async (destination, level) => {
      const state = await serve();
      Object.assign(state.file, {
        type: "link",
        link_url:
          destination === savedFileUrl ? `${destination}?${SLICE_KEY_PARAM}=project` : destination,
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
        if (destination === savedFileUrl) {
          const rowLink = await screen.findByRole("link", { name: "Open link: Design notes" });
          expect(rowLink).toHaveAttribute("href", destination);
        }
        fireEvent.click(await screen.findByRole("button", { name: /Design notes/ }));
        await screen.findByText("Keep description");
        expect(screen.queryByRole("button", { name: "Edit link" })).toBeNull();
        expect(screen.queryByRole("button", { name: /Actions for/ })).toBeNull();
        const openLink = screen.queryByRole("link", { name: /Open link/ });
        if (destination.startsWith("javascript:")) expect(openLink).toBeNull();
        else expect(openLink).toHaveAttribute("href", destination);
        expect(state.requests.some((r) => /\/(content|comments)$/.test(r.url.pathname))).toBe(
          false,
        );
      } else {
        fireEvent.pointerDown(
          await screen.findByRole("button", { name: "Actions for Design notes" }),
          { button: 0 },
        );
        fireEvent.click(await screen.findByRole("menuitem", { name: "Rename" }));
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
      await screen.findByRole("button", { name: "Edit link" });
      expect(screen.queryByRole("button", { name: "Edit" })).toBeNull();
      if (refusal === "move") {
        fireEvent.pointerDown(
          await screen.findByRole("button", { name: "Actions for Design notes" }),
          { button: 0 },
        );
        fireEvent.click(await screen.findByRole("menuitem", { name: "Move to" }));
        fill("Move to folder", "archive");
        click("Move");
      } else {
        click("Edit link");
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

  it("renders a project Markdown file over 50,000 characters in Preview", async () => {
    const state = await serve();
    state.content =
      "# Execution design\n\n| Prerequisite | Current evidence |\n|---|---|\n" +
      `| Pipeline access | Read-only |\n\n${"Confirm each item before claiming readiness. ".repeat(1200)}`;
    mount();
    await mode("Preview");
    const preview = within(await screen.findByRole("region", { name: "File preview" }));
    expect(await preview.findByRole("heading", { name: "Execution design" })).toBeVisible();
    expect(preview.getByRole("table")).toBeVisible();
  });

  // The multibyte file is under 256 Ki characters but over 256 KiB of UTF-8.
  it.each([
    ["ASCII", "Confirm each item before claiming readiness. ".repeat(6000)],
    ["multibyte", "确认每一项后再声明就绪。\n".repeat(8000)],
  ])(
    "keeps a project Markdown file over the large-preview size as plain text (%s)",
    async (_, body) => {
      const state = await serve();
      state.content = `# Execution design\n\n${body}`;
      mount();
      await mode("Preview");
      const preview = within(await screen.findByRole("region", { name: "File preview" }));
      expect(await preview.findByText(/^# Execution design/)).toBeVisible();
      expect(preview.queryByRole("heading", { name: "Execution design" })).toBeNull();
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

  // A document capture listener must not steal the Files list's explicit new-tab action.
  it("leaves saved-link external-open navigation to the browser with the viewer closed or open", async () => {
    const state = await serve();
    state.onRequest = (request) =>
      request.url.pathname.endsWith("/files")
        ? json(
            page([
              state.file,
              {
                ...state.file,
                id: "saved",
                type: "link",
                title: "Saved review",
                link_url: `${window.location.origin}/projects/Example?projectId=project&artifact=other&${SLICE_KEY_PARAM}=project`,
              },
            ]),
          )
        : undefined;
    mount(
      <>
        <URLState />
        <ProjectFilesView projectId="project" projectName="Example" canEdit={false} level={2} />
        <ProjectFileViewerHost projectId="project" level={2} />
      </>,
    );
    const external = await screen.findByRole("link", { name: "Open link: Saved review" });
    expect(external).toHaveAttribute(
      "href",
      `${window.location.origin}/projects/Example?projectId=project&artifact=other`,
    );
    expect(external).toHaveAttribute("target", "_blank");
    expect(fireEvent.click(external)).toBe(true);
    expect(screen.getByTestId("url").textContent).toBe("");
    expect(screen.queryByRole("dialog")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Design notes/ }));
    await screen.findByRole("dialog");
    await waitFor(() => expect(screen.getByTestId("url")).toHaveTextContent("artifact=file"));
    expect(fireEvent.click(external)).toBe(true);
    expect(screen.getByTestId("url").textContent).toBe("?artifact=file");
    expect(screen.getAllByRole("dialog")).toHaveLength(1);
  });

  it("opens a legacy keyed viewer URL and replaces only its routing key", async () => {
    const state = await serve();
    const search = "?projectId=project&artifact=other&name=a%20b&name=a%2fb";
    mount(
      <>
        <URLState />
        <ProjectFileViewerHost projectId="project" level={2} />
      </>,
      undefined,
      [`/projects/Example${search}&${SLICE_KEY_PARAM}=project#section`],
    );
    await screen.findByRole("dialog");
    await waitFor(() => expect(screen.getByTestId("url").textContent).toBe(`${search}#section`));
    expect(screen.getByTestId("url")).toHaveAttribute("data-navigation", "REPLACE");
    expect(state.requests.some((request) => request.url.pathname.endsWith("/files/other"))).toBe(
      true,
    );
  });

  // Authored links may already contain the deployment prefix, including absolute same-origin URLs.
  describe.each([
    ["", "", false, "canonical"],
    ["/mount", "", false, "canonical"],
    ["", "/proxy/6767", false, "canonical"],
    ["", "/proxy/6767", false, "prefixed"],
    ["", "/proxy/6767", false, "absolute"],
    ["", "", true, "canonical"],
  ] as const)(
    "routes same-project links in Markdown Preview before the session-file fallback: %s / base %s / bounded %s / target %s",
    (prefix, deploymentBase, bounded, target) => {
      const viewer = () => within(screen.getByTestId("file-viewer"));
      const toolbar = () => viewer().getByTestId("FILESTOOLBAR");
      const preview = () => within(viewer().getByRole("region", { name: "File preview" }));
      const comments = () => within(viewer().getByTestId("comments-panel"));
      const canonical = !prefix && !deploymentBase && !bounded && target === "canonical";
      // Separate opens land in the viewer, not the raw content download.
      const viewerLink = (id: string, query = "") =>
        `${window.location.origin}${deploymentBase}${prefix}/projects/project?projectId=project&artifact=${id}${query}`;

      async function openViewer({ initialComment = "linked", paginate = false } = {}) {
        const state = await serve();
        vi.stubGlobal("__OMNIGENT_BASE_PATH__", deploymentBase);
        userEvent.setup();
        const opened: string[] = [];
        vi.spyOn(window, "open").mockImplementation((url) => {
          opened.push(String(url));
          return null;
        });
        const authoredBase =
          target === "absolute"
            ? `${window.location.origin}${deploymentBase}`
            : target === "prefixed"
              ? deploymentBase
              : "";
        const contentLink = (id: string, query = "") =>
          `${authoredBase}/v1/projects/project/files/${id}/content${query}`;
        state.content = `[External guide](https://example.com/guide)\n\n[Relative notes](notes.txt)\n\n[Related notes](${contentLink("other")})\n\n[Download](${contentLink("other", "?download=1")})\n\n[Same-file review](${contentLink("file", "?comment=target")})\n\n[Session conversation](/c/conversation-id)\n\n[Other project](/projects/Other?projectId=other&artifact=file)\n\n[Protocol-relative guide](//docs.example.test/guide)`;
        if (canonical) {
          state.content += `\n\n[Hosted review](${viewerLink("other", "&comment=a%20b#section")})`;
          const keyedReview = viewerLink(
            "other",
            `&${SLICE_KEY_PARAM}=project&comment=a%20b#section`,
          );
          state.content += `\n\n[Keyed review](${keyedReview})`;
        }
        state.comments = [
          comment,
          { ...comment, id: "target", body: "Target review", status: "addressed" },
          {
            ...comment,
            id: "linked",
            body: "Linked review",
            status: "addressed",
            start_index: 1,
            end_index: 15,
            anchor_content: "External guide",
          },
        ];
        let failContinuation = bounded;
        let paginateComments = paginate;
        let copiedComment = "";
        state.onRequest = (request) => {
          if (request.url.pathname.endsWith("/files/other/content")) {
            const relative = copiedComment
              ? new URL(copiedComment).pathname + new URL(copiedComment).search
              : "";
            return new Response(
              `# Related document\n\n[Copied review](${copiedComment})\n\n[Origin-relative review](${relative})`,
              {
                headers: { "Content-Type": "text/markdown" },
              },
            );
          }
          if (request.url.pathname.endsWith("/files/other/comments")) return json(page([]));
          if (request.method !== "GET" || !request.url.pathname.endsWith("/files/file/comments"))
            return undefined;
          const cursor = request.url.searchParams.get("after");
          if (!paginateComments || state.commentStatus !== 200) return undefined;
          if (cursor === "empty" && !state.comments.some((item) => item.id === "linked"))
            return json(page(state.comments.slice(2)));
          if (cursor === "empty" && failContinuation) {
            failContinuation = false;
            return json({ error: { code: "unavailable", message: "Comments offline" } }, 500);
          }
          if (cursor?.startsWith("page-")) {
            const number = Number(cursor.slice(5));
            return json(
              page(
                number > PROJECT_COMMENT_LINK_MAX_PAGES ? [state.comments[2]] : [],
                `page-${number + 1}`,
              ),
            );
          }
          return json(
            cursor === "linked"
              ? page(bounded ? [] : [state.comments[2]], "page-4")
              : cursor === "empty"
                ? page([], "linked")
                : page(state.comments.slice(0, 2), "empty"),
          );
        };
        paths.length = 0;
        const viewerTree = (
          <RoutingProvider value={basenamedRouting(prefix)}>
            <FileViewerContext.Provider value={navigation}>
              <URLState />
              <ProjectFileViewerHost projectId="project" level={2} />
            </FileViewerContext.Provider>
          </RoutingProvider>
        );
        const client = mount(viewerTree, undefined, [
          `${prefix}/?artifact=file&comment=${initialComment}`,
        ]);
        await screen.findByTestId("file-viewer");
        if (!paginate) {
          const body = initialComment === "target" ? "Target review" : "Linked review";
          await waitFor(() => comments().getByText(body));
        }
        const copyReview = async () => {
          const linkedCard = comments().getByText("Linked review").closest(".rounded-lg")!;
          fireEvent.click(
            within(linkedCard as HTMLElement).getByRole("button", { name: "Copy link to comment" }),
          );
          copiedComment = await navigator.clipboard.readText();
          return copiedComment;
        };
        const expectGuardedLink = async () => {
          fireEvent.click(await preview().findByRole("link", { name: "Related notes" }));
          await waitFor(() => expect(opened.at(-1)).toBe(viewerLink("other")));
          opened.pop();
          expect(screen.getByTestId("url")).toHaveTextContent("artifact=file");
        };
        const stopPagination = () => {
          paginateComments = false;
        };
        return { state, opened, copyReview, viewerTree, client, expectGuardedLink, stopPagination };
      }

      it("preserves native link behavior and opens viewer URLs", async () => {
        const { state, opened } = await openViewer();
        await mode("Preview", toolbar());
        const related = await preview().findByRole("link", { name: "Related notes" });
        // Copied URLs and ordinary links take different renderer and capture paths.
        for (const name of ["Session conversation", "Other project", "Protocol-relative guide"]) {
          expect.soft(preview().queryByRole("link", { name })).not.toBeNull();
        }
        const contentPath = `${deploymentBase}/v1/projects/project/files/other/content`;
        expect
          .soft(related)
          .toHaveAttribute(
            "href",
            target === "absolute" ? `${window.location.origin}${contentPath}` : contentPath,
          );
        expect
          .soft(preview().getByRole("link", { name: "External guide" }))
          .toHaveAttribute("href", "https://example.com/guide");
        expect(fireEvent.click(preview().getByRole("link", { name: "External guide" }))).toBe(
          false,
        );
        expect(opened.pop()).toBe("about:blank");
        // Modifier and download activations keep native browser behavior.
        const viewerUrl = screen.getByTestId("url").textContent;
        const openedBefore = opened.length;
        for (const modifier of ["shiftKey", "altKey", "ctrlKey", "metaKey"]) {
          expect.soft(fireEvent.click(related, { [modifier]: true }), modifier).toBe(true);
        }
        // An absolute URL keeps the shared external-link popup fallback rather than the viewer's.
        const absolute = target === "absolute";
        expect
          .soft(fireEvent.click(preview().getByRole("link", { name: "Download" })))
          .toBe(!absolute);
        // Let a guarded viewer navigation settle before checking that none started.
        await act(async () => {
          await new Promise((resolve) => {
            setTimeout(resolve, 0);
          });
        });
        expect(screen.getByTestId("url").textContent).toBe(viewerUrl);
        expect(state.requests.some((r) => r.url.pathname.endsWith("/files/other"))).toBe(false);
        expect(opened.splice(openedBefore)).toEqual(absolute ? ["about:blank"] : []);
        fireEvent.pointerDown(within(toolbar()).getByRole("button", { name: "File actions" }), {
          button: 0,
        });
        fireEvent.click(
          within(await screen.findByRole("menu")).getByRole("menuitem", {
            name: "Copy link to file",
          }),
        );
        const copied = new URL(await navigator.clipboard.readText());
        expect.soft(copied.pathname).toBe(`${deploymentBase}${prefix}/projects/project`);
        expect(copied.searchParams.get("artifact")).toBe("file");
        expect(copied.searchParams.has(SLICE_KEY_PARAM)).toBe(false);
        fireEvent.click(within(toolbar()).getByRole("button", { name: "Open in new tab" }));
        const openedViewer = new URL(opened.pop()!);
        expect.soft(openedViewer.pathname).toBe(`${deploymentBase}${prefix}/projects/project`);
        expect(openedViewer.searchParams.get("artifact")).toBe("file");
        expect(openedViewer.searchParams.get("full")).toBe("1");
        expect(openedViewer.searchParams.has(SLICE_KEY_PARAM)).toBe(false);
        fireEvent.click(await preview().findByText("Relative notes"));
        expect(paths).toEqual([]);
        expect(screen.getByTestId("url")).toHaveTextContent("comment=linked");
      });

      // Repeating an explicit destination must override a later panel selection without remounting.
      if (canonical) {
        it("reactivates a same-file link after a different panel selection", async () => {
          await openViewer();
          await mode("Preview", toolbar());
          const card = (body: string) => comments().getByText(body).closest(".rounded-lg")!;
          const reactivate = async () =>
            fireEvent.click(await preview().findByRole("link", { name: "Same-file review" }));
          await reactivate();
          await waitFor(() => expect(card("Target review")).toHaveClass("border-primary"));
          fireEvent.click(comments().getByText("Linked review"));
          expect(card("Linked review")).toHaveClass("border-primary");
          expect(screen.getByTestId("url")).toHaveTextContent("comment=target");
          await mode("Preview", toolbar());
          await reactivate();
          await waitFor(() => expect(card("Target review")).toHaveClass("border-primary"));
          expect(paths).toEqual([]);
        });
      }

      it("protects unsent comments and edits during navigation", async () => {
        const { state, opened, viewerTree, client, expectGuardedLink } = await openViewer({
          initialComment: canonical ? "target" : "linked",
        });
        await select(1, 9, toolbar());
        fireEvent.change(comments().getByLabelText("File comment"), {
          target: { value: "Keep the original link excerpt" },
        });
        await mode("Preview", toolbar());
        fireEvent.click(within(toolbar()).getByRole("button", { name: "Hide comments" }));
        fireEvent.click(await preview().findByRole("link", { name: "Same-file review" }));
        expect(await comments().findByText("Target review")).toBeVisible();
        fireEvent.click(comments().getByRole("button", { name: /^Open/ }));
        expect(comments().getByLabelText("File comment")).toHaveValue(
          "Keep the original link excerpt",
        );
        // A different-file link must not unmount an unsent body and its original anchor.
        await expectGuardedLink();
        if (canonical) {
          for (const name of ["Hosted review", "Keyed review"]) {
            fireEvent.click(preview().getByRole("link", { name }));
            expect.soft(opened.pop(), name).toBe(viewerLink("other", "&comment=a%20b#section"));
          }
        }
        expect(comments().getByLabelText("File comment")).toHaveValue(
          "Keep the original link excerpt",
        );
        fireEvent.click(comments().getByRole("button", { name: "Post comment" }));
        await waitFor(() =>
          expect(state.posted[0]).toMatchObject({
            start_index: 1,
            end_index: 9,
            anchor_content: "External",
          }),
        );
        fireEvent.click(comments().getByRole("button", { name: /^Resolved/ }));
        const editable = comments().getByText("Target review").closest(".rounded-lg")!;
        fireEvent.click(
          within(editable as HTMLElement).getByRole("button", { name: "Edit comment" }),
        );
        fireEvent.change(comments().getByLabelText("Edit file comment"), {
          target: { value: "Keep this unsaved review edit" },
        });
        if (canonical) {
          cleanup();
          mount(viewerTree, client, ["/?artifact=file"]);
          await waitFor(() => comments().getByLabelText("File comment"));
        }
        await expectGuardedLink();
        if (canonical) fireEvent.click(comments().getByRole("button", { name: /^Resolved/ }));
        expect(comments().getByLabelText("Edit file comment")).toHaveValue(
          "Keep this unsaved review edit",
        );
        fireEvent.click(await preview().findByRole("link", { name: "Same-file review" }));
        await waitFor(() => expect(opened.at(-1)).toBe(viewerLink("file", "&comment=target")));
        opened.pop();
        expect(comments().getByLabelText("Edit file comment")).toHaveValue(
          "Keep this unsaved review edit",
        );
        if (canonical) {
          fireEvent.keyDown(comments().getByLabelText("Edit file comment"), { key: "Escape" });
          cleanup();
          mount(viewerTree, client, ["/?artifact=file"]);
          fireEvent.click(
            await waitFor(() => comments().getByRole("button", { name: /^Resolved/ })),
          );
          expect(comments().queryByLabelText("Edit file comment")).toBeNull();
          expect(comments().getByText("Target review")).toBeVisible();
        } else fireEvent.click(comments().getByRole("button", { name: "Cancel" }));
        const link = await preview().findByRole("link", { name: "Related notes" });
        fireEvent.click(link);
        await waitFor(() =>
          expect(state.requests.some((r) => r.url.pathname.endsWith("/files/other"))).toBe(true),
        );
        expect(screen.getByTestId("url")).toHaveTextContent("artifact=other");
        expect(
          await waitFor(() => preview().getByRole("heading", { name: "Related document" })),
        ).toBeInTheDocument();
        expect(paths).toEqual([]);
      });

      async function returnToRelated(opened: string[]) {
        const before = opened.length;
        fireEvent.click(await preview().findByRole("link", { name: "Related notes" }));
        expect(opened).toHaveLength(before);
        expect(
          await waitFor(() => preview().getByRole("heading", { name: "Related document" })),
        ).toBeInTheDocument();
        expect(screen.getByTestId("url")).toHaveTextContent("artifact=other");
      }

      const routes = bounded ? ["Load more comments"] : ["Copied review", "Origin-relative review"];
      it.each(routes)("resolves paged comments via %s", async (name) => {
        const { state, opened, copyReview } = await openViewer({ paginate: true });
        const unresolved = "Linked comment could not be resolved.";
        if (bounded) {
          expect(await viewer().findByText(unresolved)).toBeVisible();
          fireEvent.click(comments().getByRole("button", { name: "Retry comments" }));
          await waitFor(() =>
            expect(state.requests.filter((r) => r.url.pathname.endsWith("/comments"))).toHaveLength(
              PROJECT_COMMENT_LINK_MAX_PAGES + 1,
            ),
          );
          expect(await viewer().findByText(unresolved)).toBeVisible();
          fireEvent.click(comments().getByRole("button", { name }));
        }
        expect(await waitFor(() => comments().getByText("Linked review"))).toBeVisible();
        const commentReads = state.requests.filter((r) => r.url.pathname.endsWith("/comments"));
        expect(commentReads.map((r) => r.url.searchParams.get("after"))).toEqual(
          bounded
            ? [
                null,
                "empty",
                "empty",
                "linked",
                ...Array.from(
                  { length: PROJECT_COMMENT_LINK_MAX_PAGES - 2 },
                  (_, i) => `page-${i + 4}`,
                ),
              ]
            : [null, "empty", "linked"],
        );
        expect(commentReads.every((r) => r.url.searchParams.get("limit") === "50")).toBe(true);
        const copiedComment = await copyReview();
        expect(new URL(copiedComment).searchParams.get("comment")).toBe("linked");
        expect(new URL(copiedComment).searchParams.has(SLICE_KEY_PARAM)).toBe(false);
        await mode("Preview", toolbar());
        fireEvent.click(await preview().findByRole("link", { name: "Related notes" }));
        expect(
          await waitFor(() => preview().getByRole("heading", { name: "Related document" })),
        ).toBeInTheDocument();
        if (!bounded) {
          const before = opened.length;
          const permalink = await preview().findByRole("link", { name });
          fireEvent.click(permalink);
          await waitFor(() => expect(screen.getByTestId("url")).toHaveTextContent("artifact=file"));
          expect(screen.getByTestId("url")).toHaveTextContent("comment=linked");
          expect(await waitFor(() => comments().getByText("Linked review"))).toBeVisible();
          expect(comments().getByText("Linked review").closest(".rounded-lg")).toHaveClass(
            "border-primary",
          );
          expect(screen.getAllByRole("dialog")).toHaveLength(1);
          expect(opened).toHaveLength(before);
          await returnToRelated(opened);
        }
        expect(paths).toEqual([]);
      });

      if (canonical) {
        it("protects a linked review edit across remote deletion and restoration", async () => {
          const { state, opened, copyReview, viewerTree, expectGuardedLink, stopPagination } =
            await openViewer({ paginate: true });
          expect(await waitFor(() => comments().getByText("Linked review"))).toBeVisible();
          await copyReview();
          const card = comments().getByText("Linked review").closest(".rounded-lg")!;
          fireEvent.click(
            within(card as HTMLElement).getByRole("button", { name: "Edit comment" }),
          );
          fill("Edit file comment", "Keep after remote deletion");
          cleanup();
          const originalComments = state.comments;
          state.comments = originalComments.filter((item) => item.id !== "linked");
          state.commentStatus = 500;
          mount(viewerTree, undefined, ["/?artifact=file"]);
          const retry = await screen.findByRole("button", { name: "Retry comments" });
          await expectGuardedLink();
          state.commentStatus = 200;
          fireEvent.click(retry);
          const more = await screen.findByRole("button", { name: "Load more comments" });
          await expectGuardedLink();
          fireEvent.click(more);
          await waitFor(() => expect(more).not.toBeInTheDocument());
          await returnToRelated(opened);

          // The next complete response restores the comment. Check the guard with its card unmounted.
          state.comments = originalComments;
          stopPagination();
          fireEvent.click(await preview().findByRole("link", { name: "Copied review" }));
          expect(await screen.findByLabelText("Edit file comment")).toHaveValue(
            "Keep after remote deletion",
          );
          fireEvent.click(comments().getByRole("button", { name: /^Open/ }));
          await expectGuardedLink();
          fireEvent.click(comments().getByRole("button", { name: /^Resolved/ }));
          fill("Edit file comment", "Linked review!");
          fill("Edit file comment", "Linked review");
          await returnToRelated(opened);
          expect(paths).toEqual([]);
        });
      }
    },
  );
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
  it.each([500, 403, 404, "comments-403", "storage"] as const)(
    "retains new and edit drafts across read refusal and Retry: %s",
    async (refusal) => {
      const state = await serve();
      state.comments = [{ ...comment }];
      if (refusal === "storage") {
        const projectId = "cold-project";
        const draftKey = JSON.stringify([OWNER, projectId, "file"]);
        const storageKey = `omnigent:review-drafts:v1:project-file-comments:${encodeURIComponent(draftKey)}`;
        const unseen = {
          edits: { [comment.id]: "Stored edit" },
          editRevisions: { [comment.id]: "stored-revision" },
        };
        // Seed storage without warming this window's revision cache.
        window.sessionStorage.setItem(
          storageKey,
          JSON.stringify({
            v: 1,
            key: draftKey,
            value: { body: "Stored text", selection: null, ...unseen },
          }),
        );
        const nativeRead = Storage.prototype.getItem;
        const refusedRead = vi.spyOn(Storage.prototype, "getItem").mockImplementation(function (
          this: Storage,
          entryKey,
        ) {
          if (entryKey === storageKey) throw new Error("Storage read refused");
          return nativeRead.call(this, entryKey);
        });
        const storedWrite = vi.spyOn(Storage.prototype, "setItem");
        const storedRemoval = vi.spyOn(Storage.prototype, "removeItem");
        mount(view(2, "file", projectId));
        const card = (await screen.findByText(comment.body)).closest<HTMLElement>(".rounded-lg")!;
        fill("File comment", "Pasted text");
        expect
          .soft({
            body: (screen.getByLabelText("File comment") as HTMLTextAreaElement).value,
            storageChanges: [...storedWrite.mock.calls, ...storedRemoval.mock.calls].filter(
              ([entryKey]) => entryKey === storageKey,
            ),
          })
          .toEqual({ body: "Pasted text", storageChanges: [] });
        refusedRead.mockRestore();
        const recovered = readProjectFileDraft(projectId, "file", OWNER);
        expect.soft(recovered).toMatchObject({ body: "Pasted text", ...unseen });
        expect
          .soft(JSON.parse(window.sessionStorage.getItem(storageKey)!).value)
          .toEqual(recovered);
        fill("File comment", "Pasted text continued");
        expect.soft(JSON.parse(window.sessionStorage.getItem(storageKey)!).value).toMatchObject({
          body: "Pasted text continued",
          ...unseen,
        });
        expect(within(card).getByLabelText("Edit file comment")).toHaveValue("Stored edit");
        fill("Edit file comment", "Stored edit continued");
        expect(screen.getByLabelText("Edit file comment")).toHaveValue("Stored edit continued");
        const { edits, editRevisions } = readProjectFileDraft(projectId, "file", OWNER)!;
        expect(edits[comment.id]).toBe("Stored edit continued");
        cleanup();
        vi.resetModules();
        const refreshed = await import("./projectFileDrafts");
        const refusedArea = vi.spyOn(window, "sessionStorage", "get").mockImplementation(() => {
          throw new Error("Storage access refused");
        });
        const body = "Typed after refresh";
        refreshed.updateProjectFileDraft(projectId, "file", { body }, OWNER);
        refusedArea.mockRestore();
        const merged = refreshed.readProjectFileDraft(projectId, "file", OWNER);
        expect(merged).toMatchObject({ body, edits, editRevisions });
        expect(JSON.parse(window.sessionStorage.getItem(storageKey)!).value).toEqual(merged);
        saveProjectFileDraft(projectId, "file", null, OWNER);
        return;
      }
      const commentsRefusal = refusal === "comments-403";
      const status = commentsRefusal ? 403 : refusal;
      const viewer = commentsRefusal ? (
        <ProjectFileViewerHost projectId="project" level={2} />
      ) : undefined;
      const opened = vi.spyOn(window, "open").mockReturnValue(null);
      state.content += "\n\n[Related notes](/v1/projects/project/files/other/content)";
      const client = mount(viewer, undefined, ["/?artifact=file"]);
      await select(0, 7);
      fireEvent.click(await screen.findByRole("button", { name: "Edit comment" }));
      fill("Edit file comment", "Keep edit");
      fill("File comment", "Keep new comment");
      cleanup();
      mount(viewer, client, ["/?artifact=file"]);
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
        mount(viewer, client, ["/?artifact=file"]);
      }
      if (commentsRefusal) state.commentStatus = status;
      else state.metadataStatus = status;
      await client.invalidateQueries({
        queryKey: commentsRefusal ? [...key, "comments"] : key,
        exact: true,
      });
      await screen.findByRole("alert");
      if (status !== 500) expect(screen.queryByLabelText("File comment")).toBeNull();
      state.metadataStatus = 200;
      state.commentStatus = 200;
      click("Retry file");
      expect(await screen.findByLabelText("Edit file comment")).toHaveValue("Keep edit");
      expect(screen.getByLabelText("File comment")).toHaveValue("Keep new comment");
      if (commentsRefusal) {
        click("Cancel");
        await mode("Preview");
        fireEvent.click(await screen.findByRole("link", { name: "Related notes" }));
        await waitFor(() =>
          expect(opened).toHaveBeenCalledWith(
            `${window.location.origin}/projects/project?projectId=project&artifact=other`,
            "_blank",
            expect.any(String),
          ),
        );
        fireEvent.click(screen.getByText("Review this"));
        click("Post comment");
        await waitFor(() =>
          expect(state.posted[0]).toMatchObject({
            start_index: 0,
            end_index: 7,
            anchor_content: "Release",
          }),
        );
      }
      const finish = status === 500 ? holdRequest(state, "DELETE") : null;
      await manage();
      click("Delete file");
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
  const storageKey = `omnigent:review-drafts:v1:project-file-comments:${encodeURIComponent(JSON.stringify([OWNER, "project", "file"]))}`;
  function limitDraftWrites(maxLength: number) {
    const nativeWrite = Storage.prototype.setItem;
    return vi.spyOn(Storage.prototype, "setItem").mockImplementation(function (
      this: Storage,
      entryKey,
      value,
    ) {
      if (entryKey === storageKey && value.length > maxLength)
        throw new Error("Storage write refused");
      nativeWrite.call(this, entryKey, value);
    });
  }

  async function readDraftAfterRefresh() {
    vi.resetModules();
    const refreshed = await import("./projectFileDrafts");
    return refreshed.readProjectFileDraft("project", "file", OWNER);
  }

  it("keeps the saved edit when Escape dismisses an IME candidate", async () => {
    const state = await serve();
    state.comments = [{ ...comment }];
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "Edit comment" }));
    fill("Edit file comment", "漢字");
    fireEvent.keyDown(screen.getByLabelText("Edit file comment"), {
      key: "Escape",
      isComposing: true,
    });
    cleanup();
    expect((await readDraftAfterRefresh())?.edits[comment.id]).toBe("漢字");
  });

  it.each([
    "panel",
    "closed",
    "reopened",
    "reopened-refused",
    "new-body",
    "new-range",
    "unreadable",
    "unwritable",
  ])("acknowledges only its submitted POST revision: %s", async (lifetime) => {
    const draftBody = lifetime === "new-body" ? "Newer" : "First";
    const state = await serve();
    if (["panel", "unreadable", "unwritable"].includes(lifetime)) state.comments = [{ ...comment }];
    state.writeStatus = lifetime === "reopened-refused" ? 403 : 200;
    const finish = holdRequest(state, "POST", "/comments");
    const client = mount();
    if (lifetime === "panel" || lifetime === "unreadable") {
      fireEvent.click(await screen.findByRole("button", { name: "Edit comment" }));
      fill("Edit file comment", "Keep edit after posting");
    }
    await select(0, 7);
    fill("File comment", "First");
    const writeFailure = lifetime === "unwritable" ? limitDraftWrites(0) : null;
    if (lifetime === "unwritable") {
      click("Edit comment");
      fill("Edit file comment", "Keep edit after posting");
    }
    click("Post comment");
    if (lifetime.startsWith("new")) {
      if (lifetime === "new-range") await select(3, 6);
      else {
        state.commentStatus = 403;
        await client.invalidateQueries({ queryKey: [...key, "comments"], exact: true });
        await screen.findByRole("alert");
        state.commentStatus = 200;
        click("Retry file");
        await screen.findByLabelText("File comment");
        fill("File comment", "Newer");
      }
    }
    if (lifetime === "panel") click("Hide comments");
    else if (lifetime !== "new-body") {
      cleanup();
      if (lifetime !== "closed") {
        mount(undefined, client);
        expect(await screen.findByLabelText("File comment")).toHaveValue(draftBody);
      }
    }
    if (lifetime.startsWith("new")) expect(button("Post comment")).toBeEnabled();
    if (lifetime.startsWith("reopened")) {
      const composer = screen.getByLabelText("File comment");
      expect.soft(composer).toHaveAttribute("aria-busy", "true");
      const submit = button(/Post comment|Saving…/);
      expect.soft(submit).toBeDisabled();
      await act(async () => {
        fireEvent.click(submit);
        fireEvent.submit(composer.closest("form")!);
        fireEvent.keyDown(composer, { key: "Enter" });
      });
      expect.soft(writes(state)).toHaveLength(1);
    }
    const nativeRead = Storage.prototype.getItem;
    const refuseRead = function (this: Storage, entryKey: string) {
      if (entryKey === storageKey) throw new Error("Storage read refused");
      return nativeRead.call(this, entryKey);
    };
    let readFailure =
      lifetime === "unreadable"
        ? vi.spyOn(Storage.prototype, "getItem").mockImplementation(refuseRead)
        : null;
    await act(async () => finish());
    await waitFor(() => expect(client.isMutating()).toBe(0));
    if (lifetime === "new-body") {
      expect(readProjectFileDraft("project", "file", OWNER)?.body).toBe("Newer");
    }
    if (lifetime === "new-range") {
      expect(readProjectFileDraft("project", "file", OWNER)).toMatchObject({
        body: "First",
        selection: { start_index: 3, end_index: 6, anchor_content: "eas" },
      });
    }
    if (lifetime === "unreadable") {
      expect.soft(screen.getByLabelText("File comment")).toHaveValue("");
      readFailure?.mockRestore();
      cleanup();
      mount(undefined, client);
      expect.soft(await screen.findByLabelText("File comment")).toHaveValue("");
      readFailure = vi.spyOn(Storage.prototype, "getItem").mockImplementation(refuseRead);
      fill("File comment", "Still typing");
      fill("File comment", "Still typing more");
      expect.soft(screen.getByLabelText("File comment")).toHaveValue("Still typing more");
      fill("Edit file comment", "Keep typing this edit");
      click(/^Resolved/);
      click(/^Open\s*\d*$/);
      expect.soft(screen.getByLabelText("Edit file comment")).toHaveValue("Keep typing this edit");
    }
    readFailure?.mockRestore();
    if (lifetime === "unreadable") {
      expect(JSON.parse(window.sessionStorage.getItem(storageKey)!).value).toMatchObject({
        body: "Still typing more",
        edits: { [comment.id]: "Keep typing this edit" },
      });
    }
    if (lifetime === "unwritable") {
      // A refresh restores only the persisted entry, without this window's memory copy.
      const persisted = JSON.parse(window.sessionStorage.getItem(storageKey) ?? "null")?.value;
      expect
        .soft({
          bodyAfterRefresh: persisted?.body ?? "",
          edit: (screen.getByLabelText("Edit file comment") as HTMLTextAreaElement).value,
        })
        .toEqual({ bodyAfterRefresh: "", edit: "Keep edit after posting" });
      writeFailure?.mockRestore();
    }
    if (lifetime === "closed") mount(undefined, client);
    if (lifetime === "panel") click("Show comments");
    expect(await screen.findByLabelText("File comment")).toHaveValue(
      lifetime === "unreadable"
        ? "Still typing more"
        : lifetime.startsWith("new") || lifetime.endsWith("refused")
          ? draftBody
          : "",
    );
    if (lifetime.startsWith("reopened")) {
      expect(writes(state)).toHaveLength(1);
      if (lifetime === "reopened-refused") {
        expect(button("Post comment")).toBeEnabled();
        expect(screen.getByLabelText("File comment")).not.toHaveAttribute("readonly");
        state.writeStatus = 200;
        click("Post comment");
        await waitFor(() => expect(screen.getByLabelText("File comment")).toHaveValue(""));
        expect(writes(state)).toHaveLength(2);
      }
      expect(state.posted).toHaveLength(1);
      expect(readProjectFileDraft("project", "file", OWNER)).toBeNull();
    }
    if (lifetime === "new-body") {
      click("Post comment");
      await waitFor(() =>
        expect(state.posted[1]).toMatchObject({
          body: "Newer",
          start_index: 0,
          end_index: 7,
          anchor_content: "Release",
        }),
      );
    }
    if (lifetime === "unwritable") {
      fill("Edit file comment", "Saved before quota");
      const quota = limitDraftWrites(0);
      fill("File comment", "Over quota");
      cleanup();
      quota.mockRestore();
      expect(await readDraftAfterRefresh()).toMatchObject({
        body: "",
        edits: { [comment.id]: "Saved before quota" },
      });
    }
    if (lifetime === "unreadable" || lifetime === "unwritable")
      saveProjectFileDraft("project", "file", null, OWNER);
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
  });
  it.each(["hidden", "reopened", "newer", "ABA", "quota"])(
    "acknowledges only its submitted PATCH revision: %s",
    async (lifetime) => {
      const state = await serve();
      state.comments = [{ ...comment }];
      const finish = holdRequest(state, "PATCH", "/comments/comment");
      const client = mount();
      await screen.findByLabelText("File comment");
      const quota = lifetime === "quota" ? limitDraftWrites(1024) : null;
      const savedBody = "Keep new form";
      fill("File comment", savedBody);
      fireEvent.click(await screen.findByRole("button", { name: "Edit comment" }));
      fill("Edit file comment", "Submitted edit");
      const newBody = quota ? "x".repeat(2048) : savedBody;
      if (quota) fill("File comment", newBody);
      click("Save comment");
      if (lifetime === "reopened") {
        await waitFor(() => expect(writes(state)).toHaveLength(1));
        cleanup();
        mount(undefined, client);
        expect(await screen.findByLabelText("Edit file comment")).toHaveValue("Submitted edit");
      } else if (lifetime === "hidden") click("Hide comments");
      else if (lifetime === "newer" || lifetime === "ABA") {
        const input = screen.getByLabelText("Edit file comment");
        fireEvent.change(input, { target: { value: "Newer edit" } });
        if (lifetime === "ABA") fireEvent.change(input, { target: { value: "Submitted edit" } });
      }
      await act(async () => finish());
      await waitFor(() => expect(client.isMutating()).toBe(0));
      if (lifetime === "hidden") click("Show comments");
      expect(screen.getByLabelText("File comment")).toHaveValue(newBody);
      if (lifetime === "hidden" || lifetime === "reopened" || quota)
        await waitFor(() => expect(screen.queryByLabelText("Edit file comment")).toBeNull());
      else
        expect(screen.getByLabelText("Edit file comment")).toHaveValue(
          lifetime === "newer" ? "Newer edit" : "Submitted edit",
        );
      if (quota) {
        cleanup();
        quota.mockRestore();
        const restored = await readDraftAfterRefresh();
        expect(restored?.body).toBe(savedBody);
        expect(restored?.edits).toEqual({});
        saveProjectFileDraft("project", "file", null, OWNER);
      }
    },
  );
});
