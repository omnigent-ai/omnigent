import {
  hoverIntoActionsPanel,
  openActionsPanelMore,
  setSidebarWidth,
} from "@/test/sidebarTestHelpers";
import { chooseSidebarOwners } from "@/test/sidebarMockHelpers";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";

vi.mock("@/hooks/useScopeCache", () => import("@/test/mockScopeCache"));
import { SidebarDataProvider } from "@/hooks/useSidebarData";
// Tests for the sidebar conversation-row quick actions:
//   1. A desktop quick pin/unpin button (`quick-pin-conversation`) and a
//      mobile-only kebab Pin item (`pin-conversation`) — two affordances for
//      the same pin toggle, split by viewport (responsive Tailwind classes).
//   2. Double-clicking a row to enter inline rename (ConversationRow's
//      `onDoubleClick`), gated on edit permission.
// See ConversationRow / ConversationEditRow in Sidebar.tsx.

import { useState, useSyncExternalStore, type ReactElement } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  createEvent,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { toast } from "sonner";
import { TooltipProvider } from "@/components/ui/tooltip";
import { ROW_CLICK_SUPPRESS_WINDOW_MS } from "@/hooks/useRowGesture";
import { writeSidebarOwnerFilter } from "@/lib/sessionFilterPreferences";
import type { ServerInfo } from "@/lib/capabilities";
import { factoryKeys } from "@/lib/factoryApi";
import * as identity from "@/lib/identity";
import { ApiError } from "@/lib/apiError";
import type * as ClipboardModule from "@/lib/clipboard";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { type SidebarConfig, sidebarConfig } from "@/lib/sidebarConfig";
import { USER_SESSION_TITLE_MAX_CHARS } from "@/lib/sessionTitles";
import { sessionActionRestrictions, type SessionActionSource } from "@/lib/sessionCapabilities";

vi.mock("@/hooks/useSessionActionRestrictions", () => ({
  useSessionActionRestrictions: (_id: string, source: SessionActionSource) =>
    sessionActionRestrictions(source),
}));

// Hoisted controls drive row mutations, viewport layout, and coarse-pointer
// capability independently inside mock factories.
const mocks = vi.hoisted(() => {
  // Tiny reactive store for the server-authoritative pinned set, so a quick-pin
  // click re-renders the sidebar (mirrors the real query's refetch). Holds ids;
  // the mocked hook maps them onto the loaded conversations.
  const pinnedListeners = new Set<() => void>();
  const pinnedStore = {
    ids: [] as string[],
    subscribe(cb: () => void) {
      pinnedListeners.add(cb);
      return () => pinnedListeners.delete(cb);
    },
    set(ids: string[]) {
      pinnedStore.ids = ids;
      pinnedListeners.forEach((cb) => cb());
    },
    toggle(id: string, pinned: boolean) {
      pinnedStore.set(
        pinned
          ? [id, ...pinnedStore.ids.filter((x) => x !== id)]
          : pinnedStore.ids.filter((x) => x !== id),
      );
    },
  };
  return {
    // `isSuccess`/`isError` drive the row's hold-the-committed-name logic:
    // it keeps showing the new title until the PATCH settles.
    rename: { mutate: vi.fn(), isSuccess: false, isError: false },
    isMobile: false as boolean | undefined,
    anyCoarse: false,
    // Projects surfaced by the picker + the move-to-project mutation, so the
    // mobile in-place project view test can assert both the list and the pick.
    projects: [] as string[],
    projectIcons: {} as Record<string, string | null | undefined>,
    moveToProject: { mutate: vi.fn() },
    createProject: vi.fn(),
    moveToNest: { mutate: vi.fn(), isPending: false },
    searchRows: [] as Conversation[],
    leave: { mutate: vi.fn(), isPending: false },
    // The signed-in viewer. Rows with no `owner` read as owned by them; a row
    // owned by someone else is the shared case Leave applies to.
    viewerId: "viewer@example.com" as string | null,
    conversations: [] as unknown[],
    pinnedStore,
    copyText: vi.fn((_text: string) => Promise.resolve()),
    // Archive + stop mutations let swipe tests verify the archive path does
    // not race the server-owned stop with a client stop.
    archive: { mutate: vi.fn() },
    stopSession: { mutate: vi.fn() },
    // Stop-and-delete, so the swipe→delete test can assert the row deletes only
    // after the confirm dialog is accepted.
    del: { mutate: vi.fn(), reset: vi.fn() },
  };
});

vi.mock("@/lib/clipboard", async (importOriginal) => ({
  ...(await importOriginal<typeof ClipboardModule>()),
  copyText: mocks.copyText,
}));

// Mock the mobile-viewport hook — jsdom doesn't evaluate media queries, so
// drive it explicitly. Defaults to desktop (false); the mobile flyout test
// flips `mocks.isMobile` for the duration of that case.
vi.mock(import("@/hooks/useIsMobileViewport"), async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    // Existing scenarios pin the viewport; undefined exercises the real media query.
    useIsMobileViewport: () => {
      const mobile = actual.useIsMobileViewport();
      return mocks.isMobile ?? mobile;
    },
  };
});

vi.mock("@/hooks/useInputCapabilities", () => ({
  useInputCapabilities: () => ({
    coarsePrimary: mocks.anyCoarse,
    anyCoarse: mocks.anyCoarse,
    hoverPrimary: !mocks.anyCoarse,
  }),
}));

vi.mock("@/hooks/useConversations", async () => {
  const { conversationHooksMock } = await import("@/test/sidebarMockHelpers");
  return {
    ...conversationHooksMock(),
    useStopAndDeleteConversation: () => ({
      mutate: mocks.del.mutate,
      reset: mocks.del.reset,
      isPending: false,
      isError: false,
      variables: undefined,
    }),
    useArchiveConversation: () => mocks.archive,
    useStopSession: () => mocks.stopSession,
    usePinnedConversations: () => {
      const ids = useSyncExternalStore(mocks.pinnedStore.subscribe, () => mocks.pinnedStore.ids);
      const idSet = new Set(ids);
      return {
        data: {
          conversations: (mocks.conversations as { id: string }[]).filter((c) => idSet.has(c.id)),
          filterHonored: true,
        },
        isSuccess: true,
      };
    },
    useTogglePinnedConversation: () => ({
      mutate: ({ id, pinned }: { id: string; pinned: boolean }) =>
        mocks.pinnedStore.toggle(id, pinned),
      // Unpin goes through mutateAsync so the Undo pill waits for the write.
      mutateAsync: ({ id, pinned }: { id: string; pinned: boolean }) => {
        mocks.pinnedStore.toggle(id, pinned);
        return Promise.resolve({});
      },
    }),
    useRenameConversation: () => mocks.rename,
    useLeaveSession: () => mocks.leave,
    useCreateProject: () => ({ mutateAsync: mocks.createProject, isPending: false }),
    useProjects: () => ({
      data: mocks.projects.map((name: string) => ({
        id: `p_${name}`,
        name,
        icon: mocks.projectIcons[name],
      })),
    }),
    useProjectSessions: () => ({
      data: undefined,
      isLoading: false,
      isError: false,
      error: null,
      fetchNextPage: vi.fn(),
      hasNextPage: false,
      isFetchingNextPage: false,
    }),
    useMoveToProject: () => mocks.moveToProject,
    useMoveToNest: () => mocks.moveToNest,
    useSessionSearch: (query: string) => ({
      data: {
        pages: [
          {
            data: mocks.searchRows.filter((row) =>
              row.title?.toLowerCase().includes(query.toLowerCase()),
            ),
          },
        ],
      },
      isFetching: false,
    }),
  };
});

// Heavy sibling widgets pull their own hooks/providers; stub them so this
// test stays scoped to the conversation row.
vi.mock("./AgentTypeFilter", () => ({ AgentTypeFilter: () => null }));
vi.mock("./ReportIssueButton", () => ({ ReportIssueButton: () => null }));
vi.mock("@/components/PermissionsModal", () => ({ PermissionsModal: () => null }));
vi.mock("./ForkSessionDialog", () => ({
  ForkSessionDialog: ({ open, sourceSessionId }: { open: boolean; sourceSessionId: string }) => {
    const [name, setName] = useState("");
    return open ? (
      <div data-testid="fork-session-dialog" data-source-session-id={sourceSessionId}>
        <input
          aria-label="Fork name"
          value={name}
          onChange={(event) => setName(event.target.value)}
        />
      </div>
    ) : null;
  },
}));
// Force a multi-user (non-local) server so the "Shared with me" tab renders —
// jsdom's default loopback origin would otherwise read as single-user and hide
// the tabs the shared-session row actions rely on.
vi.mock("@/components/scheduled/CreateAutomationFromSessionDialog", () => ({
  CreateAutomationFromSessionDialog: ({ conversation }: { conversation: { id: string } }) => (
    <div data-testid="create-automation-dialog" data-conversation-id={conversation.id} />
  ),
}));
vi.mock("@/lib/serverOrigin", () => ({ isCurrentServerLocal: () => false }));
// Pin "who am I": ownership (and therefore Leave, which revokes the viewer's
// own grant) is derived from this id. Unmocked it resolves to null in jsdom,
// which reads as "not the owner" for shared rows but leaves Leave with no id
// to revoke.
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof identity>()),
  getCurrentUserId: () => mocks.viewerId,
  resolveIdentity: () => Promise.resolve(mocks.viewerId),
}));

import { type Conversation, useConversations } from "@/hooks/useConversations";
import { resetReadStateForTests, seedReadState } from "@/hooks/useUnseenConversations";
import { HeaderTitle } from "./HeaderTitle";
import {
  readSwipeActions,
  type SwipeAction,
  type SwipeDirection,
  writeSwipeActions,
} from "@/lib/swipeActionPreferences";
import { SettingsPage } from "@/pages/SettingsPage";
import { Sidebar } from "./Sidebar";

const useConvMock = vi.mocked(useConversations);

const CONV: Conversation = {
  id: "conv_1",
  object: "conversation",
  title: "My Session",
  created_at: 1_700_000_000,
  updated_at: 1_700_000_000,
  labels: {},
  permission_level: null,
  // owner absent → the viewer owns it (rename/share/pin all enabled)
  status: "idle",
};

function mockConversations(conversations: Conversation[]) {
  const dataResult = {
    data: {
      pages: [
        {
          data: conversations,
          first_id: conversations[0]?.id ?? null,
          last_id: conversations.at(-1)?.id ?? null,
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
  } as unknown as ReturnType<typeof useConversations>;
  useConvMock.mockImplementation(() => dataResult);
  // The pinned mock maps its ids onto these loaded conversations.
  mocks.conversations = conversations;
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

function CurrentPath() {
  const location = useLocation();
  return <span data-testid="current-path">{`${location.pathname}${location.search}`}</span>;
}

// Exposes the router's current pathname so tests can assert whether a click on
// a row link actually navigated (e.g. the swipe suite's trailing-click guard).
function LocationProbe() {
  return <div data-testid="location-probe">{useLocation().pathname}</div>;
}

// `activeId` mounts the sidebar at `/c/:conversationId` (via a matching
// Route so `useParams` populates), making that row the active one — the
// rest of the suite renders at `/` where no row is active. `info` pins the
// server sharing policy via CapabilitiesProvider (default "loading" → on).
// `config` overrides the app's sidebar config, as an embedding client does.
function renderSidebar(
  activeId?: string,
  info?: ServerInfo,
  {
    open = true,
    header,
    qc = new QueryClient({ defaultOptions: { queries: { retry: false } } }),
    config,
  }: {
    open?: boolean;
    header?: ReactElement;
    qc?: QueryClient;
    config?: Partial<SidebarConfig>;
  } = {},
) {
  let sidebarOpen = open;
  let currentInfo = info;
  const sidebarSettings = { ...sidebarConfig, ...config };
  // Build a FRESH element tree per render: re-rendering the identical element
  // reference lets React bail out without re-invoking the sidebar, which
  // would swallow a `mockConversations` swap applied mid-test.
  const makeUi = () => {
    const sidebar = (
      <>
        <Sidebar open={sidebarOpen} onClose={vi.fn()} />
        {header}
      </>
    );
    const tree = (
      <QueryClientProvider client={qc}>
        <SidebarDataProvider config={sidebarSettings}>
          <TooltipProvider>
            <MemoryRouter initialEntries={[activeId ? `/c/${activeId}` : "/"]}>
              {activeId ? (
                <Routes>
                  <Route path="/c/:conversationId" element={sidebar} />
                </Routes>
              ) : (
                sidebar
              )}
              <LocationProbe />
            </MemoryRouter>
          </TooltipProvider>
        </SidebarDataProvider>
      </QueryClientProvider>
    );
    // No explicit info → CapabilitiesContext default ("loading"), matching
    // every pre-existing test (sharing treated as on).
    return currentInfo ? (
      <CapabilitiesProvider info={currentInfo}>{tree}</CapabilitiesProvider>
    ) : (
      tree
    );
  };
  const view = render(makeUi());
  // Re-render so a test can apply a new `mockConversations` list mid-flight
  // (e.g. simulating a reorder pushed between user clicks).
  return Object.assign(view, {
    rerenderSidebar: (nextInfo = currentInfo) => {
      currentInfo = nextInfo;
      view.rerender(makeUi());
    },
    setSidebarOpen: (next: boolean) => {
      sidebarOpen = next;
      view.rerender(makeUi());
    },
  });
}

/** Switch the session list to sessions shared with the viewer. */
function openSharedTab() {
  // Radix Tabs triggers activate on mousedown (primary button), not click.
  fireEvent.pointerDown(screen.getByTestId("session-filter"), {
    button: 0,
    ctrlKey: false,
    pointerType: "mouse",
  });
  fireEvent.keyDown(screen.getByTestId("session-display-menu"), { key: "ArrowRight" });
  chooseSidebarOwners("shared");
}

const SWIPE_ACTION_NAMES: Record<SwipeAction, string> = {
  archive: "Archive",
  delete: "Delete",
  none: "None",
};

// Pick an action for one direction through the real Appearance settings card and
// its menu, then unmount so the sidebar renders against the preference just written.
async function chooseSwipeActionInSettings(direction: SwipeDirection, action: SwipeAction) {
  const user = userEvent.setup();
  // Settings' picker-visibility card reads the agent catalog through react-query.
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <TooltipProvider>
        <MemoryRouter initialEntries={["/settings/appearance"]}>
          <SettingsPage />
        </MemoryRouter>
      </TooltipProvider>
    </QueryClientProvider>,
  );
  await user.click(screen.getByTestId(`swipe-action-${direction}`));
  await user.click(screen.getByRole("menuitemradio", { name: SWIPE_ACTION_NAMES[action] }));
  expect(screen.getByTestId(`swipe-action-${direction}`)).toHaveAccessibleName(
    `Swipe ${direction}: ${SWIPE_ACTION_NAMES[action]}`,
  );
  cleanup();
}

beforeEach(() => {
  mocks.rename.mutate.mockReset();
  mocks.rename.isSuccess = false;
  mocks.rename.isError = false;
  mocks.moveToProject.mutate.mockReset();
  mocks.createProject.mockReset();
  mocks.moveToNest.mutate.mockReset();
  mocks.searchRows = [];
  mocks.leave.mutate.mockReset();
  mocks.viewerId = "viewer@example.com";
  // Resolve archive success synchronously so navigation/toast side effects run.
  mocks.archive.mutate.mockReset();
  mocks.archive.mutate.mockImplementation((_args: unknown, opts?: { onSuccess?: () => void }) => {
    opts?.onSuccess?.();
  });
  mocks.stopSession.mutate.mockReset();
  mocks.del.mutate.mockReset();
  mocks.del.reset.mockReset();
  mocks.projects = [];
  mocks.projectIcons = {};
  // Default to a desktop viewport with no coarse pointer; cases opt in independently.
  mocks.isMobile = false;
  mocks.anyCoarse = false;
  useConvMock.mockReset();
  localStorage.clear();
  // Existing scenarios pin the wide layout; the narrow-panel describe sets 280.
  setSidebarWidth(320);
  // Reset the server pinned set between tests.
  mocks.pinnedStore.set([]);
  // The read-state mirror is module-level (in-memory), so reset it between
  // tests to avoid a mark-unread leaking into later rows.
  resetReadStateForTests();
  mockConversations([CONV]);
});

afterEach(async () => {
  cleanup();
  vi.unstubAllGlobals();
  // dnd-kit removes its capture-phase click blocker on a delayed task.
  await new Promise((resolve) => {
    setTimeout(resolve, 60);
  });
});

describe("quick pin/unpin hover button", () => {
  it("keeps the row full-width and the trailing controls inset from the right edge", () => {
    // The row link is `w-full` (not `w-[calc(100%+1rem)]`) so its highlight
    // stays inset from the right edge, aligning with the project/folder rows.
    renderSidebar();

    // The pin + kebab share ONE absolutely-positioned flex container anchored
    // at right-1 with gap-0.5, mirroring the project-folder header actions —
    // so the spacing is defined once and can't drift (no per-button fixed-px
    // offsets like the old right-[30px] / -right-3).
    const pin = screen.getByTestId("quick-pin-conversation");
    const kebab = screen.getByTestId("conversation-actions");
    expect(pin).toHaveClass("size-6");
    expect(kebab).toHaveClass("size-6");
    // Both buttons live in the same wrapper, which owns the position + gap.
    const controls = pin.parentElement!;
    expect(controls).toBe(kebab.parentElement);
    expect(controls).toHaveClass("absolute", "right-1", "flex", "items-center", "gap-0.5");
    // The old per-button offsets are gone.
    expect(pin).not.toHaveClass("right-[30px]", "right-[1.875rem]", "right-[14px]", "absolute");
    expect(kebab).not.toHaveClass("-right-3", "absolute");

    const rowLink = screen.getByRole("link", { name: "My Session" });
    expect(rowLink).toHaveClass("w-full");
    expect(rowLink).not.toHaveClass("w-[calc(100%+1rem)]");
  });

  it("holds action padding while the kebab menu is open", () => {
    renderSidebar();

    const rowLink = screen.getByRole("link", { name: "My Session" });
    expect(rowLink).not.toHaveClass("md:pr-20");

    fireEvent.pointerDown(screen.getByTestId("conversation-actions"), { button: 0 });

    expect(rowLink).toHaveClass("md:pr-20");
  });

  it("sizes the project-folder header controls to match the session-row kebab", () => {
    // Project and session menu buttons share the same compact right-edge slot.
    mocks.projects = ["Sprint 42"];
    renderSidebar();

    const projectActions = screen.getByTestId("project-actions");
    expect(projectActions).toHaveClass("size-6", "text-muted-foreground", "hover:text-foreground");
    expect(projectActions).not.toHaveClass("size-7");
    expect(projectActions.querySelector("svg")).toHaveClass("size-3.5");
    expect(projectActions.querySelector("svg")).toHaveAttribute("data-icon-size", "14");
    // Same compact size as the session-row kebab it aligns with.
    expect(screen.getByTestId("conversation-actions")).toHaveClass("size-6");
  });

  it("tints the new-project icon selector with the active theme accent", () => {
    renderSidebar();
    fireEvent.click(screen.getByTestId("new-project"));

    const iconSelector = screen.getByTestId("new-project-icon");
    expect(iconSelector).toHaveClass("bg-primary/10");
    expect(iconSelector.querySelector("svg")).toHaveClass("text-primary");
  });

  it("keeps the Projects group-header actions visible on mobile, hover-revealed on desktop", () => {
    // The "New project" (+) button is the only way to create a project, so its
    // group-header wrapper must stay visible in the mobile layout. jsdom doesn't
    // evaluate media queries, so assert the responsive classes: base `flex`
    // (shown at every breakpoint) with the fade + hover/focus reveals from `md`.
    mocks.projects = ["Sprint 42"];
    renderSidebar();

    const wrapper = screen.getByTestId("new-project").closest(".transition-opacity");
    expect(wrapper).not.toBeNull();
    expect(wrapper).toHaveClass("flex");
    expect(wrapper).not.toHaveClass("hidden");
    // Desktop: fades out until the header is hovered / focused / a menu opens.
    expect(wrapper).toHaveClass(
      "md:opacity-0",
      "md:group-hover/header:opacity-100",
      "md:has-[:focus-visible]:opacity-100",
    );
  });

  it("keeps the hover-faded row controls inert only where a finger can land", () => {
    // Opacity alone leaves a faded control tappable (a touchscreen laptop's
    // finger lands on the invisible kebab ahead of the row), so with a coarse
    // pointer the cluster is pointer-events-none under the `md` gate that fades
    // it, and comes back with the same hover / focus / open-menu reveals.
    renderSidebar();

    const cluster = screen.getByTestId("conversation-row-controls");
    expect(cluster).toHaveClass(
      "md:any-pointer-coarse:pointer-events-none",
      "md:any-pointer-coarse:group-hover:pointer-events-auto",
      "md:any-pointer-coarse:group-has-[:focus-visible]:pointer-events-auto",
      "md:any-pointer-coarse:group-has-[[data-testid=conversation-actions][aria-expanded=true]]:pointer-events-auto",
    );
    // A mouse-only desktop keeps the faded controls hit-testable.
    expect(cluster).not.toHaveClass("md:pointer-events-none");
  });

  it("hides the Projects list-actions kebab when there are no projects", () => {
    // With no projects, the kebab has nothing to offer (no expand/collapse, no
    // sessions to select) and would open empty — so it's hidden entirely,
    // leaving just the "New project" button.
    mocks.projects = [];
    renderSidebar();

    expect(screen.queryByTestId("project-list-actions")).toBeNull();
    expect(screen.getByTestId("new-project")).toBeInTheDocument();
  });

  it("toggles the pin without opening the kebab menu, moving the row under Pinned", () => {
    renderSidebar();

    // No "Pinned" section to start; the row lives under Recent.
    expect(screen.queryByText("Pinned")).toBeNull();
    const pinButton = screen.getByTestId("quick-pin-conversation");
    expect(pinButton).toHaveAttribute("aria-label", "Pin conversation");
    expect(pinButton).toHaveClass("text-muted-foreground", "hover:text-foreground");
    expect(pinButton.querySelector("svg")).toHaveClass("size-3.5");
    expect(pinButton.querySelector("svg")).toHaveAttribute("data-icon-size", "14");
    const actionsButton = screen.getByTestId("conversation-actions");
    expect(actionsButton).toHaveClass("text-muted-foreground", "hover:text-foreground");
    expect(actionsButton.querySelector("svg")).toHaveClass("size-3.5");
    expect(actionsButton.querySelector("svg")).toHaveAttribute("data-icon-size", "14");

    fireEvent.click(pinButton);

    // The row is now grouped under a "Pinned" header, and the quick button
    // flips to its unpin affordance — both prove the toggle ran through the
    // sidebar's pin state (not just a local no-op).
    const pinnedHeader = screen.getByText("Pinned");
    const pinnedSection = pinnedHeader.closest("section")!;
    expect(within(pinnedSection).getByText("My Session")).toBeInTheDocument();
    expect(screen.getByTestId("quick-pin-conversation")).toHaveAttribute(
      "aria-label",
      "Unpin conversation",
    );

    // Persisted server-side (the `omnigent.pinned` label) so the pin follows the
    // user across devices — same contract as the kebab's Pin item.
    expect(mocks.pinnedStore.ids).toContain("conv_1");

    // Clicking again unpins: the Pinned section disappears.
    fireEvent.click(screen.getByTestId("quick-pin-conversation"));
    expect(screen.queryByText("Pinned")).toBeNull();
  });

  it.each([
    ["quick-pin-conversation", "Pin"],
    ["quick-archive-conversation", "Archive"],
  ])("shows the %s action in a styled tooltip on hover", async (testId, label) => {
    const user = userEvent.setup();
    renderSidebar();

    await user.hover(screen.getByTestId(testId));
    expect(await screen.findByRole("tooltip", { name: label })).toBeInTheDocument();
  });

  it("also offers Pin in the kebab menu (mobile affordance) and toggles the same pin state", () => {
    renderSidebar();

    expect(screen.queryByText("Pinned")).toBeNull();

    // Radix DropdownMenu opens on pointerdown, not click.
    fireEvent.pointerDown(screen.getByTestId("conversation-actions"), { button: 0 });

    // The kebab carries a Pin item (mobile-only via `md:hidden`, but always in
    // the DOM since jsdom doesn't evaluate media queries). Clicking it drives
    // the same pin state as the quick button — the row moves under "Pinned".
    const pinItem = screen.getByTestId("pin-conversation");
    expect(pinItem).toHaveTextContent("Pin");
    fireEvent.click(pinItem);

    const pinnedHeader = screen.getByText("Pinned");
    const pinnedSection = pinnedHeader.closest("section")!;
    expect(within(pinnedSection).getByText("My Session")).toBeInTheDocument();
    expect(mocks.pinnedStore.ids).toContain("conv_1");
  });

  it("splits the two pin affordances by viewport via Tailwind responsive classes", () => {
    // jsdom doesn't evaluate CSS media queries, so both affordances live in the
    // DOM regardless of viewport — the mobile/desktop split is purely the
    // responsive classes. Assert those classes directly: the kebab Pin item is
    // hidden from `md` up (desktop), and the quick button is hidden below `md`
    // (mobile) but shown from `md` up. Together they guarantee exactly one pin
    // affordance is visible at any breakpoint.
    renderSidebar();

    // Desktop quick button: hidden on mobile, revealed from `md` up. The reveal
    // uses `md:inline-flex` (not `md:block`) so the button stays a flex
    // container — see the centering regression test below.
    const quickButton = screen.getByTestId("quick-pin-conversation");
    expect(quickButton).toHaveClass("hidden", "md:inline-flex");

    // Kebab Pin item: present in the menu but hidden from `md` up, so it only
    // surfaces on mobile.
    fireEvent.pointerDown(screen.getByTestId("conversation-actions"), { button: 0 });
    expect(screen.getByTestId("pin-conversation")).toHaveClass("md:hidden");
  });

  it("reveals the quick-pin button without breaking icon centering", () => {
    // The Button base centers its icon with `inline-flex` + `items-center
    // justify-center`. The desktop reveal MUST keep a flex display: revealing
    // it with `md:block` overrode `inline-flex`, made the
    // centering classes inert, and shoved the pin glyph to the button's
    // top-left corner (~6px off-center). Guard the display so the reveal
    // stays flex and the glyph stays centered.
    renderSidebar();

    const quickButton = screen.getByTestId("quick-pin-conversation");
    // The centering classes are present...
    expect(quickButton).toHaveClass("items-center", "justify-center");
    // ...and the desktop reveal makes the button a flex container (so those
    // classes actually take effect), rather than a block (which would not).
    expect(quickButton).toHaveClass("md:inline-flex");
    expect(quickButton).not.toHaveClass("md:block");
  });

  it("drops the row kebab on mobile, revealing it only from md up", () => {
    // The per-row "..." menu is desktop-only: on mobile the chat page's own
    // header menu covers these per-session actions, so the row kebab is hidden
    // (`hidden`) and only surfaces from `md` up (`md:inline-flex`). It reveals
    // like the quick-pin button — flex, not block — so its glyph stays
    // centered.
    renderSidebar();

    const kebab = screen.getByTestId("conversation-actions");
    expect(kebab).toHaveClass("hidden", "md:inline-flex");
    expect(kebab).not.toHaveClass("md:block");
  });

  it("keeps the iOS link callout and text selection off a touch row's long press", () => {
    renderSidebar();

    const rowLink = screen.getByRole("link", { name: "My Session" });
    expect(rowLink).toHaveClass(
      "mobile-touch-target",
      "pointer-coarse:select-none",
      "[-webkit-touch-callout:none]",
    );
  });
});

describe("rename shortcut", () => {
  const pressRenameShortcut = () =>
    fireEvent.keyDown(window, { code: "KeyR", ctrlKey: true, altKey: true });
  const header = <HeaderTitle conversationId="conv_1" title="My Session" />;

  it("edits the session's sidebar row, not the header title", () => {
    renderSidebar("conv_1", undefined, { header });

    pressRenameShortcut();

    const input = screen.getByTestId("rename-conversation-input") as HTMLInputElement;
    expect(input).toHaveFocus();
    expect([input.selectionStart, input.selectionEnd]).toEqual([0, "My Session".length]);
    expect(screen.queryByTestId("header-title-input")).toBeNull();
    // Pressing it again keeps the open sidebar edit instead of starting a header one.
    pressRenameShortcut();
    expect(screen.queryByTestId("header-title-input")).toBeNull();
    fireEvent.change(input, { target: { value: "Renamed Session" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(mocks.rename.mutate).toHaveBeenCalledExactlyOnceWith({
      id: "conv_1",
      title: "Renamed Session",
    });
  });

  it.each([
    ["open", "Enter", false],
    ["open", "Escape", false],
    ["pending", "Enter", false],
    ["pending", "Escape", true],
  ] as const)(
    "closes a %s flyout after %s (wait during edit=%s)",
    (flyoutState, key, waitDuringEdit) => {
      renderSidebar("conv_1", undefined, { header });
      const link = screen.getByRole("link", { name: "My Session" });
      vi.useFakeTimers();
      try {
        if (flyoutState === "open") {
          act(() => link.focus());
          expect(screen.getByTestId("session-tooltip-content")).toBeInTheDocument();
        } else {
          fireEvent.pointerEnter(link, { pointerType: "mouse" });
          expect(screen.queryByTestId("session-tooltip-content")).toBeNull();
        }

        pressRenameShortcut();
        const input = screen.getByTestId("rename-conversation-input");
        expect(input).toHaveFocus();
        if (waitDuringEdit) act(() => vi.advanceTimersByTime(1000));
        expect(screen.queryByTestId("session-tooltip-content")).toBeNull();
        fireEvent.keyDown(input, { key });
        expect(screen.queryByTestId("rename-conversation-input")).toBeNull();
        expect(screen.queryByTestId("session-tooltip-content")).toBeNull();
        act(() => vi.advanceTimersByTime(1000));
        expect(screen.queryByTestId("session-tooltip-content")).toBeNull();
      } finally {
        vi.useRealTimers();
      }
    },
  );

  it("falls back to the header title while the sidebar is closed", () => {
    renderSidebar("conv_1", undefined, { open: false, header });

    pressRenameShortcut();

    expect(screen.queryByTestId("rename-conversation-input")).toBeNull();
    expect(screen.getByTestId("header-title-input")).toHaveFocus();
  });

  it("moves an edit left open in a closed sidebar to the header title", () => {
    const { setSidebarOpen } = renderSidebar("conv_1", undefined, { header });
    pressRenameShortcut();
    expect(screen.getByTestId("rename-conversation-input")).toHaveFocus();

    setSidebarOpen(false);
    pressRenameShortcut();

    expect(screen.getByTestId("header-title-input")).toHaveFocus();
  });

  it("falls back to the header title while the session's project folder is collapsed", () => {
    mocks.projects = ["Moonshot"];
    mockConversations([{ ...CONV, project_id: "p_Moonshot", labels: {} }]);
    renderSidebar(undefined, undefined, { header });
    expect(screen.getByRole("button", { name: /^Moonshot/ })).toHaveAttribute(
      "aria-expanded",
      "false",
    );
    expect(screen.queryByRole("link", { name: /My Session/ })).toBeNull();

    pressRenameShortcut();

    expect(screen.queryByTestId("rename-conversation-input")).toBeNull();
    expect(screen.getByTestId("header-title-input")).toHaveFocus();
  });

  it("falls back to the header title in selection mode, then edits the row after it", () => {
    renderSidebar("conv_1", undefined, { header });
    fireEvent.click(screen.getByRole("button", { name: "Select sessions" }));

    pressRenameShortcut();

    expect(screen.queryByTestId("rename-conversation-input")).toBeNull();
    const headerInput = screen.getByTestId("header-title-input");
    expect(headerInput).toHaveFocus();
    fireEvent.keyDown(headerInput, { key: "Escape" });
    fireEvent.click(screen.getByRole("button", { name: "Exit selection mode" }));

    pressRenameShortcut();

    expect(screen.getByTestId("rename-conversation-input")).toHaveFocus();
    expect(screen.queryByTestId("header-title-input")).toBeNull();
  });

  it("falls back to the header title when the row belongs to someone else", () => {
    mockConversations([{ ...CONV, owner: "someone-else@example.com" }]);
    renderSidebar("conv_1", undefined, { header });
    // Shared sessions list under the Shared filter.
    fireEvent.pointerDown(screen.getByTestId("session-filter"), {
      button: 0,
      ctrlKey: false,
      pointerType: "mouse",
    });
    fireEvent.keyDown(screen.getByTestId("session-display-menu"), { key: "ArrowRight" });
    chooseSidebarOwners("shared");
    expect(screen.getByRole("link", { name: /My Session/ })).toBeTruthy();

    pressRenameShortcut();

    expect(screen.queryByTestId("rename-conversation-input")).toBeNull();
    expect(screen.getByTestId("header-title-input")).toHaveFocus();
  });
});

describe("double-click to rename", () => {
  it("enters inline rename on double-click and commits the new title on Enter", () => {
    renderSidebar();

    // No edit field until the row is double-clicked.
    expect(screen.queryByTestId("rename-conversation-input")).toBeNull();

    const row = screen.getByRole("link", { name: /My Session/ });
    fireEvent.dblClick(row);

    const input = screen.getByTestId("rename-conversation-input") as HTMLInputElement;
    fireEvent.change(input, { target: { value: "Renamed Session" } });
    fireEvent.keyDown(input, { key: "Enter" });

    // The committed (trimmed) title is forwarded to the rename mutation with
    // the row's id — proving the double-click path drives the same rename as
    // the kebab's Rename item.
    expect(mocks.rename.mutate).toHaveBeenCalledTimes(1);
    expect(mocks.rename.mutate).toHaveBeenCalledWith({ id: "conv_1", title: "Renamed Session" });
  });

  it("shows the committed title the moment the editor closes, before the list updates", () => {
    // The rename mutation writes the new name into the list cache, but that
    // reaches the row as a prop from the list above it, which re-renders a
    // tick after the row's own state change. The row must not fall back to
    // the pre-rename prop in between — that gap painted the old name for one
    // frame as the input disappeared. The mocked mutation never updates the
    // list, so the prop still says "My Session" throughout.
    renderSidebar();

    fireEvent.dblClick(screen.getByRole("link", { name: /My Session/ }));
    const input = screen.getByTestId("rename-conversation-input") as HTMLInputElement;
    fireEvent.change(input, { target: { value: "Renamed Session" } });
    fireEvent.keyDown(input, { key: "Enter" });

    expect(screen.queryByTestId("rename-conversation-input")).toBeNull();
    expect(screen.getByRole("link", { name: /Renamed Session/ })).toBeTruthy();
    expect(screen.queryByRole("link", { name: /My Session/ })).toBeNull();
  });

  it("drops the committed title once a failed rename rolls the cache back", () => {
    // The hook reverts the optimistic overlay when the PATCH fails, so the row
    // has to stop showing the name the server rejected.
    const { rerenderSidebar } = renderSidebar();

    fireEvent.dblClick(screen.getByRole("link", { name: /My Session/ }));
    const input = screen.getByTestId("rename-conversation-input") as HTMLInputElement;
    fireEvent.change(input, { target: { value: "Renamed Session" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(screen.getByRole("link", { name: /Renamed Session/ })).toBeTruthy();

    mocks.rename.isError = true;
    rerenderSidebar();

    expect(screen.getByRole("link", { name: /My Session/ })).toBeTruthy();
    expect(screen.queryByRole("link", { name: /Renamed Session/ })).toBeNull();
  });

  it("does not commit the rename when Enter confirms an active IME composition", () => {
    renderSidebar();

    const row = screen.getByRole("link", { name: /My Session/ });
    fireEvent.dblClick(row);

    const input = screen.getByTestId("rename-conversation-input") as HTMLInputElement;
    fireEvent.compositionStart(input);
    fireEvent.change(input, { target: { value: "名前変更" } });

    // The Enter that confirms the conversion candidate must NOT commit.
    fireEvent.keyDown(input, { key: "Enter" });
    expect(mocks.rename.mutate).not.toHaveBeenCalled();

    // Once composition ends, a subsequent Enter commits as usual.
    fireEvent.compositionEnd(input);
    fireEvent.keyDown(input, { key: "Enter" });
    expect(mocks.rename.mutate).toHaveBeenCalledTimes(1);
    expect(mocks.rename.mutate).toHaveBeenCalledWith({ id: "conv_1", title: "名前変更" });
  });

  it("does not commit the rename when Enter carries the IME keyCode 229 fallback", () => {
    renderSidebar();

    const row = screen.getByRole("link", { name: /My Session/ });
    fireEvent.dblClick(row);

    const input = screen.getByTestId("rename-conversation-input") as HTMLInputElement;
    fireEvent.change(input, { target: { value: "Renamed" } });
    fireEvent.keyDown(input, { key: "Enter", keyCode: 229 });
    expect(mocks.rename.mutate).not.toHaveBeenCalled();

    fireEvent.keyDown(input, { key: "Enter" });
    expect(mocks.rename.mutate).toHaveBeenCalledTimes(1);
    expect(mocks.rename.mutate).toHaveBeenCalledWith({ id: "conv_1", title: "Renamed" });
  });

  it("ignores a double-click whose first click landed on a different row", () => {
    // A native double-click delivers click, click, dblclick to one element.
    // If the list reorders between the two clicks (a session's updated_at
    // bump pushes rows around under the cursor), the second click and the
    // dblclick land on whichever row slid into place — which must NOT enter
    // rename, or the user renames a session they never aimed at.
    const convA: Conversation = {
      ...CONV,
      id: "conv_a",
      title: "Session A",
      updated_at: 1_700_000_200,
    };
    const convB: Conversation = {
      ...CONV,
      id: "conv_b",
      title: "Session B",
      updated_at: 1_700_000_100,
    };
    mockConversations([convA, convB]);
    const view = renderSidebar();

    // Click #1 of the user's double-click lands on session A (the top row).
    fireEvent.click(screen.getByRole("link", { name: /Session A/ }));

    // Before click #2, session B's updated_at bumps and the list reorders —
    // B now occupies the screen position where A was.
    mockConversations([{ ...convB, updated_at: 1_700_000_300 }, convA]);
    view.rerenderSidebar();

    // Click #2 and the dblclick land on B, the row now under the cursor.
    const rowB = screen.getByRole("link", { name: /Session B/ });
    fireEvent.click(rowB);
    fireEvent.dblClick(rowB);

    // B saw only the second click, so it must not enter rename.
    expect(screen.queryByTestId("rename-conversation-input")).toBeNull();
    expect(mocks.rename.mutate).not.toHaveBeenCalled();

    // A clean double-click on B — both clicks on the row — still renames it.
    fireEvent.click(rowB);
    fireEvent.click(rowB);
    fireEvent.dblClick(rowB);
    const input = screen.getByTestId("rename-conversation-input") as HTMLInputElement;
    fireEvent.change(input, { target: { value: "Renamed B" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(mocks.rename.mutate).toHaveBeenCalledWith({ id: "conv_b", title: "Renamed B" });
  });

  it("does not enter rename on double-click for a viewer-only row", () => {
    // Rename is owner-only now, so a session owned by another user has its
    // kebab Rename item disabled and double-click must be inert too. A
    // non-owner session lives on the "Shared with me" tab, so switch to it
    // before reaching for the row.
    mockConversations([{ ...CONV, owner: "other@example.com" }]);
    renderSidebar();
    // Radix Tabs triggers activate on mousedown (primary button), not click.
    fireEvent.pointerDown(screen.getByTestId("session-filter"), {
      button: 0,
      ctrlKey: false,
      pointerType: "mouse",
    });
    fireEvent.keyDown(screen.getByTestId("session-display-menu"), { key: "ArrowRight" });
    chooseSidebarOwners("shared");

    fireEvent.dblClick(screen.getByRole("link", { name: /My Session/ }));

    expect(screen.queryByTestId("rename-conversation-input")).toBeNull();
    expect(mocks.rename.mutate).not.toHaveBeenCalled();
  });
});

describe("rename under the iOS soft keyboard", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  /**
   * Stub the iOS shell on an 844px layout. The returned function raises the
   * keyboard through UIKit's keyboard-viewport bridge or, for shells without
   * it, through WebKit's shrinking visualViewport.
   */
  function stubIOSShell(source: "native" | "visualViewport"): (visibleHeight: number) => void {
    const viewport = Object.assign(new EventTarget(), { height: 844, offsetTop: 0 });
    let nativeViewport: { width: number; height: number } | null = null;
    const nativeListeners = new Set<() => void>();
    vi.stubGlobal("innerHeight", 844);
    vi.stubGlobal("visualViewport", viewport);
    vi.stubGlobal("omnigentNative", {
      kind: "ios",
      ...(source === "native" && {
        getKeyboardViewport: () => nativeViewport,
        onKeyboardViewportChanged: (callback: () => void) => {
          nativeListeners.add(callback);
          return () => nativeListeners.delete(callback);
        },
      }),
    });
    return (visibleHeight) => {
      act(() => {
        if (source === "native") {
          nativeViewport = { width: window.innerWidth, height: visibleHeight };
          nativeListeners.forEach((callback) => callback());
        } else {
          viewport.height = visibleHeight;
          viewport.dispatchEvent(new Event("resize"));
        }
      });
    };
  }

  it.each(["native", "visualViewport"] as const)(
    "re-centers the focused rename field once the %s keyboard inset shrinks the list",
    (source) => {
      // The field focuses (raising the keyboard) while still visible; the
      // drawer's keyboard-inset padding then shrinks the list underneath it.
      const openKeyboard = stubIOSShell(source);
      renderSidebar();
      fireEvent.dblClick(screen.getByRole("link", { name: /My Session/ }));
      const input = screen.getByTestId("rename-conversation-input");
      expect(input).toHaveFocus();
      const scrollIntoView = vi.fn();
      input.scrollIntoView = scrollIntoView;

      openKeyboard(508);

      expect(screen.getByRole("complementary", { name: "Conversations" })).toHaveStyle({
        paddingBottom: "336px",
      });
      expect(scrollIntoView).toHaveBeenCalledWith({ block: "center" });
    },
  );

  it("re-centers a rename field that opens while the keyboard is already up", () => {
    const openKeyboard = stubIOSShell("native");
    renderSidebar();
    openKeyboard(508);
    const scrollIntoView = vi.spyOn(HTMLElement.prototype, "scrollIntoView");

    fireEvent.dblClick(screen.getByRole("link", { name: /My Session/ }));

    const input = screen.getByTestId("rename-conversation-input");
    expect(input).toHaveFocus();
    expect(scrollIntoView.mock.contexts).toContain(input);
    expect(scrollIntoView).toHaveBeenCalledWith({ block: "center" });
  });
});

describe("leave a shared session", () => {
  // Every other row action is owner-only, so "Leave session" is the one thing
  // a shared-with viewer can actually do: drop the session from their own
  // sidebar without touching the owner's copy.

  /** Switch to the "Shared with me" tab, where non-owned rows live. */
  it("offers Leave on a shared row and calls the mutation after confirming", () => {
    mockConversations([{ ...CONV, owner: "other@example.com" }]);
    renderSidebar(undefined, serverInfo({ session_leave_enabled: true }));
    openSharedTab();

    fireEvent.contextMenu(screen.getByRole("link", { name: /My Session/ }));
    fireEvent.click(screen.getByTestId("leave-conversation"));

    // Destructive, and the row vanishes on success — so it confirms first.
    expect(mocks.leave.mutate).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("confirm-leave-conversation"));
    // Leaving revokes the VIEWER's own grant, so the mutation carries their id
    // — not the owner's. Sending the owner's id would be a revoke attempt the
    // server rejects for lack of manage access.
    expect(mocks.leave.mutate).toHaveBeenCalledWith(
      { id: "conv_1", viewerId: "viewer@example.com" },
      expect.anything(),
    );
  });

  it("revokes no grant while /v1/me is unresolved, even once rows name the viewer", () => {
    mocks.viewerId = null;
    mockConversations([
      {
        ...CONV,
        id: "conv_own",
        title: "Own session",
        owner: "viewer@example.com",
        permission_level: 4,
      },
      { ...CONV, owner: "other@example.com", permission_level: 1 },
    ]);
    renderSidebar(undefined, serverInfo({ session_leave_enabled: true }));
    openSharedTab();

    fireEvent.contextMenu(screen.getByRole("link", { name: /My Session/ }));
    fireEvent.click(screen.getByTestId("leave-conversation"));
    fireEvent.click(screen.getByTestId("confirm-leave-conversation"));

    expect(mocks.leave.mutate).not.toHaveBeenCalled();
  });

  it("shows Delete instead of Leave on a row the viewer owns", () => {
    // The owner grant is what keeps the session reachable — leaving would
    // orphan it, so the owner deletes instead. One slot, not two items.
    mockConversations([CONV]);
    renderSidebar();

    fireEvent.contextMenu(screen.getByRole("link", { name: /My Session/ }));

    expect(screen.getByTestId("delete-conversation")).toBeInTheDocument();
    expect(screen.queryByTestId("leave-conversation")).toBeNull();
  });

  it("replaces the once-dead disabled Delete rather than adding an item", () => {
    // The point of reusing the slot: a non-owner used to get Delete rendered
    // disabled ("only the owner can delete"), a row that could never do
    // anything. Leave takes that slot — so exactly ONE destructive item shows,
    // and it is never a disabled Delete.
    mockConversations([{ ...CONV, owner: "other@example.com" }]);
    renderSidebar(undefined, serverInfo({ session_leave_enabled: true }));
    openSharedTab();

    fireEvent.contextMenu(screen.getByRole("link", { name: /My Session/ }));

    expect(screen.getByTestId("leave-conversation")).toBeInTheDocument();
    expect(screen.queryByTestId("delete-conversation")).toBeNull();
  });

  it("keeps the plain owner Delete in single-user mode, where nothing is shared", () => {
    // Single-user mode has one identity and no sharing, so an unowned-looking
    // row must not offer Leave — it falls back to Delete.
    mockConversations([{ ...CONV, owner: "other@example.com" }]);
    writeSidebarOwnerFilter("all");
    renderSidebar(undefined, serverInfo({ single_user: true }));

    fireEvent.contextMenu(screen.getByRole("link", { name: /My Session/ }));

    expect(screen.queryByTestId("leave-conversation")).toBeNull();
    expect(screen.getByTestId("delete-conversation")).toBeInTheDocument();
  });

  // Leave shows only when the server advertises it. The model's parity case
  // covers a server that turns leaving off; these are the states it can't reach.
  it.each([
    ["while /v1/info loads", undefined],
    ["on a server that omits the field", serverInfo()],
  ])("greys the owner-only Delete instead of Leave %s", (_when, info) => {
    mockConversations([{ ...CONV, owner: "other@example.com" }]);
    renderSidebar(undefined, info);
    openSharedTab();

    fireEvent.contextMenu(screen.getByRole("link", { name: /My Session/ }));

    expect(screen.queryByTestId("leave-conversation")).toBeNull();
    expect(screen.getByTestId("delete-conversation")).toHaveAttribute("aria-disabled", "true");
  });
});

describe("quick-archive owner gate", () => {
  // Archive is owner-only: the kebab renders its Archive item disabled for
  // non-owners ("Only the session owner can archive this session"). The hover
  // quick button must enforce the same gate — so a non-owner never gets the
  // affordance the menu deliberately blocks.
  it("hides the quick-archive button on a shared row the viewer doesn't own", () => {
    mockConversations([{ ...CONV, owner: "other@example.com" }]);
    renderSidebar();
    // Non-owned rows live on the "Shared with me" tab (activates on mousedown).
    fireEvent.pointerDown(screen.getByTestId("session-filter"), {
      button: 0,
      ctrlKey: false,
      pointerType: "mouse",
    });
    fireEvent.keyDown(screen.getByTestId("session-display-menu"), { key: "ArrowRight" });
    chooseSidebarOwners("shared");

    expect(screen.getByRole("link", { name: /My Session/ })).toBeInTheDocument();
    expect(screen.queryByTestId("quick-archive-conversation")).toBeNull();

    // The kebab still carries the (disabled) Archive item — the gate hides only
    // the quick button, not the explanatory menu entry.
    fireEvent.contextMenu(screen.getByRole("link", { name: /My Session/ }));
    expect(screen.getByTestId("archive-conversation")).toHaveAttribute("data-disabled");
  });

  it("shows the quick-archive button on a row the viewer owns", () => {
    mockConversations([CONV]);
    renderSidebar();

    expect(screen.getByTestId("quick-archive-conversation")).toBeInTheDocument();
  });
});

describe("pin affordances when pins hold only the viewer's sessions", () => {
  // With `pinsIncludeShared` off, the pin toggle refuses someone else's session,
  // so neither the hover button nor the menu item is offered on that row.
  it("offers no pin on a row the viewer doesn't own", () => {
    mockConversations([{ ...CONV, owner: "other@example.com" }]);
    renderSidebar(undefined, undefined, { config: { pinsIncludeShared: false } });
    openSharedTab();

    expect(screen.getByRole("link", { name: /My Session/ })).toBeInTheDocument();
    expect(screen.queryByTestId("quick-pin-conversation")).toBeNull();
    fireEvent.contextMenu(screen.getByRole("link", { name: /My Session/ }));
    expect(screen.getByTestId("archive-conversation")).toBeInTheDocument();
    expect(screen.queryByTestId("pin-conversation")).toBeNull();
  });

  it.each([
    { row: "a row the viewer owns", shared: false, pinsIncludeShared: false },
    {
      row: "a row the viewer doesn't own when pins include shared sessions",
      shared: true,
      pinsIncludeShared: true,
    },
  ])("still offers both pin affordances on $row", ({ shared, pinsIncludeShared }) => {
    if (shared) mockConversations([{ ...CONV, owner: "other@example.com" }]);
    renderSidebar(undefined, undefined, { config: { pinsIncludeShared } });
    if (shared) openSharedTab();

    expect(screen.getByTestId("quick-pin-conversation")).toBeInTheDocument();
    fireEvent.contextMenu(screen.getByRole("link", { name: /My Session/ }));
    expect(screen.getByTestId("pin-conversation")).toBeInTheDocument();
  });
});

describe("session row hover flyout", () => {
  it("still swaps flyouts after an inline More item closes the menu itself", async () => {
    mockConversations([CONV, { ...CONV, id: "conv_2", title: "Other Session" }]);
    renderSidebar();
    vi.useFakeTimers();
    try {
      const first = screen.getByRole("link", { name: /My Session/ });
      const second = screen.getByRole("link", { name: /Other Session/ });
      // Mark unread closes the menu through the row's setter, not Radix's onOpenChange.
      fireEvent.pointerDown(within(first.closest("li")!).getByTestId("conversation-actions"), {
        button: 0,
        pointerType: "mouse",
      });
      fireEvent.pointerUp(document);
      fireEvent.click(screen.getByTestId("mark-unread-conversation"));
      await act(() => vi.advanceTimersByTimeAsync(0));
      expect(screen.queryByRole("menu")).toBeNull();

      fireEvent.pointerEnter(first, { pointerType: "mouse" });
      act(() => vi.advanceTimersByTime(1000));
      fireEvent.pointerLeave(first, { pointerType: "mouse", relatedTarget: second });
      fireEvent.pointerEnter(second, { pointerType: "mouse", relatedTarget: first });
      act(() => vi.advanceTimersByTime(0));
      const flyouts = screen.getAllByTestId("session-tooltip-content");
      expect(flyouts).toHaveLength(1);
      expect(flyouts[0]).toHaveTextContent("Other Session");
    } finally {
      vi.useRealTimers();
    }
  });

  it("swaps straight to the next row's flyout while one is open", () => {
    mockConversations([CONV, { ...CONV, id: "conv_2", title: "Other Session" }]);
    renderSidebar();
    vi.useFakeTimers();
    try {
      const first = screen.getByRole("link", { name: /My Session/ });
      const second = screen.getByRole("link", { name: /Other Session/ });
      fireEvent.pointerEnter(first, { pointerType: "mouse" });
      act(() => vi.advanceTimersByTime(1000));
      expect(screen.getByTestId("session-tooltip-content")).toHaveTextContent("My Session");

      fireEvent.pointerLeave(first, { pointerType: "mouse", relatedTarget: second });
      fireEvent.pointerEnter(second, { pointerType: "mouse", relatedTarget: first });
      act(() => vi.advanceTimersByTime(0));
      const flyouts = screen.getAllByTestId("session-tooltip-content");
      expect(flyouts).toHaveLength(1);
      expect(flyouts[0]).toHaveTextContent("Other Session");

      // Once no flyout is open, the next hover waits the full delay again.
      fireEvent.pointerLeave(second, { pointerType: "mouse", relatedTarget: document.body });
      act(() => vi.advanceTimersByTime(150));
      expect(screen.queryByTestId("session-tooltip-content")).toBeNull();
      fireEvent.pointerEnter(first, { pointerType: "mouse" });
      act(() => vi.advanceTimersByTime(999));
      expect(screen.queryByTestId("session-tooltip-content")).toBeNull();
      act(() => vi.advanceTimersByTime(1));
      expect(screen.getByTestId("session-tooltip-content")).toHaveTextContent("My Session");
    } finally {
      vi.useRealTimers();
    }
  });

  it.each(["regular", "pinned"] as const)(
    "stays open over actions and across the gap on a %s row",
    (surface) => {
      const pinned = surface === "pinned";
      if (pinned) {
        mocks.projects = ["Moonshot"];
        mocks.pinnedStore.set(["conv_1"]);
        mockConversations([{ ...CONV, project_id: "p_Moonshot", labels: {} }]);
      }
      renderSidebar();
      vi.useFakeTimers();
      try {
        const link = screen.getByRole("link", { name: /My Session/ });
        const flyoutId = pinned ? "pinned-project-flyout" : "session-tooltip-content";
        fireEvent.pointerEnter(link, { pointerType: "mouse" });
        act(() => vi.advanceTimersByTime((pinned ? 150 : 1000) - 1));
        expect(screen.queryByTestId(flyoutId)).toBeNull();
        act(() => vi.advanceTimersByTime(1));
        const flyout = screen.getByTestId(flyoutId);
        const trigger = link.closest('[data-slot="hover-card-trigger"]')!;
        const pin = screen.getByTestId("quick-pin-conversation");
        const archive = screen.getByTestId("quick-archive-conversation");
        const more = screen.getByTestId("conversation-actions");
        expect(trigger).toContainElement(pin);
        expect(trigger).toContainElement(archive);
        expect(trigger).toContainElement(more);
        fireEvent.pointerLeave(link, { pointerType: "mouse", relatedTarget: pin });
        fireEvent.pointerEnter(pin, { pointerType: "mouse", relatedTarget: link });
        fireEvent.pointerMove(pin, { pointerType: "mouse" });
        act(() => vi.advanceTimersByTime(1000));
        expect(screen.getByRole("tooltip", { name: pinned ? "Unpin" : "Pin" })).toBeInTheDocument();
        expect(screen.getByTestId(flyoutId)).toBe(flyout);
        fireEvent.pointerLeave(pin, { pointerType: "mouse", relatedTarget: archive });
        fireEvent.pointerMove(archive, { pointerType: "mouse" });
        act(() => vi.advanceTimersByTime(1000));
        expect(screen.getByRole("tooltip", { name: "Archive" })).toBeInTheDocument();
        expect(screen.getByTestId(flyoutId)).toBe(flyout);
        fireEvent.pointerLeave(archive, { pointerType: "mouse", relatedTarget: more });
        fireEvent.pointerMove(more, { pointerType: "mouse" });
        expect(screen.getByTestId(flyoutId)).toBe(flyout);

        fireEvent.pointerLeave(trigger, { pointerType: "mouse", relatedTarget: document.body });
        act(() => vi.advanceTimersByTime(75));
        expect(screen.getByTestId(flyoutId)).toBe(flyout);
        fireEvent.pointerEnter(flyout, { pointerType: "mouse" });
        act(() => vi.advanceTimersByTime(200));
        expect(screen.getByTestId(flyoutId)).toBe(flyout);
        fireEvent.pointerLeave(flyout, { pointerType: "mouse", relatedTarget: document.body });
        act(() => vi.advanceTimersByTime(150));
        expect(screen.queryByTestId(flyoutId)).toBeNull();
      } finally {
        vi.useRealTimers();
      }
    },
  );

  it("describes the focused link and closes for Escape or the actions menu", async () => {
    renderSidebar();
    const link = screen.getByRole("link", { name: "My Session" });
    vi.useFakeTimers();
    try {
      fireEvent.focus(link);
      const flyout = screen.getByTestId("session-tooltip-content");
      expect(link).toHaveAttribute("aria-describedby", flyout.id);
      expect(flyout).toHaveAttribute("role", "tooltip");
      fireEvent.keyDown(document, { key: "Escape" });
      expect(screen.queryByTestId("session-tooltip-content")).toBeNull();

      fireEvent.blur(link);
      fireEvent.pointerEnter(link, { pointerType: "mouse" });
      act(() => vi.advanceTimersByTime(1000));
      expect(screen.getByTestId("session-tooltip-content")).toBeInTheDocument();
      fireEvent.pointerLeave(link, { pointerType: "mouse" });
      act(() => vi.advanceTimersByTime(150));
      expect(screen.queryByTestId("session-tooltip-content")).toBeNull();

      fireEvent.pointerEnter(link, { pointerType: "mouse" });
      fireEvent.pointerDown(screen.getByTestId("conversation-actions"), { button: 0 });
      fireEvent.pointerUp(screen.getByTestId("conversation-actions"), { button: 0 });
      const menu = screen.getByRole("menu");
      fireEvent.pointerEnter(menu, { pointerType: "mouse" });
      act(() => vi.advanceTimersByTime(1100));
      expect(screen.queryByTestId("session-tooltip-content")).toBeNull();
      fireEvent.keyDown(menu, { key: "Escape" });
      await act(async () => vi.advanceTimersByTime(0));
      const actions = screen.getByTestId("conversation-actions");
      expect(actions).toHaveFocus();
      act(() => link.focus());
      expect(screen.getByTestId("session-tooltip-content")).toBeInTheDocument();

      act(() => actions.focus());
      fireEvent.keyDown(actions, { key: "Enter" });
      fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });
      await act(async () => vi.advanceTimersByTime(0));
      expect(actions).toHaveFocus();
      act(() => link.focus());
      expect(screen.getByTestId("session-tooltip-content")).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it("does not open from a pending timer after closing the actions menu", () => {
    renderSidebar();
    const link = screen.getByRole("link", { name: "My Session" });
    const trigger = link.closest('[data-slot="hover-card-trigger"]')!;
    const actions = screen.getByTestId("conversation-actions");
    vi.useFakeTimers();
    try {
      fireEvent.pointerEnter(link, { pointerType: "mouse" });
      fireEvent.pointerDown(actions, { pointerType: "mouse", button: 0, ctrlKey: false });
      fireEvent.pointerUp(actions, { pointerType: "mouse", button: 0 });
      fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });
      act(() => vi.advanceTimersByTime(0));
      expect(actions).toHaveFocus();
      fireEvent.pointerEnter(link, { pointerType: "mouse" });
      fireEvent.pointerLeave(trigger, { pointerType: "mouse", relatedTarget: document.body });
      act(() => screen.getByTestId("sidebar-brand").focus());
      act(() => vi.advanceTimersByTime(1100));
      expect(screen.queryByTestId("session-tooltip-content")).toBeNull();

      act(() => actions.focus());
      act(() => vi.advanceTimersByTime(1100));
      expect(screen.queryByTestId("session-tooltip-content")).toBeNull();
      fireEvent.pointerEnter(link, { pointerType: "mouse" });
      fireEvent.keyDown(actions, { key: "Enter" });
      act(() => vi.advanceTimersByTime(1100));
      expect(screen.getByRole("menu")).toBeInTheDocument();
      expect(screen.queryByTestId("session-tooltip-content")).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it("does not open when the context menu restores focus to the row", () => {
    renderSidebar();
    const link = screen.getByRole("link", { name: "My Session" });
    vi.useFakeTimers();
    try {
      act(() => link.focus());
      expect(screen.getByTestId("session-tooltip-content")).toBeInTheDocument();
      fireEvent.pointerDown(link, { pointerType: "mouse", button: 2 });
      fireEvent.contextMenu(link);
      fireEvent.pointerUp(link, { pointerType: "mouse", button: 2 });
      fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });
      act(() => vi.advanceTimersByTime(0));
      expect(link).toHaveFocus();
      expect(screen.queryByTestId("session-tooltip-content")).toBeNull();
      act(() => vi.advanceTimersByTime(1100));
      expect(screen.queryByTestId("session-tooltip-content")).toBeNull();

      fireEvent.pointerEnter(link, { pointerType: "mouse" });
      fireEvent.contextMenu(link);
      act(() => vi.advanceTimersByTime(1100));
      expect(screen.getByRole("menu")).toBeInTheDocument();
      expect(screen.queryByTestId("session-tooltip-content")).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it("reopens after focus leaves and cancels a pending close on refocus", () => {
    const view = renderSidebar();
    const link = screen.getByRole("link", { name: "My Session" });
    vi.useFakeTimers();
    try {
      fireEvent.focus(link);
      expect(screen.getByTestId("session-tooltip-content")).toBeInTheDocument();
      fireEvent.blur(link);
      act(() => vi.advanceTimersByTime(75));
      fireEvent.focus(link);
      act(() => vi.advanceTimersByTime(150));
      expect(screen.getByTestId("session-tooltip-content")).toBeInTheDocument();

      fireEvent.blur(link);
      act(() => vi.advanceTimersByTime(150));
      expect(screen.queryByTestId("session-tooltip-content")).toBeNull();
      fireEvent.focus(link);
      expect(screen.getByTestId("session-tooltip-content")).toBeInTheDocument();
      act(() => vi.advanceTimersByTime(1000));
      mocks.isMobile = true;
      view.rerenderSidebar();
      expect(screen.queryByTestId("session-tooltip-content")).toBeNull();
      mocks.isMobile = false;
      view.rerenderSidebar();
      expect(screen.queryByTestId("session-tooltip-content")).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps the flyout closed when pointer presses focus the link", () => {
    renderSidebar();
    const link = screen.getByRole("link", { name: "My Session" });
    vi.useFakeTimers();
    try {
      fireEvent.pointerEnter(link, { pointerType: "mouse" });
      fireEvent.pointerDown(link, { pointerType: "mouse", button: 0 });
      fireEvent.focus(link);
      expect(screen.queryByTestId("session-tooltip-content")).toBeNull();
      act(() => vi.advanceTimersByTime(1000));
      expect(screen.queryByTestId("session-tooltip-content")).toBeNull();
      fireEvent.pointerUp(link, { pointerType: "mouse", button: 0 });
      fireEvent.click(link);

      fireEvent.blur(link);
      fireEvent.focus(link);
      expect(screen.getByTestId("session-tooltip-content")).toBeInTheDocument();
      fireEvent.keyDown(document, { key: "Escape" });
      expect(screen.queryByTestId("session-tooltip-content")).toBeNull();
      fireEvent.blur(link);
      fireEvent.focus(link);
      expect(screen.getByTestId("session-tooltip-content")).toBeInTheDocument();

      fireEvent.pointerDown(link, { pointerType: "mouse", button: 0 });
      fireEvent.focus(link);
      expect(screen.queryByTestId("session-tooltip-content")).toBeNull();
      act(() => vi.advanceTimersByTime(1000));
      expect(screen.queryByTestId("session-tooltip-content")).toBeNull();
      fireEvent.pointerCancel(document, { pointerType: "mouse" });
      fireEvent.blur(link);
      fireEvent.focus(link);
      expect(screen.getByTestId("session-tooltip-content")).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it.each(["regular", "pinned"] as const)(
    "ignores stale hover timers after a focus-opened %s flyout is dismissed",
    (surface) => {
      const pinned = surface === "pinned";
      if (pinned) {
        mocks.projects = ["Moonshot"];
        mocks.pinnedStore.set(["conv_1"]);
        mockConversations([{ ...CONV, project_id: "p_Moonshot", labels: {} }]);
      }
      renderSidebar();
      const link = screen.getByRole("link", { name: "My Session" });
      const flyoutId = pinned ? "pinned-project-flyout" : "session-tooltip-content";
      vi.useFakeTimers();
      try {
        fireEvent.pointerEnter(link, { pointerType: "mouse" });
        fireEvent.focus(link);
        expect(screen.getByTestId(flyoutId)).toBeInTheDocument();
        fireEvent.keyDown(document, { key: "Escape" });
        act(() => vi.advanceTimersByTime(1000));
        expect(screen.queryByTestId(flyoutId)).toBeNull();

        fireEvent.pointerLeave(link, { pointerType: "mouse" });
        fireEvent.pointerEnter(link, { pointerType: "mouse" });
        fireEvent.focus(link);
        fireEvent.click(link);
        act(() => vi.advanceTimersByTime(1000));
        expect(screen.queryByTestId(flyoutId)).toBeNull();

        fireEvent.pointerLeave(link, { pointerType: "mouse" });
        fireEvent.pointerEnter(link, { pointerType: "mouse" });
        fireEvent.pointerDown(link, { pointerType: "mouse", button: 2 });
        fireEvent.contextMenu(link);
        act(() => vi.advanceTimersByTime(1000));
        expect(screen.getByRole("menu")).toBeInTheDocument();
        expect(screen.queryByTestId(flyoutId)).toBeNull();
      } finally {
        vi.useRealTimers();
      }
    },
  );

  it.each([false, true])(
    "does not cancel touch starts on the row or actions (mobile=%s)",
    (mobile) => {
      mocks.isMobile = mobile;
      renderSidebar();
      for (const target of [
        screen.getByRole("link", { name: "My Session" }),
        screen.getByTestId("quick-pin-conversation"),
      ]) {
        expect(
          fireEvent.touchStart(target, { touches: [{ identifier: 1, clientX: 10, clientY: 10 }] }),
        ).toBe(true);
        fireEvent.touchEnd(target, { touches: [], changedTouches: [{ identifier: 1 }] });
      }
    },
  );

  it.each([false, true])("starts a touch drag on the row (mobile=%s)", async (mobile) => {
    mocks.isMobile = mobile;
    mocks.anyCoarse = true;
    renderSidebar();
    const link = screen.getByRole("link", { name: "My Session" });
    // A touch drag starts from the row gesture's hold, which reads pointer events.
    const touch = { pointerId: 1, pointerType: "touch", isPrimary: true, button: 0 };
    vi.useFakeTimers();
    try {
      fireEvent.pointerDown(link, { ...touch, clientX: 10, clientY: 10 });
      await act(() => vi.advanceTimersByTimeAsync(400));
      fireEvent.pointerMove(link, { ...touch, clientX: 25, clientY: 10 });
      expect(document.body.querySelectorAll('[class*="max-w-[16rem]"]')).toHaveLength(1);
    } finally {
      fireEvent.pointerUp(link, { ...touch, clientX: 25, clientY: 10 });
      await act(() => vi.advanceTimersByTimeAsync(50));
      vi.useRealTimers();
    }
  });
});

describe("narrow session action panel", () => {
  beforeEach(() => setSidebarWidth(280));
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it.each([
    ["detailed", false, true, 1000, "session-tooltip-content"],
    ["legacy", false, false, 1000, "session-tooltip-content"],
    ["pinned project", true, true, 150, "pinned-project-flyout"],
  ] as const)(
    "opens at once and expands the same %s panel after its delay",
    (_name, pinned, grouping, delay, detailsId) => {
      if (pinned) {
        mocks.pinnedStore.set([CONV.id]);
        mocks.projects = ["Moonshot"];
        mockConversations([{ ...CONV, project_id: "p_Moonshot", labels: {} }]);
      }
      renderSidebar(undefined, serverInfo({ features: { sidebar_grouping_ui: grouping } }));
      const link = screen.getByRole("link", { name: "My Session" });
      const row = within(link.closest("li")!);
      vi.useFakeTimers();
      fireEvent.pointerEnter(link, { pointerType: "touch" });
      expect(screen.queryByTestId("session-actions-panel")).toBeNull();
      fireEvent.pointerEnter(link, { pointerType: "mouse" });
      const panel = screen.getByTestId("session-actions-panel");
      for (const id of [
        "quick-pin-conversation",
        "quick-archive-conversation",
        "conversation-actions",
      ]) {
        expect(within(panel).getByTestId(id)).toBeInTheDocument();
        expect(row.getByTestId(id)).toHaveClass("md:opacity-0", "md:pointer-events-none");
      }
      expect(link).not.toHaveClass("md:group-hover:pr-20");
      expect(link).toHaveClass("md:group-has-[:focus-visible]:pr-20");
      expect(screen.queryByTestId(detailsId)).toBeNull();
      act(() => vi.advanceTimersByTime(delay - 1));
      expect(screen.queryByTestId(detailsId)).toBeNull();
      // The delay keeps running while the pointer crosses onto the panel and back.
      fireEvent.pointerLeave(link, { pointerType: "mouse", relatedTarget: panel });
      fireEvent.pointerEnter(panel, { pointerType: "mouse", relatedTarget: link });
      fireEvent.pointerLeave(panel, { pointerType: "mouse", relatedTarget: link });
      fireEvent.pointerEnter(link, { pointerType: "mouse", relatedTarget: panel });
      act(() => vi.advanceTimersByTime(1));
      expect(screen.getByTestId("session-actions-panel")).toBe(panel);
      expect(within(panel).getByTestId(detailsId)).toHaveTextContent("My Session");
      fireEvent.pointerLeave(link, { pointerType: "mouse", relatedTarget: document.body });
      act(() => vi.advanceTimersByTime(150));
      expect(screen.queryByTestId("session-actions-panel")).toBeNull();
      fireEvent.pointerEnter(link, { pointerType: "mouse" });
      expect(screen.getByTestId("session-actions-panel")).toBeInTheDocument();
      fireEvent.keyDown(document, { key: "Escape" });
      expect(screen.queryByTestId("session-actions-panel")).toBeNull();
    },
  );

  it("switches mounted rows between narrow and wide behavior at 320px", () => {
    renderSidebar();
    const link = screen.getByRole("link", { name: "My Session" });
    const actions = within(link.closest("li")!).getByTestId("conversation-actions");
    vi.useFakeTimers();
    fireEvent.pointerEnter(link, { pointerType: "mouse" });
    const panel = screen.getByTestId("session-actions-panel");
    setSidebarWidth(300);
    expect(screen.getByTestId("session-actions-panel")).toBe(panel);
    setSidebarWidth(320);
    expect(screen.queryByTestId("session-actions-panel")).toBeNull();
    expect(actions).toHaveClass("md:group-hover:opacity-100");
    fireEvent.pointerLeave(link, { pointerType: "mouse" });
    fireEvent.pointerEnter(link, { pointerType: "mouse" });
    act(() => vi.advanceTimersByTime(999));
    expect(screen.queryByTestId("session-tooltip-content")).toBeNull();
    act(() => vi.advanceTimersByTime(1));
    expect(screen.getByTestId("session-tooltip-content")).toBeInTheDocument();
    setSidebarWidth(280);
    fireEvent.pointerLeave(link, { pointerType: "mouse" });
    fireEvent.pointerEnter(link, { pointerType: "mouse" });
    expect(screen.getByTestId("session-actions-panel")).toBeInTheDocument();
  });

  it.each([false, true])("swaps directly from a panel (expanded=%s)", (expanded) => {
    mockConversations([CONV, { ...CONV, id: "conv_2", title: "Other Session" }]);
    renderSidebar();
    const first = screen.getByRole("link", { name: "My Session" });
    const second = screen.getByRole("link", { name: "Other Session" });
    const secondRow = second.closest("li")!;
    vi.useFakeTimers();
    fireEvent.pointerEnter(first, { pointerType: "mouse" });
    if (expanded) act(() => vi.advanceTimersByTime(1000));
    fireEvent.pointerLeave(first, { pointerType: "mouse", relatedTarget: second });
    fireEvent.pointerEnter(second, { pointerType: "mouse", relatedTarget: first });
    const panel = screen.getByTestId("session-actions-panel");
    expect(within(panel).queryByTestId("session-tooltip-content") !== null).toBe(expanded);
    if (expanded) expect(panel).toHaveTextContent("Other Session");
    fireEvent.pointerDown(within(panel).getByTestId("conversation-actions"), {
      button: 0,
      pointerType: "mouse",
    });
    fireEvent.click(screen.getByTestId("rename-conversation"));
    expect(within(secondRow).getByTestId("rename-conversation-input")).toBeInTheDocument();
  });

  it("holds More until dismissal and expands behind the open menu", () => {
    renderSidebar();
    const link = screen.getByRole("link", { name: "My Session" });
    const row = within(link.closest("li")!);
    vi.useFakeTimers();
    const panel = hoverIntoActionsPanel(link);
    const menu = openActionsPanelMore(panel);
    expect(within(panel).getByTestId("conversation-actions")).toHaveAttribute(
      "aria-expanded",
      "true",
    );
    expect(row.getByTestId("conversation-actions")).toHaveAttribute("aria-expanded", "false");
    expect(link).not.toHaveClass("md:pr-20");
    act(() => vi.advanceTimersByTime(1100));
    expect(screen.getByTestId("session-actions-panel")).toBe(panel);
    expect(within(panel).getByTestId("session-tooltip-content")).toBeInTheDocument();
    expect(screen.getByTestId("rename-conversation")).toBeInTheDocument();
    fireEvent.keyDown(menu, { key: "Escape" });
    expect(screen.queryByTestId("session-actions-panel")).toBeNull();
  });

  it("keeps the panel when its menu closes over the row", async () => {
    renderSidebar();
    const link = screen.getByRole("link", { name: "My Session" });
    vi.useFakeTimers();
    const panel = hoverIntoActionsPanel(link);
    const menu = openActionsPanelMore(panel);
    // The pointer moved from the panel onto the row while the menu stayed up.
    fireEvent.pointerEnter(link, { pointerType: "mouse" });
    fireEvent.keyDown(menu, { key: "Escape" });
    await act(() => vi.advanceTimersByTimeAsync(0));
    expect(screen.getByTestId("session-actions-panel")).toBe(panel);
    fireEvent.pointerLeave(link, { pointerType: "mouse", relatedTarget: document.body });
    act(() => vi.advanceTimersByTime(150));
    expect(screen.queryByTestId("session-actions-panel")).toBeNull();
  });

  it.each(["More", "context menu"] as const)(
    "keeps a skimmed-from panel under its open %s",
    (kind) => {
      mockConversations([CONV, { ...CONV, id: "conv_2", title: "Other Session" }]);
      renderSidebar();
      const first = screen.getByRole("link", { name: "My Session" });
      const second = screen.getByRole("link", { name: "Other Session" });
      vi.useFakeTimers();
      const panel = hoverIntoActionsPanel(first);
      let menu: HTMLElement;
      if (kind === "More") {
        menu = openActionsPanelMore(panel);
      } else {
        fireEvent.pointerLeave(panel, { pointerType: "mouse", relatedTarget: document.body });
        fireEvent.contextMenu(within(panel).getByTestId("conversation-actions"));
        menu = screen.getByRole("menu");
      }
      // The pointer moves to the other row; the held panel stays under its
      // menu, and no second panel opens for the row now under the pointer.
      fireEvent.pointerEnter(second, { pointerType: "mouse" });
      expect(screen.getAllByTestId("session-actions-panel")).toHaveLength(1);
      expect(screen.getByRole("menu")).toBe(menu);
      expect(first).not.toHaveClass("md:pr-20");
      // Dismissing the menu closes the held panel away from the pointer.
      fireEvent.keyDown(menu, { key: "Escape" });
      act(() => vi.advanceTimersByTime(150));
      expect(screen.queryByTestId("session-actions-panel")).toBeNull();
      // The next hover transfers normally and expansion still carries over.
      fireEvent.pointerEnter(first, { pointerType: "mouse" });
      const held = screen.getByTestId("session-actions-panel");
      act(() => vi.advanceTimersByTime(1000));
      expect(within(held).getByTestId("session-tooltip-content")).toBeInTheDocument();
      fireEvent.pointerLeave(first, { pointerType: "mouse", relatedTarget: second });
      fireEvent.pointerEnter(second, { pointerType: "mouse", relatedTarget: first });
      const transferred = screen.getByTestId("session-actions-panel");
      expect(transferred).not.toBe(held);
      expect(within(transferred).getByTestId("session-tooltip-content")).toBeInTheDocument();
    },
  );

  it.each(["more", "context menu"] as const)(
    "leaves no menu open when a band change re-bands a panel held by its %s",
    (menu) => {
      renderSidebar();
      const link = screen.getByRole("link", { name: "My Session" });
      const row = within(link.closest("li")!);
      vi.useFakeTimers();
      const panel = hoverIntoActionsPanel(link);
      if (menu === "more") openActionsPanelMore(panel);
      else fireEvent.contextMenu(within(panel).getByTestId("conversation-actions"));
      setSidebarWidth(320);
      expect(screen.queryByTestId("session-actions-panel")).toBeNull();
      expect(screen.queryByRole("menu")).toBeNull();
      expect(row.getByTestId("conversation-actions")).toHaveAttribute("aria-expanded", "false");
      expect(link).not.toHaveClass("md:pr-20");
      // Back in the narrow band, the row opens its panel again.
      setSidebarWidth(280);
      fireEvent.pointerEnter(link, { pointerType: "mouse" });
      expect(screen.getByTestId("session-actions-panel")).toBeInTheDocument();
    },
  );
  it("releases the panel after a More pick once the pointer moved into the menu", async () => {
    renderSidebar();
    const link = screen.getByRole("link", { name: "My Session" });
    vi.useFakeTimers();
    const panel = hoverIntoActionsPanel(link);
    fireEvent.pointerDown(within(panel).getByTestId("conversation-actions"), {
      button: 0,
      pointerType: "mouse",
    });
    const item = screen.getByTestId("mark-unread-conversation");
    // The menu is portaled out of the panel's DOM but sits inside it in React's tree.
    fireEvent.pointerLeave(panel, { pointerType: "mouse", relatedTarget: item });
    fireEvent.pointerEnter(item, { pointerType: "mouse", relatedTarget: panel });
    fireEvent.click(item);
    await act(() => vi.advanceTimersByTimeAsync(0));
    expect(screen.queryByTestId("session-actions-panel")).toBeNull();
  });

  it("releases the panel after Mark unread closes More away from the row", async () => {
    renderSidebar();
    const link = screen.getByRole("link", { name: "My Session" });
    vi.useFakeTimers();
    const panel = hoverIntoActionsPanel(link);
    openActionsPanelMore(panel);
    fireEvent.click(screen.getByTestId("mark-unread-conversation"));
    await act(() => vi.advanceTimersByTimeAsync(0));
    expect(screen.getByText("(unread)")).toBeInTheDocument();
    expect(screen.queryByTestId("session-actions-panel")).toBeNull();
  });

  it("keeps a Delete dialog from the panel working after the panel closes", async () => {
    renderSidebar();
    const link = screen.getByRole("link", { name: "My Session" });
    vi.useFakeTimers();
    const panel = hoverIntoActionsPanel(link);
    openActionsPanelMore(panel);
    fireEvent.click(screen.getByTestId("delete-conversation"));
    await act(() => vi.advanceTimersByTimeAsync(0));
    expect(screen.queryByTestId("session-actions-panel")).toBeNull();
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await act(() => vi.advanceTimersByTimeAsync(0));
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("keeps the panel over the pointer when the row loses focus", () => {
    renderSidebar();
    const link = screen.getByRole("link", { name: "My Session" });
    vi.useFakeTimers();
    fireEvent.pointerDown(link, { button: 0, pointerType: "mouse" });
    act(() => link.focus());
    fireEvent.pointerUp(link, { button: 0, pointerType: "mouse" });
    const panel = hoverIntoActionsPanel(link);
    act(() => screen.getByTestId("sidebar-brand").focus());
    act(() => vi.advanceTimersByTime(200));
    expect(screen.getByTestId("session-actions-panel")).toBe(panel);
  });

  it("keeps the panel on a clicked row without letting mouse focus hold it", () => {
    renderSidebar();
    const link = screen.getByRole("link", { name: "My Session" });
    vi.useFakeTimers();
    fireEvent.pointerEnter(link, { pointerType: "mouse" });
    const panel = screen.getByTestId("session-actions-panel");
    act(() => vi.advanceTimersByTime(1000));
    expect(within(panel).getByTestId("session-tooltip-content")).toBeInTheDocument();
    // A click with the pointer still on the row folds the panel back to its actions.
    fireEvent.pointerDown(link, { button: 0, pointerType: "mouse" });
    act(() => link.focus());
    fireEvent.pointerUp(link, { button: 0, pointerType: "mouse" });
    fireEvent.click(link);
    expect(link).toHaveFocus();
    expect(screen.getByTestId("session-actions-panel")).toBe(panel);
    expect(within(panel).queryByTestId("session-tooltip-content")).toBeNull();
    expect(within(panel).getByTestId("quick-archive-conversation")).toBeInTheDocument();
    // Mouse focus doesn't hold it once the pointer leaves.
    fireEvent.pointerLeave(link, { pointerType: "mouse", relatedTarget: document.body });
    act(() => vi.advanceTimersByTime(150));
    expect(screen.queryByTestId("session-actions-panel")).toBeNull();
  });

  it("keeps focus out of the panel when its menu closes", async () => {
    renderSidebar();
    const link = screen.getByRole("link", { name: "My Session" });
    vi.useFakeTimers();
    const panel = hoverIntoActionsPanel(link);
    fireEvent.pointerDown(within(panel).getByTestId("conversation-actions"), {
      button: 0,
      pointerType: "mouse",
    });
    fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });
    await act(() => vi.advanceTimersByTimeAsync(0));
    expect(screen.queryByRole("menu")).toBeNull();
    expect(screen.getByTestId("session-actions-panel")).toBe(panel);
    expect(panel).not.toContainElement(document.activeElement as HTMLElement);
  });

  it("keeps the keyboard details timer when focus follows a pointer exit", () => {
    renderSidebar();
    const link = screen.getByRole("link", { name: "My Session" });
    vi.useFakeTimers();
    fireEvent.pointerEnter(link, { pointerType: "mouse" });
    expect(screen.getByTestId("session-actions-panel")).toBeInTheDocument();
    fireEvent.pointerLeave(link, { pointerType: "mouse", relatedTarget: document.body });
    act(() => vi.advanceTimersByTime(75));
    act(() => link.focus());
    expect(link).toHaveFocus();
    expect(screen.queryByTestId("session-actions-panel")).toBeNull();
    act(() => vi.advanceTimersByTime(999));
    expect(screen.queryByTestId("session-tooltip-content")).toBeNull();
    act(() => vi.advanceTimersByTime(1));
    expect(screen.getByTestId("session-tooltip-content")).toBeInTheDocument();
    expect(screen.queryByTestId("session-actions-panel")).toBeNull();
  });

  it("restarts the details delay when the pointer enters during keyboard focus", () => {
    renderSidebar();
    const link = screen.getByRole("link", { name: "My Session" });
    vi.useFakeTimers();
    act(() => link.focus());
    act(() => vi.advanceTimersByTime(500));
    fireEvent.pointerEnter(link, { pointerType: "mouse" });
    const panel = screen.getByTestId("session-actions-panel");
    act(() => vi.advanceTimersByTime(500));
    expect(within(panel).queryByTestId("session-tooltip-content")).toBeNull();
    fireEvent.pointerLeave(link, { pointerType: "mouse", relatedTarget: document.body });
    act(() => vi.advanceTimersByTime(150));
    expect(screen.queryByTestId("session-actions-panel")).toBeNull();
    fireEvent.pointerEnter(link, { pointerType: "mouse" });
    const nextPanel = screen.getByTestId("session-actions-panel");
    act(() => vi.advanceTimersByTime(350));
    expect(within(nextPanel).queryByTestId("session-tooltip-content")).toBeNull();
    act(() => vi.advanceTimersByTime(650));
    expect(within(nextPanel).getByTestId("session-tooltip-content")).toBeInTheDocument();
  });

  it("tabs through inline actions without a panel and opens details after the delay", async () => {
    mockConversations([
      { ...CONV, shared_with_others: true, updated_at: CONV.updated_at + 10 },
      { ...CONV, id: "conv_2", title: "Other Session" },
    ]);
    renderSidebar();
    vi.useFakeTimers();
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    const settle = async (interaction: Promise<void>) => {
      // Testing Library drains a zero-delay timer after each user-event step.
      await act(async () => vi.advanceTimersByTimeAsync(0));
      await interaction;
    };
    const link = screen.getByRole("link", { name: "My Session" });
    const row = within(link.closest("li")!);
    const badge = row.getByRole("img", { name: "Shared with others" });
    act(() => screen.getByRole("button", { name: "Filter sessions" }).focus());
    await settle(user.tab());
    expect(link).toHaveFocus();
    expect(row.getByTestId("quick-pin-conversation")).toHaveClass(
      "md:group-has-[:focus-visible]:opacity-100",
      "md:group-has-[:focus-visible]:pointer-events-auto",
    );
    expect(screen.queryByTestId("session-actions-panel")).toBeNull();
    expect(screen.queryByTestId("session-tooltip-content")).toBeNull();
    act(() => vi.advanceTimersByTime(800));
    expect(screen.queryByTestId("session-tooltip-content")).toBeNull();
    act(() => vi.advanceTimersByTime(200));
    expect(screen.getByTestId("session-tooltip-content")).toBeInTheDocument();
    await settle(user.tab());
    expect(row.getByTestId("quick-pin-conversation")).toHaveFocus();
    await settle(user.tab());
    expect(row.getByTestId("quick-archive-conversation")).toHaveFocus();
    await settle(user.tab());
    const more = row.getByTestId("conversation-actions");
    expect(more).toHaveFocus();
    // The mouse arriving on the row doesn't take it from the keyboard.
    fireEvent.pointerEnter(link, { pointerType: "mouse" });
    expect(screen.queryByTestId("session-actions-panel")).toBeNull();
    await settle(user.keyboard("{Enter}"));
    expect(more).toHaveAttribute("aria-expanded", "true");
    expect(more).toHaveClass(
      "md:aria-expanded:opacity-100",
      "md:aria-expanded:pointer-events-auto",
    );
    expect(row.getByTestId("quick-pin-conversation")).toHaveClass(
      "md:group-has-[[data-testid=conversation-actions][aria-expanded=true]]:opacity-100",
      "md:group-has-[[data-testid=conversation-actions][aria-expanded=true]]:pointer-events-auto",
    );
    expect(badge).toHaveClass(
      "md:group-has-[[data-testid=conversation-actions][aria-expanded=true]]:opacity-0",
    );
    expect(link).toHaveClass("md:pr-20");
    expect(screen.getByRole("menu")).toBeInTheDocument();
    expect(screen.queryByTestId("session-actions-panel")).toBeNull();
    await settle(user.keyboard("{Escape}"));
    await act(async () => vi.advanceTimersByTimeAsync(0));
    expect(more).toHaveFocus();
    await settle(user.tab());
    expect(screen.getByRole("link", { name: "Other Session" })).toHaveFocus();
    await settle(user.tab({ shift: true }));
    expect(row.getByTestId("conversation-actions")).toHaveFocus();
    await settle(user.tab({ shift: true }));
    expect(row.getByTestId("quick-archive-conversation")).toHaveFocus();
    await settle(user.tab({ shift: true }));
    expect(row.getByTestId("quick-pin-conversation")).toHaveFocus();
    await settle(user.tab({ shift: true }));
    expect(link).toHaveFocus();
    expect(screen.queryByTestId("session-actions-panel")).toBeNull();
  });

  it("returns to inline actions when Shift+Tab reaches a hovered row", async () => {
    mockConversations([
      { ...CONV, updated_at: CONV.updated_at + 10 },
      { ...CONV, id: "conv_2", title: "Other Session" },
    ]);
    renderSidebar();
    const user = userEvent.setup();
    const first = screen.getByRole("link", { name: "My Session" });
    const second = screen.getByRole("link", { name: "Other Session" });
    act(() => second.focus());
    fireEvent.pointerEnter(first, { pointerType: "mouse" });
    expect(screen.getByTestId("session-actions-panel")).toBeInTheDocument();
    // The panel open over a keyboard-focused row never reveals the inline set.
    expect(within(first.closest("li")!).getByTestId("quick-pin-conversation")).not.toHaveClass(
      "md:group-has-[:focus-visible]:opacity-100",
    );
    await user.tab({ shift: true });
    expect(within(first.closest("li")!).getByTestId("conversation-actions")).toHaveFocus();
    expect(screen.queryByTestId("session-actions-panel")).toBeNull();
  });
});

describe("pinned row project flyout", () => {
  afterEach(() => vi.unstubAllGlobals());

  // Pinning lifts a session out of its project folder into the flat "Pinned"
  // section, so the folder no longer conveys which project it came from. The
  // hover flyout restores that cue: title + project icon (the project's chosen
  // emoji, or a folder fallback) + project name. It opens on focus/hover — fire
  // focus on the row link and await the portal.

  it("shows the project name in the flyout for a pinned, project-owned row", async () => {
    // Seed the pin so the row lifts into the always-expanded Pinned section
    // (a project-owned row otherwise sits inside a collapsed project folder).
    mocks.projects = ["Moonshot"];
    mocks.pinnedStore.set(["conv_1"]);
    mockConversations([
      {
        ...CONV,
        project_id: "p_Moonshot",
        labels: {},
        git_branch: "fix/sidebar-row-height",
      },
    ]);
    renderSidebar();
    expect(screen.getByText("Pinned")).toBeInTheDocument();

    // Focus opens the HoverCard (onFocus is one of its open triggers); the
    // content is portalled, so query the whole document after the open delay.
    fireEvent.focus(screen.getByRole("link", { name: /My Session/ }));
    const flyout = await screen.findByTestId("pinned-project-flyout");
    expect(within(flyout).getByText("Moonshot")).toBeInTheDocument();
    const flyoutTitle = within(flyout).getByText("My Session");
    expect(flyoutTitle).toBeInTheDocument();
    // The flyout title matches sidebar row names through the shared compact
    // class, which resolves to the same text-ui step as Appearance content.
    expect(flyoutTitle).toHaveClass("sidebar-compact-text");
    expect(flyoutTitle).not.toHaveClass("text-ui");
    expect(within(flyout).getByTestId("pinned-project-flyout-branch")).toHaveTextContent(
      "fix/sidebar-row-height",
    );
  });

  it("shows the project's real emoji icon in the flyout when the project has one", async () => {
    // The flyout mirrors the folder/picker: a first-class project that carries a
    // chosen emoji surfaces that glyph next to its name, not the generic folder.
    // The icon is keyed off the row's first-class `project_id`, so seed one that
    // resolves into the mocked projects list (id `p_<name>`).
    mocks.projects = ["Moonshot"];
    mocks.projectIcons = { Moonshot: "🚀" };
    mocks.pinnedStore.set(["conv_1"]);
    mockConversations([{ ...CONV, project_id: "p_Moonshot" }]);
    renderSidebar();
    expect(screen.getByText("Pinned")).toBeInTheDocument();

    fireEvent.focus(screen.getByRole("link", { name: /My Session/ }));
    const flyout = await screen.findByTestId("pinned-project-flyout");
    expect(within(flyout).getByText("Moonshot")).toBeInTheDocument();
    // The emoji renders via ProjectRowIcon (data-testid project-icon), replacing
    // the folder svg the fallback would otherwise draw.
    const icon = within(flyout).getByTestId("project-icon");
    expect(icon).toHaveTextContent("🚀");
    expect(icon).toHaveAttribute("aria-hidden", "true");
    expect(within(flyout).queryByRole("img", { hidden: true })).toBeNull();
  });

  it("falls back to the folder icon in the flyout for a project with no emoji", async () => {
    // the flyout keeps the folder icon — proving the emoji path is opt-in.
    mocks.projects = ["Moonshot"];
    mocks.pinnedStore.set(["conv_1"]);
    mockConversations([{ ...CONV, project_id: "p_Moonshot", labels: {} }]);
    renderSidebar();
    expect(screen.getByText("Pinned")).toBeInTheDocument();

    fireEvent.focus(screen.getByRole("link", { name: /My Session/ }));
    const flyout = await screen.findByTestId("pinned-project-flyout");
    expect(within(flyout).getByText("Moonshot")).toBeInTheDocument();
    // No emoji span; the project line leads with the folder svg fallback.
    expect(within(flyout).queryByTestId("project-icon")).toBeNull();
    const projectLine = within(flyout).getByText("Moonshot").closest("p")!;
    expect(projectLine.querySelector("svg")).not.toBeNull();
  });

  it("renders no project flyout for a pinned row with no project", () => {
    // Without a project, the pinned row uses the ordinary session details card.
    mocks.projects = ["Moonshot"];
    mocks.pinnedStore.set(["conv_1"]);
    mockConversations([{ ...CONV, labels: {} }]);
    renderSidebar();
    expect(screen.getByText("Pinned")).toBeInTheDocument();

    const row = screen.getByRole("link", { name: /My Session/ });
    fireEvent.focus(row);
    expect(screen.getByTestId("session-tooltip-content")).toBeInTheDocument();
    expect(screen.queryByTestId("pinned-project-flyout")).toBeNull();
  });

  it.each(["touch", "mobile"] as const)(
    "keeps inline actions and the existing %s flyout behavior",
    (client) => {
      setSidebarWidth(280);
      const original = window.matchMedia;
      mocks.isMobile = undefined;
      vi.stubGlobal("matchMedia", (query: string) => ({
        ...original(query),
        matches:
          client === "touch" ? query === "(pointer: coarse)" : query === "(max-width: 1180.98px)",
      }));
      mocks.projects = ["Moonshot"];
      mocks.pinnedStore.set(["conv_1"]);
      mockConversations([{ ...CONV, project_id: "p_Moonshot", labels: {} }]);
      renderSidebar();
      expect(screen.getByText("Pinned")).toBeInTheDocument();

      const row = screen.getByRole("link", { name: /My Session/ });
      expect(row.closest('[data-slot="hover-card-trigger"]')).not.toBeNull();
      expect(within(row.closest("li")!).getByTestId("conversation-actions")).toHaveClass(
        "md:group-hover:opacity-100",
      );
      if (client === "mobile") expect(row).toHaveAttribute("title", "My Session");
      vi.useFakeTimers();
      try {
        if (client === "mobile") fireEvent.focus(row);
        fireEvent.pointerEnter(row, { pointerType: "mouse" });
        expect(screen.queryByTestId("session-actions-panel")).toBeNull();
        act(() => vi.advanceTimersByTime(1000));
        expect(screen.queryByTestId("session-actions-panel")).toBeNull();
        if (client === "mobile") {
          expect(screen.queryByTestId("pinned-project-flyout")).toBeNull();
        } else {
          expect(screen.getByTestId("pinned-project-flyout")).toBeInTheDocument();
        }
        expect(screen.queryByTestId("session-tooltip-content")).toBeNull();
      } finally {
        vi.useRealTimers();
      }
    },
  );
});

describe("Factory role sessions", () => {
  it.each([
    { session: "another role's", roleLabel: "reviewer-role", shown: false },
    { session: "an ordinary", shown: true },
    { session: "a replaced role's", roleLabel: "reviewer-role", active: "conv_2", shown: true },
    { session: "a Factory-off role's", roleLabel: "reviewer-role", factoryOff: true, shown: true },
  ])("offers Pin and Archive on $session pinned row: $shown", (row) => {
    const { roleLabel, active, factoryOff = false, shown } = row;
    mocks.projects = ["Moonshot"];
    mocks.pinnedStore.set(["conv_1"]);
    const labels: Record<string, string> = roleLabel
      ? { "omnigent.project_identity_id": roleLabel }
      : {};
    mockConversations([{ ...CONV, project_id: "p_Moonshot", labels }]);
    const qc = new QueryClient();
    const roles = [{ id: roleLabel, active_session_id: active }];
    if (active) qc.setQueryData(factoryKeys.identities("p_Moonshot"), { data: roles });
    renderSidebar(undefined, serverInfo({ factory_available: !factoryOff }), { qc });
    fireEvent.pointerDown(screen.getByTestId("conversation-actions"), { button: 0 });
    for (const action of ["pin", "archive"]) {
      expect(!!screen.queryByTestId(`quick-${action}-conversation`)).toBe(shown);
      expect(!!screen.queryByTestId(`${action}-conversation`)).toBe(shown);
    }
  });
});

describe("two-step move menu", () => {
  it.each([false, true])(
    "does not offer project filing for a Factory role (mobile=%s)",
    (mobile) => {
      mocks.isMobile = mobile;
      mockConversations([{ ...CONV, labels: { "omnigent.project_identity_id": "reviewer-role" } }]);
      renderSidebar(
        undefined,
        serverInfo({ factory_available: true, sibling_sessions: true, session_nest_moves: true }),
      );
      fireEvent.pointerDown(screen.getByTestId("conversation-actions"), { button: 0 });
      expect(screen.queryByTestId("move-to-project")).not.toBeInTheDocument();
      expect(screen.getByTestId("rename-conversation")).toBeInTheDocument();
    },
  );
  it.each([
    { mobile: false, factoryRole: false },
    { mobile: true, factoryRole: false },
    { mobile: true, factoryRole: true },
  ])("offers searchable Projects and Nests (%j)", async ({ mobile, factoryRole }) => {
    mocks.isMobile = mobile;
    mocks.projects = ["Sprint 42"];
    const destination = {
      ...CONV,
      id: "destination",
      title: "Destination nest",
      family: {
        id: "other",
        pinned: false,
        representative_id: "destination",
        representative_title: "Destination nest",
      },
    };
    mockConversations([
      {
        ...CONV,
        family: { id: "current", representative_id: CONV.id, pinned: false },
        labels: factoryRole ? { "omnigent.project_identity_id": "reviewer-role" } : {},
      },
      destination,
    ]);
    const view = renderSidebar(
      undefined,
      serverInfo({ sibling_sessions: true, session_nest_moves: true }),
    );
    const open = async (item: HTMLElement) => {
      if (mobile) fireEvent.click(item);
      else {
        item.focus();
        fireEvent.keyDown(item, { key: "ArrowRight" });
      }
    };
    fireEvent.pointerDown(
      within(
        document.querySelector('li[data-sidebar-session-id="conv_1"]') as HTMLElement,
      ).getByTestId("conversation-actions"),
      { button: 0 },
    );
    expect(screen.queryByRole("menuitem", { name: "Remove from nest" })).toBeNull();
    await open(screen.getByTestId("move-to-project"));
    expect(await screen.findByRole("menuitem", { name: "Projects" })).toBeInTheDocument();
    await open(screen.getByRole("menuitem", { name: "Projects" }));
    expect(await screen.findByPlaceholderText("Search or create project")).toBeInTheDocument();
    if (mobile) fireEvent.click(screen.getByTestId("project-picker-back"));
    await open(screen.getByRole("menuitem", { name: "Nests" }));
    let search = await screen.findByPlaceholderText("Search nests");
    fireEvent.change(search, { target: { value: "missing" } });
    expect(screen.queryByRole("menuitem", { name: "Destination nest" })).toBeNull();
    fireEvent.change(search, { target: { value: "Destination" } });
    expect(screen.getByRole("menuitem", { name: "Destination nest" })).toBeInTheDocument();
    if (factoryRole) {
      view.rerenderSidebar(
        serverInfo({ factory_available: true, sibling_sessions: true, session_nest_moves: true }),
      );
      expect(mocks.moveToNest.mutate).not.toHaveBeenCalled();
      expect(screen.queryByPlaceholderText("Search nests")).not.toBeInTheDocument();
      expect(screen.queryByRole("menuitem", { name: "Destination nest" })).not.toBeInTheDocument();
      expect(screen.queryByRole("menuitem", { name: "Remove from nest" })).not.toBeInTheDocument();
      expect(screen.getByTestId("rename-conversation")).toBeInTheDocument();
      view.rerenderSidebar(
        serverInfo({ factory_available: false, sibling_sessions: true, session_nest_moves: true }),
      );
      search = await screen.findByPlaceholderText("Search nests");
      expect(screen.getByRole("menuitem", { name: "Destination nest" })).toBeInTheDocument();
    }
    const remote = {
      ...destination,
      id: "remote",
      title: "Member session",
      family: {
        ...destination.family,
        id: "remote",
        representative_id: "remote",
        representative_title: "Remote nest",
      },
    };
    mocks.searchRows = [remote];
    fireEvent.change(search, { target: { value: "Member" } });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Remote nest" }));
    expect(mocks.moveToNest.mutate).toHaveBeenCalledWith({ id: CONV.id, destination: remote });
    view.unmount();
    renderSidebar(undefined, serverInfo({ sibling_sessions: true, session_nest_moves: true }));
    fireEvent.pointerDown(
      within(
        document.querySelector('li[data-sidebar-session-id="conv_1"]') as HTMLElement,
      ).getByTestId("conversation-actions"),
      { button: 0 },
    );
    await open(screen.getByTestId("move-to-project"));
    await open(await screen.findByRole("menuitem", { name: "Nests" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Remove from nest" }));
    expect(mocks.moveToNest.mutate).toHaveBeenLastCalledWith({ id: CONV.id, destination: null });
  });
});

describe("mobile in-place project picker", () => {
  // Desktop opens the "Add to project" item as a side-flyout submenu, but a
  // side flyout has no room on mobile. There the item instead swaps the kebab
  // body in place: the main actions are replaced by the project picker (search
  // + list) plus a Back control that returns to the main menu — no submenu, no
  // close/reopen. Desktop keeps the flyout untouched.

  it("swaps the kebab body to the project picker in place, and Back returns", () => {
    mocks.isMobile = true;
    mocks.projects = ["Sprint 42"];
    renderSidebar();

    // Radix DropdownMenu opens on pointerdown, not click.
    fireEvent.pointerDown(screen.getByTestId("conversation-actions"), { button: 0 });

    // Main view shows the everyday actions and the (unfiled) project entry.
    expect(screen.getByTestId("rename-conversation")).toBeInTheDocument();
    expect(screen.getByTestId("delete-conversation")).toBeInTheDocument();
    const moveItem = screen.getByTestId("move-to-project");
    expect(moveItem).toHaveTextContent("Add to project");
    // It's a plain item on mobile, NOT a side-flyout submenu trigger.
    expect(moveItem).not.toHaveAttribute("aria-haspopup", "menu");

    // Tapping it swaps the body in place to the project picker — the main
    // actions are gone, and the picker (search + project list) plus a Back
    // control are shown.
    fireEvent.click(moveItem);
    expect(screen.getByPlaceholderText("Search or create project")).toBeInTheDocument();
    expect(screen.getByRole("menuitem", { name: /Sprint 42/ })).toBeInTheDocument();
    expect(screen.getByTestId("project-picker-back")).toBeInTheDocument();
    // The main actions are no longer rendered — the body was replaced, not
    // stacked beside a flyout.
    expect(screen.queryByTestId("rename-conversation")).toBeNull();
    expect(screen.queryByTestId("delete-conversation")).toBeNull();

    // Back returns to the main menu without closing it: the everyday actions
    // are visible again and the picker is gone.
    fireEvent.click(screen.getByTestId("project-picker-back"));
    expect(screen.getByTestId("rename-conversation")).toBeInTheDocument();
    expect(screen.getByTestId("delete-conversation")).toBeInTheDocument();
    expect(screen.queryByPlaceholderText("Search or create project")).toBeNull();
  });

  it("moves the session into a picked project just like desktop", () => {
    mocks.isMobile = true;
    mocks.projects = ["Sprint 42"];
    renderSidebar();

    fireEvent.pointerDown(screen.getByTestId("conversation-actions"), { button: 0 });
    fireEvent.click(screen.getByTestId("move-to-project"));
    fireEvent.click(screen.getByRole("menuitem", { name: /Sprint 42/ }));

    // Same mutation contract as the desktop submenu pick.
    expect(mocks.moveToProject.mutate).toHaveBeenCalledWith({
      id: "conv_1",
      project: "Sprint 42",
    });
  });

  it("creates a project from a typed name that matches nothing", async () => {
    mocks.isMobile = true;
    mocks.projects = ["Sprint 42"];
    renderSidebar();

    fireEvent.pointerDown(screen.getByTestId("conversation-actions"), { button: 0 });
    fireEvent.click(screen.getByTestId("move-to-project"));

    fireEvent.change(screen.getByPlaceholderText("Search or create project"), {
      target: { value: "Roadmap" },
    });
    let finish!: (project: { id: string; name: string }) => void;
    mocks.createProject.mockReturnValue(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    fireEvent.click(screen.getByRole("menuitem", { name: /Create Roadmap/ }));

    expect(mocks.createProject).toHaveBeenCalledWith({ name: "Roadmap" });
    expect(mocks.moveToProject.mutate).not.toHaveBeenCalled();
    await act(async () => finish({ id: "p_Roadmap", name: "Roadmap" }));
    expect(mocks.moveToProject.mutate).toHaveBeenCalledWith({
      id: "conv_1",
      project: "Roadmap",
    });
  });

  it("files into an existing project after an inline create conflict", async () => {
    mocks.isMobile = true;
    mocks.projects = ["Sprint 42"];
    mocks.createProject.mockRejectedValueOnce(new ApiError("Project exists", 409, null));
    const realFetch = identity.authenticatedFetch;
    // Another sidebar read can fetch first, so only the project list is stubbed.
    const fetchSpy = vi
      .spyOn(identity, "authenticatedFetch")
      .mockImplementation((url, init) =>
        url === "/v1/projects" && !init?.method
          ? Promise.resolve(Response.json({ data: [{ id: "p_roadmap", name: "Roadmap" }] }))
          : realFetch(url, init),
      );
    onTestFinished(() => fetchSpy.mockRestore());
    renderSidebar();

    fireEvent.pointerDown(screen.getByTestId("conversation-actions"), { button: 0 });
    fireEvent.click(screen.getByTestId("move-to-project"));
    fireEvent.change(screen.getByPlaceholderText("Search or create project"), {
      target: { value: "Roadmap" },
    });
    fireEvent.click(screen.getByRole("menuitem", { name: /Create Roadmap/ }));

    await waitFor(() =>
      expect(mocks.moveToProject.mutate).toHaveBeenCalledWith({ id: "conv_1", project: "Roadmap" }),
    );
    expect(mocks.createProject).toHaveBeenCalledTimes(1);
    expect(fetchSpy).toHaveBeenCalledWith("/v1/projects");
  });

  it("offers no create row when the typed name already exists", () => {
    mocks.isMobile = true;
    mocks.projects = ["Sprint 42"];
    renderSidebar();

    fireEvent.pointerDown(screen.getByTestId("conversation-actions"), { button: 0 });
    fireEvent.click(screen.getByTestId("move-to-project"));

    fireEvent.change(screen.getByPlaceholderText("Search or create project"), {
      target: { value: "sprint 42" },
    });
    expect(screen.queryByRole("menuitem", { name: /Create/ })).toBeNull();
  });

  it("orders decorative project icons and a folder fallback before their names", () => {
    mocks.isMobile = true;
    mocks.projects = ["Sprint 42", "Legacy project"];
    mocks.projectIcons = { "Sprint 42": "🚀" };
    mockConversations([{ ...CONV, project_id: "p_Sprint 42", labels: {} }]);
    mocks.pinnedStore.set([CONV.id]);
    renderSidebar();

    fireEvent.pointerDown(screen.getByTestId("conversation-actions"), { button: 0 });
    fireEvent.click(screen.getByTestId("move-to-project"));

    const iconRow = screen.getByRole("menuitem", { name: "Sprint 42" });
    const emoji = iconRow.firstElementChild;
    expect(emoji).toHaveAttribute("data-testid", "project-icon");
    expect(emoji).toHaveAttribute("aria-hidden", "true");
    expect(emoji).toHaveTextContent("🚀");
    expect(emoji?.nextElementSibling).toHaveTextContent("Sprint 42");

    const fallback = screen.getByRole("menuitem", { name: "Legacy project" }).firstElementChild;
    expect(fallback?.tagName.toLowerCase()).toBe("svg");
    expect(fallback).toHaveAttribute("aria-hidden", "true");
    expect(fallback?.nextElementSibling).toHaveTextContent("Legacy project");

    const removeItem = screen.getByRole("menuitem", { name: "Remove from Sprint 42" });
    expect(removeItem.firstElementChild).toHaveAttribute("data-testid", "project-icon");
    expect(removeItem.firstElementChild).toHaveTextContent("🚀");
  });

  it("uses project names and the Remove label for desktop picker typeahead", async () => {
    mocks.projects = ["Alpha", "Sprint 42"];
    mocks.projectIcons = { "Sprint 42": "🚀" };
    mockConversations([{ ...CONV, project_id: "p_Sprint 42", labels: {} }]);
    mocks.pinnedStore.set([CONV.id]);
    const view = renderSidebar();

    fireEvent.pointerDown(screen.getByTestId("conversation-actions"), { button: 0 });
    const moveTrigger = screen.getByTestId("move-to-project");
    moveTrigger.focus();
    fireEvent.keyDown(moveTrigger, { key: "ArrowRight" });

    const alphaRow = await screen.findByRole("menuitem", { name: "Alpha" });
    const sprintRow = screen.getByRole("menuitem", { name: "Sprint 42" });
    expect(alphaRow.firstElementChild?.tagName.toLowerCase()).toBe("svg");
    expect(alphaRow.firstElementChild).toHaveAttribute("aria-hidden", "true");
    expect(alphaRow.firstElementChild?.nextElementSibling).toHaveTextContent("Alpha");
    expect(sprintRow.firstElementChild).toHaveAttribute("data-testid", "project-icon");
    expect(sprintRow.firstElementChild?.nextElementSibling).toHaveTextContent("Sprint 42");
    await waitFor(() => expect(alphaRow).toHaveFocus());
    fireEvent.keyDown(alphaRow, { key: "s" });
    await waitFor(() => expect(sprintRow).toHaveFocus());

    view.unmount();
    renderSidebar();
    fireEvent.pointerDown(screen.getByTestId("conversation-actions"), { button: 0 });
    const freshMoveTrigger = screen.getByTestId("move-to-project");
    freshMoveTrigger.focus();
    fireEvent.keyDown(freshMoveTrigger, { key: "ArrowRight" });

    const freshAlphaRow = await screen.findByRole("menuitem", { name: "Alpha" });
    const removeItem = screen.getByRole("menuitem", { name: "Remove from Sprint 42" });
    await waitFor(() => expect(freshAlphaRow).toHaveFocus());
    fireEvent.keyDown(freshAlphaRow, { key: "r" });
    await waitFor(() => expect(removeItem).toHaveFocus());
  });

  it("keeps the desktop side-flyout submenu (no in-place swap)", () => {
    // Desktop viewport (default). The project entry is a submenu trigger, and
    // opening the kebab never renders the in-place Back control.
    mocks.projects = ["Sprint 42"];
    renderSidebar();

    fireEvent.pointerDown(screen.getByTestId("conversation-actions"), { button: 0 });
    const moveItem = screen.getByTestId("move-to-project");
    // Radix SubTrigger advertises a submenu popup.
    expect(moveItem).toHaveAttribute("aria-haspopup", "menu");
    expect(screen.queryByTestId("project-picker-back")).toBeNull();
  });
});

describe("copy link", () => {
  it("copies the session's absolute link from above the lifecycle divider", async () => {
    const success = vi.spyOn(toast, "success");
    renderSidebar();

    fireEvent.pointerDown(screen.getByTestId("conversation-actions"), { button: 0 });
    const copyLink = screen.getByTestId("copy-conversation-link");
    const divider = screen.getAllByRole("separator").at(-1)!;
    expect(copyLink.compareDocumentPosition(divider)).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
    fireEvent.click(copyLink);

    expect(mocks.copyText).toHaveBeenCalledWith(`${window.location.origin}/c/conv_1`);
    await waitFor(() => expect(success).toHaveBeenCalledWith("Link copied"));
  });
});

describe("mark as unread", () => {
  it("re-lights the row's unread dot via an explicit mark-unread", () => {
    renderSidebar();

    // The row starts seen (no baseline) — no unread marker.
    expect(screen.queryByText("(unread)")).toBeNull();

    fireEvent.pointerDown(screen.getByTestId("conversation-actions"), { button: 0 });
    fireEvent.click(screen.getByTestId("mark-unread-conversation"));

    // The dot's accessible label appears immediately (in-tab tick on the
    // optimistic mirror write); the baseline is also synced to the server.
    expect(screen.getByText("(unread)")).toBeInTheDocument();
  });

  it("holds the dot on a running session until the turn finishes", () => {
    mockConversations([{ ...CONV, status: "running" }]);
    renderSidebar();

    fireEvent.pointerDown(screen.getByTestId("conversation-actions"), { button: 0 });
    fireEvent.click(screen.getByTestId("mark-unread-conversation"));

    // The dot stays suppressed mid-turn (the explicit override lifts the
    // active-row suppression, not the running one).
    expect(screen.queryByText("(unread)")).toBeNull();

    // Once the turn finishes (row re-renders as idle), the dot lights — the
    // baseline (kept in the in-memory mirror) now reads unseen for a
    // finished session.
    cleanup();
    mockConversations([{ ...CONV, status: "idle" }]);
    renderSidebar();
    expect(screen.getByText("(unread)")).toBeInTheDocument();
  });

  it("lights the dot on the active thread you're currently viewing", () => {
    // The active row normally suppresses the dot (you're reading it), but an
    // explicit mark-unread is a deliberate flag, so the dot must show.
    renderSidebar("conv_1");

    fireEvent.pointerDown(screen.getByTestId("conversation-actions"), { button: 0 });
    fireEvent.click(screen.getByTestId("mark-unread-conversation"));

    expect(screen.getByText("(unread)")).toBeInTheDocument();
  });

  it("is hidden once the row is already unread", () => {
    // Seed a baseline below updated_at (as the conversation list would) so
    // the row is already unseen.
    seedReadState([{ id: "conv_1", viewer_last_seen: CONV.updated_at - 1 }]);
    renderSidebar();

    expect(screen.getByText("(unread)")).toBeInTheDocument();
    fireEvent.pointerDown(screen.getByTestId("conversation-actions"), { button: 0 });
    expect(screen.queryByTestId("mark-unread-conversation")).toBeNull();
  });
});

describe("right-click context menu", () => {
  it("keeps the panel while the panel's button context menu is open", () => {
    setSidebarWidth(280);
    renderSidebar();
    vi.useFakeTimers();
    try {
      const link = screen.getByRole("link", { name: "My Session" });
      const panel = hoverIntoActionsPanel(link);
      fireEvent.contextMenu(within(panel).getByTestId("conversation-actions"));
      const menu = screen.getByRole("menu");
      expect(menu).toBeInTheDocument();
      act(() => vi.advanceTimersByTime(1100));
      expect(screen.getByTestId("session-actions-panel")).toBe(panel);
      // Rename from the panel's context menu opens the row editor.
      fireEvent.click(screen.getByTestId("rename-conversation"));
      expect(screen.getByTestId("rename-conversation-input")).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it("closes the panel when the panel's context menu dismisses away from the row", async () => {
    setSidebarWidth(280);
    renderSidebar();
    vi.useFakeTimers();
    try {
      const link = screen.getByRole("link", { name: "My Session" });
      const panel = hoverIntoActionsPanel(link);
      // Leave before opening the menu: jsdom's leave synthesis skips a panel
      // pointerleave once a descendant handled an event (see the helpers).
      fireEvent.pointerLeave(panel, { pointerType: "mouse", relatedTarget: document.body });
      fireEvent.contextMenu(within(panel).getByTestId("conversation-actions"));
      const menu = screen.getByRole("menu");
      fireEvent.keyDown(menu, { key: "Escape" });
      await act(() => vi.advanceTimersByTimeAsync(0));
      expect(screen.queryByTestId("session-actions-panel")).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it("offers no new window on a mobile viewport", () => {
    mocks.isMobile = true;
    renderSidebar();

    fireEvent.contextMenu(screen.getByRole("link", { name: /My Session/ }));

    expect(screen.getByTestId("rename-conversation")).toBeInTheDocument();
    expect(screen.queryByTestId("open-session-window")).toBeNull();
  });

  it.each([
    ["while it shows that session", "conv_1", false],
    ["after it moved to another session", "conv_2", true],
  ])("offers a pop-out's own session a new window only %s", (_name, shownId, offered) => {
    mockConversations([CONV, { ...CONV, id: "conv_2", title: "Other Session" }]);
    document.documentElement.dataset.sessionWindow = "true";
    document.documentElement.dataset.sessionWindowFor = "conv_1";
    try {
      renderSidebar(shownId);

      fireEvent.contextMenu(screen.getByRole("link", { name: /My Session/ }));
      expect(screen.getByTestId("rename-conversation")).toBeInTheDocument();
      expect(screen.queryByTestId("open-session-window") !== null).toBe(offered);
      fireEvent.keyDown(document.activeElement ?? document.body, { key: "Escape" });

      fireEvent.contextMenu(screen.getByRole("link", { name: /Other Session/ }));
      expect(screen.getByTestId("open-session-window")).toBeInTheDocument();
    } finally {
      delete document.documentElement.dataset.sessionWindow;
      delete document.documentElement.dataset.sessionWindowFor;
    }
  });

  it("offers Fork for a managed source", () => {
    mockConversations([{ ...CONV, labels: { "omnigent.host_type": "managed" } }]);
    renderSidebar();
    fireEvent.contextMenu(screen.getByRole("link", { name: /My Session/ }));
    expect(screen.getByRole("menu")).toHaveClass("menu-surface");
    const fork = screen.getByRole("menuitem", { name: "Fork" });
    expect(fork).not.toHaveAttribute("aria-disabled");
    fireEvent.click(fork);
    expect(screen.getByTestId("fork-session-dialog")).toHaveAttribute(
      "data-source-session-id",
      "conv_1",
    );
  });

  it("keeps the row and fork draft when the viewport crosses the mobile breakpoint", () => {
    const view = renderSidebar();
    const link = screen.getByRole("link", { name: /My Session/ });
    fireEvent.contextMenu(link);
    fireEvent.click(screen.getByRole("menuitem", { name: "Fork" }));
    const name = screen.getByRole("textbox", { name: "Fork name" });
    fireEvent.change(name, { target: { value: "Draft name" } });

    mocks.isMobile = true;
    view.rerenderSidebar();
    expect(screen.getByRole("link", { name: /My Session/ })).toBe(link);
    expect(screen.getByRole("textbox", { name: "Fork name" })).toBe(name);
    expect(name).toHaveValue("Draft name");

    mocks.isMobile = false;
    view.rerenderSidebar();
    expect(screen.getByRole("link", { name: /My Session/ })).toBe(link);
    expect(screen.getByRole("textbox", { name: "Fork name" })).toBe(name);
    expect(name).toHaveValue("Draft name");
  });

  it("opens the fork dialog for the selected session", () => {
    renderSidebar();

    fireEvent.contextMenu(screen.getByRole("link", { name: /My Session/ }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Fork" }));

    expect(screen.getByTestId("fork-session-dialog")).toHaveAttribute(
      "data-source-session-id",
      "conv_1",
    );
  });

  it("returns focus after a desktop context menu closes at a narrow viewport", async () => {
    mocks.isMobile = true;
    renderSidebar();
    const link = screen.getByRole("link", { name: /My Session/ });

    fireEvent.contextMenu(link);
    expect(screen.getByTestId("rename-conversation")).toBeInTheDocument();
    fireEvent.keyDown(screen.getByTestId("rename-conversation"), { key: "Escape" });

    // The modal menu restores focus once its scope unmounts, as on main.
    await waitFor(() => expect(link).toHaveFocus());
  });

  it("does not force focus to the row after a touch long-press menu closes", () => {
    vi.useFakeTimers();
    try {
      mocks.isMobile = true;
      mocks.anyCoarse = true;
      renderSidebar();
      const link = screen.getByRole("link", { name: /My Session/ });
      const pointer = {
        pointerId: 1,
        pointerType: "touch",
        isPrimary: true,
        button: 0,
        clientX: 200,
        clientY: 100,
      };

      fireEvent.pointerDown(link, pointer);
      act(() => vi.advanceTimersByTime(400));
      // The touch menu opens one frame after the hold (anchor priming).
      act(() => vi.advanceTimersToNextFrame());
      expect(screen.getByTestId("rename-conversation")).toBeInTheDocument();

      fireEvent.keyDown(screen.getByTestId("rename-conversation"), { key: "Escape" });

      expect(screen.queryByTestId("rename-conversation")).toBeNull();
      expect(link).not.toHaveFocus();
    } finally {
      vi.useRealTimers();
    }
  });

  it("dismisses a touch-opened menu when the same finger drags away", async () => {
    mocks.isMobile = true;
    mocks.anyCoarse = true;
    writeSwipeActions({ left: "archive", right: "delete" });
    renderSidebar();

    const link = screen.getByRole("link", { name: /My Session/ });
    fireEvent.pointerDown(link, {
      pointerId: 1,
      pointerType: "touch",
      isPrimary: true,
      button: 0,
      clientX: 200,
      clientY: 100,
    });
    await act(
      () =>
        new Promise((resolve) => {
          setTimeout(resolve, 750);
        }),
    );
    expect(screen.getByTestId("rename-conversation")).toBeInTheDocument();

    fireEvent.pointerMove(link, {
      pointerId: 1,
      pointerType: "touch",
      isPrimary: true,
      clientX: 20,
      clientY: 100,
    });
    fireEvent.pointerUp(link, {
      pointerId: 1,
      pointerType: "touch",
      isPrimary: true,
      clientX: 20,
      clientY: 100,
    });
    // Mirror the browser's touchend after pointerup.
    fireEvent.touchEnd(link, { touches: [] });

    expect(screen.queryByTestId("rename-conversation")).toBeNull();
    expect(mocks.archive.mutate).not.toHaveBeenCalled();
    expect(mocks.del.mutate).not.toHaveBeenCalled();
  });

  it("ends an active drag on a pointer-only release (no touch events)", () => {
    // A pointer-only release must end the drag; TouchSensor misses it.
    vi.useFakeTimers();
    try {
      mocks.anyCoarse = true;
      renderSidebar();
      const link = screen.getByRole("link", { name: /My Session/ });
      const row = link.closest("li")!;
      const touch = { pointerId: 1, pointerType: "touch", isPrimary: true, button: 0 };

      fireEvent.pointerDown(link, { ...touch, clientX: 100, clientY: 100 });
      act(() => vi.advanceTimersByTime(400));
      fireEvent.pointerMove(link, { ...touch, clientX: 115, clientY: 100 });
      expect(row).toHaveClass("opacity-40");

      fireEvent.pointerUp(link, { ...touch, clientX: 115, clientY: 100 });
      expect(row).not.toHaveClass("opacity-40");
    } finally {
      act(() => vi.runOnlyPendingTimers());
      vi.useRealTimers();
    }
  });

  it("does not synthesize another pointercancel while handling a native drag cancel", () => {
    vi.useFakeTimers();
    const pointerCancel = vi.fn();
    document.addEventListener("pointercancel", pointerCancel);
    try {
      mocks.anyCoarse = true;
      renderSidebar();
      const link = screen.getByRole("link", { name: /My Session/ });
      const row = link.closest("li")!;
      const touch = { pointerId: 1, pointerType: "touch", isPrimary: true, button: 0 };

      fireEvent.pointerDown(link, { ...touch, clientX: 100, clientY: 100 });
      act(() => vi.advanceTimersByTime(400));
      fireEvent.pointerMove(link, { ...touch, clientX: 115, clientY: 100 });
      expect(row).toHaveClass("opacity-40");

      fireEvent.pointerCancel(link, { ...touch, clientX: 115, clientY: 100 });

      expect(row).not.toHaveClass("opacity-40");
      expect(pointerCancel).toHaveBeenCalledTimes(1);
    } finally {
      document.removeEventListener("pointercancel", pointerCancel);
      act(() => vi.runOnlyPendingTimers());
      vi.useRealTimers();
    }
  });

  it("suppresses the trailing click when Escape cancels a touch drag before release", () => {
    vi.useFakeTimers();
    try {
      mocks.anyCoarse = true;
      renderSidebar();
      const link = screen.getByRole("link", { name: /My Session/ });
      const row = link.closest("li")!;
      const touch = { pointerId: 1, pointerType: "touch", isPrimary: true, button: 0 };

      fireEvent.pointerDown(link, { ...touch, clientX: 100, clientY: 100 });
      act(() => vi.advanceTimersByTime(400));
      fireEvent.pointerMove(link, { ...touch, clientX: 115, clientY: 100 });
      expect(row).toHaveClass("opacity-40");

      fireEvent.keyDown(document, { key: "Escape", code: "Escape" });
      expect(row).not.toHaveClass("opacity-40");
      act(() => vi.advanceTimersByTime(ROW_CLICK_SUPPRESS_WINDOW_MS + 1));
      fireEvent.pointerUp(link, { ...touch, clientX: 115, clientY: 100 });
      fireEvent.click(link);

      expect(screen.getByTestId("location-probe")).toHaveTextContent(/^\/$/);
    } finally {
      vi.useRealTimers();
    }
  });

  it("cancels an active touch drag when its row unmounts", () => {
    vi.useFakeTimers();
    try {
      mocks.anyCoarse = true;
      const view = renderSidebar();
      const link = screen.getByRole("link", { name: /My Session/ });
      const row = link.closest("li")!;
      // The synthetic cancel is dispatched on the document (the unmounted
      // row can no longer bubble to it), where the drag sensor listens.
      const pointerCancel = vi.fn();
      document.addEventListener("pointercancel", pointerCancel);

      fireEvent.pointerDown(link, {
        pointerId: 1,
        pointerType: "touch",
        isPrimary: true,
        button: 0,
        clientX: 100,
        clientY: 100,
      });
      act(() => vi.advanceTimersByTime(400));
      fireEvent.pointerMove(link, {
        pointerId: 1,
        pointerType: "touch",
        isPrimary: true,
        clientX: 115,
        clientY: 100,
      });
      expect(row).toHaveClass("opacity-40");

      act(() => {
        mockConversations([]);
        view.rerenderSidebar();
      });

      expect(pointerCancel).toHaveBeenCalledTimes(1);
      expect(screen.getByRole("status")).toHaveTextContent("Dragging was cancelled");
      document.removeEventListener("pointercancel", pointerCancel);
    } finally {
      act(() => vi.runOnlyPendingTimers());
      vi.useRealTimers();
    }
  });

  it.each(["quick-pin-conversation", "quick-archive-conversation", "conversation-actions"])(
    "opens the session menu when right-clicking the %s button",
    (testId) => {
      renderSidebar();

      expect(fireEvent.contextMenu(screen.getByTestId(testId))).toBe(false);

      expect(screen.getByTestId("rename-conversation")).toBeInTheDocument();
    },
  );

  it.each(["kebab", "context"])(
    "opens the shared actions from %s and drives their handlers",
    (menu) => {
      renderSidebar(undefined, serverInfo({ sibling_sessions: true }));

      // Nothing in the DOM until the row is right-clicked (the kebab menu is
      // closed, so its items aren't rendered either).
      expect(screen.queryByTestId("rename-conversation")).toBeNull();

      if (menu === "kebab") {
        fireEvent.pointerDown(screen.getByTestId("conversation-actions"), { button: 0 });
      } else {
        fireEvent.contextMenu(screen.getByRole("link", { name: /My Session/ }));
      }
      const addAgent = screen.getByTestId("add-sibling-session");
      expect(screen.getAllByRole("menuitem")[0]).toBe(addAgent);
      expect(addAgent.nextElementSibling).toHaveAttribute("role", "separator");

      // The context menu carries the full set of kebab actions — same testids,
      // so it renders from the shared ConversationMenuItems body.
      expect(screen.getByTestId("share-conversation")).toBeInTheDocument();
      expect(screen.getByTestId("rename-conversation")).toBeInTheDocument();
      expect(screen.getByTestId("move-to-project")).toBeInTheDocument();
      expect(screen.getByTestId("archive-conversation")).toBeInTheDocument();
      expect(screen.getByTestId("delete-conversation")).toBeInTheDocument();

      // Selecting Rename runs the same path as the kebab / double-click: the
      // inline rename input appears.
      fireEvent.click(screen.getByTestId("rename-conversation"));
      expect(screen.getByTestId("rename-conversation-input")).toBeInTheDocument();
    },
  );

  it.each(["kebab", "context"])(
    "opens another session in its own window from %s without leaving the current page",
    (menu) => {
      const popup = { location: { pathname: "blank", href: "about:blank" }, focus: vi.fn() };
      const open = vi.spyOn(window, "open").mockReturnValue(popup as unknown as Window);
      try {
        mockConversations([CONV, { ...CONV, id: "conv_2", title: "Current Session" }]);
        renderSidebar("conv_2", undefined, { header: <CurrentPath /> });
        const targetRow = screen.getByRole("link", { name: /My Session/ });

        if (menu === "kebab") {
          fireEvent.pointerDown(
            within(targetRow.closest("li")!).getByTestId("conversation-actions"),
            { button: 0 },
          );
        } else {
          fireEvent.contextMenu(targetRow);
        }
        fireEvent.click(screen.getByTestId("open-session-window"));

        expect(open).toHaveBeenCalledWith(
          "",
          "omnigent-session-conv_1",
          "popup,width=960,height=820",
        );
        expect(popup.location.href).toBe("/c/conv_1?window=session");
        expect(popup.focus).toHaveBeenCalled();
        expect(screen.getByTestId("current-path")).toHaveTextContent(/^\/c\/conv_2$/);
      } finally {
        open.mockRestore();
      }
    },
  );

  it("holds the list order under the pointer so a right-click rename hits the aimed row", () => {
    // A right-click is a single event, so nothing can cross-check it like the
    // double-click guard does — if the list reorders in the instant before
    // the click lands, the row that slid under the cursor opens its (visually
    // identical) menu and gets renamed. The fix is upstream: while the
    // pointer is inside the list, every row's sort key is frozen so rows
    // can't move under the cursor at all.
    const convA: Conversation = {
      ...CONV,
      id: "conv_a",
      title: "Session A",
      updated_at: 1_700_000_200,
    };
    const convB: Conversation = {
      ...CONV,
      id: "conv_b",
      title: "Session B",
      updated_at: 1_700_000_100,
    };
    mockConversations([convA, convB]);
    const view = renderSidebar();

    // The pointer moves over the list, aiming at session A (the top row).
    fireEvent.mouseOver(screen.getByTestId("sidebar-conversation-list"));

    // Session B's updated_at bumps past A before the right-click lands.
    mockConversations([{ ...convB, updated_at: 1_700_000_300 }, convA]);
    view.rerenderSidebar();

    // The order holds: A is still the top row, exactly where the user aims.
    const links = screen.getAllByRole("link", { name: /^Session/ });
    expect(links[0]).toHaveAccessibleName(/Session A/);

    // Right-click the top row and rename it — the PATCH targets session A.
    fireEvent.contextMenu(links[0]);
    fireEvent.click(screen.getByTestId("rename-conversation"));
    const input = screen.getByTestId("rename-conversation-input") as HTMLInputElement;
    expect(input).toHaveAttribute("maxLength", String(USER_SESSION_TITLE_MAX_CHARS));
    fireEvent.change(input, { target: { value: "Renamed A" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(mocks.rename.mutate).toHaveBeenCalledWith({ id: "conv_a", title: "Renamed A" });
  });

  it("keeps the order held while a rename edit is open even after the pointer leaves", () => {
    // The pointer naturally drifts out of the sidebar while typing a new
    // title. If that released the freeze, background updated_at churn would
    // shuffle rows around the open input — and moving the input's DOM node
    // blurs it, committing a half-typed title. An open rename edit must hold
    // the order on its own; the snap-back happens once the edit ends.
    const convA: Conversation = {
      ...CONV,
      id: "conv_a",
      title: "Session A",
      updated_at: 1_700_000_200,
    };
    const convB: Conversation = {
      ...CONV,
      id: "conv_b",
      title: "Session B",
      updated_at: 1_700_000_100,
    };
    mockConversations([convA, convB]);
    const view = renderSidebar();

    // Open the rename input on session A via right-click → Rename.
    fireEvent.mouseOver(screen.getByTestId("sidebar-conversation-list"));
    fireEvent.contextMenu(screen.getByRole("link", { name: /Session A/ }));
    fireEvent.click(screen.getByTestId("rename-conversation"));
    const input = screen.getByTestId("rename-conversation-input") as HTMLInputElement;

    // The pointer leaves the list mid-edit; then session B's updated_at bumps.
    fireEvent.mouseOut(screen.getByTestId("sidebar-conversation-list"), {
      relatedTarget: document.body,
    });
    mockConversations([{ ...convB, updated_at: 1_700_000_300 }, convA]);
    view.rerenderSidebar();

    // The edit row still holds the top slot (the edit input replaces A's link,
    // so B — below it — must still be the only link, not the first row).
    expect(screen.getByTestId("rename-conversation-input")).toBe(input);
    const listEl = screen.getByTestId("sidebar-conversation-list");
    const rowB = screen.getByRole("link", { name: /Session B/ });
    expect(input.compareDocumentPosition(rowB) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(listEl).toContainElement(rowB);

    // Committing the rename targets session A and releases the hold: the
    // order snaps to reality (B first).
    fireEvent.change(input, { target: { value: "Renamed A" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(mocks.rename.mutate).toHaveBeenCalledWith({ id: "conv_a", title: "Renamed A" });
    const after = screen.getAllByRole("link", { name: /^Session/ });
    expect(after[0]).toHaveAccessibleName(/Session B/);
  });

  it("snaps the order back to reality when the pointer leaves the list", () => {
    const convA: Conversation = {
      ...CONV,
      id: "conv_a",
      title: "Session A",
      updated_at: 1_700_000_200,
    };
    const convB: Conversation = {
      ...CONV,
      id: "conv_b",
      title: "Session B",
      updated_at: 1_700_000_100,
    };
    mockConversations([convA, convB]);
    const view = renderSidebar();

    fireEvent.mouseOver(screen.getByTestId("sidebar-conversation-list"));
    mockConversations([{ ...convB, updated_at: 1_700_000_300 }, convA]);
    view.rerenderSidebar();
    expect(screen.getAllByRole("link", { name: /^Session/ })[0]).toHaveAccessibleName(/Session A/);

    fireEvent.mouseOut(screen.getByTestId("sidebar-conversation-list"), {
      relatedTarget: document.body,
    });
    expect(screen.getAllByRole("link", { name: /^Session/ })[0]).toHaveAccessibleName(/Session B/);
  });
});

// The swipe's committed outcome: archive is a single mutate with no dialog;
// delete opens the confirm dialog and mutates nothing.
function expectCommitted(action: string) {
  if (action === "archive") {
    expect(mocks.archive.mutate).toHaveBeenCalledTimes(1);
    expect(screen.queryByText("Delete session?")).toBeNull();
  } else {
    expect(screen.getByText("Delete session?")).toBeInTheDocument();
    expect(mocks.archive.mutate).not.toHaveBeenCalled();
  }
}

function expectNothingCommitted() {
  expect(mocks.archive.mutate).not.toHaveBeenCalled();
  expect(screen.queryByText("Delete session?")).toBeNull();
}

describe("touch swipe actions", () => {
  // jsdom needs primary touch pointer events; its defaults omit these fields.
  const POINTER = { pointerId: 1, isPrimary: true, pointerType: "touch" as const };

  beforeEach(() => {
    mocks.anyCoarse = true;
  });

  // Keep the row mid-swipe so tests can inspect the reveal before release.
  function pointerEventAt(
    type: "pointerDown" | "pointerMove" | "pointerUp",
    target: Element,
    init: Record<string, unknown>,
    timeStamp: number,
  ) {
    const event = createEvent[type](target, { ...POINTER, ...init });
    Object.defineProperty(event, "timeStamp", { value: timeStamp });
    fireEvent(target, event);
  }

  function pointerUpWithoutUsableX(target: Element, timeStamp: number) {
    const event = createEvent.pointerUp(target, POINTER);
    Object.defineProperties(event, {
      clientX: { value: Number.NaN },
      timeStamp: { value: timeStamp },
    });
    fireEvent(target, event);
  }

  function conversationRow() {
    return screen.getByRole("link", { name: /My Session/ }).closest("li")!;
  }

  function moveSwipeRow(dx: number, durationMs = 500) {
    const link = screen.getByRole("link", { name: /My Session/ });
    const li = conversationRow();
    pointerEventAt("pointerDown", li, { clientX: 100, clientY: 100 }, 1_000);
    // First move locks the axis; the second carries it past the commit point.
    pointerEventAt(
      "pointerMove",
      li,
      { clientX: 100 + Math.sign(dx) * 20, clientY: 100 },
      1_000 + durationMs / 2,
    );
    pointerEventAt("pointerMove", li, { clientX: 100 + dx, clientY: 100 }, 1_000 + durationMs);
    return {
      li,
      release() {
        pointerEventAt("pointerUp", li, { clientX: 100 + dx, clientY: 100 }, 1_000 + durationMs);
        // Include the browser's trailing click, un-prevented: the row itself
        // must suppress it (see the trailing-click tests) — never the test.
        fireEvent.click(link);
      },
    };
  }

  function swipeRow(dx: number, durationMs = 500) {
    moveSwipeRow(dx, durationMs).release();
  }

  // The reveal sitting behind the row is inert and shows only the icon for the
  // action that direction commits to.
  function expectRevealIcons(li: Element, icons: { shows: string; hides: string }) {
    const reveal = within(li as HTMLElement).getByTestId("conversation-swipe-reveal");
    expect(reveal).toHaveClass("pointer-events-none");
    expect(reveal.querySelector(icons.shows)).not.toBeNull();
    expect(reveal.querySelector(icons.hides)).toBeNull();
  }

  it("maps the Settings swipe-left selection to the row's left-swipe action", async () => {
    // Archive is not the left default, so this only passes if Settings wrote it.
    await chooseSwipeActionInSettings("left", "archive");
    expect(readSwipeActions()).toEqual({ left: "archive", right: "archive" });

    renderSidebar();
    swipeRow(-90);

    expect(mocks.archive.mutate).toHaveBeenCalledTimes(1);
    expect(mocks.del.mutate).not.toHaveBeenCalled();
    expect(screen.queryByText("Delete session?")).toBeNull();
  });

  it("maps the Settings swipe-right selection to the row's right-swipe action", async () => {
    // Delete is not the right default, so this only passes if Settings wrote it.
    await chooseSwipeActionInSettings("right", "delete");
    expect(readSwipeActions()).toEqual({ left: "delete", right: "delete" });

    renderSidebar();
    swipeRow(90);

    expect(screen.getByText("Delete session?")).toBeInTheDocument();
    expect(mocks.archive.mutate).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    expect(mocks.del.mutate).toHaveBeenCalledTimes(1);
  });

  it("reveals the same action that fires in both configured directions", () => {
    writeSwipeActions({ left: "delete", right: "archive" });
    renderSidebar();

    const leftSwipe = moveSwipeRow(-90);
    expectRevealIcons(leftSwipe.li, { shows: ".lucide-trash-2", hides: ".lucide-archive" });
    leftSwipe.release();
    expect(screen.getByText("Delete session?")).toBeInTheDocument();
    expect(mocks.archive.mutate).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));

    const rightSwipe = moveSwipeRow(90);
    expectRevealIcons(rightSwipe.li, { shows: ".lucide-archive", hides: ".lucide-trash-2" });
    rightSwipe.release();
    expect(mocks.archive.mutate).toHaveBeenCalledTimes(1);
    expect(screen.queryByText("Delete session?")).toBeNull();
  });

  it("runs the archive path when swiping the archive-configured direction", () => {
    // Default: a rightward finger reveals Archive on the row's left side.
    renderSidebar();

    swipeRow(90);

    // Archiving is a single PATCH — the server stops the runner once the flag
    // commits, so a client-side stop would race it (see runArchive).
    expect(mocks.archive.mutate).toHaveBeenCalledWith({
      id: "conv_1",
      archived: true,
      deleteWorktree: false,
    });
    expect(mocks.archive.mutate).toHaveBeenCalledTimes(1);
    expect(mocks.stopSession.mutate).not.toHaveBeenCalled();
    // Archive never routes through delete.
    expect(mocks.del.mutate).not.toHaveBeenCalled();
  });

  it("keeps the reveal and committed action aligned through repeated swipe reversals", () => {
    writeSwipeActions({ left: "archive", right: "delete" });
    const frames: FrameRequestCallback[] = [];
    const requestFrame = vi
      .spyOn(window, "requestAnimationFrame")
      .mockImplementation((callback) => (frames.push(callback), frames.length));
    renderSidebar();
    const li = conversationRow();
    pointerEventAt("pointerDown", li, { clientX: 100, clientY: 100 }, 1_000);

    for (const dx of [-40, 40, -40, 40, -40]) {
      pointerEventAt("pointerMove", li, { clientX: 100 + dx, clientY: 100 }, 1_100);
      act(() => frames.splice(0).forEach((frame) => frame(1_116)));
      expectRevealIcons(li, {
        shows: dx < 0 ? ".lucide-archive" : ".lucide-trash-2",
        hides: dx < 0 ? ".lucide-trash-2" : ".lucide-archive",
      });
      expect(within(li).getByTestId("conversation-swipe-surface")).toHaveStyle({
        transform: `translateX(${dx}px)`,
      });
      expectNothingCommitted();
    }

    pointerEventAt("pointerUp", li, { clientX: 10, clientY: 100 }, 1_500);
    expect(mocks.archive.mutate).toHaveBeenCalledWith({
      id: "conv_1",
      archived: true,
      deleteWorktree: false,
    });
    expect(screen.queryByText("Delete session?")).toBeNull();
    expect(within(li).queryByTestId("conversation-swipe-reveal")).toBeNull();
    requestFrame.mockRestore();
  });

  it("opens the delete confirm dialog (no immediate delete) when swiping the delete direction", () => {
    // Default: a leftward finger reveals Delete on the row's right side.
    renderSidebar();

    swipeRow(-90);

    // The confirm dialog opens — delete stays behind it, so no mutation yet.
    expect(screen.getByText("Delete session?")).toBeInTheDocument();
    expect(mocks.del.mutate).not.toHaveBeenCalled();

    // Confirming in the dialog fires the same delete the kebab flow uses.
    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    expect(mocks.del.mutate).toHaveBeenCalledWith({ id: "conv_1", deleteBranch: false });
    expect(mocks.del.mutate).toHaveBeenCalledTimes(1);
  });

  it("suppresses the trailing click after a committed swipe so it doesn't navigate", () => {
    // Browsers can synthesize a click on the row link after the drag; the
    // row's click-capture guard must swallow it (no test-side preventDefault),
    // or a swipe-to-archive would also open the session it just archived.
    renderSidebar();
    expect(screen.getByTestId("location-probe")).toHaveTextContent("/");

    swipeRow(90);

    expect(mocks.archive.mutate).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("location-probe")).toHaveTextContent(/^\/$/);
  });

  it("suppresses the trailing click after a below-threshold swipe as well", () => {
    // Even an uncommitted (beyond-slop) swipe is a drag, not a tap — its
    // trailing click must not navigate either.
    renderSidebar();

    swipeRow(-40);

    expect(mocks.archive.mutate).not.toHaveBeenCalled();
    expect(screen.getByTestId("location-probe")).toHaveTextContent(/^\/$/);
  });

  it("keeps a plain tap navigating (the suppression is scoped to swipes)", () => {
    renderSidebar();

    fireEvent.click(screen.getByRole("link", { name: /My Session/ }));

    expect(screen.getByTestId("location-probe")).toHaveTextContent("/c/conv_1");
  });

  it("lets a click through once the suppression window elapses (AT activation)", () => {
    // An assistive-technology click may arrive after the swipe's suppression
    // window, without a preceding pointer event; it must still navigate.
    renderSidebar();
    vi.useFakeTimers();
    try {
      const swipe = moveSwipeRow(-40);
      pointerEventAt("pointerUp", swipe.li, { clientX: 60, clientY: 100 }, 1_500);
      act(() => {
        vi.advanceTimersByTime(ROW_CLICK_SUPPRESS_WINDOW_MS + 1);
      });
      fireEvent.click(screen.getByRole("link", { name: /My Session/ }));
      expect(screen.getByTestId("location-probe")).toHaveTextContent("/c/conv_1");
    } finally {
      vi.useRealTimers();
    }
  });

  it("shows the unarchive glyph when swiping an archived row", () => {
    // runArchive toggles, so on an archived row the gesture restores the
    // session — the reveal must mirror the kebab's Unarchive affordance, not
    // promise a re-archive.
    mockConversations([{ ...CONV, archived: true }]);
    renderSidebar();
    fireEvent.pointerDown(screen.getByTestId("session-filter"), {
      button: 0,
      ctrlKey: false,
      pointerType: "mouse",
    });
    fireEvent.click(screen.getByTestId("session-filter-archived"));
    fireEvent.keyDown(document.activeElement!, { key: "Escape" });

    const swipe = moveSwipeRow(90);
    expectRevealIcons(swipe.li, {
      shows: ".lucide-archive-restore",
      hides: ".lucide-archive",
    });
    swipe.release();

    // Releasing runs the same toggle the kebab's Unarchive item uses.
    expect(mocks.archive.mutate).toHaveBeenCalledWith({ id: "conv_1", archived: false });
  });

  it("claims the horizontal touch axis only while a swipe action is configured", () => {
    // Chrome samples touch-action at pointerdown, so only an inert swipe
    // direction can pan. CSS pan directions oppose finger travel.
    // Check the computed value: Tailwind touch-pan-* utilities do not compose.
    const touchAction = () => getComputedStyle(li()).touchAction;
    const first = renderSidebar();
    const li = conversationRow;
    expect(touchAction()).toBe("pan-y");
    first.unmount();

    writeSwipeActions({ left: "none", right: "delete" });
    const second = renderSidebar();
    expect(touchAction()).toBe("pan-y pan-right");
    second.unmount();

    writeSwipeActions({ left: "archive", right: "delete" });
    const third = renderSidebar();
    expect(touchAction()).toBe("pan-y");
    third.unmount();

    // With both directions inert, the browser keeps its horizontal gestures.
    writeSwipeActions({ left: "none", right: "none" });
    renderSidebar();
    expect(touchAction()).toBe("auto");
    expect(li().style.touchAction).toBe("");
  });

  it("does not start a swipe from a press on the row's kebab control", () => {
    // Radix opens the dropdown on the trigger's own pointerdown; a swipe that
    // then resolved would stack the archive/delete flow on the open menu.
    renderSidebar();
    const li = conversationRow();
    const kebab = within(li).getByTestId("conversation-actions");
    pointerEventAt("pointerDown", kebab, { clientX: 100, clientY: 100 }, 1_000);
    pointerEventAt("pointerMove", li, { clientX: 80, clientY: 100 }, 1_250);
    pointerEventAt("pointerMove", li, { clientX: 10, clientY: 100 }, 1_500);
    pointerEventAt("pointerUp", li, { clientX: 10, clientY: 100 }, 1_500);

    expect(within(li).queryByTestId("conversation-swipe-reveal")).toBeNull();
    expect(mocks.archive.mutate).not.toHaveBeenCalled();
    expect(mocks.del.mutate).not.toHaveBeenCalled();
  });

  it("keeps a jittery tap toward an inert direction navigating", () => {
    // An explicitly inert swipe-right mapping keeps a 15px rightward wobble
    // under the 25px scroll threshold, so it is still a tap — the trailing
    // click must navigate rather than be suppressed.
    writeSwipeActions({ left: "delete", right: "none" });
    renderSidebar();
    const li = conversationRow();
    pointerEventAt("pointerDown", li, { clientX: 100, clientY: 100 }, 1_000);
    pointerEventAt("pointerMove", li, { clientX: 115, clientY: 100 }, 1_050);
    pointerEventAt("pointerUp", li, { clientX: 115, clientY: 100 }, 1_100);
    fireEvent.click(screen.getByRole("link", { name: /My Session/ }));

    expect(screen.getByTestId("location-probe")).toHaveTextContent("/c/conv_1");
  });

  it("does nothing when swiping a direction mapped to none", () => {
    writeSwipeActions({ left: "delete", right: "none" });
    renderSidebar();

    swipeRow(90);

    expect(mocks.archive.mutate).not.toHaveBeenCalled();
    expect(mocks.del.mutate).not.toHaveBeenCalled();
    expect(screen.queryByText("Delete session?")).toBeNull();
  });

  it("supports both directions mapped to the same action", () => {
    // Both directions archive — a swipe either way runs the archive path.
    writeSwipeActions({ left: "archive", right: "archive" });
    const firstRender = renderSidebar();

    swipeRow(90);
    expect(mocks.archive.mutate).toHaveBeenCalledWith({
      id: "conv_1",
      archived: true,
      deleteWorktree: false,
    });

    mocks.archive.mutate.mockClear();
    firstRender.unmount();
    renderSidebar();
    swipeRow(-90);
    expect(mocks.archive.mutate).toHaveBeenCalledWith({
      id: "conv_1",
      archived: true,
      deleteWorktree: false,
    });
  });

  it("keeps the action captured when the gesture began if Settings changes mid-swipe", () => {
    renderSidebar();

    const swipe = moveSwipeRow(90);
    expectRevealIcons(swipe.li, { shows: ".lucide-archive", hides: ".lucide-trash-2" });
    act(() => writeSwipeActions({ left: "none", right: "delete" }));
    expectRevealIcons(swipe.li, { shows: ".lucide-archive", hides: ".lucide-trash-2" });
    swipe.release();

    expect(mocks.archive.mutate).toHaveBeenCalledTimes(1);
    expect(screen.queryByText("Delete session?")).toBeNull();
  });

  it("uses pointer-down eligibility when settings disable swipe before a pending release", () => {
    renderSidebar();
    const li = conversationRow();

    pointerEventAt("pointerDown", li, { clientX: 100, clientY: 100 }, 1_000);
    act(() => writeSwipeActions({ left: "none", right: "none" }));
    pointerEventAt("pointerUp", li, { clientX: 180, clientY: 100 }, 1_500);

    expect(mocks.archive.mutate).toHaveBeenCalledTimes(1);
  });

  it("bounds raw swipe-move rendering to one animation frame", () => {
    const frames: FrameRequestCallback[] = [];
    const requestFrame = vi
      .spyOn(window, "requestAnimationFrame")
      .mockImplementation((callback) => (frames.push(callback), frames.length));
    const cancelFrame = vi.spyOn(window, "cancelAnimationFrame").mockImplementation(() => {});
    renderSidebar();
    const li = conversationRow();

    pointerEventAt("pointerDown", li, { clientX: 100, clientY: 100 }, 1_000);
    pointerEventAt("pointerMove", li, { clientX: 80, clientY: 100 }, 1_010);
    pointerEventAt("pointerMove", li, { clientX: 60, clientY: 100 }, 1_020);
    pointerEventAt("pointerMove", li, { clientX: 40, clientY: 100 }, 1_030);

    expect(requestFrame).toHaveBeenCalledTimes(1);
    expect(frames).toHaveLength(1);
    act(() => frames[0](1_040));
    expect(screen.getByTestId("conversation-swipe-surface")).toHaveStyle({
      transform: "translateX(-60px)",
    });
    requestFrame.mockRestore();
    cancelFrame.mockRestore();
  });

  it("releases the armed touch guard when an ineligible row yields to scroll", () => {
    mockConversations([{ ...CONV, owner: "other@example.com" }]);
    writeSidebarOwnerFilter("shared");
    renderSidebar(undefined, serverInfo({ session_leave_enabled: true }));
    const li = conversationRow();
    vi.useFakeTimers();
    try {
      pointerEventAt("pointerDown", li, { clientX: 100, clientY: 100 }, 1_000);
      act(() => vi.advanceTimersByTime(400));
      // The touch menu opens one frame after the hold (anchor priming).
      act(() => vi.advanceTimersToNextFrame());
      expect(screen.getByTestId("leave-conversation")).toBeInTheDocument();
      pointerEventAt("pointerMove", li, { clientX: 115, clientY: 100 }, 1_410);
      expect(screen.queryByTestId("leave-conversation")).toBeNull();
      const touchMove = new TouchEvent("touchmove", { bubbles: true, cancelable: true });
      document.dispatchEvent(touchMove);

      expect(touchMove.defaultPrevented).toBe(false);
    } finally {
      vi.useRealTimers();
    }
  });

  it("does not swallow keyboard activation when a swipe has no trailing click", async () => {
    renderSidebar();
    const link = screen.getByRole("link", { name: /My Session/ });
    const li = conversationRow();

    pointerEventAt("pointerDown", li, { clientX: 100, clientY: 100 }, 1_000);
    pointerEventAt("pointerMove", li, { clientX: 80, clientY: 100 }, 1_250);
    pointerEventAt("pointerUp", li, { clientX: 60, clientY: 100 }, 1_500);
    await act(
      () =>
        new Promise<void>((resolve) => {
          setTimeout(resolve, 0);
        }),
    );
    fireEvent.keyDown(link, { key: "Enter" });
    fireEvent.click(link);

    expect(screen.getByTestId("location-probe")).toHaveTextContent("/c/conv_1");
  });

  it("does not fire the action for a short swipe below the commit threshold", () => {
    renderSidebar();

    // Past the activation lock (20px) but short of the commit distance (72px).
    swipeRow(-40);
    expect(mocks.archive.mutate).not.toHaveBeenCalled();
  });

  it.each([
    { dx: -50, action: "archive" },
    { dx: 50, action: "delete" },
  ] as const)("commits a fast short flick toward $action", ({ dx, action }) => {
    writeSwipeActions({ left: "archive", right: "delete" });
    renderSidebar();

    swipeRow(dx, 50);

    expectCommitted(action);
  });

  it.each([
    { dx: -50, action: "archive" },
    { dx: 50, action: "delete" },
  ] as const)("commits a pause-then-fast flick toward $action", ({ dx, action }) => {
    writeSwipeActions({ left: "archive", right: "delete" });
    renderSidebar();
    const li = conversationRow();

    pointerEventAt("pointerDown", li, { clientX: 100, clientY: 100 }, 1_000);
    // The pause must not dilute the velocity of the final 50ms movement window.
    pointerEventAt("pointerMove", li, { clientX: 100, clientY: 100 }, 1_500);
    pointerEventAt("pointerMove", li, { clientX: 100 + Math.sign(dx) * 20, clientY: 100 }, 1_525);
    pointerEventAt("pointerMove", li, { clientX: 100 + dx, clientY: 100 }, 1_550);
    pointerEventAt("pointerUp", li, { clientX: 100 + dx, clientY: 100 }, 1_550);

    expectCommitted(action);
  });

  it("commits when the final release-only segment crosses the distance threshold", () => {
    renderSidebar();
    const li = conversationRow();

    pointerEventAt("pointerDown", li, { clientX: 100, clientY: 100 }, 1_000);
    pointerEventAt("pointerMove", li, { clientX: 120, clientY: 100 }, 1_300);
    pointerEventAt("pointerMove", li, { clientX: 160, clientY: 100 }, 1_500);
    pointerEventAt("pointerUp", li, { clientX: 180, clientY: 100 }, 1_700);

    expect(mocks.archive.mutate).toHaveBeenCalledTimes(1);
  });

  it("promotes a pending release-only gesture and commits by distance", () => {
    renderSidebar();
    const li = conversationRow();

    pointerEventAt("pointerDown", li, { clientX: 100, clientY: 100 }, 1_000);
    pointerEventAt("pointerUp", li, { clientX: 180, clientY: 100 }, 1_500);

    expect(mocks.archive.mutate).toHaveBeenCalledTimes(1);
  });

  it.each([
    { dx: -50, action: "archive" },
    { dx: 50, action: "delete" },
  ] as const)("promotes a pending release-only flick toward $action", ({ dx, action }) => {
    writeSwipeActions({ left: "archive", right: "delete" });
    renderSidebar();
    const li = conversationRow();

    pointerEventAt("pointerDown", li, { clientX: 100, clientY: 100 }, 1_000);
    pointerEventAt("pointerUp", li, { clientX: 100 + dx, clientY: 100 }, 1_050);

    expectCommitted(action);
  });

  it.each([
    { dx: -80, dy: 90 },
    { dx: 80, dy: 80 },
  ])("does not promote a pending $dx,$dy release without horizontal intent", ({ dx, dy }) => {
    writeSwipeActions({ left: "archive", right: "delete" });
    renderSidebar();
    const li = conversationRow();

    pointerEventAt("pointerDown", li, { clientX: 100, clientY: 100 }, 1_000);
    pointerEventAt("pointerUp", li, { clientX: 100 + dx, clientY: 100 + dy }, 1_050);

    expectNothingCommitted();
  });

  it.each([
    { dx: -50, action: "archive" },
    { dx: 50, action: "delete" },
  ] as const)("commits a release-only short flick toward $action", ({ dx, action }) => {
    writeSwipeActions({ left: "archive", right: "delete" });
    renderSidebar();
    const li = conversationRow();

    pointerEventAt("pointerDown", li, { clientX: 100, clientY: 100 }, 1_000);
    pointerEventAt("pointerMove", li, { clientX: 100 + Math.sign(dx) * 20, clientY: 100 }, 1_500);
    pointerEventAt("pointerUp", li, { clientX: 100 + dx, clientY: 100 }, 1_550);

    expectCommitted(action);
  });

  it("uses the release-time direction and snapshot action after a reversal", () => {
    writeSwipeActions({ left: "archive", right: "delete" });
    renderSidebar();
    const li = conversationRow();

    pointerEventAt("pointerDown", li, { clientX: 100, clientY: 100 }, 1_000);
    pointerEventAt("pointerMove", li, { clientX: 80, clientY: 100 }, 1_300);
    pointerEventAt("pointerMove", li, { clientX: 40, clientY: 100 }, 1_500);
    act(() => writeSwipeActions({ left: "delete", right: "archive" }));
    pointerEventAt("pointerUp", li, { clientX: 180, clientY: 100 }, 1_550);

    expect(screen.getByText("Delete session?")).toBeInTheDocument();
    expect(mocks.archive.mutate).not.toHaveBeenCalled();
  });

  it("does not commit a noisy slow release-only segment", () => {
    renderSidebar();
    const li = conversationRow();

    pointerEventAt("pointerDown", li, { clientX: 100, clientY: 100 }, 1_000);
    pointerEventAt("pointerMove", li, { clientX: 80, clientY: 100 }, 1_300);
    pointerEventAt("pointerMove", li, { clientX: 45, clientY: 100 }, 1_350);
    pointerEventAt("pointerUp", li, { clientX: 50, clientY: 100 }, 1_400);

    expectNothingCommitted();
  });

  it("does not create a flick from an unusable pointer-up coordinate", () => {
    renderSidebar();
    const li = conversationRow();

    pointerEventAt("pointerDown", li, { clientX: 100, clientY: 100 }, 1_000);
    pointerEventAt("pointerMove", li, { clientX: 80, clientY: 100 }, 1_300);
    pointerEventAt("pointerMove", li, { clientX: 50, clientY: 100 }, 1_500);
    pointerUpWithoutUsableX(li, 1_510);

    expect(mocks.archive.mutate).not.toHaveBeenCalled();
  });

  it("does not commit a stale distance when the pointer-up coordinate is unusable", () => {
    renderSidebar();
    const li = conversationRow();

    pointerEventAt("pointerDown", li, { clientX: 100, clientY: 100 }, 1_000);
    pointerEventAt("pointerMove", li, { clientX: 80, clientY: 100 }, 1_300);
    pointerEventAt("pointerMove", li, { clientX: 20, clientY: 100 }, 1_500);
    pointerUpWithoutUsableX(li, 1_510);

    expect(mocks.archive.mutate).not.toHaveBeenCalled();
  });

  it.each([-50, 50] as const)("does not commit a single-event short swipe at %dpx", (dx) => {
    writeSwipeActions({ left: "archive", right: "delete" });
    renderSidebar();
    const li = conversationRow();

    pointerEventAt("pointerDown", li, { clientX: 100, clientY: 100 }, 1_000);
    pointerEventAt("pointerMove", li, { clientX: 100 + dx, clientY: 100 }, 1_500);
    pointerEventAt("pointerUp", li, { clientX: 100 + dx, clientY: 100 }, 1_510);

    expectNothingCommitted();
  });

  it.each([-50, 50] as const)("does not commit a noisy slow short swipe at %dpx", (dx) => {
    writeSwipeActions({ left: "archive", right: "delete" });
    renderSidebar();
    const li = conversationRow();
    const direction = Math.sign(dx);

    pointerEventAt("pointerDown", li, { clientX: 100, clientY: 100 }, 1_000);
    pointerEventAt("pointerMove", li, { clientX: 100 + direction * 20, clientY: 100 }, 1_300);
    pointerEventAt("pointerMove", li, { clientX: 100 + direction * 55, clientY: 100 }, 1_350);
    pointerEventAt("pointerMove", li, { clientX: 100 + dx, clientY: 100 }, 1_400);
    pointerEventAt("pointerUp", li, { clientX: 100 + dx, clientY: 100 }, 1_400);

    expectNothingCommitted();
  });

  it.each([-40, 40] as const)("does not commit a slow short drag at %dpx", (dx) => {
    writeSwipeActions({ left: "archive", right: "delete" });
    renderSidebar();

    swipeRow(dx, 500);

    expectNothingCommitted();
  });

  it("does not treat fast vertical-dominant travel as a flick", () => {
    writeSwipeActions({ left: "archive", right: "delete" });
    renderSidebar();
    const li = conversationRow();

    pointerEventAt("pointerDown", li, { clientX: 100, clientY: 100 }, 1_000);
    pointerEventAt("pointerMove", li, { clientX: 140, clientY: 160 }, 1_025);
    pointerEventAt("pointerUp", li, { clientX: 140, clientY: 160 }, 1_050);

    expectNothingCommitted();
  });

  it("resets an armed swipe when pointer capture is unexpectedly lost", () => {
    const frames: FrameRequestCallback[] = [];
    const requestFrame = vi
      .spyOn(window, "requestAnimationFrame")
      .mockImplementation((callback) => (frames.push(callback), frames.length));
    renderSidebar();

    const li = conversationRow();
    fireEvent.pointerDown(li, { ...POINTER, clientX: 200, clientY: 100 });
    fireEvent.pointerMove(li, { ...POINTER, clientX: 180, clientY: 100 });
    fireEvent.pointerMove(li, { ...POINTER, clientX: 100, clientY: 100 });
    act(() => frames[0](performance.now()));
    expect(screen.getByTestId("conversation-swipe-surface")).toHaveStyle({
      transform: "translateX(-81.33333333333333px)",
    });

    fireEvent.lostPointerCapture(li, POINTER);

    expect(screen.getByTestId("conversation-swipe-surface")).toHaveStyle({
      transform: "translateX(0px)",
    });
    fireEvent.pointerUp(li, { ...POINTER, clientX: 100, clientY: 100 });
    expect(mocks.archive.mutate).not.toHaveBeenCalled();
    expect(mocks.del.mutate).not.toHaveBeenCalled();

    // The mid-swipe capture loss must also arm click suppression: the
    // browser's synthesized trailing click would otherwise navigate into the
    // row that was being swiped away.
    fireEvent.click(screen.getByRole("link", { name: /My Session/ }));
    expect(screen.getByTestId("location-probe")).toHaveTextContent(/^\/$/);
    requestFrame.mockRestore();
  });

  it("keeps capture-loss suppression armed until the original pointer releases", () => {
    vi.useFakeTimers();
    try {
      renderSidebar();
      const li = conversationRow();

      fireEvent.pointerDown(li, { ...POINTER, clientX: 200, clientY: 100 });
      fireEvent.pointerMove(li, { ...POINTER, clientX: 180, clientY: 100 });
      fireEvent.lostPointerCapture(li, POINTER);
      act(() => vi.advanceTimersByTime(ROW_CLICK_SUPPRESS_WINDOW_MS + 1));
      fireEvent.pointerUp(li, { ...POINTER, clientX: 180, clientY: 100 });
      fireEvent.click(screen.getByRole("link", { name: /My Session/ }));

      expect(screen.getByTestId("location-probe")).toHaveTextContent(/^\/$/);
    } finally {
      vi.useRealTimers();
    }
  });

  it.each([
    { deltaX: -90, action: "delete" },
    { deltaX: 90, action: "archive" },
  ] as const)(
    "ignores a descendant's implicit capture loss before completing $action",
    ({ deltaX, action }) => {
      writeSwipeActions({ left: "delete", right: "archive" });
      renderSidebar();

      const link = screen.getByRole("link", { name: /My Session/ });
      const li = conversationRow();
      let captured = false;
      li.setPointerCapture = () => {
        captured = true;
      };
      li.hasPointerCapture = () => captured;
      li.releasePointerCapture = () => {
        captured = false;
      };
      fireEvent.pointerDown(link, { ...POINTER, clientX: 200, clientY: 100 });
      fireEvent.pointerMove(link, {
        ...POINTER,
        clientX: 200 + Math.sign(deltaX) * 20,
        clientY: 100,
      });
      fireEvent.lostPointerCapture(link, POINTER);
      expect(captured).toBe(true);
      fireEvent.pointerMove(li, { ...POINTER, clientX: 200 + deltaX, clientY: 100 });
      fireEvent.pointerUp(li, { ...POINTER, clientX: 200 + deltaX, clientY: 100 });
      expect(captured).toBe(false);

      if (action === "delete") {
        expect(screen.getByText("Delete session?")).toBeInTheDocument();
      } else {
        expect(mocks.archive.mutate).toHaveBeenCalledWith({
          id: "conv_1",
          archived: true,
          deleteWorktree: false,
        });
      }
    },
  );

  it.each([-72, -71, 71, 72])("enforces the default slow-swipe boundary at %dpx", (deltaX) => {
    renderSidebar();

    swipeRow(deltaX, 500);

    if (Math.abs(deltaX) < 72) {
      expectNothingCommitted();
    } else {
      expectCommitted(deltaX < 0 ? "delete" : "archive");
    }
    expect(mocks.del.mutate).not.toHaveBeenCalled();
  });

  it("commits the configured action on a wide viewport with a coarse pointer", () => {
    expect(mocks.isMobile).toBe(false);
    expect(mocks.anyCoarse).toBe(true);
    renderSidebar();

    swipeRow(90);
    expect(mocks.archive.mutate).toHaveBeenCalledTimes(1);
  });

  it("honors a real touch sequence even when capabilities report no touch", () => {
    // A touch pointer event IS proof of touch. Capability queries
    // (`maxTouchPoints`, `any-pointer: coarse`) gate affordances only and can
    // read false on a fine-primary laptop whose digitizer never re-notifies —
    // gesture recognition branches on the sequence's own `pointerType`.
    mocks.anyCoarse = false;
    renderSidebar();

    swipeRow(90);
    expect(mocks.archive.mutate).toHaveBeenCalledTimes(1);
  });

  it("ignores non-touch pointers when a coarse pointer also exists", () => {
    // A touchscreen laptop's pen and mouse paths remain inert.
    renderSidebar();

    const li = conversationRow();
    for (const [pointerId, pointerType] of ["pen", "mouse"].entries()) {
      const pointer = { pointerId, isPrimary: true, pointerType };
      fireEvent.pointerDown(li, { ...pointer, clientX: 100, clientY: 100 });
      fireEvent.pointerMove(li, { ...pointer, clientX: 120, clientY: 100 });
      fireEvent.pointerMove(li, { ...pointer, clientX: 190, clientY: 100 });
      fireEvent.pointerUp(li, { ...pointer, clientX: 190, clientY: 100 });
    }

    expect(mocks.archive.mutate).not.toHaveBeenCalled();
    expect(mocks.del.mutate).not.toHaveBeenCalled();
  });

  it("yields a primarily-vertical drag to scroll (no action)", () => {
    // A mostly-vertical move is scroll intent — the gesture bails and never
    // fires, even though it travels well past the commit distance horizontally.
    renderSidebar();

    const li = conversationRow();
    fireEvent.pointerDown(li, { ...POINTER, clientX: 100, clientY: 100 });
    // First move is dominated by the vertical axis → decided="other".
    fireEvent.pointerMove(li, { ...POINTER, clientX: 105, clientY: 140 });
    fireEvent.pointerMove(li, { ...POINTER, clientX: 10, clientY: 180 });
    fireEvent.pointerUp(li, { ...POINTER, clientX: 10, clientY: 180 });

    expect(mocks.archive.mutate).not.toHaveBeenCalled();
    expect(mocks.del.mutate).not.toHaveBeenCalled();
  });
});

describe("sharing kill switch", () => {
  it("disables the row's Share item for a manager when sharing_mode is off", () => {
    mockConversations([CONV]);
    renderSidebar(undefined, serverInfo({ sharing_mode: "off" }));
    fireEvent.contextMenu(screen.getByRole("link", { name: /My Session/ }));
    expect(screen.getByTestId("share-conversation")).toHaveAttribute("data-disabled");
  });

  it("keeps the row's Share item enabled for a manager when sharing is on", () => {
    mockConversations([CONV]);
    renderSidebar(undefined, serverInfo({ sharing_mode: "on" }));

    fireEvent.contextMenu(screen.getByRole("link", { name: /My Session/ }));

    expect(screen.getByTestId("share-conversation")).not.toHaveAttribute("data-disabled");
  });

  it("omits the row's Share item entirely in single-user mode", () => {
    // Explicit single_user marker: no other users to share with, so the item
    // is removed — not just disabled like the sharing-off case.
    // isCurrentServerLocal is mocked false, so this exercises the single-user
    // gate specifically (not the local-server path).
    mockConversations([CONV]);
    renderSidebar(undefined, serverInfo({ single_user: true }));

    fireEvent.contextMenu(screen.getByRole("link", { name: /My Session/ }));

    expect(screen.queryByTestId("share-conversation")).toBeNull();
    // Other row actions still render — only Share is gated on single-user.
    expect(screen.getByTestId("rename-conversation")).toBeInTheDocument();
  });

  it("keeps the row's Share item on a multi-user header-auth deploy (not single_user)", () => {
    // Header-auth multi-user (SSO proxy): accounts off AND no login_url, same
    // shape as single-user, but single_user false — the item must stay.
    mockConversations([CONV]);
    renderSidebar(undefined, serverInfo({ single_user: false }));

    fireEvent.contextMenu(screen.getByRole("link", { name: /My Session/ }));

    expect(screen.getByTestId("share-conversation")).toBeInTheDocument();
    expect(screen.getByTestId("share-conversation")).not.toHaveAttribute("data-disabled");
  });
});

describe("create automation from a session", () => {
  const AUTOMATION_INFO = {
    automations_enabled: true,
    scheduled_task_source_sessions: true,
  } satisfies Partial<ServerInfo>;
  const AGENT_SESSION: Conversation = { ...CONV, agent_id: "ag_1" };

  it("offers Create automation right below Mark as unread and opens the dialog for the session", () => {
    mockConversations([AGENT_SESSION]);
    renderSidebar(undefined, serverInfo(AUTOMATION_INFO));

    fireEvent.contextMenu(screen.getByRole("link", { name: /My Session/ }));

    const items = screen.getAllByRole("menuitem");
    const readState = items.indexOf(screen.getByTestId("mark-unread-conversation"));
    expect(items[readState + 1]).toBe(screen.getByTestId("create-automation-from-session"));
    expect(items[readState + 1]).toHaveTextContent(/^Create automation$/);

    fireEvent.click(screen.getByTestId("create-automation-from-session"));
    expect(screen.getByTestId("create-automation-dialog")).toHaveAttribute(
      "data-conversation-id",
      "conv_1",
    );
  });

  it.each([
    [
      "automations are off",
      serverInfo({ ...AUTOMATION_INFO, automations_enabled: false }),
      AGENT_SESSION,
    ],
    [
      "the server can't copy sessions",
      serverInfo({ ...AUTOMATION_INFO, scheduled_task_source_sessions: false }),
      AGENT_SESSION,
    ],
    [
      "an automation already runs from the session",
      serverInfo(AUTOMATION_INFO),
      { ...AGENT_SESSION, labels: { "omnigent.scheduled_task_source": "st_1" } },
    ],
    [
      "the viewer doesn't own the session",
      serverInfo(AUTOMATION_INFO),
      { ...AGENT_SESSION, owner: "someone@example.com", permission_level: 1 },
    ],
  ])("leaves it out when %s", (_reason, info, conversation) => {
    mockConversations([conversation]);
    renderSidebar(undefined, info);
    if (conversation.owner) openSharedTab();

    fireEvent.contextMenu(screen.getByRole("link", { name: /My Session/ }));

    expect(screen.getByTestId("fork-conversation")).toBeInTheDocument();
    expect(screen.queryByTestId("create-automation-from-session")).toBeNull();
  });
});

describe("peek mode row menu", () => {
  // Peek render variant: the menu content portals OUTSIDE the <aside>, so
  // moving the pointer from the kebab into the open menu fires the aside's
  // onPointerLeave. The grace-period close must hold while a menu is open.
  function renderPeek() {
    const onClose = vi.fn();
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <SidebarDataProvider>
          <TooltipProvider>
            <MemoryRouter>
              <Sidebar open={false} peek onClose={onClose} />
            </MemoryRouter>
          </TooltipProvider>
        </SidebarDataProvider>
      </QueryClientProvider>,
    );
    return { onClose };
  }

  beforeEach(() => vi.useFakeTimers({ shouldAdvanceTime: true }));
  afterEach(() => vi.useRealTimers());

  it("holds the peek open while a row's kebab menu is open", () => {
    const { onClose } = renderPeek();

    // Open the row's kebab (Radix opens on pointerdown) — its content portals
    // outside the aside, so the pointer entering it leaves the aside.
    fireEvent.pointerDown(screen.getByTestId("conversation-actions"), { button: 0 });
    expect(screen.getByTestId("rename-conversation")).toBeInTheDocument();

    const aside = screen.getByRole("complementary", { name: "Conversations" });
    fireEvent.pointerLeave(aside);

    // Grace period elapses, but the open menu holds the peek — no close.
    vi.advanceTimersByTime(1000);
    expect(onClose).not.toHaveBeenCalled();
  });

  it("closes once the menu is gone and the pointer is away", () => {
    const { onClose } = renderPeek();

    const aside = screen.getByRole("complementary", { name: "Conversations" });
    // No menu open: a plain pointer-leave closes after the grace period.
    fireEvent.pointerLeave(aside);
    vi.advanceTimersByTime(1000);
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});
