// Shared real-viewer and HTTP fixtures; faults and assertions stay in each journey.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, vi } from "vitest";
import type { Editor } from "@tiptap/core";
import type { ReactNode } from "react";
import { resolveIdentity } from "@/lib/identity";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { setOmnigentHostConfig } from "@/lib/host";
import { SidebarDataProvider } from "@/hooks/useSidebarData";
import { type ProjectFile, factoryKeys } from "@/lib/factoryApi";
import { ProjectFileViewer } from "./ProjectFileViewer";

export const OWNER = "owner@example.test";
export const base = "/v1/projects/project";
export const key = factoryKeys.file("project", "file");
export const file: ProjectFile = {
  id: "file",
  revision: "first",
  filename: "notes.md",
  title: "Design notes",
  description: "",
  kind: "upload",
  content_type: "text/markdown",
  bytes: 32,
  folder: "",
  ticket_id: null,
  session_id: null,
  user_id: OWNER,
  created_at: 0,
  url: `${base}/files/file/content`,
};
export const comment = {
  id: "comment",
  conversation_id: "scope",
  path: "file",
  start_index: 8,
  end_index: 17,
  anchor_content: "checklist" as string | null,
  body: "Review this",
  status: "draft",
  created_by: OWNER,
  created_at: 0,
  updated_at: 0,
};
export const page = (data: unknown[], next_cursor: string | null = null) => ({ data, next_cursor });
export const json = (value: unknown, status = 200) =>
  new Response(JSON.stringify(value), {
    status,
    headers: { "Content-Type": "application/json" },
  });
export interface RequestRow {
  url: URL;
  method: string;
  headers: Headers;
  body: BodyInit | null | undefined;
}
export async function serve(owner: string | null = OWNER) {
  const state = {
    file: { ...file },
    content: "Release checklist before publishing" as string | Uint8Array,
    comments: [] as (typeof comment)[],
    requests: [] as RequestRow[],
    posted: [] as Record<string, unknown>[],
    metadataStatus: 200,
    contentStatus: 200,
    commentStatus: 200,
    writeStatus: 200,
    originStatus: 200,
    deleted: false,
    savedName: "",
    onRequest: undefined as
      ((row: RequestRow) => Response | undefined | Promise<Response | undefined>) | undefined,
  };
  vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
    const row = {
      url: new URL(String(input), "http://localhost"),
      method: init?.method ?? "GET",
      headers: new Headers(init?.headers),
      body: init?.body,
    };
    state.requests.push(row);
    const overridden = await state.onRequest?.(row);
    if (overridden) return overridden;
    const path = row.url.pathname;
    const failure = (status: number) =>
      json(
        { error: { code: status === 404 ? "not_found" : "forbidden", message: "Request refused" } },
        status,
      );
    if (path === "/v1/me") return json({ user_id: owner });
    if (path.endsWith("/content"))
      return state.contentStatus === 200
        ? new Response(
            typeof state.content === "string" ? state.content : new Uint8Array(state.content),
            { headers: { "Content-Type": state.file.content_type } },
          )
        : failure(state.contentStatus);
    if (path.endsWith("/comments")) {
      if (row.method === "POST") {
        if (state.writeStatus !== 200) return failure(state.writeStatus);
        const posted = JSON.parse(String(row.body));
        state.posted.push(posted);
        const created = { ...comment, ...posted, id: `created-${state.posted.length}` };
        state.comments.push(created);
        return json(created);
      }
      return state.commentStatus === 200
        ? json(page(state.comments))
        : failure(state.commentStatus);
    }
    if (path.includes("/comments/")) {
      const id = path.split("/").at(-1)!;
      if (state.writeStatus !== 200) return failure(state.writeStatus);
      if (row.method === "DELETE") {
        state.comments = state.comments.filter((c) => c.id !== id);
        return json({});
      }
      const current = state.comments.find((c) => c.id === id)!;
      Object.assign(current, JSON.parse(String(row.body)));
      return json(current);
    }
    if (path.endsWith("/files/file") || /\/files\/other$/.test(path)) {
      if (row.method === "DELETE") {
        state.deleted = true;
        return json({});
      }
      if (row.method === "PATCH") Object.assign(state.file, JSON.parse(String(row.body)));
      return state.metadataStatus === 200
        ? json({ ...state.file, id: path.split("/").at(-1)!, url: `${path}/content` })
        : failure(state.metadataStatus);
    }
    if (path.endsWith("/files") && row.method === "POST") {
      if (state.writeStatus !== 200) return failure(state.writeStatus);
      const upload = (row.body as FormData).get("file") as File;
      if (!upload.size && (row.body as FormData).get("replace_id") !== state.file.id)
        return failure(400);
      state.savedName = upload.name;
      state.content = await upload.text();
      return json(state.file);
    }
    if (path.endsWith("/files"))
      return state.originStatus === 200
        ? json(page(state.deleted ? [] : [state.file]))
        : failure(state.originStatus);
    if (path.endsWith("/folders"))
      return state.originStatus === 200
        ? json(page([{ path: "design/research", created_at: 0 }]))
        : failure(state.originStatus);
    if (path.endsWith("/attachments"))
      return state.originStatus === 200
        ? json(
            page([
              { event_id: "event", position: 1, output: { file_id: "file" }, file: state.file },
            ]),
          )
        : failure(state.originStatus);
    return json(page([]));
  });
  setOmnigentHostConfig({ fetcher: globalThis.fetch });
  await resolveIdentity();
  return state;
}
export const view = (level = 2, fileId = "file", projectId = "project") => (
  <ProjectFileViewer
    projectId={projectId}
    fileId={fileId}
    level={level}
    onClose={() => {}}
    onDeleted={() => {}}
  />
);
export function mount(
  ui?: ReactNode,
  client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  }),
  entries = ["/"],
) {
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={entries}>
        <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, factory_available: true }}>
          <SidebarDataProvider identityReady={false}>{ui ?? view()}</SidebarDataProvider>
        </CapabilitiesProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return client;
}
export async function mode(name: string, container = document.body) {
  const button = await within(container).findByRole("button", { name: /View mode:/ });
  if (button.getAttribute("aria-label") === `View mode: ${name}`) return;
  fireEvent.pointerDown(button, { button: 0, ctrlKey: false });
  fireEvent.click(await screen.findByRole("menuitem", { name }));
}
export function editor(): Editor {
  return (screen.getByRole("dialog").querySelector(".tiptap") as HTMLElement & { editor: Editor })
    .editor;
}
export async function edit(text = "Retain my edit. ") {
  await waitFor(() => {
    if (!screen.getByRole("dialog").querySelector(".tiptap")) throw new Error("Editor not loaded");
  });
  const current = editor();
  act(() => {
    current.commands.focus("end", { scrollIntoView: false });
  });
  await waitFor(() => {
    if (!current.isFocused) throw new Error("Editor not focused");
  });
  act(() => {
    current.commands.insertContentAt(1, text);
  });
  await screen.findByText(/Unsaved changes/);
  return current;
}
export async function select(start: number, end: number, toolbar?: HTMLElement) {
  await mode("Source", toolbar);
  const line = await waitFor(() => {
    const found = screen.getByRole("dialog").querySelector('[data-line="1"]');
    if (!found) throw new Error("Source not loaded");
    return found;
  });
  const point = (offset: number): [Node, number] => {
    const walker = document.createTreeWalker(line, NodeFilter.SHOW_TEXT);
    let remaining = offset;
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      if (remaining <= node.textContent!.length) return [node, remaining];
      remaining -= node.textContent!.length;
    }
    throw new Error("Selection exceeds source line");
  };
  const range = document.createRange();
  range.setStart(...point(start));
  range.setEnd(...point(end));
  window.getSelection()!.removeAllRanges();
  window.getSelection()!.addRange(range);
  fireEvent.mouseUp(line);
  fireEvent.click(await screen.findByRole("button", { name: "Add comment" }));
}
export async function manage() {
  fireEvent.pointerDown(await screen.findByRole("button", { name: "File actions" }), {
    button: 0,
    ctrlKey: false,
  });
  fireEvent.click(await screen.findByRole("menuitem", { name: "Manage file…" }));
  return screen.findByLabelText("Move to folder");
}
export const writes = (state: Awaited<ReturnType<typeof serve>>) =>
  state.requests.filter((r) => r.method !== "GET");
beforeEach(() => {
  window.sessionStorage.clear();
  window.localStorage.removeItem("omnigent:open-links-in-app");
  window.localStorage.removeItem("omnigent:file-view-preferences");
  window.history.replaceState({ idx: 0 }, "", "/");
  Object.defineProperty(Range.prototype, "getClientRects", {
    configurable: true,
    value: () => [],
  });
  Object.defineProperty(Range.prototype, "getBoundingClientRect", {
    configurable: true,
    value: () => new DOMRect(0, 0, 50, 20),
  });
});
afterEach(() => {
  cleanup();
  window.getSelection()?.removeAllRanges();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

export function holdRequest(state: Awaited<ReturnType<typeof serve>>, method: string, suffix = "") {
  let finish!: () => void;
  const pending = new Promise<void>((resolve) => {
    finish = resolve;
  });
  state.onRequest = async (r) => {
    if (r.method === method && r.url.pathname.endsWith(suffix)) await pending;
    return undefined;
  };
  return finish;
}
