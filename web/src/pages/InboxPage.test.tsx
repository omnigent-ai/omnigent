import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";

vi.mock("@/hooks/useScopeCache", () => import("@/test/mockScopeCache"));
import { SidebarDataProvider } from "@/hooks/useSidebarData";
// Tests for the Inbox page (`/inbox`) — the cross-session list of pending
// approval prompts and unseen file comments.
//
// The page composes several live data sources, so we mock at their seams:
//  - `useConversations` (the session list + its paging drain),
//  - `useCommentInbox` (the comment side of the inbox),
//  - `getSession` / `approve` (per-session snapshot fetch + the verdict POST),
//  - `postEvent` (the reply POST).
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
import type * as approvalCard from "@/components/blocks/ApprovalCard";
import type * as InboxPaletteCommandsModule from "./inboxPaletteCommands";
import { usePaletteCommandsStore } from "@/store/paletteCommands";
import {
  chooseSettingValue,
  expectSetting,
  registeredPaletteCommands,
} from "@/test/paletteCommands";
import type { ComponentProps } from "react";
import type { Conversation } from "@/hooks/useConversations";
import * as conversationsHook from "@/hooks/useConversations";
import * as automationInboxHook from "@/hooks/useAutomationInbox";
import * as proactiveInboxHook from "@/hooks/useProactiveInbox";
import type { Suggestion } from "@/lib/proactiveInbox";
import * as proactiveInboxApi from "@/lib/proactiveInbox";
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
import { COMPOSER_SEND_SHORTCUT_STORAGE_KEY } from "@/lib/composerSendShortcutPreferences";
import {
  isConversationUnseen,
  isExplicitlyUnread,
  resetReadStateForTests,
  seedReadState,
} from "@/hooks/useUnseenConversations";
import { getSeenCommentIds } from "@/hooks/useSeenComments";
import { RESUME_INTERRUPTED_RUN_PROMPT } from "@/lib/inbox";

// Keep real controls for native delivery and directory grants.
vi.mock("@/components/blocks/ApprovalCard", async (importActual) => {
  const actual = await importActual<typeof approvalCard>();
  return {
    ApprovalCard: (props: ComponentProps<typeof actual.ApprovalCard>) => {
      if (props.nativeDelivery || props.permissionDirectories || props.askUserQuestion || props.cwd)
        return <actual.ApprovalCard {...props} />;
      const { elicitationId, message, status, allowAutoMode, onSubmit, requester } = props;
      return (
        <div data-testid="approval-card" data-status={status}>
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
vi.mock("@/hooks/useProactiveInbox", () => ({ useProactiveInbox: vi.fn() }));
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
vi.mock("@/lib/proactiveInbox", async (importActual) => ({
  ...(await importActual<typeof proactiveInboxApi>()),
  listSuggestions: vi.fn(),
}));
// Real exports (ApiError, codes) so failure handling sees genuine error types.
vi.mock("@/lib/sessionsApi", async (importActual) => ({
  ...(await importActual<typeof sessionsApi>()),
  getSession: vi.fn(),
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
) {
  // Fresh client per render so cached queries never leak between tests. A
  // fresh element per render too: React skips an identical element object.
  const tree = () => (
    <QueryClientProvider client={queryClient}>
      <CapabilitiesProvider
        info={{
          ...FALLBACK_SERVER_INFO,
          features: { automations_v2: taskDetailsEnabled, ...features },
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
    ...overrides,
  } as unknown as ReturnType<typeof proactiveInboxHook.useProactiveInbox>;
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

function assistantReply(text: string) {
  return {
    id: "item_reply",
    type: "message",
    role: "assistant",
    content: [{ type: "output_text", text }],
  } as unknown as Awaited<ReturnType<typeof sessionsApi.fetchSessionItemsPage>>["items"][number];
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

  it("keeps an answered approval of an unseen idle session out of the unread list", async () => {
    // WHY: answering lowers the sidebar's count at once, but the card stays listed
    // until the server drops the prompt, so the session must not also read as unread.
    const row = unreadConversation({ pending_elicitations_count: 1 });
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    vi.mocked(sessionsApi.getSession).mockResolvedValue({
      pendingElicitations: [rawElicitation("eli_1", "Approve this?")],
    } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
    vi.mocked(sessionsApi.approve).mockReturnValue(new Promise(() => {}));
    renderPage();

    fireEvent.click(await screen.findByRole("button", { name: "Stub Accept" }));

    await waitFor(() =>
      expect(screen.getByTestId("approval-card")).toHaveAttribute("data-status", "responded"),
    );
    expect(screen.queryByTestId("inbox-unread")).not.toBeInTheDocument();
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
    renderPage();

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
    // must target that session, not the row it surfaced under.
    const row = conversation({ id: "parent" });
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    vi.mocked(sessionsApi.getSession).mockResolvedValue({
      pendingElicitations: [
        rawElicitation("eli_child", "Child approval?", { target_session_id: "child" }),
      ],
    } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
    renderPage();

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

describe("InboxPage unread sessions", () => {
  it("lists a session with unseen output, previewing its latest reply", async () => {
    // WHY: agents often finish with output that needs follow-up but raise no
    // approval; the inbox surfaces the same sessions the sidebar dots.
    const row = unreadConversation();
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    vi.mocked(sessionsApi.fetchSessionItemsPage).mockResolvedValue({
      items: [assistantReply("Refactor finished; 3 files changed.")],
      hasMore: false,
    });
    renderPage();

    const item = await screen.findByTestId("inbox-unread");
    expect(item).toHaveAttribute("data-kind", "done");
    expect(within(item).getByText("Unread Session")).toBeInTheDocument();
    expect(
      await within(item).findByText(/Refactor finished; 3 files changed\./),
    ).toBeInTheDocument();
    expect(sessionsApi.fetchSessionItemsPage).toHaveBeenCalledWith("sess_unread", { limit: 12 });
    expect(screen.getByText("1 unread")).toBeInTheDocument();
    expect(screen.queryByText("Nothing waiting on you")).not.toBeInTheDocument();
  });

  it("labels a failed unseen turn as an error", async () => {
    const row = unreadConversation({ status: "failed" });
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    renderPage();

    const item = await screen.findByTestId("inbox-unread");
    expect(item).toHaveAttribute("data-kind", "error");
    expect(within(item).getByText("Error")).toBeInTheDocument();
  });

  it("leaves sessions the viewer has already read out of the inbox", async () => {
    const row = conversation({ id: "sess_read", status: "idle", pending_elicitations_count: 0 });
    seedReadState([{ id: row.id, viewer_last_seen: row.updated_at }]);
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    renderPage();

    expect(await screen.findByText("Nothing waiting on you")).toBeInTheDocument();
    expect(screen.queryByTestId("inbox-unread")).not.toBeInTheDocument();
  });

  it("expands to the session actions and drops the row on Mark as read", async () => {
    // WHY: marking read writes the shared read-state mirror, which the page
    // subscribes to — the row must clear at once, not on the next list poll.
    const row = unreadConversation();
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    renderPage();

    const item = await screen.findByTestId("inbox-unread");
    expect(item).toHaveAttribute("data-expanded", "false");
    fireEvent.click(within(item).getByRole("button", { name: /Unread Session/ }));
    expect(item).toHaveAttribute("data-expanded", "true");
    expect(within(item).getByRole("link", { name: /Open session/ })).toHaveAttribute(
      "href",
      "/c/sess_unread",
    );

    fireEvent.click(within(item).getByRole("button", { name: /Mark as read/ }));
    await waitFor(() => expect(screen.queryByTestId("inbox-unread")).not.toBeInTheDocument());
    expect(screen.getByText("Nothing waiting on you")).toBeInTheDocument();
  });

  it("clears an explicitly marked-unread session when opened from the inbox", async () => {
    // WHY: a freshly mounted chat keeps an explicit "Mark as unread" override,
    // so Open session must mark the session read itself or the row lingers.
    const row = conversation({
      id: "sess_flagged",
      title: "Flagged Session",
      status: "idle",
      pending_elicitations_count: 0,
    });
    seedReadState([{ id: row.id, viewer_last_seen: row.updated_at - 1, viewer_unread: true }]);
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    renderPage();

    const item = await screen.findByTestId("inbox-unread");
    fireEvent.click(within(item).getByRole("button", { name: /Flagged Session/ }));
    fireEvent.click(within(item).getByRole("link", { name: /Open session/ }));

    await waitFor(() => expect(screen.queryByTestId("inbox-unread")).not.toBeInTheDocument());
    expect(isExplicitlyUnread("sess_flagged")).toBe(false);
  });

  it("re-surfaces a row collapsed after it was expanded and marked read", async () => {
    // WHY: the expand toggle is dropped on read, so a later reply on the same
    // session lands collapsed like any new unread row.
    const row = unreadConversation();
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const tree = () => (
      <QueryClientProvider client={queryClient}>
        <SidebarDataProvider>
          <MemoryRouter>
            <InboxPage />
          </MemoryRouter>
        </SidebarDataProvider>
      </QueryClientProvider>
    );
    const { rerender } = render(tree());

    const item = await screen.findByTestId("inbox-unread");
    fireEvent.click(within(item).getByRole("button", { name: /Unread Session/ }));
    fireEvent.click(within(item).getByRole("button", { name: /Mark as read/ }));
    await waitFor(() => expect(screen.queryByTestId("inbox-unread")).not.toBeInTheDocument());

    // A new reply lands after the read baseline (which is anchored at "now").
    const replied = { ...row, updated_at: Math.floor(Date.now() / 1000) + 60 };
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([replied]));
    rerender(tree());

    expect(await screen.findByTestId("inbox-unread")).toHaveAttribute("data-expanded", "false");
  });

  it("shows the whole latest reply on hover when the preview cut it", async () => {
    // WHY: the preview keeps 3 lines and 280 characters, but the full reply is
    // already loaded, so hovering shows the rest without another request.
    const row = unreadConversation();
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    const reply = ["First line.", "Second line.", "Third line.", "**Fourth** has the verdict."];
    vi.mocked(sessionsApi.fetchSessionItemsPage).mockResolvedValue({
      items: [assistantReply(reply.join("\n"))],
      hasMore: false,
    });
    renderPage();

    const item = await screen.findByTestId("inbox-unread");
    fireEvent.click(within(item).getByRole("button", { name: /Unread Session/ }));
    const preview = await within(item).findByText(/Third line\./);
    expect(preview).toHaveAttribute("tabindex", "0");
    expect(screen.queryByText(/has the verdict/)).not.toBeInTheDocument();

    fireEvent.pointerEnter(preview);

    // Rendered like the chat: the markdown bold renders as bold, not asterisks.
    expect(await screen.findByText("Fourth")).toHaveAttribute("data-streamdown", "strong");
    expect(screen.getByText(/has the verdict/)).toBeInTheDocument();
    expect(sessionsApi.fetchSessionItemsPage).toHaveBeenCalledTimes(1);
  });

  it("offers no hover card when the preview already shows the whole reply", async () => {
    const row = unreadConversation();
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    vi.mocked(sessionsApi.fetchSessionItemsPage).mockResolvedValue({
      items: [assistantReply("All done.\n\nNothing else to report.")],
      hasMore: false,
    });
    renderPage();

    const item = await screen.findByTestId("inbox-unread");
    fireEvent.click(within(item).getByRole("button", { name: /Unread Session/ }));
    const preview = await within(item).findByText(/Nothing else to report\./);
    expect(preview).not.toHaveAttribute("data-slot", "hover-card-trigger");
    expect(preview).not.toHaveAttribute("tabindex");
  });

  it("keeps the row usable when its preview fetch fails", async () => {
    // WHY: a missing preview isn't a load failure — the row still renders
    // without one, raises no error banner, and can be marked read.
    const row = unreadConversation();
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    vi.mocked(sessionsApi.fetchSessionItemsPage).mockRejectedValue(new Error("boom"));
    renderPage();

    const item = await screen.findByTestId("inbox-unread");
    // The preview query retries once before settling into its error state.
    await waitFor(() => expect(sessionsApi.fetchSessionItemsPage).toHaveBeenCalledTimes(2), {
      timeout: 3_000,
    });
    expect(item).toHaveTextContent("Unread Session");
    expect(item).not.toHaveTextContent("—");
    expect(screen.queryByTestId("inbox-load-error")).not.toBeInTheDocument();

    fireEvent.click(within(item).getByRole("button", { name: /Unread Session/ }));
    fireEvent.click(within(item).getByRole("button", { name: /Mark as read/ }));
    await waitFor(() => expect(screen.queryByTestId("inbox-unread")).not.toBeInTheDocument());
  });
});

describe("InboxPage replies", () => {
  function expandUnread(): HTMLElement {
    const item = screen.getByTestId("inbox-unread");
    fireEvent.click(within(item).getByRole("button", { name: /Unread Session/ }));
    return item;
  }

  /** Types a reply and sends it once the preview has loaded and Send is live. */
  async function typeAndSend(item: HTMLElement, text: string): Promise<HTMLElement> {
    const box = within(item).getByRole("textbox", { name: /Reply to/ });
    fireEvent.change(box, { target: { value: text } });
    const send = within(item).getByRole("button", { name: "Send" });
    await waitFor(() => expect(send).toBeEnabled());
    fireEvent.click(send);
    return box;
  }

  /** Renders the page and returns a hook that pushes refetched session rows. */
  function renderWithRows(initial: Conversation[]): (rows: Conversation[]) => void {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const tree = () => (
      <QueryClientProvider client={queryClient}>
        <SidebarDataProvider>
          <MemoryRouter>
            <InboxPage />
          </MemoryRouter>
        </SidebarDataProvider>
      </QueryClientProvider>
    );
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub(initial));
    const { rerender } = render(tree());
    return (rows) => {
      vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub(rows));
      rerender(tree());
    };
  }

  function sessionItems(...items: unknown[]) {
    vi.mocked(sessionsApi.fetchSessionItemsPage).mockResolvedValue({
      items: items as Awaited<ReturnType<typeof sessionsApi.fetchSessionItemsPage>>["items"],
      hasMore: false,
    });
  }

  /** Sends "Ship it" from a Done row whose preview shows "Refactor done.". */
  async function sendFromDoneRow(initial: Conversation) {
    sessionItems({ ...assistantReply("Refactor done."), id: "item_done" });
    const pushRows = renderWithRows([initial]);
    await within(await screen.findByTestId("inbox-unread")).findByText(/Refactor done\./);
    await typeAndSend(expandUnread(), "Ship it");
    await within(screen.getByTestId("inbox-unread")).findByRole("status");
    return pushRows;
  }

  it("posts the reply as a user message and waits for the agent's answer", async () => {
    const toasts: unknown[] = [];
    const onToast = (e: Event) => toasts.push((e as CustomEvent).detail.content);
    window.addEventListener("omnigent:toast", onToast);
    onTestFinished(() => window.removeEventListener("omnigent:toast", onToast));
    const row = unreadConversation();
    sessionItems(assistantReply("Refactor done."));
    renderWithRows([row]);

    await within(await screen.findByTestId("inbox-unread")).findByText(/Refactor done\./);
    const item = expandUnread();
    expect(within(item).getByRole("button", { name: "Send" })).toBeDisabled();
    await typeAndSend(item, "Ship it");

    expect(await within(item).findByRole("status")).toHaveTextContent("Reply sent.");
    expect(within(item).queryByRole("textbox")).not.toBeInTheDocument();
    expect(sessionsApi.postEvent).toHaveBeenCalledWith(
      "sess_unread",
      {
        type: "message",
        data: {
          role: "user",
          content: [{ type: "input_text", text: "Ship it" }],
          stable_id: expect.any(String),
        },
      },
      { holdWhenHostOffline: true },
    );
    expect(toasts).toEqual(["Reply sent to Unread Session"]);
    // The baseline didn't move: only the session's next output decides.
    expect(isConversationUnseen(row.id, row.updated_at, row.status)).toBe(true);
  });

  it("brings the row back when the replied turn fails in the same second", async () => {
    // WHY: `updated_at` has whole-second precision, so a baseline moved to
    // "now" on send would read a failure recorded in that second as seen.
    const row = unreadConversation();
    const pushRows = await sendFromDoneRow(row);

    sessionItems(
      { ...assistantReply("Refactor done."), id: "item_done" },
      { id: "item_failed", type: "error", message: "The host is offline." },
    );
    pushRows([{ ...row, status: "failed", updated_at: Math.floor(Date.now() / 1000) }]);

    const failed = screen.getByTestId("inbox-unread");
    await waitFor(() => expect(failed).toHaveAttribute("data-kind", "error"));
    expect(await within(failed).findByText("The host is offline.")).toBeInTheDocument();
    expect(within(failed).queryByRole("status")).not.toBeInTheDocument();
    expect(within(failed).getByRole("textbox", { name: /Reply to/ })).toHaveValue("");
  });

  it("shows an answer that lands in the second whose preview was already fetched", async () => {
    // WHY: persisting the reply bumps `updated_at` before the runner reports
    // running, and the preview for that second is cached with the old output.
    // An answer in the same second must still replace it.
    const row = unreadConversation();
    const pushRows = await sendFromDoneRow(row);
    const replySecond = row.updated_at + 1;

    pushRows([{ ...row, updated_at: replySecond }]);
    await waitFor(() => expect(sessionsApi.fetchSessionItemsPage).toHaveBeenCalledTimes(2));
    await act(async () => {});
    expect(within(screen.getByTestId("inbox-unread")).getByRole("status")).toHaveTextContent(
      "Reply sent.",
    );

    pushRows([{ ...row, status: "running", updated_at: replySecond }]);
    await waitFor(() => expect(screen.queryByTestId("inbox-unread")).not.toBeInTheDocument());

    sessionItems(
      { ...assistantReply("Refactor done."), id: "item_done" },
      { ...assistantReply("Shipped."), id: "item_answer" },
    );
    pushRows([{ ...row, status: "idle", updated_at: replySecond }]);
    const answered = await screen.findByTestId("inbox-unread");
    expect(await within(answered).findByText("Shipped.")).toBeInTheDocument();
    expect(within(answered).queryByRole("status")).not.toBeInTheDocument();
    expect(within(answered).getByRole("textbox", { name: /Reply to/ })).toHaveValue("");
  });

  it("shows a same-second answer even when the running turn is never seen", async () => {
    // WHY: with no status change and no new `updated_at`, nothing would
    // refetch the preview; the post-send re-check catches the answer.
    vi.useFakeTimers({ shouldAdvanceTime: true });
    onTestFinished(() => {
      vi.useRealTimers();
    });
    const row = unreadConversation();
    await sendFromDoneRow(row);

    sessionItems(
      { ...assistantReply("Refactor done."), id: "item_done" },
      { ...assistantReply("Shipped."), id: "item_answer" },
    );
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_000);
    });

    const item = screen.getByTestId("inbox-unread");
    expect(await within(item).findByText("Shipped.")).toBeInTheDocument();
    expect(within(item).queryByRole("status")).not.toBeInTheDocument();
  });

  it("keeps the sent note when a preview refetch fails", async () => {
    // WHY: a failed fetch carries no output, so it says nothing about an answer.
    const row = unreadConversation();
    const pushRows = await sendFromDoneRow(row);
    vi.mocked(sessionsApi.fetchSessionItemsPage).mockRejectedValue(new Error("boom"));
    const callsBefore = vi.mocked(sessionsApi.fetchSessionItemsPage).mock.calls.length;

    pushRows([{ ...row, updated_at: row.updated_at + 1 }]);
    // The preview query retries once before settling into its error state.
    await waitFor(
      () =>
        expect(vi.mocked(sessionsApi.fetchSessionItemsPage).mock.calls.length).toBe(
          callsBefore + 2,
        ),
      { timeout: 3_000 },
    );
    await act(async () => {});
    expect(within(screen.getByTestId("inbox-unread")).getByRole("status")).toHaveTextContent(
      "Reply sent.",
    );
  });

  it("waits on the turn after replying from an Error row", async () => {
    const row = unreadConversation({ status: "failed" });
    sessionItems({ id: "item_failed", type: "error", message: "Model overloaded" });
    renderWithRows([row]);

    const item = await screen.findByTestId("inbox-unread");
    expect(item).toHaveAttribute("data-kind", "error");
    await within(item).findByText(/Model overloaded/);
    fireEvent.click(within(item).getByRole("button", { name: /Unread Session/ }));
    await typeAndSend(item, "Try a smaller model");

    // The row is still failed until the new turn runs; that alone settles nothing.
    expect(await within(item).findByRole("status")).toHaveTextContent("Reply sent.");
  });

  it("drops the sent note when the turn fails without writing an error item", async () => {
    const row = unreadConversation();
    const pushRows = await sendFromDoneRow(row);

    pushRows([{ ...row, status: "failed" }]);

    const failed = screen.getByTestId("inbox-unread");
    await waitFor(() => expect(failed).toHaveAttribute("data-kind", "error"));
    expect(within(failed).queryByRole("status")).not.toBeInTheDocument();
    expect(within(failed).getByRole("textbox", { name: /Reply to/ })).toBeInTheDocument();
  });

  it("holds Send until the row's preview has loaded", async () => {
    // WHY: the send records the current output to tell the answer from it.
    let loadPreview!: (page: { items: never[]; hasMore: boolean }) => void;
    vi.mocked(sessionsApi.fetchSessionItemsPage).mockReturnValueOnce(
      new Promise((resolve) => {
        loadPreview = resolve;
      }),
    );
    const row = unreadConversation();
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    renderPage();

    await screen.findByTestId("inbox-unread");
    const item = expandUnread();
    const box = within(item).getByRole("textbox", { name: /Reply to/ });
    fireEvent.change(box, { target: { value: "Ship it" } });
    const send = within(item).getByRole("button", { name: "Send" });
    expect(send).toBeDisabled();
    fireEvent.keyDown(box, { key: "Enter" });
    expect(sessionsApi.postEvent).not.toHaveBeenCalled();

    await act(async () => loadPreview({ items: [], hasMore: false }));
    await waitFor(() => expect(send).toBeEnabled());
  });

  it("won't send until a preview loads, even after the preview fetch fails", async () => {
    // WHY: a failed fetch carries no baseline; sending anyway would record
    // `null` and read the next fetch's old reply as the agent's answer.
    const row = unreadConversation();
    vi.mocked(sessionsApi.fetchSessionItemsPage).mockRejectedValue(new Error("boom"));
    const pushRows = renderWithRows([row]);

    await screen.findByTestId("inbox-unread");
    const item = expandUnread();
    const box = within(item).getByRole("textbox", { name: /Reply to/ });
    fireEvent.change(box, { target: { value: "Ship it" } });
    // The preview query retries once before settling into its error state.
    expect(
      await within(item).findByText(/replying here is paused/, {}, { timeout: 3_000 }),
    ).toBeInTheDocument();
    const send = within(item).getByRole("button", { name: "Send" });
    expect(send).toBeDisabled();
    fireEvent.keyDown(box, { key: "Enter" });
    fireEvent.click(send);
    expect(sessionsApi.postEvent).not.toHaveBeenCalled();

    // A later successful fetch supplies the baseline.
    sessionItems({ ...assistantReply("Refactor done."), id: "item_done" });
    pushRows([{ ...row, updated_at: row.updated_at + 1 }]);
    await waitFor(() => expect(send).toBeEnabled());
    expect(within(item).queryByText(/replying here is paused/)).not.toBeInTheDocument();
    fireEvent.click(send);
    await waitFor(() => expect(sessionsApi.postEvent).toHaveBeenCalledTimes(1));
  });

  it("sends on Enter and leaves Shift+Enter to the textarea", async () => {
    const row = unreadConversation();
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    renderPage();

    await screen.findByTestId("inbox-unread");
    const item = expandUnread();
    const box = within(item).getByRole("textbox", { name: /Reply to/ });
    fireEvent.change(box, { target: { value: "Line one" } });
    await waitFor(() => expect(within(item).getByRole("button", { name: "Send" })).toBeEnabled());
    fireEvent.keyDown(box, { key: "Enter", shiftKey: true });
    expect(sessionsApi.postEvent).not.toHaveBeenCalled();

    fireEvent.keyDown(box, { key: "Enter" });
    await waitFor(() => expect(sessionsApi.postEvent).toHaveBeenCalledTimes(1));
  });

  it("sends only on Mod+Enter when that preference is on", async () => {
    localStorage.setItem(COMPOSER_SEND_SHORTCUT_STORAGE_KEY, "true");
    const row = unreadConversation();
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    renderPage();

    await screen.findByTestId("inbox-unread");
    const item = expandUnread();
    const box = within(item).getByRole("textbox", { name: /Reply to/ });
    fireEvent.change(box, { target: { value: "Ship it" } });
    await waitFor(() => expect(within(item).getByRole("button", { name: "Send" })).toBeEnabled());
    fireEvent.keyDown(box, { key: "Enter" });
    expect(sessionsApi.postEvent).not.toHaveBeenCalled();

    fireEvent.keyDown(box, { key: "Enter", ctrlKey: true });
    await waitFor(() => expect(sessionsApi.postEvent).toHaveBeenCalledTimes(1));
  });

  it("never sends on Enter in the mobile layout", async () => {
    const realMatchMedia = window.matchMedia;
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
    onTestFinished(() => {
      window.matchMedia = realMatchMedia;
    });
    const row = unreadConversation();
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    renderPage();

    await screen.findByTestId("inbox-unread");
    const item = expandUnread();
    const box = within(item).getByRole("textbox", { name: /Reply to/ });
    fireEvent.change(box, { target: { value: "Ship it" } });
    const send = within(item).getByRole("button", { name: "Send" });
    await waitFor(() => expect(send).toBeEnabled());
    fireEvent.keyDown(box, { key: "Enter" });
    expect(sessionsApi.postEvent).not.toHaveBeenCalled();

    fireEvent.click(send);
    await waitFor(() => expect(sessionsApi.postEvent).toHaveBeenCalledTimes(1));
  });

  it("inserts a newline on Alt+Enter instead of sending", async () => {
    const row = unreadConversation();
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    renderPage();

    await screen.findByTestId("inbox-unread");
    const box = within(expandUnread()).getByRole<HTMLTextAreaElement>("textbox", {
      name: /Reply to/,
    });
    fireEvent.change(box, { target: { value: "firstsecond" } });
    box.setSelectionRange(5, 5);

    expect(fireEvent.keyDown(box, { key: "Enter", altKey: true })).toBe(false);
    expect(box).toHaveValue("first\nsecond");
    expect(sessionsApi.postEvent).not.toHaveBeenCalled();
  });

  it("never sends the Enter that confirms an IME candidate", async () => {
    // WHY: Safari confirms a candidate with an Enter that isn't flagged as
    // composing (keyCode 229), which would send a half-typed reply.
    const row = unreadConversation();
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    renderPage();

    await screen.findByTestId("inbox-unread");
    const item = expandUnread();
    const box = within(item).getByRole("textbox", { name: /Reply to/ });
    fireEvent.change(box, { target: { value: "にほんご" } });
    await waitFor(() => expect(within(item).getByRole("button", { name: "Send" })).toBeEnabled());

    fireEvent.keyDown(box, { key: "Enter", keyCode: 229 });
    fireEvent.compositionStart(box);
    fireEvent.keyDown(box, { key: "Enter" });
    fireEvent.compositionEnd(box);
    expect(sessionsApi.postEvent).not.toHaveBeenCalled();

    fireEvent.keyDown(box, { key: "Enter" });
    await waitFor(() => expect(sessionsApi.postEvent).toHaveBeenCalledTimes(1));
  });

  it("locks the reply while it sends, keeping focus and refusing a second send", async () => {
    const row = unreadConversation();
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    vi.mocked(sessionsApi.postEvent).mockReturnValueOnce(new Promise(() => {}));
    renderPage();

    await screen.findByTestId("inbox-unread");
    const item = expandUnread();
    const box = await typeAndSend(item, "Ship it");

    expect(box).toHaveAttribute("readonly");
    expect(box).not.toBeDisabled();
    const send = within(item).getByRole("button", { name: "Send" });
    expect(send).toBeDisabled();
    // Leaving would drop reply state the pending POST is about to write.
    expect(within(item).getByRole("button", { name: /Mark as read/ })).toBeDisabled();
    expect(within(item).getByRole("link", { name: /Open session/ })).toHaveAttribute(
      "aria-disabled",
      "true",
    );
    fireEvent.keyDown(box, { key: "Enter" });
    fireEvent.click(send);
    // Alt+Enter's fallback edits even a read-only box; it must not unlock it.
    expect(fireEvent.keyDown(box, { key: "Enter", altKey: true })).toBe(false);
    fireEvent.change(box, { target: { value: "Ship it twice" } });
    expect(box).toHaveValue("Ship it");
    expect(send).toBeDisabled();
    expect(sessionsApi.postEvent).toHaveBeenCalledTimes(1);
  });

  it("leaves a sending reply's row and draft to Mark all as read, so a refusal can hand it back", async () => {
    // WHY: the bulk action must not drop text whose POST may still fail.
    const row = unreadConversation();
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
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
    let refuse: (error: Error) => void = () => {};
    vi.mocked(sessionsApi.postEvent).mockReturnValueOnce(
      new Promise((_resolve, reject) => {
        refuse = reject;
      }),
    );
    renderPage();

    await screen.findByTestId("inbox-unread");
    const item = expandUnread();
    const box = await typeAndSend(item, "Ship it");
    fireEvent.click(screen.getByRole("button", { name: "Mark all as read" }));

    expect(getSeenCommentIds().has("cm_1")).toBe(true);
    expect(screen.getByTestId("inbox-unread")).toBe(item);
    expect(box).toHaveValue("Ship it");
    await act(async () => refuse(new Error("Policy denied the message.")));
    expect(await within(item).findByRole("alert")).toHaveTextContent("Policy denied the message.");
    expect(within(item).getByRole("textbox", { name: /Reply to/ })).toHaveValue("Ship it");
    expect(isConversationUnseen(row.id, row.updated_at, row.status)).toBe(true);
  });

  it("keeps the draft and the row when the reply is refused", async () => {
    // WHY: a failed send has no server-side record, so the inbox must hand
    // the text back rather than drop it with the row.
    const row = unreadConversation();
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    vi.mocked(sessionsApi.postEvent).mockRejectedValueOnce(
      new Error("No host can restart this session's runner, so your message was not sent."),
    );
    renderPage();

    await screen.findByTestId("inbox-unread");
    const item = expandUnread();
    const box = await typeAndSend(item, "Try again");

    expect(await within(item).findByRole("alert")).toHaveTextContent(
      "No host can restart this session's runner",
    );
    expect(box).toHaveValue("Try again");
    expect(box).not.toHaveAttribute("readonly");
    expect(isConversationUnseen(row.id, row.updated_at, row.status)).toBe(true);

    // Editing the draft clears the stale error.
    fireEvent.change(box, { target: { value: "Try again now" } });
    expect(within(item).queryByRole("alert")).not.toBeInTheDocument();
  });

  it("says the reply wasn't sent when the session's host is offline", async () => {
    // WHY: the server's hold message promises a resend that only the chat
    // composer performs.
    const row = unreadConversation();
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    vi.mocked(sessionsApi.postEvent).mockRejectedValueOnce(
      new sessionsApi.ApiError(
        "The host for this session is offline. Your message will be sent when it reconnects.",
        503,
        sessionsApi.HOST_OFFLINE_CODE,
      ),
    );
    renderPage();

    await screen.findByTestId("inbox-unread");
    const item = expandUnread();
    const box = await typeAndSend(item, "Wake up");

    const alert = await within(item).findByRole("alert");
    expect(alert).toHaveTextContent(
      "The host for this session is offline, so the reply wasn’t sent.",
    );
    expect(alert).not.toHaveTextContent("will be sent when it reconnects");
    expect(box).toHaveValue("Wake up");
  });

  it("retries an untouched failed reply under the same stable id, an edited one under a new id", async () => {
    // WHY: an untouched retry reuses the id so the server dedupes a reply that
    // already landed, after a lost response or a refusal after saving.
    const row = unreadConversation();
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    vi.mocked(sessionsApi.postEvent)
      .mockRejectedValueOnce(new TypeError("Failed to fetch"))
      .mockRejectedValueOnce(
        new sessionsApi.ApiError("The runner didn't come online", 503, "runner_unavailable"),
      )
      .mockRejectedValueOnce(new Error("still down"))
      .mockResolvedValueOnce({ queued: true });
    renderPage();

    await screen.findByTestId("inbox-unread");
    const item = expandUnread();
    const box = await typeAndSend(item, "Ship it");
    expect(await within(item).findByRole("alert")).toHaveTextContent("Failed to fetch");
    fireEvent.click(within(item).getByRole("button", { name: "Send" }));
    expect(await within(item).findByRole("alert")).toHaveTextContent(
      "The runner didn't come online",
    );
    fireEvent.click(within(item).getByRole("button", { name: "Send" }));
    expect(await within(item).findByRole("alert")).toHaveTextContent("still down");
    fireEvent.change(box, { target: { value: "Ship it now" } });
    fireEvent.click(within(item).getByRole("button", { name: "Send" }));
    await waitFor(() => expect(sessionsApi.postEvent).toHaveBeenCalledTimes(4));

    const stableIds = vi
      .mocked(sessionsApi.postEvent)
      .mock.calls.map(([, event]) => (event.data as { stable_id: string }).stable_id);
    expect(stableIds[1]).toBe(stableIds[0]);
    expect(stableIds[2]).toBe(stableIds[0]);
    expect(stableIds[3]).not.toBe(stableIds[0]);
  });

  it("settles a successful retry at once, since the server may have deduped it", async () => {
    // WHY: a retry that matches a send that already ran starts no new turn,
    // so a "Reply sent" note would never clear.
    const row = unreadConversation();
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    vi.mocked(sessionsApi.postEvent)
      .mockRejectedValueOnce(new TypeError("Failed to fetch"))
      .mockResolvedValueOnce({ queued: true });
    renderPage();

    await screen.findByTestId("inbox-unread");
    const item = expandUnread();
    await typeAndSend(item, "Ship it");
    await within(item).findByRole("alert");
    fireEvent.click(within(item).getByRole("button", { name: "Send" }));

    await waitFor(() =>
      expect(within(item).getByRole("textbox", { name: /Reply to/ })).toHaveValue(""),
    );
    expect(within(item).queryByRole("status")).not.toBeInTheDocument();
    expect(within(item).queryByRole("alert")).not.toBeInTheDocument();
  });

  it("reports a policy-denied reply and keeps the draft and the row", async () => {
    const row = unreadConversation();
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    vi.mocked(sessionsApi.postEvent).mockResolvedValueOnce({ queued: false, denied: true });
    renderPage();

    await screen.findByTestId("inbox-unread");
    const item = expandUnread();
    const box = await typeAndSend(item, "rm -rf /");

    expect(await within(item).findByRole("alert")).toHaveTextContent(
      "A policy blocked this reply.",
    );
    expect(box).toHaveValue("rm -rf /");
    expect(screen.getByTestId("inbox-unread")).toBeInTheDocument();
  });

  it("keeps a draft across collapsing and re-expanding the card", async () => {
    const row = unreadConversation();
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    renderPage();

    await screen.findByTestId("inbox-unread");
    const item = expandUnread();
    fireEvent.change(within(item).getByRole("textbox", { name: /Reply to/ }), {
      target: { value: "Half-written" },
    });
    const toggle = within(item).getByRole("button", { name: /Unread Session/ });
    fireEvent.click(toggle);
    expect(within(item).queryByRole("textbox")).not.toBeInTheDocument();
    fireEvent.click(toggle);

    expect(within(item).getByRole("textbox", { name: /Reply to/ })).toHaveValue("Half-written");
  });

  it.each([
    ["Mark as read", "button"],
    ["Open session", "link"],
  ] as const)("drops a stale draft and error once %s clears the row", async (name, role) => {
    const row = unreadConversation();
    vi.mocked(sessionsApi.postEvent).mockRejectedValueOnce(new Error("boom"));
    const pushRows = renderWithRows([row]);

    await screen.findByTestId("inbox-unread");
    const item = expandUnread();
    await typeAndSend(item, "Never mind");
    await within(item).findByRole("alert");
    fireEvent.click(within(item).getByRole(role, { name: new RegExp(name) }));
    await waitFor(() => expect(screen.queryByTestId("inbox-unread")).not.toBeInTheDocument());

    pushRows([{ ...row, updated_at: Math.floor(Date.now() / 1000) + 60 }]);
    await screen.findByTestId("inbox-unread");
    const resurfaced = expandUnread();
    expect(within(resurfaced).getByRole("textbox", { name: /Reply to/ })).toHaveValue("");
    expect(within(resurfaced).queryByRole("alert")).not.toBeInTheDocument();
  });

  it("undoes an explicit Mark as unread when a reply is sent", async () => {
    const row = conversation({
      id: "sess_flagged",
      title: "Flagged Session",
      status: "idle",
      pending_elicitations_count: 0,
    });
    seedReadState([{ id: row.id, viewer_last_seen: row.updated_at - 1, viewer_unread: true }]);
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    renderPage();

    const item = await screen.findByTestId("inbox-unread");
    fireEvent.click(within(item).getByRole("button", { name: /Flagged Session/ }));
    await typeAndSend(item, "Ship it");

    await within(item).findByRole("status");
    expect(isExplicitlyUnread("sess_flagged")).toBe(false);
  });

  it("offers no reply box on a session shared read-only", async () => {
    // WHY: the server refuses user messages below edit access.
    const row = unreadConversation({ permission_level: 1 });
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    renderPage();

    await screen.findByTestId("inbox-unread");
    const item = expandUnread();
    expect(within(item).queryByRole("textbox")).not.toBeInTheDocument();
    expect(within(item).queryByRole("button", { name: "Send" })).not.toBeInTheDocument();
    expect(within(item).getByRole("link", { name: /Open session/ })).toBeInTheDocument();
  });
});

describe("InboxPage recency groups", () => {
  it("interleaves kinds newest first under recency headers", async () => {
    // WHY: items of every kind share one timeline, so a fresh reply sits
    // above an older approval — the approval still opens by default.
    const nowSeconds = Math.floor(Date.now() / 1000);
    const approvalRow = conversation({
      id: "sess_approval",
      title: "Approval Session",
      updated_at: nowSeconds - 3 * 86_400,
    });
    const unreadRow = unreadConversation({ updated_at: nowSeconds - 30 });
    vi.mocked(conversationsHook.useConversations).mockReturnValue(
      conversationsStub([approvalRow, unreadRow]),
    );
    vi.mocked(sessionsApi.getSession).mockResolvedValue({
      pendingElicitations: [rawElicitation("eli_1", "Approve this?")],
    } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
    renderPage();

    await screen.findByTestId("inbox-item");
    const regions = screen.getAllByRole("region");
    expect(regions.map((r) => r.getAttribute("aria-label"))).toEqual(["Just now", "This week"]);
    expect(within(regions[0]).getByTestId("inbox-unread")).toBeInTheDocument();
    expect(within(regions[1]).getByTestId("inbox-item")).toHaveAttribute("data-expanded", "true");
    // The header pill totals every kind; its label spells out the breakdown.
    expect(screen.getByText("1 approval · 1 unread")).toBeInTheDocument();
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
    const unreadRow = unreadConversation();
    vi.mocked(conversationsHook.useConversations).mockReturnValue(
      conversationsStub([approvalRow, unreadRow]),
    );
    vi.mocked(sessionsApi.getSession).mockResolvedValue({
      pendingElicitations: [rawElicitation("eli_1", "Approve this?")],
    } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
    renderPage();
  }

  it("shows every kind under All, then narrows to one kind per tab", async () => {
    renderMixedInbox();
    expect(await screen.findByTestId("inbox-item")).toBeInTheDocument();
    expect(screen.getByTestId("inbox-unread")).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "All" })).toHaveAttribute("aria-selected", "true");

    selectTab("Awaiting response");
    expect(screen.getByTestId("inbox-item")).toBeInTheDocument();
    expect(screen.queryByTestId("inbox-unread")).not.toBeInTheDocument();

    selectTab("Unread");
    expect(screen.getByTestId("inbox-unread")).toBeInTheDocument();
    expect(screen.queryByTestId("inbox-item")).not.toBeInTheDocument();
    // The header still totals every kind, so other tabs' contents stay visible.
    expect(screen.getByText("1 approval · 1 unread")).toBeInTheDocument();
  });

  it("restores the persisted tab on the next visit", async () => {
    renderMixedInbox();
    await screen.findByTestId("inbox-item");
    selectTab("Unread");
    expect(localStorage.getItem("omnigent:inbox-filter")).toBe("unread");
    cleanup();

    renderMixedInbox();
    expect(screen.getByRole("tab", { name: "Unread" })).toHaveAttribute("aria-selected", "true");
    expect(await screen.findByTestId("inbox-unread")).toBeInTheDocument();
    expect(screen.queryByTestId("inbox-item")).not.toBeInTheDocument();
  });

  it("shows a tab-specific empty state", async () => {
    renderPage();
    await screen.findByText("Nothing waiting on you");
    selectTab("Unread");
    expect(screen.getByText("You’re all caught up")).toBeInTheDocument();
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

  it("opens the interrupted card on the Unread tab, which hides a waiting approval", async () => {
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
    selectTab("Unread");
    expect(screen.getByTestId("inbox-interrupted")).toHaveAttribute("data-expanded", "true");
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

  it("keeps the card and explains when the host is still offline, retrying under the same id", async () => {
    const row = interruptedConversation("sess_interrupted_offline", { host_online: false });
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([row]));
    vi.mocked(sessionsApi.postEvent).mockRejectedValueOnce(
      new sessionsApi.ApiError("The host is offline.", 503, sessionsApi.HOST_OFFLINE_CODE),
    );
    renderPage();

    const item = await screen.findByTestId("inbox-interrupted");
    expect(within(item).getByText(/The host is still offline/)).toBeInTheDocument();
    fireEvent.click(within(item).getByRole("button", { name: "Resume" }));
    expect(await within(item).findByRole("alert")).toHaveTextContent(
      "The host for this session is still offline, so the run can’t resume yet.",
    );
    expect(screen.getByTestId("inbox-interrupted")).toBeInTheDocument();

    fireEvent.click(within(item).getByRole("button", { name: "Resume" }));
    await waitFor(() => expect(screen.queryByTestId("inbox-interrupted")).toBeNull());
    const [first, second] = vi.mocked(sessionsApi.postEvent).mock.calls;
    expect(second![1]).toEqual(first![1]);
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
      selectTab("Unread");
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
    selectTab("Unread");
    selectTab("All");

    expect(screen.queryByText("Ramp up the flag")).toBeNull();
  });

  it("keeps an expanded suggestion on the Unread tab after it is marked read", () => {
    const item = suggestion();
    const update = vi.fn().mockResolvedValue(true);
    stub({ items: [item], unreadCount: 1, update });
    renderPage();
    selectTab("Unread");
    expect(vi.mocked(proactiveInboxHook.useProactiveInbox).mock.lastCall?.[1]).toEqual(["unread"]);

    fireEvent.click(
      screen.getByRole("button", { name: /Omni Advisor · Suggested follow-up.*Ramp up the flag/ }),
    );
    // The hook drops the read item from the unread-only list.
    stub({ items: [], unreadCount: 0, update });
    selectTab("All");
    selectTab("Unread");

    expect(screen.getByText("The PR merged yesterday.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Ramp to 50%" })).toBeInTheDocument();

    // Collapsing lets it go while the unread-only list is still reloading.
    fireEvent.click(
      screen.getByRole("button", { name: /Omni Advisor · Suggested follow-up.*Ramp up the flag/ }),
    );
    expect(screen.queryByTestId("inbox-suggestion")).toBeNull();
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

  it("keeps an expanded suggestion pinned on Unread until the server accepts its dismissal", async () => {
    window.localStorage.setItem("omnigent:inbox-filter", "unread");
    const update = vi.fn().mockResolvedValueOnce(true).mockResolvedValueOnce(false);
    stub({ items: [suggestion()], unreadCount: 1, update });
    const page = renderPage();
    // Expanding marks it read; the Unread list no longer lists it, so the pin shows it.
    fireEvent.click(
      screen.getByRole("button", { name: /Omni Advisor · Suggested follow-up.*Ramp up the flag/ }),
    );
    stub({ items: [], unreadCount: 0, update });
    page.rerenderPage();
    expect(screen.getByTestId("inbox-suggestion")).toBeInTheDocument();

    // The dismissal fails: the card stays, so the viewer can retry.
    fireEvent.pointerDown(screen.getByRole("button", { name: /Dismiss/ }), {
      button: 0,
      ctrlKey: false,
    });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Not now" }));
    await waitFor(() => expect(update).toHaveBeenCalledWith("sug_1", { resolution: "not_now" }));
    await act(async () => {});
    page.rerenderPage();
    expect(screen.getByTestId("inbox-suggestion")).toBeInTheDocument();

    // The retry is accepted: the pin goes with it.
    update.mockResolvedValueOnce(true);
    fireEvent.pointerDown(screen.getByRole("button", { name: /Dismiss/ }), {
      button: 0,
      ctrlKey: false,
    });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Not now" }));
    await waitFor(() => expect(screen.queryByTestId("inbox-suggestion")).toBeNull());
  });

  it("hides a dismissed suggestion at once outside Unread, where no pin holds it", async () => {
    window.localStorage.setItem("omnigent:inbox-filter", "all");
    const update = vi.fn().mockReturnValue(new Promise<boolean>(() => {}));
    stub({ items: [suggestion()], unreadCount: 1, update });
    const page = renderPage();
    fireEvent.click(
      screen.getByRole("button", { name: /Omni Advisor · Suggested follow-up.*Ramp up the flag/ }),
    );
    fireEvent.pointerDown(screen.getByRole("button", { name: /Dismiss/ }), {
      button: 0,
      ctrlKey: false,
    });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Not now" }));

    // The hook drops the card from its list while the PATCH is in flight.
    stub({ items: [], unreadCount: 0, update });
    page.rerenderPage();
    expect(screen.queryByTestId("inbox-suggestion")).toBeNull();
  });

  it("dismisses with a reason from the menu", async () => {
    const update = vi.fn().mockResolvedValue(true);
    stub({ items: [suggestion({ status: "read" })], update });
    renderPage();

    fireEvent.click(
      screen.getByRole("button", { name: /Omni Advisor · Suggested follow-up.*Ramp up the flag/ }),
    );
    fireEvent.pointerDown(screen.getByRole("button", { name: /Dismiss/ }), {
      button: 0,
      ctrlKey: false,
    });
    fireEvent.click(await screen.findByRole("menuitem", { name: "Useful, no action needed" }));

    expect(update).toHaveBeenCalledWith("sug_1", { resolution: "useful" });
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

  it("clears every unread kind in one click and leaves approvals for an answer", async () => {
    // WHY: each kind keeps its own read state; one click must reach all of them.
    const unread = unreadConversation();
    const approval = conversation({ id: "sess_approval", title: "Approval Session" });
    vi.mocked(conversationsHook.useConversations).mockReturnValue(
      conversationsStub([unread, approval]),
    );
    vi.mocked(sessionsApi.getSession).mockResolvedValue({
      pendingElicitations: [rawElicitation("eli_1", "Run the migration?")],
    } as unknown as Awaited<ReturnType<typeof sessionsApi.getSession>>);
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
    const update = vi.fn().mockResolvedValue(true);
    vi.mocked(proactiveInboxHook.useProactiveInbox).mockReturnValue(
      proactiveInboxStub({
        items: [suggestionItem({}), suggestionItem({ id: "sug_read", status: "read" })],
        unreadCount: 1,
        update,
      }),
    );
    renderPage();
    await screen.findByTestId("inbox-unread");

    fireEvent.click(screen.getByRole("button", { name: "Mark all as read" }));

    await waitFor(() => expect(screen.queryByTestId("inbox-unread")).not.toBeInTheDocument());
    expect(isConversationUnseen(unread.id, unread.updated_at, unread.status)).toBe(false);
    expect(getSeenCommentIds().has("cm_1")).toBe(true);
    expect(markRead).toHaveBeenCalledWith("run");
    expect(update).toHaveBeenCalledOnce();
    expect(update).toHaveBeenCalledWith("sug_unread", { status: "read" }, expect.anything());
    expect(await screen.findByTestId("inbox-item")).toBeInTheDocument();
  });

  it("on the advisor tab marks only that agent's unread suggestions", () => {
    const update = vi.fn().mockResolvedValue(true);
    vi.mocked(proactiveInboxHook.useProactiveInbox).mockReturnValue(
      proactiveInboxStub({
        items: [
          suggestionItem({ id: "sug_advisor" }),
          suggestionItem({ id: "sug_other", agentId: "agent_other", title: "Other agent" }),
        ],
        unreadCount: 2,
        update,
      }),
    );
    renderPage();
    selectTab("Omni Advisor");

    fireEvent.click(screen.getByRole("button", { name: "Mark all as read" }));

    expect(update).toHaveBeenCalledOnce();
    expect(update).toHaveBeenCalledWith("sug_advisor", { status: "read" }, expect.anything());
  });

  it("reaches unread suggestions past the loaded pages", async () => {
    // WHY: the header's unread total counts suggestions no page has loaded yet.
    const update = vi.fn().mockResolvedValue(true);
    vi.mocked(proactiveInboxHook.useProactiveInbox).mockReturnValue(
      proactiveInboxStub({
        items: [suggestionItem({ id: "sug_read", status: "read" })],
        unreadCount: 2,
        hasNextPage: true,
        update,
      }),
    );
    vi.mocked(proactiveInboxApi.listSuggestions)
      .mockResolvedValueOnce({
        data: [suggestionItem({ id: "sug_older" })],
        nextCursor: "cursor_1",
        unreadCount: 2,
        unreadCountCapped: false,
      })
      .mockResolvedValueOnce({
        data: [suggestionItem({ id: "sug_oldest" })],
        nextCursor: null,
        unreadCount: 2,
        unreadCountCapped: false,
      });
    renderPage();

    fireEvent.click(screen.getByRole("button", { name: "Mark all as read" }));

    await waitFor(() => expect(update).toHaveBeenCalledTimes(2));
    expect(proactiveInboxApi.listSuggestions).toHaveBeenNthCalledWith(1, null, ["unread"]);
    expect(proactiveInboxApi.listSuggestions).toHaveBeenNthCalledWith(2, "cursor_1", ["unread"]);
    expect(update).toHaveBeenCalledWith("sug_older", { status: "read" }, expect.anything());
    expect(update).toHaveBeenCalledWith("sug_oldest", { status: "read" }, expect.anything());
  });

  it("reports failed suggestions in one toast", async () => {
    const toasts: unknown[] = [];
    const onToast = (e: Event) => toasts.push((e as CustomEvent).detail.content);
    window.addEventListener("omnigent:toast", onToast);
    onTestFinished(() => window.removeEventListener("omnigent:toast", onToast));
    const update = vi.fn((_id: string, _change: unknown, options?: { onError?: () => void }) => {
      options?.onError?.();
      return Promise.resolve(false);
    });
    vi.mocked(proactiveInboxHook.useProactiveInbox).mockReturnValue(
      proactiveInboxStub({
        items: ["sug_a", "sug_b", "sug_c"].map((id) => suggestionItem({ id })),
        unreadCount: 3,
        update,
      }),
    );
    renderPage();

    fireEvent.click(screen.getByRole("button", { name: "Mark all as read" }));

    await waitFor(() =>
      expect(toasts).toEqual(["Couldn’t mark 3 suggestions as read. Try again."]),
    );
    expect(update).toHaveBeenCalledTimes(3);
  });

  it("still marks the loaded suggestions when listing the rest fails", async () => {
    const toasts: unknown[] = [];
    const onToast = (e: Event) => toasts.push((e as CustomEvent).detail.content);
    window.addEventListener("omnigent:toast", onToast);
    onTestFinished(() => window.removeEventListener("omnigent:toast", onToast));
    const update = vi.fn().mockResolvedValue(true);
    vi.mocked(proactiveInboxHook.useProactiveInbox).mockReturnValue(
      proactiveInboxStub({
        items: [suggestionItem({})],
        unreadCount: 5,
        hasNextPage: true,
        update,
      }),
    );
    vi.mocked(proactiveInboxApi.listSuggestions).mockRejectedValueOnce(new Error("offline"));
    renderPage();

    fireEvent.click(screen.getByRole("button", { name: "Mark all as read" }));

    await waitFor(() =>
      expect(toasts).toEqual([
        "Couldn’t load every unread suggestion, so some are still unread. Try again.",
      ]),
    );
    expect(update).toHaveBeenCalledOnce();
    expect(update).toHaveBeenCalledWith("sug_unread", { status: "read" }, expect.anything());
  });

  it("says when listing stops at the page cap on a server without one-call marking", async () => {
    // WHY: the run leaves the rest unread on purpose, and the user needs to know to click again.
    const toasts: unknown[] = [];
    const onToast = (e: Event) => toasts.push((e as CustomEvent).detail.content);
    window.addEventListener("omnigent:toast", onToast);
    onTestFinished(() => window.removeEventListener("omnigent:toast", onToast));
    const update = vi.fn().mockResolvedValue(true);
    vi.mocked(proactiveInboxHook.useProactiveInbox).mockReturnValue(
      proactiveInboxStub({ items: [], unreadCount: 5_000, hasNextPage: true, update }),
    );
    let listed = 0;
    vi.mocked(proactiveInboxApi.listSuggestions).mockImplementation(async () => {
      listed += 1;
      return {
        data: [suggestionItem({ id: `sug_${listed}` })],
        nextCursor: `cursor_${listed}`,
        unreadCount: 5_000,
        unreadCountCapped: true,
      };
    });
    renderPage();

    fireEvent.click(screen.getByRole("button", { name: "Mark all as read" }));

    await waitFor(() =>
      expect(toasts).toEqual([
        "Stopped partway through your suggestions. Click Mark all as read again to continue.",
      ]),
    );
    expect(proactiveInboxApi.listSuggestions).toHaveBeenCalledTimes(20);
    expect(update).toHaveBeenCalledTimes(20);
  });

  it("uses one call for every suggestion when the server offers it", async () => {
    const markAllRead = vi.fn().mockResolvedValue("done");
    const update = vi.fn().mockResolvedValue(true);
    vi.mocked(proactiveInboxHook.useProactiveInbox).mockReturnValue(
      proactiveInboxStub({
        items: [suggestionItem({})],
        unreadCount: 40,
        hasNextPage: true,
        canMarkAllRead: true,
        markAllRead,
        update,
      }),
    );
    renderPage();

    fireEvent.click(screen.getByRole("button", { name: "Mark all as read" }));
    await waitFor(() => expect(markAllRead).toHaveBeenCalledWith(null));
    expect(update).not.toHaveBeenCalled();
    expect(proactiveInboxApi.listSuggestions).not.toHaveBeenCalled();
    cleanup();

    renderPage();
    selectTab("Omni Advisor");
    fireEvent.click(screen.getByRole("button", { name: "Mark all as read" }));
    await waitFor(() => expect(markAllRead).toHaveBeenLastCalledWith("agent_advisor"));
  });

  it.each([
    ["failed", "Couldn’t mark every suggestion as read. Try again."],
    [
      "partial",
      "Stopped partway through your suggestions. Click Mark all as read again to continue.",
    ],
  ])("reports a %s mark-all in one toast", async (outcome, message) => {
    const toasts: unknown[] = [];
    const onToast = (e: Event) => toasts.push((e as CustomEvent).detail.content);
    window.addEventListener("omnigent:toast", onToast);
    onTestFinished(() => window.removeEventListener("omnigent:toast", onToast));
    vi.mocked(proactiveInboxHook.useProactiveInbox).mockReturnValue(
      proactiveInboxStub({
        items: [suggestionItem({}), suggestionItem({ id: "sug_2" })],
        unreadCount: 2,
        canMarkAllRead: true,
        markAllRead: vi.fn().mockResolvedValue(outcome),
      }),
    );
    renderPage();

    fireEvent.click(screen.getByRole("button", { name: "Mark all as read" }));

    await waitFor(() => expect(toasts).toEqual([message]));
  });

  it("is offered only while the tab lists something unread", async () => {
    renderPage();
    expect(screen.queryByRole("button", { name: "Mark all as read" })).toBeNull();
    cleanup();

    const unread = unreadConversation();
    vi.mocked(conversationsHook.useConversations).mockReturnValue(conversationsStub([unread]));
    renderPage();
    await screen.findByTestId("inbox-unread");
    expect(screen.getByRole("button", { name: "Mark all as read" })).toBeInTheDocument();
    selectTab("Awaiting response");
    expect(screen.queryByRole("button", { name: "Mark all as read" })).toBeNull();
  });

  it("stays off Awaiting response while an earlier click is still marking", async () => {
    // WHY: tabs stay switchable mid-run, and the pending run must not carry the button over.
    let settle: (accepted: boolean) => void = () => {};
    const update = vi.fn(
      () =>
        new Promise<boolean>((resolve) => {
          settle = resolve;
        }),
    );
    vi.mocked(proactiveInboxHook.useProactiveInbox).mockReturnValue(
      proactiveInboxStub({ items: [suggestionItem({})], unreadCount: 1, update }),
    );
    renderPage();

    fireEvent.click(screen.getByRole("button", { name: "Mark all as read" }));
    expect(update).toHaveBeenCalledOnce();
    expect(screen.getByRole("button", { name: "Mark all as read" })).toBeDisabled();
    selectTab("Awaiting response");
    expect(screen.queryByRole("button", { name: "Mark all as read" })).toBeNull();

    await act(async () => settle(true));
    selectTab("All");
    expect(screen.getByRole("button", { name: "Mark all as read" })).toBeEnabled();
  });
});

describe("the Inbox in ⌘K", () => {
  /** Markup without React's generated ids, which count every `useId` call in the tree. */
  const markup = (element: HTMLElement) => element.innerHTML.replace(/:r[0-9a-z]+:/g, ":id:");
  const command = (label: string) =>
    registeredPaletteCommands().find((candidate) => candidate.label === label);

  beforeEach(() => {
    inboxPaletteCommands.renders = 0;
  });
  afterEach(() => usePaletteCommandsStore.setState({ groups: {} }));

  it("mounts nothing with quick_pick_palette off, and the page renders the same", async () => {
    vi.mocked(conversationsHook.useConversations).mockReturnValue(
      conversationsStub([unreadConversation()]),
    );
    const off = renderPage(undefined, false, { quick_pick_palette: false });
    await screen.findByTestId("inbox-unread");
    const withoutCommands = markup(off.container);
    expect(inboxPaletteCommands.renders).toBe(0);
    expect(registeredPaletteCommands()).toEqual([]);
    off.unmount();

    // The commands render nothing themselves, so turning the flag on changes no markup.
    const on = renderPage(undefined, false, { quick_pick_palette: true });
    await screen.findByTestId("inbox-unread");
    expect(inboxPaletteCommands.renders).toBeGreaterThan(0);
    expect(markup(on.container)).toBe(withoutCommands);
  });

  it("marks an unread card read and switches the tab from ⌘K, as the card and tabs do", async () => {
    vi.mocked(conversationsHook.useConversations).mockReturnValue(
      conversationsStub([unreadConversation()]),
    );
    renderPage(undefined, false, { quick_pick_palette: true });
    await screen.findByTestId("inbox-unread");

    act(() => command("Mark “Unread Session” as read")!.run());
    await waitFor(() => expect(screen.queryByTestId("inbox-unread")).not.toBeInTheDocument());

    const filter = expectSetting(registeredPaletteCommands(), "Inbox filter", { current: "All" });
    await act(async () => chooseSettingValue(filter, "Unread"));
    expect(screen.getByRole("tab", { name: "Unread" })).toHaveAttribute("aria-selected", "true");
    expect(localStorage.getItem("omnigent:inbox-filter")).toBe("unread");
  });

  it("expands a collapsed unread card and focuses its reply field from ⌘K's Reply", async () => {
    vi.mocked(conversationsHook.useConversations).mockReturnValue(
      conversationsStub([unreadConversation()]),
    );
    renderPage(undefined, false, { quick_pick_palette: true });
    const item = await screen.findByTestId("inbox-unread");
    expect(within(item).queryByRole("textbox", { name: /Reply to/ })).toBeNull();

    act(() => command("Reply to “Unread Session”…")!.run());
    const box = await within(item).findByRole<HTMLTextAreaElement>("textbox", {
      name: /Reply to/,
    });
    await waitFor(() => expect(box).toHaveFocus());
    // Replying from ⌘K leaves the card unread until the reply sends.
    expect(screen.getByTestId("inbox-unread")).toBeInTheDocument();

    // Asked again on the open card, it comes back to the draft with the caret after it.
    fireEvent.change(box, { target: { value: "Check the parser" } });
    act(() => box.blur());
    act(() => command("Reply to “Unread Session”…")!.run());
    await waitFor(() => expect(box).toHaveFocus());
    expect([box.selectionStart, box.selectionEnd]).toEqual([16, 16]);
  });

  it("offers no Reply on a card the viewer can't edit", async () => {
    vi.mocked(conversationsHook.useConversations).mockReturnValue(
      conversationsStub([unreadConversation({ permission_level: 1 })]),
    );
    renderPage(undefined, false, { quick_pick_palette: true });
    await screen.findByTestId("inbox-unread");
    expect(command("Open “Unread Session”")).toBeDefined();
    expect(command("Reply to “Unread Session”…")).toBeUndefined();
  });
});
