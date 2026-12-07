import { conversationPage } from "@/test/sidebarMockHelpers";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/hooks/useScopeCache", () => import("@/test/mockScopeCache"));
// Regression tests for the sidebar showing two rows as selected. A clicked
// session row shows as selected at once, but the page it opens renders a
// moment later, and on a long session that can take seconds. Until it renders,
// the route still names the page being left, so that page's project row (or
// nav button) used to stay selected next to the clicked session.

import type * as SessionsApiModule from "@/lib/sessionsApi";
import type * as OttoApiModule from "@/otto/ottoApi";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { forwardRef } from "react";
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import { TooltipProvider } from "@/components/ui/tooltip";
import { SidebarDataProvider } from "@/hooks/useSidebarData";
import type { Conversation } from "@/hooks/useConversations";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { type OmnigentLinkProps, reactRouterRouting, RoutingProvider } from "@/lib/routing";
import type { Session } from "@/lib/types";

vi.mock("@/hooks/useConversations", async () => {
  const { conversationHooksMock } = await import("@/test/sidebarMockHelpers");
  return {
    ...conversationHooksMock(),
    useProjects: () => ({
      data: [
        { id: "p_alpha", name: "Alpha" },
        { id: "p_auto", name: "Automation" },
      ],
    }),
  };
});
vi.mock("@/components/PermissionsModal", () => ({ PermissionsModal: () => null }));
vi.mock("@/lib/sessionsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionsApiModule>()),
  getSessionSlim: vi.fn(),
}));
vi.mock("@/otto/ottoApi", async (importOriginal) => ({
  ...(await importOriginal<typeof OttoApiModule>()),
  getOttoStatus: vi.fn(),
}));

import { useConversations } from "@/hooks/useConversations";
import { getSessionSlim } from "@/lib/sessionsApi";
import { getOttoStatus } from "@/otto/ottoApi";
import { Sidebar } from "./Sidebar";

const SELECTED = "bg-[var(--sidebar-active)]";

function session(id: string, title: string, projectId: string | null): Conversation {
  return {
    id,
    object: "conversation",
    title,
    created_at: 0,
    updated_at: 0,
    labels: {},
    permission_level: null,
    agent_name: "Claude Code",
    ...(projectId ? { project_id: projectId } : {}),
  };
}

function snapshot(id: string): Session {
  return {
    id,
    agentId: "ag",
    agentName: null,
    runnerId: null,
    status: "idle",
    createdAt: 0,
    title: null,
    labels: {},
    items: [],
    pendingElicitations: [],
    permissionLevel: 4,
    parentSessionId: null,
  } as unknown as Session;
}

// A link that never navigates: the click lands, but the next page hasn't
// rendered yet, as while a long session loads.
const HeldLink = forwardRef<HTMLAnchorElement, OmnigentLinkProps>(
  ({ componentId: _componentId, onClick, to, ...props }, ref) => (
    <a
      ref={ref}
      href={String(to)}
      {...props}
      onClick={(event) => {
        onClick?.(event);
        event.preventDefault();
      }}
    />
  ),
);

let currentPath = "";
let navigateTo: ReturnType<typeof useNavigate> = () => {};
function PathProbe() {
  currentPath = useLocation().pathname;
  navigateTo = useNavigate();
  return null;
}

function renderAt(route: string, { hold = false, otto = false } = {}) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const page = (
    <>
      <Sidebar open onClose={vi.fn()} />
      <PathProbe />
    </>
  );
  const routes = (
    <Routes>
      <Route path="/c/:conversationId" element={page} />
      <Route path="/projects/:projectName" element={page} />
      <Route path="/inbox" element={page} />
      <Route path="/otto" element={page} />
      <Route path="/" element={page} />
    </Routes>
  );
  return render(
    <QueryClientProvider client={qc}>
      <CapabilitiesProvider
        info={{ ...FALLBACK_SERVER_INFO, features: { project_kanban: true, assistant: otto } }}
      >
        <SidebarDataProvider>
          <TooltipProvider>
            <MemoryRouter initialEntries={[route]}>
              {hold ? (
                <RoutingProvider value={{ ...reactRouterRouting, Link: HeldLink }}>
                  {routes}
                </RoutingProvider>
              ) : (
                routes
              )}
            </MemoryRouter>
          </TooltipProvider>
        </SidebarDataProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
}

function projectRow(name: string): HTMLElement {
  return screen.getByRole("button", { name });
}

function expandProject(name: string) {
  const header = projectRow(name);
  if (header.getAttribute("aria-expanded") === "true") return;
  fireEvent.click(header.querySelector("[data-section-toggle]")!);
}

function forkRow(): HTMLElement {
  return within(projectRow("Alpha").closest("section")!).getByRole("link", {
    name: /Fork of Lead/,
  });
}

/** Every sidebar element drawn as selected. */
function selectedElements(): Element[] {
  const aside = screen.getByTestId("sidebar-brand").closest("aside")!;
  return [...aside.querySelectorAll(`[aria-current="page"], .${CSS.escape(SELECTED)}`)];
}

beforeEach(() => {
  localStorage.clear();
  vi.mocked(useConversations).mockReturnValue(
    conversationPage([
      session("conv_fork", "Fork of Lead", "p_alpha"),
      session("conv_other", "Other session", null),
    ]),
  );
  vi.mocked(getSessionSlim).mockImplementation((id: string) => Promise.resolve(snapshot(id)));
  vi.mocked(getOttoStatus).mockResolvedValue({
    sessionId: "s_otto",
    state: "ready",
    offlineReason: null,
    needsYouCount: 0,
    unread: false,
    unreadItemId: null,
    unreadPreview: null,
    firstRun: false,
  });
});

afterEach(cleanup);

describe("only one sidebar row is selected", () => {
  it("drops the project row's highlight once a session in another project is clicked", async () => {
    renderAt("/projects/p_auto", { hold: true });
    await waitFor(() => expect(projectRow("Automation")).toHaveAttribute("aria-current", "page"));
    expandProject("Alpha");

    fireEvent.click(forkRow());

    expect(forkRow()).toHaveClass(SELECTED);
    expect(projectRow("Automation")).not.toHaveAttribute("aria-current");
    expect(projectRow("Automation")).not.toHaveClass(SELECTED);
    expect(selectedElements()).toEqual([forkRow()]);
  });

  it("drops the Inbox highlight once a session is clicked", async () => {
    renderAt("/inbox", { hold: true });
    await waitFor(() => expect(screen.getByRole("link", { name: /Inbox/ })).toHaveClass(SELECTED));

    fireEvent.click(screen.getByRole("link", { name: /Other session/ }));

    expect(screen.getByRole("link", { name: /Other session/ })).toHaveClass(SELECTED);
    expect(screen.getByRole("link", { name: /Inbox/ })).not.toHaveClass(SELECTED);
  });

  it("selects only the project after leaving a clicked session for it, and only the session after Back", async () => {
    renderAt("/projects/p_auto");
    expandProject("Alpha");
    fireEvent.click(forkRow());
    await waitFor(() => expect(currentPath).toBe("/c/conv_fork"));
    expect(selectedElements()).toEqual([forkRow()]);

    fireEvent.click(within(projectRow("Automation")).getByText("Automation"));
    await waitFor(() => expect(currentPath).toBe("/projects/p_auto"));
    expect(forkRow()).not.toHaveClass(SELECTED);
    expect(selectedElements()).toEqual([projectRow("Automation")]);

    act(() => void navigateTo(-1));
    await waitFor(() => expect(currentPath).toBe("/c/conv_fork"));
    expect(projectRow("Automation")).not.toHaveAttribute("aria-current");
    expect(selectedElements()).toEqual([forkRow()]);
  });
});

describe("Otto's row and New session", () => {
  const ottoRow = () => screen.getByTestId("otto-nav");
  const newSessionRow = () => screen.getByTestId("new-chat-button");

  it("selects only Otto on Otto's page", async () => {
    renderAt("/otto", { otto: true });
    await waitFor(() => expect(getOttoStatus).toHaveBeenCalled());
    expect(ottoRow()).toHaveAttribute("aria-current", "page");
    expect(newSessionRow()).not.toHaveClass(SELECTED);
    expect(selectedElements()).toEqual([ottoRow()]);
  });

  it("moves the selection from New session to Otto when Otto is clicked", async () => {
    renderAt("/", { otto: true });
    await waitFor(() => expect(getOttoStatus).toHaveBeenCalled());
    expect(selectedElements()).toEqual([newSessionRow()]);

    fireEvent.click(ottoRow());
    await waitFor(() => expect(currentPath).toBe("/otto"));
    expect(selectedElements()).toEqual([ottoRow()]);
  });
});
