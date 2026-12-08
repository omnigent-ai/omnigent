import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation } from "react-router-dom";
import { useState, type ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import { Dialog, DialogContent, DialogDescription, DialogTitle } from "@/components/ui/dialog";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { factoryKeys } from "@/lib/factoryApi";
import { createProject, updateProjectConfig } from "@/lib/projectsApi";
import * as ticketsApi from "@/lib/projectTicketsApi";
import { usePaletteCommandsStore } from "@/store/paletteCommands";
import type * as ConversationsModule from "@/hooks/useConversations";
import type * as ProjectsApiModule from "@/lib/projectsApi";
import type * as FactoryProjectModule from "./useFactoryProject";
import { useFactoryProject } from "./useFactoryProject";
import { ProjectBoardActions, ProjectViewTools } from "./ProjectBoardActions";
import {
  ProjectBoardSearch,
  ProjectEditStagesButton,
  ProjectHomeHeaderActions,
  ProjectHomeTitle,
  ProjectNewSessionButton,
  useProjectBoardSearchStore,
  useProjectComposerStore,
} from "./ProjectHomeHeader";

const mocks = vi.hoisted(() => ({
  isMobile: false,
  isPhone: false,
  projects: [
    { id: "project-1", name: "Payments" },
    { id: "project-2", name: "Billing & Payments" },
  ] as { id: string | null; name: string }[],
  projectsLoading: false,
  projectsError: null as Error | null,
  factoryFeature: false,
  realFactoryProject: false,
  owner: true,
  canCreateSession: true,
  pending: false,
  error: null as Error | null,
  retry: vi.fn(),
  menuArgs: [] as unknown[],
  mandateProposals: [] as { id: string; text: string; created_at: number }[],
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
            projectId: null,
            canEdit: false,
            canCreateSession: mocks.canCreateSession,
            pending: mocks.pending,
            error: mocks.error,
            retry: mocks.retry,
          },
  };
});

vi.mock("@/hooks/useIsMobileViewport", () => ({
  useIsMobileViewport: () => mocks.isMobile,
}));

vi.mock("@/hooks/useIsPhoneViewport", () => ({
  useIsPhoneViewport: () => mocks.isPhone,
}));

vi.mock("@/hooks/useConversations", async (importOriginal) => {
  const actual = await importOriginal<typeof ConversationsModule>();
  return {
    ...actual,
    useProjects: () => ({
      data: mocks.projects,
      isLoading: mocks.projectsLoading,
      isSuccess: mocks.projectsError === null,
      error: mocks.projectsError,
      isError: mocks.projectsError !== null,
    }),
    useProjectConfig: () => ({ data: { icon: "💸" } }),
  };
});

vi.mock("@/lib/projectsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof ProjectsApiModule>()),
  createProject: vi.fn(),
  updateProjectConfig: vi.fn(),
}));

vi.mock("@/lib/projectTicketsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof ticketsApi>()),
  getTicketSummary: vi.fn(),
}));

vi.mock("./ProjectCost", () => ({ ProjectCostBadge: () => null }));

vi.mock("./ProjectMandateDialog", () => ({
  useProjectMandate: () => ({ data: { mandate_proposals: mocks.mandateProposals } }),
  canEditMandate: () => true,
  canEditStages: () => true,
  useProjectRulesEditing: () => ({ factoryProjectId: null, mandate: true, stages: true }),
  ProjectMandateDialog: ({ projectName }: { projectName: string }) => (
    <Dialog open>
      <DialogContent aria-describedby={undefined}>
        <DialogTitle>{`${projectName} mandate`}</DialogTitle>
      </DialogContent>
    </Dialog>
  ),
}));

vi.mock("./ProjectTicketSources", () => ({
  ProjectTicketSources: ({
    projectId,
    projectName,
    iconOnly,
  }: {
    projectId: string | null;
    projectName: string;
    iconOnly?: boolean;
  }) => (
    <section aria-label="Project sources">
      <button
        type="button"
        aria-label={iconOnly ? "Connections" : "Connect source"}
        data-project-id={projectId}
        data-project-name={projectName}
      >
        {iconOnly ? "Connections" : "Connect source"}
      </button>
    </section>
  ),
}));

vi.mock("./ProjectTicketStagesDialog", () => ({
  ProjectTicketStagesDialog: ({
    projectName,
    onClose,
    onCloseAutoFocus,
  }: {
    projectName: string;
    onClose: () => void;
    onCloseAutoFocus?: (event: Event) => void;
  }) => (
    <Dialog open>
      <DialogContent onCloseAutoFocus={onCloseAutoFocus}>
        <DialogTitle>Edit {projectName} stages</DialogTitle>
        <DialogDescription>Configure ticket stages.</DialogDescription>
        <button type="button" onClick={onClose}>
          Close editor
        </button>
      </DialogContent>
    </Dialog>
  ),
}));

vi.mock("@/shell/Sidebar", () => ({
  useProjectFolderMenu: (...args: unknown[]) => {
    mocks.menuArgs = args;
    return { actions: mocks.actions, dialogs: null };
  },
}));

function LocationProbe() {
  const location = useLocation();
  return <output data-testid="location">{location.pathname + location.search}</output>;
}

const clients: QueryClient[] = [];

function renderButton() {
  return render(
    <MemoryRouter>
      <TooltipProvider>
        <ProjectNewSessionButton projectName="Payments" canCreateSession />
      </TooltipProvider>
    </MemoryRouter>,
  );
}

function renderNavigation(
  view: "chat" | "board" = "board",
  stages = true,
  summary = false,
  viewToolbar = true,
  search = `?view=${view}`,
  extra: ReactNode = null,
) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  clients.push(client);
  const rendered = render(
    <QueryClientProvider client={client}>
      <CapabilitiesProvider
        info={{
          ...FALLBACK_SERVER_INFO,
          project_tickets: true,
          project_ticket_stages: stages,
          project_ticket_summary: summary,
        }}
      >
        <MemoryRouter initialEntries={[`/projects/Billing%20%26%20Payments${search}`]}>
          <TooltipProvider>
            <header>
              <ProjectHomeTitle projectName="Billing & Payments" />
              <ProjectHomeHeaderActions projectName="Billing & Payments" />
            </header>
            {viewToolbar && (
              <>
                <ProjectViewTools projectName="Billing & Payments" />
                <ProjectEditStagesButton projectName="Billing & Payments" />
              </>
            )}
            {extra}
          </TooltipProvider>
          <LocationProbe />
        </MemoryRouter>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
  return { ...rendered, client };
}

beforeEach(() => {
  mocks.isMobile = false;
  mocks.isPhone = false;
  mocks.projects = [
    { id: "project-1", name: "Payments" },
    { id: "project-2", name: "Billing & Payments" },
  ];
  mocks.projectsLoading = false;
  mocks.projectsError = null;
  mocks.factoryFeature = false;
  mocks.realFactoryProject = false;
  mocks.owner = true;
  mocks.canCreateSession = true;
  mocks.pending = false;
  mocks.error = null;
  mocks.mandateProposals = [];
  mocks.actions.mute = undefined;
  useProjectComposerStore.setState({ open: false });
  useProjectBoardSearchStore.setState({ query: "", queries: {} });
  vi.clearAllMocks();
  vi.mocked(ticketsApi.getTicketSummary).mockResolvedValue({
    needs_response_count: 3,
    is_complete: true,
  });
});

afterEach(() => {
  cleanup();
  clients.splice(0).forEach((client) => client.clear());
});

describe("ProjectHomeTitle", () => {
  function ProjectIdentity() {
    const { projectId } = useFactoryProject("Payments");
    return <output data-testid="resolved-project">{projectId}</output>;
  }

  function renderTitle({
    sharedLevel,
    factoryAvailable = false,
    loading = false,
  }: { sharedLevel?: number; factoryAvailable?: boolean; loading?: boolean } = {}) {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    client.setQueryData(["projects"], mocks.projects);
    if (sharedLevel !== undefined) {
      client.setQueryData(["factory-shared-project", "Payments"], "shared-project");
      client.setQueryData(factoryKeys.settings("shared-project"), {
        permission_level: sharedLevel,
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
          <MemoryRouter initialEntries={["/projects/Payments"]}>
            <TooltipProvider>
              <ProjectHomeTitle projectName="Payments" />
            </TooltipProvider>
            <LocationProbe />
            <ProjectIdentity />
          </MemoryRouter>
        </CapabilitiesProvider>
      </QueryClientProvider>,
    );
    return client;
  }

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
    { name: "Viewer", level: 1, menu: [] },
    // A shared Editor still edits the stages, from a menu without the owner's actions.
    { name: "Editor", level: 2, menu: ["Edit stages"] },
  ])("keeps a shared $name's header from creating a personal project", async ({ level, menu }) => {
    mocks.factoryFeature = true;
    mocks.realFactoryProject = true;
    mocks.projects = [];
    const toggle = vi.fn();
    mocks.actions.mute = { muted: false, disabled: false, toggle };
    const client = renderTitle({ sharedLevel: level, factoryAvailable: true });
    expect(screen.queryByRole("button", { name: "Project settings" })).toBeNull();
    expect(screen.getByRole("button", { name: "Change project icon" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Remove project icon" })).toBeDisabled();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Project icon" }));
      fireEvent.click(screen.getByRole("button", { name: "Remove project icon" }));
    });
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(createProject).not.toHaveBeenCalled();
    expect(updateProjectConfig).not.toHaveBeenCalled();
    expect(client.getQueryData(["projects"])).toEqual([]);
    expect(screen.getByTestId("resolved-project")).toHaveTextContent("shared-project");
    expect(
      Object.values(usePaletteCommandsStore.getState().groups).flatMap((group) => group.commands),
    ).toEqual([]);
    const actions = screen.queryAllByRole("button", { name: "Project actions for Payments" });
    expect(actions).toHaveLength(menu.length > 0 ? 1 : 0);
    for (const button of actions) fireEvent.pointerDown(button, { button: 0 });
    expect(screen.queryAllByRole("menuitem").map((item) => item.textContent)).toEqual(menu);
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

  it("keeps icon editing and Mute available for a caller-owned legacy folder", () => {
    mocks.factoryFeature = true;
    mocks.realFactoryProject = true;
    mocks.projects = [{ id: null, name: "Payments" }];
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
    // Factory links a renamed project by its name; a ticket board links it by ID.
    mocks.factoryFeature = true;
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
    // Factory keeps the settings button in the phone header; a ticket board moves it into the menu.
    mocks.factoryFeature = true;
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
      client.setQueryData(factoryKeys.settings("shared-project"), { permission_level: 1 });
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
      "Project settings…",
      "Rename project…",
      "Delete project…",
    ]);
    expect(commands().every((command) => command.movesFocus)).toBe(true);
    run("Project settings…");
    run("Rename project…");
    run("Delete project…");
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

describe("ProjectHomeTitle on the ticket board", () => {
  function renderTitle(stagesEnabled = false, ticketsEnabled = true, projectName = "Payments") {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    clients.push(client);
    render(
      <QueryClientProvider client={client}>
        <CapabilitiesProvider
          info={{
            ...FALLBACK_SERVER_INFO,
            project_ticket_stages: stagesEnabled,
            project_tickets: ticketsEnabled,
          }}
        >
          <MemoryRouter initialEntries={[`/projects/${encodeURIComponent(projectName)}`]}>
            <TooltipProvider>
              <ProjectHomeTitle projectName={projectName} />
              <ProjectHomeHeaderActions projectName={projectName} />
            </TooltipProvider>
            <LocationProbe />
          </MemoryRouter>
        </CapabilitiesProvider>
      </QueryClientProvider>,
    );
  }

  it("opens the project tools from the phone menu, which has no tools rail", () => {
    mocks.isMobile = true;
    renderTitle();
    fireEvent.pointerDown(screen.getByRole("button", { name: "Project actions for Payments" }), {
      button: 0,
    });
    expect(
      ["Files", "Automations", "Agent team"].map(
        (name) => screen.getByRole("menuitem", { name }).textContent,
      ),
    ).toEqual(["Files", "Automations", "Agent team"]);
    fireEvent.click(screen.getByRole("menuitem", { name: "Agent team" }));
    expect(screen.getByTestId("location")).toHaveTextContent(/^\/projects\/Payments\?panel=team$/);
  });

  it("places board actions in the project header without a chat view", () => {
    renderNavigation("board", true, true);
    const header = screen.getByRole("banner");
    expect(screen.queryByRole("tablist")).toBeNull();
    expect(screen.queryByLabelText(/needs? a response/)).toBeNull();
    expect(ticketsApi.getTicketSummary).not.toHaveBeenCalled();
    const actions = within(header).getByRole("group", { name: "Project actions" });
    expect(within(actions).queryByRole("link", { name: "Lead" })).toBeNull();
    expect(screen.queryByTestId("project-identity-roster")).toBeNull();
    // The connection picker sits immediately after New Session.
    expect(within(actions).getByRole("button", { name: "Connections" })).toHaveAttribute(
      "data-project-id",
      "project-2",
    );
    const create = within(actions).getByRole("group", { name: "Create" });
    expect(
      [...create.querySelectorAll("button,a")].map(
        (item) => item.getAttribute("aria-label") || item.textContent?.trim(),
      ),
    ).toEqual(["New Session", "Connections", "New ticket"]);
    expect(within(actions).getByRole("link", { name: "New Session" })).toBeVisible();
    expect(screen.queryByRole("button", { name: "More ways to start" })).toBeNull();
    expect(within(actions).getByRole("link", { name: "New ticket" })).toBeVisible();
  });

  it("keeps source connections in the header when there is no view toolbar", () => {
    renderNavigation("board", true, false, false);
    const actions = within(screen.getByRole("banner")).getByRole("group", {
      name: "Project actions",
    });
    expect(within(actions).getByRole("button", { name: "Connections" })).toBeVisible();
  });

  it("keeps all project actions accessible in the phone header", () => {
    mocks.isMobile = true;
    renderNavigation();
    const header = screen.getByRole("banner");
    expect(screen.queryByRole("tablist")).toBeNull();
    // The team is reached through the project sidebar.
    expect(within(header).queryByRole("link", { name: "Lead" })).toBeNull();
    expect(within(header).queryByRole("button", { name: "Team" })).toBeNull();
    expect(within(header).getByRole("button", { name: "New session" })).toBeVisible();
    expect(within(header).getByRole("link", { name: "New ticket" })).toBeVisible();
    expect(
      within(header).getByRole("button", { name: "Project actions for Billing & Payments" }),
    ).toBeVisible();
  });

  it("names the project on phones and moves the actions into a labelled row", () => {
    mocks.isMobile = true;
    mocks.isPhone = true;
    renderNavigation(
      "board",
      true,
      false,
      false,
      "?view=board",
      <ProjectBoardActions
        projectName="Billing & Payments"
        newSessionPath="/?project=Billing%20%26%20Payments"
        phoneRow
      />,
    );
    const header = screen.getByRole("banner");
    expect(within(header).getByRole("heading", { name: "Billing & Payments" })).not.toHaveClass(
      "sr-only",
    );
    // The header keeps only the project menu.
    expect(
      [...header.querySelectorAll("button")].map((button) => button.getAttribute("aria-label")),
    ).toEqual(["Project actions for Billing & Payments"]);
    const row = screen.getByRole("group", { name: "Project actions" });
    expect(within(row).queryByRole("button", { name: "Team" })).toBeNull();
    expect(within(row).getByRole("link", { name: "New ticket" })).toHaveTextContent("New ticket");
    expect(within(row).getByRole("link", { name: "New Session" })).toBeVisible();
  });

  it("opens the project's Rules page and offers only rename and delete in the overflow menu", () => {
    renderTitle();
    fireEvent.click(screen.getByRole("button", { name: "Project rules and settings" }));
    expect(screen.getByTestId("location")).toHaveTextContent("/projects/project-1?tab=rules");
    expect(mocks.actions.openSettings).not.toHaveBeenCalled();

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

  it("keeps the settings dialog without the board or for a label-only folder", () => {
    renderTitle(false, false);
    fireEvent.click(screen.getByRole("button", { name: "Project settings" }));
    expect(mocks.actions.openSettings).toHaveBeenCalledOnce();
    expect(screen.getByTestId("location")).toHaveTextContent("/projects/Payments");
    expect(screen.getByTestId("location")).not.toHaveTextContent("tab=rules");
    cleanup();

    renderTitle(false, true, "Ledger");
    fireEvent.click(screen.getByRole("button", { name: "Project settings" }));
    expect(mocks.actions.openSettings).toHaveBeenCalledTimes(2);
    expect(screen.getByTestId("location")).not.toHaveTextContent("tab=rules");
  });

  it("keeps the project's ID link through a rename and leaves after a delete", () => {
    renderTitle();
    const [, , , onRenamed, onDeleted] = mocks.menuArgs as [
      unknown,
      unknown,
      unknown,
      (oldName: string, newName: string) => void,
      () => void,
    ];

    act(() => onRenamed("Payments", "Billing & Payments"));
    expect(screen.getByTestId("location")).toHaveTextContent("/projects/project-1");

    act(() => onDeleted());
    expect(screen.getByTestId("location")).toHaveTextContent(/^\/$/);
  });

  it("opens the project stage editor from the toolbar and hands it focus", async () => {
    const user = userEvent.setup();
    renderNavigation();
    await user.click(
      screen.getByRole("button", { name: "Project actions for Billing & Payments" }),
    );
    expect(screen.queryByRole("menuitem", { name: "Edit stages" })).toBeNull();
    await user.keyboard("{Escape}");
    const trigger = screen.getByRole("button", { name: "Edit stages" });
    // A narrow toolbar hides the word; the accessible name and tooltip keep it named.
    expect(within(trigger).getByText("Edit stages")).toHaveClass("sm:@max-[72rem]/topbar:hidden");
    await user.click(trigger);
    expect(
      screen.getByRole("dialog", { name: "Edit Billing & Payments stages" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Close editor" })).toHaveFocus();
    await user.click(screen.getByRole("button", { name: "Close editor" }));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(trigger).toHaveFocus();
  });

  function renderMandateHeader() {
    const client = new QueryClient();
    clients.push(client);
    render(
      <QueryClientProvider client={client}>
        <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, project_mandate: true }}>
          <MemoryRouter initialEntries={["/projects/Payments"]}>
            <TooltipProvider>
              <ProjectHomeTitle projectName="Payments" />
              <ProjectHomeHeaderActions projectName="Payments" />
            </TooltipProvider>
          </MemoryRouter>
        </CapabilitiesProvider>
      </QueryClientProvider>,
    );
  }

  it("offers the mandate editor in the project menu", async () => {
    const user = userEvent.setup();
    renderMandateHeader();
    expect(screen.queryByTestId("project-mandate-proposals-button")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Project actions for Payments" }));
    await user.click(screen.getByRole("menuitem", { name: "Edit mandate" }));
    expect(screen.getByRole("dialog", { name: "Payments mandate" })).toBeInTheDocument();
  });

  it("leaves proposed mandate changes to the Rules tab, not the header", () => {
    mocks.mandateProposals = [
      { id: "a", text: "Attach a video.", created_at: 1 },
      { id: "b", text: "Never push.", created_at: 2 },
    ];
    renderMandateHeader();
    expect(screen.queryByRole("button", { name: /proposed mandate/ })).toBeNull();
    expect(screen.getByRole("button", { name: "Project settings" })).toBeVisible();
    expect(screen.getByRole("button", { name: "Project actions for Payments" })).toBeVisible();
  });

  it("hides the title and keeps phone header actions to New session and one menu", () => {
    mocks.isMobile = true;
    const client = new QueryClient();
    clients.push(client);
    render(
      <QueryClientProvider client={client}>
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
    ).toEqual(["Project actions for Payments", "New session"]);
    // Settings moves into the menu so the phone header's buttons fit beside the sidebar button.
    fireEvent.pointerDown(screen.getByRole("button", { name: "Project actions for Payments" }), {
      button: 0,
    });
    fireEvent.click(screen.getByRole("menuitem", { name: "Project settings" }));
    expect(mocks.actions.openSettings).toHaveBeenCalledOnce();
  });
});

describe("ProjectBoardSearch on the ticket board", () => {
  it("keeps each project's text when its board comes back", () => {
    const first = render(<ProjectBoardSearch projectName="Shipping" />);
    fireEvent.change(screen.getByRole("searchbox", { name: "Filter sessions" }), {
      target: { value: "retry" },
    });
    first.unmount();
    // Another project starts empty, and the first one's text comes back with its board.
    const other = render(<ProjectBoardSearch projectName="Billing" />);
    expect(screen.getByRole("searchbox", { name: "Filter sessions" })).toHaveValue("");
    other.unmount();
    render(<ProjectBoardSearch projectName="Shipping" />);
    expect(screen.getByRole("searchbox", { name: "Filter sessions" })).toHaveValue("retry");
  });

  it("shares its text with the board, clears it, and is left off phones", () => {
    const { unmount } = render(<ProjectBoardSearch projectName="Shipping" />);
    fireEvent.change(screen.getByRole("searchbox", { name: "Filter sessions" }), {
      target: { value: "login" },
    });
    expect(useProjectBoardSearchStore.getState().queries.Shipping).toBe("login");
    fireEvent.click(screen.getByRole("button", { name: "Clear filter" }));
    expect(useProjectBoardSearchStore.getState().queries.Shipping).toBe("");
    expect(screen.queryByRole("button", { name: "Clear filter" })).toBeNull();
    unmount();

    mocks.isMobile = true;
    render(<ProjectBoardSearch projectName="Shipping" />);
    expect(screen.queryByRole("searchbox")).toBeNull();
  });
});

describe("ProjectNewSessionButton on the ticket board", () => {
  it("starts a session from its own button, in the full project composer", () => {
    renderNavigation();
    expect(screen.queryByRole("link", { name: "Lead" })).toBeNull();
    const newTicket = screen.getByRole("link", { name: "New ticket" });
    expect(newTicket).toHaveAttribute(
      "href",
      "/projects/Billing%20%26%20Payments?view=board&ticket=new",
    );
    expect(screen.queryByRole("searchbox")).toBeNull();
    expect(screen.queryByRole("combobox")).toBeNull();
    expect(screen.queryByRole("button", { name: "Connect source" })).toBeNull();
    const newSession = screen.getByRole("link", { name: "New Session" });
    expect(newSession.querySelector(".lucide-message-circle-plus")).not.toBeNull();
    // Connections sit between New Session and the primary New ticket.
    expect(newSession.nextElementSibling).toHaveAccessibleName("Project sources");
    expect(newSession.nextElementSibling?.nextElementSibling).toBe(newTicket);
    expect(newSession).toHaveAttribute("data-variant", "outline");
    fireEvent.click(newSession);
    expect(screen.getByTestId("location")).toHaveTextContent(
      /^\/\?project=Billing%20%26%20Payments$/,
    );
    expect(useProjectComposerStore.getState().open).toBe(false);
  });

  it.each(["loading", "failed"])("hides sources while project lookup is %s", (state) => {
    mocks.projectsLoading = state === "loading";
    mocks.projectsError = state === "failed" ? new Error("Projects unavailable") : null;
    renderNavigation();
    expect(screen.queryByRole("button", { name: "Connect source" })).toBeNull();
    expect(screen.getByRole("link", { name: "New ticket" })).toBeInTheDocument();
  });

  it("gates stage editing on the server capability", () => {
    renderNavigation("board", false);
    expect(screen.getByRole("link", { name: "New ticket" })).toBeInTheDocument();
    fireEvent.pointerDown(
      screen.getByRole("button", { name: "Project actions for Billing & Payments" }),
      { button: 0 },
    );
    expect(screen.queryByRole("menuitem", { name: "Edit stages" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Edit stages" })).toBeNull();
    expect(screen.getByRole("menuitem", { name: "Rename project" })).toBeVisible();
  });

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
        <TooltipProvider>
          <ProjectNewSessionButton projectName="Payments" />
        </TooltipProvider>
        <LocationProbe />
      </MemoryRouter>,
    );
    fireEvent.click(screen.getByRole("button", { name: "New session" }));
    expect(screen.getByTestId("location")).toHaveTextContent(/^\/\?project=Payments$/);
  });
});

describe("New ticket from anywhere on the project page", () => {
  it.each(["summary", "rules"])("opens the form on the Board from the %s tab", (tab) => {
    renderNavigation("board", true, false, true, `?tab=${tab}`);
    // An open ticket shows the Board; the tab stays so closing the form returns to it.
    expect(screen.getByRole("link", { name: "New ticket" })).toHaveAttribute(
      "href",
      `/projects/Billing%20%26%20Payments?tab=${tab}&ticket=new`,
    );
  });

  it("closes an open project file", () => {
    renderNavigation("board", true, false, true, "?artifact=file-1");
    expect(screen.getByRole("link", { name: "New ticket" })).toHaveAttribute(
      "href",
      "/projects/Billing%20%26%20Payments?ticket=new",
    );
  });

  function OpenDialog({ closes, closeDelayMs = 0 }: { closes: boolean; closeDelayMs?: number }) {
    const [open, setOpen] = useState(true);
    // A file preview closes through the URL, so it goes away a few frames later.
    const close = (next: boolean) =>
      closeDelayMs ? window.setTimeout(() => setOpen(next), closeDelayMs) : setOpen(next);
    return (
      <Dialog open={open} onOpenChange={(next) => closes && close(next)}>
        <DialogContent aria-describedby={undefined}>
          <DialogTitle>Project description</DialogTitle>
        </DialogContent>
      </Dialog>
    );
  }

  async function renderFrames(count: number): Promise<void> {
    if (count === 0) return;
    await act(async () => {
      await new Promise((resolve) => {
        setTimeout(resolve, 16);
      });
    });
    await renderFrames(count - 1);
  }

  async function pressOverlayOver(name: string, role: "link" | "button") {
    const target = screen.getByRole(role, { name, hidden: true });
    target.getBoundingClientRect = () => new DOMRect(100, 10, 120, 32);
    // Radix starts listening for outside presses a tick after opening.
    await act(async () => {
      await new Promise((resolve) => {
        setTimeout(resolve, 0);
      });
    });
    const overlay = document.querySelector('[data-slot="dialog-overlay"]')!;
    fireEvent.pointerDown(overlay, { button: 0, clientX: 150, clientY: 20 });
    fireEvent.pointerUp(overlay, { button: 0, clientX: 150, clientY: 20 });
    fireEvent.click(overlay, { button: 0, clientX: 150, clientY: 20 });
    // Past the hook's wait for a slow-closing dialog, in steps so each update renders.
    await renderFrames(22);
  }

  it("closes a dialog covering New ticket and opens the form in one click", async () => {
    renderNavigation("board", true, false, true, "?tab=summary", <OpenDialog closes />);
    await pressOverlayOver("New ticket", "link");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.getByTestId("location")).toHaveTextContent(
      /^\/projects\/Billing%20%26%20Payments\?tab=summary&ticket=new$/,
    );
  });

  it("waits for a dialog that closes a few frames later, like a file preview", async () => {
    renderNavigation(
      "board",
      true,
      false,
      true,
      "?tab=summary",
      <OpenDialog closes closeDelayMs={50} />,
    );
    await pressOverlayOver("New ticket", "link");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.getByTestId("location")).toHaveTextContent(
      /^\/projects\/Billing%20%26%20Payments\?tab=summary&ticket=new$/,
    );
  });

  it("starts a new session through a covering dialog", async () => {
    renderNavigation("board", true, false, true, undefined, <OpenDialog closes />);
    await pressOverlayOver("New Session", "link");
    expect(screen.getByTestId("location")).toHaveTextContent(
      /^\/\?project=Billing%20%26%20Payments$/,
    );
  });

  it("leaves a dialog that stays open, such as one with unsaved edits", async () => {
    renderNavigation("board", true, false, true, undefined, <OpenDialog closes={false} />);
    await pressOverlayOver("New ticket", "link");
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(screen.getByTestId("location")).toHaveTextContent(
      /^\/projects\/Billing%20%26%20Payments\?view=board$/,
    );
  });
});
