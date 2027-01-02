// Project headers preserve permission, navigation and search behavior across Factory states.
import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useEffect } from "react";
import { Link, MemoryRouter, useLocation, useSearchParams } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import { toast } from "sonner";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { factoryKeys } from "@/lib/factoryApi";
import { usePaletteCommandsStore } from "@/store/paletteCommands";
import {
  useProjects,
  useRenameProject,
  type Conversation,
  type ProjectSummary,
} from "@/hooks/useConversations";
import type * as AvailableAgentsModule from "@/hooks/useAvailableAgents";
import type * as SidebarDataModule from "@/hooks/useSidebarData";
import type * as MobileViewportModule from "@/hooks/useIsMobileViewport";
import { NewChatLandingScreen, resetLandingDraft } from "@/shell/NewChatDialog";
import type * as FactoryProjectModule from "./useFactoryProject";
import { useFactoryProject } from "./useFactoryProject";
import { focusNewTicketTrigger } from "./FactoryProjectActions";
import { FactoryProjectGate } from "./FactoryTicketBoard";
import {
  ProjectBoardSearch,
  ProjectHomeHeaderActions,
  ProjectHomeTitle,
  ProjectNewSessionButton,
  useProjectHomeConfig,
  useProjectBoardSearchStore,
  useProjectComposerStore,
} from "./ProjectHomeHeader";

const mocks = vi.hoisted(() => ({
  isMobile: false,
  projects: [{ id: "project-1", name: "Payments" }] as { id: string | null; name: string }[],
  factoryFeature: false,
  realFactoryProject: false,
  owner: true,
  factoryProjectId: null as string | null,
  canCreateSession: true,
  pending: false,
  error: null as Error | null,
  retry: vi.fn(),
  menuArgs: [] as unknown[],
  actions: {
    openRename: vi.fn(),
    openSettings: vi.fn(),
    openDelete: vi.fn(),
    onMenuOpen: vi.fn(),
    onMenuClose: vi.fn(),
    onCloseAutoFocus: vi.fn(),
    mute: undefined as { muted: boolean; disabled: boolean; toggle: () => void } | undefined,
  },
}));

vi.mock("./useFactoryProject", async (importOriginal) => {
  const actual = await importOriginal<typeof FactoryProjectModule>();
  return {
    ...actual,
    useFactoryFeature: () => mocks.factoryFeature,
    useFactoryProject: (projectName: string) =>
      mocks.realFactoryProject
        ? actual.useFactoryProject(projectName)
        : {
            owner: mocks.owner,
            creatorControls: mocks.owner,
            projectId: mocks.factoryProjectId,
            canEdit: false,
            permissionLevel: null,
            canCreateSession: mocks.canCreateSession,
            pending: mocks.pending,
            error: mocks.error,
            retry: mocks.retry,
          },
  };
});

vi.mock("@/hooks/useIsMobileViewport", async (importOriginal) => ({
  ...(await importOriginal<typeof MobileViewportModule>()),
  useIsMobileViewport: () => mocks.isMobile,
}));

vi.mock("@/hooks/useAvailableAgents", async (importOriginal) => {
  const actual = await importOriginal<typeof AvailableAgentsModule>();
  const { testAgent } = await import("@/test/agentFixtures");
  const agents = [testAgent("agent-1", "codex-native-ui", { harness: "codex-native" })];
  return {
    ...actual,
    useAvailableAgents: () => ({ data: agents, isLoading: false, isError: false }),
  };
});

vi.mock("@/hooks/useSidebarData", async (importOriginal) => ({
  ...(await importOriginal<typeof SidebarDataModule>()),
  useLoadedConversations: () => ({ data: undefined }),
}));

vi.mock("@/hooks/useDirectorySessions", () => {
  const result = { data: [] };
  return { useDirectorySessions: () => result };
});

vi.mock("@/shell/Sidebar", () => ({
  ConversationMenuItems: () => null,
  useProjectFolderMenu: (...args: unknown[]) => {
    mocks.menuArgs = args;
    return { actions: mocks.actions, dialogs: null };
  },
}));

function LocationProbe({ onChange }: { onChange?: (path: string) => void }) {
  const location = useLocation();
  useEffect(() => {
    onChange?.(location.pathname + location.search);
  }, [location, onChange]);
  return <output data-testid="location">{location.pathname + location.search}</output>;
}

function renderButton() {
  return render(
    <MemoryRouter>
      <ProjectNewSessionButton projectName="Payments" canCreateSession />
    </MemoryRouter>,
  );
}

function serveProject({
  renameError = false,
  leadSession = null,
  level = 4,
  betaAvailable = false,
  boardTickets = false,
  factoryProject = true,
  creatorControls,
  sessions = [],
}: {
  renameError?: boolean;
  leadSession?: string | null;
  level?: number;
  betaAvailable?: boolean;
  boardTickets?: boolean;
  factoryProject?: boolean;
  creatorControls?: boolean;
  sessions?: Conversation[];
} = {}) {
  const state = {
    name: "Payments",
    otherName: "Reports",
    otherRenameGate: null as Promise<void> | null,
    leadSession,
    renameError,
    renameGate: null as Promise<void> | null,
    renameResponseGate: null as Promise<void> | null,
    projectsGate: null as Promise<void> | null,
    projectsRequested: false,
    projectsError: false,
    renameResponsePending: false,
    writes: [] as string[],
    createdSessions: [] as { project_id?: string; labels?: Record<string, string> }[],
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      if (init?.method && init.method !== "GET")
        state.writes.push(`${init.method} ${url.pathname}`);
      if (url.pathname === "/v1/sessions/projects") {
        state.projectsRequested = true;
        if (state.projectsGate) await state.projectsGate;
        if (state.projectsError) return Response.json({}, { status: 500 });
        return Response.json(
          mocks.projects.map((project) =>
            project.id === "project-1"
              ? { ...project, name: state.name }
              : project.id === "project-2"
                ? { ...project, name: state.otherName }
                : project,
          ),
        );
      }
      if (url.pathname === "/v1/projects" && init?.method === "POST") {
        state.name = (JSON.parse(String(init.body)) as { name: string }).name;
        return Response.json({ id: "project-1", name: state.name });
      }
      if (url.pathname === "/v1/projects/project-1" && init?.method !== "PATCH")
        return Response.json({ id: "project-1", name: state.name, config: { icon: "💸" } });
      if (url.pathname === "/v1/projects/project-1" && init?.method === "PATCH") {
        if (state.renameGate) await state.renameGate;
        if (state.renameError)
          return Response.json({ error: { message: "Name is already in use" } }, { status: 409 });
        const savedName = (JSON.parse(String(init.body)) as { name: string }).name;
        state.name = savedName;
        state.renameResponsePending = true;
        await state.renameResponseGate;
        return Response.json({ id: "project-1", name: savedName });
      }
      if (url.pathname === "/v1/projects/project-2") {
        if (init?.method === "PATCH") {
          await state.otherRenameGate;
          state.otherName = (JSON.parse(String(init.body)) as { name: string }).name;
        }
        return Response.json({ id: "project-2", name: state.otherName, config: {} });
      }
      if (url.pathname === "/v1/sessions" && init?.method === "POST") {
        state.createdSessions.push(JSON.parse(String(init.body)));
        return Response.json({ id: "created-session" });
      }
      if (url.pathname === "/v1/sessions")
        return Response.json({
          data: sessions,
          has_more: false,
        });
      if (url.pathname === "/v1/hosts")
        return Response.json({
          hosts: [
            {
              host_id: "host-1",
              name: "Local host",
              owner: "me",
              status: "online",
              configured_harnesses: { "codex-native": true },
            },
          ],
        });
      if (url.pathname.endsWith("/model-options"))
        return Response.json({
          models: [{ id: "model-1", displayName: "Default model", isDefault: true }],
        });
      if (url.pathname === "/v1/skills") return Response.json({ skills: [] });
      if (url.pathname === "/v1/projects/project-1/tickets/summary")
        return Response.json({ stages: [{ id: "open", name: "Open", count: 1, more: false }] });
      if (url.pathname === "/v1/projects/project-1/tickets")
        return Response.json({
          data: [
            {
              id: "11111111111111111111111111111111",
              number: 1,
              project_id: "project-1",
              title: "Existing Factory ticket",
              description: "Review this change.",
              stage_id: "open",
              labels: [],
              related_ids: [],
              latest_update: "Ready to review",
              requested_by: "owner@example.test",
              comment_count: 0,
              last_position: 0,
              created_at: 1,
              updated_at: 1,
              ask: null,
            },
          ],
          next_cursor: null,
        });
      if (url.pathname === "/v1/projects/project-1/read-state")
        return Response.json({ data: [], next_cursor: null });
      if (url.pathname === "/v1/projects/project-1/factory/connections")
        return Response.json({
          object: "project.connections",
          configured_count: 0,
          configured_count_more: false,
          source_scan_complete: true,
          sources: [],
          slack_count: 0,
          slack_count_more: false,
        });
      if (url.pathname === "/v1/projects/project-1/factory")
        return factoryProject
          ? Response.json({
              permission_level: level,
              beta_available: betaAvailable,
              creator_controls: creatorControls,
              enabled: true,
              mandate: "",
              stages: {
                stages: boardTickets ? [{ id: "open", name: "Open", is_complete: false }] : [],
                initial_stage_id: "open",
              },
              max_concurrent_helpers: 10,
            })
          : Response.json({}, { status: 404 });
      if (url.pathname === "/v1/projects/project-1/identities")
        return Response.json({
          data: [
            {
              id: "lead",
              name: "Coordinator",
              is_lead: true,
              active_session_id: state.leadSession,
            },
          ],
          next_cursor: null,
        });
      return Response.json({}, { status: 404 });
    }),
  );
  return state;
}

beforeEach(() => {
  mocks.isMobile = false;
  mocks.projects = [{ id: "project-1", name: "Payments" }];
  mocks.factoryFeature = false;
  mocks.realFactoryProject = false;
  mocks.owner = true;
  mocks.factoryProjectId = null;
  mocks.canCreateSession = true;
  mocks.pending = false;
  mocks.error = null;
  mocks.actions.mute = undefined;
  useProjectComposerStore.setState({ open: false });
  useProjectBoardSearchStore.setState({ query: "" });
  vi.clearAllMocks();
  serveProject();
});

afterEach(() => {
  toast.dismiss();
  cleanup();
  vi.unstubAllGlobals();
});

// Each project view's search; the Board is the project's plain URL.
const PROJECT_VIEW_SEARCHES = [
  ["Board", ""],
  ["Home", "tab=home"],
  ["Config", "tab=rules"],
] as const;

describe("ProjectHomeTitle", () => {
  function TitleSubject({
    showActions,
    showBoard,
    showConsumers,
  }: {
    showActions: boolean;
    showBoard: boolean;
    showConsumers: boolean;
  }) {
    const location = useLocation();
    if (!location.pathname.startsWith("/projects/")) return null;
    const projectName = decodeURIComponent(location.pathname.split("/").at(-1)!);
    return (
      <>
        <ProjectHomeTitle projectName={projectName} />
        {showActions && <ProjectHomeHeaderActions projectName="Payments" />}
        {showBoard && (
          <FactoryProjectGate
            projectName={projectName}
            searchQuery=""
            sessionsBoard={<div>Sessions board</div>}
          />
        )}
        {showConsumers && <NewChatLandingScreen projectName={projectName} />}
      </>
    );
  }
  function ProjectIdentity() {
    const location = useLocation();
    const [searchParams] = useSearchParams();
    const projectName = decodeURIComponent(location.pathname.split("/").at(-1)!);
    const { projectId, error } = useFactoryProject(projectName);
    const owned = useProjectHomeConfig(projectName, searchParams.has("projectId"));
    return (
      <>
        <output data-testid="resolved-project">{projectId ?? error?.message}</output>
        <output data-testid="owned-project-name">{owned.projectName}</output>
      </>
    );
  }

  function renderTitle({
    sharedLevel,
    factoryAvailable = mocks.factoryFeature,
    loading = false,
    showActions = false,
    showBoard = false,
    showConsumers = false,
    destination,
    queryProjects = false,
    initialEntry = "/projects/Payments",
    onLocationChange,
  }: {
    sharedLevel?: number;
    factoryAvailable?: boolean;
    loading?: boolean;
    showActions?: boolean;
    showBoard?: boolean;
    showConsumers?: boolean;
    destination?: string;
    queryProjects?: boolean;
    initialEntry?: string;
    onLocationChange?: (path: string) => void;
  } = {}) {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    if (!queryProjects) client.setQueryData(["projects"], mocks.projects);
    client.setQueryData(["project-config", "project-1"], {
      id: "project-1",
      name: "Payments",
      config: { icon: "💸" },
    });
    client.setQueryData(["project-config", null], {
      id: "project-1",
      name: "Payments",
      config: { icon: "💸" },
    });
    if (showConsumers) {
      client.setQueryData(["project-config", "project-1"], {
        id: "project-1",
        name: "Payments",
        config: {
          host_id: "host-1",
          workspace: "/workspace",
          agent_id: "agent-1",
        },
      });
    }
    if (sharedLevel !== undefined) {
      client.setQueryData(["factory-shared-project", "Payments"], "shared-project");
      client.setQueryData(factoryKeys.settings("shared-project"), {
        permission_level: sharedLevel,
        stages: { stages: [] },
      });
    }
    render(
      <QueryClientProvider client={client}>
        <CapabilitiesProvider
          info={
            loading
              ? "loading"
              : {
                  ...FALLBACK_SERVER_INFO,
                  factory_available: factoryAvailable,
                  features: { factory: true, quick_pick_palette: true },
                }
          }
        >
          <MemoryRouter initialEntries={[initialEntry]}>
            <TooltipProvider>
              <TitleSubject
                showActions={showActions}
                showBoard={showBoard}
                showConsumers={showConsumers}
              />
              {destination && (
                <>
                  <Link to={destination}>Navigate elsewhere</Link>
                  <Link to={initialEntry}>Return to project</Link>
                </>
              )}
            </TooltipProvider>
            <LocationProbe onChange={onLocationChange} />
            <ProjectIdentity />
          </MemoryRouter>
        </CapabilitiesProvider>
      </QueryClientProvider>,
    );
    return client;
  }

  describe("Factory title rename", () => {
    beforeEach(() => {
      mocks.factoryProjectId = "project-1";
      mocks.factoryFeature = true;
    });
    it("offers title rename only after the project list loads successfully", async () => {
      const state = serveProject();
      let finishProjects!: () => void;
      state.projectsGate = new Promise<void>((resolve) => {
        finishProjects = resolve;
      });
      renderTitle({ queryProjects: true });
      await waitFor(() => expect(state.projectsRequested).toBe(true));
      expect(screen.getByRole("heading", { name: "Payments" })).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Payments" })).toBeNull();
      fireEvent.click(screen.getByRole("heading", { name: "Payments" }));
      expect(screen.queryByRole("textbox", { name: "Project name" })).toBeNull();
      expect(state.writes).toEqual([]);
      await act(async () => finishProjects());
      expect(await screen.findByRole("button", { name: "Payments" })).toBeEnabled();
    });

    it.each([false, true])("respects settled URL project ownership (owned: %s)", async (owned) => {
      const state = serveProject();
      mocks.factoryFeature = true;
      mocks.realFactoryProject = true;
      if (!owned) mocks.projects = [];
      renderTitle({
        initialEntry: "/projects/Payments?projectId=project-1",
        factoryAvailable: true,
        queryProjects: true,
      });
      await waitFor(() =>
        expect(screen.getByTestId("resolved-project")).toHaveTextContent("project-1"),
      );
      if (!owned) {
        expect(screen.getByRole("heading", { name: "Payments" })).toBeInTheDocument();
        expect(screen.queryByRole("button", { name: "Payments" })).toBeNull();
        expect(screen.getByRole("button", { name: "Change project icon" })).toBeDisabled();
        expect(state.writes).toEqual([]);
        return;
      }
      fireEvent.click(screen.getByRole("button", { name: "Payments" }));
      const input = screen.getByRole("textbox", { name: "Project name" });
      fireEvent.change(input, { target: { value: "Billing" } });
      fireEvent.keyDown(input, { key: "Enter" });
      expect(await screen.findByRole("button", { name: "Billing" })).toBeEnabled();
      expect(state.writes).toEqual(["PATCH /v1/projects/project-1"]);
      await waitFor(() =>
        expect(screen.getByTestId("location").textContent).toBe(
          "/projects/Billing?projectId=project-1",
        ),
      );
    });

    it("keeps a non-Factory project's title plain and its menu rename available", () => {
      mocks.factoryProjectId = null;
      renderTitle();
      expect(screen.getByRole("heading", { name: "Payments" })).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Payments" })).toBeNull();
      fireEvent.pointerDown(screen.getByRole("button", { name: "Project actions for Payments" }), {
        button: 0,
        ctrlKey: false,
      });
      fireEvent.click(screen.getByRole("menuitem", { name: "Rename project" }));
      expect(mocks.actions.openRename).toHaveBeenCalledOnce();
    });

    it.each([
      { headerRefused: false, settleAway: false },
      { headerRefused: true, settleAway: false },
      { headerRefused: false, settleAway: true },
    ])(
      "keeps sidebar renames authoritative (header refused: $headerRefused, settled away: $settleAway)",
      async ({ headerRefused, settleAway }) => {
        const state = serveProject({ renameError: true });
        let finishRename!: () => void;
        state.renameGate = new Promise<void>((resolve) => {
          finishRename = resolve;
        });
        const finalName = headerRefused ? "Collections" : "Payments";
        const client = renderTitle({
          destination: settleAway ? "/c/another-session" : `/projects/${finalName}`,
        });
        const { result } = renderHook(() => useRenameProject(), {
          wrapper: ({ children }) => (
            <QueryClientProvider client={client}>{children}</QueryClientProvider>
          ),
        });
        act(() =>
          result.current.mutate({ id: "project-1", oldName: "Payments", newName: "Billing" }),
        );
        await waitFor(() => expect(result.current.isPending).toBe(true));
        expect(screen.getByRole("button", { name: "Payments" })).toBeEnabled();
        await act(async () => finishRename());
        await waitFor(() => expect(result.current.isError).toBe(true));
        expect(result.current.error?.message).toBe("Name is already in use");
        const title = await screen.findByRole("button", { name: "Payments" });
        expect(title).toBeEnabled();
        expect(screen.queryByRole("alert")).toBeNull();
        fireEvent.click(title);
        const input = screen.getByRole("textbox", { name: "Project name" });
        expect(input).toHaveValue("Payments");
        state.renameError = headerRefused;
        if (settleAway)
          state.renameGate = new Promise<void>((resolve) => {
            finishRename = resolve;
          });
        fireEvent.change(input, { target: { value: "Billing" } });
        fireEvent.keyDown(input, { key: "Enter" });
        if (settleAway) {
          await waitFor(() =>
            expect(screen.getByRole("button", { name: "Payments" })).toBeDisabled(),
          );
          fireEvent.click(screen.getByRole("link", { name: "Navigate elsewhere" }));
          expect(screen.queryByRole("heading", { name: "Payments" })).toBeNull();
          await act(async () => finishRename());
          await waitFor(() =>
            expect(client.getMutationCache().getAll()[1]?.state.status).toBe("success"),
          );
          expect(state.name).toBe("Billing");
          expect(screen.getByTestId("location").textContent).toBe("/c/another-session");
        } else if (headerRefused) {
          expect(await screen.findByRole("alert")).toHaveTextContent("Name is already in use");
        } else {
          await waitFor(() =>
            expect(screen.getByTestId("location").textContent).toBe("/projects/Billing"),
          );
        }
        state.renameError = false;
        await act(async () => {
          await result.current.mutateAsync({
            id: "project-1",
            oldName: state.name,
            newName: finalName,
          });
        });
        fireEvent.click(
          screen.getByRole("link", {
            name: settleAway ? "Return to project" : "Navigate elsewhere",
          }),
        );
        await waitFor(() =>
          expect(screen.getByTestId("location").textContent).toBe(`/projects/${finalName}`),
        );
        expect(state.name).toBe(finalName);
        const finalTitle = await screen.findByRole("button", { name: finalName });
        await waitFor(() => expect(client.getQueryState(["projects"])?.fetchStatus).toBe("idle"));
        expect(screen.getByTestId("location").textContent).toBe(`/projects/${finalName}`);
        expect(screen.getByRole("heading", { name: finalName })).toBeInTheDocument();
        expect(screen.queryByRole("alert")).toBeNull();
        fireEvent.click(finalTitle);
        expect(screen.getByRole("textbox", { name: "Project name" })).toHaveValue(finalName);
      },
    );

    it("keeps another project's title enabled and free of rename errors", async () => {
      const state = serveProject({ renameError: true });
      let finishRename!: () => void;
      state.renameGate = new Promise<void>((resolve) => {
        finishRename = resolve;
      });
      let finishOtherRename!: () => void;
      state.otherRenameGate = new Promise<void>((resolve) => {
        finishOtherRename = resolve;
      });
      mocks.projects.push({ id: "project-2", name: "Reports" });
      const client = renderTitle({ destination: "/projects/Reports" });
      fireEvent.click(screen.getByRole("button", { name: "Payments" }));
      const input = screen.getByRole("textbox", { name: "Project name" });
      fireEvent.change(input, { target: { value: "Billing" } });
      fireEvent.keyDown(input, { key: "Enter" });
      await waitFor(() => expect(screen.getByRole("button", { name: "Payments" })).toBeDisabled());
      fireEvent.click(screen.getByRole("link", { name: "Navigate elsewhere" }));
      expect(await screen.findByRole("button", { name: "Reports" })).toBeEnabled();
      fireEvent.click(screen.getByRole("button", { name: "Reports" }));
      const otherInput = screen.getByRole("textbox", { name: "Project name" });
      fireEvent.change(otherInput, { target: { value: "Analytics" } });
      fireEvent.keyDown(otherInput, { key: "Enter" });
      await waitFor(() => expect(screen.getByRole("button", { name: "Reports" })).toBeDisabled());
      fireEvent.click(screen.getByRole("link", { name: "Return to project" }));
      expect(await screen.findByRole("button", { name: "Payments" })).toBeDisabled();
      fireEvent.click(screen.getByRole("button", { name: "Payments" }));
      expect(screen.queryByRole("textbox", { name: "Project name" })).toBeNull();
      await act(async () => finishRename());
      await waitFor(() =>
        expect(client.getMutationCache().getAll()[0]?.state.status).toBe("error"),
      );
      await waitFor(() => expect(screen.getByRole("button", { name: "Payments" })).toBeEnabled());
      expect(await screen.findByRole("alert")).toHaveTextContent("Name is already in use");
      fireEvent.click(screen.getByRole("button", { name: "Payments" }));
      const refusedInput = screen.getByRole("textbox", { name: "Project name" });
      expect(refusedInput).toHaveValue("Billing");
      fireEvent.keyDown(refusedInput, { key: "Escape" });
      fireEvent.click(screen.getByRole("link", { name: "Navigate elsewhere" }));
      expect(await screen.findByRole("button", { name: "Reports" })).toBeDisabled();
      expect(screen.queryByRole("alert")).toBeNull();
      await act(async () => finishOtherRename());
      expect(await screen.findByRole("button", { name: "Analytics" })).toBeEnabled();
      expect(screen.queryByRole("alert")).toBeNull();
      expect(state.writes).toEqual([
        "PATCH /v1/projects/project-1",
        "PATCH /v1/projects/project-2",
      ]);
    });

    it("keeps newer sidebar names authoritative after an older rename response settles", async () => {
      const state = serveProject();
      let finishRenameResponse!: () => void;
      state.renameResponseGate = new Promise<void>((resolve) => {
        finishRenameResponse = resolve;
      });
      const client = renderTitle({ destination: "/projects/Support" });
      fireEvent.click(screen.getByRole("button", { name: "Payments" }));
      const input = screen.getByRole("textbox", { name: "Project name" });
      fireEvent.change(input, { target: { value: "Billing" } });
      fireEvent.keyDown(input, { key: "Enter" });
      await waitFor(() => expect(state.renameResponsePending).toBe(true));
      expect(state.name).toBe("Billing");
      state.renameResponseGate = null;
      let finishProjects!: () => void;
      state.projectsGate = new Promise<void>((resolve) => {
        finishProjects = resolve;
      });
      const { result } = renderHook(
        () => ({ rename: useRenameProject(), projects: useProjects() }),
        {
          wrapper: ({ children }) => (
            <QueryClientProvider client={client}>{children}</QueryClientProvider>
          ),
        },
      );
      await act(async () => {
        await result.current.rename.mutateAsync({
          id: "project-1",
          oldName: "Payments",
          newName: "Support",
        });
      });
      fireEvent.click(screen.getByRole("link", { name: "Navigate elsewhere" }));
      expect(await screen.findByRole("heading", { name: "Support" })).toBeInTheDocument();
      await act(async () => finishRenameResponse());
      await waitFor(() =>
        expect(client.getMutationCache().getAll()[0]?.state.status).toBe("success"),
      );
      const expectedProjects = [{ id: "project-1", name: "Support" }];
      expect(client.getQueryData(["projects"])).toEqual(expectedProjects);
      await waitFor(() => expect(result.current.projects.data).toEqual(expectedProjects));
      expect(state.name).toBe("Support");
      expect(screen.getByTestId("location").textContent).toBe("/projects/Support");
      expect(screen.getByRole("heading", { name: "Support" })).toBeInTheDocument();
      expect(client.getQueryState(["projects"])?.fetchStatus).toBe("fetching");
      state.projectsError = true;
      await act(async () => finishProjects());
      await waitFor(() => expect(client.getQueryState(["projects"])?.status).toBe("error"));
      expect(client.getQueryData(["projects"])).toEqual(expectedProjects);
      expect(result.current.projects.data).toEqual(expectedProjects);
      await waitFor(() => expect(screen.getByRole("button", { name: "Support" })).toBeEnabled());
      expect(mocks.menuArgs.slice(0, 2)).toEqual(["Support", "project-1"]);
    });

    it("keeps the newer name when an older committed PATCH response arrives late", async () => {
      const state = serveProject();
      let finishResponse!: () => void;
      state.renameResponseGate = new Promise<void>((resolve) => {
        finishResponse = resolve;
      });
      const client = renderTitle({ destination: "/projects/Support" });
      fireEvent.click(screen.getByRole("button", { name: "Payments" }));
      const input = screen.getByRole("textbox", { name: "Project name" });
      fireEvent.change(input, { target: { value: "Billing" } });
      fireEvent.keyDown(input, { key: "Enter" });
      await waitFor(() => expect(state.name).toBe("Billing"));
      state.renameResponseGate = null;
      let finishProjects!: () => void;
      state.projectsGate = new Promise<void>((resolve) => {
        finishProjects = resolve;
      });
      const { result } = renderHook(() => useRenameProject(), {
        wrapper: ({ children }) => (
          <QueryClientProvider client={client}>{children}</QueryClientProvider>
        ),
      });
      await act(async () => {
        await result.current.mutateAsync({
          id: "project-1",
          oldName: "Payments",
          newName: "Support",
        });
      });
      fireEvent.click(screen.getByRole("link", { name: "Navigate elsewhere" }));
      await act(async () => finishResponse());
      await waitFor(() =>
        expect(client.getMutationCache().getAll()[0]?.state.status).toBe("success"),
      );
      expect(state.name).toBe("Support");
      expect(client.getQueryData(["projects"])).toEqual([{ id: "project-1", name: "Support" }]);
      state.projectsError = true;
      await act(async () => finishProjects());
      await waitFor(() => expect(client.getQueryState(["projects"])?.status).toBe("error"));
      expect(client.getQueryData(["projects"])).toEqual([{ id: "project-1", name: "Support" }]);
      await waitFor(() => expect(screen.getByRole("button", { name: "Support" })).toBeEnabled());
      expect(screen.getByTestId("location").textContent).toBe("/projects/Support");
    });

    it.each([false, true])(
      "keeps a saved title rename after a refused sidebar attempt (stale replay: %s)",
      async (staleReplay) => {
        resetLandingDraft();
        localStorage.clear();
        const state = serveProject({ boardTickets: true });
        mocks.realFactoryProject = true;
        let finishRenameResponse!: () => void;
        state.renameResponseGate = new Promise<void>((resolve) => {
          finishRenameResponse = resolve;
        });
        const client = renderTitle({
          factoryAvailable: true,
          showBoard: true,
          showConsumers: true,
          initialEntry: "/projects/Payments?filter=unread",
          destination: "/projects/Billing?filter=unread",
        });
        expect(await screen.findByText("Existing Factory ticket")).toBeInTheDocument();
        fireEvent.click(screen.getByRole("button", { name: "Payments" }));
        const input = screen.getByRole("textbox", { name: "Project name" });
        fireEvent.change(input, { target: { value: "Billing" } });
        fireEvent.keyDown(input, { key: "Enter" });
        await waitFor(() => expect(state.renameResponsePending).toBe(true));
        state.projectsError = true;
        state.renameError = true;
        const { result } = renderHook(() => useRenameProject(), {
          wrapper: ({ children }) => (
            <QueryClientProvider client={client}>{children}</QueryClientProvider>
          ),
        });
        await act(async () => {
          await expect(
            result.current.mutateAsync({ id: "project-1", oldName: "Payments", newName: "Taken" }),
          ).rejects.toThrow("Name is already in use");
        });
        expect(state.name).toBe("Billing");
        await waitFor(() => expect(client.getQueryState(["projects"])?.status).toBe("error"));
        let replayStaleList = staleReplay;
        // Replay a stale list update after the saved name is published.
        const unsubscribe = client.getQueryCache().subscribe(() => {
          if (!replayStaleList) return;
          const projects = client.getQueryData<ProjectSummary[]>(["projects"]);
          if (
            !projects ||
            projects.find((project) => project.id === "project-1")?.name !== "Billing"
          )
            return;
          replayStaleList = false;
          client.setQueryData(
            ["projects"],
            projects.map((project) =>
              project.id === "project-1" ? { ...project, name: "Payments" } : project,
            ),
          );
          void client.invalidateQueries({ queryKey: ["projects"], refetchType: "none" });
        });
        await act(async () => finishRenameResponse());
        await waitFor(() =>
          expect(client.getMutationCache().getAll()[0]?.state.status).toBe("success"),
        );
        await waitFor(() => expect(client.getQueryState(["projects"])?.status).toBe("error"));
        await act(async () => {
          await new Promise((resolve) => {
            setTimeout(resolve, 0);
          });
        });
        unsubscribe();
        const cachedName = staleReplay ? "Payments" : "Billing";
        expect(client.getQueryData(["projects"])).toEqual([{ id: "project-1", name: cachedName }]);
        if (staleReplay) {
          expect(screen.getByTestId("location").textContent).toBe(
            "/projects/Payments?filter=unread",
          );
          expect(screen.getByRole("button", { name: /^(Payments|Billing)$/ })).toBeDisabled();
        }
        expect(await screen.findByText("Existing Factory ticket")).toBeInTheDocument();
        state.projectsError = false;
        await act(async () => {
          await client.invalidateQueries({ queryKey: ["projects"] });
        });
        await waitFor(() =>
          expect(screen.getByTestId("location").textContent).toBe(
            "/projects/Billing?filter=unread",
          ),
        );
        expect(await screen.findByText("Existing Factory ticket")).toBeInTheDocument();
        fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
          target: { value: "Start after recovery" },
        });
        fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));
        await waitFor(() => expect(state.createdSessions).toHaveLength(1));
        expect(state.createdSessions[0]?.project_id).toBe("project-1");
        expect(state.createdSessions[0]?.labels?.omni_project).toBeUndefined();
        expect(state.writes).not.toContain("POST /v1/projects");
        await waitFor(() =>
          expect(screen.getByTestId("location").textContent).toBe("/c/created-session"),
        );
        fireEvent.click(screen.getByRole("link", { name: "Navigate elsewhere" }));
        await waitFor(() =>
          expect(screen.getByTestId("location").textContent).toBe(
            "/projects/Billing?filter=unread",
          ),
        );
        expect(await screen.findByText("Existing Factory ticket")).toBeInTheDocument();
      },
    );

    it("renames a first-class project without patching its members", async () => {
      const state = serveProject({
        sessions: [
          {
            id: "member",
            title: "Existing session",
            labels: {},
            permission_level: null,
            status: "idle",
            created_at: 1,
            updated_at: 1,
            project_id: "project-1",
          },
        ],
      });
      renderTitle({ initialEntry: "/projects/Payments?filter=unread" });
      fireEvent.click(screen.getByRole("button", { name: "Payments" }));
      const input = screen.getByRole("textbox", { name: "Project name" });
      fireEvent.change(input, { target: { value: "Billing" } });
      fireEvent.keyDown(input, { key: "Enter" });
      await waitFor(() =>
        expect(screen.getByTestId("location").textContent).toBe("/projects/Billing?filter=unread"),
      );
      expect(state.writes).toEqual(["PATCH /v1/projects/project-1"]);
    });

    it.each([
      { factoryAvailable: true, refreshError: false },
      { factoryAvailable: true, refreshError: true },
    ])(
      "keeps board and composer filing intact during a pending rename response (Factory: $factoryAvailable, refresh failed: $refreshError)",
      async ({ factoryAvailable, refreshError }) => {
        resetLandingDraft();
        localStorage.clear();
        const sessions = [
          {
            id: "member",
            title: "Existing project session",
            status: "idle",
            created_at: 1,
            updated_at: 1,
            project_id: "project-1",
            labels: {},
          },
        ] as Conversation[];
        const state = serveProject({ sessions, boardTickets: true });
        mocks.realFactoryProject = true;
        mocks.factoryFeature = factoryAvailable;
        let finishRenameResponse!: () => void;
        state.renameResponseGate = new Promise<void>((resolve) => {
          finishRenameResponse = resolve;
        });
        const locationChanges = vi.fn();
        const client = renderTitle({
          factoryAvailable,
          showBoard: true,
          showConsumers: true,
          initialEntry: "/projects/Payments?filter=unread",
          onLocationChange: locationChanges,
          destination: "/c/another-session",
        });
        expect(await screen.findByText("Existing Factory ticket")).toBeInTheDocument();
        fireEvent.click(screen.getByRole("button", { name: "Payments" }));
        const input = screen.getByRole("textbox", { name: "Project name" });
        fireEvent.change(input, { target: { value: "Billing" } });
        fireEvent.keyDown(input, { key: "Enter" });
        await waitFor(() => expect(state.renameResponsePending).toBe(true));
        expect(client.getQueryData(["projects"])).toEqual([{ id: "project-1", name: "Payments" }]);
        expect(screen.getByTestId("location").textContent).toBe("/projects/Payments?filter=unread");
        expect(screen.getByText("Existing Factory ticket")).toBeInTheDocument();
        fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
          target: { value: "Start during rename" },
        });
        fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));
        await waitFor(() => expect(state.createdSessions).toHaveLength(1));
        expect(state.createdSessions[0]?.project_id).toBe("project-1");
        expect(state.createdSessions[0]?.labels?.omni_project).toBeUndefined();
        expect(state.writes).not.toContain("POST /v1/projects");
        await waitFor(() =>
          expect(screen.getByTestId("location").textContent).toBe("/c/created-session"),
        );
        fireEvent.click(screen.getByRole("link", { name: "Return to project" }));
        await waitFor(() => expect(locationChanges).toHaveBeenCalledTimes(3));
        await act(async () => {
          await client.invalidateQueries({ queryKey: ["projects"] });
        });
        expect(client.getQueryData(["projects"])).toEqual([{ id: "project-1", name: "Billing" }]);
        await waitFor(() => expect(screen.queryByRole("button", { name: "Payments" })).toBeNull());
        expect(screen.getByTestId("location").textContent).toBe("/projects/Payments?filter=unread");
        expect(locationChanges).toHaveBeenCalledTimes(3);
        expect(screen.getByText("Existing Factory ticket")).toBeInTheDocument();
        fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
          target: { value: "Start after projects refresh" },
        });
        fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));
        await waitFor(() => expect(state.createdSessions).toHaveLength(2));
        expect(state.createdSessions[1]?.project_id).toBe("project-1");
        expect(state.createdSessions[1]?.labels?.omni_project).toBeUndefined();
        expect(state.writes).not.toContain("POST /v1/projects");
        await waitFor(() =>
          expect(screen.getByTestId("location").textContent).toBe("/c/created-session"),
        );
        fireEvent.click(screen.getByRole("link", { name: "Return to project" }));
        await waitFor(() => expect(locationChanges).toHaveBeenCalledTimes(5));
        let finishProjects!: () => void;
        state.projectsGate = new Promise<void>((resolve) => {
          finishProjects = resolve;
        });
        await act(async () => finishRenameResponse());
        await waitFor(() =>
          expect(client.getMutationCache().getAll()[0]?.state.status).toBe("success"),
        );
        expect(client.getQueryState(["projects"])?.fetchStatus).toBe("fetching");
        await waitFor(() =>
          expect(screen.getByTestId("location").textContent).toBe(
            "/projects/Billing?filter=unread",
          ),
        );
        expect(locationChanges).toHaveBeenCalledTimes(6);
        state.projectsError = refreshError;
        await act(async () => finishProjects());
        await waitFor(() =>
          expect(screen.getByTestId("location").textContent).toBe(
            "/projects/Billing?filter=unread",
          ),
        );
        expect(client.getQueryState(["projects"])?.status).toBe(refreshError ? "error" : "success");
        expect(client.getQueryData(["projects"])).toEqual([{ id: "project-1", name: "Billing" }]);
        await waitFor(() =>
          expect(locationChanges.mock.calls).toEqual([
            ["/projects/Payments?filter=unread"],
            ["/c/created-session"],
            ["/projects/Payments?filter=unread"],
            ["/c/created-session"],
            ["/projects/Payments?filter=unread"],
            ["/projects/Billing?filter=unread"],
          ]),
        );
        await act(async () => {
          await client.invalidateQueries({ queryKey: ["projects"] });
        });
        expect(locationChanges).toHaveBeenCalledTimes(6);
      },
    );

    const renameCases = [
      { name: "enter", via: "enter", holdRefresh: false, projectsError: false },
      { name: "blur", via: "blur", holdRefresh: false, projectsError: false },
      {
        name: "enter while the project refresh is pending",
        via: "enter",
        holdRefresh: true,
        projectsError: false,
      },
      {
        name: "enter while a sidebar rename supersedes the refresh",
        via: "enter",
        holdRefresh: true,
        projectsError: false,
        sidebarRename: true,
      },
      {
        name: "enter while a sidebar rename restores the original name",
        via: "enter",
        holdRefresh: true,
        projectsError: false,
        sidebarRename: true,
        restoredName: true,
      },
      {
        name: "enter when the refreshed list omits the renamed id",
        via: "enter",
        holdRefresh: true,
        projectsError: false,
        missingProject: true,
      },
      {
        name: "enter with failed Factory project refresh",
        via: "enter",
        holdRefresh: true,
        projectsError: true,
      },
      {
        name: "enter with failed project refresh for a Factory URL with an existing projectId",
        via: "enter",
        holdRefresh: true,
        projectsError: true,
        factoryAvailable: true,
        existingProjectId: true,
      },
    ];
    it.each(renameCases)("renames an owned project from its title on $name", async (testCase) => {
      const {
        via,
        holdRefresh,
        projectsError,
        sidebarRename,
        restoredName,
        missingProject,
        factoryAvailable,
        existingProjectId,
      } = {
        sidebarRename: false,
        restoredName: false,
        missingProject: false,
        factoryAvailable: true,
        existingProjectId: false,
        ...testCase,
      };
      const newName = holdRefresh ? "Billing" : "Billing & Payments";
      const waitForList = sidebarRename || missingProject;
      const state = serveProject();
      if (projectsError) {
        mocks.realFactoryProject = true;
        mocks.factoryFeature = factoryAvailable;
      }
      let finishRenameResponse!: () => void;
      if (via === "enter" && (!holdRefresh || waitForList))
        state.renameResponseGate = new Promise<void>((resolve) => {
          finishRenameResponse = resolve;
        });
      const initialEntry = projectsError
        ? `/projects/Payments?tab=summary&filter=unread${existingProjectId ? "&projectId=project-1" : ""}`
        : "/projects/Payments";
      const client = renderTitle({
        queryProjects: true,
        initialEntry,
        factoryAvailable,
        showBoard: false,
      });
      await waitFor(() => expect(client.getQueryData(["projects"])).toEqual(mocks.projects));
      const title = await screen.findByRole("button", { name: "Payments" });
      fireEvent.click(title);
      const input = screen.getByRole("textbox", { name: "Project name" }) as HTMLInputElement;
      expect(input).toHaveFocus();
      expect([input.selectionStart, input.selectionEnd]).toEqual([0, "Payments".length]);
      let finishProjects!: () => void;
      if (holdRefresh) {
        state.projectsRequested = false;
        state.projectsError = projectsError;
        state.projectsGate = new Promise<void>((resolve) => {
          finishProjects = resolve;
        });
      }
      fireEvent.change(input, { target: { value: `  ${newName}  ` } });
      if (via === "enter") fireEvent.keyDown(input, { key: "Enter" });
      else fireEvent.blur(input);
      if (via === "enter" && !holdRefresh) {
        await waitFor(() => expect(state.renameResponsePending).toBe(true));
        expect(state.name).toBe(newName);
        const savingTitle = screen.getByRole("button", { name: "Payments" });
        mocks.projects = [];
        await act(async () => {
          await client.invalidateQueries({ queryKey: ["projects"] });
        });
        expect(client.getQueryData(["projects"])).toEqual([]);
        await waitFor(() => expect(savingTitle).not.toBeInTheDocument());
        expect(screen.getByTestId("location").textContent).toBe(initialEntry);
        expect(screen.queryByRole("button", { name: "Payments" })).toBeNull();
        fireEvent.click(screen.getByRole("heading", { name: "Payments" }));
        expect(screen.queryByRole("textbox", { name: "Project name" })).toBeNull();
        expect(state.writes).toEqual(["PATCH /v1/projects/project-1"]);
        mocks.projects = [{ id: "project-1", name: newName }];
        await act(async () => finishRenameResponse());
      }
      if (waitForList) {
        await waitFor(() => expect(state.renameResponsePending).toBe(true));
        act(() => client.setQueryData(["projects"], []));
        await act(async () => finishRenameResponse());
        state.renameResponseGate = null;
      }
      await waitFor(() =>
        expect(
          screen.getByRole("heading", { name: waitForList ? "Payments" : newName }),
        ).toBeInTheDocument(),
      );
      expect(state.name).toBe(newName);
      if (holdRefresh) {
        await waitFor(() =>
          expect(client.getMutationCache().getAll()[0]?.state.status).toBe("success"),
        );
        expect(state.projectsRequested).toBe(true);
        expect(client.getQueryState(["projects"])?.fetchStatus).toBe("fetching");
        if (waitForList) {
          expect(screen.getByTestId("location").textContent).toBe(initialEntry);
          expect(screen.queryByRole("button", { name: "Payments" })).toBeNull();
        } else {
          await waitFor(() =>
            expect(screen.getByTestId("location").textContent).toBe(
              initialEntry.replace("/Payments", `/${newName}`),
            ),
          );
          expect(screen.getByRole("button", { name: newName })).toBeEnabled();
        }
        if (sidebarRename) {
          const { result } = renderHook(() => useRenameProject(), {
            wrapper: ({ children }) => (
              <QueryClientProvider client={client}>{children}</QueryClientProvider>
            ),
          });
          await act(async () => {
            await result.current.mutateAsync({
              id: "project-1",
              oldName: "Billing",
              newName: restoredName ? "Payments" : "Invoices",
            });
          });
          expect(state.name).toBe(restoredName ? "Payments" : "Invoices");
        }
        if (missingProject) mocks.projects = [];
        await act(async () => finishProjects());
        await waitFor(() => expect(client.getQueryState(["projects"])?.fetchStatus).toBe("idle"));
        if (missingProject) {
          expect(client.getQueryData(["projects"])).toEqual([]);
          expect(screen.getByTestId("location").textContent).toBe(initialEntry);
          expect(screen.getByRole("heading", { name: "Payments" })).toBeInTheDocument();
          return;
        }
        const expectedName = sidebarRename ? (restoredName ? "Payments" : "Invoices") : newName;
        await waitFor(() =>
          expect(screen.getByRole("button", { name: expectedName })).toBeEnabled(),
        );
        if (projectsError) {
          expect(client.getQueryState(["projects"])?.status).toBe("error");
          const expectedRoute = `/projects/Billing?tab=summary&filter=unread${existingProjectId ? "&projectId=project-1" : ""}`;
          await waitFor(() =>
            expect(screen.getByTestId("location").textContent).toBe(expectedRoute),
          );
          expect(screen.getByRole("heading", { name: newName })).toBeInTheDocument();
          if (existingProjectId) {
            expect(screen.getByTestId("owned-project-name")).toHaveTextContent(newName);
            expect(client.getQueryData(["projects"])).toEqual([{ id: "project-1", name: newName }]);
          }
          expect(screen.queryByText("This shared project is unavailable.")).toBeNull();
          expect(screen.queryByText("Couldn’t load this project’s board.")).toBeNull();
          fireEvent.click(screen.getByRole("button", { name: newName }));
          expect(screen.getByRole("textbox", { name: "Project name" })).toHaveValue(newName);
          fireEvent.keyDown(screen.getByRole("textbox", { name: "Project name" }), {
            key: "Escape",
          });
          state.projectsError = false;
          await act(async () => {
            await client.invalidateQueries({ queryKey: ["projects"] });
          });
          await waitFor(() => expect(client.getQueryState(["projects"])?.status).toBe("success"));
          expect(screen.getByTestId("location").textContent).toBe(expectedRoute);
          expect(screen.getByRole("heading", { name: newName })).toBeInTheDocument();
          expect(screen.getByRole("button", { name: newName })).toBeEnabled();
          return;
        }
        if (sidebarRename) {
          await waitFor(() =>
            expect(screen.getByTestId("location").textContent).toBe(`/projects/${expectedName}`),
          );
          return;
        }
      }
      await waitFor(() =>
        expect(screen.getByTestId("location")).toHaveTextContent(
          `/projects/${encodeURIComponent(newName)}`,
        ),
      );
      if (via === "enter" && !holdRefresh) {
        const savedTitle = await screen.findByRole("button", { name: newName });
        expect(savedTitle).toBeEnabled();
        expect(savedTitle).toHaveFocus();
        expect(state.writes).toEqual(["PATCH /v1/projects/project-1"]);
        state.renameResponseGate = null;
        fireEvent.click(savedTitle);
        const secondInput = screen.getByRole("textbox", { name: "Project name" });
        fireEvent.change(secondInput, { target: { value: "Invoices" } });
        fireEvent.keyDown(secondInput, { key: "Enter" });
        await waitFor(() => expect(state.name).toBe("Invoices"));
        await screen.findByRole("button", { name: "Invoices" });
        expect(state.writes).toEqual([
          "PATCH /v1/projects/project-1",
          "PATCH /v1/projects/project-1",
        ]);
      }
    });

    it.each([
      ["/projects/Reports?tab=summary", "/projects/Reports?tab=summary", false],
      ["/c/another-session", "/c/another-session", false],
      ["/c/another-session", "/projects/Billing", true],
      ["/projects/Payments?tab=summary", "/projects/Billing?tab=summary", false],
      [
        "/projects/Payments?projectId=other-project",
        "/projects/Payments?projectId=other-project",
        false,
      ],
    ])(
      "keeps the current destination when a pending rename settles (%s)",
      async (destination, expected, returnBeforeCompletion) => {
        const state = serveProject();
        let finishRename!: () => void;
        state.renameGate = new Promise<void>((resolve) => {
          finishRename = resolve;
        });
        renderTitle({ destination });
        fireEvent.click(screen.getByRole("button", { name: "Payments" }));
        const input = screen.getByRole("textbox", { name: "Project name" });
        fireEvent.change(input, { target: { value: "Billing" } });
        fireEvent.blur(input);
        await waitFor(() =>
          expect(screen.getByRole("button", { name: "Payments" })).toBeDisabled(),
        );
        fireEvent.click(screen.getByRole("link", { name: "Navigate elsewhere" }));
        await waitFor(() => expect(screen.getByTestId("location").textContent).toBe(destination));
        if (returnBeforeCompletion) {
          fireEvent.click(screen.getByRole("link", { name: "Return to project" }));
          expect(await screen.findByRole("button", { name: "Payments" })).toBeDisabled();
        }
        await act(async () => finishRename());
        await waitFor(() => expect(state.name).toBe("Billing"));
        await waitFor(() => expect(screen.getByTestId("location").textContent).toBe(expected));
      },
    );

    it("cancels a title edit with Escape and ignores an empty name", async () => {
      const state = serveProject();
      renderTitle();
      fireEvent.click(screen.getByRole("button", { name: "Payments" }));
      let input = screen.getByRole("textbox", { name: "Project name" });
      fireEvent.change(input, { target: { value: "Discarded" } });
      await act(async () => fireEvent.keyDown(input, { key: "Escape" }));
      expect(screen.queryByRole("textbox", { name: "Project name" })).toBeNull();
      expect(screen.getByRole("heading", { name: "Payments" })).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Payments" })).toHaveFocus();
      fireEvent.click(screen.getByRole("button", { name: "Payments" }));
      input = screen.getByRole("textbox", { name: "Project name" });
      fireEvent.change(input, { target: { value: "   " } });
      await act(async () => fireEvent.blur(input));
      expect(screen.getByRole("heading", { name: "Payments" })).toBeInTheDocument();
      expect(state.name).toBe("Payments");
      expect(screen.getByTestId("location")).toHaveTextContent(/^\/projects\/Payments$/);
    });

    it("keeps the saved title and shows the server error after a refused rename", async () => {
      serveProject({ renameError: true });
      renderTitle();
      fireEvent.click(screen.getByRole("button", { name: "Payments" }));
      const input = screen.getByRole("textbox", { name: "Project name" });
      fireEvent.change(input, { target: { value: "Billing" } });
      fireEvent.keyDown(input, { key: "Enter" });
      expect(await screen.findByRole("alert")).toHaveTextContent("Name is already in use");
      expect(screen.getByRole("button", { name: "Payments" })).toHaveFocus();
      expect(screen.getByRole("heading", { name: "Payments" })).toBeInTheDocument();
      expect(screen.getByTestId("location")).toHaveTextContent(/^\/projects\/Payments$/);
      fireEvent.click(screen.getByRole("button", { name: "Payments" }));
      expect(screen.getByRole("textbox", { name: "Project name" })).toHaveValue("Billing");
    });
  });

  function setHeaderViewport(width: number) {
    mocks.isMobile = width < 1181;
    const matchMedia = window.matchMedia;
    vi.stubGlobal("matchMedia", (query: string) => ({
      ...matchMedia(query),
      matches: query === "(max-width: 599.98px)" && width < 600,
    }));
  }

  it.each(PROJECT_VIEW_SEARCHES)(
    "keeps only the unboxed Lead and overflow controls on phones and opens their existing actions (%s)",
    async (_view, viewSearch) => {
      setHeaderViewport(390);
      serveProject({ leadSession: "session-lead", betaAvailable: true });
      mocks.factoryFeature = true;
      mocks.realFactoryProject = true;
      renderTitle({
        factoryAvailable: true,
        showActions: true,
        initialEntry: `/projects/Payments${viewSearch && `?${viewSearch}`}`,
      });
      const lead = await screen.findByRole("button", { name: "Open Coordinator chat" });
      const overflow = screen.getByRole("button", { name: "Project actions for Payments" });
      expect(screen.getAllByRole("button")).toEqual([lead, overflow]);
      expect(lead).toHaveAttribute("data-variant", "ghost");
      expect(lead).toHaveClass("border-none", "shadow-none");
      expect(overflow).toHaveAttribute("data-variant", "ghost");
      fireEvent.click(lead);
      await waitFor(() =>
        expect(screen.getByTestId("location")).toHaveTextContent(
          `?${viewSearch && `${viewSearch}&`}session=session-lead`,
        ),
      );
      expect(lead).toHaveAttribute("aria-label", "Close Coordinator chat");

      fireEvent.pointerDown(overflow, { button: 0, ctrlKey: false });
      expect(await screen.findByRole("menuitem", { name: "Connections" })).toBeInTheDocument();
      expect(screen.getByRole("menuitem", { name: "Project settings" })).toBeInTheDocument();
      act(() => useProjectComposerStore.setState({ open: true }));
      fireEvent.click(screen.getByRole("menuitem", { name: "New ticket" }));
      await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
      const ticketLocation = screen.getByTestId("location").textContent!;
      expect(new URL(ticketLocation, "https://example.test").search).toBe(
        `?${viewSearch && `${viewSearch}&`}ticket=new`,
      );
      expect(useProjectComposerStore.getState().open).toBe(false);
      act(() => focusNewTicketTrigger());
      expect(overflow).toHaveFocus();

      fireEvent.pointerDown(overflow, { button: 0, ctrlKey: false });
      fireEvent.click(await screen.findByRole("menuitem", { name: "Project settings" }));
      expect(mocks.actions.openSettings).toHaveBeenCalledOnce();
      await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());

      fireEvent.pointerDown(overflow, { button: 0, ctrlKey: false });
      fireEvent.click(await screen.findByRole("menuitem", { name: "Connections" }));
      expect(await screen.findByRole("dialog", { name: "Connections" })).toBeInTheDocument();
      expect(
        await within(await screen.findByRole("region", { name: "Slack" })).findByRole("button", {
          name: "Open",
        }),
      ).toBeInTheDocument();
      expect(screen.queryByRole("menu")).toBeNull();
      fireEvent.keyDown(screen.getByRole("dialog", { name: "Connections" }), { key: "Escape" });
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      expect(overflow).toHaveFocus();
    },
  );

  it("omits unavailable Connections from the owner's phone menu", async () => {
    setHeaderViewport(390);
    serveProject({ leadSession: "session-lead" });
    mocks.factoryFeature = true;
    mocks.realFactoryProject = true;
    renderTitle({ factoryAvailable: true, showActions: true });
    await screen.findByRole("button", { name: "Open Coordinator chat" });
    fireEvent.pointerDown(screen.getByRole("button", { name: "Project actions for Payments" }), {
      button: 0,
      ctrlKey: false,
    });
    expect(await screen.findByRole("menuitem", { name: "New ticket" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "Connections" })).toBeNull();
  });

  it("keeps ticket creation and owner settings out of a shared Viewer's phone menu", async () => {
    setHeaderViewport(390);
    serveProject({ leadSession: "session-lead", level: 1 });
    mocks.factoryFeature = true;
    mocks.realFactoryProject = true;
    mocks.projects = [];
    renderTitle({
      factoryAvailable: true,
      showActions: true,
      initialEntry: "/projects/Payments?projectId=project-1",
    });
    await screen.findByRole("button", { name: "Open Coordinator chat" });
    expect(screen.getAllByRole("button")).toHaveLength(2);
    fireEvent.pointerDown(screen.getByRole("button", { name: "Project actions for Payments" }), {
      button: 0,
      ctrlKey: false,
    });
    expect(await screen.findByRole("menuitem", { name: "Connections" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "New ticket" })).toBeNull();
    expect(screen.queryByRole("menuitem", { name: "Project settings" })).toBeNull();
  });

  it.each([820, 1440])(
    "keeps the existing buttons and overflow without duplicates at %ipx",
    async (width) => {
      setHeaderViewport(width);
      serveProject({ leadSession: "session-lead", betaAvailable: true });
      mocks.factoryFeature = true;
      mocks.realFactoryProject = true;
      renderTitle({ factoryAvailable: true, showActions: true });
      const newTicket = await screen.findByRole("button", { name: "New ticket" });
      if (width >= 1181) await screen.findByRole("button", { name: "Chat with Coordinator" });
      expect(newTicket).toHaveAttribute("data-variant", width < 1181 ? "default" : "outline");
      expect(screen.getByRole("button", { name: "Connections" })).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Project settings" })).toBeInTheDocument();
      fireEvent.pointerDown(screen.getByRole("button", { name: "Project actions for Payments" }), {
        button: 0,
        ctrlKey: false,
      });
      await screen.findByRole("menuitem", { name: "Rename project" });
      for (const name of ["Connections", "New ticket", "Project settings"]) {
        expect(screen.queryByRole("menuitem", { name })).toBeNull();
      }
    },
  );

  it.each([390, 1440])(
    "keeps an owned Viewer’s session action without ticket creation at %ipx",
    async (width) => {
      setHeaderViewport(width);
      serveProject({ leadSession: "session-lead", level: 1 });
      mocks.factoryFeature = true;
      mocks.realFactoryProject = true;
      renderTitle({ factoryAvailable: true, showActions: true });
      await waitFor(() =>
        expect(screen.getByTestId("resolved-project")).toHaveTextContent("project-1"),
      );
      if (width < 600) {
        await screen.findByRole("button", { name: "Open Coordinator chat" });
        expect(screen.getAllByRole("button")).toHaveLength(2);
        fireEvent.pointerDown(
          screen.getByRole("button", { name: "Project actions for Payments" }),
          {
            button: 0,
            ctrlKey: false,
          },
        );
        expect(screen.queryByRole("menuitem", { name: "New ticket" })).toBeNull();
        fireEvent.click(await screen.findByRole("menuitem", { name: "New session" }));
        expect(screen.getByTestId("location")).toHaveTextContent("/?project=Payments");
      } else {
        fireEvent.click(await screen.findByRole("button", { name: "New session" }));
        expect(useProjectComposerStore.getState().open).toBe(true);
      }
      expect(screen.queryByRole("button", { name: "Chat with Coordinator" })).toBeNull();
      expect(screen.queryByRole("button", { name: "New ticket" })).toBeNull();
    },
  );

  it.each(PROJECT_VIEW_SEARCHES)(
    "prioritizes the desktop Lead action only while the settled roster has a session (%s)",
    async (_view, viewSearch) => {
      const state = serveProject({ leadSession: "session-lead", betaAvailable: true });
      mocks.factoryFeature = true;
      mocks.realFactoryProject = true;
      const client = renderTitle({
        factoryAvailable: true,
        showActions: true,
        initialEntry: `/projects/Payments${viewSearch && `?${viewSearch}`}`,
      });
      const newTicket = await screen.findByRole("button", { name: "New ticket" });
      const chat = await screen.findByRole("button", { name: "Chat with Coordinator" });
      expect(
        screen.getAllByRole("button", { name: /^(Chat with Coordinator|New ticket)$/ }),
      ).toHaveLength(2);
      expect(chat).toHaveAttribute("data-variant", "default");
      expect(newTicket).toHaveAttribute("data-variant", "outline");
      // Below xl both are icon-only, so their names come from aria-label.
      expect(chat).toHaveAttribute("aria-label", "Chat with Coordinator");
      expect(newTicket).toHaveAttribute("aria-label", "New ticket");
      fireEvent.click(chat);
      await waitFor(() =>
        expect(screen.getByTestId("location")).toHaveTextContent(
          `?${viewSearch && `${viewSearch}&`}session=session-lead`,
        ),
      );
      render(
        <section data-project-session-panel="">
          <textarea aria-label="Unanswered question" />
          <div data-composer-input-area="">
            <textarea data-composer-input="" aria-label="Disabled composer" disabled />
            <textarea data-composer-input="" aria-label="Lead message" />
          </div>
        </section>,
      );
      fireEvent.click(chat);
      expect(screen.getByTestId("location")).toHaveTextContent(
        `?${viewSearch && `${viewSearch}&`}session=session-lead`,
      );
      expect(screen.getByRole("textbox", { name: "Lead message" })).toHaveFocus();
      state.leadSession = null;
      await act(async () => {
        await client.invalidateQueries({ queryKey: factoryKeys.identities("project-1") });
      });
      await waitFor(() =>
        expect(screen.getByRole("button", { name: "New ticket" })).toHaveAttribute(
          "data-variant",
          "default",
        ),
      );
      expect(screen.queryByRole("button", { name: /^Chat with / })).toBeNull();
    },
  );

  it.each([false, true])("opens owner settings and actions (Factory: %s)", (factoryFeature) => {
    mocks.factoryFeature = factoryFeature;
    renderTitle();
    fireEvent.click(screen.getByRole("button", { name: "Project settings" }));
    expect(mocks.actions.openSettings).toHaveBeenCalledOnce();

    fireEvent.pointerDown(screen.getByRole("button", { name: "Project actions for Payments" }), {
      button: 0,
    });
    expect(screen.getAllByRole("menuitem").map((item) => item.textContent)).toEqual([
      "Rename project",
      "Delete project",
    ]);
    fireEvent.click(screen.getByRole("menuitem", { name: "Delete project" }));
    expect(mocks.actions.openDelete).toHaveBeenCalledOnce();
  });

  it.each([
    // A shared member still reads the mandate, from a menu without the owner's actions.
    { name: "Viewer", level: 1, menu: ["View mandate"] },
    // A shared Editor also edits the stages.
    { name: "Editor", level: 2, menu: ["Edit stages", "View mandate"] },
    // A shared Manager changes the mandate too, and shares the project.
    { name: "Manager", level: 3, menu: ["Edit stages", "Edit mandate", "Share"] },
  ])("keeps a shared $name's header from creating a personal project", async ({ level, menu }) => {
    mocks.factoryFeature = true;
    mocks.realFactoryProject = true;
    mocks.projects = [];
    const toggle = vi.fn();
    mocks.actions.mute = { muted: false, disabled: false, toggle };
    const state = serveProject({ leadSession: "session-lead", level });
    const client = renderTitle({ sharedLevel: level, factoryAvailable: true, showActions: true });
    if (level === 1) {
      expect(screen.queryByRole("button", { name: "New session" })).toBeNull();
      expect(screen.queryByRole("button", { name: "Chat with Coordinator" })).toBeNull();
      expect(screen.queryByRole("button", { name: "New ticket" })).toBeNull();
    }
    expect(screen.queryByRole("button", { name: "Project settings" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Payments" })).toBeNull();
    fireEvent.click(screen.getByRole("heading", { name: "Payments" }));
    fireEvent.keyDown(screen.getByRole("heading", { name: "Payments" }), { key: "Enter" });
    expect(screen.queryByRole("textbox", { name: "Project name" })).toBeNull();
    expect(screen.getByRole("button", { name: "Change project icon" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Remove project icon" })).toBeDisabled();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Project icon" }));
      fireEvent.click(screen.getByRole("button", { name: "Remove project icon" }));
    });
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(state.writes).toEqual([]);
    expect(client.getQueryData(["projects"])).toEqual([]);
    expect(screen.getByTestId("resolved-project")).toHaveTextContent("shared-project");
    expect(
      Object.values(usePaletteCommandsStore.getState().groups).flatMap((group) => group.commands),
    ).toEqual([]);
    fireEvent.pointerDown(screen.getByRole("button", { name: "Project actions for Payments" }), {
      button: 0,
    });
    expect(screen.getAllByRole("menuitem").map((item) => item.textContent)).toEqual(menu);
  });

  it.each([true, false])(
    "uses a creator-not-owner's capability for the header review stage (%s)",
    async (creatorControls) => {
      mocks.factoryFeature = true;
      mocks.realFactoryProject = true;
      mocks.projects = [];
      serveProject({ level: 3, creatorControls, betaAvailable: true, boardTickets: true });
      renderTitle({
        factoryAvailable: true,
        initialEntry: "/projects/Payments?projectId=project-1",
      });
      const menu = await screen.findByRole("button", { name: "Project actions for Payments" });
      expect(screen.queryByRole("button", { name: "Project settings" })).toBeNull();
      fireEvent.pointerDown(menu, { button: 0 });
      for (const name of ["Rename project", "Delete project", "Mute project", "Home space"])
        expect(screen.queryByRole("menuitem", { name })).toBeNull();
      expect(mocks.menuArgs[1]).toBeNull();
      fireEvent.click(await screen.findByRole("menuitem", { name: "Edit stages" }));
      const dialog = await screen.findByRole("dialog", { name: "Edit stages" });
      await within(dialog).findByRole("textbox", { name: "Stage name 1" });
      expect(within(dialog).queryByRole("combobox", { name: "Review stage" }) !== null).toBe(
        creatorControls,
      );
    },
  );

  it("opens the project's Share from a session's Project Share link while beta storage is closed", async () => {
    mocks.factoryFeature = true;
    mocks.realFactoryProject = true;
    // The board's own dialogs wait for beta storage; the header's Share doesn't.
    serveProject({ leadSession: "session-lead", betaAvailable: false });
    renderTitle({
      factoryAvailable: true,
      showActions: true,
      showBoard: true,
      initialEntry: "/projects/Payments?projectId=project-1&share=open",
    });

    expect(await screen.findByRole("dialog", { name: "Share Payments" })).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(
        /^\/projects\/Payments\?projectId=project-1$/,
      ),
    );
  });

  it.each(["pending", "error"])("keeps owner actions hidden while membership is %s", (state) => {
    mocks.factoryFeature = true;
    mocks.owner = false;
    mocks.pending = state === "pending";
    mocks.error = state === "error" ? new Error("Project listing unavailable") : null;
    renderTitle();
    expect(screen.queryByRole("button", { name: "Project settings" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Project actions for Payments" })).toBeNull();
    expect(screen.getByRole("button", { name: "Change project icon" })).toBeDisabled();
    if (state === "pending") {
      expect(screen.getByRole("status", { name: "Checking project access" })).toBeInTheDocument();
    } else {
      fireEvent.click(screen.getByRole("button", { name: "Retry project access" }));
      expect(mocks.retry).toHaveBeenCalledOnce();
    }
  });

  it.each(["pending", "error"])(
    "preserves known-owner controls while Factory lookup is %s",
    (state) => {
      mocks.factoryFeature = true;
      mocks.pending = state === "pending";
      mocks.error = state === "error" ? new Error("Refresh unavailable") : null;
      renderTitle();
      expect(screen.getByRole("button", { name: "Project settings" })).toBeInTheDocument();
      expect(
        screen.getByRole("button", { name: "Project actions for Payments" }),
      ).toBeInTheDocument();
      expect(screen.queryByRole("status", { name: "Checking project access" })).toBeNull();
      expect(screen.queryByRole("button", { name: "Retry project access" })).toBeNull();
      expect(screen.getByRole("button", { name: "Change project icon" })).toBeEnabled();
    },
  );

  it("keeps icon editing and Mute available for a caller-owned project", () => {
    mocks.factoryFeature = true;
    mocks.realFactoryProject = true;
    mocks.projects = [{ id: "project-1", name: "Payments" }];
    const toggle = vi.fn();
    mocks.actions.mute = { muted: false, disabled: false, toggle };
    renderTitle({ factoryAvailable: true });
    expect(screen.getByRole("button", { name: "Project settings" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Change project icon" })).toBeEnabled();
    fireEvent.pointerDown(screen.getByRole("button", { name: "Project actions for Payments" }), {
      button: 0,
    });
    expect(screen.getAllByRole("menuitem").map((item) => item.textContent)).toEqual([
      "Rename project",
      "Mute project",
      "Delete project",
    ]);
    fireEvent.click(screen.getByRole("menuitem", { name: "Mute project" }));
    expect(toggle).toHaveBeenCalledOnce();
  });

  it("keeps the icon read-only until server capabilities settle", () => {
    mocks.owner = false;
    renderTitle({ loading: true });
    expect(screen.getByRole("button", { name: "Change project icon" })).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Project settings" })).toBeNull();
  });

  it("follows a rename to the new project home and leaves after a delete", () => {
    renderTitle();
    const [, , , onRenamed, onDeleted] = mocks.menuArgs as [
      unknown,
      unknown,
      unknown,
      (oldName: string, newName: string) => void,
      () => void,
    ];

    act(() => onRenamed("Payments", "Billing & Payments"));
    expect(screen.getByTestId("location")).toHaveTextContent("/projects/Billing%20%26%20Payments");

    act(() => onDeleted());
    expect(screen.getByTestId("location")).toHaveTextContent(/^\/$/);
  });

  it("hides the title and moves the project actions beside New session on phones", () => {
    mocks.isMobile = true;
    render(
      <QueryClientProvider client={new QueryClient()}>
        <CapabilitiesProvider info={FALLBACK_SERVER_INFO}>
          <MemoryRouter initialEntries={["/projects/Payments"]}>
            <TooltipProvider>
              <header>
                <ProjectHomeTitle projectName="Payments" />
              </header>
              <nav aria-label="Header actions">
                <ProjectHomeHeaderActions projectName="Payments" />
              </nav>
            </TooltipProvider>
          </MemoryRouter>
        </CapabilitiesProvider>
      </QueryClientProvider>,
    );
    expect(screen.getByRole("heading", { name: "Payments" })).toHaveClass("sr-only");
    expect(screen.getByRole("banner").querySelectorAll("button")).toHaveLength(0);
    const actions = screen.getByRole("navigation", { name: "Header actions" });
    expect(
      [...actions.querySelectorAll("button")].map((button) => button.getAttribute("aria-label")),
    ).toEqual(["New session", "Project settings", "Project actions for Payments"]);
  });
});

describe("ProjectBoardSearch", () => {
  it("keeps Factory search text through phone dismissal, reopening and desktop resize", async () => {
    mocks.isMobile = true;
    const search = (projectId: string) => (
      <ProjectBoardSearch label="Search tickets" factory mobileProjectId={projectId} />
    );
    const view = render(search("first-project"));
    const trigger = screen.getByRole("button", { name: "Search tickets" });
    fireEvent.click(trigger);
    const input = await screen.findByRole("searchbox", { name: "Search tickets" });
    fireEvent.change(input, { target: { value: "return path" } });
    fireEvent.keyDown(input, { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("searchbox")).toBeNull());
    expect(trigger).toHaveFocus();
    fireEvent.click(trigger);
    expect(await screen.findByRole("searchbox")).toHaveValue("return path");
    mocks.isMobile = false;
    view.rerender(search("first-project"));
    expect(screen.getByRole("searchbox")).toHaveValue("return path");
    mocks.isMobile = true;
    view.rerender(search("first-project"));
    fireEvent.click(screen.getByRole("button", { name: "Search tickets" }));
    await screen.findByRole("searchbox");
    view.rerender(search("another-project"));
    expect(screen.queryByRole("searchbox")).toBeNull();
    expect(screen.getByRole("button", { name: "Search tickets" })).toHaveAttribute(
      "aria-expanded",
      "false",
    );
  });

  it("shares its text with the board, clears it, and is left off phones", () => {
    const { unmount } = render(<ProjectBoardSearch />);
    fireEvent.change(screen.getByRole("searchbox", { name: "Filter sessions" }), {
      target: { value: "login" },
    });
    expect(useProjectBoardSearchStore.getState().query).toBe("login");
    fireEvent.click(screen.getByRole("button", { name: "Clear filter" }));
    expect(useProjectBoardSearchStore.getState().query).toBe("");
    expect(screen.queryByRole("button", { name: "Clear filter" })).toBeNull();
    unmount();

    mocks.isMobile = true;
    render(<ProjectBoardSearch />);
    expect(screen.queryByRole("searchbox")).toBeNull();
  });
});

describe("ProjectNewSessionButton", () => {
  it("shows and hides the floating composer", () => {
    renderButton();
    const button = screen.getByRole("button", { name: "New session" });
    expect(button).toHaveAttribute("aria-expanded", "false");

    fireEvent.click(button);
    expect(useProjectComposerStore.getState().open).toBe(true);
    expect(button).toHaveAttribute("aria-expanded", "true");

    fireEvent.click(button);
    expect(useProjectComposerStore.getState().open).toBe(false);
  });

  it("sends phones to the full-screen project composer", () => {
    mocks.isMobile = true;
    render(
      <MemoryRouter initialEntries={["/projects/Payments"]}>
        <ProjectNewSessionButton projectName="Payments" canCreateSession />
        <LocationProbe />
      </MemoryRouter>,
    );
    fireEvent.click(screen.getByRole("button", { name: "New session" }));
    expect(screen.getByTestId("location")).toHaveTextContent(/^\/\?project=Payments$/);
  });
});

it("keeps search focus and text when server capabilities finish loading", async () => {
  mocks.realFactoryProject = true;
  const client = new QueryClient();
  function Header({ loading }: { loading: boolean }) {
    return (
      <QueryClientProvider client={client}>
        <CapabilitiesProvider info={loading ? "loading" : FALLBACK_SERVER_INFO}>
          <MemoryRouter>
            <TooltipProvider>
              <ProjectHomeTitle projectName="Payments" />
              <ProjectHomeHeaderActions projectName="Payments" />
            </TooltipProvider>
          </MemoryRouter>
        </CapabilitiesProvider>
      </QueryClientProvider>
    );
  }
  const view = render(<Header loading />);
  expect(screen.getByRole("status", { name: "Checking project access" })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Project settings" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Project actions for Payments" })).toBeNull();
  const search = screen.getByRole("searchbox", { name: "Search project" });
  search.focus();
  fireEvent.change(search, { target: { value: "draft filter" } });
  view.rerender(<Header loading={false} />);
  expect(screen.getByRole("button", { name: "Project settings" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Project actions for Payments" })).toBeInTheDocument();
  expect(screen.queryByRole("status", { name: "Checking project access" })).toBeNull();
  expect(screen.getByRole("searchbox", { name: "Filter sessions" })).toBe(search);
  expect(search).toHaveFocus();
  expect(search).toHaveValue("draft filter");
});

describe("the project's ⌘K commands", () => {
  function renderTitle(flag: boolean, shared = false) {
    const client = new QueryClient();
    if (shared) {
      mocks.realFactoryProject = true;
      mocks.factoryFeature = true;
      mocks.projects = [];
      client.setQueryData(["factory-shared-project", "Payments"], "shared-project");
      client.setQueryData(factoryKeys.settings("shared-project"), {
        permission_level: 1,
        stages: { stages: [] },
      });
    }
    const info = {
      ...FALLBACK_SERVER_INFO,
      factory_available: shared,
      features: { quick_pick_palette: flag },
    };
    render(
      <QueryClientProvider client={client}>
        <CapabilitiesProvider info={info}>
          <MemoryRouter initialEntries={["/projects/Payments"]}>
            <TooltipProvider>
              {mocks.isMobile ? (
                <ProjectHomeHeaderActions projectName="Payments" />
              ) : (
                <ProjectHomeTitle projectName="Payments" />
              )}
            </TooltipProvider>
            <LocationProbe />
          </MemoryRouter>
        </CapabilitiesProvider>
      </QueryClientProvider>,
    );
  }
  const commands = () =>
    Object.values(usePaletteCommandsStore.getState().groups).flatMap((group) => group.commands);
  const run = (label: string) =>
    act(() =>
      commands()
        .find((command) => command.label === label)!
        .run(),
    );

  afterEach(() => usePaletteCommandsStore.setState({ groups: {} }));

  it.each(["shared", "pending", "error"])("omits project commands when access is %s", (state) => {
    mocks.factoryFeature = true;
    mocks.owner = false;
    mocks.canCreateSession = false;
    mocks.pending = state === "pending";
    mocks.error = state === "error" ? new Error("Project listing unavailable") : null;
    renderTitle(true);
    expect(commands()).toEqual([]);
    expect(useProjectComposerStore.getState().open).toBe(false);
  });

  it("offers only New session for a confirmed new personal project name", () => {
    mocks.factoryFeature = true;
    mocks.owner = false;
    renderTitle(true);
    expect(commands().map((command) => command.label)).toEqual(["New session in this project"]);
    run("New session in this project");
    expect(useProjectComposerStore.getState().open).toBe(true);
  });

  it("runs the header's own handlers, each once the palette has closed", () => {
    renderTitle(true);
    expect(commands().map((command) => command.label)).toEqual([
      "New session in this project",
      "Project settings",
      "Rename project",
      "Delete project",
    ]);
    expect(commands().every((command) => command.movesFocus)).toBe(true);
    run("Project settings");
    run("Rename project");
    run("Delete project");
    expect(mocks.actions.openSettings).toHaveBeenCalledTimes(1);
    expect(mocks.actions.openRename).toHaveBeenCalledTimes(1);
    expect(mocks.actions.openDelete).toHaveBeenCalledTimes(1);
    run("New session in this project");
    expect(useProjectComposerStore.getState().open).toBe(true);
  });

  it("starts a phone's session in the full-screen composer, as its button does", () => {
    mocks.isMobile = true;
    renderTitle(true);
    run("New session in this project");
    expect(screen.getByTestId("location")).toHaveTextContent("/?project=Payments");
    expect(useProjectComposerStore.getState().open).toBe(false);
  });

  it("omits session creation from a shared project's mobile palette", () => {
    mocks.isMobile = true;
    renderTitle(true, true);
    expect(commands()).toEqual([]);
    expect(screen.queryByRole("button", { name: "New session" })).toBeNull();
    expect(screen.getByTestId("location")).toHaveTextContent("/projects/Payments");
    expect(useProjectComposerStore.getState().open).toBe(false);
  });

  it("offers nothing with the flag off", () => {
    renderTitle(false);
    expect(commands()).toEqual([]);
  });
});
