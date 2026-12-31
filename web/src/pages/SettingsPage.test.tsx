// Tests for the Settings content panel. The section nav lives in the sidebar
// card (see settingsNav); the page renders only the section named by the URL.
// Covers the Appearance theme picker, the auth-gated Account section, and the
// Archived sessions list (which moved here out of the sidebar).

import { Fragment, type ReactNode } from "react";
import userEvent from "@testing-library/user-event";
import { EmbeddedProvider } from "@/lib/embedded";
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
import userEvent from "@testing-library/user-event";
import { Link, MemoryRouter, useLocation } from "react-router-dom";
import type * as IdentityApi from "@/lib/identity";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import { toast } from "sonner";
import { TooltipProvider } from "@/components/ui/tooltip";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { Conversation } from "@/hooks/useConversations";
import { BACKGROUND_SESSION_TITLES_STORAGE_KEY } from "@/lib/backgroundSessionTitlesPreferences";
import { OPEN_SUBAGENTS_IN_PANEL_STORAGE_KEY } from "@/lib/subagentPanelPreferences";
import { HOLD_NOTIFICATIONS_FOR_BACKGROUND_WORK_STORAGE_KEY } from "@/lib/backgroundWorkNotifications";
import {
  PROJECT_KANBAN_BOARD_STORAGE_KEY,
  PROJECT_KANBAN_NESTED_CARDS_STORAGE_KEY,
} from "@/lib/projectKanbanPreferences";
import { reloadThemePalette } from "@/store/themePalette";
import { fetchDatabricksStatus } from "@/lib/databricksIntegration";
import { fetchGithubStatus } from "@/lib/githubIntegration";
import {
  useProjectFolderCollapse,
  useProjectFolderPageSize,
} from "@/lib/projectFolderPaginationPreferences";
import { readSessionWorkspaceState, writeSessionWorkspaceState } from "@/lib/sessionWorkspaceState";
import * as host from "@/lib/host";
import * as adminView from "@/lib/adminView";
import { SERVER_INFO_OFFLINE_FALLBACK } from "@/lib/bootCapabilities";
import { UPDATE_MODE_ENTRY } from "@/pages/settings/search/catalog/updates";
import { settingsDescriptionId } from "@/pages/settings/search/settingsControl";
import { useSettingsAvailability } from "@/pages/settings/search/useSettingsAvailability";
import { UI_FONT_SIZE_MOBILE_QUERY } from "@/lib/uiFontPreferences";
import {
  CODE_BLOCK_WORD_WRAP_STORAGE_KEY,
  useCodeBlockWordWrap,
  writeCodeBlockWordWrap,
} from "@/lib/codeWrapPreferences";
import {
  readTerminalClipboardPreference,
  writeTerminalClipboardPreference,
} from "@/lib/terminalClipboardPreferences";
import type { ElectronUpdateBridge, UpdateConfig, UpdateStatus } from "@/lib/nativeBridge";
import { useSwipeActions } from "@/lib/swipeActionPreferences";

const mocks = vi.hoisted(() => ({
  setTheme: vi.fn(),
  theme: "system" as string,
  isEmbedded: false,
  archiveMutate: vi.fn(),
  deleteMutate: vi.fn(),
  bulkArchiveMutate: vi.fn(),
  bulkDeleteMutate: vi.fn(),
  accountsEnabled: true,
  importSessionsPanel: vi.fn(() => null),
  enabledConnections: [] as string[],
  archiveWorktreeCleanup: false,
  // login_url: non-null for any sign-in mode (accounts OR OIDC), null in
  // header mode. Gates the Account section.
  loginUrl: "/login" as string | null,
  // single_user: explicit single-user marker; false for accounts/OIDC/
  // multi-user-header. Gates the settings-route single-user redirect.
  singleUser: false,
  adminViewSupported: true as boolean | undefined,
  bootFallback: false,
  sessionTitleInstructions: false,
  defaultSystemPrompt: false,
  projectKanban: false,
  floatingComposer: false,
  workspaceSidebarV2: false,
  chromeBrowser: false,
  githubReadBudget: false,
  nestedAgents: false,
  advisorAvailable: false,
  authenticatedFetch: vi.fn(),
  // Identity from the mode-agnostic `/v1/me` probe (resolveIdentity returns
  // the id, getCurrentIsAdmin the flag). null → unauthenticated.
  me: { id: "alice", is_admin: false } as { id: string; is_admin: boolean } | null,
  effectiveAdmin: undefined as boolean | undefined,
  conversations: [] as Conversation[],
  conversationQuery: vi.fn(),
  // Optional multi-page dataset (array of per-page row arrays) for pagination
  // tests. When unset the mock serves a single page of `conversations`.
  pages: undefined as Conversation[][] | undefined,
  // Picker options come from useArchivedProjectNames (a dedicated scan), not
  // from the loaded rows — so tests set them independently of `conversations`.
  projectNames: [] as string[],
  hasNextPage: false,
  fetchNextPage: vi.fn(),
  // The search text each list fetch was keyed by, kept apart from conversationQuery.
  conversationSearch: vi.fn(),
  listError: false,
  listLoading: false,
  nextPageError: false,
  refetch: vi.fn(),
  archiveFails: false,
  // When set, unarchive requests settle only once this resolves.
  archiveGate: null as Promise<void> | null,
}));

vi.mock("next-themes", () => ({
  useTheme: () => ({
    theme: mocks.theme,
    systemTheme: "light",
    resolvedTheme: mocks.theme === "dark" ? "dark" : "light",
    setTheme: mocks.setTheme,
  }),
}));
vi.mock("@/lib/CapabilitiesContext", () => ({
  useServerInfo: () =>
    mocks.bootFallback
      ? SERVER_INFO_OFFLINE_FALLBACK
      : {
          accounts_enabled: mocks.accountsEnabled,
          login_url: mocks.loginUrl,
          user_directory_available: true,
          single_user: mocks.singleUser,
          admin_view: mocks.adminViewSupported,
          sibling_sessions: mocks.nestedAgents,
          enabled_connections: mocks.enabledConnections,
          archive_worktree_cleanup: mocks.archiveWorktreeCleanup,
          session_title_instructions: mocks.sessionTitleInstructions,
          proactive_agent_available: mocks.advisorAvailable,
          features: {
            project_kanban: mocks.projectKanban,
            default_system_prompt: mocks.defaultSystemPrompt,
            floating_composer: mocks.floatingComposer,
            workspace_sidebar_v2: mocks.workspaceSidebarV2,
            chrome_browser: mocks.chromeBrowser,
            github_read_budget: mocks.githubReadBudget,
          },
        },
}));
vi.mock("@/lib/githubIntegration", () => ({
  fetchGithubStatus: vi.fn(async () => ({ connected: false, login: null, install_url: null })),
  beginGithubConnect: vi.fn(),
  disconnectGithub: vi.fn(),
}));
vi.mock("@/lib/databricksIntegration", () => ({
  fetchDatabricksStatus: vi.fn(async () => ({
    enabled: true,
    connected: false,
    workspace_host: null,
    databricks_user: null,
  })),
  beginDatabricksConnect: vi.fn(),
  disconnectDatabricks: vi.fn(),
}));
vi.mock("@/components/SessionTitleInstructionsControl", () => ({
  SessionTitleInstructionsControl: () => <div data-testid="mock-session-title-instructions" />,
  DefaultSystemPromptControl: () => <div data-testid="mock-default-system-prompt" />,
}));
vi.mock("@/shell/ImportSessionsPanel", () => ({
  ImportSessionsPanel: mocks.importSessionsPanel,
}));
vi.mock("@/lib/accountsApi", () => ({
  logout: vi.fn(),
  changePassword: vi.fn(),
}));
const identityUpdates = vi.hoisted(() => new Set<() => void>());

vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityApi>()),
  authenticatedFetch: (...args: unknown[]) => mocks.authenticatedFetch(...args),
  resolveIdentity: () => Promise.resolve(mocks.me?.id ?? null),
  getCurrentIsAdmin: () => mocks.effectiveAdmin ?? mocks.me?.is_admin ?? false,
  getCurrentAdminEligibility: () => mocks.me?.is_admin ?? false,
  getCurrentUserId: () => mocks.me?.id ?? null,
  subscribeIdentity: (listener: () => void) => {
    identityUpdates.add(listener);
    return () => identityUpdates.delete(listener);
  },
}));
vi.mock("@/hooks/useConversations", async () => {
  // A stateful mock that emulates useInfiniteQuery pagination: it tracks how
  // many pages are "loaded" and reveals the next on fetchNextPage, so a click
  // on "Load more" re-renders with more rows (as the real hook would).
  const { useState } = await import("react");
  return {
    // The Archived view drives the visible list from this hook; filter on the
    // fourth (`project`) arg so the mock mirrors the server-side ?project=
    // scoping.
    useConversations: (
      searchQuery?: string,
      includeArchived?: boolean,
      _options?: unknown,
      project?: string,
      visibility?: "mine" | "shared" | "archived",
    ) => {
      mocks.conversationQuery({ includeArchived, project, visibility });
      mocks.conversationSearch(searchQuery);
      // `mocks.pages` (array of per-page row arrays) drives multi-page tests;
      // otherwise serve a single page of `mocks.conversations`.
      const source = mocks.pages ?? [mocks.conversations];
      const [shown, setShown] = useState(1);
      // Approximates the server's case-insensitive ?search_query= match using titles only.
      const matches = (c: Conversation) =>
        !searchQuery || (c.title ?? "").toLowerCase().includes(searchQuery.toLowerCase());
      // A failed fetch keeps the pages already loaded, as useInfiniteQuery does.
      const pages = source.slice(0, shown).map((rows) => ({
        data: rows.filter((c) => (!project || c.project_id === `project-${project}`) && matches(c)),
      }));
      return {
        data: mocks.listLoading ? undefined : { pages },
        isLoading: mocks.listLoading,
        isError: mocks.listError || mocks.nextPageError,
        isFetchNextPageError: mocks.nextPageError,
        refetch: mocks.refetch,
        hasNextPage: shown < source.length || mocks.hasNextPage,
        isFetchingNextPage: false,
        fetchNextPage: () => {
          mocks.fetchNextPage();
          setShown((n) => Math.min(n + 1, source.length));
        },
      };
    },
    // Picker options are sourced from this dedicated scan, decoupled from the
    // loaded rows so archived-only projects on later pages still appear.
    useArchivedProjectNames: () => ({ data: mocks.projectNames }),
    useLeaveSession: () => ({ mutate: vi.fn(), isPending: false }),
    // Only mutateAsync: per-call mutate callbacks never run in the app, because the
    // unarchived row unmounts before the request settles.
    useArchiveConversation: () => ({
      mutateAsync: async (vars: { id: string; archived: boolean }) => {
        mocks.archiveMutate(vars);
        await mocks.archiveGate;
        if (mocks.archiveFails) throw new Error("PATCH failed");
        return { id: vars.id, archived: vars.archived, updated_at: 1 };
      },
      isPending: false,
    }),
    useStopAndDeleteConversation: () => ({ mutate: mocks.deleteMutate, isPending: false }),
    useBulkArchiveConversations: () => ({
      mutate: mocks.bulkArchiveMutate,
      isPending: false,
      isError: false,
    }),
    useBulkDeleteConversations: () => ({
      mutate: mocks.bulkDeleteMutate,
      isPending: false,
      isError: false,
    }),
  };
});
// Stub remaining Radix selects for jsdom, forwarding each trigger's test ID to the native select.
vi.mock("@/components/ui/select", async () => {
  const { Children, isValidElement } = await import("react");
  const SelectTrigger = ({ children }: { children?: ReactNode }) => children;
  const Select = ({
    value,
    onValueChange,
    disabled,
    children,
  }: {
    value: string;
    onValueChange: (v: string) => void;
    disabled?: boolean;
    children: ReactNode;
  }) => {
    const kids = Children.toArray(children);
    const trigger = kids.find((c) => isValidElement(c) && c.type === SelectTrigger);
    const triggerProps: Record<string, unknown> =
      isValidElement(trigger) && trigger.props && typeof trigger.props === "object"
        ? (trigger.props as Record<string, unknown>)
        : {};
    const stringProp = (name: string) =>
      typeof triggerProps[name] === "string" ? triggerProps[name] : undefined;
    return (
      <select
        data-testid={stringProp("data-testid")}
        aria-label={stringProp("aria-label")}
        aria-labelledby={stringProp("aria-labelledby")}
        value={value}
        disabled={disabled}
        onChange={(e) => onValueChange(e.target.value)}
      >
        {kids.filter((c) => !(isValidElement(c) && c.type === SelectTrigger))}
      </select>
    );
  };
  return {
    Select,
    SelectTrigger,
    SelectValue: () => null,
    SelectContent: ({ children }: { children: ReactNode }) => children,
    SelectItem: ({ value, children }: { value: string; children: ReactNode }) => (
      <option value={value}>{children}</option>
    ),
  };
});
// The admin management surfaces are lazy-loaded and own heavy data layers of
// their own; stub them so these tests only assert SettingsPage's section
// routing (that /settings/members and /settings/policies render the right one).
vi.mock("@/pages/MembersPage", () => ({
  MembersPage: () => <div>members-page-stub</div>,
}));
vi.mock("@/pages/PoliciesPage", () => ({
  PoliciesPage: () => <div>policies-page-stub</div>,
}));
vi.mock("@/pages/AdminGeneralPage", () => ({
  AdminGeneralPage: () => <div>admin-general-page-stub</div>,
}));
vi.mock("@/components/McpRegistry", () => ({
  McpRegistryConnections: () => <div>mcp-accounts-stub</div>,
}));

import { SettingsPage } from "./SettingsPage";

function conv(id: string, partial: Partial<Conversation> = {}): Conversation {
  return {
    id,
    object: "conversation",
    title: id,
    created_at: 0,
    updated_at: 0,
    labels: {},
    permission_level: null,
    ...partial,
  };
}

/** Another swipe-actions subscriber, standing in for the sidebar rows that stay mounted. */
function SwipeActionsProbe() {
  const { left, right } = useSwipeActions();
  return <span data-testid="swipe-actions-probe">{`${left}/${right}`}</span>;
}

/** Exposes the router location so navigation assertions read the real URL. */
function LocationProbe() {
  return <span data-testid="location">{useLocation().pathname}</span>;
}

/** Whether Settings search offers the Admin view row, read beside the page that shows it. */
function AdminViewSearchProbe() {
  return (
    <span data-testid="search-offers-admin-view">
      {String(useSettingsAvailability().adminView)}
    </span>
  );
}

/** Search offers Admin view exactly where the page shows its switch. */
function expectSearchToMatchAdminViewSwitch() {
  const shown = screen.queryByRole("switch", { name: "Admin view" }) !== null;
  expect(screen.getByTestId("search-offers-admin-view")).toHaveTextContent(String(shown));
}

function renderPage(path = "/settings", extra?: ReactNode) {
  // The Appearance section lists the agent catalog (picker visibility), so the
  // page needs a query client like it has in the real app. Retries off so a
  // failed fetch surfaces as an empty list instead of hanging the test.
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const Embed = mocks.isEmbedded ? EmbeddedProvider : Fragment;
  return render(
    <QueryClientProvider client={queryClient}>
      <TooltipProvider>
        <Embed>
          <MemoryRouter initialEntries={[path]}>
            <SettingsPage />
            <LocationProbe />
            <AdminViewSearchProbe />
            {extra}
          </MemoryRouter>
        </Embed>
      </TooltipProvider>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  identityUpdates.clear();
  mocks.setTheme.mockReset();
  mocks.archiveMutate.mockReset();
  mocks.deleteMutate.mockReset();
  mocks.bulkArchiveMutate.mockReset();
  mocks.bulkDeleteMutate.mockReset();
  mocks.fetchNextPage.mockReset();
  mocks.conversationQuery.mockReset();
  mocks.theme = "system";
  mocks.isEmbedded = false;
  mocks.accountsEnabled = true;
  mocks.adminViewSupported = true;
  mocks.bootFallback = false;
  mocks.sessionTitleInstructions = false;
  mocks.defaultSystemPrompt = false;
  mocks.projectKanban = false;
  mocks.chromeBrowser = false;
  mocks.githubReadBudget = false;
  mocks.floatingComposer = false;
  mocks.workspaceSidebarV2 = false;
  mocks.nestedAgents = false;
  mocks.advisorAvailable = false;
  mocks.authenticatedFetch.mockReset();
  mocks.importSessionsPanel.mockClear();
  mocks.enabledConnections = [];
  mocks.archiveWorktreeCleanup = false;
  mocks.loginUrl = "/login";
  mocks.me = { id: "alice", is_admin: false };
  mocks.effectiveAdmin = undefined;
  mocks.conversations = [];
  mocks.pages = undefined;
  mocks.projectNames = [];
  mocks.hasNextPage = false;
  mocks.conversationSearch.mockReset();
  mocks.listError = false;
  mocks.listLoading = false;
  mocks.nextPageError = false;
  mocks.archiveFails = false;
  mocks.archiveGate = null;
  mocks.refetch.mockReset();
  delete (window as unknown as Record<string, unknown>).omnigentDesktop;
});

/** Records what the page sends the host's analytics sink, until the test ends. */
function recordAnalytics(): host.OmnigentAnalyticsEvent[] {
  const events: host.OmnigentAnalyticsEvent[] = [];
  host.setOmnigentHostConfig({ analytics: (event) => events.push(event) });
  onTestFinished(() => host.setOmnigentHostConfig({}));
  return events;
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  // Reset the font-size preference + applied desktop size so the Appearance
  // tests don't leak state into each other.
  localStorage.clear();
  document.documentElement.style.removeProperty("--desktop-ui-font-size");
  // The palette picker sets data-theme on <html>; clear it so a palette
  // selected in one test doesn't leak into the next.
  document.documentElement.removeAttribute("data-theme");
  document.documentElement.removeAttribute("data-custom-translucent-sidebar");
  document.documentElement.removeAttribute("data-full-width-chat");
  for (const property of Array.from(document.documentElement.style)) {
    if (property.startsWith("--custom-")) document.documentElement.style.removeProperty(property);
  }
  delete (window as unknown as Record<string, unknown>).omnigentDesktop;
});

describe("Keyboard shortcuts", () => {
  it("offers a search field, and lets Settings search reveal every row", () => {
    renderPage("/settings/shortcuts");

    expect(screen.getByRole("heading", { name: "Keyboard shortcuts" })).toBeTruthy();
    expect(screen.getAllByRole("searchbox", { name: "Search shortcuts" })).toHaveLength(1);
    const row = (label: string) => screen.getByText(label, { selector: "span" }).closest("li");
    expect(row("Open command palette")?.getAttribute("data-settings-item")).toBe(
      "shortcut.palette.commands",
    );
    expect(row("Stop response")?.getAttribute("data-settings-item")).toBe("shortcut.response.stop");
  });
});

describe("Import sessions", () => {
  it("keeps session imports without the legacy Harness imports section", () => {
    renderPage("/settings/import");

    expect(screen.getByRole("heading", { name: "Import from a machine" })).toBeTruthy();
    expect(mocks.importSessionsPanel).toHaveBeenCalled();
    expect(screen.queryByRole("heading", { name: "Harness imports" })).toBeNull();
  });
});

describe("Omni Advisor", () => {
  it("shows a settings load failure with a retry instead of dropping the switch", async () => {
    mocks.advisorAvailable = true;
    mocks.authenticatedFetch.mockRejectedValueOnce(new Error("offline")).mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          workspace_enabled: true,
          user_enabled: true,
          enabled: true,
          can_manage_workspace: false,
        }),
        { status: 200 },
      ),
    );
    renderPage();

    const group = await screen.findByTestId("settings-group-proactive-agent");
    expect(await within(group).findByRole("alert")).toHaveTextContent(
      "Couldn’t load Omni Advisor settings.",
    );
    expect(within(group).queryByRole("switch")).toBeNull();

    fireEvent.click(within(group).getByRole("button", { name: "Retry" }));
    expect(await within(group).findByRole("switch", { name: "Omni Advisor" })).toBeChecked();
    expect(mocks.authenticatedFetch).toHaveBeenCalledTimes(2);
  });
});

describe("MCP settings", () => {
  it("renders configured MCP accounts at their own URL", () => {
    mocks.enabledConnections = ["mcp"];
    renderPage("/settings/mcp");
    expect(screen.getByText("mcp-accounts-stub")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "MCP" })).toBeInTheDocument();
  });

  it("explains a deep link when MCP is not configured", () => {
    renderPage("/settings/mcp");
    expect(screen.getByText("MCP services are not configured on this server.")).toBeInTheDocument();
    expect(screen.queryByText("mcp-accounts-stub")).not.toBeInTheDocument();
  });
});

const DEFAULT_UPDATE_CONFIG: UpdateConfig = {
  mode: "default",
  autoInstall: true,
  skippedVersion: null,
};

function installUpdateBridge(config: UpdateConfig = DEFAULT_UPDATE_CONFIG) {
  let onStatus: Parameters<ElectronUpdateBridge["onStatus"]>[0] | null = null;
  const unsubscribe = vi.fn();
  const bridge: ElectronUpdateBridge = {
    getConfig: vi.fn().mockResolvedValue(config),
    getStatus: vi.fn().mockResolvedValue({ state: "idle" }),
    check: vi.fn().mockResolvedValue(undefined),
    download: vi.fn().mockResolvedValue(undefined),
    installNow: vi.fn().mockResolvedValue(undefined),
    setConfig: vi.fn().mockImplementation((patch: Partial<UpdateConfig>) =>
      Promise.resolve({
        ...config,
        ...patch,
      }),
    ),
    onStatus: vi.fn((cb) => {
      onStatus = cb;
      return unsubscribe;
    }),
  };
  (window as unknown as Record<string, unknown>).omnigentDesktop = {
    kind: "electron",
    setBadgeCount: vi.fn(),
    notify: vi.fn(),
    updates: bridge,
  };
  return {
    bridge,
    emitStatus: (status: UpdateStatus) => onStatus?.(status),
    unsubscribe,
  };
}

describe("SettingsPage", () => {
  it.each([
    { supported: false, enabled: true, bootFallback: false },
    { supported: false, enabled: false, bootFallback: false },
    { supported: undefined, enabled: true, bootFallback: false },
    { supported: undefined, enabled: false, bootFallback: true },
  ])(
    "hides admin view with support=$supported, preference=$enabled, boot=$bootFallback",
    ({ supported, enabled, bootFallback }) => {
      mocks.me = { id: "admin", is_admin: true };
      mocks.adminViewSupported = supported;
      mocks.bootFallback = bootFallback;
      if (!enabled) document.cookie = "omnigent_admin_view=off; Path=/";
      try {
        renderPage("/settings/general");
        expect(screen.queryByRole("switch", { name: "Admin view" })).toBeNull();
        expectSearchToMatchAdminViewSwitch();
      } finally {
        document.cookie = "omnigent_admin_view=; Max-Age=0; Path=/";
      }
    },
  );

  it("hides admin view in a workspace while on", () => {
    mocks.me = { id: "admin", is_admin: true };
    vi.spyOn(host, "isDatabricksWorkspace").mockReturnValue(true);
    renderPage("/settings/general");
    expect(screen.queryByRole("switch", { name: "Admin view" })).toBeNull();
    expectSearchToMatchAdminViewSwitch();
  });

  it.each([
    { workspace: false, supported: true, enabled: true },
    { workspace: false, supported: true, enabled: false },
    { workspace: true, supported: true, enabled: false },
    { workspace: false, supported: undefined, enabled: false },
  ])(
    "changes admin view from $enabled (workspace=$workspace, support=$supported)",
    ({ workspace, supported, enabled }) => {
      mocks.me = { id: "admin", is_admin: true };
      mocks.effectiveAdmin = enabled;
      mocks.adminViewSupported = supported;
      mocks.singleUser = false;
      vi.spyOn(host, "isDatabricksWorkspace").mockReturnValue(workspace);
      if (!enabled) document.cookie = "omnigent_admin_view=off; Path=/";
      const update = vi.spyOn(adminView, "setAdminViewEnabled").mockImplementation(() => {});
      try {
        renderPage("/settings/general");
        const control = screen.getByRole("switch", { name: "Admin view" });
        expectSearchToMatchAdminViewSwitch();
        expect(control).toHaveAttribute("aria-checked", String(enabled));
        fireEvent.click(control);
        expect(update).toHaveBeenCalledWith(!enabled);
      } finally {
        document.cookie = "omnigent_admin_view=; Max-Age=0; Path=/";
      }
    },
  );

  beforeEach(() => {
    localStorage.removeItem(BACKGROUND_SESSION_TITLES_STORAGE_KEY);
    localStorage.removeItem(OPEN_SUBAGENTS_IN_PANEL_STORAGE_KEY);
    localStorage.removeItem(HOLD_NOTIFICATIONS_FOR_BACKGROUND_WORK_STORAGE_KEY);
  });

  it("groups General settings into titled outlined cards and hides its description on mobile", () => {
    renderPage("/settings/general");

    expect(screen.getByText("Configure general Omnigent behavior.")).toHaveClass("max-md:hidden");
    expect(screen.queryByRole("switch", { name: "Admin view" })).toBeNull();

    for (const testId of [
      "settings-group-composer",
      "settings-group-sessions",
      "settings-group-notifications",
      "settings-group-terminal",
    ]) {
      const group = screen.getByTestId(testId);
      expect(group.lastElementChild).toHaveClass(
        "rounded-xl",
        "border",
        "border-border",
        "bg-card",
      );
    }
  });

  it("offers the desktop shortcut only when the shell has both of its calls", async () => {
    const getGlobalShortcut = vi
      .fn()
      .mockResolvedValue({ enabled: false, accelerator: "Alt+Space" });
    renderPage("/settings/general");
    expect(screen.queryByTestId("settings-group-desktop-app")).toBeNull();
    cleanup();

    // An older shell can read the shortcut but not save it.
    (window as unknown as Record<string, unknown>).omnigentDesktop = {
      kind: "electron",
      setBadgeCount: vi.fn(),
      notify: vi.fn(),
      getGlobalShortcut,
    };
    renderPage("/settings/general");
    expect(screen.queryByTestId("settings-group-desktop-app")).toBeNull();
    cleanup();

    (window as unknown as Record<string, unknown>).omnigentDesktop = {
      kind: "electron",
      setBadgeCount: vi.fn(),
      notify: vi.fn(),
      getGlobalShortcut,
      setGlobalShortcut: vi.fn(),
    };
    renderPage("/settings/general");
    expect(
      await screen.findByRole("switch", { name: "Show Omnigent from anywhere" }),
    ).toBeInTheDocument();
  });

  it("offers the New Agent shortcut only with floating_composer on and a shell that takes its id", async () => {
    const getGlobalShortcut = vi.fn(async (id?: string) =>
      id === "floatingComposer"
        ? { enabled: true, accelerator: "CommandOrControl+Shift+Space" }
        : { enabled: false, accelerator: "Alt+Space" },
    );
    const shell = (floatingComposerShortcut: boolean) => {
      const getDesktopFeatures = vi.fn(async () => ({
        floatingComposer: true,
        floatingComposerShortcut,
      }));
      (window as unknown as Record<string, unknown>).omnigentDesktop = {
        kind: "electron",
        setBadgeCount: vi.fn(),
        notify: vi.fn(),
        getGlobalShortcut,
        setGlobalShortcut: vi.fn(),
        getDesktopFeatures,
      };
      return getDesktopFeatures;
    };
    const newAgent = { name: "Open New Agent from anywhere" };

    // An older shell would read and save "show" for any id.
    mocks.floatingComposer = true;
    const oldShellFeatures = shell(false);
    renderPage("/settings/general");
    expect(
      await screen.findByRole("switch", { name: "Show Omnigent from anywhere" }),
    ).toBeInTheDocument();
    // Let the New Agent row's own check answer before asserting it stayed away.
    await waitFor(() => expect(oldShellFeatures).toHaveBeenCalled());
    await act(async () => {});
    expect(screen.queryByRole("switch", newAgent)).toBeNull();
    expect(getGlobalShortcut).not.toHaveBeenCalledWith("floatingComposer");
    cleanup();

    mocks.floatingComposer = false;
    shell(true);
    renderPage("/settings/general");
    await screen.findByRole("switch", { name: "Show Omnigent from anywhere" });
    expect(screen.queryByRole("switch", newAgent)).toBeNull();
    cleanup();

    mocks.floatingComposer = true;
    shell(true);
    renderPage("/settings/general");
    expect(await screen.findByRole("switch", newAgent)).toBeChecked();
    expect(getGlobalShortcut).toHaveBeenCalledWith("floatingComposer");
  });

  it("offers the right sidebar window setting in Desktop app only on shells that have it", async () => {
    const name = { name: "Widen window when opening the right sidebar" };
    const newAgent = { name: "Open New Agent from anywhere" };
    renderPage("/settings/general");
    expect(screen.queryByTestId("settings-group-desktop-app")).toBeNull();
    cleanup();

    const rightSidebarWindow = {
      getWidensWindow: vi.fn().mockResolvedValue(false),
      setWidensWindow: vi.fn().mockResolvedValue(true),
      opened: vi.fn(),
      closed: vi.fn(),
    };
    (window as unknown as Record<string, unknown>).omnigentDesktop = {
      kind: "electron",
      setBadgeCount: vi.fn(),
      notify: vi.fn(),
      rightSidebarWindow,
    };
    // A shell without global shortcuts still gets the Desktop app group for this setting.
    renderPage("/settings/general");
    const group = screen.getByTestId("settings-group-desktop-app");
    await waitFor(() => expect(within(group).getByRole("switch", name)).toBeEnabled());
    expect(within(group).queryByRole("switch", newAgent)).toBeNull();
  });

  it("offers the kanban board switch under Composer only when the server has the board", () => {
    renderPage("/settings/general");
    expect(screen.queryByTestId("settings-group-projects")).toBeNull();
    cleanup();

    mocks.projectKanban = true;
    renderPage("/settings/general");
    const projects = screen.getByTestId("settings-group-projects");
    expect(screen.getByTestId("settings-group-composer").nextElementSibling).toBe(projects);
    const toggle = within(projects).getByRole("switch", { name: "Kanban board views" });
    expect(toggle).toBeChecked();

    fireEvent.click(toggle);
    expect(toggle).not.toBeChecked();
    expect(localStorage.getItem(PROJECT_KANBAN_BOARD_STORAGE_KEY)).toBe("false");
    fireEvent.click(toggle);
    expect(toggle).toBeChecked();
    expect(localStorage.getItem(PROJECT_KANBAN_BOARD_STORAGE_KEY)).toBeNull();
  });

  it("offers nested-session cards under Projects, off until switched on", () => {
    mocks.projectKanban = true;
    renderPage("/settings/general");
    const projects = screen.getByTestId("settings-group-projects");
    const toggle = within(projects).getByRole("switch", { name: "Cards for nested sessions" });
    expect(toggle).not.toBeChecked();

    fireEvent.click(toggle);
    expect(toggle).toBeChecked();
    expect(localStorage.getItem(PROJECT_KANBAN_NESTED_CARDS_STORAGE_KEY)).toBe("true");
    fireEvent.click(toggle);
    expect(toggle).not.toBeChecked();
    expect(localStorage.getItem(PROJECT_KANBAN_NESTED_CARDS_STORAGE_KEY)).toBeNull();

    // Turning boards off leaves nothing for the switch to change.
    fireEvent.click(within(projects).getByRole("switch", { name: "Kanban board views" }));
    expect(toggle).toBeDisabled();
    fireEvent.click(within(projects).getByRole("switch", { name: "Kanban board views" }));
    expect(toggle).toBeEnabled();
  });

  it("renders session auto-rename enabled by default", async () => {
    renderPage("/settings/general");

    expect(await screen.findByTestId("background-session-titles-toggle")).toBeChecked();
  });

  it.each([
    [true, true],
    [false, false],
  ])("shows title instructions only when the server stores them (%s)", async (supported, shown) => {
    mocks.sessionTitleInstructions = supported;
    renderPage("/settings/general");
    const sessions = await screen.findByTestId("settings-group-sessions");

    expect(within(sessions).queryByTestId("mock-session-title-instructions") !== null).toBe(shown);
  });

  it.each([true, false])("shows the default system prompt only while it is on (%s)", async (on) => {
    mocks.defaultSystemPrompt = on;
    renderPage("/settings/general");
    const sessions = await screen.findByTestId("settings-group-sessions");

    expect(within(sessions).queryByTestId("mock-default-system-prompt") !== null).toBe(on);
  });

  it("persists session auto-rename changes", async () => {
    renderPage("/settings/general");
    const toggle = await screen.findByTestId("background-session-titles-toggle");

    fireEvent.click(toggle);

    expect(toggle).not.toBeChecked();
    expect(localStorage.getItem(BACKGROUND_SESSION_TITLES_STORAGE_KEY)).toBe("off");
  });

  it("opens sub-agents full screen by default and persists the panel setting", async () => {
    renderPage("/settings/general");
    const toggle = await screen.findByTestId("open-subagents-in-panel-toggle");
    expect(screen.getByTestId("settings-group-sessions")).toContainElement(toggle);
    expect(toggle).toHaveAccessibleName("Open sub-agents in the Workspace panel");
    expect(toggle).not.toBeChecked();

    fireEvent.click(toggle);
    expect(toggle).toBeChecked();
    expect(localStorage.getItem(OPEN_SUBAGENTS_IN_PANEL_STORAGE_KEY)).toBe("on");

    fireEvent.click(toggle);
    expect(toggle).not.toBeChecked();
    expect(localStorage.getItem(OPEN_SUBAGENTS_IN_PANEL_STORAGE_KEY)).toBeNull();

    // A save that storage refuses leaves the switch showing what is stored.
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("Quota exceeded", "QuotaExceededError");
    });
    const toastError = vi.spyOn(toast, "error").mockImplementation(() => "");
    fireEvent.click(toggle);
    expect(toggle).not.toBeChecked();
    expect(toastError).toHaveBeenCalledTimes(1);
  });

  it("notifies for every finished turn by default and persists waiting for background work", () => {
    const firstVisit = renderPage("/settings/general");
    const toggleOf = () => screen.getByTestId("hold-notifications-for-background-work-toggle");
    expect(screen.getByTestId("settings-group-notifications")).toContainElement(toggleOf());
    expect(toggleOf()).toHaveAccessibleName("Wait for background work before notifying");
    expect(screen.getByText(/Approvals and questions still notify/)).toBeInTheDocument();
    expect(toggleOf()).not.toBeChecked();

    fireEvent.click(toggleOf());
    expect(toggleOf()).toBeChecked();
    expect(localStorage.getItem(HOLD_NOTIFICATIONS_FOR_BACKGROUND_WORK_STORAGE_KEY)).toBe("true");

    // A later visit reads the saved choice.
    firstVisit.unmount();
    renderPage("/settings/general");
    expect(toggleOf()).toBeChecked();

    fireEvent.click(toggleOf());
    expect(toggleOf()).not.toBeChecked();
    expect(localStorage.getItem(HOLD_NOTIFICATIONS_FOR_BACKGROUND_WORK_STORAGE_KEY)).toBeNull();

    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("Quota exceeded", "QuotaExceededError");
    });
    const toastError = vi.spyOn(toast, "error").mockImplementation(() => "");
    fireEvent.click(toggleOf());
    expect(toggleOf()).not.toBeChecked();
    expect(toastError).toHaveBeenCalledTimes(1);
  });

  describe("where links open", () => {
    const withInAppBrowser = () => {
      (window as unknown as Record<string, unknown>).omnigentDesktop = {
        kind: "electron",
        browserOpenOrNavigate: vi.fn(),
      };
    };

    it("keeps the in-app switch, as before, without the Chrome browser", () => {
      withInAppBrowser();
      localStorage.setItem("omnigent:open-links-in-app", "true");
      renderPage("/settings/general");

      const toggle = screen.getByRole("switch", { name: "Open links in the in-app browser" });
      expect(toggle).toBeChecked();
      expect(screen.queryByTestId("default-browser-select")).toBeNull();
      fireEvent.click(toggle);
      expect(localStorage.getItem("omnigent:open-links-in-app")).toBe("false");
    });

    it("shows no links setting in a plain browser without the Chrome browser", () => {
      renderPage("/settings/general");
      expect(screen.queryByTestId("settings-group-links")).toBeNull();
    });

    it("turns the switch into a default browser choice, keeping what it said", () => {
      mocks.chromeBrowser = true;
      withInAppBrowser();
      localStorage.setItem("omnigent:open-links-in-app", "true");
      renderPage("/settings/general");

      expect(screen.queryByRole("switch", { name: "Open links in the in-app browser" })).toBeNull();
      const select = screen.getByTestId("default-browser-select");
      expect(select).toHaveValue("in-app");
      expect(
        within(select)
          .getAllByRole("option")
          .map((option) => option.textContent),
      ).toEqual(["System browser", "In-app browser", "Chrome browser"]);
      fireEvent.change(select, { target: { value: "chrome" } });
      expect(localStorage.getItem("omnigent:open-links-in-app")).toBe("chrome");
      fireEvent.change(select, { target: { value: "system" } });
      expect(localStorage.getItem("omnigent:open-links-in-app")).toBe("false");
    });

    it("offers only the system and Chrome browsers in a plain browser", () => {
      mocks.chromeBrowser = true;
      localStorage.setItem("omnigent:open-links-in-app", "true");
      renderPage("/settings/general");

      const select = screen.getByTestId("default-browser-select");
      // No in-app browser here, so the switch's "on" shows as what it falls back to.
      expect(select).toHaveValue("system");
      expect(
        within(select)
          .getAllByRole("option")
          .map((option) => option.textContent),
      ).toEqual(["System browser", "Chrome browser"]);
    });
  });

  it("offers the open pull request's refresh only with the read budget on, Standard by default", () => {
    renderPage("/settings/general");
    expect(screen.queryByTestId("settings-group-pull-requests")).toBeNull();
    cleanup();

    mocks.githubReadBudget = true;
    renderPage("/settings/general");
    const select = screen.getByTestId("pull-request-refresh-select");
    expect(select).toHaveValue("standard");
    expect(
      within(select)
        .getAllByRole("option")
        .map((option) => option.textContent),
    ).toEqual(["Standard", "Faster"]);
    expect(screen.getByText(/uses more of the host's GitHub API budget/)).toBeInTheDocument();
    fireEvent.change(select, { target: { value: "faster" } });
    expect(localStorage.getItem("omnigent:pull-request-refresh")).toBe("faster");
    fireEvent.change(select, { target: { value: "standard" } });
    expect(localStorage.getItem("omnigent:pull-request-refresh")).toBeNull();
  });

  it("asks before terminal copying by default and explains the scope", () => {
    renderPage("/settings/general");
    expect(screen.getByRole("heading", { name: "General" })).toBeInTheDocument();
    const select = screen.getByRole("combobox", { name: "Copying from terminals" });
    expect(select).toHaveAttribute("data-testid", "terminal-clipboard-preference-select");
    expect(select).toHaveValue("ask");
    expect(screen.getByText("Copying from terminals")).toBeInTheDocument();
    expect(screen.getByText(/Control copying from all sessions/)).toBeInTheDocument();
    expect(
      screen.getByText(/Allowing it lets terminal programs silently replace/),
    ).toBeInTheDocument();
    expect(screen.getByText(/all sessions and terminals on this server/)).toBeInTheDocument();
    expect(screen.getByText(/this browser or app/)).toBeInTheDocument();
    expect(within(select).getByRole("option", { name: "Allow copying" })).toBeInTheDocument();
    expect(within(select).getByRole("option", { name: "Block copying" })).toBeInTheDocument();
  });

  it("persists terminal clipboard choices and can revoke copying", () => {
    const events = recordAnalytics();
    renderPage("/settings/general");
    const select = screen.getByTestId("terminal-clipboard-preference-select");
    fireEvent.change(select, { target: { value: "allow" } });
    expect(select).toHaveValue("allow");
    expect(readTerminalClipboardPreference()).toBe("allow");

    fireEvent.change(select, { target: { value: "block" } });
    expect(select).toHaveValue("block");
    expect(readTerminalClipboardPreference()).toBe("block");

    fireEvent.change(select, { target: { value: "ask" } });
    expect(select).toHaveValue("ask");
    expect(readTerminalClipboardPreference()).toBe("ask");

    // Each choice reaches the host's analytics with its value, which is one of a fixed set.
    expect(events.filter((event) => event.type === "value_change")).toEqual(
      ["allow", "block", "ask"].map((value) => ({
        type: "value_change",
        componentId: "settings.general.terminal_clipboard",
        componentKind: "select",
        value,
      })),
    );
  });

  it("loads a saved terminal clipboard decision and updates from same-tab changes", () => {
    writeTerminalClipboardPreference("allow");
    renderPage("/settings/general");
    const select = screen.getByTestId("terminal-clipboard-preference-select");
    expect(select).toHaveValue("allow");

    act(() => {
      writeTerminalClipboardPreference("ask");
    });
    expect(select).toHaveValue("ask");
  });

  it("updates the terminal clipboard control when another tab changes its decision", () => {
    renderPage("/settings/general");
    const key = `omnigent:terminal-clipboard:v1:${JSON.stringify(host.getOmnigentServerIdentity())}`;
    localStorage.setItem(key, "block");
    fireEvent(window, new StorageEvent("storage", { key, storageArea: localStorage }));
    expect(screen.getByTestId("terminal-clipboard-preference-select")).toHaveValue("block");
  });

  it("disables remembered clipboard preferences when the server identity is unavailable", () => {
    vi.spyOn(host, "getOmnigentServerIdentity").mockReturnValue(null);
    renderPage("/settings/general");

    expect(screen.getByTestId("terminal-clipboard-preference-select")).toBeDisabled();
    expect(
      screen.getByText(
        "This connection can’t remember clipboard permissions. You can still allow or block copying for each open terminal.",
      ),
    ).toBeInTheDocument();
  });

  it("does not claim terminal clipboard permission was saved when storage fails", () => {
    renderPage("/settings/general");
    const select = screen.getByTestId("terminal-clipboard-preference-select");
    const write = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("denied");
    });
    try {
      fireEvent.change(select, { target: { value: "allow" } });
      expect(select).toHaveValue("ask");
      expect(screen.getByRole("alert")).toHaveTextContent("Your previous setting is unchanged.");
    } finally {
      write.mockRestore();
    }

    fireEvent.change(select, { target: { value: "allow" } });
    expect(select).toHaveValue("allow");
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("renders composer shortcut guidance as two accessible lines", () => {
    renderPage("/settings/general");
    const toggle = screen.getByTestId("composer-submit-with-mod-enter-toggle");
    const descriptionId = toggle.getAttribute("aria-describedby");
    const description = descriptionId ? document.getElementById(descriptionId) : null;

    expect(description).toBeTruthy();
    if (description === null) throw new Error("Missing composer shortcut description");
    expect(Array.from(description.children).map((line) => line.tagName)).toEqual(["P", "P"]);
    expect(
      within(description).getByText(
        /Off: Enter submits and Shift\+Enter or (?:⌥|Alt)\+Enter inserts a newline\./,
      ),
    ).toBeInTheDocument();
    expect(
      within(description).getByText(/On: Enter inserts a newline and (?:⌘|Ctrl)\+Enter submits\./),
    ).toBeInTheDocument();
    expect(description).toHaveClass("max-md:hidden");
    expect(
      screen.getByRole("button", {
        name: /About Submit with (?:⌘|Ctrl) \+ Enter on desktop/,
      }),
    ).toHaveClass("md:hidden");
    expect(toggle).toHaveAttribute("aria-labelledby");
    expect(toggle).toHaveAccessibleName(/Submit with (?:⌘|Ctrl) \+ Enter on desktop/);
  });

  it("renders the Appearance section and applies a theme on card click", () => {
    renderPage("/settings/appearance");
    const heading = screen.getByRole("heading", { name: "Appearance" });
    expect(heading).toHaveClass("font-medium");
    expect(heading).not.toHaveClass("font-semibold");
    expect(heading.closest("section")?.parentElement).toHaveClass("max-w-4xl", "px-4", "md:px-8");
    expect(screen.getByRole("button", { name: "About Interface font size" })).toHaveClass(
      "md:hidden",
    );
    expect(
      screen.getByText("Sets interface and conversation text. Icons and spacing stay fixed."),
    ).toHaveClass("max-md:hidden");
    expect(screen.getByText("Choose how Omnigent looks on this device.")).toHaveClass(
      "max-md:hidden",
    );
    for (const testId of [
      "settings-group-theme",
      "settings-group-chat",
      "settings-group-sidebar",
      "settings-group-interface-type",
      "settings-group-code-type",
      "settings-group-data",
    ]) {
      expect(screen.getByTestId(testId).lastElementChild).toHaveClass(
        "rounded-xl",
        "border",
        "border-border",
        "bg-card",
      );
    }
    expect(screen.getByTestId("color-theme-editor")).toHaveClass("bg-transparent");
    expect(screen.getByTestId("color-theme-editor")).not.toHaveClass("bg-card");
    // System is selected (theme = "system").
    expect(screen.getByTestId("theme-system")).toHaveAttribute("aria-checked", "true");
    expect(screen.getByTestId("transcript-view-default-chat")).toHaveClass("border");
    expect(screen.getByTestId("transcript-view-default-chat")).not.toHaveClass("border-2");
    fireEvent.click(screen.getByTestId("theme-dark"));
    expect(mocks.setTheme).toHaveBeenCalledWith("dark");
  });

  it("puts Swipe actions in a Touch & mobile section above Export", () => {
    renderPage("/settings/appearance");

    const touch = screen.getByRole("heading", { level: 2, name: "Touch & mobile" });
    const codeWeight = screen.getByText("Heavier code font");
    const swipe = screen.getByText("Swipe actions");
    const exportButton = screen.getByTestId("export-settings-button");
    const follows = (a: Node, b: Node) =>
      Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
    expect(follows(codeWeight, touch)).toBe(true);
    expect(follows(touch, swipe)).toBe(true);
    expect(follows(swipe, exportButton)).toBe(true);
    // The Touch & mobile section comes after the workspace settings, not inside them.
    expect(follows(screen.getByTestId("hide-unconfigured-harnesses-toggle"), touch)).toBe(true);
  });

  it("shows Swipe right then Swipe left cards with the archive-right/delete-left defaults", () => {
    renderPage("/settings/appearance");

    const group = screen.getByRole("group", { name: "Swipe actions" });
    const right = within(group).getByTestId("swipe-action-right");
    const left = within(group).getByTestId("swipe-action-left");
    expect(right.compareDocumentPosition(left) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(right).toHaveAccessibleName("Swipe right: Archive");
    expect(left).toHaveAccessibleName("Swipe left: Delete");
    for (const card of [right, left]) {
      expect(card).toHaveAttribute("aria-haspopup", "menu");
      expect(card).toHaveAttribute("aria-expanded", "false");
      // Not a radio card: no arrows, no selected border or check while closed.
      expect(card).not.toHaveAttribute("role", "radio");
      expect(card.textContent).not.toMatch(/[←→]/);
      expect(card).toHaveClass("border-border");
      expect(card).not.toHaveClass("border-primary");
    }
    expect(right).toHaveTextContent("Swipe right");
    expect(right).toHaveTextContent("Archive");
    expect(left).toHaveTextContent("Delete");
  });

  it("opens a swipe card's panel, marks the current action, and persists a pick", async () => {
    // The open menu makes the page behind it pointer-events: none; outside clicks still dismiss.
    const user = userEvent.setup({ pointerEventsCheck: 0 });
    renderPage("/settings/appearance");
    const right = screen.getByTestId("swipe-action-right");

    await user.click(right);
    const menu = screen.getByRole("menu", { name: "Swipe right: Archive" });
    expect(right).toHaveAttribute("aria-expanded", "true");
    expect(right).toHaveClass("border-primary");
    const items = within(menu).getAllByRole("menuitemradio");
    expect(items.map((item) => item.textContent)).toEqual(["Archive", "Delete", "None"]);
    expect(within(menu).getByRole("menuitemradio", { name: "Archive" })).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(within(menu).getByRole("menuitemradio", { name: "Delete" })).toHaveAttribute(
      "aria-checked",
      "false",
    );

    await user.click(within(menu).getByRole("menuitemradio", { name: "None" }));
    expect(screen.queryByRole("menu")).not.toBeInTheDocument();
    expect(right).toHaveAccessibleName("Swipe right: None");
    expect(right).not.toHaveClass("border-primary");
    expect(JSON.parse(localStorage.getItem("omnigent:swipe-actions") ?? "null")).toEqual({
      left: "delete",
      right: "none",
    });

    // Clicking outside closes the panel without changing the setting.
    await user.click(right);
    expect(screen.getByRole("menu", { name: "Swipe right: None" })).toBeInTheDocument();
    await user.click(screen.getByText("Touch & mobile"));
    expect(screen.queryByRole("menu")).not.toBeInTheDocument();
    expect(right).toHaveAccessibleName("Swipe right: None");
  });

  it("drives the swipe panel from the keyboard and returns focus to the card", async () => {
    const user = userEvent.setup();
    renderPage("/settings/appearance");
    const left = screen.getByTestId("swipe-action-left");

    left.focus();
    await user.keyboard("{Enter}");
    expect(screen.getByRole("menu", { name: "Swipe left: Delete" })).toBeInTheDocument();
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("menu")).not.toBeInTheDocument();
    expect(left).toHaveFocus();
    expect(localStorage.getItem("omnigent:swipe-actions")).toBeNull();

    await user.keyboard(" ");
    const menu = screen.getByRole("menu", { name: "Swipe left: Delete" });
    await waitFor(() =>
      expect(within(menu).getByRole("menuitemradio", { name: "Archive" })).toHaveFocus(),
    );
    await user.keyboard("{ArrowDown}{ArrowDown}");
    expect(within(menu).getByRole("menuitemradio", { name: "None" })).toHaveFocus();
    await user.keyboard("{ArrowUp}{Enter}");
    expect(screen.queryByRole("menu")).not.toBeInTheDocument();
    expect(left).toHaveAccessibleName("Swipe left: Delete");
    await user.keyboard("{Enter}");
    await user.keyboard("{Enter}");
    expect(left).toHaveAccessibleName("Swipe left: Archive");
    expect(left).toHaveFocus();
    expect(JSON.parse(localStorage.getItem("omnigent:swipe-actions") ?? "null")).toEqual({
      left: "archive",
      right: "archive",
    });
  });

  // A non-default palette still gets the fixed Tailwind classes, not a palette token.
  it.each(["omni", "dracula"])(
    "colours Delete red and Archive blue in the %s palette; None stays neutral",
    async (palette) => {
      localStorage.setItem("omnigent:ui-theme-palette", JSON.stringify(palette));
      // The palette store reads storage once at load; re-read it for this render.
      reloadThemePalette();
      onTestFinished(() => {
        localStorage.removeItem("omnigent:ui-theme-palette");
        reloadThemePalette();
      });
      localStorage.setItem(
        "omnigent:swipe-actions",
        JSON.stringify({ left: "none", right: "delete" }),
      );
      const user = userEvent.setup();
      renderPage("/settings/appearance");
      expect(screen.getByTestId("color-theme-select")).toHaveValue(palette);
      const right = screen.getByTestId("swipe-action-right");
      const left = screen.getByTestId("swipe-action-left");
      const icon = (card: HTMLElement) => card.querySelector("svg") as SVGElement;
      const label = (direction: string) => screen.getByTestId(`swipe-action-${direction}-label`);
      const RED = ["text-red-800", "dark:text-red-200"];
      const BLUE = ["text-blue-700", "dark:text-blue-300"];

      // Fixed tones on the card's icon and name; the chevron and card stay neutral.
      expect(icon(right)).toHaveClass(...RED);
      expect(label("right")).toHaveClass(...RED);
      expect(label("right")).not.toHaveClass("text-destructive");
      expect(label("right").className).not.toMatch(/hover:text-/);
      expect(right.querySelector(".lucide-chevron-down")).toHaveClass("text-muted-foreground");
      expect(right.className).not.toMatch(/text-(red|blue)-/);

      expect(icon(left)).toHaveClass("text-muted-foreground");
      expect(icon(left).getAttribute("class")).not.toMatch(/text-(red|blue)-/);
      expect(label("left")).toHaveClass("text-muted-foreground");
      expect(label("left").className).not.toMatch(/text-(red|blue)-/);

      // The checked item keeps its tone while highlighted, and its check mark follows the text.
      await user.click(right);
      let menu = screen.getByRole("menu", { name: "Swipe right: Delete" });
      const deleteItem = within(menu).getByRole("menuitemradio", { name: "Delete" });
      expect(deleteItem).toHaveClass(...RED, "focus:text-red-800", "dark:focus:text-red-200");
      expect(deleteItem).toHaveClass("[&_svg]:text-current");
      expect(deleteItem.className).not.toMatch(/focus:text-foreground/);
      const archiveItem = within(menu).getByRole("menuitemradio", { name: "Archive" });
      expect(archiveItem.className).not.toMatch(/text-(red|blue)-/);
      await user.click(archiveItem);

      expect(icon(right)).toHaveClass(...BLUE);
      expect(label("right")).toHaveClass(...BLUE);
      expect(label("right")).not.toHaveClass("text-accent-foreground");
      expect(label("right").className).not.toMatch(/text-red-/);
      await user.click(right);
      menu = screen.getByRole("menu", { name: "Swipe right: Archive" });
      expect(within(menu).getByRole("menuitemradio", { name: "Archive" })).toHaveClass(
        ...BLUE,
        "focus:text-blue-700",
        "dark:focus:text-blue-300",
      );
      expect(within(menu).getByRole("menuitemradio", { name: "Delete" }).className).not.toMatch(
        /text-(red|blue)-/,
      );
    },
  );

  it("shows each action's own icon on its swipe card", async () => {
    const user = userEvent.setup();
    renderPage("/settings/appearance");
    const right = screen.getByTestId("swipe-action-right");
    const iconClass = (card: HTMLElement) => card.querySelector("svg")?.getAttribute("class");

    expect(iconClass(right)).toMatch(/lucide-archive\b/);
    expect(iconClass(screen.getByTestId("swipe-action-left"))).toMatch(/lucide-trash-2\b/);
    const pick = async (name: string) => {
      await user.click(right);
      await user.click(screen.getByRole("menuitemradio", { name }));
      return iconClass(right);
    };
    expect(await pick("Delete")).toMatch(/lucide-trash-2\b/);
    expect(await pick("None")).toMatch(/lucide-minus\b/);
    expect(await pick("Archive")).toMatch(/lucide-archive\b/);
  });

  it("previews each option as the sidebar row swiped in that card's direction", async () => {
    const user = userEvent.setup();
    renderPage("/settings/appearance");
    const expected = {
      right: { side: "left-0", offset: "translateX(40%)" },
      left: { side: "right-0", offset: "translateX(-40%)" },
    } as const;

    const expectPreviews = async (direction: "right" | "left") => {
      await user.click(screen.getByTestId(`swipe-action-${direction}`));
      const menu = screen.getByRole("menu");
      const preview = (name: string) => {
        const item = within(menu).getByRole("menuitemradio", { name });
        return {
          tile: within(item).queryByTestId("swipe-preview-tile"),
          row: within(item).getByTestId("swipe-preview-row"),
        };
      };

      // Archive and Delete slide the row the way the finger moves and reveal the real sidebar tile.
      const archive = preview("Archive");
      expect(archive.tile).toHaveClass(
        expected[direction].side,
        "bg-accent",
        "text-accent-foreground",
      );
      expect(archive.tile?.querySelector(".lucide-archive")).not.toBeNull();
      expect(archive.row.style.transform).toBe(expected[direction].offset);

      const del = preview("Delete");
      expect(del.tile).toHaveClass(
        expected[direction].side,
        "bg-destructive/20",
        "text-destructive",
      );
      expect(del.tile?.querySelector(".lucide-trash-2")).not.toBeNull();
      expect(del.row.style.transform).toBe(expected[direction].offset);

      const none = preview("None");
      expect(none.tile).toBeNull();
      expect(none.row.style.transform).toBe("translateX(0%)");
      await user.keyboard("{Escape}");
    };
    await expectPreviews("right");
    await expectPreviews("left");
  });

  it("offers explicit modes and links the automatic browser mode to Databricks settings", () => {
    mocks.isEmbedded = true;
    const url = "https://workspace.example.com/settings/user/preferences";
    vi.spyOn(host, "getOmnigentThemeSettingsUrl").mockReturnValue(url);
    renderPage("/settings/appearance");

    for (const [name, value] of [
      ["Light", "light"],
      ["Dark", "dark"],
      ["Use Databricks setting", "system"],
    ]) {
      fireEvent.click(
        within(screen.getByRole("radiogroup", { name: "Mode" })).getByRole("radio", {
          name,
        }),
      );
      expect(mocks.setTheme).toHaveBeenLastCalledWith(value);
    }
    const link = screen.getByRole("link", { name: "Databricks appearance settings" });
    expect(link).toHaveAttribute("href", url);
    expect(link).toHaveAttribute("target", "_blank");
    expect(link).toHaveAttribute("rel", "noreferrer");
  });

  it("keeps System, Light and Dark in the embedded Electron app", () => {
    mocks.isEmbedded = true;
    Object.defineProperty(window, "omnigentDesktop", {
      value: { kind: "electron" },
      configurable: true,
    });
    renderPage("/settings/appearance");

    expect(
      within(screen.getByRole("radiogroup", { name: "Mode" })).getByRole("radio", {
        name: "System",
      }),
    ).toHaveAttribute("aria-checked", "true");
    expect(
      within(screen.getByRole("radiogroup", { name: "Mode" })).getByRole("radio", {
        name: "Light",
      }),
    ).toBeInTheDocument();
    expect(
      within(screen.getByRole("radiogroup", { name: "Mode" })).getByRole("radio", {
        name: "Dark",
      }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("link", { name: "Databricks appearance settings" }),
    ).not.toBeInTheDocument();
  });

  it("renders the Terminal theme radiogroup with auto selected by default", () => {
    renderPage("/settings/appearance");
    expect(screen.getByRole("radiogroup", { name: "Terminal theme" })).toHaveClass("inline-flex");
    expect(screen.getByText("Terminal theme").closest("[data-testid]")).toHaveAttribute(
      "data-testid",
      "settings-group-theme",
    );
    expect(screen.getByTestId("terminal-theme-auto")).toHaveClass("size-9", "bg-background");
    expect(screen.getByTestId("terminal-theme-auto")).toHaveAccessibleName("Match app");
    expect(screen.getByTestId("terminal-theme-auto")).toHaveAttribute("aria-checked", "true");
    expect(screen.getByTestId("terminal-theme-light")).toHaveAttribute("aria-checked", "false");
    expect(screen.getByTestId("terminal-theme-dark")).toHaveAttribute("aria-checked", "false");
    expect(localStorage.getItem("omnigent:terminal-theme")).toBeNull();
  });

  it("renders Mode as a compact monitor, sun, and moon segmented control", async () => {
    renderPage("/settings/appearance");

    expect(screen.getByRole("radiogroup", { name: "Mode" })).toHaveClass(
      "inline-flex",
      "gap-0.5",
      "p-0.5",
    );
    expect(screen.getByTestId("theme-system")).toHaveClass("size-9", "bg-background");
    expect(screen.getByTestId("theme-system")).toHaveAccessibleName("System");
    expect(screen.getByTestId("theme-system")).not.toHaveAttribute("title");
    expect(screen.getByTestId("theme-system").querySelector(".lucide-monitor")).toBeInTheDocument();
    expect(screen.getByTestId("theme-light").querySelector(".lucide-sun")).toBeInTheDocument();
    expect(screen.getByTestId("theme-dark").querySelector(".lucide-moon")).toBeInTheDocument();

    fireEvent.focus(screen.getByTestId("theme-system"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent("System");
  });

  it("renders Terminal theme before Color theme", () => {
    renderPage("/settings/appearance");
    const terminal = screen.getByText("Terminal theme");
    const color = screen.getByText("Color theme");
    expect(terminal.compareDocumentPosition(color) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("persists dark and light terminal theme choices on card click", () => {
    renderPage("/settings/appearance");

    fireEvent.click(screen.getByTestId("terminal-theme-dark"));
    expect(localStorage.getItem("omnigent:terminal-theme")).toBe("dark");
    expect(screen.getByTestId("terminal-theme-dark")).toHaveAttribute("aria-checked", "true");
    expect(screen.getByTestId("terminal-theme-auto")).toHaveAttribute("aria-checked", "false");

    fireEvent.click(screen.getByTestId("terminal-theme-light"));
    expect(localStorage.getItem("omnigent:terminal-theme")).toBe("light");
    expect(screen.getByTestId("terminal-theme-light")).toHaveAttribute("aria-checked", "true");
    expect(screen.getByTestId("terminal-theme-dark")).toHaveAttribute("aria-checked", "false");
  });

  it("reflects a stored light terminal theme on mount", () => {
    localStorage.setItem("omnigent:terminal-theme", "light");
    renderPage("/settings/appearance");
    expect(screen.getByTestId("terminal-theme-light")).toHaveAttribute("aria-checked", "true");
    expect(screen.getByTestId("terminal-theme-auto")).toHaveAttribute("aria-checked", "false");
  });

  it("defaults transcripts to Chat and persists a Terminal default", () => {
    renderPage("/settings/appearance");

    expect(screen.getByRole("radiogroup", { name: "Default transcript view" })).toBeInTheDocument();
    expect(screen.getByTestId("transcript-view-default-chat")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(localStorage.getItem("omnigent:default-transcript-view")).toBeNull();

    fireEvent.click(screen.getByTestId("transcript-view-default-terminal"));
    expect(screen.getByTestId("transcript-view-default-terminal")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(localStorage.getItem("omnigent:default-transcript-view")).toBe("terminal");
  });

  it("selects and persists the default Workspace tab", () => {
    renderPage("/settings/appearance");

    const group = screen.getByRole("radiogroup", { name: "Default Workspace tab" });
    const options = within(group).getAllByRole("radio");
    expect(options).toHaveLength(5);
    ["Files", "Changes", "Pull Requests", "Agents", "Tasks"].forEach((label, index) => {
      expect(options[index]).toHaveAccessibleName(label);
    });
    expect(screen.getByTestId("workspace-tab-default-files")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(localStorage.getItem("omnigent:default-workspace-tab")).toBeNull();

    fireEvent.click(screen.getByTestId("workspace-tab-default-subagents"));
    expect(screen.getByTestId("workspace-tab-default-subagents")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(
      screen.getByRole("img", {
        name: "Sidebar preview: Agents, Files, Changes, Pull Requests, Tasks pinned.",
      }),
    ).toBeInTheDocument();
    expect(localStorage.getItem("omnigent:default-workspace-tab")).toBe("subagents");
  });

  it("seeds the preferred Workspace tab and restores it when repinned", () => {
    localStorage.setItem("omnigent:default-workspace-tab", "changes");
    renderPage("/settings/appearance");

    expect(screen.getByTestId("workspace-tab-default-changes")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(
      screen.getByRole("img", {
        name: "Sidebar preview: Changes, Files, Pull Requests, Agents, Tasks pinned.",
      }),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Pin Changes" }));
    expect(screen.getByTestId("workspace-tab-default-files")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(localStorage.getItem("omnigent:default-workspace-tab")).toBe("changes");
    fireEvent.click(screen.getByRole("button", { name: "Pin Changes" }));
    expect(screen.getByTestId("workspace-tab-default-changes")).toHaveAttribute(
      "aria-checked",
      "true",
    );
  });

  it("shows every page unpinned with the tabs sidebar until one is pinned", () => {
    mocks.workspaceSidebarV2 = true;
    writeSessionWorkspaceState("opened", { rightRailTab: "changes", openPanels: ["changes"] });
    renderPage("/settings/appearance");
    for (const label of ["Files", "Changes", "Pull Requests", "Tasks", "Agents"]) {
      expect(screen.getByRole("button", { name: `Pin ${label}` })).toHaveAttribute(
        "aria-pressed",
        "false",
      );
    }
    expect(screen.queryByRole("radiogroup", { name: "Default Workspace tab" })).toBeNull();
    expect(
      screen.getByRole("img", { name: "Sidebar preview: all pages in the + menu." }),
    ).toBeInTheDocument();
    expect(localStorage.getItem("omnigent:pinned-workspace-tabs")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Pin Files" }));
    expect(screen.getByRole("button", { name: "Pin Files" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(localStorage.getItem("omnigent:pinned-workspace-tabs")).toBe('["files"]');
    // A page the session opened from + stays open.
    expect(readSessionWorkspaceState("opened")).toEqual({
      rightRailTab: "changes",
      openPanels: ["changes"],
    });

    // Another window changes the pins: the buttons and the picker follow without a remount.
    act(() => {
      localStorage.setItem("omnigent:pinned-workspace-tabs", '["changes","tasks"]');
      window.dispatchEvent(new StorageEvent("storage", { key: "omnigent:pinned-workspace-tabs" }));
    });
    for (const [label, pressed] of [
      ["Files", "false"],
      ["Changes", "true"],
      ["Tasks", "true"],
    ] as const) {
      expect(screen.getByRole("button", { name: `Pin ${label}` })).toHaveAttribute(
        "aria-pressed",
        pressed,
      );
    }
    const picker = screen.getByRole("radiogroup", { name: "Default Workspace tab" });
    expect(
      within(picker)
        .getAllByRole("radio")
        .map((radio) => radio.textContent),
    ).toEqual(["Changes", "Tasks"]);
    expect(within(picker).getByRole("radio", { name: "Changes" })).toHaveAttribute(
      "aria-checked",
      "true",
    );

    // A reset in another window clears them again.
    act(() => {
      localStorage.removeItem("omnigent:pinned-workspace-tabs");
      window.dispatchEvent(new StorageEvent("storage", { key: "omnigent:pinned-workspace-tabs" }));
    });
    expect(screen.getByRole("button", { name: "Pin Changes" })).toHaveAttribute(
      "aria-pressed",
      "false",
    );
    expect(screen.queryByRole("radiogroup", { name: "Default Workspace tab" })).toBeNull();
  });

  it("lets every workspace page be unpinned, remembers the choice, and selects a pinned default", () => {
    writeSessionWorkspaceState("file", {
      rightRailTab: "files",
      openFiles: ["README.md"],
      selectedFilePath: "README.md",
    });
    writeSessionWorkspaceState("browser", {
      rightRailTab: "browser",
      openBrowsers: ["one"],
      selectedBrowserId: "one",
    });
    const page = renderPage("/settings/appearance");
    for (const label of ["Files", "Changes", "Pull Requests", "Tasks", "Agents"]) {
      const toggle = screen.getByRole("button", { name: `Pin ${label}` });
      expect(toggle).toHaveAttribute("aria-pressed", "true");
      fireEvent.click(toggle);
      expect(toggle).toHaveAttribute("aria-pressed", "false");
      expect(screen.queryByRole("radio", { name: label })).toBeNull();
    }
    expect(screen.queryByRole("radiogroup", { name: "Default Workspace tab" })).toBeNull();
    expect(
      screen.getByRole("img", { name: "Sidebar preview: all pages in the + menu." }),
    ).toBeInTheDocument();
    expect(localStorage.getItem("omnigent:pinned-workspace-tabs")).toBe("[]");

    page.unmount();
    renderPage("/settings/appearance");
    expect(screen.getByRole("button", { name: "Pin Files" })).toHaveAttribute(
      "aria-pressed",
      "false",
    );
    fireEvent.click(screen.getByRole("button", { name: "Pin Changes" }));
    expect(screen.getByTestId("workspace-tab-default-changes")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(
      screen.getByRole("img", { name: "Sidebar preview: Changes pinned." }),
    ).toBeInTheDocument();
    expect(localStorage.getItem("omnigent:default-workspace-tab")).toBeNull();
    expect(readSessionWorkspaceState("file")).toEqual({
      openFiles: ["README.md"],
      selectedFilePath: "README.md",
    });
    expect(readSessionWorkspaceState("browser")).toEqual({
      rightRailTab: "browser",
      openBrowsers: ["one"],
      selectedBrowserId: "one",
    });
  });

  it("renders the color theme dropdown, defaults to Omnigent, and applies a palette on change", () => {
    localStorage.clear();
    renderPage("/settings/appearance");

    expect(screen.getByRole("heading", { name: "Appearance" })).toBeInTheDocument();
    const select = screen.getByRole("combobox", { name: "Color theme" }) as HTMLSelectElement;
    expect(select).toHaveAttribute("data-testid", "color-theme-select");
    // Nothing stored → the default (Omnigent) palette is selected and no
    // data-theme override is applied to the document.
    expect(select.value).toBe("omni");
    expect(document.documentElement.getAttribute("data-theme")).toBeNull();

    // Choosing a palette applies it live to <html> and persists it.
    fireEvent.change(select, { target: { value: "github" } });
    expect(select.value).toBe("github");
    expect(document.documentElement.getAttribute("data-theme")).toBe("github");
    expect(localStorage.getItem("omnigent:ui-theme-palette")).toBe(JSON.stringify("github"));
  });

  it("creates and applies a custom theme when a guided color control changes", () => {
    renderPage("/settings/appearance");
    const select = screen.getByTestId("color-theme-select") as HTMLSelectElement;
    fireEvent.change(select, { target: { value: "github" } });

    fireEvent.click(screen.getByTestId("custom-theme-accent-trigger"));
    const accent = screen.getByTestId("custom-theme-accent-input") as HTMLInputElement;
    expect(accent.value).toBe("#0969DA");
    fireEvent.change(accent, { target: { value: "#2563eb" } });

    expect(select.value).toBe("custom");
    expect(document.documentElement.getAttribute("data-theme")).toBe("custom");
    expect(localStorage.getItem("omnigent:ui-theme-palette")).toBe(JSON.stringify("custom"));
    expect(JSON.parse(localStorage.getItem("omnigent:custom-theme") ?? "null")).toMatchObject({
      basePalette: "github",
      accent: "#2563eb",
      darkAccent: "#58a6ff",
    });
    expect(document.documentElement.style.getPropertyValue("--custom-light-primary")).toBe(
      "#2563eb",
    );
    expect(document.documentElement.style.getPropertyValue("--custom-light-sidebar-active")).toBe(
      "rgba(37, 99, 235, 0.12)",
    );
    expect(
      document.documentElement.style.getPropertyValue("--custom-light-sidebar-active-foreground"),
    ).toBe("#2563eb");
    expect(document.documentElement.style.getPropertyValue("--custom-dark-primary")).toBe(
      "#58a6ff",
    );
  });

  it("edits only dark custom colors while dark mode is active", () => {
    mocks.theme = "dark";
    renderPage("/settings/appearance");
    fireEvent.change(screen.getByTestId("color-theme-select"), {
      target: { value: "github" },
    });

    fireEvent.click(screen.getByTestId("custom-theme-accent-trigger"));
    const accent = screen.getByTestId("custom-theme-accent-input") as HTMLInputElement;
    expect(accent.value).toBe("#58A6FF");
    fireEvent.change(accent, { target: { value: "#f59e0b" } });

    fireEvent.click(screen.getByTestId("custom-theme-tint-trigger"));
    const tint = screen.getByTestId("custom-theme-tint-input") as HTMLInputElement;
    expect(tint.value).toBe("#0D1117");
    fireEvent.change(tint, { target: { value: "#160e24" } });

    expect(JSON.parse(localStorage.getItem("omnigent:custom-theme") ?? "null")).toMatchObject({
      basePalette: "github",
      accent: "#0969da",
      darkAccent: "#f59e0b",
      tint: "#f6f8fa",
      darkTint: "#160e24",
    });
    expect(document.documentElement.style.getPropertyValue("--custom-light-primary")).toBe(
      "#0969da",
    );
    expect(document.documentElement.style.getPropertyValue("--custom-dark-primary")).toBe(
      "#f59e0b",
    );
    expect(document.documentElement.style.getPropertyValue("--custom-dark-sidebar-active")).toBe(
      "rgba(245, 158, 11, 0.12)",
    );
    expect(
      document.documentElement.style.getPropertyValue("--custom-dark-sidebar-active-foreground"),
    ).toBe("#f59e0b");
    expect(document.documentElement.style.getPropertyValue("--custom-dark-background")).toBe(
      "#160e24",
    );
  });

  it("keeps the preset primary color when contrast creates a custom theme", () => {
    renderPage("/settings/appearance");
    fireEvent.change(screen.getByTestId("color-theme-select"), {
      target: { value: "github" },
    });

    fireEvent.change(screen.getByTestId("custom-theme-contrast"), {
      target: { value: "68" },
    });

    expect(document.documentElement.getAttribute("data-theme")).toBe("custom");
    expect(document.documentElement.style.getPropertyValue("--custom-light-primary")).toBe(
      "#0969da",
    );
    expect(document.documentElement.style.getPropertyValue("--custom-dark-primary")).toBe(
      "#58a6ff",
    );
    expect(document.documentElement.style.getPropertyValue("--custom-dark-background")).toBe(
      "#0d1117",
    );
  });

  it("restores Dracula surfaces when contrast returns to 50", () => {
    renderPage("/settings/appearance");
    fireEvent.change(screen.getByTestId("color-theme-select"), {
      target: { value: "dracula" },
    });

    const contrast = screen.getByTestId("custom-theme-contrast");
    fireEvent.change(contrast, { target: { value: "53" } });
    fireEvent.change(contrast, { target: { value: "50" } });

    const style = document.documentElement.style;
    expect(style.getPropertyValue("--custom-light-background")).toBe("#f7f5fd");
    expect(style.getPropertyValue("--custom-light-card")).toBe("#ffffff");
    expect(style.getPropertyValue("--custom-light-sidebar")).toBe("#f3f0fa");
    expect(style.getPropertyValue("--custom-light-border")).toBe("#e6e0f2");
    expect(style.getPropertyValue("--custom-light-brand-accent")).toBe("#d6409f");
  });

  it("persists the shared contrast and translucent-sidebar controls", () => {
    renderPage("/settings/appearance");

    fireEvent.change(screen.getByTestId("custom-theme-contrast"), {
      target: { value: "68" },
    });
    fireEvent.click(screen.getByTestId("custom-theme-translucent-sidebar"));

    expect(screen.getByTestId("custom-theme-contrast")).toHaveStyle({
      "--range-progress": "68%",
    });
    expect(screen.getByTestId("color-theme-select")).toHaveValue("custom");
    expect(screen.getByTestId("custom-theme-contrast-value")).toHaveTextContent("68");
    expect(JSON.parse(localStorage.getItem("omnigent:custom-theme") ?? "null")).toMatchObject({
      contrast: 68,
      translucentSidebar: true,
    });
    expect(document.documentElement.style.getPropertyValue("--custom-light-sidebar")).toMatch(
      /^rgba\(/,
    );
    expect(document.documentElement).toHaveAttribute("data-custom-translucent-sidebar");
  });

  it("moves the mode selection with arrow keys (radiogroup keyboard nav)", () => {
    renderPage("/settings/appearance");

    // Arrow keys move within the mode radiogroup and select as focus moves (the
    // WAI-ARIA radiogroup pattern). themeCards order is System / Light / Dark,
    // so ArrowRight from System selects Light.
    const system = screen.getByTestId("theme-system");
    system.focus();
    fireEvent.keyDown(system, { key: "ArrowRight" });

    expect(mocks.setTheme).toHaveBeenCalledWith("light");
  });

  it("shows the default UI font size and steps it up, persisting the choice", () => {
    localStorage.clear();
    renderPage("/settings/appearance");
    const input = screen.getByTestId("ui-font-size-input") as HTMLInputElement;
    // No stored preference uses the 14px desktop default.
    expect(input.value).toBe("14");
    expect(screen.queryByText(/^Interface \d+px · Messages/)).not.toBeInTheDocument();
    expect(screen.getByTestId("ui-font-size-inc").querySelector("svg")).toHaveClass("ui-icon");

    fireEvent.click(screen.getByTestId("ui-font-size-inc"));
    expect(input.value).toBe("15");
    // The choice is persisted so it survives a refresh.
    expect(localStorage.getItem("omnigent:ui-font-size")).toBe("15");
    // The discrete desktop size is applied live to the document root.
    expect(document.documentElement.style.getPropertyValue("--desktop-ui-font-size")).toBe("15px");
  });

  it("keeps the applied font size current through rotation and edits", () => {
    let narrow = true;
    const widthChanges = new Set<() => void>();
    vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
      get matches() {
        return query === UI_FONT_SIZE_MOBILE_QUERY && narrow;
      },
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      dispatchEvent: vi.fn(),
      addEventListener: (_type: unknown, callback: unknown) => {
        if (query === UI_FONT_SIZE_MOBILE_QUERY) widthChanges.add(callback as () => void);
      },
      removeEventListener: (_type: unknown, callback: unknown) => {
        if (query === UI_FONT_SIZE_MOBILE_QUERY) widthChanges.delete(callback as () => void);
      },
    }));
    renderPage("/settings/appearance");
    const input = screen.getByTestId("ui-font-size-input");
    expect(input).toHaveValue(15);
    act(() => {
      narrow = false;
      widthChanges.forEach((callback) => callback());
    });
    expect(input).toHaveValue(14);
    fireEvent.focus(input);
    fireEvent.blur(input);
    expect(localStorage.getItem("omnigent:ui-font-size")).toBeNull();
    expect(input).toHaveValue(14);
    act(() => {
      narrow = true;
      widthChanges.forEach((callback) => callback());
    });
    expect(input).toHaveValue(15);
    fireEvent.click(screen.getByTestId("ui-font-size-inc"));
    expect(input).toHaveValue(16);
    act(() => {
      narrow = false;
      widthChanges.forEach((callback) => callback());
    });
    expect(input).toHaveValue(16);
  });

  it("retains the applied font size when saving a font choice fails", () => {
    localStorage.setItem("omnigent:ui-font-size", "18");
    let widthChange = () => {};
    vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
      matches: query === UI_FONT_SIZE_MOBILE_QUERY,
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: (_type: unknown, callback: unknown) => {
        if (query === UI_FONT_SIZE_MOBILE_QUERY) widthChange = callback as () => void;
      },
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    }));
    renderPage("/settings/appearance");
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("quota");
    });
    fireEvent.click(screen.getByTestId("ui-font-size-dec"));
    expect(screen.getByTestId("ui-font-size-input")).toHaveValue(17);
    expect(document.documentElement.style.getPropertyValue("--desktop-ui-font-size")).toBe("17px");
    act(() => widthChange());
    expect(screen.getByTestId("ui-font-size-input")).toHaveValue(17);
    cleanup();
    renderPage("/settings/appearance");
    expect(screen.getByTestId("ui-font-size-input")).toHaveValue(17);
  });

  it("disables the steppers at the min and max bounds", () => {
    localStorage.setItem("omnigent:ui-font-size", "18");
    renderPage("/settings/appearance");
    // At the 18px max, only the increase button is disabled.
    expect(screen.getByTestId("ui-font-size-inc")).toBeDisabled();
    expect(screen.getByTestId("ui-font-size-dec")).not.toBeDisabled();

    cleanup();
    localStorage.setItem("omnigent:ui-font-size", "11");
    renderPage("/settings/appearance");
    // At the 11px min, only the decrease button is disabled.
    expect(screen.getByTestId("ui-font-size-dec")).toBeDisabled();
    expect(screen.getByTestId("ui-font-size-inc")).not.toBeDisabled();
  });

  it("shows the empty font family default and applies + persists a typed name", () => {
    localStorage.clear();
    document.documentElement.style.removeProperty("--ui-font-family");
    renderPage("/settings/appearance");
    const input = screen.getByTestId("ui-font-family-input") as HTMLInputElement;
    // No stored preference → empty input, System-default placeholder, no override.
    expect(input.value).toBe("");
    expect(input.placeholder).toBe("System default");
    expect(document.documentElement.style.getPropertyValue("--ui-font-family")).toBe("");
    // Reset has nothing to do at the default.
    expect(screen.getByTestId("ui-font-family-reset")).toBeDisabled();

    fireEvent.change(input, { target: { value: "Inter" } });
    expect(input.value).toBe("Inter");
    // The choice is persisted so it survives a refresh...
    expect(localStorage.getItem("omnigent:ui-font-family")).toBe(JSON.stringify("Inter"));
    // ...and applied live to the document root, with the system stack appended
    // so an uninstalled/partial name degrades to the default sans, not serif.
    expect(document.documentElement.style.getPropertyValue("--ui-font-family")).toBe(
      "Inter, var(--font-sans)",
    );
    expect(screen.getByTestId("ui-font-family-reset")).not.toBeDisabled();
  });

  it("reset restores the system default font family", () => {
    localStorage.setItem("omnigent:ui-font-family", JSON.stringify("Georgia"));
    renderPage("/settings/appearance");
    const input = screen.getByTestId("ui-font-family-input") as HTMLInputElement;
    // The control reflects the stored preference on mount.
    expect(input.value).toBe("Georgia");

    fireEvent.click(screen.getByTestId("ui-font-family-reset"));
    // Reset clears the field, the applied property, and the stored key.
    expect(input.value).toBe("");
    expect(document.documentElement.style.getPropertyValue("--ui-font-family")).toBe("");
    expect(localStorage.getItem("omnigent:ui-font-family")).toBeNull();
  });

  it("resets every appearance preference back to product defaults", () => {
    localStorage.clear();
    renderPage("/settings/appearance");
    render(<SwipeActionsProbe />);

    // Tweak a representative set of appearance preferences.
    mocks.theme = "dark";
    fireEvent.click(screen.getByTestId("theme-dark"));
    fireEvent.click(screen.getByTestId("terminal-theme-dark"));
    fireEvent.change(screen.getByTestId("color-theme-select") as HTMLSelectElement, {
      target: { value: "github" },
    });
    fireEvent.click(screen.getByTestId("transcript-view-default-terminal"));
    fireEvent.click(screen.getByTestId("workspace-panel-default-open"));
    fireEvent.click(screen.getByTestId("workspace-tab-default-subagents"));
    fireEvent.click(screen.getByRole("button", { name: "Pin Changes" }));
    fireEvent.click(screen.getByTestId("hide-unconfigured-harnesses-toggle"));
    fireEvent.click(screen.getByTestId("fold-assistant-narration-toggle"));
    fireEvent.click(screen.getByTestId("full-width-chat-toggle"));
    fireEvent.change(screen.getByTestId("project-folder-page-size-input"), {
      target: { value: "3" },
    });
    fireEvent.click(screen.getByTestId("project-folder-collapse-toggle"));
    fireEvent.click(screen.getByTestId("session-row-quick-actions-toggle"));
    const folderPagination = renderHook(() => [
      useProjectFolderCollapse(),
      useProjectFolderPageSize(),
    ]);
    expect(folderPagination.result.current).toEqual([false, 3]);
    fireEvent.click(screen.getByTestId("ui-font-size-inc"));
    fireEvent.click(screen.getByTestId("ui-font-size-inc"));
    fireEvent.change(screen.getByTestId("ui-font-family-input") as HTMLInputElement, {
      target: { value: "Inter" },
    });
    fireEvent.click(screen.getByTestId("code-font-size-inc"));
    fireEvent.click(screen.getByTestId("code-font-size-inc"));
    fireEvent.change(screen.getByTestId("code-font-family-input") as HTMLInputElement, {
      target: { value: "Fira Code" },
    });
    fireEvent.click(screen.getByTestId("heavier-code-text-toggle"));
    localStorage.setItem("omnigent:hidden-picker-agents", '["polly"]');
    localStorage.setItem(
      "omnigent:swipe-actions",
      JSON.stringify({ left: "archive", right: "none" }),
    );
    fireEvent(window, new StorageEvent("storage", { key: "omnigent:swipe-actions" }));
    expect(screen.getByTestId("swipe-action-right")).toHaveAccessibleName("Swipe right: None");
    expect(screen.getByTestId("swipe-actions-probe")).toHaveTextContent("archive/none");
    // Code block wrap is toggled from a code block, not this page.
    act(() => writeCodeBlockWordWrap(false));
    const codeWrap = renderHook(() => useCodeBlockWordWrap());
    expect(codeWrap.result.current).toBe(false);

    // Sanity: the non-default choices were persisted.
    expect(localStorage.getItem("omnigent:terminal-theme")).toBe("dark");
    expect(localStorage.getItem("omnigent:default-transcript-view")).toBe("terminal");
    expect(localStorage.getItem("omnigent:ui-theme-palette")).toBe(JSON.stringify("github"));
    expect(localStorage.getItem("omnigent:default-workspace-panel")).toBe("open");
    expect(localStorage.getItem("omnigent:default-workspace-tab")).toBe("subagents");
    expect(localStorage.getItem("omnigent:ui-font-size")).toBe("16");
    expect(localStorage.getItem("omnigent:code-font-size")).toBe("15");
    expect(localStorage.getItem("omnigent:code-font-weight")).toBe("500");
    expect(localStorage.getItem("omnigent:fold-assistant-narration")).toBe("true");
    expect(localStorage.getItem("omnigent:full-width-chat")).toBe("true");
    expect(screen.getByTestId("fold-assistant-narration-toggle")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(localStorage.getItem("omnigent:session-row-quick-actions")).toBe("false");
    expect(screen.getByTestId("session-row-quick-actions-toggle")).toHaveAttribute(
      "aria-checked",
      "false",
    );

    // Open the confirmation dialog and confirm the reset.
    fireEvent.click(screen.getByTestId("reset-appearance-button"));
    fireEvent.click(screen.getByTestId("reset-appearance-confirm"));

    // Mode is restored to "system".
    expect(mocks.setTheme).toHaveBeenCalledWith("system");

    // Fonts are back to their defaults.
    expect((screen.getByTestId("ui-font-size-input") as HTMLInputElement).value).toBe("14");
    expect((screen.getByTestId("ui-font-family-input") as HTMLInputElement).value).toBe("");
    expect((screen.getByTestId("code-font-size-input") as HTMLInputElement).value).toBe("13");
    expect((screen.getByTestId("code-font-family-input") as HTMLInputElement).value).toBe("");
    expect(document.documentElement.style.getPropertyValue("--desktop-ui-font-size")).toBe("");
    expect(document.documentElement.style.getPropertyValue("--ui-font-family")).toBe("");
    expect(localStorage.getItem("omnigent:ui-font-size")).toBeNull();
    expect(localStorage.getItem("omnigent:code-font-size")).toBeNull();
    expect(localStorage.getItem("omnigent:code-font-weight")).toBeNull();
    expect(localStorage.getItem(CODE_BLOCK_WORD_WRAP_STORAGE_KEY)).toBeNull();
    expect(codeWrap.result.current).toBe(true);

    // Color theme is back to Omnigent.
    expect((screen.getByTestId("color-theme-select") as HTMLSelectElement).value).toBe("omni");
    expect(document.documentElement.getAttribute("data-theme")).toBeNull();

    // Terminal theme, transcript view, workspace defaults, and harness visibility are restored.
    expect(screen.getByTestId("terminal-theme-auto")).toHaveAttribute("aria-checked", "true");
    expect(screen.getByTestId("transcript-view-default-chat")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(screen.getByTestId("workspace-panel-default-collapsed")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(screen.getByTestId("workspace-tab-default-files")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(localStorage.getItem("omnigent:default-workspace-tab")).toBeNull();
    expect(localStorage.getItem("omnigent:pinned-workspace-tabs")).toBeNull();
    expect(screen.getByRole("button", { name: "Pin Changes" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(screen.getByTestId("hide-unconfigured-harnesses-toggle")).toHaveAttribute(
      "aria-checked",
      "false",
    );
    expect(screen.getByTestId("fold-assistant-narration-toggle")).toHaveAttribute(
      "aria-checked",
      "false",
    );
    expect(localStorage.getItem("omnigent:fold-assistant-narration")).toBeNull();
    expect(localStorage.getItem("omnigent:project-folder-collapse")).toBeNull();
    expect(localStorage.getItem("omnigent:project-folder-page-size")).toBeNull();
    expect(folderPagination.result.current).toEqual([true, 5]);
    expect(localStorage.getItem("omnigent:session-row-quick-actions")).toBeNull();
    expect(screen.getByTestId("session-row-quick-actions-toggle")).toHaveAttribute(
      "aria-checked",
      "true",
    );
    expect(localStorage.getItem("omnigent:hidden-picker-agents")).toBeNull();
    expect(screen.getByTestId("swipe-action-right")).toHaveAccessibleName("Swipe right: Archive");
    expect(screen.getByTestId("swipe-action-left")).toHaveAccessibleName("Swipe left: Delete");
    expect(localStorage.getItem("omnigent:swipe-actions")).toBeNull();
    // Rows mounted outside Settings (the sidebar) pick up the defaults too.
    expect(screen.getByTestId("swipe-actions-probe")).toHaveTextContent("delete/archive");
    expect(screen.getByTestId("full-width-chat-toggle")).toHaveAttribute("aria-checked", "false");
    expect(localStorage.getItem("omnigent:full-width-chat")).toBeNull();
    expect(document.documentElement).not.toHaveAttribute("data-full-width-chat");
  });

  it("applies the full-width chat toggle immediately and persists it", () => {
    renderPage("/settings/appearance");
    const toggle = screen.getByTestId("full-width-chat-toggle");
    expect(toggle).toHaveAttribute("aria-checked", "false");

    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-checked", "true");
    expect(localStorage.getItem("omnigent:full-width-chat")).toBe("true");
    expect(document.documentElement).toHaveAttribute("data-full-width-chat", "true");

    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-checked", "false");
    expect(localStorage.getItem("omnigent:full-width-chat")).toBe("false");
    expect(document.documentElement).not.toHaveAttribute("data-full-width-chat");
  });

  it("lets you clear and retype the font size without clamping mid-edit", () => {
    localStorage.setItem("omnigent:ui-font-size", "13");
    renderPage("/settings/appearance");
    const input = screen.getByTestId("ui-font-size-input") as HTMLInputElement;
    expect(input.value).toBe("13");

    // Deleting a digit leaves "1" — below the 11px min. The box must SHOW "1"
    // (free editing) without snapping to 11 or persisting the transient value.
    fireEvent.change(input, { target: { value: "1" } });
    expect(input.value).toBe("1");
    expect(localStorage.getItem("omnigent:ui-font-size")).toBe("13");
    expect(document.documentElement.style.getPropertyValue("--desktop-ui-font-size")).toBe("");

    // Finishing the number to a valid size applies it live and persists it.
    fireEvent.change(input, { target: { value: "18" } });
    expect(input.value).toBe("18");
    expect(localStorage.getItem("omnigent:ui-font-size")).toBe("18");
    expect(document.documentElement.style.getPropertyValue("--desktop-ui-font-size")).toBe("18px");
  });

  it("clamps a below-min entry to the minimum on blur", () => {
    localStorage.setItem("omnigent:ui-font-size", "16");
    renderPage("/settings/appearance");
    const input = screen.getByTestId("ui-font-size-input") as HTMLInputElement;

    fireEvent.change(input, { target: { value: "1" } });
    fireEvent.blur(input);
    // On blur the draft settles to the clamped minimum.
    expect(input.value).toBe("11");
    expect(localStorage.getItem("omnigent:ui-font-size")).toBe("11");
  });

  it("reverts an empty entry to the committed size on blur", () => {
    localStorage.setItem("omnigent:ui-font-size", "15");
    renderPage("/settings/appearance");
    const input = screen.getByTestId("ui-font-size-input") as HTMLInputElement;

    fireEvent.change(input, { target: { value: "" } });
    expect(input.value).toBe("");
    fireEvent.blur(input);
    // An empty field restores the last committed value rather than a bogus one.
    expect(input.value).toBe("15");
    expect(localStorage.getItem("omnigent:ui-font-size")).toBe("15");
  });

  it("places the Sidebar group after Workspace with Show more on and 5 sessions by default", () => {
    localStorage.clear();
    renderPage("/settings/appearance");
    const sidebarGroup = screen.getByTestId("settings-group-sidebar");
    expect(screen.getByTestId("settings-group-workspace").nextElementSibling).toBe(sidebarGroup);
    const toggle = within(sidebarGroup).getByRole("switch", {
      name: 'Collapse project sessions behind "Show more"',
    });
    expect(toggle).toHaveAttribute("aria-checked", "true");
    expect(
      within(sidebarGroup).getByRole("spinbutton", { name: 'Sessions to show before "Show more"' }),
    ).toHaveValue(5);
    expect(localStorage.getItem("omnigent:project-folder-collapse")).toBeNull();
    expect(localStorage.getItem("omnigent:project-folder-page-size")).toBeNull();
  });

  it("hides the session count while Show more is off and keeps it for when it returns", () => {
    localStorage.setItem("omnigent:project-folder-page-size", "3");
    renderPage("/settings/appearance");
    const toggle = screen.getByTestId("project-folder-collapse-toggle");

    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-checked", "false");
    expect(localStorage.getItem("omnigent:project-folder-collapse")).toBe("false");
    expect(screen.queryByTestId("project-folder-page-size-input")).not.toBeInTheDocument();

    fireEvent.click(toggle);
    expect(localStorage.getItem("omnigent:project-folder-collapse")).toBeNull();
    expect(screen.getByTestId("project-folder-page-size-input")).toHaveValue(3);
  });

  it("saves a custom session count that survives a reload", () => {
    localStorage.clear();
    renderPage("/settings/appearance");
    fireEvent.change(screen.getByTestId("project-folder-page-size-input"), {
      target: { value: "3" },
    });
    expect(localStorage.getItem("omnigent:project-folder-page-size")).toBe("3");

    cleanup();
    renderPage("/settings/appearance");
    expect(screen.getByTestId("project-folder-page-size-input")).toHaveValue(3);
  });

  // Other rejected entries are covered by projectFolderPaginationPreferences.test.ts.
  it.each(["51", ""])("keeps the last valid session count when %j is entered", (entry) => {
    localStorage.setItem("omnigent:project-folder-page-size", "7");
    renderPage("/settings/appearance");
    const input = screen.getByTestId("project-folder-page-size-input") as HTMLInputElement;

    fireEvent.change(input, { target: { value: entry } });
    expect(localStorage.getItem("omnigent:project-folder-page-size")).toBe("7");
    fireEvent.blur(input);
    expect(input.value).toBe("7");
  });

  it("shows the default code font size and steps it up, persisting the choice", () => {
    localStorage.clear();
    renderPage("/settings/appearance");
    const input = screen.getByTestId("code-font-size-input") as HTMLInputElement;
    // The code font keeps its own 13px default.
    expect(input.value).toBe("13");

    fireEvent.click(screen.getByTestId("code-font-size-inc"));
    expect(input.value).toBe("14");
    // Persisted under the code-font key (distinct from the chrome font's) so it
    // survives a refresh. It doesn't use --desktop-ui-font-size — the pref
    // reaches the editor/terminal imperatively, not via a CSS variable.
    expect(localStorage.getItem("omnigent:code-font-size")).toBe("14");
  });

  it("disables the code font steppers at the min and max bounds", () => {
    localStorage.setItem("omnigent:code-font-size", "24");
    renderPage("/settings/appearance");
    // At the 24px max, only the increase button is disabled.
    expect(screen.getByTestId("code-font-size-inc")).toBeDisabled();
    expect(screen.getByTestId("code-font-size-dec")).not.toBeDisabled();

    cleanup();
    localStorage.setItem("omnigent:code-font-size", "10");
    renderPage("/settings/appearance");
    // At the 10px min, only the decrease button is disabled.
    expect(screen.getByTestId("code-font-size-dec")).toBeDisabled();
    expect(screen.getByTestId("code-font-size-inc")).not.toBeDisabled();
  });

  it("lets you clear and retype the code font size, clamping below-min on blur", () => {
    localStorage.setItem("omnigent:code-font-size", "13");
    renderPage("/settings/appearance");
    const input = screen.getByTestId("code-font-size-input") as HTMLInputElement;
    expect(input.value).toBe("13");

    // Backspacing to "1" is below the 10px min: the box SHOWS "1" (free editing)
    // without snapping or persisting the transient value.
    fireEvent.change(input, { target: { value: "1" } });
    expect(input.value).toBe("1");
    expect(localStorage.getItem("omnigent:code-font-size")).toBe("13");

    // Finishing to a valid size applies + persists it.
    fireEvent.change(input, { target: { value: "20" } });
    expect(input.value).toBe("20");
    expect(localStorage.getItem("omnigent:code-font-size")).toBe("20");

    // A still-out-of-range draft clamps to the minimum on blur.
    fireEvent.change(input, { target: { value: "2" } });
    fireEvent.blur(input);
    expect(input.value).toBe("10");
    expect(localStorage.getItem("omnigent:code-font-size")).toBe("10");
  });

  it("shows the empty code font family default and applies + persists a typed name", () => {
    localStorage.clear();
    renderPage("/settings/appearance");
    const input = screen.getByTestId("code-font-family-input") as HTMLInputElement;
    // No stored preference → empty input, editor-default placeholder.
    expect(input.value).toBe("");
    expect(input.placeholder).toBe("Editor default");
    // Reset has nothing to do at the default.
    expect(screen.getByTestId("code-font-family-reset")).toBeDisabled();

    fireEvent.change(input, { target: { value: "Fira Code" } });
    expect(input.value).toBe("Fira Code");
    // The choice is persisted under the code-font family key so it survives a refresh.
    expect(localStorage.getItem("omnigent:code-font-family")).toBe(JSON.stringify("Fira Code"));
    expect(screen.getByTestId("code-font-family-reset")).not.toBeDisabled();
  });

  it("reset restores the default code font family", () => {
    localStorage.setItem("omnigent:code-font-family", JSON.stringify("JetBrains Mono"));
    renderPage("/settings/appearance");
    const input = screen.getByTestId("code-font-family-input") as HTMLInputElement;
    // The control reflects the stored preference on mount.
    expect(input.value).toBe("JetBrains Mono");

    fireEvent.click(screen.getByTestId("code-font-family-reset"));
    // Reset clears the field and the stored key.
    expect(input.value).toBe("");
    expect(localStorage.getItem("omnigent:code-font-family")).toBeNull();
  });

  it("shows and persists the code font weight", () => {
    localStorage.clear();
    renderPage("/settings/appearance");
    const toggle = screen.getByTestId("heavier-code-text-toggle");
    expect(toggle).toHaveAttribute("aria-checked", "false");

    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-checked", "true");
    expect(localStorage.getItem("omnigent:code-font-weight")).toBe("500");
  });

  it("maps legacy font weights to the supported presets", () => {
    localStorage.setItem("omnigent:code-font-weight", "900");
    renderPage("/settings/appearance");
    expect(screen.getByTestId("heavier-code-text-toggle")).toHaveAttribute("aria-checked", "true");

    cleanup();
    localStorage.setItem("omnigent:code-font-weight", "100");
    renderPage("/settings/appearance");
    expect(screen.getByTestId("heavier-code-text-toggle")).toHaveAttribute("aria-checked", "false");
  });

  it("defaults bare /settings to General regardless of login mode", () => {
    renderPage("/settings");
    expect(screen.getByRole("heading", { name: "General" })).toBeInTheDocument();

    cleanup();
    mocks.accountsEnabled = false;
    mocks.loginUrl = null;
    renderPage("/settings");
    expect(screen.getByRole("heading", { name: "General" })).toBeInTheDocument();
  });

  it("renders the Account section at /settings/account for any login session", async () => {
    renderPage("/settings/account");
    await waitFor(() => expect(screen.getByText("alice")).toBeInTheDocument());

    // Header single-user (no login_url) → the section renders nothing even at
    // its URL.
    cleanup();
    mocks.accountsEnabled = false;
    mocks.loginUrl = null;
    renderPage("/settings/account");
    expect(screen.queryByText("alice")).toBeNull();
  });

  it("shows account identity after a transient probe recovers without remounting", async () => {
    mocks.me = null;
    const view = renderPage("/settings/account");
    await act(async () => {});
    expect(screen.queryByText("alice")).not.toBeInTheDocument();

    mocks.me = { id: "alice", is_admin: true };
    act(() => {
      for (const listener of identityUpdates) listener();
    });

    expect(await screen.findByText("alice")).toBeInTheDocument();
    expect(screen.getByText("(admin)")).toBeInTheDocument();
    view.unmount();
    expect(identityUpdates.size).toBe(0);
  });

  it("persists an Updates mode change through the desktop bridge", async () => {
    const { bridge } = installUpdateBridge();

    renderPage("/settings/updates");
    expect(await screen.findByRole("heading", { name: "Updates" })).toBeInTheDocument();

    const select = screen.getByRole("combobox", { name: "Update mode" }) as HTMLSelectElement;
    expect(select.value).toBe("default");
    fireEvent.change(select, { target: { value: "manual" } });

    await waitFor(() => {
      expect(bridge.setConfig).toHaveBeenCalledWith({ mode: "manual" });
    });
  });

  it("renders each Updates row from its Settings catalog entry", async () => {
    installUpdateBridge();

    renderPage("/settings/updates");
    expect(await screen.findByRole("heading", { name: "Updates" })).toBeInTheDocument();

    for (const id of ["update-mode", "install-updates-on-quit", "check-for-updates"]) {
      expect(document.querySelector(`[data-settings-item="${id}"]`)).not.toBeNull();
    }
    expect(document.getElementById(settingsDescriptionId(UPDATE_MODE_ENTRY))).toHaveTextContent(
      UPDATE_MODE_ENTRY.description,
    );
    expect(
      screen.getByRole("switch", { name: "Install downloaded updates on next quit" }),
    ).toBeInTheDocument();
  });

  it("surfaces manual update-check failures in Settings", async () => {
    // electron-updater's HTTP error for a blocked feed request, as older shells forward it.
    const olderShellHttpError =
      '429 \n"method: GET url: https://updates.example/latest-mac.yml?noCache=1\\n\\nData:\\n' +
      "<html><head><title>Security Checkpoint</title></head>" +
      '<body><noscript>Enable JavaScript to continue</noscript></body></html>\\n"\n' +
      'Headers: {\n  "content-type": "text/html; charset=utf-8"\n}';
    const currentShellMessage =
      "The update server returned HTTP 429 (Too Many Requests). Try again later.";
    const ipcPrefix = "Error invoking remote method 'omnigent:update-check':";
    const { bridge, emitStatus } = installUpdateBridge();
    vi.mocked(bridge.check)
      .mockRejectedValueOnce(new Error("Cannot find latest.yml: 404"))
      .mockRejectedValueOnce(
        new Error(
          `${ipcPrefix} HttpError: ${olderShellHttpError.replace("429 ", "403 Forbidden")}`,
        ),
      )
      .mockRejectedValueOnce(new Error(`${ipcPrefix} Error: ${currentShellMessage}`))
      .mockRejectedValueOnce(new Error(`${ipcPrefix} Error: `));

    renderPage("/settings/updates");
    expect(await screen.findByRole("heading", { name: "Updates" })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Check for updates now" }));

    expect(await screen.findByText("Last check failed")).toBeInTheDocument();
    expect(screen.getByText("Cannot find latest.yml: 404")).toBeInTheDocument();

    emitStatus({ state: "checking" });
    await waitFor(() => {
      expect(screen.queryByText("Cannot find latest.yml: 404")).toBeNull();
    });

    emitStatus({ state: "idle", lastError: "Feed provider failed" });
    expect(await screen.findByText("Feed provider failed")).toBeInTheDocument();

    emitStatus({ state: "error-security", lastError: "sha512 checksum mismatch\nexpected: abc" });
    expect(await screen.findByText("sha512 checksum mismatch")).toBeInTheDocument();
    expect(screen.queryByText(/expected: abc/)).toBeNull();

    emitStatus({ state: "idle", lastError: "x".repeat(400) });
    expect(await screen.findByText(`${"x".repeat(299)}…`)).toBeInTheDocument();

    emitStatus({ state: "idle", lastError: olderShellHttpError });
    expect(
      await screen.findByText("The update server returned HTTP 429. Try again later."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Security Checkpoint|Headers:/)).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Check for updates now" }));
    expect(await screen.findByText("The update server returned HTTP 403.")).toBeInTheDocument();
    expect(screen.queryByText(/Security Checkpoint|Error invoking remote method/)).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Check for updates now" }));
    expect(await screen.findByText(currentShellMessage)).toBeInTheDocument();
    expect(screen.queryByText(/Error invoking remote method/)).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Check for updates now" }));
    expect(await screen.findByText("No details were reported.")).toBeInTheDocument();
    expect(screen.getByText("Last check failed")).toBeInTheDocument();
  });

  it("unsubscribes from update status events when Settings unmounts", async () => {
    const { unsubscribe } = installUpdateBridge();

    const { unmount } = renderPage("/settings/updates");
    expect(await screen.findByRole("heading", { name: "Updates" })).toBeInTheDocument();

    unmount();

    expect(unsubscribe).toHaveBeenCalledTimes(1);
  });

  it("hides the Updates section outside the Electron shell", () => {
    renderPage("/settings/updates");
    expect(screen.queryByRole("heading", { name: "Updates" })).toBeNull();
  });

  it("renders the Account section under OIDC (accounts off, login_url set)", async () => {
    // #1489: an SSO user must be able to see their identity and sign out.
    mocks.accountsEnabled = false;
    mocks.loginUrl = "/auth/login";
    renderPage("/settings/account");
    await waitFor(() => expect(screen.getByText("alice")).toBeInTheDocument());
    // Change password is accounts-only — hidden under OIDC.
    expect(screen.queryByRole("button", { name: /Change password/ })).toBeNull();
    // Sign out is still available.
    expect(screen.getByRole("button", { name: /Sign out/ })).toBeInTheDocument();
  });

  it("renders the Members section at /settings/members when accounts is on", async () => {
    renderPage("/settings/members");
    expect(await screen.findByText("members-page-stub")).toBeInTheDocument();
    expect(screen.queryByText("policies-page-stub")).toBeNull();
  });

  it("renders the Policies section at /settings/policies when accounts is on", async () => {
    renderPage("/settings/policies");
    expect(await screen.findByText("policies-page-stub")).toBeInTheDocument();
    expect(screen.queryByText("members-page-stub")).toBeNull();
  });

  it("renders Admin General at /settings/admin", async () => {
    mocks.nestedAgents = true;
    renderPage("/settings/admin");
    expect(await screen.findByText("admin-general-page-stub")).toBeInTheDocument();
  });

  it("still renders the admin sections when accounts is off (OIDC)", async () => {
    // #1489: Members / Policies are admin surfaces valid under OIDC too. The
    // page itself self-gates to admins (and runs read-only under OIDC); the
    // SettingsPage no longer withholds the section based on accounts_enabled.
    mocks.accountsEnabled = false;
    renderPage("/settings/members");
    expect(await screen.findByText("members-page-stub")).toBeInTheDocument();
  });

  it("no longer links to Members / Policies from the Account section", async () => {
    // They moved to the sidebar nav (Admin group); the Account section — even
    // for an admin — must not re-link to them, or we'd be back to navigating
    // away from /settings.
    mocks.me = { id: "alice", is_admin: true };
    renderPage("/settings/account");
    await waitFor(() => expect(screen.getByText("alice")).toBeInTheDocument());
    expect(screen.queryByRole("link", { name: /Members/ })).toBeNull();
    expect(screen.queryByRole("link", { name: /Policies/ })).toBeNull();
  });

  it("shows an empty default base branch by default and persists a typed value", () => {
    localStorage.clear();
    renderPage("/settings/git");
    expect(screen.getByRole("heading", { name: "Git" })).toBeInTheDocument();
    const input = screen.getByTestId("settings-default-base-branch-input") as HTMLInputElement;
    // Nothing stored → blank field, so the composer won't auto-fill.
    expect(input.value).toBe("");

    fireEvent.change(input, { target: { value: "main" } });
    expect(input.value).toBe("main");
    // The choice persists so the composer can read it on the next new branch.
    expect(localStorage.getItem("omnigent:default-base-branch")).toBe("main");
  });

  it("reflects a stored default base branch on mount", () => {
    localStorage.setItem("omnigent:default-base-branch", "develop");
    renderPage("/settings/git");
    const input = screen.getByTestId("settings-default-base-branch-input") as HTMLInputElement;
    expect(input.value).toBe("develop");
  });

  it("clears the default base branch preference when emptied", () => {
    localStorage.setItem("omnigent:default-base-branch", "main");
    renderPage("/settings/git");
    const input = screen.getByTestId("settings-default-base-branch-input") as HTMLInputElement;
    expect(input.value).toBe("main");

    // Emptying the field turns auto-fill off — the key is removed, not stored blank.
    fireEvent.change(input, { target: { value: "" } });
    expect(input.value).toBe("");
    expect(localStorage.getItem("omnigent:default-base-branch")).toBeNull();
  });

  it("renders the Archived sessions rows from their Settings catalog entries", () => {
    mocks.conversations = [conv("conv_archived", { archived: true, title: "Old chat" })];
    renderPage("/settings/archived");

    expect(document.querySelector('[data-settings-item="archived-sessions"]')).not.toBeNull();
    expect(
      document.querySelector('[data-settings-control="archived-sessions:select"]'),
    ).not.toBeNull();
    expect(
      screen.getByRole("combobox", { name: "Mark archived sessions as expired after" }),
    ).toBeInTheDocument();
    const row = screen.getByTestId("archived-row");
    expect(row.querySelector('[data-settings-row-action="delete"]')).not.toBeNull();
    expect(row.querySelector('[data-settings-row-action="unarchive"]')).not.toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Select" }));
    expect(screen.getByRole("button", { name: "Exit selection mode" })).toBeInTheDocument();
  });

  it("renders the Account rows and the password dialog from their Settings catalog entries", async () => {
    renderPage("/settings/account");
    await screen.findByRole("button", { name: "Sign out" });
    expect(document.querySelector('[data-settings-item="account-sign-out"]')).not.toBeNull();
    expect(
      document.querySelector('[data-settings-control="account-password:change"]'),
    ).not.toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Change password" }));
    expect(screen.getByPlaceholderText("Current password")).toHaveAccessibleName(
      "Current password",
    );
    expect(screen.getByPlaceholderText("New password")).toHaveAccessibleName("New password");
    expect(screen.getByPlaceholderText("Confirm new password")).toHaveAccessibleName(
      "Confirm new password",
    );
    expect(
      document.querySelector('[data-settings-control="account-password:currentPassword"]'),
    ).not.toBeNull();
    expect(
      document.querySelector('[data-settings-control="account-password:submit"]'),
    ).not.toBeNull();
  });

  it("renders the Git rows from their Settings catalog entries", () => {
    renderPage("/settings/git");
    for (const id of ["always-use-worktree", "default-base-branch"]) {
      expect(document.querySelector(`[data-settings-item="${id}"]`)).not.toBeNull();
    }
    expect(
      document
        .querySelector('[data-settings-control="default-base-branch:"]')
        ?.getAttribute("aria-labelledby"),
    ).toBe("settings-default-base-branch-label");
    expect(
      screen.getByRole("switch", { name: "Always use a random worktree" }),
    ).toHaveAccessibleDescription(
      "Use a fresh, randomly named worktree for new sessions in Git workspaces. Project settings override this default.",
    );
    expect(screen.getByRole("textbox", { name: "Default base branch" })).toBeInTheDocument();
  });

  it("renders the delete-worktrees row only when the server enables worktree cleanup", () => {
    renderPage("/settings/git");
    expect(document.querySelector('[data-settings-item="delete-worktrees-on-archive"]')).toBeNull();

    cleanup();
    mocks.archiveWorktreeCleanup = true;
    renderPage("/settings/git");
    expect(
      document.querySelector('[data-settings-item="delete-worktrees-on-archive"]'),
    ).not.toBeNull();
    expect(
      document
        .querySelector('[data-settings-control="delete-worktrees-on-archive:"]')
        ?.getAttribute("aria-labelledby"),
    ).toBe("settings-delete-worktrees-on-archive-label");
  });

  it("renders the Appearance theme rows from their Settings catalog entries", () => {
    renderPage("/settings/appearance");
    for (const id of ["theme-mode", "terminal-theme", "color-theme"]) {
      expect(document.querySelector(`[data-settings-item="${id}"]`)).not.toBeNull();
    }
    expect(
      document
        .querySelector('[data-settings-control="theme-mode:"]')
        ?.getAttribute("aria-labelledby"),
    ).toBe("settings-theme-mode-label");
    expect(
      document
        .querySelector('[data-settings-control="color-theme:accent"]')
        ?.getAttribute("aria-label"),
    ).toMatch(/^Accent: #/);
    expect(
      document.querySelector('[data-settings-control="color-theme:translucentSidebars"]'),
    ).toHaveAttribute("aria-label", "Translucent sidebars");
  });

  it("renders the typography rows and their controls from their Settings catalog entries", () => {
    renderPage("/settings/appearance");
    for (const id of [
      "ui-font-size",
      "ui-font-family",
      "code-font-size",
      "code-font-family",
      "code-font-weight",
    ]) {
      expect(document.querySelector(`[data-settings-item="${id}"]`)).not.toBeNull();
    }
    expect(
      document.querySelector('[data-settings-control="ui-font-size:decrease"]'),
    ).toHaveAttribute("aria-label", "Decrease interface font size");
    expect(
      document.querySelector('[data-settings-control="code-font-weight:toggle"]'),
    ).toHaveAttribute("aria-label", "Use heavier code text");
  });

  it("names the Settings data buttons and opens their dialogs as its overlays", async () => {
    renderPage("/settings/appearance");
    expect(document.querySelector('[data-settings-item="appearance-data"]')).not.toBeNull();
    expect(
      document.querySelector('[data-settings-control="appearance-data:export"]'),
    ).toHaveAttribute("aria-label", "Export");
    fireEvent.click(screen.getByTestId("reset-appearance-button"));
    const dialog = await screen.findByRole("dialog", { name: "Reset appearance?" });
    expect(dialog).toHaveAttribute("data-settings-overlay-owner", "appearance-data:reset");
    expect(
      document.querySelector('[data-settings-control="appearance-data:confirmReset"]'),
    ).toHaveAttribute("aria-label", "Reset");
  });

  it("renders the chat default rows from their Settings catalog entries", async () => {
    renderPage("/settings/appearance");
    for (const id of [
      "transcript-view-default",
      "hide-unconfigured-harnesses",
      "picker-visibility",
      "show-final-answer",
      "peer-session-messages",
    ]) {
      expect(document.querySelector(`[data-settings-item="${id}"]`)).not.toBeNull();
    }
    expect(
      document.querySelector('[data-settings-control="picker-visibility:edit"]'),
    ).toHaveAttribute("aria-label", "Edit");
    expect(
      document.querySelector('[data-settings-control="hide-unconfigured-harnesses:"]'),
    ).toHaveAttribute("aria-labelledby", "settings-hide-unconfigured-harnesses-label");
  });

  it("renders the sidebar rows and their pins from their Settings catalog entries", () => {
    renderPage("/settings/appearance");
    for (const id of [
      "workspace-panel-default",
      "workspace-tabs",
      "default-workspace-tab",
      "session-row-quick-actions",
      "project-folder-pagination",
    ]) {
      expect(document.querySelector(`[data-settings-item="${id}"]`)).not.toBeNull();
    }
    expect(
      document.querySelector('[data-settings-control="workspace-tabs:pinPullRequests"]'),
    ).toHaveAttribute("aria-label", "Pin Pull Requests");
    expect(
      document.querySelector('[data-settings-control="project-folder-pagination:pageSize"]'),
    ).toHaveAttribute("aria-label", 'Sessions to show before "Show more"');
  });

  it("renders the General composer, session and sub-agent rows from their Settings catalog entries", () => {
    renderPage("/settings/general");
    for (const id of [
      "submit-with-mod-enter",
      "always-steer",
      "background-session-titles",
      "open-subagents-in-panel",
      "hold-notifications-for-background-work",
    ]) {
      expect(document.querySelector(`[data-settings-item="${id}"]`)).not.toBeNull();
    }
    expect(
      document
        .querySelector('[data-settings-control="always-steer:"]')
        ?.getAttribute("aria-labelledby"),
    ).toBe("settings-always-steer-label");
  });

  it("renders the General terminal clipboard row from its Settings catalog entry", () => {
    renderPage("/settings/general");
    expect(document.querySelector('[data-settings-item="terminal-clipboard"]')).not.toBeNull();
  });

  it("renders the Sandbox Integrations rows from their Settings catalog entries", async () => {
    mocks.enabledConnections = ["github", "databricks"];
    renderPage("/settings/integrations");
    expect(await screen.findByTestId("github-connect")).toBeInTheDocument();
    expect(await screen.findByTestId("databricks-workspace")).toBeInTheDocument();
    for (const id of ["github-connection", "databricks-connection"]) {
      expect(document.querySelector(`[data-settings-item="${id}"]`)).not.toBeNull();
    }
    expect(
      document.querySelector('[data-settings-control="databricks-connection:workspace"]'),
    ).not.toBeNull();
    expect(screen.getByRole("textbox", { name: "Databricks workspace host" })).toBeInTheDocument();
  });

  it("keeps the GitHub and Databricks rows on the page while their status is checking", () => {
    mocks.enabledConnections = ["github", "databricks"];
    renderPage("/settings/integrations");
    for (const id of ["github-connection", "databricks-connection"]) {
      expect(document.querySelector(`[data-settings-item="${id}"]`)).not.toBeNull();
    }
  });

  it("keeps the integration rows on the page when their status can't be read", async () => {
    mocks.enabledConnections = ["github", "databricks"];
    vi.mocked(fetchGithubStatus).mockRejectedValueOnce(new Error("offline"));
    vi.mocked(fetchDatabricksStatus).mockRejectedValueOnce(new Error("offline"));
    renderPage("/settings/integrations");
    expect(
      await screen.findByText("GitHub status is unavailable.", { selector: "p" }),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Databricks status is unavailable.", { selector: "p" }),
    ).toBeInTheDocument();
    expect(
      document.querySelector('[data-settings-item="github-connection"]')?.textContent,
    ).toContain("GitHub status is unavailable.");
    expect(
      document.querySelector('[data-settings-item="databricks-connection"]')?.textContent,
    ).toContain("Databricks status is unavailable.");
  });

  it("stays on Archived when unarchiving fails", async () => {
    mocks.archiveFails = true;
    mocks.conversations = [conv("conv_archived", { archived: true, title: "Old chat" })];
    renderPage("/settings/archived");

    fireEvent.click(screen.getByTestId("unarchive-conversation"));
    await waitFor(() => expect(mocks.archiveMutate).toHaveBeenCalled());
    await act(async () => {});
    expect(screen.getByTestId("location").textContent).toBe("/settings/archived");
  });

  it.each([
    ["to another section", "/settings/appearance", "/settings/appearance"],
    // The list stays mounted, so only the changed location tells the restore not to navigate.
    ["within Archived", "/settings/archived#archived-sessions:search", "/settings/archived"],
  ])(
    "leaves the user where they went if they move on %s before unarchiving finishes",
    async (_where, destination, expectedPath) => {
      let settle!: () => void;
      mocks.archiveGate = new Promise<void>((resolve) => {
        settle = resolve;
      });
      mocks.conversations = [conv("conv_archived", { archived: true, title: "Old chat" })];
      renderPage("/settings/archived", <Link to={destination}>Move on</Link>);

      fireEvent.click(screen.getByTestId("unarchive-conversation"));
      fireEvent.click(screen.getByRole("link", { name: "Move on" }));
      await act(async () => settle());
      expect(screen.getByTestId("location").textContent).toBe(expectedPath);
    },
  );

  it("renders Archived settings with a native retention select and persists changes", async () => {
    const user = userEvent.setup();
    mocks.projectNames = ["Alpha"];
    mocks.conversations = [conv("conv_archived", { archived: true, title: "Old chat" })];
    renderPage("/settings/archived");

    expect(screen.getByRole("heading", { name: "Archived sessions" })).toBeInTheDocument();
    const retention = screen.getByRole("combobox", {
      name: "Mark archived sessions as expired after",
    }) as HTMLSelectElement;
    expect(retention).toHaveValue("never");
    expect(retention.tagName).toBe("SELECT");

    await user.selectOptions(retention, "30");

    expect(retention).toHaveValue("30");
    expect(localStorage.getItem("omnigent:archived-retention-days")).toBe("30");
  });

  it("deletes an archived session after confirming, with no row-click navigation", () => {
    mocks.conversations = [conv("conv_archived", { archived: true, title: "Old chat" })];
    renderPage("/settings/archived");

    // The row text isn't a link/button target — there's nothing to click into.
    expect(screen.queryByRole("link", { name: /Old chat/ })).toBeNull();

    // Trash → confirm dialog → Delete fires the delete mutation.
    fireEvent.click(screen.getByTestId("delete-archived"));
    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    expect(mocks.deleteMutate).toHaveBeenCalledWith({ id: "conv_archived" });
  });

  it("scopes the archived list to the project picked in the filter", () => {
    mocks.projectNames = ["Alpha", "Beta"];
    mocks.conversations = [
      conv("conv_a", {
        archived: true,
        title: "Alpha chat",
        project_id: "project-Alpha",
        labels: {},
      }),
      conv("conv_b", {
        archived: true,
        title: "Beta chat",
        project_id: "project-Beta",
        labels: {},
        owner: "bob",
      }),
      conv("conv_active"),
    ];
    const events = recordAnalytics();
    renderPage("/settings/archived");

    // "All projects" includes shared archives as well as owned ones.
    expect(screen.getAllByTestId("archived-row")).toHaveLength(2);
    expect(mocks.conversationQuery).toHaveBeenLastCalledWith({
      includeArchived: true,
      project: undefined,
      visibility: "archived",
    });
    const select = screen.getByTestId("archived-project-filter");
    expect(within(select).getByRole("option", { name: "All projects" })).toBeInTheDocument();
    expect(within(select).getByRole("option", { name: "Alpha" })).toBeInTheDocument();
    expect(within(select).getByRole("option", { name: "Beta" })).toBeInTheDocument();

    // Picking a project narrows the list to that project's archived sessions.
    // Select values are discriminated (`project:<name>`), never the raw name.
    fireEvent.change(select, { target: { value: "project:Alpha" } });
    const rows = screen.getAllByTestId("archived-row");
    expect(rows).toHaveLength(1);
    expect(within(rows[0]).getByText("Alpha chat")).toBeInTheDocument();
    // Default visibility maps to "all", whose named-project filter is owner-scoped.
    expect(mocks.conversationQuery).toHaveBeenLastCalledWith({
      includeArchived: true,
      project: "Alpha",
      visibility: undefined,
    });

    // Back to "All projects" restores the full list.
    fireEvent.change(select, { target: { value: "all" } });
    expect(screen.getAllByTestId("archived-row")).toHaveLength(2);
    expect(mocks.conversationQuery).toHaveBeenLastCalledWith({
      includeArchived: true,
      project: undefined,
      visibility: "archived",
    });

    // The project filter reports nothing, so no project's name reaches the host's analytics.
    expect(events.filter((event) => event.type === "value_change")).toEqual([]);
    expect(JSON.stringify(events)).not.toMatch(/Alpha|Beta/);
  });

  it("hides the project filter when no archived session belongs to a project", () => {
    mocks.conversations = [conv("conv_archived", { archived: true, title: "Old chat" })];
    renderPage("/settings/archived");

    expect(screen.queryByTestId("archived-project-filter")).toBeNull();
    expect(screen.getByTestId("archived-row")).toBeInTheDocument();
  });

  it("shows the empty state (and no filter) when there are no archived sessions", () => {
    mocks.conversations = [conv("conv_active")];
    renderPage("/settings/archived");

    expect(screen.getByText("No archived sessions.")).toBeInTheDocument();
    expect(screen.queryByTestId("archived-project-filter")).toBeNull();
  });

  it("shows a project-scoped empty state when the picked project has no rows", () => {
    mocks.projectNames = ["Alpha"];
    mocks.conversations = [
      conv("conv_a", {
        archived: true,
        title: "Alpha chat",
        project_id: "project-Alpha",
        labels: {},
      }),
    ];
    renderPage("/settings/archived");

    const select = screen.getByTestId("archived-project-filter");
    // Drop Alpha's only session so the filtered fetch returns nothing, then
    // pick Alpha (still an option because it's in the scanned name set).
    mocks.conversations = [];
    fireEvent.change(select, { target: { value: "project:Alpha" } });
    expect(screen.getByText("No archived sessions in this project.")).toBeInTheDocument();
  });

  it("offers archived-only projects whose sessions are beyond the first loaded page", () => {
    // The visible list's first page has no Gamma row, but the option scan
    // (useArchivedProjectNames, which pages through everything) found Gamma —
    // this is the gotcha the feature exists for.
    mocks.projectNames = ["Gamma"];
    mocks.conversations = [conv("p1", { archived: true, title: "Page-one chat" })];
    renderPage("/settings/archived");

    const select = screen.getByTestId("archived-project-filter");
    // Gamma is offered even though no Gamma row is in the loaded page.
    expect(within(select).getByRole("option", { name: "Gamma" })).toBeInTheDocument();
  });

  it("treats a project literally named __all__ as a real project, not the clear-filter sentinel", () => {
    mocks.projectNames = ["Other", "__all__"];
    mocks.conversations = [
      conv("x1", { archived: true, title: "Edge chat", project_id: "project-__all__", labels: {} }),
      conv("o1", { archived: true, title: "Other chat", project_id: "project-Other", labels: {} }),
    ];
    renderPage("/settings/archived");

    const select = screen.getByTestId("archived-project-filter");
    // Picking the "__all__" project must FILTER to it (discriminated value
    // `project:__all__`), not clear the filter.
    fireEvent.change(select, { target: { value: "project:__all__" } });
    const rows = screen.getAllByTestId("archived-row");
    expect(rows).toHaveLength(1);
    expect(within(rows[0]).getByText("Edge chat")).toBeInTheDocument();
  });

  it("loads the next page of archived sessions on demand", () => {
    mocks.conversations = [conv("a1", { archived: true, title: "Old chat" })];
    mocks.hasNextPage = true;
    renderPage("/settings/archived");

    fireEvent.click(screen.getByTestId("archived-load-more"));
    expect(mocks.fetchNextPage).toHaveBeenCalled();
  });

  it("lists archived sessions, searches them once typing pauses, and unarchives a match", async () => {
    mocks.conversations = [
      conv("conv_active", { title: "Deploy notes" }),
      conv("conv_deploy", { archived: true, title: "Deploy checklist" }),
      conv("conv_lunch", { archived: true, title: "Lunch plans" }),
    ];
    vi.useFakeTimers();
    try {
      renderPage("/settings/archived");
      expect(mocks.conversationQuery).toHaveBeenLastCalledWith({
        includeArchived: true,
        project: undefined,
        visibility: "archived",
      });
      // Active sessions stay out of the Archived list.
      expect(screen.getAllByTestId("archived-row")).toHaveLength(2);

      fireEvent.change(screen.getByRole("searchbox", { name: "Search archived sessions" }), {
        target: { value: "  deploy " },
      });
      act(() => vi.advanceTimersByTime(299));
      expect(mocks.conversationSearch).toHaveBeenLastCalledWith("");
      // The trimmed query reaches the list once typing pauses.
      act(() => vi.advanceTimersByTime(1));
      expect(mocks.conversationSearch).toHaveBeenLastCalledWith("deploy");
      const rows = screen.getAllByTestId("archived-row");
      expect(rows).toHaveLength(1);
      expect(within(rows[0]).getByText("Deploy checklist")).toBeInTheDocument();

      fireEvent.click(within(rows[0]).getByTestId("unarchive-conversation"));
      expect(mocks.archiveMutate.mock.calls[0][0]).toEqual({
        id: "conv_deploy",
        archived: false,
      });
      // Unarchiving opens the restored session once the request settles.
      await act(async () => {});
      expect(screen.getByTestId("location").textContent).toBe("/c/conv_deploy");
    } finally {
      vi.useRealTimers();
    }
  });

  it("says it's searching while a search loads", async () => {
    mocks.listLoading = true;
    renderPage("/settings/archived");
    expect(screen.getByText("Loading…")).toBeInTheDocument();

    fireEvent.change(screen.getByRole("searchbox", { name: "Search archived sessions" }), {
      target: { value: "deploy" },
    });
    expect(await screen.findByText("Searching…")).toBeInTheDocument();
  });

  it("names the query when nothing matches and restores the list on clear", async () => {
    mocks.projectNames = ["Alpha"];
    mocks.conversations = [
      conv("conv_a", {
        archived: true,
        title: "Alpha chat",
        project_id: "project-Alpha",
        labels: {},
      }),
      conv("conv_b", { archived: true, title: "Beta chat" }),
    ];
    renderPage("/settings/archived");
    const search = screen.getByRole("searchbox", { name: "Search archived sessions" });

    fireEvent.change(search, { target: { value: "zebra" } });
    expect(await screen.findByText("No archived sessions match “zebra”.")).toBeInTheDocument();
    expect(screen.queryByTestId("archived-row")).toBeNull();

    // The search narrows within a picked project, and the message says so.
    fireEvent.change(screen.getByTestId("archived-project-filter"), {
      target: { value: "project:Alpha" },
    });
    expect(
      screen.getByText("No archived sessions in this project match “zebra”."),
    ).toBeInTheDocument();
    fireEvent.change(search, { target: { value: "alpha" } });
    await waitFor(() => expect(mocks.conversationSearch).toHaveBeenLastCalledWith("alpha"));
    expect(mocks.conversationQuery).toHaveBeenLastCalledWith({
      includeArchived: true,
      project: "Alpha",
      visibility: undefined,
    });
    expect(screen.getAllByTestId("archived-row")).toHaveLength(1);

    // Clearing applies at once, without waiting on the debounce.
    fireEvent.change(screen.getByTestId("archived-project-filter"), { target: { value: "all" } });
    fireEvent.change(search, { target: { value: "" } });
    expect(mocks.conversationSearch).toHaveBeenLastCalledWith("");
    expect(screen.getAllByTestId("archived-row")).toHaveLength(2);
  });

  it("offers Retry instead of an empty state when the search fails", async () => {
    mocks.conversations = [conv("conv_a", { archived: true, title: "Alpha chat" })];
    renderPage("/settings/archived");
    mocks.listError = true;
    fireEvent.change(screen.getByRole("searchbox", { name: "Search archived sessions" }), {
      target: { value: "zebra" },
    });

    expect(await screen.findByText("Couldn't search archived sessions.")).toBeInTheDocument();
    expect(screen.queryByText(/No archived sessions/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(mocks.refetch).toHaveBeenCalled();
  });

  it("flags a failed refresh above the results it still shows", () => {
    mocks.listError = true;
    mocks.conversations = [conv("conv_a", { archived: true, title: "Alpha chat" })];
    renderPage("/settings/archived");

    expect(screen.getByText("Couldn't refresh archived sessions.")).toBeInTheDocument();
    expect(screen.getByTestId("archived-row")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(mocks.refetch).toHaveBeenCalled();
  });

  it("retries loading the next page when that is what failed", () => {
    mocks.nextPageError = true;
    mocks.hasNextPage = true;
    mocks.conversations = [conv("conv_a", { archived: true, title: "Alpha chat" })];
    renderPage("/settings/archived");

    expect(screen.getByText("Couldn't load more archived sessions.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(mocks.fetchNextPage).toHaveBeenCalled();
    expect(mocks.refetch).not.toHaveBeenCalled();
  });

  it("keeps Load more available when page 1 has only active rows, then pages to archived", () => {
    // The first page holds only active sessions (archived ones sort onto a
    // later page). This must NOT dead-end on the definitive empty state.
    mocks.pages = [
      [conv("act1", { title: "Active chat" })],
      [conv("arch2", { archived: true, title: "Deep archive" })],
    ];
    renderPage("/settings/archived");

    // No archived rows on page 1, but more pages exist → not the definitive
    // empty state; a pager is offered instead.
    expect(screen.queryByText("No archived sessions.")).toBeNull();
    expect(screen.getByText("No archived sessions on this page.")).toBeInTheDocument();
    expect(screen.getByTestId("archived-load-more")).toBeInTheDocument();

    // Paging forward surfaces the archived row that lived on page 2.
    fireEvent.click(screen.getByTestId("archived-load-more"));
    expect(mocks.fetchNextPage).toHaveBeenCalled();
    expect(screen.getByTestId("archived-row")).toBeInTheDocument();
    expect(screen.getByText("Deep archive")).toBeInTheDocument();
  });

  it("groups archived sessions under date headers", () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    // Use local-time construction so bucket boundaries align with the
    // local-time arithmetic in dateGroupLabel regardless of the test runner's
    // timezone.
    vi.setSystemTime(new Date(2026, 6, 15, 12, 0, 0));

    try {
      const todaySec = new Date(2026, 6, 15, 10, 0, 0).getTime() / 1000;
      const yesterdaySec = new Date(2026, 6, 14, 8, 0, 0).getTime() / 1000;
      const fiveDaysAgoSec = new Date(2026, 6, 10, 8, 0, 0).getTime() / 1000;
      const twentyDaysAgoSec = new Date(2026, 5, 25, 8, 0, 0).getTime() / 1000;
      const oldDate = new Date(2026, 2, 1, 8, 0, 0);
      const oldSec = oldDate.getTime() / 1000;

      mocks.conversations = [
        conv("c_today", { archived: true, title: "Today chat", updated_at: todaySec }),
        conv("c_yesterday", { archived: true, title: "Yesterday chat", updated_at: yesterdaySec }),
        conv("c_week", { archived: true, title: "This week chat", updated_at: fiveDaysAgoSec }),
        conv("c_month", { archived: true, title: "This month chat", updated_at: twentyDaysAgoSec }),
        conv("c_old", { archived: true, title: "Old chat", updated_at: oldSec }),
      ];
      renderPage("/settings/archived");

      expect(screen.getByText("Today")).toBeInTheDocument();
      expect(screen.getByText("Yesterday")).toBeInTheDocument();
      expect(screen.getByText("Previous 7 days")).toBeInTheDocument();
      expect(screen.getByText("Previous 30 days")).toBeInTheDocument();
      // Derive the expected label the same way the component does so the
      // assertion is locale-independent.
      const expectedOldLabel = oldDate.toLocaleDateString(undefined, {
        month: "long",
        year: "numeric",
      });
      expect(screen.getByText(expectedOldLabel)).toBeInTheDocument();

      expect(screen.getAllByTestId("archived-row")).toHaveLength(5);
    } finally {
      vi.useRealTimers();
    }
  });

  it("enters selection mode and selects rows via click", () => {
    mocks.conversations = [
      conv("a1", { archived: true, title: "Chat A" }),
      conv("a2", { archived: true, title: "Chat B" }),
    ];
    renderPage("/settings/archived");

    fireEvent.click(screen.getByTestId("archived-toggle-selection"));
    const rows = screen.getAllByTestId("archived-row");
    expect(rows).toHaveLength(2);

    // Clicking a row in selection mode toggles its checkbox.
    fireEvent.click(rows[0]);
    expect(screen.getByText("1 selected")).toBeInTheDocument();

    fireEvent.click(rows[1]);
    expect(screen.getByText("2 selected")).toBeInTheDocument();

    // Clicking again deselects.
    fireEvent.click(rows[0]);
    expect(screen.getByText("1 selected")).toBeInTheDocument();
  });

  it("bulk-deletes selected archived sessions after confirming", () => {
    mocks.conversations = [
      conv("a1", { archived: true, title: "Chat A" }),
      conv("a2", { archived: true, title: "Chat B" }),
    ];
    renderPage("/settings/archived");

    fireEvent.click(screen.getByTestId("archived-toggle-selection"));
    const rows = screen.getAllByTestId("archived-row");
    fireEvent.click(rows[0]);
    fireEvent.click(rows[1]);

    fireEvent.click(screen.getByTestId("archived-bulk-delete"));
    fireEvent.click(screen.getByRole("button", { name: /Delete 2 session/ }));
    expect(mocks.bulkDeleteMutate).toHaveBeenCalledWith({ ids: ["a1", "a2"] }, expect.anything());
  });

  it("bulk-unarchives selected archived sessions", () => {
    mocks.conversations = [
      conv("a1", { archived: true, title: "Chat A" }),
      conv("a2", { archived: true, title: "Chat B" }),
    ];
    renderPage("/settings/archived");

    fireEvent.click(screen.getByTestId("archived-toggle-selection"));
    fireEvent.click(screen.getAllByTestId("archived-row")[0]);

    fireEvent.click(screen.getByTestId("archived-bulk-unarchive"));
    expect(mocks.bulkArchiveMutate).toHaveBeenCalledWith(
      { ids: ["a1"], archived: false },
      expect.anything(),
    );
  });

  it("exits selection mode and clears selection", () => {
    mocks.conversations = [conv("a1", { archived: true, title: "Chat A" })];
    renderPage("/settings/archived");

    fireEvent.click(screen.getByTestId("archived-toggle-selection"));
    fireEvent.click(screen.getAllByTestId("archived-row")[0]);
    expect(screen.getByText("1 selected")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("archived-exit-selection"));
    expect(screen.queryByText("1 selected")).toBeNull();
    expect(screen.queryByTestId("archived-bulk-delete")).toBeNull();
  });

  it("select-all picks every visible archived row", () => {
    mocks.conversations = [
      conv("a1", { archived: true, title: "Chat A" }),
      conv("a2", { archived: true, title: "Chat B" }),
      conv("a3", { archived: true, title: "Chat C" }),
    ];
    renderPage("/settings/archived");

    fireEvent.click(screen.getByTestId("archived-toggle-selection"));
    fireEvent.click(screen.getByRole("button", { name: "Select all" }));
    expect(screen.getByText("3 selected")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Deselect all" }));
    expect(screen.getByText("None selected")).toBeInTheDocument();
  });

  it("hides the Select button when there are no archived sessions", () => {
    mocks.conversations = [conv("conv_active")];
    renderPage("/settings/archived");

    expect(screen.queryByTestId("archived-toggle-selection")).toBeNull();
  });
});
