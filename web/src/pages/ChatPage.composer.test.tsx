import { renderWithQueryClient as render } from "@/test/renderWithQueryClient";
import type { Comment } from "@/hooks/useComments";
import { LEVEL_OWNER } from "@/lib/permissionsApi";
import { COMMAND_TOKEN_CLASS } from "@/components/composer/commandToken";
import { formatLocalReviewComments } from "@/lib/localReviewComments";
import {
  clearLocalReviewContexts,
  requestLocalReviewContext,
  updateLocalReviewContext,
} from "@/lib/localReviewContext";
import { create } from "zustand";
import {
  COMPOSER_SUGGESTION_TEXT_CLASS,
  SHELL_MENTION_REFUSAL,
  SHELL_OWNER_REFUSAL,
  SHELL_QUOTE_REFUSAL,
  SHELL_REVIEW_COMMENT_REFUSAL,
} from "@/components/composer/composerHighlight";
import { SHIFT_KEY } from "@/components/KeyboardShortcut";
import type { SkillSummary, SkillsStatus } from "@/lib/types";

import type * as UseWorkspaceChangedFilesModule from "@/hooks/useWorkspaceChangedFiles";
import type * as ComposerSectionSettingsModule from "@/components/composer/composerSectionSettings";
import type * as UseSessionModule from "@/hooks/useSession";
import type * as UseHostsModule from "@/hooks/useHosts";
import type * as UseHarnessInventoryModule from "@/hooks/useHarnessInventory";
import type * as UseSessionLiveMcpServersModule from "@/hooks/useSessionLiveMcpServers";
import type * as UseAgentsModule from "@/hooks/useAgents";
import type { Agent } from "@/hooks/useAgents";
import type * as RunnerHealthProviderModule from "@/hooks/RunnerHealthProvider";
import type * as AgentLabelsModule from "@/lib/agentLabels";
import type * as GoalApiModule from "@/lib/goalApi";
import type * as UseChildSessionsModule from "@/hooks/useChildSessions";
import type { ChildSessionInfo } from "@/hooks/useChildSessions";
import type * as FileViewerContextModule from "@/shell/FileViewerContext";
import * as CodeMirrorModule from "@/components/composer/engine/CodeMirrorComposerInput";
import { resetCodeMirrorComposerLoadForTests } from "@/components/composer/engine/codeMirrorComposerLoader";
import {
  composerTargetOf,
  type ComposerTextTarget,
} from "@/components/composer/engine/composerInput";
import { insertComposerText } from "@/lib/composerText";
import { quoteLine } from "@/lib/replyDraftDocument";
import type * as ComposerMicButtonModule from "@/components/ComposerMicButton";

import { act, cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import {
  createElement,
  createRef,
  StrictMode,
  useEffect,
  useRef,
  useState,
  type ComponentRef,
  type ReactElement,
} from "react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { setSessionHost } from "@/lib/sessionHost";
import { SideChatPane } from "@/components/chat/SideChatPane";
import { toast } from "sonner";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import {
  bindConversationForTest,
  handleSessionEvent,
  resetPendingInterruptsForTests,
  useChatStore,
  type ChatState,
} from "@/store/chatStore";
import { useCancelledPrompt } from "@/components/chat/cancelSentPrompt";
import { usePlanStops } from "@/store/planStops";
import { useSessionTasksActions } from "@/store/sessionTasksActions";
import {
  continuePlanMessage,
  REVIEW_PLAN_FIRST,
  stopPlanMessage,
  taskActionMessage,
} from "@/lib/workflow";
import {
  clearSessionDrafts,
  getSessionDraft,
  hasSessionDraft,
  setSessionDraft,
} from "@/lib/sessionDrafts";
import { setOmnigentHostConfig } from "@/lib/host";
import { useSandboxAutoWake } from "@/hooks/useSandboxAutoWake";
import { wakeSandboxSession } from "@/hooks/useSessionReconnect";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { itemsToBlocks } from "@/lib/itemsToBlocks";
import { BlockRenderer } from "@/components/blocks/BlockRenderer";
import { ConversationScopeContext } from "@/components/chat/conversationScope";
import { resetFactoryQuestionAnswers } from "@/lib/factoryQuestionAnswer";
import { usePaletteCommandsStore } from "@/store/paletteCommands";
import { registeredPaletteCommands } from "@/test/paletteCommands";
import * as host from "@/lib/host";
import * as identity from "@/lib/identity";
import { authorizeRegistryService, registryRequest } from "@/lib/mcpRegistry";
import {
  getSessionModelLabelCacheKey,
  readSessionModelLabelCache,
} from "@/lib/sessionModelLabelCache";
import { serializeReplyDraft, type StoredReplyDraft } from "@/lib/replyDraft";
import { ApiError } from "@/lib/sessionsApi";
import * as sessionsApi from "@/lib/sessionsApi";
import * as sessionTimersApi from "@/lib/sessionTimersApi";
import * as filesApi from "@/lib/filesApi";
import { COMPOSER_SEND_SHORTCUT_STORAGE_KEY } from "@/lib/composerSendShortcutPreferences";
import { composerContextToLabels } from "@/lib/composerContextAdapters";
import { CHAT_COLUMN_WIDTH } from "./chatLayout";
import {
  resetSpaceRailRequests,
  takeSpaceSessionMenuRequest,
  useSpaceRailRequest,
} from "@/lib/spaceRailTabs";
import {
  MobileHeaderControlsProvider,
  MobileHeaderControlsSlot,
  useSessionControlSlotRef,
} from "@/shell/MobileHeaderControlsSlot";

// Composer reads workspace files via a TanStack query hook (for "@"-file
// mentions). These slash-command tests don't exercise that, so stub the hook
// so workspace discovery stays outside these composer scenarios.
// Counts renders of the composer's ⌘K settings, which render nothing themselves.
const composerPaletteSettings = vi.hoisted(() => ({ renders: 0 }));
// The dictation handlers the composer gives its mic button, which renders as usual.
const mic = vi.hoisted(() => ({
  current: null as ComposerMicButtonModule.ComposerMicButtonProps | null,
}));
vi.mock("@/components/ComposerMicButton", async (importOriginal) => {
  const actual = await importOriginal<typeof ComposerMicButtonModule>();
  return {
    ...actual,
    ComposerMicButton: (props: ComposerMicButtonModule.ComposerMicButtonProps) => {
      mic.current = props;
      return createElement(actual.ComposerMicButton, props);
    },
  };
});
vi.mock("@/components/composer/composerSectionSettings", async (importOriginal) => {
  const original = await importOriginal<typeof ComposerSectionSettingsModule>();
  return {
    ...original,
    ComposerPaletteSettings: (props: Parameters<typeof original.ComposerPaletteSettings>[0]) => {
      composerPaletteSettings.renders += 1;
      return original.ComposerPaletteSettings(props);
    },
  };
});
vi.mock("@/hooks/useWorkspaceChangedFiles", async (importOriginal) => {
  const actual = await importOriginal<typeof UseWorkspaceChangedFilesModule>();
  return {
    ...actual,
    useWorkspaceAllFiles: () => ({ data: undefined }),
    useWorkspaceDirectory: () => ({ data: undefined }),
    useWorkspaceFileSearch: () => ({ data: undefined }),
  };
});
// The "@" menu's session rows read the sidebar cache and a search query; these
// tests don't open it, so stub the source like the workspace hooks above.
vi.mock("@/hooks/useSessionMentionEntries", () => ({
  MENTION_SEARCH_DEBOUNCE_MS: 300,
  useSessionMentionEntries: () => [],
}));

// The /mcp panel's registry read and popup sign-in; the MCP cases script both.
vi.mock("@/lib/mcpRegistry", () => ({
  registryRequest: vi.fn(),
  authorizeRegistryService: vi.fn(),
}));

// ComposerStatusLine's PR link reads GitHub info via a TanStack query; stub it
// (default: no PR) to keep the composer scenarios focused.
vi.mock("@/hooks/usePullRequests", () => ({
  usePullRequestInfo: () => ({ data: undefined }),
}));
// Run a workflow lists saved workflows from a TanStack query; none here.
vi.mock("@/hooks/useSavedWorkflows", () => ({
  useSavedWorkflows: () => ({ workflows: [], refresh: () => {} }),
}));
// The workspace bar's git-status hook uses TanStack Query; stub it so the
// composer renders in isolation with a neutral empty status.
// The hoisted spy records the args so a test can assert the page passes the
// real session id / host / workspace / creation branch (not fixtures).
const { composerGitStatusArgsSpy, composerGitStatusSnapshot } = vi.hoisted(() => ({
  composerGitStatusArgsSpy: vi.fn(),
  composerGitStatusSnapshot: {
    branch: null as string | null,
    branchState: "unknown" as "loading" | "branch" | "detached" | "not-git" | "unknown",
    isWorktree: null as boolean | null,
    worktreePath: null as string | null,
    creationBranch: null as string | null,
    repoNameWithOwner: "omnigent-ai/omnigent" as string | null,
    githubState: "ready" as "loading" | "ready" | "unknown",
    prCount: 0,
    prNumber: null as number | null,
    prNumberPrefix: "#",
    refresh: vi.fn(),
    refreshing: false,
  },
}));
const { openGithubTabMock } = vi.hoisted(() => ({ openGithubTabMock: vi.fn() }));
const tabsSidebar = vi.hoisted(() => ({ shows: false }));
vi.mock("@/shell/useTabsSidebar", () => ({ useTabsSidebar: () => tabsSidebar.shows }));
vi.mock("@/hooks/useComposerGitStatus", () => ({
  useComposerGitStatus: (args: unknown) => {
    composerGitStatusArgsSpy(args);
    return composerGitStatusSnapshot;
  },
}));
vi.mock("@/shell/FileViewerContext", async (importOriginal) => ({
  ...(await importOriginal<typeof FileViewerContextModule>()),
  useOpenGithubTab: () => openGithubTabMock,
}));

function setComposerGitStatus(overrides: Record<string, unknown> = {}) {
  Object.assign(
    composerGitStatusSnapshot,
    {
      branch: null,
      branchState: "unknown",
      isWorktree: null,
      worktreePath: null,
      creationBranch: null,
      repoNameWithOwner: "omnigent-ai/omnigent",
      githubState: "ready",
      prCount: 0,
      prNumber: null,
      prNumberPrefix: "#",
      prs: [],
      refreshing: false,
    },
    overrides,
  );
}

afterEach(() => {
  setComposerGitStatus();
  tabsSidebar.shows = false;
});
// SubagentTaskIndicator's child-session query also needs a QueryClient; stub it
// so the indicator self-hides (no active children) in isolated composer renders.
const { childSessionsArgsSpy, composerChildSessions } = vi.hoisted(() => ({
  childSessionsArgsSpy: vi.fn(),
  composerChildSessions: { children: [] as ChildSessionInfo[] },
}));
vi.mock("@/hooks/useChildSessions", async (importOriginal) => ({
  ...(await importOriginal<typeof UseChildSessionsModule>()),
  useChildSessions: (conversationId: string | null) => {
    childSessionsArgsSpy(conversationId);
    return { children: composerChildSessions.children, isLoading: false, error: null };
  },
}));
// HostBadge now renders in the composer's status-line tray and reads the
// session's host binding via TanStack Query. Stub the hooks so it self-hides
// (no host bound) in the isolated composer scenarios.
const { composerSessionSnapshot } = vi.hoisted(() => ({
  composerSessionSnapshot: {
    hostId: null as string | null,
    workspace: null as string | null,
    labels: {} as Record<string, string>,
    gitBranch: null as string | null,
    sideChatAllowed: null as boolean | null,
  },
}));
vi.mock("@/hooks/useSession", async (importOriginal) => ({
  ...(await importOriginal<typeof UseSessionModule>()),
  useSession: () => ({
    session: composerSessionSnapshot,
    isLoading: false,
    error: null,
  }),
}));
vi.mock("@/hooks/useHosts", async (importOriginal) => ({
  ...(await importOriginal<typeof UseHostsModule>()),
  useHosts: () => ({ data: [] }),
}));
const { hostMcpQueryMock } = vi.hoisted(() => ({
  hostMcpQueryMock: vi.fn(() => ({
    data: [] as UseHarnessInventoryModule.HostMcpServer[] | undefined,
    isLoading: false,
    isError: false,
  })),
}));
vi.mock("@/hooks/useHarnessInventory", async (importOriginal) => ({
  ...(await importOriginal<typeof UseHarnessInventoryModule>()),
  useHostMcpServers: hostMcpQueryMock,
}));
const { liveMcpQueryMock, liveMcpReconnectMock, liveMcpToggleMock } = vi.hoisted(() => ({
  liveMcpQueryMock: vi.fn(() => ({
    data: undefined as UseSessionLiveMcpServersModule.SessionLiveMcpServers | undefined,
    isError: false,
  })),
  liveMcpReconnectMock: vi.fn(() => ({
    reconnect: vi.fn(),
    reconnectingName: null as string | null,
    error: null as UseSessionLiveMcpServersModule.LiveMcpReconnectError | null,
    clearError: vi.fn(),
  })),
  liveMcpToggleMock: vi.fn(() => ({
    setEnabled: vi.fn(),
    pending: null as { name: string; enabled: boolean } | null,
    error: null as UseSessionLiveMcpServersModule.LiveMcpToggleError | null,
    clearError: vi.fn(),
  })),
}));
vi.mock("@/hooks/useSessionLiveMcpServers", async (importOriginal) => ({
  ...(await importOriginal<typeof UseSessionLiveMcpServersModule>()),
  useSessionLiveMcpServers: liveMcpQueryMock,
  useReconnectLiveMcpServer: liveMcpReconnectMock,
  useSetLiveMcpServerEnabled: liveMcpToggleMock,
}));
const { sessionAgentQueryMock } = vi.hoisted(() => ({
  sessionAgentQueryMock: vi.fn(() => ({ data: undefined as Agent | undefined, isError: false })),
}));
vi.mock("@/hooks/useAgents", async (importOriginal) => ({
  ...(await importOriginal<typeof UseAgentsModule>()),
  useSessionAgent: sessionAgentQueryMock,
}));
vi.mock("@/hooks/RunnerHealthProvider", async (importOriginal) => ({
  ...(await importOriginal<typeof RunnerHealthProviderModule>()),
  useSessionHostOnline: () => undefined,
}));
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
    grok: "Grok Build",
  }),
  useFileMentionHarnesses: () => new Set<string>(),
}));
vi.mock("@/lib/goalApi", async (importOriginal) => ({
  ...(await importOriginal<typeof GoalApiModule>()),
  getGoal: vi.fn(),
}));
import type { ElicitationBlock, ErrorBlock, UserMessageBlock } from "@/lib/blocks";
import { getGoal } from "@/lib/goalApi";
import { TooltipProvider } from "@/components/ui/tooltip";
import { Composer, computeIsWorking, takeSpaceComposerQuote } from "./ChatPage";
import {
  queueSpaceComposerQuote,
  resetSpaceComposerQuotes,
  useSpaceComposerQuotes,
} from "@/lib/spaceComposerQuotes";
import { readAlwaysSteer, writeAlwaysSteer } from "@/lib/alwaysSteerPreferences";
import { appendPromptHistoryEntry } from "@/hooks/usePromptHistory";
import { withSessionMentionHint } from "@/lib/composerMentions";
import {
  BUILTIN_SLASH_COMMANDS,
  rankedSlashCommandNames,
  SlashCommandMenu,
  slashCommandMatches,
} from "@/components/SlashCommandMenu";

// These tests pin the slash-command suggestions menu UX in the composer:
// (1) the first match is highlighted as soon as the menu opens, so Tab/Enter
// complete it without arrowing down first, and (2) the highlighted row is
// scrolled into view as the user navigates. Both regressed because the menu
// previously opened with nothing pre-selected (menuIndex === -1), so Tab fell
// through to the browser's default focus move and Enter sent the message.

/** Minimal ComposerProps for an interactive (writable, idle) composer. */
const LOCAL_REVIEW_ANCHOR = {
  pr_url: "https://github.com/acme/repo/pull/1",
  side: "RIGHT" as const,
  line: 12,
  start_line: null,
  head_sha: "a".repeat(40),
  base_sha: "b".repeat(40),
};

/** A draft local review comment on `src/example.ts`, as the review panel queues it. */
function localReviewComment(overrides: Partial<Comment> = {}): Comment {
  return {
    id: "123",
    conversation_id: "conv_test",
    path: "src/example.ts",
    start_index: 0,
    end_index: 0,
    body: "Preserve the public API.",
    status: "draft",
    created_at: 1,
    updated_at: 1,
    anchor_content: null,
    created_by: null,
    anchor_metadata: LOCAL_REVIEW_ANCHOR,
    ...overrides,
  };
}

function composerProps(overrides: Partial<Parameters<typeof Composer>[0]> = {}) {
  return {
    status: "idle" as const,
    isWorking: false,
    disabled: false,
    onSend: vi.fn(),
    onNewSession: vi.fn(),
    onStop: vi.fn(),
    agents: undefined,
    selectedAgentId: null,
    permissionLevel: null,
    readOnlyReason: null,
    sendDisabledReason: null,
    effortLevels: ["low", "medium", "high"] as const,
    showEffort: true,
    showModels: false,
    modelPickerKind: null,
    codexModelOptions: [],
    showCodexPlanMode: false,
    ...overrides,
  };
}

async function openSessionModels() {
  if (!screen.queryByTestId("composer-agent-menu")) openSessionConfig();
  fireEvent.click(screen.getByTestId("composer-agent-edit"));
  await screen.findByTestId("composer-agent-config-menu");
}

async function openSessionEfforts() {
  if (!screen.queryByTestId("composer-agent-menu")) openSessionConfig();
  fireEvent.click(screen.getByTestId("composer-agent-edit"));
  await screen.findByTestId("composer-agent-efforts");
}

function openSessionConfig() {
  fireEvent.keyDown(screen.getByTestId("composer-config-gear"), { key: "ArrowDown" });
}

const CLAUDE_MODEL_OPTIONS = [
  { id: "fable", displayName: "Fable" },
  { id: "opus", displayName: "Opus" },
  { id: "sonnet", displayName: "Sonnet 4.6" },
  { id: "sonnet_5", displayName: "Sonnet 5" },
  { id: "haiku", displayName: "Haiku" },
];

/** The composer textarea, located by its aria-label. */
function textarea() {
  return screen.getByLabelText("Message the agent") as HTMLTextAreaElement;
}

/** An onSend that queues every message, as ChatPage does while the agent works. */
function enqueueFromComposer(text: string, files?: File[], replyDraft?: StoredReplyDraft) {
  useChatStore.getState().enqueueMessage(text, files, replyDraft);
}

function forceMobileViewport(): () => void {
  const original = window.matchMedia;
  window.matchMedia = ((query: string) => ({
    matches: query.includes("max-width"),
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  })) as typeof window.matchMedia;
  return () => {
    window.matchMedia = original;
  };
}

/** The currently highlighted menu row, or null when none is highlighted. */
function activeRow(): HTMLElement | null {
  return document.querySelector('[data-active="true"]');
}

function renderWithTooltips(ui: ReactElement) {
  return render(<TooltipProvider>{ui}</TooltipProvider>);
}

function tooltipKeys(tooltip: HTMLElement): string[] {
  return Array.from(tooltip.querySelectorAll('[data-slot="kbd"]')).map(
    (key) => key.textContent ?? "",
  );
}

describe("Composer focus handle", () => {
  it("takes focus for typing while the agent resolves, unless read-only", () => {
    const ref = createRef<ComponentRef<typeof Composer>>();
    const { rerender } = render(<Composer {...composerProps({ disabled: true })} ref={ref} />);
    act(() => ref.current?.focus());
    expect(textarea()).toHaveFocus();

    textarea().blur();
    rerender(<Composer {...composerProps({ permissionLevel: 1 })} ref={ref} />);
    act(() => ref.current?.focus());
    expect(textarea()).not.toHaveFocus();
  });

  it("takes focus once the session's agent resolves, unless something else was focused", () => {
    const panelButton = document.createElement("button");
    document.body.append(panelButton);
    try {
      panelButton.focus();
      const opened = render(<Composer {...composerProps({ disabled: true })} />);
      opened.rerender(<Composer {...composerProps()} />);
      expect(panelButton).toHaveFocus();
      opened.unmount();

      panelButton.blur();
      const { rerender } = render(<Composer {...composerProps({ disabled: true })} />);
      expect(textarea()).not.toHaveFocus();
      rerender(<Composer {...composerProps()} />);
      expect(textarea()).toHaveFocus();
    } finally {
      panelButton.remove();
    }
  });
});

describe("Composer over a full screen space", () => {
  beforeEach(() => {
    clearSessionDrafts();
    useChatStore.setState({
      conversationId: "conv_dock",
      sessionHarness: "claude-native",
      claudePermissionMode: "default",
      blocks: [],
    });
  });

  afterEach(() => {
    cleanup();
    clearSessionDrafts();
    composerSessionSnapshot.hostId = null;
  });

  it("keeps its draft, quote cards included, moving into the popover and back", () => {
    const popover = document.createElement("div");
    document.body.append(popover);
    const ref = createRef<ComponentRef<typeof Composer>>();
    const props = composerProps();
    const view = render(<Composer {...props} ref={ref} />);
    try {
      // A quote and a comment are in the draft before Reply moves it into the popover.
      act(() => ref.current?.appendReplyQuote("Signups climbed"));
      fireEvent.change(textarea(), { target: { value: "Make it bars" } });
      view.rerender(<Composer {...props} ref={ref} portalTarget={popover} />);
      expect(popover).toContainElement(textarea());
      expect(screen.getByTestId("composer-reply-quote")).toHaveTextContent("Signups climbed");
      expect(textarea()).toHaveValue("Make it bars");
      act(() => ref.current?.appendReplyQuote("702 weekly signups"));
      expect(screen.getAllByTestId("composer-reply-quote")).toHaveLength(2);

      // Leaving full screen puts it back in place with the same draft.
      view.rerender(<Composer {...props} ref={ref} portalTarget={null} />);
      expect(popover.querySelector("textarea")).toBeNull();
      expect(screen.getAllByTestId("composer-reply-quote")).toHaveLength(2);
      // The comment typed before the move is still there, in its place after the first card.
      expect(screen.getByLabelText("Reply text before quote 2")).toHaveValue("Make it bars");
    } finally {
      popover.remove();
    }
  });

  it("takes focus when it opens in the popover", () => {
    const popover = document.createElement("div");
    document.body.append(popover);
    const props = composerProps();
    const view = render(<Composer {...props} />);
    try {
      (document.activeElement as HTMLElement | null)?.blur();
      view.rerender(<Composer {...props} portalTarget={popover} />);
      expect(textarea()).toHaveFocus();
    } finally {
      popover.remove();
    }
  });

  it("brings nothing back after sending from the popover and closing it", () => {
    const popover = document.createElement("div");
    document.body.append(popover);
    const ref = createRef<ComponentRef<typeof Composer>>();
    // As the session page does: sending from the popover closes it.
    let target: HTMLElement | null = popover;
    const props = composerProps({
      onSend: vi.fn(() => {
        target = null;
      }),
    });
    const view = render(<Composer {...props} ref={ref} portalTarget={target} />);
    try {
      act(() => ref.current?.appendReplyQuote("Signups climbed"));
      fireEvent.change(textarea(), { target: { value: "Make it bars" } });
      fireEvent.keyDown(textarea(), { key: "Enter" });
      expect(props.onSend).toHaveBeenCalledOnce();
      const [sentText, , sentReply] = vi.mocked(props.onSend).mock.calls[0]!;
      expect(sentText).toBe("> Signups climbed\n\nMake it bars");
      expect(sentReply?.quotes).toEqual([{ before: "", text: "Signups climbed" }]);
      view.rerender(<Composer {...props} ref={ref} portalTarget={target} />);

      expect(popover.querySelector("textarea")).toBeNull();
      expect(textarea()).toHaveValue("");
      expect(screen.queryByTestId("composer-reply-quote")).toBeNull();
      expect(getSessionDraft("conv_dock")?.text ?? "").toBe("");
      // Opening it again shows the empty draft too.
      view.rerender(<Composer {...props} ref={ref} portalTarget={popover} />);
      expect(textarea()).toHaveValue("");
      expect(screen.queryByTestId("composer-reply-quote")).toBeNull();
    } finally {
      popover.remove();
    }
  });

  it("closes its popover on Escape instead of stopping the turn, keeping the draft", () => {
    const popover = document.createElement("div");
    document.body.append(popover);
    const onEscape = vi.fn();
    const props = composerProps({ isWorking: true, onEscape });
    render(<Composer {...props} portalTarget={popover} />);
    try {
      fireEvent.change(textarea(), { target: { value: "half a reply" } });

      fireEvent.keyDown(textarea(), { key: "Escape" });
      expect(onEscape).toHaveBeenCalledOnce();
      expect(props.onStop).not.toHaveBeenCalled();
      expect(textarea()).toHaveValue("half a reply");

      // An Escape that cancels IME composition doesn't close it; one after it does.
      fireEvent.compositionStart(textarea());
      fireEvent.keyDown(textarea(), { key: "Escape" });
      fireEvent.keyDown(textarea(), { key: "Escape", isComposing: true });
      fireEvent.keyDown(textarea(), { key: "Escape", keyCode: 229 });
      expect(onEscape).toHaveBeenCalledOnce();
      fireEvent.compositionEnd(textarea());
      fireEvent.keyDown(textarea(), { key: "Escape", keyCode: 229 });
      expect(onEscape).toHaveBeenCalledOnce();
      fireEvent.keyDown(textarea(), { key: "Escape" });
      expect(onEscape).toHaveBeenCalledTimes(2);

      // From one of the composer's buttons too.
      const button = within(popover).getAllByRole("button")[0]!;
      button.focus();
      fireEvent.keyDown(button, { key: "Escape" });
      expect(onEscape).toHaveBeenCalledTimes(3);
      expect(props.onStop).not.toHaveBeenCalled();

      // An Escape something in the composer already took doesn't close it.
      const handled = new KeyboardEvent("keydown", {
        key: "Escape",
        bubbles: true,
        cancelable: true,
      });
      handled.preventDefault();
      button.dispatchEvent(handled);
      expect(onEscape).toHaveBeenCalledTimes(3);
    } finally {
      popover.remove();
    }
  });

  it("shows its host, permission and harness controls only in the Open session menu", () => {
    composerSessionSnapshot.hostId = "host-dock";
    const { unmount } = renderWithTooltips(
      <Composer {...composerProps({ showClaudePermissionMode: true })} />,
    );
    expect(screen.getByTestId("composer-permission-chip")).toBeInTheDocument();
    expect(screen.getByTestId("composer-config-gear")).toBeInTheDocument();
    expect(screen.getByTestId("composer-host-select")).toBeInTheDocument();
    unmount();

    renderWithTooltips(
      <Composer {...composerProps({ showClaudePermissionMode: true, controlsElsewhere: true })} />,
    );
    expect(screen.queryByTestId("composer-permission-chip")).toBeNull();
    expect(screen.queryByTestId("composer-config-gear")).toBeNull();
    expect(screen.queryByTestId("composer-host-select")).toBeNull();
    cleanup();

    // With the menu's slots offered, the controls render there.
    function MenuSlots() {
      const hostSlot = useSessionControlSlotRef("conv_dock", "host");
      const permission = useSessionControlSlotRef("conv_dock", "permission");
      const harness = useSessionControlSlotRef("conv_dock", "harness");
      return (
        <>
          <div ref={hostSlot} data-testid="menu-host" />
          <div ref={permission} data-testid="menu-permission" />
          <div ref={harness} data-testid="menu-harness" />
        </>
      );
    }
    renderWithTooltips(
      <MobileHeaderControlsProvider>
        <MenuSlots />
        <Composer {...composerProps({ showClaudePermissionMode: true, controlsElsewhere: true })} />
      </MobileHeaderControlsProvider>,
    );
    expect(
      within(screen.getByTestId("menu-permission")).getByTestId("composer-permission-chip"),
    ).toBeInTheDocument();
    expect(
      within(screen.getByTestId("menu-harness")).getByTestId("composer-config-gear"),
    ).toBeInTheDocument();
    expect(
      within(screen.getByTestId("menu-host")).getByTestId("composer-host-select"),
    ).toBeInTheDocument();
  });
});

describe("Composer over a full screen space, with its Open session menu closed", () => {
  // The space's Open session menu: it mounts the composer's control slots only while open, and
  // opens when the composer asks.
  function OpenSessionMenu() {
    const requested = useSpaceRailRequest((state) => state.sessionMenuRequested === "conv_dock");
    const [open, setOpen] = useState(false);
    useEffect(() => {
      if (requested && takeSpaceSessionMenuRequest("conv_dock")) setOpen(true);
    }, [requested]);
    const permission = useSessionControlSlotRef("conv_dock", "permission");
    const harness = useSessionControlSlotRef("conv_dock", "harness");
    if (!open) return null;
    return (
      <div data-testid="open-session-menu">
        <div ref={permission} />
        <div ref={harness} />
      </div>
    );
  }

  function renderDocked(props: Partial<Parameters<typeof Composer>[0]> = {}) {
    useChatStore.setState({
      conversationId: "conv_dock",
      sessionHarness: "codex-native",
      codexApprovalMode: "ask-for-approval",
      llmModel: "sonnet",
    });
    renderWithTooltips(
      <MobileHeaderControlsProvider>
        <OpenSessionMenu />
        <Composer
          {...composerProps({
            controlsElsewhere: true,
            showCodexApprovalMode: true,
            isTerminalFirst: true,
            isNativeWrapper: true,
            showModels: true,
            modelPickerKind: "claude",
            codexModelOptions: CLAUDE_MODEL_OPTIONS,
            ...props,
          })}
        />
      </MobileHeaderControlsProvider>,
    );
  }

  afterEach(() => {
    cleanup();
    resetSpaceRailRequests();
  });

  it("opens the menu and the model picker for /model", async () => {
    renderDocked();
    expect(screen.queryByTestId("open-session-menu")).toBeNull();
    fireEvent.change(textarea(), { target: { value: "/model " } });
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(await screen.findByTestId("composer-agent-menu")).toBeInTheDocument();
    expect(screen.getByTestId("open-session-menu")).toBeInTheDocument();
  });

  it("opens the menu and the permission picker for /permissions", async () => {
    renderDocked();
    fireEvent.change(textarea(), { target: { value: "/permissions" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    expect(await screen.findByTestId("composer-permission-menu")).toBeVisible();
    expect(textarea()).toHaveValue("");
  });

  it("opens the menu and the model picker for Ctrl+Shift+M", async () => {
    renderDocked();
    fireEvent.keyDown(document.body, { key: "M", code: "KeyM", ctrlKey: true, shiftKey: true });
    expect(await screen.findByTestId("composer-agent-menu")).toBeInTheDocument();
  });
});

describe("Composer Ctrl+C cancels the prompt just sent", () => {
  const CONV = "conv_cancel_prompt";
  const CTRL_C = { key: "c", code: "KeyC", ctrlKey: true };
  const sent: UserMessageBlock = {
    type: "user_message",
    ctx: { agent: null, depth: 0, turn: 0, timestamp: 0, responseId: "", itemId: "item_sent" },
    content: [{ type: "input_text", text: "refactor the parser" }],
  };

  beforeEach(() => {
    clearSessionDrafts();
    useChatStore.setState({
      conversationId: CONV,
      blocks: [sent],
      pendingUserMessages: [],
      queuedMessages: [],
    });
  });

  afterEach(() => {
    cleanup();
    useChatStore.setState({
      conversationId: null,
      blocks: [],
      pendingUserMessages: [],
      queuedMessages: [],
    });
    useCancelledPrompt.setState({ cancelled: null });
    clearSessionDrafts();
  });

  /** Composer props whose Stop is the store's own, its interrupt POST answered by *answer*. */
  function stopThroughStore(answer: () => Promise<Response>) {
    useChatStore.setState({
      status: "streaming",
      sessionStatus: "running",
      activeResponse: { responseId: "resp_1", state: "streaming", error: null },
      stopRequested: false,
    });
    const passThrough = globalThis.fetch;
    const fetched = vi
      .spyOn(globalThis, "fetch")
      .mockImplementation((input, init) =>
        String(input) === `/v1/sessions/${CONV}/events` && init?.method === "POST"
          ? answer()
          : passThrough(input, init),
      );
    onTestFinished(() => {
      fetched.mockRestore();
      resetPendingInterruptsForTests();
      useChatStore.setState({ status: "idle", sessionStatus: "idle", activeResponse: null });
    });
    return composerProps({
      status: "streaming",
      isWorking: true,
      onStop: (options) => useChatStore.getState().stop(options),
    });
  }

  /** An interrupt answer held back until `refuse()`, then a server error. */
  function heldRefusal() {
    let refuse = () => {};
    const answered = new Promise<void>((resolve) => {
      refuse = resolve;
    });
    return { answer: () => answered.then(() => new Response("{}", { status: 500 })), refuse };
  }

  /** Ctrl+C in the composer, once its prompt is back. */
  async function cancelAndRestore() {
    fireEvent.keyDown(textarea(), CTRL_C);
    await act(async () => {});
    expect(textarea()).toHaveValue("refactor the parser");
  }

  it("stops the turn and keeps the prompt it put back once the agent takes the stop", async () => {
    const props = stopThroughStore(async () => Response.json({ queued: false }));
    render(<Composer {...props} />);
    const notPrevented = fireEvent.keyDown(textarea(), CTRL_C);
    expect(notPrevented).toBe(false);
    expect(useChatStore.getState().stopRequested).toBe(true);
    await waitFor(() => expect(useChatStore.getState().sessionStatus).toBe("idle"));
    expect(textarea()).toHaveValue("refactor the parser");
    expect(props.onSend).not.toHaveBeenCalled();
  });

  it("takes the prompt back out if the stop doesn't reach the agent", async () => {
    const { answer, refuse } = heldRefusal();
    render(<Composer {...stopThroughStore(answer)} />);
    await cancelAndRestore();
    refuse();
    await waitFor(() => expect(textarea()).toHaveValue(""));
    expect(useChatStore.getState().sessionStatus).toBe("running");
  });

  it("takes the prompt back when the interrupt fails at once", async () => {
    render(<Composer {...stopThroughStore(() => Promise.reject(new TypeError("offline")))} />);
    fireEvent.keyDown(textarea(), CTRL_C);
    await waitFor(() => expect(useChatStore.getState().stopRequested).toBe(false));
    await waitFor(() => expect(textarea()).toHaveValue(""));
    expect(useChatStore.getState().sessionStatus).toBe("running");
  });

  it("keeps a restored prompt the user edited when the stop doesn't reach the agent", async () => {
    const { answer, refuse } = heldRefusal();
    render(<Composer {...stopThroughStore(answer)} />);
    await cancelAndRestore();
    fireEvent.change(textarea(), { target: { value: "refactor the lexer" } });
    refuse();
    await waitFor(() => expect(useChatStore.getState().stopRequested).toBe(false));
    await act(async () => {});
    expect(textarea()).toHaveValue("refactor the lexer");
  });

  it("keeps a restored prompt the user attached a file to when the stop fails", async () => {
    const { answer, refuse } = heldRefusal();
    render(<Composer {...stopThroughStore(answer)} />);
    await cancelAndRestore();
    fireEvent.change(document.querySelector('input[type="file"]') as HTMLInputElement, {
      target: { files: [new File(["hello"], "notes.txt", { type: "text/plain" })] },
    });
    refuse();
    await waitFor(() => expect(useChatStore.getState().stopRequested).toBe(false));
    await act(async () => {});
    expect(textarea()).toHaveValue("refactor the parser");
    expect(screen.getByText("notes.txt")).toBeTruthy();
  });

  it("holds a resend until the stop lands, so a failed stop sends nothing twice", async () => {
    const { answer, refuse } = heldRefusal();
    const props = stopThroughStore(answer);
    render(<Composer {...props} />);
    await cancelAndRestore();
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(props.onSend).not.toHaveBeenCalled();
    refuse();
    await waitFor(() => expect(textarea()).toHaveValue(""));
    expect(props.onSend).not.toHaveBeenCalled();
  });

  it("takes the saved prompt back on return when its stop fails in another session", async () => {
    const { answer, refuse } = heldRefusal();
    setSessionDraft("conv_other", { text: "notes for the other session", files: [] });
    render(<Composer {...stopThroughStore(answer)} />);
    await cancelAndRestore();
    await waitFor(() => expect(getSessionDraft(CONV)?.text).toBe("refactor the parser"));
    act(() => useChatStore.setState({ conversationId: "conv_other" }));
    await waitFor(() => expect(textarea()).toHaveValue("notes for the other session"));
    refuse();
    await act(async () => {});
    expect(textarea()).toHaveValue("notes for the other session");
    act(() => useChatStore.setState({ conversationId: CONV }));
    await waitFor(() => expect(getSessionDraft(CONV)).toBeUndefined());
    expect(textarea()).toHaveValue("");
    expect(getSessionDraft("conv_other")?.text).toBe("notes for the other session");
  });

  it("stops without touching a draft the user is typing", () => {
    render(<Composer {...stopThroughStore(() => new Promise(() => {}))} />);
    fireEvent.change(textarea(), { target: { value: "half a follow-up" } });
    textarea().setSelectionRange(16, 16);
    fireEvent.keyDown(textarea(), CTRL_C);
    expect(useChatStore.getState().stopRequested).toBe(true);
    expect(textarea()).toHaveValue("half a follow-up");
  });

  it("leaves Ctrl+C to copy selected text", () => {
    const props = composerProps({ status: "streaming", isWorking: true });
    render(<Composer {...props} />);
    fireEvent.change(textarea(), { target: { value: "copy me" } });
    textarea().setSelectionRange(0, 4);
    const notPrevented = fireEvent.keyDown(textarea(), CTRL_C);
    expect(notPrevented).toBe(true);
    expect(props.onStop).not.toHaveBeenCalled();
    expect(textarea()).toHaveValue("copy me");
  });

  it.each([
    { label: "idle", overrides: {} },
    { label: "read-only", overrides: { isWorking: true, readOnlyReason: "Session is read-only" } },
  ])("does nothing in a $label session", ({ overrides }) => {
    const props = composerProps({ status: "streaming", ...overrides });
    render(<Composer {...props} />);
    const notPrevented = fireEvent.keyDown(textarea(), CTRL_C);
    expect(notPrevented).toBe(true);
    expect(props.onStop).not.toHaveBeenCalled();
    expect(textarea()).toHaveValue("");
  });

  it("takes a queued prompt back out of the queue and lets the turn run on", () => {
    const props = stopThroughStore(() => new Promise(() => {}));
    useChatStore.setState({
      queuedMessages: [{ queueId: "q_cancel", text: "also add tests", conversationId: CONV }],
    });
    renderWithTooltips(<Composer {...props} />);
    fireEvent.keyDown(textarea(), CTRL_C);
    expect(textarea()).toHaveValue("also add tests");
    expect(useChatStore.getState().queuedMessages).toHaveLength(0);
    // Keys still held repeat; only a fresh press acts on what's in the composer now.
    textarea().setSelectionRange(14, 14);
    const repeatNotPrevented = fireEvent.keyDown(textarea(), { ...CTRL_C, repeat: true });
    expect(repeatNotPrevented).toBe(false);
    expect(useChatStore.getState().stopRequested).toBe(false);
    fireEvent.keyDown(textarea(), CTRL_C);
    expect(useChatStore.getState().stopRequested).toBe(true);
    expect(textarea()).toHaveValue("also add tests");
  });

  it("leaves the queue and the turn alone while a draft is in the composer", () => {
    useChatStore.setState({
      queuedMessages: [{ queueId: "q_cancel", text: "also add tests", conversationId: CONV }],
    });
    const props = composerProps({ status: "streaming", isWorking: true });
    renderWithTooltips(<Composer {...props} />);
    fireEvent.change(textarea(), { target: { value: "draft" } });
    textarea().setSelectionRange(5, 5);
    fireEvent.keyDown(textarea(), CTRL_C);
    expect(textarea()).toHaveValue("draft");
    expect(useChatStore.getState().queuedMessages).toHaveLength(1);
    expect(props.onStop).not.toHaveBeenCalled();
  });
});

describe("Composer Ctrl+B run in background", () => {
  const advertised = { ...FALLBACK_SERVER_INFO, session_event_types: ["run_in_background"] };
  let renders = 0;

  function renderRunInBackgroundComposer({
    harness = "claude-native",
    info = advertised,
    ...overrides
  }: Partial<Parameters<typeof Composer>[0]> & {
    harness?: string;
    info?: typeof FALLBACK_SERVER_INFO;
  } = {}) {
    const previous = useChatStore.getState();
    onTestFinished(() => {
      useChatStore.setState(previous, true);
      usePaletteCommandsStore.setState({ groups: {} });
    });
    // A fresh id per test, so no other conversation's saved state is restored over it.
    const conversationId = `conv_background_${++renders}`;
    useChatStore.setState({ conversationId, sessionHarness: harness });
    const runInBackground = vi
      .spyOn(sessionsApi, "runInBackground")
      .mockResolvedValue({ queued: false });
    onTestFinished(() => runInBackground.mockRestore());
    const props = composerProps({ status: "streaming", isWorking: true, ...overrides });
    render(
      <CapabilitiesProvider info={{ ...info, features: { quick_pick_palette: true } }}>
        <Composer {...props} />
      </CapabilitiesProvider>,
    );
    const paletteCommand = () =>
      registeredPaletteCommands().find((command) => command.label === "Run in background");
    return { conversationId, runInBackground, paletteCommand };
  }

  afterEach(() => {
    cleanup();
    clearSessionDrafts();
  });

  it("backgrounds a running Claude Code task from the keyboard and ⌘K, keeping the draft", async () => {
    const { conversationId, runInBackground, paletteCommand } = renderRunInBackgroundComposer();
    fireEvent.change(textarea(), { target: { value: "next idea" } });
    expect(textarea().closest("form")).toHaveAttribute("data-run-in-background");

    const pressed = fireEvent.keyDown(textarea(), { key: "b", code: "KeyB", ctrlKey: true });
    expect(pressed).toBe(false);
    expect(runInBackground).toHaveBeenCalledExactlyOnceWith(conversationId);
    fireEvent.keyDown(textarea(), { key: "b", code: "KeyB", ctrlKey: true, repeat: true });
    expect(runInBackground).toHaveBeenCalledTimes(1);
    expect(textarea()).toHaveValue("next idea");

    expect(paletteCommand()?.availability?.available ?? true).toBe(true);
    await act(async () => paletteCommand()!.run());
    expect(runInBackground).toHaveBeenCalledTimes(2);
  });

  it.each([
    ["another harness", { harness: "codex-native" }],
    ["an idle session", { status: "idle" as const, isWorking: false }],
    ["a read-only viewer", { permissionLevel: 1 }],
    ["an older server", { info: FALLBACK_SERVER_INFO }],
  ])("leaves Ctrl+B and ⌘K alone for %s", (_case, overrides) => {
    const { runInBackground, paletteCommand } = renderRunInBackgroundComposer(overrides);
    const pressed = fireEvent.keyDown(textarea(), { key: "b", code: "KeyB", ctrlKey: true });
    expect(pressed).toBe(true);
    expect(runInBackground).not.toHaveBeenCalled();
    expect(textarea().closest("form")).not.toHaveAttribute("data-run-in-background");
    expect(paletteCommand()?.availability?.available).toBe(false);
  });

  it("toasts the server's reason when the task can't be backgrounded", async () => {
    const error = vi.spyOn(toast, "error");
    onTestFinished(() => error.mockRestore());
    const { runInBackground } = renderRunInBackgroundComposer();
    runInBackground.mockRejectedValueOnce(
      new ApiError("Couldn't reach this session's runner.", 503, "runner_unavailable"),
    );
    fireEvent.keyDown(textarea(), { key: "b", code: "KeyB", ctrlKey: true });
    expect(runInBackground).toHaveBeenCalledTimes(1);
    await waitFor(() =>
      expect(error).toHaveBeenCalledWith("Couldn't run in background", {
        description: "Couldn't reach this session's runner.",
      }),
    );
  });
});

describe("Composer Escape interrupt", () => {
  beforeEach(() => {
    clearSessionDrafts();
    useChatStore.setState({ conversationId: "conv_escape", blocks: [] });
  });

  afterEach(() => {
    cleanup();
    clearSessionDrafts();
  });

  it.each(["idle", "streaming"] as const)(
    "interrupts a working session with local status %s without losing the draft",
    (status) => {
      const props = composerProps({ status, isWorking: true });
      render(<Composer {...props} />);

      expect(screen.getByRole("button", { name: "Interrupt" })).toBeEnabled();
      fireEvent.keyDown(textarea(), { key: "Escape" });
      expect(props.onStop).toHaveBeenCalledTimes(1);

      fireEvent.change(textarea(), { target: { value: "unfinished follow-up" } });
      fireEvent.keyDown(textarea(), { key: "Escape" });
      expect(props.onStop).toHaveBeenCalledTimes(2);
      expect(textarea()).toHaveValue("unfinished follow-up");
      expect(props.onSend).not.toHaveBeenCalled();
    },
  );

  it.each(["idle", "streaming"] as const)(
    "does not interrupt an inactive session with local status %s",
    (status) => {
      const props = composerProps({ status });
      render(<Composer {...props} />);
      fireEvent.change(textarea(), { target: { value: "unfinished message" } });
      fireEvent.keyDown(textarea(), { key: "Escape" });
      expect(props.onStop).not.toHaveBeenCalled();
      expect(textarea()).toHaveValue("unfinished message");
    },
  );

  it.each([
    { permissionLevel: 1 },
    { permissionLevel: 5 },
    { readOnlyReason: "Session is read-only" },
  ])("does not interrupt a read-only session: %j", (overrides) => {
    const props = composerProps({ status: "streaming", isWorking: true, ...overrides });
    render(<Composer {...props} />);
    expect(screen.getByRole("button", { name: "Interrupt" })).toBeDisabled();
    fireEvent.keyDown(textarea(), { key: "Escape" });
    expect(props.onStop).not.toHaveBeenCalled();
  });

  it("dismisses slash suggestions before interrupting", () => {
    const props = composerProps({ isWorking: true });
    render(<Composer {...props} />);
    fireEvent.change(textarea(), { target: { value: "/" } });
    expect(activeRow()).not.toBeNull();
    fireEvent.keyDown(textarea(), { key: "Escape" });
    expect(props.onStop).not.toHaveBeenCalled();
    expect(activeRow()).toBeNull();
    fireEvent.keyDown(textarea(), { key: "Escape" });
    expect(props.onStop).toHaveBeenCalledTimes(1);
  });

  it("closes slash-command output before interrupting", () => {
    const props = composerProps({ isWorking: true });
    render(<Composer {...props} />);
    fireEvent.change(textarea(), { target: { value: "/help " } });
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(screen.getByText(/\/help — Show available slash commands/)).toBeVisible();

    fireEvent.keyDown(textarea(), { key: "Escape" });
    expect(screen.queryByText(/\/help — Show available slash commands./)).toBeNull();
    expect(props.onStop).not.toHaveBeenCalled();
    fireEvent.keyDown(textarea(), { key: "Escape" });
    expect(props.onStop).toHaveBeenCalledTimes(1);
  });

  it("closes slash-command output on Escape with focus outside the composer", () => {
    const props = composerProps({ isWorking: true });
    render(<Composer {...props} />);
    fireEvent.change(textarea(), { target: { value: "/help " } });
    fireEvent.keyDown(textarea(), { key: "Enter" });
    // Page-wide Escape shortcuts (approval decline, question reject) defer to escape owners.
    const help = screen.getByText(/\/help — Show available slash commands/);
    expect(help.closest("[data-escape-owner]")).not.toBeNull();

    textarea().blur();
    fireEvent.keyDown(document.body, { key: "Escape" });
    expect(screen.queryByText(/\/help — Show available slash commands./)).toBeNull();
    expect(props.onStop).not.toHaveBeenCalled();
  });

  it("leaves Escape to active IME composition", () => {
    const props = composerProps({ isWorking: true });
    render(<Composer {...props} />);
    fireEvent.compositionStart(textarea());
    fireEvent.keyDown(textarea(), { key: "Escape" });
    expect(props.onStop).not.toHaveBeenCalled();
    fireEvent.compositionEnd(textarea());
    fireEvent.keyDown(textarea(), { key: "Escape" });
    expect(props.onStop).toHaveBeenCalledTimes(1);
  });
});

describe("Composer session drafts", () => {
  beforeEach(() => {
    clearSessionDrafts();
    useChatStore.setState({ conversationId: "conv_draft" });
  });

  afterEach(() => {
    cleanup();
    clearSessionDrafts();
  });

  it("publishes unfinished text for the sidebar and clears it after send", async () => {
    render(<Composer {...composerProps()} />);

    fireEvent.change(textarea(), { target: { value: "unfinished message" } });
    await waitFor(() => expect(hasSessionDraft("conv_draft")).toBe(true));

    fireEvent.submit(textarea().closest("form")!);
    await waitFor(() => expect(hasSessionDraft("conv_draft")).toBe(false));
  });

  it("preserves an unfinished draft when a temporary session receives its real id", async () => {
    useChatStore.setState({ conversationId: "temp:draft" });
    render(<Composer {...composerProps()} />);

    fireEvent.change(textarea(), { target: { value: "draft during startup" } });
    await waitFor(() => expect(getSessionDraft("temp:draft")?.text).toBe("draft during startup"));

    act(() => useChatStore.setState({ conversationId: "conv_real" }));

    await waitFor(() => expect(textarea()).toHaveValue("draft during startup"));
    expect(getSessionDraft("temp:draft")).toBeUndefined();
    expect(getSessionDraft("conv_real")?.text).toBe("draft during startup");
  });

  it("focuses the composer on a switch unless an inline rename has focus", () => {
    render(<Composer {...composerProps()} />);
    act(() => useChatStore.setState({ conversationId: "conv_other" }));
    expect(textarea()).toHaveFocus();

    const rename = document.createElement("input");
    rename.setAttribute("data-inline-rename", "");
    document.body.append(rename);
    try {
      rename.focus();
      act(() => useChatStore.setState({ conversationId: "conv_draft" }));
      expect(rename).toHaveFocus();
    } finally {
      rename.remove();
    }
  });

  it("restores attached files when switching back to a conversation", async () => {
    render(<Composer {...composerProps()} />);
    fireEvent.change(document.querySelector('input[type="file"]') as HTMLInputElement, {
      target: { files: [new File(["hello"], "notes.txt", { type: "text/plain" })] },
    });
    expect(screen.getByText("notes.txt")).toBeTruthy();
    await waitFor(() => expect(getSessionDraft("conv_draft")?.files).toHaveLength(1));

    // The other conversation has no draft, so its composer is empty...
    act(() => useChatStore.setState({ conversationId: "conv_other" }));
    expect(screen.queryByText("notes.txt")).toBeNull();

    // ...and switching back re-arms the saved attachment as a chip.
    act(() => useChatStore.setState({ conversationId: "conv_draft" }));
    await waitFor(() => expect(screen.getByText("notes.txt")).toBeTruthy());
  });
});

/** The open session's auto-wake listener, as ChatPage mounts it for an asleep, wakeable sandbox. */
function PrewarmWakeListener({ sessionId }: { sessionId: string }) {
  useSandboxAutoWake(sessionId, true, () => void wakeSandboxSession(sessionId));
  return null;
}

describe("Composer sandbox prewarm", () => {
  beforeEach(() => {
    clearSessionDrafts();
    localStorage.removeItem("omnigent:prompt-history:conv_prewarm");
    useChatStore.setState({ conversationId: "conv_prewarm" });
  });

  afterEach(() => {
    cleanup();
    clearSessionDrafts();
    localStorage.removeItem("omnigent:prompt-history:conv_prewarm");
    vi.restoreAllMocks();
  });

  it("wakes the sandbox only once a new prompt is typed past five characters", async () => {
    const retry = vi.spyOn(sessionsApi, "retrySession").mockResolvedValue({ queued: false });
    setSessionDraft("conv_prewarm", { text: "A saved draft from yesterday", files: [] });
    localStorage.setItem(
      "omnigent:prompt-history:conv_prewarm",
      JSON.stringify(["An older prompt in this session"]),
    );
    render(
      <>
        <PrewarmWakeListener sessionId="conv_prewarm" />
        <Composer {...composerProps()} />
      </>,
    );
    // Viewing a restored draft or a recalled prompt leaves the sandbox asleep.
    await waitFor(() => expect(textarea()).toHaveValue("A saved draft from yesterday"));
    fireEvent.change(textarea(), { target: { value: "" } });
    fireEvent.keyDown(textarea(), { key: "ArrowUp" });
    expect(textarea()).toHaveValue("An older prompt in this session");
    fireEvent.change(textarea(), { target: { value: "Hello" } });
    expect(retry).not.toHaveBeenCalled();

    fireEvent.change(textarea(), { target: { value: "Hello!" } });
    expect(retry).toHaveBeenCalledExactlyOnceWith("conv_prewarm");
    // Once that request settles, further typing in the same draft doesn't ask again.
    await act(async () => {});
    fireEvent.change(textarea(), { target: { value: "Hello! Pick up the" } });
    expect(retry).toHaveBeenCalledTimes(1);
    expect(textarea()).toHaveValue("Hello! Pick up the");
  });

  it("wakes for a typed command the runner handles, not one the browser answers", async () => {
    const retry = vi.spyOn(sessionsApi, "retrySession").mockResolvedValue({ queued: false });
    render(
      <>
        <PrewarmWakeListener sessionId="conv_prewarm" />
        <Composer {...composerProps()} />
      </>,
    );
    for (const value of ["/conte", "/context", "/context "]) {
      fireEvent.change(textarea(), { target: { value } });
    }
    expect(retry).not.toHaveBeenCalled();

    fireEvent.change(textarea(), { target: { value: "/compact the transcript" } });
    expect(retry).toHaveBeenCalledExactlyOnceWith("conv_prewarm");
  });

  it("wakes for a browser-only command typed beside an attachment, which sends as a message", () => {
    const retry = vi.spyOn(sessionsApi, "retrySession").mockResolvedValue({ queued: false });
    render(
      <>
        <PrewarmWakeListener sessionId="conv_prewarm" />
        <Composer {...composerProps()} />
      </>,
    );
    fireEvent.change(document.querySelector('input[type="file"]') as HTMLInputElement, {
      target: { files: [new File(["hello"], "notes.txt", { type: "text/plain" })] },
    });
    fireEvent.change(textarea(), { target: { value: "/context" } });
    expect(retry).toHaveBeenCalledExactlyOnceWith("conv_prewarm");
  });
});

describe("Composer starting-session cancellation", () => {
  beforeEach(() => {
    clearSessionDrafts();
    setComposerState({
      conversationId: "temp:cancel_initial",
      blocks: [],
      failedSendDraft: null,
      pendingUserMessages: [],
      queuedMessages: [],
    });
  });

  afterEach(() => {
    cleanup();
    clearSessionDrafts();
    setComposerState({ pendingUserMessages: [] });
  });

  it.each(["button", "Escape"])(
    "keeps Interrupt available with a typed draft and cancels using %s",
    (trigger) => {
      const props = composerProps({
        status: "streaming",
        isWorking: true,
        disabled: true,
        unreachable: true,
        permissionLevel: 1,
        sendDisabledReason: "Starting the session…",
      });
      render(<Composer {...props} />);

      fireEvent.change(textarea(), { target: { value: "a correction while choosing a model" } });
      expect(screen.getByRole("button", { name: "Interrupt" })).toBeEnabled();
      fireEvent.keyDown(textarea(), { key: "Enter" });
      expect(props.onSend).not.toHaveBeenCalled();
      expect(props.onStop).not.toHaveBeenCalled();

      if (trigger === "button") {
        fireEvent.click(screen.getByRole("button", { name: "Interrupt" }));
      } else {
        fireEvent.keyDown(textarea(), { key: "Escape" });
      }

      expect(props.onStop).toHaveBeenCalledOnce();
      expect(props.onSend).not.toHaveBeenCalled();
      expect(textarea()).toHaveValue("a correction while choosing a model");
    },
  );

  it.each(["button", "Escape"])(
    "keeps Interrupt available after real-ID promotion with a typed draft using %s",
    (trigger) => {
      setComposerState({
        conversationId: "conv_initial_model_pending",
        sessionStatus: "idle",
        pendingUserMessages: [
          {
            tempId: "pend_initial",
            content: [{ type: "input_text", text: "original task" }],
            initialDraft: { text: "original task", files: [] },
          },
        ],
      });
      const props = composerProps({ status: "idle", isWorking: true });
      render(<Composer {...props} />);
      fireEvent.change(textarea(), { target: { value: "corrected task" } });
      expect(screen.getByRole("button", { name: "Interrupt" })).toBeEnabled();

      if (trigger === "button") {
        fireEvent.click(screen.getByRole("button", { name: "Interrupt" }));
      } else {
        fireEvent.keyDown(textarea(), { key: "Escape" });
      }

      expect(props.onStop).toHaveBeenCalledOnce();
      expect(props.onSend).not.toHaveBeenCalled();
      expect(textarea()).toHaveValue("corrected task");
    },
  );
});

describe("Composer growth layout", () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("shares the responsive chat width with its workspace controls", () => {
    render(<Composer {...composerProps()} />);

    const card = textarea().closest("[data-composer-card]");
    const workspace = screen.getByTestId("composer-workspace-controls").parentElement;
    for (const element of [card, workspace]) {
      expect(element).toHaveClass("w-full", ...CHAT_COLUMN_WIDTH.split(" "));
      expect(element).not.toHaveClass("max-w-[720px]");
    }
  });

  it("keeps multiline growth in layout instead of offsetting the form over the transcript", () => {
    render(<Composer {...composerProps()} />);
    const ta = textarea();
    const form = ta.closest("form");
    expect(form).not.toBeNull();

    const originalGetComputedStyle = window.getComputedStyle.bind(window);
    vi.spyOn(window, "getComputedStyle").mockImplementation((element, pseudoElt) => {
      if (element === ta) {
        return {
          lineHeight: "20px",
          paddingTop: "0px",
          paddingBottom: "0px",
          minHeight: "0px",
        } as CSSStyleDeclaration;
      }
      return originalGetComputedStyle(element, pseudoElt);
    });
    Object.defineProperty(ta, "scrollHeight", {
      configurable: true,
      get: () => 220,
    });

    fireEvent.change(ta, { target: { value: "one\ntwo\nthree\nfour" } });

    expect(ta.style.height).toBe("200px");
    expect(form?.style.marginTop).toBe("");
  });

  it("keeps long drafts scrollable without showing a native scrollbar", () => {
    render(<Composer {...composerProps()} />);

    const ta = textarea();
    expect(ta).toHaveClass(
      "overflow-y-auto",
      "[scrollbar-width:none]",
      "[&::-webkit-scrollbar]:hidden",
    );
    expect(ta.parentElement).toHaveClass("overflow-hidden");
  });

  it("publishes mobile overlay height only when it changes and clears it on unmount", () => {
    const mediaQuery = window.matchMedia("(max-width: 1180.98px)");
    vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
      ...mediaQuery,
      media: query,
      matches: query === "(max-width: 1180.98px)",
    }));
    let height = 48;
    const getRect = HTMLElement.prototype.getBoundingClientRect;
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (
      this: HTMLElement,
    ) {
      return this instanceof HTMLFormElement
        ? { ...getRect.call(this), height }
        : getRect.call(this);
    });
    let notifyResize = () => {};
    const disconnect = vi.fn();
    const OriginalObserver = ResizeObserver;
    vi.stubGlobal(
      "ResizeObserver",
      class extends OriginalObserver {
        constructor(callback: ResizeObserverCallback) {
          super(callback);
          this.observe = (element) => {
            if (element instanceof HTMLFormElement) {
              notifyResize = () => callback([], this);
              this.disconnect = disconnect;
            }
          };
        }
      },
    );
    onTestFinished(() => {
      vi.unstubAllGlobals();
    });
    const onGrowth = vi.fn();
    const view = render(
      <div data-chat-surface data-testid="chat-surface">
        <Composer {...composerProps({ onViewportShrinkPinScroll: onGrowth })} />
      </div>,
    );
    const surface = screen.getByTestId("chat-surface");
    expect(surface.style.getPropertyValue("--session-composer-height")).toBe("48px");
    onGrowth.mockClear();
    act(notifyResize);
    expect(onGrowth).not.toHaveBeenCalled();
    height = 112;
    act(notifyResize);
    expect(surface.style.getPropertyValue("--session-composer-height")).toBe("112px");
    expect(onGrowth).toHaveBeenCalledOnce();
    act(notifyResize);
    expect(onGrowth).toHaveBeenCalledOnce();

    // Shown over a full screen space and back, it measures the form it now renders.
    const popover = document.createElement("div");
    document.body.append(popover);
    onTestFinished(() => popover.remove());
    const props = composerProps({ onViewportShrinkPinScroll: onGrowth });
    view.rerender(
      <div data-chat-surface data-testid="chat-surface">
        <Composer {...props} portalTarget={popover} />
      </div>,
    );
    expect(surface.style.getPropertyValue("--session-composer-height")).toBe("");
    view.rerender(
      <div data-chat-surface data-testid="chat-surface">
        <Composer {...props} portalTarget={null} />
      </div>,
    );
    expect(surface.style.getPropertyValue("--session-composer-height")).toBe("112px");
    height = 160;
    act(notifyResize);
    expect(surface.style.getPropertyValue("--session-composer-height")).toBe("160px");

    disconnect.mockClear();
    view.unmount();
    expect(disconnect).toHaveBeenCalledOnce();
    expect(surface.style.getPropertyValue("--session-composer-height")).toBe("");
  });
});

describe("Composer send shortcut", () => {
  it("preserves list indentation when sending auto-formatted bullets", () => {
    const props = composerProps();
    render(<Composer {...props} />);
    const input = textarea();
    fireEvent.change(input, { target: { value: "-" } });
    input.setSelectionRange(1, 1);
    fireEvent.keyDown(input, { key: " " });
    expect(input).toHaveValue("  - ");
    fireEvent.change(input, { target: { value: input.value + "First" } });
    input.setSelectionRange(input.value.length, input.value.length);
    fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
    fireEvent.change(input, { target: { value: input.value + "Second" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(props.onSend).toHaveBeenCalledWith("  - First\n  - Second", undefined);
  });

  beforeEach(() => {
    localStorage.clear();
    clearSessionDrafts();
    setComposerState({
      conversationId: "conv_shortcut",
      skills: [{ name: "deslop", description: "Remove AI slop" }],
    });
  });

  afterEach(() => {
    cleanup();
    localStorage.clear();
    clearSessionDrafts();
  });

  it("keeps Enter and the legacy Mod+Enter alias in default mode", () => {
    const onSend = vi.fn();
    render(<Composer {...composerProps({ onSend })} />);
    fireEvent.change(textarea(), { target: { value: "legacy alias" } });
    fireEvent.keyDown(textarea(), { key: "Enter", metaKey: true });
    expect(onSend).toHaveBeenCalledWith("legacy alias", undefined);

    fireEvent.change(textarea(), { target: { value: "default shortcut" } });
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(onSend).toHaveBeenLastCalledWith("default shortcut", undefined);
  });

  it.each([
    [false, "metaKey"],
    [false, "ctrlKey"],
    [true, "metaKey"],
    [true, "ctrlKey"],
  ] as const)(
    "steers the draft and backlog with Always steer off (alternate send: %s, modifier: %s)",
    (alternate, modifier) => {
      localStorage.setItem(COMPOSER_SEND_SHORTCUT_STORAGE_KEY, String(alternate));
      writeAlwaysSteer(false);
      const onSend = vi.fn((text: string, files?: File[]) => {
        useChatStore.getState().enqueueMessage(text, files);
      });
      const sendQueued = vi.fn().mockResolvedValue(undefined);
      const originalState = useChatStore.getState();
      setComposerState({
        boundAgentId: "agent_shortcut",
        queuedMessages: [
          { queueId: "q_1", text: "queued first", conversationId: "conv_shortcut" },
          { queueId: "q_2", text: "queued second", conversationId: "conv_shortcut" },
        ],
        sessionStatus: "running",
        send: sendQueued,
        status: "streaming",
      });

      try {
        renderWithTooltips(
          <Composer {...composerProps({ isWorking: true, onSend, status: "streaming" })} />,
        );
        if (alternate) {
          fireEvent.change(textarea(), { target: { value: "normal draft" } });
          fireEvent.keyDown(textarea(), { key: "Enter", [modifier]: true });
          expect(sendQueued).not.toHaveBeenCalled();
          expect(useChatStore.getState().queuedMessages.map((message) => message.text)).toEqual([
            "queued first",
            "queued second",
            "normal draft",
          ]);
        }
        fireEvent.change(textarea(), { target: { value: "draft last" } });
        fireEvent.keyDown(textarea(), { key: "Enter", [modifier]: true, shiftKey: alternate });

        expect(onSend).toHaveBeenCalledWith("draft last", undefined);
        expect(sendQueued.mock.calls.map((call) => call.slice(0, 2))).toEqual([
          ["queued first", "agent_shortcut"],
          ["queued second", "agent_shortcut"],
          ...(alternate ? [["normal draft", "agent_shortcut"]] : []),
          ["draft last", "agent_shortcut"],
        ]);
        expect(onSend.mock.invocationCallOrder[0]).toBeLessThan(
          sendQueued.mock.invocationCallOrder[0]!,
        );
        expect(useChatStore.getState().queuedMessages).toEqual([]);
      } finally {
        act(() =>
          useChatStore.setState({
            boundAgentId: originalState.boundAgentId,
            queuedMessages: [],
            send: originalState.send,
            sessionStatus: originalState.sessionStatus,
            status: originalState.status,
          }),
        );
      }
    },
  );

  it.each([
    [false, "metaKey"],
    [true, "ctrlKey"],
  ] as const)(
    "asks to interrupt and send with Mod+Alt+Enter (alternate send: %s, modifier: %s)",
    (alternate, modifier) => {
      localStorage.setItem(COMPOSER_SEND_SHORTCUT_STORAGE_KEY, String(alternate));
      const onSend = vi.fn();
      renderWithTooltips(
        <Composer {...composerProps({ isWorking: true, onSend, status: "streaming" })} />,
      );
      fireEvent.change(textarea(), { target: { value: "stop, do this instead" } });
      fireEvent.keyDown(textarea(), { key: "Enter", [modifier]: true, altKey: true });

      expect(onSend).toHaveBeenCalledExactlyOnceWith(
        "stop, do this instead",
        undefined,
        undefined,
        {
          queue: false,
          interrupt: true,
        },
      );
      expect(textarea()).toHaveValue("");
    },
  );

  it("leaves the queue alone with Mod+Enter while the session's agent resolves", () => {
    writeAlwaysSteer(false);
    const error = vi.spyOn(toast, "error");
    onTestFinished(() => error.mockRestore());
    const sendQueued = vi.fn().mockResolvedValue(undefined);
    const queuedMessages = [
      {
        queueId: "q_1",
        text: "queued for its own agent",
        conversationId: "conv_shortcut",
        agentId: "agent_queued",
      },
    ];
    const originalState = useChatStore.getState();
    setComposerState({
      boundAgentId: null,
      queuedMessages,
      sessionStatus: "running",
      send: sendQueued,
      status: "streaming",
    });
    const onSend = vi.fn();

    try {
      renderWithTooltips(
        <Composer
          {...composerProps({ disabled: true, isWorking: true, onSend, status: "streaming" })}
        />,
      );
      fireEvent.keyDown(textarea(), { key: "Enter", metaKey: true });
      fireEvent.change(textarea(), { target: { value: "draft" } });
      fireEvent.keyDown(textarea(), { key: "Enter", metaKey: true });

      expect(onSend).not.toHaveBeenCalled();
      expect(sendQueued).not.toHaveBeenCalled();
      expect(useChatStore.getState().queuedMessages).toEqual(queuedMessages);
      expect(textarea()).toHaveValue("draft");
      expect(error).toHaveBeenCalledExactlyOnceWith(
        "Waiting for the session's agent. Try sending again in a moment.",
      );
    } finally {
      act(() =>
        useChatStore.setState({
          boundAgentId: originalState.boundAgentId,
          queuedMessages: [],
          send: originalState.send,
          sessionStatus: originalState.sessionStatus,
          status: originalState.status,
        }),
      );
    }
  });

  it.each([
    [false, "metaKey"],
    [false, "ctrlKey"],
    [true, "metaKey"],
    [true, "ctrlKey"],
  ] as const)(
    "queues the draft behind the turn with Always steer on (alternate send: %s, modifier: %s)",
    (alternate, modifier) => {
      localStorage.setItem(COMPOSER_SEND_SHORTCUT_STORAGE_KEY, String(alternate));
      writeAlwaysSteer(true);
      const sendNow = vi.fn().mockResolvedValue(undefined);
      const originalState = useChatStore.getState();
      setComposerState({
        boundAgentId: "agent_shortcut",
        queuedMessages: [{ queueId: "q_1", text: "queued first", conversationId: "conv_shortcut" }],
        sessionStatus: "running",
        send: sendNow,
        status: "streaming",
      });
      const onSend = vi.fn();

      try {
        renderWithTooltips(
          <Composer {...composerProps({ isWorking: true, onSend, status: "streaming" })} />,
        );
        fireEvent.change(textarea(), { target: { value: "after this turn" } });
        fireEvent.keyDown(textarea(), { key: "Enter", [modifier]: true, shiftKey: alternate });

        expect(onSend).toHaveBeenCalledExactlyOnceWith("after this turn", undefined, undefined, {
          queue: true,
        });
        expect(textarea()).toHaveValue("");
        // The existing backlog stays queued; nothing is steered into the turn.
        expect(sendNow).not.toHaveBeenCalled();
        expect(useChatStore.getState().queuedMessages.map((message) => message.text)).toEqual([
          "queued first",
        ]);

        // With nothing to queue, the chord still steers the backlog.
        fireEvent.keyDown(textarea(), { key: "Enter", [modifier]: true, shiftKey: alternate });
        expect(onSend).toHaveBeenCalledOnce();
        expect(sendNow.mock.calls.map((call) => call.slice(0, 2))).toEqual([
          ["queued first", "agent_shortcut"],
        ]);
      } finally {
        act(() =>
          useChatStore.setState({
            boundAgentId: originalState.boundAgentId,
            queuedMessages: [],
            send: originalState.send,
            sessionStatus: originalState.sessionStatus,
            status: originalState.status,
          }),
        );
      }
    },
  );

  it.each([
    [false, "{Shift>}{Enter}{/Shift}"],
    [true, "{Enter}"],
    [true, "{Shift>}{Enter}{/Shift}"],
    [false, "{Alt>}{Enter}{/Alt}"],
    [true, "{Alt>}{Enter}{/Alt}"],
  ] as const)("preserves newline input (alternate send: %s, keys: %s)", async (alternate, keys) => {
    localStorage.setItem(COMPOSER_SEND_SHORTCUT_STORAGE_KEY, String(alternate));
    const onSend = vi.fn();
    const user = userEvent.setup();
    render(<Composer {...composerProps({ onSend })} />);
    await user.type(textarea(), "first" + keys + "second");
    expect(textarea().value).toBe("first\nsecond");
    expect(onSend).not.toHaveBeenCalled();
  });

  it("uses Mod+Enter after the alternate preference is restored", () => {
    localStorage.setItem(COMPOSER_SEND_SHORTCUT_STORAGE_KEY, "true");
    const onSend = vi.fn();
    render(<Composer {...composerProps({ onSend })} />);
    fireEvent.change(textarea(), { target: { value: "alternate shortcut" } });

    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(onSend).not.toHaveBeenCalled();

    fireEvent.keyDown(textarea(), { key: "Enter", metaKey: true });
    expect(onSend.mock.calls[0]?.[0]).toBe("alternate shortcut");
  });

  it("shows the alternate Send shortcut in the button tooltip", async () => {
    localStorage.setItem(COMPOSER_SEND_SHORTCUT_STORAGE_KEY, "true");
    render(<Composer {...composerProps()} />);
    fireEvent.change(textarea(), { target: { value: "ready to send" } });

    fireEvent.pointerMove(screen.getByRole("button", { name: "Send" }), {
      pointerType: "mouse",
    });
    const tooltip = await screen.findByRole("tooltip");

    expect(within(tooltip).getByText("Send")).toBeInTheDocument();
    expect(tooltip).toHaveClass("menu-surface", "bg-popover", "text-popover-foreground");
    expect(tooltip).not.toHaveClass("bg-slate-900", "text-slate-100");
    expect(tooltipKeys(tooltip)).toEqual(["Ctrl", "↵"]);
  });

  it("keeps Enter native and hides its hint in the mobile layout", () => {
    const restoreViewport = forceMobileViewport();
    const onSend = vi.fn();
    try {
      render(<Composer {...composerProps({ onSend })} />);
      fireEvent.change(textarea(), { target: { value: "/des" } });
      fireEvent.keyDown(textarea(), { key: "Enter" });
      expect(textarea().value).toBe("/des");
      expect(onSend).not.toHaveBeenCalled();

      fireEvent.focus(screen.getByRole("button", { name: "Send" }));
      expect(screen.queryByRole("tooltip")).toBeNull();
    } finally {
      restoreViewport();
    }
  });

  it("leaves plain Enter as a newline in the mobile layout, even with no menu open", async () => {
    // Touch keyboards own the send action (the on-screen button), so Enter in
    // the mobile layout must stay a plain newline, as in the landing composer.
    const restoreViewport = forceMobileViewport();
    const onSend = vi.fn();
    try {
      const user = userEvent.setup();
      render(<Composer {...composerProps({ onSend })} />);
      await user.type(textarea(), "first{Enter}second");
      expect(textarea().value).toBe("first\nsecond");
      expect(onSend).not.toHaveBeenCalled();
    } finally {
      restoreViewport();
    }
  });

  it("sends on plain Enter in a desktop app window narrower than the mobile breakpoint", () => {
    // The desktop app keeps the desktop layout when narrow, so Enter stays the send key.
    const restoreViewport = forceMobileViewport();
    vi.stubGlobal("omnigentDesktop", { kind: "electron" });
    const onSend = vi.fn();
    try {
      render(<Composer {...composerProps({ onSend })} />);
      fireEvent.change(textarea(), { target: { value: "narrow window" } });
      fireEvent.keyDown(textarea(), { key: "Enter" });
      expect(onSend).toHaveBeenCalledWith("narrow window", undefined);
    } finally {
      vi.unstubAllGlobals();
      restoreViewport();
    }
  });

  it("keeps plain Enter completion while Mod+Enter bypasses an open slash menu", () => {
    localStorage.setItem(COMPOSER_SEND_SHORTCUT_STORAGE_KEY, "true");
    const onSend = vi.fn();
    render(<Composer {...composerProps({ onSend })} />);
    fireEvent.change(textarea(), { target: { value: "/des" } });

    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(textarea().value).toBe("/deslop ");
    expect(onSend).not.toHaveBeenCalled();

    fireEvent.change(textarea(), { target: { value: "/des" } });
    fireEvent.keyDown(textarea(), { key: "Enter", ctrlKey: true });
    expect(onSend.mock.calls[0]?.[0]).toBe("/des");
  });
});

describe("Composer Claude goal control", () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("sends the completion condition as a Claude /goal command", async () => {
    const onSend = vi.fn();
    useChatStore.setState({ conversationId: "conv_polly" });
    renderWithTooltips(<Composer {...composerProps({ onSend, showClaudeGoalControl: true })} />);

    fireEvent.keyDown(screen.getByRole("button", { name: "Add" }), { key: "ArrowDown" });
    fireEvent.click(screen.getByTestId("composer-goal-action"));
    await screen.findByTestId("goal-condition");
    fireEvent.change(screen.getByTestId("goal-condition"), {
      target: { value: "  Finish the implementation and pass tests  " },
    });
    fireEvent.click(screen.getByTestId("goal-start"));

    expect(onSend).toHaveBeenCalledWith("/goal Finish the implementation and pass tests");
  });
});

describe("Composer goal slash command", () => {
  const goalSessions = [
    ["codex-native", { showGoalControl: true }],
    ["codex", { showPollyCodexGoalControl: true }],
    ["claude-sdk", { showClaudeGoalControl: true }],
  ] as const;

  beforeEach(() => {
    setComposerState({ conversationId: "conv_goal", sessionHarness: "codex-native", skills: [] });
    vi.mocked(getGoal).mockResolvedValue({ goal: null });
  });

  afterEach(() => {
    cleanup();
    vi.mocked(getGoal).mockReset();
    vi.restoreAllMocks();
  });

  it.each(goalSessions)(
    "opens the existing Goal dialog for bare /goal in %s",
    async (sessionHarness, controls) => {
      const onSend = vi.fn();
      const onSendSlashCommand = vi.fn();
      useChatStore.setState({ sessionHarness });
      renderWithTooltips(
        <Composer {...composerProps({ onSend, onSendSlashCommand, ...controls })} />,
      );
      fireEvent.change(textarea(), { target: { value: "/goal" } });
      fireEvent.click(screen.getByRole("button", { name: "Send" }));
      expect(await screen.findByRole("dialog", { name: "Goal" })).toBeInTheDocument();
      expect(onSend).not.toHaveBeenCalled();
      expect(onSendSlashCommand).not.toHaveBeenCalled();
      expect(textarea().value).toBe("");
    },
  );

  it.each(
    goalSessions.flatMap(([sessionHarness, controls]) =>
      ["goal", "Goal"].map((name) => ({ sessionHarness, controls, name })),
    ),
  )(
    "opens Goal from the $sessionHarness slash menu with a $name skill",
    async ({ sessionHarness, controls, name }) => {
      const onSend = vi.fn();
      const onSendSlashCommand = vi.fn();
      setComposerState({
        sessionHarness,
        skills: [{ name, description: "Project goal skill", display_name: "Project goal" }],
      });
      renderWithTooltips(
        <Composer {...composerProps({ onSend, onSendSlashCommand, ...controls })} />,
      );
      fireEvent.change(textarea(), { target: { value: "/go" } });
      if (sessionHarness === "codex-native") {
        expect(
          screen.getByRole("button", { name: (label) => label.startsWith(`$${name}`) }),
        ).toBeInTheDocument();
      } else {
        expect(screen.getAllByTestId(/^slash-menu-item-goal$/i)).toHaveLength(1);
        expect(screen.queryByText("Project goal skill")).toBeNull();
      }
      fireEvent.click(
        screen.getByRole("button", { name: /^\/goal\s*View or set the goal for this session$/ }),
      );
      expect(await screen.findByRole("dialog", { name: "Goal" })).toBeInTheDocument();
      expect(onSend).not.toHaveBeenCalled();
      expect(onSendSlashCommand).not.toHaveBeenCalled();
      expect(textarea().value).toBe("");
    },
  );

  it.each(
    goalSessions.flatMap(([sessionHarness, controls]) =>
      [
        [
          "/goal Finish the implementation and pass all tests",
          "/goal Finish the implementation and pass all tests",
        ],
        ["/Goal Fix CI", "/goal Fix CI"],
        ["/goal\nFix CI", "/goal Fix CI"],
      ].map(([text, sent]) => ({ sessionHarness, controls, text, sent })),
    ),
  )(
    "sends $text as canonical plaintext in $sessionHarness",
    ({ sessionHarness, controls, text, sent }) => {
      const onSend = vi.fn();
      const onSendSlashCommand = vi.fn();
      useChatStore.setState({ sessionHarness });
      renderWithTooltips(
        <Composer {...composerProps({ onSend, onSendSlashCommand, ...controls })} />,
      );
      fireEvent.change(textarea(), {
        target: { value: text },
      });
      // Submission matches the built-in in any case, so the tint paints the token as typed.
      const typed = text.split(/\s+/)[0]!;
      expect(textarea()).toHaveAttribute("data-slash-command", "true");
      expect(within(screen.getByTestId("composer-highlight-overlay")).getByText(typed)).toHaveClass(
        COMMAND_TOKEN_CLASS,
      );
      fireEvent.click(screen.getByRole("button", { name: "Send" }));
      expect(onSend.mock.calls[0]?.[0]).toBe(sent);
      expect(onSendSlashCommand).not.toHaveBeenCalled();
      expect(screen.queryByRole("dialog", { name: "Goal" })).toBeNull();
    },
  );

  it.each(["goal", "Goal"])("keeps the %s skill available mid-sentence", (name) => {
    const onSend = vi.fn();
    const onSendSlashCommand = vi.fn();
    setComposerState({
      sessionHarness: "codex",
      skills: [{ name, description: "Project goal skill" }],
    });
    renderWithTooltips(
      <Composer
        {...composerProps({ onSend, onSendSlashCommand, showPollyCodexGoalControl: true })}
      />,
    );

    fireEvent.change(textarea(), { target: { value: "please /go" } });
    expect(screen.getByTestId(`slash-menu-item-${name}`)).toHaveTextContent("Project goal skill");
    expect(screen.getByText("Skills")).toBeVisible();
    expect(screen.queryByText("Commands")).toBeNull();
    fireEvent.keyDown(textarea(), { key: "Tab" });

    expect(textarea()).toHaveValue(`please /${name} `);
    expect(onSend).not.toHaveBeenCalled();
    expect(onSendSlashCommand).not.toHaveBeenCalled();
  });

  it("keeps a longer goal-prefixed skill callable", () => {
    const onSend = vi.fn();
    const onSendSlashCommand = vi.fn();
    setComposerState({
      sessionHarness: "codex",
      skills: [{ name: "goal fix", description: "Project goal skill" }],
    });
    renderWithTooltips(
      <Composer
        {...composerProps({ onSend, onSendSlashCommand, showPollyCodexGoalControl: true })}
      />,
    );

    fireEvent.change(textarea(), { target: { value: "/goal fix CI" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));

    expect(onSendSlashCommand).toHaveBeenCalledWith("goal fix", "CI");
    expect(onSend).not.toHaveBeenCalled();
  });

  it.each(["/Goal Fix CI", "/goal"])(
    "keeps an attached %s draft on the ordinary message path",
    (text) => {
      const onSend = vi.fn();
      renderWithTooltips(<Composer {...composerProps({ onSend, showGoalControl: true })} />);
      fireEvent.change(document.querySelector('input[type="file"]') as HTMLInputElement, {
        target: { files: [new File(["hello"], "notes.txt", { type: "text/plain" })] },
      });

      fireEvent.change(textarea(), { target: { value: text } });
      fireEvent.click(screen.getByRole("button", { name: "Send" }));

      expect(onSend.mock.calls[0]?.[0]).toBe(text);
      expect(onSend.mock.calls[0]?.[1]).toHaveLength(1);
      expect(screen.queryByRole("dialog", { name: "Goal" })).toBeNull();
    },
  );

  it.each([
    ["/goal", ""],
    ["/goal Fix CI", "Fix CI"],
  ])("preserves a same-named skill without Goal control (%s)", (text, args) => {
    const onSend = vi.fn();
    const onSendSlashCommand = vi.fn();
    setComposerState({
      sessionHarness: "claude-sdk",
      skills: [{ name: "goal", description: "Project goal skill" }],
    });
    renderWithTooltips(<Composer {...composerProps({ onSend, onSendSlashCommand })} />);
    fireEvent.change(textarea(), { target: { value: text } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    expect(onSendSlashCommand).toHaveBeenCalledWith("goal", args);
    expect(onSend).not.toHaveBeenCalled();
    expect(screen.queryByRole("dialog", { name: "Goal" })).toBeNull();
  });
});

describe("Composer Codex goal control", () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("sends the completion condition as a Codex /goal command", async () => {
    const onSend = vi.fn();
    useChatStore.setState({ conversationId: "conv_polly" });
    renderWithTooltips(
      <Composer {...composerProps({ onSend, showPollyCodexGoalControl: true })} />,
    );

    fireEvent.keyDown(screen.getByRole("button", { name: "Add" }), { key: "ArrowDown" });
    fireEvent.click(screen.getByTestId("composer-goal-action"));
    await screen.findByTestId("goal-condition");
    expect(screen.getByText(/Codex keeps working until this condition is met/)).toBeInTheDocument();
    fireEvent.change(screen.getByTestId("goal-condition"), {
      target: { value: "  Finish the implementation and pass tests  " },
    });
    fireEvent.click(screen.getByTestId("goal-start"));

    expect(onSend).toHaveBeenCalledWith("/goal Finish the implementation and pass tests");
  });
});

describe("Composer native goal state", () => {
  const goal: GoalApiModule.Goal = {
    objective: "Finish the implementation",
    status: "active",
    tokenBudget: null,
    tokensUsed: 0,
    timeUsedSeconds: 0,
    createdAt: null,
    updatedAt: null,
  };

  afterEach(() => {
    cleanup();
    vi.mocked(getGoal).mockReset();
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it.each(["goal submission", "native activity"])(
    "reconciles %s after idle backoff even when the first read precedes setup",
    async (activity) => {
      const previousState = useChatStore.getState();
      onTestFinished(() => useChatStore.setState(previousState, true));
      vi.useFakeTimers();
      const mockGetGoal = vi.mocked(getGoal).mockResolvedValue({ available: false });
      const onSend = vi.fn();
      setComposerState({ conversationId: "conv_goal", sessionHarness: "codex-native", skills: [] });
      const props = composerProps({ showGoalControl: true, runnerOnline: true, onSend });
      const { rerender } = renderWithTooltips(<Composer {...props} />);
      await act(async () => {});
      /* oxlint-disable no-await-in-loop */
      for (const delay of [10_000, 20_000, 40_000]) {
        await act(() => vi.advanceTimersByTimeAsync(delay));
      }
      /* oxlint-enable no-await-in-loop */
      expect(mockGetGoal).toHaveBeenCalledTimes(4);
      expect(screen.queryByTestId("composer-goal-mode")).toBeNull();

      if (activity === "goal submission") {
        fireEvent.change(textarea(), { target: { value: "/Goal\nFinish the implementation" } });
        fireEvent.click(screen.getByRole("button", { name: "Send" }));
        expect(onSend).toHaveBeenCalledWith("/goal Finish the implementation", undefined);
      } else {
        rerender(
          <TooltipProvider>
            <Composer {...props} isWorking={true} status="streaming" />
          </TooltipProvider>,
        );
        expect(onSend).not.toHaveBeenCalled();
      }
      await act(async () => {});
      expect(mockGetGoal).toHaveBeenCalledTimes(5);
      await act(() => vi.advanceTimersByTimeAsync(4_999));
      expect(mockGetGoal).toHaveBeenCalledTimes(5);
      await act(() => vi.advanceTimersByTimeAsync(1));
      expect(mockGetGoal).toHaveBeenCalledTimes(6);

      mockGetGoal.mockResolvedValue({ goal });
      await act(() => vi.advanceTimersByTimeAsync(5_000));

      expect(screen.getByTestId("composer-goal-mode")).toHaveAccessibleName(
        `Goal active: ${goal.objective}`,
      );
      expect(mockGetGoal).toHaveBeenCalledTimes(7);
      expect(mockGetGoal.mock.calls.every(([, options]) => options?.strict === false)).toBe(true);
      expect(screen.queryByRole("dialog", { name: "Goal" })).toBeNull();
    },
  );

  it.each([false, undefined])(
    "keeps Goal usable with runnerOnline=%s and reconnects",
    async (runnerOnline) => {
      const mockGetGoal = vi.mocked(getGoal);
      mockGetGoal.mockResolvedValue({ goal });
      const updatedGoal = { ...goal, objective: "Finish the implementation and tests" };
      const mockSetGoal = vi
        .spyOn(await import("@/lib/goalApi"), "setGoal")
        .mockResolvedValueOnce({ goal: updatedGoal });
      useChatStore.setState({ conversationId: "conv_goal" });

      const { rerender } = renderWithTooltips(
        <Composer {...composerProps({ showGoalControl: true, runnerOnline })} />,
      );
      expect(mockGetGoal).not.toHaveBeenCalled();

      fireEvent.keyDown(screen.getByRole("button", { name: "Add" }), { key: "ArrowDown" });
      fireEvent.click(screen.getByTestId("composer-goal-action"));
      await waitFor(() =>
        expect(screen.getByTestId("goal-current")).toHaveTextContent(goal.objective),
      );
      expect(mockGetGoal).toHaveBeenCalledTimes(1);
      expect(mockGetGoal).toHaveBeenNthCalledWith(1, "conv_goal", { strict: true });
      expect(screen.queryByText(/Could not read goal/)).toBeNull();

      rerender(
        <TooltipProvider>
          <Composer
            {...composerProps({
              showGoalControl: true,
              runnerOnline: runnerOnline === false ? undefined : false,
            })}
          />
        </TooltipProvider>,
      );
      expect(mockGetGoal).toHaveBeenCalledTimes(1);
      expect(screen.getByTestId("goal-current")).toHaveTextContent(goal.objective);

      fireEvent.change(screen.getByTestId("goal-objective"), {
        target: { value: updatedGoal.objective },
      });
      fireEvent.click(screen.getByTestId("goal-save"));
      await waitFor(() =>
        expect(screen.getByTestId("goal-current")).toHaveTextContent(updatedGoal.objective),
      );
      expect(mockSetGoal).toHaveBeenCalledWith("conv_goal", {
        objective: updatedGoal.objective,
        tokenBudget: null,
        status: "active",
      });
      expect(screen.getByTestId("composer-goal-mode")).toHaveAccessibleName(
        `Goal active: ${updatedGoal.objective}`,
      );

      mockGetGoal.mockResolvedValue({ goal: updatedGoal });
      rerender(
        <TooltipProvider>
          <Composer {...composerProps({ showGoalControl: true, runnerOnline: true })} />
        </TooltipProvider>,
      );

      await waitFor(() => expect(mockGetGoal).toHaveBeenCalledTimes(3));
      expect(mockGetGoal.mock.calls.slice(1)).toEqual(
        expect.arrayContaining([
          ["conv_goal", { strict: true }],
          ["conv_goal", { strict: false }],
        ]),
      );
      expect(screen.getByTestId("goal-current")).toHaveTextContent(updatedGoal.objective);
    },
  );
});

describe("Composer slash-command menu", () => {
  beforeEach(() => {
    // Two skills so the menu has skill rows distinct from the built-ins.
    // Skills fill the textarea (with a trailing space) on selection rather
    // than executing, which lets us assert the completed value directly
    // without invoking store actions like compact().
    setComposerState({
      conversationId: "conv_test",
      skills: [
        { name: "deep-research", description: "Run a deep research sweep" },
        { name: "deslop", description: "Remove AI slop" },
      ],
    });
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    setOmnigentHostConfig({});
  });

  it("completes /new with Tab and navigates on Enter without sending", () => {
    const onNewSession = vi.fn();
    const onSend = vi.fn();
    render(<Composer {...composerProps({ onNewSession, onSend })} />);
    fireEvent.change(textarea(), { target: { value: "/n" } });
    expect(screen.getByTestId("slash-menu-item-new")).toHaveTextContent(
      "/newStart a blank session in the same project",
    );
    fireEvent.keyDown(textarea(), { key: "Tab" });
    expect(textarea()).toHaveValue("/new ");
    expect(onNewSession).not.toHaveBeenCalled();
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(onNewSession).toHaveBeenCalledOnce();
    expect(onSend).not.toHaveBeenCalled();
    expect(textarea()).toHaveValue("");
  });

  it("rejects /new arguments without navigating or sending", () => {
    const onNewSession = vi.fn();
    const onSend = vi.fn();
    render(<Composer {...composerProps({ onNewSession, onSend })} />);
    fireEvent.change(textarea(), { target: { value: "/new unexpected" } });
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(screen.getByText("/new does not accept arguments")).toBeVisible();
    expect(onNewSession).not.toHaveBeenCalled();
    expect(onSend).not.toHaveBeenCalled();
  });

  it("highlights the first match as soon as the menu opens", () => {
    // /compact is native-wrapper-only (#1139); render a native session so it
    // appears as the first built-in and is the default highlight.
    render(<Composer {...composerProps({ isNativeWrapper: true })} />);
    fireEvent.change(textarea(), { target: { value: "/" } });
    // Built-ins are inserted first, so "/compact" tops the list and is the
    // default highlight — the crux of the fix (was -1 / nothing selected).
    expect(activeRow()?.textContent).toContain("/compact");
  });

  it("Tab completes the highlighted skill into the textarea", () => {
    render(<Composer {...composerProps()} />);
    const ta = textarea();
    // "/des" narrows to the "deslop" skill (built-ins don't match "des").
    fireEvent.change(ta, { target: { value: "/des" } });
    expect(activeRow()?.textContent).toContain("/deslop");

    fireEvent.keyDown(ta, { key: "Tab" });
    // Skills fill "/name " and keep focus so the user can append args.
    expect(ta.value).toBe("/deslop ");
  });

  it.each(["/context", "/help"])("Tab only fills the %s built-in", (command) => {
    render(<Composer {...composerProps()} />);
    fireEvent.change(textarea(), { target: { value: command } });
    fireEvent.keyDown(textarea(), { key: "Tab" });
    expect(textarea()).toHaveValue(command + " ");
    expect(screen.queryByText("No usage data yet — send a message first.")).toBeNull();
  });

  it.each([
    ["claude-native", "/compact", "idle"],
    ["claude-native", "/compact preserve decisions and TODOs", "idle"],
    ["claude-sdk", "/compact", "idle"],
    ["claude-sdk", "/compact", "running"],
    ["claude-sdk", "/compact preserve decisions and TODOs", "idle"],
    ["codex-native", "/compact", "idle"],
    ["codex-native", "/compact", "running"],
    ["codex-native", "/compact", "waiting"],
    ["codex-native", "/compact extra arguments", "idle"],
    ["pi-native", "/compact", "idle"],
    ["pi-native", "/compact instructions", "idle"],
    ["pi-native", "/compact", "running"],
    ["opencode-native", "/compact", "idle"],
  ] as const)("%s handles %s (status: %s)", (harness, command, turnStatus) => {
    const { sessionHarness, status, sessionStatus } = useChatStore.getState();
    onTestFinished(() => useChatStore.setState({ sessionHarness, status, sessionStatus }));
    const previousAlwaysSteer = readAlwaysSteer();
    onTestFinished(() => writeAlwaysSteer(previousAlwaysSteer));
    writeAlwaysSteer(false);
    useChatStore.setState({
      sessionHarness: harness,
      status: turnStatus === "running" ? "streaming" : "idle",
      sessionStatus: turnStatus,
    });
    const compact = vi.spyOn(useChatStore.getState(), "compact").mockResolvedValue();
    const error = vi.spyOn(toast, "error");
    const props = composerProps({
      isNativeWrapper: harness !== "claude-sdk",
      isWorking: turnStatus !== "idle",
    });
    render(<Composer {...props} />);
    fireEvent.change(textarea(), { target: { value: "/comp" } });
    fireEvent.keyDown(textarea(), { key: "Tab" });
    expect(textarea()).toHaveValue("/compact ");
    expect(props.onSend).not.toHaveBeenCalled();
    expect(compact).not.toHaveBeenCalled();

    fireEvent.change(textarea(), { target: { value: command + " " } });
    fireEvent.keyDown(textarea(), { key: "Enter" });
    if (
      (harness === "codex-native" || harness === "claude-sdk" || harness === "pi-native") &&
      command !== "/compact"
    ) {
      expect(textarea()).toHaveValue(command + " ");
      const harnessName = {
        "codex-native": "Codex",
        "pi-native": "Pi",
        "claude-sdk": "Claude SDK",
      }[harness];
      expect(
        screen.getByText(`/compact does not accept arguments for ${harnessName}`),
      ).toBeVisible();
      expect(props.onSend).not.toHaveBeenCalled();
      expect(compact).not.toHaveBeenCalled();
      return;
    }
    expect(textarea()).toHaveValue("");
    expect(error).not.toHaveBeenCalled();
    if (harness === "opencode-native") {
      expect(compact).toHaveBeenCalledOnce();
      expect(props.onSend).not.toHaveBeenCalled();
      return;
    }
    expect(props.onSend).toHaveBeenCalledExactlyOnceWith(command);
    expect(compact).not.toHaveBeenCalled();
    fireEvent.keyDown(textarea(), { key: "ArrowUp" });
    expect(textarea()).toHaveValue(command);
  });

  it.each(["Enter", "click"])("shows a toast for busy Codex /compact via %s", (submit) => {
    const { sessionHarness, status, sessionStatus, queuedMessages } = useChatStore.getState();
    onTestFinished(() =>
      useChatStore.setState({ sessionHarness, status, sessionStatus, queuedMessages }),
    );
    const previousAlwaysSteer = readAlwaysSteer();
    writeAlwaysSteer(true);
    onTestFinished(() => writeAlwaysSteer(previousAlwaysSteer));
    useChatStore.setState({
      sessionHarness: "codex-native",
      status: "streaming",
      sessionStatus: "running",
      queuedMessages: [],
    });
    const compact = vi.spyOn(useChatStore.getState(), "compact").mockResolvedValue();
    const error = vi.spyOn(toast, "error");
    const props = composerProps({ isNativeWrapper: true, isWorking: true });
    render(<Composer {...props} />);
    fireEvent.change(textarea(), { target: { value: "/comp" } });
    fireEvent.keyDown(textarea(), { key: "Tab" });
    expect(error).not.toHaveBeenCalled();
    if (submit === "Enter") {
      fireEvent.keyDown(textarea(), { key: "Enter" });
      expect(textarea()).toHaveValue("/compact ");
    } else {
      fireEvent.change(textarea(), { target: { value: "/comp" } });
      fireEvent.click(activeRow()!);
      expect(textarea()).toHaveValue("/comp");
    }
    expect(error).toHaveBeenCalledExactlyOnceWith(
      "Compact is disabled while a chat is in progress",
      { richColors: true },
    );
    expect(compact).not.toHaveBeenCalled();
    expect(props.onSend).not.toHaveBeenCalled();
  });

  /** Render the composer for a *harness* session on a server reporting *advertised*. */
  function renderSessionComposer(
    harness: "claude-native" | "codex-native" | "claude-sdk",
    advertised: Partial<typeof FALLBACK_SERVER_INFO> | "loading",
    strict = false,
    permissionLevel: number | null = null,
  ) {
    const { sessionHarness } = useChatStore.getState();
    onTestFinished(() => useChatStore.setState({ sessionHarness }));
    useChatStore.setState({ sessionHarness: harness });
    const props = composerProps({ isNativeWrapper: harness !== "claude-sdk", permissionLevel });
    const composer = (
      <CapabilitiesProvider
        info={advertised === "loading" ? "loading" : { ...FALLBACK_SERVER_INFO, ...advertised }}
      >
        <Composer {...props} />
      </CapabilitiesProvider>
    );
    // StrictMode replays effects the way the development app does.
    render(strict ? <StrictMode>{composer}</StrictMode> : composer);
    return props;
  }

  function renderClearComposer(
    harness: "claude-native" | "codex-native" | "claude-sdk",
    advertised: Partial<typeof FALLBACK_SERVER_INFO> | "loading",
  ) {
    const props = renderSessionComposer(harness, advertised);
    const clearContext = vi.spyOn(useChatStore.getState(), "clearContext").mockResolvedValue();
    fireEvent.change(textarea(), { target: { value: "/cle" } });
    return { clearContext, onSend: props.onSend };
  }

  // Which harness and server combinations offer /clear is unit-tested on
  // composerOffersClear (ChatPage.test.ts); these cover the composer's entry points.
  const sdkClear = { session_event_types: ["message", "clear"], session_claude_sdk_clear: true };
  it.each([
    ["claude-native", "the menu", { session_event_types: ["message", "clear"] }, null],
    ["claude-sdk", "the menu", sdkClear, null],
    ["claude-sdk", "a typed command", sdkClear, null],
    ["claude-sdk", "a typed command", sdkClear, "Stop the current turn before running /clear."],
  ] as const)(
    "%s /clear from %s runs the clear control when the server accepts it (refused: %s)",
    async (harness, entry, advertised, refusal) => {
      const { clearContext, onSend } = renderClearComposer(harness, advertised);
      if (refusal !== null) clearContext.mockRejectedValueOnce(new Error(refusal));
      if (entry === "the menu") {
        fireEvent.click(screen.getByTestId("slash-menu-item-clear"));
      } else {
        fireEvent.change(textarea(), { target: { value: "/clear" } });
        fireEvent.keyDown(textarea(), { key: "Enter" });
      }
      expect(clearContext).toHaveBeenCalledOnce();
      // Refused or not, /clear is never sent to the agent as text.
      expect(onSend).not.toHaveBeenCalled();
      if (refusal !== null) expect(await screen.findByText(refusal)).toBeVisible();
    },
  );

  it.each([
    // An older server lists "clear" for native sessions but can't clear claude-sdk.
    ["claude-sdk", { session_event_types: ["message", "clear"] }],
    ["claude-native", "loading"],
  ] as const)("%s sends a typed /clear as text when server info is %o", (harness, advertised) => {
    const { clearContext, onSend } = renderClearComposer(harness, advertised);
    expect(screen.queryByTestId("slash-menu-item-clear")).toBeNull();
    fireEvent.change(textarea(), { target: { value: "/clear" } });
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(clearContext).not.toHaveBeenCalled();
    expect(onSend).toHaveBeenCalledExactlyOnceWith("/clear", undefined);
  });

  const savedLoop = {
    timerId: "st_loop",
    fireAt: "2026-11-25T10:05:00+00:00",
    intervalSeconds: 300,
    replacedTimerId: null,
  };
  function renderLoopComposer(
    harness: "claude-native" | "claude-sdk" | "codex-native",
    advertised: Partial<typeof FALLBACK_SERVER_INFO> | "loading",
    running: string | null = null,
    strict = false,
    permissionLevel: number | null = null,
  ) {
    const props = renderSessionComposer(harness, advertised, strict, permissionLevel);
    const stopLoop = vi.spyOn(sessionTimersApi, "stopSessionLoop").mockResolvedValue(running);
    const cancelTimer = vi.spyOn(sessionTimersApi, "cancelSessionTimer").mockResolvedValue(true);
    const setTimer = vi.spyOn(sessionTimersApi, "setSessionTimer").mockResolvedValue(savedLoop);
    const sendPrompt = vi.spyOn(sessionTimersApi, "sendLoopPrompt").mockResolvedValue(undefined);
    return { stopLoop, cancelTimer, setTimer, sendPrompt, onSend: props.onSend };
  }
  const savesTimers = { session_timers: true, session_loops: true, session_loop_creation: true };
  const armed = { seconds: 300, repeat: true, note: "check CI", origin: "loop" };
  function submitLoop(text: string) {
    fireEvent.change(textarea(), { target: { value: text } });
    fireEvent.keyDown(textarea(), { key: "Enter" });
  }
  /** A promise the test settles by hand, to order overlapping commands. */
  function deferred<T>() {
    let resolve!: (value: T) => void;
    let reject!: (error: Error) => void;
    const promise = new Promise<T>((res, rej) => {
      resolve = res;
      reject = rej;
    });
    return { promise, resolve, reject };
  }

  // Which harness and server combinations offer /loop is unit-tested on
  // composerOffersLoop (ChatPage.test.ts); these cover the composer's entry points,
  // which are the same on every harness, so one native wrapper stands for all.
  it("/loop from the menu fills the command so the user types the interval and prompt", () => {
    const { setTimer, onSend } = renderLoopComposer("claude-native", savesTimers);
    fireEvent.change(textarea(), { target: { value: "/lo" } });
    fireEvent.click(screen.getByTestId("slash-menu-item-loop"));
    expect(textarea()).toHaveValue("/loop ");
    expect(setTimer).not.toHaveBeenCalled();
    expect(onSend).not.toHaveBeenCalled();
  });

  it("/loop <interval> <prompt> arms a loop-tagged timer and runs the prompt now", async () => {
    const { stopLoop, cancelTimer, setTimer, sendPrompt, onSend } = renderLoopComposer(
      "claude-native",
      savesTimers,
    );
    submitLoop("/loop 5m check CI");
    await waitFor(() => expect(setTimer).toHaveBeenCalledExactlyOnceWith("conv_test", armed));
    // The server replaces a running loop itself; nothing is listed or cancelled first.
    expect(stopLoop).not.toHaveBeenCalled();
    expect(cancelTimer).not.toHaveBeenCalled();
    expect(textarea()).toHaveValue("");
    expect(await screen.findByText(/^Loop armed: every 5m/)).toBeVisible();
    // The command itself never reaches the agent; the prompt runs once now as the
    // same loop-tagged message every tick sends, not as composer input.
    expect(sendPrompt).toHaveBeenCalledExactlyOnceWith("conv_test", "check CI");
    expect(onSend).not.toHaveBeenCalled();
  });

  it("a new /loop says when the server replaced the session's running loop", async () => {
    const { cancelTimer, setTimer } = renderLoopComposer("claude-sdk", savesTimers);
    setTimer.mockResolvedValueOnce({ ...savedLoop, replacedTimerId: "st_old" });
    submitLoop("/loop 10m check CI");
    expect(await screen.findByText(/replacing the previous loop/)).toBeVisible();
    expect(cancelTimer).not.toHaveBeenCalled();
  });

  it("/loop warns when the prompt reads as a command, which a message may not run", async () => {
    const { setTimer } = renderLoopComposer("claude-sdk", savesTimers);
    submitLoop("/loop 5m /babysit-prs");
    await waitFor(() => expect(setTimer).toHaveBeenCalledOnce());
    expect(await screen.findByText(/so it may not run as one/)).toBeVisible();
  });

  it.each([
    ["one loop", "st_old", "Loop stopped."],
    ["no loop", null, "No loop is running in this session."],
  ] as const)(
    "/loop stop asks the server to stop the session's loop (%s)",
    async (_, running, hint) => {
      const { stopLoop, setTimer, onSend } = renderLoopComposer("claude-sdk", savesTimers, running);
      submitLoop("/loop stop");
      expect(await screen.findByText(hint)).toBeVisible();
      expect(stopLoop).toHaveBeenCalledExactlyOnceWith("conv_test");
      expect(setTimer).not.toHaveBeenCalled();
      expect(onSend).not.toHaveBeenCalled();
    },
  );

  it("an editor stops the shared loop with creation disabled", async () => {
    const { stopLoop, setTimer, sendPrompt, onSend } = renderLoopComposer(
      "claude-sdk",
      { ...savesTimers, session_loop_creation: false },
      "st_other",
      false,
      2,
    );
    stopLoop.mockResolvedValueOnce("st_other").mockResolvedValue(null);
    submitLoop("/loop stop");
    expect(await screen.findByText("Loop stopped.")).toBeVisible();
    expect(stopLoop).toHaveBeenCalledExactlyOnceWith("conv_test");
    submitLoop("/loop stop");
    expect(await screen.findByText("No loop is running in this session.")).toBeVisible();
    expect(setTimer).not.toHaveBeenCalled();
    expect(sendPrompt).not.toHaveBeenCalled();
    expect(onSend).not.toHaveBeenCalled();
  });

  it("clears only a quoted /loop's text when it is sent from an earlier field", async () => {
    const { sessionHarness } = useChatStore.getState();
    onTestFinished(() => useChatStore.setState({ sessionHarness }));
    // The quoted draft is saved per session; later tests reuse this session.
    onTestFinished(clearSessionDrafts);
    useChatStore.setState({ sessionHarness: "claude-sdk" });
    const stopLoop = vi.spyOn(sessionTimersApi, "stopSessionLoop").mockResolvedValue("st_old");
    const ref = createRef<ComponentRef<typeof Composer>>();
    const props = composerProps({ isNativeWrapper: false });
    render(
      <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, ...savesTimers }}>
        <Composer {...props} ref={ref} />
      </CapabilitiesProvider>,
    );
    fireEvent.change(textarea(), { target: { value: "My context" } });
    act(() => ref.current?.appendReplyQuote("Use the filler pattern"));
    fireEvent.change(textarea(), { target: { value: "/loop stop" } });
    const earlier = screen.getByLabelText("Reply text before quote 1");
    act(() => earlier.focus());
    fireEvent.keyDown(earlier, { key: "Enter" });

    expect(await screen.findByText("Loop stopped.")).toBeVisible();
    expect(stopLoop).toHaveBeenCalledExactlyOnceWith("conv_test");
    expect(props.onSend).not.toHaveBeenCalled();
    expect(earlier).toHaveValue("My context");
    expect(screen.getByTestId("composer-reply-quote")).toHaveTextContent("Use the filler pattern");
    expect(textarea()).toHaveValue("");
  });

  it.each(["delivered", "refused"] as const)(
    "/loop stop waits for the save, not the first prompt (%s)",
    async (outcome) => {
      const { stopLoop, setTimer, sendPrompt, cancelTimer } = renderLoopComposer(
        "claude-sdk",
        savesTimers,
        "st_loop",
      );
      const arming = deferred<typeof savedLoop>();
      const firstPrompt = deferred<void>();
      onTestFinished(() => act(async () => firstPrompt.resolve()));
      setTimer.mockImplementationOnce(() => arming.promise);
      sendPrompt.mockImplementationOnce(() => firstPrompt.promise);
      submitLoop("/loop 5m check CI");
      submitLoop("/loop stop");
      // The stop has not started while the arm is still saving.
      await Promise.resolve();
      expect(setTimer).toHaveBeenCalledOnce();
      expect(stopLoop).not.toHaveBeenCalled();
      arming.resolve(savedLoop);
      await waitFor(() =>
        expect(sendPrompt).toHaveBeenCalledExactlyOnceWith("conv_test", "check CI"),
      );
      // Delivery is still pending, but the saved timer can already be stopped.
      await waitFor(() => expect(stopLoop).toHaveBeenCalledExactlyOnceWith("conv_test"));
      expect(await screen.findByText("Loop stopped.")).toBeVisible();
      await act(async () => {
        if (outcome === "delivered") firstPrompt.resolve();
        else firstPrompt.reject(new Error("The first prompt was refused"));
      });
      expect(screen.getByText("Loop stopped.")).toBeVisible();
      expect(textarea()).toHaveValue("");
      if (outcome === "refused") {
        expect(cancelTimer).toHaveBeenCalledExactlyOnceWith("conv_test", "st_loop");
      } else {
        expect(cancelTimer).not.toHaveBeenCalled();
      }
    },
  );

  it.each([false, true])(
    "a late /loop refusal preserves its replacement (remount: %s)",
    async (remount) => {
      const { setTimer, sendPrompt, cancelTimer } = renderLoopComposer("claude-sdk", savesTimers);
      const firstPrompt = deferred<void>();
      onTestFinished(() => act(async () => firstPrompt.resolve()));
      sendPrompt.mockImplementationOnce(() => firstPrompt.promise);
      submitLoop("/loop 5m check CI");
      await waitFor(() => expect(sendPrompt).toHaveBeenCalledOnce());

      if (remount) {
        cleanup();
        renderSessionComposer("claude-sdk", savesTimers);
      }
      setTimer.mockResolvedValueOnce({
        ...savedLoop,
        timerId: "st_new",
        intervalSeconds: 120,
        replacedTimerId: "st_loop",
      });
      submitLoop("/loop 2m check deploy");
      expect(await screen.findByText(/^Loop armed: every 2m/)).toBeVisible();
      expect(sendPrompt).toHaveBeenLastCalledWith("conv_test", "check deploy");

      if (remount) cleanup();
      await act(async () => firstPrompt.reject(new Error("The first prompt was refused")));
      expect(cancelTimer).toHaveBeenCalledExactlyOnceWith("conv_test", "st_loop");
      if (remount) {
        expect(getSessionDraft("conv_test")).toBeUndefined();
        expect(
          JSON.parse(sessionStorage.getItem("omnigent.sessionDrafts") ?? "{}"),
        ).not.toHaveProperty("conv_test");
        renderSessionComposer("claude-sdk", savesTimers);
      } else {
        expect(screen.getByText(/^Loop armed: every 2m/)).toBeVisible();
      }
      expect(textarea()).toHaveValue("");
    },
  );

  it("a refused /loop save cannot restore its draft over a replacement from a new composer", async () => {
    const { setTimer, sendPrompt } = renderLoopComposer("claude-sdk", savesTimers);
    const firstSave = deferred<never>();
    const replacementSave = deferred<typeof savedLoop>();
    onTestFinished(() => act(async () => replacementSave.resolve(savedLoop)));
    setTimer.mockImplementationOnce(() => firstSave.promise);
    submitLoop("/loop 5m check CI");
    await waitFor(() => expect(setTimer).toHaveBeenCalledOnce());

    cleanup();
    renderSessionComposer("claude-sdk", savesTimers);
    setTimer.mockImplementationOnce(() => replacementSave.promise);
    submitLoop("/loop 2m check deploy");
    expect(setTimer).toHaveBeenCalledOnce();

    await act(async () => firstSave.reject(new Error("The first save was refused")));
    await waitFor(() => expect(setTimer).toHaveBeenCalledTimes(2));
    await act(async () => replacementSave.resolve({ ...savedLoop, intervalSeconds: 120 }));
    expect(await screen.findByText(/^Loop armed: every 2m/)).toBeVisible();
    expect(sendPrompt).toHaveBeenCalledExactlyOnceWith("conv_test", "check deploy");
    expect(textarea()).toHaveValue("");
    expect(getSessionDraft("conv_test")).toBeUndefined();
    expect(JSON.parse(sessionStorage.getItem("omnigent.sessionDrafts") ?? "{}")).not.toHaveProperty(
      "conv_test",
    );
  });

  it("shows a /loop command's problem under the composer and arms nothing", async () => {
    // What is wrong with a command is loopCommand.test.ts's; this is where it shows.
    const typed = "/loop 90s check CI";
    const { setTimer, onSend } = renderLoopComposer("claude-sdk", savesTimers);
    submitLoop(typed);
    expect(await screen.findByText(/The shortest loop is 2m; 90s is too short\./)).toBeVisible();
    expect(setTimer).not.toHaveBeenCalled();
    expect(onSend).not.toHaveBeenCalled();
    // The typed command stays for the user to fix.
    expect(textarea()).toHaveValue(typed);
  });

  it.each(["success", "failure"])(
    "a newer /loop validation error survives an older command's %s",
    async (outcome) => {
      const { setTimer, sendPrompt, cancelTimer } = renderLoopComposer("claude-sdk", savesTimers);
      const firstPrompt = deferred<void>();
      onTestFinished(() => act(async () => firstPrompt.resolve()));
      sendPrompt.mockImplementationOnce(() => firstPrompt.promise);
      submitLoop("/loop 5m check CI");
      await waitFor(() => expect(sendPrompt).toHaveBeenCalledOnce());

      const typed = "/loop 90s check CI";
      submitLoop(typed);
      expect(screen.getByText(/The shortest loop is 2m; 90s is too short\./)).toBeVisible();
      await act(async () => {
        if (outcome === "success") firstPrompt.resolve();
        else firstPrompt.reject(new Error("The first prompt was refused"));
      });

      expect(screen.getByText(/The shortest loop is 2m; 90s is too short\./)).toBeVisible();
      expect(textarea()).toHaveValue(typed);
      expect(setTimer).toHaveBeenCalledOnce();
      expect(sendPrompt).toHaveBeenCalledOnce();
      if (outcome === "failure")
        expect(cancelTimer).toHaveBeenCalledExactlyOnceWith("conv_test", "st_loop");
      else expect(cancelTimer).not.toHaveBeenCalled();
    },
  );

  it.each([false, true])(
    "/loop shows the error and gives the command back when the timer is refused (StrictMode: %s)",
    async (strict) => {
      const { setTimer, sendPrompt, onSend } = renderLoopComposer(
        "claude-sdk",
        savesTimers,
        null,
        strict,
      );
      setTimer.mockRejectedValueOnce(
        new Error("This session is archived, so it can't take timers"),
      );
      submitLoop("/loop 5m check CI");
      expect(await screen.findByText(/archived/)).toBeVisible();
      expect(sendPrompt).not.toHaveBeenCalled();
      expect(onSend).not.toHaveBeenCalled();
      // Back in the visible composer, not parked in the session's saved draft.
      expect(textarea()).toHaveValue("/loop 5m check CI");
    },
  );

  it("/loop cancels the timer it just saved when the first run is refused", async () => {
    const { cancelTimer, sendPrompt } = renderLoopComposer("claude-sdk", savesTimers);
    sendPrompt.mockRejectedValueOnce(new Error("A session policy refused the prompt"));
    submitLoop("/loop 5m check CI");
    expect(
      await screen.findByText("A session policy refused the prompt. The loop was not armed."),
    ).toBeVisible();
    // Every tick would meet the same refusal, so nothing is left running.
    expect(cancelTimer).toHaveBeenCalledExactlyOnceWith("conv_test", "st_loop");
    expect(textarea()).toHaveValue("/loop 5m check CI");
  });

  it("/loop restores the draft and reports uncertainty without sending the first prompt", async () => {
    const { setTimer, sendPrompt, cancelTimer, onSend } = renderLoopComposer(
      "claude-sdk",
      savesTimers,
    );
    setTimer.mockRejectedValueOnce(
      new Error("The loop's status is unknown. It may be running. Use /loop stop, then re-arm it."),
    );
    submitLoop("/loop 5m check CI");
    expect(await screen.findByText(/It may be running\. Use \/loop stop/)).toBeVisible();
    expect(screen.queryByText(/^Loop armed:/)).toBeNull();
    expect(sendPrompt).not.toHaveBeenCalled();
    expect(cancelTimer).not.toHaveBeenCalled();
    expect(onSend).not.toHaveBeenCalled();
    expect(textarea()).toHaveValue("/loop 5m check CI");
  });

  it.each([
    ["timers disabled", { session_loops: true }],
    ["creation disabled", { ...savesTimers, session_loop_creation: false }],
  ])("native /loop passes through with %s while stop stays available", async (_, advertised) => {
    const { stopLoop, setTimer, onSend } = renderLoopComposer(
      "claude-native",
      advertised,
      "st_old",
    );
    fireEvent.change(textarea(), { target: { value: "/lo" } });
    expect(screen.queryByTestId("slash-menu-item-loop")).toBeNull();
    const nativeInputs = [
      "/loop 5m check CI",
      "/loop check the deploy",
      "/loop",
      "/loop list",
      "/loop status",
      "/loop list open PRs and summarize",
      "/loop stop st_other",
      "/loop stop a b",
    ];
    for (const text of nativeInputs) {
      submitLoop(text);
      expect(onSend).toHaveBeenLastCalledWith(text, undefined);
    }
    expect(setTimer).not.toHaveBeenCalled();
    submitLoop("/loop stop");
    expect(await screen.findByText("Loop stopped.")).toBeVisible();
    expect(stopLoop).toHaveBeenCalledExactlyOnceWith("conv_test");
    expect(onSend).toHaveBeenCalledTimes(nativeInputs.length);
  });

  it("/loop says when the refused first run's cleanup failed, or what it had replaced", async () => {
    const { cancelTimer, setTimer, sendPrompt } = renderLoopComposer("claude-sdk", savesTimers);
    sendPrompt.mockRejectedValue(new Error("The host for this session is offline"));
    cancelTimer.mockRejectedValueOnce(new Error("Session not found"));
    submitLoop("/loop 5m check CI");
    expect(
      await screen.findByText(/offline\. The loop could not be cancelled and may still be running/),
    ).toBeVisible();
    setTimer.mockResolvedValueOnce({ ...savedLoop, replacedTimerId: "st_old" });
    submitLoop("/loop 5m check CI");
    expect(
      await screen.findByText(/The loop was not armed\. The loop it replaced is already stopped\./),
    ).toBeVisible();
  });

  it.each([
    ["before", "This session is archived, so it can't take timers"],
    ["after", "This session is archived, so it can't take timers"],
    ["before", "The loop's status is unknown. It may be running. Use /loop stop, then re-arm it."],
    ["after", "The loop's status is unknown. It may be running. Use /loop stop, then re-arm it."],
  ])(
    "/loop restores its draft and warning when chat remounts %s refusal: %s",
    async (remount, reason) => {
      const { setTimer, sendPrompt } = renderLoopComposer("claude-sdk", savesTimers);
      const pending = deferred<never>();
      setTimer.mockImplementationOnce(() => pending.promise);
      submitLoop("/loop 5m check CI");
      await waitFor(() => expect(setTimer).toHaveBeenCalledOnce());
      // Switching to the terminal view unmounts the chat surface, composer included.
      cleanup();
      if (remount === "before") renderSessionComposer("claude-sdk", savesTimers);
      await act(async () => pending.reject(new Error(reason)));
      expect(getSessionDraft("conv_test")?.text).toBe("/loop 5m check CI");
      if (remount === "after") renderSessionComposer("claude-sdk", savesTimers);
      expect(await screen.findByText(reason)).toBeVisible();
      expect(textarea()).toHaveValue("/loop 5m check CI");
      expect(sendPrompt).not.toHaveBeenCalled();
    },
  );

  it("/loop stop shows the error and gives the command back when the stop fails", async () => {
    const { stopLoop } = renderLoopComposer("claude-sdk", savesTimers);
    stopLoop.mockRejectedValueOnce(new Error("Session not found"));
    submitLoop("/loop stop");
    expect(await screen.findByText("Session not found")).toBeVisible();
    expect(textarea()).toHaveValue("/loop stop");
  });

  it.each([false, true])(
    "/loop keeps newer input when a failure lands (remount: %s)",
    async (remount) => {
      const { setTimer } = renderLoopComposer("claude-sdk", savesTimers);
      const pending = deferred<never>();
      setTimer.mockImplementationOnce(() => pending.promise);
      submitLoop("/loop 5m check CI");
      await waitFor(() => expect(setTimer).toHaveBeenCalledOnce());
      if (remount) {
        cleanup();
        renderSessionComposer("claude-sdk", savesTimers);
      }
      fireEvent.change(textarea(), { target: { value: "something else" } });
      pending.reject(new Error("This session is archived, so it can't take timers"));
      expect(await screen.findByText(/archived/)).toBeVisible();
      expect(textarea()).toHaveValue("something else");
      expect(getSessionDraft("conv_test")?.text).toBe("something else");
    },
  );

  it("/loop gives a failed command back to its own session's draft after switching away", async () => {
    const { setTimer } = renderLoopComposer("claude-sdk", savesTimers);
    const pending = deferred<never>();
    setTimer.mockImplementationOnce(() => pending.promise);
    submitLoop("/loop 5m check CI");
    await waitFor(() => expect(setTimer).toHaveBeenCalledOnce());
    // Leaving saves the emptied composer as the session's draft.
    act(() => useChatStore.setState({ conversationId: "conv_other" }));
    pending.reject(new Error("This session is archived, so it can't take timers"));
    await waitFor(() => expect(getSessionDraft("conv_test")?.text).toBe("/loop 5m check CI"));
    // The hint and the restored text belong to the source session, not this one.
    expect(screen.queryByText(/archived/)).toBeNull();
    expect(textarea()).toHaveValue("");
    act(() => useChatStore.setState({ conversationId: "conv_test" }));
  });

  it("sends a typed /loop as text on an older server that saves timers but not loops", () => {
    const { setTimer, onSend } = renderLoopComposer("claude-native", { session_timers: true });
    expect(screen.queryByTestId("slash-menu-item-loop")).toBeNull();
    submitLoop("/loop 5m check CI");
    expect(setTimer).not.toHaveBeenCalled();
    // Claude Code's own /loop still runs on claude-native when ours is not offered.
    expect(onSend).toHaveBeenCalledExactlyOnceWith("/loop 5m check CI", undefined);
  });

  function renderRewindComposer(
    harness: "claude-native" | "claude-sdk" | "codex-native",
    advertised: Partial<typeof FALLBACK_SERVER_INFO>,
  ) {
    const prompts = vi.spyOn(sessionsApi, "fetchRewindPrompts").mockResolvedValue({
      prompts: [
        { itemId: "msg_second", text: "Add parser tests" },
        { itemId: "msg_first", text: "Write the parser" },
      ],
      olderCursor: null,
    });
    const props = renderSessionComposer(harness, advertised);
    const rewindToPrompt = vi.spyOn(useChatStore.getState(), "rewindToPrompt");
    return { prompts, rewindToPrompt, onSend: props.onSend };
  }

  // Which harnesses offer /rewind is ChatPage.test.ts's gating matrix; the
  // other /rewind cases here run claude-sdk, so this one runs the native wrapper.
  it("/rewind lists the prompts and rewinds to the chosen one", async () => {
    const { prompts, rewindToPrompt, onSend } = renderRewindComposer("claude-native", {
      session_rewind: true,
    });
    rewindToPrompt.mockResolvedValue();
    fireEvent.change(textarea(), { target: { value: "/rew" } });
    fireEvent.click(screen.getByTestId("slash-menu-item-rewind"));

    const picker = await screen.findByTestId("rewind-picker");
    expect(prompts).toHaveBeenCalledWith("conv_test", expect.any(AbortSignal));
    const rows = await within(picker).findAllByTestId("rewind-prompt");
    expect(rows.map((row) => row.textContent)).toEqual(["Add parser tests", "Write the parser"]);
    fireEvent.click(rows[1]);

    expect(rewindToPrompt).toHaveBeenCalledExactlyOnceWith("msg_first");
    await waitFor(() => expect(screen.queryByTestId("rewind-picker")).toBeNull());
    expect(textarea()).toHaveValue("");
    expect(onSend).not.toHaveBeenCalled();
  });

  it("/rewind shows a failed rewind under the composer", async () => {
    const { rewindToPrompt } = renderRewindComposer("claude-sdk", { session_rewind: true });
    rewindToPrompt.mockRejectedValue(new Error("Stop the current turn before running /rewind."));
    fireEvent.change(textarea(), { target: { value: "/rewind" } });
    fireEvent.keyDown(textarea(), { key: "Enter" });
    fireEvent.click((await screen.findAllByTestId("rewind-prompt"))[0]);

    expect(await screen.findByText("Stop the current turn before running /rewind.")).toBeTruthy();
  });

  it.each(["untouched", "typed", "sent", "erased-then-left", "edited-while-downloading"] as const)(
    "/rewind fills the new session's composer when the redirect lands first (%s)",
    async (edit) => {
      onTestFinished(() => {
        clearSessionDrafts();
        useChatStore.setState({ rewindPrefill: null });
      });
      renderRewindComposer("claude-sdk", { session_rewind: true });
      let respond!: (rewound: Awaited<ReturnType<typeof sessionsApi.rewindSession>>) => void;
      vi.spyOn(sessionsApi, "rewindSession").mockReturnValue(
        new Promise((resolve) => {
          respond = resolve;
        }),
      );
      const diagram = new File(["png"], "diagram.png", { type: "image/png" });
      let downloaded!: (file: File) => void;
      const download = vi.spyOn(filesApi, "downloadSessionFile").mockReturnValue(
        new Promise((resolve) => {
          downloaded = resolve;
        }),
      );
      fireEvent.change(textarea(), { target: { value: "/rewind" } });
      fireEvent.keyDown(textarea(), { key: "Enter" });
      fireEvent.click((await screen.findAllByTestId("rewind-prompt"))[1]!);

      // The source's stream redirects before the rewind responds, so the page
      // opens the new session's composer first.
      act(() =>
        handleSessionEvent({
          type: "session_superseded",
          conversationId: "conv_test",
          targetConversationId: "conv_new",
          reason: "rewind",
        }),
      );
      expect(useChatStore.getState().redirectToConversationId).toBe("conv_new");
      cleanup();
      act(() =>
        useChatStore.setState({ conversationId: "conv_new", redirectToConversationId: null }),
      );
      const destination = composerProps();
      render(
        <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, session_rewind: true }}>
          <Composer {...destination} />
        </CapabilitiesProvider>,
      );
      expect(textarea()).toHaveValue("");
      const typedBeforeResponse = !["untouched", "edited-while-downloading"].includes(edit);
      if (typedBeforeResponse) fireEvent.change(textarea(), { target: { value: "My own words" } });
      if (edit === "sent") fireEvent.keyDown(textarea(), { key: "Enter" });
      if (edit === "erased-then-left") {
        fireEvent.change(textarea(), { target: { value: "" } });
        act(() => useChatStore.setState({ conversationId: "conv_other" }));
      }

      await act(async () =>
        respond({
          sessionId: "conv_new",
          prompt: "Write the parser",
          attachmentsIncomplete: false,
          attachments: [{ type: "input_image", fileId: "file_new", filename: "diagram.png" }],
        }),
      );
      // The text comes in while the attachment is still downloading.
      if (edit === "untouched" || edit === "edited-while-downloading") {
        await waitFor(() => expect(textarea()).toHaveValue("Write the parser"));
        expect(screen.queryByAltText("diagram.png")).toBeNull();
      }
      if (edit === "edited-while-downloading")
        fireEvent.change(textarea(), { target: { value: "Write the parser, then test it" } });
      // The attachment arrives last, while the user may be in another chat.
      await act(async () => downloaded(diagram));
      if (edit === "erased-then-left")
        act(() => useChatStore.setState({ conversationId: "conv_new" }));

      // A destination the user already touched gets neither the prompt nor its files.
      if (typedBeforeResponse) expect(download).not.toHaveBeenCalled();
      else expect(download).toHaveBeenCalledExactlyOnceWith("conv_new", "file_new", "diagram.png");
      await waitFor(() => expect(useChatStore.getState().rewindPrefill).toBeNull());
      const expected = {
        untouched: "Write the parser",
        typed: "My own words",
        sent: "",
        "erased-then-left": "",
        "edited-while-downloading": "Write the parser, then test it",
      };
      expect(textarea()).toHaveValue(expected[edit]);
      expect(destination.onSend).toHaveBeenCalledTimes(edit === "sent" ? 1 : 0);
      if (edit === "untouched") expect(screen.getByAltText("diagram.png")).toBeTruthy();
      else expect(screen.queryByAltText("diagram.png")).toBeNull();
    },
  );

  it.each([
    ["claude-sdk", {}],
    ["codex-native", { session_rewind: true }],
  ] as const)("%s sends a typed /rewind as text when server info is %o", (harness, advertised) => {
    const { prompts, onSend } = renderRewindComposer(harness, advertised);
    fireEvent.change(textarea(), { target: { value: "/rew" } });
    expect(screen.queryByTestId("slash-menu-item-rewind")).toBeNull();
    fireEvent.change(textarea(), { target: { value: "/rewind" } });
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(screen.queryByTestId("rewind-picker")).toBeNull();
    expect(prompts).not.toHaveBeenCalled();
    expect(onSend).toHaveBeenCalledExactlyOnceWith("/rewind", undefined);
  });

  it("Tab completes a match found only mid-name (exercises menuMatches, not just the render filter)", () => {
    render(<Composer {...composerProps()} />);
    const ta = textarea();
    // "slop" is a substring of "deslop" but a prefix of no command. The menu
    // render filter would show the row either way; Tab-completion reads
    // menuMatches[menuIndex], so this only completes if the keyboard-nav
    // filter is substring-based. Guards menuMatches from silently reverting
    // to prefix matching and diverging from the rendered list.
    fireEvent.change(ta, { target: { value: "/slop" } });
    expect(activeRow()?.textContent).toContain("/deslop");
    fireEvent.keyDown(ta, { key: "Tab" });
    expect(ta.value).toBe("/deslop ");
  });

  it("ranks a prefix built-in ahead of mid-string matches so a short query can't execute the wrong command", () => {
    render(<Composer {...composerProps()} />);
    const ta = textarea();
    // "/e": /effort is a prefix match; /context and /help merely contain "e".
    // Before prefix-priority ranking, /context (a no-arg builtin) was
    // highlighted first and Tab/Enter executed it — a side-effecting
    // regression. /effort must win and Tab fills it (it takes an argument).
    fireEvent.change(ta, { target: { value: "/e" } });
    expect(activeRow()?.textContent).toContain("/effort");
    fireEvent.keyDown(ta, { key: "Tab" });
    expect(ta.value).toBe("/effort ");
  });

  it("Enter completes the highlighted command instead of sending", () => {
    const onSend = vi.fn();
    render(<Composer {...composerProps({ onSend })} />);
    const ta = textarea();
    fireEvent.change(ta, { target: { value: "/des" } });

    fireEvent.keyDown(ta, { key: "Enter" });
    expect(ta.value).toBe("/deslop ");
    expect(onSend).not.toHaveBeenCalled();
    // Completion fills "/deslop " (trailing space) which closes the menu —
    // no row stays highlighted.
    expect(activeRow()).toBeNull();
  });

  it("Enter sends a normal (non-slash) message and reports the send to analytics", () => {
    const onSend = vi.fn();
    const analytics = vi.fn();
    setOmnigentHostConfig({ analytics });
    render(<Composer {...composerProps({ onSend })} />);
    const ta = textarea();
    fireEvent.change(ta, { target: { value: "hello there" } });

    fireEvent.keyDown(ta, { key: "Enter" });
    expect(onSend).toHaveBeenCalledWith("hello there", undefined);
    // Enter-key sends must emit the same telemetry as clicking Send.
    expect(analytics).toHaveBeenCalledWith({
      type: "click",
      componentId: "chat.composer.send",
      componentKind: "button",
    });
  });

  it("Enter on an empty composer neither sends nor reports a send", () => {
    const onSend = vi.fn();
    const analytics = vi.fn();
    setOmnigentHostConfig({ analytics });
    render(<Composer {...composerProps({ onSend })} />);

    // Empty draft: the Send button is disabled, so a click can't fire the
    // event — the guarded Enter path must not fire it either.
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(onSend).not.toHaveBeenCalled();
    expect(analytics).not.toHaveBeenCalled();
  });

  it("does not send when Enter confirms active IME composition", () => {
    const onSend = vi.fn();
    render(<Composer {...composerProps({ onSend })} />);
    const ta = textarea();
    fireEvent.compositionStart(ta);
    fireEvent.change(ta, { target: { value: "オムニジェント" } });

    fireEvent.keyDown(ta, { key: "Enter" });
    expect(onSend).not.toHaveBeenCalled();

    fireEvent.compositionEnd(ta);
    fireEvent.keyDown(ta, { key: "Enter" });
    expect(onSend).toHaveBeenCalledWith("オムニジェント", undefined);
  });

  it("does not send when Enter carries the IME keyCode 229 fallback", () => {
    const onSend = vi.fn();
    render(<Composer {...composerProps({ onSend })} />);
    const ta = textarea();
    fireEvent.change(ta, { target: { value: "omnigent" } });

    fireEvent.keyDown(ta, { key: "Enter", keyCode: 229 });
    expect(onSend).not.toHaveBeenCalled();

    fireEvent.keyDown(ta, { key: "Enter" });
    expect(onSend).toHaveBeenCalledWith("omnigent", undefined);
  });

  it("ArrowDown moves the highlight to the next match", () => {
    // /compact is native-wrapper-only (#1139); render a native session so the
    // first built-in is "/compact" and ArrowDown advances to "/context".
    render(<Composer {...composerProps({ isNativeWrapper: true })} />);
    const ta = textarea();
    fireEvent.change(ta, { target: { value: "/" } });
    expect(activeRow()?.textContent).toContain("/compact");

    fireEvent.keyDown(ta, { key: "ArrowDown" });
    // Second built-in entry.
    expect(activeRow()?.textContent).toContain("/context");
  });
});

describe("Composer slash-command submit routing", () => {
  // Several tests below swap the store's setModel for a vi.fn(); restore
  // the real action after each test so the mock can't bleed into later
  // tests in this file (zustand state is module-global).
  const realSetModel = useChatStore.getState().setModel;

  beforeEach(() => {
    setComposerState({
      conversationId: "conv_test",
      skills: [
        { name: "deep-research", description: "Run a deep research sweep" },
        { name: "deslop", description: "Remove AI slop" },
      ],
    });
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    useChatStore.setState({ setModel: realSetModel, sessionHarness: null });
  });

  it("routes a known skill through onSendSlashCommand with parsed args", () => {
    const onSend = vi.fn();
    const onSendSlashCommand = vi.fn();
    render(<Composer {...composerProps({ onSend, onSendSlashCommand })} />);
    const ta = textarea();
    // Trailing text after the name → menu is closed (has a space), so Enter
    // submits rather than completing the menu. Name is sent without the
    // leading slash; everything after the first token is the argument text.
    fireEvent.change(ta, { target: { value: "/deslop fix the bug" } });
    fireEvent.keyDown(ta, { key: "Enter" });

    expect(onSendSlashCommand).toHaveBeenCalledWith("deslop", "fix the bug");
    // It's a slash_command event, NOT a plaintext message.
    expect(onSend).not.toHaveBeenCalled();
  });

  it("keeps a skill in the composer while an offline Arca reconnects, then sends it", () => {
    const onSend = vi.fn();
    const onSendSlashCommand = vi.fn();
    const onShowReconnectHelp = vi.fn();
    const handlers = { onSend, onSendSlashCommand, onShowReconnectHelp };
    const { rerender } = render(
      <Composer {...composerProps({ ...handlers, unreachable: true, sendReconnectsArca: true })} />,
    );
    fireEvent.change(textarea(), { target: { value: "/deslop fix the bug" } });
    fireEvent.keyDown(textarea(), { key: "Enter" });

    expect(onSendSlashCommand).not.toHaveBeenCalled();
    expect(onSend).not.toHaveBeenCalled();
    expect(onShowReconnectHelp).toHaveBeenCalledOnce();
    expect(textarea().value).toBe("/deslop fix the bug");
    expect(screen.getByText("Send this command again once Arca is back online.")).toBeTruthy();

    // Arca is back: the same command now runs.
    rerender(<Composer {...composerProps(handlers)} />);
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(onSendSlashCommand).toHaveBeenCalledExactlyOnceWith("deslop", "fix the bug");
  });

  it.each([
    ["a skill in a native session", "/deslop fix the bug"],
    ["unknown slash text", "/foo bar"],
  ])("sends %s as a message while an offline Arca reconnects", (_kind, text) => {
    const onSend = vi.fn();
    const onShowReconnectHelp = vi.fn();
    render(
      <Composer
        {...composerProps({
          onSend,
          onShowReconnectHelp,
          unreachable: true,
          sendReconnectsArca: true,
        })}
      />,
    );
    fireEvent.change(textarea(), { target: { value: text } });
    fireEvent.keyDown(textarea(), { key: "Enter" });

    // ChatPage's onSend queues it for the host, like any other message.
    expect(onSend).toHaveBeenCalledExactlyOnceWith(text, undefined);
    expect(onShowReconnectHelp).not.toHaveBeenCalled();
    expect(screen.queryByText("Send this command again once Arca is back online.")).toBeNull();
  });

  it("doesn't steer the queue with Mod+Enter while an offline Arca reconnects", () => {
    const realSteerAll = useChatStore.getState().steerAllQueuedMessages;
    const steerAll = vi.fn();
    useChatStore.setState({ steerAllQueuedMessages: steerAll });
    try {
      const onSend = vi.fn();
      render(
        <Composer {...composerProps({ onSend, unreachable: true, sendReconnectsArca: true })} />,
      );
      fireEvent.change(textarea(), { target: { value: "hi" } });
      fireEvent.keyDown(textarea(), { key: "Enter", metaKey: true });

      expect(onSend).toHaveBeenCalledExactlyOnceWith("hi", undefined);
      expect(steerAll).not.toHaveBeenCalled();
    } finally {
      useChatStore.setState({ steerAllQueuedMessages: realSteerAll });
    }
  });

  it("keeps /clear in the composer while an offline Arca reconnects, then runs it", () => {
    const realClearContext = useChatStore.getState().clearContext;
    const clearContext = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ sessionHarness: "claude-native", clearContext });
    try {
      const onShowReconnectHelp = vi.fn();
      const info = { ...FALLBACK_SERVER_INFO, session_event_types: ["clear"] };
      const { rerender } = render(
        <CapabilitiesProvider info={info}>
          <Composer
            {...composerProps({ onShowReconnectHelp, unreachable: true, sendReconnectsArca: true })}
          />
        </CapabilitiesProvider>,
      );
      fireEvent.change(textarea(), { target: { value: "/clear" } });
      fireEvent.keyDown(textarea(), { key: "Enter" });

      expect(clearContext).not.toHaveBeenCalled();
      expect(onShowReconnectHelp).toHaveBeenCalledOnce();
      // The menu completes the command, so it stays ready to send.
      expect(textarea().value.trim()).toBe("/clear");

      rerender(
        <CapabilitiesProvider info={info}>
          <Composer {...composerProps({ onShowReconnectHelp })} />
        </CapabilitiesProvider>,
      );
      fireEvent.keyDown(textarea(), { key: "Enter" });
      expect(clearContext).toHaveBeenCalledOnce();
    } finally {
      useChatStore.setState({ clearContext: realClearContext });
    }
  });

  it("keeps /clear in the composer while the session's agent resolves", () => {
    const realClearContext = useChatStore.getState().clearContext;
    const clearContext = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ sessionHarness: "claude-native", clearContext });
    const error = vi.spyOn(toast, "error");
    try {
      const onShowReconnectHelp = vi.fn();
      const info = { ...FALLBACK_SERVER_INFO, session_event_types: ["clear"] };
      render(
        <CapabilitiesProvider info={info}>
          <Composer {...composerProps({ onShowReconnectHelp, disabled: true })} />
        </CapabilitiesProvider>,
      );
      fireEvent.change(textarea(), { target: { value: "/clear" } });
      fireEvent.keyDown(textarea(), { key: "Enter" });

      expect(clearContext).not.toHaveBeenCalled();
      expect(onShowReconnectHelp).not.toHaveBeenCalled();
      expect(error).toHaveBeenCalledExactlyOnceWith(
        "Waiting for the session's agent. Try sending again in a moment.",
      );
      expect(textarea().value.trim()).toBe("/clear");
    } finally {
      useChatStore.setState({ clearContext: realClearContext });
    }
  });

  it("routes a skill whose name contains spaces, with and without args", () => {
    // SKILL.md frontmatter names may carry spaces and parentheses; the
    // catalog's full name must match, not just the first token.
    const name = "Simplified Technical English (ASD-STE100)";
    setComposerState({
      conversationId: "conv_test",
      skills: [{ name, description: "Rewrite per ASD-STE100." }],
    });
    const onSend = vi.fn();
    const onSendSlashCommand = vi.fn();
    render(<Composer {...composerProps({ onSend, onSendSlashCommand })} />);
    const ta = textarea();
    // Menu completion leaves "/<name> " in the composer; Enter must submit it.
    fireEvent.change(ta, { target: { value: `/${name} ` } });
    fireEvent.keyDown(ta, { key: "Enter" });
    expect(onSendSlashCommand).toHaveBeenCalledExactlyOnceWith(name, "");

    fireEvent.change(ta, { target: { value: `/${name} rewrite this paragraph` } });
    fireEvent.keyDown(ta, { key: "Enter" });
    expect(onSendSlashCommand).toHaveBeenLastCalledWith(name, "rewrite this paragraph");
    expect(onSendSlashCommand).toHaveBeenCalledTimes(2);
    expect(onSend).not.toHaveBeenCalled();
  });

  it("routes a known skill whose first word is not command-shaped", () => {
    // The catalog match outranks the "/name" shape guard, so "Node.js" works.
    const name = "Node.js Best Practices";
    setComposerState({
      conversationId: "conv_test",
      skills: [{ name, description: "Idiomatic Node.js." }],
    });
    const onSend = vi.fn();
    const onSendSlashCommand = vi.fn();
    render(<Composer {...composerProps({ onSend, onSendSlashCommand })} />);
    const ta = textarea();
    fireEvent.change(ta, { target: { value: `/${name} for this module` } });
    fireEvent.keyDown(ta, { key: "Enter" });
    expect(onSendSlashCommand).toHaveBeenCalledExactlyOnceWith(name, "for this module");
    expect(onSend).not.toHaveBeenCalled();
  });

  it.each([
    ["openai-agents", { session_rewind: true, session_claude_sdk_clear: true }],
    ["claude-sdk", {}],
  ] as const)(
    "%s runs a custom /rewind or /clear when the built-in is off (server info %o)",
    (harness, advertised) => {
      useChatStore.setState({ sessionHarness: harness });
      setComposerState({
        conversationId: "conv_test",
        skills: [
          { name: "rewind", description: "Project rewind helper" },
          { name: "clear", description: "Project clear helper" },
        ],
      });
      const onSend = vi.fn();
      const onSendSlashCommand = vi.fn();
      render(
        <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, ...advertised }}>
          <Composer {...composerProps({ onSend, onSendSlashCommand })} />
        </CapabilitiesProvider>,
      );
      // A typed command, then the menu's selection (which fills "/rewind ").
      fireEvent.change(textarea(), { target: { value: "/rewind " } });
      fireEvent.keyDown(textarea(), { key: "Enter" });
      fireEvent.change(textarea(), { target: { value: "/rew" } });
      fireEvent.click(screen.getByTestId("slash-menu-item-rewind"));
      fireEvent.keyDown(textarea(), { key: "Enter" });
      fireEvent.change(textarea(), { target: { value: "/clear " } });
      fireEvent.keyDown(textarea(), { key: "Enter" });

      expect(onSendSlashCommand.mock.calls).toEqual([
        ["rewind", ""],
        ["rewind", ""],
        ["clear", ""],
      ]);
      expect(screen.queryByTestId("rewind-picker")).toBeNull();
      expect(screen.queryByText(/is not supported for this agent type/)).toBeNull();
      expect(onSend).not.toHaveBeenCalled();
    },
  );

  it("prefers a multi-word skill over a built-in matching only its first word", () => {
    const name = "Help Desk";
    setComposerState({
      conversationId: "conv_test",
      skills: [{ name, description: "Triage a support request." }],
    });
    const onSend = vi.fn();
    const onSendSlashCommand = vi.fn();
    render(<Composer {...composerProps({ onSend, onSendSlashCommand })} />);
    const ta = textarea();
    fireEvent.change(ta, { target: { value: `/${name} summarize` } });
    fireEvent.keyDown(ta, { key: "Enter" });
    expect(onSendSlashCommand).toHaveBeenCalledExactlyOnceWith(name, "summarize");
    expect(onSend).not.toHaveBeenCalled();
  });

  it("routes a known skill whose args carry slashes (paths, URLs)", () => {
    const onSend = vi.fn();
    const onSendSlashCommand = vi.fn();
    render(<Composer {...composerProps({ onSend, onSendSlashCommand })} />);
    const ta = textarea();
    // The command guard checks only the "/deslop" token, so slashes in the
    // argument text (file paths, PR URLs) must not demote the send to
    // plaintext — the regression the review bot flagged on the landing
    // matcher applies here identically since both share isSlashCommandText.
    fireEvent.change(ta, { target: { value: "/deslop fix src/foo.ts" } });
    fireEvent.keyDown(ta, { key: "Enter" });

    expect(onSendSlashCommand).toHaveBeenCalledWith("deslop", "fix src/foo.ts");
    expect(onSend).not.toHaveBeenCalled();
  });

  it("treats a path-shaped first token as plaintext, not a command", () => {
    const onSend = vi.fn();
    const onSendSlashCommand = vi.fn();
    render(<Composer {...composerProps({ onSend, onSendSlashCommand })} />);
    const ta = textarea();
    // "/etc/hosts" has a "/" inside the first token — a file path. It must
    // fall through to the plaintext path, not error as an unknown command.
    fireEvent.change(ta, { target: { value: "/etc/hosts is broken" } });
    fireEvent.keyDown(ta, { key: "Enter" });

    expect(onSendSlashCommand).not.toHaveBeenCalled();
    expect(onSend).toHaveBeenCalledWith("/etc/hosts is broken", undefined);
  });

  it("sends empty arguments for a known skill with no args", () => {
    const onSend = vi.fn();
    const onSendSlashCommand = vi.fn();
    render(<Composer {...composerProps({ onSend, onSendSlashCommand })} />);
    const ta = textarea();
    // Trailing space closes the menu so Enter submits the bare command.
    fireEvent.change(ta, { target: { value: "/deslop " } });
    fireEvent.keyDown(ta, { key: "Enter" });

    expect(onSendSlashCommand).toHaveBeenCalledWith("deslop", "");
    // Took the event path, not the plaintext fallback.
    expect(onSend).not.toHaveBeenCalled();
  });

  it("falls through to plaintext onSend for an unknown command", () => {
    const onSend = vi.fn();
    const onSendSlashCommand = vi.fn();
    render(<Composer {...composerProps({ onSend, onSendSlashCommand })} />);
    const ta = textarea();
    // No matching skill/builtin → not a slash_command; sent as a message.
    fireEvent.change(ta, { target: { value: "/not-a-real-skill" } });
    fireEvent.keyDown(ta, { key: "Enter" });

    expect(onSendSlashCommand).not.toHaveBeenCalled();
    expect(onSend).toHaveBeenCalledWith("/not-a-real-skill", undefined);
  });

  it("treats /effort as plaintext when effort controls are hidden", () => {
    const onSend = vi.fn();
    const onSendSlashCommand = vi.fn();
    render(<Composer {...composerProps({ onSend, onSendSlashCommand, showEffort: false })} />);
    const ta = textarea();
    fireEvent.change(ta, { target: { value: "/effort high" } });
    fireEvent.keyDown(ta, { key: "Enter" });

    expect(onSendSlashCommand).not.toHaveBeenCalled();
    expect(onSend).toHaveBeenCalledWith("/effort high", undefined);
  });

  it("native sessions (no onSendSlashCommand) send a known skill as plaintext", () => {
    // composerProps omits onSendSlashCommand — this models a native-terminal
    // session where the event path is disabled and the vendor TUI handles
    // the skill. The known skill must fall through to plaintext onSend.
    const onSend = vi.fn();
    render(<Composer {...composerProps({ onSend })} />);
    const ta = textarea();
    fireEvent.change(ta, { target: { value: "/deslop " } });
    fireEvent.keyDown(ta, { key: "Enter" });

    expect(onSend).toHaveBeenCalledWith("/deslop", undefined);
  });

  it("routes /model to setModel on in-process sessions (matches REPL /model)", () => {
    // isTerminalFirst defaults to false → showModel true. The command must
    // write the override via setModel (NOT send the literal "/model …" text
    // to the agent) so the next turn runs on the new model. The visible
    // confirmation is the server-appended `[System: model changed…]`
    // transcript note, not inline composer text — so nothing to assert here
    // beyond the routing.
    const setModel = vi.fn().mockResolvedValue(true);
    useChatStore.setState({ setModel });
    const onSend = vi.fn();
    render(<Composer {...composerProps({ onSend })} />);
    const ta = textarea();
    // Space closes the menu so Enter submits; bare gateway id has no "/".
    fireEvent.change(ta, { target: { value: "/model databricks-gpt-5-4" } });
    fireEvent.keyDown(ta, { key: "Enter" });

    expect(setModel).toHaveBeenCalledWith("databricks-gpt-5-4", {
      expectConfirmation: false,
    });
    expect(onSend).not.toHaveBeenCalled();
  });

  it.each([
    { kind: "claude", reset: false },
    { kind: "opencode", reset: true },
    { kind: "acp", reset: true },
    { kind: "configured", reset: true },
    { kind: null, reset: true },
    { kind: null, reset: true, terminalFirst: true, harness: "claude-sdk" },
    { kind: "codex", reset: false },
    { kind: "pi", reset: false },
    { kind: "cursor", reset: false },
    { kind: "kiro", reset: false },
    { kind: "devin", reset: false },
    { kind: "codex", reset: true, configured: true },
    { kind: "claude", reset: true, configured: true },
  ] as const)("gates model reset consistently for $kind ($reset, $configured)", async (row) => {
    const setModel = vi.fn().mockResolvedValue(true);
    const onSend = vi.fn();
    useChatStore.setState({ setModel, sessionHarness: "harness" in row ? row.harness : null });
    renderWithTooltips(
      <Composer
        {...composerProps({
          onSend,
          showEffort: true,
          showModels: row.kind !== null,
          modelPickerKind: row.kind,
          isTerminalFirst: "terminalFirst" in row && row.terminalFirst,
          inferenceConfigured: "configured" in row && row.configured,
          isNativeWrapper: row.kind !== null && row.kind !== "acp" && row.kind !== "configured",
          codexModelOptions: [{ id: "primary", displayName: "Primary", isDefault: true }],
        })}
      />,
    );
    const ta = textarea();
    fireEvent.change(ta, { target: { value: "/mod" } });
    expect(screen.getByTestId("slash-menu-item-model").textContent?.includes("default")).toBe(
      row.reset,
    );

    fireEvent.change(ta, { target: { value: "/help " } });
    fireEvent.keyDown(ta, { key: "Enter" });
    const help = screen.getByText(/\/model — Switch the model/);
    expect(help).toHaveTextContent("/model <name>");
    expect(help.textContent?.includes("/model <name> | default")).toBe(row.reset);
    expect(help).toHaveTextContent("/effort low | medium | high | default");

    for (const alias of ["default", "off", "reset", "DEFAULT"]) {
      setModel.mockClear();
      fireEvent.change(ta, { target: { value: `/model ${alias}` } });
      fireEvent.keyDown(ta, { key: "Enter" });
      expect(onSend).not.toHaveBeenCalled();
      if (row.reset) {
        expect(setModel).toHaveBeenCalledWith(null, expect.anything());
        expect(ta).toHaveValue("");
      } else {
        expect(setModel).not.toHaveBeenCalled();
        expect(screen.getByText(/This session does not support resetting/)).toBeVisible();
        expect(ta).toHaveValue(`/model ${alias}`);
      }
    }
    setModel.mockClear();
    fireEvent.change(ta, { target: { value: "/model primary" } });
    fireEvent.keyDown(ta, { key: "Enter" });
    expect(setModel).toHaveBeenCalledWith("primary", expect.anything());

    if (row.kind !== null) {
      await openSessionModels();
      expect(screen.queryByRole("menuitem", { name: "Use default model" })).toBeNull();
      expect(screen.queryByRole("menuitemcheckbox", { name: "Default" })).toBeNull();
      setModel.mockClear();
      fireEvent.click(screen.getByRole("menuitemcheckbox", { name: "Primary" }));
      await waitFor(() =>
        expect(setModel).toHaveBeenCalledWith(row.reset ? null : "primary", expect.anything()),
      );
    }
  });

  it("treats /model as plaintext on native-wrapper sessions without a model picker", () => {
    // isNativeWrapper without showModels → showModel false: native wrappers
    // need an explicit picker-backed propagation path. Without one, /model
    // must NOT fire setModel — it falls through to a plaintext message.
    // Terminal-first SDK sessions (embedded Omnigent REPL terminal) keep the
    // in-process routing.
    const setModel = vi.fn().mockResolvedValue(true);
    useChatStore.setState({ setModel });
    const onSend = vi.fn();
    render(
      <Composer {...composerProps({ onSend, isTerminalFirst: true, isNativeWrapper: true })} />,
    );
    const ta = textarea();
    fireEvent.change(ta, { target: { value: "/model databricks-gpt-5-4" } });
    fireEvent.keyDown(ta, { key: "Enter" });

    expect(setModel).not.toHaveBeenCalled();
    expect(onSend).toHaveBeenCalledWith("/model databricks-gpt-5-4", undefined);
  });

  it("opens the primary model picker for bare /model when the picker is available", async () => {
    // claude-native (showModels): a plaintext "/model" would open Claude's
    // interactive selector inside the vendor TUI, which the web UI can't
    // render — the session just blocks. The composer must intercept the
    // bare command and open the config gear modal (which owns the Model
    // dropdown) instead of sending.
    const onSend = vi.fn();
    render(
      <Composer
        {...composerProps({
          onSend,
          isTerminalFirst: true,
          isNativeWrapper: true,
          showModels: true,
          modelPickerKind: "claude",
          codexModelOptions: CLAUDE_MODEL_OPTIONS,
        })}
      />,
    );
    const ta = textarea();
    fireEvent.change(ta, { target: { value: "/model " } });
    fireEvent.keyDown(ta, { key: "Enter" });

    expect(onSend).not.toHaveBeenCalled();
    expect(ta.value).toBe("");
    // The config modal is open with the Model control to choose from.
    expect(await screen.findByTestId("composer-agent-config-menu")).toBeTruthy();
    expect(screen.getByTestId("composer-agent-models")).toBeTruthy();
  });

  it("shows one merged tooltip on the pill, carrying the model connection", async () => {
    useChatStore.setState({ llmModel: "sonnet" });
    const options = CLAUDE_MODEL_OPTIONS.map((option) => ({
      ...option,
      source: {
        kind: "databricks",
        label: "Workspace",
        name: "production-west",
        host: "acme.cloud.databricks.com",
      },
    }));
    render(
      <Composer
        {...composerProps({
          showModels: true,
          modelPickerKind: "claude",
          codexModelOptions: options,
        })}
      />,
    );

    const pill = screen.getByTestId("composer-config-gear");
    expect(pill).toHaveTextContent("Sonnet 4.6");
    expect(pill).not.toHaveTextContent("Workspace");
    fireEvent.focus(pill);
    const gearTooltip = await screen.findByTestId("composer-config-gear-tooltip");
    expect(gearTooltip).toHaveTextContent("Connection: Databricks · production-west");
    expect(gearTooltip).not.toHaveTextContent("acme.cloud.databricks.com");
    expect(gearTooltip).not.toHaveTextContent("Profile:");
    expect(gearTooltip).not.toHaveTextContent("Host:");
    expect(gearTooltip.textContent?.indexOf("Connection:")).toBeGreaterThan(
      gearTooltip.textContent?.indexOf("Effort:") ?? -1,
    );
    // Bold keys separate each row's label from its value.
    for (const key of within(gearTooltip).getAllByText(/^(Harness|Model|Effort|Connection):$/)) {
      expect(key).toHaveClass("font-semibold");
    }
    // The pill owns exactly one tooltip surface — a second wrapper surface
    // (the old model-source tooltip) stacked over it is the reported bug.
    expect(screen.queryByTestId("composer-model-source-tooltip")).toBeNull();
    expect(document.querySelectorAll('[data-slot="tooltip-content"]')).toHaveLength(1);
  });

  it("suppresses the pill tooltip when bare /model opens the picker", async () => {
    // The programmatic openNonce path (bare `/model`) must suppress the
    // pill's summary tooltip exactly like the click/keyboard open paths;
    // otherwise the focus the gear receives (inside the tooltip trigger's
    // span, so it bubbles there) paints the tooltip over the just-opened
    // selector.
    useChatStore.setState({ llmModel: "sonnet" });
    render(
      <Composer
        {...composerProps({
          isTerminalFirst: true,
          isNativeWrapper: true,
          showModels: true,
          modelPickerKind: "claude",
          codexModelOptions: CLAUDE_MODEL_OPTIONS,
        })}
      />,
    );
    const ta = textarea();
    fireEvent.change(ta, { target: { value: "/model " } });
    fireEvent.keyDown(ta, { key: "Enter" });
    await screen.findByTestId("composer-agent-menu");

    fireEvent.focus(screen.getByTestId("composer-config-gear"));
    await act(
      () =>
        new Promise<void>((resolve) => {
          setTimeout(resolve, 25);
        }),
    );
    expect(screen.queryByTestId("composer-config-gear-tooltip")).toBeNull();
  });

  it("suppresses the pill tooltip while the selector popover is open", async () => {
    useChatStore.setState({ llmModel: "sonnet" });
    render(
      <Composer
        {...composerProps({
          showModels: true,
          modelPickerKind: "claude",
          codexModelOptions: CLAUDE_MODEL_OPTIONS,
        })}
      />,
    );

    // Open the selector popover from the pill.
    const gear = screen.getByTestId("composer-config-gear");
    fireEvent.keyDown(gear, { key: "ArrowDown" });
    const menu = screen.getByTestId("composer-agent-menu");

    // Opening the menu focuses the gear, which sits inside the tooltip
    // trigger's span and bubbles to it (the menu content is a portalled
    // React sibling — its events do not bubble to the trigger); the tooltip
    // must stay closed rather than paint over the open menu.
    fireEvent.focus(gear);
    await act(
      () =>
        new Promise<void>((resolve) => {
          setTimeout(resolve, 25);
        }),
    );
    expect(screen.queryByTestId("composer-config-gear-tooltip")).toBeNull();

    // Closing the popover hands focus back to the trigger; that programmatic
    // focus must NOT instantly reopen the tooltip.
    fireEvent.keyDown(menu, { key: "Escape" });
    await waitFor(() => expect(screen.queryByTestId("composer-agent-menu")).toBeNull());
    fireEvent.focus(gear);
    await act(
      () =>
        new Promise<void>((resolve) => {
          setTimeout(resolve, 25);
        }),
    );
    expect(screen.queryByTestId("composer-config-gear-tooltip")).toBeNull();

    // Fresh intent releases the suppression: the pointer re-entering the
    // tooltip trigger (the span wrapping the pill, which carries the
    // guard's pointer handler) lets the tooltip open again.
    fireEvent.pointerEnter(gear.parentElement!);
    fireEvent.focus(gear);
    expect(await screen.findByTestId("composer-config-gear-tooltip")).toBeInTheDocument();
  });

  it("keeps the label's truncation chain intact through the pill's wrapper", () => {
    useChatStore.setState({ llmModel: "sonnet" });
    const options = CLAUDE_MODEL_OPTIONS.map((option) => ({
      ...option,
      source: {
        kind: "databricks",
        label: "Workspace",
        name: "production-west",
        host: "acme.cloud.databricks.com",
      },
    }));
    render(
      <Composer
        {...composerProps({
          showModels: true,
          modelPickerKind: "claude",
          codexModelOptions: options,
        })}
      />,
    );

    // jsdom does no layout, so pin the CSS contract instead: the pill's
    // tooltip-trigger wrapper must be a shrinkable flex container (flex +
    // min-w-0), or the label's `truncate` never engages and a long model id
    // runs under the Stop button on phone-width viewports.
    const wrapper = screen.getByTestId("composer-config-gear").parentElement as HTMLElement;
    for (const cls of ["flex", "min-w-0"]) {
      expect(wrapper.classList.contains(cls), `wrapper is missing "${cls}"`).toBe(true);
    }
    const label = screen.getByTestId("composer-agent-config-value");
    for (const cls of ["inline-flex", "min-w-0"]) {
      expect(label.classList.contains(cls), `label is missing "${cls}"`).toBe(true);
    }
  });

  it("labels subscription provenance instead of showing an unexplained CLI name", async () => {
    useChatStore.setState({ llmModel: "sonnet" });
    const options = CLAUDE_MODEL_OPTIONS.map((option) => ({
      ...option,
      source: { kind: "subscription", label: "Subscription", name: "claude" },
    }));
    render(
      <Composer
        {...composerProps({
          showModels: true,
          modelPickerKind: "claude",
          codexModelOptions: options,
        })}
      />,
    );

    fireEvent.focus(screen.getByTestId("composer-config-gear"));
    const tooltip = await screen.findByTestId("composer-config-gear-tooltip");
    expect(tooltip).toHaveTextContent("Connection: Claude subscription");
    expect(tooltip).not.toHaveTextContent("Authentication");
  });

  it("does not open an empty Claude config modal while the live catalog loads", () => {
    const onSend = vi.fn();
    render(
      <Composer
        {...composerProps({
          onSend,
          isTerminalFirst: true,
          isNativeWrapper: true,
          showModels: true,
          modelPickerKind: "claude",
          codexModelOptions: [],
        })}
      />,
    );
    const ta = textarea();
    fireEvent.change(ta, { target: { value: "/model " } });
    fireEvent.keyDown(ta, { key: "Enter" });

    expect(onSend).not.toHaveBeenCalled();
    // No catalog yet → fall through to the read-only hint, not an empty modal.
    expect(screen.queryByTestId("composer-config-modal")).toBeNull();
    expect(screen.getByText(/Usage: \/model <name>/)).toBeVisible();
  });

  it("opens the primary model picker for bare /model on opencode-native", async () => {
    const setModel = vi.fn().mockResolvedValue(true);
    useChatStore.setState({
      setModel,
      llmModel: "opencode-go/glm-5.2",
    });
    const onSend = vi.fn();
    render(
      <Composer
        {...composerProps({
          onSend,
          isTerminalFirst: true,
          isNativeWrapper: true,
          showModels: true,
          modelPickerKind: "opencode",
          codexModelOptions: [{ id: "opencode-go/glm-5.2", displayName: "opencode-go/glm-5.2" }],
        })}
      />,
    );
    const ta = textarea();
    fireEvent.change(ta, { target: { value: "/model " } });
    fireEvent.keyDown(ta, { key: "Enter" });

    // Bare /model opens the modal without sending text or changing the model.
    expect(onSend).not.toHaveBeenCalled();
    expect(setModel).not.toHaveBeenCalled();
    expect(await screen.findByTestId("composer-agent-config-menu")).toBeTruthy();
    expect(screen.getByTestId("composer-agent-models")).toBeTruthy();
  });

  it("routes /model <name> to setModel on opencode-native (functional switch)", () => {
    // Even with an empty picker list, "/model <name>" must persist the override
    // via setModel — the opencode executor reads model_override on the next
    // web-injected turn. It must NOT leak to the agent as plaintext "/model …".
    const setModel = vi.fn().mockResolvedValue(true);
    useChatStore.setState({ setModel });
    const onSend = vi.fn();
    render(
      <Composer
        {...composerProps({
          onSend,
          isTerminalFirst: true,
          isNativeWrapper: true,
          showModels: true,
          modelPickerKind: "opencode",
        })}
      />,
    );
    const ta = textarea();
    fireEvent.change(ta, { target: { value: "/model openrouter/llama-3.3-70b" } });
    fireEvent.keyDown(ta, { key: "Enter" });

    expect(setModel).toHaveBeenCalledWith("openrouter/llama-3.3-70b", {
      expectConfirmation: false,
    });
    expect(onSend).not.toHaveBeenCalled();
  });

  it("routes /model <name> to setModel on claude-native sessions", () => {
    // Sent as plaintext, "/model fable" would pop Claude's "Switch model?"
    // dialog inside the vendor TUI with nothing web-side to answer it —
    // the session just blocks. The command must take the picker's path
    // instead: setModel persists the override and the runner injects
    // "/model <name>" into the pane with auto-confirm.
    const setModel = vi.fn().mockResolvedValue(true);
    useChatStore.setState({ setModel, sessionHarness: "claude-native" });
    const onSend = vi.fn();
    render(
      <Composer
        {...composerProps({
          onSend,
          isTerminalFirst: true,
          isNativeWrapper: true,
          showModels: true,
          modelPickerKind: "claude",
          codexModelOptions: CLAUDE_MODEL_OPTIONS,
        })}
      />,
    );
    const ta = textarea();
    fireEvent.change(ta, { target: { value: "/model fable" } });
    fireEvent.keyDown(ta, { key: "Enter" });

    // Reported-model session: the ask is marked pending until the
    // harness's own report (or the not-applied error) settles it.
    expect(setModel).toHaveBeenCalledWith("fable", { expectConfirmation: true });
    expect(onSend).not.toHaveBeenCalled();
    // The config modal only opens for the bare command, not the argument form.
    expect(screen.queryByTestId("composer-config-modal")).toBeNull();
  });

  it("routes /model <name> to setModel on codex-native sessions", () => {
    // Codex-native propagates the persisted override via Codex app-server
    // `thread/settings/update`, so it follows the same picker-backed route
    // as claude-native instead of sending plaintext into the terminal.
    const setModel = vi.fn().mockResolvedValue(true);
    useChatStore.setState({ setModel, sessionHarness: "codex-native" });
    const onSend = vi.fn();
    render(
      <Composer
        {...composerProps({
          onSend,
          isTerminalFirst: true,
          isNativeWrapper: true,
          showModels: true,
          modelPickerKind: "codex",
        })}
      />,
    );
    const ta = textarea();
    fireEvent.change(ta, { target: { value: "/model gpt-5.4" } });
    fireEvent.keyDown(ta, { key: "Enter" });

    expect(setModel).toHaveBeenCalledWith("gpt-5.4", { expectConfirmation: true });
    expect(onSend).not.toHaveBeenCalled();
  });
});

describe("Composer cached model labels", () => {
  const model = "provider/model-a";
  const catalog = [{ id: "alias-a", model, displayName: "Team model" }];
  const scope = {
    sessionId: "conv_cached_label",
    hostId: "host-a",
    agentId: "agent-a",
    harness: "claude-native",
  };
  const props = () =>
    composerProps({
      modelPickerKind: "claude",
      showModels: true,
      showEffort: false,
      codexModelOptions: catalog,
      modelLabelOptions: [],
    });
  beforeEach(() => {
    localStorage.clear();
    composerSessionSnapshot.hostId = scope.hostId;
    vi.spyOn(host, "getOmnigentServerIdentity").mockReturnValue("server-a");
    vi.spyOn(identity, "getCurrentUserId").mockReturnValue("user-a");
    setComposerState({
      conversationId: scope.sessionId,
      sessionHostId: scope.hostId,
      boundAgentId: scope.agentId,
      sessionHarness: scope.harness,
      llmModel: model,
      sessionModelOverride: null,
      sessionModelSeeded: false,
      pendingModelChange: null,
      nativeVendorOwnsModel: false,
      costControlModeOverride: "off",
      skills: [],
    });
  });
  afterEach(() => {
    cleanup();
    composerSessionSnapshot.hostId = null;
    vi.restoreAllMocks();
    localStorage.clear();
    useChatStore.setState({ sessionModelSeeded: false, sessionHostId: null, boundAgentId: null });
  });

  it("uses host names for the label and menu until session metadata arrives", async () => {
    const view = renderWithTooltips(<Composer {...props()} />);
    const trigger = screen.getByTestId("composer-config-gear");
    expect(screen.queryByRole("status", { name: "Loading model" })).toBeNull();
    expect(trigger).toBeEnabled();
    expect(trigger).not.toHaveTextContent(model);
    expect(trigger).toHaveTextContent("Team model");
    expect(readSessionModelLabelCache(getSessionModelLabelCacheKey(scope, model))).toBeNull();
    fireEvent.focus(trigger);
    const tooltip = await screen.findByTestId("composer-config-gear-tooltip");
    expect(tooltip).toHaveTextContent("Team model");
    expect(tooltip).not.toHaveTextContent(model);
    openSessionConfig();
    expect(screen.getByTestId("composer-agent-model-summary")).toHaveTextContent("Team model");
    fireEvent.click(screen.getByTestId("composer-agent-edit"));
    expect(await screen.findByTestId("composer-agent-model-alias-a")).toBeEnabled();

    view.rerender(
      <TooltipProvider>
        <Composer
          {...props()}
          modelLabelOptions={[{ ...catalog[0], displayName: "Session name" }]}
        />
      </TooltipProvider>,
    );
    expect(screen.queryByTestId("composer-model-loading")).toBeNull();
    expect(trigger).toHaveTextContent("Session name");
  });

  it("uses the cached session display name immediately on remount, not a newer host probe", async () => {
    const first = renderWithTooltips(<Composer {...props()} modelLabelOptions={catalog} />);
    expect(readSessionModelLabelCache(getSessionModelLabelCacheKey(scope, model))).toBe(
      "Team model",
    );
    first.unmount();
    useChatStore.setState({ sessionHostId: null });
    renderWithTooltips(
      <Composer {...props()} codexModelOptions={[{ ...catalog[0], displayName: "Host name" }]} />,
    );
    const trigger = screen.getByTestId("composer-config-gear");
    expect(trigger).toHaveTextContent("Team model");
    expect(trigger).not.toHaveTextContent("Host name");
    expect(screen.queryByTestId("composer-model-loading")).toBeNull();
    await openSessionModels();
    expect(screen.getByTestId("composer-agent-model-alias-a")).toBeEnabled();
  });

  it("names the reported Codex model from the host catalog without changing the requested model", async () => {
    useChatStore.setState({
      sessionHarness: "codex-native",
      sessionModelOverride: "another-model",
    });
    renderWithTooltips(<Composer {...props()} modelPickerKind="codex" />);
    expect(screen.getByTestId("composer-config-gear")).toHaveTextContent("Team model");
    expect(screen.queryByTestId("composer-model-loading")).toBeNull();
    await openSessionModels();
    expect(screen.getByTestId("composer-agent-model-alias-a")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(useChatStore.getState().llmModel).toBe(model);
    expect(useChatStore.getState().sessionModelOverride).toBe("another-model");
  });

  it("uses a loading label for the synthetic current row without a catalog", async () => {
    renderWithTooltips(<Composer {...props()} codexModelOptions={[]} />);
    await openSessionModels();
    expect(
      screen.getByRole("menuitemcheckbox", { name: "Loading model… (current)" }),
    ).toHaveAttribute("aria-checked", "true");
    expect(screen.getByTestId("composer-agent-config-menu")).not.toHaveTextContent(model);
  });

  it("does not reuse the creation host's cache after the snapshot host changes", () => {
    const first = renderWithTooltips(<Composer {...props()} modelLabelOptions={catalog} />);
    composerSessionSnapshot.hostId = "new-host";
    first.rerender(
      <TooltipProvider>
        <Composer {...props()} codexModelOptions={[]} />
      </TooltipProvider>,
    );
    expect(screen.getByTestId("composer-model-loading")).toBeInTheDocument();
    expect(screen.getByTestId("composer-config-gear")).not.toHaveTextContent("Team model");
  });

  it("does not cache an optimistic creation seed until the runner confirms it", () => {
    useChatStore.setState({ sessionModelSeeded: true, sessionModelOverride: model });
    renderWithTooltips(<Composer {...props()} modelLabelOptions={catalog} />);
    const key = getSessionModelLabelCacheKey(scope, model);
    expect(readSessionModelLabelCache(key)).toBeNull();
    act(() => useChatStore.setState({ sessionModelSeeded: false }));
    expect(readSessionModelLabelCache(key)).toBe("Team model");
  });

  it("keeps Smart Routing visible without a label-loading spinner", () => {
    useChatStore.setState({ costControlModeOverride: "on" });
    renderWithTooltips(<Composer {...props()} costRoutingEligible />);
    expect(screen.getByTestId("composer-config-gear")).toHaveTextContent("Smart Routing");
    expect(screen.queryByTestId("composer-model-loading")).toBeNull();
  });
});

describe("Composer model/effort label", () => {
  beforeEach(() => {
    setComposerState({
      conversationId: "conv_test",
      skills: [],
      sessionModelOverride: null,
      sessionReasoningEffort: null,
      llmModel: null,
      codexModelOptions: [],
      nativeVendorOwnsModel: false,
      // Identity-fallback inputs: reset so a case that sets one can't leak it
      // into the next (the label reads both when no model/effort resolves).
      sessionHarness: null,
      subAgentName: null,
    });
  });
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  const label = () => screen.getByTestId("composer-agent-config-value");

  it("opens directly to one config row whose submenu holds Models and Effort", () => {
    useChatStore.setState({
      llmModel: "system.ai.claude-opus-4-6",
      sessionHarness: "claude-native",
      sessionReasoningEffort: "xhigh",
    });
    renderWithTooltips(
      <Composer
        {...composerProps({
          modelPickerKind: "claude",
          showModels: true,
          codexModelOptions: [
            { id: "opus", model: "system.ai.claude-opus-4-6", displayName: "Opus" },
          ],
        })}
      />,
    );
    expect(label()).toHaveTextContent("Opus");
    fireEvent.keyDown(screen.getByTestId("composer-config-gear"), { key: "ArrowDown" });
    const menu = within(screen.getByTestId("composer-agent-menu"));
    expect(menu.queryByText("Harnesses")).toBeNull();
    expect(menu.queryByText("Edit")).toBeNull();
    expect(menu.getAllByRole("menuitem")).toHaveLength(1);
    const row = menu.getByRole("menuitem", { name: "Claude Code: Opus" });
    expect(within(row).getByText("Opus")).toHaveClass("text-right");
    expect(screen.queryByRole("menuitemcheckbox")).toBeNull();
    fireEvent.keyDown(row, { key: "ArrowRight" });
    expect(screen.getByTestId("composer-agent-model-opus")).toHaveTextContent("Opus");
    expect(screen.getByTestId("composer-agent-model-opus")).toHaveAttribute(
      "title",
      "system.ai.claude-opus-4-6",
    );
    expect(screen.getByTestId("composer-agent-efforts")).toBeVisible();
    expect(screen.getByTestId("composer-agent-effort-high")).toBeVisible();
  });

  it("shows the model in the foreground and effort muted", () => {
    // The chip renders the harness's reported model (`llmModel`), never the
    // sticky preference or the request.
    useChatStore.setState({ llmModel: "opus", sessionReasoningEffort: "high" });
    renderWithTooltips(
      <Composer
        {...composerProps({
          agents: [{ id: "a1", name: "claude" }],
          selectedAgentId: "a1",
          modelPickerKind: "claude",
          showModels: true,
          codexModelOptions: CLAUDE_MODEL_OPTIONS,
        })}
      />,
    );
    expect(label()).toHaveTextContent("Opus");
    expect(label()).toHaveTextContent("High");
    // The harness identity ("Claude") is NOT in the label — it lives in the gear tooltip.
    expect(label()).not.toHaveTextContent("Claude");
    // Model black, effort grey.
    expect(within(label()).getByText("Opus")).toHaveClass("text-foreground");
    expect(within(label()).getByText("High")).toHaveClass("text-muted-foreground");
  });

  it("shows no effort when the session uses its default", () => {
    useChatStore.setState({
      llmModel: "opus",
      sessionReasoningEffort: null,
    });
    renderWithTooltips(
      <Composer
        {...composerProps({
          agents: [{ id: "a1", name: "claude" }],
          selectedAgentId: "a1",
          modelPickerKind: "claude",
          showModels: true,
          codexModelOptions: CLAUDE_MODEL_OPTIONS,
        })}
      />,
    );
    expect(label()).toHaveTextContent("Opus");
    expect(label()).not.toHaveTextContent("High");
    expect(screen.queryByTestId("composer-agent-effort-value")).toBeNull();
  });

  it("reads 'Smart Routing' with no model/effort when routing is on", async () => {
    // The router picks model + effort per turn, so the label must not surface a
    // stale pinned model/effort — it reads "Smart Routing" instead.
    useChatStore.setState({
      sessionModelOverride: "opus",
      sessionReasoningEffort: "high",
      costControlModeOverride: "on",
    });
    const options = CLAUDE_MODEL_OPTIONS.map((option) => ({
      ...option,
      source: { kind: "subscription", label: "Subscription", name: "claude" },
    }));
    renderWithTooltips(
      <Composer
        {...composerProps({
          agents: [{ id: "a1", name: "claude" }],
          selectedAgentId: "a1",
          modelPickerKind: "claude",
          showModels: true,
          costRoutingEligible: true,
          codexModelOptions: options,
        })}
      />,
    );
    expect(label()).toHaveTextContent("Smart Routing");
    expect(label()).not.toHaveTextContent("Opus");
    expect(label()).not.toHaveTextContent("High");
    // Routing picks the connection per turn, so the pill tooltip must not
    // surface a stale pinned provenance row.
    fireEvent.focus(screen.getByTestId("composer-config-gear"));
    const gearTooltip = await screen.findByTestId("composer-config-gear-tooltip");
    expect(gearTooltip).not.toHaveTextContent("Connection:");
  });

  it("renders the reported model, never the request", () => {
    useChatStore.setState({
      sessionModelOverride: "sonnet",
      sessionReasoningEffort: null,
      llmModel: "haiku",
    });
    renderWithTooltips(
      <Composer
        {...composerProps({
          agents: [{ id: "a1", name: "claude" }],
          selectedAgentId: "a1",
          modelPickerKind: "claude",
          showModels: true,
          showEffort: false,
          codexModelOptions: CLAUDE_MODEL_OPTIONS,
        })}
      />,
    );
    // The harness's report ("haiku") is the display authority: neither the
    // pending request ("sonnet") nor the cross-session sticky ("opus") may
    // render as if it were the session's model.
    expect(label()).toHaveTextContent("Haiku");
    expect(label()).not.toHaveTextContent("Opus");
    expect(label()).not.toHaveTextContent("Sonnet 4.6");
  });

  it.each([
    ["claude", true],
    ["codex", true],
    ["kiro", false],
    ["pi", false],
  ] as const)(
    "shows model-change progress only for confirmation-based %s switches",
    async (modelPickerKind, showsPending) => {
      useChatStore.setState({
        llmModel: "primary",
        pendingModelChange: "alternate",
        sessionModelSeeded: false,
      });
      renderWithTooltips(
        <Composer
          {...composerProps({
            showEffort: false,
            showModels: true,
            modelPickerKind,
            codexModelOptions: [
              { id: "primary", displayName: "Primary" },
              { id: "alternate", displayName: "Alternate" },
            ],
          })}
        />,
      );

      expect(label()).toHaveTextContent("Primary");
      expect(label()).not.toHaveTextContent("Alternate");
      if (showsPending) {
        expect(screen.getByTestId("composer-model-pending")).toHaveAccessibleName(
          "Model change pending",
        );
      } else {
        expect(screen.queryByTestId("composer-model-pending")).toBeNull();
      }

      act(() => useChatStore.setState({ pendingModelChange: null }));
      await waitFor(() => expect(screen.queryByTestId("composer-model-pending")).toBeNull());
    },
  );

  const CLAUDE_LIVE_OPTIONS = [
    { id: "opus", model: "system.ai.claude-opus-4-10", displayName: "Opus 4.10", isDefault: false },
    { id: "sonnet", model: "system.ai.claude-sonnet-5", displayName: "Sonnet 5", isDefault: true },
  ];

  it("uses the catalog display name for an exact Claude model ID in the read-only label", () => {
    useChatStore.setState({
      sessionModelOverride: null,
      llmModel: "system.ai.claude-sonnet-5",
    });
    renderWithTooltips(
      <Composer
        {...composerProps({
          agents: [{ id: "a1", name: "claude" }],
          selectedAgentId: "a1",
          modelPickerKind: "claude",
          showModels: true,
          showEffort: false,
          codexModelOptions: CLAUDE_LIVE_OPTIONS,
        })}
      />,
    );

    expect(label()).toHaveTextContent("Sonnet 5");
    expect(label()).not.toHaveTextContent("system.ai.claude-sonnet-5");
  });

  it("keeps the harness visible when model and effort are unresolved", () => {
    // A claude-native session before the snapshot fills llmModel/sessionReasoningEffort
    // has no model label and no effort label. The read-only label renders
    // nothing rather than a placeholder — the gear still owns the config path.
    useChatStore.setState({
      sessionModelOverride: null,
      sessionReasoningEffort: null,
      llmModel: null,
    });
    renderWithTooltips(
      <Composer
        {...composerProps({
          agents: [{ id: "a1", name: "claude" }],
          selectedAgentId: "a1",
          modelPickerKind: "claude",
          showModels: true,
          showEffort: false,
          codexModelOptions: CLAUDE_MODEL_OPTIONS,
        })}
      />,
    );
    expect(screen.getByTestId("composer-agent-config-value")).toHaveTextContent("Claude Code");
    // The gear is still present so the user can open the config modal.
    expect(screen.getByTestId("composer-config-gear")).toBeTruthy();
  });

  it("falls back to the harness identity for an SDK/bundle agent with no model/effort", () => {
    // Polly (claude-sdk/pi bundle) surfaces no model or effort, so the label
    // would be empty. It falls back to the harness identity ("Polly (Pi)") so
    // the slot isn't blank.
    useChatStore.setState({
      sessionModelOverride: null,
      sessionReasoningEffort: null,
      llmModel: null,
      sessionHarness: "pi",
    });
    renderWithTooltips(
      <Composer
        {...composerProps({
          agents: [{ id: "a1", name: "polly" }],
          selectedAgentId: "a1",
          modelPickerKind: null,
          showModels: false,
          showEffort: false,
        })}
      />,
    );
    expect(label()).toHaveTextContent("Polly (Pi)");
  });

  it("shows the harness identity, not the spec pin, for an own-auth ACP session", () => {
    // Grok Build runs its own model, so the snapshot leaves llmModel null until
    // the agent reports one. The spec's pinned model must not appear.
    useChatStore.setState({
      sessionModelOverride: null,
      sessionReasoningEffort: null,
      llmModel: null,
      sessionHarness: "grok",
    });
    renderWithTooltips(
      <Composer
        {...composerProps({
          agents: [{ id: "a1", name: "pinned" }],
          selectedAgentId: "a1",
          modelPickerKind: null,
          showModels: false,
          showEffort: false,
        })}
      />,
    );
    expect(label()).toHaveTextContent("Grok Build");
    expect(label()).not.toHaveTextContent("gpt-4o-mini");
  });

  it("names the vendor, not the Task subagent_type, on a Claude Code sub-agent", () => {
    // A claude-native sub-agent child has no model of its own, so the label
    // takes the identity fallback. Its `subAgentName` is Claude's own
    // `subagent_type` ("general-purpose") and it reuses the parent's
    // claude-native agent row — neither names the product, so the wrapper
    // label decides. The instance itself is named in the sub-agent tray.
    useChatStore.setState({
      sessionModelOverride: null,
      sessionReasoningEffort: null,
      llmModel: null,
      sessionHarness: "claude-native",
      subAgentName: "general-purpose",
    });
    renderWithTooltips(
      <Composer
        {...composerProps({
          agents: [{ id: "a1", name: "claude-native-ui" }],
          selectedAgentId: "a1",
          // No picker: the sub-agent is read-only, so it has no model control.
          modelPickerKind: null,
          showModels: false,
          showEffort: false,
          wrapperLabel: "claude-code-native-ui-subagent",
          readOnlyReason: "Claude Code sub-agents are read-only",
        })}
      />,
    );
    expect(label()).toHaveTextContent("Claude Code");
    expect(label()).not.toHaveTextContent("General-purpose");
  });

  it("does NOT fall back to the bare vendor name for a native wrapper with no model", () => {
    // A native wrapper's harnessLabel is the bare vendor name ("Claude"), which
    // the gear tooltip owns now — the label must stay empty when unresolved
    // rather than resurrecting it. Only SDK/bundle agents get the fallback.
    useChatStore.setState({
      sessionModelOverride: null,
      sessionReasoningEffort: null,
      llmModel: null,
    });
    renderWithTooltips(
      <Composer
        {...composerProps({
          agents: [{ id: "a1", name: "claude" }],
          selectedAgentId: "a1",
          modelPickerKind: "claude",
          showModels: true,
          showEffort: false,
          codexModelOptions: CLAUDE_MODEL_OPTIONS,
        })}
      />,
    );
    expect(screen.getByTestId("composer-agent-config-value")).toHaveTextContent("Claude Code");
  });

  it("surfaces a cursor-native session's model from the override", () => {
    // cursor-native is a vendor-owns-model wrapper, so `nativeVendorOwnsModel`
    // is true and the bound `llmModel` is a meaningless default. Its live model
    // is mirrored into the session override (`sessionModelOverride`). The label
    // must read the real session model ("Composer 2.5").
    useChatStore.setState({
      nativeVendorOwnsModel: true,
      sessionModelOverride: "composer-2.5",
      sessionReasoningEffort: "low",
      llmModel: "fable", // meaningless vendor default — must not surface
    });
    renderWithTooltips(
      <Composer
        {...composerProps({
          agents: [{ id: "a1", name: "cursor" }],
          selectedAgentId: "a1",
          modelPickerKind: "cursor",
          showModels: true,
          showEffort: false, // cursor effort control is dropped for now
          codexModelOptions: [
            { id: "composer-2.5", displayName: "Composer 2.5" },
            { id: "opus-4.5", displayName: "Opus 4.5" },
          ],
        })}
      />,
    );
    expect(label()).toHaveTextContent("Composer 2.5");
    // Neither the stale sticky, the meaningless vendor default, nor any effort leaks in.
    expect(label()).not.toHaveTextContent("Opus 4.5");
    expect(label()).not.toHaveTextContent("fable");
    expect(label()).not.toHaveTextContent("Low");
    expect(within(label()).getByText("Composer 2.5")).toHaveClass("text-foreground");
  });

  it("surfaces an SDK/bundle session's model from the override", () => {
    useChatStore.setState({
      sessionModelOverride: "claude-opus-4-8",
      sessionReasoningEffort: null,
      llmModel: null,
    });
    renderWithTooltips(
      <Composer
        {...composerProps({
          agents: [{ id: "a1", name: "polly" }],
          selectedAgentId: "a1",
          modelPickerKind: null,
        })}
      />,
    );
    expect(label()).toHaveTextContent("claude-opus-4-8");
    expect(label()).not.toHaveTextContent("gpt-5.5");
  });

  it("keeps the model label empty when an SDK/bundle session has no applied model", () => {
    useChatStore.setState({
      sessionModelOverride: null,
      sessionReasoningEffort: "high",
      llmModel: null,
    });
    renderWithTooltips(
      <Composer
        {...composerProps({
          agents: [{ id: "a1", name: "polly" }],
          selectedAgentId: "a1",
          modelPickerKind: null,
        })}
      />,
    );
    expect(label()).not.toHaveTextContent("gpt-5.5");
    // The real effort still renders — proving the label is present and only
    // the leaked model was suppressed.
    expect(label()).toHaveTextContent("High");
  });

  it("waits for a native session model before its catalog lands", () => {
    // During a Codex→Claude switch, `switchTo` clears the session-scoped model
    // fields. The label must wait for a model this session vouches for.
    useChatStore.setState({
      sessionModelOverride: null,
      sessionReasoningEffort: "high",
      llmModel: null,
      codexModelOptions: [], // cleared by `switchTo`, refilled when the snapshot lands
    });
    renderWithTooltips(
      <Composer
        {...composerProps({
          agents: [{ id: "a1", name: "claude" }],
          selectedAgentId: "a1",
          modelPickerKind: "claude",
          showModels: true,
          codexModelOptions: [],
        })}
      />,
    );
    expect(label()).not.toHaveTextContent("gpt-5.5");
    // The real effort still renders — only the leaked model was suppressed.
    expect(label()).toHaveTextContent("High");
  });

  it("opens model configuration from Edit in the shared picker", async () => {
    // The pill-wide hover highlight advertises one clickable control, so the
    // label half must perform the same action as the gear beside it.
    useChatStore.setState({ llmModel: "opus", sessionReasoningEffort: "high" });
    renderWithTooltips(
      <Composer
        {...composerProps({
          agents: [{ id: "a1", name: "claude" }],
          selectedAgentId: "a1",
          modelPickerKind: "claude",
          showModels: true,
          codexModelOptions: CLAUDE_MODEL_OPTIONS,
        })}
      />,
    );

    openSessionConfig();
    fireEvent.click(screen.getByTestId("composer-agent-edit"));
    expect(await screen.findByTestId("composer-agent-config-menu")).toBeTruthy();
    expect(screen.getByTestId("composer-agent-model-opus")).toBeInTheDocument();
  });

  it("keeps the label click inert when the session is read-only", () => {
    // Mirrors the gear's soft-disable: a read-only viewer gets no config modal
    // from either pill half, and aria-disabled drops the pill's hover
    // highlight so no dead affordance is advertised.
    useChatStore.setState({ llmModel: "opus", sessionReasoningEffort: "high" });
    renderWithTooltips(
      <Composer
        {...composerProps({
          agents: [{ id: "a1", name: "claude" }],
          selectedAgentId: "a1",
          modelPickerKind: "claude",
          showModels: true,
          codexModelOptions: CLAUDE_MODEL_OPTIONS,
          readOnlyReason: "Mirrored transcript",
        })}
      />,
    );

    expect(screen.getByTestId("composer-config-gear")).toHaveAttribute("aria-disabled", "true");
    openSessionConfig();
    expect(screen.queryByTestId("composer-config-modal")).toBeNull();
  });

  it("keeps the harness identity visible in a disabled shared trigger", () => {
    // SDK/bundle identity fallback with no config surface: there's no modal
    // to open, no button in the pill, and thus no hover highlight to honor.
    useChatStore.setState({
      sessionModelOverride: null,
      sessionReasoningEffort: null,
      llmModel: null,
      sessionHarness: "pi",
    });
    renderWithTooltips(
      <Composer
        {...composerProps({
          agents: [{ id: "a1", name: "polly" }],
          selectedAgentId: "a1",
          modelPickerKind: null,
          showModels: false,
          showEffort: false,
        })}
      />,
    );

    expect(screen.getByTestId("composer-config-gear")).toBeDisabled();
    expect(label().tagName).toBe("SPAN");
  });
});

describe("Composer shared visible controls", () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    childSessionsArgsSpy.mockClear();
    composerChildSessions.children = [];
    Object.assign(composerSessionSnapshot, {
      hostId: null,
      workspace: null,
      labels: {},
      gitBranch: null,
    });
    useChatStore.setState({
      contextWindow: null,
      tokensUsed: null,
      backgroundTaskCount: 0,
      backgroundTasks: [],
    });
  });

  // The workspace/worktree popover markup moved into the shared
  // ComposerWorkspaceStatus component (its own tests cover the popover text
  // wrapping); the two page-local inline-dropdown popover cases retired with it.

  it("renders the same workspace, host, permission and model controls as landing", () => {
    useChatStore.setState({
      conversationId: "shared-controls",
      sessionHarness: "codex-native",
      gitBranch: "feature/shared-composer",
      codexApprovalMode: "ask-for-approval",
      llmModel: null,
      sessionReasoningEffort: null,
    });
    renderWithTooltips(
      <Composer
        {...composerProps({
          showCodexApprovalMode: true,
          modelPickerKind: "codex",
          showModels: true,
        })}
      />,
    );
    const workspace = screen.getByTestId("composer-workspace-controls");
    const card = textarea().closest("[data-composer-card]");
    const actions = screen.getByTestId("composer-action-row");
    expect(textarea().parentElement?.parentElement).toBe(card);
    expect(actions.parentElement).toBe(card);
    const [widthProbe, leading, trailing] = Array.from(actions.children);
    expect(widthProbe).toHaveClass("h-0");
    expect(leading).toContainElement(screen.getByRole("button", { name: "Add" }));
    const harnessPicker = screen.getByTestId("composer-config-gear");
    expect(screen.queryByTestId("composer-settings")).toBeNull();
    expect(trailing.firstElementChild).toContainElement(harnessPicker);
    expect(actions.children).toHaveLength(3);
    expect(workspace).toHaveClass("mx-3", "h-7", "md:h-[37px]", "rounded-t-2xl");
    expect(textarea().closest("form")).toHaveClass(
      "px-6",
      "pb-[max(20px,env(safe-area-inset-bottom))]",
    );
    // A normal working directory has no empty worktree affordance.
    expect(within(workspace).queryByTestId("composer-git-branch")).toBeNull();
    expect(screen.getByTestId("composer-host-select")).toHaveClass("w-11", "md:h-7");
    expect(screen.getByTestId("composer-permission-chip")).toHaveTextContent("Ask for approval");
    const trigger = screen.getByTestId("composer-config-gear");
    expect(trigger.querySelector("img")).toBeTruthy();
    expect(trigger.querySelector(".lucide-settings")).toBeNull();
    fireEvent.keyDown(trigger, { key: "ArrowDown" });
    expect(screen.getByTestId("composer-agent-menu")).toBeInTheDocument();
    expect(screen.queryByTestId("composer-config-modal")).toBeNull();
  });

  it.each([
    ["the classic sidebar, which keeps the section it shows", false, []],
    [
      "the tabs sidebar, which shows the PR in its own tab",
      true,
      ["https://github.com/omnigent-ai/omnigent/pull/42"],
    ],
  ])("opens a lone PR's link in %s", (_, shows, args) => {
    tabsSidebar.shows = shows;
    setComposerGitStatus({
      githubState: "ready",
      prCount: 1,
      prNumber: 42,
      prs: [
        {
          url: "https://github.com/omnigent-ai/omnigent/pull/42",
          host: "github.com",
          repository: "omnigent-ai/omnigent",
          number: 42,
          relationship: "created",
          title: "Add the tabs sidebar",
          state: "OPEN",
        },
      ],
    });
    openGithubTabMock.mockClear();
    renderWithTooltips(<Composer {...composerProps()} />);
    fireEvent.click(screen.getByTestId("composer-pr-link"));
    expect(openGithubTabMock.mock.calls).toEqual([args]);
  });

  it("transitions PR and worktree visibility across ready, empty, loading, and unknown GitHub states", () => {
    setComposerGitStatus({
      branch: "feature/shared-composer",
      branchState: "branch",
      isWorktree: true,
      worktreePath: "/home/alice/repo-wt/feature",
      githubState: "ready",
      repoNameWithOwner: "omnigent-ai/omnigent",
      prCount: 1,
      prNumber: 42,
    });
    const view = renderWithTooltips(<Composer {...composerProps()} />);
    expect(screen.getByTestId("composer-pr-link")).toHaveTextContent("#42");
    expect(screen.getByTestId("composer-git-branch")).toHaveTextContent("feature/shared-composer");

    setComposerGitStatus({
      branch: "feature/shared-composer",
      branchState: "branch",
      isWorktree: true,
      worktreePath: "/home/alice/repo-wt/feature",
      githubState: "ready",
      repoNameWithOwner: "omnigent-ai/omnigent",
      prCount: 0,
      prNumber: null,
    });
    view.rerender(
      <TooltipProvider>
        <Composer {...composerProps()} />
      </TooltipProvider>,
    );
    expect(screen.queryByTestId("composer-pr-link")).toBeNull();
    expect(screen.getByTestId("composer-git-branch")).toBeInTheDocument();

    setComposerGitStatus({ githubState: "loading", repoNameWithOwner: null });
    view.rerender(
      <TooltipProvider>
        <Composer {...composerProps()} />
      </TooltipProvider>,
    );
    expect(screen.queryByTestId("composer-pr-loading")).toBeNull();
    expect(screen.queryByTestId("composer-git-branch")).toBeNull();

    setComposerGitStatus({ githubState: "unknown" });
    view.rerender(
      <TooltipProvider>
        <Composer {...composerProps()} />
      </TooltipProvider>,
    );
    expect(screen.queryByTestId("composer-pr-unknown")).toBeNull();
    expect(screen.queryByTestId("composer-git-branch")).toBeNull();
  });

  it("marks the PR number with the prefix of the PR's provider", () => {
    setComposerGitStatus({ prCount: 1, prNumber: 7, prNumberPrefix: "!" });
    renderWithTooltips(<Composer {...composerProps()} />);
    expect(screen.getByTestId("composer-pr-link")).toHaveTextContent("!7");
    expect(screen.getByTestId("composer-pr-link")).toHaveAccessibleName("!7");
  });

  it("keeps the PR to the right of the confirmed worktree status", () => {
    setComposerGitStatus({
      branch: "feature/shared-composer",
      branchState: "branch",
      isWorktree: true,
      worktreePath: "/home/alice/repo-wt/feature",
      githubState: "ready",
      repoNameWithOwner: "omnigent-ai/omnigent",
      prCount: 1,
      prNumber: 42,
    });
    renderWithTooltips(<Composer {...composerProps()} />);
    const pr = screen.getByTestId("composer-pr-link");
    const worktree = screen.getByTestId("composer-git-branch");
    expect(worktree.compareDocumentPosition(pr) & Node.DOCUMENT_POSITION_FOLLOWING).not.toBe(0);
  });

  it("mounts task indicators before the context ring with sub-agent navigation", () => {
    useChatStore.setState({
      conversationId: "conv_parent",
      contextWindow: 100_000,
      tokensUsed: 25_000,
      backgroundTaskCount: 1,
      backgroundTasks: [],
    });
    composerChildSessions.children = [
      {
        id: "conv_child",
        title: "developer:queue-tests",
        task_summary: "Verify queue behavior",
        tool: "developer",
        session_name: "queue-tests",
        labels: {},
        current_task_status: "in_progress",
        last_task_error: null,
        busy: true,
        last_message_preview: null,
        pending_elicitations_count: 0,
        routed_model: null,
      },
    ];

    render(
      <MemoryRouter initialEntries={["/c/conv_parent?file=README.md&debug=1"]}>
        <TooltipProvider>
          <Composer {...composerProps()} />
        </TooltipProvider>
      </MemoryRouter>,
    );

    const workspace = screen.getByTestId("composer-workspace-controls");
    const taskIndicators = within(workspace).getByTestId("composer-task-indicators");
    const context = within(workspace).getByTestId("composer-context-ring");
    const background = within(workspace).getByTestId("background-task-pill");
    const subagent = within(workspace).getByTestId("subagent-task-pill");
    expect(
      background.compareDocumentPosition(subagent) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).not.toBe(0);
    expect(subagent.compareDocumentPosition(context) & Node.DOCUMENT_POSITION_FOLLOWING).not.toBe(
      0,
    );
    expect(taskIndicators).toHaveClass("gap-0");
    expect(context.parentElement).toHaveClass("gap-1");
    expect(childSessionsArgsSpy).toHaveBeenCalledWith("conv_parent");

    fireEvent.click(subagent);
    expect(
      screen.getByRole("link", { name: /Verify queue behavior.*Working.*developer/ }),
    ).toHaveAttribute("href", "/c/conv_child?debug=1");
  });

  it("docks the context tray above the card and trades places with the slash menu", async () => {
    useChatStore.setState({
      conversationId: "conv_ctx",
      contextWindow: 200_000,
      tokensUsed: 50_000,
    });
    const breakdown = vi.spyOn(sessionsApi, "getSessionContextBreakdown").mockResolvedValue({
      measured: { totalTokens: 50_000, contextWindow: 200_000 },
      categories: [],
      estimatesExceedMeasured: false,
      attachments: [],
      bytesPerToken: 4,
    });
    const user = userEvent.setup();
    render(
      <QueryClientProvider client={new QueryClient()}>
        <TooltipProvider>
          <Composer {...composerProps()} />
        </TooltipProvider>
      </QueryClientProvider>,
    );
    const ring = screen.getByTestId("composer-context-ring");
    const trayRegion = () => screen.queryByRole("region", { name: "Context usage" });

    await user.click(ring);
    const tray = await screen.findByRole("region", { name: "Context usage" });
    // Same slot and surface as the slash menu: floating above the card, full width.
    expect(tray.parentElement).toHaveAttribute("data-composer-card");
    expect(tray).toHaveClass("absolute", "bottom-full", "w-full", "rounded-[16px]");
    expect(breakdown).toHaveBeenCalledWith("conv_ctx", expect.anything());

    // Typing a slash command takes the slot back, even without a click outside the tray.
    act(() => textarea().focus());
    expect(trayRegion()).toBeInTheDocument();
    await user.keyboard("/");
    expect(screen.getByTestId("slash-command-menu")).toBeInTheDocument();
    expect(trayRegion()).not.toBeInTheDocument();

    // And the ring takes it from the slash menu.
    await user.click(ring);
    expect(await screen.findByRole("region", { name: "Context usage" })).toBeInTheDocument();
    expect(screen.queryByTestId("slash-command-menu")).not.toBeInTheDocument();
    await user.keyboard("{Escape}");
    expect(trayRegion()).not.toBeInTheDocument();
    expect(ring).toHaveFocus();
  });

  it.each(["space dock", "active turn"])(
    "closes the context tray on Escape from the editor before the %s handler",
    async (mode) => {
      clearSessionDrafts();
      useChatStore.setState({
        conversationId: "conv_ctx",
        contextWindow: 200_000,
        tokensUsed: 50_000,
      });
      vi.spyOn(sessionsApi, "getSessionContextBreakdown").mockResolvedValue({
        measured: { totalTokens: 50_000, contextWindow: 200_000 },
        categories: [],
        estimatesExceedMeasured: false,
        attachments: [],
        bytesPerToken: 4,
      });
      const props = composerProps({
        status: "streaming",
        isWorking: true,
        onEscape: mode === "space dock" ? vi.fn() : undefined,
      });
      const user = userEvent.setup();
      render(
        <QueryClientProvider client={new QueryClient()}>
          <TooltipProvider>
            <Composer {...props} />
          </TooltipProvider>
        </QueryClientProvider>,
      );

      await user.click(screen.getByTestId("composer-context-ring"));
      await screen.findByRole("region", { name: "Context usage" });
      act(() => textarea().focus());
      expect(textarea()).toHaveFocus();
      expect(screen.getByRole("region", { name: "Context usage" })).toBeInTheDocument();
      fireEvent.compositionStart(textarea());
      await user.keyboard("{Escape}");
      expect(screen.getByRole("region", { name: "Context usage" })).toBeInTheDocument();
      fireEvent.compositionEnd(textarea());
      await user.keyboard("{Escape}");

      expect(screen.queryByRole("region", { name: "Context usage" })).not.toBeInTheDocument();
      expect(props.onStop).not.toHaveBeenCalled();
      if (props.onEscape) expect(props.onEscape).not.toHaveBeenCalled();
      act(() => textarea().focus());
      await user.keyboard("{Escape}");
      expect(props.onEscape ?? props.onStop).toHaveBeenCalledOnce();
    },
  );

  it("passes the real session id/host/workspace/creation-branch to useComposerGitStatus", () => {
    // The workspace bar is fed by the page adapter, not fixtures: assert the
    // page threads the actual session identity through useComposerGitStatus.
    composerGitStatusArgsSpy.mockClear();
    useChatStore.setState({ conversationId: "conv_git_args", gitBranch: "feature/x" });
    renderWithTooltips(<Composer {...composerProps()} />);
    expect(composerGitStatusArgsSpy).toHaveBeenCalledWith(
      expect.objectContaining({
        sessionId: "conv_git_args",
        creationBranch: "feature/x",
        hostId: null,
        workspace: null,
      }),
    );
  });

  it("prefers the session worktree over the source workspace stored in composer labels", () => {
    composerGitStatusArgsSpy.mockClear();
    Object.assign(composerSessionSnapshot, {
      hostId: "host-worktree",
      workspace: "/home/alice/worktrees/feature-x",
      labels: composerContextToLabels({
        workingDirectory: { kind: "selected", path: "/home/alice/source-repo" },
        worktree: { kind: "new", branchName: "feature-x", baseBranch: "main" },
      }),
      gitBranch: "feature-x",
    });
    setComposerGitStatus({
      branch: "feature-x",
      branchState: "branch",
      isWorktree: true,
      worktreePath: "/home/alice/worktrees/feature-x",
      creationBranch: "feature-x",
    });
    useChatStore.setState({ conversationId: "conv_worktree", gitBranch: "source-branch" });

    renderWithTooltips(<Composer {...composerProps()} />);

    expect(composerGitStatusArgsSpy).toHaveBeenCalledWith(
      expect.objectContaining({
        sessionId: "conv_worktree",
        hostId: "host-worktree",
        workspace: "/home/alice/worktrees/feature-x",
        creationBranch: "feature-x",
      }),
    );
    expect(screen.getByTestId("composer-workspace-dir")).toHaveAccessibleName(
      "Working directory: /home/alice/worktrees/feature-x",
    );
    expect(screen.getByTestId("composer-git-branch")).toHaveTextContent("feature-x");
  });

  it("falls back to the composer label when the session workspace is absent", () => {
    composerGitStatusArgsSpy.mockClear();
    Object.assign(composerSessionSnapshot, {
      workspace: null,
      labels: composerContextToLabels({
        workingDirectory: { kind: "selected", path: "/home/alice/legacy-repo" },
        worktree: { kind: "none" },
      }),
    });
    useChatStore.setState({ conversationId: "conv_legacy_workspace", gitBranch: null });

    renderWithTooltips(<Composer {...composerProps()} />);

    expect(composerGitStatusArgsSpy).toHaveBeenCalledWith(
      expect.objectContaining({ workspace: "/home/alice/legacy-repo" }),
    );
    expect(screen.getByTestId("composer-workspace-dir")).toHaveAccessibleName(
      "Working directory: /home/alice/legacy-repo",
    );
  });

  it("dispatches the shared permission picker to the session setter", async () => {
    useChatStore.setState({
      conversationId: "shared-permissions",
      codexApprovalMode: "ask-for-approval",
    });
    const setApproval = vi
      .spyOn(useChatStore.getState(), "setCodexApprovalMode")
      .mockResolvedValue(undefined);
    renderWithTooltips(<Composer {...composerProps({ showCodexApprovalMode: true })} />);
    fireEvent.keyDown(screen.getByTestId("composer-permission-chip"), { key: "ArrowDown" });
    fireEvent.click(screen.getByTestId("composer-permission-option-full-access"));
    await waitFor(() => expect(setApproval).toHaveBeenCalledWith("full-access"));
  });

  it.each([
    { permissionLevel: 2, enabled: false },
    { permissionLevel: 3, enabled: false },
    { permissionLevel: 4, enabled: true },
  ])(
    "lets only the owner change the permission mode (level $permissionLevel)",
    async ({ permissionLevel, enabled }) => {
      useChatStore.setState({
        conversationId: "owner-only-permissions",
        codexApprovalMode: "ask-for-approval",
      });
      const setApproval = vi
        .spyOn(useChatStore.getState(), "setCodexApprovalMode")
        .mockResolvedValue(undefined);
      renderWithTooltips(
        <Composer {...composerProps({ showCodexApprovalMode: true, permissionLevel })} />,
      );
      const chip = screen.getByTestId("composer-permission-chip");
      if (enabled) {
        expect(chip).toBeEnabled();
        return;
      }
      expect(chip).toBeDisabled();
      fireEvent.pointerMove(chip.parentElement!, { pointerType: "mouse" });
      expect(await screen.findByRole("tooltip")).toHaveTextContent(
        "Only the session owner can change the permission mode",
      );
      fireEvent.keyDown(chip, { key: "ArrowDown" });
      expect(screen.queryByTestId("composer-permission-option-full-access")).toBeNull();
      expect(setApproval).not.toHaveBeenCalled();
    },
  );

  it("doesn't offer Read Only as a codex runtime switch", () => {
    useChatStore.setState({
      conversationId: "codex-no-read-only",
      codexApprovalMode: "read-only",
    });
    renderWithTooltips(<Composer {...composerProps({ showCodexApprovalMode: true })} />);
    const chip = screen.getByTestId("composer-permission-chip");
    // A session launched read-only still shows its live mode on the chip.
    expect(chip).toHaveTextContent("Read Only");
    fireEvent.keyDown(chip, { key: "ArrowDown" });
    expect(screen.getByTestId("composer-permission-option-full-access")).toBeInTheDocument();
    expect(screen.queryByTestId("composer-permission-option-read-only")).toBeNull();
  });
});

describe("Composer permission-mode shortcut", () => {
  beforeEach(() => {
    const {
      conversationId,
      sessionHarness,
      claudePermissionMode,
      codexApprovalMode,
      setClaudePermissionMode,
      setCodexApprovalMode,
    } = useChatStore.getState();
    // Zustand copies spies into later states, so restore both identity and setters.
    onTestFinished(() =>
      useChatStore.setState({
        conversationId,
        sessionHarness,
        claudePermissionMode,
        codexApprovalMode,
        setClaudePermissionMode,
        setCodexApprovalMode,
      }),
    );
  });
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    clearSessionDrafts();
  });

  /**
   * Spy on the Claude setter. By default the store lands on the requested mode;
   * *answer* can instead throw, or land on another mode, for a given request.
   */
  function spyClaudeSetter(answer: (mode: string, call: number) => string | Error = (m) => m) {
    let call = 0;
    return vi
      .spyOn(useChatStore.getState(), "setClaudePermissionMode")
      .mockImplementation(async (mode) => {
        const outcome = answer(mode, call++);
        if (outcome instanceof Error) throw outcome;
        useChatStore.setState({ claudePermissionMode: outcome });
      });
  }
  const refuseAuto = (mode: string) =>
    mode === "auto"
      ? new ApiError("Could not switch to auto mode", 503, "runner_unavailable")
      : mode;

  function renderClaudeSession(conversationId: string, mode = "default") {
    useChatStore.setState({
      conversationId,
      sessionHarness: "claude-native",
      claudePermissionMode: mode,
    });
    renderWithTooltips(<Composer {...composerProps({ showClaudePermissionMode: true })} />);
    return textarea();
  }
  const chip = () => screen.getByTestId("composer-permission-chip");
  const pressShiftTab = (input: HTMLElement) =>
    fireEvent.keyDown(input, { key: "Tab", shiftKey: true });
  const settled = () => waitFor(() => expect(chip()).toBeEnabled());
  const cycleTo = async (label: string) => {
    pressShiftTab(textarea());
    await waitFor(() => expect(chip()).toHaveTextContent(label));
    await settled();
  };

  it.each([
    ["enabled", null, [SHIFT_KEY, "Tab"]],
    ["read-only", "Read-only session", []],
  ])(
    "lists Shift+Tab on the chip only while the composer is %s",
    async (state, readOnlyReason, keys) => {
      useChatStore.setState({
        conversationId: `chip-${state}`,
        sessionHarness: "claude-native",
        claudePermissionMode: "default",
      });
      renderWithTooltips(
        <Composer {...composerProps({ showClaudePermissionMode: true, readOnlyReason })} />,
      );
      fireEvent.pointerMove(chip(), { pointerType: "mouse" });
      expect(tooltipKeys(await screen.findByRole("tooltip"))).toEqual(keys);
    },
  );

  it("cycles a Claude session's mode with Shift+Tab and keeps the draft focused", async () => {
    const setMode = spyClaudeSetter();
    const input = renderClaudeSession("cycle-claude");
    input.focus();
    fireEvent.change(input, { target: { value: "half-written prompt" } });
    expect(input).toHaveAttribute("aria-keyshortcuts", "Shift+Tab");

    expect(pressShiftTab(input)).toBe(false);
    await waitFor(() => expect(chip()).toHaveTextContent("Auto"));
    await settled();
    pressShiftTab(input);
    await waitFor(() => expect(chip()).toHaveTextContent("Accept edits"));

    expect(setMode.mock.calls.map(([mode]) => mode)).toEqual(["auto", "acceptEdits"]);
    expect(input).toHaveFocus();
    expect(input).toHaveValue("half-written prompt");
  });

  it("holds Shift+Tab without a second request while a change is in flight", async () => {
    let finish: () => void = () => {};
    const setMode = vi.spyOn(useChatStore.getState(), "setClaudePermissionMode").mockImplementation(
      () =>
        new Promise<void>((resolve) => {
          finish = resolve;
        }),
    );
    const input = renderClaudeSession("cycle-in-flight");

    pressShiftTab(input);
    await waitFor(() => expect(chip()).toBeDisabled());
    expect(input).not.toHaveAttribute("aria-keyshortcuts");
    expect(pressShiftTab(input)).toBe(false);
    expect(setMode).toHaveBeenCalledTimes(1);
    finish();
    await settled();
    expect(input).toHaveAttribute("aria-keyshortcuts", "Shift+Tab");
  });

  it("moves past a mode the server refused on the next press", async () => {
    const setMode = spyClaudeSetter(refuseAuto);
    const input = renderClaudeSession("cycle-refused");

    pressShiftTab(input);
    expect(await screen.findByText("Could not switch to auto mode")).toBeInTheDocument();
    await settled();
    pressShiftTab(input);
    await waitFor(() => expect(chip()).toHaveTextContent("Accept edits"));
    expect(setMode.mock.calls.map(([mode]) => mode)).toEqual(["auto", "acceptEdits"]);
  });

  it("moves past a mode the server confirmed as a different one", async () => {
    const setMode = spyClaudeSetter((mode) => (mode === "auto" ? "default" : mode));
    const input = renderClaudeSession("cycle-downgraded");

    pressShiftTab(input);
    await waitFor(() => expect(setMode).toHaveBeenCalledTimes(1));
    await settled();
    expect(chip()).toHaveTextContent("Manual");
    pressShiftTab(input);
    await waitFor(() => expect(chip()).toHaveTextContent("Accept edits"));
    expect(setMode.mock.calls.map(([mode]) => mode)).toEqual(["auto", "acceptEdits"]);
  });

  it("reaches a failed mode again on the next lap", async () => {
    const setMode = spyClaudeSetter((mode, call) =>
      call === 0 ? new TypeError("Failed to fetch") : mode,
    );
    const input = renderClaudeSession("cycle-next-lap");

    pressShiftTab(input);
    expect(await screen.findByText("Failed to fetch")).toBeInTheDocument();
    const step = async (label: string) => {
      await settled();
      pressShiftTab(input);
      await waitFor(() => expect(chip()).toHaveTextContent(label));
    };
    await step("Accept edits");
    await step("Plan");
    await step("Manual");
    await step("Auto");
    expect(setMode.mock.calls.map(([mode]) => mode)).toEqual([
      "auto",
      "acceptEdits",
      "plan",
      "default",
      "auto",
    ]);
  });

  it("starts from the selected mode again after a menu change", async () => {
    const setMode = spyClaudeSetter((mode, call) => (call === 0 ? refuseAuto(mode) : mode));
    const input = renderClaudeSession("cycle-menu-reset");
    const pick = async (mode: string) => {
      fireEvent.keyDown(chip(), { key: "ArrowDown" });
      fireEvent.click(screen.getByTestId(`composer-permission-option-${mode}`));
      await settled();
    };

    pressShiftTab(input);
    await screen.findByText("Could not switch to auto mode");
    await settled();
    await pick("plan");
    await pick("default");
    pressShiftTab(input);
    await waitFor(() => expect(chip()).toHaveTextContent("Auto"));
    expect(setMode.mock.calls.map(([mode]) => mode)).toEqual(["auto", "plan", "default", "auto"]);
  });

  it("cycles through every Codex mode, including Full Access, and wraps", async () => {
    useChatStore.setState({
      conversationId: "cycle-codex",
      sessionHarness: "codex-native",
      codexApprovalMode: "approve-for-me",
    });
    const setApproval = vi
      .spyOn(useChatStore.getState(), "setCodexApprovalMode")
      .mockImplementation(async (mode) => {
        useChatStore.setState({ codexApprovalMode: mode });
      });
    renderWithTooltips(<Composer {...composerProps({ showCodexApprovalMode: true })} />);

    await cycleTo("Full Access");
    await cycleTo("Ask for approval");
    await cycleTo("Approve for me");
    expect(setApproval.mock.calls.map(([mode]) => mode)).toEqual([
      "full-access",
      "ask-for-approval",
      "approve-for-me",
    ]);
  });

  it("moves past a failed Codex mode to Full Access on the next press", async () => {
    useChatStore.setState({
      conversationId: "cycle-codex-retry",
      sessionHarness: "codex-native",
      codexApprovalMode: "ask-for-approval",
    });
    let call = 0;
    const setApproval = vi
      .spyOn(useChatStore.getState(), "setCodexApprovalMode")
      .mockImplementation(async (mode) => {
        if (call++ === 0) throw new ApiError("Runner refused", 503, "runner_unavailable");
        useChatStore.setState({ codexApprovalMode: mode });
      });
    renderWithTooltips(<Composer {...composerProps({ showCodexApprovalMode: true })} />);

    pressShiftTab(textarea());
    await screen.findByText("Runner refused");
    await settled();
    expect(pressShiftTab(textarea())).toBe(false);
    await waitFor(() => expect(chip()).toHaveTextContent("Full Access"));
    expect(setApproval.mock.calls.map(([mode]) => mode)).toEqual(["approve-for-me", "full-access"]);
  });

  it.each([
    { name: "a read-only Codex session", harness: "codex-native", codex: "read-only" },
    { name: "a Claude session in Don't ask", harness: "claude-native", claude: "dontAsk" },
  ])("leaves the mode alone in $name, which the chip can't switch back to", (session) => {
    useChatStore.setState({
      conversationId: "cycle-off-menu",
      sessionHarness: session.harness,
      claudePermissionMode: session.claude ?? "",
      codexApprovalMode: session.codex ?? "",
    });
    const setMode = spyClaudeSetter();
    const setApproval = vi.spyOn(useChatStore.getState(), "setCodexApprovalMode");
    renderWithTooltips(
      <Composer
        {...composerProps(
          session.codex ? { showCodexApprovalMode: true } : { showClaudePermissionMode: true },
        )}
      />,
    );

    expect(textarea()).not.toHaveAttribute("aria-keyshortcuts");
    expect(pressShiftTab(textarea())).toBe(true);
    expect(setMode).not.toHaveBeenCalled();
    expect(setApproval).not.toHaveBeenCalled();
  });

  it("cycles through every Devin mode, including Dangerous, and wraps", async () => {
    useChatStore.setState({
      conversationId: "cycle-devin",
      sessionHarness: "devin-native",
      claudePermissionMode: "smart",
    });
    const setMode = spyClaudeSetter();
    renderWithTooltips(
      <Composer {...composerProps({ showClaudePermissionMode: true, modelPickerKind: "devin" })} />,
    );

    await cycleTo("Dangerous");
    await cycleTo("Normal");
    await cycleTo("Accept edits");
    await cycleTo("Smart");
    expect(setMode.mock.calls.map(([mode]) => mode)).toEqual([
      "dangerous",
      "normal",
      "accept-edits",
      "smart",
    ]);
  });

  it("leaves Shift+Tab to an open slash menu", () => {
    const setMode = spyClaudeSetter();
    const input = renderClaudeSession("cycle-slash");
    fireEvent.change(input, { target: { value: "/n" } });
    expect(activeRow()).not.toBeNull();

    expect(pressShiftTab(input)).toBe(false);
    expect(input).toHaveValue("/new ");
    expect(setMode).not.toHaveBeenCalled();
  });

  it.each([
    { name: "a session without a permission control", props: {} },
    { name: "a viewer", props: { showClaudePermissionMode: true, permissionLevel: 2 } },
    {
      name: "a read-only session",
      props: { showClaudePermissionMode: true, readOnlyReason: "Session is read-only" },
    },
    {
      name: "an unreachable session",
      props: { showClaudePermissionMode: true, unreachable: true },
    },
  ])("leaves Shift+Tab to the browser for $name", ({ props }) => {
    useChatStore.setState({
      conversationId: "cycle-inert",
      sessionHarness: "claude-native",
      claudePermissionMode: "default",
    });
    const setMode = spyClaudeSetter();
    renderWithTooltips(<Composer {...composerProps(props)} />);

    expect(textarea()).not.toHaveAttribute("aria-keyshortcuts");
    expect(pressShiftTab(textarea())).toBe(true);
    expect(setMode).not.toHaveBeenCalled();
  });

  describe("/permissions", () => {
    function renderPermissionSession(harness: string, props: Parameters<typeof composerProps>[0]) {
      useChatStore.setState({
        conversationId: `permissions-${harness}`,
        sessionHarness: harness,
        claudePermissionMode: harness === "devin-native" ? "normal" : "default",
        codexApprovalMode: "ask-for-approval",
      });
      const onSend = vi.fn();
      renderWithTooltips(<Composer {...composerProps({ onSend, ...props })} />);
      return onSend;
    }
    const renderCodexSession = (props: Parameters<typeof composerProps>[0] = {}) =>
      renderPermissionSession("codex-native", { showCodexApprovalMode: true, ...props });

    const sendButton = () => screen.getByRole("button", { name: "Send" });

    it("opens the Codex approval-mode control on submit without sending", async () => {
      const setMode = spyClaudeSetter();
      const setApproval = vi
        .spyOn(useChatStore.getState(), "setCodexApprovalMode")
        .mockResolvedValue(undefined);
      const onSend = renderCodexSession();
      fireEvent.change(textarea(), { target: { value: "/permissions" } });
      // Send skips the slash menu, which would otherwise take the Enter.
      fireEvent.click(sendButton());

      expect(onSend).not.toHaveBeenCalled();
      expect(textarea()).toHaveValue("");
      expect(await screen.findByTestId("composer-permission-menu")).toBeVisible();
      fireEvent.click(screen.getByTestId("composer-permission-option-full-access"));
      await waitFor(() => expect(setApproval).toHaveBeenCalledWith("full-access"));
      expect(setMode).not.toHaveBeenCalled();
      expect(onSend).not.toHaveBeenCalled();
    });

    it("lists /permissions and opens the control from the slash menu", async () => {
      const onSend = renderCodexSession();
      fireEvent.change(textarea(), { target: { value: "/perm" } });
      expect(screen.getByTestId("slash-menu-item-permissions")).toHaveTextContent(
        "/permissionsChange the approval mode for this session",
      );
      fireEvent.keyDown(textarea(), { key: "Enter" });

      expect(await screen.findByTestId("composer-permission-menu")).toBeVisible();
      expect(textarea()).toHaveValue("");
      expect(onSend).not.toHaveBeenCalled();
    });

    it("refuses to reopen the control while a change is in flight", async () => {
      let finish: () => void = () => {};
      const setApproval = vi
        .spyOn(useChatStore.getState(), "setCodexApprovalMode")
        .mockImplementation(
          () =>
            new Promise<void>((resolve) => {
              finish = resolve;
            }),
        );
      const onSend = renderCodexSession();
      fireEvent.change(textarea(), { target: { value: "/permissions" } });
      fireEvent.click(sendButton());
      fireEvent.click(await screen.findByTestId("composer-permission-option-approve-for-me"));
      await waitFor(() => expect(screen.getByTestId("composer-permission-chip")).toBeDisabled());

      fireEvent.change(textarea(), { target: { value: "/permissions" } });
      fireEvent.click(sendButton());
      expect(screen.getByText("The permission mode can't be changed right now")).toBeVisible();
      expect(screen.queryByTestId("composer-permission-menu")).toBeNull();
      expect(onSend).not.toHaveBeenCalled();
      expect(setApproval).toHaveBeenCalledTimes(1);
      finish();
      await waitFor(() => expect(screen.getByTestId("composer-permission-chip")).toBeEnabled());
      expect(screen.queryByTestId("composer-permission-menu")).toBeNull();

      fireEvent.change(textarea(), { target: { value: "/permissions" } });
      fireEvent.click(sendButton());
      expect(await screen.findByTestId("composer-permission-menu")).toBeVisible();
      expect(textarea()).toHaveValue("");
      expect(onSend).not.toHaveBeenCalled();
    });

    // Claude's /permissions edits tool rules, not the mode; Devin has no confirmed equivalent.
    it.each([
      {
        name: "claude-native",
        harness: "claude-native",
        props: { showClaudePermissionMode: true },
      },
      {
        name: "devin-native",
        harness: "devin-native",
        props: { showClaudePermissionMode: true, modelPickerKind: "devin" as const },
      },
      { name: "claude-sdk", harness: "claude-sdk", props: {} },
    ])("is not listed, and stays plain text, on $name", ({ harness, props }) => {
      const setMode = spyClaudeSetter();
      const onSend = renderPermissionSession(harness, props);
      fireEvent.change(textarea(), { target: { value: "/" } });
      expect(screen.getByTestId("slash-menu-item-help")).toBeInTheDocument();
      expect(screen.queryByTestId("slash-menu-item-permissions")).toBeNull();

      fireEvent.change(textarea(), { target: { value: "/permissions" } });
      fireEvent.click(sendButton());
      expect(onSend).toHaveBeenCalledWith("/permissions", undefined);
      expect(screen.queryByTestId("composer-permission-menu")).toBeNull();
      expect(setMode).not.toHaveBeenCalled();
    });

    it("explains why a non-owner can't open the control and sends nothing", () => {
      const onSend = renderCodexSession({ permissionLevel: 3 });
      fireEvent.change(textarea(), { target: { value: "/permissions" } });
      fireEvent.keyDown(textarea(), { key: "Enter" });

      expect(
        screen.getByText("Only the session owner can change the permission mode"),
      ).toBeVisible();
      expect(screen.queryByTestId("composer-permission-menu")).toBeNull();
      expect(onSend).not.toHaveBeenCalled();
    });

    it("rejects arguments without opening the control or sending", () => {
      const onSend = renderCodexSession();
      fireEvent.change(textarea(), { target: { value: "/permissions full-access" } });
      fireEvent.keyDown(textarea(), { key: "Enter" });

      expect(screen.getByText("/permissions does not accept arguments")).toBeVisible();
      expect(screen.queryByTestId("composer-permission-menu")).toBeNull();
      expect(onSend).not.toHaveBeenCalled();
    });
  });
});

describe("Composer background tasks", () => {
  beforeEach(() => {
    clearSessionDrafts();
    setComposerState({
      conversationId: "conv_background_tasks",
      sessionHarness: "claude-native",
      backgroundTaskCount: 0,
      backgroundTasks: [],
      skills: [],
    });
  });

  afterEach(() => {
    cleanup();
    useChatStore.setState({ backgroundTaskCount: 0, backgroundTasks: [] });
    clearSessionDrafts();
  });

  it.each([false, true])(
    "keeps a running monitor reachable after foreground work ends (mobile=%s)",
    (mobile) => {
      const mediaQuery = window.matchMedia("(max-width: 1180.98px)");
      const matchMedia = vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
        ...mediaQuery,
        media: query,
        matches: mobile && query === "(max-width: 1180.98px)",
      }));
      onTestFinished(() => matchMedia.mockRestore());
      useChatStore.setState({
        backgroundTaskCount: 1,
        backgroundTasks: [
          {
            id: "monitor-ci",
            type: "shell",
            status: "running",
            description: "Watch PR checks",
            command: "gh pr checks 123 --watch",
          },
        ],
      });
      renderWithTooltips(
        <MobileHeaderControlsProvider>
          <MobileHeaderControlsSlot sessionId="conv_background_tasks" />
          <Composer {...composerProps()} />
        </MobileHeaderControlsProvider>,
      );

      const controls = screen.getByTestId(
        mobile ? "mobile-header-controls-slot" : "composer-workspace-controls",
      );
      const trigger = within(controls).getByRole("button", {
        name: "1 background task still running",
      });
      expect(screen.getAllByTestId("background-task-pill")).toHaveLength(1);
      if (mobile) expect(screen.queryByTestId("composer-workspace-controls")).toBeNull();
      expect(trigger).toHaveTextContent("1");
      expect(screen.queryByTestId("subagent-task-pill")).toBeNull();
      fireEvent.click(trigger);
      const dialog = screen.getByRole("dialog", { name: "1 background task" });
      expect(dialog).toHaveTextContent("Watch PR checks");
      expect(dialog).toHaveTextContent("gh pr checks 123 --watch");
    },
  );

  it("shows live task counts and removes the control when all tasks finish", () => {
    renderWithTooltips(<Composer {...composerProps()} />);
    expect(screen.queryByTestId("background-task-pill")).toBeNull();

    act(() => useChatStore.setState({ backgroundTaskCount: 2 }));
    expect(
      screen.getByRole("button", { name: "2 background tasks still running" }),
    ).toHaveTextContent("2");

    act(() => useChatStore.setState({ backgroundTaskCount: 0 }));
    expect(screen.queryByTestId("background-task-pill")).toBeNull();
  });

  it("lets one outside click focus the composer and resume typing", async () => {
    const user = userEvent.setup();
    const props = composerProps();
    useChatStore.setState({ backgroundTaskCount: 1 });
    renderWithTooltips(<Composer {...props} />);

    await user.click(screen.getByRole("button", { name: "1 background task still running" }));
    expect(screen.getByRole("dialog", { name: "1 background task" })).toBeVisible();
    await user.click(textarea());
    expect(screen.queryByRole("dialog", { name: "1 background task" })).toBeNull();
    expect(textarea()).toHaveFocus();
    await user.keyboard("Keep monitoring");
    expect(textarea()).toHaveValue("Keep monitoring");
    expect(props.onSend).not.toHaveBeenCalled();
  });
});

describe("Composer effort slash-command visibility", () => {
  beforeEach(() => {
    setComposerState({ conversationId: "conv_test", skills: [] });
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("omits /effort from suggestions when effort controls are hidden", () => {
    // /compact is native-wrapper-only (#1139); render a native session so it
    // stays present as the control row used to anchor this assertion.
    render(<Composer {...composerProps({ showEffort: false, isNativeWrapper: true })} />);
    fireEvent.change(textarea(), { target: { value: "/" } });

    // Row testids — /compact is hidden for non-native-wrapper sessions,
    // so verify /context is present instead.
    expect(screen.queryByTestId("slash-menu-item-effort")).toBeNull();
    expect(screen.getByTestId("slash-menu-item-context")).toBeInTheDocument();
  });

  it("shows /compact for a claude-sdk session", () => {
    // claude-sdk is not a native wrapper, but its runner sends /compact to
    // the live SDK client to trigger native compaction, so the command is
    // offered even though isNativeWrapper is false.
    useChatStore.setState({ sessionHarness: "claude-sdk" });
    render(<Composer {...composerProps({ isNativeWrapper: false })} />);
    fireEvent.change(textarea(), { target: { value: "/" } });
    expect(screen.getByTestId("slash-menu-item-compact")).toBeInTheDocument();
  });

  it("hides /compact for a non-native, non-claude-sdk session", () => {
    // Other in-process SDK harnesses (openai-agents) have no /compact path
    // yet, so the command stays hidden.
    useChatStore.setState({ sessionHarness: "openai-agents" });
    render(<Composer {...composerProps({ isNativeWrapper: false })} />);
    fireEvent.change(textarea(), { target: { value: "/" } });
    expect(screen.queryByTestId("slash-menu-item-compact")).toBeNull();
  });

  it("shows /model in suggestions for in-process and picker-backed native sessions", () => {
    // Type just "/" (like the /effort case) so the highlight overlay shows
    // only "/" — keeps the menu row the sole "/model" match.
    // Default (isTerminalFirst false) → /model offered.
    const { unmount } = render(<Composer {...composerProps()} />);
    fireEvent.change(textarea(), { target: { value: "/" } });
    expect(screen.getByTestId("slash-menu-item-model")).toBeInTheDocument();
    unmount();

    // Terminal-first SDK session (embedded Omnigent REPL terminal, no
    // native wrapper) → still an in-process harness, /model stays offered.
    const { unmount: unmountSdk } = render(
      <Composer {...composerProps({ isTerminalFirst: true })} />,
    );
    fireEvent.change(textarea(), { target: { value: "/" } });
    expect(screen.getByText("/model")).toBeInTheDocument();
    unmountSdk();

    // Native wrapper without the model picker → /model suppressed.
    const { unmount: unmountNativeNoPicker } = render(
      <Composer {...composerProps({ isTerminalFirst: true, isNativeWrapper: true })} />,
    );
    fireEvent.change(textarea(), { target: { value: "/" } });
    expect(screen.queryByTestId("slash-menu-item-model")).toBeNull();
    unmountNativeNoPicker();

    // claude-native and codex-native (wrapper WITH the model picker) →
    // /model offered; it routes to setModel so the override propagates via
    // the runner.
    const { unmount: unmountClaude } = render(
      <Composer
        {...composerProps({
          isTerminalFirst: true,
          isNativeWrapper: true,
          showModels: true,
          modelPickerKind: "claude",
          codexModelOptions: CLAUDE_MODEL_OPTIONS,
        })}
      />,
    );
    fireEvent.change(textarea(), { target: { value: "/" } });
    expect(screen.getByTestId("slash-menu-item-model")).toBeInTheDocument();
    unmountClaude();

    render(
      <Composer
        {...composerProps({
          isTerminalFirst: true,
          isNativeWrapper: true,
          showModels: true,
          modelPickerKind: "codex",
        })}
      />,
    );
    fireEvent.change(textarea(), { target: { value: "/" } });
    expect(screen.getByTestId("slash-menu-item-model")).toBeInTheDocument();
  });
});

describe("Composer MCP status command", () => {
  let previous: ChatState;

  beforeEach(() => {
    previous = useChatStore.getState();
    setComposerState({ conversationId: "conv_mcp", boundAgentId: null, skills: [] });
  });

  afterEach(() => {
    cleanup();
    useChatStore.setState(previous, true);
    composerSessionSnapshot.hostId = null;
    hostMcpQueryMock.mockReset();
    hostMcpQueryMock.mockReturnValue({ data: [], isLoading: false, isError: false });
    sessionAgentQueryMock.mockReset();
    sessionAgentQueryMock.mockReturnValue({ data: undefined, isError: false });
    liveMcpQueryMock.mockReset();
    liveMcpQueryMock.mockReturnValue({ data: undefined, isError: false });
    liveMcpReconnectMock.mockReset();
    liveMcpReconnectMock.mockReturnValue({
      reconnect: vi.fn(),
      reconnectingName: null,
      error: null,
      clearError: vi.fn(),
    });
    liveMcpToggleMock.mockReset();
    liveMcpToggleMock.mockReturnValue({
      setEnabled: vi.fn(),
      pending: null,
      error: null,
      clearError: vi.fn(),
    });
  });

  it("shows the effective session MCPs in a read-only panel", () => {
    setComposerState({
      boundAgentId: "agent_mcp",
      skills: [{ name: "mcp-builder", description: "Build MCP servers" }],
    });
    const onSendSlashCommand = vi.fn();
    render(
      <MemoryRouter>
        <Composer
          {...composerProps({
            agents: [
              {
                id: "agent_mcp",
                name: "MCP agent",
                mcp_servers: [
                  { name: "github", transport: "http", description: "GitHub tools" },
                  { name: "local-files", transport: "stdio" },
                ],
              },
              {
                id: "wrong_agent",
                name: "Wrong agent",
                mcp_servers: [{ name: "wrong-server", transport: "stdio" }],
              },
            ],
            selectedAgentId: "wrong_agent",
            onSendSlashCommand,
          })}
        />
      </MemoryRouter>,
    );

    fireEvent.change(textarea(), { target: { value: "/" } });
    fireEvent.click(screen.getByTestId("slash-menu-item-mcp"));

    expect(textarea()).toHaveValue("/mcp");
    const panel = screen.getByTestId("mcp-server-menu");
    expect(panel).toHaveTextContent("Enabled for this session");
    expect(panel).toHaveTextContent("github");
    expect(panel).toHaveTextContent("GitHub tools");
    expect(panel).toHaveTextContent("local-files");
    expect(panel).not.toHaveTextContent("wrong-server");
    expect(within(panel).getByRole("link", { name: "Go to Settings" })).toHaveAttribute(
      "href",
      "/settings/harnesses",
    );

    fireEvent.keyDown(textarea(), { key: "ArrowDown" });
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(textarea()).toHaveValue("/mcp");
    expect(onSendSlashCommand).not.toHaveBeenCalled();
  });

  /** What the composer told the inventory hook to do about re-reading, given its data. */
  function hostPollInterval(servers: UseHarnessInventoryModule.HostMcpServer[]): number | false {
    const calls = hostMcpQueryMock.mock.calls as unknown as unknown[][];
    const decide = calls.at(-1)?.[2];
    if (typeof decide !== "function") throw new Error("no refetch decision passed");
    return (decide as (s: UseHarnessInventoryModule.HostMcpServer[]) => number | false)(servers);
  }

  const trackerService = {
    id: "tracker",
    title: "Tracker",
    description: "Work tracker tools",
    auth: "oauth" as const,
    connected: false,
    tools: ["search"],
    connect_provider: "mcp-tracker",
  };

  function renderWithRegistry(agentServers: { name: string; transport: string }[]) {
    setComposerState({ boundAgentId: "agent_registry" });
    return render(
      <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, enabled_connections: ["mcp"] }}>
        <MemoryRouter>
          <Composer
            {...composerProps({
              agents: [{ id: "agent_registry", name: "Registry agent", mcp_servers: agentServers }],
              selectedAgentId: "agent_registry",
            })}
          />
        </MemoryRouter>
      </CapabilitiesProvider>,
    );
  }

  it("marks a registry service that needs sign-in and signs it in from the panel", async () => {
    vi.mocked(registryRequest).mockReset();
    vi.mocked(authorizeRegistryService).mockReset();
    vi.mocked(registryRequest).mockResolvedValue({ data: [trackerService] });
    let finishSignIn!: () => void;
    vi.mocked(authorizeRegistryService).mockReturnValue(
      new Promise<void>((resolve) => {
        finishSignIn = resolve;
      }),
    );
    renderWithRegistry([
      { name: "tracker", transport: "registry" },
      { name: "local-files", transport: "stdio" },
    ]);

    fireEvent.change(textarea(), { target: { value: "/mcp" } });
    const tracker = await screen.findByTestId("mcp-server-row-tracker");
    expect(tracker).toHaveTextContent("Work tracker tools");
    expect(tracker).toHaveTextContent("Sign-in required");
    // A custom server has no account state and no action.
    expect(screen.getByTestId("mcp-server-row-local-files")).not.toHaveTextContent("Sign-in");
    expect(screen.getAllByRole("button", { name: "Sign in" })).toHaveLength(1);

    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
    expect(authorizeRegistryService).toHaveBeenCalledWith(
      trackerService,
      expect.any(AbortSignal),
      undefined,
    );
    expect(await screen.findByRole("button", { name: "Signing in…" })).toBeDisabled();

    vi.mocked(registryRequest).mockResolvedValue({
      data: [{ ...trackerService, connected: true }],
    });
    await act(async () => finishSignIn());
    await waitFor(() =>
      expect(screen.getByTestId("mcp-server-row-tracker")).toHaveTextContent("Connected"),
    );
    expect(screen.queryByRole("button", { name: /Sign/ })).toBeNull();
  });

  it("reports a cancelled sign-in on the row and lets the user retry", async () => {
    vi.mocked(registryRequest).mockReset();
    vi.mocked(authorizeRegistryService).mockReset();
    vi.mocked(registryRequest).mockResolvedValue({ data: [trackerService] });
    vi.mocked(authorizeRegistryService).mockRejectedValue(
      new Error("Sign-in cancelled. Try again when ready."),
    );
    renderWithRegistry([{ name: "tracker", transport: "registry" }]);

    fireEvent.change(textarea(), { target: { value: "/mcp" } });
    fireEvent.click(await screen.findByRole("button", { name: "Sign in" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Sign-in cancelled");
    expect(screen.getByRole("button", { name: "Sign in" })).not.toBeDisabled();
  });

  it.each(["bearer", "databricks"] as const)(
    "sends a %s service to Settings instead of a popup",
    async (auth) => {
      vi.mocked(registryRequest).mockReset();
      vi.mocked(registryRequest).mockResolvedValue({
        data: [{ ...trackerService, id: "wiki", auth }],
      });
      renderWithRegistry([{ name: "wiki", transport: "registry" }]);
      fireEvent.change(textarea(), { target: { value: "/mcp" } });
      expect(await screen.findByRole("link", { name: "Sign in from Settings" })).toHaveAttribute(
        "href",
        "/settings/mcp",
      );
      expect(screen.queryByRole("button", { name: "Sign in" })).toBeNull();
    },
  );

  it("does not reuse the previous open's catalog when /mcp is reopened", async () => {
    vi.mocked(registryRequest).mockReset();
    vi.mocked(registryRequest).mockResolvedValue({ data: [trackerService] });
    renderWithRegistry([{ name: "tracker", transport: "registry" }]);
    fireEvent.change(textarea(), { target: { value: "/mcp" } });
    expect(await screen.findByRole("button", { name: "Sign in" })).toBeInTheDocument();

    fireEvent.change(textarea(), { target: { value: "" } });
    fireEvent.change(textarea(), { target: { value: "/mcp" } });

    // The account may have been connected from Settings since the last open, so
    // nothing from it is shown, not even for the frame before the new read lands.
    expect(screen.getByTestId("mcp-server-row-tracker")).not.toHaveTextContent("Sign-in required");
    expect(screen.queryByRole("button", { name: "Sign in" })).toBeNull();
    expect(await screen.findByRole("button", { name: "Sign in" })).toBeInTheDocument();
  });

  it("does not greet the next open with a sign-in that failed after the panel closed", async () => {
    vi.mocked(registryRequest).mockReset();
    vi.mocked(authorizeRegistryService).mockReset();
    vi.mocked(registryRequest).mockResolvedValue({ data: [trackerService] });
    let rejectPopup!: (error: Error) => void;
    vi.mocked(authorizeRegistryService).mockReturnValue(
      new Promise<void>((_resolve, reject) => {
        rejectPopup = reject;
      }),
    );
    renderWithRegistry([{ name: "tracker", transport: "registry" }]);
    fireEvent.change(textarea(), { target: { value: "/mcp" } });
    fireEvent.click(await screen.findByRole("button", { name: "Sign in" }));

    fireEvent.change(textarea(), { target: { value: "" } });
    await act(async () => {
      rejectPopup(new Error("Sign-in cancelled. Try again when ready."));
    });
    fireEvent.change(textarea(), { target: { value: "/mcp" } });

    await screen.findByTestId("mcp-server-row-tracker");
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("shows no account state until a catalog read from this open has landed", () => {
    vi.mocked(registryRequest).mockReset();
    // Still in flight: a state left from an earlier open would offer a popup
    // the user may have already completed in Settings.
    vi.mocked(registryRequest).mockReturnValue(new Promise(() => {}));
    renderWithRegistry([{ name: "tracker", transport: "registry" }]);
    fireEvent.change(textarea(), { target: { value: "/mcp" } });

    const row = screen.getByTestId("mcp-server-row-tracker");
    expect(row).not.toHaveTextContent("Sign-in required");
    expect(row).not.toHaveTextContent("Connected");
    expect(row).not.toHaveTextContent("Not available");
    expect(screen.queryByRole("button", { name: "Sign in" })).toBeNull();
  });

  it("marks a registry server the loaded catalog no longer lists as unavailable", async () => {
    vi.mocked(registryRequest).mockReset();
    vi.mocked(registryRequest).mockResolvedValue({ data: [trackerService] });
    renderWithRegistry([
      { name: "tracker", transport: "registry" },
      { name: "retired", transport: "registry" },
    ]);
    fireEvent.change(textarea(), { target: { value: "/mcp" } });
    expect(await screen.findByTestId("mcp-server-row-retired")).toHaveTextContent(
      "Not available to your account",
    );
    expect(screen.getByTestId("mcp-server-row-tracker")).toHaveTextContent("Sign-in required");
  });

  it("reports a catalog that could not be read without hiding the rows", async () => {
    vi.mocked(registryRequest).mockReset();
    vi.mocked(registryRequest).mockRejectedValue(new Error("registry down"));
    renderWithRegistry([{ name: "tracker", transport: "registry" }]);
    fireEvent.change(textarea(), { target: { value: "/mcp" } });
    expect(await screen.findByRole("status")).toHaveTextContent(
      "Couldn’t check MCP service connections.",
    );
    expect(screen.getByTestId("mcp-server-row-tracker")).not.toHaveTextContent("Sign-in");
  });

  it("does not read the registry when the server has it off", () => {
    vi.mocked(registryRequest).mockReset();
    setComposerState({ boundAgentId: "agent_registry" });
    render(
      <MemoryRouter>
        <Composer
          {...composerProps({
            agents: [
              {
                id: "agent_registry",
                name: "Registry agent",
                mcp_servers: [{ name: "tracker", transport: "registry" }],
              },
            ],
            selectedAgentId: "agent_registry",
          })}
        />
      </MemoryRouter>,
    );
    fireEvent.change(textarea(), { target: { value: "/mcp" } });
    expect(screen.getByTestId("mcp-server-row-tracker")).not.toHaveTextContent("Sign-in");
    expect(registryRequest).not.toHaveBeenCalled();
  });

  it("does not read the registry when no row is a registry service", () => {
    vi.mocked(registryRequest).mockReset();
    renderWithRegistry([{ name: "local-files", transport: "stdio" }]);
    fireEvent.change(textarea(), { target: { value: "/mcp" } });
    expect(screen.getByTestId("mcp-server-row-local-files")).toBeInTheDocument();
    expect(registryRequest).not.toHaveBeenCalled();
  });

  it("shows an empty state and stays absent before the session starts", () => {
    setComposerState({ boundAgentId: "agent_empty" });
    const { unmount } = render(
      <MemoryRouter>
        <Composer
          {...composerProps({
            agents: [{ id: "agent_empty", name: "Empty agent", mcp_servers: [] }],
            selectedAgentId: "agent_empty",
          })}
        />
      </MemoryRouter>,
    );
    fireEvent.change(textarea(), { target: { value: "/mcp" } });
    expect(screen.getByRole("status")).toHaveTextContent(
      "No MCP servers enabled for this session.",
    );
    unmount();

    setComposerState({ conversationId: null });
    render(<Composer {...composerProps()} />);
    fireEvent.change(textarea(), { target: { value: "/" } });
    expect(screen.queryByTestId("slash-menu-item-mcp")).toBeNull();
  });

  it("shows native MCPs and navigates to their harness settings without blurring", async () => {
    const user = userEvent.setup();
    function Location() {
      const location = useLocation();
      return (
        <output data-testid="location">
          {location.pathname}
          {location.search}
        </output>
      );
    }
    composerSessionSnapshot.hostId = "host_native";
    setComposerState({ boundAgentId: "agent_native", sessionHarness: "codex-native" });
    hostMcpQueryMock.mockReturnValue({
      data: [
        {
          name: "docs",
          harness: "codex",
          transport: "http",
          scope: "user",
          url_host: "docs.example.com",
        },
        {
          name: "host-only",
          harness: "codex",
          transport: "stdio",
          scope: "user",
        },
        {
          name: "github",
          harness: "claude",
          transport: "stdio",
          scope: "user",
        },
      ],
      isLoading: false,
      isError: false,
    });
    render(
      <MemoryRouter>
        <Location />
        <Composer
          {...composerProps({
            agents: [
              {
                id: "agent_native",
                name: "Native agent",
                mcp_servers: [
                  { name: "docs", transport: "http", description: "Agent docs" },
                  { name: "agent-only", transport: "stdio" },
                ],
              },
            ],
          })}
        />
      </MemoryRouter>,
    );

    fireEvent.change(textarea(), { target: { value: "/mcp" } });

    const panel = screen.getByTestId("mcp-server-menu");
    expect(panel).toHaveTextContent("docs");
    expect(panel).toHaveTextContent("Agent docs");
    expect(panel).not.toHaveTextContent("docs.example.com");
    expect(panel).toHaveTextContent("host-only");
    expect(panel).toHaveTextContent("agent-only");
    expect(panel).not.toHaveTextContent("github");
    expect(hostMcpQueryMock).toHaveBeenCalledWith("host_native", true, expect.any(Function));
    await user.click(textarea());
    await user.pointer({ target: panel, keys: "[MouseLeft>]" });
    expect(textarea()).toHaveFocus();
    await user.pointer({ keys: "[/MouseLeft]" });
    await user.click(within(panel).getByRole("link", { name: "Go to Settings" }));
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/settings/harnesses/codex-native?host=host_native",
    );
  });

  it.each([false, true])(
    "distinguishes host loading and errors without hiding agent MCPs: %j",
    (hasAgentServers) => {
      const mcpServers = hasAgentServers
        ? [{ name: "known-agent-server", transport: "stdio" as const }]
        : [];
      composerSessionSnapshot.hostId = "host_native";
      setComposerState({ boundAgentId: "agent_native", sessionHarness: "codex-native" });
      hostMcpQueryMock.mockReturnValue({ data: undefined, isLoading: true, isError: false });
      const props = composerProps({
        agents: [{ id: "agent_native", name: "Native agent", mcp_servers: mcpServers }],
      });
      const { unmount } = render(
        <MemoryRouter>
          <Composer {...props} />
        </MemoryRouter>,
      );
      fireEvent.change(textarea(), { target: { value: "/mcp" } });
      expect(screen.getByRole("status")).toHaveTextContent("Loading MCP servers…");
      if (mcpServers.length)
        expect(screen.getByTestId("mcp-server-menu")).toHaveTextContent("known-agent-server");
      unmount();

      hostMcpQueryMock.mockReturnValue({ data: undefined, isLoading: false, isError: true });
      render(
        <MemoryRouter>
          <Composer
            {...composerProps({
              agents: [
                {
                  id: "agent_native",
                  name: "Native agent",
                  mcp_servers: [{ name: "known-agent-server", transport: "stdio" }],
                },
              ],
            })}
          />
        </MemoryRouter>,
      );
      fireEvent.change(textarea(), { target: { value: "/mcp" } });
      const panel = screen.getByTestId("mcp-server-menu");
      expect(panel).toHaveTextContent("known-agent-server");
      expect(screen.getByRole("status")).toHaveTextContent(
        "Couldn’t load MCP servers from this session’s host.",
      );
    },
  );

  it("shows a host server's reported account state and polls while sign-in is due", () => {
    composerSessionSnapshot.hostId = "host_native";
    setComposerState({ boundAgentId: "agent_native", sessionHarness: "claude-native" });
    const hostRows = [
      {
        name: "github",
        harness: "claude",
        transport: "stdio",
        scope: "user",
        auth_status: "connected",
      },
      {
        name: "linear",
        harness: "claude",
        transport: "http",
        scope: "user",
        url_host: "mcp.linear.app",
        auth_status: "sign_in_required",
        sign_in_url: "https://auth.example.com/start?state=abc",
      },
      { name: "local-files", harness: "claude", transport: "stdio", scope: "user" },
    ] satisfies UseHarnessInventoryModule.HostMcpServer[];
    hostMcpQueryMock.mockReturnValue({ data: hostRows, isLoading: false, isError: false });
    const { rerender } = render(
      <MemoryRouter>
        <Composer
          {...composerProps({
            agents: [{ id: "agent_native", name: "Native agent", mcp_servers: [] }],
          })}
        />
      </MemoryRouter>,
    );
    fireEvent.change(textarea(), { target: { value: "/mcp" } });

    expect(screen.getByTestId("mcp-server-row-github")).toHaveTextContent("Connected");
    const linear = screen.getByTestId("mcp-server-row-linear");
    expect(linear).toHaveTextContent("Sign-in required");
    // The host's own sign-in page opens in a new tab; nothing runs in the composer.
    const signIn = within(linear).getByRole("link", { name: "Sign in" });
    expect(signIn).toHaveAttribute("href", "https://auth.example.com/start?state=abc");
    expect(signIn).toHaveAttribute("target", "_blank");
    expect(screen.queryByRole("button", { name: "Sign in" })).toBeNull();
    expect(screen.getByTestId("mcp-server-row-local-files")).not.toHaveTextContent("Sign-in");
    expect(hostPollInterval(hostRows)).toBe(5000);

    // Once the host reports the account connected, the row follows and polling stops.
    const connected = hostRows.map((row) =>
      row.name === "linear" ? { ...row, auth_status: "connected", sign_in_url: null } : row,
    ) satisfies UseHarnessInventoryModule.HostMcpServer[];
    hostMcpQueryMock.mockReturnValue({ data: connected, isLoading: false, isError: false });
    rerender(
      <MemoryRouter>
        <Composer
          {...composerProps({
            agents: [{ id: "agent_native", name: "Native agent", mcp_servers: [] }],
          })}
        />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("mcp-server-row-linear")).toHaveTextContent("Connected");
    expect(screen.queryByRole("link", { name: "Sign in" })).toBeNull();
    expect(hostPollInterval(connected)).toBe(false);

    // Closing the panel disables the read, so a pending sign-in stops polling too.
    fireEvent.change(textarea(), { target: { value: "" } });
    expect(hostMcpQueryMock).toHaveBeenLastCalledWith("host_native", false, expect.any(Function));
  });

  it.each([
    { loadsUserSettings: undefined, agentLoaded: true, agentFailed: false, userRowShown: true },
    // `skills: none` runs claude-sdk with no setting sources: only managed servers load.
    { loadsUserSettings: false, agentLoaded: true, agentFailed: false, userRowShown: false },
    // The session's agent is still loading.
    { loadsUserSettings: undefined, agentLoaded: false, agentFailed: false, userRowShown: false },
    // Its request failed: managed servers only, with a status saying why.
    { loadsUserSettings: undefined, agentLoaded: false, agentFailed: true, userRowShown: false },
    // A failed refetch keeps the earlier agent's data: still managed only, with the status.
    { loadsUserSettings: undefined, agentLoaded: true, agentFailed: true, userRowShown: false },
  ])(
    "lists the host's Claude servers in a claude-sdk session: %j",
    ({ loadsUserSettings, agentLoaded, agentFailed, userRowShown }) => {
      composerSessionSnapshot.hostId = "host_sdk";
      setComposerState({ boundAgentId: "agent_sdk", sessionHarness: "claude-sdk" });
      const agent = {
        id: "agent_sdk",
        name: "SDK agent",
        mcp_servers: [],
        loads_user_settings: loadsUserSettings,
      };
      sessionAgentQueryMock.mockReturnValue({
        data: agentLoaded ? agent : undefined,
        isError: agentFailed,
      });
      const hostRows = [
        {
          name: "corp-tools",
          harness: "claude",
          transport: "http",
          scope: "user",
          managed: true,
          auth_status: "connected",
        },
        {
          name: "linear",
          harness: "claude",
          transport: "http",
          scope: "user",
          auth_status: "sign_in_required",
          sign_in_url: "https://auth.example.com/start",
        },
        { name: "codex-only", harness: "codex", transport: "stdio", scope: "user" },
      ] satisfies UseHarnessInventoryModule.HostMcpServer[];
      hostMcpQueryMock.mockReturnValue({ data: hostRows, isLoading: false, isError: false });
      render(
        <MemoryRouter>
          <Composer {...composerProps({ agents: [agent] })} />
        </MemoryRouter>,
      );
      fireEvent.change(textarea(), { target: { value: "/mcp" } });

      expect(hostMcpQueryMock).toHaveBeenCalledWith("host_sdk", true, expect.any(Function));
      expect(screen.getByTestId("mcp-server-row-corp-tools")).toHaveTextContent("Connected");
      expect(screen.queryByTestId("mcp-server-row-linear") !== null).toBe(userRowShown);
      expect(screen.queryByTestId("mcp-server-row-codex-only")).toBeNull();
      expect(
        screen.queryByText(
          "Couldn’t load this session’s agent, so only managed MCP servers are shown.",
        ) !== null,
      ).toBe(agentFailed);
      expect(
        screen.queryByText(
          "Loading this session’s agent; only managed MCP servers are shown so far.",
        ) !== null,
      ).toBe(!agentLoaded && !agentFailed);
      expect(screen.getByRole("link", { name: "Go to Settings" })).toHaveAttribute(
        "href",
        "/settings/harnesses/claude-native?host=host_sdk",
      );
      // A hidden row awaiting sign-in does not keep the panel polling.
      expect(hostPollInterval(hostRows)).toBe(userRowShown ? 5000 : false);
      // A managed row awaiting sign-in polls whether or not user rows show.
      const managedSignIn = { ...hostRows[0], auth_status: "sign_in_required" as const };
      expect(hostPollInterval([managedSignIn])).toBe(5000);
      expect(sessionAgentQueryMock).toHaveBeenCalledWith("conv_mcp");
    },
  );

  it("shows the claude-sdk harness's live connections and reconnects by its name", () => {
    composerSessionSnapshot.hostId = "host_sdk";
    setComposerState({ boundAgentId: "agent_sdk", sessionHarness: "claude-sdk" });
    const agent = {
      id: "agent_sdk",
      name: "SDK agent",
      mcp_servers: [{ name: "glean", transport: "http" as const, description: "Agent glean" }],
    };
    sessionAgentQueryMock.mockReturnValue({ data: agent, isError: false });
    hostMcpQueryMock.mockReturnValue({
      data: [
        { name: "search", harness: "claude", plugin: "tools", transport: "http", scope: "user" },
        { name: "search", harness: "claude", plugin: "crm", transport: "http", scope: "user" },
        {
          name: "wiki",
          harness: "claude",
          transport: "http",
          scope: "user",
          auth_status: "connected",
        },
        { name: "glean", harness: "claude", transport: "http", scope: "user" },
        {
          name: "mail",
          harness: "claude",
          transport: "http",
          scope: "user",
          auth_status: "connected",
        },
      ],
      isLoading: false,
      isError: false,
    });
    liveMcpQueryMock.mockReturnValue({
      data: {
        live: true,
        servers: [
          { name: "plugin:tools:search", status: "failed", error: "token expired" },
          { name: "plugin:crm:search", status: "connected" },
          { name: "search", status: "pending", scope: "user" },
          { name: "wiki", status: "needs-auth" },
          { name: "glean", status: "connected" },
          { name: "project-db", status: "connected", scope: "project" },
        ],
      },
      isError: false,
    });
    const reconnect = vi.fn();
    liveMcpReconnectMock.mockReturnValue({
      reconnect,
      reconnectingName: null,
      error: null,
      clearError: vi.fn(),
    });
    const { rerender } = render(
      <MemoryRouter>
        <Composer {...composerProps({ agents: [agent] })} />
      </MemoryRouter>,
    );
    fireEvent.change(textarea(), { target: { value: "/mcp" } });

    expect(liveMcpQueryMock).toHaveBeenLastCalledWith("conv_mcp", true);
    // Each plugin's host row matches the CLI's prefixed name, and the CLI's own
    // unprefixed "search" keeps a row of its own.
    expect(
      screen.getAllByTestId("mcp-live-status-search").map((status) => status.textContent),
    ).toEqual([
      "In this session: Failed: token expired",
      "In this session: Connected",
      "In this session: Connecting…",
    ]);
    expect(screen.getByTestId("mcp-server-row-wiki")).toHaveTextContent("Account: Connected");
    expect(screen.getByTestId("mcp-live-status-wiki")).toHaveTextContent("Needs sign-in");
    // Servers only the CLI loaded still show.
    expect(screen.getByTestId("mcp-live-status-project-db")).toHaveTextContent("Connected");
    // An agent server sharing a host name is a different endpoint and gets no live state.
    expect(screen.getByTestId("mcp-server-row-glean")).toHaveTextContent("Agent glean");
    expect(screen.queryByTestId("mcp-live-status-glean")).toBeNull();
    // A signed-in host server the CLI did not load is not shown as simply connected.
    expect(screen.getByTestId("mcp-server-row-mail")).toHaveTextContent("Account: Connected");
    expect(screen.getByTestId("mcp-live-status-mail")).toHaveTextContent("Not loaded");
    expect(screen.queryByTestId("mcp-reconnect-mail")).toBeNull();

    fireEvent.click(screen.getByTestId("mcp-reconnect-search"));
    expect(reconnect).toHaveBeenCalledWith("plugin:tools:search");

    // A failed re-read keeps its last data, which no longer counts as live.
    liveMcpQueryMock.mockReturnValue({ ...liveMcpQueryMock(), isError: true });
    rerender(
      <MemoryRouter>
        <Composer {...composerProps({ agents: [agent] })} />
      </MemoryRouter>,
    );
    expect(screen.queryByTestId("mcp-live-status-wiki")).toBeNull();
    expect(screen.queryByTestId("mcp-reconnect-search")).toBeNull();

    // A refused reconnect whose follow-up status read failed still shows the refusal.
    liveMcpQueryMock.mockReturnValue({
      data: { live: false, reason: "unavailable", servers: [] },
      isError: false,
    });
    liveMcpReconnectMock.mockReturnValue({
      reconnect,
      reconnectingName: null,
      error: { name: "plugin:tools:search", message: "token expired" },
      clearError: vi.fn(),
    });
    rerender(
      <MemoryRouter>
        <Composer {...composerProps({ agents: [agent] })} />
      </MemoryRouter>,
    );
    expect(screen.queryByTestId("mcp-live-status-search")).toBeNull();
    expect(screen.getByTestId("mcp-reconnect-error")).toHaveTextContent(
      "Reconnecting plugin:tools:search failed: token expired",
    );
  });

  it("notes why a claude-sdk session shows no live state", () => {
    const data = { live: false, reason: "not_running" as const, servers: [] };
    composerSessionSnapshot.hostId = "host_sdk";
    setComposerState({ boundAgentId: "agent_sdk", sessionHarness: "claude-sdk" });
    const agent = { id: "agent_sdk", name: "SDK agent", mcp_servers: [] };
    sessionAgentQueryMock.mockReturnValue({ data: agent, isError: false });
    liveMcpQueryMock.mockReturnValue({ data, isError: false });
    render(
      <MemoryRouter>
        <Composer {...composerProps({ agents: [agent] })} />
      </MemoryRouter>,
    );
    fireEvent.change(textarea(), { target: { value: "/mcp" } });
    expect(screen.getByRole("status")).toHaveTextContent(
      "Live connection status appears once this session’s agent is running; send a message to start it.",
    );
  });

  it("does not ask a harness that can't report live MCP connections", () => {
    composerSessionSnapshot.hostId = "host_native";
    setComposerState({ boundAgentId: "agent_native", sessionHarness: "codex-native" });
    render(
      <MemoryRouter>
        <Composer {...composerProps({ agents: [] })} />
      </MemoryRouter>,
    );
    fireEvent.change(textarea(), { target: { value: "/mcp" } });
    expect(liveMcpQueryMock).toHaveBeenLastCalledWith("conv_mcp", false);
  });

  it("lets a claude-native session enable, disable, and reconnect its servers", () => {
    composerSessionSnapshot.hostId = "host_native";
    setComposerState({ boundAgentId: "agent_native", sessionHarness: "claude-native" });
    hostMcpQueryMock.mockReturnValue({
      data: [
        { name: "docs", harness: "claude", transport: "stdio", scope: "user" },
        { name: "search", harness: "claude", plugin: "tools", transport: "http", scope: "user" },
        // Turned off in Omnigent's Settings, so Claude Code never loaded it.
        { name: "mail", harness: "claude", transport: "http", scope: "user", enabled: false },
      ] satisfies UseHarnessInventoryModule.HostMcpServer[],
      isLoading: false,
      isError: false,
    });
    // claude-native reports only the servers Claude Code has disabled.
    liveMcpQueryMock.mockReturnValue({
      data: {
        live: true,
        partial: true,
        can_toggle: true,
        servers: [
          { name: "plugin:tools:search", status: "disabled" },
          { name: "project-db", status: "disabled" },
        ],
      },
      isError: false,
    });
    const setEnabled = vi.fn();
    const reconnect = vi.fn();
    liveMcpToggleMock.mockReturnValue({
      setEnabled,
      pending: null,
      error: null,
      clearError: vi.fn(),
    });
    liveMcpReconnectMock.mockReturnValue({
      reconnect,
      reconnectingName: null,
      error: null,
      clearError: vi.fn(),
    });
    const { rerender } = render(
      <MemoryRouter>
        <Composer {...composerProps({ agents: [] })} />
      </MemoryRouter>,
    );
    fireEvent.change(textarea(), { target: { value: "/mcp" } });

    expect(liveMcpQueryMock).toHaveBeenLastCalledWith("conv_mcp", true);
    expect(screen.getByTestId("mcp-live-status-docs")).toHaveTextContent(
      "In this session: Enabled",
    );
    expect(screen.getByTestId("mcp-live-status-search")).toHaveTextContent("Disabled");
    expect(screen.getByTestId("mcp-live-status-project-db")).toHaveTextContent("Disabled");
    expect(screen.getByTestId("mcp-live-status-mail")).toHaveTextContent("Not loaded");
    expect(screen.queryByTestId("mcp-toggle-mail")).toBeNull();
    expect(screen.getByRole("status")).toHaveTextContent(
      "Enable and Disable run Claude Code’s /mcp in this session and are saved for this project folder.",
    );

    fireEvent.click(screen.getByTestId("mcp-toggle-docs"));
    expect(setEnabled).toHaveBeenCalledWith("docs", false);
    fireEvent.click(screen.getByTestId("mcp-toggle-search"));
    expect(setEnabled).toHaveBeenCalledWith("plugin:tools:search", true);
    fireEvent.click(screen.getByTestId("mcp-reconnect-docs"));
    expect(reconnect).toHaveBeenCalledWith("docs");

    // The host inventory omits project servers, so the enabled answer keeps project-db's row.
    fireEvent.click(screen.getByTestId("mcp-toggle-project-db"));
    expect(setEnabled).toHaveBeenCalledWith("project-db", true);
    liveMcpQueryMock.mockReturnValue({
      data: {
        live: true,
        partial: true,
        can_toggle: true,
        servers: [
          { name: "plugin:tools:search", status: "disabled" },
          { name: "project-db", status: "enabled" },
        ],
      },
      isError: false,
    });
    rerender(
      <MemoryRouter>
        <Composer {...composerProps({ agents: [] })} />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("mcp-live-status-project-db")).toHaveTextContent("Enabled");
    expect(screen.getByTestId("mcp-toggle-project-db")).toHaveTextContent("Disable");
    expect(screen.getByTestId("mcp-reconnect-project-db")).toBeInTheDocument();

    // Without the harness's toggle support the rows show state but offer no switch.
    liveMcpQueryMock.mockReturnValue({
      data: { ...liveMcpQueryMock().data!, can_toggle: false },
      isError: false,
    });
    rerender(
      <MemoryRouter>
        <Composer {...composerProps({ agents: [] })} />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("mcp-live-status-docs")).toHaveTextContent("Enabled");
    expect(screen.queryByTestId("mcp-toggle-docs")).toBeNull();
  });

  it("shows only the agent's servers in a claude-sdk session with no host", () => {
    setComposerState({ boundAgentId: "agent_sdk", sessionHarness: "claude-sdk" });
    render(
      <MemoryRouter>
        <Composer
          {...composerProps({
            agents: [
              {
                id: "agent_sdk",
                name: "SDK agent",
                mcp_servers: [{ name: "github", transport: "http", description: "GitHub tools" }],
              },
            ],
          })}
        />
      </MemoryRouter>,
    );
    fireEvent.change(textarea(), { target: { value: "/mcp" } });

    expect(screen.getByTestId("mcp-server-row-github")).toHaveTextContent("GitHub tools");
    expect(screen.queryByText(/Host MCP servers unavailable/)).toBeNull();
    expect(hostMcpQueryMock).toHaveBeenLastCalledWith(null, false, expect.any(Function));
  });

  it("does not lend a host server's account state to an agent server of the same name", () => {
    composerSessionSnapshot.hostId = "host_native";
    setComposerState({ boundAgentId: "agent_native", sessionHarness: "claude-native" });
    hostMcpQueryMock.mockReturnValue({
      data: [
        {
          name: "linear",
          harness: "claude",
          transport: "http",
          scope: "user",
          auth_status: "sign_in_required",
          sign_in_url: "https://auth.example.com/start",
        },
      ] satisfies UseHarnessInventoryModule.HostMcpServer[],
      isLoading: false,
      isError: false,
    });
    render(
      <MemoryRouter>
        <Composer
          {...composerProps({
            agents: [
              {
                id: "agent_native",
                name: "Native agent",
                mcp_servers: [{ name: "linear", transport: "http", description: "Agent linear" }],
              },
            ],
          })}
        />
      </MemoryRouter>,
    );
    fireEvent.change(textarea(), { target: { value: "/mcp" } });

    const row = screen.getByTestId("mcp-server-row-linear");
    expect(row).toHaveTextContent("Agent linear");
    // Same name, possibly a different endpoint: a Sign in here could send the user
    // to the wrong service, so the row reports nothing.
    expect(row).not.toHaveTextContent("Sign-in required");
    expect(within(row).queryByRole("link", { name: "Sign in" })).toBeNull();
  });

  it("ignores a host sign-in page that is not an http(s) URL", () => {
    composerSessionSnapshot.hostId = "host_native";
    setComposerState({ boundAgentId: "agent_native", sessionHarness: "claude-native" });
    hostMcpQueryMock.mockReturnValue({
      data: [
        {
          name: "linear",
          harness: "claude",
          transport: "http",
          scope: "user",
          auth_status: "sign_in_required",
          // Rejected host-side and at the decoder; this is the last gate before href.
          sign_in_url: "javascript:alert(1)",
        },
      ] as unknown as UseHarnessInventoryModule.HostMcpServer[],
      isLoading: false,
      isError: false,
    });
    render(
      <MemoryRouter>
        <Composer
          {...composerProps({
            agents: [{ id: "agent_native", name: "Native agent", mcp_servers: [] }],
          })}
        />
      </MemoryRouter>,
    );
    fireEvent.change(textarea(), { target: { value: "/mcp" } });

    const row = screen.getByTestId("mcp-server-row-linear");
    expect(row).toHaveTextContent("Sign-in required");
    expect(within(row).queryByRole("link", { name: "Sign in" })).toBeNull();
  });

  it.each(["claude-native", "codex-native", "cursor-native"] as const)(
    "keeps host status unknown until a routing host is available for %s",
    (harness) => {
      setComposerState({ boundAgentId: "agent_native", sessionHarness: harness });
      hostMcpQueryMock.mockReturnValue({ data: undefined, isLoading: false, isError: false });
      const { rerender } = render(
        <MemoryRouter>
          <Composer
            {...composerProps({
              agents: [
                {
                  id: "agent_native",
                  name: "Native agent",
                  mcp_servers: [{ name: "known-agent-server", transport: "stdio" }],
                },
              ],
            })}
          />
        </MemoryRouter>,
      );
      fireEvent.change(textarea(), { target: { value: "/mcp" } });
      const panel = screen.getByTestId("mcp-server-menu");
      expect(panel).toHaveTextContent("known-agent-server");
      expect(panel).toHaveTextContent("Host MCP servers unavailable");
      expect(panel).not.toHaveTextContent("No MCP servers enabled");
      expect(hostMcpQueryMock).toHaveBeenLastCalledWith(null, true, expect.any(Function));
      rerender(
        <MemoryRouter>
          <Composer {...composerProps({ agents: [] })} />
        </MemoryRouter>,
      );
      expect(panel).not.toHaveTextContent("known-agent-server");
      expect(panel).toHaveTextContent("Host MCP servers unavailable");
      expect(panel).not.toHaveTextContent("No MCP servers enabled");

      hostMcpQueryMock.mockReturnValue({ data: undefined, isLoading: true, isError: false });
      act(() => setSessionHost("conv_mcp", "late-host"));
      expect(hostMcpQueryMock).toHaveBeenLastCalledWith("late-host", true, expect.any(Function));
      expect(panel).toHaveTextContent("Loading MCP servers…");
      expect(panel).not.toHaveTextContent("Host MCP servers unavailable");
      act(() => setSessionHost("conv_mcp", null));
    },
  );

  it("shows usage feedback for unsupported arguments", () => {
    render(
      <MemoryRouter>
        <Composer {...composerProps()} />
      </MemoryRouter>,
    );
    fireEvent.change(textarea(), { target: { value: "/mcp list" } });
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(screen.getByText("Usage: /mcp")).toBeInTheDocument();
  });
});

describe("Composer Codex Plan-mode control", () => {
  const realSetCodexPlanMode = useChatStore.getState().setCodexPlanMode;

  beforeEach(() => {
    setComposerState({
      conversationId: "conv_test",
      codexPlanMode: false,
      skills: [],
    });
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    useChatStore.setState({ setCodexPlanMode: realSetCodexPlanMode, codexPlanMode: false });
  });

  it("toggles Codex Plan mode through the store action", async () => {
    const setCodexPlanMode = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ setCodexPlanMode });

    renderWithTooltips(<Composer {...composerProps({ showCodexPlanMode: true })} />);
    fireEvent.keyDown(screen.getByRole("button", { name: "Add" }), { key: "ArrowDown" });
    fireEvent.click(screen.getByTestId("composer-plan-action"));

    await waitFor(() => expect(setCodexPlanMode).toHaveBeenCalledWith(true));
  });

  it("shows active Plan mode in the shared action menu", () => {
    useChatStore.setState({ codexPlanMode: true });

    renderWithTooltips(<Composer {...composerProps({ showCodexPlanMode: true })} />);

    fireEvent.keyDown(screen.getByRole("button", { name: "Add" }), { key: "ArrowDown" });
    const button = screen.getByTestId("composer-plan-action");
    expect(button).toHaveAttribute("data-active", "true");
    expect(button).toHaveAccessibleName("Exit Plan mode");
  });

  it("keeps Plan in the shared menu instead of a separate toolbar button", () => {
    renderWithTooltips(<Composer {...composerProps({ showCodexPlanMode: true })} />);

    expect(screen.queryByRole("button", { name: "Enter Plan mode" })).toBeNull();
    fireEvent.keyDown(screen.getByRole("button", { name: "Add" }), { key: "ArrowDown" });
    expect(screen.getByRole("menuitem", { name: "Enter Plan mode" })).toBeInTheDocument();
  });

  it("hides the control when the session is not Codex-native", () => {
    render(<Composer {...composerProps({ showCodexPlanMode: false })} />);
    fireEvent.keyDown(screen.getByRole("button", { name: "Add" }), { key: "ArrowDown" });
    expect(screen.queryByTestId("composer-plan-action")).toBeNull();
  });
});

describe("slashCommandMatches", () => {
  it("matches the leaf segment after a namespace prefix", () => {
    expect(slashCommandMatches("/superpowers:using-superpowers", "using-superpowers")).toBe(true);
  });

  it("matches a substring in the middle of the name", () => {
    expect(slashCommandMatches("/cross-review", "rev")).toBe(true);
  });

  it("does not match a word that only appears in the description", () => {
    // Matching is name-only — the web menu never shows descriptions inline,
    // so a description-driven hit would look unexplained. "window" is in this
    // command's blurb but not its name, so it must NOT match.
    expect(slashCommandMatches("/context", "window")).toBe(false);
  });

  it("is case-insensitive on both name and query", () => {
    expect(slashCommandMatches("/Superpowers:Using", "USING")).toBe(true);
  });

  it("returns false when the query is nowhere in the name", () => {
    expect(slashCommandMatches("/context", "zzz")).toBe(false);
  });
});

describe("rankedSlashCommandNames", () => {
  it("ranks a prefix match ahead of commands that merely contain the query", () => {
    // "/e": /effort is a prefix; /context, /model, /help only contain "e".
    // Prefix-priority keeps /effort first so its auto-highlight + Enter can't
    // execute an unrelated no-arg builtin (/context) as a side effect.
    expect(rankedSlashCommandNames(BUILTIN_SLASH_COMMANDS, "e")[0]).toBe("/effort");
  });

  it("ranks /model ahead of commands that merely contain 'm'", () => {
    // "/m": /model is a prefix; /compact contains "m". Was /compact first.
    expect(rankedSlashCommandNames(BUILTIN_SLASH_COMMANDS, "m")[0]).toBe("/model");
  });

  it("keeps built-ins ahead of skills so the Commands section stays on top", () => {
    const commands = { ...BUILTIN_SLASH_COMMANDS, "/superpowers:effort-helper": "x" };
    const ranked = rankedSlashCommandNames(commands, "effort");
    // Both /effort (builtin, prefix) and the skill (mid-string) match; the
    // builtin must rank first so the render partition stays contiguous.
    expect(ranked[0]).toBe("/effort");
    expect(ranked.indexOf("/effort")).toBeLessThan(ranked.indexOf("/superpowers:effort-helper"));
  });

  it("ranks a prefix skill ahead of a mid-string skill, stably", () => {
    // Insertion order is deep-research, research; ranking promotes the prefix
    // match (research) above the mid-string one (deep-research contains "res").
    const commands = { "/deep-research": "a", "/research": "b" };
    expect(rankedSlashCommandNames(commands, "res")).toEqual(["/research", "/deep-research"]);
  });

  it("returns everything in insertion order for an empty query (lone '/')", () => {
    expect(rankedSlashCommandNames(BUILTIN_SLASH_COMMANDS, "")).toEqual(
      Object.keys(BUILTIN_SLASH_COMMANDS),
    );
  });
});

describe("Composer native skill menu", () => {
  beforeEach(() => {
    clearSessionDrafts();
    setComposerState({
      conversationId: "conv_skill_menu",
      sessionHarness: "codex-native",
      skills: [{ name: "review", description: "Review the current change" }],
      skillsStatus: "ready",
    });
  });
  afterEach(() => {
    cleanup();
    clearSessionDrafts();
    setComposerState({ sessionHarness: null, skills: [], skillsStatus: null });
  });

  it.each([
    { trigger: "$", selection: "Tab" },
    { trigger: "/", selection: "click" },
  ])("opens with $trigger and selects a skill with $selection", ({ trigger, selection }) => {
    const props = composerProps({ isNativeWrapper: true });
    render(<Composer {...props} />);
    fireEvent.change(textarea(), { target: { value: trigger } });
    expect(screen.getByTestId("slash-menu-item-help")).toHaveTextContent("/help");
    expect(screen.getByTestId("slash-menu-item-review")).toHaveTextContent("$review");

    fireEvent.change(textarea(), { target: { value: `${trigger}rev` } });
    if (selection === "click") {
      fireEvent.click(screen.getByTestId("slash-menu-item-review"));
    } else {
      fireEvent.keyDown(textarea(), { key: "Tab" });
    }
    expect(textarea()).toHaveValue("$review ");
    expect(props.onSend).not.toHaveBeenCalled();
    expect(screen.queryByTestId("slash-menu-item-review")).toBeNull();

    fireEvent.change(textarea(), { target: { value: "$review focus on tests" } });
    const overlay = screen.getByTestId("composer-highlight-overlay");
    expect(overlay).toHaveTextContent("$review focus on tests");
    expect(overlay.querySelector(".text-brand-accent")?.textContent).toBe("$review");
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(props.onSend).toHaveBeenCalledExactlyOnceWith("$review focus on tests", undefined);
  });

  it.each(["click", "Tab", "Enter"])(
    "inserts an inline skill using %s without sending",
    (method) => {
      const props = composerProps({ isNativeWrapper: true });
      render(<Composer {...props} />);
      fireEvent.change(textarea(), { target: { value: "please /" } });
      expect(screen.queryByTestId("slash-menu-item-help")).toBeNull();
      expect(screen.getByTestId("slash-menu-item-review")).toHaveTextContent("$review");
      if (method === "click") fireEvent.click(screen.getByTestId("slash-menu-item-review"));
      else fireEvent.keyDown(textarea(), { key: method });
      expect(textarea()).toHaveValue("please $review ");
      expect(props.onSend).not.toHaveBeenCalled();
      fireEvent.keyDown(textarea(), { key: "Enter" });
      expect(props.onSend).toHaveBeenCalledExactlyOnceWith("please $review", undefined);
    },
  );

  it("completes at the caret and preserves the suffix", async () => {
    render(<Composer {...composerProps({ isNativeWrapper: true })} />);
    fireEvent.change(textarea(), { target: { value: "please /rev this change" } });
    fireEvent.select(textarea(), { target: { selectionStart: 11, selectionEnd: 11 } });
    fireEvent.keyDown(textarea(), { key: "Tab" });
    expect(textarea()).toHaveValue("please $review this change");
    await waitFor(() => expect(textarea().selectionStart).toBe(15));
  });

  it("preserves adjacent prose after a partial inline skill", async () => {
    render(<Composer {...composerProps({ isNativeWrapper: true })} />);
    fireEvent.change(textarea(), { target: { value: "please /revthis change" } });
    fireEvent.select(textarea(), { target: { selectionStart: 11, selectionEnd: 11 } });
    fireEvent.keyDown(textarea(), { key: "Tab" });
    expect(textarea()).toHaveValue("please $review this change");
    await waitFor(() => expect(textarea().selectionStart).toBe(15));
  });

  it.each([" then /rev", "\nkeep this", "\tkeep this"])(
    "keeps completion at the caret before %j",
    async (suffix) => {
      render(<Composer {...composerProps({ isNativeWrapper: true })} />);
      fireEvent.change(textarea(), { target: { value: `please /rev${suffix}` } });
      fireEvent.select(textarea(), { target: { selectionStart: 11, selectionEnd: 11 } });
      fireEvent.keyDown(textarea(), { key: "Tab" });
      expect(textarea()).toHaveValue(`please $review${suffix}`);
      expect(screen.queryByTestId("slash-menu-item-review")).toBeNull();
      await waitFor(() => expect(textarea().selectionStart).toBe(suffix.startsWith(" ") ? 15 : 14));
    },
  );

  it("dismisses the inline menu without deleting the prompt", () => {
    render(<Composer {...composerProps({ isNativeWrapper: true })} />);
    fireEvent.change(textarea(), { target: { value: "please /rev" } });
    fireEvent.keyDown(textarea(), { key: "Escape" });
    expect(textarea()).toHaveValue("please /rev");
    expect(screen.queryByTestId("slash-menu-item-review")).toBeNull();
  });

  it.each(["context", "help", "compact"])(
    "offers the inline %s skill despite its built-in name",
    (name) => {
      setComposerState({
        sessionHarness: "claude-sdk",
        skills: [{ name, description: "Custom skill" }],
      });
      const props = composerProps();
      render(<Composer {...props} />);
      fireEvent.change(textarea(), { target: { value: "please /" } });
      expect(screen.getByText("Skills")).toBeVisible();
      expect(screen.queryByText("Commands")).toBeNull();
      fireEvent.keyDown(textarea(), { key: "Tab" });
      expect(textarea()).toHaveValue(`please /${name} `);
      expect(props.onSend).not.toHaveBeenCalled();
    },
  );

  it("keeps quote and tail selection separate when their text matches", async () => {
    const ref = createRef<ComponentRef<typeof Composer>>();
    render(<Composer {...composerProps()} ref={ref} />);
    fireEvent.change(textarea(), { target: { value: "please /rev" } });
    act(() => ref.current?.appendReplyQuote("Quoted text"));
    fireEvent.change(textarea(), { target: { value: "please /rev" } });
    const before = screen.getByLabelText("Reply text before quote 1");
    await userEvent.click(before);
    fireEvent.select(before, { target: { selectionStart: 9, selectionEnd: 9 } });
    fireEvent.keyDown(before, { key: "Tab" });
    expect(screen.queryByTestId("slash-menu-item-review")).toBeNull();
    expect(textarea()).toHaveValue("please /rev");
    expect(before).toHaveValue("please /rev");
    fireEvent.change(before, { target: { value: "please /review" } });
    fireEvent.select(before, { target: { selectionStart: 9, selectionEnd: 9 } });
    expect(screen.queryByTestId("slash-menu-item-review")).toBeNull();
    expect(textarea()).toHaveValue("please /rev");
    expect(before).toHaveValue("please /review");
  });

  it("keeps built-in commands slash-prefixed when opened with a dollar sign", () => {
    const props = composerProps({ isNativeWrapper: true });
    render(<Composer {...props} />);
    fireEvent.change(textarea(), { target: { value: "$eff" } });
    expect(screen.getByTestId("slash-menu-item-effort")).toHaveTextContent("/effort");
    fireEvent.keyDown(textarea(), { key: "Tab" });
    expect(textarea()).toHaveValue("/effort ");
    expect(props.onSend).not.toHaveBeenCalled();
  });

  it.each(["claude-native", "claude-sdk"])(
    "keeps slash-only skill completion for %s",
    (harness) => {
      useChatStore.setState({ sessionHarness: harness });
      render(<Composer {...composerProps({ isNativeWrapper: harness === "claude-native" })} />);
      fireEvent.change(textarea(), { target: { value: "$rev" } });
      expect(screen.queryByTestId("slash-menu-item-review")).toBeNull();
      expect(screen.queryByTestId("composer-highlight-overlay")).toBeNull();

      fireEvent.change(textarea(), { target: { value: "/rev" } });
      fireEvent.keyDown(textarea(), { key: "Tab" });
      expect(textarea()).toHaveValue("/review ");
    },
  );
});

describe("Composer asynchronous skills", () => {
  beforeEach(() => {
    clearSessionDrafts();
    setComposerState({
      conversationId: "conv_loading_skills",
      skills: [],
      skillsStatus: "loading",
      terminalPending: false,
    });
  });
  afterEach(() => {
    cleanup();
    clearSessionDrafts();
    setComposerState({ skills: [], skillsStatus: null, terminalPending: false });
    vi.useRealTimers();
  });

  it.each([
    { runnerStarting: true, terminalPending: false },
    { runnerStarting: false, terminalPending: true },
  ])("waits for skills while the session starts: %j", ({ runnerStarting, terminalPending }) => {
    setComposerState({ skillsStatus: "unavailable", terminalPending });
    const props = composerProps({ runnerStarting });
    render(<Composer {...props} />);
    fireEvent.change(textarea(), { target: { value: "/review" } });
    expect(screen.getByText("Loading skills…")).toBeVisible();
    expect(screen.queryByText("Skills unavailable while disconnected.")).toBeNull();
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(props.onSend).not.toHaveBeenCalled();
    act(() =>
      setComposerState({
        skills: [{ name: "code-review", description: "Review code" }],
        skillsStatus: "ready",
      }),
    );
    expect(screen.queryByText("Loading skills…")).toBeNull();
    fireEvent.keyDown(textarea(), { key: "Tab" });
    expect(textarea()).toHaveValue("/code-review ");
  });

  it("stops showing startup loading when the runner stays disconnected", () => {
    setComposerState({ skillsStatus: "unavailable" });
    const props = composerProps({ runnerStarting: true });
    const { rerender } = render(<Composer {...props} />);
    fireEvent.change(textarea(), { target: { value: "/" } });
    expect(screen.getByText("Loading skills…")).toBeVisible();
    rerender(<Composer {...props} runnerStarting={false} />);
    expect(screen.queryByText("Loading skills…")).toBeNull();
    expect(screen.getByText("Skills unavailable while disconnected.")).toBeVisible();
  });

  it("shows discovery errors even when the session is still starting", () => {
    setComposerState({ skillsStatus: "error" });
    render(<Composer {...composerProps({ runnerStarting: true })} />);
    fireEvent.change(textarea(), { target: { value: "/review" } });
    expect(screen.queryByText("Loading skills…")).toBeNull();
    expect(screen.getByText("Couldn’t load skills.")).toBeVisible();
  });

  it("dismisses a loading-only menu before interrupting a running session", () => {
    const props = composerProps({ isWorking: true });
    render(<Composer {...props} />);
    fireEvent.change(textarea(), { target: { value: "/review" } });
    fireEvent.keyDown(textarea(), { key: "Escape" });
    expect(props.onStop).not.toHaveBeenCalled();
    expect(textarea()).toHaveValue("");
    expect(screen.queryByText("Loading skills…")).toBeNull();
  });

  it("retries the host catalog directly", () => {
    setComposerState({ skillsStatus: "error" });
    render(<Composer {...composerProps()} />);
    fireEvent.change(textarea(), { target: { value: "/review" } });
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(skillsFixture.getState().refetch).toHaveBeenCalledOnce();
  });

  it("preserves the highlighted command when skills arrive", () => {
    render(<Composer {...composerProps()} />);
    fireEvent.change(textarea(), { target: { value: "/" } });
    fireEvent.keyDown(textarea(), { key: "ArrowDown" });
    const selected = activeRow()?.textContent;
    act(() =>
      setComposerState({
        skills: [{ name: "review", description: "Review code" }],
        skillsStatus: "ready",
      }),
    );
    expect(screen.getByTestId("slash-menu-item-review")).toBeVisible();
    expect(activeRow()?.textContent).toBe(selected);
    expect(screen.queryByText("Loading skills…")).toBeNull();
  });

  it("waits for completion instead of sending a partial skill name", () => {
    const props = composerProps();
    render(<Composer {...props} />);
    fireEvent.change(textarea(), { target: { value: "/review" } });
    expect(screen.getByText("Loading skills…")).toBeVisible();
    fireEvent.keyDown(textarea(), { key: "Enter" });
    fireEvent.keyDown(textarea(), { key: "Tab" });
    expect(props.onSend).not.toHaveBeenCalled();
    expect(textarea()).toHaveValue("/review");
    act(() =>
      setComposerState({
        skills: [{ name: "code-review", description: "Review code" }],
        skillsStatus: "ready",
      }),
    );
    fireEvent.keyDown(textarea(), { key: "Tab" });
    expect(textarea()).toHaveValue("/code-review ");
    expect(props.onSend).not.toHaveBeenCalled();
  });
});

describe("SlashCommandMenu", () => {
  const COMMANDS = {
    "/alpha": "First",
    "/beta": "Second",
    "/gamma": "Third",
  };

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("marks the row at activeIndex as active", () => {
    render(<SlashCommandMenu query="" activeIndex={1} onSelect={vi.fn()} commands={COMMANDS} />);
    expect(activeRow()?.textContent).toContain("/beta");
  });

  it("scrolls the highlighted row into view when activeIndex changes", () => {
    const scrollSpy = vi.spyOn(Element.prototype, "scrollIntoView");
    const { rerender } = render(
      <SlashCommandMenu query="" activeIndex={0} onSelect={vi.fn()} commands={COMMANDS} />,
    );
    scrollSpy.mockClear();

    rerender(<SlashCommandMenu query="" activeIndex={2} onSelect={vi.fn()} commands={COMMANDS} />);
    // The effect keeps the keyboard selection visible as it scrolls past the
    // capped-height list; "nearest" avoids yanking the whole page.
    expect(scrollSpy).toHaveBeenCalledWith({ block: "nearest" });

    // The effect is keyed on activeIndex — a re-render that doesn't move the
    // selection must not re-scroll (otherwise unrelated re-renders would yank
    // the list around). Proves the [activeIndex] dependency, not "fires every
    // render".
    scrollSpy.mockClear();
    rerender(<SlashCommandMenu query="" activeIndex={2} onSelect={vi.fn()} commands={COMMANDS} />);
    expect(scrollSpy).not.toHaveBeenCalled();
  });

  it("filters rows by the typed query", () => {
    render(<SlashCommandMenu query="be" activeIndex={0} onSelect={vi.fn()} commands={COMMANDS} />);
    // Row testids (not text): each row renders its description inline too, so a
    // text query could match a description as well as a name.
    expect(screen.getByTestId("slash-menu-item-beta")).toBeDefined();
    expect(screen.queryByTestId("slash-menu-item-alpha")).toBeNull();
    expect(screen.queryByTestId("slash-menu-item-gamma")).toBeNull();
  });

  it("invokes onSelect with the command name when a row is clicked", () => {
    const onSelect = vi.fn();
    render(<SlashCommandMenu query="" activeIndex={0} onSelect={onSelect} commands={COMMANDS} />);
    fireEvent.click(screen.getByTestId("slash-menu-item-gamma"));
    expect(onSelect).toHaveBeenCalledWith("/gamma");
  });

  it("shows each entry's description inline on its row", () => {
    render(<SlashCommandMenu query="" activeIndex={1} onSelect={vi.fn()} commands={COMMANDS} />);
    // Descriptions render inline on each row (grouped "+"-tray style), so a
    // skill's blurb is always visible — not hidden behind a highlight in a
    // separate detail card.
    const beta = screen.getByTestId("slash-menu-item-beta");
    expect(beta.textContent).toContain("/beta");
    expect(beta.textContent).toContain("Second");
  });

  it("surfaces a namespaced skill by its leaf name", () => {
    render(
      <SlashCommandMenu
        query="using-superpowers"
        activeIndex={0}
        onSelect={vi.fn()}
        commands={{ "/superpowers:using-superpowers": "Establishes how to find and use skills" }}
      />,
    );
    expect(screen.getByTestId("slash-menu-item-superpowers:using-superpowers")).toBeDefined();
  });
});

// Renders the real composer and inspects the highlight overlay's DOM, so a
// regression where the WHOLE draft tints (not just the token) is caught.
describe("Composer slash-command highlight overlay", () => {
  beforeEach(() => {
    setComposerState({ conversationId: "conv_test", skills: [] });
  });
  afterEach(() => cleanup());

  /** The only tinted (pink) run in the overlay — should be just the token. */
  function tintedText(): string | null {
    return (
      screen.getByTestId("composer-highlight-overlay").querySelector(".text-brand-accent")
        ?.textContent ?? null
    );
  }

  /** The overlay's full text, tinted + untinted — should mirror the draft. */
  function overlayText(): string {
    return screen.getByTestId("composer-highlight-overlay").textContent ?? "";
  }

  // A slash command followed by args; only the leading token should tint.
  const COMMAND_PROMPT =
    "/cross-review have Claude Code implement GH issue #<number>, then have Codex review";

  it("tints only the token for a command with args (args stay default)", () => {
    setComposerState({
      conversationId: "conv_test",
      skills: [{ name: "cross-review", description: "Cross-review a change." }],
    });
    render(<Composer {...composerProps()} />);
    fireEvent.change(textarea(), { target: { value: COMMAND_PROMPT } });
    expect(textarea().value).toBe(COMMAND_PROMPT);
    expect(tintedText()).toBe("/cross-review");
    expect(overlayText()).toBe(COMMAND_PROMPT);
    expect(textarea()).toHaveClass("text-ui");
    expect(screen.getByTestId("composer-highlight-overlay")).toHaveClass("text-ui");
  });

  it("tints the full name of a skill with spaces, leaving args default", () => {
    const name = "Simplified Technical English (ASD-STE100)";
    setComposerState({
      conversationId: "conv_test",
      skills: [{ name, description: "Rewrite per ASD-STE100." }],
    });
    render(<Composer {...composerProps()} />);
    fireEvent.change(textarea(), { target: { value: `/${name} rewrite this` } });
    expect(tintedText()).toBe(`/${name}`);
    expect(overlayText()).toBe(`/${name} rewrite this`);
  });

  it("tints a known skill whose first word is not command-shaped", () => {
    const name = "Node.js Best Practices";
    setComposerState({
      conversationId: "conv_test",
      skills: [{ name, description: "Idiomatic Node.js." }],
    });
    render(<Composer {...composerProps()} />);
    fireEvent.change(textarea(), { target: { value: `/${name} here` } });
    expect(tintedText()).toBe(`/${name}`);
  });

  it("renders no overlay for plain prose", () => {
    render(<Composer {...composerProps()} />);
    fireEvent.change(textarea(), { target: { value: "just a normal message" } });
    expect(screen.queryByTestId("composer-highlight-overlay")).toBeNull();
  });

  it("leaves an unknown command-shaped token untinted", () => {
    render(<Composer {...composerProps()} />);
    fireEvent.change(textarea(), { target: { value: COMMAND_PROMPT } });
    expect(screen.queryByTestId("composer-highlight-overlay")).toBeNull();
    expect(textarea()).not.toHaveAttribute("data-slash-command");
    expect(textarea()).not.toHaveClass("text-transparent");
  });
});

describe("Composer native shell mode", () => {
  beforeEach(() => {
    clearSessionDrafts();
    const { sessionHarness } = useChatStore.getState();
    onTestFinished(() => useChatStore.setState({ sessionHarness }));
    setComposerState({ conversationId: "conv_shell", skills: [], blocks: [] });
  });
  afterEach(() => cleanup());

  it.each([
    { harness: "claude-native", permissionLevel: 2 },
    { harness: "codex-native", permissionLevel: null },
    { harness: "codex-native", permissionLevel: LEVEL_OWNER },
  ])(
    "marks a `!` draft as a shell command on $harness (level $permissionLevel) and sends it unchanged",
    (row) => {
      useChatStore.setState({ sessionHarness: row.harness });
      const props = composerProps({ isNativeWrapper: true, permissionLevel: row.permissionLevel });
      render(<Composer {...props} />);
      fireEvent.change(textarea(), { target: { value: "!git log -1 --oneline" } });

      const overlay = screen.getByTestId("composer-highlight-overlay");
      expect(overlay).toHaveTextContent("!git log -1 --oneline");
      expect(within(overlay).getByText("!")).toHaveClass("text-brand-accent");
      expect(textarea()).toHaveAttribute("data-shell-command", "true");
      expect(textarea()).toHaveAccessibleDescription("Shell command");
      expect(screen.getByTestId("composer-shell-mode-indicator")).toBeVisible();

      fireEvent.keyDown(textarea(), { key: "Enter" });
      expect(props.onSend).toHaveBeenCalledExactlyOnceWith("!git log -1 --oneline", undefined);
    },
  );

  // The quote would follow the `!` into the shell, where `> quoted line` truncates a file.
  it("refuses a `!` send that a reply quote moved out of the tail, and keeps it", () => {
    useChatStore.setState({ sessionHarness: "codex-native" });
    const ref = createRef<ComponentRef<typeof Composer>>();
    const props = composerProps({ isNativeWrapper: true, permissionLevel: null });
    render(<Composer {...props} ref={ref} />);
    fireEvent.change(textarea(), { target: { value: "!ls" } });
    act(() => ref.current?.appendReplyQuote("quoted line"));

    expect(textarea()).toHaveValue("");
    expect(textarea()).toHaveAttribute("data-shell-command", "true");
    expect(screen.getByTestId("composer-shell-mode-indicator")).toHaveTextContent(
      SHELL_QUOTE_REFUSAL,
    );
    expect(screen.getByTestId("composer-shell-mode-status")).toHaveTextContent(SHELL_QUOTE_REFUSAL);
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(props.onSend).not.toHaveBeenCalled();
    expect(
      screen.getByText(SHELL_QUOTE_REFUSAL, { selector: "[data-escape-owner]" }),
    ).toBeVisible();
    expect(screen.getByLabelText("Reply text before quote 1")).toHaveValue("!ls");
  });

  it("leaves shell mode off when a file rides along, as it goes out as its own block", () => {
    useChatStore.setState({ sessionHarness: "codex-native" });
    const props = composerProps({ isNativeWrapper: true, permissionLevel: null });
    render(<Composer {...props} />);
    fireEvent.change(textarea(), { target: { value: "!ls" } });
    expect(screen.getByTestId("composer-shell-mode-indicator")).toBeVisible();

    fireEvent.change(document.querySelector('input[type="file"]') as HTMLInputElement, {
      target: { files: [new File(["hello"], "notes.txt", { type: "text/plain" })] },
    });
    expect(screen.getByText("notes.txt")).toBeTruthy();
    expect(screen.queryByTestId("composer-shell-mode-indicator")).toBeNull();
    expect(textarea()).not.toHaveAttribute("data-shell-command");
  });

  it("refuses a quoted `!` send the session won't run, and keeps it", () => {
    useChatStore.setState({ sessionHarness: "codex-native" });
    const ref = createRef<ComponentRef<typeof Composer>>();
    const props = composerProps({ isNativeWrapper: true, permissionLevel: 2 });
    render(<Composer {...props} ref={ref} />);
    fireEvent.change(textarea(), { target: { value: "!ls" } });
    act(() => ref.current?.appendReplyQuote("quoted line"));

    expect(screen.getByTestId("composer-shell-mode-indicator")).toHaveTextContent(
      SHELL_OWNER_REFUSAL,
    );
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(props.onSend).not.toHaveBeenCalled();
    expect(screen.getByLabelText("Reply text before quote 1")).toHaveValue("!ls");
  });

  it("offers no shell mode until the permission level has loaded", () => {
    useChatStore.setState({ sessionHarness: "codex-native" });
    const props = composerProps({ isNativeWrapper: true, permissionLevel: null });
    const view = render(<Composer {...props} permissionPending />);
    fireEvent.change(textarea(), { target: { value: "!git status" } });
    expect(screen.queryByTestId("composer-shell-mode-indicator")).toBeNull();

    view.rerender(<Composer {...props} permissionPending={false} />);
    expect(screen.getByTestId("composer-shell-mode-indicator")).toBeVisible();
  });

  // Only codex refuses a non-owner's shell input; the claude-native level-2 row above runs it.
  it.each([
    { label: "an owner on pi", harness: "pi", permissionLevel: null, draft: "!git status" },
    { label: "a non-owner on pi", harness: "pi", permissionLevel: 2, draft: "!git status" },
    {
      label: "a codex non-owner",
      harness: "codex-native",
      permissionLevel: 2,
      draft: "git status",
    },
  ])(
    "sends $draft from $label as typed, with no shell mode",
    ({ harness, permissionLevel, draft }) => {
      useChatStore.setState({ sessionHarness: harness });
      const props = composerProps({ isNativeWrapper: true, permissionLevel });
      render(<Composer {...props} />);
      fireEvent.change(textarea(), { target: { value: draft } });
      expect(screen.queryByTestId("composer-shell-mode-indicator")).toBeNull();
      expect(screen.queryByTestId("composer-highlight-overlay")).toBeNull();

      fireEvent.keyDown(textarea(), { key: "Enter" });
      expect(props.onSend).toHaveBeenCalledExactlyOnceWith(draft, undefined);
    },
  );

  it("tells a codex-native non-owner their `!` send will be refused, and keeps it", () => {
    useChatStore.setState({ sessionHarness: "codex-native" });
    const props = composerProps({ isNativeWrapper: true, permissionLevel: 2 });
    render(<Composer {...props} />);
    fireEvent.change(textarea(), { target: { value: "!git status" } });
    expect(screen.getByTestId("composer-shell-mode-indicator")).toHaveTextContent(
      SHELL_OWNER_REFUSAL,
    );

    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(props.onSend).not.toHaveBeenCalled();
    expect(
      screen.getByText(SHELL_OWNER_REFUSAL, { selector: "[data-escape-owner]" }),
    ).toBeVisible();
    expect(textarea()).toHaveValue("!git status");
  });

  it.each([
    {
      label: "the `!`",
      draft: "!ls",
      token: "!",
      mode: "data-shell-command",
      props: () => {
        useChatStore.setState({ sessionHarness: "codex-native" });
        return composerProps({ isNativeWrapper: true, permissionLevel: null });
      },
    },
    {
      label: "a known command",
      draft: "/team fix",
      token: "/team",
      mode: "data-slash-command",
      props: () => {
        setComposerState({
          conversationId: "conv_shell",
          skills: [{ name: "team", description: "Run a team" }],
          blocks: [],
        });
        return composerProps();
      },
    },
  ])(
    "paints $label and an inline mention pill in the one mirror",
    ({ draft, token, mode, props }) => {
      render(<Composer {...props()} />);
      fireEvent.change(textarea(), { target: { value: draft } });
      expect(textarea()).toHaveAttribute(mode, "true");

      // The attachment lands as an inline token after the text, so the token still leads.
      act(() =>
        useChatStore.setState({
          pendingComposerAttachments: [{ path: "src/example.ts", isDir: false }],
        }),
      );
      expect(textarea()).toHaveAttribute(mode, "true");
      expect(screen.getAllByTestId("composer-highlight-overlay")).toHaveLength(1);
      const overlay = screen.getByTestId("composer-highlight-overlay");
      expect(overlay.textContent).toBe(textarea().value);
      expect(within(overlay).getByText(token)).toHaveClass("text-brand-accent");
      expect(within(overlay).getByTestId("composer-mention-token")).toBeInTheDocument();
      if (mode === "data-shell-command") {
        expect(screen.getByTestId("composer-shell-mode-indicator")).toBeVisible();
      }
    },
  );

  it.each([
    {
      label: "a codex-native draft",
      harness: "codex-native",
      permissionLevel: null,
      draft: "!cat",
      untagged: "!cat src/example.ts",
    },
    {
      // Classified by the text the terminal receives: claude-native drops the \x05.
      label: "a claude-native draft behind a control character",
      harness: "claude-native",
      permissionLevel: 2,
      draft: "\x05!echo ok",
      untagged: "\x05!echo ok",
    },
  ])(
    "refuses a `!` send of $label that carries a tag, keeps the draft, then sends once it is gone",
    ({ harness, permissionLevel, draft, untagged }) => {
      useChatStore.setState({ sessionHarness: harness });
      const props = composerProps({ isNativeWrapper: true, permissionLevel });
      render(<Composer {...props} />);
      fireEvent.change(textarea(), { target: { value: draft } });
      expect(textarea()).toHaveAttribute("data-shell-command", "true");
      expect(screen.getByTestId("composer-shell-mode-indicator")).toBeVisible();

      act(() =>
        useChatStore.setState({
          pendingComposerAttachments: [{ path: "src/example.ts", isDir: false }],
        }),
      );
      const tagged = textarea().value;
      // The hint says why before the send is tried.
      expect(screen.getByTestId("composer-shell-mode-indicator")).toHaveTextContent(
        SHELL_MENTION_REFUSAL,
      );
      fireEvent.keyDown(textarea(), { key: "Enter" });
      expect(props.onSend).not.toHaveBeenCalled();
      // The composer's inline feedback row repeats it after the refused send.
      expect(
        screen.getByText(SHELL_MENTION_REFUSAL, { selector: "[data-escape-owner]" }),
      ).toBeVisible();
      expect(textarea()).toHaveValue(tagged);

      fireEvent.change(textarea(), { target: { value: untagged } });
      expect(screen.getByTestId("composer-shell-mode-indicator")).toHaveTextContent(
        "Shell command",
      );
      fireEvent.keyDown(textarea(), { key: "Enter" });
      expect(props.onSend).toHaveBeenCalledExactlyOnceWith(untagged, undefined);
    },
  );

  it.each([
    // The review context alone would make a bare `!` a command.
    { draft: "!", shellBeforeReview: false },
    { draft: "!git status", shellBeforeReview: true },
  ])(
    "refuses a `!` send of $draft that review context would reach the shell with",
    ({ draft, shellBeforeReview }) => {
      useChatStore.setState({ sessionHarness: "codex-native" });
      const props = composerProps({ isNativeWrapper: true, permissionLevel: null });
      render(
        <QueryClientProvider client={new QueryClient()}>
          <Composer {...props} />
        </QueryClientProvider>,
      );
      fireEvent.change(textarea(), { target: { value: draft } });
      expect(screen.queryByTestId("composer-shell-mode-indicator") !== null).toBe(
        shellBeforeReview,
      );

      const comment = localReviewComment({ id: "shell-review", conversation_id: "conv_shell" });
      // A refused send keeps the context; drop it so later tests don't render its chips.
      onTestFinished(() => clearLocalReviewContexts("conv_shell"));
      act(() => requestLocalReviewContext(comment));
      expect(screen.getByTestId("composer-shell-mode-indicator")).toHaveTextContent(
        SHELL_REVIEW_COMMENT_REFUSAL,
      );
      expect(screen.getByTestId("composer-highlight-overlay").textContent).toBe(draft);

      fireEvent.keyDown(textarea(), { key: "Enter" });
      expect(props.onSend).not.toHaveBeenCalled();
      expect(
        screen.getByText(SHELL_REVIEW_COMMENT_REFUSAL, { selector: "[data-escape-owner]" }),
      ).toBeVisible();
      expect(textarea()).toHaveValue(draft);
    },
  );
});

describe("Composer placeholder", () => {
  afterEach(() => {
    cleanup();
    clearSessionDrafts();
  });

  it("shows the normal placeholder when the runner is live", () => {
    render(<Composer {...composerProps({})} />);
    expect(textarea().placeholder).toMatch(/send a message/i);
  });

  it("keeps drafting enabled while session creation blocks submission", () => {
    const props = composerProps({
      disabled: true,
      unreachable: true,
      permissionLevel: 1,
      sendDisabledReason: "Starting the session…",
    });
    render(<Composer {...props} />);

    const input = textarea();
    expect(input).toBeEnabled();
    expect(input.placeholder).toMatch(/send a message/i);
    fireEvent.change(input, { target: { value: "queue this next" } });
    expect(input).toHaveValue("queue this next");
    expect(screen.getByRole("button", { name: "Send" })).toBeDisabled();

    fireEvent.keyDown(input, { key: "Enter" });
    expect(props.onSend).not.toHaveBeenCalled();
    expect(input).toHaveValue("queue this next");
  });

  it.each([
    [1, "You have read-only access to this session"],
    [5, "You have comment-only access to this session"],
  ])("locks the composer for below-edit level %d", (permissionLevel, placeholder) => {
    // Comment-only collaborators review files but must not message the agent.
    const props = composerProps({ permissionLevel });
    render(<Composer {...props} />);
    expect(textarea().placeholder).toBe(placeholder);
    fireEvent.change(textarea(), { target: { value: "hello agent" } });
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(props.onSend).not.toHaveBeenCalled();
  });

  it("a structural read-only reason wins over the normal placeholder", () => {
    // readOnlyReason captures a session that can't take input at all, so it
    // must not be overridden by the default prompt.
    render(<Composer {...composerProps({ readOnlyReason: "Mirrored transcript" })} />);
    expect(textarea().placeholder).toBe("Mirrored transcript");
  });

  it("streaming shows the queued follow-up placeholder", () => {
    render(<Composer {...composerProps({ status: "streaming" })} />);
    expect(textarea().placeholder).toMatch(/send a follow-up/i);
  });

  it.each([
    {
      viewport: "desktop",
      hostId: "host-a",
      copy: "Session offline — draft now, reconnect below to send",
    },
    {
      viewport: "mobile",
      hostId: "host-a",
      copy: "Session offline — draft now, reconnect from the host menu to send",
    },
    {
      viewport: "mobile",
      hostId: null,
      copy: "Session offline — draft now, reconnect below to send",
    },
  ])(
    "points an offline $viewport session with host $hostId at its reconnect control",
    ({ viewport, hostId, copy }) => {
      // Mobile moves a bound host's button into the header; a session with no
      // host reconnects from the banner below the composer instead.
      if (viewport === "mobile") onTestFinished(forceMobileViewport());
      composerSessionSnapshot.hostId = hostId;
      onTestFinished(() => {
        composerSessionSnapshot.hostId = null;
      });
      render(<Composer {...composerProps({ unreachable: true })} />);
      expect(textarea()).toBeEnabled();
      expect(textarea().placeholder).toBe(copy);
    },
  );

  it("resets the native text input when the Send button moves focus first", () => {
    const props = composerProps({ status: "streaming", isWorking: true });
    render(<Composer {...props} />);
    const ta = textarea();

    ta.focus();
    fireEvent.change(ta, { target: { value: "disabled" } });
    fireEvent.blur(ta);
    const focusSpy = vi.spyOn(ta, "focus");
    const blurSpy = vi.spyOn(ta, "blur");
    fireEvent.submit(ta.closest("form")!);

    expect(props.onSend).toHaveBeenCalledWith("disabled", undefined);
    expect(focusSpy).toHaveBeenCalledOnce();
    expect(blurSpy).toHaveBeenCalledOnce();
    expect(ta).toHaveValue("");
    expect(ta).not.toHaveFocus();
    expect(ta.placeholder).toMatch(/send a follow-up/i);
  });

  it("keeps the native input focused after a keyboard send", () => {
    const props = composerProps({ status: "streaming", isWorking: true });
    render(<Composer {...props} />);
    const ta = textarea();

    ta.focus();
    fireEvent.change(ta, { target: { value: "disabled" } });
    fireEvent.keyDown(ta, { key: "Enter" });

    expect(props.onSend).toHaveBeenCalledWith("disabled", undefined);
    expect(ta).toHaveValue("");
    expect(ta).toHaveFocus();
    expect(ta.placeholder).toMatch(/send a follow-up/i);
  });

  it("unreachable (host offline / local-stranded): drafting stays open, sending is blocked", () => {
    // A message can't wake it, so only Send is disabled; the banner below
    // is the way back online.
    render(<Composer {...composerProps({ unreachable: true })} />);
    expect(textarea().disabled).toBe(false);
    expect(textarea().placeholder).toMatch(/reconnect below to send/i);
    fireEvent.change(textarea(), { target: { value: "draft on the subway" } });
    expect(textarea()).toHaveValue("draft on the subway");
    expect(screen.getByRole("button", { name: "Send" })).toBeDisabled();
  });

  it("asks for a reload, not a moment's wait, when the agent list failed to load", () => {
    const error = vi.spyOn(toast, "error");
    onTestFinished(() => error.mockRestore());
    const onSend = vi.fn();
    render(<Composer {...composerProps({ onSend, disabled: true, agentsFailed: true })} />);
    fireEvent.change(textarea(), { target: { value: "draft" } });
    fireEvent.keyDown(textarea(), { key: "Enter" });

    expect(onSend).not.toHaveBeenCalled();
    expect(textarea()).toHaveValue("draft");
    expect(error).toHaveBeenCalledExactlyOnceWith(
      "Agents failed to load. Reload the page to send.",
    );
  });

  it("keeps an offline draft through every submit path, then sends it once reachable", () => {
    const onSend = vi.fn();
    const onSendSlashCommand = vi.fn();
    const props = composerProps({ onSend, onSendSlashCommand, unreachable: true });
    const view = render(<Composer {...props} />);
    const input = textarea();
    fireEvent.change(input, { target: { value: "draft on the subway" } });

    fireEvent.keyDown(input, { key: "Enter" });
    fireEvent.keyDown(input, { key: "Enter", metaKey: true });
    fireEvent.keyDown(input, { key: "Enter", ctrlKey: true });
    fireEvent.submit(input.closest("form")!);
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    expect(onSend).not.toHaveBeenCalled();
    expect(onSendSlashCommand).not.toHaveBeenCalled();
    expect(input).toHaveValue("draft on the subway");

    view.rerender(<Composer {...props} unreachable={false} />);
    expect(textarea()).toHaveValue("draft on the subway");
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    expect(onSend).toHaveBeenCalledExactlyOnceWith("draft on the subway", undefined);
  });

  it("keeps a slash command in the composer while the session is offline", () => {
    const onSend = vi.fn();
    render(<Composer {...composerProps({ onSend, unreachable: true })} />);
    fireEvent.change(textarea(), { target: { value: "/clear" } });
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(onSend).not.toHaveBeenCalled();
    expect(textarea()).toHaveValue("/clear");
  });

  it.each([
    ["ready", false, "Send a message to reconnect Arca…"],
    ["still loading agents", true, "Waiting for agents…"],
  ])(
    "lets an offline Arca session type and says sending reconnects it: %s",
    (_state, disabled, placeholder) => {
      render(
        <Composer {...composerProps({ unreachable: true, sendReconnectsArca: true, disabled })} />,
      );
      expect(textarea()).toBeEnabled();
      expect(textarea().placeholder).toBe(placeholder);
    },
  );
});

// A pending elicitation parks the agent's turn server-side on the verdict
// Future — a message posted then just sits queued and unread until the card
// is answered. These tests pin the composer lock that surfaces that state.
/**
 * A real ElicitationBlock (no mocks) matching the shape the BlockStream reducer
 * emits for `response.elicitation_request` — the same blocks the composer's
 * pending-elicitation selector scans.
 */
function elicitationBlock(overrides: Partial<ElicitationBlock> = {}): ElicitationBlock {
  return {
    type: "elicitation",
    ctx: { agent: null, depth: 0, turn: 0, timestamp: 0, responseId: "resp_1", itemId: null },
    elicitationId: "elic_1",
    targetSessionId: null,
    message: "Allow shell command?",
    phase: "tool_call",
    policyName: "ask-before-shell",
    contentPreview: "{}",
    requestedSchema: {},
    url: null,
    status: "pending",
    response: null,
    ...overrides,
  };
}

describe("Composer pending elicitation", () => {
  beforeEach(() => {
    setComposerState({ conversationId: "conv_test", skills: [] });
  });

  afterEach(() => {
    // The other describes in this file never set `blocks` — clear it so a
    // leftover pending elicitation can't lock their composers.
    useChatStore.setState({ blocks: [] });
    cleanup();
    vi.restoreAllMocks();
  });

  it("keeps the textarea typable but blocks sending while an elicitation is pending", () => {
    useChatStore.setState({ blocks: [elicitationBlock()] });
    const onSend = vi.fn();
    render(<Composer {...composerProps({ onSend })} />);
    const ta = textarea();

    // The textarea must stay ENABLED: disabling it ejects browser focus
    // mid-word when the prompt lands while the user is typing, and their
    // continued keystrokes silently vanish. Only sending is locked.
    expect(ta.disabled).toBe(false);
    expect(ta.placeholder).toBe("Respond to the pending request above to continue");

    // Typing keeps landing in the draft while the prompt is pending.
    fireEvent.change(ta, { target: { value: "typed while pending" } });
    expect(ta.value).toBe("typed while pending");

    // But Enter must not send — the submit() guard parks the draft until
    // the prompt is answered (a message sent now would sit queued unread).
    fireEvent.keyDown(ta, { key: "Enter" });
    expect(onSend).not.toHaveBeenCalled();

    // Send button stays off despite the draft — without the elicitation
    // gate, a non-empty draft would enable it.
    expect(screen.getByRole("button", { name: "Send" })).toBeDisabled();
  });

  it("keeps the interrupt button live while an elicitation is pending", () => {
    // Cancelling the turn is the other legitimate way out of a parked
    // elicitation — the lock must not take the stop control with it.
    // Fresh session id: the interrupt button only shows with no draft, and
    // the lock test above left a per-session draft behind for "conv_test".
    useChatStore.setState({ conversationId: "conv_interrupt", blocks: [elicitationBlock()] });
    render(<Composer {...composerProps({ isWorking: true, status: "streaming" })} />);
    expect(screen.getByRole("button", { name: "Interrupt" })).toBeEnabled();
  });

  it("keeps Interrupt available and preserves a draft typed during a pending elicitation", () => {
    useChatStore.setState({ conversationId: "conv_interrupt_draft", blocks: [elicitationBlock()] });
    const onStop = vi.fn();
    const onSend = vi.fn();
    render(<Composer {...composerProps({ isWorking: true, onStop, onSend })} />);

    fireEvent.change(textarea(), { target: { value: "keep this draft" } });
    fireEvent.click(screen.getByRole("button", { name: "Interrupt" }));

    expect(onStop).toHaveBeenCalledTimes(1);
    expect(onSend).not.toHaveBeenCalled();
    expect(textarea()).toHaveValue("keep this draft");
  });

  it("keeps ChatPage's waiting elicitation interruptible", () => {
    // A pending request blocks sending but keeps the waiting turn interruptible.
    useChatStore.setState({ conversationId: "conv_wiring", blocks: [elicitationBlock()] });
    const isWorking = computeIsWorking("waiting");
    render(<Composer {...composerProps({ isWorking, status: "streaming" })} />);
    expect(screen.getByRole("button", { name: "Interrupt" })).toBeEnabled();
  });

  it("unlocks once the elicitation is responded", () => {
    useChatStore.setState({
      blocks: [elicitationBlock({ status: "responded", response: { action: "accept" } })],
    });
    const onSend = vi.fn();
    render(<Composer {...composerProps({ onSend })} />);
    const ta = textarea();

    expect(ta.disabled).toBe(false);
    fireEvent.change(ta, { target: { value: "carry on" } });
    fireEvent.keyDown(ta, { key: "Enter" });
    // The verdict is in — the send path must be fully restored, not just
    // the visual disabled state.
    expect(onSend).toHaveBeenCalledWith("carry on", undefined);
  });

  // Neither card parks THIS session's turn: a child's prompt mirrored into
  // this chat, or a question the agent keeps working past.
  it.each([
    [
      "mirrored sub-agent elicitations addressed to a child session",
      "conv_mirrored",
      { targetSessionId: "conv_child" },
    ],
    ["non-blocking question cards", "conv_non_blocking", { isBlocking: false as const }],
  ])("ignores %s", (_case, conversationId, overrides) => {
    useChatStore.setState({ conversationId, blocks: [elicitationBlock(overrides)] });
    const onSend = vi.fn();
    render(<Composer {...composerProps({ onSend })} />);
    const ta = textarea();

    expect(ta.disabled).toBe(false);
    expect(ta.placeholder).not.toBe("Respond to the pending request above to continue");
    fireEvent.change(ta, { target: { value: "status update please" } });
    fireEvent.keyDown(ta, { key: "Enter" });
    expect(onSend).toHaveBeenCalledWith("status update please", undefined);
  });
});

describe("Composer reply quotes", () => {
  beforeEach(() => {
    clearSessionDrafts();
    localStorage.clear();
    setComposerState({
      conversationId: "conv_test",
      skills: [],
      blocks: [],
      failedSendDraft: null,
      restoredSendDraft: null,
      pendingRetryStableId: null,
      queuedMessages: [],
    });
  });

  afterEach(() => {
    cleanup();
    clearSessionDrafts();
    vi.restoreAllMocks();
  });

  it("appends reply quotes after the existing draft and sends them interleaved", () => {
    const props = composerProps();
    const ref = createRef<ComponentRef<typeof Composer>>();
    render(<Composer {...props} ref={ref} />);

    fireEvent.change(textarea(), { target: { value: "My introduction" } });
    act(() => ref.current?.appendReplyQuote("First point"));
    expect(textarea()).toHaveValue("");
    expect(screen.getByLabelText("Reply text before quote 1")).toHaveValue("My introduction");
    expect(
      screen.getByTestId("composer-reply-quote").querySelector("blockquote"),
    ).toHaveTextContent("First point");
    expect(screen.getByRole("button", { name: "Remove quote" })).toBeEnabled();

    fireEvent.change(textarea(), {
      target: { value: textarea().value + "My first answer" },
    });
    act(() => ref.current?.appendReplyQuote("Second point\nMore detail"));
    expect(textarea()).toHaveValue("");
    expect(screen.getByLabelText("Reply text before quote 2")).toHaveValue("My first answer");
    expect(screen.getAllByTestId("composer-reply-quote")).toHaveLength(2);
    expect(
      screen
        .getAllByRole("textbox")
        .every((input) => !(input as HTMLTextAreaElement).value.includes(">")),
    ).toBe(true);

    fireEvent.change(textarea(), {
      target: { value: textarea().value + "My second answer" },
    });
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(props.onSend).toHaveBeenCalledWith(
      "My introduction\n\n> First point\n\nMy first answer\n\n> Second point\n> More detail\n\nMy second answer",
      undefined,
      {
        version: 1,
        quotes: [
          { before: "My introduction", text: "First point" },
          { before: "My first answer", text: "Second point\nMore detail" },
        ],
        text: "My second answer",
      },
    );
    expect(textarea()).toHaveValue("");
    expect(screen.queryAllByTestId("composer-reply-quote")).toHaveLength(0);
  });

  it("focuses the textarea after the appended quote, even when the old caret was elsewhere", () => {
    const ref = createRef<ComponentRef<typeof Composer>>();
    render(<Composer {...composerProps()} ref={ref} />);
    const ta = textarea();
    fireEvent.change(ta, { target: { value: "Existing draft" } });
    ta.setSelectionRange(0, 8);
    ta.blur();
    expect(document.activeElement).not.toBe(ta);

    act(() => ref.current?.appendReplyQuote("selected response text"));
    expect(ta).toHaveValue("");
    expect(screen.getByLabelText("Reply text before quote 1")).toHaveValue("Existing draft");
    expect(screen.getByTestId("composer-reply-quote")).toHaveTextContent("selected response text");
    expect(document.activeElement).toBe(ta);
    expect(ta.selectionStart).toBe(ta.value.length);
    expect(ta.selectionEnd).toBe(ta.value.length);
  });

  it("appends on mobile without opening the software keyboard", () => {
    const matchMedia = window.matchMedia;
    vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
      ...matchMedia(query),
      matches: query.includes("max-width"),
    }));
    const ref = createRef<ComponentRef<typeof Composer>>();
    render(<Composer {...composerProps()} ref={ref} />);
    const ta = textarea();
    expect(document.activeElement).not.toBe(ta);

    act(() => ref.current?.appendReplyQuote("Selected on mobile"));
    expect(ta).toHaveValue("");
    expect(screen.getByTestId("composer-reply-quote")).toHaveTextContent("Selected on mobile");
    expect(ta.selectionStart).toBe(ta.value.length);
    expect(document.activeElement).not.toBe(ta);
  });

  it.each([{ permissionLevel: 1 }, { readOnlyReason: "Read-only session" }])(
    "does not insert into a read-only composer: %j",
    (overrides) => {
      const ref = createRef<ComponentRef<typeof Composer>>();
      render(<Composer {...composerProps(overrides)} ref={ref} />);
      act(() => ref.current?.appendReplyQuote("Not editable"));
      expect(textarea()).toHaveValue("");
      expect(hasSessionDraft("conv_test")).toBe(false);
    },
  );

  it("takes a queued quote only when the composer keeps it", () => {
    const ref = createRef<ComponentRef<typeof Composer>>();
    const { unmount } = render(<Composer {...composerProps()} ref={ref} />);
    expect(ref.current?.canTakeQuote()).toBe(true);
    let taken: boolean | undefined;
    act(() => {
      taken = ref.current?.appendReplyQuote("Quoted from a space");
    });
    expect(taken).toBe(true);
    unmount();

    // A read-only composer refuses the quote, so the queue keeps it.
    render(<Composer {...composerProps({ permissionLevel: 1 })} ref={ref} />);
    act(() => {
      taken = ref.current?.appendReplyQuote("Quoted from a space");
    });
    expect(taken).toBe(false);
  });

  it("inserts into an unreachable composer whose send reconnects Arca", () => {
    const ref = createRef<ComponentRef<typeof Composer>>();
    render(
      <Composer {...composerProps({ unreachable: true, sendReconnectsArca: true })} ref={ref} />,
    );
    act(() => ref.current?.appendReplyQuote("Quoted while offline"));
    expect(screen.getByTestId("composer-reply-quote")).toHaveTextContent("Quoted while offline");
    expect(hasSessionDraft("conv_test")).toBe(true);
  });

  it("keeps a quoted draft editable while the session's agent resolves, then sends it", () => {
    const error = vi.spyOn(toast, "error");
    const onSend = vi.fn();
    const props = composerProps({ onSend });
    const ref = createRef<ComponentRef<typeof Composer>>();
    const view = render(<Composer {...props} ref={ref} />);
    fireEvent.change(textarea(), { target: { value: "My introduction" } });
    act(() => ref.current?.appendReplyQuote("First point"));

    view.rerender(<Composer {...props} disabled ref={ref} />);
    act(() => ref.current?.appendReplyQuote("Second point"));
    expect(screen.getAllByTestId("composer-reply-quote")).toHaveLength(2);
    for (const input of screen.getAllByRole("textbox")) expect(input).toBeEnabled();
    for (const remove of screen.getAllByRole("button", { name: "Remove quote" })) {
      expect(remove).toBeEnabled();
    }
    fireEvent.change(screen.getByLabelText("Reply text before quote 1"), {
      target: { value: "My edited introduction" },
    });
    fireEvent.change(textarea(), { target: { value: "My answer" } });
    expect(screen.getByRole("button", { name: "Send" })).toBeDisabled();
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(onSend).not.toHaveBeenCalled();
    expect(error).toHaveBeenCalledWith(
      "Waiting for the session's agent. Try sending again in a moment.",
    );

    view.rerender(<Composer {...props} ref={ref} />);
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(onSend).toHaveBeenCalledOnce();
    expect(onSend.mock.calls[0]?.[0]).toBe(
      "My edited introduction\n\n> First point\n\n> Second point\n\nMy answer",
    );
  });

  it("inserts a quote into the draft while the session is offline", () => {
    const ref = createRef<ComponentRef<typeof Composer>>();
    render(<Composer {...composerProps({ unreachable: true })} ref={ref} />);
    act(() => ref.current?.appendReplyQuote("Quoted while offline"));
    expect(screen.getByTestId("composer-reply-quote")).toHaveTextContent("Quoted while offline");
    expect(hasSessionDraft("conv_test")).toBe(true);
  });

  it("removes a quote without stealing focus or reinserting it on rerender", () => {
    const ref = createRef<ComponentRef<typeof Composer>>();
    const props = composerProps();
    const { rerender } = render(<Composer {...props} ref={ref} />);
    act(() => ref.current?.appendReplyQuote("Original quote"));
    const ta = textarea();
    fireEvent.change(ta, { target: { value: "Only my reply" } });
    ta.blur();
    fireEvent.click(screen.getByRole("button", { name: "Remove quote" }));

    rerender(<Composer {...props} ref={ref} status="streaming" />);
    expect(ta).toHaveValue("Only my reply");
    expect(document.activeElement).not.toBe(ta);
    fireEvent.keyDown(ta, { key: "Enter" });
    expect(props.onSend).toHaveBeenCalledWith("Only my reply", undefined);
  });

  it("appends repeated selections once per click in StrictMode", () => {
    const ref = createRef<ComponentRef<typeof Composer>>();
    render(
      <StrictMode>
        <Composer {...composerProps()} ref={ref} />
      </StrictMode>,
    );
    act(() => {
      ref.current?.appendReplyQuote("Same selection");
      ref.current?.appendReplyQuote("Same selection");
    });
    expect(textarea()).toHaveValue("");
    expect(screen.getAllByTestId("composer-reply-quote")).toHaveLength(2);
    expect(getSessionDraft("conv_test")?.text).toBe("> Same selection\n\n> Same selection");
  });

  it.each(["", "\n", "\n\n"])("reuses trailing line breaks (%j)", (trailing) => {
    const ref = createRef<ComponentRef<typeof Composer>>();
    render(<Composer {...composerProps()} ref={ref} />);
    fireEvent.change(textarea(), { target: { value: `Draft${trailing}` } });
    act(() => ref.current?.appendReplyQuote("Quoted line\r\n\r\nAnother paragraph"));
    expect(getSessionDraft("conv_test")?.text).toBe(
      "Draft\n\n> Quoted line\n> \n> Another paragraph",
    );
    expect(screen.getByTestId("composer-reply-quote").querySelector("blockquote")).toHaveAttribute(
      "title",
      "Quoted line\n\nAnother paragraph",
    );
  });

  it("can send a quote-only draft and does not carry it into the next message", () => {
    const ref = createRef<ComponentRef<typeof Composer>>();
    const props = composerProps({ isWorking: true, status: "streaming" });
    render(<Composer {...props} ref={ref} />);
    act(() => ref.current?.appendReplyQuote("Quoted text"));
    expect(screen.getByRole("button", { name: "Send" })).toBeEnabled();
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(props.onSend).toHaveBeenLastCalledWith("> Quoted text", undefined, {
      version: 1,
      quotes: [{ before: "", text: "Quoted text" }],
      text: "",
    });
    expect(textarea()).toHaveValue("");

    fireEvent.change(textarea(), { target: { value: "Next message" } });
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(props.onSend).toHaveBeenLastCalledWith("Next message", undefined);
  });

  it("restores interleaved quotes only in their original session", () => {
    const ref = createRef<ComponentRef<typeof Composer>>();
    render(<Composer {...composerProps()} ref={ref} />);
    act(() => ref.current?.appendReplyQuote("First quote"));
    fireEvent.change(textarea(), {
      target: { value: textarea().value + "My answer" },
    });
    act(() => ref.current?.appendReplyQuote("Second quote"));
    const draft = getSessionDraft("conv_test")?.text;

    act(() => useChatStore.setState({ conversationId: "conv_other" }));
    expect(textarea()).toHaveValue("");
    expect(screen.queryAllByTestId("composer-reply-quote")).toHaveLength(0);
    act(() => ref.current?.appendReplyQuote("Other session's quote"));

    act(() => useChatStore.setState({ conversationId: "conv_test" }));
    expect(getSessionDraft("conv_test")?.text).toBe(draft);
    expect(screen.getAllByTestId("composer-reply-quote")).toHaveLength(2);
    expect(screen.getByLabelText("Reply text before quote 2")).toHaveValue("My answer");
    act(() => useChatStore.setState({ conversationId: "conv_other" }));
    expect(screen.getByTestId("composer-reply-quote")).toHaveTextContent("Other session's quote");
  });

  it("keeps earlier replies editable, including replacing all their text", () => {
    const ref = createRef<ComponentRef<typeof Composer>>();
    const props = composerProps();
    render(<Composer {...props} ref={ref} />);
    act(() => ref.current?.appendReplyQuote("First quote"));
    fireEvent.change(textarea(), { target: { value: "Original answer" } });
    act(() => ref.current?.appendReplyQuote("Second quote"));
    const earlier = screen.getByLabelText("Reply text before quote 2");
    act(() => earlier.focus());
    fireEvent.change(earlier, { target: { value: "" } });
    expect(earlier).toBeInTheDocument();
    expect(earlier).toHaveFocus();
    fireEvent.change(earlier, { target: { value: "Rewritten answer" } });
    fireEvent.keyDown(earlier, { key: "Enter" });
    expect(props.onSend).toHaveBeenCalledWith(
      "> First quote\n\nRewritten answer\n\n> Second quote",
      undefined,
      {
        version: 1,
        quotes: [
          { before: "", text: "First quote" },
          { before: "Rewritten answer", text: "Second quote" },
        ],
        text: "",
      },
    );
    expect(textarea()).toHaveFocus();
  });

  it("appends after the entire draft when an earlier reply is focused", () => {
    const ref = createRef<ComponentRef<typeof Composer>>();
    render(<Composer {...composerProps()} ref={ref} />);
    act(() => ref.current?.appendReplyQuote("First quote"));
    fireEvent.change(textarea(), { target: { value: "First answer" } });
    act(() => ref.current?.appendReplyQuote("Second quote"));
    fireEvent.change(textarea(), { target: { value: "Second answer" } });
    act(() => screen.getByLabelText("Reply text before quote 2").focus());
    act(() => ref.current?.appendReplyQuote("Third quote"));
    expect(screen.getByLabelText("Reply text before quote 2")).toHaveValue("First answer");
    expect(screen.getByLabelText("Reply text before quote 3")).toHaveValue("Second answer");
    expect(textarea()).toHaveFocus();
    expect(textarea()).toHaveValue("");
  });

  it("removes middle and final quote cards without deleting surrounding replies", () => {
    const ref = createRef<ComponentRef<typeof Composer>>();
    const props = composerProps();
    render(<Composer {...props} ref={ref} />);
    fireEvent.change(textarea(), { target: { value: "Introduction" } });
    act(() => ref.current?.appendReplyQuote("First quote"));
    fireEvent.change(textarea(), { target: { value: "First answer" } });
    act(() => ref.current?.appendReplyQuote("Second quote"));
    fireEvent.change(textarea(), { target: { value: "Second answer" } });
    fireEvent.click(screen.getAllByRole("button", { name: "Remove quote" })[0]!);
    expect(screen.getByLabelText("Reply text before quote 1")).toHaveValue(
      "Introduction\n\nFirst answer",
    );
    fireEvent.click(screen.getByRole("button", { name: "Remove quote" }));
    expect(textarea()).toHaveValue("Introduction\n\nFirst answer\n\nSecond answer");
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(props.onSend).toHaveBeenCalledWith(
      "Introduction\n\nFirst answer\n\nSecond answer",
      undefined,
    );
  });

  it.each(["intro\n> quote\nreply", "> quoted\ncontinued", "\nNotes:\n\n> Example text\n\n"])(
    "restores unannotated Markdown as editable text: %j",
    (text) => {
      setSessionDraft("conv_test", { text, files: [] });
      const props = composerProps();
      render(<Composer {...props} />);
      expect(screen.queryAllByTestId("composer-reply-quote")).toHaveLength(0);
      expect(textarea()).toHaveValue(text);
      fireEvent.keyDown(textarea(), { key: "Enter" });
      expect(props.onSend).toHaveBeenCalledWith(text.trimEnd(), undefined);
    },
  );

  it("restores only actual cards beside authored quotes and an unfinished code fence", () => {
    const ref = createRef<ComponentRef<typeof Composer>>();
    render(<Composer {...composerProps()} ref={ref} />);
    const before = "Notes:\n> authored\ncontinued\n\n\n";
    const tail = "~~~markdown\n> code example\n";
    fireEvent.change(textarea(), { target: { value: before } });
    act(() => ref.current?.appendReplyQuote("Actual Reply quote"));
    fireEvent.change(textarea(), { target: { value: tail } });
    act(() => ref.current?.appendReplyQuote("Quote after unfinished fence"));
    const saved = getSessionDraft("conv_test");

    act(() => useChatStore.setState({ conversationId: "other" }));
    act(() => useChatStore.setState({ conversationId: "conv_test" }));
    expect(getSessionDraft("conv_test")).toEqual(saved);
    expect(screen.getAllByTestId("composer-reply-quote")).toHaveLength(2);
    expect(screen.getByLabelText("Reply text before quote 1")).toHaveValue(before);
    expect(screen.getByLabelText("Reply text before quote 2")).toHaveValue(tail);
    fireEvent.click(screen.getAllByRole("button", { name: "Remove quote" })[1]!);
    fireEvent.click(screen.getByRole("button", { name: "Remove quote" }));
    expect(textarea()).toHaveValue(before + tail);
  });

  it("shows Esc in the Interrupt button tooltip while a turn is running", async () => {
    renderWithTooltips(<Composer {...composerProps({ status: "streaming", isWorking: true })} />);
    fireEvent.pointerMove(screen.getByRole("button", { name: "Interrupt" }), {
      pointerType: "mouse",
    });
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent("Interrupt");
    expect(tooltipKeys(tooltip)).toEqual(["Esc"]);
  });

  it("drops Esc from the Interrupt tooltip while dictation listens, which takes Esc", async () => {
    const recognizer: { start?: () => void } = {};
    vi.stubGlobal(
      "SpeechRecognition",
      class {
        lang = "en-US";
        continuous = false;
        interimResults = false;
        start = vi.fn();
        stop = vi.fn();
        abort = vi.fn();
        addEventListener(type: string, handler: () => void) {
          if (type === "start") recognizer.start = handler;
        }
        removeEventListener() {}
      },
    );
    onTestFinished(() => {
      vi.unstubAllGlobals();
    });
    const props = composerProps({ status: "streaming", isWorking: true });
    renderWithTooltips(<Composer {...props} />);
    fireEvent.click(screen.getByRole("button", { name: "Voice dictation" }));
    act(() => recognizer.start?.());
    fireEvent.pointerMove(screen.getByRole("button", { name: "Interrupt" }), {
      pointerType: "mouse",
    });
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent("Interrupt");
    expect(tooltipKeys(tooltip)).toEqual([]);

    fireEvent.keyDown(textarea(), { key: "Escape" });
    expect(props.onStop).not.toHaveBeenCalled();
  });

  it("drops Esc from the Interrupt tooltip while the side chat locks the composer", async () => {
    useChatStore.setState({ btwSidechat: { question: "q", answer: "a", truncated: false } });
    onTestFinished(() => useChatStore.setState({ btwSidechat: null }));
    renderWithTooltips(<Composer {...composerProps({ status: "streaming", isWorking: true })} />);
    expect(textarea()).toBeDisabled();
    fireEvent.pointerMove(screen.getByRole("button", { name: "Interrupt" }), {
      pointerType: "mouse",
    });
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent("Interrupt");
    expect(tooltipKeys(tooltip)).toEqual([]);
  });

  it("shows the ↑ hint only on the queue tail that an empty composer's ↑ recalls", async () => {
    useChatStore.setState({
      status: "streaming",
      sessionStatus: "running",
      queuedMessages: [
        { queueId: "q_1", conversationId: "conv_test", text: "first queued" },
        { queueId: "q_2", conversationId: "conv_test", text: "second queued" },
      ],
    });
    renderWithTooltips(<Composer {...composerProps({ status: "streaming", isWorking: true })} />);
    const edits = screen.getAllByRole("button", { name: "Edit queued message" });
    fireEvent.pointerMove(edits[1]!, { pointerType: "mouse" });
    expect(tooltipKeys(await screen.findByRole("tooltip"))).toEqual(["↑"]);
  });

  it("drops the ↑ hint while the composer holds text, since ↑ then moves the caret", async () => {
    useChatStore.setState({
      status: "streaming",
      sessionStatus: "running",
      queuedMessages: [{ queueId: "q_1", conversationId: "conv_test", text: "queued" }],
    });
    renderWithTooltips(<Composer {...composerProps({ status: "streaming", isWorking: true })} />);
    fireEvent.change(textarea(), { target: { value: "typing" } });
    fireEvent.pointerMove(screen.getByRole("button", { name: "Edit queued message" }), {
      pointerType: "mouse",
    });
    expect(tooltipKeys(await screen.findByRole("tooltip"))).toEqual([]);
  });

  it("drops the ↑ hint while the composer is disabled, since it can't take ↑", async () => {
    useChatStore.setState({
      status: "streaming",
      sessionStatus: "running",
      queuedMessages: [{ queueId: "q_1", conversationId: "conv_test", text: "queued" }],
    });
    renderWithTooltips(
      <Composer {...composerProps({ status: "streaming", isWorking: true, permissionLevel: 1 })} />,
    );
    expect(textarea()).toBeDisabled();
    fireEvent.pointerMove(screen.getByRole("button", { name: "Edit queued message" }), {
      pointerType: "mouse",
    });
    expect(tooltipKeys(await screen.findByRole("tooltip"))).toEqual([]);
  });

  it("recalls actual cards from history without reclassifying authored Markdown", () => {
    const props = composerProps();
    const ref = createRef<ComponentRef<typeof Composer>>();
    const { unmount } = render(<Composer {...props} ref={ref} />);
    const before = "Intro\n> authored\nlazy continuation\n\n";
    fireEvent.change(textarea(), { target: { value: before } });
    act(() => ref.current?.appendReplyQuote("Actual card"));
    fireEvent.change(textarea(), { target: { value: "My answer\n\n\n" } });
    fireEvent.keyDown(textarea(), { key: "Enter" });
    const sent = vi.mocked(props.onSend).mock.calls[0]!;
    unmount();

    render(<Composer {...props} />);
    fireEvent.keyDown(textarea(), { key: "ArrowUp" });
    expect(screen.getAllByTestId("composer-reply-quote")).toHaveLength(1);
    expect(screen.getByLabelText("Reply text before quote 1")).toHaveValue(before);
    expect(textarea()).toHaveValue("My answer\n\n\n");
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(props.onSend).toHaveBeenLastCalledWith(...sent);
  });

  it("exits history recall when a quote card is removed", () => {
    const replyDraft: StoredReplyDraft = {
      version: 1,
      quotes: [{ before: "Introduction", text: "Actual card" }],
      text: "Answer to keep",
    };
    localStorage.setItem(
      "omnigent:prompt-history:conv_test",
      JSON.stringify([{ text: serializeReplyDraft(replyDraft), replyDraft }]),
    );
    render(<Composer {...composerProps()} />);
    fireEvent.keyDown(textarea(), { key: "ArrowUp" });
    fireEvent.click(screen.getByRole("button", { name: "Remove quote" }));
    const edited = "Introduction\n\nAnswer to keep";
    expect(textarea()).toHaveValue(edited);
    textarea().setSelectionRange(edited.length, edited.length);
    fireEvent.keyDown(textarea(), { key: "ArrowDown" });
    expect(textarea()).toHaveValue(edited);
    expect(getSessionDraft("conv_test")?.text).toBe(edited);
  });

  it("exits history recall on the first manual text edit", () => {
    localStorage.setItem("omnigent:prompt-history:conv_test", JSON.stringify(["Older prompt"]));
    render(<Composer {...composerProps()} />);
    fireEvent.keyDown(textarea(), { key: "ArrowUp" });
    expect(textarea()).toHaveValue("Older prompt");
    const edited = "My edited prompt";
    fireEvent.change(textarea(), { target: { value: edited } });
    textarea().setSelectionRange(0, 0);
    expect(fireEvent.keyDown(textarea(), { key: "ArrowUp" })).toBe(true);
    expect(textarea()).toHaveValue(edited);
    textarea().setSelectionRange(edited.length, edited.length);
    fireEvent.keyDown(textarea(), { key: "ArrowDown" });
    expect(textarea()).toHaveValue(edited);
  });

  it.each([false, true])("restores failed sends using explicit metadata only: %s", (structured) => {
    const replyDraft: StoredReplyDraft = {
      version: 1,
      quotes: [{ before: "intro\n> authored\ncontinued", text: "Actual card" }],
      text: "Answer",
    };
    const text = structured ? serializeReplyDraft(replyDraft) : "intro\n> authored\ncontinued";
    const props = composerProps();
    render(<Composer {...props} />);
    act(() =>
      useChatStore.setState({
        failedSendDraft: {
          conversationId: "conv_test",
          text,
          files: [],
          ...(structured ? { replyDraft } : {}),
        },
      }),
    );
    expect(screen.queryAllByTestId("composer-reply-quote")).toHaveLength(structured ? 1 : 0);
    expect(textarea()).toHaveValue(structured ? "Answer" : text);
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(vi.mocked(props.onSend).mock.calls[0]?.[0]).toBe(text);
    if (structured) expect(vi.mocked(props.onSend).mock.calls[0]?.[2]).toEqual(replyDraft);
  });

  it.each(["none", "failed", "delivered"])("retracts after a second send: %s", (secondSend) => {
    const stableId = "c".repeat(32);
    render(<Composer {...composerProps()} />);
    act(() =>
      useChatStore.setState({
        failedSendDraft: {
          conversationId: "conv_test",
          text: "resend me",
          files: [],
          stableId,
        },
      }),
    );
    expect(textarea()).toHaveValue("resend me");
    expect(useChatStore.getState().restoredSendDraft).toMatchObject({
      stableId,
      delivered: false,
    });

    if (secondSend !== "none") {
      const secondId = "second-send";
      if (secondSend === "delivered")
        act(() =>
          handleSessionEvent({
            type: "session_input_consumed",
            itemId: secondId,
            itemType: "message",
            data: { role: "user", content: [{ type: "input_text", text: "second message" }] },
          }),
        );
      act(() =>
        useChatStore.setState({
          failedSendDraft: {
            conversationId: "conv_test",
            text: "second message",
            files: [],
            stableId: secondId,
          },
        }),
      );
      expect(textarea()).toHaveValue("resend me");
      expect(useChatStore.getState().restoredSendDraft).toMatchObject({
        stableId,
        delivered: false,
      });
      expect(useChatStore.getState().pendingRetryStableId).toBe(
        secondSend === "delivered" ? stableId : null,
      );
    }

    // Delivery of the first send still retracts its unchanged draft.
    act(() =>
      handleSessionEvent({
        type: "session_input_consumed",
        itemId: stableId,
        itemType: "message",
        data: { role: "user", content: [{ type: "input_text", text: "resend me" }] },
      }),
    );
    expect(textarea()).toHaveValue("");
    expect(useChatStore.getState().restoredSendDraft).toBeNull();
    expect(getSessionDraft("conv_test")).toBeUndefined();
  });

  it("retracts delivery that arrives while the failed draft restore is rendering", () => {
    const stableId = "8".repeat(32);
    render(<Composer {...composerProps()} />);
    const unsubscribe = useChatStore.subscribe((state) => {
      if (state.restoredSendDraft?.stableId !== stableId || state.restoredSendDraft.delivered)
        return;
      handleSessionEvent({
        type: "session_input_consumed",
        itemId: stableId,
        itemType: "message",
        data: { role: "user", content: [{ type: "input_text", text: "resend me" }] },
      });
    });
    try {
      act(() =>
        useChatStore.setState({
          failedSendDraft: {
            conversationId: "conv_test",
            text: "resend me",
            files: [],
            stableId,
          },
        }),
      );
      expect(textarea()).toHaveValue("");
      expect(useChatStore.getState().restoredSendDraft).toBeNull();
      expect(useChatStore.getState().pendingRetryStableId).toBeNull();
      expect(getSessionDraft("conv_test")).toBeUndefined();
    } finally {
      unsubscribe();
    }
  });

  it("keeps the user's edits when the delivered retraction lands", () => {
    const stableId = "d".repeat(32);
    render(<Composer {...composerProps()} />);
    act(() =>
      useChatStore.setState({
        failedSendDraft: {
          conversationId: "conv_test",
          text: "resend me",
          files: [],
          stableId,
        },
      }),
    );
    fireEvent.change(textarea(), { target: { value: "resend me, but edited" } });

    act(() =>
      useChatStore.setState({
        restoredSendDraft: {
          conversationId: "conv_test",
          stableId,
          text: "resend me",
          files: [],
          delivered: true,
        },
      }),
    );
    expect(textarea()).toHaveValue("resend me, but edited");
    expect(useChatStore.getState().restoredSendDraft).toBeNull();
  });

  it.each<[string, StoredReplyDraft | undefined, string]>([
    ["a message", undefined, "also check the docs\n\nrun the linter next"],
    [
      "a reply",
      {
        version: 1,
        quotes: [{ before: "", text: "the failing test" }],
        text: "run the linter next",
      },
      "also check the docs\n\n> the failing test\n\nrun the linter next",
    ],
  ])(
    "adds %s recovered on load after the draft the reload kept, sending neither",
    async (_, replyDraft, joined) => {
      setSessionDraft("conv_test", { text: "also check the docs", files: [] });
      const props = composerProps();
      render(<Composer {...props} />);
      expect(textarea()).toHaveValue("also check the docs");

      act(() =>
        useChatStore.setState({
          failedSendDraft: {
            conversationId: "conv_test",
            text: replyDraft ? serializeReplyDraft(replyDraft) : "run the linter next",
            files: [],
            stableId: "stable_queued",
            ...(replyDraft ? { replyDraft } : {}),
            serverRefused: false,
            recovered: true,
          },
        }),
      );

      expect(screen.queryAllByTestId("composer-reply-quote")).toHaveLength(replyDraft ? 1 : 0);
      expect(props.onSend).not.toHaveBeenCalled();
      // The joined text is a new message, kept for another reload.
      expect(useChatStore.getState().pendingRetryStableId).toBeNull();
      expect(useChatStore.getState().restoredSendDraft).toBeNull();
      await waitFor(() => expect(getSessionDraft("conv_test")?.text).toBe(joined));
    },
  );

  it("drops a failed-send draft whose message already committed under its stable id", () => {
    const stableId = "e".repeat(32);
    render(<Composer {...composerProps()} />);
    const committed: UserMessageBlock = {
      type: "user_message",
      ctx: { agent: null, depth: 0, turn: 0, timestamp: 0, responseId: "", itemId: stableId },
      content: [{ type: "input_text", text: "resend me" }],
    };
    // Delivery proof landed before the restore ran: only the acknowledgement
    // was lost, so the stale draft must be dropped rather than restored.
    act(() =>
      useChatStore.setState({
        blocks: [committed],
        failedSendDraft: { conversationId: "conv_test", text: "resend me", files: [], stableId },
      }),
    );
    expect(textarea()).toHaveValue("");
    expect(useChatStore.getState().failedSendDraft).toBeNull();
    expect(useChatStore.getState().restoredSendDraft).toBeNull();
    expect(useChatStore.getState().pendingRetryStableId).toBeNull();
    expect(getSessionDraft("conv_test")).toBeUndefined();
  });

  it("restores a server-refused draft even though its persisted item is in the transcript", () => {
    const stableId = "9".repeat(32);
    render(<Composer {...composerProps()} />);
    const persisted: UserMessageBlock = {
      type: "user_message",
      ctx: { agent: null, depth: 0, turn: 0, timestamp: 0, responseId: "", itemId: stableId },
      content: [{ type: "input_text", text: "resend me" }],
    };
    // The server persisted the message but refused to dispatch it, and a
    // snapshot merge rendered the item before the user came back. That is not
    // delivery: the text and its retry id must come back for a resend.
    act(() =>
      useChatStore.setState({
        blocks: [persisted],
        failedSendDraft: {
          conversationId: "conv_test",
          text: "resend me",
          files: [],
          stableId,
          serverRefused: true,
        },
      }),
    );
    expect(textarea()).toHaveValue("resend me");
    expect(useChatStore.getState().failedSendDraft).toBeNull();
    expect(useChatStore.getState().pendingRetryStableId).toBe(stableId);
    expect(useChatStore.getState().restoredSendDraft).toMatchObject({
      stableId,
      serverRefused: true,
      delivered: false,
    });
  });

  it("does not clear a new identical draft after submitting an edited restored send", async () => {
    const stableId = "f".repeat(32);
    // Submit through the store: the queued path is what a mid-turn Enter takes.
    renderWithTooltips(<Composer {...composerProps({ onSend: enqueueFromComposer })} />);
    act(() =>
      useChatStore.setState({
        failedSendDraft: { conversationId: "conv_test", text: "continue", files: [], stableId },
      }),
    );
    expect(textarea()).toHaveValue("continue");

    fireEvent.change(textarea(), { target: { value: "continue, but edited" } });
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(textarea()).toHaveValue("");
    expect(useChatStore.getState().restoredSendDraft).toBeNull();
    expect(useChatStore.getState().pendingRetryStableId).toBeNull();

    // A NEW draft that merely repeats the old text...
    fireEvent.change(textarea(), { target: { value: "continue" } });
    await waitFor(() => expect(getSessionDraft("conv_test")?.text).toBe("continue"));
    // ...must survive the old send's delivery evidence arriving late.
    act(() =>
      handleSessionEvent({
        type: "session_input_consumed",
        itemId: stableId,
        itemType: "message",
        data: { role: "user", content: [{ type: "input_text", text: "continue" }] },
      }),
    );
    expect(textarea()).toHaveValue("continue");
    expect(getSessionDraft("conv_test")?.text).toBe("continue");
  });

  it.each([false, true])(
    "edits and persists queued messages with explicit metadata only: %s",
    (structured) => {
      const replyDraft: StoredReplyDraft = {
        version: 1,
        quotes: [{ before: "intro\n> authored\ncontinued", text: "Actual card" }],
        text: "Answer",
      };
      const text = structured ? serializeReplyDraft(replyDraft) : "intro\n> authored\ncontinued";
      useChatStore.setState({
        status: "streaming",
        sessionStatus: "running",
        queuedMessages: [
          {
            queueId: "q_reply",
            conversationId: "conv_test",
            text,
            ...(structured ? { replyDraft } : {}),
          },
        ],
      });
      const props = composerProps({ status: "streaming", isWorking: true });
      renderWithTooltips(<Composer {...props} />);
      fireEvent.click(screen.getByRole("button", { name: "Edit queued message" }));
      expect(screen.queryAllByTestId("composer-reply-quote")).toHaveLength(structured ? 1 : 0);
      expect(textarea()).toHaveValue(structured ? "Answer" : text);
      expect(useChatStore.getState().queuedMessages).toHaveLength(0);
      expect(getSessionDraft("conv_test")?.text).toBe(text);
      expect(getSessionDraft("conv_test")?.replyDraft).toEqual(structured ? replyDraft : undefined);
      fireEvent.keyDown(textarea(), { key: "Enter" });
      expect(vi.mocked(props.onSend).mock.calls[0]?.[0]).toBe(text);
      if (structured) expect(vi.mocked(props.onSend).mock.calls[0]?.[2]).toEqual(replyDraft);
    },
  );

  it("preserves review context through legacy edits and a failed deletion, then sends or removes it", async () => {
    const props = composerProps();
    const ref = createRef<ComponentRef<typeof Composer>>();
    const client = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <Composer {...props} ref={ref} />
      </QueryClientProvider>,
    );
    act(() => ref.current?.appendReplyQuote("Existing quote"));
    fireEvent.change(textarea(), { target: { value: "My instructions" } });
    const comment = localReviewComment();
    act(() => requestLocalReviewContext({ ...comment, conversation_id: "other-session" }));
    expect(screen.queryByLabelText(/Open local review comment/)).not.toBeInTheDocument();
    act(() => requestLocalReviewContext(comment));
    expect(
      screen.getByLabelText("Open local review comment src/example.ts:12 (new)"),
    ).toBeInTheDocument();
    expect(textarea()).toHaveValue("My instructions");
    expect(screen.getByTestId("composer-reply-quote")).toHaveTextContent("Existing quote");
    expect(props.onSend).not.toHaveBeenCalled();
    act(() =>
      useChatStore.setState({
        pendingComposerAttachments: [{ path: "src/example.ts", isDir: false }],
      }),
    );
    act(() =>
      updateLocalReviewContext({ ...comment, body: "Updated review", anchor_metadata: undefined }),
    );
    expect(
      screen.getByLabelText("Open local review comment src/example.ts:12 (new)"),
    ).toBeInTheDocument();
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(vi.mocked(props.onSend).mock.calls[0]?.[0]).toContain('"id": "123"');
    expect(vi.mocked(props.onSend).mock.calls[0]?.[0]).toContain("Updated review");
    expect(vi.mocked(props.onSend).mock.calls[0]?.[0]).toContain("[Attached: src/example.ts]");
    const [sentText, , sentReply] = vi.mocked(props.onSend).mock.calls[0]!;
    expect(serializeReplyDraft(sentReply!)).toBe(sentText);
    expect(sentText.indexOf("My instructions")).toBeLessThan(
      sentText.indexOf("```local-review-comment"),
    );
    expect(sentText).not.toContain("Please address these local review comments:");
    expect(screen.queryByLabelText(/Open local review comment/)).not.toBeInTheDocument();
    act(() => requestLocalReviewContext(comment));
    act(() => ref.current?.appendReplyQuote("Keep this quote"));
    fireEvent.change(textarea(), { target: { value: "Keep these instructions" } });
    const attachment = new File(["notes"], "notes.txt", { type: "text/plain" });
    fireEvent.change(document.querySelector('input[type="file"]') as HTMLInputElement, {
      target: { files: [attachment] },
    });
    const draft = getSessionDraft("conv_test");
    expect(draft?.files).toEqual([attachment]);
    const request = vi.spyOn(identity, "authenticatedFetch");
    request.mockRejectedValueOnce(new TypeError("Network error"));
    request.mockResolvedValueOnce(new Response(null, { status: 404 }));
    const error = vi.spyOn(toast, "error");
    fireEvent.click(screen.getByLabelText("Delete local review comment src/example.ts:12 (new)"));
    await waitFor(() =>
      expect(error).toHaveBeenCalledWith("Couldn't delete comment: Network error"),
    );
    expect(
      screen.getByLabelText("Open local review comment src/example.ts:12 (new)"),
    ).toBeInTheDocument();
    expect(getSessionDraft("conv_test")).toEqual(draft);
    await waitFor(() =>
      expect(
        screen.getByLabelText("Delete local review comment src/example.ts:12 (new)"),
      ).toBeEnabled(),
    );
    fireEvent.click(screen.getByLabelText("Delete local review comment src/example.ts:12 (new)"));
    await waitFor(() =>
      expect(screen.queryByLabelText(/Open local review comment/)).not.toBeInTheDocument(),
    );
    expect(request).toHaveBeenLastCalledWith("/v1/sessions/conv_test/comments/123", {
      method: "DELETE",
    });
    expect(getSessionDraft("conv_test")).toEqual({ ...draft, reviewComments: [] });
    expect(textarea()).toHaveValue("Keep these instructions");
    expect(screen.getByTestId("composer-reply-quote")).toHaveTextContent("Keep this quote");
    expect(screen.getByText("notes.txt")).toBeInTheDocument();
    act(() => requestLocalReviewContext({ ...comment, id: "456" }));
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(props.onSend).toHaveBeenCalledTimes(2);
    expect(vi.mocked(props.onSend).mock.calls[1]?.[0]).toContain('"id": "456"');
    expect(vi.mocked(props.onSend).mock.calls[1]?.[0]).not.toContain('"id": "123"');
    expect(vi.mocked(props.onSend).mock.calls[1]?.[1]).toEqual([attachment]);

    const batch = [
      { ...comment, id: "789" },
      {
        ...comment,
        id: "1011",
        body: "Keep the old behavior for this range.",
        anchor_metadata: { ...LOCAL_REVIEW_ANCHOR, side: "LEFT" as const, start_line: 7 },
      },
    ];
    expect(textarea()).toHaveValue("");
    expect(screen.queryByTestId("composer-reply-quote")).not.toBeInTheDocument();
    expect(screen.queryByText("notes.txt")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Send" })).toBeDisabled();
    act(() => batch.forEach(requestLocalReviewContext));
    expect(screen.getAllByLabelText(/Open local review comment/)).toHaveLength(2);
    expect(props.onSend).toHaveBeenCalledTimes(2);
    const send = screen.getByRole("button", { name: "Send" });
    expect(send).toBeEnabled();
    fireEvent.click(send);
    expect(props.onSend).toHaveBeenNthCalledWith(3, formatLocalReviewComments(batch), undefined);
    expect(screen.queryByLabelText(/Open local review comment/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Send" })).toBeDisabled();

    for (const quote of [false, true]) {
      fireEvent.change(textarea(), { target: { value: "Only explain the changes" } });
      if (quote) act(() => ref.current?.appendReplyQuote("Quoted context"));
      act(() => requestLocalReviewContext(comment));
      fireEvent.click(screen.getByRole("button", { name: "Send" }));
      const [message, , reply] = vi.mocked(props.onSend).mock.lastCall!;
      expect(message).toBe(
        `Only explain the changes${quote ? "\n\n> Quoted context" : ""}\n\n${formatLocalReviewComments([comment], { includeInstruction: false })}`,
      );
      if (reply) expect(serializeReplyDraft(reply)).toBe(message);
    }
  });

  it("keeps mention markers in the structured payload used to restore a failed send", () => {
    const props = composerProps();
    const ref = createRef<ComponentRef<typeof Composer>>();
    useChatStore.setState({ sessionHarness: "codex-native" });
    render(<Composer {...props} ref={ref} />);
    act(() =>
      useChatStore.setState({
        pendingComposerAttachments: [{ path: "src/example.ts", isDir: false }],
      }),
    );
    act(() => ref.current?.appendReplyQuote("Actual card"));
    fireEvent.change(textarea(), { target: { value: "My answer" } });
    fireEvent.keyDown(textarea(), { key: "Enter" });
    const [text, , replyDraft] = vi.mocked(props.onSend).mock.calls[0]!;
    // The drained file is an inline token, so its marker keeps the token's trailing space.
    expect(text).toBe("[Attached file: src/example.ts] \n\n> Actual card\n\nMy answer");
    expect(serializeReplyDraft(replyDraft!)).toBe(text);
    act(() =>
      useChatStore.setState({
        failedSendDraft: { conversationId: "conv_test", text, files: [], replyDraft },
      }),
    );
    expect(screen.getByTestId("composer-reply-quote")).toHaveTextContent("Actual card");
    expect(screen.getByLabelText("Reply text before quote 1")).toHaveValue(
      "[Attached file: src/example.ts] ",
    );
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(vi.mocked(props.onSend).mock.calls[1]?.[0]).toBe(text);
  });

  it("opens the slash menu when / is typed with a reply quote attached", () => {
    const ref = createRef<ComponentRef<typeof Composer>>();
    render(<Composer {...composerProps()} ref={ref} />);
    act(() => textarea().focus());
    fireEvent.change(textarea(), { target: { value: "/" } });
    expect(screen.getByTestId("slash-menu-item-help")).toBeInTheDocument();
    fireEvent.change(textarea(), { target: { value: "" } });

    act(() => ref.current?.appendReplyQuote("Use AttributeBackFiller as the pattern"));
    expect(screen.getByTestId("composer-reply-quote")).toBeInTheDocument();
    fireEvent.change(textarea(), { target: { value: "/" } });
    expect(textarea()).toHaveFocus();
    expect(screen.getByTestId("slash-menu-item-help")).toBeInTheDocument();
  });

  it("keeps the slash menu closed in reply text before a quote", () => {
    const ref = createRef<ComponentRef<typeof Composer>>();
    render(<Composer {...composerProps()} ref={ref} />);
    act(() => textarea().focus());
    act(() => ref.current?.appendReplyQuote("First quote"));
    act(() => ref.current?.appendReplyQuote("Second quote"));
    const earlier = screen.getByLabelText("Reply text before quote 2");
    act(() => earlier.focus());
    fireEvent.change(earlier, { target: { value: "/" } });
    expect(earlier).toHaveValue("/");
    expect(screen.queryByTestId("slash-menu-item-help")).toBeNull();
  });

  it.each(["/frobnicate", "constructor is wrong"])(
    "sends a reply that is not a known command after its quote: %s",
    (typed) => {
      const ref = createRef<ComponentRef<typeof Composer>>();
      const props = composerProps();
      render(<Composer {...props} ref={ref} />);
      act(() => ref.current?.appendReplyQuote("Explain it"));
      fireEvent.change(textarea(), { target: { value: typed } });
      expect(activeRow()).toBeNull();
      fireEvent.keyDown(textarea(), { key: "Enter" });
      expect(props.onSend).toHaveBeenCalledWith(`> Explain it\n\n${typed}`, undefined, {
        version: 1,
        quotes: [{ before: "", text: "Explain it" }],
        text: typed,
      });
    },
  );

  it("runs a built-in chosen after a reply quote and keeps the quote", () => {
    const ref = createRef<ComponentRef<typeof Composer>>();
    const props = composerProps();
    render(<Composer {...props} ref={ref} />);
    act(() => ref.current?.appendReplyQuote("Explain /help"));
    fireEvent.change(textarea(), { target: { value: "/help" } });
    expect(activeRow()?.textContent).toContain("/help");
    fireEvent.keyDown(textarea(), { key: "Enter" });

    expect(screen.getByText(/\/help — Show available slash commands/)).toBeInTheDocument();
    expect(props.onSend).not.toHaveBeenCalled();
    expect(screen.getByTestId("composer-reply-quote")).toHaveTextContent("Explain /help");
    expect(textarea()).toHaveValue("");
  });

  it.each(["/new", "/help", "/context"])(
    "clears only a quoted %s's text when it is sent from an earlier field",
    (command) => {
      const ref = createRef<ComponentRef<typeof Composer>>();
      const props = composerProps();
      render(<Composer {...props} ref={ref} />);
      fireEvent.change(textarea(), { target: { value: "My context" } });
      act(() => ref.current?.appendReplyQuote("Use the filler pattern"));
      fireEvent.change(textarea(), { target: { value: command } });
      const earlier = screen.getByLabelText("Reply text before quote 1");
      act(() => earlier.focus());
      fireEvent.keyDown(earlier, { key: "Enter" });

      expect(props.onSend).not.toHaveBeenCalled();
      expect(props.onNewSession).toHaveBeenCalledTimes(command === "/new" ? 1 : 0);
      expect(earlier).toHaveValue("My context");
      expect(screen.getByTestId("composer-reply-quote")).toHaveTextContent(
        "Use the filler pattern",
      );
      expect(textarea()).toHaveValue("");
    },
  );

  it("invokes a skill chosen after a reply quote with the quote as context", () => {
    setComposerState({
      sessionHarness: "openai-agents",
      skills: [{ name: "deslop", description: "Remove AI slop" }],
    });
    const ref = createRef<ComponentRef<typeof Composer>>();
    const onSend = vi.fn();
    const onSendSlashCommand = vi.fn();
    render(<Composer {...composerProps({ onSend, onSendSlashCommand })} ref={ref} />);
    fireEvent.change(textarea(), { target: { value: "Context first" } });
    act(() => ref.current?.appendReplyQuote("Use the filler pattern"));
    fireEvent.change(textarea(), { target: { value: "/des" } });
    fireEvent.keyDown(textarea(), { key: "Enter" });
    fireEvent.change(textarea(), { target: { value: `${textarea().value}tighten it` } });
    fireEvent.keyDown(textarea(), { key: "Enter" });

    const replyDraft: StoredReplyDraft = {
      version: 1,
      quotes: [{ before: "Context first", text: "Use the filler pattern" }],
      text: "/deslop tighten it",
    };
    expect(onSendSlashCommand).toHaveBeenCalledExactlyOnceWith(
      "deslop",
      "tighten it\n\nContext first\n\n> Use the filler pattern",
      replyDraft,
    );
    expect(onSend).not.toHaveBeenCalled();
    expect(screen.queryByTestId("composer-reply-quote")).toBeNull();
    expect(textarea()).toHaveValue("");

    const text = serializeReplyDraft(replyDraft);
    act(() =>
      useChatStore.setState({
        failedSendDraft: { conversationId: "conv_test", text, files: [], replyDraft },
      }),
    );
    expect(screen.getByTestId("composer-reply-quote")).toHaveTextContent("Use the filler pattern");
    expect(screen.getByLabelText("Reply text before quote 1")).toHaveValue("Context first");
    expect(textarea()).toHaveValue("/deslop tighten it");
    onSendSlashCommand.mockReturnValueOnce(false);
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(onSendSlashCommand).toHaveBeenLastCalledWith(...onSendSlashCommand.mock.calls[0]!);
    expect(screen.getByTestId("composer-reply-quote")).toHaveTextContent("Use the filler pattern");
    expect(textarea()).toHaveValue("/deslop tighten it");
  });

  it.each([false, true])(
    "carries reply quotes into a side chat opened with /side (quote added while pending: %s)",
    async (addQuoteWhilePending) => {
      setComposerState({
        sessionHarness: "openai-agents",
        sideChatToOpen: null,
        sideChatDrafts: {},
      });
      composerSessionSnapshot.sideChatAllowed = true;
      let finishCreate = () => {};
      vi.spyOn(sessionsApi, "createSideChat").mockImplementation(
        () =>
          new Promise((resolve) => {
            finishCreate = () => resolve({ childSessionId: "conv_side" });
          }),
      );
      const ref = createRef<ComponentRef<typeof Composer>>();
      try {
        renderWithTooltips(<Composer {...composerProps({ permissionLevel: 4 })} ref={ref} />);
        act(() => ref.current?.appendReplyQuote("Use the filler pattern"));
        fireEvent.change(textarea(), { target: { value: "/side why this one?" } });
        fireEvent.keyDown(textarea(), { key: "Enter" });
        if (addQuoteWhilePending) act(() => ref.current?.appendReplyQuote("A later quote"));
        await act(async () => finishCreate());

        expect(useChatStore.getState().sideChatDrafts).toEqual({
          conv_side: "why this one?\n\n> Use the filler pattern",
        });
        const remaining = screen.queryAllByTestId("composer-reply-quote");
        if (addQuoteWhilePending) {
          expect(remaining).toHaveLength(2);
          expect(remaining[1]).toHaveTextContent("A later quote");
        } else {
          expect(remaining).toHaveLength(0);
          expect(textarea()).toHaveValue("");
        }
      } finally {
        composerSessionSnapshot.sideChatAllowed = null;
      }
    },
  );

  it("forks a bare /side typed after a reply quote with the quote as its question", async () => {
    setComposerState({ sessionHarness: "openai-agents", sideChatToOpen: null, sideChatDrafts: {} });
    composerSessionSnapshot.sideChatAllowed = true;
    vi.spyOn(sessionsApi, "createSideChat").mockResolvedValue({ childSessionId: "conv_side" });
    const ref = createRef<ComponentRef<typeof Composer>>();
    try {
      renderWithTooltips(<Composer {...composerProps({ permissionLevel: 4 })} ref={ref} />);
      act(() => ref.current?.appendReplyQuote("Use the filler pattern"));
      fireEvent.change(textarea(), { target: { value: "/si" } });
      fireEvent.keyDown(textarea(), { key: "Enter" });
      expect(textarea()).toHaveValue("/side ");
      fireEvent.keyDown(textarea(), { key: "Enter" });
      await act(async () => {});

      expect(sessionsApi.createSideChat).toHaveBeenCalledOnce();
      expect(useChatStore.getState().sideChatDrafts).toEqual({
        conv_side: "> Use the filler pattern",
      });
      expect(screen.queryByTestId("composer-reply-quote")).toBeNull();
    } finally {
      composerSessionSnapshot.sideChatAllowed = null;
    }
  });

  it("keeps text typed while an unquoted /side is still opening", async () => {
    setComposerState({ sessionHarness: "openai-agents", sideChatToOpen: null, sideChatDrafts: {} });
    composerSessionSnapshot.sideChatAllowed = true;
    let finishCreate = () => {};
    vi.spyOn(sessionsApi, "createSideChat").mockImplementation(
      () =>
        new Promise((resolve) => {
          finishCreate = () => resolve({ childSessionId: "conv_side" });
        }),
    );
    try {
      renderWithTooltips(<Composer {...composerProps({ permissionLevel: 4 })} />);
      fireEvent.change(textarea(), { target: { value: "/side why this one?" } });
      fireEvent.keyDown(textarea(), { key: "Enter" });
      fireEvent.change(textarea(), { target: { value: "A new thought" } });
      await act(async () => finishCreate());

      expect(useChatStore.getState().sideChatDrafts).toEqual({ conv_side: "why this one?" });
      expect(textarea()).toHaveValue("A new thought");
    } finally {
      composerSessionSnapshot.sideChatAllowed = null;
    }
  });

  it("keeps a quoted /side draft when the side chat can't be created", async () => {
    setComposerState({ sessionHarness: "openai-agents", sideChatToOpen: null, sideChatDrafts: {} });
    composerSessionSnapshot.sideChatAllowed = true;
    vi.spyOn(sessionsApi, "createSideChat").mockRejectedValue(new Error("fork failed"));
    const ref = createRef<ComponentRef<typeof Composer>>();
    try {
      renderWithTooltips(<Composer {...composerProps({ permissionLevel: 4 })} ref={ref} />);
      act(() => ref.current?.appendReplyQuote("Use the filler pattern"));
      fireEvent.change(textarea(), { target: { value: "/side why this one?" } });
      fireEvent.keyDown(textarea(), { key: "Enter" });
      await act(async () => {});

      expect(sessionsApi.createSideChat).toHaveBeenCalledOnce();
      expect(useChatStore.getState().sideChatDrafts).toEqual({});
      expect(screen.getByTestId("composer-reply-quote")).toHaveTextContent(
        "Use the filler pattern",
      );
      expect(textarea()).toHaveValue("/side why this one?");
    } finally {
      composerSessionSnapshot.sideChatAllowed = null;
    }
  });

  it.each([
    ["a skill", "/deslop tighten it", "/deslop tighten it"],
    ["a goal", "/GOAL\nship it", "/goal ship it"],
  ])("leads a native session's quoted message with %s", (_kind, typed, command) => {
    setComposerState({
      sessionHarness: "claude-native",
      skills: [{ name: "deslop", description: "Remove AI slop" }],
    });
    const ref = createRef<ComponentRef<typeof Composer>>();
    const props = composerProps({ isNativeWrapper: true, showGoalControl: true });
    render(<Composer {...props} ref={ref} />);
    act(() => ref.current?.appendReplyQuote("Use the filler pattern"));
    fireEvent.change(textarea(), { target: { value: typed } });
    fireEvent.keyDown(textarea(), { key: "Enter" });

    expect(props.onSend).toHaveBeenCalledExactlyOnceWith(
      `${command}\n\n> Use the filler pattern`,
      undefined,
      { version: 1, quotes: [{ before: command, text: "Use the filler pattern" }], text: "" },
    );
  });

  it("keeps a quoted command after the quote when the reply tags a file", () => {
    const ref = createRef<ComponentRef<typeof Composer>>();
    const props = composerProps({ showGoalControl: true });
    useChatStore.setState({ sessionHarness: "codex-native" });
    render(<Composer {...props} ref={ref} />);
    act(() =>
      useChatStore.setState({
        pendingComposerAttachments: [{ path: "src/example.ts", isDir: false }],
      }),
    );
    act(() => ref.current?.appendReplyQuote("Actual card"));
    fireEvent.change(textarea(), { target: { value: "/goal Fix CI" } });
    fireEvent.keyDown(textarea(), { key: "Enter" });

    expect(vi.mocked(props.onSend).mock.calls[0]?.[0]).toBe(
      "[Attached file: src/example.ts] \n\n> Actual card\n\n/goal Fix CI",
    );
  });
});

describe("Composer built-in tint by case", () => {
  afterEach(() => {
    cleanup();
    composerSessionSnapshot.sideChatAllowed = null;
  });

  // Only built-ins the composer runs case-insensitively may tint in another case.
  it.each([
    { harness: "claude-native", text: "/Btw x", token: "/Btw", tinted: false },
    { harness: "claude-native", text: "/btw x", token: "/btw", tinted: true },
    { harness: "codex-native", text: "/Side x", token: "/Side", tinted: false },
    { harness: "codex-native", text: "/side x", token: "/side", tinted: true },
    { harness: "openai-agents", text: "/Side x", token: "/Side", tinted: true },
    { harness: "codex-native", text: "/Goal x", token: "/Goal", tinted: true },
  ])("tints $text on $harness: $tinted", ({ harness, text, token, tinted }) => {
    composerSessionSnapshot.sideChatAllowed = true;
    setComposerState({ conversationId: "conv_case", sessionHarness: harness, skills: [] });
    render(<Composer {...composerProps({ permissionLevel: 4, showGoalControl: true })} />);
    fireEvent.change(textarea(), { target: { value: text } });
    expect(textarea().hasAttribute("data-slash-command")).toBe(tinted);
    expect(screen.queryByText(token, { selector: `.${COMMAND_TOKEN_CLASS}` }) !== null).toBe(
      tinted,
    );
  });
});

describe("Composer built-in tint with message context", () => {
  beforeEach(() => {
    setComposerState({
      conversationId: "conv_case_ctx",
      sessionHarness: "codex-native",
      skills: [],
    });
  });
  afterEach(() => {
    cleanup();
    clearLocalReviewContexts("conv_case_ctx");
  });
  const goalTint = () => screen.queryByText("/Goal", { selector: `.${COMMAND_TOKEN_CLASS}` });

  // A tag or review comment sends `/Goal` as typed, where nothing runs it.
  it.each([
    {
      label: "an inline tag",
      draft: "@src/example.ts",
      add: () =>
        useChatStore.setState({
          pendingComposerAttachments: [{ path: "src/example.ts", isDir: false }],
        }),
    },
    {
      label: "a review comment",
      draft: "/Goal review",
      add: () =>
        requestLocalReviewContext(
          localReviewComment({ id: "goal-review", conversation_id: "conv_case_ctx" }),
        ),
    },
  ])("drops a mixed-case built-in's tint once $label rides along", ({ draft, add }) => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <Composer {...composerProps({ showGoalControl: true })} />
      </QueryClientProvider>,
    );
    fireEvent.change(textarea(), { target: { value: "/Goal review" } });
    expect(goalTint()).not.toBeNull();

    act(add);
    expect(textarea().value).toContain(draft);
    expect(goalTint()).toBeNull();
    expect(textarea()).not.toHaveAttribute("data-slash-command");
  });
});

describe("Composer side-chat entry points", () => {
  beforeEach(() => {
    setComposerState({
      conversationId: "conv_test",
      skills: [],
      sessionHarness: "openai-agents",
      sideChatToOpen: null,
      sideChatDrafts: {},
      sideChatComposers: {},
    });
  });
  afterEach(() => {
    cleanup();
    composerSessionSnapshot.sideChatAllowed = null;
    setOmnigentHostConfig({});
    vi.restoreAllMocks();
  });

  it.each(["success", "failure"])(
    "ignores repeated /side submissions until creation settles (%s)",
    async (outcome) => {
      const analytics = vi.fn();
      setOmnigentHostConfig({ analytics });
      let finishCreation!: () => void;
      const creation = new Promise<{ childSessionId: string }>((resolve, reject) => {
        finishCreation = () => {
          if (outcome === "success") resolve({ childSessionId: "conv_side" });
          else reject(new Error("offline"));
        };
      });
      const createSideChat = vi
        .spyOn(sessionsApi, "createSideChat")
        .mockReturnValueOnce(creation)
        .mockResolvedValue({ childSessionId: "conv_next" });
      const error = vi.spyOn(toast, "error");
      renderWithTooltips(<Composer {...composerProps()} />);
      fireEvent.change(textarea(), { target: { value: "/side question" } });

      act(() => {
        fireEvent.keyDown(textarea(), { key: "Enter" });
        fireEvent.keyDown(textarea(), { key: "Enter" });
        fireEvent.click(screen.getByRole("button", { name: "Send" }));
      });

      expect(createSideChat).toHaveBeenCalledExactlyOnceWith("conv_test");
      expect(
        analytics.mock.calls.filter(([event]) => event.componentId === "chat.composer.send"),
      ).toHaveLength(1);
      expect(textarea()).toHaveValue("/side question");
      expect(useChatStore.getState().sideChatToOpen).toBeNull();
      await act(async () => finishCreation());

      if (outcome === "success") {
        expect(textarea()).toHaveValue("");
        expect(useChatStore.getState().sideChatToOpen).toEqual({
          childId: "conv_side",
          parentId: "conv_test",
        });
        fireEvent.change(textarea(), { target: { value: "/side another question" } });
      } else {
        expect(textarea()).toHaveValue("/side question");
        expect(useChatStore.getState().sideChatToOpen).toBeNull();
        expect(error).toHaveBeenCalledWith("Couldn't start a side chat for this session.");
      }

      fireEvent.keyDown(textarea(), { key: "Enter" });
      await waitFor(() =>
        expect(useChatStore.getState().sideChatToOpen).toEqual({
          childId: "conv_next",
          parentId: "conv_test",
        }),
      );
      expect(createSideChat).toHaveBeenCalledTimes(2);
      expect(textarea()).toHaveValue("");
    },
  );

  it("keeps pending /side creations independent across conversation switches", async () => {
    clearSessionDrafts();
    const finishCreation = new Map<string, () => void>();
    const createSideChat = vi.spyOn(sessionsApi, "createSideChat").mockImplementation(
      (sourceId) =>
        new Promise((resolve) => {
          finishCreation.set(sourceId, () => resolve({ childSessionId: `side_${sourceId}` }));
        }),
    );
    renderWithTooltips(<Composer {...composerProps()} />);
    fireEvent.change(textarea(), { target: { value: "/side first question" } });
    fireEvent.keyDown(textarea(), { key: "Enter" });

    act(() => useChatStore.setState({ conversationId: "conv_other" }));
    fireEvent.change(textarea(), { target: { value: "/side second question" } });
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(createSideChat.mock.calls.map(([sourceId]) => sourceId)).toEqual([
      "conv_test",
      "conv_other",
    ]);

    act(() => useChatStore.setState({ conversationId: "conv_test" }));
    expect(textarea()).toHaveValue("/side first question");
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(createSideChat).toHaveBeenCalledTimes(2);
    await act(async () => finishCreation.get("conv_test")!());

    act(() => useChatStore.setState({ conversationId: "conv_other" }));
    expect(textarea()).toHaveValue("/side second question");
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(createSideChat).toHaveBeenCalledTimes(2);
    await act(async () => finishCreation.get("conv_other")!());
    expect(textarea()).toHaveValue("");
    expect(useChatStore.getState().sideChatToOpen).toEqual({
      childId: "side_conv_other",
      parentId: "conv_other",
    });
  });

  // An admin has owner level, but only the root session's owner starts side chats.
  it.each([
    [true, true],
    [false, false],
  ])("follow the server's side_chat_allowed=%s at owner level", (allowed, offered) => {
    composerSessionSnapshot.sideChatAllowed = allowed;
    renderWithTooltips(<Composer {...composerProps({ permissionLevel: 4 })} />);

    fireEvent.change(textarea(), { target: { value: "/side" } });
    expect(screen.queryByTestId("slash-menu-item-side") !== null).toBe(offered);
    fireEvent.change(textarea(), { target: { value: "" } });
    fireEvent.keyDown(screen.getByRole("button", { name: "Add" }), { key: "ArrowDown" });
    expect(screen.queryByTestId("composer-side-chat-action") !== null).toBe(offered);
  });

  it("opens a focused pending tab after the add menu closes", async () => {
    const authenticatedFetch = vi
      .spyOn(identity, "authenticatedFetch")
      .mockImplementation(() => new Promise<Response>(() => {}));
    composerSessionSnapshot.sideChatAllowed = true;
    renderWithTooltips(<Composer {...composerProps({ permissionLevel: 4 })} />);

    fireEvent.keyDown(screen.getByRole("button", { name: "Add" }), { key: "ArrowDown" });
    fireEvent.click(screen.getByTestId("composer-side-chat-action"));

    await waitFor(() => expect(useChatStore.getState().sideChatToOpen).not.toBeNull());
    const { sideChatToOpen, sideChatComposers, sideChatDrafts } = useChatStore.getState();
    expect(sideChatToOpen).toEqual({
      childId: expect.stringMatching(/^pending:/),
      parentId: "conv_test",
    });
    expect(sideChatComposers[sideChatToOpen!.childId]).toMatchObject({ autoFocus: true });
    expect(sideChatDrafts[sideChatToOpen!.childId]).toBeUndefined();
    expect(textarea()).toHaveValue("");
    expect(authenticatedFetch).not.toHaveBeenCalled();
  });

  it("does not open a side chat after its parent changes while the menu closes", async () => {
    composerSessionSnapshot.sideChatAllowed = true;
    renderWithTooltips(<Composer {...composerProps({ permissionLevel: 4 })} />);
    const trigger = screen.getByRole("button", { name: "Add" });
    fireEvent.keyDown(trigger, { key: "ArrowDown" });
    const restoredTriggerFocus = vi.fn();
    trigger.addEventListener("focus", restoredTriggerFocus);

    try {
      fireEvent.click(screen.getByTestId("composer-side-chat-action"));
      act(() => useChatStore.setState({ conversationId: "conv_other" }));
      await waitFor(() => expect(restoredTriggerFocus).toHaveBeenCalled());
      await act(
        () =>
          new Promise<void>((resolve) => {
            requestAnimationFrame(() => resolve());
          }),
      );

      expect(useChatStore.getState().sideChatToOpen).toBeNull();
      expect(useChatStore.getState().sideChatComposers).toEqual({});
    } finally {
      trigger.removeEventListener("focus", restoredTriggerFocus);
    }
  });

  it.each([
    { harness: "codex-native", isNativeWrapper: true, status: "idle" },
    { harness: "codex-native", isNativeWrapper: true, status: "streaming" },
    { harness: "claude-native", isNativeWrapper: true, status: "idle" },
    { harness: "claude-native", isNativeWrapper: true, status: "streaming" },
    { harness: "openai-agents", isNativeWrapper: false, status: "idle" },
    { harness: "openai-agents", isNativeWrapper: false, status: "streaming" },
  ] as const)(
    "opens a pending side chat for a bare command on $harness while $status",
    ({ harness, isNativeWrapper, status }) => {
      useChatStore.setState({ sessionHarness: harness });
      composerSessionSnapshot.sideChatAllowed = true;
      const onSend = vi.fn();
      const createSideChat = vi.spyOn(sessionsApi, "createSideChat");
      renderWithTooltips(
        <Composer
          {...composerProps({
            onSend,
            status,
            isWorking: status === "streaming",
            isNativeWrapper,
            permissionLevel: 4,
          })}
        />,
      );

      act(() => textarea().focus());
      fireEvent.change(textarea(), { target: { value: "/side" } });
      expect(screen.getByTestId("slash-menu-item-side")).toBeInTheDocument();
      fireEvent.keyDown(textarea(), { key: "Enter" });
      expect(textarea()).toHaveValue("/side ");
      expect(screen.queryByTestId("slash-menu-item-side")).toBeNull();
      fireEvent.keyDown(textarea(), { key: "Enter" });

      const { sideChatToOpen, sideChatComposers } = useChatStore.getState();
      expect(sideChatToOpen).toEqual({
        childId: expect.stringMatching(/^pending:/),
        parentId: "conv_test",
      });
      expect(sideChatComposers[sideChatToOpen!.childId]).toMatchObject({ autoFocus: true });
      expect(textarea()).not.toHaveFocus();
      expect(textarea()).toHaveValue("");
      expect(onSend).not.toHaveBeenCalled();
      expect(createSideChat).not.toHaveBeenCalled();
    },
  );

  // Generic harnesses read the command case-insensitively; Codex's native fork stays exact.
  it("opens a pending side chat for a bare uppercase command on a generic harness", () => {
    composerSessionSnapshot.sideChatAllowed = true;
    const onSend = vi.fn();
    const createSideChat = vi.spyOn(sessionsApi, "createSideChat");
    renderWithTooltips(<Composer {...composerProps({ onSend, permissionLevel: 4 })} />);

    fireEvent.change(textarea(), { target: { value: "/SIDE " } });
    fireEvent.keyDown(textarea(), { key: "Enter" });

    const { sideChatToOpen, sideChatComposers } = useChatStore.getState();
    expect(sideChatToOpen).toEqual({
      childId: expect.stringMatching(/^pending:/),
      parentId: "conv_test",
    });
    expect(sideChatComposers[sideChatToOpen!.childId]).toMatchObject({ autoFocus: true });
    expect(textarea()).toHaveValue("");
    expect(onSend).not.toHaveBeenCalled();
    expect(createSideChat).not.toHaveBeenCalled();
  });

  it("moves focus from the composer to the side chat a /side question opens", async () => {
    composerSessionSnapshot.sideChatAllowed = true;
    vi.spyOn(sessionsApi, "createSideChat").mockResolvedValue({ childSessionId: "conv_side" });
    renderWithTooltips(<Composer {...composerProps({ permissionLevel: 4 })} />);
    act(() => textarea().focus());

    fireEvent.change(textarea(), { target: { value: "/side why this one?" } });
    fireEvent.keyDown(textarea(), { key: "Enter" });
    await waitFor(() => expect(useChatStore.getState().sideChatToOpen).not.toBeNull());

    expect(useChatStore.getState().sideChatComposers.conv_side).toMatchObject({ autoFocus: true });
    expect(textarea()).not.toHaveFocus();
    expect(textarea()).toHaveValue("");
  });

  it("keeps focus in the composer when the user types while a /side question opens", async () => {
    composerSessionSnapshot.sideChatAllowed = true;
    let finishCreate = () => {};
    vi.spyOn(sessionsApi, "createSideChat").mockImplementation(
      () =>
        new Promise((resolve) => {
          finishCreate = () => resolve({ childSessionId: "conv_side" });
        }),
    );
    renderWithTooltips(<Composer {...composerProps({ permissionLevel: 4 })} />);
    act(() => textarea().focus());

    fireEvent.change(textarea(), { target: { value: "/side why this one?" } });
    fireEvent.keyDown(textarea(), { key: "Enter" });
    fireEvent.change(textarea(), { target: { value: "A new thought" } });
    await act(async () => finishCreate());

    expect(useChatStore.getState().sideChatToOpen).toEqual({
      childId: "conv_side",
      parentId: "conv_test",
    });
    expect(useChatStore.getState().sideChatComposers.conv_side).toBeUndefined();
    expect(textarea()).toHaveFocus();
  });

  it.each(["slash menu", "add menu"])(
    "opens a native side chat when the %s fills a bare command",
    async (entryPoint) => {
      useChatStore.setState({ sessionHarness: "codex-native" });
      composerSessionSnapshot.sideChatAllowed = true;
      const onSend = vi.fn();
      renderWithTooltips(
        <Composer {...composerProps({ onSend, isNativeWrapper: true, permissionLevel: 4 })} />,
      );

      if (entryPoint === "slash menu") {
        fireEvent.change(textarea(), { target: { value: "/side" } });
        fireEvent.click(screen.getByTestId("slash-menu-item-side"));
      } else {
        fireEvent.keyDown(screen.getByRole("button", { name: "Add" }), { key: "ArrowDown" });
        fireEvent.click(screen.getByTestId("composer-side-chat-action"));
        await waitFor(() => expect(textarea()).toHaveFocus());
      }
      expect(textarea()).toHaveValue("/side ");
      fireEvent.keyDown(textarea(), { key: "Enter" });

      const { sideChatToOpen, sideChatComposers } = useChatStore.getState();
      expect(sideChatToOpen).toEqual({
        childId: expect.stringMatching(/^pending:/),
        parentId: "conv_test",
      });
      expect(sideChatComposers[sideChatToOpen!.childId]).toMatchObject({ autoFocus: true });
      expect(textarea()).toHaveValue("");
      expect(onSend).not.toHaveBeenCalled();
    },
  );

  it.each(["idle", "streaming"] as const)(
    "keeps native /side questions on the fork path while %s",
    (status) => {
      useChatStore.setState({ sessionHarness: "codex-native" });
      composerSessionSnapshot.sideChatAllowed = true;
      const onSend = vi.fn();
      renderWithTooltips(
        <Composer
          {...composerProps({
            onSend,
            status,
            isWorking: status === "streaming",
            isNativeWrapper: true,
            permissionLevel: 4,
          })}
        />,
      );

      fireEvent.change(textarea(), { target: { value: "/side What changed?" } });
      fireEvent.keyDown(textarea(), { key: "Enter" });

      expect(onSend).toHaveBeenCalledExactlyOnceWith("/side What changed?", undefined);
      expect(useChatStore.getState().sideChatToOpen).toBeNull();
      expect(textarea()).toHaveValue("");
    },
  );

  it("focuses the native side-chat question after the add menu closes", async () => {
    const user = userEvent.setup();
    useChatStore.setState({ sessionHarness: "codex-native" });
    composerSessionSnapshot.sideChatAllowed = true;
    renderWithTooltips(<Composer {...composerProps({ permissionLevel: 4 })} />);
    fireEvent.keyDown(screen.getByRole("button", { name: "Add" }), { key: "ArrowDown" });
    fireEvent.click(screen.getByTestId("composer-side-chat-action"));

    await waitFor(() => expect(textarea()).toHaveValue("/side "));
    expect(textarea()).toHaveFocus();
    await user.keyboard("question");
    expect(textarea()).toHaveValue("/side question");
  });
});

describe("Composer workflow entry point", () => {
  afterEach(cleanup);

  function renderWithWorkflows(ui: ReactElement, enabled = true) {
    return renderWithTooltips(
      <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, features: { workflows: enabled } }}>
        {ui}
      </CapabilitiesProvider>,
    );
  }

  it("hides workflow actions and commands when the server disables workflows", () => {
    setComposerState({
      conversationId: "conv_test",
      sessionHarness: "openai-agents",
      skills: [
        { name: "workflow", description: "Run a workflow" },
        { name: "save-workflow", description: "Save a workflow" },
      ],
    });
    renderWithWorkflows(<Composer {...composerProps()} />, false);
    fireEvent.keyDown(screen.getByRole("button", { name: "Add" }), { key: "ArrowDown" });
    expect(screen.queryByTestId("composer-workflow-action")).toBeNull();
    expect(useSessionTasksActions.getState().startWorkflow.conv_test).toBeUndefined();
    expect(useSessionTasksActions.getState().saveWorkflow.conv_test).toBeUndefined();
  });

  const workflowSkills = [{ name: "workflow", description: "Plan and run a multi-step workflow" }];

  async function runWorkflowFromMenu(description: string, { reviewPlanFirst = true } = {}) {
    fireEvent.keyDown(screen.getByRole("button", { name: "Add" }), { key: "ArrowDown" });
    fireEvent.click(screen.getByTestId("composer-workflow-action"));
    fireEvent.change(await screen.findByTestId("workflow-dialog-description"), {
      target: { value: description },
    });
    if (!reviewPlanFirst) fireEvent.click(screen.getByTestId("workflow-dialog-review-plan"));
    fireEvent.click(screen.getByTestId("workflow-dialog-run"));
  }

  it("sends the workflow skill from its dialog and leaves the draft alone", async () => {
    setComposerState({
      conversationId: "conv_test",
      sessionHarness: "openai-agents",
      skills: workflowSkills,
    });
    const handlers = { onSend: vi.fn(), onSendSlashCommand: vi.fn(), onStop: vi.fn() };
    renderWithWorkflows(<Composer {...composerProps(handlers)} />);
    fireEvent.change(textarea(), { target: { value: "an unrelated draft" } });

    await runWorkflowFromMenu("Add retries");

    expect(handlers.onSendSlashCommand).toHaveBeenCalledWith(
      "workflow",
      `Add retries\n\n${REVIEW_PLAN_FIRST}`,
    );
    expect(handlers.onSend).not.toHaveBeenCalled();
    expect(handlers.onStop).not.toHaveBeenCalled();
    expect(textarea().value).toBe("an unrelated draft");
  });

  it("sends a native session's workflow as text in its CLI's prefix", async () => {
    setComposerState({
      conversationId: "conv_test",
      sessionHarness: "codex-native",
      skills: workflowSkills,
    });
    const onSend = vi.fn();
    renderWithWorkflows(<Composer {...composerProps({ onSend })} />);

    await runWorkflowFromMenu("Add retries", { reviewPlanFirst: false });

    expect(onSend).toHaveBeenCalledWith("$workflow Add retries");
  });

  it("holds a workflow while the session is offline", async () => {
    setComposerState({
      conversationId: "conv_test",
      sessionHarness: "openai-agents",
      skills: workflowSkills,
    });
    const onSendSlashCommand = vi.fn();
    renderWithWorkflows(<Composer {...composerProps({ onSendSlashCommand, unreachable: true })} />);

    await runWorkflowFromMenu("Add retries");

    expect(
      screen.getByText("The session is offline. Reconnect it to run a workflow."),
    ).toBeInTheDocument();
    expect(screen.getByTestId("workflow-dialog-run")).toBeDisabled();
    expect(onSendSlashCommand).not.toHaveBeenCalled();
  });

  it("opens the Tasks tab's choice in the dialog: a new workflow's text, or a saved workflow", async () => {
    setComposerState({
      conversationId: "conv_test",
      sessionHarness: "openai-agents",
      skills: workflowSkills,
    });
    const onSendSlashCommand = vi.fn();
    renderWithWorkflows(<Composer {...composerProps({ onSendSlashCommand })} />);
    const startWorkflow = useSessionTasksActions.getState().startWorkflow.conv_test;

    act(() => startWorkflow?.("Bump deps"));
    expect(await screen.findByTestId("workflow-dialog-description")).toHaveValue("Bump deps");
    fireEvent.keyDown(screen.getByTestId("workflow-dialog-description"), { key: "Escape" });
    await waitFor(() => expect(screen.queryByTestId("workflow-dialog")).toBeNull());

    const workflow = {
      id: "a".repeat(32),
      name: "Triage flaky tests",
      description: "Finds and fixes flaky tests.",
    };
    act(() => startWorkflow?.("", workflow));
    expect(
      await screen.findByRole("heading", { name: "Run Triage flaky tests" }),
    ).toBeInTheDocument();
    fireEvent.change(screen.getByTestId("workflow-dialog-description"), {
      target: { value: "The upload tests" },
    });
    fireEvent.click(screen.getByTestId("workflow-dialog-run"));
    expect(onSendSlashCommand).toHaveBeenCalledWith(
      "workflow",
      `Run the saved workflow "Triage flaky tests" (ID ${workflow.id}).\n\nThe upload tests`,
    );
  });

  it("runs or continues a task for the Tasks tab, or says why it can't", () => {
    setComposerState({ conversationId: "conv_test", sessionHarness: "openai-agents", skills: [] });
    const onSend = vi.fn();
    const error = vi.spyOn(toast, "error");
    const { rerender } = renderWithWorkflows(<Composer {...composerProps({ onSend })} />);

    const taskAction = (action: "run" | "continue" | "proceed", name: string) =>
      act(() => useSessionTasksActions.getState().taskAction.conv_test?.(action, name));
    taskAction("continue", "Run the tests");
    expect(onSend).toHaveBeenLastCalledWith(taskActionMessage("continue", "Run the tests"));
    taskAction("run", "Ship it");
    expect(onSend).toHaveBeenLastCalledWith(taskActionMessage("run", "Ship it"));
    taskAction("proceed", "Approve the deploy");
    expect(onSend).toHaveBeenLastCalledWith(taskActionMessage("proceed", "Approve the deploy"));

    rerender(
      <TooltipProvider>
        <Composer {...composerProps({ onSend, unreachable: true })} />
      </TooltipProvider>,
    );
    taskAction("run", "Ship it");
    expect(error).toHaveBeenCalledWith("The session is offline. Reconnect it to run the task.");
    taskAction("proceed", "Approve the deploy");
    expect(error).toHaveBeenCalledWith(
      "The session is offline. Reconnect it to continue the task.",
    );
    expect(onSend).toHaveBeenCalledTimes(3);
    error.mockRestore();
  });

  it("continues the plan for the Tasks tab's play button, or says why it can't", () => {
    setComposerState({ conversationId: "conv_test", sessionHarness: "openai-agents", skills: [] });
    const onSend = vi.fn();
    const error = vi.spyOn(toast, "error");
    const { rerender } = renderWithWorkflows(<Composer {...composerProps({ onSend })} />);

    const continuePlan = (planName: string | null) =>
      act(() => useSessionTasksActions.getState().continuePlan.conv_test?.(planName));
    continuePlan("Ship the fix");
    expect(onSend).toHaveBeenLastCalledWith(continuePlanMessage("Ship the fix"));

    rerender(
      <TooltipProvider>
        <Composer {...composerProps({ onSend, unreachable: true })} />
      </TooltipProvider>,
    );
    continuePlan(null);
    expect(error).toHaveBeenCalledWith(
      "The session is offline. Reconnect it to continue the plan.",
    );
    expect(onSend).toHaveBeenCalledTimes(1);
    error.mockRestore();
  });

  it.each([true, false])(
    "asks the main agent to stop the workflow without clearing a draft (main turn active: %s)",
    async (isWorking) => {
      const original = useChatStore.getState();
      const queued = [{ queueId: "q_held", text: "Later work", conversationId: "conv_test" }];
      setComposerState({
        conversationId: "conv_test",
        sessionHarness: "openai-agents",
        skills: [],
        status: isWorking ? "streaming" : "idle",
        sessionStatus: "running",
        queuedMessages: queued,
      });
      writeAlwaysSteer(false);
      const fetchMessage = vi.spyOn(globalThis, "fetch").mockImplementation(
        async () =>
          new Response(JSON.stringify({ queued: true, item_id: "stop_message" }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          }),
      );
      const stopRequests = () =>
        fetchMessage.mock.calls.filter(
          ([url, options]) => url === "/v1/sessions/conv_test/events" && options?.method === "POST",
        );
      onTestFinished(() => {
        fetchMessage.mockRestore();
        localStorage.clear();
        useChatStore.setState({
          queuedMessages: original.queuedMessages,
          status: original.status,
          sessionStatus: original.sessionStatus,
        });
        usePlanStops.setState({ requests: {}, settledStops: {} });
      });
      const onStop = vi.fn();
      const onSend = vi.fn(enqueueFromComposer);
      const error = vi.spyOn(toast, "error");
      const { rerender } = renderWithWorkflows(
        <Composer {...composerProps({ onStop, onSend, isWorking })} />,
      );
      fireEvent.change(textarea(), { target: { value: "An unsent note" } });
      act(() => useSessionTasksActions.getState().stopWork.conv_test?.());
      // The run shows as stopping from the click, and still once the session takes the message.
      expect(usePlanStops.getState().requests.conv_test).toMatchObject({ sent: false });
      await waitFor(() =>
        expect(fetchMessage).toHaveBeenCalledWith(
          "/v1/sessions/conv_test/events",
          expect.objectContaining({ method: "POST" }),
        ),
      );
      await waitFor(() =>
        expect(usePlanStops.getState().requests.conv_test).toMatchObject({ sent: true }),
      );
      expect(JSON.parse(stopRequests()[0]![1]!.body as string)).toMatchObject({
        type: "message",
        data: { role: "user", content: [{ type: "input_text", text: stopPlanMessage(null) }] },
      });
      expect(onSend).not.toHaveBeenCalled();
      expect(useChatStore.getState().queuedMessages).toEqual(queued);
      expect(onStop).not.toHaveBeenCalled();
      expect(textarea().value).toBe("An unsent note");

      rerender(
        <TooltipProvider>
          <Composer {...composerProps({ onStop, onSend, isWorking, unreachable: true })} />
        </TooltipProvider>,
      );
      act(() => useSessionTasksActions.getState().stopWork.conv_test?.());
      expect(error).toHaveBeenCalledWith(
        "The session is offline. Reconnect it to stop the workflow.",
      );
      expect(stopRequests()).toHaveLength(1);
      expect(onStop).not.toHaveBeenCalled();
      error.mockRestore();
    },
  );

  it.each([
    {
      reply: { error: { message: "The session is offline." } },
      status: 503,
      message: "The session is offline.",
    },
    {
      reply: { queued: false, denied: true },
      status: 200,
      message: "A policy blocked the message.",
    },
  ])("restores Stop when the stop message fails, with the error: $message", async (failure) => {
    setComposerState({
      conversationId: "conv_test",
      sessionHarness: "openai-agents",
      skills: [],
      sessionStatus: "running",
    });
    const fetchMessage = vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(JSON.stringify(failure.reply), {
        status: failure.status,
        headers: { "Content-Type": "application/json" },
      }),
    );
    const error = vi.spyOn(toast, "error");
    onTestFinished(() => {
      fetchMessage.mockRestore();
      error.mockRestore();
      usePlanStops.setState({ requests: {}, settledStops: {} });
    });
    renderWithWorkflows(<Composer {...composerProps()} />);

    act(() => useSessionTasksActions.getState().stopWork.conv_test?.());
    expect(usePlanStops.getState().requests.conv_test).toMatchObject({ sent: false });
    await waitFor(() => expect(error).toHaveBeenCalledWith(failure.message));
    expect(error).toHaveBeenCalledOnce();
    expect(usePlanStops.getState().requests.conv_test).toBeUndefined();
  });

  it("opens the dialog for the Tasks tab's empty state", async () => {
    setComposerState({
      conversationId: "conv_test",
      sessionHarness: "openai-agents",
      skills: workflowSkills,
    });
    renderWithWorkflows(<Composer {...composerProps()} />);

    act(() => useSessionTasksActions.getState().startWorkflow.conv_test?.());

    expect(await screen.findByTestId("workflow-dialog")).toBeInTheDocument();
  });

  it("is absent when the session has no workflow skill", () => {
    setComposerState({ conversationId: "conv_test", sessionHarness: "openai-agents", skills: [] });
    renderWithWorkflows(<Composer {...composerProps()} />);
    fireEvent.keyDown(screen.getByRole("button", { name: "Add" }), { key: "ArrowDown" });
    expect(screen.queryByTestId("composer-workflow-action")).toBeNull();
  });
});

// The page's space quote consumer, wired as ChatPage wires it, with the real composer.
function SpaceQuoteHarness({
  composer,
  permissionPending,
}: {
  composer: Parameters<typeof Composer>[0];
  permissionPending: boolean;
}) {
  const ref = useRef<ComponentRef<typeof Composer>>(null);
  useSpaceComposerQuotes("conv_test", (quote) =>
    takeSpaceComposerQuote(quote, {
      permissionPending,
      composerReadOnly: false,
      showTerminal: false,
      showChat: () => {},
      composer: ref.current,
      sideChat: true,
    }),
  );
  return <Composer {...composer} ref={ref} />;
}

describe("space quotes in the composer", () => {
  beforeEach(() => {
    clearSessionDrafts();
    localStorage.clear();
    resetSpaceComposerQuotes();
    setComposerState({
      conversationId: "conv_test",
      skills: [],
      blocks: [],
      failedSendDraft: null,
      queuedMessages: [],
      sessionHarness: "codex-native",
      sideChatToOpen: null,
      sideChatDrafts: {},
      sideChatComposers: {},
      sideChatSelectionTarget: null,
    });
  });

  afterEach(() => {
    cleanup();
    clearSessionDrafts();
    resetSpaceComposerQuotes();
    vi.restoreAllMocks();
  });

  it("waits while permissions load, then takes a quote in a session that has none", () => {
    // A server with permissions off loads every session with no level at all.
    const composer = composerProps({ permissionLevel: null });
    const view = render(<SpaceQuoteHarness composer={composer} permissionPending />);
    act(() => queueSpaceComposerQuote("conv_test", "reply", "Quoted from a space"));
    expect(screen.queryByTestId("composer-reply-quote")).toBeNull();

    view.rerender(<SpaceQuoteHarness composer={composer} permissionPending={false} />);
    expect(screen.getByTestId("composer-reply-quote")).toHaveTextContent("Quoted from a space");
  });

  it("takes a quote once a Quick Answer closes, without the page re-rendering", () => {
    useChatStore.setState({ btwSidechat: { question: "q", answer: "a", truncated: false } });
    render(<SpaceQuoteHarness composer={composerProps()} permissionPending={false} />);
    act(() => queueSpaceComposerQuote("conv_test", "reply", "Quoted from a space"));
    expect(screen.queryByTestId("composer-reply-quote")).toBeNull();

    // Only the composer sees the overlay close; the harness is not re-rendered by the test.
    act(() => useChatStore.setState({ btwSidechat: null }));
    expect(screen.getAllByTestId("composer-reply-quote")).toHaveLength(1);
    expect(screen.getByTestId("composer-reply-quote")).toHaveTextContent("Quoted from a space");
  });

  it("keeps a side-chat quote while offline and opens one side chat once reachable", () => {
    const offline = composerProps({ unreachable: true });
    const view = render(<SpaceQuoteHarness composer={offline} permissionPending={false} />);
    act(() => queueSpaceComposerQuote("conv_test", "side_chat", "Ask about this"));
    expect(useChatStore.getState().sideChatToOpen).toBeNull();

    const openSideChat = vi.spyOn(useChatStore.getState(), "openSideChatWithDraft");
    view.rerender(<SpaceQuoteHarness composer={composerProps()} permissionPending={false} />);
    const { sideChatToOpen, sideChatDrafts } = useChatStore.getState();
    expect(sideChatDrafts[sideChatToOpen!.childId]).toBe("Ask about this");
    // Later renders find nothing left to add.
    view.rerender(<SpaceQuoteHarness composer={composerProps()} permissionPending={false} />);
    expect(openSideChat).toHaveBeenCalledTimes(1);
  });
});

describe("Composer startSideChat (text-select → Ask in side chat)", () => {
  beforeEach(() => {
    clearSessionDrafts();
    localStorage.clear();
    setComposerState({
      conversationId: "conv_test",
      skills: [],
      blocks: [],
      failedSendDraft: null,
      queuedMessages: [],
      sessionHarness: "codex-native",
      sideChatToOpen: null,
      sideChatDrafts: {},
      sideChatComposers: {},
      sideChatSelectionTarget: null,
    });
  });

  afterEach(() => {
    cleanup();
    clearSessionDrafts();
    vi.restoreAllMocks();
  });

  it("opens a pending side-chat tab quoting the selection, leaving the main composer empty", () => {
    const ref = createRef<ComponentRef<typeof Composer>>();
    render(<Composer {...composerProps()} ref={ref} />);

    act(() => ref.current?.startSideChat("restore the row on failure"));

    const { sideChatToOpen, sideChatDrafts } = useChatStore.getState();
    expect(sideChatToOpen?.parentId).toBe("conv_test");
    expect(sideChatToOpen?.childId).toMatch(/^pending:/);
    expect(sideChatDrafts[sideChatToOpen!.childId]).toBe("restore the row on failure");
    expect(textarea()).toHaveValue("");
    expect(screen.queryByTestId("composer-reply-quote")).not.toBeInTheDocument();
  });

  it.each(["pending:visible", "conv_side"])(
    "adds selections to visible side chat %s",
    (childId) => {
      useChatStore.setState({
        sideChatSelectionTarget: { childId, parentId: "conv_test" },
        sideChatComposers: { [childId]: { text: "my question", files: [] } },
      });
      const ref = createRef<ComponentRef<typeof Composer>>();
      render(<Composer {...composerProps()} ref={ref} />);

      act(() => ref.current?.startSideChat("first selection"));
      act(() =>
        useChatStore.getState().updateSideChatComposer(childId, (current) => ({
          ...current,
          text: "first answer",
        })),
      );
      act(() => ref.current?.startSideChat("second selection"));

      expect(useChatStore.getState().sideChatToOpen).toBeNull();
      expect(useChatStore.getState().sideChatComposers[childId]).toEqual({
        text: "",
        files: [],
        quotes: [
          { id: expect.any(String), before: "my question", text: "first selection" },
          { id: expect.any(String), before: "first answer", text: "second selection" },
        ],
      });
      expect(textarea()).toHaveValue("");
    },
  );

  it("interleaves replies to parent selections before starting a side chat", () => {
    const onStart = vi.fn().mockResolvedValue(undefined);
    const ref = createRef<ComponentRef<typeof Composer>>();
    render(<Composer {...composerProps()} ref={ref} />);
    act(() => ref.current?.startSideChat("First passage"));
    const childId = useChatStore.getState().sideChatToOpen!.childId;
    const pane = (
      <QueryClientProvider client={new QueryClient()}>
        <SideChatPane childId={childId} selectionParentId="conv_test" onStart={onStart} />
      </QueryClientProvider>
    );
    const view = render(pane);
    fireEvent.change(screen.getByTestId("side-chat-input"), {
      target: { value: "First answer" },
    });
    act(() => ref.current?.startSideChat("Second passage"));
    const between = screen.getByRole("textbox", { name: "Reply text before quote 2" });
    expect(between).toHaveValue("First answer");
    fireEvent.change(between, { target: { value: "Edited first answer" } });
    fireEvent.change(screen.getByTestId("side-chat-input"), {
      target: { value: "Second answer" },
    });
    view.unmount();
    render(pane);
    fireEvent.click(screen.getByTestId("side-chat-send"));
    expect(onStart).toHaveBeenCalledExactlyOnceWith(
      "> First passage\n\nEdited first answer\n\n> Second passage\n\nSecond answer",
    );
  });

  it("keeps a selection made during side-chat creation in a new pending tab", async () => {
    let resolveStart!: () => void;
    const onStart = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          resolveStart = resolve;
        }),
    );
    const ref = createRef<ComponentRef<typeof Composer>>();
    render(<Composer {...composerProps()} ref={ref} />);
    const queryClient = new QueryClient();
    const pane = (id: string) => (
      <QueryClientProvider client={queryClient}>
        <SideChatPane key={id} childId={id} selectionParentId="conv_test" onStart={onStart} />
      </QueryClientProvider>
    );
    const view = render(pane("pending:starting"));
    fireEvent.change(screen.getByTestId("side-chat-input"), {
      target: { value: "First question" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Send side question" }));

    // Switching tabs or moving to the mobile drawer must keep the start lock.
    view.unmount();
    const remounted = render(pane("pending:starting"));
    act(() => ref.current?.startSideChat("A second passage"));
    const newId = useChatStore.getState().sideChatToOpen!.childId;
    expect(newId).not.toBe("pending:starting");
    expect(newId).toMatch(/^pending:/);
    remounted.rerender(pane(newId));
    expect(screen.getByTestId("composer-reply-quote")).toHaveTextContent("A second passage");

    await act(async () => resolveStart());

    expect(onStart).toHaveBeenCalledExactlyOnceWith("First question");
    expect(screen.getByTestId("composer-reply-quote")).toHaveTextContent("A second passage");
    expect(screen.getByTestId("side-chat-input")).toBeEnabled();
    expect(useChatStore.getState().sideChatDrafts[newId]).toBe("A second passage");
  });

  it("does not add selections to another parent's side chat", () => {
    useChatStore.setState({ sideChatSelectionTarget: { childId: "conv_side", parentId: "other" } });
    const ref = createRef<ComponentRef<typeof Composer>>();
    render(<Composer {...composerProps()} ref={ref} />);
    act(() => ref.current?.startSideChat("selection"));
    expect(useChatStore.getState().sideChatToOpen?.childId).toMatch(/^pending:/);
    expect(useChatStore.getState().sideChatComposers.conv_side).toBeUndefined();
  });

  it.each([
    { disabled: true },
    { permissionLevel: 1 },
    { readOnlyReason: "Read-only session" },
    { unreachable: true },
  ])("does nothing on a disabled composer: %j", (overrides) => {
    const ref = createRef<ComponentRef<typeof Composer>>();
    render(<Composer {...composerProps(overrides)} ref={ref} />);
    act(() => ref.current?.startSideChat("selected text"));
    expect(useChatStore.getState().sideChatToOpen).toBeNull();
  });
});

// Attaching a file via the paperclip button routes through the hidden file
// <input>, whose click (and the OS file dialog) pulls focus off the composer.
// The change handler must hand focus back so the user can keep typing the
// message that goes with the attachment — without this the caret is lost and
// the next keystroke does nothing until the chat box is clicked again.
describe("Composer file-attachment focus", () => {
  beforeEach(() => {
    setComposerState({ conversationId: "conv_test", skills: [] });
    // Drafts persist per conversation: without this, a file attached by one
    // test is restored into the next one's composer.
    clearSessionDrafts();
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  /** The hidden attachment file <input> (the paperclip button proxies to it). */
  function fileInput(): HTMLInputElement {
    const el = document.querySelector('input[type="file"]') as HTMLInputElement | null;
    if (!el) throw new Error("file input not found");
    return el;
  }

  it("keeps the file input laid out inside the + trigger's wrapper, invisible and out of the way", async () => {
    render(<Composer {...composerProps()} />);
    const trigger = screen.getByRole("button", { name: "Add" });
    const input = fileInput();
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

  it("offers and accepts any file when the server delivers all types as files", () => {
    render(
      <CapabilitiesProvider
        info={{
          ...FALLBACK_SERVER_INFO,
          filesystem_attachments: { extensions: [".zip"], all_types: true },
        }}
      >
        <Composer {...composerProps()} />
      </CapabilitiesProvider>,
    );
    expect(fileInput().hasAttribute("accept")).toBe(false);

    const trace = new File([new Uint8Array(4)], "trace.gz", { type: "application/gzip" });
    fireEvent.change(fileInput(), { target: { files: [trace] } });

    expect(screen.getByText("trace.gz")).toBeTruthy();
    expect(screen.queryByText(/can't be attached/)).toBeNull();
  });

  it("focuses the textarea after a file is attached", () => {
    render(<Composer {...composerProps()} />);
    const ta = textarea();
    // The mount effect focuses on conversation bind; blur so the assertion
    // proves the attach handler re-focused, not the leftover mount focus.
    ta.blur();
    expect(document.activeElement).not.toBe(ta);

    const file = new File([new Uint8Array(10)], "shot.png", { type: "image/png" });
    fireEvent.change(fileInput(), { target: { files: [file] } });

    expect(document.activeElement).toBe(ta);
  });

  it("marks the textarea with data-has-draft for an attachment-only draft", () => {
    // The approve hotkey's drafting guard only sees the focused element, so
    // the composer must advertise non-text drafts (attachments, mentions) on
    // the textarea itself — with an empty value, an attached file is still a
    // sendable draft, and Cmd/Ctrl+Enter must read as send intent there.
    render(<Composer {...composerProps()} />);
    const ta = textarea();
    expect(ta.getAttribute("data-has-draft")).toBeNull();

    const file = new File([new Uint8Array(10)], "shot.png", { type: "image/png" });
    fireEvent.change(fileInput(), { target: { files: [file] } });

    expect(ta.value).toBe("");
    expect(ta.getAttribute("data-has-draft")).toBe("true");
  });

  it("does not focus the textarea when the attachment is rejected", () => {
    // An unsupported type is dropped by validateAttachments, so no file is
    // added — and with nothing attached there's no reason to yank focus back.
    render(<Composer {...composerProps()} />);
    const ta = textarea();
    ta.blur();
    expect(document.activeElement).not.toBe(ta);

    const bad = new File([new Uint8Array(10)], "clip.avi", { type: "video/x-msvideo" });
    fireEvent.change(fileInput(), { target: { files: [bad] } });

    expect(document.activeElement).not.toBe(ta);
  });

  // The drop target is the chat column (``[data-chat-surface]``, SessionLayout),
  // which the composer resolves from its own card. Unhandled, a drop on the
  // transcript makes the browser navigate away to render the file.
  it("attaches a file dropped elsewhere in the chat column", () => {
    render(
      <div data-chat-surface>
        <div data-testid="transcript">transcript</div>
        <Composer {...composerProps()} />
      </div>,
    );
    const transcript = screen.getByTestId("transcript");
    // ``types`` is the only file signal available mid-drag.
    fireEvent.dragEnter(transcript, { dataTransfer: { types: ["Files"], files: [] } });
    expect(screen.getByTestId("file-drop-overlay")).toBeTruthy();

    const file = new File([new Uint8Array(10)], "shot.png", { type: "image/png" });
    fireEvent.drop(transcript, { dataTransfer: { types: ["Files"], files: [file] } });

    // An image attaches as a thumbnail; its filename is the img alt text.
    expect(screen.getByAltText("shot.png")).toBeTruthy();
    expect(screen.queryByTestId("file-drop-overlay")).toBeNull();
  });

  // Outside the column — sidebar, workspace rail — a file drag is not an
  // attachment.
  it("ignores a file dropped outside the chat column", () => {
    render(
      <div>
        <div data-chat-surface>
          <Composer {...composerProps()} />
        </div>
        <div data-testid="sidebar">sidebar</div>
      </div>,
    );
    const sidebar = screen.getByTestId("sidebar");
    const file = new File([new Uint8Array(10)], "shot.png", { type: "image/png" });

    fireEvent.dragEnter(sidebar, { dataTransfer: { types: ["Files"], files: [] } });
    expect(screen.queryByTestId("file-drop-overlay")).toBeNull();
    fireEvent.drop(sidebar, { dataTransfer: { types: ["Files"], files: [file] } });

    expect(screen.queryByText("shot.png")).toBeNull();
  });

  it("clears the rejection notice once the user types", () => {
    // The rejected file is never attached, so there is no chip to remove and
    // nothing else clears the notice. Left sticky it reads as a blocker on a
    // composer that can actually be submitted.
    render(<Composer {...composerProps()} />);
    const bad = new File([new Uint8Array(10)], "clip.avi", { type: "video/x-msvideo" });
    fireEvent.change(fileInput(), { target: { files: [bad] } });
    expect(screen.getByText(/can't be attached/)).toBeTruthy();

    fireEvent.change(textarea(), { target: { value: "never mind, just a question" } });

    expect(screen.queryByText(/can't be attached/)).toBeNull();
  });

  it("clears the rejection notice when the accepted chip is removed", () => {
    // A mixed attach keeps the good file and flags the bad one; removing the
    // surviving chip must also drop the stale notice (parity with the landing
    // composer's mixed-drop behavior).
    render(<Composer {...composerProps()} />);
    const ok = new File(["hello"], "notes.txt", { type: "text/plain" });
    const bad = new File([new Uint8Array(10)], "clip.avi", { type: "video/x-msvideo" });
    fireEvent.change(fileInput(), { target: { files: [ok, bad] } });
    expect(screen.getByText("notes.txt")).toBeTruthy();
    expect(screen.getByText(/can't be attached/)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Remove notes.txt" }));

    expect(screen.queryByText(/can't be attached/)).toBeNull();
  });
});

// Paste mirrors drop on the in-session composer: files on the clipboard attach
// instead of inserting as text, while plain text is inserted as typed input.
// Same contract as the landing composer's paste suite.
describe("Composer paste", () => {
  beforeEach(() => {
    setComposerState({ conversationId: "conv_test", skills: [] });
    clearSessionDrafts();
  });

  afterEach(() => {
    cleanup();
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
    render(<Composer {...composerProps()} />);
    expect(fireEvent.paste(textarea(), pastePayload({ text: "hello world" }))).toBe(false);
    expect(screen.queryByText(/can't be attached/)).toBeNull();
    expect(textarea().value).toBe("hello world");
  });

  it("attaches a pasted file instead of inserting it as text", () => {
    render(<Composer {...composerProps()} />);
    const file = new File([new Uint8Array(10)], "shot.png", { type: "image/png" });
    expect(fireEvent.paste(textarea(), pastePayload({ files: [file] }))).toBe(false);
    expect(screen.getByAltText("shot.png")).toBeTruthy();
    expect(textarea().value).toBe("");
  });

  it("attaches every file from a multi-file paste", () => {
    render(<Composer {...composerProps()} />);
    const image = new File([new Uint8Array(10)], "shot.png", { type: "image/png" });
    const notes = new File(["hello"], "notes.txt", { type: "text/plain" });
    expect(fireEvent.paste(textarea(), pastePayload({ files: [image, notes] }))).toBe(false);
    expect(screen.getByAltText("shot.png")).toBeTruthy();
    expect(screen.getByText("notes.txt")).toBeTruthy();
  });

  it("attaches files pasted while the slash menu is open, closing the menu", () => {
    // The slash menu only renders with no attachments (its visibility gate
    // includes ``files.length === 0``), so pasting a file attaches it, keeps
    // the drafted "/query" text, and dismisses the menu. The landing composer
    // has no such gate — its menu stays open; the parity suite there records
    // the divergence.
    setComposerState({
      conversationId: "conv_test",
      skills: [{ name: "deslop", description: "Remove AI slop" }],
    });
    render(<Composer {...composerProps()} />);
    fireEvent.change(textarea(), { target: { value: "/de" } });
    expect(activeRow()).not.toBeNull();

    const file = new File([new Uint8Array(10)], "shot.png", { type: "image/png" });
    expect(fireEvent.paste(textarea(), pastePayload({ files: [file] }))).toBe(false);

    expect(screen.getByAltText("shot.png")).toBeTruthy();
    expect(textarea().value).toBe("/de");
    expect(screen.queryByTestId("slash-menu-item-deslop")).toBeNull();
  });
});

// A send that fails before the server takes ownership hands its text and
// files back to the composer for retry. The files re-enter through the same
// up-front validation as a fresh attach — when the upload itself was what
// failed (a 415 on an unsupported type), re-arming that file would only
// fail again, so it is dropped with the same inline reason.
describe("Composer failed-send attachment restore", () => {
  beforeEach(() => {
    setComposerState({ conversationId: "conv_test", skills: [] });
    clearSessionDrafts();
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it("restores the retriable files and flags the ones current limits reject", () => {
    render(<Composer {...composerProps()} />);
    const ok = new File(["hello"], "notes.txt", { type: "text/plain" });
    const bad = new File([new Uint8Array(10)], "clip.avi", { type: "video/x-msvideo" });
    act(() =>
      useChatStore.setState({
        failedSendDraft: { conversationId: "conv_test", text: "", files: [ok, bad] },
      }),
    );

    expect(screen.getByText("notes.txt")).toBeTruthy();
    expect(screen.queryByText("clip.avi")).toBeNull();
    expect(screen.getByText(/can't be attached/)).toBeTruthy();
    // The store entry drained on restore, so the draft can't come back twice.
    expect(useChatStore.getState().failedSendDraft).toBeNull();
  });

  it("skips the restore when the user attached a file while the send was in flight", () => {
    render(<Composer {...composerProps()} />);
    fireEvent.change(document.querySelector('input[type="file"]') as HTMLInputElement, {
      target: { files: [new File(["mine"], "mine.txt", { type: "text/plain" })] },
    });
    expect(screen.getByText("mine.txt")).toBeTruthy();

    act(() =>
      useChatStore.setState({
        failedSendDraft: {
          conversationId: "conv_test",
          text: "message that failed",
          files: [new File(["hello"], "notes.txt", { type: "text/plain" })],
        },
      }),
    );

    // The in-progress attachment wins over the restore: the failed message's
    // text and files stay out, and the drained store entry does not return.
    expect(screen.getByText("mine.txt")).toBeTruthy();
    expect(screen.queryByText("notes.txt")).toBeNull();
    expect(textarea()).toHaveValue("");
    expect(useChatStore.getState().failedSendDraft).toBeNull();
  });

  it("clears the failed-send rejection notice once the user types", () => {
    render(<Composer {...composerProps()} />);
    act(() =>
      useChatStore.setState({
        failedSendDraft: {
          conversationId: "conv_test",
          text: "",
          files: [new File([new Uint8Array(10)], "clip.avi", { type: "video/x-msvideo" })],
        },
      }),
    );
    expect(screen.getByText(/can't be attached/)).toBeTruthy();

    fireEvent.change(textarea(), { target: { value: "never mind, just a question" } });

    expect(screen.queryByText(/can't be attached/)).toBeNull();
  });
});

// The "Chatting with sub-agent …" tray peeks above the composer only when a
// sub-agent label is passed (the active session is a child). It must name the
// sub-agent so the composer reads as messaging the child, not the orchestrator.
describe("Composer sub-agent tray", () => {
  beforeEach(() => {
    setComposerState({ conversationId: "conv_test", skills: [] });
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  /** The sub-agent tray element, or null when not rendered. */
  function tray(): Element | null {
    return document.querySelector('[data-testid="composer-subagent-tray"]');
  }

  it("does not render the tray for a top-level session (no label)", () => {
    render(<Composer {...composerProps()} />);
    expect(tray()).toBeNull();
  });

  it("does not render the tray for an empty label", () => {
    // null is the top-level default; an empty string must also not peek a
    // nameless tray.
    render(<Composer {...composerProps({ subAgentLabel: "" })} />);
    expect(tray()).toBeNull();
  });

  it("renders the sub-agent name when a label is passed", () => {
    render(<Composer {...composerProps({ subAgentLabel: "check-account-eligibility" })} />);
    expect(tray()).not.toBeNull();
    // The name proves the passed label reaches the rendered tray, not just
    // that some tray exists.
    expect(screen.getByText("check-account-eligibility")).toBeTruthy();
    expect(screen.getByText(/Chatting with sub-agent/)).toBeTruthy();
    expect(screen.getByTestId("composer-workspace-controls")).not.toHaveClass("rounded-t-none");
  });

  // The sub-agent tray sits directly above the workspace bar, sharing its
  // column wrapper and inset so their edges line up.
  it("sits directly above the workspace bar, sharing its column", () => {
    render(<Composer {...composerProps({ subAgentLabel: "check-account-eligibility" })} />);
    const bar = document.querySelector('[data-testid="composer-workspace-controls"]');
    expect(bar).not.toBeNull();
    expect(tray()?.nextElementSibling).toBe(bar);
    expect(tray()?.parentElement).toBe(bar?.parentElement);
  });

  it("keeps the workspace bar's rounded top on a top-level session (no tray)", () => {
    render(<Composer {...composerProps()} />);
    const bar = document.querySelector('[data-testid="composer-workspace-controls"]');
    expect(bar?.className).not.toContain("rounded-t-none");
  });

  it("removes the workspace bar's inner arc when the queue tray is docked above it", () => {
    setComposerState({
      conversationId: "conv_test",
      skills: [],
      queuedMessages: [{ queueId: "q_1", text: "held follow-up", conversationId: "conv_test" }],
    });
    renderWithTooltips(<Composer {...composerProps()} />);
    expect(screen.getByTestId("composer-workspace-controls")).toHaveClass(
      "rounded-t-none",
      "border-t-0",
      "border-border/50",
      "before:inset-x-4",
      "before:h-px",
    );
  });
});

// The Lead's open question peeks above the session page's composer, as in the board's panel.
describe("Composer Factory question tray", () => {
  const asks = (question: string) =>
    `Next, scope.\n\n\`\`\`factory-question\nQuestion: ${question}\nSuggested answer: Billing\n\`\`\``;
  const message = (id: string, role: "user" | "assistant", text: string) => ({
    id,
    response_id: id,
    type: "message" as const,
    role,
    status: "completed" as const,
    content: [{ type: role === "user" ? "input_text" : "output_text", text }],
  });
  const blocks = (...items: ReturnType<typeof message>[]) =>
    itemsToBlocks(items as Parameters<typeof itemsToBlocks>[0]);
  const tray = () => screen.queryByTestId("composer-factory-question-tray");
  const composerCard = () => document.querySelector("[data-composer-card]");
  const suggestionNote = () => screen.queryByTestId("composer-factory-suggestion-note");
  const questionStub = () => screen.queryByTestId("pinned-card-stub");
  const QUESTION = "What should agents leave alone?";

  afterEach(() => {
    cleanup();
    composerSessionSnapshot.labels = {};
    useChatStore.setState({ blocks: [], pendingUserMessages: [], queuedMessages: [] });
    clearSessionDrafts();
    resetFactoryQuestionAnswers();
  });

  function renderLead({
    factory = true,
    roleId = "orchestrator",
    subAgentLabel = null as string | null,
    question = QUESTION,
    withCard = false,
  } = {}) {
    composerSessionSnapshot.labels = roleId ? { "omnigent.project_identity_id": roleId } : {};
    setComposerState({
      conversationId: "conv_test",
      skills: [],
      blocks: blocks(message("r1", "assistant", asks(question))),
      pendingUserMessages: [],
      queuedMessages: [],
    });
    const props = composerProps({ subAgentLabel });
    renderWithTooltips(
      <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, factory_available: factory }}>
        {/* The reply's question card, as the transcript above the composer draws it. */}
        {withCard && (
          <MemoryRouter>
            <ConversationScopeContext.Provider value="conv_test">
              <BlockRenderer
                items={[{ kind: "text", itemId: "r1", text: asks(question), final: true }]}
                sessionStatus="idle"
              />
            </ConversationScopeContext.Provider>
          </MemoryRouter>
        )}
        <Composer {...props} />
      </CapabilitiesProvider>,
    );
    return props;
  }

  it("shows the question above the workspace bar and outlines the composer until an answer is pending", () => {
    renderLead();
    expect(tray()).toHaveTextContent("The Lead asked a question: What should agents leave alone?");
    expect(tray()?.nextElementSibling).toBe(screen.getByTestId("composer-workspace-controls"));
    expect(composerCard()).toHaveClass("ring-brand-accent");

    // A sent answer is pending until the server takes it; SideChatPane's test sends one for real.
    act(() =>
      useChatStore.setState({
        pendingUserMessages: [
          { tempId: "pend_1", content: [{ type: "input_text", text: "Billing" }] },
        ],
      }),
    );
    expect(tray()).toBeNull();
    expect(composerCard()).not.toHaveClass("ring-brand-accent");
  });

  it("shows the whole question, wrapping, while the sub-agent tray stays on one line", () => {
    // Long, but under the block's 300-character question limit.
    const long = `${"Which of the billing, payments and invoicing services ".repeat(4)}should agents leave alone?`;
    renderLead({ question: long });
    expect(tray()).toHaveTextContent(long);
    const text = tray()!.querySelector("strong")!.parentElement!;
    expect(text).toHaveClass("break-words");
    expect(text).not.toHaveClass("truncate");
    cleanup();
    renderLead({ subAgentLabel: "check-account-eligibility" });
    expect(screen.getByTestId("composer-subagent-tray").querySelector(".truncate")).not.toBeNull();
  });

  it("pre-fills the suggested answer as normal editable text without saving it as a draft", () => {
    const props = renderLead();
    expect(textarea()).toHaveValue("Billing");
    expect(suggestionNote()).toBeVisible();
    expect(composerCard()).toHaveClass("[&_.composer-input-text]:text-foreground");
    expect(textarea()).toBeEnabled();
    expect(textarea()).not.toHaveAttribute("readonly");
    expect(getSessionDraft("conv_test")).toBeUndefined();

    // Enter sends it as it is.
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(props.onSend).toHaveBeenCalledWith("Billing", undefined);
  });

  it("drops the mark on an edit, saves the edit as a draft, and doesn't fill a cleared one again", () => {
    renderLead();
    fireEvent.change(textarea(), { target: { value: "Billing and payments" } });
    expect(suggestionNote()).toBeNull();
    expect(composerCard()).not.toHaveClass(COMPOSER_SUGGESTION_TEXT_CLASS);
    expect(getSessionDraft("conv_test")?.text).toBe("Billing and payments");

    fireEvent.change(textarea(), { target: { value: "" } });
    expect(textarea()).toHaveValue("");
    expect(suggestionNote()).toBeNull();
    expect(tray()).toBeVisible();
  });

  it.each([
    ["its own text", "My own notes"],
    ["the suggestion's text", "Billing"],
  ])("doesn't fill or take back a saved draft of %s", (_case, saved) => {
    setSessionDraft("conv_test", { text: saved, files: [] });
    renderLead();
    expect(textarea()).toHaveValue(saved);
    expect(suggestionNote()).toBeNull();
    expect(tray()).toBeVisible();

    // The question closes, and the composer remounts: the draft stays the owner's.
    act(() =>
      useChatStore.setState({
        queuedMessages: [{ queueId: "q_1", text: "Billing", conversationId: "conv_test" }],
      }),
    );
    expect(textarea()).toHaveValue(saved);
    cleanup();
    renderLead();
    expect(textarea()).toHaveValue(saved);
    expect(suggestionNote()).toBeNull();
    expect(getSessionDraft("conv_test")?.text).toBe(saved);
  });

  it("gives a failed custom answer back, not the suggestion, when the question reopens", () => {
    setSessionDraft("conv_test", { text: "Only the billing jobs", files: [] });
    const props = renderLead();
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(props.onSend).toHaveBeenCalledWith("Only the billing jobs", undefined);
    act(() =>
      useChatStore.setState({
        pendingUserMessages: [
          { tempId: "pend_1", content: [{ type: "input_text", text: "Only the billing jobs" }] },
        ],
      }),
    );
    expect(textarea()).toHaveValue("");

    // As the store fails a send: its notice reopens the question, and the text waits to go back.
    const asked = blocks(message("r1", "assistant", asks(QUESTION)));
    const notice: ErrorBlock = {
      type: "error",
      ctx: asked[0]!.ctx,
      message: "Network down",
      source: "client",
      code: "",
      unansweredSend: { stableId: "s1" },
    };
    act(() =>
      useChatStore.setState({
        pendingUserMessages: [],
        blocks: [...asked, notice],
        failedSendDraft: {
          conversationId: "conv_test",
          text: "Only the billing jobs",
          files: [],
          stableId: "s1",
        },
      }),
    );
    expect(tray()).toBeVisible();
    expect(textarea()).toHaveValue("Only the billing jobs");
    expect(suggestionNote()).toBeNull();
    expect(getSessionDraft("conv_test")?.text).toBe("Only the billing jobs");
    cleanup();
    renderLead();
    expect(textarea()).toHaveValue("Only the billing jobs");
    expect(suggestionNote()).toBeNull();
  });

  it("takes back an unedited suggestion once the question is answered", async () => {
    const answer = () =>
      act(() =>
        useChatStore.setState({
          queuedMessages: [{ queueId: "q_1", text: "Billing", conversationId: "conv_test" }],
        }),
      );
    renderLead();
    answer();
    expect(tray()).toBeNull();
    expect(textarea()).toHaveValue("");
    expect(getSessionDraft("conv_test")).toBeUndefined();

    // An attachment saves the draft, suggestion included; taking it back saves the draft without it.
    cleanup();
    renderLead();
    expect(textarea()).toHaveValue("Billing");
    fireEvent.change(document.querySelector('input[type="file"]') as HTMLInputElement, {
      target: { files: [new File(["hello"], "notes.txt", { type: "text/plain" })] },
    });
    await waitFor(() => expect(getSessionDraft("conv_test")?.text).toBe("Billing"));
    answer();
    expect(textarea()).toHaveValue("");
    cleanup();
    renderLead();
    expect(textarea()).toHaveValue("");
    expect(screen.getByText("notes.txt")).toBeVisible();
    expect(getSessionDraft("conv_test")?.text).toBe("");
    expect(getSessionDraft("conv_test")?.files).toHaveLength(1);
  });

  it("leaves a stub of the open question's card, and sends exactly the suggestion from Use this in the tray", () => {
    setSessionDraft("conv_test", { text: "My own notes", files: [] });
    const props = renderLead({ withCard: true });
    expect(screen.queryByTestId("factory-question-card")).toBeNull();
    expect(questionStub()).toHaveTextContent("Question, shown above the message box");
    expect(tray()).toHaveTextContent("Suggested answer: Billing");
    fireEvent.click(within(tray()!).getByTestId("factory-question-use-suggestion"));
    expect(props.onSend).toHaveBeenCalledExactlyOnceWith("Billing");
    expect(textarea()).toHaveValue("My own notes");
    expect(screen.queryByTestId("factory-question-use-suggestion")).toBeNull();
  });

  it("keeps its note, not the suggestion, while the composer holds the suggestion", () => {
    renderLead({ withCard: true });
    expect(textarea()).toHaveValue("Billing");
    expect(questionStub()).toHaveTextContent("Question");
    expect(suggestionNote()).toBeVisible();
    expect(screen.queryByTestId("composer-factory-suggestion")).toBeNull();
    // Edited, the composer no longer holds it, so the tray offers it.
    fireEvent.change(textarea(), { target: { value: "Billing and payments" } });
    expect(suggestionNote()).toBeNull();
    expect(within(tray()!).getByTestId("factory-question-use-suggestion")).toBeVisible();
  });

  it("shows no Use this in a read-only Lead session", () => {
    composerSessionSnapshot.labels = { "omnigent.project_identity_id": "orchestrator" };
    setComposerState({
      conversationId: "conv_test",
      skills: [],
      blocks: blocks(message("r1", "assistant", asks(QUESTION))),
      pendingUserMessages: [],
      queuedMessages: [],
    });
    renderWithTooltips(
      <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, factory_available: true }}>
        <MemoryRouter>
          <ConversationScopeContext.Provider value="conv_test">
            <BlockRenderer
              items={[{ kind: "text", itemId: "r1", text: asks(QUESTION), final: true }]}
              sessionStatus="idle"
            />
          </ConversationScopeContext.Provider>
        </MemoryRouter>
        <Composer {...composerProps({ readOnlyReason: "Shared with you to view" })} />
      </CapabilitiesProvider>,
    );
    expect(screen.getByTestId("factory-question-card")).toBeVisible();
    expect(questionStub()).toBeNull();
    expect(screen.queryByTestId("factory-question-use-suggestion")).toBeNull();
  });

  it("clears for a newer reply without a question, putting the card back in its reply", () => {
    renderLead({ withCard: true });
    expect(questionStub()).not.toBeNull();
    act(() =>
      useChatStore.setState({
        blocks: blocks(
          message("r1", "assistant", asks("What should agents leave alone?")),
          message("u1", "user", "Billing"),
          message("r2", "assistant", "Drafting the mandate."),
        ),
      }),
    );
    expect(tray()).toBeNull();
    expect(screen.getByTestId("factory-question-card")).toBeVisible();
    expect(questionStub()).toBeNull();
  });

  it("shows only the sub-agent tray, without the outline, in a sub-agent's chat", () => {
    renderLead({ subAgentLabel: "check-account-eligibility", withCard: true });
    expect(screen.getByTestId("composer-subagent-tray")).toBeInTheDocument();
    expect(tray()).toBeNull();
    expect(composerCard()).not.toHaveClass("ring-brand-accent");
    // With no question tray, the card stays in its reply.
    expect(screen.getByTestId("factory-question-card")).toBeVisible();
    expect(questionStub()).toBeNull();
  });

  it.each([
    ["Factory is off", { factory: false }],
    ["the session isn't a Factory role", { roleId: "" }],
    ["the session is another role's", { roleId: "a".repeat(32) }],
  ])("shows no tray when %s", (_case, options) => {
    renderLead(options);
    expect(tray()).toBeNull();
    expect(composerCard()).not.toHaveClass("ring-brand-accent");
  });
});

// The trays peeking above the composer (queued strip, sub-agent tray) dock
// onto the inset workspace bar: a tray's negative-margin tuck only hides its
// bottom corners behind a surface at least as wide, so the trays must share
// the bar's column wrapper and inset. Rendered as full-column siblings of the
// wrapper instead, page background shows under their outer edges and the tray
// floats detached above the composer (real geometry is covered by
// tests/e2e_ui/chat/test_queued_strip_docks_on_composer.py).
describe("Composer trays dock onto the workspace bar", () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    useChatStore.setState({ queuedMessages: [] });
  });

  /** The column wrapper holding the workspace bar. */
  function workspaceBarParent(): Element | null {
    return (
      document.querySelector('[data-testid="composer-workspace-controls"]')?.parentElement ?? null
    );
  }

  it("renders the queued strip inside the workspace bar's column wrapper", () => {
    setComposerState({
      conversationId: "conv_test",
      skills: [],
      queuedMessages: [{ queueId: "q_1", text: "held follow-up", conversationId: "conv_test" }],
    });
    // Tooltip provider for the strip's per-row steer/edit/delete buttons.
    renderWithTooltips(<Composer {...composerProps()} />);
    const strip = document.querySelector('[data-testid="composer-queued-strip"]');
    expect(strip).not.toBeNull();
    expect(workspaceBarParent()).not.toBeNull();
    expect(strip!.parentElement).toBe(workspaceBarParent());
  });

  it("renders the sub-agent tray inside the workspace bar's column wrapper", () => {
    setComposerState({ conversationId: "conv_test", skills: [] });
    render(<Composer {...composerProps({ subAgentLabel: "check-account-eligibility" })} />);
    const tray = document.querySelector('[data-testid="composer-subagent-tray"]');
    expect(tray).not.toBeNull();
    expect(workspaceBarParent()).not.toBeNull();
    expect(tray!.parentElement).toBe(workspaceBarParent());
  });
});

describe("Composer — queued-message flush gating", () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    useChatStore.setState({ queuedMessages: [] });
  });

  // A queued follow-up waits through an unreachable terminal settlement and
  // drains once the runner is reachable again.
  it.each([
    [false, "idle"],
    [false, "failed"],
    [true, "failed"],
  ] as const)(
    "holds the queue while unreachable (sending reconnects Arca: %s, session %s), then flushes when reachable",
    async (sendReconnectsArca, sessionStatus) => {
      const sendSpy = vi.fn().mockResolvedValue(undefined);
      useChatStore.setState({
        conversationId: "conv_test",
        boundAgentId: "agent_xyz",
        status: "idle",
        sessionStatus: "running",
        send: sendSpy,
        queuedMessages: [],
      });

      act(() => useChatStore.getState().enqueueMessage("held", undefined, undefined, "conv_test"));
      expect(sendSpy).not.toHaveBeenCalled();
      expect(useChatStore.getState().queuedMessages).toHaveLength(1);

      const { rerender } = renderWithTooltips(
        <Composer {...composerProps({ unreachable: true, sendReconnectsArca })} />,
      );
      await act(async () => useChatStore.setState({ sessionStatus }));
      expect(sendSpy).not.toHaveBeenCalled();
      expect(useChatStore.getState().queuedMessages).toHaveLength(1);

      // Becomes reachable → the effect re-fires and drains the head.
      rerender(
        <TooltipProvider>
          <Composer {...composerProps({ unreachable: false })} />
        </TooltipProvider>,
      );
      await waitFor(() => expect(sendSpy).toHaveBeenCalledTimes(1));
      expect(sendSpy.mock.calls[0]!.slice(0, 2)).toEqual(["held", "agent_xyz"]);
      expect(useChatStore.getState().queuedMessages).toHaveLength(0);
    },
  );
});

describe("Composer — editing queued messages", () => {
  const CONV = "conv_uparrow_edit";
  const QUEUED_TEXT = "queued follow-up recalled for editing";

  beforeEach(() => {
    clearSessionDrafts();
    // A running turn keeps the flush effect from draining the queue while
    // the test drives the recall-edit journey.
    useChatStore.setState({
      conversationId: CONV,
      boundAgentId: "agent_xyz",
      status: "idle",
      sessionStatus: "running",
      queuedMessages: [{ queueId: "q_1", text: QUEUED_TEXT, conversationId: CONV }],
    });
  });

  afterEach(() => {
    cleanup();
    useChatStore.setState({ queuedMessages: [] });
    // Drop the prompt-history keys these tests seeded.
    for (let i = window.localStorage.length - 1; i >= 0; i--) {
      const key = window.localStorage.key(i);
      if (key?.startsWith("omnigent:prompt-history")) window.localStorage.removeItem(key);
    }
  });

  it("dequeues the recalled message so re-sending can't duplicate it", async () => {
    appendPromptHistoryEntry(QUEUED_TEXT, CONV);
    const props = composerProps({ onSend: enqueueFromComposer });
    renderWithTooltips(<Composer {...props} />);

    fireEvent.keyDown(textarea(), { key: "ArrowUp" });

    await waitFor(() => expect(textarea().value).toBe(QUEUED_TEXT));
    expect(useChatStore.getState().queuedMessages).toHaveLength(0);
    fireEvent.change(textarea(), { target: { value: `${QUEUED_TEXT} edited` } });
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(useChatStore.getState().queuedMessages).toEqual([
      expect.objectContaining({ text: `${QUEUED_TEXT} edited`, conversationId: CONV }),
    ]);
  });

  it.each([true, false])(
    "recalls the remaining queue after clearing the first recall (history present: %s)",
    (withHistory) => {
      useChatStore.setState({
        queuedMessages: [
          { queueId: "q_first", text: "First follow-up", conversationId: CONV },
          { queueId: "q_last", text: QUEUED_TEXT, conversationId: CONV },
          { queueId: "q_other", text: "Other chat", conversationId: "conv_other" },
        ],
      });
      if (withHistory) {
        appendPromptHistoryEntry("First follow-up", CONV);
        appendPromptHistoryEntry(QUEUED_TEXT, CONV);
      }
      renderWithTooltips(<Composer {...composerProps()} />);

      fireEvent.keyDown(textarea(), { key: "ArrowUp" });
      expect(textarea()).toHaveValue(QUEUED_TEXT);
      expect(useChatStore.getState().queuedMessages.map((message) => message.queueId)).toEqual([
        "q_first",
        "q_other",
      ]);

      fireEvent.change(textarea(), { target: { value: "" } });
      fireEvent.keyDown(textarea(), { key: "ArrowUp" });

      expect(textarea()).toHaveValue("First follow-up");
      expect(useChatStore.getState().queuedMessages.map((message) => message.queueId)).toEqual([
        "q_other",
      ]);
    },
  );

  it("adopts the queued row's attachments so re-sending keeps them", async () => {
    const file = new File(["notes"], "notes.txt", { type: "text/plain" });
    useChatStore.setState({
      queuedMessages: [{ queueId: "q_1", text: QUEUED_TEXT, conversationId: CONV, files: [file] }],
    });
    appendPromptHistoryEntry(QUEUED_TEXT, CONV);
    renderWithTooltips(<Composer {...composerProps()} />);

    fireEvent.keyDown(textarea(), { key: "ArrowUp" });

    await waitFor(() => expect(textarea().value).toBe(QUEUED_TEXT));
    expect(screen.getByText("notes.txt")).toBeTruthy();
    expect(useChatStore.getState().queuedMessages).toHaveLength(0);
  });

  it.each([
    ["", "screenshot.png"],
    ["Look at this", "screenshot.png"],
    ["", ""],
    ["Look at this", ""],
  ])("preserves queued text %j and screenshot %j when edited and re-sent", (text, name) => {
    const file = new File([new Uint8Array(10)], name, { type: "image/png" });
    const displayName = name || "image.png";
    useChatStore.setState({
      queuedMessages: [{ queueId: "q_image", text, conversationId: CONV, files: [file] }],
    });
    const onSend = vi.fn(enqueueFromComposer);
    renderWithTooltips(<Composer {...composerProps({ onSend })} />);

    const strip = screen.getByTestId("composer-queued-strip");
    expect(strip).toHaveTextContent(displayName);
    if (text) expect(strip).toHaveTextContent(text);
    expect(useChatStore.getState().queuedMessages[0]?.text).toBe(text);

    fireEvent.click(screen.getByRole("button", { name: "Edit queued message" }));

    expect(textarea()).toHaveValue(text);
    expect(screen.getByAltText(displayName)).toBeInTheDocument();
    expect(useChatStore.getState().queuedMessages).toHaveLength(0);
    fireEvent.keyDown(textarea(), { key: "Enter" });

    expect(onSend).toHaveBeenCalledWith(text, [file]);
    expect(onSend.mock.calls[0]?.[1]?.[0]).toBe(file);
    expect(file.name).toBe(name);
    expect(useChatStore.getState().queuedMessages).toEqual([
      expect.objectContaining({ text, files: [file], conversationId: CONV }),
    ]);
    const requeuedStrip = screen.getByTestId("composer-queued-strip");
    expect(requeuedStrip).toHaveTextContent(displayName);
    if (text) expect(requeuedStrip).toHaveTextContent(text);
  });

  it("preserves a queued quoted reply and its attachments on re-send", () => {
    const replyDraft: StoredReplyDraft = {
      version: 1,
      quotes: [{ before: "", text: "Quoted answer" }],
      text: "Follow-up",
    };
    const text = serializeReplyDraft(replyDraft);
    const file = new File(["notes"], "notes.txt", { type: "text/plain" });
    useChatStore.setState({
      queuedMessages: [
        { queueId: "q_reply", text, replyDraft, files: [file], conversationId: CONV },
      ],
    });
    appendPromptHistoryEntry(text, CONV, replyDraft);
    const props = composerProps();
    renderWithTooltips(<Composer {...props} />);

    fireEvent.keyDown(textarea(), { key: "ArrowUp" });

    expect(screen.getByTestId("composer-reply-quote")).toHaveTextContent("Quoted answer");
    expect(textarea()).toHaveValue("Follow-up");
    expect(useChatStore.getState().queuedMessages).toHaveLength(0);
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(props.onSend).toHaveBeenCalledWith(text, [file], replyDraft);
  });

  it.each([false, true])("recalls queued path mentions with quotes: %s", (quoted) => {
    useChatStore.setState({ queuedMessages: [], sessionHarness: "codex-native" });
    const props = composerProps({ onSend: enqueueFromComposer });
    const ref = createRef<ComponentRef<typeof Composer>>();
    renderWithTooltips(<Composer {...props} ref={ref} />);
    act(() =>
      useChatStore.setState({
        pendingComposerAttachments: [{ path: "src/example.ts", isDir: false }],
      }),
    );
    if (quoted) act(() => ref.current?.appendReplyQuote("Quoted answer"));
    // Keep the drained inline token: deleting it would untag the file.
    fireEvent.change(textarea(), { target: { value: textarea().value + QUEUED_TEXT } });
    fireEvent.keyDown(textarea(), { key: "Enter" });
    const original = useChatStore.getState().queuedMessages[0]!;
    expect(original.text).toContain("[Attached file: src/example.ts]");

    fireEvent.keyDown(textarea(), { key: "ArrowUp" });

    expect(useChatStore.getState().queuedMessages).toHaveLength(0);
    expect(screen.queryAllByTestId("composer-reply-quote")).toHaveLength(quoted ? 1 : 0);
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(useChatStore.getState().queuedMessages).toEqual([
      expect.objectContaining({ text: original.text }),
    ]);
    expect(useChatStore.getState().queuedMessages[0]?.replyDraft).toEqual(original.replyDraft);
  });

  it("restores the queued quote metadata even when history has only plain text", () => {
    const replyDraft: StoredReplyDraft = {
      version: 1,
      quotes: [{ before: "", text: "Quoted answer" }],
      text: "Follow-up",
    };
    const text = serializeReplyDraft(replyDraft);
    useChatStore.setState({
      queuedMessages: [{ queueId: "q_reply", text, replyDraft, conversationId: CONV }],
    });
    appendPromptHistoryEntry(text, CONV);
    renderWithTooltips(<Composer {...composerProps()} />);

    fireEvent.keyDown(textarea(), { key: "ArrowUp" });

    expect(textarea()).toHaveValue("Follow-up");
    expect(screen.getByTestId("composer-reply-quote")).toHaveTextContent("Quoted answer");
    expect(useChatStore.getState().queuedMessages).toHaveLength(0);
  });

  it("keeps an attachment-only draft when browsing history", () => {
    const file = new File(["draft"], "draft.txt", { type: "text/plain" });
    setSessionDraft(CONV, { text: "", files: [file] });
    appendPromptHistoryEntry(QUEUED_TEXT, CONV);
    const props = composerProps();
    renderWithTooltips(<Composer {...props} />);

    fireEvent.keyDown(textarea(), { key: "ArrowUp" });

    expect(textarea()).toHaveValue(QUEUED_TEXT);
    expect(useChatStore.getState().queuedMessages).toHaveLength(1);
    fireEvent.keyDown(textarea(), { key: "Enter" });
    expect(props.onSend).toHaveBeenCalledWith(QUEUED_TEXT, [file]);
  });

  it.each(["half-typed draft", "first line\nsecond line", " \n "])(
    "ArrowUp preserves the draft %j and leaves the queued row alone",
    (draft) => {
      appendPromptHistoryEntry(QUEUED_TEXT, CONV);
      renderWithTooltips(<Composer {...composerProps()} />);

      const ta = textarea();
      fireEvent.change(ta, { target: { value: draft } });
      ta.setSelectionRange(0, 0);
      expect(fireEvent.keyDown(ta, { key: "ArrowUp" })).toBe(true);

      expect(ta).toHaveValue(draft);
      expect(getSessionDraft(CONV)?.text).toBe(draft);
      expect(useChatStore.getState().queuedMessages).toHaveLength(1);
    },
  );

  it("keeps a recalled queued message as an editable draft", () => {
    appendPromptHistoryEntry(QUEUED_TEXT, CONV);
    renderWithTooltips(<Composer {...composerProps()} />);

    const ta = textarea();
    fireEvent.keyDown(ta, { key: "ArrowUp" });
    expect(ta).toHaveValue(QUEUED_TEXT);
    expect(useChatStore.getState().queuedMessages).toHaveLength(0);

    ta.setSelectionRange(0, 0);
    expect(fireEvent.keyDown(ta, { key: "ArrowUp" })).toBe(true);
    ta.setSelectionRange(QUEUED_TEXT.length, QUEUED_TEXT.length);
    expect(fireEvent.keyDown(ta, { key: "ArrowDown" })).toBe(true);

    expect(ta).toHaveValue(QUEUED_TEXT);
  });

  it("leaves another conversation's identically-worded queued row alone", async () => {
    useChatStore.setState({
      queuedMessages: [{ queueId: "q_other", text: QUEUED_TEXT, conversationId: "conv_other" }],
    });
    appendPromptHistoryEntry(QUEUED_TEXT, CONV);
    renderWithTooltips(<Composer {...composerProps()} />);

    fireEvent.keyDown(textarea(), { key: "ArrowUp" });

    await waitFor(() => expect(textarea().value).toBe(QUEUED_TEXT));
    expect(useChatStore.getState().queuedMessages).toHaveLength(1);
  });
});

describe("Composer — editing a sent message", () => {
  const CONV = "conv_edit_sent";
  const sentMessage = { text: "Summarize these [Attached: src/app.ts]" };
  const toasts: unknown[] = [];
  const recordToast = (event: Event) => toasts.push((event as CustomEvent).detail.content);

  beforeEach(() => {
    clearSessionDrafts();
    // A running turn, which Edit must not stop.
    useChatStore.setState({
      conversationId: CONV,
      boundAgentId: "agent_xyz",
      status: "idle",
      sessionStatus: "running",
      queuedMessages: [],
    });
    toasts.length = 0;
    window.addEventListener("omnigent:toast", recordToast);
  });

  afterEach(() => {
    window.removeEventListener("omnigent:toast", recordToast);
    cleanup();
  });

  it("copies the text and @-tags into an empty composer and sends it as a new message", () => {
    const ref = createRef<ComponentRef<typeof Composer>>();
    const props = composerProps({ isWorking: true });
    renderWithTooltips(<Composer {...props} ref={ref} />);

    act(() => ref.current?.editSentMessage(sentMessage));

    // The sent marker comes back as the file's tag token.
    expect(textarea()).toHaveValue("Summarize these @src/app.ts");
    expect(textarea()).toHaveFocus();
    expect(props.onStop).not.toHaveBeenCalled();

    fireEvent.change(textarea(), { target: { value: "Summarize these, briefly, @src/app.ts" } });
    fireEvent.keyDown(textarea(), { key: "Enter" });

    expect(props.onSend).toHaveBeenCalledTimes(1);
    const [sentText, sentFiles] = vi.mocked(props.onSend).mock.calls[0]! as [
      string,
      File[] | undefined,
    ];
    expect(sentText).toContain("Summarize these, briefly,");
    expect(sentText).toContain("src/app.ts");
    expect(sentFiles).toBeUndefined();
  });

  it("keeps a file and a session with the same name as separate tags", () => {
    const ref = createRef<ComponentRef<typeof Composer>>();
    const props = composerProps();
    renderWithTooltips(<Composer {...props} ref={ref} />);
    const session = '[Session: "README.md" id=sess_readme subagent=no]';
    const sent = withSessionMentionHint(`compare [Attached: README.md] with ${session}`, true);

    act(() => ref.current?.editSentMessage({ text: sent }));

    expect(textarea()).toHaveValue("compare @README.md (file) with @README.md");
    fireEvent.keyDown(textarea(), { key: "Enter" });
    const [sentText] = vi.mocked(props.onSend).mock.calls[0]! as [string];
    expect(sentText.match(/\[Attached(?: file)?: README\.md\]/g)).toHaveLength(1);
    expect(sentText.split(session)).toHaveLength(2);
  });

  it("asks before replacing a draft, keeping it unless the user confirms", async () => {
    const ref = createRef<ComponentRef<typeof Composer>>();
    renderWithTooltips(<Composer {...composerProps()} ref={ref} />);
    fireEvent.change(textarea(), { target: { value: "half-written thought" } });

    act(() => ref.current?.editSentMessage(sentMessage));
    const dialog = await screen.findByRole("dialog", { name: "Replace your draft?" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Keep draft" }));

    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(textarea()).toHaveValue("half-written thought");

    act(() => ref.current?.editSentMessage(sentMessage));
    fireEvent.click(
      within(await screen.findByRole("dialog")).getByRole("button", { name: "Replace draft" }),
    );

    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(textarea()).toHaveValue("Summarize these @src/app.ts");
    expect(textarea()).toHaveFocus();
    expect(toasts).toEqual([]);
  });

  it("treats an attachment-only draft as a draft, and replacing it drops the attachment", async () => {
    const ref = createRef<ComponentRef<typeof Composer>>();
    renderWithTooltips(<Composer {...composerProps()} ref={ref} />);
    const draftFile = new File(["draft"], "draft.txt", { type: "text/plain" });
    fireEvent.change(document.querySelector('input[type="file"]') as HTMLInputElement, {
      target: { files: [draftFile] },
    });

    act(() => ref.current?.editSentMessage(sentMessage));
    const dialog = await screen.findByRole("dialog", { name: "Replace your draft?" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Replace draft" }));

    await waitFor(() => expect(textarea()).toHaveValue("Summarize these @src/app.ts"));
    expect(screen.queryByText("draft.txt")).toBeNull();
  });

  it("dismisses a pending confirmation when the conversation changes", async () => {
    const ref = createRef<ComponentRef<typeof Composer>>();
    renderWithTooltips(<Composer {...composerProps()} ref={ref} />);
    fireEvent.change(textarea(), { target: { value: "half-written thought" } });
    act(() => ref.current?.editSentMessage(sentMessage));
    await screen.findByRole("dialog", { name: "Replace your draft?" });

    act(() => useChatStore.setState({ conversationId: "conv_other" }));
    act(() => useChatStore.setState({ conversationId: CONV }));

    await act(async () => {});
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(textarea()).toHaveValue("half-written thought");
  });

  it("says so when the composer stops taking input before Replace draft", async () => {
    const ref = createRef<ComponentRef<typeof Composer>>();
    const { rerender } = renderWithTooltips(<Composer {...composerProps()} ref={ref} />);
    fireEvent.change(textarea(), { target: { value: "half-written thought" } });
    act(() => ref.current?.editSentMessage(sentMessage));
    const dialog = await screen.findByRole("dialog", { name: "Replace your draft?" });

    rerender(
      <TooltipProvider>
        <Composer {...composerProps({ readOnlyReason: "Read-only session" })} ref={ref} />
      </TooltipProvider>,
    );
    fireEvent.click(within(dialog).getByRole("button", { name: "Replace draft" }));

    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(textarea()).toHaveValue("half-written thought");
    expect(toasts).toEqual(["The composer can't take a message right now."]);
  });

  it("ignores Edit while the composer is read-only", () => {
    const ref = createRef<ComponentRef<typeof Composer>>();
    renderWithTooltips(
      <Composer {...composerProps({ readOnlyReason: "Read-only session" })} ref={ref} />,
    );

    act(() => ref.current?.editSentMessage(sentMessage));

    expect(textarea()).toHaveValue("");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(toasts).toEqual(["The composer can't take a message right now."]);
  });
});

describe("Composer config gear", () => {
  beforeEach(() => {
    setComposerState({
      conversationId: "conv_test",
      skills: [],
      isNativeTerminalSession: false,
      sessionModelOverride: null,
      llmModel: null,
      nativeVendorOwnsModel: false,
      sessionReasoningEffort: null,
      costControlModeOverride: null,
      // Opening the gear re-reads the routing switches; stub the fetch away.
      refreshSessionOverrides: vi.fn().mockResolvedValue(undefined),
    });
  });

  afterEach(() => {
    cleanup();
    clearSessionDrafts();
    vi.restoreAllMocks();
  });

  const gear = () => document.querySelector('[data-testid="composer-config-gear"]');

  describe("deferred cycle shortcuts", () => {
    beforeEach(() => {
      const previous = useChatStore.getState();
      onTestFinished(() => useChatStore.setState(previous, true));
      vi.useFakeTimers();
      useChatStore.setState({
        setModel: vi.fn().mockResolvedValue(undefined),
        setEffort: vi.fn().mockResolvedValue(undefined),
        llmModel: "fable",
        sessionReasoningEffort: "medium",
        codexModelOptions: CLAUDE_MODEL_OPTIONS,
      });
    });
    afterEach(() => vi.useRealTimers());

    const cycle = (code: "KeyM" | "KeyE" = "KeyM") =>
      fireEvent.keyDown(textarea(), { code, ctrlKey: true, altKey: true });
    const props = () =>
      composerProps({
        status: "streaming",
        isWorking: true,
        showModels: true,
        modelPickerKind: "claude",
        codexModelOptions: CLAUDE_MODEL_OPTIONS,
      });

    it.each(["two idle seconds", "Enter"])(
      "previews every model in a burst and applies only the final choice after %s",
      async (confirmation) => {
        const composer = props();
        const { setModel, setEffort } = useChatStore.getState();
        renderWithTooltips(<Composer {...composer} />);
        const input = textarea();
        fireEvent.change(input, { target: { value: "unfinished follow-up" } });
        act(() => input.focus());

        for (const model of ["opus", "sonnet", "sonnet_5"]) {
          act(() => vi.advanceTimersByTime(500));
          cycle();
          expect(screen.getByTestId(`composer-agent-model-${model}`)).toHaveAttribute(
            "aria-checked",
            "true",
          );
          expect(setModel).not.toHaveBeenCalled();
          expect(setEffort).not.toHaveBeenCalled();
        }
        if (confirmation === "Enter") {
          await act(async () => fireEvent.keyDown(input, { key: "Enter", code: "Enter" }));
        } else {
          await act(() => vi.advanceTimersByTimeAsync(1_999));
          expect(setModel).not.toHaveBeenCalled();
          await act(() => vi.advanceTimersByTimeAsync(1));
        }
        expect(setModel).toHaveBeenCalledExactlyOnceWith("sonnet_5", { expectConfirmation: true });
        expect(setEffort).not.toHaveBeenCalled();
        expect(input).toHaveFocus();
        expect(input).toHaveValue("unfinished follow-up");
        expect(composer.onSend).not.toHaveBeenCalled();
      },
    );

    it.each(["wrap", "Escape", "navigation", "read-only", "unreachable", "unmount"])(
      "does not apply a pending choice after %s",
      async (action) => {
        const composer = props();
        const { setModel, setEffort } = useChatStore.getState();
        const view = renderWithTooltips(<Composer {...composer} />);
        act(() => textarea().focus());
        cycle();
        if (action === "wrap") {
          for (let remaining = 1; remaining < CLAUDE_MODEL_OPTIONS.length; remaining++) cycle();
          expect(screen.getByTestId("composer-agent-model-fable")).toHaveAttribute(
            "aria-checked",
            "true",
          );
        } else if (action === "Escape") {
          cycle("KeyE");
          fireEvent.keyDown(textarea(), { key: "Escape", code: "Escape" });
          expect(screen.queryByTestId("composer-agent-menu")).toBeNull();
          expect(composer.onStop).not.toHaveBeenCalled();
          expect(textarea()).toHaveFocus();
        } else if (action === "navigation") {
          act(() => useChatStore.setState({ conversationId: "another-session" }));
        } else if (action === "read-only" || action === "unreachable") {
          view.rerender(
            <TooltipProvider>
              <Composer
                {...composer}
                permissionLevel={action === "read-only" ? 1 : null}
                unreachable={action === "unreachable"}
              />
            </TooltipProvider>,
          );
          expect(screen.queryByTestId("composer-agent-menu")).toBeNull();
        } else {
          view.unmount();
        }
        await act(() => vi.advanceTimersByTimeAsync(3_000));
        expect(setModel).not.toHaveBeenCalled();
        expect(setEffort).not.toHaveBeenCalled();
      },
    );

    it.each(["confirmed", "refused", "navigated"])(
      "cycles the draft model's effort ladder and waits for the model to be %s",
      async (outcome) => {
        const options = [
          {
            id: "primary",
            displayName: "Primary",
            supportedReasoningEfforts: ["low", "medium", "high"].map((reasoningEffort) => ({
              reasoningEffort,
            })),
          },
          {
            id: "alternate",
            displayName: "Alternate",
            supportedReasoningEfforts: ["medium", "high", "xhigh"].map((reasoningEffort) => ({
              reasoningEffort,
            })),
          },
        ];
        let settleModel: () => void = () => {};
        const setModel = vi.fn(
          () =>
            new Promise<boolean>((resolve, reject) => {
              settleModel =
                outcome === "refused"
                  ? () => reject(new Error("Model refused"))
                  : () => resolve(true);
            }),
        );
        const setEffort = vi.fn().mockResolvedValue(undefined);
        useChatStore.setState({
          setModel,
          setEffort,
          llmModel: "primary",
          codexModelOptions: options,
        });
        renderWithTooltips(
          <Composer {...props()} modelPickerKind="codex" codexModelOptions={options} />,
        );
        cycle();
        cycle("KeyE");
        cycle("KeyE");
        expect(screen.getByTestId("composer-agent-effort-xhigh")).toHaveAttribute(
          "aria-checked",
          "true",
        );
        expect(screen.queryByTestId("composer-agent-effort-low")).toBeNull();
        expect(setModel).not.toHaveBeenCalled();
        expect(setEffort).not.toHaveBeenCalled();
        await act(() => vi.advanceTimersByTimeAsync(2_000));
        cycle();
        cycle("KeyE");
        expect(setModel).toHaveBeenCalledExactlyOnceWith("alternate", { expectConfirmation: true });
        expect(setEffort).not.toHaveBeenCalled();
        await act(async () => {
          if (outcome === "confirmed") useChatStore.setState({ llmModel: "alternate" });
          if (outcome === "navigated") useChatStore.setState({ conversationId: "another-session" });
          settleModel();
        });
        if (outcome === "confirmed") expect(setEffort).toHaveBeenCalledExactlyOnceWith("xhigh");
        else expect(setEffort).not.toHaveBeenCalled();
      },
    );
  });

  it.each([{ permissionLevel: 1 }, { unreachable: true }])(
    "ignores model and effort shortcuts when the config is disabled: %j",
    (overrides) => {
      const previous = useChatStore.getState();
      onTestFinished(() => useChatStore.setState(previous, true));
      const setModel = vi.fn();
      const setEffort = vi.fn();
      useChatStore.setState({ setModel, setEffort });
      renderWithTooltips(
        <Composer
          {...composerProps({
            showModels: true,
            modelPickerKind: "claude",
            codexModelOptions: CLAUDE_MODEL_OPTIONS,
            ...overrides,
          })}
        />,
      );
      fireEvent.keyDown(window, { code: "KeyM", ctrlKey: true, altKey: true });
      fireEvent.keyDown(window, { code: "KeyE", ctrlKey: true, altKey: true });
      expect(setModel).not.toHaveBeenCalled();
      expect(setEffort).not.toHaveBeenCalled();
      expect(screen.queryByTestId("composer-agent-menu")).toBeNull();
    },
  );

  it("renders when the session has a switchable knob (effort)", () => {
    renderWithTooltips(<Composer {...composerProps({ showEffort: true })} />);
    expect(gear()).not.toBeNull();
  });

  it("keeps the shared trigger disabled when there is nothing to configure", () => {
    // No models, no effort, not routable → nothing to configure.
    renderWithTooltips(
      <Composer
        {...composerProps({ showEffort: false, showModels: false, costRoutingEligible: false })}
      />,
    );
    expect(gear()).toBeDisabled();
  });

  it("soft-disables the gear on a read-only session (aria-disabled, click no-ops)", () => {
    renderWithTooltips(<Composer {...composerProps({ showEffort: true, permissionLevel: 1 })} />);
    expect(gear()).toHaveAttribute("aria-disabled", "true");
    // Soft-disable, not native `disabled`: the click is guarded but the button
    // stays hover-able so its config tooltip still shows.
    expect(gear()).toHaveProperty("disabled", false);
    openSessionConfig();
    expect(screen.queryByTestId("composer-config-modal")).toBeNull();
  });

  it("soft-disables the gear when the session is unreachable (host offline / stranded)", () => {
    // No message can wake an unreachable session, so a config change has
    // nothing to apply to — the gear is inert like the composer.
    renderWithTooltips(<Composer {...composerProps({ showEffort: true, unreachable: true })} />);
    expect(gear()).toHaveAttribute("aria-disabled", "true");
    openSessionConfig();
    expect(screen.queryByTestId("composer-config-modal")).toBeNull();
  });

  it("keeps the gear live on an asleep session (change persists and applies on wake)", () => {
    // Asleep/starting/unknown sessions accept sends (which wake the runner),
    // and a config PATCH persists server-side and applies on the next
    // wake/turn — so the gear stays live wherever the composer does.
    renderWithTooltips(<Composer {...composerProps({ showEffort: true })} />);
    expect(gear()).toHaveAttribute("aria-disabled", "false");
    openSessionConfig();
    expect(screen.queryByTestId("composer-agent-menu")).not.toBeNull();
  });

  it("still shows the config tooltip on a disabled gear (soft-disable preserves hover)", async () => {
    useChatStore.setState({ sessionReasoningEffort: "high", sessionHarness: "claude-sdk" });
    renderWithTooltips(
      <Composer
        {...composerProps({
          showEffort: true,
          showModels: true,
          modelPickerKind: "claude",
          unreachable: true,
        })}
      />,
    );
    // Even soft-disabled, the read-only summary must remain visible on hover.
    fireEvent.focus(gear()!);
    const tip = await screen.findByTestId("composer-config-gear-tooltip");
    expect(tip.textContent).toContain("Model:");
  });

  it("shows a hover summary with Harness/Model/Effort rows and no Permissions row", async () => {
    useChatStore.setState({ sessionReasoningEffort: "high", sessionHarness: "claude-sdk" });
    renderWithTooltips(
      <Composer
        {...composerProps({
          showEffort: true,
          showModels: true,
          modelPickerKind: "claude",
          selectedAgentId: "a1",
          agents: [{ id: "a1", name: "claude-native-ui" } as never],
        })}
      />,
    );
    // Radix tooltips open on focus; focusing the trigger reveals the content.
    fireEvent.focus(gear()!);
    const tip = await screen.findByTestId("composer-config-gear-tooltip");
    expect(tip.textContent).toContain("Harness:");
    expect(tip.textContent).toContain("Model:");
    expect(tip.textContent).toContain("Effort:");
    // Effort is switchable in-session; permission mode is not, so it must be absent.
    expect(tip.textContent).not.toContain("Permission mode");
  });

  it("reflects Smart Routing in the Model row of the summary when routing is on", async () => {
    useChatStore.setState({ costControlModeOverride: "on" });
    renderWithTooltips(
      <Composer
        {...composerProps({
          showModels: true,
          modelPickerKind: "claude",
          costRoutingEligible: true,
        })}
      />,
    );
    fireEvent.focus(gear()!);
    const tip = await screen.findByTestId("composer-config-gear-tooltip");
    expect(tip.textContent).toContain("Model: Smart Routing");
  });

  it("omits the Effort row from the summary when routing is on (router owns effort)", async () => {
    useChatStore.setState({ costControlModeOverride: "on", sessionReasoningEffort: "high" });
    renderWithTooltips(
      <Composer
        {...composerProps({
          showModels: true,
          showEffort: true,
          modelPickerKind: "claude",
          costRoutingEligible: true,
        })}
      />,
    );
    fireEvent.focus(gear()!);
    const tip = await screen.findByTestId("composer-config-gear-tooltip");
    expect(tip.textContent).toContain("Model: Smart Routing");
    // The router picks effort per turn, so a pinned effort must not show.
    expect(tip.textContent).not.toContain("Effort:");
  });

  it.each([
    { costRoutingEligible: false, showModels: true },
    { costRoutingEligible: true, showModels: false },
    { costRoutingEligible: false, showModels: false },
  ])(
    "hides unavailable Smart Routing and its separator ($costRoutingEligible, $showModels)",
    async ({ costRoutingEligible, showModels }) => {
      renderWithTooltips(
        <Composer
          {...composerProps({ costRoutingEligible, showModels, modelPickerKind: "claude" })}
        />,
      );
      openSessionConfig();
      const rootMenu = within(screen.getByTestId("composer-agent-menu"));
      expect(rootMenu.queryByRole("separator")).toBeNull();
      await openSessionModels();
      expect(screen.queryByRole("menuitem", { name: "Smart Routing" })).toBeNull();
      const configMenu = within(screen.getByTestId("composer-agent-config-menu"));
      // Only the Models | Effort divider remains.
      expect(configMenu.queryAllByRole("separator")).toHaveLength(showModels ? 1 : 0);
      expect(configMenu.getByTestId("composer-agent-efforts")).toBeVisible();
    },
  );

  it.each(["off", "on"] as const)(
    "shows available Smart Routing only in the Model submenu when routing is %s",
    async (costControlModeOverride) => {
      useChatStore.setState({ costControlModeOverride });
      renderWithTooltips(
        <Composer
          {...composerProps({
            costRoutingEligible: true,
            showModels: true,
            modelPickerKind: "claude",
          })}
        />,
      );
      openSessionConfig();
      const rootMenu = within(screen.getByTestId("composer-agent-menu"));
      expect(rootMenu.queryByRole("menuitem", { name: "Smart Routing" })).toBeNull();
      expect(rootMenu.queryByRole("separator")).toBeNull();
      await openSessionModels();
      const menu = within(screen.getByTestId("composer-agent-config-menu"));
      expect(menu.getByRole("menuitem", { name: "Smart Routing" })).not.toHaveAttribute(
        "data-disabled",
      );
      // Smart Routing | Models, then Models | Effort.
      expect(menu.getAllByRole("separator")).toHaveLength(2);
      expect(useChatStore.getState().costControlModeOverride).toBe(costControlModeOverride);
      if (costControlModeOverride === "on") {
        for (const choice of menu.getAllByRole("menuitemcheckbox")) {
          if (choice.getAttribute("data-effort-level")) {
            expect(choice).toHaveAttribute("data-disabled");
          }
        }
      }
    },
  );

  it("omits Advanced settings and its trailing separator from the picker", () => {
    renderWithTooltips(
      <Composer
        {...composerProps({ showEffort: true, showModels: true, modelPickerKind: "claude" })}
      />,
    );
    openSessionConfig();
    expect(screen.queryByTestId("composer-advanced-settings")).toBeNull();
    expect(screen.queryByText("Advanced settings…")).toBeNull();
    const menu = screen.getByTestId("composer-agent-menu");
    expect(menu.lastElementChild).toBe(screen.getByTestId("composer-agent-edit"));
    expect(within(menu).queryByRole("separator")).toBeNull();
  });

  it("opens the combined Model and Effort flyout on hover and returns to typing on outside click", async () => {
    const user = userEvent.setup();
    renderWithTooltips(
      <Composer {...composerProps({ showModels: true, modelPickerKind: "claude" })} />,
    );
    await user.click(screen.getByTestId("composer-config-gear"));
    await user.hover(screen.getByTestId("composer-agent-edit"));
    expect(await screen.findByTestId("composer-agent-models")).toBeVisible();
    expect(screen.getByTestId("composer-agent-efforts")).toBeVisible();
    await user.click(textarea());
    expect(screen.queryByTestId("composer-agent-menu")).toBeNull();
    expect(textarea()).toHaveFocus();
  });

  it("opens mobile model and effort settings on one page with Back navigation", async () => {
    const originalMatchMedia = window.matchMedia;
    window.matchMedia = ((query: string) => ({
      ...originalMatchMedia(query),
      matches: query.includes("max-width"),
    })) as typeof window.matchMedia;
    try {
      renderWithTooltips(
        <Composer
          {...composerProps({
            showModels: true,
            showEffort: true,
            modelPickerKind: "claude",
            codexModelOptions: CLAUDE_MODEL_OPTIONS,
          })}
        />,
      );
      fireEvent.keyDown(screen.getByTestId("composer-config-gear"), { key: "ArrowDown" });
      fireEvent.click(screen.getByTestId("composer-agent-edit"));
      const menu = await screen.findByTestId("composer-agent-menu");
      expect(within(menu).getByTestId("composer-agent-models")).toBeVisible();
      expect(within(menu).getByTestId("composer-agent-efforts")).toBeVisible();
      expect(screen.getAllByRole("menu")).toHaveLength(1);
      fireEvent.click(screen.getByTestId("composer-agent-config-back"));
      expect(screen.queryByTestId("composer-agent-models")).toBeNull();
      expect(screen.queryByTestId("composer-agent-efforts")).toBeNull();
      expect(screen.getByTestId("composer-agent-edit")).toBeVisible();
    } finally {
      window.matchMedia = originalMatchMedia;
    }
  });

  it("offers inline effort choices without an Advanced entry in the session picker", async () => {
    useChatStore.setState({
      sessionReasoningEffort: "xhigh",
      sessionHarness: "claude-native",
      llmModel: "opus",
    });
    renderWithTooltips(
      <Composer
        {...composerProps({
          showEffort: true,
          showModels: true,
          modelPickerKind: "claude",
          codexModelOptions: CLAUDE_MODEL_OPTIONS,
          effortLevels: ["low", "medium", "high", "xhigh", "max"],
        })}
      />,
    );
    fireEvent.keyDown(screen.getByTestId("composer-config-gear"), { key: "ArrowDown" });
    fireEvent.keyDown(screen.getByTestId("composer-agent-edit"), { key: "ArrowRight" });
    expect(await screen.findByTestId("composer-agent-models")).toBeVisible();
    expect(await screen.findByTestId("composer-agent-effort-xhigh")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(screen.getByTestId("composer-agent-effort-xhigh")).toHaveTextContent("xHigh");
    expect(screen.queryByText("Advanced settings…")).toBeNull();
  });

  it.each([null, "primary"])(
    "explains an empty native catalog with current model %s and updates when choices arrive",
    async (currentModel) => {
      useChatStore.setState({ llmModel: currentModel });
      const props = composerProps({
        showEffort: false,
        showModels: true,
        modelPickerKind: "codex",
        costRoutingEligible: true,
        codexModelOptions: [],
      });
      const { rerender } = render(<Composer {...props} />, { wrapper: TooltipProvider });
      await openSessionModels();
      const models = screen.getByTestId("composer-agent-models");
      expect(within(models).getByRole("status")).toHaveTextContent(
        "No usable models are available for this session.",
      );
      expect(screen.getByRole("menuitem", { name: "Smart Routing" })).toBeVisible();
      if (currentModel) {
        expect(within(models).getByRole("menuitemcheckbox")).toHaveAttribute(
          "aria-disabled",
          "true",
        );
      } else {
        expect(within(models).queryByRole("menuitemcheckbox")).toBeNull();
      }

      rerender(
        <Composer {...props} codexModelOptions={[{ id: "primary", displayName: "Primary" }]} />,
      );
      expect(within(models).queryByRole("status")).toBeNull();
      expect(within(models).getByRole("menuitemcheckbox", { name: "Primary" })).toBeVisible();
    },
  );

  it("offers only explicit models when Kiro marks no catalog row as default", async () => {
    const options = [
      { id: "auto", displayName: "Automatic", isDefault: false },
      { id: "provider-latest", displayName: "Latest", isDefault: false },
    ];
    renderWithTooltips(
      <Composer
        {...composerProps({
          showEffort: false,
          showModels: true,
          modelPickerKind: "kiro",
          codexModelOptions: options,
        })}
      />,
    );

    await openSessionModels();
    await screen.findByTestId("composer-agent-config-menu");
    expect(screen.queryByRole("menuitemcheckbox", { name: "Default" })).toBeNull();
    expect(screen.getByRole("menuitemcheckbox", { name: "Automatic" })).toBeVisible();
    expect(screen.getByRole("menuitemcheckbox", { name: "Latest" })).toBeVisible();
  });

  it.each([
    "claude",
    "codex",
    "cursor",
    "kiro",
    "opencode",
    "pi",
    "devin",
    "acp",
    "configured",
  ] as const)("selects alternate and reapplies the %s default row", async (modelPickerKind) => {
    const options = [
      { id: "primary", displayName: "Primary", isDefault: true },
      { id: "alternate", displayName: "Alternate" },
    ];
    const setModel = vi.fn().mockResolvedValue(true);
    useChatStore.setState({ setModel, codexModelOptions: options });
    renderWithTooltips(
      <Composer
        {...composerProps({
          showEffort: false,
          showModels: true,
          modelPickerKind,
          codexModelOptions: options,
        })}
      />,
    );

    await openSessionModels();
    // A catalog default alone is not evidence of the session's current model.
    expect(screen.getByRole("menuitemcheckbox", { name: "Primary" })).toHaveAttribute(
      "aria-checked",
      "false",
    );
    expect(screen.queryByRole("menuitemcheckbox", { name: "Default" })).toBeNull();
    fireEvent.click(screen.getByRole("menuitemcheckbox", { name: "Alternate" }));
    await waitFor(() => expect(setModel).toHaveBeenCalledWith("alternate", expect.anything()));
    act(() => useChatStore.setState({ sessionModelOverride: "alternate", llmModel: "alternate" }));

    await openSessionModels();
    fireEvent.click(screen.getByRole("menuitemcheckbox", { name: "Primary" }));
    const resetsToDefault =
      modelPickerKind === "opencode" ||
      modelPickerKind === "acp" ||
      modelPickerKind === "configured";
    await waitFor(() =>
      expect(setModel).toHaveBeenLastCalledWith(resetsToDefault ? null : "primary", {
        expectConfirmation: modelPickerKind === "claude" || modelPickerKind === "codex",
      }),
    );
    expect(setModel).toHaveBeenCalledTimes(2);
  });

  it.each(["opencode", "acp"] as const)(
    "synthesizes a resettable Default row for %s catalogs without a marked default",
    async (modelPickerKind) => {
      const options = [
        { id: "primary", displayName: "Primary", isDefault: false },
        { id: "alternate", displayName: "Alternate", isDefault: false },
      ];
      const setModel = vi.fn().mockResolvedValue(true);
      useChatStore.setState({
        setModel,
        codexModelOptions: options,
        llmModel: null,
        sessionModelOverride: null,
      });
      renderWithTooltips(
        <Composer
          {...composerProps({
            showEffort: false,
            showModels: true,
            modelPickerKind,
            codexModelOptions: options,
          })}
        />,
      );

      await openSessionModels();
      const defaultRow = screen.getByTestId("composer-agent-model-default");
      expect(defaultRow).toHaveTextContent("Default");
      expect(defaultRow).toHaveAttribute("aria-checked", "true");
      fireEvent.click(defaultRow);
      await waitFor(() => expect(setModel).toHaveBeenCalledWith(null, expect.anything()));

      act(() =>
        useChatStore.setState({ sessionModelOverride: "alternate", llmModel: "alternate" }),
      );
      await openSessionModels();
      expect(screen.getByTestId("composer-agent-model-default")).toHaveAttribute(
        "aria-checked",
        "false",
      );
    },
  );

  it.each([
    ["claude", "sonnet[1m]", "Sonnet 5 (1M context)"],
    ["codex", "gpt-5.5", "Codex Pretty 5.5"],
    ["cursor", "composer-2.5", "Composer 2.5"],
    ["kiro", "claude-haiku-4-5", "Claude Haiku 4.5"],
    ["opencode", "anthropic/claude-sonnet-4", "anthropic/claude-sonnet-4"],
    ["acp", "private/fast", "Private Fast"],
  ] as const)(
    "renders %s catalog metadata verbatim in the model row",
    async (modelPickerKind, id, displayName) => {
      useChatStore.setState({ llmModel: id, sessionModelOverride: id });
      renderWithTooltips(
        <Composer
          {...composerProps({
            showEffort: false,
            showModels: true,
            modelPickerKind,
            codexModelOptions: [{ id, model: `wire/${id}`, displayName }],
          })}
        />,
      );

      await openSessionModels();
      const row = screen.getByRole("menuitemcheckbox", { name: displayName });
      expect(row).toHaveAttribute("data-model-id", id);
      expect(row).toHaveTextContent(displayName);
    },
  );

  it("appends an unknown reported Codex model as the checked current row", async () => {
    useChatStore.setState({
      llmModel: "gpt-unlisted",
      sessionModelOverride: null,
      sessionModelSeeded: false,
    });
    renderWithTooltips(
      <Composer
        {...composerProps({
          showEffort: false,
          showModels: true,
          modelPickerKind: "codex",
          codexModelOptions: [{ id: "gpt-5.5", displayName: "Codex Pretty 5.5" }],
        })}
      />,
    );

    await openSessionModels();
    expect(
      screen.getByRole("menuitemcheckbox", { name: "gpt-unlisted (current)" }),
    ).toHaveAttribute("aria-checked", "true");
    expect(screen.getByRole("menuitemcheckbox", { name: "Codex Pretty 5.5" })).toHaveAttribute(
      "aria-checked",
      "false",
    );
  });

  it("names the model Codex's Default resolves to, like the new-session gear", async () => {
    const options = [
      { id: "gpt-5.6-sol", displayName: "GPT-5.6-Sol" },
      { id: "gpt-5.6-luna", displayName: "GPT-5.6-Luna", isDefault: true },
    ];
    renderWithTooltips(
      <Composer
        {...composerProps({
          showEffort: false,
          showModels: true,
          modelPickerKind: "codex",
          codexModelOptions: options,
        })}
      />,
    );

    await openSessionModels();
    await screen.findByTestId("composer-agent-config-menu");
    // A bare "Default" was the bug: this gear and the new-session gear named
    // the same unpinned session's model differently, so neither told the user
    // which model Codex would actually run.
    expect(screen.getByRole("menuitemcheckbox", { name: "GPT-5.6-Luna" })).toBeTruthy();
  });

  it("names the model Claude's Default resolves to, like Codex", async () => {
    // The claude branch used to discard the catalog's isDefault marker, so
    // its gear read a bare "Default" while codex named the model — the same
    // shared labeling now serves both harnesses.
    const options = [
      { id: "sonnet", model: "claude-sonnet-5", displayName: "Sonnet 5" },
      {
        id: "opus[1m]",
        model: "claude-opus-4-8[1m]",
        displayName: "Opus 4.8 (1M context)",
        isDefault: true,
      },
    ];
    renderWithTooltips(
      <Composer
        {...composerProps({
          showEffort: false,
          showModels: true,
          modelPickerKind: "claude",
          codexModelOptions: options,
        })}
      />,
    );

    await openSessionModels();
    await screen.findByTestId("composer-agent-config-menu");
    expect(screen.getByRole("menuitemcheckbox", { name: "Opus 4.8 (1M context)" })).toBeTruthy();
  });

  it("does not open the modal via bare /model when the gear is disabled (unreachable)", async () => {
    // Bare /model bumps the open nonce; on an unreachable session the gear is
    // inert, so the nonce must NOT open a modal that can't apply a change.
    const options = [{ id: "opus", model: "opus", displayName: "Opus" }] as never;
    useChatStore.setState({ codexModelOptions: options });
    renderWithTooltips(
      <Composer
        {...composerProps({
          showModels: true,
          modelPickerKind: "claude",
          unreachable: true,
          codexModelOptions: options,
        })}
      />,
    );
    const modelTextarea = document.querySelector("textarea") as HTMLTextAreaElement;
    fireEvent.change(modelTextarea, { target: { value: "/model" } });
    fireEvent.keyDown(modelTextarea, { key: "Enter", code: "Enter" });
    // Give the nonce effect a tick; the modal must stay closed.
    await waitFor(() => expect(gear()).toHaveAttribute("aria-disabled", "true"));
    expect(screen.queryByTestId("composer-config-modal")).toBeNull();
  });

  it("keeps Codex models in the primary picker alongside Smart Routing", async () => {
    // Regression: Codex has a Model dropdown, so Smart Routing must be an option
    // inside it (like Claude) — NOT a separate switch alongside the dropdown.
    renderWithTooltips(
      <Composer
        {...composerProps({
          showModels: true,
          modelPickerKind: "codex",
          costRoutingEligible: true,
        })}
      />,
    );
    await openSessionModels();
    await screen.findByTestId("composer-agent-config-menu");
    expect(screen.getByTestId("composer-agent-models")).toBeTruthy();
    expect(screen.queryByTestId("composer-config-smart-routing")).toBeNull();
  });

  it("serializes immediate model and effort changes", async () => {
    // Claude-native types /model and /effort as separate terminal commands, so
    // Save must await the model PATCH before firing effort — otherwise the two
    // injections interleave into one bad line. This pins that ordering.
    const calls: string[] = [];
    let resolveModel: () => void = () => {};
    const setModel = vi.fn().mockImplementation(() => {
      calls.push("model");
      return new Promise<void>((r) => {
        resolveModel = r;
      });
    });
    const setEffort = vi.fn().mockImplementation(() => {
      calls.push("effort");
      return Promise.resolve();
    });
    const options = [
      { id: "opus", model: "opus", displayName: "Opus" },
      { id: "sonnet", model: "sonnet", displayName: "Sonnet" },
    ] as never;
    useChatStore.setState({
      setModel,
      setEffort,
      sessionReasoningEffort: "high",
      codexModelOptions: options,
    });
    renderWithTooltips(
      <Composer
        {...composerProps({
          showModels: true,
          showEffort: true,
          modelPickerKind: "claude",
          codexModelOptions: options,
        })}
      />,
    );
    await openSessionModels();
    await screen.findByTestId("composer-agent-config-menu");
    // Draft a new model and a new effort.
    fireEvent.click(
      document.querySelector('[data-testid="composer-agent-model-sonnet"]') as Element,
    );
    const configRow = screen.getByTestId("composer-agent-edit");
    expect(configRow).toHaveAttribute("data-disabled");
    for (const choice of screen.queryAllByRole("menuitemcheckbox")) {
      if (choice.getAttribute("data-effort-level")) expect(choice).toHaveAttribute("data-disabled");
    }
    expect(setModel).toHaveBeenCalledTimes(1);
    expect(setEffort).not.toHaveBeenCalled();

    // Model fires first and effort waits for its promise to resolve.
    await waitFor(() =>
      expect(setModel).toHaveBeenCalledWith("sonnet", { expectConfirmation: true }),
    );
    expect(setEffort).not.toHaveBeenCalled();
    resolveModel();
    await waitFor(() =>
      expect(screen.getByTestId("composer-agent-edit")).not.toHaveAttribute("data-disabled"),
    );
    await openSessionEfforts();
    fireEvent.click(screen.getByTestId("composer-agent-effort-low"));
    await waitFor(() => expect(setEffort).toHaveBeenCalledWith("low"));
    expect(screen.getByTestId("composer-agent-menu")).toBeInTheDocument();
    expect(calls).toEqual(["model", "effort"]);
  });

  it.each([
    { runnerOnline: false, explained: true },
    { runnerOnline: true, explained: false },
  ])(
    "explains a model pick held open by a session wake (runnerOnline=$runnerOnline)",
    async ({ runnerOnline, explained }) => {
      // The server wakes a disconnected native session before switching its model,
      // so the locked picker must say why it is waiting.
      let resolveModel: () => void = () => {};
      const setModel = vi.fn().mockImplementation(
        () =>
          new Promise<void>((resolve) => {
            resolveModel = resolve;
          }),
      );
      const options = [
        { id: "opus", model: "opus", displayName: "Opus" },
        { id: "sonnet", model: "sonnet", displayName: "Sonnet" },
      ] as never;
      // Native by harness alone: a custom agent on a native harness has no wrapper label.
      useChatStore.setState({
        setModel,
        isNativeTerminalSession: true,
        codexModelOptions: options,
      });
      renderWithTooltips(
        <Composer
          {...composerProps({
            showModels: true,
            modelPickerKind: "claude",
            codexModelOptions: options,
            runnerOnline,
          })}
        />,
      );
      await openSessionModels();
      fireEvent.click(screen.getByTestId("composer-agent-model-sonnet"));
      await waitFor(() => expect(setModel).toHaveBeenCalled());
      const notice = screen.queryByTestId("composer-agent-starting-session");
      if (explained) expect(notice).toHaveTextContent("Starting the session to switch models…");
      else expect(notice).toBeNull();

      act(() => resolveModel());
      await waitFor(() =>
        expect(screen.getByTestId("composer-agent-edit")).not.toHaveAttribute("data-disabled"),
      );
      expect(screen.queryByTestId("composer-agent-starting-session")).toBeNull();
    },
  );

  it.each(["menu", "shortcut"])(
    "leaves no lingering error indicator when a %s config update fails",
    async (entry) => {
      if (entry === "shortcut") {
        vi.useFakeTimers();
        onTestFinished(() => {
          vi.useRealTimers();
        });
      }
      const setModel = vi.fn().mockRejectedValue(new Error("Host stopped responding"));
      const options = [
        { id: "opus", model: "opus", displayName: "Opus" },
        { id: "sonnet", model: "sonnet", displayName: "Sonnet" },
      ] as never;
      useChatStore.setState({ setModel, codexModelOptions: options, llmModel: "opus" });
      renderWithTooltips(
        <Composer
          {...composerProps({
            showModels: true,
            modelPickerKind: "claude",
            codexModelOptions: options,
          })}
        />,
      );

      if (entry === "menu") {
        await openSessionModels();
        fireEvent.click(screen.getByTestId("composer-agent-model-sonnet"));
      } else {
        textarea().focus();
        fireEvent.keyDown(textarea(), { code: "KeyM", ctrlKey: true, altKey: true });
        expect(setModel).not.toHaveBeenCalled();
        await act(() => vi.advanceTimersByTimeAsync(2_000));
      }
      expect(setModel).toHaveBeenCalledWith("sonnet", { expectConfirmation: true });
      if (entry === "menu") {
        await waitFor(() =>
          expect(screen.getByTestId("composer-agent-edit")).not.toHaveAttribute("data-disabled"),
        );
      } else {
        expect(screen.getByTestId("composer-agent-model-opus")).toHaveAttribute(
          "aria-checked",
          "true",
        );
        expect(textarea()).toHaveFocus();
        expect(screen.getByTestId("composer-agent-config-value")).toHaveTextContent("Opus");
      }
      expect(screen.queryByTestId("composer-config-error")).not.toBeInTheDocument();
      expect(screen.queryByText("Host stopped responding")).not.toBeInTheDocument();
    },
  );

  it("recomputes the Codex effort ladder after a confirmed model change and drops an unsupported level", async () => {
    // Codex advertises a per-model effort ladder. Drafting a lower-ceiling
    // model (Luna, no "ultra") must refresh the dropdown to that model's levels
    // and drop a picked level it can't run — else Save would send Sol's "ultra"
    // to Luna, and the dropdown would show a rung Luna rejects.
    const codexOptions = [
      {
        id: "gpt-5.6-sol",
        model: "gpt-5.6-sol",
        displayName: "GPT-5.6-Sol",
        isDefault: true,
        supportedReasoningEfforts: [
          { reasoningEffort: "low" },
          { reasoningEffort: "medium" },
          { reasoningEffort: "high" },
          { reasoningEffort: "xhigh" },
          { reasoningEffort: "max" },
          { reasoningEffort: "ultra" },
        ],
      },
      {
        id: "gpt-5.6-luna",
        model: "gpt-5.6-luna",
        displayName: "GPT-5.6-Luna",
        supportedReasoningEfforts: [
          { reasoningEffort: "low" },
          { reasoningEffort: "medium" },
          { reasoningEffort: "high" },
          { reasoningEffort: "xhigh" },
          { reasoningEffort: "max" },
        ],
      },
    ] as never;
    useChatStore.setState({
      setModel: vi.fn().mockResolvedValue(true),
      setEffort: vi.fn().mockResolvedValue(undefined),
      sessionReasoningEffort: "ultra",
      llmModel: "gpt-5.6-sol",
      codexModelOptions: codexOptions,
      refreshSessionOverrides: vi.fn().mockResolvedValue(undefined),
    });
    renderWithTooltips(
      <Composer
        {...composerProps({
          showModels: true,
          showEffort: true,
          modelPickerKind: "codex",
          effortLevels: ["low", "medium", "high", "xhigh", "max", "ultra"],
          codexModelOptions: codexOptions,
        })}
      />,
    );
    await openSessionModels();
    await screen.findByTestId("composer-agent-config-menu");

    await openSessionEfforts();
    // Sol starts on ultra.
    expect(screen.getByTestId("composer-agent-effort-ultra")).toHaveAttribute(
      "aria-checked",
      "true",
    );

    // Switch to Luna, whose ceiling is "max".
    await openSessionModels();
    fireEvent.click(
      document.querySelector('[data-testid="composer-agent-model-gpt-5.6-luna"]') as Element,
    );

    // The picked ultra is dropped (back to Default) and no longer offered,
    // while Luna's own max stays.
    await waitFor(() => expect(useChatStore.getState().setEffort).toHaveBeenCalledWith(null));
    act(() => useChatStore.setState({ llmModel: "gpt-5.6-luna", sessionReasoningEffort: null }));
    await openSessionEfforts();
    expect(screen.queryByTestId("composer-agent-effort-default")).toBeNull();
    expect(document.querySelector('[data-testid="composer-agent-effort-ultra"]')).toBeNull();
    expect(document.querySelector('[data-testid="composer-agent-effort-max"]')).not.toBeNull();
  });

  it("re-pins the model when turning Smart Routing off, even if the shown model is unchanged", async () => {
    // Routing-on clears the applied override but keeps the cross-session sticky
    // (sessionModelOverride), so the modal shows that model as "resolved". Turning
    // routing off by re-picking that same model must still PATCH setModel —
    // otherwise the pin is silently dropped and the session falls back to
    // default. Regression for the resolvedModelId short-circuit false-negative.
    const setModel = vi.fn().mockResolvedValue(true);
    const setCostControlMode = vi.fn().mockResolvedValue(undefined);
    const options = [
      { id: "opus", model: "opus", displayName: "Opus" },
      { id: "sonnet", model: "sonnet", displayName: "Sonnet" },
    ] as never;
    useChatStore.setState({
      setModel,
      setCostControlMode,
      // Routing on with no applied override.
      costControlModeOverride: "on",
      sessionModelOverride: null,
      codexModelOptions: options,
    });
    renderWithTooltips(
      <Composer
        {...composerProps({
          showModels: true,
          modelPickerKind: "claude",
          costRoutingEligible: true,
          codexModelOptions: options,
        })}
      />,
    );
    await openSessionModels();
    await screen.findByTestId("composer-agent-config-menu");
    // Turn routing off by picking the same model the modal already shows.
    fireEvent.click(document.querySelector('[data-testid="composer-agent-model-opus"]') as Element);
    // The pin must be re-applied AND routing cleared.
    await waitFor(() =>
      expect(setModel).toHaveBeenCalledWith("opus", { expectConfirmation: true }),
    );
    expect(setCostControlMode).toHaveBeenCalledWith("off");
  });

  it("keeps Claude models in the primary picker alongside Smart Routing", async () => {
    renderWithTooltips(
      <Composer
        {...composerProps({
          showModels: true,
          modelPickerKind: "claude",
          costRoutingEligible: true,
        })}
      />,
    );
    await openSessionModels();
    await screen.findByTestId("composer-agent-config-menu");
    // Claude gets the Model select instead of a standalone routing switch.
    expect(screen.getByTestId("composer-agent-models")).toBeTruthy();
    expect(screen.queryByTestId("composer-config-smart-routing")).toBeNull();
  });

  // A routed session is pinned to the router's fully-qualified pick, which the
  // harness catalog carries only under an alias — the Model row used to render
  // blank because no option declared that value.
  describe("routed model not in the harness catalog", () => {
    const ROUTED = "databricks-claude-opus-4-8";
    const options = [
      { id: "opus", model: "opus", displayName: "Opus" },
      { id: "sonnet", model: "sonnet", displayName: "Sonnet" },
    ] as never;

    async function openModalOnRoutedSession(setModel = vi.fn().mockResolvedValue(undefined)) {
      useChatStore.setState({
        setModel,
        codexModelOptions: options,
        sessionModelOverride: ROUTED,
        // The forwarder reported the routed model — the display authority.
        llmModel: ROUTED,
        // Routing pinned the model; the session's own routing switch is unset.
        costControlModeOverride: null,
      });
      renderWithTooltips(
        <Composer
          {...composerProps({
            showModels: true,
            modelPickerKind: "claude",
            costRoutingEligible: true,
            codexModelOptions: options,
          })}
        />,
      );
      await openSessionModels();
      await screen.findByTestId("composer-agent-config-menu");
      return setModel;
    }

    it("names the model the session is on instead of rendering blank", async () => {
      await openModalOnRoutedSession();
      expect(screen.getByTestId("composer-agent-models")).toHaveTextContent("claude-opus-4-8");
    });

    it("pins nothing when opening and closing the model picker", async () => {
      const setModel = await openModalOnRoutedSession();
      fireEvent.keyDown(screen.getByTestId("composer-agent-config-menu"), { key: "Escape" });
      expect(setModel).not.toHaveBeenCalled();
    });

    it("still commits a real pick made from the catalog", async () => {
      const setModel = await openModalOnRoutedSession();
      fireEvent.click(screen.getByRole("menuitemcheckbox", { name: "Sonnet" }));
      await waitFor(() =>
        expect(setModel).toHaveBeenCalledWith("sonnet", { expectConfirmation: true }),
      );
    });
  });
});

const skillsFixture = create<{
  skills: SkillSummary[];
  skillsStatus: SkillsStatus | null;
  refetch: ReturnType<typeof vi.fn>;
}>(() => ({ skills: [], skillsStatus: null, refetch: vi.fn() }));

vi.mock("@/hooks/useSkills", () => ({
  useSkills: ({ starting }: { starting: boolean }) => {
    const state = skillsFixture();
    return {
      ...state,
      skillsStatus:
        state.skillsStatus === "unavailable" && starting ? "loading" : state.skillsStatus,
    };
  },
}));

beforeEach(() => skillsFixture.setState({ skills: [], skillsStatus: null, refetch: vi.fn() }));

function setComposerState(
  patch: Partial<ChatState> & { skills?: SkillSummary[]; skillsStatus?: SkillsStatus | null },
) {
  const { skills, skillsStatus, ...chat } = patch;
  useChatStore.setState(chat);
  skillsFixture.setState({
    ...(skills === undefined ? {} : { skills }),
    ...(skillsStatus === undefined ? {} : { skillsStatus }),
  });
}

describe("Composer attachment picker", () => {
  afterEach(() => {
    cleanup();
  });

  it("accepts the workspace types in the file picker filter", () => {
    render(<Composer {...composerProps()} />);

    const input = document.querySelector('input[type="file"]') as HTMLInputElement;
    // Without these the OS picker hides the very files the server now accepts.
    expect(input.accept).toContain(".zip");
    expect(input.accept).toContain(".docx");
  });
});

describe("saved sandbox inference policy", () => {
  let previous: ChatState;
  beforeEach(() => {
    previous = useChatStore.getState();
    useChatStore.setState({
      conversationId: "conv_policy",
      sessionHarness: "claude-sdk",
      sessionModelOverride: null,
      sessionModelSeeded: false,
      llmModel: "private/default",
      costControlModeOverride: null,
      pendingModelChange: null,
      setModel: vi.fn().mockResolvedValue(undefined),
    });
  });
  afterEach(() => {
    cleanup();
    useChatStore.setState(previous, true);
  });

  it.each(["private/default", "private/fast", null])(
    "offers the saved shortlist with the known model %s checked",
    async (llmModel) => {
      useChatStore.setState({ llmModel });
      renderWithTooltips(
        <Composer
          {...composerProps({
            showModels: true,
            showEffort: false,
            modelPickerKind: "configured",
            inferenceConfigured: true,
            codexModelOptions: [
              { id: "private/default", displayName: "Primary", isDefault: true },
              { id: "private/fast", displayName: "Fast" },
            ],
          })}
        />,
      );
      await openSessionModels();
      expect(screen.queryByTestId("composer-agent-model-default")).toBeNull();
      expect(screen.getByRole("menuitemcheckbox", { name: "Primary" })).toHaveAttribute(
        "aria-checked",
        String(llmModel === "private/default"),
      );
      expect(screen.getByRole("menuitemcheckbox", { name: "Fast" })).toHaveAttribute(
        "aria-checked",
        String(llmModel === "private/fast"),
      );
      fireEvent.click(screen.getByRole("menuitemcheckbox", { name: "Fast" }));
      await waitFor(() =>
        expect(useChatStore.getState().setModel).toHaveBeenCalledWith("private/fast", {
          expectConfirmation: false,
        }),
      );
    },
  );

  it.each([
    { error: null, options: [] },
    { error: "The gateway could not be reached.", options: [] },
    {
      error: "The gateway could not be reached.",
      options: [{ id: "private/default", displayName: "Primary", isDefault: true }],
    },
  ])(
    "disables reset when the saved catalog is unavailable ($error, $options)",
    async ({ error, options }) => {
      renderWithTooltips(
        <Composer
          {...composerProps({
            showModels: true,
            showEffort: false,
            modelPickerKind: "configured",
            inferenceConfigured: true,
            inferenceError: error,
            codexModelOptions: options,
          })}
        />,
      );
      await openSessionModels();
      const models = within(screen.getByTestId("composer-agent-models"));
      expect(models.getByRole("status")).toHaveTextContent(
        error ?? "No usable models are available for this session.",
      );
      expect(screen.queryByRole("menuitem", { name: "Use default model" })).toBeNull();
      expect(screen.queryByRole("menuitemcheckbox", { name: "Default" })).toBeNull();
      for (const choice of screen.getAllByRole("menuitemcheckbox")) {
        expect(choice).toHaveAttribute("aria-disabled", "true");
        fireEvent.click(choice);
      }
      expect(useChatStore.getState().setModel).not.toHaveBeenCalled();
    },
  );
});

type ServerInfo = typeof FALLBACK_SERVER_INFO;
const codeMirrorServerInfo: ServerInfo = {
  ...FALLBACK_SERVER_INFO,
  features: { chat_composer_codemirror: true },
};

/** The composer under `info`'s features, with its handle and a rerender under other features. */
function renderComposerWith(props: ReturnType<typeof composerProps>, info: ServerInfo) {
  const ref = createRef<ComponentRef<typeof Composer>>();
  const ui = (serverInfo: ServerInfo) => (
    <CapabilitiesProvider info={serverInfo}>
      <TooltipProvider>
        <Composer {...props} ref={ref} />
      </TooltipProvider>
    </CapabilitiesProvider>
  );
  const view = render(ui(info));
  return { ...view, ref, switchTo: (next: ServerInfo) => view.rerender(ui(next)) };
}

/** The message box once the CodeMirror editor has taken it over. */
async function editorReady() {
  await waitFor(() => expect(screen.getByLabelText("Message the agent")).toHaveClass("cm-content"));
  return screen.getByLabelText("Message the agent");
}

describe("Composer with the CodeMirror release flag on", () => {
  const codeMirrorInfo = codeMirrorServerInfo;
  beforeEach(() => resetCodeMirrorComposerLoadForTests(async () => CodeMirrorModule));
  afterEach(() => resetCodeMirrorComposerLoadForTests());

  it("keeps the CodeMirror draft and its quote card moving into a space's popover and back", async () => {
    const popover = document.createElement("div");
    document.body.append(popover);
    onTestFinished(() => popover.remove());
    const props = composerProps();
    const ref = createRef<ComponentRef<typeof Composer>>();
    const ui = (target: HTMLElement | null) => (
      <CapabilitiesProvider info={codeMirrorInfo}>
        <TooltipProvider>
          <Composer {...props} ref={ref} portalTarget={target} />
        </TooltipProvider>
      </CapabilitiesProvider>
    );
    const view = render(ui(null));
    let editor = await editorReady();
    act(() => ref.current?.appendReplyQuote("Signups climbed"));
    editor = await editorReady();
    act(() => insertComposerText(composerTargetOf(editor)!, "Make it bars"));

    view.rerender(ui(popover));
    await waitFor(() => expect(popover.querySelector(".cm-content")).not.toBeNull());
    expect(screen.getByTestId("composer-reply-quote")).toHaveTextContent("Signups climbed");
    view.rerender(ui(null));
    await waitFor(() => expect(popover.querySelector(".cm-content")).toBeNull());
    editor = await editorReady();
    expect(screen.getByTestId("composer-reply-quote")).toHaveTextContent("Signups climbed");

    fireEvent.keyDown(editor, { key: "Enter" });
    const [sentText, , sentReply] = vi.mocked(props.onSend).mock.calls[0]!;
    expect(sentText).toBe("> Signups climbed\n\nMake it bars");
    expect(sentReply?.quotes).toEqual([{ before: "", text: "Signups climbed" }]);
  });

  it("counts only the typed text, not a quote card, toward the sandbox prewarm", async () => {
    setComposerState({ conversationId: "conv_prewarm" });
    const retry = vi.spyOn(sessionsApi, "retrySession").mockResolvedValue({ queued: false });
    onTestFinished(() => {
      retry.mockRestore();
      cleanup();
      clearSessionDrafts();
    });
    const ref = createRef<ComponentRef<typeof Composer>>();
    render(
      <CapabilitiesProvider info={codeMirrorInfo}>
        <PrewarmWakeListener sessionId="conv_prewarm" />
        <Composer {...composerProps()} ref={ref} />
      </CapabilitiesProvider>,
    );
    act(() => ref.current?.appendReplyQuote("Signups climbed every week this quarter"));
    let editor = await editorReady();
    act(() => insertComposerText(composerTargetOf(editor)!, "Why?"));
    expect(retry).not.toHaveBeenCalled();

    editor = await editorReady();
    act(() => insertComposerText(composerTargetOf(editor)!, " Make it bars"));
    expect(retry).toHaveBeenCalledExactlyOnceWith("conv_prewarm");
  });

  it("renders the main composer on CodeMirror and sends a typed message", async () => {
    const props = composerProps();
    render(
      <CapabilitiesProvider info={codeMirrorInfo}>
        <Composer {...props} />
      </CapabilitiesProvider>,
    );
    await waitFor(() =>
      expect(screen.getByLabelText("Message the agent")).toHaveClass("cm-content"),
    );
    const editor = screen.getByLabelText("Message the agent");

    act(() => insertComposerText(composerTargetOf(editor)!, "ship the fix"));
    fireEvent.keyDown(editor, { key: "Enter" });

    expect(props.onSend).toHaveBeenCalledExactlyOnceWith("ship the fix", undefined);
    await waitFor(() => expect(composerTargetOf(editor)?.value).toBe(""));
  });

  const commandMarks = () =>
    Array.from(document.querySelectorAll('[data-testid="composer-command-token"]'), (mark) => [
      mark.textContent,
      mark.className,
    ]);
  async function renderEditor(props: ReturnType<typeof composerProps>) {
    renderComposerWith(props, codeMirrorInfo);
    return editorReady();
  }

  it("tints a built-in typed in another case in the editor, as it still runs", async () => {
    const { sessionHarness } = useChatStore.getState();
    onTestFinished(() => useChatStore.setState({ sessionHarness }));
    setComposerState({ conversationId: "conv_codemirror_goal", sessionHarness: "codex-native" });
    const editor = await renderEditor(composerProps({ showGoalControl: true }));
    act(() => insertComposerText(composerTargetOf(editor)!, "/Goal Fix CI"));
    expect(commandMarks()).toEqual([["/Goal", COMMAND_TOKEN_CLASS]]);
    expect(editor).toHaveAttribute("data-slash-command", "true");
  });

  it("tints a known command in the editor but not an unknown one", async () => {
    setComposerState({
      conversationId: "conv_codemirror_tint",
      skills: [{ name: "team", description: "Run a team" }],
    });
    const editor = await renderEditor(composerProps());
    act(() => insertComposerText(composerTargetOf(editor)!, "/team fix it"));
    expect(commandMarks()).toEqual([["/team", COMMAND_TOKEN_CLASS]]);
    expect(editor).toHaveAttribute("data-slash-command", "true");

    act(() => insertComposerText(composerTargetOf(editor)!, "/typo", 0, 5));
    expect(commandMarks()).toEqual([]);
    expect(editor).not.toHaveAttribute("data-slash-command");
  });

  it("tints a codex-native owner's `!` in the editor and sends the shell command unchanged", async () => {
    const { sessionHarness } = useChatStore.getState();
    onTestFinished(() => useChatStore.setState({ sessionHarness }));
    setComposerState({ conversationId: "conv_codemirror_shell", skills: [], blocks: [] });
    useChatStore.setState({ sessionHarness: "codex-native" });
    const props = composerProps({ isNativeWrapper: true, permissionLevel: null });
    const editor = await renderEditor(props);
    act(() => insertComposerText(composerTargetOf(editor)!, "!git status"));
    expect(commandMarks()).toEqual([["!", COMMAND_TOKEN_CLASS]]);
    expect(editor).toHaveAttribute("data-shell-command", "true");
    expect(editor).toHaveAccessibleDescription("Shell command");

    fireEvent.keyDown(editor, { key: "Enter" });
    expect(props.onSend).toHaveBeenCalledExactlyOnceWith("!git status", undefined);
  });
});

describe("Composer model and effort in ⌘K", () => {
  const settingLabels = () =>
    registeredPaletteCommands()
      .filter((command) => command.setting)
      .map((command) => command.label);

  function renderOpenSessionComposer(quickPickPalette: boolean) {
    const previous = useChatStore.getState();
    onTestFinished(() => {
      useChatStore.setState(previous, true);
      usePaletteCommandsStore.setState({ groups: {} });
    });
    composerPaletteSettings.renders = 0;
    useChatStore.setState({ conversationId: "conv_models", llmModel: "opus" });
    render(
      <CapabilitiesProvider
        info={{ ...FALLBACK_SERVER_INFO, features: { quick_pick_palette: quickPickPalette } }}
      >
        <TooltipProvider>
          <Composer
            {...composerProps({
              showModels: true,
              showEffort: true,
              modelPickerKind: "claude",
              codexModelOptions: CLAUDE_MODEL_OPTIONS,
            })}
          />
        </TooltipProvider>
      </CapabilitiesProvider>,
    );
  }

  it("offers the open session's Model and Reasoning Effort with quick_pick_palette on", () => {
    renderOpenSessionComposer(true);
    expect(settingLabels()).toEqual(expect.arrayContaining(["Model", "Reasoning Effort"]));
  });

  it("mounts neither with quick_pick_palette off", () => {
    renderOpenSessionComposer(false);
    expect(composerPaletteSettings.renders).toBe(0);
    expect(settingLabels()).not.toContain("Model");
    expect(settingLabels()).not.toContain("Reasoning Effort");
  });
});

describe("Composer /model list in the CodeMirror editor", () => {
  const codeMirrorInfo = codeMirrorServerInfo;
  const modelConv = "conv_model_list";
  let previous: ChatState;

  beforeEach(() => {
    resetCodeMirrorComposerLoadForTests(async () => CodeMirrorModule);
    clearSessionDrafts();
    previous = useChatStore.getState();
  });
  afterEach(() => {
    cleanup();
    resetCodeMirrorComposerLoadForTests();
    // Unbind before the restore, so the conversation's entry can't re-mirror over it.
    bindConversationForTest(null);
    useChatStore.setState(previous, true);
  });

  /** A CodeMirror composer on a claude-native session whose catalog is loaded. */
  async function renderModelComposer(
    overrides: Partial<Parameters<typeof Composer>[0]> = {},
    store: Parameters<typeof setComposerState>[0] = {},
  ) {
    const setModel = vi.fn().mockResolvedValue(undefined);
    // The conversation entry outlives each test; binding re-mirrors its state onto
    // the root projection, which a plain setState of the same values would not. The
    // entry also keeps a previous test's blocks, so the pending-elicitation lock clears.
    bindConversationForTest(modelConv, {
      sessionHarness: "claude-native",
      sessionModelOverride: null,
      llmModel: "sonnet",
      costControlModeOverride: null,
      blocks: [],
    });
    setComposerState({ setModel, ...store });
    renderComposerWith(
      composerProps({
        showModels: true,
        showEffort: false,
        modelPickerKind: "claude",
        codexModelOptions: CLAUDE_MODEL_OPTIONS,
        isNativeWrapper: true,
        ...overrides,
      }),
      codeMirrorInfo,
    );
    const editor = await editorReady();
    act(() => composerTargetOf(editor)?.focus());
    return { editor, setModel };
  }

  const type = (editor: HTMLElement, text: string) => {
    const target = composerTargetOf(editor);
    if (target === null) throw new Error("composer input missing");
    act(() => insertComposerText(target, text));
  };

  const activeModelRow = () =>
    document.querySelector('[data-testid^="slash-model-option-"][aria-selected="true"]');

  it("lists the session's models with the current one checked, input as a combobox", async () => {
    const { editor } = await renderModelComposer();
    type(editor, "/model ");
    const menu = await screen.findByTestId("slash-model-menu");
    expect(within(menu).getAllByRole("option")).toHaveLength(CLAUDE_MODEL_OPTIONS.length);
    expect(within(menu).getByTestId("slash-model-option-sonnet").querySelector("svg")).toBeTruthy();
    expect(within(menu).getByTestId("slash-model-option-opus").querySelector("svg")).toBeNull();
    expect(editor).toHaveAttribute("role", "combobox");
    expect(editor).toHaveAttribute("aria-expanded", "true");
    expect(editor.getAttribute("aria-controls")).toBe(within(menu).getByRole("listbox").id);
    // The desktop shell yields Ctrl-N to a marked pick list while the list is open,
    // and the approve hotkey leaves Esc to an open suggestions menu.
    const card = document.querySelector("[data-composer-card]");
    expect(card).toHaveAttribute("data-pick-list-input");
    expect(card).toHaveAttribute("data-suggestions-open", "true");
    expect(within(menu).getByRole("status")).toHaveTextContent("5 models match");
    type(editor, "s");
    expect(
      within(await screen.findByTestId("slash-model-menu")).getByRole("status"),
    ).toHaveTextContent("3 models match");
  });

  it("keeps the list closed and sends a draft with an attachment as a message", async () => {
    const onSend = vi.fn();
    const { editor } = await renderModelComposer({ onSend });
    fireEvent.change(document.querySelector('input[type="file"]') as HTMLInputElement, {
      target: { files: [new File(["hello"], "notes.txt", { type: "text/plain" })] },
    });
    expect(screen.getByText("notes.txt")).toBeTruthy();
    type(editor, "/model ");
    expect(screen.queryByTestId("slash-model-menu")).toBeNull();
    // With an attachment, the text sends as a plain message.
    fireEvent.keyDown(editor, { key: "Enter" });
    expect(onSend).toHaveBeenCalledWith("/model", [expect.any(File)]);
    expect(screen.queryByTestId("composer-agent-config-menu")).toBeNull();
  });

  it.each([
    ["a pending approval", true],
    ["a send-disabled session", false],
  ] as const)("%s keeps the /model list closed", async (_name, pendingApproval) => {
    const onSend = vi.fn();
    const submitApproval = vi.fn().mockResolvedValue(undefined);
    const store: Parameters<typeof setComposerState>[0] = pendingApproval
      ? { blocks: [elicitationBlock()], submitApproval }
      : {};
    const { editor, setModel } = await renderModelComposer(
      pendingApproval ? { onSend } : { onSend, sendDisabledReason: "Waiting for the runner" },
      store,
    );
    // The expanded draft would open the list in an eligible session.
    type(editor, "/model ");
    expect(screen.queryByTestId("slash-model-menu")).toBeNull();
    const target = composerTargetOf(editor);
    if (target === null) throw new Error("composer input missing");
    act(() => insertComposerText(target, "/model", 0, target.value.length));
    const form = editor.closest("form");
    if (form === null) throw new Error("composer form missing");
    fireEvent.submit(form);
    // Submit stays blocked: nothing runs, and the draft is not rewritten.
    expect(screen.queryByTestId("slash-model-menu")).toBeNull();
    expect(setModel).not.toHaveBeenCalled();
    expect(onSend).not.toHaveBeenCalled();
    expect(submitApproval).not.toHaveBeenCalled();
    expect(composerTargetOf(editor)?.value).not.toBe("/model ");
  });

  it("Esc closes the list until the draft changes", async () => {
    const { editor } = await renderModelComposer();
    type(editor, "/model ");
    await screen.findByTestId("slash-model-menu");
    fireEvent.keyDown(editor, { key: "Escape" });
    expect(screen.queryByTestId("slash-model-menu")).toBeNull();
    type(editor, "s");
    expect(await screen.findByTestId("slash-model-menu")).toBeTruthy();
  });

  it("a Default-only catalog keeps the list and the bare-command intercept off", async () => {
    const onSend = vi.fn();
    const { editor } = await renderModelComposer({
      onSend,
      inferenceConfigured: true,
      codexModelOptions: [],
    });
    type(editor, "/model ");
    expect(screen.queryByTestId("slash-model-menu")).toBeNull();
    // The empty catalog falls through to the builtin usage hint, as on the textarea.
    fireEvent.keyDown(editor, { key: "Enter" });
    expect(onSend).not.toHaveBeenCalled();
    expect(await screen.findByText(/Usage: \/model/)).toBeTruthy();
  });

  it.each([
    {
      name: "auto-highlights an exact id and Enter submits /model <id> as typed",
      draft: "/model sonnet",
      picks: [],
      highlighted: "sonnet",
      applied: "sonnet",
    },
    {
      name: "a prefix filter highlights the first row and Enter picks it",
      draft: "/model son",
      picks: [],
      highlighted: "sonnet",
      applied: "sonnet",
    },
    {
      name: "ArrowDown then Enter picks the next row",
      draft: "/model son",
      picks: ["ArrowDown"],
      highlighted: "sonnet_5",
      applied: "sonnet_5",
    },
    {
      name: "Esc then Enter submits an unlisted prefix as typed",
      draft: "/model son",
      picks: ["Escape"],
      highlighted: null,
      applied: "son",
    },
  ])("$name", async ({ draft, picks, highlighted, applied }) => {
    const onSend = vi.fn();
    const { editor, setModel } = await renderModelComposer({ onSend });
    type(editor, draft);
    await screen.findByTestId("slash-model-menu");
    for (const key of picks) fireEvent.keyDown(editor, { key });
    if (highlighted === null) {
      expect(activeModelRow()).toBeNull();
    } else {
      const row = screen.getByTestId(`slash-model-option-${highlighted}`);
      expect(activeModelRow()).toBe(row);
      expect(editor.getAttribute("aria-activedescendant")).toBe(row.id);
    }
    fireEvent.keyDown(editor, { key: "Enter" });
    expect(setModel).toHaveBeenCalledExactlyOnceWith(applied, { expectConfirmation: true });
    expect(onSend).not.toHaveBeenCalled();
  });

  it("Tab fills the draft with the row's id without submitting", async () => {
    const { editor, setModel } = await renderModelComposer();
    const target = composerTargetOf(editor);
    if (target === null) throw new Error("composer input missing");
    type(editor, "/model son");
    await screen.findByTestId("slash-model-menu");
    fireEvent.keyDown(editor, { key: "Tab" });
    expect(target.value).toBe("/model sonnet");
    expect(target.selectionStart).toBe("/model sonnet".length);
    expect(setModel).not.toHaveBeenCalled();
    expect(screen.getByTestId("slash-model-menu")).toBeTruthy();
  });

  it("bare /model and Enter open the list instead of the settings dialog", async () => {
    const onSend = vi.fn();
    const { editor } = await renderModelComposer({ onSend });
    type(editor, "/model");
    fireEvent.keyDown(editor, { key: "Enter" });
    expect(await screen.findByTestId("slash-model-menu")).toBeTruthy();
    expect(composerTargetOf(editor)?.value).toBe("/model ");
    expect(onSend).not.toHaveBeenCalled();
    expect(screen.queryByTestId("composer-agent-config-menu")).toBeNull();
  });

  it.each([
    ["a selected range", (target: ComposerTextTarget) => target.setSelectionRange(0, 8)],
    ["a mid-draft caret", (target: ComposerTextTarget) => target.setSelectionRange(3, 3)],
  ])("submitting a %s over /model opens the settings dialog", async (_kind, place) => {
    const onSend = vi.fn();
    const { editor } = await renderModelComposer({ onSend });
    type(editor, "/model ");
    await screen.findByTestId("slash-model-menu");
    const target = composerTargetOf(editor);
    if (target === null) throw new Error("composer input missing");
    act(() => place(target));
    expect(screen.queryByTestId("slash-model-menu")).toBeNull();

    const form = editor.closest("form");
    if (form === null) throw new Error("composer form missing");
    fireEvent.submit(form);
    expect(await screen.findByTestId("composer-agent-config-menu")).toBeTruthy();
    expect(screen.queryByTestId("slash-model-menu")).toBeNull();
    expect(onSend).not.toHaveBeenCalled();
  });

  it("a Send click on bare /model refocuses the editor and emits no send telemetry", async () => {
    const analytics = vi.fn();
    setOmnigentHostConfig({ analytics });
    onTestFinished(() => setOmnigentHostConfig({}));
    const { editor } = await renderModelComposer();
    type(editor, "/model");
    act(() => composerTargetOf(editor)?.blur());
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    expect(await screen.findByTestId("slash-model-menu")).toBeTruthy();
    expect(editor).toHaveFocus();
    expect(
      analytics.mock.calls.filter(([event]) => event.componentId === "chat.composer.send"),
    ).toHaveLength(0);
  });

  it("Shift+arrows never browse history while the recalled draft holds the list open", async () => {
    localStorage.setItem(
      `omnigent:prompt-history:${modelConv}`,
      JSON.stringify(["An older prompt", "/model sonnet"]),
    );
    onTestFinished(() => localStorage.removeItem(`omnigent:prompt-history:${modelConv}`));
    const { editor } = await renderModelComposer();
    // Recalling a prompt whose text is the command itself opens the list over the recall.
    fireEvent.keyDown(editor, { key: "ArrowUp" });
    await screen.findByTestId("slash-model-menu");
    expect(composerTargetOf(editor)?.value).toBe("/model sonnet");
    // With the list open, the Shift-chorded arrows browse nothing: the recall stays put.
    fireEvent.keyDown(editor, { key: "ArrowDown", shiftKey: true });
    expect(composerTargetOf(editor)?.value).toBe("/model sonnet");
    fireEvent.keyDown(editor, { key: "ArrowUp", shiftKey: true });
    expect(composerTargetOf(editor)?.value).toBe("/model sonnet");
  });

  it("an offline-blocked choice keeps the chosen command in the draft for resending", async () => {
    const error = vi.spyOn(toast, "error");
    onTestFinished(() => error.mockRestore());
    const onSend = vi.fn();
    const { editor, setModel } = await renderModelComposer({ onSend, unreachable: true });
    type(editor, "/model son");
    await screen.findByTestId("slash-model-menu");
    fireEvent.keyDown(editor, { key: "Enter" });

    // The send is blocked, not run: the draft keeps the chosen text ready to resend.
    expect(error).toHaveBeenCalledWith("The session is offline. Reconnect it to send.");
    expect(composerTargetOf(editor)?.value).toBe("/model sonnet");
    expect(setModel).not.toHaveBeenCalled();
    expect(onSend).not.toHaveBeenCalled();
  });

  it("clicking the Default row submits /model default and clears the draft", async () => {
    const onSend = vi.fn();
    const { editor, setModel } = await renderModelComposer({ onSend, inferenceConfigured: true });
    type(editor, "/model ");
    await screen.findByTestId("slash-model-menu");
    fireEvent.click(screen.getByTestId("slash-model-option-default"));

    expect(setModel).toHaveBeenCalledExactlyOnceWith(null, { expectConfirmation: true });
    expect(onSend).not.toHaveBeenCalled();
    expect(composerTargetOf(editor)?.value).toBe("");
  });

  it.each([
    ["Enter", "/model", true],
    ["Send", "/model", true],
    ["Enter", "/MODEL ", false],
    ["Send", "/MODEL ", false],
  ] as const)(
    "%s on an Esc-dismissed %s draft runs today's bare-command behaviour",
    async (way, typed, expandFirst) => {
      const onSend = vi.fn();
      const { editor } = await renderModelComposer({ onSend });
      type(editor, typed);
      if (expandFirst) fireEvent.keyDown(editor, { key: "Enter" });
      await screen.findByTestId("slash-model-menu");
      fireEvent.keyDown(editor, { key: "Escape" });
      expect(screen.queryByTestId("slash-model-menu")).toBeNull();

      if (way === "Enter") {
        fireEvent.keyDown(editor, { key: "Enter" });
      } else {
        const form = editor.closest("form");
        if (form === null) throw new Error("composer form missing");
        fireEvent.submit(form);
      }
      // After Esc, bare /model opens the settings dialog rather than reopening the list.
      expect(await screen.findByTestId("composer-agent-config-menu")).toBeTruthy();
      expect(screen.queryByTestId("slash-model-menu")).toBeNull();
      expect(onSend).not.toHaveBeenCalled();
    },
  );

  it("omits the row whose choice would invoke a longer skill", async () => {
    const { editor } = await renderModelComposer(
      { onSendSlashCommand: vi.fn() },
      {
        skills: [{ name: "model sonnet", description: "Run the sonnet flow" }],
      },
    );
    type(editor, "/model ");
    const menu = await screen.findByTestId("slash-model-menu");
    const rows = within(menu)
      .getAllByRole("option")
      .map((row) => row.getAttribute("data-testid"));
    expect(rows).not.toContain("slash-model-option-sonnet");
    expect(rows).toContain("slash-model-option-sonnet_5");
  });

  it("leaves a command token after /model to command completion", async () => {
    const onSendSlashCommand = vi.fn();
    const { editor } = await renderModelComposer(
      {
        onSendSlashCommand,
        codexModelOptions: [{ id: "provider/sonnet", displayName: "Sonnet" }],
      },
      { skills: [{ name: "team", description: "Run a team" }] },
    );
    type(editor, "/model /");
    await screen.findByTestId("slash-command-menu");
    // The model list stays closed; the input is not the model combobox.
    expect(screen.queryByTestId("slash-model-menu")).toBeNull();
    expect(editor).not.toHaveAttribute("role", "combobox");
  });

  it("a skill matching the draft keeps the list closed", async () => {
    const { editor } = await renderModelComposer(
      { onSendSlashCommand: vi.fn() },
      {
        skills: [{ name: "model son", description: "Run the son flow" }],
      },
    );
    // "son" also prefixes a catalog row, so only the skill keeps the list closed.
    type(editor, "/model son");
    expect(screen.queryByTestId("slash-model-menu")).toBeNull();
  });
});

describe("Composer reply quotes in the CodeMirror editor", () => {
  const codeMirrorInfo = codeMirrorServerInfo;
  const plainInfo: ServerInfo = { ...FALLBACK_SERVER_INFO, features: {} };
  beforeEach(() => {
    clearSessionDrafts();
    localStorage.clear();
    setComposerState({
      conversationId: "conv_cm_quotes",
      skills: [],
      blocks: [],
      failedSendDraft: null,
      restoredSendDraft: null,
      queuedMessages: [],
    });
    resetCodeMirrorComposerLoadForTests(async () => CodeMirrorModule);
  });
  afterEach(() => {
    cleanup();
    clearSessionDrafts();
    composerSessionSnapshot.sideChatAllowed = null;
    resetCodeMirrorComposerLoadForTests();
  });

  const editor = () => composerTargetOf(screen.getByLabelText("Message the agent"))!;
  const cards = () => screen.queryAllByTestId("composer-reply-quote");
  const type = (text: string) => act(() => void insertComposerText(editor(), text));
  function renderComposer(props = composerProps(), info = codeMirrorInfo) {
    const rendered = renderComposerWith(props, info);
    const reply = (text: string) => act(() => rendered.ref.current?.appendReplyQuote(text));
    return { ...rendered, reply };
  }
  async function renderEditor(props = composerProps()) {
    const rendered = renderComposer(props);
    await editorReady();
    return rendered;
  }
  /** A loader the test finishes, so the editor takes over when the test says. */
  function deferEditorLoad() {
    let finish: ((module: typeof CodeMirrorModule) => void) | undefined;
    resetCodeMirrorComposerLoadForTests(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    return async () => {
      await waitFor(() => expect(finish).toBeDefined());
      await act(async () => finish!(CodeMirrorModule));
      await waitFor(() => expect(document.querySelector(".cm-content")).not.toBeNull());
    };
  }

  it("holds the whole reply in one editor, with the caret under each new card", async () => {
    const { reply } = await renderEditor();
    type("My introduction");
    reply("First point");
    type("My answer");
    reply("Second point");
    expect(document.querySelectorAll(".cm-content")).toHaveLength(1);
    expect(cards()).toHaveLength(2);
    expect(editor().value.split("\n")).toEqual([
      "My introduction",
      expect.any(String),
      "My answer",
      expect.any(String),
      "",
    ]);
    expect(editor().selectionStart).toBe(editor().value.length);
    expect(screen.getByLabelText("Message the agent")).toHaveFocus();
  });

  it("keeps the slash menu closed after a card but runs a typed skill with the quote", async () => {
    setComposerState({ skills: [{ name: "deslop", description: "Remove AI slop" }] });
    const onSendSlashCommand = vi.fn(() => true);
    const { reply } = await renderEditor(composerProps({ onSendSlashCommand }));
    reply("Use the filler pattern");
    type("/des");
    expect(screen.queryByTestId("slash-command-menu")).toBeNull();
    type("lop tighten it");
    fireEvent.keyDown(screen.getByLabelText("Message the agent"), { key: "Enter" });

    expect(onSendSlashCommand).toHaveBeenCalledExactlyOnceWith(
      "deslop",
      "tighten it\n\n> Use the filler pattern",
      {
        version: 1,
        quotes: [{ before: "", text: "Use the filler pattern" }],
        text: "/deslop tighten it",
      },
    );
    expect(cards()).toHaveLength(0);
  });

  it("sends a reply exactly as the textarea engine does", async () => {
    const send = async (info: ServerInfo) => {
      const props = composerProps();
      const { reply } = renderComposer(props, info);
      if (info === codeMirrorInfo) {
        await waitFor(() => expect(document.querySelector(".cm-content")).not.toBeNull());
      }
      type("My introduction");
      reply("First point");
      type("My answer");
      fireEvent.keyDown(screen.getByLabelText("Message the agent"), { key: "Enter" });
      cleanup();
      return vi.mocked(props.onSend).mock.calls;
    };
    const textareaCalls = await send(plainInfo);
    expect(textareaCalls).toEqual([
      [
        "My introduction\n\n> First point\n\nMy answer",
        undefined,
        {
          version: 1,
          quotes: [{ before: "My introduction", text: "First point" }],
          text: "My answer",
        },
      ],
    ]);
    expect(await send(codeMirrorInfo)).toEqual(textareaCalls);
  });

  it("keeps the quotes and text when the engine switches mid-draft, either way", async () => {
    const finishLoad = deferEditorLoad();
    const { reply, switchTo } = renderComposer();
    fireEvent.change(textarea(), { target: { value: "My introduction" } });
    reply("First point");
    fireEvent.change(textarea(), { target: { value: "My answer" } });
    // While the editor loads, the textarea shows the tail and its quote blocks.
    expect(textarea()).toHaveValue("My answer");
    expect(screen.getByLabelText("Reply text before quote 1")).toHaveValue("My introduction");
    expect(cards()).toHaveLength(1);
    act(() => textarea().setSelectionRange(3, 3));
    await finishLoad();
    const lines = editor().value.split("\n");
    expect([lines[0], lines[2]]).toEqual(["My introduction", "My answer"]);
    expect(cards()).toHaveLength(1);
    // A caret in the text after the last card keeps its place in it, on either engine.
    expect(editor().selectionStart).toBe(editor().value.length - "answer".length);

    switchTo(plainInfo);
    await waitFor(() => expect(document.querySelector(".cm-content")).toBeNull());
    expect(textarea()).toHaveValue("My answer");
    expect(textarea().selectionStart).toBe(3);
    expect(screen.getByLabelText("Reply text before quote 1")).toHaveValue("My introduction");
    expect(cards()).toHaveLength(1);

    // A caret the other engine's input can't hold goes to the end of the draft: one in a quote's
    // input, which the editor lacks, and one before the last card, outside the textarea's tail.
    const quoteInput = screen.getByLabelText<HTMLTextAreaElement>("Reply text before quote 1");
    act(() => {
      quoteInput.focus();
      quoteInput.setSelectionRange(2, 2);
    });
    switchTo(codeMirrorInfo);
    await editorReady();
    expect(editor().selectionStart).toBe(editor().value.length);
    act(() => editor().setSelectionRange(2, 2));
    switchTo(plainInfo);
    await waitFor(() => expect(document.querySelector(".cm-content")).toBeNull());
    expect(textarea().selectionStart).toBe("My answer".length);

    // A switch waits out a composition; the layout and the draft's form change only together.
    fireEvent.compositionStart(textarea());
    switchTo(codeMirrorInfo);
    expect(document.querySelector(".cm-content")).toBeNull();
    expect(textarea()).toHaveValue("My answer");
    expect(screen.getByLabelText("Reply text before quote 1")).toHaveValue("My introduction");
    fireEvent.compositionEnd(textarea());
    await editorReady();
    expect(editor().value.split("\n")).toEqual([
      "My introduction",
      expect.any(String),
      "My answer",
    ]);
    expect(cards()).toHaveLength(1);
  });

  it.each([
    ["the textarea", plainInfo, codeMirrorInfo],
    ["the editor", codeMirrorInfo, plainInfo],
  ])("restores a draft saved on %s on the other engine", async (_saved, saveOn, restoreOn) => {
    const awaitEngine = async (info: ServerInfo) => {
      if (info === codeMirrorInfo) await editorReady();
    };
    const saved = renderComposer(composerProps(), saveOn);
    await awaitEngine(saveOn);
    type("My introduction");
    saved.reply("First point");
    type("My answer");
    await waitFor(() => expect(getSessionDraft("conv_cm_quotes")?.replyDraft).toBeDefined());
    saved.unmount();

    const props = composerProps();
    renderComposer(props, restoreOn);
    await awaitEngine(restoreOn);
    await waitFor(() => expect(cards()).toHaveLength(1));
    if (restoreOn === codeMirrorInfo) {
      const lines = editor().value.split("\n");
      expect([lines.length, lines[0], lines[2]]).toEqual([3, "My introduction", "My answer"]);
    } else {
      expect(screen.getByLabelText("Reply text before quote 1")).toHaveValue("My introduction");
      expect(textarea()).toHaveValue("My answer");
    }
    fireEvent.keyDown(screen.getByLabelText("Message the agent"), { key: "Enter" });
    expect(props.onSend).toHaveBeenCalledExactlyOnceWith(
      "My introduction\n\n> First point\n\nMy answer",
      undefined,
      {
        version: 1,
        quotes: [{ before: "My introduction", text: "First point" }],
        text: "My answer",
      },
    );
  });

  it("makes no card of a token typed into the textarea while the editor loads", async () => {
    const props = composerProps();
    const finishLoad = deferEditorLoad();
    renderComposer(props);
    fireEvent.change(textarea(), { target: { value: `pasted ${quoteLine("x", "Forged")}` } });
    await finishLoad();
    expect(cards()).toHaveLength(0);
    expect(editor().value).toBe("pasted ");
    await waitFor(() => expect(getSessionDraft("conv_cm_quotes")?.text).toBe("pasted "));
    fireEvent.keyDown(screen.getByLabelText("Message the agent"), { key: "Enter" });
    expect(props.onSend).toHaveBeenCalledExactlyOnceWith("pasted", undefined);
  });

  it("keeps the quotes when /side fills in the text", async () => {
    useChatStore.setState({ sessionHarness: "codex-native" });
    composerSessionSnapshot.sideChatAllowed = true;
    const { reply } = await renderEditor(composerProps({ permissionLevel: 4 }));
    type("Intro");
    reply("First point");
    fireEvent.keyDown(screen.getByRole("button", { name: "Add" }), { key: "ArrowDown" });
    fireEvent.click(screen.getByTestId("composer-side-chat-action"));
    await waitFor(() => expect(editor().value.endsWith("\n/side ")).toBe(true));
    expect(editor().value.startsWith("Intro\n")).toBe(true);
    expect(cards()).toHaveLength(1);
  });

  it("recalls on ↑ from the top of a recalled reply that opens with a card", async () => {
    const replyDraft: StoredReplyDraft = {
      version: 1,
      quotes: [{ before: "", text: "Opening card" }],
      text: "Answer",
    };
    localStorage.setItem(
      "omnigent:prompt-history:conv_cm_quotes",
      JSON.stringify(["Older prompt", { text: serializeReplyDraft(replyDraft), replyDraft }]),
    );
    await renderEditor();
    const input = screen.getByLabelText("Message the agent");
    fireEvent.keyDown(input, { key: "ArrowUp" });
    await waitFor(() => expect(editor().value.endsWith("\nAnswer")).toBe(true));
    expect(cards()).toHaveLength(1);
    const top = editor().value.length - "Answer".length;
    act(() => editor().setSelectionRange(top, top));
    fireEvent.keyDown(input, { key: "ArrowUp" });
    await waitFor(() => expect(editor().value).toBe("Older prompt"));
  });

  it.each([
    [
      "under the card",
      (base: string) => base.length,
      (base: string, spoken: string) => base + spoken,
    ],
    [
      "above the card",
      () => "Intro".length,
      (base: string, spoken: string) => base.replace("Intro", `Intro ${spoken}`),
    ],
  ])(
    "streams dictation with the caret %s, each final one undo step",
    async (_where, caret, dictated) => {
      const { reply } = await renderEditor();
      type("Intro");
      reply("First point");
      const base = editor().value;
      act(() => editor().setSelectionRange(caret(base), caret(base)));
      // A take runs with focus on the mic button. jsdom renders none, so another composer button
      // stands in for it.
      act(() => screen.getByRole("button", { name: "Add" }).focus());
      act(() => mic.current!.onListeningChange!(true));
      act(() => mic.current!.onVoiceStart!());
      act(() => mic.current!.onInterim!("hel"));
      act(() => mic.current!.onInterim!("hello wor"));
      expect(editor().value).toBe(dictated(base, "hello wor"));
      act(() => mic.current!.onTranscript("hello world"));
      // One socket read can carry a partial and its final, with no render between them.
      act(() => {
        mic.current!.onInterim!("and");
        mic.current!.onTranscript("and more");
      });
      expect(editor().value).toBe(dictated(base, "hello world and more"));
      expect(cards()).toHaveLength(1);

      // The take ends, as Enter or a click on the mic ends it; undo and redo are keys from here.
      act(() => mic.current!.onListeningChange!(false));
      const press = (key: string) =>
        fireEvent.keyDown(document.activeElement!, { key, ctrlKey: true });
      press("z");
      expect(editor().value).toBe(dictated(base, "hello world"));
      press("z");
      expect(editor().value).toBe(base);
      press("y");
      expect(editor().value).toBe(dictated(base, "hello world"));
    },
  );

  it("leaves an edit made during a take whole, the next partial starting after it", async () => {
    const { reply } = await renderEditor();
    type("Intro");
    reply("First point");
    const base = editor().value;
    act(() => mic.current!.onVoiceStart!());
    act(() => mic.current!.onInterim!("hel"));
    // In a browser a partial and a keystroke can each land before the other renders.
    act(() => {
      insertComposerText(editor(), " typed");
      mic.current!.onInterim!("hello");
    });
    act(() => {
      mic.current!.onInterim!("hello world");
      insertComposerText(editor(), "!");
    });
    type("?");
    expect(editor().value).toBe(`${base}hel typed hello world!?`);
    expect(cards()).toHaveLength(1);
  });

  it("discards a take that only dictated, back to the text before it", async () => {
    const { reply } = await renderEditor();
    type("Intro");
    reply("First point");
    const before = editor().value;
    act(() => mic.current!.onVoiceStart!());
    act(() => mic.current!.onInterim!("hello"));
    act(() => mic.current!.onTranscript("hello there"));
    expect(editor().value).toBe(`${before}hello there`);
    act(() => mic.current!.onVoiceDiscard!());
    expect(editor().value).toBe(before);
    expect(cards()).toHaveLength(1);
  });

  const retype = (word: string, next: string) => {
    const at = editor().value.indexOf(word);
    act(() => editor().setSelectionRange(at, at + word.length));
    type(next);
  };
  it.each([
    ["a Reply", (reply: (text: string) => void) => reply("Added during the take"), "again"],
    ["a typed edit", () => type(" typed"), "again"],
    // With no transcript after it, the draft reads as dictation left it.
    [
      "an edit away and back",
      () => {
        retype("spoken", "authored");
        retype("authored", "spoken");
      },
      null,
    ],
  ])(
    "keeps everything when a take is discarded after %s during it",
    async (_what, interrupt, then) => {
      const { reply } = await renderEditor();
      type("Intro");
      act(() => mic.current!.onVoiceStart!());
      act(() => mic.current!.onTranscript("spoken"));
      interrupt(reply);
      if (then !== null) act(() => mic.current!.onTranscript(then));
      const kept = editor().value;
      act(() => mic.current!.onVoiceDiscard!());
      expect(editor().value).toBe(kept);
    },
  );

  it("leaves a cancelled take's partial to the user, so neither a switch nor the next take waits on it", async () => {
    const { switchTo } = await renderEditor();
    type("Intro");
    act(() => mic.current!.onListeningChange!(true));
    act(() => mic.current!.onVoiceStart!());
    type(" typed");
    act(() => mic.current!.onInterim!("hel"));
    act(() => mic.current!.onVoiceDiscard!());
    act(() => mic.current!.onListeningChange!(false));
    expect(editor().value).toBe("Intro typed hel");

    switchTo(plainInfo);
    await waitFor(() => expect(document.querySelector(".cm-content")).toBeNull());
    act(() => mic.current!.onListeningChange!(true));
    act(() => mic.current!.onVoiceStart!());
    act(() => mic.current!.onInterim!("next"));
    act(() => mic.current!.onTranscript("next"));
    act(() => mic.current!.onListeningChange!(false));
    expect(textarea()).toHaveValue("Intro typed hel next");
  });

  it("changes nothing when a take is cancelled before any words", async () => {
    const { reply } = await renderEditor();
    type("Intro");
    reply("First point");
    type("tail");
    act(() => editor().setSelectionRange(2, 2));
    const value = editor().value;
    act(() => mic.current!.onVoiceStart!());
    act(() => mic.current!.onVoiceDiscard!());
    expect(editor().value).toBe(value);
    expect(editor().selectionStart).toBe(2);
  });
});
