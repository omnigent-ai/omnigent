import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, useLocation } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { Conversation } from "@/hooks/useConversations";
import type * as ConversationsModule from "@/hooks/useConversations";
import type * as UnseenConversationsModule from "@/hooks/useUnseenConversations";
import type * as UseFileContentModule from "@/hooks/useFileContent";
import type * as SessionsApiModule from "@/lib/sessionsApi";
import type * as ScheduledTasksApiModule from "@/lib/scheduledTasksApi";
import { deleteScheduledTask } from "@/lib/scheduledTasksApi";
import type { ServerInfo } from "@/lib/capabilities";
import {
  factoryKeys,
  LEAD_IDENTITY_ID,
  type IdentityPage,
  type ProjectIdentity,
} from "@/lib/factoryApi";
import { setOmnigentHostConfig } from "@/lib/host";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { USER_SESSION_TITLE_MAX_CHARS } from "@/lib/sessionTitles";
import { PINNED_LABEL_KEY, PIN_WRITE_MUTATION_KEY } from "@/lib/sessionListCache";
import { MUTED_LABEL_KEY } from "@/lib/sessionMute";
import { toast } from "sonner";
import { DropdownMenuItem } from "@/components/ui/dropdown-menu";
import { resetDesktopCommandsForTests } from "@/lib/desktopCommands";
import { usePaletteCommandsStore } from "@/store/paletteCommands";
import { useRecentSessionSwitchStore } from "@/hooks/useRecentSessionSwitch";
import { HeaderConversationMenu } from "./HeaderConversationMenu";
import { resetArchiveNavigationForTests } from "./sessionCommands/archiveNavigation";

const mocks = vi.hoisted(() => ({
  isMobile: false,
  factoryAvailable: false,
  projects: [{ id: "project-1", name: "Sprint 42" }] as {
    id: string | null;
    name: string;
    icon?: string | null;
  }[],
  togglePinned: vi.fn(),
  togglePinnedAsync: vi.fn(() => Promise.resolve({})),
  rename: vi.fn(),
  moveToProject: vi.fn(),
  archive: vi.fn(),
  deleteConversation: vi.fn(),
  markUnread: vi.fn(),
  fork: vi.fn(),
  exportTranscript: vi.fn(),
  triggerDownload: vi.fn(),
  toastError: vi.fn(),
}));

vi.mock("@/components/scheduled/CreateAutomationFromSessionDialog", () => ({
  CreateAutomationFromSessionDialog: ({ conversation }: { conversation: { id: string } }) => (
    <div data-testid="create-automation-dialog" data-conversation-id={conversation.id} />
  ),
}));
// A session an automation runs from: its delete looks up and deletes the automation.
vi.mock("@/lib/scheduledTasksApi", async (importOriginal) => ({
  ...(await importOriginal<typeof ScheduledTasksApiModule>()),
  getScheduledTask: vi.fn(() => Promise.resolve({ id: "st_1", name: "Weekly rubric" })),
  deleteScheduledTask: vi.fn(() => Promise.resolve()),
}));

vi.mock("@/hooks/useIsMobileViewport", () => ({
  useIsMobileViewport: () => mocks.isMobile,
}));

vi.mock("@/hooks/useConversations", async (importOriginal) => {
  const actual = await importOriginal<typeof ConversationsModule>();
  return {
    ...actual,
    useProjects: () => ({ data: mocks.projects }),
    useTogglePinnedConversation: () => ({
      mutate: mocks.togglePinned,
      mutateAsync: mocks.togglePinnedAsync,
    }),
    useRenameConversation: () => ({ mutate: mocks.rename, isPending: false }),
    useMoveToProject: () => ({ mutate: mocks.moveToProject }),
    useArchiveConversation: () => ({ mutate: mocks.archive }),
    useStopAndDeleteConversation: () => ({
      mutate: mocks.deleteConversation,
      isPending: false,
    }),
  };
});

vi.mock("@/hooks/useUnseenConversations", async (importOriginal) => {
  const actual = await importOriginal<typeof UnseenConversationsModule>();
  return { ...actual, markConversationUnread: mocks.markUnread };
});

vi.mock("@/lib/sessionsApi", async (importOriginal) => {
  const actual = await importOriginal<typeof SessionsApiModule>();
  return { ...actual, exportSessionTranscript: mocks.exportTranscript };
});

vi.mock("@/hooks/useFileContent", async (importOriginal) => {
  const actual = await importOriginal<typeof UseFileContentModule>();
  return { ...actual, triggerBrowserDownload: mocks.triggerDownload };
});

// `toast` is callable too: archiving shows the Undo pill via `toast(...)`.
vi.mock("sonner", () => ({
  toast: Object.assign(vi.fn(), { error: mocks.toastError, custom: vi.fn(), dismiss: vi.fn() }),
}));

const CONVERSATION: Conversation = {
  id: "conv-1",
  object: "conversation",
  title: "Quarterly planning",
  created_at: 1_700_000_000,
  updated_at: 1_700_000_100,
  labels: {},
  permission_level: 3,
  git_branch: "feature/quarterly-planning",
};

const SECOND_CONVERSATION: Conversation = {
  ...CONVERSATION,
  id: "conv-2",
  title: "Release planning",
  updated_at: 1_700_000_200,
  git_branch: "feature/release-planning",
};

const LEAD_LABEL = "00000000000000000000000000000001";

/** A cached roster whose one role, found by its session label, has *active* as its session. */
function rosterOf(roleLabel: string, active: string): IdentityPage {
  const id = roleLabel === LEAD_LABEL ? LEAD_IDENTITY_ID : roleLabel;
  const role = { id, active_session_id: active } as ProjectIdentity;
  return { data: [role], next_cursor: null, router_identity_id: null };
}

function LocationProbe() {
  const location = useLocation();
  return <output data-testid="location">{`${location.pathname}${location.search}`}</output>;
}

function menuTree(
  overrides: Partial<Parameters<typeof HeaderConversationMenu>[0]> = {},
  capability: boolean | "missing" = true,
  // A QueryClientProvider is required: the menu reads useQueryClient() to hand
  // the post-archive Undo toast a client for unarchiving.
  queryClient = new QueryClient(),
) {
  return (
    <QueryClientProvider client={queryClient}>
      <CapabilitiesProvider
        info={{
          ...FALLBACK_SERVER_INFO,
          archive_worktree_cleanup: true,
          factory_available: mocks.factoryAvailable,
          ...(capability === "missing" ? {} : { sibling_sessions: capability }),
        }}
      >
        <MemoryRouter initialEntries={[`/c/${overrides.conversation?.id ?? CONVERSATION.id}`]}>
          <HeaderConversationMenu
            conversation={CONVERSATION}
            currentProject={null}
            canShare
            canFork
            onShare={() => {}}
            onFork={mocks.fork}
            {...overrides}
          />
          <LocationProbe />
        </MemoryRouter>
      </CapabilitiesProvider>
    </QueryClientProvider>
  );
}

function renderMenu(
  overrides: Partial<Parameters<typeof HeaderConversationMenu>[0]> = {},
  queryClient?: QueryClient,
) {
  return render(menuTree(overrides, true, queryClient));
}

function openMenu() {
  fireEvent.pointerDown(screen.getByRole("button", { name: "Conversation actions" }), {
    button: 0,
  });
}

it.each([false, true])("keeps a Factory role's project fixed on mobile=%s", (mobile) => {
  mocks.isMobile = mobile;
  mocks.factoryAvailable = true;
  renderMenu({
    conversation: { ...CONVERSATION, labels: { "omnigent.project_identity_id": "reviewer-role" } },
    currentProject: "Sprint 42",
  });
  openMenu();
  expect(screen.queryByTestId("header-move-to-project")).not.toBeInTheDocument();
  expect(screen.getByRole("menuitem", { name: /^Rename/ })).toBeInTheDocument();
  expect(
    screen.queryByRole("textbox", { name: "Search or create project" }),
  ).not.toBeInTheDocument();
});

it.each([
  { session: "the Lead's", roleLabel: LEAD_LABEL, shown: false },
  { session: "the Lead's replaced", roleLabel: LEAD_LABEL, active: "conv-2", shown: true },
  { session: "another role's", roleLabel: "reviewer-role", shown: false },
  { session: "an ordinary", shown: true },
  { session: "a replaced role's", roleLabel: "reviewer-role", active: "conv-2", shown: true },
  { session: "a Factory-off role's", roleLabel: "reviewer-role", factoryOff: true, shown: true },
])("offers Pin and Archive in the menu and ⌘K on $session session: $shown", (row) => {
  const { roleLabel, active, factoryOff = false, shown } = row;
  mocks.factoryAvailable = !factoryOff;
  const client = new QueryClient();
  if (roleLabel && active)
    client.setQueryData(factoryKeys.identities("project-1"), rosterOf(roleLabel, active));
  const labels: Record<string, string> = roleLabel
    ? { "omnigent.project_identity_id": roleLabel }
    : {};
  renderMenu({ conversation: { ...CONVERSATION, project_id: "project-1", labels } }, client);
  openMenu();
  expect(!!screen.queryByTestId("header-pin-conversation")).toBe(shown);
  expect(!!screen.queryByTestId("header-archive-conversation")).toBe(shown);
  const paletteIds = Object.values(usePaletteCommandsStore.getState().groups).flatMap((group) =>
    group.commands.map((command) => command.id),
  );
  expect(paletteIds.includes("open-session:conv-1:pin")).toBe(shown);
  expect(paletteIds.includes("open-session:conv-1:archive")).toBe(shown);
});

it("restores a labelled session's project action when Factory turns off live", () => {
  const overrides = {
    conversation: { ...CONVERSATION, labels: { "omnigent.project_identity_id": "reviewer-role" } },
    currentProject: "Sprint 42",
  };
  const client = new QueryClient();
  mocks.factoryAvailable = true;
  const view = render(menuTree(overrides, true, client));
  openMenu();
  expect(screen.queryByTestId("header-move-to-project")).not.toBeInTheDocument();
  mocks.factoryAvailable = false;
  view.rerender(menuTree(overrides, true, client));
  expect(screen.getByTestId("header-move-to-project")).toBeInTheDocument();
  mocks.factoryAvailable = true;
  view.rerender(menuTree(overrides, true, client));
  expect(screen.queryByTestId("header-move-to-project")).not.toBeInTheDocument();
});

beforeEach(() => {
  setOmnigentHostConfig({});
  mocks.isMobile = false;
  mocks.factoryAvailable = false;
  mocks.projects = [{ id: "project-1", name: "Sprint 42" }];
  vi.clearAllMocks();
});

afterEach(cleanup);

describe("HeaderConversationMenu", () => {
  it.each([false, true])(
    "offers sibling creation but prevents independent project moves (mobile=%s)",
    (mobile) => {
      mocks.isMobile = mobile;
      renderMenu({
        conversation: {
          ...CONVERSATION,
          family: { id: "family", representative_id: "another", pinned: false },
        },
      });
      openMenu();
      const addAgent = screen.getByTestId("add-sibling-session");
      expect(addAgent).toBeVisible();
      expect(screen.getAllByRole("menuitem")[0]).toBe(addAgent);
      expect(addAgent.nextElementSibling).toHaveAttribute("role", "separator");
      expect(screen.queryByTestId("header-move-to-project")).not.toBeInTheDocument();
    },
  );

  it("keeps an unsupported Fork visible without opening its dialog", () => {
    renderMenu({ forkDisabledReason: "Forking this sandbox session is not supported yet." });
    openMenu();
    const fork = screen.getByTestId("header-fork-conversation");
    expect(fork).toHaveAttribute("aria-disabled", "true");
    expect(fork).toHaveAttribute("aria-describedby");
    expect(fork).toHaveAccessibleDescription("Forking this sandbox session is not supported yet.");
    fireEvent.click(fork);
    fireEvent.keyDown(fork, { key: "Enter" });
    expect(mocks.fork).not.toHaveBeenCalled();
    expect(fork).toBeInTheDocument();
  });

  it("exposes an accessible trigger and the established action order", () => {
    renderMenu();
    const trigger = screen.getByRole("button", { name: "Conversation actions" });
    expect(trigger).toHaveAttribute("aria-haspopup", "menu");
    expect(trigger).not.toHaveClass("md:opacity-0");
    expect(trigger).not.toHaveClass("md:group-hover/breadcrumb:opacity-100");
    expect(trigger).not.toHaveClass("md:group-focus-within/breadcrumb:opacity-100");
    expect(trigger).not.toHaveClass("data-[state=open]:opacity-100");
    expect(trigger.querySelector("svg")).toHaveClass("lucide-ellipsis");

    openMenu();
    // Rename and Move session live in the kebab on desktop too, alongside the
    // breadcrumb title (HeaderTitle) and folder tag (HeaderProjectTag) shortcuts.
    expect(screen.getAllByRole("menuitem").map((item) => item.textContent?.trim())).toEqual([
      "Add nested agent",
      "Open in new window",
      "Pin",
      "Share",
      "Fork",
      "Export",
      "Rename",
      "Mark as unread",
      "Add to project",
      "Archive",
      "Delete",
    ]);
    expect(screen.getByTestId("header-move-to-project")).toBeInTheDocument();
    expect(screen.getByTestId("header-rename-conversation")).toBeInTheDocument();
  });

  it("opens the session in a sized popup from Open in new window", () => {
    const popup = { location: { pathname: "blank", href: "about:blank" }, focus: vi.fn() };
    const open = vi.spyOn(window, "open").mockReturnValue(popup as unknown as Window);
    try {
      renderMenu();
      openMenu();
      fireEvent.click(screen.getByTestId("header-open-session-window"));
      expect(open).toHaveBeenCalledWith(
        "",
        "omnigent-session-conv-1",
        "popup,width=960,height=820",
      );
      expect(popup.location.href).toBe("/c/conv-1?window=session");
      expect(popup.focus).toHaveBeenCalled();
      expect(screen.getByTestId("location")).toHaveTextContent(/^\/c\/conv-1$/);
    } finally {
      open.mockRestore();
    }
  });

  it.each([
    ["its own session", "conv-1", false],
    ["a session it moved to", "conv-9", true],
  ])("inside a pop-out showing %s, offers Open in new window: %s", (_name, popOutFor, offered) => {
    document.documentElement.dataset.sessionWindow = "true";
    document.documentElement.dataset.sessionWindowFor = popOutFor;
    try {
      renderMenu();
      openMenu();
      expect(screen.queryByTestId("header-open-session-window") !== null).toBe(offered);
      expect(screen.getByRole("menuitem", { name: "Rename" })).toBeInTheDocument();
    } finally {
      delete document.documentElement.dataset.sessionWindow;
      delete document.documentElement.dataset.sessionWindowFor;
    }
  });

  it("hides Mark as unread for a muted session", () => {
    renderMenu({
      conversation: { ...CONVERSATION, labels: { ...CONVERSATION.labels, [MUTED_LABEL_KEY]: "1" } },
    });
    openMenu();
    expect(screen.queryByTestId("header-mark-unread-conversation")).toBeNull();
    expect(screen.getByRole("menuitem", { name: "Rename" })).toBeInTheDocument();
  });

  it("opens from the keyboard and focuses the first action", () => {
    renderMenu();
    const trigger = screen.getByRole("button", { name: "Conversation actions" });
    trigger.focus();
    fireEvent.keyDown(trigger, { key: "ArrowDown" });

    expect(screen.getByRole("menuitem", { name: "Add nested agent" })).toHaveFocus();
  });

  it.each([false, "missing"] as const)(
    "hides nested creation without capability %s",
    (capability) => {
      render(menuTree({}, capability));
      openMenu();
      expect(screen.queryByRole("menuitem", { name: "Add nested agent" })).toBeNull();
      expect(screen.getByRole("menu").firstElementChild).toBe(
        screen.getByRole("menuitem", { name: "Open in new window" }),
      );
    },
  );

  it("opens Add nested agent with Ctrl+Alt+A and ignores held, composing, and AltGraph keys", () => {
    renderMenu();
    const addAgentKey = (init: KeyboardEventInit = {}) =>
      new KeyboardEvent("keydown", {
        bubbles: true,
        cancelable: true,
        code: "KeyA",
        ctrlKey: true,
        altKey: true,
        ...init,
      });

    fireEvent(window, addAgentKey({ repeat: true }));
    fireEvent(window, addAgentKey({ isComposing: true }));
    const altGraph = addAgentKey();
    vi.spyOn(altGraph, "getModifierState").mockImplementation((key) => key === "AltGraph");
    fireEvent(window, altGraph);
    expect(screen.getByTestId("location")).toHaveTextContent("/c/conv-1");

    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Rename" }));
    screen.getByRole("dialog").querySelector("input")!.focus();
    fireEvent(window, addAgentKey());
    expect(screen.getByTestId("location")).toHaveTextContent("/c/conv-1");
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));

    const accepted = addAgentKey();
    fireEvent(window, accepted);
    expect(accepted.defaultPrevented).toBe(true);
    expect(screen.getByTestId("location")).toHaveTextContent("/?sibling=conv-1");
  });

  it.each([false, true])("hides pin actions on nested sessions (legacy pin: %s)", (legacyPin) => {
    renderMenu({
      conversation: {
        ...CONVERSATION,
        labels: legacyPin ? { [PINNED_LABEL_KEY]: "1" } : {},
        family: { id: "family", representative_id: "parent", pinned: false },
      },
    });
    openMenu();
    expect(screen.queryByTestId("header-pin-conversation")).toBeNull();
  });

  it("runs pin and mark-unread actions for the active session", () => {
    renderMenu();

    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Pin" }));
    expect(mocks.togglePinned).toHaveBeenCalledWith({ id: "conv-1", pinned: true });

    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Mark as unread" }));
    expect(mocks.markUnread).toHaveBeenCalledWith("conv-1", 1_700_000_100);
  });

  it("unpins with an Undo that re-pins at the previous pin value", async () => {
    renderMenu({
      conversation: { ...CONVERSATION, labels: { [PINNED_LABEL_KEY]: "1700000000123" } },
    });

    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Unpin" }));
    expect(mocks.togglePinnedAsync).toHaveBeenCalledWith({ id: "conv-1", pinned: false });
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "Unpinned session",
        expect.objectContaining({ description: "Quarterly planning" }),
      ),
    );

    const action = vi.mocked(toast).mock.calls.at(-1)?.[1]?.action as unknown as {
      onClick: () => void;
    };
    action.onClick();
    expect(mocks.togglePinnedAsync).toHaveBeenLastCalledWith({
      id: "conv-1",
      pinned: true,
      pinnedAt: 1700000000123,
    });
  });

  it("downloads the transcript as <session-id>.jsonl from Export", async () => {
    const jsonl = '{"record_type":"session_meta","id":"conv-1"}\n';
    mocks.exportTranscript.mockResolvedValueOnce(jsonl);
    renderMenu();
    openMenu();

    fireEvent.click(screen.getByRole("menuitem", { name: "Export" }));

    await waitFor(() => expect(mocks.triggerDownload).toHaveBeenCalledTimes(1));
    expect(mocks.exportTranscript).toHaveBeenCalledWith("conv-1");
    const [blob, filename] = mocks.triggerDownload.mock.calls[0]! as [Blob, string];
    expect(filename).toBe("conv-1.jsonl");
    expect(await blob.text()).toBe(jsonl);
    expect(mocks.toastError).not.toHaveBeenCalled();
  });

  it("surfaces an export failure as a toast and downloads nothing", async () => {
    mocks.exportTranscript.mockRejectedValueOnce(new Error("boom"));
    renderMenu();
    openMenu();

    fireEvent.click(screen.getByRole("menuitem", { name: "Export" }));

    await waitFor(() => expect(mocks.toastError).toHaveBeenCalledWith("Export failed"));
    expect(mocks.triggerDownload).not.toHaveBeenCalled();
  });

  it("opens a full-history fork from the session menu", () => {
    renderMenu();

    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Fork" }));

    expect(mocks.fork).toHaveBeenCalledOnce();
  });

  it("renames from the mobile Rename dialog", () => {
    // Rename is mobile-only in this menu now — desktop renames by clicking the
    // breadcrumb title (HeaderTitle).
    mocks.isMobile = true;
    renderMenu();

    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Rename" }));
    const input = screen.getByRole("textbox", { name: "Session name" });
    expect(input).toHaveAttribute("maxLength", String(USER_SESSION_TITLE_MAX_CHARS));
    fireEvent.change(input, { target: { value: "Roadmap planning" } });
    fireEvent.click(screen.getByRole("button", { name: "Rename" }));
    expect(mocks.rename).toHaveBeenCalledWith({ id: "conv-1", title: "Roadmap planning" });
  });

  it("runs archive and delete actions for the active session", () => {
    const view = renderMenu();

    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Archive" }));
    // A worktree session asks whether to delete the worktree first.
    expect(mocks.archive).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Yes, delete worktree" }));
    // The optimistic overlay lives in the hook, and the Undo toast fires
    // synchronously (navigating away unmounts this menu, so a mutate onSuccess
    // callback wouldn't fire).
    expect(mocks.archive).toHaveBeenCalledWith({
      id: "conv-1",
      archived: true,
      deleteWorktree: true,
    });

    view.unmount();
    renderMenu();
    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Delete" }));
    fireEvent.click(screen.getByTestId("header-delete-branch-checkbox"));
    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    expect(mocks.deleteConversation).toHaveBeenCalledWith({
      id: "conv-1",
      deleteBranch: true,
    });
  });

  describe("in ⌘K", () => {
    const sessionCommands = () =>
      Object.values(usePaletteCommandsStore.getState().groups).filter(
        (group) => group.heading === "Session",
      );
    const runCommand = (label: string) => {
      const command = sessionCommands()[0]?.commands.find((row) => row.label === label);
      if (!command) throw new Error(`No ⌘K command "${label}"`);
      act(() => command.run());
    };

    it("offers the menu's actions for the session shown and withdraws them on unmount", () => {
      const view = renderMenu();
      expect(sessionCommands()).toHaveLength(1);
      expect(sessionCommands()[0].commands.map((command) => command.id)).toEqual([
        "open-session:conv-1:add-nested-agent",
        "open-session:conv-1:pin",
        "open-session:conv-1:share",
        "open-session:conv-1:fork",
        "open-session:conv-1:export",
        "open-session:conv-1:rename",
        "open-session:conv-1:mark-unread",
        "open-session:conv-1:archive",
        "open-session:conv-1:delete",
      ]);
      view.unmount();
      expect(sessionCommands()).toEqual([]);
    });

    it("runs the menu's own handlers", () => {
      renderMenu();
      runCommand("Pin session");
      expect(mocks.togglePinned).toHaveBeenCalledWith({ id: "conv-1", pinned: true });
      runCommand("Fork session");
      expect(mocks.fork).toHaveBeenCalledTimes(1);
      runCommand("Rename session");
      fireEvent.change(screen.getByRole("textbox", { name: "Session name" }), {
        target: { value: "Roadmap planning" },
      });
      fireEvent.click(screen.getByRole("button", { name: "Rename" }));
      expect(mocks.rename).toHaveBeenCalledWith({ id: "conv-1", title: "Roadmap planning" });
      runCommand("Delete session");
      expect(screen.getByRole("dialog", { name: "Delete session?" })).toBeVisible();
    });

    describe("Archive session", () => {
      afterEach(() => {
        resetArchiveNavigationForTests();
        useRecentSessionSwitchStore.setState({ history: [], readLiveSessionIds: null });
      });

      it("opens the session visited before it once the recent sessions are live", () => {
        // As quick_pick_palette's recent-session host records them.
        useRecentSessionSwitchStore.setState({
          history: ["conv-1", "conv-0"],
          readLiveSessionIds: () => new Set(["conv-0", "conv-1"]),
          sessionsKnown: true,
          sessionsFailed: false,
        });
        renderMenu();
        runCommand("Archive session");
        fireEvent.click(screen.getByRole("button", { name: "No, archive only" }));
        expect(mocks.archive).toHaveBeenCalledWith(
          expect.objectContaining({ id: "conv-1", archived: true }),
        );
        expect(screen.getByTestId("location")).toHaveTextContent("/c/conv-0");
      });

      it("goes home without them, as before", () => {
        renderMenu();
        runCommand("Archive session");
        fireEvent.click(screen.getByRole("button", { name: "No, archive only" }));
        expect(mocks.archive).toHaveBeenCalledWith(
          expect.objectContaining({ id: "conv-1", archived: true }),
        );
        expect(screen.getByTestId("location").textContent).toBe("/");
      });
    });

    it("drops a row built for the previous session once another is shown", () => {
      const view = renderMenu();
      const stalePin = sessionCommands()[0].commands.find((row) => row.label === "Pin session");
      view.rerender(menuTree({ conversation: SECOND_CONVERSATION }));
      expect(sessionCommands()[0].commands[0].id).toMatch(/^open-session:conv-2:/);
      act(() => stalePin?.run());
      expect(mocks.togglePinned).not.toHaveBeenCalled();
    });

    it("doesn't run a held row once its action can't run, as when sharing turns off", () => {
      const onShare = vi.fn();
      const view = renderMenu({ onShare });
      const share = sessionCommands()[0].commands.find((row) => row.label === "Share session");
      view.rerender(menuTree({ onShare, shareDisabled: true, shareDisabledReason: "Off." }));
      act(() => share?.run());
      expect(onShare).not.toHaveBeenCalled();
    });

    it("keeps Share listed with its reason when sharing is off", () => {
      renderMenu({ shareDisabled: true, shareDisabledReason: "Sharing is turned off." });
      const share = sessionCommands()[0].commands.find((row) => row.label === "Share session");
      expect(share?.availability).toEqual({ available: false, reason: "Sharing is turned off." });
    });
  });

  it("asks before archiving a running session, and Cancel keeps it open", () => {
    renderMenu({ conversation: { ...CONVERSATION, status: "running" } });

    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Archive" }));
    expect(screen.getByRole("dialog", { name: "Archive running session?" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));

    expect(screen.queryByRole("dialog")).toBeNull();
    expect(mocks.archive).not.toHaveBeenCalled();
    expect(screen.getByTestId("location")).toHaveTextContent("/c/conv-1");
  });

  it("offers Unarchive on an archived session and unarchives in place", () => {
    // An archived session reopened by URL must not be re-offered the action
    // that was already taken; the item flips like the sidebar row's menu.
    renderMenu({ conversation: { ...CONVERSATION, archived: true } });

    openMenu();
    expect(screen.queryByRole("menuitem", { name: "Archive" })).toBeNull();
    expect(screen.queryByRole("menuitem", { name: "Add nested agent" })).toBeNull();
    const item = screen.getByRole("menuitem", { name: "Unarchive" });
    expect(item.querySelector("svg")).toHaveClass("lucide-archive-restore");

    fireEvent.click(item);
    // Just the flag flip: unarchiving keeps the user on the session, so no
    // redirect home and no Undo toast.
    expect(mocks.archive).toHaveBeenCalledWith({ id: "conv-1", archived: false });
  });

  it("labels project actions for filed and unfiled sessions", () => {
    // Move to project is mobile-only in this menu now (desktop moved it to the
    // breadcrumb folder tag).
    mocks.isMobile = true;
    const view = renderMenu();
    openMenu();
    expect(screen.getByTestId("header-move-to-project")).toHaveTextContent("Add to project");

    view.unmount();
    renderMenu({ currentProject: "Payments" });
    openMenu();
    expect(screen.getByTestId("header-move-to-project")).toHaveTextContent("Move session");
  });

  it("uses the in-place project picker on mobile and moves to the selected project", () => {
    mocks.isMobile = true;
    renderMenu();
    openMenu();

    const projectAction = screen.getByTestId("header-move-to-project");
    expect(projectAction).not.toHaveAttribute("aria-haspopup", "menu");
    fireEvent.click(projectAction);

    expect(screen.getByTestId("header-project-picker-back")).toBeInTheDocument();
    expect(screen.queryByTestId("header-rename-conversation")).toBeNull();
    expect(screen.getByRole("textbox", { name: "Search or create project" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("menuitem", { name: "Sprint 42" }));
    expect(mocks.moveToProject).toHaveBeenCalledWith({ id: "conv-1", project: "Sprint 42" });
  });

  it("opens the project picker as a submenu flyout on desktop and moves the session", async () => {
    // Desktop has room for a side flyout, so Move session is a submenu trigger
    // (not the in-place body swap the mobile menu uses).
    renderMenu();
    openMenu();

    const projectAction = screen.getByTestId("header-move-to-project");
    expect(projectAction).toHaveAttribute("aria-haspopup", "menu");
    // No in-place "Back" affordance — the flyout keeps the parent items visible.
    expect(screen.queryByTestId("header-project-picker-back")).toBeNull();

    fireEvent.click(projectAction);
    expect(
      await screen.findByRole("textbox", { name: "Search or create project" }),
    ).toBeInTheDocument();
    fireEvent.click(await screen.findByRole("menuitem", { name: "Sprint 42" }));
    expect(mocks.moveToProject).toHaveBeenCalledWith({ id: "conv-1", project: "Sprint 42" });
  });

  it("orders decorative project icons and a folder fallback before their names", () => {
    mocks.isMobile = true;
    mocks.projects = [
      { id: "project-1", name: "Sprint 42", icon: "🚀" },
      { id: null, name: "Legacy project" },
    ];
    renderMenu({ currentProject: "Sprint 42" });
    openMenu();
    fireEvent.click(screen.getByTestId("header-move-to-project"));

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

  it("uses project names and the Remove label for the mobile picker typeahead", async () => {
    mocks.isMobile = true;
    mocks.projects = [
      { id: null, name: "Alpha" },
      { id: "project-1", name: "Sprint 42", icon: "🚀" },
    ];
    const view = renderMenu({ currentProject: "Sprint 42" });
    openMenu();
    fireEvent.click(screen.getByTestId("header-move-to-project"));

    const alphaRow = await screen.findByRole("menuitem", { name: "Alpha" });
    const sprintRow = screen.getByRole("menuitem", { name: "Sprint 42" });
    expect(alphaRow.firstElementChild?.tagName.toLowerCase()).toBe("svg");
    expect(alphaRow.firstElementChild).toHaveAttribute("aria-hidden", "true");
    expect(alphaRow.firstElementChild?.nextElementSibling).toHaveTextContent("Alpha");
    expect(sprintRow.firstElementChild).toHaveAttribute("data-testid", "project-icon");
    expect(sprintRow.firstElementChild?.nextElementSibling).toHaveTextContent("Sprint 42");
    alphaRow.focus();
    fireEvent.keyDown(alphaRow, { key: "s" });
    await waitFor(() => expect(sprintRow).toHaveFocus());

    // A fresh mount resets the typeahead buffer so "r" matches the Remove row
    // instead of extending the previous "s" search.
    view.unmount();
    renderMenu({ currentProject: "Sprint 42" });
    openMenu();
    fireEvent.click(screen.getByTestId("header-move-to-project"));

    const freshAlphaRow = await screen.findByRole("menuitem", { name: "Alpha" });
    const removeItem = screen.getByRole("menuitem", { name: "Remove from Sprint 42" });
    freshAlphaRow.focus();
    fireEvent.keyDown(freshAlphaRow, { key: "r" });
    await waitFor(() => expect(removeItem).toHaveFocus());
  });

  it("closes and resets Rename when the conversation id changes", async () => {
    // Rename item is mobile-only now.
    mocks.isMobile = true;
    const view = renderMenu();
    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Rename" }));
    fireEvent.change(screen.getByRole("textbox", { name: "Session name" }), {
      target: { value: "Stale session A title" },
    });

    view.rerender(menuTree({ conversation: SECOND_CONVERSATION }));

    await waitFor(() => {
      expect(screen.queryByRole("heading", { name: "Rename session" })).toBeNull();
    });
    expect(mocks.rename).not.toHaveBeenCalled();

    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Rename" }));
    const input = screen.getByRole("textbox", { name: "Session name" });
    expect(input).toHaveValue("Release planning");
    fireEvent.change(input, { target: { value: "Release launch" } });
    fireEvent.click(screen.getByRole("button", { name: "Rename" }));
    expect(mocks.rename).toHaveBeenCalledWith({ id: "conv-2", title: "Release launch" });
  });

  it("closes Delete and clears branch selection when the conversation id changes", async () => {
    const view = renderMenu();
    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Delete" }));
    fireEvent.click(screen.getByTestId("header-delete-branch-checkbox"));

    view.rerender(menuTree({ conversation: SECOND_CONVERSATION }));

    await waitFor(() => {
      expect(screen.queryByRole("heading", { name: "Delete session?" })).toBeNull();
    });
    expect(mocks.deleteConversation).not.toHaveBeenCalled();

    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Delete" }));
    expect(screen.getByTestId("header-delete-branch-checkbox")).not.toBeChecked();
    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    expect(mocks.deleteConversation).toHaveBeenCalledWith({
      id: "conv-2",
      deleteBranch: false,
    });
  });

  it("heads the mobile menu with the session title and drops it in the picker", () => {
    // The mobile chat header shows no title of its own (the native shells hide
    // the breadcrumb), so the menu itself has to name the session.
    mocks.isMobile = true;
    renderMenu({ workingDirectory: "/Users/ajay/projects/omni" });
    openMenu();
    const label = screen.getByText("Quarterly planning");
    expect(label.closest('[data-slot="dropdown-menu-label"]')).toBeInTheDocument();
    const directory = screen.getByLabelText("Working directory: /Users/ajay/projects/omni");
    expect(directory).toHaveTextContent("omni");
    expect(directory.querySelector("svg")).toHaveClass("lucide-folder");
    expect(directory.closest('[data-slot="dropdown-menu-label"]')).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("header-move-to-project"));
    expect(screen.queryByText("Quarterly planning")).toBeNull();
    expect(screen.queryByText("omni")).toBeNull();
  });

  it("omits the title header on desktop, where the breadcrumb already shows it", () => {
    renderMenu({ workingDirectory: "/Users/ajay/projects/omni" });
    openMenu();

    expect(screen.queryByText("Quarterly planning")).toBeNull();
    expect(screen.queryByText("omni")).toBeNull();
  });

  it("sizes the trigger and rows for touch on mobile only", () => {
    const view = renderMenu();
    const desktopTrigger = screen.getByRole("button", { name: "Conversation actions" });
    expect(desktopTrigger.querySelector("svg")).toHaveClass("size-3.5");
    expect(desktopTrigger.querySelector(".glass-surface")).toBeNull();
    openMenu();
    expect(screen.getByRole("menuitem", { name: "Pin" })).not.toHaveClass("py-2");

    view.unmount();
    mocks.isMobile = true;
    renderMenu();
    const mobileTrigger = screen.getByRole("button", { name: "Conversation actions" });
    // 44px tap-target floor on phones, matching the sibling header controls.
    expect(mobileTrigger).toHaveClass("max-md:size-11");
    expect(mobileTrigger.querySelector("svg")).toHaveClass("size-5");
    expect(mobileTrigger.querySelector(".glass-surface")).not.toBeNull();
    openMenu();
    expect(screen.getByRole("menuitem", { name: "Pin" })).toHaveClass("gap-2.5", "px-2.5", "py-2");
  });

  it("keeps every session action reachable on mobile", () => {
    // Regression guard for the native mobile shells, where this menu is the
    // only entry point to the session operations.
    mocks.isMobile = true;
    renderMenu();
    openMenu();

    expect(screen.getAllByRole("menuitem").map((item) => item.textContent?.trim())).toEqual([
      "Add nested agent",
      "Pin",
      "Share",
      "Fork",
      "Export",
      "Rename",
      "Mark as unread",
      "Add to project",
      "Archive",
      "Delete",
    ]);
  });

  it("slots workspace entries between the session actions and the destructive block", () => {
    // On mobile these are the rail drawers folded into this same menu; Archive
    // and Delete must stay last so a mis-tap doesn't land on them.
    mocks.isMobile = true;
    renderMenu({
      viewItems: <DropdownMenuItem>Terminal</DropdownMenuItem>,
      workspaceItems: <DropdownMenuItem data-testid="rail-files">Files</DropdownMenuItem>,
    });
    openMenu();

    expect(screen.getAllByRole("menuitem").map((item) => item.textContent?.trim())).toEqual([
      "Add nested agent",
      "Terminal",
      "Pin",
      "Share",
      "Fork",
      "Export",
      "Rename",
      "Mark as unread",
      "Add to project",
      "Files",
      "Archive",
      "Delete",
    ]);
  });

  it("renders no workspace section when there are no entries", () => {
    const view = renderMenu();
    openMenu();
    const baseSeparators = screen.getAllByRole("separator").length;

    view.unmount();
    renderMenu({
      workspaceItems: <DropdownMenuItem data-testid="rail-files">Files</DropdownMenuItem>,
    });
    openMenu();
    // The entries bring exactly one separator of their own.
    expect(screen.getAllByRole("separator")).toHaveLength(baseSeparators + 1);
  });

  it("keeps the page touchable while the mobile menu is open (non-modal)", () => {
    // Modal mode sets pointer-events:none on <body>, leaving the menu as the
    // only touch target; browser touch-target adjustment then snaps outside
    // taps onto the menu, so on a phone it can never be dismissed. Mobile must
    // run non-modal so an outside tap lands on real content and closes it.
    mocks.isMobile = true;
    renderMenu();
    openMenu();

    expect(screen.getByRole("menu")).toBeInTheDocument();
    expect(document.body.style.pointerEvents).not.toBe("none");
  });

  it("stays modal on desktop, where outside clicks are precise", () => {
    renderMenu();
    openMenu();

    expect(screen.getByRole("menu")).toBeInTheDocument();
    expect(document.body.style.pointerEvents).toBe("none");
  });

  it("keeps the trigger circular and the mobile session menu solid", () => {
    mocks.isMobile = true;
    renderMenu();
    const trigger = screen.getByRole("button", { name: "Conversation actions" });
    expect(trigger).toHaveClass("rounded-full");

    openMenu();
    const menu = screen.getByRole("menu");
    expect(menu).toHaveClass("max-md:bg-[var(--card-solid)]!", "max-md:backdrop-filter-none!");
    expect(menu).not.toHaveClass("mobile-menu-glass");
    expect(menu.parentElement?.querySelector(".mobile-menu-glass-layer")).toBeNull();
  });

  it("keeps emitting the mobile Share / Agent info analytics ids", () => {
    // These two actions moved here from the header's legacy Share · Agent info
    // menu, which reported them under these ids. An owner-managed session no
    // longer renders that menu, so this path has to carry the series forward.
    const analytics = vi.fn();
    setOmnigentHostConfig({ analytics });
    mocks.isMobile = true;
    const onShare = vi.fn();
    const onAgentInfo = vi.fn();
    renderMenu({ onShare, hasAgentInfo: true, onAgentInfo });

    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Share" }));
    expect(analytics).toHaveBeenCalledWith({
      type: "click",
      componentId: "chat.header.mobile_share",
      componentKind: "button",
    });
    expect(onShare).toHaveBeenCalledOnce();

    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Agent info" }));
    expect(analytics).toHaveBeenCalledWith({
      type: "click",
      componentId: "chat.header.mobile_agent_info",
      componentKind: "button",
    });
    expect(onAgentInfo).toHaveBeenCalledOnce();
  });

  it("reports nothing for the desktop kebab, a different surface", () => {
    const analytics = vi.fn();
    setOmnigentHostConfig({ analytics });
    renderMenu({ onShare: () => {} });

    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Share" }));
    expect(analytics).not.toHaveBeenCalled();
  });

  it("emits nothing when a disabled Share is selected", () => {
    const analytics = vi.fn();
    setOmnigentHostConfig({ analytics });
    mocks.isMobile = true;
    const onShare = vi.fn();
    renderMenu({ onShare, shareDisabled: true });

    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Share" }));
    expect(analytics).not.toHaveBeenCalled();
    expect(onShare).not.toHaveBeenCalled();
  });

  it("reflects pinned state and preserves the disabled share reason", () => {
    renderMenu({
      conversation: {
        ...CONVERSATION,
        labels: { "omnigent.pinned": "1700000000000" },
      },
      shareDisabled: true,
      shareDisabledReason: "Sharing is unavailable from a local server.",
    });
    openMenu();

    expect(screen.getByRole("menuitem", { name: "Unpin" })).toBeInTheDocument();
    const share = screen.getByRole("menuitem", { name: "Share" });
    expect(share).toHaveAttribute("data-disabled");
    expect(share).toHaveAttribute("title", "Sharing is unavailable from a local server.");
  });
});

describe("HeaderConversationMenu desktop menu commands", () => {
  type CommandListener = (event: { command: string; browserViewId: string | null }) => void;
  let sendCommand: CommandListener = () => {};
  const setDesktopCommandState = vi.fn();

  beforeEach(() => {
    Object.assign(window, {
      omnigentDesktop: {
        kind: "electron",
        onDesktopCommand: (callback: CommandListener) => {
          sendCommand = callback;
          return () => {};
        },
        setDesktopCommandState,
      },
    });
  });

  afterEach(() => {
    resetDesktopCommandsForTests();
    Reflect.deleteProperty(window, "omnigentDesktop");
  });

  it("pins the shown session from Session → Pin and reports its pinned state", async () => {
    const view = renderMenu();
    sendCommand({ command: "toggle-pin-session", browserViewId: null });
    expect(mocks.togglePinned).toHaveBeenCalledWith({ id: "conv-1", pinned: true });
    await waitFor(() =>
      expect(setDesktopCommandState).toHaveBeenLastCalledWith(
        expect.objectContaining({ sessionPinned: false, sessionArchived: false }),
      ),
    );

    view.rerender(
      menuTree({ conversation: { ...CONVERSATION, labels: { [PINNED_LABEL_KEY]: "1" } } }),
    );
    await waitFor(() =>
      expect(setDesktopCommandState).toHaveBeenLastCalledWith(
        expect.objectContaining({
          commands: ["archive-session", "fork-session", "toggle-pin-session"],
          sessionPinned: true,
        }),
      ),
    );
    view.rerender(
      menuTree({
        conversation: {
          ...CONVERSATION,
          labels: { [PINNED_LABEL_KEY]: "1" },
          family: { id: "family", representative_id: "parent", pinned: true },
        },
      }),
    );
    await waitFor(() =>
      expect(setDesktopCommandState).toHaveBeenLastCalledWith(
        expect.objectContaining({ commands: ["archive-session", "fork-session"] }),
      ),
    );
    mocks.togglePinned.mockClear();
    act(() => sendCommand({ command: "toggle-pin-session", browserViewId: null }));
    expect(mocks.togglePinned).not.toHaveBeenCalled();
  });

  it("leaves Session → Pin and Archive disabled for a Factory role's current session", async () => {
    mocks.factoryAvailable = true;
    const labels = { "omnigent.project_identity_id": "reviewer-role" };
    renderMenu({ conversation: { ...CONVERSATION, project_id: "project-1", labels } });
    await waitFor(() =>
      expect(setDesktopCommandState).toHaveBeenLastCalledWith(
        expect.objectContaining({ commands: ["fork-session"] }),
      ),
    );
    act(() => sendCommand({ command: "toggle-pin-session", browserViewId: null }));
    act(() => sendCommand({ command: "archive-session", browserViewId: null }));
    expect(mocks.togglePinned).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: "No, archive only" })).not.toBeInTheDocument();
    expect(mocks.archive).not.toHaveBeenCalled();
    expect(mocks.toastError).not.toHaveBeenCalled();
  });

  it("disables Session → Pin while a pin write is pending", async () => {
    const queryClient = new QueryClient();
    renderMenu({}, queryClient);
    const reportsPin = (reported: boolean) =>
      waitFor(() =>
        expect(setDesktopCommandState).toHaveBeenLastCalledWith(
          expect.objectContaining({
            commands: [
              "archive-session",
              "fork-session",
              ...(reported ? ["toggle-pin-session"] : []),
            ],
          }),
        ),
      );
    await reportsPin(true);

    let finishWrite = () => {};
    const write = queryClient.getMutationCache().build(queryClient, {
      mutationKey: PIN_WRITE_MUTATION_KEY,
      mutationFn: () =>
        new Promise<void>((resolve) => {
          finishWrite = resolve;
        }),
    });
    act(() => void write.execute(undefined));
    await reportsPin(false);

    await act(async () => finishWrite());
    await reportsPin(true);
  });

  it.each([
    { status: "idle", worktreeChoice: "Yes, delete worktree", deleteWorktree: true },
    { status: "running", worktreeChoice: "No, archive only", deleteWorktree: false },
  ] as const)(
    "archives a $status session through the menu item's prompts from Session → Archive",
    ({ status, worktreeChoice, deleteWorktree }) => {
      renderMenu({ conversation: { ...CONVERSATION, status } });
      act(() => sendCommand({ command: "archive-session", browserViewId: null }));
      if (status === "running") fireEvent.click(screen.getByRole("button", { name: "Archive" }));
      else expect(screen.queryByTestId("archive-running-dialog")).toBeNull();
      expect(mocks.archive).not.toHaveBeenCalled();
      fireEvent.click(screen.getByRole("button", { name: worktreeChoice }));
      expect(mocks.archive).toHaveBeenCalledWith({ id: "conv-1", archived: true, deleteWorktree });
    },
  );

  it("shows the desktop chords on Pin, Archive and Fork", () => {
    renderMenu();
    openMenu();
    const keycaps = (item: HTMLElement) =>
      Array.from(item.querySelectorAll("kbd"), (key) => key.textContent);
    expect(keycaps(screen.getByRole("menuitem", { name: "Pin" }))).toEqual(["Ctrl", "Alt", "P"]);
    expect(keycaps(screen.getByRole("menuitem", { name: "Archive" }))).toEqual(["Ctrl", "⇧", "A"]);
    expect(keycaps(screen.getByRole("menuitem", { name: "Fork" }))).toEqual(["Ctrl", "Alt", "F"]);
  });

  it("opens the fork dialog from Session → Fork Session", () => {
    const onFork = vi.fn();
    renderMenu({ onFork });
    act(() => sendCommand({ command: "fork-session", browserViewId: null }));
    expect(onFork).toHaveBeenCalledTimes(1);
  });
});

describe("automations started from this session", () => {
  const AGENT_SESSION: Conversation = { ...CONVERSATION, agent_id: "ag_1", git_branch: null };

  function renderWithInfo(info: Partial<ServerInfo>, conversation = AGENT_SESSION) {
    return render(
      <QueryClientProvider client={new QueryClient()}>
        <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, ...info }}>
          <MemoryRouter initialEntries={[`/c/${conversation.id}`]}>
            <HeaderConversationMenu
              conversation={conversation}
              currentProject={null}
              canShare
              canFork
              onShare={() => {}}
              onFork={mocks.fork}
            />
          </MemoryRouter>
        </CapabilitiesProvider>
      </QueryClientProvider>,
    );
  }

  it("offers Create automation below Mark as unread and opens the dialog for the session", () => {
    renderWithInfo({ automations_enabled: true, scheduled_task_source_sessions: true });
    openMenu();

    const items = screen.getAllByRole("menuitem");
    const readState = items.indexOf(screen.getByTestId("header-mark-unread-conversation"));
    expect(items[readState + 1]).toBe(screen.getByTestId("header-create-automation"));
    expect(items[readState + 1]).toHaveTextContent(/^Create automation$/);

    fireEvent.click(screen.getByTestId("header-create-automation"));
    expect(screen.getByTestId("create-automation-dialog")).toHaveAttribute(
      "data-conversation-id",
      "conv-1",
    );
  });

  it("leaves it out when automations are off", () => {
    renderWithInfo({ automations_enabled: false, scheduled_task_source_sessions: true });
    openMenu();

    expect(screen.getByTestId("header-fork-conversation")).toBeInTheDocument();
    expect(screen.queryByTestId("header-create-automation")).toBeNull();
  });

  it("deletes the automation that runs from a session before the session", async () => {
    renderWithInfo({}, { ...AGENT_SESSION, labels: { "omnigent.scheduled_task_source": "st_1" } });
    openMenu();
    fireEvent.click(screen.getByRole("menuitem", { name: "Delete" }));

    await waitFor(() =>
      expect(screen.getByTestId("automation-source-delete-notice")).toHaveTextContent(
        "Deleting it also deletes the automation “Weekly rubric”.",
      ),
    );
    fireEvent.click(screen.getByRole("button", { name: "Delete both" }));

    await waitFor(() =>
      expect(mocks.deleteConversation).toHaveBeenCalledWith({ id: "conv-1", deleteBranch: false }),
    );
    expect(deleteScheduledTask).toHaveBeenCalledWith("st_1");
    expect(vi.mocked(deleteScheduledTask).mock.invocationCallOrder[0]).toBeLessThan(
      mocks.deleteConversation.mock.invocationCallOrder[0],
    );
  });
});
