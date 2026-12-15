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

function mount(enabled: boolean | "loading") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <CapabilitiesProvider
          info={enabled === "loading" ? "loading" : { ...FALLBACK_SERVER_INFO, memory: enabled }}
        >
          <ManagedMemorySettingsGroup />
        </CapabilitiesProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

it("does not show or request memories when the server capability is off", () => {
  mount(false);
  expect(screen.queryByText("Managed memory")).toBeNull();
  expect(authenticatedFetch).not.toHaveBeenCalled();
});

it("does not show or request memory while capabilities load", () => {
  mount("loading");
  expect(screen.queryByRole("switch", { name: "Use managed memory" })).toBeNull();
  expect(authenticatedFetch).not.toHaveBeenCalled();
});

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
  view.rerender(content(undefined));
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

it("navigates a full default-sized page and preserves selections across pages", async () => {
  const entries = Array.from({ length: 105 }, (_, index) => ({
    path: `memory-${String(index).padStart(3, "0")}`,
    description: `Description ${index}`,
  }));
  vi.mocked(authenticatedFetch).mockImplementation(async (input) => {
    const url = new URL(String(input), "https://example.test");
    if (url.pathname === "/v1/settings/managed-memory") {
      return Response.json({ enabled: true });
    }
    expect(url.searchParams.has("page_size")).toBe(false);
    const start = url.searchParams.has("page_token") ? 100 : 0;
    return Response.json({
      entries: entries.slice(start, start + 100),
      next_page_token: start === 0 ? "next" : null,
    });
  });
  mount(true);
  expect(await screen.findByText("memory-000")).toBeVisible();
  expect(screen.getByText("memory-099")).toBeVisible();
  expect(screen.getByRole("button", { name: "Previous page" })).toBeDisabled();
  fireEvent.click(screen.getByRole("checkbox", { name: "Select memory-000" }));
  fireEvent.click(screen.getByRole("button", { name: "Next page" }));
  expect(await screen.findByText("memory-104")).toBeVisible();
  expect(screen.getByRole("button", { name: "Next page" })).toBeDisabled();
  fireEvent.click(screen.getByRole("checkbox", { name: "Select memory-104" }));
  expect(screen.getByText("2 selected across pages")).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Previous page" }));
  expect(await screen.findByText("memory-000")).toBeVisible();
  expect(screen.getByRole("checkbox", { name: "Select memory-000" })).toBeChecked();
  expect(screen.getByRole("button", { name: "Delete selected memories" })).toBeEnabled();
});

it("hides the toggle when preference rollout is off but keeps memory management", async () => {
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
  expect(screen.queryByText("Full content")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "View memory" }));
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
  expect(entries.has("a")).toBe(false);
  expect(entries.has("b")).toBe(true);
  failB = false;
  fireEvent.click(screen.getByRole("button", { name: "Delete selected memories" }));
  fireEvent.click(screen.getByRole("button", { name: "Delete memories" }));
  await waitFor(() => expect(entries.size).toBe(0));
  expect(await screen.findByText("1 removed or already absent.")).toBeTruthy();
});

it("limits concurrent deletions and stops scheduling them after unmount", async () => {
  const finish: ((response: Response) => void)[] = [];
  vi.mocked(authenticatedFetch).mockImplementation(async (_input, init) => {
    if (init?.method === "DELETE") {
      return new Promise<Response>((resolve) => {
        finish.push(resolve);
      });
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
  await waitFor(() => expect(finish).toHaveLength(4));
  view.unmount();
  for (const resolve of finish) resolve(Response.json({ deleted: true }));
  await Promise.resolve();
  expect(finish).toHaveLength(4);
});

it("persists the workspace preference across mounts while keeping management available", async () => {
  let enabled = true;
  vi.mocked(authenticatedFetch).mockImplementation(async (input, init) => {
    if (String(input) === "/v1/settings/managed-memory") {
      if (init?.method === "PUT") enabled = JSON.parse(String(init.body)).enabled;
      return Response.json({ enabled });
    }
    return Response.json({ entries: [{ path: "/saved", description: "Saved note" }] });
  });
  const view = mount(true);
  const toggle = await screen.findByRole("switch", { name: "Use managed memory" });
  await waitFor(() => expect(toggle.getAttribute("aria-checked")).toBe("true"));
  fireEvent.click(toggle);
  await waitFor(() => expect(toggle.getAttribute("aria-checked")).toBe("false"));
  expect(enabled).toBe(false);
  expect(screen.getByText("Saved note")).toBeTruthy();
  expect(screen.getByRole("button", { name: "View memory" })).toBeTruthy();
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
  expect(await screen.findByText(/Could not save memory setting/)).toBeTruthy();
  expect(toggle.getAttribute("aria-checked")).toBe("true");
  refuse = false;
  fireEvent.click(toggle);
  await waitFor(() => expect(toggle.getAttribute("aria-checked")).toBe("false"));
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
