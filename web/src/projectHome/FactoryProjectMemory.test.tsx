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

afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

function Panel({
  canEdit,
  selectedPath = null,
}: {
  canEdit: boolean;
  selectedPath?: string | null;
}) {
  const [path, setPath] = useState(selectedPath);
  return (
    <>
      <output aria-label="Selected memory">{path}</output>
      <FactoryProjectMemory
        projectId="example-project"
        canEdit={canEdit}
        selectedPath={path}
        onSelectPath={setPath}
        focusOnOpen
        onClose={vi.fn()}
      />
    </>
  );
}

function mount(canEdit: boolean, selectedPath: string | null = null) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(
    <QueryClientProvider client={client}>
      <Panel canEdit={canEdit} selectedPath={selectedPath} />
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
  await screen.findByText(sharedPath);
  expect(requests[0]).toEqual({
    url: `${base}/entries?path_prefix=%2F&page_size=50`,
    method: "GET",
  });
  const paths = screen.getAllByText(/^(\/project\/notes|\/identities\/reviewer\/checkpoint)$/);
  expect(paths.map((element) => element.textContent)).toEqual([rolePath, sharedPath]);
  fireEvent.click(
    within(paths[1].closest("[data-memory-row]")!).getByRole("button", { name: "View memory" }),
  );
  expect(await screen.findByText("Shared note", { selector: "pre" })).toBeVisible();
  expect(requests).toContainEqual({ url: entryUrl(sharedPath), method: "GET" });
  const search = screen.getByRole("textbox", { name: "Search memories" });
  fireEvent.change(search, { target: { value: "/identities/reviewer" } });
  await waitFor(() =>
    expect(requests).toContainEqual({
      url: `${base}/entries?path_prefix=%2Fidentities%2Freviewer&page_size=50`,
      method: "GET",
    }),
  );
  fireEvent.change(search, { target: { value: "SHARED" } });
  await screen.findByText("No memories on this page.");
  fireEvent.click(screen.getByRole("button", { name: "Next page" }));
  await screen.findByRole("button", { name: `Edit ${sharedPath}` });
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
  fireEvent.click(screen.getByRole("button", { name: `Edit ${sharedPath}` }));
  const editor = within(screen.getByRole("dialog", { name: "Edit memory" }));
  expect(await editor.findByLabelText("Path")).toHaveAttribute("readonly");
  await waitFor(() => expect(editor.getByLabelText("Text")).toHaveValue("Shared note"));
  fireEvent.change(editor.getByLabelText("Text"), { target: { value: "Updated shared note" } });
  fireEvent.click(editor.getByRole("button", { name: "Save memory" }));
  expect(await editor.findByRole("alert")).toHaveTextContent("Could not save memory");
  failSave = false;
  fireEvent.click(editor.getByRole("button", { name: "Save memory" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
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
  fireEvent.change(search, { target: { value: "" } });
  await screen.findByText(rolePath);
  fireEvent.click(screen.getByRole("checkbox", { name: "Select all on this page" }));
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
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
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
  fireEvent.click(creator.getByRole("button", { name: "Save memory" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(requests).toContainEqual({
    url: `${base}/entry`,
    method: "PUT",
    body: { path: "/project/new-note", text: "New note" },
  });
  expect(await screen.findByText("New note", { selector: "pre" })).toBeVisible();
});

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
  expect(screen.queryAllByRole("checkbox")).toHaveLength(canEdit ? 2 : 0);
  expect(screen.queryByRole("button", { name: `Edit ${sharedPath}` }) !== null).toBe(canEdit);
  expect(screen.queryByRole("button", { name: "Delete selected memories" }) !== null).toBe(canEdit);
  expect(screen.queryByRole("switch")).toBeNull();
  expect(screen.queryByText(/import-memory/)).toBeNull();
});
