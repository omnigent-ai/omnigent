// Guards parent selection and top-level-only project rows through the real sidebar queries.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import { SidebarDataProvider } from "@/hooks/useSidebarData";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { LEVEL_OWNER } from "@/lib/permissionsApi";
import { Sidebar } from "./Sidebar";
import { COLLAPSED_SESSION_FAMILIES_STORAGE_KEY } from "./sidebarNav";

vi.mock("@/components/PermissionsModal", () => ({ PermissionsModal: () => null }));

const PROJECT = { id: "proj_oncall", name: "Oncall" };
const FAMILY = { id: "fam_coordinator", representative_id: "conv_coordinator", pinned: false };

function row(id: string, updatedAt: number, extra: Record<string, unknown> = {}) {
  return {
    id,
    object: "conversation",
    title: id,
    created_at: updatedAt,
    updated_at: updatedAt,
    labels: {},
    permission_level: LEVEL_OWNER,
    status: "idle",
    project_id: PROJECT.id,
    ...extra,
  };
}

function projectSessions(nestedB: Record<string, unknown> = {}) {
  return [
    row("conv_standalone", 400),
    row("conv_coordinator", 300, { family: FAMILY }),
    row("conv_nested_a", 200, { family: FAMILY }),
    row("conv_nested_b", 100, { family: FAMILY, ...nestedB }),
  ];
}

let sessions = projectSessions();
let laterSessions: ReturnType<typeof projectSessions> = [];

function json(body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
  const href = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
  const url = new URL(href, "http://localhost");
  if (url.pathname === "/v1/sessions/projects") return json([PROJECT]);
  if (url.pathname === "/v1/sessions") {
    const pinned = url.searchParams.get("pinned") === "true";
    const later = url.searchParams.has("after");
    const data = pinned ? [] : later ? laterSessions : sessions;
    return json({
      data,
      first_id: data[0]?.id ?? null,
      last_id: data.at(-1)?.id ?? null,
      has_more: !pinned && !later && laterSessions.length > 0,
    });
  }
  const session = sessions.find((item) => url.pathname === `/v1/sessions/${item.id}`);
  if (session) return json(session);
  return json({ data: [] });
});

function setViewport(mobile: boolean) {
  const base = window.matchMedia("(max-width: 1180.98px)");
  vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
    ...base,
    media: query,
    matches: mobile && query === "(max-width: 1180.98px)",
  }));
}

async function openAt(sessionId: string) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const sidebar = <Sidebar open onClose={vi.fn()} />;
  render(
    <QueryClientProvider client={queryClient}>
      <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, sibling_sessions: true }}>
        <SidebarDataProvider>
          <TooltipProvider>
            <MemoryRouter initialEntries={[`/c/${sessionId}`]}>
              <Routes>
                <Route path="/c/:conversationId" element={sidebar} />
              </Routes>
            </MemoryRouter>
          </TooltipProvider>
        </SidebarDataProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
  await screen.findByRole("button", { name: /^Oncall/ });
  // The open session's row arrives with the rest of its family in one list page.
  await waitFor(() => expect(listedIds()).toContain(FAMILY.representative_id));
}

function folder() {
  return screen.getByRole("button", { name: /^Oncall/ }).closest("section")!;
}

function listedIds() {
  return [...folder().querySelectorAll("li[data-sidebar-session-id]")].map((li) =>
    li.getAttribute("data-sidebar-session-id"),
  );
}

beforeEach(() => {
  localStorage.clear();
  sessions = projectSessions();
  laterSessions = [];
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("a collapsed project folder", () => {
  it("keeps members hidden when another project page arrives", async () => {
    laterSessions = [
      row("conv_later_nested", 90, { family: FAMILY }),
      row("conv_later_standalone", 80),
    ];
    await openAt("conv_coordinator");
    fireEvent.click(screen.getByRole("button", { name: /^Oncall/ }));
    fireEvent.click(await within(folder()).findByRole("button", { name: /Show more/ }));
    await waitFor(() => expect(listedIds()).toContain("conv_later_standalone"));
    expect(listedIds()).toEqual(["conv_standalone", "conv_coordinator", "conv_later_standalone"]);
    expect(screen.queryByRole("link", { name: /conv_later_nested/ })).toBeNull();
  });

  it.each([
    ["phone", true],
    ["desktop", false],
  ])("keeps only the open family's representative visible (%s)", async (_layout, mobile) => {
    setViewport(mobile);
    await openAt("conv_coordinator");
    expect(screen.getByRole("button", { name: /^Oncall/ })).toHaveAttribute(
      "aria-expanded",
      "false",
    );
    expect(listedIds()).toEqual(["conv_coordinator"]);
    expect(within(folder()).queryByRole("button", { name: /session family/ })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /^Oncall/ }));
    expect(listedIds()).toEqual(["conv_standalone", "conv_coordinator"]);
  });

  it.each([false, true])(
    "selects the parent for a direct nested link despite saved collapse state (%s)",
    async (collapsed) => {
      setViewport(true);
      if (collapsed)
        localStorage.setItem(COLLAPSED_SESSION_FAMILIES_STORAGE_KEY, JSON.stringify([FAMILY.id]));
      await openAt("conv_nested_b");
      expect(listedIds()).toEqual(["conv_coordinator"]);
      expect(within(folder()).getByRole("link", { name: /conv_coordinator/ })).toHaveClass(
        "bg-[var(--sidebar-active)]",
      );
      expect(screen.queryByRole("link", { name: /conv_nested/ })).toBeNull();
    },
  );
});
