// Exercises the panel through the existing project HTTP contracts, without a backend.
import { useState } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { authenticatedFetch } from "@/lib/identity";
import { FactoryProjectMemory } from "./FactoryProjectMemory";

vi.mock("@/lib/identity", () => ({ authenticatedFetch: vi.fn() }));
vi.mock("@/hooks/useViewerId", () => ({ useViewerId: () => "example-viewer" }));

const base = "/v1/projects/example-project/memory";
const sharedPath = "/project/notes";
const rolePath = "/identities/reviewer/checkpoint";
const entryUrl = (path: string) => `${base}/entry?${new URLSearchParams({ path })}`;
// The root page stops before the plans folder, which only its prefix lists; q2 shows only once
// the plans folder loads.
const treeListings: Record<string, string[]> = {
  "/": [sharedPath, rolePath],
  "/project": [sharedPath, "/project/plans/q1"],
  "/project/plans": ["/project/plans/q1", "/project/plans/q2"],
  "/identities": [rolePath, "/identities/lead/plan"],
};

afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

function Panel({
  canEdit,
  canManage,
  selectedPath = null,
}: {
  canEdit: boolean;
  canManage: boolean;
  selectedPath?: string | null;
}) {
  const [path, setPath] = useState(selectedPath);
  return (
    <>
      <output aria-label="Selected memory">{path}</output>
      <FactoryProjectMemory
        projectId="example-project"
        canEdit={canEdit}
        canManage={canManage}
        selectedPath={path}
        onSelectPath={setPath}
        onClose={vi.fn()}
        returnFocusTo={() => null}
      />
    </>
  );
}

function mount(canEdit: boolean, selectedPath: string | null = null, canManage = true) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(
    <QueryClientProvider client={client}>
      <Panel canEdit={canEdit} canManage={canManage} selectedPath={selectedPath} />
    </QueryClientProvider>,
  );
  return { ...view, client };
}

it("lists, filters, pages text search, edits and saves, then retries a partial sequential deletion", async () => {
  const requests: { url: string; method: string; body?: unknown }[] = [];
  const memories = new Map([
    [sharedPath, "Shared note"],
    [rolePath, "Role note"],
  ]);
  let releaseEditRead!: (response: Response) => void;
  let holdEditRead = false;
  let releaseDelete!: (response: Response) => void;
  let failDelete = true;
  let failSave = true;
  vi.mocked(authenticatedFetch).mockImplementation(async (input, init) => {
    const url = new URL(String(input), "https://example.test");
    const body = init?.body ? JSON.parse(String(init.body)) : undefined;
    const method = init?.method ?? "GET";
    requests.push({ url: String(input), method, body });
    if (url.pathname === `${base}/entry`) {
      if (method === "PUT") {
        if (failSave) return Response.json({}, { status: 503 });
        memories.set(body.path, body.text);
        return Response.json(body);
      }
      const path = url.searchParams.get("path")!;
      if (method === "DELETE") {
        if (path === rolePath && failDelete) {
          return new Promise<Response>((resolve) => {
            releaseDelete = resolve;
          });
        }
        if (path === sharedPath && failDelete) return Response.json({}, { status: 503 });
        memories.delete(path);
        return Response.json({ deleted: true });
      }
      if (holdEditRead) {
        return new Promise<Response>((resolve) => {
          releaseEditRead = resolve;
        });
      }
      if (!memories.has(path)) return Response.json({}, { status: 404 });
      return Response.json({ path, text: memories.get(path) });
    }
    if (url.pathname === `${base}/search`) {
      return Response.json({
        hits: body.page_token ? [{ path: sharedPath, snippet: memories.get(sharedPath) }] : [],
        next_page_token: body.page_token ? null : "search-next",
      });
    }
    expect(url.pathname).toBe(`${base}/entries`);
    return Response.json({
      entries: [...memories]
        .filter(([path]) => path.startsWith(url.searchParams.get("path_prefix")!))
        .map(([path, snippet]) => ({ path, snippet })),
      next_page_token: null,
    });
  });
  mount(true);
  fireEvent.click(await screen.findByRole("button", { name: "project" }));
  expect(requests[0]).toEqual({
    url: `${base}/entries?path_prefix=%2F&page_size=50`,
    method: "GET",
  });
  fireEvent.click(await screen.findByRole("button", { name: "notes" }));
  expect(await screen.findByText("Shared note", { selector: "pre" })).toBeVisible();
  expect(requests).toContainEqual({ url: entryUrl(sharedPath), method: "GET" });
  const readsBeforeEdit = requests.filter(
    ({ method, url }) => method === "GET" && url === entryUrl(sharedPath),
  ).length;
  memories.set(sharedPath, "Updated shared note");
  holdEditRead = true;
  fireEvent.click(screen.getByRole("button", { name: `Edit ${sharedPath}` }));
  const editor = within(screen.getByRole("dialog", { name: "Edit memory" }));
  expect(await editor.findByLabelText("Path")).toHaveAttribute("readonly");
  await waitFor(() =>
    expect(
      requests.filter(({ method, url }) => method === "GET" && url === entryUrl(sharedPath)),
    ).toHaveLength(readsBeforeEdit + 1),
  );
  expect(editor.getByText("Loading memory...")).toBeVisible();
  expect(editor.getByLabelText("Text")).toBeDisabled();
  expect(editor.getByRole("button", { name: "Save memory" })).toBeDisabled();
  await act(async () => releaseEditRead(Response.json({}, { status: 503 })));
  expect(await editor.findByRole("alert")).toHaveTextContent("Could not load memory");
  expect(editor.getByLabelText("Text")).toBeDisabled();
  expect(editor.getByRole("button", { name: "Save memory" })).toBeDisabled();
  expect(requests.filter(({ method }) => method === "PUT")).toHaveLength(0);
  holdEditRead = false;
  fireEvent.click(editor.getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(editor.getByLabelText("Text")).toHaveValue("Updated shared note"));
  expect(editor.getByLabelText("Text")).toBeEnabled();
  fireEvent.click(editor.getByRole("button", { name: "Save memory" }));
  expect(await editor.findByRole("alert")).toHaveTextContent("Could not save memory");
  failSave = false;
  fireEvent.click(editor.getByRole("button", { name: "Save memory" }));
  await waitFor(() => expect(screen.queryByRole("dialog", { name: "Edit memory" })).toBeNull());
  expect(requests.filter(({ method }) => method === "PUT")).toEqual(
    Array(2).fill({
      url: `${base}/entry`,
      method: "PUT",
      body: { path: sharedPath, text: "Updated shared note" },
    }),
  );
  expect(await screen.findByText("Updated shared note", { selector: "pre" })).toBeVisible();
  expect(
    requests.filter(({ method, url }) => method === "GET" && url === entryUrl(sharedPath)).length,
  ).toBeGreaterThan(1);
  const search = screen.getByRole("textbox", { name: "Search memories" });
  fireEvent.change(search, { target: { value: "/identities/reviewer/" } });
  await waitFor(() =>
    expect(requests).toContainEqual({
      url: `${base}/entries?path_prefix=%2Fidentities%2Freviewer&page_size=50`,
      method: "GET",
    }),
  );
  expect(await screen.findByRole("button", { name: "checkpoint" })).toBeVisible();
  fireEvent.change(search, { target: { value: "SHARED" } });
  await screen.findByText("No memories on this page.");
  fireEvent.click(screen.getByRole("button", { name: "Next page" }));
  await screen.findByRole("button", { name: sharedPath });
  expect(
    requests.filter(({ method, url }) => method === "POST" && url.endsWith("/search")),
  ).toEqual([
    {
      url: `${base}/search`,
      method: "POST",
      body: { query: "SHARED", path_prefix: "/", limit: 50, page_token: null },
    },
    {
      url: `${base}/search`,
      method: "POST",
      body: { query: "SHARED", path_prefix: "/", limit: 50, page_token: "search-next" },
    },
  ]);
  fireEvent.change(search, { target: { value: "" } });
  fireEvent.click(await screen.findByRole("button", { name: "identities" }));
  fireEvent.click(await screen.findByRole("button", { name: "reviewer" }));
  fireEvent.click(screen.getByRole("checkbox", { name: "Select all shown" }));
  fireEvent.click(screen.getByRole("button", { name: "Delete selected memories" }));
  const confirmation = within(screen.getByRole("dialog", { name: "Delete selected memories?" }));
  fireEvent.click(confirmation.getByRole("button", { name: "Delete memories" }));
  await waitFor(() => expect(releaseDelete).toBeDefined());
  expect(requests.filter(({ method }) => method === "DELETE")).toEqual([
    { url: entryUrl(rolePath), method: "DELETE" },
  ]);
  await act(async () => {
    memories.delete(rolePath);
    releaseDelete(Response.json({ deleted: true }));
  });
  expect(await confirmation.findByRole("status")).toHaveTextContent(
    "1 removed or already absent. 1 could not be deleted",
  );
  failDelete = false;
  fireEvent.click(confirmation.getByRole("button", { name: "Delete memories" }));
  await waitFor(() =>
    expect(screen.queryByRole("dialog", { name: "Delete selected memories?" })).toBeNull(),
  );
  expect(requests.filter(({ method }) => method === "DELETE")).toEqual([
    { url: entryUrl(rolePath), method: "DELETE" },
    { url: entryUrl(sharedPath), method: "DELETE" },
    { url: entryUrl(sharedPath), method: "DELETE" },
  ]);
  expect(await screen.findByText("No memories on this page.")).toBeVisible();
  expect(screen.getByLabelText("Selected memory")).toBeEmptyDOMElement();
  fireEvent.click(screen.getByRole("button", { name: "New memory" }));
  const creator = within(screen.getByRole("dialog", { name: "New memory" }));
  expect(creator.getByLabelText("Path")).not.toHaveAttribute("readonly");
  fireEvent.change(creator.getByLabelText("Path"), { target: { value: "/project/new-note" } });
  fireEvent.change(creator.getByLabelText("Text"), { target: { value: "New note" } });
  const saveButton = creator.getByRole("button", { name: "Save memory" });
  const form = saveButton.closest("form")!;
  expect(
    Array.from(form.querySelectorAll("button")).filter((button) => button.type === "submit"),
  ).toEqual([saveButton]);
  fireEvent.submit(form);
  await waitFor(() => expect(screen.queryByRole("dialog", { name: "New memory" })).toBeNull());
  expect(requests).toContainEqual({
    url: `${base}/entry`,
    method: "PUT",
    body: { path: "/project/new-note", text: "New note" },
  });
  expect(await screen.findByText("New note", { selector: "pre" })).toBeVisible();
  // The open folder rereads its entries, so the new one shows in it.
  expect(await screen.findByRole("button", { name: "new-note" })).toBeVisible();
  const createIndex = requests.findIndex(
    ({ method, body }) =>
      method === "PUT" && (body as { path: string }).path === "/project/new-note",
  );
  expect(requests[createIndex - 1]).toEqual({ url: entryUrl("/project/new-note"), method: "GET" });
});

it("builds folders from paths, loads each opened folder once by prefix, and keeps search flat", async () => {
  const lists: string[] = [];
  let failRoles = true;
  vi.mocked(authenticatedFetch).mockImplementation(async (input) => {
    const url = new URL(String(input), "https://example.test");
    if (url.pathname === `${base}/search`) {
      return Response.json({ hits: [{ path: "/project/plans/q1" }], next_page_token: null });
    }
    const prefix = url.searchParams.get("path_prefix")!;
    lists.push(prefix);
    if (prefix === "/identities" && failRoles) {
      failRoles = false;
      return Response.json({}, { status: 503 });
    }
    return Response.json({
      entries: treeListings[prefix].map((path) => ({ path, snippet: null })),
      next_page_token: prefix === "/" ? "root-next" : null,
    });
  });
  mount(false);
  const project = await screen.findByRole("button", { name: "project" });
  const folders = screen.getAllByRole("button", { expanded: false });
  expect(folders.map((folder) => folder.textContent)).toEqual(["identities", "project"]);
  expect(screen.queryByRole("button", { name: "notes" })).toBeNull();
  fireEvent.click(project);
  expect(screen.getByRole("button", { name: "notes" })).toBeVisible();
  fireEvent.click(await screen.findByRole("button", { name: "plans" }));
  expect(await screen.findByRole("button", { name: "q1" })).toBeVisible();
  fireEvent.click(project);
  fireEvent.click(project);
  expect(screen.getByRole("button", { name: "q1" })).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "identities" }));
  fireEvent.click(await screen.findByRole("button", { name: "Retry loading identities" }));
  expect(await screen.findByRole("button", { name: "lead" })).toBeVisible();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(lists).toEqual(["/", "/project", "/project/plans", "/identities", "/identities"]);
  fireEvent.change(screen.getByRole("textbox", { name: "Search memories" }), {
    target: { value: "plan" },
  });
  expect(await screen.findByRole("button", { name: "/project/plans/q1" })).toBeVisible();
  expect(screen.queryByRole("button", { name: "project" })).toBeNull();
});

/** Lists each prefix, with a later page for those in `paged`, and records deleted paths. */
function serveTree(
  listings: Record<string, string[]>,
  deleted: string[],
  paged: readonly string[] = [],
) {
  vi.mocked(authenticatedFetch).mockImplementation(async (input, init) => {
    const url = new URL(String(input), "https://example.test");
    if (init?.method === "DELETE") {
      deleted.push(url.searchParams.get("path")!);
      return Response.json({ deleted: true });
    }
    const entryPath = url.searchParams.get("path");
    if (entryPath !== null) return Response.json({ path: entryPath, text: "Note" });
    const prefix = url.searchParams.get("path_prefix")!;
    return Response.json({
      entries: listings[prefix].map((path) => ({ path })),
      next_page_token: paged.includes(prefix) ? "later" : null,
    });
  });
}

it("selects all shown rows, including an open folder's loaded entries, but not a closed folder's", async () => {
  const deleted: string[] = [];
  serveTree(treeListings, deleted);
  mount(true);
  fireEvent.click(await screen.findByRole("button", { name: "project" }));
  await screen.findByRole("button", { name: "plans" });
  const selectShown = screen.getByRole("checkbox", { name: "Select all shown" });
  fireEvent.click(selectShown);
  expect(selectShown).toBeChecked();
  expect(screen.getByText("1 selected across pages")).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "plans" }));
  await screen.findByRole("button", { name: "q2" });
  expect(selectShown).not.toBeChecked();
  fireEvent.click(selectShown);
  expect(screen.getByText("3 selected across pages")).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Delete selected memories" }));
  fireEvent.click(screen.getByRole("button", { name: "Delete memories" }));
  await waitFor(() =>
    expect(deleted).toEqual([sharedPath, "/project/plans/q1", "/project/plans/q2"]),
  );
});

const deepPath = `${sharedPath}/deep`;

// The notes memory also names a folder. Listings come in key order, so the root and project
// pages can hold its child while the notes memory itself waits on their later pages.
it.each([
  {
    parentPage: "lacks",
    listings: {
      "/": [deepPath, rolePath],
      "/project": [deepPath],
      "/project/notes": [sharedPath, deepPath],
    },
    paged: ["/", "/project"],
  },
  {
    parentPage: "holds",
    listings: {
      "/": [sharedPath, deepPath, rolePath],
      "/project": [sharedPath, deepPath],
      "/project/notes": [sharedPath, deepPath],
    },
    paged: [],
  },
])(
  "shows and selects a folder's own memory once when the parent page $parentPage it",
  async ({ listings, paged }) => {
    const deleted: string[] = [];
    serveTree(listings, deleted, paged);
    mount(true);
    fireEvent.click(await screen.findByRole("button", { name: "project" }));
    fireEvent.click(await screen.findByRole("button", { name: "notes", expanded: false }));
    await screen.findByRole("checkbox", { name: `Select ${deepPath}` });
    expect(screen.getAllByRole("checkbox", { name: `Select ${sharedPath}` })).toHaveLength(1);
    expect(screen.getAllByRole("checkbox", { name: `Select ${deepPath}` })).toHaveLength(1);
    fireEvent.click(screen.getByRole("checkbox", { name: "Select all shown" }));
    expect(screen.getByText("2 selected across pages")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Delete selected memories" }));
    fireEvent.click(screen.getByRole("button", { name: "Delete memories" }));
    await waitFor(() => expect(deleted).toEqual([deepPath, sharedPath]));
  },
);

it("shows the selected memory even when its list fails", async () => {
  vi.mocked(authenticatedFetch).mockImplementation(async (input) => {
    if (String(input) === entryUrl(sharedPath)) {
      return Response.json({ path: sharedPath, text: "Selected memory content" });
    }
    expect(String(input)).toBe(`${base}/entries?path_prefix=%2F&page_size=50`);
    return Response.json({}, { status: 503 });
  });
  mount(true, sharedPath);
  expect(await screen.findByRole("alert")).toHaveTextContent("Could not load memories.");
  expect(screen.getByRole("button", { name: "Retry loading memories" })).toBeVisible();
  expect(await screen.findByText("Selected memory content", { selector: "pre" })).toBeVisible();
});

it.each([200, 403, 503, "network"] as const)(
  "does not create when the path check returns %s",
  async (result) => {
    let releaseCheck!: (response: Response) => void;
    vi.mocked(authenticatedFetch).mockImplementation(async (input, init) => {
      if (String(input) === entryUrl(sharedPath)) {
        if (result === "network") throw new TypeError("Network unavailable");
        return new Promise<Response>((resolve) => {
          releaseCheck = resolve;
        });
      }
      if (init?.method === "PUT") return Response.json({});
      expect(String(input)).toBe(`${base}/entries?path_prefix=%2F&page_size=50`);
      return Response.json({ entries: [], next_page_token: null });
    });
    mount(true);
    fireEvent.click(screen.getByRole("button", { name: "New memory" }));
    const creator = within(screen.getByRole("dialog", { name: "New memory" }));
    fireEvent.change(creator.getByLabelText("Path"), { target: { value: sharedPath } });
    fireEvent.change(creator.getByLabelText("Text"), { target: { value: "Replacement" } });
    const saveButton = creator.getByRole("button", { name: "Save memory" });
    fireEvent.click(saveButton);
    if (result !== "network") {
      await waitFor(() => expect(releaseCheck).toBeDefined());
      expect(saveButton).toBeDisabled();
      await act(async () => {
        releaseCheck(
          Response.json({ path: sharedPath, text: "Existing note" }, { status: result }),
        );
      });
    }
    expect(await creator.findByRole("alert")).toHaveTextContent(
      result === 200
        ? "A memory already exists at this path. Open it and choose Edit to change it."
        : "Could not save memory",
    );
    expect(creator.getByLabelText("Text")).toHaveValue("Replacement");
    expect(
      vi.mocked(authenticatedFetch).mock.calls.some(([, init]) => init?.method === "PUT"),
    ).toBe(false);
  },
);

it.each([false, true])("keeps personal controls out and respects canEdit=%s", async (canEdit) => {
  vi.mocked(authenticatedFetch).mockImplementation(async (input) => {
    if (String(input) === entryUrl(sharedPath))
      return Response.json({ path: sharedPath, text: "Full memory" });
    expect(String(input)).toBe(`${base}/entries?path_prefix=%2F&page_size=50`);
    return Response.json({
      entries: [{ path: sharedPath, snippet: "Snippet" }],
      next_page_token: null,
    });
  });
  mount(canEdit, sharedPath);
  expect(await screen.findByText("Full memory")).toBeVisible();
  expect(screen.getByRole("heading", { name: sharedPath })).toHaveFocus();
  expect(screen.getByRole("textbox", { name: "Search memories" })).toBeVisible();
  expect(screen.queryAllByRole("checkbox")).toHaveLength(canEdit ? 1 : 0);
  expect(screen.queryByRole("button", { name: `Edit ${sharedPath}` }) !== null).toBe(canEdit);
  expect(screen.queryByRole("button", { name: "Delete selected memories" }) !== null).toBe(canEdit);
  expect(screen.queryByRole("button", { name: "New memory" }) !== null).toBe(canEdit);
  expect(screen.queryByRole("switch")).toBeNull();
  expect(screen.queryByText(/import-memory/)).toBeNull();
});

it.each([
  { path: rolePath, canManage: false, editable: false },
  { path: sharedPath, canManage: false, editable: true },
  { path: rolePath, canManage: true, editable: true },
])(
  "gates entry controls for $path with canManage=$canManage",
  async ({ path, canManage, editable }) => {
    vi.mocked(authenticatedFetch).mockImplementation(async (input) => {
      const url = new URL(String(input), "https://example.test");
      if (url.pathname === `${base}/entry`) return Response.json({ path, text: "Saved note" });
      return Response.json({ entries: [{ path }], next_page_token: null });
    });
    mount(true, path, canManage);
    expect(await screen.findByText("Saved note", { selector: "pre" })).toBeVisible();
    expect(screen.queryByRole("button", { name: `Edit ${path}` }) !== null).toBe(editable);
    const parts = path.split("/").filter(Boolean);
    for (const name of parts.slice(0, -1)) {
      // oxlint-disable-next-line no-await-in-loop -- child folders need their parent opened first.
      fireEvent.click(await screen.findByRole("button", { name, expanded: false }));
    }
    expect(screen.queryByRole("checkbox", { name: `Select ${path}` }) !== null).toBe(editable);
    const selectShown = screen.getByRole("checkbox", { name: "Select all shown" });
    expect(selectShown).toHaveProperty("disabled", !editable);
    if (editable) fireEvent.click(selectShown);
    expect(screen.getByRole("button", { name: "Delete selected memories" })).toHaveProperty(
      "disabled",
      !editable,
    );
  },
);

it("limits new entries and bulk deletion to writable paths", async () => {
  const deleted: string[] = [];
  serveTree({ ...treeListings, "/identities/reviewer": [rolePath] }, deleted);
  const { client, rerender } = mount(true, rolePath);
  const manage = (canManage: boolean) =>
    rerender(
      <QueryClientProvider client={client}>
        <Panel canEdit canManage={canManage} selectedPath={rolePath} />
      </QueryClientProvider>,
    );
  fireEvent.click(await screen.findByRole("button", { name: "project" }));
  fireEvent.click(await screen.findByRole("button", { name: "identities" }));
  fireEvent.click(await screen.findByRole("button", { name: "reviewer" }));
  expect(await screen.findByRole("button", { name: "checkpoint" })).toBeVisible();
  fireEvent.click(screen.getByRole("checkbox", { name: "Select all shown" }));
  expect(screen.getByText("2 selected across pages")).toBeVisible();
  // Manager access ends while the dialog is open, so only the shared entry is deleted.
  manage(false);
  expect(screen.queryByRole("checkbox", { name: `Select ${rolePath}` })).toBeNull();
  expect(screen.getByText("1 selected across pages")).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Delete selected memories" }));
  fireEvent.click(screen.getByRole("button", { name: "Delete memories" }));
  expect(await screen.findByText("1 removed or already absent.")).toBeVisible();
  expect(deleted).toEqual([sharedPath]);
  // The role entry was never sent, so it stays selected and open.
  expect(screen.getByLabelText("Selected memory")).toHaveTextContent(rolePath);
  expect(screen.getByRole("heading", { name: rolePath })).toBeVisible();
  manage(true);
  expect(screen.getByRole("checkbox", { name: `Select ${rolePath}` })).toBeChecked();
  expect(screen.getByText("1 selected across pages")).toBeVisible();
  manage(false);
  const memories = new Map([[rolePath, "Role note"]]);
  vi.mocked(authenticatedFetch).mockImplementation(async (input, init) => {
    const url = new URL(String(input), "https://example.test");
    if (init?.method === "PUT") {
      const { path, text } = JSON.parse(String(init.body));
      memories.set(path, text);
      return Response.json({ path, text });
    }
    const path = url.searchParams.get("path")!;
    return memories.has(path)
      ? Response.json({ path, text: memories.get(path) })
      : Response.json({}, { status: 404 });
  });
  fireEvent.click(screen.getByRole("button", { name: "New memory" }));
  const creator = within(screen.getByRole("dialog", { name: "New memory" }));
  const save = creator.getByRole("button", { name: "Save memory" });
  for (const path of ["/identities", "/identities/reviewer", rolePath]) {
    fireEvent.change(creator.getByLabelText("Path"), { target: { value: path } });
    expect(save).toBeDisabled();
    // oxlint-disable-next-line no-await-in-loop -- a submission must settle before its path changes.
    await act(async () => fireEvent.submit(save.closest("form")!));
  }
  fireEvent.change(creator.getByLabelText("Path"), { target: { value: "/project/new-note" } });
  expect(save).toBeEnabled();
  expect([...memories]).toEqual([[rolePath, "Role note"]]);
});
