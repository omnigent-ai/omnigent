// @vitest-environment-options {"url":"http://app.example.test/"}
// Guards shared-project discovery, owner filtering and revocation across real sidebar hooks.
import { chooseSidebarOwners } from "@/test/sidebarMockHelpers";
import { afterEach, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Link, MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { TooltipProvider } from "@/components/ui/tooltip";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { SidebarDataProvider } from "@/hooks/useSidebarData";
import { sidebarConfig } from "@/lib/sidebarConfig";
import { writeSidebarOwnerFilter } from "@/lib/sessionFilterPreferences";
import { ProjectHomeTitle, ProjectNewSessionButton } from "@/projectHome/ProjectHomeHeader";
import { ProjectHomePage } from "@/pages/ProjectHomePage";
import { resetLandingDraft } from "./NewChatDialog";
import { FACTORY_SHARED_PROJECT_KEY, useFactoryProject } from "@/projectHome/useFactoryProject";
import { Sidebar } from "./Sidebar";
import { SIDEBAR_ACTIVE_HIGHLIGHT } from "./sidebarStyles";

const activeHighlight = SIDEBAR_ACTIVE_HIGHLIGHT.split(" ");

function OpenProject() {
  const location = useLocation();
  const project = useFactoryProject("Shared launch plan");
  return (
    <>
      <output data-testid="opened-location">
        {location.pathname + location.search + location.hash}
      </output>
      <output data-testid="opened-project">
        {location.pathname.startsWith("/projects/")
          ? `${project.projectId}:${project.owner}:${project.canCreateSession}`
          : ""}
      </output>
    </>
  );
}

let client: QueryClient;
afterEach(() => {
  cleanup();
  client?.clear();
  resetLandingDraft();
  localStorage.clear();
  vi.unstubAllGlobals();
});

function renderSharedProjects(ownerFilter?: "mine" | "shared", factoryOn = false) {
  localStorage.clear();
  if (ownerFilter) writeSidebarOwnerFilter(ownerFilter);
  const sharing = {
    shared: true,
    sharedListFails: false,
    sharedListFailures: 0,
    sharedTwin: false,
  };
  const own = { id: "b".repeat(32), name: "Personal roadmap" };
  const other = {
    id: "a".repeat(32),
    name: "Shared launch plan",
    object: "project",
    config: {},
    shared: true,
    permission_level: 1,
    owner_id: "casey.morgan@example.test",
  };
  const mine = {
    id: "conv_mine",
    title: "My release notes",
    owner: "member@example.test",
    permission_level: 4,
    created_at: 1,
    updated_at: 1,
    labels: {},
  };
  const theirs = {
    ...mine,
    id: "conv_shared",
    title: "Shared review notes",
    owner: "owner@example.test",
    permission_level: 1,
  };
  const namesake = { id: "d".repeat(32), name: other.name };
  const page = (data: unknown[]) => ({ object: "list", data, has_more: false, last_id: null });
  // Shapes from the real-store route journey: owned folders and the separately authorized shared page.
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(
        input instanceof Request ? input.url : String(input),
        window.location.origin,
      );
      let body: unknown = page([]);
      let status = 200;
      if (url.pathname === "/v1/me") body = { user_id: "member@example.test" };
      else if (url.pathname === "/v1/sessions") {
        const visibility = url.searchParams.get("visibility");
        if (url.searchParams.has("project"))
          return new Response(JSON.stringify(page([])), { status: 200 });
        body = page(
          visibility === "archived"
            ? []
            : visibility === "mine"
              ? [mine]
              : visibility === "shared"
                ? sharing.shared
                  ? [theirs]
                  : []
                : sharing.shared
                  ? [mine, theirs]
                  : [mine],
        );
      } else if (url.pathname === "/v1/sessions/projects") body = [own, namesake];
      else if (url.pathname === `/v1/projects/${namesake.id}` && init?.method === "PATCH") {
        namesake.name = JSON.parse(String(init.body)).name;
        body = namesake;
      } else if (url.pathname === "/v1/projects/order")
        body = { sort_mode: "name", ordered_project_ids: [] };
      else if (url.pathname === "/v1/factory/shared-projects") {
        if (sharing.sharedListFails) {
          sharing.sharedListFailures += 1;
          return new Response("{}", { status: 500 });
        }
        const twin = { ...other, id: "e".repeat(32) };
        body = {
          object: "list",
          data: sharing.shared ? (sharing.sharedTwin ? [other, twin] : [other]) : [],
          next_cursor: null,
        };
      } else if (url.pathname === `/v1/projects/${namesake.id}/factory`) {
        body = { enabled: false, permission_level: 4, stages: { stages: [] } };
      } else if (url.pathname === `/v1/projects/${other.id}/factory`) {
        status = sharing.shared ? 200 : 404;
        body = sharing.shared
          ? { enabled: true, permission_level: 1, stages: { stages: [] } }
          : { error: { message: "Project not found" } };
      } else if (url.pathname === "/v1/user/settings") body = {};
      else if (url.pathname.endsWith("/tickets/summary")) body = { stages: [] };
      else if (url.pathname === "/v1/hosts") body = { hosts: [] };
      return new Response(JSON.stringify(body), {
        status,
        headers: { "Content-Type": "application/json" },
      });
    }),
  );
  client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  const sidebar = (
    <QueryClientProvider client={client}>
      <CapabilitiesProvider
        info={{
          ...FALLBACK_SERVER_INFO,
          factory_available: true,
          features: { sidebar_grouping_ui: true, project_kanban: true, factory: factoryOn },
        }}
      >
        <SidebarDataProvider config={{ ...sidebarConfig, sharedAvailable: true }}>
          <TooltipProvider>
            <MemoryRouter>
              <Sidebar open onClose={() => {}} />
              <OpenProject />
              <Link to="/projects/Shared%20launch%20plan">Name-only project link</Link>
              <Routes>
                <Route path="/projects/:projectName" element={<ProjectHomePage />} />
              </Routes>
            </MemoryRouter>
          </TooltipProvider>
        </SidebarDataProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>
  );
  const view = render(sidebar);
  const remount = () => {
    view.unmount();
    render(sidebar);
  };
  return { own, other, mine, theirs, namesake, sharing, remount };
}

// Guards listing shared projects with owners by default and keeping a picked owner; missed because tests always picked one.
it.each(["default", "remounted"])("lists marked shared projects with owners (%s)", async (mode) => {
  const { own, other, remount } = renderSharedProjects(undefined, true);
  if (mode === "remounted") {
    fireEvent.pointerDown(screen.getByTestId("session-filter"), { button: 0, ctrlKey: false });
    fireEvent.keyDown(screen.getByTestId("session-display-menu"), { key: "ArrowRight" });
    chooseSidebarOwners("shared");
    remount();
  }
  const shared = await screen.findByTitle(`Shared project: ${other.name}`);
  expect([
    screen.queryByRole("button", { name: own.name })?.compareDocumentPosition(shared) ?? null,
    shared.textContent,
    within(shared).queryByLabelText("Shared project") !== null,
  ]).toEqual([
    mode === "default" ? Node.DOCUMENT_POSITION_FOLLOWING : null,
    `${other.name}Casey Morgan`,
    true,
  ]);
});

// Guards a viewer with Factory off keeping "mine"; missed because "might be on" looks the same.
it("keeps a Factory-off viewer on their own projects without listing shared ones", async () => {
  const { own, other } = renderSharedProjects(undefined, false);
  await screen.findByRole("button", { name: own.name });
  expect(screen.queryByTitle(`Shared project: ${other.name}`)).toBeNull();
});

// Guards the default owner through New session; missed because an async lookup returned a detached link.
it("keeps shared projects listed after New session from the default view", async () => {
  const { other } = renderSharedProjects(undefined, true);
  await screen.findByTitle(`Shared project: ${other.name}`);
  fireEvent.click(screen.getByTestId("new-chat-button"));
  expect(localStorage.getItem("omnigent:sidebar-owner")).not.toBe("mine");
});

it("lists the server's shared projects only in the selected owner scope", async () => {
  const { own, other, mine, theirs } = renderSharedProjects("mine");
  const conversations = within(await screen.findByTestId("sidebar-conversation-list"));
  await conversations.findByRole("button", { name: own.name });
  await screen.findByText(mine.title);
  expect(screen.queryByText(theirs.title)).toBeNull();
  const openOwners = () => {
    fireEvent.pointerDown(screen.getByTestId("session-filter"), { button: 0, ctrlKey: false });
    const displayMenu = within(screen.getByRole("menu"));
    expect(displayMenu.getByRole("menuitemcheckbox", { name: "Archived" })).toBeInTheDocument();
    expect(displayMenu.getByTestId("session-property-visibility-menu")).toHaveTextContent(
      "Property visibility",
    );
    fireEvent.keyDown(displayMenu.getByTestId("session-display-menu"), { key: "ArrowRight" });
  };
  openOwners();
  chooseSidebarOwners("shared");
  await waitFor(() =>
    expect(screen.getByTitle(`Shared project: ${other.name}`)).toBeInTheDocument(),
  );
  expect(conversations.queryByRole("button", { name: own.name })).toBeNull();
  await screen.findByText(theirs.title);
  expect(screen.queryByText(mine.title)).toBeNull();
  openOwners();
  fireEvent.click(screen.getByTestId("session-owner-mine"));
  fireEvent.keyDown(document.activeElement!, { key: "Escape" });
  fireEvent.keyDown(document.activeElement!, { key: "Escape" });
  await conversations.findByRole("button", { name: own.name });
  await screen.findByText(mine.title);
  expect(screen.getByTitle(`Shared project: ${other.name}`)).toBeInTheDocument();
  expect(screen.getByText(theirs.title)).toBeInTheDocument();
  openOwners();
  chooseSidebarOwners("mine");
  expect(screen.queryByTitle(`Shared project: ${other.name}`)).toBeNull();
  expect(screen.queryByText(theirs.title)).toBeNull();
});

// Keeps board identity and revocation covered without replaying the owner-filter journey.
it("opens shared boards by ID or name and removes revoked access", async () => {
  const { other, namesake, sharing } = renderSharedProjects("shared");
  const sharedLink = await screen.findByTitle(`Shared project: ${other.name}`);
  expect(sharedLink).toHaveAttribute(
    "href",
    `/projects/Shared%20launch%20plan?projectId=${other.id}`,
  );
  fireEvent.click(sharedLink);
  await waitFor(() =>
    expect(screen.getByTestId("opened-project")).toHaveTextContent(`${other.id}:false:false`),
  );
  expect(sharedLink).toHaveAttribute("aria-current", "page");
  expect(sharedLink).toHaveClass(...activeHighlight);
  expect(await screen.findByTestId("factory-ticket-board")).toBeInTheDocument();
  expect(screen.queryByTestId("project-floating-composer")).toBeNull();
  fireEvent.pointerDown(screen.getByTestId("session-filter"), { button: 0, ctrlKey: false });
  fireEvent.keyDown(screen.getByTestId("session-display-menu"), { key: "ArrowRight" });
  fireEvent.click(screen.getByTestId("session-owner-mine"));
  fireEvent.keyDown(document.activeElement!, { key: "Escape" });
  fireEvent.keyDown(document.activeElement!, { key: "Escape" });
  const ownedNamesake = await screen.findByRole("button", { name: namesake.name });
  expect(ownedNamesake).not.toHaveAttribute("aria-current", "page");
  expect(sharedLink).toHaveAttribute("aria-current", "page");
  // By name alone the board opens the viewer's own namesake, so only that row is active.
  fireEvent.click(screen.getByRole("link", { name: "Name-only project link" }));
  await waitFor(() => expect(ownedNamesake).toHaveAttribute("aria-current", "page"));
  await waitFor(() =>
    expect(screen.getByTestId("opened-project")).toHaveTextContent("null:true:true"),
  );
  expect(sharedLink).not.toHaveAttribute("aria-current");
  expect(sharedLink).not.toHaveClass(activeHighlight[0]);
  fireEvent.doubleClick(ownedNamesake);
  const rename = screen.getByTestId("rename-project-inline-input");
  fireEvent.change(rename, { target: { value: "My renamed plan" } });
  fireEvent.keyDown(rename, { key: "Enter" });
  await screen.findByRole("button", { name: "My renamed plan" });
  // With no owned namesake left, the name alone opens the shared project.
  fireEvent.click(screen.getByRole("link", { name: "Name-only project link" }));
  await waitFor(() => expect(sharedLink).toHaveAttribute("aria-current", "page"));
  expect(sharedLink).toHaveClass(...activeHighlight);
  await waitFor(() =>
    expect(screen.getByTestId("opened-project")).toHaveTextContent(`${other.id}:false:false`),
  );
  expect(screen.getByRole("button", { name: "My renamed plan" })).not.toHaveAttribute(
    "aria-current",
    "page",
  );
  // A failed background refetch keeps the board on its last answer, and the row with it.
  sharing.sharedListFails = true;
  await act(async () => {
    await client.refetchQueries({ queryKey: FACTORY_SHARED_PROJECT_KEY });
  });
  expect(client.getQueryState([...FACTORY_SHARED_PROJECT_KEY, other.name])?.status).toBe("error");
  expect(sharing.sharedListFailures).toBeGreaterThan(0);
  expect(screen.getByTestId("opened-project")).toHaveTextContent(`${other.id}:false:false`);
  expect(sharedLink).toHaveAttribute("aria-current", "page");
  expect(sharedLink).toHaveClass(...activeHighlight);
  sharing.sharedListFails = false;
  fireEvent.click(sharedLink);
  expect(screen.getByTestId("opened-location")).toHaveTextContent(
    `/projects/Shared%20launch%20plan?projectId=${other.id}`,
  );
  await waitFor(() =>
    expect(screen.getByTestId("opened-project")).toHaveTextContent(`${other.id}:false:false`),
  );
  // Back on the name alone, a second shared project with that name makes it ambiguous: the
  // board drops its last answer and says so, and no shared row stays active.
  fireEvent.click(screen.getByRole("link", { name: "Name-only project link" }));
  await waitFor(() => expect(sharedLink).toHaveAttribute("aria-current", "page"));
  sharing.sharedTwin = true;
  await act(async () => {
    await client.invalidateQueries({ queryKey: FACTORY_SHARED_PROJECT_KEY });
  });
  await waitFor(() =>
    expect(screen.getByTestId("opened-project")).toHaveTextContent("null:false:false"),
  );
  expect(await screen.findByText(/More than one shared project has this name/)).toBeVisible();
  expect(sharedLink).not.toHaveAttribute("aria-current");
  expect(sharedLink).not.toHaveClass(activeHighlight[0]);
  sharing.sharedTwin = false;
  fireEvent.click(sharedLink);
  await waitFor(() =>
    expect(screen.getByTestId("opened-project")).toHaveTextContent(`${other.id}:false:false`),
  );
  sharing.shared = false;
  await act(async () => {
    await client.invalidateQueries();
  });
  await waitFor(() => expect(screen.queryByTitle(`Shared project: ${other.name}`)).toBeNull());
  await waitFor(() =>
    expect(screen.getByTestId("opened-project")).toHaveTextContent("null:false:false"),
  );
});

// A stale name plus an owned ID must keep mutations and session defaults away from a namesake.
it.each(["rename", "delete", "create"] as const)(
  "keeps %s scoped to the owned ID in a stale project URL",
  async (action) => {
    const current = {
      id: "a".repeat(32),
      name: "Current",
      config: {
        host_id: "host_current",
        workspace: "/workspaces/current",
        agent_id: "agent_current",
      },
    };
    const namesake = {
      id: "b".repeat(32),
      name: "Old",
      config: { host_id: "host_wrong", workspace: "/workspaces/wrong", agent_id: "agent_wrong" },
    };
    const info = {
      ...FALLBACK_SERVER_INFO,
      factory_available: true,
      features: { factory: true, quick_pick_palette: true },
    };
    let created: Record<string, unknown> | undefined;
    const projects = [current, namesake];
    const sessions = projects.map((project, index) => ({
      id: `session_${index}`,
      title: `${project.name} notes`,
      project_id: project.id,
      archived: false,
      owner: "member@example.test",
      permission_level: 4,
      created_at: 1,
      updated_at: 1,
      labels: { omni_project: project.name } as Record<string, string>,
    }));
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = new URL(
          input instanceof Request ? input.url : String(input),
          window.location.origin,
        );
        const project = projects.find((p) => url.pathname === `/v1/projects/${p.id}`);
        const session = sessions.find((s) => url.pathname === `/v1/sessions/${s.id}`);
        let body: unknown = { data: [], has_more: false };
        if (url.pathname === "/v1/info") body = info;
        else if (url.pathname === "/v1/hosts")
          body = {
            hosts: projects.map((p) => ({
              host_id: p.config.host_id,
              name: p.name + " machine",
              owner: "member@example.test",
              status: "online",
            })),
          };
        else if (url.pathname === "/v1/agents")
          body = {
            data: projects.map((p) => ({
              id: p.config.agent_id,
              name: p.name.toLowerCase() + "_helper",
              harness: null,
              builtin: true,
            })),
            has_more: false,
          };
        else if (url.pathname.endsWith("/skills")) body = { skills: [] };
        else if (url.pathname === "/v1/sessions/projects") body = projects;
        else if (url.pathname === "/v1/me") body = { user_id: "member@example.test" };
        else if (project) {
          if (init?.method === "PATCH") Object.assign(project, JSON.parse(String(init.body)));
          if (init?.method === "DELETE") projects.splice(projects.indexOf(project), 1);
          body = project;
        } else if (session && init?.method === "PATCH") {
          const patch = JSON.parse(String(init.body));
          const labels = { ...session.labels, ...patch.labels };
          if (labels.omni_project === "") delete labels.omni_project;
          Object.assign(session, patch, { labels });
          body = session;
        } else if (url.pathname === "/v1/sessions") {
          if (init?.method === "POST") {
            created = JSON.parse(String(init.body));
            body = { id: "created_session" };
          } else {
            const name = url.searchParams.get("project");
            body = {
              data: sessions.filter((s) => s.labels.omni_project === name),
              has_more: false,
            };
          }
        } else if (url.pathname.endsWith("/factory"))
          body = { enabled: true, permission_level: 4, stages: { stages: [] } };
        else if (url.pathname.endsWith("/tickets/summary")) body = { stages: [] };
        else if (url.pathname.endsWith("/tickets:delete-all"))
          body = { deleted: 0, removed_rows: 0, remaining: 0 };
        else if (url.pathname === "/v1/user/settings") body = {};
        return new Response(JSON.stringify(body), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }),
    );
    client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    render(
      <QueryClientProvider client={client}>
        <CapabilitiesProvider info={info}>
          <SidebarDataProvider config={sidebarConfig}>
            <TooltipProvider>
              <MemoryRouter
                initialEntries={[`/projects/Old?projectId=${current.id}&filter=open#draft`]}
              >
                <Routes>
                  <Route
                    path="/projects/:projectName"
                    element={
                      <>
                        <ProjectHomeTitle projectName="Old" />
                        {action === "create" && (
                          <>
                            <Link to="/projects/Current">Name-only project link</Link>
                            <Link
                              to={`/projects/Current?projectId=${current.id}&filter=open#draft`}
                            >
                              Owned-ID project link
                            </Link>
                            <ProjectNewSessionButton projectName="Old" canCreateSession />
                            <ProjectHomePage />
                          </>
                        )}
                      </>
                    }
                  />
                </Routes>
                <OpenProject />
              </MemoryRouter>
            </TooltipProvider>
          </SidebarDataProvider>
        </CapabilitiesProvider>
      </QueryClientProvider>,
    );
    if (action === "create") {
      await screen.findByTestId("factory-ticket-board");
      fireEvent.click(await screen.findByRole("button", { name: "New session" }));
      const composer = await screen.findByTestId("project-floating-composer");
      expect(
        await within(composer).findByRole("textbox", { name: "Start a new session in Current" }),
      ).toBeVisible();
      await waitFor(() =>
        expect(within(composer).getByTestId("new-chat-landing-host-chip")).toHaveAccessibleName(
          /Current machine/,
        ),
      );
      expect(
        await within(composer).findByTestId("new-chat-landing-workspace-chip"),
      ).toHaveTextContent("current");
      expect(
        await within(composer).findByTestId("new-chat-landing-agent-select"),
      ).toHaveTextContent("Current_helper");
      expect(screen.getByTestId("opened-location")).toHaveTextContent(
        `/projects/Current?projectId=${current.id}&filter=open#draft`,
      );
      fireEvent.change(within(composer).getByTestId("new-chat-landing-input"), {
        target: { value: "Use the selected project's defaults" },
      });
      for (const name of ["Name-only project link", "Owned-ID project link"]) {
        fireEvent.click(screen.getByRole("link", { name }));
        expect(screen.getByTestId("project-floating-composer")).toBe(composer);
        expect(within(composer).getByTestId("new-chat-landing-input")).toHaveValue(
          "Use the selected project's defaults",
        );
      }
      fireEvent.click(within(composer).getByTestId("new-chat-landing-submit"));
      await waitFor(() =>
        expect(created).toMatchObject({ project_id: current.id, host_id: current.config.host_id }),
      );
      expect(created).not.toHaveProperty("agent_id");
      expect(created).not.toHaveProperty("workspace");
      return;
    }
    fireEvent.pointerDown(await screen.findByTestId("project-home-actions"), {
      button: 0,
      ctrlKey: false,
    });
    fireEvent.click(
      screen.getByRole("menuitem", {
        name: action === "rename" ? "Rename project" : "Delete project",
      }),
    );
    if (action === "rename") {
      const dialog = await screen.findByRole("dialog", { name: "Rename project" });
      fireEvent.change(within(dialog).getByRole("textbox"), { target: { value: "Renamed" } });
      fireEvent.click(within(dialog).getByTestId("rename-project-confirm"));
      await waitFor(() =>
        expect(screen.queryByRole("dialog", { name: "Rename project" })).toBeNull(),
      );
      expect(current.name).toBe("Renamed");
      expect(sessions[0].labels.omni_project).toBeUndefined();
      expect(sessions[0].project_id).toBe(current.id);
    } else {
      const dialog = await screen.findByRole("dialog", { name: "Delete project?" });
      fireEvent.click(within(dialog).getByRole("button", { name: "Delete project" }));
      await waitFor(() => expect(projects).not.toContain(current));
      expect(sessions[0].archived).toBe(true);
      expect(sessions[0].project_id).toBe("");
    }
    expect(projects).toContain(namesake);
    expect(namesake.name).toBe("Old");
    expect(sessions[1]).toMatchObject({
      project_id: namesake.id,
      archived: false,
      labels: { omni_project: "Old" },
    });
  },
);
