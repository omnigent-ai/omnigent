import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";

vi.mock("@/hooks/useScopeCache", () => import("@/test/mockScopeCache"));
import { SidebarDataProvider } from "@/hooks/useSidebarData";
// Tests for the Inbox page (`/inbox`) — the cross-session list of pending
// approval prompts, unseen file comments, failed automations and suggestions.
//
// The page composes several live data sources, so we mock at their seams:
//  - `useConversations` (the session list + its paging drain),
//  - `useCommentInbox` (the comment side of the inbox),
//  - `getSession` / `approve` (per-session snapshot fetch + the verdict POST).
// The pure assembly helper `collectInboxItems` and the display helpers are
// left REAL, so raw events follow the production parse path. Native delivery
// tests also use the real ApprovalCard; other prompts use an Accept-button stub.

import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { QueryClient, QueryClientProvider, QueryObserver } from "@tanstack/react-query";
import { toast } from "sonner";
import { InboxPage } from "./InboxPage";
import { Toaster } from "@/components/ui/sonner";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { APP_QUERY_DEFAULTS } from "@/lib/queryRetry";
import { LEVEL_EDIT, LEVEL_READ } from "@/lib/permissionsApi";
import type * as approvalCard from "@/components/blocks/ApprovalCard";
import type * as InboxPaletteCommandsModule from "./inboxPaletteCommands";
import { usePaletteCommandsStore } from "@/store/paletteCommands";
import {
  chooseSettingValue,
  expectSetting,
  markupWithoutReactIds as markup,
  registeredPaletteCommands,
} from "@/test/paletteCommands";
import type { ComponentProps } from "react";
import type { Conversation } from "@/hooks/useConversations";
import * as conversationsHook from "@/hooks/useConversations";
import * as automationInboxHook from "@/hooks/useAutomationInbox";
import * as proactiveInboxHook from "@/hooks/useProactiveInbox";
import type { Suggestion } from "@/lib/proactiveInbox";
import type { OmnigentAnalyticsEvent } from "@/lib/host";
import { setOmnigentHostConfig } from "@/lib/host";
import * as identityModule from "@/lib/identity";
import { NEW_SESSION_HANDOFF_PARAM, peekNewSessionHandoff } from "@/lib/newSessionHandoff";
import * as commentInboxHook from "@/hooks/useCommentInbox";
import { resetLocalElicitationResolutionsForTests } from "@/lib/localElicitationResolutions";
import * as sessionsApi from "@/lib/sessionsApi";
import {
  type AskUserQuestionDraft,
  askUserQuestionSignature,
  clearAskUserQuestionDraft,
  getAskUserQuestionDraft,
  saveAskUserQuestionDraft,
} from "@/lib/askUserQuestionDrafts";
import type { CommentInbox } from "@/hooks/useCommentInbox";
import {
  isConversationUnseen,
  resetReadStateForTests,
  seedReadState,
} from "@/hooks/useUnseenConversations";
import { getSeenCommentIds } from "@/hooks/useSeenComments";
import { RESUME_INTERRUPTED_RUN_PROMPT } from "@/lib/inbox";
import { fakeSuggestionServer } from "@/test/fakeSuggestionServer";

// Keep real controls for native delivery and directory grants.
vi.mock("@/components/blocks/ApprovalCard", async (importActual) => {
  const actual = await importActual<typeof approvalCard>();
  return {
    ApprovalCard: (props: ComponentProps<typeof actual.ApprovalCard>) => {
      if (props.nativeDelivery || props.permissionDirectories || props.askUserQuestion || props.cwd)
        return <actual.ApprovalCard {...props} />;
      const {
        elicitationId,
        message,
        status,
        allowAutoMode,
        onSubmit,
        readOnly,
        answerable,
        requester,
      } = props;
      return (
        <div
          data-testid="approval-card"
          data-status={status}
          data-read-only={readOnly}
          data-answerable={answerable}
        >
          <span>{message}</span>
          {requester && (
            <span data-testid="approval-card-requester">
              {requester.sessionId} under {requester.ancestorSessionId}
            </span>
          )}
          <button type="button" onClick={() => onSubmit!(elicitationId, "accept")}>
            Stub Accept
          </button>
          {allowAutoMode && (
            <button
              type="button"
              onClick={() => onSubmit!(elicitationId, "accept", { allow_auto_mode: true })}
            >
              Stub Auto Mode
            </button>
          )}
        </div>
      );
    },
  };
});

vi.mock("@/hooks/useConversations", async (importActual) => ({
  ...(await importActual<typeof conversationsHook>()),
  useConversations: vi.fn(),
}));
vi.mock("@/hooks/useAutomationInbox", () => ({ useAutomationInbox: vi.fn() }));
// Counts renders of the Inbox's ⌘K commands, which render nothing themselves.
const inboxPaletteCommands = vi.hoisted(() => ({ renders: 0 }));
vi.mock("./inboxPaletteCommands", async (importOriginal) => {
  const original = await importOriginal<typeof InboxPaletteCommandsModule>();
  return {
    ...original,
    InboxPaletteCommands: (props: Parameters<typeof original.InboxPaletteCommands>[0]) => {
      inboxPaletteCommands.renders += 1;
      return original.InboxPaletteCommands(props);
    },
  };
});
vi.mock("@/hooks/useProactiveInbox", async (importActual) => {
  const actual = await importActual<typeof proactiveInboxHook>();
  // The real implementation is the default; stubbing tests override it with
  // mockReturnValue, and real-network tests restore it via useRealProactiveInbox.
  return { useProactiveInbox: vi.fn(actual.useProactiveInbox) };
});
// The settings query: `settings` undefined with `available` means still loading
// or failed, which the page must not read as "no suggestions".
const advisor = vi.hoisted(() => ({
  available: true,
  settings: { enabled: true, agent_id: "agent_advisor" } as
    { enabled: boolean; agent_id?: string } | undefined,
  failed: false,
  refetch: (() => {}) as () => void,
}));
vi.mock("@/hooks/useProactiveAgentSettings", () => ({
  useProactiveAgentSettings: () => ({
    available: advisor.available,
    settings: advisor.available ? advisor.settings : undefined,
    query: {
      isPending: advisor.available && advisor.settings === undefined && !advisor.failed,
      isError: advisor.available && advisor.failed,
      refetch: advisor.refetch,
    },
  }),
}));
vi.mock("@/hooks/useCommentInbox", () => ({ useCommentInbox: vi.fn() }));
vi.mock("@/lib/identity", async (importActual) => ({
  ...(await importActual<typeof identityModule>()),
  // The suggestion fake serves at this boundary, so the real adapter's
  // request building and response parsing stay in the journey.
  authenticatedFetch: vi.fn(),
}));
const actualSessionsApi = await vi.importActual<typeof sessionsApi>("@/lib/sessionsApi");
// Real exports (ApiError, codes) so failure handling sees genuine error types.
vi.mock("@/lib/sessionsApi", async (importActual) => ({
  ...(await importActual<typeof sessionsApi>()),
  getSession: vi.fn(),
  getSessionSlim: vi.fn(),
  approve: vi.fn(),
  fetchSessionItemsPage: vi.fn(),
  postEvent: vi.fn(),
}));

function conversation(overrides: Partial<Conversation> = {}): Conversation {
  return {
    id: "sess_1",
    object: "conversation",
    title: "My Session",
    created_at: 1_700_000_000,
    updated_at: 1_700_000_000,
    labels: {},
    permission_level: null,
    pending_elicitations_count: 1,
    archived: false,
    ...overrides,
  };
}

const draftQuestions = [{ question: "Pick a region", options: [], multiSelect: false }];
const draftSignature = askUserQuestionSignature(draftQuestions);
const unsentDraft: AskUserQuestionDraft = {
  currentIndex: 0,
  selections: { "Pick a region": "" },
  customSelected: { "Pick a region": true },
  customInputs: { "Pick a region": "eu-west" },
};

/** A raw `response.elicitation_request` event dict, as a snapshot replays it. */
function rawElicitation(id: string, message: string, extra: Record<string, unknown> = {}) {
  return {
    elicitation_id: id,
    params: { message, mode: "form", ...extra },
  };
}

/** Build a useConversations infinite-query stub for the given rows/paging. */
function conversationsStub(rows: Conversation[], overrides: Record<string, unknown> = {}) {
  return {
    data: { pages: [{ data: rows }] },
    isLoading: false,
    hasNextPage: false,
    isFetchingNextPage: false,
    fetchNextPage: vi.fn(),
    ...overrides,
  } as unknown as ReturnType<typeof conversationsHook.useConversations>;
}

/** Build a CommentInbox stub; empty and settled by default. */
function commentInboxStub(overrides: Partial<CommentInbox> = {}): CommentInbox {
  return {
    items: [],
    isLoading: false,
    failedCount: 0,
    retryFailed: vi.fn(),
    ...overrides,
  };
}

function renderPage(
  queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } }),
  taskDetailsEnabled = false,
  features: Record<string, boolean> = {},
  infoOverrides: Record<string, unknown> = {},
) {
  // Fresh client per render so cached queries never leak between tests. A
  // fresh element per render too: React skips an identical element object.
  const tree = () => (
    <QueryClientProvider client={queryClient}>
      <CapabilitiesProvider
        info={{
          ...FALLBACK_SERVER_INFO,
          features: { automations_v2: taskDetailsEnabled, ...features },
          ...infoOverrides,
        }}
      >
        <SidebarDataProvider>
          <MemoryRouter>
            <InboxPage />
            <LocationProbe />
          </MemoryRouter>
        </SidebarDataProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>
  );
  const result = render(tree());
  return { ...result, rerenderPage: () => result.rerender(tree()) };
}

let lastLocation = { pathname: "", search: "" };

/** Records where the page navigated, e.g. to the new-session composer. */
function LocationProbe() {
  const location = useLocation();
  lastLocation = { pathname: location.pathname, search: location.search };
  return null;
}

function automationInboxStub(overrides: Record<string, unknown> = {}) {
  return {
    items: [],
    isLoading: false,
    isError: false,
    hasNextPage: false,
    markRead: vi.fn(),
    refetch: vi.fn(),
    fetchNextPage: vi.fn(),
    ...overrides,
  } as unknown as ReturnType<typeof automationInboxHook.useAutomationInbox>;
}

function proactiveInboxStub(overrides: Record<string, unknown> = {}) {
  return {
    enabled: true,
    items: [],
    unreadCount: 0,
    unreadCountCapped: false,
    isLoading: false,
    isError: false,
    hasNextPage: false,
    isFetchingNextPage: false,
    fetchNextPage: vi.fn(),
    refetch: vi.fn(),
    update: vi.fn().mockResolvedValue(true),
    replyStatus: vi.fn(),
    setReplyStatus: vi.fn(),
    hasMarkAllContinuation: vi.fn().mockReturnValue(false),
    ...overrides,
  } as unknown as ReturnType<typeof proactiveInboxHook.useProactiveInbox>;
}

/** The real hook behind the module mock; real-network tests run the page on it. */
const realUseProactiveInbox = vi
  .mocked(proactiveInboxHook.useProactiveInbox)
  .getMockImplementation()!;

function useRealProactiveInbox() {
  vi.mocked(proactiveInboxHook.useProactiveInbox).mockImplementation(realUseProactiveInbox);
}

beforeEach(() => {
  advisor.available = true;
  advisor.settings = { enabled: true, agent_id: "agent_advisor" };
  advisor.failed = false;
  advisor.refetch = vi.fn();
  window.localStorage.removeItem("omnigent:inbox-filter");
  vi.mocked(automationInboxHook.useAutomationInbox).mockReturnValue(automationInboxStub());
  vi.mocked(proactiveInboxHook.useProactiveInbox).mockReturnValue(proactiveInboxStub());
  vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([]));
  vi.mocked(commentInboxHook.useCommentInbox).mockReturnValue(commentInboxStub());
  vi.mocked(sessionsApi.getSession).mockResolvedValue({
    pendingElicitations: [],
  } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
  vi.mocked(sessionsApi.getSessionSlim).mockResolvedValue({
    labels: {},
  } as unknown as Awaited<ReturnType<typeof sessionsApi.getSessionSlim>>);
  vi.mocked(sessionsApi.approve).mockResolvedValue(
    {} as Awaited<ReturnType<typeof sessionsApi.approve>>,
  );
  vi.mocked(sessionsApi.fetchSessionItemsPage).mockResolvedValue({ items: [], hasMore: false });
  vi.mocked(sessionsApi.postEvent).mockResolvedValue({ queued: true });
});

it("refreshes suggestions when the Inbox page opens", async () => {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const key = ["proactive-inbox", "server", "viewer", ["unread", "read"]];
  queryClient.setQueryData(key, { data: [] });
  const fetchItems = vi.fn().mockResolvedValue({ data: [{ id: "new" }] });
  const observer = new QueryObserver(queryClient, {
    queryKey: key,
    queryFn: fetchItems,
    staleTime: Infinity,
  });
  const unsubscribe = observer.subscribe(() => {});
  try {
    expect(fetchItems).not.toHaveBeenCalled();
    renderPage(queryClient);
    await waitFor(() => expect(fetchItems).toHaveBeenCalledOnce());
    expect(queryClient.getQueryData(key)).toEqual({ data: [{ id: "new" }] });
  } finally {
    unsubscribe();
    queryClient.clear();
  }
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  setOmnigentHostConfig({});
  resetReadStateForTests();
  resetLocalElicitationResolutionsForTests();
  localStorage.clear();
  clearAskUserQuestionDraft("eli_1");
  clearAskUserQuestionDraft("eli_question");
});

/** A finished session whose latest turn the viewer hasn't opened yet. */
function unreadConversation(overrides: Partial<Conversation> = {}): Conversation {
  const row = conversation({
    id: "sess_unread",
    title: "Unread Session",
    status: "idle",
    pending_elicitations_count: 0,
    updated_at: 1_700_000_100,
    ...overrides,
  });
  // Last seen before the turn finished — the sidebar dot's condition.
  seedReadState([{ id: row.id, viewer_last_seen: row.updated_at - 100 }]);
  return row;
}

/** An unseen file comment another user left on `sess_1`, created at `createdAt`. */
function unseenComment(createdAt = 1_700_000_000): CommentInbox["items"][number] {
  return {
    row: conversation({ id: "sess_1", pending_elicitations_count: 0 }),
    comment: {
      id: "cm_1",
      path: "src/app.ts",
      body: "Please reconsider this line.",
      created_by: "alice",
      created_at: createdAt,
      updated_at: createdAt * 1000,
      status: "draft",
    } as CommentInbox["items"][number]["comment"],
  };
}

function selectTab(name: string) {
  // Radix tabs activate on focus; jsdom's click doesn't move focus.
  const tab = screen.getByRole("tab", { name });
  fireEvent.focus(tab);
  fireEvent.click(tab);
}

describe("InboxPage states", () => {
  it("shows a loading state while the session list is still loading", () => {
    // WHY: an in-flight (assembling) list with no items yet must show the
    // loading row, never the empty state.
    vi.mocked(conversationsHook.useConversations).mockReturnValue(
      conversationsStub([], { isLoading: true }),
    );
    renderPage();
    expect(screen.getByText("Loading inbox…")).toBeInTheDocument();
  });

  it("shows the empty state once settled with nothing waiting", async () => {
    // WHY: a settled list with no approvals and no comments shows the
    // "Nothing waiting on you" empty state.
    renderPage();
    expect(await screen.findByText("Nothing waiting on you")).toBeInTheDocument();
  });

  it("offers manual loading when older sessions remain", () => {
    // WHY: `hasNextPage` keeps the inbox in the assembling state — an empty
    // `items` then only means "not done paging", so no empty state.
    vi.mocked(conversationsHook.useConversations).mockReturnValue(
      conversationsStub([], { hasNextPage: true }),
    );
    renderPage();
    expect(screen.getByRole("button", { name: "Load more sessions" })).toBeInTheDocument();
  });

  it("loads additional scope pages only after a click", async () => {
    // WHY: an awaiting session may sit below the first page, so the inbox
    // calls fetchNextPage whenever another page is available.
    const fetchNextPage = vi.fn();
    vi.mocked(conversationsHook.useConversations).mockReturnValue(
      conversationsStub([], { hasNextPage: true, fetchNextPage }),
    );
    renderPage();
    expect(fetchNextPage).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Load more sessions" }));
    await waitFor(() => expect(fetchNextPage).toHaveBeenCalled());
  });
});

describe("InboxPage approval items", () => {
  it("renders an approval card for a session with a pending prompt", async () => {
    // WHY: a row with a pending count fetches its snapshot, whose parsed
    // elicitation becomes a card; the first card is expanded by default.
    const row = conversation({ id: "sess_1", title: "My Session" });
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    vi.mocked(sessionsApi.getSession).mockResolvedValue({
      pendingElicitations: [rawElicitation("eli_1", "Approve this dangerous op?")],
    } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
    renderPage();

    expect(await screen.findByText("Approve this dangerous op?")).toBeInTheDocument();
    const item = screen.getByTestId("inbox-item");
    expect(item).toHaveAttribute("data-expanded", "true");
    // Header reflects the count summary.
    expect(screen.getByText(/1 approval/)).toBeInTheDocument();
  });

  it("excludes archived rows and rows with no pending prompts", async () => {
    // WHY: `rows` filters to non-archived rows with pending_elicitations_count
    // > 0, so neither an archived row nor a zero-count row mounts a snapshot.
    const rows = [
      conversation({ id: "archived", pending_elicitations_count: 3, archived: true }),
      conversation({ id: "settled", pending_elicitations_count: 0 }),
    ];
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub(rows));
    renderPage();

    expect(await screen.findByText("Nothing waiting on you")).toBeInTheDocument();
    expect(sessionsApi.getSession).not.toHaveBeenCalled();
  });

  it("collapses an item when its toggle is clicked and hides the card", async () => {
    // WHY: clicking the row toggle flips the expanded override, collapsing the
    // (otherwise-default-expanded) first item so its ApprovalCard unmounts.
    const row = conversation({ id: "sess_1" });
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    vi.mocked(sessionsApi.getSession).mockResolvedValue({
      pendingElicitations: [rawElicitation("eli_1", "Claude wants to call **Bash**")],
    } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
    renderPage();

    const item = await screen.findByTestId("inbox-item");
    const toggle = within(item).getByRole("button", { name: /My Session/ });
    expect(toggle).toHaveClass("cursor-pointer");
    fireEvent.click(toggle);
    await waitFor(() => expect(item).toHaveAttribute("data-expanded", "false"));
    expect(screen.queryByTestId("approval-card")).not.toBeInTheDocument();
    // The collapsed row previews the same gating message with its bold tool
    // name, not the raw `**Bash**` markers, and keeps preview and time in its accessible name.
    expect(within(toggle).getByText("Bash", { selector: "strong" })).toBeInTheDocument();
    expect(toggle.textContent).not.toContain("**");
    expect(toggle).toHaveAccessibleName(expect.stringContaining("wants to call Bash"));
    const timeText = toggle.querySelector(".min-w-8")?.textContent ?? "";
    expect(timeText).not.toBe("");
    expect(toggle).toHaveAccessibleName(expect.stringContaining(timeText));
  });

  it("does not point the filter tabs at panels that are not rendered", async () => {
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([]));
    renderPage();

    const tabs = await screen.findAllByRole("tab");
    expect(tabs.length).toBeGreaterThan(1);
    for (const tab of tabs) expect(tab).not.toHaveAttribute("aria-controls");
  });

  it("keeps a question card's answers when its row is collapsed and reopened", async () => {
    const row = conversation({ id: "sess_1" });
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    vi.mocked(sessionsApi.getSession).mockResolvedValue({
      pendingElicitations: [
        rawElicitation("eli_question", "Claude has questions", {
          ask_user_question: { questions: draftQuestions },
        }),
      ],
    } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
    renderPage();

    fireEvent.change(await screen.findByTestId("ask-user-question-custom-input"), {
      target: { value: "eu-west" },
    });
    const item = screen.getByTestId("inbox-item");
    fireEvent.click(within(item).getByRole("button", { name: /My Session/ }));
    await waitFor(() => expect(item).toHaveAttribute("data-expanded", "false"));
    expect(screen.queryByTestId("ask-user-question-form")).not.toBeInTheDocument();
    fireEvent.click(within(item).getByRole("button", { name: /My Session/ }));

    expect(await screen.findByTestId("ask-user-question-custom-input")).toHaveValue("eu-west");
  });

  it("previews a policy prompt's command verbatim in the collapsed row", async () => {
    // WHY: only the bridges' `**<tool>**` message is formatted; a balanced `**`
    // inside a command the user is approving must not be read as emphasis.
    const message = "Agent wants to call sys_os_shell('ls **/vendor/**'). Approve?";
    const row = conversation({ id: "sess_1" });
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    vi.mocked(sessionsApi.getSession).mockResolvedValue({
      pendingElicitations: [rawElicitation("eli_1", message)],
    } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
    renderPage();

    const item = await screen.findByTestId("inbox-item");
    const toggle = within(item).getByRole("button", { name: /My Session/ });
    fireEvent.click(toggle);
    await waitFor(() => expect(item).toHaveAttribute("data-expanded", "false"));
    expect(toggle.textContent).toContain(message);
    expect(toggle.querySelector("strong")).toBeNull();
  });

  it("names the Bash command in the collapsed row instead of only the tool", async () => {
    // WHY: a collapsed row must say what would run; "wants to call Bash" alone does not.
    const row = conversation({ id: "sess_1" });
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    vi.mocked(sessionsApi.getSession).mockResolvedValue({
      pendingElicitations: [
        rawElicitation("eli_1", "Claude wants to call **Bash**", {
          content_preview: 'Bash({"command": "git push origin release\\n# later"})',
          cwd: "/work/project",
        }),
      ],
    } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
    renderPage();

    const item = await screen.findByTestId("inbox-item");
    expect(within(item).getByTestId("approval-card-cwd")).toHaveTextContent("/work/project");
    const toggle = within(item).getByRole("button", { name: /My Session/ });
    fireEvent.click(toggle);
    await waitFor(() => expect(item).toHaveAttribute("data-expanded", "false"));
    expect(toggle.textContent).toContain("Bash · git push origin release");
    expect(toggle.textContent).not.toContain("wants to call");
  });

  it("submits an approve verdict via approve() and flips the card to responded", async () => {
    // WHY: clicking Accept optimistically marks responded then POSTs the
    // verdict through `approve()` to the resolve-target session.
    const row = conversation({ id: "sess_1" });
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    vi.mocked(sessionsApi.getSession).mockResolvedValue({
      pendingElicitations: [rawElicitation("eli_1", "Approve this?")],
    } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
    saveAskUserQuestionDraft("eli_1", draftSignature, unsentDraft);
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "Stub Accept" }));

    // Optimistic: responded before the POST settles. Clearing the draft re-renders the page
    // (bulk decline watches drafts), so the stub's refetched snapshot can replace it right after.
    expect(screen.getByTestId("approval-card")).toHaveAttribute("data-status", "responded");
    await waitFor(() =>
      expect(sessionsApi.approve).toHaveBeenCalledWith("sess_1", "eli_1", { action: "accept" }),
    );
    await waitFor(() => expect(getAskUserQuestionDraft("eli_1", draftSignature)).toBeUndefined());
  });

  it("offers auto mode from a snapshot and sends the choice to the owning session", async () => {
    const row = conversation({ id: "parent" });
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    vi.mocked(sessionsApi.getSession).mockResolvedValue({
      pendingElicitations: [
        rawElicitation("eli_auto", "Claude needs permission", {
          target_session_id: "child",
          allow_auto_mode: true,
        }),
      ],
    } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
    renderPage(undefined, false, { inbox_subagent_read_only: true });

    await waitFor(() =>
      expect(screen.getByTestId("approval-card")).toHaveAttribute("data-read-only", "false"),
    );
    fireEvent.click(await screen.findByRole("button", { name: "Stub Auto Mode" }));
    await waitFor(() =>
      expect(sessionsApi.approve).toHaveBeenCalledWith("child", "eli_auto", {
        action: "accept",
        content: { allow_auto_mode: true },
      }),
    );
    expect(screen.getByTestId("approval-card")).toHaveAttribute("data-status", "responded");
  });

  it("shows directory access from a snapshot and submits only the user's consent", async () => {
    const row = conversation({ id: "sess_directory" });
    const directories = ["/worktrees/branch", "/mount/real-branch"];
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    vi.mocked(sessionsApi.getSession).mockResolvedValue({
      pendingElicitations: [
        rawElicitation("eli_directory", "Claude wants to call **Edit**", {
          permission_directories: directories,
        }),
      ],
    } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
    renderPage();

    const button = await screen.findByRole("button", {
      name: "Approve & allow directories for this session",
    });
    for (const directory of directories) {
      expect(screen.getByText(directory, { selector: "code" })).toBeInTheDocument();
    }
    fireEvent.click(button);
    await waitFor(() =>
      expect(sessionsApi.approve).toHaveBeenCalledWith("sess_directory", "eli_directory", {
        action: "accept",
        content: { allow_directories: true },
      }),
    );
    expect(screen.getByText("Approved · directory access for this session")).toBeInTheDocument();
  });

  it("rolls back the optimistic verdict when approve() rejects", async () => {
    // WHY: a failed resolve POST deletes the responded entry so the card
    // returns to pending and the user can retry.
    const row = conversation({ id: "sess_1" });
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    vi.mocked(sessionsApi.getSession).mockResolvedValue({
      pendingElicitations: [rawElicitation("eli_1", "Approve this?")],
    } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
    vi.mocked(sessionsApi.approve).mockRejectedValue(new Error("nope"));
    saveAskUserQuestionDraft("eli_1", draftSignature, unsentDraft);
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "Stub Accept" }));
    // After the rejection settles, the card is back to pending.
    await waitFor(() =>
      expect(screen.getByTestId("approval-card")).toHaveAttribute("data-status", "pending"),
    );
    expect(getAskUserQuestionDraft("eli_1", draftSignature)).toEqual(unsentDraft);
  });

  it("clears a stale verdict when a snapshot refresh still shows the elicitation as pending", async () => {
    // WHY: when a hook retry re-parks the same elicitation id, the local
    // `responded` entry from the first approval keeps the card stuck on
    // "Approved". After the snapshot query delivers fresh data that still
    // lists the id as pending, the stale verdict must be cleared so the
    // approve button reappears.
    const row = conversation({ id: "sess_1" });
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    vi.mocked(sessionsApi.getSession).mockResolvedValue({
      pendingElicitations: [rawElicitation("eli_1", "Approve this?")],
    } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const { rerender } = render(
      <QueryClientProvider client={queryClient}>
        <SidebarDataProvider>
          <MemoryRouter>
            <InboxPage />
          </MemoryRouter>
        </SidebarDataProvider>
      </QueryClientProvider>,
    );

    // Approve the card — it flips to responded.
    fireEvent.click(await screen.findByRole("button", { name: "Stub Accept" }));
    await waitFor(() =>
      expect(screen.getByTestId("approval-card")).toHaveAttribute("data-status", "responded"),
    );

    // Simulate a snapshot refresh that still lists the same elicitation
    // (hook retry re-parked it). Update the row's updated_at so the
    // query key changes, which triggers a refetch with fresh data.
    vi.mocked(sessionsApi.getSession).mockResolvedValue({
      pendingElicitations: [rawElicitation("eli_1", "Approve this?")],
    } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
    const updatedRow = conversation({ id: "sess_1", updated_at: 1_700_000_001 });
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([updatedRow]));
    rerender(
      <QueryClientProvider client={queryClient}>
        <SidebarDataProvider>
          <MemoryRouter>
            <InboxPage />
          </MemoryRouter>
        </SidebarDataProvider>
      </QueryClientProvider>,
    );

    // The stale verdict should be cleared — card reverts to pending.
    await waitFor(() =>
      expect(screen.getByTestId("approval-card")).toHaveAttribute("data-status", "pending"),
    );
  });

  it("shows a session's new prompt, not the one it answered before, when its count comes back", async () => {
    // WHY: a prompt answered elsewhere drops its row to zero, and the session's next prompt brings
    // the count back to one with the same `updated_at`. That repeats the snapshot query key, and
    // the query still holds the answered prompt. Inside the app's stale time it is served as-is.
    const queryClient = new QueryClient({
      defaultOptions: { queries: { ...APP_QUERY_DEFAULTS, retry: false } },
    });
    const page = (count: number) => {
      vi.mocked(conversationsHook.useConversations).mockReturnValue(
        conversationsStub([conversation({ id: "sess_1", pending_elicitations_count: count })]),
      );
      return (
        <QueryClientProvider client={queryClient}>
          <SidebarDataProvider>
            <MemoryRouter>
              <InboxPage />
            </MemoryRouter>
          </SidebarDataProvider>
        </QueryClientProvider>
      );
    };
    vi.mocked(sessionsApi.getSession).mockResolvedValue({
      pendingElicitations: [rawElicitation("eli_q1", "Which format?")],
    } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
    const { rerender } = render(page(1));
    await waitFor(() =>
      expect(screen.getByTestId("approval-card")).toHaveTextContent("Which format?"),
    );

    // Answered elsewhere: the row drops out of the Inbox.
    rerender(page(0));
    await waitFor(() => expect(screen.queryByTestId("approval-card")).not.toBeInTheDocument());

    // The session asks again, with the same `updated_at`.
    vi.mocked(sessionsApi.getSession).mockResolvedValue({
      pendingElicitations: [rawElicitation("eli_q2", "Ship it behind a flag?")],
    } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
    rerender(page(1));
    await waitFor(() =>
      expect(screen.getByTestId("approval-card")).toHaveTextContent("Ship it behind a flag?"),
    );
    expect(screen.getByTestId("approval-card")).not.toHaveTextContent("Which format?");
  });

  it("refetches a re-asked prompt when only the pending revision changes", async () => {
    // WHY: the count and `updated_at` stay the same across the re-ask (a count of one before and
    // after an answer inside one stream tick). Only the pending revision tells the Inbox to read
    // the snapshot again, so the new prompt replaces the answered one.
    const queryClient = new QueryClient({
      defaultOptions: { queries: { ...APP_QUERY_DEFAULTS, retry: false } },
    });
    const page = (revision: number) => {
      vi.mocked(conversationsHook.useConversations).mockReturnValue(
        conversationsStub([
          conversation({
            id: "sess_1",
            pending_elicitations_count: 1,
            pending_elicitations_revision: revision,
          }),
        ]),
      );
      return (
        <QueryClientProvider client={queryClient}>
          <SidebarDataProvider>
            <MemoryRouter>
              <InboxPage />
            </MemoryRouter>
          </SidebarDataProvider>
        </QueryClientProvider>
      );
    };
    vi.mocked(sessionsApi.getSession).mockResolvedValue({
      pendingElicitations: [rawElicitation("eli_q1", "Which format?")],
    } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
    const { rerender } = render(page(10));
    await waitFor(() =>
      expect(screen.getByTestId("approval-card")).toHaveTextContent("Which format?"),
    );

    vi.mocked(sessionsApi.getSession).mockResolvedValue({
      pendingElicitations: [rawElicitation("eli_q2", "Ship it behind a flag?")],
    } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
    rerender(page(11));
    await waitFor(() =>
      expect(screen.getByTestId("approval-card")).toHaveTextContent("Ship it behind a flag?"),
    );
    expect(screen.getByTestId("approval-card")).not.toHaveTextContent("Which format?");
  });

  it("routes the verdict to the child session when the prompt is mirrored", async () => {
    // WHY: a mirrored child prompt carries target_session_id; the resolve POST
    // must target that session, not the row it surfaced under. The server
    // authorizes it through the parent, so the viewer's direct read grant on
    // the child must not hide an answer their parent edit access allows.
    const row = conversation({ id: "parent", permission_level: LEVEL_EDIT });
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    vi.mocked(sessionsApi.getSession).mockResolvedValue({
      pendingElicitations: [
        rawElicitation("eli_child", "Child approval?", { target_session_id: "child" }),
      ],
    } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
    vi.mocked(sessionsApi.getSessionSlim).mockResolvedValue({
      labels: {},
      permissionLevel: LEVEL_READ,
    } as unknown as Awaited<ReturnType<typeof sessionsApi.getSessionSlim>>);
    renderPage(undefined, false, { inbox_subagent_read_only: true });

    await waitFor(() =>
      expect(screen.getByTestId("approval-card")).toHaveAttribute("data-read-only", "false"),
    );
    fireEvent.click(await screen.findByRole("button", { name: "Stub Accept" }));
    await waitFor(() =>
      expect(sessionsApi.approve).toHaveBeenCalledWith("child", "eli_child", { action: "accept" }),
    );
    // The card names the child, since the row it surfaced under is the parent.
    expect(screen.getByTestId("approval-card-requester")).toHaveTextContent("child under parent");
  });

  it("does not attribute a session's own prompt to a sub-agent", async () => {
    // WHY: only mirrored prompts carry a requester; a row's own prompt must
    // not read as coming from a sub-agent.
    const row = conversation({ id: "parent" });
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    vi.mocked(sessionsApi.getSession).mockResolvedValue({
      pendingElicitations: [rawElicitation("eli_own", "Own approval?")],
    } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
    renderPage();

    expect(await screen.findByRole("button", { name: "Stub Accept" })).toBeInTheDocument();
    expect(screen.queryByTestId("approval-card-requester")).toBeNull();
  });

  it("keeps a mirrored Claude subagent approval visible but non-actionable", async () => {
    const row = conversation({ id: "parent" });
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    vi.mocked(sessionsApi.getSession).mockResolvedValue({
      pendingElicitations: [
        rawElicitation("eli_child", "Child approval?", { target_session_id: "child" }),
      ],
    } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
    vi.mocked(sessionsApi.getSessionSlim).mockResolvedValue({
      labels: { "omnigent.wrapper": "claude-code-native-ui-subagent" },
    } as unknown as Awaited<ReturnType<typeof sessionsApi.getSessionSlim>>);
    renderPage(undefined, false, { inbox_subagent_read_only: true });

    const card = await screen.findByTestId("approval-card");
    await waitFor(() => expect(card).toHaveAttribute("data-read-only", "true"));
    fireEvent.click(screen.getByRole("button", { name: "Stub Accept" }));
    expect(sessionsApi.approve).not.toHaveBeenCalled();
    expect(card).toHaveAttribute("data-status", "pending");
  });

  it.each([
    ["off", false, 0, "false"],
    ["on", true, 1, "true"],
  ])(
    "reads a mirrored sub-agent's session only with the check %s",
    async (_state, checks, reads, readOnly) => {
      // WHY: the check costs one session read per sub-agent, so off it must read none.
      const actual = await vi.importActual<typeof sessionsApi>("@/lib/sessionsApi");
      vi.mocked(sessionsApi.getSessionSlim).mockImplementation(actual.getSessionSlim);
      const fetchMock = vi.fn(
        async (_input: RequestInfo | URL, _init?: RequestInit) =>
          new Response("{}", { status: 404 }),
      );
      vi.stubGlobal("fetch", fetchMock);
      // The page's requests ride the stubbed global through the real adapter.
      vi.mocked(identityModule.authenticatedFetch).mockImplementation(async (input, init) =>
        fetch(input, init),
      );
      onTestFinished(() => {
        vi.unstubAllGlobals();
      });
      const row = conversation({ id: "parent", pending_elicitations_count: 2 });
      vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
      vi.mocked(sessionsApi.getSession).mockResolvedValue({
        pendingElicitations: [
          rawElicitation("eli_child_1", "First?", { target_session_id: "child" }),
          rawElicitation("eli_child_2", "Second?", { target_session_id: "child" }),
        ],
      } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
      renderPage(undefined, false, { inbox_subagent_read_only: checks });

      // Both prompts are listed; only the newest card is expanded.
      await waitFor(() => expect(screen.getAllByTestId("inbox-item")).toHaveLength(2));
      const childReads = () =>
        fetchMock.mock.calls.filter(([input]) => /\/v1\/sessions\/child\?/.test(String(input)));
      await waitFor(() => expect(childReads()).toHaveLength(reads));
      expect(sessionsApi.getSessionSlim).toHaveBeenCalledTimes(reads);
      for (const card of screen.getAllByTestId("approval-card")) {
        expect(card).toHaveAttribute("data-read-only", readOnly);
      }
    },
  );
});

describe("InboxPage comments and errors", () => {
  it("renders unseen file comments with author, path, and body", async () => {
    // WHY: an unseen comment collapses to one row naming its author; expanding
    // it shows the file path, body, and the deep link that marks it seen.
    vi.mocked(commentInboxHook.useCommentInbox).mockReturnValue(
      commentInboxStub({
        items: [
          {
            row: conversation({ id: "sess_1", pending_elicitations_count: 0 }),
            comment: {
              id: "cm_1",
              path: "src/app.ts",
              body: "Please reconsider this line.",
              created_by: "alice",
              created_at: 1_700_000_000,
              updated_at: 1_700_000_000_000,
              status: "draft",
            } as CommentInbox["items"][number]["comment"],
          },
        ],
      }),
    );
    renderPage();

    const item = await screen.findByTestId("inbox-comment");
    expect(item).toHaveAttribute("data-expanded", "false");
    // Collapsed: the author's avatar tile plus "author: body" in the preview.
    expect(item).toHaveTextContent("alice: Please reconsider this line.");
    expect(within(item).getByRole("img", { name: "Unread" })).toBeInTheDocument();
    expect(screen.getByText("1 comment")).toBeInTheDocument();

    fireEvent.click(within(item).getByRole("button", { name: /Comment.*My Session/ }));
    expect(item).toHaveAttribute("data-expanded", "true");
    expect(within(item).getByText("src/app.ts")).toBeInTheDocument();
    expect(within(item).getByText("Please reconsider this line.")).toBeInTheDocument();
    expect(within(item).getByRole("link", { name: /Open file/ })).toHaveAttribute(
      "href",
      "/c/sess_1?file=src%2Fapp.ts&comment=cm_1",
    );
  });

  it("shows the load-error banner and retries failed sources on click", async () => {
    // WHY: failed snapshot/comment fetches block the empty state and surface a
    // banner whose Retry button re-runs the failed comment queries.
    const retryFailed = vi.fn();
    vi.mocked(commentInboxHook.useCommentInbox).mockReturnValue(
      commentInboxStub({ failedCount: 2, retryFailed }),
    );
    renderPage();

    const banner = await screen.findByTestId("inbox-load-error");
    expect(within(banner).getByText(/Couldn.t load inbox items from 2/)).toBeInTheDocument();
    fireEvent.click(within(banner).getByRole("button", { name: /Retry/ }));
    expect(retryFailed).toHaveBeenCalled();
    // The error path also suppresses the empty state.
    expect(screen.queryByText("Nothing waiting on you")).not.toBeInTheDocument();
  });
});

describe("InboxPage leaves unread sessions to the sidebar", () => {
  it.each([
    { status: "idle" as const, label: "a finished" },
    { status: "failed" as const, label: "a failed" },
  ])("neither lists nor counts $label turn the viewer hasn't read", async ({ status }) => {
    // WHY: the sidebar dot and Kanban board already flag unread sessions; the
    // Inbox keeps to items that need the viewer, so a finished turn adds nothing.
    const row = unreadConversation({ status });
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    renderPage();

    expect(await screen.findByText("Nothing waiting on you")).toBeInTheDocument();
    expect(
      screen.getByText(
        "When an agent needs your input, or someone comments on a file, it will show up here.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("inbox-unread")).not.toBeInTheDocument();
    expect(screen.queryByText(/^\d+ unread$/)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Mark all as read" })).toBeNull();
    // No latest-reply preview is fetched for a session the Inbox doesn't show.
    expect(sessionsApi.fetchSessionItemsPage).not.toHaveBeenCalled();
    // The session stays unread for the sidebar's dot.
    expect(isConversationUnseen(row.id, row.updated_at, row.status)).toBe(true);
    // There is no Unread tab to list them under.
    expect(screen.queryByRole("tab", { name: "Unread" })).toBeNull();
  });

  it("still lists the approval of a session that also has unseen output", async () => {
    const row = unreadConversation({ pending_elicitations_count: 1 });
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    vi.mocked(sessionsApi.getSession).mockResolvedValue({
      pendingElicitations: [rawElicitation("eli_1", "Approve this?")],
    } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
    renderPage();

    expect(await screen.findByTestId("inbox-item")).toBeInTheDocument();
    expect(screen.getByText("1 approval")).toBeInTheDocument();
    expect(screen.queryByTestId("inbox-unread")).not.toBeInTheDocument();
  });
});

describe("InboxPage recency groups", () => {
  it("interleaves kinds newest first under recency headers", async () => {
    // WHY: items of every kind share one timeline, so a fresh comment sits
    // above an older approval — the approval still opens by default.
    const nowSeconds = Math.floor(Date.now() / 1000);
    const approvalRow = conversation({
      id: "sess_approval",
      title: "Approval Session",
      updated_at: nowSeconds - 3 * 86_400,
    });
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([approvalRow]));
    vi.mocked(commentInboxHook.useCommentInbox).mockReturnValue(
      commentInboxStub({ items: [unseenComment(nowSeconds - 30)] }),
    );
    vi.mocked(sessionsApi.getSession).mockResolvedValue({
      pendingElicitations: [rawElicitation("eli_1", "Approve this?")],
    } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
    renderPage();

    await screen.findByTestId("inbox-item");
    const regions = screen.getAllByRole("region");
    expect(regions.map((r) => r.getAttribute("aria-label"))).toEqual(["Just now", "This week"]);
    expect(within(regions[0]).getByTestId("inbox-comment")).toBeInTheDocument();
    expect(within(regions[1]).getByTestId("inbox-item")).toHaveAttribute("data-expanded", "true");
    // The header pill totals every kind; its label spells out the breakdown.
    expect(screen.getByText("1 approval · 1 comment")).toBeInTheDocument();
  });
});

describe("InboxPage bulk actions", () => {
  afterEach(() => {
    toast.dismiss();
  });

  // Two prompts, a Done and an Error session, a comment and an automation failure.
  function renderBulkInbox(
    conversationOverrides: Record<string, unknown> = {},
    approvalRowOverrides: Record<string, unknown> = {},
  ) {
    const approvalRow = conversation({
      id: "sess_approval",
      title: "Approval Session",
      ...approvalRowOverrides,
    });
    const doneRow = unreadConversation({ id: "sess_done", title: "Done Session" });
    const errorRow = unreadConversation({
      id: "sess_error",
      title: "Error Session",
      status: "failed",
    });
    vi.mocked(conversationsHook.useConversations).mockReturnValue(
      conversationsStub([approvalRow, doneRow, errorRow], conversationOverrides),
    );
    vi.mocked(sessionsApi.getSession).mockResolvedValue({
      pendingElicitations: [
        rawElicitation("eli_1", "Approve this?"),
        rawElicitation("eli_2", "And this?"),
      ],
    } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
    vi.mocked(commentInboxHook.useCommentInbox).mockReturnValue(
      commentInboxStub({
        items: [
          {
            row: conversation({ id: "sess_comment", pending_elicitations_count: 0 }),
            comment: {
              id: "cm_1",
              path: "src/app.ts",
              body: "Please reconsider this line.",
              created_by: "alice",
              created_at: 1_700_000_000,
              updated_at: 1_700_000_000_000,
              status: "draft",
            } as CommentInbox["items"][number]["comment"],
          },
        ],
      }),
    );
    vi.mocked(automationInboxHook.useAutomationInbox).mockReturnValue(
      automationInboxStub({
        items: [
          {
            taskId: "task",
            taskName: "Daily report",
            runId: "run",
            scheduledAt: 1_700_000_000,
            finishedAt: 1_700_000_010,
            errorCode: "host_offline",
          },
        ],
      }),
    );
    render(<Toaster />);
    renderPage();
  }

  function unreadKinds() {
    return screen.queryAllByTestId("inbox-unread").map((item) => item.dataset.kind);
  }

  function openBulkMenu() {
    fireEvent.pointerDown(screen.getByRole("button", { name: "Inbox bulk actions" }), {
      button: 0,
    });
  }

  it("marks only Done sessions read, keeping what needs attention, and Undo restores them", async () => {
    renderBulkInbox();
    expect(await screen.findAllByTestId("inbox-item")).toHaveLength(2);
    expect(unreadKinds()).toEqual(expect.arrayContaining(["done", "error"]));

    openBulkMenu();
    const markDone = await screen.findByRole("menuitem", { name: /Mark done as read/ });
    expect(markDone).toHaveTextContent("1 completed session");
    fireEvent.click(markDone);

    expect(unreadKinds()).toEqual(["error"]);
    expect(screen.getAllByTestId("inbox-item")).toHaveLength(2);
    expect(screen.getByTestId("inbox-comment")).toBeInTheDocument();
    expect(screen.getByTestId("inbox-automation-item")).toBeInTheDocument();

    // No Done session is left, so the menu no longer offers mark-read.
    openBulkMenu();
    const decline = await screen.findByRole("menuitem", { name: /Decline awaiting responses/ });
    expect(screen.queryByRole("menuitem", { name: /Mark done as read/ })).toBeNull();
    fireEvent.keyDown(decline, { key: "Escape" });

    fireEvent.click(await screen.findByRole("button", { name: "Undo" }));
    expect(unreadKinds()).toEqual(expect.arrayContaining(["done", "error"]));
  });

  it("offers decline only on tabs that show awaiting responses", async () => {
    renderBulkInbox();
    await screen.findAllByTestId("inbox-item");
    selectTab("Unread");

    openBulkMenu();
    expect(await screen.findByRole("menuitem", { name: /Mark done as read/ })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: /Decline/ })).toBeNull();
  });

  it("declines the awaiting responses after confirming, reporting the ones that failed", async () => {
    const toasts: unknown[] = [];
    const onToast = (e: Event) => toasts.push((e as CustomEvent).detail.content);
    window.addEventListener("omnigent:toast", onToast);
    onTestFinished(() => window.removeEventListener("omnigent:toast", onToast));
    vi.mocked(sessionsApi.approve)
      .mockResolvedValueOnce({} as Awaited<ReturnType<typeof sessionsApi.approve>>)
      .mockRejectedValueOnce(new Error("refused"));
    renderBulkInbox();
    await screen.findAllByTestId("inbox-item");
    selectTab("Awaiting response");

    openBulkMenu();
    const decline = await screen.findByRole("menuitem", { name: /Decline awaiting responses/ });
    expect(decline).toHaveTextContent("2 requests waiting on you");
    expect(screen.queryByRole("menuitem", { name: /as read/ })).toBeNull();
    fireEvent.click(decline);
    const dialog = screen.getByRole("dialog", { name: "Decline 2 awaiting responses?" });
    expect(within(dialog).getAllByText("Approval Session")).toHaveLength(2);
    expect(sessionsApi.approve).not.toHaveBeenCalled();
    fireEvent.click(within(dialog).getByRole("button", { name: "Decline 2" }));

    expect(sessionsApi.approve).toHaveBeenCalledWith("sess_approval", "eli_1", {
      action: "decline",
    });
    expect(sessionsApi.approve).toHaveBeenCalledWith("sess_approval", "eli_2", {
      action: "decline",
    });
    await waitFor(() =>
      expect(toasts).toEqual([
        "Declined 1 of 2 awaiting responses. 1 couldn’t be declined and is still listed.",
      ]),
    );
  });

  it("leaves a question with unsent answers out of bulk decline", async () => {
    renderBulkInbox();
    await screen.findAllByTestId("inbox-item");
    act(() => saveAskUserQuestionDraft("eli_1", draftSignature, unsentDraft));

    openBulkMenu();
    const decline = await screen.findByRole("menuitem", { name: /Decline awaiting responses/ });
    expect(decline).toHaveTextContent("1 request waiting on you");
    fireEvent.click(decline);
    fireEvent.click(screen.getByRole("button", { name: "Decline 1" }));

    expect(sessionsApi.approve).toHaveBeenCalledOnce();
    expect(sessionsApi.approve).toHaveBeenCalledWith("sess_approval", "eli_2", {
      action: "decline",
    });
    expect(getAskUserQuestionDraft("eli_1", draftSignature)).toEqual(unsentDraft);
  });

  it("leaves prompts of a session shared read-only out of bulk decline", async () => {
    renderBulkInbox({}, { permission_level: 1 });
    await screen.findAllByTestId("inbox-item");

    openBulkMenu();
    expect(await screen.findByRole("menuitem", { name: /Mark done as read/ })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: /Decline/ })).toBeNull();
  });

  it("says bulk actions cover loaded items only while more are unloaded", async () => {
    renderBulkInbox({ hasNextPage: true });
    await screen.findAllByTestId("inbox-item");

    openBulkMenu();
    expect(await screen.findByText("Loaded items only")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("menuitem", { name: /Decline awaiting responses/ }));
    expect(screen.getByRole("dialog")).toHaveTextContent("Only loaded items are included.");
  });

  it("declines a ready native prompt at its attempt and skips one already being delivered", async () => {
    vi.mocked(conversationsHook.useConversations).mockReturnValue(
      conversationsStub([conversation({ id: "sess_native", title: "Kiro Session" })]),
    );
    vi.mocked(sessionsApi.getSession).mockResolvedValue({
      pendingElicitations: [
        rawElicitation("eli_ready", "Run ls", {
          native_delivery: { state: "ready", attempt: "first" },
        }),
        rawElicitation("eli_sending", "Run pwd", {
          native_delivery: { state: "sending", attempt: "first", action: "accept" },
        }),
      ],
    } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
    renderPage();
    await screen.findAllByTestId("inbox-item");
    selectTab("Awaiting response");

    fireEvent.pointerDown(screen.getByRole("button", { name: "Inbox bulk actions" }), {
      button: 0,
    });
    fireEvent.click(await screen.findByRole("menuitem", { name: /Decline awaiting responses/ }));
    fireEvent.click(screen.getByRole("button", { name: "Decline 1" }));

    expect(sessionsApi.approve).toHaveBeenCalledOnce();
    expect(sessionsApi.approve).toHaveBeenCalledWith("sess_native", "eli_ready", {
      action: "decline",
      _meta: { native_delivery_attempt: "first" },
    });
  });
});

describe("InboxPage filter tabs", () => {
  function renderMixedInbox() {
    const approvalRow = conversation({ id: "sess_approval", title: "Approval Session" });
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([approvalRow]));
    vi.mocked(commentInboxHook.useCommentInbox).mockReturnValue(
      commentInboxStub({ items: [unseenComment()] }),
    );
    vi.mocked(sessionsApi.getSession).mockResolvedValue({
      pendingElicitations: [rawElicitation("eli_1", "Approve this?")],
    } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
    renderPage();
  }

  it("shows every kind under All, then narrows to approvals under Awaiting response", async () => {
    renderMixedInbox();
    expect(await screen.findByTestId("inbox-item")).toBeInTheDocument();
    expect(screen.getByTestId("inbox-comment")).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "All" })).toHaveAttribute("aria-selected", "true");

    selectTab("Awaiting response");
    expect(screen.getByTestId("inbox-item")).toBeInTheDocument();
    expect(screen.queryByTestId("inbox-comment")).not.toBeInTheDocument();

    // The header still totals every kind, so other tabs' contents stay visible.
    expect(screen.getByText("1 approval · 1 comment")).toBeInTheDocument();
    expect(screen.queryByRole("tab", { name: "Unread" })).toBeNull();
  });

  it("restores the persisted tab on the next visit", async () => {
    renderMixedInbox();
    await screen.findByTestId("inbox-item");
    selectTab("Awaiting response");
    expect(localStorage.getItem("omnigent:inbox-filter")).toBe("awaiting");
    cleanup();

    renderMixedInbox();
    expect(screen.getByRole("tab", { name: "Awaiting response" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(await screen.findByTestId("inbox-item")).toBeInTheDocument();
    expect(screen.queryByTestId("inbox-comment")).not.toBeInTheDocument();
  });

  it("opens on All when the removed Unread tab was the stored pick", async () => {
    localStorage.setItem("omnigent:inbox-filter", "unread");
    renderMixedInbox();
    expect(await screen.findByTestId("inbox-comment")).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "All" })).toHaveAttribute("aria-selected", "true");
  });

  it("shows a tab-specific empty state", async () => {
    renderPage();
    await screen.findByText("Nothing waiting on you");
    selectTab("Awaiting response");
    expect(screen.getByText("No approvals waiting")).toBeInTheDocument();
  });
});

it.each(
  ["success", "failure"].flatMap((outcome) =>
    [false, true].map((retryFirst) => ({ outcome, retryFirst })),
  ),
)(
  "adopts a newer Inbox attempt during a stalled POST ($outcome, retry first: $retryFirst)",
  async ({ outcome, retryFirst }) => {
    const row = conversation();
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    let delivery = { state: "ready", attempt: "first", action: "accept" };
    vi.mocked(sessionsApi.getSession).mockImplementation(
      async () =>
        ({
          pendingElicitations: [
            rawElicitation("eli_1", "Approve pwd", { native_delivery: delivery }),
          ],
        }) as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>,
    );
    const submissions: {
      resolve: (value: Awaited<ReturnType<typeof sessionsApi.approve>>) => void;
      reject: (error: Error) => void;
    }[] = [];
    vi.mocked(sessionsApi.approve).mockImplementation(
      () =>
        new Promise((resolve, reject) => {
          submissions.push({ resolve, reject });
        }),
    );
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const poll = () =>
      act(async () => {
        await queryClient.refetchQueries({ queryKey: ["inbox-elicitations"] });
      });
    saveAskUserQuestionDraft("eli_1", draftSignature, unsentDraft);
    renderPage(queryClient);
    fireEvent.click(await screen.findByRole("button", { name: "Approve" }));
    await poll();
    expect(screen.getByText("Waiting for Kiro to confirm")).toBeInTheDocument();
    delivery = { state: "unconfirmed", attempt: "second", action: "accept" };
    await poll();
    const retry = await screen.findByRole("button", { name: "Retry sending approval" });
    expect(retry).toBeEnabled();
    if (retryFirst) fireEvent.click(retry);
    await act(async () => {
      if (outcome === "failure") submissions[0]!.reject(new Error("offline"));
      else submissions[0]!.resolve({} as Awaited<ReturnType<typeof sessionsApi.approve>>);
    });
    if (!retryFirst)
      fireEvent.click(screen.getByRole("button", { name: "Retry sending approval" }));
    await poll();
    expect(screen.getByText("Waiting for Kiro to confirm")).toBeInTheDocument();
    expect(submissions).toHaveLength(2);
    expect(sessionsApi.approve).toHaveBeenLastCalledWith("sess_1", "eli_1", {
      action: "accept",
      _meta: { native_delivery_attempt: "second" },
    });
    await act(async () => {
      submissions[1]!.reject(new Error("retry failed"));
    });
    expect(await screen.findByRole("button", { name: "Retry sending approval" })).toBeEnabled();
    // Only a success for the attempt still on screen clears the draft.
    expect(getAskUserQuestionDraft("eli_1", draftSignature)).toEqual(
      outcome === "success" && !retryFirst ? undefined : unsentDraft,
    );
  },
);

it("recovers a native request after an empty snapshot without reloading", async () => {
  vi.useFakeTimers();
  const row = conversation();
  vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
  const pending = [
    rawElicitation("eli_1", "Approve pwd", {
      native_delivery: { state: "unconfirmed", attempt: "recovered", action: "accept" },
    }),
  ];
  let pendingElicitations = pending;
  vi.mocked(sessionsApi.getSession).mockImplementation(
    async () =>
      ({ pendingElicitations }) as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>,
  );
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: 30_000, refetchOnWindowFocus: false } },
  });
  // Long enough for at least one re-read at the capped back-off delay.
  const poll = () =>
    act(async () => {
      await vi.advanceTimersByTimeAsync(15_001);
    });
  try {
    await act(async () => {
      renderPage(queryClient);
    });
    await poll();
    expect(screen.getByRole("button", { name: "Retry sending approval" })).toBeVisible();
    pendingElicitations = [];
    await poll();
    expect(
      screen.queryByRole("button", { name: "Retry sending approval" }),
    ).not.toBeInTheDocument();
    pendingElicitations = pending;
    await poll();
    expect(screen.getByRole("button", { name: "Retry sending approval" })).toBeVisible();
    expect(sessionsApi.approve).not.toHaveBeenCalled();
  } finally {
    cleanup();
    queryClient.clear();
    vi.useRealTimers();
  }
});

describe("interrupted runs", () => {
  // The in-memory dismissal store outlives a test, so each test uses its own session.
  function interruptedConversation(id: string, overrides: Partial<Conversation> = {}) {
    return conversation({
      id,
      title: "Migrate tables",
      status: "idle",
      pending_elicitations_count: 0,
      permission_level: null,
      labels: { "omnigent.run_interrupted_at": "1700000200" },
      ...overrides,
    });
  }

  it("asks to resume a run a host disconnect interrupted, in place of its unread card", async () => {
    const row = unreadConversation({
      ...interruptedConversation("sess_interrupted_shown"),
      updated_at: 1_700_000_100,
    });
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    renderPage();

    const item = await screen.findByTestId("inbox-interrupted");
    expect(screen.queryByTestId("inbox-unread")).not.toBeInTheDocument();
    expect(within(item).getByText("Run interrupted")).toBeInTheDocument();
    expect(screen.getByText("1 interrupted run")).toBeInTheDocument();
    // The newest interruption opens expanded, with Resume one click away.
    expect(item).toHaveAttribute("data-expanded", "true");
    expect(within(item).getByText(/host disconnected while the agent was working/)).toBeVisible();
    expect(within(item).getByRole("link", { name: /Open session/ })).toHaveAttribute(
      "href",
      "/c/sess_interrupted_shown",
    );
    expect(within(item).getByRole("button", { name: "Resume" })).toBeEnabled();
    selectTab("Awaiting response");
    expect(screen.queryByTestId("inbox-interrupted")).toBeNull();
  });

  it("keeps the interrupted card collapsed beside a waiting approval", async () => {
    const approvalRow = conversation({ id: "sess_interrupted_tab_approval", title: "Deploy" });
    const row = interruptedConversation("sess_interrupted_unread_tab");
    vi.mocked(conversationsHook.useConversations).mockReturnValue(
      conversationsStub([approvalRow, row]),
    );
    vi.mocked(sessionsApi.getSession).mockResolvedValue({
      pendingElicitations: [rawElicitation("eli_1", "Approve this?")],
    } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
    renderPage();

    expect(await screen.findByText("Approve this?")).toBeInTheDocument();
    expect(screen.getByTestId("inbox-interrupted")).toHaveAttribute("data-expanded", "false");
  });

  it("leaves out sub-agents, running sessions, and sessions without an interruption", () => {
    vi.mocked(conversationsHook.useConversations).mockReturnValue(
      conversationsStub([
        interruptedConversation("sess_interrupted_child", { parent_session_id: "sess_parent" }),
        interruptedConversation("sess_interrupted_running", { status: "running" }),
        interruptedConversation("sess_interrupted_cleared", {
          labels: { "omnigent.run_interrupted_at": "" },
        }),
      ]),
    );
    renderPage();
    expect(screen.queryByTestId("inbox-interrupted")).toBeNull();
    expect(screen.getByText("Nothing waiting on you")).toBeInTheDocument();
  });

  it("resumes the run with the recovery prompt and drops the card", async () => {
    const toasts: unknown[] = [];
    const onToast = (e: Event) => toasts.push((e as CustomEvent).detail.content);
    window.addEventListener("omnigent:toast", onToast);
    onTestFinished(() => window.removeEventListener("omnigent:toast", onToast));
    const row = interruptedConversation("sess_interrupted_resume");
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    renderPage();

    const item = await screen.findByTestId("inbox-interrupted");
    fireEvent.click(within(item).getByRole("button", { name: "Resume" }));

    await waitFor(() => expect(screen.queryByTestId("inbox-interrupted")).toBeNull());
    expect(sessionsApi.postEvent).toHaveBeenCalledWith(
      "sess_interrupted_resume",
      {
        type: "message",
        data: {
          role: "user",
          content: [{ type: "input_text", text: RESUME_INTERRUPTED_RUN_PROMPT }],
          stable_id: expect.any(String),
        },
      },
      { holdWhenHostOffline: true },
    );
    expect(toasts).toContain("Resumed Migrate tables");
  });

  it.each([
    {
      code: sessionsApi.HOST_OFFLINE_CODE,
      message: "The host for this session is still offline, so the run can’t resume yet.",
    },
    {
      code: sessionsApi.SANDBOX_STARTING_CODE,
      message:
        "The session's sandbox is still starting, so the run can’t resume yet. Try again shortly.",
    },
  ])("keeps a refused $code card and retries under the same id", async ({ code, message }) => {
    const row = interruptedConversation("sess_interrupted_offline", { host_online: false });
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    vi.mocked(sessionsApi.postEvent).mockRejectedValueOnce(
      new sessionsApi.ApiError("Not accepted yet.", 503, code),
    );
    renderPage();

    const item = await screen.findByTestId("inbox-interrupted");
    expect(within(item).getByText(/The host is still offline/)).toBeInTheDocument();
    fireEvent.click(within(item).getByRole("button", { name: "Resume" }));
    expect(await within(item).findByRole("alert")).toHaveTextContent(message);
    expect(screen.getByTestId("inbox-interrupted")).toBeInTheDocument();

    fireEvent.click(within(item).getByRole("button", { name: "Resume" }));
    await waitFor(() => expect(screen.queryByTestId("inbox-interrupted")).toBeNull());
    const [first, second] = vi.mocked(sessionsApi.postEvent).mock.calls;
    expect(second![1]).toEqual(first![1]);
  });

  it("keeps the card and shows the reason when the session rejects the resume", async () => {
    const toasts: unknown[] = [];
    const onToast = (e: Event) => toasts.push((e as CustomEvent).detail.content);
    window.addEventListener("omnigent:toast", onToast);
    onTestFinished(() => window.removeEventListener("omnigent:toast", onToast));
    const row = interruptedConversation("sess_interrupted_rejected");
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    // The rejection arrives as the events API's wire reply, through the real adapter.
    vi.mocked(sessionsApi.postEvent).mockImplementation(actualSessionsApi.postEvent);
    vi.mocked(identityModule.authenticatedFetch).mockImplementation(async (input) =>
      String(input).endsWith("/events")
        ? new Response(
            JSON.stringify({ queued: true, rejected: true, reason: "Harness failed to start" }),
            { headers: { "Content-Type": "application/json" } },
          )
        : new Response("{}", { status: 404 }),
    );
    renderPage();

    const item = await screen.findByTestId("inbox-interrupted");
    fireEvent.click(within(item).getByRole("button", { name: "Resume" }));

    expect(await within(item).findByRole("alert")).toHaveTextContent("Harness failed to start");
    expect(screen.getByTestId("inbox-interrupted")).toBeInTheDocument();
    expect(toasts).not.toContain("Resumed Migrate tables");
  });

  it("reports a policy-denied resume, and drops that failure once a new interruption arrives", async () => {
    const row = interruptedConversation("sess_interrupted_denied");
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    vi.mocked(sessionsApi.postEvent).mockResolvedValueOnce({ queued: false, denied: true });
    const { rerenderPage } = renderPage();

    const item = await screen.findByTestId("inbox-interrupted");
    fireEvent.click(within(item).getByRole("button", { name: "Resume" }));
    expect(await within(item).findByRole("alert")).toHaveTextContent(
      "A policy blocked this message.",
    );

    vi.mocked(conversationsHook.useConversations).mockReturnValue(
      conversationsStub([{ ...row, labels: { "omnigent.run_interrupted_at": "1700000900" } }]),
    );
    rerenderPage();
    const later = await screen.findByTestId("inbox-interrupted");
    expect(within(later).queryByRole("alert")).toBeNull();
    fireEvent.click(within(later).getByRole("button", { name: "Resume" }));
    await waitFor(() => expect(screen.queryByTestId("inbox-interrupted")).toBeNull());
    // The new interruption's Resume is a new message, not a retry of the denied one.
    const [denied, fresh] = vi.mocked(sessionsApi.postEvent).mock.calls;
    expect(fresh![1].data).not.toEqual(denied![1].data);
  });

  it("dismisses one interruption, and shows a later one again", async () => {
    const row = interruptedConversation("sess_interrupted_dismiss");
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    const { rerenderPage } = renderPage();

    const item = await screen.findByTestId("inbox-interrupted");
    fireEvent.click(within(item).getByRole("button", { name: /Dismiss/ }));
    await waitFor(() => expect(screen.queryByTestId("inbox-interrupted")).toBeNull());
    expect(screen.getByText("Nothing waiting on you")).toBeInTheDocument();
    expect(sessionsApi.postEvent).not.toHaveBeenCalled();

    vi.mocked(conversationsHook.useConversations).mockReturnValue(
      conversationsStub([
        {
          ...row,
          labels: { "omnigent.run_interrupted_at": "1700000900" },
          updated_at: 1_700_000_900,
        },
      ]),
    );
    rerenderPage();
    expect(await screen.findByTestId("inbox-interrupted")).toBeInTheDocument();
  });

  it("dismisses interruptions with Mark all as read", async () => {
    const row = interruptedConversation("sess_interrupted_mark_all");
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    renderPage();

    await screen.findByTestId("inbox-interrupted");
    fireEvent.click(screen.getByRole("button", { name: /Mark all as read/ }));
    await waitFor(() => expect(screen.queryByTestId("inbox-interrupted")).toBeNull());
  });

  it("offers no Resume on a session shared read-only", async () => {
    const row = interruptedConversation("sess_interrupted_viewer", { permission_level: 1 });
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    renderPage();

    const item = await screen.findByTestId("inbox-interrupted");
    expect(within(item).queryByRole("button", { name: "Resume" })).toBeNull();
    expect(within(item).getByRole("link", { name: /Open session/ })).toBeInTheDocument();
  });
});

describe("automation failures", () => {
  it.each([false, true])(
    "renders and dismisses failures with task details enabled=%s",
    (taskDetailsEnabled) => {
      const markRead = vi.fn();
      vi.mocked(automationInboxHook.useAutomationInbox).mockReturnValue(
        automationInboxStub({
          markRead,
          items: [
            {
              taskId: "task",
              taskName: "Daily report",
              runId: "run",
              scheduledAt: 1_700_000_000,
              finishedAt: 1_700_000_010,
              errorCode: "host_offline",
            },
          ],
        }),
      );
      renderPage(undefined, taskDetailsEnabled);
      fireEvent.click(screen.getByRole("button", { name: /Automation failed.*Daily report/ }));
      expect(screen.getByText("Host · The host was offline.")).toBeInTheDocument();
      expect(screen.getByRole("link", { name: /Open automation/ })).toHaveAttribute(
        "href",
        taskDetailsEnabled ? "/tasks/task" : "/tasks",
      );
      fireEvent.click(screen.getByRole("button", { name: "Mark as read" }));
      expect(markRead).toHaveBeenCalledWith("run");
      selectTab("Awaiting response");
      expect(screen.queryByTestId("inbox-automation-item")).toBeNull();
      selectTab("All");
      expect(screen.getByTestId("inbox-automation-item")).toBeInTheDocument();
    },
  );

  it.each(["loading", "error", "continuation"])("renders an independent %s feed state", (state) => {
    const fetchNextPage = vi.fn();
    const refetch = vi.fn();
    vi.mocked(automationInboxHook.useAutomationInbox).mockReturnValue(
      automationInboxStub({
        hasNextPage: state === "continuation",
        fetchNextPage,
        isLoading: state === "loading",
        isError: state === "error",
        refetch,
      }),
    );
    renderPage();
    if (state === "loading") {
      expect(screen.getByText("Loading inbox…")).toBeInTheDocument();
      expect(screen.queryByRole("alert")).toBeNull();
    } else if (state === "error") {
      expect(screen.getByRole("alert")).toHaveTextContent("Couldn’t load automation failures.");
      fireEvent.click(screen.getByRole("button", { name: "Retry automations" }));
      expect(refetch).toHaveBeenCalledOnce();
    } else {
      expect(screen.queryByRole("alert")).toBeNull();
      expect(screen.getByText("Nothing waiting in the loaded items")).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "Check more automations" }));
      expect(fetchNextPage).toHaveBeenCalledOnce();
    }
    if (state !== "continuation") expect(screen.queryByText(/Nothing waiting/)).toBeNull();
  });
});

describe("agent suggestions", () => {
  function suggestion(overrides: Partial<Suggestion> = {}): Suggestion {
    return {
      id: "sug_1",
      kind: "followup",
      title: "Ramp up the flag",
      bodyMd: "The PR merged yesterday.",
      links: [
        { type: "pr", ref: "https://github.com/acme/app/pull/7", label: "PR 7" },
        { type: "session", ref: "sess_src" },
      ],
      actions: [
        { label: "Ramp to 50%", prompt: "Ramp the flag to 50%" },
        { label: "Check metrics", prompt: "Check the flag's metrics" },
      ],
      media: [],
      sourceSessionId: "sess_src",
      agentId: "agent_advisor",
      status: "unread",
      resolution: "none",
      createdAt: 1_700_000_000,
      ...overrides,
    };
  }

  function stub(overrides: Record<string, unknown>) {
    vi.mocked(proactiveInboxHook.useProactiveInbox).mockReturnValue(proactiveInboxStub(overrides));
  }

  it("summarizes listed suggestions, so one read suggestion is counted like it is shown", () => {
    stub({ items: [suggestion({ status: "read" })], unreadCount: 0 });
    renderPage();
    expect(screen.getByText(/1 suggestion\b/)).toBeInTheDocument();
    expect(screen.queryByText(/unread/)).toBeNull();
    cleanup();

    stub({ items: [suggestion(), suggestion({ id: "sug_2" })], unreadCount: 2 });
    renderPage();
    expect(screen.getByText(/2 suggestions \(2 unread\)/)).toBeInTheDocument();
  });

  it("marks a suggestion read on expand and shows its evidence", () => {
    const update = vi.fn().mockResolvedValue(true);
    stub({ items: [suggestion()], unreadCount: 1, update });
    renderPage();

    fireEvent.click(
      screen.getByRole("button", { name: /Omni Advisor · Suggested follow-up.*Ramp up the flag/ }),
    );

    expect(update).toHaveBeenCalledWith("sug_1", { status: "read" });
    expect(screen.getByRole("link", { name: "PR 7" })).toHaveAttribute(
      "href",
      "https://github.com/acme/app/pull/7",
    );
    expect(screen.getByRole("link", { name: "Open session" })).toHaveAttribute(
      "href",
      "/c/sess_src",
    );
  });

  it("lists a suggestion's links under Source", () => {
    stub({ items: [suggestion()], unreadCount: 1 });
    renderPage();

    fireEvent.click(
      screen.getByRole("button", { name: /Omni Advisor · Suggested follow-up.*Ramp up the flag/ }),
    );

    const source = screen.getByRole("region", { name: "Source" });
    expect(within(source).getByRole("link", { name: "PR 7" })).toBeInTheDocument();
  });

  it("filters to Omni Advisor suggestions only", () => {
    stub({ items: [suggestion()], unreadCount: 1 });
    renderPage();

    selectTab("Omni Advisor");

    expect(
      screen.getByRole("button", { name: /Omni Advisor · Suggested follow-up.*Ramp up the flag/ }),
    ).toBeInTheDocument();
    expect(vi.mocked(proactiveInboxHook.useProactiveInbox).mock.lastCall?.[1]).toEqual([
      "unread",
      "read",
    ]);
    stub({ items: [] });
    selectTab("All");
    selectTab("Omni Advisor");
    expect(screen.getByText("No suggestions from Omni Advisor")).toBeInTheDocument();
  });

  it("names the session behind another agent's item and keeps it off the Omni Advisor tab", () => {
    advisor.settings = { enabled: true, agent_id: "agent_advisor" };
    const other = suggestion({
      id: "sug_2",
      title: "Check the deploy",
      agentId: "agent_other",
      sourceSessionId: "sess_other",
      createdAt: 1_700_000_100,
    });
    stub({ items: [other, suggestion()], unreadCount: 2 });
    renderPage();

    expect(
      screen.getByRole("button", { name: /Omni Advisor · Suggested follow-up.*Ramp up the flag/ }),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Suggested follow-up.*Check the deploy/ }));
    const origin = screen.getByTestId("inbox-suggestion-origin");
    expect(within(origin).getByRole("link", { name: "its session" })).toHaveAttribute(
      "href",
      "/c/sess_other",
    );

    selectTab("Omni Advisor");
    expect(screen.queryByRole("button", { name: /Check the deploy/ })).toBeNull();
    expect(
      screen.getByRole("button", { name: /Omni Advisor · Suggested follow-up.*Ramp up the flag/ }),
    ).toBeInTheDocument();
  });

  it("shows other agents' items where the deployment does not offer Omni Advisor", () => {
    advisor.available = false;
    stub({ items: [suggestion({ agentId: "agent_other" })], unreadCount: 1 });
    renderPage();

    expect(screen.queryByRole("tab", { name: "Omni Advisor" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Suggested follow-up.*Ramp up the flag/ }));
    expect(screen.getByTestId("inbox-suggestion-origin")).toHaveTextContent("Posted from");
  });

  it("has no Omni Advisor tab while it is off for the viewer", () => {
    window.localStorage.setItem("omnigent:inbox-filter", "advisor");
    advisor.settings = { enabled: false };
    renderPage();

    expect(screen.queryByRole("tab", { name: "Omni Advisor" })).toBeNull();
    expect(screen.getByRole("tab", { name: "All" })).toHaveAttribute("aria-selected", "true");
  });

  it("drops an expanded suggestion once Omni Advisor is turned off", () => {
    stub({ items: [suggestion()], unreadCount: 1 });
    renderPage();
    fireEvent.click(
      screen.getByRole("button", { name: /Omni Advisor · Suggested follow-up.*Ramp up the flag/ }),
    );
    expect(screen.getByRole("region", { name: "Source" })).toBeInTheDocument();

    // Another client turned the agent off; the next settings refresh disables the hook.
    advisor.settings = { enabled: false };
    stub({ items: [], enabled: false });
    selectTab("Awaiting response");
    selectTab("All");

    expect(screen.queryByText("Ramp up the flag")).toBeNull();
  });

  it("shows a suggestion load failure instead of an empty Inbox", () => {
    const refetch = vi.fn();
    stub({ isError: true, refetch });
    renderPage();

    expect(screen.getByRole("alert")).toHaveTextContent("Couldn’t load suggestions.");
    expect(screen.queryByText("Nothing waiting on you")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Retry suggestions" }));
    expect(refetch).toHaveBeenCalledOnce();
  });

  it("does not show the Omni Advisor tab while the settings are unknown, unless it was selected", () => {
    advisor.settings = undefined;
    stub({ items: [], enabled: true });
    renderPage();
    expect(screen.queryByRole("tab", { name: "Omni Advisor" })).toBeNull();
    // Other agents' items do not wait on Omni Advisor's settings.
    expect(screen.queryByText("Loading inbox…")).toBeNull();
  });

  it("keeps loading while the Omni Advisor settings are unknown", () => {
    window.localStorage.setItem("omnigent:inbox-filter", "advisor");
    advisor.settings = undefined;
    stub({ items: [], enabled: false });
    renderPage();

    expect(screen.getByRole("tab", { name: "Omni Advisor" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(screen.getByText("Loading inbox…")).toBeInTheDocument();
    expect(screen.queryByText("No suggestions from Omni Advisor")).toBeNull();
  });

  it("shows a settings load failure instead of an empty Omni Advisor tab", () => {
    window.localStorage.setItem("omnigent:inbox-filter", "advisor");
    advisor.settings = undefined;
    advisor.failed = true;
    stub({ items: [], enabled: false });
    renderPage();

    expect(screen.getByRole("alert")).toHaveTextContent("Couldn’t load Omni Advisor settings");
    expect(screen.queryByText("No suggestions from Omni Advisor")).toBeNull();
    expect(screen.queryByText("Loading inbox…")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Retry settings" }));
    expect(advisor.refetch).toHaveBeenCalledOnce();
  });

  it("keeps showing suggestions when a settings refetch fails but the settings are cached", () => {
    window.localStorage.setItem("omnigent:inbox-filter", "advisor");
    advisor.failed = true;
    stub({ items: [suggestion()], unreadCount: 1 });
    renderPage();

    expect(screen.getByTestId("inbox-suggestion")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByRole("button", { name: "Retry settings" })).toBeNull();
  });

  it("takes an agent action and opens the composer with its prompt", () => {
    const update = vi.fn().mockResolvedValue(true);
    stub({ items: [suggestion({ status: "read" })], update });
    renderPage();

    fireEvent.click(
      screen.getByRole("button", { name: /Omni Advisor · Suggested follow-up.*Ramp up the flag/ }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Check metrics" }));

    expect(update).toHaveBeenCalledWith("sug_1", {
      resolution: "action_taken",
      resolutionAction: 1,
    });
    const token = new URLSearchParams(lastLocation.search).get(NEW_SESSION_HANDOFF_PARAM);
    expect(lastLocation.pathname).toBe("/");
    expect(peekNewSessionHandoff(token)).toEqual({ text: "Check the flag's metrics", files: [] });
  });

  // Real item ids are 32 hex, which the reply derives its stable id from.
  const REPLY_ITEM_ID = "0123456789abcdef0123456789abcdef";
  describe("reply actions", () => {
    let view: ReturnType<typeof renderPage> | undefined;
    const replyActions = [
      {
        label: "Approve",
        prompt: "Yes, go ahead with the rollout",
        target: "source_session" as const,
      },
      { label: "Hold off", prompt: "Wait until Monday", target: "source_session" as const },
      { label: "Separate", prompt: "Look at the dashboards" },
    ];
    const replyItem = (overrides: Partial<Suggestion> = {}) =>
      suggestion({
        id: REPLY_ITEM_ID,
        agentId: "agent_other",
        status: "read",
        actions: replyActions,
        ...overrides,
      });
    const respond = (status: number, body: unknown) => () =>
      Promise.resolve(
        new Response(JSON.stringify(body), {
          status,
          headers: { "Content-Type": "application/json" },
        }),
      );
    const accepted = respond(200, { queued: true });
    /** Each events POST the page sent to a session, and the answers queued for the next ones. */
    let posts: { sessionId: string; text: string; stableId: string }[] = [];
    let answers: (() => Promise<Response>)[] = [];
    const installEvents = () => {
      posts = [];
      answers = [];
      vi.mocked(sessionsApi.postEvent).mockImplementation(actualSessionsApi.postEvent);
      const fakeServer = vi.mocked(identityModule.authenticatedFetch).getMockImplementation()!;
      vi.mocked(identityModule.authenticatedFetch).mockImplementation(async (input, init) => {
        const sent = String(input).match(/^\/v1\/sessions\/([^/]+)\/events$/);
        if (!sent || init?.method !== "POST") return fakeServer(input, init);
        const { data } = JSON.parse(String(init.body)) as {
          data: { content: { text: string }[]; stable_id: string };
        };
        posts.push({
          sessionId: decodeURIComponent(sent[1]!),
          text: data.content[0]!.text,
          stableId: data.stable_id,
        });
        return (answers.shift() ?? accepted)();
      });
    };
    /** Run the real Inbox hook against a fake server holding *items*. */
    const useReplyPage = (items: Suggestion[] = [replyItem()], queryClient?: QueryClient) => {
      useRealProactiveInbox();
      vi.mocked(conversationsHook.useConversations).mockReturnValue(
        conversationsStub([
          conversation({ id: "sess_src", title: "Flag rollout", status: "idle" }),
        ]),
      );
      const fake = fakeSuggestionServer(items, identityModule.authenticatedFetch);
      installEvents();
      view = renderPage(queryClient, false, {}, { inbox_items_available: true });
      return fake;
    };
    /** Leave the Inbox and come back: the same client, or a new one for a full reload. */
    const remount = (queryClient: QueryClient) => {
      view!.unmount();
      view = renderPage(queryClient, false, {}, { inbox_items_available: true });
    };
    const newQueryClient = () => new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const openCard = async () => {
      await screen.findByTestId("inbox-suggestion");
      fireEvent.click(screen.getByRole("button", { name: /Ramp up the flag/ }));
    };
    const closed = (index: number) => ({
      id: REPLY_ITEM_ID,
      body: { resolution: "action_taken", resolution_action: index },
    });
    const toastsDuringTest = () => {
      const toasts: unknown[] = [];
      const onToast = (e: Event) => toasts.push((e as CustomEvent).detail.content);
      window.addEventListener("omnigent:toast", onToast);
      onTestFinished(() => window.removeEventListener("omnigent:toast", onToast));
      return toasts;
    };
    const handoffText = () =>
      peekNewSessionHandoff(new URLSearchParams(lastLocation.search).get(NEW_SESSION_HANDOFF_PARAM))
        ?.text;
    beforeEach(() => {
      window.localStorage.clear();
    });

    it("shows what each reply sends before any click, and keeps a new-session action on the composer", async () => {
      const fake = useReplyPage();
      await openCard();

      const replies = screen.getByTestId("inbox-suggestion-replies");
      expect(replies).toHaveTextContent("Sent as your message to Flag rollout");
      expect(replies).toHaveTextContent("Yes, go ahead with the rollout");
      expect(replies).toHaveTextContent("Wait until Monday");
      // A new-session action sends nothing, so its prompt isn't listed.
      expect(replies).not.toHaveTextContent("Look at the dashboards");
      expect(screen.getByRole("button", { name: "Approve" })).toHaveAccessibleDescription(
        "Yes, go ahead with the rollout",
      );

      fireEvent.click(screen.getByRole("button", { name: "Separate" }));
      await waitFor(() => expect(fake.patches).toEqual([closed(2)]));
      expect(handoffText()).toBe("Look at the dashboards");
      expect(posts).toEqual([]);
    });

    it("sends the prompt in place, then resolves the item and toasts", async () => {
      const toasts = toastsDuringTest();
      const fake = useReplyPage();
      await openCard();

      fireEvent.click(screen.getByRole("button", { name: "Hold off" }));

      await waitFor(() => expect(screen.queryByTestId("inbox-suggestion")).toBeNull());
      expect(fake.patches).toEqual([closed(1)]);
      expect(fake.state.get(REPLY_ITEM_ID)).toMatchObject({ status: "done" });
      expect(posts).toEqual([
        { sessionId: "sess_src", text: "Wait until Monday", stableId: expect.any(String) },
      ]);
      expect(toasts).toContain("Sent to Flag rollout");
      // Never navigates: the router stays where it started, with no composer handoff.
      expect(lastLocation.pathname).toBe("/");
      expect(handoffText()).toBeUndefined();
    });

    it("resolves only after the send is accepted, and sends once on a double click", async () => {
      let accept: () => void = () => {};
      const fake = useReplyPage();
      answers.push(
        () =>
          new Promise<Response>((resolve) => {
            accept = () => void accepted().then(resolve);
          }),
      );
      await openCard();

      const approve = screen.getByRole("button", { name: "Approve" });
      fireEvent.click(approve);
      fireEvent.click(approve);
      fireEvent.click(screen.getByRole("button", { name: "Hold off" }));

      expect(posts).toHaveLength(1);
      expect(fake.patches).toEqual([]);
      expect(screen.getByTestId("inbox-suggestion")).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Approve" })).toBeDisabled();
      expect(screen.getByRole("button", { name: "Hold off" })).toBeDisabled();
      expect(screen.getByRole("button", { name: "Dismiss" })).toBeDisabled();

      accept();
      await waitFor(() => expect(screen.queryByTestId("inbox-suggestion")).toBeNull());
      expect(fake.patches).toEqual([closed(0)]);
    });

    it("keeps the card with the reason on failure, and a retry reuses the stable id", async () => {
      const toasts = toastsDuringTest();
      const fake = useReplyPage();
      answers.push(
        respond(503, { error: { code: "host_offline", message: "Not accepted yet." } }),
        respond(404, { error: { code: "not_found", message: "Session not found" } }),
        // Accepted by the server, but the session failed to start and won't run it.
        respond(200, { queued: true, rejected: true, reason: "Harness failed to start" }),
      );
      await openCard();

      fireEvent.click(screen.getByRole("button", { name: "Approve" }));
      expect(await screen.findByRole("alert")).toHaveTextContent(
        "The host for that session is still offline",
      );
      expect(fake.patches).toEqual([]);
      expect(screen.getByRole("button", { name: "Approve" })).toBeEnabled();

      fireEvent.click(screen.getByRole("button", { name: "Approve" }));
      await waitFor(() =>
        expect(screen.getByRole("alert")).toHaveTextContent(
          "That session was deleted or you can no longer reply to it.",
        ),
      );
      fireEvent.click(screen.getByRole("button", { name: "Approve" }));
      await waitFor(() =>
        expect(screen.getByRole("alert")).toHaveTextContent("Harness failed to start"),
      );
      expect(fake.patches).toEqual([]);
      expect(toasts).not.toContain("Sent to Flag rollout");
      expect(screen.getByTestId("inbox-suggestion")).toBeInTheDocument();

      fireEvent.click(screen.getByRole("button", { name: "Approve" }));
      await waitFor(() => expect(screen.queryByTestId("inbox-suggestion")).toBeNull());
      expect(posts).toHaveLength(4);
      expect(new Set(posts.map((post) => post.stableId)).size).toBe(1);
      expect(fake.patches).toHaveLength(1);
    });

    it("keeps each action's stable id however many other sends failed in between", async () => {
      const fake = useReplyPage();
      answers.push(respond(500, { error: { message: "response lost" } }), respond(500, {}));
      await openCard();

      fireEvent.click(screen.getByRole("button", { name: "Approve" }));
      await screen.findByRole("alert");
      fireEvent.click(screen.getByRole("button", { name: "Hold off" }));
      await waitFor(() => expect(posts).toHaveLength(2));
      await waitFor(() => expect(screen.getByRole("button", { name: "Approve" })).toBeEnabled());
      fireEvent.click(screen.getByRole("button", { name: "Approve" }));

      await waitFor(() => expect(screen.queryByTestId("inbox-suggestion")).toBeNull());
      const [a1, b, a2] = posts;
      expect([a1!.text, b!.text, a2!.text]).toEqual([
        "Yes, go ahead with the rollout",
        "Wait until Monday",
        "Yes, go ahead with the rollout",
      ]);
      expect(b!.stableId).not.toEqual(a1!.stableId);
      expect(a2!.stableId).toEqual(a1!.stableId);
      expect(fake.patches).toEqual([closed(0)]);
    });

    it("never resends a delivered reply when closing the item fails", async () => {
      const toasts = toastsDuringTest();
      const fake = useReplyPage();
      await openCard();
      // The close PATCH fails at the HTTP boundary once.
      fake.failures.patch = 1;

      fireEvent.click(screen.getByRole("button", { name: "Approve" }));

      expect(await screen.findByRole("alert")).toHaveTextContent("Your reply was sent, but");
      expect(fake.patches).toEqual([]);
      // The other reply can't go out by accident; Dismiss still works.
      expect(screen.getByRole("button", { name: "Hold off" })).toBeDisabled();
      expect(screen.getByRole("button", { name: "Dismiss" })).toBeEnabled();

      fireEvent.click(screen.getByRole("button", { name: "Approve" }));
      await waitFor(() => expect(screen.queryByTestId("inbox-suggestion")).toBeNull());
      expect(fake.patches).toEqual([closed(0)]);
      expect(posts).toHaveLength(1);
      expect(toasts.filter((text) => text === "Sent to Flag rollout")).toHaveLength(1);
    });

    it("stays close-only after a full reload, even from a new client", async () => {
      const first = newQueryClient();
      const fake = useReplyPage(undefined, first);
      await openCard();
      fake.failures.patch = 1;
      fireEvent.click(screen.getByRole("button", { name: "Approve" }));
      expect(await screen.findByRole("alert")).toHaveTextContent("Your reply was sent, but");

      // A reload drops every in-memory client; only storage remembers the delivery.
      remount(newQueryClient());
      await openCard();

      expect(screen.getByRole("alert")).toHaveTextContent("Your reply was sent, but");
      expect(screen.getByRole("button", { name: "Hold off" })).toBeDisabled();
      fireEvent.click(screen.getByRole("button", { name: "Approve" }));
      await waitFor(() => expect(screen.queryByTestId("inbox-suggestion")).toBeNull());
      expect(posts).toHaveLength(1);
      expect(fake.patches).toEqual([closed(0)]);
      expect(window.localStorage.getItem("omnigent:inbox-reply-delivered")).toBe("[]");
    });

    it("finishes a send that is still running when the Inbox is left, without a second send", async () => {
      let accept: () => void = () => {};
      const queryClient = newQueryClient();
      const fake = useReplyPage(undefined, queryClient);
      answers.push(
        () =>
          new Promise<Response>((resolve) => {
            accept = () => void accepted().then(resolve);
          }),
      );
      await openCard();
      fireEvent.click(screen.getByRole("button", { name: "Approve" }));

      remount(queryClient);
      await openCard();
      expect(screen.getByRole("button", { name: "Approve" })).toBeDisabled();
      fireEvent.click(screen.getByRole("button", { name: "Approve" }));
      expect(posts).toHaveLength(1);

      accept();
      await waitFor(() => expect(screen.queryByTestId("inbox-suggestion")).toBeNull());
      expect(posts).toHaveLength(1);
      expect(fake.patches).toEqual([closed(0)]);
    });

    it("sends a reply under the same stable id from a fresh page", async () => {
      useReplyPage();
      answers.push(respond(500, { error: { message: "response lost" } }));
      await openCard();
      fireEvent.click(screen.getByRole("button", { name: "Approve" }));
      await screen.findByRole("alert");

      remount(newQueryClient());
      await openCard();
      fireEvent.click(screen.getByRole("button", { name: "Approve" }));

      await waitFor(() => expect(screen.queryByTestId("inbox-suggestion")).toBeNull());
      expect(posts[1]!.stableId).toMatch(/^[0-9a-f]{32}$/);
      expect(posts[1]!.stableId).toEqual(posts[0]!.stableId);
    });

    it("clears the delivered marker when the item is dismissed instead", async () => {
      const fake = useReplyPage();
      await openCard();
      fake.failures.patch = 1;
      fireEvent.click(screen.getByRole("button", { name: "Approve" }));
      await screen.findByRole("alert");
      expect(window.localStorage.getItem("omnigent:inbox-reply-delivered")).toContain(
        REPLY_ITEM_ID,
      );

      fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));

      await waitFor(() => expect(screen.queryByTestId("inbox-suggestion")).toBeNull());
      await waitFor(() =>
        expect(window.localStorage.getItem("omnigent:inbox-reply-delivered")).toBe("[]"),
      );
    });
  });

  it("dismisses at once from the plain Dismiss half of the split button", async () => {
    const events: OmnigentAnalyticsEvent[] = [];
    setOmnigentHostConfig({ analytics: (event) => events.push(event) });
    useRealProactiveInbox();
    const fake = fakeSuggestionServer(
      [suggestion({ status: "read" })],
      identityModule.authenticatedFetch,
    );
    renderPage(undefined, false, {}, { inbox_items_available: true });
    await screen.findByTestId("inbox-suggestion");
    fireEvent.click(
      screen.getByRole("button", { name: /Omni Advisor · Suggested follow-up.*Ramp up the flag/ }),
    );

    // The card leaves at once, before its PATCH answers.
    fake.holdNextPatch();
    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    await waitFor(() => expect(screen.queryByTestId("inbox-suggestion")).toBeNull());
    expect(fake.patches).toEqual([]);

    fake.releaseHeldPatches();
    await waitFor(() =>
      expect(fake.patches).toEqual([{ id: "sug_1", body: { resolution: "not_now" } }]),
    );
    expect(screen.queryByTestId("inbox-suggestion")).toBeNull();
    expect(fake.state.get("sug_1")).toMatchObject({ status: "dismissed" });
    // The plain click reports no dismissal reason.
    const dismissClicks = events.filter(
      (event) => event.type === "click" && event.componentId.startsWith("inbox.suggestion.dismiss"),
    );
    expect(dismissClicks).toEqual([
      { type: "click", componentId: "inbox.suggestion.dismiss", componentKind: "button" },
    ]);
  });

  it("dismisses with a reason from the menu", async () => {
    const events: OmnigentAnalyticsEvent[] = [];
    setOmnigentHostConfig({ analytics: (event) => events.push(event) });
    useRealProactiveInbox();
    const fake = fakeSuggestionServer(
      [suggestion({ status: "read" })],
      identityModule.authenticatedFetch,
    );
    renderPage(undefined, false, {}, { inbox_items_available: true });
    await screen.findByTestId("inbox-suggestion");
    fireEvent.click(
      screen.getByRole("button", { name: /Omni Advisor · Suggested follow-up.*Ramp up the flag/ }),
    );
    fireEvent.pointerDown(screen.getByRole("button", { name: "More dismiss options" }), {
      button: 0,
      ctrlKey: false,
    });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Useful, no action needed" }));

    await waitFor(() => expect(screen.queryByTestId("inbox-suggestion")).toBeNull());
    expect(fake.patches).toEqual([{ id: "sug_1", body: { resolution: "useful" } }]);
    expect(fake.state.get("sug_1")).toMatchObject({ status: "dismissed" });
    // A menu choice reports its reason.
    expect(events).toContainEqual({
      type: "click",
      componentId: "inbox.suggestion.dismiss.useful",
      componentKind: "button",
    });
  });

  it("offers the next page of suggestions", () => {
    const fetchNextPage = vi.fn();
    stub({ items: [suggestion({ status: "read" })], hasNextPage: true, fetchNextPage });
    renderPage();

    fireEvent.click(screen.getByRole("button", { name: "Load more suggestions" }));

    expect(fetchNextPage).toHaveBeenCalledOnce();
  });

  it("keeps suggestions off the Awaiting response tab", () => {
    stub({ items: [suggestion()] });
    renderPage();

    selectTab("Awaiting response");
    expect(screen.queryByTestId("inbox-suggestion")).toBeNull();
  });
});

describe("InboxPage mark all as read", () => {
  function suggestionItem(overrides: Partial<Suggestion>): Suggestion {
    return {
      id: "sug_unread",
      kind: "followup",
      title: "Ramp up the flag",
      bodyMd: "",
      links: [],
      actions: [],
      media: [],
      sourceSessionId: "sess_src",
      agentId: "agent_advisor",
      status: "unread",
      resolution: "none",
      createdAt: 1_700_000_000,
      ...overrides,
    };
  }

  type FakeServer = ReturnType<typeof fakeSuggestionServer>;

  /** Render on a fake suggestion server with the given server capabilities.
   *  Call `useRealProactiveInbox()` first: the journeys run the real hook. */
  function renderWithSuggestions(
    records: Suggestion[],
    capabilities: Record<string, unknown>,
    options: { pageSize?: number; markReadLimit?: number } = {},
  ) {
    const fake = fakeSuggestionServer(records, identityModule.authenticatedFetch, options);
    renderPage(undefined, false, {}, { inbox_items_available: true, ...capabilities });
    return fake;
  }

  function toastRecorder() {
    const toasts: unknown[] = [];
    const onToast = (e: Event) => toasts.push((e as CustomEvent).detail.content);
    window.addEventListener("omnigent:toast", onToast);
    onTestFinished(() => window.removeEventListener("omnigent:toast", onToast));
    return toasts;
  }

  it("keeps Mark all as read up for unloaded unread suggestions in dismiss mode", async () => {
    // WHY: the server's unread total covers the pages past the loaded ones at
    // every capability level. Dismissing the loaded suggestion optimistically
    // empties the tab, and the bulk action must stay available for the
    // unloaded unread ones while the PATCH and refresh are pending.
    useRealProactiveInbox();
    const fake = renderWithSuggestions(
      [
        suggestionItem({ id: "sug_loaded", createdAt: 2 }),
        suggestionItem({ id: "sug_unloaded", createdAt: 1 }),
      ],
      { inbox_dismiss_all: true },
      { pageSize: 1 },
    );
    await screen.findAllByTestId("inbox-suggestion");
    expect(screen.getByRole("button", { name: "Mark all as read" })).toBeInTheDocument();

    // Dismiss the loaded card and hold its PATCH: the card leaves at once and
    // nothing else is listed, yet the unloaded unread item keeps the action up.
    fireEvent.click(
      screen.getByRole("button", { name: /Omni Advisor · Suggested follow-up.*Ramp up the flag/ }),
    );
    fake.holdNextPatch();
    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    await waitFor(() => expect(screen.queryByTestId("inbox-suggestion")).toBeNull());
    expect(screen.getByRole("button", { name: "Mark all as read" })).toBeInTheDocument();

    // Clicking it dismisses the unloaded item too.
    fireEvent.click(screen.getByRole("button", { name: "Mark all as read" }));
    fake.releaseHeldPatches();
    await waitFor(() =>
      expect(fake.state.get("sug_unloaded")).toMatchObject({
        status: "dismissed",
        resolution: "not_now",
      }),
    );
  });

  it("clears every unread kind in one click and leaves approvals and sessions alone", async () => {
    // WHY: each kind keeps its own read state; one click must reach all of them.
    // An unread session isn't listed, so its sidebar dot is not the Inbox's to clear.
    // The suggestion and comment outcomes run real logic; the automation part
    // is checked as a call on the automation hook's stand-in, not through the
    // real automation marking.
    const unread = unreadConversation();
    const approval = conversation({ id: "sess_approval", title: "Approval Session" });
    vi.mocked(conversationsHook.useConversations).mockReturnValue(
      conversationsStub([unread, approval]),
    );
    vi.mocked(sessionsApi.getSession).mockResolvedValue({
      pendingElicitations: [rawElicitation("eli_1", "Run the migration?")],
    } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
    vi.mocked(commentInboxHook.useCommentInbox).mockReturnValue(
      commentInboxStub({ items: [unseenComment()] }),
    );
    const markRead = vi.fn();
    vi.mocked(automationInboxHook.useAutomationInbox).mockReturnValue(
      automationInboxStub({
        markRead,
        items: [
          {
            taskId: "task",
            taskName: "Daily report",
            runId: "run",
            scheduledAt: 1_700_000_000,
            finishedAt: 1_700_000_010,
            errorCode: "host_offline",
          },
        ],
      }),
    );
    useRealProactiveInbox();
    const fake = renderWithSuggestions(
      [suggestionItem({ id: "sug_open" }), suggestionItem({ id: "sug_expanded", status: "read" })],
      { inbox_dismiss_all: true },
    );
    await screen.findByTestId("inbox-comment");
    await waitFor(() => expect(screen.getAllByTestId("inbox-suggestion")).toHaveLength(2));
    expect(screen.queryByTestId("inbox-unread")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Mark all as read" }));

    expect(getSeenCommentIds().has("cm_1")).toBe(true);
    expect(isConversationUnseen(unread.id, unread.updated_at, unread.status)).toBe(true);
    expect(markRead).toHaveBeenCalledWith("run");
    // The batch dismisses every open suggestion, unread and read alike.
    await waitFor(() =>
      expect(fake.requests.some((request) => request.url.endsWith("/mark-read"))).toBe(true),
    );
    const batch = fake.requests.find((request) => request.url.endsWith("/mark-read"));
    expect(batch?.body).toEqual({ dismiss: true });
    await waitFor(() => expect(screen.queryByTestId("inbox-suggestion")).toBeNull());
    expect(fake.state.get("sug_open")).toMatchObject({ status: "dismissed" });
    expect(fake.state.get("sug_expanded")).toMatchObject({ status: "dismissed" });
    expect(await screen.findByTestId("inbox-item")).toBeInTheDocument();
  });

  it("on the advisor tab scopes the batch to that agent's items", async () => {
    useRealProactiveInbox();
    const fake = renderWithSuggestions(
      [
        suggestionItem({ id: "sug_advisor" }),
        suggestionItem({ id: "sug_other", agentId: "agent_other", title: "Other agent" }),
      ],
      { inbox_dismiss_all: true },
    );
    await waitFor(() => expect(screen.getAllByTestId("inbox-suggestion")).toHaveLength(2));
    selectTab("Omni Advisor");

    fireEvent.click(screen.getByRole("button", { name: "Mark all as read" }));

    await waitFor(() =>
      expect(fake.requests.some((request) => request.url.endsWith("/mark-read"))).toBe(true),
    );
    const batch = fake.requests.find((request) => request.url.endsWith("/mark-read"));
    expect(batch?.body).toEqual({ agent_id: "agent_advisor", dismiss: true });
    expect(fake.state.get("sug_advisor")).toMatchObject({ status: "dismissed" });
    expect(fake.state.get("sug_other")).toMatchObject({ status: "unread" });
    // Back on All, the other agent's item is still listed.
    selectTab("All");
    expect(await screen.findByTestId("inbox-suggestion")).toHaveTextContent("Other agent");
  });

  it("falls back to marking the batch read when the server cannot dismiss", async () => {
    // WHY: the loaded suggestions are read but open, and older unloaded ones
    // are unread — the header must still offer the batch-read fallback.
    useRealProactiveInbox();
    const fake = renderWithSuggestions(
      [
        suggestionItem({ id: "sug_read_a", status: "read", createdAt: 104 }),
        suggestionItem({ id: "sug_read_b", status: "read", createdAt: 103 }),
        suggestionItem({ id: "sug_unread_a", createdAt: 102 }),
        suggestionItem({ id: "sug_unread_b", createdAt: 101 }),
      ],
      { inbox_mark_all_read: true },
      { pageSize: 2 },
    );
    await waitFor(() => expect(screen.getAllByTestId("inbox-suggestion")).toHaveLength(2));
    expect(screen.getByRole("button", { name: "Mark all as read" })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Mark all as read" }));

    await waitFor(() =>
      expect(fake.requests.some((request) => request.url.endsWith("/mark-read"))).toBe(true),
    );
    const batch = fake.requests.find((request) => request.url.endsWith("/mark-read"));
    // Never a dismissal on a server that cannot do it open-only.
    expect(batch?.body).toEqual({});
    expect(fake.state.get("sug_unread_a")).toMatchObject({ status: "read" });
    expect(fake.state.get("sug_unread_b")).toMatchObject({ status: "read" });
    // The loaded read-open cards stay listed; the unloaded ones were never rendered.
    await waitFor(() => expect(screen.getAllByTestId("inbox-suggestion")).toHaveLength(2));
  });

  it("downgrades to mark-read when an older server rejects the dismissal field", async () => {
    // WHY: in a rolling deploy (or rollback) /v1/info can reach a newer
    // replica while the POST reaches an older one that rejects `dismiss` with
    // a 422. The batch must restart without the dismissal cursor and finish
    // over mark-read, leaving items read rather than dismissing them.
    useRealProactiveInbox();
    const fake = fakeSuggestionServer(
      [suggestionItem({ id: "sug_open" }), suggestionItem({ id: "sug_second" })],
      identityModule.authenticatedFetch,
    );
    fake.rejectDismissBatch();
    renderPage(
      undefined,
      false,
      {},
      { inbox_items_available: true, inbox_dismiss_all: true, inbox_mark_all_read: true },
    );
    await waitFor(() => expect(screen.getAllByTestId("inbox-suggestion")).toHaveLength(2));

    fireEvent.click(screen.getByRole("button", { name: "Mark all as read" }));

    // The dismissed batch is rejected with the field-naming 422; the
    // downgraded mark-read batch then runs, and the run reports done.
    await waitFor(() =>
      expect(fake.requests.filter((request) => request.url.endsWith("/mark-read"))).toHaveLength(2),
    );
    const [dismissBatch, fallbackBatch] = fake.requests.filter((request) =>
      request.url.endsWith("/mark-read"),
    );
    expect(dismissBatch?.body).toEqual({ dismiss: true });
    expect(fallbackBatch?.body).toEqual({});
    // Items are read (fallback), not dismissed.
    expect(fake.state.get("sug_open")).toMatchObject({ status: "read" });
    expect(fake.state.get("sug_second")).toMatchObject({ status: "read" });

    // A later click stays downgraded: with a new unread item posted, it never
    // retries the dismissal field.
    fake.state.set("sug_third", {
      ...suggestionItem({ id: "sug_third" }),
      createdAt: 2,
    });
    // The hook refetches on window focus; the fresh list shows the new item.
    fireEvent(window, new Event("focus"));
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Mark all as read" })).toBeInTheDocument(),
    );
    fireEvent.click(screen.getByRole("button", { name: "Mark all as read" }));
    await waitFor(() =>
      expect(fake.requests.filter((request) => request.url.endsWith("/mark-read"))).toHaveLength(3),
    );
    const laterBatch = fake.requests.filter((request) => request.url.endsWith("/mark-read"))[2];
    expect(laterBatch?.body).toEqual({});
    expect(fake.state.get("sug_third")).toMatchObject({ status: "read" });
  });

  // The per-item fallback on an older server: every journey pages through the
  // unloaded rows, only read marks go out, and cards stay visible.
  const legacyPerPageCases = [
    {
      name: "marks every listed and unloaded suggestion read",
      records: [
        suggestionItem({ id: "sug_new", createdAt: 3 }),
        suggestionItem({ id: "sug_older", createdAt: 2 }),
        suggestionItem({ id: "sug_oldest", createdAt: 1 }),
      ],
      options: { pageSize: 1 },
      async arm() {},
      toast: null as string[] | null,
      async assert(fake: FakeServer, toasts: string[]) {
        await waitFor(() => expect(fake.patches).toHaveLength(3));
        expect(fake.patches.every((patch) => patch.body.status === "read")).toBe(true);
        expect(fake.patches.map((patch) => patch.id)).toEqual([
          "sug_new",
          "sug_older",
          "sug_oldest",
        ]);
        expect(screen.getAllByTestId("inbox-suggestion")).toHaveLength(1);
        for (const id of ["sug_new", "sug_older", "sug_oldest"]) {
          expect(fake.state.get(id)).toMatchObject({ status: "read" });
        }
        expect(toasts).toEqual([]);
      },
    },
    {
      name: "still marks the loaded suggestions when listing the rest fails",
      records: [
        suggestionItem({ id: "sug_loaded", createdAt: 2 }),
        suggestionItem({ id: "sug_rest", createdAt: 1 }),
      ],
      options: { pageSize: 1 },
      async arm(fake: FakeServer) {
        // Hold the walk's own list request and fail it while it is held.
        fake.holdNextList();
      },
      toast: ["Couldn’t load every unread suggestion, so some are still unread. Try again."],
      async assert(fake: FakeServer, toasts: string[]) {
        await waitFor(() => expect(fake.heldListCount).toBe(1));
        fake.failures.list = 1;
        fake.releaseHeldLists();
        await waitFor(() => expect(toasts).toHaveLength(1));
        expect(fake.patches).toEqual([{ id: "sug_loaded", body: { status: "read" } }]);
        expect(fake.state.get("sug_rest")).toMatchObject({ status: "unread" });
      },
    },
    {
      name: "says when listing stops at the page cap",
      records: Array.from({ length: 25 }, (_, index) =>
        suggestionItem({ id: `sug_${index + 1}`, createdAt: 100 - index }),
      ),
      options: { pageSize: 1 },
      async arm() {},
      toast: [
        "Stopped partway through your suggestions. Click Mark all as read again to continue.",
      ],
      async assert(fake: FakeServer, toasts: string[]) {
        await waitFor(() => expect(toasts).toHaveLength(1));
        expect(fake.patches).toHaveLength(20);
        for (let index = 21; index <= 25; index += 1) {
          expect(fake.state.get(`sug_${index}`)).toMatchObject({ status: "unread" });
        }
      },
    },
  ];
  it.each(legacyPerPageCases)("$name on an older server", async (scenario) => {
    // WHY: the per-item fallback covers the loaded page and the unloaded
    // pages alike, keeps cards visible, and reports what stopped it.
    useRealProactiveInbox();
    const toasts = toastRecorder() as string[];
    const fake = renderWithSuggestions(scenario.records, {}, scenario.options);
    await screen.findByTestId("inbox-suggestion");
    await scenario.arm(fake);
    fireEvent.click(screen.getByRole("button", { name: "Mark all as read" }));
    await scenario.assert(fake, toasts);
    if (scenario.toast === null) {
      expect(toasts).toEqual([]);
    } else {
      expect(toasts).toEqual(scenario.toast);
    }
  });

  // A capped run reports the stop once per click and keeps its continuation
  // resumable — while open cards are still listed, and later with an empty
  // refetched list and no next page.
  it("reports a partial dismiss in one toast and keeps the walk resumable", async () => {
    const toasts = toastRecorder();
    useRealProactiveInbox();
    // Only the newest few items are open; everything behind them is closed
    // history, except two open items the first click's budget cannot reach.
    const history = Array.from({ length: 2_001 }, (_, index) =>
      suggestionItem({
        id: `sug_hist_${index + 1}`,
        createdAt: 10_000 - index,
        status: "dismissed" as const,
      }),
    );
    const midA = suggestionItem({ id: "sug_mid_a", createdAt: 10_000 - 1_499 });
    const midB = suggestionItem({ id: "sug_mid_b", createdAt: 10_000 - 1_500 });
    const records = [
      suggestionItem({ id: "sug_open_a", createdAt: 10_003 }),
      suggestionItem({ id: "sug_open_b", createdAt: 10_002 }),
      suggestionItem({ id: "sug_open_c", createdAt: 10_001 }),
      ...history.slice(0, 1_499),
      midA,
      midB,
      ...history.slice(1_501),
    ];
    const fake = renderWithSuggestions(records, { inbox_dismiss_all: true }, { markReadLimit: 50 });
    await screen.findAllByTestId("inbox-suggestion");

    // Click 1 closes the listed items and runs out of budget above the two
    // open items behind the history: one toast, cards still listed, and the
    // button up.
    fireEvent.click(screen.getByRole("button", { name: "Mark all as read" }));
    await waitFor(() => expect(toasts).toHaveLength(1), { timeout: 4000 });
    for (const id of ["sug_open_a", "sug_open_b", "sug_open_c"]) {
      expect(fake.state.get(id)).toMatchObject({ status: "dismissed", resolution: "not_now" });
    }
    expect(screen.getAllByTestId("inbox-suggestion")).toHaveLength(2);
    expect(screen.getByRole("button", { name: "Mark all as read" })).toBeInTheDocument();

    // Click 2 resumes and closes the two items the budget could not reach:
    // the refetched list is empty with no next page, but the saved
    // continuation keeps the button up and the next click resumes the walk.
    fireEvent.click(screen.getByRole("button", { name: "Mark all as read" }));
    await waitFor(() => expect(toasts).toHaveLength(2), { timeout: 4000 });
    expect(fake.state.get("sug_mid_a")).toMatchObject({ status: "dismissed" });
    expect(fake.state.get("sug_mid_b")).toMatchObject({ status: "dismissed" });
    await waitFor(() => expect(screen.queryByTestId("inbox-suggestion")).toBeNull());
    expect(screen.getByRole("button", { name: "Mark all as read" })).toBeInTheDocument();

    // The last click reaches the walk's end, reports done, and clears the
    // continuation, so the button goes away.
    fireEvent.click(screen.getByRole("button", { name: "Mark all as read" }));
    await waitFor(
      () => expect(screen.queryByRole("button", { name: "Mark all as read" })).toBeNull(),
      { timeout: 4000 },
    );
    expect(toasts).toHaveLength(2);
  });

  it("keeps the resume action when a partial Advisor dismissal leaves only unloaded work", async () => {
    // WHY: a capped Advisor walk can stop where the tab lists nothing — the
    // next open Advisor item sits behind thousands of other agents' rows.
    // The stopped-partway toast must still appear, Mark all as read must
    // stay up (the saved continuation resumes it), and only a completed
    // click takes the button away.
    const toasts = toastRecorder();
    useRealProactiveInbox();
    const otherRows = Array.from({ length: 2_000 }, (_, index) =>
      suggestionItem({
        id: `sug_other_${index + 1}`,
        agentId: "agent_other",
        createdAt: 9_999 - index,
      }),
    );
    const fake = renderWithSuggestions(
      [
        suggestionItem({ id: "sug_advisor_loaded", createdAt: 10_000 }),
        ...otherRows,
        suggestionItem({ id: "sug_advisor_deep", createdAt: 7_999 }),
      ],
      { inbox_dismiss_all: true },
      { pageSize: 50, markReadLimit: 50 },
    );
    selectTab("Omni Advisor");
    await waitFor(() => expect(screen.getAllByTestId("inbox-suggestion")).toHaveLength(1));

    // The capped click closes the loaded Advisor item, runs out of budget
    // far above the deep one, and still reports the stop once with the
    // button up.
    fireEvent.click(screen.getByRole("button", { name: "Mark all as read" }));
    await waitFor(() => expect(toasts).toHaveLength(1), { timeout: 4000 });
    expect(fake.state.get("sug_advisor_loaded")).toMatchObject({
      status: "dismissed",
      resolution: "not_now",
    });
    expect(fake.state.get("sug_advisor_deep")).toMatchObject({ status: "unread" });
    expect(screen.getByRole("button", { name: "Mark all as read" })).toBeInTheDocument();

    // Later clicks resume the saved walk until it reports done; the deep
    // Advisor item is dismissed and the other agents' rows are untouched.
    // The second click spends its whole budget on other agents' rows.
    fireEvent.click(screen.getByRole("button", { name: "Mark all as read" }));
    await waitFor(() => expect(toasts).toHaveLength(2), { timeout: 4000 });
    expect(fake.state.get("sug_advisor_deep")).toMatchObject({ status: "unread" });
    expect(screen.getByRole("button", { name: "Mark all as read" })).toBeInTheDocument();

    // The third click reaches the deep item and finishes the pass.
    fireEvent.click(screen.getByRole("button", { name: "Mark all as read" }));
    await waitFor(
      () => expect(fake.state.get("sug_advisor_deep")).toMatchObject({ status: "dismissed" }),
      { timeout: 4000 },
    );
    expect(
      [...fake.state.values()].filter(
        (record) => record.agentId === "agent_other" && record.status !== "unread",
      ),
    ).toHaveLength(0);
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: "Mark all as read" })).toBeNull(),
    );
  });

  // A failed batch keeps the batches that already applied and reports the
  // failure once; a capped legacy run reports the stop once and stays
  // resumable.
  const failureCases = [
    {
      name: "a dismiss batch fails after an earlier batch closed items",
      records: Array.from({ length: 6 }, (_, index) =>
        suggestionItem({ id: `sug_${index + 1}`, createdAt: 100 - index }),
      ),
      capabilities: { inbox_dismiss_all: true },
      arm: (fake: FakeServer) => fake.failMarkReadAfter(1),
      toast: "Couldn’t dismiss every suggestion. Try again.",
      async verify(fake: FakeServer, toasts: string[]) {
        expect(fake.state.get("sug_1")).toMatchObject({
          status: "dismissed",
          resolution: "not_now",
        });
        for (let index = 2; index <= 6; index += 1) {
          expect(fake.state.get(`sug_${index}`)).toMatchObject({ status: "unread" });
        }
        await waitFor(() => expect(screen.getAllByTestId("inbox-suggestion")).toHaveLength(5));
        expect(toasts).toEqual([this.toast]);
      },
    },
    {
      name: "a legacy mark-read batch fails after an earlier batch marked items",
      records: Array.from({ length: 6 }, (_, index) =>
        suggestionItem({ id: `sug_${index + 1}`, createdAt: 100 - index }),
      ),
      capabilities: { inbox_mark_all_read: true },
      arm: (fake: FakeServer) => fake.failMarkReadAfter(1),
      toast: "Couldn’t mark every suggestion as read. Try again.",
      async verify(fake: FakeServer, toasts: string[]) {
        expect(fake.state.get("sug_1")).toMatchObject({ status: "read" });
        for (let index = 2; index <= 6; index += 1) {
          expect(fake.state.get(`sug_${index}`)).toMatchObject({ status: "unread" });
        }
        // The legacy fallback marks read: the card stays listed.
        await waitFor(() => expect(screen.getAllByTestId("inbox-suggestion")).toHaveLength(6));
        expect(toasts).toEqual([this.toast]);
      },
    },
  ];
  it.each(failureCases)("$name", async (scenario) => {
    const toasts = toastRecorder();
    useRealProactiveInbox();
    const fake = renderWithSuggestions(scenario.records, scenario.capabilities, {
      markReadLimit: 1,
    });
    await screen.findAllByTestId("inbox-suggestion");
    scenario.arm(fake);
    fireEvent.click(screen.getByRole("button", { name: "Mark all as read" }));
    await waitFor(() => expect(toasts).toEqual([scenario.toast]), { timeout: 4000 });
    await scenario.verify(fake, toasts as string[]);
  });

  it("reports failed suggestions in one toast on an older server", async () => {
    const toasts = toastRecorder();
    useRealProactiveInbox();
    const fake = renderWithSuggestions(
      ["sug_a", "sug_b"].map((id) => suggestionItem({ id })),
      {},
    );
    fake.failures.patch = 2;
    await screen.findAllByTestId("inbox-suggestion");

    fireEvent.click(screen.getByRole("button", { name: "Mark all as read" }));

    await waitFor(() =>
      expect(toasts).toEqual(["Couldn’t mark 2 suggestions as read. Try again."]),
    );
    await waitFor(() => expect(screen.getAllByTestId("inbox-suggestion")).toHaveLength(2));
    expect([...fake.state.values()].every((record) => record.status === "unread")).toBe(true);
    // No batch endpoint exists for this server: the fallback walked per item.
    expect(fake.requests.some((request) => request.url.endsWith("/mark-read"))).toBe(false);
  });

  it("is offered only while the tab lists something unread", async () => {
    renderPage();
    expect(screen.queryByRole("button", { name: "Mark all as read" })).toBeNull();
    cleanup();

    // An unread session alone offers nothing to mark: the Inbox doesn't list it.
    vi.mocked(conversationsHook.useConversations).mockReturnValue(
      conversationsStub([unreadConversation()]),
    );
    renderPage();
    await screen.findByText("Nothing waiting on you");
    expect(screen.queryByRole("button", { name: "Mark all as read" })).toBeNull();
    cleanup();

    vi.mocked(commentInboxHook.useCommentInbox).mockReturnValue(
      commentInboxStub({ items: [unseenComment()] }),
    );
    renderPage();
    await screen.findByTestId("inbox-comment");
    expect(screen.getByRole("button", { name: "Mark all as read" })).toBeInTheDocument();
    selectTab("Awaiting response");
    expect(screen.queryByRole("button", { name: "Mark all as read" })).toBeNull();
  });

  it("stays off Awaiting response while an earlier click is still marking", async () => {
    useRealProactiveInbox();
    const fake = renderWithSuggestions([suggestionItem({})], { inbox_dismiss_all: true });
    await screen.findByTestId("inbox-suggestion");

    // Hold the batch, so the click is still marking across the tab switches.
    fake.holdMarkReads();
    fireEvent.click(screen.getByRole("button", { name: "Mark all as read" }));
    selectTab("Awaiting response");
    // Awaiting response lists only approvals, so it never offers the action.
    expect(screen.queryByRole("button", { name: "Mark all as read" })).toBeNull();
    selectTab("All");
    expect(screen.getByRole("button", { name: "Mark all as read" })).toBeDisabled();
    fake.releaseHeldMarkReads();
    // The batch settles: the suggestion leaves the list.
    await waitFor(() => expect(screen.queryByTestId("inbox-suggestion")).toBeNull());
    expect(fake.state.get("sug_unread")).toMatchObject({ status: "dismissed" });
  });
});

describe("the Inbox in ⌘K", () => {
  const command = (label: string) =>
    registeredPaletteCommands().find((candidate) => candidate.label === label);

  beforeEach(() => {
    inboxPaletteCommands.renders = 0;
  });
  afterEach(() => usePaletteCommandsStore.setState({ groups: {} }));

  it("mounts nothing with quick_pick_palette off, and the page renders the same", async () => {
    vi.mocked(commentInboxHook.useCommentInbox).mockReturnValue(
      commentInboxStub({ items: [unseenComment()] }),
    );
    const off = renderPage(undefined, false, { quick_pick_palette: false });
    await screen.findByTestId("inbox-comment");
    const withoutCommands = markup(off.container);
    expect(inboxPaletteCommands.renders).toBe(0);
    expect(registeredPaletteCommands()).toEqual([]);
    off.unmount();

    // The commands render nothing themselves, so turning the flag on changes no markup.
    const on = renderPage(undefined, false, { quick_pick_palette: true });
    await screen.findByTestId("inbox-comment");
    expect(inboxPaletteCommands.renders).toBeGreaterThan(0);
    expect(markup(on.container)).toBe(withoutCommands);
  });
  it("marks a failed automation read and switches the tab from ⌘K, as the card and tabs do", async () => {
    const markRead = vi.fn();
    vi.mocked(automationInboxHook.useAutomationInbox).mockReturnValue(
      automationInboxStub({
        markRead,
        items: [
          {
            taskId: "task",
            taskName: "Daily report",
            runId: "run",
            scheduledAt: 1_700_000_000,
            finishedAt: 1_700_000_010,
            errorCode: "host_offline",
          },
        ],
      }),
    );
    renderPage(undefined, false, { quick_pick_palette: true });
    await screen.findByTestId("inbox-automation-item");

    act(() => command("Mark failed “Daily report” as read")!.run());
    expect(markRead).toHaveBeenCalledWith("run");

    const filter = expectSetting(registeredPaletteCommands(), "Inbox filter", { current: "All" });
    await act(async () => chooseSettingValue(filter, "Awaiting response"));
    expect(screen.getByRole("tab", { name: "Awaiting response" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(localStorage.getItem("omnigent:inbox-filter")).toBe("awaiting");
  });

  it("shows the reason an agent gave when it reported its run blocked", async () => {
    vi.mocked(automationInboxHook.useAutomationInbox).mockReturnValue(
      automationInboxStub({
        items: [
          {
            taskId: "task",
            taskName: "Daily report",
            runId: "run",
            scheduledAt: 1_700_000_000,
            finishedAt: 1_700_000_010,
            errorCode: "agent_reported_blocked",
            reason: "No read access to the tracker",
          },
        ],
      }),
    );
    renderPage();
    expect(await screen.findByTestId("inbox-automation-item")).toHaveTextContent(
      "Blocked · No read access to the tracker",
    );
  });

  it("offers no commands for an unread session, which the Inbox doesn't list", async () => {
    vi.mocked(conversationsHook.useConversations).mockReturnValue(
      conversationsStub([unreadConversation()]),
    );
    renderPage(undefined, false, { quick_pick_palette: true });
    await screen.findByText("Nothing waiting on you");
    expect(registeredPaletteCommands().map(({ label }) => label)).toEqual(["Inbox filter"]);
  });
});
