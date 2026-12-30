// Automation families list collapsed until the user expands them. The open nested run
// expands its family, and a collapsed head badges how many runs it hides.
// Drives the real Sidebar and its data hooks against a fetch stub.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import { SidebarDataProvider } from "@/hooks/useSidebarData";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { LEVEL_OWNER } from "@/lib/permissionsApi";
import { writeNestedAgentsPlacement } from "@/lib/nestedAgentsPlacementPreferences";
import { sidebarConfig } from "@/lib/sidebarConfig";
import { Sidebar } from "./Sidebar";
import {
  COLLAPSED_SESSION_FAMILIES_STORAGE_KEY,
  EXPANDED_AUTOMATION_FAMILIES_STORAGE_KEY,
} from "./sidebarNav";

vi.mock("@/components/PermissionsModal", () => ({ PermissionsModal: () => null }));

const TASK_ID = "task_review";
const AUTOMATION_FAMILY = { id: "fam_review", representative_id: "conv_run", pinned: false };
const PLAIN_FAMILY = { id: "fam_plain", representative_id: "conv_plain", pinned: false };
const RUN_LABELS = { "omnigent.scheduled_task_origin": TASK_ID };
const LAUNCH_LABELS = { "omnigent.scheduled_task_launch": TASK_ID };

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
    ...extra,
  };
}

const automationSessions = () => [
  row("conv_standalone", 500),
  row("conv_run", 400, { family: AUTOMATION_FAMILY, labels: RUN_LABELS }),
  row("conv_hook_a", 300, { family: AUTOMATION_FAMILY, labels: LAUNCH_LABELS }),
  row("conv_hook_b", 200, { family: AUTOMATION_FAMILY, labels: LAUNCH_LABELS }),
];

const plainSessions = () => [
  row("conv_plain", 400, { family: PLAIN_FAMILY }),
  row("conv_plain_nested", 300, { family: PLAIN_FAMILY }),
];

let sessions: Record<string, unknown>[] = automationSessions();

function json(body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });
}

const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
  const href = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
  const url = new URL(href, "http://localhost");
  if (url.pathname === "/v1/sessions/projects") return json([]);
  if (url.pathname === "/v1/sessions") {
    const pinned = url.searchParams.get("pinned") === "true";
    return json({ data: pinned ? [] : sessions, first_id: null, last_id: null, has_more: false });
  }
  const session = sessions.find((item) => url.pathname === `/v1/sessions/${item.id}`);
  if (session) return json(session);
  return json({ data: [] });
});

function CurrentLocation() {
  const location = useLocation();
  return <output data-testid="location">{location.pathname}</output>;
}

async function openAt(sessionId: string) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={queryClient}>
      <CapabilitiesProvider
        info={{ ...FALLBACK_SERVER_INFO, sibling_sessions: true, automations_enabled: true }}
      >
        <SidebarDataProvider config={sidebarConfig}>
          <TooltipProvider>
            <MemoryRouter initialEntries={[`/c/${sessionId}`]}>
              <Routes>
                <Route path="/c/:conversationId" element={<Sidebar open onClose={vi.fn()} />} />
              </Routes>
              <CurrentLocation />
            </MemoryRouter>
          </TooltipProvider>
        </SidebarDataProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
  await waitFor(() =>
    expect(document.querySelector(`li[data-sidebar-session-id="${sessionId}"]`)).not.toBeNull(),
  );
}

function listedIds() {
  return [...document.querySelectorAll("li[data-sidebar-session-id]")].map((li) =>
    li.getAttribute("data-sidebar-session-id"),
  );
}

function rowOf(id: string) {
  return document.querySelector<HTMLElement>(`li[data-sidebar-session-id="${id}"]`)!;
}

beforeEach(() => {
  localStorage.clear();
  writeNestedAgentsPlacement("sidebar");
  sessions = automationSessions();
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("sidebar automation families", () => {
  it("starts an automation family collapsed, with its run count on the head", async () => {
    await openAt("conv_standalone");

    expect(listedIds()).toEqual(["conv_standalone", "conv_run"]);
    expect(within(rowOf("conv_run")).getByTestId("session-row-family-count")).toHaveTextContent(
      "+2",
    );
    expect(screen.getByRole("button", { name: "Expand session family" })).toBeInTheDocument();
  });

  it("keeps an ordinary family expanded by default", async () => {
    sessions = plainSessions();
    await openAt("conv_plain");

    expect(listedIds()).toEqual(["conv_plain", "conv_plain_nested"]);
    expect(within(rowOf("conv_plain")).queryByTestId("session-row-family-count")).toBeNull();
  });

  it("expands and persists an automation family the user opens, then collapses it again", async () => {
    await openAt("conv_standalone");

    fireEvent.click(screen.getByRole("button", { name: "Expand session family" }));
    expect(listedIds()).toEqual(["conv_standalone", "conv_run", "conv_hook_a", "conv_hook_b"]);
    expect(localStorage.getItem(EXPANDED_AUTOMATION_FAMILIES_STORAGE_KEY)).toBe(
      JSON.stringify([AUTOMATION_FAMILY.id]),
    );
    expect(localStorage.getItem(COLLAPSED_SESSION_FAMILIES_STORAGE_KEY)).not.toContain(
      AUTOMATION_FAMILY.id,
    );

    fireEvent.click(screen.getByRole("button", { name: "Collapse session family" }));
    expect(listedIds()).toEqual(["conv_standalone", "conv_run"]);
    expect(localStorage.getItem(EXPANDED_AUTOMATION_FAMILIES_STORAGE_KEY)).toBe("[]");
  });

  it("expands the automation family of an open nested run", async () => {
    await openAt("conv_hook_a");

    expect(listedIds()).toEqual(["conv_standalone", "conv_run", "conv_hook_a", "conv_hook_b"]);
    expect(localStorage.getItem(EXPANDED_AUTOMATION_FAMILIES_STORAGE_KEY)).toBe(
      JSON.stringify([AUTOMATION_FAMILY.id]),
    );
  });

  it("keeps a family the user collapsed in the ordinary collapsed store", async () => {
    sessions = plainSessions();
    localStorage.setItem(COLLAPSED_SESSION_FAMILIES_STORAGE_KEY, JSON.stringify([PLAIN_FAMILY.id]));
    await openAt("conv_plain");

    expect(listedIds()).toEqual(["conv_plain"]);
    fireEvent.click(screen.getByRole("button", { name: "Expand session family" }));
    expect(listedIds()).toEqual(["conv_plain", "conv_plain_nested"]);
    expect(localStorage.getItem(EXPANDED_AUTOMATION_FAMILIES_STORAGE_KEY)).toBe("[]");
  });

  it("offers Open automation from a run and opens its automation page", async () => {
    await openAt("conv_hook_a");

    fireEvent.contextMenu(within(rowOf("conv_hook_a")).getByRole("link"));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Open automation" }));
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(new RegExp(`^/tasks`)),
    );
  });
});
