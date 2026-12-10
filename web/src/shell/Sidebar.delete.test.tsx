import { conversationPage } from "@/test/sidebarMockHelpers";
import { renderSidebar, setSidebarWidth } from "@/test/sidebarTestHelpers";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/hooks/useScopeCache", () => import("@/test/mockScopeCache"));
import { SidebarDataProvider } from "@/hooks/useSidebarData";
// Tests for the optimistic delete-session flow in the sidebar. The
// contract: clicking "Delete" in the confirm dialog fires the mutation,
// closes the dialog, and leaves the row alone — the mutation itself
// splices the row out of the cached lists on the next frame (see
// `useStopAndDeleteConversation`), so the sidebar never shows an
// in-flight status row for a delete the way it does for an archive.
// See ConversationRow.confirmDelete in Sidebar.tsx.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { TooltipProvider } from "@/components/ui/tooltip";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { SCHEDULED_TASKS_KEY } from "@/hooks/useScheduledTasks";

// Controllable delete mutation, declared via vi.hoisted so the vi.mock
// factory (hoisted above imports) can reference it. Tests flip
// isPending/isError/variables between renders to drive the row's state.
const mocks = vi.hoisted(() => ({
  del: {
    mutate: vi.fn(),
    reset: vi.fn(),
    isPending: false,
    isError: false,
    variables: undefined as { id: string; deleteBranch?: boolean } | undefined,
  },
}));

vi.mock("@/hooks/useConversations", async () => {
  const { conversationHooksMock } = await import("@/test/sidebarMockHelpers");
  return { ...conversationHooksMock(), useStopAndDeleteConversation: () => mocks.del };
});

// Heavy sibling widgets in the sidebar pull their own hooks/providers;
// stub them so this test stays scoped to the conversation row.
vi.mock("@/components/PermissionsModal", () => ({ PermissionsModal: () => null }));

// A session an automation runs from: its delete looks up and deletes the automation.
vi.mock("@/lib/scheduledTasksApi", async (importOriginal) => ({
  ...(await importOriginal<typeof ScheduledTasksApiModule>()),
  getScheduledTask: vi.fn(),
  deleteScheduledTask: vi.fn(),
}));
import type * as ScheduledTasksApiModule from "@/lib/scheduledTasksApi";
import {
  deleteScheduledTask,
  getScheduledTask,
  ScheduledTaskApiError,
  type ScheduledTask,
} from "@/lib/scheduledTasksApi";

import { type Conversation, useConversations } from "@/hooks/useConversations";
import { useRecentSessionSwitchStore } from "@/hooks/useRecentSessionSwitch";
import { Sidebar } from "./Sidebar";
import { resetArchiveNavigationForTests } from "./sessionCommands/archiveNavigation";

const useConvMock = vi.mocked(useConversations);

const CONV: Conversation = {
  id: "conv_1",
  object: "conversation",
  title: "My Session",
  created_at: 1_700_000_000,
  updated_at: 1_700_000_000,
  labels: {},
  permission_level: null, // owner → Delete enabled
  status: "idle",
  git_branch: "feat/login",
};

function mockConversations(conversations: Conversation[]) {
  const result = conversationPage(conversations);
  useConvMock.mockImplementation(() => result);
}

/** Open the row's action dropdown and click the "Delete" menu item. */
function openDeleteDialog() {
  // Radix DropdownMenu opens on pointerdown, not click.
  fireEvent.pointerDown(screen.getByTestId("conversation-actions"), { button: 0 });
  fireEvent.click(screen.getByTestId("delete-conversation"));
}

beforeEach(() => {
  setSidebarWidth(400);
  mocks.del.mutate.mockReset();
  mocks.del.reset.mockReset();
  mocks.del.isPending = false;
  mocks.del.isError = false;
  mocks.del.variables = undefined;
  mockConversations([CONV]);
});

afterEach(() => {
  cleanup();
});

describe("optimistic delete session flow", () => {
  it("closes the confirm dialog immediately on Delete without awaiting the mutation", () => {
    renderSidebar();
    openDeleteDialog();

    const dialog = screen.getByRole("dialog");
    // Confirm the delete dialog is the one open (vs. some other surface).
    expect(within(dialog).getByText("Delete session?")).toBeInTheDocument();

    fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));

    // The mutation fired with the row's id and the (unchecked) branch flag.
    // No mutate-level callbacks: the row is spliced out of the cached lists
    // optimistically, which unmounts this component — callbacks on an
    // unmounted observer never fire, so everything lives in the hook or runs
    // synchronously at click time.
    expect(mocks.del.mutate).toHaveBeenCalledTimes(1);
    expect(mocks.del.mutate).toHaveBeenCalledWith({ id: "conv_1", deleteBranch: false });

    // The dialog is gone even though the mutate stub never resolved. If
    // confirmDelete awaited the server before closing (the old blocking
    // behavior), the dialog would still be open here.
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("shows no in-flight status row — the row is removed optimistically instead", () => {
    // The real hook drops the row from the cached list in onMutate, so by
    // the time a delete is pending the row is already gone from the sidebar.
    // A "Deleting…" placeholder would therefore only ever appear when the
    // splice hadn't happened — and would reintroduce the round-trip-long
    // wait that made delete feel slower than archive.
    mocks.del.isPending = true;
    renderSidebar();

    expect(screen.queryByTestId("conversation-deleting")).not.toBeInTheDocument();
    expect(screen.queryByText("Deleting…")).not.toBeInTheDocument();
    // With this mocked hook the cache is never spliced, so the row stays —
    // and it stays fully interactive rather than being swapped for a stub.
    expect(screen.getByRole("link", { name: /My Session/ })).toBeInTheDocument();
  });

  it("keeps the row interactive when a delete fails (no error row)", () => {
    // A failed delete restores the row and reports via a toast (fired by the
    // hook). The row itself must come back as an ordinary, usable row — the
    // old inline error/retry state can't survive a row that unmounted when
    // it was spliced out.
    mocks.del.isError = true;
    mocks.del.variables = { id: "conv_1", deleteBranch: true };
    renderSidebar();

    expect(screen.queryByTestId("conversation-delete-failed")).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: /My Session/ })).toBeInTheDocument();
    // No automatic replay: the restored row is the retry affordance.
    expect(mocks.del.mutate).not.toHaveBeenCalled();
  });
});

// --- Branch-name wrapping in the delete dialog ------------------------
//
// A long worktree branch name is a single unbreakable token (no spaces,
// and underscores/hyphens aren't CSS break opportunities). Without an
// explicit break rule + a shrinkable flex column, it overflows the
// rounded "clean up the git worktree" box. These tests lock in the
// classes that fix that: `break-all` on the <code> so the token wraps,
// and `min-w-0` on the text column so the flex item can shrink below
// its content width. Reverting either reintroduces the overflow.

describe("branch-name wrapping in the delete dialog", () => {
  const LONG_BRANCH = "fix_up_down_button_fetching_more_messages";

  it("renders the long branch name with break-all inside a shrinkable column", () => {
    mockConversations([{ ...CONV, git_branch: LONG_BRANCH }]);
    renderSidebar();
    openDeleteDialog();

    const dialog = screen.getByRole("dialog");
    // The <code> element's text is exactly the branch name.
    const code = within(dialog).getByText(LONG_BRANCH);

    // break-all forces the token to wrap at the box edge; without it the
    // unbreakable name spills past the right border (the reported bug).
    expect(code).toHaveClass("break-all");
    // The enclosing text column must be able to shrink below its content
    // width, or the flex item stays at max-content and pushes the <code>
    // out regardless of the break rule.
    expect(code.closest("span")).toHaveClass("min-w-0");
  });

  it("omits the branch-deletion box for a non-worktree conversation", () => {
    // git_branch: null → not a worktree session, so the optional cleanup
    // box (and its checkbox) must not render at all.
    mockConversations([{ ...CONV, git_branch: null }]);
    renderSidebar();
    openDeleteDialog();

    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(screen.queryByTestId("delete-branch-checkbox")).not.toBeInTheDocument();
  });
});

// --- Active-session redirect on delete --------------------------------
//
// The row leaves the sidebar the moment Delete is confirmed, so the
// redirect runs then too: if the user is viewing the session being
// deleted, the chat surface would otherwise sit on an id that's about to
// 404. Deleting any other row must leave them where they are. These tests
// render with a real router (so useParams resolves the active id) and a
// probe that reports the current pathname.

const CONV_OTHER: Conversation = { ...CONV, id: "conv_2", title: "Other Session" };

function LocationProbe() {
  const loc = useLocation();
  return <div data-testid="loc">{loc.pathname}</div>;
}

/** Render the sidebar inside a router started at `path`, with a probe. */
function renderSidebarRouted(path: string) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const tree = (
    <>
      <Sidebar open={true} onClose={vi.fn()} />
      <LocationProbe />
    </>
  );
  const renderTree = () => (
    <QueryClientProvider client={qc}>
      <SidebarDataProvider>
        <TooltipProvider>
          <MemoryRouter initialEntries={[path]}>
            <Routes>
              <Route path="/" element={tree} />
              <Route path="/c/:conversationId" element={tree} />
              <Route path="/tasks/*" element={tree} />
            </Routes>
          </MemoryRouter>
        </TooltipProvider>
      </SidebarDataProvider>
    </QueryClientProvider>
  );
  const view = render(renderTree());
  return { ...view, queryClient: qc, rerenderTree: () => view.rerender(renderTree()) };
}

/** Confirm a Delete from `row`'s kebab menu. */
function fireDeleteFrom(row: HTMLElement) {
  fireEvent.pointerDown(within(row).getByTestId("conversation-actions"), { button: 0 });
  fireEvent.click(screen.getByTestId("delete-conversation"));
  act(() => {
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Delete" }));
  });
}

describe("active-session redirect on delete", () => {
  it("redirects to / when the deleted conversation is the active one", () => {
    mockConversations([CONV, CONV_OTHER]);
    renderSidebarRouted("/c/conv_1");
    expect(screen.getByTestId("loc")).toHaveTextContent("/c/conv_1");

    fireDeleteFrom(screen.getByRole("link", { name: /My Session/ }).closest("li") as HTMLElement);

    // Viewing conv_1 when it was deleted → bounce to / immediately, so the
    // chat surface never sits on an id the server is about to forget. The
    // mutate stub never resolves, proving the redirect doesn't wait on it.
    expect(screen.getByTestId("loc")).toHaveTextContent("/");
  });

  it("does NOT redirect when deleting a row the user isn't viewing", () => {
    mockConversations([CONV, CONV_OTHER]);
    renderSidebarRouted("/c/conv_2");
    expect(screen.getByTestId("loc")).toHaveTextContent("/c/conv_2");

    // Delete the *other* session from the sidebar while viewing conv_2.
    fireDeleteFrom(screen.getByRole("link", { name: /My Session/ }).closest("li") as HTMLElement);

    // conv_2 is untouched, so the user stays in the chat they're reading —
    // a redirect here would yank them out of an unrelated session.
    expect(screen.getByTestId("loc")).toHaveTextContent("/c/conv_2");
  });

  it("does not leave the current session when deleting its previously active neighbor", () => {
    mockConversations([CONV, CONV_OTHER]);
    renderSidebarRouted("/c/conv_1");
    fireEvent.click(screen.getByRole("link", { name: /Other Session/ }));
    expect(screen.getByTestId("loc")).toHaveTextContent("/c/conv_2");

    fireDeleteFrom(screen.getByRole("link", { name: /My Session/ }).closest("li") as HTMLElement);

    expect(mocks.del.mutate).toHaveBeenCalledWith({ id: "conv_1", deleteBranch: false });
    expect(screen.getByTestId("loc")).toHaveTextContent("/c/conv_2");
  });
});

describe("active-session landing on archive", () => {
  afterEach(() => {
    resetArchiveNavigationForTests();
    useRecentSessionSwitchStore.setState({ history: [], readLiveSessionIds: null });
  });

  it("opens the session visited before it once the recent sessions are live", () => {
    // As quick_pick_palette's recent-session host records them, and as ⌘K's Archive lands.
    useRecentSessionSwitchStore.setState({
      history: ["conv_1", "conv_2"],
      readLiveSessionIds: () => new Set(["conv_1", "conv_2"]),
      sessionsKnown: true,
      sessionsFailed: false,
    });
    mockConversations([CONV, CONV_OTHER]);
    renderSidebarRouted("/c/conv_1");
    const row = screen.getByRole("link", { name: /My Session/ }).closest("li") as HTMLElement;
    fireEvent.click(within(row).getByTestId("quick-archive-conversation"));
    expect(screen.getByTestId("loc").textContent).toBe("/c/conv_2");
  });

  it("goes home without them, as before", () => {
    mockConversations([CONV, CONV_OTHER]);
    renderSidebarRouted("/c/conv_1");
    const row = screen.getByRole("link", { name: /My Session/ }).closest("li") as HTMLElement;
    fireEvent.click(within(row).getByTestId("quick-archive-conversation"));
    expect(screen.getByTestId("loc").textContent).toBe("/");
  });
});

describe("deleting a session an automation runs from", () => {
  const AUTOMATION_SOURCE: Conversation = {
    ...CONV,
    git_branch: null,
    labels: { "omnigent.scheduled_task_source": "st_1" },
  };

  beforeEach(() => {
    vi.mocked(getScheduledTask).mockResolvedValue({
      id: "st_1",
      name: "Weekly rubric",
    } as ScheduledTask);
    vi.mocked(deleteScheduledTask).mockReset().mockResolvedValue(undefined);
    mockConversations([AUTOMATION_SOURCE]);
  });

  it("warns that the automation goes too, then deletes it before the session", async () => {
    renderSidebar();
    openDeleteDialog();

    const dialog = screen.getByRole("dialog");
    expect(within(dialog).getByText("Delete session and automation?")).toBeInTheDocument();
    await waitFor(() =>
      expect(within(dialog).getByTestId("automation-source-delete-notice")).toHaveTextContent(
        "This session runs an automationDeleting it also deletes the automation “Weekly rubric”.",
      ),
    );
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete both" }));

    await waitFor(() =>
      expect(mocks.del.mutate).toHaveBeenCalledWith({ id: "conv_1", deleteBranch: false }),
    );
    expect(deleteScheduledTask).toHaveBeenCalledWith("st_1");
    expect(vi.mocked(deleteScheduledTask).mock.invocationCallOrder[0]).toBeLessThan(
      mocks.del.mutate.mock.invocationCallOrder[0],
    );
  });

  it.each([
    ["a server error", new ScheduledTaskApiError("Server error", 500, null)],
    ["the automations gate's 404", new ScheduledTaskApiError("not found", 404, null)],
  ])("keeps the session when its automation can't be deleted (%s)", async (_reason, error) => {
    vi.mocked(deleteScheduledTask).mockRejectedValue(error);
    renderSidebar();
    openDeleteDialog();

    fireEvent.click(
      within(screen.getByRole("dialog")).getByRole("button", { name: "Delete both" }),
    );

    await waitFor(() => expect(deleteScheduledTask).toHaveBeenCalledWith("st_1"));
    await act(async () => {});
    expect(mocks.del.mutate).not.toHaveBeenCalled();
  });

  it("stays on a session opened while its automation was being deleted", async () => {
    let finish = () => {};
    vi.mocked(deleteScheduledTask).mockReturnValue(
      new Promise<void>((resolve) => {
        finish = resolve;
      }),
    );
    mockConversations([AUTOMATION_SOURCE, CONV_OTHER]);
    renderSidebarRouted("/c/conv_1");
    const row = screen.getByRole("link", { name: /My Session/ }).closest("li") as HTMLElement;
    fireEvent.pointerDown(within(row).getByTestId("conversation-actions"), { button: 0 });
    fireEvent.click(screen.getByTestId("delete-conversation"));
    fireEvent.click(
      within(screen.getByRole("dialog")).getByRole("button", { name: "Delete both" }),
    );

    fireEvent.click(screen.getByRole("link", { name: /Other Session/ }));
    await act(async () => finish());

    await waitFor(() =>
      expect(mocks.del.mutate).toHaveBeenCalledWith({ id: "conv_1", deleteBranch: false }),
    );
    expect(screen.getByTestId("loc")).toHaveTextContent("/c/conv_2");
  });

  it("finishes deletion and cache updates without navigating after its row unmounts", async () => {
    let finish = () => {};
    vi.mocked(deleteScheduledTask).mockReturnValue(
      new Promise<void>((resolve) => {
        finish = resolve;
      }),
    );
    mockConversations([AUTOMATION_SOURCE, CONV_OTHER]);
    const view = renderSidebarRouted("/tasks/st_1");
    view.queryClient.setQueryData(SCHEDULED_TASKS_KEY, [{ id: "st_1" }]);
    const row = screen.getByRole("link", { name: /My Session/ }).closest("li") as HTMLElement;
    fireEvent.pointerDown(within(row).getByTestId("conversation-actions"), { button: 0 });
    fireEvent.click(screen.getByTestId("delete-conversation"));
    fireEvent.click(
      within(screen.getByRole("dialog")).getByRole("button", { name: "Delete both" }),
    );
    expect(deleteScheduledTask).toHaveBeenCalledWith("st_1");

    mockConversations([CONV_OTHER]);
    view.rerenderTree();
    expect(screen.queryByRole("link", { name: /My Session/ })).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: /Other Session/ })).toBeInTheDocument();
    await act(async () => {
      finish();
    });

    expect(mocks.del.mutate).toHaveBeenCalledWith({ id: "conv_1", deleteBranch: false });
    expect(view.queryClient.getQueryData(SCHEDULED_TASKS_KEY)).toEqual([]);
    expect(screen.getByTestId("loc")).toHaveTextContent("/tasks/st_1");
  });

  it("deletes the session alone when automations are off for the caller", () => {
    renderSidebar({ info: { ...FALLBACK_SERVER_INFO, automations_enabled: false } });
    openDeleteDialog();

    const dialog = screen.getByRole("dialog");
    expect(within(dialog).getByText("Delete session?")).toBeInTheDocument();
    expect(within(dialog).queryByTestId("automation-source-delete-notice")).toBeNull();
    act(() => {
      fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));
    });

    expect(mocks.del.mutate).toHaveBeenCalledWith({ id: "conv_1", deleteBranch: false });
    expect(deleteScheduledTask).not.toHaveBeenCalled();
  });
});
