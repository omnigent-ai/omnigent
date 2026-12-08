import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { factoryKeys } from "@/lib/factoryApi";
import { createProject, updateProjectConfig } from "@/lib/projectsApi";
import { usePaletteCommandsStore } from "@/store/paletteCommands";
import type * as ConversationsModule from "@/hooks/useConversations";
import type * as ProjectsApiModule from "@/lib/projectsApi";
import type * as FactoryProjectModule from "./useFactoryProject";
import { useFactoryProject } from "./useFactoryProject";
import {
  ProjectBoardSearch,
  ProjectHomeHeaderActions,
  ProjectHomeTitle,
  ProjectNewSessionButton,
  useProjectBoardSearchStore,
  useProjectComposerStore,
} from "./ProjectHomeHeader";

const mocks = vi.hoisted(() => ({
  isMobile: false,
  projects: [{ id: "project-1", name: "Payments" }] as { id: string | null; name: string }[],
  factoryFeature: false,
  realFactoryProject: false,
  factoryProjectId: null as string | null,
  owner: true,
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

vi.mock("@/hooks/useIsMobileViewport", () => ({
  useIsMobileViewport: () => mocks.isMobile,
}));

vi.mock("@/hooks/useConversations", async (importOriginal) => {
  const actual = await importOriginal<typeof ConversationsModule>();
  return {
    ...actual,
    useProjects: () => ({ data: mocks.projects, isLoading: false, isSuccess: true }),
    useProjectConfig: () => ({ data: { icon: "💸" } }),
  };
});

vi.mock("@/lib/projectsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof ProjectsApiModule>()),
  createProject: vi.fn(),
  updateProjectConfig: vi.fn(),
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

function renderButton() {
  return render(
    <MemoryRouter>
      <ProjectNewSessionButton projectName="Payments" canCreateSession />
    </MemoryRouter>,
  );
}

beforeEach(() => {
  mocks.isMobile = false;
  mocks.projects = [{ id: "project-1", name: "Payments" }];
  mocks.factoryFeature = false;
  mocks.realFactoryProject = false;
  mocks.factoryProjectId = null;
  mocks.owner = true;
  mocks.canCreateSession = true;
  mocks.pending = false;
  mocks.error = null;
  mocks.actions.mute = undefined;
  useProjectComposerStore.setState({ open: false });
  useProjectBoardSearchStore.setState({ query: "" });
  vi.clearAllMocks();
});

afterEach(cleanup);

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
    fireEvent.pointerDown(screen.getByRole("button", { name: "Project actions for Payments" }), {
      button: 0,
    });
    expect(screen.getAllByRole("menuitem").map((item) => item.textContent)).toEqual(menu);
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

it("shows a session board's search only once the project resolves", () => {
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
  expect(screen.queryByRole("searchbox")).toBeNull();
  view.rerender(<Header loading={false} />);
  expect(screen.getByRole("button", { name: "Project settings" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Project actions for Payments" })).toBeInTheDocument();
  expect(screen.queryByRole("status", { name: "Checking project access" })).toBeNull();
  expect(screen.getByRole("searchbox", { name: "Filter sessions" })).toBeInTheDocument();
});

describe("ProjectHomeHeaderActions search", () => {
  function renderActions(entry = "/projects/Payments") {
    return render(
      <QueryClientProvider client={new QueryClient()}>
        <CapabilitiesProvider info={FALLBACK_SERVER_INFO}>
          <MemoryRouter initialEntries={[entry]}>
            <TooltipProvider>
              <ProjectHomeHeaderActions projectName="Payments" />
              <LocationProbe />
            </TooltipProvider>
          </MemoryRouter>
        </CapabilitiesProvider>
      </QueryClientProvider>,
    );
  }

  it("leaves a Factory project's desktop search to the board toolbar", () => {
    mocks.factoryProjectId = "project-1";
    const { container } = renderActions();
    expect(container.querySelector("[data-factory-project-header]")).not.toBeNull();
    expect(screen.queryByRole("searchbox")).toBeNull();
    expect(screen.queryByRole("button", { name: "Search tickets" })).toBeNull();
  });

  it("keeps a Factory project's search button on phones, with the field in its popover", async () => {
    mocks.isMobile = true;
    mocks.factoryProjectId = "project-1";
    renderActions();
    expect(screen.queryByRole("searchbox")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Search tickets" }));
    expect(await screen.findByRole("searchbox", { name: "Search tickets" })).toBeInTheDocument();
  });

  it("switches a phone's Summary to Board when a ticket search starts", async () => {
    mocks.isMobile = true;
    mocks.factoryProjectId = "project-1";
    renderActions("/projects/Payments?tab=summary&section=prs");
    fireEvent.click(screen.getByRole("button", { name: "Search tickets" }));
    fireEvent.change(await screen.findByRole("searchbox", { name: "Search tickets" }), {
      target: { value: "login" },
    });
    expect(screen.getByTestId("location")).toHaveTextContent(/^\/projects\/Payments\?section=prs$/);
  });

  it("keeps a session board's tab when its filter changes", () => {
    renderActions("/projects/Payments?tab=rules");
    fireEvent.change(screen.getByRole("searchbox", { name: "Filter sessions" }), {
      target: { value: "login" },
    });
    expect(screen.getByTestId("location")).toHaveTextContent(/^\/projects\/Payments\?tab=rules$/);
  });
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
