// @vitest-environment-options {"url":"http://app.example.test/"}
// Guards shared-project discovery, owner filtering and revocation across real sidebar hooks.
import { chooseSidebarOwners } from "@/test/sidebarMockHelpers";
import { afterEach, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Link, MemoryRouter, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import { useState } from "react";
import { TooltipProvider } from "@/components/ui/tooltip";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { SessionUpdatesProvider } from "@/hooks/SessionUpdatesProvider";
import { factoryKeys, type IdentityPage, type ProjectIdentity } from "@/lib/factoryApi";
import { sessionUpdatesSocket } from "@/lib/sessionUpdatesSocket";
import { wireListRow, WIRE_STREAMED_ROW } from "@/test/sessionListWire";
import { SidebarDataProvider } from "@/hooks/useSidebarData";
import type { Conversation } from "@/hooks/useConversations";
import { writeProjectFolderCollapse } from "@/lib/projectFolderPaginationPreferences";
import { sidebarConfig } from "@/lib/sidebarConfig";
import { DEFAULT_SIDEBAR_VIEW, writeSidebarViewPreferences } from "@/lib/sidebarViewPreferences";
import { projectByIdKey } from "@/lib/projectsApi";
import { readSidebarOwnerFilter, writeSidebarOwnerFilter } from "@/lib/sessionFilterPreferences";
import { ProjectHomeTitle, ProjectNewSessionButton } from "@/projectHome/ProjectHomeHeader";
import { ProjectHomePage } from "@/pages/ProjectHomePage";
import { resetLandingDraft } from "./NewChatDialog";
import { FACTORY_SHARED_PROJECT_KEY, useFactoryProject } from "@/projectHome/useFactoryProject";
import { Sidebar } from "./Sidebar";
import { SIDEBAR_ACTIVE_HIGHLIGHT } from "./sidebarStyles";
import { EXPANDED_PROJECT_SECTIONS_STORAGE_KEY } from "./sidebarNav";
import { FactoryTeamPanel } from "@/projectHome/FactoryTeamPanel";
import { useSidebarSharedTeamSessions } from "@/projectHome/useFactorySessionRole";

const activeHighlight = SIDEBAR_ACTIVE_HIGHLIGHT.split(" ");

function TeamPinControls({ projectId }: { projectId: string }) {
  const [open, setOpen] = useState(false);
  const navigate = useNavigate();
  return open ? (
    <FactoryTeamPanel
      projectId={projectId}
      reviewerSetupNeeded={false}
      focusOnOpen={false}
      onClose={() => setOpen(false)}
      onEditTeam={() => {}}
      onOpenSession={(role) => navigate(`/c/${role.active_session_id}`)}
    />
  ) : (
    <button type="button" onClick={() => setOpen(true)}>
      Open pin controls
    </button>
  );
}

function OpenProject() {
  const location = useLocation();
  return (
    <>
      <output data-testid="opened-location">
        {location.pathname + location.search + location.hash}
      </output>
      <Routes>
        <Route path="/projects/:projectName" element={<OpenProjectDetails />} />
      </Routes>
    </>
  );
}

function OpenProjectDetails() {
  const project = useFactoryProject("Shared launch plan");
  return (
    <output data-testid="opened-project">
      {`${project.projectId}:${project.owner}:${project.canCreateSession}`}
    </output>
  );
}

// Only the transport is replaced; the watch registry, socket and provider stay real.
class SidebarSocket {
  static OPEN = 1;
  static instances: SidebarSocket[] = [];
  readyState = 0;
  onopen: (() => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  onerror: (() => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  sent: { session_ids: string[] }[] = [];
  constructor() {
    SidebarSocket.instances.push(this);
  }
  send(message: string) {
    this.sent.push(JSON.parse(message));
  }
  open() {
    this.readyState = SidebarSocket.OPEN;
    this.onopen?.();
  }
  close() {
    this.readyState = 3;
  }
  emit(frame: unknown) {
    this.onmessage?.({ data: JSON.stringify(frame) } as MessageEvent);
  }
}

let client: QueryClient;
afterEach(() => {
  cleanup();
  sessionUpdatesSocket.stop();
  SidebarSocket.instances = [];
  client?.clear();
  resetLandingDraft();
  localStorage.clear();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

function AdditionalRosterWatch({ projectId }: { projectId: string }) {
  useSidebarSharedTeamSessions(projectId, true, "owner@example.test");
  return null;
}

function renderSharedProjects(
  ownerFilter?: "mine" | "shared" | "all",
  factoryOn = false,
  stream = false,
  teamScope?: "owned" | "shared",
  showHarness = false,
  additionalProjects?: string[],
) {
  localStorage.clear();
  writeSidebarViewPreferences({ ...DEFAULT_SIDEBAR_VIEW, show: showHarness ? ["harness"] : [] });
  if (ownerFilter) writeSidebarOwnerFilter(ownerFilter);
  const sharing = {
    requests: [] as string[],
    shared: true,
    sharedListRequests: 0,
    sharedListFails: false,
    sharedListFailures: 0,
    sharedTwin: false,
    identityRequests: [] as string[],
    sessionDetailRequests: [] as string[],
    sessionRequests: [] as string[],
    identities: [] as unknown[],
    identityFailure: 0,
    ownedIdentities: [] as unknown[],
    ownedRoleProjectId: "d".repeat(32),
    ownedFactory: false,
    loadedOwnedSessions: [] as Conversation[],
    loadedSharedSessions: [] as Conversation[],
    ownedProjectSessions: [] as unknown[],
    ownedProjectCursor: null as string | null,
    identityWait: null as Promise<void> | null,
    moves: [] as { id: string; project_id: string }[],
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
      sharing.requests.push(url.pathname + url.search);
      let body: unknown = page([]);
      if (/^\/v1\/sessions\/(lead|approval|question)(\/|$)/.test(url.pathname))
        sharing.sessionDetailRequests.push(url.pathname + url.search);
      let status = 200;
      if (url.pathname === "/v1/me") body = { user_id: "member@example.test" };
      else if (url.pathname === `/v1/sessions/${mine.id}` && init?.method === "PATCH") {
        const update = JSON.parse(String(init.body));
        sharing.moves.push({ id: mine.id, project_id: update.project_id });
        body = Object.assign(mine, update);
      } else if (url.pathname === "/v1/sessions") {
        sharing.sessionRequests.push(url.pathname + url.search);
        const visibility = url.searchParams.get("visibility");
        if (url.searchParams.has("project"))
          return Response.json(
            url.searchParams.get("project") === namesake.name
              ? {
                  ...page(sharing.ownedProjectSessions),
                  has_more: sharing.ownedProjectCursor !== null,
                  last_id: sharing.ownedProjectCursor,
                }
              : page([]),
          );
        body = page(
          visibility === "archived"
            ? []
            : visibility === "mine"
              ? [mine, ...sharing.loadedOwnedSessions]
              : visibility === "shared"
                ? sharing.shared
                  ? [theirs, ...sharing.loadedSharedSessions]
                  : []
                : sharing.shared
                  ? [mine, ...sharing.loadedOwnedSessions, theirs, ...sharing.loadedSharedSessions]
                  : [mine, ...sharing.loadedOwnedSessions],
        );
      } else if (url.pathname === "/v1/sessions/projects") body = [own, namesake];
      else if (url.pathname === "/v1/projects") body = page([own, namesake]);
      else if (url.pathname === `/v1/projects/${namesake.id}` && init?.method === "PATCH") {
        namesake.name = JSON.parse(String(init.body)).name;
        body = namesake;
      } else if (url.pathname === "/v1/projects/order")
        body = { sort_mode: "name", ordered_project_ids: [] };
      else if (url.pathname === `/v1/projects/${other.id}`) {
        status = sharing.shared ? 200 : 404;
        body = sharing.shared ? other : { error: { message: "Project not found" } };
      } else if (url.pathname === "/v1/factory/shared-projects") {
        sharing.sharedListRequests += 1;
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
      } else if (url.pathname === `/v1/projects/${sharing.ownedRoleProjectId}/factory`) {
        body = { enabled: sharing.ownedFactory, permission_level: 4, stages: { stages: [] } };
      } else if (url.pathname === `/v1/projects/${sharing.ownedRoleProjectId}/identities`) {
        body = { data: sharing.ownedIdentities, next_cursor: null };
      } else if (url.pathname === `/v1/projects/${other.id}/factory`) {
        status = sharing.shared ? 200 : 404;
        body = sharing.shared
          ? { enabled: true, permission_level: 1, stages: { stages: [] } }
          : { error: { message: "Project not found" } };
      } else if (url.pathname === `/v1/projects/${other.id}/identities`) {
        sharing.identityRequests.push(url.pathname + url.search);
        await sharing.identityWait;
        status = sharing.identityFailure || 200;
        body =
          status === 200
            ? { data: sharing.identities, next_cursor: null }
            : { error: { message: "Roster unavailable" } };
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
  const content = (
    <>
      {additionalProjects?.map((projectId) => (
        <AdditionalRosterWatch key={projectId} projectId={projectId} />
      ))}
      <Sidebar open onClose={() => {}} />
      <OpenProject />
      {teamScope && <TeamPinControls projectId={teamScope === "shared" ? other.id : namesake.id} />}
      <Link to="/projects/Shared%20launch%20plan">Name-only project link</Link>
      <Link to={`/projects/Shared%20launch%20plan?projectId=${other.id}`}>Open shared project</Link>
      <Link to="/c/shared_session">Open shared session</Link>
      <Link to="/">Leave project</Link>
      <Routes>
        <Route path="/projects/:projectName" element={<ProjectHomePage />} />
      </Routes>
    </>
  );
  const routedContent = stream ? (
    <SessionUpdatesProvider>{content}</SessionUpdatesProvider>
  ) : (
    content
  );
  const features = { sidebar_grouping_ui: true, project_kanban: true, factory: factoryOn };
  const sidebar = (overrides: Record<string, boolean> = {}) => (
    <QueryClientProvider client={client}>
      <CapabilitiesProvider
        info={{
          ...FALLBACK_SERVER_INFO,
          factory_available: true,
          features: { ...features, ...overrides },
        }}
      >
        <SidebarDataProvider config={{ ...sidebarConfig, sharedAvailable: true }}>
          <TooltipProvider>
            <MemoryRouter>
              <Routes>
                <Route path="/c/:conversationId/*" element={routedContent} />
                <Route path="*" element={routedContent} />
              </Routes>
            </MemoryRouter>
          </TooltipProvider>
        </SidebarDataProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>
  );
  const view = render(sidebar());
  const updateDefault = (enabled: boolean) =>
    view.rerender(sidebar({ sidebar_owner_filter_all_default: enabled }));
  const updateFeatures = (overrides: Record<string, boolean>) => view.rerender(sidebar(overrides));
  const remount = (cold = false) => {
    view.unmount();
    if (cold) {
      client.clear();
      client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
    }
    render(sidebar());
  };
  return { own, other, mine, theirs, namesake, sharing, remount, updateDefault, updateFeatures };
}

it.each(["shared", "owned"] as const)(
  "shows %s project activity for a Lead-only roster and hidden working roles without new reads",
  async (scope) => {
    vi.stubGlobal("WebSocket", SidebarSocket);
    const { other, namesake, mine, sharing, updateFeatures } = renderSharedProjects(
      "all",
      true,
      true,
    );
    await screen.findByText(mine.title);
    const sharedLink = await screen.findByTitle(`Shared project: ${other.name}`);
    const projectId = scope === "shared" ? other.id : namesake.id;
    const header =
      scope === "shared" ? sharedLink : screen.getByRole("button", { name: namesake.name });
    const rosterKey = factoryKeys.identities(projectId);
    const lead = {
      id: "orchestrator",
      name: "Lead",
      is_lead: true,
      active_session_id: "lead",
      active_session: {
        id: "lead",
        title: "Lead",
        state: "running",
        pending_elicitations_count: 0,
        blocked_on: null,
        updated_at: 1,
      },
    };
    const activityReads = () =>
      sharing.requests.filter((path) => /\/(identities|factory|sessions)(\?|$)/.test(path));
    sharing.identities = [lead];
    sharing.ownedFactory = true;
    sharing.ownedIdentities = [lead];
    act(() => {
      client.setQueryData(factoryKeys.settings(projectId), { enabled: true });
      client.setQueryData(rosterKey, { data: [lead], next_cursor: null });
    });
    if (scope === "shared") {
      fireEvent.click(screen.getByRole("button", { name: `Expand shared project ${other.name}` }));
    } else {
      sharing.loadedOwnedSessions = [
        wireListRow("lead-child", {
          project_id: projectId,
          owner: mine.owner,
          parent_session_id: "lead",
        }) as Conversation,
      ];
      await act(() => client.invalidateQueries({ queryKey: ["conversations"] }));
    }
    await waitFor(() => expect(within(header).getByLabelText("Session running")).toBeVisible());
    expect(within(header).getByTestId("running-dot")).toHaveClass("animate-spin");
    expect(within(header).getByTestId("running-dot").closest(".w-6")).not.toBeNull();
    if (scope === "shared") {
      expect(within(header).getByTestId("running-dot").closest(".w-6")).toHaveClass(
        "absolute",
        "right-1",
      );
    }
    const before = activityReads();
    if (scope === "shared") {
      fireEvent.click(
        screen.getByRole("button", { name: `Collapse shared project ${other.name}` }),
      );
      expect(within(header).queryByTestId("running-dot")).toBeNull();
      expect(client.getQueryData<IdentityPage>(rosterKey)?.data[0].active_session?.state).toBe(
        "running",
      );
      act(() =>
        client.setQueryData(rosterKey, {
          data: [
            {
              ...lead,
              active_session: { ...lead.active_session, pending_elicitations_count: 1 },
            },
          ],
          next_cursor: null,
        }),
      );
      await waitFor(() => expect(within(header).getByText("Needs response")).toBeVisible());
      expect(within(header).queryByTestId("running-dot")).toBeNull();
      act(() => client.setQueryData(rosterKey, { data: [lead], next_cursor: null }));
      await waitFor(() => expect(within(header).queryByText("Needs response")).toBeNull());
      expect(within(header).queryByTestId("running-dot")).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: `Expand shared project ${other.name}` }));
      await waitFor(() => expect(within(header).getByLabelText("Session running")).toBeVisible());
    }
    const idleLead = { ...lead, active_session: { ...lead.active_session, state: "idle" } };
    act(() => client.setQueryData(rosterKey, { data: [idleLead], next_cursor: null }));
    await waitFor(() => expect(within(header).queryByTestId("running-dot")).toBeNull());
    expect(within(header).queryByText("Idle")).toBeNull();
    const worker = {
      ...lead,
      id: "builder",
      name: "Builder",
      is_lead: false,
      active_session_id: "builder-session",
      active_session: { ...lead.active_session, id: "builder-session", title: "Builder" },
    };
    act(() => client.setQueryData(rosterKey, { data: [idleLead, worker], next_cursor: null }));
    await waitFor(() => expect(within(header).getByLabelText("Session running")).toBeVisible());
    if (scope === "shared") {
      fireEvent.click(
        screen.getByRole("button", { name: `Collapse shared project ${other.name}` }),
      );
      expect(within(header).queryByTestId("running-dot")).toBeNull();
      expect(client.getQueryData<IdentityPage>(rosterKey)?.data[1].active_session?.state).toBe(
        "running",
      );
    }
    updateFeatures({ factory: false });
    expect(within(header).queryByTestId("running-dot")).toBeNull();
    expect(activityReads()).toEqual(before);
  },
);

it("uses loaded role activity before visibility filtering with a summary-less roster", async () => {
  const { mine, namesake, sharing } = renderSharedProjects("all", true);
  await screen.findByText(mine.title);
  const header = screen.getByRole("button", { name: namesake.name });
  const row = wireListRow("loaded-lead", {
    project_id: namesake.id,
    owner: mine.owner,
    labels: { "omnigent.project_identity_id": "orchestrator" },
    status: "running",
  }) as Conversation;
  sharing.ownedFactory = true;
  sharing.loadedOwnedSessions = [row];
  await act(() => client.invalidateQueries({ queryKey: ["conversations"] }));
  await waitFor(() => expect(within(header).getByLabelText("Session running")).toBeVisible());
  expect(
    client.getQueryData<IdentityPage>(factoryKeys.identities(namesake.id))?.data ?? [],
  ).toEqual([]);
  const worker = wireListRow("loaded-worker", {
    project_id: namesake.id,
    owner: mine.owner,
    title: "Hidden loaded worker",
    labels: { "omnigent.project_identity_id": "builder" },
    status: "running",
  }) as Conversation;
  sharing.ownedIdentities = [
    { id: "orchestrator", name: "Lead", is_lead: true, active_session_id: row.id },
    { id: "builder", name: "Builder", is_lead: false, active_session_id: worker.id },
  ];
  act(() => {
    client.setQueryData(factoryKeys.identities(namesake.id), {
      data: sharing.ownedIdentities,
      next_cursor: null,
    });
  });
  sharing.loadedOwnedSessions = [{ ...row, status: "idle" }, worker];
  await act(() => client.invalidateQueries({ queryKey: ["conversations"] }));
  await waitFor(() => expect(within(header).getByLabelText("Session running")).toBeVisible());
  fireEvent.click(header.querySelector("[data-section-toggle]")!);
  const leadRow = (await screen.findByText(row.title!)).closest("li")!;
  await waitFor(() => {
    expect(within(leadRow).queryByTestId("running-dot")).toBeNull();
    expect(within(header).getByLabelText("Session running")).toBeVisible();
  });
  // Component tests do not apply Tailwind hover rules; assert their scope directly.
  const spinnerSlot = within(header).getByTestId("running-dot").closest(".w-6")!;
  expect(spinnerSlot).toHaveClass("md:group-hover/header:opacity-0");
  expect(spinnerSlot).not.toHaveClass("md:group-hover/section:opacity-0");
  expect(screen.queryByText(worker.title!)).toBeNull();
  fireEvent.click(header.querySelector("[data-section-toggle]")!);
  expect(within(header).getByLabelText("Session running")).toBeVisible();
  expect(within(header).getByTestId("running-dot").closest(".w-6")).toHaveClass(
    "md:group-hover/section:opacity-0",
  );
  sharing.loadedOwnedSessions = sharing.loadedOwnedSessions.map((session) => ({
    ...session,
    status: "idle",
  }));
  await act(() => client.invalidateQueries({ queryKey: ["conversations"] }));
  await waitFor(() => expect(within(header).queryByTestId("running-dot")).toBeNull());
});

it.each([
  ["owned", "error", false],
  ["owned", "error", true],
  ["owned", "awaiting", false],
  ["owned", "awaiting", true],
  ["shared", "awaiting", false],
] as const)(
  "shows running %s project activity over %s rows, except collapsed awaiting (expanded: %s)",
  async (scope, marker, expanded) => {
    vi.stubGlobal("WebSocket", SidebarSocket);
    const { mine, namesake, other, sharing } = renderSharedProjects("all", true, true);
    await screen.findByText(mine.title);
    const shared = scope === "shared";
    const projectId = shared ? other.id : namesake.id;
    const header = shared
      ? await screen.findByTitle(`Shared project: ${other.name}`)
      : screen.getByRole("button", { name: namesake.name });
    const lead = wireListRow("idle-lead", {
      project_id: projectId,
      owner: mine.owner,
      labels: { "omnigent.project_identity_id": "orchestrator" },
    });
    const markedRow = wireListRow(`marked-${marker}-${expanded}`, {
      project_id: projectId,
      owner: mine.owner,
      status: marker === "error" ? "failed" : "idle",
      pending_elicitations_count: marker === "awaiting" ? 1 : 0,
    });
    sharing.ownedFactory = true;
    const loadedRows = [lead, markedRow];
    const builder = {
      id: "builder",
      name: "Builder",
      is_lead: false,
      active_session_id: "hidden-worker",
      active_session: {
        id: "hidden-worker",
        title: "Hidden worker",
        state: "idle",
        pending_elicitations_count: 0,
        blocked_on: null,
        updated_at: 1,
      },
    };
    const roles = [
      { id: "orchestrator", name: "Lead", is_lead: true, active_session_id: lead.id },
      builder,
    ];
    if (shared) {
      roles.push({
        id: "reviewer",
        name: "Reviewer",
        is_lead: false,
        active_session_id: markedRow.id,
      });
      sharing.identities = roles;
      sharing.loadedSharedSessions = loadedRows.map((row) => ({ ...row, owner: other.owner_id }));
      sharing.loadedSharedSessions.push(
        wireListRow("hidden-worker", {
          project_id: projectId,
          owner: other.owner_id,
          labels: { "omnigent.project_identity_id": "builder" },
        }),
      );
    } else {
      sharing.ownedIdentities = roles;
      sharing.loadedOwnedSessions = loadedRows;
      sharing.ownedProjectSessions = loadedRows;
    }
    act(() => {
      client.setQueryData(factoryKeys.settings(projectId), { enabled: true });
      client.setQueryData(factoryKeys.identities(projectId), {
        data: roles,
        next_cursor: null,
      });
    });
    await act(() => client.invalidateQueries({ queryKey: ["conversations"] }));
    const markerLabel = {
      error: "Latest message is an error",
      awaiting: "1 approval prompt waiting",
    }[marker];
    await waitFor(() => expect(within(header).getByLabelText(markerLabel)).toBeVisible());
    expect(within(header).queryByTestId("running-dot")).toBeNull();
    const runningRoles = roles.map((role) =>
      role.id === builder.id
        ? { ...builder, active_session: { ...builder.active_session, state: "running" } }
        : role,
    );
    if (shared) {
      sharing.identities = runningRoles;
      sharing.loadedSharedSessions = sharing.loadedSharedSessions.map((row) =>
        row.id === "hidden-worker" ? { ...row, status: "running" } : row,
      );
      await act(() => client.invalidateQueries({ queryKey: ["conversations"] }));
    } else sharing.ownedIdentities = runningRoles;
    act(() => {
      client.setQueryData(factoryKeys.identities(projectId), {
        data: runningRoles,
        next_cursor: null,
      });
    });
    if (expanded) {
      const toggle = shared
        ? screen.getByRole("button", { name: `Expand shared project ${other.name}` })
        : header;
      fireEvent.click(shared ? toggle : header.querySelector("[data-section-toggle]")!);
      expect(toggle).toHaveAttribute("aria-expanded", "true");
      const row = (await screen.findByText(markedRow.title!)).closest("li")!;
      expect(
        within(row).getByLabelText(
          marker === "awaiting" ? "1 approval prompt waiting" : "Latest message is an error",
        ),
      ).toBeVisible();
    }
    expect(screen.queryByText(builder.active_session.title)).toBeNull();
    if (marker === "awaiting" && !expanded) {
      await waitFor(() => expect(within(header).getByText("Needs response")).toBeVisible());
      expect(within(header).queryByTestId("running-dot")).toBeNull();
      if (shared) {
        fireEvent.click(
          screen.getByRole("button", { name: `Expand shared project ${other.name}` }),
        );
        await waitFor(() => expect(within(header).getByLabelText("Session running")).toBeVisible());
        expect(within(header).queryByText("Needs response")).toBeNull();
        const row = (await within(header.closest("section")!).findByText(markedRow.title!)).closest(
          "li",
        )!;
        expect(within(row).getByLabelText("1 approval prompt waiting")).toBeVisible();
        fireEvent.click(
          screen.getByRole("button", { name: `Collapse shared project ${other.name}` }),
        );
        await waitFor(() => expect(within(header).getByText("Needs response")).toBeVisible());
        expect(within(header).queryByTestId("running-dot")).toBeNull();
      }
    } else {
      await waitFor(() => expect(within(header).getByLabelText("Session running")).toBeVisible());
      expect(within(header).getByTestId("running-dot")).toHaveClass("animate-spin");
      expect(within(header).queryByText("Needs response")).toBeNull();
      expect(within(header).queryByLabelText("Latest message is an error")).toBeNull();
    }
  },
);

it.each(["shared", "owned"] as const)(
  "persists %s role pins and an unpinned Lead across remount and opens the pinned session",
  async (scope) => {
    const { other, namesake, mine, sharing, remount } = renderSharedProjects(
      "all",
      true,
      false,
      scope,
    );
    const projectId = scope === "shared" ? other.id : namesake.id;
    const role = (id: string, name: string, isLead = false): ProjectIdentity => ({
      id,
      name,
      is_lead: isLead,
      instructions: "",
      session_overrides: {},
      active_session_id: `${id}-session`,
      active_session: {
        id: `${id}-session`,
        title: `${name} session`,
        state: "idle",
        pending_elicitations_count: 0,
        blocked_on: null,
        updated_at: 1,
      },
      created_by_session_id: null,
      router: false,
      retired: null,
    });
    const lead = role("orchestrator", "Lead", true);
    const reviewer = role("reviewer", "Reviewer");
    const noSession = {
      ...role("writer", "Writer"),
      active_session_id: null,
    };
    const roster = [lead, reviewer, noSession];
    if (scope === "shared") sharing.identities = roster;
    else {
      sharing.ownedFactory = true;
      sharing.ownedIdentities = roster;
      // Neither the global window nor the folder page supplies a session for this project.
      sharing.loadedOwnedSessions = [];
      sharing.ownedProjectSessions = [];
    }
    await screen.findByText(mine.title);
    await act(() => client.invalidateQueries({ queryKey: ["conversations"] }));
    const expandFolder = async () => {
      if (scope === "shared") {
        fireEvent.click(
          await screen.findByRole("button", { name: `Expand shared project ${other.name}` }),
        );
        return screen.getByTitle(`Shared project: ${other.name}`).closest("section")!;
      }
      const header = await screen.findByRole("button", { name: namesake.name });
      fireEvent.click(header.querySelector("[data-section-toggle]")!);
      return header.closest("section")!;
    };
    let folder = await expandFolder();
    fireEvent.click(screen.getByText("Open pin controls", { selector: "button" }));
    const leadTitle = await within(folder).findByText("Lead session");
    expect(within(leadTitle.closest("a")!).getByTestId("factory-avatar")).toBeVisible();
    let team = within(screen.getByRole("list", { name: "Team members" }));
    expect(within(folder).queryByText("Sessions")).toBeNull();
    expect(within(folder).queryByText("Reviewer session")).toBeNull();
    expect(
      Object.keys(localStorage).filter((key) => key.startsWith("omnigent:factory-role-pins:")),
    ).toEqual([]);
    const locationBeforePin = screen.getByTestId("opened-location").textContent;
    // Keyboard activation changes pins without opening the session.
    act(() => team.getByRole("button", { name: "Pin Reviewer" }).focus());
    expect(team.getByRole("button", { name: "Pin Reviewer" })).toHaveFocus();
    await userEvent.keyboard("{Enter}");
    expect(team.getByRole("button", { name: "Pin Reviewer" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    const reviewerTitle = await within(folder).findByText("Reviewer session");
    expect(within(reviewerTitle.closest("a")!).getByTestId("factory-avatar")).toBeVisible();
    expect(screen.getByTestId("opened-location")).toHaveTextContent(locationBeforePin!);
    fireEvent.click(reviewerTitle.closest("a")!);
    expect(screen.getByTestId("opened-location")).toHaveTextContent("/c/reviewer-session");
    // Return to the pin to verify Space after following the session link.
    act(() => team.getByRole("button", { name: "Pin Reviewer" }).focus());
    await userEvent.keyboard(" ");
    await waitFor(() => expect(within(folder).queryByText("Reviewer session")).toBeNull());
    fireEvent.click(team.getByRole("button", { name: "Pin Reviewer" }));
    const awaiting = roster.map((member) =>
      member.id === reviewer.id
        ? {
            ...member,
            active_session: { ...member.active_session!, pending_elicitations_count: 1 },
          }
        : member,
    );
    act(() =>
      client.setQueryData(factoryKeys.identities(projectId), { data: awaiting, next_cursor: null }),
    );
    await waitFor(() => {
      expect(within(folder).getAllByText("Reviewer session")).toHaveLength(1);
      const row = within(folder).getByText("Reviewer session").closest("li")!;
      expect(within(row).getByText("Needs response")).toBeVisible();
    });
    fireEvent.click(team.getByRole("button", { name: "Pin Reviewer" }));
    expect(within(folder).getAllByText("Reviewer session")).toHaveLength(1);
    fireEvent.click(team.getByRole("button", { name: "Pin Writer" }));
    expect(team.getByRole("button", { name: "Pin Writer" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(within(folder).queryByText("Writer session")).toBeNull();
    fireEvent.click(team.getByRole("button", { name: "Pin Reviewer" }));
    expect(team.getByRole("button", { name: "Pin Reviewer" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    fireEvent.click(team.getByRole("button", { name: "Pin Lead" }));
    await waitFor(() => expect(within(folder).queryByText("Lead session")).toBeNull());
    if (scope === "shared") {
      const checkCollapsedMarker = async (runningRole: ProjectIdentity) => {
        act(() =>
          client.setQueryData(factoryKeys.identities(projectId), {
            data: roster.map((member) => ({
              ...member,
              active_session: {
                ...member.active_session!,
                state: member.id === runningRole.id ? "running" : "idle",
              },
            })),
            next_cursor: null,
          }),
        );
        const runningMarker = '[data-testid="session-state-badge"][data-state="running"]';
        await waitFor(() => {
          const row = within(folder).getByText("Reviewer session").closest("li")!;
          expect(!!row.querySelector(runningMarker)).toBe(runningRole === reviewer);
        });
        fireEvent.click(
          within(folder).getByRole("button", { name: `Collapse shared project ${other.name}` }),
        );
        expect(
          within(folder).getByRole("button", { name: `Expand shared project ${other.name}` }),
        ).toHaveAttribute("aria-expanded", "false");
        await waitFor(() => expect(!!folder.querySelector(runningMarker)).toBe(false));
        folder = await expandFolder();
      };
      await checkCollapsedMarker(reviewer);
      await checkCollapsedMarker(lead);
    }
    remount();
    folder =
      scope === "shared"
        ? (await screen.findByTitle(`Shared project: ${other.name}`)).closest("section")!
        : (await screen.findByRole("button", { name: namesake.name })).closest("section")!;
    fireEvent.click(screen.getByText("Open pin controls", { selector: "button" }));
    team = within(screen.getByRole("list", { name: "Team members" }));
    expect(await team.findByRole("button", { name: "Pin Lead" })).toHaveAttribute(
      "aria-pressed",
      "false",
    );
    expect(team.getByRole("button", { name: "Pin Reviewer" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    await within(folder).findByText("Reviewer session");
    expect(
      within(folder).getByRole("button", {
        name: scope === "shared" ? `Collapse shared project ${other.name}` : namesake.name,
      }),
    ).toHaveAttribute("aria-expanded", "true");
    expect(within(folder).queryByText("Lead session")).toBeNull();
    act(() =>
      client.setQueryData(factoryKeys.identities(projectId), {
        data: roster.map((member) =>
          member.id === reviewer.id
            ? {
                ...member,
                retired: { retired_at: 2, reason: "Retired" },
              }
            : member,
        ),
        next_cursor: null,
      }),
    );
    await waitFor(() => expect(within(folder).queryByText("Reviewer session")).toBeNull());
    act(() =>
      client.setQueryData(factoryKeys.identities(projectId), { data: roster, next_cursor: null }),
    );
    await within(folder).findByText("Reviewer session");
    act(() =>
      client.setQueryData(factoryKeys.identities(projectId), { data: [lead], next_cursor: null }),
    );
    await waitFor(() => expect(within(folder).queryByText("Reviewer session")).toBeNull());
  },
);

it.each(["shared", "owned"] as const)(
  "updates off-window %s role summaries, including failed ones, through the existing session watch",
  async (scope) => {
    vi.stubGlobal("WebSocket", SidebarSocket);
    const { other, namesake, mine, sharing } = renderSharedProjects("all", true, true);
    const shared = scope === "shared";
    const projectId = shared ? other.id : namesake.id;
    const roles = [
      {
        id: "reviewer",
        name: "Reviewer",
        is_lead: false,
        active_session_id: "off-window-role",
        active_session: {
          id: "off-window-role",
          title: "Off-window review",
          state: "idle",
          pending_elicitations_count: 0,
          blocked_on: null,
          updated_at: 1,
        },
      },
    ];
    const ordinary = wireListRow("ordinary-root", { project_id: projectId, owner: mine.owner });
    if (shared) sharing.identities = roles;
    else {
      sharing.ownedFactory = true;
      sharing.ownedIdentities = roles;
      sharing.ownedProjectSessions = [
        ordinary,
        wireListRow("known-lead", {
          project_id: projectId,
          owner: mine.owner,
          labels: { "omnigent.project_identity_id": "orchestrator" },
        }),
        wireListRow("known-child", {
          project_id: projectId,
          owner: mine.owner,
          parent_session_id: "off-window-role",
        }),
      ];
      sharing.loadedOwnedSessions = sharing.ownedProjectSessions as Conversation[];
      await screen.findByText(mine.title);
      await act(() => client.invalidateQueries({ queryKey: ["conversations"] }));
    }
    await screen.findByTitle(`Shared project: ${other.name}`);
    await waitFor(() => expect(SidebarSocket.instances).toHaveLength(1));
    const socket = SidebarSocket.instances[0];
    act(() => socket.open());
    if (shared) expect(socket.sent.at(-1)?.session_ids).not.toContain("off-window-role");
    const ownedHeader = screen.getByRole("button", { name: namesake.name });
    const toggle = () =>
      fireEvent.click(
        shared
          ? screen.getByRole("button", { name: `Expand shared project ${other.name}` })
          : ownedHeader.querySelector("[data-section-toggle]")!,
      );
    toggle();
    const folder = shared
      ? screen.getByTitle(`Shared project: ${other.name}`).closest("section")!
      : ownedHeader.closest("section")!;
    if (shared) await within(folder).findByText(/No sessions/);
    else await within(folder).findByText(ordinary.title!);
    await waitFor(() => expect(socket.sent.at(-1)?.session_ids).toContain("off-window-role"));
    const before = [...sharing.requests];
    const rosterKey = factoryKeys.identities(projectId);
    act(() => client.setQueryData(rosterKey, (data) => data, { updatedAt: 1 }));
    const row = {
      ...WIRE_STREAMED_ROW,
      id: "off-window-role",
      title: "Off-window review",
      owner: shared ? other.owner_id : mine.owner,
      project_id: projectId,
      labels: {},
      parent_session_id: null,
      family: null,
      status: "idle",
      pending_elicitations_count: 0,
      blocked_on: null,
    };
    act(() => {
      for (const watch of socket.sent) {
        socket.emit({ type: "snapshot", items: watch.session_ids.includes(row.id) ? [row] : [] });
      }
    });
    expect(within(folder).queryByText(row.title)).toBeNull();
    const watchMessageCount = socket.sent.length;
    let rosterPatches = 0;
    const unsubscribe = client.getQueryCache().subscribe((event) => {
      if (
        event.type === "updated" &&
        event.action.type === "success" &&
        event.query.queryKey.every((part: unknown, index: number) => part === rosterKey[index]) &&
        event.query.queryKey.length === rosterKey.length
      )
        rosterPatches += 1;
    });
    act(() =>
      socket.emit({
        type: "changed",
        items: [{ ...row, status: "running", blocked_on: "permission" }],
      }),
    );
    const waiting = await within(folder).findByText(row.title);
    expect(within(waiting.closest("li")!).getByText("Needs response")).toBeVisible();
    expect(socket.sent).toHaveLength(watchMessageCount);
    expect(rosterPatches).toBe(1);
    act(() => socket.emit({ type: "changed", items: [row] }));
    await waitFor(() => expect(within(folder).queryByText(row.title)).toBeNull());
    expect(socket.sent).toHaveLength(watchMessageCount);
    expect(sharing.requests).toEqual(before);
    expect(client.getQueryState(rosterKey)?.dataUpdatedAt).toBe(1);
    expect(rosterPatches).toBe(2);
    unsubscribe();
    // A failed role stays listed through later snapshot frames, then hides once it recovers.
    const failedRow = { ...row, status: "failed" };
    act(() => socket.emit({ type: "changed", items: [failedRow] }));
    const failed = await within(folder).findByText(row.title);
    expect(
      within(failed.closest("li")!).getByLabelText("Latest message is an error"),
    ).toBeVisible();
    act(() => {
      for (const watch of socket.sent) {
        socket.emit({
          type: "snapshot",
          items: watch.session_ids.includes(row.id) ? [failedRow] : [],
        });
      }
    });
    expect(within(folder).getByText(row.title)).toBeVisible();
    act(() => socket.emit({ type: "changed", items: [row] }));
    await waitFor(() => expect(within(folder).queryByText(row.title)).toBeNull());
    expect(socket.sent).toHaveLength(watchMessageCount);
    // A disconnected session also reports a failed status, but it isn't listed as a failure.
    act(() =>
      socket.emit({
        type: "changed",
        items: [{ ...failedRow, labels: { "omnigent.latest_activity_error": "disconnected" } }],
      }),
    );
    await waitFor(() =>
      expect(
        client
          .getQueryData<{ data: ProjectIdentity[] }>(rosterKey)
          ?.data.find((role) => role.active_session?.id === row.id)?.active_session?.state,
      ).toBe("failed"),
    );
    await act(async () => {});
    expect(within(folder).queryByText(row.title)).toBeNull();
    const summary = () => client.getQueryData<IdentityPage>(rosterKey)?.data[0].active_session;
    act(() => socket.emit({ type: "removed", ids: ["unrelated-session"] }));
    expect(summary()?.id).toBe(row.id);
    act(() => socket.emit({ type: "removed", ids: [row.id] }));
    expect(summary()).toBeNull();
    expect(sharing.requests.some((path) => path.startsWith(`/v1/sessions/${row.id}`))).toBe(false);
    expect(
      sharing.requests.filter((path) => path.startsWith(`/v1/projects/${projectId}/identities?`)),
    ).toHaveLength(1);
    fireEvent.click(
      shared
        ? screen.getByRole("button", { name: `Collapse shared project ${other.name}` })
        : ownedHeader.querySelector("[data-section-toggle]")!,
    );
    if (shared) await waitFor(() => expect(socket.sent.at(-1)?.session_ids).not.toContain(row.id));
    expect(SidebarSocket.instances).toHaveLength(1);
  },
);

it("reserves roster watches across two folders within the shared 500-id cap", async () => {
  vi.stubGlobal("WebSocket", SidebarSocket);
  const additionalProjects = Array.from({ length: 4 }, (_, index) => `budget-project-${index}`);
  const { other, namesake, mine, sharing } = renderSharedProjects(
    "all",
    true,
    true,
    undefined,
    false,
    additionalProjects,
  );
  const role = (id: string) => ({
    id: "orchestrator",
    name: "Lead",
    is_lead: true,
    active_session_id: id,
    active_session: {
      id,
      title: id,
      state: "idle",
      pending_elicitations_count: 0,
      blocked_on: null,
      updated_at: 1,
    },
  });
  sharing.identities = [role("shared-roster")];
  sharing.ownedIdentities = [role("owned-roster")];
  sharing.ownedFactory = true;
  // Filed rows past the cap: a folder mounts only its first page, while Shared with me
  // mounts every row under the test setup's pass-through virtualizer.
  sharing.loadedOwnedSessions = Array.from({ length: 600 }, (_, index) =>
    wireListRow(`owned-${index}`, {
      owner: mine.owner,
      project_id: namesake.id,
      labels: index === 0 ? { "omnigent.project_identity_id": "engineer" } : {},
      parent_session_id: index === 1 ? "owned-roster" : null,
    }),
  );
  sharing.ownedProjectSessions = sharing.loadedOwnedSessions;
  await screen.findByTitle(`Shared project: ${other.name}`);
  await act(() => client.invalidateQueries({ queryKey: ["conversations"] }));
  fireEvent.click(screen.getByRole("button", { name: `Expand shared project ${other.name}` }));
  const ownedHeader = screen.getByRole("button", { name: namesake.name });
  fireEvent.click(ownedHeader.querySelector("[data-section-toggle]")!);
  await waitFor(() => expect(SidebarSocket.instances).toHaveLength(1));
  const socket = SidebarSocket.instances[0];
  act(() => socket.open());
  await waitFor(() => {
    expect(socket.sent.at(-1)?.session_ids).toContain("shared-roster");
    expect(socket.sent.at(-1)?.session_ids).toContain("owned-roster");
  });
  expect(socket.sent.at(-1)?.session_ids).toHaveLength(500);
  for (const message of socket.sent) expect(message.session_ids.length).toBeLessThanOrEqual(500);
  const sharedKey = factoryKeys.identities(other.id);
  const ownedKey = factoryKeys.identities(namesake.id);
  const sharedRoster = client.getQueryData<IdentityPage>(sharedKey);
  act(() =>
    socket.emit({ type: "changed", items: [{ id: "owned-roster", title: "Updated lead" }] }),
  );
  expect(client.getQueryData<IdentityPage>(ownedKey)?.data[0].active_session?.title).toBe(
    "Updated lead",
  );
  expect(client.getQueryData(sharedKey)).toBe(sharedRoster);
  act(() => socket.emit({ type: "removed", ids: ["shared-roster"] }));
  expect(client.getQueryData<IdentityPage>(sharedKey)?.data[0].active_session).toBeNull();
  expect(client.getQueryData<IdentityPage>(ownedKey)?.data[0].active_session?.id).toBe(
    "owned-roster",
  );
  act(() => socket.emit({ type: "removed", ids: ["owned-roster"] }));
  expect(client.getQueryData<IdentityPage>(ownedKey)?.data[0].active_session).toBeNull();

  const roster = (prefix: string) =>
    Array.from({ length: 100 }, (_, index) => ({
      ...role(`${prefix}-${index}`),
      id: index === 0 ? "orchestrator" : `worker-${index}`,
      is_lead: index === 0,
    }));
  const sharedRoles = roster("shared-budget");
  sharedRoles[99].active_session.state = "running";
  sharing.identities = sharedRoles;
  sharing.ownedIdentities = roster("owned-budget");
  act(() => {
    client.setQueryData(sharedKey, { data: sharedRoles, next_cursor: null });
    client.setQueryData(ownedKey, { data: sharing.ownedIdentities, next_cursor: null });
  });
  const sharedHeader = screen.getByTitle(`Shared project: ${other.name}`);
  await waitFor(() => expect(socket.sent.at(-1)?.session_ids).toContain("shared-budget-99"));
  await waitFor(() => expect(within(sharedHeader).getByLabelText("Session running")).toBeVisible());

  // Four more roster observers exhaust the same budget as the two expanded folders.
  act(() => {
    additionalProjects.forEach((projectId, index) => {
      client.setQueryData(factoryKeys.identities(projectId), {
        data: roster(`budget-${index}`),
        next_cursor: null,
      });
    });
  });
  await waitFor(() => {
    const admitted = socket.sent.at(-1)!.session_ids;
    expect(admitted).toHaveLength(500);
    expect(admitted).toContain("budget-3-99");
    expect(admitted).toContain("owned-budget-99");
    expect(admitted).not.toContain("shared-budget-99");
  });
  await waitFor(() => expect(within(sharedHeader).queryByTestId("running-dot")).toBeNull());
  expect(client.getQueryData<IdentityPage>(sharedKey)?.data[99].active_session?.state).toBe(
    "running",
  );
  const rosterAndDetailReads = () =>
    sharing.requests.filter((path) => /\/(identities|factory)(\?|$)|\/sessions\//.test(path));
  const before = rosterAndDetailReads();
  const admittedRunning = { id: "owned-budget-99", status: "running" };
  act(() => socket.emit({ type: "changed", items: [admittedRunning] }));
  await waitFor(() => expect(within(ownedHeader).getByLabelText("Session running")).toBeVisible());
  act(() => socket.emit({ type: "changed", items: [{ ...admittedRunning, status: "idle" }] }));
  await waitFor(() => expect(within(ownedHeader).queryByTestId("running-dot")).toBeNull());
  expect(rosterAndDetailReads()).toEqual(before);
  const excludedOwnedRoles = roster("unwatched-owned");
  excludedOwnedRoles[0].active_session.state = "running";
  sharing.ownedIdentities = excludedOwnedRoles;
  act(() => client.setQueryData(ownedKey, { data: excludedOwnedRoles, next_cursor: null }));
  await waitFor(() => {
    expect(socket.sent.at(-1)?.session_ids).toContain("shared-budget-99");
    expect(socket.sent.at(-1)?.session_ids).not.toContain("unwatched-owned-0");
  });
  expect(within(ownedHeader).queryByTestId("running-dot")).toBeNull();
  fireEvent.click(ownedHeader.querySelector("[data-section-toggle]")!);
  expect(ownedHeader).toHaveAttribute("aria-expanded", "false");
  expect(within(ownedHeader).queryByTestId("running-dot")).toBeNull();
  for (const message of socket.sent) expect(message.session_ids.length).toBeLessThanOrEqual(500);
});

it.each([false, true])(
  "does not probe ordinary owned folders after expansion, Expand all or a cold remount (factory: %s)",
  async (factoryOn) => {
    const { own, namesake, sharing, remount } = renderSharedProjects("all", factoryOn);
    const factoryReads = () =>
      sharing.requests.filter((path) => {
        const { pathname } = new URL(path, location.origin);
        return [own.id, namesake.id].some(
          (id) =>
            pathname === `/v1/projects/${id}/factory` ||
            pathname === `/v1/projects/${id}/identities`,
        );
      });
    const header = (name: string) => screen.getByRole("button", { name });
    const expandedAndEmpty = async (name: string) => {
      expect(header(name)).toHaveAttribute("aria-expanded", "true");
      await within(header(name).closest("section")!).findByText(/No sessions/);
    };
    await screen.findByRole("button", { name: namesake.name });
    fireEvent.click(header(namesake.name).querySelector("[data-section-toggle]")!);
    await expandedAndEmpty(namesake.name);
    expect(factoryReads()).toEqual([]);
    fireEvent.pointerDown(screen.getByRole("button", { name: "Project list actions" }), {
      button: 0,
      ctrlKey: false,
    });
    fireEvent.click(screen.getByTestId("expand-all-projects"));
    await expandedAndEmpty(own.name);
    expect(factoryReads()).toEqual([]);
    const beforeRemount = sharing.sessionRequests.length;
    remount(true);
    await screen.findByRole("button", { name: namesake.name });
    await expandedAndEmpty(namesake.name);
    await expandedAndEmpty(own.name);
    expect(sharing.sessionRequests.length).toBeGreaterThan(beforeRemount);
    expect(factoryReads()).toEqual([]);
  },
);

it("does not read known owned Factory roles while the per-user flag is off", async () => {
  const { namesake, mine, sharing } = renderSharedProjects("all", false);
  sharing.ownedFactory = true;
  sharing.ownedProjectSessions = [
    wireListRow("known-role", {
      project_id: namesake.id,
      owner: mine.owner,
      labels: { "omnigent.project_identity_id": "orchestrator" },
    }),
    wireListRow("known-role-child", {
      project_id: namesake.id,
      owner: mine.owner,
      parent_session_id: "unloaded-parent",
    }),
  ];
  const header = await screen.findByRole("button", { name: namesake.name });
  fireEvent.click(header.querySelector("[data-section-toggle]")!);
  await within(header.closest("section")!).findByText("known-role");
  expect(
    sharing.requests.filter(
      (path) =>
        path.startsWith(`/v1/projects/${namesake.id}/factory`) ||
        path.startsWith(`/v1/projects/${namesake.id}/identities`),
    ),
  ).toEqual([]);
});

it("shows a retryable roster failure instead of an empty shared folder", async () => {
  const { other, sharing } = renderSharedProjects("all", true);
  sharing.identityFailure = 503;
  await screen.findByTitle(`Shared project: ${other.name}`);
  fireEvent.click(screen.getByRole("button", { name: `Expand shared project ${other.name}` }));
  const folder = screen.getByTitle(`Shared project: ${other.name}`).closest("section")!;
  await within(folder).findByText("Couldn't load sessions.");
  expect(within(folder).queryByText(/No sessions/)).toBeNull();
  sharing.identityFailure = 0;
  fireEvent.click(within(folder).getByRole("button", { name: "Retry" }));
  await within(folder).findByText(/No sessions/);
  expect(sharing.identityRequests).toHaveLength(2);
});

it.each(
  ([false, true, "legacy"] as const).flatMap((folder) =>
    (folder ? [false, true] : [false]).map((showHarness) => ({ folder, showHarness })),
  ),
)(
  "flattens Factory role families and aligns titles (folder: $folder, Harness: $showHarness)",
  async ({ folder, showHarness }) => {
    const { namesake, own, mine, sharing } = renderSharedProjects(
      "all",
      true,
      false,
      undefined,
      showHarness,
    );
    const projectId = folder ? namesake.id : "f".repeat(32);
    sharing.ownedRoleProjectId = projectId;
    sharing.ownedFactory = true;
    const family = { id: "team", representative_id: "lead", pinned: false };
    const role = (id: string, extra: Partial<Conversation> = {}) =>
      wireListRow(id, {
        owner: mine.owner,
        project_id: projectId,
        labels: { "omnigent.project_identity_id": id === "lead" ? "orchestrator" : id },
        family,
        ...extra,
      });
    const lead = role("lead");
    const waiting = role("waiting", {
      status: "running",
      blocked_on: "permission",
      parent_session_id: lead.id,
    });
    const idle = role("idle");
    const ordinary = role("ordinary", { labels: {}, family: undefined });
    const child = role("team-child", { labels: {}, parent_session_id: lead.id });
    sharing.loadedOwnedSessions = folder
      ? [lead, ordinary, idle, child]
      : [lead, waiting, ordinary, idle, child];
    const otherProjectSession = wireListRow("other-project-session", {
      owner: mine.owner,
      project_id: own.id,
    });
    if (folder) sharing.loadedOwnedSessions.push(otherProjectSession);
    sharing.ownedProjectSessions = [lead, waiting, ordinary, idle, child];
    sharing.ownedIdentities = [lead, waiting, idle].map((row) => ({
      id: row.id === "lead" ? "orchestrator" : row.id,
      name: row.id,
      is_lead: row.id === "lead",
      active_session_id: row.id,
      active_session:
        folder === "legacy"
          ? undefined
          : {
              id: row.id,
              title: row.title,
              state: row.blocked_on ? "waiting for approval" : "idle",
              pending_elicitations_count: 0,
              blocked_on: row.blocked_on ?? null,
              updated_at: 1,
            },
    }));
    await screen.findByText(mine.title);
    await act(() => client.invalidateQueries({ queryKey: ["conversations"] }));
    if (folder)
      fireEvent.click(
        screen.getByRole("button", { name: namesake.name }).querySelector("[data-section-toggle]")!,
      );
    await waitFor(() => expect(screen.queryByText(idle.title!)).toBeNull());
    const ordinaryRow = (await screen.findByText(ordinary.title!)).closest("li")!;
    if (folder) {
      const ordinaryHeader = screen.getByRole("button", { name: own.name });
      fireEvent.click(ordinaryHeader.querySelector("[data-section-toggle]")!);
      await screen.findByText(otherProjectSession.title!);
    }
    await screen.findByRole("link", { name: new RegExp(waiting.title!) });
    if (!folder)
      await waitFor(() => expect(screen.getAllByTestId("factory-avatar")).toHaveLength(2));
    for (const session of [lead, waiting]) {
      const link = screen.getByRole("link", { name: new RegExp(session.title!) });
      expect(link).toHaveAttribute("href", `/c/${session.id}`);
      const row = link.closest("li")!;
      expect(row).not.toHaveAttribute("data-sibling-session");
      expect(row.className).toBe(ordinaryRow.className);
      expect(row.parentElement).toBe(ordinaryRow.parentElement);
      if (folder) {
        const ordinaryLink = within(ordinaryRow).getByRole("link");
        const otherProjectLink = screen.getByRole("link", {
          name: new RegExp(otherProjectSession.title!),
        });
        expect(link.classList.contains("pl-8")).toBe(ordinaryLink.classList.contains("pl-8"));
        expect(link.classList.contains("pl-8")).toBe(otherProjectLink.classList.contains("pl-8"));
        expect(row.parentElement!.classList.contains("pl-6")).toBe(showHarness);
        expect(otherProjectLink.closest("ul")).toHaveClass("pl-6");
        expect(link).toHaveClass("px-2");
        expect(ordinaryLink).toHaveClass("px-2");
        const avatar = within(link).getByTestId("factory-avatar");
        expect(avatar).toBeVisible();
        expect(within(ordinaryLink).queryByTestId("session-row-harness") !== null).toBe(
          showHarness,
        );
        expect(within(otherProjectLink).queryByTestId("session-row-harness") !== null).toBe(
          showHarness,
        );
        expect(link).toHaveClass("items-center");
        expect(avatar.parentElement).toHaveClass("size-4");
        expect(avatar.parentElement).not.toHaveClass("absolute", "-left-6");
        if (showHarness) {
          expect(avatar.parentElement!.className).toBe(
            within(ordinaryLink).getByTestId("session-row-harness").parentElement!.className,
          );
        } else {
          expect(ordinaryLink).toHaveClass("flex-col", "justify-center");
        }
      } else {
        expect(within(link).getByTestId("factory-avatar")).toBeVisible();
      }
    }
    expect(
      within(screen.getByText(waiting.title!).closest("li")!).getByText("Needs response"),
    ).toBeVisible();
    expect(screen.queryByText(child.title!)).toBeNull();
  },
);

it.each([true, false])(
  "loads shared role rows only on expansion (session summaries: %s)",
  async (summaries) => {
    const { other, own, theirs, sharing, remount } = renderSharedProjects("all", true);
    const identity = (id: string, state: string, pending = 0, blocked: string | null = null) => ({
      id: id === "lead" ? "orchestrator" : id,
      name: id,
      is_lead: id === "lead",
      active_session_id: id,
      retired: null,
      ...(summaries
        ? {
            active_session: {
              id,
              title: `Team ${id}`,
              state,
              pending_elicitations_count: pending,
              blocked_on: blocked,
              updated_at: 2,
            },
          }
        : {}),
    });
    sharing.identities = [
      identity("lead", "idle"),
      identity("approval", "waiting for approval", 0, "permission"),
      identity("question", "idle", 1),
      identity("idle", "running"),
      { ...identity("approval", "waiting for approval", 0, "permission"), id: "duplicate-role" },
      identity("blocked-idle", "idle", 0, "permission"),
      identity("resolved", "waiting for approval", 1),
      identity("newly-awaiting", "idle"),
      {
        ...identity("retired", "waiting for approval", 1),
        retired: { retired_at: 1, reason: "Retired" },
      },
    ];
    sharing.loadedSharedSessions = [
      {
        ...theirs,
        id: "resolved",
        object: "conversation",
        title: "Loaded resolved role",
        labels: { "omnigent.project_identity_id": "resolved" },
        project_id: other.id,
        status: "idle",
        pending_elicitations_count: 0,
      },
      {
        ...theirs,
        id: "newly-awaiting",
        object: "conversation",
        title: "Loaded awaiting role",
        project_id: other.id,
        status: "running",
        blocked_on: "permission",
        pending_elicitations_count: 0,
      },
    ];
    await screen.findByText(theirs.title);
    await act(async () => {
      await client.invalidateQueries({ queryKey: ["conversations"] });
    });
    const projectLink = await screen.findByTitle(`Shared project: ${other.name}`);
    let release!: () => void;
    sharing.identityWait = new Promise<void>((resolve) => {
      release = resolve;
    });
    const toggle = screen.getByRole("button", { name: `Expand shared project ${other.name}` });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(sharing.identityRequests).toEqual([]);
    fireEvent.click(toggle);
    await waitFor(() =>
      expect(sharing.identityRequests).toEqual([
        `/v1/projects/${other.id}/identities?limit=100&include_sessions=true`,
      ]),
    );
    const folder = projectLink.closest("section")!;
    expect(within(folder).getByText("Loading…")).toBeVisible();
    expect(within(folder).queryByText("No sessions")).toBeNull();
    await act(async () => {
      release();
    });
    if (summaries) {
      const lead = await within(folder).findByRole("link", { name: /Team lead/ });
      expect(within(folder).getAllByText("Team approval")).toHaveLength(1);
      expect(lead).toHaveAttribute("href", "/c/lead");
      for (const id of ["approval", "question"]) {
        const row = within(folder).getByText(`Team ${id}`).closest("li")!;
        expect(within(row).getByText("Needs response")).toBeVisible();
        expect(within(row).getByRole("link")).toHaveAttribute("href", `/c/${id}`);
        expect(row).not.toHaveAttribute("data-sibling-session");
      }
      expect(within(folder).queryByText("Team idle")).toBeNull();
      expect(within(folder).queryByText("Team blocked-idle")).toBeNull();
      expect(within(folder).queryByText("Team retired")).toBeNull();
      // Ordinary projects retain their indentation; Factory rows start at the Lead's avatar.
      fireEvent.click(
        screen.getByRole("button", { name: own.name }).querySelector("[data-section-toggle]")!,
      );
      const ownedFolder = screen.getByRole("button", { name: own.name }).closest("section")!;
      expect(lead.closest("ul")).not.toHaveClass("pl-6");
      await waitFor(() => expect(ownedFolder.querySelector(".pl-6")).not.toBeNull());
    } else {
      await within(folder).findByText("Loaded awaiting role");
      expect(within(folder).queryByRole("link", { name: /Team/ })).toBeNull();
    }
    const awaitingRow = within(folder).getByText("Loaded awaiting role").closest("li")!;
    expect(within(awaitingRow).getByText("Needs response")).toBeVisible();
    expect(within(awaitingRow).getByRole("link")).toHaveAttribute("href", "/c/newly-awaiting");
    expect(within(folder).queryByText("Loaded resolved role")).toBeNull();
    expect(within(folder).queryByText("Team resolved")).toBeNull();
    expect(
      sharing.sessionRequests.some(
        (path) => new URL(path, location.origin).searchParams.get("project") === other.name,
      ),
    ).toBe(false);
    expect(sharing.sessionDetailRequests).toEqual([]);
    remount();
    await screen.findByRole("button", { name: `Collapse shared project ${other.name}` });
    expect(sharing.identityRequests).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: `Collapse shared project ${other.name}` }));
    expect(screen.queryByText("Team lead")).toBeNull();
    expect(sharing.identityRequests).toHaveLength(1);
  },
);

it("expands only owned folders and collapses manually opened shared folders", async () => {
  const { own, other, sharing, remount } = renderSharedProjects("all", true);
  const sharedKey = `shared-project:${other.id}`;
  const savedExpansion = () =>
    JSON.parse(localStorage.getItem(EXPANDED_PROJECT_SECTIONS_STORAGE_KEY) ?? "[]") as string[];
  await screen.findByTitle(`Shared project: ${other.name}`);
  const openMenu = () =>
    fireEvent.pointerDown(screen.getByRole("button", { name: "Project list actions" }), {
      button: 0,
      ctrlKey: false,
    });
  openMenu();
  fireEvent.click(screen.getByTestId("expand-all-projects"));
  expect(screen.getByRole("button", { name: own.name })).toHaveAttribute("aria-expanded", "true");
  expect(
    screen.getByRole("button", { name: `Expand shared project ${other.name}` }),
  ).toHaveAttribute("aria-expanded", "false");
  expect(savedExpansion()).toContain(own.name);
  expect(savedExpansion()).not.toContain(sharedKey);
  expect(sharing.identityRequests).toEqual([]);
  // With every owned folder open, Expand all would change nothing, so it's gone.
  openMenu();
  expect(await screen.findByTestId("collapse-all-projects")).toBeVisible();
  expect(screen.queryByTestId("expand-all-projects")).toBeNull();
  remount(true);
  await screen.findByTitle(`Shared project: ${other.name}`);
  expect(screen.getByRole("button", { name: own.name })).toHaveAttribute("aria-expanded", "true");
  expect(
    screen.getByRole("button", { name: `Expand shared project ${other.name}` }),
  ).toHaveAttribute("aria-expanded", "false");
  expect(sharing.identityRequests).toEqual([]);
  fireEvent.click(screen.getByRole("button", { name: `Expand shared project ${other.name}` }));
  await waitFor(() => expect(sharing.identityRequests).toHaveLength(1));
  expect(savedExpansion()).toContain(sharedKey);
  openMenu();
  fireEvent.click(screen.getByTestId("collapse-all-projects"));
  expect(screen.getByRole("button", { name: own.name })).toHaveAttribute("aria-expanded", "false");
  expect(
    screen.getByRole("button", { name: `Expand shared project ${other.name}` }),
  ).toHaveAttribute("aria-expanded", "false");
  expect(savedExpansion()).toEqual([]);
});

it("drops a session on its owned folder when a shared folder has the same name", async () => {
  const { other, namesake, mine, sharing } = renderSharedProjects("all", true);
  await screen.findByTitle(`Shared project: ${other.name}`);
  const row = (await screen.findByText(mine.title)).closest("li")!;
  const ownedFolder = screen
    .getByRole("button", { name: namesake.name })
    .closest("section")!.parentElement!;
  const measure = HTMLElement.prototype.getBoundingClientRect;
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (
    this: HTMLElement,
  ) {
    if (this === ownedFolder) return new DOMRect(0, 50, 200, 50);
    if (this === row) return new DOMRect(0, 200, 200, 40);
    return measure.call(this);
  });
  try {
    fireEvent.mouseDown(row, { button: 0, clientX: 20, clientY: 210 });
    fireEvent.mouseMove(document, { clientX: 40, clientY: 230 });
    await waitFor(() =>
      expect(document.body.querySelector('[class*="max-w-[16rem]"]')).not.toBeNull(),
    );
    fireEvent.mouseMove(document, { clientX: 100, clientY: 75 });
    fireEvent.mouseUp(document);
    await waitFor(() => expect(sharing.moves).toEqual([{ id: mine.id, project_id: namesake.id }]));
    const sharedFolder = screen.getByTitle(`Shared project: ${other.name}`).closest("section")!;
    fireEvent.click(screen.getByRole("button", { name: `Expand shared project ${other.name}` }));
    await within(sharedFolder).findByText(/No sessions/);
    expect(await within(ownedFolder).findByText(mine.title)).toBeVisible();
    expect(within(sharedFolder).queryByText(mine.title)).toBeNull();
  } finally {
    fireEvent.mouseUp(document);
  }
});

it.each([true, false])(
  "does not paginate an owned namesake through a shared folder (display pages: %s)",
  async (displayPages) => {
    const { other, namesake, mine, sharing } = renderSharedProjects("all", true);
    act(() => writeProjectFolderCollapse(displayPages));
    sharing.ownedProjectSessions = Array.from({ length: 21 }, (_, index) => ({
      ...mine,
      id: `owned-page-${index}`,
      title: `Owned page session ${index}`,
      project_id: namesake.id,
    }));
    sharing.ownedProjectCursor = "owned-next-page";
    await screen.findByTitle(`Shared project: ${other.name}`);
    const ownedHeader = screen.getByRole("button", { name: namesake.name });
    const ownedFolder = ownedHeader.closest("section")!;
    fireEvent.click(ownedHeader.querySelector("[data-section-toggle]")!);
    await within(ownedFolder).findAllByText(/Owned page session/);
    expect(
      within(ownedFolder).getByRole("button", { name: displayPages ? /Show more/ : "Load more" }),
    ).toBeVisible();
    fireEvent.click(ownedHeader.querySelector("[data-section-toggle]")!);
    const before = [...sharing.sessionRequests];
    fireEvent.click(screen.getByRole("button", { name: `Expand shared project ${other.name}` }));
    const sharedFolder = screen.getByTitle(`Shared project: ${other.name}`).closest("section")!;
    await within(sharedFolder).findByText(/No sessions/);
    expect(within(sharedFolder).queryByRole("button", { name: /Show more|Load more/ })).toBeNull();
    expect(within(sharedFolder).queryByText(/Owned page session/)).toBeNull();
    expect(sharing.sessionRequests).toEqual(before);
    expect(sharing.sessionRequests.some((path) => path.includes("owned-next-page"))).toBe(false);
  },
);

it.each([true, false])("defaults to mine with Factory enabled=%s", async (factoryOn) => {
  const projects = renderSharedProjects(undefined, factoryOn);
  const { own, other, mine, theirs, sharing, updateDefault } = projects;
  await screen.findByRole("button", { name: own.name });
  await screen.findByText(mine.title);
  const sharedTitle = `Shared project: ${other.name}`;
  expect(screen.queryByTitle(sharedTitle)).toBeNull();
  expect(screen.queryByText(theirs.title)).toBeNull();
  expect(sharing.sharedListRequests).toBe(0);
  updateDefault(false);
  expect(sharing.sharedListRequests).toBe(0);
  updateDefault(true);
  await screen.findByTitle(sharedTitle);
  expect(screen.getByRole("button", { name: own.name })).toBeInTheDocument();
  updateDefault(false);
  expect(screen.queryByTitle(sharedTitle)).toBeNull();
  expect(readSidebarOwnerFilter(true)).toBeNull();
});

it("keeps shared rows and their owners after reloading a saved filter", async () => {
  const { own, other, remount } = renderSharedProjects("shared", true);
  await screen.findByTitle(`Shared project: ${other.name}`);
  remount();
  const shared = await screen.findByTitle(`Shared project: ${other.name}`);
  expect(screen.queryByRole("button", { name: own.name })).toBeNull();
  expect(shared).toHaveTextContent(`${other.name}Casey Morgan`);
  expect(within(shared).getByLabelText("Shared project")).toBeInTheDocument();
});

it.each(["all", "mine"] as const)(
  "copies only the shared project's link from %s",
  async (filter) => {
    const { other, namesake } = renderSharedProjects(filter, true);
    if (filter === "mine") {
      fireEvent.click(screen.getByRole("link", { name: "Open shared project" }));
    }
    const shared = await screen.findByTitle(`Shared project: ${other.name}`);
    const before = screen.getByTestId("opened-location").textContent;
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal(
      "navigator",
      Object.assign(Object.create(navigator), { clipboard: { writeText } }),
    );
    const actions = within(shared.parentElement!).getByRole("button", {
      name: `Project actions for ${other.name}`,
    });
    expect(actions.closest("a")).toBeNull();
    fireEvent.pointerDown(actions, { button: 0, ctrlKey: false });
    const items = await screen.findAllByRole("menuitem");
    expect(items.map((item) => item.textContent)).toEqual(["Copy link"]);
    fireEvent.click(items[0]);
    await waitFor(() =>
      expect(writeText).toHaveBeenCalledWith(
        `http://app.example.test/projects/Shared%20launch%20plan?projectId=${other.id}`,
      ),
    );
    expect(writeText.mock.calls[0][0]).not.toContain(namesake.id);
    expect(screen.getByTestId("opened-location").textContent).toBe(before);
    expect(shared).toHaveAttribute(
      "href",
      `/projects/Shared%20launch%20plan?projectId=${other.id}`,
    );
    if (filter === "all")
      expect(within(shared).getByLabelText("Shared project")).toBeInTheDocument();
  },
);

it("keeps shared projects listed after New session from all", async () => {
  const { other } = renderSharedProjects("all", true);
  await screen.findByTitle(`Shared project: ${other.name}`);
  fireEvent.click(screen.getByTestId("new-chat-button"));
  expect(readSidebarOwnerFilter(true)).toBe("all");
  expect(screen.getByTitle(`Shared project: ${other.name}`)).toBeInTheDocument();
});

it.each(["project home", "Factory Lead session"])(
  "temporarily shows only the open shared project in mine on a %s without listing shared projects",
  async (page) => {
    vi.stubGlobal("WebSocket", SidebarSocket);
    const { own, other, sharing } = renderSharedProjects("mine", true, true);
    await screen.findByRole("button", { name: own.name });
    if (page === "Factory Lead session") {
      // The session header has already loaded this project's display record.
      client.setQueryData(projectByIdKey(other.id), other);
      client.setQueryData(["session", "shared_session"], {
        id: "shared_session",
        projectId: other.id,
        parentSessionId: null,
        labels: { "omnigent.project_identity_id": "00000000000000000000000000000001" },
      });
    }
    fireEvent.click(
      screen.getByRole("link", {
        name: page === "Factory Lead session" ? "Open shared session" : "Open shared project",
      }),
    );
    let shared = await screen.findByTitle(`Shared project: ${other.name}`);
    expect(shared).toHaveTextContent(`${other.name}Casey Morgan`);
    if (page === "project home") {
      sharing.identities = [
        {
          id: "orchestrator",
          name: "Lead",
          is_lead: true,
          active_session_id: "temporary-lead",
          active_session: {
            id: "temporary-lead",
            title: "Temporary project Lead",
            state: "running",
            pending_elicitations_count: 0,
            blocked_on: null,
            updated_at: 1,
          },
        },
      ];
      await act(() => client.invalidateQueries({ queryKey: factoryKeys.identities(other.id) }));
      fireEvent.click(screen.getByRole("button", { name: `Expand shared project ${other.name}` }));
      await waitFor(() =>
        expect(
          within(screen.getByTitle(`Shared project: ${other.name}`)).getByLabelText(
            "Session running",
          ),
        ).toBeVisible(),
      );
      shared = screen.getByTitle(`Shared project: ${other.name}`);
      const activity = within(shared).getByLabelText("Session running");
      expect(activity.parentElement).toHaveClass("right-36", "mobile-app:right-1");
      expect(shared).toHaveClass("pr-44", "mobile-app:pr-8");
    }
    const action = within(shared.parentElement!).getByRole("button", {
      name: "Show shared",
    });
    expect(action).toHaveTextContent(/^Show shared$/);
    expect(action.closest("a")).toBeNull();
    if (page === "Factory Lead session") fireEvent.focus(action);
    else await userEvent.hover(action);
    expect(await screen.findByRole("tooltip", {}, { timeout: 2000 })).toHaveTextContent(
      /^Show projects shared with me$/,
    );
    expect(shared).not.toContainElement(action);
    expect(screen.getAllByRole("button", { name: "Show shared" })).toEqual([action]);
    expect(screen.getAllByTitle(/^Shared project:/)).toHaveLength(1);
    expect(readSidebarOwnerFilter(true)).toBe("mine");
    expect(sharing.sharedListRequests).toBe(0);
    fireEvent.click(screen.getByRole("link", { name: "Leave project" }));
    await waitFor(() => expect(screen.queryByTitle(`Shared project: ${other.name}`)).toBeNull());
    expect(sharing.sharedListRequests).toBe(0);
  },
);

it("does not reveal a cached shared project from an ordinary session", async () => {
  const { own, other, sharing } = renderSharedProjects("mine", true);
  await screen.findByRole("button", { name: own.name });
  client.setQueryData(projectByIdKey(other.id), other);
  client.setQueryData(["session", "shared_session"], {
    id: "shared_session",
    projectId: other.id,
    parentSessionId: null,
    labels: {},
  });
  fireEvent.click(screen.getByRole("link", { name: "Open shared session" }));
  await act(async () => {});
  expect(screen.getByTestId("opened-location")).toHaveTextContent("/c/shared_session");
  expect(screen.queryByTitle(`Shared project: ${other.name}`)).toBeNull();
  expect(sharing.sharedListRequests).toBe(0);
});

it("remembers the open shared project's quick action after reloading", async () => {
  const { own, other, sharing, remount } = renderSharedProjects("mine", true);
  await screen.findByRole("button", { name: own.name });
  fireEvent.click(screen.getByRole("link", { name: "Open shared project" }));
  await screen.findByTitle(`Shared project: ${other.name}`);
  expect(sharing.sharedListRequests).toBe(0);
  const action = screen.getByRole("button", { name: "Show shared" });
  expect.soft(action.closest("a")).toBeNull();
  expect.soft(action).toHaveTextContent(/^Show shared$/);
  const propagatedClick = vi.fn();
  document.addEventListener("click", propagatedClick);
  const location = screen.getByTestId("opened-location").textContent;
  expect(fireEvent.click(action)).toBe(false);
  document.removeEventListener("click", propagatedClick);
  expect
    .soft({
      owner: readSidebarOwnerFilter(true),
      location: screen.getByTestId("opened-location").textContent,
      propagatedClicks: propagatedClick.mock.calls.length,
    })
    .toEqual({ owner: "all", location, propagatedClicks: 0 });
  await waitFor(() => expect(sharing.sharedListRequests).toBeGreaterThan(0));
  expect.soft(screen.queryByRole("button", { name: own.name })).toBeVisible();
  fireEvent.pointerDown(screen.getByTestId("session-filter"), { button: 0, ctrlKey: false });
  fireEvent.keyDown(screen.getByTestId("session-display-menu"), { key: "ArrowRight" });
  expect(screen.getByTestId("session-owner-all")).toHaveAttribute("aria-checked", "true");
  remount();
  await screen.findByTitle(`Shared project: ${other.name}`);
  expect.soft(screen.queryByRole("button", { name: own.name })).toBeVisible();
  expect(readSidebarOwnerFilter(true)).toBe("all");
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
  chooseSidebarOwners("all");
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
  chooseSidebarOwners("all");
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
      labels: {},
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
          Object.assign(session, patch, { labels });
          body = session;
        } else if (url.pathname === "/v1/sessions") {
          if (init?.method === "POST") {
            created = JSON.parse(String(init.body));
            body = { id: "created_session" };
          } else {
            const name = url.searchParams.get("project");
            body = {
              data: sessions.filter(
                (s) => s.project_id === projects.find((p) => p.name === name)?.id,
              ),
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
      labels: {},
    });
  },
);
