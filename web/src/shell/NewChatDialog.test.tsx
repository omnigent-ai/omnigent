import genieCodeLogo from "@/assets/genie-code-logo.svg";
import { MOBILE_BREAKPOINT_PX } from "@/hooks/useIsMobileViewport";
import { EditorView } from "@codemirror/view";
import * as CodeMirrorModule from "@/components/composer/engine/codeMirrorComposerModule";
import {
  codeMirrorComposerLoad,
  resetCodeMirrorComposerLoadForTests,
} from "@/components/composer/engine/codeMirrorComposerLoader";
import { composerTargetOf } from "@/components/composer/engine/composerInput";
import { insertComposerText } from "@/lib/composerText";
import { testAgent } from "@/test/agentFixtures";
import { COMMAND_TOKEN_CLASS } from "@/components/composer/commandToken";
import { fetchSandboxProfiles, SANDBOX_PROFILES_QUERY_KEY } from "@/lib/sandboxProfilesApi";
import type * as SandboxProfilesModule from "@/lib/sandboxProfilesApi";

vi.mock("@/lib/sandboxProfilesApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SandboxProfilesModule>()),
  fetchSandboxProfiles: vi.fn(),
}));
import type * as SandboxModelOptionsModule from "@/hooks/useSandboxModelOptions";

vi.mock("@/hooks/useSandboxModelOptions", async (importOriginal) => ({
  ...(await importOriginal<typeof SandboxModelOptionsModule>()),
  useSandboxUnsupportedAgents: vi.fn(() => ({ unsupported: new Map(), prefetch: vi.fn() })),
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
import { afterEach, beforeAll, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import { useConversations as useTestConversations } from "@/hooks/useConversations";

vi.mock("@/hooks/useSidebarData", async () => ({
  useLoadedConversations: () => useTestConversations(),
  useOptionalLoadedConversations: () => useTestConversations().data,
  ...(await import("@/test/loadedRowsMock")).loadedRowsSelectorMocks(
    () => useTestConversations().data,
  ),
}));
import { useSkills } from "@/hooks/useSkills";

vi.mock("@/hooks/useSkills", () => ({ useSkills: vi.fn() }));
import type * as IdentityModule from "@/lib/identity";
import type * as UseConversationsModule from "@/hooks/useConversations";
import type * as UseHostsModule from "@/hooks/useHosts";
import type * as UseSkillsModule from "@/hooks/useSkills";
import type * as AgentLabelsModule from "@/lib/agentLabels";
import type * as ChatStoreModule from "@/store/chatStore";
import type * as NativeBridgeModule from "@/lib/nativeBridge";

import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Profiler, type ProfilerOnRenderCallback, useCallback } from "react";
import {
  createPath,
  MemoryRouter,
  type NavigateOptions,
  type To,
  useLocation,
  useNavigate,
} from "react-router-dom";
import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import {
  basenamedRouting,
  reactRouterRouting,
  RoutingProvider,
  type RoutingApi,
} from "@/lib/routing";

import {
  composeSandboxWorkspace,
  composeSandboxWorkspaces,
  composerWorktreeHeaderState,
  deriveHomeDir,
  deriveRepoName,
  describeCreateError,
  displayNameForHost,
  harnessUnavailableReasonOnHost,
  harnessUnconfiguredOnHost,
  isValidSandboxRepoUrl,
  isValidWorkspace,
  matchSkillInvocation,
  normalizeWorkspacePath,
  resolveThisMachineHostId,
  sessionsSharingDirectory,
  worktreePathTail,
  NewChatLandingScreen,
  resetLandingDraft,
} from "./NewChatDialog";
import { landingDrafts, newSessionHoldsSpaceDraft } from "./landingDrafts";
import { writeProjectLaunchDefaults } from "@/lib/projectLaunchPreferences";
import {
  useSandboxModelOptions,
  useSandboxUnsupportedAgents,
  type SandboxModelOptions,
} from "@/hooks/useSandboxModelOptions";
import type { HarnessFixDialogProps } from "@/pages/settings/HarnessFixDialog";

let fixDialogProps: HarnessFixDialogProps | null = null;
vi.mock("@/pages/settings/HarnessFixDialog", () => ({
  HarnessFixDialog: (props: HarnessFixDialogProps) => {
    fixDialogProps = props;
    return (
      <div data-testid="new-chat-fix-dialog">
        <button
          type="button"
          onClick={() => {
            props.onFixed({
              configuredHarnesses: { "codex-native": true },
              harnessAccounts: { codex: { kind: "chatgpt", email: "demo@example.test" } },
              gatewayInference: { codex: false },
            });
            props.onOpenChange(false);
          }}
        >
          Finish harness setup
        </button>
        <button type="button" onClick={() => props.onOpenChange(false)}>
          Cancel
        </button>
      </div>
    );
  },
}));
import { ComposerAddMenu } from "@/components/composer/ComposerAddMenu";
import { SHELL_MENTION_REFUSAL } from "@/components/composer/composerHighlight";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import type { ServerInfo } from "@/lib/capabilities";
import { SERVER_INFO_OFFLINE_FALLBACK } from "@/lib/bootCapabilities";
import { authenticatedFetch, getCurrentUserId, resolveIdentity } from "@/lib/identity";
import { sandboxSessionCatalogKey, writeModelCatalogCache } from "@/lib/modelCatalogCache";
import { ApiError } from "@/lib/sessionsApi";
import { BACKGROUND_SESSION_TITLES_STORAGE_KEY } from "@/lib/backgroundSessionTitlesPreferences";
import {
  HostModelCatalogUnavailable,
  useHostFileMentions,
  useHostModelOptions,
  fetchHosts,
  useHosts,
  useInstallHarness,
  useInstallingHarnesses,
  type Host,
} from "@/hooks/useHosts";
import {
  fetchUserAgents,
  useAvailableAgents,
  type AvailableAgent,
} from "@/hooks/useAvailableAgents";
import { installAgentBundle } from "@/lib/agentsApi";
import {
  useCreateHostDirectory,
  useHostFilesystem,
  type HostFilesystemEntry,
} from "@/hooks/useHostFilesystem";
import type { Project } from "@/lib/projectsApi";
import { projectLeadHomePath } from "@/projectHome/projectHomeNavigation";
import { useHostWorktrees } from "@/hooks/useHostWorktrees";
import type * as HostWorktreesModule from "@/hooks/useHostWorktrees";
import { useDirectorySessions } from "@/hooks/useDirectorySessions";
import { useRunnerHealthRegistration } from "@/hooks/RunnerHealthProvider";
import type { Conversation } from "@/hooks/useConversations";
import { setOmnigentHostConfig } from "@/lib/host";
import { COMPOSER_SEND_SHORTCUT_STORAGE_KEY } from "@/lib/composerSendShortcutPreferences";
import {
  connectArcaHost,
  controlHost,
  getDesktopFeatures,
  getHostIdentity,
  isElectronShell,
  onHostStatusChanged,
} from "@/lib/nativeBridge";
import { writeHideUnconfiguredHarnesses } from "@/lib/harnessVisibilityPreferences";
import { writeLastHarness } from "@/lib/harnessPreferences";
import { readHarnessOptions, writeHarnessOption } from "@/lib/modePreferences";
import { NATIVE_CODING_AGENTS } from "@/lib/nativeCodingAgents";
import {
  getNewChatPickerCacheKey,
  readNewChatPermissionCache,
  readNewChatPickerCache,
  readNewChatPickerOptionsCache,
  readNewChatWorkspaceCache,
} from "@/lib/newChatPickerCache";
import { setPendingInitialPrompt } from "@/store/chatStore";
import { clearSessionDrafts } from "@/lib/sessionDrafts";
import {
  NEW_SESSION_HANDOFF_PARAM,
  newSessionLocation,
  peekNewSessionHandoff,
} from "@/lib/newSessionHandoff";
import { TooltipProvider } from "@/components/ui/tooltip";
import { CHUNK_RETRY_MS } from "@/components/BrowserPane/designTools/retryingChunk";

import type * as FactoryHomeIdeasModule from "./newSessionHome/FactoryHomeIdeas";
import type * as CreateFactoryProjectModule from "@/hooks/useCreateFactoryProject";
import { FactorySetupError } from "@/hooks/useCreateFactoryProject";
import { SANDBOX_HOST_CHOICE } from "@/lib/hostPreferences";
import type * as FactorySetupProjectModule from "@/projectHome/FactorySetupProject";

// Project mode's create and Lead handoff; each test sets the outcome.
const factoryProject = vi.hoisted(() => ({
  create: vi.fn(),
  enableFactory: vi.fn(),
  queueSetup: vi.fn(),
}));
vi.mock("@/hooks/useCreateFactoryProject", async (importOriginal) => ({
  ...(await importOriginal<typeof CreateFactoryProjectModule>()),
  useCreateFactoryProject: () => ({
    create: factoryProject.create,
    enableFactory: factoryProject.enableFactory,
    createPending: false,
    createError: null,
    factoryPending: false,
    factoryInFlight: () => false,
  }),
}));
vi.mock("@/projectHome/FactorySetupProject", async (importOriginal) => ({
  ...(await importOriginal<typeof FactorySetupProjectModule>()),
  queueProjectSetup: factoryProject.queueSetup,
}));

const factoryChunk = vi.hoisted(() => ({ broken: false, attempts: 0 }));
vi.mock("./newSessionHome/FactoryHomeIdeas", async (importOriginal) => {
  const original = await importOriginal<typeof FactoryHomeIdeasModule>();
  return {
    get default() {
      factoryChunk.attempts += 1;
      if (factoryChunk.broken) {
        throw new TypeError(
          "Failed to fetch dynamically imported module: /assets/FactoryHomeIdeas.js",
        );
      }
      return original.default;
    },
  };
});

describe("ComposerAddMenu", () => {
  it("groups real actions and opens the existing attachment picker only after selection", () => {
    const onAttach = vi.fn();
    const onPlan = vi.fn();
    render(
      <form>
        <ComposerAddMenu
          disabled={false}
          onAttach={onAttach}
          onPlan={onPlan}
          planActive={false}
          projects={[]}
          onProjectSelect={vi.fn()}
        />
      </form>,
    );
    fireEvent.pointerDown(screen.getByRole("button", { name: "Add" }), { button: 0 });
    const menu = screen.getByRole("menu", { name: "Add" });
    expect(within(menu).getByText("Session")).toBeInTheDocument();
    expect(within(menu).getByRole("menuitem", { name: /Goal/ })).toHaveAttribute(
      "aria-disabled",
      "true",
    );
    expect(onAttach).not.toHaveBeenCalled();
    fireEvent.click(within(menu).getByRole("menuitem", { name: "Files and images" }));
    expect(onAttach).toHaveBeenCalledOnce();
    expect(onPlan).not.toHaveBeenCalled();
  });

  it("opens project choices in place and calls the real project selection handler", () => {
    const onProjectSelect = vi.fn();
    render(
      <ComposerAddMenu
        disabled={false}
        onAttach={vi.fn()}
        planActive={false}
        projects={[{ name: "docs" }, { name: "app" }]}
        onProjectSelect={onProjectSelect}
      />,
    );
    fireEvent.pointerDown(screen.getByRole("button", { name: "Add" }), { button: 0 });
    fireEvent.click(screen.getByRole("menuitem", { name: /Work in a project/ }));
    expect(screen.getByTestId("composer-add-menu")).toHaveClass("menu-surface");
    expect(screen.getByText("Choose a project")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("menuitem", { name: "docs" }));
    expect(onProjectSelect).toHaveBeenCalledWith("docs");
  });

  it("enables plan mode through the existing harness handler", () => {
    const onPlan = vi.fn();
    render(
      <ComposerAddMenu
        disabled={false}
        onAttach={vi.fn()}
        onPlan={onPlan}
        planActive={false}
        projects={[]}
        onProjectSelect={vi.fn()}
      />,
    );
    fireEvent.pointerDown(screen.getByRole("button", { name: "Add" }), { button: 0 });
    fireEvent.click(screen.getByRole("menuitem", { name: /Plan/ }));
    expect(onPlan).toHaveBeenCalledOnce();
  });

  it.each(["goal", "side-chat", "workflow"] as const)(
    "lets the %s action keep focus after the menu closes",
    async (action) => {
      const user = userEvent.setup();
      const openAction = vi.fn(() => screen.getByTestId("action-input").focus());
      render(
        <>
          <ComposerAddMenu
            disabled={false}
            onAttach={vi.fn()}
            onGoal={action === "goal" ? openAction : undefined}
            onSideChat={action === "side-chat" ? openAction : undefined}
            onWorkflow={action === "workflow" ? openAction : undefined}
            planActive={false}
          />
          <textarea data-testid="action-input" />
        </>,
      );
      const trigger = screen.getByRole("button", { name: "Add" });
      await user.click(trigger);
      const restoredTriggerFocus = vi.fn();
      trigger.addEventListener("focus", restoredTriggerFocus);
      onTestFinished(() => trigger.removeEventListener("focus", restoredTriggerFocus));

      await user.click(screen.getByTestId(`composer-${action}-action`));

      await waitFor(() => expect(restoredTriggerFocus).toHaveBeenCalled());
      await waitFor(() => expect(screen.getByTestId("action-input")).toHaveFocus());
      expect(openAction).toHaveBeenCalledOnce();
    },
  );
});

// Keep transport helpers real; each test controls the resolved user and create POST.
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  authenticatedFetch: vi.fn(),
  getCurrentUserId: vi.fn(() => null),
  resolveIdentity: vi.fn(async () => null),
}));
// Desktop bridge: default to the browser/jsdom world (isElectronShell → false),
// so existing tests are unaffected; the "Run on this machine" suite opts into
// the desktop shell by overriding these per-test.
vi.mock("@/lib/nativeBridge", async (importOriginal) => ({
  ...(await importOriginal<typeof NativeBridgeModule>()),
  isElectronShell: vi.fn(() => false),
  getHostIdentity: vi.fn(async () => null),
  onHostStatusChanged: vi.fn(() => () => {}),
  controlHost: vi.fn(async () => ({ ok: false })),
  getDesktopFeatures: vi.fn(async () => null),
  connectArcaHost: vi.fn(async () => ({ ok: false })),
}));
vi.mock("@/hooks/useHosts", async (importOriginal) => {
  const actual = await importOriginal<typeof UseHostsModule>();
  const fetchHostsMock = vi.fn(async (_includeSandbox?: boolean): Promise<Host[]> => []);
  return {
    useHosts: vi.fn(),
    useHostFileMentions: vi.fn(),
    HostModelCatalogUnavailable: actual.HostModelCatalogUnavailable,
    isHostModelCheckPending: actual.isHostModelCheckPending,
    useRetryHostModelCheck: () => () => {},
    useHostModelOptions: vi.fn(),
    fetchHosts: fetchHostsMock,
    // The on-demand refresh reads through the mocked fetch; filtering stays real.
    fetchHostsNow: vi.fn(() => fetchHostsMock(true)),
    withoutSandboxHosts: actual.withoutSandboxHosts,
    // The setup dialog mounts these; default to inert so tests that don't
    // exercise install / credential-write don't need to wire them up.
    useInstallHarness: vi.fn(() => ({ mutate: vi.fn(), isPending: false })),
    useInstallingHarnesses: vi.fn(() => new Set<string>()),
    useStoreCredential: vi.fn(() => ({ mutate: vi.fn(), isPending: false })),
    useDetectedCredentials: vi.fn(() => ({ data: [] })),
  };
});
// The setup dialog's copyable command rows call copyText; stub it so a click
// can be asserted without touching the real clipboard.
const { copyTextMock } = vi.hoisted(() => ({ copyTextMock: vi.fn(() => Promise.resolve()) }));
// Ids the server declares workspace_trust_preanswered for on /v1/harnesses.
const workspaceTrustCapability = vi.hoisted(() => ({
  harnesses: new Set<string>(["claude-native", "codex-native", "cursor-native", "kimi-native"]),
}));
vi.mock("@/lib/clipboard", () => ({ copyText: copyTextMock }));
// The install flow surfaces its result via a toast; capture the text so the
// "ready vs. one-more-step" wording can be asserted.
const { showToastMock } = vi.hoisted(() => ({ showToastMock: vi.fn() }));
vi.mock("@/components/ui/toast", () => ({ showToast: showToastMock }));
vi.mock("@/hooks/useAvailableAgents", () => ({
  useAvailableAgents: vi.fn(),
  prefetchAvailableAgentDetails: vi.fn(),
  fetchUserAgents: vi.fn(),
  USER_AGENTS_QUERY_KEY: ["available-agents-user"],
}));
vi.mock("@/lib/agentsApi", () => ({ installAgentBundle: vi.fn() }));
vi.mock("@/hooks/useHostFilesystem", () => ({
  useHostFilesystem: vi.fn(),
  // WorkspacePicker (rendered by the file browser) reads this on mount;
  // an idle mutation keeps it inert for these tests.
  useCreateHostDirectory: vi.fn(() => ({ mutateAsync: vi.fn(), isPending: false })),
}));
// Mocked so it doesn't hit authenticatedFetch (which would pollute the
// call list the create-flow assertions index into positionally).
vi.mock("@/hooks/useHostWorktrees", async (importOriginal) => ({
  ...(await importOriginal<typeof HostWorktreesModule>()),
  useHostWorktrees: vi.fn(),
  hostWorktreesQueryOptions: (hostId: string, repoPath: string) => ({
    queryKey: ["host-worktrees", hostId, repoPath],
    queryFn: async () => [],
  }),
}));
vi.mock("@/hooks/useDirectorySessions", () => ({
  useDirectorySessions: vi.fn(),
}));
vi.mock("@/hooks/RunnerHealthProvider", () => ({
  useRunnerHealthRegistration: vi.fn(),
}));
// The composer's project chip lists projects via useProjects; stub it to an
// empty list so it doesn't fire its own authenticatedFetch (which would skew
// the create-POST call-count / call-order assertions below).
const { useConversationsMock, useProjectsMock, useProjectConfigMock } = vi.hoisted(() => ({
  useConversationsMock: vi.fn(),
  useProjectsMock: vi.fn(),
  useProjectConfigMock: vi.fn(),
}));
vi.mock("@/hooks/useConversations", async (importOriginal) => ({
  ...(await importOriginal<typeof UseConversationsModule>()),
  // Empty projects list → no ?project= name resolves to an id, so the project
  // prefill stays inert and the generic host/workspace defaults under test apply.
  useProjects: useProjectsMock,
  useProjectConfig: useProjectConfigMock,
  // The landing reads useConversations for hasNoSessions; stub it so it doesn't
  // fire an authenticatedFetch that skews create-POST call assertions.
  useConversations: useConversationsMock,
}));
// The harness-label catalog is not under test here. Keep it synchronous so
// create-session fetch assertions only observe the POST/PATCH calls they own.
vi.mock("@/lib/agentLabels", async (importOriginal) => ({
  ...(await importOriginal<typeof AgentLabelsModule>()),
  // Mirrors the real hook: the "auto" sentinel leads the map only when the
  // server enables routing, so the Auto-harness tests exercise the real gate.
  useWorkspaceTrustPreAnsweredHarnesses: () => workspaceTrustCapability.harnesses,
  useBrainHarnessLabels: (smartRoutingEnabled = false) => ({
    ...(smartRoutingEnabled ? { auto: "Smart Routing" } : {}),
    "claude-sdk": "Claude SDK",
    codex: "Codex",
    cursor: "Cursor",
    pi: "Pi",
    antigravity: "Antigravity",
    copilot: "Copilot",
  }),
  // The setup dialog reads server-authored steps from here; stub codex-native's
  // two-step flow (install → login) so the dialog renders without a real fetch.
  useHarnessSetupSteps: () => ({
    "codex-native": [
      {
        kind: "install",
        title: "Install Codex",
        detail: "We'll install Codex on the host for you.",
        action: "install",
        command: null,
        status_key: "installed",
      },
      {
        kind: "auth",
        title: "Set up authentication",
        detail: "Sign in with your ChatGPT subscription, an API key, or a gateway.",
        action: "auth",
        command: "codex login",
        status_key: "authed",
      },
    ],
  }),
}));
// Partial mock: only spy on the first-message handoff so the "@"-mention
// tests can assert the prepended attachment marker. Everything else
// (composerAttachmentKey, useChatStore, …) stays real for the render tree.
vi.mock("@/store/chatStore", async (importOriginal) => ({
  ...(await importOriginal<typeof ChatStoreModule>()),
  setPendingInitialPrompt: vi.fn(),
}));

const authenticatedFetchMock = vi.mocked(authenticatedFetch);
const getCurrentUserIdMock = vi.mocked(getCurrentUserId);
const resolveIdentityMock = vi.mocked(resolveIdentity);
const useHostsMock = vi.mocked(useHosts);
const SUCCESS_QUERY_STATE = {
  status: "success",
  fetchStatus: "idle",
  isPending: false,
  isLoading: false,
  isFetching: false,
  isError: false,
  isSuccess: true,
  error: null,
} as const;
const PENDING_QUERY_STATE = {
  ...SUCCESS_QUERY_STATE,
  status: "pending",
  fetchStatus: "fetching",
  isPending: true,
  isLoading: true,
  isFetching: true,
  isSuccess: false,
} as const;
const DISABLED_QUERY_RESULT = {
  ...PENDING_QUERY_STATE,
  data: undefined,
  fetchStatus: "idle",
  isLoading: false,
  isFetching: false,
} as const;
/** Stable per-harness model-catalog results (identity matters: effects key on them). */
const CLAUDE_MODEL_OPTIONS_RESULT = {
  ...SUCCESS_QUERY_STATE,
  data: [
    { id: "opus", model: "system.ai.claude-opus-4-8[1m]", displayName: "Opus 4.8" },
    { id: "sonnet", model: "system.ai.claude-sonnet-4-6[1m]", displayName: "Sonnet 4.6" },
    { id: "haiku", model: "system.ai.claude-haiku-4-5", displayName: "Haiku 4.5" },
  ],
};
const PI_MODEL_OPTIONS_RESULT = {
  ...SUCCESS_QUERY_STATE,
  data: [
    {
      id: "omnigent/system.ai.pi-catalog-model",
      model: "omnigent/system.ai.pi-catalog-model",
      displayName: "system.ai.pi-catalog-model",
      isDefault: true,
    },
  ],
};
// Devin's catalog carries per-model effort rungs, which the effort picker derives
// from: swe-2 exposes only medium/high/max (`swe-2-low` is a different Fusion
// model), while claude-opus-5 exposes the full ladder.
const DEVIN_MODEL_OPTIONS_RESULT = {
  ...SUCCESS_QUERY_STATE,
  data: [
    {
      id: "swe-2",
      displayName: "SWE-2",
      isDefault: true,
      supportedReasoningEfforts: [
        { reasoningEffort: "medium" },
        { reasoningEffort: "high" },
        { reasoningEffort: "max" },
      ],
    },
    {
      id: "claude-opus-5",
      displayName: "Claude Opus 5",
      supportedReasoningEfforts: [
        { reasoningEffort: "low" },
        { reasoningEffort: "medium" },
        { reasoningEffort: "high" },
        { reasoningEffort: "xhigh" },
        { reasoningEffort: "max" },
      ],
    },
  ],
};
const CODEX_MODEL_OPTIONS_RESULT = {
  ...SUCCESS_QUERY_STATE,
  data: [
    {
      id: "databricks-gpt-5-5",
      displayName: "GPT-5.5",
      isDefault: true,
      // Codex's catalog advertises a per-model effort ladder; the config
      // modal's Effort row is built from exactly this metadata.
      supportedReasoningEfforts: [
        { reasoningEffort: "low" },
        { reasoningEffort: "medium" },
        { reasoningEffort: "high" },
      ],
    },
    {
      id: "databricks-gpt-5-6",
      displayName: "GPT-5.6",
      // A deliberately different ladder so tests can observe the row follow
      // the drafted model (xhigh only here; low only on 5.5).
      supportedReasoningEfforts: [
        { reasoningEffort: "medium" },
        { reasoningEffort: "high" },
        { reasoningEffort: "xhigh" },
      ],
    },
  ],
};
const DEFAULT_LANDING_AGENTS: AvailableAgent[] = [
  testAgent("a1", "claude-native-ui", { display_name: "Claude Code", harness: "claude-native" }),
  testAgent("a2", "codex-native-ui", { display_name: "Codex", harness: "codex-native" }),
];

const useHostModelOptionsMock = vi.mocked(useHostModelOptions);
const useAvailableAgentsMock = vi.mocked(useAvailableAgents);
const useHostFilesystemMock = vi.mocked(useHostFilesystem);
const useHostWorktreesMock = vi.mocked(useHostWorktrees);
const useDirectorySessionsMock = vi.mocked(useDirectorySessions);
const useRunnerHealthMock = vi.mocked(useRunnerHealthRegistration);
const setPendingInitialPromptMock = vi.mocked(setPendingInitialPrompt);

const RECENT_KEY = "omnigent:recent-workspaces";
// Per-harness remembered option knobs (see lib/modePreferences).
const HARNESS_OPTIONS_KEY = "omnigent:last-mode-by-harness";
// Last harness pick per agent (see lib/harnessPreferences).
const LAST_HARNESS_KEY = "omnigent:last-harness-by-agent";
// Last agent pick (see lib/agentPreferences).
const LAST_AGENT_KEY = "omnigent:last-agent-id";

/**
 * Build a minimal Conversation for the directory-conflict helpers/warning.
 * Defaults to a *live* session (bound runner, idle) so it counts toward
 * the conflict tally; `host_id` + `workspace` drive the match. Override
 * `runner_id`/`status` to model an inactive session.
 */
function conv(overrides: Partial<Conversation>): Conversation {
  return {
    id: "conv_x",
    object: "conversation",
    title: null,
    created_at: 0,
    updated_at: 0,
    labels: {},
    permission_level: null,
    runner_id: "runner_1",
    status: "idle",
    ...overrides,
  };
}

/** A real HostFilesystemEntry for the home-derivation tests. */
function fsEntry(path: string): HostFilesystemEntry {
  return {
    name: path.split("/").filter(Boolean).pop() ?? "",
    path,
    type: "directory",
    bytes: null,
    modified_at: 0,
  };
}

// describeCreateError only reads .status and .json(); a minimal stub
// keeps the test independent of the global Response implementation.
function fakeResponse(status: number, json: () => Promise<unknown>): Response {
  return { status, json } as unknown as Response;
}

describe("displayNameForHost", () => {
  const local = { host_id: "host_local", name: "HR4V76FMWY" };

  it("uses an OS-friendly name for a matching host and falls back to its hostname", () => {
    expect(displayNameForHost(local, "host_local", "Mozilla/5.0 (Macintosh)")).toBe("This Mac");
    expect(displayNameForHost(local, "host_local", "Mozilla/5.0 (Windows NT 10.0)")).toBe(
      "This Windows",
    );
    expect(displayNameForHost(local, "host_local", "Mozilla/5.0 (X11; Linux x86_64)")).toBe(
      "This machine",
    );
    expect(
      displayNameForHost(local, "host_local", "Mozilla/5.0 (Linux; Android 15; Pixel 9)"),
    ).toBe("This Android");
    expect(
      displayNameForHost(
        local,
        "host_local",
        "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X)",
      ),
    ).toBe("This iPhone");
    expect(displayNameForHost(local, "host_local", "Unknown client")).toBe("HR4V76FMWY");
    expect(displayNameForHost(local, "host_other", "Mozilla/5.0 (Macintosh)")).toBe("HR4V76FMWY");
    expect(displayNameForHost(local, null, "Mozilla/5.0 (Macintosh)")).toBe("HR4V76FMWY");
  });
});

describe("resolveThisMachineHostId", () => {
  it("prefers Electron identity and only infers a browser host for local single-host servers", () => {
    expect(resolveThisMachineHostId("host_shell", true, ["host_online"])).toBe("host_shell");
    expect(resolveThisMachineHostId(null, true, ["host_online"])).toBe("host_online");
    expect(resolveThisMachineHostId(null, true, ["host_a", "host_b"])).toBeNull();
    expect(resolveThisMachineHostId(null, false, ["host_online"])).toBeNull();

    vi.mocked(isElectronShell).mockReturnValue(true);
    onTestFinished(() => {
      vi.mocked(isElectronShell).mockReturnValue(false);
    });
    expect(resolveThisMachineHostId(null, true, ["host_online"])).toBeNull();
    vi.mocked(isElectronShell).mockReturnValue(false);
    vi.stubEnv("VITE_OMNIGENT_REMOTE_DEV_PROXY", "true");
    onTestFinished(() => {
      vi.unstubAllEnvs();
    });
    expect(resolveThisMachineHostId(null, true, ["host_online"])).toBeNull();
    expect(resolveThisMachineHostId("host_shell", true, ["host_online"])).toBe("host_shell");
  });
});

// Keep the submit gate aligned with the server's workspace validation.
describe("isValidWorkspace", () => {
  it("accepts a fully absolute path", () => {
    expect(isValidWorkspace("/Users/corey/projects/myapp")).toBe(true);
  });

  it("accepts root path", () => {
    // The root `/` is a valid absolute path. Edge case worth pinning
    // because trimming logic could mis-classify a single-char input.
    expect(isValidWorkspace("/")).toBe(true);
  });

  it("trims whitespace before checking", () => {
    // Browsers paste with stray whitespace; trim must run before
    // the shape check or "  /Users/corey  " would be rejected.
    expect(isValidWorkspace("  /Users/corey  ")).toBe(true);
  });

  it("rejects empty string", () => {
    // Disabled-by-default state. Without this rejection, the submit
    // button would enable as soon as the user clicks the input.
    expect(isValidWorkspace("")).toBe(false);
  });

  it("rejects whitespace-only input", () => {
    expect(isValidWorkspace("   ")).toBe(false);
  });

  it("rejects tilde-prefixed paths", () => {
    // The server explicitly rejects ~ in the workspace request body
    // (only the host expands ~). If the UI silently accepted this,
    // every "~/..." submit would surface a confusing 400 from the
    // server instead of an inline disabled-button hint.
    expect(isValidWorkspace("~/projects")).toBe(false);
    expect(isValidWorkspace("~")).toBe(false);
  });

  it("rejects relative paths", () => {
    expect(isValidWorkspace("projects/myapp")).toBe(false);
    expect(isValidWorkspace("./myapp")).toBe(false);
    expect(isValidWorkspace("../myapp")).toBe(false);
  });

  it("accepts Windows drive-letter paths", () => {
    expect(isValidWorkspace("C:\\Users\\alice\\work")).toBe(true);
    expect(isValidWorkspace("C:/Users/alice/work")).toBe(true);
    expect(isValidWorkspace("c:\\work")).toBe(true);
    expect(isValidWorkspace("  C:\\Users\\alice  ")).toBe(true);
  });

  it("rejects a bare drive letter and non-drive colon shapes", () => {
    // "C:" without a separator is drive-relative on Windows, not absolute.
    expect(isValidWorkspace("C:")).toBe(false);
    expect(isValidWorkspace("C:work")).toBe(false);
  });

  it("rejects backslash UNC paths, matching the server", () => {
    // validate_workspace only admits /-prefixed or drive-letter paths, so
    // accepting \\server\share here would surface an opaque 400 on submit.
    expect(isValidWorkspace("\\\\server\\share")).toBe(false);
  });
});

// Path normalization underpins the directory-conflict match: a freshly
// typed path and a stored workspace must compare equal despite trailing-
// slash / whitespace differences, or the warning would silently miss
// (false-equal) or false-warn.
describe("normalizeWorkspacePath", () => {
  it.each<[string, string | null]>([
    ["/Users/me/repo", "/Users/me/repo"],
    // Trailing slash dropped so "/repo/" matches a stored "/repo".
    ["/Users/me/repo/", "/Users/me/repo"],
    ["/Users/me/repo///", "/Users/me/repo"],
    // Surrounding whitespace (pasted paths) trimmed before comparison.
    ["  /a/b  ", "/a/b"],
    // Root is preserved, not collapsed away.
    ["/", "/"],
    ["///", "/"],
    // Blank → null (no path) — must NOT become "/", or an empty input would
    // spuriously match a session whose workspace is the root.
    ["", null],
    ["   ", null],
  ])("normalizes %j to %j", (input, expected) => {
    expect(normalizeWorkspacePath(input)).toBe(expected);
  });
});

// The warning's count comes from this filter. The table pins both the positive
// match (incl. trailing-slash normalization on either side) and every reason
// a session must NOT count — wrong host, wrong dir, null workspace, offline
// runner — so the warning can't fire on unrelated/dead sessions. `offline`
// lists ids whose runner is down; the rest are treated as online.
describe("sessionsSharingDirectory", () => {
  // Online sessions sharing /repo on host_1 = a + b; the rest are decoys,
  // each covering one non-match reason.
  const base: Conversation[] = [
    conv({ id: "a", host_id: "host_1", workspace: "/repo" }),
    conv({ id: "b", host_id: "host_1", workspace: "/repo/" }),
    conv({ id: "c", host_id: "host_2", workspace: "/repo" }), // wrong host
    conv({ id: "d", host_id: "host_1", workspace: "/other" }), // wrong dir
    conv({ id: "e", host_id: "host_1", workspace: null }), // no workspace
  ];

  const cases: {
    name: string;
    sessions: Conversation[];
    hostId: string | null;
    workspace: string;
    offline: string[];
    expected: string[];
  }[] = [
    {
      name: "matches host + dir, normalizing a stored trailing slash",
      sessions: base,
      hostId: "host_1",
      workspace: "/repo",
      offline: [],
      expected: ["a", "b"],
    },
    {
      name: "normalizes a trailing slash on the typed path too",
      sessions: base,
      hostId: "host_1",
      workspace: "/repo/",
      offline: [],
      expected: ["a", "b"],
    },
    {
      name: "returns [] when no host is selected",
      sessions: base,
      hostId: null,
      workspace: "/repo",
      offline: [],
      expected: [],
    },
    {
      name: "returns [] for a blank workspace",
      sessions: base,
      hostId: "host_1",
      workspace: "  ",
      offline: [],
      expected: [],
    },
    {
      name: "returns [] when nothing shares the directory",
      sessions: base,
      hostId: "host_1",
      workspace: "/nowhere",
      offline: [],
      expected: [],
    },
    {
      // Offline runner ⇒ no live process ⇒ no conflict; same connectivity
      // gate as the sidebar's dots. x shares the dir but is down.
      name: "excludes sessions whose runner is offline",
      sessions: [
        conv({ id: "a", host_id: "host_1", workspace: "/repo" }),
        conv({ id: "x", host_id: "host_1", workspace: "/repo" }),
      ],
      hostId: "host_1",
      workspace: "/repo",
      offline: ["x"],
      expected: ["a"],
    },
    {
      // openui excludes only *disconnected* agents, not errored ones — a
      // failed session whose runner is still online occupies the dir. Guards
      // against re-adding a status-based filter.
      name: "counts a failed session whose runner is still online",
      sessions: [conv({ id: "f", host_id: "host_1", workspace: "/repo", status: "failed" })],
      hostId: "host_1",
      workspace: "/repo",
      offline: [],
      expected: ["f"],
    },
  ];

  it.each(cases)("$name", ({ sessions, hostId, workspace, offline, expected }) => {
    const isOnline = (id: string) => !offline.includes(id);
    expect(
      sessionsSharingDirectory(sessions, hostId, workspace, isOnline).map((s) => s.id),
    ).toEqual(expected);
  });
});

// The sandbox repository inputs mirror the server's parse_repo_workspace
// grammar: these pin the client-side gate (URL shapes), the reassembly into
// the one-string `<url>[#<branch>]` workspace, and the chip-label naming
// rule (same rule as the server's clone directory). Drift against the
// server means either a stuck submit button or an opaque 422.
describe("sandbox repository helpers", () => {
  it.each<[string, boolean]>([
    ["https://github.com/org/repo", true],
    ["https://github.com/org/repo.git", true],
    ["git@github.com:org/repo.git", true],
    // Bare shorthand and paths are not API surface.
    ["org/repo", false],
    ["/Users/me/repo", false],
    // Host with no repo path.
    ["https://github.com", false],
    ["", false],
    // Embedded fragment/whitespace belongs in the branch input, not here.
    ["https://github.com/org/repo#main", false],
    ["https://github.com/org/a repo", false],
    // Embedded credentials: the server refuses these so a token never lands
    // in a session label or Pod spec, and refusing here keeps it out of the
    // create request too.
    ["https://user:token@github.com/org/repo", false],
    ["https://token@github.com/org/repo", false],
    ["git@user:token@github.com:org/repo", false],
    // A host with only slashes for a path is what the server calls unusable.
    ["https://github.com//", false],
  ])("isValidSandboxRepoUrl(%j) === %j", (url, expected) => {
    expect(isValidSandboxRepoUrl(url)).toBe(expected);
  });

  it.each<[string, string, string | undefined]>([
    // No repo → undefined, which JSON.stringify drops from the payload.
    ["", "", undefined],
    // Dangling branch without a URL also sends nothing (submit is
    // blocked separately, but compose must not invent "#main").
    ["", "main", undefined],
    ["https://github.com/org/repo", "", "https://github.com/org/repo"],
    ["https://github.com/org/repo", "main", "https://github.com/org/repo#main"],
    // Whitespace from pasting trims away on both parts.
    ["  https://github.com/org/repo  ", " main ", "https://github.com/org/repo#main"],
  ])("composeSandboxWorkspace(%j, %j) === %j", (url, branch, expected) => {
    expect(composeSandboxWorkspace(url, branch)).toBe(expected);
  });

  it("composeSandboxWorkspaces maps each selection and drops blank-url entries", () => {
    expect(
      composeSandboxWorkspaces([
        { url: "https://github.com/org/api", branch: "main" },
        { url: "https://github.com/org/web", branch: "" },
        // A stray blank-URL entry contributes nothing (never invents "#main").
        { url: "   ", branch: "dev" },
      ]),
    ).toEqual(["https://github.com/org/api#main", "https://github.com/org/web"]);
    expect(composeSandboxWorkspaces([])).toEqual([]);
  });

  it.each<[string, string | null]>([
    ["https://github.com/org/repo", "repo"],
    // .git stripped — matches the server's clone-directory rule.
    ["https://github.com/org/repo.git", "repo"],
    ["git@github.com:org/repo.git", "repo"],
    ["https://github.com/org/repo/", "repo"],
    ["", null],
  ])("deriveRepoName(%j) === %j", (url, expected) => {
    expect(deriveRepoName(url)).toBe(expected);
  });

  it.each<[string, string]>([
    // Deep path → leading ellipsis + last two segments (the disambiguating tail).
    ["/Users/me/myrepo-worktrees/feature-x", "…/myrepo-worktrees/feature-x"],
    // Two-or-fewer segments → returned unchanged (nothing useful to trim).
    ["/Users", "/Users"],
    ["/a/b", "/a/b"],
    // Trailing slash doesn't create an empty tail segment.
    ["/Users/me/myrepo-worktrees/feature-x/", "…/myrepo-worktrees/feature-x"],
  ])("worktreePathTail(%j) === %j", (path, expected) => {
    expect(worktreePathTail(path)).toBe(expected);
  });

  it.each([
    {
      name: "existing linked worktree",
      workspace: "/Volumes/worktrees/auth-refresh",
      worktrees: [
        { path: "/Users/corey/projects/alpha", branch: "main", is_main: true, detached: false },
        {
          path: "/Volumes/worktrees/auth-refresh",
          branch: "auth-refresh",
          is_main: false,
          detached: false,
        },
      ],
      worktreesResolved: true,
      branchName: "",
      autoSeededBranch: "",
      expected: {
        repositoryLabel: "alpha",
        branchLabel: "auth-refresh",
        branchDescription: "Existing worktree branch: auth-refresh",
      },
    },
    {
      name: "proposed branch from an existing worktree",
      workspace: "/Volumes/worktrees/auth-refresh",
      worktrees: [
        { path: "/Users/corey/projects/alpha", branch: "main", is_main: true, detached: false },
        {
          path: "/Volumes/worktrees/auth-refresh",
          branch: "auth-refresh",
          is_main: false,
          detached: false,
        },
      ],
      worktreesResolved: true,
      branchName: "feature/new-ui",
      autoSeededBranch: "",
      expected: {
        repositoryLabel: "alpha",
        branchLabel: "feature/new-ui",
        branchDescription: "New worktree branch: feature/new-ui",
      },
    },
    {
      name: "auto-seeded branch",
      workspace: "/Users/corey/projects/alpha",
      worktrees: [
        { path: "/Users/corey/projects/alpha", branch: "main", is_main: true, detached: false },
      ],
      worktreesResolved: true,
      branchName: "worktree-1234abcd",
      autoSeededBranch: "worktree-1234abcd",
      expected: {
        repositoryLabel: "alpha",
        branchLabel: "worktree-1234abcd",
        branchDescription: "New auto-generated worktree branch: worktree-1234abcd",
      },
    },
    {
      name: "main repository",
      workspace: "/Users/corey/projects/alpha",
      worktrees: [
        { path: "/Users/corey/projects/alpha", branch: "main", is_main: true, detached: false },
      ],
      worktreesResolved: true,
      branchName: "",
      autoSeededBranch: "",
      expected: {
        repositoryLabel: "alpha",
        branchLabel: "None",
        branchDescription: "Create or select a worktree from main repository branch: main",
      },
    },
    {
      name: "detached linked worktree",
      workspace: "/Volumes/worktrees/review",
      worktrees: [
        { path: "/Users/corey/projects/alpha", branch: "main", is_main: true, detached: false },
        {
          path: "/Volumes/worktrees/review",
          branch: null,
          is_main: false,
          detached: true,
        },
      ],
      worktreesResolved: true,
      branchName: "",
      autoSeededBranch: "",
      expected: {
        repositoryLabel: "alpha",
        branchLabel: "review",
        branchDescription: "Existing detached worktree: /Volumes/worktrees/review",
      },
    },
    {
      name: "plain directory with no worktree state",
      workspace: "/Users/corey/Documents",
      worktrees: [],
      worktreesResolved: true,
      branchName: "",
      autoSeededBranch: "",
      expected: {
        repositoryLabel: "Documents",
        branchLabel: "None",
        branchDescription: "Create or select a worktree",
      },
    },
    {
      name: "explicit branch request from the main repository",
      workspace: "/Users/corey/current-repo",
      worktrees: [
        {
          path: "/Users/corey/current-repo",
          branch: "main",
          is_main: true,
          detached: false,
        },
      ],
      worktreesResolved: true,
      branchName: "legacy-branch",
      autoSeededBranch: "",
      expected: {
        repositoryLabel: "current-repo",
        branchLabel: "legacy-branch",
        branchDescription: "New worktree branch: legacy-branch",
      },
    },
  ])("describes $name without inventing repository or branch state", (input) => {
    expect(composerWorktreeHeaderState(input)).toEqual(input.expected);
  });

  it.each([
    {
      name: "stale placeholder data",
      workspace: "/Users/corey/current-repo",
      worktrees: [
        { path: "/Users/corey/old-repo", branch: "main", is_main: true, detached: false },
        {
          path: "/Users/corey/current-repo",
          branch: "old-branch",
          is_main: false,
          detached: false,
        },
      ],
      worktreesResolved: false,
      branchName: "old-branch",
      autoSeededBranch: "",
      expected: {
        repositoryLabel: "current-repo",
        branchLabel: "old-branch",
        branchDescription: "New worktree branch: old-branch",
      },
    },
    {
      name: "explicit branch request while worktrees load",
      workspace: "/Users/corey/current-repo",
      worktrees: [],
      worktreesResolved: false,
      branchName: "feature/new-ui",
      autoSeededBranch: "",
      expected: {
        repositoryLabel: "current-repo",
        branchLabel: "feature/new-ui",
        branchDescription: "New worktree branch: feature/new-ui",
      },
    },
    {
      name: "auto-seeded branch request while worktrees load",
      workspace: "/Users/corey/current-repo",
      worktrees: [],
      worktreesResolved: false,
      branchName: "worktree-1234abcd",
      autoSeededBranch: "worktree-1234abcd",
      expected: {
        repositoryLabel: "current-repo",
        branchLabel: "worktree-1234abcd",
        branchDescription: "New auto-generated worktree branch: worktree-1234abcd",
      },
    },
  ])("describes $name without trusting another query's worktrees", (input) => {
    expect(composerWorktreeHeaderState(input)).toEqual(input.expected);
  });
});

// deriveHomeDir resolves the working-directory default for a first-ever
// session on a host. It reads the parent of the first home-listing entry, so
// these pin the cases the seed depends on: a normal entry, a top-level entry,
// and the one case it can't resolve (empty home → null → blank field).
describe("deriveHomeDir", () => {
  it("returns the parent directory of the first entry", () => {
    expect(deriveHomeDir([fsEntry("/Users/corey/projects"), fsEntry("/Users/corey/Desktop")])).toBe(
      "/Users/corey",
    );
  });

  it("returns root for a top-level entry", () => {
    // A home directly under root (e.g. "/root") yields "/" — not "" — so the
    // seeded value is still a valid absolute path.
    expect(deriveHomeDir([fsEntry("/etc")])).toBe("/");
  });

  it("returns null for an empty listing", () => {
    // Nothing to take a parent of → caller leaves the field blank rather
    // than seeding a wrong path.
    expect(deriveHomeDir([])).toBeNull();
  });
});

// A failed POST /v1/sessions must surface a reason, not silently
// reset the button. These pin the message the screen shows.
describe("describeCreateError", () => {
  it("says a rate-limited create wasn't made, from its status and Retry-After", async () => {
    const res = new Response(JSON.stringify({ message: "Too many requests." }), {
      status: 429,
      headers: { "Retry-After": "3" },
    });
    expect(await describeCreateError(res)).toBe(
      "Rate limited: session not created. Try again in 3s.",
    );
  });

  it("uses FastAPI's detail string", async () => {
    const res = fakeResponse(400, async () => ({ detail: "host is offline" }));
    expect(await describeCreateError(res)).toBe("host is offline");
  });

  it("uses a top-level message string", async () => {
    const res = fakeResponse(409, async () => ({ message: "name taken" }));
    expect(await describeCreateError(res)).toBe("name taken");
  });

  it("uses a nested error.message", async () => {
    const res = fakeResponse(422, async () => ({
      error: { message: "bad workspace" },
    }));
    expect(await describeCreateError(res)).toBe("bad workspace");
  });

  it("shows a structured stale-configuration detail", async () => {
    const res = fakeResponse(409, async () => ({
      detail: {
        code: "inference_configuration_changed",
        message: "Harness configuration changed. Refresh the model choices.",
      },
    }));
    expect(await describeCreateError(res)).toBe(
      "Harness configuration changed. Refresh the model choices.",
    );
  });

  it("falls back to the status code for a non-JSON body", async () => {
    const res = fakeResponse(500, async () => {
      throw new Error("not json");
    });
    expect(await describeCreateError(res)).toBe("Couldn't create the session (HTTP 500).");
  });

  it("falls back to the status code for an unrecognized shape", async () => {
    const res = fakeResponse(503, async () => ({ weird: true }));
    expect(await describeCreateError(res)).toBe("Couldn't create the session (HTTP 503).");
  });
});

describe("harnessUnconfiguredOnHost", () => {
  const hostWith = (configured: Record<string, boolean | string> | null | undefined): Host =>
    ({
      host_id: "host_1",
      name: "laptop",
      owner: "alice",
      status: "online",
      configured_harnesses: configured,
    }) as Host;

  it("warns only on an explicit false from the host", () => {
    const testHost = hostWith({ "claude-sdk": true, codex: false });
    // Explicit false → warn; explicit true → no warning.
    expect(harnessUnconfiguredOnHost("codex", testHost)).toBe(true);
    expect(harnessUnconfiguredOnHost("claude-sdk", testHost)).toBe(false);
  });

  it("classifies structured codex reasons (bare + native spellings)", () => {
    const testHost = hostWith({ codex: "needs-auth", "codex-native": "binary-missing" });
    expect(harnessUnconfiguredOnHost("codex", testHost)).toBe(true);
    expect(harnessUnavailableReasonOnHost("codex", testHost)).toBe("needs-auth");
    expect(harnessUnavailableReasonOnHost("codex-native", testHost)).toBe("binary-missing");
  });

  it("falls back to a generic warning for unknown reason strings", () => {
    expect(harnessUnavailableReasonOnHost("codex", hostWith({ codex: "future-reason" }))).toBe(
      "unconfigured",
    );
  });

  it("never warns when readiness is genuinely unknown", () => {
    // Older host build: no map at all → readiness unknown, never warn (fail open).
    expect(harnessUnconfiguredOnHost("codex", hostWith(null))).toBe(false);
    expect(harnessUnconfiguredOnHost("codex", hostWith(undefined))).toBe(false);
    // Empty map (reported nothing) also fails open.
    expect(harnessUnconfiguredOnHost("codex", hostWith({}))).toBe(false);
    // No host selected (sandbox / nothing picked) → no warning.
    expect(harnessUnconfiguredOnHost("codex", undefined)).toBe(false);
    expect(harnessUnconfiguredOnHost("codex", null)).toBe(false);
    // Agent without a harness → nothing to warn about.
    expect(harnessUnconfiguredOnHost(null, hostWith({ codex: false }))).toBe(false);
  });

  it("warns for a harness missing from a host that reports other harnesses", () => {
    // A host that reports a non-empty readiness map but omits this harness can't
    // launch it (its runner has no catalog row) — treat it as unconfigured so
    // "hide unconfigured" hides it, rather than failing open. Regression for a
    // pre-jcode host that reports devin/grok but omits jcode, leaking jcode into
    // the picker despite the toggle.
    expect(harnessUnconfiguredOnHost("jcode", hostWith({ devin: false, grok: false }))).toBe(true);
  });
});

describe("matchSkillInvocation", () => {
  const SKILLS = [{ name: "review-pr" }, { name: "cross-review" }];

  it("matches a bundled skill and splits off the argument string", () => {
    expect(matchSkillInvocation("/review-pr 123 focus on auth", SKILLS)).toEqual({
      name: "review-pr",
      args: "123 focus on auth",
    });
  });

  it("matches a bare invocation with empty args", () => {
    expect(matchSkillInvocation("/cross-review", SKILLS)).toEqual({
      name: "cross-review",
      args: "",
    });
  });

  it("matches a skill whose name contains spaces and splits off its args", () => {
    const name = "Simplified Technical English (ASD-STE100)";
    const skills = [...SKILLS, { name }];
    expect(matchSkillInvocation(`/${name}`, skills)).toEqual({ name, args: "" });
    expect(matchSkillInvocation(`/${name} rewrite this`, skills)).toEqual({
      name,
      args: "rewrite this",
    });
  });

  it("matches a skill whose first word is not command-shaped", () => {
    const name = "Node.js Best Practices";
    expect(matchSkillInvocation(`/${name} here`, [...SKILLS, { name }])).toEqual({
      name,
      args: "here",
    });
  });

  it("tolerates surrounding whitespace (the sanitized prompt is trimmed)", () => {
    expect(matchSkillInvocation("  /review-pr 123  ", SKILLS)).toEqual({
      name: "review-pr",
      args: "123",
    });
  });

  it("returns null for a command that matches no bundled skill", () => {
    // Unknown commands — including host-discovered skills the server can't
    // know pre-session — fall through to plain text, mirroring the
    // in-session composer.
    expect(matchSkillInvocation("/typo do something", SKILLS)).toBeNull();
  });

  it("is case-sensitive like the in-session composer's exact-name lookup", () => {
    expect(matchSkillInvocation("/Review-pr 123", SKILLS)).toBeNull();
  });

  it("returns null for plain text without a leading slash", () => {
    expect(matchSkillInvocation("review-pr 123", SKILLS)).toBeNull();
  });

  it("returns null for a path-shaped command token (file-path guard)", () => {
    // Shared isSlashCommandText guard: a "/" inside the COMMAND token means
    // it's a file path, not a command.
    expect(matchSkillInvocation("/etc/hosts", SKILLS)).toBeNull();
    expect(matchSkillInvocation("/usr/local do something", SKILLS)).toBeNull();
  });

  it("matches when the args carry slashes (paths, URLs)", () => {
    // Only the command token is path-guarded — args are free-form. This is
    // the natural shape for review-pr (a PR URL as the argument); rejecting
    // it was flagged in review as the guard being over-broad.
    expect(matchSkillInvocation("/review-pr src/foo.ts", SKILLS)).toEqual({
      name: "review-pr",
      args: "src/foo.ts",
    });
    expect(matchSkillInvocation("/review-pr https://github.com/org/repo/pull/123", SKILLS)).toEqual(
      {
        name: "review-pr",
        args: "https://github.com/org/repo/pull/123",
      },
    );
  });
});

function host(status: "online" | "offline", i = 1): Host {
  return {
    host_id: `host_${i}`,
    name: `machine-${i}`,
    owner: "me",
    status,
  };
}

function mockHosts(
  hosts: Host[] | undefined,
  queryState: Partial<ReturnType<typeof useHosts>> = {},
) {
  useHostsMock.mockReturnValue({
    ...(hosts === undefined ? PENDING_QUERY_STATE : SUCCESS_QUERY_STATE),
    data: hosts,
    ...queryState,
  } as unknown as ReturnType<typeof useHosts>);
}

function mockAgents(
  agents: AvailableAgent[] | undefined,
  queryState: Partial<ReturnType<typeof useAvailableAgents>> = {},
) {
  useAvailableAgentsMock.mockReturnValue({
    ...(agents === undefined ? PENDING_QUERY_STATE : SUCCESS_QUERY_STATE),
    data: agents,
    ...queryState,
  } as unknown as ReturnType<typeof useAvailableAgents>);
}

function mockModelQueries(
  resultForHarness: (harness: string) => Partial<ReturnType<typeof useHostModelOptions>>,
) {
  useHostModelOptionsMock.mockImplementation(
    (hostId, harness, enabled = true) =>
      (hostId === null || !enabled
        ? DISABLED_QUERY_RESULT
        : resultForHarness(harness)) as ReturnType<typeof useHostModelOptions>,
  );
}

async function serveModelCatalogsAndSessionCreate(catalogs: Record<string, unknown[]>) {
  const actual = await vi.importActual<typeof UseHostsModule>("@/hooks/useHosts");
  useHostModelOptionsMock.mockImplementation(actual.useHostModelOptions);
  authenticatedFetchMock.mockImplementation(async (url, init) => {
    const harness = String(url).match(
      /^\/v1\/hosts\/host_1\/harnesses\/([^/]+)\/model-options$/,
    )?.[1];
    if (harness && catalogs[harness]) return Response.json({ models: catalogs[harness] });
    if (url === "/v1/sessions" && init?.method === "POST") return Response.json({ id: "conv_new" });
    return new Response(null, { status: 404 });
  });
}

// Shared mock setup for the landing-screen tests: one online host (host_1,
// auto-selected), two agents (Claude Code default + Codex), inert
// directory-session / runner-health / filesystem stubs, and a persisted
// recent workspace so the working-directory field seeds to a known path.
function setupLandingMocks() {
  fixDialogProps = null;
  authenticatedFetchMock.mockReset();
  vi.mocked(fetchSandboxProfiles).mockReset().mockResolvedValue({
    profiles: [],
    managed_providers: [],
    next_cursor: null,
  });
  getCurrentUserIdMock.mockReset();
  getCurrentUserIdMock.mockReturnValue(null);
  resolveIdentityMock.mockReset();
  resolveIdentityMock.mockResolvedValue(null);
  useHostsMock.mockReset();
  vi.mocked(useHostFileMentions).mockReset();
  useConversationsMock.mockReset();
  useConversationsMock.mockReturnValue({ data: undefined });
  useProjectsMock.mockReset();
  useProjectsMock.mockReturnValue({ ...SUCCESS_QUERY_STATE, data: [] });
  useProjectConfigMock.mockReset();
  useProjectConfigMock.mockReturnValue(DISABLED_QUERY_RESULT);
  useHostModelOptionsMock.mockReset();
  vi.mocked(useSandboxModelOptions).mockReturnValue({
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
  } as unknown as ReturnType<typeof useSandboxModelOptions>);
  vi.mocked(useSandboxUnsupportedAgents).mockReturnValue({
    unsupported: new Map(),
    prefetch: vi.fn(),
  });
  vi.mocked(useSkills).mockReset();
  vi.mocked(useSkills).mockImplementation(
    ({ target, enabled = true, starting = false }) =>
      ({
        skills:
          useAvailableAgentsMock().data?.find(
            (agent: AvailableAgent) => agent.id === target?.agentId,
          )?.skills ?? [],
        skillsWarnings: [],
        skillsStatus: target && enabled ? "ready" : starting ? "loading" : "unavailable",
        refetch: vi.fn(),
      }) as ReturnType<typeof useSkills>,
  );
  useAvailableAgentsMock.mockReset();
  useHostFilesystemMock.mockReset();
  useHostWorktreesMock.mockReset();
  useDirectorySessionsMock.mockReset();
  useRunnerHealthMock.mockReset();
  // Reset the install hooks to their inert defaults: per-test overrides
  // (a pending install set, a callback-firing mutate) must not leak into the
  // next test — a stale pending set would disable the Install button and make
  // a later click a silent no-op.
  vi.mocked(useInstallHarness).mockReturnValue({
    mutate: vi.fn(),
    isPending: false,
  } as unknown as ReturnType<typeof useInstallHarness>);
  vi.mocked(useInstallingHarnesses).mockReturnValue(new Set<string>());
  setOmnigentHostConfig({});
  resetLandingDraft();
  sessionStorage.clear();
  clearSessionDrafts();
  localStorage.clear();
  // host_1's most-recent workspace seeds the field (so submit can enable
  // without manual picks). Tests that exercise the home fallback clear this.
  localStorage.setItem(RECENT_KEY, JSON.stringify({ host_1: ["/Users/corey/repo"] }));
  useDirectorySessionsMock.mockReturnValue({
    data: [],
  } as unknown as ReturnType<typeof useDirectorySessions>);
  useRunnerHealthMock.mockReturnValue(new Map<string, boolean>());
  useHostFilesystemMock.mockReturnValue({
    data: undefined,
    isLoading: false,
    error: null,
    isPlaceholderData: false,
  } as unknown as ReturnType<typeof useHostFilesystem>);
  useHostWorktreesMock.mockImplementation(
    (_hostId, repoPath) =>
      (repoPath === null
        ? DISABLED_QUERY_RESULT
        : {
            ...SUCCESS_QUERY_STATE,
            data: [
              {
                path: repoPath,
                branch: "main",
                is_main: true,
                detached: false,
              },
            ],
          }) as ReturnType<typeof useHostWorktrees>,
  );
  mockHosts([host("online")]);
  mockModelQueries((harness) =>
    harness === "codex-native"
      ? CODEX_MODEL_OPTIONS_RESULT
      : harness === "devin-native"
        ? DEVIN_MODEL_OPTIONS_RESULT
        : CLAUDE_MODEL_OPTIONS_RESULT,
  );
  mockAgents(DEFAULT_LANDING_AGENTS);
}

function mockClaudeModels(
  data: readonly {
    id: string;
    model?: string;
    displayName: string;
    isDefault?: boolean;
  }[],
): void {
  const claudeResult = { ...SUCCESS_QUERY_STATE, data: [...data] };
  mockModelQueries((harness) =>
    harness === "codex-native" ? CODEX_MODEL_OPTIONS_RESULT : claudeResult,
  );
}

function LandingNavigationProbe() {
  const location = useLocation();
  const navigate = useNavigate();
  return (
    <>
      <output data-testid="landing-location">
        {location.pathname + location.search + location.hash}
      </output>
      <button type="button" onClick={() => navigate("?debug=1")}>
        Change unrelated query
      </button>
      <button type="button" onClick={() => navigate("/")}>
        Open a plain new chat
      </button>
      <button type="button" onClick={() => navigate("/?project=Beta")}>
        Open project Beta
      </button>
      <button type="button" onClick={() => navigate("?prompt=Another+request")}>
        Open another prompt link
      </button>
      <button
        type="button"
        onClick={() => navigate("?prompt=Start+note%0A%0A%3E+Card+B&prompt_append=%3E+Card+B")}
      >
        Open a prompt link that adds to the message
      </button>
    </>
  );
}

const hostNavigationCalls = vi.fn();

function useHostNavigate(): ReturnType<typeof useNavigate> {
  const navigate = useNavigate();
  // Embedded hosts serialize partial paths; createPath defaults a missing pathname to "/".
  return useCallback(
    (to: To | number, options?: NavigateOptions) => {
      hostNavigationCalls(to, options);
      if (typeof to === "number") return navigate(to);
      return navigate(typeof to === "string" ? to : createPath(to), options);
    },
    [navigate],
  );
}

function renderLanding(
  infoOverrides: Partial<ServerInfo> | "loading" = {},
  route = "/",
  onRender?: ProfilerOnRenderCallback,
  strictMode = false,
  routing: RoutingApi = reactRouterRouting,
) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  // "loading" renders the probe still pending; `rerenderWith` resolves it later.
  const tree = (overrides: Partial<ServerInfo> | "loading") => (
    <QueryClientProvider client={client}>
      <CapabilitiesProvider
        info={
          overrides === "loading" || overrides === SERVER_INFO_OFFLINE_FALLBACK
            ? (overrides as ServerInfo | "loading")
            : landingInfo(overrides)
        }
      >
        <TooltipProvider>
          <MemoryRouter initialEntries={[route]}>
            <RoutingProvider value={routing}>
              <LandingNavigationProbe />
              {onRender ? (
                <Profiler id="landing" onRender={onRender}>
                  <NewChatLandingScreen />
                </Profiler>
              ) : (
                <NewChatLandingScreen />
              )}
            </RoutingProvider>
          </MemoryRouter>
        </TooltipProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>
  );
  const rendered = render(tree(infoOverrides), { reactStrictMode: strictMode });
  return {
    ...rendered,
    client,
    rerenderWith: (overrides: Partial<ServerInfo> | "loading") =>
      rendered.rerender(tree(overrides)),
  };
}

it.each([false, undefined])("explains unavailable nested-agent links (%s)", (capability) => {
  renderLanding({ sibling_sessions: capability }, "/?sibling=source");
  expect(screen.getByRole("alert")).toHaveTextContent("Nested agents are not available");
  expect(screen.queryByTestId("new-chat-landing-submit")).toBeNull();
});

// Factory is on for this viewer and the homepage starter cards are switched on.
const FACTORY_IDEAS_INFO: Partial<ServerInfo> = {
  factory_available: true,
  features: { codex_plan_at_launch: true, factory: true, factory_home_ideas: true },
};

function landingInfo(infoOverrides: Partial<ServerInfo>): ServerInfo {
  return {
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
    smart_routing_enabled: false,
    // Default stub: the external AI-Gateway router alone, which is the world the
    // gateway-gating cases below were written against (off-gateway family → no
    // routing). Cases that exercise the built-in judge pass the field
    // explicitly.
    smart_routing_sources: { external: infoOverrides.smart_routing_enabled === true, oss: false },
    features: {
      harness_install: infoOverrides.harness_install_enabled === true,
      codex_plan_at_launch: true,
    },
    harness_install_enabled: false,
    installable_harnesses: [],
    dictation_available: false,
    ...infoOverrides,
  };
}

function tooltipKeys(tooltip: HTMLElement): string[] {
  return Array.from(tooltip.querySelectorAll('[data-slot="kbd"]')).map(
    (key) => key.textContent ?? "",
  );
}

describe("prompt URL handoff", () => {
  beforeEach(setupLandingMocks);
  beforeEach(() => hostNavigationCalls.mockClear());

  it.each(["/omnigent", "/omnigent/", "/tools/omnigent"])(
    "keeps an embedded prompt link under %s with host navigation",
    (pathname) => {
      const routing = basenamedRouting(pathname.replace(/\/$/, ""), {
        ...reactRouterRouting,
        useNavigate: useHostNavigate,
      });
      renderLanding({}, `${pathname}?o=123&prompt=sdffsdff#composer`, undefined, false, routing);
      expect(screen.getByTestId("new-chat-landing-input")).toHaveValue("sdffsdff");
      expect(screen.getByTestId("landing-location")).toHaveTextContent(
        `${pathname}?o=123#composer`,
      );
      expect(authenticatedFetchMock).not.toHaveBeenCalled();
      expect(hostNavigationCalls).not.toHaveBeenCalled();
    },
  );

  it("prefills prompt without starting a session", () => {
    const prompt = 'src/example.ts\nExplain a + b & fix "λ" <script> as plain text';
    renderLanding({}, `/?${new URLSearchParams({ prompt, o: "123" })}#composer`);
    expect(screen.getByTestId("new-chat-landing-input")).toHaveValue(prompt);
    expect(screen.getByTestId("landing-location")).toHaveTextContent("/?o=123#composer");
    expect(authenticatedFetchMock).not.toHaveBeenCalled();
  });

  it("preserves unrelated query parameters while consuming prompt", () => {
    renderLanding({}, "/?prompt=Linked&task=Unrelated");
    expect(screen.getByTestId("new-chat-landing-input")).toHaveValue("Linked");
    expect(screen.getByTestId("landing-location")).toHaveTextContent("/?task=Unrelated");
  });

  it("fills in a handed-off message, then releases it", () => {
    const notes = new File(["meeting notes"], "notes.txt", { type: "text/plain" });
    const link = newSessionLocation("Linked", [notes]);
    const token = new URLSearchParams(link.split("?")[1]).get(NEW_SESSION_HANDOFF_PARAM);
    // Strict Mode runs the read twice; the files must still land once.
    renderLanding({}, link, undefined, true);
    expect(screen.getByTestId("new-chat-landing-input")).toHaveValue("Linked");
    expect(screen.getAllByRole("button", { name: "Remove notes.txt" })).toHaveLength(1);
    expect(screen.getByTestId("landing-location").textContent).toBe("/");
    expect(peekNewSessionHandoff(token)).toBeNull();
  });

  it.each([
    ["text only", "Copied text", [] as File[], []],
    ["attachments only", "", [new File(["notes"], "notes.txt")], ["notes.txt"]],
  ])("replaces a parked draft with a handed-off message (%s)", (_case, text, files, names) => {
    const parked = renderLanding();
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "Unrelated draft" },
    });
    fireEvent.change(screen.getByTestId("new-chat-landing-file-input"), {
      target: { files: [new File(["data"], "draft.png", { type: "image/png" })] },
    });
    expect(screen.getByAltText("draft.png")).toBeTruthy();
    parked.unmount();

    renderLanding({}, newSessionLocation(text, files));
    expect(screen.getByTestId("new-chat-landing-input")).toHaveValue(text);
    expect(screen.queryByAltText("draft.png")).toBeNull();
    for (const name of names) {
      expect(screen.getByRole("button", { name: `Remove ${name}` })).toBeTruthy();
    }
  });

  it("does not treat task as a prompt parameter", () => {
    renderLanding({}, "/?task=Unrelated");
    expect(screen.getByTestId("new-chat-landing-input")).toHaveValue("");
    expect(screen.getByTestId("landing-location")).toHaveTextContent("/?task=Unrelated");
  });

  it("keeps edits when unrelated query parameters change", () => {
    renderLanding({}, "/?prompt=Initial");
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "Edited by the user" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Change unrelated query" }));
    expect(screen.getByTestId("new-chat-landing-input")).toHaveValue("Edited by the user");
    fireEvent.click(screen.getByRole("button", { name: "Open another prompt link" }));
    expect(screen.getByTestId("new-chat-landing-input")).toHaveValue("Another request");
  });

  it("adds a link's added text after the message the viewer edited, or takes its prompt when empty", () => {
    renderLanding({}, "/?prompt=Start+note%0A%0A%3E+Card+A");
    const input = () => screen.getByTestId("new-chat-landing-input");
    // The viewer removed the first quote and wrote their own words.
    fireEvent.change(input(), { target: { value: "Start note\n\nMy comment" } });
    fireEvent.click(
      screen.getByRole("button", { name: "Open a prompt link that adds to the message" }),
    );
    expect(input()).toHaveValue("Start note\n\nMy comment\n\n> Card B");
    expect(screen.getByTestId("landing-location")).not.toHaveTextContent("prompt_append");

    fireEvent.change(input(), { target: { value: "" } });
    fireEvent.click(
      screen.getByRole("button", { name: "Open a prompt link that adds to the message" }),
    );
    expect(input()).toHaveValue("Start note\n\n> Card B");
  });

  it("remembers which space's link its draft came from, through edits, until another link replaces it", () => {
    renderLanding({}, "/?prompt=Start+note&space_start=app-1");
    // Right away, before any edit: a second Reply then adds to this draft.
    expect(newSessionHoldsSpaceDraft("app-1")).toBe(true);
    fireEvent.click(
      screen.getByRole("button", { name: "Open a prompt link that adds to the message" }),
    );
    expect(screen.getByTestId("new-chat-landing-input")).toHaveValue("Start note\n\n> Card B");
    expect(newSessionHoldsSpaceDraft("app-1")).toBe(true);
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "Start note\n\nMy comment" },
    });
    expect(newSessionHoldsSpaceDraft("app-1")).toBe(true);
    expect(newSessionHoldsSpaceDraft("app-2")).toBe(false);

    fireEvent.click(screen.getByRole("button", { name: "Open another prompt link" }));
    expect(screen.getByTestId("new-chat-landing-input")).toHaveValue("Another request");
    expect(newSessionHoldsSpaceDraft("app-1")).toBe(false);
  });

  it.each([
    ["with nothing here before", null, "Start note\n\n> Card B"],
    ["after a parked draft", "My edited message", "My edited message\n\n> Card B"],
  ])(
    "adds a fresh mount's added text once under React's development replay, %s",
    (_case, parkedText, expected) => {
      if (parkedText !== null) {
        const parked = renderLanding();
        fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
          target: { value: parkedText },
        });
        parked.unmount();
      }
      renderLanding(
        {},
        "/?prompt=Start+note%0A%0A%3E+Card+B&prompt_append=%3E+Card+B",
        undefined,
        true,
      );
      expect(screen.getByTestId("new-chat-landing-input")).toHaveValue(expected);
    },
  );

  it("overrides an old draft with a new link, then restores subsequent edits", () => {
    const first = renderLanding();
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "Old draft" },
    });
    first.unmount();
    const linked = renderLanding({}, "/?prompt=Linked+request", undefined, true);
    expect(screen.getByTestId("new-chat-landing-input")).toHaveValue("Linked request");
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "Revised link" },
    });
    linked.unmount();
    renderLanding();
    expect(screen.getByTestId("new-chat-landing-input")).toHaveValue("Revised link");
  });

  it.each(["", "   ", "\n\t"])("ignores an empty prompt (%j) without erasing a draft", (prompt) => {
    const first = renderLanding();
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "Keep my draft" },
    });
    first.unmount();
    renderLanding({}, `/?${new URLSearchParams({ prompt })}`);
    expect(screen.getByTestId("new-chat-landing-input")).toHaveValue("Keep my draft");
  });

  it("preserves a deployment prefix and project context", () => {
    renderLanding({}, "/omnigent/?project=docs&prompt=Review+this&o=123#composer");
    expect(screen.getByTestId("new-chat-landing-input")).toHaveValue("Review this");
    expect(screen.getByTestId("landing-location")).toHaveTextContent(
      "/omnigent/?project=docs&o=123#composer",
    );
  });
});

/** Open the picker and commit (select + close) an agent by clicking its row. */
/** Drop the mounted landing screen + its in-memory draft, keeping localStorage. */
function remountLanding(infoOverrides: Partial<ServerInfo> = {}): void {
  cleanup();
  resetLandingDraft();
  renderLanding(infoOverrides);
}

describe("model picker hotkey", () => {
  beforeEach(setupLandingMocks);

  it("cycles the full Pi catalog after searching the model menu", () => {
    mockAgents([testAgent("a_pi", "pi-native-ui", { display_name: "Pi", harness: "pi-native" })]);
    // Long enough for the menu to offer search.
    mockModelQueries(() => ({
      ...SUCCESS_QUERY_STATE,
      data: [..."abcdefghij"].map((letter) => ({
        id: `model-${letter}`,
        model: `model-${letter}`,
        displayName: `Model ${letter.toUpperCase()}`,
        isDefault: letter === "a",
      })),
    }));
    renderLanding();
    fireEvent.keyDown(window, { code: "KeyM", ctrlKey: true, shiftKey: true });
    fireEvent.change(screen.getByRole("textbox", { name: "Search models" }), {
      target: { value: "model-a" },
    });
    expect(screen.queryByRole("menuitemcheckbox", { name: "Model B" })).toBeNull();
    closeMenu();
    const input = screen.getByTestId("new-chat-landing-input");
    act(() => input.focus());
    fireEvent.keyDown(input, { code: "KeyM", ctrlKey: true, altKey: true });
    expect(screen.getByRole("menuitemcheckbox", { name: "Model B" })).toHaveAttribute(
      "aria-checked",
      "true",
    );
    fireEvent.keyDown(input, { code: "KeyM", ctrlKey: true, altKey: true });
    expect(screen.getByRole("menuitemcheckbox", { name: "Model C" })).toHaveAttribute(
      "aria-checked",
      "true",
    );
  });

  it("previews the cycled launch model and its effort ladder with the draft focused", async () => {
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    renderLanding();
    selectAgent("a2");
    const input = screen.getByTestId("new-chat-landing-input");
    fireEvent.change(input, { target: { value: "unfinished task" } });
    act(() => input.focus());

    fireEvent.keyDown(input, { code: "KeyM", ctrlKey: true, altKey: true });
    expect(screen.getByTestId("new-chat-landing-agent-model-value")).toHaveTextContent("GPT-5.6");
    expect(
      await screen.findByTestId("new-chat-landing-agent-model-databricks-gpt-5-6"),
    ).toHaveAttribute("aria-checked", "true");
    for (const effort of ["Medium", "High", "xHigh"]) {
      fireEvent.keyDown(input, { code: "KeyE", ctrlKey: true, altKey: true });
      expect(screen.getByTestId("new-chat-landing-agent-effort-value")).toHaveTextContent(effort);
    }
    fireEvent.keyDown(input, { code: "KeyE", ctrlKey: true, altKey: true });
    expect(screen.queryByTestId("new-chat-landing-agent-effort-value")).toBeNull();
    fireEvent.keyDown(input, { code: "KeyE", ctrlKey: true, altKey: true });
    expect(screen.getByTestId("new-chat-landing-agent-effort-value")).toHaveTextContent("Medium");
    expect(await screen.findByTestId("new-chat-landing-agent-effort-medium")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(input).toHaveFocus();
    expect(input).toHaveValue("unfinished task");
    expect(authenticatedFetchMock).not.toHaveBeenCalled();

    await act(async () => fireEvent.submit(screen.getByTestId("new-chat-landing-composer")));
    expect((await readCreateBody()).body).toMatchObject({
      agent_id: "a2",
      model_override: "databricks-gpt-5-6",
      reasoning_effort: "medium",
    });
  });

  it("drills into the selected harness's model submenu on Ctrl+Shift+M and focuses its model", async () => {
    const user = userEvent.setup();
    mockAgents(DEFAULT_LANDING_AGENTS);
    renderLanding();
    // Nothing open yet.
    expect(screen.queryByTestId("new-chat-landing-agent-models")).toBeNull();

    // jsdom's navigator is non-mac, so the hook expects Ctrl (not Cmd).
    fireEvent.keyDown(window, { code: "KeyM", ctrlKey: true, shiftKey: true });

    // Lands directly on the selected harness's edit submenu (Models / Effort),
    // not just the harness list.
    expect(await screen.findByTestId("new-chat-landing-agent-models")).toBeVisible();
    const selectedModel = within(screen.getByTestId("new-chat-landing-agent-models")).getByRole(
      "menuitemcheckbox",
      { name: "Default" },
    );
    await waitFor(() => expect(selectedModel).toHaveFocus());
    await user.keyboard("{ArrowDown}");
    const nextModel = screen.getByRole("menuitemcheckbox", { name: "Opus 4.8" });
    expect(nextModel).toHaveFocus();

    // Focus remains where the user moved it, and the shortcut works again
    // after returning to the already-open harness menu.
    await act(
      () =>
        new Promise((resolve) => {
          window.setTimeout(resolve, 200);
        }),
    );
    expect(nextModel).toHaveFocus();
    await user.keyboard("{ArrowLeft}");
    expect(screen.getByRole("menuitem", { name: "Claude Code" })).toHaveFocus();
    fireEvent.keyDown(window, { code: "KeyM", ctrlKey: true, shiftKey: true });
    await waitFor(() =>
      expect(
        within(screen.getByTestId("new-chat-landing-agent-models")).getByRole("menuitemcheckbox", {
          name: "Default",
        }),
      ).toHaveFocus(),
    );
  });
});

/**
 * Type *prompt* into the landing composer, submit, and read the create call.
 *
 * Returns both spellings the payload assertions need: the parsed body for
 * field checks and the raw JSON so "no field of any spelling rode along"
 * negative assertions can substring-search it.
 */
async function submitAndReadBody(
  prompt = "ship it",
): Promise<{ raw: string; body: Record<string, unknown> }> {
  fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
    target: { value: prompt },
  });
  expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled();
  fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
  return readCreateBody();
}

/** Wait for the create POST and read its raw + parsed body. */
async function readCreateBody(): Promise<{ raw: string; body: Record<string, unknown> }> {
  await waitFor(() =>
    expect(
      authenticatedFetchMock.mock.calls.some(
        ([url, init]) => url === "/v1/sessions" && (init as RequestInit | undefined)?.body,
      ),
    ).toBe(true),
  );
  const call = authenticatedFetchMock.mock.calls.find(([url]) => url === "/v1/sessions")!;
  const raw = (call[1] as RequestInit).body as string;
  return { raw, body: JSON.parse(raw) as Record<string, unknown> };
}

function selectAgent(agentId: string): void {
  fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
  fireEvent.click(screen.getByTestId(`new-chat-landing-agent-${agentId}`));
  closeMenu();
}

function openPermissions(): void {
  fireEvent.pointerDown(screen.getByTestId("new-chat-landing-permission-chip"), { button: 0 });
}

function pickPermissionOption(value: string): void {
  openPermissions();
  fireEvent.click(screen.getByTestId(`new-chat-landing-permission-option-${value}`));
}

/**
 * Select a harness that may live under the picker's "More" submenu. Fully
 * supported harnesses list inline even when they need setup; everything else
 * folds into "More". Drills in only when the row isn't already inline, so
 * callers don't have to track which side of the split their fixture lands on.
 */
function selectUnconfiguredAgent(agentId: string): void {
  fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
  if (screen.queryByTestId(`new-chat-landing-agent-${agentId}`) == null) {
    fireEvent.click(screen.getByTestId("new-chat-landing-harness-more"));
  }
  fireEvent.click(screen.getByTestId(`new-chat-landing-agent-${agentId}`));
  closeMenu();
}

function breakSelectedHarness(
  agentId: string,
  harness: string,
  readiness: boolean | string,
  hostOverrides: Partial<Host> = {},
): void {
  selectAgent(agentId);
  mockHosts([
    {
      ...host("online"),
      ...hostOverrides,
      configured_harnesses: {
        "claude-native": true,
        "codex-native": true,
        [harness]: readiness,
      },
    } as Host,
  ]);
  fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
    target: { value: "Harness readiness changed" },
  });
}

/** Select <agentId>, then open its Edit submenu. */
function openAgentConfig(agentId: string): void {
  openAgentModels(agentId);
}

function clickAgentConfig(agentId: string): void {
  const edit = screen.getByTestId(`new-chat-landing-agent-config-${agentId}`);
  fireEvent.pointerDown(edit, { button: 0 });
  fireEvent.click(edit);
}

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
  clickAgentConfig(agentId);
}

function pickPrimaryOption(section: "model" | "effort", label: string): void {
  const scope =
    section === "effort"
      ? screen.getByTestId("new-chat-landing-agent-efforts")
      : screen.getByTestId("new-chat-landing-agent-models").closest<HTMLElement>('[role="menu"]')!;
  fireEvent.click(within(scope).getByRole("menuitemcheckbox", { name: label }));
}
function selectedPickerModel(): HTMLElement {
  return screen
    .getAllByRole("menuitemcheckbox", { checked: true })
    .find((item) => item.dataset.testid?.startsWith("new-chat-landing-agent-model-"))!;
}
function selectedPickerEffort(): HTMLElement {
  return within(screen.getByTestId("new-chat-landing-agent-efforts")).getByRole(
    "menuitemcheckbox",
    { checked: true },
  );
}
function closePrimaryPicker(): void {
  fireEvent.keyDown(
    screen.getByTestId("new-chat-landing-agent-models").closest<HTMLElement>('[role="menu"]')!,
    { key: "Escape" },
  );
  const row = screen.queryByTestId("new-chat-landing-agent-a1");
  if (row) fireEvent.keyDown(row, { key: "Escape" });
}

/** Open a Radix Select trigger (opens on pointerdown in jsdom). */
function openSelect(testId: string): void {
  if (testId === "new-chat-landing-config-harness") {
    expect(screen.getByTestId(testId)).toBeVisible();
    return;
  }
  fireEvent.pointerDown(screen.getByTestId(testId), { button: 0 });
  fireEvent.click(screen.getByTestId(testId));
}

/** Open a Select, or use the inline Agent SDK section, and choose <label>. */
function pickSelectOption(triggerTestId: string, label: string): void {
  if (triggerTestId === "new-chat-landing-config-harness") {
    const option = within(screen.getByTestId(triggerTestId))
      .getAllByRole("menuitemcheckbox")
      .find((item) => item.textContent?.startsWith(label));
    expect(option).toBeDefined();
    fireEvent.click(option!);
    return;
  }
  openSelect(triggerTestId);
  fireEvent.click(screen.getByText(label));
}

/** Dismiss any open menu. */
function closeMenu(): void {
  fireEvent.keyDown(document.activeElement ?? document.body, { key: "Escape" });
}

/** Close the Edit submenu; SDK choices persist immediately. */
function saveConfig(): void {
  closeMenu();
}

describe("NewChatLandingScreen initial picker loading", () => {
  const pendingModels = { ...PENDING_QUERY_STATE, data: undefined };
  const preferredModels = {
    ...SUCCESS_QUERY_STATE,
    data: [
      { id: "opus", displayName: "Opus 4.8", isDefault: true },
      {
        id: "fable",
        model: "system.ai.claude-fable-5-1[1m]",
        displayName: "Fable 5.1 (1M context)",
      },
    ],
  };

  beforeEach(setupLandingMocks);
  afterEach(() => {
    cleanup();
    localStorage.clear();
  });

  function editDraft(message: string) {
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: message },
    });
  }

  function expectLoading() {
    const loading = screen.getByTestId("new-chat-landing-picker-loading");
    expect(loading).toBeVisible();
    expect(screen.getByRole("status", { name: "Loading session configuration" })).toBe(loading);
    expect(screen.queryByText("No agents")).toBeNull();
    expect(screen.queryByText("Models unavailable")).toBeNull();
    expect(screen.getByTestId("new-chat-landing-input")).toBeEnabled();
    return loading;
  }

  function expectReadyPicker() {
    expect(screen.queryByTestId("new-chat-landing-picker-loading")).toBeNull();
    expect(screen.getByTestId("new-chat-landing-input")).toBeEnabled();
    return screen.getByTestId("new-chat-landing-agent-select");
  }

  it("keeps one placeholder through agents, host selection, models, and saved preference seeding", async () => {
    localStorage.setItem(LAST_AGENT_KEY, "a1");
    localStorage.setItem("omnigent:last-host-choice", "host_1");
    localStorage.setItem(
      HARNESS_OPTIONS_KEY,
      JSON.stringify({ "claude-native": { model: "fable", effort: "max" } }),
    );
    mockAgents(undefined);
    mockHosts(undefined);
    mockModelQueries(() => pendingModels);
    const readyCommits: string[] = [];
    renderLanding({}, "/", () => {
      if (screen.queryByTestId("new-chat-landing-picker-loading")) return;
      const picker = screen.queryByTestId("new-chat-landing-agent-select");
      if (picker) readyCommits.push(picker.textContent ?? "");
    });

    const loading = expectLoading();
    editDraft("Draft typed before agents arrive");
    expect(expectLoading()).toBe(loading);

    mockAgents(DEFAULT_LANDING_AGENTS);
    editDraft("Draft typed while hosts load");
    expect(expectLoading()).toBe(loading);
    expect(useHostModelOptionsMock).toHaveBeenCalledWith(
      null,
      "claude-native",
      false,
      expect.any(Object),
    );

    mockHosts([host("online")]);
    editDraft("Draft typed while models load");
    expect(expectLoading()).toBe(loading);
    expect(useHostModelOptionsMock).toHaveBeenCalledWith(
      "host_1",
      "claude-native",
      true,
      expect.any(Object),
    );

    mockModelQueries((harness) => (harness === "claude-native" ? preferredModels : pendingModels));
    editDraft("Keep this draft when configuration finishes loading");
    await waitFor(() => expect(expectReadyPicker()).toHaveTextContent("Fable 5.1"));
    expect(expectReadyPicker()).toHaveTextContent("Max");
    expect(screen.getByTestId("new-chat-landing-input")).toHaveValue(
      "Keep this draft when configuration finishes loading",
    );
    expect(readyCommits.length).toBeGreaterThan(0);
    for (const text of readyCommits) {
      expect(text).toContain("Fable 5.1");
      expect(text).toContain("Max");
    }
  });

  it("keeps ready cached selections visible during background refetches", () => {
    localStorage.setItem(
      HARNESS_OPTIONS_KEY,
      JSON.stringify({ "claude-native": { model: "fable", effort: "max" } }),
    );
    mockModelQueries(() => preferredModels);
    renderLanding();
    const picker = expectReadyPicker();
    expect(picker).toHaveTextContent("Fable 5.1");
    expect(picker).toHaveTextContent("Max");

    const refreshing = { isFetching: true, fetchStatus: "fetching" } as const;
    mockAgents(DEFAULT_LANDING_AGENTS, refreshing);
    mockHosts([host("online")], refreshing);
    const refreshingModels = { ...preferredModels, ...refreshing };
    mockModelQueries(() => refreshingModels);
    editDraft("Continue typing during refresh");

    expect(expectReadyPicker()).toBe(picker);
    expect(picker).toHaveTextContent("Fable 5.1");
    expect(picker).toHaveTextContent("Max");
    expect(screen.queryByText("No agents")).toBeNull();
    expect(screen.queryByText("Models unavailable")).toBeNull();
  });

  it.each(["agents", "models"] as const)(
    "exits initial loading when the %s query succeeds with an empty list",
    (source) => {
      if (source === "agents") mockAgents(undefined);
      else mockModelQueries(() => pendingModels);
      renderLanding();
      expectLoading();

      if (source === "agents") mockAgents([]);
      else {
        const emptyModels = { ...SUCCESS_QUERY_STATE, data: [] };
        mockModelQueries(() => emptyModels);
      }
      editDraft("The request completed with no entries");

      expect(expectReadyPicker()).toHaveTextContent(
        source === "agents" ? "No agents" : "Models unavailable",
      );
      if (source === "agents") expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled();
    },
  );

  it.each([
    { source: "agents", project: false },
    { source: "hosts", project: false },
    { source: "models", project: false },
    { source: "agents", project: true },
    { source: "hosts", project: true },
    { source: "project config", project: true },
  ] as const)(
    "exits initial loading after a $source error (project=$project)",
    ({ source, project }) => {
      if (project) {
        useProjectsMock.mockReturnValue({
          ...SUCCESS_QUERY_STATE,
          data: [{ id: "proj_alpha", name: "Alpha" }],
        });
        useProjectConfigMock.mockReturnValue({
          ...SUCCESS_QUERY_STATE,
          data: { host_id: "host_1", ...(source === "agents" ? {} : { agent_id: "a1" }) },
        });
      }
      if (source === "agents") mockAgents(undefined);
      else if (source === "hosts") mockHosts(undefined);
      else if (source === "models") mockModelQueries(() => pendingModels);
      else useProjectConfigMock.mockReturnValue(pendingModels);
      renderLanding({}, project ? "/?project=Alpha" : "/");
      expectLoading();

      const failed = {
        ...SUCCESS_QUERY_STATE,
        status: "error",
        isSuccess: false,
        isError: true,
        error: new Error(`${source} failed`),
      } as const;
      if (source === "agents") mockAgents(undefined, failed);
      else if (source === "hosts") mockHosts(undefined, failed);
      else if (source === "models") {
        const failedModels = { ...failed, data: undefined };
        mockModelQueries(() => failedModels);
      } else useProjectConfigMock.mockReturnValue({ ...failed, data: undefined });
      editDraft("Keep the composer usable after a failed request");

      expectReadyPicker();
    },
  );

  it.each(["no connected hosts", "a missing remembered host"])(
    "does not wait forever on disabled model queries with %s",
    (scenario) => {
      if (scenario === "a missing remembered host") {
        localStorage.setItem("omnigent:last-host-choice", "host_missing");
      } else mockHosts([]);
      mockModelQueries(() => pendingModels);
      renderLanding();

      expect(screen.getByTestId("new-chat-landing-host-chip")).toHaveAccessibleName(
        expect.stringContaining("No host selected"),
      );
      expect(screen.getByTestId("new-chat-landing-workspace-chip")).toHaveAccessibleName(
        "Working directory: No host selected",
      );
      expect(screen.getByTestId("new-chat-landing-workspace-chip")).toBeDisabled();
      expect(screen.getByTestId("new-chat-landing-workspace-chip")).not.toHaveTextContent(
        "No host selected",
      );
      expect(screen.getByTestId("new-chat-landing-branch-chip")).toHaveAccessibleName(
        "No host selected",
      );
      expect(screen.getByTestId("new-chat-landing-branch-chip")).toBeDisabled();
      expect(screen.getByTestId("new-chat-landing-branch-chip")).not.toHaveTextContent(
        "No host selected",
      );
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(
        "No host selected",
      );
      expect(screen.getByTestId("new-chat-landing-agent-select")).toBeDisabled();
      expect(screen.getByTestId("new-chat-landing-permission-chip")).toHaveAccessibleName(
        "Permission mode: No host selected",
      );
      expect(screen.getByTestId("new-chat-landing-permission-chip")).not.toHaveTextContent(
        "No host selected",
      );
      expect(screen.getByTestId("new-chat-landing-permission-chip")).toBeDisabled();
      expect(useHostModelOptionsMock).toHaveBeenCalledWith(
        null,
        "claude-native",
        false,
        expect.any(Object),
      );
    },
  );

  it("does not wait on disabled host model probes for a managed sandbox", () => {
    mockHosts([]);
    mockModelQueries(() => pendingModels);
    renderLanding({ managed_sandboxes_enabled: true });

    expect(expectReadyPicker()).toHaveAccessibleName(/Claude Code/);
    expect(useHostModelOptionsMock).toHaveBeenCalledWith(
      null,
      "claude-native",
      false,
      expect.any(Object),
    );
  });

  it.each([
    // Cursor lists its own catalog; see the next case.
    { harness: "opencode-native", label: "OpenCode" },
  ])("does not request unrelated model catalogs for $label", ({ harness, label }) => {
    mockAgents([
      {
        id: "a_no_models",
        name: `${harness}-ui`,
        display_name: label,
        description: null,
        harness,
        skills: [],
      },
    ]);
    mockModelQueries(() => pendingModels);
    renderLanding();

    expect(expectReadyPicker()).toHaveAccessibleName(new RegExp(label));
    expect(useHostModelOptionsMock).toHaveBeenCalledWith(
      "host_1",
      "claude-native",
      false,
      expect.any(Object),
    );
  });

  it("waits only for the selected host's Cursor catalog before showing Cursor", () => {
    mockAgents([
      {
        id: "a_cursor",
        name: "cursor-native-ui",
        display_name: "Cursor",
        description: null,
        harness: "cursor-native",
        skills: [],
      },
    ]);
    mockModelQueries(() => pendingModels);
    renderLanding();

    const loading = expectLoading();
    expect(useHostModelOptionsMock).toHaveBeenCalledWith("host_1", "cursor-native", true, {
      poll: true,
    });
    expect(useHostModelOptionsMock).toHaveBeenCalledWith(
      "host_1",
      "claude-native",
      false,
      expect.any(Object),
    );
    editDraft("Cursor is still listing models");
    expect(expectLoading()).toBe(loading);

    const cursorModels = {
      ...SUCCESS_QUERY_STATE,
      data: [{ id: "auto", displayName: "Auto", isDefault: true }],
    };
    mockModelQueries((harness) => (harness === "cursor-native" ? cursorModels : pendingModels));
    editDraft("Cursor models arrived");
    expect(expectReadyPicker()).toHaveAccessibleName(/Cursor.*Auto/);
  });

  it("waits for project config, pinned agents, and the configured host's model before showing its defaults", () => {
    localStorage.setItem(LAST_AGENT_KEY, "a2");
    localStorage.setItem(
      HARNESS_OPTIONS_KEY,
      JSON.stringify({ "claude-native": { model: "opus", effort: "max" } }),
    );
    mockHosts([host("online"), host("online", 2)]);
    useProjectsMock.mockReturnValue({ ...PENDING_QUERY_STATE, data: undefined });
    useProjectConfigMock.mockImplementation((id: string | null) =>
      id === null ? DISABLED_QUERY_RESULT : pendingModels,
    );
    let pinnedAgentsReady = false;
    useAvailableAgentsMock.mockImplementation(
      (options) =>
        (options?.pinnedAgentIds?.includes("a1") && !pinnedAgentsReady
          ? { ...PENDING_QUERY_STATE, data: undefined }
          : { ...SUCCESS_QUERY_STATE, data: DEFAULT_LANDING_AGENTS }) as ReturnType<
          typeof useAvailableAgents
        >,
    );
    mockModelQueries(() => pendingModels);
    renderLanding({}, "/?project=Alpha");
    const loading = expectLoading();

    useProjectsMock.mockReturnValue({
      ...SUCCESS_QUERY_STATE,
      data: [{ id: "proj_alpha", name: "Alpha" }],
    });
    editDraft("Waiting for the project config");
    expect(expectLoading()).toBe(loading);
    expect(useProjectConfigMock).toHaveBeenCalledWith("proj_alpha");

    useProjectConfigMock.mockReturnValue({
      ...SUCCESS_QUERY_STATE,
      data: { host_id: "host_2", agent_id: "a1", model: "fable" },
    });
    editDraft("Waiting for the pinned agent");
    expect(expectLoading()).toBe(loading);
    expect(useAvailableAgentsMock).toHaveBeenCalledWith({ pinnedAgentIds: ["a1", "a2"] });

    pinnedAgentsReady = true;
    editDraft("Waiting for the configured host's models");
    expect(expectLoading()).toBe(loading);
    expect(useHostModelOptionsMock).toHaveBeenCalledWith(
      "host_2",
      "claude-native",
      true,
      expect.any(Object),
    );

    mockModelQueries(() => preferredModels);
    editDraft("The project defaults are ready");
    expect(expectReadyPicker()).toHaveTextContent("Fable 5.1");
    expect(expectReadyPicker()).toHaveTextContent("Max");
    expect(screen.getByTestId("new-chat-landing-host-chip")).toHaveAccessibleName(/machine-2/);
  });

  /** The session list never answers; each stored agent id stands as `statuses` says. */
  function mockPendingListWith(statuses: Record<string, "found" | "absent" | "pending">) {
    useAvailableAgentsMock.mockReturnValue({
      ...SUCCESS_QUERY_STATE,
      data: DEFAULT_LANDING_AGENTS,
      isPlaceholderData: true,
      pinnedAgentStatus: statuses,
    } as unknown as ReturnType<typeof useAvailableAgents>);
  }

  function openProject() {
    mockHosts([host("online")]);
    useProjectsMock.mockReturnValue({
      ...SUCCESS_QUERY_STATE,
      data: [{ id: "proj_alpha", name: "Alpha" }],
    });
    useProjectConfigMock.mockImplementation((id: string | null) =>
      id === null
        ? DISABLED_QUERY_RESULT
        : ({
            ...SUCCESS_QUERY_STATE,
            data: { host_id: "host_1" },
          } as unknown as ReturnType<typeof useProjectConfigMock>),
    );
    mockModelQueries(() => preferredModels);
  }

  it.each([
    { status: "found", ready: true },
    { status: "pending", ready: false },
  ] as const)(
    "shows a project's picker while the session list is pending only once its last-used agent is $status",
    ({ status, ready }) => {
      localStorage.setItem(LAST_AGENT_KEY, "a1");
      openProject();
      mockPendingListWith({ a1: status });
      renderLanding({}, "/?project=Alpha");

      if (ready) expectReadyPicker();
      else expectLoading();
    },
  );

  it("waits on the remembered agent once the project's stale last start agent is gone", () => {
    localStorage.setItem(LAST_AGENT_KEY, "a2");
    writeProjectLaunchDefaults("proj_alpha", { agentId: "a_stale_start" }, { host_id: "host_1" });
    openProject();
    mockPendingListWith({ a_stale_start: "absent", a2: "pending" });
    const { rerenderWith } = renderLanding({}, "/?project=Alpha");

    expectLoading();
    // Once the remembered agent resolves it is the one selected, not the default.
    mockPendingListWith({ a_stale_start: "absent", a2: "found" });
    rerenderWith({});
    expect(expectReadyPicker()).toHaveAccessibleName(
      new RegExp(DEFAULT_LANDING_AGENTS.find((agent) => agent.id === "a2")!.display_name),
    );
  });

  it("does not let a draft another project discarded stand in for the project's own agent", () => {
    localStorage.setItem(LAST_AGENT_KEY, "a1");
    landingDrafts.set(null, {
      draft: { project: "Beta", message: "", pickedAgentId: "a1", mcpRegistryServices: [] },
      revision: 0,
    } as unknown as ReturnType<typeof landingDrafts.get> & object);
    writeProjectLaunchDefaults("proj_beta", { agentId: "a2" }, { host_id: "host_1" });
    openProject();
    useProjectsMock.mockReturnValue({
      ...SUCCESS_QUERY_STATE,
      data: [
        { id: "proj_alpha", name: "Alpha" },
        { id: "proj_beta", name: "Beta" },
      ],
    });
    mockPendingListWith({ a1: "found", a2: "pending" });
    try {
      const { rerenderWith } = renderLanding({}, "/?project=Alpha");
      // Moving to Beta without remounting discards the draft's agent, so Beta's own
      // last start is the one waited on, not the listed agent the draft named.
      fireEvent.click(screen.getByText("Open project Beta"));
      expectLoading();

      mockPendingListWith({ a1: "found", a2: "found" });
      rerenderWith({});
      expect(expectReadyPicker()).toHaveAccessibleName(
        new RegExp(DEFAULT_LANDING_AGENTS.find((agent) => agent.id === "a2")!.display_name),
      );
    } finally {
      landingDrafts.delete(null);
    }
  });

  it("ignores a stale global preference when the project's last start agent is known", () => {
    // The project's last start outranks the global preference, whose lookup is still open.
    localStorage.setItem(LAST_AGENT_KEY, "a_stale");
    writeProjectLaunchDefaults("proj_alpha", { agentId: "a1" }, { host_id: "host_1" });
    openProject();
    mockPendingListWith({ a1: "found", a_stale: "pending" });
    renderLanding({}, "/?project=Alpha");

    expectReadyPicker();
  });
});

describe("NewChatLandingScreen remembered agent while the session list is pending", () => {
  const pendingModels = { ...PENDING_QUERY_STATE, data: undefined };

  beforeEach(() => {
    setupLandingMocks();
    mockHosts([host("online")]);
    mockModelQueries(() => pendingModels);
  });

  /** The list holds only catalog rows; a pin is resolved once every pinned id is listed. */
  function listWithPinsResolvedOnlyWhenListed() {
    useAvailableAgentsMock.mockImplementation(
      (options) =>
        ({
          ...SUCCESS_QUERY_STATE,
          data: DEFAULT_LANDING_AGENTS,
          isPlaceholderData: true,
          pinnedAgentStatus: Object.fromEntries(
            (options?.pinnedAgentIds ?? []).map((id) => [
              id,
              DEFAULT_LANDING_AGENTS.some((agent) => agent.id === id) ? "found" : "pending",
            ]),
          ),
        }) as unknown as ReturnType<typeof useAvailableAgents>,
    );
  }

  it("selects no other agent in place of a remembered one that is not yet resolved", () => {
    localStorage.setItem(LAST_AGENT_KEY, "a_only_in_a_session");
    listWithPinsResolvedOnlyWhenListed();
    renderLanding();

    expect(screen.getByTestId("new-chat-landing-agent-select")).not.toHaveTextContent(
      DEFAULT_LANDING_AGENTS[0]!.display_name,
    );
  });

  it("waits on the agent remembered when a project visit becomes a plain new chat", () => {
    localStorage.setItem(LAST_AGENT_KEY, DEFAULT_LANDING_AGENTS[1]!.id);
    useProjectsMock.mockReturnValue({
      ...SUCCESS_QUERY_STATE,
      data: [{ id: "proj_alpha", name: "Alpha" }],
    });
    useProjectConfigMock.mockImplementation((id: string | null) =>
      id === null
        ? DISABLED_QUERY_RESULT
        : ({
            ...SUCCESS_QUERY_STATE,
            data: { host_id: "host_1" },
          } as unknown as ReturnType<typeof useProjectConfigMock>),
    );
    listWithPinsResolvedOnlyWhenListed();
    renderLanding({}, "/?project=Alpha");

    // Another tab remembers an agent only a session lists, then this composer
    // moves to a plain new chat without remounting.
    localStorage.setItem(LAST_AGENT_KEY, "a_only_in_a_session");
    fireEvent.click(screen.getByText("Open a plain new chat"));

    expect(
      useAvailableAgentsMock.mock.calls.flatMap(([options]) => options?.pinnedAgentIds ?? []),
    ).toContain("a_only_in_a_session");
    expect(screen.getByTestId("new-chat-landing-agent-select")).not.toHaveTextContent(
      DEFAULT_LANDING_AGENTS[0]!.display_name,
    );
  });

  it("does not wait on the agent of a draft another project discarded", () => {
    localStorage.setItem(LAST_AGENT_KEY, DEFAULT_LANDING_AGENTS[0]!.id);
    landingDrafts.set(null, {
      draft: {
        project: "Beta",
        message: "kept text",
        pickedAgentId: "a_gone",
        mcpRegistryServices: [],
      },
      revision: 0,
    } as unknown as ReturnType<typeof landingDrafts.get> & object);
    useProjectsMock.mockReturnValue({
      ...SUCCESS_QUERY_STATE,
      data: [{ id: "proj_alpha", name: "Alpha" }],
    });
    useProjectConfigMock.mockImplementation((id: string | null) =>
      id === null
        ? DISABLED_QUERY_RESULT
        : ({
            ...SUCCESS_QUERY_STATE,
            data: { host_id: "host_1" },
          } as unknown as ReturnType<typeof useProjectConfigMock>),
    );
    mockModelQueries(() => ({
      ...SUCCESS_QUERY_STATE,
      data: [{ id: "opus", displayName: "Opus", isDefault: true }],
    }));
    listWithPinsResolvedOnlyWhenListed();
    try {
      renderLanding({}, "/?project=Alpha");

      expect(screen.queryByTestId("new-chat-landing-picker-loading")).toBeNull();
    } finally {
      landingDrafts.delete(null);
    }
  });

  it("keeps waiting on the agent it mounted with when another tab changes the preference", () => {
    localStorage.setItem(LAST_AGENT_KEY, "a_only_in_a_session");
    listWithPinsResolvedOnlyWhenListed();
    renderLanding();

    localStorage.setItem(LAST_AGENT_KEY, DEFAULT_LANDING_AGENTS[1]!.id);
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), { target: { value: "hi" } });

    const pinnedIds = useAvailableAgentsMock.mock.calls.flatMap(
      ([options]) => options?.pinnedAgentIds ?? [],
    );
    expect(pinnedIds).toContain("a_only_in_a_session");
    expect(pinnedIds).not.toContain(DEFAULT_LANDING_AGENTS[1]!.id);
    expect(screen.getByTestId("new-chat-landing-agent-select")).not.toHaveTextContent(
      DEFAULT_LANDING_AGENTS[0]!.display_name,
    );
  });
});

describe("NewChatLandingScreen cached picker preview", () => {
  const pendingModels = { ...PENDING_QUERY_STATE, data: undefined };

  beforeEach(() => {
    setupLandingMocks();
    useHostWorktreesMock.mockReturnValue({
      ...SUCCESS_QUERY_STATE,
      data: [],
    } as unknown as ReturnType<typeof useHostWorktrees>);
    getCurrentUserIdMock.mockReturnValue("picker-user@example.test");
    setOmnigentHostConfig({ serverIdentity: "picker-test-server" });
    localStorage.setItem(LAST_AGENT_KEY, "a1");
    localStorage.setItem("omnigent:last-host-choice", "host_1");
    localStorage.setItem(
      HARNESS_OPTIONS_KEY,
      JSON.stringify({ "claude-native": { model: "sonnet", effort: "high" } }),
    );
  });
  afterEach(() => {
    cleanup();
    localStorage.clear();
    getCurrentUserIdMock.mockReturnValue(null);
    setOmnigentHostConfig({});
  });

  function seedResolvedPicker() {
    const { unmount } = renderLanding();
    const picker = screen.getByTestId("new-chat-landing-agent-select");
    const snapshot = {
      key: getNewChatPickerCacheKey(""),
      label: picker.getAttribute("aria-label"),
      model: within(picker).getByTestId("new-chat-landing-agent-model-value").textContent,
      effort: within(picker).getByTestId("new-chat-landing-agent-effort-value").textContent,
      icon: within(picker).getByTestId("new-chat-landing-agent-icon").innerHTML,
    };
    expect(snapshot.key).not.toBeNull();
    expect(readNewChatPickerCache(snapshot.key)).toEqual({
      agent: { name: "claude-native-ui", harness: "claude-native" },
      label: snapshot.label,
      model: snapshot.model,
      effort: snapshot.effort,
      smartRouting: false,
    });
    unmount();
    resetLandingDraft();
    return snapshot;
  }

  function expectCachedPicker(snapshot: ReturnType<typeof seedResolvedPicker>) {
    expect(screen.queryByTestId("new-chat-landing-picker-loading")).toBeNull();
    const picker = screen.getByTestId("new-chat-landing-agent-select");
    expect(picker).toBeEnabled();
    expect(picker).toHaveAttribute("aria-busy", "true");
    expect(picker).toHaveAttribute("aria-label", snapshot.label);
    expect(within(picker).getByTestId("new-chat-landing-agent-model-value").textContent).toBe(
      snapshot.model,
    );
    expect(within(picker).getByTestId("new-chat-landing-agent-effort-value").textContent).toBe(
      snapshot.effort,
    );
    expect(within(picker).getByTestId("new-chat-landing-agent-icon").innerHTML).toBe(snapshot.icon);
    expect(screen.getByTestId("new-chat-landing-input")).toBeEnabled();
    return picker;
  }

  it("preserves a previously loaded catalog while another harness is selected", () => {
    const snapshot = seedResolvedPicker();
    const cachedModels = readNewChatPickerOptionsCache(snapshot.key)?.models.claude;
    expect(cachedModels?.length).toBeGreaterThan(0);
    renderLanding();
    selectAgent("a2");

    expect(
      useHostModelOptionsMock.mock.calls.filter(([, h]) => h === "claude-native").at(-1),
    ).toEqual(["host_1", "claude-native", false, { poll: false }]);
    expect(readNewChatPickerOptionsCache(snapshot.key)?.models.claude).toEqual(cachedModels);
  });

  it("keeps the cached catalog and remembered model while the host is still checking", async () => {
    const snapshot = seedResolvedPicker();
    const cachedModels = readNewChatPickerOptionsCache(snapshot.key)?.models.claude;
    expect(cachedModels?.length).toBeGreaterThan(0);
    mockModelQueries((harness) =>
      harness === "claude-native"
        ? {
            ...SUCCESS_QUERY_STATE,
            status: "error" as const,
            isError: true,
            isSuccess: false,
            data: undefined,
            error: new HostModelCatalogUnavailable(
              "Loading models…",
              "pending",
              "probe_pending",
              5_000,
            ),
          }
        : CLAUDE_MODEL_OPTIONS_RESULT,
    );
    renderLanding();

    expect(
      within(screen.getByTestId("new-chat-landing-agent-select")).getByTestId(
        "new-chat-landing-agent-model-value",
      ),
    ).toHaveTextContent(snapshot.model ?? "");
    expect(readNewChatPickerOptionsCache(snapshot.key)?.models.claude).toEqual(cachedModels);
    // A launch during the check keeps the remembered model.
    const { body } = await submitAndReadBody();
    expect(body.model_override).toBe("sonnet");
  });

  it("does not offer cached models after an unresponsive CLI's catalog request fails", () => {
    mockAgents([
      ...DEFAULT_LANDING_AGENTS,
      testAgent("a_pi", "pi-native-ui", { display_name: "Pi", harness: "pi-native" }),
    ]);
    mockHosts([
      {
        ...host("online"),
        configured_harnesses: { "claude-native": true, "pi-native": "cli-unresponsive" },
      } as Host,
    ]);
    localStorage.setItem(LAST_AGENT_KEY, "a_pi");
    mockModelQueries((harness) =>
      harness === "pi-native" ? PI_MODEL_OPTIONS_RESULT : CLAUDE_MODEL_OPTIONS_RESULT,
    );
    const { unmount } = renderLanding();
    const modelValue = () =>
      within(screen.getByTestId("new-chat-landing-agent-select")).getByTestId(
        "new-chat-landing-agent-model-value",
      );
    expect(modelValue()).toHaveTextContent("pi-catalog-model");
    unmount();
    resetLandingDraft();
    expect(readNewChatPickerOptionsCache(getNewChatPickerCacheKey(""))?.models.pi).toEqual(
      PI_MODEL_OPTIONS_RESULT.data,
    );

    mockModelQueries((harness) =>
      harness === "pi-native"
        ? {
            ...SUCCESS_QUERY_STATE,
            status: "error",
            isError: true,
            isSuccess: false,
            data: undefined,
            error: new Error("Pi catalog request timed out"),
          }
        : CLAUDE_MODEL_OPTIONS_RESULT,
    );
    renderLanding();
    expect(modelValue()).toHaveTextContent("Models unavailable");
    expect(modelValue()).not.toHaveTextContent("pi-catalog-model");
  });

  it("keeps the named preview when a populated catalog becomes offline", () => {
    const snapshot = seedResolvedPicker();
    mockHosts([host("offline")]);
    mockModelQueries(() => CLAUDE_MODEL_OPTIONS_RESULT);
    useHostModelOptionsMock.mockClear();
    renderLanding();

    expect(
      useHostModelOptionsMock.mock.calls
        .filter(([, harness]) => harness === "claude-native")
        .at(-1),
    ).toEqual(["host_1", "claude-native", false, { poll: true }]);
    const picker = screen.getByTestId("new-chat-landing-agent-select");
    expect(picker).toHaveTextContent("Sonnet 4.6");
    expect(picker).toHaveTextContent("High");
    expect(readNewChatPickerCache(snapshot.key)).toMatchObject({
      model: "Sonnet 4.6",
      effort: "High",
    });
  });

  describe.each(["pending", "offline", "unconfigured"])(
    "restored draft with a %s host",
    (state) => {
      it.each(["claude-native", "codex-native", "pi-native"])(
        "keeps cached %s choices interactive until the host catalog loads",
        (harness) => {
          mockAgents([{ ...DEFAULT_LANDING_AGENTS[0], name: harness, harness }]);
          localStorage.setItem(
            HARNESS_OPTIONS_KEY,
            JSON.stringify({ [harness]: { model: "cached-model" } }),
          );
          const cachedModels = {
            ...SUCCESS_QUERY_STATE,
            data: [{ id: "cached-model", displayName: "Cached model" }],
          };
          mockModelQueries(() => cachedModels);
          const first = renderLanding();
          expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveTextContent(
            "Cached model",
          );
          first.unmount();

          mockHosts(
            state === "pending"
              ? undefined
              : [
                  {
                    ...host(state === "offline" ? "offline" : "online"),
                    configured_harnesses:
                      state === "unconfigured" ? { [harness]: false } : undefined,
                  },
                ],
          );
          mockModelQueries(() => pendingModels);
          useHostModelOptionsMock.mockClear();
          renderLanding();
          expect(
            useHostModelOptionsMock.mock.calls.every(
              ([id, , enabled]) => id === "host_1" && !enabled,
            ),
          ).toBe(true);
          const picker = screen.getByTestId("new-chat-landing-agent-select");
          expect(picker).toBeEnabled();
          if (state === "unconfigured") {
            expect(picker).not.toHaveTextContent("Cached model");
            expect(screen.getByTestId("new-chat-landing-agent-warning")).toBeVisible();
          } else {
            expect(picker).toHaveTextContent("Cached model");
            openAgentModels("a1");
            expect(screen.getByTestId("new-chat-landing-agent-model-cached-model")).toBeVisible();
            closeMenu();
          }

          mockHosts([host("online")]);
          const liveModels = {
            ...SUCCESS_QUERY_STATE,
            data: [{ id: "live-model", displayName: "Live model" }],
          };
          mockModelQueries(() => liveModels);
          fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
            target: { value: "Host ready" },
          });
          expect(useHostModelOptionsMock).toHaveBeenCalledWith("host_1", harness, true, {
            poll: true,
          });
          openAgentModels("a1");
          expect(screen.queryByTestId("new-chat-landing-agent-model-cached-model")).toBeNull();
          expect(screen.getByTestId("new-chat-landing-agent-model-live-model")).toBeVisible();
        },
      );
    },
  );

  describe.each(["absent", "empty"])("restoring an %s catalog", (catalogState) => {
    it.each(["claude-native", "codex-native", "pi-native"])(
      "preserves %s's model summary through a reload",
      (harness) => {
        mockAgents([{ ...DEFAULT_LANDING_AGENTS[0], name: harness, harness }]);
        localStorage.setItem(
          HARNESS_OPTIONS_KEY,
          JSON.stringify({ [harness]: { model: "saved-model" } }),
        );
        mockHosts([
          {
            ...host("online"),
            configured_harnesses: { [harness]: catalogState === "empty" },
          },
        ]);
        mockModelQueries(() => ({ ...SUCCESS_QUERY_STATE, data: [] }));
        const first = renderLanding();
        const expectedSummary = catalogState === "absent" ? "saved-model" : "Default";
        fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
        expect(screen.getByTestId("new-chat-landing-agent-summary-a1")).toHaveTextContent(
          expectedSummary,
        );
        expect(readNewChatPickerOptionsCache(getNewChatPickerCacheKey(""))).not.toBeNull();
        first.unmount();
        resetLandingDraft();

        mockHosts([{ ...host("online"), configured_harnesses: { [harness]: false } }]);
        useHostModelOptionsMock.mockClear();
        renderLanding();
        expect(useHostModelOptionsMock.mock.calls.filter(([, h]) => h === harness).at(-1)).toEqual([
          "host_1",
          harness,
          false,
          { poll: true },
        ]);
        fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
        expect(screen.getByTestId("new-chat-landing-agent-summary-a1")).toHaveTextContent(
          expectedSummary,
        );
      },
    );
  });

  it("preserves the advertised display name verbatim in the live picker and refresh cache", () => {
    mockClaudeModels([
      { id: "sonnet", model: "provider/model-id", displayName: "provider/model-id" },
    ]);
    const snapshot = seedResolvedPicker();
    expect(snapshot.model).toBe("provider/model-id");
    mockAgents(undefined);
    mockHosts(undefined);
    mockModelQueries(() => pendingModels);
    renderLanding();
    expect(expectCachedPicker(snapshot)).toHaveTextContent("provider/model-id");
  });

  it("opens cached choices immediately but waits for live settings before submission", () => {
    const snapshot = seedResolvedPicker();
    mockAgents(undefined);
    mockHosts(undefined);
    mockModelQueries(() => pendingModels);
    renderLanding();

    const picker = expectCachedPicker(snapshot);
    fireEvent.pointerDown(picker, { button: 0 });
    expect(screen.getByRole("menu")).toBeVisible();
    closeMenu();
    const input = screen.getByTestId("new-chat-landing-input");
    fireEvent.change(input, { target: { value: "Draft while the cached picker is visible" } });
    expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled();

    mockAgents(DEFAULT_LANDING_AGENTS);
    mockHosts([host("online")]);
    fireEvent.change(input, { target: { value: "Draft while the live models are still pending" } });
    expectCachedPicker(snapshot);
    expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled();
    fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));
    expect(authenticatedFetchMock).not.toHaveBeenCalled();

    mockClaudeModels([
      {
        id: "sonnet",
        model: "claude-sonnet-4-7[1m]",
        displayName: "Sonnet 4.7 (1M context)",
      },
    ]);
    fireEvent.change(input, { target: { value: "Keep this draft after live settings resolve" } });
    const livePicker = screen.getByTestId("new-chat-landing-agent-select");
    expect(livePicker).toBeEnabled();
    expect(livePicker).not.toHaveAttribute("aria-busy", "true");
    expect(livePicker).toHaveTextContent("Sonnet 4.7");
    expect(livePicker).toHaveTextContent("High");
    expect(livePicker).not.toHaveTextContent("Sonnet 4.6");
    expect(screen.queryByTestId("new-chat-landing-picker-loading")).toBeNull();
    expect(input).toHaveValue("Keep this draft after live settings resolve");
    expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled();
    expect(readNewChatPickerCache(snapshot.key)?.model).toContain("Sonnet 4.7");
  });

  it.each([false, true])(
    "keeps startup model, effort, and permission edits (storage unavailable: %s)",
    async (storageUnavailable) => {
      seedResolvedPicker();
      mockAgents(undefined);
      mockHosts(undefined);
      mockModelQueries(() => pendingModels);
      renderLanding();
      const setItem = vi.spyOn(Storage.prototype, "setItem");
      if (storageUnavailable) {
        setItem.mockImplementation(() => {
          throw new DOMException("Quota exceeded", "QuotaExceededError");
        });
      }

      openAgentModels("a1");
      fireEvent.click(screen.getByTestId("new-chat-landing-agent-model-opus"));
      fireEvent.click(screen.getByTestId("new-chat-landing-agent-effort-max"));
      closeMenu();
      pickPermissionOption("plan");
      const picker = screen.getByTestId("new-chat-landing-agent-select");
      const permission = screen.getByTestId("new-chat-landing-permission-chip");
      expect(picker).toHaveTextContent("Opus 4.8");
      expect(picker).toHaveTextContent("Max");
      expect(permission).toHaveTextContent("Plan");
      expect(permission).toBeEnabled();
      const input = screen.getByTestId("new-chat-landing-input");
      fireEvent.change(input, { target: { value: "Keep my startup choices" } });
      expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled();
      fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));
      expect(authenticatedFetchMock).not.toHaveBeenCalled();

      mockAgents(DEFAULT_LANDING_AGENTS);
      mockHosts([host("online")]);
      fireEvent.change(input, { target: { value: "Still waiting for the live models" } });
      expect(picker).toHaveTextContent("Opus 4.8");
      expect(permission).toHaveTextContent("Plan");
      expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled();

      mockClaudeModels([
        { id: "sonnet", displayName: "Sonnet 4.6" },
        { id: "opus", displayName: "Opus from the live catalog" },
      ]);
      fireEvent.change(input, { target: { value: "The catalogs are now ready" } });
      expect(picker).toHaveTextContent("Opus from the live catalog");
      expect(picker).toHaveTextContent("Max");
      expect(permission).toHaveTextContent("Plan");
      expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled();
      if (!storageUnavailable) {
        expect(readHarnessOptions("claude-native")).toMatchObject({
          model: "opus",
          effort: "max",
          mode: "plan",
        });
      }
      setItem.mockRestore();
      authenticatedFetchMock.mockResolvedValue(new Response(JSON.stringify({ id: "created_1" })));
      fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
      const { body } = await readCreateBody();
      expect(body).toMatchObject({
        model_override: "opus",
        reasoning_effort: "max",
        terminal_launch_args: ["--permission-mode", "plan"],
      });
    },
  );

  it.each(["sonnet", "default"])(
    "requires another choice after a cached model disappears, and recovers by selecting %s",
    (replacement) => {
      seedResolvedPicker();
      mockAgents(undefined);
      mockHosts(undefined);
      mockModelQueries(() => pendingModels);
      renderLanding();
      openAgentModels("a1");
      fireEvent.click(screen.getByTestId("new-chat-landing-agent-model-opus"));
      closeMenu();

      mockAgents(DEFAULT_LANDING_AGENTS);
      mockHosts([host("online")]);
      mockClaudeModels([{ id: "sonnet", displayName: "Sonnet from the live catalog" }]);
      fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
        target: { value: "Do not send with a different model" },
      });
      expect(screen.getByRole("alert")).toHaveTextContent(
        "The selected model is no longer available",
      );
      expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled();
      fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));
      expect(authenticatedFetchMock).not.toHaveBeenCalled();

      openAgentModels("a1");
      expect(screen.queryByTestId("new-chat-landing-agent-model-opus")).toBeNull();
      fireEvent.click(screen.getByTestId(`new-chat-landing-agent-model-${replacement}`));
      closeMenu();
      expect(screen.queryByRole("alert")).toBeNull();
      expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled();
    },
  );

  it.each([false, true])(
    "keeps cached Codex model, effort, and fresh bypass through validation (agent switched: %s)",
    async (switchAgent) => {
      // Previously visited harnesses retain their React Query data while disabled.
      useHostModelOptionsMock.mockImplementation(
        (_hostId, harness) =>
          (harness === "codex-native"
            ? CODEX_MODEL_OPTIONS_RESULT
            : CLAUDE_MODEL_OPTIONS_RESULT) as ReturnType<typeof useHostModelOptions>,
      );
      localStorage.setItem(LAST_AGENT_KEY, switchAgent ? "a1" : "a2");
      localStorage.setItem(
        HARNESS_OPTIONS_KEY,
        JSON.stringify({
          "claude-native": { model: "sonnet", effort: "high" },
          "codex-native": { model: "", effort: "high", mode: "default" },
        }),
      );
      const { unmount } = renderLanding();
      unmount();
      resetLandingDraft();
      mockAgents(undefined);
      mockHosts(undefined);
      mockModelQueries(() => pendingModels);
      renderLanding();

      if (switchAgent) selectAgent("a2");
      openAgentModels("a2");
      fireEvent.click(screen.getByTestId("new-chat-landing-agent-model-databricks-gpt-5-6"));
      fireEvent.click(screen.getByTestId("new-chat-landing-agent-effort-xhigh"));
      closeMenu();
      pickPermissionOption("bypass");
      const picker = screen.getByTestId("new-chat-landing-agent-select");
      expect(picker).toHaveTextContent("GPT-5.6");
      expect(picker).toHaveTextContent("xHigh");

      mockAgents(DEFAULT_LANDING_AGENTS);
      mockHosts([host("online")]);
      mockModelQueries((harness) =>
        harness === "codex-native" ? CODEX_MODEL_OPTIONS_RESULT : CLAUDE_MODEL_OPTIONS_RESULT,
      );
      fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
        target: { value: "Keep the Codex settings" },
      });
      expect(picker).toHaveTextContent("GPT-5.6");
      expect(picker).toHaveTextContent("xHigh");
      expect(screen.getByTestId("new-chat-landing-permission-chip")).toHaveTextContent(
        "Bypass approvals & sandbox",
      );
      authenticatedFetchMock.mockResolvedValue(new Response(JSON.stringify({ id: "created_1" })));
      fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
      const { body } = await readCreateBody();
      expect(body).toMatchObject({
        model_override: "databricks-gpt-5-6",
        reasoning_effort: "xhigh",
        labels: { "omnigent.codex_native.bypass_sandbox": "1" },
      });
    },
  );

  it.each([false, true])(
    "does not substitute another agent for a cached agent-only choice (leaving Auto: %s)",
    (leavingAuto) => {
      if (leavingAuto)
        localStorage.setItem(LAST_HARNESS_KEY, JSON.stringify({ a1: "auto-native" }));
      const { unmount } = renderLanding({ smart_routing_enabled: leavingAuto });
      unmount();
      resetLandingDraft();
      mockAgents(undefined);
      mockHosts(undefined);
      mockModelQueries(() => pendingModels);
      renderLanding({ smart_routing_enabled: leavingAuto });
      selectAgent(leavingAuto ? "a1" : "a2");

      mockAgents([DEFAULT_LANDING_AGENTS[leavingAuto ? 1 : 0]]);
      mockHosts([host("online")]);
      mockModelQueries((harness) =>
        harness === "codex-native" ? CODEX_MODEL_OPTIONS_RESULT : CLAUDE_MODEL_OPTIONS_RESULT,
      );
      fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
        target: { value: "Do not silently choose a different agent" },
      });
      expect(screen.getByRole("alert")).toHaveTextContent(
        "The selected agent is no longer available",
      );
      expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled();
      fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));
      expect(authenticatedFetchMock).not.toHaveBeenCalled();

      selectAgent(leavingAuto ? "a2" : "a1");
      expect(screen.queryByRole("alert")).toBeNull();
      expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled();
    },
  );

  it("discards cached selection validation when creating a custom agent", async () => {
    const snapshot = seedResolvedPicker();
    mockAgents(undefined);
    mockHosts(undefined);
    mockModelQueries(() => pendingModels);
    renderLanding();
    pickPermissionOption("plan");
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-custom-agents"));
    fireEvent.click(screen.getByTestId("new-chat-landing-create-agent"));
    await waitFor(() => expect(screen.getByTestId("create-agent-dialog")).toBeVisible());
    fireEvent.change(screen.getByTestId("create-agent-name"), { target: { value: "my-agent" } });
    fireEvent.change(screen.getByTestId("create-agent-model"), {
      target: { value: "configured-model" },
    });
    fireEvent.click(screen.getByTestId("create-agent-submit"));
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveTextContent("my-agent"),
    );

    mockAgents(DEFAULT_LANDING_AGENTS);
    mockHosts([host("online")]);
    mockModelQueries((harness) =>
      harness === "codex-native" ? CODEX_MODEL_OPTIONS_RESULT : CLAUDE_MODEL_OPTIONS_RESULT,
    );
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "Use the custom agent instead" },
    });
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled();
    expect(readNewChatPickerOptionsCache(snapshot.key)).toBeNull();
  });

  it("keeps menu caches usable after editing only effort and permissions on a ready composer", () => {
    const { unmount } = renderLanding();
    openAgentModels("a1");
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-effort-low"));
    closeMenu();
    pickPermissionOption("plan");
    expect(readNewChatPickerOptionsCache(getNewChatPickerCacheKey(""))).not.toBeNull();
    unmount();
    resetLandingDraft();
    mockAgents(undefined);
    mockHosts(undefined);
    mockModelQueries(() => pendingModels);
    renderLanding();
    const picker = screen.getByTestId("new-chat-landing-agent-select");
    expect(picker).toBeEnabled();
    expect(picker).toHaveTextContent("Low");
    expect(screen.getByTestId("new-chat-landing-permission-chip")).toBeEnabled();
    expect(screen.getByTestId("new-chat-landing-permission-chip")).toHaveTextContent("Plan");
  });

  it.each([false, true])(
    "late project defaults preserve edited fields without freezing untouched ones (model edited: %s)",
    (editModel) => {
      const projectConfig = {
        ...SUCCESS_QUERY_STATE,
        data: {
          host_id: "host_1",
          workspace: "/Users/corey/repo",
          agent_id: "a1",
          model: "sonnet",
        },
      };
      useProjectsMock.mockReturnValue({
        ...SUCCESS_QUERY_STATE,
        data: [{ id: "proj_alpha", name: "Alpha" }],
      });
      useProjectConfigMock.mockReturnValue(projectConfig);
      const { unmount } = renderLanding({}, "/?project=Alpha");
      unmount();
      resetLandingDraft();
      useProjectConfigMock.mockReturnValue(pendingModels);
      mockAgents(undefined);
      mockHosts(undefined);
      mockModelQueries(() => pendingModels);
      renderLanding({}, "/?project=Alpha");
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveTextContent("Sonnet 4.6");
      if (editModel) {
        openAgentModels("a1");
        fireEvent.click(screen.getByTestId("new-chat-landing-agent-model-opus"));
        closeMenu();
      }
      pickPermissionOption("plan");

      useProjectConfigMock.mockReturnValue({
        ...projectConfig,
        data: { ...projectConfig.data, model: "haiku" },
      });
      mockAgents(DEFAULT_LANDING_AGENTS);
      mockHosts([host("online")]);
      mockModelQueries((harness) =>
        harness === "codex-native" ? CODEX_MODEL_OPTIONS_RESULT : CLAUDE_MODEL_OPTIONS_RESULT,
      );
      fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
        target: { value: "Keep my explicit choices" },
      });
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveTextContent(
        editModel ? "Opus 4.8" : "Haiku 4.5",
      );
      expect(screen.getByTestId("new-chat-landing-permission-chip")).toHaveTextContent("Plan");
      expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled();
    },
  );

  it("waits for the matching boot identity before restoring the cached display through pending queries", async () => {
    const snapshot = seedResolvedPicker();
    getCurrentUserIdMock.mockReturnValue(null);
    let resolveUser!: (user: string | null) => void;
    resolveIdentityMock.mockReturnValue(
      new Promise((resolve) => {
        resolveUser = resolve;
      }),
    );
    mockAgents(undefined);
    mockHosts(undefined);
    mockModelQueries(() => pendingModels);
    const loadingCommits: boolean[] = [];
    renderLanding({}, "/", () => {
      loadingCommits.push(screen.queryByTestId("new-chat-landing-picker-loading") !== null);
    });

    expect(screen.getByRole("status", { name: "Loading session configuration" })).toHaveAttribute(
      "data-testid",
      "new-chat-landing-picker-loading",
    );
    expect(screen.queryByTestId("new-chat-landing-agent-select")).toBeNull();
    expect(screen.queryByText(/Sonnet 4.6/)).toBeNull();
    expect(resolveIdentityMock).toHaveBeenCalledOnce();

    await act(async () => resolveUser("picker-user@example.test"));
    expectCachedPicker(snapshot);
    expect(getCurrentUserIdMock()).toBeNull();
    const input = screen.getByTestId("new-chat-landing-input");
    mockAgents(DEFAULT_LANDING_AGENTS);
    fireEvent.change(input, { target: { value: "Draft while hosts are still pending" } });
    expectCachedPicker(snapshot);
    mockHosts([host("online")]);
    fireEvent.change(input, { target: { value: "Draft while models are still pending" } });
    expectCachedPicker(snapshot);
    expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled();

    mockModelQueries((harness) =>
      harness === "codex-native" ? CODEX_MODEL_OPTIONS_RESULT : CLAUDE_MODEL_OPTIONS_RESULT,
    );
    fireEvent.change(input, { target: { value: "Keep this draft when the live picker is ready" } });
    expect(screen.getByTestId("new-chat-landing-agent-select")).toBeEnabled();
    expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled();
    expect(input).toHaveValue("Keep this draft when the live picker is ready");
    const firstCachedCommit = loadingCommits.indexOf(false);
    expect(firstCachedCommit).toBeGreaterThan(0);
    expect(loadingCommits.slice(firstCachedCommit)).not.toContain(true);
  });

  it.each(["another-picker-user@example.test", null])(
    "never falls back to a prior account's preview when boot identity resolves to %s",
    async (user) => {
      const snapshot = seedResolvedPicker();
      getCurrentUserIdMock.mockReturnValue(null);
      let resolveUser!: (user: string | null) => void;
      resolveIdentityMock.mockReturnValue(
        new Promise((resolve) => {
          resolveUser = resolve;
        }),
      );
      mockAgents(undefined);
      mockHosts(undefined);
      mockModelQueries(() => pendingModels);
      renderLanding();
      expect(screen.queryByTestId("new-chat-landing-agent-select")).toBeNull();

      await act(async () => resolveUser(user));

      expect(screen.getByRole("status", { name: "Loading session configuration" })).toBeVisible();
      expect(screen.queryByTestId("new-chat-landing-agent-select")).toBeNull();
      expect(screen.queryByText(/Sonnet 4.6/)).toBeNull();
      expect(readNewChatPickerCache(snapshot.key)?.model).toBe(snapshot.model);
      expect(resolveIdentityMock).toHaveBeenCalledOnce();
    },
  );

  it.each(["agents", "hosts", "models"] as const)(
    "stops showing the cached display when the live %s request fails",
    (source) => {
      const snapshot = seedResolvedPicker();
      if (source === "agents") mockAgents(undefined);
      else if (source === "hosts") mockHosts(undefined);
      else mockModelQueries(() => pendingModels);
      renderLanding();
      expectCachedPicker(snapshot);

      const failed = {
        ...SUCCESS_QUERY_STATE,
        status: "error",
        isError: true,
        isSuccess: false,
        error: new Error(`${source} failed`),
      } as const;
      if (source === "agents") mockAgents(undefined, failed);
      else if (source === "hosts") mockHosts(undefined, failed);
      else {
        const failedModels = { ...failed, data: undefined };
        mockModelQueries(() => failedModels);
      }
      fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
        target: { value: "The live request has failed" },
      });

      const picker = screen.getByTestId("new-chat-landing-agent-select");
      expect(picker).not.toHaveAttribute("aria-busy", "true");
      expect(picker).not.toHaveTextContent("Sonnet 4.6");
      expect(screen.queryByTestId("new-chat-landing-picker-loading")).toBeNull();
      expect(readNewChatPickerCache(snapshot.key)).toBeNull();
    },
  );

  it.each(["agents", "models"] as const)(
    "removes the cached display when the live %s list resolves empty",
    (source) => {
      const snapshot = seedResolvedPicker();
      if (source === "agents") mockAgents(undefined);
      else mockModelQueries(() => pendingModels);
      renderLanding();
      expectCachedPicker(snapshot);

      if (source === "agents") mockAgents([]);
      else {
        const emptyModels = { ...SUCCESS_QUERY_STATE, data: [] };
        mockModelQueries(() => emptyModels);
      }
      fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
        target: { value: "The live list is empty" },
      });

      const picker = screen.getByTestId("new-chat-landing-agent-select");
      expect(picker).not.toHaveAttribute("aria-busy", "true");
      expect(picker).toHaveTextContent(source === "agents" ? "No agents" : "Models unavailable");
      expect(screen.queryByTestId("new-chat-landing-picker-loading")).toBeNull();
      expect(readNewChatPickerCache(snapshot.key)).toBeNull();
    },
  );

  it("uses the cold spinner instead of another user's saved display", () => {
    seedResolvedPicker();
    getCurrentUserIdMock.mockReturnValue("another-picker-user@example.test");
    mockAgents(undefined);
    mockHosts(undefined);
    mockModelQueries(() => pendingModels);
    renderLanding();

    expect(screen.getByTestId("new-chat-landing-picker-loading")).toHaveAccessibleName(
      "Loading session configuration",
    );
    expect(screen.queryByTestId("new-chat-landing-agent-select")).toBeNull();
    expect(screen.queryByText(/Sonnet 4.6/)).toBeNull();
    expect(screen.getByRole("status", { name: "Loading working directory" })).toBeVisible();
    expect(screen.getByRole("status", { name: "Loading permissions" })).toBeVisible();
    expect(screen.queryByTestId("new-chat-landing-workspace-chip")).toBeNull();
    expect(screen.queryByTestId("new-chat-landing-permission-chip")).toBeNull();
  });

  it("restores directory and permissions while pending, then hands off each control independently", () => {
    localStorage.setItem(
      HARNESS_OPTIONS_KEY,
      JSON.stringify({
        "claude-native": { model: "sonnet", effort: "high", mode: "plan" },
      }),
    );
    const snapshot = seedResolvedPicker();
    expect(readNewChatPermissionCache(snapshot.key)?.row?.value).toBe("Plan");
    expect(readNewChatWorkspaceCache(snapshot.key)?.workspace).toBe("/Users/corey/repo");
    mockAgents(undefined);
    mockHosts(undefined);
    mockModelQueries(() => pendingModels);
    useHostWorktreesMock.mockReturnValue({
      ...PENDING_QUERY_STATE,
      data: undefined,
    } as ReturnType<typeof useHostWorktrees>);
    renderLanding();

    const workspace = screen.getByTestId("new-chat-landing-workspace-chip");
    const permission = screen.getByTestId("new-chat-landing-permission-chip");
    expect(workspace).toHaveAccessibleName("Working directory: /Users/corey/repo");
    expect(permission).toHaveTextContent("Plan");
    for (const control of [workspace, permission]) {
      expect(control).toHaveAttribute("aria-busy", "true");
      expect(control).toHaveClass("disabled:opacity-100");
    }
    expect(workspace).toBeDisabled();
    expect(permission).toBeEnabled();
    openPermissions();
    expect(screen.getByTestId("new-chat-landing-permission-menu")).toBeVisible();
    closeMenu();
    expect(screen.queryByRole("dialog")).toBeNull();
    const input = screen.getByTestId("new-chat-landing-input");
    fireEvent.change(input, { target: { value: "Draft before live configuration" } });
    expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled();

    mockAgents(DEFAULT_LANDING_AGENTS);
    mockHosts([host("online")]);
    fireEvent.change(input, { target: { value: "Wait for directory metadata and model catalog" } });
    expect(workspace).toBeDisabled();
    expect(permission).toHaveTextContent("Plan");
    expect(permission).toBeEnabled();

    useHostWorktreesMock.mockReturnValue({
      ...SUCCESS_QUERY_STATE,
      data: [],
    } as unknown as ReturnType<typeof useHostWorktrees>);
    fireEvent.change(input, { target: { value: "Directory ready; model catalog pending" } });
    expect(workspace).toBeEnabled();
    expect(workspace).not.toHaveAttribute("aria-busy");
    expect(permission).toBeEnabled();
    expect(permission).toHaveTextContent("Plan");

    mockClaudeModels([{ id: "sonnet", displayName: "Sonnet 5" }]);
    fireEvent.change(input, { target: { value: "Live configuration ready" } });
    expect(permission).toBeEnabled();
    expect(permission).not.toHaveAttribute("aria-busy");
    expect(permission).toHaveTextContent("Plan");
    expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled();
    expect(authenticatedFetchMock).not.toHaveBeenCalled();
  });

  it("spins through home-directory discovery without painting temporary directory or permission defaults", () => {
    localStorage.removeItem(RECENT_KEY);
    localStorage.setItem(
      HARNESS_OPTIONS_KEY,
      JSON.stringify({ "claude-native": { mode: "plan" } }),
    );
    mockAgents(undefined);
    mockHosts(undefined);
    useHostFilesystemMock.mockReturnValue({ ...PENDING_QUERY_STATE, data: undefined } as ReturnType<
      typeof useHostFilesystem
    >);
    const directories: string[] = [];
    const permissions: string[] = [];
    renderLanding({}, "/", () => {
      const directory = screen.queryByTestId("new-chat-landing-workspace-chip");
      const permission = screen.queryByTestId("new-chat-landing-permission-chip");
      if (directory) directories.push(directory.getAttribute("aria-label")!);
      if (permission) permissions.push(permission.textContent!);
    });
    expect(screen.getByRole("status", { name: "Loading working directory" })).toBeVisible();
    expect(screen.getByRole("status", { name: "Loading permissions" })).toBeVisible();
    mockAgents(DEFAULT_LANDING_AGENTS);
    mockHosts([host("online")]);
    const input = screen.getByTestId("new-chat-landing-input");
    fireEvent.change(input, { target: { value: "Wait for home" } });
    expect(screen.getByRole("status", { name: "Loading working directory" })).toBeVisible();
    expect(screen.getByTestId("new-chat-landing-permission-chip")).toHaveTextContent("Plan");
    expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled();
    useHostFilesystemMock.mockReturnValue({
      ...SUCCESS_QUERY_STATE,
      data: { entries: [fsEntry("/home/tester/projects")], truncated: false },
    } as ReturnType<typeof useHostFilesystem>);
    fireEvent.change(input, { target: { value: "Home directory resolved" } });
    expect(screen.getByTestId("new-chat-landing-workspace-chip")).toHaveAccessibleName(
      "Working directory: /home/tester",
    );
    expect(screen.queryByRole("status", { name: "Loading working directory" })).toBeNull();
    expect(directories.length).toBeGreaterThan(0);
    expect(directories.every((directory) => directory === "Working directory: /home/tester")).toBe(
      true,
    );
    expect(permissions.length).toBeGreaterThan(0);
    expect(permissions.every((permission) => permission === "Plan")).toBe(true);
  });

  it.each(["empty", "error"] as const)(
    "ends directory loading after an %s home-directory response",
    (result) => {
      localStorage.removeItem(RECENT_KEY);
      useHostFilesystemMock.mockReturnValue({
        ...PENDING_QUERY_STATE,
        data: undefined,
      } as ReturnType<typeof useHostFilesystem>);
      renderLanding();
      expect(screen.getByRole("status", { name: "Loading working directory" })).toBeVisible();
      useHostFilesystemMock.mockReturnValue({
        ...SUCCESS_QUERY_STATE,
        data: result === "empty" ? { entries: [], truncated: false } : undefined,
        isError: result === "error",
        error: result === "error" ? new Error("unavailable") : null,
      } as unknown as ReturnType<typeof useHostFilesystem>);
      fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
        target: { value: "Choose a directory manually" },
      });
      expect(screen.queryByRole("status", { name: "Loading working directory" })).toBeNull();
      expect(screen.getByTestId("new-chat-landing-workspace-chip")).toBeEnabled();
      expect(screen.getByTestId("new-chat-landing-workspace-chip")).toHaveAccessibleName(
        "Working directory: Not selected",
      );
      expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled();
      expect(readNewChatWorkspaceCache(getNewChatPickerCacheKey(""))).toBeNull();
    },
  );

  it("remembers an explicitly picked recent folder on a fresh visit", () => {
    localStorage.setItem(RECENT_KEY, JSON.stringify({ host_1: ["/work/first", "/work/second"] }));
    const { unmount } = renderLanding();
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-workspace-chip"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-workspace-chip"));
    fireEvent.click(screen.getByTestId("recent-workspace-select-1"));
    expect(screen.getByTestId("new-chat-landing-workspace-chip")).toHaveAccessibleName(
      "Working directory: /work/second",
    );
    unmount();
    resetLandingDraft();
    renderLanding();
    expect(screen.getByTestId("new-chat-landing-workspace-chip")).toHaveAccessibleName(
      "Working directory: /work/second",
    );
  });

  it("does not cache placeholder worktree labels after changing the directory", () => {
    localStorage.setItem(RECENT_KEY, JSON.stringify({ host_1: ["/work/first", "/work/second"] }));
    const firstWorktree = { path: "/work/first", branch: "main", is_main: true, detached: false };
    let secondReady = false;
    useHostWorktreesMock.mockImplementation(
      (_host, path) =>
        ({
          ...(path === "/work/second" && !secondReady ? PENDING_QUERY_STATE : SUCCESS_QUERY_STATE),
          isPlaceholderData: path === "/work/second" && !secondReady,
          data: [secondReady ? { ...firstWorktree, path: "/work/second" } : firstWorktree],
        }) as ReturnType<typeof useHostWorktrees>,
    );
    renderLanding();
    const key = getNewChatPickerCacheKey("")!;
    expect(readNewChatWorkspaceCache(key)?.workspace).toBe("/work/first");
    const workspace = screen.getByTestId("new-chat-landing-workspace-chip");
    fireEvent.pointerDown(workspace, { button: 0 });
    fireEvent.click(workspace);
    fireEvent.click(screen.getByTestId("recent-workspace-select-1"));
    expect(workspace).toBeEnabled();
    expect(workspace).toHaveTextContent("second");
    expect(readNewChatWorkspaceCache(key)).toBeNull();
    expect(JSON.parse(localStorage.getItem(`${key}:workspace`)!).preview.workspace).toBe(
      "/work/first",
    );

    secondReady = true;
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "New directory metadata ready" },
    });
    expect(readNewChatWorkspaceCache(key)).toMatchObject({
      workspace: "/work/second",
      repositoryLabel: "second",
      branchLabel: "None",
    });
  });
});

describe("Run on this machine (desktop host enrollment)", () => {
  beforeEach(() => {
    setupLandingMocks();
    // No hosts connected yet → the picker offers the one-click connect.
    mockHosts([]);
    // Pretend we're in the desktop shell with the CLI installed, so
    // `showConnectThisMachine` is true and the affordance renders.
    vi.mocked(isElectronShell).mockReturnValue(true);
    vi.mocked(getHostIdentity).mockResolvedValue({ cliInstalled: true, hostId: "this-machine" });
    vi.mocked(onHostStatusChanged).mockReturnValue(() => {});
    // Call history persists across tests in this file (no global clearMocks), so
    // reset controlHost so per-test call-count assertions start from zero.
    vi.mocked(controlHost).mockClear();
  });
  afterEach(() => {
    cleanup();
    localStorage.clear();
    // Restore the browser default so these overrides don't leak into the other
    // describe blocks (which assume no desktop shell).
    vi.mocked(isElectronShell).mockReturnValue(false);
  });

  async function openHostMenu() {
    const chip = await screen.findByTestId("new-chat-landing-host-chip");
    fireEvent.pointerDown(chip, { button: 0 });
    fireEvent.click(chip);
    return chip;
  }

  // Open the host chip menu and click the inline "Use this machine" action. Selecting the item
  // arms `pendingConnectRef`; the menu closing then runs `connectThisMachine`.
  async function clickRunOnThisMachine() {
    await openHostMenu();
    const item = await screen.findByTestId("new-chat-landing-run-on-this-machine");
    fireEvent.click(item);
  }

  it("shows the disconnected local machine with an inline Use this machine action", async () => {
    const userAgent = vi
      .spyOn(navigator, "userAgent", "get")
      .mockReturnValue("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)");
    // An unrelated stopped host is hidden and must not replace the action with a notice.
    mockHosts([host("offline", 2)]);
    renderLanding();
    await act(async () => {});
    await openHostMenu();

    const item = await screen.findByTestId("new-chat-landing-run-on-this-machine");
    expect(item).toHaveTextContent("This Mac");
    expect(within(item).getByTestId("new-chat-landing-use-this-machine")).toHaveTextContent(
      "Use this machine",
    );
    expect(screen.queryByTestId("new-chat-landing-host-host_2")).toBeNull();
    expect(screen.getByTestId("new-chat-landing-host-menu")).not.toHaveTextContent(
      "No hosts online.",
    );
    userAgent.mockRestore();
  });

  it("hides the standalone local-machine action while another host is online", async () => {
    mockHosts([host("online", 2)]);
    renderLanding();
    await act(async () => {});
    await openHostMenu();

    expect(screen.queryByTestId("new-chat-landing-run-on-this-machine")).toBeNull();
    expect(screen.queryByTestId("new-chat-landing-use-this-machine")).toBeNull();
  });

  it("lists the only online host by its own name when the shell has no host for this Mac", async () => {
    const userAgent = vi
      .spyOn(navigator, "userAgent", "get")
      .mockReturnValue("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)");
    onTestFinished(() => userAgent.mockRestore());
    vi.mocked(getHostIdentity).mockResolvedValue({ cliInstalled: true, hostId: null });
    mockHosts([host("online", 2)]);
    renderLanding();
    await act(async () => {});
    await openHostMenu();

    expect(await screen.findByTestId("new-chat-landing-host-host_2")).toHaveTextContent(
      /^machine-2/,
    );
    expect(screen.getByTestId("new-chat-landing-host-menu")).not.toHaveTextContent("This Mac");
  });

  it("shows Use this machine on a known local host after it disconnects", async () => {
    mockHosts([
      { host_id: "this-machine", name: "jackson-laptop", owner: "me", status: "offline" },
      host("offline", 2),
    ]);
    renderLanding();
    await act(async () => {});
    await openHostMenu();

    const item = await screen.findByTestId("new-chat-landing-run-on-this-machine");
    expect(item).toHaveTextContent("offline");
    expect(item).toHaveTextContent("jackson-laptop");
    expect(screen.getByTestId("new-chat-landing-use-this-machine")).toHaveTextContent(
      "Use this machine",
    );
    // The reconnect action stays outside the collapsed offline group.
    expect(screen.queryByTestId("new-chat-landing-host-host_2")).toBeNull();
    fireEvent.click(screen.getByRole("menuitem", { name: "Offline hosts (1)" }));
    expect(
      within(screen.getByRole("group", { name: "Offline hosts" })).getAllByRole("menuitem"),
    ).toHaveLength(1);
    expect(screen.getAllByTestId("new-chat-landing-run-on-this-machine")).toHaveLength(1);
  });

  it("hides Use this machine while the local host is connected", async () => {
    mockHosts([{ host_id: "this-machine", name: "jackson-laptop", owner: "me", status: "online" }]);
    renderLanding();
    await act(async () => {});
    await openHostMenu();

    expect(screen.getByTestId("new-chat-landing-host-this-machine")).toBeVisible();
    expect(screen.queryByTestId("new-chat-landing-run-on-this-machine")).toBeNull();
    expect(screen.queryByTestId("new-chat-landing-use-this-machine")).toBeNull();
  });

  it("shows animated Connecting text in both the host control and local-machine row", async () => {
    vi.mocked(controlHost).mockReturnValue(new Promise(() => {}));
    renderLanding();
    await clickRunOnThisMachine();

    const chip = screen.getByTestId("new-chat-landing-host-chip");
    await waitFor(() => expect(chip).toHaveAccessibleName("Host: Connecting…"));
    expect(within(chip).getByTestId("new-chat-landing-host-status")).toHaveAttribute(
      "data-status",
      "offline",
    );
    expect(chip.className).toContain("after:animate-pulse");
    expect(chip.className).toContain("after:content-['Connecting…']");

    await openHostMenu();
    const item = await screen.findByTestId("new-chat-landing-run-on-this-machine");
    expect(item).toHaveAttribute("data-disabled");
    expect(screen.getByTestId("new-chat-landing-use-this-machine")).toHaveTextContent(
      "Connecting…",
    );
  });

  it("surfaces an auth failure (with a retry) instead of silently returning to No hosts", async () => {
    vi.mocked(controlHost).mockResolvedValue({
      ok: false,
      authError: true,
      error:
        "Sign-in required — run `omnigent login https://app.example.com` in a terminal, then try again.",
    });
    renderLanding();
    await clickRunOnThisMachine();

    const err = await screen.findByTestId("new-chat-landing-connect-error");
    expect(err.textContent).toContain("Sign-in required");
    expect(screen.getByTestId("new-chat-landing-connect-error-retry")).toBeTruthy();
    expect(vi.mocked(controlHost)).toHaveBeenCalledWith("start");
  });

  it("re-invokes the connect when Try again is clicked", async () => {
    vi.mocked(controlHost).mockResolvedValue({
      ok: false,
      authError: true,
      error: "Sign-in required.",
    });
    renderLanding();
    await clickRunOnThisMachine();
    await screen.findByTestId("new-chat-landing-connect-error");

    // Clear the initial connect's call, then assert the retry re-invokes it.
    vi.mocked(controlHost).mockClear();
    fireEvent.click(screen.getByTestId("new-chat-landing-connect-error-retry"));
    await waitFor(() => expect(vi.mocked(controlHost)).toHaveBeenCalledWith("start"));
  });
});

describe("Run on Arca (flag-gated)", () => {
  beforeEach(() => {
    setupLandingMocks();
    mockHosts([]);
    vi.mocked(isElectronShell).mockReturnValue(true);
    vi.mocked(getHostIdentity).mockResolvedValue({ cliInstalled: false, hostId: null });
    vi.mocked(onHostStatusChanged).mockReturnValue(() => {});
    vi.mocked(getDesktopFeatures).mockResolvedValue({
      databricksInternalFeatures: true,
      arcaPreviewRecovery: true,
    });
    vi.mocked(connectArcaHost).mockClear();
    vi.mocked(fetchHosts).mockClear();
  });
  afterEach(() => {
    cleanup();
    localStorage.clear();
    // Restore the browser defaults so these overrides don't leak into the
    // other describe blocks (which assume no desktop shell / no desktop flags).
    vi.mocked(isElectronShell).mockReturnValue(false);
    vi.mocked(getDesktopFeatures).mockResolvedValue(null);
  });

  async function openHostMenu() {
    const chip = await screen.findByTestId("new-chat-landing-host-chip");
    fireEvent.pointerDown(chip, { button: 0 });
    fireEvent.click(chip);
  }

  it("offers the Arca option only when the desktop shell reports the flag", async () => {
    renderLanding();
    await openHostMenu();
    expect(await screen.findByTestId("new-chat-landing-run-on-arca")).toBeTruthy();
  });

  it("hides the Arca option when the flag is off or unknown (old shell)", async () => {
    vi.mocked(getDesktopFeatures).mockResolvedValue(null);
    renderLanding();
    await openHostMenu();
    // The menu is open (the escape hatch renders), but no Arca entry.
    await screen.findByTestId("new-chat-landing-connect-host");
    expect(screen.queryByTestId("new-chat-landing-run-on-arca")).toBeNull();
  });

  it("lists the remembered online host under My machines and hides Run on Arca", async () => {
    // The row is recognized by the host id remembered at connect time — a
    // host's name (machine hostname) is deliberately not matched against
    // anything from `arca status`.
    localStorage.setItem("omnigent:arca-host-id", "arca-1");
    mockHosts([{ host_id: "arca-1", name: "ip-10-0-0-7", owner: "me", status: "online" }]);
    renderLanding();
    await openHostMenu();

    const row = await screen.findByTestId("new-chat-landing-host-arca-1");
    expect(row.textContent).toContain("Arca instance");
    // As in the browser picker: a My machines row with a status dot, not a
    // Cloud row with the cloud icon.
    expect(
      screen.getByText("My machines").compareDocumentPosition(row) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(screen.queryByText("Cloud")).toBeNull();
    expect(row.querySelector(".bg-success")).not.toBeNull();
    expect(row.querySelector("svg")).toBeNull();
    expect(screen.queryByTestId("new-chat-landing-run-on-arca")).toBeNull();
    fireEvent.click(row);
    await waitFor(() => expect(localStorage.getItem("omnigent:last-host-choice")).toBe("arca-1"));
  });

  it("keeps Run on Arca visible in an older shell without preview recovery", async () => {
    vi.mocked(getDesktopFeatures).mockResolvedValue({ databricksInternalFeatures: true });
    localStorage.setItem("omnigent:arca-host-id", "arca-1");
    mockHosts([{ host_id: "arca-1", name: "remote-box", owner: "me", status: "online" }]);
    renderLanding();
    await openHostMenu();

    expect(await screen.findByTestId("new-chat-landing-run-on-arca")).toHaveTextContent(
      /^Run on Arca$/,
    );
    // The host row itself still lists under My machines.
    const row = await screen.findByTestId("new-chat-landing-host-arca-1");
    expect(
      screen.getByText("My machines").compareDocumentPosition(row) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it("recaptures an already-running host through the same reconnect action", async () => {
    localStorage.setItem("omnigent:arca-host-id", "actual-arca");
    mockHosts([{ host_id: "actual-arca", name: "remote-box", owner: "me", status: "offline" }]);
    vi.mocked(connectArcaHost).mockResolvedValue({
      ok: true,
      alreadyRunning: true,
      identity: { serverUrl: "https://server.databricks.com/omnigent", hostId: "actual-arca" },
    });
    renderLanding();
    await openHostMenu();
    fireEvent.click(await screen.findByText("Run on Arca"));
    await waitFor(() =>
      expect(localStorage.getItem("omnigent:last-host-choice")).toBe("actual-arca"),
    );
    expect(connectArcaHost).toHaveBeenCalledTimes(1);
    expect(fetchHosts).not.toHaveBeenCalled();
  });

  it("keeps reconnect usable after a console failure without changing host selection", async () => {
    localStorage.setItem("omnigent:arca-host-id", "arca-1");
    localStorage.setItem("omnigent:last-host-choice", "arca-1");
    mockHosts([{ host_id: "arca-1", name: "remote-box", owner: "me", status: "offline" }]);
    vi.mocked(connectArcaHost).mockResolvedValue({
      ok: false,
      shownInConsole: true,
      error: "Couldn't reach the Arca instance.",
    });
    renderLanding();
    await openHostMenu();
    fireEvent.click(await screen.findByText("Run on Arca"));
    await waitFor(() => expect(connectArcaHost).toHaveBeenCalledTimes(1));
    await openHostMenu();
    fireEvent.click(await screen.findByText("Run on Arca"));
    await waitFor(() => expect(connectArcaHost).toHaveBeenCalledTimes(2));
    expect(localStorage.getItem("omnigent:last-host-choice")).toBe("arca-1");
  });

  it.each(["missing", "offline"] as const)(
    "shows Run on Arca when the remembered host is %s",
    async (status) => {
      localStorage.setItem("omnigent:arca-host-id", "arca-1");
      mockHosts(
        status === "missing"
          ? []
          : [{ host_id: "arca-1", name: "remote-box", owner: "me", status }],
      );
      renderLanding();
      await openHostMenu();

      expect(await screen.findByTestId("new-chat-landing-run-on-arca")).toHaveTextContent(
        /^Run on Arca$/,
      );
      // A stopped instance is reached through Run on Arca, not a dead Cloud row.
      expect(screen.queryByTestId("new-chat-landing-host-arca-1")).toBeNull();
    },
  );

  it("shows a plain Run on Arca item (no status line) while not connected", async () => {
    renderLanding();
    await openHostMenu();

    const item = await screen.findByTestId("new-chat-landing-run-on-arca");
    expect(item).toHaveTextContent(/^Run on Arca$/);
    expect(screen.queryByTestId("new-chat-landing-arca-subtitle")).toBeNull();
  });

  // Silent-outcome cases: a deliberate dismissal, and a failure the connect
  // console already displayed — neither may echo into the composer strip.
  async function expectNoArcaError(result: Awaited<ReturnType<typeof connectArcaHost>>) {
    vi.mocked(connectArcaHost).mockResolvedValue(result);
    renderLanding();
    await openHostMenu();
    fireEvent.click(await screen.findByTestId("new-chat-landing-run-on-arca"));
    await waitFor(() => expect(vi.mocked(connectArcaHost)).toHaveBeenCalled());
    expect(screen.queryByTestId("new-chat-landing-arca-error")).toBeNull();
  }

  it("stays silent when the user dismissed the console", async () => {
    await expectNoArcaError({
      ok: false,
      canceled: true,
      error: "Connecting Arca wasn't approved.",
    });
  });

  it("stays silent for a failure the console already displayed", async () => {
    await expectNoArcaError({
      ok: false,
      shownInConsole: true,
      error: "Couldn't reach the Arca instance.",
    });
  });

  it("surfaces a gate failure (no console shown) with a retry", async () => {
    vi.mocked(connectArcaHost).mockResolvedValue({
      ok: false,
      error: "Couldn't reach the Arca instance.",
    });
    renderLanding();
    await openHostMenu();
    fireEvent.click(await screen.findByTestId("new-chat-landing-run-on-arca"));

    const err = await screen.findByTestId("new-chat-landing-arca-error");
    expect(err).toHaveClass("new-session-home-connection-notice", "w-full");
    expect(err.parentElement).toHaveClass("new-session-home-followup");
    expect(err.previousElementSibling).toBe(screen.getByTestId("new-chat-landing-notices"));
    expect(err.textContent).toContain("Couldn't reach the Arca instance.");
    expect(vi.mocked(connectArcaHost)).toHaveBeenCalledTimes(1);

    // Retry re-invokes the connect.
    vi.mocked(connectArcaHost).mockClear();
    fireEvent.click(screen.getByTestId("new-chat-landing-arca-error-retry"));
    await waitFor(() => expect(vi.mocked(connectArcaHost)).toHaveBeenCalledTimes(1));
  });

  it("skips the new-host wait when the daemon was already connected", async () => {
    vi.mocked(connectArcaHost).mockResolvedValue({ ok: true, alreadyRunning: true });
    renderLanding();
    await openHostMenu();
    fireEvent.click(await screen.findByTestId("new-chat-landing-run-on-arca"));

    // No 30s poll, no error — an explanatory toast instead.
    await waitFor(() =>
      expect(showToastMock).toHaveBeenCalledWith(
        "Arca is already connected to this server — pick its host from the list.",
      ),
    );
    expect(vi.mocked(fetchHosts)).not.toHaveBeenCalled();
    expect(screen.queryByTestId("new-chat-landing-arca-error")).toBeNull();
  });

  it("selects the exact captured Arca host rather than racing newly online hosts", async () => {
    vi.mocked(connectArcaHost).mockResolvedValue({
      ok: true,
      alreadyRunning: true,
      identity: { serverUrl: "https://server.databricks.com/omnigent", hostId: "actual-arca" },
    });
    vi.mocked(fetchHosts).mockResolvedValue([
      { host_id: "unrelated", name: "new-host", owner: "me", status: "online" },
    ]);
    renderLanding();
    await openHostMenu();
    fireEvent.click(await screen.findByTestId("new-chat-landing-run-on-arca"));
    await waitFor(() =>
      expect(localStorage.getItem("omnigent:last-host-choice")).toBe("actual-arca"),
    );
    expect(localStorage.getItem("omnigent:arca-host-id")).toBe("actual-arca");
  });

  it("selects the host that newly came online after a successful connect", async () => {
    vi.mocked(connectArcaHost).mockResolvedValue({ ok: true });
    // First post-connect poll already sees the freshly-registered Arca host.
    vi.mocked(fetchHosts).mockResolvedValue([
      { host_id: "arca-1", name: "arca-box", owner: "me", status: "online" },
    ]);
    renderLanding();
    await openHostMenu();
    fireEvent.click(await screen.findByTestId("new-chat-landing-run-on-arca"));

    // selectHost persists the pick — the observable effect of auto-selection.
    await waitFor(() => expect(localStorage.getItem("omnigent:last-host-choice")).toBe("arca-1"));
    expect(vi.mocked(connectArcaHost)).toHaveBeenCalledTimes(1);
  });
});

describe("NewChatLandingScreen", () => {
  beforeEach(setupLandingMocks);
  afterEach(() => {
    cleanup();
    localStorage.clear();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("keeps the composer and typed draft without reloading when the Factory chunk rejects", async () => {
    await import("./newSessionHome/FactoryHomeIdeas");
    const reload = vi.fn();
    vi.stubGlobal("location", { ...window.location, reload });
    const view = renderLanding();
    const input = screen.getByTestId("new-chat-landing-input");
    fireEvent.change(input, { target: { value: "Keep my draft while ideas load" } });
    factoryChunk.broken = true;
    factoryChunk.attempts = 0;
    vi.useFakeTimers();
    try {
      view.rerenderWith(FACTORY_IDEAS_INFO);
      await act(() => vi.advanceTimersByTimeAsync(20));
      expect(factoryChunk.attempts).toBeGreaterThan(0);
      expect(screen.getByTestId("new-chat-landing-input")).toBe(input);
      expect(input).toHaveValue("Keep my draft while ideas load");
      expect(screen.getByTestId("new-chat-landing-submit")).toBeInTheDocument();
      expect(reload).not.toHaveBeenCalled();
      factoryChunk.broken = false;
      await act(() => vi.advanceTimersByTimeAsync(CHUNK_RETRY_MS));
      expect(screen.getByRole("tablist", { name: "Project idea categories" })).toBeInTheDocument();
      expect(input).toHaveValue("Keep my draft while ideas load");
      expect(reload).not.toHaveBeenCalled();
    } finally {
      factoryChunk.broken = false;
      vi.useRealTimers();
    }
  });

  it("renders the inline composer with the prompt headline", () => {
    renderLanding();
    // The home page offers an inline chat box rather than the old
    // "click New session in the sidebar" placeholder. If it regressed to
    // the placeholder, the composer input would be absent and this fails.
    expect(screen.getByTestId("new-chat-landing-input")).toBeTruthy();
  });

  it("does not replace a missing remembered host with the first cached host", async () => {
    localStorage.setItem("omnigent:last-host-choice", "host_2");
    // The shared query cache can render an older host list first while a
    // background refresh is already fetching the continuously-live VM.
    mockHosts([host("online", 1)], { isFetching: true });
    renderLanding();

    const chip = screen.getByTestId("new-chat-landing-host-chip");
    await waitFor(() =>
      expect(chip).toHaveAccessibleName(expect.stringContaining("No host selected")),
    );

    // Model the fresh /v1/hosts response. Because the stale Mac never filled
    // selectedHostId, the remembered VM can still win when it appears.
    mockHosts([host("online", 1), host("online", 2)], { isFetching: false });
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "rerender" },
    });

    await waitFor(() => expect(chip).toHaveAccessibleName(expect.stringContaining("machine-2")));
  });

  it("does not silently replace an unavailable remembered host", async () => {
    localStorage.setItem("omnigent:last-host-choice", "host_2");
    mockHosts([host("online", 1)], { isFetching: false });
    renderLanding();

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-host-chip")).toHaveAccessibleName(
        expect.stringContaining("No host selected"),
      ),
    );
  });

  it("does not replace an unavailable remembered host with the managed sandbox", async () => {
    localStorage.setItem("omnigent:last-host-choice", "host_2");
    mockHosts([host("online", 1)], { isFetching: false });
    renderLanding({ managed_sandboxes_enabled: true });

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-host-chip")).toHaveAccessibleName(
        expect.stringContaining("No host selected"),
      ),
    );
  });

  it.each([false, true])(
    "restores an offline remembered host and requires an explicit switch (managed=%s)",
    async (managedSandboxesEnabled) => {
      localStorage.setItem("omnigent:last-host-choice", "host_2");
      localStorage.setItem(
        RECENT_KEY,
        JSON.stringify({ host_1: ["/Users/corey/repo"], host_2: ["/work/repo"] }),
      );
      mockHosts([host("online", 1), host("offline", 2), host("offline", 3)]);
      renderLanding({ managed_sandboxes_enabled: managedSandboxesEnabled });

      const chip = screen.getByTestId("new-chat-landing-host-chip");
      await waitFor(() => expect(chip).toHaveAccessibleName("Host: machine-2, Offline"));
      const input = screen.getByTestId("new-chat-landing-input");
      fireEvent.change(input, { target: { value: "Work on this repository" } });
      expect(screen.getByTestId("new-chat-landing-workspace-chip")).toHaveAccessibleName(
        "Working directory: /work/repo",
      );
      expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled();
      fireEvent.keyDown(input, { key: "Enter", code: "Enter" });
      fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));
      expect(authenticatedFetchMock).not.toHaveBeenCalled();
      expect(localStorage.getItem("omnigent:last-host-choice")).toBe("host_2");

      fireEvent.pointerDown(chip, { button: 0 });
      expect(screen.getByTestId("new-chat-landing-host-host_2")).toHaveAttribute(
        "data-active",
        "true",
      );
      // The remembered host stays visible without also appearing in the offline group.
      expect(screen.queryByTestId("new-chat-landing-host-host_3")).toBeNull();
      fireEvent.click(screen.getByRole("menuitem", { name: "Offline hosts (1)" }));
      expect(
        within(screen.getByRole("group", { name: "Offline hosts" })).getAllByRole("menuitem"),
      ).toHaveLength(1);
      expect(screen.getAllByTestId("new-chat-landing-host-host_2")).toHaveLength(1);
      expect(screen.getByTestId("new-chat-landing-host-host_1")).not.toHaveAttribute(
        "aria-disabled",
      );
      fireEvent.click(screen.getByTestId("new-chat-landing-host-host_1"));
      await waitFor(() => expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled());
      expect(localStorage.getItem("omnigent:last-host-choice")).toBe("host_1");
    },
  );

  it("keeps offline hosts collapsed and reveals them five at a time", async () => {
    mockHosts([
      host("online", 1),
      // API recency order deliberately differs from name/id order.
      ...[4, 2, 8, 3, 6, 7, 5, 10, 9, 12, 13, 11].map((i) => host("offline", i)),
    ]);
    renderLanding();

    const chip = screen.getByTestId("new-chat-landing-host-chip");
    await waitFor(() => expect(chip).toHaveAccessibleName(/, Online$/));
    fireEvent.pointerDown(chip, { button: 0 });
    const toggle = screen.getByRole("menuitem", { name: "Offline hosts (12)" });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByTestId("new-chat-landing-host-host_2")).toBeNull();

    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    const offline = screen.getByRole("group", { name: "Offline hosts" });
    expect(within(offline).getAllByRole("menuitem")).toHaveLength(5);
    expect(
      within(offline)
        .getAllByRole("menuitem")
        .map((row) => row.getAttribute("data-testid")),
    ).toEqual([4, 2, 8, 3, 6].map((i) => `new-chat-landing-host-host_${i}`));
    expect(screen.getByTestId("new-chat-landing-host-host_2")).toHaveAttribute(
      "aria-disabled",
      "true",
    );
    expect(screen.queryByTestId("new-chat-landing-host-host_7")).toBeNull();
    fireEvent.click(screen.getByRole("menuitem", { name: "Show more (7 remaining)" }));
    expect(within(offline).getAllByRole("menuitem")).toHaveLength(10);
    fireEvent.click(screen.getByRole("menuitem", { name: "Show more (2 remaining)" }));
    expect(within(offline).getAllByRole("menuitem")).toHaveLength(12);
    expect(screen.queryByRole("menuitem", { name: /Show more/ })).toBeNull();

    fireEvent.click(toggle);
    expect(screen.queryByRole("group", { name: "Offline hosts" })).toBeNull();
    fireEvent.click(toggle);
    expect(
      within(screen.getByRole("group", { name: "Offline hosts" })).getAllByRole("menuitem"),
    ).toHaveLength(5);
    fireEvent.click(screen.getByTestId("new-chat-landing-host-host_1"));
    fireEvent.pointerDown(chip, { button: 0 });
    expect(screen.getByRole("menuitem", { name: "Offline hosts (12)" })).toHaveAttribute(
      "aria-expanded",
      "false",
    );
  });

  it.each([
    {
      name: "no hosts",
      hosts: [] as Host[],
      chip: /No host selected/,
      text: "No hosts connected yet.",
    },
    {
      name: "every host offline",
      hosts: [host("offline", 1), host("offline", 2)],
      chip: /No host selected/,
      text: "No hosts online.",
    },
    {
      name: "only a cloud host",
      hosts: [
        { host_id: "cloud-1", name: "team-cloud-box", owner: "me", status: "online" },
      ] as Host[],
      chip: /, Online$/,
      text: "No hosts connected yet.",
    },
  ])(
    "explains an empty My machines list ($name) instead of listing dead rows",
    async ({ hosts, chip: chipName, text }) => {
      mockHosts(hosts);
      renderLanding();

      const chip = screen.getByTestId("new-chat-landing-host-chip");
      await waitFor(() => expect(chip).toHaveAccessibleName(chipName));
      fireEvent.pointerDown(chip, { button: 0 });
      const menu = screen.getByTestId("new-chat-landing-host-menu");
      expect(menu.querySelectorAll('[data-testid^="new-chat-landing-host-host_"]')).toHaveLength(0);
      expect(menu).toHaveTextContent(text);
    },
  );

  it("keeps the My machines notice when only a cloud host is online", async () => {
    mockHosts([
      { host_id: "cloud-1", name: "team-cloud-box", owner: "me", status: "online" },
      host("offline", 2),
    ]);
    renderLanding();

    const chip = screen.getByTestId("new-chat-landing-host-chip");
    await waitFor(() =>
      expect(chip).toHaveAccessibleName(/^Host: (This machine|team-cloud-box), Online$/),
    );
    fireEvent.pointerDown(chip, { button: 0 });
    const menu = screen.getByTestId("new-chat-landing-host-menu");
    expect(screen.getByTestId("new-chat-landing-host-cloud-1")).toBeVisible();
    expect(screen.queryByTestId("new-chat-landing-host-host_2")).toBeNull();
    expect(menu).toHaveTextContent("No hosts online.");
  });

  it.each(["offline", "missing"])(
    "blocks creation when the selected host becomes %s and recovers when it returns",
    async (availability) => {
      localStorage.setItem("omnigent:last-host-choice", "host_1");
      renderLanding();
      const input = screen.getByTestId("new-chat-landing-input");
      fireEvent.change(input, { target: { value: "Work on this repository" } });
      const submit = screen.getByTestId("new-chat-landing-submit");
      await waitFor(() => expect(submit).toBeEnabled());

      mockHosts([host("online", 2), ...(availability === "offline" ? [host("offline", 1)] : [])]);
      fireEvent.change(input, { target: { value: "Keep working on this repository" } });
      expect(submit).toBeDisabled();
      fireEvent.keyDown(input, { key: "Enter", code: "Enter" });
      fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));
      expect(authenticatedFetchMock).not.toHaveBeenCalled();
      expect(localStorage.getItem("omnigent:last-host-choice")).toBe("host_1");

      mockHosts([host("online", 2), host("online", 1)]);
      fireEvent.change(input, { target: { value: "Continue on the same host" } });
      expect(submit).toBeEnabled();
      expect(screen.getByTestId("new-chat-landing-host-chip")).toHaveAccessibleName(
        "Host: machine-1, Online",
      );
    },
  );

  it.each([
    {
      state: "an online host",
      remembered: "host_2",
      hosts: [host("online", 1), host("online", 2)],
      info: {},
      rows: ["Host: machine-2", "Status: Connected"],
    },
    {
      state: "an offline host",
      remembered: "host_2",
      hosts: [host("online", 1), host("offline", 2)],
      info: {},
      rows: ["Host: machine-2", "Status: Disconnected"],
    },
    {
      state: "a sandbox",
      remembered: null,
      hosts: [host("online", 1)],
      info: { managed_sandboxes_enabled: true },
      rows: ["Host: New Sandbox", "Status: Starts when you send"],
    },
  ])(
    "names $state and its connection in the host chip tooltip",
    async ({ remembered, hosts, info, rows }) => {
      if (remembered) localStorage.setItem("omnigent:last-host-choice", remembered);
      mockHosts(hosts);
      renderLanding(info);

      fireEvent.focus(screen.getByTestId("new-chat-landing-host-chip"));
      await waitFor(() => {
        const tooltip = screen.getByTestId("new-chat-landing-host-tooltip");
        for (const row of rows) expect(tooltip).toHaveTextContent(row);
      });
      const tooltip = screen.getByTestId("new-chat-landing-host-tooltip");
      // Same surface and bold keys as the agent pill's tooltip, sized to its text.
      expect(tooltip).toHaveClass("bg-popover", "text-popover-foreground", "w-max", "max-w-64");
      expect(tooltip).not.toHaveClass("w-64");
      for (const key of within(tooltip).getAllByText(/^(Host|Status):$/)) {
        expect(key).toHaveClass("font-semibold");
      }
    },
  );

  it("names no host in the host chip tooltip when the remembered host is gone", async () => {
    localStorage.setItem("omnigent:last-host-choice", "host_2");
    mockHosts([host("online", 1)]);
    renderLanding();

    const chip = screen.getByTestId("new-chat-landing-host-chip");
    await waitFor(() =>
      expect(chip).toHaveAccessibleName(expect.stringContaining("No host selected")),
    );
    fireEvent.focus(chip);
    const tooltip = await screen.findByTestId("new-chat-landing-host-tooltip");
    expect(tooltip).toHaveTextContent("Host: None");
    expect(tooltip).not.toHaveTextContent("Status:");
  });

  it("renders the reference two-layer composer with one in-form control row", () => {
    vi.spyOn(navigator, "userAgent", "get").mockReturnValue("Mozilla/5.0 (X11; Linux x86_64)");
    vi.stubGlobal(
      "SpeechRecognition",
      class {
        continuous = false;
        interimResults = false;
        lang = "";
        start = vi.fn();
        stop = vi.fn();
        addEventListener = vi.fn();
        removeEventListener = vi.fn();
      },
    );
    useHostWorktreesMock.mockReturnValue({
      data: [
        {
          path: "/Users/corey/repo",
          branch: "main",
          is_main: true,
          detached: false,
        },
      ],
    } as unknown as ReturnType<typeof useHostWorktrees>);
    renderLanding();

    // Mobile rests at one row; desktop retains the prototype's taller input.
    expect(screen.getByTestId("new-chat-landing-input")).not.toHaveClass("min-h-[42px]");
    expect(screen.getByTestId("new-chat-landing-input")).toHaveClass("md:min-h-[42px]");
    expect(screen.getByTestId("new-chat-landing-input")).toHaveClass(
      "max-h-[min(180px,var(--composer-editor-max-height,180px))]",
      "overflow-y-auto",
      "p-0",
      "text-ui",
      "[scrollbar-width:none]",
      "[&::-webkit-scrollbar]:hidden",
    );
    expect(screen.getByTestId("new-chat-landing-input")).not.toHaveClass("block");
    expect(screen.getByTestId("new-chat-landing-input").parentElement).toHaveClass(
      "overflow-hidden",
      "px-3",
      "pt-3",
      "pb-1",
      "text-ui",
    );
    const composer = screen.getByTestId("new-chat-landing-composer");
    const composerSurface = screen.getByTestId("new-chat-landing-composer-surface");
    const workspaceControls = screen.getByTestId("new-chat-landing-workspace-controls");
    const notices = screen.getByTestId("new-chat-landing-notices");
    const workspace = screen.getByTestId("new-chat-landing-workspace-chip");
    const actions = screen.getByTestId("new-chat-landing-actions");
    const landingContent = screen.getByTestId("new-chat-landing").firstElementChild;

    expect(screen.getByTestId("new-chat-landing")).toHaveClass(
      "new-session-home",
      "min-h-0",
      "items-start",
      "overflow-y-auto",
    );
    expect(landingContent).toHaveClass(
      "min-h-0",
      "new-session-home-content",
      "new-session-home-content-centered",
    );
    expect(landingContent?.firstElementChild).toHaveClass("new-session-home-heading");
    expect(composerSurface.firstElementChild).toBe(workspaceControls);
    expect(workspaceControls).toContainElement(workspace);
    expect(workspaceControls.nextElementSibling).toBe(composer.closest("form"));
    expect(composerSurface).toHaveClass("gap-0", "w-full", "max-w-[var(--chat-column-width)]");
    expect(composerSurface).not.toHaveClass("max-w-none");
    expect(workspaceControls).toHaveClass(
      "mx-3",
      "-mb-px",
      "h-7",
      "md:h-[37px]",
      "min-w-0",
      "items-center",
      "gap-0.5",
      "md:gap-2",
      "rounded-t-2xl",
      "border",
      "border-b-0",
      "composer-context-bar",
      "px-2",
      "py-0.5",
      "md:px-3",
      "md:py-1.5",
    );
    expect(workspace).toHaveClass("h-6", "gap-1", "rounded-md", "px-1", "text-xs", "leading-4");
    expect(composer).not.toHaveClass("min-h-[105px]");
    expect(composer).toHaveClass("md:min-h-[105px]");
    expect(composer).toContainElement(actions);
    expect(actions).toHaveClass("justify-between", "gap-2", "px-3", "pt-1", "pb-2");
    expect(actions).not.toHaveClass("mt-2");
    const attach = screen.getByTestId("new-chat-landing-attach");
    const hostChip = screen.getByTestId("new-chat-landing-host-chip");
    const permission = screen.getByTestId("new-chat-landing-permission-chip");
    const worktree = screen.getByTestId("new-chat-landing-branch-chip");
    const harness = screen.getByTestId("new-chat-landing-agent-select");
    const voice = screen.getByRole("button", { name: "Voice dictation" });
    const submit = screen.getByTestId("new-chat-landing-submit");
    expect(attach).toHaveClass("size-8", "md:size-7");
    expect(hostChip).toHaveClass(
      "h-8",
      "gap-0.5",
      "rounded-lg",
      "bg-transparent",
      "w-11",
      "pl-1",
      "pr-2",
      "md:h-7",
    );
    expect(hostChip).toHaveClass("justify-center");
    expect(hostChip).toHaveAccessibleName("Host: This machine, Online");
    expect(hostChip).not.toHaveAttribute("title");
    expect(permission).toHaveClass(
      "h-8",
      "w-auto",
      "justify-center",
      "rounded-lg",
      "bg-transparent",
      "px-2",
      "md:h-7",
      "gap-1",
    );
    expect(permission.querySelectorAll("svg")[0]).toHaveClass("size-3");
    expect(permission.querySelectorAll("svg")[1]).toHaveClass("size-4");
    expect(permission.querySelector("span")).toHaveClass("truncate", "text-ui");
    expect(permission.querySelector("span")).not.toHaveClass("hidden");
    expect(worktree).toHaveClass(
      "h-6",
      "max-w-full",
      "gap-1",
      "rounded-md",
      "bg-transparent",
      "px-1",
      "text-xs",
      "leading-4",
    );
    expect(worktree).toHaveAccessibleName(
      "Create or select a worktree from main repository branch: main",
    );
    expect(worktree).toHaveTextContent("None");
    expect(worktree.querySelectorAll("svg")[0]).toHaveClass("size-3.5");
    expect(worktree.querySelectorAll("svg")[1]).toHaveClass("size-3");
    expect(harness).toHaveClass(
      "min-h-8",
      "min-w-0",
      "w-auto",
      "max-w-full",
      "gap-1",
      "rounded-lg",
      "px-2",
      "py-0",
      "text-ui",
      "leading-5",
      "md:min-h-7",
    );
    expect(harness).not.toHaveClass("pr-0");
    expect(voice).toHaveClass("size-8", "md:size-7");
    expect(submit).toHaveClass("size-8", "md:size-7");
    const leftControls = screen.getByTestId("new-chat-landing-left-controls");
    const rightControls = screen.getByTestId("new-chat-landing-right-controls");
    const card = screen.getByTestId("new-chat-landing-composer");
    expect(screen.getByTestId("new-chat-landing-input").parentElement?.parentElement).toBe(card);
    expect(actions.parentElement).toBe(card);
    const [widthProbe, ...groups] = Array.from(actions.children);
    expect(widthProbe).toHaveClass("h-0");
    expect(groups).toEqual([leftControls, rightControls]);
    expect(actions).toHaveClass("flex-nowrap");
    expect(leftControls).toHaveClass("min-w-0", "flex-none", "gap-1", "overflow-visible");
    expect(leftControls).not.toHaveClass("overflow-hidden", "shrink-0", "absolute");
    expect(rightControls).toHaveClass("flex", "shrink", "items-center", "gap-1");
    expect(rightControls).toHaveClass("ml-auto", "max-w-full");
    expect(rightControls).not.toHaveClass("flex-1");
    for (const control of [attach, hostChip, permission]) {
      expect(leftControls).toContainElement(control);
    }
    expect(workspaceControls).toContainElement(worktree);
    for (const control of [harness, voice, submit]) {
      expect(rightControls).toContainElement(control);
    }
    const orderedControls = [
      workspace,
      worktree,
      attach,
      hostChip,
      permission,
      harness,
      voice,
      submit,
    ];
    for (const [index, control] of orderedControls.entries()) {
      const nextControl = orderedControls[index + 1];
      if (nextControl) {
        expect(control.compareDocumentPosition(nextControl)).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
      }
    }
    // The tooltip-trigger wrapper keeps the truncation chain flowing (flex +
    // min-w-0); the rounded shell sits outside it.
    const harnessTooltipWrapper = harness.parentElement;
    expect(harness).toHaveClass("min-w-0", "w-auto");
    expect(harnessTooltipWrapper).toHaveClass("flex", "min-w-0");
    const harnessShell = harnessTooltipWrapper?.parentElement;
    expect(harnessShell).toHaveClass("min-w-0", "items-center", "rounded-lg");
    expect(harnessShell).not.toHaveClass("flex-1", "md:flex-none");
    expect(screen.getByTestId("new-chat-landing-attach-icon")).toHaveClass("size-4");
    expect(screen.getByTestId("new-chat-landing-attach-icon")).toHaveAttribute(
      "data-icon-size",
      "16",
    );
    expect(screen.getByTestId("new-chat-landing-host-status")).toHaveClass("size-2");
    expect(screen.getByTestId("new-chat-landing-host-icon")).toHaveClass("size-4");
    expect(screen.queryByTestId("new-chat-landing-footer")).toBeNull();
    expect(composerSurface).toContainElement(composer);
    expect(composerSurface).not.toContainElement(notices);
    expect(notices.parentElement).toHaveClass("new-session-home-followup");
    expect(notices.parentElement?.parentElement).toBe(composerSurface.parentElement);
    expect(composerSurface.nextElementSibling).toBe(notices.parentElement);
  });

  it("centers the home while loading until Factory ideas are confirmed", () => {
    const { rerenderWith } = renderLanding("loading");
    const landing = screen.getByTestId("new-chat-landing");
    const landingContent = landing.firstElementChild;
    const branding = {
      app_name: "Sample",
      heading: null,
      logos: { main: null, loading: null, favicon: null },
      powered_by: true,
    };

    expect(landingContent).toHaveClass("new-session-home-content-centered");
    rerenderWith({ branding });
    expect(landingContent).toHaveClass("new-session-home-content-centered");
    expect(screen.getByTestId("powered-by-omnigent").closest("footer")?.parentElement).toBe(
      landingContent,
    );
    rerenderWith({ ...FACTORY_IDEAS_INFO, branding });
    expect(landingContent).not.toHaveClass("new-session-home-content-centered");
    expect(screen.getByTestId("powered-by-omnigent").closest("footer")?.parentElement).toBe(
      landing,
    );
  });

  it("hides the worktree selector for a non-git workspace", () => {
    useHostWorktreesMock.mockReturnValue({
      data: [],
      isPlaceholderData: false,
    } as unknown as ReturnType<typeof useHostWorktrees>);
    renderLanding();

    const header = screen.getByTestId("new-chat-landing-workspace-controls");
    expect(header).toContainElement(screen.getByTestId("new-chat-landing-workspace-chip"));
    expect(screen.getByTestId("new-chat-landing-workspace-icon-folder")).toBeInTheDocument();
    expect(screen.queryByTestId("new-chat-landing-branch-chip")).toBeNull();
  });

  it("uses the scoped light tooltip treatment for submit errors", async () => {
    renderLanding();

    const submit = screen.getByTestId("new-chat-landing-submit");
    fireEvent.pointerMove(submit.parentElement!, { pointerType: "mouse" });
    const tooltip = await screen.findByTestId("new-chat-landing-submit-error-tooltip");
    expect(tooltip).toHaveClass("bg-popover", "text-popover-foreground", "shadow-menu", "ring-1");
  });

  it("uses the Git folder icon for a verified repository", () => {
    renderLanding();

    expect(screen.getByTestId("new-chat-landing-workspace-icon-git")).toBeInTheDocument();
    expect(screen.queryByTestId("new-chat-landing-workspace-icon-folder")).toBeNull();
  });

  it.each([undefined, null, "other"] as const)(
    "creates a worktree without GitHub metadata (%s)",
    async (remoteProvider) => {
      useHostWorktreesMock.mockReturnValue({
        ...SUCCESS_QUERY_STATE,
        data: [
          {
            path: "/Users/corey/repo",
            branch: "main",
            is_main: true,
            detached: false,
            ...(remoteProvider === undefined ? {} : { remote_provider: remoteProvider }),
          },
        ],
      } as unknown as ReturnType<typeof useHostWorktrees>);
      authenticatedFetchMock.mockResolvedValue(new Response(JSON.stringify({ id: "conv_new" })));
      renderLanding();

      expect(screen.getByTestId("new-chat-landing-workspace-chip")).toBeVisible();
      expect(screen.getByTestId("new-chat-landing-workspace-icon-git")).toBeInTheDocument();
      expect(screen.getByTestId("new-chat-landing-branch-chip")).toBeVisible();
      fireEvent.click(screen.getByTestId("new-chat-landing-branch-chip"));
      fireEvent.change(screen.getByLabelText("New"), {
        target: { value: "feature/compatible" },
      });
      fireEvent.change(screen.getByTestId("new-chat-landing-base-branch-input"), {
        target: { value: "main" },
      });
      fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
        target: { value: "work in a new worktree" },
      });
      fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));

      await waitFor(() => expect(authenticatedFetchMock).toHaveBeenCalledTimes(1));
      const [, init] = authenticatedFetchMock.mock.calls[0];
      const body = JSON.parse((init as RequestInit).body as string);
      expect(body.git).toEqual({ branch_name: "feature/compatible", base_branch: "main" });
    },
  );

  it("keeps the verified worktree control visible while a nested repo path loads", async () => {
    const repo = "/Users/corey/repo";
    const nested = `${repo}/src/components`;
    localStorage.setItem(RECENT_KEY, JSON.stringify({ host_1: [repo, nested] }));
    useHostWorktreesMock.mockImplementation(
      (_host, path) =>
        (path === nested
          ? { ...PENDING_QUERY_STATE, data: undefined, isPlaceholderData: true }
          : {
              ...SUCCESS_QUERY_STATE,
              data: [
                {
                  path: repo,
                  branch: "main",
                  is_main: true,
                  detached: false,
                },
              ],
              isPlaceholderData: false,
            }) as ReturnType<typeof useHostWorktrees>,
    );
    renderLanding();

    await waitFor(() => expect(screen.getByTestId("new-chat-landing-branch-chip")).toBeVisible());
    fireEvent.click(screen.getByTestId("new-chat-landing-workspace-chip"));
    fireEvent.click(screen.getByRole("button", { name: nested }));

    expect(screen.getByTestId("new-chat-landing-branch-chip")).toBeVisible();
    expect(screen.getByTestId("new-chat-landing-workspace-icon-git")).toBeInTheDocument();
  });

  describe("worktree choices after workspace changes", () => {
    const gitWorkspace = "/Users/corey/repo";
    const nextWorkspace = "/Users/corey/next-workspace";
    const branchName = "feature/workspace-switch";
    const mainWorktree = {
      path: gitWorkspace,
      branch: "main",
      is_main: true,
      detached: false,
    };

    beforeEach(() => {
      localStorage.setItem(RECENT_KEY, JSON.stringify({ host_1: [gitWorkspace, nextWorkspace] }));
      useHostWorktreesMock.mockImplementation(
        (_host, path) =>
          ({
            ...SUCCESS_QUERY_STATE,
            data: path === gitWorkspace ? [mainWorktree] : [],
            isPlaceholderData: false,
          }) as ReturnType<typeof useHostWorktrees>,
      );
      authenticatedFetchMock.mockResolvedValue(new Response(JSON.stringify({ id: "conv_new" })));
    });

    function selectWorkspace(path: string) {
      fireEvent.click(screen.getByTestId("new-chat-landing-workspace-chip"));
      fireEvent.click(screen.getByRole("button", { name: path }));
      expect(screen.getByTestId("new-chat-landing-workspace-chip")).toHaveAccessibleName(
        `Working directory: ${path}`,
      );
    }

    async function selectNewWorktree(autoSeeded = false) {
      if (autoSeeded) localStorage.setItem("omnigent:always-use-worktree", "true");
      renderLanding();
      const worktree = screen.getByTestId("new-chat-landing-branch-chip");
      await waitFor(() =>
        expect(worktree).toHaveTextContent(autoSeeded ? /^worktree-[0-9a-f]{8}$/ : /^None$/),
      );
      fireEvent.click(worktree);
      if (!autoSeeded) {
        fireEvent.change(screen.getByTestId("new-chat-landing-branch-input"), {
          target: { value: branchName },
        });
      }
      fireEvent.change(screen.getByTestId("new-chat-landing-base-branch-input"), {
        target: { value: "release" },
      });
      return worktree;
    }

    it.each([false, true])(
      "waits for the new workspace's worktree discovery before starting with a drafted branch (auto-seeded: %s)",
      async (autoSeeded) => {
        let nextDiscovered = false;
        useHostWorktreesMock.mockImplementation(
          (_host, path) =>
            (path === nextWorkspace && !nextDiscovered
              ? { ...PENDING_QUERY_STATE, data: undefined }
              : {
                  ...SUCCESS_QUERY_STATE,
                  data:
                    path === gitWorkspace || path === nextWorkspace
                      ? [{ ...mainWorktree, path }]
                      : [],
                  isPlaceholderData: false,
                }) as ReturnType<typeof useHostWorktrees>,
        );
        const worktree = await selectNewWorktree(autoSeeded);
        const requestedBranch = autoSeeded ? worktree.textContent : branchName;
        selectWorkspace(nextWorkspace);
        const input = screen.getByTestId("new-chat-landing-input");
        fireEvent.change(input, { target: { value: "continue on the drafted branch" } });
        const submit = screen.getByTestId("new-chat-landing-submit");
        // Starting now would silently drop the drafted worktree.
        expect(submit).toBeDisabled();
        fireEvent.pointerMove(submit.parentElement!, { pointerType: "mouse" });
        expect(await screen.findByRole("tooltip")).toHaveTextContent(
          "Loading session configuration",
        );

        nextDiscovered = true;
        fireEvent.change(input, { target: { value: "continue on the drafted branch now" } });
        await waitFor(() => expect(submit).toBeEnabled());
        fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));

        await waitFor(() => expect(authenticatedFetchMock).toHaveBeenCalledTimes(1));
        const [, init] = authenticatedFetchMock.mock.calls[0];
        const body = JSON.parse((init as RequestInit).body as string) as {
          workspace?: string;
          git?: { branch_name: string; base_branch?: string | null };
        };
        expect(body.workspace).toBe(nextWorkspace);
        expect(body.git?.branch_name).toBe(requestedBranch);
        expect(body.git?.base_branch).toBe("release");
      },
    );

    it.each([false, true])(
      "clears a named worktree when the new workspace is confirmed non-git (auto-seeded: %s)",
      async (autoSeeded) => {
        await selectNewWorktree(autoSeeded);
        selectWorkspace(nextWorkspace);

        expect(screen.queryByTestId("new-chat-landing-branch-chip")).toBeNull();
        expect(screen.queryByTestId("new-chat-landing-branch-input")).toBeNull();

        selectWorkspace(gitWorkspace);
        const restoredWorktree = screen.getByTestId("new-chat-landing-branch-chip");
        expect(restoredWorktree).toBeEnabled();
        if (autoSeeded) {
          await waitFor(() => expect(restoredWorktree).toHaveTextContent(/^worktree-[0-9a-f]{8}$/));
        }
        fireEvent.click(restoredWorktree);
        if (!autoSeeded) {
          expect(screen.getByTestId("new-chat-landing-branch-input")).toHaveValue("");
          fireEvent.change(screen.getByTestId("new-chat-landing-branch-input"), {
            target: { value: "feature/fresh-choice" },
          });
        }
        expect(screen.getByTestId("new-chat-landing-base-branch-input")).toHaveValue("");
      },
    );

    it("closes the worktree popover when a delayed probe confirms a non-git workspace", async () => {
      let probeResolved = false;
      useHostWorktreesMock.mockImplementation(
        (_host, path) =>
          ({
            ...SUCCESS_QUERY_STATE,
            data: path === nextWorkspace && probeResolved ? [] : [mainWorktree],
            isPlaceholderData: path === nextWorkspace && !probeResolved,
            isFetching: path === nextWorkspace && !probeResolved,
            fetchStatus: path === nextWorkspace && !probeResolved ? "fetching" : "idle",
          }) as ReturnType<typeof useHostWorktrees>,
      );
      const worktree = await selectNewWorktree();
      selectWorkspace(nextWorkspace);
      expect(worktree).not.toBeInTheDocument();
      expect(screen.queryByTestId("new-chat-landing-branch-chip")).toBeNull();

      probeResolved = true;
      fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
        target: { value: "Use the resolved working directory" },
      });
      expect(screen.queryByTestId("new-chat-landing-branch-chip")).toBeNull();
      expect(screen.queryByTestId("new-chat-landing-branch-input")).toBeNull();
      expect(screen.queryByTestId("new-chat-landing-base-branch-input")).toBeNull();
      fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
      const { body } = await readCreateBody();
      expect(body.workspace).toBe(nextWorkspace);
      expect(body.git).toBeUndefined();
    });

    it.each([false, true])(
      "omits stale git options when submitting a non-git workspace (auto-seeded: %s)",
      async (autoSeeded) => {
        await selectNewWorktree(autoSeeded);
        selectWorkspace(nextWorkspace);
        fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
          target: { value: "Work in this plain folder" },
        });
        expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled();
        fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

        const { body } = await readCreateBody();
        expect(body.workspace).toBe(nextWorkspace);
        expect(body.git).toBeUndefined();
      },
    );

    it.each(["loading", "placeholder", "error", "ready"] as const)(
      "preserves a named worktree while switching to another git workspace (%s)",
      async (state) => {
        let nextResult = {
          ...(state === "loading" ? PENDING_QUERY_STATE : SUCCESS_QUERY_STATE),
          ...(state === "error"
            ? {
                status: "error",
                isError: true,
                isSuccess: false,
                error: new Error("host worktrees fetch failed: HTTP 400"),
              }
            : {}),
          data:
            state === "loading" || state === "error"
              ? undefined
              : state === "placeholder"
                ? []
                : [{ ...mainWorktree, path: nextWorkspace }],
          isFetching: state === "loading" || state === "placeholder",
          fetchStatus: state === "loading" || state === "placeholder" ? "fetching" : "idle",
          isPlaceholderData: state === "placeholder",
        } as ReturnType<typeof useHostWorktrees>;
        useHostWorktreesMock.mockImplementation(
          (_host, path) =>
            (path === nextWorkspace
              ? nextResult
              : {
                  ...SUCCESS_QUERY_STATE,
                  data: [mainWorktree],
                  isPlaceholderData: false,
                }) as ReturnType<typeof useHostWorktrees>,
        );
        await selectNewWorktree();
        selectWorkspace(nextWorkspace);
        if (state === "ready") {
          expect(screen.getByTestId("new-chat-landing-branch-chip")).toHaveTextContent(branchName);
        } else {
          expect(screen.queryByTestId("new-chat-landing-branch-chip")).toBeNull();
        }

        nextResult = {
          ...SUCCESS_QUERY_STATE,
          data: [{ ...mainWorktree, path: nextWorkspace }],
          isPlaceholderData: false,
        } as ReturnType<typeof useHostWorktrees>;
        fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
          target: { value: "Keep my worktree in the next repository" },
        });
        const restoredWorktree = screen.getByTestId("new-chat-landing-branch-chip");
        expect(restoredWorktree).toBeEnabled();
        fireEvent.click(restoredWorktree);
        expect(screen.getByTestId("new-chat-landing-branch-input")).toHaveValue(branchName);
        expect(screen.getByTestId("new-chat-landing-base-branch-input")).toHaveValue("release");
        fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));

        const { body } = await readCreateBody();
        expect(body.workspace).toBe(nextWorkspace);
        expect(body.git).toEqual({ branch_name: branchName, base_branch: "release" });
      },
    );
  });

  it("uses the host's advertised display name in the landing picker", () => {
    mockClaudeModels([
      { id: "opus", model: "system.ai.claude-opus-4-6", displayName: "Opus", isDefault: true },
    ]);
    renderLanding();
    const picker = screen.getByTestId("new-chat-landing-agent-select");
    expect(picker).toHaveAccessibleName("Claude Code, Model Opus");
    fireEvent.pointerDown(picker, { button: 0 });
    const summary = screen.getByTestId("new-chat-landing-agent-summary-a1");
    expect(summary).toHaveTextContent("Opus");
    expect(summary).toHaveClass("text-right");
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-config-a1"));
    expect(screen.getByTestId("new-chat-landing-agent-models")).toHaveTextContent("Opus");
    expect(screen.getByTestId("new-chat-landing-agent-model-opus")).toHaveAttribute(
      "title",
      "system.ai.claude-opus-4-6",
    );
  });

  it.each([true, false])(
    "honors the catalog display name without changing selection semantics (default=%s)",
    (isDefault) => {
      const modelId = "system.ai.claude-opus-5";
      if (!isDefault)
        localStorage.setItem(
          HARNESS_OPTIONS_KEY,
          JSON.stringify({ "claude-native": { model: modelId } }),
        );
      mockClaudeModels([
        {
          id: "opus",
          model: "system.ai.claude-opus-4-8[1m]",
          displayName: "Opus 4.8 (1M context)",
          isDefault: !isDefault,
        },
        { id: modelId, model: modelId, displayName: "Preferred team model", isDefault },
      ]);
      renderLanding();
      const picker = screen.getByTestId("new-chat-landing-agent-select");
      expect(picker).toHaveTextContent("Preferred team model");
      expect(picker).not.toHaveTextContent("system.ai");
      expect(picker).not.toHaveTextContent("Opus 4.8");
      fireEvent.pointerDown(picker, { button: 0 });
      fireEvent.click(screen.getByTestId("new-chat-landing-agent-config-a1"));
      fireEvent.click(screen.getByRole("menuitemcheckbox", { name: "Preferred team model" }));
      expect(readHarnessOptions("claude-native").model).toBe(isDefault ? "" : modelId);
      expect(picker).toHaveTextContent("Preferred team model");
    },
  );

  it("renders structured model and effort details in the harness picker", async () => {
    mockClaudeModels([
      {
        id: "opus",
        model: "system.ai.claude-opus-4-8[1m]",
        displayName: "Opus 4.8",
        isDefault: true,
      },
      { id: "sonnet", model: "system.ai.claude-sonnet-4-6[1m]", displayName: "Sonnet 4.6" },
    ]);
    renderLanding();

    const picker = screen.getByTestId("new-chat-landing-agent-select");
    expect(picker).not.toHaveTextContent("Claude Code");
    expect(picker).not.toHaveTextContent("Default");
    expect(picker).toHaveAccessibleName("Claude Code, Model Opus 4.8");
    // The hover summary is a styled tooltip with bold keys, never the
    // unstyled native `title` hover.
    expect(picker).not.toHaveAttribute("title");
    fireEvent.focus(picker);
    const pickerTooltip = await screen.findByTestId("new-chat-landing-agent-tooltip");
    expect(pickerTooltip).toHaveTextContent("Harness: Claude Code");
    expect(pickerTooltip).toHaveTextContent("Model: Default (Opus 4.8)");
    expect(pickerTooltip).not.toHaveTextContent("Effort:");
    for (const key of within(pickerTooltip).getAllByText(/^(Harness|Model|Effort):$/)) {
      expect(key).toHaveClass("font-semibold");
    }
    fireEvent.blur(picker);
    const productIcon = screen.getByTestId("new-chat-landing-agent-icon").querySelector("img");
    expect(screen.getByTestId("new-chat-landing-agent-icon")).toHaveClass("size-4");
    expect(productIcon).toHaveClass("size-4", "-translate-y-[0.5px]");
    const productIconSource = decodeURIComponent(productIcon?.getAttribute("src") ?? "");
    expect(productIconSource).toContain("<title>Claude Code</title>");
    expect(productIconSource).toContain("M20.998 10.949H24v3.102");
    expect(productIconSource).toContain("clip-rule='evenodd'");
    expect(productIconSource).toContain("fill-rule='evenodd'");
    expect(productIconSource).toContain("#D97757");
    expect(screen.getByTestId("new-chat-landing-agent-config-value")).toHaveClass(
      "inline-flex",
      "min-w-0",
      "items-baseline",
      "gap-1",
    );
    expect(screen.getByTestId("new-chat-landing-agent-model-value")).toHaveTextContent("Opus 4.8");
    expect(screen.getByTestId("new-chat-landing-agent-model-value")).toHaveClass(
      "min-w-0",
      "truncate",
      "text-ui",
      "leading-5",
      "font-medium",
      "text-foreground",
    );
    expect(screen.queryByTestId("new-chat-landing-config-gear")).toBeNull();
    expect(screen.queryByTestId("new-chat-landing-agent-effort-value")).toBeNull();

    fireEvent.pointerDown(picker, { button: 0 });
    const [rootMenu] = screen.getAllByRole("menu");
    expect(rootMenu).toHaveClass("w-[17.5rem]", "min-w-[17.5rem]", "composer-agent-menu");
    expect(screen.getByTestId("new-chat-landing-agent-a1").querySelector("img")).toHaveAttribute(
      "src",
      productIcon?.getAttribute("src"),
    );
    const editConfig = screen.getByTestId("new-chat-landing-agent-config-a1");
    expect(editConfig).toHaveTextContent(/^Edit$/);
    expect(editConfig).toHaveAttribute("aria-hidden", "true");
    expect(screen.getByTestId("new-chat-landing-agent-a1")).toHaveAccessibleDescription(
      "Enter to select; Right Arrow to edit configuration.",
    );
    expect(editConfig).toHaveClass("composer-agent-edit", "opacity-100");
    expect(editConfig).toHaveClass("hover:underline");
    expect(screen.getByTestId("new-chat-landing-agent-summary-a1")).toHaveClass("text-right");
    expect(screen.getByTestId("new-chat-landing-agent-a1")).toContainElement(editConfig);
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-config-a1"));
    const menus = screen.getAllByRole("menu");
    expect(menus).toHaveLength(2);
    expect(menus[0]).toBe(rootMenu);
    expect(menus[1]).toHaveClass("w-[13.75rem]", "composer-agent-config-menu");
    expect(screen.getByTestId("new-chat-landing-agent-models")).toHaveTextContent("Opus 4.8");
    expect(screen.getByTestId("new-chat-landing-agent-models")).toHaveTextContent("Sonnet 4.6");
    expect(screen.getByTestId("new-chat-landing-agent-models").textContent).not.toContain("`");
    expect(screen.getByTestId("new-chat-landing-agent-efforts")).toHaveTextContent("High");

    fireEvent.click(screen.getByTestId("new-chat-landing-agent-effort-high"));
    expect(screen.getByTestId("new-chat-landing-agent-config-value")).toHaveTextContent(
      "Opus 4.8High",
    );
    expect(screen.getByTestId("new-chat-landing-agent-effort-value")).toHaveTextContent("High");
    expect(screen.getByTestId("new-chat-landing-agent-effort-value")).toHaveClass(
      "shrink-0",
      "text-ui",
      "leading-5",
      "font-normal",
      "text-muted-foreground",
    );
    expect(screen.getByTestId("new-chat-landing-agent-effort-value")).not.toHaveClass("hidden");
    expect(picker).toHaveAccessibleName("Claude Code, Model Opus 4.8, Effort High");
  });

  it.each([
    ["Claude Code", "a1", false],
    ["Claude Code", "a1", true],
    ["Codex", "a2", false],
    ["Codex", "a2", true],
  ] as const)(
    "omits %s Advanced settings and its separator for %s with smart routing enabled=%s",
    (_label, agentId, smartRoutingEnabled) => {
      renderLanding({ smart_routing_enabled: smartRoutingEnabled });
      openAgentModels(agentId);
      expect(screen.queryByTestId("new-chat-landing-config-gear")).toBeNull();
      expect(screen.queryByText("Advanced settings")).toBeNull();
      const models = screen.getByTestId("new-chat-landing-agent-models");
      const efforts = screen.getByTestId("new-chat-landing-agent-efforts");
      expect(models).toBeVisible();
      expect(efforts).toBeVisible();
      expect(models.closest('[role="menu"]')?.lastElementChild).toBe(efforts);
    },
  );

  it.each(NATIVE_CODING_AGENTS)(
    "$displayName has no redundant Advanced settings or empty Edit menu",
    (native) => {
      const agentId = `a_${native.key}`;
      mockAgents([
        testAgent(agentId, native.agentName, {
          display_name: native.displayName,
          harness: native.harness,
        }),
      ]);
      renderLanding();
      fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
      if (screen.queryByTestId(`new-chat-landing-agent-${agentId}`) == null) {
        fireEvent.click(screen.getByTestId("new-chat-landing-harness-more"));
      }

      if (["claude", "codex", "pi", "devin", "cursor"].includes(native.key)) {
        fireEvent.click(screen.getByTestId(`new-chat-landing-agent-config-${agentId}`));
        expect(screen.getByTestId("new-chat-landing-agent-models")).toBeVisible();
        // Cursor's efforts are model variants, not a separate axis.
        if (native.key === "cursor") {
          expect(screen.queryByTestId("new-chat-landing-agent-efforts")).toBeNull();
        } else {
          expect(screen.getByTestId("new-chat-landing-agent-efforts")).toBeVisible();
        }
        expect(screen.queryByText("Advanced settings")).toBeNull();
      } else {
        expect(screen.queryByTestId(`new-chat-landing-agent-config-${agentId}`)).toBeNull();
        fireEvent.click(screen.getByTestId(`new-chat-landing-agent-${agentId}`));
        expect(screen.queryByRole("menu")).toBeNull();
        expect(screen.queryByTestId("new-chat-landing-config-modal")).toBeNull();
      }
    },
  );

  it.each(["cursor", "antigravity", "opencode"])(
    "keeps model settings editable after selecting %s",
    (key) => {
      mockAgents(
        NATIVE_CODING_AGENTS.filter((native) => native.key === "claude" || native.key === key).map(
          (native) =>
            testAgent(`a_${native.key}`, native.agentName, {
              display_name: native.displayName,
              harness: native.harness,
            }),
        ),
      );
      renderLanding();
      selectUnconfiguredAgent(`a_${key}`);
      fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
      fireEvent.click(screen.getByTestId("new-chat-landing-agent-config-a_claude"));
      expect(screen.getByTestId("new-chat-landing-agent-models")).toBeVisible();
      expect(screen.queryByText("Advanced settings")).toBeNull();
    },
  );

  it.each([
    ["Devin", "devin"],
    ["Grok Build", "grok"],
    ["Jcode", "jcode"],
    ["Kilocode", "acp:kilocode"],
  ])("preserves %s's Agent Harness setting under Other", async (label, harness) => {
    const agentLabels = await import("@/lib/agentLabels");
    const catalog = vi.spyOn(agentLabels, "useBrainHarnessLabels").mockReturnValue({
      ...agentLabels.BRAIN_HARNESS_LABELS,
      [harness]: label,
    });
    try {
      mockAgents([
        {
          id: "a_acp",
          name: "acp-agent",
          display_name: label,
          description: null,
          harness,
          acpHarness: true,
          skills: [],
        },
      ]);
      renderLanding();
      openAgentConfig("a_acp");
      expect(screen.getByTestId("new-chat-landing-config-harness")).toHaveTextContent(label);
      expect(screen.queryByTestId("new-chat-landing-permission-chip")).toBeNull();
      pickSelectOption("new-chat-landing-config-harness", "Codex");
      saveConfig();
      openAgentConfig("a_acp");
      expect(screen.getByTestId("new-chat-landing-config-harness")).toHaveTextContent("Codex");
    } finally {
      cleanup();
      catalog.mockRestore();
    }
  });

  it.each([
    { label: "High", effort: "high" },
    { label: "Default", effort: undefined },
  ])("submits the selected Codex model with $label effort", async ({ label, effort }) => {
    await serveModelCatalogsAndSessionCreate({
      "claude-native": CLAUDE_MODEL_OPTIONS_RESULT.data,
      "codex-native": CODEX_MODEL_OPTIONS_RESULT.data,
    });
    renderLanding();
    fireEvent.pointerDown(await screen.findByTestId("new-chat-landing-agent-select"), {
      button: 0,
    });
    clickAgentConfig("a2");

    await screen.findByTestId("new-chat-landing-agent-model-databricks-gpt-5-6");
    const slider = screen.getByRole("slider", { name: "Effort" });
    expect(slider).toHaveAttribute("aria-valuetext", "Default");
    expect(screen.getByTestId("new-chat-landing-agent-effort-low")).toBeTruthy();
    expect(screen.queryByTestId("new-chat-landing-agent-effort-xhigh")).toBeNull();
    fireEvent.keyDown(slider, { key: "End" });
    expect(slider).toHaveAttribute("aria-valuetext", "High");
    expect(screen.queryByRole("button", { name: "Use default" })).toBeNull();
    expect(screen.getAllByRole("menu")).toHaveLength(2);
    expect(screen.getByTestId("new-chat-landing-agent-effort-high")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(screen.getByTestId("new-chat-landing-agent-effort-value")).toHaveTextContent("High");
    const summary = screen.getByTestId("new-chat-landing-agent-summary-a2");
    expect(summary).toHaveTextContent("High");
    expect(summary).toHaveClass("flex-1", "truncate");
    expect(summary).not.toHaveClass("w-[5.25rem]", "shrink-0");

    fireEvent.click(screen.getByTestId("new-chat-landing-agent-model-databricks-gpt-5-6"));
    expect(screen.queryByTestId("new-chat-landing-agent-effort-low")).toBeNull();
    expect(screen.getByTestId("new-chat-landing-agent-effort-xhigh")).toBeTruthy();
    expect(screen.getByTestId("new-chat-landing-agent-effort-high")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    const modelEffort = screen.getByRole("slider", { name: "Effort" });
    if (effort === undefined) fireEvent.keyDown(modelEffort, { key: "Home" });
    expect(modelEffort).toHaveAttribute("aria-valuetext", label);
    expect(
      screen.getByTestId(`new-chat-landing-agent-effort-${effort ?? "default"}`),
    ).toBeChecked();
    closeMenu();
    const { body } = await submitAndReadBody();
    expect(body.reasoning_effort).toBe(effort);
    expect(body.model_override).toBe("databricks-gpt-5-6");
  });

  it("clears incompatible Codex effort when switching models in the adjacent selector", async () => {
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    renderLanding();
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-config-a2"));
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-model-databricks-gpt-5-6"));
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-effort-xhigh"));
    expect(screen.getByTestId("new-chat-landing-agent-effort-value")).toHaveTextContent("xHigh");
    expect(screen.getByTestId("new-chat-landing-agent-summary-a2")).toHaveTextContent("xHigh");
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-model-databricks-gpt-5-5"));
    expect(screen.getByTestId("new-chat-landing-agent-effort-default")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(screen.queryByTestId("new-chat-landing-agent-effort-value")).toBeNull();
    closeMenu();
    selectAgent("a1");
    selectAgent("a2");
    expect(screen.queryByTestId("new-chat-landing-agent-effort-value")).toBeNull();
    const { body } = await submitAndReadBody();
    expect(body.reasoning_effort).toBeUndefined();
  });

  const catalogAgents: AvailableAgent[] = [
    ...DEFAULT_LANDING_AGENTS,
    testAgent("a3", "devin-native-ui", { display_name: "Devin", harness: "devin-native" }),
    testAgent("a4", "pi-native-ui", { display_name: "Pi", harness: "pi-native" }),
  ];
  const catalogHarnesses = ["claude-native", "codex-native", "pi-native", "devin-native"];
  const readyCatalogs = Object.fromEntries(catalogHarnesses.map((harness) => [harness, true]));

  it.each([undefined, readyCatalogs])(
    "loads and polls only the selected harness catalog (readiness: %s)",
    (configured_harnesses) => {
      mockAgents(catalogAgents);
      mockHosts([{ ...host("online"), configured_harnesses }]);
      renderLanding();

      for (const agent of catalogAgents) {
        selectUnconfiguredAgent(agent.id);
        for (const harness of catalogHarnesses) {
          const calls = useHostModelOptionsMock.mock.calls.filter(([, h]) => h === harness);
          expect(calls.at(-1)).toEqual([
            "host_1",
            harness,
            harness === agent.harness,
            { poll: harness === agent.harness },
          ]);
        }
      }
    },
  );

  it.each([
    ["claude-native", "needs-auth", true],
    ["codex-native", "binary-missing", false],
    ["pi-native", "version-too-low", false],
    ["devin-native", false, false],
  ])(
    "skips unavailable %s and loads it when the host reports readiness",
    (harness, readiness, poll) => {
      mockAgents(catalogAgents);
      mockHosts([
        {
          ...host("online"),
          configured_harnesses: { ...readyCatalogs, [harness as string]: readiness },
        },
      ]);
      renderLanding();
      const agent = catalogAgents.find((candidate) => candidate.harness === harness)!;
      selectUnconfiguredAgent(agent.id);
      const calls = () => useHostModelOptionsMock.mock.calls.filter(([, h]) => h === harness);
      expect(calls().every(([, , enabled]) => !enabled)).toBe(true);
      expect(screen.queryByTestId("new-chat-landing-picker-loading")).toBeNull();

      mockHosts([{ ...host("online"), configured_harnesses: readyCatalogs }]);
      fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
        target: { value: "Ready" },
      });
      expect(calls().at(-1)).toEqual(["host_1", harness, poll, { poll }]);
    },
  );

  it.each(["pending", "offline"])(
    "waits for a %s restored host, then loads only the selected catalog",
    (state) => {
      mockAgents(catalogAgents);
      const first = renderLanding();
      first.unmount();
      mockHosts(
        state === "pending"
          ? undefined
          : [{ ...host("offline"), configured_harnesses: readyCatalogs }],
      );
      useHostModelOptionsMock.mockClear();
      renderLanding();
      for (const harness of catalogHarnesses) {
        const calls = useHostModelOptionsMock.mock.calls.filter(([, h]) => h === harness);
        expect(calls.length).toBeGreaterThan(0);
        expect(calls.every(([id, , enabled]) => id === "host_1" && !enabled)).toBe(true);
      }

      mockHosts([{ ...host("online"), configured_harnesses: readyCatalogs }]);
      fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
        target: { value: "Reconnected" },
      });
      for (const harness of catalogHarnesses) {
        const calls = useHostModelOptionsMock.mock.calls.filter(([, h]) => h === harness);
        expect(calls.at(-1)).toEqual([
          "host_1",
          harness,
          harness === "claude-native",
          { poll: harness === "claude-native" },
        ]);
      }
    },
  );

  it.each(catalogAgents)(
    "blocks $display_name's retained catalog while it needs setup",
    (agent) => {
      mockAgents(catalogAgents);
      mockHosts([{ ...host("online"), configured_harnesses: readyCatalogs }]);
      // React Query keeps successful data when an observer becomes disabled.
      useHostModelOptionsMock.mockReturnValue({
        ...SUCCESS_QUERY_STATE,
        data: [{ id: "retained-model", displayName: "Retained model" }],
      } as ReturnType<typeof useHostModelOptions>);
      renderLanding();
      selectUnconfiguredAgent(agent.id);
      openAgentModels(agent.id);
      expect(screen.getByTestId("new-chat-landing-agent-model-retained-model")).toBeVisible();

      mockHosts([
        { ...host("online"), configured_harnesses: { ...readyCatalogs, [agent.harness!]: false } },
      ]);
      fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
        target: { value: "Needs setup" },
      });
      const calls = useHostModelOptionsMock.mock.calls.filter(
        ([, harness]) => harness === agent.harness,
      );
      expect(calls.at(-1)).toEqual(["host_1", agent.harness, false, { poll: true }]);
      expect(screen.getByTestId("new-chat-landing-harness-warning")).toBeVisible();
      expect(screen.queryByTestId("new-chat-landing-agent-model-retained-model")).toBeNull();
      closeMenu();

      mockHosts([{ ...host("online"), configured_harnesses: readyCatalogs }]);
      fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
        target: { value: "Configured again" },
      });
      expect(screen.queryByTestId("new-chat-landing-harness-warning")).toBeNull();
      openAgentModels(agent.id);
      expect(screen.getByTestId("new-chat-landing-agent-model-retained-model")).toBeVisible();
    },
  );

  it.each(["claude-opus-5", "fusion-fable-medium-swe2high", ""])(
    "shows the saved Devin model %s before loading its catalog",
    (savedModel) => {
      mockAgents([
        ...DEFAULT_LANDING_AGENTS,
        testAgent("a3", "devin-native-ui", { display_name: "Devin", harness: "devin-native" }),
      ]);
      mockHosts([
        { ...host("online"), configured_harnesses: { ...readyCatalogs, "devin-native": false } },
      ]);
      localStorage.setItem(
        HARNESS_OPTIONS_KEY,
        JSON.stringify({ "devin-native": { model: savedModel } }),
      );
      renderLanding();
      fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
      fireEvent.click(screen.getByTestId("new-chat-landing-harness-more"));

      expect(screen.getByTestId("new-chat-landing-agent-summary-a3")).toHaveTextContent(
        savedModel || "Default",
      );
      expect(readHarnessOptions("devin-native").model).toBe(savedModel);
      expect(useHostModelOptionsMock).not.toHaveBeenCalledWith(
        "host_1",
        "devin-native",
        true,
        expect.any(Object),
      );
    },
  );

  describe.each([false, true])("catalog lookup enabled: %s", (enabled) => {
    it.each(catalogAgents)(
      "distinguishes $display_name's absent catalog from an empty result",
      (agent) => {
        mockAgents(catalogAgents);
        mockHosts([
          {
            ...host("online"),
            configured_harnesses: Object.fromEntries(
              catalogHarnesses.map((harness) => [harness, enabled]),
            ),
          },
        ]);
        mockModelQueries(() => ({ ...SUCCESS_QUERY_STATE, data: [] }));
        localStorage.setItem(
          HARNESS_OPTIONS_KEY,
          JSON.stringify({ [agent.harness!]: { model: "saved-model" } }),
        );
        renderLanding();
        selectUnconfiguredAgent(agent.id);
        fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
        if (!screen.queryByTestId(`new-chat-landing-agent-summary-${agent.id}`)) {
          fireEvent.click(screen.getByTestId("new-chat-landing-harness-more"));
        }
        expect(screen.getByTestId(`new-chat-landing-agent-summary-${agent.id}`)).toHaveTextContent(
          enabled ? "Default" : "saved-model",
        );
      },
    );
  });

  it("renders Devin's own model families and only the selected model's effort rungs", () => {
    // Devin declares only `devinMode` (not modelPicker/permissionMode). Both the
    // config-content gate and the models-section gate must honour that flag, or a
    // Devin chat opens with no way to pick a model or effort at launch.
    mockAgents([
      testAgent("a1", "claude-native-ui", {
        display_name: "Claude Code",
        harness: "claude-native",
      }),
      testAgent("a3", "devin-native-ui", { display_name: "Devin", harness: "devin-native" }),
    ]);
    mockHosts([{ ...host("online"), configured_harnesses: { "devin-native": true } } as Host]);
    useHostModelOptionsMock.mockImplementation(
      (_hostId, harness) =>
        (harness === "devin-native"
          ? DEVIN_MODEL_OPTIONS_RESULT
          : CLAUDE_MODEL_OPTIONS_RESULT) as unknown as ReturnType<typeof useHostModelOptions>,
    );
    renderLanding();
    openAgentModels("a3");

    const models = screen.getByTestId("new-chat-landing-agent-models");
    expect(models).toHaveTextContent("SWE-2");
    expect(screen.getByTestId("new-chat-landing-agent-model-claude-opus-5")).toBeTruthy();

    // Effort is a model-variant suffix and the rungs are PER MODEL: swe-2 (the
    // default here) has only medium/high/max, so offering "low" would compose an
    // id that is a different model and silently fall back to the bare family.
    for (const rung of ["medium", "high", "max"]) {
      expect(screen.getByTestId(`new-chat-landing-agent-effort-${rung}`)).toBeTruthy();
    }
    for (const rung of ["low", "xhigh"]) {
      expect(screen.queryByTestId(`new-chat-landing-agent-effort-${rung}`)).toBeNull();
    }
  });

  it("shows Fusion's Lead/Sidekick selectors and sends the composed variant id", async () => {
    // Fusion decomposes into Lead / Effort / Sidekick; picking a sidekick must
    // compose the exact `fusion-…` variant and send it as the model override,
    // with no separate reasoning effort (the lead effort is baked into the id).
    const fusionCombo = (over: Record<string, unknown>) => ({
      lead: "claude-fable-5.1",
      leadLabel: "Claude Fable 5.1",
      effort: "medium",
      fast: false,
      sidekick: "swe-2-medium",
      sidekickLabel: "SWE-2 Medium",
      priority: false,
      ...over,
    });
    const devinModels = [
      { id: "swe-2", displayName: "SWE-2", isDefault: true },
      {
        id: "fusion",
        displayName: "Fusion",
        fusion: {
          default: "fusion-fable-medium-swe2medium",
          combos: [
            fusionCombo({ modelUid: "fusion-fable-medium-swe2medium" }),
            fusionCombo({
              modelUid: "fusion-fable-medium-swe2high",
              sidekick: "swe-2-high",
              sidekickLabel: "SWE-2 High",
            }),
            fusionCombo({
              modelUid: "fusion-fable-high-swe2high",
              effort: "high",
              sidekick: "swe-2-high",
              sidekickLabel: "SWE-2 High",
            }),
            fusionCombo({
              modelUid: "fusion-fable-high-fast-swe2high",
              effort: "high",
              fast: true,
              sidekick: "swe-2-high",
              sidekickLabel: "SWE-2 High",
            }),
          ],
        },
      },
    ];
    mockAgents([
      testAgent("a3", "devin-native-ui", { display_name: "Devin", harness: "devin-native" }),
    ]);
    mockHosts([{ ...host("online"), configured_harnesses: { "devin-native": true } } as Host]);
    await serveModelCatalogsAndSessionCreate({ "devin-native": devinModels });
    renderLanding();
    openAgentModels("a3");

    // Selecting Fusion reveals the Lead / Effort / Sidekick sections.
    fireEvent.click(await screen.findByTestId("new-chat-landing-agent-model-fusion"));
    expect(screen.getByTestId("new-chat-landing-agent-fusion-leads")).toBeTruthy();
    expect(screen.getByTestId("new-chat-landing-agent-fusion-sidekicks")).toBeTruthy();
    expect(screen.getByTestId("new-chat-landing-agent-fusion-lead-claude-fable-5.1")).toBeTruthy();

    const highSidekick = screen.getByTestId("new-chat-landing-agent-fusion-sidekick-swe-2-high");
    fireEvent.click(highSidekick);
    expect(highSidekick).toHaveAttribute("aria-checked", "true");
    const slider = screen.getByRole("slider", { name: "Effort" });
    expect(slider).toHaveAttribute("aria-valuetext", "Medium");
    fireEvent.keyDown(slider, { key: "End" });
    expect(slider).toHaveAttribute("aria-valuetext", "High");
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-fusion-fast"));
    const { body } = await submitAndReadBody();
    expect(body.model_override).toBe("fusion-fable-high-fast-swe2high");
    expect(body.reasoning_effort).toBeUndefined();
  });

  it("hides adjacent Codex effort options when the model has no effort metadata", () => {
    useHostModelOptionsMock.mockImplementation(
      (_hostId, harness) =>
        (harness === "codex-native"
          ? {
              ...CODEX_MODEL_OPTIONS_RESULT,
              data: CODEX_MODEL_OPTIONS_RESULT.data.map((option) => ({
                ...option,
                supportedReasoningEfforts: [],
              })),
            }
          : CLAUDE_MODEL_OPTIONS_RESULT) as unknown as ReturnType<typeof useHostModelOptions>,
    );
    renderLanding();
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-config-a2"));
    expect(screen.getByTestId("new-chat-landing-agent-models")).toBeTruthy();
    expect(screen.queryByTestId("new-chat-landing-agent-efforts")).toBeNull();
  });

  it("sizes model names to content and compacts them only when space runs out", () => {
    vi.stubGlobal(
      "SpeechRecognition",
      class {
        continuous = false;
        interimResults = false;
        lang = "";
        start = vi.fn();
        stop = vi.fn();
        addEventListener = vi.fn();
        removeEventListener = vi.fn();
      },
    );
    mockClaudeModels([
      {
        id: "long",
        model: "system.ai.claude-extraordinarily-long-model-name[1m]",
        displayName: "Extraordinarily Long Claude Model Name",
        isDefault: true,
      },
    ]);
    renderLanding();

    const picker = screen.getByTestId("new-chat-landing-agent-select");
    const model = screen.getByTestId("new-chat-landing-agent-model-value");
    const voice = screen.getByRole("button", { name: "Voice dictation" });
    const submit = screen.getByTestId("new-chat-landing-submit");
    expect(picker).toHaveClass("w-auto", "max-w-full", "px-2", "py-0");
    expect(picker).not.toHaveClass("max-w-[7.25rem]", "md:max-w-40");
    expect(picker).not.toHaveClass("sm:max-w-[14rem]", "md:max-w-[17rem]", "pr-0");
    expect(model).toHaveClass("min-w-0", "truncate");
    expect(model).toHaveAttribute("title", "Extraordinarily Long Claude Model Name");
    expect(model).toHaveTextContent("Extraordinarily Long Claude Model Name");
    expect(voice).toHaveClass("shrink-0", "size-8", "md:size-7");
    expect(submit.parentElement).toHaveClass("shrink-0");
  });

  it("opens permission modes from a compact anchored composer menu", () => {
    renderLanding();

    const permission = screen.getByTestId("new-chat-landing-permission-chip");
    expect(permission).toHaveClass("min-w-0");
    fireEvent.pointerDown(permission, { button: 0 });
    expect(screen.queryByRole("dialog")).toBeNull();
    const permissionMenu = screen.getByTestId("new-chat-landing-permission-menu");
    expect(permissionMenu).toHaveClass("w-max", "min-w-[13.75rem]", "max-w-[calc(100vw-2rem)]");
    expect(permissionMenu).toHaveTextContent("Bypass permissions");
    expect(screen.queryByTestId("new-chat-landing-permission-option-bypass")).toBeNull();

    fireEvent.click(screen.getByTestId("new-chat-landing-permission-option-acceptEdits"));
    expect(permission).toHaveTextContent("Accept edits");
  });

  it("shows recent workspaces first and opens WorkspacePicker only from Open folder", () => {
    localStorage.setItem(
      RECENT_KEY,
      JSON.stringify({ host_1: ["/Users/corey/repo", "/Users/corey/other"] }),
    );
    renderLanding();

    const workspace = screen.getByTestId("new-chat-landing-workspace-chip");
    fireEvent.pointerDown(workspace, { button: 0 });
    fireEvent.click(workspace);
    const recentsMenu = screen.getByRole("dialog");
    expect(recentsMenu).toHaveClass("w-[31rem]", "p-1.5");
    const firstRecent = screen.getByTestId("recent-workspace-select-0");
    const secondRecent = screen.getByTestId("recent-workspace-select-1");
    expect(firstRecent).toHaveClass("py-[3px]", "text-ui");
    expect(firstRecent).toHaveTextContent("/Users/corey/repo");
    expect(secondRecent).toHaveTextContent("/Users/corey/other");
    expect(
      firstRecent.compareDocumentPosition(secondRecent) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
    expect(screen.queryByTestId("workspace-picker")).toBeNull();

    fireEvent.click(secondRecent);
    expect(workspace).toHaveTextContent("other");

    fireEvent.pointerDown(workspace, { button: 0 });
    fireEvent.click(workspace);
    expect(screen.getByTestId("new-chat-landing-workspace-open-folder-icon")).toBeVisible();
    expect(screen.getByTestId("new-chat-landing-workspace-open-folder")).toHaveClass("text-ui");
    fireEvent.click(screen.getByTestId("new-chat-landing-workspace-open-folder"));
    const workspacePicker = screen.getByTestId("workspace-picker");
    expect(workspacePicker).toBeTruthy();
    expect(workspacePicker.closest('[role="dialog"]')).toHaveClass(
      "sm:max-w-[min(64rem,calc(100vw-2rem))]",
    );
    expect(screen.getByTestId("workspace-picker-select")).toBeTruthy();
    expect(screen.getByTestId("workspace-picker-cancel")).toBeTruthy();
  });

  it("browses a recent folder provisionally without selecting it", () => {
    localStorage.setItem(
      RECENT_KEY,
      JSON.stringify({ host_1: ["/Users/corey/repo", "/Users/corey/other"] }),
    );
    renderLanding();

    const workspace = screen.getByTestId("new-chat-landing-workspace-chip");
    fireEvent.click(workspace);
    fireEvent.click(screen.getByTestId("recent-workspace-browse-1"));

    expect(screen.getByTestId("workspace-picker")).toBeVisible();
    expect(screen.getByTestId("workspace-picker-path-input")).toHaveValue("/Users/corey/other");
    expect(workspace).toHaveAccessibleName("Working directory: /Users/corey/repo");

    fireEvent.click(screen.getByTestId("workspace-picker-cancel"));
    expect(screen.queryByTestId("workspace-picker")).toBeNull();
    expect(workspace).toHaveAccessibleName("Working directory: /Users/corey/repo");
  });

  it("separates the zero-session import action from an empty notice slot", () => {
    useConversationsMock.mockReturnValue({ data: { pages: [{ data: [] }], pageParams: [] } });
    renderLanding();

    const notices = screen.getByTestId("new-chat-landing-notices");
    const importActions = screen.getByTestId("landing-import-sessions").parentElement;
    expect(notices).toHaveClass("mt-1");
    expect(importActions).toHaveClass("mt-5");
    expect(notices.nextElementSibling).toBe(importActions);
  });

  it("opens import settings from the empty landing", () => {
    useConversationsMock.mockReturnValue({ data: { pages: [{ data: [] }], pageParams: [] } });
    renderLanding();

    fireEvent.click(screen.getByRole("button", { name: "Import your recent sessions" }));

    expect(screen.getByTestId("landing-location")).toHaveTextContent("/settings/import");
  });

  it("dismisses the import suggestion beside its button and keeps it dismissed after remount", () => {
    useConversationsMock.mockReturnValue({ data: { pages: [{ data: [] }], pageParams: [] } });
    const landing = renderLanding();
    const importButton = screen.getByRole("button", { name: "Import your recent sessions" });
    const dismissButton = screen.getByRole("button", { name: "Dismiss import suggestion" });
    expect(importButton.nextElementSibling).toBe(dismissButton);
    expect(dismissButton).toHaveAttribute("data-variant", "ghost");

    fireEvent.click(dismissButton);

    expect(screen.queryByTestId("landing-import-sessions")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Dismiss import suggestion" })).toBeNull();
    expect(screen.getByTestId("new-chat-landing-input")).toBeVisible();
    expect(screen.getByTestId("landing-location")).toHaveTextContent(/^\/$/);

    landing.unmount();
    renderLanding();
    expect(screen.queryByTestId("landing-import-sessions")).not.toBeInTheDocument();
  });

  it("dismisses the import suggestion when storage writes fail", async () => {
    useConversationsMock.mockReturnValue({ data: { pages: [{ data: [] }], pageParams: [] } });
    renderLanding();
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("Storage unavailable", "QuotaExceededError");
    });

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Dismiss import suggestion" }));
    });

    expect(screen.queryByTestId("landing-import-sessions")).not.toBeInTheDocument();
  });

  it("keeps the footer anchored to the composer when a harness notice appears", () => {
    useConversationsMock.mockReturnValue({ data: { pages: [{ data: [] }], pageParams: [] } });
    renderLanding();
    breakSelectedHarness("a2", "codex-native", "needs-auth");

    const composerSurface = screen.getByTestId("new-chat-landing-composer-surface");
    const footer = screen.getByTestId("new-chat-landing-left-controls");
    const notices = screen.getByTestId("new-chat-landing-notices");
    const warning = screen.getByTestId("new-chat-landing-harness-warning");
    expect(composerSurface).toContainElement(footer);
    expect(composerSurface).not.toContainElement(warning);
    expect(notices).toContainElement(warning);
    const importActions = screen.getByTestId("landing-import-sessions").parentElement;
    expect(importActions).toHaveClass("mt-5");
    expect(notices.nextElementSibling).toBe(importActions);
  });

  it("keeps the footer anchored to the composer when a create error appears", async () => {
    authenticatedFetchMock.mockResolvedValue({
      ok: false,
      status: 400,
      json: async () => ({ detail: "workspace already in use" }),
      text: async () => "workspace already in use",
    } as unknown as Response);
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip")).toHaveTextContent("repo"),
    );
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "start a session" },
    });
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    const error = await screen.findByTestId("new-chat-landing-error");
    const composerSurface = screen.getByTestId("new-chat-landing-composer-surface");
    const footer = screen.getByTestId("new-chat-landing-left-controls");
    const notices = screen.getByTestId("new-chat-landing-notices");
    expect(composerSurface).toContainElement(footer);
    expect(composerSurface).not.toContainElement(error);
    expect(notices).toContainElement(error);
  });

  it.each([
    ["Mozilla/5.0 (X11; Linux x86_64)", "This machine"],
    ["Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)", "This Mac"],
    ["unknown-browser", "machine-1"],
  ])("keeps compact controls accessibly named for %s", async (userAgent, label) => {
    vi.spyOn(navigator, "userAgent", "get").mockReturnValue(userAgent);
    renderLanding();

    const hostTrigger = screen.getByTestId("new-chat-landing-host-chip");
    const workspaceTrigger = screen.getByTestId("new-chat-landing-workspace-chip");
    expect(hostTrigger).toHaveAccessibleName(`Host: ${label}, Online`);
    expect(workspaceTrigger).toHaveAccessibleName("Working directory: /Users/corey/repo");
    expect(hostTrigger).not.toHaveAttribute("title");
    expect(within(hostTrigger).getByTestId("new-chat-landing-host-status")).toHaveClass(
      "bg-success",
    );
    expect(within(hostTrigger).getByTestId("new-chat-landing-host-icon")).toBeTruthy();
    expect(within(workspaceTrigger).getByText("repo")).toHaveClass("truncate");
    expect(screen.getByTestId("new-chat-landing-branch-chip")).toBeVisible();
    fireEvent.focus(hostTrigger);
    expect(await screen.findByTestId("new-chat-landing-host-tooltip")).toHaveTextContent(
      `Host: ${label}`,
    );
  });

  it("keeps placeholder worktrees from relabeling the selected directory", async () => {
    let worktreeResult = {
      data: [
        { path: "/Users/corey/legacy", branch: "main", is_main: true, detached: false },
        {
          path: "/Users/corey/repo",
          branch: "legacy-branch",
          is_main: false,
          detached: false,
        },
      ],
      isPlaceholderData: true,
    } as unknown as ReturnType<typeof useHostWorktrees>;
    useHostWorktreesMock.mockImplementation(() => worktreeResult);
    renderLanding();

    expect(screen.getByRole("status", { name: "Loading working directory" })).toBeVisible();
    expect(screen.queryByTestId("new-chat-landing-workspace-chip")).toBeNull();
    expect(screen.queryByText("legacy")).toBeNull();

    worktreeResult = {
      data: [
        {
          path: "/Users/corey/repo",
          branch: "main",
          is_main: true,
          detached: false,
        },
      ],
      isPlaceholderData: false,
    } as unknown as ReturnType<typeof useHostWorktrees>;
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "rerender with resolved worktrees" },
    });

    const workspaceTrigger = screen.getByTestId("new-chat-landing-workspace-chip");
    const worktreeTrigger = screen.getByTestId("new-chat-landing-branch-chip");
    await waitFor(() =>
      expect(worktreeTrigger).toHaveAccessibleName(
        "Create or select a worktree from main repository branch: main",
      ),
    );
    expect(workspaceTrigger).toHaveTextContent("repo");
    expect(workspaceTrigger).toHaveAccessibleName("Working directory: /Users/corey/repo");
  });

  it("dismisses sibling popovers and restores each trigger's focus on Escape", async () => {
    const user = userEvent.setup();
    renderLanding();
    const workspaceTrigger = screen.getByTestId("new-chat-landing-workspace-chip");
    const worktreeTrigger = screen.getByTestId("new-chat-landing-branch-chip");

    await user.hover(workspaceTrigger);
    expect(await screen.findByRole("tooltip", {}, { timeout: 3000 })).toHaveTextContent(
      "Working directory: /Users/corey/repo",
    );
    fireEvent.click(workspaceTrigger);
    expect(screen.getByTestId("new-chat-landing-workspace-open-folder")).toBeVisible();
    // An open popover hides its trigger's tooltip.
    expect(screen.queryByRole("tooltip")).toBeNull();

    fireEvent.click(worktreeTrigger);
    expect(await screen.findByTestId("new-chat-landing-branch-input")).toBeVisible();
    expect(screen.queryByRole("tooltip")).toBeNull();
    await waitFor(() =>
      expect(screen.queryByTestId("new-chat-landing-workspace-open-folder")).toBeNull(),
    );

    closeMenu();
    await waitFor(() => expect(screen.queryByTestId("new-chat-landing-branch-input")).toBeNull());
    expect(worktreeTrigger).toHaveFocus();
    // Focus handed back on close doesn't reopen the tooltip.
    expect(screen.queryByRole("tooltip")).toBeNull();

    fireEvent.click(worktreeTrigger);
    expect(await screen.findByTestId("new-chat-landing-branch-input")).toBeVisible();
    fireEvent.click(workspaceTrigger);
    expect(screen.getByTestId("new-chat-landing-workspace-open-folder")).toBeVisible();
    expect(screen.queryByRole("tooltip")).toBeNull();
    await waitFor(() => expect(screen.queryByTestId("new-chat-landing-branch-input")).toBeNull());

    closeMenu();
    await waitFor(() =>
      expect(screen.queryByTestId("new-chat-landing-workspace-open-folder")).toBeNull(),
    );
    expect(workspaceTrigger).toHaveFocus();
    expect(screen.queryByRole("tooltip")).toBeNull();

    fireEvent.click(worktreeTrigger);
    expect(await screen.findByTestId("new-chat-landing-branch-input")).toBeVisible();
    const hostTrigger = screen.getByTestId("new-chat-landing-host-chip");
    fireEvent.pointerDown(hostTrigger, { button: 0 });
    fireEvent.click(hostTrigger);
    expect(await screen.findByTestId("new-chat-landing-host-host_1")).toBeVisible();
    await waitFor(() => expect(screen.queryByTestId("new-chat-landing-branch-input")).toBeNull());
  });

  it("keeps the responsive sandbox repository trigger accessibly named", async () => {
    renderLanding({ managed_sandboxes_enabled: true });

    const contextBar = screen.getByTestId("new-chat-landing-workspace-controls");
    const repositoryTrigger = screen.getByTestId("new-chat-landing-repo-chip");
    expect(contextBar).toContainElement(repositoryTrigger);
    expect(repositoryTrigger).toHaveAccessibleName("Sandbox repositories: None selected");
    expect(within(repositoryTrigger).getByText("Repository")).toHaveAttribute(
      "data-workspace-collapse-label",
      "",
    );
    fireEvent.click(repositoryTrigger);
    // Paste a URL and add it — the chip's accessible name reflects the single
    // pick using the server's clone-dir naming.
    fireEvent.change(screen.getByTestId("new-chat-landing-repo-input"), {
      target: { value: "https://github.com/omnigent-ai/omnigent.git" },
    });
    fireEvent.click(screen.getByTestId("new-chat-landing-repo-add"));
    await screen.findByTestId("new-chat-landing-repo-row");
    expect(repositoryTrigger).toHaveAccessibleName("Sandbox repositories: omnigent");
  });

  it("names Claude and Codex model and effort details in the harness trigger", () => {
    renderLanding();

    const picker = screen.getByTestId("new-chat-landing-agent-select");
    expect(within(picker).getByTestId("new-chat-landing-agent-model-value")).toHaveTextContent(
      "Default",
    );
    expect(picker).toHaveAccessibleName("Claude Code, Model Default");

    selectAgent("a2");
    expect(picker).toHaveAccessibleName("Codex, Model GPT-5.5");
    expect(within(picker).getByTestId("new-chat-landing-agent-model-value")).toHaveTextContent(
      "GPT-5.5",
    );
  });

  it("shows Default and preserves Codex choices when no catalog row is marked default", () => {
    mockModelQueries((harness) =>
      harness === "codex-native"
        ? {
            ...CODEX_MODEL_OPTIONS_RESULT,
            data: CODEX_MODEL_OPTIONS_RESULT.data.map(
              ({ isDefault: _isDefault, ...model }) => model,
            ),
          }
        : CLAUDE_MODEL_OPTIONS_RESULT,
    );
    renderLanding();
    selectAgent("a2");

    const picker = screen.getByTestId("new-chat-landing-agent-select");
    expect(picker).toHaveAccessibleName("Codex, Model Default");
    expect(within(picker).getByTestId("new-chat-landing-agent-model-value")).toHaveTextContent(
      "Default",
    );
    expect(picker).not.toHaveTextContent("Models unavailable");

    openAgentModels("a2");
    expect(screen.getByTestId("new-chat-landing-agent-model-databricks-gpt-5-5")).toBeVisible();
    expect(screen.getByTestId("new-chat-landing-agent-model-databricks-gpt-5-6")).toBeVisible();
  });

  it("keeps a populated Codex catalog usable when a refresh reports an error", () => {
    mockModelQueries((harness) =>
      harness === "codex-native"
        ? {
            ...CODEX_MODEL_OPTIONS_RESULT,
            data: CODEX_MODEL_OPTIONS_RESULT.data.map(
              ({ isDefault: _isDefault, ...model }) => model,
            ),
            status: "error" as const,
            isError: true,
            isSuccess: false,
            error: new Error("catalog refresh failed"),
          }
        : CLAUDE_MODEL_OPTIONS_RESULT,
    );
    renderLanding();
    selectAgent("a2");

    const picker = screen.getByTestId("new-chat-landing-agent-select");
    expect(picker).toHaveAccessibleName("Codex, Model Default");
    expect(within(picker).getByTestId("new-chat-landing-agent-model-value")).toHaveTextContent(
      "Default",
    );
    expect(picker).not.toHaveTextContent("Models unavailable");
  });

  it("shows unavailable only for a truly empty Codex catalog", () => {
    useHostModelOptionsMock.mockReturnValue({
      data: [],
      isLoading: false,
      isError: false,
    } as unknown as ReturnType<typeof useHostModelOptions>);
    renderLanding();
    selectAgent("a2");

    const picker = screen.getByTestId("new-chat-landing-agent-select");
    expect(picker).toHaveAccessibleName("Codex, Model unavailable");
    expect(within(picker).getByTestId("new-chat-landing-agent-model-value")).toHaveTextContent(
      "Models unavailable",
    );
  });

  it.each([
    ["pending", "Loading models…", "Codex, Model Default"],
    ["unavailable", "Couldn't load models.", "Codex, Model unavailable"],
  ] as const)(
    "labels a host's %s catalog answer as loading or unavailable",
    (status, message, accessibleName) => {
      mockModelQueries((harness) =>
        harness === "codex-native"
          ? {
              ...SUCCESS_QUERY_STATE,
              status: "error" as const,
              isError: true,
              isSuccess: false,
              data: undefined,
              error: new HostModelCatalogUnavailable(message, status, null, 5_000),
            }
          : CLAUDE_MODEL_OPTIONS_RESULT,
      );
      renderLanding();
      selectAgent("a2");

      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(
        accessibleName,
      );
    },
  );

  it("keeps Default launchable while Try again's check is running", async () => {
    const claudeAnswer = (status: "unavailable" | "pending", message: string) => ({
      ...SUCCESS_QUERY_STATE,
      status: "error" as const,
      isError: true as const,
      isSuccess: false as const,
      data: undefined,
      error: new HostModelCatalogUnavailable(message, status, "probe_timeout", 5_000),
    });
    mockModelQueries((harness) =>
      harness === "claude-native"
        ? claudeAnswer("unavailable", "Couldn't load models.")
        : CLAUDE_MODEL_OPTIONS_RESULT,
    );
    const { rerenderWith } = renderLanding();
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), { target: { value: "hi" } });
    expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled();

    // Try again: the host is checking once more.
    mockModelQueries((harness) =>
      harness === "claude-native"
        ? claudeAnswer("pending", "Loading models…")
        : CLAUDE_MODEL_OPTIONS_RESULT,
    );
    rerenderWith({});
    const { body } = await submitAndReadBody();
    expect(body.agent_id).toBe("a1");
    expect(body.model_override).toBeUndefined();
  });

  it.each([504, 502])(
    "reads the short failure with Try again when an older host's lookup returns %i",
    async (status) => {
      const detail = "host 'host_1' did not resolve model options within 15s";
      mockModelQueries((harness) =>
        harness === "claude-native"
          ? {
              ...SUCCESS_QUERY_STATE,
              data: undefined,
              status: "error" as const,
              isError: true,
              isSuccess: false,
              error: new ApiError(detail, status, null),
            }
          : CODEX_MODEL_OPTIONS_RESULT,
      );
      renderLanding();
      fireEvent.keyDown(window, { code: "KeyM", ctrlKey: true, shiftKey: true });

      const reason = await screen.findByTestId("new-chat-model-catalog-reason");
      expect(reason).toHaveTextContent("Couldn't load models.");
      expect(reason).not.toHaveTextContent(detail);
      expect(within(reason).getByTestId("new-chat-model-check-retry")).toBeVisible();
    },
  );

  it("keeps effort details in the aria-label when a model query fails", () => {
    localStorage.setItem(
      HARNESS_OPTIONS_KEY,
      JSON.stringify({ "claude-native": { effort: "high" } }),
    );
    const failedClaudeModels = {
      ...SUCCESS_QUERY_STATE,
      data: [] as NonNullable<ReturnType<typeof useHostModelOptions>["data"]>,
      status: "error" as const,
      isError: true,
      isSuccess: false,
      error: new Error("catalog unavailable"),
    } as const;
    mockModelQueries((harness) =>
      harness === "claude-native" ? failedClaudeModels : CODEX_MODEL_OPTIONS_RESULT,
    );
    renderLanding();

    const picker = screen.getByTestId("new-chat-landing-agent-select");
    expect(within(picker).getByTestId("new-chat-landing-agent-model-value")).toHaveTextContent(
      "Models unavailable",
    );
    expect(within(picker).getByTestId("new-chat-landing-agent-effort-value")).toHaveTextContent(
      "High",
    );
    expect(picker).toHaveAccessibleName("Claude Code, Model unavailable, Effort High");
  });

  it("names the Pi default model in the harness trigger from the host catalog", () => {
    mockAgents([
      ...DEFAULT_LANDING_AGENTS,
      testAgent("a4", "pi-native-ui", { display_name: "Pi", harness: "pi-native" }),
    ]);
    mockModelQueries((harness) =>
      harness === "pi-native"
        ? {
            ...SUCCESS_QUERY_STATE,
            data: [
              {
                id: "omnigent/system.ai.claude-opus-5",
                model: "omnigent/system.ai.claude-opus-5",
                displayName: "system.ai.claude-opus-5",
                isDefault: false,
              },
              {
                id: "omnigent-openai/system.ai.gpt-5-5-pro",
                model: "omnigent-openai/system.ai.gpt-5-5-pro",
                displayName: "system.ai.gpt-5-5-pro",
                isDefault: true,
              },
            ],
          }
        : CLAUDE_MODEL_OPTIONS_RESULT,
    );
    renderLanding();
    selectUnconfiguredAgent("a4");

    const picker = screen.getByTestId("new-chat-landing-agent-select");
    expect(picker).toHaveAccessibleName("Pi, Model gpt-5-5-pro");
    expect(within(picker).getByTestId("new-chat-landing-agent-model-value")).toHaveTextContent(
      "gpt-5-5-pro",
    );
    expect(picker).not.toHaveTextContent("Models unavailable");
  });

  it.each([false, true])(
    "resumes typing on the first outside click with harness config open=%s",
    async (configOpen) => {
      const user = userEvent.setup();
      renderLanding();
      const picker = screen.getByTestId("new-chat-landing-agent-select");
      const draft = screen.getByTestId("new-chat-landing-input");
      await user.click(picker);
      if (configOpen) await user.click(screen.getByTestId("new-chat-landing-agent-config-a2"));
      expect(screen.getAllByRole("menu")).toHaveLength(configOpen ? 2 : 1);
      await user.click(draft);
      await waitFor(() => expect(screen.queryByRole("menu")).not.toBeInTheDocument());
      expect(draft).toHaveFocus();
      await user.keyboard("continue typing");
      expect(draft).toHaveValue("continue typing");

      await user.click(picker);
      await user.click(screen.getByTestId("new-chat-landing-host-chip"));
      expect(screen.getByTestId("new-chat-landing-host-host_1")).toBeVisible();
      expect(screen.queryByTestId("new-chat-landing-agent-a1")).not.toBeInTheDocument();
    },
  );

  it("opens harness configuration beside the list and keeps both menus visible", () => {
    renderLanding();
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    const menu = screen.getByRole("menu");
    const harness = screen.getByTestId("new-chat-landing-agent-a2");
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-config-a2"));

    expect(screen.getAllByRole("menu")).toHaveLength(2);
    expect(menu).toContainElement(harness);
    expect(harness).toHaveAttribute("data-state", "open");
    expect(harness).toContainElement(screen.getByTestId("new-chat-landing-agent-config-a2"));
    const model = screen.getByRole("menuitemcheckbox", { name: "GPT-5.6" });
    fireEvent.pointerMove(model, { pointerType: "mouse" });
    fireEvent.click(model);
    expect(screen.getByTestId("new-chat-landing-agent-model-value")).toHaveTextContent("GPT-5.6");
    expect(screen.getAllByRole("menu")).toHaveLength(2);
    fireEvent.keyDown(model, { key: "ArrowLeft" });
    expect(screen.queryByTestId("new-chat-landing-agent-models")).not.toBeInTheDocument();
    expect(screen.getByRole("menu")).toBe(menu);
    expect(harness).toHaveFocus();
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-config-a2"));
    expect(screen.getAllByRole("menu")).toHaveLength(2);
  });

  it("keeps clicked configuration open when pointer travel focuses the parent menu", () => {
    renderLanding();
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    const parent = screen.getByRole("menu");
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-config-a2"));
    fireEvent.focus(parent);
    expect(screen.getAllByRole("menu")).toHaveLength(2);
    expect(screen.getByRole("menuitemcheckbox", { name: "GPT-5.6" })).toBeVisible();
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-config-a1"));
    expect(screen.getAllByRole("menu")).toHaveLength(2);
    expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(
      /^Claude Code/,
    );
  });

  it("does not switch harnesses on hover and opens adjacent settings from the keyboard", async () => {
    renderLanding();
    const picker = screen.getByTestId("new-chat-landing-agent-select");
    fireEvent.keyDown(picker, { key: "ArrowDown" });
    const codex = screen.getByTestId("new-chat-landing-agent-a2");
    fireEvent.pointerMove(codex, { pointerType: "mouse" });
    expect(screen.getAllByRole("menu")).toHaveLength(1);
    expect(picker).toHaveAccessibleName(/^Claude Code/);
    fireEvent.keyDown(codex, { key: "ArrowRight" });
    expect(screen.getAllByRole("menu")).toHaveLength(2);
    expect(picker).toHaveAccessibleName(/^Codex/);
    expect(screen.getByRole("menuitemcheckbox", { name: "GPT-5.6" })).toBeVisible();
    fireEvent.keyDown(screen.getByRole("menuitemcheckbox", { name: "GPT-5.6" }), {
      key: "Escape",
    });
    expect(screen.queryByRole("menu")).not.toBeInTheDocument();
    await waitFor(() => expect(picker).toHaveFocus());
  });

  it("names the default Codex model once and preserves default-following selection", async () => {
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    renderLanding();
    selectAgent("a2");
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-config-a2"));

    const models = within(screen.getByTestId("new-chat-landing-agent-models"));
    expect(models.queryByText("Default")).not.toBeInTheDocument();
    expect(models.getAllByText("GPT-5.5")).toHaveLength(1);
    const defaultModel = models.getByRole("menuitemcheckbox", { name: "GPT-5.5" });
    expect(defaultModel).toHaveAttribute("aria-checked", "true");

    fireEvent.click(models.getByRole("menuitemcheckbox", { name: "GPT-5.6" }));
    expect(defaultModel).toHaveAttribute("aria-checked", "false");
    fireEvent.click(defaultModel);
    expect(defaultModel).toHaveAttribute("aria-checked", "true");
    closeMenu();
    const { body } = await submitAndReadBody();
    expect(body.agent_id).toBe("a2");
    expect(body.model_override).toBeUndefined();
  });

  it("names Pi model and thinking-level details in the harness trigger", () => {
    mockAgents([testAgent("a_pi", "pi-native-ui", { display_name: "Pi", harness: "pi-native" })]);
    renderLanding();

    expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(
      "Pi, Model Default",
    );
  });

  it("names Smart Routing model and effort semantics in the harness trigger", () => {
    renderLanding({ smart_routing_enabled: true });
    openAgentModels("a1");
    pickPrimaryOption("model", "Smart Routing");
    closePrimaryPicker();

    expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(
      "Claude Code, Model Smart Routing, Effort —",
    );
  });

  it("preserves the typed message and attachments when the landing screen unmounts and remounts", () => {
    // Navigating into an existing session and back unmounts the landing
    // screen; the draft is stashed at module scope so the half-composed
    // message and its attachments survive the round-trip instead of being
    // discarded.
    const first = renderLanding();
    const box = screen.getByTestId("new-chat-landing-input") as HTMLTextAreaElement;
    fireEvent.change(box, { target: { value: "half-typed thought" } });
    const file = new File(["data"], "diagram.png", { type: "image/png" });
    fireEvent.change(screen.getByTestId("new-chat-landing-file-input"), {
      target: { files: [file] },
    });
    expect(screen.getByAltText("diagram.png")).toBeTruthy();
    first.unmount();

    renderLanding();
    expect((screen.getByTestId("new-chat-landing-input") as HTMLTextAreaElement).value).toBe(
      "half-typed thought",
    );
    // The attachment thumbnail re-renders from the restored draft.
    expect(screen.getByAltText("diagram.png")).toBeTruthy();
  });

  it("hands the draft back when a create the user walked away from is rejected", async () => {
    // A submitted draft is dropped on unmount — it belongs to the session
    // being created. But a create the server rejects makes no session, so
    // the message is the user's again and must survive the round-trip
    // instead of vanishing with the failed attempt.
    let rejectCreate: (() => void) | null = null;
    authenticatedFetchMock.mockImplementation(
      () =>
        new Promise((resolve) => {
          rejectCreate = () =>
            resolve({
              ok: false,
              status: 400,
              json: async () => ({ detail: "workspace already in use" }),
              text: async () => "workspace already in use",
            } as unknown as Response);
        }),
    );
    const first = renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "rebuild the parser" },
    });
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await waitFor(() => expect(rejectCreate).not.toBeNull());

    // The user gives up waiting and opens another session, then the create
    // comes back rejected.
    first.unmount();
    await act(async () => {
      rejectCreate!();
    });

    renderLanding();
    expect((screen.getByTestId("new-chat-landing-input") as HTMLTextAreaElement).value).toBe(
      "rebuild the parser",
    );
  });

  it("enables submit only once a message, host, agent and valid workspace are set", async () => {
    renderLanding();
    const submit = screen.getByTestId("new-chat-landing-submit") as HTMLButtonElement;
    // Host (auto-selected) + agent (default) + workspace (seeded from the
    // recent) are all present, but with no message there's no task → disabled.
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );
    expect(submit.disabled).toBe(true);
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "   " },
    });
    // Whitespace-only is still empty after trim — button stays disabled.
    expect(submit.disabled).toBe(true);
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "inspect the repo" },
    });
    // Real text + the other gates satisfied → enabled. If canSubmit regressed
    // (e.g. dropped the workspace gate), the blank cases above would have
    // enabled too.
    expect(submit.disabled).toBe(false);
  });

  it("starts the session while the host's worktree discovery is still pending", async () => {
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    useHostWorktreesMock.mockReturnValue({
      ...PENDING_QUERY_STATE,
      data: undefined,
    } as ReturnType<typeof useHostWorktrees>);
    renderLanding();
    // The directory control keeps reporting the pending discovery.
    expect(await screen.findByRole("status", { name: "Loading working directory" })).toBeVisible();
    const submit = screen.getByTestId("new-chat-landing-submit");
    fireEvent.pointerMove(submit.parentElement!, { pointerType: "mouse" });
    expect(await screen.findByRole("tooltip")).toHaveTextContent("Enter a message to get started");

    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "set up the project" },
    });
    expect(submit).toBeEnabled();
    fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));

    await waitFor(() => expect(authenticatedFetchMock).toHaveBeenCalledTimes(1));
    const [, init] = authenticatedFetchMock.mock.calls[0];
    const body = JSON.parse((init as RequestInit).body as string) as {
      host_id?: string;
      workspace?: string;
      git?: unknown;
    };
    expect(body.host_id).toBe("host_1");
    expect(body.workspace).toBe("/Users/corey/repo");
    expect(body).not.toHaveProperty("git");
  });

  it("waits for worktree discovery when the always-use-worktree default needs it", async () => {
    localStorage.setItem("omnigent:always-use-worktree", "true");
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    let discovered = false;
    useHostWorktreesMock.mockImplementation((_host, path) => {
      if (path === null) return DISABLED_QUERY_RESULT as ReturnType<typeof useHostWorktrees>;
      if (!discovered) {
        return { ...PENDING_QUERY_STATE, data: undefined } as ReturnType<typeof useHostWorktrees>;
      }
      return {
        ...SUCCESS_QUERY_STATE,
        data: [{ path, branch: "main", is_main: true, detached: false }],
      } as ReturnType<typeof useHostWorktrees>;
    });
    renderLanding();
    const input = screen.getByTestId("new-chat-landing-input");
    fireEvent.change(input, { target: { value: "set up the project" } });
    const submit = screen.getByTestId("new-chat-landing-submit");
    // The seeded branch needs the discovery result, so the start waits for it.
    expect(submit).toBeDisabled();
    fireEvent.pointerMove(submit.parentElement!, { pointerType: "mouse" });
    expect(await screen.findByRole("tooltip")).toHaveTextContent("Loading session configuration");

    discovered = true;
    fireEvent.change(input, { target: { value: "set up the project in a worktree" } });
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-branch-chip")).toHaveTextContent(
        /^worktree-[0-9a-f]{8}$/,
      ),
    );
    expect(submit).toBeEnabled();
    fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));

    await waitFor(() => expect(authenticatedFetchMock).toHaveBeenCalledTimes(1));
    const [, init] = authenticatedFetchMock.mock.calls[0];
    const body = JSON.parse((init as RequestInit).body as string) as {
      git?: { branch_name: string };
    };
    expect(body.git?.branch_name).toMatch(/^worktree-[0-9a-f]{8}$/);
  });

  it("keeps the disabled reason tooltip on the new-chat submit button", async () => {
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );
    const submit = screen.getByTestId("new-chat-landing-submit");

    fireEvent.pointerMove(submit.parentElement!, { pointerType: "mouse" });

    expect(await screen.findByRole("tooltip")).toHaveTextContent("Enter a message to get started");
  });

  it.each(["message", "attachment"] as const)(
    "keeps the missing-directory tooltip readable for a %s draft until dismissed or resolved",
    async (draftKind) => {
      const user = userEvent.setup();
      localStorage.removeItem(RECENT_KEY);
      useHostFilesystemMock.mockReturnValue({
        ...SUCCESS_QUERY_STATE,
        data: { entries: [], truncated: false },
      } as unknown as ReturnType<typeof useHostFilesystem>);
      renderLanding();
      const input = screen.getByTestId("new-chat-landing-input");
      if (draftKind === "message") {
        fireEvent.change(input, { target: { value: "inspect the repo" } });
      } else {
        fireEvent.change(screen.getByTestId("new-chat-landing-file-input"), {
          target: { files: [new File(["notes"], "notes.txt", { type: "text/plain" })] },
        });
      }
      const reason = "Please choose a host and working directory";
      expect(screen.queryByText(reason)).not.toBeInTheDocument();
      const submit = screen.getByTestId("new-chat-landing-submit");
      const trigger = submit.parentElement!;
      expect(submit).toBeDisabled();
      await user.hover(trigger);
      expect(await screen.findByRole("tooltip")).toHaveTextContent(reason);
      fireEvent.pointerDown(trigger, { pointerType: "mouse", button: 0 });
      fireEvent.click(trigger);
      expect(screen.getByRole("tooltip")).toBeVisible();
      await user.unhover(trigger);
      expect(screen.getByRole("tooltip")).toBeVisible();
      await user.click(input);
      await waitFor(() => expect(screen.queryByRole("tooltip")).not.toBeInTheDocument());

      expect(trigger).toHaveAttribute("role", "group");
      expect(trigger).toHaveAttribute("aria-disabled", "true");
      expect(trigger).toHaveAttribute("tabindex", "0");
      act(() => trigger.focus());
      expect(await screen.findByRole("tooltip")).toHaveTextContent(reason);
      await user.keyboard("{Escape}");
      await waitFor(() => expect(screen.queryByRole("tooltip")).not.toBeInTheDocument());

      await user.click(input);
      await user.keyboard("{Enter}");
      expect(await screen.findByRole("tooltip")).toHaveTextContent(reason);
      fireEvent.pointerLeave(trigger, { pointerType: "mouse" });
      expect(screen.getByRole("tooltip")).toBeVisible();
      expect(authenticatedFetchMock).not.toHaveBeenCalled();

      fireEvent.click(screen.getByTestId("new-chat-landing-workspace-chip"));
      fireEvent.click(screen.getByTestId("new-chat-landing-workspace-open-folder"));
      const pathInput = screen.getByTestId("workspace-picker-path-input");
      fireEvent.change(pathInput, { target: { value: "/work/repo" } });
      fireEvent.keyDown(pathInput, { key: "Enter" });
      fireEvent.click(screen.getByTestId("workspace-picker-select"));
      await waitFor(() => expect(submit).toBeEnabled());
      expect(screen.queryByText(reason)).not.toBeInTheDocument();
      expect(trigger).toHaveAttribute("tabindex", "-1");
      expect(trigger).not.toHaveAttribute("aria-disabled");
    },
  );

  it.each(["{Enter}", "[Space]"])(
    "pins the explanation with %s on the wrapper and hands focus to Start when ready",
    async (key) => {
      const user = userEvent.setup();
      renderLanding();
      await waitFor(() =>
        expect(screen.getByTestId("new-chat-landing-workspace-chip")).toHaveTextContent("repo"),
      );
      const submit = screen.getByTestId("new-chat-landing-submit");
      const trigger = submit.parentElement!;
      act(() => trigger.focus());
      await user.keyboard("{Escape}");
      await waitFor(() => expect(screen.queryByRole("tooltip")).not.toBeInTheDocument());
      await user.keyboard(key);
      expect(await screen.findByRole("tooltip")).toHaveTextContent(
        "Enter a message to get started",
      );
      expect(trigger).toHaveFocus();
      expect(authenticatedFetchMock).not.toHaveBeenCalled();

      fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
        target: { value: "inspect the repo" },
      });
      expect(submit).toBeEnabled();
      expect(submit).toHaveFocus();
      expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();
    },
  );

  it("shows the default shortcut in the new-chat submit tooltip", async () => {
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "inspect the repo" },
    });
    const submit = screen.getByTestId("new-chat-landing-submit");

    fireEvent.pointerMove(submit.parentElement!, { pointerType: "mouse" });
    const tooltip = await screen.findByRole("tooltip");

    expect(within(tooltip).getByText("Start session")).toBeInTheDocument();
    expect(tooltipKeys(tooltip)).toEqual(["↵"]);
  });

  it("keeps submit disabled when no agents exist", () => {
    mockAgents([]);
    renderLanding();
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "do something" },
    });
    // No agent to bind the session to → submit stays disabled despite text.
    expect((screen.getByTestId("new-chat-landing-submit") as HTMLButtonElement).disabled).toBe(
      true,
    );
    expect(screen.getByText("No agents")).toBeTruthy();
  });

  it("draws Genie's gradient mark in its picker row and its composer chip", () => {
    mockAgents([
      ...DEFAULT_LANDING_AGENTS,
      testAgent("g1", "genie", { display_name: "Genie", harness: "genie" }),
    ]);
    localStorage.setItem(LAST_AGENT_KEY, "g1");
    renderLanding();
    expect(screen.getByTestId("new-chat-landing-agent-icon").querySelector("img")).toHaveAttribute(
      "src",
      genieCodeLogo,
    );

    // The remembered Genie shows inline next to Claude Code and Codex, which draw in color.
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    const row = screen.getByTestId("new-chat-landing-agent-g1");
    expect(row.querySelector(`img[src="${genieCodeLogo}"]`)).toBeTruthy();
  });

  it("sends the Genie mode the picker shows when a Default start runs Genie", async () => {
    mockHosts([host("online")]);
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    mockAgents([
      ...DEFAULT_LANDING_AGENTS,
      testAgent("d1", "default-agent", { display_name: "Default" }),
    ]);
    localStorage.setItem(LAST_AGENT_KEY, "d1");
    writeLastHarness("d1", "genie");
    renderLanding();
    expect(screen.getByTestId("new-chat-landing-permission-chip")).toHaveAccessibleName(
      "Permission mode: Full Access",
    );

    const { body } = await submitAndReadBody();
    expect(body.permission_mode).toBeUndefined();
    expect(body.terminal_launch_args).toBeUndefined();
  });

  it.each([
    ["ready", "full-access", "ask-for-approval", "Full Access"],
    // The draft restores before the agent list loads, so its harness isn't known yet.
    ["still loading", "ask-for-approval", "full-access", "Ask for approval"],
  ])(
    "keeps the Genie mode a restored draft was written with over the remembered one (agents %s)",
    async (agentsState, drafted, remembered, label) => {
      mockHosts([host("online")]);
      authenticatedFetchMock.mockResolvedValue({
        ok: true,
        json: async () => ({ id: "conv_new" }),
      } as unknown as Response);
      const agents = [
        ...DEFAULT_LANDING_AGENTS,
        testAgent("g1", "genie", { display_name: "Genie", harness: "genie" }),
      ];
      mockAgents(agentsState === "ready" ? agents : undefined);
      localStorage.setItem(LAST_AGENT_KEY, "g1");
      writeHarnessOption("genie", { mode: remembered });
      landingDrafts.set(null, {
        draft: {
          project: "",
          message: "",
          pickedAgentId: "g1",
          approvalMode: drafted,
          mcpRegistryServices: [],
        },
        revision: 0,
      } as unknown as ReturnType<typeof landingDrafts.get> & object);
      const view = renderLanding();
      if (agentsState !== "ready") {
        mockAgents(agents);
        view.rerenderWith({ session_create_permission_modes: true });
      }
      expect(screen.getByTestId("new-chat-landing-permission-chip")).toHaveAccessibleName(
        `Permission mode: ${label}`,
      );

      const { body } = await submitAndReadBody();
      expect(body.permission_mode).toBe(drafted === "full-access" ? undefined : drafted);
      expect(body.terminal_launch_args).toBeUndefined();
    },
  );

  it("seeds the remembered Genie mode when a restored Codex draft switches to Genie", () => {
    mockHosts([host("online")]);
    mockAgents([
      ...DEFAULT_LANDING_AGENTS,
      testAgent("g1", "genie", { display_name: "Genie", harness: "genie" }),
    ]);
    localStorage.setItem(LAST_AGENT_KEY, "a2");
    writeHarnessOption("genie", { mode: "approve-for-me" });
    // Codex shares Genie's mode values, so this draft must not stand in for a Genie one.
    landingDrafts.set(null, {
      draft: {
        project: "",
        message: "",
        pickedAgentId: "a2",
        approvalMode: "full-access",
        mcpRegistryServices: [],
      },
      revision: 0,
    } as unknown as ReturnType<typeof landingDrafts.get> & object);
    try {
      renderLanding();
      selectUnconfiguredAgent("g1");
      expect(screen.getByTestId("new-chat-landing-permission-chip")).toHaveAccessibleName(
        "Permission mode: Approve for me",
      );
    } finally {
      landingDrafts.delete(null);
    }
  });

  it("remembers the Genie mode a start launched with, even one from a restored draft", async () => {
    mockHosts([host("online")]);
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    mockAgents([
      ...DEFAULT_LANDING_AGENTS,
      testAgent("g1", "genie", { display_name: "Genie", harness: "genie" }),
    ]);
    localStorage.setItem(LAST_AGENT_KEY, "g1");
    writeHarnessOption("genie", { mode: "full-access" });
    landingDrafts.set(null, {
      draft: {
        project: "",
        message: "",
        pickedAgentId: "g1",
        approvalMode: "ask-for-approval",
        mcpRegistryServices: [],
      },
      revision: 0,
    } as unknown as ReturnType<typeof landingDrafts.get> & object);
    renderLanding({ session_create_permission_modes: true });

    await submitAndReadBody();
    expect(readHarnessOptions("genie").mode).toBe("ask-for-approval");
  });

  it.each([
    ["Ask for approval", "ask-for-approval"],
    ["Approve for me", "approve-for-me"],
    ["Full Access", "full-access"],
  ])("sends Genie %s through the typed create field", async (_label, mode) => {
    mockAgents([...DEFAULT_LANDING_AGENTS, testAgent("g1", "genie", { harness: "genie" })]);
    localStorage.setItem(LAST_AGENT_KEY, "g1");
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as Response);
    renderLanding({ session_create_permission_modes: true });
    pickPermissionOption(mode);
    const { body } = await submitAndReadBody();
    expect(body.permission_mode).toBe(mode === "full-access" ? undefined : mode);
    expect(body.terminal_launch_args).toBeUndefined();
  });

  it("includes the typed Genie mode in multipart initial-input metadata", async () => {
    mockAgents([...DEFAULT_LANDING_AGENTS, testAgent("g1", "genie", { harness: "genie" })]);
    localStorage.setItem(LAST_AGENT_KEY, "g1");
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as Response);
    renderLanding({
      managed_sandboxes_enabled: true,
      durable_initial_input: true,
      session_create_permission_modes: true,
    });
    pickPermissionOption("approve-for-me");
    const file = new File(["context"], "context.txt", { type: "text/plain" });
    fireEvent.change(screen.getByTestId("new-chat-landing-file-input"), {
      target: { files: [file] },
    });
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "ship it" },
    });
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await waitFor(() =>
      expect(authenticatedFetchMock.mock.calls.some(([url]) => url === "/v1/sessions")).toBe(true),
    );
    const [, init] = authenticatedFetchMock.mock.calls.find(([url]) => url === "/v1/sessions")!;
    const form = (init as RequestInit).body as FormData;
    expect(form.getAll("initial_files")).toEqual([file]);
    const metadata = JSON.parse(form.get("metadata") as string);
    expect(metadata.permission_mode).toBe("approve-for-me");
    expect(metadata).not.toHaveProperty("terminal_launch_args");
  });

  it("keeps a Genie asking pick when switching hosts", async () => {
    mockHosts([host("online", 1), host("online", 2)]);
    localStorage.setItem(
      RECENT_KEY,
      JSON.stringify({ host_1: ["/work/repo"], host_2: ["/work/repo"] }),
    );
    mockAgents([...DEFAULT_LANDING_AGENTS, testAgent("g1", "genie", { harness: "genie" })]);
    localStorage.setItem(LAST_AGENT_KEY, "g1");
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as Response);
    renderLanding({ session_create_permission_modes: true });
    pickPermissionOption("ask-for-approval");
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-host-host_2"));
    expect(screen.getByTestId("new-chat-landing-permission-chip")).toHaveAccessibleName(
      "Permission mode: Ask for approval",
    );
    const { body } = await submitAndReadBody();
    expect(body.host_id).toBe("host_2");
    expect(body.permission_mode).toBe("ask-for-approval");
    expect(body.terminal_launch_args).toBeUndefined();
  });

  it("orders native built-ins together in the agent picker", () => {
    mockAgents([
      testAgent("a_pi", "pi-native-ui", { display_name: "Pi", harness: "pi-native" }),
      testAgent("a_kiro", "kiro-native-ui", { display_name: "Kiro", harness: "kiro-native" }),
      testAgent("a_cursor", "cursor-native-ui", {
        display_name: "Cursor",
        harness: "cursor-native",
      }),
      testAgent("a_codex", "codex-native-ui", { display_name: "Codex", harness: "codex-native" }),
      testAgent("a_claude", "claude-native-ui", {
        display_name: "Claude Code",
        harness: "claude-native",
      }),
      testAgent("a_polly", "polly", { display_name: "Polly", harness: "claude-sdk" }),
    ]);
    renderLanding();
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    const claude = screen.getByTestId("new-chat-landing-agent-a_claude");
    const cursor = screen.getByTestId("new-chat-landing-agent-a_cursor");
    const codex = screen.getByTestId("new-chat-landing-agent-a_codex");
    const polly = screen.getByTestId("new-chat-landing-agent-a_polly");
    expect(claude.compareDocumentPosition(cursor) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(cursor.compareDocumentPosition(codex) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    const claudeIconSource = decodeURIComponent(
      claude.querySelector("img")?.getAttribute("src") ?? "",
    );
    expect(claudeIconSource).toContain("M20.998 10.949H24v3.102");
    expect(claudeIconSource).toContain("fill-rule='evenodd'");
    expect(claude.querySelector("img")).not.toHaveClass("dark:invert");
    expect(cursor.querySelector("img")).toHaveClass("size-4", "dark:invert");
    expect(decodeURIComponent(codex.querySelector("img")?.getAttribute("src") ?? "")).toContain(
      "#B1A7FF",
    );
    expect(codex.compareDocumentPosition(polly) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    for (const id of ["a_pi", "a_kiro"]) {
      expect(screen.queryByTestId(`new-chat-landing-agent-${id}`)).toBeNull();
    }
    fireEvent.click(screen.getByTestId("new-chat-landing-harness-more"));
    const morePi = screen.getByTestId("new-chat-landing-agent-a_pi");
    const moreKiro = screen.getByTestId("new-chat-landing-agent-a_kiro");
    expect(morePi.querySelector("img")).toHaveClass("size-4", "dark:invert");
    expect(
      morePi.compareDocumentPosition(moreKiro) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it("promotes the selected secondary harness on reopen without interrupting configuration", () => {
    mockAgents([
      testAgent("a_claude", "claude-native-ui", {
        display_name: "Claude Code",
        harness: "claude-native",
      }),
      testAgent("a_pi", "pi-native-ui", { display_name: "Pi", harness: "pi-native" }),
    ]);
    renderLanding();
    const picker = screen.getByTestId("new-chat-landing-agent-select");
    fireEvent.pointerDown(picker, { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-harness-more"));
    const pi = screen.getByTestId("new-chat-landing-agent-a_pi");
    const otherMenu = pi.closest('[role="menu"]');
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-config-a_pi"));
    expect(pi).toHaveAttribute("data-active", "true");
    expect(otherMenu).toContainElement(pi);
    expect(screen.getByTestId("new-chat-landing-agent-models")).toBeVisible();
    closeMenu();

    fireEvent.pointerDown(picker, { button: 0 });
    const promotedPi = screen.getByTestId("new-chat-landing-agent-a_pi");
    expect(screen.getByRole("menu")).toContainElement(promotedPi);
    expect(promotedPi).toHaveAttribute("data-active", "true");
    expect(screen.queryByTestId("new-chat-landing-harness-more")).toBeNull();
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-config-a_pi"));
    expect(screen.getByTestId("new-chat-landing-agent-models")).toBeVisible();
    closeMenu();

    selectAgent("a_claude");
    fireEvent.pointerDown(picker, { button: 0 });
    expect(screen.queryByTestId("new-chat-landing-agent-a_pi")).toBeNull();
    fireEvent.click(screen.getByTestId("new-chat-landing-harness-more"));
    expect(screen.getByTestId("new-chat-landing-agent-a_pi")).not.toHaveAttribute("data-active");
  });

  // claude-native (a1, fully supported) plus cursor-native (a_cursor, not) so
  // the preference has a "More" row to act on: the host below reports
  // cursor-native as unconfigured on this machine.
  function mockHostWithHarnessReadiness() {
    mockAgents([
      testAgent("a1", "claude-native-ui", {
        display_name: "Claude Code",
        harness: "claude-native",
      }),
      testAgent("a_cursor", "cursor-native-ui", {
        display_name: "Cursor",
        harness: "cursor-native",
      }),
    ]);
    mockHosts([
      {
        ...host("online"),
        configured_harnesses: { "claude-native": true, "cursor-native": false },
      } as Host,
    ]);
  }

  it("demotes unconfigured primary harnesses to the Other submenu when hiding is off", () => {
    mockHostWithHarnessReadiness();
    renderLanding();
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    expect(screen.getByTestId("new-chat-landing-agent-a1")).toBeTruthy();
    // Unconfigured primaries leave the inline list but stay discoverable.
    expect(screen.queryByTestId("new-chat-landing-agent-a_cursor")).toBeNull();
    fireEvent.click(screen.getByTestId("new-chat-landing-harness-more"));
    expect(screen.getByTestId("new-chat-landing-agent-a_cursor")).toBeTruthy();
  });

  it("hides harnesses unconfigured on the selected host when the preference is on", () => {
    // Preference on → cursor-native (unconfigured on host_1) drops out of the
    // picker entirely, taking the now-empty "More" trigger with it, while
    // claude-native (configured, fully supported) stays inline.
    writeHideUnconfiguredHarnesses(true);
    mockHostWithHarnessReadiness();
    renderLanding();
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    expect(screen.getByTestId("new-chat-landing-agent-a1")).toBeTruthy();
    expect(screen.queryByTestId("new-chat-landing-agent-a_cursor")).toBeNull();
    expect(screen.queryByTestId("new-chat-landing-harness-more")).toBeNull();
  });

  it("demotes primary harnesses that need setup on the host to the Other submenu", () => {
    // Readiness gates the primary list: an unconfigured Codex demotes to
    // "Other..." (still badged) instead of leading inline.
    mockHosts([
      {
        ...host("online"),
        configured_harnesses: { "claude-native": true, "codex-native": false },
      } as Host,
    ]);
    renderLanding();
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    expect(screen.getByTestId("new-chat-landing-agent-a1")).toBeTruthy();
    expect(screen.queryByTestId("new-chat-landing-agent-a2")).toBeNull();
    fireEvent.click(screen.getByTestId("new-chat-landing-harness-more"));
    expect(screen.getByTestId("new-chat-landing-agent-a2")).toBeTruthy();
  });

  it("falls back from an unavailable remembered native harness to the first ready harness", () => {
    localStorage.setItem(LAST_AGENT_KEY, "a1");
    mockHosts([
      {
        ...host("online"),
        configured_harnesses: { "claude-native": false, "codex-native": true },
      } as Host,
    ]);

    renderLanding();

    expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(
      "Codex, Model GPT-5.5",
    );
    expect(screen.getByTestId("new-chat-landing-harness-fallback")).toHaveTextContent(
      "Setup required. Using Codex instead",
    );
  });

  // Polly is a bundle agent whose brain harness (claude-sdk) is overridable, so
  // its Edit submenu lists every brain harness — each badged when unconfigured.
  function mockPollyWithBrainReadiness() {
    mockHosts([
      {
        ...host("online"),
        configured_harnesses: {
          "claude-sdk": true,
          codex: "binary-missing",
          cursor: false,
          pi: false,
          antigravity: true,
          copilot: false,
        },
      } as Host,
    ]);
    mockAgents([testAgent("a_polly", "polly", { display_name: "Polly", harness: "claude-sdk" })]);
  }

  it("lists every brain harness in a bundle agent's override select by default", () => {
    // Preference off → the brain override still offers unconfigured harnesses
    // (badged), so they remain discoverable.
    mockPollyWithBrainReadiness();
    renderLanding();
    openAgentConfig("a_polly");
    openSelect("new-chat-landing-config-harness");
    expect(screen.getByTestId("new-chat-landing-harness-codex")).toBeTruthy();
    expect(screen.getByTestId("new-chat-landing-harness-cursor")).toBeTruthy();
    expect(screen.getByTestId("new-chat-landing-harness-copilot")).toBeTruthy();
  });

  it("hides unconfigured brain harnesses in the override select when the preference is on", () => {
    // Preference on → only brains that can launch on the host remain, plus the
    // selected default (claude-sdk) which always stays for coherence.
    writeHideUnconfiguredHarnesses(true);
    mockPollyWithBrainReadiness();
    renderLanding();
    openAgentConfig("a_polly");
    openSelect("new-chat-landing-config-harness");
    expect(screen.getByTestId("new-chat-landing-harness-claude-sdk")).toBeTruthy();
    expect(screen.getByTestId("new-chat-landing-harness-antigravity")).toBeTruthy();
    expect(screen.queryByTestId("new-chat-landing-harness-codex")).toBeNull();
    expect(screen.queryByTestId("new-chat-landing-harness-cursor")).toBeNull();
    expect(screen.queryByTestId("new-chat-landing-harness-pi")).toBeNull();
    expect(screen.queryByTestId("new-chat-landing-harness-copilot")).toBeNull();
  });

  function mockClaudeAndPi() {
    mockAgents([
      testAgent("a_claude", "claude-native-ui", {
        display_name: "Claude Code",
        harness: "claude-native",
      }),
      testAgent("a_pi", "pi-native-ui", { display_name: "Pi", harness: "pi-native" }),
    ]);
  }

  it("keeps a previously-launched secondary harness in Other", () => {
    localStorage.setItem("omnigent:recent-harnesses", JSON.stringify(["pi-native"]));
    mockClaudeAndPi();
    renderLanding();
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    expect(screen.queryByTestId("new-chat-landing-agent-a_pi")).toBeNull();
    expect(screen.getByTestId("new-chat-landing-harness-more")).toHaveTextContent("Other...");
    fireEvent.click(screen.getByTestId("new-chat-landing-harness-more"));
    expect(screen.getByTestId("new-chat-landing-agent-a_pi")).toBeTruthy();
  });

  it("leaves an unused harness under 'More'", () => {
    // Control for the test above: same fixture, empty recents → Pi stays behind
    // "More", proving the promotion comes from the stored list.
    mockClaudeAndPi();
    renderLanding();
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    expect(screen.queryByTestId("new-chat-landing-agent-a_pi")).toBeNull();
    fireEvent.click(screen.getByTestId("new-chat-landing-harness-more"));
    expect(screen.getByTestId("new-chat-landing-agent-a_pi")).toBeTruthy();
  });

  it("keeps the same grouping for a stored reversed harness alias", () => {
    localStorage.setItem("omnigent:recent-harnesses", JSON.stringify(["native-pi"]));
    mockClaudeAndPi();
    renderLanding();
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    expect(screen.queryByTestId("new-chat-landing-agent-a_pi")).toBeNull();
    fireEvent.click(screen.getByTestId("new-chat-landing-harness-more"));
    expect(screen.getByTestId("new-chat-landing-agent-a_pi")).toBeTruthy();
  });

  it("ignores a malformed recent-harnesses entry", () => {
    // A corrupted value must not crash the picker — it falls back to the
    // support-level split.
    localStorage.setItem("omnigent:recent-harnesses", "{not json");
    mockClaudeAndPi();
    renderLanding();
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    expect(screen.getByTestId("new-chat-landing-agent-a_claude")).toBeTruthy();
    expect(screen.queryByTestId("new-chat-landing-agent-a_pi")).toBeNull();
  });

  it("keeps the hide-unconfigured preference ahead of a recent harness", () => {
    // Recency promotes within what can launch here; it must not resurrect a
    // harness the host can't run, which is the whole point of the preference.
    localStorage.setItem("omnigent:recent-harnesses", JSON.stringify(["pi-native"]));
    writeHideUnconfiguredHarnesses(true);
    mockClaudeAndPi();
    mockHosts([
      {
        ...host("online"),
        configured_harnesses: { "claude-native": true, "pi-native": false },
      } as Host,
    ]);
    renderLanding();
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    expect(screen.getByTestId("new-chat-landing-agent-a_claude")).toBeTruthy();
    expect(screen.queryByTestId("new-chat-landing-agent-a_pi")).toBeNull();
  });

  it("seeds the working directory from the host's most-recent path", async () => {
    renderLanding();
    // host_1's recent ("/Users/corey/repo") seeds the field; the chip shows
    // the basename. A regression in the seed effect leaves it "Working
    // directory" and submit stuck disabled.
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );
  });

  it("falls back to the host's home directory when there is no recent", async () => {
    // No recents for this host → the field seeds from the home listing
    // (parent of the first entry), so a first-ever session is still one click.
    localStorage.clear();
    useHostFilesystemMock.mockReturnValue({
      data: { entries: [fsEntry("/home/corey/projects")], truncated: false },
      isLoading: false,
      error: null,
      isPlaceholderData: false,
    } as unknown as ReturnType<typeof useHostFilesystem>);
    renderLanding();
    // deriveHomeDir("/home/corey/projects") → "/home/corey" → chip basename.
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("corey"),
    );
  });

  it("quotes server URLs in host and Lakebox connect commands", () => {
    setOmnigentHostConfig({ cliServerUrlSuffix: "/api?profile=dev&glob=*" });
    renderLanding({ databricks_features: true });
    // Radix dropdowns open on pointerdown (a bare click doesn't in jsdom).
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-connect-host"));

    expect(screen.getByTestId("connect-host-dialog")).toBeTruthy();
    expect(screen.getByTestId("connect-host-command")).toHaveTextContent(
      `omni host --server '${window.location.origin}/api?profile=dev&glob=*'`,
    );

    const lakeboxTab = screen.getByRole("tab", { name: "Databricks Lakebox" });
    fireEvent.mouseDown(lakeboxTab);
    fireEvent.click(lakeboxTab);
    expect(screen.getByTestId("connect-lakebox-connect-command")).toHaveTextContent(
      `omni sandbox connect --provider lakebox --sandbox-id <id> --server '${window.location.origin}/api?profile=dev&glob=*'`,
    );
  });

  it("shows a host-configured connect command as is, in place of `omni host --server`", () => {
    setOmnigentHostConfig({ connectHostCommand: "mycli omni" });
    renderLanding();
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-connect-host"));

    expect(screen.getByTestId("connect-host-dialog")).toBeTruthy();
    expect(screen.getByTestId("connect-host-command")).toHaveTextContent(/^mycli omni$/);
    expect(screen.getByTestId("connect-host-command")).not.toHaveTextContent("omni host --server");
  });

  const sshDesktop = { kind: "electron", connectSshHost: vi.fn() };
  it.each([
    ["the browser", undefined, null, false],
    ["a desktop app without SSH connect", { kind: "electron" }, null, false],
    ["a window that offers Run on Arca", sshDesktop, { databricksInternalFeatures: true }, false],
    ["a desktop app with SSH connect", sshDesktop, null, true],
  ])("offers SSH connect in %s only when it can", async (_name, desktop, features, shown) => {
    (window as { omnigentDesktop?: unknown }).omnigentDesktop = desktop;
    vi.mocked(getDesktopFeatures).mockResolvedValue(features);
    try {
      renderLanding();
      fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
      fireEvent.click(screen.getByTestId("new-chat-landing-connect-host"));
      // Let the shell's feature answer land before judging.
      await act(async () => {});

      expect(screen.queryByTestId("ssh-connect-form") !== null).toBe(shown);
    } finally {
      vi.mocked(getDesktopFeatures).mockResolvedValue(null);
      delete (window as { omnigentDesktop?: unknown }).omnigentDesktop;
    }
  });

  it("closes Connect a host and selects the exact host an SSH connect returns", async () => {
    localStorage.setItem("omnigent:last-host-choice", "host_1");
    mockHosts([host("online", 1), host("online", 2)]);
    const desktop = {
      kind: "electron",
      connectSshHost: vi.fn().mockResolvedValue({
        ok: true,
        alreadyRunning: false,
        identity: { serverUrl: window.location.origin, hostId: "host_2" },
        shownInConsole: true,
      }),
    };
    (window as { omnigentDesktop?: unknown }).omnigentDesktop = desktop;
    try {
      renderLanding();
      const chip = screen.getByTestId("new-chat-landing-host-chip");
      await waitFor(() => expect(chip).toHaveAccessibleName(expect.stringContaining("machine-1")));
      fireEvent.pointerDown(chip, { button: 0 });
      fireEvent.click(screen.getByTestId("new-chat-landing-connect-host"));
      fireEvent.change(await screen.findByTestId("ssh-connect-destination"), {
        target: { value: "devbox" },
      });
      fireEvent.click(screen.getByTestId("ssh-connect-submit"));

      await waitFor(() => expect(screen.queryByTestId("connect-host-dialog")).toBeNull());
      expect(desktop.connectSshHost).toHaveBeenCalledWith("devbox");
      expect(chip).toHaveAccessibleName(expect.stringContaining("machine-2"));
    } finally {
      delete (window as { omnigentDesktop?: unknown }).omnigentDesktop;
    }
  });

  it("offers connect-host even when no hosts are online (no dead end)", () => {
    mockHosts([]);
    renderLanding();
    // The chip reads the empty state…
    const hostChip = screen.getByTestId("new-chat-landing-host-chip");
    expect(hostChip).toHaveAccessibleName(expect.stringContaining("No host selected"));
    expect(hostChip).not.toHaveAccessibleName(expect.stringContaining("Offline"));
    expect(hostChip).toBeEnabled();
    expect(within(hostChip).getByTestId("new-chat-landing-host-status")).toHaveAttribute(
      "data-status",
      "offline",
    );
    expect(hostChip.querySelector(".bg-success")).toBeNull();
    expect(hostChip.querySelector(".lucide-laptop")).not.toBeNull();
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    // …and the connect item is still present, so a fresh user can unblock.
    expect(screen.getByTestId("new-chat-landing-connect-host")).toBeTruthy();
  });

  it("keeps model and effort in the primary picker and permissions in the hand menu", () => {
    renderLanding();
    openAgentModels("a1");
    expect(screen.getByTestId("new-chat-landing-agent-models")).toBeVisible();
    expect(screen.getByTestId("new-chat-landing-agent-efforts")).toBeVisible();
    expect(screen.getByRole("menuitemcheckbox", { name: "Opus 4.8" })).toBeVisible();
    expect(screen.getByRole("menuitemcheckbox", { name: "Sonnet 4.6" })).toBeVisible();
    expect(screen.queryByText("Fable")).toBeNull();
    expect(screen.queryByText("Sonnet 5")).toBeNull();
    expect(screen.queryByText("Advanced settings")).toBeNull();
    closePrimaryPicker();
    expect(screen.queryByTestId("new-chat-landing-config-model")).toBeNull();
    expect(screen.queryByTestId("new-chat-landing-config-effort")).toBeNull();
    openPermissions();
    expect(screen.getByText("Plan")).toBeTruthy();
    expect(screen.getByText("Bypass permissions")).toBeTruthy();
  });

  it("falls back to Default when the host catalog stops listing the picked model", async () => {
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    renderLanding();
    openAgentModels("a1");
    pickPrimaryOption("model", "Haiku 4.5");
    expect(selectedPickerModel().textContent).toContain("Haiku 4.5");

    // The host's provider changes under the open modal: its next poll of the
    // catalog no longer lists the pick.
    const shrunk = {
      data: CLAUDE_MODEL_OPTIONS_RESULT.data.filter((model) => model.id !== "haiku"),
      isLoading: false,
      isError: false,
    };
    useHostModelOptionsMock.mockImplementation(
      (_hostId, harness) =>
        (harness === "codex-native" ? CODEX_MODEL_OPTIONS_RESULT : shrunk) as unknown as ReturnType<
          typeof useHostModelOptions
        >,
    );
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "run the build" },
    });
    const trigger = selectedPickerModel();
    expect(trigger.textContent).toContain("Default");
    expect(trigger.textContent).not.toContain("Haiku 4.5");

    // Saving the fallback sends no override, so the launch uses the provider's default.
    closePrimaryPicker();
    fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));
    await waitFor(() => expect(authenticatedFetchMock).toHaveBeenCalledTimes(1));
    const [, init] = authenticatedFetchMock.mock.calls[0];
    const body = JSON.parse((init as RequestInit).body as string) as Record<string, unknown>;
    expect(body.model_override).toBeUndefined();
  });

  it("offers every Codex approval mode in the hand dropdown", () => {
    renderLanding();
    selectAgent("a2");
    openPermissions();
    expect(screen.queryByRole("dialog")).toBeNull();
    const menu = screen.getByTestId("new-chat-landing-permission-menu");
    expect(
      within(menu)
        .getAllByRole("menuitemradio")
        .map((item) => item.textContent),
    ).toEqual([
      "Default",
      "Ask for approval",
      "Approve for me",
      "Full Access",
      "Read Only",
      "Bypass approvals & sandbox",
    ]);
  });

  it("offers the Codex effort ladder in the gear modal and sends the pick as reasoning_effort", async () => {
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    renderLanding();
    openAgentModels("a2");
    // With no model pinned, the row lists the catalog default's (GPT-5.5)
    // ladder — raw Codex ids, never another model's rungs.
    expect(screen.getByRole("menuitemcheckbox", { name: "Low" })).toBeTruthy();
    expect(screen.getByRole("menuitemcheckbox", { name: "Medium" })).toBeTruthy();
    expect(screen.queryByRole("menuitemcheckbox", { name: "xHigh" })).toBeNull();
    fireEvent.click(screen.getByRole("menuitemcheckbox", { name: "High" }));
    expect(selectedPickerEffort().textContent).toContain("High");
    closePrimaryPicker();

    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "run the build" },
    });
    fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));
    await waitFor(() => expect(authenticatedFetchMock).toHaveBeenCalledTimes(1));
    const [, init] = authenticatedFetchMock.mock.calls[0];
    const body = JSON.parse((init as RequestInit).body as string) as Record<string, unknown>;
    // The pick rides the create exactly like Claude's landing row — the field
    // the codex-native launch path reads at terminal launch.
    expect(body.reasoning_effort).toBe("high");
  });

  it("drops a drafted Codex effort the newly-picked model doesn't offer", async () => {
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    renderLanding();
    openAgentModels("a2");
    // Pin GPT-5.6: the Effort row follows the DRAFTED model, so its ladder
    // swaps in (xhigh appears, low disappears).
    pickPrimaryOption("model", "GPT-5.6");
    expect(screen.queryByRole("menuitemcheckbox", { name: "Low" })).toBeNull();
    fireEvent.click(screen.getByRole("menuitemcheckbox", { name: "xHigh" }));
    expect(selectedPickerEffort().textContent).toContain("xHigh");
    // Back to GPT-5.5, whose ladder has no xhigh: the stale rung
    // resets so Save can't commit a level the model rejects.
    fireEvent.click(screen.getByRole("menuitemcheckbox", { name: "GPT-5.5" }));
    expect(selectedPickerEffort().textContent).toContain("Default");
    closePrimaryPicker();

    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "run the build" },
    });
    fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));
    await waitFor(() => expect(authenticatedFetchMock).toHaveBeenCalledTimes(1));
    const [, init] = authenticatedFetchMock.mock.calls[0];
    const body = JSON.parse((init as RequestInit).body as string) as Record<string, unknown>;
    expect(body.reasoning_effort).toBeUndefined();
  });

  it("remembers the Codex effort per harness without leaking it onto Claude", () => {
    renderLanding();
    openAgentModels("a2");
    pickPrimaryOption("effort", "High");
    closePrimaryPicker();

    // Claude's row reopens on its own remembered effort (nothing stored →
    // Default) — the Codex pick must not ride the shared state across.
    openAgentModels("a1");
    expect(selectedPickerEffort().textContent).toContain("Default");
    closePrimaryPicker();

    // Codex reopens on the remembered pick, still valid for its ladder.
    openAgentModels("a2");
    expect(selectedPickerEffort().textContent).toContain("High");
  });

  it("sends the selected Codex launch model without changing Claude's remembered model", async () => {
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    renderLanding();

    openAgentModels("a2");
    expect(screen.getAllByText("GPT-5.5").length).toBeGreaterThan(0);
    expect(screen.getByText("GPT-5.6")).toBeTruthy();
    fireEvent.click(screen.getByText("GPT-5.6"));
    closePrimaryPicker();

    // The Codex model is remembered under codex-native only; Claude Code's
    // picker should reopen on its own Default instead of inheriting the GPT id.
    openAgentModels("a1");
    expect(selectedPickerModel().textContent).toContain("Default");
    expect(selectedPickerModel().textContent).not.toContain("GPT-5.6");
    closePrimaryPicker();

    openAgentModels("a2");
    expect(selectedPickerModel().textContent).toContain("GPT-5.6");
    closePrimaryPicker();
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "run the build" },
    });
    fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));
    await waitFor(() => expect(authenticatedFetchMock).toHaveBeenCalledTimes(1));
    const [, init] = authenticatedFetchMock.mock.calls[0];
    const body = JSON.parse((init as RequestInit).body as string) as Record<string, unknown>;
    expect(body.model_override).toBe("databricks-gpt-5-6");
    expect(body.reasoning_effort).toBeUndefined();
    expect(useHostModelOptionsMock).toHaveBeenCalledWith(
      "host_1",
      "codex-native",
      true,
      expect.any(Object),
    );
  });

  it("keeps legacy Mod+Enter as a default-mode send alias", async () => {
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    const analytics = vi.fn();
    setOmnigentHostConfig({ analytics });
    renderLanding();
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "run the build" },
    });
    fireEvent.keyDown(screen.getByTestId("new-chat-landing-input"), {
      key: "Enter",
      ctrlKey: true,
    });
    await waitFor(() => expect(authenticatedFetchMock).toHaveBeenCalledTimes(1));
    expect(analytics).toHaveBeenCalledWith({
      type: "click",
      componentId: "new_chat.start_session",
      componentKind: "button",
    });
  });

  it("uses Mod+Enter to start a session when the alternate composer behavior is enabled", async () => {
    localStorage.setItem(COMPOSER_SEND_SHORTCUT_STORAGE_KEY, "true");
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    renderLanding();
    const input = screen.getByTestId("new-chat-landing-input");
    fireEvent.change(input, { target: { value: "run the build" } });

    fireEvent.keyDown(input, { key: "Enter" });
    expect(authenticatedFetchMock).not.toHaveBeenCalled();

    fireEvent.keyDown(input, { key: "Enter", metaKey: true });
    await waitFor(() => expect(authenticatedFetchMock).toHaveBeenCalledTimes(1));
  });

  it.each([false, true])(
    "suppresses IME creation and then sends once with submitWithModEnter=%s",
    async (submitWithModEnter) => {
      localStorage.setItem(COMPOSER_SEND_SHORTCUT_STORAGE_KEY, String(submitWithModEnter));
      authenticatedFetchMock.mockResolvedValue({
        ok: true,
        json: async () => ({ id: "conv_new" }),
      } as unknown as Response);
      renderLanding();
      const input = screen.getByTestId("new-chat-landing-input");
      const sendKey = { key: "Enter", ctrlKey: submitWithModEnter };
      const createRequests = () =>
        authenticatedFetchMock.mock.calls.filter(
          ([url, init]) =>
            url === "/v1/sessions" && (init as RequestInit | undefined)?.method === "POST",
        );
      fireEvent.change(input, { target: { value: "run the build" } });
      expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled();

      await act(async () => {
        fireEvent.compositionStart(input);
        fireEvent.keyDown(input, sendKey);
      });
      expect(createRequests()).toHaveLength(0);
      fireEvent.compositionEnd(input);

      await act(async () => {
        fireEvent.keyDown(input, { ...sendKey, isComposing: true });
      });
      expect(createRequests()).toHaveLength(0);

      await act(async () => {
        fireEvent.keyDown(input, { ...sendKey, isComposing: false, keyCode: 229 });
      });
      expect(createRequests()).toHaveLength(0);
      expect(input).toHaveValue("run the build");

      await act(async () => {
        fireEvent.keyDown(input, sendKey);
      });
      await waitFor(() => expect(createRequests()).toHaveLength(1));
    },
  );

  it.each([
    [false, "{Shift>}{Enter}{/Shift}"],
    [true, "{Enter}"],
    [true, "{Shift>}{Enter}{/Shift}"],
    [false, "{Alt>}{Enter}{/Alt}"],
    [true, "{Alt>}{Enter}{/Alt}"],
  ] as const)("preserves newline input (alternate send: %s)", async (alternate, keys) => {
    // Same newline contract as the in-session composer: Shift+Enter, Alt+Enter
    // (and, in alternate mode, plain Enter) insert a line break instead of creating.
    localStorage.setItem(COMPOSER_SEND_SHORTCUT_STORAGE_KEY, String(alternate));
    renderLanding();
    const input = screen.getByTestId("new-chat-landing-input");
    const user = userEvent.setup();
    await user.type(input, "first" + keys + "second");
    expect((input as HTMLTextAreaElement).value).toBe("first\nsecond");
    expect(authenticatedFetchMock).not.toHaveBeenCalled();
  });

  it("leaves plain Enter as a newline on a phone viewport", async () => {
    // Touch keyboards own the create action (the on-screen button), so plain
    // Enter never creates — same rule as the in-session composer.
    const restoreViewport = forceMobileViewport();
    try {
      renderLanding();
      const input = screen.getByTestId("new-chat-landing-input");
      const user = userEvent.setup();
      await user.type(input, "first{Enter}second");
      expect((input as HTMLTextAreaElement).value).toBe("first\nsecond");
      expect(authenticatedFetchMock).not.toHaveBeenCalled();
    } finally {
      restoreViewport();
    }
  });

  it("arms Codex bypass directly from the hand dropdown", () => {
    renderLanding();
    selectAgent("a2");
    pickPermissionOption("bypass");
    expect(screen.getByTestId("new-chat-landing-permission-chip")).toHaveAccessibleName(
      "Permission mode: Bypass approvals & sandbox",
    );
    expect(readHarnessOptions("codex-native").mode).toBe("bypass");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it.each([
    ["default", "Default"],
    ["ask-for-approval", "Ask for approval"],
    ["approve-for-me", "Approve for me"],
    ["full-access", "Full Access"],
    ["read-only", "Read Only"],
    ["bypass", "Bypass approvals & sandbox"],
  ])("remembers Codex %s across harness switches and fresh visits", (mode, label) => {
    renderLanding();
    selectAgent("a2");
    pickPermissionOption("read-only");
    pickPermissionOption(mode);
    expect(readHarnessOptions("codex-native").mode).toBe(mode);

    remountLanding();
    expect(screen.getByTestId("new-chat-landing-permission-chip")).toHaveAccessibleName(
      `Permission mode: ${label}`,
    );

    selectAgent("a1");
    pickPermissionOption("plan");
    selectAgent("a2");
    expect(screen.getByTestId("new-chat-landing-permission-chip")).toHaveAccessibleName(
      `Permission mode: ${label}`,
    );

    remountLanding();
    expect(screen.getByTestId("new-chat-landing-permission-chip")).toHaveAccessibleName(
      `Permission mode: ${label}`,
    );
    selectAgent("a1");
    expect(screen.getByTestId("new-chat-landing-permission-chip")).toHaveAccessibleName(
      "Permission mode: Plan",
    );
  });

  it("seeds the bypass-sandbox label in the create body when armed", async () => {
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    renderLanding();
    selectAgent("a2");
    pickPermissionOption("bypass");
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "run the build" },
    });
    fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));
    await waitFor(() => expect(authenticatedFetchMock).toHaveBeenCalledTimes(1));
    const [, init] = authenticatedFetchMock.mock.calls[0];
    const body = JSON.parse((init as RequestInit).body as string) as Record<string, unknown>;
    const labels = body.labels as Record<string, string>;
    // The label is what the runner reads to launch with the bypass flag.
    expect(labels["omnigent.codex_native.bypass_sandbox"]).toBe("1");
    // The native wrapper labels still ride alongside it.
    expect(labels["omnigent.wrapper"]).toBe("codex-native-ui");
  });

  it.each([true, false])("requires server support for Codex Plan (%s)", async (supported) => {
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    renderLanding();
    selectAgent("a2");
    const togglePlan = () => {
      fireEvent.pointerDown(screen.getByRole("button", { name: "Add" }), { button: 0 });
      const plan = screen.getByTestId("composer-plan-action");
      expect(plan).not.toHaveAttribute("aria-disabled", "true");
      fireEvent.click(plan);
    };
    togglePlan();
    cleanup();
    renderLanding({ features: supported ? { codex_plan_at_launch: true } : {} });
    if (supported) {
      expect(screen.getByTestId("new-chat-landing-plan-mode")).toHaveTextContent("Plan mode");
      togglePlan();
      expect(screen.queryByTestId("new-chat-landing-plan-mode")).toBeNull();
      togglePlan();
      selectAgent("a1");
      selectAgent("a2");
      expect(screen.queryByTestId("new-chat-landing-plan-mode")).toBeNull();
      togglePlan();
    } else {
      fireEvent.pointerDown(screen.getByRole("button", { name: "Add" }), { button: 0 });
      expect(screen.getByTestId("composer-plan-action")).toHaveAttribute("aria-disabled", "true");
      expect(screen.queryByTestId("new-chat-landing-plan-mode")).toBeNull();
      closeMenu();
    }
    const { body } = await submitAndReadBody();
    const labels = body.labels as Record<string, string>;
    expect(labels["omnigent.codex_native.collaboration_mode"]).toBe(supported ? "plan" : undefined);
    expect(labels["omnigent.wrapper"]).toBe("codex-native-ui");
  });

  it.each([
    ["default", "Default", undefined],
    [
      "ask-for-approval",
      "Ask for approval",
      [
        "--sandbox",
        "workspace-write",
        "--ask-for-approval",
        "on-request",
        "-c",
        'approvals_reviewer="user"',
      ],
    ],
    [
      "approve-for-me",
      "Approve for me",
      [
        "--sandbox",
        "workspace-write",
        "--ask-for-approval",
        "on-request",
        "-c",
        'approvals_reviewer="auto_review"',
      ],
    ],
    [
      "full-access",
      "Full Access",
      ["--sandbox", "danger-full-access", "--ask-for-approval", "never"],
    ],
    ["read-only", "Read Only", ["--sandbox", "read-only", "--ask-for-approval", "on-request"]],
  ] as const)("clears bypass when the hand dropdown selects %s", async (mode, label, args) => {
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    renderLanding();
    selectAgent("a2");
    pickPermissionOption("bypass");
    pickPermissionOption(mode);
    expect(screen.getByTestId("new-chat-landing-permission-chip")).toHaveAccessibleName(
      `Permission mode: ${label}`,
    );
    expect(readHarnessOptions("codex-native").mode).toBe(mode);

    const { body } = await submitAndReadBody();
    expect(
      (body.labels as Record<string, string>)["omnigent.codex_native.bypass_sandbox"],
    ).toBeUndefined();
    expect(body.terminal_launch_args).toEqual(args);
  });

  it("shows a conflict banner in the file browser for an occupied directory", async () => {
    // A live session in the seeded workspace ("/Users/corey/repo") on the
    // auto-selected host occupies the directory the picker opens at.
    useDirectorySessionsMock.mockReturnValue({
      data: [conv({ id: "s1", host_id: "host_1", workspace: "/Users/corey/repo" })],
    } as unknown as ReturnType<typeof useDirectorySessions>);
    useRunnerHealthMock.mockReturnValue(new Map([["s1", true]]));
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );
    // The chip itself carries no warning — the guidance lives inside the
    // browser, on the folder you'd actually commit to.
    fireEvent.click(screen.getByTestId("new-chat-landing-workspace-chip"));
    fireEvent.click(screen.getByTestId("new-chat-landing-workspace-open-folder"));
    const banner = screen.getByTestId("workspace-picker-conflict");
    // Singular copy proves the count (1) flowed through, not just that *some*
    // banner rendered.
    expect(banner.textContent).toContain("1 other agent is");
  });

  it("keeps workspace, host, and permission controls compact", async () => {
    renderLanding({}, "/?project=docs");
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );
    const workspaceLabel = screen
      .getByTestId("new-chat-landing-workspace-chip")
      .querySelector("span.truncate");
    expect(workspaceLabel).toHaveClass("min-w-0", "truncate", "text-left");
    expect(screen.getByTestId("new-chat-landing-workspace-chip")).toHaveClass(
      "h-6",
      "max-w-full",
      "gap-1",
      "px-1",
      "text-xs",
      "leading-4",
    );
    expect(screen.getByTestId("new-chat-landing-host-chip")).toHaveClass(
      "h-8",
      "gap-0.5",
      "w-11",
      "pl-1",
      "pr-2",
      "bg-transparent",
      "md:h-7",
    );
    expect(screen.getByTestId("new-chat-landing-permission-chip")).toHaveClass(
      "h-8",
      "w-auto",
      "px-2",
      "bg-transparent",
      "md:h-7",
      "gap-1",
    );
    expect(screen.getByTestId("new-chat-landing-branch-chip")).toBeVisible();
  });

  it.each([
    ["binary-missing", "install"],
    [false, "install"],
    ["needs-auth", "reconfigure"],
    ["version-too-low", "update"],
    ["tmux-unavailable", "tmux"],
    ["future-error", "reconfigure"],
  ] as const)("opens repair over the composer for %s", (readiness, mode) => {
    renderLanding({ harness_install_enabled: true });
    breakSelectedHarness("a2", "codex-native", readiness);
    fireEvent.click(screen.getByTestId("new-chat-landing-harness-setup"));
    expect(screen.getByTestId("new-chat-fix-dialog")).toBeVisible();
    expect(fixDialogProps).toMatchObject({
      mode,
      harness: "codex-native",
      harnessLabel: "Codex",
      host: { host_id: "host_1" },
    });
    expect(screen.getByTestId("new-chat-landing-input")).toHaveValue("Harness readiness changed");
    expect(screen.queryByTestId("harness-setup-install")).toBeNull();
  });

  it("normalizes Codex aliases before opening repair", () => {
    mockAgents([
      testAgent("alias", "codex-native-ui", { display_name: "Codex", harness: "codex" }),
    ]);
    renderLanding({ harness_install_enabled: true });
    breakSelectedHarness("alias", "codex-native", "binary-missing");
    fireEvent.click(screen.getByTestId("new-chat-landing-harness-setup"));
    expect(fixDialogProps).toMatchObject({ harness: "codex-native", mode: "install" });
  });

  it("uses the native display name for a custom agent's repair", () => {
    mockAgents([
      testAgent("custom", "my-bot", { display_name: "My Bot", harness: "codex-native" }),
    ]);
    renderLanding({ harness_install_enabled: true });
    breakSelectedHarness("custom", "codex-native", "needs-auth");
    fireEvent.click(screen.getByTestId("new-chat-landing-harness-setup"));
    expect(fixDialogProps?.harnessLabel).toBe("Codex");
  });

  it("keeps the setup checklist for an SDK Claude agent needing authentication", () => {
    mockAgents([testAgent("sdk", "claude", { display_name: "Claude SDK", harness: "claude" })]);
    renderLanding({ harness_install_enabled: true });
    mockHosts([{ ...host("online"), configured_harnesses: { claude: "needs-auth" } } as Host]);
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "SDK setup" },
    });
    fireEvent.click(screen.getByTestId("new-chat-landing-harness-setup"));
    expect(screen.queryByTestId("new-chat-fix-dialog")).toBeNull();
    expect(screen.getByTestId("harness-setup-dialog")).toBeVisible();
  });

  it("keeps the setup checklist when an older host reports no readiness for the harness", () => {
    renderLanding({ harness_install_enabled: true });
    selectAgent("a2");
    mockHosts([{ ...host("online"), configured_harnesses: { "claude-native": true } } as Host]);
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "Unknown readiness" },
    });
    fireEvent.click(screen.getByTestId("new-chat-landing-harness-setup"));
    expect(screen.queryByTestId("new-chat-fix-dialog")).toBeNull();
    expect(screen.getByTestId("harness-setup-dialog")).toBeVisible();
  });

  it("keeps the notice after Cancel and reopens repair from Set up", () => {
    renderLanding({ harness_install_enabled: true });
    breakSelectedHarness("a2", "codex-native", "needs-auth");
    fireEvent.click(screen.getByTestId("new-chat-landing-harness-setup"));
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByTestId("new-chat-fix-dialog")).toBeNull();
    expect(screen.getByTestId("new-chat-landing-harness-warning")).toBeVisible();
    fireEvent.click(screen.getByTestId("new-chat-landing-harness-setup"));
    expect(screen.getByTestId("new-chat-fix-dialog")).toBeVisible();
  });

  it("refreshes readiness and preserves the draft after repair succeeds", async () => {
    const unreadyHost = {
      ...host("online"),
      configured_harnesses: { "codex-native": "needs-auth" },
    };
    useHostsMock.mockImplementation(
      () =>
        useQuery({
          queryKey: ["hosts"],
          queryFn: async () => [unreadyHost],
          initialData: [unreadyHost],
          staleTime: Infinity,
        }) as ReturnType<typeof useHosts>,
    );
    mockAgents([
      testAgent("a2", "codex-native-ui", { display_name: "Codex", harness: "codex-native" }),
    ]);
    renderLanding({ harness_install_enabled: true });
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "Keep my draft" },
    });
    fireEvent.click(screen.getByTestId("new-chat-landing-harness-setup"));
    fireEvent.click(screen.getByRole("button", { name: "Finish harness setup" }));
    await waitFor(() =>
      expect(screen.queryByTestId("new-chat-landing-harness-warning")).toBeNull(),
    );
    expect(screen.queryByTestId("new-chat-fix-dialog")).toBeNull();
    expect(screen.getByTestId("new-chat-landing-input")).toHaveValue("Keep my draft");
    expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled();
  });

  it("managed host: opens the setup dialog and installs an installable harness from it", () => {
    // host_1 reports codex-native (agent a2) as not set up; the server accepts
    // that harness, so the composer notice offers a "Set up Codex" action that
    // opens the dialog, and the dialog's Install button fires the install.
    const installMutate = vi.fn();
    vi.mocked(useInstallHarness).mockReturnValue({
      mutate: installMutate,
      isPending: false,
    } as unknown as ReturnType<typeof useInstallHarness>);
    renderLanding({
      harness_install_enabled: true,
      installable_harnesses: ["codex", "codex-native"],
    });
    breakSelectedHarness("a2", "codex-native", false, { sandbox_provider: "modal" });

    // The composer action is labelled with the agent, not "the harness".
    const setup = screen.getByTestId("new-chat-landing-harness-setup");
    expect(setup.textContent).toBe("Set up Codex");
    fireEvent.click(setup);
    // Dialog opens with a one-click Install (codex-native is installable).
    fireEvent.click(screen.getByTestId("harness-setup-install"));
    expect(installMutate).toHaveBeenCalledWith("codex-native", expect.anything());
  });

  it("shows setup-required harness badges with a real tooltip", async () => {
    mockHosts([
      { ...host("online"), configured_harnesses: { "codex-native": "needs-auth" } } as Host,
    ]);
    renderLanding({ harness_install_enabled: true });

    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    // needs-auth Codex demotes to "Other..."; the badge rides along.
    fireEvent.click(screen.getByTestId("new-chat-landing-harness-more"));
    const warning = screen.getByTestId("new-chat-landing-agent-warning-a2");
    expect(warning).not.toHaveAttribute("title");
    fireEvent.focus(warning);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Codex needs Codex authentication on machine-1 — run codex login on that machine.",
    );
  });

  it.each([
    {
      id: "a_codex",
      name: "codex-native-ui",
      displayName: "Codex",
      harness: "codex-native",
      readiness: "needs-auth",
      badgeName: "needs auth",
      warning: "Codex needs Codex authentication on machine-1 — run codex login",
    },
    {
      id: "a_cursor",
      name: "cursor-native-ui",
      displayName: "Cursor",
      harness: "cursor-native",
      readiness: "binary-missing",
      badgeName: "binary missing",
      warning: "Cursor isn't configured on machine-1 — run omni setup",
    },
    {
      id: "a_pi",
      name: "pi-native-ui",
      displayName: "Pi",
      harness: "pi-native",
      readiness: "version-too-low",
      badgeName: "outdated",
      warning: "Pi has an outdated CLI on machine-1 — run omni setup",
    },
    {
      id: "a_opencode",
      name: "opencode-native-ui",
      displayName: "OpenCode",
      harness: "opencode-native",
      readiness: "version-too-low",
      badgeName: "outdated",
      warning: "OpenCode needs OpenCode 2.0 on machine-1 — run npm i -g @opencode/cli@2.0.32",
    },
    {
      id: "a_devin",
      name: "devin-native-ui",
      displayName: "Devin",
      harness: "devin-native",
      readiness: "tmux-unavailable",
      badgeName: "needs tmux",
      warning:
        "Devin needs tmux 3.3 or newer on machine-1. Install it (macOS: brew install tmux), " +
        "then check again. If Omnigent still can't find it, quit and reopen the Omnigent app.",
    },
    {
      id: "a_polly",
      name: "polly",
      displayName: "Polly",
      harness: "codex",
      readiness: "needs-auth",
      badgeName: "needs auth",
      warning: "Polly needs Codex authentication on machine-1 — run codex login",
    },
  ])(
    "renders the $readiness availability warning for $displayName",
    async ({ id, name, displayName, harness, readiness, badgeName, warning }) => {
      mockAgents([
        DEFAULT_LANDING_AGENTS[0],
        {
          id,
          name,
          display_name: displayName,
          description: null,
          harness,
          skills: [],
        },
      ]);
      renderLanding();
      selectUnconfiguredAgent(id);
      mockHosts([
        {
          ...host("online"),
          configured_harnesses: {
            "claude-native": true,
            "codex-native": true,
            [harness]: readiness,
          },
        } as Host,
      ]);
      fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
        target: { value: "Harness readiness changed" },
      });

      const notice = screen.getByTestId("new-chat-landing-harness-warning");
      expect(notice).toHaveTextContent(warning);
      expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled();
      fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
      if (screen.queryByTestId(`new-chat-landing-agent-${id}`) == null) {
        fireEvent.click(screen.getByTestId("new-chat-landing-harness-more"));
      }
      const row = screen.getByTestId(`new-chat-landing-agent-${id}`);
      expect(row).toHaveAttribute("aria-disabled", "true");
      const badge = within(row).getByTestId(`new-chat-landing-agent-warning-${id}`);
      expect(badge).toBeVisible();
      expect(badge).toHaveAccessibleName(badgeName);
      fireEvent.focus(badge);
      expect(await screen.findByRole("tooltip")).toHaveTextContent(warning);
    },
  );

  it.each([false, true])(
    "lets the user pick a harness whose CLI did not respond and warns about it (repair enabled: %s)",
    (repairEnabled) => {
      mockAgents([
        DEFAULT_LANDING_AGENTS[0],
        {
          id: "a_pi",
          name: "pi-native-ui",
          display_name: "Pi",
          description: null,
          harness: "pi-native",
          skills: [],
        },
      ]);
      mockHosts([
        {
          ...host("online"),
          configured_harnesses: { "claude-native": true, "pi-native": "cli-unresponsive" },
        } as Host,
      ]);
      mockModelQueries((harness) =>
        harness === "pi-native" ? PI_MODEL_OPTIONS_RESULT : CLAUDE_MODEL_OPTIONS_RESULT,
      );
      renderLanding({ harness_install_enabled: repairEnabled });
      const lastPiModelQuery = () =>
        useHostModelOptionsMock.mock.calls.filter(([, harness]) => harness === "pi-native").at(-1);
      expect(lastPiModelQuery()?.[2]).toBe(false);
      expect(screen.queryByTestId("new-chat-landing-harness-warning")).toBeNull();

      fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
      fireEvent.click(screen.getByTestId("new-chat-landing-harness-more"));
      const row = screen.getByTestId("new-chat-landing-agent-a_pi");
      expect(row).not.toHaveAttribute("aria-disabled", "true");
      expect(within(row).queryByTestId("new-chat-landing-agent-warning-a_pi")).toBeNull();
      fireEvent.click(row);
      closeMenu();

      fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
        target: { value: "Harness readiness changed" },
      });
      const notice = screen.getByTestId("new-chat-landing-harness-warning");
      expect(notice).toHaveTextContent("Pi's CLI on machine-1 did not respond to a version check");
      expect(notice).not.toHaveTextContent("outdated");
      expect(notice).not.toHaveTextContent("isn't ready");
      expect(screen.queryByTestId("new-chat-landing-harness-setup")).toBeNull();
      expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled();
      expect(lastPiModelQuery()).toEqual(["host_1", "pi-native", true, { poll: true }]);
      expect(
        within(screen.getByTestId("new-chat-landing-agent-select")).getByTestId(
          "new-chat-landing-agent-model-value",
        ),
      ).toHaveTextContent("pi-catalog-model");
    },
  );

  it("keeps native rows selectable on a managed sandbox when the local host lacks tmux", async () => {
    mockHosts([
      {
        ...host("online"),
        configured_harnesses: {
          "claude-native": "tmux-unavailable",
          "codex-native": "tmux-unavailable",
        },
      } as Host,
    ]);
    renderLanding({ managed_sandboxes_enabled: true, sandbox_provider: "modal" });

    expect(screen.queryByTestId("new-chat-landing-harness-warning")).toBeNull();
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    expect(screen.getByTestId("new-chat-landing-agent-a1")).not.toHaveAttribute(
      "aria-disabled",
      "true",
    );
    fireEvent.keyDown(document.activeElement ?? document.body, { key: "Escape" });
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "Run in the sandbox" },
    });
    await waitFor(() => expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled());
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    const { body } = await readCreateBody();
    expect(body).toMatchObject({ host_type: "managed", sandbox_provider: "modal" });
  });

  it("disables broken harness rows and explains the actionable failure", async () => {
    mockHosts([
      { ...host("online"), configured_harnesses: { "codex-native": "future-error" } } as Host,
    ]);
    renderLanding();

    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    // Broken Codex demotes to "Other..."; the row stays disabled there.
    fireEvent.click(screen.getByTestId("new-chat-landing-harness-more"));
    const row = screen.getByTestId("new-chat-landing-agent-a2");
    expect(row.closest("[data-harness-menu-row]")).toHaveAttribute("data-disabled");
    expect(row).toHaveAttribute("aria-disabled", "true");
    const selectedHarnessName = screen
      .getByTestId("new-chat-landing-agent-select")
      .getAttribute("aria-label");
    await userEvent.hover(within(row).getByText("Codex"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Codex isn't configured on machine-1 — run omni setup on that machine.",
    );
    fireEvent.click(row);
    fireEvent.keyDown(row, { key: "Enter" });
    fireEvent.keyDown(row, { key: " " });
    expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(
      selectedHarnessName ?? "",
    );
    await userEvent.unhover(row);
    const healthyRow = screen.getByTestId("new-chat-landing-agent-a1");
    healthyRow.focus();
    expect(healthyRow).toHaveFocus();
    await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());
    // Moving focus to the main menu closes the submenu; reopen it before
    // checking the same tooltip appears on keyboard focus.
    fireEvent.click(screen.getByTestId("new-chat-landing-harness-more"));
    fireEvent.focus(screen.getByTestId("new-chat-landing-agent-a2"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Codex isn't configured on machine-1 — run omni setup on that machine.",
    );
  });

  it("does not add warning tooltips to healthy harness rows", async () => {
    renderLanding();

    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    const row = screen.getByTestId("new-chat-landing-agent-a2");
    await userEvent.hover(within(row).getByText("Codex"));
    fireEvent.focus(row);

    expect(row).not.toHaveAttribute("aria-disabled");
    expect(screen.queryByRole("tooltip")).toBeNull();
  });

  it("names the model-picker shortcut in the picker's tooltip", async () => {
    renderLanding();
    fireEvent.focus(screen.getByTestId("new-chat-landing-agent-select"));
    expect(await screen.findByTestId("new-chat-landing-agent-tooltip")).toHaveTextContent(
      "Open model picker",
    );
  });

  it("replaces a selected broken harness model label with a warning tooltip", async () => {
    renderLanding();
    breakSelectedHarness("a2", "codex-native", false);

    const picker = screen.getByTestId("new-chat-landing-agent-select");
    expect(picker).not.toHaveTextContent("Model unavailable");
    expect(picker).not.toHaveTextContent("Models unavailable");
    expect(screen.getByTestId("new-chat-landing-agent-warning")).toBeVisible();
    await userEvent.hover(picker);
    expect(await screen.findByTestId("new-chat-landing-agent-tooltip")).toHaveTextContent(
      "Codex isn't configured on machine-1 — run omni setup on that machine.",
    );
    await userEvent.unhover(picker);
    fireEvent.focus(picker);
    expect(await screen.findByTestId("new-chat-landing-agent-tooltip")).toHaveTextContent(
      "Codex isn't configured on machine-1 — run omni setup on that machine.",
    );
  });

  it("managed host: gates Set up auth until the harness is installed (no auth-before-install)", () => {
    // codex-native not installed: the credential form must NOT be available
    // yet — the auth row shows a DISABLED "Set up auth" (install first).
    // Clicking it does nothing / the form doesn't expand, so an auth-first write
    // (which would leave the dot red) can't happen.
    renderLanding({
      harness_install_enabled: true,
      installable_harnesses: ["codex", "codex-native"],
    });
    breakSelectedHarness("a2", "codex-native", false, { sandbox_provider: "modal" });
    fireEvent.click(screen.getByTestId("new-chat-landing-harness-setup"));

    // Install is offered; the auth row's control is present but disabled.
    expect(screen.getByTestId("harness-setup-install")).toBeTruthy();
    const setUpAuth = screen.getByTestId("harness-setup-add-credential") as HTMLButtonElement;
    expect(setUpAuth.textContent).toBe("Set up auth");
    expect(setUpAuth.disabled).toBe(true);
    fireEvent.click(setUpAuth);
    expect(screen.queryByTestId("harness-credential-form")).toBeNull();
  });

  it("managed host: enables Set up auth once the harness is installed (needs-auth)", () => {
    // Installed but no credential → the auth row's "Set up auth" is enabled and
    // expands the credential form.
    renderLanding({
      harness_install_enabled: true,
      installable_harnesses: ["codex", "codex-native"],
    });
    breakSelectedHarness("a2", "codex-native", "needs-auth", { sandbox_provider: "modal" });
    fireEvent.click(screen.getByTestId("new-chat-landing-harness-setup"));

    const setUpAuth = screen.getByTestId("harness-setup-add-credential") as HTMLButtonElement;
    expect(setUpAuth.textContent).toBe("Set up auth");
    expect(setUpAuth.disabled).toBe(false);
    fireEvent.click(setUpAuth);
    expect(screen.getByTestId("harness-credential-form")).toBeTruthy();
  });

  it("managed host: shows a tmux step, not a sign-in form, when only tmux is missing", () => {
    renderLanding({
      harness_install_enabled: true,
      installable_harnesses: ["codex", "codex-native"],
    });
    breakSelectedHarness("a2", "codex-native", "tmux-unavailable", { sandbox_provider: "modal" });
    fireEvent.click(screen.getByTestId("new-chat-landing-harness-setup"));

    expect(screen.getByTestId("harness-setup-step-tmux")).toHaveTextContent(
      "Install tmux 3.3 or newer",
    );
    expect(screen.getByTestId("harness-setup-command")).toHaveTextContent("brew install tmux");
    expect(screen.queryByTestId("harness-setup-add-credential")).toBeNull();
  });

  it("managed host: marks its Install button loading while THIS harness's install is pending", () => {
    // The dialog derives the in-flight indicator from React Query's mutation
    // state via useInstallingHarnesses (observer-independent, so a concurrent
    // install can't strand it). When that reports codex-native pending, the
    // button shows the loading/disabled state.
    vi.mocked(useInstallingHarnesses).mockReturnValue(new Set(["codex-native"]));
    renderLanding({
      harness_install_enabled: true,
      installable_harnesses: ["codex", "codex-native"],
    });
    breakSelectedHarness("a2", "codex-native", false, { sandbox_provider: "modal" });

    fireEvent.click(screen.getByTestId("new-chat-landing-harness-setup"));
    expect((screen.getByTestId("harness-setup-install") as HTMLButtonElement).disabled).toBe(true);
    // The "Installing…" caption sits INSIDE the install step row (next to what
    // it describes), not stranded at the dialog footer.
    const installStep = screen.getByTestId("harness-setup-step-install");
    const installingCaption = screen.getByTestId("harness-setup-installing");
    expect(installStep.contains(installingCaption)).toBe(true);
  });

  it("managed host: offers the inline credential form (not an install) for codex needs-auth", async () => {
    // Binary present, just not authed → the auth step offers "Set up auth",
    // which expands the inline credential form. Never an Install button (a
    // reinstall wouldn't add the credential). The subscription `codex login` is
    // one option inside the form (the UI can't drive browser OAuth).
    copyTextMock.mockClear();
    renderLanding({
      harness_install_enabled: true,
      installable_harnesses: ["codex", "codex-native"],
    });
    breakSelectedHarness("a2", "codex-native", "needs-auth", { sandbox_provider: "modal" });

    fireEvent.click(screen.getByTestId("new-chat-landing-harness-setup"));
    expect(screen.queryByTestId("harness-setup-install")).toBeNull();
    // Open the inline form.
    fireEvent.click(screen.getByTestId("harness-setup-add-credential"));
    expect(screen.getByTestId("harness-credential-form")).toBeTruthy();
    expect(screen.getByTestId("harness-credential-key")).toBeTruthy();
    // The subscription login is a copy signpost inside the form.
    const loginCopy = screen.getByTestId("harness-credential-login-copy");
    expect(loginCopy.textContent).toContain("codex login");
    fireEvent.click(loginCopy);
    await waitFor(() => expect(copyTextMock).toHaveBeenCalledWith("codex login"));
  });

  it("managed host: hides the Install button when the server doesn't list the harness as installable", () => {
    // Defence in depth: the server published an install step for codex-native,
    // but the harness is NOT in installable_harnesses (a catalog/allowlist
    // drift). The Install button must not render — offering it would drive a
    // POST the install route rejects. The step falls back to no control (an
    // install step carries no copyable command).
    renderLanding({
      harness_install_enabled: true,
      installable_harnesses: [], // step catalog says install; allowlist disagrees
    });
    breakSelectedHarness("a2", "codex-native", false, { sandbox_provider: "modal" });

    fireEvent.click(screen.getByTestId("new-chat-landing-harness-setup"));
    expect(screen.queryByTestId("harness-setup-install")).toBeNull();
  });

  it("managed host: toast says 'ready' only when the install returns a launchable harness", () => {
    // The install POST returns the refreshed readiness. codex-native comes back
    // true (ready) → the success toast says ready.
    showToastMock.mockClear();
    vi.mocked(useInstallHarness).mockReturnValue({
      mutate: (harness: string, opts?: { onSuccess?: (r: unknown) => void }) =>
        opts?.onSuccess?.({
          object: "harness_install",
          harness,
          configured_harnesses: { "codex-native": true },
        }),
      isPending: false,
    } as unknown as ReturnType<typeof useInstallHarness>);
    renderLanding({
      harness_install_enabled: true,
      installable_harnesses: ["codex", "codex-native"],
    });
    breakSelectedHarness("a2", "codex-native", false, { sandbox_provider: "modal" });

    fireEvent.click(screen.getByTestId("new-chat-landing-harness-setup"));
    fireEvent.click(screen.getByTestId("harness-setup-install"));
    expect(showToastMock).toHaveBeenCalledWith(expect.stringContaining("is ready on"));
  });

  it("managed host: toast says 'one more step' when the install leaves the harness needing auth", () => {
    // codex installs but still needs a login → readiness comes back
    // "needs-auth", not true. The toast must not claim "ready" (which would
    // contradict the sign-in row the checklist still shows).
    showToastMock.mockClear();
    vi.mocked(useInstallHarness).mockReturnValue({
      mutate: (harness: string, opts?: { onSuccess?: (r: unknown) => void }) =>
        opts?.onSuccess?.({
          object: "harness_install",
          harness,
          configured_harnesses: { "codex-native": "needs-auth" },
        }),
      isPending: false,
    } as unknown as ReturnType<typeof useInstallHarness>);
    renderLanding({
      harness_install_enabled: true,
      installable_harnesses: ["codex", "codex-native"],
    });
    breakSelectedHarness("a2", "codex-native", false, { sandbox_provider: "modal" });

    fireEvent.click(screen.getByTestId("new-chat-landing-harness-setup"));
    fireEvent.click(screen.getByTestId("harness-setup-install"));
    expect(showToastMock).toHaveBeenCalledWith(expect.stringContaining("one more step"));
    expect(showToastMock).not.toHaveBeenCalledWith(expect.stringContaining("is ready"));
  });

  it("managed host: shows a fallback message when the server published no steps for the spelling", () => {
    // Feature on, harness unconfigured, but no setup_steps for this spelling
    // (a1 = claude-native, which the stubbed useHarnessSetupSteps doesn't
    // cover). The dialog must not be an empty dead-end — it points at the CLI.
    renderLanding({
      harness_install_enabled: true,
      installable_harnesses: ["claude", "claude-native"],
    });
    breakSelectedHarness("a1", "claude-native", false, { sandbox_provider: "modal" });

    fireEvent.click(screen.getByTestId("new-chat-landing-harness-setup"));
    expect(screen.getByTestId("harness-setup-empty").textContent).toContain("omni setup");
    expect(screen.queryByTestId("harness-setup-install")).toBeNull();
  });

  it("falls back to the original setup guidance when the feature is off", () => {
    // Flag OFF (renderLanding default) → the pre-feature UI: the warning shows
    // the descriptive "run omni setup" message, NOT the "Set up" action or
    // dialog. This is the no-op-when-disabled contract.
    renderLanding();
    breakSelectedHarness("a2", "codex-native", "needs-auth");

    const warning = screen.getByTestId("new-chat-landing-harness-warning");
    expect(warning.textContent).toContain("codex login");
    // No "Set up" affordance and no dialog trigger when the feature is off.
    expect(screen.queryByTestId("new-chat-landing-harness-setup")).toBeNull();
  });

  it("suppresses the conflict banner once a git branch is named", async () => {
    useDirectorySessionsMock.mockReturnValue({
      data: [conv({ id: "s1", host_id: "host_1", workspace: "/Users/corey/repo" })],
    } as unknown as ReturnType<typeof useDirectorySessions>);
    useRunnerHealthMock.mockReturnValue(new Map([["s1", true]]));
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );
    // Name a git branch: that starts an isolated worktree, so the picked
    // directory is no longer shared and the picker must not warn.
    fireEvent.click(screen.getByTestId("new-chat-landing-branch-chip"));
    fireEvent.change(screen.getByTestId("new-chat-landing-branch-input"), {
      target: { value: "feature/x" },
    });
    fireEvent.click(screen.getByTestId("new-chat-landing-workspace-chip"));
    expect(screen.queryByTestId("workspace-picker-conflict")).toBeNull();
  });

  it.each([undefined, null, "other", "github"] as const)(
    "starts in an existing worktree regardless of provider metadata (%s)",
    async (remoteProvider) => {
      // The seeded repo has one linked worktree; the main tree is filtered out.
      useHostWorktreesMock.mockReturnValue({
        data: [
          {
            path: "/Users/corey/repo",
            branch: "main",
            is_main: true,
            detached: false,
            ...(remoteProvider === undefined ? {} : { remote_provider: remoteProvider }),
          },
          {
            path: "/Users/corey/repo-worktrees/feature-x",
            branch: "feature/x",
            is_main: false,
            detached: false,
            ...(remoteProvider === undefined ? {} : { remote_provider: remoteProvider }),
          },
        ],
      } as unknown as ReturnType<typeof useHostWorktrees>);
      authenticatedFetchMock.mockResolvedValue({
        ok: true,
        json: async () => ({ id: "conv_new" }),
      } as unknown as Response);
      renderLanding();
      await waitFor(() =>
        expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
      );

      // Open the worktree popover and select the one linked worktree.
      fireEvent.click(screen.getByTestId("new-chat-landing-branch-chip"));
      const popover = screen
        .getByTestId("new-chat-landing-worktree-dropdown")
        .closest('[data-slot="popover-content"]');
      expect(popover).toHaveClass(
        "flex",
        "max-h-[var(--radix-popover-content-available-height)]",
        "w-[min(20rem,calc(100vw-2rem))]",
        "flex-col",
        "overflow-hidden",
        "p-2",
      );
      expect(screen.getByRole("radiogroup", { name: "Choose a worktree" })).toHaveClass(
        "min-h-0",
        "flex-1",
      );
      expect(screen.getByTestId("new-chat-landing-no-worktree-option")).toHaveClass(
        "h-7",
        "shrink-0",
        "px-2",
        "py-[3px]",
        "text-ui",
        "leading-4",
      );
      expect(
        within(screen.getByTestId("new-chat-landing-no-worktree-option")).getByRole("radio"),
      ).not.toHaveClass("sr-only");
      expect(screen.getByTestId("new-chat-landing-worktree-heading")).toHaveClass(
        "px-2",
        "py-1",
        "text-xs",
        "leading-4",
      );
      expect(screen.getByTestId("new-chat-landing-worktree-section")).toHaveClass(
        "min-h-0",
        "flex-1",
      );
      const worktreeList = screen.getByTestId("new-chat-landing-worktree-dropdown");
      expect(worktreeList).not.toHaveClass("absolute", "top-full");
      expect(worktreeList).toHaveClass(
        "min-h-0",
        "max-h-80",
        "flex-1",
        "gap-px",
        "overflow-y-auto",
        "[scrollbar-width:thin]",
      );
      expect(worktreeList).not.toHaveClass(
        "max-h-[min(320px,calc(var(--radix-popover-content-available-height)-160px))]",
      );
      const options = screen.getAllByTestId("new-chat-landing-worktree-option");
      expect(options).toHaveLength(1); // main tree excluded
      expect(options[0].textContent).toContain("feature-x");
      expect(options[0]).toHaveClass("h-7", "shrink-0", "px-2", "py-[3px]", "text-ui", "leading-4");
      const worktreeRadio = within(options[0]).getByRole("radio");
      expect(worktreeRadio).not.toHaveClass("sr-only");
      fireEvent.click(worktreeRadio);

      await waitFor(() =>
        expect(screen.queryByTestId("new-chat-landing-worktree-dropdown")).toBeNull(),
      );
      expect(screen.getByTestId("new-chat-landing-branch-chip")).toHaveTextContent("feature-x");

      fireEvent.click(screen.getByTestId("new-chat-landing-branch-chip"));
      expect(screen.getByTestId("new-chat-landing-branch-input")).toHaveValue("");
      expect(screen.queryByTestId("new-chat-landing-existing-worktree-warning")).toBeNull();
      expect(
        within(screen.getByTestId("new-chat-landing-worktree-option")).getByRole("radio"),
      ).toBeChecked();

      fireEvent.change(screen.getByTestId("new-chat-landing-branch-input"), {
        target: { value: "feature/new-from-existing" },
      });
      const existingWorktreeRadio = within(
        screen.getByTestId("new-chat-landing-worktree-option"),
      ).getByRole("radio");
      expect(existingWorktreeRadio).not.toBeChecked();
      fireEvent.click(existingWorktreeRadio);

      await waitFor(() =>
        expect(screen.queryByTestId("new-chat-landing-worktree-dropdown")).toBeNull(),
      );
      fireEvent.click(screen.getByTestId("new-chat-landing-branch-chip"));
      expect(screen.getByTestId("new-chat-landing-branch-input")).toHaveValue("");

      fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
        target: { value: "work in the worktree" },
      });
      fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));

      await waitFor(() => expect(authenticatedFetchMock).toHaveBeenCalledTimes(1));
      const [, init] = authenticatedFetchMock.mock.calls[0];
      const body = JSON.parse((init as RequestInit).body as string) as {
        workspace?: string;
        git?: { branch_name: string; existing_worktree?: boolean; base_branch?: string };
      };
      // Workspace is bound straight to the worktree dir. The git block is in
      // bind mode (`existing_worktree`): no worktree is created, but the
      // worktree's branch rides along as `branch_name` so the sidebar shows it
      // and the delete flow can offer to remove it. No base_branch on a bind.
      expect(body.workspace).toBe("/Users/corey/repo-worktrees/feature-x");
      expect(body.git?.existing_worktree).toBe(true);
      expect(body.git?.branch_name).toBe("feature/x");
      expect(body.git?.base_branch).toBeUndefined();
    },
  );

  it("keeps branch controls visible while the worktree list owns constrained scrolling", async () => {
    useHostWorktreesMock.mockReturnValue({
      data: [
        {
          path: "/Users/corey/repo",
          branch: "main",
          is_main: true,
          detached: false,
        },
        ...Array.from({ length: 12 }, (_, index) => ({
          path: `/Users/corey/repo-worktrees/feature-${index}`,
          branch: `feature/${index}`,
          is_main: false,
          detached: false,
        })),
      ],
    } as unknown as ReturnType<typeof useHostWorktrees>);
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );

    fireEvent.click(screen.getByTestId("new-chat-landing-branch-chip"));
    const popover = screen
      .getByTestId("new-chat-landing-worktree-dropdown")
      .closest<HTMLElement>('[data-slot="popover-content"]');
    expect(popover).not.toBeNull();
    popover?.style.setProperty("--radix-popover-content-available-height", "240px");

    fireEvent.mouseDown(screen.getByTestId("new-chat-landing-branch-generate"));

    const radioGroup = screen.getByRole("radiogroup", { name: "Choose a worktree" });
    const worktreeList = screen.getByTestId("new-chat-landing-worktree-dropdown");
    const branchInput = screen.getByTestId("new-chat-landing-branch-input");
    const baseBranchInput = await screen.findByTestId("new-chat-landing-base-branch-input");
    expect(radioGroup).not.toContainElement(branchInput);
    expect(radioGroup).not.toContainElement(baseBranchInput);
    expect(branchInput.parentElement).toHaveClass("shrink-0");
    expect(baseBranchInput).toHaveClass("shrink-0");
    expect((branchInput as HTMLInputElement).value).toMatch(/^worktree-/);
    expect(worktreeList).toHaveClass("min-h-0", "flex-1", "overflow-y-auto");
  });

  it("creates a new worktree when New is typed after selecting an existing worktree", async () => {
    useHostWorktreesMock.mockReturnValue({
      data: [
        {
          path: "/Users/corey/repo-worktrees/feature-x",
          branch: "feature/x",
          is_main: false,
          detached: false,
        },
      ],
    } as unknown as ReturnType<typeof useHostWorktrees>);
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );

    fireEvent.click(screen.getByTestId("new-chat-landing-branch-chip"));
    fireEvent.click(
      within(screen.getByTestId("new-chat-landing-worktree-option")).getByRole("radio"),
    );
    await waitFor(() =>
      expect(screen.queryByTestId("new-chat-landing-worktree-dropdown")).toBeNull(),
    );

    fireEvent.click(screen.getByTestId("new-chat-landing-branch-chip"));
    expect(screen.getByTestId("new-chat-landing-branch-input")).toHaveValue("");
    expect(screen.queryByTestId("new-chat-landing-existing-worktree-warning")).toBeNull();

    fireEvent.change(screen.getByTestId("new-chat-landing-branch-input"), {
      target: { value: "feature/y" },
    });
    expect(screen.getByTestId("new-chat-landing-base-branch-input")).toBeInTheDocument();

    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "branch off" },
    });
    fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));

    await waitFor(() => expect(authenticatedFetchMock).toHaveBeenCalledTimes(1));
    const [, init] = authenticatedFetchMock.mock.calls[0];
    const body = JSON.parse((init as RequestInit).body as string) as {
      git?: { branch_name: string; existing_worktree?: boolean };
    };
    // A new worktree for the edited branch name is requested — this is a
    // create, not a bind, so `existing_worktree` is not set.
    expect(body.git?.branch_name).toBe("feature/y");
    expect(body.git?.existing_worktree).toBeUndefined();
  });

  it("announces and creates a new worktree branch from a detached worktree", async () => {
    localStorage.setItem(
      RECENT_KEY,
      JSON.stringify({ host_1: ["/Users/corey/repo-worktrees/review"] }),
    );
    useHostWorktreesMock.mockReturnValue({
      data: [
        {
          path: "/Users/corey/repo",
          branch: "main",
          is_main: true,
          detached: false,
        },
        {
          path: "/Users/corey/repo-worktrees/review",
          branch: null,
          is_main: false,
          detached: true,
        },
      ],
      isPlaceholderData: false,
    } as unknown as ReturnType<typeof useHostWorktrees>);
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    renderLanding();

    const worktreeTrigger = screen.getByTestId("new-chat-landing-branch-chip");
    await waitFor(() =>
      expect(worktreeTrigger).toHaveAccessibleName(
        "Existing detached worktree: /Users/corey/repo-worktrees/review",
      ),
    );

    fireEvent.click(worktreeTrigger);
    fireEvent.change(screen.getByTestId("new-chat-landing-branch-input"), {
      target: { value: "feature/from-detached" },
    });
    expect(worktreeTrigger).not.toHaveAttribute("title");

    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "branch from detached" },
    });
    fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));

    await waitFor(() => expect(authenticatedFetchMock).toHaveBeenCalledTimes(1));
    const [, init] = authenticatedFetchMock.mock.calls[0];
    const body = JSON.parse((init as RequestInit).body as string) as {
      git?: { branch_name: string; existing_worktree?: boolean };
    };
    expect(body.git?.branch_name).toBe("feature/from-detached");
    expect(body.git?.existing_worktree).toBeUndefined();
  });

  it("keeps existing worktree radios separate while a new branch is drafted", async () => {
    useHostWorktreesMock.mockReturnValue({
      data: [
        {
          path: "/Users/corey/repo-worktrees/feature-x",
          branch: "feature/x",
          is_main: false,
          detached: false,
        },
        {
          path: "/Users/corey/repo-worktrees/bugfix-login",
          branch: "bugfix/login",
          is_main: false,
          detached: false,
        },
      ],
    } as unknown as ReturnType<typeof useHostWorktrees>);
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );

    fireEvent.click(screen.getByTestId("new-chat-landing-branch-chip"));
    expect(screen.getAllByTestId("new-chat-landing-worktree-option")).toHaveLength(2);

    // Drafting a new branch does not repurpose or hide the existing-worktree
    // radio choices.
    fireEvent.change(screen.getByTestId("new-chat-landing-branch-input"), {
      target: { value: "bugfix" },
    });
    expect(screen.getAllByTestId("new-chat-landing-worktree-option")).toHaveLength(2);
    fireEvent.change(screen.getByTestId("new-chat-landing-branch-input"), {
      target: { value: "brand-new-branch" },
    });
    expect(screen.getByTestId("new-chat-landing-worktree-dropdown")).toBeVisible();
    expect(screen.getAllByTestId("new-chat-landing-worktree-option")).toHaveLength(2);
  });

  it("generates a unique worktree branch name and sends it on create", async () => {
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );

    fireEvent.click(screen.getByTestId("new-chat-landing-branch-chip"));
    // Clicking the generate button fills a "worktree-<hex>" name.
    fireEvent.mouseDown(screen.getByTestId("new-chat-landing-branch-generate"));
    const branchInput = screen.getByTestId("new-chat-landing-branch-input") as HTMLInputElement;
    expect(branchInput.value).toMatch(/^worktree-[0-9a-f]{8}$/);

    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "spin up a scratch worktree" },
    });
    fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));

    await waitFor(() => expect(authenticatedFetchMock).toHaveBeenCalledTimes(1));
    const [, init] = authenticatedFetchMock.mock.calls[0];
    const body = JSON.parse((init as RequestInit).body as string) as {
      git?: { branch_name: string };
    };
    // The generated name rides through as a new-worktree create.
    expect(body.git?.branch_name).toMatch(/^worktree-[0-9a-f]{8}$/);
  });

  it("shows no conflict banner when no live session shares the directory", async () => {
    // Default setup: no other directory sessions → nothing to warn about.
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );
    fireEvent.click(screen.getByTestId("new-chat-landing-workspace-chip"));
    expect(screen.queryByTestId("workspace-picker-conflict")).toBeNull();
  });

  it("opens the file browser from the working-directory menu", async () => {
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );
    // Clicking the chip shows recent locations first; Open folder enters the
    // full WorkspacePicker. The old WorkspacePathField remains gone.
    fireEvent.click(screen.getByTestId("new-chat-landing-workspace-chip"));
    expect(screen.queryByTestId("workspace-picker")).toBeNull();
    fireEvent.click(screen.getByTestId("new-chat-landing-workspace-open-folder"));
    expect(screen.getByTestId("workspace-picker")).toBeTruthy();
    expect(screen.queryByTestId("workspace-browse-toggle")).toBeNull();
    expect(screen.queryByTestId("workspace-path-input")).toBeNull();
  });

  it("commits the browsed working directory with Select", async () => {
    // The picker lists a child folder under the seeded workspace.
    useHostFilesystemMock.mockReturnValue({
      data: { entries: [fsEntry("/Users/corey/repo/src")], truncated: false },
      isLoading: false,
      error: null,
      isPlaceholderData: false,
    } as unknown as ReturnType<typeof useHostFilesystem>);
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );
    fireEvent.click(screen.getByTestId("new-chat-landing-workspace-chip"));
    fireEvent.click(screen.getByTestId("new-chat-landing-workspace-open-folder"));
    expect(screen.getByTestId("workspace-picker-select")).toBeTruthy();
    // Navigation is provisional until the explicit commit action.
    fireEvent.click(screen.getByTestId("workspace-picker-entry-src"));
    expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo");
    expect(screen.getByTestId("workspace-picker")).toBeTruthy();
    fireEvent.click(screen.getByTestId("workspace-picker-select"));
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("src"),
    );
  });

  it("hides the sandbox option when the server doesn't support managed sandboxes", () => {
    // Default renderLanding: managed_sandboxes_enabled false (the fail-closed
    // probe sentinel). The dropdown must not advertise a create path the
    // server would reject with "managed hosts are not configured".
    renderLanding();
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    // connect-host proves the menu actually opened — without it, a closed
    // menu would make the absence assertion below pass vacuously.
    expect(screen.getByTestId("new-chat-landing-connect-host")).toBeTruthy();
    expect(screen.getByText("My machines")).toBeTruthy();
    expect(screen.queryByTestId("new-chat-landing-sandbox-option")).toBeNull();
  });

  it("shows a disabled sandbox row with host-provided tooltip content when managed sandboxes are unavailable", async () => {
    setOmnigentHostConfig({
      docsLinks: { newSandbox: "Managed sandboxes are disabled in this workspace." },
    });
    renderLanding();
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    const disabledRow = screen.getByTestId("new-chat-landing-sandbox-option-disabled");
    expect(disabledRow).toBeTruthy();
    // Disabled helper row replaces the clickable sandbox option.
    expect(screen.queryByTestId("new-chat-landing-sandbox-option")).toBeNull();
    fireEvent.focus(screen.getByLabelText("Why New Sandbox is unavailable"));
    await waitFor(() =>
      expect(
        screen.getAllByText("Managed sandboxes are disabled in this workspace.").length,
      ).toBeGreaterThan(0),
    );
  });

  it("defaults to New Sandbox when the server supports managed sandboxes", async () => {
    // No clicks: the auto-select effect picks the FIRST menu option — the
    // sandbox — even though an online host (machine-1) exists. If this
    // regressed to host-first, the chip would read "machine-1".
    renderLanding({ managed_sandboxes_enabled: true });
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-host-chip").getAttribute("aria-label")).toContain(
        "New Sandbox",
      ),
    );
    // Sandbox mode chrome comes with the default: repository chip in,
    // workspace/worktree chips out.
    const contextBar = screen.getByTestId("new-chat-landing-workspace-controls");
    expect(contextBar).toContainElement(screen.getByTestId("new-chat-landing-repo-chip"));
    expect(screen.queryByTestId("new-chat-landing-workspace-chip")).toBeNull();
    expect(screen.queryByTestId("new-chat-landing-worktree-chip")).toBeNull();
  });

  it("defaults to New Sandbox when hosts load before the server info", async () => {
    const { rerenderWith } = renderLanding("loading");
    rerenderWith({ managed_sandboxes_enabled: true });
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-host-chip").getAttribute("aria-label")).toContain(
        "New Sandbox",
      ),
    );
  });

  it("labels the sandbox option with the server's provider name", async () => {
    // sandbox_provider drives the per-provider label. "modal" must read
    // "Modal Sandbox" on both the chip and the dropdown option — if the
    // label regressed to the generic "New Sandbox", the provider name
    // never reached the UI.
    renderLanding({ managed_sandboxes_enabled: true, sandbox_provider: "modal" });
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-host-chip").getAttribute("aria-label")).toContain(
        "Modal Sandbox",
      ),
    );
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    expect(screen.getByTestId("new-chat-landing-sandbox-option").textContent).toContain(
      "Modal Sandbox",
    );
  });

  it("defaults to New Sandbox when no hosts are connected and sandboxes are enabled", async () => {
    // The screenshot regression: zero hosts used to leave the chip stuck
    // on "No hosts" even though the sandbox option was one click away.
    mockHosts([]);
    renderLanding({ managed_sandboxes_enabled: true });
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-host-chip").getAttribute("aria-label")).toContain(
        "New Sandbox",
      ),
    );
    expect(
      screen.getByTestId("new-chat-landing-host-chip").getAttribute("aria-label"),
    ).not.toContain("No hosts");
  });

  it("switching between a host and the sandbox swaps the workspace chrome", async () => {
    renderLanding({ managed_sandboxes_enabled: true });
    // Sandbox is the default; switch to the host first so the test
    // exercises both directions of the toggle.
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-host-chip").getAttribute("aria-label")).toContain(
        "New Sandbox",
      ),
    );
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    // The sandbox option is pinned FIRST in the menu, above the host list —
    // DOCUMENT_POSITION_FOLLOWING means the host item comes after it.
    const sandboxOption = screen.getByTestId("new-chat-landing-sandbox-option");
    const hostItem = screen.getByTestId("new-chat-landing-host-host_1");
    expect(
      sandboxOption.compareDocumentPosition(hostItem) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    // Picking the host restores the workspace flow (file-browser chip,
    // worktree chip) — the sandbox default doesn't wedge the normal path.
    fireEvent.click(hostItem);
    await waitFor(() =>
      expect(
        screen.getByTestId("new-chat-landing-host-chip").getAttribute("aria-label"),
      ).not.toContain("Sandbox"),
    );
    expect(screen.getByTestId("new-chat-landing-workspace-chip")).toBeTruthy();
    expect(screen.getByTestId("new-chat-landing-branch-chip")).toBeVisible();
    expect(screen.queryByTestId("new-chat-landing-repo-chip")).toBeNull();
    // And back: selecting the sandbox clears the host pick and swaps the
    // chips again. The auto-select effect must not override this either.
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-sandbox-option"));
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-host-chip").getAttribute("aria-label")).toContain(
        "New Sandbox",
      ),
    );
    expect(screen.queryByTestId("new-chat-landing-workspace-chip")).toBeNull();
    expect(screen.queryByTestId("new-chat-landing-branch-chip")).toBeNull();
  });

  it("adds a GitHub repo from the picker with a branch", async () => {
    // enabled_connections has github + a connected /repos response → the picker renders
    // inside the repo chip and drives the same URL/branch state as the
    // free-text fields.
    authenticatedFetchMock.mockImplementation(((input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url === "/v1/connections/github/repos") {
        return Promise.resolve({
          ok: true,
          json: async () => ({
            connected: true,
            repos: [
              {
                full_name: "octo/hello",
                clone_url: "https://github.com/octo/hello.git",
                default_branch: "main",
                private: false,
                pushed_at: "2026-07-28T00:00:00Z",
              },
            ],
          }),
        } as unknown as Response);
      }
      if (url.startsWith("/v1/connections/github/repos/octo/hello/branches")) {
        return Promise.resolve({
          ok: true,
          json: async () => ({ connected: true, branches: ["main", "dev"] }),
        } as unknown as Response);
      }
      return Promise.resolve({ ok: true, json: async () => ({}) } as unknown as Response);
    }) as unknown as typeof authenticatedFetch);

    renderLanding({ managed_sandboxes_enabled: true, enabled_connections: ["github"] });
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-host-chip").getAttribute("aria-label")).toContain(
        "New Sandbox",
      ),
    );

    fireEvent.click(screen.getByTestId("new-chat-landing-repo-chip"));
    // Open the "Add repository" combobox, filter by typing, then pick the repo.
    fireEvent.click(await screen.findByTestId("new-chat-landing-repo-select"));
    fireEvent.change(await screen.findByTestId("new-chat-landing-repo-search"), {
      target: { value: "hello" },
    });
    fireEvent.click(await screen.findByRole("option", { name: /octo\/hello/ }));

    // Picking the repo adds it as a row; the chip reflects the single pick using
    // the server's clone-dir naming.
    const row = await screen.findByTestId("new-chat-landing-repo-row");
    expect(row.textContent).toContain("octo/hello");
    expect(screen.getByTestId("new-chat-landing-repo-chip").textContent).toContain("hello");

    // The row's branches load into a searchable branch combobox; open it, wait
    // for the async list, then choosing one updates the chip label.
    fireEvent.click(await screen.findByTestId("new-chat-landing-repo-branch-select"));
    fireEvent.click(await screen.findByRole("option", { name: "dev" }));
    expect(screen.getByTestId("new-chat-landing-repo-chip").textContent).toContain("hello#dev");
  });

  it("hides the GitHub repo picker when the GitHub App is disabled", async () => {
    renderLanding({ managed_sandboxes_enabled: true, enabled_connections: [] });
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-host-chip").getAttribute("aria-label")).toContain(
        "New Sandbox",
      ),
    );
    fireEvent.click(screen.getByTestId("new-chat-landing-repo-chip"));
    // The free-text URL input is present; the connected-account picker is not.
    await screen.findByTestId("new-chat-landing-repo-input");
    expect(screen.queryByTestId("new-chat-landing-repo-select")).toBeNull();
  });

  it("creates a managed session with a minted host_id and no workspace and no provisioning subtext", async () => {
    // Controlled promise so the in-flight state is observable
    // deterministically before the create resolves.
    let resolveCreate!: (res: Response) => void;
    authenticatedFetchMock.mockReturnValue(
      new Promise<Response>((resolve) => {
        resolveCreate = resolve;
      }),
    );
    renderLanding({ managed_sandboxes_enabled: true, request_managed_sandbox_host_id: true });
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-sandbox-option"));
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "audit the repo" },
    });
    fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));
    await waitFor(() => expect(authenticatedFetchMock).toHaveBeenCalledTimes(1));
    // The managed create is non-blocking server-side and the session
    // page owns all launch progress — the landing page must NOT show
    // sandbox-specific pending copy (a regression here re-introduces
    // the "Provisioning sandbox…" subtext that delayed the perceived
    // navigation), and no error either.
    expect(screen.queryByTestId("new-chat-landing-provisioning")).toBeNull();
    expect(screen.queryByTestId("new-chat-landing-error")).toBeNull();
    // The payload is the managed shape: host_type only. host_id/workspace
    // would be 422-rejected by the server schema, and git requires host_id.
    const [url, init] = authenticatedFetchMock.mock.calls[0];
    expect(url).toBe("/v1/sessions");
    const body = JSON.parse((init as RequestInit).body as string) as Record<string, unknown>;
    expect(body.host_type).toBe("managed");
    expect(body.agent_id).toBe("a1");
    expect(body.host_id).toMatch(/^[0-9a-f]{32}$/);
    expect("workspace" in body).toBe(false);
    expect("git" in body).toBe(false);
    resolveCreate({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    // The resolved create navigates without surfacing an error.
    await waitFor(() => expect(screen.queryByTestId("new-chat-landing-error")).toBeNull());
  });

  it.each([undefined, true])(
    "includes managed first input only when the server accepts it durably (%s)",
    async (durableInitialInput) => {
      renderLanding({
        managed_sandboxes_enabled: true,
        durable_initial_input: durableInitialInput,
      });
      const { body } = await submitAndReadBody("finish after I close the tab");
      expect(body.host_type).toBe("managed");
      expect(body.initial_items).toBeUndefined();
      expect(body.initial_input).toEqual(
        durableInitialInput
          ? {
              type: "message",
              data: {
                role: "user",
                content: [{ type: "input_text", text: "finish after I close the tab" }],
              },
            }
          : undefined,
      );
    },
  );

  it("uploads managed first-message files in the create request", async () => {
    renderLanding({ managed_sandboxes_enabled: true, durable_initial_input: true });
    const file = new File(["saved context"], "context.txt", { type: "text/plain" });
    fireEvent.change(screen.getByTestId("new-chat-landing-file-input"), {
      target: { files: [file] },
    });
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "use the attachment" },
    });
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await waitFor(() =>
      expect(authenticatedFetchMock.mock.calls.some(([url]) => url === "/v1/sessions")).toBe(true),
    );
    const [, init] = authenticatedFetchMock.mock.calls.find(([url]) => url === "/v1/sessions")!;
    const form = (init as RequestInit).body as FormData;
    expect(form).toBeInstanceOf(FormData);
    expect(form.getAll("initial_files")).toEqual([file]);
    expect(JSON.parse(form.get("metadata") as string)).toMatchObject({
      host_type: "managed",
      initial_input: { type: "message", data: { role: "user" } },
    });
    expect(new Headers(init?.headers).has("Content-Type")).toBe(false);
  });

  it("shows the default hero heading in the normal new-session flow (no project)", async () => {
    // Without a `?project=` param the session is unfiled — the hero keeps its
    // generic prompt, and there is no project chip in the tray.
    renderLanding();

    await screen.findByTestId("new-chat-landing-input");
    expect(screen.getByRole("heading", { name: /What should we build\?/ })).toHaveClass(
      "text-3xl",
      "font-normal",
    );
    expect(screen.queryByTestId("new-chat-landing-project-chip")).toBeNull();
  });

  it.each(["Welcome to your workspace", ""])(
    "respects an explicit deployment heading %j",
    async (heading) => {
      renderLanding({
        branding: {
          app_name: null,
          heading,
          logos: { main: null, loading: null, favicon: null },
          powered_by: false,
        },
      });
      await screen.findByTestId("new-chat-landing-input");
      if (heading) expect(screen.getByRole("heading", { level: 1 }).textContent).toBe(heading);
      else expect(screen.queryByRole("heading", { level: 1 })).toBeNull();
      // An empty heading hides only the text; the brand logo still shows.
      const greetingHeader = document.querySelector(".new-session-home-heading");
      expect(greetingHeader).not.toBeNull();
      expect(greetingHeader!.querySelector("svg, img")).not.toBeNull();
    },
  );

  it("sends the background-title opt-out header on direct session creation", async () => {
    localStorage.setItem(BACKGROUND_SESSION_TITLES_STORAGE_KEY, "off");
    renderLanding();
    await screen.findByTestId("new-chat-landing-input");

    await submitAndReadBody("explain the nature of time");

    const createCall = authenticatedFetchMock.mock.calls.find(([url]) => url === "/v1/sessions")!;
    const init = createCall[1] as RequestInit;
    expect(new Headers(init.headers).get("X-Omnigent-Background-Session-Titles")).toBe("off");
  });

  it("files a pre-selected project, and invalidates project sessions", async () => {
    useProjectsMock.mockReturnValue({
      ...SUCCESS_QUERY_STATE,
      data: [{ id: "p_docs", name: "docs" }],
    });
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as Response);
    const invalidateSpy = vi.spyOn(QueryClient.prototype, "invalidateQueries");
    // A `?project=` landing (e.g. via the sidebar's per-project pencil) names the
    // project in the hero heading rather than a tray chip.
    renderLanding({}, "/?project=docs");

    await waitFor(() => expect(screen.getByText("docs")).toBeTruthy());

    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "write the docs" },
    });
    fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));

    await waitFor(() => expect(authenticatedFetchMock).toHaveBeenCalledTimes(1));
    expect(authenticatedFetchMock.mock.calls[0][0]).toBe("/v1/sessions");
    const createBody = JSON.parse(
      (authenticatedFetchMock.mock.calls[0][1] as RequestInit).body as string,
    );
    expect(createBody.project_id).toBe("p_docs");
    expect(createBody.labels ?? {}).not.toHaveProperty("omni_project");

    // The target folder fetches its own paginated list (useProjectSessions),
    // so filing the new session must invalidate it — otherwise the row only
    // appears after a manual refresh.
    await waitFor(() =>
      expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["project-sessions"] }),
    );
    invalidateSpy.mockRestore();
  });

  it("names the project in the hero heading from the ?project= query param", async () => {
    // The sidebar's per-project "new session" pencil lands here with the
    // project pre-selected — the hero heading reflects it with no interaction.
    useProjectsMock.mockReturnValue({
      ...SUCCESS_QUERY_STATE,
      data: [{ id: "p_sprint", name: "Sprint 42" }],
    });
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as Response);
    renderLanding({}, "/?project=Sprint%2042");

    await waitFor(() => expect(screen.getByText("Sprint 42")).toBeTruthy());

    // Creating a session files it under that pre-filled project.
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "kick off the sprint" },
    });
    fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));

    await waitFor(() => expect(authenticatedFetchMock).toHaveBeenCalledTimes(1));
    const createBody = JSON.parse(
      (authenticatedFetchMock.mock.calls[0][1] as RequestInit).body as string,
    );
    expect(createBody.project_id).toBe("p_sprint");
  });

  it("clamps a long project name in the hero heading so it can't overflow the row", async () => {
    // Project names are capped at 100 chars server-side, which at text-3xl is
    // far wider than the centered container. The heading must wrap + clamp
    // rather than render at full width on one line (jsdom can't lay out, so we
    // assert the class contract that guards this — dropping any of these would
    // regress to the overflow the old max-w-32 chip prevented).
    const longName = "A".repeat(100);
    renderLanding({}, `/?project=${encodeURIComponent(longName)}`);

    const heading = await screen.findByRole("heading", { level: 1 });
    expect(heading.textContent).toBe(longName);
    // min-w-0 lets the heading shrink inside the flex row; line-clamp-2 +
    // break-words wrap/ellipsize instead of overflowing.
    expect(heading.className).toContain("min-w-0");
    expect(heading.className).toContain("line-clamp-2");
    expect(heading.className).toContain("break-words");
  });

  it.each([
    {
      name: "not-configured OmnigentError",
      status: 400,
      body: { error: { message: "managed hosts are not configured on this server" } },
      expected: "managed hosts are not configured on this server",
    },
    {
      name: "online-poll timeout 502",
      status: 502,
      body: { detail: "managed host did not come online within 120s" },
      expected: "managed host did not come online within 120s",
    },
    {
      // Usually a duplicate of this create already holds the id; resending
      // would start a second session.
      name: "chosen host id conflict",
      status: 409,
      body: { error: { code: "already_exists", message: "host 0123 already exists" } },
      expected: "host 0123 already exists",
    },
  ])("surfaces the $name from a failed managed create", async ({ status, body, expected }) => {
    authenticatedFetchMock.mockResolvedValue({
      ok: false,
      status,
      json: async () => body,
    } as unknown as Response);
    renderLanding({ managed_sandboxes_enabled: true });
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-sandbox-option"));
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "audit the repo" },
    });
    fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));
    // The server's message lands verbatim in the error line (via
    // describeCreateError), and the pending copy is gone — the user sees
    // why provisioning failed, not a silent reset.
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-error").textContent).toContain(expected),
    );
    expect(screen.queryByTestId("new-chat-landing-provisioning")).toBeNull();
    expect(authenticatedFetchMock).toHaveBeenCalledTimes(1);
  });

  it.each([true, false])(
    "chooses the sandbox host's id only on a server that accepts it (%s)",
    async (accepts) => {
      authenticatedFetchMock.mockResolvedValue({
        ok: true,
        json: async () => ({ id: "conv_new" }),
      } as unknown as Response);
      renderLanding({
        managed_sandboxes_enabled: true,
        sandbox_provider: "modal",
        request_managed_sandbox_host_id: accepts,
      });
      fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
        target: { value: "audit the repo" },
      });
      expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled();
      fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));
      await waitFor(() => expect(authenticatedFetchMock).toHaveBeenCalledTimes(1));
      const [, init] = authenticatedFetchMock.mock.calls[0];
      const body = JSON.parse((init as RequestInit).body as string) as Record<string, unknown>;
      expect(body.host_type).toBe("managed");
      if (accepts) {
        expect(body.host_id).toMatch(/^[0-9a-f]{32}$/);
      } else {
        expect("host_id" in body).toBe(false);
      }
    },
  );

  it("sends the added repositories as the managed workspaces list", async () => {
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    // The multi-repo picker only shows for a provider that declares the
    // capability; agent_sandbox does.
    renderLanding({
      managed_sandboxes_enabled: true,
      request_managed_sandbox_host_id: true,
      sandbox_provider: "agent_sandbox",
      sandbox_provider_capabilities: { agent_sandbox: { multi_repo: true } },
    });
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-sandbox-option"));
    // The repository chip replaces the file-browser workspace chip in
    // sandbox mode.
    fireEvent.click(screen.getByTestId("new-chat-landing-repo-chip"));
    // Paste two URLs and add each — they become sibling rows the server clones
    // in parallel; the chip shows the count.
    const paste = screen.getByTestId("new-chat-landing-repo-input");
    fireEvent.change(paste, { target: { value: "https://github.com/org/api" } });
    fireEvent.click(screen.getByTestId("new-chat-landing-repo-add"));
    fireEvent.change(paste, { target: { value: "https://github.com/org/web" } });
    fireEvent.click(screen.getByTestId("new-chat-landing-repo-add"));
    await waitFor(() => expect(screen.getAllByTestId("new-chat-landing-repo-row")).toHaveLength(2));
    expect(screen.getByTestId("new-chat-landing-repo-chip").textContent).toContain(
      "2 repositories",
    );
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "audit the repos" },
    });
    fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));
    await waitFor(() => expect(authenticatedFetchMock).toHaveBeenCalledTimes(1));
    const [, init] = authenticatedFetchMock.mock.calls[0];
    const body = JSON.parse((init as RequestInit).body as string) as Record<string, unknown>;
    // A list of Docker-build-context-style strings the server parses and clones
    // in parallel. host_id/git stay absent (422 otherwise).
    expect(body.workspaces).toEqual(["https://github.com/org/api", "https://github.com/org/web"]);
    expect(body.host_type).toBe("managed");
    expect(body.host_id).toMatch(/^[0-9a-f]{32}$/);
    expect("git" in body).toBe(false);
  });

  it("caps the picker at one repository for a single-repo provider", async () => {
    // A provider that doesn't declare multi_repo gets a single-repo picker: once
    // one repo is added, the add controls disappear so no second can be picked.
    renderLanding({
      managed_sandboxes_enabled: true,
      sandbox_provider: "modal",
      sandbox_provider_capabilities: { modal: { multi_repo: false } },
    });
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-sandbox-option"));
    fireEvent.click(screen.getByTestId("new-chat-landing-repo-chip"));
    fireEvent.change(screen.getByTestId("new-chat-landing-repo-input"), {
      target: { value: "https://github.com/org/api" },
    });
    fireEvent.click(screen.getByTestId("new-chat-landing-repo-add"));
    await screen.findByTestId("new-chat-landing-repo-row");
    // At the cap: the add controls (paste input included) are gone.
    expect(screen.queryByTestId("new-chat-landing-repo-input")).toBeNull();
    expect(screen.getAllByTestId("new-chat-landing-repo-row")).toHaveLength(1);
  });

  it("blocks submit when remembered repos exceed a single-repo provider's cap", async () => {
    // Two repos remembered from a prior multi-repo session seed the picker; on a
    // single-repo provider they're over cap, so submit is blocked (with a
    // warning) rather than 422'd after the session row is created.
    localStorage.setItem(
      "omnigent:last-sandbox-repos",
      JSON.stringify([
        { url: "https://github.com/org/api", branch: "" },
        { url: "https://github.com/org/web", branch: "" },
      ]),
    );
    renderLanding({
      managed_sandboxes_enabled: true,
      sandbox_provider: "modal",
      sandbox_provider_capabilities: { modal: { multi_repo: false } },
    });
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-sandbox-option"));
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), { target: { value: "go" } });
    fireEvent.click(screen.getByTestId("new-chat-landing-repo-chip"));
    expect(screen.getByTestId("new-chat-landing-repo-overcap")).toBeInTheDocument();
    expect((screen.getByTestId("new-chat-landing-submit") as HTMLButtonElement).disabled).toBe(
      true,
    );
  });

  it("clears drafted sandbox repositories when remounting under another project", async () => {
    useProjectsMock.mockReturnValue({
      ...SUCCESS_QUERY_STATE,
      data: [
        { id: "proj_alpha", name: "Alpha" },
        { id: "proj_beta", name: "Beta" },
      ],
    });
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    // Project Alpha's composer: stage a sandbox repo, then navigate away
    // (unmount parks the selections in the module-scoped landing draft).
    renderLanding({ managed_sandboxes_enabled: true }, "/?project=Alpha");
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-sandbox-option"));
    fireEvent.click(screen.getByTestId("new-chat-landing-repo-chip"));
    fireEvent.change(screen.getByTestId("new-chat-landing-repo-input"), {
      target: { value: "https://github.com/org/alpha-repo" },
    });
    fireEvent.click(screen.getByTestId("new-chat-landing-repo-add"));
    await screen.findByTestId("new-chat-landing-repo-row");
    // Unmount WITHOUT resetting the draft — the leak under test rides in it.
    cleanup();

    // Project Beta's composer: the selections compose the managed create's
    // workspaces, so Alpha's repo must not survive — otherwise Beta's sandbox
    // silently clones another project's repository.
    renderLanding({ managed_sandboxes_enabled: true }, "/?project=Beta");
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-repo-chip")).toHaveTextContent("Repository"),
    );
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "start fresh" },
    });
    fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));
    await waitFor(() =>
      expect(authenticatedFetchMock.mock.calls.some(([url]) => url === "/v1/sessions")).toBe(true),
    );
    const [, init] = authenticatedFetchMock.mock.calls.find(([url]) => url === "/v1/sessions")!;
    const body = JSON.parse((init as RequestInit).body as string) as Record<string, unknown>;
    expect(body.host_type).toBe("managed");
    // No selections carried over → an empty workspaces list (empty server-created
    // workspace), not Alpha's repo.
    expect(body.workspaces).toEqual([]);
  });

  it.each([true, false, undefined, "provider-opt-out"])(
    "uses only selections advertised by the server and provider (%s)",
    async (enabled) => {
      const profile = {
        id: "large",
        name: "Large workspace",
        description: "For builds",
        provider: "agent_sandbox",
        revision: "revision-1",
      };
      vi.mocked(fetchSandboxProfiles).mockResolvedValue({
        profiles: [profile, { ...profile, id: "other", name: "Other provider", provider: "modal" }],
        managed_providers: ["agent_sandbox", "modal"],
        next_cursor: null,
      });
      authenticatedFetchMock.mockResolvedValue(
        new Response(JSON.stringify({ id: "conv_profile" })),
      );
      renderLanding({
        features: { sandbox_profiles: true },
        managed_sandboxes_enabled: true,
        sandbox_provider: "agent_sandbox",
        sandbox_providers: ["agent_sandbox"],
      });
      fireEvent.click(
        await screen.findByRole("button", { name: "Sandbox profile: Choose profile" }),
      );
      expect(screen.queryByText("Other provider")).toBeNull();
      fireEvent.click(screen.getByText("Large workspace"));
      await waitFor(() => expect(screen.queryByText("Loading sandbox profiles…")).toBeNull());
      cleanup();
      vi.mocked(fetchSandboxProfiles).mockClear();
      if (enabled === "provider-opt-out") {
        vi.mocked(fetchSandboxProfiles).mockResolvedValue({
          profiles: [],
          managed_providers: [],
          next_cursor: null,
        });
      }
      const { client } = renderLanding({
        managed_sandboxes_enabled: true,
        sandbox_provider: "agent_sandbox",
        sandbox_providers: ["agent_sandbox"],
        features:
          enabled === undefined
            ? {}
            : { sandbox_profiles: enabled === true || enabled === "provider-opt-out" },
      });
      if (enabled === true) {
        expect(
          await screen.findByRole("button", { name: "Sandbox profile: Large workspace" }),
        ).toBeVisible();
      } else {
        await waitFor(() =>
          expect(screen.queryByRole("button", { name: /Sandbox profile:/ })).toBeNull(),
        );
      }
      fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
        target: { value: "build the project" },
      });
      if (enabled === "provider-opt-out") {
        let rejectRefresh!: (reason: Error) => void;
        vi.mocked(fetchSandboxProfiles).mockImplementation(
          () =>
            new Promise((_resolve, reject) => {
              rejectRefresh = reject;
            }),
        );
        const refresh = client.refetchQueries({ queryKey: SANDBOX_PROFILES_QUERY_KEY });
        await waitFor(() => expect(fetchSandboxProfiles).toHaveBeenCalledTimes(2));
        expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled();
        await act(async () => {
          rejectRefresh(new Error("Catalog unavailable"));
          await refresh;
        });
        expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled();
        expect(screen.queryByRole("button", { name: /Sandbox profile:/ })).toBeNull();
      }
      fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));
      await waitFor(() => expect(authenticatedFetchMock).toHaveBeenCalledTimes(1));
      const body = JSON.parse(authenticatedFetchMock.mock.calls[0][1]?.body as string);
      expect(body.host_type).toBe("managed");
      if (enabled === true) {
        expect(body).toMatchObject({
          sandbox_profile_id: "large",
          sandbox_profile_revision: "revision-1",
        });
      } else {
        expect(body).not.toHaveProperty("sandbox_profile_id");
        expect(body).not.toHaveProperty("sandbox_profile_revision");
      }
      if (enabled === true || enabled === "provider-opt-out")
        expect(fetchSandboxProfiles).toHaveBeenCalledWith(
          "agent_sandbox",
          expect.objectContaining({ signal: expect.any(AbortSignal) }),
        );
      else expect(fetchSandboxProfiles).not.toHaveBeenCalled();
    },
  );

  it.each([false, true])(
    "launches with an explicit profile revision (attachments=%s)",
    async (attachments) => {
      const profile = {
        id: "large",
        name: "Large workspace",
        description: "For builds",
        provider: "agent_sandbox",
        revision: "revision-1",
      };
      vi.mocked(fetchSandboxProfiles).mockResolvedValue({
        profiles: [profile, { ...profile, id: "other", name: "Other provider", provider: "modal" }],
        managed_providers: ["agent_sandbox", "modal"],
        next_cursor: null,
      });
      authenticatedFetchMock.mockResolvedValue(
        new Response(JSON.stringify({ id: "conv_profile" })),
      );
      renderLanding({
        features: { sandbox_profiles: true },
        managed_sandboxes_enabled: true,
        sandbox_provider: "agent_sandbox",
        sandbox_providers: ["agent_sandbox", "modal"],
        durable_initial_input: attachments,
      });
      const picker = await screen.findByRole("button", {
        name: "Sandbox profile: Choose profile",
      });
      expect(fetchSandboxProfiles).toHaveBeenCalledWith(
        "agent_sandbox",
        expect.objectContaining({ signal: expect.any(AbortSignal) }),
      );
      fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
        target: { value: "build the project" },
      });
      expect(screen.getByText("Choose a sandbox profile to continue.")).toBeVisible();
      expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled();
      fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));
      expect(authenticatedFetchMock).not.toHaveBeenCalled();
      fireEvent.click(picker);
      expect(screen.queryByRole("option", { name: /^Default/ })).toBeNull();
      expect(screen.queryByText("Other provider")).toBeNull();
      fireEvent.click(screen.getByText("Large workspace"));
      await waitFor(() => expect(screen.queryByText("Loading sandbox profiles…")).toBeNull());
      if (!attachments) {
        fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
        fireEvent.click(screen.getByTestId("new-chat-landing-sandbox-option-modal"));
        expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled();
        fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));
        expect(authenticatedFetchMock).not.toHaveBeenCalled();
        expect(
          await screen.findByRole("button", { name: "Sandbox profile: Choose profile" }),
        ).toBeVisible();
        expect(fetchSandboxProfiles).toHaveBeenCalledWith(
          "modal",
          expect.objectContaining({ signal: expect.any(AbortSignal) }),
        );
        fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
        fireEvent.click(screen.getByTestId("new-chat-landing-sandbox-option"));
        // Back on the first provider, the profile picked there is picked again.
        expect(
          await screen.findByRole("button", { name: "Sandbox profile: Large workspace" }),
        ).toBeVisible();
        await waitFor(() => expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled());
      }
      const file = new File(["build context"], "context.txt", { type: "text/plain" });
      if (attachments)
        fireEvent.change(screen.getByTestId("new-chat-landing-file-input"), {
          target: { files: [file] },
        });
      expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled();
      fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));
      await waitFor(() => expect(authenticatedFetchMock).toHaveBeenCalledTimes(1));
      const request = authenticatedFetchMock.mock.calls[0][1]!;
      const body = JSON.parse(
        attachments
          ? ((request.body as FormData).get("metadata") as string)
          : (request.body as string),
      );
      if (attachments) expect((request.body as FormData).getAll("initial_files")).toEqual([file]);
      expect(body).toMatchObject({
        host_type: "managed",
        sandbox_provider: "agent_sandbox",
        sandbox_profile_id: "large",
        sandbox_profile_revision: "revision-1",
      });
    },
  );

  it("opens the next composer on the profile last picked", async () => {
    const profile = {
      id: "large",
      name: "Large workspace",
      description: "For builds",
      provider: "agent_sandbox",
      revision: "revision-1",
    };
    vi.mocked(fetchSandboxProfiles).mockResolvedValue({
      profiles: [profile, { ...profile, id: "small", name: "Small workspace" }],
      managed_providers: ["agent_sandbox"],
      default_profile_ids: { agent_sandbox: "small" },
      next_cursor: null,
    });
    authenticatedFetchMock.mockResolvedValue(new Response(JSON.stringify({ id: "conv_profile" })));
    const info = {
      features: { sandbox_profiles: true },
      managed_sandboxes_enabled: true,
      sandbox_provider: "agent_sandbox",
      sandbox_providers: ["agent_sandbox"],
    };
    renderLanding(info);
    fireEvent.click(
      await screen.findByRole("button", { name: "Sandbox profile: Small workspace" }),
    );
    fireEvent.click(screen.getByText("Large workspace"));
    cleanup();
    // A fresh composer, not this one's draft.
    resetLandingDraft();

    renderLanding(info);
    expect(
      await screen.findByRole("button", { name: "Sandbox profile: Large workspace" }),
    ).toBeVisible();
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "build it again" },
    });
    await waitFor(() => expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled());
    fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));
    await waitFor(() => expect(authenticatedFetchMock).toHaveBeenCalledTimes(1));
    expect(JSON.parse(authenticatedFetchMock.mock.calls[0][1]?.body as string)).toMatchObject({
      sandbox_profile_id: "large",
      sandbox_profile_revision: "revision-1",
    });
  });

  it.each([403, 409])(
    "refreshes rejected profile choices after HTTP %s without silently reselecting",
    async (status) => {
      const profile = {
        id: "large",
        name: "Large workspace",
        description: "",
        provider: "agent_sandbox",
        revision: "revision-1",
      };
      const catalog = {
        profiles: [profile],
        managed_providers: ["agent_sandbox"],
        next_cursor: null,
      };
      vi.mocked(fetchSandboxProfiles).mockResolvedValue(catalog);
      authenticatedFetchMock.mockResolvedValueOnce(
        new Response(JSON.stringify({ detail: "Choose a sandbox profile again." }), { status }),
      );
      renderLanding({
        features: { sandbox_profiles: true },
        managed_sandboxes_enabled: true,
        sandbox_provider: "agent_sandbox",
      });
      fireEvent.click(
        await screen.findByRole("button", { name: "Sandbox profile: Choose profile" }),
      );
      fireEvent.click(screen.getByRole("option", { name: "Large workspace" }));
      await waitFor(() => expect(screen.queryByText("Loading sandbox profiles…")).toBeNull());
      fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
        target: { value: "build" },
      });
      const refreshed = {
        ...profile,
        id: status === 403 ? "replacement" : profile.id,
        revision: "revision-2",
      };
      let resolveCatalog!: (value: typeof catalog) => void;
      const pendingCatalog = new Promise<typeof catalog>((resolve) => {
        resolveCatalog = resolve;
      });
      vi.mocked(fetchSandboxProfiles).mockImplementation(() => pendingCatalog);
      fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));
      await waitFor(() => expect(resolveCatalog).toBeDefined());
      expect(await screen.findByTestId("new-chat-landing-error")).toHaveTextContent(
        "Choose a sandbox profile again.",
      );
      expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled();
      resolveCatalog({ ...catalog, profiles: [refreshed] });
      await screen.findByText(
        "This profile changed or is unavailable. Choose a profile again before launching.",
      );
      expect(screen.getByTestId("new-chat-landing-input")).toHaveValue("build");
      fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));
      expect(authenticatedFetchMock).toHaveBeenCalledTimes(1);
      fireEvent.click(screen.getByRole("button", { name: "Sandbox profile: Large workspace" }));
      fireEvent.click(screen.getByRole("option", { name: "Large workspace" }));
      await waitFor(() => expect(screen.queryByText("Loading sandbox profiles…")).toBeNull());
      authenticatedFetchMock.mockResolvedValueOnce(
        new Response(JSON.stringify({ id: "conv_profile" })),
      );
      fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));
      await waitFor(() => expect(authenticatedFetchMock).toHaveBeenCalledTimes(2));
      expect(JSON.parse(authenticatedFetchMock.mock.calls[1][1]!.body as string)).toMatchObject({
        sandbox_provider: "agent_sandbox",
        sandbox_profile_id: refreshed.id,
        sandbox_profile_revision: "revision-2",
      });
    },
  );

  it("blocks sandbox launches on a catalog error while allowing host fallback", async () => {
    vi.mocked(fetchSandboxProfiles).mockRejectedValue(new Error("Unavailable"));
    renderLanding({
      features: { sandbox_profiles: true },
      managed_sandboxes_enabled: true,
      sandbox_provider: "agent_sandbox",
    });
    await screen.findByRole("button", { name: "Sandbox profile: Profiles unavailable" });
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), { target: { value: "build" } });
    expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled();
    fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));
    expect(authenticatedFetchMock).not.toHaveBeenCalled();
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-host-host_1"));
    expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled();
  });

  it("carries the picked provider in the managed create when several are offered", async () => {
    // A multi-provider server renders one row per provider. Picking the
    // second (non-default) row must ride into the POST as sandbox_provider,
    // so the server launches on it rather than the deployment default.
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    renderLanding({
      managed_sandboxes_enabled: true,
      sandbox_provider: "modal",
      sandbox_providers: ["modal", "e2b"],
    });
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-sandbox-option-e2b"));
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "audit the repo" },
    });
    expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled();
    fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));
    await waitFor(() => expect(authenticatedFetchMock).toHaveBeenCalledTimes(1));
    const [, init] = authenticatedFetchMock.mock.calls[0];
    const body = JSON.parse((init as RequestInit).body as string) as Record<string, unknown>;
    expect(body.host_type).toBe("managed");
    expect(body.sandbox_provider).toBe("e2b");
  });

  it("reopens on the last-picked provider and highlights its row", async () => {
    // The sticky pick: choosing e2b persists it, so a fresh landing (module
    // draft reset, storage kept) reselects e2b and lights its row up rather
    // than falling back to the default (modal) first row.
    const first = renderLanding({
      managed_sandboxes_enabled: true,
      sandbox_provider: "modal",
      sandbox_providers: ["modal", "e2b"],
    });
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-sandbox-option-e2b"));
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-host-chip").getAttribute("aria-label")).toContain(
        "E2B Sandbox",
      ),
    );
    first.unmount();
    resetLandingDraft();

    renderLanding({
      managed_sandboxes_enabled: true,
      sandbox_provider: "modal",
      sandbox_providers: ["modal", "e2b"],
    });
    // The chip reflects the sticky provider, not the default.
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-host-chip").getAttribute("aria-label")).toContain(
        "E2B Sandbox",
      ),
    );
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    // The e2b row carries the active highlight; modal does not.
    expect(
      screen.getByTestId("new-chat-landing-sandbox-option-e2b").getAttribute("data-active"),
    ).toBe("true");
    expect(
      screen.getByTestId("new-chat-landing-sandbox-option").getAttribute("data-active"),
    ).toBeNull();
  });

  it("shows host-provided git credentials tooltip content in the sandbox repo popover", async () => {
    setOmnigentHostConfig({
      docsLinks: { databricksGitCredentials: "Use Databricks Git credentials before cloning." },
    });
    renderLanding({ managed_sandboxes_enabled: true });
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-host-chip").getAttribute("aria-label")).toContain(
        "New Sandbox",
      ),
    );
    fireEvent.click(screen.getByTestId("new-chat-landing-repo-chip"));
    const helpButton = screen.getByLabelText("How to set up Databricks git credentials");
    expect(helpButton).toBeTruthy();
    fireEvent.focus(helpButton);
    await waitFor(() =>
      expect(
        screen.getAllByText("Use Databricks Git credentials before cloning.").length,
      ).toBeGreaterThan(0),
    );
  });

  it("blocks submit until a pending repository URL is added or cleared", async () => {
    const user = userEvent.setup();
    renderLanding({ managed_sandboxes_enabled: true });
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-sandbox-option"));
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "do something" },
    });
    const submit = screen.getByTestId("new-chat-landing-submit") as HTMLButtonElement;
    // No repo at all is a valid sandbox create (empty workspace).
    expect(submit.disabled).toBe(false);
    fireEvent.click(screen.getByTestId("new-chat-landing-repo-chip"));
    // An unfinished URL must be resolved instead of silently omitted.
    fireEvent.change(screen.getByTestId("new-chat-landing-repo-input"), {
      target: { value: "org/repo" },
    });
    expect(screen.getByTestId("new-chat-landing-repo-add")).toBeDisabled();
    expect(submit.disabled).toBe(true);
    async function assertPendingUrlReopens(attempt: () => void): Promise<void> {
      await user.keyboard("{Escape}");
      await waitFor(() => expect(screen.queryByTestId("new-chat-landing-repo-input")).toBeNull());
      attempt();
      const pendingInput = await screen.findByTestId("new-chat-landing-repo-input");
      expect(pendingInput).toHaveValue("org/repo");
      await waitFor(() => expect(pendingInput).toHaveFocus());
      expect(submit).toBeDisabled();
    }
    await assertPendingUrlReopens(() =>
      fireEvent.pointerDown(submit.parentElement!, { pointerType: "mouse", button: 0 }),
    );
    await assertPendingUrlReopens(() => fireEvent.keyDown(submit.parentElement!, { key: "Enter" }));
    await assertPendingUrlReopens(() =>
      fireEvent.submit(screen.getByTestId("new-chat-landing-composer")),
    );
    fireEvent.change(screen.getByTestId("new-chat-landing-repo-input"), {
      target: { value: "" },
    });
    expect(submit.disabled).toBe(false);
    // A valid URL enables Add; adding it enables submit.
    fireEvent.change(screen.getByTestId("new-chat-landing-repo-input"), {
      target: { value: "https://github.com/org/repo" },
    });
    expect(screen.getByTestId("new-chat-landing-repo-add")).toBeEnabled();
    expect(submit.disabled).toBe(true);
    fireEvent.click(screen.getByTestId("new-chat-landing-repo-add"));
    await screen.findByTestId("new-chat-landing-repo-row");
    expect(submit.disabled).toBe(false);
    fireEvent.change(screen.getByRole("textbox", { name: "Branch for repo" }), {
      target: { value: "feature#invalid" },
    });
    expect(submit).toBeDisabled();
    await user.keyboard("{Escape}");
    await waitFor(() =>
      expect(screen.queryByRole("textbox", { name: "Branch for repo" })).toBeNull(),
    );
    fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));
    const branchInput = await screen.findByRole("textbox", { name: "Branch for repo" });
    await waitFor(() => expect(branchInput).toHaveFocus());
    fireEvent.change(branchInput, { target: { value: "b".repeat(256) } });
    expect(submit).toBeDisabled();
    expect(branchInput).toHaveAccessibleDescription(
      "Repository URL and branch must be at most 256 characters together.",
    );
    fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));
    expect(authenticatedFetchMock).not.toHaveBeenCalled();
    expect(branchInput).toHaveFocus();
    fireEvent.change(branchInput, { target: { value: "feature/valid" } });
    expect(submit).toBeEnabled();
  });
});

// Bundled and host skills can be selected before a session exists.
describe("NewChatLandingScreen Cursor launch-time models", () => {
  const CURSOR_SOURCE = { kind: "subscription", label: "Subscription", name: "cursor-agent" };
  const CURSOR_AGENT: AvailableAgent = {
    id: "a_cursor",
    name: "cursor-native-ui",
    display_name: "Cursor",
    description: null,
    harness: "cursor-native",
    skills: [],
  };
  // Stable per-host results: the picker's reseed effects key on their identity.
  const HOST_1_CURSOR_MODELS = {
    ...SUCCESS_QUERY_STATE,
    data: [
      { id: "auto", displayName: "Auto", isDefault: true, source: CURSOR_SOURCE },
      { id: "grok-4.7", displayName: "Grok 4.7", source: CURSOR_SOURCE },
    ],
  };
  const HOST_2_CURSOR_MODELS = {
    ...SUCCESS_QUERY_STATE,
    data: [
      { id: "auto", displayName: "Auto", isDefault: true, source: CURSOR_SOURCE },
      { id: "composer-2.5", displayName: "Composer 2.5", source: CURSOR_SOURCE },
    ],
  };
  const SIGNED_OUT = {
    ...SUCCESS_QUERY_STATE,
    status: "error",
    isSuccess: false,
    isError: true,
    data: undefined,
    // The server's 200 answer for a failed lookup keeps the host's words as the detail.
    error: new HostModelCatalogUnavailable(
      "Couldn't load models.",
      "unavailable",
      "probe_failed",
      null,
      "cursor-agent models exited with status 1; if Cursor is signed out on this host, run 'cursor-agent login'",
    ),
  } as const;

  beforeEach(() => {
    setupLandingMocks();
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
  });
  afterEach(() => {
    cleanup();
    localStorage.clear();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  function mockCursorCatalogs(byHost: Record<string, unknown>) {
    useHostModelOptionsMock.mockImplementation((hostId, harness, enabled = true) => {
      let result: unknown = DISABLED_QUERY_RESULT;
      if (hostId !== null && enabled) {
        if (harness === "cursor-native") result = byHost[hostId] ?? DISABLED_QUERY_RESULT;
        else if (harness === "claude-native") result = CLAUDE_MODEL_OPTIONS_RESULT;
      }
      return result as ReturnType<typeof useHostModelOptions>;
    });
  }

  function sessionCreates() {
    return authenticatedFetchMock.mock.calls.filter(([url]) => url === "/v1/sessions");
  }

  it("lists the selected host's Cursor models before any session exists and pins the pick", async () => {
    mockAgents([CURSOR_AGENT]);
    mockCursorCatalogs({ host_1: HOST_1_CURSOR_MODELS });
    renderLanding();

    openAgentModels("a_cursor");
    expect(useHostModelOptionsMock).toHaveBeenCalledWith("host_1", "cursor-native", true, {
      poll: true,
    });
    expect(screen.getByTestId("new-chat-landing-agent-model-grok-4.7")).toBeTruthy();
    expect(screen.queryByTestId("new-chat-landing-agent-efforts")).toBeNull();
    expect(sessionCreates()).toHaveLength(0);

    fireEvent.click(screen.getByTestId("new-chat-landing-agent-model-grok-4.7"));
    closeMenu();
    expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveTextContent("Grok 4.7");
    // Cursor's execution mode still rides the hand menu next to the model.
    pickPermissionOption("plan");

    const { body } = await submitAndReadBody();
    expect(body.model_override).toBe("grok-4.7");
    expect(body.reasoning_effort).toBeUndefined();
    expect(body.terminal_launch_args).toEqual(["--mode", "plan"]);
    expect(sessionCreates()).toHaveLength(1);
  });

  it("explains a failed Cursor lookup and launches on Cursor's own default", async () => {
    localStorage.setItem(
      HARNESS_OPTIONS_KEY,
      JSON.stringify({ "cursor-native": { model: "grok-4.7" } }),
    );
    mockAgents([CURSOR_AGENT]);
    mockCursorCatalogs({ host_1: SIGNED_OUT });
    renderLanding();

    openAgentModels("a_cursor");
    const models = screen.getByTestId("new-chat-landing-agent-models").closest("[role=menu]")!;
    expect(models).toHaveTextContent("run 'cursor-agent login'");
    expect(screen.queryByTestId("new-chat-landing-agent-model-grok-4.7")).toBeNull();
    closeMenu();

    const { body } = await submitAndReadBody();
    expect(body.model_override).toBeUndefined();
  });

  it("replaces the Cursor list and drops a pick the new host does not offer", async () => {
    localStorage.setItem("omnigent:last-host-choice", "host_1");
    localStorage.setItem(
      RECENT_KEY,
      JSON.stringify({ host_1: ["/Users/corey/repo"], host_2: ["/work/repo"] }),
    );
    mockHosts([host("online", 1), host("online", 2)]);
    mockAgents([CURSOR_AGENT]);
    mockCursorCatalogs({ host_1: HOST_1_CURSOR_MODELS, host_2: HOST_2_CURSOR_MODELS });
    renderLanding();

    openAgentModels("a_cursor");
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-model-grok-4.7"));
    closeMenu();

    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-host-host_2"));
    await waitFor(() =>
      expect(useHostModelOptionsMock).toHaveBeenCalledWith(
        "host_2",
        "cursor-native",
        true,
        expect.any(Object),
      ),
    );

    openAgentModels("a_cursor");
    expect(screen.queryByTestId("new-chat-landing-agent-model-grok-4.7")).toBeNull();
    expect(screen.getByTestId("new-chat-landing-agent-model-composer-2.5")).toBeTruthy();
    closeMenu();

    const { body } = await submitAndReadBody();
    expect(body.model_override).toBeUndefined();
  });

  it("does not carry another harness's model into a Cursor launch", async () => {
    localStorage.setItem(LAST_AGENT_KEY, "a1");
    localStorage.setItem(
      HARNESS_OPTIONS_KEY,
      JSON.stringify({ "claude-native": { model: "opus", effort: "high" } }),
    );
    mockAgents([...DEFAULT_LANDING_AGENTS, CURSOR_AGENT]);
    mockCursorCatalogs({ host_1: HOST_1_CURSOR_MODELS });
    renderLanding();

    selectUnconfiguredAgent("a_cursor");
    const { body } = await submitAndReadBody();
    expect(body.model_override).toBeUndefined();
    expect(body.reasoning_effort).toBeUndefined();
  });

  it("restores a remembered Cursor model the host still offers", async () => {
    localStorage.setItem(
      HARNESS_OPTIONS_KEY,
      JSON.stringify({ "cursor-native": { model: "grok-4.7" } }),
    );
    mockAgents([CURSOR_AGENT]);
    mockCursorCatalogs({ host_1: HOST_1_CURSOR_MODELS });
    renderLanding();

    expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveTextContent("Grok 4.7");
    const { body } = await submitAndReadBody();
    expect(body.model_override).toBe("grok-4.7");
  });
});

describe("NewChatLandingScreen skills menu", () => {
  beforeEach(() => {
    setupLandingMocks();
    setPendingInitialPromptMock.mockReset();
  });
  afterEach(() => {
    cleanup();
    localStorage.clear();
  });

  /** A non-native agent carrying two bundled skills. */
  function skilledAgent(): AvailableAgent {
    return testAgent("ag_skilled", "skilled-agent", {
      display_name: "Skilled Agent",
      harness: "claude-sdk",
      skills: [
        { name: "review-pr", description: "Review a pull request" },
        { name: "cross-review", description: "Cross-vendor review" },
      ],
    });
  }

  function typeMessage(text: string) {
    fireEvent.focus(screen.getByTestId("new-chat-landing-input"));
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: text },
    });
  }

  function mockSkills(state: Partial<ReturnType<typeof useSkills>>) {
    vi.mocked(useSkills).mockImplementation(
      ({ target, enabled = true, starting = false }) =>
        ({
          skills: [],
          skillsWarnings: [],
          skillsStatus: "ready",
          refetch: vi.fn(),
          ...state,
          ...(!target || !enabled
            ? { skills: [], skillsStatus: starting ? "loading" : "unavailable" }
            : {}),
        }) as ReturnType<typeof useSkills>,
    );
  }

  it.each([
    { agentId: "a1", harness: "claude-native", prefix: "/" },
    { agentId: "a2", harness: "codex-native", prefix: "$" },
  ])(
    "discovers Arca skills before provisioning and delivers the first $harness prompt",
    async ({ agentId, harness, prefix }) => {
      const { useSkills: realHook } =
        await vi.importActual<typeof UseSkillsModule>("@/hooks/useSkills");
      vi.mocked(useSkills).mockImplementation(realHook);
      mockHosts([host("online"), { ...host("online"), host_id: "arca", name: "corey's arca" }]);
      localStorage.setItem(LAST_AGENT_KEY, agentId);
      authenticatedFetchMock.mockImplementation(async (url) =>
        String(url).startsWith("/v1/skills?")
          ? ({
              ok: true,
              json: async () => ({
                skills: [{ name: "arca-review", description: "Review on Arca" }],
              }),
            } as Response)
          : ({ ok: true, json: async () => ({ id: "conv_new" }) } as Response),
      );
      renderLanding({
        managed_sandboxes_enabled: true,
        request_managed_sandbox_host_id: true,
        sandbox_provider: "arclet",
        durable_initial_input: true,
      });
      typeMessage(`${prefix}arca`);
      fireEvent.click(await screen.findByTestId("slash-menu-item-arca-review"));
      expect(screen.getByTestId("new-chat-landing-input")).toHaveValue(`${prefix}arca-review `);
      expect(authenticatedFetchMock).toHaveBeenCalledTimes(1);
      const discoveryUrl = new URL(String(authenticatedFetchMock.mock.calls[0]![0]), "http://test");
      expect(Object.fromEntries(discoveryUrl.searchParams)).toEqual({
        host_id: "arca",
        harness,
        path: "~",
        agent_id: agentId,
      });
      typeMessage(`${prefix}arca-review check these changes`);
      fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
      await waitFor(() =>
        expect(authenticatedFetchMock.mock.calls.some(([url]) => url === "/v1/sessions")).toBe(
          true,
        ),
      );
      const [, init] = authenticatedFetchMock.mock.calls.find(([url]) => url === "/v1/sessions")!;
      const body = JSON.parse(init!.body as string);
      expect(body).toMatchObject({
        host_type: "managed",
        sandbox_provider: "arclet",
        initial_input: {
          type: "message",
          data: {
            role: "user",
            content: [{ type: "input_text", text: `${prefix}arca-review check these changes` }],
          },
        },
      });
      expect(body.host_id).toMatch(/^[0-9a-f]{32}$/);
    },
  );

  it("loads Arclet skills when hosts arrive and hides them when the Arca disconnects", () => {
    const arca: Host = { ...host("online"), host_id: "arca", name: "corey's arca" };
    mockHosts(undefined);
    mockSkills({ skills: [{ name: "arca-review", description: "Review on Arca" }] });
    renderLanding({ managed_sandboxes_enabled: true, sandbox_provider: "arclet" });
    typeMessage("/");
    expect(screen.getByText("Loading skills…")).toBeInTheDocument();
    mockHosts([arca]);
    typeMessage("/arca");
    expect(screen.getByTestId("slash-menu-item-arca-review")).toBeInTheDocument();
    mockHosts([host("online"), { ...arca, status: "offline" }]);
    typeMessage("/arc");
    expect(screen.queryByTestId("slash-menu-item-arca-review")).not.toBeInTheDocument();
    expect(
      screen.getByText("Connect your Arca to discover skills before the sandbox starts."),
    ).toBeInTheDocument();
    expect(useSkills).toHaveBeenLastCalledWith({ target: null, enabled: false, starting: false });
  });

  it.each([
    { prompt: "/arca-review check these changes", bundled: false },
    { prompt: "/review-pr check these changes", bundled: true },
  ])(
    "keeps SDK Arclet skill invocation scoped to its bundle: $prompt",
    async ({ prompt, bundled }) => {
      mockAgents([skilledAgent()]);
      mockHosts([{ ...host("online"), name: "corey's arca" }]);
      mockSkills({ skills: [{ name: "arca-review", description: "Only available on Arca" }] });
      authenticatedFetchMock.mockResolvedValue({
        ok: true,
        json: async () => ({ id: "conv_new" }),
      } as Response);
      renderLanding({
        managed_sandboxes_enabled: true,
        sandbox_provider: "arclet",
        durable_initial_input: true,
      });
      typeMessage("/");
      expect(screen.queryByTestId("slash-menu-item-arca-review")).not.toBeInTheDocument();
      expect(screen.getByTestId("slash-menu-item-review-pr")).toBeInTheDocument();
      expect(useSkills).toHaveBeenLastCalledWith({ target: null, enabled: false, starting: false });
      typeMessage(prompt);
      fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
      await waitFor(() =>
        expect(authenticatedFetchMock.mock.calls.some(([url]) => url === "/v1/sessions")).toBe(
          true,
        ),
      );
      const [, init] = authenticatedFetchMock.mock.calls.find(([url]) => url === "/v1/sessions")!;
      const body = JSON.parse(init!.body as string);
      expect(body.host_type).toBe("managed");
      expect(body.initial_input).toEqual(
        bundled
          ? {
              type: "slash_command",
              data: { kind: "skill", name: "review-pr", arguments: "check these changes" },
            }
          : {
              type: "message",
              data: { role: "user", content: [{ type: "input_text", text: prompt }] },
            },
      );
    },
  );

  it("keeps other sandbox providers from previewing connected Arca skills", () => {
    mockHosts([{ ...host("online"), name: "corey's arca" }]);
    mockSkills({ skills: [{ name: "arca-review", description: "Review on Arca" }] });
    renderLanding({ managed_sandboxes_enabled: true, sandbox_provider: "modal" });
    typeMessage("/");
    expect(screen.queryByTestId("slash-menu-item-arca-review")).not.toBeInTheDocument();
    expect(
      screen.getByText("Host skills will be available after the sandbox starts."),
    ).toBeInTheDocument();
    expect(useSkills).toHaveBeenLastCalledWith({ target: null, enabled: false, starting: false });
  });

  it("updates and selects arriving skills under StrictMode without retyping", async () => {
    const { useSkills: realHook } =
      await vi.importActual<typeof UseSkillsModule>("@/hooks/useSkills");
    vi.mocked(useSkills).mockImplementation(realHook);
    let resolveSkills!: (response: Response) => void;
    authenticatedFetchMock.mockReturnValue(
      new Promise<Response>((resolve) => {
        resolveSkills = resolve;
      }),
    );
    renderLanding({}, "/", undefined, true);
    typeMessage("/review");
    expect(screen.getByText("Loading skills…")).toBeInTheDocument();
    const input = screen.getByTestId("new-chat-landing-input");
    fireEvent.keyDown(input, { key: "Enter" });
    fireEvent.keyDown(input, { key: "Tab" });
    expect(input).toHaveValue("/review");
    expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled();
    expect(authenticatedFetchMock).toHaveBeenCalledTimes(1);
    expect(authenticatedFetchMock.mock.calls[0]![0]).toContain(
      "/v1/skills?host_id=host_1&harness=claude-native&path=%2FUsers%2Fcorey%2Frepo",
    );
    await act(async () =>
      resolveSkills({
        ok: true,
        json: async () => ({ skills: [{ name: "review-host", description: "Review from host" }] }),
      } as Response),
    );
    expect(await screen.findByTestId("slash-menu-item-review-host")).toBeInTheDocument();
    expect(screen.getByTestId("slash-menu-item-review-host")).toHaveAttribute(
      "data-active",
      "true",
    );
    expect(screen.queryByText("Loading skills…")).not.toBeInTheDocument();
    fireEvent.keyDown(input, { key: "Tab" });
    expect(input).toHaveValue("/review-host ");
    expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled();
    expect(authenticatedFetchMock).toHaveBeenCalledTimes(1);
  });

  it("shows bundled skills while loading, then uses the server's effective catalog", () => {
    mockAgents([skilledAgent()]);
    mockSkills({ skillsStatus: "loading" });
    renderLanding();
    typeMessage("/");
    expect(screen.getByText("Loading skills…")).toBeInTheDocument();
    expect(screen.getByTestId("slash-menu-item-review-pr")).toBeInTheDocument();
    mockSkills({
      skills: [
        { name: "review-pr", description: "Current bundled description" },
        { name: "host-review", description: "Host-only skill" },
      ],
    });
    typeMessage("/review");
    expect(screen.getAllByTestId("slash-menu-item-review-pr")).toHaveLength(1);
    expect(screen.getByTestId("slash-menu-item-host-review")).toBeInTheDocument();
    expect(screen.getByText("Current bundled description")).toBeInTheDocument();
    expect(screen.queryByText("Review a pull request")).not.toBeInTheDocument();
    typeMessage("/");
    expect(screen.queryByTestId("slash-menu-item-cross-review")).not.toBeInTheDocument();
  });

  it("shows a cut-off skill description in a tooltip once the user arrows onto it", () => {
    const triage =
      "Given the current conversation's context (a bug, error, crash, regression, or test " +
      "failure), file a ticket with reproduction steps and the owning team.";
    mockSkills({
      skills: [
        { name: "review-pr", description: "Review a pull request" },
        { name: "triage", description: triage },
      ],
    });
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    onTestFinished(() => {
      vi.useRealTimers();
    });
    renderLanding();
    typeMessage("/");
    const description = screen.getByTestId("slash-menu-description-triage");
    // jsdom has no layout, so report the overflow of a cut-off line.
    Object.defineProperty(description, "scrollWidth", { configurable: true, value: 900 });
    expect(screen.getByTestId("slash-menu-item-review-pr")).toHaveAttribute("data-active", "true");
    fireEvent.keyDown(screen.getByTestId("new-chat-landing-input"), { key: "ArrowDown" });
    expect(screen.getByTestId("slash-menu-item-triage")).toHaveAttribute("data-active", "true");
    expect(screen.queryByTestId("slash-menu-tooltip-triage")).not.toBeInTheDocument();
    act(() => {
      vi.advanceTimersByTime(400);
    });
    expect(screen.getByTestId("slash-menu-tooltip-triage")).toHaveTextContent(triage);
  });

  it("shows Retry for discovery failures and an empty state after successful retry", () => {
    const retry = vi.fn();
    mockSkills({ skillsStatus: "error", refetch: retry });
    renderLanding();
    typeMessage("/");
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(retry).toHaveBeenCalledOnce();
    mockSkills({ skills: [] });
    typeMessage("/missing");
    expect(screen.getByText("No matching skills")).toBeInTheDocument();
    typeMessage("/");
    expect(screen.getByText("No skills available")).toBeInTheDocument();
  });

  it("explains an incomplete catalog with Retry while listing the skills it read", () => {
    const retry = vi.fn();
    const warning = "Codex plugin skills unavailable: `codex plugin list` exited 1";
    mockSkills({
      skills: [{ name: "host-review", description: "Host-only skill" }],
      skillsWarnings: [warning],
      refetch: retry,
    });
    renderLanding();
    typeMessage("/");
    expect(screen.getByText(warning)).toBeInTheDocument();
    expect(screen.getByTestId("slash-menu-item-host-review")).toBeInTheDocument();
    expect(screen.queryByText("No skills available")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(retry).toHaveBeenCalledOnce();
  });

  it("dismisses a loading-only menu with Escape", () => {
    mockSkills({ skillsStatus: "loading" });
    renderLanding();
    typeMessage("/");
    fireEvent.keyDown(screen.getByTestId("new-chat-landing-input"), { key: "Escape" });
    expect(screen.getByTestId("new-chat-landing-input")).toHaveValue("");
    expect(screen.queryByText("Loading skills…")).not.toBeInTheDocument();
  });

  it("submits inline slash text while skills are still loading", async () => {
    mockSkills({ skillsStatus: "loading" });
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as Response);
    renderLanding();
    typeMessage("fix the /api route");
    const input = screen.getByTestId("new-chat-landing-input");
    await userEvent.click(input);
    fireEvent.select(input, { target: { selectionStart: 12, selectionEnd: 12 } });
    expect(screen.getByText("Loading skills…")).toBeInTheDocument();
    const submit = screen.getByTestId("new-chat-landing-submit");
    expect(submit).toBeEnabled();
    fireEvent.blur(input);
    expect(submit).toBeEnabled();
    fireEvent.click(submit);
    await waitFor(() => expect(setPendingInitialPromptMock).toHaveBeenCalled());
    expect(setPendingInitialPromptMock.mock.calls[0]![1]).toMatchObject({
      text: "fix the /api route",
      skill: null,
    });
  });

  it("keeps Create disabled with the loading reason when the composer blurs mid-discovery", async () => {
    // A lone partial token typed while skills are still loading keeps
    // Create blocked even after the textarea loses focus — the pending
    // completion is a property of the draft, not of the open menu.
    mockSkills({ skillsStatus: "loading" });
    renderLanding();
    typeMessage("/review");
    expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled();

    fireEvent.blur(screen.getByTestId("new-chat-landing-input"));

    const submit = screen.getByTestId("new-chat-landing-submit");
    expect(submit).toBeDisabled();
    fireEvent.pointerMove(submit.parentElement!, { pointerType: "mouse" });
    const tooltip = await screen.findByTestId("new-chat-landing-submit-error-tooltip");
    expect(tooltip).toHaveTextContent("Loading skills…");
  });

  it("keeps Start disabled for a restored slash draft that never takes focus", async () => {
    // The stashed draft rides back onto a remounted landing; with discovery
    // still in flight its partial command token must keep Start blocked even
    // though this mount never focused the textarea (no autofocus on touch).
    const restoreViewport = forceMobileViewport();
    try {
      mockSkills({ skillsStatus: "loading" });
      const first = renderLanding();
      typeMessage("/rev");
      first.unmount();

      renderLanding();
      expect(screen.getByTestId("new-chat-landing-input")).toHaveValue("/rev");
      expect(screen.getByTestId("new-chat-landing-input")).not.toHaveFocus();
      const submit = screen.getByTestId("new-chat-landing-submit");
      expect(submit).toBeDisabled();
      fireEvent.pointerMove(submit.parentElement!, { pointerType: "mouse" });
      const tooltip = await screen.findByTestId("new-chat-landing-submit-error-tooltip");
      expect(tooltip).toHaveTextContent("Loading skills…");
    } finally {
      restoreViewport();
    }
  });

  it("hides the cached host catalog when the host disconnects", () => {
    mockAgents([skilledAgent()]);
    mockSkills({ skills: [{ name: "host-only", description: "Host-only skill" }] });
    renderLanding();
    typeMessage("/");
    expect(screen.getByTestId("slash-menu-item-host-only")).toBeInTheDocument();
    mockHosts([host("offline")]);
    typeMessage("/host");
    expect(screen.getByText("Skills unavailable while the host is offline.")).toBeInTheDocument();
    expect(screen.queryByTestId("slash-menu-item-host-only")).not.toBeInTheDocument();
    expect(useSkills).toHaveBeenLastCalledWith(
      expect.objectContaining({
        target: {
          hostId: "host_1",
          harness: "claude-sdk",
          path: "/Users/corey/repo",
          agentId: "ag_skilled",
        },
        enabled: false,
      }),
    );
    typeMessage("/");
    expect(screen.getByTestId("slash-menu-item-review-pr")).toBeInTheDocument();
  });

  it.each([true, false])(
    "delivers a host skill as the first message (native: %s)",
    async (native) => {
      if (!native) mockAgents([skilledAgent()]);
      mockSkills({ skills: [{ name: "host-review", description: "Review on host" }] });
      authenticatedFetchMock.mockResolvedValue({
        ok: true,
        json: async () => ({ id: "conv_new" }),
      } as Response);
      renderLanding();
      typeMessage("/host");
      fireEvent.click(screen.getByTestId("slash-menu-item-host-review"));
      typeMessage("/host-review check these changes");
      fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
      await waitFor(() => expect(setPendingInitialPromptMock).toHaveBeenCalled());
      expect(setPendingInitialPromptMock.mock.calls[0]![1]).toMatchObject({
        text: "/host-review check these changes",
        skill: native ? null : { name: "host-review", args: "check these changes" },
      });
    },
  );

  it("lists the chosen agent's bundled skills when the draft starts with /", () => {
    mockAgents([skilledAgent()]);
    renderLanding();
    typeMessage("/");
    // Both bundled skills render as rows under the "Skills" section header
    // — proving bundled skills stay available before discovery.
    expect(screen.getByText("Skills")).toBeTruthy();
    expect(screen.getByTestId("slash-menu-item-review-pr")).toBeTruthy();
    expect(screen.getByTestId("slash-menu-item-cross-review")).toBeTruthy();
    // Descriptions render inline on each row (grouped "+"-tray style), so both
    // skills' blurbs are visible immediately — not gated behind the highlight.
    expect(screen.getByText("Review a pull request")).toBeTruthy();
    expect(screen.getByText("Cross-vendor review")).toBeTruthy();
  });

  it.each(["click", "Tab"])(
    "completes an inline skill via %s and keeps the first line of a long draft in view",
    async (method) => {
      mockAgents([skilledAgent()]);
      renderLanding();
      const rest = "this change\n".repeat(20);
      typeMessage(`please /rev ${rest}`);
      const input = screen.getByTestId("new-chat-landing-input") as HTMLTextAreaElement;
      await userEvent.click(input);
      fireEvent.select(input, { target: { selectionStart: 11, selectionEnd: 11 } });
      // jsdom has no layout. Give the draft a scrollable nine-row viewport.
      input.style.lineHeight = "20px";
      input.style.padding = "0px";
      Object.defineProperties(input, {
        scrollHeight: { value: 420 },
        clientHeight: { value: 180 },
      });
      if (method === "click") fireEvent.click(screen.getByTestId("slash-menu-item-review-pr"));
      else fireEvent.keyDown(input, { key: method });
      expect(input).toHaveValue(`please /review-pr ${rest}`);
      await waitFor(() => expect(input.selectionStart).toBe(18));
      expect(input.scrollTop).toBe(0);
    },
  );

  it("preserves adjacent prose after a partial inline skill", async () => {
    mockAgents([skilledAgent()]);
    renderLanding();
    typeMessage("please /revthis change");
    const input = screen.getByTestId("new-chat-landing-input") as HTMLTextAreaElement;
    await userEvent.click(input);
    fireEvent.select(input, { target: { selectionStart: 11, selectionEnd: 11 } });
    fireEvent.keyDown(input, { key: "Tab" });
    expect(input).toHaveValue("please /review-pr this change");
    await waitFor(() => expect(input.selectionStart).toBe(18));
  });

  it.each([" then /rev", "\nkeep this", "\tkeep this"])(
    "keeps completion at the caret before %j",
    async (suffix) => {
      mockAgents([skilledAgent()]);
      renderLanding();
      typeMessage(`please /rev${suffix}`);
      const input = screen.getByTestId("new-chat-landing-input") as HTMLTextAreaElement;
      await userEvent.click(input);
      fireEvent.select(input, { target: { selectionStart: 11, selectionEnd: 11 } });
      fireEvent.keyDown(input, { key: "Tab" });
      expect(input).toHaveValue(`please /review-pr${suffix}`);
      expect(screen.queryByTestId("slash-menu-item-review-pr")).toBeNull();
      await waitFor(() => expect(input.selectionStart).toBe(suffix.startsWith(" ") ? 18 : 17));
    },
  );

  it.each(["context", "help", "compact"])(
    "shows %s as a skill both before and after text",
    (name) => {
      mockAgents([{ ...skilledAgent(), skills: [{ name, description: "Custom skill" }] }]);
      renderLanding();
      typeMessage(`/${name.slice(0, 3)}`);
      expect(screen.getByText("Skills")).toBeVisible();
      expect(screen.queryByText("Commands")).toBeNull();
      typeMessage(`please /${name.slice(0, 3)}`);
      fireEvent.click(screen.getByTestId(`slash-menu-item-${name}`));
      expect(screen.getByTestId("new-chat-landing-input")).toHaveValue(`please /${name} `);
    },
  );

  it("filters by the typed query (substring) and fills the draft on click", () => {
    mockAgents([skilledAgent()]);
    renderLanding();
    // Substring match: both skills contain "rev" (review-pr, cross-review).
    typeMessage("/rev");
    expect(screen.getByTestId("slash-menu-item-review-pr")).toBeTruthy();
    expect(screen.getByTestId("slash-menu-item-cross-review")).toBeTruthy();
    // A more specific substring narrows to one.
    typeMessage("/pr");
    expect(screen.getByTestId("slash-menu-item-review-pr")).toBeTruthy();
    expect(screen.queryByTestId("slash-menu-item-cross-review")).toBeNull();
    fireEvent.click(screen.getByTestId("slash-menu-item-review-pr"));
    // Selection fills "/name " (trailing space, caret ready for args).
    expect((screen.getByTestId("new-chat-landing-input") as HTMLTextAreaElement).value).toBe(
      "/review-pr ",
    );
  });

  it("completes the highlighted skill with Tab instead of submitting", () => {
    mockAgents([skilledAgent()]);
    renderLanding();
    typeMessage("/rev");
    fireEvent.keyDown(screen.getByTestId("new-chat-landing-input"), { key: "Tab" });
    // The first match is pre-selected on open, so Tab completes it without
    // arrowing down first (same UX as the in-session composer).
    expect((screen.getByTestId("new-chat-landing-input") as HTMLTextAreaElement).value).toBe(
      "/review-pr ",
    );
  });

  it("does not accept a highlighted skill when Enter is pressed on mobile", () => {
    const restoreViewport = forceMobileViewport();
    try {
      mockAgents([skilledAgent()]);
      renderLanding();
      typeMessage("/rev");

      fireEvent.keyDown(screen.getByTestId("new-chat-landing-input"), { key: "Enter" });

      expect((screen.getByTestId("new-chat-landing-input") as HTMLTextAreaElement).value).toBe(
        "/rev",
      );
      expect(authenticatedFetchMock).not.toHaveBeenCalled();
    } finally {
      restoreViewport();
    }
  });

  it("Tab completes a match found only mid-name (exercises slashMenuMatches, not just the render filter)", () => {
    mockAgents([skilledAgent()]);
    renderLanding();
    // "pr" is a substring of "review-pr" but a prefix of no command. Tab
    // completion reads slashMenuMatches/slashMenuIndex, so this only
    // completes if the keyboard-nav filter is substring-based — guarding it
    // from reverting to prefix matching and diverging from the rendered list.
    typeMessage("/pr");
    fireEvent.keyDown(screen.getByTestId("new-chat-landing-input"), { key: "Tab" });
    expect((screen.getByTestId("new-chat-landing-input") as HTMLTextAreaElement).value).toBe(
      "/review-pr ",
    );
  });

  it("closes the menu once the command name is complete (space typed)", () => {
    mockAgents([skilledAgent()]);
    renderLanding();
    typeMessage("/review-pr 123");
    // A space means the name is done and args follow — suggestions go away.
    expect(screen.queryByText("Review a pull request")).toBeNull();
  });

  it("offers skills for native terminal agents", () => {
    mockAgents([
      testAgent("a1", "claude-native-ui", {
        display_name: "Claude Code",
        harness: "claude-native",
        skills: [{ name: "review-pr", description: "Review a pull request" }],
      }),
    ]);
    renderLanding();
    typeMessage("/");
    expect(screen.getByTestId("slash-menu-item-review-pr")).toBeInTheDocument();
  });

  it("uses the dollar prefix for Codex native skills", () => {
    mockAgents([
      testAgent("codex-native", "codex-native-ui", {
        display_name: "Codex",
        harness: "codex-native",
        skills: [{ name: "allowed", description: "Run an allowed workflow" }],
      }),
    ]);
    renderLanding();
    typeMessage("/allow");

    expect(screen.getByTestId("slash-menu-item-allowed")).toHaveTextContent("$allowed");
    fireEvent.keyDown(screen.getByTestId("new-chat-landing-input"), { key: "Tab" });
    expect(screen.getByTestId("new-chat-landing-input")).toHaveValue("$allowed ");
  });
});

// Always-visible skill pills under the landing composer for allowlisted
// orchestrators (polly/debby): pills surface bundled skills without
// typing "/", and clicking one prefills the composer — it never sends.
describe("NewChatLandingScreen skill pills", () => {
  beforeEach(setupLandingMocks);
  afterEach(() => {
    cleanup();
    localStorage.clear();
  });

  /** Debby — allowlisted for pills, carrying two bundled skills. */
  function debbyAgent(): AvailableAgent {
    return testAgent("ag_debby", "debby", {
      display_name: "Debby",
      description: "Multi-agent debate",
      harness: "claude-sdk",
      skills: [
        { name: "debate", description: "Have both heads argue it out" },
        { name: "compare", description: "Side-by-side answers from both heads" },
      ],
    });
  }

  function input(): HTMLTextAreaElement {
    return screen.getByTestId("new-chat-landing-input") as HTMLTextAreaElement;
  }

  it("renders bundled skills as pills without typing anything", () => {
    mockAgents([debbyAgent()]);
    renderLanding();
    // Both pills render on a pristine screen — proving the pills are
    // always-visible (not gated on a "/" draft like the slash menu) and
    // fed from GET /v1/agents bundled skills.
    expect(screen.getByTestId("skill-pill-debate").textContent).toBe("/debate");
    expect(screen.getByTestId("skill-pill-compare").textContent).toBe("/compare");
  });

  it("lets the textarea and skill prompt inherit the app font family", () => {
    mockAgents([debbyAgent()]);
    renderLanding();

    const localFontFamily = /(^|\s)font-(sans|serif|mono|\[)/;
    for (const element of [input(), screen.getByText("Describe a task, or try a skill")]) {
      expect(element.className).not.toMatch(localFontFamily);
      expect(element.style.fontFamily).toBe("");
    }
  });

  it("hides pills for agents outside the allowlist even when they carry skills", () => {
    // Same skills, non-allowlisted name: no pill row. Fails if the gate
    // ever degrades to "any agent with skills", which would spam the
    // landing screen for every custom agent.
    mockAgents([
      testAgent("ag_other", "skilled-agent", {
        display_name: "Skilled Agent",
        harness: "claude-sdk",
        skills: [{ name: "review-pr", description: "Review a pull request" }],
      }),
    ]);
    renderLanding();
    expect(screen.queryByTestId("skill-pills")).toBeNull();
  });

  it("appears when the user switches the picker to an allowlisted agent", () => {
    // Claude Code ranks first (AGENT_DISPLAY_ORDER), so debby is NOT the
    // default selection — no pills until the user picks her. This is the
    // core interaction: click debby in the picker, her skills appear.
    mockAgents([
      testAgent("a1", "claude-native-ui", {
        display_name: "Claude Code",
        harness: "claude-native",
      }),
      debbyAgent(),
    ]);
    renderLanding();
    expect(screen.queryByTestId("skill-pills")).toBeNull();
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-ag_debby"));
    expect(screen.getByTestId("skill-pill-debate")).toBeTruthy();
  });

  it("fills '/name ' into an empty draft on click without sending", () => {
    mockAgents([debbyAgent()]);
    renderLanding();
    fireEvent.click(screen.getByTestId("skill-pill-debate"));
    // Trailing space = caret ready for args; pills never auto-execute
    // (same contract as picking from the "/" menu).
    expect(input().value).toBe("/debate ");
  });

  it("hides the prompt text and pills once the user types", () => {
    mockAgents([debbyAgent()]);
    renderLanding();
    // Pristine empty draft: the prompt text and the pills share the first
    // line as one affordance.
    expect(screen.getByText("Describe a task, or try a skill")).toBeTruthy();
    expect(screen.getByTestId("skill-pill-debate")).toBeTruthy();
    // The instant a draft exists the whole empty-state affordance
    // collapses — both the prompt text and the pills yield to the user's
    // text so neither overlaps what they're typing.
    fireEvent.change(input(), { target: { value: "h" } });
    expect(screen.queryByText("Describe a task, or try a skill")).toBeNull();
    expect(screen.queryByTestId("skill-pills")).toBeNull();
  });

  it("shows the skill description bubble on focus, like the / menu detail card", () => {
    mockAgents([debbyAgent()]);
    renderLanding();
    // Description is nowhere in the DOM until the pill is focused/hovered.
    expect(screen.queryByText("Have both heads argue it out")).toBeNull();
    fireEvent.focus(screen.getByTestId("skill-pill-debate"));
    // getAllBy: radix mounts the open tooltip twice (portal content + a
    // visually-hidden a11y copy) — both carry the description.
    expect(screen.getAllByText("Have both heads argue it out").length).toBeGreaterThan(0);
  });
});

// A dataTransfer for an OS file drag. ``types`` is what the handler reads
// mid-drag — files are only exposed on drop.
function fileDrag(files: File[] = []) {
  return { types: ["Files"], files };
}

// Attachments on the landing composer — same paperclip affordance as the
// in-session composer; files ride the pending-prompt handoff (covered in
// the flow tests), this suite covers the local chip UI.
describe("NewChatLandingScreen attachments", () => {
  beforeEach(setupLandingMocks);
  afterEach(() => {
    cleanup();
    localStorage.clear();
  });

  it("attaches files via the paperclip input and removes them via the chip", () => {
    renderLanding();
    const file = new File(["hello"], "notes.txt", { type: "text/plain" });
    fireEvent.change(screen.getByTestId("new-chat-landing-file-input"), {
      target: { files: [file] },
    });
    // Chip shows the filename — proves the file landed in state, not just
    // that the input fired.
    expect(screen.getByText("notes.txt")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Remove notes.txt" }));
    expect(screen.queryByText("notes.txt")).toBeNull();
  });

  it("attaches files dropped onto the composer and surfaces a drop overlay", () => {
    renderLanding();
    const composer = screen.getByTestId("new-chat-landing-composer");
    // Dragging over the composer lifts the drop-target overlay.
    fireEvent.dragOver(composer, { dataTransfer: fileDrag() });
    expect(screen.getByText("Drop files here")).toBeTruthy();
    expect(composer).toHaveClass("ring-2", "ring-ring", "ring-inset");
    expect(composer).toHaveClass(
      "has-[[data-composer-input]:focus]:shadow-[var(--composer-shadow)]",
    );
    // Dropping a file attaches it (chip proves it reached state) and clears
    // the overlay.
    const file = new File(["hello"], "dropped.txt", { type: "text/plain" });
    fireEvent.drop(composer, { dataTransfer: fileDrag([file]) });
    expect(screen.getByText("dropped.txt")).toBeTruthy();
    expect(screen.queryByText("Drop files here")).toBeNull();
  });

  // The whole landing surface is the drop target, not just the composer box.
  it("attaches files dropped anywhere on the landing surface, not just on the composer", () => {
    renderLanding();
    const surface = screen.getByTestId("new-chat-landing");
    fireEvent.dragEnter(surface, { dataTransfer: fileDrag() });
    expect(screen.getByText("Drop files here")).toBeTruthy();
    const file = new File(["hello"], "shot.png", { type: "image/png" });
    fireEvent.drop(surface, { dataTransfer: fileDrag([file]) });
    expect(screen.getByAltText("shot.png")).toBeTruthy();
    expect(screen.queryByText("Drop files here")).toBeNull();
  });

  // Outside it — the sidebar and the rest of the shell — nothing is claimed.
  it("ignores files dropped outside the landing surface", () => {
    renderLanding();
    fireEvent.dragEnter(document.body, { dataTransfer: fileDrag() });
    expect(screen.queryByText("Drop files here")).toBeNull();
    const file = new File(["hello"], "elsewhere.txt", { type: "text/plain" });
    fireEvent.drop(document.body, { dataTransfer: fileDrag([file]) });
    expect(screen.queryByText("elsewhere.txt")).toBeNull();
  });

  it("clears the drop overlay when the drag leaves the landing surface", () => {
    renderLanding();
    const composer = screen.getByTestId("new-chat-landing-composer");
    fireEvent.dragEnter(composer, { dataTransfer: fileDrag() });
    expect(screen.getByText("Drop files here")).toBeTruthy();
    fireEvent.dragLeave(composer, { dataTransfer: fileDrag() });
    expect(screen.queryByText("Drop files here")).toBeNull();
  });

  // Dragging selected text (no "Files" type) must stay native so it can be
  // dropped into the textarea — the page-wide handler ignores it.
  it("ignores a drag that carries no files", () => {
    renderLanding();
    fireEvent.dragOver(screen.getByTestId("new-chat-landing-composer"), {
      dataTransfer: { types: ["text/plain"], files: [] },
    });
    expect(screen.queryByText("Drop files here")).toBeNull();
  });

  // An unsupported attachment has to be caught HERE, before the session
  // exists. Letting it through means the upload only 415s after the session
  // is created and navigated into — stranding the typed message in a session
  // the user never wanted.
  it("rejects an unsupported attachment instead of attaching it", () => {
    renderLanding();
    const clip = new File([new Uint8Array(10)], "clip.avi", { type: "video/x-msvideo" });
    fireEvent.change(screen.getByTestId("new-chat-landing-file-input"), {
      target: { files: [clip] },
    });
    expect(screen.queryByText("clip.avi")).toBeNull();
    expect(screen.getByTestId("new-chat-landing-attachment-error").textContent).toContain(
      "archives, office documents, databases, and MP4, MOV, and WebM videos are supported",
    );
  });

  it.each([
    {
      policy: { extensions: [".gz", ".har"], all_types: false },
      offered: [".gz", ".har"],
      withheld: [".zip"],
    },
    // No accept filter at all: every file can be picked.
    { policy: { extensions: [".zip"], all_types: true }, offered: null, withheld: [] },
  ])("offers the server's filesystem attachment types in the file picker", (expected) => {
    renderLanding({ filesystem_attachments: expected.policy });
    const accept = screen.getByTestId("new-chat-landing-file-input").getAttribute("accept");
    if (expected.offered === null) {
      expect(accept).toBeNull();
      return;
    }
    expect(accept?.split(",")).toEqual(expect.arrayContaining(expected.offered));
    for (const extension of expected.withheld) expect(accept).not.toContain(extension);
  });

  it("keeps the supported files from a mixed drop and names the rejected one", () => {
    renderLanding();
    const composer = screen.getByTestId("new-chat-landing-composer");
    const ok = new File(["hello"], "notes.txt", { type: "text/plain" });
    const clip = new File([new Uint8Array(10)], "clip.avi", { type: "video/x-msvideo" });
    fireEvent.drop(composer, { dataTransfer: fileDrag([ok, clip]) });
    expect(screen.getByText("notes.txt")).toBeTruthy();
    expect(screen.queryByText("clip.avi")).toBeNull();
    expect(screen.getByTestId("new-chat-landing-attachment-error").textContent).toContain(
      "clip.avi",
    );
    // Removing the accepted chip clears the stale rejection notice too.
    fireEvent.click(screen.getByRole("button", { name: "Remove notes.txt" }));
    expect(screen.queryByTestId("new-chat-landing-attachment-error")).toBeNull();
  });

  it("clears the rejection notice once the user types", () => {
    // The rejected file is never attached, so there is no chip to remove and
    // nothing else clears the notice. Left sticky it reads as a blocker on a
    // composer that can actually be submitted.
    renderLanding();
    const clip = new File([new Uint8Array(10)], "clip.avi", { type: "video/x-msvideo" });
    fireEvent.change(screen.getByTestId("new-chat-landing-file-input"), {
      target: { files: [clip] },
    });
    expect(screen.getByTestId("new-chat-landing-attachment-error")).toBeTruthy();

    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "never mind, just a question" },
    });

    expect(screen.queryByTestId("new-chat-landing-attachment-error")).toBeNull();
  });

  it("hands the attachments back when a create the user walked away from is rejected", async () => {
    // A submitted draft is dropped on unmount — it belongs to the session
    // being created. But a rejected create makes no session, so the files
    // are the user's again and must ride the stashed draft back onto the
    // remounted landing instead of vanishing with the failed attempt.
    let rejectCreate: (() => void) | null = null;
    authenticatedFetchMock.mockImplementation(
      () =>
        new Promise((resolve) => {
          rejectCreate = () =>
            resolve({
              ok: false,
              status: 400,
              json: async () => ({ detail: "workspace already in use" }),
              text: async () => "workspace already in use",
            } as unknown as Response);
        }),
    );
    const first = renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "rebuild the parser" },
    });
    const file = new File(["hello"], "notes.txt", { type: "text/plain" });
    fireEvent.change(screen.getByTestId("new-chat-landing-file-input"), {
      target: { files: [file] },
    });
    expect(screen.getByText("notes.txt")).toBeTruthy();
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await waitFor(() => expect(rejectCreate).not.toBeNull());

    // The user gives up waiting and opens another session, then the create
    // comes back rejected.
    first.unmount();
    await act(async () => {
      rejectCreate!();
    });

    renderLanding();
    expect((screen.getByTestId("new-chat-landing-input") as HTMLTextAreaElement).value).toBe(
      "rebuild the parser",
    );
    expect(screen.getByText("notes.txt")).toBeTruthy();
  });

  it("keeps the rejection notice verbatim when a create is rejected on screen", async () => {
    // A mixed batch leaves a valid chip plus a rejection notice. A wholesale
    // re-validating restore of the returned draft would clear the notice
    // (every restored file is valid); the verbatim restore keeps both
    // exactly as the user left them.
    let rejectCreate: (() => void) | null = null;
    authenticatedFetchMock.mockImplementation(
      () =>
        new Promise((resolve) => {
          rejectCreate = () =>
            resolve({
              ok: false,
              status: 400,
              json: async () => ({ detail: "workspace already in use" }),
              text: async () => "workspace already in use",
            } as unknown as Response);
        }),
    );
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "rebuild the parser" },
    });
    const ok = new File(["hello"], "notes.txt", { type: "text/plain" });
    fireEvent.change(screen.getByTestId("new-chat-landing-file-input"), {
      target: { files: [ok] },
    });
    const clip = new File([new Uint8Array(10)], "clip.avi", { type: "video/x-msvideo" });
    fireEvent.change(screen.getByTestId("new-chat-landing-file-input"), {
      target: { files: [clip] },
    });
    expect(screen.getByText("notes.txt")).toBeTruthy();
    expect(screen.getByTestId("new-chat-landing-attachment-error")).toBeTruthy();
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await waitFor(() => expect(rejectCreate).not.toBeNull());

    // The user is still on the landing when the create comes back rejected.
    await act(async () => {
      rejectCreate!();
    });

    await waitFor(() => expect(screen.getByTestId("new-chat-landing-error")).toBeTruthy());
    expect(screen.getByText("notes.txt")).toBeTruthy();
    expect(screen.getByTestId("new-chat-landing-attachment-error")).toBeTruthy();
    expect(screen.queryByText("clip.avi")).toBeNull();
  });
});

// Paste mirrors the in-session composer exactly: files on the clipboard
// attach instead of inserting as text, while plain text is inserted as typed
// input. Keep these assertions in lockstep with the "Composer paste"
// suite in pages/ChatPage.composer.test.tsx — the one recorded divergence is
// the open slash menu's fate (landing keeps it open; live closes it once an
// attachment exists).
describe("NewChatLandingScreen paste", () => {
  beforeEach(setupLandingMocks);
  afterEach(() => {
    cleanup();
    localStorage.clear();
  });

  /** Clipboard items as a real paste carries them: text and/or file entries. */
  function pastePayload({ text, files = [] }: { text?: string; files?: File[] }) {
    const items: {
      kind: string;
      type: string;
      getAsFile: () => File | null;
      getAsString?: (callback: (value: string) => void) => void;
    }[] = [];
    if (text !== undefined) {
      items.push({
        kind: "string",
        type: "text/plain",
        getAsFile: () => null,
        getAsString: (callback) => callback(text),
      });
    }
    for (const file of files) {
      items.push({ kind: "file", type: file.type, getAsFile: () => file });
    }
    const getData = (type: string) => (type === "text/plain" ? (text ?? "") : "");
    return { clipboardData: { items, getData } };
  }

  it("inserts a text-only paste as typed input", () => {
    renderLanding();
    const input = screen.getByTestId("new-chat-landing-input");
    expect(fireEvent.paste(input, pastePayload({ text: "hello world" }))).toBe(false);
    expect(screen.queryByTestId("new-chat-landing-attachment-error")).toBeNull();
    expect((input as HTMLTextAreaElement).value).toBe("hello world");
  });

  it("attaches a pasted file instead of inserting it as text", () => {
    renderLanding();
    const input = screen.getByTestId("new-chat-landing-input");
    const file = new File([new Uint8Array(10)], "shot.png", { type: "image/png" });
    expect(fireEvent.paste(input, pastePayload({ files: [file] }))).toBe(false);
    expect(screen.getByAltText("shot.png")).toBeTruthy();
    expect((input as HTMLTextAreaElement).value).toBe("");
  });

  it("attaches every file from a multi-file paste", () => {
    renderLanding();
    const input = screen.getByTestId("new-chat-landing-input");
    const image = new File([new Uint8Array(10)], "shot.png", { type: "image/png" });
    const notes = new File(["hello"], "notes.txt", { type: "text/plain" });
    expect(fireEvent.paste(input, pastePayload({ files: [image, notes] }))).toBe(false);
    expect(screen.getByAltText("shot.png")).toBeTruthy();
    expect(screen.getByText("notes.txt")).toBeTruthy();
  });

  it("attaches files pasted while the slash menu is open, keeping the menu open", () => {
    // Unlike the in-session composer (whose menu gate includes
    // ``files.length === 0``), the landing menu only reads the drafted text,
    // so it stays open after the paste.
    mockAgents([
      testAgent("ag_skilled", "skilled-agent", {
        display_name: "Skilled Agent",
        harness: "claude-sdk",
        skills: [{ name: "review-pr", description: "Review a pull request" }],
      }),
    ]);
    renderLanding();
    const input = screen.getByTestId("new-chat-landing-input");
    fireEvent.focus(input);
    fireEvent.change(input, { target: { value: "/rev" } });
    expect(screen.getByTestId("slash-menu-item-review-pr")).toBeTruthy();

    const file = new File([new Uint8Array(10)], "shot.png", { type: "image/png" });
    expect(fireEvent.paste(input, pastePayload({ files: [file] }))).toBe(false);

    expect(screen.getByAltText("shot.png")).toBeTruthy();
    expect((input as HTMLTextAreaElement).value).toBe("/rev");
    expect(screen.getByTestId("slash-menu-item-review-pr")).toBeTruthy();
  });
});

// The "@"-file-mention browser on the launcher mirrors the in-session
// composer, but its file source is the *host filesystem* (no session/runner
// exists yet) and its paths are converted from the host's absolute form to
// workspace-relative for the chip and the "[Attached: …]" marker.
describe("NewChatLandingScreen @-file-mention", () => {
  const ROOT = "/Users/corey/repo";
  function dir(path: string): HostFilesystemEntry {
    return {
      name: path.split("/").pop() ?? "",
      path,
      type: "directory",
      bytes: null,
      modified_at: 0,
    };
  }
  function file(path: string): HostFilesystemEntry {
    return { name: path.split("/").pop() ?? "", path, type: "file", bytes: 10, modified_at: 0 };
  }
  // Path-aware listing: the workspace root holds an "omnigent" folder + a
  // README; drilling into "omnigent" reveals a nested folder + a file. Keyed by
  // the absolute path so drill-down and relative-path mapping are exercised for
  // real (a fixed stub couldn't distinguish the two levels).
  function mockFsByPath() {
    useHostFilesystemMock.mockImplementation(((_hostId: string | null, path: string | null) => {
      let entries: HostFilesystemEntry[] = [];
      if (path === ROOT) entries = [dir(`${ROOT}/omnigent`), file(`${ROOT}/README.md`)];
      else if (path === `${ROOT}/omnigent`)
        entries = [dir(`${ROOT}/omnigent/inner`), file(`${ROOT}/omnigent/cli.py`)];
      return {
        data: { entries, truncated: false },
        isLoading: false,
        error: null,
        isPlaceholderData: false,
      };
    }) as unknown as typeof useHostFilesystem);
  }

  beforeEach(() => {
    setupLandingMocks();
    setPendingInitialPromptMock.mockReset();
    mockFsByPath();
  });
  afterEach(() => {
    cleanup();
    localStorage.clear();
    resetCodeMirrorComposerLoadForTests();
  });

  function input() {
    return screen.getByTestId("new-chat-landing-input");
  }

  it("opens the menu listing workspace files when '@' is typed (native agent)", async () => {
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );
    fireEvent.change(input(), { target: { value: "@", selectionStart: 1 } });
    // Host absolute paths are shown as workspace-relative rows (folders first).
    expect(screen.getByTitle("Open omnigent")).toBeInTheDocument();
    expect(screen.getByTitle("Attach README.md")).toBeInTheDocument();
  });

  it("does not accept the highlighted mention when Enter is pressed on mobile", async () => {
    const restoreViewport = forceMobileViewport();
    try {
      renderLanding();
      await waitFor(() =>
        expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
      );
      fireEvent.change(input(), {
        target: { value: "@README", selectionStart: 7 },
      });

      fireEvent.keyDown(input(), { key: "Enter" });

      expect((input() as HTMLTextAreaElement).value).toBe("@README");
      expect(screen.queryByText("@README.md")).not.toBeInTheDocument();
      expect(authenticatedFetchMock).not.toHaveBeenCalled();
    } finally {
      restoreViewport();
    }
  });

  it("does NOT open the menu for a non-native (SDK) agent", () => {
    // Gate parity with the in-session composer: mentions are native-only.
    mockAgents([
      testAgent("sdk1", "my-sdk-agent", { display_name: "SDK Agent", harness: "claude-sdk" }),
    ]);
    renderLanding();
    fireEvent.change(input(), { target: { value: "@", selectionStart: 1 } });
    expect(screen.queryByTitle("Open omnigent")).not.toBeInTheDocument();
  });

  it("opens the menu and delivers [Attached: …] for an acp:<slug> agent when the host advertises workspace_file_mentions", async () => {
    mockAgents([testAgent("acp1", "Demo ACP", { display_name: "Demo ACP", harness: "acp:demo" })]);
    mockHosts([
      {
        ...host("online"),
        configured_harnesses: { "acp:demo": true },
        workspace_file_mentions: null,
      },
    ]);
    vi.mocked(useHostFileMentions).mockImplementation((id) =>
      id === "host_1" ? { "acp:demo": true } : null,
    );
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_acp" }),
    } as unknown as Response);
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );
    fireEvent.change(input(), { target: { value: "Read @", selectionStart: 6 } });
    expect(screen.getByTitle("Open omnigent")).toBeInTheDocument();
    fireEvent.click(screen.getByTitle("Attach README.md"));
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await waitFor(() => expect(setPendingInitialPromptMock).toHaveBeenCalled());
    const [, payload] = setPendingInitialPromptMock.mock.calls[0]!;
    expect((payload as { text: string }).text).toBe("Read [Attached: README.md]");
  });

  it("does NOT open the file menu for an acp:<slug> agent when the host omits workspace_file_mentions", async () => {
    mockAgents([testAgent("acp1", "Demo ACP", { display_name: "Demo ACP", harness: "acp:demo" })]);
    mockHosts([
      {
        ...host("online"),
        configured_harnesses: { "acp:demo": true },
      },
    ]);
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );
    fireEvent.change(input(), { target: { value: "@", selectionStart: 1 } });
    expect(screen.queryByTitle("Open omnigent")).not.toBeInTheDocument();
  });

  it("tags a loaded session for any agent and delivers its marker", async () => {
    mockAgents([
      testAgent("sdk1", "my-sdk-agent", { display_name: "SDK Agent", harness: "claude-sdk" }),
    ]);
    useConversationsMock.mockReturnValue({
      data: {
        pages: [
          {
            data: [
              { id: "s_alpha", object: "conversation", title: "Alpha planning", labels: {} },
              { id: "s_old", object: "conversation", title: "Old", labels: {}, archived: true },
            ],
          },
        ],
      },
    });
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    renderLanding();

    // A bare "@" opens to cached sessions only: no files for an SDK agent, no archived rows.
    fireEvent.change(input(), { target: { value: "@", selectionStart: 1 } });
    expect(screen.queryByTitle("Open omnigent")).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId("session-mention-category-sessions"));
    expect(screen.queryByTitle("Tag session Old")).not.toBeInTheDocument();
    fireEvent.click(screen.getByTitle("Tag session Alpha planning"));
    expect((input() as HTMLTextAreaElement).value).toBe("@Alpha planning ");
    expect(screen.getByTestId("composer-mention-token").textContent).toBe("@Alpha planning");

    const draft = "@Alpha planning continue it";
    fireEvent.change(input(), { target: { value: draft, selectionStart: draft.length } });
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() => expect(setPendingInitialPromptMock).toHaveBeenCalled());
    const [, payload] = setPendingInitialPromptMock.mock.calls[0]!;
    expect((payload as { text: string }).text).toMatch(
      /^\[Session: "Alpha planning" id=s_alpha subagent=no\] continue it\n\n\[Tagged sessions:[^\]]*\]$/,
    );
  });

  it("drills into a folder and delivers the chosen file as a workspace-relative marker", async () => {
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );

    fireEvent.change(input(), { target: { value: "@", selectionStart: 1 } });
    // Nested files are hidden until the folder is opened (drill-down).
    expect(screen.queryByTitle("Attach cli.py")).not.toBeInTheDocument();
    fireEvent.click(screen.getByTitle("Open omnigent"));
    fireEvent.click(screen.getByTitle("Attach cli.py"));
    // The token is the workspace-relative path, not the host-absolute one.
    expect((input() as HTMLTextAreaElement).value).toBe("@omnigent/cli.py ");

    const draft = "@omnigent/cli.py explain this";
    fireEvent.change(input(), { target: { value: draft, selectionStart: draft.length } });
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    // The contract: the first message carries "[Attached: <relpath>]" so the
    // runner (rooted at the workspace) reads the on-disk file — relative, never
    // the "/Users/corey/repo/…" absolute path the host filesystem returned.
    await waitFor(() => expect(setPendingInitialPromptMock).toHaveBeenCalled());
    const [, payload] = setPendingInitialPromptMock.mock.calls[0]!;
    expect((payload as { text: string }).text).toBe("[Attached: omnigent/cli.py] explain this");
  });

  it("keeps a tag when text is typed right after its token", async () => {
    resetCodeMirrorComposerLoadForTests(async () => CodeMirrorModule);
    renderLanding({
      features: {
        harness_install: false,
        codex_plan_at_launch: true,
        chat_composer_codemirror: true,
      },
    });
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );
    await waitFor(() =>
      expect(document.querySelector('[data-composer-engine="codemirror"]')).not.toBeNull(),
    );
    act(() => insertComposerText(composerTargetOf(input())!, "@RE"));
    fireEvent.click(screen.getByTitle("Attach README.md"));
    expect(composerTargetOf(input())!.value).toBe("@README.md ");

    act(() => {
      EditorView.findFromDOM(input())!.dispatch({
        changes: { from: 10, insert: "x" },
        selection: { anchor: 11 },
        userEvent: "input.type",
      });
    });
    expect(composerTargetOf(input())!.value).toBe("@README.md x ");
    expect(screen.getByTestId("composer-mention-token").textContent).toBe("@README.md");
  });

  it("suppresses stale parent rows while a drilled directory is still loading", async () => {
    // ``useHostFilesystem`` keeps the previous directory's rows on screen as
    // placeholder data while the next fetch is in flight (keepPreviousData):
    // ``isLoading`` is false, only ``isPlaceholderData`` is true. If the menu
    // rendered that placeholder it would show the *parent's* files as though
    // they lived inside the drilled child, and a click/Enter would attach the
    // wrong entry. The menu must collapse to "Loading…" until the child's own
    // listing arrives.
    const rootEntries = [dir(`${ROOT}/omnigent`), file(`${ROOT}/README.md`)];
    useHostFilesystemMock.mockImplementation(((_hostId: string | null, path: string | null) => {
      // Root resolves normally; the drilled path is still serving the parent's
      // rows as placeholder data (the mid-fetch window we're regression-testing).
      const isPlaceholderData = path !== ROOT;
      return {
        data: { entries: rootEntries, truncated: false },
        isLoading: false,
        error: null,
        isPlaceholderData,
      };
    }) as unknown as typeof useHostFilesystem);

    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );

    fireEvent.change(input(), { target: { value: "@", selectionStart: 1 } });
    // Root listing renders its rows.
    expect(screen.getByTitle("Open omnigent")).toBeInTheDocument();
    fireEvent.click(screen.getByTitle("Open omnigent"));

    // Drilled-but-loading: the loading row shows and the parent's stale rows are
    // gone (without the isPlaceholderData guard they'd appear as the child's).
    expect(screen.getByText("Loading…")).toBeInTheDocument();
    expect(screen.queryByTitle("Attach README.md")).not.toBeInTheDocument();
    expect(screen.queryByTitle("Open omnigent")).not.toBeInTheDocument();
  });

  it("attaches a whole folder with a trailing-slash marker", async () => {
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );

    fireEvent.change(input(), { target: { value: "@", selectionStart: 1 } });
    // The folder row's "+" button attaches the directory as a unit.
    fireEvent.click(screen.getByLabelText("Attach whole folder omnigent"));
    expect(screen.getByTestId("composer-mention-token").textContent).toBe("@omnigent/");

    const draft = "@omnigent/ review it";
    fireEvent.change(input(), { target: { value: draft, selectionStart: draft.length } });
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() => expect(setPendingInitialPromptMock).toHaveBeenCalled());
    const [, payload] = setPendingInitialPromptMock.mock.calls[0]!;
    expect((payload as { text: string }).text).toBe("[Attached: omnigent/] review it");
  });

  it("keeps a tagged session when the landing draft is restored after a remount", async () => {
    mockAgents([
      testAgent("sdk1", "my-sdk-agent", { display_name: "SDK Agent", harness: "claude-sdk" }),
    ]);
    useConversationsMock.mockReturnValue({
      data: {
        pages: [
          {
            data: [{ id: "s_alpha", object: "conversation", title: "Alpha planning", labels: {} }],
          },
        ],
      },
    });
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    const first = renderLanding();
    fireEvent.change(input(), { target: { value: "Ask @alpha", selectionStart: 10 } });
    fireEvent.click(screen.getByTitle("Tag session Alpha planning"));
    const draft = "Ask @Alpha planning to review";
    fireEvent.change(input(), { target: { value: draft, selectionStart: draft.length } });
    // Navigating into a session and back unmounts and remounts the landing screen.
    first.unmount();
    renderLanding();
    expect((input() as HTMLTextAreaElement).value).toBe(draft);
    expect(screen.getByTestId("composer-mention-token").textContent).toBe("@Alpha planning");
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() => expect(setPendingInitialPromptMock).toHaveBeenCalled());
    const [, payload] = setPendingInitialPromptMock.mock.calls[0]!;
    expect((payload as { text: string }).text).toMatch(
      /^Ask \[Session: "Alpha planning" id=s_alpha subagent=no\] to review\n\n\[Tagged sessions:/,
    );
  });

  describe("when a prompt replaces a draft with tags", () => {
    beforeEach(() => {
      mockAgents([
        testAgent("sdk1", "my-sdk-agent", { display_name: "SDK Agent", harness: "claude-sdk" }),
      ]);
      useConversationsMock.mockReturnValue({
        data: {
          pages: [
            { data: [{ id: "s_parked", object: "conversation", title: "Plan", labels: {} }] },
          ],
        },
      });
      authenticatedFetchMock.mockResolvedValue({
        ok: true,
        json: async () => ({ id: "conv_new" }),
      } as unknown as Response);
    });

    function tagPlan() {
      fireEvent.change(input(), { target: { value: "Read @pla", selectionStart: 9 } });
      fireEvent.click(screen.getByTitle("Tag session Plan"));
      expect(screen.getByTestId("composer-mention-token").textContent).toBe("@Plan");
    }

    async function sentText(): Promise<string> {
      fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
      await waitFor(() => expect(setPendingInitialPromptMock).toHaveBeenCalled());
      return (setPendingInitialPromptMock.mock.calls[0]![1] as { text: string }).text;
    }

    it.each([
      ["a prompt link", () => "/?prompt=Ask+%40Plan"],
      ["a handoff", () => newSessionLocation("Ask @Plan", [])],
    ])("drops the parked draft's tags when %s replaces it on mount", async (_case, link) => {
      const parked = renderLanding();
      tagPlan();
      parked.unmount();
      renderLanding({}, link());
      expect(input()).toHaveValue("Ask @Plan");
      // The replacement's "@Plan" is literal text, not the parked session.
      expect(await sentText()).toBe("Ask @Plan");
    });

    it("keeps the parked draft's tags when a link adds text after it on mount", async () => {
      const parked = renderLanding();
      tagPlan();
      parked.unmount();
      renderLanding({}, "/?prompt=Start+note&prompt_append=%3E+Card+B");
      expect(input()).toHaveValue("Read @Plan\n\n> Card B");
      expect(screen.getByTestId("composer-mention-token").textContent).toBe("@Plan");
      expect(await sentText()).toMatch(/^Read \[Session: "Plan" id=s_parked subagent=no\]/);
    });

    it("drops the tags when a prompt link replaces the text while mounted", async () => {
      renderLanding();
      tagPlan();
      fireEvent.click(screen.getByRole("button", { name: "Open another prompt link" }));
      expect(input()).toHaveValue("Another request");
      const typed = "Another request @Plan";
      fireEvent.change(input(), { target: { value: typed, selectionStart: typed.length } });
      expect(await sentText()).toBe(typed);
    });
  });

  it("deletes a tagged token whole on Backspace", () => {
    renderLanding();
    fireEvent.change(input(), { target: { value: "@", selectionStart: 1 } });
    fireEvent.click(screen.getByTitle("Attach README.md"));
    fireEvent.change(input(), { target: { value: "@README.md", selectionStart: 10 } });
    fireEvent.keyDown(input(), { key: "Backspace" });
    expect((input() as HTMLTextAreaElement).value).toBe("");
    expect(screen.queryByTestId("composer-mention-token")).not.toBeInTheDocument();
    // Enter right away must not complete the mention that was just deleted.
    fireEvent.keyDown(input(), { key: "Enter" });
    expect((input() as HTMLTextAreaElement).value).toBe("");
    expect(screen.queryByTestId("composer-mention-token")).not.toBeInTheDocument();
    // Retyping the same text without picking it is literal, not the deleted tag.
    fireEvent.change(input(), { target: { value: "read @README.md now", selectionStart: 19 } });
    expect(screen.queryByTestId("composer-mention-token")).not.toBeInTheDocument();
  });

  it("brings a token deleted with Backspace back, still tagged, on undo", () => {
    renderLanding();
    fireEvent.change(input(), { target: { value: "@", selectionStart: 1 } });
    fireEvent.click(screen.getByTitle("Attach README.md"));
    fireEvent.change(input(), { target: { value: "Read @README.md", selectionStart: 15 } });
    fireEvent.keyDown(input(), { key: "Backspace" });
    expect(screen.queryByTestId("composer-mention-token")).not.toBeInTheDocument();

    // The textarea's own undo reports itself as a historyUndo input.
    const textarea = input() as HTMLTextAreaElement;
    act(() => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(
        textarea,
        "Read @README.md",
      );
      textarea.dispatchEvent(new InputEvent("input", { bubbles: true, inputType: "historyUndo" }));
    });
    expect(screen.getByTestId("composer-mention-token").textContent).toBe("@README.md");
  });
});

// ---------------------------------------------------------------------------
// Agent picker + Edit settings
//
// Tapping a row commits the pick and closes the menu. Edit opens the selected
// entry's adjacent settings flyout on desktop and its in-menu page on mobile.
// ---------------------------------------------------------------------------

describe("NewChatLandingScreen agent picker + Edit settings", () => {
  beforeEach(setupLandingMocks);
  afterEach(() => {
    cleanup();
    localStorage.clear();
  });

  /** Open the picker (Radix opens on pointerdown). */
  function openPicker(): void {
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
  }

  it("selects an agent by clicking its row (no inline knobs in the dropdown)", () => {
    renderLanding();
    openPicker();
    // The dropdown lists agents only — no config knobs live inside it.
    expect(screen.getByTestId("new-chat-landing-agent-a1")).toBeTruthy();
    expect(screen.queryByTestId("new-chat-landing-config-approval")).toBeNull();
    // Clicking a2 (Codex) commits the pick — the trigger reflects it.
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-a2"));
    expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(
      "Codex, Model GPT-5.5",
    );
  });

  it("hides Codex's transport namespace in the new-session model label", () => {
    const wireModel = "system.ai.gpt-6-astra";
    useHostModelOptionsMock.mockImplementation(
      (_hostId, harness) =>
        (harness === "codex-native"
          ? {
              ...CODEX_MODEL_OPTIONS_RESULT,
              data: [
                {
                  id: wireModel,
                  model: wireModel,
                  displayName: wireModel,
                  isDefault: true,
                  supportedReasoningEfforts: [{ reasoningEffort: "xhigh" }],
                },
              ],
            }
          : CLAUDE_MODEL_OPTIONS_RESULT) as unknown as ReturnType<typeof useHostModelOptions>,
    );

    renderLanding();
    selectAgent("a2");

    const picker = screen.getByTestId("new-chat-landing-agent-select");
    expect(picker).toHaveAccessibleName("Codex, Model gpt-6-astra");
    expect(picker).not.toHaveTextContent("system.ai");
    openAgentModels("a2");
    expect(screen.getByRole("menuitemcheckbox", { name: "gpt-6-astra" })).toBeVisible();
  });

  it("edits Claude models without opening a permissions modal", () => {
    renderLanding();
    openAgentModels("a1");
    expect(screen.getByTestId("new-chat-landing-agent-models")).toBeVisible();
    expect(screen.queryByTestId("new-chat-landing-config-gear")).toBeNull();
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("summarizes the current settings across the integrated controls", () => {
    renderLanding();
    pickPermissionOption("plan");
    expect(screen.getByTestId("new-chat-landing-agent-model-value")).toHaveTextContent("Default");
    expect(screen.getByTestId("new-chat-landing-permission-chip")).toHaveTextContent("Plan");
  });

  it("shows the selected host's model provider in the compact selector tooltip", async () => {
    useHostModelOptionsMock.mockImplementation(
      (_hostId, harness) =>
        (harness === "claude-native"
          ? {
              ...CLAUDE_MODEL_OPTIONS_RESULT,
              data: CLAUDE_MODEL_OPTIONS_RESULT.data.map((model) => ({
                ...model,
                source: { kind: "subscription", label: "Subscription", name: "claude" },
              })),
            }
          : CODEX_MODEL_OPTIONS_RESULT) as unknown as ReturnType<typeof useHostModelOptions>,
    );
    renderLanding();
    const picker = screen.getByTestId("new-chat-landing-agent-select");
    expect(picker).not.toHaveAttribute("title");
    fireEvent.focus(picker);
    const pickerTooltip = await screen.findByTestId("new-chat-landing-agent-tooltip");
    expect(pickerTooltip).toHaveTextContent("Harness: Claude Code");
    expect(pickerTooltip).toHaveTextContent("Model: Default");
    expect(pickerTooltip).not.toHaveTextContent("Effort:");
    expect(pickerTooltip).toHaveTextContent("Connection: Claude subscription");
    fireEvent.blur(picker);
  });

  it("reflects an armed Codex bypass in the anchored Approval control", () => {
    renderLanding();
    selectAgent("a2");
    pickPermissionOption("bypass");
    const approval = screen.getByTestId("new-chat-landing-permission-chip");
    expect(approval).toHaveAccessibleName("Permission mode: Bypass approvals & sandbox");
  });

  it("does not change permissions when the hand menu is dismissed without a selection", () => {
    renderLanding();
    openPermissions();
    fireEvent.pointerMove(screen.getByRole("menuitemradio", { name: "Plan" }));
    closeMenu();
    expect(screen.getByTestId("new-chat-landing-permission-chip")).toHaveAccessibleName(
      "Permission mode: Manual",
    );
  });

  it("commits Claude permissions immediately and remembers them on a fresh visit", () => {
    renderLanding();
    pickPermissionOption("plan");
    expect(readHarnessOptions("claude-native").mode).toBe("plan");
    expect(screen.queryByRole("dialog")).toBeNull();
    remountLanding();
    expect(screen.getByTestId("new-chat-landing-permission-chip")).toHaveAccessibleName(
      "Permission mode: Plan",
    );
  });

  it("hides Edit for a harness with no configurable settings", () => {
    mockAgents([
      testAgent("a_bare", "opencode-native-ui", {
        display_name: "OpenCode",
        harness: "opencode-native",
      }),
    ]);
    renderLanding({ smart_routing_enabled: true });
    openPicker();
    expect(screen.getByTestId("new-chat-landing-agent-a_bare")).toBeVisible();
    expect(screen.queryByTestId("new-chat-landing-agent-config-a_bare")).toBeNull();
    expect(screen.queryByTestId("new-chat-landing-config-gear")).toBeNull();
  });
});

describe("NewChatLandingScreen custom-agent sandbox gating", () => {
  beforeEach(setupLandingMocks);
  afterEach(() => {
    cleanup();
    localStorage.clear();
  });

  // Select the managed sandbox as the target. The default mocks give one
  // online host (auto-selected), so we open the host chip and pick the
  // sandbox option pinned at the top.
  async function selectSandbox(): Promise<void> {
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-sandbox-option"));
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-host-chip").getAttribute("aria-label")).toContain(
        "Sandbox",
      ),
    );
  }

  it("hides 'Create custom agent' on a sandbox", async () => {
    renderLanding({ managed_sandboxes_enabled: true });
    await selectSandbox();
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    // The item is omitted entirely on a sandbox target.
    expect(screen.queryByTestId("new-chat-landing-create-agent")).toBeNull();
    expect(screen.queryByTestId("new-chat-landing-custom-agents")).toBeNull();
  });

  it("shows 'Create custom agent' on a host and opens the dialog", async () => {
    renderLanding({ managed_sandboxes_enabled: true });
    // The managed default is the sandbox even with a host present, so switch
    // to the connected host (machine-1) first.
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-host-chip").getAttribute("aria-label")).toContain(
        "Sandbox",
      ),
    );
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-host-host_1"));
    await waitFor(() =>
      expect(
        screen.getByTestId("new-chat-landing-host-chip").getAttribute("aria-label"),
      ).not.toContain("Sandbox"),
    );
    // Open the create dialog through the custom-agents submenu.
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-custom-agents"));
    const createItem = screen.getByTestId("new-chat-landing-create-agent");
    fireEvent.click(createItem);
    await waitFor(() => expect(screen.getByTestId("create-agent-dialog")).toBeVisible());
    for (const field of ["name", "description", "harness", "model", "instructions", "add-mcp"]) {
      expect(screen.getByTestId(`create-agent-${field}`)).toBeVisible();
    }
  });

  it("lists your own agent on a native harness under Other..., not among the harnesses", async () => {
    mockAgents([
      ...DEFAULT_LANDING_AGENTS,
      testAgent("ag_orion", "orion", {
        display_name: "Orion",
        harness: "claude-native",
        builtin: false,
        mine: true,
      }),
    ]);
    renderLanding({ agent_install: true });

    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    expect(screen.queryByTestId("new-chat-landing-agent-ag_orion")).toBeNull();
    fireEvent.click(screen.getByTestId("new-chat-landing-custom-agents"));
    expect(await screen.findByTestId("new-chat-landing-agent-ag_orion")).toBeVisible();
  });

  it("cancels a custom agent without replacing the selected agent", async () => {
    renderLanding();
    const agentPicker = screen.getByTestId("new-chat-landing-agent-select");
    expect(agentPicker).toHaveAccessibleName(/Claude Code/);
    fireEvent.pointerDown(agentPicker, { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-custom-agents"));
    fireEvent.click(screen.getByTestId("new-chat-landing-create-agent"));

    const dialog = await screen.findByTestId("create-agent-dialog");
    fireEvent.change(screen.getByTestId("create-agent-name"), {
      target: { value: "should-not-persist" },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));

    await waitFor(() => expect(screen.queryByTestId("create-agent-dialog")).toBeNull());
    expect(agentPicker).toHaveAccessibleName(/Claude Code/);
    fireEvent.pointerDown(agentPicker, { button: 0 });
    expect(screen.queryByTestId("new-chat-landing-agent-pending")).toBeNull();
  });

  it("hides Import bundle on a server without agent install", async () => {
    renderLanding();
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-custom-agents"));
    fireEvent.click(screen.getByTestId("new-chat-landing-create-agent"));
    await screen.findByTestId("create-agent-dialog");
    expect(screen.queryByTestId("create-agent-import")).toBeNull();
  });

  it("imports a bundle and selects it from your refreshed agents", async () => {
    // The merged picker query may still be waiting on sessions; selection must
    // come from your agents the import refetches, not the merged cache.
    const orion: AvailableAgent = {
      id: "ag_orion",
      name: "orion",
      display_name: "Orion",
      description: null,
      harness: "claude-sdk",
      skills: [],
    };
    vi.mocked(installAgentBundle).mockResolvedValue({ id: "ag_orion", name: "orion" });
    vi.mocked(fetchUserAgents).mockResolvedValue({ agents: [orion], truncated: false });
    mockAgents([...DEFAULT_LANDING_AGENTS, orion]);
    renderLanding({ agent_install: true });

    const agentPicker = screen.getByTestId("new-chat-landing-agent-select");
    fireEvent.pointerDown(agentPicker, { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-custom-agents"));
    fireEvent.click(screen.getByTestId("new-chat-landing-create-agent"));
    await screen.findByTestId("create-agent-dialog");
    fireEvent.change(screen.getByTestId("create-agent-import-input"), {
      target: { files: [new File([new Uint8Array([0x1f, 0x8b])], "orion.tar.gz")] },
    });

    await waitFor(() => expect(screen.queryByTestId("create-agent-dialog")).toBeNull());
    expect(fetchUserAgents).toHaveBeenCalled();
    await waitFor(() => expect(agentPicker).toHaveAccessibleName(/Orion/));
  });

  it("says so when an imported agent is missing from the picker list", async () => {
    vi.mocked(installAgentBundle).mockResolvedValue({ id: "ag_orion", name: "orion" });
    vi.mocked(fetchUserAgents).mockResolvedValue({ agents: [], truncated: false });
    // The refreshed picker list exists but lacks the import.
    const lists = vi
      .spyOn(QueryClient.prototype, "getQueriesData")
      .mockReturnValue([[["available-agents"], DEFAULT_LANDING_AGENTS]]);
    onTestFinished(() => lists.mockRestore());
    renderLanding({ agent_install: true });

    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-custom-agents"));
    fireEvent.click(screen.getByTestId("new-chat-landing-create-agent"));
    await screen.findByTestId("create-agent-dialog");
    fireEvent.change(screen.getByTestId("create-agent-import-input"), {
      target: { files: [new File([new Uint8Array([0x1f, 0x8b])], "orion.tar.gz")] },
    });

    expect(await screen.findByTestId("create-agent-import-error")).toHaveTextContent(
      "Installed orion, but couldn't select it: it is not in the agent list",
    );
    expect(screen.getByTestId("create-agent-dialog")).toBeInTheDocument();
  });

  // Switch the target to the connected host, then create + submit a pending
  // custom agent from the dialog so it becomes the selected agent.
  async function createAndSelectPendingAgentOnHost(harnessLabel: string): Promise<void> {
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-host-chip").getAttribute("aria-label")).toContain(
        "Sandbox",
      ),
    );
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-host-host_1"));
    await waitFor(() =>
      expect(
        screen.getByTestId("new-chat-landing-host-chip").getAttribute("aria-label"),
      ).not.toContain("Sandbox"),
    );
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-custom-agents"));
    fireEvent.click(screen.getByTestId("new-chat-landing-create-agent"));
    await waitFor(() => expect(screen.getByTestId("create-agent-dialog")).toBeTruthy());
    fireEvent.change(screen.getByTestId("create-agent-name"), { target: { value: "my-agent" } });
    fireEvent.change(screen.getByTestId("create-agent-model"), {
      target: { value: "claude-sonnet-4-20250514" },
    });
    fireEvent.click(screen.getByTestId("create-agent-harness"));
    fireEvent.click(screen.getByRole("option", { name: harnessLabel }));
    fireEvent.click(screen.getByTestId("create-agent-submit"));
    await waitFor(() => expect(screen.queryByTestId("create-agent-dialog")).toBeNull());
  }

  it("blocks a pending custom Genie agent's asking mode until Full Access is selected", async () => {
    const agentLabels = await import("@/lib/agentLabels");
    const catalog = vi.spyOn(agentLabels, "useBrainHarnessLabels").mockReturnValue({
      ...agentLabels.BRAIN_HARNESS_LABELS,
      genie: "Genie",
    });
    onTestFinished(() => catalog.mockRestore());
    const agentBundle = await import("@/lib/agentBundle");
    const build = vi
      .spyOn(agentBundle, "buildAgentBundle")
      .mockResolvedValue(new File(["x"], "bundle.tar.gz"));
    onTestFinished(() => build.mockRestore());
    mockHosts([host("online")]);
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new", agent_id: "ag_new" }),
    } as Response);
    renderLanding({ managed_sandboxes_enabled: true, session_create_permission_modes: true });
    await createAndSelectPendingAgentOnHost("Genie");
    pickPermissionOption("ask-for-approval");
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "review the release notes" },
    });
    const submit = screen.getByTestId("new-chat-landing-submit");
    expect(submit).toBeDisabled();
    fireEvent.pointerLeave(screen.getByTestId("new-chat-landing-permission-chip"), {
      pointerType: "mouse",
    });
    fireEvent.pointerMove(submit.parentElement!, { pointerType: "mouse" });
    await waitFor(() =>
      expect(screen.getByRole("tooltip")).toHaveTextContent(
        "Save this agent or choose Full Access to start.",
      ),
    );
    fireEvent.submit(screen.getByTestId("new-chat-landing-composer"));
    expect(authenticatedFetchMock).not.toHaveBeenCalled();
    pickPermissionOption("full-access");
    expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled();
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await waitFor(() =>
      expect(authenticatedFetchMock.mock.calls.some(([url]) => url === "/v1/sessions")).toBe(true),
    );
    const [, init] = authenticatedFetchMock.mock.calls.find(([url]) => url === "/v1/sessions")!;
    const form = (init as RequestInit).body as FormData;
    const metadata = JSON.parse(form.get("metadata") as string);
    expect(metadata).not.toHaveProperty("terminal_launch_args");
    expect(metadata).not.toHaveProperty("permission_mode");
  });

  it("disables Plan for pending custom Codex agents and drops them on a sandbox switch", async () => {
    const agentLabels = await import("@/lib/agentLabels");
    const catalog = vi.spyOn(agentLabels, "useBrainHarnessLabels").mockReturnValue({
      ...agentLabels.BRAIN_HARNESS_LABELS,
      "codex-native": "Codex CLI",
    });
    onTestFinished(() => catalog.mockRestore());
    renderLanding({ managed_sandboxes_enabled: true });
    await createAndSelectPendingAgentOnHost("Codex CLI");
    fireEvent.pointerDown(screen.getByRole("button", { name: "Add" }), { button: 0 });
    const plan = screen.getByTestId("composer-plan-action");
    expect(plan).toHaveAttribute("aria-disabled", "true");
    expect(plan).toHaveAttribute(
      "title",
      "Turn Plan mode on after this custom agent's session starts",
    );
    closeMenu();
    // Switch back to the sandbox: the pending pick can't run there, so the
    // selection falls back to a real agent and the pending row disappears.
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-sandbox-option"));
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-host-chip").getAttribute("aria-label")).toContain(
        "Sandbox",
      ),
    );
    expect(screen.getByTestId("new-chat-landing-agent-select").textContent).not.toContain(
      "my-agent",
    );
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    expect(screen.queryByTestId("new-chat-landing-agent-pending")).toBeNull();
  });

  it("gates an Agent SDK override and submit on the profile's declared harnesses", async () => {
    vi.mocked(fetchSandboxProfiles).mockResolvedValue({
      profiles: [
        {
          id: "build",
          name: "Build image",
          description: "",
          provider: "agent_sandbox",
          revision: "rev-1",
          harnesses: ["claude-native", "codex-native", "claude-sdk"],
        },
      ],
      managed_providers: ["agent_sandbox"],
      default_profile_ids: { agent_sandbox: "build" },
      next_cursor: null,
    });
    mockAgents([
      ...DEFAULT_LANDING_AGENTS,
      testAgent("a3", "polly", { display_name: "Polly", harness: "claude-sdk" }),
    ]);
    authenticatedFetchMock.mockResolvedValue(new Response(JSON.stringify({ id: "conv_gated" })));
    renderLanding({
      features: { sandbox_profiles: true },
      managed_sandboxes_enabled: true,
      sandbox_provider: "agent_sandbox",
      sandbox_providers: ["agent_sandbox"],
    });
    // Choose the Pi override on the host, then move to a sandbox whose profile ships the agent's
    // own claude-sdk harness but not Pi, so only the override can block it.
    selectAgent("a3");
    openAgentConfig("a3");
    pickSelectOption("new-chat-landing-config-harness", "Pi");
    saveConfig();
    await selectSandbox();
    expect(
      await screen.findByRole("button", { name: "Sandbox profile: Build image" }),
    ).toBeVisible();

    openAgentConfig("a3");
    const pi = screen.getByTestId("new-chat-landing-harness-pi");
    expect(pi).toHaveAttribute("data-disabled");
    expect(pi).toHaveTextContent("Not installed");
    expect(pi).toHaveAttribute(
      "title",
      "Pi isn't installed on the Build image sandbox profile. Choose another harness or profile.",
    );
    closeMenu();

    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "build it" },
    });
    await waitFor(() => expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled());
    expect(
      screen.getByText(
        "Pi isn't installed on the Build image sandbox profile. Choose another harness or profile.",
      ),
    ).toBeVisible();
    expect(authenticatedFetchMock).not.toHaveBeenCalled();
  });

  it("blocks submit for an authored agent whose harness the profile doesn't ship", async () => {
    vi.mocked(fetchSandboxProfiles).mockResolvedValue({
      profiles: [
        {
          id: "build",
          name: "Build image",
          description: "",
          provider: "agent_sandbox",
          revision: "rev-1",
          harnesses: ["claude-native", "codex-native"],
        },
      ],
      managed_providers: ["agent_sandbox"],
      default_profile_ids: { agent_sandbox: "build" },
      next_cursor: null,
    });
    // openai-agents has no Agent SDK menu label, so the check can't rely on that catalog.
    mockAgents([
      ...DEFAULT_LANDING_AGENTS,
      testAgent("a4", "researcher", {
        display_name: "Researcher",
        harness: "openai-agents",
        builtin: false,
        mine: true,
      }),
    ]);
    authenticatedFetchMock.mockResolvedValue(new Response(JSON.stringify({ id: "conv_gated" })));
    renderLanding({
      features: { sandbox_profiles: true },
      managed_sandboxes_enabled: true,
      sandbox_provider: "agent_sandbox",
      sandbox_providers: ["agent_sandbox"],
    });
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-custom-agents"));
    fireEvent.click(await screen.findByTestId("new-chat-landing-agent-a4"));
    closeMenu();
    await selectSandbox();
    expect(
      await screen.findByRole("button", { name: "Sandbox profile: Build image" }),
    ).toBeVisible();

    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "research it" },
    });
    await waitFor(() => expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled());
    expect(
      screen.getByText(
        "Researcher isn't installed on the Build image sandbox profile. Choose another harness or profile.",
      ),
    ).toBeVisible();
    expect(authenticatedFetchMock).not.toHaveBeenCalled();
  });

  // Agents whose bundle names its harness only through executor.type report that spelling.
  it.each([
    ["claude_sdk", "claude-sdk"],
    ["agents_sdk", "openai-agents"],
  ])("lets an agent reporting %s through on a profile that ships %s", async (reported, shipped) => {
    vi.mocked(fetchSandboxProfiles).mockResolvedValue({
      profiles: [
        {
          id: "build",
          name: "Build image",
          description: "",
          provider: "agent_sandbox",
          revision: "rev-1",
          harnesses: [shipped],
        },
      ],
      managed_providers: ["agent_sandbox"],
      default_profile_ids: { agent_sandbox: "build" },
      next_cursor: null,
    });
    mockAgents([
      ...DEFAULT_LANDING_AGENTS,
      testAgent("a4", "researcher", {
        display_name: "Researcher",
        harness: reported,
        builtin: false,
        mine: true,
      }),
    ]);
    renderLanding({
      features: { sandbox_profiles: true },
      managed_sandboxes_enabled: true,
      sandbox_provider: "agent_sandbox",
      sandbox_providers: ["agent_sandbox"],
    });
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-custom-agents"));
    fireEvent.click(await screen.findByTestId("new-chat-landing-agent-a4"));
    closeMenu();
    await selectSandbox();
    expect(
      await screen.findByRole("button", { name: "Sandbox profile: Build image" }),
    ).toBeVisible();

    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "research it" },
    });
    await waitFor(() => expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled());
    expect(screen.queryByText(/isn't installed on the Build image sandbox profile/)).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// Mobile drill-in navigation
//
// Touch devices can't hover, so the desktop submenu flyouts ("More" for
// needs-setup harnesses, custom-agent "Other...") are unreachable there. Below the
// `md` breakpoint the picker swaps its contents in place: tapping the row
// drills into that group's page with a Back row. jsdom's matchMedia mock
// reports non-mobile, so these tests force the `max-width` query to match.
// ---------------------------------------------------------------------------

function forceMobileViewport(): () => void {
  const real = window.matchMedia;
  const originalWidth = window.innerWidth;
  window.innerWidth = 390;
  window.matchMedia = ((query: string) => ({
    get matches() {
      return /max-width/.test(query)
        ? window.innerWidth < MOBILE_BREAKPOINT_PX
        : /min-width/.test(query) && window.innerWidth >= MOBILE_BREAKPOINT_PX;
    },
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: (_type: string, listener: EventListener) =>
      window.addEventListener("resize", listener),
    removeEventListener: (_type: string, listener: EventListener) =>
      window.removeEventListener("resize", listener),
    dispatchEvent: () => false,
  })) as typeof window.matchMedia;
  return () => {
    window.matchMedia = real;
    window.innerWidth = originalWidth;
  };
}

describe("NewChatLandingScreen agent picker (mobile drill-in)", () => {
  let restoreViewport: () => void;
  beforeEach(() => {
    setupLandingMocks();
    restoreViewport = forceMobileViewport();
  });
  afterEach(() => {
    restoreViewport();
    cleanup();
    localStorage.clear();
  });

  function openPicker(): void {
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
  }

  it("keeps the phone composer docked with glass and safe-area padding", async () => {
    renderLanding(FACTORY_IDEAS_INFO);
    const landing = screen.getByTestId("new-chat-landing");
    const composer = screen.getByTestId("new-chat-landing-composer");
    const surface = screen.getByTestId("new-chat-landing-composer-surface");
    expect(landing).toHaveClass("items-stretch");
    expect(landing).not.toHaveClass("overflow-y-auto", "new-session-home");
    expect(surface.parentElement).not.toHaveClass("new-session-home-content");
    expect(surface.parentElement).toHaveClass("pb-[max(16px,env(safe-area-inset-bottom))]");
    expect(surface).not.toHaveClass("new-session-home-surface");
    expect(composer).toHaveClass("bg-transparent", "border-0");
    expect(composer.querySelector(".omni-glass-surface")).not.toBeNull();
    expect(composer).not.toHaveClass("composer-reference-surface");
    const heading = screen.getByRole("heading", { name: "Start a new session in" });
    expect(heading.parentElement).toContainElement(
      screen.getByTestId("new-chat-landing-workspace-chip"),
    );
    expect(heading.parentElement).toHaveClass("flex-1", "max-md:min-h-0", "max-md:overflow-hidden");
    expect(heading.parentElement?.querySelector(":scope > svg, :scope > img")).toHaveClass(
      "h-14",
      "w-auto",
      "shrink-0",
    );
    expect(landing.querySelector(".new-session-home-heading")).toBeNull();
    expect(screen.queryByRole("heading", { name: /Good (morning|afternoon|evening)/ })).toBeNull();
    expect(screen.queryByRole("tablist", { name: "Project idea categories" })).toBeNull();
    expect(screen.queryByRole("heading", { name: "Build your Agent Factory" })).toBeNull();
    expect(landing.querySelector(".home-factory-loading")).toBeNull();
    const draft = "A long draft that must keep Send above the keyboard.\n".repeat(40);
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: draft },
    });
    expect(landing).not.toHaveClass("overflow-y-auto");
    expect(screen.getByTestId("new-chat-landing-submit")).toBeInTheDocument();

    window.innerWidth = MOBILE_BREAKPOINT_PX;
    fireEvent.resize(window);
    await screen.findByRole("tablist", { name: "Project idea categories" });
    expect(landing).toHaveClass("new-session-home", "overflow-y-auto");
    expect(screen.getByTestId("new-chat-landing-input")).toHaveValue(draft);
    expect(surface).toHaveClass("new-session-home-surface");

    window.innerWidth = 390;
    fireEvent.resize(window);
    expect(screen.getByRole("heading", { name: "Start a new session in" })).toBeVisible();
    expect(screen.getByTestId("new-chat-landing-input")).toHaveValue(draft);
    expect(screen.queryByRole("tablist", { name: "Project idea categories" })).toBeNull();
    expect(surface).not.toHaveClass("new-session-home-surface");
  });

  it("keeps harness configuration in one menu on narrow screens", () => {
    renderLanding();
    openPicker();
    const menu = screen.getByRole("menu");
    clickAgentConfig("a2");
    expect(screen.getAllByRole("menu")).toEqual([menu]);
    expect(screen.getByRole("menuitemcheckbox", { name: "GPT-5.6" })).toBeVisible();
    expect(screen.queryByText("Advanced settings")).toBeNull();
    expect(screen.queryByTestId("new-chat-landing-agent-a2")).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId("new-chat-landing-page-back"));
    expect(screen.getByTestId("new-chat-landing-agent-a2")).toBeVisible();
    closeMenu();
    pickPermissionOption("bypass");
    expect(screen.getByTestId("new-chat-landing-permission-chip")).toHaveAccessibleName(
      "Permission mode: Bypass approvals & sandbox",
    );
  });

  it.each(["cursor", "antigravity", "opencode"])(
    "selects %s without an empty mobile config page and can return to Claude models",
    (key) => {
      mockAgents(
        NATIVE_CODING_AGENTS.filter((native) => native.key === "claude" || native.key === key).map(
          (native) =>
            testAgent(`a_${native.key}`, native.agentName, {
              display_name: native.displayName,
              harness: native.harness,
            }),
        ),
      );
      renderLanding();
      selectUnconfiguredAgent(`a_${key}`);
      expect(screen.queryByRole("menu")).toBeNull();
      openPicker();
      clickAgentConfig("a_claude");
      expect(screen.getAllByRole("menu")).toHaveLength(1);
      expect(screen.getByTestId("new-chat-landing-agent-models")).toBeVisible();
      expect(screen.queryByText("Advanced settings")).toBeNull();
    },
  );

  it("promotes a secondary harness after returning from mobile configuration", () => {
    mockAgents(
      NATIVE_CODING_AGENTS.filter((native) =>
        ["claude", "pi", "opencode"].includes(native.key),
      ).map((native) =>
        testAgent(`a_${native.key}`, native.agentName, {
          display_name: native.displayName,
          harness: native.harness,
        }),
      ),
    );
    renderLanding();
    openPicker();
    fireEvent.click(screen.getByTestId("new-chat-landing-harness-more"));
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-config-a_pi"));
    expect(screen.getByTestId("new-chat-landing-agent-models")).toBeVisible();
    fireEvent.click(screen.getByTestId("new-chat-landing-page-back"));
    expect(screen.getByTestId("new-chat-landing-agent-a_pi")).toHaveAttribute(
      "data-active",
      "true",
    );
    fireEvent.click(screen.getByTestId("new-chat-landing-harness-more"));
    expect(screen.getByTestId("new-chat-landing-agent-a_opencode")).toBeVisible();
    expect(screen.queryByTestId("new-chat-landing-agent-a_pi")).toBeNull();
  });

  it("drills into the custom-agent Other page in place and returns via Back", () => {
    // A custom (non-builtin) agent lands in the custom-agent group.
    mockAgents([
      testAgent("a1", "claude-native-ui", {
        display_name: "Claude Code",
        harness: "claude-native",
      }),
      testAgent("ag_custom", "my-custom-agent", {
        display_name: "My Custom Agent",
        harness: "claude-sdk",
      }),
    ]);
    renderLanding();
    openPicker();
    // The custom agent isn't inline — it's behind the "Other..." row.
    expect(screen.queryByTestId("new-chat-landing-agent-ag_custom")).toBeNull();
    // Tapping drills into the page in place (Claude Code inline row is gone).
    fireEvent.click(screen.getByTestId("new-chat-landing-custom-agents"));
    expect(screen.getByTestId("new-chat-landing-agent-ag_custom")).toBeTruthy();
    expect(screen.queryByTestId("new-chat-landing-agent-a1")).toBeNull();
    // Back returns to the main list.
    fireEvent.click(screen.getByTestId("new-chat-landing-page-back"));
    expect(screen.getByTestId("new-chat-landing-agent-a1")).toBeTruthy();
    expect(screen.queryByTestId("new-chat-landing-agent-ag_custom")).toBeNull();
  });

  it("drills into the Other page for secondary harnesses", () => {
    mockAgents([
      testAgent("a1", "claude-native-ui", {
        display_name: "Claude Code",
        harness: "claude-native",
      }),
      testAgent("a_opencode", "opencode-native-ui", {
        display_name: "OpenCode",
        harness: "opencode-native",
      }),
    ]);
    renderLanding();
    openPicker();
    expect(screen.queryByTestId("new-chat-landing-agent-a_opencode")).toBeNull();
    fireEvent.click(screen.getByTestId("new-chat-landing-harness-more"));
    const opencode = screen.getByTestId("new-chat-landing-agent-a_opencode");
    expect(opencode.querySelector("img")).toHaveClass("size-4", "dark:invert");
    expect(decodeURIComponent(opencode.querySelector("img")?.getAttribute("src") ?? "")).toContain(
      "M16 6H8v12h8V6zm4 16H4V2h16v20z",
    );
    fireEvent.click(screen.getByTestId("new-chat-landing-page-back"));
    expect(screen.getByTestId("new-chat-landing-agent-a1")).toBeTruthy();
  });

  it("lists Genie third in the Other page, after OpenCode and Pi", () => {
    mockAgents([
      testAgent("a1", "claude-native-ui", {
        display_name: "Claude Code",
        harness: "claude-native",
      }),
      testAgent("a_kiro", "kiro-native-ui", { display_name: "Kiro", harness: "kiro-native" }),
      testAgent("g1", "genie", { display_name: "Genie", harness: "genie" }),
      testAgent("a_pi", "pi-native-ui", { display_name: "Pi", harness: "pi-native" }),
      testAgent("a_opencode", "opencode-native-ui", {
        display_name: "OpenCode",
        harness: "opencode-native",
      }),
    ]);
    renderLanding();
    openPicker();
    fireEvent.click(screen.getByTestId("new-chat-landing-harness-more"));
    const rows = screen
      .getAllByTestId(/^new-chat-landing-agent-(a_|g1$)/)
      .map((row) => row.dataset.testid);
    expect(rows).toEqual([
      "new-chat-landing-agent-a_opencode",
      "new-chat-landing-agent-a_pi",
      "new-chat-landing-agent-g1",
      "new-chat-landing-agent-a_kiro",
    ]);
  });
});

// ---------------------------------------------------------------------------
// Smart Routing (per-harness Model option) + the fully-auto Auto harness
//
// Two distinct products of the router, deliberately separate in the UI:
//  - "Smart Routing" is a Model choice on the two native harnesses whose
//    running CLI takes a per-turn model switch (claude-native / codex-native).
//    It sends cost_control_mode_override: "on" with NO model_override.
//  - The Auto harness is a harness choice on bundle agents: the router picks
//    harness AND model, so its config modal has nothing but Permissions.
// ---------------------------------------------------------------------------

describe("NewChatLandingScreen smart routing", () => {
  beforeEach(setupLandingMocks);
  afterEach(() => {
    cleanup();
    localStorage.clear();
  });

  // The Model row's option set per harness. Claude Code lists its own models
  // alongside Smart Routing; Codex resolves its catalog inside the running CLI
  // so the pre-launch row offers only what the create call can express. With
  // the server flag off, Smart Routing is never an option.
  it.each([
    ["Claude Code", "a1", true, "Smart Routing", "Opus 4.8"],
    ["Claude Code", "a1", false, null, "Default"],
    ["Codex", "a2", true, "Smart Routing", "GPT-5.5"],
  ] as const)(
    "%s Model dropdown with the flag %s offers %s alongside %s",
    (_label, agentId, flag, routingOption, siblingOption) => {
      renderLanding({ smart_routing_enabled: flag });
      openAgentModels(agentId);
      if (routingOption === null) {
        expect(screen.queryByRole("menuitemcheckbox", { name: "Smart Routing" })).toBeNull();
      } else {
        expect(screen.getByRole("menuitemcheckbox", { name: routingOption })).toBeTruthy();
      }
      expect(
        within(screen.getByTestId("new-chat-landing-agent-models")).getByRole("menuitemcheckbox", {
          name: siblingOption,
        }),
      ).toBeTruthy();
    },
  );

  it("keeps non-routable Cursor modes in the hand menu", () => {
    mockAgents([
      testAgent("a_cursor", "cursor-native-ui", {
        display_name: "Cursor",
        harness: "cursor-native",
      }),
    ]);
    renderLanding({ smart_routing_enabled: true });
    openPermissions();
    expect(screen.queryByTestId("new-chat-landing-agent-models")).toBeNull();
    expect(screen.getByRole("menuitemradio", { name: "Plan" })).toBeVisible();
    expect(screen.queryByRole("menuitem", { name: "Smart Routing" })).toBeNull();
  });

  // Per-family gateway gating: the apply layer rewrites the model through the
  // workspace Unity Gateway, so a family the host doesn't back there can't be
  // routed — and each dialog gates on its OWN family only.
  it.each([
    ["Claude Code", "a1", { "claude-native": false }, false],
    ["Claude Code", "a1", { "claude-native": true }, true],
    ["Claude Code", "a1", { "codex-native": false }, true],
    ["Codex", "a2", { "codex-native": false }, false],
    ["Codex", "a2", { "codex-native": true }, true],
    ["Codex", "a2", { "claude-native": false }, true],
  ] as const)(
    "%s Model dropdown with gateway_inference %j offers Smart Routing: %s",
    (_label, agentId, gateway, offered) => {
      mockHosts([{ ...host("online"), gateway_inference: gateway } as Host]);
      renderLanding({ smart_routing_enabled: true });
      openAgentModels(agentId);
      if (offered) {
        expect(screen.getByRole("menuitemcheckbox", { name: "Smart Routing" })).toBeTruthy();
      } else {
        // The row stays — it still names the harness's own models — but the
        // routing sentinel is gone.
        expect(screen.queryByRole("menuitemcheckbox", { name: "Smart Routing" })).toBeNull();
        expect(
          screen.getByRole("menuitemcheckbox", {
            name: agentId === "a2" ? "GPT-5.6" : "Opus 4.8",
          }),
        ).toBeTruthy();
      }
    },
  );

  // The gateway only gates the EXTERNAL router. With the built-in judge
  // configured it answers for the off-gateway family instead, so the option the
  // cases above hid comes back.
  it.each([
    ["Claude Code", "a1", { "claude-native": false }],
    ["Codex", "a2", { "codex-native": false }],
  ] as const)(
    "%s Model dropdown offers Smart Routing off the gateway when the built-in judge can answer",
    (_label, agentId, gateway) => {
      mockHosts([{ ...host("online"), gateway_inference: gateway } as Host]);
      renderLanding({
        smart_routing_enabled: true,
        smart_routing_sources: { external: true, oss: true },
      });
      openAgentModels(agentId);
      expect(screen.getByRole("menuitemcheckbox", { name: "Smart Routing" })).toBeTruthy();
    },
  );

  // No external router at all: the judge alone still routes both families,
  // gateway backing or not.
  it.each([
    ["a family the host keeps off the gateway", { "claude-native": false }],
    ["a host that reports nothing", undefined],
  ] as const)("offers Smart Routing from the built-in judge alone with %s", (_case, gateway) => {
    mockHosts([{ ...host("online"), gateway_inference: gateway } as Host]);
    renderLanding({
      smart_routing_enabled: true,
      smart_routing_sources: { external: false, oss: true },
    });
    openAgentModels("a1");
    expect(screen.getByRole("menuitemcheckbox", { name: "Smart Routing" })).toBeTruthy();
  });

  // Neither source can answer, so the option goes even on a gateway-backed
  // host — the row follows the sources, not the gateway map.
  it("offers no Smart Routing when the server reports neither source", () => {
    mockHosts([
      {
        ...host("online"),
        gateway_inference: { "claude-native": true, "codex-native": true },
      } as Host,
    ]);
    renderLanding({
      smart_routing_enabled: true,
      smart_routing_sources: { external: false, oss: false },
    });
    openAgentModels("a1");
    expect(screen.queryByRole("menuitemcheckbox", { name: "Smart Routing" })).toBeNull();
    expect(screen.getByRole("menuitemcheckbox", { name: "Opus 4.8" })).toBeTruthy();
  });

  it("offers Smart Routing on a host that reports no gateway_inference at all", () => {
    // Older host / server: unknown must not gate the option away.
    renderLanding({ smart_routing_enabled: true });
    openAgentModels("a1");
    expect(screen.getByRole("menuitemcheckbox", { name: "Smart Routing" })).toBeTruthy();
    closePrimaryPicker();
    openAgentModels("a2");
    expect(selectedPickerModel()).toBeTruthy();
  });

  // A managed sandbox has no pre-launch catalog, so Codex's Model section lists
  // no models there; unchecking Smart Routing must still turn it off, as the
  // Default row does for Claude Code.
  it("lets a Codex sandbox session switch back from Smart Routing to the default model", async () => {
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_sandbox_unrouted" }),
    } as unknown as Response);
    renderLanding({
      smart_routing_enabled: true,
      managed_sandboxes_enabled: true,
      sandbox_provider: "lakebox",
    });
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-host-chip").getAttribute("aria-label")).toContain(
        "Sandbox",
      ),
    );
    openAgentModels("a2");
    pickPrimaryOption("model", "Smart Routing");
    const smartRouting = () => screen.getByRole("menuitemcheckbox", { name: "Smart Routing" });
    expect(smartRouting()).toHaveAttribute("aria-checked", "true");
    expect(screen.getByTestId("new-chat-landing-agent-select").getAttribute("aria-label")).toBe(
      "Codex, Model Smart Routing, Effort —",
    );
    // The checkbox is the only way out: no model or Default row is offered.
    const models = screen.getByTestId("new-chat-landing-agent-models");
    expect(within(models).getByText("Models unavailable")).toBeVisible();
    expect(within(models).queryByRole("menuitemcheckbox", { name: "Default" })).toBeNull();

    fireEvent.click(smartRouting());

    expect(smartRouting()).toHaveAttribute("aria-checked", "false");
    expect(screen.getByTestId("new-chat-landing-agent-select").getAttribute("aria-label")).toBe(
      "Codex, Model Default",
    );
    closePrimaryPicker();

    const { body } = await submitAndReadBody();
    expect(body).toMatchObject({ agent_id: "a2", host_type: "managed" });
    expect(body.cost_control_mode_override).toBeUndefined();
    expect(body.smart_routing_message).toBeUndefined();
    expect(body.model_override).toBeUndefined();
    expect(body.reasoning_effort).toBeUndefined();
  });

  it("disables effort choices while Smart Routing owns effort and hands them back once it is unchecked", () => {
    renderLanding({ smart_routing_enabled: true });
    openAgentModels("a1");
    pickPrimaryOption("effort", "High");
    expect(selectedPickerEffort()).toHaveTextContent("High");
    pickPrimaryOption("model", "Smart Routing");
    const effortChoices = () =>
      within(screen.getByTestId("new-chat-landing-agent-efforts")).getAllByRole("menuitemcheckbox");
    for (const option of effortChoices()) {
      expect(option).toHaveAttribute("data-disabled");
      expect(option).toHaveAttribute("aria-checked", "false");
    }

    // Unchecking lands on the harness default with the effort row usable again.
    pickPrimaryOption("model", "Smart Routing");
    expect(screen.getByRole("menuitemcheckbox", { name: "Smart Routing" })).toHaveAttribute(
      "aria-checked",
      "false",
    );
    expect(selectedPickerModel().textContent).toContain("Default");
    expect(selectedPickerEffort()).toHaveTextContent("Default");
    for (const option of effortChoices()) {
      expect(option).not.toHaveAttribute("data-disabled");
    }
    expect(
      JSON.parse(localStorage.getItem(HARNESS_OPTIONS_KEY) ?? "{}")["claude-native"],
    ).toMatchObject({ routing: "off", model: "", effort: "" });
  });

  it("sends cost_control_mode_override 'on' and no model/effort override when routing is picked", async () => {
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_routed" }),
    } as unknown as Response);
    renderLanding({ smart_routing_enabled: true });
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );
    openAgentModels("a1");
    // Pin a model + effort first so the routing pick has something to clear.
    pickPrimaryOption("model", "Opus 4.8");
    pickPrimaryOption("effort", "High");
    pickPrimaryOption("model", "Smart Routing");
    closePrimaryPicker();

    const { body } = await submitAndReadBody();
    // Anchor on a required field so the absence checks can't pass vacuously.
    expect(body.agent_id).toBe("a1");
    expect(body.cost_control_mode_override).toBe("on");
    // The router picks the model (and its effort) per turn, so neither may be
    // pinned — a model_override would suppress per-turn routing server-side.
    expect(body.model_override).toBeUndefined();
    expect(body.reasoning_effort).toBeUndefined();
  });

  // The prompt rides along on a PINNED native create too, so the server routes
  // the model before the pane launches. Routing after the fact means holding
  // the first prompt inside the harness and replaying it, which the user sees
  // as their own message vanishing for seconds.
  it.each([
    ["Claude Code", "a1"],
    ["Codex", "a2"],
  ] as const)("sends the routing message on a pinned %s create", async (_label, agentId) => {
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_pinned_routed" }),
    } as unknown as Response);
    renderLanding({ smart_routing_enabled: true });
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );
    openAgentModels(agentId);
    pickPrimaryOption("model", "Smart Routing");
    closePrimaryPicker();

    const { body } = await submitAndReadBody("refactor the auth module");
    expect(body.agent_id).toBe(agentId);
    expect(body.cost_control_mode_override).toBe("on");
    // Routes only — the real message is still delivered after navigation.
    expect(body.smart_routing_message).toBe("refactor the auth module");
    // The harness is the user's own pick — the bound wrapper agent names it —
    // so only the model is routed, and nothing pins one.
    expect(body.harness_override).not.toBe("auto");
    expect(body.model_override).toBeUndefined();
    expect(body.reasoning_effort).toBeUndefined();
  });

  it("sends no routing message on a pinned harness with routing off", async () => {
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_pinned_plain" }),
    } as unknown as Response);
    renderLanding({ smart_routing_enabled: true });
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );
    const { body } = await submitAndReadBody("refactor the auth module");
    expect(body.agent_id).toBe("a1");
    expect(body.cost_control_mode_override).toBeUndefined();
    expect(body.smart_routing_message).toBeUndefined();
  });

  // Sticky Smart Routing: the pick is remembered per harness in the same
  // localStorage store as the mode/model/effort knobs, so a returning user's
  // next session on that harness starts routed.

  it("preselects Smart Routing on a later session for the same harness", () => {
    renderLanding({ smart_routing_enabled: true });
    openAgentModels("a1");
    pickPrimaryOption("model", "Smart Routing");
    closePrimaryPicker();
    expect(
      JSON.parse(localStorage.getItem(HARNESS_OPTIONS_KEY) ?? "{}")["claude-native"],
    ).toMatchObject({ routing: "on" });

    remountLanding({ smart_routing_enabled: true });
    openAgentModels("a1");
    expect(selectedPickerModel().textContent).toContain("Smart Routing");
  });

  it("remembers Codex's routing pick without touching Claude Code's", () => {
    renderLanding({ smart_routing_enabled: true });
    openAgentModels("a2");
    pickPrimaryOption("model", "Smart Routing");
    closePrimaryPicker();

    remountLanding({ smart_routing_enabled: true });
    openAgentModels("a2");
    expect(selectedPickerModel().textContent).toContain("Smart Routing");
    closePrimaryPicker();
    // Claude Code never had routing picked, so it stays on Default.
    openAgentModels("a1");
    const model = selectedPickerModel();
    expect(model.textContent).toContain("Default");
    expect(model.textContent).not.toContain("Smart Routing");
  });

  it("drops back to Default once the user picks a model again", () => {
    renderLanding({ smart_routing_enabled: true });
    openAgentModels("a1");
    pickPrimaryOption("model", "Smart Routing");
    closePrimaryPicker();
    openAgentModels("a1");
    // Model and effort sections both have a Default choice.
    fireEvent.click(
      within(screen.getByTestId("new-chat-landing-agent-models")).getByRole("menuitemcheckbox", {
        name: "Default",
      }),
    );
    closePrimaryPicker();

    remountLanding({ smart_routing_enabled: true });
    openAgentModels("a1");
    const model = selectedPickerModel();
    expect(model.textContent).toContain("Default");
    expect(model.textContent).not.toContain("Smart Routing");
  });

  it("falls back to Default when a remembered routing pick meets a server without routing", () => {
    localStorage.setItem(
      HARNESS_OPTIONS_KEY,
      JSON.stringify({ "claude-native": { routing: "on" } }),
    );
    renderLanding({ smart_routing_enabled: false });
    openAgentModels("a1");
    const model = selectedPickerModel();
    expect(model.textContent).toContain("Default");
    expect(model.textContent).not.toContain("Smart Routing");
  });

  it("omits cost_control_mode_override when a remembered pick can't be honored", async () => {
    localStorage.setItem(
      HARNESS_OPTIONS_KEY,
      JSON.stringify({ "claude-native": { routing: "on" } }),
    );
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_plain" }),
    } as unknown as Response);
    renderLanding({ smart_routing_enabled: false });
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );
    const { body } = await submitAndReadBody();
    expect(body.agent_id).toBe("a1");
    expect(body.cost_control_mode_override).toBeUndefined();
  });

  it("launches a remembered routing pick as cost_control_mode_override 'on'", async () => {
    localStorage.setItem(
      HARNESS_OPTIONS_KEY,
      JSON.stringify({ "claude-native": { routing: "on" } }),
    );
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_routed_again" }),
    } as unknown as Response);
    renderLanding({ smart_routing_enabled: true });
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );
    const { body } = await submitAndReadBody();
    expect(body.cost_control_mode_override).toBe("on");
    expect(body.model_override).toBeUndefined();
  });

  it("clears a stale remembered model when Codex picks Smart Routing", async () => {
    // Codex's modal has no model picker of its own, so a model remembered under
    // codex-native has no other path out of the store. Left behind it rides
    // along with routing, and a session that carries both reads as
    // already-model-pinned server-side — routing then never runs.
    localStorage.setItem(
      HARNESS_OPTIONS_KEY,
      JSON.stringify({ "codex-native": { model: "databricks-gpt-5-5", effort: "high" } }),
    );
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_codex_routed" }),
    } as unknown as Response);
    renderLanding({ smart_routing_enabled: true });
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );
    openAgentModels("a2");
    pickPrimaryOption("model", "Smart Routing");
    closePrimaryPicker();
    expect(
      JSON.parse(localStorage.getItem(HARNESS_OPTIONS_KEY) ?? "{}")["codex-native"],
    ).toMatchObject({ routing: "on", model: "", effort: "" });

    const { body } = await submitAndReadBody();
    expect(body.agent_id).toBe("a2");
    expect(body.cost_control_mode_override).toBe("on");
    expect(body.model_override).toBeUndefined();
    expect(body.reasoning_effort).toBeUndefined();
  });

  it("launches a routed session while the host is still checking its models", async () => {
    localStorage.setItem(
      HARNESS_OPTIONS_KEY,
      JSON.stringify({ "claude-native": { routing: "on" } }),
    );
    useHostModelOptionsMock.mockReturnValue({
      ...SUCCESS_QUERY_STATE,
      status: "error",
      isError: true,
      isSuccess: false,
      data: undefined,
      error: new HostModelCatalogUnavailable("Loading models…", "pending", "probe_pending", 5_000),
    } as unknown as ReturnType<typeof useHostModelOptions>);
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_routed_while_checking" }),
    } as unknown as Response);
    renderLanding({ smart_routing_enabled: true });
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );

    const { body } = await submitAndReadBody();
    expect(body.agent_id).toBe("a1");
    expect(body.cost_control_mode_override).toBe("on");
  });

  it("keeps a rehydrated routing pick when the model catalog resolves later", async () => {
    // The remembered model is validated against the host's catalog, which lands
    // after mount — so the seed runs again once it does. A remembered "route
    // every turn" must win both times, or the late seed re-pins the model and
    // silently downgrades the session the user thought was routed.
    localStorage.setItem(
      HARNESS_OPTIONS_KEY,
      JSON.stringify({ "claude-native": { routing: "on", model: "opus" } }),
    );
    useHostModelOptionsMock.mockReturnValue({
      data: undefined,
      isLoading: true,
      isError: false,
    } as unknown as ReturnType<typeof useHostModelOptions>);
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_late_catalog" }),
    } as unknown as Response);
    renderLanding({ smart_routing_enabled: true });
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );
    useHostModelOptionsMock.mockReturnValue({
      data: [{ id: "opus", model: "system.ai.claude-opus-4-8[1m]", displayName: "Opus 4.8" }],
      isLoading: false,
      isError: false,
    } as unknown as ReturnType<typeof useHostModelOptions>);
    // Any state change re-renders with the resolved catalog, re-running the seed.
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "ship it" },
    });
    openAgentModels("a1");
    expect(selectedPickerModel().textContent).toContain("Smart Routing");
    closePrimaryPicker();

    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    const { body } = await readCreateBody();
    expect(body.agent_id).toBe("a1");
    expect(body.cost_control_mode_override).toBe("on");
    expect(body.model_override).toBeUndefined();
    expect(body.reasoning_effort).toBeUndefined();
  });
});

describe("NewChatLandingScreen workspace-trust notice", () => {
  beforeEach(() => {
    setupLandingMocks();
    workspaceTrustCapability.harnesses = new Set([
      "claude-native",
      "codex-native",
      "cursor-native",
      "kimi-native",
    ]);
  });
  afterEach(() => {
    cleanup();
    localStorage.clear();
  });

  it("keeps the full disclosure collapsed behind the workspace selector's info icon", () => {
    renderLanding();

    expect(screen.queryByTestId("new-chat-landing-workspace-trust")).toBeNull();
    const trigger = screen.getByTestId("new-chat-landing-workspace-trust-trigger");
    expect(trigger).toHaveAttribute("aria-expanded", "false");
    expect(trigger).toHaveAccessibleName(/Claude Code trusts this folder automatically/);
    // Muted informational styling, not a warning.
    expect(trigger).toHaveClass("text-muted-foreground");
    expect(trigger.querySelector("svg")).toHaveClass("lucide-info");
  });

  it("discloses that the launch pre-answers the selected harness's folder trust", async () => {
    const user = userEvent.setup();
    renderLanding();

    await user.click(screen.getByTestId("new-chat-landing-workspace-trust-trigger"));
    const notice = await screen.findByTestId("new-chat-landing-workspace-trust");
    expect(notice).toHaveTextContent(
      "Omnigent automatically trusts this folder for Claude Code and skips its trust prompt",
    );
    expect(notice).toHaveTextContent(
      "the repository's Claude Code config and hooks (including future changes to them) run without asking you first",
    );

    await user.click(screen.getByTestId("new-chat-landing-workspace-trust-trigger"));
    expect(screen.queryByTestId("new-chat-landing-workspace-trust")).toBeNull();
  });

  it("follows the selected harness", async () => {
    const user = userEvent.setup();
    renderLanding();
    selectAgent("a2");

    expect(screen.getByTestId("new-chat-landing-workspace-trust-trigger")).toHaveAccessibleName(
      /Codex trusts this folder automatically/,
    );
    await user.click(screen.getByTestId("new-chat-landing-workspace-trust-trigger"));

    const notice = await screen.findByTestId("new-chat-landing-workspace-trust");
    expect(notice).toHaveTextContent("trusts this folder for Codex");
    expect(notice).toHaveTextContent("the repository's Codex config and hooks");
  });

  it("discloses the pre-answered trust for Kimi", () => {
    mockAgents([
      testAgent("k1", "kimi-native-ui", { display_name: "Kimi", harness: "kimi-native" }),
    ]);
    renderLanding();

    expect(screen.getByTestId("new-chat-landing-workspace-trust-trigger")).toHaveAccessibleName(
      /Kimi trusts this folder automatically/,
    );
  });

  it.each([
    ["pi-native-ui", "Pi", "pi-native"],
    ["goose-native-ui", "Goose", "goose-native"],
    ["opencode-native-ui", "OpenCode", "opencode-native"],
  ])("shows no notice for %s, which asks its own trust", (name, displayName, harness) => {
    mockAgents([testAgent("x1", name, { display_name: displayName, harness })]);
    renderLanding();

    expect(screen.queryByTestId("new-chat-landing-workspace-trust-trigger")).toBeNull();
  });

  it("hides the notice for the folder after dismissal and keeps it hidden on remount", async () => {
    const user = userEvent.setup();
    const first = renderLanding();

    await user.click(screen.getByTestId("new-chat-landing-workspace-trust-trigger"));
    await user.click(screen.getByTestId("new-chat-landing-workspace-trust-dismiss"));
    expect(screen.queryByTestId("new-chat-landing-workspace-trust-trigger")).toBeNull();
    expect(
      localStorage.getItem("omnigent:workspace-trust:dismissed:host:host_1|/Users/corey/repo"),
    ).toBe("true");

    first.unmount();
    renderLanding();
    expect(screen.queryByTestId("new-chat-landing-workspace-trust-trigger")).toBeNull();
  });

  it("still shows the notice for a different folder", async () => {
    const user = userEvent.setup();
    const first = renderLanding();

    await user.click(screen.getByTestId("new-chat-landing-workspace-trust-trigger"));
    await user.click(screen.getByTestId("new-chat-landing-workspace-trust-dismiss"));
    first.unmount();

    localStorage.setItem(RECENT_KEY, JSON.stringify({ host_1: ["/Users/other/repo"] }));
    // Drop the parked draft so the remount seeds the other folder from recents.
    resetLandingDraft();
    clearSessionDrafts();
    renderLanding();
    expect(screen.getByTestId("new-chat-landing-workspace-trust-trigger")).toHaveAccessibleName(
      /Claude Code trusts this folder automatically/,
    );
  });
  it("shows no notice when the server does not declare the capability", () => {
    workspaceTrustCapability.harnesses = new Set();
    renderLanding();

    expect(screen.queryByTestId("new-chat-landing-workspace-trust-trigger")).toBeNull();
  });
});

describe("NewChatLandingScreen Auto harness", () => {
  beforeEach(() => {
    setupLandingMocks();
    mockAgents([testAgent("ag_polly", "polly", { display_name: "Polly", harness: "pi" })]);
  });
  afterEach(() => {
    cleanup();
    localStorage.clear();
  });

  /** Select the Auto harness from the bundle agent's Agent Harness row. */
  function selectAutoHarness(): void {
    openAgentConfig("ag_polly");
    pickSelectOption("new-chat-landing-config-harness", "Smart Routing");
    saveConfig();
  }

  it("describes what Auto does next to its harness row", () => {
    renderLanding({ smart_routing_enabled: true });
    openAgentConfig("ag_polly");
    openSelect("new-chat-landing-config-harness");
    const auto = screen.getByTestId("new-chat-landing-harness-auto");
    expect(auto.textContent).toContain("Smart Routing");
    expect(auto.textContent).toContain("Harness and model picked per task by smart routing");
  });

  it("keeps naming the agent on the composer chip — the routed brain is its knob", () => {
    renderLanding({ smart_routing_enabled: true });
    selectAutoHarness();
    const chip = screen.getByTestId("new-chat-landing-agent-select");
    // The session still runs as Polly; routing her brain must not rewrite the
    // whole selection as if top-level Smart Routing had been picked.
    expect(chip.textContent).toContain("Polly");
    expect(chip.textContent).toContain("Smart Routing");
    // No router blurb either — that hover text belongs to the top-level pick.
    expect(chip).not.toHaveAttribute("title");
  });

  it("shows the Agent SDK section alone for an Auto-configured bundle agent", () => {
    renderLanding({ smart_routing_enabled: true });
    selectAutoHarness();
    openAgentConfig("ag_polly");
    expect(screen.getByTestId("new-chat-landing-config-harness")).toHaveTextContent("Agent SDK");
    // Select it and that's it: a claude-sdk create carries no permission field,
    // so a locked Permissions row would be decoration.
    expect(screen.queryByTestId("new-chat-landing-config-permission")).toBeNull();
    // The row that selected Auto stays, reading the pick back — it is how the
    // user switches away without cancelling.
    expect(screen.getByTestId("new-chat-landing-config-harness").textContent).toContain(
      "Smart Routing",
    );
    // Every harness-specific knob is undecidable before the router picks.
    expect(screen.queryByTestId("new-chat-landing-config-model")).toBeNull();
    expect(screen.queryByTestId("new-chat-landing-config-effort")).toBeNull();
    expect(screen.queryByTestId("new-chat-landing-config-approval")).toBeNull();
  });

  it("keeps the routed brain when the agent's own config is reopened", () => {
    renderLanding({ smart_routing_enabled: true });
    selectAutoHarness();
    expect(screen.getByTestId("new-chat-landing-agent-select").textContent).toContain("Polly");
    // Reopening Polly's selected-row config must not reset her saved brain.
    expect(screen.getByTestId("new-chat-landing-agent-select").textContent).toContain("Polly");
    openAgentConfig("ag_polly");
    expect(screen.getByTestId("new-chat-landing-config-harness").textContent).toContain(
      "Smart Routing",
    );
  });

  it("sends harness_override 'auto' with cost_control_mode_override 'on'", async () => {
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_auto" }),
    } as unknown as Response);
    renderLanding({ smart_routing_enabled: true });
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );
    selectAutoHarness();
    const { body } = await submitAndReadBody();
    expect(body.harness_override).toBe("auto");
    expect(body.cost_control_mode_override).toBe("on");
  });

  it("sends no permission override for Auto, even after a stale mode was stored", async () => {
    // Permissions are inherited from the machine's own Claude Code / Codex
    // config, which is expressed by sending nothing: the permission mode rides
    // `terminal_launch_args` as ["--permission-mode", mode], and the default
    // omits the field entirely (same as launching claude-code on Default).
    localStorage.setItem(HARNESS_OPTIONS_KEY, JSON.stringify({ auto: { mode: "plan" } }));
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_auto" }),
    } as unknown as Response);
    renderLanding({ smart_routing_enabled: true });
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );
    selectAutoHarness();
    const { raw, body } = await submitAndReadBody();
    // Anchor on a required field so the absence checks can't pass vacuously.
    expect(body.harness_override).toBe("auto");
    expect(body.terminal_launch_args).toBeUndefined();
    // No permission field of any spelling rides along.
    expect(raw).not.toContain("permission");
    expect(raw).not.toContain("plan");
  });
});

// ---------------------------------------------------------------------------
// Smart Routing as a top-level HARNESS row (no bundle agent). The router picks
// native Claude Code or Codex per task, so the row needs both CLIs ready. It
// binds the Claude wrapper as the create call's placeholder agent; the server
// rebinds to whichever wrapper the router picked.
// ---------------------------------------------------------------------------

describe("NewChatLandingScreen Smart Routing harness row", () => {
  beforeEach(setupLandingMocks);
  afterEach(() => {
    cleanup();
    localStorage.clear();
  });

  const SMART_ROUTING_ROW = "new-chat-landing-harness-smart-routing";

  function expectSmartRoutingHidden(): void {
    expect(screen.queryByTestId(SMART_ROUTING_ROW)).toBeNull();
    const heading = screen.getByText("Harnesses");
    expect(
      heading.closest('[role="menu"]')?.querySelector("[data-harness-menu-section-label]"),
    ).toBe(heading);
    expect(screen.getByTestId("new-chat-landing-agent-a1")).toBeVisible();
  }

  function openPicker(): void {
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
  }

  /** Pick the Smart Routing row out of the picker's Harnesses group. */
  function selectSmartRoutingHarness(): void {
    openPicker();
    fireEvent.click(screen.getByTestId(SMART_ROUTING_ROW));
  }

  it("offers the row in its own unlabeled group above the harnesses", () => {
    renderLanding({ smart_routing_enabled: true });
    openPicker();
    const row = screen.getByTestId(SMART_ROUTING_ROW);
    expect(row.textContent).toBe("Smart RoutingHarness + model");
    // The row leads the menu, above the "Harnesses" heading and its rows.
    const heading = screen.getByText("Harnesses");
    expect(row.compareDocumentPosition(heading) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(row).not.toHaveAttribute("data-disabled");
    expect(row.nextElementSibling).toHaveAttribute("role", "separator");
    expect(row.nextElementSibling?.nextElementSibling).toBe(heading);
  });

  it.each([false, true])(
    "hides routing and its separator when the server flag is off (mobile=%s)",
    (mobile) => {
      const restoreViewport = mobile ? forceMobileViewport() : () => {};
      try {
        renderLanding({ smart_routing_enabled: false });
        openPicker();
        expectSmartRoutingHidden();
        // The separator between Harnesses and Agents must remain.
        expect(screen.getByText("Agents").previousElementSibling).toHaveAttribute(
          "role",
          "separator",
        );
      } finally {
        restoreViewport();
      }
    },
  );

  it.each([
    ["codex not installed", { "claude-native": true, "codex-native": false }],
    ["claude not installed", { "claude-native": false, "codex-native": true }],
    ["codex needs auth", { "claude-native": true, "codex-native": "needs-auth" }],
  ])("hides the row and its separator when %s", (_case, configured) => {
    mockHosts([{ ...host("online"), configured_harnesses: configured } as Host]);
    renderLanding({ smart_routing_enabled: true });
    openPicker();
    expectSmartRoutingHidden();
  });

  it("shows the row when the host reports both native CLIs ready", () => {
    mockHosts([
      {
        ...host("online"),
        configured_harnesses: { "claude-native": true, "codex-native": true },
      } as Host,
    ]);
    renderLanding({ smart_routing_enabled: true });
    openPicker();
    expect(screen.getByTestId(SMART_ROUTING_ROW)).toBeTruthy();
  });

  // The five-arm menu needs both families on the workspace Unity Gateway, so
  // either one the host doesn't back takes the whole row away.
  it.each([
    ["codex isn't gateway-backed", { "claude-native": true, "codex-native": false }],
    ["claude isn't gateway-backed", { "claude-native": false, "codex-native": true }],
    ["neither is gateway-backed", { "claude-native": false, "codex-native": false }],
  ])("hides the row and its separator when %s", (_case, gateway) => {
    mockHosts([{ ...host("online"), gateway_inference: gateway } as Host]);
    renderLanding({ smart_routing_enabled: true });
    openPicker();
    expectSmartRoutingHidden();
  });

  it.each([
    ["both families gateway-backed", { "claude-native": true, "codex-native": true }],
    ["the host reports nothing", undefined],
    ["the host reports another family only", { "claude-sdk": false }],
  ])("shows the row when %s", (_case, gateway) => {
    mockHosts([{ ...host("online"), gateway_inference: gateway } as Host]);
    renderLanding({ smart_routing_enabled: true });
    openPicker();
    expect(screen.getByTestId(SMART_ROUTING_ROW)).toBeTruthy();
  });

  // The row launches a native pane whose harness the EXTERNAL router picks, so
  // the built-in judge cannot stand in for an off-gateway arm the way it does
  // for a per-harness model pick.
  it.each([
    ["codex isn't gateway-backed", { "claude-native": true, "codex-native": false }],
    ["claude isn't gateway-backed", { "claude-native": false, "codex-native": true }],
    ["neither is gateway-backed", { "claude-native": false, "codex-native": false }],
  ] as const)(
    "hides the row and its separator when the judge is configured and %s",
    (_case, gateway) => {
      mockHosts([{ ...host("online"), gateway_inference: gateway } as Host]);
      renderLanding({
        smart_routing_enabled: true,
        smart_routing_sources: { external: true, oss: true },
      });
      openPicker();
      expectSmartRoutingHidden();
    },
  );

  // The judge-only deployment: no external router, so the pane's harness pick
  // has nobody to make it. Gateway backing is beside the point.
  it.each([
    ["both families gateway-backed", { "claude-native": true, "codex-native": true }],
    ["the host reports nothing", undefined],
  ] as const)(
    "hides the row and its separator on a judge-only server with %s",
    (_case, gateway) => {
      mockHosts([{ ...host("online"), gateway_inference: gateway } as Host]);
      renderLanding({
        smart_routing_enabled: true,
        smart_routing_sources: { external: false, oss: true },
      });
      openPicker();
      expectSmartRoutingHidden();
    },
  );

  // Both sources, both arms on the gateway: the one shape that keeps the row —
  // and the shape a legacy server (no `smart_routing_sources`, just
  // `smart_routing_enabled: true`) resolves to, so it loses nothing.
  it("shows the row when the external router is configured alongside the judge", () => {
    mockHosts([
      {
        ...host("online"),
        gateway_inference: { "claude-native": true, "codex-native": true },
      } as Host,
    ]);
    renderLanding({
      smart_routing_enabled: true,
      smart_routing_sources: { external: true, oss: true },
    });
    openPicker();
    expect(screen.getByTestId(SMART_ROUTING_ROW)).toBeTruthy();
  });

  // Neither source: the row goes, same as judge-only.
  it("hides the row and its separator when the server reports neither source", () => {
    mockHosts([
      {
        ...host("online"),
        gateway_inference: { "claude-native": true, "codex-native": true },
      } as Host,
    ]);
    renderLanding({
      smart_routing_enabled: true,
      smart_routing_sources: { external: false, oss: false },
    });
    openPicker();
    expectSmartRoutingHidden();
  });

  it("announces the gateway as the cause when a host switch takes the row away", async () => {
    mockHosts([
      { ...host("online", 1), gateway_inference: { "claude-native": true, "codex-native": true } },
      { ...host("online", 2), gateway_inference: { "claude-native": true, "codex-native": false } },
    ] as Host[]);
    renderLanding({ smart_routing_enabled: true });
    selectSmartRoutingHarness();
    expect(screen.queryByTestId("new-chat-landing-smart-routing-dropped")).toBeNull();

    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    const target = screen
      .getAllByText("machine-2")
      .find((el) => el.closest('[role="menuitem"]') !== null);
    fireEvent.click(target!);
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-host-chip").getAttribute("aria-label")).toContain(
        "machine-2",
      ),
    );

    const notice = await screen.findByTestId("new-chat-landing-smart-routing-dropped");
    expect(notice.textContent).toContain(
      "needs Codex running on the workspace Unity Gateway on machine-2",
    );
  });

  it("hides the row and its separator when only one native wrapper agent is registered", () => {
    mockAgents([
      testAgent("a1", "claude-native-ui", {
        display_name: "Claude Code",
        harness: "claude-native",
      }),
    ]);
    renderLanding({ smart_routing_enabled: true });
    openPicker();
    expectSmartRoutingHidden();
  });

  it("reads 'Smart Routing' on the composer chip and highlights only its own row", async () => {
    renderLanding({ smart_routing_enabled: true });
    selectSmartRoutingHarness();
    const chip = screen.getByTestId("new-chat-landing-agent-select");
    expect(chip.textContent).toContain("Smart Routing");
    // The placeholder wrapper must not be named — the router owns the pick.
    expect(chip.textContent).not.toContain("Claude Code");
    // The routing description rides the styled tooltip, not the native hover.
    expect(chip).not.toHaveAttribute("title");
    fireEvent.pointerEnter(chip);
    fireEvent.focus(chip);
    const chipTooltip = await screen.findByTestId("new-chat-landing-agent-tooltip");
    expect(chipTooltip).toHaveTextContent("Harness and model picked per task by smart routing");
    fireEvent.blur(chip);
    // Two rows lit at once would misreport what runs.
    openPicker();
    expect(screen.getByTestId(SMART_ROUTING_ROW)).toHaveAttribute("data-active", "true");
    expect(screen.getByTestId("new-chat-landing-agent-a1")).not.toHaveAttribute("data-active");
  });

  it("shows only a locked Permissions control for Smart Routing", () => {
    renderLanding({ smart_routing_enabled: true });
    selectSmartRoutingHarness();
    const permission = screen.getByTestId("new-chat-landing-permission-chip");
    expect(permission).toHaveAccessibleName("Permission mode: Default");
    // Every harness-specific knob is undecidable before the router picks.
    expect(screen.queryByTestId("new-chat-landing-config-model")).toBeNull();
    expect(screen.queryByTestId("new-chat-landing-config-effort")).toBeNull();
    expect(screen.queryByTestId("new-chat-landing-config-approval")).toBeNull();
    expect(screen.queryByTestId("new-chat-landing-config-harness")).toBeNull();
  });

  it("locks Permissions to Default — no other mode is selectable", () => {
    renderLanding({ smart_routing_enabled: true });
    selectSmartRoutingHarness();
    const permission = screen.getByTestId("new-chat-landing-permission-chip");
    fireEvent.pointerDown(permission, { button: 0 });
    expect(screen.getByTestId("new-chat-landing-permission-menu")).toBeTruthy();
    expect(screen.queryByTestId("new-chat-landing-permission-option-plan")).toBeNull();
    expect(screen.queryByTestId("new-chat-landing-permission-option-bypassPermissions")).toBeNull();
  });

  it("ignores a non-default mode remembered for the wrapper it binds", () => {
    // The placeholder rides claude-native, whose remembered "plan" is live in
    // state when the row is picked. It must not surface on the locked row, and
    // must not survive the pick — the create sends no override either way.
    localStorage.setItem(
      HARNESS_OPTIONS_KEY,
      JSON.stringify({ "claude-native": { mode: "plan" } }),
    );
    renderLanding({ smart_routing_enabled: true });
    expect(screen.getByTestId("new-chat-landing-permission-chip")).toHaveAccessibleName(
      "Permission mode: Plan",
    );

    selectSmartRoutingHarness();
    expect(screen.getByTestId("new-chat-landing-permission-chip")).toHaveAccessibleName(
      "Permission mode: Default",
    );
    selectAgent("a1");
    expect(screen.getByTestId("new-chat-landing-permission-chip")).toHaveAccessibleName(
      "Permission mode: Manual",
    );
  });

  it("leaves Smart Routing by re-picking a harness row", () => {
    renderLanding({ smart_routing_enabled: true });
    selectSmartRoutingHarness();
    expect(screen.getByTestId("new-chat-landing-agent-select").textContent).toContain(
      "Smart Routing",
    );
    selectAgent("a2");
    expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(
      "Codex, Model GPT-5.5",
    );
  });

  it("sends harness_override 'auto' with the routing message and routing on", async () => {
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_smart" }),
    } as unknown as Response);
    renderLanding({ smart_routing_enabled: true });
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );
    selectSmartRoutingHarness();
    const { raw, body } = await submitAndReadBody("refactor the auth module");
    expect(body.harness_override).toBe("auto");
    expect(body.cost_control_mode_override).toBe("on");
    // The server routes from this text at create time; the real message is
    // still delivered after navigation.
    expect(body.smart_routing_message).toBe("refactor the auth module");
    // The placeholder the server rebinds off.
    expect(body.agent_id).toBe("a1");
    // Nothing that describes the placeholder's own CLI may ride along.
    expect(body.labels).toEqual({
      "omnigent.client_create_token": expect.stringMatching(/^[0-9a-f]{32}$/),
    });
    expect(body.terminal_launch_args).toBeUndefined();
    expect(body.model_override).toBeUndefined();
    expect(body.reasoning_effort).toBeUndefined();
    expect(raw).not.toContain("permission");
  });

  it("sends no routing message once the pick moves off Smart Routing", async () => {
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_codex" }),
    } as unknown as Response);
    renderLanding({ smart_routing_enabled: true });
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );
    selectSmartRoutingHarness();
    selectAgent("a2");
    const { body } = await submitAndReadBody();
    expect(body.agent_id).toBe("a2");
    expect(body.harness_override).toBeUndefined();
    expect(body.smart_routing_message).toBeUndefined();
  });

  // Sticky Smart Routing: the row is a harness pick like any other, so it lands
  // in the same per-agent last-harness store and a return visit starts on it.
  // When the row can't be offered on the next visit, the pick degrades to the
  // default selection rather than stranding a chip with no row behind it.

  /** Seed the store as a previous session that ended on Smart Routing. */
  function seedStoredSmartRouting(): void {
    localStorage.setItem(LAST_AGENT_KEY, "a1");
    localStorage.setItem(LAST_HARNESS_KEY, JSON.stringify({ a1: "auto-native" }));
  }

  it("stores the pick under the placeholder wrapper it binds", () => {
    renderLanding({ smart_routing_enabled: true });
    selectSmartRoutingHarness();
    expect(JSON.parse(localStorage.getItem(LAST_HARNESS_KEY) ?? "{}")).toEqual({
      a1: "auto-native",
    });
    expect(localStorage.getItem(LAST_AGENT_KEY)).toBe("a1");
  });

  it("preselects Smart Routing on a later visit", () => {
    renderLanding({ smart_routing_enabled: true });
    selectSmartRoutingHarness();

    remountLanding({ smart_routing_enabled: true });
    expect(screen.getByTestId("new-chat-landing-agent-select").textContent).toContain(
      "Smart Routing",
    );
    openPicker();
    expect(screen.getByTestId(SMART_ROUTING_ROW)).toHaveAttribute("data-active", "true");
    expect(screen.getByTestId("new-chat-landing-agent-a1")).not.toHaveAttribute("data-active");
  });

  it.each([
    ["codex is missing on this host", { "claude-native": true, "codex-native": false }, true],
    ["claude is missing on this host", { "claude-native": false, "codex-native": true }, true],
    ["routing is disabled server-side", null, false],
  ] as const)(
    "falls back to the default harness when %s",
    (_case, configured, smartRoutingEnabled) => {
      seedStoredSmartRouting();
      if (configured) {
        mockHosts([{ ...host("online"), configured_harnesses: configured } as Host]);
      }
      renderLanding({ smart_routing_enabled: smartRoutingEnabled });
      // Exactly what an empty store would have given: the default harness pick.
      const chip = screen.getByTestId("new-chat-landing-agent-select");
      expect(chip.textContent).not.toContain("Smart Routing");
      expect(chip).toHaveAccessibleName(
        configured?.["claude-native"] === false
          ? "Codex, Model GPT-5.5"
          : "Claude Code, Model Default",
      );
      expect(screen.queryByTestId("new-chat-landing-smart-routing-dropped")).toBeNull();
      openPicker();
      if (configured?.["claude-native"] === false) {
        // Claude missing on the host demotes its row to "Other...".
        expect(screen.queryByTestId(SMART_ROUTING_ROW)).toBeNull();
        expect(screen.queryByTestId("new-chat-landing-agent-a1")).toBeNull();
        fireEvent.click(screen.getByTestId("new-chat-landing-harness-more"));
        expect(screen.getByTestId("new-chat-landing-agent-a1")).toBeTruthy();
      } else {
        expectSmartRoutingHidden();
      }
      // The arm may come back, so the pick stays remembered.
      expect(JSON.parse(localStorage.getItem(LAST_HARNESS_KEY) ?? "{}")).toEqual({
        a1: "auto-native",
      });
    },
  );

  it("announces the downgrade when a host switch takes Smart Routing away", async () => {
    // Dropping the pick silently reads as the UI forgetting it; the readiness
    // slot has to say Smart Routing went away and what runs instead.
    mockHosts([
      {
        ...host("online", 1),
        configured_harnesses: { "claude-native": true, "codex-native": true },
      },
      {
        ...host("online", 2),
        configured_harnesses: { "claude-native": true, "codex-native": false },
      },
    ] as Host[]);
    renderLanding({ smart_routing_enabled: true });
    selectSmartRoutingHarness();
    expect(screen.queryByTestId("new-chat-landing-smart-routing-dropped")).toBeNull();

    // Switch to the host that has only one arm.
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    const target = screen
      .getAllByText("machine-2")
      .find((el) => el.closest('[role="menuitem"]') !== null);
    fireEvent.click(target!);
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-host-chip").getAttribute("aria-label")).toContain(
        "machine-2",
      ),
    );
    const notice = await screen.findByTestId("new-chat-landing-smart-routing-dropped");
    expect(notice.textContent).toContain("Smart Routing");
    expect(notice.textContent).toContain("Claude Code");
    // Names the arm that's actually missing on the new host, not a generic
    // "both arms" line that would send the user looking at the wrong CLI.
    expect(notice.textContent).toContain("needs Codex ready on machine-2");
    expect(notice.textContent).not.toContain("Claude Code and Codex");

    // The selected fallback row now opens its integrated config submenu; the
    // downgrade notice remains until the user actually chooses another agent.
  });

  it("yields the notice slot to the harness-readiness notice", async () => {
    // The fallback agent itself isn't ready on the new host, so the readiness
    // notice fires too. Two amber lines in one slot is noise — "set up this
    // harness" is the actionable one, so only it shows.
    mockHosts([
      {
        ...host("online", 1),
        configured_harnesses: { "claude-native": true, "codex-native": true },
      },
      {
        ...host("online", 2),
        configured_harnesses: { "claude-native": false, "codex-native": true },
      },
    ] as Host[]);
    renderLanding({ smart_routing_enabled: true });
    selectSmartRoutingHarness();

    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
    const target = screen
      .getAllByText("machine-2")
      .find((el) => el.closest('[role="menuitem"]') !== null);
    fireEvent.click(target!);
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-host-chip").getAttribute("aria-label")).toContain(
        "machine-2",
      ),
    );

    expect(await screen.findByTestId("new-chat-landing-harness-warning")).toBeTruthy();
    expect(screen.queryByTestId("new-chat-landing-smart-routing-dropped")).toBeNull();
  });

  it("routes on the prompt the agent will receive, not the raw textarea value", async () => {
    // The router must classify the delivered prompt: sanitization (and the
    // mention preamble) happen before the create, not after it.
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_smart_sanitized" }),
    } as unknown as Response);
    renderLanding({ smart_routing_enabled: true });
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );
    selectSmartRoutingHarness();
    const { body } = await submitAndReadBody("  refactor the auth\u0007 module  ");
    expect(body.smart_routing_message).toBe("  refactor the auth module");
  });

  it("sends no routing on a create after the restored pick degraded", async () => {
    seedStoredSmartRouting();
    mockHosts([
      {
        ...host("online"),
        configured_harnesses: { "claude-native": true, "codex-native": false },
      } as Host,
    ]);
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_degraded" }),
    } as unknown as Response);
    renderLanding({ smart_routing_enabled: true });
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );
    const { body } = await submitAndReadBody();
    expect(body.agent_id).toBe("a1");
    expect(body.harness_override).toBeUndefined();
    expect(body.smart_routing_message).toBeUndefined();
    expect(body.cost_control_mode_override).toBeUndefined();
  });

  it("forgets the pick once an explicit harness row replaces it", () => {
    renderLanding({ smart_routing_enabled: true });
    selectSmartRoutingHarness();
    // The wrapper the sentinel is stored under: clicking its row is a pick of
    // the wrapper, so the sentinel must not come back on the next visit.
    selectAgent("a2");
    selectAgent("a1");
    expect(JSON.parse(localStorage.getItem(LAST_HARNESS_KEY) ?? "{}")).toEqual({});

    remountLanding({ smart_routing_enabled: true });
    expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(
      "Claude Code, Model Default",
    );
  });

  describe("approval choice", () => {
    const APPROVAL_INFO: Partial<ServerInfo> = {
      smart_routing_enabled: true,
      smart_routing_automatic_approval: true,
    };
    const permissionChip = () => screen.getByTestId("new-chat-landing-permission-chip");

    async function renderReady(info: Partial<ServerInfo> = APPROVAL_INFO): Promise<void> {
      authenticatedFetchMock.mockResolvedValue({
        ok: true,
        json: async () => ({ id: "conv_smart" }),
      } as unknown as Response);
      renderLanding(info);
      await waitFor(() =>
        expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
      );
    }

    it("offers Auto review and Manual only under Smart Routing, Auto review first", async () => {
      await renderReady();
      openPermissions();
      expect(screen.queryByTestId("new-chat-landing-permission-option-auto-review")).toBeNull();
      closeMenu();

      selectSmartRoutingHarness();
      expect(permissionChip()).toHaveAccessibleName("Permission mode: Auto review");
      openPermissions();
      const menu = screen.getByTestId("new-chat-landing-permission-menu");
      expect(
        within(menu)
          .getAllByRole("menuitemradio")
          .map((option) => option.textContent),
      ).toEqual(["Auto review", "Manual"]);
      expect(screen.getByTestId("new-chat-landing-permission-option-auto-review")).toHaveAttribute(
        "aria-checked",
        "true",
      );
    });

    it("sends no opt-out for Auto review", async () => {
      await renderReady();
      selectSmartRoutingHarness();
      const { raw, body } = await submitAndReadBody();
      expect(body.harness_override).toBe("auto");
      expect(raw).not.toContain("automatic_approval");
      expect(body.terminal_launch_args).toBeUndefined();
    });

    it("sends automatic_approval false for Manual and remembers it", async () => {
      await renderReady();
      selectSmartRoutingHarness();
      pickPermissionOption("manual");
      expect(permissionChip()).toHaveAccessibleName("Permission mode: Manual");
      expect(
        JSON.parse(localStorage.getItem(HARNESS_OPTIONS_KEY) ?? "{}")["smart-routing"],
      ).toEqual({ approval: "manual" });

      const { body } = await submitAndReadBody();
      expect(body.harness_override).toBe("auto");
      expect(body.automatic_approval).toBe(false);
      expect(body.terminal_launch_args).toBeUndefined();
    });

    it("starts a later session on the remembered Manual", async () => {
      localStorage.setItem(
        HARNESS_OPTIONS_KEY,
        JSON.stringify({ "smart-routing": { approval: "manual" } }),
      );
      await renderReady();
      selectSmartRoutingHarness();
      expect(permissionChip()).toHaveAccessibleName("Permission mode: Manual");
      const { body } = await submitAndReadBody();
      expect(body.automatic_approval).toBe(false);
    });

    it.each([
      ["an unknown value", { "smart-routing": { approval: "always" } }],
      ["a non-object entry", { "smart-routing": 7 }],
    ])("falls back to Auto review for %s", async (_case, stored) => {
      localStorage.setItem(HARNESS_OPTIONS_KEY, JSON.stringify(stored));
      await renderReady();
      selectSmartRoutingHarness();
      expect(permissionChip()).toHaveAccessibleName("Permission mode: Auto review");
      const { raw } = await submitAndReadBody();
      expect(raw).not.toContain("automatic_approval");
    });

    it("leaves the harness's own picker and payload alone", async () => {
      localStorage.setItem(
        HARNESS_OPTIONS_KEY,
        JSON.stringify({ "smart-routing": { approval: "manual" } }),
      );
      await renderReady();
      expect(permissionChip()).toHaveAccessibleName("Permission mode: Manual");
      openPermissions();
      expect(screen.queryByTestId("new-chat-landing-permission-option-manual")).toBeNull();
      closeMenu();
      const { body, raw } = await submitAndReadBody();
      expect(body.agent_id).toBe("a1");
      expect(raw).not.toContain("automatic_approval");
    });

    it("shows the locked default and sends nothing to a server without the choice", async () => {
      localStorage.setItem(
        HARNESS_OPTIONS_KEY,
        JSON.stringify({ "smart-routing": { approval: "manual" } }),
      );
      await renderReady({ smart_routing_enabled: true });
      selectSmartRoutingHarness();
      expect(permissionChip()).toHaveAccessibleName("Permission mode: Default");
      const { body, raw } = await submitAndReadBody();
      expect(body.harness_override).toBe("auto");
      expect(raw).not.toContain("automatic_approval");
    });
  });

  it("leaves a bundle agent's remembered brain harness alone", () => {
    // The sentinel shares the store with per-agent brain-harness picks, so
    // writing/degrading it must not disturb another agent's entry.
    localStorage.setItem(LAST_HARNESS_KEY, JSON.stringify({ ag_polly: "openai-agents" }));
    renderLanding({ smart_routing_enabled: true });
    selectSmartRoutingHarness();
    expect(JSON.parse(localStorage.getItem(LAST_HARNESS_KEY) ?? "{}")).toEqual({
      ag_polly: "openai-agents",
      a1: "auto-native",
    });
  });
});

describe("claude-code default permission mode (payload anchor for Auto)", () => {
  beforeEach(setupLandingMocks);
  afterEach(() => {
    cleanup();
    localStorage.clear();
  });

  it("keeps the launch mode unchanged and leaves Shift+Tab to focus traversal", async () => {
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );
    selectAgent("a1");
    const chip = screen.getByTestId("new-chat-landing-permission-chip");
    expect(chip).toBeEnabled();
    const selectedMode = chip.textContent;
    const input = screen.getByTestId("new-chat-landing-input");
    fireEvent.change(input, { target: { value: "unfinished draft" } });

    expect(fireEvent.keyDown(input, { key: "Tab", shiftKey: true })).toBe(true);
    expect(chip.textContent).toBe(selectedMode);
    expect(input).toHaveValue("unfinished draft");
    expect(input).not.toHaveAttribute("aria-keyshortcuts");
  });

  it("omits terminal_launch_args when the permission mode is left on Default", async () => {
    // The behavior Auto matches: Default = inherit the machine's own config, so
    // the create call carries no permission flag at all.
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_claude" }),
    } as unknown as Response);
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );
    selectAgent("a1");
    const { raw } = await submitAndReadBody();
    expect(JSON.parse(raw).agent_id).toBe("a1");
    expect(JSON.parse(raw).terminal_launch_args).toBeUndefined();
    expect(raw).not.toContain("permission");
  });
});
// ---------------------------------------------------------------------------
// Smart Routing on a BUNDLE agent (Debby / Polly). Their brain runs on
// claude-sdk — not one of the two routable native harnesses — so the per-turn
// "Smart Routing" Model option never applies to them. Their whole routing story
// is the Edit submenu's Agent SDK row, where picking Smart Routing hands the
// harness AND the model to the router. These cover the config menu that pick
// leaves behind: what stays selectable, what goes away, and what the create
// call carries.
// ---------------------------------------------------------------------------

describe("NewChatLandingScreen bundle-agent Smart Routing", () => {
  // The real shape of examples/debby and examples/polly: a bundle agent whose
  // brain harness (claude-sdk) is overridable per session.
  const BUNDLE_AGENTS: AvailableAgent[] = [
    testAgent("ag_debby", "debby", { display_name: "Debby", harness: "claude-sdk" }),
    testAgent("ag_polly", "polly", { display_name: "Polly", harness: "claude-sdk" }),
  ];

  beforeEach(() => {
    setupLandingMocks();
    mockAgents(BUNDLE_AGENTS);
  });
  afterEach(() => {
    cleanup();
    localStorage.clear();
  });

  /** Open <agentId>'s Edit submenu and turn Smart Routing on. */
  function draftSmartRouting(agentId: string): void {
    openAgentConfig(agentId);
    pickSelectOption("new-chat-landing-config-harness", "Smart Routing");
  }

  const BOTH_BUNDLES = [
    ["Debby", "ag_debby"],
    ["Polly", "ag_polly"],
  ] as const;

  it("shows the selected SDK in Polly's trigger and session-info tooltip", async () => {
    renderLanding({ smart_routing_enabled: true });
    openAgentConfig("ag_polly");
    pickSelectOption("new-chat-landing-config-harness", "Codex");
    saveConfig();

    const chip = screen.getByTestId("new-chat-landing-agent-select");
    expect(chip).toHaveTextContent("PollyCodex");
    fireEvent.pointerEnter(chip);
    fireEvent.focus(chip);
    const tooltip = await screen.findByTestId("new-chat-landing-agent-tooltip");
    expect(tooltip).toHaveTextContent("Agent: Polly");
    expect(tooltip).toHaveTextContent("SDK: Codex");
    expect(tooltip).toHaveClass("bg-popover", "text-popover-foreground", "shadow-menu", "ring-1");
  });

  it.each(BOTH_BUNDLES)(
    "%s's config menu is the brain-harness row alone, led by Smart Routing",
    (_name, agentId) => {
      renderLanding({ smart_routing_enabled: true });
      openAgentConfig(agentId);
      expect(screen.getByTestId("new-chat-landing-config-harness")).toHaveTextContent("Agent SDK");
      // claude-sdk isn't a routable native harness, so none of the per-harness
      // knobs (which is where the per-turn routing Model option lives) apply.
      expect(screen.queryByTestId("new-chat-landing-config-model")).toBeNull();
      expect(screen.queryByTestId("new-chat-landing-config-effort")).toBeNull();
      expect(screen.queryByTestId("new-chat-landing-config-approval")).toBeNull();
      const harness = screen.getByTestId("new-chat-landing-config-harness");
      expect(harness.textContent).toContain("Claude SDK");
      openSelect("new-chat-landing-config-harness");
      const auto = screen.getByTestId("new-chat-landing-harness-auto");
      expect(auto.textContent).toContain("Smart Routing");
      expect(auto.textContent).toContain("Harness and model picked per task by smart routing");
      // Leads the list — it's the recommended pick, not a footnote.
      const sdk = screen.getByTestId("new-chat-landing-harness-claude-sdk");
      expect(auto.compareDocumentPosition(sdk) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    },
  );

  it("offers no Smart Routing row when the server flag is off", () => {
    renderLanding({ smart_routing_enabled: false });
    openAgentConfig("ag_debby");
    openSelect("new-chat-landing-config-harness");
    expect(screen.queryByTestId("new-chat-landing-harness-auto")).toBeNull();
    // The ordinary brains are still listed, so this isn't vacuous.
    expect(screen.getByTestId("new-chat-landing-harness-codex")).toBeTruthy();
  });

  // The fully-auto brain routes across the same two arms as the top-level
  // row, so it needs both on the workspace Unity Gateway — a codex pane running
  // off a personal subscription cannot run a routed pick.
  it.each([
    ["codex isn't gateway-backed", { "claude-native": true, "codex-native": false }],
    ["claude isn't gateway-backed", { "claude-native": false, "codex-native": true }],
  ])("offers no Smart Routing brain when %s", (_case, gateway) => {
    mockHosts([{ ...host("online"), gateway_inference: gateway } as Host]);
    renderLanding({ smart_routing_enabled: true });
    openAgentConfig("ag_debby");
    openSelect("new-chat-landing-config-harness");
    expect(screen.queryByTestId("new-chat-landing-harness-auto")).toBeNull();
    // The explicit brains stay — only the routed option needs the gateway.
    expect(screen.getByTestId("new-chat-landing-harness-codex")).toBeTruthy();
    expect(screen.getByTestId("new-chat-landing-harness-claude-sdk")).toBeTruthy();
  });

  it("keeps the Smart Routing brain when both arms are gateway-backed", () => {
    mockHosts([
      {
        ...host("online"),
        gateway_inference: { "claude-native": true, "codex-native": true },
      } as Host,
    ]);
    renderLanding({ smart_routing_enabled: true });
    openAgentConfig("ag_debby");
    openSelect("new-chat-landing-config-harness");
    expect(screen.getByTestId("new-chat-landing-harness-auto")).toBeTruthy();
  });

  // The split-credential states — one family on the workspace gateway, the other
  // on a personal subscription. The external router can't reach the off-gateway
  // arm, but the built-in judge can, so the fully-auto brain survives both.
  it.each([
    ["codex is off the gateway", { "claude-native": true, "codex-native": false }],
    ["claude is off the gateway", { "claude-native": false, "codex-native": true }],
  ])(
    "keeps the Smart Routing brain when %s and the built-in judge can answer",
    (_case, gateway) => {
      mockHosts([{ ...host("online"), gateway_inference: gateway } as Host]);
      renderLanding({
        smart_routing_enabled: true,
        smart_routing_sources: { external: true, oss: true },
      });
      openAgentConfig("ag_debby");
      openSelect("new-chat-landing-config-harness");
      expect(screen.getByTestId("new-chat-landing-harness-auto")).toBeTruthy();
    },
  );

  // The judge-only deployment. A bundle agent's routed brain runs the judge's
  // harness pick, so this surface must NOT follow the native-pane row off a
  // server with no external router — whatever the gateway map says.
  it.each([
    ["both arms gateway-backed", { "claude-native": true, "codex-native": true }],
    ["neither arm gateway-backed", { "claude-native": false, "codex-native": false }],
    ["the host reports nothing", undefined],
  ])("keeps the Smart Routing brain on a judge-only server with %s", (_case, gateway) => {
    mockHosts([{ ...host("online"), gateway_inference: gateway } as Host]);
    renderLanding({
      smart_routing_enabled: true,
      smart_routing_sources: { external: false, oss: true },
    });
    openAgentConfig("ag_debby");
    openSelect("new-chat-landing-config-harness");
    expect(screen.getByTestId("new-chat-landing-harness-auto")).toBeTruthy();
  });

  // Sources decide, not the gateway map: with neither router configured the
  // fully-auto brain goes even on a fully gateway-backed host.
  it("offers no Smart Routing brain when the server reports neither source", () => {
    mockHosts([
      {
        ...host("online"),
        gateway_inference: { "claude-native": true, "codex-native": true },
      } as Host,
    ]);
    renderLanding({
      smart_routing_enabled: true,
      smart_routing_sources: { external: false, oss: false },
    });
    openAgentConfig("ag_debby");
    openSelect("new-chat-landing-config-harness");
    expect(screen.queryByTestId("new-chat-landing-harness-auto")).toBeNull();
    expect(screen.getByTestId("new-chat-landing-harness-claude-sdk")).toBeTruthy();
  });

  it.each(BOTH_BUNDLES)("keeps %s's SDK row on the Smart Routing pick", (_name, agentId) => {
    renderLanding({ smart_routing_enabled: true });
    draftSmartRouting(agentId);
    // The control that made the pick must not vanish under the cursor: it
    // reads the choice back and is the way to switch away.
    expect(screen.getByTestId("new-chat-landing-config-harness").textContent).toContain(
      "Smart Routing",
    );
    expect(screen.getByTestId("new-chat-landing-config-harness")).toHaveTextContent("Agent SDK");
    // Select it and that's it: nothing else is decidable, and a claude-sdk
    // create carries no permission field, so no locked row is offered.
    expect(screen.queryByTestId("new-chat-landing-config-permission")).toBeNull();
    expect(screen.queryByTestId("new-chat-landing-config-model")).toBeNull();
    expect(screen.queryByTestId("new-chat-landing-config-effort")).toBeNull();
  });

  it("switches back to an explicit SDK without leaving the submenu", () => {
    renderLanding({ smart_routing_enabled: true });
    draftSmartRouting("ag_debby");
    pickSelectOption("new-chat-landing-config-harness", "Codex");
    expect(screen.getByTestId("new-chat-landing-config-harness").textContent).toContain("Codex");
    // A brain pick never adds rows, so the row set is the same either way.
    expect(screen.queryByTestId("new-chat-landing-config-permission")).toBeNull();
    expect(screen.getByTestId("new-chat-landing-config-harness")).toHaveTextContent("Agent SDK");
  });

  it("applies an SDK choice immediately", () => {
    renderLanding({ smart_routing_enabled: true });
    draftSmartRouting("ag_debby");
    closeMenu();
    expect(screen.getByTestId("new-chat-landing-agent-select").textContent).toContain("Debby");
    openAgentConfig("ag_debby");
    expect(screen.getByTestId("new-chat-landing-config-harness").textContent).toContain(
      "Smart Routing",
    );
  });

  it("reopens on the selected Smart Routing SDK", () => {
    renderLanding({ smart_routing_enabled: true });
    draftSmartRouting("ag_debby");
    saveConfig();
    // The chip still names Debby — the routed brain is her knob, not a different
    // selection. (This is the leak the whole scope fix is about.)
    const chip = screen.getByTestId("new-chat-landing-agent-select");
    expect(chip.textContent).toContain("Debby");
    expect(chip.textContent).toContain("Smart Routing");
    openAgentConfig("ag_debby");
    expect(screen.getByTestId("new-chat-landing-config-harness")).toHaveTextContent("Agent SDK");
    expect(screen.getByTestId("new-chat-landing-config-harness").textContent).toContain(
      "Smart Routing",
    );
    expect(screen.queryByTestId("new-chat-landing-config-permission")).toBeNull();
  });

  it("reopens the routed brain in the Edit submenu", () => {
    renderLanding({ smart_routing_enabled: true });
    draftSmartRouting("ag_debby");
    saveConfig();
    openAgentConfig("ag_debby");
    expect(screen.getByTestId("new-chat-landing-config-harness")).toHaveTextContent(
      "Smart Routing",
    );
    expect(screen.queryByTestId("new-chat-landing-config-permission")).toBeNull();
  });

  it.each(BOTH_BUNDLES)(
    "sends harness_override 'auto' with routing on and no pinned model for %s",
    async (_name, agentId) => {
      authenticatedFetchMock.mockResolvedValue({
        ok: true,
        json: async () => ({ id: "conv_bundle_auto" }),
      } as unknown as Response);
      renderLanding({ smart_routing_enabled: true });
      await waitFor(() =>
        expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
      );
      draftSmartRouting(agentId);
      saveConfig();
      const { raw, body } = await submitAndReadBody();
      expect(body.agent_id).toBe(agentId);
      expect(body.harness_override).toBe("auto");
      expect(body.cost_control_mode_override).toBe("on");
      // A pinned model would silently disable routing for the whole session.
      expect(body.model_override).toBeUndefined();
      expect(body.reasoning_effort).toBeUndefined();
      expect(body.labels).toEqual(
        expect.objectContaining({
          "omnigent.client_create_token": expect.stringMatching(/^[0-9a-f]{32}$/),
        }),
      );
      const labels = body.labels as Record<string, string>;
      expect(labels["omnigent.composer_context.v1.0"]).toBeTypeOf("string");
      const composerContextMetadata = JSON.parse(
        Object.entries(labels)
          .filter(([key]) => key.startsWith("omnigent.composer_context.v1."))
          .sort(([left], [right]) => left.localeCompare(right))
          .map(([, value]) => value)
          .join(""),
      );
      expect(composerContextMetadata).toEqual({
        version: 1,
        working_directory: { path: "/Users/corey/repo" },
        worktree: { mode: "none" },
      });
      expect(body.terminal_launch_args).toBeUndefined();
      // A bundle agent arms at create and routes on the first message event —
      // its harness isn't decided yet, so there is nothing to route here.
      expect(body.smart_routing_message).toBeUndefined();
      expect(raw).not.toContain("permission");
    },
  );

  it("sends the explicit brain with no routing once the pick moves off Smart Routing", async () => {
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_bundle_codex" }),
    } as unknown as Response);
    renderLanding({ smart_routing_enabled: true });
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );
    draftSmartRouting("ag_debby");
    pickSelectOption("new-chat-landing-config-harness", "Codex");
    saveConfig();
    const { body } = await submitAndReadBody();
    expect(body.harness_override).toBe("codex");
    expect(body.cost_control_mode_override).toBeUndefined();
  });

  // Sticky Smart Routing: the pick is a brain-harness pick like any other, so it
  // lands in the per-agent last-harness store and a return visit starts on it.
  it("remembers the pick per bundle agent", () => {
    renderLanding({ smart_routing_enabled: true });
    draftSmartRouting("ag_debby");
    saveConfig();
    // Polly's own brain is untouched — the store is keyed per agent.
    expect(JSON.parse(localStorage.getItem(LAST_HARNESS_KEY) ?? "{}")).toEqual({
      ag_debby: "auto",
    });
    selectAgent("ag_polly");
    expect(screen.getByTestId("new-chat-landing-agent-select").textContent).toContain("Polly");
    openAgentConfig("ag_polly");
    expect(screen.getByTestId("new-chat-landing-config-harness").textContent).toContain(
      "Claude SDK",
    );
  });

  it("preselects Smart Routing on a later visit", () => {
    localStorage.setItem(LAST_AGENT_KEY, "ag_debby");
    localStorage.setItem(LAST_HARNESS_KEY, JSON.stringify({ ag_debby: "auto" }));
    renderLanding({ smart_routing_enabled: true });
    // Restored as Debby-with-a-routed-brain, so the chip is hers; the gear row is
    // where the restored pick shows.
    expect(screen.getByTestId("new-chat-landing-agent-select").textContent).toContain("Debby");
    openAgentConfig("ag_debby");
    expect(screen.getByTestId("new-chat-landing-config-harness").textContent).toContain(
      "Smart Routing",
    );
  });

  it("drops a remembered Smart Routing pick when the server has routing off", async () => {
    // No "auto" row exists to select, so a restored pick would leave the harness
    // select blank with no way back — while the create still asked the server to
    // route. Degrade to the agent's own brain instead, silently: the user did
    // nothing this visit to lose it.
    localStorage.setItem(LAST_AGENT_KEY, "ag_debby");
    localStorage.setItem(LAST_HARNESS_KEY, JSON.stringify({ ag_debby: "auto" }));
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_bundle_degraded" }),
    } as unknown as Response);
    renderLanding({ smart_routing_enabled: false });
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );
    // The chip names Debby whether or not the pick degraded (a routed brain never
    // renames the selection), so it can't carry this test — the gear row and the
    // create payload below are what pin the degrade.
    expect(screen.getByTestId("new-chat-landing-agent-select").textContent).toContain("Debby");
    openAgentConfig("ag_debby");
    expect(screen.getByTestId("new-chat-landing-config-harness").textContent).toContain(
      "Claude SDK",
    );
    closeMenu();

    const { body } = await submitAndReadBody();
    expect(body.agent_id).toBe("ag_debby");
    expect(body.harness_override).toBeUndefined();
    expect(body.cost_control_mode_override).toBeUndefined();
    // The flag may come back on, so the stored pick stays put.
    expect(JSON.parse(localStorage.getItem(LAST_HARNESS_KEY) ?? "{}")).toEqual({
      ag_debby: "auto",
    });
  });
});

// ---------------------------------------------------------------------------
// The two Smart Routing flavors share a label and must not share a scope. A
// bundle agent's routed brain (the "auto" sentinel, stored per agent) is a knob
// on that agent; the top-level Smart Routing harness ("auto-native", riding a
// placeholder wrapper) replaces the selection outright. These need one fixture
// carrying both — the two native wrappers AND a bundle agent — so a pick of one
// flavor can be shown not to move the other.
// ---------------------------------------------------------------------------

describe("NewChatLandingScreen Smart Routing flavors are scoped separately", () => {
  const SMART_ROUTING_ROW = "new-chat-landing-harness-smart-routing";

  beforeEach(() => {
    setupLandingMocks();
    mockAgents([
      testAgent("a1", "claude-native-ui", {
        display_name: "Claude Code",
        harness: "claude-native",
      }),
      testAgent("a2", "codex-native-ui", { display_name: "Codex", harness: "codex-native" }),
      testAgent("ag_debby", "debby", { display_name: "Debby", harness: "claude-sdk" }),
    ]);
  });
  afterEach(() => {
    cleanup();
    localStorage.clear();
  });

  function openPicker(): void {
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
  }

  /** Give Debby a routed brain from her Edit submenu. */
  function routeDebbysBrain(): void {
    openAgentConfig("ag_debby");
    pickSelectOption("new-chat-landing-config-harness", "Smart Routing");
    saveConfig();
  }

  it("routing a bundle agent's brain leaves the top-level harness choice alone", () => {
    renderLanding({ smart_routing_enabled: true });
    routeDebbysBrain();
    // The session is still Debby's — this is the leak the fix closes: keying the
    // chip on the union of both flavors renamed everything "Smart Routing".
    const chip = screen.getByTestId("new-chat-landing-agent-select");
    expect(chip.textContent).toContain("Debby");
    expect(chip.textContent).toContain("Smart Routing");
    // The top-level row is offered here (both wrappers ready) and was NOT picked.
    openPicker();
    expect(screen.getByTestId(SMART_ROUTING_ROW)).not.toHaveAttribute("data-active");
    closeMenu();
    // Her brain pick is where it belongs: on her own Agent Harness row.
    openAgentConfig("ag_debby");
    expect(screen.getByTestId("new-chat-landing-config-harness").textContent).toContain(
      "Smart Routing",
    );
  });

  it("a plain new chat after that still starts on the native harness", async () => {
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_native_after_brain" }),
    } as unknown as Response);
    renderLanding({ smart_routing_enabled: true });
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );
    routeDebbysBrain();
    selectAgent("a1");
    const { body } = await submitAndReadBody();
    // Nothing of Debby's routed brain rides along with an unrelated harness pick.
    expect(body.agent_id).toBe("a1");
    expect(body.harness_override).toBeUndefined();
    expect(body.cost_control_mode_override).toBeUndefined();
    expect(body.smart_routing_message).toBeUndefined();
  });

  it("selecting a bundle agent after top-level Smart Routing hands the session to it", () => {
    renderLanding({ smart_routing_enabled: true });
    openPicker();
    fireEvent.click(screen.getByTestId(SMART_ROUTING_ROW));
    expect(screen.getByTestId("new-chat-landing-agent-select").textContent).toContain(
      "Smart Routing",
    );
    // The reverse leak: the top-level sentinel must not read as Debby's brain.
    selectAgent("ag_debby");
    const chip = screen.getByTestId("new-chat-landing-agent-select");
    expect(chip.textContent).toContain("Debby");
    expect(chip.textContent).not.toContain("Smart Routing");
    openAgentConfig("ag_debby");
    expect(screen.getByTestId("new-chat-landing-config-harness").textContent).toContain(
      "Claude SDK",
    );
    // The sentinel stays filed under the wrapper it bound, never under Debby.
    expect(JSON.parse(localStorage.getItem(LAST_HARNESS_KEY) ?? "{}")).toEqual({
      a1: "auto-native",
    });
  });

  it("a routed brain survives reopening the agent's own config", () => {
    renderLanding({ smart_routing_enabled: true });
    routeDebbysBrain();
    // Reopening the selected agent's config must leave the saved brain pick alone.
    expect(screen.getByTestId("new-chat-landing-agent-select").textContent).toContain("Debby");
    openAgentConfig("ag_debby");
    expect(screen.getByTestId("new-chat-landing-config-harness").textContent).toContain(
      "Smart Routing",
    );
  });
});

describe("managed sandbox inference models", () => {
  beforeEach(setupLandingMocks);

  const models = [
    { id: "private/default", displayName: "Gateway default", isDefault: true },
    { id: "private/alternate", displayName: "Gateway alternate" },
  ];
  const catalog = {
    configured: true,
    status: "ready" as const,
    models,
    configuration_revision: "profile-revision-1",
    provider_label: "Bifrost",
    default_model: "private/default",
  };

  function renderConfiguredSandbox(overrides: Partial<ServerInfo>) {
    return renderLanding({
      ...overrides,
      sandbox_provider_capabilities: {
        [overrides.sandbox_provider!]: { inference_models: true },
      },
    });
  }

  it.each(["lakebox", "kubernetes", "agent_sandbox", "modal"])(
    "keeps %s without bindings independent of the preview service",
    async (provider) => {
      preview(catalog, new Error("Gateway unavailable"));
      authenticatedFetchMock.mockResolvedValue({
        ok: true,
        json: async () => ({ id: "conv_new" }),
      } as Response);
      renderLanding({
        managed_sandboxes_enabled: true,
        sandbox_provider: provider,
        sandbox_provider_capabilities: { another_provider: { inference_models: true } },
      });
      expect(useSandboxModelOptions).toHaveBeenLastCalledWith(
        provider,
        "claude-native",
        "a1",
        null,
        false,
      );
      expect(screen.queryByTestId("sandbox-model-provider")).toBeNull();
      expect(screen.queryByRole("alert")).toBeNull();
      const { body } = await submitAndReadBody();
      expect(body.host_type).toBe("managed");
      expect(body.inference_configuration_revision).toBeUndefined();
    },
  );

  it("offers Codex a model choice on a sandbox without an inference catalog", () => {
    mockHosts([]);
    renderLanding({
      managed_sandboxes_enabled: true,
      sandbox_provider: "agent_sandbox",
      sandbox_provider_capabilities: { agent_sandbox: { multi_repo: true } },
    });
    openAgentModels("a2");
    expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(/Codex/);
    const menu = screen
      .getByTestId("new-chat-landing-agent-models")
      .closest<HTMLElement>('[role="menu"]')!;
    expect(within(menu).queryByText("Models unavailable")).toBeNull();
    expect(within(menu).queryAllByTestId(/^new-chat-landing-agent-model-/)).not.toHaveLength(0);
  });

  function sandboxModelMenu(): HTMLElement {
    return screen
      .getByTestId("new-chat-landing-agent-models")
      .closest<HTMLElement>('[role="menu"]')!;
  }

  it.each([
    ["Codex", "a2"],
    ["Devin", "a3"],
    ["Pi", "a4"],
  ])(
    "launches %s with the harness default from a sandbox without inference config",
    async (name, agentId) => {
      mockHosts([]);
      mockAgents([
        ...DEFAULT_LANDING_AGENTS,
        testAgent("a3", "devin-native-ui", { display_name: "Devin", harness: "devin-native" }),
        testAgent("a4", "pi-native-ui", { display_name: "Pi", harness: "pi-native" }),
      ]);
      authenticatedFetchMock.mockResolvedValue({
        ok: true,
        json: async () => ({ id: "conv_new" }),
      } as Response);
      renderLanding({
        managed_sandboxes_enabled: true,
        sandbox_provider: "agent_sandbox",
        sandbox_provider_capabilities: { agent_sandbox: { multi_repo: true } },
      });
      openAgentModels(agentId);
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(
        new RegExp(name),
      );
      const menu = sandboxModelMenu();
      expect(within(menu).queryByText("Models unavailable")).toBeNull();
      const modelRows = within(menu)
        .queryAllByTestId(/^new-chat-landing-agent-model-/)
        .filter((row) => row.getAttribute("role") === "menuitemcheckbox");
      expect(modelRows.map((row) => row.dataset.testid)).toEqual([
        "new-chat-landing-agent-model-default",
      ]);
      expect(modelRows[0]).toHaveAttribute("aria-checked", "true");
      closeMenu();
      const { body } = await submitAndReadBody();
      expect(body.host_type).toBe("managed");
      expect(body.model_override).toBeUndefined();
    },
  );

  it("offers the harness default when inference discovery reports the harness unconfigured", async () => {
    mockHosts([]);
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as Response);
    renderConfiguredSandbox({ managed_sandboxes_enabled: true, sandbox_provider: "agent_sandbox" });
    openAgentModels("a2");
    expect(useSandboxModelOptions).toHaveBeenLastCalledWith(
      "agent_sandbox",
      "codex-native",
      "a2",
      null,
      true,
    );
    const menu = sandboxModelMenu();
    expect(within(menu).queryByText("Models unavailable")).toBeNull();
    expect(screen.getByTestId("new-chat-landing-agent-model-default")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    closeMenu();
    const { body } = await submitAndReadBody();
    expect(body.host_type).toBe("managed");
    expect(body.model_override).toBeUndefined();
    expect(body.inference_configuration_revision).toBeUndefined();
  });

  it("offers a sandbox the harness default only once server capabilities resolve", () => {
    mockHosts([]);
    const { rerenderWith } = renderLanding("loading");
    expect(screen.queryByTestId("new-chat-landing-agent-select")).toBeNull();
    rerenderWith({
      managed_sandboxes_enabled: true,
      sandbox_provider: "agent_sandbox",
      sandbox_provider_capabilities: { agent_sandbox: { multi_repo: true } },
    });
    openAgentModels("a2");
    const menu = sandboxModelMenu();
    expect(within(menu).queryByText("Models unavailable")).toBeNull();
    expect(within(menu).getByTestId("new-chat-landing-agent-model-default")).toHaveAttribute(
      "aria-checked",
      "true",
    );
  });

  it("does not preview inference for an ordinary host on an opted-in server", () => {
    preview(catalog, new Error("Gateway unavailable"));
    mockHosts([host("online")]);
    renderConfiguredSandbox({
      managed_sandboxes_enabled: false,
      sandbox_provider: "agent_sandbox",
    });
    expect(vi.mocked(useSandboxModelOptions).mock.lastCall?.[4]).toBe(false);
    expect(screen.queryByTestId("sandbox-model-provider")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  function preview(data: SandboxModelOptions = catalog, error: Error | null = null) {
    vi.mocked(useSandboxModelOptions).mockReturnValue({
      data,
      isLoading: false,
      error,
    } as unknown as ReturnType<typeof useSandboxModelOptions>);
  }

  it("omits a saved host model from a suppressed sandbox harness summary", async () => {
    localStorage.setItem(
      HARNESS_OPTIONS_KEY,
      JSON.stringify({ "codex-native": { model: "host-only-model" } }),
    );
    preview();
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as Response);
    renderConfiguredSandbox({ managed_sandboxes_enabled: true, sandbox_provider: "agent_sandbox" });
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    expect(screen.getByTestId("new-chat-landing-agent-summary-a2")).toHaveTextContent("Default");
    expect(screen.getByTestId("new-chat-landing-agent-summary-a2")).not.toHaveTextContent(
      "host-only-model",
    );
    closeMenu();
    selectAgent("a2");
    expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveTextContent(
      "Gateway default",
    );
    const { body } = await submitAndReadBody();
    expect(body.model_override).not.toBe("host-only-model");
  });

  it("shows the future host's models and sends the previewed revision", async () => {
    preview();
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as Response);
    renderConfiguredSandbox({ managed_sandboxes_enabled: true, sandbox_provider: "agent_sandbox" });
    openAgentModels("a1");
    expect(screen.getByTestId("sandbox-model-provider")).toHaveTextContent("Bifrost");
    expect(screen.queryByTestId("new-chat-landing-agent-model-opus")).toBeNull();
    pickPrimaryOption("model", "Gateway alternate");
    closeMenu();
    const { body } = await submitAndReadBody();
    expect(body.model_override).toBe("private/alternate");
    expect(body.inference_configuration_revision).toBe("profile-revision-1");
    expect(body.host_type).toBe("managed");
    expect(useSandboxModelOptions).toHaveBeenLastCalledWith(
      "agent_sandbox",
      "claude-native",
      "a1",
      null,
      true,
    );
  });

  it("keeps Genie's permission picker and pick on a provider-catalog sandbox", async () => {
    preview();
    mockHosts([host("online", 1)]);
    localStorage.setItem(RECENT_KEY, JSON.stringify({ host_1: ["/work/repo"] }));
    mockAgents([...DEFAULT_LANDING_AGENTS, testAgent("g1", "genie", { harness: "genie" })]);
    localStorage.setItem(LAST_AGENT_KEY, "g1");
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as Response);
    renderConfiguredSandbox({
      managed_sandboxes_enabled: true,
      sandbox_provider: "agent_sandbox",
      session_create_permission_modes: true,
    });
    const hostChip = () => screen.getByTestId("new-chat-landing-host-chip");
    fireEvent.pointerDown(hostChip(), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-host-host_1"));
    await waitFor(() => expect(hostChip().getAttribute("aria-label")).not.toContain("Sandbox"));
    pickPermissionOption("ask-for-approval");
    // The sandbox's provider owns its model rows; the Genie pick stays visible and editable.
    fireEvent.pointerDown(hostChip(), { button: 0 });
    fireEvent.click(screen.getByTestId("new-chat-landing-sandbox-option"));
    await waitFor(() => expect(hostChip().getAttribute("aria-label")).toContain("Sandbox"));
    expect(screen.getByTestId("new-chat-landing-permission-chip")).toHaveAccessibleName(
      "Permission mode: Ask for approval",
    );
    pickPermissionOption("approve-for-me");
    expect(screen.getByTestId("new-chat-landing-permission-chip")).toHaveAccessibleName(
      "Permission mode: Approve for me",
    );
    const { body } = await submitAndReadBody();
    expect(body.host_type).toBe("managed");
    expect(body.permission_mode).toBe("approve-for-me");
    expect(body.terminal_launch_args).toBeUndefined();
  });

  it("supports an ACP agent without native model-picker capabilities", async () => {
    preview();
    mockAgents([
      testAgent("a_acp", "Private ACP", { display_name: "Private ACP", harness: "acp:private" }),
    ]);
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as Response);
    renderConfiguredSandbox({ managed_sandboxes_enabled: true, sandbox_provider: "kubernetes" });
    openAgentModels("a_acp");
    pickPrimaryOption("model", "Gateway alternate");
    closeMenu();
    const { body } = await submitAndReadBody();
    expect(body.model_override).toBe("private/alternate");
    expect(useSandboxModelOptions).toHaveBeenLastCalledWith(
      "kubernetes",
      "acp:private",
      "a_acp",
      null,
      true,
    );
  });

  it.each(["empty", "unavailable"] as const)(
    "blocks create when discovery is %s",
    async (status) => {
      preview({ ...catalog, models: [], status });
      renderConfiguredSandbox({ managed_sandboxes_enabled: true, sandbox_provider: "kubernetes" });
      fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
        target: { value: "start" },
      });
      expect(screen.getByRole("alert")).toHaveTextContent("No usable models");
      expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled();
      expect(authenticatedFetchMock).not.toHaveBeenCalled();
    },
  );

  it("blocks stale cached choices when a catalog refresh fails", async () => {
    const user = userEvent.setup();
    preview(catalog, new Error("Gateway unavailable"));
    renderConfiguredSandbox({ managed_sandboxes_enabled: true, sandbox_provider: "kubernetes" });
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), { target: { value: "start" } });
    expect(screen.getByRole("alert")).toHaveTextContent("Gateway unavailable");
    expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled();
    expect(screen.queryByTestId("sandbox-catalog-error-integrations-link")).toBeNull();

    fireEvent.click(screen.getByTestId("new-chat-landing-repo-chip"));
    fireEvent.change(screen.getByTestId("new-chat-landing-repo-input"), {
      target: { value: "org/repo" },
    });
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByTestId("new-chat-landing-repo-input")).toBeNull());
    const submit = screen.getByTestId("new-chat-landing-submit");
    fireEvent.pointerDown(submit.parentElement!, { pointerType: "mouse", button: 0 });
    expect(await screen.findByTestId("new-chat-landing-submit-error-tooltip")).toHaveTextContent(
      "Gateway unavailable",
    );
    expect(screen.queryByTestId("new-chat-landing-repo-input")).toBeNull();
    expect(authenticatedFetchMock).not.toHaveBeenCalled();

    preview();
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "start after reconnect" },
    });
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-submit-error-tooltip")).toHaveTextContent(
        "Finish or clear the repository URL",
      ),
    );
    fireEvent.pointerDown(submit.parentElement!, { pointerType: "mouse", button: 0 });
    const repositoryInput = await screen.findByTestId("new-chat-landing-repo-input");
    await waitFor(() => expect(repositoryInput).toHaveFocus());
    expect(repositoryInput).toHaveValue("org/repo");
    expect(screen.queryByTestId("new-chat-landing-submit-error-tooltip")).toBeNull();
    fireEvent.change(repositoryInput, { target: { value: "" } });
    expect(submit).toBeEnabled();
  });

  it("offers Integrations when Unity requires an account connection", () => {
    preview({
      ...catalog,
      models: [],
      status: "unavailable",
      error: "Connect Databricks before using this harness's Unity Gateway provider.",
    });
    renderConfiguredSandbox({ managed_sandboxes_enabled: true, sandbox_provider: "agent_sandbox" });
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), { target: { value: "start" } });
    expect(screen.getByRole("alert")).toHaveTextContent("Connect Databricks");
    expect(screen.getByTestId("sandbox-catalog-error-integrations-link")).toHaveTextContent(
      "Go to Integrations",
    );
    expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled();
    expect(authenticatedFetchMock).not.toHaveBeenCalled();
  });

  it("discards a model removed by a provider profile change", async () => {
    preview();
    const mounted = renderConfiguredSandbox({
      managed_sandboxes_enabled: true,
      sandbox_provider: "kubernetes",
    });
    openAgentModels("a1");
    pickPrimaryOption("model", "Gateway alternate");
    closeMenu();
    preview({ ...catalog, models: [models[0]], configuration_revision: "profile-revision-2" });
    // A normal user interaction rerenders the mounted composer with the refreshed query.
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), { target: { value: "start" } });
    openAgentModels("a1");
    expect(screen.queryByTestId("new-chat-landing-agent-model-private/alternate")).toBeNull();
    expect(screen.getByTestId("new-chat-landing-agent-model-private/default")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    mounted.unmount();
  });
});

describe("managed sandbox gateway preview", () => {
  beforeEach(setupLandingMocks);

  const astra = {
    id: "system.ai.gpt-6-astra",
    displayName: "Astra 6",
    supportedReasoningEfforts: ["low", "medium", "high", "max"].map((reasoningEffort) => ({
      reasoningEffort,
    })),
  };
  const catalog: SandboxModelOptions = {
    configured: false,
    status: "ready",
    models: [astra],
    configuration_revision: null,
    provider_label: "AI Gateway",
    default_model: null,
  };
  const claude = {
    id: "system.ai.claude-opus-4-8",
    displayName: "Gateway Opus",
    supportedReasoningEfforts: [{ reasoningEffort: "high" }],
  };

  function preview(data: SandboxModelOptions | undefined = catalog, error: Error | null = null) {
    vi.mocked(useSandboxModelOptions).mockReturnValue({
      data,
      isLoading: data === undefined && error === null,
      error,
    } as unknown as ReturnType<typeof useSandboxModelOptions>);
  }

  function renderGatewaySandbox() {
    return renderLanding({
      managed_sandboxes_enabled: true,
      request_managed_sandbox_host_id: true,
      sandbox_provider: "arclet",
      sandbox_provider_capabilities: { arclet: { default_models: true } },
    });
  }

  it.each([
    ["high", "high"],
    ["xhigh", undefined],
  ])(
    "seeds project effort %s against the gateway model's ladder",
    async (projectEffort, sentEffort) => {
      preview();
      authenticatedFetchMock.mockResolvedValue({
        ok: true,
        json: async () => ({ id: "conv_new" }),
      } as Response);
      useProjectsMock.mockReturnValue({
        ...SUCCESS_QUERY_STATE,
        data: [{ id: "proj_alpha", name: "Alpha" }],
      });
      useProjectConfigMock.mockReturnValue({
        ...SUCCESS_QUERY_STATE,
        data: { agent_id: "a2", model: astra.id, effort: projectEffort },
      });
      renderLanding(
        {
          managed_sandboxes_enabled: true,
          sandbox_provider: "arclet",
          sandbox_provider_capabilities: { arclet: { default_models: true } },
        },
        "/?project=Alpha",
      );
      const { body } = await submitAndReadBody();
      expect(body.model_override).toBe(astra.id);
      expect(body.reasoning_effort).toBe(sentEffort);
    },
  );

  it("offers gateway models without a host and carries Codex model and effort into create", async () => {
    preview();
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as Response);
    renderGatewaySandbox();
    selectAgent("a2");
    openAgentModels("a2");
    expect(screen.getByTestId("sandbox-model-provider")).toHaveTextContent("AI Gateway");
    pickPrimaryOption("model", "Astra 6");
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-effort-max"));
    closeMenu();
    const { body } = await submitAndReadBody();
    expect(body).toMatchObject({
      agent_id: "a2",
      host_type: "managed",
      sandbox_provider: "arclet",
      model_override: astra.id,
      reasoning_effort: "max",
    });
    expect(body.host_id).toMatch(/^[0-9a-f]{32}$/);
    expect(body.inference_configuration_revision).toBeUndefined();
    expect(useSandboxModelOptions).toHaveBeenLastCalledWith(
      "arclet",
      "codex-native",
      "a2",
      null,
      true,
    );
  });

  it.each(["unavailable", "empty"] as const)(
    "offers an intentional harness default when gateway discovery is %s",
    async (status) => {
      preview({ ...catalog, status, models: [] });
      authenticatedFetchMock.mockResolvedValue({
        ok: true,
        json: async () => ({ id: "conv_new" }),
      } as Response);
      renderGatewaySandbox();
      selectAgent("a2");
      openAgentModels("a2");
      fireEvent.click(screen.getByTestId("new-chat-landing-agent-model-default"));
      closeMenu();
      const { body } = await submitAndReadBody();
      expect(body.model_override).toBeUndefined();
      expect(body.reasoning_effort).toBeUndefined();
    },
  );

  it.each([
    [
      "the provider's reason",
      "No models are available for Codex.",
      "No models are available for Codex.",
    ],
    [
      "a default reason",
      undefined,
      "No models are available for Codex. Ask an admin to enable model access.",
    ],
  ])("blocks launch with %s when no model can serve the harness", (_label, error, shown) => {
    preview({ ...catalog, status: "unsupported", models: [], ...(error ? { error } : {}) });
    renderGatewaySandbox();
    selectAgent("a2");
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "ship it" },
    });
    expect(screen.getByRole("alert")).toHaveTextContent(shown);
    expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled();
  });

  it("hides the provider label and Default when no model can serve the harness", () => {
    preview({
      ...catalog,
      status: "unsupported",
      models: [],
      error: "No models are available for Codex.",
    });
    renderGatewaySandbox();
    selectAgent("a2");
    openAgentModels("a2");
    expect(screen.queryByTestId("sandbox-model-provider")).toBeNull();
    expect(screen.queryByTestId("new-chat-landing-agent-model-default")).toBeNull();
    expect(screen.getByTestId("new-chat-landing-agent-models")).toHaveTextContent(
      "No models are available for Codex.",
    );
  });

  it("keeps Default launchable when the latest preview request failed", async () => {
    vi.mocked(useSandboxModelOptions).mockReturnValue({
      data: { ...catalog, status: "unsupported", models: [] },
      isLoading: false,
      isError: true,
      error: new Error("Gateway down"),
    } as unknown as ReturnType<typeof useSandboxModelOptions>);
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as Response);
    renderGatewaySandbox();
    selectAgent("a2");
    const { body } = await submitAndReadBody();
    expect(body.agent_id).toBe("a2");
    expect(body.model_override).toBeUndefined();
  });

  it("disables a row its cached preview rules out and prefetches shown rows", async () => {
    preview();
    const prefetch = vi.fn();
    vi.mocked(useSandboxUnsupportedAgents).mockReturnValue({
      unsupported: new Map([["a2", null]]),
      prefetch,
    });
    renderGatewaySandbox();
    selectAgent("a1");
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    expect(prefetch).toHaveBeenLastCalledWith(expect.arrayContaining(["a1", "a2"]));
    const row = screen.getByTestId("new-chat-landing-agent-a2");
    expect(row).toHaveAttribute("aria-disabled", "true");
    fireEvent.focus(row);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "No models are available for Codex. Ask an admin to enable model access.",
    );
  });

  it("names the picked brain harness when it is what has no models", () => {
    preview({ ...catalog, status: "unsupported", models: [] });
    mockAgents([
      ...DEFAULT_LANDING_AGENTS,
      testAgent("a_polly", "polly", { display_name: "Polly", harness: "claude-sdk" }),
    ]);
    renderGatewaySandbox();
    selectAgent("a_polly");
    expect(screen.getByRole("alert")).toHaveTextContent("No models are available for Polly.");
    openAgentConfig("a_polly");
    fireEvent.click(screen.getByTestId("new-chat-landing-harness-codex"));
    closeMenu();
    expect(screen.getByRole("alert")).toHaveTextContent(
      "No models are available for Codex. Ask an admin to enable model access.",
    );
  });

  it("never grays out an agent row, only harness rows", () => {
    preview();
    const prefetch = vi.fn();
    vi.mocked(useSandboxUnsupportedAgents).mockReturnValue({
      unsupported: new Map([
        ["a2", null],
        ["a_polly", null],
      ]),
      prefetch,
    });
    mockAgents([
      ...DEFAULT_LANDING_AGENTS,
      testAgent("a_polly", "polly", { display_name: "Polly", harness: "claude-sdk" }),
    ]);
    renderGatewaySandbox();
    selectAgent("a1");
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
    expect(screen.getByTestId("new-chat-landing-agent-a2")).toHaveAttribute(
      "aria-disabled",
      "true",
    );
    // Polly can switch to a working brain, so its row (and Edit) stays usable.
    expect(screen.getByTestId("new-chat-landing-agent-a_polly")).not.toHaveAttribute(
      "aria-disabled",
      "true",
    );
    expect(screen.getByTestId("new-chat-landing-agent-config-a_polly")).toBeVisible();
    expect(prefetch).toHaveBeenLastCalledWith(expect.not.arrayContaining(["a_polly"]));
  });

  it("prefetches harness rows when the picker opens by hotkey", async () => {
    preview();
    const prefetch = vi.fn();
    vi.mocked(useSandboxUnsupportedAgents).mockReturnValue({ unsupported: new Map(), prefetch });
    renderGatewaySandbox();
    expect(prefetch).not.toHaveBeenCalled();
    fireEvent.keyDown(window, { code: "KeyM", ctrlKey: true, shiftKey: true });
    await waitFor(() =>
      expect(prefetch).toHaveBeenCalledWith(expect.arrayContaining(["a1", "a2"])),
    );
    expect(prefetch).toHaveBeenCalledTimes(1);
  });

  it("keeps the picker usable while the selected agent's catalog loads", () => {
    vi.mocked(useSandboxModelOptions).mockReturnValue({
      data: undefined,
      isLoading: true,
      error: null,
    } as unknown as ReturnType<typeof useSandboxModelOptions>);
    renderGatewaySandbox();
    expect(screen.queryByTestId("new-chat-landing-picker-loading")).toBeNull();
    openAgentModels("a2");
    expect(screen.getByTestId("new-chat-landing-agent-models")).toHaveTextContent(
      "Loading models…",
    );
    closeMenu();
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "waiting" },
    });
    expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled();
  });

  it("waits for the selected harness's catalog without probing a host", () => {
    mockHosts([]);
    localStorage.setItem(LAST_AGENT_KEY, "a2");
    vi.mocked(useSandboxModelOptions).mockReturnValue({
      data: undefined,
      isLoading: true,
      error: null,
    } as unknown as ReturnType<typeof useSandboxModelOptions>);
    renderGatewaySandbox();
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "waiting" },
    });
    expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled();
    expect(useHostModelOptionsMock).toHaveBeenCalledWith(
      null,
      "codex-native",
      false,
      expect.any(Object),
    );
    preview();
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "ready" },
    });
    openAgentModels("a2");
    expect(screen.getByTestId(`new-chat-landing-agent-model-${astra.id}`)).toBeVisible();
    closeMenu();
    expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled();
  });

  it("changes catalogs and efforts when switching Codex, Claude Code, and Polly", async () => {
    const claudeCatalog = { ...catalog, models: [claude] };
    vi.mocked(useSandboxModelOptions).mockImplementation(
      (_provider, harness) =>
        ({
          data: harness?.startsWith("codex") ? catalog : claudeCatalog,
          isLoading: false,
          error: null,
        }) as ReturnType<typeof useSandboxModelOptions>,
    );
    mockAgents([
      ...DEFAULT_LANDING_AGENTS,
      testAgent("a_polly", "polly", { display_name: "Polly", harness: "claude-sdk" }),
    ]);
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as Response);
    renderGatewaySandbox();
    openAgentModels("a2");
    pickPrimaryOption("model", "Astra 6");
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-effort-max"));
    closeMenu();
    selectAgent("a1");
    openAgentModels("a1");
    expect(screen.queryByTestId(`new-chat-landing-agent-model-${astra.id}`)).toBeNull();
    pickPrimaryOption("model", "Gateway Opus");
    expect(screen.queryByTestId("new-chat-landing-agent-effort-max")).toBeNull();
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-effort-high"));
    closeMenu();
    selectAgent("a_polly");
    openAgentModels("a_polly");
    expect(screen.queryByTestId(`new-chat-landing-agent-model-${astra.id}`)).toBeNull();
    expect(screen.getByTestId("new-chat-landing-agent-model-default")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    pickPrimaryOption("model", "Gateway Opus");
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-effort-high"));
    closeMenu();
    const { body } = await submitAndReadBody();
    expect(body).toMatchObject({
      agent_id: "a_polly",
      model_override: claude.id,
      reasoning_effort: "high",
    });
    expect(useSandboxModelOptions).toHaveBeenLastCalledWith(
      "arclet",
      "claude-sdk",
      "a_polly",
      null,
      true,
    );
  });

  it("offers a running session's saved catalog and effort ladder instead of the gateway list", async () => {
    getCurrentUserIdMock.mockReturnValue("alice");
    const luna = {
      id: "gpt-6-luna",
      displayName: "GPT 6 Luna",
      supportedReasoningEfforts: [{ reasoningEffort: "ultra" }],
    };
    writeModelCatalogCache(sandboxSessionCatalogKey("arclet", "codex-native", "a2"), [luna], false);
    writeModelCatalogCache(
      sandboxSessionCatalogKey("arclet", "claude-native", "a1"),
      [{ id: "opus", displayName: "Opus" }],
      false,
    );
    preview();
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as Response);
    renderGatewaySandbox();
    selectAgent("a1");
    openAgentModels("a1");
    expect(screen.queryByTestId(`new-chat-landing-agent-model-${astra.id}`)).toBeNull();
    pickPrimaryOption("model", "Opus");
    // Claude Code's in-session ladder, not the gateway model's metadata.
    expect(screen.getByTestId("new-chat-landing-agent-effort-xhigh")).toBeInTheDocument();
    closeMenu();
    selectAgent("a2");
    openAgentModels("a2");
    expect(screen.queryByTestId(`new-chat-landing-agent-model-${astra.id}`)).toBeNull();
    pickPrimaryOption("model", "GPT 6 Luna");
    expect(screen.queryByTestId("new-chat-landing-agent-effort-max")).toBeNull();
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-effort-ultra"));
    closeMenu();
    const { body } = await submitAndReadBody();
    expect(body).toMatchObject({
      agent_id: "a2",
      sandbox_provider: "arclet",
      model_override: luna.id,
      reasoning_effort: "ultra",
    });
  });

  it("does not offer another agent's saved catalog", async () => {
    getCurrentUserIdMock.mockReturnValue("alice");
    const luna = { id: "gpt-6-luna", displayName: "GPT 6 Luna" };
    writeModelCatalogCache(sandboxSessionCatalogKey("arclet", "codex-native", "a3"), [luna], false);
    preview();
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as Response);
    renderGatewaySandbox();
    selectAgent("a2");
    openAgentModels("a2");
    expect(screen.queryByTestId(`new-chat-landing-agent-model-${luna.id}`)).toBeNull();
    expect(screen.getByTestId(`new-chat-landing-agent-model-${astra.id}`)).toBeInTheDocument();
  });

  it("drops an effort unsupported by the newly selected model", async () => {
    const glm = {
      id: "system.ai.glm-5-2",
      displayName: "Gateway GLM",
      supportedReasoningEfforts: [{ reasoningEffort: "high" }],
    };
    preview({ ...catalog, models: [astra, glm] });
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as Response);
    renderGatewaySandbox();
    openAgentModels("a2");
    pickPrimaryOption("model", "Astra 6");
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-effort-max"));
    pickPrimaryOption("model", "Gateway GLM");
    expect(screen.queryByTestId("new-chat-landing-agent-effort-max")).toBeNull();
    closeMenu();
    const { body } = await submitAndReadBody();
    expect(body.model_override).toBe(glm.id);
    expect(body.reasoning_effort).toBeUndefined();
  });

  it("requires an intentional default after an explicit model becomes unavailable", async () => {
    preview();
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as Response);
    renderGatewaySandbox();
    openAgentModels("a2");
    pickPrimaryOption("model", "Astra 6");
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-effort-max"));
    closeMenu();
    preview(catalog, new Error("Gateway temporarily unavailable"));
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), { target: { value: "start" } });
    expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled();
    expect(screen.getByRole("alert")).toHaveTextContent("Choose another model or Default");
    openAgentModels("a2");
    expect(screen.queryByTestId(`new-chat-landing-agent-model-${astra.id}`)).toBeNull();
    expect(screen.getByText("Gateway temporarily unavailable")).toBeVisible();
    fireEvent.click(screen.getByTestId("new-chat-landing-agent-model-default"));
    closeMenu();
    const { body } = await submitAndReadBody();
    expect(body.model_override).toBeUndefined();
    expect(body.reasoning_effort).toBeUndefined();
  });

  it("keeps a harness's ordinary picker when the gateway lists nothing for it", () => {
    preview({ ...catalog, status: "unconfigured", models: [], provider_label: null });
    renderGatewaySandbox();
    openAgentModels("a1");
    expect(useSandboxModelOptions).toHaveBeenLastCalledWith(
      "arclet",
      "claude-native",
      "a1",
      null,
      true,
    );
    expect(screen.queryByTestId("sandbox-model-provider")).toBeNull();
    const menu = screen
      .getByTestId("new-chat-landing-agent-models")
      .closest<HTMLElement>('[role="menu"]')!;
    expect(within(menu).queryByText("Models unavailable")).toBeNull();
    expect(within(menu).getByTestId("new-chat-landing-agent-model-opus")).toBeVisible();
    expect(screen.getByTestId("new-chat-landing-agent-efforts")).toBeVisible();
  });

  // The gateway catalog owns the model like a bound target does, so the
  // per-turn router is offered only once the harness falls back to its own list.
  it.each<[string, SandboxModelOptions, boolean]>([
    ["owns the catalog", catalog, false],
    [
      "cannot serve the harness",
      { ...catalog, status: "unconfigured", models: [], provider_label: null },
      true,
    ],
  ])("offers Smart Routing only when the gateway %s", (_case, data, offered) => {
    preview(data);
    mockHosts([]);
    renderLanding({
      managed_sandboxes_enabled: true,
      sandbox_provider: "arclet",
      sandbox_provider_capabilities: { arclet: { default_models: true } },
      smart_routing_enabled: true,
      smart_routing_sources: { external: true, oss: true },
    });
    openAgentModels("a2");
    expect(screen.queryByRole("menuitemcheckbox", { name: "Smart Routing" }) !== null).toBe(
      offered,
    );
    expect(screen.queryByTestId(`new-chat-landing-agent-model-${astra.id}`) !== null).toBe(
      !offered,
    );
  });

  it("keeps a connected host's authoritative discovery when Arclet preview is offered", () => {
    localStorage.setItem("omnigent:last-host-choice", "host_1");
    preview();
    renderGatewaySandbox();
    openAgentModels("a2");
    expect(screen.queryByTestId(`new-chat-landing-agent-model-${astra.id}`)).toBeNull();
    expect(useHostModelOptionsMock).toHaveBeenCalledWith(
      "host_1",
      "codex-native",
      true,
      expect.any(Object),
    );
    expect(useSandboxModelOptions).toHaveBeenLastCalledWith(
      "arclet",
      "codex-native",
      "a2",
      null,
      false,
    );
    expect(
      screen.getByTestId(`new-chat-landing-agent-model-${CODEX_MODEL_OPTIONS_RESULT.data[0].id}`),
    ).toBeVisible();
  });
});

// Server config can curate what New Chat offers. These run the real landing
// flow, so the restriction, the default and the empty state are checked where
// the picker is actually fed, not just on the picker in isolation.
describe("NewChatLandingScreen picker curation", () => {
  beforeEach(setupLandingMocks);
  afterEach(() => {
    cleanup();
    localStorage.clear();
    vi.restoreAllMocks();
  });

  const curated = (names: string[], defaultAgentName: string | null = null) =>
    renderLanding({ picker: { restrictToAgentNames: new Set(names), defaultAgentName } });
  const openPicker = () =>
    fireEvent.pointerDown(screen.getByTestId("new-chat-landing-agent-select"), { button: 0 });
  const row = (id: string) => screen.queryByTestId(`new-chat-landing-agent-${id}`);

  it("starts a user with no history on the configured default", () => {
    mockClaudeModels([{ id: "opus", displayName: "Opus", isDefault: true }]);
    curated(["claude-native-ui", "codex-native-ui"], "codex-native-ui");
    openPicker();

    expect(row("a2")).toHaveAttribute("data-active", "true");
    expect(row("a1")).not.toHaveAttribute("data-active");
  });

  it("lets a remembered pick the deployment still offers win over the default", () => {
    localStorage.setItem(LAST_AGENT_KEY, "a1");
    mockClaudeModels([{ id: "opus", displayName: "Opus", isDefault: true }]);
    curated(["claude-native-ui", "codex-native-ui"], "codex-native-ui");
    openPicker();

    expect(row("a1")).toHaveAttribute("data-active", "true");
  });

  it("falls back to the default when the remembered pick is no longer offered", () => {
    localStorage.setItem(LAST_AGENT_KEY, "a1");
    mockClaudeModels([{ id: "opus", displayName: "Opus", isDefault: true }]);
    curated(["codex-native-ui"], "codex-native-ui");
    openPicker();

    // The hidden agent is not in the menu at all, let alone selected.
    expect(row("a1")).toBeNull();
    expect(row("a2")).toHaveAttribute("data-active", "true");
  });

  // A brain override is stored per agent. When curation drops the remembered
  // agent the configured default runs instead, so the override must be resolved
  // for that agent rather than inherited from the one nobody can select.
  describe("falling back off an agent the deployment no longer offers", () => {
    const MIXED_ROSTER: AvailableAgent[] = [
      testAgent("ag_debby", "debby", { display_name: "Debby", harness: "claude-sdk" }),
      testAgent("ag_polly", "polly", { display_name: "Polly", harness: "claude-sdk" }),
    ];

    const landOnPolly = async (remembered: Record<string, string>) => {
      localStorage.setItem(LAST_AGENT_KEY, "ag_debby");
      localStorage.setItem(LAST_HARNESS_KEY, JSON.stringify(remembered));
      mockAgents(MIXED_ROSTER);
      authenticatedFetchMock.mockResolvedValue({
        ok: true,
        json: async () => ({ id: "conv_fallback" }),
      } as unknown as Response);
      renderLanding({
        smart_routing_enabled: true,
        picker: { restrictToAgentNames: new Set(["polly"]), defaultAgentName: "polly" },
      });
      await waitFor(() =>
        expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
      );
      expect(screen.getByTestId("new-chat-landing-agent-select").textContent).toContain("Polly");
      return submitAndReadBody();
    };

    it("sends no override when the agent that runs has no remembered brain", async () => {
      // Debby's routed brain would otherwise route Polly's session and turn on
      // her cost control, neither of which the user asked for here.
      const { body } = await landOnPolly({ ag_debby: "auto" });

      expect(body.agent_id).toBe("ag_polly");
      expect(body.harness_override).toBeUndefined();
      expect(body.cost_control_mode_override).toBeUndefined();
      // The deployment may offer Debby again, so her pick stays stored.
      expect(JSON.parse(localStorage.getItem(LAST_HARNESS_KEY) ?? "{}")).toEqual({
        ag_debby: "auto",
      });
    });

    it("sends the brain remembered for the agent that runs, not the rejected one", async () => {
      const { body } = await landOnPolly({ ag_debby: "auto", ag_polly: "codex" });

      expect(body.agent_id).toBe("ag_polly");
      expect(body.harness_override).toBe("codex");
      expect(body.cost_control_mode_override).toBeUndefined();
    });

    it("keeps a concrete override from following the rejected agent", async () => {
      const { body } = await landOnPolly({ ag_debby: "codex" });

      expect(body.agent_id).toBe("ag_polly");
      expect(body.harness_override).toBeUndefined();
    });
  });

  // Curation is a deployment-wide constraint on what New Chat may start, so it
  // outranks a project's configured agent; the user is told and must choose.
  it("outranks a project default the deployment does not offer", () => {
    mockClaudeModels([{ id: "opus", displayName: "Opus", isDefault: true }]);
    useProjectsMock.mockReturnValue({
      ...SUCCESS_QUERY_STATE,
      data: [{ id: "proj_alpha", name: "Alpha" }],
    });
    useProjectConfigMock.mockReturnValue({
      ...SUCCESS_QUERY_STATE,
      data: { agent_id: "a1" },
    });
    renderLanding(
      { picker: { restrictToAgentNames: new Set(["codex-native-ui"]), defaultAgentName: null } },
      "/?project=Alpha",
    );

    // The project pins Claude Code, which this deployment does not offer: the
    // trigger says so rather than quietly starting on something else.
    expect(screen.getByTestId("new-chat-landing-agent-select").textContent).toContain(
      "Agent unavailable",
    );
    openPicker();
    expect(row("a1")).toBeNull();
    expect(row("a2")).not.toHaveAttribute("data-active");
  });

  it("blames the fetch, not the deployment, when the agent list fails to load", () => {
    mockClaudeModels([{ id: "opus", displayName: "Opus", isDefault: true }]);
    mockAgents(undefined, { isLoading: false, isError: true });
    curated(["codex-native-ui"], "codex-native-ui");
    openPicker();

    expect(screen.getByTestId("new-chat-landing-no-agents")).toHaveTextContent(
      "Agents could not be loaded.",
    );
  });

  it("opens to an explanation, not a disabled trigger, when nothing matches", () => {
    mockClaudeModels([{ id: "opus", displayName: "Opus", isDefault: true }]);
    curated(["not-installed"]);

    const trigger = screen.getByTestId("new-chat-landing-agent-select");
    expect(trigger).toBeEnabled();
    openPicker();
    expect(screen.getByTestId("new-chat-landing-no-agents")).toHaveTextContent(
      "This deployment limits which agents New Chat offers.",
    );
  });

  it("orders the curated list as configured, not as the roster came", () => {
    mockClaudeModels([{ id: "opus", displayName: "Opus", isDefault: true }]);
    // The roster lists Claude Code (a1) before Codex (a2); the config says otherwise.
    curated(["codex-native-ui", "claude-native-ui"]);
    openPicker();

    const ids = [
      ...screen
        .getByTestId("new-chat-landing-curated")
        .querySelectorAll("[data-testid^='new-chat-landing-agent-']"),
    ]
      .map((node) => node.getAttribute("data-testid"))
      .filter((id) => /^new-chat-landing-agent-a\d+$/.test(id ?? ""));
    expect(ids).toEqual(["new-chat-landing-agent-a2", "new-chat-landing-agent-a1"]);
  });

  it("pre-selects a default on its own, leaving the grouped menu when nothing is restricted", () => {
    mockClaudeModels([{ id: "opus", displayName: "Opus", isDefault: true }]);
    // The documented configuration: a default without a restriction.
    curated([], "codex-native-ui");
    openPicker();

    expect(row("a2")).toHaveAttribute("data-active", "true");
    expect(row("a1")).not.toHaveAttribute("data-active");
    expect(screen.queryByTestId("new-chat-landing-curated")).toBeNull();
    expect(screen.getByText("Harnesses")).toBeVisible();
  });

  it("drops a remembered Smart Routing pick the curated menu cannot show", async () => {
    // A user chose Smart Routing before the deployment was curated: the
    // placeholder wrapper is remembered as the agent and the sentinel as its
    // harness. Both lead nowhere now, so the configured default takes over and
    // the create carries no "auto" override.
    localStorage.setItem(LAST_AGENT_KEY, "a1");
    localStorage.setItem(LAST_HARNESS_KEY, JSON.stringify({ a1: "auto-native" }));
    mockClaudeModels([{ id: "opus", displayName: "Opus", isDefault: true }]);
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_curated" }),
    } as unknown as Response);
    renderLanding({
      smart_routing_enabled: true,
      picker: {
        restrictToAgentNames: new Set(["claude-native-ui", "codex-native-ui"]),
        defaultAgentName: "codex-native-ui",
      },
    });
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );
    const trigger = screen.getByTestId("new-chat-landing-agent-select");
    expect(trigger).toHaveAttribute("aria-label", expect.stringContaining("Codex"));
    expect(trigger).not.toHaveAttribute("aria-label", expect.stringContaining("Smart Routing"));

    const { body } = await submitAndReadBody();
    expect(body).not.toHaveProperty("harness_override");
    expect(body).not.toHaveProperty("cost_control_mode_override");

    openPicker();
    expect(screen.queryByTestId("new-chat-landing-harness-smart-routing")).toBeNull();
    expect(row("a2")).toHaveAttribute("data-active", "true");
    expect(row("a1")).not.toHaveAttribute("data-active");
  });

  it.each([
    ["the probe is pending", "loading" as const],
    // The embed shows this after 1.5s; it carries no curation.
    ["a stalled probe's offline fallback stands in", SERVER_INFO_OFFLINE_FALLBACK],
  ])("keeps a returning user's cached picker closed while %s", (_case, pendingInfo) => {
    getCurrentUserIdMock.mockReturnValue("picker-user@example.test");
    mockClaudeModels([{ id: "opus", displayName: "Opus", isDefault: true }]);
    // An earlier, unrestricted visit cached the full roster for this user.
    const earlier = renderLanding();
    const cached = readNewChatPickerOptionsCache(getNewChatPickerCacheKey(""));
    expect(cached?.agents.map((agent) => agent.id)).toEqual(expect.arrayContaining(["a1", "a2"]));
    earlier.unmount();
    resetLandingDraft();

    // Agents and sessions have answered, but /v1/info has not: the cached
    // picker shows the remembered pick and stays closed, since the cached
    // roster could hold agents this deployment no longer offers.
    const view = renderLanding(pendingInfo);
    const trigger = screen.getByTestId("new-chat-landing-agent-select");
    expect(trigger).toHaveAttribute("aria-busy", "true");
    expect(trigger).toBeDisabled();
    openPicker();
    expect(row("a1")).toBeNull();
    expect(row("a2")).toBeNull();
    fireEvent.change(screen.getByTestId("new-chat-landing-input"), {
      target: { value: "Start on the cached pick" },
    });
    expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled();

    view.rerenderWith({
      picker: { restrictToAgentNames: new Set(["codex-native-ui"]), defaultAgentName: null },
    });
    expect(screen.getByTestId("new-chat-landing-agent-select")).toBeEnabled();
    openPicker();
    expect(row("a1")).toBeNull();
    expect(row("a2")).not.toBeNull();
    expect(screen.queryByText("Harnesses")).toBeNull();
  });
});

describe("NewChatLandingScreen composer highlight", () => {
  const ROOT = "/Users/corey/repo";
  beforeEach(() => {
    setupLandingMocks();
    setPendingInitialPromptMock.mockReset();
    authenticatedFetchMock.mockImplementation(
      async (url) =>
        ({
          ok: true,
          json: async () => (String(url) === "/v1/sessions" ? { id: "conv_new" } : {}),
        }) as Response,
    );
  });
  afterEach(() => {
    cleanup();
    localStorage.clear();
  });

  function landingAgent(harness: string) {
    mockAgents([
      testAgent("a1", `${harness}-ui`, {
        display_name: harness,
        harness,
        skills: [{ name: "team", description: "Run a team" }],
      }),
    ]);
  }
  const input = () => screen.getByTestId("new-chat-landing-input");
  const type = (value: string) => fireEvent.change(input(), { target: { value } });

  it("tints a known skill but not an unknown command", () => {
    landingAgent("claude-sdk");
    renderLanding();
    type("/team fix the bug");
    const overlay = screen.getByTestId("composer-highlight-overlay");
    expect(overlay).toHaveTextContent("/team fix the bug");
    expect(within(overlay).getByText("/team")).toHaveClass("text-brand-accent");
    expect(input()).toHaveAttribute("data-slash-command", "true");

    type("/typo fix the bug");
    expect(screen.queryByTestId("composer-highlight-overlay")).toBeNull();
    expect(input()).not.toHaveAttribute("data-slash-command");
  });

  it("marks a claude-native `!` draft as a shell command and sends it unchanged", async () => {
    landingAgent("claude-native");
    renderLanding();
    type("!git status --short");
    expect(input()).toHaveAttribute("data-shell-command", "true");
    expect(input()).toHaveAccessibleDescription("Shell command");
    expect(screen.getByTestId("composer-shell-mode-indicator")).toBeVisible();

    const submit = screen.getByTestId("new-chat-landing-submit");
    await waitFor(() => expect(submit).toBeEnabled());
    fireEvent.click(submit);
    await waitFor(() =>
      expect(setPendingInitialPromptMock).toHaveBeenCalledWith(
        "conv_new",
        expect.objectContaining({ text: "!git status --short" }),
      ),
    );
  });

  it("decides shell mode on the sanitized text but mirrors the raw draft", () => {
    landingAgent("claude-native");
    renderLanding();
    // Sanitizing drops DEL, which the claude-native check alone would keep.
    type("\x7f!echo ok");
    expect(screen.getByTestId("composer-shell-mode-indicator")).toBeVisible();
    const overlay = screen.getByTestId("composer-highlight-overlay");
    expect(overlay.textContent).toBe("\x7f!echo ok");
    expect(within(overlay).getByText("!")).toHaveClass("text-brand-accent");
  });

  it("refuses a `!` send that carries a tag, keeps the draft, then sends once it is gone", async () => {
    landingAgent("claude-native");
    useHostFilesystemMock.mockImplementation(((_hostId: string | null, path: string | null) => ({
      data: {
        entries:
          path === ROOT
            ? [
                {
                  name: "README.md",
                  path: `${ROOT}/README.md`,
                  type: "file",
                  bytes: 10,
                  modified_at: 0,
                },
              ]
            : [],
        truncated: false,
      },
      isLoading: false,
      error: null,
      isPlaceholderData: false,
    })) as unknown as typeof useHostFilesystem);
    renderLanding();
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-workspace-chip").textContent).toContain("repo"),
    );
    fireEvent.change(input(), { target: { value: "!cat @", selectionStart: 6 } });
    fireEvent.click(screen.getByTitle("Attach README.md"));
    expect(input()).toHaveValue("!cat @README.md ");
    expect(screen.getByTestId("composer-shell-mode-indicator")).toHaveTextContent(
      SHELL_MENTION_REFUSAL,
    );

    const submit = screen.getByTestId("new-chat-landing-submit");
    await waitFor(() => expect(submit).toBeEnabled());
    fireEvent.click(submit);
    expect(await screen.findByTestId("new-chat-landing-error")).toHaveTextContent(
      SHELL_MENTION_REFUSAL,
    );
    expect(input()).toHaveValue("!cat @README.md ");
    expect(setPendingInitialPromptMock).not.toHaveBeenCalled();
    expect(authenticatedFetchMock).not.toHaveBeenCalledWith("/v1/sessions", expect.anything());

    // Backspace over the token drops the tag without an edit event; the refusal goes with it.
    (input() as HTMLTextAreaElement).setSelectionRange(15, 15);
    fireEvent.keyDown(input(), { key: "Backspace" });
    expect(input()).toHaveValue("!cat  ");
    expect(screen.queryByTestId("new-chat-landing-error")).toBeNull();

    type("!cat README.md");
    expect(screen.queryByTestId("new-chat-landing-error")).toBeNull();
    fireEvent.click(submit);
    await waitFor(() =>
      expect(setPendingInitialPromptMock).toHaveBeenCalledWith(
        "conv_new",
        expect.objectContaining({ text: "!cat README.md" }),
      ),
    );
  });

  it("does not offer shell mode on a harness without native `!` input", () => {
    landingAgent("claude-sdk");
    renderLanding();
    type("!git status");
    expect(screen.queryByTestId("composer-shell-mode-indicator")).toBeNull();
    expect(screen.queryByTestId("composer-highlight-overlay")).toBeNull();
  });
});

describe("New Chat composer engine", () => {
  beforeEach(() => setupLandingMocks());
  afterEach(() => {
    cleanup();
    resetCodeMirrorComposerLoadForTests();
    vi.restoreAllMocks();
  });

  it("writes in CodeMirror and starts a chat from a typed prompt when the flag is on", async () => {
    resetCodeMirrorComposerLoadForTests(async () => CodeMirrorModule);
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    renderLanding({
      features: {
        harness_install: false,
        codex_plan_at_launch: true,
        chat_composer_codemirror: true,
      },
    });
    await waitFor(() =>
      expect(document.querySelector('[data-composer-engine="codemirror"]')).not.toBeNull(),
    );
    const editor = screen.getByTestId("new-chat-landing-input");
    act(() => insertComposerText(composerTargetOf(editor)!, "ship it"));
    expect(screen.getByTestId("new-chat-landing-submit")).toBeEnabled();
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await readCreateBody();
    await waitFor(() =>
      expect(setPendingInitialPromptMock).toHaveBeenCalledWith(
        "conv_new",
        expect.objectContaining({ text: "ship it" }),
      ),
    );
  });

  it("keeps the textarea-only mirror class off the editor once a session is tagged", async () => {
    resetCodeMirrorComposerLoadForTests(async () => CodeMirrorModule);
    mockAgents([
      testAgent("sdk1", "my-sdk-agent", { display_name: "SDK Agent", harness: "claude-sdk" }),
    ]);
    useConversationsMock.mockReturnValue({
      data: {
        pages: [
          {
            data: [{ id: "s_alpha", object: "conversation", title: "Alpha planning", labels: {} }],
          },
        ],
      },
    });
    renderLanding({
      features: {
        harness_install: false,
        codex_plan_at_launch: true,
        chat_composer_codemirror: true,
      },
    });
    await waitFor(() =>
      expect(document.querySelector('[data-composer-engine="codemirror"]')).not.toBeNull(),
    );
    const editor = screen.getByTestId("new-chat-landing-input");

    act(() => insertComposerText(composerTargetOf(editor)!, "@"));
    fireEvent.click(screen.getByTestId("session-mention-category-sessions"));
    fireEvent.click(screen.getByTitle("Tag session Alpha planning"));

    expect(composerTargetOf(editor)?.value).toBe("@Alpha planning ");
    expect(editor).not.toHaveClass("text-transparent");
  });

  const commandMarks = () =>
    Array.from(document.querySelectorAll('[data-testid="composer-command-token"]'), (mark) => [
      mark.textContent,
      mark.className,
    ]);
  async function typeInEditor(harness: string, value: string) {
    resetCodeMirrorComposerLoadForTests(async () => CodeMirrorModule);
    mockAgents([
      testAgent("a1", `${harness}-ui`, {
        display_name: harness,
        harness,
        skills: [{ name: "team", description: "Run a team" }],
      }),
    ]);
    renderLanding({
      features: {
        harness_install: false,
        codex_plan_at_launch: true,
        chat_composer_codemirror: true,
      },
    });
    await waitFor(() =>
      expect(document.querySelector('[data-composer-engine="codemirror"]')).not.toBeNull(),
    );
    const editor = screen.getByTestId("new-chat-landing-input");
    act(() => insertComposerText(composerTargetOf(editor)!, value));
    return editor;
  }

  it("tints a known skill in CodeMirror but not an unknown command", async () => {
    const editor = await typeInEditor("claude-sdk", "/team fix the bug");
    expect(commandMarks()).toEqual([["/team", COMMAND_TOKEN_CLASS]]);
    expect(editor).toHaveAttribute("data-slash-command", "true");

    act(() => insertComposerText(composerTargetOf(editor)!, "/typo", 0, 5));
    expect(commandMarks()).toEqual([]);
    expect(editor).not.toHaveAttribute("data-slash-command");
  });

  it("tints a claude-native `!` in CodeMirror, even with its command right after it, and sends it unchanged", async () => {
    authenticatedFetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ id: "conv_new" }),
    } as unknown as Response);
    const editor = await typeInEditor("claude-native", "!pwd");
    expect(commandMarks()).toEqual([["!", COMMAND_TOKEN_CLASS]]);
    expect(editor).toHaveAttribute("data-shell-command", "true");
    expect(editor).toHaveAccessibleDescription("Shell command");

    const submit = screen.getByTestId("new-chat-landing-submit");
    await waitFor(() => expect(submit).toBeEnabled());
    fireEvent.click(submit);
    await waitFor(() =>
      expect(setPendingInitialPromptMock).toHaveBeenCalledWith(
        "conv_new",
        expect.objectContaining({ text: "!pwd" }),
      ),
    );
  });

  it("keeps the textarea when the flag is off", () => {
    renderLanding();
    expect(screen.getByTestId("new-chat-landing-input").tagName).toBe("TEXTAREA");
    expect(document.querySelector('[data-composer-engine="codemirror"]')).toBeNull();
    expect(codeMirrorComposerLoad().status).toBe("idle");
  });
});

describe("starter card project mode", () => {
  const CARD = /^Codebase migration/;
  const CUSTOM = /^Custom/;
  const NEW_FOLDER = "~/omnigent-projects/codebase-migration";
  // The host expands `~`, so a created folder comes back as an absolute path.
  const hostPath = (path: string) => path.replace(/^~/, "/home/user");
  const CREATED: Project = { id: "proj_1", name: "Codebase migration" };
  const createDirectory = vi.fn();

  // The cards load lazily; loading them once up front keeps each test's wait short.
  beforeAll(async () => {
    await import("./newSessionHome/FactoryHomeIdeas");
  });
  beforeEach(() => {
    setupLandingMocks();
    factoryProject.create.mockReset();
    factoryProject.enableFactory.mockReset();
    factoryProject.queueSetup.mockReset();
    createDirectory
      .mockReset()
      .mockImplementation(async ({ path }: { path: string }) => hostPath(path));
    vi.mocked(useCreateHostDirectory).mockReturnValue({
      mutateAsync: createDirectory,
      isPending: false,
    } as unknown as ReturnType<typeof useCreateHostDirectory>);
  });
  afterEach(() => {
    cleanup();
    localStorage.clear();
    vi.restoreAllMocks();
  });

  async function chooseCard(): Promise<string> {
    renderLanding(FACTORY_IDEAS_INFO);
    fireEvent.click(await screen.findByRole("button", { name: CARD }));
    return (screen.getByTestId("new-chat-landing-input") as HTMLTextAreaElement).value;
  }

  it("names the project for the card and offers Create project", async () => {
    const prompt = await chooseCard();
    expect(prompt).toMatch(/^Build a factory that migrates a codebase/);
    expect(screen.getByTestId("home-project-name")).toHaveTextContent("Codebase migration");
    expect(screen.getByTestId("home-project-folder")).toHaveTextContent(
      "codebase-migration (new folder)",
    );
    expect(screen.getByTestId("new-chat-landing-submit")).toHaveAccessibleName("Create project");
    expect(screen.getByTestId("home-project-note")).toHaveTextContent(
      "Creates the Factory project “Codebase migration” on this machine and sends this to its Lead. Nothing runs until you agree to the Lead’s plan.",
    );
    expect(screen.getByRole("button", { name: CARD })).toHaveTextContent("In the composer");
    expect(screen.queryByTestId("new-chat-landing-attach-icon")).toBeNull();
    expect(screen.queryByTestId("new-chat-landing-workspace-chip")).toBeNull();
  });

  it("renames on Enter and keeps the name on Escape", async () => {
    await chooseCard();
    fireEvent.click(screen.getByTestId("home-project-name"));
    fireEvent.change(screen.getByTestId("home-project-name-input"), {
      target: { value: "Payments migration" },
    });
    fireEvent.keyDown(screen.getByTestId("home-project-name-input"), { key: "Enter" });
    expect(screen.getByTestId("home-project-name")).toHaveTextContent("Payments migration");
    expect(screen.getByTestId("home-project-name")).toHaveFocus();
    expect(screen.getByTestId("home-project-folder")).toHaveTextContent(
      "payments-migration (new folder)",
    );
    expect(screen.getByTestId("home-project-note")).toHaveTextContent("“Payments migration”");

    fireEvent.click(screen.getByTestId("home-project-name"));
    fireEvent.change(screen.getByTestId("home-project-name-input"), {
      target: { value: "Discarded" },
    });
    fireEvent.keyDown(screen.getByTestId("home-project-name-input"), { key: "Escape" });
    expect(screen.queryByTestId("home-project-name-input")).toBeNull();
    expect(screen.getByTestId("home-project-name")).toHaveTextContent("Payments migration");
    expect(screen.getByTestId("home-project-name")).toHaveFocus();
  });

  it("leaves project mode on ✕ and keeps the prompt", async () => {
    const prompt = await chooseCard();
    screen.getByTestId("home-project-close").focus();
    fireEvent.click(screen.getByTestId("home-project-close"));
    expect(screen.getByTestId("new-chat-landing-input")).toHaveFocus();
    expect(screen.queryByTestId("home-project-name")).toBeNull();
    expect(screen.queryByTestId("home-project-note")).toBeNull();
    expect(screen.getByTestId("new-chat-landing-input")).toHaveValue(prompt);
    expect(screen.getByTestId("new-chat-landing-submit")).toHaveAccessibleName("Start session");
    expect(screen.getByTestId("new-chat-landing-workspace-chip")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: CARD })).not.toHaveTextContent("In the composer");
  });

  it("swaps a mode that skips approval for automatic review and says so", async () => {
    renderLanding({ ...FACTORY_IDEAS_INFO, factory_project_permission_modes: true });
    pickPermissionOption("bypassPermissions");
    fireEvent.click(await screen.findByRole("button", { name: CARD }));
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-permission-chip")).toHaveAccessibleName(
        "Permission mode: Auto",
      ),
    );
    expect(screen.getByTestId("home-project-note")).toHaveTextContent(
      "Projects don’t skip approvals, so it uses Auto instead of Bypass permissions.",
    );
    // Another card keeps the swap, and its explanation.
    fireEvent.click(screen.getByRole("button", { name: /^Feature development/ }));
    expect(screen.getByTestId("home-project-name")).toHaveTextContent("Feature development");
    expect(screen.getByTestId("home-project-note")).toHaveTextContent(
      "Projects don’t skip approvals, so it uses Auto instead of Bypass permissions.",
    );
    openPermissions();
    const bypass = screen.getByTestId("new-chat-landing-permission-option-bypassPermissions");
    expect(bypass).toHaveAttribute("data-disabled");
    expect(bypass).toHaveTextContent(
      "Not available in Factory projects, which don’t skip approvals",
    );
    fireEvent.click(screen.getByTestId("new-chat-landing-permission-option-acceptEdits"));
    expect(screen.getByTestId("home-project-note")).not.toHaveTextContent("instead of");
  });

  const MODES_INFO: Partial<ServerInfo> = {
    ...FACTORY_IDEAS_INFO,
    factory_project_permission_modes: true,
  };

  async function chooseCardOverBypass() {
    const rendered = renderLanding(MODES_INFO);
    pickPermissionOption("bypassPermissions");
    fireEvent.click(await screen.findByRole("button", { name: CARD }));
    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-permission-chip")).toHaveAccessibleName(
        "Permission mode: Auto",
      ),
    );
    return rendered;
  }

  it("keeps the saved mode for ordinary sessions while it uses Auto", async () => {
    await chooseCardOverBypass();
    expect(
      JSON.parse(localStorage.getItem(HARNESS_OPTIONS_KEY) ?? "{}")["claude-native"],
    ).toMatchObject({ mode: "bypassPermissions" });
  });

  it("puts the replaced mode back on ✕", async () => {
    await chooseCardOverBypass();
    fireEvent.click(screen.getByTestId("home-project-close"));
    expect(screen.getByTestId("new-chat-landing-permission-chip")).toHaveAccessibleName(
      "Permission mode: Bypass permissions",
    );
  });

  it.each(["factory", "factory_home_ideas"])(
    "puts the replaced mode back when %s turns off, and swaps it again once it's on",
    async (flag) => {
      const { rerenderWith } = await chooseCardOverBypass();
      rerenderWith({ ...MODES_INFO, features: { ...MODES_INFO.features, [flag]: false } });
      await waitFor(() => expect(screen.queryByTestId("home-project-name")).toBeNull());
      const chip = screen.getByTestId("new-chat-landing-permission-chip");
      expect(chip).toHaveAccessibleName("Permission mode: Bypass permissions");

      rerenderWith(MODES_INFO);
      await waitFor(() => expect(chip).toHaveAccessibleName("Permission mode: Auto"));
      expect(screen.getByTestId("home-project-note")).toHaveTextContent(
        "Projects don’t skip approvals, so it uses Auto instead of Bypass permissions.",
      );
    },
  );

  it("creates the project with the composer's settings, then briefs and opens its Lead", async () => {
    let finish: (created: unknown) => void = () => {};
    factoryProject.create.mockImplementation(
      (_input, steps: { onProgress?: (step: string) => void }) => {
        steps.onProgress?.("creating-project");
        steps.onProgress?.("starting-lead");
        return new Promise((resolve) => {
          finish = resolve;
        });
      },
    );
    renderLanding({ ...FACTORY_IDEAS_INFO, factory_project_permission_modes: true });
    pickPermissionOption("acceptEdits");
    fireEvent.click(await screen.findByRole("button", { name: CARD }));
    const prompt = (screen.getByTestId("new-chat-landing-input") as HTMLTextAreaElement).value;
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-submit")).toHaveAccessibleName("Starting Lead…"),
    );
    expect(createDirectory).toHaveBeenCalledWith({ hostId: "host_1", path: NEW_FOLDER });
    expect(factoryProject.create).toHaveBeenCalledWith(
      {
        name: "Codebase migration",
        config: { host_id: "host_1", workspace: hostPath(NEW_FOLDER) },
        launch: expect.objectContaining({
          agentId: "a1",
          harness: "claude-native",
          permissionMode: "acceptEdits",
        }),
      },
      expect.objectContaining({ isCurrent: expect.any(Function) }),
    );
    // Mode and harness reach the helper only as launch settings, where it checks them.
    const [{ config }] = factoryProject.create.mock.calls[0];
    expect(config).not.toHaveProperty("permission_mode");
    expect(config).not.toHaveProperty("harness");
    await act(async () => finish({ project: CREATED, factory: true, leadSessionId: "lead_1" }));
    expect(factoryProject.queueSetup).toHaveBeenCalledWith("proj_1", {
      leadSessionId: "lead_1",
      brief: prompt,
    });
    await waitFor(() =>
      expect(screen.getByTestId("landing-location")).toHaveTextContent(
        projectLeadHomePath("Codebase migration", "proj_1"),
      ),
    );
    // No flash of the ordinary composer before the Lead's page replaces it.
    expect(screen.getByTestId("new-chat-landing-submit")).toHaveAccessibleName("Starting Lead…");
  });

  it("briefs the Lead with tags as a session gets them, and refuses files a new folder lacks", async () => {
    useConversationsMock.mockReturnValue({
      data: {
        pages: [
          {
            data: [{ id: "s_alpha", object: "conversation", title: "Alpha planning", labels: {} }],
          },
        ],
      },
    });
    useHostFilesystemMock.mockImplementation(((_hostId: string | null, path: string | null) => ({
      data: {
        entries:
          path === "/Users/corey/repo"
            ? [
                {
                  name: "README.md",
                  path: "/Users/corey/repo/README.md",
                  type: "file",
                  bytes: 10,
                  modified_at: 0,
                },
              ]
            : [],
        truncated: false,
      },
      isLoading: false,
      error: null,
      isPlaceholderData: false,
    })) as unknown as typeof useHostFilesystem);
    factoryProject.create.mockResolvedValue({
      project: CREATED,
      factory: true,
      leadSessionId: "lead_1",
    });
    await chooseCard();
    const input = screen.getByTestId("new-chat-landing-input");
    fireEvent.change(input, { target: { value: "@", selectionStart: 1 } });
    fireEvent.click(screen.getByTestId("session-mention-category-sessions"));
    fireEvent.click(screen.getByTitle("Tag session Alpha planning"));
    const sessionTagged = "@Alpha planning @";
    fireEvent.change(input, {
      target: { value: sessionTagged, selectionStart: sessionTagged.length },
    });
    fireEvent.click(screen.getByTitle("Attach README.md"));
    const draft = "@Alpha planning @README.md continue it";
    fireEvent.change(input, { target: { value: draft, selectionStart: draft.length } });

    const submit = screen.getByTestId("new-chat-landing-submit");
    expect(submit).toBeDisabled();
    fireEvent.pointerDown(submit.parentElement!, { pointerType: "mouse", button: 0 });
    expect(await screen.findByTestId("new-chat-landing-submit-error-tooltip")).toHaveTextContent(
      "A new project folder doesn’t have the files you tagged. Remove the file tags, or use the current folder.",
    );

    fireEvent.pointerDown(screen.getByTestId("home-project-folder"), { button: 0 });
    fireEvent.click(screen.getByTestId("home-project-folder-current"));
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await waitFor(() => expect(factoryProject.queueSetup).toHaveBeenCalledTimes(1));
    expect(factoryProject.queueSetup.mock.calls[0][1].brief).toMatch(
      /^\[Session: "Alpha planning" id=s_alpha subagent=no\] \[Attached: README\.md\] continue it\n\n\[Tagged sessions:/,
    );
  });

  it("creates no project when the page closes while its folder is made", async () => {
    let finishFolder: () => void = () => {};
    createDirectory.mockImplementation(
      ({ path }: { path: string }) =>
        new Promise((resolve) => {
          finishFolder = () => resolve(hostPath(path));
        }),
    );
    await chooseCard();
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await waitFor(() => expect(createDirectory).toHaveBeenCalledTimes(1));
    cleanup();
    await act(async () => finishFolder());
    expect(factoryProject.create).not.toHaveBeenCalled();
  });

  it("leaves the mode out on a server that can't save one for a project", async () => {
    factoryProject.create.mockResolvedValue(null);
    renderLanding(FACTORY_IDEAS_INFO);
    pickPermissionOption("acceptEdits");
    fireEvent.click(await screen.findByRole("button", { name: CARD }));
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await waitFor(() => expect(factoryProject.create).toHaveBeenCalledTimes(1));
    expect(factoryProject.create.mock.calls[0][0].launch).not.toHaveProperty("permissionMode");
  });

  it("refuses an agent whose Lead can't start before creating anything", async () => {
    mockAgents([testAgent("a_pi", "pi-native-ui", { display_name: "Pi", harness: "pi-native" })]);
    const prompt = await chooseCard();
    expect(screen.getByTestId("home-project-lead-issue")).toHaveTextContent(
      "A project’s Lead can’t run on Pi yet. Choose a Claude or Codex agent.",
    );
    expect(screen.queryByTestId("home-project-note")).toBeNull();
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await act(async () => {});
    expect(factoryProject.create).not.toHaveBeenCalled();
    expect(createDirectory).not.toHaveBeenCalled();
    expect(screen.getByTestId("new-chat-landing-input")).toHaveValue(prompt);
  });

  it("waits for the server's role modes, then starts a Lead on a harness it declares one for", async () => {
    mockAgents([testAgent("a_pi", "pi-native-ui", { display_name: "Pi", harness: "pi-native" })]);
    let answerCatalog: () => void = () => {};
    authenticatedFetchMock.mockImplementation(((input: RequestInfo | URL) => {
      if (String(input) !== "/v1/harnesses") return undefined;
      return new Promise((resolve) => {
        answerCatalog = () =>
          resolve(
            new Response(
              JSON.stringify({
                object: "list",
                data: [],
                factory_role_modes: { "pi-native": "ask" },
              }),
            ),
          );
      });
    }) as unknown as typeof authenticatedFetch);
    factoryProject.create.mockResolvedValue(null);
    await chooseCard();
    // No refusal while the catalog loads, and Create waits for it.
    expect(screen.queryByTestId("home-project-lead-issue")).toBeNull();
    const submit = screen.getByTestId("new-chat-landing-submit");
    expect(submit).toBeDisabled();
    fireEvent.pointerDown(submit.parentElement!, { pointerType: "mouse", button: 0 });
    expect(await screen.findByTestId("new-chat-landing-submit-error-tooltip")).toHaveTextContent(
      "Loading session configuration…",
    );

    await act(async () => answerCatalog());
    await waitFor(() => expect(submit).toBeEnabled());
    expect(screen.queryByTestId("home-project-lead-issue")).toBeNull();
    fireEvent.click(submit);
    await waitFor(() => expect(factoryProject.create).toHaveBeenCalledTimes(1));
    expect(factoryProject.create.mock.calls[0][0].launch).toMatchObject({
      agentId: "a_pi",
      harness: "pi-native",
    });
  });

  it("updates the Lead's reason as the agent and mode change", async () => {
    mockAgents([
      testAgent("a1", "claude-native-ui", {
        display_name: "Claude Code",
        harness: "claude-native",
      }),
      testAgent("a_pi", "pi-native-ui", { display_name: "Pi", harness: "pi-native" }),
      testAgent("a_cursor", "cursor-native-ui", {
        display_name: "Cursor",
        harness: "cursor-native",
      }),
    ]);
    renderLanding({ ...FACTORY_IDEAS_INFO, factory_project_permission_modes: true });
    fireEvent.click(await screen.findByRole("button", { name: CARD }));
    expect(screen.queryByTestId("home-project-lead-issue")).toBeNull();

    selectUnconfiguredAgent("a_pi");
    expect(screen.getByTestId("home-project-lead-issue")).toHaveTextContent("run on Pi");
    selectUnconfiguredAgent("a_cursor");
    expect(screen.getByTestId("home-project-lead-issue")).toHaveTextContent(
      "A project’s Lead on Cursor needs the Ask, Plan, or Auto-review permission mode.",
    );
    pickPermissionOption("ask");
    expect(screen.queryByTestId("home-project-lead-issue")).toBeNull();
    expect(screen.getByTestId("home-project-note")).toHaveTextContent(
      "Creates the Factory project",
    );
  });

  it("shows a failed create with Try again and keeps the prompt", async () => {
    factoryProject.create
      .mockRejectedValueOnce(new Error("Server unavailable"))
      .mockResolvedValueOnce({ project: CREATED, factory: true, leadSessionId: "lead_1" });
    const prompt = await chooseCard();
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    const error = await screen.findByTestId("home-project-error");
    // The link is the only "Try again".
    expect(error.textContent).toBe("The project couldn’t be created.Try again");
    expect(screen.getByTestId("new-chat-landing-input")).toHaveValue(prompt);
    fireEvent.click(screen.getByTestId("home-project-retry"));
    await waitFor(() => expect(factoryProject.queueSetup).toHaveBeenCalledTimes(1));
    expect(factoryProject.create).toHaveBeenCalledTimes(2);
    // The retry reuses the folder the first attempt made.
    expect(createDirectory).toHaveBeenCalledTimes(1);
  });

  it("points a folder it can't make to the folder menu", async () => {
    createDirectory.mockRejectedValueOnce(new Error("parent is a file"));
    await chooseCard();
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    const error = await screen.findByTestId("home-project-error");
    expect(error.textContent).toBe("That folder can’t be created. Choose another folder.Try again");
    expect(factoryProject.create).not.toHaveBeenCalled();
  });

  it("keeps a saved project's card and ✕ until its setup is retried", async () => {
    factoryProject.create.mockRejectedValueOnce(
      new FactorySetupError(CREATED, new Error("Server unavailable")),
    );
    factoryProject.enableFactory.mockResolvedValueOnce({
      project: CREATED,
      factory: true,
      leadSessionId: "lead_1",
    });
    await chooseCard();
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

    await screen.findByTestId("home-project-retry");
    expect(screen.getByRole("button", { name: CARD })).toBeDisabled();
    expect(screen.getByRole("button", { name: CUSTOM })).toBeDisabled();
    expect(screen.getByTestId("home-project-close")).toBeDisabled();
    // The retry uses the settings the project was saved with, so they can't change.
    expect(screen.getByTestId("new-chat-landing-permission-chip")).toBeDisabled();
    expect(screen.getByTestId("new-chat-landing-agent-select")).toBeDisabled();
    fireEvent.click(screen.getByTestId("home-project-retry"));
    await waitFor(() => expect(factoryProject.queueSetup).toHaveBeenCalledTimes(1));
    expect(factoryProject.enableFactory).toHaveBeenCalledWith(CREATED, expect.anything());
    expect(factoryProject.create).toHaveBeenCalledTimes(1);
  });

  it("offers no cards to a viewer whose Factory is off", async () => {
    const { rerenderWith } = renderLanding(FACTORY_IDEAS_INFO);
    await screen.findByRole("button", { name: CARD });
    // The server offers Factory, but this viewer's flag is off.
    rerenderWith({
      ...FACTORY_IDEAS_INFO,
      features: { ...FACTORY_IDEAS_INFO.features, factory: false },
    });
    await waitFor(() => expect(screen.queryByRole("button", { name: CARD })).toBeNull());
  });

  it("keeps a project created as Factory turns off, and sets it up once Factory is back", async () => {
    let finish: (created: unknown) => void = () => {};
    factoryProject.create.mockImplementation(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    factoryProject.enableFactory.mockResolvedValueOnce({
      project: CREATED,
      factory: true,
      leadSessionId: "lead_1",
    });
    const { rerenderWith } = renderLanding(FACTORY_IDEAS_INFO);
    fireEvent.click(await screen.findByRole("button", { name: CARD }));
    const prompt = (screen.getByTestId("new-chat-landing-input") as HTMLTextAreaElement).value;
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await waitFor(() => expect(factoryProject.create).toHaveBeenCalledTimes(1));

    // Factory turns off for this viewer mid-create, so the helper saves a plain project.
    rerenderWith({
      ...FACTORY_IDEAS_INFO,
      features: { ...FACTORY_IDEAS_INFO.features, factory: false },
    });
    expect(screen.getByTestId("new-chat-landing-submit")).toHaveAccessibleName("Creating project…");
    await act(async () => finish({ project: CREATED, factory: false }));
    const factoryOff =
      "The project was created, but Factory was off so no lead session was started.";
    expect(screen.getByTestId("home-project-error").textContent).toBe(factoryOff);
    // No Factory work while it's off: no retry, and the saved settings stay locked.
    expect(screen.queryByTestId("home-project-retry")).toBeNull();
    expect(screen.getByTestId("home-project-close")).toBeDisabled();
    expect(screen.getByTestId("new-chat-landing-agent-select")).toBeDisabled();
    expect(screen.queryByRole("button", { name: CARD })).toBeNull();
    fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
    await act(async () => {});
    expect(factoryProject.enableFactory).not.toHaveBeenCalled();
    expect(factoryProject.queueSetup).not.toHaveBeenCalled();
    expect(screen.getByTestId("new-chat-landing-input")).toHaveValue(prompt);
    const leadPath = projectLeadHomePath("Codebase migration", "proj_1");
    expect(screen.getByTestId("landing-location")).not.toHaveTextContent(leadPath);

    // Back on, Try again only sets up Factory for the saved project, then briefs its Lead.
    rerenderWith(FACTORY_IDEAS_INFO);
    const retry = await screen.findByTestId("home-project-retry");
    expect(screen.getByTestId("home-project-error")).toHaveTextContent(factoryOff);
    fireEvent.click(retry);
    await waitFor(() =>
      expect(factoryProject.queueSetup).toHaveBeenCalledWith("proj_1", {
        leadSessionId: "lead_1",
        brief: prompt,
      }),
    );
    expect(factoryProject.enableFactory).toHaveBeenCalledWith(CREATED, expect.anything());
    expect(factoryProject.create).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(screen.getByTestId("landing-location")).toHaveTextContent(leadPath));
  });

  describe("Custom", () => {
    const input = () => screen.getByTestId("new-chat-landing-input");
    const name = () => screen.getByTestId("home-project-name");
    const listProjects = (data: Project[] | undefined) =>
      useProjectsMock.mockReturnValue(
        data ? { ...SUCCESS_QUERY_STATE, data } : { ...PENDING_QUERY_STATE, data: undefined },
      );

    it("names the project My project and clears a card's prompt", async () => {
      await chooseCard();
      fireEvent.click(screen.getByRole("button", { name: CUSTOM }));
      expect(input()).toHaveValue("");
      expect(input()).toHaveAttribute("placeholder", "Describe what your factory should do…");
      expect(name()).toHaveTextContent(/^My project$/);
      expect(screen.getByTestId("home-project-folder")).toHaveTextContent(
        "my-project (new folder)",
      );
      expect(screen.getByTestId("new-chat-landing-submit")).toHaveAccessibleName("Create project");
      expect(screen.getByRole("button", { name: CUSTOM })).toHaveTextContent("In the composer");
      expect(screen.getByRole("button", { name: CARD })).not.toHaveTextContent("In the composer");
    });

    it("keeps text the person wrote with its tags, an edited card prompt included", async () => {
      useConversationsMock.mockReturnValue({
        data: {
          pages: [
            {
              data: [
                { id: "s_alpha", object: "conversation", title: "Alpha planning", labels: {} },
              ],
            },
          ],
        },
      });
      factoryProject.create.mockResolvedValue({
        project: { id: "proj_1", name: "My project" },
        factory: true,
        leadSessionId: "lead_1",
      });
      const prompt = await chooseCard();
      const tagging = `${prompt} @`;
      fireEvent.change(input(), { target: { value: tagging, selectionStart: tagging.length } });
      fireEvent.click(screen.getByTestId("session-mention-category-sessions"));
      fireEvent.click(screen.getByTitle("Tag session Alpha planning"));
      const edited = `${prompt} @Alpha planning first`;
      fireEvent.change(input(), { target: { value: edited, selectionStart: edited.length } });
      fireEvent.click(screen.getByRole("button", { name: CUSTOM }));
      expect(input()).toHaveValue(edited);
      expect(name()).toHaveTextContent(/^My project$/);

      fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
      await waitFor(() => expect(factoryProject.queueSetup).toHaveBeenCalledTimes(1));
      expect(factoryProject.queueSetup.mock.calls[0][1].brief).toContain(
        `${prompt} [Session: "Alpha planning" id=s_alpha subagent=no] first`,
      );
    });

    it("skips a name a saved project has, one listed after Custom is chosen included", async () => {
      listProjects(undefined);
      const { rerenderWith } = renderLanding(FACTORY_IDEAS_INFO);
      fireEvent.click(await screen.findByRole("button", { name: CUSTOM }));
      expect(name()).toHaveTextContent(/^My project$/);
      listProjects([
        { id: "proj_a", name: "My project" },
        { id: "proj_b", name: "My project 2" },
      ]);
      rerenderWith(FACTORY_IDEAS_INFO);
      expect(name()).toHaveTextContent(/^My project 3$/);
      expect(screen.getByTestId("home-project-folder")).toHaveTextContent(
        "my-project-3 (new folder)",
      );
    });

    it("keeps a name the person chose when the projects load", async () => {
      listProjects(undefined);
      const { rerenderWith } = renderLanding(FACTORY_IDEAS_INFO);
      fireEvent.click(await screen.findByRole("button", { name: CUSTOM }));
      fireEvent.click(name());
      fireEvent.change(screen.getByTestId("home-project-name-input"), {
        target: { value: "Support desk" },
      });
      fireEvent.keyDown(screen.getByTestId("home-project-name-input"), { key: "Enter" });
      listProjects([{ id: "proj_a", name: "My project" }]);
      rerenderWith(FACTORY_IDEAS_INFO);
      expect(name()).toHaveTextContent(/^Support desk$/);
    });

    it.each(["Enter", "blur"] as const)(
      "keeps skipping a taken name when the projects load with the name editor open, closed by %s",
      async (close) => {
        listProjects(undefined);
        const { rerenderWith } = renderLanding(FACTORY_IDEAS_INFO);
        fireEvent.click(await screen.findByRole("button", { name: CUSTOM }));
        fireEvent.click(name());
        listProjects([{ id: "proj_a", name: "My project" }]);
        rerenderWith(FACTORY_IDEAS_INFO);
        const editor = screen.getByTestId("home-project-name-input");
        if (close === "Enter") fireEvent.keyDown(editor, { key: "Enter" });
        else fireEvent.blur(editor);
        expect(name()).toHaveTextContent(/^My project 2$/);
      },
    );

    it("keeps the name a project was saved with while its setup waits for a retry", async () => {
      const saved = { id: "proj_1", name: "My project" };
      factoryProject.create.mockRejectedValueOnce(
        new FactorySetupError(saved, new Error("Server unavailable")),
      );
      const { rerenderWith } = renderLanding(FACTORY_IDEAS_INFO);
      fireEvent.click(await screen.findByRole("button", { name: CUSTOM }));
      fireEvent.change(input(), { target: { value: "Triage our support inbox." } });
      fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
      await screen.findByTestId("home-project-retry");
      // The list now has the saved project itself, which mustn't rename it.
      listProjects([saved]);
      rerenderWith(FACTORY_IDEAS_INFO);
      expect(name()).toHaveTextContent(/^My project$/);
    });

    it("creates the project and briefs its Lead with the typed description", async () => {
      factoryProject.create.mockResolvedValue({
        project: { id: "proj_1", name: "My project" },
        factory: true,
        leadSessionId: "lead_1",
      });
      renderLanding(FACTORY_IDEAS_INFO);
      fireEvent.click(await screen.findByRole("button", { name: CUSTOM }));
      expect(screen.getByTestId("new-chat-landing-submit")).toBeDisabled();
      const description = "Build a factory that triages our support inbox every morning.";
      fireEvent.change(input(), { target: { value: description } });
      fireEvent.click(screen.getByTestId("new-chat-landing-submit"));

      await waitFor(() => expect(factoryProject.queueSetup).toHaveBeenCalledTimes(1));
      expect(createDirectory).toHaveBeenCalledWith({
        hostId: "host_1",
        path: "~/omnigent-projects/my-project",
      });
      expect(factoryProject.create).toHaveBeenCalledWith(
        expect.objectContaining({
          name: "My project",
          config: { host_id: "host_1", workspace: "/home/user/omnigent-projects/my-project" },
        }),
        expect.anything(),
      );
      expect(factoryProject.queueSetup).toHaveBeenCalledWith("proj_1", {
        leadSessionId: "lead_1",
        brief: description,
      });
      await waitFor(() =>
        expect(screen.getByTestId("landing-location")).toHaveTextContent(
          projectLeadHomePath("My project", "proj_1"),
        ),
      );
    });
  });

  describe("in a sandbox", () => {
    const STANDARD = {
      id: "standard",
      name: "Standard",
      description: "",
      provider: "agent_sandbox",
      revision: "revision-1",
    };
    const LARGE = { ...STANDARD, id: "large", name: "Large workspace" };
    const SANDBOX_INFO: Partial<ServerInfo> = {
      ...FACTORY_IDEAS_INFO,
      features: { ...FACTORY_IDEAS_INFO.features, sandbox_profiles: true },
      managed_sandboxes_enabled: true,
      sandbox_provider: "agent_sandbox",
      sandbox_providers: ["agent_sandbox"],
    };

    function chooseSandbox() {
      renderLanding(SANDBOX_INFO);
      fireEvent.pointerDown(screen.getByTestId("new-chat-landing-host-chip"), { button: 0 });
      fireEvent.click(screen.getByTestId("new-chat-landing-sandbox-option"));
    }

    it("creates the project on the provider's default profile, not the composer's pick", async () => {
      vi.mocked(fetchSandboxProfiles).mockResolvedValue({
        profiles: [STANDARD, LARGE],
        managed_providers: ["agent_sandbox"],
        default_profile_ids: { agent_sandbox: "standard" },
        next_cursor: null,
      });
      factoryProject.create.mockResolvedValueOnce({
        project: CREATED,
        factory: true,
        leadSessionId: "lead_1",
      });
      chooseSandbox();
      fireEvent.click(await screen.findByRole("button", { name: "Sandbox profile: Standard" }));
      fireEvent.click(screen.getByText("Large workspace"));
      await screen.findByRole("button", { name: "Sandbox profile: Large workspace" });
      fireEvent.click(await screen.findByRole("button", { name: CARD }));

      // The project's sandboxes use the default, which the user can't change, so no picker shows.
      expect(await screen.findByTestId("home-project-note")).toHaveTextContent(
        "Projects use the sandbox provider’s default profile.",
      );
      expect(screen.queryByRole("button", { name: /Sandbox profile:/ })).toBeNull();
      fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
      await waitFor(() => expect(factoryProject.queueSetup).toHaveBeenCalledTimes(1));
      expect(factoryProject.create).toHaveBeenCalledWith(
        expect.objectContaining({
          config: { host_id: SANDBOX_HOST_CHOICE, sandbox_provider: "agent_sandbox" },
        }),
        expect.anything(),
      );
    });

    it("brings back the composer's profile pick after ✕", async () => {
      vi.mocked(fetchSandboxProfiles).mockResolvedValue({
        profiles: [STANDARD, LARGE],
        managed_providers: ["agent_sandbox"],
        default_profile_ids: { agent_sandbox: "standard" },
        next_cursor: null,
      });
      chooseSandbox();
      fireEvent.click(await screen.findByRole("button", { name: "Sandbox profile: Standard" }));
      fireEvent.click(screen.getByText("Large workspace"));
      await screen.findByRole("button", { name: "Sandbox profile: Large workspace" });
      fireEvent.click(await screen.findByRole("button", { name: CARD }));
      await screen.findByTestId("home-project-note");
      expect(screen.queryByRole("button", { name: /Sandbox profile:/ })).toBeNull();

      fireEvent.click(screen.getByTestId("home-project-close"));
      expect(
        await screen.findByRole("button", { name: "Sandbox profile: Large workspace" }),
      ).toBeEnabled();
    });

    // A default the provider no longer lists, which its by-id lookup doesn't find, counts as none.
    it.each([
      ["without a default profile", undefined],
      ["whose default profile it no longer lists", "retired"],
    ])("refuses a provider %s before creating anything", async (_case, defaultId) => {
      vi.mocked(fetchSandboxProfiles).mockImplementation(async (_provider, options) => ({
        profiles: options?.profileId ? [] : [STANDARD, LARGE],
        managed_providers: ["agent_sandbox"],
        ...(defaultId ? { default_profile_ids: { agent_sandbox: defaultId } } : {}),
        next_cursor: null,
      }));
      chooseSandbox();
      fireEvent.click(await screen.findByRole("button", { name: CARD }));
      const prompt = (screen.getByTestId("new-chat-landing-input") as HTMLTextAreaElement).value;

      expect(await screen.findByTestId("home-project-lead-issue")).toHaveTextContent(
        "A project’s sandboxes use the provider’s default profile, and this provider has none. Choose another sandbox provider or a host.",
      );
      expect(screen.queryByRole("button", { name: /Sandbox profile:/ })).toBeNull();
      expect(screen.queryByTestId("home-project-note")).toBeNull();
      fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
      await act(async () => {});
      expect(factoryProject.create).not.toHaveBeenCalled();
      expect(screen.getByTestId("new-chat-landing-input")).toHaveValue(prompt);
    });
  });
});
