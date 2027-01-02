import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { factoryKeys } from "@/lib/factoryApi";
import type * as FactoryOptInModule from "@/projectHome/FactoryOptInField";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import { ProjectSettingsDialog } from "./ProjectSettingsDialog";
import type { Project, ProjectConfig } from "@/lib/projectsApi";
import { sandboxModelOptionsKey } from "@/hooks/useSandboxModelOptions";
import * as identity from "@/lib/identity";
import { MAX_SANDBOX_WORKSPACE_LENGTH } from "@/lib/sandboxRepositories";
import {
  clearProjectLaunchDefaults,
  readProjectLaunchDefaults,
  writeProjectLaunchDefaults,
} from "@/lib/projectLaunchPreferences";
import { TooltipProvider } from "@/components/ui/tooltip";

const { factoryEnabledMock, serverInfoMock } = vi.hoisted(() => ({
  factoryEnabledMock: {
    value: false as boolean | null,
    openLead: null as (() => boolean) | null,
    report: null as ((enabled: boolean) => void) | null,
    pending: null as ((pending: boolean) => void) | null,
    real: false,
  },
  serverInfoMock: {
    value: {
      managed_sandboxes_enabled: false,
      sandbox_provider: null,
      features: { factory: true },
      factory_project_permission_modes: true as boolean | undefined,
    } as Record<string, unknown>,
  },
}));

vi.mock("@/projectHome/FactoryOptInField", async (importOriginal) => {
  const original = await importOriginal<typeof FactoryOptInModule>();
  const { createElement, useEffect } = await import("react");
  return {
    ...original,
    FactoryOptInField: ({
      onEnabledChange,
      onOpenLead,
      onPendingChange,
      prepareEnable,
    }: {
      onPendingChange?: (pending: boolean) => void;
      prepareEnable?: () => Promise<ProjectConfig | undefined>;
      onEnabledChange?: (enabled: boolean) => void;
      onOpenLead: () => boolean;
    }) => {
      useEffect(() => {
        factoryEnabledMock.pending = onPendingChange ?? null;
        return () => {
          factoryEnabledMock.pending = null;
        };
      }, [onPendingChange]);
      useEffect(() => {
        factoryEnabledMock.openLead = onOpenLead;
        factoryEnabledMock.report = onEnabledChange ?? null;
        if (factoryEnabledMock.value !== null) onEnabledChange?.(factoryEnabledMock.value);
        return () => {
          if (factoryEnabledMock.report === onEnabledChange) factoryEnabledMock.report = null;
        };
      }, [onEnabledChange, onOpenLead]);
      return factoryEnabledMock.real
        ? createElement(original.FactoryOptInField, {
            onEnabledChange,
            onOpenLead,
            onPendingChange,
            prepareEnable,
            projectId: "p_1",
          })
        : createElement("div", { "data-testid": "factory-opt-in" });
    },
  };
});

// Hoisted so the vi.mock factory can reference it; per-test overrides let
// cases control the host-resolved model catalog (default: empty, so the
// Claude static-alias fallback is what populates the picker).
const { hostModelOptionsMock, hostList } = vi.hoisted(() => ({
  hostModelOptionsMock: vi.fn(),
  hostList: { value: [] as { host_id: string; name: string; owner: string; status: string }[] },
}));
vi.mock("@/hooks/useHosts", () => ({
  useHosts: () => ({
    data: hostList.value,
  }),
  useHostModelOptions: hostModelOptionsMock,
}));
// Hoisted so the vi.mock factory below can reference it; per-test overrides
// let cases control the agent catalog (the default is set in beforeEach).
const { availableAgentsMock } = vi.hoisted(() => ({ availableAgentsMock: vi.fn() }));
vi.mock("@/hooks/useAvailableAgents", () => ({
  useAvailableAgents: availableAgentsMock,
  // The reused agent picker prefetches details on open; no-op in the dialog test.
  prefetchAvailableAgentDetails: vi.fn(),
}));

function pickerAgent(overrides: Record<string, unknown> = {}) {
  return {
    id: "ag_1",
    name: "hello",
    display_name: "Hello",
    description: null,
    harness: "claude-sdk",
    skills: [],
    ...overrides,
  };
}
vi.mock("@/lib/CapabilitiesContext", () => ({
  useServerInfo: () => serverInfoMock.value,
}));
// The filesystem browser owns its own data-fetching; stub its explicit commit
// action so this suite can drive the shared dialog without filesystem plumbing.
vi.mock("./WorkspacePicker", () => ({
  isNavigablePath: (p: string) => p.startsWith("/"),
  WorkspacePicker: ({ onSelect }: { onSelect: (p: string) => void }) => (
    <div data-testid="mock-workspace-picker">
      <button type="button" onClick={() => onSelect("/picked/dir")}>
        pick dir
      </button>
    </div>
  ),
}));

// Response handlers run only when the corresponding request reaches fetch.
const projectGet = vi.fn<() => Promise<Project>>();
const projectPatch = vi.fn<(id: string, config: ProjectConfig) => Promise<Project>>();
const projectPost = vi.fn<(name: string) => Promise<Project>>();

function renderDialog(projectId = "p_1") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const onOpenChange = vi.fn();
  const view = render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <TooltipProvider>
          <ProjectSettingsDialog
            open
            onOpenChange={onOpenChange}
            projectId={projectId}
            projectName="Work"
          />
        </TooltipProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { ...view, onOpenChange, client };
}

function chooseHost(name: string) {
  fireEvent.pointerDown(screen.getByTestId("project-settings-host"), {
    button: 0,
    pointerType: "mouse",
  });
  fireEvent.click(screen.getByRole("option", { name }));
}

/** Turn the server's default_system_prompt feature on, which shows the field. */
function offerSystemPrompt() {
  const info = serverInfoMock.value as { features: Record<string, unknown> };
  info.features = { ...info.features, default_system_prompt: true };
}

beforeEach(() => {
  hostList.value = [
    { host_id: "h1", name: "Laptop", owner: "me", status: "online" },
    { host_id: "h2", name: "Desktop", owner: "me", status: "online" },
  ];
  vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL(String(input), "https://example.com").pathname;
    const method = init?.method ?? "GET";
    if (method === "GET" && path === "/v1/connections/github/repos") {
      return Response.json({
        connected: true,
        repos: [
          {
            full_name: "example-org/other-repo",
            clone_url: "https://github.com/example-org/other-repo",
            default_branch: "main",
            private: false,
            pushed_at: null,
          },
        ],
      });
    }
    if (method === "GET" && path === "/v1/projects/p_1") {
      try {
        return Response.json(await projectGet());
      } catch {
        return Response.json({ detail: "Couldn't load project" }, { status: 500 });
      }
    }
    if (method === "PATCH" && path.startsWith("/v1/projects/")) {
      const { config } = JSON.parse(String(init?.body));
      return Response.json(await projectPatch(path.split("/").at(-1)!, config));
    }
    if (method === "POST" && path === "/v1/projects") {
      const { name } = JSON.parse(String(init?.body));
      return Response.json(await projectPost(name));
    }
    throw new Error(`Unexpected request: ${method} ${path}`);
  });
  factoryEnabledMock.value = false;
  factoryEnabledMock.real = false;
  factoryEnabledMock.report = null;
  serverInfoMock.value = {
    managed_sandboxes_enabled: false,
    sandbox_provider: null,
    features: { factory: true },
    factory_project_permission_modes: true,
  };
  projectGet.mockReset();
  projectPatch.mockReset();
  projectPost.mockReset();
  availableAgentsMock.mockReset();
  availableAgentsMock.mockReturnValue({ data: [pickerAgent()] });
  hostModelOptionsMock.mockReset();
  hostModelOptionsMock.mockReturnValue({ data: [] });
  projectPatch.mockResolvedValue({ id: "p_1", name: "Work", config: {} });
});

afterEach(() => {
  cleanup();
  localStorage.clear();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("ProjectSettingsDialog", () => {
  it.each(["Factory setup", "config refetch"])(
    "disables all shared agent fields and Clear during %s",
    async (pending) => {
      factoryEnabledMock.value = true;
      availableAgentsMock.mockReturnValue({ data: [claudeAgent()] });
      const project = {
        id: "p_1",
        name: "Work",
        config: {
          agent_id: "ag_claude",
          harness: "claude-native",
          model: "opus",
          effort: "high",
          permission_mode: "plan",
        },
      };
      projectGet.mockResolvedValue(project);
      const { client } = renderDialog();
      const fields = [
        "new-chat-landing-agent-select",
        "project-settings-model",
        "project-settings-effort",
        "project-settings-permission-mode",
      ];
      await waitFor(() => fields.forEach((id) => expect(screen.getByTestId(id)).toBeEnabled()));
      let resolveRead!: (project: Project) => void;
      if (pending === "Factory setup") {
        act(() => factoryEnabledMock.pending?.(true));
      } else {
        projectGet.mockReturnValueOnce(
          new Promise((resolve) => {
            resolveRead = resolve;
          }),
        );
        act(() => {
          void client.invalidateQueries({ queryKey: ["project-config", "p_1"] });
        });
      }
      await waitFor(() => fields.forEach((id) => expect(screen.getByTestId(id)).toBeDisabled()));
      expect(screen.getByRole("button", { name: /^Clear$/ })).toBeDisabled();
      await act(async () => {
        if (pending === "Factory setup") factoryEnabledMock.pending?.(false);
        else resolveRead(project);
      });
      await waitFor(() => fields.forEach((id) => expect(screen.getByTestId(id)).toBeEnabled()));
      expect(screen.getByRole("button", { name: /^Clear$/ })).toBeEnabled();
    },
  );

  it("refreshes open agent defaults when the remembered launch is cleared", async () => {
    const config = { agent_id: "ag_claude", model: "sonnet" };
    availableAgentsMock.mockReturnValue({ data: [claudeAgent()] });
    projectGet.mockResolvedValue({ id: "p_1", name: "Work", config });
    writeProjectLaunchDefaults(
      "p_1",
      {
        agentId: "ag_claude",
        harnessOptions: { model: "opus", effort: "high" },
      },
      config,
    );
    renderDialog();
    await waitFor(() =>
      expect(screen.getByTestId("project-settings-model")).toHaveTextContent(/opus/i),
    );
    const reads = projectGet.mock.calls.length;
    act(() => clearProjectLaunchDefaults("p_1"));
    await waitFor(() =>
      expect(screen.getByTestId("project-settings-model")).toHaveTextContent(/sonnet/i),
    );
    expect(screen.getByTestId("project-settings-effort")).toHaveTextContent("No default");
    expect(projectGet).toHaveBeenCalledTimes(reads);
  });

  it("saves current agent defaults before enabling Factory without closing settings", async () => {
    factoryEnabledMock.real = true;
    factoryEnabledMock.value = null;
    const requests: string[] = [];
    let finishSave!: () => void;
    let finishOptIn!: () => void;
    const saveFinished = new Promise<void>((resolve) => {
      finishSave = resolve;
    });
    const enabled = new Promise<void>((resolve) => {
      finishOptIn = resolve;
    });
    const fallback = globalThis.fetch;
    let optedIn = false;
    vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input);
      const method = init?.method ?? "GET";
      if (method === "PATCH") {
        requests.push("PATCH");
        await saveFinished;
      }
      if (path === "/v1/sessions/projects") return Response.json([{ id: "p_1", name: "Work" }]);
      if (path === "/v1/harnesses") return Response.json({ data: [], factory_role_modes: {} });
      if (path === "/v1/projects/p_1/factory") {
        if (method === "PUT") {
          requests.push("PUT");
          await enabled;
          optedIn = true;
        }
        return Response.json({ enabled: optedIn });
      }
      if (path.endsWith("/identities/orchestrator/session")) {
        requests.push("POST");
        return Response.json({ session_id: "lead-session" });
      }
      return fallback(input, init);
    });
    availableAgentsMock.mockReturnValue({ data: [claudeAgent()] });
    const config = { host_id: "h1", workspace: "/repo", agent_id: "ag_claude" };
    projectGet.mockResolvedValue({ id: "p_1", name: "Work", config });
    writeProjectLaunchDefaults(
      "p_1",
      {
        agentId: "ag_claude",
        harnessOptions: { model: "opus", effort: "high" },
      },
      config,
    );
    projectPatch.mockImplementation(async (_id, saved) => {
      const project = { id: "p_1", name: "Work", config: saved };
      projectGet.mockResolvedValue(project);
      return project;
    });
    const { onOpenChange } = renderDialog();
    await waitFor(() => expect(screen.getByTestId("project-settings-save")).toBeEnabled());
    const toggle = await screen.findByRole("switch", { name: "Factory" });
    await waitFor(() => expect(toggle).toBeEnabled());
    fireEvent.click(toggle);
    await waitFor(() => expect(requests).toEqual(["PATCH"]));
    expect(toggle).toBeDisabled();
    expect(screen.getByTestId("project-settings-model")).toBeDisabled();
    await act(async () => finishSave());
    await waitFor(() => expect(requests).toEqual(["PATCH", "PUT"]));
    expect(requests).not.toContain("POST");
    await act(async () => finishOptIn());
    await waitFor(() => expect(requests).toEqual(["PATCH", "PUT", "POST"]));
    const prepared = { ...config, model: "opus", effort: "high" };
    expect(projectPatch).toHaveBeenCalledWith("p_1", prepared);
    expect(readProjectLaunchDefaults("p_1", prepared)).toBeNull();
    expect(onOpenChange).not.toHaveBeenCalled();
  });

  it("saves the selected provider before enabling Factory and starting the Lead", async () => {
    factoryEnabledMock.real = true;
    factoryEnabledMock.value = null;
    serverInfoMock.value = {
      ...serverInfoMock.value,
      managed_sandboxes_enabled: true,
      sandbox_provider: "daytona",
      sandbox_providers: ["daytona", "modal"],
    };
    const requests: string[] = [];
    const fallback = globalThis.fetch;
    let optedIn = false;
    vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input);
      const method = init?.method ?? "GET";
      if (method === "PATCH") requests.push("PATCH");
      if (path === "/v1/sessions/projects") return Response.json([{ id: "p_1", name: "Work" }]);
      if (path === "/v1/harnesses") return Response.json({ data: [], factory_role_modes: {} });
      if (path === "/v1/projects/p_1/factory") {
        if (method === "PUT") {
          requests.push("PUT");
          optedIn = true;
        }
        return Response.json({ enabled: optedIn });
      }
      if (path.endsWith("/identities/orchestrator/session")) {
        requests.push("POST");
        return Response.json({ session_id: "lead-session" });
      }
      return fallback(input, init);
    });
    projectGet.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { host_id: "h1", workspace: "/old", agent_id: "ag_1" },
    });
    projectPatch.mockImplementation(async (_id, config) => {
      const project = { id: "p_1", name: "Work", config };
      projectGet.mockResolvedValue(project);
      return project;
    });
    renderDialog();
    await waitFor(() => expect(screen.getByTestId("project-settings-save")).toBeEnabled());
    chooseHost("Modal Sandbox");
    const toggle = await screen.findByRole("switch", { name: "Factory" });
    await waitFor(() => expect(toggle).toBeEnabled());
    fireEvent.click(toggle);
    await waitFor(() => expect(requests).toEqual(["PATCH", "PUT", "POST"]));
    expect(projectPatch).toHaveBeenCalledWith("p_1", {
      host_id: "__sandbox__",
      sandbox_provider: "modal",
      agent_id: "ag_1",
    });
  });

  it("validates a cleared draft host when Factory enables against a saved host", async () => {
    projectGet.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { host_id: "h1", workspace: "/repo" },
    });
    renderDialog();
    await waitFor(() => expect(screen.getByTestId("project-settings-save")).toBeEnabled());
    chooseHost("None, choose for each session");
    expect(screen.getByTestId("project-settings-host")).toHaveTextContent(
      "None, choose for each session",
    );

    // Enabling validates the saved runtime, while the form still has unsaved placement edits.
    act(() => factoryEnabledMock.report?.(true));
    expect(screen.getByTestId("project-settings-host")).toHaveTextContent("Choose a host");
    fireEvent.click(screen.getByTestId("project-settings-save"));
    expect(screen.getByRole("alert")).toHaveTextContent("Choose a host for this Factory project.");
    expect(screen.getByTestId("project-settings-host")).toHaveAttribute(
      "aria-describedby",
      screen.getByRole("alert").id,
    );
    expect(projectPatch).not.toHaveBeenCalled();
    fireEvent.pointerDown(screen.getByTestId("project-settings-host"), {
      button: 0,
      pointerType: "mouse",
    });
    expect(screen.queryByRole("option", { name: "No default" })).not.toBeInTheDocument();
    expect(
      screen.queryByRole("option", { name: "None, choose for each session" }),
    ).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("option", { name: "Laptop" }));
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    fireEvent.click(screen.getByText("Browse…"));
    fireEvent.click(screen.getByText("pick dir"));
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() =>
      expect(projectPatch).toHaveBeenCalledWith("p_1", {
        host_id: "h1",
        workspace: "/picked/dir",
      }),
    );
  });

  it.each([
    { factory: true, label: "Factory" },
    { factory: false, label: "ordinary" },
  ])(
    "selects the host returned by SSH connect and clears the old $label directory",
    async ({ factory }) => {
      factoryEnabledMock.value = factory;
      projectGet.mockResolvedValue({
        id: "p_1",
        name: "Work",
        config: { host_id: "h1", workspace: "/old-host/repo" },
      });
      const desktopWindow = window as { omnigentDesktop?: unknown };
      const previousDesktop = desktopWindow.omnigentDesktop;
      desktopWindow.omnigentDesktop = {
        kind: "electron",
        connectSshHost: async () => ({
          ok: true,
          identity: { serverUrl: window.location.origin, hostId: "h2" },
        }),
      };
      try {
        renderDialog();
        await waitFor(() => expect(screen.getByText("/old-host/repo")).toBeInTheDocument());
        chooseHost("Connect new host");
        fireEvent.change(await screen.findByTestId("ssh-connect-destination"), {
          target: { value: "devbox" },
        });
        fireEvent.click(screen.getByTestId("ssh-connect-submit"));
        await waitFor(() => expect(screen.queryByTestId("connect-host-dialog")).toBeNull());
        expect(screen.getByTestId("project-settings-host")).toHaveTextContent("Desktop");
        expect(screen.queryByText("/old-host/repo")).not.toBeInTheDocument();
        expect(screen.getByTestId("project-settings-workspace")).toHaveTextContent("Browse…");
        expect(projectPatch).not.toHaveBeenCalled();
        if (factory) {
          fireEvent.click(screen.getByText("Browse…"));
          fireEvent.click(screen.getByText("pick dir"));
        }
        fireEvent.click(screen.getByTestId("project-settings-save"));
        await waitFor(() =>
          expect(projectPatch).toHaveBeenCalledWith("p_1", {
            host_id: "h2",
            ...(factory ? { workspace: "/picked/dir" } : {}),
          }),
        );
      } finally {
        if (previousDesktop === undefined) delete desktopWindow.omnigentDesktop;
        else desktopWindow.omnigentDesktop = previousDesktop;
      }
    },
  );

  it("opens connect instructions without changing the host when no hosts exist", async () => {
    factoryEnabledMock.value = true;
    hostList.value = [];
    projectGet.mockResolvedValue({ id: "p_1", name: "Work", config: {} });
    renderDialog();
    await waitFor(() => expect(screen.getByTestId("project-settings-save")).toBeEnabled());
    expect(screen.getByTestId("project-settings-host")).toHaveTextContent("Choose a host");

    chooseHost("Connect new host");
    expect(screen.getByRole("dialog", { name: "Connect a host" })).toBeInTheDocument();
    expect(screen.getByText(/omni host --server/)).toBeInTheDocument();
    expect(screen.getByTestId("project-settings-host")).toHaveTextContent("Choose a host");
    expect(screen.getByTestId("project-settings-workspace")).toBeInTheDocument();
    expect(projectPatch).not.toHaveBeenCalled();
    expect(projectPost).not.toHaveBeenCalled();
  });

  it("seeds fields from the project's stored config", async () => {
    // No stored host → the working directory can't be chosen yet, so it shows
    // the "pick a host first" placeholder rather than a path input / browser.
    projectGet.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { use_worktree: true },
    });
    renderDialog();
    // use_worktree:true was stored → toggle seeds ON once the fetch settles.
    await waitFor(() =>
      expect(screen.getByTestId("project-settings-worktree")).toHaveAttribute(
        "data-state",
        "checked",
      ),
    );
    // No stored host → the working directory can't be chosen yet, so it shows
    // the "pick a host first" placeholder rather than a path input / browser.
    expect(screen.getByTestId("project-settings-workspace")).toHaveTextContent(
      /pick a host first/i,
    );
  });

  it("saves only the fields that are set (unset slots omitted)", async () => {
    projectGet.mockResolvedValue({ id: "p_1", name: "Work", config: {} });
    renderDialog();
    // Wait for the config fetch to settle (Save enabled) so the seeding effect
    // has run before we interact — otherwise the seed would clobber our change.
    await waitFor(() =>
      expect((screen.getByTestId("project-settings-save") as HTMLButtonElement).disabled).toBe(
        false,
      ),
    );

    // Turn the worktree default ON — the only field touched.
    fireEvent.click(screen.getByTestId("project-settings-worktree"));
    fireEvent.click(screen.getByTestId("project-settings-save"));

    await waitFor(() => expect(projectPatch).toHaveBeenCalled());
    expect(projectPatch).toHaveBeenCalledWith("p_1", { use_worktree: true });
  });

  it("preserves the project icon when saving settings", async () => {
    projectGet.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { icon: "🔥", use_worktree: true },
    });
    renderDialog();
    await waitFor(() =>
      expect(screen.getByTestId("project-settings-worktree")).toHaveAttribute(
        "data-state",
        "checked",
      ),
    );

    fireEvent.click(screen.getByTestId("project-settings-save"));

    await waitFor(() =>
      expect(projectPatch).toHaveBeenCalledWith("p_1", { icon: "🔥", use_worktree: true }),
    );
  });

  it("lets an ordinary project save with no hosts and no worktree override", async () => {
    hostList.value = [];
    projectGet.mockResolvedValue({ id: "p_1", name: "Work", config: {} });
    renderDialog();
    await waitFor(() =>
      expect((screen.getByTestId("project-settings-save") as HTMLButtonElement).disabled).toBe(
        false,
      ),
    );
    expect(screen.getByTestId("project-settings-host")).toHaveTextContent(
      "None, choose for each session",
    );
    // Leave the toggle OFF (default) → config clears to {} (use_worktree absent).
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() => expect(projectPatch).toHaveBeenCalledWith("p_1", {}));
  });

  it("shows the base-branch field only when the worktree default is on, and saves it", async () => {
    projectGet.mockResolvedValue({ id: "p_1", name: "Work", config: {} });
    renderDialog();
    await waitFor(() =>
      expect((screen.getByTestId("project-settings-save") as HTMLButtonElement).disabled).toBe(
        false,
      ),
    );
    // Base branch is hidden while the worktree default is OFF (nothing to fork).
    expect(screen.queryByTestId("project-settings-base-branch")).not.toBeInTheDocument();

    // Turning the worktree default ON reveals the base-branch field.
    fireEvent.click(screen.getByTestId("project-settings-worktree"));
    const input = screen.getByTestId("project-settings-base-branch");
    fireEvent.change(input, { target: { value: "  main  " } });
    fireEvent.click(screen.getByTestId("project-settings-save"));

    // Trimmed and stored alongside the worktree default.
    await waitFor(() =>
      expect(projectPatch).toHaveBeenCalledWith("p_1", { use_worktree: true, base_branch: "main" }),
    );
  });

  it("drops the base branch when the worktree default is off", async () => {
    // A base branch stored from an earlier ON state must not linger as an
    // invisible default once the worktree toggle is turned back off.
    projectGet.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { use_worktree: true, base_branch: "develop" },
    });
    renderDialog();
    // Seeded ON → the base-branch field shows its stored value.
    await waitFor(() =>
      expect(screen.getByTestId("project-settings-base-branch")).toHaveValue("develop"),
    );
    // Turn the worktree default OFF → base branch drops, config clears to {}.
    fireEvent.click(screen.getByTestId("project-settings-worktree"));
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() => expect(projectPatch).toHaveBeenCalledWith("p_1", {}));
  });

  it("seeds the stored system prompt and saves an edited one with the config's other keys", async () => {
    offerSystemPrompt();
    projectGet.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { system_prompt: "Review the diff.", icon: "🔥" },
    });
    renderDialog();

    const input = await screen.findByTestId("project-settings-system-prompt");
    await waitFor(() => expect(input).toHaveValue("Review the diff."));
    fireEvent.change(input, { target: { value: "  Check the types first.  " } });
    fireEvent.click(screen.getByTestId("project-settings-save"));

    await waitFor(() => expect(projectPatch).toHaveBeenCalled());
    expect(projectPatch).toHaveBeenCalledWith("p_1", {
      system_prompt: "Check the types first.",
      icon: "🔥",
    });
  });

  it("removes the stored system prompt key when the field is cleared", async () => {
    offerSystemPrompt();
    projectGet.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { system_prompt: "Review the diff." },
    });
    renderDialog();

    const input = await screen.findByTestId("project-settings-system-prompt");
    await waitFor(() => expect(input).toHaveValue("Review the diff."));
    fireEvent.change(input, { target: { value: "   " } });
    fireEvent.click(screen.getByTestId("project-settings-save"));

    await waitFor(() => expect(projectPatch).toHaveBeenCalledWith("p_1", {}));
  });

  it("keeps a stored system prompt when saving while the feature is off", async () => {
    projectGet.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { system_prompt: "Review the diff.", use_worktree: true },
    });
    renderDialog();
    await waitFor(() =>
      expect(screen.getByTestId("project-settings-worktree")).toHaveAttribute(
        "data-state",
        "checked",
      ),
    );

    // The field is hidden, but its state was still seeded from the stored prompt.
    expect(screen.queryByTestId("project-settings-system-prompt")).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId("project-settings-save"));

    await waitFor(() => expect(projectPatch).toHaveBeenCalled());
    expect(projectPatch).toHaveBeenCalledWith("p_1", {
      system_prompt: "Review the diff.",
      use_worktree: true,
    });
  });

  it("hides the sandbox option when managed sandboxes are disabled", async () => {
    projectGet.mockResolvedValue({ id: "p_1", name: "Work", config: {} });
    renderDialog();
    await waitFor(() =>
      expect((screen.getByTestId("project-settings-save") as HTMLButtonElement).disabled).toBe(
        false,
      ),
    );
    // The online host is offered, but no "Sandbox" option (managed sandboxes off).
    expect(screen.getAllByText("Laptop").length).toBeGreaterThan(0);
    expect(screen.queryByText(/Sandbox/)).not.toBeInTheDocument();
  });

  it("persists host, workspace, and agent from a seeded config on save", async () => {
    projectGet.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { host_id: "h1", workspace: "/repo", agent_id: "ag_1" },
    });
    renderDialog();
    await waitFor(() =>
      expect((screen.getByTestId("project-settings-save") as HTMLButtonElement).disabled).toBe(
        false,
      ),
    );
    // Save without touching anything — the seeded fields round-trip back out.
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() =>
      expect(projectPatch).toHaveBeenCalledWith("p_1", {
        host_id: "h1",
        workspace: "/repo",
        agent_id: "ag_1",
      }),
    );
  });

  it("opens the working-directory dialog and commits the confirmed path", async () => {
    projectGet.mockResolvedValue({ id: "p_1", name: "Work", config: { host_id: "h1" } });
    renderDialog();
    // A stored online host makes the working directory browsable — a compact
    // "Browse…" trigger, collapsed by default (no picker mounted yet).
    await waitFor(() => expect(screen.getByText("Browse…")).toBeInTheDocument());
    expect(screen.queryByTestId("mock-workspace-picker")).not.toBeInTheDocument();

    // Open the shared modal; confirming updates the trigger and closes it.
    fireEvent.click(screen.getByText("Browse…"));
    expect(screen.getByTestId("mock-workspace-picker")).toBeInTheDocument();
    fireEvent.click(screen.getByText("pick dir"));
    expect(screen.getByText("/picked/dir")).toBeInTheDocument();
    expect(screen.queryByTestId("mock-workspace-picker")).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() =>
      expect(projectPatch).toHaveBeenCalledWith("p_1", { host_id: "h1", workspace: "/picked/dir" }),
    );
  });

  it("allows unrelated edits on an incomplete legacy Factory runtime", async () => {
    factoryEnabledMock.value = true;
    projectGet.mockResolvedValue({ id: "p_1", name: "Work", config: { host_id: "h1" } });
    renderDialog();
    await waitFor(() =>
      expect((screen.getByTestId("project-settings-save") as HTMLButtonElement).disabled).toBe(
        false,
      ),
    );

    fireEvent.click(screen.getByTestId("project-settings-worktree"));
    fireEvent.click(screen.getByTestId("project-settings-save"));

    await waitFor(() =>
      expect(projectPatch).toHaveBeenCalledWith("p_1", { host_id: "h1", use_worktree: true }),
    );
  });

  it("saves a model edit on a legacy Factory project with no saved host", async () => {
    factoryEnabledMock.value = true;
    availableAgentsMock.mockReturnValue({ data: [claudeAgent()] });
    projectGet.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { agent_id: "ag_claude", model: "sonnet" },
    });
    renderDialog();
    await waitFor(() =>
      expect(screen.getByTestId("project-settings-model")).toHaveTextContent(/sonnet/i),
    );
    expect(screen.getByTestId("project-settings-host")).toHaveTextContent("Choose a host");
    await pickSelectOption("project-settings-model", /opus/i);
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() =>
      expect(projectPatch).toHaveBeenCalledWith("p_1", { agent_id: "ag_claude", model: "opus" }),
    );
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("preserves mixed managed placement during an unrelated edit", async () => {
    factoryEnabledMock.value = true;
    projectGet.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: {
        host_type: "managed",
        host_id: "h1",
        workspace: "/work/repo",
      },
    });
    renderDialog();
    await waitFor(() =>
      expect((screen.getByTestId("project-settings-save") as HTMLButtonElement).disabled).toBe(
        false,
      ),
    );

    fireEvent.click(screen.getByTestId("project-settings-worktree"));
    fireEvent.click(screen.getByTestId("project-settings-save"));

    await waitFor(() =>
      expect(projectPatch).toHaveBeenCalledWith("p_1", {
        host_type: "managed",
        host_id: "h1",
        workspace: "/work/repo",
        use_worktree: true,
      }),
    );
  });

  it("clears a host-relative path when the Factory runtime host changes", async () => {
    factoryEnabledMock.value = true;
    projectGet.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { host_id: "h1", workspace: "/old-host/repo" },
    });
    renderDialog();
    await waitFor(() => expect(screen.getByText("/old-host/repo")).toBeInTheDocument());

    chooseHost("Desktop");
    fireEvent.click(screen.getByTestId("project-settings-save"));

    expect(screen.getByRole("alert")).toHaveTextContent(
      "Choose a working directory on the selected host.",
    );
    expect(screen.queryByText("/old-host/repo")).toBeNull();
    expect(projectPatch).not.toHaveBeenCalled();
  });

  it.each([
    { route: "another host", hosts: ["Desktop"], expectedHost: "h2" },
    { route: "another host and back", hosts: ["Desktop", "Laptop"], expectedHost: "h1" },
  ])("preserves an ordinary project's workspace after selecting $route", async (scenario) => {
    projectGet.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { host_id: "h1", workspace: "/repo" },
    });
    renderDialog();
    await waitFor(() => expect(screen.getByText("/repo")).toBeInTheDocument());

    for (const host of scenario.hosts) chooseHost(host);
    fireEvent.click(screen.getByTestId("project-settings-save"));

    await waitFor(() =>
      expect(projectPatch).toHaveBeenCalledWith("p_1", {
        host_id: scenario.expectedHost,
        workspace: "/repo",
      }),
    );
  });

  it("uses saved Factory state while the opt-in request is unavailable", async () => {
    factoryEnabledMock.value = null;
    projectGet.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: {
        factory: { enabled: true },
        host_id: "h1",
        workspace: "/old-host/repo",
      } as ProjectConfig,
    });
    renderDialog();
    await waitFor(() => expect(screen.getByText("/old-host/repo")).toBeInTheDocument());

    chooseHost("Desktop");
    fireEvent.click(screen.getByTestId("project-settings-save"));

    expect(screen.getByRole("alert")).toHaveTextContent(
      "Choose a working directory on the selected host.",
    );
    expect(screen.queryByText("/old-host/repo")).toBeNull();
    expect(projectPatch).not.toHaveBeenCalled();
  });

  it("ignores saved Factory state while the owner rollout is off", async () => {
    factoryEnabledMock.value = null;
    serverInfoMock.value = {
      managed_sandboxes_enabled: false,
      sandbox_provider: null,
      features: { factory: false },
      factory_project_permission_modes: true,
    };
    projectGet.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: {
        factory: { enabled: true },
        host_id: "h1",
        workspace: "/old-host/repo",
      } as ProjectConfig,
    });
    renderDialog();
    await waitFor(() => expect(screen.getByText("/old-host/repo")).toBeInTheDocument());

    chooseHost("Desktop");
    fireEvent.click(screen.getByTestId("project-settings-save"));

    await waitFor(() =>
      expect(projectPatch).toHaveBeenCalledWith("p_1", {
        factory: { enabled: true },
        host_id: "h2",
        workspace: "/old-host/repo",
      }),
    );
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("requires a directory for the selected host when Factory is enabled before Save", async () => {
    projectGet.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { host_id: "h1", workspace: "/old-host/repo" },
    });
    renderDialog();
    await waitFor(() => expect(screen.getByText("/old-host/repo")).toBeInTheDocument());

    chooseHost("Desktop");
    expect(screen.getByText("/old-host/repo")).toBeInTheDocument();
    act(() => factoryEnabledMock.report?.(true));
    expect(factoryEnabledMock.openLead?.()).toBe(false);
    fireEvent.click(screen.getByTestId("project-settings-save"));

    expect(screen.getByRole("alert")).toHaveTextContent(
      "Choose a working directory on the selected host.",
    );
    expect(projectPatch).not.toHaveBeenCalled();

    fireEvent.click(screen.getByText("Browse…"));
    fireEvent.click(screen.getByText("pick dir"));
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() =>
      expect(projectPatch).toHaveBeenCalledWith("p_1", {
        host_id: "h2",
        workspace: "/picked/dir",
      }),
    );
  });

  it("blocks Save (does not clear defaults) when the config load fails", async () => {
    // A transient GET failure must NOT be read as "no config" — otherwise
    // saving the blank draft would send `{}` and wipe the stored defaults.
    projectGet.mockRejectedValue(new Error("500 Server Error"));
    renderDialog();

    // The load-error notice shows and Save stays disabled.
    await waitFor(() =>
      expect(screen.getByTestId("project-settings-load-error")).toBeInTheDocument(),
    );
    expect((screen.getByTestId("project-settings-save") as HTMLButtonElement).disabled).toBe(true);

    // Even if a submit is forced, onSubmit bails — no clearing PATCH is sent.
    fireEvent.submit(screen.getByTestId("project-settings-save").closest("form")!);
    expect(projectPatch).not.toHaveBeenCalled();
  });

  it("shows no tooltip on a healthy picker that no shortcut opens", async () => {
    projectGet.mockResolvedValue({ id: "p_1", name: "Work", config: {} });
    renderDialog();
    fireEvent.focus(await screen.findByTestId("new-chat-landing-agent-select"));
    // Give a tooltip time to open, then check none did.
    await new Promise((resolve) => {
      setTimeout(resolve, 50);
    });
    expect(screen.queryByTestId("new-chat-landing-agent-tooltip")).toBeNull();
    expect(screen.queryByText("Open model picker")).toBeNull();
  });

  it("offers the same agent set as the composer picker (hidden agents excluded)", async () => {
    // Filter parity with the new-session composer (selectableSessionAgents):
    // if this picker offered an agent the composer hides, a project could pin
    // a default the composer then can't show — the silent-substitution setup.
    availableAgentsMock.mockReturnValue({
      data: [
        pickerAgent(),
        pickerAgent({ id: "ag_nessie", name: "nessie", display_name: "Nessie" }),
      ],
    });
    projectGet.mockResolvedValue({ id: "p_1", name: "Work", config: {} });
    renderDialog();
    await waitFor(() =>
      expect((screen.getByTestId("project-settings-save") as HTMLButtonElement).disabled).toBe(
        false,
      ),
    );

    // Open the agent picker dropdown (Radix opens on pointerdown), then the
    // custom-agent "Other..." submenu where composed agents are listed.
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-custom-agents"));
    expect(screen.getByTestId("new-chat-landing-agent-ag_1")).toBeInTheDocument();
    expect(screen.queryByTestId("new-chat-landing-agent-ag_nessie")).not.toBeInTheDocument();
    // And the stored default agent is pinned into discovery, so a
    // session-scoped default that the bounded scan misses still resolves here.
    expect(
      availableAgentsMock.mock.calls.some(
        ([opts]) => (opts as { pinnedAgentIds?: string[] } | undefined)?.pinnedAgentIds != null,
      ),
    ).toBe(true);
  });

  // A model default belongs only to a native harness that takes a model
  // override (Claude Code / Codex). These pin the control's visibility, its
  // round-trip through save, and the data-safety edges around it.
  const claudeAgent = () =>
    pickerAgent({
      id: "ag_claude",
      name: "claude-native-ui",
      display_name: "Claude Code",
      harness: "claude-native",
    });

  it.each([
    ["claude-native", true, true, true],
    ["devin-native", false, false, true],
    ["kiro-native", false, false, false],
    ["claude-sdk", false, false, false],
  ] as const)(
    "offers supported project fields for %s",
    async (harness, model, effort, permission) => {
      factoryEnabledMock.value = true;
      availableAgentsMock.mockReturnValue({ data: [pickerAgent({ harness })] });
      projectGet.mockResolvedValue({
        id: "p_1",
        name: "Work",
        config: { agent_id: "ag_1", harness },
      });
      renderDialog();
      await waitFor(() => expect(screen.getByTestId("project-settings-save")).toBeEnabled());
      expect(Boolean(screen.queryByTestId("project-settings-model"))).toBe(model);
      expect(Boolean(screen.queryByTestId("project-settings-effort"))).toBe(effort);
      expect(Boolean(screen.queryByTestId("project-settings-permission-mode"))).toBe(permission);
    },
  );

  it("shows the default agent's harness icon in the closed picker", async () => {
    availableAgentsMock.mockReturnValue({ data: [pickerAgent(), claudeAgent()] });
    projectGet.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { agent_id: "ag_claude" },
    });
    renderDialog();
    const icon = await screen.findByTestId("project-settings-agent-icon");
    expect(icon.querySelector('[data-harness-icon="claude"]')).not.toBeNull();
  });

  it("round-trips a stored model default on save", async () => {
    availableAgentsMock.mockReturnValue({ data: [claudeAgent()] });
    projectGet.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { agent_id: "ag_claude", model: "opus" },
    });
    renderDialog();
    await waitFor(() => expect(screen.getByTestId("project-settings-model")).toBeInTheDocument());
    // The stored alias seeds the control (the static Claude vocab labels it).
    await waitFor(() =>
      expect(screen.getByTestId("project-settings-model")).toHaveTextContent(/opus/i),
    );

    // Save untouched — the model rides back out unchanged.
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() =>
      expect(projectPatch).toHaveBeenCalledWith("p_1", { agent_id: "ag_claude", model: "opus" }),
    );
  });

  it("drops a stale model default when the agent has no model choice", async () => {
    // A model stored while Claude Code was the default must not linger as an
    // invisible key after the default agent changes to one without a model
    // override (nothing would consume it, and the field can't clear it).
    projectGet.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { agent_id: "ag_1", model: "opus" },
    });
    renderDialog();
    await waitFor(() =>
      expect((screen.getByTestId("project-settings-save") as HTMLButtonElement).disabled).toBe(
        false,
      ),
    );
    expect(screen.queryByTestId("project-settings-model")).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() => expect(projectPatch).toHaveBeenCalledWith("p_1", { agent_id: "ag_1" }));
  });

  it.each(["ag_1", "ag_deleted"])(
    "allows changing hosts with a hidden model for %s",
    async (agent_id) => {
      projectGet.mockResolvedValue({
        id: "p_1",
        name: "Work",
        config: { agent_id, host_id: "h1", model: "old-model" },
      });
      renderDialog();
      const clear = await screen.findByRole("button", { name: "Clear" });
      expect(screen.queryByTestId("project-settings-model")).toBeNull();
      chooseHost("Desktop");
      const save = screen.getByTestId("project-settings-save");
      expect(save).toBeEnabled();
      if (agent_id === "ag_deleted") fireEvent.click(clear);
      fireEvent.click(save);
      await waitFor(() =>
        expect(projectPatch).toHaveBeenCalledWith(
          "p_1",
          agent_id === "ag_deleted" ? { host_id: "h2" } : { agent_id, host_id: "h2" },
        ),
      );
    },
  );

  // Cursor has no static vocabulary: its model default comes from the host's catalog.
  const cursorAgent = () =>
    pickerAgent({
      id: "ag_cursor",
      name: "cursor-native-ui",
      display_name: "Cursor",
      harness: "cursor-native",
    });

  it("keeps a missing saved model on its sandbox and requires a valid choice after changing host", async () => {
    vi.spyOn(identity, "getCurrentUserId").mockReturnValue("viewer-example");
    serverInfoMock.value = {
      ...serverInfoMock.value,
      managed_sandboxes_enabled: true,
      sandbox_provider: "first",
      sandbox_providers: ["first", "second"],
      sandbox_provider_capabilities: { second: { inference_models: true } },
    };
    availableAgentsMock.mockReturnValue({ data: [cursorAgent()] });
    hostModelOptionsMock.mockReturnValue({ data: [{ id: "host", displayName: "Host only" }] });
    const fallback = globalThis.fetch;
    const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) =>
      String(input) ===
      "/v1/sandbox-providers/second/harnesses/cursor-native/model-options?agent_id=ag_cursor"
        ? Response.json({
            configured: true,
            status: "ready",
            models: [{ id: "scoped", displayName: "Sandbox only" }],
          })
        : fallback(input, init),
    );
    vi.stubGlobal("fetch", fetch);
    const config = {
      host_id: "__sandbox__",
      sandbox_provider: "second",
      agent_id: "ag_cursor",
      model: "older",
    };
    projectGet.mockResolvedValue({ id: "p_1", name: "Work", config });
    const { client, onOpenChange } = renderDialog();
    const trigger = () => screen.getByTestId("project-settings-model");
    expect(await screen.findByTestId("project-settings-model")).toHaveTextContent("older");
    fireEvent.click(trigger());
    const list = within(screen.getByRole("dialog")).getByRole("listbox");
    await within(list).findByRole("option", { name: "Sandbox only" });
    expect(within(list).queryByRole("option", { name: /host only|older/i })).toBeNull();
    expect(hostModelOptionsMock.mock.calls.some(([, , enabled]) => enabled)).toBe(false);
    const input = screen.getByRole("combobox", { name: "Search models" });
    expect(
      client.getQueryData(
        sandboxModelOptionsKey("second", "cursor-native", "ag_cursor", "viewer-example"),
      ),
    ).toMatchObject({ status: "ready" });
    expect(input).toHaveFocus();
    fireEvent.change(input, { target: { value: "unmatched" } });
    expect(screen.getByText(/No matching models for Cursor on Second Sandbox/)).toBeInTheDocument();
    fireEvent.keyDown(input, { key: "Enter" });
    expect(projectPatch).not.toHaveBeenCalled();
    fireEvent.keyDown(input, { key: "Escape" });
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(trigger()).toHaveFocus();
    const save = screen.getByTestId("project-settings-save");
    fireEvent.click(save);
    await waitFor(() => expect(projectPatch).toHaveBeenCalledWith("p_1", config));
    chooseHost("First Sandbox");
    expect(save).toBeDisabled();
    chooseHost("Second Sandbox");
    expect(save).toBeEnabled();
    chooseHost("Desktop");
    expect(save).toBeDisabled();
    fireEvent.submit(save.closest("form")!);
    expect(projectPatch).toHaveBeenCalledTimes(1);
    fireEvent.click(trigger());
    const search = screen.getByRole("combobox", { name: "Search models" });
    fireEvent.change(search, { target: { value: "host" } });
    expect(within(screen.getByRole("listbox")).getAllByRole("option")).toHaveLength(1);
    fireEvent.keyDown(search, { key: "Enter" });
    expect(trigger()).toHaveFocus();
    expect(trigger()).toHaveTextContent("Host only");
    expect(projectPatch).toHaveBeenCalledTimes(1);
    expect(save).toBeEnabled();
    fireEvent.keyDown(trigger(), { key: "Escape" });
    expect(onOpenChange).toHaveBeenLastCalledWith(false);
  });

  it("offers the host's Cursor catalog as the model default and saves a pick from it", async () => {
    availableAgentsMock.mockReturnValue({ data: [pickerAgent(), cursorAgent()] });
    hostModelOptionsMock.mockReturnValue({
      data: [
        { id: "auto", displayName: "Auto", isDefault: true },
        { id: "grok-4.7", displayName: "Grok 4.7" },
      ],
    });
    projectGet.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { agent_id: "ag_cursor", model: "grok-4.7" },
    });
    renderDialog();
    // The stored id is labelled from the host catalog, not kept as a raw fallback.
    await waitFor(() =>
      expect(screen.getByTestId("project-settings-model")).toHaveTextContent("Grok 4.7"),
    );
    expect(hostModelOptionsMock).toHaveBeenCalledWith(
      "h1",
      "cursor-native",
      true,
      expect.anything(),
    );

    // A model only the catalog knows is offered and can become the default.
    fireEvent.click(screen.getByTestId("project-settings-model"));
    fireEvent.click(screen.getByRole("option", { name: "Auto" }));
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() =>
      expect(projectPatch).toHaveBeenCalledWith("p_1", { agent_id: "ag_cursor", model: "auto" }),
    );
  });

  it("preserves a stored model when the default agent hasn't resolved from discovery", async () => {
    // While agent discovery is loading/failing, the stored agent's model
    // capability is unknowable — an unrelated save in that window must not
    // silently delete a valid stored default.
    availableAgentsMock.mockReturnValue({ data: [] });
    projectGet.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { agent_id: "ag_claude", model: "opus", effort: "high" },
    });
    renderDialog();
    await waitFor(() =>
      expect((screen.getByTestId("project-settings-save") as HTMLButtonElement).disabled).toBe(
        false,
      ),
    );
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() =>
      expect(projectPatch).toHaveBeenCalledWith("p_1", {
        agent_id: "ag_claude",
        model: "opus",
        effort: "high",
      }),
    );
  });

  // Effort default: offered beside the model for harnesses with an effort
  // ladder, stored as `effort`, and dropped when it no longer applies.
  async function pickSelectOption(testId: string, option: string | RegExp): Promise<void> {
    if (testId === "project-settings-model") fireEvent.click(screen.getByTestId(testId));
    else fireEvent.pointerDown(screen.getByTestId(testId), { button: 0, pointerType: "mouse" });
    fireEvent.click(await screen.findByRole("option", { name: option }));
  }

  const codexAgent = () =>
    pickerAgent({
      id: "ag_codex",
      name: "codex-native-ui",
      display_name: "Codex",
      harness: "codex-native",
    });
  const ladder = (...efforts: string[]) => efforts.map((reasoningEffort) => ({ reasoningEffort }));

  // A null catalog harness is a native agent whose spec failed to load; its name still identifies it.
  it.each<[string | undefined, string | null]>([
    [undefined, "claude-native"],
    [undefined, null],
    ["auto", "claude-native"],
  ])(
    "resets defaults when replacing a stored harness %s (catalog harness %s)",
    async (harness, catalogHarness) => {
      factoryEnabledMock.value = true;
      availableAgentsMock.mockReturnValue({
        data: [
          { ...claudeAgent(), harness: catalogHarness },
          codexAgent(),
          pickerAgent({
            id: "ag_custom",
            name: "custom",
            display_name: "Custom",
            harness: "claude-native",
            builtin: true,
          }),
        ],
      });
      projectGet.mockResolvedValue({
        id: "p_1",
        name: "Work",
        config: {
          agent_id: "ag_claude",
          harness,
          model: "opus",
          effort: "high",
          permission_mode: "plan",
        },
      });
      renderDialog();
      await waitFor(() => expect(screen.getByTestId("project-settings-save")).toBeEnabled());
      // Another agent on the same harness, or the selected agent again, keeps the defaults.
      fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
      fireEvent.click(
        screen.getByTestId(`new-chat-landing-agent-${harness ? "ag_claude" : "ag_custom"}`),
      );
      expect(screen.getByTestId("project-settings-model")).toHaveTextContent("Opus");
      expect(screen.getByTestId("project-settings-effort")).toHaveTextContent("High");
      fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
      fireEvent.click(screen.getByTestId("new-chat-landing-agent-ag_codex"));
      // Without a saved harness there's no mode to offer, so none is saved without one.
      if (harness === undefined)
        expect(screen.queryByTestId("project-settings-permission-mode")).toBeNull();
      else
        expect(screen.getByTestId("project-settings-permission-mode")).toHaveTextContent(
          "Agent / harness default",
        );
      expect(screen.getByTestId("project-settings-model")).toHaveTextContent("No default");
      expect(screen.getByTestId("project-settings-effort")).toHaveTextContent("No default");
      expect(screen.queryByRole("button", { name: /Clear saved/ })).toBeNull();
      // A new project harness is saved only with an explicit mode that needs it.
      if (harness) await pickSelectOption("project-settings-permission-mode", "Ask for approval");
      fireEvent.click(screen.getByTestId("project-settings-save"));
      await waitFor(() =>
        expect(projectPatch).toHaveBeenCalledWith("p_1", {
          agent_id: "ag_codex",
          ...(harness ? { harness: "codex-native", permission_mode: "ask-for-approval" } : {}),
        }),
      );
    },
  );

  it("keeps a hidden mode when saving a new base branch", async () => {
    factoryEnabledMock.value = true;
    availableAgentsMock.mockReturnValue({ data: [claudeAgent(), pickerAgent()] });
    const config = { agent_id: "ag_claude", permission_mode: "plan", use_worktree: true };
    projectGet.mockResolvedValue({ id: "p_1", name: "Work", config });
    writeProjectLaunchDefaults("p_1", { agentId: "ag_1" }, config);
    renderDialog();

    const branch = await screen.findByTestId("project-settings-base-branch");
    expect(screen.queryByTestId("project-settings-permission-mode")).toBeNull();
    fireEvent.change(branch, { target: { value: "main" } });
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() =>
      expect(projectPatch).toHaveBeenCalledWith("p_1", {
        ...config,
        agent_id: "ag_1",
        base_branch: "main",
      }),
    );
  });

  it.each([
    ["claude-native", ["Manual", "Plan", "Accept edits", "Auto"], "Plan"],
    ["codex-native", ["Read Only", "Ask for approval", "Approve for me"], "Ask for approval"],
  ] as const)("clears %s modes with the agent default", async (harness, options, selectedLabel) => {
    factoryEnabledMock.value = true;
    availableAgentsMock.mockReturnValue({ data: [claudeAgent(), codexAgent()] });
    const config = { agent_id: "ag_claude", harness };
    projectGet.mockResolvedValue({ id: "p_1", name: "Work", config });
    writeProjectLaunchDefaults("p_1", { agentId: "ag_codex" }, config);
    renderDialog();

    const field = await screen.findByTestId("project-settings-permission-mode");
    fireEvent.pointerDown(field, { button: 0, pointerType: "mouse" });
    expect(screen.getAllByRole("option").map((option) => option.textContent)).toEqual([
      "Agent / harness default",
      ...options,
    ]);
    fireEvent.click(screen.getByRole("option", { name: selectedLabel }));
    fireEvent.click(screen.getByRole("button", { name: "Clear" }));
    expect(screen.queryByTestId("project-settings-permission-mode")).toBeNull();
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() => expect(projectPatch).toHaveBeenCalledWith("p_1", {}));
  });

  it.each<[string, string[], boolean, boolean | undefined]>([
    ["Factory is off", ["ag_codex"], false, true],
    ["server support is absent", ["ag_codex"], true, undefined],
    // A round trip back to the old harness still drops the mode the first change reset.
    ["Factory is off", ["ag_codex", "ag_claude"], false, true],
    ["server support is absent", ["ag_codex", "ag_claude"], true, undefined],
  ])(
    "drops a hidden mode with its old harness when %s (picks %j)",
    async (_, picks, factory, capability) => {
      factoryEnabledMock.value = factory;
      serverInfoMock.value.factory_project_permission_modes = capability;
      availableAgentsMock.mockReturnValue({ data: [claudeAgent(), codexAgent()] });
      const config = { agent_id: "ag_claude", harness: "claude-native", permission_mode: "plan" };
      projectGet.mockResolvedValue({ id: "p_1", name: "Work", config });
      renderDialog();
      await waitFor(() => expect(screen.getByTestId("project-settings-save")).toBeEnabled());
      expect(screen.queryByTestId("project-settings-permission-mode")).toBeNull();
      for (const pick of picks) {
        fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
        fireEvent.click(screen.getByTestId(`new-chat-landing-agent-${pick}`));
      }
      expect(screen.queryByTestId("project-settings-permission-mode")).toBeNull();
      fireEvent.click(screen.getByTestId("project-settings-save"));
      const last = picks[picks.length - 1];
      // Without a mode left, a changed harness is dropped, so own-agent roles keep theirs.
      await waitFor(() =>
        expect(projectPatch).toHaveBeenCalledWith(
          "p_1",
          last === "ag_codex" ? { agent_id: last } : { agent_id: last, harness: "claude-native" },
        ),
      );
    },
  );

  it("stores a picked effort for Claude Code and hides the field for an agent without one", async () => {
    availableAgentsMock.mockReturnValue({ data: [pickerAgent(), claudeAgent()] });
    projectGet.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { agent_id: "ag_claude" },
    });
    renderDialog();
    await waitFor(() => expect(screen.getByTestId("project-settings-effort")).toBeInTheDocument());

    await pickSelectOption("project-settings-effort", "High");
    expect(screen.getByTestId("project-settings-effort")).toHaveTextContent("High");
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() =>
      expect(projectPatch).toHaveBeenCalledWith("p_1", { agent_id: "ag_claude", effort: "high" }),
    );

    // A bundle agent has no create-time effort → no field.
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-custom-agents"));
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-ag_1"));
    await waitFor(() =>
      expect(screen.queryByTestId("project-settings-effort")).not.toBeInTheDocument(),
    );
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() => expect(projectPatch).toHaveBeenLastCalledWith("p_1", { agent_id: "ag_1" }));
  });

  it("treats a malformed stored effort as no default", async () => {
    availableAgentsMock.mockReturnValue({ data: [claudeAgent()] });
    projectGet.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { agent_id: "ag_claude", effort: 3 as unknown as string },
    });
    renderDialog();
    await waitFor(() =>
      expect(screen.getByTestId("project-settings-effort")).toHaveTextContent("No default"),
    );
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() =>
      expect(projectPatch).toHaveBeenCalledWith("p_1", { agent_id: "ag_claude" }),
    );
  });

  it("offers Pi's own effort ladder and stores a Pi-only level", async () => {
    const piAgent = pickerAgent({
      id: "ag_pi",
      name: "pi-native-ui",
      display_name: "Pi",
      harness: "pi-native",
    });
    availableAgentsMock.mockReturnValue({ data: [piAgent] });
    projectGet.mockResolvedValue({ id: "p_1", name: "Work", config: { agent_id: "ag_pi" } });
    renderDialog();
    await waitFor(() => expect(screen.getByTestId("project-settings-effort")).toBeInTheDocument());

    await pickSelectOption("project-settings-effort", "Minimal");
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() =>
      expect(projectPatch).toHaveBeenCalledWith("p_1", { agent_id: "ag_pi", effort: "minimal" }),
    );
  });

  it("drops a stored Codex effort the loaded ladder lacks, even after a model change", async () => {
    availableAgentsMock.mockReturnValue({ data: [codexAgent()] });
    hostModelOptionsMock.mockReturnValue({
      data: [
        {
          id: "gpt-5.5",
          displayName: "GPT-5.5",
          supportedReasoningEfforts: ladder("low", "xhigh"),
        },
        { id: "gpt-mini", displayName: "GPT mini", supportedReasoningEfforts: ladder("low") },
      ],
    });
    projectGet.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { agent_id: "ag_codex", model: "gpt-mini", effort: "xhigh" },
    });
    renderDialog();
    await waitFor(() =>
      expect(screen.getByTestId("project-settings-model")).toHaveTextContent("GPT mini"),
    );
    expect(screen.getByTestId("project-settings-effort")).toHaveTextContent("No default");
    expect(screen.getByText(/saved effort \(xHigh\) isn't available/)).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() =>
      expect(projectPatch).toHaveBeenLastCalledWith("p_1", {
        agent_id: "ag_codex",
        model: "gpt-mini",
      }),
    );

    // Switching to a model that has xhigh must not bring the hidden level back.
    await pickSelectOption("project-settings-model", "GPT-5.5");
    expect(screen.getByTestId("project-settings-effort")).toHaveTextContent("No default");
    expect(screen.queryByText(/saved effort/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() =>
      expect(projectPatch).toHaveBeenLastCalledWith("p_1", {
        agent_id: "ag_codex",
        model: "gpt-5.5",
      }),
    );
  });

  it.each([
    {
      label: "is cleared",
      change: () => fireEvent.click(screen.getByRole("button", { name: "Clear" })),
      saved: {},
    },
    {
      label: "changes",
      change: () => {
        fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
        fireEvent.click(screen.getByTestId("new-chat-landing-agent-ag_codex"));
      },
      saved: { agent_id: "ag_codex" },
    },
  ])("drops the effort default when the default agent $label", async ({ change, saved }) => {
    availableAgentsMock.mockReturnValue({ data: [claudeAgent(), codexAgent()] });
    projectGet.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { agent_id: "ag_claude", effort: "max" },
    });
    renderDialog();
    await waitFor(() =>
      expect(screen.getByTestId("project-settings-effort")).toHaveTextContent("Max"),
    );
    change();
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() => expect(projectPatch).toHaveBeenCalledWith("p_1", saved));
  });

  it("offers the Codex model's effort ladder and drops an effort the new model lacks", async () => {
    availableAgentsMock.mockReturnValue({ data: [codexAgent()] });
    hostModelOptionsMock.mockReturnValue({
      data: [
        {
          id: "gpt-5.5",
          displayName: "GPT-5.5",
          isDefault: true,
          supportedReasoningEfforts: ladder("low", "medium", "high", "xhigh"),
        },
        { id: "gpt-mini", displayName: "GPT mini", supportedReasoningEfforts: ladder("low") },
      ],
    });
    projectGet.mockResolvedValue({ id: "p_1", name: "Work", config: { agent_id: "ag_codex" } });
    renderDialog();
    await waitFor(() => expect(screen.getByTestId("project-settings-effort")).toBeInTheDocument());

    // No model pinned → the catalog default's ladder.
    await pickSelectOption("project-settings-effort", "xHigh");
    // A model whose ladder lacks xhigh resets the effort to no default.
    await pickSelectOption("project-settings-model", "GPT mini");
    expect(screen.getByTestId("project-settings-effort")).toHaveTextContent("No default");
    fireEvent.pointerDown(screen.getByTestId("project-settings-effort"), {
      button: 0,
      pointerType: "mouse",
    });
    expect(screen.queryByRole("option", { name: "xHigh" })).not.toBeInTheDocument();
    fireEvent.click(await screen.findByRole("option", { name: "Low" }));

    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() =>
      expect(projectPatch).toHaveBeenCalledWith("p_1", {
        agent_id: "ag_codex",
        model: "gpt-mini",
        effort: "low",
      }),
    );
  });

  it.each([
    { label: "the catalog is unavailable, plain save", catalog: [], clearModel: false },
    { label: "the catalog is unavailable, model cleared", catalog: [], clearModel: true },
    {
      label: "the catalog lists neither model nor a default, model cleared",
      catalog: [
        { id: "gpt-mini", displayName: "GPT mini", supportedReasoningEfforts: ladder("low") },
      ],
      clearModel: true,
    },
  ])(
    "keeps a stored Codex effort while its ladder is unknown ($label)",
    async ({ catalog, clearModel }) => {
      availableAgentsMock.mockReturnValue({ data: [codexAgent()] });
      hostModelOptionsMock.mockReturnValue({ data: catalog });
      projectGet.mockResolvedValue({
        id: "p_1",
        name: "Work",
        config: { agent_id: "ag_codex", model: "gpt-5.5", effort: "high" },
      });
      renderDialog();
      await waitFor(() =>
        expect(screen.getByTestId("project-settings-effort")).toHaveTextContent("High"),
      );
      if (clearModel) await pickSelectOption("project-settings-model", "No default");
      expect(screen.getByTestId("project-settings-effort")).toHaveTextContent("High");
      fireEvent.click(screen.getByTestId("project-settings-save"));
      await waitFor(() =>
        expect(projectPatch).toHaveBeenCalledWith("p_1", {
          agent_id: "ag_codex",
          ...(clearModel ? {} : { model: "gpt-5.5" }),
          effort: "high",
        }),
      );
    },
  );

  // The project's last start (remembered in this browser) fills the fields, so
  // the dialog shows what the project's next session opens with.
  it("fills the fields from the project's last start and saves them as the settings", async () => {
    availableAgentsMock.mockReturnValue({ data: [pickerAgent(), claudeAgent()] });
    projectGet.mockResolvedValue({ id: "p_1", name: "Work", config: { agent_id: "ag_1" } });
    writeProjectLaunchDefaults(
      "p_1",
      {
        agentId: "ag_claude",
        pickedHarness: null,
        harness: "claude-native",
        harnessOptions: { model: "opus", effort: "high", mode: "default" },
        hostId: "h1",
        workspace: "/repo-b",
      },
      { agent_id: "ag_1" },
    );
    renderDialog();

    await waitFor(() =>
      expect(screen.getByTestId("project-settings-model")).toHaveTextContent(/opus/i),
    );
    expect(screen.getByTestId("project-settings-last-start")).toBeInTheDocument();
    expect(screen.getByTestId("project-settings-effort")).toHaveTextContent("High");
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() =>
      expect(projectPatch).toHaveBeenCalledWith("p_1", {
        agent_id: "ag_claude",
        host_id: "h1",
        workspace: "/repo-b",
        model: "opus",
        effort: "high",
      }),
    );
  });

  // A last start on another harness fills the agent, model and effort, not the saved harness.
  it.each<[string, Record<string, string>]>([
    ["ag_claude", { agent_id: "ag_claude", harness: "claude-native", permission_mode: "plan" }],
    ["ag_codex_custom", { agent_id: "ag_codex_custom", model: "gpt-5.5", effort: "low" }],
  ])(
    "resets last-start defaults by the harness they belong to when picking %s",
    async (pick, saved) => {
      factoryEnabledMock.value = true;
      availableAgentsMock.mockReturnValue({
        data: [
          claudeAgent(),
          codexAgent(),
          pickerAgent({
            id: "ag_codex_custom",
            name: "codex-custom",
            display_name: "Codex custom",
            harness: "codex-native",
            builtin: true,
          }),
        ],
      });
      hostModelOptionsMock.mockReturnValue({
        data: [{ id: "gpt-5.5", displayName: "GPT-5.5", supportedReasoningEfforts: ladder("low") }],
      });
      const config = { agent_id: "ag_claude", harness: "claude-native", permission_mode: "plan" };
      projectGet.mockResolvedValue({ id: "p_1", name: "Work", config });
      writeProjectLaunchDefaults(
        "p_1",
        {
          agentId: "ag_codex",
          pickedHarness: null,
          harness: "codex-native",
          harnessOptions: { model: "gpt-5.5", effort: "low", mode: "" },
        },
        config,
      );
      renderDialog();
      await waitFor(() =>
        expect(screen.getByTestId("project-settings-model")).toHaveTextContent("GPT-5.5"),
      );
      fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
      fireEvent.click(screen.getByTestId(`new-chat-landing-agent-${pick}`));
      fireEvent.click(screen.getByTestId("project-settings-save"));
      await waitFor(() => expect(projectPatch).toHaveBeenCalledWith("p_1", saved));
    },
  );

  it("validates a last-start runtime that differs from the stored Factory target", async () => {
    factoryEnabledMock.value = true;
    projectGet.mockResolvedValue({ id: "p_1", name: "Work", config: { agent_id: "ag_1" } });
    writeProjectLaunchDefaults("p_1", { agentId: "ag_1", hostId: "h1" }, { agent_id: "ag_1" });
    renderDialog();
    await waitFor(() =>
      expect((screen.getByTestId("project-settings-save") as HTMLButtonElement).disabled).toBe(
        false,
      ),
    );

    fireEvent.click(screen.getByTestId("project-settings-save"));

    expect(screen.getByRole("alert")).toHaveTextContent(
      "Choose a working directory on the selected host.",
    );
    expect(projectPatch).not.toHaveBeenCalled();
  });

  it("keeps the model list open when it opens while the agent menu is still closing", async () => {
    availableAgentsMock.mockReturnValue({ data: [claudeAgent(), codexAgent()] });
    projectGet.mockResolvedValue({ id: "p_1", name: "Work", config: { agent_id: "ag_codex" } });
    renderDialog();
    await waitFor(() => expect(screen.getByTestId("project-settings-save")).toBeEnabled());

    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-ag_claude"));
    fireEvent.click(screen.getByTestId("project-settings-model"));
    // The closed menu restores focus from a timer that is already queued here.
    await act(async () => {
      await new Promise((resolve) => {
        setTimeout(resolve, 0);
      });
    });

    expect(screen.getByRole("option", { name: "Opus" })).toBeInTheDocument();
    expect(screen.getByTestId("project-settings-model")).toHaveAttribute("aria-expanded", "true");
  });

  it("preserves an unlisted stored model after the remembered agent disappears", async () => {
    availableAgentsMock.mockReturnValue({ data: [codexAgent()] });
    const config = { agent_id: "ag_codex", model: "archived", effort: "high" };
    projectGet.mockResolvedValue({ id: "p_1", name: "Work", config });
    writeProjectLaunchDefaults(
      "p_1",
      { agentId: "ag_gone", harnessOptions: { model: "other" } },
      config,
    );
    renderDialog();
    expect(await screen.findByTestId("project-settings-model")).toHaveTextContent("archived");
    const save = screen.getByTestId("project-settings-save");
    expect(save).toBeEnabled();
    fireEvent.click(save);
    await waitFor(() => expect(projectPatch).toHaveBeenCalledWith("p_1", config));
  });

  it("resolves equivalent Codex model IDs after changing hosts and prefers exact matches", async () => {
    availableAgentsMock.mockReturnValue({ data: [codexAgent()] });
    const config = { agent_id: "ag_codex", host_id: "h1", model: "example-1.2" };
    projectGet.mockResolvedValue({ id: "p_1", name: "Work", config });
    const alias = { id: "example-1-2", displayName: "Equivalent" };
    hostModelOptionsMock.mockImplementation((host) => ({
      data: host === "h1" ? [alias, { id: config.model, displayName: "Exact" }] : [alias],
    }));
    renderDialog();
    expect(await screen.findByTestId("project-settings-model")).toHaveTextContent("Exact");
    chooseHost("Desktop");
    const save = screen.getByTestId("project-settings-save");
    expect(save).toBeEnabled();
    expect(screen.getByTestId("project-settings-model")).toHaveTextContent("Equivalent");
    fireEvent.click(save);
    await waitFor(() =>
      expect(projectPatch).toHaveBeenCalledWith("p_1", { ...config, host_id: "h2" }),
    );
  });

  it("announces the current model and returns focus after a pointer selection", async () => {
    availableAgentsMock.mockReturnValue({ data: [cursorAgent()] });
    hostModelOptionsMock.mockReturnValue({ data: [{ id: "sample", displayName: "Sample" }] });
    projectGet.mockResolvedValue({ id: "p_1", name: "Work", config: { agent_id: "ag_cursor" } });
    renderDialog();
    const trigger = await screen.findByTestId("project-settings-model");
    await userEvent.click(trigger);
    await userEvent.click(screen.getByRole("option", { name: "Sample" }));
    expect(trigger).toHaveFocus();
    expect(trigger).toHaveAccessibleName(/Model.*Sample/);
  });

  it("collapses the chooser when Tab leaves search without stealing focus", async () => {
    availableAgentsMock.mockReturnValue({ data: [claudeAgent()] });
    projectGet.mockResolvedValue({ id: "p_1", name: "Work", config: { agent_id: "ag_claude" } });
    const { onOpenChange } = renderDialog();
    const trigger = await screen.findByTestId("project-settings-model");
    await userEvent.click(trigger);
    expect(screen.getByRole("combobox", { name: "Search models" })).toHaveFocus();
    await userEvent.tab();
    expect(screen.getByTestId("project-settings-effort")).toHaveFocus();
    expect(trigger).toHaveAttribute("aria-expanded", "false");
    expect(onOpenChange).not.toHaveBeenCalled();
  });

  it("keeps the stored agent when the last start's agent no longer exists", async () => {
    projectGet.mockResolvedValue({ id: "p_1", name: "Work", config: { agent_id: "ag_1" } });
    writeProjectLaunchDefaults("p_1", { agentId: "ag_gone", hostId: "h1" }, { agent_id: "ag_1" });
    renderDialog();

    await waitFor(() =>
      expect((screen.getByTestId("project-settings-save") as HTMLButtonElement).disabled).toBe(
        false,
      ),
    );
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() =>
      expect(projectPatch).toHaveBeenCalledWith("p_1", { agent_id: "ag_1", host_id: "h1" }),
    );
  });

  it("replaces the last start even when the saved settings match the stored ones", async () => {
    availableAgentsMock.mockReturnValue({ data: [pickerAgent(), claudeAgent()] });
    projectGet.mockResolvedValue({ id: "p_1", name: "Work", config: { agent_id: "ag_1" } });
    writeProjectLaunchDefaults(
      "p_1",
      { agentId: "ag_claude", pickedHarness: null },
      { agent_id: "ag_1" },
    );
    renderDialog();
    await waitFor(() =>
      expect(screen.getByTestId("project-settings-last-start")).toBeInTheDocument(),
    );

    // Restore the stored agent, so the saved settings match the stored ones.
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-custom-agents"));
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-ag_1"));
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() => expect(projectPatch).toHaveBeenCalledWith("p_1", { agent_id: "ag_1" }));
    await waitFor(() => expect(readProjectLaunchDefaults("p_1", { agent_id: "ag_1" })).toBeNull());
  });

  it("saves a last-start agent still resolving with its own model and effort", async () => {
    // Discovery so far holds only catalog rows, without the remembered agent.
    availableAgentsMock.mockReturnValue({ data: [claudeAgent()], isPlaceholderData: true });
    const stored = { agent_id: "ag_claude", model: "opus", effort: "low" };
    projectGet.mockResolvedValue({ id: "p_1", name: "Work", config: stored });
    writeProjectLaunchDefaults(
      "p_1",
      {
        agentId: "ag_custom",
        harness: "claude-native",
        harnessOptions: { model: "sonnet", effort: "high" },
      },
      stored,
    );
    renderDialog();

    await waitFor(() =>
      expect(screen.getByTestId("project-settings-last-start")).toBeInTheDocument(),
    );
    fireEvent.click(screen.getByTestId("project-settings-save"));
    await waitFor(() =>
      expect(projectPatch).toHaveBeenCalledWith("p_1", {
        agent_id: "ag_custom",
        model: "sonnet",
        effort: "high",
      }),
    );
  });

  describe("Factory repository", () => {
    const repoUrl = "https://github.com/example-org/example-repo";
    const catalog = [
      { name: "universe", url: "https://github.com/example-org/universe" },
      { name: "runtime", url: "https://github.com/example-org/runtime" },
    ];

    async function openSettings(config: ProjectConfig) {
      projectGet.mockResolvedValue({ id: "p_1", name: "Work", config });
      const view = renderDialog();
      await waitFor(() => expect(screen.getByTestId("project-settings-save")).toBeEnabled());
      return view;
    }

    function offerProviders() {
      serverInfoMock.value = {
        ...serverInfoMock.value,
        managed_sandboxes_enabled: true,
        sandbox_provider: "daytona",
        sandbox_providers: ["daytona", "modal"],
        sandbox_provider_capabilities: { daytona: { repo_catalog: catalog } },
      };
    }

    it("switches the selected provider and repository catalog, and reopens with the saved choice", async () => {
      factoryEnabledMock.value = true;
      offerProviders();
      const { unmount } = await openSettings({
        host_id: "__sandbox__",
        sandbox_provider: "modal",
        repository: { url: repoUrl, branch: "dev" },
      });
      expect(screen.getByTestId("project-settings-host")).toHaveTextContent("Modal Sandbox");
      expect(screen.getByLabelText("Branch for example-repo")).toHaveValue("dev");
      chooseHost("Daytona Sandbox");
      expect(screen.getByTestId("project-settings-host")).toHaveTextContent("Daytona Sandbox");
      expect(screen.queryByLabelText("Repository URL")).toBeNull();
      expect(screen.getByTestId("project-settings-repo-note")).toHaveTextContent(
        "Daytona Sandbox can't open this repository",
      );
      expect(screen.getByText(/roles won't start while dev is saved/)).toBeVisible();
      expect(screen.getByRole("button", { name: "Clear branch" })).toBeVisible();
      fireEvent.click(screen.getByRole("combobox", { name: "Repository" }));
      fireEvent.click(screen.getByRole("option", { name: catalog[1].name }));
      fireEvent.click(screen.getByTestId("project-settings-save"));
      const saved = {
        host_id: "__sandbox__",
        sandbox_provider: "daytona",
        repository: { url: catalog[1].url },
      };
      await waitFor(() => expect(projectPatch).toHaveBeenCalledWith("p_1", saved));
      unmount();
      await openSettings(saved);
      expect(screen.getByTestId("project-settings-host")).toHaveTextContent("Daytona Sandbox");
      expect(screen.getByRole("combobox", { name: "Repository" })).toHaveTextContent(
        catalog[1].name,
      );
    });

    it("clears a saved branch after switching to a catalog provider", async () => {
      factoryEnabledMock.value = true;
      offerProviders();
      await openSettings({
        host_id: "__sandbox__",
        sandbox_provider: "modal",
        repository: { url: catalog[0].url, branch: "dev" },
      });
      chooseHost("Daytona Sandbox");
      expect(screen.getByRole("combobox", { name: "Repository" })).toHaveTextContent(
        catalog[0].name,
      );
      fireEvent.click(screen.getByRole("button", { name: "Clear branch" }));
      fireEvent.click(screen.getByTestId("project-settings-save"));
      await waitFor(() =>
        expect(projectPatch).toHaveBeenCalledWith("p_1", {
          host_id: "__sandbox__",
          sandbox_provider: "daytona",
          repository: { url: catalog[0].url },
        }),
      );
    });

    it("switches from a catalog provider to a free-form provider", async () => {
      factoryEnabledMock.value = true;
      offerProviders();
      await openSettings({
        host_id: "__sandbox__",
        sandbox_provider: "daytona",
        repository: { url: catalog[0].url },
      });
      expect(screen.getByRole("combobox", { name: "Repository" })).toBeVisible();
      chooseHost("Modal Sandbox");
      expect(screen.queryByRole("combobox", { name: "Repository" })).toBeNull();
      expect(screen.getByRole("button", { name: `Remove ${catalog[0].name}` })).toBeVisible();
      fireEvent.click(screen.getByTestId("project-settings-save"));
      await waitFor(() =>
        expect(projectPatch).toHaveBeenCalledWith("p_1", {
          host_id: "__sandbox__",
          sandbox_provider: "modal",
          repository: { url: catalog[0].url },
        }),
      );
    });

    it("preserves a provider-less default until explicitly switching providers", async () => {
      factoryEnabledMock.value = true;
      offerProviders();
      const config = { host_id: "__sandbox__" };
      const { unmount } = await openSettings(config);
      expect(screen.getByTestId("project-settings-host")).toHaveTextContent("Daytona Sandbox");
      fireEvent.click(screen.getByTestId("project-settings-worktree"));
      fireEvent.click(screen.getByTestId("project-settings-save"));
      await waitFor(() =>
        expect(projectPatch).toHaveBeenCalledWith("p_1", { ...config, use_worktree: true }),
      );
      unmount();
      await openSettings(config);
      chooseHost("Modal Sandbox");
      fireEvent.click(screen.getByTestId("project-settings-save"));
      await waitFor(() =>
        expect(projectPatch).toHaveBeenCalledWith("p_1", {
          ...config,
          sandbox_provider: "modal",
        }),
      );
    });

    it("preserves an unavailable provider until another provider is selected", async () => {
      factoryEnabledMock.value = true;
      offerProviders();
      const config = { host_id: "__sandbox__", sandbox_provider: "retired" };
      const { unmount } = await openSettings(config);
      expect(screen.getByTestId("project-settings-host")).toHaveTextContent(
        "Retired Sandbox (unavailable)",
      );
      fireEvent.click(screen.getByTestId("project-settings-worktree"));
      fireEvent.click(screen.getByTestId("project-settings-save"));
      await waitFor(() =>
        expect(projectPatch).toHaveBeenCalledWith("p_1", { ...config, use_worktree: true }),
      );
      unmount();
      await openSettings(config);
      chooseHost("Daytona Sandbox");
      fireEvent.click(screen.getByTestId("project-settings-save"));
      await waitFor(() =>
        expect(projectPatch).toHaveBeenCalledWith("p_1", {
          host_id: "__sandbox__",
          sandbox_provider: "daytona",
        }),
      );
    });

    it("switches between a local host and a non-default provider without stale placement", async () => {
      factoryEnabledMock.value = true;
      offerProviders();
      const { unmount } = await openSettings({ host_id: "h1", workspace: "/old" });
      chooseHost("Modal Sandbox");
      fireEvent.click(screen.getByTestId("project-settings-save"));
      const sandbox = { host_id: "__sandbox__", sandbox_provider: "modal" };
      await waitFor(() => expect(projectPatch).toHaveBeenCalledWith("p_1", sandbox));
      unmount();
      await openSettings(sandbox);
      chooseHost("Laptop");
      fireEvent.click(screen.getByText("Browse…"));
      fireEvent.click(screen.getByText("pick dir"));
      fireEvent.click(screen.getByTestId("project-settings-save"));
      await waitFor(() =>
        expect(projectPatch).toHaveBeenCalledWith("p_1", {
          host_id: "h1",
          workspace: "/picked/dir",
        }),
      );
    });

    it("clears a sandbox provider when choosing no host outside Factory", async () => {
      offerProviders();
      await openSettings({ host_id: "__sandbox__", sandbox_provider: "modal" });
      chooseHost("None, choose for each session");
      fireEvent.click(screen.getByTestId("project-settings-save"));
      await waitFor(() => expect(projectPatch).toHaveBeenCalledWith("p_1", {}));
    });

    it("offers the provider-less sandbox and removes a stale provider when selected", async () => {
      factoryEnabledMock.value = true;
      serverInfoMock.value = {
        ...serverInfoMock.value,
        managed_sandboxes_enabled: true,
        sandbox_provider: null,
        sandbox_providers: [],
      };
      await openSettings({ host_id: "__sandbox__", sandbox_provider: "retired" });
      chooseHost("New Sandbox");
      fireEvent.click(screen.getByTestId("project-settings-save"));
      await waitFor(() =>
        expect(projectPatch).toHaveBeenCalledWith("p_1", { host_id: "__sandbox__" }),
      );
    });

    // An owner replaces a Factory project's repository and keeps the rest of its config.
    it("saves an edited repository and branch with the stored config", async () => {
      factoryEnabledMock.value = true;
      await openSettings({
        host_id: "__sandbox__",
        sandbox_provider: "modal",
        repository: { url: "https://github.com/example-org/old-repo", branch: "dev" },
      });

      fireEvent.click(screen.getByRole("button", { name: "Remove old-repo" }));
      fireEvent.change(screen.getByLabelText("Repository URL"), { target: { value: repoUrl } });
      fireEvent.click(screen.getByTestId("project-settings-repo-add"));
      fireEvent.change(screen.getByLabelText("Branch for example-repo"), {
        target: { value: "main" },
      });
      fireEvent.click(screen.getByTestId("project-settings-save"));

      await waitFor(() =>
        expect(projectPatch).toHaveBeenCalledWith("p_1", {
          host_id: "__sandbox__",
          sandbox_provider: "modal",
          repository: { url: repoUrl, branch: "main" },
        }),
      );
    });

    it.each([
      { pendingUrl: repoUrl, pick: false },
      { pendingUrl: " https://github.com/EXAMPLE-ORG/OTHER-REPO.git/ ", pick: true },
      { pendingUrl: " \t ", pick: true },
    ])("saves repository input $pendingUrl (GitHub pick: $pick)", async ({ pendingUrl, pick }) => {
      factoryEnabledMock.value = true;
      if (pick) serverInfoMock.value = { ...serverInfoMock.value, enabled_connections: ["github"] };
      await openSettings({ host_id: "__sandbox__" });

      fireEvent.change(screen.getByLabelText("Repository URL"), { target: { value: pendingUrl } });
      if (pick) {
        fireEvent.click(await screen.findByRole("combobox", { name: "GitHub repository" }));
        fireEvent.click(screen.getByRole("option", { name: "example-org/other-repo" }));
        if (pendingUrl.trim()) expect(screen.queryByLabelText("Repository URL")).toBeNull();
      }
      fireEvent.click(screen.getByTestId("project-settings-save"));

      await waitFor(() =>
        expect(projectPatch).toHaveBeenCalledWith("p_1", {
          host_id: "__sandbox__",
          repository: { url: pick ? "https://github.com/example-org/other-repo" : repoUrl },
        }),
      );
    });

    // An invalid URL blocks Save with the shared problem text; an empty field removes the repository.
    it("blocks an invalid repository URL and removes a cleared repository", async () => {
      factoryEnabledMock.value = true;
      serverInfoMock.value = { ...serverInfoMock.value, enabled_connections: ["github"] };
      const { onOpenChange } = await openSettings({
        host_id: "__sandbox__",
        repository: { url: repoUrl },
      });

      fireEvent.click(screen.getByRole("button", { name: "Remove example-repo" }));
      fireEvent.change(screen.getByLabelText("Repository URL"), { target: { value: "not a url" } });
      fireEvent.click(await screen.findByRole("combobox", { name: "GitHub repository" }));
      fireEvent.click(screen.getByRole("option", { name: "example-org/other-repo" }));
      fireEvent.click(screen.getByTestId("project-settings-save"));
      expect(
        await screen.findByText("Enter a repository URL like https://github.com/org/repo."),
      ).toBeVisible();
      expect(screen.getByRole("dialog")).toBeVisible();
      expect(onOpenChange).not.toHaveBeenCalled();
      expect(projectPatch).not.toHaveBeenCalled();

      fireEvent.change(screen.getByLabelText("Repository URL"), { target: { value: repoUrl } });
      fireEvent.click(screen.getByTestId("project-settings-save"));
      expect(screen.getByRole("alert")).toHaveTextContent(
        "Add or clear the repository URL before saving.",
      );
      expect(screen.getByRole("dialog")).toBeVisible();
      expect(onOpenChange).not.toHaveBeenCalled();
      expect(projectPatch).not.toHaveBeenCalled();

      fireEvent.change(screen.getByLabelText("Repository URL"), { target: { value: "" } });
      fireEvent.click(screen.getByRole("button", { name: "Remove example-org/other-repo" }));
      fireEvent.click(screen.getByTestId("project-settings-save"));
      await waitFor(() =>
        expect(projectPatch).toHaveBeenCalledWith("p_1", {
          host_id: "__sandbox__",
        }),
      );
    });

    // Outside Factory the stored repository saves untouched.
    it("leaves a non-Factory project's dialog and saved repository unchanged", async () => {
      serverInfoMock.value = {
        ...serverInfoMock.value,
        sandbox_provider: "modal",
        sandbox_provider_capabilities: { modal: { repo_catalog: catalog } },
      };
      await openSettings({
        host_id: "__sandbox__",
        workspace: "/work/repo",
        repository: { url: repoUrl },
      });
      expect(screen.getByTestId("project-settings-workspace")).toHaveValue("/work/repo");

      expect(screen.queryByTestId("project-settings-repo-picker")).toBeNull();
      expect(screen.queryByRole("combobox", { name: "Repository" })).toBeNull();
      fireEvent.click(screen.getByTestId("project-settings-save"));
      await waitFor(() =>
        expect(projectPatch).toHaveBeenCalledWith("p_1", {
          host_id: "__sandbox__",
          workspace: "/work/repo",
          repository: { url: repoUrl },
        }),
      );
    });

    it.each([false, true])(
      "matches main when saving an unrelated change with a stale sandbox working directory (Factory: %s)",
      async (factoryEnabled) => {
        factoryEnabledMock.value = factoryEnabled;
        const config = {
          host_id: "__sandbox__",
          workspace: "/work/repo",
          repository: { url: repoUrl, branch: "dev" },
        };
        await openSettings(config);

        if (factoryEnabled) {
          expect(screen.queryByTestId("project-settings-workspace")).toBeNull();
          expect(screen.getByTestId("project-settings-repo-picker")).toBeVisible();
        } else {
          expect(screen.getByTestId("project-settings-workspace")).toHaveValue(config.workspace);
          expect(screen.queryByTestId("project-settings-repo-picker")).toBeNull();
        }
        fireEvent.click(screen.getByTestId("project-settings-worktree"));
        fireEvent.click(screen.getByTestId("project-settings-save"));

        await waitFor(() =>
          expect(projectPatch).toHaveBeenCalledWith("p_1", {
            ...config,
            use_worktree: true,
          }),
        );
      },
    );

    it("offers only catalog repositories and saves a picked URL without a branch", async () => {
      factoryEnabledMock.value = true;
      serverInfoMock.value = {
        ...serverInfoMock.value,
        sandbox_provider: "modal",
        sandbox_provider_capabilities: { modal: { repo_catalog: catalog } },
      };
      await openSettings({
        host_id: "__sandbox__",
        repository: { url: catalog[0].url, branch: "dev" },
      });
      expect(screen.queryByTestId("project-settings-workspace")).toBeNull();
      expect(screen.queryByLabelText("Repository URL")).toBeNull();
      expect(screen.queryByLabelText(/Branch/)).toBeNull();
      fireEvent.click(screen.getByRole("combobox", { name: "Repository" }));
      expect(screen.getAllByRole("option").map((option) => option.textContent)).toEqual([
        "Provider default",
        "universe",
        "runtime",
      ]);
      fireEvent.click(screen.getByRole("option", { name: "runtime" }));
      expect(screen.queryByText(/can't start roles on a saved branch/)).toBeNull();
      fireEvent.click(screen.getByTestId("project-settings-save"));
      await waitFor(() =>
        expect(projectPatch).toHaveBeenCalledWith("p_1", {
          host_id: "__sandbox__",
          repository: { url: catalog[1].url },
        }),
      );
    });

    it.each([catalog[0].url, "https://github.com/Example-Org/Universe.git", repoUrl])(
      "preserves the saved branch when returning to repository %s",
      async (url) => {
        const supported = url !== repoUrl;
        factoryEnabledMock.value = true;
        serverInfoMock.value = {
          ...serverInfoMock.value,
          sandbox_provider: "modal",
          sandbox_provider_capabilities: { modal: { repo_catalog: catalog } },
        };
        const repository = { url, branch: "dev" };
        await openSettings({ host_id: "__sandbox__", repository });
        if (supported) {
          expect(screen.getByRole("combobox", { name: "Repository" })).toHaveTextContent(
            "universe",
          );
          fireEvent.click(screen.getByRole("combobox", { name: "Repository" }));
          expect(screen.queryByRole("option", { name: url })).toBeNull();
          fireEvent.click(screen.getByRole("option", { name: "runtime" }));
          expect(screen.queryByText(/can't start roles on a saved branch/)).toBeNull();
          fireEvent.click(screen.getByRole("combobox", { name: "Repository" }));
          fireEvent.click(screen.getByRole("option", { name: "universe" }));
        }
        const branchNote =
          "Modal Sandbox can't start roles on a saved branch yet, so roles won't start while dev is saved.";
        expect(screen.getByText(branchNote)).toBeVisible();
        expect(screen.getByRole("combobox", { name: "Repository" })).toHaveAccessibleDescription(
          supported
            ? branchNote
            : `Modal Sandbox can't open this repository. Pick one above, or choose your own laptop or devbox under Host. ${branchNote}`,
        );
        fireEvent.click(screen.getByTestId("project-settings-worktree"));
        fireEvent.click(screen.getByTestId("project-settings-save"));
        await waitFor(() =>
          expect(projectPatch).toHaveBeenCalledWith("p_1", {
            host_id: "__sandbox__",
            repository,
            use_worktree: true,
          }),
        );
      },
    );

    it.each([true, false])(
      "clears the saved branch when requested (supported repository: %s)",
      async (supported) => {
        factoryEnabledMock.value = true;
        serverInfoMock.value = {
          ...serverInfoMock.value,
          sandbox_provider: "modal",
          sandbox_provider_capabilities: { modal: { repo_catalog: catalog } },
        };
        const url = supported ? catalog[0].url : repoUrl;
        await openSettings({
          host_id: "__sandbox__",
          repository: { url, branch: "dev" },
        });
        fireEvent.click(screen.getByRole("button", { name: "Clear branch" }));
        expect(screen.queryByText(/can't start roles on a saved branch/)).toBeNull();
        expect(screen.queryByRole("button", { name: "Clear branch" })).toBeNull();
        if (supported) {
          expect(screen.getByRole("combobox", { name: "Repository" })).not.toHaveAttribute(
            "aria-describedby",
          );
        } else {
          expect(screen.getByRole("combobox", { name: "Repository" })).toHaveAccessibleDescription(
            "Modal Sandbox can't open this repository. Pick one above, or choose your own laptop or devbox under Host.",
          );
        }
        expect(projectPatch).not.toHaveBeenCalled();
        expect(factoryEnabledMock.openLead?.()).toBe(false);
        fireEvent.click(screen.getByTestId("project-settings-save"));
        await waitFor(() =>
          expect(projectPatch).toHaveBeenCalledWith("p_1", {
            host_id: "__sandbox__",
            repository: { url },
          }),
        );
      },
    );

    it("shows no saved branch note on a local host", async () => {
      factoryEnabledMock.value = true;
      serverInfoMock.value = {
        ...serverInfoMock.value,
        sandbox_provider: "modal",
        sandbox_provider_capabilities: { modal: { repo_catalog: catalog } },
      };
      await openSettings({
        host_id: "h1",
        workspace: "/work/repo",
        repository: { url: catalog[0].url, branch: "dev" },
      });
      expect(screen.getByTestId("project-settings-workspace")).toBeVisible();
      expect(screen.queryByTestId("project-settings-repo-picker")).toBeNull();
      expect(screen.queryByRole("combobox", { name: "Repository" })).toBeNull();
      expect(screen.queryByText(/can't start roles on a saved branch/)).toBeNull();
      expect(screen.queryByRole("button", { name: "Clear branch" })).toBeNull();
    });

    it("clears the repository with Provider default", async () => {
      factoryEnabledMock.value = true;
      serverInfoMock.value = {
        ...serverInfoMock.value,
        sandbox_provider: "modal",
        sandbox_provider_capabilities: { modal: { repo_catalog: catalog } },
      };
      await openSettings({
        host_id: "__sandbox__",
        repository: { url: catalog[0].url, branch: "dev" },
      });
      expect(screen.queryByLabelText(/Branch/)).toBeNull();
      fireEvent.click(screen.getByRole("combobox", { name: "Repository" }));
      fireEvent.click(screen.getByRole("option", { name: "Provider default" }));
      fireEvent.click(screen.getByTestId("project-settings-save"));
      await waitFor(() =>
        expect(projectPatch).toHaveBeenCalledWith("p_1", { host_id: "__sandbox__" }),
      );
    });

    it.each([{ url: repoUrl }, { url: "", branch: "dev" }])(
      "keeps saved repository %j while saving an unrelated change",
      async (repository) => {
        factoryEnabledMock.value = true;
        serverInfoMock.value = {
          ...serverInfoMock.value,
          sandbox_provider: "modal",
          sandbox_provider_capabilities: { modal: { repo_catalog: catalog } },
        };
        await openSettings({ host_id: "__sandbox__", repository });
        expect(screen.getByRole("combobox", { name: "Repository" })).toHaveTextContent(
          repository.url || "Provider default",
        );
        if (repository.url)
          expect(screen.getByTestId("project-settings-repo-note")).toHaveTextContent(
            "Modal Sandbox can't open this repository. Pick one above, or choose your own laptop or devbox under Host.",
          );
        fireEvent.click(screen.getByTestId("project-settings-worktree"));
        fireEvent.click(screen.getByTestId("project-settings-save"));
        await waitFor(() =>
          expect(projectPatch).toHaveBeenCalledWith("p_1", {
            host_id: "__sandbox__",
            repository,
            use_worktree: true,
          }),
        );
      },
    );

    it.each([
      {
        scenario: "without a nonempty provider list",
        providers: [],
        saved: "modal",
        defaultProvider: "daytona",
      },
      {
        scenario: "with an offered saved provider",
        providers: ["modal", "daytona"],
        saved: "modal",
        defaultProvider: "daytona",
      },
      {
        scenario: "with a retired saved provider",
        providers: ["modal"],
        saved: "retired",
        defaultProvider: "modal",
      },
    ])(
      "lists the effective provider catalog $scenario",
      async ({ providers, saved, defaultProvider }) => {
        factoryEnabledMock.value = true;
        serverInfoMock.value = {
          ...serverInfoMock.value,
          sandbox_provider: defaultProvider,
          sandbox_providers: providers,
          sandbox_provider_capabilities: { modal: { repo_catalog: catalog } },
        };
        const config = {
          host_id: "__sandbox__",
          sandbox_provider: saved,
          repository: { url: repoUrl },
        };
        await openSettings(config);

        fireEvent.click(screen.getByRole("combobox", { name: "Repository" }));
        const options = within(screen.getByRole("listbox")).getAllByRole("option");
        expect(options.map((option) => option.textContent)).toEqual([
          "Provider default",
          repoUrl,
          "universe",
          "runtime",
        ]);
        expect(screen.getByRole("option", { name: repoUrl })).toHaveAttribute("data-disabled");
      },
    );

    it("blocks an edited unsupported repository when switching to a catalog sandbox", async () => {
      factoryEnabledMock.value = true;
      serverInfoMock.value = {
        ...serverInfoMock.value,
        managed_sandboxes_enabled: true,
        sandbox_provider: "modal",
      };
      const { onOpenChange } = await openSettings({ host_id: "__sandbox__" });
      expect(screen.getByLabelText("Repository URL")).toBeVisible();
      fireEvent.change(screen.getByLabelText("Repository URL"), { target: { value: repoUrl } });
      fireEvent.click(screen.getByTestId("project-settings-repo-add"));
      chooseHost("Laptop");
      serverInfoMock.value = {
        ...serverInfoMock.value,
        sandbox_provider_capabilities: { modal: { repo_catalog: catalog } },
      };
      chooseHost("Modal Sandbox");
      fireEvent.click(screen.getByTestId("project-settings-save"));
      expect(screen.getByRole("alert")).toHaveTextContent(
        "Modal Sandbox can't open this repository. Pick one above, or choose your own laptop or devbox under Host.",
      );
      expect(projectPatch).not.toHaveBeenCalled();
      expect(onOpenChange).not.toHaveBeenCalled();
      expect(screen.getByRole("dialog")).toBeVisible();
      fireEvent.click(screen.getByRole("combobox", { name: "Repository" }));
      fireEvent.click(screen.getByRole("option", { name: "universe" }));
      fireEvent.click(screen.getByTestId("project-settings-save"));
      await waitFor(() =>
        expect(projectPatch).toHaveBeenCalledWith("p_1", {
          host_id: "__sandbox__",
          sandbox_provider: "modal",
          repository: { url: catalog[0].url },
        }),
      );
    });

    it("ignores pending free-form text in catalog mode", async () => {
      factoryEnabledMock.value = true;
      serverInfoMock.value = {
        ...serverInfoMock.value,
        managed_sandboxes_enabled: true,
        sandbox_provider: "modal",
      };
      await openSettings({ host_id: "__sandbox__" });
      fireEvent.change(screen.getByLabelText("Repository URL"), {
        target: { value: "unfinished" },
      });
      chooseHost("Laptop");
      serverInfoMock.value = {
        ...serverInfoMock.value,
        sandbox_provider_capabilities: { modal: { repo_catalog: catalog } },
      };
      chooseHost("Modal Sandbox");
      fireEvent.click(screen.getByRole("combobox", { name: "Repository" }));
      fireEvent.click(screen.getByRole("option", { name: "universe" }));
      fireEvent.click(screen.getByTestId("project-settings-save"));
      await waitFor(() =>
        expect(projectPatch).toHaveBeenCalledWith("p_1", {
          host_id: "__sandbox__",
          sandbox_provider: "modal",
          repository: { url: catalog[0].url },
        }),
      );
    });

    it("shows only the working directory on a local host and preserves a stored repository", async () => {
      factoryEnabledMock.value = true;
      serverInfoMock.value = {
        ...serverInfoMock.value,
        sandbox_provider: "modal",
        sandbox_provider_capabilities: { modal: { repo_catalog: catalog } },
      };
      const repository = { url: repoUrl, branch: "dev" };
      await openSettings({ host_id: "h1", workspace: "/work/repo", repository });
      expect(screen.getByTestId("project-settings-workspace")).toBeVisible();
      expect(screen.queryByText("Repository")).toBeNull();
      expect(screen.queryByTestId("project-settings-repo-picker")).toBeNull();
      expect(screen.queryByRole("combobox", { name: "Repository" })).toBeNull();
      fireEvent.click(screen.getByTestId("project-settings-worktree"));
      fireEvent.click(screen.getByTestId("project-settings-save"));
      await waitFor(() =>
        expect(projectPatch).toHaveBeenCalledWith("p_1", {
          host_id: "h1",
          workspace: "/work/repo",
          repository,
          use_worktree: true,
        }),
      );
    });

    it("hides Repository without a host", async () => {
      factoryEnabledMock.value = true;
      await openSettings({});
      expect(screen.getByTestId("project-settings-workspace")).toHaveTextContent(
        "Pick a host first",
      );
      expect(screen.queryByText("Repository")).toBeNull();
      expect(screen.queryByTestId("project-settings-repo-picker")).toBeNull();
    });

    it.each([
      {
        scenario: "pending URL",
        selected: false,
        pendingUrl: "unfinished",
        branch: "",
        repository: undefined,
      },
      {
        scenario: "selected repository with pending URL",
        selected: true,
        pendingUrl: "unfinished",
        branch: "",
        repository: { url: repoUrl, branch: "dev" },
      },
      {
        scenario: "invalid selected branch",
        selected: true,
        pendingUrl: "",
        branch: "bad branch",
        repository: { url: repoUrl, branch: "dev" },
      },
      {
        scenario: "overlength repository and branch",
        selected: true,
        pendingUrl: "",
        branch: "x".repeat(MAX_SANDBOX_WORKSPACE_LENGTH),
        repository: undefined,
      },
    ])(
      "ignores hidden repository edits and keeps drafts across host switches ($scenario)",
      async ({ selected, pendingUrl, branch, repository }) => {
        factoryEnabledMock.value = true;
        serverInfoMock.value = {
          ...serverInfoMock.value,
          managed_sandboxes_enabled: true,
          sandbox_provider: "modal",
          enabled_connections: ["github"],
        };
        const { onOpenChange } = await openSettings({
          host_id: "__sandbox__",
          ...(repository ? { repository } : {}),
        });
        if (repository)
          fireEvent.click(screen.getByRole("button", { name: "Remove example-repo" }));
        fireEvent.change(screen.getByLabelText("Repository URL"), {
          target: { value: pendingUrl || repoUrl },
        });
        if (branch) {
          fireEvent.click(screen.getByTestId("project-settings-repo-add"));
          fireEvent.change(screen.getByLabelText("Branch for example-repo"), {
            target: { value: branch },
          });
        } else if (selected) {
          fireEvent.click(await screen.findByRole("combobox", { name: "GitHub repository" }));
          fireEvent.click(screen.getByRole("option", { name: "example-org/other-repo" }));
        }
        chooseHost("Laptop");
        expect(screen.queryByLabelText("Repository URL")).toBeNull();
        expect(screen.getByTestId("project-settings-workspace")).toBeVisible();
        chooseHost("Modal Sandbox");
        if (branch) {
          expect(screen.getByLabelText("Branch for example-repo")).toHaveValue(branch);
        } else {
          expect(screen.getByLabelText("Repository URL")).toHaveValue(pendingUrl);
          if (selected)
            expect(
              screen.getByRole("button", { name: "Remove example-org/other-repo" }),
            ).toBeVisible();
        }
        chooseHost("Laptop");
        fireEvent.click(screen.getByText("Browse…"));
        fireEvent.click(screen.getByText("pick dir"));
        fireEvent.click(screen.getByTestId("project-settings-save"));
        await waitFor(() =>
          expect(projectPatch).toHaveBeenCalledWith("p_1", {
            host_id: "h1",
            workspace: "/picked/dir",
            ...(repository ? { repository } : {}),
          }),
        );
        await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
        expect(screen.queryByRole("alert")).toBeNull();
      },
    );

    it("keeps the free-form picker on a sandbox without a catalog", async () => {
      factoryEnabledMock.value = true;
      await openSettings({ host_id: "__sandbox__" });
      expect(screen.queryByTestId("project-settings-workspace")).toBeNull();
      expect(screen.getByLabelText("Repository URL")).toBeVisible();
      expect(screen.queryByRole("combobox", { name: "Repository" })).toBeNull();
    });
  });

  it("leaves the last start in place when the filled-in dialog is cancelled", async () => {
    projectGet.mockResolvedValue({ id: "p_1", name: "Work", config: {} });
    const launch = { agentId: "ag_1", hostId: "h1", workspace: "/repo-b" };
    writeProjectLaunchDefaults("p_1", launch, {});
    renderDialog();

    await waitFor(() =>
      expect(screen.getByTestId("project-settings-last-start")).toBeInTheDocument(),
    );
    fireEvent.click(screen.getByTestId("project-settings-worktree"));
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(projectPatch).not.toHaveBeenCalled();
    expect(readProjectLaunchDefaults("p_1", {})).toEqual(launch);
  });
});

it.each([
  { owner: false, creator_controls: true },
  { owner: false, creator_controls: false },
  { owner: true, creator_controls: false },
])(
  "uses shared creator controls for Factory settings (owner $owner, server $creator_controls)",
  async ({ owner, creator_controls }) => {
    factoryEnabledMock.real = true;
    factoryEnabledMock.value = null;
    const fallback = globalThis.fetch;
    let enabled = true;
    const writes: unknown[] = [];
    vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input);
      if (path === "/v1/sessions/projects")
        return Response.json(owner ? [{ id: "p_1", name: "Work" }] : []);
      if (path === "/v1/projects/p_1/factory") {
        if (init?.method === "PUT") {
          const body = JSON.parse(String(init.body));
          if (body.enabled && !owner) return Response.json({}, { status: 404 });
          writes.push(body);
          enabled = body.enabled;
          return Response.json({ enabled, creator_controls });
        }
        return enabled
          ? Response.json({ enabled, creator_controls })
          : Response.json({}, { status: 404 });
      }
      return fallback(input, init);
    });
    projectGet.mockResolvedValue({
      id: "p_1",
      name: "Work",
      config: { host_id: "h1", workspace: "/repo" },
    });
    renderDialog();
    await screen.findByTestId("project-settings-save");
    if (!owner && !creator_controls) {
      await waitFor(() => expect(factoryEnabledMock.report).not.toBeNull());
      expect(screen.queryByRole("switch", { name: "Factory" })).toBeNull();
      return;
    }
    const toggle = await screen.findByRole("switch", { name: "Factory" });
    if (owner) {
      expect(toggle).toBeChecked();
      return;
    }
    expect(
      await screen.findByText("Only the project owner can turn Factory back on."),
    ).toBeVisible();
    await waitFor(() => expect(toggle).toBeEnabled());
    fireEvent.click(toggle);
    await waitFor(() => expect(writes).toEqual([{ enabled: false }]));
    await waitFor(() => expect(screen.queryByRole("switch", { name: "Factory" })).toBeNull());
  },
);

it("keeps a non-owner creator's off switch disabled while settings are rechecked", async () => {
  const { FactoryOptInField } = await vi.importActual<typeof FactoryOptInModule>(
    "@/projectHome/FactoryOptInField",
  );
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  // The cached off confirmation lasts until the non-owner's settings read returns 404.
  client.setQueryData(factoryKeys.optIn("p_1"), { enabled: false, creator_controls: true });
  let release!: () => void;
  const recheck = new Promise<void>((resolve) => {
    release = resolve;
  });
  const puts: unknown[] = [];
  vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "PUT") {
      puts.push(JSON.parse(String(init.body)));
      return Response.json({}, { status: 404 });
    }
    if (String(input) === "/v1/sessions/projects") return Response.json([]);
    if (String(input) === "/v1/projects/p_1/factory") {
      await recheck;
      return Response.json({}, { status: 404 });
    }
    return Response.json({}, { status: 404 });
  });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <FactoryOptInField projectId="p_1" />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  try {
    const toggle = await screen.findByRole("switch", { name: "Factory" });
    expect(
      await screen.findByText("Only the project owner can turn Factory back on."),
    ).toBeVisible();
    expect(toggle).not.toBeChecked();
    expect(toggle).toBeDisabled();
    fireEvent.click(toggle);
    expect(puts).toEqual([]);
  } finally {
    await act(async () => release());
  }
});

it.each([
  {
    config: {},
    level: 3,
    message:
      "These settings can't be changed right now. On a team project, try again in a moment; otherwise only the project owner can change them.",
  },
  { config: {}, level: 2, message: "Only the project owner can change these settings." },
  { config: {}, level: 1, message: "Only the project owner can change these settings." },
  { config: { host_id: "h1", workspace: "/work/example" }, level: 3, message: null },
])(
  "protects an unreadable team's filtered config and saves readable shared settings ($level, $config)",
  async ({ config, level, message }) => {
    projectGet.mockResolvedValue({
      id: "p_1",
      name: "Work",
      shared: true,
      permission_level: level,
      config,
    });
    projectPatch.mockResolvedValue({
      id: "p_1",
      name: "Work",
      shared: true,
      permission_level: level,
      config,
    });
    renderDialog();
    const save = await screen.findByTestId("project-settings-save");
    await waitFor(() => expect(projectGet).toHaveBeenCalled());
    if (message !== null) {
      expect(await screen.findByText(message)).toBeInTheDocument();
      expect(save).toBeDisabled();
      fireEvent.submit(save.closest("form")!);
      expect(projectPatch).not.toHaveBeenCalled();
    } else {
      await waitFor(() => expect(save).toBeEnabled());
      fireEvent.click(save);
      await waitFor(() => expect(projectPatch).toHaveBeenCalled());
    }
  },
);
