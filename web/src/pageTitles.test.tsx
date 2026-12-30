// Guards each top-level page naming its browser tab before its data loads.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render } from "@testing-library/react";
import type { ComponentType } from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SidebarDataProvider } from "@/hooks/useSidebarData";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { ApprovePage } from "@/pages/ApprovePage";
import { FailuresPage } from "@/pages/FailuresPage";
import { InboxPage } from "@/pages/InboxPage";
import { LoginPage } from "@/pages/LoginPage";
import { MainSessionPage } from "@/pages/MainSessionPage";
import { NotFoundPage } from "@/pages/NotFoundPage";
import { ProjectHomePage } from "@/pages/ProjectHomePage";
import { RegisterPage } from "@/pages/RegisterPage";
import { SettingsPage } from "@/pages/SettingsPage";
import { SetupPage } from "@/pages/SetupPage";
import { TasksPage } from "@/pages/TasksPage";
import { UsagePage } from "@/pages/UsagePage";
import { WorkflowsPage } from "@/pages/WorkflowsPage";
import { SpaceListPage } from "@/spaces/ui/SpaceListPage";
import { SpaceStartPage } from "@/spaces/ui/SpaceStart";

vi.mock("@/lib/analytics", () => ({
  useOmnigentPageView: vi.fn(),
  useOmnigentAnalytics: () => ({ trackClick: vi.fn() }),
}));

const PAGES: { path: string; route: string; Page: ComponentType; title: string }[] = [
  { path: "/inbox", route: "/inbox", Page: InboxPage, title: "Inbox" },
  { path: "/failures", route: "/failures", Page: FailuresPage, title: "Failures" },
  { path: "/main", route: "/main", Page: MainSessionPage, title: "Main session" },
  { path: "/tasks", route: "/tasks", Page: TasksPage, title: "Automations" },
  { path: "/workflows", route: "/workflows", Page: WorkflowsPage, title: "Workflows" },
  { path: "/space", route: "/space", Page: SpaceListPage, title: "Spaces" },
  { path: "/space/new", route: "/space/new", Page: SpaceStartPage, title: "New space" },
  { path: "/usage", route: "/usage", Page: UsagePage, title: "Usage" },
  { path: "/missing", route: "*", Page: NotFoundPage, title: "Page not found" },
  { path: "/login", route: "/login", Page: LoginPage, title: "Sign in · Omnigent" },
  {
    path: "/register",
    route: "/register",
    Page: RegisterPage,
    title: "Create your account · Omnigent",
  },
  {
    path: "/setup",
    route: "/setup",
    Page: SetupPage,
    title: "Create the admin account · Omnigent",
  },
  {
    path: "/approve/s1/e1",
    route: "/approve/:sessionId/:elicitationId",
    Page: ApprovePage,
    title: "Approval request",
  },
  { path: "/settings", route: "/settings/*", Page: SettingsPage, title: "General · Settings" },
  {
    path: "/settings/appearance",
    route: "/settings/*",
    Page: SettingsPage,
    title: "Appearance · Settings",
  },
  // Without Factory, a project shows its sessions board.
  {
    path: "/projects/Payments",
    route: "/projects/:projectName",
    Page: ProjectHomePage,
    title: "Payments · Board",
  },
];

describe("page tab titles", () => {
  beforeEach(() => {
    document.title = "Previous page";
    // Pages stay loading: each one titles its tab before any of its data arrives.
    vi.stubGlobal(
      "fetch",
      vi.fn(() => new Promise(() => {})),
    );
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it.each(PAGES)("$path is titled $title", ({ path, route, Page, title }) => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <CapabilitiesProvider info={FALLBACK_SERVER_INFO}>
          <MemoryRouter initialEntries={[path]}>
            <SidebarDataProvider>
              <Routes>
                <Route path={route} element={<Page />} />
              </Routes>
            </SidebarDataProvider>
          </MemoryRouter>
        </CapabilitiesProvider>
      </QueryClientProvider>,
    );
    expect(document.title).toBe(title);
  });
});
