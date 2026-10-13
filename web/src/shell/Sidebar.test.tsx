// Guard sidebar navigation, ownership filters, shared-project recovery and session actions.
import genieCodeLogo from "@/assets/genie-code-logo.svg";
import {
  addNestedSessionDraft,
  updateNestedSessionDraft,
  removeNestedSessionDraft,
} from "@/lib/nestedSessionDrafts";
import type { Session } from "@/lib/types";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";

vi.mock("@/hooks/useScopeCache", () => import("@/test/mockScopeCache"));
import { SidebarDataProvider } from "@/hooks/useSidebarData";
import { chooseSidebarOwners, conversationPage } from "@/test/sidebarMockHelpers";
import { renderSidebar as renderSidebarAt } from "@/test/sidebarTestHelpers";
import * as automationInboxHook from "@/hooks/useAutomationInbox";
import * as proactiveInboxHook from "@/hooks/useProactiveInbox";
import { rememberForkSource, takeListedForkSources } from "@/lib/forkSources";
import {
  clearRecentlyCreated,
  markRecentlyCreated,
  PINNED_LABEL_KEY,
} from "@/lib/sessionListCache";
import {
  beginSessionCreation,
  noteSessionCreatedHere,
  resetSessionCreations,
} from "@/lib/sessionCreations";
import { MUTED_LABEL_KEY } from "@/lib/sessionMute";
import * as sessionsApi from "@/lib/sessionsApi";
import { readSidebarOwnerFilter, writeSidebarOwnerFilter } from "@/lib/sessionFilterPreferences";
import { SIDEBAR_HIDDEN_NAV_ITEMS_STORAGE_KEY } from "@/lib/sidebarHiddenNavItems";
import { sidebarConfig, type SidebarConfig } from "@/lib/sidebarConfig";
import { CREATED_BY_SESSION_LABEL_KEY } from "./CreatedBySession";
// Integration tests for the Sidebar's session list. The search box no
// longer carries a filter funnel (agent-type filter + "Show archived"
// toggle were removed). The sidebar fetches a single session list with
// archived sessions included, rendering the non-archived ones as grouped
// sections (Pinned / Projects / Sessions / Shared with me). Archived sessions
// are no longer listed here — they live on the Settings page.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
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
import { resetDesktopCommandsForTests, useDesktopCommand } from "@/lib/desktopCommands";
import { resetDesktopHostIdForTests } from "@/lib/desktopHostId";
import type * as ServerOriginModule from "@/lib/serverOrigin";
import { type ComponentType, type ContextType, type ReactNode, useEffect, useMemo } from "react";
import { FileViewerContext } from "./FileViewerContext";
import { GridSessionsProvider } from "@/grid/GridSessionsContext";
import * as readStateHooks from "@/hooks/useUnseenConversations";
import { getOmnigentServerIdentity } from "@/lib/host";
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import { ARIA_MOD_KEY, MOD_KEY, SHIFT_KEY } from "@/components/KeyboardShortcut";
import { TooltipProvider } from "@/components/ui/tooltip";
import type { Conversation } from "@/hooks/useConversations";
import type * as ConversationsModule from "@/hooks/useConversations";
import type * as PullRequestsModule from "@/hooks/usePullRequests";
import {
  markConversationRead,
  markConversationSeen,
  markConversationUnread,
  resetReadStateForTests,
  seedReadState,
} from "@/hooks/useUnseenConversations";
import { FALLBACK_SERVER_INFO, type ServerInfo } from "@/lib/capabilities";
import { isMacPlatform } from "@/lib/hotkeys";
import { clearOptimisticTitles, recordOptimisticTitle } from "@/lib/optimisticTitles";
import { clearSessionDrafts, setSessionDraft } from "@/lib/sessionDrafts";
import { writeNestedAgentsPlacement } from "@/lib/nestedAgentsPlacementPreferences";
import {
  PROJECT_FOLDER_PAGE_SIZE,
  writeProjectFolderCollapse,
  writeProjectFolderPageSize,
} from "@/lib/projectFolderPaginationPreferences";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { ExtensionCatalogProvider } from "@/extensions/ExtensionProvider";
import type { ExtensionCatalogItem } from "@/extensions/types";
import { factoryKeys, listIdentities } from "@/lib/factoryApi";
import { Transcript, type TranscriptProps } from "@/components/chat/Transcript";

// Project mocks are declared via vi.hoisted so they exist before the hoisted
// vi.mock factory runs. projectsMock is mutated per-test to drive project
// sections; moveToProjectSpy captures kebab-menu "Change project" calls.
const {
  projectsMock,
  projectRowsRef,
  moveToProjectSpy,
  deleteProjectSpy,
  renameProjectSpy,
  createProjectSpy,
  fetchProjectSessionIdsMock,
  conversationsRef,
  pinnedIdsRef,
  projectSessionsMock,
  projectSessionsLoadingRef,
  projectSessionsErrorRef,
  projectSessionsFetchingRef,
  projectSessionsRefetch,
  projectSessionsNextPage,
  useHostsMock,
  usePullRequestInfoMock,
  useSessionWorktreesMock,
} = vi.hoisted(() => ({
  projectsMock: [] as string[],
  projectRowsRef: {
    current: undefined as { id: string; name: string; icon?: string | null }[] | undefined,
  },
  moveToProjectSpy: vi.fn(),
  deleteProjectSpy: vi.fn(),
  renameProjectSpy: vi.fn(),
  createProjectSpy: vi.fn(),
  // Stub for the exported fetchProjectSessionIds helper (kept so the module
  // mock stays complete). Remove-from-project no longer gates on a
  // last-session check, so nothing in these tests depends on its value.
  fetchProjectSessionIdsMock: vi.fn(() => Promise.resolve([] as string[])),
  // Latest conversations handed to the global-list mock. The useProjectSessions
  // mock derives each folder's rows from this by label, mirroring the server's
  // ?project= filter — so tests that seed project sessions via the global list
  // keep working without a separate per-project fixture.
  conversationsRef: {
    current: [] as {
      id: string;
      project_id?: string | null;
      labels?: Record<string, string>;
      archived?: boolean;
    }[],
  },
  // Server-authoritative pinned ids. Kept in a ref (not the legacy localStorage
  // key, which the one-time migration clears on mount) so a seeded pin survives
  // the first render. `seedPins` sets it; the toggle mock mutates it.
  pinnedIdsRef: { current: [] as string[] },
  // Per-project override: when a test sets projectSessionsMock[name], the folder
  // serves exactly those rows instead of deriving from the global list — used to
  // prove a folder fetches its members independently of the global window.
  projectSessionsMock: { current: {} as Record<string, unknown[]> },
  projectSessionsLoadingRef: { current: false },
  projectSessionsErrorRef: { current: null as Error | null },
  projectSessionsFetchingRef: { current: false },
  projectSessionsRefetch: vi.fn(),
  // Per-project server-page stub: a folder listed here reports another page
  // and calls its function from fetchNextPage.
  projectSessionsNextPage: { current: {} as Record<string, () => unknown> },
  useHostsMock: vi.fn(),
  usePullRequestInfoMock: vi.fn(),
  useSessionWorktreesMock: vi.fn(),
}));

// The session tooltip reads repo / PR / branch from the session's GitHub info.
vi.mock("@/hooks/usePullRequests", async (importOriginal) => ({
  ...(await importOriginal<typeof PullRequestsModule>()),
  usePullRequestInfo: usePullRequestInfoMock,
}));

vi.mock("@/hooks/useSessionWorktrees", () => ({
  useSessionWorktrees: useSessionWorktreesMock,
}));

vi.mock("@/hooks/useHosts", () => ({
  useHosts: useHostsMock,
  // The project-settings dialog (mounted by Sidebar rows) resolves model
  // options through this hook; no test here opens it, so an empty catalog is
  // enough to keep the module contract satisfied.
  useHostModelOptions: () => ({ data: [] }),
}));

// Mutation hooks are only invoked on row actions; stub them. useConversations
// is the data source under test, so it's a controllable mock.
vi.mock("@/hooks/useConversations", async (importOriginal) => {
  const { conversationHooksMock } = await import("@/test/sidebarMockHelpers");
  const { useAutomationsEnabled } = await importOriginal<typeof ConversationsModule>();
  return {
    ...conversationHooksMock(),
    // The real gate, which the Automations row and its Edit sidebar entry depend on.
    useAutomationsEnabled,
    PROJECTS_REFETCH_INTERVAL_MS: 60_000,
    usePinnedConversations: () => {
      const idSet = new Set(pinnedIdsRef.current);
      return {
        data: {
          conversations: conversationsRef.current.filter((c) => idSet.has(c.id)),
          filterHonored: true,
        },
        isSuccess: true,
      };
    },
    useTogglePinnedConversation: () => ({
      mutate: ({ id, pinned }: { id: string; pinned: boolean }) => {
        const ids = pinnedIdsRef.current;
        pinnedIdsRef.current = pinned
          ? [id, ...ids.filter((x) => x !== id)]
          : ids.filter((x) => x !== id);
      },
    }),
    useProjects: () => ({
      data:
        projectRowsRef.current ?? projectsMock.map((name: string) => ({ id: `p_${name}`, name })),
    }),
    useProjectSessions: (project: string, enabled: boolean, _sortBy: unknown, archived = false) => {
      const override = projectSessionsMock.current[project];
      const loading = enabled && projectSessionsLoadingRef.current;
      const error = enabled ? projectSessionsErrorRef.current : null;
      const rows = !enabled
        ? []
        : (override ??
          conversationsRef.current.filter(
            (c) => (c.project_id ?? null) === `p_${project}` && (c.archived === true) === archived,
          ));
      return {
        data:
          enabled && !loading && !error
            ? {
                pages: [{ data: rows, first_id: null, last_id: null, has_more: false }],
                pageParams: [undefined],
              }
            : undefined,
        isLoading: loading,
        isFetching: enabled && projectSessionsFetchingRef.current,
        isError: error !== null,
        error,
        refetch: projectSessionsRefetch,
        fetchNextPage: projectSessionsNextPage.current[project] ?? vi.fn(),
        hasNextPage: enabled && project in projectSessionsNextPage.current,
        isFetchingNextPage: false,
      };
    },
    useMoveToProject: () => ({ mutate: moveToProjectSpy }),
    useDeleteProject: () => ({ mutate: deleteProjectSpy, isPending: false, isError: false }),
    useRenameProject: () => ({ mutate: renameProjectSpy, isPending: false, isError: false }),
    useCreateProject: () => ({ mutate: createProjectSpy, isPending: false, isError: false }),
    fetchProjectSessionIds: fetchProjectSessionIdsMock,
  };
});
// Header / dialog children that pull their own context — stub to keep the
// test scoped to the conversation list + funnel.
vi.mock("@/components/PermissionsModal", () => ({ PermissionsModal: () => null }));

// The "Shared with me" tab only renders on a multi-user (non-local) server.
// jsdom's default origin is loopback, which would read as single-user and hide
// the tabs; force multi-user so the tab-based tests exercise the split. The
// single-user case (tabs hidden) is covered explicitly below.
const isServerLocalMock = vi.hoisted(() => vi.fn(() => false));
vi.mock("@/lib/serverOrigin", () => ({
  isCurrentServerLocal: isServerLocalMock,
  isLocalServerOrigin: (origin: string) =>
    ["localhost", "127.0.0.1", "0.0.0.0", "::1", "[::1]"].includes(new URL(origin).hostname),
}));

import { useConversations } from "@/hooks/useConversations";
import { useChatStore } from "@/store/chatStore";
import { Sidebar } from "./Sidebar";
import {
  COLLAPSED_SESSION_FAMILIES_STORAGE_KEY,
  EXPANDED_PROJECT_SECTIONS_STORAGE_KEY,
  MAX_STORED_COLLAPSED_SESSION_FAMILIES,
} from "./sidebarNav";
import { useSessionImportStore } from "@/store/sessionImport";
import * as identity from "@/lib/identity";

const useConvMock = vi.mocked(useConversations);

function conv(id: string, agentName: string, partial: Partial<Conversation> = {}): Conversation {
  return {
    id,
    object: "conversation",
    title: id,
    created_at: 0,
    updated_at: 0,
    labels: {},
    permission_level: null,
    agent_name: agentName,
    ...partial,
  };
}

// The server's latest-activity label: the sole source of the sidebar error badge.
const ERROR_LABELS = { "omnigent.latest_activity_error": "error" };

// Three distinct agent types, mirroring the user's report
// (databricks_coding_agent / Claude Code / Codex).
const THREE_TYPE_CONVERSATIONS = [
  conv("conv_a", "databricks_coding_agent"),
  conv("conv_b", "databricks_coding_agent"),
  conv("conv_c", "Claude Code"),
  conv("conv_d", "Codex"),
];

function mockConversations(convs: Conversation[]) {
  const result = (rows: Conversation[]) =>
    ({
      data: {
        pages: [
          {
            data: rows,
            first_id: rows[0]?.id ?? null,
            last_id: rows.at(-1)?.id ?? null,
            has_more: false,
          },
        ],
        pageParams: [undefined],
      },
      isLoading: false,
      isError: false,
      error: null,
      fetchNextPage: vi.fn(),
      hasNextPage: false,
      isFetchingNextPage: false,
    }) as unknown as ReturnType<typeof useConversations>;
  // The sidebar fetches a single undifferentiated session list.
  conversationsRef.current = convs;
  useConvMock.mockImplementation(() => result(convs));
}

/** Server info with automations on, which the Automations nav row requires. */
const AUTOMATIONS_INFO: ServerInfo = { ...FALLBACK_SERVER_INFO, automations_enabled: true };

function renderSidebar(
  open = true,
  initialEntry = "/",
  onOpenSearch?: () => void,
  info?: ServerInfo,
  extensions: ExtensionCatalogItem[] = [],
  onClose = vi.fn(),
  config: SidebarConfig = sidebarConfig,
  // Around the whole tree, as AppShell's providers are around the real sidebar.
  wrapper?: ComponentType<{ children: ReactNode }>,
) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  let currentOpen = open;
  const tree = () => (
    <QueryClientProvider client={qc}>
      <CapabilitiesProvider info={info ?? "loading"}>
        <SidebarDataProvider config={config}>
          <ExtensionCatalogProvider extensions={extensions}>
            <TooltipProvider>
              <MemoryRouter initialEntries={[initialEntry]}>
                <Sidebar open={currentOpen} onClose={onClose} onOpenSearch={onOpenSearch} />
              </MemoryRouter>
            </TooltipProvider>
          </ExtensionCatalogProvider>
        </SidebarDataProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>
  );
  onTestFinished(() => qc.clear());
  const result = render(tree(), { wrapper });
  // Re-render the same tree, as a query does when the hook mocks return new data.
  return {
    ...result,
    queryClient: qc,
    refresh: () => result.rerender(tree()),
    // Open or close the same mounted sidebar, as the shell's toggle does.
    setOpen: (next: boolean) => {
      currentOpen = next;
      result.rerender(tree());
    },
  };
}

// A session on screen with Pull Requests v2's tabs sidebar, whose chat shows no PR link.
function OnScreenSession({
  id,
  showPullRequests,
  children,
}: {
  id: string;
  showPullRequests: () => void;
  children: ReactNode;
}) {
  const value = useMemo(
    () =>
      ({
        conversationId: id,
        showPullRequests,
        showsPullRequestTabs: true,
        openGithubTab: () => {},
      }) as unknown as NonNullable<ContextType<typeof FileViewerContext>>,
    [id, showPullRequests],
  );
  return <FileViewerContext.Provider value={value}>{children}</FileViewerContext.Provider>;
}

function selectSessionFilter(value: "all" | "mine" | "shared" | "archived") {
  fireEvent.pointerDown(screen.getByTestId("session-filter"), {
    button: 0,
    ctrlKey: false,
    pointerType: "mouse",
  });
  const openSubmenu = (id: string) =>
    fireEvent.keyDown(screen.getByTestId(id), { key: "ArrowRight" });
  const archived = screen.getByTestId("session-filter-archived");
  if ((archived.getAttribute("aria-checked") === "true") !== (value === "archived"))
    fireEvent.click(archived);
  openSubmenu("session-display-menu");
  chooseSidebarOwners(value === "archived" ? "all" : value);
}

/** Show only sessions others shared with the viewer. */
function showSharedTab() {
  selectSessionFilter("shared");
}

/** Open the Projects header kebab (expand-all / revert / select sessions). */
function openProjectsMenu() {
  fireEvent.pointerDown(screen.getByRole("button", { name: "Project list actions" }), {
    button: 0,
    ctrlKey: false,
  });
}

/** Close an open dropdown menu (Radix marks the rest of the tree aria-hidden
    while open, so folder buttons aren't queryable until it closes). */
function closeProjectsMenu() {
  fireEvent.keyDown(document.activeElement ?? document.body, { key: "Escape" });
}

/** Replace the no-op IntersectionObserver with one that exposes its callback and options. */
function stubIntersectionObserver() {
  const observer = {
    callback: undefined as IntersectionObserverCallback | undefined,
    options: undefined as IntersectionObserverInit | undefined,
    observe: vi.fn(),
  };
  class TestObserver {
    constructor(callback: IntersectionObserverCallback, options?: IntersectionObserverInit) {
      observer.callback = callback;
      observer.options = options;
    }
    observe = observer.observe;
    unobserve = vi.fn();
    disconnect = vi.fn();
    takeRecords = () => [];
    root = null;
    rootMargin = "";
    thresholds = [];
  }
  vi.stubGlobal("IntersectionObserver", TestObserver);
  return observer;
}

beforeEach(() => {
  useConvMock.mockReset();
  useHostsMock.mockReset();
  useHostsMock.mockReturnValue({ data: [] });
  usePullRequestInfoMock.mockReset();
  usePullRequestInfoMock.mockReturnValue({ data: undefined });
  useSessionWorktreesMock.mockReset();
  useSessionWorktreesMock.mockReturnValue({ data: undefined });
  localStorage.clear();
  resetReadStateForTests();
  clearSessionDrafts();
  clearOptimisticTitles();
  projectsMock.length = 0;
  projectRowsRef.current = undefined;
  moveToProjectSpy.mockReset();
  deleteProjectSpy.mockReset();
  fetchProjectSessionIdsMock.mockReset();
  fetchProjectSessionIdsMock.mockResolvedValue([]);
  projectSessionsMock.current = {};
  projectSessionsLoadingRef.current = false;
  projectSessionsErrorRef.current = null;
  projectSessionsFetchingRef.current = false;
  projectSessionsRefetch.mockReset();
  projectSessionsNextPage.current = {};
  pinnedIdsRef.current = [];
  // Default to a multi-user server so the tab-based tests see the tabs.
  isServerLocalMock.mockReturnValue(false);
  // The bound session's startup signal (send in flight / PTY pending) feeds
  // the row's "starting" badge; reset so one test's state can't leak.
  useChatStore.setState({ conversationId: null, status: "idle", terminalPending: false });
});

/** Seed the server-authoritative pinned set (replaces the old localStorage seed). */
function seedPins(ids: string[]) {
  pinnedIdsRef.current = ids;
}
afterEach(cleanup);

const TEST_EXTENSION: ExtensionCatalogItem = {
  object: "extension",
  id: "acme.review",
  display_name: "Review",
  distribution: "acme-review",
  version: "1.0.0",
  extension_api: 1,
  status: "enabled",
  permissions: [],
  pages: [
    {
      id: "acme.review.inbox-page",
      title: "Extension Inbox",
      route: "inbox",
      view: "inbox",
    },
  ],
  primary_navigation: [
    {
      id: "acme.review.primary-nav",
      label: "Extension Inbox",
      page: "acme.review.inbox-page",
      icon: "puzzle",
      order: 500,
      when: null,
    },
  ],
  browser: {
    declared: true,
    has_styles: false,
    digest: "digest",
    script_url: "/script",
    style_url: null,
  },
};

describe("Sidebar scroll divider", () => {
  it("separates fixed navigation only while sessions are scrolled", () => {
    mockConversations([conv("session-1", "A session")]);
    renderSidebar();

    const divider = screen.getByTestId("sidebar-scroll-divider");
    const scrollContainer = screen.getByRole("navigation");

    expect(divider).toHaveClass("opacity-0", "absolute", "pointer-events-none");
    expect(divider).toHaveAttribute("aria-hidden", "true");
    expect(scrollContainer).not.toContainElement(divider);

    fireEvent.scroll(scrollContainer, { target: { scrollTop: 1 } });
    expect(divider).toHaveClass("opacity-100");

    fireEvent.scroll(scrollContainer, { target: { scrollTop: 100 } });
    expect(divider).toHaveClass("opacity-100");

    fireEvent.scroll(scrollContainer, { target: { scrollTop: 0 } });
    expect(divider).toHaveClass("opacity-0");

    fireEvent.scroll(scrollContainer, { target: { scrollTop: -10 } });
    expect(divider).toHaveClass("opacity-0");
  });

  it("resets when returning from settings to a fresh session list", () => {
    mockConversations([conv("session-1", "A session")]);
    renderSidebar();

    fireEvent.scroll(screen.getByRole("navigation"), { target: { scrollTop: 100 } });
    expect(screen.getByTestId("sidebar-scroll-divider")).toHaveClass("opacity-100");

    fireEvent.click(screen.getByTestId("sidebar-profile-settings"));
    expect(screen.queryByTestId("sidebar-scroll-divider")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("link", { name: /back/i }));
    expect(screen.getByTestId("sidebar-scroll-divider")).toHaveClass("opacity-0");
  });
});

describe("Sidebar session list", () => {
  it("keeps role avatars consistent with the chat across renames, refusals and Factory off", async () => {
    const projectId = "0123456789abcdef0123456789abcdef";
    const roleId = "11111111111111111111111111111111";
    const roleLabels = { "omnigent.project_identity_id": roleId };
    const role = conv("review_session", "codex-native-ui", {
      title: "Review work",
      project_id: projectId,
      labels: roleLabels,
    });
    const lead = conv("lead_session", "claude-native-ui", {
      project_id: projectId,
      labels: { "omnigent.project_identity_id": "00000000000000000000000000000001" },
      family: { id: "team", representative_id: "lead_session", pinned: false },
    });
    const ordinary = conv("ordinary_session", "codex-native-ui", {
      project_id: projectId,
      family: { id: "ordinary", representative_id: "ordinary_session", pinned: false },
    });
    const child = (parent: Conversation) =>
      conv(parent.id + "_child", "codex-native-ui", {
        project_id: projectId,
        family: parent.family,
      });
    const personal = conv("personal_session", "codex-native-ui", { labels: roleLabels });
    mockConversations([role, lead, child(lead), ordinary, child(ordinary), personal]);
    let roleName = "Reviewer";
    let projectEnabled = true;
    let unavailable = false;
    let refused: "factory" | "identities" | null = null;
    const requests: string[] = [];
    const originalFetch = globalThis.fetch;
    vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = new URL(input instanceof Request ? input.url : String(input), location.origin)
        .pathname;
      if (path.startsWith(`/v1/projects/${projectId}/`)) {
        requests.push(path);
        if (refused && path.endsWith(`/${refused}`)) {
          return Response.json({ detail: "Forbidden" }, { status: 403 });
        }
        if (unavailable) return Response.json({ detail: "Unavailable" }, { status: 500 });
        if (path.endsWith("/factory")) {
          return Response.json({ enabled: projectEnabled, permission_level: 4 });
        }
        if (path.endsWith("/identities")) {
          return Response.json({
            data: [
              { id: roleId, name: roleName, active_session_id: "new_review_session" },
              { id: "orchestrator", name: "Lead", active_session_id: lead.id },
            ],
            next_cursor: null,
          });
        }
        throw new Error(`Unexpected project request: ${path}`);
      }
      return originalFetch(input, init);
    });
    onTestFinished(() => {
      vi.stubGlobal("fetch", originalFetch);
    });
    const enabledInfo = {
      ...FALLBACK_SERVER_INFO,
      factory_available: true,
      features: { ...FALLBACK_SERVER_INFO.features, factory: true },
    };
    const sidebar = renderSidebar(true, "/", undefined, enabledInfo);
    const row = (title: string) => screen.getByText(title).closest("li")!;
    const rowAvatar = () => within(row("Review work")).getByTestId("factory-avatar");
    await waitFor(() => expect(rowAvatar()).toHaveTextContent("R"));
    // The Lead stays visible while its children remain in Team.
    await waitFor(() => expect(screen.getByText(lead.id)).toBeVisible());
    expect(screen.queryByText(child(lead).id)).toBeNull();
    expect(screen.getByText(child(ordinary).id)).toBeVisible();
    const newRole = conv("new_review_session", "codex-native-ui", {
      project_id: projectId,
      labels: roleLabels,
    });
    mockConversations([role, lead, ordinary, personal, newRole]);
    sidebar.refresh();
    expect(screen.queryByText(newRole.id)).toBeNull();
    expect(rowAvatar()).toHaveTextContent("R");
    for (const session of [ordinary, personal]) {
      expect(within(row(session.id)).queryByTestId("factory-avatar")).not.toBeInTheDocument();
    }
    sidebar.queryClient.setQueryData<Partial<Session>>(["session", role.id], {
      id: role.id,
      projectId,
      labels: roleLabels,
      agentName: "codex-native-ui",
      harness: "codex-native",
    });
    const { conversationId, loadingConversation } = useChatStore.getState();
    onTestFinished(() => useChatStore.setState({ conversationId, loadingConversation }));
    useChatStore.setState({ conversationId: role.id, loadingConversation: true });
    const transcriptProps: TranscriptProps = {
      setConversationEl: vi.fn(),
      containerEl: null,
      scroller: null,
      setScroller: vi.fn(),
      sendScrollNonce: 0,
      hasMoreHistory: false,
      loadingMoreHistory: false,
      isMobileViewport: false,
      showsWorking: false,
      agentsError: null,
      sandboxLaunching: false,
      spacerMeasureRef: { current: null },
    };
    const chatTree = (info: ServerInfo, hasMoreHistory = false) => (
      <QueryClientProvider client={sidebar.queryClient}>
        <CapabilitiesProvider info={info}>
          <TooltipProvider>
            <MemoryRouter>
              <Transcript {...transcriptProps} hasMoreHistory={hasMoreHistory} />
            </MemoryRouter>
          </TooltipProvider>
        </CapabilitiesProvider>
      </QueryClientProvider>
    );
    const chat = render(chatTree(enabledInfo));
    expect(screen.queryByRole("img", { name: "Reviewer agent" })).not.toBeInTheDocument();
    chat.rerender(chatTree(enabledInfo, true));
    act(() => useChatStore.setState({ loadingConversation: false }));
    expect(screen.queryByRole("img", { name: "Reviewer agent" })).not.toBeInTheDocument();
    chat.rerender(chatTree(enabledInfo));
    const chatAvatar = within(screen.getByRole("img", { name: "Reviewer agent" })).getByTestId(
      "factory-avatar",
    );
    const color = rowAvatar().querySelector("[data-slot=avatar-fallback]")!.getAttribute("style");
    expect(chatAvatar.querySelector("[data-slot=avatar-fallback]")).toHaveAttribute("style", color);
    expect(
      screen.getByRole("img", { name: "Reviewer agent" }).querySelector("[data-harness-icon]"),
    ).toHaveAttribute("data-harness-icon", "codex");
    expect(requests.filter((path) => path.endsWith("/identities"))).toHaveLength(1);

    roleName = "Code Reviewer";
    await act(() =>
      sidebar.queryClient.invalidateQueries({ queryKey: factoryKeys.identities(projectId) }),
    );
    await waitFor(() => expect(rowAvatar()).toHaveTextContent("CR"));
    expect(rowAvatar().querySelector("[data-slot=avatar-fallback]")).toHaveAttribute(
      "style",
      color,
    );
    expect(screen.getByRole("img", { name: "Code Reviewer agent" })).toBeInTheDocument();

    unavailable = true;
    await act(() => sidebar.queryClient.invalidateQueries({ queryKey: ["factory", projectId] }));
    expect(rowAvatar()).toHaveTextContent("CR");
    expect(screen.getByRole("img", { name: "Code Reviewer agent" })).toBeInTheDocument();
    unavailable = false;

    projectEnabled = false;
    await act(() =>
      sidebar.queryClient.invalidateQueries({ queryKey: factoryKeys.settings(projectId) }),
    );
    await waitFor(() => expect(screen.queryAllByTestId("factory-avatar")).toHaveLength(0));
    projectEnabled = true;
    await act(() =>
      sidebar.queryClient.invalidateQueries({ queryKey: factoryKeys.settings(projectId) }),
    );
    await waitFor(() => expect(rowAvatar()).toHaveTextContent("CR"));

    chat.rerender(chatTree({ ...enabledInfo, factory_available: false }));
    expect(screen.queryByRole("img", { name: "Code Reviewer agent" })).not.toBeInTheDocument();
    chat.rerender(chatTree(enabledInfo));
    async function assertRefusalRecovery(endpoint: "factory" | "identities") {
      const queryKey =
        endpoint === "factory"
          ? factoryKeys.settings(projectId)
          : factoryKeys.identities(projectId);
      refused = endpoint;
      await act(() => sidebar.queryClient.invalidateQueries({ queryKey, exact: true }));
      await waitFor(() => expect(screen.queryAllByTestId("factory-avatar")).toHaveLength(0));
      expect(screen.queryByRole("img", { name: "Code Reviewer agent" })).not.toBeInTheDocument();
      refused = null;
      unavailable = true;
      await act(async () => {
        await sidebar.queryClient.invalidateQueries({ queryKey, exact: true });
        await new Promise<void>((resolve) => {
          setTimeout(resolve, 0);
        });
      });
      expect(screen.queryAllByTestId("factory-avatar")).toHaveLength(0);
      expect(screen.queryByRole("img", { name: "Code Reviewer agent" })).not.toBeInTheDocument();
      chat.rerender(<div />);
      mockConversations([ordinary, personal]);
      sidebar.refresh();
      mockConversations([role, lead, ordinary, personal]);
      sidebar.refresh();
      chat.rerender(chatTree(enabledInfo));
      await act(async () => {
        await sidebar.queryClient.invalidateQueries({ queryKey, exact: true });
        await new Promise<void>((resolve) => {
          setTimeout(resolve, 0);
        });
      });
      expect(screen.queryAllByTestId("factory-avatar")).toHaveLength(0);
      expect(screen.queryByRole("img", { name: "Code Reviewer agent" })).not.toBeInTheDocument();
      await act(async () => {
        sidebar.queryClient.setQueryData(queryKey, (cached: unknown) => cached);
        await new Promise<void>((resolve) => {
          setTimeout(resolve, 0);
        });
      });
      expect(screen.queryAllByTestId("factory-avatar")).toHaveLength(0);
      unavailable = false;
      await act(() => sidebar.queryClient.invalidateQueries({ queryKey, exact: true }));
      await waitFor(() => expect(rowAvatar()).toHaveTextContent("CR"));
      expect(screen.getByRole("img", { name: "Code Reviewer agent" })).toBeInTheDocument();
    }
    await assertRefusalRecovery("factory");
    await assertRefusalRecovery("identities");

    const rulesKey = [...factoryKeys.identities(projectId), "rules"] as const;
    const readRulesIdentities = () =>
      sidebar.queryClient.fetchInfiniteQuery({
        queryKey: rulesKey,
        queryFn: ({ pageParam, signal }) => listIdentities(projectId, { after: pageParam, signal }),
        initialPageParam: null as string | null,
        getNextPageParam: (page: Awaited<ReturnType<typeof listIdentities>>) => page.next_cursor,
        retry: false,
        staleTime: 0,
      });
    refused = "identities";
    await act(async () => {
      await expect(readRulesIdentities()).rejects.toMatchObject({ status: 403 });
      await new Promise<void>((resolve) => {
        setTimeout(resolve, 0);
      });
    });
    expect(screen.queryAllByTestId("factory-avatar")).toHaveLength(0);
    expect(screen.queryByRole("img", { name: "Code Reviewer agent" })).not.toBeInTheDocument();
    refused = null;
    unavailable = true;
    await act(async () => {
      await expect(readRulesIdentities()).rejects.toMatchObject({ status: 500 });
      await new Promise<void>((resolve) => {
        setTimeout(resolve, 0);
      });
    });
    expect(screen.queryAllByTestId("factory-avatar")).toHaveLength(0);
    unavailable = false;
    await act(() => readRulesIdentities());
    await waitFor(() => expect(rowAvatar()).toHaveTextContent("CR"));
    expect(screen.getByRole("img", { name: "Code Reviewer agent" })).toBeInTheDocument();
    sidebar.unmount();
    chat.unmount();

    mockConversations([ordinary, personal]);
    requests.length = 0;
    const ordinarySidebar = renderSidebar(true, "/", undefined, enabledInfo);
    await act(async () => {});
    expect(screen.queryAllByTestId("factory-avatar")).toHaveLength(0);
    expect(requests).toHaveLength(0);
    ordinarySidebar.unmount();

    mockConversations([role, lead, ordinary, personal]);
    requests.length = 0;
    renderSidebar(true, "/", undefined, { ...enabledInfo, factory_available: false });
    await act(async () => {});
    expect(screen.queryAllByTestId("factory-avatar")).toHaveLength(0);
    expect(requests).toHaveLength(0);
  });

  it("checks missing heads once per known Factory project and remembers a refused roster", async () => {
    const child = (projectId: string, id: string) =>
      conv(id, "worker", {
        project_id: projectId,
        family: { id: projectId, representative_id: projectId + "-head", pinned: false },
      });
    const reads: string[] = [];
    const original = identity.authenticatedFetch;
    const fetch = vi
      .spyOn(identity, "authenticatedFetch")
      .mockImplementation(async (path, init) => {
        if (path === "/v1/projects/order") return original(path, init);
        reads.push(String(path));
        if (String(path).includes("/refused/")) return new Response(null, { status: 403 });
        return Response.json({
          data: [{ id: "orchestrator", is_lead: true, active_session_id: "team-head" }],
          next_cursor: null,
        });
      });
    onTestFinished(() => fetch.mockRestore());
    const rows = [
      conv("grandchild", "worker", { project_id: "team", parent_session_id: "middle" }),
      conv("middle", "worker", { project_id: "team", parent_session_id: "team-head" }),
      child("team", "first"),
      child("team", "second"),
      child("refused", "visible"),
      child("ordinary", "ordinary-child"),
      child("complete", "complete-child"),
      conv("complete-head", "agent", { project_id: "complete" }),
    ];
    const info = {
      ...FALLBACK_SERVER_INFO,
      factory_available: true,
      features: { ...FALLBACK_SERVER_INFO.features, factory: true },
    };
    mockConversations(rows);
    const sidebar = renderSidebar(true, "/", undefined, info);
    act(() => {
      for (const id of ["team", "refused", "complete"]) {
        sidebar.queryClient.setQueryData(factoryKeys.settings(id), { enabled: true });
      }
    });
    await waitFor(() => expect(screen.queryByText("first")).toBeNull());
    expect(screen.queryByText("second")).toBeNull();
    expect(screen.queryByText("grandchild")).toBeNull();
    expect(screen.getByText("ordinary-child")).toBeVisible();
    expect(screen.getByText("visible")).toBeVisible();
    await waitFor(() =>
      expect(sidebar.queryClient.getQueryState(factoryKeys.identities("refused"))?.status).toBe(
        "error",
      ),
    );
    sidebar.unmount();
    mockConversations([child("refused", "later")]);
    const remounted = renderSidebar(true, "/", undefined, info);
    remounted.queryClient.setQueryData(factoryKeys.settings("refused"), { enabled: true });
    remounted.refresh();
    expect(screen.getByText("later")).toBeVisible();
    expect(reads.sort()).toEqual([
      "/v1/projects/refused/identities?limit=100&include_sessions=true",
      "/v1/projects/team/identities?limit=100&include_sessions=true",
    ]);
  });

  it("does not mark sessions shared with the viewer, in the list or under Pinned", () => {
    mockConversations([
      conv("shared_running", "Claude Code", { owner: "other@example.com", status: "running" }),
      conv("shared_pin", "Claude Code", { owner: "other@example.com", permission_level: 2 }),
    ]);
    seedPins(["shared_pin"]);
    renderSidebar();

    for (const filter of ["all", "shared", "mine", "archived"] as const) {
      selectSessionFilter(filter);
      const pinned = screen.getByText("Pinned").closest("section")!;
      expect(within(pinned).getByText("shared_pin")).toBeInTheDocument();
      expect(screen.queryByRole("img", { name: "Shared with others" })).toBeNull();
    }
    selectSessionFilter("all");
    const row = screen.getByText("shared_running").closest("li")!;
    expect(within(row).getByTestId("session-state-badge").parentElement).toHaveClass("right-1");
  });

  it("marks the viewer's own sessions only when the server says they're shared", () => {
    const viewer = vi.spyOn(identity, "getCurrentUserId").mockReturnValue("viewer@example.com");
    try {
      mockConversations([
        conv("owned_shared", "Claude Code", {
          owner: "viewer@example.com",
          shared_with_others: true,
        }),
        conv("owned_shared_running", "Claude Code", {
          owner: "viewer@example.com",
          shared_with_others: true,
          status: "running",
        }),
        conv("owned_shared_awaiting", "Claude Code", {
          owner: "viewer@example.com",
          shared_with_others: true,
          pending_elicitations_count: 1,
        }),
        conv("owned_private", "Claude Code", {
          owner: "viewer@example.com",
          shared_with_others: false,
        }),
        // Older servers omit the field; an owned row then shows no icon.
        conv("owned_legacy", "Claude Code", { owner: "viewer@example.com" }),
      ]);
      renderSidebar();
      selectSessionFilter("all");

      const sharedRow = screen.getByText("owned_shared").closest("li")!;
      // Fades with the state slot, including while the ⌘-number hint holds its edge.
      expect(within(sharedRow).getByRole("img", { name: "Shared with others" })).toHaveClass(
        "right-1",
        "md:group-hover:opacity-0",
        "group-has-[[data-session-shortcut-hint]]:opacity-0",
      );
      // The icon sits left of the session state, which keeps the rightmost slot.
      const runningRow = screen.getByText("owned_shared_running").closest("li")!;
      expect(within(runningRow).getByRole("img", { name: "Shared with others" })).toHaveClass(
        "right-8",
      );
      expect(within(runningRow).getByTestId("session-state-badge").parentElement).toHaveClass(
        "right-1",
      );
      // The natural-width "Needs response" pill reserves pr-29, so the icon sits
      // at that edge and the title reserve grows to cover both.
      const awaitingRow = screen.getByText("owned_shared_awaiting").closest("li")!;
      expect(within(awaitingRow).getByRole("img", { name: "Shared with others" })).toHaveClass(
        "right-29",
      );
      expect(awaitingRow.querySelector("a")).toHaveClass("pr-36");
      const privateRow = screen.getByText("owned_private").closest("li")!;
      expect(within(privateRow).queryByRole("img", { name: "Shared with others" })).toBeNull();
      const legacyRow = screen.getByText("owned_legacy").closest("li")!;
      expect(within(legacyRow).queryByRole("img", { name: "Shared with others" })).toBeNull();
    } finally {
      viewer.mockRestore();
    }
  });

  it("re-renders a rendered row when its shared flag flips", () => {
    const viewer = vi.spyOn(identity, "getCurrentUserId").mockReturnValue("viewer@example.com");
    try {
      const row = (shared: boolean) =>
        conv("owned", "Claude Code", { owner: "viewer@example.com", shared_with_others: shared });
      // A stable projects array keeps context churn from bypassing the memo comparator.
      projectRowsRef.current = [];
      mockConversations([row(false)]);
      const { refresh } = renderSidebar();
      expect(screen.queryByRole("img", { name: "Shared with others" })).toBeNull();

      mockConversations([row(true)]);
      refresh();
      expect(screen.getByRole("img", { name: "Shared with others" })).toBeInTheDocument();
    } finally {
      viewer.mockRestore();
    }
  });

  describe.each(["legacy", "grouping", "pinned"] as const)(
    "%s hover surface sharing explanation",
    (surface) => {
      it.each([true, false])("says shared with others only when shared is %s", async (shared) => {
        const viewer = vi.spyOn(identity, "getCurrentUserId").mockReturnValue("viewer@example.com");
        try {
          const id = `conv_shared_hint_${surface}`;
          const pinned = surface === "pinned";
          if (pinned) {
            projectsMock.push("Customer X");
            seedPins([id]);
          }
          mockConversations([
            conv(id, "Codex", {
              owner: "viewer@example.com",
              shared_with_others: shared,
              project_id: pinned ? "p_Customer X" : null,
              labels: {},
            }),
          ]);
          if (surface === "grouping") renderGroupingSidebar();
          else renderSidebar();

          const link = screen.getByRole("link", { name: id });
          if (pinned) fireEvent.focus(link);
          else fireEvent.pointerEnter(link, { pointerType: "mouse" });
          const content = await screen.findByTestId(
            pinned ? "pinned-project-flyout" : "session-tooltip-content",
          );
          if (shared) {
            expect(within(content).getByTestId("session-shared-hint")).toHaveTextContent(
              "Shared with others",
            );
          } else {
            expect(within(content).queryByTestId("session-shared-hint")).toBeNull();
          }
        } finally {
          viewer.mockRestore();
        }
      });
    },
  );

  it("flips a just-created session's row to its provisional first-prompt label", () => {
    mockConversations([
      conv("conv_opt", "Claude Code", {
        title: null,
        labels: { "omnigent.wrapper": "claude-code-native-ui" },
      }),
    ]);
    renderSidebar();

    // Before the landing form's stash lands (and for sessions born
    // elsewhere), the row reads as the wrapper name.
    expect(screen.getByText("Claude Code")).toBeInTheDocument();

    act(() => recordOptimisticTitle("conv_opt", "debug the login redirect"));

    const label = screen.getByText("debug the login redirect");
    expect(label).toHaveClass("italic", "text-muted-foreground");
    expect(screen.queryByText("Claude Code")).not.toBeInTheDocument();
  });

  it("renders a provisional (temp:) row as a bare navigable link with no mutating actions", () => {
    // A client-only temp row has no server session, so its per-row mutations
    // (kebab: rename/delete/archive/move/share) must be suppressed — invoking
    // them would POST to /v1/sessions/temp:* (Polly B-3).
    mockConversations([
      conv("temp:0a1b2c3d", "Claude Code", { title: "new chat", provisional: true }),
    ]);
    renderSidebar();

    // Navigable: the row is still a link into the (soon-to-exist) conversation.
    const link = screen.getByRole("link", { name: /new chat/ });
    expect(link).toHaveAttribute("href", expect.stringContaining("/c/temp:0a1b2c3d"));
    // But no action affordances until it's rekeyed to the real id.
    expect(screen.queryByRole("button", { name: "Conversation actions" })).not.toBeInTheDocument();
  });

  it.each([
    ["shared", "loading"],
    ["shared", "error"],
    ["all", "loading"],
    ["all", "error"],
    ["archived", "loading"],
    ["archived", "error"],
  ] as const)("keeps pins mounted and restores expanded projects after %s %s", (view, state) => {
    projectsMock.push("Work");
    mockConversations([
      conv("pinned-session", "Claude Code"),
      conv("filed-session", "Claude Code", { project_id: "p_Work", labels: {} }),
    ]);
    seedPins(["pinned-session"]);
    const original = useConvMock.getMockImplementation()!;
    const retry = vi.fn();
    const mineRetry = vi.fn();
    useConvMock.mockImplementation((...args) => {
      const query = original(...args);
      if (args[4] !== (view === "archived" ? "archived" : "shared")) {
        return { ...query, refetch: mineRetry };
      }
      return {
        ...query,
        data: undefined,
        isLoading: state === "loading",
        isError: state === "error",
        error: state === "error" ? new Error("unavailable") : null,
        refetch: retry,
      } as ReturnType<typeof useConversations>;
    });
    renderSidebar();
    fireEvent.click(screen.getByRole("button", { name: "Work" }));
    const pinned = screen.getByText("pinned-session");
    const filed = screen.getByText("filed-session");
    const filter = screen.getByTestId("session-filter");

    selectSessionFilter(view);

    expect(screen.getByText("pinned-session")).toBe(pinned);
    // Archived swaps folders to archived members; Shared hides Projects.
    if (view !== "all") expect(screen.queryByText("filed-session")).toBeNull();
    else expect(screen.getByText("filed-session")).toBe(filed);
    expect(screen.getByTestId("session-filter")).toBe(filter);
    const sessions = screen.getByRole("button", { name: "Sessions" }).closest("section")!;
    expect(within(sessions).getByRole("status")).toHaveTextContent(
      state === "loading" ? "Loading…" : /could not be loaded|Failed to load/,
    );
    if (state === "error") {
      fireEvent.click(within(sessions).getByRole("button", { name: "Retry" }));
      expect(retry).toHaveBeenCalledOnce();
    }
    selectSessionFilter("mine");
    expect(screen.getByText("pinned-session")).toBe(pinned);
    if (view !== "all") expect(screen.getByText("filed-session")).toBeInTheDocument();
    else expect(screen.getByText("filed-session")).toBe(filed);
  });

  it("reveals a thin, theme-aware scrollbar only while scrolling", () => {
    vi.useFakeTimers();
    try {
      mockConversations(THREE_TYPE_CONVERSATIONS);
      renderSidebar();

      const scroller = screen.getByLabelText("Conversations").querySelector("nav")!;
      expect(scroller).toHaveClass(
        "overflow-y-auto",
        "px-2",
        "[scrollbar-gutter:stable]",
        "[scrollbar-width:thin]",
      );
      expect(scroller.className).toContain("[&::-webkit-scrollbar]:w-2");
      expect(scroller).not.toHaveClass("[scrollbar-width:none]");
      expect(scroller.className).not.toContain("[&::-webkit-scrollbar]:hidden");

      expect(scroller).toHaveClass("[scrollbar-color:transparent_transparent]");
      expect(scroller.className).toContain("[&::-webkit-scrollbar-thumb]:bg-transparent");
      expect(scroller).not.toHaveClass("[scrollbar-color:var(--muted-foreground)_transparent]");
      expect(scroller.className).not.toContain("[&::-webkit-scrollbar-thumb]:bg-muted-foreground");

      // Scrolling reveals the thumb.
      act(() => {
        fireEvent.scroll(scroller, { target: { scrollTop: 40 } });
      });
      expect(scroller).toHaveClass("[scrollbar-color:var(--muted-foreground)_transparent]");
      expect(scroller.className).toContain("[&::-webkit-scrollbar-thumb]:bg-muted-foreground");

      // It hides again once scrolling settles.
      act(() => {
        vi.advanceTimersByTime(1000);
      });
      expect(scroller).toHaveClass("[scrollbar-color:transparent_transparent]");
      expect(scroller.className).toContain("[&::-webkit-scrollbar-thumb]:bg-transparent");
    } finally {
      vi.useRealTimers();
    }
  });

  it.each([false, true])(
    "shows a draft icon only beside unfinished composer content, muted=%s",
    (muted) => {
      mockConversations([
        conv("conv_draft", "Codex", {
          title: "Draft session",
          labels: muted ? { [MUTED_LABEL_KEY]: "1" } : {},
        }),
        conv("conv_empty", "Codex", { title: "Empty session" }),
      ]);
      renderSidebar();

      const draftRow = screen.getByText("Draft session").closest("li")!;
      const emptyRow = screen.getByText("Empty session").closest("li")!;
      expect(within(draftRow).queryByTestId("conversation-draft-indicator")).toBeNull();

      act(() => setSessionDraft("conv_draft", { text: "unfinished message", files: [] }));

      const indicator = within(draftRow).getByTestId("conversation-draft-indicator");
      expect(indicator).toHaveAccessibleName("Draft");
      expect(within(draftRow).queryByTestId("conversation-muted-icon")).toBeNull();
      expect(indicator.parentElement).toHaveClass("absolute", "right-1");
      expect(within(emptyRow).queryByTestId("conversation-draft-indicator")).toBeNull();
    },
  );

  it("uses balanced title padding until row actions are revealed", () => {
    mockConversations([conv("conv_balanced", "Codex", { title: "Balanced row title" })]);
    renderSidebar();

    const row = screen.getByText("Balanced row title").closest("a")!;
    // Mobile drops the pin + kebab, so at rest it reserves the same slim `pr-2`
    // as desktop; only desktop hover widens it for the revealed controls.
    expect(row).toHaveClass("pr-2");
    expect(row.className).not.toMatch(/(?:^|\s)pr-28(?:\s|$)/);
    expect(row.className).toContain("md:group-hover:pr-20");
    // Keyed on `:focus-visible`, matching when the trailing controls appear and
    // the state marker fades. `focus-within` would also fire for a plain click,
    // narrowing the reserve on the selected row while the marker stayed put.
    expect(row.className).toContain("md:group-has-[:focus-visible]:pr-20");
    expect(row.className).not.toContain("md:group-focus-within:pr-20");
    expect(row.className).not.toMatch(/(?:^|\s)md:pr-20(?:\s|$)/);
  });

  it("narrows the awaiting row's reserve on the same trigger that fades its tag", () => {
    // The "Needs response" tag is absolutely positioned, so the row's right
    // padding is the only thing keeping the title clear of it. If the padding
    // narrows on a trigger the tag's fade doesn't share, the title slides under
    // a still-visible tag — which is what a plain click did via `focus-within`.
    mockConversations([
      conv("conv_awaiting", "Claude Code", {
        title: "Awaiting row title",
        pending_elicitations_count: 1,
      }),
    ]);
    renderSidebar();

    const row = screen.getByText("Awaiting row title").closest("a")!;
    const tag = screen.getByTestId("session-state-badge");
    expect(tag).toHaveAttribute("data-state", "awaiting");

    // Every state that narrows the reserve must also fade the tag, and vice
    // versa, so the two can never disagree about whether the space is free.
    for (const trigger of ["md:group-hover:", "md:group-has-[:focus-visible]:"]) {
      expect(row.className).toContain(`${trigger}pr-20`);
      expect(tag.parentElement!.className).toContain(`${trigger}opacity-0`);
    }
    // `focus-within` fires for a plain mouse click, which the tag's fade does
    // not react to — the mismatch that put the title under the selected row's
    // tag.
    expect(row.className).not.toContain("focus-within");
  });

  it("centers a row's dot marker in a size-6 slot at the right-1 edge", () => {
    // The row dot and the collapsed-project dot share this geometry so they
    // line up vertically; keep the row side pinned here.
    mockConversations([
      conv("conv_running", "Claude Code", { title: "Running row", status: "running" }),
    ]);
    renderSidebar();

    const slot = screen.getByTestId("session-state-badge").parentElement!;
    expect(slot).toHaveClass("right-1", "w-6", "justify-center");
  });

  it("does not constrain a row's awaiting pill to the dot slot", () => {
    // The "Needs response" pill is wider than the dot markers; the size-6 box
    // would clip its label, so the pill keeps its natural width.
    mockConversations([
      conv("conv_awaiting", "Claude Code", {
        title: "Awaiting row",
        pending_elicitations_count: 1,
      }),
    ]);
    renderSidebar();

    const slot = screen.getByTestId("session-state-badge").parentElement!;
    expect(slot).toHaveClass("right-1");
    expect(slot).not.toHaveClass("w-6");
  });

  it.each([false, true])(
    "offers three Owner choices and defaults to Mine (local frontend: %s)",
    (local) => {
      isServerLocalMock.mockReturnValue(local);
      mockConversations([
        conv("conv_mine", "Claude Code"),
        conv("conv_shared", "Claude Code", { owner: "other@example.com" }),
      ]);
      renderSidebar();
      fireEvent.pointerDown(screen.getByTestId("session-filter"), { button: 0, ctrlKey: false });
      fireEvent.keyDown(screen.getByTestId("session-display-menu"), { key: "ArrowRight" });
      expect(screen.getByTestId("session-owner-mine")).toHaveAttribute("aria-checked", "true");
      expect(screen.getByTestId("session-owner-shared")).toHaveAttribute("aria-checked", "false");
      const owners = screen.getAllByRole("menuitemradio").map((item) => item.textContent);
      expect(owners).toEqual(["All", "Mine", "Others"]);
      chooseSidebarOwners("all");
      expect(screen.getByText("conv_mine")).toBeInTheDocument();
      expect(screen.getByText("conv_shared")).toBeInTheDocument();
    },
  );

  it("keeps the picked filter across a remount", () => {
    localStorage.clear();
    mockConversations([
      conv("conv_mine", "Claude Code"),
      conv("conv_shared", "Claude Code", { owner: "other@example.com" }),
    ]);
    renderSidebar();

    fireEvent.pointerDown(screen.getByTestId("session-filter"), { button: 0, ctrlKey: false });
    fireEvent.click(screen.getByTestId("session-filter-archived"));
    cleanup();
    renderSidebar();
    fireEvent.pointerDown(screen.getByTestId("session-filter"), { button: 0, ctrlKey: false });
    expect(screen.getByTestId("session-filter-archived")).toHaveAttribute("aria-checked", "true");
    fireEvent.keyDown(screen.getByTestId("session-display-menu"), { key: "ArrowRight" });
    expect(screen.getByTestId("session-owner-mine")).toHaveAttribute("aria-checked", "true");
    expect(screen.getByTestId("session-owner-shared")).toHaveAttribute("aria-checked", "false");

    cleanup();
    localStorage.clear();
    renderSidebar();

    // Pick a non-default slice (default is "mine") so the remount below proves
    // the pick was persisted, not just that we landed back on the default.
    selectSessionFilter("shared");
    expect(screen.queryByText("conv_mine")).toBeNull();

    // Fresh mount re-reads localStorage: still scoped to shared sessions. If
    // this fails, the pick lived only in memory and a reload silently snapped
    // the list back to the default.
    cleanup();
    renderSidebar();
    expect(screen.getByText("conv_shared")).toBeInTheDocument();
    expect(screen.queryByText("conv_mine")).toBeNull();
    fireEvent.pointerDown(screen.getByTestId("session-filter"), {
      button: 0,
      ctrlKey: false,
      pointerType: "mouse",
    });
    fireEvent.keyDown(screen.getByTestId("session-display-menu"), { key: "ArrowRight" });
    expect(screen.getByTestId("session-owner-shared")).toHaveAttribute("aria-checked", "true");
  });

  it("withholds the conversation list until identity is ready", () => {
    mockConversations([conv("conv_mine", "Claude Code")]);
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const tree = (identityReady: boolean) => (
      <QueryClientProvider client={qc}>
        <SidebarDataProvider identityReady={identityReady}>
          <ExtensionCatalogProvider extensions={[]}>
            <TooltipProvider>
              <MemoryRouter>
                <Sidebar open onClose={vi.fn()} />
              </MemoryRouter>
            </TooltipProvider>
          </ExtensionCatalogProvider>
        </SidebarDataProvider>
      </QueryClientProvider>
    );
    const { rerender } = render(tree(false));

    expect(screen.queryByTestId("sidebar-conversation-list")).toBeNull();
    expect(screen.getByRole("status")).toHaveTextContent("Loading sessions");

    rerender(tree(true));
    expect(screen.getByTestId("sidebar-conversation-list")).toBeInTheDocument();
    expect(screen.getByText("conv_mine")).toBeInTheDocument();
  });

  it("leaves Shared when runtime policy makes it unavailable", () => {
    writeSidebarOwnerFilter("shared");
    mockConversations([
      conv("conv_mine", "Claude Code"),
      conv("conv_shared", "Claude Code", { owner: "other@example.com" }),
    ]);
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const tree = (config: SidebarConfig) => (
      <QueryClientProvider client={qc}>
        <SidebarDataProvider config={config}>
          <ExtensionCatalogProvider extensions={[]}>
            <TooltipProvider>
              <MemoryRouter>
                <Sidebar open onClose={vi.fn()} />
              </MemoryRouter>
            </TooltipProvider>
          </ExtensionCatalogProvider>
        </SidebarDataProvider>
      </QueryClientProvider>
    );
    const { rerender } = render(tree(sidebarConfig));
    expect(screen.getByText("conv_shared")).toBeInTheDocument();

    rerender(tree({ ...sidebarConfig, sharedAvailable: false }));

    expect(screen.getByText("conv_mine")).toBeInTheDocument();
    expect(screen.queryByText("conv_shared")).toBeNull();
    expect(readSidebarOwnerFilter(true)).toBe("shared");
    fireEvent.pointerDown(screen.getByTestId("session-filter"), {
      button: 0,
      ctrlKey: false,
      pointerType: "mouse",
    });
    fireEvent.keyDown(screen.getByTestId("session-display-menu"), { key: "ArrowRight" });
    expect(screen.getByTestId("session-owner-mine")).toHaveAttribute("aria-checked", "true");
    expect(screen.queryByTestId("session-owner-shared")).toBeNull();
  });

  it("drops a persisted Shared filter on a single-user server", () => {
    // A backend without sharing drops a saved Others-only scope.
    writeSidebarOwnerFilter("shared");
    isServerLocalMock.mockReturnValue(true);
    mockConversations([conv("conv_mine", "Claude Code")]);
    renderSidebar(true, "/", undefined, undefined, [], undefined, {
      ...sidebarConfig,
      sharedAvailable: false,
    });

    expect(screen.getByText("conv_mine")).toBeInTheDocument();
    fireEvent.pointerDown(screen.getByTestId("session-filter"), {
      button: 0,
      ctrlKey: false,
      pointerType: "mouse",
    });
    fireEvent.keyDown(screen.getByTestId("session-display-menu"), { key: "ArrowRight" });
    expect(screen.getByTestId("session-owner-mine")).toHaveAttribute("aria-checked", "true");
    expect(screen.queryByTestId("session-owner-shared")).toBeNull();
  });

  it("shows archived sessions only under the Archived filter", () => {
    mockConversations([
      conv("conv_live", "Claude Code"),
      conv("conv_done", "Claude Code", { archived: true }),
    ]);
    renderSidebar();

    // Every other filter hides archived sessions.
    expect(screen.getByText("conv_live")).toBeInTheDocument();
    expect(screen.queryByText("conv_done")).toBeNull();

    // The Archived filter shows them, and only them.
    selectSessionFilter("archived");
    expect(screen.getByText("conv_done")).toBeInTheDocument();
    expect(screen.queryByText("conv_live")).toBeNull();
  });

  it("re-scopes the list across Owner and Archived combinations, in both directions", () => {
    mockConversations([
      conv("conv_owned", "Claude Code", { permission_level: 4 }),
      conv("conv_from_other", "Claude Code", {
        owner: "other@example.test",
        permission_level: 1,
      }),
      conv("conv_archived", "Claude Code", {
        permission_level: 4,
        archived: true,
      }),
      conv("conv_archived_other", "Claude Code", {
        owner: "other@example.test",
        permission_level: 1,
        archived: true,
      }),
    ]);
    renderSidebar();

    const visible = () => ({
      owned: screen.queryByText("conv_owned") !== null,
      shared: screen.queryByText("conv_from_other") !== null,
      archived: screen.queryByText("conv_archived") !== null,
      sharedArchived: screen.queryByText("conv_archived_other") !== null,
    });

    expect(visible()).toEqual({
      owned: true,
      shared: false,
      archived: false,
      sharedArchived: false,
    });

    for (const owner of ["all", "shared", "mine"] as const) {
      fireEvent.pointerDown(screen.getByTestId("session-filter"), {
        button: 0,
        ctrlKey: false,
      });
      fireEvent.keyDown(screen.getByTestId("session-display-menu"), { key: "ArrowRight" });
      chooseSidebarOwners(owner);
      const mine = owner === "all" || owner === "mine";
      const shared = owner === "all" || owner === "shared";
      for (const archived of [false, true, false]) {
        fireEvent.pointerDown(screen.getByTestId("session-filter"), {
          button: 0,
          ctrlKey: false,
        });
        const archiveOption = screen.getByTestId("session-filter-archived");
        if ((archiveOption.getAttribute("aria-checked") === "true") !== archived)
          fireEvent.click(archiveOption);
        fireEvent.keyDown(screen.getByTestId("session-display-menu"), { key: "ArrowRight" });
        expect(screen.getByTestId(`session-owner-${owner}`)).toHaveAttribute(
          "aria-checked",
          "true",
        );
        fireEvent.keyDown(document.activeElement!, { key: "Escape" });
        fireEvent.keyDown(document.activeElement!, { key: "Escape" });
        expect(visible()).toEqual({
          owned: mine && !archived,
          shared: shared && !archived,
          archived: mine && archived,
          sharedArchived: shared && archived,
        });
      }
    }
  });

  it("keeps the filter menu reachable when the chosen filter matches nothing", () => {
    // The filter lives on the Sessions header. Hiding that header on an empty
    // slice would strand the viewer on, say, Archived with no way back.
    mockConversations([conv("conv_live", "Claude Code")]);
    renderSidebar();

    selectSessionFilter("archived");
    expect(screen.queryByText("conv_live")).toBeNull();
    expect(screen.getAllByText("No sessions")[0]).toBeInTheDocument();

    // Still there, and still able to switch back.
    expect(screen.getByTestId("session-filter")).toBeInTheDocument();
    selectSessionFilter("all");
    expect(screen.getByText("conv_live")).toBeInTheDocument();
  });

  it("requests mine and shared scopes without an all-sessions scan", () => {
    mockConversations(THREE_TYPE_CONVERSATIONS);
    renderSidebar();
    const calls = useConvMock.mock.calls;
    expect(calls.some((call) => call[1] === true)).toBe(false);
    expect(calls.find((call) => call[4] === "mine")?.[2]).toMatchObject({
      refreshIntervalMs: 60_000,
    });
    expect(calls.find((call) => call[4] === "shared")?.[2]).toMatchObject({
      refreshIntervalMs: 180_000,
    });
  });

  it("opens the command palette when the Search button is clicked", () => {
    mockConversations(THREE_TYPE_CONVERSATIONS);
    const onOpenSearch = vi.fn();
    renderSidebar(true, "/", onOpenSearch);

    // Session search moved into the command palette: the sidebar box is now a
    // button that opens it rather than an inline filter input.
    fireEvent.click(screen.getByTestId("sidebar-search-button"));
    expect(onOpenSearch).toHaveBeenCalledTimes(1);
  });

  it("swaps the card content to the settings section nav on /settings", () => {
    mockConversations(THREE_TYPE_CONVERSATIONS);
    renderSidebar(true, "/settings");

    // The same card now shows the settings nav (Back to app + sections),
    // not the conversation search/list.
    expect(screen.queryByTestId("sidebar-search-button")).toBeNull();
    expect(screen.getByRole("link", { name: "Back" })).toHaveAttribute("href", "/");
    expect(screen.getByTestId("settings-nav-appearance")).toHaveAttribute(
      "href",
      "/settings/appearance",
    );
    expect(screen.getByTestId("settings-nav-archived")).toHaveAttribute(
      "href",
      "/settings/archived",
    );
  });

  it("docks the settings menu beside the page on a wide phone, collapsing from its header", () => {
    const mediaQuery = window.matchMedia("(max-width: 1180.98px)");
    const matchMedia = vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
      ...mediaQuery,
      media: query,
      matches: query.includes("min-width: 600px") || query === "(max-width: 1180.98px)",
    }));
    try {
      mockConversations(THREE_TYPE_CONVERSATIONS);
      const onClose = vi.fn();
      renderSidebar(true, "/settings", undefined, undefined, [], onClose);

      expect(screen.getByRole("complementary", { name: "Conversations" })).toHaveClass(
        "max-md:w-[var(--omnigent-sidebar-width)]",
      );
      // Docked beside the page, the sidebar keeps its separator and adds a
      // pointer-only band that straddles the divider for a finger.
      expect(screen.getByRole("separator", { name: "Resize sidebar" })).toHaveClass("max-md:block");
      const gutter = screen.getByTestId("sidebar-resize-gutter");
      expect(gutter).toHaveAttribute("aria-hidden", "true");
      expect(gutter).toHaveStyle({ left: "320px" }); // the default width's divider
      // Only touch reaches back over the sidebar, clear of a mouse's list scrollbar.
      expect(gutter).toHaveClass("w-[18px]", "pointer-coarse:-ml-4", "pointer-coarse:w-[34px]");
      fireEvent.click(screen.getByTestId("settings-nav-appearance"));
      expect(onClose).not.toHaveBeenCalled();
      fireEvent.click(screen.getByRole("button", { name: "Close sidebar" }));
      expect(onClose).toHaveBeenCalledOnce();
    } finally {
      matchMedia.mockRestore();
    }
  });

  it("keeps navigation controls in the header and moves Settings to the footer", async () => {
    mockConversations(THREE_TYPE_CONVERSATIONS);
    renderSidebar();

    const headerActions = screen.getByTestId("sidebar-header-actions");
    const search = within(headerActions).getByTestId("sidebar-search-button");

    expect(search).toHaveAttribute("aria-label", "Search");
    expect(search).toHaveAttribute("data-size", "icon-xs");
    expect(search).toHaveClass("size-6", "rounded-[var(--radius-md)]");
    expect(search).not.toHaveClass("rounded-sm");
    expect(search.querySelector("svg")).toHaveClass("size-4");
    expect(search.querySelector("svg")).not.toHaveClass("ui-icon");
    expect(within(headerActions).queryByLabelText("Settings")).toBeNull();
    const collapse = within(headerActions).getByRole("button", { name: "Close sidebar" });
    expect(collapse).toHaveAttribute("data-size", "icon-xs");
    expect(collapse).toHaveClass("size-6", "rounded-[var(--radius-md)]");
    const historyNavigation = within(headerActions).getByTestId("history-navigation-buttons");
    expect(within(historyNavigation).getByRole("button", { name: "Back" })).toHaveClass("size-6");
    expect(within(historyNavigation).getByRole("button", { name: "Forward" })).toHaveClass(
      "size-6",
    );
    expect(within(headerActions).queryByTestId("inbox-button")).toBeNull();
    expect(await screen.findByTestId("sidebar-profile-settings")).toHaveAttribute(
      "href",
      "/settings",
    );
  });

  it("renders the profile footer outside the Electron shell", async () => {
    mockConversations(THREE_TYPE_CONVERSATIONS);
    renderSidebar();

    expect(await screen.findByTestId("sidebar-profile-settings")).toBeInTheDocument();
    expect(screen.getByTestId("sidebar-server-picker")).toBeInTheDocument();
    expect(screen.getByTestId("sidebar-server-picker-row")).toBeInTheDocument();
  });

  it("renders Inbox as its own primary navigation row", () => {
    mockConversations(THREE_TYPE_CONVERSATIONS);
    renderSidebar();

    const primaryNav = screen.getByTestId("sidebar-primary-nav");
    const inbox = within(primaryNav).getByTestId("inbox-button");
    const newChat = within(primaryNav).getByTestId("new-chat-button");

    expect(inbox).toHaveAttribute("href", "/inbox");
    expect(inbox).toHaveClass(
      "sidebar-row",
      "h-auto",
      "min-h-0",
      "w-full",
      "justify-start",
      "gap-2",
      "px-2",
      "py-1.5",
      "md:py-1",
    );
    expect(inbox).toHaveClass("hover:bg-muted", "hover:text-foreground", "dark:hover:bg-muted/50");
    expect(inbox.className).not.toContain("sidebar-hover");
    expect(inbox).not.toHaveClass("h-8");
    expect(newChat.querySelector("svg")).toHaveClass("text-[var(--sidebar-active-foreground)]");
    expect(inbox.querySelector("svg")).toHaveClass("text-muted-foreground");
    expect(within(inbox).getByText("Inbox")).toBeInTheDocument();
    expect(within(primaryNav).queryByTestId("toggle-selection-mode")).toBeNull();
  });

  it("paints the Inbox count with the shared active treatment while Inbox is inactive", () => {
    // Off the /inbox route the badge is the only carrier of the count's
    // treatment, so it wears the same --sidebar-active wash and foreground as
    // a selected session row.
    mockConversations([conv("conv_awaiting", "Claude Code", { pending_elicitations_count: 2 })]);
    renderSidebar();

    const inbox = screen.getByTestId("inbox-button");
    expect(inbox).not.toHaveClass("bg-[var(--sidebar-active)]");
    const badge = within(inbox).getByLabelText("2 inbox items waiting");
    expect(badge).toHaveClass(
      "bg-[var(--sidebar-active)]",
      "text-[var(--sidebar-active-foreground)]",
    );
    expect(badge.className).not.toContain("brand-accent");
  });

  it.each([
    { approvals: 0, automations: 0, label: "0 inbox items waiting", badge: "+" },
    { approvals: 0, automations: 1, label: "1 inbox item waiting", badge: "1+" },
    { approvals: 2, automations: 1, label: "3 inbox items waiting", badge: "3+" },
  ])(
    "combines $approvals approvals and $automations failures until all task pages are checked",
    ({ approvals, automations, label, badge }) => {
      const automationInbox = vi.spyOn(automationInboxHook, "useAutomationInbox");
      const failure = {
        taskId: "task",
        taskName: "Report",
        runId: "run",
        scheduledAt: 100,
        finishedAt: 101,
        errorCode: "host_offline",
      };
      const state = {
        items: automations ? [failure] : [],
        hasNextPage: true,
      } as unknown as ReturnType<typeof automationInboxHook.useAutomationInbox>;
      automationInbox.mockReturnValue(state);
      try {
        mockConversations([
          conv("conv_awaiting", "Claude Code", { pending_elicitations_count: approvals }),
        ]);
        const first = renderSidebar();
        expect(
          within(screen.getByTestId("inbox-button")).getByLabelText(
            `${label}; more automations not yet checked`,
          ),
        ).toHaveTextContent(badge);
        first.unmount();
        automationInbox.mockReturnValue({ ...state, hasNextPage: false });
        renderSidebar();
        const inbox = within(screen.getByTestId("inbox-button"));
        expect(inbox.queryByLabelText(/more automations/)).toBeNull();
        if (approvals + automations) {
          expect(inbox.getByLabelText(label)).toHaveTextContent(String(approvals + automations));
        } else expect(inbox.queryByText("+")).toBeNull();
      } finally {
        automationInbox.mockRestore();
      }
    },
  );

  it("calls a capped suggestion count a floor, since the server stopped counting at it", () => {
    const proactiveInbox = vi.spyOn(proactiveInboxHook, "useProactiveInbox");
    const base = proactiveInbox.getMockImplementation()?.(true);
    proactiveInbox.mockReturnValue({
      ...(base as ReturnType<typeof proactiveInboxHook.useProactiveInbox>),
      items: [],
      unreadCount: 100,
      unreadCountCapped: true,
    });
    try {
      mockConversations([]);
      renderSidebar();
      const inbox = within(screen.getByTestId("inbox-button"));
      expect(inbox.getByLabelText("At least 100 inbox items waiting")).toHaveTextContent("100+");
      cleanup();

      // Unchecked automations qualify the same label rather than replacing it.
      const automationInbox = vi.spyOn(automationInboxHook, "useAutomationInbox");
      automationInbox.mockReturnValue({
        items: [],
        hasNextPage: true,
      } as unknown as ReturnType<typeof automationInboxHook.useAutomationInbox>);
      try {
        mockConversations([]);
        renderSidebar();
        expect(
          within(screen.getByTestId("inbox-button")).getByLabelText(
            "At least 100 inbox items waiting; more automations not yet checked",
          ),
        ).toHaveTextContent("100+");
      } finally {
        automationInbox.mockRestore();
      }
    } finally {
      proactiveInbox.mockRestore();
    }
  });

  it.each(["/", "/inbox"])("leaves unread sessions out of the Inbox badge on %s", (route) => {
    // The row dot already flags them; the badge counts only what needs the viewer.
    seedReadState([
      { id: "conv_done", viewer_last_seen: 199 },
      { id: "conv_failed", viewer_last_seen: 199 },
    ]);
    mockConversations([
      conv("conv_done", "Codex", { status: "idle", updated_at: 200 }),
      conv("conv_failed", "Codex", { status: "failed", updated_at: 200 }),
      conv("conv_awaiting", "Claude Code", { pending_elicitations_count: 1 }),
    ]);
    renderSidebar(true, route);

    const row = screen.getByRole("link", { name: /conv_done/ }).closest("li")!;
    expect(within(row).getByRole("img", { name: "New messages" })).toBeInTheDocument();
    expect(
      within(screen.getByTestId("inbox-button")).getByLabelText("1 inbox item waiting"),
    ).toHaveTextContent("1");
  });

  it("lets the active Inbox row show through the count badge", () => {
    // On /inbox the row itself paints the translucent --sidebar-active wash.
    // The badge keeps the shared active foreground but stays transparent so
    // the wash is not double-composited into a darker fill.
    mockConversations([conv("conv_awaiting", "Claude Code", { pending_elicitations_count: 2 })]);
    renderSidebar(true, "/inbox");

    const inbox = screen.getByTestId("inbox-button");
    expect(inbox).toHaveClass(
      "bg-[var(--sidebar-active)]",
      "text-[var(--sidebar-active-foreground)]",
    );
    const badge = within(inbox).getByLabelText("2 inbox items waiting");
    expect(badge).toHaveClass("bg-transparent", "text-[var(--sidebar-active-foreground)]");
    expect(badge).not.toHaveClass("bg-[var(--sidebar-active)]");
  });

  it("hides Usage navigation while the release feature is off", () => {
    mockConversations(THREE_TYPE_CONVERSATIONS);
    renderSidebar();

    expect(screen.queryByTestId("usage-nav")).toBeNull();
  });

  it("shows and highlights Usage navigation when the release feature is on", () => {
    mockConversations(THREE_TYPE_CONVERSATIONS);
    renderSidebar(true, "/usage", undefined, {
      ...FALLBACK_SERVER_INFO,
      features: { usage_page: true },
    });

    const usage = screen.getByTestId("usage-nav");
    expect(usage).toHaveAttribute("href", "/usage");
    expect(usage).toHaveClass("bg-[var(--sidebar-active)]");
  });

  it("hides Workflows navigation while the release feature is off", () => {
    mockConversations(THREE_TYPE_CONVERSATIONS);
    renderSidebar();

    expect(screen.queryByTestId("workflows-nav")).toBeNull();
  });

  it("shows and highlights Workflows navigation when the release feature is on", () => {
    mockConversations(THREE_TYPE_CONVERSATIONS);
    renderSidebar(true, "/workflows", undefined, {
      ...FALLBACK_SERVER_INFO,
      features: { workflows: true },
    });

    const workflows = screen.getByTestId("workflows-nav");
    expect(workflows).toHaveAttribute("href", "/workflows");
    expect(workflows).toHaveClass("bg-[var(--sidebar-active)]");
  });

  it("hides Canvas navigation while the release feature is off", () => {
    mockConversations(THREE_TYPE_CONVERSATIONS);
    renderSidebar(true, "/canvas");

    expect(screen.queryByTestId("canvas-nav")).toBeNull();
  });

  it("renders and highlights the Canvas nav row without lighting New session", () => {
    mockConversations(THREE_TYPE_CONVERSATIONS);
    renderSidebar(true, "/canvas", undefined, {
      ...FALLBACK_SERVER_INFO,
      features: { canvas: true },
    });

    const canvas = screen.getByTestId("canvas-nav");
    expect(canvas).toHaveAttribute("href", "/canvas");
    expect(canvas).toHaveAttribute("aria-current", "page");
    expect(canvas).toHaveClass("bg-[var(--sidebar-active)]");
    expect(screen.getByTestId("new-chat-button")).not.toHaveClass("bg-[var(--sidebar-active)]");
  });

  it.each(["/canvas", "/canvas/c/conv_one"])(
    "keeps the Canvas navigation destination on the selected project at %s",
    (pathname) => {
      mockConversations(THREE_TYPE_CONVERSATIONS);
      renderSidebar(true, `${pathname}?canvas=project`, undefined, {
        ...FALLBACK_SERVER_INFO,
        features: { canvas: true },
      });

      expect(screen.getByTestId("canvas-nav")).toHaveAttribute("href", "/canvas?canvas=project");
      expect(screen.getByTestId("canvas-nav")).toHaveAttribute("aria-current", "page");
    },
  );

  it("keeps filtering visible while session selection remains hover-revealed", () => {
    mockConversations(THREE_TYPE_CONVERSATIONS);
    renderSidebar();

    const sessionsSection = screen.getByText("Sessions").closest("section");
    expect(sessionsSection).not.toBeNull();

    const newSession = within(sessionsSection!).getByRole("link", {
      name: "New session",
    });
    expect(newSession).toHaveAttribute("data-testid", "sessions-new-session");
    expect(newSession).toHaveAttribute("href", "/");
    expect(newSession).toHaveAttribute("data-size", "icon-xs");
    expect(newSession).toHaveClass("text-muted-foreground", "hover:text-foreground");
    expect(newSession).not.toHaveTextContent("New session");

    const selectSessions = within(sessionsSection!).getByRole("button", {
      name: "Select sessions",
    });
    expect(selectSessions).toHaveAttribute("data-testid", "toggle-selection-mode");
    expect(selectSessions).toHaveAttribute("data-size", "icon-xs");
    expect(selectSessions).toHaveClass("text-muted-foreground", "hover:text-foreground");
    expect(selectSessions).not.toHaveTextContent("Select sessions");
    expect(
      newSession.compareDocumentPosition(selectSessions) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
    expect(selectSessions.parentElement).toHaveClass("flex", "gap-0.5");
    expect(selectSessions.parentElement?.parentElement).toHaveClass(
      "md:opacity-0",
      "md:group-hover/header:opacity-100",
      "md:group-has-[[data-header-controls]:focus-within]/header:opacity-100",
      "md:group-has-[[data-testid=session-filter][aria-expanded=true]]/header:opacity-100",
    );

    const filterSessions = within(sessionsSection!).getByRole("button", {
      name: "Filter sessions",
    });
    // The filter never fades; its persistent-action wrapper re-enables hit-testing
    // inside the pointer-events-gated outer box (see the overlay hit-test spec below).
    const filterTooltipTrigger = filterSessions.parentElement!;
    const filterPersistentAction = filterTooltipTrigger.parentElement!;
    expect(filterTooltipTrigger).not.toHaveClass("md:opacity-0");
    expect(filterPersistentAction).toHaveClass("pointer-events-auto", "flex");
    expect(filterPersistentAction.parentElement).toHaveClass("absolute", "right-1", "flex");

    fireEvent.click(selectSessions);
    expect(screen.getByRole("button", { name: "Exit selection mode" })).toBeInTheDocument();
    expect(within(sessionsSection!).queryByRole("button", { name: "Select sessions" })).toBeNull();
    expect(within(sessionsSection!).queryByRole("link", { name: "New session" })).toBeNull();
  });

  it("renders the 'Automations' nav row directly under 'New session' and routes to /tasks", () => {
    mockConversations(THREE_TYPE_CONVERSATIONS);
    renderSidebar(true, "/", undefined, AUTOMATIONS_INFO);

    const scheduled = screen.getByTestId("scheduled-tasks-nav");
    // Full-width nav ROW (a link), labeled "Automations", pointing at /tasks —
    // not the old top-right icon button.
    expect(scheduled).toHaveAttribute("href", "/tasks");
    expect(scheduled).toHaveTextContent("Automations");
    // The removed icon-button version must be gone.
    expect(screen.queryByTestId("scheduled-tasks-button")).toBeNull();

    // It sits in the primary nav group right after "New session" and before
    // the "Inbox" row. Compare document order. (The search box now renders
    // above this nav group upstream, so we anchor to New session + Inbox — the
    // two items actually adjacent to Scheduled — rather than the search box.)
    const newSession = screen.getByTestId("new-chat-button");
    const inbox = screen.getByTestId("inbox-button");
    expect(newSession.compareDocumentPosition(scheduled) & Node.DOCUMENT_POSITION_FOLLOWING).toBe(
      Node.DOCUMENT_POSITION_FOLLOWING,
    );
    expect(scheduled.compareDocumentPosition(inbox) & Node.DOCUMENT_POSITION_FOLLOWING).toBe(
      Node.DOCUMENT_POSITION_FOLLOWING,
    );
  });

  it("reveals the new-session shortcut within the row on hover or keyboard focus", () => {
    mockConversations(THREE_TYPE_CONVERSATIONS);
    renderSidebar();

    const newSession = screen.getByTestId("new-chat-button");
    const shortcut = newSession.querySelector<HTMLElement>('[data-slot="shortcut-keys"]');

    expect(newSession).toHaveAttribute("aria-keyshortcuts", `${ARIA_MOD_KEY}+Shift+O`);
    expect(
      Array.from(newSession.querySelectorAll('[data-slot="kbd"]'), (key) => key.textContent),
    ).toEqual([MOD_KEY, isMacPlatform() ? SHIFT_KEY : "Shift", "O"]);
    expect(shortcut).toHaveClass(
      "absolute",
      "top-1/2",
      "right-2",
      "-translate-y-1/2",
      "opacity-0",
      "group-focus-visible/new-session:opacity-100",
      "md:group-hover/new-session:opacity-100",
    );
  });

  it("hides the 'Automations' nav row when automations are off for the caller", () => {
    mockConversations(THREE_TYPE_CONVERSATIONS);
    renderSidebar(true, "/", undefined, { ...AUTOMATIONS_INFO, automations_enabled: false });

    expect(screen.queryByTestId("scheduled-tasks-nav")).toBeNull();
    expect(screen.getByTestId("new-chat-button")).toBeInTheDocument();
  });

  it("marks the 'Automations' nav row active when on /tasks", () => {
    mockConversations(THREE_TYPE_CONVERSATIONS);
    renderSidebar(true, "/tasks", undefined, AUTOMATIONS_INFO);

    // Active/selected state uses the SAME shared active-highlight as the sibling
    // nav rows (New session / Inbox) — the `--sidebar-active` pill, not an
    // ad-hoc bg-muted.
    expect(screen.getByTestId("scheduled-tasks-nav")).toHaveClass(
      "bg-[var(--sidebar-active)]",
      "dark:hover:bg-[var(--sidebar-active)]",
      "dark:hover:text-[var(--sidebar-active-foreground)]",
    );
  });

  it("renders and activates an extension nav row without activating core rows", () => {
    mockConversations(THREE_TYPE_CONVERSATIONS);
    renderSidebar(true, "/extensions/acme.review/inbox", undefined, undefined, [TEST_EXTENSION]);

    const extension = screen.getByTestId("extension-nav-acme.review.primary-nav");
    expect(extension).toHaveAttribute("href", "/extensions/acme.review/inbox");
    expect(extension).toHaveAttribute("aria-current", "page");
    expect(screen.getByTestId("new-chat-button")).not.toHaveAttribute("aria-current");
    expect(screen.getByTestId("inbox-button")).not.toHaveAttribute("aria-current");
  });

  it("closes the mobile sidebar when an extension nav row is selected", () => {
    mockConversations(THREE_TYPE_CONVERSATIONS);
    const onClose = vi.fn();
    renderSidebar(true, "/", undefined, undefined, [TEST_EXTENSION], onClose);

    fireEvent.click(screen.getByTestId("extension-nav-acme.review.primary-nav"));

    expect(onClose).toHaveBeenCalledOnce();
  });

  it("leaves the primary nav unchanged for an empty extension catalog", () => {
    mockConversations(THREE_TYPE_CONVERSATIONS);
    renderSidebar(true, "/", undefined, AUTOMATIONS_INFO);

    expect(screen.queryByTestId(/^extension-nav-/)).toBeNull();
    expect(screen.getByTestId("new-chat-button")).toBeInTheDocument();
    expect(screen.getByTestId("scheduled-tasks-nav")).toBeInTheDocument();
    expect(screen.getByTestId("inbox-button")).toBeInTheDocument();
  });

  it("marks Workflows active (not New session) on a workflow's page", () => {
    mockConversations(THREE_TYPE_CONVERSATIONS);
    renderSidebar(true, "/workflows/1e7bf4052f44451895933c8413947d27", undefined, {
      ...FALLBACK_SERVER_INFO,
      features: { workflows: true },
    });

    expect(screen.getByTestId("workflows-nav")).toHaveClass("bg-[var(--sidebar-active)]");
    expect(screen.getByTestId("new-chat-button")).not.toHaveClass("bg-[var(--sidebar-active)]");
  });

  it("leaves New session inactive on a nested-agent composer", () => {
    mockConversations(THREE_TYPE_CONVERSATIONS);
    renderSidebar(true, "/?sibling=conv_one");

    expect(screen.getByTestId("new-chat-button")).not.toHaveClass("bg-[var(--sidebar-active)]");
    expect(screen.getByTestId("new-chat-button")).not.toHaveAttribute("aria-current");
  });

  it("marks Automations active (not New session) on /tasks/:taskId (detail route)", () => {
    mockConversations(THREE_TYPE_CONVERSATIONS);
    renderSidebar(true, "/tasks/task_abc123", undefined, AUTOMATIONS_INFO);

    // Automations is highlighted on the detail route — same pill as the list page.
    expect(screen.getByTestId("scheduled-tasks-nav").className).toContain(
      "bg-[var(--sidebar-active)]",
    );
    // The detail route must not activate New session.
    expect(screen.getByTestId("new-chat-button").className).not.toContain(
      "bg-[var(--sidebar-active)]",
    );
  });

  it("does NOT close the sidebar when the footer Settings is tapped", () => {
    // No onNavClick on the footer Settings link: on mobile the overlay stays
    // open and swaps to the settings section list rather than collapsing onto
    // the default section's content.
    mockConversations(THREE_TYPE_CONVERSATIONS);
    const onClose = vi.fn();
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <SidebarDataProvider>
          <TooltipProvider>
            <MemoryRouter initialEntries={["/"]}>
              <Sidebar open onClose={onClose} />
            </MemoryRouter>
          </TooltipProvider>
        </SidebarDataProvider>
      </QueryClientProvider>,
    );
    fireEvent.click(screen.getByTestId("sidebar-profile-settings"));
    expect(onClose).not.toHaveBeenCalled();
  });

  it("keeps archived sessions out of the sidebar list (they live on the Settings page)", () => {
    mockConversations([
      conv("conv_active", "Claude Code"),
      conv("conv_archived", "Claude Code", { archived: true }),
    ]);
    renderSidebar();

    // There is no longer an "Archived" section in the sidebar — archived
    // chats are surfaced on /settings, reached via the footer Settings row.
    expect(screen.queryByRole("button", { name: "Archived" })).toBeNull();
    expect(screen.queryByText("conv_archived")).toBeNull();
    // Active sessions still render in the Sessions list.
    const recentSection = screen.getByText("Sessions").closest("section")!;
    expect(within(recentSection).getByText("conv_active")).toBeInTheDocument();
    // The footer Settings link points at the settings page.
    expect(screen.getByTestId("sidebar-profile-settings")).toHaveAttribute("href", "/settings");
  });

  it("renders sessions in one flat list with no connection grouping", () => {
    // Liveness grouping is gone: sessions are no longer split into
    // Connected / Disconnected sections. They all land in one flat list under
    // the baseline "Sessions" header. The per-row lifecycle badge still shows
    // for a running session (the badge no longer reflects runner connection
    // state).
    const online = conv("conv_online", "Codex", { status: "running" });
    const offline = conv("conv_offline", "Claude Code", { status: "running" });
    mockConversations([online, offline]);

    renderSidebar();

    // No connection-grouping headings; the flat list keeps its "Sessions" header.
    expect(screen.queryByRole("heading", { name: "Connected" })).toBeNull();
    expect(screen.queryByRole("heading", { name: "Disconnected" })).toBeNull();
    expect(screen.getByRole("heading", { name: "Sessions" })).toBeInTheDocument();

    // Both rows render in the flat list, and the online running session shows
    // its lifecycle badge (in the row's time-marker slot, outside the link).
    expect(screen.getByRole("link", { name: /conv_offline/ })).toBeInTheDocument();
    const onlineRow = screen.getByRole("link", { name: /conv_online/ }).closest("li")!;
    expect(within(onlineRow).getByTestId("session-state-badge")).toHaveAttribute(
      "data-state",
      "running",
    );
  });

  it("shows session-state badges without rendering session timestamps", () => {
    // Fresh updated_at would render "now" if timestamps leaked back into
    // session rows.
    const freshSeconds = Math.floor(Date.now() / 1000);
    mockConversations([
      conv("conv_working", "Codex", { status: "running", updated_at: freshSeconds }),
      conv("conv_awaiting", "Codex", {
        pending_elicitations_count: 1,
        updated_at: freshSeconds,
      }),
      conv("conv_idle", "Claude Code", { updated_at: freshSeconds }),
    ]);
    renderSidebar();

    // Working rows keep their lifecycle badge without a timestamp.
    const workingRow = screen.getByRole("link", { name: /conv_working/ }).closest("li")!;
    expect(within(workingRow).getByTestId("session-state-badge")).toHaveAttribute(
      "data-state",
      "running",
    );
    expect(within(workingRow).queryByText("now")).toBeNull();

    // Awaiting rows keep the "Needs response" badge without a timestamp.
    const awaitingRow = screen.getByRole("link", { name: /conv_awaiting/ }).closest("li")!;
    expect(within(awaitingRow).getByTestId("session-state-badge")).toHaveAttribute(
      "data-state",
      "awaiting",
    );
    expect(within(awaitingRow).queryByText("now")).toBeNull();

    // Idle rows render neither a lifecycle badge nor a timestamp.
    const idleRow = screen.getByRole("link", { name: /conv_idle/ }).closest("li")!;
    expect(within(idleRow).queryByTestId("session-state-badge")).toBeNull();
    expect(within(idleRow).queryByText("now")).toBeNull();
  });

  it("shows a starting spinner on the bound session while a send is waking it", () => {
    // The launch/relaunch window: the user sent a message (local status
    // "streaming") but the server hasn't confirmed `running` — a cold boot or
    // a send waking a disconnected runner. The row's server status is stale
    // ("failed" after a runner disconnect), yet the sidebar must show the
    // session is coming up, matching the chat's "Starting up…" indicator.
    mockConversations([
      conv("conv_waking", "Claude Code", { status: "failed" }),
      conv("conv_other", "Claude Code"),
    ]);
    useChatStore.setState({ conversationId: "conv_waking", status: "streaming" });

    renderSidebar();

    const wakingRow = screen.getByRole("link", { name: /conv_waking/ }).closest("li")!;
    expect(within(wakingRow).getByTestId("session-state-badge")).toHaveAttribute(
      "data-state",
      "starting",
    );
    // Only the bound session reads the store signal — other rows stay bare.
    const otherRow = screen.getByRole("link", { name: /conv_other/ }).closest("li")!;
    expect(within(otherRow).queryByTestId("session-state-badge")).toBeNull();
  });

  it("shows the full session title in a styled tooltip on hover", async () => {
    const title = "A long session title that is truncated in the compact sidebar row";
    const now = new Date("2026-07-23T00:00:00Z").getTime();
    const nowSpy = vi.spyOn(Date, "now").mockReturnValue(now);
    mockConversations([
      conv("conv_tooltip", "Codex", {
        title,
        updated_at: (now - 2 * 24 * 60 * 60 * 1000) / 1000,
      }),
    ]);
    renderSidebar();

    const row = screen.getByRole("link", { name: title });
    expect(row).not.toHaveAttribute("title");

    fireEvent.pointerEnter(row, { pointerType: "mouse" });
    await waitFor(() => {
      const tooltip = screen.getByTestId("session-tooltip-content");
      expect(tooltip).toHaveTextContent(title);
      // Session details use the shared translucent menu surface, not an opaque card.
      expect(tooltip).toHaveClass("menu-surface");
      expect(tooltip).not.toHaveClass("bg-popover", "bg-card-solid");
      // The title matches sidebar row names through the shared compact class,
      // which resolves to the same text-ui step as Appearance content.
      const tooltipTitle = tooltip.querySelector("p.sidebar-compact-text");
      expect(tooltipTitle).not.toBeNull();
      expect(tooltipTitle).toHaveTextContent(title);
      expect(tooltip).toHaveTextContent("2d");
      expect(within(tooltip).getAllByTestId("session-tooltip-location")[0]).toHaveTextContent(
        "Local machine",
      );
    });
    nowSpy.mockRestore();
  });

  it("keeps title-only and worktree session rows the same centered height", () => {
    mockConversations([
      conv("conv_plain", "Codex", { title: "Plain session" }),
      conv("conv_worktree", "Codex", {
        title: "Worktree session",
        git_branch: "fix/sidebar-row-height",
      }),
    ]);
    renderSidebar();

    const plainRow = screen.getByText("Plain session").closest("a")!;
    const worktreeRow = screen.getByText("Worktree session").closest("a")!;

    expect(plainRow).toHaveClass("sidebar-row", "h-auto", "min-h-0", "justify-center");
    expect(worktreeRow).toHaveClass("sidebar-row", "h-auto", "min-h-0", "justify-center");
    expect(within(worktreeRow).queryByText("fix/sidebar-row-height")).toBeNull();
  });

  it("reveals git branch metadata in the session tooltip on hover", async () => {
    const branch = "fix/sidebar-row-height";
    mockConversations([
      conv("conv_branch_tooltip", "Codex", {
        title: "Worktree session",
        git_branch: branch,
      }),
    ]);
    renderSidebar();

    const row = screen.getByText("Worktree session").closest("a")!;
    expect(within(row).queryByText(branch)).toBeNull();

    fireEvent.pointerEnter(row, { pointerType: "mouse" });
    await waitFor(() => {
      expect(screen.getAllByTestId("session-tooltip-branch")[0]).toHaveTextContent(branch);
    });
  });

  it("shares one hosts observer across multiple ordinary session rows", () => {
    const observerMounted = vi.fn();
    useHostsMock.mockImplementation(() => {
      useEffect(() => {
        observerMounted();
      }, []);
      return { data: [] };
    });
    mockConversations([
      conv("conv_one", "Codex", { host_id: "host_one" }),
      conv("conv_two", "Claude Code", { host_id: "host_two" }),
      conv("conv_three", "Codex", { host_id: "host_three" }),
    ]);

    renderSidebar();

    expect(screen.getByRole("link", { name: "conv_one" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "conv_two" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "conv_three" })).toBeInTheDocument();
    expect(observerMounted).toHaveBeenCalledTimes(1);
    expect(useHostsMock).toHaveBeenCalledWith({ includeSandbox: true });
  });

  it.each([
    {
      title: "resolved remote host name",
      hostId: "host_remote",
      hosts: [{ host_id: "host_remote", name: "Build Mac", sandbox_provider: null }],
      expected: "Build Mac",
    },
    {
      title: "sandbox provider label",
      hostId: "host_sandbox",
      hosts: [{ host_id: "host_sandbox", name: "Managed host", sandbox_provider: "modal" }],
      expected: "Modal Sandbox",
    },
    {
      title: "unknown host fallback",
      hostId: "host_missing",
      hosts: [],
      expected: "host_missing",
    },
  ])("shows the $title in the session tooltip", async ({ hostId, hosts, expected }) => {
    useHostsMock.mockReturnValue({ data: hosts });
    mockConversations([conv("conv_location", "Codex", { host_id: hostId })]);
    renderSidebar();

    fireEvent.pointerEnter(screen.getByRole("link", { name: "conv_location" }), {
      pointerType: "mouse",
    });

    await waitFor(() => {
      expect(screen.getAllByTestId("session-tooltip-location")[0]).toHaveTextContent(expected);
    });
  });
});

describe("Sidebar Edit sidebar", () => {
  const WORKFLOWS_INFO: ServerInfo = { ...AUTOMATIONS_INFO, features: { workflows: true } };
  const primaryNav = () => screen.getByTestId("sidebar-primary-nav");

  function openEditSidebarFrom(row: HTMLElement) {
    fireEvent.contextMenu(row);
    fireEvent.click(
      within(screen.getByTestId("sidebar-nav-item-menu")).getByRole("menuitem", {
        name: "Edit sidebar…",
      }),
    );
    return screen.getByRole("dialog", { name: "Edit sidebar" });
  }

  function openMoreMenu() {
    fireEvent.pointerDown(screen.getByTestId("sidebar-more-nav"), {
      button: 0,
      ctrlKey: false,
      pointerType: "mouse",
    });
    return screen.getByTestId("sidebar-more-nav-menu");
  }

  it("hides a row from the dialog, lists it under More, and navigates from there", () => {
    mockConversations(THREE_TYPE_CONVERSATIONS);
    renderSidebar(true, "/", undefined, WORKFLOWS_INFO);
    // With nothing hidden, every row shows and there's no More row.
    for (const id of ["new-chat-button", "scheduled-tasks-nav", "workflows-nav", "inbox-button"])
      expect(within(primaryNav()).getByTestId(id)).toBeInTheDocument();
    expect(screen.queryByTestId("sidebar-more-nav")).toBeNull();

    const dialog = openEditSidebarFrom(screen.getByTestId("scheduled-tasks-nav"));
    // The dialog lists only the rows this viewer has, each shown.
    expect(
      within(dialog)
        .getAllByRole("switch")
        .map((toggle) => [toggle.getAttribute("aria-label"), toggle.getAttribute("aria-checked")]),
    ).toEqual([
      ["New session", "true"],
      ["Automations", "true"],
      ["Workflows", "true"],
      ["Inbox", "true"],
    ]);
    fireEvent.click(within(dialog).getByRole("switch", { name: "Inbox" }));
    expect(within(dialog).getByRole("switch", { name: "Inbox" })).toHaveAttribute(
      "aria-checked",
      "false",
    );
    fireEvent.keyDown(dialog, { key: "Escape" });

    expect(screen.queryByTestId("inbox-button")).toBeNull();
    const menu = openMoreMenu();
    const inbox = within(menu).getByRole("menuitem", { name: "Inbox" });
    expect(inbox).toHaveAttribute("href", "/inbox");
    expect(within(menu).getByRole("menuitem", { name: "Edit sidebar…" })).toBeInTheDocument();
    expect(screen.getByTestId("new-chat-button")).toHaveClass("bg-[var(--sidebar-active)]");
    fireEvent.click(inbox);
    // Leaving "/" for the Inbox takes New session's highlight away.
    expect(screen.getByTestId("new-chat-button")).not.toHaveClass("bg-[var(--sidebar-active)]");
  });

  it("keeps the hidden rows across a remount, ignoring stored IDs it can't show", () => {
    // An unknown ID, Workflows (off for this server), and a non-string that coerces to "inbox".
    localStorage.setItem(
      SIDEBAR_HIDDEN_NAV_ITEMS_STORAGE_KEY,
      JSON.stringify(["no-such-row", "workflows", ["inbox"]]),
    );
    mockConversations(THREE_TYPE_CONVERSATIONS);
    const first = renderSidebar(true, "/", undefined, AUTOMATIONS_INFO);
    expect(screen.getByTestId("inbox-button")).toBeInTheDocument();
    expect(screen.queryByTestId("sidebar-more-nav")).toBeNull();
    const dialog = openEditSidebarFrom(screen.getByTestId("new-chat-button"));
    fireEvent.click(within(dialog).getByRole("switch", { name: "Automations" }));
    first.unmount();

    renderSidebar(true, "/", undefined, AUTOMATIONS_INFO);
    expect(screen.queryByTestId("scheduled-tasks-nav")).toBeNull();
    expect(screen.getByTestId("inbox-button")).toBeInTheDocument();
    const menu = openMoreMenu();
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((item) => item.textContent),
    ).toEqual(["Automations", "Edit sidebar…"]);
    expect(within(menu).getByRole("menuitem", { name: "Automations" })).toHaveAttribute(
      "href",
      "/tasks",
    );
  });

  it.each([
    ["Shift+F10", { key: "F10", shiftKey: true }],
    ["the Menu key", { key: "ContextMenu" }],
  ])("opens a row's context menu from %s", (_name, keys) => {
    mockConversations(THREE_TYPE_CONVERSATIONS);
    renderSidebar();

    fireEvent.keyDown(screen.getByTestId("inbox-button"), keys);
    expect(
      within(screen.getByTestId("sidebar-nav-item-menu")).getByRole("menuitem", {
        name: "Edit sidebar…",
      }),
    ).toBeInTheDocument();
  });

  it("keeps Copy link and Open in new tab above Edit sidebar… on a link row", async () => {
    const writeText = vi.fn(async (_text: string) => {});
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    const open = vi.spyOn(window, "open").mockReturnValue(null);
    onTestFinished(() => {
      Reflect.deleteProperty(navigator, "clipboard");
      open.mockRestore();
    });
    mockConversations(THREE_TYPE_CONVERSATIONS);
    renderSidebar();

    fireEvent.contextMenu(screen.getByTestId("inbox-button"));
    const menu = screen.getByTestId("sidebar-nav-item-menu");
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((item) => item.textContent),
    ).toEqual(["Copy link", "Open in new tab", "Edit sidebar…"]);
    expect(within(menu).getByRole("separator")).toBeInTheDocument();
    fireEvent.click(within(menu).getByRole("menuitem", { name: "Copy link" }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(`${window.location.origin}/inbox`));

    fireEvent.contextMenu(screen.getByTestId("inbox-button"));
    fireEvent.click(screen.getByRole("menuitem", { name: "Open in new tab" }));
    expect(open).toHaveBeenCalledWith(
      `${window.location.origin}/inbox`,
      "_blank",
      "noopener,noreferrer",
    );
  });

  it("returns focus to the row the dialog came from, or to More once that row is hidden", async () => {
    mockConversations(THREE_TYPE_CONVERSATIONS);
    renderSidebar(true, "/", undefined, AUTOMATIONS_INFO);

    let dialog = openEditSidebarFrom(screen.getByTestId("scheduled-tasks-nav"));
    fireEvent.keyDown(dialog, { key: "Escape" });
    await waitFor(() => expect(screen.getByTestId("scheduled-tasks-nav")).toHaveFocus());

    // Hiding the source row and showing it again re-creates it; focus still finds the row.
    dialog = openEditSidebarFrom(screen.getByTestId("inbox-button"));
    fireEvent.click(within(dialog).getByRole("switch", { name: "Inbox" }));
    expect(screen.queryByTestId("inbox-button")).toBeNull();
    expect(screen.getByTestId("sidebar-more-nav")).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole("switch", { name: "Inbox" }));
    expect(screen.getByTestId("inbox-button")).toBeInTheDocument();
    expect(screen.queryByTestId("sidebar-more-nav")).toBeNull();
    fireEvent.keyDown(dialog, { key: "Escape" });
    await waitFor(() => expect(screen.getByTestId("inbox-button")).toHaveFocus());

    dialog = openEditSidebarFrom(screen.getByTestId("inbox-button"));
    fireEvent.click(within(dialog).getByRole("switch", { name: "Inbox" }));
    fireEvent.keyDown(dialog, { key: "Escape" });
    const more = screen.getByRole("button", { name: "More sidebar items" });
    await waitFor(() => expect(more).toHaveFocus());
  });

  it("lists a hidden extension row under More with its route", () => {
    localStorage.setItem(
      SIDEBAR_HIDDEN_NAV_ITEMS_STORAGE_KEY,
      JSON.stringify(["extension:acme.review.primary-nav"]),
    );
    mockConversations(THREE_TYPE_CONVERSATIONS);
    renderSidebar(true, "/", undefined, undefined, [TEST_EXTENSION]);

    expect(screen.queryByTestId("extension-nav-acme.review.primary-nav")).toBeNull();
    expect(
      within(openMoreMenu()).getByRole("menuitem", { name: "Extension Inbox" }),
    ).toHaveAttribute("href", "/extensions/acme.review/inbox");
  });

  it("runs New session's own click from More: back to My sessions, and the drawer closes", () => {
    localStorage.setItem(SIDEBAR_HIDDEN_NAV_ITEMS_STORAGE_KEY, JSON.stringify(["new-session"]));
    mockConversations([
      conv("conv_mine", "Claude Code"),
      conv("conv_shared", "Claude Code", { owner: "other@example.com" }),
    ]);
    const onClose = vi.fn();
    renderSidebar(true, "/inbox", undefined, undefined, [], onClose);
    showSharedTab();
    expect(screen.queryByText("conv_mine")).toBeNull();

    fireEvent.click(within(openMoreMenu()).getByRole("menuitem", { name: "New session" }));
    expect(screen.getByText("conv_mine")).toBeInTheDocument();
    expect(screen.queryByText("conv_shared")).toBeNull();
    expect(onClose).toHaveBeenCalledOnce();
  });

  it("gives More its own Edit sidebar… menu, from right-click and the keyboard", async () => {
    localStorage.setItem(SIDEBAR_HIDDEN_NAV_ITEMS_STORAGE_KEY, JSON.stringify(["inbox"]));
    mockConversations(THREE_TYPE_CONVERSATIONS);
    renderSidebar();
    const more = screen.getByRole("button", { name: "More sidebar items" });

    fireEvent.contextMenu(more);
    const menu = screen.getByTestId("sidebar-nav-item-menu");
    // More isn't a link, so the menu has no Copy link or Open in new tab.
    expect(
      within(menu)
        .getAllByRole("menuitem")
        .map((item) => item.textContent),
    ).toEqual(["Edit sidebar…"]);
    fireEvent.keyDown(menu, { key: "Escape" });

    fireEvent.keyDown(more, { key: "F10", shiftKey: true });
    fireEvent.click(screen.getByRole("menuitem", { name: "Edit sidebar…" }));
    fireEvent.keyDown(screen.getByRole("dialog", { name: "Edit sidebar" }), { key: "Escape" });
    await waitFor(() => expect(more).toHaveFocus());
  });

  it("drops More once its last hidden row is shown again, and focuses a surviving row", async () => {
    localStorage.setItem(SIDEBAR_HIDDEN_NAV_ITEMS_STORAGE_KEY, JSON.stringify(["inbox"]));
    mockConversations(THREE_TYPE_CONVERSATIONS);
    renderSidebar();

    fireEvent.click(within(openMoreMenu()).getByRole("menuitem", { name: "Edit sidebar…" }));
    const dialog = screen.getByRole("dialog", { name: "Edit sidebar" });
    fireEvent.click(within(dialog).getByRole("switch", { name: "Inbox" }));
    fireEvent.click(within(dialog).getByRole("button", { name: "Close" }));

    expect(screen.queryByTestId("sidebar-more-nav")).toBeNull();
    expect(screen.getByTestId("inbox-button")).toBeInTheDocument();
    await waitFor(() => expect(screen.getByTestId("new-chat-button")).toHaveFocus());
  });

  it("carries a hidden Inbox's badge into More, with a dot on the More row", () => {
    localStorage.setItem(SIDEBAR_HIDDEN_NAV_ITEMS_STORAGE_KEY, JSON.stringify(["inbox"]));
    mockConversations([conv("conv_awaiting", "Claude Code", { pending_elicitations_count: 1 })]);
    renderSidebar();

    const more = screen.getByRole("button", { name: "More sidebar items, new activity" });
    expect(within(more).getByTestId("sidebar-more-nav-dot")).toBeInTheDocument();
    const inbox = within(openMoreMenu()).getByRole("menuitem", { name: /^Inbox/ });
    expect(within(inbox).getByLabelText("1 inbox item waiting")).toHaveTextContent("1");
  });

  it("leaves the More row without a dot while no hidden row has a badge", () => {
    localStorage.setItem(SIDEBAR_HIDDEN_NAV_ITEMS_STORAGE_KEY, JSON.stringify(["inbox"]));
    mockConversations(THREE_TYPE_CONVERSATIONS);
    renderSidebar();

    const more = screen.getByRole("button", { name: "More sidebar items" });
    expect(within(more).queryByTestId("sidebar-more-nav-dot")).toBeNull();
  });
});

describe("Sidebar failed session indicator", () => {
  function renderSessionSidebar(initialEntry = "/", gridEnabled = false) {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const tree = () => {
      const content = <Sidebar open onClose={vi.fn()} />;
      const sidebar = gridEnabled ? (
        <CapabilitiesProvider
          info={{ ...FALLBACK_SERVER_INFO, features: { grid_sessions_display_ui: true } }}
        >
          <GridSessionsProvider>{content}</GridSessionsProvider>
        </CapabilitiesProvider>
      ) : (
        content
      );
      return (
        <QueryClientProvider client={qc}>
          <SidebarDataProvider>
            <TooltipProvider>
              <MemoryRouter initialEntries={[initialEntry]}>
                <Routes>
                  <Route path="/c/:conversationId" element={sidebar} />
                  <Route path="/grid/:gridId" element={sidebar} />
                  <Route path="*" element={sidebar} />
                </Routes>
              </MemoryRouter>
            </TooltipProvider>
          </SidebarDataProvider>
        </QueryClientProvider>
      );
    };
    const result = render(tree());
    return { ...result, refresh: () => result.rerender(tree()) };
  }

  it("keeps rows memoized across grid renames and updates changed members", async () => {
    projectRowsRef.current = [];
    mockConversations([conv("conv_a", "Codex"), conv("conv_b", "Codex"), conv("conv_c", "Codex")]);
    const viewer = vi.spyOn(identity, "getCurrentUserId").mockReturnValue("local");
    const resolve = vi.spyOn(identity, "resolveIdentity").mockResolvedValue("local");
    const readState = vi.spyOn(readStateHooks, "useConversationReadState");
    const key = `omnigent:session-grids:${getOmnigentServerIdentity() ?? "default"}:local`;
    const grid = {
      id: "saved",
      name: "Original",
      layout: { axis: "columns", children: ["conv_a", "conv_b"] },
    };
    localStorage.setItem(key, JSON.stringify([grid]));
    try {
      await act(async () => {
        renderSessionSidebar("/grid/saved", true);
      });
      expect(screen.getByRole("link", { name: "Original" })).toBeVisible();
      fireEvent.doubleClick(screen.getByRole("link", { name: "Original" }));
      const input = screen.getByRole("textbox", { name: "Rename grid" });
      fireEvent.change(input, { target: { value: "Renamed" } });
      readState.mockClear();
      fireEvent.keyDown(input, { key: "Enter" });
      expect(screen.getByRole("link", { name: "Renamed" })).toBeVisible();
      expect(readState).not.toHaveBeenCalled();
      localStorage.setItem(
        key,
        JSON.stringify([{ ...grid, layout: { axis: "columns", children: ["conv_a", "conv_c"] } }]),
      );
      await act(async () => {
        window.dispatchEvent(new StorageEvent("storage", { key, storageArea: localStorage }));
      });
      expect(screen.getByRole("link", { name: "conv_b" })).not.toHaveClass(
        "bg-[var(--sidebar-active)]/50",
      );
      expect(screen.getByRole("link", { name: "conv_c" })).toHaveClass(
        "bg-[var(--sidebar-active)]/50",
      );
      expect(screen.getByRole("link", { name: "conv_c" })).not.toHaveClass("ring-1");
      // The focused pane (first by default) also gets a ring.
      expect(screen.getByRole("link", { name: "conv_a" })).toHaveClass("ring-1");
      expect(readState.mock.calls.some(([id]) => id === "conv_a")).toBe(false);
    } finally {
      viewer.mockRestore();
      resolve.mockRestore();
      readState.mockRestore();
    }
  });

  it("replaces an unread dot with the error icon and keeps it after marking read", () => {
    const session = conv("conv_error", "Codex", {
      status: "idle",
      updated_at: 200,
      labels: ERROR_LABELS,
    });
    seedReadState([{ id: session.id, viewer_last_seen: 199 }]);
    mockConversations([session]);
    renderSidebar();

    const row = screen.getByRole("link", { name: /conv_error/ }).closest("li")!;
    const badge = within(row).getByRole("img", { name: "Latest message is an error" });
    expect(badge).toHaveAttribute("data-state", "error");
    expect(badge.parentElement).toHaveClass("right-1", "w-6", "justify-center");
    expect(within(row).getByText("(unread)")).toBeInTheDocument();
    expect(within(row).queryByRole("img", { name: "New messages" })).toBeNull();

    act(() => markConversationSeen(session.id, session.updated_at));

    expect(within(row).queryByText("(unread)")).toBeNull();
    expect(within(row).getByRole("img", { name: "Latest message is an error" })).toBe(badge);
  });

  it("shows unread output over background work, then the background icon once seen", () => {
    const session = conv("conv_background", "Claude Code", {
      status: "idle",
      background_work_running: true,
      updated_at: 200,
    });
    seedReadState([{ id: session.id, viewer_last_seen: 199 }]);
    mockConversations([session]);
    renderSessionSidebar();

    const row = screen.getByRole("link", { name: /conv_background/ }).closest("li")!;
    expect(within(row).getByRole("img", { name: "New messages" })).toHaveAttribute(
      "data-state",
      "unseen",
    );

    act(() => markConversationSeen(session.id, session.updated_at));

    const background = within(row).getByRole("img", { name: "Working in the background" });
    expect(background).toHaveAttribute("data-state", "running");
    expect(within(background).queryByTestId("running-dot")).toBeNull();

    act(() => markConversationUnread(session.id, session.updated_at));

    expect(within(row).getByRole("img", { name: "New messages" })).toHaveAttribute(
      "data-state",
      "unseen",
    );
  });

  it("shows the open session’s live turn over a stale background row", () => {
    const session = conv("conv_background", "Claude Code", {
      status: "idle",
      background_work_running: true,
      updated_at: 200,
    });
    seedReadState([{ id: session.id, viewer_last_seen: 199 }]);
    mockConversations([session]);
    renderSessionSidebar(`/c/${session.id}`);

    const row = screen.getByRole("link", { name: "conv_background" }).closest("li")!;
    const background = within(row).getByRole("img", { name: "Working in the background" });
    expect(background).toHaveAttribute("data-state", "running");
    expect(within(background).queryByTestId("running-dot")).toBeNull();

    act(() => useChatStore.setState({ conversationId: session.id, sessionStatus: "running" }));
    expect(within(row).getByRole("img", { name: "Session running" })).toContainElement(
      within(row).getByTestId("running-dot"),
    );

    act(() => useChatStore.setState({ sessionStatus: "idle" }));
    expect(within(row).getByRole("img", { name: "Working in the background" })).toBeInTheDocument();
  });

  it("shows the starting spinner over background work while a send wakes the session", () => {
    mockConversations([
      conv("conv_server", "Claude Code", { status: "idle", background_work_running: true }),
    ]);
    useChatStore.setState({ conversationId: "conv_server", status: "streaming" });
    renderSidebar();

    const row = screen.getByRole("link", { name: /conv_server/ }).closest("li")!;
    const badge = within(row).getByTestId("session-state-badge");
    expect(badge).toHaveAttribute("data-state", "starting");
    expect(within(badge).getByTestId("running-dot")).toBeInTheDocument();

    act(() => useChatStore.setState({ status: "idle" }));
    expect(within(row).getByRole("img", { name: "Working in the background" })).toHaveAttribute(
      "data-state",
      "running",
    );
  });

  it("keeps the error icon on the active, already-read session", () => {
    const session = conv("conv_error", "Codex", {
      status: "idle",
      updated_at: 200,
      labels: ERROR_LABELS,
    });
    seedReadState([{ id: session.id, viewer_last_seen: session.updated_at }]);
    mockConversations([session]);
    renderSessionSidebar(`/c/${session.id}`);

    const row = screen.getByRole("link", { name: "conv_error" }).closest("li")!;
    expect(within(row).queryByText("(unread)")).toBeNull();
    expect(within(row).getByRole("img", { name: "Latest message is an error" })).toHaveAttribute(
      "data-state",
      "error",
    );
  });

  it("updates a mounted row when only the error label changes", () => {
    // Stable project contexts keep unrelated context updates from bypassing
    // the row's render-field comparator.
    projectRowsRef.current = [];
    const session = conv("conv_error", "Codex", {
      status: "idle",
      updated_at: 200,
      labels: ERROR_LABELS,
    });
    mockConversations([session]);
    const { refresh } = renderSessionSidebar();
    const row = screen.getByRole("link", { name: "conv_error" }).closest("li")!;
    expect(within(row).getByTestId("session-state-badge")).toHaveAttribute("data-state", "error");

    mockConversations([{ ...session, labels: {} }]);
    refresh();

    expect(screen.getByRole("link", { name: "conv_error" }).closest("li")).toBe(row);
    expect(within(row).queryByTestId("session-state-badge")).toBeNull();

    mockConversations([{ ...session, labels: ERROR_LABELS }]);
    refresh();

    expect(screen.getByRole("link", { name: "conv_error" }).closest("li")).toBe(row);
    expect(within(row).getByTestId("session-state-badge")).toHaveAttribute("data-state", "error");
  });

  it.each([
    { status: "running" as const, pending: 0, expected: "running" },
    { status: "failed" as const, pending: 2, expected: "awaiting" },
  ])("lets $expected take precedence over a previous error", ({ status, pending, expected }) => {
    const session = conv("conv_error", "Codex", { status: "idle", labels: ERROR_LABELS });
    mockConversations([session]);
    const { refresh } = renderSessionSidebar();
    const row = screen.getByRole("link", { name: "conv_error" }).closest("li")!;
    expect(within(row).getByTestId("session-state-badge")).toHaveAttribute("data-state", "error");

    mockConversations([{ ...session, status, pending_elicitations_count: pending }]);
    refresh();

    expect(within(row).getByTestId("session-state-badge")).toHaveAttribute("data-state", expected);
    expect(within(row).queryByRole("img", { name: "Latest message is an error" })).toBeNull();
  });

  it.each([
    { status: "streaming" as const, terminalPending: false },
    { status: "idle" as const, terminalPending: true },
  ])("shows startup over a previous error for $status/$terminalPending", (startup) => {
    const wakingId = `conv_error_retry_${startup.status}_${startup.terminalPending}`;
    mockConversations([
      conv(wakingId, "Codex", {
        status: "idle",
        updated_at: 200,
        labels: ERROR_LABELS,
      }),
      conv("conv_other", "Codex", { status: "idle", labels: ERROR_LABELS }),
    ]);
    seedReadState([{ id: wakingId, viewer_last_seen: 199 }]);
    useChatStore.setState({ conversationId: wakingId, ...startup });
    renderSidebar();

    const wakingRow = screen.getByRole("link", { name: new RegExp(wakingId) }).closest("li")!;
    expect(within(wakingRow).getByTestId("session-state-badge")).toHaveAttribute(
      "data-state",
      "starting",
    );
    const otherRow = screen.getByRole("link", { name: "conv_other" }).closest("li")!;
    expect(within(otherRow).getByTestId("session-state-badge")).toHaveAttribute(
      "data-state",
      "error",
    );
  });

  it("shows the error icon on a pinned session", () => {
    seedPins(["conv_error"]);
    mockConversations([conv("conv_error", "Codex", { status: "idle", labels: ERROR_LABELS })]);
    renderSidebar();

    const pinnedSection = screen.getByRole("button", { name: /^Pinned/ }).closest("section")!;
    const row = within(pinnedSection).getByRole("link", { name: "conv_error" }).closest("li")!;
    expect(within(row).getByRole("img", { name: "Latest message is an error" })).toHaveAttribute(
      "data-state",
      "error",
    );
  });

  describe.each(["regular", "pinned"] as const)("%s session error explanation", (surface) => {
    async function openExplanation(state: "error" | "running" | "awaiting" | "starting") {
      const id = `conv_hint_${surface}_${state}`;
      const pinned = surface === "pinned";
      if (pinned) {
        projectsMock.push("Customer X");
        seedPins([id]);
      }
      mockConversations([
        conv(id, "Codex", {
          status: state === "running" ? "running" : "idle",
          pending_elicitations_count: state === "awaiting" ? 1 : 0,
          project_id: pinned ? "p_Customer X" : null,
          labels: { ...ERROR_LABELS },
        }),
      ]);
      if (state === "starting") {
        useChatStore.setState({ conversationId: id, status: "streaming" });
      }
      renderSidebar();

      const row = screen.getByRole("link", { name: id });
      expect(within(row.closest("li")!).getByTestId("session-state-badge")).toHaveAttribute(
        "data-state",
        state,
      );
      if (pinned) fireEvent.focus(row);
      else fireEvent.pointerEnter(row, { pointerType: "mouse" });
      return screen.findByTestId(pinned ? "pinned-project-flyout" : "session-tooltip-content");
    }

    it("explains the error through the row's existing hover surface", async () => {
      const content = await openExplanation("error");
      expect(content).toHaveTextContent("Latest message is an error");
      const hint = content.querySelector("p.text-destructive");
      expect(hint).toHaveTextContent("Latest message is an error");
      expect(hint?.querySelector("svg.lucide-circle-alert")).toHaveAttribute("aria-hidden", "true");
    });

    it.each(["running", "awaiting", "starting"] as const)(
      "omits an old error explanation while the session is %s",
      async (state) => {
        const content = await openExplanation(state);
        expect(content).not.toHaveTextContent("Latest message is an error");
      },
    );
  });
});

describe("Sidebar latest-activity error label", () => {
  it("shows the icon for an unopened idle session and keeps it after marking read", () => {
    const session = conv("conv_idle_error", "Claude Code", {
      status: "idle",
      updated_at: 200,
      labels: ERROR_LABELS,
    });
    seedReadState([{ id: session.id, viewer_last_seen: 199 }]);
    mockConversations([session]);
    renderSidebar();
    const row = screen.getByRole("link", { name: /conv_idle_error/ }).closest("li")!;
    const badge = within(row).getByRole("img", { name: "Latest message is an error" });
    expect(badge).toHaveAttribute("data-state", "error");
    expect(badge.querySelector("svg")).toHaveClass("text-destructive", "size-3.5");
    expect(within(row).getByText("(unread)")).toBeInTheDocument();
    act(() => markConversationSeen(session.id, session.updated_at));
    expect(within(row).queryByText("(unread)")).toBeNull();
    expect(within(row).getByRole("img", { name: "Latest message is an error" })).toBe(badge);
  });

  it("shows a hidden folder row's error once Show more reveals it", () => {
    projectsMock.push("Customer X");
    const filed = Array.from({ length: PROJECT_FOLDER_PAGE_SIZE + 1 }, (_, i) =>
      conv(`conv_filed_${i}`, "Claude Code", {
        status: "idle",
        updated_at: 100 - i,
        project_id: "p_Customer X",
        labels: { ...(i === PROJECT_FOLDER_PAGE_SIZE ? ERROR_LABELS : {}) },
      }),
    );
    mockConversations(filed);
    renderSidebar();
    fireEvent.click(screen.getByRole("button", { name: /^Customer X/ }));
    const hiddenId = filed.at(-1)!.id;
    expect(screen.queryByRole("link", { name: hiddenId })).toBeNull();

    const showMore = screen.getByRole("button", { name: /Show more/ });
    expect(within(showMore).getByRole("img", { name: "Latest message is an error" })).toBeVisible();
    fireEvent.click(showMore);
    expect(showMore).not.toBeInTheDocument();
    const row = screen.getByRole("link", { name: hiddenId }).closest("li")!;
    expect(within(row).getByRole("img", { name: "Latest message is an error" })).toBeVisible();
  });

  it("shows a project's error on its collapsed marker and in the expanded row", () => {
    projectsMock.push("Customer X");
    mockConversations([
      conv("conv_idle_error", "Claude Code", {
        status: "idle",
        project_id: "p_Customer X",
        labels: { ...ERROR_LABELS },
      }),
    ]);
    renderSidebar();
    const header = screen.getByRole("button", { name: /^Customer X/ });
    expect(within(header).getByRole("img", { name: "Latest message is an error" })).toBeVisible();

    fireEvent.click(header);
    const row = screen.getByRole("link", { name: "conv_idle_error" }).closest("li")!;
    expect(within(row).getByRole("img", { name: "Latest message is an error" })).toBeVisible();
  });
});

// Sidebar grouping: the viewer's own sessions ("My sessions" tab) keep the
// Pinned / Projects / Sessions structure; sessions shared with the viewer live
// on a separate "Shared with me" tab. "Shared" = sessions whose `owner` is
// another user; a null/absent owner is the viewer's own (single-user / legacy).
// In tests the resolved viewer id is null, so any non-null owner reads as shared.
describe("Sidebar sections", () => {
  it("splits owned and shared sessions across the My / Shared filters", () => {
    mockConversations([
      conv("conv_mine_legacy", "Claude Code"), // owner absent, no level = owned
      conv("conv_mine_acl", "Claude Code", { owner: null }),
      conv("conv_shared", "Claude Code", { owner: "other@example.com" }),
      // No owner-level grant left: the server returns owner: null, but the row
      // still carries the viewer's own read grant in permission_level. It reads
      // as shared, from the level, where a null owner alone read as owned.
      conv("conv_shared_no_owner", "Claude Code", { owner: null, permission_level: 1 }),
    ]);
    renderSidebar();

    // "All sessions": everything the viewer can see.
    selectSessionFilter("all");
    const recentSection = screen.getByText("Sessions").closest("section")!;
    expect(within(recentSection).getByText("conv_mine_legacy")).toBeInTheDocument();
    expect(within(recentSection).getByText("conv_mine_acl")).toBeInTheDocument();
    expect(within(recentSection).getByText("conv_shared")).toBeInTheDocument();

    // "My sessions": owned only, no shared one leaking in (which would make the
    // viewer think they own it).
    selectSessionFilter("mine");
    expect(screen.getByText("conv_mine_legacy")).toBeInTheDocument();
    expect(screen.getByText("conv_mine_acl")).toBeInTheDocument();
    expect(screen.queryByText("conv_shared")).toBeNull();
    expect(screen.queryByText("conv_shared_no_owner")).toBeNull();

    // "Shared with me": both shared ones (including the one with no owner),
    // owned ones hidden.
    showSharedTab();
    expect(screen.getByText("conv_shared")).toBeInTheDocument();
    expect(screen.getByText("conv_shared_no_owner")).toBeInTheDocument();
    expect(screen.queryByText("conv_mine_legacy")).toBeNull();
    expect(screen.queryByText("conv_mine_acl")).toBeNull();
  });

  it("titles the baseline list Sessions even with no sibling group", () => {
    mockConversations([conv("conv_only_mine", "Claude Code")]);
    renderSidebar();
    // "Sessions" always renders so the list is labeled (and collapsible)
    // from the first session; the project group stays hidden when empty.
    expect(screen.getByText("conv_only_mine")).toBeInTheDocument();
    expect(screen.getByText("Sessions")).toBeInTheDocument();
    // With no shared sessions, the Shared tab shows its empty state rather
    // than any session rows.
    showSharedTab();
    expect(screen.getAllByText("No sessions")[0]).toBeInTheDocument();
    expect(screen.queryByText("conv_only_mine")).toBeNull();
  });

  it.each(["sidebar", "title"] as const)(
    "highlights the open nested draft and deletes a parked draft with %s placement",
    async (placement) => {
      writeNestedAgentsPlacement(placement);
      const family = { id: "family", representative_id: "conv_first", pinned: false };
      mockConversations([
        conv("conv_first", "Codex", { family }),
        conv("conv_peer", "Codex", { family, created_at: 2 }),
        conv("conv_second", "Codex"),
      ]);
      const { queryClient } = renderSidebar(true, "/?sibling=conv_first");
      act(() => {
        for (const id of ["conv_first", "conv_second"]) {
          addNestedSessionDraft(queryClient, `temp:${id}`, {
            id,
            title: id,
            createdAt: 1,
            labels: {},
            permissionLevel: null,
          } as Session);
        }
      });
      const drafts = await screen.findAllByRole("link", { name: "New nested agent" });
      const first = drafts.find((link) => link.getAttribute("href") === "/?sibling=conv_first")!;
      const second = drafts.find((link) => link.getAttribute("href") === "/?sibling=conv_second")!;
      expect(first).toHaveClass("bg-[var(--sidebar-active)]");
      expect(second).not.toHaveClass("bg-[var(--sidebar-active)]");
      if (placement === "title") expect(screen.queryByText("conv_peer")).not.toBeInTheDocument();
      fireEvent.click(second);
      expect(first).not.toHaveClass("bg-[var(--sidebar-active)]");
      expect(second).toHaveClass("bg-[var(--sidebar-active)]");
      fireEvent.contextMenu(first);
      fireEvent.click(await screen.findByRole("menuitem", { name: "Delete draft" }));
      await waitFor(() => expect(first).not.toBeInTheDocument());
      expect(second).toHaveClass("bg-[var(--sidebar-active)]");
    },
  );

  it.each([
    "sessions",
    "project",
    "pinned",
    "pinned-shared",
    "source-off-page",
    "pinned-local-backfill",
    "pinned-bundled-backfill",
    "project-local-backfill",
    "pinned-legacy",
  ])(
    "expands a collapsed family for its draft in %s, replaces it in place, and removes cancelled drafts",
    async (scope) => {
      const family = {
        id: "family",
        representative_id: "conv_parent",
        pinned: scope.startsWith("pinned") && scope !== "pinned-legacy",
      };
      const project_id = scope.startsWith("project") ? "p_Example project" : null;
      const labels: Record<string, string> = {};
      if (scope.startsWith("project")) projectsMock.push("Example project");
      if (scope === "pinned-legacy") labels[PINNED_LABEL_KEY] = "1";
      if (scope.startsWith("pinned")) seedPins(["conv_parent", "conv_peer", "created"]);
      const members = [
        conv("conv_parent", "Claude Code", { family, labels, project_id }),
        conv("conv_peer", "Codex", { family, labels, project_id }),
        ...(scope === "source-off-page"
          ? [conv("conv_other", "Codex", { family, labels, project_id })]
          : []),
      ];
      const load = (rows: Conversation[]) => {
        mockConversations(rows);
        if (scope === "pinned-shared") useConvMock.mockReturnValue(conversationPage([]));
      };
      load(members.filter((row) => scope !== "source-off-page" || row.id !== "conv_peer"));
      const { queryClient, refresh } = renderSidebar();
      if (scope === "pinned-shared") showSharedTab();
      if (scope.startsWith("project"))
        fireEvent.click(screen.getByRole("button", { name: /^Example project/ }));
      fireEvent.click(screen.getByRole("button", { name: "Collapse session family" }));
      if (scope.startsWith("project"))
        fireEvent.click(screen.getByRole("button", { name: /^Example project/ }));
      if (scope === "pinned-legacy")
        fireEvent.click(screen.getByRole("button", { name: /^Pinned/ }));
      const source = {
        id: scope === "source-off-page" ? "conv_peer" : "conv_parent",
        title: "conv_parent",
        createdAt: 1,
        labels,
        projectId: project_id,
        permissionLevel: null,
        family,
      } as Session;
      if (scope === "source-off-page") {
        const fetch = vi
          .spyOn(identity, "authenticatedFetch")
          .mockImplementation(async () => new Response(JSON.stringify(members[1])));
        onTestFinished(() => fetch.mockRestore());
      }
      act(() => addNestedSessionDraft(queryClient, "temp:nested", source));
      const placeholder = await screen.findByText("New nested agent");
      expect(placeholder.closest("li")).toHaveAttribute("data-sibling-session", "true");
      expect(placeholder.closest("a")).toHaveAttribute("href", `/?sibling=${source.id}`);
      expect(await screen.findByText("conv_peer")).toBeInTheDocument();
      const rowNode = placeholder.closest("li");
      expect(rowNode).toHaveClass("ml-6");
      if (scope.endsWith("backfill")) {
        const fetch = vi.spyOn(identity, "authenticatedFetch").mockResolvedValue(
          new Response(
            JSON.stringify(
              conv("created", "Codex", {
                family,
                labels,
                project_id,
                permission_level: 4,
                title: "New task",
              }),
            ),
          ),
        );
        onTestFinished(() => fetch.mockRestore());
      }
      if (scope === "project-local-backfill") {
        load([...members, conv("temp:nested", "Codex", { title: null, provisional: true })]);
        refresh();
        expect(screen.getByText("New nested agent").closest("li")).toBe(rowNode);
        expect(
          within(screen.getByText("Example project").closest("section")!).getByText(
            "New nested agent",
          ),
        ).toBeInTheDocument();
      }
      act(() => updateNestedSessionDraft(queryClient, "temp:nested", "created"));
      if (scope.endsWith("backfill")) {
        load([
          ...members,
          ...(scope.endsWith("local-backfill")
            ? [conv("created", "Codex", { title: "Optimistic title" })]
            : []),
        ]);
        refresh();
        await waitFor(() =>
          expect(queryClient.getQueryData(["conversation-backfill", "created"])).toMatchObject({
            family,
          }),
        );
        expect(queryClient.getQueryData(["nested-session-drafts"])).toEqual([
          expect.objectContaining({ id: "created", created: true }),
        ]);
        expect(screen.getByText("New task").closest("li")).toBe(rowNode);
        expect(rowNode).toHaveAttribute("data-sibling-session", "true");
        expect(
          within(
            screen
              .getByText(scope.startsWith("project") ? "Example project" : "Pinned")
              .closest("section")!,
          ).getByText("New task"),
        ).toBeInTheDocument();
      }
      load([
        ...members.filter((row) => scope !== "source-off-page" || row.id !== source.id),
        conv("created", "Codex", { family, labels, project_id, title: "New task" }),
      ]);
      refresh();
      await waitFor(() => expect(screen.queryByText("New nested agent")).toBeNull());
      expect(screen.getByText("New task").closest("li")).toBe(rowNode);
      await waitFor(() => expect(queryClient.getQueryData(["nested-session-drafts"])).toEqual([]));
      if (scope === "source-off-page") expect(screen.queryByText("conv_peer")).toBeNull();
      if (scope === "pinned-shared") {
        load([...members, conv("created", "Codex", { family, title: "Renamed task" })]);
        refresh();
        expect(screen.getByText("Renamed task")).toBeInTheDocument();
        expect(screen.queryByText("New task")).toBeNull();
        load(members);
        refresh();
        expect(screen.queryByText("Renamed task")).toBeNull();
      }
      act(() => addNestedSessionDraft(queryClient, "temp:cancelled", source));
      expect(await screen.findByText("New nested agent")).toBeInTheDocument();
      act(() => removeNestedSessionDraft(queryClient, "temp:cancelled"));
      await waitFor(() => expect(screen.queryByText("New nested agent")).toBeNull());
    },
  );

  it.each(["deleted", "archived", "not-owned", "source-deleted"])(
    "retires a draft confirmed %s before a list refresh",
    async (reason) => {
      const parent = conv("conv_parent", "Codex", {
        family: { id: "family", representative_id: "conv_parent", pinned: false },
      });
      mockConversations([parent]);
      const fetch = vi.spyOn(identity, "authenticatedFetch").mockImplementation(async () =>
        reason === "deleted" || reason === "source-deleted"
          ? new Response(null, { status: 404 })
          : new Response(
              JSON.stringify(
                conv("deleted", "Codex", {
                  family: parent.family,
                  archived: reason === "archived",
                  permission_level: reason === "not-owned" ? 1 : 4,
                  owner: null,
                }),
              ),
            ),
      );
      onTestFinished(() => fetch.mockRestore());
      const { queryClient } = renderSidebar();
      act(() =>
        addNestedSessionDraft(queryClient, "temp:deleted", {
          id: reason === "source-deleted" ? "missing-source" : parent.id,
          createdAt: 1,
          labels: {},
          family: parent.family,
        } as Session),
      );
      expect(queryClient.getQueryData(["nested-session-drafts"])).toHaveLength(1);
      if (reason !== "source-deleted")
        act(() => updateNestedSessionDraft(queryClient, "temp:deleted", "deleted"));
      await waitFor(() => expect(queryClient.getQueryData(["nested-session-drafts"])).toEqual([]));
      expect(fetch).toHaveBeenCalledWith(
        expect.stringContaining(
          `/v1/sessions/${reason === "source-deleted" ? "missing-source" : "deleted"}?`,
        ),
      );
      expect(screen.queryByText("New nested agent")).toBeNull();
    },
  );

  it.each([
    { inProject: false, legacyRepresentative: false },
    { inProject: true, legacyRepresentative: false },
    { inProject: false, legacyRepresentative: true },
  ])(
    "keeps legacy pins grouped (project: $inProject, representative pin: $legacyRepresentative)",
    ({ inProject, legacyRepresentative }) => {
      const family = { id: "family", representative_id: "conv_parent", pinned: false };
      if (inProject) projectsMock.push("Example project");
      const project_id = inProject ? "p_Example project" : null;
      const labels: Record<string, string> = {};
      const members = ["conv_parent", "conv_peer", "conv_nested"].map((id, index) =>
        conv(id, "Claude Code", {
          family,
          project_id,
          created_at: index + 1,
          labels: {
            ...labels,
            ...(id === "conv_nested" || (legacyRepresentative && id === "conv_parent")
              ? { "omnigent.pinned": "1" }
              : {}),
          },
        }),
      );
      mockConversations(members);
      seedPins(["conv_nested", ...(legacyRepresentative ? ["conv_parent"] : [])]);
      const { refresh } = renderSidebar();
      if (inProject) fireEvent.click(screen.getByRole("button", { name: /^Example project/ }));
      expect(screen.getAllByText("conv_nested")).toHaveLength(1);
      if (legacyRepresentative) {
        const pinned = screen.getByText("Pinned").closest("section")!;
        for (const row of members) expect(within(pinned).getByText(row.id)).toBeInTheDocument();
      }
      expect(screen.getByText("conv_nested").closest("li")).toHaveAttribute(
        "data-sibling-session",
        "true",
      );
      expect(
        within(screen.getByText("conv_nested").closest("li")!).queryByTestId(
          "quick-pin-conversation",
        ),
      ).toBeNull();
      expect(
        screen.getByRole("button", { name: "Collapse session family" }).closest("a"),
      ).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: "Collapse session family" }));
      expect(screen.queryByText("conv_nested")).toBeNull();
      mockConversations(members.map((row) => ({ ...row, family: { ...family, pinned: true } })));
      seedPins(["conv_parent", "conv_nested"]);
      refresh();
      const pinnedSection = screen.getByText("Pinned").closest("section")!;
      expect(within(pinnedSection).getByText("conv_parent")).toBeInTheDocument();
      expect(within(pinnedSection).queryByText("conv_nested")).toBeNull();
      fireEvent.click(within(pinnedSection).getByRole("button", { name: "Expand session family" }));
      for (const id of ["conv_parent", "conv_peer", "conv_nested"]) {
        expect(screen.getAllByText(id)).toHaveLength(1);
        expect(within(pinnedSection).getByText(id)).toBeInTheDocument();
      }
    },
  );

  it.each([false, true])(
    "keeps siblings nested while representative deletion refreshes (project: %s)",
    (inProject) => {
      const family = { id: "family", representative_id: "conv_parent", pinned: false };
      if (inProject) projectsMock.push("Customer X");
      const project_id = inProject ? "p_Customer X" : null;
      const labels: Record<string, string> = {};
      const members = ["conv_parent", "conv_peer", "conv_last"].map((id, index) =>
        conv(id, "Claude Code", { family, labels, project_id, created_at: index + 1 }),
      );
      mockConversations(members);
      const { refresh } = renderSidebar();
      if (inProject) fireEvent.click(screen.getByRole("button", { name: /^Customer X/ }));
      for (const updated of [
        members.slice(1),
        members
          .slice(1)
          .map((row) => ({ ...row, family: { ...family, representative_id: "conv_peer" } })),
      ]) {
        mockConversations(updated);
        refresh();
        const representative = screen.getByText("conv_peer").closest("li")!;
        expect(representative).not.toHaveAttribute("data-sibling-session");
        expect(
          within(representative).getByRole("button", { name: "Collapse session family" }),
        ).toBeInTheDocument();
        expect(screen.getByText("conv_last").closest("li")).toHaveAttribute(
          "data-sibling-session",
          "true",
        );
      }
    },
  );

  it.each([false, true])(
    "keeps the representative in the first display page (project: %s)",
    (inProject) => {
      const family = { id: "family", representative_id: "conv_0", pinned: false };
      if (inProject) projectsMock.push("Customer X");
      mockConversations(
        Array.from({ length: 6 }, (_, index) =>
          conv(`conv_${index}`, "Claude Code", {
            created_at: index,
            updated_at: index,
            family,
            project_id: inProject ? "p_Customer X" : null,
            labels: {},
          }),
        ),
      );
      renderSidebar(true, "/", undefined, undefined, [], vi.fn(), {
        ...sidebarConfig,
        displayPageSize: 5,
      });
      if (inProject) fireEvent.click(screen.getByRole("button", { name: /^Customer X/ }));
      expect(screen.getByText("conv_0")).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Collapse session family" })).toBeInTheDocument();
      // Nested sessions list newest first, so the oldest one is past the first page.
      for (let index = 2; index <= 5; index++) {
        expect(screen.getByText(`conv_${index}`).closest("li")).toHaveAttribute(
          "data-sibling-session",
          "true",
        );
      }
      expect(screen.queryByText("conv_1")).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: inProject ? /Show more/ : "Load more" }));
      expect(screen.getByText("conv_1").closest("li")).toHaveAttribute(
        "data-sibling-session",
        "true",
      );
    },
  );

  it.each(
    (["sessions", "project", "pinned"] as const).flatMap((scope) =>
      (["updated", "created"] as const).map((ordering) => [scope, ordering] as const),
    ),
  )(
    "lists nested sessions by the selected ordering beneath their parent (%s, %s)",
    (scope, ordering) => {
      localStorage.setItem("omnigent:sidebar-view", JSON.stringify({ ordering }));
      const pinned = scope === "pinned";
      const family = {
        id: "family",
        representative_id: "conv_parent",
        pinned,
        ...(pinned ? { pinned_at: "1" } : {}),
      };
      if (scope === "project") projectsMock.push("Customer X");
      mockConversations(
        (
          [
            ["conv_parent", 1, 10],
            ["conv_newer", 3, 30],
            ["conv_older", 2, 50],
          ] as const
        ).map(([id, created_at, updated_at]) =>
          conv(id, "Claude Code", {
            created_at,
            updated_at,
            family,
            project_id: scope === "project" ? "p_Customer X" : null,
            labels: {},
          }),
        ),
      );
      if (pinned) seedPins(["conv_parent"]);
      renderGroupingSidebar();
      if (scope === "project") fireEvent.click(screen.getByRole("button", { name: /^Customer X/ }));
      expect(
        screen.getAllByRole("link", { name: /^conv_/ }).map((link) => link.textContent),
      ).toEqual(
        ordering === "updated"
          ? ["conv_parent", "conv_older", "conv_newer"]
          : ["conv_parent", "conv_newer", "conv_older"],
      );
    },
  );

  it("names each row's family role in its tooltip", async () => {
    const family = { id: "family", representative_id: "conv_parent", pinned: false };
    mockConversations([
      conv("conv_parent", "Claude Code", { updated_at: 3, created_at: 1, family }),
      conv("conv_nested_a", "Claude Code", { updated_at: 2, created_at: 2, family }),
      conv("conv_nested_b", "Claude Code", { updated_at: 1, created_at: 3, family }),
    ]);
    renderSidebar();

    fireEvent.pointerEnter(screen.getByRole("link", { name: /conv_parent/ }), {
      pointerType: "mouse",
    });
    expect(await screen.findByTestId("session-tooltip-family")).toHaveTextContent(
      /^Nested sessions\s*2$/,
    );
    cleanup();

    renderSidebar();
    fireEvent.pointerEnter(screen.getByRole("link", { name: /conv_nested_a/ }), {
      pointerType: "mouse",
    });
    expect(await screen.findByTestId("session-tooltip-family")).toHaveTextContent(
      /^Nested in\s*conv_parent$/,
    );
  });

  it("opens a family parent without toggling it; only its icon button toggles", () => {
    const family = { id: "family", representative_id: "conv_parent", pinned: false };
    mockConversations([
      conv("conv_parent", "Claude Code", { updated_at: 2, family }),
      conv("conv_nested", "Claude Code", { updated_at: 1, family }),
    ]);
    renderSidebar();
    const parent = screen.getByRole("link", { name: /conv_parent/ });

    fireEvent.click(parent);
    expect(screen.getByText("conv_nested")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Collapse session family" }));
    expect(screen.queryByText("conv_nested")).toBeNull();
    fireEvent.click(parent);
    expect(screen.queryByText("conv_nested")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Expand session family" }));
    expect(screen.getByText("conv_nested")).toBeInTheDocument();
  });

  it("restores each family's collapsed state when the sidebar mounts again", () => {
    const family = { id: "family", representative_id: "conv_parent", pinned: false };
    mockConversations([
      conv("conv_parent", "Claude Code", { updated_at: 2, family }),
      conv("conv_nested", "Claude Code", { updated_at: 1, family }),
    ]);
    renderSidebar();
    fireEvent.click(screen.getByRole("button", { name: "Collapse session family" }));

    cleanup();
    renderSidebar();
    expect(screen.queryByText("conv_nested")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Expand session family" }));

    cleanup();
    renderSidebar();
    expect(screen.getByText("conv_nested")).toBeInTheDocument();
  });

  it("stores only the most recently collapsed families", () => {
    const stale = Array.from(
      { length: MAX_STORED_COLLAPSED_SESSION_FAMILIES },
      (_, index) => `stale_${index}`,
    );
    localStorage.setItem(COLLAPSED_SESSION_FAMILIES_STORAGE_KEY, JSON.stringify(stale));
    const family = { id: "family", representative_id: "conv_parent", pinned: false };
    mockConversations([
      conv("conv_parent", "Claude Code", { updated_at: 2, family }),
      conv("conv_nested", "Claude Code", { updated_at: 1, family }),
    ]);
    renderSidebar();
    fireEvent.click(screen.getByRole("button", { name: "Collapse session family" }));

    expect(JSON.parse(localStorage.getItem(COLLAPSED_SESSION_FAMILIES_STORAGE_KEY)!)).toEqual([
      ...stale.slice(1),
      "family",
    ]);
  });
});

// The sidebar splits sessions across two tabs: "My sessions" (owned, with the
// full Pinned / Projects / Chats structure) and "Shared with me" (a flat list).
describe("Sidebar tabs", () => {
  it("keeps New session visible on both tabs and snaps back to My sessions when used", () => {
    mockConversations([
      conv("conv_mine", "Claude Code"),
      conv("conv_shared", "Claude Code", { owner: "other@example.com" }),
    ]);
    renderSidebar();
    expect(screen.getByTestId("new-chat-button")).toBeInTheDocument();

    // New session always creates a session the viewer owns, so it stays
    // reachable on the Shared tab too (not hidden).
    showSharedTab();
    expect(screen.getByTestId("new-chat-button")).toBeInTheDocument();
    expect(screen.getByText("conv_shared")).toBeInTheDocument();

    // Using it flips back to "My sessions": the shared row hides and the owned
    // one returns.
    fireEvent.click(screen.getByTestId("new-chat-button"));
    expect(screen.getByText("conv_mine")).toBeInTheDocument();
    expect(screen.queryByText("conv_shared")).toBeNull();
  });

  it("drops the Shared filter option on a backend without sharing", () => {
    // A backend without sharing omits Others while retaining the archive control.
    isServerLocalMock.mockReturnValue(true);
    mockConversations([
      conv("conv_mine", "Claude Code"),
      conv("conv_done", "Claude Code", { archived: true }),
    ]);
    renderSidebar(true, "/", undefined, undefined, [], undefined, {
      ...sidebarConfig,
      sharedAvailable: false,
    });

    fireEvent.pointerDown(screen.getByTestId("session-filter"), {
      button: 0,
      ctrlKey: false,
      pointerType: "mouse",
    });
    expect(screen.queryByTestId("session-owner-shared")).toBeNull();
    fireEvent.keyDown(document.activeElement!, { key: "Escape" });
    selectSessionFilter("archived");

    // Picking a filter still re-scopes the list here — the local-server case
    // must not pin the scope and swallow the choice.
    expect(screen.getByText("conv_done")).toBeInTheDocument();
    expect(screen.queryByText("conv_mine")).toBeNull();
  });

  it("shows every pinned session in Pinned regardless of the My/Shared filter", () => {
    // Pins are ownership-agnostic, so the Pinned section always includes all
    // pinned sessions — an owned pin stays visible on the Shared tab and a
    // shared pin stays visible on My sessions. Only the unpinned rows re-scope
    // with the filter.
    mockConversations([
      conv("conv_mine", "Claude Code"),
      conv("conv_shared", "Claude Code", { owner: "other@example.com" }),
    ]);
    seedPins(["conv_mine", "conv_shared"]);
    renderSidebar();

    // "My sessions": both pins show under Pinned even though conv_shared is not
    // owned by the viewer.
    selectSessionFilter("mine");
    const minePinned = screen.getByText("Pinned").closest("section")!;
    expect(within(minePinned).getByText("conv_mine")).toBeInTheDocument();
    expect(within(minePinned).getByText("conv_shared")).toBeInTheDocument();

    // "Shared with me": both pins still show under Pinned even though
    // conv_mine is owned by the viewer.
    showSharedTab();
    const sharedPinned = screen.getByText("Pinned").closest("section")!;
    expect(within(sharedPinned).getByText("conv_mine")).toBeInTheDocument();
    expect(within(sharedPinned).getByText("conv_shared")).toBeInTheDocument();

    // "Archived sessions": the (non-archived) pins still show under Pinned —
    // switching to Archived doesn't empty the section.
    selectSessionFilter("archived");
    const archivedPinned = screen.getByText("Pinned").closest("section")!;
    expect(within(archivedPinned).getByText("conv_mine")).toBeInTheDocument();
    expect(within(archivedPinned).getByText("conv_shared")).toBeInTheDocument();
  });

  it.each([503, 403])(
    "keeps cached shared projects only for retryable paging failures on Others (HTTP %i)",
    async (failureStatus) => {
      projectsMock.push("Alpha");
      mockConversations([
        conv("conv_mine", "Claude Code", { project_id: "p_Alpha", labels: {} }),
        conv("conv_shared", "Claude Code", { owner: "other@example.com" }),
      ]);
      const first = { id: "a".repeat(32), name: "Shared planning" };
      const second = { id: "b".repeat(32), name: "Shared delivery" };
      let failedPage: string | null | undefined = null;
      const originalFetch = globalThis.fetch;
      vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = new URL(input instanceof Request ? input.url : String(input), location.origin);
        if (url.pathname !== "/v1/factory/shared-projects") return originalFetch(input, init);
        const cursor = url.searchParams.get("after");
        if (cursor === failedPage)
          return Response.json({ detail: "Unavailable" }, { status: failureStatus });
        return Response.json({
          object: "list",
          data: cursor === null ? [first] : [second],
          next_cursor: cursor === null ? "next-projects" : null,
        });
      });
      onTestFinished(() => {
        vi.stubGlobal("fetch", originalFetch);
      });
      renderSidebar(true, "/", undefined, { ...FALLBACK_SERVER_INFO, factory_available: true });
      expect(screen.getByText("Projects")).toBeInTheDocument();

      showSharedTab();
      expect(screen.getByText("Projects")).toBeInTheDocument();
      expect(screen.queryByText("Alpha")).toBeNull();
      expect(screen.getByText("conv_shared")).toBeInTheDocument();
      const initialRetry = await screen.findByRole("button", { name: "Retry shared projects" });
      failedPage = undefined;
      fireEvent.click(initialRetry);
      const firstLink = await screen.findByTitle(`Shared project: ${first.name}`);
      expect(firstLink).toHaveAttribute(
        "href",
        `/projects/Shared%20planning?projectId=${first.id}`,
      );
      failedPage = "next-projects";
      fireEvent.click(screen.getByRole("button", { name: "Show more projects" }));
      const retry = await screen.findByRole("button", { name: "Retry shared projects" });
      if (failureStatus === 503) {
        expect(screen.getByTitle(`Shared project: ${first.name}`)).toHaveAttribute(
          "href",
          `/projects/Shared%20planning?projectId=${first.id}`,
        );
      } else {
        expect(screen.queryByTitle(`Shared project: ${first.name}`)).toBeNull();
      }
      failedPage = undefined;
      fireEvent.click(retry);
      await screen.findByTitle(`Shared project: ${first.name}`);
      fireEvent.click(screen.getByRole("button", { name: "Show more projects" }));
      expect(await screen.findByTitle(`Shared project: ${second.name}`)).toHaveAttribute(
        "href",
        `/projects/Shared%20delivery?projectId=${second.id}`,
      );
      expect(screen.getByTitle(`Shared project: ${first.name}`)).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Show more projects" })).toBeNull();
      selectSessionFilter("mine");
      expect(screen.getByRole("button", { name: "Alpha" })).toBeInTheDocument();
      expect(screen.queryByTitle(`Shared project: ${second.name}`)).toBeNull();
    },
  );

  it("keeps a shared session in the flat list on a project-name collision", () => {
    // Filing is owner-only (UNLIKE pins), so `projectGroups` membership is
    // ownership-gated. A session shared with the viewer that carries its own
    // names must NOT be treated as filed — otherwise `filedIds` would swallow
    // it and it would vanish from the flat Sessions list. (The folder's own
    // expanded contents come from the owner-scoped `?project=` server fetch,
    // so this asserts the parent-level flat-list scoping the fix changed.)
    projectsMock.push("Alpha");
    mockConversations([
      conv("conv_owned", "Claude Code", { project_id: "p_Alpha", labels: {} }),
      // Shared (owner set) with the SAME project-name label — the collision.
      conv("conv_shared_alpha", "Claude Code", {
        owner: "other@example.com",
        project_id: "p_Alpha",
        labels: {},
      }),
    ]);
    renderSidebar();

    // The shared session shows on "All sessions" (the default "My sessions" tab
    // scopes it out). The owned session is filed (peeled out of the flat list
    // into its collapsed folder), but the shared collision stays in the flat
    // Sessions list rather than being pulled into the viewer's folder.
    selectSessionFilter("all");
    const sessionsSection = screen.getByText("Sessions").closest("section")!;
    expect(within(sessionsSection).queryByText("conv_owned")).toBeNull();
    expect(within(sessionsSection).getByText("conv_shared_alpha")).toBeInTheDocument();
  });

  it("keeps paginating when the shared tab is empty on the loaded page but more exist", () => {
    // The list is one paginated stream (owned + shared mixed, updated_at desc),
    // so page 1 can be all-owned while shared sessions live on a later page.
    // The Shared tab must keep its pagination sentinel mounted rather than
    // stranding the user on a false "empty" state.
    const observer = stubIntersectionObserver();
    onTestFinished(() => {
      vi.unstubAllGlobals();
    });

    const fetchNextPage = vi.fn();
    const rows = [conv("conv_mine", "Claude Code")]; // owned only on this page
    useConvMock.mockImplementation(
      () =>
        ({
          data: {
            pages: [{ data: rows, first_id: rows[0]!.id, last_id: rows[0]!.id, has_more: true }],
            pageParams: [undefined],
          },
          isLoading: false,
          isError: false,
          error: null,
          fetchNextPage,
          hasNextPage: true,
          isFetchingNextPage: false,
        }) as unknown as ReturnType<typeof useConversations>,
    );
    renderSidebar();

    showSharedTab();
    // False-empty on the loaded window, but the sentinel is still mounted.
    expect(screen.getAllByText("No sessions")[0]).toBeInTheDocument();
    observer.callback?.(
      [{ isIntersecting: true } as IntersectionObserverEntry],
      {} as IntersectionObserver,
    );
    expect(fetchNextPage).toHaveBeenCalled();
  });
});

// Section headers double as collapse toggles, persisted to localStorage so
// the preference survives reloads (same contract as pins).
describe("Sidebar collapsible sections", () => {
  it("collapses a section on header click and persists across remount", () => {
    mockConversations([conv("conv_mine", "Claude Code"), conv("conv_mine_two", "Claude Code")]);
    renderSidebar();

    // Collapse hides the section's rows but keeps the header — a vanished
    // header would strand the user with no way to expand again.
    fireEvent.click(screen.getByRole("button", { name: "Sessions" }));
    expect(screen.queryByText("conv_mine")).toBeNull();
    expect(screen.queryByText("conv_mine_two")).toBeNull();
    expect(screen.getByRole("button", { name: "Sessions" })).toBeInTheDocument();

    // Fresh mount re-reads localStorage: still collapsed. If this fails,
    // the toggle wrote state only to memory and reloads lose it.
    cleanup();
    renderSidebar();
    expect(screen.queryByText("conv_mine")).toBeNull();

    // Expanding brings the rows back.
    fireEvent.click(screen.getByRole("button", { name: "Sessions" }));
    expect(screen.getByText("conv_mine")).toBeInTheDocument();
  });
});

// Pagination belongs to the Sessions list: collapsing it must take the
// "Load more" button with it, or the button floats under nothing.
describe("Sidebar load-more vs collapsed Sessions", () => {
  it("hides Load more while Sessions is collapsed and restores it on expand", () => {
    const rows = [conv("conv_mine", "Claude Code")];
    useConvMock.mockImplementation(
      () =>
        ({
          data: {
            pages: [{ data: rows, first_id: rows[0]!.id, last_id: rows[0]!.id, has_more: true }],
            pageParams: [undefined],
          },
          isLoading: false,
          isError: false,
          error: null,
          fetchNextPage: vi.fn(),
          hasNextPage: true,
          isFetchingNextPage: false,
        }) as unknown as ReturnType<typeof useConversations>,
    );
    renderSidebar();

    expect(screen.getByRole("button", { name: "Load more" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Sessions" }));
    // Collapsed Sessions hides its rows AND the pagination affordance.
    expect(screen.queryByText("conv_mine")).toBeNull();
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Sessions" }));
    expect(screen.getByRole("button", { name: "Load more" })).toBeInTheDocument();
  });

  it("auto-fetches the next page when the sentinel scrolls into view (infinite scroll)", () => {
    writeSidebarOwnerFilter("all");

    // Capture the IntersectionObserver callback so the test can simulate the
    // sentinel entering the scroll viewport.
    const observer = stubIntersectionObserver();
    onTestFinished(() => {
      vi.unstubAllGlobals();
    });

    const fetchNextPage = vi.fn();
    const rows = [conv("conv_mine", "Claude Code")];
    useConvMock.mockImplementation(
      () =>
        ({
          data: {
            pages: [{ data: rows, first_id: rows[0]!.id, last_id: rows[0]!.id, has_more: true }],
            pageParams: [undefined],
          },
          isLoading: false,
          isError: false,
          error: null,
          fetchNextPage,
          hasNextPage: true,
          isFetchingNextPage: false,
        }) as unknown as ReturnType<typeof useConversations>,
    );
    renderSidebar();

    // The sentinel is observed, and nothing is fetched until it intersects.
    expect(observer.observe).toHaveBeenCalledTimes(1);
    expect(fetchNextPage).not.toHaveBeenCalled();

    // Simulate the sentinel leaving view, then entering it.
    observer.callback!([{ isIntersecting: false } as IntersectionObserverEntry], {} as never);
    expect(fetchNextPage).not.toHaveBeenCalled();
    observer.callback!([{ isIntersecting: true } as IntersectionObserverEntry], {} as never);
    expect(fetchNextPage).toHaveBeenCalledTimes(2);
  });
});

// The sidebar uses two queries: an all-sessions query for inbox/WS and a
// tab-scoped query for display on the "mine" and "shared" tabs. The tab-scoped
// query passes `visibility` to the server so the server paginates only the
// relevant sessions (proper fix for OMNI-6002).
describe("Sidebar visibility filter (server-side mine/shared split)", () => {
  it('calls useConversations with visibility="mine" when on the mine tab', () => {
    mockConversations([conv("conv_mine", "Claude Code")]);
    renderSidebar();

    // Sidebar always renders on the "mine" tab by default. Check that one of the
    // useConversations calls passes visibility="mine" (the tab-scoped query).
    const calls = useConvMock.mock.calls;
    const mineCall = calls.find((args) => args[4] === "mine");
    expect(mineCall).toBeDefined();
    // The tab-scoped query uses includeArchived=false and enabled=true.
    expect(mineCall![1]).toBe(false);
    expect((mineCall![2] as { enabled?: boolean }).enabled).toBe(true);
  });

  it('calls useConversations with visibility="shared" when on the shared tab', () => {
    mockConversations([conv("conv_mine", "Claude Code")]);
    renderSidebar();
    selectSessionFilter("shared");

    const calls = useConvMock.mock.calls;
    const sharedCall = calls.find((args) => args[4] === "shared");
    expect(sharedCall).toBeDefined();
    expect(sharedCall![1]).toBe(false);
    expect((sharedCall![2] as { enabled?: boolean }).enabled).toBe(true);
  });

  it("disables the tab-scoped query when on the all tab", () => {
    mockConversations([conv("conv_mine", "Claude Code")]);
    renderSidebar();
    selectSessionFilter("all");

    const calls = useConvMock.mock.calls;
    // No call should pass visibility="mine" or "shared" — the tab-scoped query
    // is disabled (enabled=false) when the active tab is "all".
    const disabledTabCalls = calls.filter(
      (args) => (args[2] as { enabled?: boolean })?.enabled === false,
    );
    expect(disabledTabCalls.length).toBeGreaterThan(0);
  });

  it("renders sessions from the tab-scoped query on the mine tab", () => {
    // When on the "mine" tab the display query is the filtered one. Both calls
    // return the same mock data here, so the visible session row reflects the
    // tab-scoped result.
    mockConversations([conv("conv_mine", "Claude Code")]);
    renderSidebar();

    expect(screen.getByText("conv_mine")).toBeInTheDocument();
  });
});

// Project feature: sessions carrying a project label are peeled out of the
// "Sessions" list into a folder under the "Projects" group (rendered between
// Pinned and Sessions). The project list comes from useProjects() (mocked here).
describe("Sidebar project sections", () => {
  it("groups sessions by their project label, separate from Sessions", () => {
    projectsMock.push("Customer X");
    mockConversations([
      conv("conv_unfiled", "Claude Code"),
      conv("conv_filed", "Claude Code", { project_id: "p_Customer X", labels: {} }),
    ]);
    renderSidebar();

    // projects default collapsed, so the row is hidden until the header is
    // clicked. The unfiled session stays visible in Sessions regardless.
    const recentSection = screen.getByText("Sessions").closest("section")!;
    expect(within(recentSection).getByText("conv_unfiled")).toBeInTheDocument();
    expect(within(recentSection).queryByText("conv_filed")).toBeNull();
    expect(screen.queryByText("conv_filed")).toBeNull();

    // Expanding the project reveals its session under the project section.
    fireEvent.click(screen.getByRole("button", { name: /^Customer X/ }));
    const projectSection = screen.getByText("Customer X").closest("section")!;
    expect(within(projectSection).getByText("conv_filed")).toBeInTheDocument();
    expect(within(recentSection).queryByText("conv_filed")).toBeNull();
  });

  it("fills a folder from its own fetch, independent of the global list window", async () => {
    projectsMock.push("Customer X");
    // The global list holds only an unfiled chat — the project's sessions are
    // on an unloaded global page (the reported bug: folder showed "No chats"
    // until you scrolled). The folder fetches them itself via useProjectSessions.
    mockConversations([conv("conv_unfiled", "Claude Code")]);
    projectSessionsMock.current["Customer X"] = [
      conv("conv_far_1", "Claude Code", { project_id: "p_Customer X", labels: {} }),
      conv("conv_far_2", "Claude Code", { project_id: "p_Customer X", labels: {} }),
    ];
    renderSidebar();

    // Collapsed by default: rows hidden even though the folder would fetch them.
    expect(screen.queryByText("conv_far_1")).toBeNull();

    // Expanding shows the folder's own members — none of which are in the
    // global list — proving per-folder fetching, not global-window filtering.
    fireEvent.click(screen.getByRole("button", { name: /^Customer X/ }));
    const projectSection = screen.getByText("Customer X").closest("section")!;
    expect(within(projectSection).getByText("conv_far_1")).toBeInTheDocument();
    expect(within(projectSection).getByText("conv_far_2")).toBeInTheDocument();
  });

  it("keeps the viewer's sessions listed while identity is still unresolved", () => {
    // A transient /v1/me failure leaves the viewer unknown until a retry succeeds.
    const viewer = vi.spyOn(identity, "getCurrentUserId").mockReturnValue(null);
    try {
      projectsMock.push("Customer X");
      const owned = { owner: "viewer@example.com", permission_level: 4 };
      const filed = { ...owned, project_id: "p_Customer X", labels: {} };
      mockConversations([
        conv("conv_unfiled", "Claude Code", owned),
        conv("conv_filed", "Claude Code", filed),
        conv("conv_shared_filed", "Claude Code", {
          owner: "other@example.com",
          permission_level: 1,
          project_id: "p_Customer X",
          labels: {},
        }),
      ]);
      projectSessionsMock.current["Customer X"] = [conv("conv_far", "Claude Code", filed)];
      renderSidebar();
      selectSessionFilter("mine");

      fireEvent.click(screen.getByRole("button", { name: /^Customer X/ }));
      const projectSection = screen.getByText("Customer X").closest("section")!;
      expect(within(projectSection).getByText("conv_filed")).toBeInTheDocument();
      expect(within(projectSection).getByText("conv_far")).toBeInTheDocument();
      expect(within(projectSection).queryByText("conv_shared_filed")).toBeNull();
      expect(within(projectSection).queryByText(/No sessions/)).toBeNull();
      expect(screen.getByText("conv_unfiled")).toBeInTheDocument();
    } finally {
      viewer.mockRestore();
    }
  });

  it("names the viewer from a folder's own rows when the main list has none", () => {
    const viewer = vi.spyOn(identity, "getCurrentUserId").mockReturnValue(null);
    try {
      projectsMock.push("Customer X");
      mockConversations([]);
      projectSessionsMock.current["Customer X"] = [
        conv("conv_far", "Claude Code", {
          owner: "viewer@example.com",
          permission_level: 4,
          project_id: "p_Customer X",
          labels: {},
        }),
      ];
      renderSidebar();
      selectSessionFilter("mine");

      fireEvent.click(screen.getByRole("button", { name: /^Customer X/ }));
      const projectSection = screen.getByText("Customer X").closest("section")!;
      expect(within(projectSection).getByText("conv_far")).toBeInTheDocument();
      expect(within(projectSection).queryByText(/No sessions/)).toBeNull();
    } finally {
      viewer.mockRestore();
    }
  });

  it("offers a retry instead of the empty state when a folder's fetch fails", () => {
    projectsMock.push("Customer X");
    mockConversations([conv("conv_unfiled", "Claude Code")]);
    projectSessionsErrorRef.current = new Error("429 Too Many Requests");
    const { refresh } = renderSidebar();

    fireEvent.click(screen.getByRole("button", { name: /^Customer X/ }));
    const projectSection = screen.getByText("Customer X").closest("section")!;
    expect(within(projectSection).queryByText(/No sessions/)).toBeNull();
    expect(within(projectSection).getByText(/Couldn't load sessions/)).toBeInTheDocument();
    fireEvent.click(within(projectSection).getByRole("button", { name: "Retry" }));
    expect(projectSessionsRefetch).toHaveBeenCalled();

    projectSessionsErrorRef.current = null;
    projectSessionsMock.current["Customer X"] = [
      conv("conv_far", "Claude Code", { project_id: "p_Customer X", labels: {} }),
    ];
    refresh();
    expect(within(projectSection).getByText("conv_far")).toBeInTheDocument();
    expect(within(projectSection).queryByText(/Couldn't load sessions/)).toBeNull();
  });

  it("keeps a folder's listed sessions alongside the retry when its fetch fails", () => {
    projectsMock.push("Customer X");
    mockConversations([
      conv("conv_filed", "Claude Code", { project_id: "p_Customer X", labels: {} }),
    ]);
    projectSessionsErrorRef.current = new Error("503 Service Unavailable");
    renderSidebar();

    fireEvent.click(screen.getByRole("button", { name: /^Customer X/ }));
    const projectSection = screen.getByText("Customer X").closest("section")!;
    expect(within(projectSection).getByText("conv_filed")).toBeInTheDocument();
    expect(within(projectSection).getByText(/Couldn't load sessions/)).toBeInTheDocument();
    expect(within(projectSection).getByRole("button", { name: "Retry" })).toBeEnabled();
  });

  it("disables a folder's Retry while its fetch is running", () => {
    projectsMock.push("Customer X");
    mockConversations([conv("conv_unfiled", "Claude Code")]);
    projectSessionsErrorRef.current = new Error("503 Service Unavailable");
    projectSessionsFetchingRef.current = true;
    const { refresh } = renderSidebar();

    fireEvent.click(screen.getByRole("button", { name: /^Customer X/ }));
    const projectSection = screen.getByText("Customer X").closest("section")!;
    expect(within(projectSection).getByRole("button", { name: "Retry" })).toBeDisabled();

    projectSessionsFetchingRef.current = false;
    refresh();
    expect(within(projectSection).getByRole("button", { name: "Retry" })).toBeEnabled();
  });

  it("shows a window member inside the folder even when the folder's own fetch lacks it", () => {
    // The optimistic-move frame: the row already carries the folder's
    // first-class id in the loaded window (useMoveToProject's overlay), but
    // the folder's own fetch answered before the PATCH committed and lacks
    // it. The folder body unions both sources, so the just-moved row is
    // visible immediately instead of waiting out the PATCH + refetch chain.
    projectsMock.push("Customer X");
    mockConversations([
      conv("conv_unfiled", "Claude Code"),
      conv("conv_moved", "Claude Code", { project_id: "p_Customer X" }),
    ]);
    projectSessionsMock.current["Customer X"] = [];
    renderSidebar();

    fireEvent.click(screen.getByRole("button", { name: /^Customer X/ }));
    const projectSection = screen.getByText("Customer X").closest("section")!;
    expect(within(projectSection).getByText("conv_moved")).toBeInTheDocument();
    // Grouped out of the flat Sessions list, not duplicated there.
    const recentSection = screen.getByText("Sessions").closest("section")!;
    expect(within(recentSection).queryByText("conv_moved")).toBeNull();
  });

  it("closes the mobile overlay when New session is selected from the project menu", async () => {
    projectsMock.push("Customer X");
    mockConversations([
      conv("conv_filed", "Claude Code", { project_id: "p_Customer X", labels: {} }),
    ]);
    const onClose = vi.fn();
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <SidebarDataProvider>
          <TooltipProvider>
            <MemoryRouter initialEntries={["/"]}>
              <Sidebar open onClose={onClose} />
            </MemoryRouter>
          </TooltipProvider>
        </SidebarDataProvider>
      </QueryClientProvider>,
    );

    fireEvent.pointerDown(screen.getByTestId("project-actions"), { button: 0, ctrlKey: false });
    fireEvent.click(await screen.findByTestId("project-new-session-menu"));
    expect(onClose).toHaveBeenCalled();
  });

  it("starts a project folder collapsed with its rows hidden", () => {
    projectsMock.push("Customer X");
    mockConversations([
      conv("conv_filed", "Claude Code", { project_id: "p_Customer X", labels: {} }),
    ]);
    renderSidebar();

    // The folder header is present under the (default-expanded) Projects group,
    // but the folder itself starts collapsed: its row is hidden and the toggle
    // reports collapsed via aria-expanded. Headers carry no count badge.
    const header = screen.getByRole("button", { name: /^Customer X/ });
    expect(header).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByText("conv_filed")).toBeNull();
  });

  it("holds the selected session under its collapsed project folder", () => {
    projectsMock.push("Customer X");
    mockConversations([
      conv("conv_filed", "Claude Code", { project_id: "p_Customer X", labels: {} }),
    ]);
    // Render with the filed session active (a matched /c/:conversationId route
    // so useParams resolves), instead of the default renderSidebar() which
    // mounts at "/".
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <SidebarDataProvider>
          <TooltipProvider>
            <MemoryRouter initialEntries={["/c/conv_filed"]}>
              <Routes>
                <Route path="/c/:conversationId" element={<Sidebar open onClose={vi.fn()} />} />
              </Routes>
            </MemoryRouter>
          </TooltipProvider>
        </SidebarDataProvider>
      </QueryClientProvider>,
    );

    // Selecting the session doesn't open the folder; its row stays listed under it.
    const header = screen.getByRole("button", { name: /^Customer X/ });
    expect(header).toHaveAttribute("aria-expanded", "false");
    const projectSection = screen.getByText("Customer X").closest("section")!;
    expect(within(projectSection).getByText("conv_filed")).toBeInTheDocument();
  });

  it("moves a pinned project session out into the global Pinned section", () => {
    projectsMock.push("Customer X");
    const family = { id: "family", representative_id: "conv_pinned", pinned: true };
    mockConversations([
      conv("conv_plain", "Claude Code", { project_id: "p_Customer X", labels: {} }),
      conv("conv_pinned", "Claude Code", { project_id: "p_Customer X", labels: {}, family }),
      conv("conv_peer", "Codex", { project_id: "p_Customer X", labels: {}, family }),
    ]);
    // Pin one of the filed sessions via localStorage (client-side pins).
    seedPins(["conv_pinned"]);
    renderSidebar();

    // Pinned takes precedence over Project: the pinned session leaves the
    // project and renders in the flat global Pinned section.
    const pinnedSection = screen.getByText("Pinned").closest("section")!;
    expect(within(pinnedSection).getByText("conv_pinned")).toBeInTheDocument();
    expect(within(pinnedSection).getByText("conv_peer").closest("li")).toHaveAttribute(
      "data-sibling-session",
      "true",
    );

    // The project folder keeps only its non-pinned session.
    fireEvent.click(screen.getByRole("button", { name: /^Customer X/ }));
    const projectSection = screen.getByText("Customer X").closest("section")!;
    expect(within(projectSection).getByText("conv_plain")).toBeInTheDocument();
    expect(within(projectSection).queryByText("conv_pinned")).toBeNull();
    expect(within(projectSection).queryByText("conv_peer")).toBeNull();
  });

  it("does not render a project section when useProjects returns nothing", () => {
    // A session with a stale project label but no matching project entry stays
    // in Sessions — projects are driven by the project list, not the labels alone.
    mockConversations([conv("conv_filed", "Claude Code", { project_id: "Ghost", labels: {} })]);
    renderSidebar();

    expect(screen.queryByText("Ghost")).toBeNull();
    const recentSection = screen.getByText("Sessions").closest("section")!;
    expect(within(recentSection).getByText("conv_filed")).toBeInTheDocument();
  });

  it("expands all project folders at once, then hides the now-redundant control", () => {
    projectsMock.push("Alpha", "Beta");
    mockConversations([
      conv("conv_a", "Claude Code", { project_id: "p_Alpha", labels: {} }),
      conv("conv_b", "Claude Code", { project_id: "p_Beta", labels: {} }),
    ]);
    renderSidebar();

    // Folders default collapsed, so "expand all" is offered up front.
    expect(screen.getByRole("button", { name: /^Alpha/ })).toHaveAttribute(
      "aria-expanded",
      "false",
    );
    expect(screen.getByRole("button", { name: /^Beta/ })).toHaveAttribute("aria-expanded", "false");

    // Open just one folder, then expand all → every folder opens. Expand-all
    // lives in the Projects header kebab, so open it before clicking.
    fireEvent.click(screen.getByRole("button", { name: /^Alpha/ }));
    openProjectsMenu();
    fireEvent.click(screen.getByTestId("expand-all-projects"));
    expect(screen.getByRole("button", { name: /^Alpha/ })).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByRole("button", { name: /^Beta/ })).toHaveAttribute("aria-expanded", "true");

    // With everything open it would be a no-op, so only Collapse all remains.
    openProjectsMenu();
    expect(screen.queryByTestId("expand-all-projects")).toBeNull();
    expect(screen.getByTestId("collapse-all-projects")).toBeInTheDocument();
  });

  it("offers both Expand all and Collapse all while folders are in mixed states", () => {
    projectsMock.push("Alpha", "Beta");
    mockConversations([
      conv("conv_a", "Claude Code", { project_id: "p_Alpha", labels: {} }),
      conv("conv_b", "Claude Code", { project_id: "p_Beta", labels: {} }),
    ]);
    renderSidebar();

    // Nothing open: only Expand all applies — there's nothing to collapse.
    openProjectsMenu();
    expect(screen.getByTestId("expand-all-projects")).toBeInTheDocument();
    expect(screen.queryByTestId("collapse-all-projects")).toBeNull();
    closeProjectsMenu();

    // One of two open (mixed): both are offered, so a partly-open set can be
    // closed in one go without expanding everything first.
    fireEvent.click(screen.getByRole("button", { name: /^Alpha/ }));
    openProjectsMenu();
    expect(screen.getByTestId("expand-all-projects")).toBeInTheDocument();
    expect(screen.getByTestId("collapse-all-projects")).toBeInTheDocument();

    // Collapse all closes every folder outright.
    fireEvent.click(screen.getByTestId("collapse-all-projects"));
    expect(screen.getByRole("button", { name: /^Alpha/ })).toHaveAttribute(
      "aria-expanded",
      "false",
    );
    expect(screen.getByRole("button", { name: /^Beta/ })).toHaveAttribute("aria-expanded", "false");
  });

  it("collapses every folder regardless of how they were opened", () => {
    projectsMock.push("Alpha", "Beta");
    mockConversations([
      conv("conv_a", "Claude Code", { project_id: "p_Alpha", labels: {} }),
      conv("conv_b", "Claude Code", { project_id: "p_Beta", labels: {} }),
    ]);
    renderSidebar();

    // Opened by hand rather than via Expand all — Collapse all still applies.
    fireEvent.click(screen.getByRole("button", { name: /^Alpha/ }));
    fireEvent.click(screen.getByRole("button", { name: /^Beta/ }));
    openProjectsMenu();
    expect(screen.queryByTestId("expand-all-projects")).toBeNull();

    fireEvent.click(screen.getByTestId("collapse-all-projects"));
    expect(screen.getByRole("button", { name: /^Alpha/ })).toHaveAttribute(
      "aria-expanded",
      "false",
    );
    expect(screen.getByRole("button", { name: /^Beta/ })).toHaveAttribute("aria-expanded", "false");

    // Nothing left to collapse, so only Expand all is offered again.
    openProjectsMenu();
    expect(screen.getByTestId("expand-all-projects")).toBeInTheDocument();
    expect(screen.queryByTestId("collapse-all-projects")).toBeNull();
  });

  it("hides the expand-all control while the Projects group is collapsed", () => {
    // With the whole "Projects" group folded, its folders aren't rendered, so
    // expand-all / revert would be a no-op — the control must not show.
    projectsMock.push("Alpha", "Beta");
    mockConversations([
      conv("conv_a", "Claude Code", { project_id: "p_Alpha", labels: {} }),
      conv("conv_b", "Claude Code", { project_id: "p_Beta", labels: {} }),
    ]);
    renderSidebar();

    // Offered (in the header kebab) while the group is expanded (default).
    openProjectsMenu();
    expect(screen.getByTestId("expand-all-projects")).toBeInTheDocument();
    closeProjectsMenu();

    // Collapse the "Projects" group → control disappears from the kebab.
    fireEvent.click(screen.getByRole("button", { name: "Projects" }));
    openProjectsMenu();
    expect(screen.queryByTestId("expand-all-projects")).toBeNull();
    expect(screen.queryByTestId("collapse-all-projects")).toBeNull();
    closeProjectsMenu();

    // Re-expanding the group brings it back.
    fireEvent.click(screen.getByRole("button", { name: "Projects" }));
    openProjectsMenu();
    expect(screen.getByTestId("expand-all-projects")).toBeInTheDocument();
  });

  it("enters session-selection mode from the Projects header kebab", () => {
    projectsMock.push("Alpha");
    mockConversations([
      conv("conv_a", "Claude Code", { project_id: "p_Alpha", labels: {} }),
      conv("conv_loose", "Claude Code"),
    ]);
    renderSidebar();

    // Not selecting yet: the bulk-action bar's exit control is absent.
    expect(screen.queryByRole("button", { name: "Exit selection mode" })).toBeNull();

    // "Select sessions" in the Projects kebab flips the whole sidebar into
    // selection mode (same mode the Sessions-header trigger opens).
    openProjectsMenu();
    fireEvent.click(screen.getByTestId("projects-select-sessions"));
    expect(screen.getByRole("button", { name: "Exit selection mode" })).toBeInTheDocument();
  });

  it("bulk-deletes a folder session as its lists last fetched it", () => {
    projectsMock.push("Alpha");
    const fetched = (labels: Record<string, string>) => {
      const row = conv("conv_a", "Claude Code", { project_id: "p_Alpha", labels: { ...labels } });
      mockConversations([row, conv("conv_loose", "Claude Code")]);
      projectSessionsMock.current.Alpha = [row];
    };
    fetched({ "omnigent.scheduled_task_source": "st_1" });
    const view = renderSidebar();
    fireEvent.click(screen.getByRole("button", { name: /^Alpha/ }));
    openProjectsMenu();
    fireEvent.click(screen.getByTestId("projects-select-sessions"));
    fireEvent.click(within(screen.getByText("Alpha").closest("section")!).getByText("conv_a"));

    fireEvent.click(screen.getByTestId("bulk-delete"));
    expect(
      screen.getByRole("heading", { name: "Delete 1 session and 1 automation?" }),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));

    // The automation is deleted, and the lists refetch the row without its label.
    fetched({});
    view.refresh();
    fireEvent.click(screen.getByTestId("bulk-delete"));
    expect(screen.getByRole("heading", { name: "Delete 1 session(s)?" })).toBeInTheDocument();
    expect(screen.queryByTestId("bulk-automation-source-delete-notice")).toBeNull();
  });

  it("deletes a project (and all its sessions) from the folder kebab after confirming", async () => {
    projectsMock.push("Customer X");
    mockConversations([
      conv("conv_filed", "Claude Code", { project_id: "p_Customer X", labels: {} }),
    ]);
    renderSidebar();

    // Open the project folder's kebab → "Delete project".
    fireEvent.pointerDown(screen.getByRole("button", { name: "Project actions for Customer X" }), {
      button: 0,
      ctrlKey: false,
    });
    fireEvent.click(await screen.findByTestId("delete-project"));

    // The confirmation makes clear it removes every session, then fires the
    // delete with the folder's { id, name }.
    expect(screen.getByText(/all of its sessions/i)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Delete project" }));
    expect(deleteProjectSpy).toHaveBeenCalledWith(
      { id: "p_Customer X", name: "Customer X" },
      expect.anything(),
    );
  });

  it("offers a desktop New session shortcut while keeping the mobile menu accessible", async () => {
    projectsMock.push("Customer X");
    mockConversations([
      conv("conv_filed", "Claude Code", { project_id: "p_Customer X", labels: {} }),
    ]);
    renderSidebar();

    const shortcut = screen.getByRole("link", { name: "New session in Customer X" });
    expect(shortcut).toHaveAttribute("href", "/?project=Customer%20X");
    expect(shortcut).toHaveClass("hidden", "md:flex");
    const menuButton = screen.getByTestId("project-actions");
    expect(menuButton).not.toHaveClass("hidden");
    expect(menuButton).not.toHaveClass("sr-only");
    fireEvent.pointerDown(screen.getByRole("button", { name: "Project actions for Customer X" }), {
      button: 0,
      ctrlKey: false,
    });
    const menuItem = await screen.findByTestId("project-new-session-menu");
    expect(menuItem).not.toHaveClass("hidden");
    expect(menuItem).toHaveClass("md:hidden");
    expect(menuItem.closest("a")).toHaveAttribute("href", "/?project=Customer%20X");
  });

  it("reveals project actions on hover only in the desktop layout", () => {
    projectsMock.push("Customer X");
    mockConversations([
      conv("conv_running", "Claude Code", {
        project_id: "p_Customer X",
        labels: {},
        status: "running",
      }),
    ]);
    renderSidebar();

    const kebab = screen.getByTestId("project-actions");
    const revealWrapper = kebab.closest("div[class*=transition-opacity]")!;
    expect(revealWrapper).toHaveClass("md:opacity-0", "md:group-hover/header:opacity-100");
    const outerBox = kebab.closest("div[class*=absolute]")!;
    expect(outerBox).toHaveClass(
      "md:pointer-events-none",
      "md:group-hover/header:pointer-events-auto",
    );
  });
});

// An expanded folder lists five sessions; each "Show more" lists five more.
describe("Sidebar project Show more", () => {
  // Filed sessions, newest first: conv_filed_0 … conv_filed_{count - 1}.
  const filedSessions = (count: number) =>
    Array.from({ length: count }, (_, i) =>
      conv(`conv_filed_${i}`, "Claude Code", {
        project_id: "p_Customer X",
        labels: {},
        updated_at: 100 - i,
      }),
    );
  const filedIds = (count: number) => filedSessions(count).map((c) => c.id);
  // A head and its fourteen nested sessions, all newer than the filed sessions.
  const familySessions = () => {
    const family = { id: "family", representative_id: "conv_parent", pinned: false };
    return ["conv_parent", ...Array.from({ length: 14 }, (_, i) => `conv_nested_${i}`)].map(
      (id, index) =>
        conv(id, "Claude Code", {
          project_id: "p_Customer X",
          labels: {},
          family,
          created_at: index + 1,
          updated_at: 150,
        }),
    );
  };
  const folderRowIds = () =>
    Array.from(
      screen
        .getByText("Customer X")
        .closest("section")!
        .querySelectorAll("[data-sidebar-session-id]"),
      (row) => row.getAttribute("data-sidebar-session-id"),
    );
  const toggleFolder = () => fireEvent.click(screen.getByRole("button", { name: /^Customer X/ }));

  function LocationProbe() {
    return <div data-testid="loc">{useLocation().pathname}</div>;
  }
  // Mounted on a session route so useParams resolves the open session.
  function renderOnSession(sessionId: string) {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <SidebarDataProvider>
          <TooltipProvider>
            <MemoryRouter initialEntries={[`/c/${sessionId}`]}>
              <Routes>
                <Route path="/c/:conversationId" element={<Sidebar open onClose={vi.fn()} />} />
              </Routes>
              <LocationProbe />
            </MemoryRouter>
          </TooltipProvider>
        </SidebarDataProvider>
      </QueryClientProvider>,
    );
  }

  it("keeps a folder's own members in Custom order across Show more", () => {
    localStorage.setItem(
      "omnigent:sidebar-view",
      JSON.stringify({ ordering: "custom", custom: { base: "updated", since: 1000, ids: [] } }),
    );
    projectsMock.push("Customer X");
    mockConversations([conv("conv_unfiled", "Claude Code")]);
    projectSessionsMock.current["Customer X"] = filedSessions(7);
    renderGroupingSidebar();
    toggleFolder();
    expect(folderRowIds()).toEqual(filedIds(5));

    // The keyboard path: the row menu opens with Enter.
    const first = screen.getByRole("link", { name: "conv_filed_0" }).closest("li")!;
    fireEvent.keyDown(within(first).getByTestId("conversation-actions"), { key: "Enter" });
    fireEvent.click(screen.getByTestId("move-session-down"));
    const moved = ["conv_filed_1", "conv_filed_0", ...filedIds(7).slice(2)];
    expect(folderRowIds()).toEqual(moved.slice(0, 5));
    fireEvent.click(screen.getByTestId("project-show-more"));
    expect(folderRowIds()).toEqual(moved);
  });

  it("lists and reorders every member of a Custom-order folder listing all sessions", () => {
    localStorage.setItem(
      "omnigent:sidebar-view",
      JSON.stringify({ ordering: "custom", custom: { base: "updated", since: 1000, ids: [] } }),
    );
    projectsMock.push("Customer X");
    mockConversations([conv("conv_unfiled", "Claude Code")]);
    projectSessionsMock.current["Customer X"] = filedSessions(7);
    writeProjectFolderCollapse(false);
    renderGroupingSidebar();
    toggleFolder();
    expect(folderRowIds()).toEqual(filedIds(7));
    expect(screen.queryByTestId("project-show-more")).toBeNull();

    // The fifth row can move down past where a page would end.
    const fifth = screen.getByRole("link", { name: "conv_filed_4" }).closest("li")!;
    fireEvent.keyDown(within(fifth).getByTestId("conversation-actions"), { key: "Enter" });
    fireEvent.click(screen.getByTestId("move-session-down"));
    expect(folderRowIds()).toEqual([
      ...filedIds(4),
      "conv_filed_5",
      "conv_filed_4",
      "conv_filed_6",
    ]);
  });

  // A fork filed with its source, created after Custom started.
  const fork = conv("conv_fork", "Claude Code", {
    project_id: "p_Customer X",
    labels: {},
    created_at: 2000,
    updated_at: 2000,
  });
  // A fork made in this tab arrives.
  const forkArrives = (refresh: () => void) => {
    rememberForkSource("conv_fork", "conv_filed_1");
    projectSessionsMock.current["Customer X"] = [fork, ...filedSessions(3)];
    refresh();
  };
  const startCustom = () =>
    localStorage.setItem(
      "omnigent:sidebar-view",
      JSON.stringify({ ordering: "custom", custom: { base: "updated", since: 1000, ids: [] } }),
    );

  it("saves a fork made in this tab right below its source in a Custom-order folder", () => {
    startCustom();
    projectsMock.push("Customer X");
    mockConversations([conv("conv_unfiled", "Claude Code")]);
    projectSessionsMock.current["Customer X"] = filedSessions(3);
    const { refresh } = renderGroupingSidebar();
    toggleFolder();

    forkArrives(refresh);
    expect(folderRowIds()).toEqual(["conv_filed_0", "conv_filed_1", "conv_fork", "conv_filed_2"]);
  });

  it("places a fork its folder listed before the fork request returned", () => {
    startCustom();
    projectsMock.push("Customer X");
    mockConversations([conv("conv_unfiled", "Claude Code")]);
    projectSessionsMock.current["Customer X"] = [fork, ...filedSessions(3)];
    renderGroupingSidebar();
    toggleFolder();
    expect(folderRowIds()).toEqual(["conv_fork", ...filedIds(3)]);

    // Remembering the source re-renders nothing else: no list changes.
    act(() => rememberForkSource("conv_fork", "conv_filed_1"));
    expect(folderRowIds()).toEqual(["conv_filed_0", "conv_filed_1", "conv_fork", "conv_filed_2"]);
  });

  it("keeps a fork's slot when a session from Custom's cutoff second arrives with it", () => {
    startCustom();
    projectsMock.push("Customer X");
    mockConversations([conv("conv_unfiled", "Claude Code")]);
    projectSessionsMock.current["Customer X"] = filedSessions(3);
    const { refresh } = renderGroupingSidebar();
    toggleFolder();

    // Created in this tab in the second Custom started, then listed with the fork.
    const cutoff = conv("conv_cutoff", "Claude Code", {
      project_id: "p_Customer X",
      labels: {},
      created_at: 1000,
      updated_at: 1000,
    });
    markRecentlyCreated(cutoff);
    onTestFinished(clearRecentlyCreated);
    rememberForkSource("conv_fork", "conv_filed_1");
    projectSessionsMock.current["Customer X"] = [fork, cutoff, ...filedSessions(3)];
    refresh();
    expect(folderRowIds()).toEqual([
      "conv_cutoff",
      "conv_filed_0",
      "conv_filed_1",
      "conv_fork",
      "conv_filed_2",
    ]);
  });

  it("leaves a fork at the top without starting Custom under Updated order", () => {
    projectsMock.push("Customer X");
    mockConversations([conv("conv_unfiled", "Claude Code")]);
    projectSessionsMock.current["Customer X"] = filedSessions(3);
    const { refresh } = renderGroupingSidebar();
    toggleFolder();

    forkArrives(refresh);
    expect(folderRowIds()).toEqual(["conv_fork", ...filedIds(3)]);
    expect(localStorage.getItem("omnigent:sidebar-view")).toBeNull();
    // Used up once listed, so switching to Custom later doesn't move the fork.
    expect(takeListedForkSources(() => true).size).toBe(0);
  });

  it("lists the configured number of sessions per Show more click until none remain", () => {
    projectsMock.push("Customer X");
    mockConversations(filedSessions(12));
    renderSidebar();
    toggleFolder();

    expect(folderRowIds()).toEqual(filedIds(PROJECT_FOLDER_PAGE_SIZE));
    // The hand cursor, like the session rows' links.
    expect(screen.getByTestId("project-show-more")).toHaveClass("cursor-pointer");
    fireEvent.click(screen.getByTestId("project-show-more"));
    expect(folderRowIds()).toEqual(filedIds(10));

    // A new count applies to the open folder without a reload, starting from one page.
    act(() => writeProjectFolderPageSize(3));
    expect(folderRowIds()).toEqual(filedIds(3));
    fireEvent.click(screen.getByTestId("project-show-more"));
    expect(folderRowIds()).toEqual(filedIds(6));
    fireEvent.click(screen.getByTestId("project-show-more"));
    fireEvent.click(screen.getByTestId("project-show-more"));
    expect(folderRowIds()).toEqual(filedIds(12));
    expect(screen.queryByTestId("project-show-more")).toBeNull();
  });

  it.each([
    {
      reduceMotion: false,
      animated: ["UL", "LI", "LI", "LI", "LI", "LI"],
      listKeyframes: [
        { height: "140px", overflow: "hidden" },
        { height: "280px", overflow: "hidden" },
      ],
    },
    {
      reduceMotion: false,
      collapsedFamily: true,
      animated: ["UL", "LI", "LI", "LI", "LI", "LI"],
      listKeyframes: [
        { height: "140px", overflow: "hidden" },
        { height: "280px", overflow: "hidden" },
      ],
    },
    { reduceMotion: true, animated: [], listKeyframes: undefined },
  ])(
    "slides the list open over the rows Show more adds (reduced motion: $reduceMotion, collapsed family: $collapsedFamily)",
    ({ reduceMotion, collapsedFamily = false, animated, listKeyframes }) => {
      projectsMock.push("Customer X");
      if (collapsedFamily) {
        localStorage.setItem(COLLAPSED_SESSION_FAMILIES_STORAGE_KEY, JSON.stringify(["family"]));
      }
      mockConversations([...(collapsedFamily ? familySessions() : []), ...filedSessions(12)]);
      // jsdom has no layout or Web Animations: lists measure 28px per row, and
      // animations are recorded instead of played.
      const animate = vi.fn();
      Object.defineProperty(Element.prototype, "animate", { configurable: true, value: animate });
      Object.defineProperty(HTMLUListElement.prototype, "offsetHeight", {
        configurable: true,
        get(this: HTMLUListElement) {
          return this.children.length * 28;
        },
      });
      const matchMedia = window.matchMedia;
      window.matchMedia = (query: string) => ({
        ...matchMedia(query),
        matches: reduceMotion && query === "(prefers-reduced-motion: reduce)",
      });
      try {
        renderSidebar();
        toggleFolder();
        fireEvent.click(screen.getByTestId("project-show-more"));

        expect(animate.mock.contexts.map((element) => (element as Element).tagName)).toEqual(
          animated,
        );
        expect(animate.mock.calls[0]?.[0]).toEqual(listKeyframes);
      } finally {
        Reflect.deleteProperty(Element.prototype, "animate");
        Reflect.deleteProperty(HTMLUListElement.prototype, "offsetHeight");
        window.matchMedia = matchMedia;
      }
    },
  );

  it.each([
    ...(["project", "sessions"] as const).flatMap((scope) =>
      [false, true].map((initiallyCollapsed) => ({ scope, initiallyCollapsed, exactFit: false })),
    ),
    { scope: "project" as const, initiallyCollapsed: true, exactFit: true },
  ])(
    "keeps a session family together at the display page boundary ($scope, collapsed: $initiallyCollapsed, exact fit: $exactFit)",
    async ({ scope, initiallyCollapsed, exactFit }) => {
      if (scope === "project") projectsMock.push("Customer X");
      const family = { id: "family", representative_id: "conv_parent", pinned: false };
      if (initiallyCollapsed) {
        localStorage.setItem(COLLAPSED_SESSION_FAMILIES_STORAGE_KEY, JSON.stringify([family.id]));
      }
      const sessions = [
        ...filedSessions(4),
        conv("conv_parent", "Claude Code", {
          project_id: "p_Customer X",
          updated_at: 50,
          family,
        }),
        conv("conv_nested", "Claude Code", {
          project_id: "p_Customer X",
          updated_at: 49,
          created_at: 1,
          family,
        }),
        ...filedSessions(exactFit ? 4 : 12)
          .slice(4)
          .map((row, index) => ({ ...row, updated_at: 40 - index })),
      ];
      mockConversations(
        scope === "project" ? sessions : sessions.map((row) => ({ ...row, project_id: null })),
      );
      renderSidebar(true, "/", undefined, undefined, [], vi.fn(), {
        ...sidebarConfig,
        displayPageSize: 5,
      });
      if (scope === "project") toggleFolder();

      const parent = screen.getByText("conv_parent").closest("li")!;
      const rowIds = () =>
        Array.from(
          parent.closest("section")!.querySelectorAll("[data-sidebar-session-id]"),
          (row) => row.getAttribute("data-sidebar-session-id"),
        );
      const moreLabel = scope === "project" ? "Show more" : "Load more";
      if (initiallyCollapsed) {
        expect(rowIds()).toEqual([...filedIds(4), "conv_parent"]);
        fireEvent.click(within(parent).getByRole("button", { name: "Expand session family" }));
      }
      expect(rowIds()).toEqual([...filedIds(4), "conv_parent", "conv_nested"]);
      expect(screen.getByText("conv_nested").closest("li")).toHaveAttribute(
        "data-sibling-session",
        "true",
      );
      fireEvent.click(within(parent).getByRole("button", { name: "Collapse session family" }));
      expect(screen.queryByText("conv_nested")).toBeNull();
      fireEvent.click(within(parent).getByRole("button", { name: "Expand session family" }));
      expect(rowIds()).toEqual([...filedIds(4), "conv_parent", "conv_nested"]);
      if (!exactFit) {
        await act(async () => fireEvent.click(screen.getByRole("button", { name: moreLabel })));
        expect(rowIds()).toEqual([
          ...filedIds(4),
          "conv_parent",
          "conv_nested",
          ...filedIds(9).slice(4),
        ]);
        await act(async () => fireEvent.click(screen.getByRole("button", { name: moreLabel })));
        expect(rowIds()).toHaveLength(14);
      }
      expect(screen.queryByRole("button", { name: moreLabel })).toBeNull();
    },
  );

  it("lists a full page of visible sessions per Show more past a collapsed family", () => {
    projectsMock.push("Customer X");
    mockConversations([
      conv("conv_top", "Claude Code", { project_id: "p_Customer X", labels: {}, updated_at: 200 }),
      ...familySessions(),
      ...filedSessions(10),
    ]);
    renderSidebar();
    toggleFolder();
    fireEvent.click(screen.getByRole("button", { name: "Collapse session family" }));

    expect(folderRowIds()).toEqual(["conv_top", "conv_parent", ...filedIds(3)]);
    // The head keeps its chevron for the members it hides.
    expect(screen.getByRole("button", { name: "Expand session family" })).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("project-show-more"));
    expect(folderRowIds()).toEqual(["conv_top", "conv_parent", ...filedIds(8)]);
    fireEvent.click(screen.getByTestId("project-show-more"));
    expect(folderRowIds()).toEqual(["conv_top", "conv_parent", ...filedIds(10)]);
    expect(screen.queryByTestId("project-show-more")).toBeNull();
  });

  it("offers no Show more for a folder of five sessions", () => {
    projectsMock.push("Customer X");
    mockConversations(filedSessions(5));
    renderSidebar();
    toggleFolder();

    expect(folderRowIds()).toEqual(filedIds(5));
    expect(screen.queryByTestId("project-show-more")).toBeNull();
  });

  it("starts each expansion at five sessions", () => {
    projectsMock.push("Customer X");
    mockConversations(filedSessions(12));
    renderSidebar();
    toggleFolder();
    fireEvent.click(screen.getByTestId("project-show-more"));
    expect(folderRowIds()).toHaveLength(10);

    toggleFolder();
    toggleFolder();
    expect(folderRowIds()).toEqual(filedIds(5));
  });

  it("lists loaded sessions before fetching the folder's next server page", () => {
    projectsMock.push("Customer X");
    mockConversations(filedSessions(7));
    const fetchNextPage = vi.fn();
    projectSessionsNextPage.current["Customer X"] = fetchNextPage;
    renderSidebar();
    toggleFolder();

    fireEvent.click(screen.getByTestId("project-show-more"));
    expect(folderRowIds()).toEqual(filedIds(7));
    expect(fetchNextPage).not.toHaveBeenCalled();
    // Every loaded row is listed but the server has more, so the next click fetches.
    fireEvent.click(screen.getByTestId("project-show-more"));
    expect(fetchNextPage).toHaveBeenCalledTimes(1);
  });

  it("lists every session and auto-loads more pages when folders list all sessions", async () => {
    const observer = stubIntersectionObserver();
    onTestFinished(() => {
      vi.unstubAllGlobals();
    });
    projectsMock.push("Customer X");
    mockConversations(filedSessions(12));
    // The next server page brings three older sessions.
    const fetchNextPage = vi.fn(() => {
      projectSessionsMock.current["Customer X"] = filedSessions(15);
    });
    projectSessionsNextPage.current["Customer X"] = fetchNextPage;
    const { refresh } = renderSidebar();
    toggleFolder();
    expect(folderRowIds()).toEqual(filedIds(5));

    // Turning collapsing off applies to the open folder without a reload.
    act(() => writeProjectFolderCollapse(false));
    expect(folderRowIds()).toEqual(filedIds(12));
    expect(screen.queryByTestId("project-show-more")).toBeNull();
    // The folder's end is watched within the sidebar's own scroll container.
    const scrollContainer = screen.getByText("Customer X").closest("nav");
    expect(scrollContainer).not.toBeNull();
    expect(observer.options?.root).toBe(scrollContainer);
    // Scrolling the folder's end into view fetches its next server page.
    // Await the settled fetch so the sentinel's follow-up render stays inside act.
    await act(async () => {
      observer.callback?.([{ isIntersecting: true } as IntersectionObserverEntry], {} as never);
    });
    expect(fetchNextPage).toHaveBeenCalledTimes(1);
    refresh();
    expect(folderRowIds()).toEqual(filedIds(15));

    // Turning it back on returns the open folder to one page.
    act(() => writeProjectFolderCollapse(true));
    expect(folderRowIds()).toEqual(filedIds(5));
    expect(screen.getByTestId("project-show-more")).toBeInTheDocument();

    // Turning it off right after that page reset still lists every loaded row.
    act(() => writeProjectFolderCollapse(false));
    expect(folderRowIds()).toEqual(filedIds(15));
    expect(screen.queryByTestId("project-show-more")).toBeNull();
  });

  it("badges Show more with the state of the sessions it hides", () => {
    projectsMock.push("Customer X");
    mockConversations([
      ...filedSessions(5),
      conv("conv_awaiting", "Claude Code", {
        project_id: "p_Customer X",
        labels: {},
        updated_at: 1,
        pending_elicitations_count: 1,
      }),
    ]);
    renderSidebar();
    toggleFolder();

    expect(
      within(screen.getByTestId("project-show-more")).getByText("Needs response"),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("project-show-more"));
    const row = document.querySelector<HTMLElement>('[data-sidebar-session-id="conv_awaiting"]')!;
    expect(within(row).getByText("Needs response")).toBeInTheDocument();
    expect(screen.queryByTestId("project-show-more")).toBeNull();
  });

  it("lists the open session when it sits past the first five", () => {
    projectsMock.push("Customer X");
    mockConversations(filedSessions(12));
    localStorage.setItem(EXPANDED_PROJECT_SECTIONS_STORAGE_KEY, JSON.stringify(["Customer X"]));
    renderOnSession("conv_filed_7");

    // The expanded folder grows a whole page to list the open session.
    expect(folderRowIds()).toEqual(filedIds(10));
    expect(screen.getByTestId("project-show-more")).toBeInTheDocument();
  });

  it("lists the desktop Session chords in the open session's row menu while they work", async () => {
    vi.stubGlobal("omnigentDesktop", {
      kind: "electron",
      onDesktopCommand: () => () => {},
      setDesktopCommandState: () => {},
    });
    try {
      mockConversations([conv("conv_open", "Claude Code"), conv("conv_other", "Claude Code")]);
      renderOnSession("conv_open");
      const keycapsOf = (rowId: string) => {
        const row = screen.getByRole("link", { name: new RegExp(rowId) }).closest("li")!;
        fireEvent.pointerDown(within(row).getByRole("button", { name: "Conversation actions" }), {
          button: 0,
          ctrlKey: false,
        });
        const keycaps = (name: string) =>
          Array.from(
            screen.getByRole("menuitem", { name: new RegExp(`^${name}`) }).querySelectorAll("kbd"),
            (key) => key.textContent,
          );
        const result = { archive: keycaps("Archive"), fork: keycaps("Fork") };
        fireEvent.keyDown(document.activeElement ?? document.body, { key: "Escape" });
        return result;
      };

      // Without a session header handling them (a child or shared view), none are listed.
      expect(keycapsOf("conv_open")).toEqual({ archive: [], fork: [] });

      // The session header handles them; they act on the open session, so other rows don't claim them.
      renderHook(() => {
        useDesktopCommand("archive-session", () => {});
        useDesktopCommand("fork-session", () => {});
      });
      await act(async () => {});
      expect(keycapsOf("conv_open")).toEqual({
        archive: ["Ctrl", "⇧", "A"],
        fork: ["Ctrl", "Alt", "F"],
      });
      expect(keycapsOf("conv_other")).toEqual({ archive: [], fork: [] });
    } finally {
      resetDesktopCommandsForTests();
      vi.unstubAllGlobals();
    }
  });

  it("keeps a folder's listed rows when an older session is filed into it", async () => {
    projectsMock.push("Customer X");
    const older = conv("conv_older", "Claude Code", { updated_at: 1 });
    mockConversations([...filedSessions(6), older]);
    renderSidebar();
    toggleFolder();
    expect(folderRowIds()).toEqual(filedIds(5));

    // Filing keeps updated_at, so the moved session sorts below the folder's six.
    mockConversations([...filedSessions(6), { ...older, project_id: "p_Customer X", labels: {} }]);
    const row = screen.getByRole("link", { name: /conv_older/ }).closest("li")!;
    fireEvent.pointerDown(within(row).getByRole("button", { name: "Conversation actions" }), {
      button: 0,
      ctrlKey: false,
    });
    fireEvent.click(await screen.findByTestId("move-to-project"));
    fireEvent.click(await screen.findByRole("menuitem", { name: /Customer X/ }));
    // Re-render with the moved row, as the pointer does over the list mid-drag.
    fireEvent.mouseOver(screen.getByTestId("sidebar-conversation-list"));

    expect(folderRowIds()).toEqual(filedIds(5));
    expect(screen.queryByRole("link", { name: "conv_older" })).toBeNull();
    fireEvent.click(screen.getByTestId("project-show-more"));
    expect(folderRowIds()).toEqual([...filedIds(6), "conv_older"]);
  });

  it("numbers the sessions above a folder's Show more and continues in the next folder", () => {
    projectsMock.push("Customer X", "Customer Y");
    mockConversations([
      ...filedSessions(7),
      conv("conv_other_folder", "Claude Code", {
        project_id: "Customer Y",
        labels: {},
        updated_at: 1,
      }),
    ]);
    localStorage.setItem(
      EXPANDED_PROJECT_SECTIONS_STORAGE_KEY,
      JSON.stringify(["Customer X", "Customer Y"]),
    );
    renderOnSession("conv_filed_1");

    // Five rows show above Customer X's Show more, so the sixth number is Customer Y's row.
    fireEvent.keyDown(window, {
      code: "Digit6",
      key: "6",
      altKey: true,
      ...(isMacPlatform() ? { metaKey: true } : { ctrlKey: true }),
    });
    expect(screen.getByTestId("loc")).toHaveTextContent("/c/conv_other_folder");
  });
});

// A collapsed project bubbles up its hidden rows' marker, using the same
// SessionStateBadge a row shows. Only while collapsed.
describe("Sidebar collapsed project marker", () => {
  it.each([false, true])(
    "ignores muted unread rows with unmuted unread sibling=%s",
    (unreadSibling) => {
      projectsMock.push("Example project");
      writeProjectFolderPageSize(1);
      seedReadState([
        { id: "conv_read", viewer_last_seen: 300 },
        { id: "conv_muted", viewer_last_seen: 199 },
        { id: "conv_sibling", viewer_last_seen: unreadSibling ? 199 : 200 },
      ]);
      mockConversations([
        conv("conv_read", "Codex", {
          project_id: "p_Example project",
          labels: {},
          status: "idle",
          updated_at: 300,
        }),
        conv("conv_muted", "Codex", {
          project_id: "p_Example project",
          labels: { [MUTED_LABEL_KEY]: "1" },
          status: "idle",
          updated_at: 200,
        }),
        conv("conv_sibling", "Codex", {
          project_id: "p_Example project",
          labels: {},
          status: "idle",
          updated_at: 200,
        }),
      ]);
      renderSidebar();
      const header = screen.getByRole("button", { name: /^Example project/ });
      const marker = within(header).queryByTestId("session-state-badge");
      if (unreadSibling) expect(marker).toHaveAttribute("data-state", "unseen");
      else expect(marker).toBeNull();
      fireEvent.click(header);
      const hiddenMarker = within(screen.getByTestId("project-show-more")).queryByTestId(
        "session-state-badge",
      );
      if (unreadSibling) expect(hiddenMarker).toHaveAttribute("data-state", "unseen");
      else expect(hiddenMarker).toBeNull();
    },
  );

  it.each([false, true])(
    "shows a hidden background row's unread output until it is seen, seen=%s",
    (seen) => {
      projectsMock.push("Customer X");
      writeProjectFolderPageSize(1);
      seedReadState([
        { id: "conv_read", viewer_last_seen: 300 },
        { id: "conv_background", viewer_last_seen: seen ? 200 : 199 },
      ]);
      mockConversations([
        conv("conv_read", "Codex", {
          project_id: "p_Customer X",
          labels: {},
          status: "idle",
          updated_at: 300,
        }),
        conv("conv_background", "Claude Code", {
          project_id: "p_Customer X",
          labels: {},
          status: "idle",
          background_work_running: true,
          updated_at: 200,
        }),
      ]);
      renderSidebar();
      const expected = seen ? "running" : "unseen";
      const header = screen.getByRole("button", { name: /^Customer X/ });
      const headerMarker = within(header).getByTestId("session-state-badge");
      expect(headerMarker).toHaveAttribute("data-state", expected);
      // Background work alone never shows the busy-turn spinner.
      expect(within(headerMarker).queryByTestId("running-dot")).toBeNull();
      fireEvent.click(header);
      const hiddenMarker = within(screen.getByTestId("project-show-more")).getByTestId(
        "session-state-badge",
      );
      expect(hiddenMarker).toHaveAttribute("data-state", expected);
      expect(within(hiddenMarker).queryByTestId("running-dot")).toBeNull();
    },
  );

  it("shows a sibling's running turn over a background row's icon", () => {
    projectsMock.push("Customer X");
    seedReadState([
      { id: "conv_background", viewer_last_seen: 200 },
      { id: "conv_running", viewer_last_seen: 200 },
    ]);
    mockConversations([
      conv("conv_background", "Claude Code", {
        project_id: "p_Customer X",
        labels: {},
        status: "idle",
        background_work_running: true,
        updated_at: 200,
      }),
      conv("conv_running", "Codex", {
        project_id: "p_Customer X",
        labels: {},
        status: "running",
        updated_at: 200,
      }),
    ]);
    renderSidebar();

    const marker = within(screen.getByRole("button", { name: /^Customer X/ })).getByRole("img", {
      name: "Session running",
    });
    expect(within(marker).getByTestId("running-dot")).toBeInTheDocument();
  });

  it("surfaces an error ahead of unread messages and moves it to the expanded row", () => {
    projectsMock.push("Customer X");
    seedReadState([{ id: "conv_unread", viewer_last_seen: 199 }]);
    mockConversations([
      conv("conv_error", "Codex", {
        project_id: "p_Customer X",
        labels: { ...ERROR_LABELS },
        status: "idle",
      }),
      conv("conv_unread", "Codex", {
        project_id: "p_Customer X",
        labels: {},
        status: "idle",
        updated_at: 200,
      }),
    ]);
    renderSidebar();

    const header = screen.getByRole("button", { name: /^Customer X/ });
    expect(header).toHaveAttribute("aria-expanded", "false");
    expect(within(header).getByRole("img", { name: "Latest message is an error" })).toHaveAttribute(
      "data-state",
      "error",
    );

    fireEvent.click(header);

    expect(header).toHaveAttribute("aria-expanded", "true");
    expect(within(header).queryByTestId("session-state-badge")).toBeNull();
    const row = screen.getByRole("link", { name: "conv_error" }).closest("li")!;
    expect(
      within(row).getByRole("img", { name: "Latest message is an error" }),
    ).toBeInTheDocument();
  });

  it.each(["failed", "idle"] as const)(
    "prioritizes a running session over an unread $0 sibling",
    (status) => {
      projectsMock.push("Customer X");
      seedReadState([
        { id: "conv_other", viewer_last_seen: 199 },
        { id: "conv_running", viewer_last_seen: 199 },
      ]);
      mockConversations([
        conv("conv_other", "Codex", {
          project_id: "p_Customer X",
          labels: {},
          status,
          updated_at: 200,
        }),
        conv("conv_running", "Codex", {
          project_id: "p_Customer X",
          labels: {},
          status: "running",
          updated_at: 200,
        }),
      ]);
      renderSidebar();

      const header = screen.getByRole("button", { name: /^Customer X/ });
      expect(within(header).getByTestId("session-state-badge")).toHaveAttribute(
        "data-state",
        "running",
      );
      expect(within(header).queryByRole("img", { name: "Latest message is an error" })).toBeNull();
    },
  );

  it.each([
    { status: "streaming" as const, terminalPending: false },
    { status: "idle" as const, terminalPending: true },
  ])("prioritizes startup over a previous error for $status/$terminalPending", (startup) => {
    projectsMock.push("Customer X");
    mockConversations([
      conv("conv_error", "Codex", {
        project_id: "p_Customer X",
        labels: { ...ERROR_LABELS },
        status: "idle",
      }),
    ]);
    useChatStore.setState({ conversationId: "conv_error", ...startup });
    renderSidebar();

    const header = screen.getByRole("button", { name: /^Customer X/ });
    expect(within(header).getByTestId("session-state-badge")).toHaveAttribute(
      "data-state",
      "starting",
    );

    act(() => useChatStore.setState({ status: "idle", terminalPending: false }));
    expect(within(header).getByTestId("session-state-badge")).toHaveAttribute(
      "data-state",
      "error",
    );
  });

  it("prioritizes a pending approval over running and errored sessions", () => {
    projectsMock.push("Customer X");
    mockConversations([
      conv("conv_error", "Codex", {
        project_id: "p_Customer X",
        labels: { ...ERROR_LABELS },
        status: "idle",
      }),
      conv("conv_awaiting", "Codex", {
        project_id: "p_Customer X",
        labels: {},
        pending_elicitations_count: 2,
      }),
      conv("conv_running", "Codex", {
        project_id: "p_Customer X",
        labels: {},
        status: "running",
      }),
    ]);
    renderSidebar();

    const header = screen.getByRole("button", { name: /^Customer X/ });
    expect(within(header).getByTestId("session-state-badge")).toHaveAttribute(
      "data-state",
      "awaiting",
    );
    expect(
      within(header).getByRole("img", { name: "2 approval prompts waiting" }),
    ).toBeInTheDocument();
    expect(within(header).queryByRole("img", { name: "Latest message is an error" })).toBeNull();
  });

  it("shows the row's session-state badge on a collapsed project", () => {
    projectsMock.push("Customer X");
    mockConversations([
      conv("conv_awaiting", "Claude Code", {
        project_id: "p_Customer X",
        labels: {},
        pending_elicitations_count: 1,
      }),
    ]);
    renderSidebar();

    // Collapsed by default → the row is hidden, but its "Needs response"
    // marker surfaces on the project header.
    const header = screen.getByRole("button", { name: /^Customer X/ });
    expect(header).toHaveAttribute("aria-expanded", "false");
    expect(within(header).getByText("Needs response")).toBeInTheDocument();
  });

  it("drops the header marker once the project is expanded", () => {
    projectsMock.push("Customer X");
    mockConversations([
      conv("conv_awaiting", "Claude Code", {
        project_id: "p_Customer X",
        labels: {},
        pending_elicitations_count: 1,
      }),
    ]);
    renderSidebar();

    fireEvent.click(screen.getByRole("button", { name: /^Customer X/ }));
    const header = screen.getByRole("button", { name: /^Customer X/ });
    expect(header).toHaveAttribute("aria-expanded", "true");
    // The visible row now owns the badge; the header no longer carries it.
    expect(within(header).queryByText("Needs response")).toBeNull();
  });

  it("shows no header marker when no filed row has one", () => {
    projectsMock.push("Customer X");
    mockConversations([
      conv("conv_plain", "Claude Code", { project_id: "p_Customer X", labels: {} }),
    ]);
    renderSidebar();

    const header = screen.getByRole("button", { name: /^Customer X/ });
    expect(within(header).queryByText("Needs response")).toBeNull();
  });

  // A dot/spinner marker on a collapsed project must sit in the same size-6
  // centered slot as a row's badge (pulled to the right-1 edge, offsetting the
  // folder button's px-2), so the dots line up vertically down the sidebar
  // instead of the folder dot drifting right of the rows above it.
  it("aligns a collapsed-project dot marker with the row badge slot", () => {
    projectsMock.push("Customer X");
    mockConversations([
      conv("conv_running", "Claude Code", {
        project_id: "p_Customer X",
        labels: {},
        status: "running",
      }),
    ]);
    renderSidebar();

    const slot = screen.getByTestId("session-state-badge").parentElement!;
    // Fixed centered box so the dot centers on the same vertical line as the
    // rows' dots.
    expect(slot).toHaveClass("w-6", "justify-center");
    // Visible touch controls get their own column beside the marker.
    expect(slot).toHaveClass("mr-7", "md:-mr-1");
    expect(slot).toHaveClass(
      "md:group-hover/section:opacity-0",
      "md:group-has-[[data-state=open]]/header:opacity-0",
      "md:group-has-[[data-header-controls]:focus-within]/header:opacity-0",
    );
  });

  // The "awaiting" pill is wider than the dot markers; constraining it to the
  // size-6 box would clip its "Needs response" label, so it keeps its natural
  // width.
  it("does not constrain the collapsed-project awaiting pill to the dot slot", () => {
    projectsMock.push("Customer X");
    mockConversations([
      conv("conv_awaiting", "Claude Code", {
        project_id: "p_Customer X",
        labels: {},
        pending_elicitations_count: 1,
      }),
    ]);
    renderSidebar();

    const slot = screen.getByTestId("session-state-badge").parentElement!;
    expect(slot).not.toHaveClass("w-6");
  });
});

// Every section is expanded by default, but a collapse the user makes
// persists across reloads.
describe("Sidebar default section collapse", () => {
  it("expands Pinned and Sessions by default when there is no stored preference", () => {
    seedPins(["conv_pin"]);
    mockConversations([conv("conv_pin", "Claude Code"), conv("conv_recent", "Claude Code")]);
    renderSidebar();

    expect(screen.getByRole("button", { name: /Pinned/ })).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByRole("button", { name: /Sessions/ })).toHaveAttribute(
      "aria-expanded",
      "true",
    );
  });

  it("honors a persisted collapse of the Sessions list across remount", () => {
    // "Chats" is the persisted collapse key (kept stable across the label
    // rename); the header it collapses now reads "Sessions".
    localStorage.setItem("omnigent:collapsed-sidebar-sections", JSON.stringify(["Chats"]));
    mockConversations([conv("conv_recent", "Claude Code")]);
    renderSidebar();

    expect(screen.getByRole("button", { name: /Sessions/ })).toHaveAttribute(
      "aria-expanded",
      "false",
    );
    expect(screen.queryByText("conv_recent")).toBeNull();
  });
});

// Pinning a session while the Pinned section is collapsed auto-expands it, so
// the just-pinned chat can't silently hide inside the collapsed group.
describe("Sidebar auto-expand Pinned on pin", () => {
  it("expands a collapsed Pinned section when a session is newly pinned", () => {
    localStorage.setItem("omnigent:collapsed-sidebar-sections", JSON.stringify(["Pinned"]));
    // Start with one already-pinned session (so the Pinned section renders) and
    // one unpinned session to pin.
    seedPins(["conv_pinned"]);
    mockConversations([conv("conv_pinned", "Claude Code"), conv("conv_plain", "Claude Code")]);
    // A stable tree so the rerender keeps the same Sidebar instance — the
    // auto-expand effect compares against the PREVIOUS pinned set, which only
    // works if the component (and its ref) survive the pinned-set change.
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const tree = () => (
      <QueryClientProvider client={qc}>
        <SidebarDataProvider>
          <TooltipProvider>
            <MemoryRouter initialEntries={["/"]}>
              <Sidebar open onClose={vi.fn()} />
            </MemoryRouter>
          </TooltipProvider>
        </SidebarDataProvider>
      </QueryClientProvider>
    );
    const { rerender } = render(tree());

    // Collapsed to start: the header reports collapsed and the pinned row hides.
    expect(screen.getByRole("button", { name: /Pinned/ })).toHaveAttribute(
      "aria-expanded",
      "false",
    );

    // A new session becomes pinned server-side (as if the toggle landed and the
    // pinned query refetched); re-render the same tree so the effect sees the
    // transition and auto-expands.
    seedPins(["conv_pinned", "conv_plain"]);
    rerender(tree());

    // The Pinned section auto-expands so the freshly-pinned session is visible,
    // and the expansion is persisted (dropped from the collapsed list).
    expect(screen.getByRole("button", { name: /Pinned/ })).toHaveAttribute("aria-expanded", "true");
    expect(JSON.parse(localStorage.getItem("omnigent:collapsed-sidebar-sections")!)).not.toContain(
      "Pinned",
    );
  });
});

// The quick-pin affordance is hover-revealed on every row — including pinned
// ones. A pinned row no longer keeps a persistent pin marker (the "Pinned"
// section header already conveys the state); on hover it reveals the UNPIN
// control.
describe("Sidebar pin marker visibility", () => {
  it("hover-reveals an unpin control on a pinned row (no persistent marker)", () => {
    mockConversations([conv("conv_pin", "Claude Code")]);
    seedPins(["conv_pin"]);
    renderSidebar();

    const pinned = screen.getByText("Pinned").closest("section")!;
    const pinButton = within(pinned).getByTestId("quick-pin-conversation");
    // Hover-gated like every other row (no persistent opacity-100 marker), and
    // the control unpins.
    expect(pinButton.className).toContain("md:opacity-0");
    expect(pinButton).toHaveAttribute("aria-label", "Unpin conversation");
  });

  it("hides the pin affordance until hover on an unpinned row", () => {
    mockConversations([conv("conv_plain", "Claude Code")]);
    renderSidebar();

    const pinButton = screen.getByTestId("quick-pin-conversation");
    // Unpinned: hover-gated reveal (opacity-0 until group-hover).
    expect(pinButton.className).toContain("md:opacity-0");
  });
});

// The kebab menu's "Change project" item opens the project picker; selecting a
// project fires useMoveToProject with the row id and chosen project name.
describe("Sidebar move-to-project action", () => {
  it("moves a session into a project selected from the picker", async () => {
    projectsMock.push("Sprint 42");
    mockConversations([conv("conv_move", "Claude Code")]);
    renderSidebar();

    // Open the row's kebab menu (Radix opens on pointerdown, not click), then
    // open the "Change project" submenu flyout.
    const row = screen.getByRole("link", { name: /conv_move/ }).closest("li")!;
    fireEvent.pointerDown(within(row).getByRole("button", { name: "Conversation actions" }), {
      button: 0,
      ctrlKey: false,
    });
    fireEvent.click(await screen.findByTestId("move-to-project"));

    // projects render as menu items inside the submenu; picking one fires the
    // mutation with id + project.
    fireEvent.click(await screen.findByRole("menuitem", { name: /Sprint 42/ }));
    expect(moveToProjectSpy).toHaveBeenCalledWith({ id: "conv_move", project: "Sprint 42" });
  });

  it("removes a session from its project immediately, with no confirmation", async () => {
    // A first-class project persists when emptied, so removing a session never
    // deletes anything — it just unfiles, even if it's the last member. No
    // last-session check, no confirmation dialog.
    projectsMock.push("Sprint 42");
    mockConversations([
      conv("conv_filed", "Claude Code", { project_id: "p_Sprint 42", labels: {} }),
    ]);
    renderSidebar();

    // Expand the project folder, open the filed row's kebab → project submenu.
    fireEvent.click(screen.getByRole("button", { name: "Sprint 42" }));
    const row = screen.getByRole("link", { name: /conv_filed/ }).closest("li")!;
    fireEvent.pointerDown(within(row).getByRole("button", { name: "Conversation actions" }), {
      button: 0,
      ctrlKey: false,
    });
    fireEvent.click(await screen.findByTestId("move-to-project"));

    // "Remove from <project>" unfiles immediately (project: "") — no dialog.
    fireEvent.click(await screen.findByRole("menuitem", { name: /Remove from Sprint 42/ }));
    await waitFor(() =>
      expect(moveToProjectSpy).toHaveBeenCalledWith({ id: "conv_filed", project: "" }),
    );
    expect(screen.queryByText(/the project will be removed as well/i)).toBeNull();
  });
});

describe("Sidebar mobile overlay background", () => {
  it("uses shared glass with an overridable background for the mobile overlay", () => {
    const mediaQuery = window.matchMedia("(max-width: 1180.98px)");
    const matchMedia = vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
      ...mediaQuery,
      media: query,
      matches: query === "(max-width: 1180.98px)",
    }));
    try {
      mockConversations(THREE_TYPE_CONVERSATIONS);
      renderSidebar();

      const aside = screen.getByRole("complementary", { name: "Conversations" });
      const surface = aside.querySelector<HTMLElement>(".omni-glass-surface")!;
      expect(surface).not.toBeNull();
      expect(surface.style.background).toBe("var(--omni-glass-background, hsl(0 0% 100% / 0%))");
      expect(surface.style.backdropFilter).toContain("32px");
    } finally {
      matchMedia.mockRestore();
    }
  });
});

// When the active conversation changes (e.g. a freshly created session the
// app navigates to via /c/:id), its sidebar row scrolls into view so it isn't
// stranded below the fold. We center it with a smooth animation. jsdom doesn't
// implement scrollIntoView, so it's spied on.
describe("Sidebar active-row auto-scroll", () => {
  function renderAtRoute(initialEntry: string) {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    return render(
      <QueryClientProvider client={qc}>
        <SidebarDataProvider>
          <TooltipProvider>
            <MemoryRouter initialEntries={[initialEntry]}>
              <Routes>
                <Route path="/" element={<Sidebar open onClose={vi.fn()} />} />
                <Route path="/c/:conversationId" element={<Sidebar open onClose={vi.fn()} />} />
              </Routes>
            </MemoryRouter>
          </TooltipProvider>
        </SidebarDataProvider>
      </QueryClientProvider>,
    );
  }

  it("scrolls an offscreen active session's row to center with a smooth animation", () => {
    const scrollIntoView = vi.fn();
    vi.spyOn(Element.prototype, "scrollIntoView").mockImplementation(scrollIntoView);
    // jsdom has no layout: place every element below the viewport so the active row is offscreen.
    vi.spyOn(Element.prototype, "getBoundingClientRect").mockReturnValue(
      new DOMRect(0, 2000, 300, 40),
    );

    mockConversations([conv("conv_top", "Claude Code"), conv("conv_active", "Claude Code")]);
    renderAtRoute("/c/conv_active");

    // The active row owns the only scrollIntoView call, centered + smooth.
    expect(scrollIntoView).toHaveBeenCalledTimes(1);
    expect(scrollIntoView).toHaveBeenCalledWith({ behavior: "smooth", block: "center" });

    vi.restoreAllMocks();
  });

  it("leaves the list alone when the active session's row is already fully visible", () => {
    const scrollIntoView = vi.fn();
    vi.spyOn(Element.prototype, "scrollIntoView").mockImplementation(scrollIntoView);
    vi.spyOn(Element.prototype, "getBoundingClientRect").mockReturnValue(
      new DOMRect(0, 100, 300, 40),
    );

    mockConversations([conv("conv_top", "Claude Code"), conv("conv_active", "Claude Code")]);
    renderAtRoute("/c/conv_active");

    expect(scrollIntoView).not.toHaveBeenCalled();

    vi.restoreAllMocks();
  });

  it("hides the draft indicator for the active conversation", () => {
    vi.spyOn(Element.prototype, "scrollIntoView").mockImplementation(() => {});
    mockConversations([conv("conv_active", "Claude Code", { title: "Active draft" })]);
    setSessionDraft("conv_active", { text: "visible in the open composer", files: [] });

    renderAtRoute("/c/conv_active");

    const row = screen.getByText("Active draft").closest("li")!;
    expect(within(row).queryByTestId("conversation-draft-indicator")).toBeNull();
    vi.restoreAllMocks();
  });

  it.each([false, true])("hides the active row's Mark as unread only when muted=%s", (muted) => {
    seedReadState([{ id: "conv_active", viewer_last_seen: 199 }]);
    mockConversations([
      conv("conv_active", "Codex", {
        status: "idle",
        updated_at: 200,
        labels: muted ? { [MUTED_LABEL_KEY]: "1" } : {},
      }),
    ]);
    renderAtRoute("/c/conv_active");
    const row = screen.getByRole("link", { name: "conv_active" }).closest("li")!;
    fireEvent.pointerDown(within(row).getByTestId("conversation-actions"), { button: 0 });
    if (muted) expect(screen.queryByTestId("mark-unread-conversation")).toBeNull();
    else expect(screen.getByTestId("mark-unread-conversation")).toBeInTheDocument();
    expect(screen.queryByTestId("mark-read-conversation")).toBeNull();
  });

  it("keeps the Inbox badge empty when the open session is marked unread", () => {
    vi.spyOn(Element.prototype, "scrollIntoView").mockImplementation(() => {});
    seedReadState([{ id: "conv_active", viewer_last_seen: 199 }]);
    mockConversations([conv("conv_active", "Codex", { status: "idle", updated_at: 200 })]);

    renderAtRoute("/c/conv_active");

    const inbox = screen.getByTestId("inbox-button");
    const row = screen.getByRole("link", { name: "conv_active" }).closest("li")!;
    act(() => markConversationUnread("conv_active", 200));
    expect(within(row).getByRole("img", { name: "New messages" })).toBeInTheDocument();
    expect(within(inbox).queryByLabelText(/inbox items? waiting/)).toBeNull();
    vi.restoreAllMocks();
  });

  it("does not scroll any row when no conversation is active", () => {
    const scrollIntoView = vi.fn();
    vi.spyOn(Element.prototype, "scrollIntoView").mockImplementation(scrollIntoView);

    mockConversations([conv("conv_a", "Claude Code"), conv("conv_b", "Claude Code")]);
    // Landing route "/" has no :conversationId — nothing is active, so no row
    // should yank the list around on mount.
    renderAtRoute("/");

    expect(scrollIntoView).not.toHaveBeenCalled();

    vi.restoreAllMocks();
  });
});

describe("Sidebar open/close motion", () => {
  it("animates opening and closing, but not a drag on the resize edge", () => {
    mockConversations(THREE_TYPE_CONVERSATIONS);
    const { container } = renderSidebar(true);
    const aside = container.querySelector("aside.conversations-sidebar")!;
    // index.css keeps this 200 ms transition even under reduced motion.
    expect(aside).toHaveAttribute("data-sidebar-motion");
    expect(aside).toHaveClass("md:transition-[width,opacity]");

    const edge = screen.getByRole("separator", { name: "Resize sidebar" });
    fireEvent.pointerDown(edge, { pointerId: 1, button: 0 });
    expect(aside).not.toHaveAttribute("data-sidebar-motion");
    expect(aside).not.toHaveClass("md:transition-[width,opacity]");
    fireEvent.pointerUp(edge, { pointerId: 1, button: 0 });
    expect(aside).toHaveAttribute("data-sidebar-motion");
  });
});

describe("Sidebar docked resize gutter", () => {
  it("ends a drag when the sidebar closes under it, and drags again once reopened", () => {
    const mediaQuery = window.matchMedia("(max-width: 1180.98px)");
    const matchMedia = vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
      ...mediaQuery,
      media: query,
      matches: query.includes("min-width: 600px") || query === "(max-width: 1180.98px)",
    }));
    try {
      mockConversations(THREE_TYPE_CONVERSATIONS);
      const view = renderSidebar(true);
      fireEvent.pointerDown(screen.getByTestId("sidebar-resize-gutter"), {
        pointerId: 1,
        button: 0,
      });
      expect(document.body.style.userSelect).toBe("none");

      // Closed mid-drag (the shell's shortcut), the gutter unmounts with the pointer still down.
      view.setOpen(false);
      expect(screen.queryByTestId("sidebar-resize-gutter")).not.toBeInTheDocument();
      fireEvent.pointerUp(document, { pointerId: 1, button: 0 });
      expect(document.body.style.userSelect).toBe("");
      expect(document.body.style.cursor).toBe("");

      view.setOpen(true);
      const gutter = screen.getByTestId("sidebar-resize-gutter");
      fireEvent.pointerDown(gutter, { pointerId: 2, button: 0 });
      fireEvent.pointerMove(document, { pointerId: 2, buttons: 1, clientX: 400 });
      expect(gutter).toHaveStyle({ left: "400px" });
      fireEvent.pointerUp(document, { pointerId: 2, button: 0 });
      expect(document.body.style.userSelect).toBe("");
    } finally {
      matchMedia.mockRestore();
    }
  });
});

describe("Sidebar resize edge", () => {
  it("draws a bar on its edge", () => {
    mockConversations(THREE_TYPE_CONVERSATIONS);
    renderSidebar(true);
    const edge = screen.getByRole("separator", { name: "Resize sidebar" });
    expect(edge).toHaveClass("cursor-col-resize", "w-1", "hover:bg-primary/30");
  });
});

describe("Sidebar collapsed marker", () => {
  // The dark-mode glass rule in index.css keys its border/blur on
  // :not([data-collapsed]) — NOT on aria-hidden, which Radix also toggles
  // on the open sidebar while a modal menu is up (that coupling made every
  // row reflow 2px wider when the session kebab menu opened). The panel
  // must set data-collapsed exactly when closed; index.css.test.ts pins
  // the selector side of this contract.
  it("sets data-collapsed only while closed", () => {
    mockConversations(THREE_TYPE_CONVERSATIONS);
    // Closed panels are aria-hidden, which strips their accessible name —
    // the role+name query can't reach them, so select by class instead.
    const { container } = renderSidebar(false);
    const aside = container.querySelector("aside.conversations-sidebar")!;
    // Closed: marked collapsed so the glass rule skips the w-0 strip.
    expect(aside).toHaveAttribute("data-collapsed");
    cleanup();

    mockConversations(THREE_TYPE_CONVERSATIONS);
    renderSidebar(true);
    const openAside = screen.getByRole("complementary", { name: "Conversations" });
    // Open: the attribute must be ABSENT — rendering it as "false" would
    // still match [data-collapsed] and strip the glass border while open.
    expect(openAside).not.toHaveAttribute("data-collapsed");
  });
});

it("caps Shared display independently of Mine while revealing cached rows", async () => {
  isServerLocalMock.mockReturnValue(false);
  const owned = Array.from({ length: 4 }, (_, i) => conv(`owned-${i}`, "agent"));
  const shared = Array.from({ length: 7 }, (_, i) =>
    conv(`shared-${i}`, "agent", {
      owner: "other@example.com",
      permission_level: 1,
      updated_at: 100 - i,
    }),
  );
  mockConversations([...owned, ...shared]);
  renderSidebar(true, "/", undefined, undefined, [], vi.fn(), {
    ...sidebarConfig,
    sharedDisplayPageSize: 3,
  });
  selectSessionFilter("mine");
  expect(screen.getByText("owned-3", { exact: true })).toBeInTheDocument();
  expect(
    within(screen.getByTestId("sidebar-conversation-list")).getAllByText(/^owned-/),
  ).toHaveLength(owned.length);
  showSharedTab();
  expect(screen.getByText("shared-2", { exact: true })).toBeInTheDocument();
  expect(screen.queryByText("shared-3", { exact: true })).toBeNull();
  fireEvent.click(
    within(screen.getByTestId("sidebar-conversation-list")).getByRole("button", {
      name: "Load more",
    }),
  );
  await waitFor(() => expect(screen.getByText("shared-5", { exact: true })).toBeInTheDocument());
  expect(screen.queryByText("shared-6", { exact: true })).toBeNull();
  selectSessionFilter("mine");
  expect(screen.getByText("owned-3", { exact: true })).toBeInTheDocument();
  expect(
    within(screen.getByTestId("sidebar-conversation-list")).getAllByText(/^owned-/),
  ).toHaveLength(owned.length);
  showSharedTab();
  expect(screen.queryByText("shared-3", { exact: true })).toBeNull();
});

/** Render the sidebar with the sidebar_grouping_ui release flag on. */
function renderGroupingSidebar(config?: SidebarConfig) {
  return renderSidebar(
    true,
    "/",
    undefined,
    {
      ...FALLBACK_SERVER_INFO,
      features: { ...FALLBACK_SERVER_INFO.features, sidebar_grouping_ui: true },
    },
    [],
    vi.fn(),
    config,
  );
}

describe("session tooltip project detail", () => {
  const filedSession = (id = "conv_filed", partial: Partial<Conversation> = {}) =>
    conv(id, "Codex", {
      labels: { omni_project: "Alpha" },
      ...partial,
    });

  const openTooltip = async (id: string) => {
    fireEvent.pointerMove(screen.getByRole("link", { name: id }), { pointerType: "mouse" });
    return screen.findByTestId("session-tooltip-content");
  };

  it("shows a pinned project's first-class name and emoji in the shared tooltip", async () => {
    projectRowsRef.current = [{ id: "p_alpha", name: "Alpha", icon: "🚀" }];
    usePullRequestInfoMock.mockReturnValue({
      data: {
        object: "session.github.info",
        available: true,
        branch: "main",
        repo: { name_with_owner: "example/omnigent" },
        pr: { number: 42, state: "OPEN", is_draft: false },
      },
    });
    mockConversations([
      filedSession("conv_pinned", {
        project_id: "p_alpha",
        workspace: "/Users/me/Alpha",
        owner: "owner@example.com",
        git_branch: "feature/tooltip",
      }),
    ]);
    seedPins(["conv_pinned"]);
    renderGroupingSidebar();

    const tooltip = await openTooltip("conv_pinned");
    expect(within(tooltip).getByTestId("session-tooltip-project")).toHaveTextContent("Alpha");
    expect(within(tooltip).getByTestId("project-icon")).toHaveTextContent("🚀");
    const detailRows = within(tooltip).getByTestId("session-tooltip-project").parentElement!;
    expect(Array.from(detailRows.children).map((row) => row.getAttribute("data-testid"))).toEqual([
      "session-tooltip-owner",
      "session-tooltip-project",
      "session-tooltip-repo",
      "session-tooltip-pr",
      "session-tooltip-branch",
    ]);
    expect(screen.queryByTestId("pinned-project-flyout")).toBeNull();
  });

  it("keeps the pinned project flyout when grouping is disabled", async () => {
    projectsMock.push("Alpha");
    mockConversations([filedSession("conv_pinned"), filedSession("conv_filed")]);
    seedPins(["conv_pinned"]);
    renderSidebar();
    fireEvent.focus(screen.getByRole("link", { name: "conv_pinned" }));
    expect(await screen.findByTestId("pinned-project-flyout")).toBeInTheDocument();
    expect(screen.queryByTestId("session-tooltip-content")).toBeNull();
  });

  it("keeps the legacy tooltip free of a Project row when grouping is disabled", async () => {
    projectsMock.push("Alpha");
    mockConversations([filedSession("conv_filed")]);
    renderSidebar();
    fireEvent.click(screen.getByRole("button", { name: /^Alpha/ }));
    const legacyTooltip = await openTooltip("conv_filed");
    expect(within(legacyTooltip).queryByTestId("session-tooltip-project")).toBeNull();
  });

  it("shows a pinned project's Project row in the shared tooltip during selection", async () => {
    projectRowsRef.current = [{ id: "p_alpha", name: "Alpha", icon: "🚀" }];
    mockConversations([
      filedSession("conv_pinned", {
        project_id: "p_alpha",
        workspace: "/Users/me/Alpha",
      }),
    ]);
    seedPins(["conv_pinned"]);
    renderGroupingSidebar();

    fireEvent.click(screen.getByRole("button", { name: "Select sessions" }));
    const row = screen.getByRole("link", { name: "conv_pinned" });
    fireEvent.pointerMove(row, { pointerType: "mouse" });

    const tooltip = await screen.findByTestId("session-tooltip-content");
    expect(within(tooltip).getByTestId("session-tooltip-project")).toHaveTextContent("Alpha");
    expect(screen.queryByTestId("pinned-project-flyout")).toBeNull();
  });

  it.each(["status", "updated"] as const)(
    "shows the project for a filed session in the %s grouping",
    async (grouping) => {
      localStorage.setItem("omnigent:sidebar-view", JSON.stringify({ grouping }));
      mockConversations([filedSession()]);
      renderGroupingSidebar();

      const tooltip = await openTooltip("conv_filed");
      expect(within(tooltip).getByTestId("session-tooltip-project")).toHaveTextContent(
        "ProjectAlpha",
      );

      cleanup();
      mockConversations([conv("conv_unfiled", "Codex")]);
      renderGroupingSidebar();
      const unfiledTooltip = await openTooltip("conv_unfiled");
      expect(within(unfiledTooltip).queryByTestId("session-tooltip-project")).toBeNull();
    },
  );

  it("shows the project in Shared and hides it inside its own folder", async () => {
    projectRowsRef.current = [{ id: "p_alpha", name: "Alpha" }];
    mockConversations([
      filedSession("conv_shared", {
        project_id: "p_alpha",
        owner: "other@example.com",
      }),
    ]);
    renderGroupingSidebar();
    selectSessionFilter("all");

    const sharedTooltip = await openTooltip("conv_shared");
    expect(within(sharedTooltip).getByTestId("session-tooltip-project")).toHaveTextContent(
      "ProjectAlpha",
    );
    cleanup();

    projectsMock.push("Alpha");
    mockConversations([filedSession()]);
    renderGroupingSidebar();
    fireEvent.click(screen.getByRole("button", { name: /^Alpha/ }));

    const projectTooltip = await openTooltip("conv_filed");
    expect(within(projectTooltip).queryByTestId("session-tooltip-project")).toBeNull();
  });
});

describe("Sidebar view options", () => {
  function openViewSubmenu(testId: string) {
    fireEvent.pointerDown(screen.getByTestId("session-filter"), {
      button: 0,
      ctrlKey: false,
      pointerType: "mouse",
    });
    fireEvent.keyDown(screen.getByTestId(testId), { key: "ArrowRight" });
  }

  const GROUP_TITLES = new Set([
    "Needs attention",
    "Unread",
    "Working",
    "Draft",
    "Done",
    "Created today",
    "Created yesterday",
    "Created in the last 7 days",
    "Created in the last 30 days",
    "Created earlier",
    "Updated today",
    "Updated yesterday",
    "Updated in the last 7 days",
    "Updated in the last 30 days",
    "Updated earlier",
    "Yesterday",
    "In the last 7 days",
    "In the last 30 days",
    "Earlier",
    "acp:private",
    "Claude Code",
    "Claude SDK",
    "Codex",
    "Unknown harness",
  ]);
  const groupHeaders = () =>
    screen
      .getAllByRole("button", { expanded: true })
      .map((button) => button.textContent ?? "")
      .filter((title) => GROUP_TITLES.has(title));
  const groupSection = (title: string) => screen.getByText(title).closest("section")!;

  it("keeps muted unread sessions out of the Unread status group", () => {
    localStorage.setItem("omnigent:sidebar-view", JSON.stringify({ grouping: "status" }));
    const mutedLabels = { [MUTED_LABEL_KEY]: "1" };
    const rows = [
      conv("muted_idle", "Codex", { status: "idle", updated_at: 200, labels: mutedLabels }),
      conv("ordinary_unread", "Codex", { status: "idle", updated_at: 200 }),
      conv("muted_running", "Codex", { status: "running", labels: mutedLabels }),
      conv("muted_approval", "Codex", { pending_elicitations_count: 1, labels: mutedLabels }),
    ];
    seedReadState(rows.map((row) => ({ id: row.id, viewer_last_seen: 199 })));
    mockConversations(rows);
    renderGroupingSidebar();
    expect(within(groupSection("Done")).getByText("muted_idle")).toBeInTheDocument();
    expect(within(groupSection("Unread")).getByText("ordinary_unread")).toBeInTheDocument();
    expect(within(groupSection("Working")).getByText("muted_running")).toBeInTheDocument();
    expect(within(groupSection("Needs attention")).getByText("muted_approval")).toBeInTheDocument();
    // Active status outranks the muted bell.
    for (const id of ["muted_running", "muted_approval"]) {
      const row = screen.getByText(id).closest("li")!;
      expect(within(row).getByTestId("session-state-badge")).toBeInTheDocument();
      expect(within(row).queryByTestId("conversation-muted-icon")).toBeNull();
    }
  });

  it("restores Status grouping from a saved selection and offers it in the menu", () => {
    localStorage.setItem("omnigent:sidebar-view", JSON.stringify({ grouping: "status" }));
    projectsMock.push("Customer X");
    mockConversations([
      conv("conv_running", "Codex", { status: "running" }),
      conv("conv_idle", "Codex", { status: "idle" }),
      conv("conv_parent", "Codex", {
        status: "idle",
        updated_at: 30,
        family: { id: "family", representative_id: "conv_parent", pinned: false },
      }),
      conv("conv_peer", "Codex", {
        status: "failed",
        updated_at: 1,
        family: { id: "family", representative_id: "conv_parent", pinned: false },
      }),
    ]);
    renderGroupingSidebar();
    expect(screen.queryByText("Projects")).toBeNull();
    expect(screen.queryByRole("button", { name: "Sessions" })).toBeNull();
    expect(groupHeaders()).toEqual(["Needs attention", "Working", "Done"]);
    expect(within(groupSection("Needs attention")).getByText("conv_parent")).toBeInTheDocument();
    expect(within(groupSection("Needs attention")).getByText("conv_peer")).toBeInTheDocument();

    openViewSubmenu("session-grouping-menu");
    expect(screen.getByRole("menuitemradio", { name: "Status" })).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(screen.getByRole("menuitemradio", { name: "Created" })).toBeInTheDocument();
    expect(screen.getByRole("menuitemradio", { name: "Updated" })).toBeInTheDocument();
    expect(screen.getByRole("menuitemradio", { name: "Harness" })).toBeInTheDocument();
  });

  it.each(["created", "updated"])(
    "groups by harness across agents, projects and sharing with %s ordering",
    (ordering) => {
      localStorage.setItem(
        "omnigent:sidebar-view",
        JSON.stringify({ grouping: "harness", ordering }),
      );
      projectsMock.push("Customer X");
      seedPins(["conv_pinned"]);
      mockConversations([
        conv("conv_project_native", "project_builder", {
          harness: "codex-native",
          created_at: 1,
          updated_at: 300,
          project_id: "p_Customer X",
          labels: {},
        }),
        conv("conv_shared_sdk", "shared_reviewer", {
          harness: "codex",
          created_at: 3,
          updated_at: 100,
          owner: "other@example.com",
        }),
        conv("conv_custom_sdk", "custom_builder", {
          harness: "codex",
          created_at: 2,
          updated_at: 200,
        }),
        conv("conv_wrapper", "custom_name", {
          labels: { "omnigent.wrapper": "claude-code-native-ui" },
        }),
        conv("conv_claude_sdk", "custom_claude", { harness: "claude-sdk" }),
        conv("conv_raw", "custom_acp", { harness: "acp:private" }),
        conv("conv_unknown", "named_without_harness"),
        conv("conv_pinned", "pinned_agent", { harness: "pi-native" }),
      ]);
      renderGroupingSidebar();
      selectSessionFilter("all");
      expect(groupHeaders()).toEqual([
        "acp:private",
        "Claude Code",
        "Claude SDK",
        "Codex",
        "Unknown harness",
      ]);
      expect(
        within(groupSection("Codex"))
          .getAllByRole("link", { name: /^conv_/ })
          .map((link) => link.textContent),
      ).toEqual(
        ordering === "created"
          ? ["conv_shared_sdk", "conv_custom_sdk", "conv_project_native"]
          : ["conv_project_native", "conv_custom_sdk", "conv_shared_sdk"],
      );
      for (const [title, id] of [
        ["Claude Code", "conv_wrapper"],
        ["Claude SDK", "conv_claude_sdk"],
        ["acp:private", "conv_raw"],
        ["Unknown harness", "conv_unknown"],
        ["Pinned", "conv_pinned"],
      ]) {
        expect(within(groupSection(title!)).getByText(id!)).toBeInTheDocument();
      }
      expect(screen.queryByRole("button", { name: "Projects" })).toBeNull();
      expect(screen.queryByRole("button", { name: "Shared with me" })).toBeNull();
      expect(screen.queryByRole("button", { name: "Pi" })).toBeNull();
    },
  );

  it.each(["empty", "loading", "error"])("keeps Working visible while %s", (state) => {
    localStorage.setItem("omnigent:sidebar-view", JSON.stringify({ grouping: "status" }));
    mockConversations([]);
    const original = useConvMock.getMockImplementation()!;
    useConvMock.mockImplementation(
      (...args) =>
        ({
          ...original(...args),
          isLoading: state === "loading",
          isError: state === "error",
          error: state === "error" ? new Error("unavailable") : null,
        }) as ReturnType<typeof useConversations>,
    );
    renderGroupingSidebar();
    expect(groupHeaders()).toEqual(["Working"]);
    const working = within(groupSection("Working"));
    if (state === "empty") {
      expect(working.getByText("No sessions")).toHaveClass("text-muted-foreground");
    } else {
      expect(working.queryByText("No sessions")).toBeNull();
      expect(working.getByRole("status")).toHaveTextContent(
        state === "loading" ? "Loading…" : "Failed to load: unavailable",
      );
    }
    expect(working.getByTestId("session-filter")).toBeInTheDocument();
    expect(working.getByTestId("sessions-new-session")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Working" }));
    expect(working.queryByText("No sessions")).toBeNull();
  });

  it.each([
    { status: "streaming" as const, terminalPending: false },
    { status: "idle" as const, terminalPending: true },
  ])("holds startup for grouping while row status stays live: %j", (startup) => {
    vi.useFakeTimers();
    try {
      localStorage.setItem("omnigent:sidebar-view", JSON.stringify({ grouping: "status" }));
      mockConversations([conv("conv_new", "Codex", { status: "idle" })]);
      renderGroupingSidebar();
      expect(groupHeaders()).toEqual(["Working", "Done"]);
      act(() => useChatStore.setState({ conversationId: "conv_new", ...startup }));
      expect(within(groupSection("Working")).getByText("conv_new")).toBeInTheDocument();
      expect(screen.getByTestId("session-state-badge")).toHaveAttribute("data-state", "starting");
      act(() => useChatStore.setState({ status: "idle", terminalPending: false }));
      expect(useChatStore.getState().status).toBe("idle");
      expect(screen.queryByTestId("session-state-badge")).toBeNull();
      act(() => vi.advanceTimersByTime(9_999));
      expect(within(groupSection("Working")).getByText("conv_new")).toBeInTheDocument();
      act(() => vi.advanceTimersByTime(1));
      expect(within(groupSection("Done")).getByText("conv_new")).toBeInTheDocument();
      expect(within(groupSection("Working")).getByText("No sessions")).toBeInTheDocument();
    } finally {
      cleanup();
      vi.useRealTimers();
    }
  });

  it("updates read and draft groups live while preserving the hover hold", () => {
    localStorage.setItem("omnigent:sidebar-view", JSON.stringify({ grouping: "status" }));
    seedReadState([{ id: "conv_idle", viewer_last_seen: 100 }]);
    mockConversations([conv("conv_idle", "Codex", { status: "idle", updated_at: 200 })]);
    renderGroupingSidebar();
    expect(groupHeaders()).toEqual(["Unread", "Working"]);
    act(() => markConversationRead("conv_idle", 200));
    expect(groupHeaders()).toEqual(["Working", "Done"]);
    const list = screen.getByTestId("sidebar-conversation-list");
    fireEvent.mouseOver(list);
    act(() => setSessionDraft("conv_idle", { text: "half-typed", files: [] }));
    expect(groupHeaders()).toEqual(["Working", "Done"]);
    fireEvent.mouseLeave(list);
    expect(groupHeaders()).toEqual(["Working", "Draft"]);
  });

  it.each(["status", "updated"])("folds shared sessions into %s groups", (grouping) => {
    localStorage.setItem("omnigent:sidebar-view", JSON.stringify({ grouping }));
    mockConversations([
      conv("conv_mine", "Claude Code", { status: "running", updated_at: Date.now() / 1000 }),
      conv("conv_shared", "Claude Code", {
        status: "idle",
        owner: "other@example.com",
        updated_at: 0,
      }),
    ]);
    renderGroupingSidebar();
    selectSessionFilter("all");

    expect(screen.queryByRole("button", { name: "Shared with me" })).toBeNull();
    const titles = grouping === "status" ? ["Working", "Done"] : ["Updated today", "Earlier"];
    expect(groupHeaders()).toEqual(titles);
    expect(within(groupSection(titles[1])).getByText("conv_shared")).toBeInTheDocument();
    // The first group carries every list control: filter, Select and New session.
    const firstGroup = groupSection(titles[0]);
    expect(within(firstGroup).getByTestId("session-filter")).toBeTruthy();
    expect(within(firstGroup).getByTestId("toggle-selection-mode")).toBeTruthy();
    expect(within(firstGroup).getByTestId("sessions-new-session")).toBeTruthy();
  });

  it.each(["updated", "harness"])(
    "keeps the filter reachable when %s has nothing to group",
    (grouping) => {
      localStorage.setItem("omnigent:sidebar-view", JSON.stringify({ grouping }));
      mockConversations([]);
      renderGroupingSidebar();

      expect(screen.queryByText("Projects")).toBeNull();
      const sessions = screen.getByRole("button", { name: "Sessions" }).closest("section")!;
      expect(within(sessions).getByTestId("session-filter")).toBeTruthy();
    },
  );

  it("keeps Load more while any group is expanded", () => {
    localStorage.setItem("omnigent:sidebar-view", JSON.stringify({ grouping: "updated" }));
    const rows = [
      conv("conv_running", "Codex", { status: "running", updated_at: Date.now() / 1000 }),
      conv("conv_done", "Codex", { status: "idle", updated_at: 0 }),
    ];
    useConvMock.mockImplementation(
      () =>
        ({
          data: {
            pages: [{ data: rows, first_id: rows[0]!.id, last_id: rows[1]!.id, has_more: true }],
            pageParams: [undefined],
          },
          isLoading: false,
          isError: false,
          error: null,
          fetchNextPage: vi.fn(),
          hasNextPage: true,
          isFetchingNextPage: false,
        }) as unknown as ReturnType<typeof useConversations>,
    );
    renderGroupingSidebar();
    expect(screen.getByRole("button", { name: "Load more" })).toBeInTheDocument();

    // A next page can land in any group, so collapsing only the last one
    // mustn't stall pagination; collapsing every group does.
    fireEvent.click(screen.getByRole("button", { name: "Earlier" }));
    expect(screen.getByRole("button", { name: "Load more" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Updated today" }));
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
  });

  it("leaves selection when the grouping changes", () => {
    projectsMock.push("Customer X");
    mockConversations([
      conv("conv_filed", "Claude Code", { project_id: "p_Customer X", labels: {} }),
    ]);
    renderGroupingSidebar();
    fireEvent.click(screen.getByRole("button", { name: /^Customer X/ }));
    fireEvent.click(screen.getByTestId("toggle-selection-mode"));
    expect(screen.getByRole("button", { name: "Exit selection mode" })).toBeInTheDocument();

    // Grouped views hide Projects (and its bulk bar), so selection ends.
    openViewSubmenu("session-grouping-menu");
    fireEvent.click(screen.getByTestId("session-grouping-updated"));
    expect(screen.queryByRole("button", { name: "Exit selection mode" })).toBeNull();
    expect(screen.getByTestId("toggle-selection-mode")).toBeInTheDocument();
  });

  it.each([
    ["created", "updated"],
    ["updated", "created"],
  ])(
    "groups by %s day independently of %s ordering, including project sessions",
    (grouping, ordering) => {
      localStorage.setItem("omnigent:sidebar-view", JSON.stringify({ grouping, ordering }));
      projectsMock.push("Customer X");
      const now = new Date();
      const today = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime() / 1000;
      const yesterday =
        new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1).getTime() / 1000;
      mockConversations([
        conv("conv_old", "Codex", { created_at: 0, updated_at: Date.now() / 1000 }),
        conv("conv_today", "Codex", { created_at: today, updated_at: today }),
        conv("conv_yesterday", "Codex", { created_at: yesterday, updated_at: yesterday }),
        conv("conv_filed", "Codex", {
          created_at: 0,
          updated_at: 0,
          project_id: "p_Customer X",
          labels: {},
        }),
      ]);
      renderGroupingSidebar();
      const prefix = grouping === "created" ? "Created" : "Updated";
      expect(groupHeaders()).toEqual([`${prefix} today`, "Yesterday", "Earlier"]);
      expect(within(groupSection(`${prefix} today`)).getByText("conv_today")).toBeInTheDocument();
      expect(within(groupSection("Yesterday")).getByText("conv_yesterday")).toBeInTheDocument();
      expect(
        within(groupSection(grouping === "created" ? "Earlier" : `${prefix} today`)).getByText(
          "conv_old",
        ),
      ).toBeInTheDocument();
      expect(within(groupSection("Earlier")).getByText("conv_filed")).toBeInTheDocument();
      if (grouping === "updated") {
        expect(
          within(groupSection("Updated today"))
            .getAllByRole("link", { name: /^conv_/ })
            .map((link) => link.textContent),
        ).toEqual(["conv_today", "conv_old"]);
      }
      expect(screen.queryByText("Projects")).toBeNull();
      expect(screen.getAllByTestId("session-filter")).toHaveLength(1);
    },
  );

  it.each(["created", "updated"])(
    "prefixes the first available %s group and preserves collapse keys",
    (grouping) => {
      const prefix = grouping === "created" ? "Created" : "Updated";
      localStorage.setItem("omnigent:sidebar-view", JSON.stringify({ grouping }));
      localStorage.setItem(
        "omnigent:collapsed-sidebar-sections",
        JSON.stringify([`${prefix} earlier`]),
      );
      const now = new Date();
      const yesterday =
        new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1).getTime() / 1000;
      mockConversations([
        conv("conv_yesterday", "Codex", { created_at: yesterday, updated_at: yesterday }),
        conv("conv_old", "Codex", { created_at: 0, updated_at: 0 }),
      ]);
      renderGroupingSidebar();
      expect(screen.getByRole("button", { name: `${prefix} yesterday` })).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Earlier" })).toHaveAttribute(
        "aria-expanded",
        "false",
      );
      expect(screen.queryByText("conv_old")).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: "Earlier" }));
      expect(within(groupSection("Earlier")).getByText("conv_old")).toBeInTheDocument();
    },
  );

  it("uses fresh timestamps when switching Created to Updated through the menu", () => {
    mockConversations([
      conv("conv_done_new", "Codex", { status: "idle", created_at: 3, updated_at: 300 }),
      conv("conv_running", "Codex", { status: "running", created_at: 1, updated_at: 100 }),
      conv("conv_done_old", "Codex", { status: "idle", created_at: 2, updated_at: 400 }),
    ]);
    renderGroupingSidebar();

    openViewSubmenu("session-ordering-menu");
    expect(screen.queryByTestId("session-ordering-status")).toBeNull();
    const created = screen.getByRole("menuitemradio", { name: "Created" });
    // Portalled menu events bubble through the list even though the pointer is outside it.
    expect(screen.getByTestId("sidebar-conversation-list")).not.toContainElement(created);
    fireEvent.mouseOver(created);
    fireEvent.click(created);
    expect(JSON.parse(localStorage.getItem("omnigent:sidebar-view")!).ordering).toBe("created");
    const links = within(groupSection("Sessions")).getAllByRole("link", { name: /^conv_/ });
    expect(links.map((link) => link.textContent)).toEqual([
      "conv_done_new",
      "conv_done_old",
      "conv_running",
    ]);

    mockConversations([
      conv("conv_done_new", "Codex", { status: "idle", created_at: 3, updated_at: 500 }),
      conv("conv_running", "Codex", { status: "running", created_at: 1, updated_at: 100 }),
      conv("conv_done_old", "Codex", { status: "idle", created_at: 2, updated_at: 400 }),
    ]);
    openViewSubmenu("session-ordering-menu");
    const updated = screen.getByRole("menuitemradio", { name: "Updated" });
    fireEvent.mouseOver(updated);
    fireEvent.click(updated);
    expect(
      within(groupSection("Sessions"))
        .getAllByRole("link", { name: /^conv_/ })
        .map((link) => link.textContent),
    ).toEqual(["conv_done_new", "conv_done_old", "conv_running"]);
  });

  it("opens view submenus in place of the main menu on a mobile viewport", () => {
    const mediaQuery = window.matchMedia("(max-width: 1180.98px)");
    const matchMedia = vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
      ...mediaQuery,
      media: query,
      matches: query === "(max-width: 1180.98px)",
    }));
    try {
      mockConversations([conv("conv_idle", "Codex", { status: "idle" })]);
      renderGroupingSidebar();
      const openMenu = () => {
        fireEvent.pointerDown(screen.getByTestId("session-filter"), {
          button: 0,
          ctrlKey: false,
          pointerType: "mouse",
        });
        return screen.getByRole("menu");
      };
      const menu = openMenu();

      fireEvent.click(within(menu).getByTestId("session-grouping-menu"));
      expect(screen.getAllByRole("menu")).toEqual([menu]);
      expect(within(menu).getByRole("menuitem", { name: "Back from Grouping" })).toHaveTextContent(
        "Grouping",
      );
      expect(within(menu).getByRole("menuitemradio", { name: "Harness" })).toBeInTheDocument();
      expect(within(menu).queryByTestId("session-ordering-menu")).toBeNull();

      fireEvent.click(within(menu).getByTestId("session-filter-menu-back"));
      expect(within(menu).queryByRole("menuitemradio")).toBeNull();
      fireEvent.click(within(menu).getByTestId("session-property-visibility-menu"));
      fireEvent.click(within(menu).getByTestId("session-show-branch"));
      expect(within(menu).getByTestId("session-show-repo")).toBeInTheDocument();

      fireEvent.click(within(menu).getByTestId("session-filter-menu-back"));
      fireEvent.click(within(menu).getByTestId("session-ordering-menu"));
      fireEvent.click(within(menu).getByRole("menuitemradio", { name: "Created" }));
      expect(screen.queryByRole("menu")).toBeNull();
      expect(JSON.parse(localStorage.getItem("omnigent:sidebar-view")!)).toMatchObject({
        ordering: "created",
        show: ["branch"],
      });
      // Reopening starts from the main list, not the last submenu.
      const reopened = openMenu();
      fireEvent.click(within(reopened).getByTestId("session-grouping-menu"));
      fireEvent.keyDown(reopened, { key: "Escape" });
      expect(screen.queryByRole("menu")).toBeNull();
      expect(within(openMenu()).getByTestId("session-grouping-menu")).toBeInTheDocument();
    } finally {
      matchMedia.mockRestore();
    }
  });

  it.each(["default", "status", "created", "updated"])(
    "uses Created for saved %s grouping and project folders",
    (grouping) => {
      localStorage.setItem(
        "omnigent:sidebar-view",
        JSON.stringify({ ordering: "created", grouping }),
      );
      projectsMock.push("Customer X");
      mockConversations([
        conv("conv_old", "Codex", { created_at: 1, updated_at: 200 }),
        conv("conv_new", "Codex", { created_at: 2, updated_at: 100 }),
        conv("conv_project_old", "Codex", {
          created_at: 3,
          updated_at: 400,
          project_id: "p_Customer X",
          labels: {},
        }),
        conv("conv_project_new", "Codex", {
          created_at: 4,
          updated_at: 300,
          project_id: "p_Customer X",
          labels: {},
        }),
      ]);
      renderGroupingSidebar();
      if (grouping === "default")
        fireEvent.click(screen.getByRole("button", { name: /^Customer X/ }));
      expect(
        screen.getAllByRole("link", { name: /^conv_/ }).map((link) => link.textContent),
      ).toEqual(["conv_project_new", "conv_project_old", "conv_new", "conv_old"]);
    },
  );

  it("shows the toggled metadata under the title and the updated time in the trailing slot", () => {
    useHostsMock.mockReturnValue({
      data: [{ host_id: "host_mac", name: "Build Mac", sandbox_provider: null }],
    });
    mockConversations([
      conv("conv_meta", "Codex", {
        status: "idle",
        host_id: "host_mac",
        git_branch: "fix/retries",
        updated_at: Date.now() / 1000 - 120,
      }),
      conv("conv_no_branch", "Codex", { status: "idle" }),
    ]);
    renderGroupingSidebar();
    const row = screen.getByText("conv_meta").closest("li")!;
    expect(within(row).queryByTestId("session-row-meta")).toBeNull();
    expect(within(row).queryByTestId("session-row-updated")).toBeNull();
    const controls = () => within(row).getByTestId("quick-pin-conversation").closest(".absolute");
    expect(controls()).toHaveClass("top-1/2");

    openViewSubmenu("session-property-visibility-menu");
    // Checkbox items keep the menu open, so all three toggle in one visit.
    fireEvent.click(screen.getByTestId("session-show-branch"));
    fireEvent.click(screen.getByTestId("session-show-environment"));
    fireEvent.click(screen.getByTestId("session-show-updated"));

    // Environment text is available to screen readers without widening the metadata row.
    expect(within(row).getByTestId("session-row-meta")).toHaveTextContent("Remote·fix/retries");
    expect(within(row).getByText("Remote")).toHaveClass("sr-only");
    expect(within(row).getByTestId("session-row-updated")).toHaveTextContent("2m");
    // With a second line, the controls and the timestamp stay on the title line.
    expect(controls()).toHaveClass("top-4", "md:top-3.5");
    expect(within(row).getByTestId("session-row-updated")).toHaveClass("top-4", "md:top-3.5");
    // A session without a branch omits that part rather than leaving a gap.
    const bare = screen.getByText("conv_no_branch").closest("li")!;
    expect(within(bare).getByTestId("session-row-meta")).toHaveTextContent(/^Local machine$/);
    expect(within(bare).getByText("Local machine")).toHaveClass("sr-only");
    expect(JSON.parse(localStorage.getItem("omnigent:sidebar-view")!).show).toEqual([
      "updated",
      "environment",
      "branch",
    ]);
  });

  it("names each row's project under its title when Project is shown, except in its folder", () => {
    localStorage.setItem("omnigent:sidebar-view", JSON.stringify({ show: ["project"] }));
    projectRowsRef.current = [
      { id: "p_Alpha", name: "Alpha", icon: "🧪" },
      { id: "p_Plain", name: "Plain" },
    ];
    const filed = (project: string) => ({
      project_id: `p_${project}`,
      labels: {},
    });
    seedPins(["conv_pinned"]);
    mockConversations([
      conv("conv_pinned", "Codex", filed("Alpha")),
      conv("conv_alpha", "Codex", filed("Alpha")),
      conv("conv_plain", "Codex", filed("Plain")),
      conv("conv_unfiled", "Codex"),
    ]);
    renderGroupingSidebar();
    const meta = (id: string) =>
      within(screen.getByText(id).closest("li")!).queryByTestId("session-row-meta");

    // Default grouping: a pin has left its folder, so it names the project; folder rows don't.
    expect(meta("conv_pinned")).toHaveTextContent(/^🧪Alpha$/);
    fireEvent.click(screen.getByRole("button", { name: /^🧪Alpha/ }));
    expect(meta("conv_alpha")).toBeNull();

    // Grouped by Updated there are no folders, so every filed row names its project.
    openViewSubmenu("session-grouping-menu");
    fireEvent.click(screen.getByTestId("session-grouping-updated"));
    expect(meta("conv_alpha")).toHaveTextContent(/^🧪Alpha$/);
    // Without an emoji, the folder glyph stands beside the name.
    expect(meta("conv_plain")).toHaveTextContent(/^Plain$/);
    expect(within(meta("conv_plain")!).queryByTestId("project-icon")).toBeNull();
    expect(meta("conv_plain")!.querySelector("svg")).toHaveClass("lucide-folder");
    expect(meta("conv_unfiled")).toBeNull();

    openViewSubmenu("session-property-visibility-menu");
    fireEvent.click(screen.getByTestId("session-show-project"));
    expect(meta("conv_alpha")).toBeNull();
    expect(JSON.parse(localStorage.getItem("omnigent:sidebar-view")!).show).toEqual([]);
  });

  it("leads each row with its harness icon when Harness is shown", () => {
    mockConversations([
      conv("conv_claude", "claude-native-ui", {
        labels: { "omnigent.wrapper": "claude-code-native-ui" },
      }),
      conv("conv_custom", "custom_acp", { harness: "acp:private" }),
    ]);
    renderGroupingSidebar();
    expect(screen.queryByTestId("session-row-harness")).toBeNull();

    openViewSubmenu("session-property-visibility-menu");
    fireEvent.click(screen.getByTestId("session-show-harness"));

    const claude = within(screen.getByText("conv_claude").closest("li")!);
    expect(claude.getByTestId("session-row-harness")).toHaveAccessibleName("Claude Code harness");
    // An unrecognized harness still gets a glyph, like a project's folder fallback.
    const custom = within(screen.getByText("conv_custom").closest("li")!);
    expect(custom.getByTestId("session-row-harness")).toBeTruthy();
    // The icon centers beside the title + meta column, like a project row.
    const link = claude.getByTestId("session-row-harness").closest("a");
    expect(link).toHaveClass("items-center");
    expect(link).not.toHaveClass("flex-col");
    expect(JSON.parse(localStorage.getItem("omnigent:sidebar-view")!).show).toEqual(["harness"]);
  });

  it("resolves an unrecorded branch only when Branch is shown, without a GitHub lookup", () => {
    useSessionWorktreesMock.mockReturnValue({
      data: {
        status: "ok",
        worktrees: [
          { path: "/repo", branch: "main", is_main: true, detached: false },
          { path: "/repo/packages", branch: "feature/web", is_main: false, detached: false },
        ],
      },
    });
    mockConversations([
      conv("conv_workspace", "Codex", { host_id: "host", workspace: "/repo/packages/web" }),
      conv("conv_recorded", "Codex", {
        host_id: "host",
        workspace: "/other",
        git_branch: "recorded/branch",
      }),
    ]);
    renderGroupingSidebar();
    expect(
      useSessionWorktreesMock.mock.calls.every((args) => args.every((arg) => arg === null)),
    ).toBe(true);

    openViewSubmenu("session-property-visibility-menu");
    fireEvent.click(screen.getByTestId("session-show-branch"));
    const row = within(screen.getByText("conv_workspace").closest("li")!);
    expect(row.getByTestId("session-row-meta")).toHaveTextContent(/^feature\/web$/);
    expect(row.getByTestId("quick-pin-conversation").closest(".absolute")).toHaveClass("top-4");
    expect(screen.getByText("recorded/branch")).toBeInTheDocument();
    expect(useSessionWorktreesMock).toHaveBeenCalledWith(
      "conv_workspace",
      "host",
      "/repo/packages/web",
    );
    expect(useSessionWorktreesMock).not.toHaveBeenCalledWith("conv_recorded", "host", "/other");
    expect(usePullRequestInfoMock).not.toHaveBeenCalled();

    fireEvent.click(screen.getByTestId("session-show-branch"));
    expect(screen.queryByTestId("session-row-meta")).toBeNull();
  });

  it.each([
    { status: "unknown" },
    { status: "not_git" },
    { status: "ok", worktrees: [] },
    { status: "ok", worktrees: [{ path: "/repo", branch: "HEAD", detached: true }] },
  ])("omits unresolved or detached workspace branches: %j", (data) => {
    localStorage.setItem("omnigent:sidebar-view", JSON.stringify({ show: ["branch"] }));
    useSessionWorktreesMock.mockReturnValue({ data });
    mockConversations([conv("conv_workspace", "Codex", { host_id: "host", workspace: "/repo" })]);
    renderGroupingSidebar();
    expect(screen.queryByTestId("session-row-meta")).toBeNull();
  });

  it("keeps the device name accessible on the environment icon", () => {
    localStorage.setItem("omnigent:sidebar-view", JSON.stringify({ show: ["environment"] }));
    // A loopback server with one online host: that host is this machine.
    isServerLocalMock.mockReturnValue(true);
    useHostsMock.mockReturnValue({
      data: [{ host_id: "host_here", name: "Build Mac", sandbox_provider: null, status: "online" }],
    });
    mockConversations([conv("conv_here", "Codex", { status: "idle", host_id: "host_here" })]);
    renderGroupingSidebar();
    const meta = within(screen.getByText("conv_here").closest("li")!).getByTestId(
      "session-row-meta",
    );
    expect(meta).toHaveTextContent(/^This /);
    expect(within(meta).getByText(/^This /)).toHaveClass("sr-only");
    expect(meta).not.toHaveTextContent("Build Mac");
  });

  it("labels the only online host Remote when the desktop shell has no host for this machine", async () => {
    const getHostIdentity = vi.fn(async () => ({ cliInstalled: true, hostId: null }));
    vi.stubGlobal("omnigentDesktop", { kind: "electron", getHostIdentity });
    resetDesktopHostIdForTests();
    onTestFinished(() => {
      vi.unstubAllGlobals();
      resetDesktopHostIdForTests();
    });
    localStorage.setItem("omnigent:sidebar-view", JSON.stringify({ show: ["environment"] }));
    const serverOrigin = await vi.importActual<typeof ServerOriginModule>("@/lib/serverOrigin");
    isServerLocalMock.mockImplementation(serverOrigin.isCurrentServerLocal);
    useHostsMock.mockReturnValue({
      data: [{ host_id: "host_remote", name: "dev-box", sandbox_provider: null, status: "online" }],
    });
    mockConversations([conv("conv_remote", "Codex", { status: "idle", host_id: "host_remote" })]);
    renderGroupingSidebar();
    await act(async () => {});
    const meta = within(screen.getByText("conv_remote").closest("li")!).getByTestId(
      "session-row-meta",
    );
    expect(getHostIdentity).toHaveBeenCalled();
    expect(meta).toHaveTextContent(/^Remote/);
    expect(meta).not.toHaveTextContent(/^This /);
  });

  it("shows a managed-sandbox session's repo name from its label when Property visibility → Repo is on", () => {
    mockConversations([
      conv("conv_sandbox", "Codex", {
        status: "idle",
        labels: { "omnigent.sandbox.repo.0": "https://github.com/omnigent-ai/omnigent#main" },
      }),
      conv("conv_local", "Codex", { status: "idle" }),
    ]);
    renderGroupingSidebar();

    openViewSubmenu("session-property-visibility-menu");
    fireEvent.click(screen.getByTestId("session-show-repo"));

    const sandbox = screen.getByText("conv_sandbox").closest("li")!;
    expect(within(sandbox).getByTestId("session-row-meta")).toHaveTextContent(/^omnigent$/);
    // A session with no repo label omits the row entirely.
    const local = screen.getByText("conv_local").closest("li")!;
    expect(within(local).queryByTestId("session-row-meta")).toBeNull();
  });

  it("adds the harness and on-demand repo, PR and branch to the session tooltip", async () => {
    usePullRequestInfoMock.mockReturnValue({
      data: {
        object: "session.github.info",
        available: true,
        branch: "onboarding-flow",
        // An older host sends no provider, which means GitHub.
        repo: { name_with_owner: "omnigent-ai/omnigent" },
        pr: {
          number: 419,
          state: "OPEN",
          is_draft: true,
          url: "https://github.com/omnigent-ai/omnigent/pull/419",
          // Opened from a fork, so its branch lives there, not upstream.
          head_ref: "onboarding-flow",
          head_repository_url: "https://github.com/contributor/omnigent",
        },
      },
    });
    mockConversations([
      conv("conv_gh", "claude-native-ui", {
        workspace: "/Users/me/omnigent",
        labels: { "omnigent.wrapper": "claude-code-native-ui" },
      }),
      conv("conv_no_workspace", "Codex"),
    ]);
    renderGroupingSidebar();
    // Closed tooltips don't fetch: rows only ask for GitHub info once opened.
    expect(usePullRequestInfoMock).not.toHaveBeenCalled();

    fireEvent.pointerEnter(screen.getByRole("link", { name: "conv_gh" }), { pointerType: "mouse" });
    await waitFor(() => {
      const tooltip = screen.getByTestId("session-tooltip-content");
      expect(within(tooltip).getByRole("img", { name: "Claude Code harness" })).toBeTruthy();
      expect(within(tooltip).getByTestId("session-tooltip-repo")).toHaveTextContent("Repoomnigent");
      expect(within(tooltip).getByTestId("session-tooltip-pr")).toHaveTextContent("PR#419 · Draft");
      expect(within(tooltip).getByTestId("session-tooltip-branch")).toHaveTextContent(
        "Branchonboarding-flow",
      );
    });
    expect(usePullRequestInfoMock).toHaveBeenCalledWith("conv_gh");
    // Each value links to its page on the code host, and the branch's name can be copied.
    const tooltip = screen.getByTestId("session-tooltip-content");
    expect(tooltip).not.toHaveAttribute("role");
    expect(within(tooltip).getByRole("link", { name: "omnigent" })).toHaveAttribute(
      "href",
      "https://github.com/omnigent-ai/omnigent",
    );
    expect(within(tooltip).getByRole("link", { name: "#419" })).toHaveAttribute(
      "href",
      "https://github.com/omnigent-ai/omnigent/pull/419",
    );
    expect(within(tooltip).getByRole("link", { name: "onboarding-flow" })).toHaveAttribute(
      "href",
      "https://github.com/contributor/omnigent/tree/onboarding-flow",
    );
    const writeText = vi.fn(async (_text: string) => {});
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    onTestFinished(() => {
      Reflect.deleteProperty(navigator, "clipboard");
    });
    fireEvent.click(within(tooltip).getByRole("button", { name: "Copy branch name" }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith("onboarding-flow"));
  });

  it.each(["javascript:alert(1)", "/settings", "https:settings", "https:/settings"])(
    "keeps the PR and branch plain for %s",
    async (url) => {
      usePullRequestInfoMock.mockReturnValue({
        data: {
          object: "session.github.info",
          available: true,
          branch: "onboarding-flow",
          provider: "github",
          repo: { name_with_owner: "omnigent-ai/omnigent" },
          pr: {
            number: 419,
            state: "OPEN",
            url,
            head_ref: "onboarding-flow",
            head_repository_url: url,
          },
        },
      });
      mockConversations([conv("conv_gh", "Codex", { workspace: "/Users/me/omnigent" })]);
      renderGroupingSidebar();

      fireEvent.pointerEnter(screen.getByRole("link", { name: "conv_gh" }), {
        pointerType: "mouse",
      });
      const branchRow = await screen.findByTestId("session-tooltip-branch");
      expect(branchRow).toHaveTextContent("onboarding-flow");
      expect(within(branchRow).queryByRole("link")).toBeNull();
      expect(within(screen.getByTestId("session-tooltip-pr")).queryByRole("link")).toBeNull();
    },
  );

  it.each([
    { row: "conv_gh", url: "https://github.com/omnigent-ai/omnigent/pull/419", inSidebar: true },
    {
      row: "conv_other",
      url: "https://github.com/omnigent-ai/omnigent/pull/419",
      inSidebar: false,
    },
    // Offline: only the server's stored PR, on an Enterprise host no live info names.
    { row: "conv_gh", url: "https://ghe.example.com/acme/app/pull/7", inSidebar: true },
    // The host answers that it can't read the checkout, naming no provider.
    {
      row: "conv_gh",
      url: "https://ghe.example.com/acme/app/pull/7",
      inSidebar: true,
      unavailable: true,
    },
  ])(
    "opens a card's PR in the sidebar only for the session on screen: $row, $url",
    async ({ row, url, inSidebar, unavailable }) => {
      const live = url.startsWith("https://github.com/");
      usePullRequestInfoMock.mockReturnValue(
        live
          ? {
              data: {
                object: "session.github.info",
                available: true,
                provider: "github",
                repo: { name_with_owner: "omnigent-ai/omnigent" },
                pr: { number: 419, state: "OPEN", url },
              },
            }
          : {
              data: unavailable
                ? { object: "session.github.info", available: false, provider: null }
                : undefined,
            },
      );
      const stored = live
        ? {}
        : {
            pull_request: {
              url,
              provider: "github",
              repository: "acme/app",
              number: 7,
              title: "Ship it",
              state: "OPEN",
              is_draft: false,
            },
          };
      mockConversations([
        conv("conv_gh", "Codex", { workspace: "/Users/me/omnigent", ...stored }),
        conv("conv_other", "Codex", { workspace: "/Users/me/omnigent", ...stored }),
      ]);
      const showPullRequests = vi.fn();
      renderSidebar(
        true,
        "/",
        undefined,
        {
          ...FALLBACK_SERVER_INFO,
          features: {
            ...FALLBACK_SERVER_INFO.features,
            sidebar_grouping_ui: true,
            workspace_sidebar_v2: true,
            pull_requests_v2: true,
            pull_request_open_in_omnigent: true,
          },
        },
        [],
        vi.fn(),
        sidebarConfig,
        ({ children }) => (
          <OnScreenSession id="conv_gh" showPullRequests={showPullRequests}>
            {children}
          </OnScreenSession>
        ),
      );

      fireEvent.pointerEnter(screen.getByRole("link", { name: row }), { pointerType: "mouse" });
      const prLink = await screen.findByRole("link", { name: live ? "#419" : "#7" });
      expect(within(screen.getByTestId("session-tooltip-repo")).getByRole("link")).toHaveAttribute(
        "href",
        live ? "https://github.com/omnigent-ai/omnigent" : "https://ghe.example.com/acme/app",
      );
      // A click the app doesn't take follows the link to the code host.
      expect(fireEvent.click(prLink)).toBe(!inSidebar);
      if (inSidebar) {
        expect(showPullRequests).toHaveBeenCalledWith({ kind: "pull", url }, { classic: "stay" });
      } else {
        expect(showPullRequests).not.toHaveBeenCalled();
      }
    },
  );

  it("draws Genie's gradient mark in the session tooltip", async () => {
    mockConversations([conv("conv_genie", "genie", { harness: "genie" })]);
    renderGroupingSidebar();

    fireEvent.pointerEnter(screen.getByRole("link", { name: "conv_genie" }), {
      pointerType: "mouse",
    });
    const tooltip = await screen.findByTestId("session-tooltip-content");
    expect(
      within(tooltip).getByTestId("session-tooltip-harness").querySelector("img"),
    ).toHaveAttribute("src", genieCodeLogo);
  });

  it.each([
    {
      merge_state_status: "DIRTY",
      checks: { failing: 0, pending: 0 },
      label: "Merge conflicts",
      icon: "git-compare-arrows",
    },
    {
      merge_state_status: "BLOCKED",
      checks: { failing: 1, pending: 1 },
      label: "Checks failing",
      icon: "circle-x",
    },
    {
      merge_state_status: "BLOCKED",
      checks: { failing: 0, pending: 1 },
      label: "Checks running",
      icon: "circle-dot",
    },
    {
      merge_state_status: "CLEAN",
      checks: { failing: 0, pending: 0 },
      label: "Ready to merge",
      icon: "circle-check",
    },
  ])(
    "keeps live PR status when a newer stored summary has the same lifecycle: $label",
    async ({ label, icon, ...status }) => {
      const url = "https://github.com/omnigent-ai/omnigent/pull/419";
      const checkedAt = Date.now() / 1000 - 600;
      usePullRequestInfoMock.mockReturnValue({
        dataUpdatedAt: (checkedAt - 60) * 1000,
        data: {
          object: "session.github.info",
          available: true,
          pr: { url, number: 419, state: "OPEN", is_draft: false, ...status },
        },
      });
      mockConversations([
        conv("conv_gh", "Codex", {
          workspace: "/Users/me/omnigent",
          pull_request: {
            url,
            provider: "github",
            repository: "omnigent-ai/omnigent",
            number: 419,
            state: "open",
            state_checked_at: checkedAt,
          },
        }),
      ]);
      renderGroupingSidebar();

      fireEvent.pointerEnter(screen.getByRole("link", { name: "conv_gh" }), {
        pointerType: "mouse",
      });
      const row = await screen.findByTestId("session-tooltip-pr");
      expect(row).toHaveTextContent(`PR#419 · ${label}`);
      expect(row).not.toHaveTextContent("as of");
      expect(row.querySelector(`.lucide-${icon}`)).toBeInTheDocument();
    },
  );

  it.each([{ isError: true }, { isEnabled: false }])(
    "keeps cached lifecycle without stale merge readiness when live info is unavailable: %j",
    async (queryState) => {
      usePullRequestInfoMock.mockReturnValue({
        ...queryState,
        data: {
          object: "session.github.info",
          available: true,
          pr: { number: 419, state: "OPEN", is_draft: false, merge_state_status: "CLEAN" },
        },
      });
      mockConversations([conv("conv_gh", "Codex", { workspace: "/Users/me/omnigent" })]);
      renderGroupingSidebar();

      fireEvent.pointerEnter(screen.getByRole("link", { name: "conv_gh" }), {
        pointerType: "mouse",
      });
      expect(await screen.findByTestId("session-tooltip-pr")).toHaveTextContent(/^PR#419 · Open$/);
    },
  );

  it.each([
    {
      storedNumber: 419,
      storedState: "MERGED",
      storedDraft: false,
      liveState: "OPEN",
      expected: "Merged",
      branchLinked: false,
    },
    {
      storedNumber: 420,
      storedState: "MERGED",
      storedDraft: false,
      liveState: "OPEN",
      expected: "Ready to merge",
      branchLinked: true,
    },
    {
      storedNumber: 419,
      storedState: "OPEN",
      storedDraft: true,
      liveState: "OPEN",
      expected: "Draft",
      branchLinked: true,
    },
    {
      storedNumber: 419,
      storedState: "OPEN",
      storedDraft: false,
      liveState: "CLOSED",
      expected: "Open",
      branchLinked: true,
    },
  ])(
    "uses a newer stored lifecycle only for the same PR: $storedNumber",
    async ({ storedNumber, storedState, storedDraft, liveState, expected, branchLinked }) => {
      const now = Date.now();
      usePullRequestInfoMock.mockReturnValue({
        dataUpdatedAt: now - 10_000,
        data: {
          object: "session.github.info",
          available: true,
          branch: "fix/x",
          pr: {
            url: "https://github.com/omnigent-ai/omnigent/pull/419",
            number: 419,
            state: liveState,
            is_draft: false,
            merge_state_status: "CLEAN",
            head_ref: "fix/x",
            head_repository_url: "https://github.com/omnigent-ai/omnigent",
          },
        },
      });
      mockConversations([
        conv("conv_gh", "Codex", {
          workspace: "/Users/me/omnigent",
          pull_request: {
            url: `https://github.com/omnigent-ai/omnigent/pull/${storedNumber}`,
            provider: "github",
            repository: "omnigent-ai/omnigent",
            number: storedNumber,
            state: storedState,
            is_draft: storedDraft,
            state_checked_at: now / 1000,
          },
        }),
      ]);
      renderGroupingSidebar();

      fireEvent.pointerEnter(screen.getByRole("link", { name: "conv_gh" }), {
        pointerType: "mouse",
      });
      expect(await screen.findByTestId("session-tooltip-pr")).toHaveTextContent(
        `PR#419 · ${expected}`,
      );
      // The branch links only while the lifecycle shown is open; a merged PR's may be deleted.
      const branchLink = within(screen.getByTestId("session-tooltip-branch")).queryByRole("link");
      if (branchLinked) {
        expect(branchLink).toHaveAttribute(
          "href",
          "https://github.com/omnigent-ai/omnigent/tree/fix/x",
        );
      } else {
        expect(branchLink).toBeNull();
      }
    },
  );

  it("shows the tracked PR number when gh can't resolve its state", async () => {
    // gh unauthenticated: `pr` is null, but the association carries the number.
    usePullRequestInfoMock.mockReturnValue({
      data: {
        object: "session.github.info",
        available: true,
        authenticated: false,
        repo: { name_with_owner: "omnigent-ai/omnigent" },
        pr: null,
        selected_pr_url: "https://github.com/omnigent-ai/omnigent/pull/7918",
        prs: [
          {
            url: "https://github.com/omnigent-ai/omnigent/pull/7918",
            host: "github.com",
            repository: "omnigent-ai/omnigent",
            number: 7918,
            relationship: "created",
          },
        ],
      },
    });
    mockConversations([conv("conv_assoc", "Codex", { workspace: "/Users/me/omnigent" })]);
    renderGroupingSidebar();

    fireEvent.pointerEnter(screen.getByRole("link", { name: "conv_assoc" }), {
      pointerType: "mouse",
    });
    await waitFor(() => {
      // Number only, no "· Open/Draft" suffix, since there's no resolved state.
      expect(screen.getByTestId("session-tooltip-pr")).toHaveTextContent(/^PR#7918$/);
    });
  });

  it("shows the server's stored PR while the host is offline", async () => {
    usePullRequestInfoMock.mockReturnValue({ data: undefined });
    mockConversations([
      conv("conv_offline", "Codex", {
        workspace: "/Users/me/omnigent",
        pull_request: {
          url: "https://github.com/omnigent-ai/omnigent/pull/7918",
          provider: "github",
          repository: "omnigent-ai/omnigent",
          number: 7918,
          title: "Ship it",
          state: "MERGED",
          is_draft: false,
        },
      }),
    ]);
    renderGroupingSidebar();

    fireEvent.pointerEnter(screen.getByRole("link", { name: "conv_offline" }), {
      pointerType: "mouse",
    });
    await waitFor(() => {
      expect(screen.getByTestId("session-tooltip-repo")).toHaveTextContent("Repoomnigent");
      expect(screen.getByTestId("session-tooltip-pr")).toHaveTextContent("PR#7918 · Merged");
    });
  });

  it("says how old a stale stored PR state is", async () => {
    usePullRequestInfoMock.mockReturnValue({ data: undefined });
    mockConversations([
      conv("conv_stale", "Codex", {
        workspace: "/Users/me/omnigent",
        pull_request: {
          url: "https://github.com/omnigent-ai/omnigent/pull/7918",
          provider: "github",
          repository: "omnigent-ai/omnigent",
          number: 7918,
          state: "OPEN",
          is_draft: false,
          state_checked_at: Date.now() / 1000 - 2 * 3600,
        },
      }),
    ]);
    renderGroupingSidebar();

    fireEvent.pointerEnter(screen.getByRole("link", { name: "conv_stale" }), {
      pointerType: "mouse",
    });
    await waitFor(() =>
      expect(screen.getByTestId("session-tooltip-pr")).toHaveTextContent(
        "PR#7918 · Open (as of 2h ago)",
      ),
    );
  });

  it("skips the GitHub lookup for a session without a workspace", async () => {
    mockConversations([conv("conv_bare", "Codex", { owner: null })]);
    renderGroupingSidebar();

    fireEvent.pointerEnter(screen.getByRole("link", { name: "conv_bare" }), {
      pointerType: "mouse",
    });
    await screen.findByTestId("session-tooltip-content");
    expect(usePullRequestInfoMock).toHaveBeenCalledWith(undefined);
    expect(screen.queryByTestId("session-tooltip-repo")).toBeNull();
  });

  it("names the creator in the session tooltip", async () => {
    const viewer = vi.spyOn(identity, "getCurrentUserId").mockReturnValue("viewer@example.com");
    try {
      mockConversations([
        conv("conv_mine", "Codex", { owner: "viewer@example.com", git_branch: "fix/a" }),
      ]);
      renderGroupingSidebar();

      fireEvent.pointerEnter(screen.getByRole("link", { name: "conv_mine" }), {
        pointerType: "mouse",
      });
      await waitFor(() => {
        const tooltip = screen.getByTestId("session-tooltip-content");
        expect(within(tooltip).getByTestId("session-tooltip-owner")).toHaveTextContent(
          "Created byYou",
        );
        expect(within(tooltip).getByTestId("session-tooltip-branch")).toHaveTextContent(
          "Branchfix/a",
        );
      });
    } finally {
      viewer.mockRestore();
    }
  });

  it("names the session that started an agent-created session", async () => {
    const viewer = vi.spyOn(identity, "getCurrentUserId").mockReturnValue("viewer@example.com");
    const lookup = vi.spyOn(sessionsApi, "getSessionSlim").mockResolvedValue({
      id: "conv_manager",
      title: "Release manager",
      archived: true,
    } as Session);
    onTestFinished(() => {
      viewer.mockRestore();
      lookup.mockRestore();
    });
    const family = { id: "conv_manager", representative_id: "conv_manager", pinned: false };
    mockConversations([
      conv("conv_manager", "Codex", { owner: "viewer@example.com", family, created_at: 1 }),
      conv("conv_worker", "Codex", {
        owner: "viewer@example.com",
        family,
        created_at: 2,
        labels: { [CREATED_BY_SESSION_LABEL_KEY]: "conv_manager" },
      }),
    ]);
    renderGroupingSidebar();

    fireEvent.pointerEnter(screen.getByRole("link", { name: "conv_worker" }), {
      pointerType: "mouse",
    });
    const tooltip = await screen.findByTestId("session-tooltip-content");
    await waitFor(() =>
      expect(within(tooltip).getByTestId("session-tooltip-creator")).toHaveTextContent(
        "Created byRelease manager · archived",
      ),
    );
    expect(within(tooltip).getByTestId("session-tooltip-owner")).toHaveTextContent("OwnerYou");
    // "Nested in" would name the creator again.
    expect(within(tooltip).queryByTestId("session-tooltip-family")).toBeNull();
    expect(lookup).toHaveBeenCalledWith("conv_manager");
  });

  it("does not name a creator the viewer can't read", async () => {
    const lookup = vi
      .spyOn(sessionsApi, "getSessionSlim")
      .mockRejectedValue(new sessionsApi.ApiError("Not found", 404, null));
    onTestFinished(() => lookup.mockRestore());
    mockConversations([
      conv("conv_worker", "Codex", { labels: { [CREATED_BY_SESSION_LABEL_KEY]: "conv_gone" } }),
    ]);
    renderGroupingSidebar();

    fireEvent.pointerEnter(screen.getByRole("link", { name: "conv_worker" }), {
      pointerType: "mouse",
    });
    expect(await screen.findByText("Another session")).toBeInTheDocument();
    expect(screen.getByTestId("session-tooltip-creator")).toHaveTextContent(
      "Created byAnother session",
    );
  });

  it("rechecks the creator each time the card opens, without showing a cached title", async () => {
    let rejectRecheck!: (error: Error) => void;
    const lookup = vi
      .spyOn(sessionsApi, "getSessionSlim")
      .mockResolvedValueOnce({ id: "conv_manager", title: "Release manager" } as Session)
      .mockReturnValueOnce(
        new Promise<Session>((_, reject) => {
          rejectRecheck = reject;
        }),
      );
    onTestFinished(() => lookup.mockRestore());
    mockConversations([
      conv("conv_worker", "Codex", { labels: { [CREATED_BY_SESSION_LABEL_KEY]: "conv_manager" } }),
    ]);
    renderGroupingSidebar();
    const row = screen.getByRole("link", { name: "conv_worker" });

    fireEvent.pointerEnter(row, { pointerType: "mouse" });
    expect(await screen.findByText("Release manager")).toBeInTheDocument();
    fireEvent.keyDown(document.body, { key: "Escape" });
    await waitFor(() => expect(screen.queryByTestId("session-tooltip-content")).toBeNull());

    // Access was revoked after the first opening; the cached title must not reappear.
    fireEvent.pointerLeave(row, { pointerType: "mouse" });
    fireEvent.pointerEnter(row, { pointerType: "mouse" });
    const creator = await screen.findByTestId("session-tooltip-creator");
    expect(creator).toHaveTextContent("Created by…");
    await act(async () => rejectRecheck(new sessionsApi.ApiError("Forbidden", 403, null)));
    await waitFor(() => expect(creator).toHaveTextContent("Created byAnother session"));
    expect(screen.queryByText("Release manager")).toBeNull();
    expect(lookup).toHaveBeenCalledTimes(2);
  });

  it.each(["legacy", "pinned"] as const)(
    "keeps Nested in on the %s card, which doesn't name the creator",
    async (surface) => {
      const pinned = surface === "pinned";
      const project_id = pinned ? "p_Customer X" : null;
      if (pinned) {
        projectsMock.push("Customer X");
        seedPins(["conv_manager"]);
      }
      const family = { id: "conv_manager", representative_id: "conv_manager", pinned };
      mockConversations([
        conv("conv_manager", "Codex", { labels: {}, project_id, family, created_at: 1 }),
        conv("conv_worker", "Codex", {
          project_id,
          labels: { [CREATED_BY_SESSION_LABEL_KEY]: "conv_manager" },
          family,
          created_at: 2,
        }),
      ]);
      if (pinned) renderGroupingSidebar();
      else renderSidebar();

      const link = screen.getByRole("link", { name: "conv_worker" });
      if (pinned) fireEvent.focus(link);
      else fireEvent.pointerEnter(link, { pointerType: "mouse" });
      const card = await screen.findByTestId(
        pinned ? "pinned-project-flyout" : "session-tooltip-content",
      );
      expect(within(card).getByTestId("session-tooltip-family")).toHaveTextContent(
        /^Nested in\s*conv_manager$/,
      );
      expect(within(card).queryByTestId("session-tooltip-creator")).toBeNull();
    },
  );
});

describe("sidebar_grouping_ui release flag", () => {
  const SHARED_AND_OWNED = [
    conv("conv_mine", "Claude Code", {
      status: "idle",
      host_id: "host_box",
      git_branch: "fix/x",
      created_at: 1,
      updated_at: 200,
    }),
    conv("conv_shared", "Claude Code", {
      status: "idle",
      owner: "other@example.com",
      created_at: 2,
      updated_at: 100,
    }),
  ];

  it.each(["status", "created", "harness"])(
    "ignores saved %s grouping while the flag is off",
    async (grouping) => {
      localStorage.setItem(
        "omnigent:sidebar-view",
        JSON.stringify({
          grouping,
          ordering: "created",
          show: ["environment", "updated"],
        }),
      );
      useHostsMock.mockReturnValue({
        data: [{ host_id: "host_box", name: "Build box", sandbox_provider: null }],
      });
      mockConversations(SHARED_AND_OWNED);
      renderSidebar();
      selectSessionFilter("all");

      // One flat list with the filter on its own header; no Shared section or groups.
      const sessions = screen.getByRole("button", { name: "Sessions" }).closest("section")!;
      expect(within(sessions).getByTestId("session-filter")).toBeInTheDocument();
      expect(within(sessions).getByText("conv_shared")).toBeInTheDocument();
      expect(
        within(sessions)
          .getAllByRole("link", { name: /^conv_/ })
          .map((link) => link.textContent),
      ).toEqual(["conv_mine", "conv_shared"]);
      expect(screen.queryByRole("button", { name: "Shared with me" })).toBeNull();
      expect(screen.queryByRole("button", { name: "Done" })).toBeNull();
      expect(screen.queryByTestId("session-row-meta")).toBeNull();
      expect(screen.queryByTestId("session-row-updated")).toBeNull();

      // Owner and Archived stay available without grouping controls.
      fireEvent.pointerDown(screen.getByTestId("session-filter"), {
        button: 0,
        ctrlKey: false,
        pointerType: "mouse",
      });
      expect(screen.getByText("Owner")).toBeInTheDocument();
      expect(screen.queryByTestId("session-grouping-menu")).toBeNull();
      expect(screen.queryByTestId("session-property-visibility-menu")).toBeNull();
      fireEvent.keyDown(document.activeElement!, { key: "Escape" });

      // The tooltip is the plain one: no harness, no GitHub lookup.
      fireEvent.pointerEnter(screen.getByRole("link", { name: "conv_mine" }), {
        pointerType: "mouse",
      });
      const tooltip = await screen.findByTestId("session-tooltip-content");
      expect(within(tooltip).getByTestId("session-tooltip-location")).toHaveTextContent(
        "Build box",
      );
      expect(within(tooltip).queryByTestId("session-tooltip-harness")).toBeNull();
      expect(usePullRequestInfoMock).not.toHaveBeenCalled();
    },
  );

  it("puts the filter and Select on the Projects header, leaving New session on Sessions", () => {
    mockConversations(THREE_TYPE_CONVERSATIONS);
    renderGroupingSidebar();

    expect(
      screen.getAllByRole("button", { name: "Group, sort, and filter sessions" }),
    ).toHaveLength(1);
    expect(screen.getAllByRole("button", { name: "Select sessions" })).toHaveLength(1);
    const sessions = screen.getByRole("button", { name: "Sessions" }).closest("section")!;
    expect(within(sessions).queryByTestId("session-filter")).toBeNull();
    expect(within(sessions).queryByTestId("toggle-selection-mode")).toBeNull();
    expect(within(sessions).getByTestId("sessions-new-session")).toBeInTheDocument();
    const projects = screen.getByRole("button", { name: "Projects" }).closest("section")!;
    const filter = within(projects).getByTestId("session-filter");
    // Outside the hover-faded wrapper, so it never fades.
    expect(filter.closest("[data-header-controls]")).toHaveClass("absolute", "right-1");
    expect(filter.closest(".md\\:opacity-0")).toBeNull();

    fireEvent.click(within(projects).getByTestId("toggle-selection-mode"));
    expect(screen.getByRole("button", { name: "Exit selection mode" })).toBeInTheDocument();
    expect(within(projects).getByTestId("session-filter")).toBe(filter);
  });

  it("centers empty project rows with a dashed border without changing row sizing", () => {
    projectsMock.push("Alpha");
    mockConversations([]);
    renderGroupingSidebar();
    fireEvent.click(screen.getByRole("button", { name: /^Alpha/ }));

    const action = screen
      .getAllByRole("link", { name: "new session" })
      .find((link) => link.getAttribute("href") === "/?project=Alpha")!;
    const empty = action.closest(".sidebar-row")!;
    expect(empty).toHaveClass(
      "items-center",
      "text-center",
      "h-auto",
      "min-h-0",
      "px-2",
      "py-1.5",
      "md:py-1",
    );
    expect(empty).not.toHaveClass("border", "border-dashed", "border-border");
    const border = empty.firstElementChild!;
    expect(border).toHaveAttribute("aria-hidden", "true");
    expect(border).toHaveClass(
      "pointer-events-none",
      "absolute",
      "inset-0",
      "border",
      "border-dashed",
      "border-border",
    );
  });

  it("keeps the project loading placeholder at session-row height", () => {
    projectsMock.push("Alpha");
    projectSessionsLoadingRef.current = true;
    mockConversations([]);
    renderGroupingSidebar();
    fireEvent.click(screen.getByRole("button", { name: /^Alpha/ }));

    const loading = screen.getByText("Loading…");
    expect(loading.parentElement).toHaveClass("pl-6");
    expect(loading).toHaveClass(
      "sidebar-row",
      "sidebar-compact-text",
      "h-auto",
      "min-h-0",
      "w-full",
      "px-2",
      "py-1.5",
      "md:py-1",
      "justify-center",
    );
    expect(loading).not.toHaveClass("text-sm");
  });

  it("shows no loading footer under a folder's rows while its first page is in flight", () => {
    projectsMock.push("Alpha");
    projectSessionsLoadingRef.current = true;
    mockConversations([conv("conv_mine", "Claude Code", { project_id: "p_Alpha", labels: {} })]);
    renderGroupingSidebar();
    fireEvent.click(screen.getByRole("button", { name: /^Alpha/ }));

    // The folder already lists this session from the global window, so the
    // footer below it would read as a stuck fetch under a loaded list.
    expect(screen.getByText("conv_mine")).toBeInTheDocument();
    expect(screen.queryByText("Loading…")).toBeNull();
  });

  it("selects project, Shared and Sessions rows together from the Projects header", () => {
    projectsMock.push("Alpha");
    mockConversations([
      conv("conv_filed", "Claude Code", { project_id: "p_Alpha", labels: {} }),
      conv("conv_mine", "Claude Code"),
      conv("conv_shared", "Claude Code", { owner: "other@example.com" }),
    ]);
    renderGroupingSidebar();
    selectSessionFilter("all");
    fireEvent.click(screen.getByRole("button", { name: /^Alpha/ }));

    // The Projects menu no longer offers its own, folder-only selection.
    openProjectsMenu();
    expect(screen.queryByTestId("projects-select-sessions")).toBeNull();
    fireEvent.keyDown(document.activeElement!, { key: "Escape" });

    const projects = screen.getByRole("button", { name: "Projects" }).closest("section")!;
    fireEvent.click(within(projects).getByTestId("toggle-selection-mode"));
    for (const name of ["conv_filed", "conv_mine", "conv_shared"]) {
      fireEvent.click(screen.getByRole("link", { name: new RegExp(name) }));
    }
    // One bulk bar, under the Projects header, counting all three.
    expect(screen.getAllByRole("button", { name: "Exit selection mode" })).toHaveLength(1);
    expect(within(projects).getByText("3 selected")).toBeInTheDocument();
  });

  function renderNewSessionSidebar() {
    onTestFinished(resetSessionCreations);
    let navigate!: ReturnType<typeof useNavigate>;
    function Navigation() {
      navigate = useNavigate();
      return null;
    }
    const view = renderSidebarAt({
      route: "/c/conv_shared",
      features: { sidebar_grouping_ui: true, sidebar_owner_filter_all_default: true },
      children: <Navigation />,
    });
    return { navigate, refresh: () => view.setOpen(true) };
  }

  it.each(["all", "shared", "archived"])(
    "shows Mine temporarily after New session from %s",
    (start) => {
      if (start === "shared") writeSidebarOwnerFilter("shared");
      const archived = start === "archived";
      if (archived) localStorage.setItem("omnigent:session-filter", "archived-auto");
      const done = conv("conv_archived", "Claude Code", { archived: true });
      const rows = [...SHARED_AND_OWNED, done];
      mockConversations(rows);
      const { navigate, refresh } = renderNewSessionSidebar();
      const restoredRow = archived ? "conv_archived" : "conv_shared";
      expect(screen.getByText(restoredRow)).toBeInTheDocument();
      const button = start === "all" ? "sessions-new-session" : "new-chat-button";
      fireEvent.click(screen.getByTestId(button));
      expect(screen.queryByText(restoredRow)).toBeNull();
      expect(readSidebarOwnerFilter(true)).toBe(start === "shared" ? "shared" : null);
      const stored = localStorage.getItem("omnigent:session-filter");
      expect(stored).toBe(archived ? "archived-auto" : null);
      const attempt = beginSessionCreation();
      const optimistic = start === "shared";
      if (optimistic) {
        act(() => {
          useChatStore.setState({ conversationId: "temp:new" });
          navigate("/c/temp:new");
        });
        expect(screen.queryByText(restoredRow)).toBeNull();
      }
      noteSessionCreatedHere("conv_new", "First message", attempt);
      mockConversations([...rows, conv("conv_new", "Claude Code")]);
      refresh();
      act(() => navigate("/c/conv_new", { replace: optimistic }));
      expect(screen.queryByText(restoredRow)).toBeNull();
      expect(screen.getByText("conv_new")).toBeInTheDocument();
      fireEvent.click(screen.getByRole("link", { name: /conv_mine/ }));
      expect(screen.getByText(restoredRow)).toBeInTheDocument();
    },
  );

  it.each(["Back", "row click"])("restores Others on %s without sending", (action) => {
    writeSidebarOwnerFilter("shared");
    const earlier = beginSessionCreation();
    mockConversations(SHARED_AND_OWNED);
    const { navigate } = renderNewSessionSidebar();
    fireEvent.click(screen.getByTestId("sessions-new-session"));
    expect(screen.queryByText("conv_shared")).toBeNull();
    noteSessionCreatedHere("conv_mine", "Earlier message", earlier);
    if (action === "Back") act(() => navigate(-1));
    else fireEvent.click(screen.getByRole("link", { name: /conv_mine/ }));
    expect(screen.getByText("conv_shared")).toBeInTheDocument();
    expect(screen.queryByText("conv_mine")).toBeNull();
  });

  it("lists other owners' sessions in a Shared section above Sessions", () => {
    mockConversations(SHARED_AND_OWNED);
    renderGroupingSidebar();

    selectSessionFilter("all");
    const shared = screen.getByRole("button", { name: "Shared with me" }).closest("section")!;
    const sessions = screen.getByRole("button", { name: "Sessions" }).closest("section")!;
    expect(within(shared).getByText("conv_shared")).toBeInTheDocument();
    expect(within(sessions).queryByText("conv_shared")).toBeNull();
    expect(within(sessions).getByText("conv_mine")).toBeInTheDocument();
    expect(shared.compareDocumentPosition(sessions) & Node.DOCUMENT_POSITION_FOLLOWING).toBe(
      Node.DOCUMENT_POSITION_FOLLOWING,
    );

    selectSessionFilter("mine");
    expect(screen.queryByRole("button", { name: "Shared with me" })).toBeNull();

    // The Shared filter shows that section alone.
    showSharedTab();
    expect(screen.getByRole("button", { name: "Shared with me" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Sessions" })).toBeNull();
    expect(screen.queryByText("conv_mine")).toBeNull();
  });

  it("shows the Shared filter's load status in the Shared section", () => {
    mockConversations(SHARED_AND_OWNED);
    const original = useConvMock.getMockImplementation()!;
    useConvMock.mockImplementation((...args) => {
      const query = original(...args);
      if (args[4] !== "shared") return query;
      return { ...query, data: undefined, isLoading: true } as ReturnType<typeof useConversations>;
    });
    renderGroupingSidebar();

    showSharedTab();
    const shared = screen.getByRole("button", { name: "Shared with me" }).closest("section")!;
    expect(within(shared).getByRole("status")).toHaveTextContent("Loading…");
  });

  it("selects from the Shared list when it's the only list", () => {
    mockConversations(SHARED_AND_OWNED);
    renderGroupingSidebar();
    showSharedTab();

    // Shared carries the list controls (and the filter) while Projects is hidden.
    const shared = screen.getByRole("button", { name: "Shared with me" }).closest("section")!;
    expect(within(shared).getByTestId("sessions-new-session")).toBeInTheDocument();
    expect(screen.getByTestId("session-filter")).toBeInTheDocument();
    fireEvent.click(within(shared).getByRole("button", { name: "Select sessions" }));
    fireEvent.click(screen.getByRole("link", { name: /conv_shared/ }));
    expect(screen.getByText("1 selected")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Exit selection mode" })).toBeInTheDocument();
  });

  it("keeps Load more while the Shared section is expanded", () => {
    useConvMock.mockImplementation(
      () =>
        ({
          data: {
            pages: [
              {
                data: SHARED_AND_OWNED,
                first_id: SHARED_AND_OWNED[0]!.id,
                last_id: SHARED_AND_OWNED[1]!.id,
                has_more: true,
              },
            ],
            pageParams: [undefined],
          },
          isLoading: false,
          isError: false,
          error: null,
          fetchNextPage: vi.fn(),
          hasNextPage: true,
          isFetchingNextPage: false,
        }) as unknown as ReturnType<typeof useConversations>,
    );
    renderGroupingSidebar();
    selectSessionFilter("all");

    // A next page can add shared rows too, so a collapsed Sessions list alone
    // mustn't stall pagination; collapsing Shared as well does.
    fireEvent.click(screen.getByRole("button", { name: "Sessions" }));
    expect(screen.getByRole("button", { name: "Load more" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Shared with me" }));
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
  });

  it.each(["first-class", "legacy"])(
    "shows owned archived %s project members only, then restores live members",
    (membership) => {
      projectsMock.push("Alpha", "Empty");
      const filed =
        membership === "first-class"
          ? { project_id: "p_Alpha" }
          : { project_id: "p_Alpha", labels: {} };
      const live = conv("live_filed", "Claude Code", filed);
      const archived = conv("archived_filed", "Claude Code", {
        ...filed,
        archived: true,
        labels: { ...("labels" in filed ? filed.labels : {}), [PINNED_LABEL_KEY]: "1" },
      });
      seedPins(["archived_filed"]);
      const unfiled = conv("archived_unfiled", "Claude Code", { archived: true });
      const shared = conv("archived_shared", "Claude Code", {
        ...filed,
        archived: true,
        owner: "other@example.com",
      });
      mockConversations([live, archived, unfiled, shared]);
      // Folder pages can contain members outside the global archived window.
      const older = conv("older_archived_filed", "Claude Code", { ...filed, archived: true });
      const original = useConvMock.getMockImplementation()!;
      useConvMock.mockImplementation((...args) =>
        args[4] === "archived"
          ? ({
              ...original(...args),
              data: {
                pages: [{ data: [archived, unfiled, shared], has_more: false }],
                pageParams: [undefined],
              },
            } as ReturnType<typeof useConversations>)
          : original(...args),
      );
      projectSessionsMock.current.Alpha = [live];
      const view = renderGroupingSidebar();
      fireEvent.click(screen.getByRole("button", { name: "Alpha" }));
      expect(screen.getByText("live_filed")).toBeInTheDocument();

      projectSessionsMock.current.Alpha = [archived, older, shared];
      selectSessionFilter("archived");
      const folder = screen.getByRole("button", { name: "Alpha" }).closest("section")!;
      const sessions = screen.getByRole("button", { name: "Sessions" }).closest("section")!;
      expect(within(folder).getByText("archived_filed")).toBeInTheDocument();
      expect(within(folder).getByText("older_archived_filed")).toBeInTheDocument();
      expect(within(folder).queryByText("archived_shared")).toBeNull();
      expect(screen.queryByText("live_filed")).toBeNull();
      expect(within(sessions).getByText("archived_unfiled")).toBeInTheDocument();
      expect(within(sessions).queryByText("archived_filed")).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: "Empty" }));
      expect(screen.getByText("No archived sessions")).toBeInTheDocument();
      expect(
        within(screen.getByRole("button", { name: "Empty" }).closest("section")!).queryByRole(
          "link",
          { name: "new session" },
        ),
      ).toBeNull();

      projectSessionsMock.current.Alpha = [live];
      selectSessionFilter("mine");
      expect(within(folder).getByText("live_filed")).toBeInTheDocument();
      expect(screen.queryByText("archived_filed")).toBeNull();
      view.unmount();
    },
  );

  it("keeps a shared session with a colliding project label in the Shared list", () => {
    projectsMock.push("Alpha");
    mockConversations([
      conv("conv_owned", "Claude Code", { project_id: "p_Alpha", labels: {} }),
      conv("conv_shared_alpha", "Claude Code", {
        owner: "other@example.com",
        project_id: "p_Alpha",
        labels: {},
      }),
    ]);
    renderGroupingSidebar();

    selectSessionFilter("all");
    const shared = screen.getByRole("button", { name: "Shared with me" }).closest("section")!;
    expect(within(shared).getByText("conv_shared_alpha")).toBeInTheDocument();
    expect(screen.queryByText("conv_owned")).toBeNull(); // in the collapsed Alpha folder
  });

  // Server-owned labels on the session an automation's run created.
  const RUN_LABELS = {
    "omnigent.scheduled_task_origin": "st_1",
    "omnigent.scheduled_task_initial_run": "run_1",
  };
  const ALICE = "alice@example.com";
  const SHARED_RUNS = [
    // Alice filed her automation's runs into her own project.
    conv("conv_shared_run", "Claude Code", {
      owner: ALICE,
      project_id: "p_Alpha",
      labels: { ...RUN_LABELS },
    }),
    conv("conv_shared_launch", "Claude Code", {
      owner: ALICE,
      labels: { "omnigent.scheduled_task_launch": "st_1" },
    }),
    // A fork keeps the origin but drops the initial run, so it's an ordinary share.
    conv("conv_shared_fork", "Claude Code", {
      owner: ALICE,
      labels: { "omnigent.scheduled_task_origin": "st_1" },
    }),
    conv("conv_shared_other", "Claude Code", { owner: ALICE }),
  ];
  const automationFolder = () =>
    screen.getByRole("button", { name: /^Omnigent Automation/ }).closest("section")!;
  // Each scope serves only its own rows, as the server splits them.
  const mockScopedConversations = (rows: Conversation[]) => {
    mockConversations(rows);
    const original = useConvMock.getMockImplementation()!;
    useConvMock.mockImplementation((...args) =>
      args[4] === "mine" || args[4] === "shared"
        ? conversationPage(rows.filter((row) => Boolean(row.owner) === (args[4] === "shared")))
        : original(...args),
    );
  };

  it("files other users' automation runs in the viewer's Omnigent Automation folder", () => {
    projectsMock.push("Alpha", "Omnigent Automation");
    mockScopedConversations([
      conv("conv_own_run", "Claude Code", {
        project_id: "p_Omnigent Automation",
        labels: { ...RUN_LABELS },
      }),
      ...SHARED_RUNS,
    ]);
    renderGroupingSidebar();
    selectSessionFilter("all");
    fireEvent.click(screen.getByRole("button", { name: /^Omnigent Automation/ }));
    fireEvent.click(screen.getByRole("button", { name: "Alpha" }));

    const folder = automationFolder();
    const alpha = screen.getByRole("button", { name: "Alpha" }).closest("section")!;
    const shared = screen.getByRole("button", { name: "Shared with me" }).closest("section")!;
    for (const id of ["conv_own_run", "conv_shared_run", "conv_shared_launch"]) {
      expect(within(folder).getByText(id)).toBeInTheDocument();
      expect(within(shared).queryByText(id)).toBeNull();
    }
    expect(within(alpha).queryByText("conv_shared_run")).toBeNull();
    for (const id of ["conv_shared_fork", "conv_shared_other"]) {
      expect(within(shared).getByText(id)).toBeInTheDocument();
      expect(within(folder).queryByText(id)).toBeNull();
    }
    // A shared run stays on one line with the people icon; the viewer's own run has neither.
    const sharedRow = within(folder).getByText("conv_shared_run").closest("li")!;
    expect(within(sharedRow).queryByTestId("session-row-meta")).toBeNull();
    expect(within(sharedRow).getByRole("img", { name: "Shared with you" })).toBeInTheDocument();
    const ownRow = within(folder).getByText("conv_own_run").closest("li")!;
    expect(within(ownRow).queryByTestId("session-row-meta")).toBeNull();
    expect(within(ownRow).queryByRole("img", { name: /^Shared with/ })).toBeNull();
    // Filing stays the owner's: a shared run offers no Move to project.
    fireEvent.pointerDown(within(sharedRow).getByTestId("conversation-actions"), { button: 0 });
    expect(
      screen.queryByTestId("mark-unread-conversation") ??
        screen.getByTestId("mark-read-conversation"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("move-to-project")).toBeNull();
    fireEvent.keyDown(document.activeElement ?? document.body, { key: "Escape" });

    // My sessions files the shared runs there too, once each, and lists no other share.
    selectSessionFilter("mine");
    for (const id of ["conv_own_run", "conv_shared_run", "conv_shared_launch"]) {
      expect(within(automationFolder()).getByText(id)).toBeInTheDocument();
      expect(screen.getAllByText(id)).toHaveLength(1);
    }
    expect(screen.queryByText("conv_shared_fork")).toBeNull();
    expect(screen.queryByText("conv_shared_other")).toBeNull();
    // The Shared filter lists them all, flat.
    showSharedTab();
    for (const run of SHARED_RUNS) expect(screen.getByText(run.id)).toBeInTheDocument();
  });

  it("names a shared run's own project in the automation folder when Project is shown", () => {
    localStorage.setItem("omnigent:sidebar-view", JSON.stringify({ show: ["project"] }));
    projectsMock.push("Alpha", "Omnigent Automation");
    mockScopedConversations([
      conv("conv_own_run", "Claude Code", {
        project_id: "p_Omnigent Automation",
        labels: { ...RUN_LABELS },
      }),
      ...SHARED_RUNS,
    ]);
    renderGroupingSidebar();
    selectSessionFilter("all");
    fireEvent.click(screen.getByRole("button", { name: /^Omnigent Automation/ }));
    const meta = (id: string) =>
      within(within(automationFolder()).getByText(id).closest("li")!).queryByTestId(
        "session-row-meta",
      );
    // Alice filed this run in her Alpha, not in this folder, so the row names Alpha.
    expect(meta("conv_shared_run")).toHaveTextContent(/^Alpha$/);
    // The viewer's own run is filed here, under the folder's name already.
    expect(meta("conv_own_run")).toBeNull();
  });

  it("shows the folder where the viewer's project will go until they have it", () => {
    projectsMock.push("Alpha", "Zeta");
    mockScopedConversations(SHARED_RUNS);
    const view = renderGroupingSidebar();
    selectSessionFilter("all");
    const folderNames = () =>
      screen
        .getAllByRole("button", { name: /^(Alpha|Zeta|Omnigent Automation)/ })
        .map((button) => button.textContent);
    expect(folderNames()).toEqual(["Alpha", "Omnigent Automation", "Zeta"]);
    // Nothing to rename, delete or start a session in: it isn't a project yet.
    expect(
      screen.queryByRole("button", { name: "Project actions for Omnigent Automation" }),
    ).toBeNull();
    expect(screen.queryByRole("button", { name: "New session in Omnigent Automation" })).toBeNull();
    fireEvent.doubleClick(screen.getByRole("button", { name: /^Omnigent Automation/ }));
    expect(screen.queryByTestId("rename-project-inline-input")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /^Omnigent Automation/ }));
    expect(within(automationFolder()).getByText("conv_shared_run")).toBeInTheDocument();

    // The viewer's own first automation creates the project, which takes its place.
    projectsMock.splice(1, 0, "Omnigent Automation");
    view.refresh();
    expect(folderNames()).toEqual(["Alpha", "Omnigent Automation", "Zeta"]);
    expect(within(automationFolder()).getByText("conv_shared_run")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Project actions for Omnigent Automation" }),
    ).toBeInTheDocument();

    // My sessions shows it too, while a pinned run stays in Pinned.
    projectsMock.splice(1, 1);
    seedPins(["conv_shared_launch"]);
    view.refresh();
    selectSessionFilter("mine");
    expect(folderNames()).toEqual(["Alpha", "Omnigent Automation", "Zeta"]);
    expect(within(automationFolder()).getByText("conv_shared_run")).toBeInTheDocument();
    const pinned = screen.getByText("Pinned").closest("section")!;
    expect(within(pinned).getByText("conv_shared_launch")).toBeInTheDocument();
    expect(screen.getAllByText("conv_shared_launch")).toHaveLength(1);

    // Without a shared run to file, there is no placeholder.
    mockScopedConversations([SHARED_RUNS[2]!, SHARED_RUNS[3]!]);
    view.refresh();
    expect(screen.queryByRole("button", { name: /^Omnigent Automation/ })).toBeNull();
    selectSessionFilter("all");
    expect(screen.queryByRole("button", { name: /^Omnigent Automation/ })).toBeNull();
  });

  it("files no shared runs on My sessions when it doesn't load shared sessions", () => {
    projectsMock.push("Alpha");
    mockScopedConversations(SHARED_RUNS);
    const view = renderGroupingSidebar({ ...sidebarConfig, inboxIncludesShared: false });
    selectSessionFilter("mine");
    expect(screen.queryByRole("button", { name: /^Omnigent Automation/ })).toBeNull();
    expect(screen.queryByText("conv_shared_run")).toBeNull();

    // Nor from the folder's own page, and the shared scope stays unfetched.
    projectsMock.push("Omnigent Automation");
    projectSessionsMock.current["Omnigent Automation"] = [SHARED_RUNS[1]!];
    view.refresh();
    fireEvent.click(screen.getByRole("button", { name: /^Omnigent Automation/ }));
    expect(within(automationFolder()).queryByText("conv_shared_launch")).toBeNull();
    expect(automationFolder()).toHaveTextContent("No sessions");
    const sharedScopeCalls = useConvMock.mock.calls.filter((args) => args[4] === "shared");
    expect(sharedScopeCalls.some((args) => (args[2] as { enabled?: boolean }).enabled)).toBe(false);
  });
});

it.each(["default", "updated", "shared"])(
  "keeps import status on the first list heading in the %s view",
  (view) => {
    localStorage.setItem(
      "omnigent:sidebar-view",
      JSON.stringify({ grouping: view === "updated" ? "updated" : "default" }),
    );
    mockConversations([
      conv("owned", "Claude Code", { updated_at: Date.now() / 1000 }),
      conv("shared", "Claude Code", { owner: "other@example.com", status: "idle" }),
    ]);
    useSessionImportStore.setState({ importing: true, importedCount: 35 });
    try {
      renderGroupingSidebar();
      if (view === "shared") showSharedTab();
      const title =
        view === "updated" ? "Updated today" : view === "shared" ? "Shared with me" : "Sessions";
      const status = screen.getByTestId("sidebar-import-progress");
      expect(screen.getByRole("heading", { name: new RegExp(title) })).toContainElement(status);
      expect(status).toHaveTextContent("Importing (35)");
      fireEvent.click(screen.getByRole("button", { name: title }));
      expect(status).toBeVisible();
      expect(status.closest("button")).toBeNull();
    } finally {
      useSessionImportStore.setState({ importing: false, importedCount: 0 });
    }
  },
);
