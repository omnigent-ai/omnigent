import { landingDrafts } from "./landingDrafts";
import type * as WorkspacePickerModule from "./WorkspacePicker";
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
  moveConversationToProject,
  useProjectConfig,
  useProjects,
} from "@/hooks/useConversations";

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
vi.mock("@/lib/sessionHost", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionHostModule>()),
  setSessionHost: vi.fn(),
}));
import type * as UseConversationsModule from "@/hooks/useConversations";
import type * as HostWorktreesModule from "@/hooks/useHostWorktrees";
import type * as AgentLabelsModule from "@/lib/agentLabels";
import type * as ToastModule from "@/components/ui/toast";
import type * as SessionsApiModule from "@/lib/sessionsApi";
import type * as SessionHostModule from "@/lib/sessionHost";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { discardNestedSessionDraft, type NestedSessionDraft } from "@/lib/nestedSessionDrafts";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";

import { authenticatedFetch } from "@/lib/identity";
import { composerContextToLabels } from "@/lib/composerContextAdapters";
import { createBundledSession, getSessionSlim, launchRunner } from "@/lib/sessionsApi";
import { setSessionHost } from "@/lib/sessionHost";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import type { ServerInfo } from "@/lib/capabilities";
import type { Host } from "@/hooks/useHosts";
import { useHosts, useHostModelOptions } from "@/hooks/useHosts";
import type { AvailableAgent } from "@/hooks/useAvailableAgents";
import { useAvailableAgents } from "@/hooks/useAvailableAgents";
import type { ProjectConfig } from "@/lib/projectsApi";
import {
  readLastHostChoice,
  writeLastHostChoice,
  SANDBOX_HOST_CHOICE,
} from "@/lib/hostPreferences";
import {
  readProjectLaunchDefaults,
  writeProjectLaunchDefaults,
} from "@/lib/projectLaunchPreferences";
import { showToast } from "@/components/ui/toast";
import { useHostWorktrees } from "@/hooks/useHostWorktrees";
import type { HostWorktree } from "@/hooks/useHostWorktrees";
import { NewChatLandingScreen, resetLandingDraft } from "./NewChatDialog";
import { TooltipProvider } from "@/components/ui/tooltip";
import { setOmnigentHostConfig } from "@/lib/host";
import { readHarnessOptions, writeHarnessOption } from "@/lib/modePreferences";
import { nativeCodingAgentForHarness } from "@/lib/nativeCodingAgents";
import {
  CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY,
  nativePermissionOptions,
} from "@/lib/nativeHarnessModes";

// A project-driven visit (`?project=` resolved to a first-class project id)
// creates the session WITH `project_id`: the server files it atomically and
// default-fills config-seeded fields the composer omits. These tests pin the
// new request shape, the field-omission semantics, the skipped follow-up
const navigateMock = vi.fn();

const RECENT_KEY = "omnigent:recent-workspaces";
const RECENT_WORKSPACE = "/Users/corey/universe/src/foo";
const REPO = "/Users/corey/projects/alpha";
const EXISTING_WORKTREE = "/Users/corey/worktrees/alpha-feature";

const SOURCE_SESSION: Awaited<ReturnType<typeof getSessionSlim>> = {
  id: "source",
  title: "Coordinator",
  agentId: "ag_source",
  agentName: "source",
  permissionLevel: 4,
  parentSessionId: null,
  subAgentName: null,
  kind: "default",
  status: "idle",
  createdAt: 1,
  items: [],
  hostId: "host_1",
  workspace: REPO,
};

// Mutable so a test can choose a project-driven or plain visit.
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
vi.mock("@/components/ui/toast", async (importOriginal) => ({
  ...(await importOriginal<typeof ToastModule>()),
  showToast: vi.fn(),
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
// The file browser is heavy UI; a stub button stands in for a user selection —
// deliberately re-picking the config workspace through the modal commit path.
vi.mock("./WorkspacePicker", async (importOriginal) => ({
  ...(await importOriginal<typeof WorkspacePickerModule>()),
  isNavigablePath: () => false,
  WorkspacePicker: (props: { onSelect: (path: string) => void }) => (
    <button
      type="button"
      data-testid="test-workspace-select"
      onClick={() => props.onSelect(REPO)}
    />
  ),
}));
// Multipart-path plumbing: a fake bundle, a mocked multipart create + runner
// launch, and a CreateAgentDialog stub whose button commits a pending agent.
vi.mock("@/lib/agentBundle", () => ({
  buildAgentBundle: vi.fn(() => Promise.resolve(new File(["x"], "bundle.tar.gz"))),
}));
vi.mock("@/lib/sessionsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionsApiModule>()),
  createBundledSession: vi.fn(),
  getSessionSlim: vi.fn(),
  launchRunner: vi.fn(),
}));
vi.mock("./CreateAgentDialog", () => ({
  CreateAgentDialog: (props: { onCreate: (input: unknown) => void }) => (
    <button
      type="button"
      data-testid="test-create-pending"
      onClick={() => props.onCreate({ name: "pending-bot", instructions: "hi" })}
    />
  ),
}));
// The projects list + config drive `project_id` resolution; the move helper is
// mocked so the tests can assert it is (not) called without HTTP plumbing.
vi.mock("@/hooks/useConversations", async (importOriginal) => ({
  ...(await importOriginal<typeof UseConversationsModule>()),
  useProjects: vi.fn(),
  useProjectConfig: vi.fn(),
  moveConversationToProject: vi.fn(),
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

let projectListRevision = 0;
function setProjects(
  data: { id: string | null; name: string }[] | undefined,
  isLoading = false,
): void {
  vi.mocked(useProjects).mockReturnValue({
    data,
    isLoading,
    dataUpdatedAt: ++projectListRevision,
  } as ReturnType<typeof useProjects>);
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
  infoOverrides: Partial<ServerInfo> = {},
  landingProps: Parameters<typeof NewChatLandingScreen>[0] = {},
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } }),
): {
  rerender: (ui: ReactNode) => void;
  unmount: () => void;
  client: QueryClient;
} {
  const info = {
    accounts_enabled: false,
    single_user: false,
    login_url: null,
    needs_setup: false,
    databricks_features: false,
    managed_sandboxes_enabled: false,
    sandbox_provider: null,
    sharing_mode: "on",
    public_sharing_enabled: true,
    server_version: null,
    smart_routing_enabled: false,
    smart_routing_sources: { external: false, oss: false },
    features: { harness_install: false },
    harness_install_enabled: false,
    installable_harnesses: [],
    dictation_available: false,
    ...infoOverrides,
  } as ServerInfo;
  const fetch = vi.mocked(authenticatedFetch).getMockImplementation();
  vi.mocked(authenticatedFetch).mockImplementation((url, options) => {
    if (url === "/v1/info") return Promise.resolve(Response.json(info));
    return fetch ? fetch(url, options) : Promise.reject(new Error(`Unexpected request: ${url}`));
  });
  function Wrapper({ children }: { children: ReactNode }) {
    return (
      <QueryClientProvider client={client}>
        <CapabilitiesProvider info={info}>
          <TooltipProvider>{children}</TooltipProvider>
        </CapabilitiesProvider>
      </QueryClientProvider>
    );
  }
  const { rerender, unmount } = render(<NewChatLandingScreen {...landingProps} />, {
    wrapper: Wrapper,
  });
  return { rerender, unmount, client };
}

/** Open the picker and commit (select + close) an agent by clicking its row. */
function selectAgent(agentId: string): void {
  fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
  if (screen.queryByTestId(`new-chat-landing-agent-${agentId}`) == null) {
    fireEvent.click(screen.getByTestId("new-chat-landing-custom-agents"));
  }
  fireEvent.click(screen.getByTestId(`new-chat-landing-agent-${agentId}`));
  const row = screen.queryByTestId(`new-chat-landing-agent-${agentId}`);
  if (row) fireEvent.keyDown(row, { key: "Escape" });
}

async function submitAndReadBody(
  response: Record<string, unknown> = { id: "conv_new" },
): Promise<Record<string, unknown>> {
  const fetch = vi.mocked(authenticatedFetch).getMockImplementation()!;
  vi.mocked(authenticatedFetch).mockImplementation((url, options) =>
    url === "/v1/sessions" && options?.method === "POST"
      ? Promise.resolve(Response.json(response))
      : fetch(url, options),
  );
  fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
    target: { value: "hello" },
  });
  fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
  await waitFor(() =>
    expect(authenticatedFetch).toHaveBeenCalledWith(
      "/v1/sessions",
      expect.objectContaining({ method: "POST" }),
    ),
  );
  // Let the post-create bookkeeping (move / invalidations / navigation) run
  // before reading the body, so move-call assertions can't race the submit.
  await waitFor(() => expect(navigateMock).toHaveBeenCalled());
  const [, init] = vi
    .mocked(authenticatedFetch)
    .mock.calls.find(([url, options]) => url === "/v1/sessions" && options?.method === "POST")!;
  return JSON.parse(init!.body as string) as Record<string, unknown>;
}

beforeEach(() => {
  setOmnigentHostConfig({});
  vi.clearAllMocks();
  navigateMock.mockReset();
  vi.mocked(authenticatedFetch).mockReset();
  vi.mocked(moveConversationToProject).mockReset();
  vi.mocked(moveConversationToProject).mockResolvedValue({} as never);
  vi.mocked(showToast).mockReset();
  vi.mocked(createBundledSession).mockReset();
  vi.mocked(createBundledSession).mockResolvedValue({ id: "conv_new" });
  vi.mocked(getSessionSlim).mockReset();
  vi.mocked(getSessionSlim).mockResolvedValue(SOURCE_SESSION);
  vi.mocked(launchRunner).mockReset();
  vi.mocked(launchRunner).mockResolvedValue(undefined as never);
  searchParams = new URLSearchParams("project=Alpha");
  resetLandingDraft();
  localStorage.clear();
  localStorage.setItem(RECENT_KEY, JSON.stringify({ host_1: [RECENT_WORKSPACE] }));
  vi.mocked(useHosts).mockClear();
  vi.mocked(useHosts).mockReturnValue({ data: [host()] } as ReturnType<typeof useHosts>);
  vi.mocked(useAvailableAgents).mockReturnValue({
    data: [agent(), agent({ id: "ag_other", name: "other", display_name: "Other" })],
  } as ReturnType<typeof useAvailableAgents>);
  setRepoIsGit();
  setProjects([{ id: "proj_alpha", name: "Alpha" }]);
  setProjectConfig({});
});

afterEach(() => {
  cleanup();
  localStorage.clear();
});

describe("Add nested agent permission inheritance", () => {
  function permissionAgent(harness: string): AvailableAgent {
    const native = nativeCodingAgentForHarness(harness);
    return agent({
      id: `ag_${harness}`,
      name: native?.agentName ?? "genie",
      display_name: native?.displayName ?? "Genie",
      harness,
    });
  }

  function setPermissionSource(harness: string, mode: string): void {
    searchParams = new URLSearchParams("sibling=source");
    setProjects([]);
    const option = nativePermissionOptions(harness).find((entry) => entry.value === mode);
    const terminalLaunchArgs =
      harness === "claude-native"
        ? ["--permission-mode", mode]
        : option && "args" in option
          ? option.args
          : [];
    vi.mocked(getSessionSlim).mockResolvedValue({
      ...SOURCE_SESSION,
      harness,
      terminalLaunchArgs,
      labels:
        harness === "codex-native" && mode === "bypass"
          ? { [CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY]: "1" }
          : {},
    });
    vi.mocked(useAvailableAgents).mockReturnValue({
      data: [permissionAgent(harness)],
    } as ReturnType<typeof useAvailableAgents>);
  }

  function pickPermission(mode: string): void {
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-permission-chip"), { button: 0 });
    fireEvent.click(screen.getByTestId(`new-chat-landing-permission-option-${mode}`));
  }

  it.each([
    ["claude-native", "auto", "Auto", "plan"],
    ["claude-native", "plan", "Plan", "auto"],
    ["claude-native", "bypassPermissions", "Bypass permissions", "default"],
    ["codex-native", "bypass", "Bypass approvals & sandbox", "read-only"],
    ["codex-native", "full-access", "Full Access", "ask-for-approval"],
    ["codex-native", "approve-for-me", "Approve for me", "read-only"],
    ["cursor-native", "yolo", "Yolo", "plan"],
    ["antigravity-native", "skip", "Skip permissions", "default"],
    ["devin-native", "dangerous", "Dangerous", "normal"],
    ["genie", "approve-for-me", "Approve for me", "ask-for-approval"],
    ["genie", "full-access", "Full Access", "ask-for-approval"],
  ])(
    "previews %s %s without sending or remembering an untouched seed",
    async (harness, mode, label, remembered) => {
      setPermissionSource(harness, mode);
      writeHarnessOption(harness, { mode: remembered });
      renderLanding({ sibling_sessions: true });
      await waitFor(() =>
        expect(screen.getByTestId("new-chat-landing-permission-chip")).toHaveTextContent(label),
      );
      expect(readHarnessOptions(harness).mode).toBe(remembered);
      const body = await submitAndReadBody();
      expect(body.sibling_source_id).toBe("source");
      expect(body).not.toHaveProperty("terminal_launch_args");
      expect(body).not.toHaveProperty("permission_mode");
      expect(body.labels).not.toHaveProperty(CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY);
      expect(readHarnessOptions(harness).mode).toBe(remembered);
    },
  );

  it.each(["auto", "bypassPermissions"])(
    "sends an explicit Claude Manual override of %s",
    async (sourceMode) => {
      setPermissionSource("claude-native", sourceMode);
      renderLanding({ sibling_sessions: true });
      await screen.findByTestId("new-chat-landing-permission-chip");
      pickPermission("default");
      expect(screen.getByTestId("new-chat-landing-permission-chip")).toHaveTextContent("Manual");
      expect((await submitAndReadBody()).terminal_launch_args).toEqual([
        "--permission-mode",
        "default",
      ]);
      expect(readHarnessOptions("claude-native").mode).toBe("default");
    },
  );

  it.each([
    ["codex-native", "full-access", "default", []],
    ["codex-native", "bypass", "default", []],
    ["cursor-native", "yolo", "default", []],
    ["antigravity-native", "skip", "default", []],
    ["devin-native", "dangerous", "normal", []],
    ["genie", "approve-for-me", "full-access", ["--genie-permission-mode", "full-access"]],
  ] as const)(
    "sends an explicit %s default instead of inheriting %s",
    async (harness, sourceMode, mode, args) => {
      setPermissionSource(harness, sourceMode);
      renderLanding({ sibling_sessions: true });
      await screen.findByTestId("new-chat-landing-permission-chip");
      pickPermission(mode);
      const body = await submitAndReadBody();
      expect(body.terminal_launch_args).toEqual(args);
      expect(body).not.toHaveProperty("permission_mode");
      expect(body.labels).not.toHaveProperty(CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY);
      expect(readHarnessOptions(harness).mode).toBe(mode);
    },
  );

  it("uses only the typed field for an explicit non-default Genie override", async () => {
    setPermissionSource("genie", "full-access");
    renderLanding({ sibling_sessions: true });
    await screen.findByTestId("new-chat-landing-permission-chip");
    pickPermission("ask-for-approval");
    const body = await submitAndReadBody();
    expect(body.permission_mode).toBe("ask-for-approval");
    expect(body).not.toHaveProperty("terminal_launch_args");
    expect(readHarnessOptions("genie").mode).toBe("ask-for-approval");
  });

  it("sends the normal Codex bypass label for an explicit override", async () => {
    setPermissionSource("codex-native", "approve-for-me");
    renderLanding({ sibling_sessions: true });
    await screen.findByTestId("new-chat-landing-permission-chip");
    pickPermission("bypass");
    const body = await submitAndReadBody();
    expect(body.labels).toHaveProperty(CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY, "1");
    expect(body).not.toHaveProperty("terminal_launch_args");
    expect(readHarnessOptions("codex-native").mode).toBe("bypass");
  });

  it.each([
    ["auto", "Approve for me"],
    ["bypassPermissions", "Full Access"],
  ])(
    "maps Claude %s when switching to Codex without inheriting remembered preferences",
    async (sourceMode, label) => {
      setPermissionSource("claude-native", sourceMode);
      vi.mocked(useAvailableAgents).mockReturnValue({
        data: [permissionAgent("claude-native"), permissionAgent("codex-native")],
      } as ReturnType<typeof useAvailableAgents>);
      writeHarnessOption("codex-native", { mode: "read-only" });
      renderLanding({ sibling_sessions: true });
      await screen.findByTestId("new-chat-landing-permission-chip");
      selectAgent("ag_codex-native");
      await waitFor(() =>
        expect(screen.getByTestId("new-chat-landing-permission-chip")).toHaveTextContent(label),
      );
      const body = await submitAndReadBody();
      expect(body.agent_id).toBe("ag_codex-native");
      expect(body).not.toHaveProperty("terminal_launch_args");
      expect(body.labels).not.toHaveProperty(CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY);
      expect(readHarnessOptions("codex-native").mode).toBe("read-only");
    },
  );

  it.each([false, true])(
    "scopes explicit edits to their harness across switches (return=%s)",
    async (returnToClaude) => {
      setPermissionSource("claude-native", "auto");
      vi.mocked(useAvailableAgents).mockReturnValue({
        data: [permissionAgent("claude-native"), permissionAgent("codex-native")],
      } as ReturnType<typeof useAvailableAgents>);
      renderLanding({ sibling_sessions: true });
      await screen.findByTestId("new-chat-landing-permission-chip");
      pickPermission("plan");
      selectAgent("ag_codex-native");
      await waitFor(() =>
        expect(screen.getByTestId("new-chat-landing-permission-chip")).toHaveTextContent(
          "Approve for me",
        ),
      );
      if (returnToClaude) {
        selectAgent("ag_claude-native");
        await waitFor(() =>
          expect(screen.getByTestId("new-chat-landing-permission-chip")).toHaveTextContent("Plan"),
        );
      }
      const body = await submitAndReadBody();
      if (returnToClaude) expect(body.terminal_launch_args).toEqual(["--permission-mode", "plan"]);
      else expect(body).not.toHaveProperty("terminal_launch_args");
    },
  );

  it.each([false, true])(
    "preserves inherited versus explicitly overridden parked drafts (edited=%s)",
    async (edited) => {
      setPermissionSource("claude-native", "auto");
      writeHarnessOption("claude-native", { mode: "plan" });
      const { unmount } = renderLanding({ sibling_sessions: true });
      await waitFor(() =>
        expect(screen.getByTestId("new-chat-landing-permission-chip")).toHaveTextContent("Auto"),
      );
      if (edited) pickPermission("default");
      unmount();
      expect(landingDrafts.get("source")?.draft?.permissionModeEdited).toBe(edited);
      writeHarnessOption("claude-native", { mode: "dontAsk" });
      renderLanding({ sibling_sessions: true });
      await waitFor(() =>
        expect(screen.getByTestId("new-chat-landing-permission-chip")).toHaveTextContent(
          edited ? "Manual" : "Auto",
        ),
      );
      const body = await submitAndReadBody();
      if (edited) expect(body.terminal_launch_args).toEqual(["--permission-mode", "default"]);
      else expect(body).not.toHaveProperty("terminal_launch_args");
      expect(readHarnessOptions("claude-native").mode).toBe(edited ? "default" : "dontAsk");
    },
  );

  it("keeps remembered modes and launch args for a source whose mode is unknown", async () => {
    setPermissionSource("claude-native", "auto");
    vi.mocked(getSessionSlim).mockResolvedValue({ ...SOURCE_SESSION, harness: "claude-native" });
    writeHarnessOption("claude-native", { mode: "plan" });
    renderLanding({ sibling_sessions: true });
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-permission-chip")).toHaveTextContent("Plan"),
    );
    expect((await submitAndReadBody()).terminal_launch_args).toEqual(["--permission-mode", "plan"]);
    expect(readHarnessOptions("claude-native").mode).toBe("plan");
  });
});

describe("NewChatLandingScreen project-aware create (first-class project_id)", () => {
  it.each([false, true])(
    "reuses a retained project unless a refreshed list removes it (deleted=%s)",
    async (deleted) => {
      setProjects([]);
      setProjectConfig(undefined);
      const requests: { path: string; body: Record<string, unknown> }[] = [];
      let sessionAttempts = 0;
      let projectAttempts = 0;
      vi.mocked(authenticatedFetch).mockImplementation(async (url, options) => {
        const path = String(url);
        if (options?.method !== "POST") throw new Error(`Unexpected request: ${path}`);
        const body = JSON.parse(String(options.body)) as Record<string, unknown>;
        requests.push({ path, body });
        if (path === "/v1/projects") {
          projectAttempts += 1;
          return Response.json({
            id: projectAttempts === 1 ? "proj_new" : "proj_recreated",
            name: "Roadmap",
          });
        }
        if (path === "/v1/sessions") {
          sessionAttempts += 1;
          return sessionAttempts === 1
            ? Response.json({ error: { message: "Session unavailable" } }, { status: 500 })
            : Response.json({ id: "conv_new" });
        }
        throw new Error(`Unexpected request: ${path}`);
      });
      const { unmount } = renderLanding(
        { features: { factory: false } },
        { projectName: "Roadmap" },
      );
      fireEvent.change(await screen.findByTestId("new-chat-landing-input"), {
        target: { value: "Plan the release" },
      });
      await waitFor(() => expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled());
      fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
      await waitFor(() =>
        expect(requests.map(({ path }) => path)).toEqual(["/v1/projects", "/v1/sessions"]),
      );
      await waitFor(() => expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled());
      unmount();
      if (deleted) setProjects([]);
      renderLanding({ features: { factory: false } }, { projectName: "Roadmap" });
      await waitFor(() => expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled());
      fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
      await waitFor(() => expect(sessionAttempts).toBe(2));
      await waitFor(() => expect(navigateMock).toHaveBeenCalled());
      expect(requests.map(({ path }) => path)).toEqual([
        "/v1/projects",
        "/v1/sessions",
        ...(deleted ? ["/v1/projects"] : []),
        "/v1/sessions",
      ]);
      expect(projectAttempts).toBe(deleted ? 2 : 1);
      expect(requests[0].body).toEqual({ name: "Roadmap" });
      const sessions = requests.filter(({ path }) => path === "/v1/sessions");
      for (const [index, { body }] of sessions.entries()) {
        expect(body.project_id).toBe(deleted && index === 1 ? "proj_recreated" : "proj_new");
        expect(body.labels ?? {}).not.toHaveProperty("omni_project");
      }
      expect(landingDrafts.get(null)?.createdProject).toBeUndefined();
    },
  );

  it("clears a retained project when the composer switches to another name", async () => {
    landingDrafts.set(null, {
      draft: null,
      revision: 0,
      createdProject: { id: "old", name: "Other", projectsUpdatedAt: 0 },
    });
    renderLanding();
    await waitFor(() => expect(landingDrafts.get(null)?.createdProject).toBeUndefined());
  });

  it("shows the project's create error when a conflict has no matching project", async () => {
    setProjects([]);
    setProjectConfig(undefined);
    vi.mocked(authenticatedFetch).mockImplementation(async (url, options) => {
      if (url === "/v1/projects" && options?.method === "POST")
        return Response.json(
          { error: { message: "A project with that name already exists" } },
          { status: 409 },
        );
      if (url === "/v1/projects") return Response.json({ data: [] });
      throw new Error(`Unexpected request: ${url}`);
    });
    renderLanding({}, { projectName: "Roadmap" });
    fireEvent.change(await screen.findByTestId("new-chat-landing-input"), {
      target: { value: "Plan the release" },
    });
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    expect(await screen.findByTestId("new-chat-landing-error")).toHaveTextContent(
      "A project with that name already exists",
    );
    expect(screen.getByTestId("new-chat-landing-error")).not.toHaveTextContent(
      "Couldn't reach the server",
    );
    expect(
      vi
        .mocked(authenticatedFetch)
        .mock.calls.filter(([url]) => url === "/v1/projects")
        .map(([, options]) => options?.method ?? "GET"),
    ).toEqual(["POST", "GET"]);
    expect(vi.mocked(authenticatedFetch).mock.calls.some(([url]) => url === "/v1/sessions")).toBe(
      false,
    );
    expect(navigateMock).not.toHaveBeenCalled();
  });

  it("creates the session in an existing project after a create conflict", async () => {
    setProjects([]);
    setProjectConfig(undefined);
    vi.mocked(authenticatedFetch).mockImplementation(async (url, options) => {
      if (url === "/v1/projects" && options?.method === "POST")
        return Response.json({ error: { message: "Project already exists" } }, { status: 409 });
      if (url === "/v1/projects")
        return Response.json({ data: [{ id: "proj_existing", name: "Roadmap" }] });
      throw new Error(`Unexpected request: ${url}`);
    });
    renderLanding({}, { projectName: "Roadmap" });
    const body = await submitAndReadBody();
    expect(body.project_id).toBe("proj_existing");
    expect(body.labels ?? {}).not.toHaveProperty("omni_project");
    expect(
      vi
        .mocked(authenticatedFetch)
        .mock.calls.filter(([url]) => url === "/v1/projects" || url === "/v1/sessions")
        .map(([url, options]) => [url, options?.method ?? "GET"]),
    ).toEqual([
      ["/v1/projects", "POST"],
      ["/v1/projects", "GET"],
      ["/v1/sessions", "POST"],
    ]);
  });

  it("sends project_id and omits config-seeded agent_id + workspace when nothing was overridden", async () => {
    setProjectConfig({ host_id: "host_1", workspace: REPO, agent_id: "ag_other" });
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("alpha"),
    );

    const body = await submitAndReadBody();
    expect(body.project_id).toBe("proj_alpha");
    // Config-seeded and untouched: the server default-fills these from the
    // project config, so the request omits them entirely.
    expect("agent_id" in body).toBe(false);
    expect("workspace" in body).toBe(false);
    // The host is not part of the omission contract — still sent explicitly.
    expect(body.host_id).toBe("host_1");
    expect((body.labels as Record<string, string> | undefined)?.omni_project).toBeUndefined();
  });

  it("sends an explicit agent_id alongside project_id when the user picks a different agent", async () => {
    setProjectConfig({ host_id: "host_1", workspace: REPO, agent_id: "ag_other" });
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select").textContent).toContain("Other"),
    );
    selectAgent("ag_hello");

    const body = await submitAndReadBody();
    expect(body.project_id).toBe("proj_alpha");
    // The explicit pick is authoritative — sent so the server can warn on a
    // mismatch instead of silently default-filling the config agent.
    expect(body.agent_id).toBe("ag_hello");
    // The workspace stayed config-seeded, so it remains omitted.
    expect("workspace" in body).toBe(false);
  });

  it("sends a seed from the project's last start explicitly, not for config default-fill", async () => {
    // The server fills an omitted slot from the stored config, which doesn't
    // know about the last start this browser remembers.
    const config = { host_id: "host_1", workspace: REPO, agent_id: "ag_other" };
    setProjectConfig(config);
    writeProjectLaunchDefaults(
      "proj_alpha",
      { agentId: "ag_hello", hostId: "host_1", workspace: RECENT_WORKSPACE },
      config,
    );
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("foo"),
    );

    const body = await submitAndReadBody();
    expect(body.project_id).toBe("proj_alpha");
    expect(body.agent_id).toBe("ag_hello");
    expect(body.workspace).toBe(RECENT_WORKSPACE);
  });

  it("keeps a non-project visit explicit and adds only the create token label", async () => {
    searchParams = new URLSearchParams("");
    localStorage.setItem("omnigent:last-agent-id", "ag_hello");
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("foo"),
    );

    const body = await submitAndReadBody();
    expect(Object.keys(body).sort()).toEqual(["agent_id", "host_id", "labels", "workspace"]);
    expect(body.agent_id).toBe("ag_hello");
    expect(body.host_id).toBe("host_1");
    expect(body.workspace).toBe(RECENT_WORKSPACE);
    expect(body.labels).toEqual({
      "omnigent.client_create_token": expect.stringMatching(/^[0-9a-f]{32}$/),
      ...composerContextToLabels({
        workingDirectory: { kind: "selected", path: RECENT_WORKSPACE },
        worktree: { kind: "none" },
      }),
    });
  });

  it("skips the post-create move when project_id was sent (atomic server-side filing)", async () => {
    setProjectConfig({ host_id: "host_1", workspace: REPO, agent_id: "ag_other" });
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("alpha"),
    );

    const body = await submitAndReadBody();
    expect(body.project_id).toBe("proj_alpha");
    expect(vi.mocked(moveConversationToProject)).not.toHaveBeenCalled();
  });

  it("sends agent_id when the user explicitly re-picks the config agent", async () => {
    // Distinguishable only with source tracking: the picked value EQUALS the
    // config value, but the pick is the user's own — it must ride explicitly
    // so a server-side config change can't silently substitute another agent.
    setProjectConfig({ host_id: "host_1", workspace: REPO, agent_id: "ag_other" });
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select").textContent).toContain("Other"),
    );
    selectAgent("ag_other");

    const body = await submitAndReadBody();
    expect(body.project_id).toBe("proj_alpha");
    expect(body.agent_id).toBe("ag_other");
    // The workspace was never touched — still omitted.
    expect("workspace" in body).toBe(false);
  });

  it("sends workspace when the user explicitly browses to it, even the config path", async () => {
    setProjectConfig({ host_id: "host_1", workspace: REPO, agent_id: "ag_other" });
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("alpha"),
    );
    // Open the working-directory popover, launch the modal, and select the
    // config path — an explicit choice of the exact value the config seeded.
    fireEvent.click(screen.getByTestId("new-chat-landing-workspace-chip"));
    fireEvent.click(screen.getByTestId("new-chat-landing-workspace-open-folder"));
    fireEvent.click(await screen.findByTestId("test-workspace-select"));

    const body = await submitAndReadBody();
    expect(body.project_id).toBe("proj_alpha");
    expect(body.workspace).toBe(REPO);
    // The agent was never touched — still omitted.
    expect("agent_id" in body).toBe(false);
  });

  it("sends workspace when the user explicitly selects a recent path", async () => {
    setProjectConfig({ host_id: "host_1", workspace: REPO, agent_id: "ag_other" });
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("alpha"),
    );

    fireEvent.click(screen.getByTestId("new-chat-landing-workspace-chip"));
    fireEvent.click(screen.getByTestId("recent-workspace-select-0"));

    const body = await submitAndReadBody();
    expect(body.project_id).toBe("proj_alpha");
    expect(body.workspace).toBe(RECENT_WORKSPACE);
    expect("agent_id" in body).toBe(false);
  });

  it("sends workspace when the user explicitly selects an existing worktree", async () => {
    setProjectConfig({ host_id: "host_1", workspace: REPO, agent_id: "ag_other" });
    vi.mocked(useHostWorktrees).mockImplementation(
      (hostId, path) =>
        ({
          data:
            hostId === "host_1" && path === REPO
              ? ([
                  {
                    path: REPO,
                    branch: "main",
                    is_main: true,
                    detached: false,
                  },
                  {
                    path: EXISTING_WORKTREE,
                    branch: "feature/alpha",
                    is_main: false,
                    detached: false,
                  },
                ] as HostWorktree[])
              : ([] as HostWorktree[]),
          isError: false,
        }) as unknown as ReturnType<typeof useHostWorktrees>,
    );
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("alpha"),
    );

    fireEvent.click(screen.getByTestId("new-chat-landing-branch-chip"));
    fireEvent.click(screen.getByRole("radio", { name: "Use worktree alpha-feature" }));

    const body = await submitAndReadBody();
    expect(body.project_id).toBe("proj_alpha");
    expect(body.workspace).toBe(EXISTING_WORKTREE);
    expect("agent_id" in body).toBe(false);
  });

  it("pins workspace and git to explicit null on a sandbox create under a project", async () => {
    // Absent fields are default-filled from the project config, and a managed
    // create rejects a path workspace / git block — the explicit nulls keep
    // the server from filling them in.
    const config = { host_id: "host_1", workspace: REPO, agent_id: "ag_other" };
    setProjectConfig(config);
    renderLanding({ managed_sandboxes_enabled: true, request_managed_sandbox_host_id: true });
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("alpha"),
    );
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-sandbox-option"));

    const body = await submitAndReadBody();
    expect(body.project_id).toBe("proj_alpha");
    expect(body.host_type).toBe("managed");
    expect("workspace" in body).toBe(true);
    expect(body.workspace).toBeNull();
    expect("git" in body).toBe(true);
    expect(body.git).toBeNull();
    expect(body.host_id).toMatch(/^[0-9a-f]{32}$/);
    // The untouched config agent is still omitted for default-fill.
    expect("agent_id" in body).toBe(false);
    // The sandbox, not the config host, is remembered for the next session.
    expect(readProjectLaunchDefaults("proj_alpha", config)).toEqual({
      agentId: "ag_other",
      pickedHarness: null,
      hostId: SANDBOX_HOST_CHOICE,
    });
  });

  it("carries project_id and the omission rules through the multipart (bundled) path", async () => {
    const config = { host_id: "host_1", workspace: REPO, agent_id: "ag_other" };
    setProjectConfig(config);
    vi.mocked(createBundledSession).mockResolvedValue({ id: "conv_new", agentId: "ag_pending" });
    renderLanding({ session_bundle_workspaces: true });
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("alpha"),
    );
    // Commit a pending custom agent (via the stubbed dialog), then submit.
    fireEvent.click(screen.getByTestId("test-create-pending"));
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "hello" },
    });
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await waitFor(() => expect(vi.mocked(createBundledSession)).toHaveBeenCalled());
    await waitFor(() => expect(navigateMock).toHaveBeenCalled());

    // Atomic filing rides in the metadata part; the config-seeded workspace
    // is omitted from the launch fields but preserved in composer context.
    const [, metadata] = vi.mocked(createBundledSession).mock.calls[0];
    expect(metadata).toEqual({
      project_id: "proj_alpha",
      labels: composerContextToLabels({
        workingDirectory: { kind: "selected", path: REPO },
        worktree: { kind: "none" },
      }),
    });
    // The runner still launches with the explicit client-side workspace.
    expect(vi.mocked(launchRunner)).toHaveBeenCalledWith("host_1", "conv_new", REPO, undefined);
    expect(vi.mocked(moveConversationToProject)).not.toHaveBeenCalled();
    // The session-scoped agent the create registered is the start's agent.
    expect(readProjectLaunchDefaults("proj_alpha", config)).toEqual({
      agentId: "ag_pending",
      pickedHarness: null,
      hostId: "host_1",
      workspace: REPO,
    });
  });

  it("sends a client-chosen host_id and routes the session by it on a managed bundled create", async () => {
    vi.mocked(setSessionHost).mockClear();
    vi.mocked(createBundledSession).mockResolvedValue({ id: "conv_new", agentId: "ag_pending" });
    renderLanding({
      managed_sandboxes_enabled: true,
      request_managed_sandbox_host_id: true,
      session_bundle_workspaces: true,
    });
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-sandbox-option"));
    fireEvent.click(screen.getByTestId("test-create-pending"));
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "hello" },
    });
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await waitFor(() => expect(vi.mocked(createBundledSession)).toHaveBeenCalled());
    await waitFor(() => expect(navigateMock).toHaveBeenCalled());

    const metadata = vi.mocked(createBundledSession).mock.calls[0][1] ?? {};
    expect(metadata).toMatchObject({ host_type: "managed" });
    expect(metadata.host_id).toMatch(/^[0-9a-f]{32}$/);
    expect(setSessionHost).toHaveBeenCalledWith("conv_new", metadata.host_id);
  });

  it.each([
    { target: "a connected host", sandbox: false },
    { target: "a durable sandbox", sandbox: true },
  ])(
    "delivers a pending custom agent's first message from the project home on $target",
    async ({ sandbox }) => {
      setProjectConfig({ host_id: "host_1", workspace: REPO });
      vi.mocked(createBundledSession).mockResolvedValue({ id: "conv_new", agentId: "ag_pending" });
      searchParams = new URLSearchParams();
      const onSessionStarted = vi.fn();
      renderLanding(
        {
          session_bundle_workspaces: true,
          managed_sandboxes_enabled: sandbox,
          durable_initial_input: sandbox,
        },
        { projectName: "Alpha", onSessionStarted },
      );
      await waitFor(() =>
        expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain(
          "alpha",
        ),
      );
      if (sandbox) {
        fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
        fireEvent.click(screen.getByTestId("new-chat-landing-sandbox-option"));
      }
      fireEvent.click(screen.getByTestId("test-create-pending"));
      fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
        target: { value: "hello" },
      });
      fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
      await waitFor(() => expect(onSessionStarted).toHaveBeenCalled());

      const { setPendingInitialPrompt } = await import("@/store/chatStore");
      if (sandbox) {
        // The server delivers it once, so the board stays in view.
        expect(setPendingInitialPrompt).not.toHaveBeenCalled();
        expect(navigateMock).not.toHaveBeenCalled();
      } else {
        expect(setPendingInitialPrompt).toHaveBeenCalledWith(
          "conv_new",
          expect.objectContaining({ text: "hello" }),
        );
        expect(navigateMock).toHaveBeenCalledWith("/c/conv_new");
      }
    },
  );
});

describe("NewChatLandingScreen nested agent creation", () => {
  it.each(["", "Nested task"])(
    "resumes nested drafts across navigation and deletes only the chosen draft: %s",
    async (nestedText) => {
      const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      vi.mocked(getSessionSlim).mockImplementation(async (id) => ({ ...SOURCE_SESSION, id }));
      const drafts = [
        { source: null, text: "Standalone task", file: "standalone.txt" },
        { source: "first", text: nestedText, file: nestedText ? "first.txt" : null },
        { source: "second", text: "Another nested task", file: "second.txt" },
      ];
      for (const draft of drafts) {
        searchParams = new URLSearchParams(draft.source ? `sibling=${draft.source}` : "");
        renderLanding({ sibling_sessions: true }, {}, client);
        // oxlint-disable-next-line no-await-in-loop -- Each visit must unmount before the next.
        const input = await screen.findByTestId("new-chat-landing-input");
        expect(input).toHaveValue("");
        fireEvent.change(input, { target: { value: draft.text } });
        if (draft.file) {
          fireEvent.change(screen.getByTestId("new-chat-landing-file-input"), {
            target: { files: [new File(["notes"], draft.file, { type: "text/plain" })] },
          });
        }
        cleanup();
      }
      const parkedDrafts = client.getQueryData<NestedSessionDraft[]>(["nested-session-drafts"])!;
      expect(parkedDrafts.map((draft) => draft.source.id)).toEqual(["first", "second"]);
      for (const draft of drafts) {
        searchParams = new URLSearchParams(draft.source ? `sibling=${draft.source}` : "");
        renderLanding({ sibling_sessions: true }, {}, client);
        // oxlint-disable-next-line no-await-in-loop -- Each visit must unmount before the next.
        expect(await screen.findByTestId("new-chat-landing-input")).toHaveValue(draft.text);
        for (const other of drafts) {
          if (!other.file) continue;
          expect(screen.queryByText(other.file) !== null).toBe(other === draft);
        }
        cleanup();
      }
      expect(client.getQueryData(["nested-session-drafts"])).toEqual(parkedDrafts);

      searchParams = new URLSearchParams("sibling=first");
      renderLanding({ sibling_sessions: true }, {}, client);
      expect(await screen.findByTestId("new-chat-landing-input")).toHaveValue(nestedText);
      act(() => {
        discardNestedSessionDraft(client, parkedDrafts[0].key);
      });
      cleanup();
      expect(client.getQueryData(["nested-session-drafts"])).toEqual([parkedDrafts[1]]);
      renderLanding({ sibling_sessions: true }, {}, client);
      expect(await screen.findByTestId("new-chat-landing-input")).toHaveValue("");
      expect(screen.queryByText("first.txt")).toBeNull();
      expect(client.getQueryData<NestedSessionDraft[]>(["nested-session-drafts"])?.[1].id).not.toBe(
        parkedDrafts[0].id,
      );
    },
  );

  it("keeps the ordinary host preference when explicitly selecting the source sandbox", async () => {
    const regular = host({ host_id: "regular", name: "Regular host" });
    const sandbox = host({ sandbox_provider: "modal" });
    vi.mocked(useHosts).mockImplementation(
      (options) =>
        ({
          data: options?.sourceHostId ? [regular, sandbox] : [regular],
        }) as ReturnType<typeof useHosts>,
    );
    writeLastHostChoice("regular");
    localStorage.setItem(RECENT_KEY, JSON.stringify({ regular: [RECENT_WORKSPACE] }));
    searchParams = new URLSearchParams("sibling=source");
    renderLanding({ sibling_sessions: true });
    await screen.findByRole("heading", { name: "Add nested agent" });
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    fireEvent.click(await screen.findByTestId("new-chat-landing-host-host_1"));
    expect(readLastHostChoice()).toBe("regular");
    cleanup();
    resetLandingDraft();
    searchParams = new URLSearchParams();
    renderLanding({ sibling_sessions: true });
    expect(await submitAndReadBody()).toMatchObject({ host_id: "regular" });
  });

  it("waits for the source, resets on source changes, and refuses an unavailable host", async () => {
    const source = SOURCE_SESSION;
    let resolveSource!: (session: typeof source) => void;
    vi.mocked(getSessionSlim).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveSource = resolve;
        }),
    );
    searchParams = new URLSearchParams("sibling=source");
    const { rerender } = renderLanding({ sibling_sessions: true });
    expect(screen.getByRole("status")).toHaveTextContent("Loading source session");
    expect(screen.queryByTestId("new-chat-landing-submit")).toBeNull();
    await waitFor(() => expect(resolveSource).toBeDefined());
    resolveSource(source);
    await screen.findByRole("heading", { name: "Add nested agent" });
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "For the first session only" },
    });
    vi.mocked(getSessionSlim).mockResolvedValue({ ...source, id: "other", hostId: "offline" });
    searchParams = new URLSearchParams("sibling=other");
    rerender(<NewChatLandingScreen />);
    await screen.findByRole("heading", { name: "Add nested agent" });
    expect(screen.getByTestId("new-chat-landing-input")).toHaveValue("");
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "Cannot start on a missing host" },
    });
    expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled();
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-submit").parentElement!);
    expect(screen.getByTestId("new-chat-landing-submit-error-tooltip")).toHaveTextContent(
      "Selected host is unavailable",
    );
    expect(createBundledSession).not.toHaveBeenCalled();
    expect(useHosts).toHaveBeenCalledWith({ refetchOnFocus: true, sourceHostId: "offline" });
  });

  it.each([false, true])(
    "submits the clicked source for JSON and uploaded agents (bundle=%s)",
    async (bundled) => {
      // jsdom's default user agent names the OS running the tests; pin one the label maps.
      const userAgent = vi
        .spyOn(navigator, "userAgent", "get")
        .mockReturnValue("Mozilla/5.0 (X11; Linux x86_64)");
      vi.mocked(getSessionSlim).mockImplementation(async (id) => ({ ...SOURCE_SESSION, id }));
      searchParams = new URLSearchParams("sibling=other");
      renderLanding({ sibling_sessions: true });
      fireEvent.change(await screen.findByTestId("new-chat-landing-input"), {
        target: { value: "Keep this other draft" },
      });
      fireEvent.change(screen.getByTestId("new-chat-landing-file-input"), {
        target: { files: [new File(["other"], "other.txt", { type: "text/plain" })] },
      });
      cleanup();
      searchParams = new URLSearchParams("sibling=source");
      const { client } = renderLanding({ sibling_sessions: true, session_bundle_workspaces: true });
      await screen.findByRole("heading", { name: "Add nested agent" });
      const draftKey = client.getQueryData<NestedSessionDraft[]>(["nested-session-drafts"])![0].key;
      expect(useHosts).toHaveBeenCalledWith({ refetchOnFocus: true, sourceHostId: "host_1" });
      expect(screen.getByTestId("new-chat-landing-host-chip")).toHaveAttribute(
        "aria-label",
        "Host: This machine, Online",
      );
      fireEvent.change(screen.getByTestId("new-chat-landing-file-input"), {
        target: { files: [new File(["submitted"], "submitted.txt", { type: "text/plain" })] },
      });
      if (bundled) {
        fireEvent.click(screen.getByTestId("test-create-pending"));
        fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
          target: { value: "Review the API" },
        });
        fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
        await waitFor(() => expect(createBundledSession).toHaveBeenCalled());
        expect(vi.mocked(createBundledSession).mock.calls[0][1]).toMatchObject({
          sibling_source_id: "source",
          workspace: REPO,
        });

        expect(launchRunner).not.toHaveBeenCalled();
      } else {
        expect(await submitAndReadBody()).toMatchObject({
          sibling_source_id: "source",
          host_id: "host_1",
          workspace: REPO,
        });
      }
      await waitFor(() => expect(navigateMock).toHaveBeenCalled());
      cleanup();
      renderLanding({ sibling_sessions: true }, {}, client);
      expect(await screen.findByTestId("new-chat-landing-input")).toHaveValue("");
      expect(screen.queryByText("submitted.txt")).not.toBeInTheDocument();
      expect(client.getQueryData(["nested-session-drafts"])).toEqual([
        expect.objectContaining({ key: draftKey, created: true }),
        expect.objectContaining({ key: expect.not.stringMatching(draftKey), creating: false }),
      ]);
      cleanup();
      searchParams = new URLSearchParams("sibling=other");
      renderLanding({ sibling_sessions: true });
      expect(await screen.findByTestId("new-chat-landing-input")).toHaveValue(
        "Keep this other draft",
      );
      expect(screen.getByText("other.txt")).toBeVisible();
      expect(screen.queryByText("submitted.txt")).not.toBeInTheDocument();
      userAgent.mockRestore();
    },
  );
});

describe("NewChatLandingScreen Add Agent destinations", () => {
  it.each([
    ["current_host", false, false],
    ["current_host_or_new_sandbox", false, true],
    ["any_host", true, true],
  ] as const)(
    "%s controls connected-host and new-sandbox choices",
    async (policy, showsOtherHost, showsSandbox) => {
      setOmnigentHostConfig({ docsLinks: { newSandbox: "Set up managed sandboxes" } });
      searchParams = new URLSearchParams("sibling=source");
      vi.mocked(useHosts).mockReturnValue({
        data: [host(), host({ host_id: "host_2", name: "build-server" })],
      } as ReturnType<typeof useHosts>);
      renderLanding({
        sibling_sessions: true,
        sibling_session_destinations: policy,
        managed_sandboxes_enabled: true,
        sandbox_provider: "modal",
      });

      await screen.findByRole("heading", { name: "Add nested agent" });
      fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
      expect(screen.getByTestId("new-chat-landing-host-host_1")).toBeInTheDocument();
      expect(screen.queryByTestId("new-chat-landing-host-host_2") !== null).toBe(showsOtherHost);
      expect(screen.queryByTestId("new-chat-landing-sandbox-option") !== null).toBe(showsSandbox);
      expect(screen.queryByTestId("new-chat-landing-sandbox-option-disabled")).toBeNull();
      expect(screen.queryByTestId("new-chat-landing-connect-host") !== null).toBe(showsOtherHost);
    },
  );

  it.each([false, true])(
    "clamps a sandbox after a policy change (restored draft=%s)",
    async (restore) => {
      searchParams = new URLSearchParams("sibling=source");
      const first = renderLanding({
        sibling_sessions: true,
        sibling_session_destinations: "any_host",
        managed_sandboxes_enabled: true,
        sandbox_provider: "modal",
      });
      await screen.findByRole("heading", { name: "Add nested agent" });
      fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
      fireEvent.click(screen.getByTestId("new-chat-landing-sandbox-option"));
      if (restore) {
        first.unmount();
        renderLanding({
          sibling_sessions: true,
          sibling_session_destinations: "current_host",
          managed_sandboxes_enabled: true,
          sandbox_provider: "modal",
        });
        await screen.findByRole("heading", { name: "Add nested agent" });
      } else {
        first.client.setQueryData(["sharing", "sibling-destinations"], "current_host");
      }
      await waitFor(() =>
        expect(screen.getByTestId("new-chat-landing-workspace-chip")).toHaveTextContent("alpha"),
      );
      fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
      expect(screen.queryByTestId("new-chat-landing-sandbox-option")).toBeNull();
      expect(screen.getByTestId("new-chat-landing-host-host_1")).toBeInTheDocument();
    },
  );
});

describe("NewChatLandingScreen uploaded agent destinations", () => {
  it.each(["folder", "new", "existing", "unsupported"] as const)(
    "binds an uploaded nested agent with %s worktree metadata",
    async (worktree) => {
      searchParams = new URLSearchParams("sibling=source");
      if (worktree !== "folder") {
        vi.mocked(useHostWorktrees).mockReturnValue({
          data: [
            { path: REPO, branch: "main", is_main: true, detached: false },
            { path: EXISTING_WORKTREE, branch: "feature/alpha", is_main: false, detached: false },
          ],
          isError: false,
        } as ReturnType<typeof useHostWorktrees>);
      }
      renderLanding({
        sibling_sessions: true,
        session_bundle_workspaces: worktree !== "unsupported",
      });
      await screen.findByRole("heading", { name: "Add nested agent" });
      fireEvent.click(screen.getByTestId("test-create-pending"));
      if (worktree !== "folder") {
        fireEvent.click(screen.getByTestId("new-chat-landing-branch-chip"));
        if (worktree === "existing") {
          fireEvent.click(screen.getByRole("radio", { name: "Use worktree alpha-feature" }));
        } else {
          fireEvent.change(screen.getByTestId("new-chat-landing-branch-input"), {
            target: { value: "feature/review" },
          });
          fireEvent.keyDown(screen.getByTestId("new-chat-landing-branch-input"), { key: "Escape" });
        }
      }
      fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
        target: { value: "Review the API" },
      });
      if (worktree === "unsupported") {
        expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled();
        fireEvent.pointerDown(screen.getByTestId("new-chat-landing-submit").parentElement!);
        expect(screen.getByTestId("new-chat-landing-submit-error-tooltip")).toHaveTextContent(
          "server needs an update to create a custom agent in a worktree",
        );
        expect(createBundledSession).not.toHaveBeenCalled();
        return;
      }
      fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
      await waitFor(() => expect(createBundledSession).toHaveBeenCalled());
      const [, metadata] = vi.mocked(createBundledSession).mock.calls[0];
      expect(metadata).toEqual(
        expect.objectContaining({
          sibling_source_id: "source",
          host_id: "host_1",
          workspace: worktree === "existing" ? EXISTING_WORKTREE : REPO,
        }),
      );
      if (worktree === "folder") expect(metadata?.git).toBeUndefined();
      else
        expect(metadata?.git).toEqual(
          expect.objectContaining(
            worktree === "existing"
              ? { branch_name: "feature/alpha", existing_worktree: true }
              : { branch_name: "feature/review" },
          ),
        );
      expect(launchRunner).not.toHaveBeenCalled();
    },
  );

  it.each([false, true])(
    "delivers an uploaded sibling agent task on a new sandbox (durable=%s)",
    async (durable) => {
      searchParams = new URLSearchParams("sibling=source");
      renderLanding({
        session_bundle_workspaces: true,
        durable_initial_input: durable,
        sibling_sessions: true,
        managed_sandboxes_enabled: true,
        sandbox_provider: "modal",
      });
      await screen.findByRole("heading", { name: "Add nested agent" });

      fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
      fireEvent.click(screen.getByTestId("new-chat-landing-sandbox-option"));
      await waitFor(() => expect(vi.mocked(useHostModelOptions).mock.lastCall?.[0]).toBeNull());
      fireEvent.click(screen.getByTestId("test-create-pending"));
      fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
        target: { value: "Review the API" },
      });
      fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
      await waitFor(() => expect(createBundledSession).toHaveBeenCalled());

      const [, metadata] = vi.mocked(createBundledSession).mock.calls[0];
      expect(metadata).toEqual(
        expect.objectContaining({
          sibling_source_id: "source",
          host_type: "managed",
          workspaces: [],
        }),
      );
      await waitFor(() => expect(navigateMock).toHaveBeenCalled());
      const { setPendingInitialPrompt } = await import("@/store/chatStore");
      if (durable) {
        expect(metadata?.initial_input).toEqual({
          type: "message",
          data: { role: "user", content: [{ type: "input_text", text: "Review the API" }] },
        });
        expect(setPendingInitialPrompt).not.toHaveBeenCalled();
      } else {
        expect(setPendingInitialPrompt).toHaveBeenCalledWith(
          "conv_new",
          expect.objectContaining({ text: "Review the API" }),
        );
      }
      expect(metadata).not.toHaveProperty("host_id");
      expect(launchRunner).not.toHaveBeenCalled();
    },
  );
});
