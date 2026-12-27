// Covers managed memory availability, browsing, deletion, and preference controls.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { authenticatedFetch } from "@/lib/identity";
import { ManagedMemorySettingsGroup } from "./ManagedMemorySettingsGroup";

// Network and identity are supplied by the host, outside this component.
vi.mock("@/lib/identity", () => ({ authenticatedFetch: vi.fn() }));
vi.mock("@/hooks/useViewerId", () => ({ useViewerId: () => "alice" }));

afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

function mount(
  enabled: boolean | "loading",
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } }),
  searchAvailable = false,
) {
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <CapabilitiesProvider
          info={
            enabled === "loading"
              ? "loading"
              : { ...FALLBACK_SERVER_INFO, memory: enabled, memory_search: searchAvailable }
          }
        >
          <ManagedMemorySettingsGroup />
        </CapabilitiesProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

it("fetches only while memory is available and hides the page on a flag change", async () => {
  vi.mocked(authenticatedFetch).mockImplementation(async (input) =>
    String(input) === "/v1/settings/managed-memory"
      ? Response.json({ enabled: true })
      : Response.json({ entries: [{ path: "saved", description: null }], next_page_token: null }),
  );
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const content = (memory: boolean | undefined | "loading") => (
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <CapabilitiesProvider
          info={memory === "loading" ? "loading" : { ...FALLBACK_SERVER_INFO, memory }}
        >
          <ManagedMemorySettingsGroup />
        </CapabilitiesProvider>
      </MemoryRouter>
    </QueryClientProvider>
  );
  const view = render(content("loading"));
  expect(screen.queryByRole("switch", { name: "Use managed memory" })).toBeNull();
  expect(authenticatedFetch).not.toHaveBeenCalled();
  view.rerender(content(undefined));
  expect(screen.queryByText("Managed memory")).toBeNull();
  expect(authenticatedFetch).not.toHaveBeenCalled();
  view.rerender(content(false));
  expect(authenticatedFetch).not.toHaveBeenCalled();
  expect(screen.queryByText("Managed memory")).toBeNull();

  view.rerender(content(true));
  expect(await screen.findByText("saved")).toBeVisible();
  expect(authenticatedFetch).toHaveBeenCalledTimes(2);
  view.rerender(content(false));
  expect(screen.queryByText("Managed memory")).toBeNull();
  expect(authenticatedFetch).toHaveBeenCalledTimes(2);
});

it("limits concurrent deletions and stops scheduling them after unmount", async () => {
  let started = 0;
  let completed = 0;
  let release!: () => void;
  const released = new Promise<void>((resolve) => {
    release = resolve;
  });
  vi.mocked(authenticatedFetch).mockImplementation(async (input, init) => {
    if (String(input) === "/v1/settings/managed-memory") return Response.json({ enabled: true });
    if (String(input) === "/v1/memory/entries:batchDelete") {
      return Response.json({ detail: "Not Found" }, { status: 404 });
    }
    if (init?.method === "DELETE") {
      started++;
      await released;
      completed++;
      return Response.json({ deleted: true });
    }
    return Response.json({
      entries: Array.from({ length: 7 }, (_, i) => ({ path: `item-${i}`, description: null })),
      next_page_token: null,
    });
  });
  const view = mount(true);
  await screen.findByText("item-0");
  fireEvent.click(screen.getByRole("checkbox", { name: "Select all on this page" }));
  fireEvent.click(screen.getByRole("button", { name: "Delete selected memories" }));
  fireEvent.click(screen.getByRole("button", { name: "Delete memories" }));
  await waitFor(() => expect(started).toBe(4));
  view.unmount();
  release();
  await waitFor(() => expect(completed).toBe(4));
  expect(started).toBe(4);
});

it("falls back for the legacy SPA missing-route response", async () => {
  vi.mocked(authenticatedFetch).mockImplementation(async (input, init) => {
    if (String(input) === "/v1/settings/managed-memory") return Response.json({ enabled: true });
    if (init?.method === "POST") {
      return Response.json({ error: { code: "not_found", message: "Not found" } }, { status: 404 });
    }
    if (init?.method === "DELETE") return Response.json({ deleted: true });
    return Response.json({
      entries: [{ path: "/saved", description: null }],
      next_page_token: null,
    });
  });
  mount(true);
  await screen.findByRole("button", { name: "saved" });
  fireEvent.click(screen.getByRole("checkbox", { name: "Select /saved" }));
  fireEvent.click(screen.getByRole("button", { name: "Delete selected memories" }));
  fireEvent.click(screen.getByRole("button", { name: "Delete memories" }));

  expect(await screen.findByText("1 removed or already absent.")).toBeVisible();
  expect(
    vi.mocked(authenticatedFetch).mock.calls.filter(([, init]) => init?.method === "POST"),
  ).toHaveLength(1);
  expect(
    vi.mocked(authenticatedFetch).mock.calls.filter(([, init]) => init?.method === "DELETE"),
  ).toHaveLength(1);
});

it("navigates 25-entry pages and preserves selections across pages", async () => {
  const entries = Array.from({ length: 30 }, (_, index) => ({
    path: `memory-${String(index).padStart(3, "0")}`,
    description: `Description ${index}`,
  }));
  vi.mocked(authenticatedFetch).mockImplementation(async (input) => {
    const url = new URL(String(input), "https://example.test");
    if (url.pathname === "/v1/settings/managed-memory") {
      return Response.json({ enabled: true });
    }
    expect(url.searchParams.get("page_size")).toBe("25");
    const start = url.searchParams.has("page_token") ? 25 : 0;
    return Response.json({
      entries: entries.slice(start, start + 25),
      next_page_token: start === 0 ? "next" : null,
    });
  });
  mount(true);
  expect(await screen.findByText("memory-000")).toBeVisible();
  expect(screen.getByText("memory-024")).toBeVisible();
  expect(screen.getByRole("button", { name: "Previous page" })).toBeDisabled();
  fireEvent.click(screen.getByRole("checkbox", { name: "Select memory-000" }));
  fireEvent.click(screen.getByRole("button", { name: "Next page" }));
  expect(await screen.findByText("memory-029")).toBeVisible();
  expect(screen.getByRole("button", { name: "Next page" })).toBeDisabled();
  fireEvent.click(screen.getByRole("checkbox", { name: "Select memory-029" }));
  expect(screen.getByText("2 selected across pages")).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Previous page" }));
  expect(await screen.findByText("memory-000")).toBeVisible();
  expect(screen.getByRole("checkbox", { name: "Select memory-000" })).toBeChecked();
  expect(screen.getByRole("button", { name: "Delete selected memories" })).toBeEnabled();
});

it("filters by path prefix, resets pagination, and keeps selections", async () => {
  const requests: URL[] = [];
  vi.mocked(authenticatedFetch).mockImplementation(async (input) => {
    const url = new URL(String(input), "https://example.test");
    if (url.pathname === "/v1/settings/managed-memory") return Response.json({ enabled: true });
    requests.push(url);
    const prefix = url.searchParams.get("prefix");
    const nextPage = url.searchParams.has("page_token");
    return Response.json({
      entries: [
        {
          path: prefix ? (nextPage ? "/projects/next" : "/projects/note") : "/other",
          description: null,
        },
      ],
      next_page_token: nextPage ? null : "next",
    });
  });
  mount(true);
  await screen.findByRole("button", { name: "other" });
  fireEvent.click(screen.getByRole("checkbox", { name: "Select /other" }));
  fireEvent.click(screen.getByRole("button", { name: "Next page" }));
  await waitFor(() => expect(requests.at(-1)?.searchParams.get("page_token")).toBe("next"));
  fireEvent.change(screen.getByLabelText("Path prefix"), { target: { value: "/projects" } });
  fireEvent.click(screen.getByRole("button", { name: "Filter" }));
  await screen.findByRole("button", { name: "note" });
  expect(requests.at(-1)?.searchParams.get("prefix")).toBe("/projects");
  expect(requests.at(-1)?.searchParams.has("page_token")).toBe(false);
  expect(screen.getByText("1 selected across pages")).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Next page" }));
  await screen.findByRole("button", { name: "next" });
  fireEvent.change(screen.getByLabelText("Path prefix"), { target: { value: "" } });
  await screen.findByRole("button", { name: "other" });
  expect(screen.getByRole("checkbox", { name: "Select /other" })).toBeChecked();
  expect(screen.getByRole("button", { name: "Previous page" })).toBeDisabled();
  await waitFor(() => {
    expect(requests.at(-1)?.searchParams.has("prefix")).toBe(false);
    expect(requests.at(-1)?.searchParams.has("page_token")).toBe(false);
  });
});

it("debounces search, discards stale results, and returns to paged browsing", async () => {
  let finishOld!: (response: Response) => void;
  const requests: string[] = [];
  vi.mocked(authenticatedFetch).mockImplementation(async (input, init) => {
    const url = new URL(String(input), "https://example.test");
    if (url.pathname === "/v1/settings/managed-memory") return Response.json({ enabled: true });
    if (url.pathname === "/v1/memory/search") {
      const body = JSON.parse(String(init?.body)) as { query: string; limit: number };
      expect(body.limit).toBe(25);
      requests.push(body.query);
      if (body.query === "old") {
        return new Promise<Response>((resolve) => {
          finishOld = resolve;
        });
      }
      return Response.json({
        hits: [{ entry: { path: "/match", description: "Ranked result" }, score: 0.9 }],
      });
    }
    const prefix = url.searchParams.get("prefix");
    const nextPage = url.searchParams.has("page_token");
    return Response.json({
      entries: [
        {
          path: prefix ? (nextPage ? "/projects/next" : "/projects/note") : "/browse",
          description: null,
        },
      ],
      next_page_token: prefix && !nextPage ? "next" : null,
    });
  });
  mount(true, undefined, true);
  await screen.findByRole("button", { name: "browse" });
  const input = screen.getByLabelText("Search memories");
  fireEvent.change(input, { target: { value: "ol" } });
  fireEvent.change(input, { target: { value: "old" } });
  await waitFor(() => expect(requests).toEqual(["old"]));
  fireEvent.change(input, { target: { value: "new" } });
  expect(screen.queryByRole("button", { name: "browse" })).toBeNull();
  await act(async () =>
    finishOld(Response.json({ hits: [{ entry: { path: "/stale" }, score: 1 }] })),
  );
  expect(await screen.findByText("/match")).toBeVisible();
  expect(screen.getByText("Top matches")).toBeVisible();
  expect(screen.queryByText("/stale")).toBeNull();
  expect(screen.queryByRole("button", { name: "Next page" })).toBeNull();
  fireEvent.click(screen.getByRole("checkbox", { name: "Select /match" }));
  fireEvent.change(input, { target: { value: "/projects" } });
  expect(await screen.findByRole("button", { name: "note" })).toBeVisible();
  expect(screen.getByRole("button", { name: "Next page" })).toBeEnabled();
  expect(screen.getByText("1 selected across pages")).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Next page" }));
  expect(await screen.findByRole("button", { name: "next" })).toBeVisible();
  fireEvent.change(input, { target: { value: "" } });
  expect(await screen.findByRole("button", { name: "browse" })).toBeVisible();
  expect(screen.getByRole("button", { name: "Previous page" })).toBeDisabled();
  expect(requests).toEqual(["old", "new"]);
});

it("retries a failed ranked search", async () => {
  let fail = true;
  vi.mocked(authenticatedFetch).mockImplementation(async (input) => {
    if (String(input) === "/v1/settings/managed-memory") return Response.json({ enabled: true });
    if (String(input) === "/v1/memory/search") {
      return fail
        ? new Response(null, { status: 500 })
        : Response.json({ hits: [{ entry: { path: "/match" }, score: 1 }] });
    }
    return Response.json({ entries: [], next_page_token: null });
  });
  mount(true, undefined, true);
  fireEvent.change(screen.getByLabelText("Search memories"), { target: { value: "topic" } });
  expect(await screen.findByText(/Could not load memories/)).toBeVisible();
  fail = false;
  fireEvent.click(screen.getByRole("button", { name: "Retry loading memories" }));
  expect(await screen.findByText("/match")).toBeVisible();
});

it("views and retries deleting selected search matches", async () => {
  let fail = true;
  vi.mocked(authenticatedFetch).mockImplementation(async (input) => {
    const url = new URL(String(input), "https://example.test");
    if (url.pathname === "/v1/settings/managed-memory") return Response.json({ enabled: true });
    if (url.pathname === "/v1/memory/search") {
      return Response.json({
        hits: [{ entry: { path: "/match", description: "Match" }, score: 1 }],
      });
    }
    if (url.pathname === "/v1/memory/entry") {
      return Response.json({ path: "/match", content: "Full memory", description: "Match" });
    }
    if (url.pathname === "/v1/memory/entries:batchDelete") {
      return Response.json({ results: [{ path: "/match", status: fail ? "failed" : "deleted" }] });
    }
    return Response.json({ entries: [], next_page_token: null });
  });
  mount(true, undefined, true);
  fireEvent.change(screen.getByLabelText("Search memories"), { target: { value: "topic" } });
  await screen.findByText("Match");
  fireEvent.click(screen.getByRole("button", { name: "/match" }));
  expect(await screen.findByText("Full memory")).toBeVisible();
  fireEvent.click(screen.getByRole("checkbox", { name: "Select /match" }));
  fireEvent.click(screen.getByRole("button", { name: "Delete selected memories" }));
  fireEvent.click(screen.getByRole("button", { name: "Delete memories" }));
  expect(await screen.findByText(/1 could not be deleted/)).toBeVisible();
  expect(screen.getByRole("checkbox", { name: "Select /match" })).toBeChecked();
  fail = false;
  fireEvent.click(screen.getByRole("button", { name: "Delete selected memories" }));
  fireEvent.click(screen.getByRole("button", { name: "Delete memories" }));
  expect(await screen.findByText("1 removed or already absent.")).toBeVisible();
});

it("retains the selected IDs across a missing batch route and a path replacement", async () => {
  const batches: unknown[] = [];
  let singleDeletes = 0;
  vi.mocked(authenticatedFetch).mockImplementation(async (input, init) => {
    const url = new URL(String(input), "https://example.test");
    if (url.pathname === "/v1/settings/managed-memory") return Response.json({ enabled: true });
    if (init?.method === "DELETE") singleDeletes++;
    if (url.pathname.endsWith("/entries:batchDelete")) {
      batches.push(JSON.parse(String(init?.body)));
      if (batches.length === 1) return Response.json({ detail: "Not Found" }, { status: 404 });
      return Response.json({ results: [{ entry_id: "old", status: "missing" }] });
    }
    return Response.json({ entries: [{ path: "/a", entry_id: batches.length ? "new" : "old" }] });
  });
  mount(true);
  await screen.findByRole("button", { name: "a" });
  fireEvent.click(screen.getByRole("checkbox", { name: "Select all on this page" }));
  const remove = () => {
    fireEvent.click(screen.getByRole("button", { name: "Delete selected memories" }));
    fireEvent.click(screen.getByRole("button", { name: "Delete memories" }));
  };
  remove();
  await screen.findByText(/1 could not be deleted/);
  expect(screen.getByRole("checkbox", { name: "Select /a" })).not.toBeChecked();
  remove();
  await screen.findByText("1 removed or already absent.");
  expect(batches).toEqual([{ entry_ids: ["old"] }, { entry_ids: ["old"] }]);
  expect(singleDeletes).toBe(0);
});

it("hides the toggle on older servers but keeps memory management", async () => {
  let finishPreference!: (response: Response) => void;
  vi.mocked(authenticatedFetch).mockImplementation(async (input) => {
    if (String(input) === "/v1/settings/managed-memory") {
      return new Promise<Response>((resolve) => {
        finishPreference = resolve;
      });
    }
    return Response.json({ entries: [{ path: "/saved", description: "Saved note" }] });
  });
  mount(true);
  expect(await screen.findByText("Saved note")).toBeTruthy();
  expect(screen.queryByRole("switch", { name: "Use managed memory" })).toBeNull();
  await act(async () => finishPreference(new Response(null, { status: 404 })));
  await waitFor(() => {
    expect(screen.queryByRole("switch", { name: "Use managed memory" })).toBeNull();
  });
});

it("browses pages, loads content on demand, and retries partial deletion", async () => {
  let failB = true;
  const entries = new Set(["a", "b"]);
  vi.mocked(authenticatedFetch).mockImplementation(async (input, init) => {
    const url = new URL(String(input), "https://example.test");
    if (url.pathname === "/v1/settings/managed-memory") {
      return Response.json({ enabled: true });
    }
    if (url.pathname.endsWith("/entries:batchDelete")) {
      const paths = JSON.parse(String(init?.body)).paths as string[];
      return Response.json({
        results: paths.map((path) => {
          if (path === "b" && failB) return { path, status: "failed" };
          entries.delete(path);
          return { path, status: "deleted" };
        }),
      });
    }
    if (init?.method === "DELETE") {
      const path = url.searchParams.get("path")!;
      if (path === "b" && failB) return new Response(null, { status: 500 });
      entries.delete(path);
      return Response.json({ deleted: true });
    }
    if (url.pathname.endsWith("/entry")) {
      return Response.json({ path: "a", description: "First", content: "Full content" });
    }
    const path = url.searchParams.has("page_token") ? "b" : "a";
    return Response.json({
      entries: entries.has(path) ? [{ path, description: path === "a" ? "First" : "Second" }] : [],
      next_page_token: path === "a" && entries.has("b") ? "next" : null,
    });
  });
  mount(true);
  expect(await screen.findByText("First")).toBeTruthy();
  const toggle = await screen.findByRole("switch", { name: "Use managed memory" });
  expect(screen.queryByText("Full content")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "a" }));
  expect(await screen.findByText("Full content")).toBeTruthy();
  fireEvent.click(screen.getByRole("checkbox", { name: "Select all on this page" }));
  fireEvent.click(screen.getByRole("button", { name: "Next page" }));
  expect(await screen.findByText("Second")).toBeTruthy();
  fireEvent.click(screen.getByRole("checkbox", { name: "Select b" }));
  expect(screen.getByText("2 selected across pages")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Delete selected memories" }));
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  expect(entries.size).toBe(2);
  fireEvent.click(screen.getByRole("button", { name: "Delete selected memories" }));
  fireEvent.click(screen.getByRole("button", { name: "Delete memories" }));
  expect(await screen.findByText(/1 could not be deleted/)).toBeTruthy();
  expect(screen.getByRole("switch", { name: "Use managed memory" })).toBe(toggle);
  expect(
    vi
      .mocked(authenticatedFetch)
      .mock.calls.filter(([input]) => input === "/v1/settings/managed-memory"),
  ).toHaveLength(1);
  expect(entries.has("a")).toBe(false);
  expect(entries.has("b")).toBe(true);
  failB = false;
  fireEvent.click(screen.getByRole("button", { name: "Delete selected memories" }));
  fireEvent.click(screen.getByRole("button", { name: "Delete memories" }));
  await waitFor(() => expect(entries.size).toBe(0));
  expect(await screen.findByText("1 removed or already absent.")).toBeTruthy();
});

it.each(["connection lost", "unknown 404", "legacy catch-all 404"])(
  "keeps an ambiguous batch selected without replaying individual deletes (%s)",
  async (failure) => {
    vi.mocked(authenticatedFetch).mockImplementation(async (input, init) => {
      if (String(input) === "/v1/settings/managed-memory") return Response.json({ enabled: true });
      if (init?.method === "POST") {
        if (failure === "unknown 404") return Response.json({ detail: "unknown" }, { status: 404 });
        if (failure === "legacy catch-all 404") {
          return Response.json(
            { error: { code: "not_found", message: "Not Found" } },
            { status: 404 },
          );
        }
        throw new Error("connection lost");
      }
      return Response.json({
        entries: [{ path: "/saved", description: null }],
        next_page_token: null,
      });
    });
    mount(true);
    await screen.findByRole("button", { name: "saved" });
    fireEvent.click(screen.getByRole("checkbox", { name: "Select /saved" }));
    fireEvent.click(screen.getByRole("button", { name: "Delete selected memories" }));
    fireEvent.click(screen.getByRole("button", { name: "Delete memories" }));
    expect(await screen.findByText(/1 could not be deleted/)).toBeVisible();
    expect(screen.getByRole("checkbox", { name: "Select /saved" })).toBeChecked();
    expect(
      vi.mocked(authenticatedFetch).mock.calls.filter(([, init]) => init?.method === "POST"),
    ).toHaveLength(1);
    expect(
      vi.mocked(authenticatedFetch).mock.calls.some(([, init]) => init?.method === "DELETE"),
    ).toBe(false);
  },
);

it("splits selections across pages into batches of at most 100", async () => {
  const entries = Array.from({ length: 101 }, (_, index) => ({
    path: `/memory-${index}`,
    description: null,
  }));
  const batches: string[][] = [];
  vi.mocked(authenticatedFetch).mockImplementation(async (input, init) => {
    const url = new URL(String(input), "https://example.test");
    if (url.pathname === "/v1/settings/managed-memory") return Response.json({ enabled: true });
    if (url.pathname.endsWith("/entries:batchDelete")) {
      const paths = JSON.parse(String(init?.body)).paths as string[];
      batches.push(paths);
      return Response.json({ results: paths.map((path) => ({ path, status: "deleted" })) });
    }
    const offset = Number(url.searchParams.get("page_token") ?? "0");
    return Response.json({
      entries: entries.slice(offset, offset + 25),
      next_page_token: offset + 25 < entries.length ? String(offset + 25) : null,
    });
  });
  mount(true);
  for (const offset of [0, 25, 50, 75, 100]) {
    // oxlint-disable-next-line no-await-in-loop -- each page must render before selection.
    await screen.findByRole("button", { name: `memory-${offset}` });
    fireEvent.click(screen.getByRole("checkbox", { name: "Select all on this page" }));
    if (offset < 100) fireEvent.click(screen.getByRole("button", { name: "Next page" }));
  }
  expect(screen.getByText("101 selected across pages")).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Delete selected memories" }));
  fireEvent.click(screen.getByRole("button", { name: "Delete memories" }));
  await waitFor(() => expect(batches.map((batch) => batch.length)).toEqual([100, 1]));
  expect(await screen.findByText("101 removed or already absent.")).toBeVisible();
});

it("persists the workspace preference across mounts while keeping management available", async () => {
  let enabled = true;
  let holdRefresh = false;
  let holdSave = false;
  let refreshCount = 0;
  let finishRefresh!: (response: Response) => void;
  let finishSave!: (response: Response) => void;
  vi.mocked(authenticatedFetch).mockImplementation(async (input, init) => {
    if (String(input) === "/v1/settings/managed-memory") {
      if (holdRefresh && !init?.method) {
        refreshCount++;
        return new Promise<Response>((resolve) => {
          finishRefresh = resolve;
        });
      }
      if (init?.method === "PUT") {
        enabled = JSON.parse(String(init.body)).enabled;
        if (holdSave) {
          return new Promise<Response>((resolve) => {
            finishSave = resolve;
          });
        }
      }
      return Response.json({ enabled });
    }
    return Response.json({ entries: [{ path: "/saved", description: "Saved note" }] });
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = mount(true, client);
  const toggle = await screen.findByRole("switch", { name: "Use managed memory" });
  await waitFor(() => expect(toggle.getAttribute("aria-checked")).toBe("true"));
  holdRefresh = true;
  void act(() => {
    void client.invalidateQueries({ queryKey: ["managed-memory"] });
  });
  await waitFor(() => expect(finishRefresh).toBeDefined());
  expect(screen.getByRole("switch", { name: "Use managed memory" })).toBe(toggle);
  expect(toggle).toBeDisabled();
  holdRefresh = false;
  await act(async () => finishRefresh(Response.json({ enabled })));
  await waitFor(() => expect(toggle).toBeEnabled());
  holdSave = true;
  fireEvent.click(toggle);
  await waitFor(() => expect(finishSave).toBeDefined());
  holdRefresh = true;
  void act(() => {
    void client.invalidateQueries({ queryKey: ["managed-memory"] });
  });
  await waitFor(() => expect(refreshCount).toBe(2));
  await act(async () => finishSave(Response.json({ enabled: false })));
  await waitFor(() => expect(toggle.getAttribute("aria-checked")).toBe("false"));
  await act(async () => finishRefresh(Response.json({ enabled: true })));
  await waitFor(() => expect(toggle.getAttribute("aria-checked")).toBe("false"));
  holdSave = false;
  holdRefresh = false;
  expect(enabled).toBe(false);
  expect(screen.getByText("Saved note")).toBeTruthy();
  expect(screen.getByRole("button", { name: "saved" })).toBeTruthy();
  view.unmount();
  mount(true);
  const saved = await screen.findByRole("switch", { name: "Use managed memory" });
  await waitFor(() => expect(saved.hasAttribute("disabled")).toBe(false));
  expect(saved.getAttribute("aria-checked")).toBe("false");
  fireEvent.click(saved);
  await waitFor(() => expect(enabled).toBe(true));
});

it("retains the saved choice after a refused update and allows retry", async () => {
  let refuse = true;
  vi.mocked(authenticatedFetch).mockImplementation(async (input, init) => {
    if (String(input) === "/v1/settings/managed-memory") {
      if (init?.method === "PUT" && refuse) return new Response(null, { status: 500 });
      return Response.json({ enabled: init?.method !== "PUT" });
    }
    return Response.json({ entries: [] });
  });
  mount(true);
  const toggle = await screen.findByRole("switch", { name: "Use managed memory" });
  await waitFor(() => expect(toggle.getAttribute("aria-checked")).toBe("true"));
  fireEvent.click(toggle);
  expect(await screen.findByText(/Could not confirm the memory setting change/)).toBeTruthy();
  await waitFor(() =>
    expect(screen.getByRole("switch", { name: "Use managed memory" })).toHaveAttribute(
      "aria-checked",
      "true",
    ),
  );
  refuse = false;
  fireEvent.click(screen.getByRole("switch", { name: "Use managed memory" }));
  await waitFor(() =>
    expect(screen.getByRole("switch", { name: "Use managed memory" })).toHaveAttribute(
      "aria-checked",
      "false",
    ),
  );
});

it("reconciles a committed preference when its response is lost", async () => {
  let enabled = false;
  let reads = 0;
  let writes = 0;
  let finishRead!: (response: Response) => void;
  vi.mocked(authenticatedFetch).mockImplementation(async (input, init) => {
    if (String(input) !== "/v1/settings/managed-memory") {
      return Response.json({ entries: [{ path: "/saved", description: "Saved note" }] });
    }
    if (init?.method === "PUT") {
      writes++;
      enabled = JSON.parse(String(init.body)).enabled;
      throw new Error("response lost");
    }
    reads++;
    if (reads === 2) {
      return new Promise<Response>((resolve) => {
        finishRead = resolve;
      });
    }
    return Response.json({ enabled });
  });
  mount(true);
  fireEvent.click(await screen.findByRole("switch", { name: "Use managed memory" }));
  await waitFor(() => expect(finishRead).toBeDefined());
  expect(screen.queryByRole("switch", { name: "Use managed memory" })).toBeNull();
  expect(screen.getByText("Saved note")).toBeVisible();
  await act(async () => finishRead(new Response(null, { status: 500 })));
  expect(await screen.findByText(/Could not load memory setting/)).toBeVisible();
  expect(screen.queryByRole("switch", { name: "Use managed memory" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Retry loading memory setting" }));
  const toggle = await screen.findByRole("switch", { name: "Use managed memory" });
  expect(toggle).toHaveAttribute("aria-checked", "true");
  expect(writes).toBe(1);
});

it("disables an unreadable preference without blocking memory management", async () => {
  let fail = true;
  vi.mocked(authenticatedFetch).mockImplementation(async (input) => {
    if (String(input) === "/v1/settings/managed-memory") {
      return fail ? new Response(null, { status: 500 }) : Response.json({ enabled: true });
    }
    return Response.json({ entries: [{ path: "/saved", description: "Saved note" }] });
  });
  mount(true);
  expect(await screen.findByText("Saved note")).toBeTruthy();
  expect(await screen.findByText(/Could not load memory setting/)).toBeTruthy();
  expect(screen.queryByRole("switch", { name: "Use managed memory" })).toBeNull();
  fail = false;
  fireEvent.click(screen.getByRole("button", { name: "Retry loading memory setting" }));
  const toggle = await screen.findByRole("switch", { name: "Use managed memory" });
  expect(toggle.getAttribute("aria-checked")).toBe("true");
});
