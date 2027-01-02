vi.mock("@/lib/fetchSessionHostId", () => ({
  fetchSessionHostId: vi.fn().mockResolvedValue("local-host"),
}));
import type { ReactNode } from "react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";

// Counts renders of ⌘K's Mark all as read and Resume sandbox, which render nothing themselves.
const paletteCommandMounts = vi.hoisted(() => ({ markAllRead: 0, resumeSandbox: 0 }));
const editableFileViewer = vi.hoisted(() => ({ enabled: false }));
vi.mock("@/shell/markAllReadPaletteCommand", async (importOriginal) => {
  const original = await importOriginal<typeof MarkAllReadPaletteCommandModule>();
  return {
    ...original,
    MarkAllReadPaletteCommand: () => {
      paletteCommandMounts.markAllRead += 1;
      return original.MarkAllReadPaletteCommand();
    },
  };
});
vi.mock("@/shell/resumeSandboxCommand", async (importOriginal) => {
  const original = await importOriginal<typeof ResumeSandboxCommandModule>();
  return {
    ...original,
    ResumeSandboxPaletteCommand: () => {
      paletteCommandMounts.resumeSandbox += 1;
      return original.ResumeSandboxPaletteCommand();
    },
  };
});

vi.mock("@/hooks/useScopeCache", () => import("@/test/mockScopeCache"));
vi.mock("@/pages/CanvasPage", () => ({ CanvasPage: () => <div>canvas board</div> }));
import { SidebarDataProvider } from "@/hooks/useSidebarData";
import type * as MarkAllReadPaletteCommandModule from "@/shell/markAllReadPaletteCommand";
import type * as ResumeSandboxCommandModule from "@/shell/resumeSandboxCommand";
import type * as ClaudeTerminalDraftModule from "@/lib/claudeTerminalDraft";
import type * as UseTerminalsModule from "@/hooks/useTerminals";
import type { TerminalInfo } from "@/lib/terminals";
import type * as UsePullRequestsModule from "@/hooks/usePullRequests";
import type * as UseChildSessionsModule from "@/hooks/useChildSessions";
import type * as UseSessionModule from "@/hooks/useSession";
import type * as UseHostsModule from "@/hooks/useHosts";
import type * as IdentityModule from "@/lib/identity";
import type * as UseConversationsModule from "@/hooks/useConversations";
import type * as UseWorkspaceModule from "@/hooks/useWorkspaceChangedFiles";
import type * as RunnerHealthModule from "@/hooks/RunnerHealthProvider";
import type * as SessionsApiModule from "@/lib/sessionsApi";
import type * as SpaceApiModule from "@/spaces/api/spaceApi";
import { sessionSpacesKey } from "@/spaces/ui/spaceQueries";
import { getSpaceShelf, getSessionSpaces, listSpaces } from "@/spaces/api/spaceApi";
import {
  SPACE_FULL_SCREEN_PARAM,
  rememberSpaceFullScreenInSession,
  spaceCoversConversation,
  resetSpaceRailRequests,
  useSpaceRailRequest,
} from "@/lib/spaceRailTabs";
import { MOBILE_BREAKPOINT_PX } from "@/hooks/useIsMobileViewport";
import { FactorySessionIdentity } from "@/projectHome/FactorySessionIdentity";
import { spaceFixture } from "@/spaces/ui/testUtils";
import { IN_APP_SPACE_OPEN } from "@/spaces/ui/spaceNavigation";
import { resetSpaceTabOrders } from "@/spaces/ui/SpaceRailTabs";

import { lazy, Suspense, useCallback, useContext, useLayoutEffect, useRef, useState } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import {
  Link,
  MemoryRouter,
  Route,
  Routes,
  useLocation,
  useNavigate,
  useParams,
  useSearchParams,
} from "react-router-dom";
import { setEmbedRoot } from "@/lib/host";
import { EmbeddedProvider } from "@/lib/embedded";
import { RoutingProvider, reactRouterRouting, type RoutingApi } from "@/lib/routing";
import { FileViewerContext, useFileViewer } from "./FileViewerContext";
import { ShellCommandContext, ShellCommandDraftContext } from "./ShellCommandContext";
import { resetDesktopCommandsForTests } from "@/lib/desktopCommands";
import { TooltipProvider } from "@/components/ui/tooltip";
import type { ServerInfo } from "@/lib/capabilities";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { AGENT_BROWSER_TAB_ID, browserViewId } from "@/hooks/useBrowserTabs";
import { clearOptimisticTitles, recordOptimisticTitle } from "@/lib/optimisticTitles";
import { writeOpenLinksInApp } from "@/lib/linkOpenPreferences";
import { maybeOpenLinkInApp } from "@/lib/openLinkInApp";
import { readSessionWorkspaceState, writeSessionWorkspaceState } from "@/lib/sessionWorkspaceState";
import { useSandboxAutoWake } from "@/hooks/useSandboxAutoWake";
import { useSessionReconnect } from "@/hooks/useSessionReconnect";
import { writeWorkspacePanelDefault } from "@/lib/workspacePanelPreferences";
import { writePinnedWorkspaceTabs } from "@/lib/workspaceTabPreferences";

const runnerHealthState = vi.hoisted(() => ({
  runnerOnline: undefined as boolean | undefined,
}));
const realUseSession = vi.hoisted(() => ({
  hook: null as unknown as typeof UseSessionModule.useSession,
}));
const realSessionsApi = vi.hoisted(() => ({
  getSessionSlim: null as unknown as typeof SessionsApiModule.getSessionSlim,
}));

vi.mock("@/hooks/RunnerHealthProvider", async (importOriginal) => ({
  // Keep the real provider component — only the per-session readers are
  // replaced so tests can pin runner/host liveness directly.
  ...(await importOriginal<typeof RunnerHealthModule>()),
  useSessionRunnerOnline: () => runnerHealthState.runnerOnline,
  useSessionHostOnline: () => true,
}));

vi.mock("@/hooks/useConversations", async (importOriginal) => ({
  // list/projects queries the header + sidebar read are replaced. useProjects
  // returns an empty set so the breadcrumb resolves no project folder.
  ...(await importOriginal<typeof UseConversationsModule>()),
  useConversations: vi.fn(),
  useProjects: vi.fn(() => ({ data: [] })),
}));

vi.mock("@/hooks/useTerminals", async (importOriginal) => ({
  // Keep the real module (inventoryTerminals, EMBEDDED_REPL_TERMINAL_ID)
  // — the REPL rail-inventory tests exercise the real filter; only the
  // network-backed hooks are replaced.
  ...(await importOriginal<typeof UseTerminalsModule>()),
  useTerminals: vi.fn(() => ({ terminals: [], isLoading: false, error: null })),
  useDeleteTerminal: vi.fn(() => ({
    mutate: vi.fn(),
    mutateAsync: vi.fn(() => Promise.resolve()),
    isPending: false,
    isError: false,
  })),
  useCreateTerminal: vi.fn(() => ({ mutate: vi.fn(), launch: vi.fn(), isPending: false })),
}));

vi.mock("@/hooks/useWorkspaceChangedFiles", async (importOriginal) => ({
  ...(await importOriginal<typeof UseWorkspaceModule>()),
  useWorkspaceEnvironment: vi.fn(() => ({ data: undefined, isLoading: true })),
  useWorkspaceChangedFiles: vi.fn(() => ({ data: undefined, isLoading: true })),
}));

// AppShell reads the GitHub info to gate the rail's GitHub tab; keep it
// loading here (tab visible, matching the Files gate's no-flash default) so
// no network-backed query fires. Tab visibility itself is covered in
// AppShell.pullRequestTabVisibility.test.tsx.
vi.mock("@/hooks/usePullRequests", async (importOriginal) => ({
  // The tabs sidebar reads the rest of this module, so only the one hook is replaced.
  ...(await importOriginal<typeof UsePullRequestsModule>()),
  usePullRequestInfo: vi.fn(() => ({ data: undefined, isLoading: true })),
}));

vi.mock("@/hooks/useChildSessions", async (importOriginal) => ({
  // Keep the real module (childSessionsQueryKey, MAX_TREE_DEPTH,
  // cachedTreeContains) — only the hook is replaced.
  ...(await importOriginal<typeof UseChildSessionsModule>()),
  useChildSessions: vi.fn(() => ({ children: [], isLoading: false, error: null })),
}));

vi.mock("@/hooks/useSession", async (importOriginal) => {
  // useRootSessionId stays real — with useSession mocked to a null /
  // top-level session it resolves synchronously without fetching.
  const actual = await importOriginal<typeof UseSessionModule>();
  realUseSession.hook = actual.useSession;
  return {
    ...actual,
    useSession: vi.fn(() => ({ session: null, isLoading: false, error: null })),
  };
});

vi.mock("@/hooks/useHosts", async (importOriginal) => ({
  ...(await importOriginal<typeof UseHostsModule>()),
  useHosts: vi.fn(() => ({ data: undefined })),
}));

vi.mock("@/lib/sessionsApi", async (importOriginal) => {
  const actual = await importOriginal<typeof SessionsApiModule>();
  realSessionsApi.getSessionSlim = actual.getSessionSlim;
  return {
    ...actual,
    forkSession: vi.fn(),
    getSessionSlim: vi.fn(actual.getSessionSlim),
    // The approval POST; the store's own submission logic runs for real.
    approve: vi.fn(),
  };
});

// The header's AgentInfoButton (desktop) and the mobile menu's "Agent info"
// entry gate on the bound agent's tools/policies. Default: no agent data, so
// both stay hidden — tests that exercise the agent-info path set a return.
vi.mock("@/hooks/useAgents", () => ({
  useSessionAgent: vi.fn(() => ({ data: undefined })),
  useCreateMcpServer: () => ({ mutate: vi.fn(), isPending: false, error: null }),
  useUpdateMcpServer: () => ({ mutate: vi.fn(), isPending: false, error: null }),
  useDeleteMcpServer: () => ({ mutate: vi.fn(), isPending: false, error: null }),
}));

// Spaces render only in the space full screen contract below, where the feature is on. The
// space itself (frame, SDK) has its own tests; here it names itself.
vi.mock("@/spaces/api/spaceApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SpaceApiModule>()),
  getSessionSpaces: vi.fn(),
  getSpaceShelf: vi.fn(),
  listSpaces: vi.fn(),
}));
vi.mock("@/spaces/ui/SpaceView", () => ({
  SpaceView: ({ space }: { space: { name: string } }) => <p>shows {space.name}</p>,
}));
vi.mock("./Sidebar", () => ({
  isMobileViewport: () => !window.matchMedia("(min-width: 1181px)").matches,
  // Reflect the open/peek props so tests can assert sidebar collapse/expand and
  // whether it is peeking (a floating hover card rather than a docked panel).
  // Rendered as aside.conversations-sidebar like the real one, so the
  // peek-dismiss logic (which treats that selector as "inside the card") sees
  // the same shape here as in the app.
  Sidebar: ({ open, peek }: { open: boolean; peek?: boolean }) => (
    <aside
      className="conversations-sidebar"
      data-testid="sidebar"
      data-open={open ? "true" : "false"}
      data-peek={peek ? "true" : "false"}
    />
  ),
}));
vi.mock("./FilesPanel", () => ({
  // Scope-only stand-in matching the real FilesPanel after the open-file tabs
  // and the FileViewer moved up to WorkspacePanel. It echoes its fixed scope
  // (data-flat-view) and exposes file-select buttons; the scope is now the
  // Files vs Changes rail tab (driven by the real WorkspacePanel), not an
  // in-panel toggle. The inline viewer is rendered directly by WorkspacePanel
  // via the FileViewer mock below (data-testid="file-viewer-inline").
  FilesPanel: ({
    onFileSelect,
    flatView,
    showHidden,
  }: {
    onFileSelect: (path: string) => void;
    flatView: boolean;
    showHidden: boolean;
  }) => (
    <div
      data-testid="files-panel"
      data-flat-view={String(flatView)}
      data-show-hidden={String(showHidden)}
    >
      <button
        type="button"
        aria-label="files: select README.md"
        onClick={() => onFileSelect("README.md")}
      >
        select
      </button>
      <button
        type="button"
        aria-label="files: select AGENTS.md"
        onClick={() => onFileSelect("AGENTS.md")}
      >
        select-agents
      </button>
    </div>
  ),
}));
vi.mock("./FileViewer", () => ({
  // One frameless viewer moves between desktop and mobile layouts.
  FileViewer: ({
    open,
    path,
    position,
    onClose,
    frameless,
    onShare,
    shareDisabledReason,
  }: {
    open: boolean;
    path: string;
    position?: { line: number; column?: number; endLine?: number };
    onClose: () => void;
    frameless?: boolean;
    onShare?: () => void;
    shareDisabledReason?: string;
  }) => (
    <div
      data-testid={frameless ? "file-viewer-inline" : "file-viewer"}
      data-state={open ? "open" : "closed"}
      data-path={path}
      data-line={position?.line}
      data-column={position?.column}
      data-end-line={position?.endLine}
    >
      {editableFileViewer.enabled && <DirtyFileViewerProbe key={path} path={path} />}
      <button type="button" aria-label="file-viewer: close" onClick={onClose}>
        close
      </button>
      {onShare && (
        <button
          type="button"
          aria-label="file-viewer: share"
          disabled={!!shareDisabledReason}
          title={shareDisabledReason}
          onClick={onShare}
        >
          share
        </button>
      )}
    </div>
  ),
}));
vi.mock("./InlineTerminalsSection", () => ({
  // Minimal stand-in exposing onExpand so tests can trigger the inline terminal expand path.
  InlineTerminalsSection: ({
    onExpand,
    showNewShell,
  }: {
    onExpand: (key: string) => void;
    showNewShell?: boolean;
  }) => (
    <div data-testid="inline-terminals-section" data-show-new-shell={String(showNewShell ?? false)}>
      <button
        type="button"
        aria-label="rail: open terminal"
        onClick={() => onExpand("terminal:terminal_main")}
      >
        rail-terminal
      </button>
    </div>
  ),
}));
vi.mock("./SubagentsPanel", () => ({
  SubagentsPanel: ({ conversationId }: { conversationId: string }) => (
    <div data-testid="subagents-panel" data-conversation-id={conversationId} />
  ),
}));
vi.mock("./PullRequestPanel", () => ({
  PullRequestPanel: ({ conversationId }: { conversationId: string }) => (
    <div data-testid="pull-request-panel" data-conversation-id={conversationId} />
  ),
}));
// The real WorkspacePanel mounts a rail xterm for an open shell tab; stub the
// low-level view to a marker echoing the attached terminal id.
vi.mock("@/components/blocks/TerminalView", () => ({
  TerminalView: ({
    terminalId,
    focusOnConnect,
  }: {
    terminalId: string;
    focusOnConnect?: boolean;
  }) => (
    <div data-testid="terminal-view-stub" data-focus-on-connect={String(focusOnConnect)}>
      {terminalId}
    </div>
  ),
}));
vi.mock("./FilesPanelDrawer", () => ({
  FilesPanelDrawer: ({ open, flatView }: { open: boolean; flatView: boolean }) => (
    <div
      data-testid="files-panel-drawer"
      data-state={open ? "open" : "closed"}
      data-flat-view={String(flatView)}
    />
  ),
}));
// What the runner says about a shell being closed; none answers 404, as an older server does.
// `held` keeps every answer back until it settles.
const shellRunner = vi.hoisted(() => ({
  reading: null as Record<string, unknown> | null,
  asked: [] as string[],
  held: null as Promise<void> | null,
}));
// Answers the requests for a session's spaces list while set; the real fetch serves the rest.
const sessionSpacesFetch = vi.hoisted(() => ({
  answer: null as null | ((url: string) => Promise<Response>),
}));
vi.mock("@/lib/identity", async (importOriginal) => {
  const actual = await importOriginal<typeof IdentityModule>();
  return {
    ...actual,
    authenticatedFetch: async (url: string, init?: RequestInit) => {
      if (sessionSpacesFetch.answer !== null && url.includes("/spaces/sessions/")) {
        return sessionSpacesFetch.answer(url);
      }
      const shell = /\/resources\/terminals\/([^/]+)\/shell$/.exec(url);
      if (!shell) return actual.authenticatedFetch(url, init);
      shellRunner.asked.push(decodeURIComponent(shell[1]));
      await shellRunner.held;
      const reading = shellRunner.reading;
      return new Response(JSON.stringify(reading ?? {}), { status: reading ? 200 : 404 });
    },
  };
});
vi.mock("@/lib/claudeTerminalDraft", async (importOriginal) => ({
  ...(await importOriginal<typeof ClaudeTerminalDraftModule>()),
  handOffClaudeDraft: vi.fn(),
}));

vi.mock("./TerminalsPanel", () => ({
  TerminalsPanel: ({
    open,
    initialTerminalKey,
    fluid,
    readOnly,
  }: {
    open: boolean;
    initialTerminalKey: string | null;
    fluid?: boolean;
    readOnly?: boolean;
  }) => (
    <div
      data-testid="terminals-panel"
      data-state={open ? "open" : "closed"}
      data-initial-key={initialTerminalKey ?? ""}
      data-fluid={fluid ? "true" : "false"}
      data-read-only={readOnly ? "true" : "false"}
    />
  ),
}));

import { useConversations, useProjects } from "@/hooks/useConversations";
import { factoryKeys } from "@/lib/factoryApi";
import { getProject, projectByIdKey } from "@/lib/projectsApi";
import {
  useCreateTerminal,
  useTerminals,
  useDeleteTerminal,
  type TerminalLaunchCallbacks,
} from "@/hooks/useTerminals";

const useConvMock = vi.mocked(useConversations);
const useTerminalsMock = vi.mocked(useTerminals);
const useDeleteTerminalMock = vi.mocked(useDeleteTerminal);
// Fresh per test (set in beforeEach) so a rewritten close asserts the kill call.
let deleteTerminalMutate: ReturnType<typeof vi.fn>;

import {
  useWorkspaceEnvironment,
  useWorkspaceChangedFiles,
} from "@/hooks/useWorkspaceChangedFiles";

const useEnvironmentMock = vi.mocked(useWorkspaceEnvironment);
const useChangedFilesMock = vi.mocked(useWorkspaceChangedFiles);

import { useChildSessions } from "@/hooks/useChildSessions";

const useChildSessionsMock = vi.mocked(useChildSessions);

import { useSession } from "@/hooks/useSession";
import { useHosts, type Host } from "@/hooks/useHosts";

const useSessionMock = vi.mocked(useSession);
const useHostsMock = vi.mocked(useHosts);

import { useSessionAgent } from "@/hooks/useAgents";
import type { Agent } from "@/hooks/useAgents";
import { approve, forkSession, getSessionSlim } from "@/lib/sessionsApi";
import type { AnyBlock } from "@/lib/blocks";
import type { Session, SessionStatus } from "@/lib/types";
import type { Conversation } from "@/hooks/useConversations";
import { toast } from "sonner";

const useSessionAgentMock = vi.mocked(useSessionAgent);
const forkSessionMock = vi.mocked(forkSession);
const getSessionSlimMock = vi.mocked(getSessionSlim);

import { handOffClaudeDraft } from "@/lib/claudeTerminalDraft";

const handOffClaudeDraftMock = vi.mocked(handOffClaudeDraft);

import { AppShell } from "./AppShell";
import { useTerminalFirst } from "./TerminalFirstContext";
import { useForkDialog } from "./ForkDialogContext";
import { bindConversationForTest, useChatStore } from "@/store/chatStore";
import {
  openTasksTab,
  showTasksTabBesideChat,
  useSessionTasksActions,
} from "@/store/sessionTasksActions";
import { ConversationScopeContext } from "@/components/chat/conversationScope";
import { ErrorBanner } from "@/components/blocks/StatusBlocks";
import { FilePathAwareMessageResponse } from "@/components/blocks/ChatMarkdown";

/**
 * Test-only consumer of the TerminalFirstContext provided by AppShell.
 * The production view toggle lives in the header (ViewModeToggle); these
 * tests are scoped to the shell's state machine, so we use a probe
 * component with its own "Chat" / "Terminal" buttons to drive `setView`
 * and read the context's derived flags off data attributes.
 */
function TerminalFirstViewProbe() {
  const ctx = useTerminalFirst();
  if (!ctx) return <div data-testid="view-probe" data-no-context="true" />;
  return (
    <div
      data-testid="view-probe"
      data-is-terminal-first={ctx.isTerminalFirst ? "true" : "false"}
      data-is-claude-native={ctx.isClaudeNative ? "true" : "false"}
      data-view={ctx.view}
      data-terminal-view-key={ctx.terminalViewKey ?? "null"}
      data-terminals-available={ctx.terminalsAvailable ? "true" : "false"}
      data-terminal-starting-up={ctx.terminalStartingUp ? "true" : "false"}
    >
      <button
        type="button"
        aria-label="Chat"
        aria-pressed={ctx.view === "chat"}
        onClick={() => ctx.setView("chat")}
      >
        chat
      </button>
      <button
        type="button"
        aria-label="Terminal"
        aria-pressed={ctx.view === "terminal"}
        onClick={() => ctx.setView("terminal")}
      >
        terminal
      </button>
    </div>
  );
}

/**
 * Probe for ForkDialogContext — the per-message "Fork from here" entry
 * point lives in ChatPage (not mounted here), so these tests consume the
 * context the same way the real action does: read `canFork` for gating
 * and call `openForkDialog` with a truncation point.
 */
function ForkDialogProbe() {
  const fork = useForkDialog();
  if (!fork) return <div data-testid="fork-probe" data-no-context="true" />;
  return (
    <div data-testid="fork-probe" data-can-fork={fork.canFork ? "true" : "false"}>
      <button
        type="button"
        data-testid="fork-probe-open"
        onClick={() => fork.openForkDialog({ upToResponseId: "resp_probe" })}
      >
        fork-from-here
      </button>
      <button
        type="button"
        data-testid="fork-probe-recover-workspace"
        onClick={() =>
          fork.openForkDialog({ sourceSessionId: "conv_abc", workspaceRecovery: true })
        }
      >
        recover-workspace
      </button>
      <button
        type="button"
        data-testid="fork-probe-open-scoped"
        onClick={() =>
          fork.openForkDialog({
            sourceSessionId: "conv_side_child",
            upToResponseId: "resp_side_reply",
          })
        }
      >
        fork-side-chat
      </button>
    </div>
  );
}

/**
 * Renders the current search params into a testid element so URL-sync
 * tests can assert on param changes without reaching into router internals.
 */
function LocationDisplay() {
  const [params] = useSearchParams();
  return <div data-testid="url-params">{params.toString()}</div>;
}

/**
 * Route-change buttons standing in for the real Settings button and the
 * sidebar's Back row, which live in components mocked out here. Navigation is
 * what AppShell keys the /settings sidebar pin off, so the tests need a real
 * router transition rather than a re-render.
 */
/** A file viewer holding unsaved edits: file navigation waits until "allow leaving". */
function DirtyFileViewerProbe({ path }: { path?: string } = {}) {
  const registerNavigationGuard = useContext(FileViewerContext)?.registerNavigationGuard;
  const [allowLeaving, setAllowLeaving] = useState<(() => void) | null>(null);
  const [edits, setEdits] = useState("");
  const dirty = useRef(false);
  useLayoutEffect(
    () =>
      registerNavigationGuard?.((destination, _options, navigate) => {
        if (path !== undefined && (destination === path || !dirty.current)) navigate();
        else setAllowLeaving(() => navigate);
      }),
    [registerNavigationGuard, path],
  );
  return (
    <>
      {path !== undefined && (
        <textarea
          aria-label="File contents"
          value={edits}
          onChange={(event) => {
            dirty.current = true;
            setEdits(event.target.value);
          }}
        />
      )}
      {allowLeaving && (
        <div role="alertdialog" aria-label="Unsaved edits">
          <button
            type="button"
            onClick={() => {
              dirty.current = false;
              setAllowLeaving(null);
              allowLeaving();
            }}
          >
            allow leaving
          </button>
          <button type="button" onClick={() => setAllowLeaving(null)}>
            Keep editing
          </button>
        </div>
      )}
    </>
  );
}

function NavProbe() {
  const navigate = useNavigate();
  return (
    <div>
      <button type="button" data-testid="nav-settings" onClick={() => navigate("/settings")}>
        to-settings
      </button>
      <button type="button" data-testid="nav-home" onClick={() => navigate("/")}>
        to-home
      </button>
    </div>
  );
}

/**
 * Renders the current pathname (the `/c/:conversationId` segment) so a test
 * can detect an unwanted conversation switch — a redirect shows up as a
 * pathname change, which `LocationDisplay` (search params only) can't catch.
 */
function PathDisplay() {
  const { pathname } = useLocation();
  return <div data-testid="url-pathname">{pathname}</div>;
}

/**
 * Button that navigates to another conversation within the same mount, so a
 * test can exercise the conversation-switch effect (AppShell stays mounted,
 * only the :conversationId route param changes) without a full remount.
 */
const railOpenState = () =>
  document.querySelector('aside[aria-label="Workspace"]')?.getAttribute("data-state") ?? "none";

/** Records `snapshot` (the rail's open state by default) in each session's first commit. */
function RailFirstFrameProbe({
  frames,
  to,
  snapshot = railOpenState,
}: {
  frames: string[];
  to: string;
  snapshot?: () => string;
}) {
  const { conversationId } = useParams();
  useLayoutEffect(() => {
    frames.push(`${conversationId}:${snapshot()}`);
  }, [conversationId, frames]); // eslint-disable-line react-hooks/exhaustive-deps
  return <SessionNavButton to={to} />;
}

function SwitchTo({ to }: { to: string }) {
  const navigate = useNavigate();
  return (
    <button type="button" onClick={() => navigate(to)}>
      switch to {to}
    </button>
  );
}

function SessionNavButton({ to }: { to: string }) {
  const navigate = useNavigate();
  return (
    <button type="button" data-testid="nav-session" onClick={() => navigate(to)}>
      switch session
    </button>
  );
}

function AppShellWithRerenderProbe({ enabled }: { enabled: boolean }) {
  const [, setRenderCount] = useState(0);
  return (
    <>
      {enabled && (
        <button
          type="button"
          data-testid="rerender-shell"
          onClick={() => setRenderCount((count) => count + 1)}
        >
          rerender shell
        </button>
      )}
      <AppShell />
    </>
  );
}

/** Full ServerInfo with permissive defaults; override per test. */
function serverInfo(overrides: Partial<ServerInfo> = {}): ServerInfo {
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
    smart_routing_sources: { external: false, oss: false },
    features: {},
    harness_install_enabled: false,
    installable_harnesses: [],
    dictation_available: false,
    ...overrides,
  };
}

function shellTree(
  client: QueryClient,
  path: string,
  routes: ReactNode,
  appElement: ReactNode = <AppShell />,
) {
  return (
    <QueryClientProvider client={client}>
      <SidebarDataProvider>
        <TooltipProvider>
          <MemoryRouter initialEntries={[path]}>
            <Routes>
              <Route element={appElement}>{routes}</Route>
            </Routes>
          </MemoryRouter>
        </TooltipProvider>
      </SidebarDataProvider>
    </QueryClientProvider>
  );
}

function sessionShellTree(
  client: QueryClient,
  path: string,
  content: ReactNode = (
    <>
      <TerminalFirstViewProbe />
      <LocationDisplay />
    </>
  ),
) {
  return shellTree(client, path, <Route path="c/:conversationId" element={content} />);
}

function SandboxAutoWakeProbe({ canWake }: { canWake: boolean | null }) {
  const { conversationId } = useParams<{ conversationId: string }>();
  const { reconnect } = useSessionReconnect({
    sessionId: conversationId ?? null,
    hostId: "sandbox-1",
    hostResumable: true,
    hostOnline: false,
    isOwner: true,
  });
  useSandboxAutoWake(conversationId, canWake, () => void reconnect());
  return null;
}

function renderShell(
  path: string,
  info?: ServerInfo,
  options: {
    rerenderable?: boolean;
    sessionNavTo?: string;
    dirtyFileViewer?: boolean;
    sandboxAutoWake?: boolean | null;
    sessionContent?: ReactNode;
    seedQueryClient?: (client: QueryClient) => void;
  } = {},
) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  options.seedQueryClient?.(qc);
  const tree = shellTree(
    qc,
    path,
    <>
      <Route
        index
        element={
          <>
            <div>home</div>
            <LocationDisplay />
          </>
        }
      />
      <Route
        path="c/:conversationId"
        element={
          <>
            <TerminalFirstViewProbe />
            <ForkDialogProbe />
            <NavProbe />
            {options.sessionContent}
            {options.sessionNavTo && <SessionNavButton to={options.sessionNavTo} />}
            {options.dirtyFileViewer && <DirtyFileViewerProbe />}
            {options.sandboxAutoWake !== undefined && (
              <SandboxAutoWakeProbe canWake={options.sandboxAutoWake} />
            )}
            <LocationDisplay />
          </>
        }
      />
      {/* The settings page itself renders inside the sidebar (its nav
              replaces the session list), so the body here is irrelevant — what
              matters is that the route is /settings, which is what AppShell
              keys the sidebar pin off. The nav-* links stand in for the real
              Settings button and the sidebar's Back row, both of which live in
              components mocked out here. */}
      <Route
        path="settings/*"
        element={
          <>
            <div>settings</div>
            <NavProbe />
            <LocationDisplay />
          </>
        }
      />
      <Route path="inbox" element={<PathDisplay />} />
      <Route path="extensions/:extensionId/*" element={<div>extension page</div>} />
    </>,
    <AppShellWithRerenderProbe enabled={options.rerenderable === true} />,
  );
  // Without an explicit info the CapabilitiesContext default ("loading")
  // applies, matching production first paint and every pre-existing test.
  return {
    ...render(info ? <CapabilitiesProvider info={info}>{tree}</CapabilitiesProvider> : tree),
    queryClient: qc,
  };
}

function mockConversations(
  convs: {
    id: string;
    permission_level: number | null;
    labels?: Record<string, string>;
    project_id?: string | null;
    host_id?: string | null;
    runner_id?: string | null;
    workspace?: string | null;
    created_at?: number;
    provisional?: boolean;
  }[],
) {
  useConvMock.mockReturnValue({
    data: {
      pages: [
        {
          data: convs.map((c) => ({
            id: c.id,
            object: "conversation" as const,
            title: null,
            created_at: c.created_at ?? 0,
            updated_at: 0,
            labels: c.labels ?? {},
            project_id: c.project_id,
            permission_level: c.permission_level,
            host_id: c.host_id ?? null,
            runner_id: c.runner_id ?? null,
            workspace: c.workspace ?? null,
            provisional: c.provisional,
          })),
          first_id: null,
          last_id: null,
          has_more: false,
        },
      ],
      pageParams: [undefined],
    },
  } as ReturnType<typeof useConversations>);
}

function sessionSnapshot(overrides: Partial<Session> = {}): Session {
  return {
    id: "conv_session",
    agentId: "ag_x",
    agentName: null,
    runnerId: null,
    status: "idle",
    createdAt: 0,
    title: null,
    labels: {},
    items: [],
    pendingElicitations: [],
    permissionLevel: 4,
    parentSessionId: null,
    subAgentName: null,
    kind: "default",
    ...overrides,
  } as Session;
}

function deferredRequest<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((onResolve, onReject) => {
    resolve = onResolve;
    reject = onReject;
  });
  return { promise, resolve, reject };
}

function withWindowOrigin(origin: string, run: () => void) {
  const originalLocation = window.location;
  Object.defineProperty(window, "location", {
    configurable: true,
    value: {
      ...originalLocation,
      origin,
      href: `${origin}/`,
    },
  });
  try {
    run();
  } finally {
    Object.defineProperty(window, "location", { configurable: true, value: originalLocation });
  }
}

beforeEach(() => {
  runnerHealthState.runnerOnline = undefined;
  useConvMock.mockReset();
  useTerminalsMock.mockReset();
  useTerminalsMock.mockReturnValue({
    terminals: [],
    isLoading: false,
    error: null,
  });
  deleteTerminalMutate = vi.fn(() => Promise.resolve());
  useDeleteTerminalMock.mockReset();
  useDeleteTerminalMock.mockReturnValue({
    mutateAsync: deleteTerminalMutate,
    isPending: false,
    isError: false,
  } as unknown as ReturnType<typeof useDeleteTerminal>);
  useChildSessionsMock.mockReset();
  useChildSessionsMock.mockReturnValue({
    children: [],
    isLoading: false,
    error: null,
  });
  useSessionMock.mockReset();
  useSessionMock.mockReturnValue({ session: null, isLoading: false, error: null });
  getSessionSlimMock.mockReset();
  getSessionSlimMock.mockImplementation(realSessionsApi.getSessionSlim);
  useHostsMock.mockReset();
  useHostsMock.mockReturnValue({ data: undefined } as ReturnType<typeof useHosts>);
  forkSessionMock.mockReset();
  // Default: no agent tools/policies → agent-info affordances hidden.
  useSessionAgentMock.mockReset();
  useSessionAgentMock.mockReturnValue({ data: undefined } as ReturnType<typeof useSessionAgent>);
  // Default: loading state (data undefined) → showFilesPanel stays true,
  // no flash for agents that do have os_env.
  useEnvironmentMock.mockReset();
  useEnvironmentMock.mockReturnValue({ data: undefined, isLoading: true } as ReturnType<
    typeof useWorkspaceEnvironment
  >);
  useChangedFilesMock.mockReset();
  useChangedFilesMock.mockReturnValue({ data: undefined, isLoading: true } as unknown as ReturnType<
    typeof useWorkspaceChangedFiles
  >);
  // The Chat/TUI toggle persists its position to sessionStorage so leaving
  // and re-entering a conversation restores the last view. Clear
  // it between tests so persistence from one test can't leak into another.
  sessionStorage.clear();
  // The Files-panel scope (Changed | All) persists to localStorage so the
  // choice carries across sessions. Clear it so a stored preference from one
  // test can't change another test's default scope.
  localStorage.clear();
  writeWorkspacePanelDefault("open");
  clearOptimisticTitles();
  // Reset terminal-first startup signals so one test's terminalPending /
  // failed status can't leak into another's terminalStartingUp.
  useChatStore.setState({
    conversationId: null,
    loadingConversation: false,
    terminalPending: false,
    sessionStatus: "idle",
    status: "idle",
    sandboxStatus: null,
  });
});

afterEach(() => {
  shellRunner.reading = null;
  shellRunner.asked = [];
  shellRunner.held = null;
  toast.dismiss();
  cleanup();
  vi.useRealTimers();
});

describe("AppShell page loading", () => {
  it("keeps the previous page while a navigation waits for the next page's code", async () => {
    mockConversations([]);
    const loadNextPage = vi.fn(() => new Promise<never>(() => {}));
    const NextPage = lazy(loadNextPage);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      shellTree(
        client,
        "/current",
        <>
          <Route path="current" element={<Link to="/next">Next page</Link>} />
          <Route path="next" element={<NextPage />} />
        </>,
      ),
    );
    fireEvent.click(await screen.findByRole("link", { name: "Next page" }));
    await waitFor(() => expect(loadNextPage).toHaveBeenCalled());
    expect(screen.getByRole("link", { name: "Next page" })).toBeVisible();
    expect(screen.getByTestId("sidebar")).toBeVisible();
    expect(screen.queryByRole("status", { name: "Loading" })).toBeNull();
  });
});

describe("AppShell header", () => {
  it("renders the sidebar toggle on all pages", () => {
    mockConversations([]);
    renderShell("/");
    expect(screen.getByRole("button", { name: /sidebar/i })).toBeInTheDocument();
  });

  it("keeps the sidebar while a lazy page's chunk loads", () => {
    mockConversations([]);
    const PendingChunkPage = lazy(() => new Promise<never>(() => {}));
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <Suspense fallback={<div>app loading</div>}>
        {shellTree(qc, "/inbox", <Route path="inbox" element={<PendingChunkPage />} />)}
      </Suspense>,
    );

    fireEvent.click(screen.getByRole("button", { name: "Open sidebar" }));

    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "true");
    expect(
      within(screen.getByRole("main")).getByRole("status", { name: "Loading" }),
    ).toBeInTheDocument();
    expect(screen.queryByText("app loading")).toBeNull();
  });

  it("does not fetch child sessions for a temp id in debug mode", () => {
    mockConversations([]);
    renderShell("/c/temp:12345678?debug=1");

    expect(useChildSessionsMock).not.toHaveBeenCalledWith("temp:12345678");
    expect(screen.queryByTestId("execution-logs-card")).toBeNull();
  });

  it("shows only disabled conversation actions for a provisional temp row", () => {
    mockConversations([{ id: "temp:12345678", permission_level: null, provisional: true }]);
    renderShell("/c/temp:12345678");

    expect(screen.getByRole("button", { name: "Conversation actions" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Share session" })).toBeDisabled();
    expect(screen.getByTestId("fork-probe")).toHaveAttribute("data-can-fork", "false");
  });

  it("shows the optimistic title when the temp row is absent from the shell list cache", () => {
    recordOptimisticTitle("temp:12345678", "Inspect the workspace");
    mockConversations([]);

    renderShell("/c/temp:12345678");

    expect(screen.getByText("Inspect the workspace")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Conversation actions" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Share session" })).toBeDisabled();
    expect(screen.queryByTestId("agent-info-trigger")).toBeNull();
    expect(screen.queryByTestId("session-actions-menu")).toBeNull();
    expect(screen.getByTestId("fork-probe")).toHaveAttribute("data-can-fork", "false");
  });

  it("does not mount file viewers for a temp route with a stale file selection", () => {
    writeSessionWorkspaceState("temp:12345678", {
      open: true,
      openFiles: ["README.md"],
      selectedFilePath: "README.md",
    });
    mockConversations([{ id: "temp:12345678", permission_level: null, provisional: true }]);
    renderShell("/c/temp:12345678");

    expect(screen.queryByTestId("file-viewer")).toBeNull();
    expect(screen.queryByTestId("file-viewer-inline")).toBeNull();
  });

  it("leaves an agent-created session's creator out of the header", async () => {
    mockConversations([]);
    getSessionSlimMock.mockResolvedValue({ id: "conv_manager", title: "Manager" } as Session);
    useSessionMock.mockReturnValue({
      session: {
        id: "conv_worker",
        agentId: "ag_owner",
        agentName: "developer",
        runnerId: null,
        status: "idle",
        createdAt: 1_700_000_000,
        title: "Docs worker",
        labels: { "omnigent.created_by_session_id": "conv_manager" },
        items: [],
        pendingElicitations: [],
        permissionLevel: 4,
        parentSessionId: null,
        subAgentName: null,
        kind: "default",
      },
      isLoading: false,
      error: null,
    });

    renderShell("/c/conv_worker");
    // Let any creator lookup settle so a late label would have rendered.
    await act(async () => {});

    expect(screen.getByText("Docs worker")).toBeInTheDocument();
    expect(screen.queryByText(/Created by/)).toBeNull();
    expect(getSessionSlimMock).not.toHaveBeenCalledWith("conv_manager");
  });

  it("does not read an off-window ordinary session's shared project", async () => {
    const projectId = "a".repeat(32);
    const project = {
      id: projectId,
      name: "Shared launch plan",
      shared: true,
      owner_id: "casey.morgan@example.test",
    };
    const originalFetch = globalThis.fetch;
    const projectReads: string[] = [];
    vi.stubGlobal("fetch", (input: RequestInfo | URL, init?: RequestInit) => {
      const path = new URL(input instanceof Request ? input.url : String(input), location.origin)
        .pathname;
      if (path !== `/v1/projects/${projectId}`) return originalFetch(input, init);
      projectReads.push(path);
      return Promise.resolve(Response.json(project));
    });
    onTestFinished(() => {
      vi.stubGlobal("fetch", originalFetch);
    });
    mockConversations([]);
    useSessionMock.mockReturnValue({
      session: {
        id: "shared_session",
        title: "Shared review",
        projectId,
        permissionLevel: 1,
        labels: {},
        parentSessionId: null,
        items: [],
        pendingElicitations: [],
      } as unknown as Session,
      isLoading: false,
      error: null,
    });
    const shell = renderShell("/c/shared_session", serverInfo({ factory_available: true }));
    await act(async () => {});
    expect(shell.queryClient.getQueryData(projectByIdKey(projectId))).toBeUndefined();
    expect(projectReads).toEqual([]);
    expect(screen.queryByText(project.name)).not.toBeInTheDocument();
  });

  it.each([
    { permissionLevel: 1, role: "Lead" },
    { permissionLevel: 3, role: "Lead" },
    { permissionLevel: 4, role: "Lead" },
    { permissionLevel: 4, role: "Designer" },
    { permissionLevel: 1, role: "Designer" },
    { permissionLevel: 1, role: "Designer", projectCached: false },
    { permissionLevel: 1, role: "Designer", projectCached: false, factoryCached: false },
  ])(
    "renders authorized Factory data and cache updates for an off-window $role (access=$permissionLevel)",
    async ({ permissionLevel, role, projectCached = true, factoryCached = true }) => {
      const projectId = "0123456789abcdef0123456789abcdef";
      let projectName = "Example Factory";
      const projectReads: string[] = [];
      const factoryReads: string[] = [];
      {
        const originalFetch = globalThis.fetch;
        vi.stubGlobal("fetch", (input: RequestInfo | URL, init?: RequestInit) => {
          const path = new URL(
            input instanceof Request ? input.url : String(input),
            location.origin,
          ).pathname;
          if (path.startsWith(`/v1/projects/${projectId}/factory`)) factoryReads.push(path);
          if (path !== `/v1/projects/${projectId}`) return originalFetch(input, init);
          projectReads.push(path);
          return Promise.resolve(Response.json({ id: projectId, name: projectName, config: {} }));
        });
        onTestFinished(() => {
          vi.stubGlobal("fetch", originalFetch);
        });
      }
      const projectsMock = vi.mocked(useProjects);
      projectsMock.mockImplementation(
        () =>
          ({
            data:
              permissionLevel === 4
                ? [
                    { id: "other-project", name: projectName, icon: "🌳" },
                    { id: projectId, name: projectName, icon: "🚀" },
                  ]
                : [],
          }) as ReturnType<typeof useProjects>,
      );
      onTestFinished(() => {
        projectsMock.mockReturnValue({ data: [] } as unknown as ReturnType<typeof useProjects>);
      });
      mockConversations([]);
      useSessionMock.mockReturnValue({
        session: {
          id: "role-session",
          title: role,
          agentName: "codex-native-ui",
          harness: "codex-native",
          projectId,
          permissionLevel,
          project_id: "Old Factory",
          labels: {
            "omnigent.project_identity_id":
              role === "Lead" ? "00000000000000000000000000000001" : "designer",
          },
          parentSessionId: null,
          items: [],
          pendingElicitations: [],
        } as unknown as Session,
        isLoading: false,
        error: null,
      });
      const shell = renderShell("/c/role-session", serverInfo({ factory_available: true }), {
        rerenderable: true,
        sessionContent: role === "Lead" && <FactorySessionIdentity sessionId="role-session" />,
        seedQueryClient: (client) => {
          if (!factoryCached) return;
          client.setQueryData(factoryKeys.settings(projectId), { enabled: true });
          client.setQueryData(factoryKeys.identities(projectId), {
            data: [
              {
                id: role === "Lead" ? "orchestrator" : "designer",
                name: role,
                is_lead: role === "Lead",
              },
            ],
          });
          if (permissionLevel === 1 && projectCached)
            client.setQueryData(projectByIdKey(projectId), {
              id: projectId,
              name: projectName,
              config: {},
            });
        },
      });
      const breadcrumb = screen.getByRole("navigation", { name: "Conversation" });
      if (!projectCached) {
        await act(async () => {});
        expect(within(breadcrumb).queryByRole("link", { name: /^Project:/ })).toBeNull();
        expect(breadcrumb).toHaveTextContent(role);
        expect(projectReads).toHaveLength(0);
        expect(factoryReads).toHaveLength(0);
        return;
      }
      await waitFor(() =>
        expect(within(breadcrumb).getByText("Example Factory")).toBeInTheDocument(),
      );
      expect(projectReads).toHaveLength(permissionLevel === 3 ? 1 : 0);
      if (role === "Lead") {
        const header = breadcrumb.closest("header")!;
        const headerPortrait = within(header).getByRole("img", { name: "Lead agent" });
        expect(headerPortrait.parentElement).toHaveClass("max-md:hidden");
        const portraits = screen.getAllByRole("img", { name: "Lead agent" });
        expect(portraits).toHaveLength(2);
        const transcriptPortrait = portraits.find((portrait) => !header.contains(portrait))!;
        expect(transcriptPortrait.parentElement).toHaveClass("md:hidden");
        expect(transcriptPortrait.parentElement).not.toHaveClass("hidden");
        expect(transcriptPortrait.parentElement).not.toHaveClass("max-md:hidden");
        for (const portrait of portraits)
          expect(portrait.querySelector('[data-harness-icon="codex"]')).not.toBeNull();
      } else expect(screen.queryByRole("img", { name: "Designer agent" })).toBeNull();
      if (permissionLevel === 4)
        expect(within(breadcrumb).getByTestId("project-icon")).toHaveTextContent("🚀");
      expect(breadcrumb).toHaveTextContent(`Example Factory/${role}`);
      expect(screen.queryByTestId("header-project-tag")).not.toBeInTheDocument();
      expect(
        within(breadcrumb).getByRole("link", { name: `Project: ${projectName}` }),
      ).toHaveAttribute("href", `/projects/Example%20Factory?projectId=${projectId}`);

      projectName = "Renamed Factory";
      if (permissionLevel !== 4)
        await act(() =>
          shell.queryClient.setQueryData(projectByIdKey(projectId), {
            id: projectId,
            name: projectName,
            config: {},
          }),
        );
      fireEvent.click(screen.getByTestId("rerender-shell"));
      expect(
        within(breadcrumb).getByRole("link", { name: `Project: ${projectName}` }),
      ).toHaveAttribute("href", `/projects/Renamed%20Factory?projectId=${projectId}`);
      expect(within(breadcrumb).queryByText("Old Factory")).not.toBeInTheDocument();
      if (permissionLevel !== 4) {
        const originalFetch = globalThis.fetch;
        vi.stubGlobal("fetch", (input: RequestInfo | URL, init?: RequestInit) =>
          String(input).endsWith(`/v1/projects/${projectId}`)
            ? Promise.resolve(Response.json({}, { status: 403 }))
            : originalFetch(input, init),
        );
        onTestFinished(() => {
          vi.stubGlobal("fetch", originalFetch);
        });
        await act(() =>
          shell.queryClient
            .fetchQuery({
              queryKey: projectByIdKey(projectId),
              queryFn: () => getProject(projectId),
              staleTime: 0,
            })
            .catch(() => undefined),
        );
        await waitFor(() =>
          expect(within(breadcrumb).queryByText(projectName)).not.toBeInTheDocument(),
        );
      }
      await act(() =>
        shell.queryClient.setQueryData(factoryKeys.settings(projectId), { enabled: false }),
      );
      await waitFor(() =>
        expect(within(breadcrumb).queryByText(projectName)).not.toBeInTheDocument(),
      );
    },
  );

  it.each([
    ["project-denied", "project", 403],
    ["project-missing", "project", 404],
    ["session-only-share", "factory", 403],
    ["project-access-revoked", "factory", 404],
    ["role-denied", "identities", 403],
    ["role-missing", "identities", 404],
    ["factory-off", "off", 200],
    ["ordinary-session", "ordinary", 200],
    ["unfiled-row-stale-snapshot", "unfiled", 200],
    ["moved-row-stale-snapshot", "moved", 200],
    ["different-session-snapshot", "mismatched", 200],
  ])("does not reveal a Factory for %s", async (scenario, deniedResource, status) => {
    const projectId = `project-${scenario}`;
    mockConversations(
      deniedResource === "unfiled" || deniedResource === "moved"
        ? [
            {
              id: "shared-session",
              permission_level: 1,
              project_id: deniedResource === "unfiled" ? null : "different-project",
            },
          ]
        : [
            {
              id: "shared-session",
              permission_level: 1,
              project_id: projectId,
              labels: {},
            },
          ],
    );
    useSessionMock.mockReturnValue({
      session: {
        id: deniedResource === "mismatched" ? "previous-session" : "shared-session",
        title: "Lead",
        projectId,
        permissionLevel: 1,
        labels:
          deniedResource === "ordinary"
            ? {}
            : { "omnigent.project_identity_id": "00000000000000000000000000000001" },
        parentSessionId: null,
        items: [],
        pendingElicitations: [],
      } as unknown as Session,
      isLoading: false,
      error: null,
    });
    const originalFetch = globalThis.fetch;
    const requests: string[] = [];
    vi.stubGlobal("fetch", (input: RequestInfo | URL, init?: RequestInit) => {
      const path = new URL(input instanceof Request ? input.url : String(input), location.origin)
        .pathname;
      if (!path.startsWith(`/v1/projects/${projectId}`)) return originalFetch(input, init);
      requests.push(path);
      let resource = "project";
      if (path.endsWith("/factory")) resource = "factory";
      if (path.endsWith("/identities")) resource = "identities";
      if (resource === deniedResource)
        return Promise.resolve(
          Response.json({ error: { message: "Private Factory" } }, { status }),
        );
      if (resource === "factory") return Promise.resolve(Response.json({ enabled: true }));
      if (resource === "identities")
        return Promise.resolve(
          Response.json({
            data: [{ id: "orchestrator", name: "Lead", is_lead: true }],
            next_cursor: null,
          }),
        );
      return Promise.resolve(Response.json({ id: projectId, name: "Private Factory", config: {} }));
    });
    onTestFinished(() => {
      vi.stubGlobal("fetch", originalFetch);
    });
    const shell = renderShell(
      "/c/shared-session",
      serverInfo({ factory_available: deniedResource !== "off" }),
    );
    if (!["off", "ordinary", "unfiled", "moved", "mismatched"].includes(deniedResource)) {
      const resourceKeys = {
        factory: factoryKeys.settings(projectId),
        identities: factoryKeys.identities(projectId),
        project: projectByIdKey(projectId),
      };
      const key = resourceKeys[deniedResource as keyof typeof resourceKeys];
      await waitFor(() => expect(shell.queryClient.getQueryState(key)?.status).toBe("error"));
    } else expect(requests).toHaveLength(0);
    expect(screen.getByRole("navigation", { name: "Conversation" })).toHaveTextContent("Lead");
    expect(screen.queryByText("Private Factory")).not.toBeInTheDocument();
    expect(screen.queryByLabelText(/^Project:/)).not.toBeInTheDocument();
    expect(screen.queryByRole("img", { name: "Lead agent" })).not.toBeInTheDocument();
  });

  it.each([
    { title: "Off-window owner session", archived: false, sibling: false },
    { title: null, archived: true, sibling: false },
    { title: "Archived sibling", archived: true, sibling: true },
  ])(
    "shows owner actions for an off-window session ($title, archived=$archived)",
    ({ title, archived, sibling }) => {
      mockConversations([]);
      useSessionMock.mockReturnValue({
        session: {
          id: "conv_off_window",
          agentId: "ag_owner",
          agentName: "developer",
          runnerId: null,
          status: "idle",
          createdAt: 1_700_000_000,
          title,
          archived,
          family: sibling ? { id: "family", representative_id: "other", pinned: false } : undefined,
          labels: {},
          items: [],
          pendingElicitations: [],
          permissionLevel: 4,
          parentSessionId: null,
          subAgentName: null,
          kind: "default",
        },
        isLoading: false,
        error: null,
      });

      renderShell("/c/conv_off_window");

      const actions = screen.getByRole("button", { name: "Conversation actions" });
      expect(actions).toBeInTheDocument();
      fireEvent.pointerDown(actions, { button: 0, ctrlKey: false });
      expect(
        screen.getByRole("menuitem", { name: archived ? "Unarchive" : "Archive" }),
      ).toBeInTheDocument();
      if (sibling) expect(screen.queryByTestId("header-move-to-project")).toBeNull();
      else expect(screen.getByTestId("header-move-to-project")).toBeInTheDocument();
    },
  );

  it.each<{
    source: string;
    snapshot: SessionStatus;
    backgroundTasks?: number;
    bound: SessionStatus | null;
    row: Partial<Conversation> | null;
    asks: boolean;
  }>([
    { source: "the bound live store", snapshot: "idle", bound: "running", row: null, asks: true },
    {
      source: "the snapshot before binding",
      snapshot: "waiting",
      bound: null,
      row: null,
      asks: true,
    },
    {
      source: "the snapshot while the bind loads",
      snapshot: "running",
      bound: "idle",
      row: null,
      asks: true,
    },
    {
      source: "the streamed row's goal-driven background work",
      snapshot: "idle",
      bound: "idle",
      row: { status: "idle", background_work_running: true },
      asks: true,
    },
    {
      source: "the streamed row's pending approval",
      snapshot: "idle",
      bound: "idle",
      row: { status: "idle", pending_elicitations_count: 1 },
      asks: true,
    },
    {
      source: "the streamed row over a stale snapshot",
      snapshot: "running",
      bound: "idle",
      row: { status: "idle", pending_elicitations_count: 0, background_work_running: false },
      asks: false,
    },
    {
      // A row fetched by id has no background flag until the stream settles it.
      source: "the snapshot's background tasks under a fetched row",
      snapshot: "idle",
      backgroundTasks: 1,
      bound: null,
      row: { status: "idle", pending_elicitations_count: 0 },
      asks: true,
    },
  ])(
    "archive confirmation for an off-window session follows $source",
    async ({ snapshot, backgroundTasks = 0, bound, row, asks }) => {
      const fetchMock = vi.fn(async (_url: RequestInfo | URL, _init?: RequestInit) =>
        Response.json({ id: "conv_off_window", archived: true }),
      );
      vi.stubGlobal("fetch", fetchMock);
      onTestFinished(() => {
        vi.unstubAllGlobals();
      });
      const archiveRequests = () =>
        fetchMock.mock.calls.filter(([, init]) => init?.method === "PATCH");
      mockConversations([]);
      useChatStore.setState({
        conversationId: bound === null ? "conv_other" : "conv_off_window",
        sessionStatus: bound ?? "idle",
        // A bound store without a streamed row may still be hydrating.
        loadingConversation: bound !== null && row === null,
      });
      useSessionMock.mockReturnValue({
        session: sessionSnapshot({
          id: "conv_off_window",
          agentId: "ag_owner",
          agentName: "developer",
          status: snapshot,
          createdAt: 1_700_000_000,
          title: "Off-window owner session",
          archived: false,
          backgroundTaskCount: backgroundTasks,
          // A stale snapshot still lists an approval the streamed row reports resolved.
          pendingElicitations: snapshot === "running" && row ? [{ id: "elicit_resolved" }] : [],
        }),
        isLoading: false,
        error: null,
      });

      renderShell("/c/conv_off_window", undefined, {
        // The open-session row the session-updates stream keeps current.
        seedQueryClient: (client) => {
          if (!row) return;
          client.setQueryData(["conversation-backfill", "conv_off_window"], {
            id: "conv_off_window",
            object: "conversation",
            created_at: 1_700_000_000,
            updated_at: 1_700_000_000,
            labels: {},
            permission_level: 4,
            ...row,
          });
        },
      });
      fireEvent.pointerDown(screen.getByRole("button", { name: "Conversation actions" }), {
        button: 0,
        ctrlKey: false,
      });
      fireEvent.click(screen.getByRole("menuitem", { name: "Archive" }));

      if (!asks) {
        expect(await screen.findByText("home")).toBeInTheDocument();
        expect(screen.queryByTestId("archive-running-dialog")).toBeNull();
        await waitFor(() => expect(archiveRequests()).toHaveLength(1));
        const [url, init] = archiveRequests()[0];
        expect(String(url)).toContain("/v1/sessions/conv_off_window");
        expect(JSON.parse(String(init?.body))).toEqual({ archived: true });
        return;
      }
      const dialog = await screen.findByRole("dialog", { name: "Archive running session?" });
      fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
      await waitFor(() => expect(screen.queryByTestId("archive-running-dialog")).toBeNull());
      expect(screen.queryByText("home")).toBeNull();
      expect(archiveRequests()).toHaveLength(0);
    },
  );

  it("keeps owner actions hidden for an off-window sub-agent", () => {
    mockConversations([]);
    useSessionMock.mockReturnValue({
      session: {
        id: "conv_child",
        agentId: "ag_owner",
        agentName: "developer",
        runnerId: null,
        status: "idle",
        createdAt: 1_700_000_000,
        title: "Child session",
        labels: {},
        items: [],
        pendingElicitations: [],
        permissionLevel: 4,
        parentSessionId: "conv_parent",
        subAgentName: "researcher",
        kind: "sub_agent",
      },
      isLoading: false,
      error: null,
    });

    renderShell("/c/conv_child");

    fireEvent.pointerDown(screen.getByTestId("desktop-fork-actions-menu"), { button: 0 });
    expect(screen.getByRole("menuitem", { name: "Fork" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "Rename" })).toBeNull();
    expect(screen.queryByRole("menuitem", { name: "Delete" })).toBeNull();
  });

  describe("the Chat/Terminal switch of a terminal-first session", () => {
    /** A window `width` px wide, as every min- and max-width query reads it (rem is 16px). */
    function windowWidth(width: number) {
      const baseMatchMedia = window.matchMedia;
      const answer = (query: string) => {
        const bound = /^\((min|max)-width: ([\d.]+)(px|rem)\)$/.exec(query);
        if (!bound) return baseMatchMedia(query).matches;
        const limit = Number(bound[2]) * (bound[3] === "rem" ? 16 : 1);
        return bound[1] === "min" ? width >= limit : width <= limit;
      };
      const matchMedia = vi.spyOn(window, "matchMedia").mockImplementation((query: string) => ({
        ...baseMatchMedia(query),
        matches: answer(query),
      }));
      onTestFinished(() => matchMedia.mockRestore());
    }

    function terminalFirstSession(labels: Record<string, string> = { "omnigent.ui": "terminal" }) {
      mockConversations([{ id: "conv_terminal", permission_level: null, labels }]);
      useTerminalsMock.mockReturnValue({
        terminals: [{ id: "terminal_claude_main", name: "claude", session: "main", running: true }],
        isLoading: false,
        error: null,
      });
    }

    const viewSwitch = () =>
      screen.getByRole("group", { name: "Switch between chat and terminal" });

    it("stays in the header in the desktop layout, with no row of the chat's own", () => {
      windowWidth(1440);
      terminalFirstSession();
      renderShell("/c/conv_terminal");

      expect(screen.queryByRole("group", { name: "Chat pane" })).toBeNull();
      expect(document.querySelector("header")).toContainElement(viewSwitch());
      expect(viewSwitch()).toHaveAttribute("data-variant", "header");
    });
  });

  it("defaults to chat view on a native Claude session", () => {
    // The shell used to auto-open the terminals panel for terminal-first
    // sessions. The new behavior is: default to Chat, let the user opt
    // into Terminal via the connection-pill segmented control. Note that
    // the TerminalsPanel drawer is never mounted for terminal-first
    // sessions — the terminal renders inline inside main via
    // MainTerminalView, so we assert the panel is absent (rather than
    // closed) and the probe's view is "chat".
    mockConversations([
      {
        id: "conv_terminal",
        permission_level: null,
        labels: { "omnigent.ui": "terminal" },
      },
    ]);
    useTerminalsMock.mockReturnValue({
      terminals: [
        {
          id: "terminal_claude_main",
          name: "claude",
          session: "main",
          running: true,
        },
      ],
      isLoading: false,
      error: null,
    });

    renderShell("/c/conv_terminal");

    expect(screen.queryByTestId("terminals-panel")).toBeNull();
    expect(screen.getByTestId("view-probe")).toHaveAttribute("data-view", "chat");
  });

  it("restores terminal view from the URL on refresh", () => {
    mockConversations([
      {
        id: "conv_terminal",
        permission_level: null,
        labels: { "omnigent.ui": "terminal" },
      },
    ]);
    useTerminalsMock.mockReturnValue({
      terminals: [
        {
          id: "terminal_claude_main",
          name: "claude",
          session: "main",
          running: true,
        },
      ],
      isLoading: false,
      error: null,
    });

    renderShell("/c/conv_terminal?file=README.md&view=terminal");

    expect(screen.getByTestId("view-probe")).toHaveAttribute("data-view", "terminal");
    expect(screen.getByTestId("url-params")).toHaveTextContent("file=README.md");
    expect(screen.getByTestId("url-params")).toHaveTextContent("view=terminal");
  });

  it("restores an explicit chat view over a stored terminal view", () => {
    mockConversations([
      {
        id: "conv_terminal",
        permission_level: null,
        labels: { "omnigent.ui": "terminal" },
      },
    ]);
    useTerminalsMock.mockReturnValue({
      terminals: [
        {
          id: "terminal_claude_main",
          name: "claude",
          session: "main",
          running: true,
        },
      ],
      isLoading: false,
      error: null,
    });
    sessionStorage.setItem("omnigent.web.panel-key:conv_terminal", "terminal:terminal_claude_main");

    renderShell("/c/conv_terminal?view=chat");

    expect(screen.getByTestId("view-probe")).toHaveAttribute("data-view", "chat");
    expect(screen.getByTestId("url-params")).toHaveTextContent("view=chat");
  });

  it("restores terminal view when session labels load after the initial refresh", async () => {
    mockConversations([]);
    useTerminalsMock.mockReturnValue({
      terminals: [
        {
          id: "terminal_claude_main",
          name: "claude",
          session: "main",
          running: true,
        },
      ],
      isLoading: false,
      error: null,
    });

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const makeTree = () => sessionShellTree(qc, "/c/conv_terminal?view=terminal");
    const { rerender } = render(makeTree());

    expect(screen.getByTestId("view-probe")).toHaveAttribute("data-view", "chat");

    mockConversations([
      {
        id: "conv_terminal",
        permission_level: null,
        labels: { "omnigent.ui": "terminal" },
      },
    ]);
    rerender(makeTree());

    await waitFor(() =>
      expect(screen.getByTestId("view-probe")).toHaveAttribute("data-view", "terminal"),
    );
  });

  it("shows the terminal-startup spinner while a terminal-first session is coming up", () => {
    // Baseline for the suppression test below: terminalPending (PTY being
    // created) with no terminals available drives terminalStartingUp true.
    mockConversations([
      { id: "conv_terminal", permission_level: null, labels: { "omnigent.ui": "terminal" } },
    ]);
    // terminalPending is only ever emitted by a live runner — model it.
    runnerHealthState.runnerOnline = true;
    useChatStore.setState({ terminalPending: true, sessionStatus: "running" });

    renderShell("/c/conv_terminal");

    expect(screen.getByTestId("view-probe")).toHaveAttribute("data-terminal-starting-up", "true");
  });

  it("suppresses the terminal-startup spinner once the session has failed", () => {
    // A runner that crashed before connecting sits in the startup window
    // (terminalPending/starting) but can never come up. The failed status
    // must drop the spinner so the error banner stands alone — otherwise
    // the user sees a spinner that spins forever beside the error.
    mockConversations([
      { id: "conv_terminal", permission_level: null, labels: { "omnigent.ui": "terminal" } },
    ]);
    useChatStore.setState({ terminalPending: true, sessionStatus: "failed" });

    renderShell("/c/conv_terminal");

    expect(screen.getByTestId("view-probe")).toHaveAttribute("data-terminal-starting-up", "false");
  });

  it("keeps the terminal-startup spinner when a send is relaunching a failed session", () => {
    // A runner disconnect marks the session failed, and that status lingers
    // until the relaunched runner pushes a fresh edge. A send in flight
    // (local status "streaming") means the host is relaunching the runner
    // right now, so the spinner must show through the relaunch window
    // instead of leaving a silent gap until the runner is fully booted.
    mockConversations([
      { id: "conv_terminal", permission_level: null, labels: { "omnigent.ui": "terminal" } },
    ]);
    runnerHealthState.runnerOnline = true;
    useChatStore.setState({ terminalPending: true, sessionStatus: "failed", status: "streaming" });

    renderShell("/c/conv_terminal");

    expect(screen.getByTestId("view-probe")).toHaveAttribute("data-terminal-starting-up", "true");
  });

  it("treats an unhydrated session row as startup so a fresh session never looks stopped", () => {
    // Before the sidebar list or snapshot hydrates, a brand-new session is
    // indistinguishable from a stopped one; the spinner must cover that
    // gap or the Terminal view flashes Resume during startup.
    useConvMock.mockReturnValue({
      data: undefined,
      isLoading: true,
    } as unknown as ReturnType<typeof useConversations>);
    useSessionMock.mockReturnValue({ session: null, isLoading: true, error: null });

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const makeTree = () => sessionShellTree(qc, "/c/conv_fresh");
    const { rerender } = render(makeTree());
    expect(screen.getByTestId("view-probe")).toHaveAttribute("data-terminal-starting-up", "true");

    // Partial hydration: the snapshot resolved (terminal_pending=true,
    // fresh row) but the store bind hasn't applied pending and the list
    // is still loading. The bridged snapshot pending must hold startup.
    runnerHealthState.runnerOnline = false;
    useSessionMock.mockReturnValue({
      session: {
        id: "conv_fresh",
        agentId: "ag_fresh",
        agentName: "developer",
        runnerId: null,
        status: "idle",
        createdAt: Math.floor(Date.now() / 1000),
        title: "Fresh session",
        labels: { "omnigent.ui": "terminal" },
        items: [],
        pendingElicitations: [],
        permissionLevel: null,
        parentSessionId: null,
        subAgentName: null,
        kind: "default",
        terminalPending: true,
      },
      isLoading: false,
      error: null,
    });
    rerender(makeTree());
    expect(screen.getByTestId("view-probe")).toHaveAttribute("data-terminal-starting-up", "true");
  });

  it("does not spin for a hydrated stopped session — it stays resumable", () => {
    // The genuine-stop-after-reload shape: fresh created_at, runner down,
    // and NO terminal_pending — the stopped UI must own Resume here; the
    // liveness cold-boot grace alone must not read it as startup.
    runnerHealthState.runnerOnline = false;
    mockConversations([
      {
        id: "conv_stopped",
        permission_level: null,
        labels: { "omnigent.ui": "terminal" },
        created_at: Math.floor(Date.now() / 1000),
      },
    ]);

    renderShell("/c/conv_stopped");

    expect(screen.getByTestId("view-probe")).toHaveAttribute("data-terminal-starting-up", "false");
  });

  it("holds startup while an online terminal-first runner's PTY is still arriving", () => {
    // The runner can register online before its auto-created PTY reaches
    // the inventory; a terminal-first session inside its cold-boot grace
    // must keep the startup state (never Resume) through that gap.
    runnerHealthState.runnerOnline = true;
    const created = Math.floor(Date.now() / 1000);
    mockConversations([
      {
        id: "conv_fresh_online",
        permission_level: null,
        labels: { "omnigent.ui": "terminal" },
        created_at: created,
      },
    ]);

    renderShell("/c/conv_fresh_online");

    expect(screen.getByTestId("view-probe")).toHaveAttribute("data-terminal-starting-up", "true");
  });

  it("releases startup when a fresh session's PTY disappears mid-mount", () => {
    // A PTY present this mount and then vanished is a stop, not a startup
    // gap: the grace must not pin the spinner over the Resume affordance.
    runnerHealthState.runnerOnline = true;
    const created = Math.floor(Date.now() / 1000);
    mockConversations([
      {
        id: "conv_fresh_deleted",
        permission_level: null,
        labels: { "omnigent.ui": "terminal" },
        created_at: created,
      },
    ]);
    useTerminalsMock.mockReturnValue({
      terminals: [{ id: "terminal_tui_main", name: "tui", session: "main", running: true }],
      isLoading: false,
      error: null,
    });

    // Stable QueryClient + fresh element per render so the rerender reads
    // the updated mock (React bails on an identical element reference).
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const makeTree = () => sessionShellTree(qc, "/c/conv_fresh_deleted");
    const { rerender } = render(makeTree());

    // The PTY disappears (runner stopped / terminal deleted): startup
    // must release so the stopped UI can offer Resume.
    useTerminalsMock.mockReturnValue({ terminals: [], isLoading: false, error: null });
    rerender(makeTree());

    expect(screen.getByTestId("view-probe")).toHaveAttribute("data-terminal-starting-up", "false");
  });

  it("holds startup on a cross-session switch to a fresh terminal-first session", () => {
    // Switching from a session WITH an agent PTY to a fresh terminal-first
    // session must not leak the prior PTY observation into the grace.
    runnerHealthState.runnerOnline = true;
    const created = Math.floor(Date.now() / 1000);
    mockConversations([
      {
        id: "conv_lived",
        permission_level: null,
        labels: { "omnigent.ui": "terminal" },
        created_at: created - 3600,
      },
      {
        id: "conv_new",
        permission_level: null,
        labels: { "omnigent.ui": "terminal" },
        created_at: created,
      },
    ]);
    useTerminalsMock.mockReturnValue({
      terminals: [{ id: "terminal_tui_main", name: "tui", session: "main", running: true }],
      isLoading: false,
      error: null,
    });

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      sessionShellTree(
        qc,
        "/c/conv_lived",
        <>
          <TerminalFirstViewProbe />
          <SessionNavButton to="/c/conv_new" />
        </>,
      ),
    );

    // Switch to the fresh session whose PTY has not arrived yet.
    useTerminalsMock.mockReturnValue({ terminals: [], isLoading: false, error: null });
    fireEvent.click(screen.getByTestId("nav-session"));

    expect(screen.getByTestId("view-probe")).toHaveAttribute("data-terminal-starting-up", "true");
  });

  it("holds startup while the session's managed sandbox is still launching", () => {
    // Provisioning outlasts the cold-boot grace, and the server reports a
    // session with no runner yet as reachable, so only the launch status
    // keeps the terminal from offering Resume.
    runnerHealthState.runnerOnline = true;
    mockConversations([
      {
        id: "conv_sandbox",
        permission_level: null,
        labels: { "omnigent.ui": "terminal" },
        created_at: Math.floor(Date.now() / 1000) - 600,
      },
    ]);
    useChatStore.setState({ sandboxStatus: { stage: "provisioning" } });

    renderShell("/c/conv_sandbox");

    expect(screen.getByTestId("view-probe")).toHaveAttribute("data-terminal-starting-up", "true");
  });

  it("releases startup once the managed sandbox launch fails", () => {
    // A failed launch never brings a terminal; its failure band owns the view.
    runnerHealthState.runnerOnline = true;
    mockConversations([
      {
        id: "conv_sandbox_failed",
        permission_level: null,
        labels: { "omnigent.ui": "terminal" },
        created_at: Math.floor(Date.now() / 1000) - 600,
      },
    ]);
    useChatStore.setState({ sandboxStatus: { stage: "failed", error: "quota exceeded" } });

    renderShell("/c/conv_sandbox_failed");

    expect(screen.getByTestId("view-probe")).toHaveAttribute("data-terminal-starting-up", "false");
  });

  it("does not hold startup for a fresh chat-first session with an online runner", () => {
    // Same shape minus the terminal-first label: the grace is scoped to
    // terminal-first sessions, so chat-first behavior is unchanged.
    runnerHealthState.runnerOnline = true;
    const created = Math.floor(Date.now() / 1000);
    mockConversations([{ id: "conv_chat_fresh", permission_level: null, created_at: created }]);

    renderShell("/c/conv_chat_fresh");

    expect(screen.getByTestId("view-probe")).toHaveAttribute("data-terminal-starting-up", "false");
  });
});

describe("TerminalFirstContext", () => {
  it("flags terminal-first sessions and reports terminal availability", () => {
    // The context drives both the inline Chat/Terminal pill in
    // ChatPage's ConnectionIndicator and the visibility of the right-
    // rail terminals card. We assert via a test probe to keep these
    // shell-level tests independent of the consumer's rendering.
    mockConversations([
      {
        id: "conv_native",
        permission_level: null,
        labels: {
          "omnigent.ui": "terminal",
          "omnigent.wrapper": "claude-code-native-ui",
        },
      },
      {
        id: "conv_regular",
        permission_level: null,
        labels: {},
      },
    ]);
    useTerminalsMock.mockReturnValue({
      terminals: [{ id: "terminal_claude_main", name: "claude", session: "main", running: true }],
      isLoading: false,
      error: null,
    });

    renderShell("/c/conv_native");
    const probe = screen.getByTestId("view-probe");
    expect(probe).toHaveAttribute("data-is-terminal-first", "true");
    expect(probe).toHaveAttribute("data-is-claude-native", "true");
    expect(probe).toHaveAttribute("data-terminals-available", "true");
    expect(probe).toHaveAttribute("data-view", "chat");

    cleanup();
    renderShell("/c/conv_regular");
    const regularProbe = screen.getByTestId("view-probe");
    expect(regularProbe).toHaveAttribute("data-is-terminal-first", "false");
    expect(regularProbe).toHaveAttribute("data-is-claude-native", "false");
  });

  it("targets the agent terminal while a user shell remains open in the workspace rail", async () => {
    writeSessionWorkspaceState("conv_native", {
      open: true,
      selectedTerminalKey: "terminal:terminal_bash_s1",
    });
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null, home: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([
      {
        id: "conv_native",
        permission_level: null,
        labels: {
          "omnigent.ui": "terminal",
          "omnigent.wrapper": "codex-native-ui",
        },
      },
    ]);
    useTerminalsMock.mockReturnValue({
      terminals: [
        { id: "terminal_bash_s1", name: "bash", session: "s1", running: true },
        { id: "terminal_codex_main", name: "codex", session: "main", running: true },
      ],
      isLoading: false,
      error: null,
    });

    renderShell("/c/conv_native");

    // findByTestId waits for the lazy TerminalView chunk to resolve through its Suspense boundary.
    expect(await screen.findByTestId("terminal-view-stub")).toHaveTextContent("terminal_bash_s1");
    fireEvent.click(screen.getByTestId("view-mode-terminal"));
    expect(screen.getByTestId("view-probe")).toHaveAttribute(
      "data-terminal-view-key",
      "terminal:terminal_codex_main",
    );
    expect(screen.getByTestId("terminal-view-stub")).toHaveTextContent("terminal_bash_s1");
  });

  it("allows Terminal view when only a user shell is cached", () => {
    mockConversations([
      {
        id: "conv_native",
        permission_level: null,
        labels: { "omnigent.ui": "terminal" },
      },
    ]);
    useTerminalsMock.mockReturnValue({
      terminals: [{ id: "terminal_bash_s1", name: "bash", session: "s1", running: true }],
      isLoading: false,
      error: null,
    });

    renderShell("/c/conv_native");

    const probe = screen.getByTestId("view-probe");
    expect(probe).toHaveAttribute("data-terminals-available", "false");
    const terminalToggle = screen.getByTestId("view-mode-terminal");
    expect(terminalToggle).toBeEnabled();
    fireEvent.click(terminalToggle);
    expect(probe).toHaveAttribute("data-view", "terminal");
    expect(probe).toHaveAttribute("data-terminal-view-key", "");
  });

  it("flags a child (sub-agent) session terminal-first from the snapshot when the sidebar omits it", () => {
    // The sidebar conversations list omits sub-agent rows, so for a
    // user-added claude-native agent ``activeConv`` is null and the
    // terminal-first flags must come from the per-session snapshot
    // (useSession). Regression guard for the reported "added claude-native
    // agent has no Chat|Terminal pill" bug.
    mockConversations([]); // sidebar omits the child row
    useSessionMock.mockReturnValue({
      session: {
        id: "conv_added_child",
        agentId: "ag_x",
        agentName: null,
        runnerId: null,
        status: "idle",
        createdAt: 0,
        title: null,
        labels: {
          "omnigent.ui": "terminal",
          "omnigent.wrapper": "claude-code-native-ui",
        },
        items: [],
        pendingElicitations: [],
        permissionLevel: 4,
        parentSessionId: "conv_parent",
        subAgentName: null,
        kind: "sub_agent",
      },
      isLoading: false,
      error: null,
    });
    useTerminalsMock.mockReturnValue({
      terminals: [
        { id: "terminal_child", name: "claude", session: "conv_added_child", running: true },
      ],
      isLoading: false,
      error: null,
    });

    renderShell("/c/conv_added_child");
    const probe = screen.getByTestId("view-probe");
    expect(probe).toHaveAttribute("data-is-terminal-first", "true");
    expect(probe).toHaveAttribute("data-is-claude-native", "true");
  });

  it("flipping to Terminal in a terminal-first session keeps the rail visible and never mounts the drawer", () => {
    // Terminal-first sessions render the terminal inline in main (via
    // MainTerminalView in ChatPage). The TerminalsPanel drawer is never
    // mounted for these sessions, and the right rail (FilesPanel)
    // stays visible alongside the inline terminal.
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([
      {
        id: "conv_native",
        permission_level: null,
        labels: { "omnigent.ui": "terminal" },
      },
    ]);
    useTerminalsMock.mockReturnValue({
      terminals: [{ id: "terminal_claude_main", name: "claude", session: "main", running: true }],
      isLoading: false,
      error: null,
    });

    renderShell("/c/conv_native");

    // Default: chat view, drawer not mounted, the rail (Files panel) shows.
    // With no child agents the Agents tab is hidden, so the rail lands on its
    // default Files tab, which mounts FilesPanel.
    expect(screen.getByTestId("view-probe")).toHaveAttribute("data-view", "chat");
    expect(screen.queryByTestId("terminals-panel")).toBeNull();
    expect(screen.getByTestId("files-panel")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Terminal" }));

    // After flip: view is "terminal", drawer still NOT mounted (inline
    // render lives in ChatPage), and the rail's files panel remains. The URL
    // records the view so refreshing returns to the same surface.
    expect(screen.getByTestId("view-probe")).toHaveAttribute("data-view", "terminal");
    expect(screen.getByTestId("url-params")).toHaveTextContent("view=terminal");
    expect(screen.queryByTestId("terminals-panel")).toBeNull();
    expect(screen.getByTestId("files-panel")).toBeInTheDocument();

    // Toggling back to Chat returns the probe to "chat" and records that
    // explicit choice for refreshes where Terminal may be the default.
    fireEvent.click(screen.getByRole("button", { name: "Chat" }));
    expect(screen.getByTestId("view-probe")).toHaveAttribute("data-view", "chat");
    expect(screen.getByTestId("url-params")).toHaveTextContent("view=chat");
  });

  it("flips to an empty Terminal view when a terminal-first session has no terminal resource", () => {
    // The terminal-first pill is still a useful navigation affordance when a
    // stopped/killed session has no resource rows. `setView("terminal")`
    // must persist an open-but-empty terminal view instead of refusing to
    // switch because there is no first terminal key.
    mockConversations([
      {
        id: "conv_native_empty",
        permission_level: null,
        labels: { "omnigent.ui": "terminal" },
      },
    ]);
    useTerminalsMock.mockReturnValue({
      terminals: [],
      isLoading: false,
      error: null,
    });

    renderShell("/c/conv_native_empty");

    const probe = screen.getByTestId("view-probe");
    expect(probe).toHaveAttribute("data-terminals-available", "false");
    expect(probe).toHaveAttribute("data-view", "chat");

    const terminalToggle = screen.getByTestId("view-mode-terminal");
    expect(terminalToggle).toBeEnabled();
    fireEvent.click(terminalToggle);

    expect(screen.getByTestId("view-probe")).toHaveAttribute("data-view", "terminal");
    expect(screen.queryByTestId("terminals-panel")).toBeNull();
  });

  it("stays in Terminal when an open agent terminal loses its runner", () => {
    // A runner stop / disconnect empties the terminal list. Keep the user's
    // selected view so its stopped-harness state can explain what happened and
    // offer the resume action instead of unexpectedly switching back to Chat.
    mockConversations([
      { id: "conv_native", permission_level: null, labels: { "omnigent.ui": "terminal" } },
    ]);
    useTerminalsMock.mockReturnValue({
      terminals: [{ id: "terminal_claude_main", name: "claude", session: "main", running: true }],
      isLoading: false,
      error: null,
    });

    // Stable QueryClient + fresh element per render so the rerender reads the
    // updated mock (React bails on an identical element reference).
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const makeTree = () => sessionShellTree(qc, "/c/conv_native");
    const { rerender } = render(makeTree());

    // Open the terminal view (a terminal is present).
    fireEvent.click(screen.getByRole("button", { name: "Terminal" }));
    expect(screen.getByTestId("view-probe")).toHaveAttribute("data-view", "terminal");

    // The runner stops: the terminal list empties out from under the open view.
    useTerminalsMock.mockReturnValue({ terminals: [], isLoading: false, error: null });
    rerender(makeTree());

    expect(screen.getByTestId("view-probe")).toHaveAttribute("data-view", "terminal");
  });

  it("stays in terminal view while the terminal is relaunching", () => {
    // A relaunch (terminalPending) also empties the list briefly, but the
    // terminal is coming right back — the startingUp guard must hold the
    // terminal view so a wake doesn't flip chat/terminal back and forth.
    mockConversations([
      { id: "conv_native", permission_level: null, labels: { "omnigent.ui": "terminal" } },
    ]);
    // terminalPending + a non-failed status makes terminalStartingUp true once
    // the list empties (see the startup-spinner tests above).
    runnerHealthState.runnerOnline = true;
    useChatStore.setState({ terminalPending: true, sessionStatus: "running" });
    useTerminalsMock.mockReturnValue({
      terminals: [{ id: "terminal_claude_main", name: "claude", session: "main", running: true }],
      isLoading: false,
      error: null,
    });

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const makeTree = () => sessionShellTree(qc, "/c/conv_native");
    const { rerender } = render(makeTree());

    fireEvent.click(screen.getByRole("button", { name: "Terminal" }));
    expect(screen.getByTestId("view-probe")).toHaveAttribute("data-view", "terminal");

    // Terminal drops but is relaunching (startingUp) — must NOT fall back.
    useTerminalsMock.mockReturnValue({ terminals: [], isLoading: false, error: null });
    rerender(makeTree());

    const probe = screen.getByTestId("view-probe");
    expect(probe).toHaveAttribute("data-terminal-starting-up", "true");
    expect(probe).toHaveAttribute("data-view", "terminal");
  });

  it("restores the terminal view when re-entering a native session within the same tab", () => {
    // Bug: switching to another chat and back used to drop the user
    // out of terminal view because the conversation-switch effect reset
    // panelInitialKey to null. The toggle position now persists per
    // conversation in sessionStorage, so re-entering restores it.
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([
      {
        id: "conv_native",
        permission_level: null,
        labels: { "omnigent.ui": "terminal" },
      },
      { id: "conv_other", permission_level: null, labels: {} },
    ]);
    useTerminalsMock.mockReturnValue({
      terminals: [{ id: "terminal_claude_main", name: "claude", session: "main", running: true }],
      isLoading: false,
      error: null,
    });

    const { unmount } = renderShell("/c/conv_native");

    // Opt into terminal view.
    fireEvent.click(screen.getByRole("button", { name: "Terminal" }));
    expect(screen.getByTestId("view-probe")).toHaveAttribute("data-view", "terminal");

    // Leave to a different (non-terminal-first) conversation and come back.
    unmount();
    renderShell("/c/conv_other");
    expect(screen.getByTestId("view-probe")).toHaveAttribute("data-view", "chat");
    cleanup();
    renderShell("/c/conv_native");

    // The native session should land back on terminal view, not chat.
    expect(screen.getByTestId("view-probe")).toHaveAttribute("data-view", "terminal");
    expect(screen.getByRole("button", { name: "Terminal" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
  });

  it("does not restore terminal view in a fresh tab (sessionStorage scope)", () => {
    // First-time visitors still land in chat view when no Appearance override
    // exists. Per-chat persistence remains scoped to sessionStorage.
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([
      {
        id: "conv_native",
        permission_level: null,
        labels: { "omnigent.ui": "terminal" },
      },
    ]);
    useTerminalsMock.mockReturnValue({
      terminals: [{ id: "terminal_claude_main", name: "claude", session: "main", running: true }],
      isLoading: false,
      error: null,
    });

    renderShell("/c/conv_native");
    expect(screen.getByTestId("view-probe")).toHaveAttribute("data-view", "chat");
    expect(screen.getByRole("button", { name: "Chat" })).toHaveAttribute("aria-pressed", "true");
  });

  it("opens terminal-first transcripts in Terminal when configured", () => {
    localStorage.setItem("omnigent:default-transcript-view", "terminal");
    mockConversations([
      {
        id: "conv_native",
        permission_level: null,
        labels: { "omnigent.ui": "terminal" },
      },
    ]);
    useTerminalsMock.mockReturnValue({
      terminals: [{ id: "terminal_claude_main", name: "claude", session: "main", running: true }],
      isLoading: false,
      error: null,
    });

    renderShell("/c/conv_native");

    expect(screen.getByTestId("view-probe")).toHaveAttribute("data-view", "terminal");
  });

  it("remembers an explicit Chat choice over the Terminal default", () => {
    localStorage.setItem("omnigent:default-transcript-view", "terminal");
    mockConversations([
      {
        id: "conv_native",
        permission_level: null,
        labels: { "omnigent.ui": "terminal" },
      },
    ]);
    useTerminalsMock.mockReturnValue({
      terminals: [{ id: "terminal_claude_main", name: "claude", session: "main", running: true }],
      isLoading: false,
      error: null,
    });

    const { unmount } = renderShell("/c/conv_native");
    expect(screen.getByTestId("view-probe")).toHaveAttribute("data-view", "terminal");
    fireEvent.click(screen.getByRole("button", { name: "Chat" }));
    expect(screen.getByTestId("view-probe")).toHaveAttribute("data-view", "chat");

    unmount();
    renderShell("/c/conv_native");
    expect(screen.getByTestId("view-probe")).toHaveAttribute("data-view", "chat");
  });

  it("does not apply the Terminal default to regular chat sessions", () => {
    localStorage.setItem("omnigent:default-transcript-view", "terminal");
    mockConversations([{ id: "conv_regular", permission_level: null, labels: {} }]);

    renderShell("/c/conv_regular");

    expect(screen.getByTestId("view-probe")).toHaveAttribute("data-view", "chat");
  });
});

describe("Right-rail terminals card", () => {
  it("is hidden in terminal-first sessions (claude-native)", () => {
    // The terminals card is removed in claude-native sessions — the
    // inline Chat/Terminal pill in ConnectionIndicator is the single
    // entry point into the terminal view, which renders inline in main
    // (not as a drawer).
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([
      {
        id: "conv_native",
        permission_level: null,
        labels: { "omnigent.ui": "terminal" },
      },
    ]);
    useTerminalsMock.mockReturnValue({
      terminals: [{ id: "terminal_claude_main", name: "claude", session: "main", running: true }],
      isLoading: false,
      error: null,
    });

    renderShell("/c/conv_native");
    expect(screen.queryByTestId("inline-terminals-section")).toBeNull();
    // The TerminalsPanel drawer is never mounted for terminal-first
    // sessions — terminal rendering lives inline inside main.
    expect(screen.queryByTestId("terminals-panel")).toBeNull();

    // The context-backed toggle still flips view state; main stays
    // mounted (no md:hidden) so it can host the inline terminal.
    fireEvent.click(screen.getByRole("button", { name: "Terminal" }));
    expect(screen.getByTestId("view-probe")).toHaveAttribute("data-view", "terminal");
    expect(screen.queryByTestId("terminals-panel")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Chat" }));
    expect(screen.getByTestId("view-probe")).toHaveAttribute("data-view", "chat");
  });

  it("opening a file in a terminal-first session keeps the view in Terminal", () => {
    // Regression: openFileViewer used to call setPanelInitialKey(null)
    // unconditionally to "close the terminal panel" — but in terminal-
    // first sessions there is no terminal drawer, and panelInitialKey
    // doubles as the view flag. Resetting it silently flipped the
    // connection pill from Terminal back to Chat when the user clicked
    // a file in the rail.
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([
      {
        id: "conv_native",
        permission_level: null,
        labels: { "omnigent.ui": "terminal" },
      },
    ]);
    useTerminalsMock.mockReturnValue({
      terminals: [{ id: "terminal_claude_main", name: "claude", session: "main", running: true }],
      isLoading: false,
      error: null,
    });

    renderShell("/c/conv_native");

    // Opt into Terminal view.
    fireEvent.click(screen.getByRole("button", { name: "Terminal" }));
    expect(screen.getByTestId("view-probe")).toHaveAttribute("data-view", "terminal");

    // Surface the rail's Files panel (Agents is the default tab now).
    fireEvent.mouseDown(screen.getByRole("tab", { name: /^Files$/i }));
    // Click a file — the file-viewer mock fires onFileSelect via this button.
    fireEvent.click(screen.getByRole("button", { name: /files: select README\.md/i }));

    // View must still be Terminal.
    expect(screen.getByTestId("view-probe")).toHaveAttribute("data-view", "terminal");
  });
});

describe("Chat-mode terminal panel layout", () => {
  it("hosts an open shell as a rail tab (not the full-width push panel) and keeps chat visible", () => {
    // A shell opens as a tab inside the workspace rail — its xterm surfaces in
    // the rail's content slot, the full-width push panel stays closed, and chat
    // is not hidden. Seed a restored (open + selected) shell tab so it's live on
    // load (creation itself is covered in WorkspacePanel's "+" menu tests).
    writeSessionWorkspaceState("conv_abc", {
      open: true,
      openTerminals: ["terminal:terminal_main"],
      selectedTerminalKey: "terminal:terminal_main",
    });
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_abc", permission_level: null }]);
    useTerminalsMock.mockReturnValue({
      terminals: [{ id: "terminal_main", name: "main", session: "main", running: true }],
      isLoading: false,
      error: null,
    });

    renderShell("/c/conv_abc");

    // The shell tab's xterm is mounted in the rail...
    expect(screen.getByTestId("terminal-view-stub")).toHaveTextContent("terminal_main");
    // ...while the push panel stays closed and chat stays visible. The
    // md:hidden gate lives on the chat+workspace group (main's parent).
    const chatGroup = () => screen.getByRole("main").parentElement as HTMLElement;
    expect(screen.getByTestId("terminals-panel")).toHaveAttribute("data-state", "closed");
    expect(chatGroup().className.split(" ")).not.toContain("md:hidden");
  });

  it("confirms before closing a shell tab, then kills the terminal", async () => {
    // Closing a tab kills the underlying terminal (destructive), so the "x"
    // opens a confirm modal first; confirming issues the delete (which the SSE
    // `resource.deleted` + cache prune turn into the tab disappearing). Closing
    // is edit-gated, so this owner-level session shows the "x".
    writeSessionWorkspaceState("conv_abc", {
      open: true,
      selectedTerminalKey: "terminal:terminal_main",
    });
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_abc", permission_level: 4 }]);
    useTerminalsMock.mockReturnValue({
      terminals: [{ id: "terminal_main", name: "main", session: "u-1", running: true }],
      isLoading: false,
      error: null,
    });

    renderShell("/c/conv_abc");

    // The shell tab (from the list) and its xterm are present.
    expect(screen.getByTestId("terminal-view-stub")).toHaveTextContent("terminal_main");

    // Clicking the tab's "x" does NOT kill immediately — it asks first.
    fireEvent.click(screen.getByRole("button", { name: "Close main · u-1" }));
    expect(await screen.findByRole("dialog")).toHaveTextContent("Close shell?");
    expect(deleteTerminalMutate).not.toHaveBeenCalled();

    // Confirming kills the terminal by its resource id.
    fireEvent.click(screen.getByRole("button", { name: "Close shell" }));
    expect(deleteTerminalMutate).toHaveBeenCalledWith("terminal_main");
  });

  /** An owner's session with one shell tab, selected, as the close cases below need. */
  const renderOneShellTab = () => {
    writeSessionWorkspaceState("conv_abc", {
      open: true,
      selectedTerminalKey: "terminal:terminal_main",
    });
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_abc", permission_level: 4 }]);
    useTerminalsMock.mockReturnValue({
      terminals: [{ id: "terminal_main", name: "main", session: "u-1", running: true }],
      isLoading: false,
      error: null,
    });
    renderShell("/c/conv_abc");
  };

  it("closes a shell tab the runner reads idle without asking", async () => {
    shellRunner.reading = { state: "idle" };
    renderOneShellTab();
    fireEvent.click(screen.getByRole("button", { name: "Close main · u-1" }));
    await waitFor(() => expect(deleteTerminalMutate).toHaveBeenCalledWith("terminal_main"));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(shellRunner.asked).toEqual(["terminal_main"]);
  });

  it("asks before closing a busy shell tab, naming its job", async () => {
    shellRunner.reading = { state: "busy", foreground: "vim", background_jobs: 0 };
    renderOneShellTab();
    fireEvent.click(screen.getByRole("button", { name: "Close main · u-1" }));
    expect(await screen.findByRole("dialog")).toHaveTextContent("vim is running in main · u-1");
    expect(deleteTerminalMutate).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Close shell" }));
    expect(deleteTerminalMutate).toHaveBeenCalledWith("terminal_main");
  });

  it("closes both shell tabs when the second is closed while the first is still checking", async () => {
    let answer = () => {};
    shellRunner.held = new Promise((resolve) => {
      answer = resolve;
    });
    shellRunner.reading = { state: "idle" };
    writeSessionWorkspaceState("conv_abc", { open: true, selectedTerminalKey: "terminal:t_one" });
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_abc", permission_level: 4 }]);
    useTerminalsMock.mockReturnValue({
      terminals: [
        { id: "t_one", name: "one", session: "u-1", running: true },
        { id: "t_two", name: "two", session: "u-2", running: true },
      ],
      isLoading: false,
      error: null,
    });
    renderShell("/c/conv_abc");
    fireEvent.click(screen.getByRole("button", { name: "Close one · u-1" }));
    fireEvent.click(screen.getByRole("button", { name: "Close two · u-2" }));
    act(() => answer());
    await waitFor(() => expect(deleteTerminalMutate).toHaveBeenCalledTimes(2));
    expect(deleteTerminalMutate).toHaveBeenCalledWith("t_one");
    expect(deleteTerminalMutate).toHaveBeenCalledWith("t_two");
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("does not kill the terminal when the close confirmation is cancelled", async () => {
    writeSessionWorkspaceState("conv_abc", {
      open: true,
      selectedTerminalKey: "terminal:terminal_main",
    });
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_abc", permission_level: 4 }]);
    useTerminalsMock.mockReturnValue({
      terminals: [{ id: "terminal_main", name: "main", session: "u-1", running: true }],
      isLoading: false,
      error: null,
    });

    renderShell("/c/conv_abc");

    fireEvent.click(screen.getByRole("button", { name: "Close main · u-1" }));
    fireEvent.click(await screen.findByRole("button", { name: "Cancel" }));

    // No delete, and the shell's xterm is still mounted.
    expect(deleteTerminalMutate).not.toHaveBeenCalled();
    expect(screen.getByTestId("terminal-view-stub")).toHaveTextContent("terminal_main");
  });

  it("confirms a bulk shell close once and moves the selection to the kept shell", async () => {
    writeSessionWorkspaceState("conv_abc", {
      open: true,
      selectedTerminalKey: "terminal:terminal_a",
    });
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_abc", permission_level: 4 }]);
    useTerminalsMock.mockReturnValue({
      terminals: [
        { id: "terminal_a", name: "a", session: "u-1", running: true },
        { id: "terminal_b", name: "b", session: "u-1", running: true },
        { id: "terminal_c", name: "c", session: "u-1", running: true },
      ],
      isLoading: false,
      error: null,
    });

    renderShell("/c/conv_abc");

    const closeOthersOf = async (label: string) => {
      fireEvent.contextMenu(screen.getByTitle(label));
      fireEvent.click(await screen.findByRole("menuitem", { name: "Close other tabs" }));
    };
    // Cancelling the single confirmation kills nothing.
    await closeOthersOf("c · u-1");
    expect(await screen.findByRole("dialog")).toHaveTextContent("Close 2 shells?");
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(deleteTerminalMutate).not.toHaveBeenCalled();

    // One kill fails; the other shell's kill still goes ahead, and its shell leaves the list.
    deleteTerminalMutate.mockImplementation((id: string) => {
      if (id === "terminal_a") return Promise.reject(new Error("runner offline"));
      useTerminalsMock.mockReturnValue({
        terminals: [
          { id: "terminal_a", name: "a", session: "u-1", running: true },
          { id: "terminal_c", name: "c", session: "u-1", running: true },
        ],
        isLoading: false,
        error: null,
      });
      return Promise.resolve();
    });
    await closeOthersOf("c · u-1");
    fireEvent.click(await screen.findByRole("button", { name: "Close shells" }));
    expect(deleteTerminalMutate.mock.calls).toEqual([["terminal_a"], ["terminal_b"]]);
    await waitFor(() =>
      expect(screen.getByTestId("terminal-view-stub")).toHaveTextContent("terminal_c"),
    );
    // The killed shell's tab goes; the failed shell's tab stays.
    expect(screen.queryByTitle("b · u-1")).toBeNull();
    expect(screen.getByTitle("a · u-1")).toBeInTheDocument();
  });

  it("hides the shell close affordance from a read-only viewer", () => {
    // Killing a shell is server-gated on edit access, so a read-only viewer
    // gets no close "x" — otherwise the click would confirm, DELETE, and 403.
    writeSessionWorkspaceState("conv_abc", {
      open: true,
      selectedTerminalKey: "terminal:terminal_main",
    });
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_abc", permission_level: 1 }]);
    useTerminalsMock.mockReturnValue({
      terminals: [{ id: "terminal_main", name: "main", session: "u-1", running: true }],
      isLoading: false,
      error: null,
    });

    renderShell("/c/conv_abc");

    // The tab and its xterm are present, but the close control is not.
    expect(screen.getByTestId("terminal-view-stub")).toHaveTextContent("terminal_main");
    expect(screen.queryByRole("button", { name: "Close main · u-1" })).toBeNull();
  });

  it("selects a shell tab as active when the user clicks it", () => {
    // Opening a shell tab (clicking it) makes it the active tab — its xterm
    // surfaces in the rail's content slot. Two shells, none selected on load.
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_click", permission_level: null }]);
    useTerminalsMock.mockReturnValue({
      terminals: [
        { id: "terminal_a", name: "a", session: "s1", running: true },
        { id: "terminal_b", name: "b", session: "s2", running: true },
      ],
      isLoading: false,
      error: null,
    });

    renderShell("/c/conv_click");

    // No shell selected yet → its xterm isn't mounted.
    expect(screen.queryByTestId("terminal-view-stub")).toBeNull();
    // Click the second tab's body (title = "name · session") → it activates.
    fireEvent.click(screen.getByTitle("b · s2"));
    expect(screen.getByTestId("terminal-view-stub")).toHaveTextContent("terminal_b");
  });

  it("greys every shell a bulk close is killing", async () => {
    writeSessionWorkspaceState("conv_abc", {
      open: true,
      selectedTerminalKey: "terminal:terminal_c",
    });
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_abc", permission_level: 4 }]);
    useTerminalsMock.mockReturnValue({
      terminals: [
        { id: "terminal_a", name: "a", session: "u-1", running: true },
        { id: "terminal_b", name: "b", session: "u-1", running: true },
        { id: "terminal_c", name: "c", session: "u-1", running: true },
      ],
      isLoading: false,
      error: null,
    });
    const kills: Record<string, () => void> = {};
    deleteTerminalMutate.mockImplementation(
      (id: string) =>
        new Promise<void>((resolve) => {
          kills[id] = resolve;
        }),
    );
    renderShell("/c/conv_abc");

    fireEvent.contextMenu(screen.getByTitle("c · u-1"));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Close other tabs" }));
    fireEvent.click(await screen.findByRole("button", { name: "Close shells" }));

    // Both kills are in flight, so both tabs read as closing and take no second close.
    for (const label of ["a · u-1", "b · u-1"]) {
      expect(screen.getByTitle(label)).toHaveAttribute("aria-busy", "true");
      expect(screen.getByTitle(label)).toHaveClass("opacity-50", "pointer-events-none");
    }
    expect(screen.getByTitle("c · u-1")).toHaveAttribute("aria-busy", "false");
    await act(async () => kills.terminal_a());
    expect(screen.getByTitle("a · u-1")).toHaveAttribute("aria-busy", "false");
    expect(screen.getByTitle("b · u-1")).toHaveAttribute("aria-busy", "true");
  });

  it("greys out and freezes a shell tab while its close (kill) is in flight", () => {
    // Between confirming a close and the tab disappearing there's a DELETE
    // round-trip; the tab being killed is dimmed + non-interactive so the wait
    // reads as "closing". Driven off the delete mutation's pending state.
    useDeleteTerminalMock.mockReturnValue({
      mutate: vi.fn(),
      isPending: true,
      variables: "terminal_main",
      isError: false,
    } as unknown as ReturnType<typeof useDeleteTerminal>);
    writeSessionWorkspaceState("conv_abc", {
      open: true,
      selectedTerminalKey: "terminal:terminal_main",
    });
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_abc", permission_level: null }]);
    useTerminalsMock.mockReturnValue({
      terminals: [{ id: "terminal_main", name: "main", session: "u-1", running: true }],
      isLoading: false,
      error: null,
    });

    renderShell("/c/conv_abc");

    const tab = screen.getByTitle("main · u-1");
    expect(tab).toHaveAttribute("aria-busy", "true");
    expect(tab).toHaveClass("opacity-50", "pointer-events-none");
  });
});

describe("Workspace rail maximize", () => {
  it("toggles the rail between docked and full-screen, collapsing the sidebar on maximize", async () => {
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_abc", permission_level: null }]);
    useTerminalsMock.mockReturnValue({
      terminals: [{ id: "terminal_main", name: "main", session: "s1", running: true }],
      isLoading: false,
      error: null,
    });

    renderShell("/c/conv_abc");

    const rail = () => screen.getByRole("complementary", { name: "Workspace" });
    // Open the sidebar first (jsdom defaults it closed) so we can prove maximize
    // collapses it. Docked baseline: fixed-width flex child, no cover classes.
    fireEvent.click(screen.getByRole("button", { name: /open sidebar/i }));
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "true");
    expect(rail().className).toContain("md:shrink-0");
    expect(rail().className).not.toContain("md:absolute");
    expect(screen.getByRole("main")).toHaveAttribute("data-flyout-boundary");
    expect(screen.getByRole("main")).not.toContainElement(rail());
    fireEvent.click(screen.getByRole("button", { name: "files: select README.md" }));

    // Maximize → the rail breaks out to cover the content region, and the left
    // sidebar collapses so the maximized rail owns the full content width.
    fireEvent.click(screen.getByRole("button", { name: "Full screen" }));
    expect(rail().className).toContain("md:absolute");
    expect(rail().className).toContain("md:inset-0");
    // Still keeps the docked flush/bordered styling — only the width changes.
    expect(rail().className).toContain("md:border-l");
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "false");

    fireEvent.click(screen.getByTitle("main · s1"));
    expect(await screen.findByTestId("terminal-view-stub")).toHaveTextContent("terminal_main");
    expect(rail()).toHaveClass("md:absolute");
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "false");
    expect(screen.getByTestId("url-params")).toHaveTextContent(/^$/);

    fireEvent.mouseDown(screen.getByRole("tab", { name: "Files" }));
    expect(screen.getByTestId("files-panel")).toBeInTheDocument();
    expect(rail()).toHaveClass("md:absolute");
    fireEvent.click(screen.getByRole("button", { name: "files: select README.md" }));
    fireEvent.mouseDown(screen.getByRole("tab", { name: /Changes/i }));
    expect(screen.getByTestId("files-panel")).toHaveAttribute("data-flat-view", "true");
    expect(rail()).toHaveClass("md:absolute");
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "false");

    // Minimize → back to the docked flex child, and the sidebar is restored to
    // its pre-maximize state (it was open, so it reopens).
    fireEvent.click(screen.getByRole("button", { name: "Exit full screen" }));
    expect(rail().className).toContain("md:shrink-0");
    expect(rail().className).not.toContain("md:absolute");
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "true");
  });

  it("reflects the docked sidebar state and width on the app shell", () => {
    // The maximized rail's traffic-light clearance (index.css) must drop when
    // the sidebar is reopened over it — the sidebar then covers the window
    // corner, so there are no lights to clear. That CSS keys off
    // `data-sidebar-open` on the app shell, so the attribute has to track the
    // docked open state (absent when closed, "true" when open).
    mockConversations([{ id: "conv_abc", permission_level: null }]);
    renderShell("/c/conv_abc");

    const shell = document.querySelector(".app-shell");
    expect(shell).not.toBeNull();
    // Collapsed going in (jsdom default): the attribute is absent, so
    // `:not([data-sidebar-open])` matches and the clearance still applies.
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "false");
    expect(shell?.hasAttribute("data-sidebar-open")).toBe(false);
    expect((shell as HTMLElement).style.getPropertyValue("--app-sidebar-width")).toBe("0px");

    // Reopen the sidebar: the attribute appears, dropping the clearance, and
    // the background reservation expands to the live sidebar width.
    fireEvent.click(screen.getByRole("button", { name: /open sidebar/i }));
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "true");
    expect(shell).toHaveAttribute("data-sidebar-open", "true");
    expect((shell as HTMLElement).style.getPropertyValue("--app-sidebar-width")).toBe("320px");
  });

  it.each([
    ["desktop", "/settings", true],
    ["desktop", "/settings/import", true],
    ["mobile", "/settings", true],
    ["mobile", "/settings/import", false],
    ["mobile", "/settings/harnesses/codex", false],
  ] as const)("opens the appropriate settings surface on %s at %s", (viewport, path, open) => {
    const baseMatchMedia = window.matchMedia;
    const matchMedia = vi.spyOn(window, "matchMedia").mockImplementation((query: string) => ({
      ...baseMatchMedia(query),
      matches: query === "(min-width: 1181px)" ? viewport === "desktop" : false,
    }));
    onTestFinished(() => matchMedia.mockRestore());
    mockConversations([]);
    renderShell(path);

    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", String(open));
  });

  it("refuses to collapse the sidebar while on /settings", () => {
    // The hotkey (⌘⌥[) and command palette reach the toggle without going
    // through the title-bar button, so the guard has to live in the handler, not
    // just in what's rendered. Opening stays allowed; only collapsing is
    // refused, because collapsing is what removes the exit.
    mockConversations([]);
    renderShell("/settings");

    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "true");
    fireEvent.keyDown(document, { code: "BracketLeft", ctrlKey: true, altKey: true });
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "true");
  });

  it("dismisses a peeking sidebar once the pointer moves elsewhere", async () => {
    // The card closes itself on its own pointerleave, which only covers a peek
    // armed from INSIDE it. Armed from the title-bar trigger (outside), a pointer
    // that never crosses the card leaves it with no pointerenter and therefore no
    // pointerleave, so the card used to sit open indefinitely.
    vi.useFakeTimers();
    mockConversations([{ id: "conv_abc", permission_level: null }]);
    renderShell("/c/conv_abc");

    fireEvent.pointerEnter(screen.getByRole("button", { name: /open sidebar/i }));
    await act(() => vi.advanceTimersByTimeAsync(400));
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-peek", "true");

    // Continued movement outside the card must not restart the dismissal timer.
    const outside = screen.getByTestId("url-params");
    fireEvent.pointerMove(outside);
    await act(() => vi.advanceTimersByTimeAsync(199));
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-peek", "true");
    fireEvent.pointerMove(outside);
    await act(() => vi.advanceTimersByTimeAsync(1));
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-peek", "false");
  });

  it("keeps peeking while the pointer is over the card itself", async () => {
    // The other half: dismissal must not be so eager that moving onto the card —
    // the entire point of peeking — closes it.
    mockConversations([{ id: "conv_abc", permission_level: null }]);
    renderShell("/c/conv_abc");

    fireEvent.pointerEnter(screen.getByRole("button", { name: /open sidebar/i }));
    await waitFor(() => expect(screen.getByTestId("sidebar")).toHaveAttribute("data-peek", "true"));

    fireEvent.pointerMove(screen.getByTestId("sidebar"));
    await new Promise((resolve) => {
      // Past the 200ms dismiss grace, so "still peeking" is a real result.
      setTimeout(resolve, 350);
    });
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-peek", "true");
  });

  it("keeps peeking while the pointer rests on the header toggle that armed it", async () => {
    // During the card's click-through entry window the pointer still hit-tests
    // to the chat-header toggle beneath it, so a wobble there must count as
    // "inside the peek surface" — not arm the outside-dismiss timer.
    mockConversations([{ id: "conv_abc", permission_level: null }]);
    renderShell("/c/conv_abc");

    const toggle = screen.getByRole("button", { name: /open sidebar/i });
    fireEvent.pointerEnter(toggle);
    await waitFor(() => expect(screen.getByTestId("sidebar")).toHaveAttribute("data-peek", "true"));

    fireEvent.pointerMove(toggle);
    await new Promise((resolve) => {
      // Past the 200ms dismiss grace, so "still peeking" is a real result.
      setTimeout(resolve, 350);
    });
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-peek", "true");
  });

  it("keeps the sidebar pinned open for the whole /settings visit", () => {
    // Repeated toggles all resolve to open while on the page: collapsing is what
    // removes the only exit, so the guard refuses that direction throughout.
    mockConversations([]);
    renderShell("/settings");

    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "true");
    fireEvent.keyDown(document, { code: "BracketLeft", ctrlKey: true, altKey: true });
    fireEvent.keyDown(document, { code: "BracketLeft", ctrlKey: true, altKey: true });
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "true");
  });

  it("restores a collapsed sidebar after leaving /settings", () => {
    // A collapsed sidebar is a preference, and a trip to settings shouldn't
    // silently undo it. The pin is only needed WHILE on the page — on the way out
    // the title-bar toggle is back and Back is no longer the only exit — so
    // restoring here cannot reintroduce the trap.
    mockConversations([{ id: "conv_abc", permission_level: null }]);
    renderShell("/c/conv_abc");

    // Collapsed going in (jsdom default).
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "false");

    // Into settings: pinned open despite the collapsed preference.
    fireEvent.click(screen.getByTestId("nav-settings"));
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "true");

    // Back out: the collapsed state the user chose is restored.
    fireEvent.click(screen.getByTestId("nav-home"));
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "false");
  });

  it("restores an open sidebar after leaving /settings", () => {
    // The mirror case: someone who had it open keeps it open, so the restore is
    // genuinely "put it back", not "always collapse".
    mockConversations([{ id: "conv_abc", permission_level: null }]);
    renderShell("/c/conv_abc");

    fireEvent.keyDown(document, { code: "BracketLeft", ctrlKey: true, altKey: true });
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "true");

    fireEvent.click(screen.getByTestId("nav-settings"));
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "true");
    fireEvent.click(screen.getByTestId("nav-home"));
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "true");
  });

  it("keeps the sidebar collapsed after exiting full screen if it was collapsed before", () => {
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_abc", permission_level: null }]);

    renderShell("/c/conv_abc");

    // Sidebar starts collapsed (jsdom default). Maximize then exit — it must
    // stay collapsed, not spuriously reopen.
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "false");
    fireEvent.click(screen.getByRole("button", { name: "Full screen" }));
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "false");
    fireEvent.click(screen.getByRole("button", { name: "Exit full screen" }));
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "false");
  });

  it("restores the collapsed sidebar when a session switch un-maximizes the rail", () => {
    // Maximizing collapses the sidebar; the toggle handler restores it on exit,
    // but a session switch un-maximizes directly (setRightPanelMaximized(false))
    // — it must restore the sidebar too, or the user's open sidebar is silently
    // lost. Same AppShell mount, only the :conversationId route param changes,
    // so we build a tree with SessionNavButton (renderShell has none).
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([
      { id: "conv_abc", permission_level: null },
      { id: "conv_xyz", permission_level: null },
    ]);

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(sessionShellTree(qc, "/c/conv_abc", <SessionNavButton to="/c/conv_xyz" />));

    // Open the sidebar, then maximize → sidebar collapses (state stashed).
    fireEvent.click(screen.getByRole("button", { name: /open sidebar/i }));
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "true");
    fireEvent.click(screen.getByRole("button", { name: "Full screen" }));
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "false");

    // Switch conversation — the rail un-maximizes AND the sidebar is restored.
    fireEvent.click(screen.getByTestId("nav-session"));
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "true");
    // Back to docked (a fresh session starts docked).
    expect(screen.getByRole("complementary", { name: "Workspace" }).className).not.toContain(
      "md:absolute",
    );
  });
});

/** Pins intended behavior: opening a space or going full screen never changes the sidebar. */
describe("space full screen contract", () => {
  const BOARD = spaceFixture({ id: "board", name: "Board" });
  const SPACES_ON = serverInfo({ features: { spaces: true } });
  // The tabs sidebar's own toolbar, whose Full screen button calls the shell's toggle directly.
  const TABS_SIDEBAR_SPACES_ON = serverInfo({
    features: { spaces: true, workspace_sidebar_v2: true },
  });

  // Its first import takes seconds, which would count against one test's time limit.
  beforeAll(() => import("./workspaceTabs/WorkspaceTabsHost"));
  beforeEach(() => {
    mockConversations([{ id: "conv_abc", permission_level: null }]);
    vi.mocked(getSessionSpaces).mockResolvedValue([BOARD]);
    vi.mocked(getSpaceShelf).mockResolvedValue({ pinned: [], hasOwned: true });
    vi.mocked(listSpaces).mockResolvedValue([BOARD]);
  });
  afterEach(() => {
    resetSpaceRailRequests();
    resetSpaceTabOrders();
    vi.mocked(getSessionSpaces).mockReset();
  });

  /** Opens the space from inside the app, as the space link page does for an in-app open. */
  function OpenSpace({ state }: { state?: unknown }) {
    const navigate = useNavigate();
    return (
      <button type="button" onClick={() => navigate("/c/conv_abc?space=board", { state })}>
        open space
      </button>
    );
  }

  function renderSession(entry: string, content: ReactNode = null, info: ServerInfo = SPACES_ON) {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <CapabilitiesProvider info={info}>
        {shellTree(
          qc,
          entry,
          <Route
            path="c/:conversationId"
            element={
              <>
                {content}
                <LocationDisplay />
              </>
            }
          />,
        )}
      </CapabilitiesProvider>,
    );
  }

  const rail = () => screen.getByRole("complementary", { name: "Workspace" });
  const sidebar = () => screen.getByTestId("sidebar");
  async function expectSpaceFullScreen() {
    await waitFor(() => expect(rail()).toHaveClass("md:absolute"));
    expect(within(rail()).getByText("shows Board")).toBeInTheDocument();
  }

  it.each([
    { panel: "the classic side panel", info: SPACES_ON, open: true },
    { panel: "the classic side panel", info: SPACES_ON, open: false },
    { panel: "the tabs sidebar", info: TABS_SIDEBAR_SPACES_ON, open: true },
    { panel: "the tabs sidebar", info: TABS_SIDEBAR_SPACES_ON, open: false },
  ])(
    "leaves the sidebar as it was for a space opened from inside Omnigent in $panel, with the sidebar open: $open",
    async ({ info, open }) => {
      renderSession("/c/conv_abc", <OpenSpace state={IN_APP_SPACE_OPEN} />, info);
      if (open) fireEvent.click(screen.getByRole("button", { name: /open sidebar/i }));
      expect(sidebar()).toHaveAttribute("data-open", String(open));

      fireEvent.click(screen.getByRole("button", { name: "open space" }));
      // The tabs sidebar renders no Workspace region until its lazy host loads.
      await act(() => vi.dynamicImportSettled());

      await expectSpaceFullScreen();
      expect(sidebar()).toHaveAttribute("data-open", String(open));
      // Open session leaves full screen for the session, and the sidebar stays as it is.
      fireEvent.click(within(rail()).getByRole("button", { name: "Open session" }));
      await waitFor(() => expect(rail()).not.toHaveClass("md:absolute"));
      expect(sidebar()).toHaveAttribute("data-open", String(open));
      // The panel's Full screen button enters full screen again, keeping the sidebar as it is.
      fireEvent.click(within(rail()).getByRole("button", { name: "Full screen" }));
      await expectSpaceFullScreen();
      expect(sidebar()).toHaveAttribute("data-open", String(open));
      // And leaves it again, with the sidebar still as it was.
      fireEvent.click(within(rail()).getByRole("button", { name: "Open session" }));
      await waitFor(() => expect(rail()).not.toHaveClass("md:absolute"));
      expect(sidebar()).toHaveAttribute("data-open", String(open));
    },
  );

  it("leaves the sidebar as it was for an in-app navigation that carries no state", async () => {
    // A host's router may drop link state; an in-app entry still has its own key.
    renderSession("/c/conv_abc", <OpenSpace />);
    fireEvent.click(screen.getByRole("button", { name: /open sidebar/i }));

    fireEvent.click(screen.getByRole("button", { name: "open space" }));

    await expectSpaceFullScreen();
    expect(sidebar()).toHaveAttribute("data-open", "true");
  });

  /** What the session page asks: whether a space covers conv_abc, so it leaves it unread. */
  function CoverProbe() {
    const { search } = useLocation();
    const urlSpace = new URLSearchParams(search).get(SPACE_FULL_SCREEN_PARAM);
    const covers = useSpaceRailRequest((state) =>
      spaceCoversConversation(state, "conv_abc", urlSpace),
    );
    return <span data-testid="covers-chat">{String(covers)}</span>;
  }
  const covers = () => screen.getByTestId("covers-chat").textContent;

  it("keeps the session unread from the start of a space link until Open session", async () => {
    // The session's spaces are still loading when the page first shows.
    let listed: (spaces: (typeof BOARD)[]) => void = () => {};
    vi.mocked(getSessionSpaces).mockReturnValue(
      new Promise((resolve) => {
        listed = resolve;
      }),
    );
    renderSession("/c/conv_abc?space=board", <CoverProbe />);
    expect(covers()).toBe("true");

    await act(async () => listed([BOARD]));
    await expectSpaceFullScreen();
    expect(covers()).toBe("true");

    fireEvent.click(within(rail()).getByRole("button", { name: "Open session" }));
    await waitFor(() => expect(covers()).toBe("false"));
  });

  it("reads the session when the space its link names isn't linked there", async () => {
    let listed: (spaces: (typeof BOARD)[]) => void = () => {};
    vi.mocked(getSessionSpaces).mockReturnValue(
      new Promise((resolve) => {
        listed = resolve;
      }),
    );
    renderSession("/c/conv_abc?space=elsewhere", <CoverProbe />);
    expect(covers()).toBe("true");

    await act(async () => listed([BOARD]));
    await waitFor(() => expect(covers()).toBe("false"));
    // Nothing was asked of the rail for it, so no later visit can open it for nothing.
    expect(useSpaceRailRequest.getState().requested).toBeNull();
  });

  it("opens a session whose panel shows the space in that session's own remembered mode", async () => {
    mockConversations([
      { id: "conv_abc", permission_level: null },
      { id: "conv_xyz", permission_level: null },
    ]);
    // conv_xyz's panel was left on the space, docked; conv_abc's space was left full screen.
    writeSessionWorkspaceState("conv_xyz", {
      rightRailTab: "space",
      selectedSpaceKey: "space:board",
    });
    writeSessionWorkspaceState("conv_abc", {
      rightRailTab: "space",
      selectedSpaceKey: "space:board",
    });
    function Switch({ to }: { to: string }) {
      const navigate = useNavigate();
      return (
        <button type="button" onClick={() => navigate(to)}>
          switch to {to}
        </button>
      );
    }
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <CapabilitiesProvider info={SPACES_ON}>
        {shellTree(
          qc,
          "/c/conv_abc",
          <Route
            path="c/:conversationId"
            element={
              <>
                <Switch to="/c/conv_xyz" />
                <Switch to="/c/conv_abc" />
              </>
            }
          />,
        )}
      </CapabilitiesProvider>,
    );
    fireEvent.click(screen.getByRole("button", { name: /open sidebar/i }));
    // conv_abc's space opens docked; the viewer makes it full screen, then docked, then full again.
    expect(rail()).not.toHaveClass("md:absolute");
    fireEvent.click(within(rail()).getByRole("button", { name: "Full screen" }));
    await expectSpaceFullScreen();
    fireEvent.click(within(rail()).getByRole("button", { name: "Open session" }));
    await waitFor(() => expect(rail()).not.toHaveClass("md:absolute"));
    fireEvent.click(within(rail()).getByRole("button", { name: "Full screen" }));
    await expectSpaceFullScreen();

    fireEvent.click(screen.getByRole("button", { name: "switch to /c/conv_xyz" }));
    await waitFor(() => expect(rail()).not.toHaveClass("md:absolute"));
    expect(sidebar()).toHaveAttribute("data-open", "true");

    fireEvent.click(screen.getByRole("button", { name: "switch to /c/conv_abc" }));
    await expectSpaceFullScreen();
    expect(sidebar()).toHaveAttribute("data-open", "true");
  });

  it("runs the phone journey: the header opens the last-shown space, the drawer returns to the chat, and the header reopens it", async () => {
    // A phone viewport: below the md breakpoint, where the header button shows.
    const baseMatchMedia = window.matchMedia;
    const matchMedia = vi.spyOn(window, "matchMedia").mockImplementation((query: string) => ({
      ...baseMatchMedia(query),
      matches: query === `(max-width: ${MOBILE_BREAKPOINT_PX - 0.02}px)`,
    }));
    onTestFinished(() => matchMedia.mockRestore());
    const REPORT = spaceFixture({ id: "report", name: "Report" });
    vi.mocked(getSessionSpaces).mockResolvedValue([BOARD, REPORT]);
    writeSessionWorkspaceState("conv_abc", { selectedSpaceKey: "space:report" });
    renderSession("/c/conv_abc");

    fireEvent.click(await screen.findByRole("button", { name: "Open space Report" }));
    const drawer = screen.getByTestId("space-panel-drawer");
    await waitFor(() => expect(drawer).toHaveAttribute("data-state", "open"));
    expect(within(drawer).getByRole("heading", { name: "Report" })).toBeInTheDocument();
    expect(within(drawer).getByText("shows Report")).toBeInTheDocument();

    fireEvent.click(within(drawer).getByRole("button", { name: "Show chat" }));
    expect(drawer).toHaveAttribute("data-state", "closed");

    fireEvent.click(screen.getByRole("button", { name: "Open space Report" }));
    await waitFor(() => expect(drawer).toHaveAttribute("data-state", "open"));
    expect(within(drawer).getByRole("heading", { name: "Report" })).toBeInTheDocument();
    expect(within(drawer).getByText("shows Report")).toBeInTheDocument();
  });

  it("keeps a session's saved space tab through a failed load of its spaces, then applies its remembered full screen", async () => {
    mockConversations([
      { id: "conv_abc", permission_level: null },
      { id: "conv_xyz", permission_level: null },
    ]);
    writeSessionWorkspaceState("conv_xyz", {
      rightRailTab: "space",
      selectedSpaceKey: "space:board",
      open: true,
    });
    rememberSpaceFullScreenInSession("conv_xyz", "board", true);
    // The real list request runs. conv_xyz's first answer fails; after that the server is back.
    const actual = await vi.importActual<typeof SpaceApiModule>("@/spaces/api/spaceApi");
    vi.mocked(getSessionSpaces).mockImplementation(actual.getSessionSpaces);
    let serverBack = false;
    let failedLoads = 0;
    sessionSpacesFetch.answer = async (url: string) => {
      const answer = (body: unknown, status: number) =>
        new Response(JSON.stringify(body), {
          status,
          headers: { "Content-Type": "application/json" },
        });
      if (!url.includes("/spaces/sessions/conv_xyz")) return answer({ items: [BOARD] }, 200);
      if (serverBack) return answer({ items: [BOARD] }, 200);
      failedLoads += 1;
      return answer({ message: "Spaces are unavailable." }, 500);
    };
    onTestFinished(() => {
      sessionSpacesFetch.answer = null;
    });
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <CapabilitiesProvider info={SPACES_ON}>
        {shellTree(
          qc,
          "/c/conv_abc",
          <Route path="c/:conversationId" element={<SwitchTo to="/c/conv_xyz" />} />,
        )}
      </CapabilitiesProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: "switch to /c/conv_xyz" }));
    await waitFor(() =>
      expect(qc.getQueryState(sessionSpacesKey("conv_xyz"))?.status).toBe("error"),
    );
    expect(failedLoads).toBeGreaterThan(0);
    // The failed load is no evidence the space is gone: the panel keeps the saved tab.
    expect(readSessionWorkspaceState("conv_xyz").rightRailTab).toBe("space");
    expect(rail()).not.toHaveClass("md:absolute");

    serverBack = true;
    await act(async () => {
      await qc.invalidateQueries({ queryKey: sessionSpacesKey("conv_xyz") });
    });
    await expectSpaceFullScreen();
    expect(readSessionWorkspaceState("conv_xyz").rightRailTab).toBe("space");
  });

  describe("opened from a fresh link", () => {
    beforeEach(() => {
      // A desktop window, where the sidebar starts open.
      const baseMatchMedia = window.matchMedia;
      const matchMedia = vi.spyOn(window, "matchMedia").mockImplementation((query: string) => ({
        ...baseMatchMedia(query),
        matches: query === `(min-width: ${MOBILE_BREAKPOINT_PX}px)`,
      }));
      onTestFinished(() => matchMedia.mockRestore());
    });

    it("fills the screen for a page load of the space's URL and leaves the sidebar open", async () => {
      renderSession("/c/conv_abc?space=board");

      await expectSpaceFullScreen();
      expect(sidebar()).toHaveAttribute("data-open", "true");

      // Exiting full screen leaves the sidebar as it is.
      fireEvent.click(within(rail()).getByRole("button", { name: "Open session" }));
      await waitFor(() => expect(rail()).not.toHaveClass("md:absolute"));
      expect(sidebar()).toHaveAttribute("data-open", "true");
    });
  });
});

function mockWideDesktop() {
  const base = window.matchMedia;
  const media = vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
    ...base(query),
    matches: query === "(min-width: 48rem)" || query === "(min-width: 1181px)",
  }));
  onTestFinished(() => media.mockRestore());
}

describe("Sidebar across the md breakpoint", () => {
  // Resizable viewport: matchMedia answers the md queries from `width` and
  // fires change listeners for the queries a resize flips.
  function mockViewportWidth(initialWidth: number) {
    let width = initialWidth;
    const listeners = new Map<string, Set<EventListenerOrEventListenerObject>>();
    const matches = (query: string) => {
      if (query === "(min-width: 48rem)") return width >= 768;
      if (query === "(min-width: 1181px)") return width >= 1181;
      if (query === "(max-width: 1180.98px)") return width < 1181;
      return false;
    };
    const baseMatchMedia = window.matchMedia;
    const matchMedia = vi.spyOn(window, "matchMedia").mockImplementation((query: string) => ({
      ...baseMatchMedia(query),
      matches: matches(query),
      addEventListener: (_type: string, listener: EventListenerOrEventListenerObject) => {
        if (!listeners.has(query)) listeners.set(query, new Set());
        listeners.get(query)?.add(listener);
      },
      removeEventListener: (_type: string, listener: EventListenerOrEventListenerObject) => {
        listeners.get(query)?.delete(listener);
      },
    }));
    onTestFinished(() => matchMedia.mockRestore());
    return (nextWidth: number) =>
      act(() => {
        const before = new Map([...listeners.keys()].map((query) => [query, matches(query)]));
        width = nextWidth;
        for (const [query, queryListeners] of listeners) {
          const event = { matches: matches(query), media: query } as MediaQueryListEvent;
          if (before.get(query) === event.matches) continue;
          for (const listener of queryListeners) {
            if (typeof listener === "function") listener(event);
            else listener.handleEvent(event);
          }
        }
      });
  }

  it("leaves the session without closing a selected file in a responsive-hidden rail", () => {
    const resize = mockViewportWidth(1280);
    let sendCommand: (event: {
      command: string;
      browserViewId: string | null;
      closingQuits: boolean;
    }) => void = () => {};
    vi.stubGlobal("omnigentDesktop", {
      kind: "electron",
      onDesktopCommand: (callback: typeof sendCommand) => {
        sendCommand = callback;
        return () => {};
      },
      setDesktopCommandState: () => {},
    });
    onTestFinished(() => {
      vi.unstubAllGlobals();
      resetDesktopCommandsForTests();
    });
    mockConversations([{ id: "conv_abc", permission_level: null }]);
    renderShell("/c/conv_abc?file=README.md");
    expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute("data-path", "README.md");

    const tools = () => screen.queryByRole("toolbar", { name: "Session tools" });
    resize(768);
    expect(tools()).toBeInTheDocument();
    resize(767);
    expect(tools()).toBeNull();
    resize(768);
    expect(tools()).toBeInTheDocument();
    resize(740);
    act(() => sendCommand({ command: "close", browserViewId: null, closingQuits: false }));
    expect(screen.getByText("home", { exact: true })).toBeInTheDocument();
    expect(readSessionWorkspaceState("conv_abc").openFiles).toContain("README.md");
  });

  it("closes an open sidebar when the window narrows and reopens it on widening", () => {
    const resize = mockViewportWidth(1280);
    mockConversations([{ id: "conv_abc", permission_level: null }]);
    renderShell("/c/conv_abc");
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "true");

    resize(740);
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "false");

    resize(1280);
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "true");
  });

  it("keeps a sidebar the user closed closed across the breakpoint", () => {
    const resize = mockViewportWidth(1280);
    mockConversations([{ id: "conv_abc", permission_level: null }]);
    renderShell("/c/conv_abc");
    fireEvent.keyDown(document, { code: "BracketLeft", ctrlKey: true, altKey: true });
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "false");

    resize(740);
    resize(1280);
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "false");
  });

  it("keeps a drawer the user closed while narrow closed on widening", () => {
    const resize = mockViewportWidth(1280);
    mockConversations([{ id: "conv_abc", permission_level: null }]);
    renderShell("/c/conv_abc");

    resize(740);
    fireEvent.keyDown(document, { code: "BracketLeft", ctrlKey: true, altKey: true });
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "true");
    fireEvent.keyDown(document, { code: "BracketLeft", ctrlKey: true, altKey: true });
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "false");

    resize(1280);
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "false");
  });

  it("restores the open sidebar after leaving settings entered while narrow", () => {
    const resize = mockViewportWidth(1280);
    mockConversations([{ id: "conv_abc", permission_level: null }]);
    renderShell("/c/conv_abc");

    resize(740);
    fireEvent.click(screen.getByTestId("nav-settings"));
    resize(1280);
    fireEvent.click(screen.getByTestId("nav-home"));
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "true");
  });

  it("does not open a drawer when leaving settings while narrow", () => {
    const resize = mockViewportWidth(1280);
    mockConversations([{ id: "conv_abc", permission_level: null }]);
    renderShell("/c/conv_abc");
    fireEvent.click(screen.getByTestId("nav-settings"));

    resize(740);
    fireEvent.click(screen.getByTestId("nav-home"));
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "false");

    resize(1280);
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "true");
  });

  it("closes the phone drawer when the command palette leaves Settings for Inbox", async () => {
    mockViewportWidth(390);
    mockConversations([{ id: "conv_abc", permission_level: null }]);
    renderShell("/c/conv_abc");
    fireEvent.keyDown(document, { code: "BracketLeft", ctrlKey: true, altKey: true });
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "true");
    fireEvent.click(screen.getByTestId("nav-settings"));

    fireEvent.keyDown(document, { key: "k", code: "KeyK", ctrlKey: true });
    fireEvent.click(await screen.findByRole("option", { name: "Go to Inbox" }));
    expect(screen.getByTestId("url-pathname")).toHaveTextContent("/inbox");
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "false");
  });

  it("keeps the settings menu open when the window narrows on /settings", () => {
    const resize = mockViewportWidth(1280);
    mockConversations([]);
    renderShell("/settings");

    resize(740);
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "true");
  });
});

describe("Subagents tab", () => {
  // A single child agent — enough to make the root "multi-agent" so the
  // Agents tab is shown.
  const oneChild = {
    children: [
      {
        id: "conv_child_a",
        title: "researcher:auth",
        task_summary: null,
        tool: "researcher",
        session_name: "auth",
        current_task_status: "completed" as const,
        busy: false,
        last_message_preview: null,
        pending_elicitations_count: 0,
      },
    ],
    isLoading: false,
    error: null,
  };

  it("shows the Agents tab with a count of 1 when there are no child agents", () => {
    // The Agents tab is unconditional — the panel always lists at
    // least the main agent — and its badge counts the whole tree, so a
    // lone agent reads "1". A missing tab regresses the
    // always-visible rule; "0" means the main agent was dropped from
    // the count. Files stays the default tab.
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_abc", permission_level: null }]);

    renderShell("/c/conv_abc");

    const tab = screen.getByRole("tab", { name: /Agents\s*1/i });
    expect(within(tab).getByText("1")).toBeInTheDocument();
    // Files is the default tab, whose content slot mounts FilesPanel.
    expect(screen.getByRole("tab", { name: /Files/i })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByTestId("files-panel")).toBeInTheDocument();
  });

  it("shows the Agents tab and mounts its panel once there's more than one agent", () => {
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_abc", permission_level: null }]);
    useChildSessionsMock.mockReturnValue(oneChild);

    renderShell("/c/conv_abc");

    // Agents is no longer the default tab — click to open it.
    const subagentsTab = screen.getByRole("tab", { name: /Agents/i });
    expect(subagentsTab).toBeInTheDocument();
    fireEvent.mouseDown(subagentsTab);
    expect(screen.getByTestId("subagents-panel")).toHaveAttribute(
      "data-conversation-id",
      "conv_abc",
    );
  });

  it("renders the Subagents tab in terminal-first sessions too", () => {
    // Subagents are spawned independently of terminals, so the tab
    // must be reachable in claude-native sessions where the Terminals
    // tab is intentionally absent.
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([
      {
        id: "conv_native",
        permission_level: null,
        labels: { "omnigent.ui": "terminal" },
      },
    ]);
    useChildSessionsMock.mockReturnValue(oneChild);

    renderShell("/c/conv_native");

    // No Terminals tab — terminal renders inline in main.
    expect(screen.queryByRole("tab", { name: /Shells/i })).toBeNull();
    // Subagents tab is present.
    const subagentsTab = screen.getByRole("tab", { name: /Agents/i });
    expect(subagentsTab).toBeInTheDocument();
    fireEvent.mouseDown(subagentsTab);
    expect(screen.getByTestId("subagents-panel")).toHaveAttribute(
      "data-conversation-id",
      "conv_native",
    );
  });

  it("shows a count badge on the Subagents tab when children exist", () => {
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_abc", permission_level: null }]);
    useChildSessionsMock.mockReturnValue({
      children: [
        {
          id: "conv_child_a",
          title: "researcher:auth",
          task_summary: null,
          tool: "researcher",
          session_name: "auth",
          current_task_status: "completed",
          busy: false,
          last_message_preview: null,
          pending_elicitations_count: 0,
        },
        {
          id: "conv_child_b",
          title: "frontend_engineer:rail",
          task_summary: null,
          tool: "frontend_engineer",
          session_name: "rail",
          current_task_status: "in_progress",
          busy: true,
          last_message_preview: null,
          pending_elicitations_count: 0,
        },
      ],
      isLoading: false,
      error: null,
    });

    renderShell("/c/conv_abc");

    // One of the two children is busy → the badge shows working/total
    // ("1/3" — two children + the main agent) with the active green
    // (success) tint, so activity is visible without opening the
    // panel. "1/2" means the main agent was dropped from the total.
    const tab = screen.getByRole("tab", { name: /Agents\s*1\/3/i });
    expect(tab).toBeInTheDocument();
    expect(within(tab).getByText("1/3").className).toContain("text-success");
  });

  it("shows a plain total (muted, no tint) on the Agents badge when none are working", () => {
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_abc", permission_level: null }]);
    useChildSessionsMock.mockReturnValue({
      children: [
        {
          id: "conv_child_a",
          title: "researcher:auth",
          task_summary: null,
          tool: "researcher",
          session_name: "auth",
          current_task_status: "completed",
          busy: false,
          last_message_preview: null,
          pending_elicitations_count: 0,
        },
        {
          id: "conv_child_b",
          title: "researcher:api",
          task_summary: null,
          tool: "researcher",
          session_name: "api",
          current_task_status: "completed",
          busy: false,
          last_message_preview: null,
          pending_elicitations_count: 0,
        },
      ],
      isLoading: false,
      error: null,
    });

    renderShell("/c/conv_abc");

    // No busy child → plain total "3" (two children + the main agent)
    // in the muted style (no success tint), so a settled fan-out
    // doesn't draw the eye.
    const tab = screen.getByRole("tab", { name: /Agents\s*3/i });
    const badge = within(tab).getByText("3");
    expect(badge.className).toContain("text-muted-foreground");
    expect(badge.className).not.toContain("text-success");
  });

  it("keeps the idle Agents count badge neutral when a sub-agent spawns off-tab", () => {
    // Idle Agents badge counts are quantity indicators, not warning badges.
    // A new child should update the count without switching to destructive red.
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_abc", permission_level: null }]);
    // Baseline: one pre-existing (settled, idle) child at mount.
    useChildSessionsMock.mockReturnValue({
      children: [
        {
          id: "conv_child_a",
          title: "researcher:auth",
          task_summary: null,
          tool: "researcher",
          session_name: "auth",
          current_task_status: "completed",
          busy: false,
          last_message_preview: null,
          pending_elicitations_count: 0,
        },
      ],
      isLoading: false,
      error: null,
    });

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const makeTree = () => sessionShellTree(qc, "/c/conv_abc");
    const { rerender } = render(makeTree());

    // 2 = one child + the main agent.
    let badge = within(screen.getByRole("tab", { name: /Agents/i })).getByText("2");
    expect(badge.className).toContain("text-muted-foreground");
    expect(badge.className).not.toContain("bg-destructive");

    // A second sub-agent spawns while the user is on another tab.
    useChildSessionsMock.mockReturnValue({
      children: [
        {
          id: "conv_child_a",
          title: "researcher:auth",
          task_summary: null,
          tool: "researcher",
          session_name: "auth",
          current_task_status: "completed",
          busy: false,
          last_message_preview: null,
          pending_elicitations_count: 0,
        },
        {
          id: "conv_child_b",
          title: "researcher:api",
          task_summary: null,
          tool: "researcher",
          session_name: "api",
          current_task_status: "in_progress",
          busy: false,
          last_message_preview: null,
          pending_elicitations_count: 0,
        },
      ],
      isLoading: false,
      error: null,
    });
    rerender(makeTree());

    badge = within(screen.getByRole("tab", { name: /Agents/i })).getByText("3");
    expect(badge.className).toContain("text-muted-foreground");
    expect(badge.className).not.toContain("bg-destructive");
    expect(badge.className).not.toContain("text-white");

    // Opening the Agents tab keeps the idle count in the same neutral style.
    fireEvent.mouseDown(screen.getByRole("tab", { name: /Agents/i }));
    badge = within(screen.getByRole("tab", { name: /Agents/i })).getByText("3");
    expect(badge.className).toContain("text-muted-foreground");
    expect(badge.className).not.toContain("bg-destructive");
  });

  it("keeps the Agents count badge neutral when children stream in on connect", () => {
    // Mirror of the terminal connect case: child sessions arrive over SSE
    // (snapshot + live deltas). The count should update without looking like
    // an error on refresh.
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_abc", permission_level: null }]);
    useChildSessionsMock.mockReturnValue({ children: [], isLoading: false, error: null });

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const makeTree = () => sessionShellTree(qc, "/c/conv_abc");
    const { rerender } = render(makeTree());

    useChildSessionsMock.mockReturnValue({
      children: [
        {
          id: "conv_child_a",
          title: "researcher:auth",
          task_summary: null,
          tool: "researcher",
          session_name: "auth",
          current_task_status: "completed",
          busy: false,
          last_message_preview: null,
          pending_elicitations_count: 0,
        },
        {
          id: "conv_child_b",
          title: "researcher:api",
          task_summary: null,
          tool: "researcher",
          session_name: "api",
          current_task_status: "completed",
          busy: false,
          last_message_preview: null,
          pending_elicitations_count: 0,
        },
      ],
      isLoading: false,
      error: null,
    });
    rerender(makeTree());

    // 3 = two streamed-in children + the main agent.
    const badge = within(screen.getByRole("tab", { name: /Agents/i })).getByText("3");
    expect(badge.className).toContain("text-muted-foreground");
    expect(badge.className).not.toContain("bg-destructive");
    expect(badge.className).not.toContain("text-white");
  });

  it("keeps the Subagents tab visible inside a child session", () => {
    // The Subagents tab is now the canonical navigation surface for
    // the parent-children tree: inside a child it lists the siblings
    // plus a "main" link back to the parent. So it must stay visible.
    // The parent's child list is non-empty here (it contains this child),
    // so the multi-agent gate is satisfied and the tab shows.
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_child", permission_level: null }]);
    useChildSessionsMock.mockReturnValue({
      children: [
        {
          id: "conv_child",
          title: "researcher:auth",
          task_summary: null,
          tool: "researcher",
          session_name: "auth",
          current_task_status: "in_progress",
          busy: false,
          last_message_preview: null,
          pending_elicitations_count: 0,
        },
      ],
      isLoading: false,
      error: null,
    });
    useSessionMock.mockReturnValue({
      session: {
        id: "conv_child",
        agentId: "ag_child",
        agentName: null,
        runnerId: null,
        status: "idle",
        createdAt: 0,
        title: "researcher:auth",
        labels: {},
        items: [],
        pendingElicitations: [],
        permissionLevel: 4,
        parentSessionId: "conv_parent",
        subAgentName: null,
        kind: "sub_agent",
      },
      isLoading: false,
      error: null,
    });

    renderShell("/c/conv_child");

    expect(screen.getByRole("tab", { name: /Agents/i })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /Files/i })).toBeInTheDocument();
  });

  it("keeps the back-to-parent header link when the parent title is unresolved", () => {
    // Parent is outside the loaded sidebar window and its snapshot has no
    // title yet. The header used to hide the whole breadcrumb (and the only
    // in-header climb-out) until a title resolved. The parent id is enough.
    mockConversations([]);
    useSessionMock.mockImplementation((id) => {
      if (id === "conv_child") {
        return {
          session: {
            id: "conv_child",
            agentId: "ag_child",
            agentName: null,
            runnerId: null,
            status: "idle",
            createdAt: 0,
            title: null,
            labels: {},
            items: [],
            pendingElicitations: [],
            permissionLevel: 4,
            parentSessionId: "conv_parent",
            subAgentName: null,
            kind: "sub_agent",
          },
          isLoading: false,
          error: null,
        };
      }
      return { session: null, isLoading: false, error: null };
    });

    renderShell("/c/conv_child");

    expect(screen.getByRole("link", { name: "Back to parent session" })).toHaveAttribute(
      "href",
      "/c/conv_parent",
    );
  });
});

describe("FilesPanel visibility", () => {
  it("renders FilesPanel when environmentQuery returns available true", () => {
    // available: true → os_env is configured, FilesPanel should be mounted.
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_abc", permission_level: null }]);

    renderShell("/c/conv_abc");

    // Files is the default tab, so its panel mounts immediately.
    // FilesPanel must be in the document — the spec has os_env so the
    // working-folder panel is available. Failure here means
    // showFilesPanel evaluated to false when it should be true.
    expect(screen.getByTestId("files-panel")).toBeInTheDocument();
  });

  it("hides FilesPanel when environmentQuery returns available false", () => {
    // available: false → server returned 404, spec has no os_env.
    // The whole panel must be removed from the DOM, including the
    // drawer (which is gated on the same showFilesPanel signal).
    useEnvironmentMock.mockReturnValue({
      data: { available: false, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_abc", permission_level: null }]);

    renderShell("/c/conv_abc");

    expect(screen.queryByTestId("files-panel")).toBeNull();
    expect(screen.queryByTestId("files-panel-drawer")).toBeNull();
  });

  it("hides FilesPanel from a view-only collaborator when files aren't shared", () => {
    // A read (view-only) grant shares the conversation, not the raw
    // workspace: the server refuses those reads (they'd leak secrets), so
    // the Files surfaces must not mount even though os_env is available.
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_abc", permission_level: 1 }]);

    renderShell("/c/conv_abc");

    expect(screen.queryByTestId("files-panel")).toBeNull();
    expect(screen.queryByTestId("files-panel-drawer")).toBeNull();
  });

  it("keeps a view-only collaborator's absolute chat links unresolved while the environment is unknown", async () => {
    // Their environment query never runs, so the bound workspace must not stand in for its root.
    const listings: string[] = [];
    const originalFetch = globalThis.fetch;
    vi.stubGlobal("fetch", (input: RequestInfo | URL, init?: RequestInit) => {
      const url = input instanceof Request ? input.url : String(input);
      if (/\/sessions\/conv_abc\/(workspace|resources)/.test(url)) listings.push(url);
      return originalFetch(input, init);
    });
    onTestFinished(() => {
      vi.stubGlobal("fetch", originalFetch);
    });
    mockConversations([{ id: "conv_abc", permission_level: 1 }]);
    useSessionMock.mockReturnValue({
      session: sessionSnapshot({
        id: "conv_abc",
        permissionLevel: 1,
        workspace: "/workspace/project",
        hostResumable: true,
      }),
      isLoading: false,
      error: null,
    });

    renderShell("/c/conv_abc", undefined, {
      sessionContent: (
        <FilePathAwareMessageResponse>
          {"See `/workspace/project/notes.md`"}
        </FilePathAwareMessageResponse>
      ),
    });
    await act(async () => {});

    expect(screen.queryByRole("button", { name: "/workspace/project/notes.md" })).toBeNull();
    expect(listings).toEqual([]);
  });

  it.each([2, 3, 4, 5])(
    "keeps FilesPanel for permission level %s with file sharing off",
    (level) => {
      useEnvironmentMock.mockReturnValue({
        data: { available: true, root: null },
        isLoading: false,
      } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
      mockConversations([{ id: "conv_abc", permission_level: level }]);
      useSessionMock.mockReturnValue({
        session: {
          id: "conv_abc",
          agentId: "ag_owner",
          agentName: "developer",
          runnerId: null,
          status: "idle",
          createdAt: 1_700_000_000,
          title: "Shared session",
          labels: {},
          items: [],
          pendingElicitations: [],
          permissionLevel: level,
          shareWorkspaceFiles: false,
          parentSessionId: null,
          subAgentName: null,
          kind: "default",
        },
        isLoading: false,
        error: null,
      });

      renderShell("/c/conv_abc");

      expect(screen.getByTestId("files-panel")).toBeInTheDocument();
    },
  );

  it("shows FilesPanel to a view-only collaborator once the owner shares files", () => {
    // The share opt-in (share_workspace_files on the snapshot) lets a view
    // grant reach the workspace surfaces.
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_abc", permission_level: 1 }]);
    useSessionMock.mockReturnValue({
      session: {
        id: "conv_abc",
        agentId: "ag_owner",
        agentName: "developer",
        runnerId: null,
        status: "idle",
        createdAt: 1_700_000_000,
        title: "Shared read-only session",
        labels: {},
        items: [],
        pendingElicitations: [],
        permissionLevel: 1,
        shareWorkspaceFiles: true,
        parentSessionId: null,
        subAgentName: null,
        kind: "default",
      },
      isLoading: false,
      error: null,
    });

    renderShell("/c/conv_abc");

    expect(screen.getByTestId("files-panel")).toBeInTheDocument();
  });

  it("shows hidden files by default, on load and after a session switch", () => {
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([
      { id: "conv_abc", permission_level: null },
      { id: "conv_xyz", permission_level: null },
    ]);

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(sessionShellTree(qc, "/c/conv_abc", <SessionNavButton to="/c/conv_xyz" />));

    expect(screen.getByTestId("files-panel")).toHaveAttribute("data-show-hidden", "true");

    // The conversation-switch reset must land on the same default, otherwise
    // dotfiles would disappear the moment the user moves between sessions.
    fireEvent.click(screen.getByTestId("nav-session"));
    expect(screen.getByTestId("files-panel")).toHaveAttribute("data-show-hidden", "true");
  });
});

describe("Extension pages own the header", () => {
  it("shows the header only while the sidebar is collapsed", () => {
    mockConversations([]);
    renderShell("/extensions/acme.tool/home");

    expect(screen.getByText("extension page")).toBeInTheDocument();
    expect(document.querySelector("header.chat-header")).not.toBeNull();
    expect(screen.getByRole("main")).toHaveAttribute("data-shell-header", "visible");

    fireEvent.click(screen.getByRole("button", { name: "Open sidebar" }));

    expect(document.querySelector("header.chat-header")).toBeNull();
    expect(screen.getByRole("main")).toHaveAttribute("data-shell-header", "hidden");
  });

  it("keeps the header on other routes even with the sidebar open", () => {
    mockConversations([]);
    renderShell("/");
    fireEvent.click(screen.getByRole("button", { name: "Open sidebar" }));

    expect(document.querySelector("header.chat-header")).not.toBeNull();
    expect(screen.getByRole("main")).toHaveAttribute("data-shell-header", "visible");
  });
});

describe("Session overview", () => {
  // Answers the docking breakpoint; other queries keep the jsdom default.
  function setWideViewport(wide: boolean) {
    const baseMatchMedia = window.matchMedia;
    const matchMedia = vi.spyOn(window, "matchMedia").mockImplementation((query: string) => ({
      ...baseMatchMedia(query),
      matches: query === "(min-width: 1280px)" ? wide : baseMatchMedia(query).matches,
    }));
    onTestFinished(() => matchMedia.mockRestore());
  }

  async function renderOverviewShell(enabled: boolean, workspace: "open" | "collapsed") {
    writeWorkspacePanelDefault(workspace);
    mockConversations([{ id: "conv_overview", permission_level: null }]);
    renderShell("/c/conv_overview", serverInfo({ features: { session_overview: enabled } }));
    await waitFor(() => expect(document.querySelector("header.chat-header")).not.toBeNull());
    if (workspace === "open") await waitFor(() => expect(railOpenState()).toBe("open"));
  }

  const docked = () => screen.queryByRole("complementary", { name: "Session overview" });
  const popover = () => screen.queryByRole("dialog", { name: "Session overview" });

  it("adds nothing with the flag off", async () => {
    setWideViewport(true);
    await renderOverviewShell(false, "collapsed");

    expect(screen.queryByTestId("header-session-cost")).toBeNull();
    expect(docked()).toBeNull();
  });

  it("docks beside the right-panel toggle and keeps each placement's choice", async () => {
    setWideViewport(true);
    await renderOverviewShell(true, "collapsed");
    const chip = () => screen.getByTestId("header-session-cost");
    const header = document.querySelector<HTMLElement>("header.chat-header")!;

    const headerButtons = within(header).getAllByRole("button");
    expect(headerButtons.at(-2)).toBe(chip());
    expect(headerButtons.at(-1)).toHaveAccessibleName("Expand right panel");
    expect(chip()).toHaveAttribute("aria-expanded", "true");
    expect(docked()).toBeInTheDocument();
    expect(screen.getByRole("main")).not.toContainElement(docked());
    fireEvent.click(chip());
    expect(chip()).toHaveAttribute("aria-expanded", "false");
    expect(docked()).toBeNull();

    // The open workspace switches to the popover, which starts hidden.
    fireEvent.click(screen.getByRole("button", { name: "Expand right panel" }));
    await waitFor(() => expect(railOpenState()).toBe("open"));
    expect(popover()).toBeNull();
    fireEvent.click(chip());
    expect(popover()).toBeInTheDocument();
    expect(docked()).toBeNull();

    // Collapsing it docks again, keeping the docked card hidden.
    fireEvent.click(screen.getByRole("button", { name: "Collapse right panel" }));
    await waitFor(() => expect(railOpenState()).toBe("closed"));
    expect(chip()).toHaveAttribute("aria-expanded", "false");
    expect(docked()).toBeNull();
    expect(popover()).toBeNull();

    // A reload keeps the hand-closed card closed, and reopening it is remembered too.
    cleanup();
    await renderOverviewShell(true, "collapsed");
    expect(docked()).toBeNull();
    fireEvent.click(chip());
    expect(docked()).toBeInTheDocument();
    cleanup();
    await renderOverviewShell(true, "collapsed");
    expect(docked()).toBeInTheDocument();
  });

  it("toggles the docked card when its choice can't be stored", async () => {
    setWideViewport(true);
    const key = "omnigent:session-overview-docked";
    localStorage.setItem(key, "closed");
    // Fail only this key's writes and removals; the shell stores other preferences too.
    for (const method of ["setItem", "removeItem"] as const) {
      const original = Storage.prototype[method];
      const failing = vi.spyOn(Storage.prototype, method).mockImplementation(function (
        this: Storage,
        ...args: [string, string]
      ) {
        if (args[0] === key) throw new DOMException("Storage is full", "QuotaExceededError");
        return original.apply(this, args);
      });
      onTestFinished(() => failing.mockRestore());
    }
    await renderOverviewShell(true, "collapsed");
    const chip = () => screen.getByTestId("header-session-cost");

    expect(docked()).toBeNull();
    fireEvent.click(chip());
    expect(docked()).toBeInTheDocument();
    fireEvent.click(within(docked()!).getByRole("button", { name: "Hide session overview" }));
    expect(docked()).toBeNull();
    expect(localStorage.getItem(key)).toBe("closed");
  });

  it.each([
    ["a narrow window", false, "collapsed"],
    ["an open workspace", true, "open"],
  ] as const)("starts hidden with %s and opens as a popover", async (_, wide, workspace) => {
    setWideViewport(wide);
    await renderOverviewShell(true, workspace);

    const chip = screen.getByTestId("header-session-cost");
    expect(chip).toHaveAttribute("aria-expanded", "false");
    expect(popover()).toBeNull();
    fireEvent.click(chip);
    expect(chip).toHaveAttribute("aria-expanded", "true");
    expect(popover()).toBeInTheDocument();
    expect(docked()).toBeNull();
    fireEvent.click(within(popover()!).getByRole("button", { name: "Hide session overview" }));
    expect(popover()).toBeNull();
    expect(chip).toHaveAttribute("aria-expanded", "false");
  });
});

describe("Right workspace card visibility", () => {
  it.each([true, false])(
    "restores a live shell instead of an exited resource (remembered: %s)",
    async (remembered) => {
      mockWideDesktop();
      localStorage.setItem(
        "omnigent:session-tool-strip",
        JSON.stringify({ pinned: ["files", "shell"], order: [] }),
      );
      mockConversations([{ id: "conv_shell_restore", permission_level: 4 }]);
      const shellA = { id: "terminal_a", name: "a", session: "s1", running: true };
      const shellB = { id: "terminal_b", name: "b", session: "s1", running: true };
      useTerminalsMock.mockReturnValue({
        terminals: [shellA, shellB],
        isLoading: false,
        error: null,
      });
      writeSessionWorkspaceState("conv_shell_restore", {
        open: true,
        rightRailTab: "files",
        openTerminals: ["terminal:terminal_a", "terminal:terminal_b"],
        selectedTerminalKey: remembered ? "terminal:terminal_a" : null,
      });
      await act(async () => {
        renderShell("/c/conv_shell_restore", serverInfo(), {
          rerenderable: true,
          seedQueryClient: (client) => {
            if (remembered) {
              client.setQueryData(["session-agent", "conv_shell_restore"], { terminals: ["zsh"] });
            }
          },
        });
      });
      useTerminalsMock.mockReturnValue({
        terminals: [{ ...shellA, running: false }, shellB],
        isLoading: false,
        error: null,
      });
      fireEvent.click(screen.getByTestId("rerender-shell"));
      const strip = within(screen.getByRole("toolbar", { name: "Session tools" }));
      if (remembered) fireEvent.click(strip.getByRole("button", { name: "Files" }));

      fireEvent.click(strip.getByRole("button", { name: "Shell" }));

      expect(readSessionWorkspaceState("conv_shell_restore").selectedTerminalKey).toBe(
        "terminal:terminal_b",
      );
      expect(screen.getByTitle("b · s1")).toHaveAttribute("aria-current", "true");
      expect(readSessionWorkspaceState("conv_shell_restore").openTerminals).toContain(
        "terminal:terminal_a",
      );
      fireEvent.click(screen.getByTitle("a · s1"));
      expect(readSessionWorkspaceState("conv_shell_restore").selectedTerminalKey).toBe(
        "terminal:terminal_a",
      );
      useTerminalsMock.mockReturnValue({
        terminals: [
          { ...shellA, running: false },
          { ...shellB, running: false },
        ],
        isLoading: false,
        error: null,
      });
      fireEvent.click(screen.getByTestId("rerender-shell"));
      fireEvent.click(strip.getByRole("button", { name: "Files" }));
      if (remembered) {
        const shellC = { ...shellB, id: "terminal_c", name: "c" };
        const createTerminal = vi.spyOn(await import("@/hooks/useTerminals"), "useCreateTerminal");
        onTestFinished(() => createTerminal.mockRestore());
        createTerminal.mockReturnValue({
          isPending: false,
          launch: (_terminal: string, callbacks: TerminalLaunchCallbacks) => {
            useTerminalsMock.mockReturnValue({
              terminals: [shellC],
              isLoading: false,
              error: null,
            });
            callbacks.onOpen?.(shellC);
          },
        } as unknown as ReturnType<typeof useCreateTerminal>);
        fireEvent.click(screen.getByTestId("rerender-shell"));
        expect(strip.getByRole("button", { name: "Shell" })).toBeEnabled();
        fireEvent.click(strip.getByRole("button", { name: "Shell" }));
        expect(readSessionWorkspaceState("conv_shell_restore").selectedTerminalKey).toBe(
          "terminal:terminal_c",
        );
      } else {
        expect(strip.getByRole("button", { name: "Shell" })).toBeDisabled();
      }
    },
  );

  it.each([true, false, undefined])(
    "preserves a pinned Tasks tab with native to-dos on workflows=%s",
    (workflows) => {
      mockConversations([{ id: "conv_tasks", permission_level: null }]);
      useChatStore.setState({
        todos: [{ content: "Only item", status: "pending", activeForm: "" }],
      });
      onTestFinished(() => useChatStore.setState({ todos: [] }));
      writePinnedWorkspaceTabs(["files", "tasks"]);
      writeSessionWorkspaceState("conv_tasks", { open: true, rightRailTab: "tasks" });

      renderShell(
        "/c/conv_tasks",
        serverInfo({
          session_journal: false,
          features: workflows === undefined ? {} : { workflows },
        }),
      );

      expect(screen.getByRole("tab", { name: "Tasks" })).toHaveAttribute("aria-selected", "true");
    },
  );

  function bindSessionWithTasks({ phone = false } = {}) {
    const viewport: Record<string, boolean> = {
      "(min-width: 48rem)": !phone,
      "(min-width: 1181px)": !phone,
      "(max-width: 1180.98px)": phone,
    };
    const baseMatchMedia = window.matchMedia;
    const matchMedia = vi.spyOn(window, "matchMedia").mockImplementation((query: string) => ({
      ...baseMatchMedia(query),
      matches: viewport[query] ?? baseMatchMedia(query).matches,
    }));
    onTestFinished(() => matchMedia.mockRestore());
    mockConversations([
      { id: "conv_tasks", permission_level: null },
      { id: "conv_other", permission_level: null },
    ]);
    bindConversationForTest("conv_tasks", {
      todos: [{ content: "Only item", status: "pending", activeForm: "" }],
    });
    onTestFinished(() => {
      bindConversationForTest(null);
    });
  }
  const workspaceRail = () => screen.queryByRole("complementary", { name: "Workspace" });
  // Lets the session's tasks load, which once selected the Tasks tab, before checking the rail.
  const tasksSettled = () =>
    act(
      () =>
        new Promise<void>((resolve) => {
          setTimeout(resolve, 50);
        }),
    );

  it.each([
    ["follows the collapsed default", "collapsed", undefined, false],
    ["keeps the rail the user left open", "collapsed", true, true],
    ["keeps the rail the user collapsed", "open", false, false],
  ] as const)(
    "opening a session with tasks %s, on the tab it last showed",
    async (_, panelDefault, savedOpen, expectOpen) => {
      writeWorkspacePanelDefault(panelDefault);
      writeSessionWorkspaceState("conv_tasks", {
        ...(savedOpen === undefined ? {} : { open: savedOpen }),
        rightRailTab: "changes",
      });
      bindSessionWithTasks();
      renderShell("/c/conv_tasks", serverInfo());

      await tasksSettled();
      const strip = within(screen.getByRole("toolbar", { name: "Session tools" }));
      const changes = strip.getByRole("button", { name: "Changes" });
      if (expectOpen) {
        expect(workspaceRail()).toBeInTheDocument();
      } else {
        expect(workspaceRail()).toBeNull();
        expect(screen.queryByRole("button", { name: "Expand right panel" })).toBeNull();
        fireEvent.click(changes);
      }
      expect(changes).toHaveAttribute("aria-pressed", "true");
      expect(workspaceRail()).toBeInTheDocument();
      expect(readSessionWorkspaceState("conv_tasks").rightRailTab).toBe("changes");
    },
  );

  it("keeps a session with tasks collapsed after the user collapses it and comes back", async () => {
    writeWorkspacePanelDefault("open");
    bindSessionWithTasks();
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <CapabilitiesProvider info={serverInfo()}>
        {sessionShellTree(
          client,
          "/c/conv_tasks",
          <>
            <Link to="/c/conv_other">Other chat</Link>
            <Link to="/c/conv_tasks">Chat with tasks</Link>
          </>,
        )}
      </CapabilitiesProvider>,
    );
    await waitFor(() => expect(workspaceRail()).toBeInTheDocument());

    const strip = within(screen.getByRole("toolbar", { name: "Session tools" }));
    const changes = strip.getByRole("button", { name: "Changes" });
    fireEvent.click(changes);
    expect(changes).toHaveAttribute("aria-pressed", "true");
    const header = within(
      within(workspaceRail()!).getByRole("toolbar", { name: "Workspace tabs" }),
    );
    expect(header.queryByRole("button", { name: "Open new" })).toBeNull();
    expect(header.queryByRole("button", { name: "Select panel" })).toBeNull();
    expect(header.getByRole("button", { name: "Close right panel" })).toBeEnabled();
    fireEvent.click(header.getByRole("button", { name: "Full screen" }));
    expect(workspaceRail()).toHaveAttribute("data-maximized");
    fireEvent.click(changes);
    expect(workspaceRail()).toBeNull();
    expect(changes).toHaveAttribute("aria-pressed", "false");
    fireEvent.click(screen.getByRole("link", { name: "Other chat" }));
    fireEvent.click(screen.getByRole("link", { name: "Chat with tasks" }));

    await tasksSettled();
    expect(useSessionTasksActions.getState().tasksTabToOpen).toBeNull();
    expect(workspaceRail()).toBeNull();
  });

  it.each([
    ["the agent's first plan", () => showTasksTabBesideChat("conv_tasks")],
    ["a click", () => openTasksTab("conv_tasks")],
  ])("opens a collapsed rail on the Tasks tab for %s", async (_, requestTasksTab) => {
    writeWorkspacePanelDefault("collapsed");
    bindSessionWithTasks();
    renderShell("/c/conv_tasks", serverInfo());
    await tasksSettled();
    expect(workspaceRail()).toBeNull();

    act(requestTasksTab);

    expect(workspaceRail()).toBeInTheDocument();
    expect(within(workspaceRail()!).getByTestId("tasks-panel")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "More tools" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
  });

  it("opens a collapsed rail on the Tasks tab for a click that navigates to its session", async () => {
    writeWorkspacePanelDefault("collapsed");
    bindSessionWithTasks();
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <CapabilitiesProvider info={serverInfo()}>
        {sessionShellTree(client, "/c/conv_other", <Link to="/c/conv_tasks">Chat with tasks</Link>)}
      </CapabilitiesProvider>,
    );
    const link = await screen.findByRole("link", { name: "Chat with tasks" });

    act(() => openTasksTab("conv_tasks"));
    fireEvent.click(link);

    await waitFor(() => expect(workspaceRail()).toBeInTheDocument());
    expect(within(workspaceRail()!).getByTestId("tasks-panel")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "More tools" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
  });

  it.each([
    ["the agent's first plan", "closed", () => showTasksTabBesideChat("conv_tasks")],
    ["a click", "open", () => openTasksTab("conv_tasks")],
  ] as const)("on a phone, %s leaves the Tasks drawer %s", async (_, state, requestTasksTab) => {
    bindSessionWithTasks({ phone: true });
    renderShell("/c/conv_tasks", serverInfo());
    await screen.findByTestId("tasks-panel-drawer");

    act(requestTasksTab);

    expect(useSessionTasksActions.getState().tasksTabToOpen).toBeNull();
    expect(screen.getByTestId("tasks-panel-drawer")).toHaveAttribute("data-state", state);
  });

  it.each([true, false])(
    "waits for capabilities before validating restored search (enabled=%s)",
    async (enabled) => {
      mockConversations([{ id: "conv_restore_search", permission_level: null }]);
      writeSessionWorkspaceState("conv_restore_search", {
        open: true,
        rightRailTab: "content-search",
      });
      const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      const tree = (info: ServerInfo | "loading") => (
        <CapabilitiesProvider info={info}>
          {sessionShellTree(client, "/c/conv_restore_search")}
        </CapabilitiesProvider>
      );
      const { rerender } = render(tree("loading"));
      expect(readSessionWorkspaceState("conv_restore_search").rightRailTab).toBe("content-search");
      rerender(tree(serverInfo({ features: { workspace_content_search: enabled } })));
      await waitFor(() =>
        expect(
          screen.getByRole("tab", { name: enabled ? "Content search" : "Files" }),
        ).toHaveAttribute("aria-selected", "true"),
      );
      expect(readSessionWorkspaceState("conv_restore_search").rightRailTab).toBe(
        enabled ? "content-search" : "files",
      );
    },
  );

  it.each(["MacIntel", "Win32"])(
    "opens content search, focuses its input and preserves the query on %s",
    async (platform) => {
      vi.spyOn(navigator, "platform", "get").mockReturnValue(platform);
      writeWorkspacePanelDefault("collapsed");
      mockConversations([{ id: "conv_search_hotkey", permission_level: null }]);
      renderShell(
        "/c/conv_search_hotkey",
        serverInfo({ features: { workspace_content_search: true } }),
      );
      expect(screen.queryByRole("complementary", { name: "Workspace" })).toBeNull();
      const chord = {
        code: "KeyF",
        shiftKey: true,
        metaKey: platform === "MacIntel",
        ctrlKey: platform !== "MacIntel",
      };
      fireEvent.keyDown(document, chord);
      const input = await screen.findByRole("searchbox", { name: "Search file contents" });
      await waitFor(() => expect(input).toHaveFocus());
      expect(screen.getByRole("tab", { name: "Content search" })).toHaveAttribute(
        "aria-selected",
        "true",
      );
      fireEvent.change(input, { target: { value: "keep my query" } });
      screen.getByRole("button", { name: "Search" }).focus();
      fireEvent.keyDown(document.activeElement!, chord);
      await waitFor(() => expect(input).toHaveFocus());
      expect(input).toHaveValue("keep my query");

      fireEvent.mouseDown(screen.getByRole("tab", { name: "Files" }), { button: 0 });
      fireEvent.click(screen.getByRole("button", { name: "files: select README.md" }));
      expect(screen.getByTestId("file-viewer-inline")).toBeInTheDocument();
      fireEvent.keyDown(document, chord);
      await waitFor(() => expect(input).toHaveFocus());
      expect(screen.queryByTestId("file-viewer-inline")).toBeNull();
      expect(screen.getByTestId("url-params")).not.toHaveTextContent("file=");
      expect(input).toHaveValue("keep my query");
    },
  );

  it("restores each Canvas card's saved Workspace choice", async () => {
    const browserSetActive = vi.fn().mockResolvedValue({ ok: true });
    vi.stubGlobal("omnigentDesktop", {
      kind: "electron",
      browserSetActive,
      browserOpenOrNavigate: vi.fn(),
      browserHasView: vi.fn().mockResolvedValue({ exists: true }),
    });
    onTestFinished(() => {
      vi.unstubAllGlobals();
    });
    writeSessionWorkspaceState("conv_first", {
      open: false,
      rightRailTab: "browser",
      openBrowsers: ["docs"],
      selectedBrowserId: "docs",
    });
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null, home: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([
      { id: "conv_first", permission_level: null },
      { id: "conv_second", permission_level: null },
    ]);
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <CapabilitiesProvider info={serverInfo({ features: { canvas: true } })}>
        {shellTree(
          qc,
          "/canvas/c/conv_first",
          <Route
            path="canvas/c/:conversationId"
            element={
              <>
                <Link to="/canvas/c/conv_first">First card</Link>
                <Link to="/canvas/c/conv_second">Second card</Link>
              </>
            }
          />,
        )}
      </CapabilitiesProvider>,
    );
    const board = await screen.findByText("canvas board");
    expect(screen.queryByRole("complementary", { name: "Workspace" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Expand right panel" }));
    expect(screen.getByRole("complementary", { name: "Workspace" })).toBeInTheDocument();
    await waitFor(() =>
      expect(browserSetActive).toHaveBeenCalledWith(browserViewId("conv_first", "docs")),
    );
    browserSetActive.mockClear();
    fireEvent.click(screen.getByRole("link", { name: "Second card" }));
    expect(screen.queryByRole("complementary", { name: "Workspace" })).toBeNull();
    fireEvent.click(screen.getByRole("link", { name: "First card" }));
    expect(screen.getByRole("complementary", { name: "Workspace" })).toBeInTheDocument();
    await waitFor(() =>
      expect(browserSetActive).toHaveBeenLastCalledWith(browserViewId("conv_first", "docs")),
    );
    expect(screen.getByText("canvas board")).toBe(board);

    fireEvent.click(screen.getByRole("button", { name: "Collapse right panel" }));
    fireEvent.click(screen.getByRole("link", { name: "Second card" }));
    fireEvent.click(screen.getByRole("link", { name: "First card" }));
    expect(screen.queryByRole("complementary", { name: "Workspace" })).toBeNull();
  });

  it("toggles the rail in one press and picks its fixed tabs by number from anywhere", async () => {
    writeWorkspacePanelDefault("collapsed");
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null, home: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_hotkey", permission_level: null }]);

    renderShell("/c/conv_hotkey");
    expect(screen.queryByRole("complementary", { name: "Workspace" })).toBeNull();

    const focus = vi.spyOn(HTMLElement.prototype, "focus");
    fireEvent.keyDown(document, { code: "BracketRight", ctrlKey: true, altKey: true });

    const filesTab = await screen.findByRole("tab", { name: "Files" });
    await waitFor(() => expect(filesTab).toHaveFocus());
    // The rail is still sliding in from past the window edge, so focus must not scroll.
    expect(focus.mock.contexts.at(-1)).toBe(filesTab);
    expect(focus).toHaveBeenLastCalledWith({ preventScroll: true });
    focus.mockRestore();
    // Alt+2 here (⌃2 on macOS) shows the second fixed tab, wherever focus is.
    screen.getByRole("button", { name: "Collapse right panel" }).focus();
    fireEvent.keyDown(document.activeElement!, { code: "Digit2", key: "2", altKey: true });
    expect(screen.getByTestId("files-panel")).toHaveAttribute("data-flat-view", "true");

    fireEvent.click(screen.getByRole("button", { name: "files: select README.md" }));
    expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute("data-path", "README.md");

    // With focus outside the rail, the hotkey still closes the rail on screen.
    screen.getByRole("button", { name: "Collapse right panel" }).focus();
    fireEvent.keyDown(document, { code: "BracketRight", ctrlKey: true, altKey: true });
    expect(screen.queryByRole("complementary", { name: "Workspace" })).toBeNull();

    // Reopening keeps the selected file tab.
    fireEvent.keyDown(document, { code: "BracketRight", ctrlKey: true, altKey: true });
    expect(screen.getByRole("complementary", { name: "Workspace" })).toBeInTheDocument();
    expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute("data-path", "README.md");
    expect(screen.getByTestId("url-params")).toHaveTextContent("file=README.md");
  });

  it.each([false, true])(
    "resets desktop growth on session switches with the next rail open=%s",
    async (nextOpen) => {
      mockWideDesktop();
      const rightSidebarWindow = {
        getWidensWindow: vi.fn().mockResolvedValue(true),
        setWidensWindow: vi.fn().mockResolvedValue(true),
        opened: vi.fn(),
        closed: vi.fn(),
        reset: vi.fn(),
      };
      vi.stubGlobal("omnigentDesktop", { kind: "electron", rightSidebarWindow });
      writeWorkspacePanelDefault("collapsed");
      writeSessionWorkspaceState("conv_widen", { widthPx: 450 });
      writeSessionWorkspaceState("conv_widen_other", { open: nextOpen, widthPx: 520 });
      useEnvironmentMock.mockReturnValue({
        data: { available: true, root: null, home: null },
        isLoading: false,
      } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
      mockConversations([
        { id: "conv_widen", permission_level: null },
        { id: "conv_widen_other", permission_level: null },
      ]);

      try {
        renderShell("/c/conv_widen", undefined, { sessionNavTo: "/c/conv_widen_other" });
        expect(screen.queryByRole("complementary", { name: "Workspace" })).toBeNull();
        expect(rightSidebarWindow.reset).toHaveBeenCalledOnce();

        fireEvent.click(screen.getByRole("button", { name: "Files" }));
        // The shell gets the remembered width, not the width clamped to this narrow window.
        expect(rightSidebarWindow.opened).toHaveBeenCalledExactlyOnceWith(450);
        fireEvent.click(screen.getByRole("button", { name: "Close right panel" }));
        expect(rightSidebarWindow.closed).toHaveBeenCalledOnce();
        fireEvent.click(screen.getByRole("button", { name: "Files" }));
        expect(rightSidebarWindow.opened).toHaveBeenCalledTimes(2);
        expect(rightSidebarWindow.reset).toHaveBeenCalledOnce();

        // Leave while the first rail is open: restoring the next session only drops its growth.
        fireEvent.click(screen.getByTestId("nav-session"));
        await waitFor(() => expect(rightSidebarWindow.reset).toHaveBeenCalledTimes(2));
        expect(Boolean(screen.queryByRole("complementary", { name: "Workspace" }))).toBe(nextOpen);
        expect(rightSidebarWindow.opened).toHaveBeenCalledTimes(2);
        expect(rightSidebarWindow.closed).toHaveBeenCalledOnce();

        if (!nextOpen) {
          fireEvent.click(screen.getByRole("button", { name: "Files" }));
          expect(rightSidebarWindow.opened).toHaveBeenCalledTimes(3);
          expect(rightSidebarWindow.opened).toHaveBeenLastCalledWith(520);
        }
        fireEvent.click(screen.getByRole("button", { name: "Close right panel" }));
        expect(rightSidebarWindow.closed).toHaveBeenCalledTimes(2);
      } finally {
        cleanup();
        vi.unstubAllGlobals();
      }
    },
  );

  it("reveals a collapsed workspace when New Browser Tab opens a tab", async () => {
    writeWorkspacePanelDefault("collapsed");
    const rightSidebarWindow = {
      getWidensWindow: vi.fn().mockResolvedValue(true),
      setWidensWindow: vi.fn().mockResolvedValue(true),
      opened: vi.fn(),
      closed: vi.fn(),
    };
    let sendCommand: (event: {
      command: string;
      browserViewId: string | null;
      closingQuits: boolean;
    }) => void = () => {};
    vi.stubGlobal("omnigentDesktop", {
      kind: "electron",
      browserOpenOrNavigate: vi.fn(),
      setBadgeCount: vi.fn(),
      onDesktopCommand: (callback: typeof sendCommand) => {
        sendCommand = callback;
        return () => {};
      },
      setDesktopCommandState: () => {},
      rightSidebarWindow,
    });
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null, home: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_browser_hotkey", permission_level: null }]);

    try {
      renderShell("/c/conv_browser_hotkey");
      expect(screen.queryByRole("complementary", { name: "Workspace" })).toBeNull();

      act(() =>
        sendCommand({ command: "new-browser-tab", browserViewId: null, closingQuits: false }),
      );

      expect(await screen.findByRole("tab", { name: "Browser 1" })).toHaveAttribute(
        "aria-selected",
        "true",
      );
      expect(screen.getByRole("complementary", { name: "Workspace" })).toBeInTheDocument();
      // A reveal opens the sidebar too, so the desktop shell can widen the window for it.
      expect(rightSidebarWindow.opened).toHaveBeenCalledOnce();
    } finally {
      cleanup();
      vi.unstubAllGlobals();
      resetDesktopCommandsForTests();
    }
  });

  it("reveals a Browser tab over an open Terminal panel", async () => {
    let sendCommand: (event: {
      command: string;
      browserViewId: string | null;
      closingQuits: boolean;
    }) => void = () => {};
    vi.stubGlobal("omnigentDesktop", {
      kind: "electron",
      browserOpenOrNavigate: vi.fn(),
      setBadgeCount: vi.fn(),
      onDesktopCommand: (callback: typeof sendCommand) => {
        sendCommand = callback;
        return () => {};
      },
      setDesktopCommandState: () => {},
    });
    sessionStorage.setItem(
      "omnigent.web.panel-key:conv_browser_terminal",
      "terminal:terminal_main",
    );
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null, home: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_browser_terminal", permission_level: null }]);

    try {
      renderShell("/c/conv_browser_terminal");
      expect(screen.getByTestId("terminals-panel")).toHaveAttribute("data-state", "open");
      expect(screen.queryByRole("complementary", { name: "Workspace" })).toBeNull();

      act(() =>
        sendCommand({ command: "new-browser-tab", browserViewId: null, closingQuits: false }),
      );

      expect(screen.getByTestId("terminals-panel")).toHaveAttribute("data-state", "closed");
      expect(await screen.findByRole("tab", { name: "Browser 1" })).toHaveAttribute(
        "aria-selected",
        "true",
      );
      expect(screen.getByRole("complementary", { name: "Workspace" })).toBeInTheDocument();
    } finally {
      cleanup();
      vi.unstubAllGlobals();
      resetDesktopCommandsForTests();
    }
  });

  it("persists a link's new browser tab when its session changes before navigation accepts", async () => {
    const accepted = deferredRequest<{ ok: boolean }>();
    const browserOpenOrNavigate = vi.fn().mockReturnValue(accepted.promise);
    vi.stubGlobal("omnigentDesktop", {
      kind: "electron",
      browserOpenOrNavigate,
      setBadgeCount: vi.fn(),
    });
    writeOpenLinksInApp(true);
    writeSessionWorkspaceState("conv_from", {
      rightRailTab: "browser",
      openBrowsers: [AGENT_BROWSER_TAB_ID],
      selectedBrowserId: AGENT_BROWSER_TAB_ID,
    });
    mockConversations([
      { id: "conv_from", permission_level: null },
      { id: "conv_to", permission_level: null },
    ]);
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });

    try {
      render(sessionShellTree(queryClient, "/c/conv_from", <SessionNavButton to="/c/conv_to" />));
      expect(maybeOpenLinkInApp("conv_from", "https://example.com/page")).toBe(true);
      fireEvent.click(screen.getByTestId("nav-session"));
      await act(async () => accepted.resolve({ ok: true }));

      const saved = readSessionWorkspaceState("conv_from");
      expect(saved.selectedBrowserId).toEqual(expect.any(String));
      expect(saved.selectedBrowserId).not.toBe(AGENT_BROWSER_TAB_ID);
      expect(saved.openBrowsers).toEqual([AGENT_BROWSER_TAB_ID, saved.selectedBrowserId]);
      expect(browserOpenOrNavigate).toHaveBeenCalledWith(
        browserViewId("conv_from", saved.selectedBrowserId!),
        "https://example.com/page",
        undefined,
        { agent: true, sourceHostId: "local-host", sessionHostProtocol: 1 },
      );
      expect(screen.queryByRole("tab", { name: /Browser/i })).toBeNull();
      expect(readSessionWorkspaceState("conv_to").openBrowsers ?? []).toEqual([]);

      cleanup();
      renderShell("/c/conv_from");
      expect(screen.getByRole("tab", { name: "Browser 2" })).toHaveAttribute(
        "aria-selected",
        "true",
      );
    } finally {
      cleanup();
      vi.unstubAllGlobals();
    }
  });

  it("reveals and focuses the workspace over an open Terminal panel", async () => {
    sessionStorage.setItem(
      "omnigent.web.panel-key:conv_workspace_terminal",
      "terminal:terminal_main",
    );
    writeSessionWorkspaceState("conv_workspace_terminal", {
      open: false,
      openFiles: ["README.md"],
      selectedFilePath: "README.md",
    });
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null, home: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_workspace_terminal", permission_level: null }]);

    renderShell("/c/conv_workspace_terminal");
    expect(screen.getByTestId("terminals-panel")).toHaveAttribute("data-state", "open");
    expect(screen.queryByRole("complementary", { name: "Workspace" })).toBeNull();
    expect(screen.getByTestId("url-params")).not.toHaveTextContent("file=");

    fireEvent.keyDown(document, { code: "BracketRight", ctrlKey: true, altKey: true });

    expect(screen.getByTestId("terminals-panel")).toHaveAttribute("data-state", "closed");
    expect(screen.getByRole("complementary", { name: "Workspace" })).toBeInTheDocument();
    expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute("data-path", "README.md");
    expect(screen.getByTestId("url-params")).toHaveTextContent("file=README.md");
    await waitFor(() => expect(screen.getByTitle("README.md")).toHaveFocus());
  });

  it("focuses the workspace toolbar on reopen when its selected fixed tab is hidden", async () => {
    writeSessionWorkspaceState("conv_compact_workspace", {
      open: true,
      rightRailTab: "changes",
      openFiles: ["README.md"],
    });
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null, home: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_compact_workspace", permission_level: null }]);
    renderShell("/c/conv_compact_workspace");
    const selected = screen.getByRole("tab", { name: /changes/i });
    Object.defineProperty(selected, "checkVisibility", { value: () => false });

    // The rail on screen closes; reopening focuses its toolbar, since the selected tab is hidden.
    fireEvent.keyDown(document, { code: "BracketRight", ctrlKey: true, altKey: true });
    expect(screen.queryByRole("complementary", { name: "Workspace" })).toBeNull();
    fireEvent.keyDown(document, { code: "BracketRight", ctrlKey: true, altKey: true });

    await waitFor(() =>
      expect(screen.getByRole("toolbar", { name: "Workspace tabs" })).toHaveFocus(),
    );
  });

  it("mounts an expandable pending card for a temporary session", () => {
    writeSessionWorkspaceState("temp:12345678", { open: true });
    mockConversations([{ id: "temp:12345678", permission_level: null, provisional: true }]);

    renderShell("/c/temp:12345678");

    expect(screen.getByRole("complementary", { name: "Workspace" })).toBeInTheDocument();
    expect(screen.getByText("Starting workspace…")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Collapse right panel" }));
    expect(screen.queryByRole("complementary", { name: "Workspace" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Expand right panel" }));
    expect(screen.getByRole("complementary", { name: "Workspace" })).toBeInTheDocument();
  });

  it("closes from the panel's own X and reopens from the header's toggle", () => {
    writeSessionWorkspaceState("conv_close_x", { open: true });
    mockConversations([{ id: "conv_close_x", permission_level: null }]);
    renderShell("/c/conv_close_x");
    const header = document.querySelector<HTMLElement>("header.chat-header")!;

    const panel = screen.getByRole("complementary", { name: "Workspace" });
    fireEvent.click(within(panel).getByRole("button", { name: "Close right panel" }));
    expect(railOpenState()).toBe("closed");
    fireEvent.click(within(header).getByRole("button", { name: "Expand right panel" }));
    expect(railOpenState()).toBe("open");
  });

  it("keeps the pane mounted and transitions its width target to zero", () => {
    useEnvironmentMock.mockReturnValue({
      data: { available: false, root: null, home: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_offset", permission_level: null }]);

    renderShell("/c/conv_offset");

    const panel = screen.getByRole("complementary", { name: "Workspace" });
    const panelWidth = Number.parseFloat(panel.style.width);
    const headerGroup = panel.parentElement;
    expect(headerGroup?.querySelector("header")).not.toBeNull();
    expect(
      headerGroup
        ?.querySelector<HTMLElement>("header")
        ?.style.getPropertyValue("--workspace-panel-offset"),
    ).toBe(`${panelWidth}px`);

    fireEvent.click(screen.getByRole("button", { name: "Collapse right panel" }));
    const exiting = document.querySelector('aside[aria-label="Workspace"]');
    expect(exiting).not.toBeNull();
    expect(exiting).toHaveAttribute("data-state", "closed");
    expect(exiting).toHaveAttribute("data-animate-visibility", "true");
    expect(exiting).toHaveClass("workspace-panel-motion", "md:overflow-hidden");
    expect(exiting).toHaveStyle({ width: "0px" });
    expect(headerGroup).toHaveAttribute("data-workspace-panel-animate", "true");
    expect(
      headerGroup
        ?.querySelector<HTMLElement>("header")
        ?.style.getPropertyValue("--workspace-panel-offset"),
    ).toBe("0px");
  });

  it("restores a different session width without visibility motion", () => {
    useEnvironmentMock.mockReturnValue({
      data: { available: false, root: null, home: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    writeSessionWorkspaceState("conv_narrow", { open: true, widthPx: 280 });
    writeSessionWorkspaceState("conv_wide", { open: true, widthPx: 480 });
    mockConversations([
      { id: "conv_narrow", permission_level: null },
      { id: "conv_wide", permission_level: null },
    ]);

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(sessionShellTree(qc, "/c/conv_narrow", <SessionNavButton to="/c/conv_wide" />));
    const first = screen.getByRole("complementary", { name: "Workspace" });
    expect(first).toHaveStyle({ width: "280px" });
    expect(first).not.toHaveAttribute("data-animate-visibility");

    fireEvent.click(screen.getByTestId("nav-session"));

    const second = screen.getByRole("complementary", { name: "Workspace" });
    expect(second).toHaveStyle({ width: "480px" });
    expect(second).not.toHaveAttribute("data-animate-visibility");
    expect(second.parentElement).not.toHaveAttribute("data-workspace-panel-animate");
  });

  it("keeps the card mounted with Agents as the only tab for a minimal agent", () => {
    // A no-os_env agent (available: false) with no shells
    // still has the unconditional Agents tab (the panel lists at least
    // the main agent), so the card mounts, the Agents tab is selected
    // by the fallback, and Files/Shells are absent. An unmounted
    // card here means the always-visible Agents rule regressed.
    useEnvironmentMock.mockReturnValue({
      data: { available: false, root: null, home: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_abc", permission_level: null }]);

    renderShell("/c/conv_abc");

    expect(screen.getByRole("complementary", { name: "Workspace" })).toBeInTheDocument();
    expect(screen.queryByRole("tab", { name: /Files/i })).toBeNull();
    expect(screen.queryByRole("tab", { name: /Shells/i })).toBeNull();
    // The tab-fallback effect lands on Agents (the only available tab).
    expect(screen.getByRole("tab", { name: /Agents/i })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("button", { name: "Collapse right panel" })).toBeInTheDocument();
  });

  it("starts collapsed for a fresh session (no stored open-state)", () => {
    // A brand-new session has no persisted open-state, so the Appearance
    // Workspace panel product default applies.
    writeWorkspacePanelDefault("collapsed");
    useEnvironmentMock.mockReturnValue({
      data: { available: false, root: null, home: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_fresh", permission_level: null }]);

    renderShell("/c/conv_fresh");

    expect(screen.queryByRole("complementary", { name: "Workspace" })).toBeNull();
    expect(screen.getByRole("button", { name: "Expand right panel" })).toBeInTheDocument();
  });

  it("starts open for a fresh session when Appearance default is open", () => {
    // The Appearance setting only seeds sessions with no saved open-state.
    writeWorkspacePanelDefault("open");
    useEnvironmentMock.mockReturnValue({
      data: { available: false, root: null, home: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_fresh_collapsed", permission_level: null }]);

    renderShell("/c/conv_fresh_collapsed");

    expect(screen.getByRole("complementary", { name: "Workspace" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Collapse right panel" })).toBeInTheDocument();
  });

  it("restores a saved open-state even when Appearance default is collapsed", () => {
    // Per-chat persistence wins over the Appearance default once the user
    // has toggled the rail in that session.
    writeWorkspacePanelDefault("collapsed");
    writeSessionWorkspaceState("conv_saved_open", { open: true });
    useEnvironmentMock.mockReturnValue({
      data: { available: false, root: null, home: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_saved_open", permission_level: null }]);

    renderShell("/c/conv_saved_open");

    expect(screen.getByRole("complementary", { name: "Workspace" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Collapse right panel" })).toBeInTheDocument();
  });

  it("persists the open-state per session across remounts", () => {
    // Collapse the rail on a fresh session, then remount the same session:
    // the persisted closed-state wins over the open default.
    useEnvironmentMock.mockReturnValue({
      data: { available: false, root: null, home: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_persist", permission_level: null }]);

    const first = renderShell("/c/conv_persist");
    expect(screen.getByRole("complementary", { name: "Workspace" })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Collapse right panel" }));
    expect(screen.queryByRole("complementary", { name: "Workspace" })).toBeNull();
    first.unmount();

    // Remount the same conversation: the stored closed-state (written by the
    // toggle) keeps the card hidden despite the open default.
    renderShell("/c/conv_persist");
    expect(screen.queryByRole("complementary", { name: "Workspace" })).toBeNull();
    expect(screen.getByRole("button", { name: "Expand right panel" })).toBeInTheDocument();
  });

  it("carries the last collapse into sessions with no saved open-state", () => {
    // Collapsing the rail is remembered app-wide, so the next chat the user
    // opens starts collapsed instead of springing back to the open default —
    // and reopening it restores the open start for the chat after that.
    useEnvironmentMock.mockReturnValue({
      data: { available: false, root: null, home: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([
      { id: "conv_sticky_a", permission_level: null },
      { id: "conv_sticky_b", permission_level: null },
      { id: "conv_sticky_c", permission_level: null },
    ]);

    const first = renderShell("/c/conv_sticky_a");
    fireEvent.click(screen.getByRole("button", { name: "Collapse right panel" }));
    first.unmount();

    // conv_sticky_b was never visited: no saved open-state of its own, so it
    // follows the remembered collapse.
    const second = renderShell("/c/conv_sticky_b");
    expect(screen.queryByRole("complementary", { name: "Workspace" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Expand right panel" }));
    second.unmount();

    // Reopening flips the remembered state back for the next fresh session.
    renderShell("/c/conv_sticky_c");
    expect(screen.getByRole("complementary", { name: "Workspace" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Collapse right panel" })).toBeInTheDocument();
  });

  it("restores the selected rail tab per session", () => {
    // Seed conv_tabmem open on the Agents tab; on mount the rail restores that
    // tab as selected rather than falling back to Files.
    localStorage.setItem("omnigent:default-workspace-tab", "files");
    writeSessionWorkspaceState("conv_tabmem", { open: true, rightRailTab: "subagents" });
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null, home: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_tabmem", permission_level: null }]);

    renderShell("/c/conv_tabmem");

    expect(screen.getByRole("tab", { name: /Agents/i })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("tab", { name: /Files/i })).toHaveAttribute("aria-selected", "false");
  });

  it("uses the Appearance default when a session has no remembered tab", () => {
    localStorage.setItem("omnigent:default-workspace-tab", "subagents");
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null, home: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_default_tab", permission_level: null }]);

    renderShell("/c/conv_default_tab");

    expect(screen.getByRole("tab", { name: /Agents/i })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("tab", { name: /Files/i })).toHaveAttribute("aria-selected", "false");
  });

  it("disables Close other tabs while no tab is shown", async () => {
    writePinnedWorkspaceTabs([]);
    writeSessionWorkspaceState("conv_no_keeper", {
      open: true,
      rightRailTab: "changes",
      openPanels: ["changes"],
    });
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_no_keeper", permission_level: 4 }]);
    useTerminalsMock.mockReturnValue({
      terminals: [{ id: "terminal_main", name: "main", session: "u-1", running: true }],
      isLoading: false,
      error: null,
    });
    renderShell("/c/conv_no_keeper");

    // Closing the shown page leaves the shell open but shows no tab.
    fireEvent.click(screen.getByRole("button", { name: "Close Changes" }));
    // The tab, not the panel picker's entry for the same shell.
    const shellTab = () => screen.getByRole("button", { name: "main · u-1", hidden: true });
    expect(shellTab()).toHaveAttribute("aria-current", "false");

    fireEvent.pointerDown(screen.getByRole("button", { name: "Select panel" }), { button: 0 });
    const closeOthers = await screen.findByRole("menuitem", { name: "Close other tabs" });
    expect(closeOthers).toHaveAttribute("data-disabled");
    fireEvent.click(closeOthers);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(deleteTerminalMutate).not.toHaveBeenCalled();
    expect(shellTab()).toBeInTheDocument();
  });

  it("opens and closes unpinned pages through + when every page is unpinned", () => {
    writePinnedWorkspaceTabs([]);
    mockConversations([{ id: "conv_unpinned", permission_level: null }]);
    renderShell("/c/conv_unpinned");

    expect(screen.getByText("Open a Workspace tab from the + menu.")).toBeInTheDocument();
    fireEvent.pointerDown(screen.getByRole("button", { name: "Open new" }), { button: 0 });
    fireEvent.click(screen.getByRole("menuitem", { name: "Changes" }));
    expect(screen.getByRole("tab", { name: "Changes" })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByTestId("files-panel")).toHaveAttribute("data-flat-view", "true");
    expect(readSessionWorkspaceState("conv_unpinned").openPanels).toEqual(["changes"]);

    fireEvent.click(screen.getByRole("button", { name: "Close Changes" }));
    expect(screen.queryByRole("tab", { name: "Changes" })).toBeNull();
    expect(screen.getByText("Open a Workspace tab from the + menu.")).toBeInTheDocument();
    expect(readSessionWorkspaceState("conv_unpinned").rightRailTab).toBeNull();
  });

  it("closes several open page tabs in one bulk close", async () => {
    writePinnedWorkspaceTabs(["files"]);
    writeSessionWorkspaceState("conv_bulk_pages", {
      rightRailTab: "changes",
      openPanels: ["changes", "subagents"],
    });
    useEnvironmentMock.mockReturnValue({
      data: { available: true },
      isLoading: false,
    } as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_bulk_pages", permission_level: null }]);
    renderShell("/c/conv_bulk_pages");
    expect(screen.getByRole("tab", { name: "Changes" })).toHaveAttribute("aria-selected", "true");

    fireEvent.pointerDown(screen.getByRole("button", { name: "Select panel" }), { button: 0 });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Close all tabs" }));
    // Both pages close; neither survives the other's close.
    expect(screen.queryByRole("tab", { name: "Changes" })).toBeNull();
    expect(screen.queryByRole("tab", { name: "Agents" })).toBeNull();
    expect(readSessionWorkspaceState("conv_bulk_pages").openPanels ?? []).toEqual([]);
  });

  it("selects a pinned page when its workspace becomes available", () => {
    writePinnedWorkspaceTabs(["files"]);
    useEnvironmentMock.mockReturnValue({
      data: { available: false },
      isLoading: false,
    } as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_waiting_workspace", permission_level: null }]);
    renderShell("/c/conv_waiting_workspace", undefined, { rerenderable: true });
    expect(screen.getByText("Open a Workspace tab from the + menu.")).toBeInTheDocument();

    useEnvironmentMock.mockReturnValue({
      data: { available: true },
      isLoading: false,
    } as ReturnType<typeof useWorkspaceEnvironment>);
    fireEvent.click(screen.getByTestId("rerender-shell"));
    expect(screen.getByRole("tab", { name: "Files" })).toHaveAttribute("aria-selected", "true");
  });

  it("selects an available open page when the active workspace page becomes unavailable", () => {
    writePinnedWorkspaceTabs(["files"]);
    writeSessionWorkspaceState("conv_workspace_unavailable", {
      rightRailTab: "changes",
      openPanels: ["changes", "subagents"],
    });
    useEnvironmentMock.mockReturnValue({
      data: { available: true },
      isLoading: false,
    } as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_workspace_unavailable", permission_level: null }]);
    renderShell("/c/conv_workspace_unavailable", undefined, { rerenderable: true });
    expect(screen.getByRole("tab", { name: "Changes" })).toHaveAttribute("aria-selected", "true");

    useEnvironmentMock.mockReturnValue({
      data: { available: false },
      isLoading: false,
    } as ReturnType<typeof useWorkspaceEnvironment>);
    fireEvent.click(screen.getByTestId("rerender-shell"));

    expect(screen.getByRole("tab", { name: "Agents" })).toHaveAttribute("aria-selected", "true");
    expect(readSessionWorkspaceState("conv_workspace_unavailable").rightRailTab).toBe("subagents");
  });

  it("restores unpinned page tabs across session switches and reloads", () => {
    writePinnedWorkspaceTabs(["files"]);
    writeSessionWorkspaceState("conv_to", {
      rightRailTab: "changes",
      openPanels: ["changes", "subagents"],
    });
    mockConversations([
      { id: "conv_from", permission_level: null },
      { id: "conv_to", permission_level: null },
    ]);
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const first = render(
      sessionShellTree(queryClient, "/c/conv_from", <SessionNavButton to="/c/conv_to" />),
    );
    fireEvent.click(screen.getByTestId("nav-session"));
    expect(screen.getByRole("tab", { name: "Changes" })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("button", { name: "Close Agents" })).toBeInTheDocument();
    expect(readSessionWorkspaceState("conv_from").openPanels ?? []).toEqual([]);
    expect(readSessionWorkspaceState("conv_to").rightRailTab).toBe("changes");

    first.unmount();
    renderShell("/c/conv_to");
    expect(screen.getByRole("tab", { name: "Changes" })).toHaveAttribute("aria-selected", "true");
    fireEvent.click(screen.getByRole("button", { name: "Close Changes" }));
    expect(screen.getByRole("tab", { name: "Agents" })).toHaveAttribute("aria-selected", "true");
  });

  it("opens an unpinned Agents page from an explicit panel link", () => {
    writePinnedWorkspaceTabs([]);
    mockConversations([{ id: "conv_agents_link", permission_level: null }]);
    renderShell("/c/conv_agents_link?panel=agents");

    expect(screen.getByRole("tab", { name: "Agents" })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("button", { name: "Close Agents" })).toBeInTheDocument();
  });

  it.each([false, true])(
    "closes a linked file with all pages unpinned (existing page: %s)",
    (hasOpenPage) => {
      writePinnedWorkspaceTabs([]);
      if (hasOpenPage)
        writeSessionWorkspaceState("conv_file_link", {
          rightRailTab: "subagents",
          openPanels: ["subagents"],
        });
      mockConversations([{ id: "conv_file_link", permission_level: null }]);
      renderShell("/c/conv_file_link?file=README.md");

      expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute("data-path", "README.md");
      expect(screen.queryByRole("tab", { name: "Files" })).toBeNull();
      fireEvent.click(
        within(screen.getByTestId("file-viewer-inline")).getByRole("button", {
          name: /file-viewer: close/i,
        }),
      );
      if (hasOpenPage) {
        expect(screen.getByRole("tab", { name: "Agents" })).toHaveAttribute(
          "aria-selected",
          "true",
        );
      } else {
        expect(screen.getByText("Open a Workspace tab from the + menu.")).toBeInTheDocument();
      }
    },
  );

  it("preserves a remembered Browser soft tab when the outgoing Files tab becomes unavailable", () => {
    mockWideDesktop();
    vi.stubGlobal("omnigentDesktop", {
      kind: "electron",
      browserOpenOrNavigate: vi.fn(),
      setBadgeCount: vi.fn(),
    });
    try {
      writeSessionWorkspaceState("conv_from", { rightRailTab: "files" });
      writeSessionWorkspaceState("conv_to", {
        rightRailTab: "browser",
        openBrowsers: [AGENT_BROWSER_TAB_ID],
        selectedBrowserId: AGENT_BROWSER_TAB_ID,
      });
      useEnvironmentMock.mockImplementation(
        (id) =>
          ({
            data: { available: id === "conv_from", root: null, home: null },
            isLoading: false,
          }) as ReturnType<typeof useWorkspaceEnvironment>,
      );
      mockConversations([
        { id: "conv_from", permission_level: null },
        { id: "conv_to", permission_level: null },
      ]);
      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      render(sessionShellTree(qc, "/c/conv_from", <SessionNavButton to="/c/conv_to" />));
      expect(screen.getByRole("button", { name: "Files" })).toHaveAttribute("aria-pressed", "true");

      fireEvent.click(screen.getByTestId("nav-session"));

      expect(screen.getByRole("tab", { name: /Browser/i })).toHaveAttribute(
        "aria-selected",
        "true",
      );
      expect(readSessionWorkspaceState("conv_to").rightRailTab).toBe("browser");
    } finally {
      cleanup();
      vi.unstubAllGlobals();
    }
  });

  it.each([
    ["open", "closed"],
    ["closed", "open"],
  ] as const)(
    "shows the incoming session's rail state in its first frame (%s to %s)",
    (from, to) => {
      writeSessionWorkspaceState("conv_from", { open: from === "open" });
      writeSessionWorkspaceState("conv_to", { open: to === "open" });
      mockConversations([
        { id: "conv_from", permission_level: null },
        { id: "conv_to", permission_level: null },
      ]);
      const frames: string[] = [];
      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      render(
        sessionShellTree(
          qc,
          "/c/conv_from",
          <RailFirstFrameProbe frames={frames} to="/c/conv_to" />,
        ),
      );
      fireEvent.click(screen.getByTestId("nav-session"));
      expect(frames).toEqual([`conv_from:${from}`, `conv_to:${to}`]);
    },
  );

  it("shows the incoming session's rail tab and file in its first frame", () => {
    writeSessionWorkspaceState("conv_from", {
      open: true,
      rightRailTab: "files",
      openFiles: ["a.ts"],
      selectedFilePath: "a.ts",
    });
    writeSessionWorkspaceState("conv_to", { open: true, rightRailTab: "changes" });
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null, home: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([
      { id: "conv_from", permission_level: null },
      { id: "conv_to", permission_level: null },
    ]);
    const frames: string[] = [];
    const railSelection = () => {
      const tab = document.querySelector('[role="tab"][aria-selected="true"]')?.textContent;
      const file = document.querySelector('[aria-current="true"][title]')?.getAttribute("title");
      return `${tab ?? "none"},${file ?? "none"}`;
    };
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      sessionShellTree(
        qc,
        "/c/conv_from",
        <RailFirstFrameProbe frames={frames} to="/c/conv_to" snapshot={railSelection} />,
      ),
    );
    fireEvent.click(screen.getByTestId("nav-session"));
    expect(frames).toEqual(["conv_from:none,a.ts", "conv_to:Changes,none"]);
  });

  it("shows the incoming session's Chat/TUI view in its first frame", () => {
    mockConversations([
      { id: "conv_from", permission_level: null, labels: { "omnigent.ui": "terminal" } },
      { id: "conv_to", permission_level: null, labels: { "omnigent.ui": "terminal" } },
    ]);
    useTerminalsMock.mockReturnValue({
      terminals: [{ id: "terminal_claude_main", name: "claude", session: "main", running: true }],
      isLoading: false,
      error: null,
    });
    sessionStorage.setItem("omnigent.web.panel-key:conv_from", "terminal:terminal_claude_main");
    sessionStorage.setItem("omnigent.web.panel-key:conv_to", "__chat__");
    const frames: string[] = [];
    const view = () => screen.getByTestId("view-probe").getAttribute("data-view") ?? "none";
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      sessionShellTree(
        qc,
        "/c/conv_from",
        <>
          <TerminalFirstViewProbe />
          <RailFirstFrameProbe frames={frames} to="/c/conv_to" snapshot={view} />
        </>,
      ),
    );
    fireEvent.click(screen.getByTestId("nav-session"));
    expect(frames).toEqual(["conv_from:terminal", "conv_to:chat"]);
  });

  it("does not carry the outgoing session's shell focus intent to a restored shell", async () => {
    writeSessionWorkspaceState("conv_from", { open: true, openFiles: ["a.ts"] });
    writeSessionWorkspaceState("conv_to", {
      open: true,
      selectedTerminalKey: "terminal:terminal_main",
    });
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null, home: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([
      { id: "conv_from", permission_level: 4 },
      { id: "conv_to", permission_level: 4 },
    ]);
    useTerminalsMock.mockReturnValue({
      terminals: [{ id: "terminal_main", name: "main", session: "u-1", running: true }],
      isLoading: false,
      error: null,
    });
    const frames: string[] = [];
    const shellFocus = () =>
      document
        .querySelector('[data-testid="terminal-view-stub"]')
        ?.getAttribute("data-focus-on-connect") ?? "none";
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      sessionShellTree(
        qc,
        "/c/conv_from",
        <RailFirstFrameProbe frames={frames} to="/c/conv_to" snapshot={shellFocus} />,
      ),
    );
    // Focus the shell in the outgoing session, then move its slot to a file.
    fireEvent.click(screen.getByTitle("main · u-1"));
    expect(await screen.findByTestId("terminal-view-stub")).toHaveAttribute(
      "data-focus-on-connect",
      "true",
    );
    fireEvent.click(screen.getByTitle("a.ts"));
    fireEvent.click(screen.getByTestId("nav-session"));
    expect(frames).toEqual(["conv_from:none", "conv_to:false"]);
  });

  it("uses the default when navigating from Agents to a child in another tree", () => {
    localStorage.setItem("omnigent:default-workspace-tab", "changes");
    writeSessionWorkspaceState("conv_from", { rightRailTab: "subagents" });
    useSessionMock.mockImplementation((id) => ({
      session: id
        ? {
            id,
            agentId: "ag",
            agentName: null,
            runnerId: null,
            status: "idle",
            createdAt: 0,
            title: null,
            labels: {},
            items: [],
            pendingElicitations: [],
            permissionLevel: 4,
            parentSessionId: id === "conv_child" ? "conv_other_root" : null,
            subAgentName: null,
            kind: id === "conv_child" ? "sub_agent" : "default",
          }
        : null,
      isLoading: false,
      error: null,
    }));
    mockConversations([{ id: "conv_from", permission_level: null }]);
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    qc.setQueryData(["rootSessionId", "conv_child"], "conv_other_root");
    render(sessionShellTree(qc, "/c/conv_from", <SessionNavButton to="/c/conv_child" />));
    expect(screen.getByRole("tab", { name: /Agents/i })).toHaveAttribute("aria-selected", "true");

    fireEvent.click(screen.getByTestId("nav-session"));

    expect(screen.getByRole("tab", { name: /Changes/i })).toHaveAttribute("aria-selected", "true");
    expect(readSessionWorkspaceState("conv_child").rightRailTab).toBe("changes");
  });

  it("falls back to Files when Browser mode has no open soft tab", async () => {
    mockWideDesktop();
    vi.stubGlobal("omnigentDesktop", {
      kind: "electron",
      browserOpenOrNavigate: vi.fn(),
      setBadgeCount: vi.fn(),
    });
    try {
      writeSessionWorkspaceState("conv_no_browser", { rightRailTab: "browser" });
      useEnvironmentMock.mockReturnValue({
        data: { available: true, root: null, home: null },
        isLoading: false,
      } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
      mockConversations([{ id: "conv_no_browser", permission_level: null }]);

      renderShell("/c/conv_no_browser");

      expect(screen.queryByRole("tab", { name: /Browser/i })).toBeNull();
      await waitFor(() =>
        expect(screen.getByRole("button", { name: "Files" })).toHaveAttribute(
          "aria-pressed",
          "true",
        ),
      );
    } finally {
      cleanup();
      vi.unstubAllGlobals();
    }
  });

  it("restores Browser after closing a file and retains the file when its background browser closes", async () => {
    mockWideDesktop();
    vi.stubGlobal("omnigentDesktop", {
      kind: "electron",
      browserOpenOrNavigate: vi.fn(),
      browserClose: vi.fn().mockResolvedValue({ ok: true }),
      setBadgeCount: vi.fn(),
    });
    function FileOpenProbe() {
      const openFile = useFileViewer();
      return (
        <>
          <button type="button" onClick={() => openFile?.("README.md")}>
            Open cited file
          </button>
          <LocationDisplay />
        </>
      );
    }
    try {
      writeSessionWorkspaceState("conv_browser_file", {
        open: true,
        rightRailTab: "browser",
        openBrowsers: ["browser-1"],
        selectedBrowserId: "browser-1",
      });
      useEnvironmentMock.mockReturnValue({
        data: { available: true, root: null, home: null },
        isLoading: false,
      } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
      mockConversations([{ id: "conv_browser_file", permission_level: null }]);

      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      render(sessionShellTree(qc, "/c/conv_browser_file", <FileOpenProbe />));
      fireEvent.click(screen.getByRole("button", { name: "Open cited file" }));
      expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute("data-path", "README.md");
      expect(screen.getByTestId("url-params")).toHaveTextContent("file=README.md");

      fireEvent.click(
        within(screen.getByTestId("file-viewer-inline")).getByRole("button", {
          name: "file-viewer: close",
        }),
      );
      expect(screen.getByRole("tab", { name: "Browser 1" })).toHaveAttribute(
        "aria-selected",
        "true",
      );
      expect(screen.queryByTestId("file-viewer-inline")).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: "Open cited file" }));

      fireEvent.contextMenu(screen.getByTitle("README.md"));
      fireEvent.click(await screen.findByRole("menuitem", { name: "Close other tabs" }));

      await waitFor(() =>
        expect(screen.queryByRole("tab", { name: "Browser 1" })).not.toBeInTheDocument(),
      );
      expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute("data-path", "README.md");
      expect(screen.getByTestId("url-params")).toHaveTextContent("file=README.md");
    } finally {
      cleanup();
      vi.unstubAllGlobals();
    }
  });

  it("falls back to Agents when the preferred tab and Files are unavailable", () => {
    localStorage.setItem("omnigent:default-workspace-tab", "changes");
    useEnvironmentMock.mockReturnValue({
      data: { available: false, root: null, home: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_minimal", permission_level: null }]);

    renderShell("/c/conv_minimal");

    expect(screen.queryByRole("tab", { name: /Files/i })).toBeNull();
    expect(screen.queryByRole("tab", { name: /Changes/i })).toBeNull();
    expect(screen.getByRole("tab", { name: /Agents/i })).toHaveAttribute("aria-selected", "true");
  });

  it("reveals Agents from a sub-agent link even when the child's workspace was closed on a file", () => {
    sessionStorage.setItem("omnigent.web.panel-key:conv_linked_child", "terminal_main");
    writeSessionWorkspaceState("conv_linked_child", {
      open: false,
      rightRailTab: "files",
      openFiles: ["README.md"],
      selectedFilePath: "README.md",
    });
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null, home: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_linked_child", permission_level: null }]);

    renderShell("/c/conv_linked_child?panel=agents");

    expect(screen.getByRole("complementary", { name: "Workspace" })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: /Agents/i })).toHaveAttribute("aria-selected", "true");
    expect(screen.queryByTestId("file-viewer-inline")).toBeNull();
    expect(screen.getByTestId("terminals-panel")).toHaveAttribute("data-state", "closed");
  });

  it("restores the open file tabs per session (independent of the ?file= param)", () => {
    mockWideDesktop();
    // Seed conv_filemem with two open file tabs, none of which is in the URL.
    // On mount the rail restores both tabs even though no ?file= is present.
    writeSessionWorkspaceState("conv_filemem", {
      open: true,
      openFiles: ["a.ts", "b.ts"],
      selectedFilePath: "b.ts",
    });
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null, home: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_filemem", permission_level: null }]);

    renderShell("/c/conv_filemem");

    // Both remembered tabs render in the rail's file-tab strip (each tab div
    // carries title={path}), and the persisted active file drives the viewer.
    expect(screen.getByTitle("a.ts")).toBeInTheDocument();
    expect(screen.getByTitle("b.ts")).toBeInTheDocument();
    expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute("data-path", "b.ts");
    fireEvent.click(screen.getByRole("button", { name: "Agents" }));
    expect(screen.queryByTestId("file-viewer-inline")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Files" }));
    expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute("data-path", "b.ts");
    const fileTabCount = screen.getAllByTitle(/^[ab]\.ts$/).length;

    // Collapsing from the strip drops the file from the address; reopening Files restores it.
    fireEvent.click(screen.getByRole("button", { name: "Files" }));
    expect(screen.getByTestId("url-params")).not.toHaveTextContent("file=");
    fireEvent.click(screen.getByRole("button", { name: "Files" }));
    expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute("data-path", "b.ts");
    expect(screen.getByTestId("url-params")).toHaveTextContent("file=b.ts");
    expect(screen.getAllByTitle(/^[ab]\.ts$/)).toHaveLength(fileTabCount);
  });

  it.each([
    ["files", "File tree", "false"],
    ["changes", "Changed files", "true"],
  ] as const)(
    "returns from a %s file to its overview and keeps the file tab open",
    (tab, overview, flatView) => {
      mockWideDesktop();
      writeSessionWorkspaceState("conv_overview", {
        open: true,
        rightRailTab: tab,
        openFiles: ["a.ts"],
        selectedFilePath: "a.ts",
      });
      useEnvironmentMock.mockReturnValue({
        data: { available: true, root: null, home: null },
        isLoading: false,
      } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
      mockConversations([{ id: "conv_overview", permission_level: null }]);

      renderShell("/c/conv_overview");
      expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute("data-path", "a.ts");

      fireEvent.click(screen.getByRole("button", { name: overview }));

      expect(screen.queryByTestId("file-viewer-inline")).toBeNull();
      expect(screen.getByTestId("files-panel")).toHaveAttribute("data-flat-view", flatView);
      expect(screen.getByTestId("files-panel").parentElement).not.toHaveClass("invisible");
      expect(screen.getByTitle("a.ts")).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: overview })).toBeNull();
    },
  );

  it("restores the focused shell per session (switch away and back keeps its xterm)", () => {
    mockWideDesktop();
    // Tabs derive 1:1 from the live terminal list, so the strip itself needs no
    // restoring — but which shell was FOCUSED persists per session. Seed a
    // selected shell whose terminal is live and assert its tab renders and its
    // xterm is the one mounted on return.
    writeSessionWorkspaceState("conv_shellmem", {
      open: true,
      selectedTerminalKey: "terminal:terminal_bash_s1",
    });
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null, home: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    useTerminalsMock.mockReturnValue({
      terminals: [
        { id: "terminal_zsh_s2", name: "zsh", session: "s2", running: true },
        { id: "terminal_bash_s1", name: "bash", session: "s1", running: true },
      ],
      isLoading: false,
      error: null,
    });
    mockConversations([{ id: "conv_shellmem", permission_level: null }]);

    renderShell("/c/conv_shellmem");

    // The remembered tab renders in the strip (title = "name · session"), and
    // the persisted active key drives the rail's xterm (stub echoes the id).
    expect(screen.getByTitle("bash · s1")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Agents" }));
    fireEvent.click(screen.getByRole("button", { name: "More tools" }));
    fireEvent.click(screen.getByRole("button", { name: "Open Shell" }));
    expect(screen.getByTestId("terminal-view-stub")).toHaveTextContent("terminal_bash_s1");
  });

  it("maps the shell list 1:1 to tabs — an agent-spawned shell appears without the user opening it", () => {
    // Tabs derive from the live terminal list, so a shell the AGENT spawns (it
    // lands in the list via SSE) shows as its own tab with no user action and no
    // persisted state seeding it.
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null, home: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    useTerminalsMock.mockReturnValue({
      terminals: [{ id: "terminal_bash_agent", name: "bash", session: "s9", running: true }],
      isLoading: false,
      error: null,
    });
    mockConversations([{ id: "conv_1to1", permission_level: null }]);

    renderShell("/c/conv_1to1");

    expect(screen.getByTitle("bash · s9")).toBeInTheDocument();
  });

  it("drops a shell's tab when its terminal leaves the list (killed / closed)", () => {
    // The inverse of 1:1: when a terminal disappears from the list (killed via a
    // tab close, closed by the agent, or the runner emptied it), its tab — and
    // its xterm if it was active — go with it.
    writeSessionWorkspaceState("conv_gone", {
      open: true,
      selectedTerminalKey: "terminal:terminal_bash_s1",
    });
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null, home: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    useTerminalsMock.mockReturnValue({
      terminals: [{ id: "terminal_bash_s1", name: "bash", session: "s1", running: true }],
      isLoading: false,
      error: null,
    });
    mockConversations([{ id: "conv_gone", permission_level: null }]);

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const makeTree = () => sessionShellTree(qc, "/c/conv_gone");
    const { rerender } = render(makeTree());

    // Present: the shell's tab and (since it was the selected key) its xterm.
    expect(screen.getByTitle("bash · s1")).toBeInTheDocument();
    expect(screen.getByTestId("terminal-view-stub")).toHaveTextContent("terminal_bash_s1");

    // The terminal leaves the list → tab and xterm disappear.
    useTerminalsMock.mockReturnValue({ terminals: [], isLoading: false, error: null });
    rerender(makeTree());

    expect(screen.queryByTitle("bash · s1")).toBeNull();
    expect(screen.queryByTestId("terminal-view-stub")).toBeNull();
  });

  it("keeps the active shell selected across a transient empty list while loading", () => {
    // The selection-prune is gated on isLoading/error so a momentarily-empty
    // list (mid-load or an errored, non-authoritative read) can't clear the
    // restored selection: when the list resolves with the terminal, its xterm
    // is still the one shown.
    writeSessionWorkspaceState("conv_load", {
      open: true,
      selectedTerminalKey: "terminal:terminal_bash_s1",
    });
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null, home: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    useTerminalsMock.mockReturnValue({ terminals: [], isLoading: true, error: null });
    mockConversations([{ id: "conv_load", permission_level: null }]);

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const makeTree = () => sessionShellTree(qc, "/c/conv_load");
    const { rerender } = render(makeTree());

    // The list resolves with the terminal present — the restored selection was
    // preserved through the load window, so its xterm is shown.
    useTerminalsMock.mockReturnValue({
      terminals: [{ id: "terminal_bash_s1", name: "bash", session: "s1", running: true }],
      isLoading: false,
      error: null,
    });
    rerender(makeTree());

    expect(screen.getByTestId("terminal-view-stub")).toHaveTextContent("terminal_bash_s1");
  });
});

describe("Embedded REPL terminal rail inventory", () => {
  it("shows no Terminals tab when the REPL is a terminal-first SDK session's only terminal", () => {
    // The runner auto-creates terminal_tui_main (the embedded Omnigent
    // REPL) for every runner-hosted SDK session. It backs the pill's
    // Terminal view; a rail entry for it reads as a phantom "main"
    // terminal on agents (Debby/Polly) that don't run a TUI. The pill
    // must stay openable: data-terminals-available reads the FULL list.
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null, home: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    useTerminalsMock.mockReturnValue({
      terminals: [{ id: "terminal_tui_main", name: "tui", session: "main", running: true }],
      isLoading: false,
      error: null,
    });
    mockConversations([
      {
        id: "conv_sdk",
        permission_level: null,
        // Terminal-first SDK session: omnigent.ui stamped by the
        // runner's REPL auto-create, NO native wrapper label.
        labels: { "omnigent.ui": "terminal" },
      },
    ]);

    renderShell("/c/conv_sdk");

    // The phantom rail entry is the reported bug: a tab here means the
    // REPL terminal leaked back into the inventory.
    expect(screen.queryByRole("tab", { name: /Shells/i })).toBeNull();
    // The pill still sees the REPL terminal — false here would grey out
    // the Terminal pill and make the embedded REPL unreachable.
    expect(screen.getByTestId("view-probe")).toHaveAttribute("data-terminals-available", "true");
  });
});

describe("AppShell URL sync — file param", () => {
  it("restores the file viewer from the ?file= URL param on load", () => {
    // A shared link like /c/conv_abc?file=README.md should open the viewer
    // immediately, without the user having to click the file in the panel.
    writeSessionWorkspaceState("conv_abc", { openFiles: ["a.ts"] });
    mockConversations([{ id: "conv_abc", permission_level: null }]);

    renderShell("/c/conv_abc?file=README.md");

    const pushPanel = screen.getByTestId("file-viewer-inline");
    expect(screen.queryByTestId("file-viewer")).toBeNull();
    expect(pushPanel).toHaveAttribute("data-state", "open");
    expect(pushPanel).toHaveAttribute("data-path", "README.md");
    expect(screen.getByRole("complementary", { name: "Workspace" })).not.toHaveClass("md:absolute");
    expect(screen.getByRole("button", { name: "Full screen" })).toBeInTheDocument();
    // The linked file is merged into the remembered tabs and saved on mount.
    expect(readSessionWorkspaceState("conv_abc")).toMatchObject({
      openFiles: ["a.ts", "README.md"],
      selectedFilePath: "README.md",
    });
  });

  it("restores the file viewer into the desktop rail on a ?file= reload", () => {
    // Regression (E2E reload-persistence): the Subagents/Terminals
    // panels are checked before the file viewer in the rail content
    // precedence. A ?file= reload must pull the rail to Files even when the
    // Appearance default is Agents, so another panel cannot shadow the viewer.
    localStorage.setItem("omnigent:default-workspace-tab", "subagents");
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_abc", permission_level: null }]);

    renderShell("/c/conv_abc?file=README.md");

    // Desktop inline viewer shows the file; the Agents panel is not rendered.
    expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute("data-path", "README.md");
    expect(screen.queryByTestId("subagents-panel")).toBeNull();
  });

  it("does not open the file viewer for an empty ?file= URL param", () => {
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_abc", permission_level: null }]);

    renderShell("/c/conv_abc?file=");

    // Empty file params are malformed links, not real paths. They must not
    // mount FileViewer with an empty path or hide the normal Files panel.
    expect(screen.queryByTestId("file-viewer")).toBeNull();
    expect(screen.queryByTestId("file-viewer-inline")).toBeNull();
    expect(screen.getByTestId("files-panel")).toBeInTheDocument();
  });

  it("adds ?file= to the URL when a file is selected from the Files (tree) tab", () => {
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_abc", permission_level: null }]);

    // Files is the default tab — the tree scope.
    renderShell("/c/conv_abc");

    // Sanity-check: tree mode active, no file open yet.
    expect(screen.getByTestId("files-panel")).toHaveAttribute("data-flat-view", "false");

    fireEvent.click(screen.getByRole("button", { name: /files: select README.md/i }));

    // After selecting, ?file=README.md must appear in the URL.
    // Failure: the selectedFilePath sync effect did not fire (or fired with a stale
    // prev that had already lost the file param).
    expect(screen.getByTestId("url-params").textContent).toContain("file=README.md");
  });

  it("adds ?file= to the URL when a file is selected from the panel", () => {
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_abc", permission_level: null }]);

    renderShell("/c/conv_abc");

    // No file open yet — URL params should be empty.
    expect(screen.getByTestId("url-params").textContent).toBe("");

    // Files is the default tab, so the files panel is already mounted.
    fireEvent.click(screen.getByRole("button", { name: /files: select README.md/i }));

    // After selecting, ?file=README.md must appear in the URL so the link is shareable.
    // Failure: the selectedFilePath sync useEffect did not call setSearchParams.
    expect(screen.getByTestId("url-params").textContent).toContain("file=README.md");
  });

  it("removes ?file=, ?diff=, and ?comment= from the URL when the file is closed", () => {
    // Starting with all three params to prove they are all cleaned up on close.
    mockConversations([{ id: "conv_abc", permission_level: null }]);

    renderShell("/c/conv_abc?file=README.md&diff=1&comment=c1");

    const pushPanel = screen.getByTestId("file-viewer-inline");
    expect(pushPanel).toHaveAttribute("data-state", "open");

    fireEvent.click(within(pushPanel).getByRole("button", { name: /file-viewer: close/i }));

    // After closing, all file-related params must be gone.
    // Failure: the selectedFilePath sync effect did not delete diff/comment params
    // when selectedFilePath became null.
    const params = screen.getByTestId("url-params").textContent ?? "";
    expect(params).not.toContain("file=");
    expect(params).not.toContain("diff=");
    expect(params).not.toContain("comment=");
  });

  it("clears file/diff/comment params from the URL when the rail is collapsed", () => {
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_abc", permission_level: null }]);

    // Deep-link into the workspace with every rail-pointing param. conv_abc is
    // seeded open, so the rail mounts open with the params live.
    renderShell("/c/conv_abc?file=README.md&diff=1&comment=c1");

    // Sanity: the rail is open and the params survived restore.
    expect(screen.getByRole("button", { name: "Collapse right panel" })).toBeInTheDocument();
    expect(screen.getByTestId("url-params").textContent).toContain("file=README.md");

    fireEvent.click(screen.getByRole("button", { name: "Collapse right panel" }));

    // Collapsing hides the workspace, so every param that points into it is
    // stripped by the toggle's clearFileViewerUrl. Failure means a reload would
    // re-open the rail to a file the user just dismissed.
    const afterCollapse = screen.getByTestId("url-params").textContent ?? "";
    expect(afterCollapse).not.toContain("file=");
    expect(afterCollapse).not.toContain("diff=");
    expect(afterCollapse).not.toContain("comment=");

    fireEvent.click(screen.getByRole("button", { name: "Expand right panel" }));

    // Reopening rehydrates the URL from the remembered workspace state: the
    // file is re-added by the toggle. diff/comment were URL-only ephemerals, so
    // they stay gone. Failure means a reopened rail is no longer
    // reflected/shareable in the URL.
    const afterReopen = screen.getByTestId("url-params").textContent ?? "";
    expect(afterReopen).toContain("file=README.md");
    expect(afterReopen).not.toContain("diff=");
    expect(afterReopen).not.toContain("comment=");
    expect(screen.getByRole("complementary", { name: "Workspace" })).toHaveAttribute(
      "data-animate-visibility",
      "true",
    );
  });
});

describe("AppShell fullscreen file links", () => {
  beforeEach(() => {
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: "/repo" },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([
      { id: "conv_abc", permission_level: 1 },
      { id: "conv_other", permission_level: 1 },
    ]);
  });

  it("opens a linked file fullscreen even when the recipient last collapsed the workspace", () => {
    writeSessionWorkspaceState("conv_abc", { open: false });
    const path = "artifacts/report #1.html";
    renderShell(`/c/conv_abc?${new URLSearchParams({ file: path, fullscreen: "1" })}`);

    expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute("data-path", path);
    expect(screen.getByRole("complementary", { name: "Workspace" })).toHaveClass("md:absolute");
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "false");
    expect(screen.getByRole("button", { name: "Exit full screen" })).toBeInTheDocument();
  });

  it("maximizes a remembered file from a bare session URL and keeps it selected on exit", () => {
    writeSessionWorkspaceState("conv_abc", {
      open: true,
      selectedFilePath: "artifacts/report.html",
      openFiles: ["artifacts/report.html"],
    });
    renderShell("/c/conv_abc");

    expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute(
      "data-path",
      "artifacts/report.html",
    );
    expect(screen.getByTestId("url-params")).toHaveTextContent(/^$/);
    fireEvent.click(screen.getByRole("button", { name: "Full screen" }));

    expect(screen.getByRole("complementary", { name: "Workspace" })).toHaveClass("md:absolute");
    expect(screen.getByRole("button", { name: "Exit full screen" })).toBeInTheDocument();
    const params = new URLSearchParams(screen.getByTestId("url-params").textContent ?? "");
    expect(params.get("file")).toBe("artifacts/report.html");
    expect(params.get("fullscreen")).toBe("1");

    fireEvent.click(screen.getByRole("button", { name: "Exit full screen" }));

    expect(screen.getByRole("complementary", { name: "Workspace" })).not.toHaveClass("md:absolute");
    expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute(
      "data-path",
      "artifacts/report.html",
    );
    const afterExit = new URLSearchParams(screen.getByTestId("url-params").textContent ?? "");
    expect(afterExit.get("file")).toBe("artifacts/report.html");
    expect(afterExit.has("fullscreen")).toBe(false);
  });

  it("follows a fullscreen link within the current session and restores the sidebar on exit", () => {
    renderShell("/c/conv_abc?file=README.md", undefined, {
      sessionNavTo: "/c/conv_abc?file=AGENTS.md&fullscreen=1",
      dirtyFileViewer: true,
    });
    expect(screen.queryByRole("button", { name: "allow leaving" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /open sidebar/i }));
    fireEvent.click(screen.getByTestId("nav-session"));

    expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute("data-path", "README.md");
    expect(screen.getByRole("complementary", { name: "Workspace" })).not.toHaveClass("md:absolute");
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "true");
    expect(screen.getByTestId("url-params")).toHaveTextContent(/^file=README.md$/);
    fireEvent.click(screen.getByRole("button", { name: "Keep editing" }));
    expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute("data-path", "README.md");
    expect(screen.getByTestId("url-params")).toHaveTextContent(/^file=README.md$/);

    fireEvent.click(screen.getByTestId("nav-session"));
    fireEvent.keyDown(document, { code: "BracketLeft", ctrlKey: true, altKey: true });
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "false");
    fireEvent.click(screen.getByRole("button", { name: "allow leaving" }));

    expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute("data-path", "AGENTS.md");
    expect(screen.getByRole("complementary", { name: "Workspace" })).toHaveClass("md:absolute");
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "false");

    fireEvent.click(screen.getByRole("button", { name: "Exit full screen" }));

    expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute("data-path", "AGENTS.md");
    expect(screen.getByRole("complementary", { name: "Workspace" })).not.toHaveClass("md:absolute");
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "false");
    expect(screen.getByTestId("url-params")).toHaveTextContent("file=AGENTS.md");
    expect(screen.getByTestId("url-params").textContent).not.toContain("fullscreen");
  });

  it("confirms dirty edits before switching tools and restoring their remembered file", () => {
    mockWideDesktop();
    mockConversations([{ id: "conv_abc", permission_level: 4 }]);
    editableFileViewer.enabled = true;
    onTestFinished(() => {
      editableFileViewer.enabled = false;
    });
    writeSessionWorkspaceState("conv_abc", {
      open: true,
      rightRailTab: "changes",
      selectedFilePath: "AGENTS.md",
      openFiles: ["AGENTS.md", "README.md"],
    });
    renderShell("/c/conv_abc", serverInfo());
    const strip = within(screen.getByRole("toolbar", { name: "Session tools" }));
    fireEvent.click(strip.getByRole("button", { name: "Files" }));
    fireEvent.click(screen.getByRole("button", { name: "files: select README.md" }));
    fireEvent.change(screen.getByRole("textbox", { name: "File contents" }), {
      target: { value: "Unsaved changes in file A" },
    });

    fireEvent.click(strip.getByRole("button", { name: "Changes" }));

    expect(screen.getByRole("alertdialog", { name: "Unsaved edits" })).toBeVisible();
    expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute("data-path", "README.md");
    expect(strip.getByRole("button", { name: "Files" })).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(screen.getByRole("button", { name: "Keep editing" }));
    expect(screen.queryByRole("alertdialog", { name: "Unsaved edits" })).toBeNull();
    expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute("data-path", "README.md");
    expect(screen.getByRole("textbox", { name: "File contents" })).toHaveValue(
      "Unsaved changes in file A",
    );

    fireEvent.click(strip.getByRole("button", { name: "Changes" }));
    fireEvent.click(screen.getByRole("button", { name: "allow leaving" }));

    expect(screen.queryByRole("alertdialog", { name: "Unsaved edits" })).toBeNull();
    expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute("data-path", "AGENTS.md");
    expect(strip.getByRole("button", { name: "Changes" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByTestId("url-params")).toHaveTextContent("file=AGENTS.md");
  });

  it("ignores a pending file link's acceptance after navigation to another session", () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      sessionShellTree(
        client,
        "/c/conv_abc?file=README.md",
        <>
          <DirtyFileViewerProbe />
          <Link to="/c/conv_abc?file=AGENTS.md&fullscreen=1">Open shared file</Link>
          <Link to="/c/conv_other">Open other session</Link>
          <LocationDisplay />
        </>,
      ),
    );
    fireEvent.click(screen.getByRole("link", { name: "Open shared file" }));
    expect(screen.getByRole("button", { name: "allow leaving" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("link", { name: "Open other session" }));
    fireEvent.click(screen.getByRole("button", { name: "allow leaving" }));

    expect(screen.queryByTestId("file-viewer-inline")).toBeNull();
    expect(screen.getByTestId("url-params")).toHaveTextContent(/^$/);
    expect(screen.getByRole("complementary", { name: "Workspace" })).not.toHaveClass("md:absolute");
  });

  it("clears fullscreen and viewer parameters when the linked file is closed", () => {
    renderShell("/c/conv_abc", undefined, {
      sessionNavTo: "/c/conv_abc?file=AGENTS.md&fullscreen=1&diff=1&comment=c1&view=chat",
    });
    fireEvent.click(screen.getByRole("button", { name: /open sidebar/i }));
    fireEvent.click(screen.getByTestId("nav-session"));
    fireEvent.click(
      within(screen.getByTestId("file-viewer-inline")).getByRole("button", {
        name: "file-viewer: close",
      }),
    );

    expect(screen.queryByTestId("file-viewer-inline")).toBeNull();
    expect(screen.getByTestId("url-params")).toHaveTextContent(/^view=chat$/);
    expect(screen.getByRole("complementary", { name: "Workspace" })).not.toHaveClass("md:absolute");
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "true");
  });

  it("restores the sidebar and docked layout when switching away from a fullscreen file", () => {
    renderShell("/c/conv_abc?file=README.md", undefined, { sessionNavTo: "/c/conv_other" });
    fireEvent.click(screen.getByRole("button", { name: /open sidebar/i }));
    fireEvent.click(screen.getByRole("button", { name: "Full screen" }));
    expect(screen.getByTestId("url-params")).toHaveTextContent("fullscreen=1");

    fireEvent.click(screen.getByTestId("nav-session"));

    expect(screen.getByRole("complementary", { name: "Workspace" })).not.toHaveClass("md:absolute");
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "true");
    expect(screen.queryByTestId("file-viewer-inline")).toBeNull();
    expect(screen.getByTestId("url-params")).toHaveTextContent(/^$/);
  });

  it("captures the current sidebar state for later links after leaving a maximized session", () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      sessionShellTree(
        client,
        "/c/conv_abc?file=README.md",
        <>
          <Link to="/c/conv_other">Open other session</Link>
          <Link to="/c/conv_other?file=AGENTS.md&fullscreen=1">Open shared file</Link>
          <LocationDisplay />
        </>,
      ),
    );
    fireEvent.click(screen.getByRole("button", { name: /open sidebar/i }));
    fireEvent.click(screen.getByRole("button", { name: "Full screen" }));
    fireEvent.click(screen.getByRole("link", { name: "Open other session" }));
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "true");

    fireEvent.keyDown(document, { code: "BracketLeft", ctrlKey: true, altKey: true });
    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "false");
    fireEvent.click(screen.getByRole("link", { name: "Open shared file" }));
    fireEvent.click(screen.getByRole("button", { name: "Exit full screen" }));

    expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "false");
    expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute("data-path", "AGENTS.md");
  });

  it("keeps a shared file fullscreen when the link leaves Canvas for the same session", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <CapabilitiesProvider info={serverInfo({ features: { canvas: true } })}>
        {shellTree(
          client,
          "/canvas/c/conv_abc?file=README.md&fullscreen=1",
          <>
            <Route
              path="canvas/c/:conversationId"
              element={<Link to="/c/conv_abc?file=README.md&fullscreen=1">Open session link</Link>}
            />
            <Route path="c/:conversationId" element={<LocationDisplay />} />
          </>,
        )}
      </CapabilitiesProvider>,
    );
    expect(await screen.findByRole("button", { name: "Exit full screen" })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("link", { name: "Open session link" }));

    expect(screen.getByRole("button", { name: "Exit full screen" })).toBeInTheDocument();
    expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute("data-path", "README.md");
    expect(screen.getByRole("complementary", { name: "Workspace" })).toHaveClass("md:absolute");
  });

  it("ignores fullscreen without a file target", () => {
    mockConversations([{ id: "conv_abc", permission_level: null }]);
    renderShell("/c/conv_abc?fullscreen=1");

    expect(screen.queryByTestId("file-viewer-inline")).toBeNull();
    expect(screen.getByRole("complementary", { name: "Workspace" })).not.toHaveClass("md:absolute");
    fireEvent.click(screen.getByRole("button", { name: "files: select README.md" }));
    expect(screen.getByTestId("url-params")).toHaveTextContent(/^file=README.md$/);
    expect(screen.getByRole("complementary", { name: "Workspace" })).not.toHaveClass("md:absolute");
  });
});

describe("AppShell file sharing", () => {
  beforeEach(() => {
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: "/repo" },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_abc", permission_level: 4 }]);
  });

  it("shares an in-workspace absolute path as a relative file link and resets the target for session sharing", () => {
    useSessionMock.mockReturnValue({
      session: sessionSnapshot({ id: "conv_abc", workspace: "/repo" }),
      isLoading: false,
      error: null,
    });
    withWindowOrigin("https://app.example.com", () => {
      renderShell("/c/conv_abc?file=%2Frepo%2Fartifacts%2Freport.html");
      fireEvent.click(
        within(screen.getByTestId("file-viewer-inline")).getByRole("button", {
          name: "file-viewer: share",
        }),
      );

      const dialog = screen.getByRole("dialog", { name: "Share this file" });
      expect(within(dialog).getByText("artifacts/report.html")).toBeInTheDocument();
      fireEvent.click(within(dialog).getByRole("button", { name: "Done" }));
      fireEvent.click(screen.getByRole("button", { name: "Share session" }));
      expect(screen.getByRole("heading", { name: "Share this session" })).toBeInTheDocument();
      expect(screen.queryByText("artifacts/report.html")).toBeNull();
    });
  });

  it.each([
    "/outside/report.html",
    "/repo-other/report.html",
    "../report.html",
    "~/report.html",
    "C:\\report.html",
  ])("hides file sharing for paths that recipients cannot read: %s", (path) => {
    withWindowOrigin("https://app.example.com", () => {
      renderShell(`/c/conv_abc?${new URLSearchParams({ file: path })}`);
      expect(screen.queryByRole("button", { name: "file-viewer: share" })).toBeNull();
    });
  });

  it.each([1, 2, 3])("hides file sharing from a non-owner at level %i", (permissionLevel) => {
    mockConversations([{ id: "conv_abc", permission_level: permissionLevel }]);
    withWindowOrigin("https://app.example.com", () => {
      renderShell("/c/conv_abc?file=README.md");
      expect(screen.queryByRole("button", { name: "file-viewer: share" })).toBeNull();
    });
  });

  it("hides file sharing in single-user mode", () => {
    withWindowOrigin("https://app.example.com", () => {
      renderShell("/c/conv_abc?file=README.md", serverInfo({ single_user: true }));
      expect(screen.queryByRole("button", { name: "file-viewer: share" })).toBeNull();
    });
  });

  it.each([
    ["http://localhost:6767", "on", "Sharing is unavailable from a local server."],
    ["https://app.example.com", "off", "Sharing has been disabled for this Omnigent server."],
  ] as const)(
    "disables file sharing for %s with sharing mode %s",
    (origin, sharingMode, reason) => {
      withWindowOrigin(origin, () => {
        renderShell("/c/conv_abc?file=README.md", serverInfo({ sharing_mode: sharingMode }));
        const button = within(screen.getByTestId("file-viewer-inline")).getByRole("button", {
          name: "file-viewer: share",
        });
        expect(button).toBeDisabled();
        expect(button).toHaveAttribute("title", reason);
      });
    },
  );
});

describe("Files/Changes tabs drive the panel scope", () => {
  it("defaults to the Files (tree) tab with no ?view= param in the URL", () => {
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_abc", permission_level: null }]);

    renderShell("/c/conv_abc");

    // The Files tab pins the panel to the tree; no scope param is written.
    expect(screen.getByTestId("files-panel")).toHaveAttribute("data-flat-view", "false");
    expect(screen.getByRole("tab", { name: /files/i })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByTestId("url-params").textContent).not.toContain("view=");
  });

  it("shows the changed-only list on the Changes tab without touching the URL", () => {
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_abc", permission_level: null }]);

    renderShell("/c/conv_abc");

    // Radix Tabs activate on mouseDown, not click.
    fireEvent.mouseDown(screen.getByRole("tab", { name: /changes/i }));

    // Selecting Changes flips the panel to the changed-only flat list; the
    // scope is the tab, so no ?view= param is written.
    expect(screen.getByTestId("files-panel")).toHaveAttribute("data-flat-view", "true");
    expect(screen.getByTestId("url-params").textContent).not.toContain("view=");
  });

  it("restores the Changes tab per session from persisted workspace state", () => {
    // The selected tab is the scope now: a session left on Changes reopens on
    // the changed-only list.
    writeSessionWorkspaceState("conv_changesmem", { open: true, rightRailTab: "changes" });
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_changesmem", permission_level: null }]);

    renderShell("/c/conv_changesmem");

    expect(screen.getByRole("tab", { name: /changes/i })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByTestId("files-panel")).toHaveAttribute("data-flat-view", "true");
  });
});

describe("AppShell scope view — conversation redirect (stale-closure regression)", () => {
  it("keeps the URL on the current conversation when the scope view is revealed after an in-app switch", () => {
    // Regression for the "reveal the scope view → jump to a different
    // conversation" bug. AppShell is a layout route that never remounts across
    // /c/:a → /c/:b, so when showScopeView was useCallback([]) it stayed frozen
    // to AppShell's first render: its clearFileViewerUrl closed over
    // react-router's first-mount navigate, whose relative setSearchParams
    // resolves against the pathname captured then. Revealing the scope view
    // after switching sessions therefore yanked the URL back to the
    // conversation open at first mount.
    //
    // This test reproduces that exact flow: mount on conv_abc, switch in-app to
    // conv_xyz (AppShell stays mounted, carrying the stale closure), open a
    // file, close it to reveal the scope view. With the bug the pathname
    // reverts to /c/conv_abc; with the fix (showScopeView depends on
    // clearFileViewerUrl → setSearchParams → the live location) it stays on
    // /c/conv_xyz.
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([
      { id: "conv_abc", permission_level: null },
      { id: "conv_xyz", permission_level: null },
    ]);

    // Stable QueryClient + a single render so AppShell stays mounted across the
    // navigation — a remount would rebuild the callback and hide the bug.
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      sessionShellTree(
        qc,
        "/c/conv_abc",
        <>
          <SessionNavButton to="/c/conv_xyz" />
          <PathDisplay />
        </>,
      ),
    );

    // First mount is conv_abc; switch in-app to conv_xyz (no remount).
    fireEvent.click(screen.getByTestId("nav-session"));
    expect(screen.getByTestId("url-pathname").textContent).toBe("/c/conv_xyz");

    // Open a file in conv_xyz so the viewer's close has an active file to clear.
    fireEvent.click(screen.getByRole("button", { name: /files: select README\.md/i }));
    // Failure here means openFileViewer didn't set selectedFilePath.
    expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute("data-path", "README.md");

    // Close the file via the viewer — this invokes showScopeView, the callback
    // that regressed. The viewer's close is the affordance wired to it.
    fireEvent.click(
      within(screen.getByTestId("file-viewer-inline")).getByRole("button", {
        name: /file-viewer: close/i,
      }),
    );

    // The conversation segment must be unchanged: clearing the file only edits
    // query params. If this reads /c/conv_abc the stale-closure redirect is
    // back (showScopeView frozen to the first-mount navigate).
    expect(screen.getByTestId("url-pathname").textContent).toBe("/c/conv_xyz");
    // And the file params were cleared (the scope view is now active).
    expect(screen.queryByTestId("file-viewer-inline")).toBeNull();
  });
});

describe("Right-rail tab switching — file viewer close", () => {
  function setupFilesAvailable() {
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_abc", permission_level: null }]);
  }

  it("closes the open file when switching rail tabs and does not restore it on return", () => {
    // With a single Files tab there's no per-tab file stash: switching to
    // another rail tab closes the viewer, and returning to Files shows the
    // panel, not the previously open file.
    setupFilesAvailable();
    renderShell("/c/conv_abc");

    // Files is the default tab. Open README.md from the panel.
    fireEvent.click(screen.getByRole("button", { name: /files: select README\.md/i }));
    // Failure: openFileViewer did not set selectedFilePath.
    expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute("data-path", "README.md");

    // Switch to Agents (always present) — file viewer must close, its panel appears.
    fireEvent.mouseDown(screen.getByRole("tab", { name: /Agents/i }));
    // Failure: the tab-change handler did not close the viewer when leaving Files.
    expect(screen.queryByTestId("file-viewer-inline")).toBeNull();
    expect(screen.getByTestId("subagents-panel")).toBeInTheDocument();

    // Go back to Files — the panel shows, NOT the previously open file.
    fireEvent.mouseDown(screen.getByRole("tab", { name: /^Files$/i }));
    expect(screen.queryByTestId("file-viewer-inline")).toBeNull();
    expect(screen.getByTestId("files-panel")).toBeInTheDocument();
  });

  it("closes the file viewer when the user clicks the close (X) button", () => {
    setupFilesAvailable();
    renderShell("/c/conv_abc");

    fireEvent.click(screen.getByRole("button", { name: /files: select README\.md/i }));
    expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute("data-path", "README.md");

    // Explicitly close the viewer with the X button (scoped to the inline rail viewer).
    fireEvent.click(
      within(screen.getByTestId("file-viewer-inline")).getByRole("button", {
        name: /file-viewer: close/i,
      }),
    );
    // Failure: closeFileViewer did not clear selectedFilePath.
    expect(screen.queryByTestId("file-viewer-inline")).toBeNull();
    expect(screen.getByTestId("files-panel")).toBeInTheDocument();
  });
});

describe("Mobile session menu", () => {
  // The right-rail tabs have no room on a phone, so they're reached from the
  // header's single kebab, which opens each tab's content as a full-screen
  // drawer alongside the session actions. jsdom doesn't apply the `md:hidden`
  // CSS, so the trigger and its items are present regardless of viewport.

  /** Open the session-actions dropdown and return its trigger. */
  function openSessionMenu() {
    const trigger = screen.getByTestId("session-actions-menu");
    // Radix DropdownMenu opens on pointerdown, not click.
    fireEvent.pointerDown(trigger, { button: 0, ctrlKey: false });
    return trigger;
  }

  /** Capture outgoing POST /v1/sessions/:id/events retry_session requests at fetch. */
  function captureWakeRequests() {
    const wakes: { url: string; body: unknown }[] = [];
    const originalFetch = globalThis.fetch;
    vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
      const url =
        typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      if (init?.method === "POST" && /\/v1\/sessions\/[^/]+\/events(?:\?|$)/.test(url)) {
        const body = typeof init.body === "string" ? JSON.parse(init.body) : null;
        if (body?.type === "retry_session") {
          wakes.push({ url, body });
          return new Response(JSON.stringify({ ok: true }), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
      }
      return new Response(JSON.stringify({}), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });
    onTestFinished(() => {
      vi.stubGlobal("fetch", originalFetch);
    });
    return wakes;
  }

  it("lists the native session's menu entries (Terminals folds into the pill)", () => {
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([
      {
        id: "conv_native",
        permission_level: null,
        // Native sessions stamp BOTH labels: the wrapper (behavior
        // gates) and the terminal-first UI marker (presentation).
        labels: {
          "omnigent.wrapper": "claude-code-native-ui",
          "omnigent.ui": "terminal",
        },
      },
    ]);
    useTerminalsMock.mockReturnValue({
      // The vendor pane only — it is the pill's Terminal view, not a
      // shell, so the menu must not grow a Shells entry for it.
      terminals: [{ id: "terminal_claude_main", name: "claude", session: "main", running: true }],
      isLoading: false,
      error: null,
    });
    useChildSessionsMock.mockReturnValue({
      children: [
        {
          id: "conv_child_a",
          title: "researcher:auth",
          task_summary: null,
          tool: "researcher",
          session_name: "auth",
          current_task_status: "completed",
          busy: false,
          last_message_preview: null,
          pending_elicitations_count: 0,
        },
      ],
      isLoading: false,
      error: null,
    });
    renderShell("/c/conv_native");
    openSessionMenu();

    // Mirror of the desktop rail's tab strip for a native-wrapper session:
    // Files · Agents. Shells is absent because the only terminal is
    // the vendor pane (the pill's Terminal view — excluded from the shell
    // inventory) and the mocked agent declares no terminals. An unexpected
    // Shells entry means the vendor pane leaked into the inventory.
    expect(screen.getByRole("menuitem", { name: /^Files$/i })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: /Shells/i })).toBeNull();
    expect(screen.getByRole("menuitem", { name: /Agents/i })).toBeInTheDocument();
  });

  it("keeps the Terminals entry in terminal-first SDK sessions (no native wrapper)", () => {
    // Terminal-first SDK sessions (embedded Omnigent REPL, `omnigent.ui:
    // terminal` without a wrapper label) keep the rail/menu Shells entry
    // for user shells: the pill is quick access to the REPL, while the
    // rail lists the shell inventory (sans the agent's own terminal).
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([
      {
        id: "conv_native",
        permission_level: null,
        labels: { "omnigent.ui": "terminal" },
      },
    ]);
    useTerminalsMock.mockReturnValue({
      terminals: [{ id: "terminal_main", name: "claude", session: "main", running: true }],
      isLoading: false,
      error: null,
    });

    renderShell("/c/conv_native");
    openSessionMenu();

    // A missing Terminals entry here means the hide gating wrongly keys on
    // `isTerminalFirst` again instead of the native wrapper label.
    expect(screen.getByRole("menuitem", { name: /^Files$/i })).toBeInTheDocument();
    expect(screen.getByRole("menuitem", { name: /Shells/i })).toBeInTheDocument();
  });

  it("shows the Shells entry on mobile at zero shells when the agent declares shell access", () => {
    // Mobile has no tab-strip "+" menu, so the drawer is the create entry point:
    // its Shells entry shows before any shell exists (declared access), unlike
    // the desktop rail tab which gates on an existing shell. Here the only
    // terminal is the embedded REPL (excluded from the inventory), so there's
    // no shell yet — the entry must still appear.
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_sdk", permission_level: null }]);
    useTerminalsMock.mockReturnValue({
      terminals: [{ id: "terminal_tui_main", name: "tui", session: "main", running: true }],
      isLoading: false,
      error: null,
    });
    useSessionAgentMock.mockReturnValue({
      data: { id: "ag_x", name: "polly", terminals: ["zsh"] },
    } as ReturnType<typeof useSessionAgent>);

    renderShell("/c/conv_sdk");
    openSessionMenu();

    const shellsEntry = screen.getByRole("menuitem", { name: /^Shells/i });
    expect(shellsEntry).toBeInTheDocument();
    fireEvent.click(shellsEntry);

    const drawer = screen.getByTestId("shells-panel-drawer");
    expect(drawer).toHaveAttribute("data-state", "open");
    expect(within(drawer).getByTestId("inline-terminals-section")).toBeInTheDocument();
    // The drawer covers the whole phone screen; without the safe-area class
    // its header (title + Close) renders under the status bar / dynamic
    // island and the panel can't be dismissed.
    expect(drawer).toHaveClass("mobile-panel-drawer");
  });

  it("opens the Agents drawer and mounts the subagents panel", () => {
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_abc", permission_level: null }]);
    useChildSessionsMock.mockReturnValue({
      children: [
        {
          id: "conv_child_a",
          title: "researcher:auth",
          task_summary: null,
          tool: "researcher",
          session_name: "auth",
          current_task_status: "in_progress",
          busy: true,
          last_message_preview: null,
          pending_elicitations_count: 0,
        },
      ],
      isLoading: false,
      error: null,
    });

    const wakes = captureWakeRequests();
    renderShell("/c/conv_abc", undefined, { sandboxAutoWake: true });

    // Drawer starts closed and its content unmounted. Scope to the drawer:
    // the desktop rail renders its own default panel (Files), and jsdom
    // doesn't apply the rail's md:hidden.
    const drawer = screen.getByTestId("subagents-panel-drawer");
    expect(drawer).toHaveAttribute("data-state", "closed");
    expect(within(drawer).queryByTestId("subagents-panel")).toBeNull();

    openSessionMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: /Agents/i }));

    // After selecting: drawer open, panel mounted against the active id.
    // Failure: openSubagentsPanel didn't set subagentsPanelOpen, or the
    // drawer didn't mount its children while open.
    const openDrawer = screen.getByTestId("subagents-panel-drawer");
    expect(openDrawer).toHaveAttribute("data-state", "open");
    expect(within(openDrawer).getByTestId("subagents-panel")).toHaveAttribute(
      "data-conversation-id",
      "conv_abc",
    );
    expect(openDrawer).toHaveClass("mobile-panel-drawer");
    // Agents does not require the host, so it must not wake an asleep sandbox.
    expect(wakes).toHaveLength(0);
  });

  it("opens the files drawer in the tree view from the Files entry and wakes an asleep sandbox", async () => {
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_abc", permission_level: null }]);
    const wakes = captureWakeRequests();

    renderShell("/c/conv_abc", undefined, { sandboxAutoWake: true });
    expect(wakes).toHaveLength(0);

    openSessionMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: /^Files$/i }));

    // Files → drawer open pinned to the full folder tree (flatView=false).
    // Failure: openFilesPanel didn't set filesPanelOpen / the drawer scope.
    const drawer = screen.getByTestId("files-panel-drawer");
    expect(drawer).toHaveAttribute("data-state", "open");
    expect(drawer).toHaveAttribute("data-flat-view", "false");
    await waitFor(() =>
      expect(wakes).toEqual([
        {
          url: expect.stringMatching(/\/v1\/sessions\/conv_abc\/events$/),
          body: { type: "retry_session", data: {} },
        },
      ]),
    );
  });

  it("opens the files drawer in the changed-only list from the Changes entry and wakes an asleep sandbox", async () => {
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_abc", permission_level: null }]);
    const wakes = captureWakeRequests();

    renderShell("/c/conv_abc", undefined, { sandboxAutoWake: true });
    expect(wakes).toHaveLength(0);

    openSessionMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: /^Changes$/i }));

    // Changes → same drawer, pinned to the changed-files-only list
    // (flatView=true). Failure: openChangesPanel didn't set the drawer scope.
    const drawer = screen.getByTestId("files-panel-drawer");
    expect(drawer).toHaveAttribute("data-state", "open");
    expect(drawer).toHaveAttribute("data-flat-view", "true");
    await waitFor(() =>
      expect(wakes).toEqual([
        {
          url: expect.stringMatching(/\/v1\/sessions\/conv_abc\/events$/),
          body: { type: "retry_session", data: {} },
        },
      ]),
    );
  });

  it("opens the Pull Requests drawer from the mobile menu and wakes an asleep sandbox", async () => {
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_abc", permission_level: null }]);
    const wakes = captureWakeRequests();

    renderShell("/c/conv_abc", undefined, { sandboxAutoWake: true });
    expect(wakes).toHaveLength(0);

    openSessionMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: /^Pull Requests$/i }));

    const drawer = screen.getByTestId("github-panel-drawer");
    expect(drawer).toHaveAttribute("data-state", "open");
    expect(await within(drawer).findByTestId("pull-request-panel")).toHaveAttribute(
      "data-conversation-id",
      "conv_abc",
    );
    await waitFor(() =>
      expect(wakes).toEqual([
        {
          url: expect.stringMatching(/\/v1\/sessions\/conv_abc\/events$/),
          body: { type: "retry_session", data: {} },
        },
      ]),
    );
  });

  it("does not wake the sandbox from mobile Files when wake eligibility is false", () => {
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_abc", permission_level: null }]);
    const wakes = captureWakeRequests();

    renderShell("/c/conv_abc", undefined, { sandboxAutoWake: false });

    openSessionMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: /^Files$/i }));

    expect(screen.getByTestId("files-panel-drawer")).toHaveAttribute("data-state", "open");
    expect(wakes).toHaveLength(0);
  });

  it("keeps the kebab with only the Agents entry for a minimal agent", () => {
    // available:false → no files; no shells, no debug. The
    // Agents entry is unconditional (badge = 1, the main agent), so the
    // kebab still lists exactly that entry. Its absence means the
    // always-visible Agents rule regressed on mobile.
    useEnvironmentMock.mockReturnValue({
      data: { available: false, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_abc", permission_level: null }]);

    renderShell("/c/conv_abc");

    // Radix DropdownMenu opens on pointerdown, not click.
    fireEvent.pointerDown(screen.getByTestId("session-actions-menu"), {
      button: 0,
      ctrlKey: false,
    });
    expect(screen.getByRole("menuitem", { name: /Agents\s*1/i })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: /Files/i })).toBeNull();
    expect(screen.queryByRole("menuitem", { name: /Changes/i })).toBeNull();
    expect(screen.queryByRole("menuitem", { name: /Shells/i })).toBeNull();
  });
});

describe("AppShell clone/fork action", () => {
  it.each([false, true])(
    "opens a scoped recovery under a managed parent (child managed=%s)",
    (childManaged) => {
      const parent = sessionSnapshot({
        id: "conv_parent",
        labels: { "omnigent.host_type": "managed" },
      });
      const child = sessionSnapshot({
        id: "conv_side_child",
        workspace: "/missing/child",
        hostId: "host_a",
        labels: childManaged ? { "omnigent.host_type": "managed" } : {},
      });
      mockConversations([{ id: "conv_parent", permission_level: 4 }]);
      useSessionMock.mockImplementation((sessionId) => ({
        session: sessionId === child.id ? child : sessionId === parent.id ? parent : null,
        isLoading: false,
        error: null,
      }));
      useHostsMock.mockReturnValue({
        data: [{ host_id: "host_a", name: "Host A", owner: "owner", status: "online" }],
      } as ReturnType<typeof useHosts>);
      const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      render(
        sessionShellTree(
          client,
          "/c/conv_parent",
          <ConversationScopeContext.Provider value="conv_side_child">
            <ErrorBanner message="Missing directory" source="execution" code="workspace_missing" />
          </ConversationScopeContext.Provider>,
        ),
      );

      fireEvent.click(screen.getByRole("button", { name: "Continue in another directory…" }));

      expect(screen.getByRole("heading", { name: "Continue in another directory" })).toBeVisible();
      expect(screen.queryByTestId("fork-session-unavailable")).not.toBeInTheDocument();
      expect(screen.getByTestId("workspace-path-input")).toHaveValue("");
      expect(screen.getByTestId("fork-session-host-select")).toHaveTextContent("Host A");
      expect(forkSessionMock).not.toHaveBeenCalled();
    },
  );

  it("opens workspace recovery and resets it before a later normal fork", async () => {
    const source = sessionSnapshot({
      id: "conv_abc",
      title: "Missing checkout",
      workspace: "/missing/repo",
      hostId: "host_a",
    });
    mockConversations([
      { id: "conv_abc", permission_level: 4, host_id: "host_a", workspace: "/missing/repo" },
    ]);
    useSessionMock.mockReturnValue({ session: source, isLoading: false, error: null });
    useHostsMock.mockReturnValue({
      data: [{ host_id: "host_a", name: "Host A", owner: "owner", status: "online" }],
    } as ReturnType<typeof useHosts>);

    renderShell("/c/conv_abc");
    fireEvent.click(screen.getByTestId("fork-probe-recover-workspace"));
    expect(screen.getByRole("heading", { name: "Continue in another directory" })).toBeVisible();
    expect(screen.getByTestId("workspace-path-input")).toHaveValue("");
    expect(screen.getByTestId("fork-session-host-select")).toHaveTextContent("Host A");
    expect(forkSessionMock).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    fireEvent.click(screen.getByTestId("fork-probe-open"));
    expect(screen.getByRole("heading", { name: /Fork from this response/ })).toBeVisible();
    expect(screen.queryByText(/Files from the missing workspace/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId("fork-session-advanced-toggle"));
    await waitFor(() =>
      expect(screen.getByTestId("workspace-path-input")).toHaveValue("/missing/repo"),
    );
  });

  it("opens direct current-session fork openers for a managed session", () => {
    mockConversations([{ id: "conv_managed", permission_level: 4 }]);
    useSessionMock.mockReturnValue({
      session: sessionSnapshot({
        id: "conv_managed",
        labels: { "omnigent.host_type": "managed" },
      }),
      isLoading: false,
      error: null,
    });
    renderShell("/c/conv_managed");
    fireEvent.click(screen.getByTestId("fork-probe-open"));
    expect(screen.getByRole("heading", { name: /Fork from this response/ })).toBeVisible();
    expect(screen.queryByTestId("fork-session-unavailable")).not.toBeInTheDocument();
  });

  it("offers directory recovery for an Arclet session onto a connected host", () => {
    mockConversations([{ id: "conv_arclet", permission_level: 4 }]);
    useSessionMock.mockReturnValue({
      session: sessionSnapshot({
        id: "conv_arclet",
        workspace: "/missing/repo",
        hostId: "host_arclet",
        labels: { "omnigent.host_type": "managed" },
      }),
      isLoading: false,
      error: null,
    });
    const hosts = [
      {
        host_id: "host_arclet",
        name: "Arclet",
        owner: "owner",
        status: "online",
        sandbox_provider: "arclet",
      },
      { host_id: "host_laptop", name: "Laptop", owner: "owner", status: "online" },
    ];
    // Pickers never see server-managed sandbox hosts, as in fetchHosts.
    useHostsMock.mockImplementation(
      (options) =>
        ({
          data: options?.includeSandbox ? hosts : hosts.filter((h) => !h.sandbox_provider),
        }) as ReturnType<typeof useHosts>,
    );
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      sessionShellTree(
        client,
        "/c/conv_arclet",
        <ConversationScopeContext.Provider value="conv_arclet">
          <ErrorBanner message="Missing directory" source="execution" code="workspace_missing" />
        </ConversationScopeContext.Provider>,
      ),
    );

    const recover = screen.getByRole("button", { name: "Continue in another directory…" });
    expect(recover).toBeEnabled();
    fireEvent.click(recover);
    expect(screen.getByRole("heading", { name: "Continue in another directory" })).toBeVisible();
    expect(screen.queryByTestId("fork-session-unavailable")).not.toBeInTheDocument();
    const hostSelect = screen.getByTestId("fork-session-host-select");
    fireEvent.pointerDown(hostSelect, new MouseEvent("pointerdown", { bubbles: true, button: 0 }));
    fireEvent.click(hostSelect);
    // Recovery continues in an existing directory, so it offers connected hosts only.
    expect(screen.getByTestId("fork-session-host-option-host_laptop")).toBeInTheDocument();
    expect(screen.queryByTestId("fork-session-host-option-host_arclet")).not.toBeInTheDocument();
    expect(screen.queryByTestId("fork-session-sandbox-option")).not.toBeInTheDocument();
    expect(forkSessionMock).not.toHaveBeenCalled();
  });

  it("exposes canFork to a read-only collaborator on a top-level session", () => {
    // level 1 = read. A collaborator who can only view the shared session
    // must still be able to fork it into their own copy. The header/menu
    // has no Clone entry at all — the per-message "Fork from here" action
    // (ChatPage) reads ForkDialogContext.canFork, probed here.
    mockConversations([{ id: "conv_shared", permission_level: 1 }]);

    renderShell("/c/conv_shared");

    expect(screen.getByTestId("fork-probe")).toHaveAttribute("data-can-fork", "true");
  });

  it("exposes canFork on a sub-agent (child) session", () => {
    // Forking a child is how it gets promoted to a top-level session, so the
    // affordance must reach children too — they never appear in the sidebar
    // list, so the loaded snapshot is the only signal the session exists.
    mockConversations([]); // sidebar omits child rows
    useSessionMock.mockReturnValue({
      session: {
        id: "conv_child",
        agentId: "ag_x",
        agentName: null,
        runnerId: null,
        status: "idle",
        createdAt: 0,
        title: null,
        labels: {},
        items: [],
        pendingElicitations: [],
        permissionLevel: 4,
        parentSessionId: "conv_parent",
        subAgentName: null,
        kind: "sub_agent",
      },
      isLoading: false,
      error: null,
    });

    renderShell("/c/conv_child");

    // The per-message fork action shows itself off this flag.
    expect(screen.getByTestId("fork-probe")).toHaveAttribute("data-can-fork", "true");
  });

  it("opens the fork dialog (name suggested from the source title) when clicked", () => {
    mockConversations([]);
    useSessionMock.mockReturnValue({
      session: {
        id: "conv_shared",
        agentId: "ag_x",
        agentName: null,
        runnerId: null,
        status: "idle",
        createdAt: 0,
        title: "Auth refactor",
        labels: {},
        items: [],
        pendingElicitations: [],
        permissionLevel: 1,
        parentSessionId: null,
        subAgentName: null,
        kind: "default",
      },
      isLoading: false,
      error: null,
    });

    renderShell("/c/conv_shared");
    fireEvent.click(screen.getByTestId("fork-probe-open"));

    expect(screen.getByTestId("fork-session-dialog")).toBeInTheDocument();
    // Opened with a truncation point → the dialog announces a partial fork.
    expect(screen.getByText("Fork from this response")).toBeInTheDocument();
    // Name is optional and lives under Advanced now — the source-derived
    // default is a placeholder, not a prefilled value, so submitting blank
    // lets the server derive it.
    fireEvent.click(screen.getByTestId("fork-session-advanced-toggle"));
    const nameInput = screen.getByTestId("fork-session-title-input");
    expect(nameInput).toHaveValue("");
    expect(nameInput).toHaveAttribute("placeholder", "Fork of Auth refactor");
  });

  it("forks the passed side-chat source and derives dialog defaults from it", async () => {
    const parent = sessionSnapshot({
      id: "conv_parent",
      title: "Parent title",
    });
    const child = sessionSnapshot({
      ...parent,
      id: "conv_side_child",
      title: "Side chat source",
      labels: { "omnigent.side_chat": "1" },
      parentSessionId: "conv_parent",
    });
    mockConversations([{ id: "conv_parent", permission_level: 4 }]);
    useSessionMock.mockImplementation((sessionId) => ({
      session:
        sessionId === "conv_side_child" ? child : sessionId === "conv_parent" ? parent : null,
      isLoading: false,
      error: null,
    }));
    forkSessionMock.mockResolvedValue({ ...child, id: "conv_fork" });

    renderShell("/c/conv_parent");
    fireEvent.click(screen.getByTestId("fork-probe-open-scoped"));

    fireEvent.click(screen.getByTestId("fork-session-advanced-toggle"));
    expect(screen.getByTestId("fork-session-title-input")).toHaveAttribute(
      "placeholder",
      "Fork of Side chat source",
    );

    fireEvent.click(screen.getByTestId("fork-session-submit"));

    await waitFor(() => expect(forkSessionMock).toHaveBeenCalledOnce());
    expect(forkSessionMock).toHaveBeenCalledWith(
      "conv_side_child",
      expect.objectContaining({ upToResponseId: "resp_side_reply" }),
    );
  });

  it.each([
    ["web side chat", null, { "omnigent.side_chat": "1" }],
    ["codex /side child", "conv_parent", {}],
  ])(
    "uses the host session environment for a scoped %s without its own",
    async (_kind, parentSessionId, labels) => {
      const parent = sessionSnapshot({
        id: "conv_parent",
        runnerId: "runner_parent",
        title: "Parent title",
        workspace: "/repo",
        hostId: "host_a",
      });
      const child = sessionSnapshot({
        id: "conv_side_child",
        title: "Side chat source",
        labels,
        parentSessionId,
        workspace: null,
        hostId: null,
      });
      const hosts: Host[] = [
        { host_id: "host_a", name: "Host A", owner: "owner", status: "online" },
      ];
      useHostsMock.mockReturnValue({ data: hosts } as ReturnType<typeof useHosts>);
      mockConversations([
        {
          id: "conv_parent",
          permission_level: 4,
          host_id: "host_a",
          workspace: "/repo",
        },
      ]);
      useSessionMock.mockImplementation((sessionId) => ({
        session:
          sessionId === "conv_side_child" ? child : sessionId === "conv_parent" ? parent : null,
        isLoading: false,
        error: null,
      }));

      renderShell("/c/conv_parent");
      fireEvent.click(screen.getByTestId("fork-probe-open-scoped"));
      fireEvent.click(screen.getByTestId("fork-session-advanced-toggle"));

      await waitFor(() => expect(screen.getByTestId("workspace-path-input")).toHaveValue("/repo"));
      expect(screen.getByTestId("fork-session-host-select")).toHaveTextContent("Host A");
    },
  );

  it("keeps the opening host environment when navigation happens during source loading", async () => {
    let sourceLoading = true;
    const originalHost = sessionSnapshot({
      id: "conv_parent",
      workspace: "/repo/original",
      hostId: "host_a",
    });
    const newHost = sessionSnapshot({
      id: "conv_new",
      workspace: "/repo/new",
      hostId: "host_b",
    });
    const child = sessionSnapshot({
      id: "conv_side_child",
      labels: { "omnigent.side_chat": "1" },
      parentSessionId: null,
      workspace: null,
      hostId: null,
    });
    useHostsMock.mockReturnValue({
      data: [
        { host_id: "host_a", name: "Host A", owner: "owner", status: "online" },
        { host_id: "host_b", name: "Host B", owner: "owner", status: "online" },
      ],
    } as ReturnType<typeof useHosts>);
    mockConversations([
      {
        id: "conv_parent",
        permission_level: 4,
        host_id: "host_a",
        workspace: "/repo/original",
      },
      { id: "conv_new", permission_level: 4, host_id: "host_b", workspace: "/repo/new" },
    ]);
    useSessionMock.mockImplementation((sessionId) => ({
      session:
        sessionId === "conv_side_child"
          ? sourceLoading
            ? null
            : child
          : sessionId === "conv_parent"
            ? originalHost
            : sessionId === "conv_new"
              ? newHost
              : null,
      isLoading: sessionId === "conv_side_child" && sourceLoading,
      error: null,
    }));

    renderShell("/c/conv_parent", undefined, {
      rerenderable: true,
      sessionNavTo: "/c/conv_new",
    });
    fireEvent.click(screen.getByTestId("fork-probe-open-scoped"));
    expect(screen.queryByTestId("fork-session-dialog")).toBeNull();

    fireEvent.click(screen.getByTestId("nav-session"));
    sourceLoading = false;
    fireEvent.click(screen.getByTestId("rerender-shell"));
    fireEvent.click(screen.getByTestId("fork-session-advanced-toggle"));

    await waitFor(() =>
      expect(screen.getByTestId("workspace-path-input")).toHaveValue("/repo/original"),
    );
    expect(screen.getByTestId("fork-session-host-select")).toHaveTextContent("Host A");
  });

  it("mounts once after the scoped source query succeeds with source defaults", async () => {
    const sourceRequest = deferredRequest<Session>();
    const parent = sessionSnapshot({ id: "conv_parent", workspace: "/parent", hostId: "host_a" });
    const child = sessionSnapshot({
      id: "conv_side_child",
      title: "Side source",
      workspace: "/side-source",
      hostId: "host_a",
    });
    mockConversations([
      { id: "conv_parent", permission_level: 4, host_id: "host_a", workspace: "/parent" },
    ]);
    useHostsMock.mockReturnValue({
      data: [{ host_id: "host_a", name: "Host A", owner: "owner", status: "online" }],
    } as ReturnType<typeof useHosts>);
    useSessionMock.mockImplementation(realUseSession.hook);
    getSessionSlimMock.mockImplementation((sessionId) => {
      if (sessionId === "conv_parent") return Promise.resolve(parent);
      if (sessionId === "conv_side_child") return sourceRequest.promise;
      return Promise.reject(new Error(`unexpected session ${sessionId}`));
    });

    renderShell("/c/conv_parent");
    fireEvent.click(screen.getByTestId("fork-probe-open-scoped"));
    await waitFor(() =>
      expect(getSessionSlimMock).toHaveBeenCalledWith("conv_side_child", { refreshState: true }),
    );
    expect(screen.queryByTestId("fork-session-dialog")).toBeNull();

    await act(async () => sourceRequest.resolve(child));
    const mountedDialog = await screen.findByTestId("fork-session-dialog");
    fireEvent.click(screen.getByTestId("fork-session-advanced-toggle"));

    expect(screen.getByTestId("fork-session-title-input")).toHaveAttribute(
      "placeholder",
      "Fork of Side source",
    );
    await waitFor(() =>
      expect(screen.getByTestId("workspace-path-input")).toHaveValue("/side-source"),
    );
    expect(screen.getByTestId("fork-session-dialog")).toBe(mountedDialog);
    expect(getSessionSlimMock.mock.calls.filter(([id]) => id === "conv_side_child")).toHaveLength(
      1,
    );
  });

  it("shows an error without mounting an actionable form when the source query fails", async () => {
    const sourceRequest = deferredRequest<Session>();
    const parent = sessionSnapshot({ id: "conv_parent", workspace: "/parent", hostId: "host_a" });
    mockConversations([
      { id: "conv_parent", permission_level: 4, host_id: "host_a", workspace: "/parent" },
    ]);
    useSessionMock.mockImplementation(realUseSession.hook);
    getSessionSlimMock.mockImplementation((sessionId) => {
      if (sessionId === "conv_parent") return Promise.resolve(parent);
      if (sessionId === "conv_side_child") return sourceRequest.promise;
      return Promise.reject(new Error(`unexpected session ${sessionId}`));
    });

    renderShell("/c/conv_parent");
    fireEvent.click(screen.getByTestId("fork-probe-open-scoped"));
    await waitFor(() =>
      expect(getSessionSlimMock).toHaveBeenCalledWith("conv_side_child", { refreshState: true }),
    );

    await act(async () => sourceRequest.reject(new Error("source unavailable")));

    await waitFor(() => expect(screen.queryByTestId("fork-session-dialog")).toBeNull());
    expect(await screen.findByText("Couldn't load the session to fork. Try again.")).toBeVisible();
    expect(getSessionSlimMock.mock.calls.filter(([id]) => id === "conv_side_child")).toHaveLength(
      1,
    );
  });

  it("retries an errored scoped source only when the same fork is reopened", async () => {
    const firstRequest = deferredRequest<Session>();
    const retryRequest = deferredRequest<Session>();
    const parent = sessionSnapshot({ id: "conv_parent", workspace: "/parent", hostId: "host_a" });
    const child = sessionSnapshot({
      id: "conv_side_child",
      title: "Recovered side source",
      workspace: "/side-recovered",
      hostId: "host_a",
    });
    let sourceAttempts = 0;
    mockConversations([
      { id: "conv_parent", permission_level: 4, host_id: "host_a", workspace: "/parent" },
    ]);
    useHostsMock.mockReturnValue({
      data: [{ host_id: "host_a", name: "Host A", owner: "owner", status: "online" }],
    } as ReturnType<typeof useHosts>);
    useSessionMock.mockImplementation(realUseSession.hook);
    getSessionSlimMock.mockImplementation((sessionId) => {
      if (sessionId === "conv_parent") return Promise.resolve(parent);
      if (sessionId === "conv_side_child") {
        sourceAttempts += 1;
        return sourceAttempts === 1 ? firstRequest.promise : retryRequest.promise;
      }
      return Promise.reject(new Error(`unexpected session ${sessionId}`));
    });

    renderShell("/c/conv_parent");
    fireEvent.click(screen.getByTestId("fork-probe-open-scoped"));
    await waitFor(() => expect(sourceAttempts).toBe(1));
    await act(async () => firstRequest.reject(new Error("source unavailable")));

    expect(await screen.findByText("Couldn't load the session to fork. Try again.")).toBeVisible();
    expect(screen.queryByTestId("fork-session-dialog")).toBeNull();
    expect(sourceAttempts).toBe(1);

    fireEvent.click(screen.getByTestId("fork-probe-open-scoped"));
    await waitFor(() => expect(sourceAttempts).toBe(2));
    expect(screen.queryByTestId("fork-session-dialog")).toBeNull();

    await act(async () => retryRequest.resolve(child));
    await screen.findByTestId("fork-session-dialog");
    fireEvent.click(screen.getByTestId("fork-session-advanced-toggle"));
    expect(screen.getByTestId("fork-session-title-input")).toHaveAttribute(
      "placeholder",
      "Fork of Recovered side source",
    );
    await waitFor(() =>
      expect(screen.getByTestId("workspace-path-input")).toHaveValue("/side-recovered"),
    );
    expect(sourceAttempts).toBe(2);
  });

  it("preserves an edited fork dialog when a source background refetch fails", async () => {
    const backgroundRequest = deferredRequest<Session>();
    const parent = sessionSnapshot({ id: "conv_parent", workspace: "/parent", hostId: "host_a" });
    const child = sessionSnapshot({
      id: "conv_side_child",
      title: "Side source",
      workspace: "/side-source",
      hostId: "host_a",
    });
    let sourceAttempts = 0;
    mockConversations([
      { id: "conv_parent", permission_level: 4, host_id: "host_a", workspace: "/parent" },
    ]);
    useSessionMock.mockImplementation(realUseSession.hook);
    getSessionSlimMock.mockImplementation((sessionId) => {
      if (sessionId === "conv_parent") return Promise.resolve(parent);
      if (sessionId === "conv_side_child") {
        sourceAttempts += 1;
        return sourceAttempts === 1 ? Promise.resolve(child) : backgroundRequest.promise;
      }
      return Promise.reject(new Error(`unexpected session ${sessionId}`));
    });

    const { queryClient } = renderShell("/c/conv_parent");
    fireEvent.click(screen.getByTestId("fork-probe-open-scoped"));
    const mountedDialog = await screen.findByTestId("fork-session-dialog");
    fireEvent.click(screen.getByTestId("fork-session-advanced-toggle"));
    fireEvent.change(screen.getByTestId("fork-session-title-input"), {
      target: { value: "Keep this title" },
    });

    const refetch = queryClient.refetchQueries({
      queryKey: ["session", "conv_side_child"],
      exact: true,
    });
    await waitFor(() => expect(sourceAttempts).toBe(2));
    await act(async () => {
      backgroundRequest.reject(new Error("background unavailable"));
      await refetch;
    });
    await act(async () => {
      await new Promise<void>((resolve) => {
        setTimeout(resolve, 0);
      });
    });

    expect(screen.getByTestId("fork-session-dialog")).toBe(mountedDialog);
    expect(screen.getByTestId("fork-session-title-input")).toHaveValue("Keep this title");
    expect(screen.queryByText("Couldn't load the session to fork. Try again.")).toBeNull();
    expect(queryClient.getQueryData(["session", "conv_side_child"])).toBe(child);
  });

  it("reopens from source data retained after a failed background refetch", async () => {
    const backgroundRequest = deferredRequest<Session>();
    const parent = sessionSnapshot({ id: "conv_parent", workspace: "/parent", hostId: "host_a" });
    const child = sessionSnapshot({
      id: "conv_side_child",
      title: "Cached side source",
      workspace: "/cached-side-source",
      hostId: "host_a",
    });
    let sourceAttempts = 0;
    mockConversations([
      { id: "conv_parent", permission_level: 4, host_id: "host_a", workspace: "/parent" },
    ]);
    useHostsMock.mockReturnValue({
      data: [{ host_id: "host_a", name: "Host A", owner: "owner", status: "online" }],
    } as ReturnType<typeof useHosts>);
    useSessionMock.mockImplementation(realUseSession.hook);
    getSessionSlimMock.mockImplementation((sessionId) => {
      if (sessionId === "conv_parent") return Promise.resolve(parent);
      if (sessionId === "conv_side_child") {
        sourceAttempts += 1;
        return sourceAttempts === 1 ? Promise.resolve(child) : backgroundRequest.promise;
      }
      return Promise.reject(new Error(`unexpected session ${sessionId}`));
    });

    const { queryClient } = renderShell("/c/conv_parent");
    fireEvent.click(screen.getByTestId("fork-probe-open-scoped"));
    await screen.findByTestId("fork-session-dialog");

    const refetch = queryClient.refetchQueries({
      queryKey: ["session", "conv_side_child"],
      exact: true,
    });
    await waitFor(() => expect(sourceAttempts).toBe(2));
    await act(async () => {
      backgroundRequest.reject(new Error("background unavailable"));
      await refetch;
    });
    fireEvent.click(screen.getByTestId("fork-probe-open-scoped"));

    expect(queryClient.getQueryData(["session", "conv_side_child"])).toBe(child);
    expect(screen.getByTestId("fork-session-dialog")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("fork-session-advanced-toggle"));
    expect(screen.getByTestId("fork-session-title-input")).toHaveAttribute(
      "placeholder",
      "Fork of Cached side source",
    );
    await waitFor(() =>
      expect(screen.getByTestId("workspace-path-input")).toHaveValue("/cached-side-source"),
    );
  });

  it("keeps the scoped source stable while closing, then resets it for session Clone", async () => {
    // The header kebab is the desktop menu; mobile swaps in the session's own menu.
    const baseMatchMedia = window.matchMedia;
    const matchMedia = vi.spyOn(window, "matchMedia").mockImplementation((query: string) => ({
      ...baseMatchMedia(query),
      matches: query === "(min-width: 1181px)",
    }));
    onTestFinished(() => matchMedia.mockRestore());
    const parent = sessionSnapshot({ id: "conv_parent", title: "Parent title" });
    const child = sessionSnapshot({ id: "conv_side_child", title: "Side chat source" });
    mockConversations([{ id: "conv_parent", permission_level: 4 }]);
    useSessionMock.mockImplementation((sessionId) => ({
      session:
        sessionId === "conv_side_child" ? child : sessionId === "conv_parent" ? parent : null,
      isLoading: false,
      error: null,
    }));
    forkSessionMock.mockResolvedValue({ ...parent, id: "conv_fork" });

    renderShell("/c/conv_parent");
    fireEvent.click(screen.getByTestId("fork-probe-open-scoped"));
    useSessionMock.mockClear();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));

    expect(useSessionMock).toHaveBeenCalledWith("conv_side_child");
    fireEvent.pointerDown(screen.getByTestId("session-actions-menu"), {
      button: 0,
      ctrlKey: false,
    });
    fireEvent.click(screen.getByRole("menuitem", { name: "Fork" }));
    fireEvent.click(screen.getByTestId("fork-session-submit"));

    await waitFor(() => expect(forkSessionMock).toHaveBeenCalledOnce());
    expect(forkSessionMock).toHaveBeenCalledWith(
      "conv_parent",
      expect.objectContaining({ upToResponseId: undefined }),
    );
  });

  it("offers host + directory when forking a child, taken from its parent", () => {
    // A sub-agent records no workspace or host of its own, so without the
    // parent's the dialog drops to its no-directory mode and the promoted
    // session lands unbound — a different, smaller dialog than every other
    // session's fork.
    mockConversations([
      { id: "conv_parent", permission_level: 4, host_id: "host_a", workspace: "/repo" },
    ]);
    useSessionMock.mockReturnValue({
      session: {
        id: "conv_child",
        agentId: "ag_x",
        agentName: null,
        runnerId: null,
        status: "idle",
        createdAt: 0,
        title: null,
        labels: {},
        items: [],
        pendingElicitations: [],
        permissionLevel: 4,
        parentSessionId: "conv_parent",
        subAgentName: null,
        kind: "sub_agent",
        workspace: null,
        hostId: null,
      },
      isLoading: false,
      error: null,
    });

    renderShell("/c/conv_child");
    fireEvent.click(screen.getByTestId("fork-probe-open"));

    const dialog = screen.getByTestId("fork-session-dialog");
    expect(within(dialog).getByText("Host")).toBeInTheDocument();
    // "Clone" alone is the no-directory form: the fork would be created
    // unbound instead of started on a host.
    expect(within(dialog).getByRole("button", { name: "Clone & start" })).toBeInTheDocument();
  });
});

describe("AppShell share action", () => {
  it("passes the conversation workspace to the Share dialog before the snapshot loads", () => {
    withWindowOrigin("https://app.example.com", () => {
      mockConversations([{ id: "conv_home", permission_level: 4, workspace: "/home/alice" }]);
      renderShell("/c/conv_home", serverInfo({ sharing_mode: "restricted_read_only" }));
      fireEvent.click(screen.getByRole("button", { name: /share session/i }));
      expect(
        screen.getByText(/This session's working directory \(a home or root directory\)/),
      ).toBeInTheDocument();
      expect(
        screen.getByText(
          "This server allows read-only sharing, so people can only be added as Viewers.",
        ),
      ).toBeInTheDocument();
      expect(screen.getByRole("button", { name: /^invite$/i })).toBeInTheDocument();
    });
  });

  it("shows the Share button to an owner of a top-level session", () => {
    // permission_level 4 = owner. Share is owner-only; a top-level session
    // the viewer owns can be shared. (A multi-user owner's list row carries
    // level 4; null only occurs in single-user mode, where Share is hidden.)
    withWindowOrigin("https://app.example.com", () => {
      mockConversations([{ id: "conv_top", permission_level: 4 }]);

      renderShell("/c/conv_top");

      const shareButton = screen.getByRole("button", { name: /share session/i });
      expect(shareButton).toBeInTheDocument();
      expect(shareButton).toBeEnabled();
    });
  });

  it("disables the Share button when the server is local", () => {
    withWindowOrigin("http://localhost:6767", () => {
      mockConversations([{ id: "conv_top", permission_level: 4 }]);

      renderShell("/c/conv_top");

      const shareButton = screen.getByRole("button", { name: /share session/i });
      expect(shareButton).toBeDisabled();
      expect(
        screen.getByLabelText(
          "Share session disabled: Sharing is unavailable from a local server.",
        ),
      ).toBeInTheDocument();
      expect(shareButton).toHaveAttribute("title", "Sharing is unavailable from a local server.");
    });
  });

  it("disables the Share button when the server reports sharing_mode off", () => {
    // Non-local origin isolates the reason to the server policy (not the
    // local-server path), so the tooltip must be the sharing-off message.
    withWindowOrigin("https://app.example.com", () => {
      mockConversations([{ id: "conv_top", permission_level: 4 }]);

      renderShell("/c/conv_top", serverInfo({ sharing_mode: "off" }));

      const shareButton = screen.getByRole("button", { name: /share session/i });
      expect(shareButton).toBeDisabled();
      expect(shareButton).toHaveAttribute(
        "title",
        "Sharing has been disabled for this Omnigent server.",
      );
    });
  });

  it("hides the Share button entirely in single-user mode", () => {
    // Non-local origin isolates the single-user gate from the local-server
    // path. The explicit single_user marker (not just accounts-off/no-login,
    // which a multi-user header deploy also reports) means no other users to
    // share with, so the button is removed — not disabled like the
    // local-server / sharing-off cases.
    withWindowOrigin("https://app.example.com", () => {
      mockConversations([{ id: "conv_top", permission_level: null }]);

      renderShell("/c/conv_top", serverInfo({ single_user: true }));

      expect(screen.queryByRole("button", { name: /share session/i })).toBeNull();
    });
  });

  it("keeps the Share button on a multi-user header-auth deploy (not single_user)", () => {
    // Header-auth multi-user (SSO proxy): accounts off AND no login_url, same
    // shape as single-user, but single_user is false — the button must stay.
    // This is the regression the single_user signal fixes.
    withWindowOrigin("https://app.example.com", () => {
      mockConversations([{ id: "conv_top", permission_level: 4 }]);

      renderShell("/c/conv_top", serverInfo({ single_user: false }));

      const shareButton = screen.getByRole("button", { name: /share session/i });
      expect(shareButton).toBeInTheDocument();
      expect(shareButton).toBeEnabled();
    });
  });

  it("keeps the Share button enabled when sharing_mode is read_only", () => {
    // read_only still permits (read) grants, so the affordance stays live —
    // the modal caps the level, the button is not disabled.
    withWindowOrigin("https://app.example.com", () => {
      mockConversations([{ id: "conv_top", permission_level: 4 }]);

      renderShell("/c/conv_top", serverInfo({ sharing_mode: "read_only" }));

      const shareButton = screen.getByRole("button", { name: /share session/i });
      expect(shareButton).toBeEnabled();
    });
  });

  it("hides the Share button on a sub-agent (child) session", () => {
    // The server rejects sharing a sub-agent session (children inherit the
    // parent's grants), so the affordance is suppressed for children even
    // for an owner-level viewer (parentSessionId set on the snapshot).
    mockConversations([]); // sidebar omits child rows
    useSessionMock.mockReturnValue({
      session: {
        id: "conv_child",
        agentId: "ag_x",
        agentName: null,
        runnerId: null,
        status: "idle",
        createdAt: 0,
        title: null,
        labels: {},
        items: [],
        pendingElicitations: [],
        permissionLevel: 4,
        parentSessionId: "conv_parent",
        subAgentName: null,
        kind: "sub_agent",
      },
      isLoading: false,
      error: null,
    });

    renderShell("/c/conv_child");

    expect(screen.queryByRole("button", { name: /share session/i })).toBeNull();
  });

  it("hides Share while the snapshot is still loading (no flicker on child nav)", () => {
    // Regression: navigating into a child loads its snapshot async. The row
    // is absent from the sidebar (children omitted) AND the snapshot hasn't
    // resolved, so we don't yet know it's a child. Gating on the absence of a
    // child marker rendered Share here, then yanked it once parentSessionId
    // arrived — a flicker. Share must stay hidden until the session is *known*
    // top-level (in the sidebar list, or a resolved snapshot with no parent).
    mockConversations([]); // sidebar omits the child row
    useSessionMock.mockReturnValue({ session: null, isLoading: true, error: null });

    renderShell("/c/conv_child");

    expect(screen.queryByRole("button", { name: /share session/i })).toBeNull();
    expect(screen.queryByRole("button", { name: /clone session/i })).toBeNull();
  });
});

describe("Mobile header actions menu", () => {
  // On mobile (`< md`) the Share / Fork / Agent-info buttons collapse
  // into a single three-dot "Session actions" menu, gated by the same
  // permission booleans as the desktop buttons. jsdom doesn't apply the
  // responsive CSS, so both the desktop buttons and the mobile trigger are in
  // the DOM here — we assert on the menu's testid'd trigger and its menuitems
  // (which carry distinct `mobile-*` testids so they never collide with the
  // desktop buttons' `*-header` testids).

  /** An agent with one MCP server and one policy → agent-info affordance shown. */
  const agentWithInfo: Agent = {
    id: "ag_info",
    name: "hello_world",
    description: "A friendly agent",
    mcp_servers: [{ name: "files", transport: "stdio" }],
    policies: [{ name: "block_long_sleep", type: "function", on: ["tool_call"] }],
  };

  /** Open the three-dot menu (Radix opens on pointerdown, not click). */
  function openActionsMenu() {
    const trigger = screen.getByTestId("session-actions-menu");
    fireEvent.pointerDown(trigger, { button: 0, ctrlKey: false });
    return trigger;
  }

  it("offers Share and Fork for an owner of a top-level session", () => {
    withWindowOrigin("https://app.example.com", () => {
      mockConversations([
        {
          id: "conv_host",
          permission_level: 4,
          labels: {},
          host_id: "host_a1b2",
          runner_id: "runner_token_abc",
        },
      ]);

      renderShell("/c/conv_host");
      openActionsMenu();

      // Menu labels drop the redundant "session" suffix (most entries relate to
      // the session), so match the bare verbs.
      const shareItem = screen.getByRole("menuitem", { name: /^share$/i });
      expect(shareItem).toBeInTheDocument();
      expect(shareItem).not.toHaveAttribute("data-disabled");
      expect(screen.getByRole("menuitem", { name: /^fork$/i })).toBeInTheDocument();
      // Agent info is always available (policies section is shown for any session).
      expect(screen.getByRole("menuitem", { name: /agent info/i })).toBeInTheDocument();
      // Stop session is not a header action — it lives in the sidebar row's kebab.
      expect(screen.queryByRole("menuitem", { name: /^stop$/i })).toBeNull();
    });
  });

  it("disables the mobile Share item when the server is local", () => {
    withWindowOrigin("http://127.0.0.1:6767", () => {
      mockConversations([{ id: "conv_host", permission_level: 4, labels: {} }]);

      renderShell("/c/conv_host");
      openActionsMenu();

      expect(screen.getByRole("menuitem", { name: /^share$/i })).toHaveAttribute("data-disabled");
    });
  });

  it.each([
    [1, "read"],
    [5, "comment"],
  ])("offers no Share to a level-%d (%s) collaborator", (permissionLevel) => {
    // Read and comment can fork but not share (manage or owner only). Comment
    // (5) is numerically above owner, so a `>=` check would wrongly allow it.
    mockConversations([{ id: "conv_shared", permission_level: permissionLevel }]);

    renderShell("/c/conv_shared");
    openActionsMenu();

    expect(screen.queryByRole("menuitem", { name: /^share$/i })).toBeNull();
    expect(screen.getByRole("menuitem", { name: /^fork$/i })).toBeInTheDocument();
  });

  it("shows the Agent info entry when the agent has tools or policies", () => {
    mockConversations([{ id: "conv_abc", permission_level: 1 }]);
    useSessionAgentMock.mockReturnValue({ data: agentWithInfo } as ReturnType<
      typeof useSessionAgent
    >);

    renderShell("/c/conv_abc");
    openActionsMenu();

    expect(screen.getByRole("menuitem", { name: /agent info/i })).toBeInTheDocument();
  });

  it("opens the agent-info dialog with the agent's tools", () => {
    mockConversations([{ id: "conv_abc", permission_level: 1 }]);
    useSessionAgentMock.mockReturnValue({ data: agentWithInfo } as ReturnType<
      typeof useSessionAgent
    >);

    renderShell("/c/conv_abc");
    openActionsMenu();
    // onSelect closes the menu and flips agentInfoOpen → the dialog mounts.
    fireEvent.click(screen.getByRole("menuitem", { name: /agent info/i }));

    const dialog = screen.getByRole("dialog");
    // The extracted AgentInfoContent renders the server names.
    expect(within(dialog).getByText("files")).toBeInTheDocument();
  });

  it("shows Fork and Agent info for a read-only child session", () => {
    // A child session at level 1 can be forked but not shared. Agent info
    // remains available because policies are always accessible.
    mockConversations([]);
    useSessionMock.mockReturnValue({
      session: {
        id: "conv_child",
        agentId: "ag_x",
        agentName: null,
        runnerId: null,
        status: "idle",
        createdAt: 0,
        title: null,
        labels: {},
        items: [],
        pendingElicitations: [],
        permissionLevel: 1,
        parentSessionId: "conv_parent",
        subAgentName: null,
        kind: "sub_agent",
      },
      isLoading: false,
      error: null,
    });

    renderShell("/c/conv_child");
    openActionsMenu();

    // Child session: policy/tools info and Fork remain available, while
    // owner-only actions stay hidden.
    expect(screen.getByRole("menuitem", { name: /agent info/i })).toBeInTheDocument();
    expect(screen.getByRole("menuitem", { name: /^fork$/i })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: /^share$/i })).toBeNull();
    expect(screen.queryByRole("menuitem", { name: /^resume$/i })).toBeNull();
  });
});

describe("Terminal-first shells — opening a shell from the mobile drawer", () => {
  function openSessionMenu() {
    const trigger = screen.getByTestId("session-actions-menu");
    fireEvent.pointerDown(trigger, { button: 0, ctrlKey: false });
    return trigger;
  }

  it("keeps the tapped shell as the terminal-view target", () => {
    // Terminal-first sessions render the terminal inline in main, and opening a
    // shell also writes `?view=terminal`. That param names only the surface, so
    // re-deriving the target from it sent the user to the agent's pane — the
    // chat's Terminal view — instead of the shell they tapped.
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([
      { id: "conv_native", permission_level: null, labels: { "omnigent.ui": "terminal" } },
    ]);
    useTerminalsMock.mockReturnValue({
      terminals: [
        { id: "terminal_tui_main", name: "tui", session: "main", running: true },
        { id: "terminal_main", name: "zsh", session: "main", running: true },
      ],
      isLoading: false,
      error: null,
    });
    useSessionAgentMock.mockReturnValue({
      data: { id: "ag_x", name: "polly", terminals: ["zsh"] },
    } as ReturnType<typeof useSessionAgent>);

    renderShell("/c/conv_native");
    openSessionMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: /^Shells/i }));

    const drawer = screen.getByTestId("shells-panel-drawer");
    expect(drawer).toHaveAttribute("data-state", "open");
    fireEvent.click(within(drawer).getByRole("button", { name: /rail: open terminal/i }));

    // Drawer dismissed, terminal surface showing the tapped shell — not
    // `terminal:terminal_tui_main`, the agent pane.
    expect(screen.getByTestId("shells-panel-drawer")).toHaveAttribute("data-state", "closed");
    const probe = screen.getByTestId("view-probe");
    expect(probe).toHaveAttribute("data-view", "terminal");
    expect(probe).toHaveAttribute("data-terminal-view-key", "terminal:terminal_main");
  });

  it("hands a Claude Code draft over only between Chat and the agent's terminal", () => {
    handOffClaudeDraftMock.mockClear();
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([
      {
        id: "conv_native",
        permission_level: null,
        labels: { "omnigent.ui": "terminal", "omnigent.wrapper": "claude-code-native-ui" },
      },
    ]);
    useTerminalsMock.mockReturnValue({
      terminals: [
        { id: "terminal_claude_main", name: "claude", session: "main", running: true },
        { id: "terminal_main", name: "zsh", session: "main", running: true },
      ],
      isLoading: false,
      error: null,
    });
    useSessionAgentMock.mockReturnValue({
      data: { id: "ag_x", name: "polly", terminals: ["zsh"] },
    } as ReturnType<typeof useSessionAgent>);
    renderShell("/c/conv_native");
    const clickProbe = (name: "Chat" | "Terminal") =>
      fireEvent.click(within(screen.getByTestId("view-probe")).getByRole("button", { name }));

    clickProbe("Terminal");
    clickProbe("Terminal");
    clickProbe("Chat");
    expect(handOffClaudeDraftMock.mock.calls).toEqual([
      ["conv_native", "terminal"],
      ["conv_native", "chat"],
    ]);

    const openUserShell = () => {
      openSessionMenu();
      fireEvent.click(screen.getByRole("menuitem", { name: /^Shells/i }));
      const drawer = screen.getByTestId("shells-panel-drawer");
      fireEvent.click(within(drawer).getByRole("button", { name: /rail: open terminal/i }));
      expect(screen.getByTestId("view-probe")).toHaveAttribute(
        "data-terminal-view-key",
        "terminal:terminal_main",
      );
    };
    openUserShell();
    clickProbe("Chat");
    expect(handOffClaudeDraftMock).toHaveBeenCalledTimes(2);

    openUserShell();
    clickProbe("Terminal");
    expect(screen.getByTestId("view-probe")).toHaveAttribute(
      "data-terminal-view-key",
      "terminal:terminal_claude_main",
    );
    expect(handOffClaudeDraftMock.mock.calls.slice(2)).toEqual([["conv_native", "terminal"]]);
  });

  it("still opens the agent pane for a bare ?view=terminal deep link", () => {
    // No stored target: the param alone must land on the agent's terminal.
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([
      { id: "conv_native", permission_level: null, labels: { "omnigent.ui": "terminal" } },
    ]);
    useTerminalsMock.mockReturnValue({
      terminals: [
        { id: "terminal_tui_main", name: "tui", session: "main", running: true },
        { id: "terminal_main", name: "zsh", session: "main", running: true },
      ],
      isLoading: false,
      error: null,
    });

    renderShell("/c/conv_native?view=terminal");

    const probe = screen.getByTestId("view-probe");
    expect(probe).toHaveAttribute("data-view", "terminal");
    expect(probe).toHaveAttribute("data-terminal-view-key", "terminal:terminal_tui_main");
  });
});

describe("file navigation request precedence", () => {
  function NavigationProbe() {
    const openFile = useFileViewer();
    return (
      <>
        <button type="button" onClick={() => openFile?.("README.md", { line: 100, column: 7 })}>
          Cite README
        </button>
        <button type="button" onClick={() => openFile?.("README.md")}>
          Open README
        </button>
        <button type="button" onClick={() => openFile?.("AGENTS.md", { line: 200, column: 3 })}>
          Cite AGENTS
        </button>
        <button
          type="button"
          onClick={() => openFile?.("AGENTS.md", { line: 10, column: 2, endLine: 14 })}
        >
          Cite AGENTS range
        </button>
        <button type="button" onClick={() => openFile?.("AGENTS.md", { line: 10, endLine: 10 })}>
          Cite AGENTS empty range
        </button>
      </>
    );
  }

  function renderNavigationShell(routing = reactRouterRouting, search = "") {
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    mockConversations([{ id: "conv_abc", permission_level: null }]);
    return render(
      <QueryClientProvider
        client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
      >
        <TooltipProvider>
          <MemoryRouter initialEntries={[`/c/conv_abc${search}`]}>
            <RoutingProvider value={routing}>
              <SidebarDataProvider>
                <Routes>
                  <Route element={<AppShell />}>
                    <Route
                      path="c/:conversationId"
                      element={
                        <>
                          <NavigationProbe />
                          <LocationDisplay />
                        </>
                      }
                    />
                  </Route>
                </Routes>
              </SidebarDataProvider>
            </RoutingProvider>
          </MemoryRouter>
        </TooltipProvider>
      </QueryClientProvider>,
    );
  }

  it("a plain open suppresses stale URL coordinates before the router catches up", () => {
    let deferred = false;
    const pending: (() => void)[] = [];
    const routing: RoutingApi = {
      ...reactRouterRouting,
      useSearchParams(defaultInit) {
        const [params, setParams] = useSearchParams(defaultInit);
        const setDeferredParams = useCallback<typeof setParams>(
          (next, options) => {
            if (deferred) pending.push(() => setParams(next, options));
            else setParams(next, options);
          },
          [setParams],
        );
        return [params, setDeferredParams];
      },
    };
    renderNavigationShell(routing);
    fireEvent.click(screen.getByRole("button", { name: "Cite README" }));
    expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute("data-line", "100");
    expect(screen.getByTestId("url-params")).toHaveTextContent("line=100");

    deferred = true;
    fireEvent.click(screen.getByRole("button", { name: "Open README" }));
    expect(screen.getByTestId("url-params")).toHaveTextContent("line=100");
    expect(screen.getByTestId("file-viewer-inline")).not.toHaveAttribute("data-line");
    expect(screen.getByTestId("file-viewer-inline")).not.toHaveAttribute("data-column");

    deferred = false;
    act(() => {
      for (const update of pending.splice(0)) update();
    });
    expect(screen.getByTestId("url-params")).not.toHaveTextContent("line=");
    expect(screen.getByTestId("url-params")).not.toHaveTextContent("column=");
    fireEvent.click(screen.getByRole("button", { name: "Cite README" }));
    expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute("data-line", "100");
  });

  it("initial URL citations still work until an explicit plain open overrides them", () => {
    renderNavigationShell(reactRouterRouting, "?file=README.md&line=100&column=7");
    expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute("data-line", "100");
    expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute("data-column", "7");
    fireEvent.click(screen.getByRole("button", { name: "Open README" }));
    expect(screen.getByTestId("file-viewer-inline")).not.toHaveAttribute("data-line");
  });

  it("carries a cited line range through the URL and drops it for a single-line citation", () => {
    renderNavigationShell();
    fireEvent.click(screen.getByRole("button", { name: "Cite AGENTS range" }));
    const viewer = screen.getByTestId("file-viewer-inline");
    expect(viewer).toHaveAttribute("data-line", "10");
    expect(viewer).toHaveAttribute("data-end-line", "14");
    expect(screen.getByTestId("url-params")).toHaveTextContent("endLine=14");

    fireEvent.click(screen.getByRole("button", { name: "Cite AGENTS" }));
    expect(screen.getByTestId("file-viewer-inline")).not.toHaveAttribute("data-end-line");
    expect(screen.getByTestId("url-params")).not.toHaveTextContent("endLine=");
  });

  it("drops an end line that does not follow the cited line", () => {
    renderNavigationShell();
    fireEvent.click(screen.getByRole("button", { name: "Cite AGENTS empty range" }));
    expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute("data-line", "10");
    expect(screen.getByTestId("file-viewer-inline")).not.toHaveAttribute("data-end-line");
    expect(screen.getByTestId("url-params")).not.toHaveTextContent("endLine=");
  });

  it("opens an initial URL range citation and ignores an end before its start or without a start line", () => {
    const { unmount } = renderNavigationShell(
      reactRouterRouting,
      "?file=README.md&line=100&endLine=104",
    );
    expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute("data-end-line", "104");
    unmount();

    const { unmount: unmountBackwards } = renderNavigationShell(
      reactRouterRouting,
      "?file=README.md&line=100&endLine=90",
    );
    expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute("data-line", "100");
    expect(screen.getByTestId("file-viewer-inline")).not.toHaveAttribute("data-end-line");
    unmountBackwards();

    renderNavigationShell(reactRouterRouting, "?file=README.md&endLine=104");
    expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute("data-path", "README.md");
    expect(screen.getByTestId("file-viewer-inline")).not.toHaveAttribute("data-line");
    expect(screen.getByTestId("file-viewer-inline")).not.toHaveAttribute("data-end-line");
  });

  it("closing the active file clears both coordinates before selecting its neighbor", () => {
    renderNavigationShell();
    fireEvent.click(screen.getByRole("button", { name: "Cite README" }));
    fireEvent.click(screen.getByRole("button", { name: "Cite AGENTS range" }));
    fireEvent.click(screen.getByRole("button", { name: "Close AGENTS.md" }));
    expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute("data-path", "README.md");
    expect(screen.getByTestId("file-viewer-inline")).not.toHaveAttribute("data-line");
    expect(screen.getByTestId("url-params")).not.toHaveTextContent("line=");
    expect(screen.getByTestId("url-params")).not.toHaveTextContent("column=");
    expect(screen.getByTestId("url-params")).not.toHaveTextContent("endLine=");
  });
});

describe("AppShell design-mode submission", () => {
  let submit: (payload: {
    conversationId: string;
    id: number;
    element: { tag: string; id: string };
    prompt: string;
  }) => void;
  let select: (payload: { conversationId: string; screenshot: string }) => void;
  const send = vi.fn().mockResolvedValue(undefined);
  const enqueueMessage = vi.fn();
  const signal = vi.fn().mockResolvedValue({ ok: true });
  let chat: ReturnType<typeof useChatStore.getState>;
  let restoreGetState: () => void;

  beforeEach(() => {
    chat = { ...useChatStore.getState() };
    const getState = vi.spyOn(useChatStore, "getState").mockImplementation(() => chat);
    restoreGetState = () => getState.mockRestore();
    send.mockClear();
    enqueueMessage.mockClear();
    // Model pending queue state; real-store and desktop tests cover draining.
    enqueueMessage.mockImplementation((text: string, files?: File[]) => {
      if (chat.conversationId === null) throw new Error("Expected a bound test conversation");
      chat.queuedMessages.push({
        queueId: `queued_${chat.queuedMessages.length}`,
        conversationId: chat.conversationId,
        text,
        files,
      });
    });
    signal.mockClear();
    vi.stubGlobal("omnigentDesktop", {
      kind: "electron",
      browserOpenOrNavigate: vi.fn(),
      setBadgeCount: vi.fn(),
      onBrowserElementSelected: (cb: typeof select) => {
        select = cb;
        return () => {};
      },
      onBrowserElementPromptSubmit: (cb: typeof submit) => {
        submit = cb;
        return () => {};
      },
      browserSignalDesignResult: signal,
    });
    mockConversations([{ id: "conv_design", permission_level: null }]);
    useSessionAgentMock.mockReturnValue({ data: { id: "agent_design" } } as ReturnType<
      typeof useSessionAgent
    >);
    Object.assign(chat, {
      conversationId: "conv_design",
      boundAgentId: "agent_design",
      queuedMessages: [],
      status: "streaming",
      sessionStatus: "running",
      send,
      enqueueMessage,
    });
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    restoreGetState();
  });

  function submitInstruction(prompt = "Use a week picker.", viewId = "conv_design") {
    act(() => {
      select({ conversationId: viewId, screenshot: "data:image/png;base64,AQID" });
      submit({
        conversationId: viewId,
        id: 1,
        element: { tag: "input", id: "#period" },
        prompt,
      });
    });
  }

  it.each([
    { preference: null, busy: true, backlog: false, queued: false },
    { preference: "false", busy: true, backlog: false, queued: true },
    { preference: "true", busy: true, backlog: false, queued: false },
    { preference: "true", busy: true, backlog: true, queued: true },
    { preference: null, busy: false, backlog: false, queued: false },
  ])("routes with $preference always-steer, busy=$busy, backlog=$backlog", async (test) => {
    if (test.preference !== null) localStorage.setItem("omnigent:always-steer", test.preference);
    Object.assign(chat, {
      status: test.busy ? "streaming" : "idle",
      sessionStatus: test.busy ? "running" : "idle",
      queuedMessages: test.backlog
        ? [{ queueId: "earlier", conversationId: "conv_design", text: "Earlier change" }]
        : [],
    });
    renderShell("/c/conv_design");
    submitInstruction();

    const dispatched = test.queued ? enqueueMessage : send;
    expect(dispatched).toHaveBeenCalledTimes(1);
    expect(test.queued ? send : enqueueMessage).not.toHaveBeenCalled();
    const args = dispatched.mock.calls[0];
    expect(args[0]).toContain("Use a week picker.");
    expect(args[0]).toContain("CSS selector: #period");
    const files = args[test.queued ? 1 : 2] as File[];
    expect(files).toHaveLength(1);
    expect(files[0]).toMatchObject({ name: "design-element-1.png", type: "image/png", size: 3 });
    await waitFor(() =>
      expect(signal).toHaveBeenCalledWith("conv_design", {
        id: 1,
        ok: true,
        message: test.queued ? "Queued for agent." : "Sent to agent.",
      }),
    );
  });

  it("queues behind a first message still held for startup, even with always-steer", () => {
    // The status can read idle during startup while the first message waits locally.
    localStorage.setItem("omnigent:always-steer", "true");
    Object.assign(chat, {
      status: "idle",
      sessionStatus: "idle",
      pendingUserMessages: [
        {
          tempId: "pend_held",
          content: [{ type: "input_text", text: "first" }],
          initialDraft: { text: "first", files: [] },
          createdAtS: 0,
        },
      ],
    });
    renderShell("/c/conv_design");
    submitInstruction();

    expect(enqueueMessage).toHaveBeenCalledTimes(1);
    expect(send).not.toHaveBeenCalled();
  });

  it("reads a changed always-steer preference at submission without remounting", () => {
    localStorage.setItem("omnigent:always-steer", "true");
    renderShell("/c/conv_design");
    submitInstruction();
    expect(send).toHaveBeenCalledTimes(1);
    expect(chat.queuedMessages).toHaveLength(0);
    localStorage.setItem("omnigent:always-steer", "false");
    submitInstruction();
    expect(send).toHaveBeenCalledTimes(1);
    expect(enqueueMessage).toHaveBeenCalledTimes(1);
    expect(chat.queuedMessages).toHaveLength(1);
  });

  it("rejects design-mode submission for a read-only sub-agent session", () => {
    useSessionMock.mockReturnValue({
      session: {
        id: "conv_design",
        agentId: "agent_design",
        agentName: null,
        runnerId: null,
        status: "idle",
        createdAt: 0,
        title: null,
        labels: { "omnigent.wrapper": "claude-code-native-ui-subagent" },
        items: [],
        pendingElicitations: [],
        permissionLevel: 4,
        parentSessionId: "conv_parent",
        subAgentName: null,
        kind: "sub_agent",
      },
      isLoading: false,
      error: null,
    });
    renderShell("/c/conv_design");
    submitInstruction();

    expect(enqueueMessage).not.toHaveBeenCalled();
    expect(send).not.toHaveBeenCalled();
    expect(signal).toHaveBeenCalledWith("conv_design", {
      id: 1,
      ok: false,
      message: "This session is read-only.",
    });
  });

  it("preserves queued instructions when always-steer is enabled mid-session", () => {
    localStorage.setItem("omnigent:always-steer", "false");
    renderShell("/c/conv_design");
    submitInstruction("First change");
    localStorage.setItem("omnigent:always-steer", "true");
    submitInstruction("Second change");
    expect(send).not.toHaveBeenCalled();
    expect(enqueueMessage).toHaveBeenCalledTimes(2);
    expect(chat.queuedMessages.map((message) => message.text.split("\n")[0])).toEqual([
      "First change",
      "Second change",
    ]);
  });

  // User-opened tabs submit with their `browser-tab:` view ID, not the session ID.
  it("sends a submission from a user-opened tab in the current session", () => {
    localStorage.setItem("omnigent:always-steer", "false");
    renderShell("/c/conv_design");
    submitInstruction("Use a week picker.", "browser-tab:conv_design:tab-two");
    expect(send).not.toHaveBeenCalled();
    expect(enqueueMessage).toHaveBeenCalledTimes(1);
    const files = enqueueMessage.mock.calls[0][1] as File[];
    expect(files).toHaveLength(1);
    expect(signal).toHaveBeenCalledWith("browser-tab:conv_design:tab-two", {
      id: 1,
      ok: true,
      message: "Queued for agent.",
    });
  });

  it("queues a user-opened tab submission behind the session's existing backlog", () => {
    localStorage.setItem("omnigent:always-steer", "true");
    Object.assign(chat, {
      queuedMessages: [
        { queueId: "earlier", conversationId: "conv_design", text: "Earlier change" },
      ],
    });
    renderShell("/c/conv_design");
    submitInstruction("Use a week picker.", "browser-tab:conv_design:tab-two");
    expect(send).not.toHaveBeenCalled();
    expect(enqueueMessage).toHaveBeenCalledTimes(1);
  });

  it("rejects a user-opened tab submission after switching to another session", () => {
    renderShell("/c/conv_design");
    chat.conversationId = "conv_other";
    submitInstruction("Use a week picker.", "browser-tab:conv_design:tab-two");
    expect(enqueueMessage).not.toHaveBeenCalled();
    expect(send).not.toHaveBeenCalled();
    expect(signal).toHaveBeenCalledWith("browser-tab:conv_design:tab-two", {
      id: 1,
      ok: false,
      message: "Return to this session before sending.",
    });
  });

  it("rejects a late pointer submission after switching to another session", () => {
    localStorage.setItem("omnigent:always-steer", "false");
    renderShell("/c/conv_design");
    chat.conversationId = "conv_other";
    submitInstruction();
    expect(enqueueMessage).not.toHaveBeenCalled();
    expect(send).not.toHaveBeenCalled();
    expect(signal).toHaveBeenCalledWith("conv_design", {
      id: 1,
      ok: false,
      message: "Return to this session before sending.",
    });
    chat.conversationId = "conv_design";
    act(() => {
      submit({
        conversationId: "conv_design",
        id: 2,
        element: { tag: "input", id: "#period" },
        prompt: "A later instruction without a new screenshot",
      });
    });
    expect(enqueueMessage).toHaveBeenCalledWith(
      expect.stringContaining("A later instruction without a new screenshot"),
      undefined,
    );
  });
});

describe("shell command drafts", () => {
  const command = "printf 'hello\\n'\npwd";

  function CommandProbe() {
    const action = useContext(ShellCommandContext);
    const drafts = useContext(ShellCommandDraftContext);
    return (
      <>
        {action && (
          <button
            type="button"
            disabled={action.disabled}
            onClick={() => action.open(command, "bash")}
          >
            Open command
          </button>
        )}
        <output data-testid="command-drafts">{JSON.stringify(drafts?.drafts)}</output>
      </>
    );
  }

  it.each([
    { mobile: false, permission: 4, terminal: "bash" },
    { mobile: true, permission: 4, terminal: "bash" },
    { mobile: false, permission: 2, terminal: "bash" },
    { mobile: false, permission: 4, terminal: "shell" },
  ])(
    "opens fresh shells for owners (mobile=$mobile, permission=$permission, terminal=$terminal)",
    async ({ mobile, permission, terminal }) => {
      const matchMedia = window.matchMedia;
      const viewport = vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
        ...matchMedia(query),
        matches: query === "(min-width: 1181px)" ? !mobile : matchMedia(query).matches,
      }));
      onTestFinished(() => viewport.mockRestore());
      const terminals: TerminalInfo[] = [];
      const createShell = vi.fn(async () => {
        const session = `u-${terminals.length}`;
        const info = {
          id: `terminal_${terminal}_${session}`,
          name: terminal,
          session,
          running: true,
        };
        terminals.push(info);
        useTerminalsMock.mockReturnValue({
          terminals: [...terminals],
          isLoading: false,
          error: null,
        });
        return info;
      });
      vi.mocked(useCreateTerminal).mockReturnValue({
        mutateAsync: createShell,
        isPending: false,
      } as unknown as ReturnType<typeof useCreateTerminal>);
      useTerminalsMock.mockReturnValue({ terminals, isLoading: false, error: null });
      useSessionAgentMock.mockReturnValue({
        data: { id: "agent", name: "test", terminals: [terminal] },
      } as ReturnType<typeof useSessionAgent>);
      mockConversations([{ id: "conv_command", permission_level: permission }]);
      render(sessionShellTree(new QueryClient(), "/c/conv_command", <CommandProbe />));
      const button = screen.queryByRole("button", { name: "Open command" });
      if (permission < 4) {
        expect(button).toBeNull();
        expect(createShell).not.toHaveBeenCalled();
        return;
      }
      fireEvent.click(button!);
      await waitFor(() =>
        expect(screen.getByTestId("command-drafts")).toHaveTextContent(`terminal_${terminal}_u-0`),
      );
      expect(createShell).toHaveBeenCalledWith(terminal);
      expect(JSON.parse(screen.getByTestId("command-drafts").textContent!)).toEqual({
        [`conv_command:terminal_${terminal}_u-0`]: command,
      });
      if (mobile)
        expect(screen.getByTestId("terminals-panel")).toHaveAttribute("data-state", "open");
      else
        await waitFor(() =>
          expect(screen.getByTestId("terminal-view-stub")).toHaveTextContent(
            `terminal_${terminal}_u-0`,
          ),
        );
      fireEvent.click(button!);
      await waitFor(() =>
        expect(screen.getByTestId("command-drafts")).toHaveTextContent(`terminal_${terminal}_u-1`),
      );
      expect(createShell).toHaveBeenCalledTimes(2);
    },
  );

  // Play opens a new shell, which structurally read-only sessions don't offer even to
  // their owner.
  it.each<{ reason: string; labels: Record<string, string> }>([
    { reason: "closed", labels: { "omnigent.closed": "true" } },
    { reason: "sub-agent", labels: { "omnigent.wrapper": "claude-code-native-ui-subagent" } },
  ])("offers no Play action on a $reason session", ({ labels }) => {
    const createShell = vi.fn();
    vi.mocked(useCreateTerminal).mockReturnValue({
      mutateAsync: createShell,
      isPending: false,
    } as unknown as ReturnType<typeof useCreateTerminal>);
    useTerminalsMock.mockReturnValue({ terminals: [], isLoading: false, error: null });
    useSessionAgentMock.mockReturnValue({
      data: { id: "agent", name: "test", terminals: ["bash"] },
    } as ReturnType<typeof useSessionAgent>);
    mockConversations([{ id: "conv_command", permission_level: 4, labels }]);
    render(sessionShellTree(new QueryClient(), "/c/conv_command", <CommandProbe />));
    expect(screen.queryByRole("button", { name: "Open command" })).toBeNull();
    expect(createShell).not.toHaveBeenCalled();
  });
});

describe("new-session browser shortcut", () => {
  it.each([false, true])("works from the composer with embedded=%s", (embedded) => {
    mockConversations([{ id: "conv_abc", permission_level: null }]);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const app = embedded ? (
      <EmbeddedProvider>
        <AppShell />
      </EmbeddedProvider>
    ) : (
      <AppShell />
    );
    const view = render(
      shellTree(
        client,
        "/c/conv_abc",
        <>
          <Route index element={<p>New session route</p>} />
          <Route path="c/:conversationId" element={<textarea aria-label="Message" />} />
        </>,
        app,
      ),
    );
    if (embedded) setEmbedRoot(view.container);
    const composer = screen.getByRole("textbox", { name: "Message" });
    composer.focus();
    fireEvent.keyDown(composer, { code: "KeyN", ctrlKey: true, altKey: true });
    expect(screen.queryByText("New session route")).toBeNull();
    fireEvent.keyDown(composer, { key: "O", code: "KeyO", ctrlKey: true, shiftKey: true });
    expect(screen.getByText("New session route")).toBeInTheDocument();
    setEmbedRoot(null);
  });
});

describe("AppShell desktop Close", () => {
  type CommandListener = (event: {
    command: string;
    browserViewId: string | null;
    closingQuits: boolean;
  }) => void;
  let sendCommand: CommandListener = () => {};

  beforeEach(() => {
    vi.stubGlobal("omnigentDesktop", {
      kind: "electron",
      onDesktopCommand: (callback: CommandListener) => {
        sendCommand = callback;
        return () => {};
      },
      setDesktopCommandState: () => {},
    });
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    resetDesktopCommandsForTests();
  });

  it("starts a popped-out session window with the sidebar collapsed but reopenable", () => {
    document.documentElement.dataset.sessionWindow = "true";
    try {
      mockConversations([{ id: "conv_popped", permission_level: null }]);
      renderShell("/c/conv_popped");
      expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "false");
      fireEvent.click(screen.getByRole("button", { name: /open sidebar/i }));
      expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "true");
    } finally {
      delete document.documentElement.dataset.sessionWindow;
    }
  });

  it("opens New Terminal over an open file only once its viewer allows it", () => {
    const createShell = vi.fn();
    vi.mocked(useCreateTerminal).mockReturnValue({
      launch: createShell,
      isPending: false,
    } as unknown as ReturnType<typeof useCreateTerminal>);
    useSessionAgentMock.mockReturnValue({
      data: { id: "ag_x", name: "polly", terminals: ["zsh"] },
    } as ReturnType<typeof useSessionAgent>);
    mockConversations([{ id: "conv_shell", permission_level: null }]);
    renderShell("/c/conv_shell", undefined, { dirtyFileViewer: true });
    act(() => sendCommand({ command: "new-terminal", browserViewId: null, closingQuits: false }));
    expect(createShell).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "allow leaving" }));
    expect(createShell).toHaveBeenCalledWith("zsh", expect.anything());
  });

  it.each(["docked", "fullscreen", "collapsed"])(
    "restores the file and %s rail when a shell opened early fails to create",
    (layout) => {
      const shell = { id: "terminal_zsh_u-fail1", name: "zsh", session: "u-fail1", running: true };
      let callbacks: TerminalLaunchCallbacks = {};
      vi.mocked(useCreateTerminal).mockReturnValue({
        launch: (_name: string, next: TerminalLaunchCallbacks) => {
          callbacks = next;
        },
        isPending: false,
      } as unknown as ReturnType<typeof useCreateTerminal>);
      useSessionAgentMock.mockReturnValue({
        data: { id: "ag_x", name: "polly", terminals: ["zsh"] },
      } as ReturnType<typeof useSessionAgent>);
      useEnvironmentMock.mockReturnValue({
        data: { available: true, root: null, home: null },
        isLoading: false,
      } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
      writeSessionWorkspaceState("conv_shell_fail", {
        open: true,
        openFiles: ["a.ts", "b.ts"],
        selectedFilePath: "b.ts",
      });
      mockConversations([{ id: "conv_shell_fail", permission_level: null }]);
      renderShell("/c/conv_shell_fail");
      expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute("data-path", "b.ts");
      if (layout === "fullscreen") {
        // The desktop app starts with the sidebar docked open at any window width.
        expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "true");
        fireEvent.click(screen.getByRole("button", { name: "Full screen" }));
      } else if (layout === "collapsed") {
        fireEvent.click(screen.getByRole("button", { name: "Collapse right panel" }));
      }

      act(() => sendCommand({ command: "new-terminal", browserViewId: null, closingQuits: false }));
      act(() => callbacks.onOpen?.(shell));
      expect(screen.queryByTestId("file-viewer-inline")).toBeNull();

      act(() => callbacks.onError?.(new Error("launch failed"), shell));
      expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute("data-path", "b.ts");
      if (layout === "collapsed") {
        expect(screen.queryByRole("complementary", { name: "Workspace" })).toBeNull();
      } else {
        expect(screen.getByRole("complementary", { name: "Workspace" })).toBeInTheDocument();
      }
      if (layout === "fullscreen") {
        expect(screen.getByRole("complementary", { name: "Workspace" })).toHaveClass("md:absolute");
        expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "false");
        expect(screen.getByTestId("url-params")).toHaveTextContent("fullscreen=1");
        fireEvent.click(screen.getByRole("button", { name: "Exit full screen" }));
        expect(screen.getByTestId("sidebar")).toHaveAttribute("data-open", "true");
      } else {
        expect(screen.getByTestId("url-params").textContent).not.toContain("fullscreen");
      }
    },
  );

  it("keeps a newer selection when a shell opened early fails to create", () => {
    mockWideDesktop();
    const shell = { id: "terminal_zsh_u-fail2", name: "zsh", session: "u-fail2", running: true };
    let callbacks: TerminalLaunchCallbacks = {};
    vi.mocked(useCreateTerminal).mockReturnValue({
      launch: (_name: string, next: TerminalLaunchCallbacks) => {
        callbacks = next;
      },
      isPending: false,
    } as unknown as ReturnType<typeof useCreateTerminal>);
    useSessionAgentMock.mockReturnValue({
      data: { id: "ag_x", name: "polly", terminals: ["zsh"] },
    } as ReturnType<typeof useSessionAgent>);
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null, home: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    writeSessionWorkspaceState("conv_shell_moved", {
      open: true,
      openFiles: ["a.ts", "b.ts"],
      selectedFilePath: "b.ts",
    });
    mockConversations([{ id: "conv_shell_moved", permission_level: null }]);
    renderShell("/c/conv_shell_moved");

    act(() => sendCommand({ command: "new-terminal", browserViewId: null, closingQuits: false }));
    act(() => callbacks.onOpen?.(shell));
    // The user moves on to another file before the create fails.
    fireEvent.click(screen.getByRole("button", { name: "Files" }));
    fireEvent.click(screen.getByTitle("a.ts"));
    act(() => callbacks.onError?.(new Error("launch failed"), shell));

    expect(screen.getByTestId("file-viewer-inline")).toHaveAttribute("data-path", "a.ts");
  });

  it("leaves the session once an open file's viewer allows dropping its unsaved edits", () => {
    mockConversations([{ id: "conv_close", permission_level: null }]);
    renderShell("/c/conv_close", undefined, { dirtyFileViewer: true });
    act(() => sendCommand({ command: "close", browserViewId: null, closingQuits: false }));
    expect(screen.queryByText("home")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "allow leaving" }));
    expect(screen.getByText("home")).toBeInTheDocument();
  });
});

describe("Mark all as read and Resume sandbox in ⌘K", () => {
  it.each([false, true])("mount only with quick_pick_palette on (%s)", async (quickPick) => {
    paletteCommandMounts.markAllRead = 0;
    paletteCommandMounts.resumeSandbox = 0;
    mockConversations([{ id: "conv_mark_all", permission_level: null }]);
    renderShell("/c/conv_mark_all", serverInfo({ features: { quick_pick_palette: quickPick } }));
    await waitFor(() => expect(document.querySelector("header.chat-header")).not.toBeNull());
    expect(paletteCommandMounts.markAllRead > 0).toBe(quickPick);
    expect(paletteCommandMounts.resumeSandbox > 0).toBe(quickPick);
  });
});

describe("desktop recent-session switcher", () => {
  beforeEach(() => {
    vi.stubGlobal("omnigentDesktop", {
      kind: "electron",
      onDesktopCommand: () => () => {},
      setDesktopCommandState: () => {},
    });
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    resetDesktopCommandsForTests();
  });

  it("lists the sidebar's loaded sessions, most recent first", () => {
    const listed = (id: string, title: string, updatedAt: number) => ({
      id,
      object: "conversation" as const,
      title,
      created_at: updatedAt,
      updated_at: updatedAt,
      labels: {},
      permission_level: null,
      host_id: null,
      runner_id: null,
      workspace: null,
    });
    useConvMock.mockReturnValue({
      data: {
        pages: [
          {
            data: [
              listed("conv_recent_open", "Open session", 3),
              listed("conv_recent_older", "Older session", 1),
              listed("conv_recent_newer", "Newer session", 2),
            ],
            first_id: null,
            last_id: null,
            has_more: false,
          },
        ],
        pageParams: [undefined],
      },
    } as ReturnType<typeof useConversations>);
    renderShell("/c/conv_recent_open");

    fireEvent.keyDown(window, { key: "Tab", code: "Tab", ctrlKey: true });

    expect(screen.getAllByRole("option").map((option) => option.textContent)).toEqual([
      expect.stringContaining("Open session"),
      expect.stringContaining("Newer session"),
      expect.stringContaining("Older session"),
    ]);
  });
});

describe("AppShell approve hotkey", () => {
  const sessions: Record<string, Session> = {
    conv_hotkey: sessionSnapshot({ id: "conv_hotkey" }),
    conv_claude_child: sessionSnapshot({
      id: "conv_claude_child",
      labels: { "omnigent.wrapper": "claude-code-native-ui-subagent" },
    }),
    conv_closed_child: sessionSnapshot({
      id: "conv_closed_child",
      labels: { "omnigent.closed": "true" },
    }),
    conv_read_grant: sessionSnapshot({ id: "conv_read_grant", permissionLevel: 1 }),
  };

  /** The chat store as a chat page leaves it: bound to the session, with its prompt pending. */
  function openChatWithPendingPrompt(sessionId: string) {
    vi.mocked(approve).mockClear();
    onTestFinished(() => {
      useChatStore.setState({ conversationId: null, blocks: [] });
    });
    mockConversations([]);
    useSessionMock.mockImplementation((id) => ({
      session: (id && sessions[id]) || null,
      isLoading: false,
      error: null,
    }));
    act(() => {
      useChatStore.setState({
        conversationId: sessionId,
        blocks: [
          {
            type: "elicitation",
            elicitationId: "elic_hotkey",
            status: "pending",
            requestedSchema: {},
          },
        ] as unknown as AnyBlock[],
      });
    });
  }

  it.each([
    ["an editor's session", true, "conv_hotkey"],
    ["a Claude Code sub-agent", false, "conv_claude_child"],
    ["a closed sub-agent", false, "conv_closed_child"],
    ["a read-only grant", false, "conv_read_grant"],
  ])("Ctrl+Enter in %s answers the pending approval: %s", (_case, answers, sessionId) => {
    // WHY: the shell decides whether the hotkey may answer the open session's prompt.
    openChatWithPendingPrompt(sessionId);
    renderShell(`/c/${sessionId}`);

    fireEvent.keyDown(document.body, { key: "Enter", ctrlKey: true });

    if (answers)
      expect(approve).toHaveBeenCalledWith(sessionId, "elic_hotkey", { action: "accept" });
    else expect(approve).not.toHaveBeenCalled();
  });

  it.each([
    ["takes input", "conv_hotkey", true],
    ["is a Claude Code sub-agent", "conv_claude_child", false],
  ])(
    "Ctrl+Enter waits for a session without a sidebar row to load, then answers if it %s",
    (_case, sessionId, answersOnceLoaded) => {
      // WHY: a sub-agent has no sidebar row, so until its snapshot loads nothing says it takes input.
      openChatWithPendingPrompt(sessionId);
      useSessionMock.mockImplementation(() => ({ session: null, isLoading: true, error: null }));
      renderShell(`/c/${sessionId}`, undefined, { rerenderable: true });

      fireEvent.keyDown(document.body, { key: "Enter", ctrlKey: true });
      expect(approve).not.toHaveBeenCalled();

      useSessionMock.mockImplementation((id) => ({
        session: (id && sessions[id]) || null,
        isLoading: false,
        error: null,
      }));
      fireEvent.click(screen.getByTestId("rerender-shell"));
      fireEvent.keyDown(document.body, { key: "Enter", ctrlKey: true });

      if (answersOnceLoaded)
        expect(approve).toHaveBeenCalledWith(sessionId, "elic_hotkey", { action: "accept" });
      else expect(approve).not.toHaveBeenCalled();
    },
  );

  it("answers nothing on Inbox after leaving a read-only chat with a pending prompt", () => {
    // WHY: the store keeps the left chat's prompt, and Inbox has no session to check it against.
    openChatWithPendingPrompt("conv_claude_child");
    renderShell("/c/conv_claude_child", undefined, { sessionNavTo: "/inbox" });
    fireEvent.click(screen.getByTestId("nav-session"));
    expect(screen.getByTestId("url-pathname")).toHaveTextContent("/inbox");

    fireEvent.keyDown(document.body, { key: "Enter", ctrlKey: true });

    expect(approve).not.toHaveBeenCalled();
    expect(useChatStore.getState().blocks).toMatchObject([{ status: "pending" }]);
  });
});

describe("Shell creation and workspace writes by session state", () => {
  const closed = { "omnigent.closed": "true" };
  const subAgent = { "omnigent.wrapper": "claude-code-native-ui-subagent" };

  function declareShell() {
    useEnvironmentMock.mockReturnValue({
      data: { available: true, root: null },
      isLoading: false,
    } as unknown as ReturnType<typeof useWorkspaceEnvironment>);
    useTerminalsMock.mockReturnValue({ terminals: [], isLoading: false, error: null });
    useSessionAgentMock.mockReturnValue({
      data: { id: "agent", name: "test", terminals: ["bash"] },
    } as ReturnType<typeof useSessionAgent>);
  }

  // Creating a shell needs the level that may type into it (owner) and a writable session.
  it.each([
    { viewer: "an editor in a writable session", level: 2, labels: {}, creates: false },
    { viewer: "the owner in a writable session", level: 4, labels: {}, creates: true },
    { viewer: "the owner of a closed session", level: 4, labels: closed, creates: false },
  ])(
    "gives $viewer shell creation in the Terminals panel and Shells drawer: $creates",
    ({ level, labels, creates }) => {
      declareShell();
      mockConversations([{ id: "conv_shells", permission_level: level, labels }]);
      renderShell("/c/conv_shells");

      // A read-only Terminals panel attaches without input and offers no New shell.
      expect(screen.getByTestId("terminals-panel")).toHaveAttribute(
        "data-read-only",
        String(!creates),
      );
      fireEvent.pointerDown(screen.getByTestId("session-actions-menu"), {
        button: 0,
        ctrlKey: false,
      });
      fireEvent.click(screen.getByRole("menuitem", { name: /^Shells/i }));
      expect(
        within(screen.getByTestId("shells-panel-drawer")).getByTestId("inline-terminals-section"),
      ).toHaveAttribute("data-show-new-shell", String(creates));
    },
  );

  it("attaches the owner of a sub-agent session read-only", () => {
    declareShell();
    mockConversations([{ id: "conv_shells", permission_level: 4, labels: subAgent }]);
    renderShell("/c/conv_shells");
    expect(screen.getByTestId("terminals-panel")).toHaveAttribute("data-read-only", "true");
  });

  it.each([
    { state: "writable", labels: {}, offersShell: true },
    { state: "closed", labels: closed, offersShell: false },
    { state: "sub-agent", labels: subAgent, offersShell: false },
  ])(
    "offers the owner a new shell from the workspace + menu in a $state session: $offersShell",
    async ({ labels, offersShell }) => {
      // Unpinned pages keep the + menu present, so the shell entry is the only difference.
      writePinnedWorkspaceTabs([]);
      declareShell();
      mockConversations([{ id: "conv_ws_menu", permission_level: 4, labels }]);
      renderShell("/c/conv_ws_menu");

      fireEvent.pointerDown(screen.getByRole("button", { name: "Open new" }), { button: 0 });
      expect(await screen.findByRole("menuitem", { name: "Changes" })).toBeInTheDocument();
      expect(screen.queryByRole("menuitem", { name: /^Shell \(bash\)/ }) !== null).toBe(
        offersShell,
      );
    },
  );
});
