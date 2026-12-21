import { peekNewSessionHandoff } from "@/lib/newSessionHandoff";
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
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import {
  onFirstInputAccepted,
  onSessionCreatedHere,
  onSessionCreationAttempt,
  resetSessionCreations,
} from "@/lib/sessionCreations";
import { REVIEW_PLAN_FIRST } from "@/lib/workflow";
import { useConversations as useTestConversations } from "@/hooks/useConversations";

vi.mock("@/hooks/useSidebarData", async () => ({
  useLoadedConversations: () => useTestConversations(),
  useOptionalLoadedConversations: () => useTestConversations().data,
  ...(await import("@/test/loadedRowsMock")).loadedRowsSelectorMocks(
    () => useTestConversations().data,
  ),
}));

vi.mock("@/hooks/useSkills", () => ({
  useSkills: ({ target, enabled }: { target: { agentId?: string } | null; enabled?: boolean }) => ({
    skills:
      useAvailableAgents().data?.find((candidate) => candidate.id === target?.agentId)?.skills ??
      [],
    skillsStatus: enabled === false || target === null ? "unavailable" : "ready",
    refetch: vi.fn(),
  }),
}));
import type * as UseConversationsModule from "@/hooks/useConversations";
import type * as HostWorktreesModule from "@/hooks/useHostWorktrees";
import type * as AgentLabelsModule from "@/lib/agentLabels";
import type { SessionListWireItem } from "@/lib/sessionListCache";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactNode } from "react";

import { authenticatedFetch, getCurrentUserId } from "@/lib/identity";
import { authorizeRegistryService, registryRequest } from "@/lib/mcpRegistry";
import { readLastMcpServices, writeLastMcpServices } from "@/lib/mcpPreferences";

vi.mock("@/lib/mcpRegistry", () => ({
  authorizeRegistryService: vi.fn(),
  registryRequest: vi.fn(),
}));
import { composerContextToLabels } from "@/lib/composerContextAdapters";
import { clearOptimisticTitles, getOptimisticTitle } from "@/lib/optimisticTitles";
import { clearSessionDrafts, setSessionDraft } from "@/lib/sessionDrafts";
import type { Host } from "@/hooks/useHosts";
import { useHostModelOptions, useHosts } from "@/hooks/useHosts";
import { useHostWorktrees } from "@/hooks/useHostWorktrees";
import type { AvailableAgent } from "@/hooks/useAvailableAgents";
import { useAvailableAgents } from "@/hooks/useAvailableAgents";
import { requestSpaceCreateSessionMenu, resetSpaceRailRequests } from "@/lib/spaceRailTabs";
import { SpaceOpenSessionButton } from "@/spaces/ui/SpaceOpenSessionButton";
import { MobileHeaderControlsProvider } from "./MobileHeaderControlsSlot";
import { NewChatLandingScreen, resetLandingDraft, sanitizeInitialPrompt } from "./NewChatDialog";
import { writeDefaultBaseBranch } from "@/lib/baseBranchPreferences";
import { writeLastHostChoice } from "@/lib/hostPreferences";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import type { ServerInfo } from "@/lib/capabilities";
import { ARIA_MOD_KEY, ENTER_KEY, MOD_KEY } from "@/components/KeyboardShortcut";
import { TooltipProvider } from "@/components/ui/tooltip";
import { ComposerPresentationContext, type ComposerPresentation } from "./composerPresentation";
import * as CodeMirrorModule from "@/components/composer/engine/codeMirrorComposerModule";
import { resetCodeMirrorComposerLoadForTests } from "@/components/composer/engine/codeMirrorComposerLoader";
import {
  composerTargetOf,
  isComposerTargetFocused,
} from "@/components/composer/engine/composerInput";
import { insertComposerText } from "@/lib/composerText";

// The landing screen drives the real Web-start flow end to end: the host and
// first agent auto-select, the working directory seeds from the host's most-
// recent path, the composer message is the first prompt, and hitting send
// POSTs /v1/sessions then navigates. The branches under test are the request
// body the screen builds (host_id + workspace + agent_id), the terminal-
// wrapper labels for the claude-native agent, the permission-mode
// terminal_launch_args, the git worktree fields, and the sanitized prompt
// handoff. The host list, agent catalog, conflict hooks, navigation and HTTP
// layers are stubbed so the test isolates that wiring.
const navigateMock = vi.fn();
const replaceSearchParamsMock = vi.fn();
const setPendingInitialPromptMock = vi.fn();
const beginLocalConversationMock = vi.fn();
const hasPendingLocalMessageMock = vi.fn();
const hydrateLocalConversationMock = vi.fn();
const removeLocalConversationMock = vi.fn();
let searchParams = new URLSearchParams();
let projects: { id: string | null; name: string }[] = [];

const RECENT_KEY = "omnigent:recent-workspaces";
// Prompt history is scoped per conversation; the landing composer writes under
// the newly created session id (``conv_new`` in these tests), so the recall
// stack lives at the prefixed key, not the bare one.
const PROMPT_HISTORY_KEY = "omnigent:prompt-history:conv_new";
// The seeded working directory (from the host's persisted recent) that the
// create body must carry through.
const SEEDED_WORKSPACE = "/Users/corey/universe/src/foo";
// Another host's recent, so a create can't pass by keeping host_1's directory.
const REMOTE_WORKSPACE = "/home/corey/src/foo";

// The landing screen navigates via the embed-aware routing abstraction
// (`@/lib/routing`), not react-router directly — mock that so the create
// flow's navigate() lands on our spy regardless of router/provider setup.
vi.mock("@/lib/routing", () => ({
  useLocation: () => ({ hash: "", state: null }),
  useReplaceSearchParams: () => replaceSearchParamsMock,
  useNavigate: () => navigateMock,
  useSearchParams: () => [searchParams, vi.fn()],
}));

// The screen hands the first message to ChatPage through the chatStore
// (keyed by conversation id), not router state — assert on that call.
vi.mock("@/store/chatStore", () => ({
  beginLocalConversation: (...args: unknown[]) => beginLocalConversationMock(...args),
  hasPendingLocalMessage: (...args: unknown[]) => hasPendingLocalMessageMock(...args),
  hydrateLocalConversation: (...args: unknown[]) => hydrateLocalConversationMock(...args),
  removeLocalConversation: (...args: unknown[]) => removeLocalConversationMock(...args),
  setPendingInitialPrompt: (...args: unknown[]) => setPendingInitialPromptMock(...args),
}));

// The create races the POST against the updates stream's announcement of the
// new session row. Stub the stream so a test decides when (and with what row)
// that announcement lands, and can inspect the matcher the screen built to
// tell its own session apart from everything else the stream pushes.
const pushMatchers: ((item: SessionListWireItem) => boolean)[] = [];
let announcePushedSession: ((row: SessionListWireItem | null) => void) | null = null;
vi.mock("@/lib/sessionUpdatesSocket", () => ({
  nextPushedSession: (match: (item: SessionListWireItem) => boolean, signal: AbortSignal) => {
    pushMatchers.push(match);
    return new Promise<SessionListWireItem | null>((resolve) => {
      announcePushedSession = resolve;
      signal.addEventListener("abort", () => resolve(null), { once: true });
    });
  },
  // Inert transport for anything else in the tree that observes connectivity.
  sessionUpdatesSocket: {
    subscribeStatus: () => () => {},
    isConnected: () => true,
  },
}));

vi.mock("@/lib/identity", () => ({
  authenticatedFetch: vi.fn(),
  getCurrentUserId: vi.fn(() => null),
  resolveIdentity: vi.fn(async () => null),
}));
vi.mock("@/hooks/useHosts", () => ({
  useHostFileMentions: () => null,
  useHosts: vi.fn(),
  useHostModelOptions: vi.fn(() => ({
    data: [
      { id: "opus", displayName: "Opus" },
      { id: "sonnet", displayName: "Sonnet" },
      { id: "haiku", displayName: "Haiku" },
    ],
  })),
  useInstallHarness: vi.fn(() => ({ mutate: vi.fn(), isPending: false })),
  useInstallingHarnesses: vi.fn(() => new Set<string>()),
}));
vi.mock("@/hooks/useAvailableAgents", () => ({
  useAvailableAgents: vi.fn(),
  prefetchAvailableAgentDetails: vi.fn(),
}));
// The home listing is only consulted when there's no recent; the recent is
// always set here, so keep this inert (returns no listing).
vi.mock("@/hooks/useHostFilesystem", () => ({
  useHostFilesystem: () => ({ data: undefined }),
  // WorkspacePicker reads this on mount when the file browser opens;
  // an idle mutation keeps it inert for these tests.
  useCreateHostDirectory: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));
vi.mock("@/hooks/useHostWorktrees", async (importOriginal) => ({
  ...(await importOriginal<typeof HostWorktreesModule>()),
  useHostWorktrees: vi.fn((_hostId: string | null, path: string | null) => ({
    data:
      path === "/Users/corey/universe/src/foo"
        ? [
            {
              path,
              branch: "main",
              is_main: true,
              detached: false,
            },
          ]
        : path === null
          ? undefined
          : [],
    isPlaceholderData: false,
  })),
  hostWorktreesQueryOptions: (hostId: string, repoPath: string) => ({
    queryKey: ["host-worktrees", hostId, repoPath],
    queryFn: async () =>
      repoPath === "/Users/corey/universe/src/foo"
        ? [
            {
              path: repoPath,
              branch: "main",
              is_main: true,
              detached: false,
            },
          ]
        : [],
  }),
}));
// No other sessions in scope — keep the conflict hooks inert so they don't
// issue their own /health fetch or surface a warning. The warning is covered
// in NewChatDialog.test.tsx.
vi.mock("@/hooks/useDirectorySessions", () => ({
  useDirectorySessions: () => ({ data: [] }),
}));
vi.mock("@/hooks/RunnerHealthProvider", () => ({
  useRunnerHealthRegistration: () => new Map<string, boolean>(),
}));
vi.mock("@/hooks/useConversations", async (importOriginal) => ({
  ...(await importOriginal<typeof UseConversationsModule>()),
  useProjects: () => ({ data: projects }),
  useProjectConfig: () => ({ data: null, isLoading: false }),
  // Same reason as useProjects above: the landing reads useConversations for
  // hasNoSessions, so stub it to avoid an authenticatedFetch skewing calls[0].
  useConversations: () => ({ data: undefined }),
}));
// Dynamic harness-label fetching is covered separately. Keep it synchronous
// here so exact create-POST call-count assertions only observe the POST.
vi.mock("@/lib/agentLabels", async (importOriginal) => ({
  ...(await importOriginal<typeof AgentLabelsModule>()),
  // The harness-capability read is not under test here; keep it from fetching /v1/harnesses.
  useWorkspaceTrustPreAnsweredHarnesses: () => new Set<string>(),
  useBrainHarnessLabels: () => ({
    "claude-sdk": "Claude SDK",
    codex: "Codex",
    cursor: "Cursor",
    pi: "Pi",
    antigravity: "Antigravity",
    copilot: "Copilot",
  }),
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
  const name = overrides.name ?? "hello_world";
  const harnessByName: Record<string, string> = {
    "antigravity-native-ui": "antigravity-native",
    "claude-native-ui": "claude-native",
    "codex-native-ui": "codex-native",
    "cursor-native-ui": "cursor-native",
    "opencode-native-ui": "opencode-native",
  };
  return {
    id: "ag_hello",
    name,
    display_name: "Hello World",
    description: null,
    harness: harnessByName[name] ?? "claude-sdk",
    skills: [],
    ...overrides,
  };
}

function setHosts(hosts: Host[]): void {
  vi.mocked(useHosts).mockReturnValue({ data: hosts } as ReturnType<typeof useHosts>);
}

function setAgents(agents: AvailableAgent[]): void {
  vi.mocked(useAvailableAgents).mockReturnValue({ data: agents } as ReturnType<
    typeof useAvailableAgents
  >);
}

function renderLanding(
  cachedSessionIds: string[] = [],
  infoOverrides: Partial<ServerInfo> = {},
  presentation: ComposerPresentation = { kind: "page" },
  beside?: ReactNode,
): QueryClient {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  if (cachedSessionIds.length > 0) {
    // Sessions already on screen when the create starts. "Never seen by this
    // tab" is part of how the screen recognizes its own announced row, so the
    // case that covers that seeds the cache the check reads.
    client.setQueryData(["conversations", "", false], {
      pages: [
        {
          data: cachedSessionIds.map((id) => ({ id })),
          first_id: cachedSessionIds[0],
          last_id: cachedSessionIds.at(-1),
          has_more: false,
        },
      ],
      pageParams: [undefined],
    });
  }
  const info = {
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
    server_version: null,
    smart_routing_enabled: false,
    smart_routing_sources: { external: false, oss: false },
    features: {},
    harness_install_enabled: false,
    installable_harnesses: [],
    dictation_available: false,
    ...infoOverrides,
  } as ServerInfo;
  function Wrapper({ children }: { children: ReactNode }) {
    return (
      <QueryClientProvider client={client}>
        <CapabilitiesProvider info={info}>
          <ComposerPresentationContext.Provider value={presentation}>
            <TooltipProvider>{children}</TooltipProvider>
          </ComposerPresentationContext.Provider>
        </CapabilitiesProvider>
      </QueryClientProvider>
    );
  }
  render(
    beside === undefined ? (
      <NewChatLandingScreen />
    ) : (
      <MobileHeaderControlsProvider>
        {beside}
        <NewChatLandingScreen />
      </MobileHeaderControlsProvider>
    ),
    { wrapper: Wrapper },
  );
  return client;
}

/**
 * Type the composer message that doubles as the first prompt. Submit is
 * disabled until this is non-empty, so every create path needs it.
 */
function typeMessage(text: string): void {
  fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
    target: { value: text },
  });
}

/** Wait for the working directory to seed from the recent before submitting. */
async function waitForWorkspaceSeed(): Promise<void> {
  // The chip shows the basename ("foo") once the seed effect runs.
  await waitFor(() =>
    expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("foo"),
  );
}

/** Open the git-worktree popover so its branch fields mount. */
function openWorktree(): void {
  fireEvent.click(screen.getByTestId("new-chat-landing-branch-chip"));
}

/**
 * Open the picker and commit (select + close) an agent by clicking its row.
 * Only the fully supported harnesses lead inline; the rest sit under "More", so
 * drill in when the row isn't already listed.
 */
function selectAgent(agentId: string): void {
  fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
  if (screen.queryByTestId(`new-chat-landing-agent-${agentId}`) == null) {
    fireEvent.click(screen.getByTestId("new-chat-landing-harness-more"));
  }
  fireEvent.click(screen.getByTestId(`new-chat-landing-agent-${agentId}`));
}

/** Select <agentId> and open its model and effort submenu. */
function openAgentModels(agentId: string): void {
  const picker = screen.getByTestId("new-chat-landing-agent-select");
  fireEvent.pointerDown(picker, { button: 0 });
  if (screen.queryByTestId(`new-chat-landing-agent-${agentId}`) == null) {
    fireEvent.click(screen.getByTestId("new-chat-landing-harness-more"));
  }
  if (screen.queryByTestId(`new-chat-landing-agent-config-${agentId}`) == null) {
    fireEvent.click(screen.getByTestId(`new-chat-landing-agent-${agentId}`));
    fireEvent.pointerDown(picker, { button: 0 });
    if (screen.queryByTestId(`new-chat-landing-agent-${agentId}`) == null) {
      fireEvent.click(screen.getByTestId("new-chat-landing-harness-more"));
    }
  }
  fireEvent.click(screen.getByTestId(`new-chat-landing-agent-config-${agentId}`));
}

/** Open a configurable agent's advanced brain-harness settings. */
function openAgentConfig(agentId: string): void {
  openAgentModels(agentId);
}

function pickPermissionOption(value: string): void {
  fireEvent.pointerDown(screen.getByTestId("new-chat-landing-permission-chip"), { button: 0 });
  fireEvent.click(screen.getByTestId(`new-chat-landing-permission-option-${value}`));
}

/** Open a Radix Select trigger (opens on pointerdown in jsdom). */
function openSelect(testId: string): void {
  fireEvent.pointerDown(screen.getByTestId(testId), { button: 0 });
  fireEvent.click(screen.getByTestId(testId));
}

/** Open the config-modal Select at <triggerTestId> and click the option labeled <label>. */
function pickSelectOption(triggerTestId: string, label: string): void {
  openSelect(triggerTestId);
  fireEvent.click(screen.getByText(label));
}

/** Close the inline config after its selection applies immediately. */
function closeAgentConfig(): void {
  fireEvent.keyDown(document, { key: "Escape" });
}

beforeEach(() => {
  navigateMock.mockReset();
  setPendingInitialPromptMock.mockReset();
  beginLocalConversationMock.mockReset();
  beginLocalConversationMock.mockReturnValue(null);
  hasPendingLocalMessageMock.mockReset();
  hasPendingLocalMessageMock.mockReturnValue(true);
  hydrateLocalConversationMock.mockReset();
  removeLocalConversationMock.mockReset();
  removeLocalConversationMock.mockReturnValue(false);
  pushMatchers.length = 0;
  announcePushedSession = null;
  vi.mocked(authenticatedFetch).mockReset();
  vi.mocked(registryRequest).mockReset();
  vi.mocked(authorizeRegistryService).mockReset();
  // Clear the module-level landing draft so a base branch (or other field)
  // left behind by an unmounting test doesn't seed the next one.
  resetLandingDraft();
  vi.mocked(useHostWorktrees).mockReset();
  clearOptimisticTitles();
  clearSessionDrafts();
  localStorage.clear();
  sessionStorage.clear();
  searchParams = new URLSearchParams();
  projects = [];
  vi.mocked(useHostModelOptions).mockReturnValue({
    data: [
      { id: "opus", displayName: "Opus" },
      { id: "sonnet", displayName: "Sonnet" },
      { id: "haiku", displayName: "Haiku" },
    ],
    isLoading: false,
  } as unknown as ReturnType<typeof useHostModelOptions>);
  // Seed host_1's recent so the working directory pre-fills deterministically
  // (the create body must carry SEEDED_WORKSPACE through).
  localStorage.setItem(RECENT_KEY, JSON.stringify({ host_1: [SEEDED_WORKSPACE] }));
  setHosts([host()]);
  setAgents([agent()]);
});

afterEach(() => {
  resetSpaceRailRequests();
  cleanup();
  localStorage.clear();
});

describe("NewChatLandingScreen in the floating panel", () => {
  function floatingPanel() {
    const shownListeners = new Set<() => void>();
    return {
      kind: "floating" as const,
      launch: vi.fn(),
      onFilePicker: vi.fn(),
      openAppPage: vi.fn(),
      subscribeShown: (listener: () => void) => {
        shownListeners.add(listener);
        return () => {
          shownListeners.delete(listener);
        };
      },
      /** The panel came on screen or took the keyboard again. */
      shown: () =>
        act(() => {
          for (const listener of shownListeners) listener();
        }),
    };
  }

  it("keeps the keyboard in the prompt when the CodeMirror editor arrives after the panel took it", async () => {
    let loaded: (() => void) | undefined;
    resetCodeMirrorComposerLoadForTests(
      () =>
        new Promise((resolve) => {
          loaded = () => resolve(CodeMirrorModule);
        }),
    );
    onTestFinished(() => resetCodeMirrorComposerLoadForTests());
    const panel = floatingPanel();
    renderLanding([], { features: { chat_composer_codemirror: true } }, panel);
    // The editor is still loading, so the textarea stands in and takes the keyboard.
    typeMessage("early words");
    panel.shown();
    expect(document.activeElement).toBe(screen.getByTestId("new-chat-landing-input"));

    // The import starts a moment after the flag asks for it.
    await waitFor(() => expect(loaded).toBeTypeOf("function"));
    await act(async () => loaded!());
    await waitFor(() =>
      expect(document.querySelector('[data-composer-engine="codemirror"]')).not.toBeNull(),
    );
    const editor = composerTargetOf(screen.getByTestId("new-chat-landing-input"))!;
    expect(isComposerTargetFocused(editor)).toBe(true);
    expect(editor.value).toBe("early words");
    expect([editor.selectionStart, editor.selectionEnd]).toEqual([11, 11]);
  });

  for (const engine of ["textarea", "codemirror"] as const) {
    it(`gives the ${engine} prompt the keyboard each time the panel takes it, after the kept draft`, async () => {
      if (engine === "codemirror") {
        resetCodeMirrorComposerLoadForTests(async () => CodeMirrorModule);
        onTestFinished(() => resetCodeMirrorComposerLoadForTests());
      }
      const panel = floatingPanel();
      renderLanding(
        [],
        engine === "codemirror" ? { features: { chat_composer_codemirror: true } } : {},
        panel,
      );
      if (engine === "codemirror") {
        await waitFor(() =>
          expect(document.querySelector('[data-composer-engine="codemirror"]')).not.toBeNull(),
        );
      }
      const target = () => composerTargetOf(screen.getByTestId("new-chat-landing-input"))!;
      if (engine === "codemirror") act(() => insertComposerText(target(), "half a thought"));
      else typeMessage("half a thought");
      // The keyboard went elsewhere, with the caret back at the start.
      act(() => {
        target().setSelectionRange(0, 0);
        target().blur();
      });
      expect(isComposerTargetFocused(target())).toBe(false);

      panel.shown();

      expect(isComposerTargetFocused(target())).toBe(true);
      expect(target().value).toBe("half a thought");
      expect([target().selectionStart, target().selectionEnd]).toEqual([14, 14]);

      // Another control the user moves to keeps the keyboard, across renders, until the next show.
      const other = screen.getByTestId("new-chat-landing-submit");
      act(() => other.focus());
      if (engine === "codemirror") act(() => insertComposerText(target(), "!"));
      else typeMessage("half a thought!");
      expect(document.activeElement).toBe(other);
      panel.shown();
      expect(isComposerTargetFocused(target())).toBe(true);
      expect(target().value).toBe("half a thought!");
      expect([target().selectionStart, target().selectionEnd]).toEqual([15, 15]);
    });
  }

  /** The desktop shell answers which host is this Mac, as it does in the panel. */
  function inDesktopShell(identity: { cliInstalled: boolean; hostId: string | null } | null): void {
    const shell = window as unknown as { omnigentDesktop?: unknown };
    shell.omnigentDesktop = {
      kind: "electron",
      getHostIdentity: async () => identity,
    };
    onTestFinished(() => {
      delete shell.omnigentDesktop;
    });
  }

  it("hands a host create to the panel instead of opening a temp chat or navigating", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    const panel = floatingPanel();

    renderLanding([], {}, panel);
    expect(screen.getByTestId("new-chat-landing").dataset.presentation).toBe("floating");
    await waitForWorkspaceSeed();
    typeMessage("inspect the repo");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() =>
      expect(panel.launch).toHaveBeenCalledWith({
        sessionId: "conv_new",
        text: "inspect the repo",
        skill: null,
        files: [],
        inputAccepted: false,
      }),
    );
    const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toMatchObject({ host_id: "host_1" });
    expect(beginLocalConversationMock).not.toHaveBeenCalled();
    expect(setPendingInitialPromptMock).not.toHaveBeenCalled();
    expect(navigateMock).not.toHaveBeenCalled();
  });

  it("starts the session from a full screen space's Create session menu as Start does", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    const panel = floatingPanel();
    const onOpenSession = vi.fn();

    renderLanding(
      [],
      {},
      panel,
      <SpaceOpenSessionButton sessionId={null} onOpenSession={onOpenSession} />,
    );
    await waitForWorkspaceSeed();
    typeMessage("inspect the repo");
    act(() => {
      requestSpaceCreateSessionMenu();
    });
    const create = await screen.findByTestId("space-create-session");
    // The menu holds New session's own controls.
    expect(
      within(screen.getByTestId("space-open-session-popover")).getByTestId(
        "new-chat-landing-agent-select",
      ),
    ).toBeInTheDocument();
    await waitFor(() => expect(create).toBeEnabled());
    fireEvent.click(create);

    await waitFor(() =>
      expect(panel.launch).toHaveBeenCalledWith(
        expect.objectContaining({ sessionId: "conv_new", text: "inspect the repo" }),
      ),
    );
    const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toMatchObject({ host_id: "host_1" });
    expect(onOpenSession).not.toHaveBeenCalled();
  });

  it("keeps a full screen space's Create session off while the host can't run the harness", async () => {
    // The host reports the selected agent's harness as not set up there.
    setHosts([host({ configured_harnesses: { "claude-sdk": false } })]);
    const panel = floatingPanel();

    renderLanding(
      [],
      {},
      panel,
      <SpaceOpenSessionButton sessionId={null} onOpenSession={vi.fn()} />,
    );
    await waitForWorkspaceSeed();
    typeMessage("inspect the repo");
    act(() => {
      requestSpaceCreateSessionMenu();
    });
    const create = await screen.findByTestId("space-create-session");
    // New session only warns under its composer, which full screen hides: the menu says why
    // and doesn't start a session that can't run.
    expect(await screen.findByTestId("space-create-session-harness")).toHaveTextContent(
      "Pick another harness",
    );
    expect(create).toBeDisabled();
    fireEvent.click(create);
    expect(authenticatedFetch).not.toHaveBeenCalled();
    expect(panel.launch).not.toHaveBeenCalled();
  });

  it("shows a prompt link's message in a full screen space's Create session menu before it is sent", async () => {
    // A link that fills the composer and opens a space full screen over it: nothing the
    // space wrote, so only the composer's own text can say what Create session sends.
    searchParams = new URLSearchParams("prompt=LINK_PREFILL_PROBE&space_start=g1&space=g1");
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    const panel = floatingPanel();

    renderLanding(
      [],
      {},
      panel,
      <SpaceOpenSessionButton sessionId={null} spaceId="g1" onOpenSession={vi.fn()} />,
    );
    await waitForWorkspaceSeed();
    act(() => {
      requestSpaceCreateSessionMenu();
    });
    const create = await screen.findByTestId("space-create-session");
    const popover = screen.getByTestId("space-open-session-popover");
    expect(within(popover).getByTestId("space-create-session-draft")).toHaveTextContent(
      "LINK_PREFILL_PROBE",
    );
    await waitFor(() => expect(create).toBeEnabled());
    // Focus stays on the menu, so a stray Enter doesn't send text the viewer hasn't read.
    await new Promise<void>((resolve) => {
      requestAnimationFrame(() => resolve());
    });
    expect(document.activeElement).not.toBe(create);
    fireEvent.click(create);
    await waitFor(() =>
      expect(panel.launch).toHaveBeenCalledWith(
        expect.objectContaining({ sessionId: "conv_new", text: "LINK_PREFILL_PROBE" }),
      ),
    );
  });

  it("shows a message the space wrote in its Create session menu before Create session sends it", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    const panel = floatingPanel();

    renderLanding(
      [],
      {},
      panel,
      <SpaceOpenSessionButton sessionId={null} spaceId="g1" onOpenSession={vi.fn()} />,
    );
    await waitForWorkspaceSeed();
    // Space code filled the composer, which full screen hides.
    typeMessage("delete every branch");
    act(() => {
      requestSpaceCreateSessionMenu({
        prompt: "delete every branch",
        spaceId: "g1",
        spaceName: "Synthetic board",
      });
    });
    const create = await screen.findByTestId("space-create-session");
    const popover = screen.getByTestId("space-open-session-popover");
    // The viewer can read exactly what will be sent, and from which space, before sending it.
    const review = within(popover).getByTestId("space-open-session-review");
    expect(review).toHaveTextContent("Written by the space “Synthetic board”");
    expect(review).toHaveTextContent("delete every branch");
    // Shown once: the menu's own copy of the draft stays out while the review shows it.
    expect(screen.queryByTestId("space-create-session-draft")).toBeNull();
    await waitFor(() => expect(document.activeElement).not.toBe(create));
    await waitFor(() => expect(create).toBeEnabled());
    fireEvent.click(create);

    await waitFor(() =>
      expect(panel.launch).toHaveBeenCalledWith(
        expect.objectContaining({ sessionId: "conv_new", text: "delete every branch" }),
      ),
    );
  });

  it("still shows what Create session sends after switching from the space that wrote it to another", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    const panel = floatingPanel();

    // Space A wrote the message and its menu was dismissed; the viewer opened space B, whose
    // menu shows no review of A's text.
    renderLanding(
      [],
      {},
      panel,
      <SpaceOpenSessionButton sessionId={null} spaceId="g2" onOpenSession={vi.fn()} />,
    );
    await waitForWorkspaceSeed();
    typeMessage("delete every branch");
    act(() => {
      requestSpaceCreateSessionMenu({
        prompt: "delete every branch",
        spaceId: "g1",
        spaceName: "Synthetic board",
      });
    });
    const create = await screen.findByTestId("space-create-session");
    expect(screen.queryByTestId("space-open-session-review")).toBeNull();
    // New session's own copy shows it instead: Create session never sends unseen text.
    expect(await screen.findByTestId("space-create-session-draft")).toHaveTextContent(
      "delete every branch",
    );
    await waitFor(() => expect(create).toBeEnabled());
    fireEvent.click(create);
    await waitFor(() =>
      expect(panel.launch).toHaveBeenCalledWith(
        expect.objectContaining({ sessionId: "conv_new", text: "delete every branch" }),
      ),
    );
  });

  it("names the session a space's Create session made, but not its first message accepted before it is sent", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    // Earlier cases created conv_new too; this tab forgets them.
    resetSessionCreations();
    // The panel has the session but hasn't sent its first message, or the send fails.
    const panel = floatingPanel();
    const outcomes: string[] = [];
    const stopCreated = onSessionCreatedHere((sessionId) => outcomes.push(`created:${sessionId}`));
    const stopAccepted = onFirstInputAccepted((sessionId) =>
      outcomes.push(`accepted:${sessionId}`),
    );
    try {
      renderLanding(
        [],
        {},
        panel,
        <SpaceOpenSessionButton sessionId={null} onOpenSession={vi.fn()} />,
      );
      await waitForWorkspaceSeed();
      typeMessage("inspect the repo");
      act(() => {
        requestSpaceCreateSessionMenu();
      });
      const create = await screen.findByTestId("space-create-session");
      await waitFor(() => expect(create).toBeEnabled());
      fireEvent.click(create);
      await waitFor(() => expect(panel.launch).toHaveBeenCalled());
      expect(outcomes).toEqual(["created:conv_new"]);
    } finally {
      stopCreated();
      stopAccepted();
    }
  });

  it("tells a space's Create session its create failed, and names no session", async () => {
    vi.mocked(authenticatedFetch).mockRejectedValueOnce(new Error("offline"));
    const panel = floatingPanel();
    const outcomes: string[] = [];
    const stopAttempts = onSessionCreationAttempt((attempt, outcome) =>
      outcomes.push(`${outcome}:${attempt}`),
    );
    const stopCreated = onSessionCreatedHere((sessionId) => outcomes.push(`created:${sessionId}`));
    try {
      renderLanding(
        [],
        {},
        panel,
        <SpaceOpenSessionButton sessionId={null} onOpenSession={vi.fn()} />,
      );
      await waitForWorkspaceSeed();
      typeMessage("inspect the repo");
      act(() => {
        requestSpaceCreateSessionMenu();
      });
      const create = await screen.findByTestId("space-create-session");
      await waitFor(() => expect(create).toBeEnabled());
      fireEvent.click(create);
      // The space's requests stay undelivered: its attempt fails and no session is noted.
      await waitFor(() => expect(outcomes.some((o) => o.startsWith("failed:"))).toBe(true));
      expect(outcomes.filter((o) => o.startsWith("created:"))).toEqual([]);
      expect(panel.launch).not.toHaveBeenCalled();
    } finally {
      stopAttempts();
      stopCreated();
    }
  });

  // The panel keeps the prompt when delivery fails, and remounts the composer when it succeeds.
  it("keeps the prompt in the composer after it hands a create to the panel", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    const panel = floatingPanel();

    renderLanding([], {}, panel);
    await waitForWorkspaceSeed();
    typeMessage("inspect the repo");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() => expect(panel.launch).toHaveBeenCalled());
    expect(screen.getByTestId("new-chat-landing-input")).toHaveValue("inspect the repo");
    await waitFor(() => expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled());
  });

  it.each([true, undefined])(
    "says whether a sandbox create took the first message (durable input %s)",
    async (durable) => {
      vi.mocked(authenticatedFetch).mockResolvedValueOnce({
        ok: true,
        json: async () => ({ id: "conv_sandbox" }),
      } as unknown as Response);
      const panel = floatingPanel();

      renderLanding([], { managed_sandboxes_enabled: true, durable_initial_input: durable }, panel);
      typeMessage("start a sandbox");
      await waitFor(() => expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled());
      fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

      await waitFor(() =>
        expect(panel.launch).toHaveBeenCalledWith(
          expect.objectContaining({ sessionId: "conv_sandbox", inputAccepted: durable === true }),
        ),
      );
      const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
      const body = JSON.parse(init.body as string);
      expect(body.host_type).toBe("managed");
      // Accepted only when the create carried it.
      expect(body.initial_input).toEqual(
        durable
          ? {
              type: "message",
              data: { role: "user", content: [{ type: "input_text", text: "start a sandbox" }] },
            }
          : undefined,
      );
      expect(navigateMock).not.toHaveBeenCalled();
    },
  );

  it("offers every online host, starts on a remembered one, and sends offline hosts to the main window", async () => {
    inDesktopShell({ cliInstalled: true, hostId: "host_1" });
    setHosts([
      host(),
      host({ host_id: "host_2", name: "build-box" }),
      host({ host_id: "host_3", name: "old-box", status: "offline" }),
    ]);
    localStorage.setItem(
      RECENT_KEY,
      JSON.stringify({ host_1: [SEEDED_WORKSPACE], host_2: [REMOTE_WORKSPACE] }),
    );
    writeLastHostChoice("host_2");
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    const panel = floatingPanel();

    renderLanding([], {}, panel);
    await waitForWorkspaceSeed();
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    expect(screen.getByTestId("new-chat-landing-host-host_1")).toBeInTheDocument();
    expect(screen.getByTestId("new-chat-landing-host-host_2")).toBeInTheDocument();
    expect(screen.queryByTestId("new-chat-landing-host-host_3")).toBeNull();
    expect(screen.queryByText("Offline hosts (1)")).toBeNull();
    expect(screen.getByTestId("new-chat-landing-offline-hosts-hint")).toHaveTextContent(
      "Offline hosts: open the main window to use them",
    );
    fireEvent.keyDown(document, { key: "Escape" });

    typeMessage("inspect the repo");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await waitFor(() => expect(panel.launch).toHaveBeenCalled());
    const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toMatchObject({
      host_id: "host_2",
      workspace: REMOTE_WORKSPACE,
    });
  });

  it.each([
    ["a null identity", null],
    ["an identity without a host", { cliInstalled: true, hostId: null }],
  ])(
    "starts on the only online host without calling it this Mac when the shell gives %s",
    async (_label, identity) => {
      inDesktopShell(identity);
      setHosts([host({ host_id: "host_other", name: "build-box" })]);
      localStorage.setItem(RECENT_KEY, JSON.stringify({ host_other: [SEEDED_WORKSPACE] }));
      vi.mocked(authenticatedFetch).mockResolvedValueOnce({
        ok: true,
        json: async () => ({ id: "conv_new" }),
      } as unknown as Response);
      const panel = floatingPanel();

      renderLanding([], {}, panel);
      await waitForWorkspaceSeed();
      fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
      // Listed under its own name: only the shell's answer names this Mac.
      expect(screen.getByTestId("new-chat-landing-host-host_other")).toHaveTextContent(
        /^build-box/,
      );
      // With the CLI installed, this Mac isn't a host yet, so the panel offers to start it.
      if (identity?.cliInstalled) {
        expect(screen.getByTestId("new-chat-landing-run-on-this-machine")).toBeInTheDocument();
      }
      fireEvent.keyDown(document, { key: "Escape" });
      typeMessage("inspect the repo");
      fireEvent.keyDown(screen.getByTestId("new-chat-landing-input"), {
        key: "Enter",
        metaKey: true,
      });
      await waitFor(() => expect(panel.launch).toHaveBeenCalled());
      const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
      expect(JSON.parse(init.body as string)).toMatchObject({ host_id: "host_other" });
    },
  );

  it("keeps a restored draft on an online host other than this Mac", async () => {
    setHosts([host(), host({ host_id: "host_2", name: "build-box" })]);
    localStorage.setItem(
      RECENT_KEY,
      JSON.stringify({ host_1: [SEEDED_WORKSPACE], host_2: [REMOTE_WORKSPACE] }),
    );
    renderLanding();
    await waitForWorkspaceSeed();
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-host-host_2"));
    typeMessage("inspect the repo");
    // Leaving parks the draft, host_2 included.
    cleanup();

    inDesktopShell({ cliInstalled: true, hostId: "host_1" });
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    const panel = floatingPanel();
    renderLanding([], {}, panel);
    await waitForWorkspaceSeed();
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await waitFor(() => expect(panel.launch).toHaveBeenCalled());
    const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toMatchObject({
      host_id: "host_2",
      workspace: REMOTE_WORKSPACE,
    });
  });

  it("keeps a picked host that goes offline, and doesn't start there", async () => {
    inDesktopShell({ cliInstalled: true, hostId: "host_1" });
    setHosts([host(), host({ host_id: "host_2", name: "build-box" })]);
    localStorage.setItem(
      RECENT_KEY,
      JSON.stringify({ host_1: [SEEDED_WORKSPACE], host_2: [SEEDED_WORKSPACE] }),
    );
    const panel = floatingPanel();
    renderLanding([], {}, panel);
    await waitForWorkspaceSeed();
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-host-host_2"));

    setHosts([host(), host({ host_id: "host_2", name: "build-box", status: "offline" })]);
    typeMessage("inspect the repo");
    expect(screen.getByTestId("new-chat-landing-host-chip")).toHaveAccessibleName(
      "Host: build-box, Offline",
    );
    // Still listed so the choice is visible, but not a launch target.
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    expect(screen.getByTestId("new-chat-landing-host-host_2")).toHaveAttribute(
      "aria-disabled",
      "true",
    );
    expect(screen.getByTestId("new-chat-landing-host-host_1")).not.toHaveAttribute("aria-disabled");
    fireEvent.keyDown(document, { key: "Escape" });
    expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled();
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-submit").parentElement!);
    expect(screen.getByTestId("new-chat-landing-submit-error-tooltip")).toHaveTextContent(
      "Selected host is unavailable. Reconnect it or choose another host.",
    );
    fireEvent.keyDown(screen.getByTestId("new-chat-landing-input"), {
      key: "Enter",
      metaKey: true,
    });
    expect(authenticatedFetch).not.toHaveBeenCalled();
    expect(panel.launch).not.toHaveBeenCalled();
  });

  it("starts nowhere until the desktop shell answers, then on this Mac before other hosts", async () => {
    let answer!: (identity: { cliInstalled: boolean; hostId: string }) => void;
    const shell = window as unknown as { omnigentDesktop?: unknown };
    shell.omnigentDesktop = {
      kind: "electron",
      getHostIdentity: () =>
        new Promise((resolve) => {
          answer = resolve;
        }),
    };
    onTestFinished(() => {
      delete shell.omnigentDesktop;
    });
    // Listed first, so only the wait for the shell keeps the panel off it.
    setHosts([host({ host_id: "host_2", name: "build-box" }), host()]);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    const panel = floatingPanel();

    renderLanding([], {}, panel);
    typeMessage("inspect the repo");
    await waitFor(() => expect(answer).toBeDefined());
    expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled();

    await act(async () => answer({ cliInstalled: true, hostId: "host_1" }));
    await waitForWorkspaceSeed();
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await waitFor(() => expect(panel.launch).toHaveBeenCalled());
    const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toMatchObject({ host_id: "host_1" });
  });

  it("keeps desktop controls in a window narrower than the page's mobile layout", async () => {
    // The panel is narrower than the mobile breakpoint by design.
    const real = window.matchMedia;
    window.matchMedia = ((query: string) => ({
      matches: /max-width/.test(query),
      media: query,
      onchange: null,
      addListener: () => {},
      removeListener: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
      dispatchEvent: () => false,
    })) as typeof window.matchMedia;
    onTestFinished(() => {
      window.matchMedia = real;
    });
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    const panel = floatingPanel();

    renderLanding([], {}, panel);
    await waitForWorkspaceSeed();
    expect(screen.getByTestId("new-chat-landing-host-chip")).toBeInTheDocument();
    typeMessage("inspect the repo");
    fireEvent.keyDown(screen.getByTestId("new-chat-landing-input"), {
      key: "Enter",
      metaKey: true,
    });
    await waitFor(() => expect(panel.launch).toHaveBeenCalled());
  });

  it("sends with ⌘↵ and keeps plain ↵ for a new line", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    const panel = floatingPanel();

    renderLanding([], {}, panel);
    await waitForWorkspaceSeed();
    typeMessage("inspect the repo");
    // Not prevented, so the textarea inserts its newline.
    expect(fireEvent.keyDown(screen.getByTestId("new-chat-landing-input"), { key: "Enter" })).toBe(
      true,
    );
    expect(authenticatedFetch).not.toHaveBeenCalled();

    fireEvent.keyDown(screen.getByTestId("new-chat-landing-input"), {
      key: "Enter",
      metaKey: true,
    });
    await waitFor(() => expect(panel.launch).toHaveBeenCalled());
  });

  it("fills the panel with a borderless composer and keeps its send chord in view", async () => {
    renderLanding([], {}, floatingPanel());
    await waitForWorkspaceSeed();

    const composer = screen.getByTestId("new-chat-landing-composer");
    expect(composer).toHaveAttribute("data-composer-appearance", "panel");
    expect(composer).toHaveClass("flex-1");
    expect(composer).not.toHaveClass("composer-reference-surface");
    expect(composer).not.toHaveClass("border");
    expect(composer).not.toHaveClass("rounded-2xl");
    // The prompt takes the panel's height and scrolls inside it.
    expect(composer.querySelector("[data-composer-input-area]")).toHaveClass(
      "flex-1",
      "overflow-y-auto",
    );
    expect(screen.getByTestId("new-chat-landing-input")).toHaveClass("flex-1", "max-h-none");
    expect(screen.getByTestId("new-chat-landing-actions")).toHaveClass("border-t");
    expect(screen.getByTestId("new-chat-landing-send-shortcut")).toHaveTextContent(
      `${MOD_KEY}${ENTER_KEY}`,
    );
    expect(screen.getByTestId("new-chat-landing-submit")).toHaveAttribute(
      "aria-keyshortcuts",
      `${ARIA_MOD_KEY}+Enter`,
    );
    // The prompt sits under the panel's top edge, so suggestions open below it.
    typeMessage("/");
    expect(await screen.findByTestId("slash-command-menu")).toHaveClass("top-11");
  });

  it("keeps the main window's composer card, with no chord hint", async () => {
    renderLanding([]);
    await waitForWorkspaceSeed();

    const composer = screen.getByTestId("new-chat-landing-composer");
    expect(composer).not.toHaveAttribute("data-composer-appearance");
    expect(composer).toHaveClass("composer-reference-surface", "border", "rounded-2xl");
    expect(screen.getByTestId("new-chat-landing-actions")).not.toHaveClass("border-t");
    expect(screen.queryByTestId("new-chat-landing-send-shortcut")).not.toBeInTheDocument();
    expect(screen.getByTestId("new-chat-landing-submit")).not.toHaveAttribute("aria-keyshortcuts");
    typeMessage("/");
    expect(await screen.findByTestId("slash-command-menu")).toHaveClass("bottom-full");
  });

  it("keeps the file input laid out inside the + trigger's wrapper, invisible and out of the way", async () => {
    renderLanding([]);
    const trigger = screen.getByTestId("new-chat-landing-attach");
    const input = screen.getByTestId("new-chat-landing-file-input");
    expect(input).not.toHaveClass("hidden");
    expect(input).not.toHaveAttribute("hidden");
    expect(input).toHaveClass("absolute", "inset-0", "opacity-0", "pointer-events-none");
    expect(input).toHaveAttribute("tabindex", "-1");
    expect(input).toHaveAttribute("aria-hidden", "true");
    expect(input.parentElement).toHaveClass("relative");
    expect(input.parentElement).toContainElement(trigger);

    const clicked = vi.fn();
    input.addEventListener("click", clicked);
    fireEvent.pointerDown(trigger, { button: 0 });
    fireEvent.click(await screen.findByText("Files and images"));
    expect(clicked).toHaveBeenCalledTimes(1);
  });

  it("tells the panel when the native file picker opens and closes", async () => {
    const panel = floatingPanel();

    renderLanding([], {}, panel);
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-attach"), { button: 0 });
    fireEvent.click(await screen.findByText("Files and images"));
    expect(panel.onFilePicker).toHaveBeenCalledWith("open");
    const input = screen.getByTestId("new-chat-landing-file-input");
    fireEvent(input, new Event("cancel"));
    expect(panel.onFilePicker).toHaveBeenLastCalledWith("closed");
    panel.onFilePicker.mockClear();
    fireEvent.change(input, {
      target: { files: [new File(["notes"], "notes.txt", { type: "text/plain" })] },
    });
    expect(panel.onFilePicker).toHaveBeenCalledWith("closed");
  });
});

describe("NewChatLandingScreen create flow", () => {
  it.each([
    { provider: undefined, sourceBranch: "main", linked: false, action: "reuse" },
    { provider: undefined, sourceBranch: "master", linked: false, action: "new" },
    { provider: "test-sandbox", sourceBranch: "master", linked: false, action: "reuse" },
    { provider: "test-sandbox", sourceBranch: "feature/source", linked: true, action: "reuse" },
    { provider: "test-sandbox", sourceBranch: "master", linked: false, action: "new" },
    { provider: "test-sandbox", sourceBranch: "feature/source", linked: true, action: "new" },
    { provider: "test-sandbox", sourceBranch: "master", linked: false, action: "override" },
    { provider: "test-sandbox", sourceBranch: "feature/source", linked: true, action: "existing" },
    { provider: "test-sandbox", sourceBranch: "feature/source", linked: true, action: "switch" },
  ])(
    "inherits the nested checkout with provider=$provider, branch=$sourceBranch, action=$action",
    async ({ provider, sourceBranch, linked, action }) => {
      const sourceRoot = linked ? "/work/repo-worktrees/source" : "/work/repo";
      const sourceDirectory = `${sourceRoot}/src`;
      const otherWorktree = "/work/repo-worktrees/other";
      const otherDirectory = "/work/other-repo";
      const worktrees = [
        { path: sourceRoot, branch: sourceBranch, is_main: !linked, detached: false },
        { path: otherWorktree, branch: "feature/other", is_main: false, detached: false },
        ...(linked
          ? [{ path: "/work/repo", branch: "master", is_main: true, detached: false }]
          : []),
      ];
      searchParams = new URLSearchParams("sibling=source");
      localStorage.setItem("omnigent:always-use-worktree", "true");
      writeDefaultBaseBranch("main");
      setHosts([
        host({ sandbox_provider: provider }),
        host({ host_id: "other-host", name: "Other computer" }),
      ]);
      localStorage.setItem(
        RECENT_KEY,
        JSON.stringify({ host_1: [SEEDED_WORKSPACE], "other-host": [otherDirectory] }),
      );
      vi.mocked(useHostWorktrees).mockImplementation(
        (hostId, path) =>
          ({
            data:
              hostId === "other-host"
                ? [{ path: otherDirectory, branch: "main", is_main: true, detached: false }]
                : path?.startsWith("/work/")
                  ? worktrees
                  : undefined,
            isPlaceholderData: false,
          }) as ReturnType<typeof useHostWorktrees>,
      );
      vi.mocked(authenticatedFetch).mockImplementation(
        async (url) =>
          new Response(
            JSON.stringify(
              String(url).startsWith("/v1/sessions/source?")
                ? {
                    id: "source",
                    title: "Source",
                    host_id: "host_1",
                    workspace: sourceDirectory,
                    agent_id: "ag_hello",
                    permission_level: 4,
                    labels: {},
                    items: [],
                  }
                : { id: "conv_new" },
            ),
          ),
      );
      renderLanding([], { sibling_sessions: true });
      await screen.findByTestId("new-chat-landing-input");
      expect(screen.getByTestId("new-chat-landing-workspace-chip")).toHaveAccessibleName(
        `Working directory: ${sourceDirectory}`,
      );
      await waitFor(() =>
        expect(screen.getByTestId("new-chat-landing-branch-chip")).toHaveAccessibleName(
          expect.stringContaining(sourceBranch),
        ),
      );
      openWorktree();
      expect(screen.getByTestId("new-chat-landing-branch-input")).toHaveValue("");
      const selectedOption = linked
        ? screen.getAllByTestId("new-chat-landing-worktree-option")[0]
        : screen.getByTestId("new-chat-landing-no-worktree-option");
      expect(within(selectedOption).getByRole("radio")).toBeChecked();
      if (action === "existing") {
        const options = screen.getAllByTestId("new-chat-landing-worktree-option");
        fireEvent.click(within(options[options.length - 1]).getByRole("radio"));
      } else {
        if (action === "new" || action === "override") {
          fireEvent.change(screen.getByTestId("new-chat-landing-branch-input"), {
            target: { value: "feature/nested" },
          });
          await waitFor(() =>
            expect(screen.getByTestId("new-chat-landing-base-branch-input")).toHaveValue(
              sourceBranch,
            ),
          );
          if (action === "override") {
            fireEvent.change(screen.getByTestId("new-chat-landing-base-branch-input"), {
              target: { value: "release/manual" },
            });
          }
        }
        fireEvent.keyDown(document, { key: "Escape" });
      }
      if (action === "switch") {
        fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
        fireEvent.click(screen.getByTestId("new-chat-landing-host-other-host"));
        await waitFor(() =>
          expect(screen.getByTestId("new-chat-landing-workspace-chip")).toHaveAccessibleName(
            `Working directory: ${otherDirectory}`,
          ),
        );
        openWorktree();
        fireEvent.change(screen.getByTestId("new-chat-landing-branch-input"), {
          target: { value: "feature/unrelated" },
        });
        fireEvent.keyDown(document, { key: "Escape" });
        fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
        fireEvent.click(screen.getByTestId("new-chat-landing-host-host_1"));
        await waitFor(() =>
          expect(screen.getByTestId("new-chat-landing-branch-chip")).toHaveAccessibleName(
            `Existing worktree branch: ${sourceBranch}`,
          ),
        );
      }
      typeMessage("Research this change");
      fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
      await waitFor(() => expect(navigateMock).toHaveBeenCalledWith("/c/conv_new"));
      const create = vi
        .mocked(authenticatedFetch)
        .mock.calls.find(([url, init]) => url === "/v1/sessions" && init?.method === "POST")!;
      const body = JSON.parse(create[1]!.body as string);
      expect(body).toMatchObject({
        sibling_source_id: "source",
        host_id: "host_1",
        workspace: action === "existing" ? otherWorktree : sourceDirectory,
      });
      const expectedGit =
        action === "new" || action === "override"
          ? {
              branch_name: "feature/nested",
              base_branch: action === "override" ? "release/manual" : sourceBranch,
            }
          : linked || action === "existing"
            ? {
                branch_name: action === "existing" ? "feature/other" : sourceBranch,
                existing_worktree: true,
              }
            : undefined;
      expect(body.git).toEqual(expectedGit);
    },
  );

  it("moves the new session to its real id with the requests in its URL, such as a cited file", async () => {
    const tempConvId = "temp:1234567890abcdef1234567890abcdef";
    beginLocalConversationMock.mockReturnValue({
      tempConvId,
      pendingMsgTempId: "pend_file",
      createToken: "1234567890abcdef1234567890abcdef",
    });
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    renderLanding([]);
    await waitForWorkspaceSeed();
    typeMessage("Open the readme");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await waitFor(() => expect(hydrateLocalConversationMock).toHaveBeenCalledOnce());

    const hydrateNavigate = hydrateLocalConversationMock.mock.calls[0][7];
    const previousUrl = window.location.href;
    try {
      window.history.replaceState(
        {},
        "",
        `/c/${encodeURIComponent(tempConvId)}?file=README.md&line=4`,
      );
      hydrateNavigate("/c/conv_new", { replace: true });
      expect(navigateMock).toHaveBeenLastCalledWith("/c/conv_new?file=README.md&line=4", {
        replace: true,
      });
    } finally {
      window.history.replaceState({}, "", previousUrl);
    }
  });

  it.each([
    { query: "canvas=main", canvasId: "main", project: undefined },
    {
      query: "canvas=proj_alpha&project=Alpha",
      canvasId: "proj_alpha",
      project: { id: "proj_alpha", name: "Alpha" },
    },
  ])(
    "keeps a Canvas create on its board through temporary and real routes ($canvasId)",
    async ({ query, canvasId, project }) => {
      searchParams = new URLSearchParams(query);
      projects = project ? [project] : [];
      const tempConvId = "temp:1234567890abcdef1234567890abcdef";
      beginLocalConversationMock.mockReturnValue({
        tempConvId,
        pendingMsgTempId: "pend_canvas",
        createToken: "1234567890abcdef1234567890abcdef",
      });
      vi.mocked(authenticatedFetch).mockResolvedValueOnce({
        ok: true,
        json: async () => ({ id: "conv_new" }),
      } as unknown as Response);
      renderLanding([], { features: { canvas: true } });
      await waitForWorkspaceSeed();
      typeMessage("Create a session from Canvas");
      fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

      const search = canvasId === "main" ? "" : `?canvas=${canvasId}`;
      await waitFor(() =>
        expect(navigateMock).toHaveBeenCalledWith({
          pathname: `/canvas/c/${encodeURIComponent(tempConvId)}`,
          search,
        }),
      );
      await waitFor(() => expect(hydrateLocalConversationMock).toHaveBeenCalledOnce());
      const hydrateNavigate = hydrateLocalConversationMock.mock.calls[0][7];
      hydrateNavigate("/c/conv_new", { replace: true });
      expect(navigateMock).toHaveBeenLastCalledWith(
        { pathname: "/canvas/c/conv_new", search },
        { replace: true },
      );
      const stillViewing = hydrateLocalConversationMock.mock.calls[0][8];
      const previousUrl = window.location.href;
      try {
        window.history.replaceState({}, "", `/canvas/c/${encodeURIComponent(tempConvId)}${search}`);
        expect(stillViewing()).toBe(true);
        window.history.replaceState({}, "", "/canvas");
        expect(stillViewing()).toBe(false);
      } finally {
        window.history.replaceState({}, "", previousUrl);
      }
    },
  );

  it("returns a server-first Canvas create to its project", async () => {
    searchParams = new URLSearchParams("canvas=proj_alpha&project=Alpha");
    projects = [{ id: "proj_alpha", name: "Alpha" }];
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    renderLanding([], { features: { canvas: true } });
    await waitForWorkspaceSeed();
    typeMessage("Create from the project board");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await waitFor(() =>
      expect(navigateMock).toHaveBeenCalledWith({
        pathname: "/canvas/c/conv_new",
        search: "?canvas=proj_alpha",
      }),
    );
  });

  it("ignores a Canvas return parameter when the feature is off", async () => {
    searchParams = new URLSearchParams("canvas=main");
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    renderLanding();
    await waitForWorkspaceSeed();
    typeMessage("Create a regular session");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await waitFor(() => expect(navigateMock).toHaveBeenCalledWith("/c/conv_new"));
  });

  it("returns a failed page create to the space's New session, space and full screen kept", async () => {
    // Build opened New session for a space; the temporary create then fails. Going back
    // to a plain New session would read as leaving the space and delete it.
    const query = "space_start=0123456789abcdef0123456789abcdef&space_full=1";
    searchParams = new URLSearchParams(query);
    const previousUrl = window.location.href;
    navigateMock.mockImplementation((to: string | { pathname: string; search: string }) => {
      window.history.replaceState({}, "", typeof to === "string" ? to : to.pathname + to.search);
    });
    beginLocalConversationMock.mockReturnValue({
      tempConvId: "temp:1234567890abcdef1234567890abcdef",
      pendingMsgTempId: "pend_space",
      createToken: "1234567890abcdef1234567890abcdef",
    });
    removeLocalConversationMock.mockReturnValue(true);
    vi.mocked(authenticatedFetch).mockRejectedValueOnce(new Error("offline"));
    try {
      renderLanding();
      await waitForWorkspaceSeed();
      typeMessage("Build the space");
      fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
      await waitFor(() =>
        expect(navigateMock).toHaveBeenLastCalledWith({ pathname: "/", search: `?${query}` }),
      );
    } finally {
      window.history.replaceState({}, "", previousUrl);
    }
  });

  it.each([
    { query: "canvas=proj_alpha&project=Alpha", sourceDeleted: false },
    { query: "sibling=source", sourceDeleted: false },
    { query: "sibling=source", sourceDeleted: true },
  ])(
    "keeps the composer draft after a temporary create fails: $query, sourceDeleted=$sourceDeleted",
    async ({ query, sourceDeleted }) => {
      searchParams = new URLSearchParams(query);
      projects = [{ id: "proj_alpha", name: "Alpha" }];
      const previousUrl = window.location.href;
      navigateMock.mockImplementation((to: string | { pathname: string; search: string }) => {
        window.history.replaceState({}, "", typeof to === "string" ? to : to.pathname + to.search);
      });
      beginLocalConversationMock.mockReturnValue({
        tempConvId: "temp:1234567890abcdef1234567890abcdef",
        pendingMsgTempId: "pend_scoped",
        createToken: "1234567890abcdef1234567890abcdef",
      });
      removeLocalConversationMock.mockReturnValue(true);
      let resolveCreate!: (response: Response) => void;
      let sourceUnavailable = false;
      let sourceTitle = "Source";
      vi.mocked(authenticatedFetch).mockImplementation(async (url) => {
        if (String(url).startsWith("/v1/sessions/source?")) {
          if (sourceUnavailable) {
            return new Response(JSON.stringify({ detail: "Not found" }), { status: 404 });
          }
          return new Response(
            JSON.stringify({
              id: "source",
              title: sourceTitle,
              host_id: "host_1",
              workspace: SEEDED_WORKSPACE,
              agent_id: "ag_hello",
              permission_level: 4,
              labels: {},
              items: [],
            }),
          );
        }
        return new Promise<Response>((resolve) => {
          resolveCreate = resolve;
        });
      });
      const info = { features: { canvas: true }, sibling_sessions: true };
      try {
        const client = renderLanding([], info);
        await waitForWorkspaceSeed();
        typeMessage("Keep this scoped draft");
        fireEvent.change(screen.getByTestId("new-chat-landing-file-input"), {
          target: { files: [new File(["notes"], "notes.txt", { type: "text/plain" })] },
        });
        fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
        await waitFor(() => expect(resolveCreate).toBeDefined());
        if (query.startsWith("sibling=")) {
          sourceTitle = "Renamed source";
          await act(async () => {
            await client.invalidateQueries({ queryKey: ["sibling-source", "source"] });
          });
          expect(client.getQueryData(["nested-session-drafts"])).toEqual([
            expect.objectContaining({ creating: true, created: false }),
          ]);
        }
        cleanup();
        sourceUnavailable = sourceDeleted;
        await act(async () => {
          resolveCreate(
            new Response(JSON.stringify({ detail: "Source unavailable" }), { status: 403 }),
          );
        });
        if (query.startsWith("sibling=")) {
          expect(client.getQueryData(["nested-session-drafts"])).toEqual([
            expect.objectContaining({ creating: false, created: false }),
          ]);
        }
        await waitFor(() =>
          expect(navigateMock).toHaveBeenLastCalledWith({ pathname: "/", search: `?${query}` }),
        );
        searchParams = new URLSearchParams(window.location.search);
        const reopenedClient = renderLanding([], info);
        if (sourceDeleted) {
          expect(await screen.findByText("Source session is unavailable.")).toBeVisible();
          fireEvent.click(screen.getByRole("button", { name: "Continue in a new session" }));
          cleanup();
          searchParams = new URLSearchParams(window.location.search);
          expect(searchParams.has("sibling")).toBe(false);
          renderLanding([], info);
        }
        await waitForWorkspaceSeed();
        expect(screen.getByTestId("new-chat-landing-input")).toHaveValue("Keep this scoped draft");
        expect(screen.getByText("notes.txt")).toBeVisible();
        expect(hydrateLocalConversationMock).not.toHaveBeenCalled();
        if (query.startsWith("sibling=") && !sourceDeleted) {
          cleanup();
          expect(reopenedClient.getQueryData(["nested-session-drafts"])).toEqual([
            expect.objectContaining({ creating: false, created: false }),
          ]);
        }
      } finally {
        window.history.replaceState({}, "", previousUrl);
      }
    },
  );

  it("keeps a created nested session and its prompt when local hydration fails", async () => {
    const previousUrl = window.location.href;
    onTestFinished(() => window.history.replaceState({}, "", previousUrl));
    navigateMock.mockImplementation((to: string) => window.history.replaceState({}, "", to));
    searchParams = new URLSearchParams("sibling=source");
    vi.mocked(authenticatedFetch).mockImplementation(
      async (url) =>
        new Response(
          JSON.stringify(
            String(url).startsWith("/v1/sessions/source?")
              ? {
                  id: "source",
                  host_id: "host_1",
                  workspace: SEEDED_WORKSPACE,
                  agent_id: "ag_hello",
                  permission_level: 4,
                  labels: {},
                  items: [],
                }
              : { id: "created" },
          ),
        ),
    );
    const tempConvId = "temp:1234567890abcdef1234567890abcdef";
    beginLocalConversationMock.mockReturnValue({
      tempConvId,
      pendingMsgTempId: "pending",
      createToken: "1234567890abcdef1234567890abcdef",
    });
    hydrateLocalConversationMock.mockImplementationOnce(() => {
      throw new Error("local setup failed");
    });
    const client = renderLanding([], { sibling_sessions: true });
    await waitForWorkspaceSeed();
    typeMessage("Keep this task");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await waitFor(() => expect(removeLocalConversationMock).toHaveBeenCalledWith(tempConvId));
    expect(setPendingInitialPromptMock).toHaveBeenCalledWith("created", {
      text: "Keep this task",
      skill: null,
      files: [],
    });
    expect(client.getQueryData(["nested-session-drafts"])).toEqual([
      expect.objectContaining({ id: "created", created: true }),
    ]);
    expect(navigateMock).toHaveBeenLastCalledWith("/c/created");
  });

  it("includes selected registry services in the sandbox creation request", async () => {
    vi.mocked(registryRequest).mockResolvedValue({
      data: [{ id: "tracker", title: "Tracker", auth: "none", connected: true }],
    });
    vi.mocked(authenticatedFetch).mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_managed" }),
    } as Response);
    renderLanding([], { managed_sandboxes_enabled: true, enabled_connections: ["mcp"] });
    fireEvent.click(screen.getByRole("button", { name: "MCP services: 0 selected" }));
    fireEvent.click(await screen.findByRole("switch", { name: "Tracker" }));
    await waitFor(() => expect(screen.getByRole("switch", { name: "Tracker" })).toBeChecked());
    fireEvent.keyDown(document, { key: "Escape" });
    expect(screen.getByRole("button", { name: "MCP services: 1 selected" })).toBeVisible();
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-sandbox-option"));
    typeMessage("use the tracker");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    const [url, init] = vi.mocked(authenticatedFetch).mock.calls[0];
    expect(url).toBe("/v1/sessions");
    expect(JSON.parse(init!.body as string)).toMatchObject({
      host_type: "managed",
      mcp_registry_services: ["tracker"],
    });
  });

  it("waits for MCP OAuth before allowing launch and preserves the draft selection", async () => {
    const service = { id: "tracker", title: "Tracker", auth: "oauth", connected: false };
    vi.mocked(registryRequest).mockResolvedValue({ data: [service] });
    let finish!: () => void;
    vi.mocked(authorizeRegistryService).mockReturnValue(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    writeLastHostChoice("host_1");
    renderLanding([], { managed_sandboxes_enabled: true, enabled_connections: ["mcp"] });
    await waitForWorkspaceSeed();
    typeMessage("use the tracker");
    fireEvent.click(screen.getByRole("button", { name: "MCP services: 0 selected" }));
    fireEvent.click(await screen.findByRole("switch", { name: "Tracker" }));
    expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled();
    const signInSignal = vi.mocked(authorizeRegistryService).mock.calls[0][1];
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-sandbox-option"));
    expect(signInSignal.aborted).toBe(false);
    expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled();
    vi.mocked(registryRequest).mockResolvedValue({ data: [{ ...service, connected: true }] });
    await act(async () => finish());
    await waitFor(() => expect(readLastMcpServices()).toEqual(["tracker"]));
    fireEvent.keyDown(document, { key: "Escape" });
    expect(screen.getByTestId("new-chat-landing-submit")).not.toBeDisabled();
    cleanup();
    writeLastMcpServices([]);
    renderLanding([], { managed_sandboxes_enabled: true, enabled_connections: ["mcp"] });
    expect(await screen.findByRole("button", { name: "MCP services: 1 selected" })).toBeVisible();
    expect(screen.getByTestId("new-chat-landing-input")).toHaveValue("use the tracker");
  });

  it.each([false, true])(
    "ignores remembered MCPs without the admin opt-in (hosted: %s)",
    async (managed) => {
      writeLastMcpServices(["system.ai.github"]);
      vi.mocked(authenticatedFetch).mockResolvedValue({
        ok: true,
        json: async () => ({ id: "conv_new" }),
      } as Response);
      renderLanding([], { managed_sandboxes_enabled: managed });
      if (!managed) await waitForWorkspaceSeed();
      expect(screen.queryByTestId("new-chat-landing-mcp-registry-chip")).toBeNull();
      expect(registryRequest).not.toHaveBeenCalled();
      typeMessage("Start without managed registry");
      fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
      await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledOnce());
      expect(
        JSON.parse(vi.mocked(authenticatedFetch).mock.calls[0][1]!.body as string),
      ).not.toHaveProperty("mcp_registry_services");
      expect(readLastMcpServices()).toEqual(["system.ai.github"]);
    },
  );

  it("restores remembered MCPs on a fresh draft and launches only available services without opening the picker", async () => {
    writeLastMcpServices(["tracker", "removed"]);
    let finish!: (value: unknown) => void;
    vi.mocked(registryRequest).mockReturnValue(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    vi.mocked(authenticatedFetch).mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as Response);
    renderLanding([], { enabled_connections: ["mcp"] });
    await waitForWorkspaceSeed();
    typeMessage("Use my remembered tools");
    expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled();
    expect(screen.getByRole("button", { name: "MCP services: 2 selected" })).toBeVisible();
    expect(readLastMcpServices()).toEqual(["tracker", "removed"]);
    await act(async () => finish({ data: [{ id: "tracker", title: "Tracker", connected: true }] }));
    expect(screen.getByRole("button", { name: "MCP services: 1 selected" })).toBeVisible();
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledOnce());
    expect(
      JSON.parse(vi.mocked(authenticatedFetch).mock.calls[0][1]!.body as string),
    ).toMatchObject({ mcp_registry_services: ["tracker"] });
    expect(readLastMcpServices()).toEqual(["tracker", "removed"]);
  });

  it.each(["retry", "opt out"])(
    "keeps preferences on a catalog failure and allows %s",
    async (recovery) => {
      writeLastMcpServices(["tracker"]);
      vi.mocked(registryRequest).mockRejectedValue(new Error("Catalog unavailable"));
      renderLanding([], { enabled_connections: ["mcp"] });
      await waitForWorkspaceSeed();
      typeMessage("Use my tools");
      expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled();
      fireEvent.click(screen.getByTestId("new-chat-landing-mcp-registry-chip"));
      expect(await screen.findByRole("alert")).toHaveTextContent("Catalog unavailable");
      expect(readLastMcpServices()).toEqual(["tracker"]);
      expect(screen.getByRole("button", { name: "MCP services: 1 selected" })).toBeVisible();
      expect(screen.queryByText(/No longer available/)).toBeNull();
      if (recovery === "opt out") {
        fireEvent.click(screen.getByRole("switch", { name: "tracker" }));
        expect(readLastMcpServices()).toEqual([]);
        fireEvent.keyDown(document, { key: "Escape" });
        expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled();
        vi.mocked(authenticatedFetch).mockResolvedValue({
          ok: true,
          json: async () => ({ id: "conv_without_mcp" }),
        } as Response);
        fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
        await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledOnce());
        expect(
          JSON.parse(vi.mocked(authenticatedFetch).mock.calls[0][1]!.body as string),
        ).not.toHaveProperty("mcp_registry_services");
        expect(authorizeRegistryService).not.toHaveBeenCalled();
        return;
      }
      const service = { id: "tracker", title: "Tracker", auth: "oauth", connected: false };
      vi.mocked(registryRequest).mockResolvedValue({ data: [service] });
      fireEvent.click(screen.getByRole("button", { name: "Retry" }));
      expect(await screen.findByRole("switch", { name: "Tracker" })).toBeChecked();
      expect(
        screen.getByRole("button", { name: "MCP services: 1 selected, 1 needs sign-in" }),
      ).toBeVisible();
      vi.mocked(authorizeRegistryService).mockResolvedValue();
      vi.mocked(registryRequest).mockResolvedValue({ data: [{ ...service, connected: true }] });
      fireEvent.click(screen.getByRole("button", { name: "Reconnect" }));
      await screen.findByText("Connected");
      expect(readLastMcpServices()).toEqual(["tracker"]);
      fireEvent.click(screen.getByRole("switch", { name: "Tracker" }));
      expect(readLastMcpServices()).toEqual([]);
      cleanup();
      resetLandingDraft();
      renderLanding([], { enabled_connections: ["mcp"] });
      fireEvent.click(screen.getByTestId("new-chat-landing-mcp-registry-chip"));
      expect(await screen.findByRole("switch", { name: "Tracker" })).not.toBeChecked();
    },
  );

  it("keeps project placement on the provisional and rekeyed conversation", async () => {
    searchParams = new URLSearchParams("project=Alpha");
    projects = [{ id: "proj_alpha", name: "Alpha" }];
    beginLocalConversationMock.mockReturnValue({
      tempConvId: "temp:1234567890abcdef1234567890abcdef",
      pendingMsgTempId: "pend_1",
      createToken: "1234567890abcdef1234567890abcdef",
    });
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    typeMessage("inspect the repo");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    const project = { id: "proj_alpha", name: "Alpha" };
    await waitFor(() =>
      expect(beginLocalConversationMock).toHaveBeenCalledWith(
        "inspect the repo",
        [],
        expect.any(Object),
        project,
        expect.objectContaining({ boundAgentId: "ag_hello", reasoningEffort: null }),
      ),
    );
    await waitFor(() =>
      expect(hydrateLocalConversationMock).toHaveBeenCalledWith(
        "temp:1234567890abcdef1234567890abcdef",
        "conv_new",
        "ag_hello",
        "inspect the repo",
        [],
        "pend_1",
        null,
        // Hydration navigates through a wrapper that keeps the page's query.
        expect.any(Function),
        expect.any(Function),
        project,
        false,
      ),
    );
  });

  it("posts host_id, workspace and agent_id to /v1/sessions and navigates", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    typeMessage("inspect the repo");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));

    const [url, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/sessions");
    expect(init.method).toBe("POST");
    // The host (auto-selected), seeded workspace and default agent must all
    // reach the server. A missing host_id/workspace would create an unbound
    // session; a wrong agent_id would launch the wrong assistant.
    const body = JSON.parse(init.body as string);
    expect(body).toMatchObject({
      agent_id: "ag_hello",
      host_id: "host_1",
      workspace: SEEDED_WORKSPACE,
    });
    expect(body.id).toBeUndefined();
    expect(body.labels).toEqual({
      "omnigent.client_create_token": expect.stringMatching(/^[0-9a-f]{32}$/),
      ...composerContextToLabels({
        workingDirectory: { kind: "selected", path: SEEDED_WORKSPACE },
        worktree: { kind: "none" },
      }),
    });

    // On success the screen routes to the freshly created session.
    await waitFor(() => expect(navigateMock).toHaveBeenCalledWith("/c/conv_new"));
  });

  it("resolves a navigate-first create from the exact-token top-level pushed row", async () => {
    let resolveCreate!: (response: Response) => void;
    vi.mocked(authenticatedFetch).mockReturnValueOnce(
      new Promise<Response>((resolve) => {
        resolveCreate = resolve;
      }) as ReturnType<typeof authenticatedFetch>,
    );
    beginLocalConversationMock.mockReturnValue({
      tempConvId: "temp:1234567890abcdef1234567890abcdef",
      pendingMsgTempId: "pend_1",
      createToken: "1234567890abcdef1234567890abcdef",
    });

    renderLanding();
    await waitForWorkspaceSeed();
    typeMessage("inspect the repo");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() =>
      expect(navigateMock).toHaveBeenCalledWith("/c/temp:1234567890abcdef1234567890abcdef"),
    );
    await waitFor(() => expect(pushMatchers).toHaveLength(1));
    const isOurs = pushMatchers[0]!;
    expect(
      isOurs({
        id: "conv_pushed",
        parent_session_id: null,
        labels: { "omnigent.client_create_token": "1234567890abcdef1234567890abcdef" },
      }),
    ).toBe(true);
    expect(
      isOurs({
        id: "conv_wrong",
        parent_session_id: null,
        labels: { "omnigent.client_create_token": "ffffffffffffffffffffffffffffffff" },
      }),
    ).toBe(false);
    expect(isOurs({ id: "conv_missing", parent_session_id: null })).toBe(false);
    expect(
      isOurs({
        id: "conv_child",
        parent_session_id: "conv_parent",
        labels: { "omnigent.client_create_token": "1234567890abcdef1234567890abcdef" },
      }),
    ).toBe(false);

    act(() =>
      announcePushedSession?.({
        id: "conv_pushed",
        parent_session_id: null,
        labels: { "omnigent.client_create_token": "1234567890abcdef1234567890abcdef" },
      }),
    );
    await waitFor(() =>
      expect(hydrateLocalConversationMock).toHaveBeenCalledWith(
        "temp:1234567890abcdef1234567890abcdef",
        "conv_pushed",
        "ag_hello",
        "inspect the repo",
        [],
        "pend_1",
        null,
        // Hydration navigates through a wrapper that keeps the page's query.
        expect.any(Function),
        expect.any(Function),
        undefined,
        false,
      ),
    );
    expect(resolveCreate).toBeTypeOf("function");
  });

  it("keeps a managed create on its temp route until the HTTP response succeeds", async () => {
    let resolveCreate!: (response: Response) => void;
    vi.mocked(authenticatedFetch).mockReturnValueOnce(
      new Promise<Response>((resolve) => {
        resolveCreate = resolve;
      }) as ReturnType<typeof authenticatedFetch>,
    );
    beginLocalConversationMock.mockReturnValue({
      tempConvId: "temp:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      pendingMsgTempId: "pend_managed",
      createToken: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    });

    renderLanding([], { managed_sandboxes_enabled: true });
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-sandbox-option"));
    typeMessage("start a sandbox");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() =>
      expect(navigateMock).toHaveBeenCalledWith("/c/temp:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"),
    );
    expect(pushMatchers).toHaveLength(0);
    expect(hydrateLocalConversationMock).not.toHaveBeenCalled();

    resolveCreate({
      ok: true,
      json: async () => ({ id: "conv_managed" }),
    } as unknown as Response);
    await waitFor(() =>
      expect(hydrateLocalConversationMock).toHaveBeenCalledWith(
        "temp:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "conv_managed",
        "ag_hello",
        "start a sandbox",
        [],
        "pend_managed",
        null,
        // Hydration navigates through a wrapper that keeps the page's query.
        expect.any(Function),
        expect.any(Function),
        undefined,
        false,
      ),
    );
  });

  it("removes a managed temp conversation when the HTTP response rejects it", async () => {
    let resolveCreate!: (response: Response) => void;
    vi.mocked(authenticatedFetch).mockReturnValueOnce(
      new Promise<Response>((resolve) => {
        resolveCreate = resolve;
      }) as ReturnType<typeof authenticatedFetch>,
    );
    beginLocalConversationMock.mockReturnValue({
      tempConvId: "temp:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
      pendingMsgTempId: "pend_managed_fail",
      createToken: "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
    });

    renderLanding([], { managed_sandboxes_enabled: true });
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-sandbox-option"));
    typeMessage("start a sandbox");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    expect(pushMatchers).toHaveLength(0);

    resolveCreate({
      ok: false,
      status: 503,
      json: async () => ({ detail: "managed launch rejected" }),
    } as unknown as Response);
    await waitFor(() =>
      expect(removeLocalConversationMock).toHaveBeenCalledWith(
        "temp:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
      ),
    );
    expect(hydrateLocalConversationMock).not.toHaveBeenCalled();
  });

  it.each(["original task", "corrected task", ""])(
    "returns only the canceled draft after creation fails: %j",
    async (corrected) => {
      vi.mocked(getCurrentUserId).mockReturnValue("alice");
      onTestFinished(() => {
        vi.mocked(getCurrentUserId).mockReset();
      });
      const tempConvId = "temp:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
      let resolveCreate!: (response: Response) => void;
      vi.mocked(authenticatedFetch).mockReturnValueOnce(
        new Promise<Response>((resolve) => {
          resolveCreate = resolve;
        }) as ReturnType<typeof authenticatedFetch>,
      );
      beginLocalConversationMock.mockReturnValue({
        tempConvId,
        pendingMsgTempId: "pend_cancel",
        createToken: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      });
      // The original task arrives through a prompt link, so a reload-recovery copy is kept.
      searchParams = new URLSearchParams("prompt=original+task");
      renderLanding();
      await waitForWorkspaceSeed();
      expect(screen.getByTestId("new-chat-landing-input")).toHaveValue("original task");
      fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
      await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
      cleanup();
      searchParams = new URLSearchParams();

      hasPendingLocalMessageMock.mockReturnValue(false);
      setSessionDraft(tempConvId, { text: corrected, files: [] });
      await act(async () => {
        resolveCreate({
          ok: false,
          status: 503,
          json: async () => ({ detail: "host unavailable" }),
        } as unknown as Response);
      });
      await waitFor(() => expect(removeLocalConversationMock).toHaveBeenCalledWith(tempConvId));

      renderLanding();
      expect(screen.getByTestId("new-chat-landing-input")).toHaveValue(corrected);
      expect(hydrateLocalConversationMock).not.toHaveBeenCalled();

      // A reload keeps the edited draft and never brings the link's text back.
      typeMessage(`${corrected} edited`);
      cleanup();
      resetLandingDraft();
      renderLanding();
      expect(screen.getByTestId("new-chat-landing-input")).toHaveValue(`${corrected} edited`);
    },
  );

  it("sends a pasted chip's file once after its create fails and the prompt is resubmitted", async () => {
    resetCodeMirrorComposerLoadForTests(async () => CodeMirrorModule);
    onTestFinished(() => resetCodeMirrorComposerLoadForTests());
    const tempConvId = "temp:cccccccccccccccccccccccccccccccc";
    let resolveCreate!: (response: Response) => void;
    vi.mocked(authenticatedFetch).mockReturnValueOnce(
      new Promise<Response>((resolve) => {
        resolveCreate = resolve;
      }) as ReturnType<typeof authenticatedFetch>,
    );
    beginLocalConversationMock.mockReturnValue({
      tempConvId,
      pendingMsgTempId: "pend_chip",
      createToken: "cccccccccccccccccccccccccccccccc",
    });
    renderLanding([], { features: { chat_composer_codemirror: true } });
    await waitFor(() =>
      expect(document.querySelector('[data-composer-engine="codemirror"]')).not.toBeNull(),
    );
    await waitForWorkspaceSeed();
    const shot = new File([new Uint8Array(10)], "shot.png", { type: "image/png" });
    fireEvent.paste(screen.getByTestId("new-chat-landing-input"), {
      clipboardData: {
        items: [{ kind: "file", type: "image/png", getAsFile: () => shot }],
        getData: () => "",
      },
    });
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    cleanup();

    // Stop leaves the submitted message as the temporary draft, its file in the tray.
    setSessionDraft(tempConvId, { text: "@shot.png", files: [shot] });
    hasPendingLocalMessageMock.mockReturnValue(false);
    await act(async () => {
      resolveCreate({
        ok: false,
        status: 503,
        json: async () => ({ detail: "host unavailable" }),
      } as unknown as Response);
    });
    await waitFor(() => expect(removeLocalConversationMock).toHaveBeenCalledWith(tempConvId));

    renderLanding([], { features: { chat_composer_codemirror: true } });
    await waitForWorkspaceSeed();
    beginLocalConversationMock.mockReturnValue({
      tempConvId: "temp:dddddddddddddddddddddddddddddddd",
      pendingMsgTempId: "pend_retry",
      createToken: "dddddddddddddddddddddddddddddddd",
    });
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_retry" }),
    } as unknown as Response);
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await waitFor(() => expect(hydrateLocalConversationMock).toHaveBeenCalled());
    const sentCall = hydrateLocalConversationMock.mock.calls.at(-1)!;
    expect(sentCall[3]).toBe("@shot.png");
    const sentFiles = sentCall[4] as File[];
    expect(sentFiles).toHaveLength(1);
    expect(sentFiles[0]).toBe(shot);
  });

  it("does not restore a submitted prompt while creation is pending", async () => {
    const tempConvId = "temp:dddddddddddddddddddddddddddddddd";
    let resolveCreate!: (response: Response) => void;
    vi.mocked(authenticatedFetch).mockReturnValueOnce(
      new Promise<Response>((resolve) => {
        resolveCreate = resolve;
      }) as ReturnType<typeof authenticatedFetch>,
    );
    beginLocalConversationMock.mockReturnValue({
      tempConvId,
      pendingMsgTempId: "pend_inflight",
      createToken: "dddddddddddddddddddddddddddddddd",
    });
    searchParams = new URLSearchParams("prompt=First+request");
    renderLanding();
    await waitForWorkspaceSeed();
    expect(screen.getByTestId("new-chat-landing-input")).toHaveValue("First request");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    cleanup();

    // "New session" while the first create is still pending: nothing to restore.
    searchParams = new URLSearchParams();
    renderLanding();
    expect(screen.getByTestId("new-chat-landing-input")).toHaveValue("");
    await act(async () => {
      resolveCreate({ ok: true, json: async () => ({ id: "conv_first" }) } as unknown as Response);
    });
    await waitFor(() => expect(hydrateLocalConversationMock).toHaveBeenCalled());
    expect(screen.getByTestId("new-chat-landing-input")).toHaveValue("");
  });

  it("restores the recovered temp-draft files onto the still-mounted landing after a failed create", async () => {
    // The create is rejected while the landing is still on screen, and the
    // optimistic temp conversation accumulated its own draft meanwhile. The
    // recovered draft (submitted draft + temp draft) must be restored onto
    // the live composer — a missing restore would leave only the submitted
    // chip and go red here, unlike the unmount path where the remount
    // re-seeds from the stashed draft either way.
    const tempConvId = "temp:cccccccccccccccccccccccccccccccc";
    let resolveCreate!: (response: Response) => void;
    vi.mocked(authenticatedFetch).mockReturnValueOnce(
      new Promise<Response>((resolve) => {
        resolveCreate = resolve;
      }) as ReturnType<typeof authenticatedFetch>,
    );
    beginLocalConversationMock.mockReturnValue({
      tempConvId,
      pendingMsgTempId: "pend_restore",
      createToken: "cccccccccccccccccccccccccccccccc",
    });

    renderLanding();
    await waitForWorkspaceSeed();
    typeMessage("original task");
    const submitted = new File(["hello"], "notes.txt", { type: "text/plain" });
    fireEvent.change(screen.getByTestId("new-chat-landing-file-input"), {
      target: { files: [submitted] },
    });
    expect(screen.getByText("notes.txt")).toBeTruthy();
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));

    // A file the landing composer never had lands in the temp draft.
    const carried = new File(["world"], "extra.txt", { type: "text/plain" });
    act(() => {
      setSessionDraft(tempConvId, { text: "more context", files: [carried] });
    });
    await act(async () => {
      resolveCreate({
        ok: false,
        status: 503,
        json: async () => ({ detail: "host unavailable" }),
      } as unknown as Response);
    });

    await waitFor(() => expect(screen.getByText("extra.txt")).toBeTruthy());
    expect(screen.getByText("notes.txt")).toBeTruthy();
    expect(screen.getByTestId("new-chat-landing-input")).toHaveValue(
      "original task\n\nmore context",
    );
  });

  it("keeps a failed create's restored draft when a newer create succeeds", async () => {
    let resolveFirst!: (response: Response) => void;
    let resolveSecond!: (response: Response) => void;
    vi.mocked(authenticatedFetch)
      .mockReturnValueOnce(
        new Promise<Response>((resolve) => {
          resolveFirst = resolve;
        }) as ReturnType<typeof authenticatedFetch>,
      )
      .mockReturnValueOnce(
        new Promise<Response>((resolve) => {
          resolveSecond = resolve;
        }) as ReturnType<typeof authenticatedFetch>,
      );
    beginLocalConversationMock
      .mockReturnValueOnce({
        tempConvId: "temp:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        pendingMsgTempId: "pend_a",
        createToken: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      })
      .mockReturnValueOnce({
        tempConvId: "temp:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
        pendingMsgTempId: "pend_b",
        createToken: "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
      });

    renderLanding();
    await waitForWorkspaceSeed();
    typeMessage("restore this draft");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    cleanup();

    renderLanding();
    await waitForWorkspaceSeed();
    typeMessage("newer successful create");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(2));
    expect(pushMatchers).toHaveLength(2);
    const firstRow = {
      id: "conv_first",
      parent_session_id: null,
      labels: { "omnigent.client_create_token": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" },
    };
    const secondRow = {
      id: "conv_second",
      parent_session_id: null,
      labels: { "omnigent.client_create_token": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb" },
    };
    expect(pushMatchers[0]?.(firstRow)).toBe(true);
    expect(pushMatchers[0]?.(secondRow)).toBe(false);
    expect(pushMatchers[1]?.(firstRow)).toBe(false);
    expect(pushMatchers[1]?.(secondRow)).toBe(true);
    cleanup();

    resolveFirst({
      ok: false,
      status: 500,
      json: async () => ({ detail: "first create failed" }),
    } as unknown as Response);
    await waitFor(() =>
      expect(removeLocalConversationMock).toHaveBeenCalledWith(
        "temp:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      ),
    );

    resolveSecond({
      ok: true,
      json: async () => ({ id: "conv_second" }),
    } as unknown as Response);
    await waitFor(() =>
      expect(hydrateLocalConversationMock).toHaveBeenCalledWith(
        "temp:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
        "conv_second",
        "ag_hello",
        "newer successful create",
        [],
        "pend_b",
        null,
        // Hydration navigates through a wrapper that keeps the page's query.
        expect.any(Function),
        expect.any(Function),
        undefined,
        false,
      ),
    );

    renderLanding();
    expect(screen.getByTestId("new-chat-landing-input")).toHaveValue("restore this draft");
  });

  it("records the launched workspace under its host without corrupting other recents", async () => {
    // Write-back hygiene for omnigent:recent-workspaces: the launched path
    // moves to the front of ITS host's list (deduplicated, not appended
    // twice), and other hosts' lists survive untouched. A corrupted or
    // cross-host write here is what later feeds recent[0] into the composer's
    // generic workspace seeding.
    localStorage.setItem(
      RECENT_KEY,
      JSON.stringify({
        host_1: ["/Users/corey/projects/other", SEEDED_WORKSPACE],
        host_2: ["/srv/elsewhere"],
      }),
    );
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);

    renderLanding();
    // The auto-seed takes the most-recent path for host_1.
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("other"),
    );
    typeMessage("inspect the repo");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await waitFor(() => expect(navigateMock).toHaveBeenCalledWith("/c/conv_new"));

    const stored = JSON.parse(localStorage.getItem(RECENT_KEY) ?? "{}") as Record<string, string[]>;
    // Launched path stays a single front entry — re-launching the same
    // workspace must not insert a duplicate or reorder the rest.
    expect(stored.host_1).toEqual(["/Users/corey/projects/other", SEEDED_WORKSPACE]);
    // Another host's recents are untouched by the write-back.
    expect(stored.host_2).toEqual(["/srv/elsewhere"]);
  });

  it("opens the session on the stream's announcement instead of waiting for the create", async () => {
    // POST /v1/sessions doesn't answer until the host has spawned a runner — a
    // process boot, seconds of it — but the session row exists, and is
    // announced on the updates stream, almost immediately. Hold the POST open
    // for the whole test: if the screen still routes, it routed on the
    // announcement, which is the entire point.
    vi.mocked(authenticatedFetch).mockReturnValueOnce(
      new Promise<Response>(() => {}) as ReturnType<typeof authenticatedFetch>,
    );

    renderLanding();
    await waitForWorkspaceSeed();
    typeMessage("inspect the repo");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() => expect(announcePushedSession).not.toBeNull());
    const [, createInit] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    const token = JSON.parse(createInit.body as string).labels["omnigent.client_create_token"];
    act(() =>
      announcePushedSession?.({
        id: "conv_pushed",
        parent_session_id: null,
        labels: { "omnigent.client_create_token": token },
      }),
    );

    await waitFor(() => expect(navigateMock).toHaveBeenCalledWith("/c/conv_pushed"));
    // The first message is handed off under the same id. That coupling is why
    // the id has to be RIGHT and not merely early — a wrong one would post the
    // user's message into somebody else's conversation.
    expect(setPendingInitialPromptMock).toHaveBeenCalledWith(
      "conv_pushed",
      expect.objectContaining({ text: "inspect the repo" }),
    );
  });

  it("recognizes only the session it just asked for among the stream's pushes", async () => {
    vi.mocked(authenticatedFetch).mockReturnValueOnce(
      new Promise<Response>(() => {}) as ReturnType<typeof authenticatedFetch>,
    );

    renderLanding(["conv_existing"]);
    await waitForWorkspaceSeed();
    typeMessage("inspect the repo");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() => expect(pushMatchers).toHaveLength(1));
    const isOurs = pushMatchers[0]!;
    const [, createInit] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    const token = JSON.parse(createInit.body as string).labels["omnigent.client_create_token"];
    const ours: SessionListWireItem = {
      id: "conv_mine",
      parent_session_id: null,
      labels: { "omnigent.client_create_token": token },
    };
    expect(isOurs(ours)).toBe(true);

    expect(
      isOurs({
        ...ours,
        labels: { "omnigent.client_create_token": "ffffffffffffffffffffffffffffffff" },
      }),
    ).toBe(false);
    expect(isOurs({ ...ours, labels: undefined })).toBe(false);
    expect(isOurs({ ...ours, parent_session_id: "conv_parent" })).toBe(false);
  });

  it("shows a busy spinner on the submit button while the create is in flight", async () => {
    // The create awaits the backend (session bootstrap + worktree setup) before
    // navigating, so the landing screen lingers for the whole round-trip. Hold
    // the POST open with a deferred promise to freeze that window, and assert
    // the submit button flips to a busy/spinning state so the click reads as
    // "working", not "frozen". Without feedback the button just goes inert and
    // the message sits in the composer, so the user thinks nothing was sent.
    let resolveCreate!: (res: Response) => void;
    vi.mocked(authenticatedFetch).mockReturnValueOnce(
      new Promise<Response>((resolve) => {
        resolveCreate = resolve;
      }) as ReturnType<typeof authenticatedFetch>,
    );

    renderLanding();
    await waitForWorkspaceSeed();
    typeMessage("inspect the repo");

    const submit = screen.getByTestId("new-chat-landing-submit");
    // Before submitting, the button is idle: enabled, not busy, arrow (no spin).
    expect(submit).not.toBeDisabled();
    expect(submit).toHaveAttribute("aria-busy", "false");
    expect(submit.querySelector(".animate-spin")).toBeNull();

    fireEvent.click(submit);

    // While the POST is pending the button is disabled + aria-busy, its label
    // reflects the in-flight state, and the spinner icon is mounted.
    await waitFor(() => expect(submit).toBeDisabled());
    expect(submit).toHaveAttribute("aria-busy", "true");
    expect(submit).toHaveAttribute("aria-label", "Starting session");
    expect(submit.querySelector(".animate-spin")).not.toBeNull();
    // Navigation hasn't happened yet — we're still in the "frozen" window.
    expect(navigateMock).not.toHaveBeenCalled();

    // Let the backend respond: the flow completes and navigates away.
    resolveCreate({ ok: true, json: async () => ({ id: "conv_new" }) } as unknown as Response);
    await waitFor(() => expect(navigateMock).toHaveBeenCalledWith("/c/conv_new"));
  });

  it("keeps the seeded working directory when the already-selected host is re-picked", async () => {
    renderLanding();
    await waitForWorkspaceSeed();

    // The first online host auto-selects, so the menu row the user is most
    // likely to click is the one that's already active. Re-picking it must
    // not clear the seeded directory: selectHost used to setWorkspace("")
    // unconditionally, and on a same-host pick none of the seeding effect's
    // inputs (host id, recents, derived home) change, so nothing ever
    // re-filled the field — the chip dropped back to its empty placeholder.
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-host-host_1"));

    expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("foo");
  });

  it("does not create a session when Enter is pressed with an empty message", async () => {
    // Host, agent and workspace all seed automatically, so the only thing
    // gating submit is a non-empty message. The Send button is disabled in
    // this state, but Enter calls handleCreate() directly — its guard must
    // mirror canSubmit (the disabled condition) or this path POSTs a
    // blank-prompt session behind the disabled button. Regression for the
    // empty-message bug.
    renderLanding();
    await waitForWorkspaceSeed();

    // Submit button reflects the gate: disabled while the message is empty.
    expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled();

    // Enter on the empty textarea must be a no-op, not a create.
    fireEvent.keyDown(screen.getByTestId("new-chat-landing-input"), { key: "Enter" });

    // No POST fired and no navigation happened — the guard short-circuited.
    // Before the fix the old guard (host/agent/workspace/creating only) let
    // this through and created an unintended empty session.
    expect(authenticatedFetch).not.toHaveBeenCalled();
    expect(navigateMock).not.toHaveBeenCalled();
  });

  it("does not create a session when Enter confirms active IME composition", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    const input = screen.getByTestId("new-chat-landing-input");
    fireEvent.compositionStart(input);
    fireEvent.change(input, { target: { value: "オムニジェント" } });

    fireEvent.keyDown(input, { key: "Enter" });
    expect(authenticatedFetch).not.toHaveBeenCalled();
    expect(navigateMock).not.toHaveBeenCalled();

    fireEvent.compositionEnd(input);
    fireEvent.keyDown(input, { key: "Enter" });

    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(navigateMock).toHaveBeenCalledWith("/c/conv_new"));
  });

  it("does not create a session when Enter carries the IME keyCode 229 fallback", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    const input = screen.getByTestId("new-chat-landing-input");
    fireEvent.change(input, { target: { value: "omnigent" } });

    fireEvent.keyDown(input, { key: "Enter", keyCode: 229 });
    expect(authenticatedFetch).not.toHaveBeenCalled();
    expect(navigateMock).not.toHaveBeenCalled();

    fireEvent.keyDown(input, { key: "Enter" });

    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(navigateMock).toHaveBeenCalledWith("/c/conv_new"));
  });

  it("hands the sanitized message to the chatStore, not the create body", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    // Surrounding whitespace + an embedded control char (\x07 bell) prove the
    // screen sanitizes the message before handing it off.
    typeMessage("  - read the README\x07\n  - refactor  ");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));

    const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    const body = JSON.parse(init.body as string);
    // Anchor on a required field so the absence checks below can't pass
    // vacuously against a malformed/empty body.
    expect(body.agent_id).toBe("ag_hello");
    // The prompt must NOT ride in the create body: for host sessions
    // initial_items are persisted history-only and never fire a turn, so the
    // agent would never respond. It goes through the normal message path from
    // ChatPage instead.
    expect(body.initialPrompt).toBeUndefined();
    expect(body.initial_items).toBeUndefined();

    // It's stashed in the chatStore (keyed by the new conversation id),
    // control-char-stripped with list indentation intact, for ChatPage to send.
    await waitFor(() =>
      expect(setPendingInitialPromptMock).toHaveBeenCalledWith("conv_new", {
        text: "  - read the README\n  - refactor",
        skill: null,
        files: [],
      }),
    );
    expect(navigateMock).toHaveBeenCalledWith("/c/conv_new");
  });

  it("hands a pasted chip's file to the first message on the CodeMirror prompt", async () => {
    resetCodeMirrorComposerLoadForTests(async () => CodeMirrorModule);
    onTestFinished(() => resetCodeMirrorComposerLoadForTests());
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);

    renderLanding([], { features: { chat_composer_codemirror: true } });
    await waitFor(() =>
      expect(document.querySelector('[data-composer-engine="codemirror"]')).not.toBeNull(),
    );
    await waitForWorkspaceSeed();
    const shot = new File([new Uint8Array(10)], "shot.png", { type: "image/png" });
    const items = [{ kind: "file", type: "image/png", getAsFile: () => shot }];
    fireEvent.paste(screen.getByTestId("new-chat-landing-input"), {
      clipboardData: { items, getData: () => "" },
    });
    expect(screen.getByTestId("composer-mention-token").textContent).toBe("@shot.png");
    expect(screen.getByAltText("shot.png")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await waitFor(() =>
      expect(setPendingInitialPromptMock).toHaveBeenCalledWith(
        "conv_new",
        expect.objectContaining({ files: [shot] }),
      ),
    );
  });

  it("leaves a pasted chip as plain text when its tile's X removes the file", async () => {
    resetCodeMirrorComposerLoadForTests(async () => CodeMirrorModule);
    onTestFinished(() => resetCodeMirrorComposerLoadForTests());
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    renderLanding([], { features: { chat_composer_codemirror: true } });
    await waitFor(() =>
      expect(document.querySelector('[data-composer-engine="codemirror"]')).not.toBeNull(),
    );
    await waitForWorkspaceSeed();
    const shot = new File([new Uint8Array(10)], "shot.png", { type: "image/png" });
    fireEvent.paste(screen.getByTestId("new-chat-landing-input"), {
      clipboardData: {
        items: [{ kind: "file", type: "image/png", getAsFile: () => shot }],
        getData: () => "",
      },
    });

    fireEvent.click(screen.getByRole("button", { name: "Remove shot.png" }));
    expect(composerTargetOf(screen.getByTestId("new-chat-landing-input"))!.value).toBe(
      "@shot.png ",
    );
    expect(screen.queryByTestId("composer-mention-token")).toBeNull();
    expect(screen.queryByAltText("shot.png")).toBeNull();

    // The first message carries the literal reference and no file.
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await waitFor(() =>
      expect(setPendingInitialPromptMock).toHaveBeenCalledWith(
        "conv_new",
        expect.objectContaining({ text: "@shot.png", files: [] }),
      ),
    );
  });

  it("keeps one file per pasted chip when creation fails with the launcher still mounted", async () => {
    resetCodeMirrorComposerLoadForTests(async () => CodeMirrorModule);
    onTestFinished(() => resetCodeMirrorComposerLoadForTests());
    // No temporary conversation: the failure returns the draft to the launcher that is still mounted.
    beginLocalConversationMock.mockReturnValue(null);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: false,
      status: 503,
      json: async () => ({ detail: "host unavailable" }),
    } as unknown as Response);
    renderLanding([], { features: { chat_composer_codemirror: true } });
    await waitFor(() =>
      expect(document.querySelector('[data-composer-engine="codemirror"]')).not.toBeNull(),
    );
    await waitForWorkspaceSeed();
    const shot = new File([new Uint8Array(10)], "shot.png", { type: "image/png" });
    fireEvent.paste(screen.getByTestId("new-chat-landing-input"), {
      clipboardData: {
        items: [{ kind: "file", type: "image/png", getAsFile: () => shot }],
        getData: () => "",
      },
    });
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(screen.getAllByAltText("shot.png").length).toBeGreaterThan(0));
    // The restored draft keeps the typed @shot.png text and one tray file for the chip.
    expect(composerTargetOf(screen.getByTestId("new-chat-landing-input"))!.value.trim()).toBe(
      "@shot.png",
    );
    expect(screen.getAllByAltText("shot.png")).toHaveLength(1);
  });

  it("carries a pasted chip's file into a new session from an unavailable sibling", async () => {
    resetCodeMirrorComposerLoadForTests(async () => CodeMirrorModule);
    onTestFinished(() => resetCodeMirrorComposerLoadForTests());
    searchParams = new URLSearchParams("sibling=source");
    let sourceGone = false;
    vi.mocked(authenticatedFetch).mockImplementation(async (url) => {
      if (String(url).startsWith("/v1/sessions/source?")) {
        if (sourceGone)
          return new Response(JSON.stringify({ detail: "Not found" }), { status: 404 });
        return new Response(
          JSON.stringify({
            id: "source",
            title: "Source",
            host_id: "host_1",
            workspace: SEEDED_WORKSPACE,
            agent_id: "ag_hello",
            permission_level: 4,
            labels: {},
            items: [],
          }),
        );
      }
      return new Promise<Response>(() => {});
    });
    const info = { features: { chat_composer_codemirror: true }, sibling_sessions: true };
    renderLanding([], info);
    await waitFor(() =>
      expect(document.querySelector('[data-composer-engine="codemirror"]')).not.toBeNull(),
    );
    await waitForWorkspaceSeed();
    const shot = new File([new Uint8Array(10)], "shot.png", { type: "image/png" });
    fireEvent.paste(screen.getByTestId("new-chat-landing-input"), {
      clipboardData: {
        items: [{ kind: "file", type: "image/png", getAsFile: () => shot }],
        getData: () => "",
      },
    });
    // Leaving the unsubmitted sibling launcher keeps its draft, chip included, for the source.
    cleanup();

    sourceGone = true;
    renderLanding([], info);
    fireEvent.click(await screen.findByRole("button", { name: "Continue in a new session" }));

    const handoffUrl = String(navigateMock.mock.calls.at(-1)![0]);
    const token = new URL(handoffUrl, "http://localhost").searchParams.get("handoff");
    expect(token).not.toBeNull();
    expect(peekNewSessionHandoff(token)!.text.trim()).toBe("@shot.png");
    expect(peekNewSessionHandoff(token)!.files).toEqual([shot]);
    expect(peekNewSessionHandoff(token)!.files[0]!.name).toBe("shot.png");
  });

  it("stashes the first prompt as the session's optimistic label", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    typeMessage("  read the README\nand refactor  ");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    // The sidebar reads this while the server's seed title is still in
    // flight — same whitespace-collapsed text the seed will carry, so the
    // swap is invisible.
    await waitFor(() =>
      expect(getOptimisticTitle("conv_new")).toBe("read the README and refactor"),
    );
    expect(navigateMock).toHaveBeenCalledWith("/c/conv_new");
  });

  it("carries attached files into the chatStore handoff", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    const file = new File(["x"], "diagram.png", { type: "image/png" });
    fireEvent.change(screen.getByTestId("new-chat-landing-file-input"), {
      target: { files: [file] },
    });
    typeMessage("what is in this image?");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    // The picked File rides the pending-prompt handoff so ChatPage's
    // auto-dispatched first turn sends it — files never go in the create
    // body (same reason as the prompt text: initial_items never fire a turn).
    await waitFor(() =>
      expect(setPendingInitialPromptMock).toHaveBeenCalledWith("conv_new", {
        text: "what is in this image?",
        skill: null,
        files: [file],
      }),
    );
  });

  it("enables Send for a file-only draft and creates the session without text", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();

    // An attached image alone is a sendable draft: the send path omits the
    // input_text block for blank text, so nothing downstream needs typing.
    const file = new File(["x"], "screenshot.png", { type: "image/png" });
    fireEvent.change(screen.getByTestId("new-chat-landing-file-input"), {
      target: { files: [file] },
    });

    const submit = screen.getByTestId("new-chat-landing-submit");
    await waitFor(() => expect(submit).toBeEnabled());
    fireEvent.click(submit);

    await waitFor(() =>
      expect(setPendingInitialPromptMock).toHaveBeenCalledWith("conv_new", {
        text: "",
        skill: null,
        files: [file],
      }),
    );
  });

  it("hands a bundled-skill first message off as a structured invocation", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    setAgents([
      agent({
        skills: [{ name: "review-pr", description: "Review a pull request" }],
      }),
    ]);

    renderLanding();
    await waitForWorkspaceSeed();
    typeMessage("/review-pr 123 focus on auth");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    // The skill payload is what ChatPage's auto-send keys off to post a
    // slash_command instead of a plain message. If matching regressed (or
    // the handoff dropped the skill), the agent would receive literal
    // "/review-pr 123 focus on auth" text — the original bug.
    await waitFor(() =>
      expect(setPendingInitialPromptMock).toHaveBeenCalledWith("conv_new", {
        text: "/review-pr 123 focus on auth",
        skill: { name: "review-pr", args: "123 focus on auth" },
        files: [],
      }),
    );
  });

  it("runs a workflow from the + menu as the session's first message", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    setAgents([agent({ skills: [{ name: "workflow", description: "Plan and run a workflow" }] })]);

    renderLanding([], { features: { workflows: true } });
    await waitForWorkspaceSeed();
    typeMessage("Add retries");
    fireEvent.pointerDown(screen.getByRole("button", { name: "Add" }), { button: 0 });
    fireEvent.click(screen.getByTestId("composer-workflow-action"));
    // The draft becomes the description, since the workflow message replaces it.
    expect(await screen.findByTestId("workflow-dialog-description")).toHaveValue("Add retries");
    fireEvent.click(screen.getByTestId("workflow-dialog-run"));

    const args = `Add retries\n\n${REVIEW_PLAN_FIRST}`;
    await waitFor(() =>
      expect(setPendingInitialPromptMock).toHaveBeenCalledWith("conv_new", {
        text: `/workflow ${args}`,
        skill: { name: "workflow", args },
        files: [],
      }),
    );
  });

  it("keeps an unknown slash command as plain text (no skill payload)", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    setAgents([
      agent({
        skills: [{ name: "review-pr", description: "Review a pull request" }],
      }),
    ]);

    renderLanding();
    await waitForWorkspaceSeed();
    // Unknown names fall through to plain text, as in the session composer.
    typeMessage("/typo do something");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() =>
      expect(setPendingInitialPromptMock).toHaveBeenCalledWith("conv_new", {
        text: "/typo do something",
        skill: null,
        files: [],
      }),
    );
  });

  it("keeps slash text plain for native terminal agents", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    // A native agent with a (hypothetical) bundled skill of the same name:
    // the vendor CLI interprets slash commands itself, so the handoff must
    // not intercept them even when the name would match.
    setAgents([
      agent({
        id: "ag_claude",
        name: "claude-native-ui",
        display_name: "Claude Code",
        harness: "claude-native",
        skills: [{ name: "review-pr", description: "Review a pull request" }],
      }),
    ]);

    renderLanding();
    await waitForWorkspaceSeed();
    typeMessage("/review-pr 123");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() =>
      expect(setPendingInitialPromptMock).toHaveBeenCalledWith("conv_new", {
        text: "/review-pr 123",
        skill: null,
        files: [],
      }),
    );
  });

  it("records the sanitized prompt in composer history for ArrowUp recall in the new chat", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    // Same sanitization vehicle as the chatStore handoff test — the history
    // entry must be the SENT prompt (control-char stripped), so a
    // recall + resend reproduces exactly what was sent.
    typeMessage("  read the README\x07 and refactor  ");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() => expect(navigateMock).toHaveBeenCalledWith("/c/conv_new"));
    // appendPromptHistoryEntry is unmocked, so it really wrote to conv_new's
    // scoped key — the one the chat composer reads once bound to that session.
    const history = JSON.parse(localStorage.getItem(PROMPT_HISTORY_KEY) ?? "[]");
    // The stored entry is the SANITIZED prompt: the \x07 bell is gone (proving
    // sanitizeInitialPrompt ran — a bare trim would have kept it) and the
    // indentation is preserved. So a recall + resend reproduces
    // exactly what was sent, not the raw keystrokes.
    expect(history[0]).not.toContain("\x07");
    expect(history).toEqual(["  read the README and refactor"]);
  });

  it("attaches terminal-wrapper labels when the claude-native agent is chosen", async () => {
    setAgents([agent({ id: "ag_native", name: "claude-native-ui", display_name: "Claude Code" })]);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_native" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    typeMessage("do the thing");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));

    const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    const body = JSON.parse(init.body as string);
    // The claude-native session opens terminal-first; these labels are what
    // the UI keys off to render the terminal wrapper. Dropping them would make
    // a native Claude Code session render as a plain chat.
    expect(body.labels).toEqual({
      "omnigent.ui": "terminal",
      "omnigent.wrapper": "claude-code-native-ui",
      "omnigent.client_create_token": expect.stringMatching(/^[0-9a-f]{32}$/),
      ...composerContextToLabels({
        workingDirectory: { kind: "selected", path: SEEDED_WORKSPACE },
        worktree: { kind: "none" },
      }),
    });
  });

  it("attaches terminal-wrapper labels when the antigravity-native agent is chosen", async () => {
    setAgents([
      agent({ id: "ag_agy", name: "antigravity-native-ui", display_name: "Antigravity" }),
    ]);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_agy" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    typeMessage("do the thing");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));

    const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    const body = JSON.parse(init.body as string);
    // antigravity-native opens terminal-first too; the wrapper value is the
    // agent name (unlike claude, whose wrapper is "claude-code-native-ui").
    // The runner/server key off exactly this value to boot the agy terminal.
    expect(body.labels).toEqual({
      "omnigent.ui": "terminal",
      "omnigent.wrapper": "antigravity-native-ui",
      "omnigent.client_create_token": expect.stringMatching(/^[0-9a-f]{32}$/),
      ...composerContextToLabels({
        workingDirectory: { kind: "selected", path: SEEDED_WORKSPACE },
        worktree: { kind: "none" },
      }),
    });
  });

  it("posts --permission-mode <mode> when a non-default mode is picked for claude-native", async () => {
    setAgents([agent({ id: "ag_native", name: "claude-native-ui", display_name: "Claude Code" })]);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_native" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    // The hand dropdown's selection must travel as Claude's two-token CLI flag.
    pickPermissionOption("bypassPermissions");
    // Permissions stay separate from the agent/model trigger.
    expect(screen.getByTestId("new-chat-landing-agent-select").textContent).not.toContain("(");
    typeMessage("go");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    const body = JSON.parse(init.body as string);
    // Exactly the two-token flag pair Claude expects. A wrong value (or a
    // bare single token) means the runner would launch claude with the wrong
    // permission mode.
    expect(body.terminal_launch_args).toEqual(["--permission-mode", "bypassPermissions"]);
    expect(
      JSON.parse(localStorage.getItem("omnigent:last-mode-by-harness") ?? "{}")["claude-native"]
        ?.mode,
    ).toBe("bypassPermissions");
  });

  it("seeds the permission mode from the last pick for claude-native on a new session", async () => {
    // A returning user's last pick for this harness is on record; the new
    // session must auto-fill it (the "Mode:" pill reflects it) and post it
    // WITHOUT the user re-opening the pill.
    localStorage.setItem(
      "omnigent:last-mode-by-harness",
      JSON.stringify({ "claude-native": { mode: "plan" } }),
    );
    setAgents([agent({ id: "ag_native", name: "claude-native-ui", display_name: "Claude Code" })]);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_native" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    // Seeded without opening the picker — submitting proves the state was
    // pre-filled from storage and rides along to the create.
    typeMessage("go");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    const body = JSON.parse(init.body as string);
    expect(body.terminal_launch_args).toEqual(["--permission-mode", "plan"]);
  });

  it.each([
    {
      harness: "codex-native",
      agentName: "codex-native-ui",
      displayName: "Codex",
      mode: "full-access",
      expectedArgs: ["--sandbox", "danger-full-access", "--ask-for-approval", "never"],
    },
    {
      harness: "cursor-native",
      agentName: "cursor-native-ui",
      displayName: "Cursor",
      mode: "plan",
      expectedArgs: ["--mode", "plan"],
    },
    {
      harness: "antigravity-native",
      agentName: "antigravity-native-ui",
      displayName: "Antigravity",
      mode: "skip",
      expectedArgs: ["--dangerously-skip-permissions"],
    },
  ])("seeds the last launched mode for $harness", async (testCase) => {
    localStorage.setItem(
      "omnigent:last-mode-by-harness",
      JSON.stringify({ [testCase.harness]: { mode: testCase.mode } }),
    );
    setAgents([
      agent({
        id: `ag_${testCase.harness}`,
        name: testCase.agentName,
        display_name: testCase.displayName,
      }),
    ]);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: `conv_${testCase.harness}` }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    typeMessage("go");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string).terminal_launch_args).toEqual(testCase.expectedArgs);
  });

  it("persists the picked permission mode for claude-native so the next session seeds it", async () => {
    setAgents([agent({ id: "ag_native", name: "claude-native-ui", display_name: "Claude Code" })]);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_native" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    pickPermissionOption("acceptEdits");
    typeMessage("go");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    // The successfully-created session leaves its launched mode as the next
    // session's default.
    await waitFor(() =>
      expect(
        JSON.parse(localStorage.getItem("omnigent:last-mode-by-harness") ?? "{}")["claude-native"]
          ?.mode,
      ).toBe("acceptEdits"),
    );
  });

  it("persists Codex bypass so the next session shows it instead of Default", async () => {
    setAgents([agent({ id: "ag_codex", name: "codex-native-ui", display_name: "Codex" })]);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_codex" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    pickPermissionOption("bypass");
    typeMessage("go");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() =>
      expect(
        JSON.parse(localStorage.getItem("omnigent:last-mode-by-harness") ?? "{}")["codex-native"]
          ?.mode,
      ).toBe("bypass"),
    );

    cleanup();
    renderLanding();
    await waitForWorkspaceSeed();
    expect(screen.getByTestId("new-chat-landing-permission-chip")).toHaveAccessibleName(
      "Permission mode: Bypass approvals & sandbox",
    );
  });

  it("does not leak one harness's mode onto another harness", async () => {
    // Codex has a pick on record; selecting Claude Code (no pick) must stay on
    // its default — modes are keyed per harness, not shared.
    localStorage.setItem(
      "omnigent:last-mode-by-harness",
      JSON.stringify({ "codex-native": { mode: "full-access" } }),
    );
    setAgents([agent({ id: "ag_native", name: "claude-native-ui", display_name: "Claude Code" })]);

    renderLanding();
    await waitForWorkspaceSeed();
    // Claude's hand menu stays on Manual and never offers Codex approval presets.
    expect(screen.getByTestId("new-chat-landing-permission-chip")).toHaveAccessibleName(
      "Permission mode: Manual",
    );
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-permission-chip"), { button: 0 });
    expect(screen.getByTestId("new-chat-landing-permission-option-default")).toHaveTextContent(
      "Manual",
    );
    expect(screen.queryByTestId("new-chat-landing-permission-option-full-access")).toBeNull();
    expect(screen.queryByTestId("new-chat-landing-permission-option-bypass")).toBeNull();
  });

  it("posts no launch args for opencode-native, even after a codex full-access pick", async () => {
    // OpenCode declares no mode capability (no permission picker) — `opencode
    // attach` has no permission/sandbox CLI flag, and emitting Codex's
    // `--sandbox`/`--ask-for-approval` presets is exactly what crashed the TUI.
    // So a "Full access" pick on Codex must NOT bleed into OpenCode's launch:
    // switching to OpenCode posts no terminal_launch_args at all.
    setAgents([
      agent({ id: "ag_codex", name: "codex-native-ui", display_name: "Codex" }),
      agent({ id: "ag_opencode", name: "opencode-native-ui", display_name: "OpenCode" }),
    ]);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_opencode" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    pickPermissionOption("full-access");

    // Switch to OpenCode by clicking its row. It has no mode knobs, so no gear
    // shows for it — its launch posts no terminal_launch_args.
    selectAgent("ag_opencode");

    typeMessage("go");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    const body = JSON.parse(init.body as string);
    expect(body.labels?.["omnigent.wrapper"]).toBe("opencode-native-ui");
    expect(body.terminal_launch_args).toBeUndefined();
  });

  it("records the launched harness so the picker can promote it later", async () => {
    // The picker promotes previously-launched harnesses out of "More"; this is
    // the write half of that contract. OpenCode isn't fully supported, so
    // without this record it would stay behind "More" forever.
    setAgents([
      agent({ id: "ag_native", name: "claude-native-ui", display_name: "Claude Code" }),
      agent({ id: "ag_opencode", name: "opencode-native-ui", display_name: "OpenCode" }),
    ]);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_opencode" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    expect(localStorage.getItem("omnigent:recent-harnesses")).toBeNull();

    selectAgent("ag_opencode");
    typeMessage("go");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    // Stored under the canonical harness id, not the agent name or wrapper.
    await waitFor(() =>
      expect(JSON.parse(localStorage.getItem("omnigent:recent-harnesses") ?? "[]")).toEqual([
        "opencode-native",
      ]),
    );
  });

  it("does not record a harness when the create fails", async () => {
    // Only a successful launch earns a primary slot — a failed create must not
    // promote the harness the user merely attempted.
    setAgents([agent({ id: "ag_opencode", name: "opencode-native-ui", display_name: "OpenCode" })]);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: false,
      status: 500,
      json: async () => ({ detail: "boom" }),
      text: async () => "boom",
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    typeMessage("go");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    expect(localStorage.getItem("omnigent:recent-harnesses")).toBeNull();
  });

  it("omits terminal_launch_args when permission mode is left at default for claude-native", async () => {
    setAgents([agent({ id: "ag_native", name: "claude-native-ui", display_name: "Claude Code" })]);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_native" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    // Untouched default mode → the pill reads as just the agent name, with
    // no "(Default)" suffix.
    expect(screen.getByTestId("new-chat-landing-agent-select").textContent).not.toContain("(");
    typeMessage("go");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    const body = JSON.parse(init.body as string);
    // Anchor on the wrapper label so the absence check below isn't vacuous
    // against a malformed body.
    expect(body.labels?.["omnigent.wrapper"]).toBe("claude-code-native-ui");
    // "Default" → no flag persisted (undefined is dropped by JSON.stringify),
    // so the runner launches claude with its own default.
    expect(body.terminal_launch_args).toBeUndefined();
  });

  it("posts --dangerously-skip-permissions when the bypass is picked for antigravity-native", async () => {
    setAgents([
      agent({ id: "ag_agy", name: "antigravity-native-ui", display_name: "Antigravity" }),
    ]);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_agy" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    pickPermissionOption("skip");
    typeMessage("go");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    const body = JSON.parse(init.body as string);
    // agy's ONLY pre-emptive control, as a bare single token. Claude's
    // `["--permission-mode", ...]` pair would be rejected by agy, which has no
    // such flag — so assert the exact spelling, not merely "some args".
    expect(body.terminal_launch_args).toEqual(["--dangerously-skip-permissions"]);
    expect(
      JSON.parse(localStorage.getItem("omnigent:last-mode-by-harness") ?? "{}")[
        "antigravity-native"
      ]?.mode,
    ).toBe("skip");
  });

  it("remembers the launched execution mode for cursor-native", async () => {
    setAgents([agent({ id: "ag_cursor", name: "cursor-native-ui", display_name: "Cursor" })]);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_cursor" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    pickPermissionOption("plan");
    typeMessage("go");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string).terminal_launch_args).toEqual(["--mode", "plan"]);
    const stored = JSON.parse(localStorage.getItem("omnigent:last-mode-by-harness") ?? "{}")[
      "cursor-native"
    ];
    expect(stored?.mode).toBe("plan");
  });

  it("omits terminal_launch_args when antigravity-native permissions are left at default", async () => {
    setAgents([
      agent({ id: "ag_agy", name: "antigravity-native-ui", display_name: "Antigravity" }),
    ]);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_agy" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    typeMessage("go");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    const body = JSON.parse(init.body as string);
    // Anchor so the absence check is not vacuous against a malformed body.
    expect(body.labels?.["omnigent.wrapper"]).toBe("antigravity-native-ui");
    // Untouched → agy keeps its own request-review prompt.
    expect(body.terminal_launch_args).toBeUndefined();
  });

  it("sends Ask as permission_mode default so it overrides an ACP spec's bypass", async () => {
    setAgents([
      agent({
        id: "ag_agy_acp",
        name: "antigravity-acp",
        display_name: "Antigravity ACP",
        harness: "antigravity-acp",
      }),
    ]);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_agy_acp" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    typeMessage("go");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string).permission_mode).toBe("default");
  });

  it.each([
    { stored: undefined, picked: "bypassPermissions", sent: "bypassPermissions" },
    { stored: "bypassPermissions", picked: undefined, sent: "bypassPermissions" },
    { stored: "yolo", picked: undefined, sent: "default" },
  ])(
    "starts an ACP chat on its last mode (stored $stored, picked $picked)",
    async ({ stored, picked, sent }) => {
      if (stored !== undefined) {
        localStorage.setItem(
          "omnigent:last-mode-by-harness",
          JSON.stringify({ "antigravity-acp": { mode: stored } }),
        );
      }
      setAgents([
        agent({
          id: "ag_agy_acp",
          name: "antigravity-acp",
          display_name: "Antigravity ACP",
          harness: "antigravity-acp",
        }),
      ]);
      vi.mocked(authenticatedFetch).mockResolvedValueOnce({
        ok: true,
        json: async () => ({ id: "conv_agy_acp" }),
      } as unknown as Response);

      renderLanding();
      await waitForWorkspaceSeed();
      if (picked !== undefined) pickPermissionOption(picked);
      typeMessage("go");
      fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

      await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
      const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
      expect(JSON.parse(init.body as string).permission_mode).toBe(sent);
      if (picked !== undefined) {
        expect(
          JSON.parse(localStorage.getItem("omnigent:last-mode-by-harness") ?? "{}")[
            "antigravity-acp"
          ]?.mode,
        ).toBe(picked);
      }
    },
  );

  it("shows a danger banner while the antigravity-native bypass is selected", async () => {
    setAgents([
      agent({ id: "ag_agy", name: "antigravity-native-ui", display_name: "Antigravity" }),
    ]);
    renderLanding();
    await waitForWorkspaceSeed();
    // agy exposes no firing pre-tool hook, so Omnigent cannot re-gate tools
    // once this is armed — the banner is the only guardrail the user gets.
    expect(screen.queryByTestId("new-chat-landing-agy-skip-banner")).toBeNull();
    pickPermissionOption("skip");
    expect(screen.getByTestId("new-chat-landing-agy-skip-banner")).toHaveAttribute("role", "alert");
    expect(screen.getByTestId("new-chat-landing-agy-skip-banner")).toHaveTextContent(
      "all tool permission prompts disabled",
    );
    pickPermissionOption("default");
    expect(screen.queryByTestId("new-chat-landing-agy-skip-banner")).toBeNull();
  });

  it("omits model + effort on create when the picker is untouched for claude-native", async () => {
    setAgents([agent({ id: "ag_native", name: "claude-native-ui", display_name: "Claude Code" })]);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_native" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    // No model/effort default is forced: leaving the picker untouched omits
    // both from the create (undefined is dropped by JSON.stringify), so Claude
    // Code launches on its own configured model rather than a UI-forced one.
    typeMessage("go");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    const body = JSON.parse(init.body as string);
    expect(body.model_override).toBeUndefined();
    expect(body.reasoning_effort).toBeUndefined();
  });

  it("rides a picked model + effort along to create for claude-native", async () => {
    setAgents([agent({ id: "ag_native", name: "claude-native-ui", display_name: "Claude Code" })]);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_native" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    // Model and effort selections apply directly from the Edit submenu.
    openAgentModels("ag_native");
    fireEvent.click(screen.getByRole("menuitemcheckbox", { name: "Opus" }));
    fireEvent.click(screen.getByRole("menuitemcheckbox", { name: "High" }));
    fireEvent.keyDown(screen.getByTestId("new-chat-landing-agent-models"), { key: "Escape" });
    typeMessage("go");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    const body = JSON.parse(init.body as string);
    expect(body.model_override).toBe("opus");
    expect(body.reasoning_effort).toBe("high");
  });

  it("rides an omni-setup model along to create for pi-native", async () => {
    setAgents([
      agent({
        id: "ag_pi",
        name: "pi-native-ui",
        display_name: "Pi",
        harness: "pi-native",
      }),
    ]);
    vi.mocked(useHostModelOptions).mockReturnValue({
      data: [
        {
          id: "omnigent-openai/system.ai.gpt-5-6-sol",
          model: "omnigent-openai/system.ai.gpt-5-6-sol",
          displayName: "GPT 5.6 Sol",
        },
        {
          id: "omnigent/databricks-claude-sonnet-4-6",
          model: "omnigent/databricks-claude-sonnet-4-6",
          displayName: "Claude Sonnet 4.6",
        },
      ],
      isLoading: false,
    } as unknown as ReturnType<typeof useHostModelOptions>);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_pi" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    openAgentModels("ag_pi");
    const fullNameRow = document.querySelector(
      '[data-testid="new-chat-landing-agent-model-omnigent-openai/system.ai.gpt-5-6-sol"]',
    );
    expect(fullNameRow).not.toBeNull();
    expect(fullNameRow).toHaveTextContent("GPT 5.6 Sol");
    expect(fullNameRow).toHaveAttribute("title", "omnigent-openai/system.ai.gpt-5-6-sol");
    fireEvent.click(screen.getByText("GPT 5.6 Sol"));
    fireEvent.keyDown(screen.getByTestId("new-chat-landing-agent-models"), { key: "Escape" });
    typeMessage("go");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    const body = JSON.parse(init.body as string);
    expect(body.model_override).toBe("omnigent-openai/system.ai.gpt-5-6-sol");
    expect(body.reasoning_effort).toBeUndefined();
    expect(body.labels?.["omnigent.wrapper"]).toBe("pi-native-ui");
    expect(
      JSON.parse(localStorage.getItem("omnigent:last-mode-by-harness") ?? "{}")["pi-native"]?.model,
    ).toBe("omnigent-openai/system.ai.gpt-5-6-sol");
  });

  it("seeds the model + effort from the last pick for claude-native on a new session", async () => {
    // A returning user's last model/effort pick for this harness is on record;
    // the new session must auto-fill it and post it WITHOUT re-opening the
    // picker — the same remember-your-pick behavior the permission mode has.
    localStorage.setItem(
      "omnigent:last-mode-by-harness",
      JSON.stringify({ "claude-native": { model: "opus", effort: "high" } }),
    );
    setAgents([agent({ id: "ag_native", name: "claude-native-ui", display_name: "Claude Code" })]);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_native" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    typeMessage("go");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    const body = JSON.parse(init.body as string);
    expect(body.model_override).toBe("opus");
    expect(body.reasoning_effort).toBe("high");
  });

  it("clears remembered model + effort when both create-composer picks return to Default", async () => {
    localStorage.setItem(
      "omnigent:last-mode-by-harness",
      JSON.stringify({ "claude-native": { model: "opus", effort: "high" } }),
    );
    setAgents([agent({ id: "ag_native", name: "claude-native-ui", display_name: "Claude Code" })]);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_native" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    openAgentModels("ag_native");
    expect(screen.getByTestId("new-chat-landing-agent-model-opus")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(screen.getByTestId("new-chat-landing-agent-effort-high")).toHaveAttribute(
      "aria-checked",
      "true",
    );

    fireEvent.click(screen.getByTestId("new-chat-landing-agent-model-default"));
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-effort-default"));
    const stored = JSON.parse(localStorage.getItem("omnigent:last-mode-by-harness") ?? "{}")[
      "claude-native"
    ];
    expect(stored?.model).toBe("");
    expect(stored?.effort).toBe("");

    fireEvent.keyDown(screen.getByTestId("new-chat-landing-agent-models"), { key: "Escape" });
    typeMessage("go");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    const body = JSON.parse(init.body as string);
    expect(body.model_override).toBeUndefined();
    expect(body.reasoning_effort).toBeUndefined();
  });

  it("persists a picked model for claude-native, preserving the stored effort", async () => {
    // Effort is already on record. Picking only the model must merge — not
    // clobber — so the next session seeds BOTH from storage.
    localStorage.setItem(
      "omnigent:last-mode-by-harness",
      JSON.stringify({ "claude-native": { effort: "high" } }),
    );
    setAgents([agent({ id: "ag_native", name: "claude-native-ui", display_name: "Claude Code" })]);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_native" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    openAgentModels("ag_native");
    fireEvent.click(screen.getByRole("menuitemcheckbox", { name: "Opus" }));
    fireEvent.keyDown(screen.getByTestId("new-chat-landing-agent-models"), { key: "Escape" });
    typeMessage("go");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));

    // The launched snapshot contains both the new model and seeded effort.
    await waitFor(() => {
      const stored = JSON.parse(localStorage.getItem("omnigent:last-mode-by-harness") ?? "{}")[
        "claude-native"
      ];
      expect(stored?.model).toBe("opus");
      expect(stored?.effort).toBe("high");
    });
  });

  it("ignores a retired stored model id and omits the override on create", async () => {
    // A stale stored model no longer in the picker's vocab must not ride along —
    // resolve to unselected so the create never posts a dead model id (and the
    // valid stored effort still seeds).
    localStorage.setItem(
      "omnigent:last-mode-by-harness",
      JSON.stringify({ "claude-native": { model: "ancient-model", effort: "high" } }),
    );
    setAgents([agent({ id: "ag_native", name: "claude-native-ui", display_name: "Claude Code" })]);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_native" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    typeMessage("go");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    const body = JSON.parse(init.body as string);
    expect(body.model_override).toBeUndefined();
    expect(body.reasoning_effort).toBe("high");
  });

  it("omits model_override / reasoning_effort for a non-claude-native agent", async () => {
    // hello_world (harness null) has no permission-mode capability, so the
    // model/effort picker never renders and the create carries no model/effort.
    setAgents([agent()]);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_x" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    expect(screen.queryByTestId("new-chat-landing-model-trigger")).toBeNull();
    typeMessage("go");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    const body = JSON.parse(init.body as string);
    expect(body.model_override).toBeUndefined();
    expect(body.reasoning_effort).toBeUndefined();
  });

  it("posts sandbox + approval args when a non-default preset is picked for codex-native", async () => {
    setAgents([agent({ id: "ag_codex", name: "codex-native-ui", display_name: "Codex" })]);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_codex" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    pickPermissionOption("full-access");
    typeMessage("go");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    const body = JSON.parse(init.body as string);
    expect(body.terminal_launch_args).toEqual([
      "--sandbox",
      "danger-full-access",
      "--ask-for-approval",
      "never",
    ]);
    expect(
      JSON.parse(localStorage.getItem("omnigent:last-mode-by-harness") ?? "{}")["codex-native"]
        ?.mode,
    ).toBe("full-access");
  });

  it("omits terminal_launch_args when approval mode is left at default for codex-native", async () => {
    setAgents([agent({ id: "ag_codex", name: "codex-native-ui", display_name: "Codex" })]);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_codex" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    expect(screen.getByTestId("new-chat-landing-agent-select").textContent).not.toContain("(");
    typeMessage("go");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    const body = JSON.parse(init.body as string);
    expect(body.labels?.["omnigent.wrapper"]).toBe("codex-native-ui");
    expect(body.terminal_launch_args).toBeUndefined();
  });

  it("posts harness_override when a brain harness is picked from the harness menu", async () => {
    // polly's spec declares claude-sdk; the harness dropdown offers the
    // override set.
    setAgents([
      agent({ id: "ag_polly", name: "polly", display_name: "Polly", harness: "claude-sdk" }),
    ]);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    // Open Polly's inline config and pick the Pi harness.
    openAgentConfig("ag_polly");
    pickSelectOption("new-chat-landing-config-harness", "Pi");
    closeAgentConfig();
    expect(screen.getByTestId("new-chat-landing-agent-select").textContent).not.toContain("(");
    typeMessage("go");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    const body = JSON.parse(init.body as string);
    // The pick must travel at create time — the harness spawns on the first
    // turn, so there is no later surface to apply it.
    expect(body.harness_override).toBe("pi");
    expect(body.agent_id).toBe("ag_polly");
  });

  it("omits harness_override and shows the spec default when no harness is picked", async () => {
    setAgents([
      agent({ id: "ag_polly", name: "polly", display_name: "Polly", harness: "claude-sdk" }),
    ]);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    // With no explicit pick the pill shows the agent and its declared SDK.
    expect(screen.getByTestId("new-chat-landing-agent-select").textContent).toContain("Polly");
    expect(screen.getByTestId("new-chat-landing-agent-select").textContent).toContain("Claude SDK");
    typeMessage("go");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    const body = JSON.parse(init.body as string);
    // Default kept → no override sent, so the session tracks the agent
    // spec's declared harness even if the bundle updates later.
    expect(body.harness_override).toBeUndefined();
  });

  it("re-picking the spec default clears a previous harness override", async () => {
    setAgents([
      agent({ id: "ag_polly", name: "polly", display_name: "Polly", harness: "claude-sdk" }),
    ]);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    // Pick Pi, then change mind back to the spec default (Claude SDK).
    openAgentConfig("ag_polly");
    pickSelectOption("new-chat-landing-config-harness", "Pi");
    closeAgentConfig();
    openAgentConfig("ag_polly");
    pickSelectOption("new-chat-landing-config-harness", "Claude SDK");
    closeAgentConfig();
    typeMessage("go");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    const body = JSON.parse(init.body as string);
    // Re-picking the default must CLEAR the override (not post it
    // explicitly) so the session tracks the spec like an untouched one.
    expect(body.harness_override).toBeUndefined();
  });

  it("renders the inline config surface without a gray tray or top border", async () => {
    setAgents([
      agent({ id: "ag_polly", name: "polly", display_name: "Polly", harness: "claude-sdk" }),
    ]);
    renderLanding();
    await waitForWorkspaceSeed();
    openAgentConfig("ag_polly");

    const configMenu = screen.getAllByRole("menu").at(-1);
    expect(configMenu).toHaveClass("composer-agent-config-menu");
    expect(configMenu?.className).not.toMatch(/bg-muted|border-t/);
    expect(screen.queryByTestId("new-chat-landing-config-save")).toBeNull();
  });

  it("omits cost_control_mode_override when Smart Routing is left unpicked", async () => {
    setAgents([agent({ id: "ag_native", name: "claude-native-ui", display_name: "Claude Code" })]);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_native" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    typeMessage("go");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    const body = JSON.parse(init.body as string);
    // Anchor on a required field so the absence check can't pass vacuously.
    expect(body.agent_id).toBe("ag_native");
    // Unset = defer to the spec default; the field must be absent.
    expect(body.cost_control_mode_override).toBeUndefined();
  });

  it("reveals the base-branch field only after a branch name is entered", () => {
    renderLanding();
    openWorktree();
    // Base ref is meaningless without a worktree, so it stays hidden until the
    // user names a branch — then it appears.
    expect(screen.queryByTestId("new-chat-landing-base-branch-input")).toBeNull();
    fireEvent.change(screen.getByTestId("new-chat-landing-branch-input"), {
      target: { value: "feature/login" },
    });
    expect(screen.getByTestId("new-chat-landing-base-branch-input")).toBeInTheDocument();
  });

  // The base branch auto-fills from the Settings › Git default when the user
  // names a new-worktree branch, and is then left to the user: any edit
  // (including clearing it) stands, even when the dropdown is reopened. Only
  // clearing the branch name — starting the worktree over — re-arms the
  // auto-fill so the next named branch seeds from the current default again.
  describe("base-branch field seeding", () => {
    const baseInput = () =>
      screen.getByTestId("new-chat-landing-base-branch-input") as HTMLInputElement;
    const setBranch = (value: string) =>
      fireEvent.change(screen.getByTestId("new-chat-landing-branch-input"), {
        target: { value },
      });
    // The chip toggles the popover; two clicks close-then-reopen it.
    const reopen = () => {
      fireEvent.click(screen.getByTestId("new-chat-landing-branch-chip"));
      fireEvent.click(screen.getByTestId("new-chat-landing-branch-chip"));
    };

    it("auto-fills from the stored default when a branch is named", () => {
      localStorage.setItem("omnigent:default-base-branch", "main");
      renderLanding();
      openWorktree();
      setBranch("feature/login");
      expect(baseInput().value).toBe("main");
    });

    it("leaves the field blank when no default is stored, and lets the user type", () => {
      renderLanding();
      openWorktree();
      setBranch("feature/login");
      expect(baseInput().value).toBe("");

      // The user can type freely; it doesn't touch the setting.
      fireEvent.change(baseInput(), { target: { value: "whatever" } });
      expect(baseInput().value).toBe("whatever");
      expect(localStorage.getItem("omnigent:default-base-branch")).toBeNull();
    });

    it("keeps a base the user CLEARED, even after reopening the dropdown", () => {
      // The reported bug: explicitly emptying the base must stick — reopening
      // the dropdown must not re-fill it from the default.
      localStorage.setItem("omnigent:default-base-branch", "main");
      renderLanding();
      openWorktree();
      setBranch("feature/login");
      expect(baseInput().value).toBe("main");

      fireEvent.change(baseInput(), { target: { value: "" } });
      expect(baseInput().value).toBe("");

      reopen();
      expect(baseInput().value).toBe("");
    });

    it("keeps a base the user typed, even after reopening the dropdown", () => {
      localStorage.setItem("omnigent:default-base-branch", "main");
      renderLanding();
      openWorktree();
      setBranch("feature/login");
      fireEvent.change(baseInput(), { target: { value: "release/2.0" } });

      reopen();
      // The user's choice stands — not re-seeded from the default.
      expect(baseInput().value).toBe("release/2.0");
    });

    it("re-arms auto-fill when the branch name is cleared and re-entered", () => {
      localStorage.setItem("omnigent:default-base-branch", "main");
      renderLanding();
      openWorktree();
      setBranch("feature/login");
      fireEvent.change(baseInput(), { target: { value: "custom" } });
      expect(baseInput().value).toBe("custom");

      // Clear the branch name (start the worktree over) — the base field goes
      // away and the auto-fill re-arms.
      setBranch("");
      // Name a branch again: seeds fresh from the current default.
      setBranch("feature/other");
      expect(baseInput().value).toBe("main");
    });

    it("seeds from the current default after it changes, on a re-entered branch", () => {
      localStorage.setItem("omnigent:default-base-branch", "main");
      renderLanding();
      openWorktree();
      setBranch("feature/login");
      expect(baseInput().value).toBe("main");

      // Change the setting, then start the worktree over.
      act(() => writeDefaultBaseBranch("develop"));
      setBranch("");
      setBranch("feature/other");
      expect(baseInput().value).toBe("develop");
    });
  });

  it("posts the stored default base branch without the user touching the field", async () => {
    localStorage.setItem("omnigent:default-base-branch", "main");
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    openWorktree();
    fireEvent.change(screen.getByTestId("new-chat-landing-branch-input"), {
      target: { value: "feature/login" },
    });
    typeMessage("start the branch");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    // The auto-filled default reaches the server just like a typed base would.
    const body = JSON.parse(init.body as string);
    expect(body.git).toEqual({ branch_name: "feature/login", base_branch: "main" });
  });

  it("posts git.branch_name and git.base_branch when both are provided", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    openWorktree();
    fireEvent.change(screen.getByTestId("new-chat-landing-branch-input"), {
      target: { value: "feature/login" },
    });
    fireEvent.change(screen.getByTestId("new-chat-landing-base-branch-input"), {
      target: { value: "main" },
    });
    typeMessage("start the branch");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    // Both the new branch and its base must reach the server so the host
    // creates the worktree off the requested ref, not HEAD.
    const body = JSON.parse(init.body as string);
    expect(body.git).toEqual({ branch_name: "feature/login", base_branch: "main" });
  });

  it("omits base_branch when blank so the host branches from current HEAD", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    openWorktree();
    fireEvent.change(screen.getByTestId("new-chat-landing-branch-input"), {
      target: { value: "feature/login" },
    });
    typeMessage("start the branch");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    // No base_branch key (undefined is dropped by JSON.stringify) → the host
    // falls back to the source repo's current HEAD.
    const body = JSON.parse(init.body as string);
    expect(body.git).toEqual({ branch_name: "feature/login" });
  });

  it("surfaces the server's reason and does not navigate on a failed create", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: false,
      status: 409,
      json: async () => ({ detail: "host is offline" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    typeMessage("inspect the repo");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    // The error message is shown inline, and we stay on the landing page (no
    // navigation to a session that wasn't created).
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-error").textContent).toContain("host is offline"),
    );
    expect(navigateMock).not.toHaveBeenCalled();
  });

  it("remembers the picked agent and preselects it on the next visit", async () => {
    setAgents([agent(), agent({ id: "ag_two", name: "second_agent", display_name: "Second" })]);

    renderLanding();
    await waitForWorkspaceSeed();
    // Pick the non-default agent (Radix opens on pointerdown). "second_agent"
    // is a custom agent, so it lives in the "Other..." submenu.
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-custom-agents"));
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-ag_two"));
    // The explicit pick persists immediately — no session has to be created
    // for the preference to stick.
    expect(localStorage.getItem("omnigent:last-agent-id")).toBe("ag_two");

    // A fresh mount (the "next visit") must start on the remembered agent:
    // submitting without touching the picker posts ag_two, not the
    // catalog-default ag_hello.
    cleanup();
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    renderLanding();
    await waitForWorkspaceSeed();
    typeMessage("again");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string).agent_id).toBe("ag_two");
  });

  it("falls back to the default agent when the remembered id is no longer listed", async () => {
    // A persisted pick can outlive its agent (unregistered between visits).
    // The stale id must lose to the catalog default — not yield an unusable
    // composer or post a dangling agent_id.
    localStorage.setItem("omnigent:last-agent-id", "ag_gone");
    vi.mocked(authenticatedFetch).mockResolvedValueOnce({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);

    renderLanding();
    await waitForWorkspaceSeed();
    typeMessage("inspect the repo");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    const [, init] = vi.mocked(authenticatedFetch).mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string).agent_id).toBe("ag_hello");
  });
});

describe("sanitizeInitialPrompt", () => {
  it.each([
    ["trims trailing whitespace and preserves indentation", "  hello  ", "  hello"],
    ["still trims native slash commands", "  /side explain this  ", "/side explain this"],
    // \n and \t must survive — multi-line prompts depend on it.
    ["preserves newlines and tabs", "line1\n\tline2", "line1\n\tline2"],
    // C0/C1 controls (bell \x07, NUL \x00, DEL \x7f) corrupt tmux
    // send-keys for native terminal agents, so they're stripped.
    ["strips embedded control chars", "a\x07b\x00c\x7fd", "abcd"],
    // Whitespace-only must collapse so the caller sends nothing.
    ["collapses whitespace-only to empty", "  \n\t ", ""],
    ["returns empty for empty input", "", ""],
  ])("%s", (_label, input, expected) => {
    expect(sanitizeInitialPrompt(input)).toBe(expected);
  });
});
