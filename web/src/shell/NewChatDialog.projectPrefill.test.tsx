import type * as SandboxModelOptionsModule from "@/hooks/useSandboxModelOptions";

vi.mock("@/hooks/useSandboxModelOptions", async (importOriginal) => ({
  ...(await importOriginal<typeof SandboxModelOptionsModule>()),
  useSandboxModelOptions: vi.fn(() => ({
    data: {
      configured: false,
      status: "unconfigured",
      models: [],
      configuration_revision: null,
      provider_label: null,
      default_model: null,
    },
    isLoading: false,
    error: null,
  })),
}));
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  useConversations as useTestConversations,
  useProjectConfig,
  useProjects,
} from "@/hooks/useConversations";

vi.mock("@/lib/mcpRegistry", () => ({
  authorizeRegistryService: vi.fn(),
  registryRequest: vi.fn(),
}));

vi.mock("@/hooks/useSidebarData", async () => ({
  useLoadedConversations: () => useTestConversations(),
  useOptionalLoadedConversations: () => useTestConversations().data,
  ...(await import("@/test/loadedRowsMock")).loadedRowsSelectorMocks(
    () => useTestConversations().data,
  ),
}));

vi.mock("@/hooks/useSkills", () => ({
  useSkills: () => ({ skills: [], skillsStatus: "ready", refetch: vi.fn() }),
}));
import type * as UseConversationsModule from "@/hooks/useConversations";
import type * as HostWorktreesModule from "@/hooks/useHostWorktrees";
import type * as AgentLabelsModule from "@/lib/agentLabels";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";

import { authenticatedFetch } from "@/lib/identity";
import { registryRequest } from "@/lib/mcpRegistry";
import { readLastMcpServices, writeLastMcpServices } from "@/lib/mcpPreferences";
import type * as SandboxProfilesModule from "@/lib/sandboxProfilesApi";
import { fetchSandboxProfiles } from "@/lib/sandboxProfilesApi";
import type { Host } from "@/hooks/useHosts";
import { useHostModelOptions, useHosts } from "@/hooks/useHosts";
import type { AvailableAgent } from "@/hooks/useAvailableAgents";
import { useAvailableAgents } from "@/hooks/useAvailableAgents";
import type { ProjectConfig } from "@/lib/projectsApi";
import {
  clearProjectLaunchDefaults,
  readProjectLaunchDefaults,
  writeProjectLaunchDefaults,
} from "@/lib/projectLaunchPreferences";
import { useHostWorktrees } from "@/hooks/useHostWorktrees";
import type { HostWorktree } from "@/hooks/useHostWorktrees";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import type { ServerInfo } from "@/lib/capabilities";
import { NewChatLandingScreen, resetLandingDraft } from "./NewChatDialog";
import { TooltipProvider } from "@/components/ui/tooltip";

// A `?project=` visit prefills the composer from the project's STORED config
// (host / working directory / agent / worktree). A field the config leaves
// unset falls through to the composer's generic defaults (last host, recent
// workspace, last-used agent). These tests pin those seeding rules.
const navigateMock = vi.fn();

vi.mock("@/lib/sandboxProfilesApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SandboxProfilesModule>()),
  fetchSandboxProfiles: vi.fn(),
}));

const RECENT_KEY = "omnigent:recent-workspaces";
const RECENT_WORKSPACE = "/Users/corey/universe/src/foo";
const REPO = "/Users/corey/projects/alpha";

// Mutable so a test can simulate clicking another project's pencil (the
// screen stays mounted; only the param changes).
let searchParams = new URLSearchParams("project=Alpha");
const replaceSearchParamsMock = vi.fn();
vi.mock("@/lib/routing", () => ({
  useLocation: () => ({ hash: "", state: null }),
  useReplaceSearchParams: () => replaceSearchParamsMock,
  useNavigate: () => navigateMock,
  useSearchParams: () => [searchParams, vi.fn()],
}));

vi.mock("@/store/chatStore", () => ({
  setPendingInitialPrompt: vi.fn(),
}));

vi.mock("@/lib/identity", () => ({
  authenticatedFetch: vi.fn(),
  getCurrentUserId: vi.fn(() => null),
  resolveIdentity: vi.fn(async () => null),
}));
vi.mock("@/hooks/useHosts", () => ({
  useHostFileMentions: () => null,
  useHosts: vi.fn(),
  useHostModelOptions: vi.fn(() => ({ data: [] })),
  useInstallHarness: vi.fn(() => ({ mutate: vi.fn(), isPending: false })),
  useInstallingHarnesses: vi.fn(() => new Set<string>()),
}));
vi.mock("@/hooks/useAvailableAgents", () => ({
  useAvailableAgents: vi.fn(),
  // Opening the agent picker prefetches details per row; no-op here.
  prefetchAvailableAgentDetails: vi.fn(),
}));
vi.mock("@/hooks/useHostFilesystem", () => ({
  useHostFilesystem: () => ({ data: undefined }),
  useCreateHostDirectory: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));
vi.mock("@/hooks/useHostWorktrees", async (importOriginal) => ({
  ...(await importOriginal<typeof HostWorktreesModule>()),
  useHostWorktrees: vi.fn(),
  hostWorktreesQueryOptions: (hostId: string, repoPath: string) => ({
    queryKey: ["host-worktrees", hostId, repoPath],
    queryFn: async () => [],
  }),
}));
vi.mock("@/hooks/useDirectorySessions", () => ({
  useDirectorySessions: () => ({ data: [] }),
}));
vi.mock("@/hooks/RunnerHealthProvider", () => ({
  useRunnerHealthRegistration: () => new Map<string, boolean>(),
}));
// The project list + config are the unit under test's inputs — stub the hooks
// so each case controls them without HTTP-layer plumbing.
vi.mock("@/hooks/useConversations", async (importOriginal) => ({
  ...(await importOriginal<typeof UseConversationsModule>()),
  useProjects: vi.fn(),
  useProjectConfig: vi.fn(),
  // The landing reads useConversations to decide hasNoSessions (the empty-state
  // import affordance); stub it so it doesn't fire an authenticatedFetch that
  // lands at mock.calls[0] and skews these create-POST call assertions.
  useConversations: () => ({ data: undefined }),
}));
vi.mock("@/lib/agentLabels", async (importOriginal) => ({
  ...(await importOriginal<typeof AgentLabelsModule>()),
  // The harness-capability read is not under test here; keep it from fetching /v1/harnesses.
  useWorkspaceTrustPreAnsweredHarnesses: () => new Set<string>(),
  useBrainHarnessLabels: () => ({}),
  // Stub so the setup dialog's hook doesn't fire its own /v1/harnesses fetch
  // (which would skew the create-flow call-count assertions here).
  useHarnessSetupSteps: () => ({}),
}));

function host(overrides: Partial<Host> = {}): Host {
  return {
    host_id: "host_1",
    name: "corey-laptop",
    owner: "corey",
    status: "online",
    ...overrides,
  };
}

function agent(overrides: Partial<AvailableAgent> = {}): AvailableAgent {
  return {
    id: "ag_hello",
    name: "hello_world",
    display_name: "Hello World",
    description: null,
    harness: "claude-sdk",
    skills: [],
    ...overrides,
  };
}

function setProjectConfig(config: ProjectConfig | undefined, isLoading = false): void {
  vi.mocked(useProjectConfig).mockReturnValue({ data: config, isLoading } as ReturnType<
    typeof useProjectConfig
  >);
}

function setProjects(
  data: { id: string | null; name: string }[] | undefined,
  isLoading = false,
): void {
  vi.mocked(useProjects).mockReturnValue({ data, isLoading } as ReturnType<typeof useProjects>);
}

/** Serve a git repo (has an is_main worktree) at REPO; [] elsewhere. */
function setRepoIsGit(): void {
  vi.mocked(useHostWorktrees).mockImplementation((hostId, path) => {
    const known = hostId === "host_1" && path === REPO;
    return {
      data: known
        ? ([
            {
              path: REPO,
              branch: "main",
              is_main: true,
              detached: false,
            },
          ] as HostWorktree[])
        : ([] as HostWorktree[]),
      isError: false,
    } as ReturnType<typeof useHostWorktrees>;
  });
}

function renderLanding(
  onClose?: () => void,
  infoOverrides: Partial<ServerInfo> = {},
): {
  rerender: (ui: ReactNode) => void;
  unmount: () => void;
} {
  const info: ServerInfo = {
    accounts_enabled: false,
    single_user: false,
    login_url: null,
    needs_setup: false,
    databricks_features: false,
    enabled_connections: [],
    managed_sandboxes_enabled: false,
    sandbox_provider: null,
    sharing_mode: "on",
    public_sharing_enabled: true,
    comment_sharing_enabled: false,
    server_version: null,
    smart_routing_enabled: false,
    smart_routing_sources: { external: false, oss: false },
    features: { harness_install: false },
    harness_install_enabled: false,
    installable_harnesses: [],
    dictation_available: false,
    ...infoOverrides,
  };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  function Wrapper({ children }: { children: ReactNode }) {
    return (
      <QueryClientProvider client={client}>
        <CapabilitiesProvider info={info}>
          <TooltipProvider>{children}</TooltipProvider>
        </CapabilitiesProvider>
      </QueryClientProvider>
    );
  }
  const { rerender, unmount } = render(<NewChatLandingScreen onClose={onClose} />, {
    wrapper: Wrapper,
  });
  return { rerender, unmount };
}

/**
 * Same as renderLanding, but with the managed-sandbox host option enabled.
 * `sandboxProviders` lists every offered provider; omitted means only the default.
 */
function renderSandboxLanding(
  sandboxProviders?: string[],
  onClose?: () => void,
): { rerender: (ui: ReactNode) => void } {
  const info: ServerInfo = {
    accounts_enabled: false,
    single_user: false,
    login_url: null,
    needs_setup: false,
    databricks_features: false,
    enabled_connections: [],
    managed_sandboxes_enabled: true,
    sandbox_provider: "modal",
    sandbox_providers: sandboxProviders,
    sharing_mode: "on",
    public_sharing_enabled: true,
    comment_sharing_enabled: false,
    server_version: null,
    smart_routing_enabled: false,
    smart_routing_sources: { external: false, oss: false },
    features: { harness_install: false, sandbox_profiles: true },
    harness_install_enabled: false,
    installable_harnesses: [],
    dictation_available: false,
  };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  function Wrapper({ children }: { children: ReactNode }) {
    return (
      <QueryClientProvider client={client}>
        <CapabilitiesProvider info={info}>
          <TooltipProvider>{children}</TooltipProvider>
        </CapabilitiesProvider>
      </QueryClientProvider>
    );
  }
  const { rerender } = render(<NewChatLandingScreen onClose={onClose} />, { wrapper: Wrapper });
  return { rerender };
}

/** Render with Smart Routing enabled so a routing-eligible native agent can turn it on. */
function renderRoutingLanding(): { rerender: (ui: ReactNode) => void; unmount: () => void } {
  const info: ServerInfo = {
    accounts_enabled: false,
    single_user: false,
    login_url: null,
    needs_setup: false,
    databricks_features: false,
    managed_sandboxes_enabled: false,
    sandbox_provider: null,
    enabled_connections: [],
    sharing_mode: "on",
    public_sharing_enabled: true,
    comment_sharing_enabled: false,
    server_version: null,
    smart_routing_enabled: true,
    smart_routing_sources: { external: true, oss: false },
    features: { harness_install: false },
    harness_install_enabled: false,
    installable_harnesses: [],
    dictation_available: false,
  };
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  function Wrapper({ children }: { children: ReactNode }) {
    return (
      <QueryClientProvider client={client}>
        <CapabilitiesProvider info={info}>
          <TooltipProvider>{children}</TooltipProvider>
        </CapabilitiesProvider>
      </QueryClientProvider>
    );
  }
  const { rerender, unmount } = render(<NewChatLandingScreen />, { wrapper: Wrapper });
  return { rerender, unmount };
}

/**
 * Open the picker and commit (select + close) an agent by clicking its row.
 * The composed agents these tests use live under the custom-agent "Other..."
 * submenu, so drill in when the row isn't already listed inline.
 */
function selectAgent(agentId: string): void {
  fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
  if (screen.queryByTestId(`new-chat-landing-agent-${agentId}`) == null) {
    fireEvent.click(screen.getByTestId("new-chat-landing-custom-agents"));
  }
  fireEvent.click(screen.getByTestId(`new-chat-landing-agent-${agentId}`));
  const selectedRow = screen.queryByTestId(`new-chat-landing-agent-${agentId}`);
  if (selectedRow) fireEvent.keyDown(selectedRow, { key: "Escape" });
}

async function submitAndReadBody(): Promise<Record<string, unknown>> {
  vi.mocked(authenticatedFetch).mockResolvedValueOnce({
    ok: true,
    json: () => Promise.resolve({ id: "conv_new" }),
  } as Response);
  fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
    target: { value: "hello" },
  });
  fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
  await waitFor(() => expect(vi.mocked(authenticatedFetch)).toHaveBeenCalled());
  const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
  return JSON.parse(init.body as string) as Record<string, unknown>;
}

beforeEach(() => {
  navigateMock.mockReset();
  vi.mocked(authenticatedFetch).mockReset();
  // The landing draft is module-scoped and survives unmount by design; clear it
  // so a case that never submits can't leak its state into the next test.
  resetLandingDraft();
  searchParams = new URLSearchParams("project=Alpha");
  // The module-scoped landing draft survives unmounts by design; clear it so
  // one test's parked draft can't seed the next one.
  resetLandingDraft();
  localStorage.clear();
  // A recent on the host that the generic seeding would use when the config
  // sets no workspace.
  localStorage.setItem(RECENT_KEY, JSON.stringify({ host_1: [RECENT_WORKSPACE] }));
  setHostsAndAgents();
  setRepoIsGit();
  setProjects([
    { id: "proj_alpha", name: "Alpha" },
    { id: "proj_beta", name: "Beta" },
  ]);
  // No stored config by default.
  setProjectConfig({});
});

function setHostsAndAgents(): void {
  vi.mocked(useHosts).mockReturnValue({ data: [host()] } as ReturnType<typeof useHosts>);
  vi.mocked(useAvailableAgents).mockReturnValue({
    data: [agent(), agent({ id: "ag_other", name: "other", display_name: "Other" })],
  } as ReturnType<typeof useAvailableAgents>);
}

afterEach(() => {
  cleanup();
  localStorage.clear();
});

describe("NewChatLandingScreen project prefill", () => {
  it.each([false, true])("forwards the toolbar close action (sandbox=%s)", async (sandbox) => {
    const onClose = vi.fn();
    if (sandbox) {
      renderSandboxLanding(undefined, onClose);
      fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
      fireEvent.click(screen.getByTestId("new-chat-landing-sandbox-option"));
      expect(await screen.findByTestId("new-chat-landing-repo-chip")).toBeInTheDocument();
    } else {
      renderLanding(onClose);
      expect(await screen.findByTestId("new-chat-landing-workspace-chip")).toBeInTheDocument();
    }
    fireEvent.click(screen.getByRole("button", { name: "Close new session composer" }));
    expect(onClose).toHaveBeenCalledOnce();
    expect(navigateMock).not.toHaveBeenCalled();
  });

  it("discards project A's parked draft slots so project B's remount seeds B's defaults", async () => {
    const BETA_REPO = "/Users/corey/projects/beta";
    // Distinct stored defaults per project: Alpha pins ag_other + its repo,
    // Beta pins ag_hello + a different repo.
    vi.mocked(useProjectConfig).mockImplementation((id) => {
      const data =
        id === "proj_beta"
          ? { host_id: "host_1", workspace: BETA_REPO, agent_id: "ag_hello" }
          : { host_id: "host_1", workspace: REPO, agent_id: "ag_other" };
      return { data, isLoading: false } as ReturnType<typeof useProjectConfig>;
    });

    // Visit project Alpha: its defaults seed, and unmounting parks them in
    // the module-scoped landing draft (deliberately NOT reset here).
    searchParams = new URLSearchParams("project=Alpha");
    const { unmount } = renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("alpha"),
    );
    unmount();

    // Remount under project Beta: Alpha's drafted agent/workspace must yield
    // to Beta's stored defaults (the prefill writes are fill-empty-only, so a
    // restored draft would otherwise win every slot).
    searchParams = new URLSearchParams("project=Beta");
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("beta"),
    );
    const body = await submitAndReadBody();
    // Beta's seeded slots are still config-values, so the create omits them
    // for server default-fill under Beta's project_id. Had Alpha's drafted
    // agent survived, it would differ from Beta's config and be sent
    // explicitly — the omission is the assertion.
    expect(body.project_id).toBe("proj_beta");
    expect("agent_id" in body).toBe(false);
    expect("workspace" in body).toBe(false);
  });

  it("keeps the draft's prompt, attachment and picked agent on a same-project remount", async () => {
    // Same project back and forth: the draft is the user's in-progress
    // composition for THIS project, so an explicit agent pick must survive
    // the unmount/remount — only a project switch discards it.
    setProjectConfig({ host_id: "host_1", workspace: REPO, agent_id: "ag_hello" });
    const { unmount } = renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("alpha"),
    );
    selectAgent("ag_other");
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "Unsent project draft" },
    });
    fireEvent.change(screen.getByTestId("new-chat-landing-file-input"), {
      target: { files: [new File(["data"], "diagram.png", { type: "image/png" })] },
    });
    expect(screen.getByAltText("diagram.png")).toBeInTheDocument();
    unmount();

    renderLanding();
    expect(screen.getByTestId("new-chat-landing-input")).toHaveValue("Unsent project draft");
    expect(screen.getByAltText("diagram.png")).toBeInTheDocument();
    const body = await submitAndReadBody();
    // The explicit pick differs from the config agent, so it rides
    // explicitly; the untouched config workspace is omitted (default-fill).
    expect(body.agent_id).toBe("ag_other");
    expect("workspace" in body).toBe(false);
    expect(body.project_id).toBe("proj_alpha");
  });

  it("carries a pinned session-scoped config agent into the create body over last-agent-id", async () => {
    // The configured agent is only resolvable through discovery's pinning
    // (a session-derived row, absent from the plain catalog); a stored
    // last-agent-id must not displace it.
    localStorage.setItem("omnigent:last-agent-id", "ag_hello");
    vi.mocked(useAvailableAgents).mockReturnValue({
      data: [
        agent(),
        agent({
          id: "ag_pinned",
          name: "deploy-bot",
          display_name: "Deploy-bot",
          sessionId: "conv_anchor",
        }),
      ],
    } as ReturnType<typeof useAvailableAgents>);
    setProjectConfig({ host_id: "host_1", workspace: REPO, agent_id: "ag_pinned" });
    renderLanding();

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("alpha"),
    );
    const body = await submitAndReadBody();
    // The configured agent held (untouched → omitted for default-fill). Had
    // last-agent-id displaced it, the differing agent would be sent explicitly.
    expect(body.project_id).toBe("proj_alpha");
    expect("agent_id" in body).toBe(false);
    expect("workspace" in body).toBe(false);
    // The composer must thread the configured agent into discovery's pins —
    // that's what makes the session-scoped row above resolvable at all.
    expect(
      vi
        .mocked(useAvailableAgents)
        .mock.calls.some(([opts]) => opts?.pinnedAgentIds?.includes("ag_pinned") ?? false),
    ).toBe(true);
  });

  it("surfaces an explicit unavailable state instead of substituting an agent the config pinned", async () => {
    // The configured agent resolves nowhere (catalog, scan, and pinned lookup
    // all missed it). The composer must say so and block submit — not fall
    // back to last-agent-id or the picker's first row.
    localStorage.setItem("omnigent:last-agent-id", "ag_hello");
    setProjectConfig({ host_id: "host_1", workspace: REPO, agent_id: "ag_gone" });
    renderLanding();

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select").textContent).toContain(
        "Agent unavailable",
      ),
    );
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "hello" },
    });
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    expect(vi.mocked(authenticatedFetch)).not.toHaveBeenCalled();

    // Recovery: an explicit pick clears the state and submit goes through
    // with the agent the user actually chose.
    selectAgent("ag_other");
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select").textContent).toContain("Other"),
    );
    const body = await submitAndReadBody();
    expect(body.agent_id).toBe("ag_other");
  });

  it("seeds host / workspace / agent from the stored config", async () => {
    setProjectConfig({ host_id: "host_1", workspace: REPO, agent_id: "ag_other" });
    renderLanding();

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("alpha"),
    );
    const body = await submitAndReadBody();
    expect(body.host_id).toBe("host_1");
    // Untouched config-seeded slots are omitted for server default-fill.
    expect(body.project_id).toBe("proj_alpha");
    expect("workspace" in body).toBe(false);
    expect("agent_id" in body).toBe(false);
    // No opt-in worktree → no git block.
    expect(body.git).toBeUndefined();
  });

  it("creates a fresh worktree when the config opts in", async () => {
    setProjectConfig({ host_id: "host_1", workspace: REPO, use_worktree: true });
    renderLanding();

    const body = await submitAndReadBody();
    expect(body.host_id).toBe("host_1");
    expect("workspace" in body).toBe(false);
    // The branch name is generated client-side, so `git` is always explicit.
    expect((body.git as { branch_name: string }).branch_name).toMatch(/^worktree-[0-9a-f]{8}$/);
  });

  it("does NOT create a worktree when the config omits use_worktree", async () => {
    setProjectConfig({ host_id: "host_1", workspace: REPO });
    renderLanding();

    const body = await submitAndReadBody();
    expect("workspace" in body).toBe(false);
    expect(body.git).toBeUndefined();
  });

  it("suppresses stored project git defaults after switching to a non-git workspace", async () => {
    const config = {
      host_id: "host_1",
      workspace: REPO,
      git: { branch_name: "feature/project-default" },
    };
    setProjectConfig(config);
    renderLanding();

    const worktree = screen.getByTestId("new-chat-landing-branch-chip");
    await waitFor(() => expect(worktree).toBeEnabled());
    fireEvent.click(worktree);
    fireEvent.change(screen.getByTestId("new-chat-landing-branch-input"), {
      target: { value: "feature/explicit-worktree" },
    });
    expect(worktree).toHaveTextContent("feature/explicit-worktree");

    fireEvent.click(screen.getByTestId("new-chat-landing-workspace-chip"));
    fireEvent.click(screen.getByRole("button", { name: RECENT_WORKSPACE }));
    expect(screen.getByTestId("new-chat-landing-workspace-chip")).toHaveAccessibleName(
      `Working directory: ${RECENT_WORKSPACE}`,
    );
    await waitFor(() =>
      expect(screen.queryByTestId("new-chat-landing-branch-chip")).not.toBeInTheDocument(),
    );

    const body = await submitAndReadBody();
    expect(body.project_id).toBe("proj_alpha");
    expect(body.workspace).toBe(RECENT_WORKSPACE);
    // Explicit null prevents the server from restoring the project's git default.
    expect(body.git).toBeNull();
  });

  it("falls back to the generic defaults when the project has no config", async () => {
    setProjectConfig({});
    renderLanding();

    const body = await submitAndReadBody();
    expect(body.host_id).toBe("host_1");
    expect(body.workspace).toBe(RECENT_WORKSPACE);
    expect(body.agent_id).toBe("ag_hello");
    expect(body.git).toBeNull();
  });

  it("seeds only the host from config, leaving the workspace to the generic default", async () => {
    setProjectConfig({ host_id: "host_1" });
    renderLanding();

    const body = await submitAndReadBody();
    expect(body.host_id).toBe("host_1");
    expect(body.workspace).toBe(RECENT_WORKSPACE);
  });

  it("waits for the projects list before settling, so a config agent isn't lost to a race", async () => {
    // The projects list resolves name → id; until it loads the id is falsely
    // null. The prefill must WAIT rather than settle from the generic default,
    // or the stored default agent would never apply.
    setProjects(undefined, true); // still loading
    setProjectConfig({ host_id: "host_1", agent_id: "ag_other" });
    const { rerender } = renderLanding();

    // Projects finish loading → config resolves and the agent seeds.
    setProjects([{ id: "proj_alpha", name: "Alpha" }]);
    rerender(<NewChatLandingScreen />);

    const body = await submitAndReadBody();
    // The config agent seeded (and stayed) → omitted for default-fill. A
    // premature settle would have picked the generic default, which differs
    // from the config and would ride explicitly.
    expect(body.project_id).toBe("proj_alpha");
    expect("agent_id" in body).toBe(false);
  });

  it("reseeds from the new project when another pencil is clicked while mounted", async () => {
    const BETA_REPO = "/Users/corey/projects/beta";
    vi.mocked(useProjectConfig).mockImplementation((id) => {
      const data =
        id === "proj_beta"
          ? { host_id: "host_1", workspace: BETA_REPO, agent_id: "ag_other" }
          : { host_id: "host_1", workspace: REPO };
      return { data, isLoading: false } as ReturnType<typeof useProjectConfig>;
    });
    const { rerender } = renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("alpha"),
    );

    searchParams = new URLSearchParams("project=Beta");
    rerender(<NewChatLandingScreen />);
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("beta"),
    );
    const body = await submitAndReadBody();
    // Reseeded to Beta's config (the chip check above proves the UI): both
    // slots stayed config-values, omitted under Beta's project_id.
    expect(body.project_id).toBe("proj_beta");
    expect("workspace" in body).toBe(false);
    expect("agent_id" in body).toBe(false);
  });

  it("clears the sandbox repository and profile on an in-place project switch", async () => {
    // Mounted mirror of the unmount/remount sandbox-leak case: clicking
    // another project's pencil only changes `?project=` — the screen never
    // unmounts, so the draft-restore strip can't help. The reset effect must
    // clear the staged repo/branch or project Beta's sandbox silently clones
    // project Alpha's repository.
    vi.mocked(fetchSandboxProfiles).mockResolvedValue({
      profiles: [
        {
          id: "large",
          name: "Large workspace",
          provider: "modal",
          revision: "revision-1",
          description: "",
        },
      ],
      managed_providers: ["modal"],
      next_cursor: null,
    });
    const { rerender } = renderSandboxLanding();
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-sandbox-option"));
    fireEvent.click(await screen.findByRole("button", { name: "Sandbox profile: Choose profile" }));
    fireEvent.click(screen.getByRole("option", { name: "Large workspace" }));
    fireEvent.click(screen.getByTestId("new-chat-landing-repo-chip"));
    fireEvent.change(screen.getByTestId("new-chat-landing-repo-input"), {
      target: { value: "https://github.com/org/alpha-repo" },
    });
    fireEvent.click(screen.getByTestId("new-chat-landing-repo-add"));
    await screen.findByTestId("new-chat-landing-repo-row");
    expect(screen.getByTestId("new-chat-landing-repo-chip").textContent).toContain("alpha-repo");

    // Click project Beta's pencil: the param changes in place.
    searchParams = new URLSearchParams("project=Beta");
    rerender(<NewChatLandingScreen />);

    // The sticky host pick re-selects the sandbox, but Alpha's staged repo
    // is gone. The profile picked in Alpha is the last picked, so Beta starts on it.
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-repo-chip").textContent).toContain("Repository"),
    );
    expect(
      await screen.findByRole("button", { name: "Sandbox profile: Large workspace" }),
    ).toBeVisible();
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), { target: { value: "hello" } });
    await waitFor(() => expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled());
    const body = await submitAndReadBody();
    expect(body.host_type).toBe("managed");
    // No repos carried over → an empty workspaces list; workspace stays pinned
    // to explicit null under Beta's project_id (a managed create rejects a
    // default-filled path) — not Alpha's repo.
    expect(body.workspaces).toEqual([]);
    expect(body.workspace).toBeNull();
    expect(body.project_id).toBe("proj_beta");
    expect(body.sandbox_profile_id).toBe("large");
  });

  it("reseeds the SAME project after its stored defaults change (edited then re-opened)", async () => {
    const EDITED_REPO = "/Users/corey/projects/alpha-edited";
    // First open reads the original config.
    setProjectConfig({ host_id: "host_1", workspace: REPO });
    const { rerender } = renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("alpha"),
    );

    // User edits the project's defaults; the save seeds the fresh config into
    // the cache, so a re-open of the SAME project (`?project=Alpha` unchanged)
    // must pick up the new workspace rather than latch onto the settled seed.
    setProjectConfig({ host_id: "host_1", workspace: EDITED_REPO });
    rerender(<NewChatLandingScreen />);

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain(
        "alpha-edited",
      ),
    );
    const body = await submitAndReadBody();
    // The chip check above proves the edited workspace reseeded; being a
    // config-value again, the create omits it for default-fill.
    expect(body.project_id).toBe("proj_alpha");
    expect("workspace" in body).toBe(false);
  });

  it("keeps the configured workspace when the config host is offline (host falls back)", async () => {
    vi.mocked(useHosts).mockReturnValue({
      data: [host(), host({ host_id: "host_off", name: "sleepy", status: "offline" })],
    } as ReturnType<typeof useHosts>);
    setProjectConfig({ host_id: "host_off", workspace: "/somewhere" });
    renderLanding();

    const body = await submitAndReadBody();
    // The offline host falls back to the generic default, but the project's
    // workspace hint must not be displaced by the host's recent path (which
    // can belong to another project).
    expect(body.host_id).toBe("host_1");
    // The workspace hint held (still the config value) → omitted; the server
    // default-fills it. A displaced hint would ride as an explicit recent path.
    expect("workspace" in body).toBe(false);
  });

  // A repo with a main work tree plus one linked worktree. `git worktree list`
  // returns both for any path inside the repo, so the probe (keyed on the
  // recent-workspace path) and the post-redirect main query both resolve here.
  const MAIN_REPO = "/Users/corey/projects/gamma";
  const LINKED_WORKTREE = "/Users/corey/projects/gamma-worktrees/feature-x";
  const WORKTREE_LIST: HostWorktree[] = [
    {
      path: MAIN_REPO,
      branch: "main",
      is_main: true,
      detached: false,
    },
    {
      path: LINKED_WORKTREE,
      branch: "feature/x",
      is_main: false,
      detached: false,
    },
  ];

  function setWorktreeRepo(): void {
    vi.mocked(useHostWorktrees).mockImplementation((hostId, path) => {
      const inRepo = hostId === "host_1" && (path === MAIN_REPO || path === LINKED_WORKTREE);
      return {
        data: inRepo ? WORKTREE_LIST : ([] as HostWorktree[]),
        isPlaceholderData: false,
        isError: false,
      } as ReturnType<typeof useHostWorktrees>;
    });
  }

  it("forks fresh from the project default when the last-used workspace is a worktree", async () => {
    // The most-recent workspace is a linked worktree. Without the fork-fresh
    // redirect the composer would land in it (bind mode) and never apply the
    // project's default base branch. With a default set it must instead seed
    // the MAIN repo, auto-name a branch, and fork off that default.
    localStorage.setItem(RECENT_KEY, JSON.stringify({ host_1: [LINKED_WORKTREE] }));
    setWorktreeRepo();
    setProjectConfig({ host_id: "host_1", base_branch: "develop" });
    renderLanding();

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("gamma"),
    );
    const body = await submitAndReadBody();
    // Redirected to the main repo, not the linked worktree.
    expect(body.workspace).toBe(MAIN_REPO);
    const git = body.git as { branch_name: string; base_branch?: string; existing_worktree?: true };
    // A brand-new worktree (create, not a bind) forked off the project default.
    expect(git.branch_name).toMatch(/^worktree-[0-9a-f]{8}$/);
    expect(git.base_branch).toBe("develop");
    expect(git.existing_worktree).toBeUndefined();
  });

  it("keeps landing in the last-used worktree when the project has no default base branch", async () => {
    // No default base branch → the fork-fresh redirect stays off, preserving the
    // prior behavior: land directly in the recent worktree (git bind mode).
    localStorage.setItem(RECENT_KEY, JSON.stringify({ host_1: [LINKED_WORKTREE] }));
    setWorktreeRepo();
    setProjectConfig({ host_id: "host_1" });
    renderLanding();

    const workspaceTrigger = screen.getByTestId("new-chat-landing-workspace-chip");
    const worktreeTrigger = screen.getByTestId("new-chat-landing-branch-chip");
    await waitFor(() =>
      expect(workspaceTrigger).toHaveAccessibleName(`Working directory: ${LINKED_WORKTREE}`),
    );
    expect(workspaceTrigger).toHaveTextContent("gamma");
    expect(worktreeTrigger).toHaveTextContent("feature-x");
    expect(worktreeTrigger).toHaveAccessibleName("Existing worktree branch: feature/x");
    const body = await submitAndReadBody();
    // Bound straight to the worktree dir; the worktree's branch rides along and
    // no base branch is set (it's a bind, not a fork).
    expect(body.workspace).toBe(LINKED_WORKTREE);
    const git = body.git as { branch_name: string; base_branch?: string; existing_worktree?: true };
    expect(git.existing_worktree).toBe(true);
    expect(git.branch_name).toBe("feature/x");
    expect(git.base_branch).toBeUndefined();
  });

  it("does not fork-fresh when the project config supplies its own workspace", async () => {
    // The config seeds its own workspace (MAIN_REPO) even though a default base
    // branch is set and the recent path is a linked worktree. The fork-fresh
    // redirect must NOT hijack that into a worktree launch: the auto-seed is a
    // no-op on a non-empty field, so no branch is generated and the session
    // starts plainly in the configured directory.
    localStorage.setItem(RECENT_KEY, JSON.stringify({ host_1: [LINKED_WORKTREE] }));
    setWorktreeRepo();
    setProjectConfig({ host_id: "host_1", workspace: MAIN_REPO, base_branch: "develop" });
    renderLanding();

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("gamma"),
    );
    const body = await submitAndReadBody();
    // Config workspace held (chip check above) → omitted for default-fill.
    expect("workspace" in body).toBe(false);
    // Plain launch — no worktree fork was manufactured from the config workspace.
    expect(body.git).toBeUndefined();
  });

  it("retracts a config-opted-in worktree branch when the project config drops it (re-opened after edit)", async () => {
    // The composer stays mounted across a pencil re-open; a stored config that
    // opts in seeds a `worktree-xxxx` branch. If the user edits the project to
    // turn the worktree default off and re-opens, the previously-seeded branch
    // must be retracted rather than lingering (the seed effect only fills an
    // empty branch and never clears on its own).
    setProjectConfig({ host_id: "host_1", workspace: REPO, use_worktree: true });
    const { rerender } = renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("alpha"),
    );

    // Config now explicitly opts out; re-open the same project. The reseed clears
    // the composer, so the seed effect re-evaluates against the new (off) config
    // and the previously-seeded worktree branch must not come back.
    setProjectConfig({ host_id: "host_1", workspace: REPO, use_worktree: false });
    rerender(<NewChatLandingScreen />);

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("alpha"),
    );
    const body = await submitAndReadBody();
    // Config workspace held → omitted under Alpha's project_id for
    // default-fill; the retracted branch stays retracted.
    expect(body.project_id).toBe("proj_alpha");
    expect("workspace" in body).toBe(false);
    expect(body.git).toBeUndefined();
  });

  // ── Project default model ── the stored `model` seeds the composer's model
  // pick (→ create-body model_override) while the composer sits on the
  // project's configured agent. These pin the seed itself plus the two races
  // around it: an invalid stored id must behave as "no default", and an
  // async-arriving config must not clobber a pick the user already committed.
  const CLAUDE_AGENT_ID = "ag_claude";
  const HARNESS_OPTIONS_KEY = "omnigent:last-mode-by-harness";

  function setClaudeAgentAndModels(): void {
    vi.mocked(useAvailableAgents).mockReturnValue({
      data: [
        agent(),
        agent({
          id: CLAUDE_AGENT_ID,
          name: "claude-native-ui",
          display_name: "Claude Code",
          harness: "claude-native",
        }),
      ],
    } as ReturnType<typeof useAvailableAgents>);
    vi.mocked(useHostModelOptions).mockReturnValue({
      data: [
        { id: "opus", displayName: "Opus" },
        { id: "sonnet", displayName: "Sonnet" },
      ],
    } as ReturnType<typeof useHostModelOptions>);
  }

  it("seeds the create body's model_override from the project's stored default model", async () => {
    setClaudeAgentAndModels();
    setProjectConfig({ host_id: "host_1", agent_id: CLAUDE_AGENT_ID, model: "opus" });
    renderLanding();

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(
        /Claude Code/,
      ),
    );
    const body = await submitAndReadBody();
    // The waitFor above proves the configured agent is selected (an unchanged
    // config agent is omitted from the body for default-fill, so assert the
    // model_override contract that is the point of this test).
    expect(body.model_override).toBe("opus");
  });

  it("outranks the remembered per-harness pick with the project default", async () => {
    setClaudeAgentAndModels();
    localStorage.setItem(
      HARNESS_OPTIONS_KEY,
      JSON.stringify({ "claude-native": { model: "sonnet" } }),
    );
    setProjectConfig({ host_id: "host_1", agent_id: CLAUDE_AGENT_ID, model: "opus" });
    renderLanding();

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(
        /Claude Code/,
      ),
    );
    const body = await submitAndReadBody();
    expect(body.model_override).toBe("opus");
  });

  it("treats an invalid stored project model as no default (remembered pick still seeds)", async () => {
    // A retired/unknown id must not seed — and must not displace the user's
    // remembered pick, which stays the effective model.
    setClaudeAgentAndModels();
    localStorage.setItem(
      HARNESS_OPTIONS_KEY,
      JSON.stringify({ "claude-native": { model: "sonnet" } }),
    );
    setProjectConfig({ host_id: "host_1", agent_id: CLAUDE_AGENT_ID, model: "retired-model" });
    renderLanding();

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(
        /Claude Code/,
      ),
    );
    const body = await submitAndReadBody();
    expect(body.model_override).toBe("sonnet");
  });

  it("does not clobber a user's committed model pick when the project config arrives late", async () => {
    // The config's model can resolve (or refresh) after the composer is
    // interactive; a pick the user already committed via the config modal
    // must survive that async arrival.
    setClaudeAgentAndModels();
    setProjectConfig({ host_id: "host_1", agent_id: CLAUDE_AGENT_ID });
    const { rerender } = renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(
        /Claude Code/,
      ),
    );

    // Commit "Sonnet" through the agent-config modal (the user's explicit pick).
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-select"));
    fireEvent.click(screen.getByTestId(`new-chat-landing-agent-config-${CLAUDE_AGENT_ID}`));
    fireEvent.click(screen.getByRole("menuitemcheckbox", { name: "Sonnet" }));
    fireEvent.keyDown(screen.getByTestId("new-chat-landing-agent-models"), { key: "Escape" });

    // The project default (Opus) lands afterwards — it must not reseed.
    setProjectConfig({ host_id: "host_1", agent_id: CLAUDE_AGENT_ID, model: "opus" });
    rerender(<NewChatLandingScreen />);

    const body = await submitAndReadBody();
    expect(body.model_override).toBe("sonnet");
  });

  it("lets the project default win over a landing draft that restored Smart Routing on", async () => {
    // Cross-review edge (OMNI-5841 Polly note #1): a parked landing draft can
    // restore costControlMode="on". On the remount, the project default must
    // still win — the model-seed clears the restored routing before the
    // routing-seed effect early-returns for the valid pin — so the create pins
    // the model and does NOT also send routing (which would silently drop it).
    setClaudeAgentAndModels();
    setProjectConfig({ host_id: "host_1", agent_id: CLAUDE_AGENT_ID });
    const { unmount } = renderRoutingLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(
        /Claude Code/,
      ),
    );

    // Turn Smart Routing on via the config modal, then park the draft by
    // unmounting (submittedRef stays false → landingDraft keeps routing "on").
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-select"));
    fireEvent.click(screen.getByTestId(`new-chat-landing-agent-config-${CLAUDE_AGENT_ID}`));
    fireEvent.click(screen.getByRole("menuitemcheckbox", { name: "Smart Routing" }));
    fireEvent.keyDown(screen.getByTestId("new-chat-landing-agent-models"), { key: "Escape" });
    unmount();

    // Remount for the SAME project, now with a stored model default. The
    // restored routing draft must not shadow the pin.
    setProjectConfig({ host_id: "host_1", agent_id: CLAUDE_AGENT_ID, model: "opus" });
    renderRoutingLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(
        /Claude Code/,
      ),
    );

    const body = await submitAndReadBody();
    expect(body.model_override).toBe("opus");
    expect(body.cost_control_mode_override).not.toBe("on");
  });

  // ── Project default effort ── the stored `effort` seeds the composer's effort
  // pick (→ create-body reasoning_effort) on the project's configured agent,
  // validated against that harness's ladder like the model.
  function openAgentConfig(agentId: string): void {
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-select"));
    fireEvent.click(screen.getByTestId(`new-chat-landing-agent-config-${agentId}`));
  }

  function closeAgentConfig(): void {
    fireEvent.keyDown(screen.getByTestId("new-chat-landing-agent-models"), { key: "Escape" });
  }

  const CODEX_AGENT_ID = "ag_codex";
  const ladder = (...efforts: string[]) => efforts.map((reasoningEffort) => ({ reasoningEffort }));

  // Codex with a default model offering `defaultLadder` and a `gpt-mini` offering only low.
  function setCodexAgentAndModels(defaultLadder: string[]): void {
    vi.mocked(useAvailableAgents).mockReturnValue({
      data: [
        agent(),
        agent({
          id: CODEX_AGENT_ID,
          name: "codex-native-ui",
          display_name: "Codex",
          harness: "codex-native",
        }),
      ],
    } as ReturnType<typeof useAvailableAgents>);
    vi.mocked(useHostModelOptions).mockReturnValue({
      data: [
        {
          id: "gpt-5.5",
          displayName: "GPT-5.5",
          isDefault: true,
          supportedReasoningEfforts: ladder(...defaultLadder),
        },
        { id: "gpt-mini", displayName: "GPT mini", supportedReasoningEfforts: ladder("low") },
      ],
    } as ReturnType<typeof useHostModelOptions>);
  }

  async function waitForCodexAgent(): Promise<void> {
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(/Codex/),
    );
  }

  it("names the project's default custom agent ahead of its harness model", async () => {
    setCodexAgentAndModels(["low", "medium", "high"]);
    vi.mocked(useAvailableAgents).mockReturnValue({
      data: [
        agent(),
        agent({
          id: CODEX_AGENT_ID,
          name: "codex-native-ui",
          display_name: "Codex",
          harness: "codex-native",
        }),
        agent({
          id: "ag_reviewer",
          name: "reviewer",
          display_name: "Reviewer",
          harness: "codex-native",
          builtin: false,
        }),
      ],
    } as ReturnType<typeof useAvailableAgents>);
    setProjectConfig({ host_id: "host_1", agent_id: "ag_reviewer", model: "gpt-5.5" });
    renderLanding();

    const picker = screen.getByTestId("new-chat-landing-agent-select");
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-name-value")).toHaveTextContent("Reviewer"),
    );
    expect(screen.getByTestId("new-chat-landing-agent-model-value")).toHaveTextContent("GPT-5.5");
    fireEvent.focus(picker);
    const tooltip = await screen.findByTestId("new-chat-landing-agent-tooltip");
    expect(tooltip).toHaveTextContent("Agent: Reviewer");
    expect(tooltip).toHaveTextContent("Harness: Codex");
    fireEvent.blur(picker);

    // The bare Codex harness is still shown by its glyph and model alone.
    selectAgent(CODEX_AGENT_ID);
    await waitFor(() =>
      expect(screen.queryByTestId("new-chat-landing-agent-name-value")).not.toBeInTheDocument(),
    );
    expect(picker).toHaveAccessibleName(/^Codex, /);
  });

  async function waitForClaudeAgent(): Promise<void> {
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(
        /Claude Code/,
      ),
    );
  }

  it("seeds reasoning_effort from the project default, outranking the remembered effort", async () => {
    setClaudeAgentAndModels();
    localStorage.setItem(
      HARNESS_OPTIONS_KEY,
      JSON.stringify({ "claude-native": { effort: "low" } }),
    );
    setProjectConfig({ host_id: "host_1", agent_id: CLAUDE_AGENT_ID, effort: "high" });
    renderLanding();

    await waitForClaudeAgent();
    const body = await submitAndReadBody();
    expect(body.reasoning_effort).toBe("high");
  });

  it("treats a project effort outside the harness ladder as no default", async () => {
    setClaudeAgentAndModels();
    localStorage.setItem(
      HARNESS_OPTIONS_KEY,
      JSON.stringify({ "claude-native": { effort: "low" } }),
    );
    setProjectConfig({ host_id: "host_1", agent_id: CLAUDE_AGENT_ID, effort: "minimal" });
    renderLanding();

    await waitForClaudeAgent();
    const body = await submitAndReadBody();
    expect(body.reasoning_effort).toBe("low");
  });

  it("keeps a user's committed effort pick when the project config changes afterwards", async () => {
    setClaudeAgentAndModels();
    setProjectConfig({ host_id: "host_1", agent_id: CLAUDE_AGENT_ID });
    const { rerender } = renderLanding();
    await waitForClaudeAgent();

    openAgentConfig(CLAUDE_AGENT_ID);
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-effort-medium"));
    closeAgentConfig();

    setProjectConfig({ host_id: "host_1", agent_id: CLAUDE_AGENT_ID, effort: "max" });
    rerender(<NewChatLandingScreen />);

    const body = await submitAndReadBody();
    expect(body.reasoning_effort).toBe("medium");
  });

  it("lets a project effort without a model outrank remembered Smart Routing", async () => {
    setClaudeAgentAndModels();
    localStorage.setItem(
      HARNESS_OPTIONS_KEY,
      JSON.stringify({ "claude-native": { routing: "on", effort: "low" } }),
    );
    setProjectConfig({ host_id: "host_1", agent_id: CLAUDE_AGENT_ID, effort: "high" });
    renderRoutingLanding();

    await waitForClaudeAgent();
    const body = await submitAndReadBody();
    expect(body.reasoning_effort).toBe("high");
    expect(body.cost_control_mode_override).not.toBe("on");
  });

  it("keeps remembered Smart Routing off after an explicit effort pick over the project effort", async () => {
    setClaudeAgentAndModels();
    localStorage.setItem(
      HARNESS_OPTIONS_KEY,
      JSON.stringify({ "claude-native": { routing: "on", effort: "low" } }),
    );
    setProjectConfig({ host_id: "host_1", agent_id: CLAUDE_AGENT_ID, effort: "high" });
    renderRoutingLanding();
    await waitForClaudeAgent();

    openAgentConfig(CLAUDE_AGENT_ID);
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-effort-medium"));
    closeAgentConfig();

    const body = await submitAndReadBody();
    expect(body.reasoning_effort).toBe("medium");
    expect(body.cost_control_mode_override).not.toBe("on");
  });

  it("lets a project effort win over a landing draft that restored Smart Routing on", async () => {
    setClaudeAgentAndModels();
    setProjectConfig({ host_id: "host_1", agent_id: CLAUDE_AGENT_ID });
    const { unmount } = renderRoutingLanding();
    await waitForClaudeAgent();
    openAgentConfig(CLAUDE_AGENT_ID);
    fireEvent.click(screen.getByRole("menuitemcheckbox", { name: "Smart Routing" }));
    closeAgentConfig();
    unmount();

    setProjectConfig({ host_id: "host_1", agent_id: CLAUDE_AGENT_ID, effort: "high" });
    renderRoutingLanding();
    await waitForClaudeAgent();
    const body = await submitAndReadBody();
    expect(body.reasoning_effort).toBe("high");
    expect(body.cost_control_mode_override).not.toBe("on");
  });

  it.each([
    { pick: "Smart Routing", sent: { cost_control_mode_override: "on" } },
    { pick: "Sonnet", sent: { model_override: "sonnet" } },
  ])(
    "keeps an explicit $pick pick when a project effort arrives afterwards",
    async ({ pick, sent }) => {
      setClaudeAgentAndModels();
      setProjectConfig({ host_id: "host_1", agent_id: CLAUDE_AGENT_ID });
      const { rerender } = renderRoutingLanding();
      await waitForClaudeAgent();
      openAgentConfig(CLAUDE_AGENT_ID);
      fireEvent.click(screen.getByRole("menuitemcheckbox", { name: pick }));
      closeAgentConfig();

      setProjectConfig({ host_id: "host_1", agent_id: CLAUDE_AGENT_ID, effort: "high" });
      rerender(<NewChatLandingScreen />);

      const body = await submitAndReadBody();
      expect(body).toMatchObject(sent);
      expect(body.reasoning_effort).toBeUndefined();
    },
  );

  it("leaves the project effort off when the user switches to another agent", async () => {
    setClaudeAgentAndModels();
    setProjectConfig({ host_id: "host_1", agent_id: CLAUDE_AGENT_ID, effort: "high" });
    renderLanding();
    await waitForClaudeAgent();
    selectAgent("ag_hello");

    const body = await submitAndReadBody();
    expect(body.reasoning_effort).toBeUndefined();
  });

  it.each([
    { label: "the catalog default", model: undefined, sentModel: undefined, sentEffort: "xhigh" },
    { label: "a pinned model", model: "gpt-mini", sentModel: "gpt-mini", sentEffort: undefined },
  ])(
    "checks a Codex project effort against $label's ladder",
    async ({ model, sentModel, sentEffort }) => {
      setCodexAgentAndModels(["low", "medium", "high", "xhigh"]);
      setProjectConfig({
        host_id: "host_1",
        agent_id: CODEX_AGENT_ID,
        effort: "xhigh",
        ...(model ? { model } : {}),
      });
      renderLanding();
      await waitForCodexAgent();
      const body = await submitAndReadBody();
      expect(body.model_override).toBe(sentModel);
      expect(body.reasoning_effort).toBe(sentEffort);
    },
  );

  it.each([
    { routing: "off", sentModel: "gpt-mini", sentEffort: "low" },
    // Remembered routing drops the remembered model, so the default model's ladder applies.
    { routing: "on", sentModel: undefined, sentEffort: "xhigh" },
  ])(
    "checks a modelless Codex project effort against the seeded model (remembered routing $routing)",
    async ({ routing, sentModel, sentEffort }) => {
      setCodexAgentAndModels(["low", "high", "xhigh"]);
      localStorage.setItem(
        HARNESS_OPTIONS_KEY,
        JSON.stringify({ "codex-native": { routing, model: "gpt-mini", effort: "low" } }),
      );
      setProjectConfig({ host_id: "host_1", agent_id: CODEX_AGENT_ID, effort: "xhigh" });
      renderRoutingLanding();
      await waitForCodexAgent();
      const body = await submitAndReadBody();
      expect(body.cost_control_mode_override).not.toBe("on");
      expect(body.model_override).toBe(sentModel);
      expect(body.reasoning_effort).toBe(sentEffort);
    },
  );

  it("turns off a Smart Routing draft when the remembered Codex model runs instead", async () => {
    setCodexAgentAndModels(["low", "high", "xhigh"]);
    setProjectConfig({ host_id: "host_1", agent_id: CODEX_AGENT_ID });
    const { unmount } = renderRoutingLanding();
    await waitForCodexAgent();
    openAgentConfig(CODEX_AGENT_ID);
    fireEvent.click(screen.getByRole("menuitemcheckbox", { name: "Smart Routing" }));
    closeAgentConfig();
    unmount();

    // A later pick elsewhere remembered a model with routing off; the parked draft still says on.
    // That model can't run the project effort, so the seed pins the model, not the effort.
    localStorage.setItem(
      HARNESS_OPTIONS_KEY,
      JSON.stringify({ "codex-native": { routing: "off", model: "gpt-mini", effort: "low" } }),
    );
    setProjectConfig({ host_id: "host_1", agent_id: CODEX_AGENT_ID, effort: "xhigh" });
    renderRoutingLanding();
    await waitForCodexAgent();
    const body = await submitAndReadBody();
    expect(body.cost_control_mode_override).not.toBe("on");
    expect(body.model_override).toBe("gpt-mini");
    expect(body.reasoning_effort).toBe("low");
  });

  // ── Last start ── a project's composer reopens on how its last session
  // started, even after a later start elsewhere moved the app-global picks
  // (last agent, per-harness model + effort, most recent workspace).
  async function startAndLeave(): Promise<Record<string, unknown>> {
    const body = await submitAndReadBody();
    // Navigation is the create flow's last step.
    await waitFor(() => expect(navigateMock).toHaveBeenCalled());
    cleanup();
    navigateMock.mockReset();
    vi.mocked(authenticatedFetch).mockReset();
    return body;
  }

  function pickCodexModelAndEffort(model: string, effort: string): void {
    openAgentConfig(CODEX_AGENT_ID);
    fireEvent.click(screen.getByRole("menuitemcheckbox", { name: model }));
    fireEvent.click(screen.getByTestId(`new-chat-landing-agent-effort-${effort}`));
    closeAgentConfig();
  }

  it("reopens a project on its last start after a later start in another project", async () => {
    const BETA_REPO = "/Users/corey/projects/beta";
    setCodexAgentAndModels(["low", "medium", "high"]);
    vi.mocked(useProjectConfig).mockImplementation(
      (id) =>
        ({
          data: id === "proj_beta" ? { host_id: "host_1", workspace: BETA_REPO } : {},
          isLoading: false,
        }) as ReturnType<typeof useProjectConfig>,
    );
    // Codex's catalog default model runs unpinned (no model_override), so
    // remembering it means sending no model again.
    const expectAlphaStart = (body: Record<string, unknown>) => {
      expect(body).toMatchObject({
        agent_id: CODEX_AGENT_ID,
        reasoning_effort: "high",
        workspace: RECENT_WORKSPACE,
      });
      expect("model_override" in body).toBe(false);
    };

    renderLanding();
    selectAgent(CODEX_AGENT_ID);
    await waitForCodexAgent();
    pickCodexModelAndEffort("GPT-5.5", "high");
    expectAlphaStart(await startAndLeave());

    // Beta starts Codex on another model and effort, in Beta's own workspace.
    searchParams = new URLSearchParams("project=Beta");
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("beta"),
    );
    await waitForCodexAgent();
    pickCodexModelAndEffort("GPT mini", "low");
    expect(await startAndLeave()).toMatchObject({
      model_override: "gpt-mini",
      reasoning_effort: "low",
    });

    // Alpha stores no config, so its last start rides explicitly.
    searchParams = new URLSearchParams("project=Alpha");
    renderLanding();
    await waitForCodexAgent();
    expectAlphaStart(await submitAndReadBody());
  });

  function setClaudeAndCodexAgents(): void {
    setClaudeAgentAndModels();
    vi.mocked(useAvailableAgents).mockReturnValue({
      data: [
        agent(),
        agent({
          id: CLAUDE_AGENT_ID,
          name: "claude-native-ui",
          display_name: "Claude Code",
          harness: "claude-native",
        }),
        agent({ id: CODEX_AGENT_ID, name: "codex-native-ui", harness: "codex-native" }),
      ],
    } as ReturnType<typeof useAvailableAgents>);
  }

  // Smart Routing binds the Claude Code wrapper as its placeholder, so only the
  // saved harness pick tells it apart from a direct Claude Code start.
  it.each([
    { alpha: "Claude Code", beta: "Smart Routing" },
    { alpha: "Smart Routing", beta: "Claude Code" },
  ])("reopens Alpha on $alpha after Beta starts $beta", async ({ alpha, beta }) => {
    setClaudeAndCodexAgents();
    const pick = (choice: string) => {
      if (choice === "Smart Routing") {
        fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
        fireEvent.click(screen.getByTestId("new-chat-landing-harness-smart-routing"));
        return;
      }
      selectAgent(CLAUDE_AGENT_ID);
      openAgentConfig(CLAUDE_AGENT_ID);
      fireEvent.click(screen.getByRole("menuitemcheckbox", { name: "Sonnet" }));
      closeAgentConfig();
    };
    const expectStart = (body: Record<string, unknown>, choice: string) => {
      const routed = choice === "Smart Routing";
      expect(body.agent_id).toBe(CLAUDE_AGENT_ID);
      expect(body.harness_override).toBe(routed ? "auto" : undefined);
      expect(body.model_override).toBe(routed ? undefined : "sonnet");
    };

    renderRoutingLanding();
    pick(alpha);
    expectStart(await startAndLeave(), alpha);
    searchParams = new URLSearchParams("project=Beta");
    renderRoutingLanding();
    pick(beta);
    expectStart(await startAndLeave(), beta);

    searchParams = new URLSearchParams("project=Alpha");
    renderRoutingLanding();
    const trigger = screen.getByTestId("new-chat-landing-agent-select");
    await waitFor(() =>
      alpha === "Smart Routing"
        ? expect(trigger.textContent).toContain("Smart Routing")
        : expect(trigger).toHaveAccessibleName(/Claude Code/),
    );
    expectStart(await submitAndReadBody(), alpha);
  });

  it("reopens Alpha on its own permission mode after Beta starts with another", async () => {
    setClaudeAgentAndModels();
    const pickPermission = (value: string) => {
      fireEvent.pointerDown(screen.getByTestId("new-chat-landing-permission-chip"), { button: 0 });
      fireEvent.click(screen.getByTestId(`new-chat-landing-permission-option-${value}`));
    };
    renderLanding();
    selectAgent(CLAUDE_AGENT_ID);
    await waitForClaudeAgent();
    pickPermission("plan");
    await startAndLeave();
    searchParams = new URLSearchParams("project=Beta");
    renderLanding();
    await waitForClaudeAgent();
    pickPermission("acceptEdits");
    await startAndLeave();

    searchParams = new URLSearchParams("project=Alpha");
    renderLanding();
    await waitForClaudeAgent();
    expect((await submitAndReadBody()).terminal_launch_args).toEqual(["--permission-mode", "plan"]);
  });

  it("keeps a model picked during the visit over the last start's after switching agents", async () => {
    setClaudeAndCodexAgents();
    writeProjectLaunchDefaults(
      "proj_alpha",
      {
        agentId: CLAUDE_AGENT_ID,
        pickedHarness: null,
        harness: "claude-native",
        harnessOptions: { model: "opus" },
      },
      {},
    );
    renderLanding();
    await waitForClaudeAgent();
    openAgentConfig(CLAUDE_AGENT_ID);
    fireEvent.click(screen.getByRole("menuitemcheckbox", { name: "Sonnet" }));
    closeAgentConfig();
    selectAgent(CODEX_AGENT_ID);
    selectAgent(CLAUDE_AGENT_ID);

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(/Sonnet/),
    );
    expect((await submitAndReadBody()).model_override).toBe("sonnet");
  });

  it.each([
    { config: {}, name: "Other", sentAgentId: "ag_other" },
    // The configured agent is left to the server's default-fill.
    { config: { agent_id: "ag_hello" }, name: "Hello World", sentAgentId: undefined },
  ])(
    "falls back to $name when the last start's agent no longer exists",
    async ({ config, name, sentAgentId }) => {
      localStorage.setItem("omnigent:last-agent-id", "ag_other");
      writeProjectLaunchDefaults("proj_alpha", { agentId: "ag_gone", pickedHarness: null }, config);
      setProjectConfig(config);
      renderLanding();

      await waitFor(() =>
        expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(
          new RegExp(name),
        ),
      );
      expect((await submitAndReadBody()).agent_id).toBe(sentAgentId);
    },
  );

  it("drops a last start that a Project settings save clears while the composer is open", async () => {
    const config = { host_id: "host_1", workspace: REPO, agent_id: "ag_hello" };
    setProjectConfig(config);
    writeProjectLaunchDefaults(
      "proj_alpha",
      { agentId: "ag_other", pickedHarness: null, hostId: "host_1", workspace: RECENT_WORKSPACE },
      config,
    );
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("foo"),
    );

    act(() => clearProjectLaunchDefaults("proj_alpha"));
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("alpha"),
    );
    // Back on the stored settings, which the create leaves to the server.
    const body = await submitAndReadBody();
    expect("agent_id" in body).toBe(false);
    expect("workspace" in body).toBe(false);
  });

  it("lets project settings edited after the last start win", async () => {
    writeProjectLaunchDefaults(
      "proj_alpha",
      { agentId: "ag_other", hostId: "host_1", workspace: RECENT_WORKSPACE },
      {},
    );
    setProjectConfig({ host_id: "host_1", workspace: REPO, agent_id: "ag_hello" });
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("alpha"),
    );

    // Both slots hold the edited config's values, so the create leaves them
    // to the server's default-fill.
    const body = await submitAndReadBody();
    expect("agent_id" in body).toBe(false);
    expect("workspace" in body).toBe(false);
  });

  it("seeds a Pi-only project effort for a Pi agent", async () => {
    vi.mocked(useAvailableAgents).mockReturnValue({
      data: [
        agent(),
        agent({ id: "ag_pi", name: "pi-native-ui", display_name: "Pi", harness: "pi-native" }),
      ],
    } as ReturnType<typeof useAvailableAgents>);
    setProjectConfig({ host_id: "host_1", agent_id: "ag_pi", effort: "minimal" });
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(/Pi/),
    );
    expect((await submitAndReadBody()).reasoning_effort).toBe("minimal");
  });

  it("still seeds the recent workspace when the worktree probe errors", async () => {
    // A non-400 failure from /worktrees leaves the hook's data undefined for
    // good. The seed must fall back to the candidate as-is (treat the probe
    // error as "no redirect") rather than blocking on data that never arrives
    // and leaving the working directory blank forever.
    localStorage.setItem(RECENT_KEY, JSON.stringify({ host_1: [LINKED_WORKTREE] }));
    vi.mocked(useHostWorktrees).mockReturnValue({
      data: undefined,
      isPlaceholderData: false,
      isError: true,
    } as ReturnType<typeof useHostWorktrees>);
    setProjectConfig({ host_id: "host_1", base_branch: "develop" });
    renderLanding();

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain(
        "feature-x",
      ),
    );
    const body = await submitAndReadBody();
    // Seeded the recent path as-is; no redirect, no fabricated fork.
    expect(body.workspace).toBe(LINKED_WORKTREE);
    expect(body.git).toBeUndefined();
  });
});

// The user-global "always use a worktree" default (Settings › Git, stored in
// localStorage) makes new sessions in any git workspace start in a fresh
// worktree. Precedence: a project's explicit `use_worktree` (true OR false)
// wins; an unset project falls through to this global default. These cases pin
// the full global × project matrix.
const ALWAYS_WORKTREE_KEY = "omnigent:always-use-worktree";

describe("NewChatLandingScreen global always-use-worktree default", () => {
  // The compact header exposes the visible branch/request label separately
  // from its state-specific accessible description.
  function branchLabel(): string {
    return screen.getByTestId("new-chat-landing-branch-chip").textContent ?? "";
  }

  it("seeds a worktree in a plain (non-project) git workspace when the global default is on", async () => {
    // A plain visit with no project. The recent workspace is a git repo, so the
    // global default alone drives the worktree seed.
    searchParams = new URLSearchParams("");
    localStorage.setItem(RECENT_KEY, JSON.stringify({ host_1: [REPO] }));
    localStorage.setItem(ALWAYS_WORKTREE_KEY, "true");
    renderLanding();

    await waitFor(() => expect(branchLabel()).toMatch(/^worktree-[0-9a-f]{8}$/));
    const body = await submitAndReadBody();
    expect(body.workspace).toBe(REPO);
    expect((body.git as { branch_name: string }).branch_name).toMatch(/^worktree-[0-9a-f]{8}$/);
  });

  it("does NOT seed a worktree in a plain git workspace when the global default is off", async () => {
    searchParams = new URLSearchParams("");
    localStorage.setItem(RECENT_KEY, JSON.stringify({ host_1: [REPO] }));
    // Global default unset (off).
    renderLanding();

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("alpha"),
    );
    const body = await submitAndReadBody();
    expect(body.workspace).toBe(REPO);
    expect(body.git).toBeUndefined();
  });

  it("applies the global default to a project whose config leaves use_worktree unset", async () => {
    // Project config sets host/workspace but no worktree preference → falls
    // through to the global default (on).
    localStorage.setItem(ALWAYS_WORKTREE_KEY, "true");
    setProjectConfig({ host_id: "host_1", workspace: REPO });
    renderLanding();

    await waitFor(() => expect(branchLabel()).toMatch(/^worktree-[0-9a-f]{8}$/));
    const body = await submitAndReadBody();
    // Untouched config workspace → omitted under the project_id create; the
    // client-generated branch is always explicit.
    expect(body.project_id).toBe("proj_alpha");
    expect("workspace" in body).toBe(false);
    expect((body.git as { branch_name: string }).branch_name).toMatch(/^worktree-[0-9a-f]{8}$/);
  });

  it("lets a project's explicit opt-out win over the global default (global on, project false)", async () => {
    // A project that stored `use_worktree: false` overrides the global on — no
    // worktree despite the global default.
    localStorage.setItem(ALWAYS_WORKTREE_KEY, "true");
    setProjectConfig({ host_id: "host_1", workspace: REPO, use_worktree: false });
    renderLanding();

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("alpha"),
    );
    const body = await submitAndReadBody();
    // Untouched config workspace → omitted under the project_id create.
    expect(body.project_id).toBe("proj_alpha");
    expect("workspace" in body).toBe(false);
    expect(body.git).toBeUndefined();
  });

  it("lets a project's explicit opt-in win over the global default (global off, project true)", async () => {
    // Global default off, but a project that stored `use_worktree: true` still
    // gets a worktree.
    // Global default unset (off).
    setProjectConfig({ host_id: "host_1", workspace: REPO, use_worktree: true });
    renderLanding();

    await waitFor(() => expect(branchLabel()).toMatch(/^worktree-[0-9a-f]{8}$/));
    const body = await submitAndReadBody();
    // Untouched config workspace → omitted under the project_id create; the
    // client-generated branch is always explicit.
    expect(body.project_id).toBe("proj_alpha");
    expect("workspace" in body).toBe(false);
    expect((body.git as { branch_name: string }).branch_name).toMatch(/^worktree-[0-9a-f]{8}$/);
  });

  it("does not seed a worktree for a non-git workspace even when the global default is on", async () => {
    // The global default only applies to git repos — RECENT_WORKSPACE is not a
    // git repo (no is_main worktree), so nothing is seeded.
    searchParams = new URLSearchParams("");
    localStorage.setItem(ALWAYS_WORKTREE_KEY, "true");
    // RECENT_WORKSPACE (the default recent) is not the git REPO.
    renderLanding();

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).not.toBe(""),
    );
    const body = await submitAndReadBody();
    expect(body.workspace).toBe(RECENT_WORKSPACE);
    expect(body.git).toBeUndefined();
  });

  it("retracts a globally-seeded worktree branch after the default is turned off and the composer remounts", async () => {
    // The reported bug: the composer preserves its state across unmount (module-
    // scoped draft) — e.g. a trip to Settings to flip the toggle — and remounts
    // from it. A branch the global default auto-seeded must not survive once the
    // default is off; it should retract to a plain launch on the next mount.
    searchParams = new URLSearchParams("");
    localStorage.setItem(RECENT_KEY, JSON.stringify({ host_1: [REPO] }));
    localStorage.setItem(ALWAYS_WORKTREE_KEY, "true");

    const first = renderLanding();
    await waitFor(() => expect(branchLabel()).toMatch(/^worktree-[0-9a-f]{8}$/));

    // Leave the composer (draft preserved), turn the global default off, come
    // back. The remount reads the preserved `worktree-xxxx` branch, and the
    // retraction effect must clear it now that the default is off.
    first.unmount();
    localStorage.removeItem(ALWAYS_WORKTREE_KEY);
    renderLanding();

    await waitFor(() => expect(branchLabel()).toBe("None"));
    const body = await submitAndReadBody();
    expect(body.workspace).toBe(REPO);
    expect(body.git).toBeUndefined();
  });
});

describe("NewChatLandingScreen project repository prefill", () => {
  const repoUrl = "https://github.com/org/alpha-repo";

  /** Serve one profile for `provider`; the picker fetches on render, so call before rendering. */
  function serveProfile(provider: string): void {
    vi.mocked(fetchSandboxProfiles).mockResolvedValue({
      profiles: [
        {
          id: `${provider}-large`,
          name: `${provider} large`,
          provider,
          revision: "revision-1",
          description: "",
        },
      ],
      managed_providers: [provider],
      next_cursor: null,
    });
  }

  /** Pick the served profile, which enables submit for a sandbox create. */
  async function pickProfile(provider: string): Promise<void> {
    fireEvent.click(await screen.findByRole("button", { name: "Sandbox profile: Choose profile" }));
    fireEvent.click(screen.getByRole("option", { name: `${provider} large` }));
  }

  it("submits a sandbox project's saved repository and branch as its workspace", async () => {
    setProjectConfig({
      host_id: "__sandbox__",
      sandbox_provider: "modal",
      repository: { url: repoUrl, branch: "dev" },
    });
    serveProfile("modal");
    renderSandboxLanding();

    await waitFor(() => expect(screen.getByTestId("new-chat-landing-repo-chip")).toBeVisible());
    await pickProfile("modal");
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), { target: { value: "hello" } });
    await waitFor(() => expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled());
    const body = await submitAndReadBody();
    expect(body.host_type).toBe("managed");
    expect(body.workspaces).toEqual([`${repoUrl}#dev`]);
  });

  it("starts on the saved non-default provider when the server offers both", async () => {
    setProjectConfig({
      host_id: "__sandbox__",
      sandbox_provider: "daytona",
      repository: { url: repoUrl },
    });
    serveProfile("daytona");
    renderSandboxLanding(["modal", "daytona"]);

    await waitFor(() => expect(screen.getByTestId("new-chat-landing-repo-chip")).toBeVisible());
    await pickProfile("daytona");
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), { target: { value: "hello" } });
    await waitFor(() => expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled());
    const body = await submitAndReadBody();
    expect(body.sandbox_provider).toBe("daytona");
    expect(body.workspaces).toEqual([repoUrl]);
  });

  it("ignores a saved repository URL the picker rejects and leaves submit usable", async () => {
    setProjectConfig({
      host_id: "__sandbox__",
      repository: { url: "not a url" },
    });
    serveProfile("modal");
    renderSandboxLanding();

    await waitFor(() => expect(screen.getByTestId("new-chat-landing-repo-chip")).toBeVisible());
    await pickProfile("modal");
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), { target: { value: "hello" } });
    await waitFor(() => expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled());
    const body = await submitAndReadBody();
    expect(body.workspaces).toEqual([]);
  });

  it("ignores a legacy string repository and leaves the composer usable", async () => {
    setProjectConfig({
      host_id: "__sandbox__",
      repository: repoUrl,
    } as unknown as ProjectConfig);
    serveProfile("modal");
    renderSandboxLanding();

    await waitFor(() => expect(screen.getByTestId("new-chat-landing-repo-chip")).toBeVisible());
    await pickProfile("modal");
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), { target: { value: "hello" } });
    await waitFor(() => expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled());
    const body = await submitAndReadBody();
    expect(body.workspaces).toEqual([]);
  });
});

describe("NewChatLandingScreen project MCP default", () => {
  const MCP: Partial<ServerInfo> = { enabled_connections: ["mcp"] };

  beforeEach(() => {
    vi.mocked(registryRequest).mockReset();
    vi.mocked(registryRequest).mockResolvedValue({
      data: [
        { id: "tracker", title: "Tracker", connected: true },
        { id: "notes", title: "Notes", connected: true },
      ],
    });
  });

  async function openMcpPicker(): Promise<void> {
    fireEvent.click(await screen.findByTestId("new-chat-landing-mcp-registry-chip"));
    await screen.findByRole("switch", { name: "Tracker" });
  }

  function closeMcpPicker(): void {
    fireEvent.keyDown(document, { key: "Escape" });
  }

  it("starts from the project's default and carries a change into the project's next chat", async () => {
    writeLastMcpServices(["notes"]);
    const config = { mcp_registry_services: ["tracker"] };
    setProjectConfig(config);
    renderLanding(undefined, MCP);
    await openMcpPicker();
    await waitFor(() => expect(screen.getByRole("switch", { name: "Tracker" })).toBeChecked());
    expect(screen.getByRole("switch", { name: "Notes" })).not.toBeChecked();
    fireEvent.click(screen.getByRole("switch", { name: "Notes" }));
    await waitFor(() => expect(screen.getByRole("switch", { name: "Notes" })).toBeChecked());
    closeMcpPicker();

    const body = await submitAndReadBody();
    expect(body.mcp_registry_services).toEqual(["tracker", "notes"]);
    await waitFor(() =>
      expect(readProjectLaunchDefaults("proj_alpha", config)?.mcpRegistryServices).toEqual([
        "tracker",
        "notes",
      ]),
    );
  });

  it("keeps the remembered selection while the project has no MCP default", async () => {
    writeLastMcpServices(["tracker"]);
    renderLanding(undefined, MCP);
    await openMcpPicker();
    expect(screen.getByRole("switch", { name: "Tracker" })).toBeChecked();
    closeMcpPicker();
    expect((await submitAndReadBody()).mcp_registry_services).toEqual(["tracker"]);
  });

  it("starts from the project's last start over its saved default", async () => {
    writeLastMcpServices(["notes"]);
    const config = { mcp_registry_services: ["tracker"] };
    setProjectConfig(config);
    writeProjectLaunchDefaults("proj_alpha", { mcpRegistryServices: [] }, config);
    renderLanding(undefined, MCP);
    await openMcpPicker();
    await waitFor(() => expect(screen.getByRole("switch", { name: "Notes" })).not.toBeChecked());
    expect(screen.getByRole("switch", { name: "Tracker" })).not.toBeChecked();
    closeMcpPicker();
    expect("mcp_registry_services" in (await submitAndReadBody())).toBe(false);
    // A project default seeds the picker without becoming the browser-wide memory.
    expect(readLastMcpServices()).toEqual(["notes"]);
  });

  it("doesn't carry a project's default into another project through a parked draft", async () => {
    writeLastMcpServices(["notes"]);
    vi.mocked(useProjectConfig).mockImplementation(
      (id) =>
        ({
          data: id === "proj_alpha" ? { mcp_registry_services: ["tracker"] } : {},
          isLoading: false,
        }) as ReturnType<typeof useProjectConfig>,
    );
    const { unmount } = renderLanding(undefined, MCP);
    await openMcpPicker();
    await waitFor(() => expect(screen.getByRole("switch", { name: "Tracker" })).toBeChecked());
    closeMcpPicker();
    // Leaving parks the composer, Alpha's seeded selection included.
    unmount();

    searchParams = new URLSearchParams("project=Beta");
    renderLanding(undefined, MCP);
    await openMcpPicker();
    await waitFor(() => expect(screen.getByRole("switch", { name: "Notes" })).toBeChecked());
    expect(screen.getByRole("switch", { name: "Tracker" })).not.toBeChecked();
  });

  it("keeps a pick made while the next project's defaults load after an in-place switch", async () => {
    let betaLoading = true;
    vi.mocked(useProjectConfig).mockImplementation(
      (id) =>
        (id === "proj_beta"
          ? {
              data: betaLoading ? undefined : { mcp_registry_services: ["tracker"] },
              isLoading: betaLoading,
            }
          : { data: {}, isLoading: false }) as ReturnType<typeof useProjectConfig>,
    );
    const { rerender } = renderLanding(undefined, MCP);
    await screen.findByTestId("new-chat-landing-mcp-registry-chip");

    searchParams = new URLSearchParams("project=Beta");
    rerender(<NewChatLandingScreen />);
    await openMcpPicker();
    fireEvent.click(screen.getByRole("switch", { name: "Notes" }));
    await waitFor(() => expect(screen.getByRole("switch", { name: "Notes" })).toBeChecked());

    betaLoading = false;
    rerender(<NewChatLandingScreen />);
    await waitFor(() =>
      expect(vi.mocked(useProjectConfig).mock.results.at(-1)?.value.isLoading).toBe(false),
    );
    expect(screen.getByRole("switch", { name: "Notes" })).toBeChecked();
    expect(screen.getByRole("switch", { name: "Tracker" })).not.toBeChecked();
  });

  it("seeds the project's default on a visit that arrives with a linked prompt", async () => {
    let loading = true;
    vi.mocked(useProjectConfig).mockImplementation(
      () =>
        ({
          data: loading ? undefined : { mcp_registry_services: ["tracker"] },
          isLoading: loading,
        }) as ReturnType<typeof useProjectConfig>,
    );
    searchParams = new URLSearchParams("project=Alpha&prompt=hello");
    const { rerender } = renderLanding(undefined, MCP);
    await screen.findByTestId("new-chat-landing-mcp-registry-chip");
    loading = false;
    rerender(<NewChatLandingScreen />);
    await openMcpPicker();
    await waitFor(() => expect(screen.getByRole("switch", { name: "Tracker" })).toBeChecked());
  });

  it("reseeds the picker when another project's composer opens in place", async () => {
    writeLastMcpServices(["notes"]);
    vi.mocked(useProjectConfig).mockImplementation(
      (id) =>
        ({
          data: id === "proj_alpha" ? { mcp_registry_services: ["tracker"] } : {},
          isLoading: false,
        }) as ReturnType<typeof useProjectConfig>,
    );
    const { rerender } = renderLanding(undefined, MCP);
    await openMcpPicker();
    await waitFor(() => expect(screen.getByRole("switch", { name: "Tracker" })).toBeChecked());
    closeMcpPicker();

    // Beta has no default, so it starts from the remembered selection.
    searchParams = new URLSearchParams("project=Beta");
    rerender(<NewChatLandingScreen />);
    await openMcpPicker();
    await waitFor(() => expect(screen.getByRole("switch", { name: "Notes" })).toBeChecked());
    expect(screen.getByRole("switch", { name: "Tracker" })).not.toBeChecked();
  });
});
