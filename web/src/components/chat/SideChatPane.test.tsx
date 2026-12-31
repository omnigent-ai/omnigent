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
import { useSharedSessionDraft } from "@/grid/sharedSessionDraft";
import { createPortal } from "react-dom";
import { createRef, StrictMode } from "react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import type { ReactNode } from "react";
import type { ComposerMicButtonProps } from "@/components/ComposerMicButton";
import { toast } from "sonner";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import { writeAlwaysSteer } from "@/lib/alwaysSteerPreferences";
import { writeSubmitWithModEnter } from "@/lib/composerSendShortcutPreferences";
import * as filesApi from "@/lib/filesApi";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { SESSION_MENTION_HINT } from "@/lib/composerMentions";
import {
  COMPOSER_SUGGESTION_TEXT_CLASS,
  SHELL_MENTION_REFUSAL,
  SHELL_OWNER_REFUSAL,
  SHELL_QUOTE_REFUSAL,
  SHELL_REVIEW_COMMENT_REFUSAL,
} from "@/components/composer/composerHighlight";
import { resetFactoryQuestionAnswers } from "@/lib/factoryQuestionAnswer";
import type { Comment } from "@/hooks/useComments";
import { serializeReplyDraft, type StoredReplyDraft } from "@/lib/replyDraft";
import { clearSessionDrafts, getSessionDraft, setSessionDraft } from "@/lib/sessionDrafts";
import * as sessionsApi from "@/lib/sessionsApi";
import type { Session } from "@/lib/types";
import { LEVEL_MANAGE } from "@/lib/permissionsApi";
import type * as ChatStoreModule from "@/store/chatStore";
import type * as AgentLabelsModule from "@/lib/agentLabels";
import type * as PermissionsModule from "@/hooks/usePermissions";
import type * as UseChildSessionsModule from "@/hooks/useChildSessions";
import type * as UseConversationsModule from "@/hooks/useConversations";
import type * as UseWorkspaceChangedFilesModule from "@/hooks/useWorkspaceChangedFiles";
import { gridCellComposerKey, useChatStore, type ChatState } from "@/store/chatStore";
import { conversationRegistry } from "@/store/conversationRegistry";
import { itemsToBlocks } from "@/lib/itemsToBlocks";
import { TooltipProvider } from "@/components/ui/tooltip";
import * as CodeMirrorModule from "@/components/composer/engine/codeMirrorComposerModule";
import {
  codeMirrorComposerLoad,
  resetCodeMirrorComposerLoadForTests,
} from "@/components/composer/engine/codeMirrorComposerLoader";
import { composerTargetOf } from "@/components/composer/engine/composerInput";
import { insertComposerText } from "@/lib/composerText";
import { COMMAND_TOKEN_CLASS } from "@/components/composer/commandToken";
import {
  resetDesignOutbox,
  useDesignOutbox,
} from "@/components/BrowserPane/designTools/core/designOutbox";
import { queueSpaceComposerQuote, resetSpaceComposerQuotes } from "@/lib/spaceComposerQuotes";
import { FactoryHomeSpaceComposer } from "@/projectHome/FactoryHomeSpaceComposer";
import {
  openSpaceComposerDock,
  resetSpaceComposerDock,
  useSpaceComposerDock,
} from "@/lib/spaceComposerDock";
import { HostedSpaceComposerPopover } from "@/spaces/host/SpaceComposerPopover";
import { SideChatPane } from "./SideChatPane";

vi.mock("@/store/chatStore", async (importOriginal) => ({
  ...(await importOriginal<typeof ChatStoreModule>()),
  ensureConversationStreamed: vi.fn().mockResolvedValue(undefined),
}));

// The menu is stubbed to a bare trigger that calls its attach handler; the menu itself is not under test here.
vi.mock("@/components/composer/ComposerAddMenu", () => ({
  ComposerAddMenu: ({ testIdPrefix, onAttach }: { testIdPrefix: string; onAttach: () => void }) => (
    <button
      type="button"
      aria-label="Add"
      data-testid={`${testIdPrefix}-attach`}
      onClick={onAttach}
    />
  ),
}));
const mic = vi.hoisted(() => ({ current: null as ComposerMicButtonProps | null }));
vi.mock("@/components/ComposerMicButton", () => ({
  ComposerMicButton: (props: ComposerMicButtonProps) => {
    mic.current = props;
    return null;
  },
}));
const mockSession = vi.hoisted(() => ({
  labels: {} as Record<string, string>,
  snapshot: {} as Partial<Session>,
}));
// A conversation id whose snapshot the mock should report as still loading.
const loadingSession = vi.hoisted(() => ({ id: null as string | null }));
const failedSession = vi.hoisted(() => ({ id: null as string | null }));
// A conversation id whose snapshot hasn't arrived: like the real hook, it reports no session yet.
const unfetchedSession = vi.hoisted(() => ({ id: null as string | null }));
vi.mock("@/hooks/useSession", async (importOriginal) => ({
  sessionQueryOptions: (await importOriginal<{ sessionQueryOptions: unknown }>())
    .sessionQueryOptions,
  useSession: (id?: string | null) => ({
    session:
      id && (id === failedSession.id || id === unfetchedSession.id)
        ? null
        : { ...mockSession.snapshot, labels: mockSession.labels },
    isLoading: id != null && (id === loadingSession.id || id === unfetchedSession.id),
    error: id && id === failedSession.id ? new Error("Snapshot unavailable") : null,
  }),
}));
// A project Home's Reply composer checks edit access through the sidebar's sessions.
vi.mock("@/hooks/usePermissions", async (importOriginal) => ({
  ...(await importOriginal<typeof PermissionsModule>()),
  useCanEdit: () => true,
}));
const skillsFixture = vi.hoisted(() => ({
  current: {
    skills: [] as { name: string; description: string }[],
    skillsStatus: null as string | null,
  },
  lastOptions: null as { target: unknown; enabled?: boolean; starting?: boolean } | null,
}));
vi.mock("@/hooks/useSkills", () => ({
  useSkills: (options: { target: unknown; enabled?: boolean; starting?: boolean }) => {
    skillsFixture.lastOptions = options;
    return { ...skillsFixture.current, refetch: vi.fn() };
  },
}));
// The "@" picker's listings are fixed here, and record who asked for them: a side
// chat must never ask for its own.
const mentionListing = vi.hoisted(() => ({
  rootEntries: [] as unknown[],
  rootLoading: false,
  environmentLoading: false,
  searchHits: [] as unknown[],
  declaredHarnesses: new Set<string>(["claude-sdk"]),
  workspaceQueries: [] as { owner?: string; enabled?: boolean }[],
  environmentQueries: [] as { owner?: string; enabled?: boolean }[],
  directoryQueries: [] as { owner?: string; dirPath: string | null }[],
  searchQueries: [] as { owner?: string; query: string }[],
  childOwners: [] as unknown[],
  searchEnabled: [] as boolean[],
  catalogEnabled: [] as boolean[],
}));
vi.mock("@/hooks/useWorkspaceChangedFiles", async (importOriginal) => ({
  ...(await importOriginal<typeof UseWorkspaceChangedFilesModule>()),
  useWorkspaceAllFiles: (owner?: string, options?: { enabled?: boolean }) => {
    mentionListing.workspaceQueries.push({ owner, enabled: options?.enabled });
    return {
      data:
        options?.enabled === false
          ? undefined
          : { available: true, data: mentionListing.rootEntries },
      isLoading: options?.enabled !== false && mentionListing.rootLoading,
    };
  },
  useWorkspaceEnvironment: (owner?: string, options?: { enabled?: boolean }) => {
    mentionListing.environmentQueries.push({ owner, enabled: options?.enabled });
    return { isLoading: options?.enabled === true && mentionListing.environmentLoading };
  },
  useWorkspaceDirectory: (owner: string | undefined, dirPath: string | null) => {
    mentionListing.directoryQueries.push({ owner, dirPath });
    return { data: undefined, isLoading: false };
  },
  useWorkspaceFileSearch: (owner: string | undefined, query: string) => {
    mentionListing.searchQueries.push({ owner, query });
    return { data: undefined };
  },
}));
vi.mock("@/hooks/useChildSessions", async (importOriginal) => ({
  ...(await importOriginal<typeof UseChildSessionsModule>()),
  useChildSessions: (owner: string | null) => {
    mentionListing.childOwners.push(owner);
    return { children: [] };
  },
}));
vi.mock("@/hooks/useConversations", async (importOriginal) => ({
  ...(await importOriginal<typeof UseConversationsModule>()),
  useSessionSearch: (query: string, _scope: string, options: { enabled?: boolean }) => {
    mentionListing.searchEnabled.push(options.enabled === true);
    return {
      data: options.enabled && query ? { pages: [{ data: mentionListing.searchHits }] } : undefined,
    };
  },
}));
vi.mock("@/lib/agentLabels", async (importOriginal) => ({
  ...(await importOriginal<typeof AgentLabelsModule>()),
  // The harness-capability read is not under test here; keep it from fetching /v1/harnesses.
  useWorkspaceTrustPreAnsweredHarnesses: () => new Set<string>(),
  // The declared set lets the in-process harness below run its slash menu beside "@".
  useFileMentionHarnesses: (enabled = true) => {
    mentionListing.catalogEnabled.push(enabled);
    return mentionListing.declaredHarnesses;
  },
}));

const initialStoreState = useChatStore.getState();
const send = vi.fn<ChatState["send"]>();
const sendSlashCommand = vi.fn<ChatState["sendSlashCommand"]>();
const childId = "conv_side_child";
const queryClient = new QueryClient();
const renderPane = (ui: ReactNode) =>
  render(ui, {
    wrapper: ({ children }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    ),
  });

/** The child's sent user message, as the transcript shows it for "Copy to composer". */
function seedSentMessage(text = "Why did this build fail?") {
  conversationRegistry.acquire(childId).setState({
    sessionStatus: "idle",
    blocks: itemsToBlocks([
      {
        id: "sent",
        response_id: "turn",
        type: "message",
        role: "user",
        status: "completed",
        content: [
          { type: "input_file", file_id: "file_log", filename: "build.log" },
          { type: "input_text", text },
        ],
      },
    ]),
  });
}

beforeEach(() => {
  mockSession.labels = {};
  mockSession.snapshot = {};
  loadingSession.id = null;
  unfetchedSession.id = null;
  failedSession.id = null;
  conversationRegistry.clear();
  send.mockReset().mockResolvedValue(undefined);
  sendSlashCommand.mockReset().mockResolvedValue(undefined);
  skillsFixture.current = { skills: [], skillsStatus: null };
  skillsFixture.lastOptions = null;
  vi.spyOn(sessionsApi, "interrupt").mockResolvedValue({ queued: true });
  vi.spyOn(sessionsApi, "stopSession").mockResolvedValue({ queued: true });
  vi.spyOn(toast, "error").mockReturnValue("interrupt_error");
  useChatStore.setState({
    ...initialStoreState,
    conversationId: "conv_main",
    sessionStatus: "idle",
    status: "idle",
    blockedOn: null,
    backgroundTaskCount: 0,
    sideChatDrafts: {},
    sideChatComposers: {},
    send,
    sendSlashCommand,
  });
  conversationRegistry.acquire(childId).setState({
    sessionHarness: "codex-native",
    boundAgentId: "agent_side",
    sessionStatus: "running",
    loadingConversation: false,
  });
});

afterEach(() => {
  cleanup();
  queryClient.clear();
  vi.restoreAllMocks();
  conversationRegistry.clear();
  useChatStore.setState(initialStoreState);
  localStorage.clear();
});

describe("undelivered startup messages", () => {
  it("shows a failed session's first message and its recovery action in a grid", () => {
    const lost = "Summarize the open PRs";
    conversationRegistry.acquire(childId).setState({
      failedInputs: [{ pendingId: "pending_first", content: [{ type: "input_text", text: lost }] }],
    });
    renderPane(
      <MemoryRouter>
        <SideChatPane childId={childId} fullSession />
      </MemoryRouter>,
    );

    const notice = screen.getByTestId("message-undelivered");
    expect(notice).toHaveTextContent("Not delivered");
    expect(screen.getByText(lost)).toBeTruthy();
    expect(
      within(notice).getByRole("button", { name: "Copy message to new session" }),
    ).toBeEnabled();
  });
});

describe("design tool requests", () => {
  it.each([false, true])(
    "lists the chat's unsent design requests once (full session: %s)",
    async (fullSession) => {
      await act(async () =>
        useDesignOutbox.setState({
          requests: [
            {
              id: "design_1",
              tabId: childId,
              conversationId: childId,
              label: "Draw: bigger",
              text: "Bigger",
              files: [],
              status: "failed",
              error: "Couldn't send",
            },
          ],
        }),
      );
      renderPane(
        <MemoryRouter>
          <SideChatPane childId={childId} fullSession={fullSession} />
        </MemoryRouter>,
      );
      expect(await screen.findByTestId("design-outbox-strip")).toHaveTextContent("Draw: bigger");
      expect(screen.getAllByTestId("design-outbox-strip")).toHaveLength(1);
      act(() => resetDesignOutbox());
    },
  );
});

describe("editing a sent side-chat message", () => {
  it("copies the message's text and @-mention into this side chat's composer", async () => {
    // The side-chat composer has no mention picker, so the mention returns as the
    // marker it was sent with.
    const withMention = "[Attached: src/app.ts]\n\nWhy did this build fail?";
    seedSentMessage(withMention);
    useChatStore.setState({
      sideChatComposers: {
        [childId]: { text: "", files: [], settings: { modelOverride: "m" } },
      },
    });
    renderPane(<SideChatPane childId={childId} />);

    fireEvent.click(screen.getByRole("button", { name: "Copy to composer" }));

    const input = screen.getByTestId("side-chat-input");
    await waitFor(() => expect(input).toHaveValue(withMention));
    const composer = useChatStore.getState().sideChatComposers[childId];
    expect(composer?.files).toEqual([]);
    expect(composer?.settings).toEqual({ modelOverride: "m" });
    expect(input).toHaveFocus();
    // The sent message stays in the side chat's transcript.
    expect(screen.getByText("Why did this build fail?", { selector: "p, p *" })).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Send side question" }));
    await waitFor(() => expect(send).toHaveBeenCalledTimes(1));
    expect(send.mock.calls[0]![0]).toBe(withMention);
  });

  it("asks before replacing the side chat's draft", async () => {
    seedSentMessage();
    const draft = { text: "", files: [], quotes: [{ id: "q", before: "", text: "quoted" }] };
    useChatStore.setState({ sideChatComposers: { [childId]: draft } });
    renderPane(<SideChatPane childId={childId} />);

    fireEvent.click(screen.getByRole("button", { name: "Copy to composer" }));
    fireEvent.click(
      within(await screen.findByRole("dialog", { name: "Replace your draft?" })).getByRole(
        "button",
        { name: "Keep draft" },
      ),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(useChatStore.getState().sideChatComposers[childId]?.quotes).toEqual(draft.quotes);

    fireEvent.click(screen.getByRole("button", { name: "Copy to composer" }));
    const dialog = await screen.findByRole("dialog", { name: "Replace your draft?" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Replace draft" }));

    await waitFor(() =>
      expect(screen.getByTestId("side-chat-input")).toHaveValue("Why did this build fail?"),
    );
    expect(useChatStore.getState().sideChatComposers[childId]).toMatchObject({ quotes: [] });
    await waitFor(() => expect(screen.getByTestId("side-chat-input")).toHaveFocus());
  });

  it("is not offered in a read-only side chat", () => {
    seedSentMessage();
    renderPane(<SideChatPane childId={childId} readOnly />);
    expect(screen.getByText("Why did this build fail?")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Copy to composer" })).toBeNull();
  });
});

describe("side-chat working indicator", () => {
  it("shows the full session history and live state without exposing a read-only composer", () => {
    const entry = conversationRegistry.acquire(childId);
    entry.setState({ sessionHarness: "openai-agents", loadingConversation: true });
    renderPane(<SideChatPane childId={childId} fullSession readOnly />);
    expect(screen.getByRole("status")).toHaveTextContent("Loading session");
    act(() =>
      entry.setState({
        loadingConversation: false,
        blocks: itemsToBlocks([
          {
            id: "history",
            response_id: "turn",
            type: "message",
            role: "user",
            status: "completed",
            content: [{ type: "input_text", text: "Earlier session history" }],
          },
        ]),
      }),
    );
    expect(screen.getByText("Earlier session history")).toBeInTheDocument();
    expect(screen.getByTestId("working-indicator")).toBeInTheDocument();
    act(() =>
      entry.setState({
        blocks: [
          ...entry.getState().blocks,
          ...itemsToBlocks([
            {
              id: "reply",
              response_id: "turn",
              type: "message",
              role: "assistant",
              status: "completed",
              phase: "final_answer",
              content: [{ type: "output_text", text: "Hello!" }],
            },
          ]),
        ],
      }),
    );
    expect(screen.getByText("Hello!")).toBeVisible();
    expect(screen.queryByTestId("working-indicator")).toBeNull();
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(localStorage.getItem(`omnigent.sideChatInherited:${childId}`)).toBeNull();
  });
  it.each([
    ['"Loading session…"', undefined],
    ["the status of a send on its way", "Starting your project’s Lead…"],
  ] as const)("shows %s while a full session's history loads", (_case, emptyStatus) => {
    conversationRegistry.acquire(childId).setState({ loadingConversation: true });
    renderPane(<SideChatPane childId={childId} fullSession emptyStatus={emptyStatus} />);
    expect(screen.getByRole("status")).toHaveTextContent(emptyStatus ?? "Loading session…");
    if (emptyStatus) expect(screen.queryByText("Loading session…")).toBeNull();
  });
  it.each([
    ['"No messages yet"', undefined],
    ["the status of a send on its way", "Starting your project’s Lead…"],
  ] as const)(
    "titles a full session's empty transcript with %s until its first message shows",
    (_case, emptyStatus) => {
      const entry = conversationRegistry.acquire(childId);
      entry.setState({ sessionStatus: "idle" });
      renderPane(<SideChatPane childId={childId} fullSession emptyStatus={emptyStatus} />);
      const title = emptyStatus ?? "No messages yet";
      // A status is announced; the plain empty state isn't.
      const announced = screen.getByText(title).closest('[role="status"]') !== null;
      expect(announced).toBe(emptyStatus !== undefined);

      act(() =>
        entry.setState({
          pendingUserMessages: [
            {
              tempId: "pend_brief",
              content: [{ type: "input_text", text: "Triage escalations." }],
            },
          ],
        }),
      );
      expect(screen.getByText("Triage escalations.")).toBeInTheDocument();
      expect(screen.queryByText(title)).toBeNull();
    },
  );

  it("shows progress before a native child's first transcript bubble arrives", () => {
    renderPane(<SideChatPane childId={childId} />);

    expect(screen.getByTestId("working-indicator")).toHaveTextContent("Working…");
    expect(
      screen.queryByText("Ask a question here without affecting the main conversation."),
    ).toBeNull();

    act(() => conversationRegistry.acquire(childId).setState({ sessionStatus: "idle" }));

    expect(screen.queryByTestId("working-indicator")).toBeNull();
    expect(
      screen.getByText("Ask a question here without affecting the main conversation."),
    ).toBeInTheDocument();
  });

  it.each([
    { blockedOn: "dialog open", backgroundTaskCount: 0 },
    { blockedOn: null, backgroundTaskCount: 1 },
  ])("does not inherit the parent's blocked/background state: %o", (parentState) => {
    useChatStore.setState(parentState);
    renderPane(<SideChatPane childId={childId} />);

    expect(screen.getByTestId("working-indicator")).toHaveTextContent("Working…");
  });

  it.each([
    { name: "after a reply", blocks: true },
    { name: "with no visible bubbles", blocks: false },
  ])("shows and announces the child's background tasks $name", ({ blocks }) => {
    renderPane(<SideChatPane childId={childId} />);
    act(() =>
      conversationRegistry.acquire(childId).setState({
        sessionStatus: "idle",
        backgroundTaskCount: 2,
        blocks: blocks
          ? itemsToBlocks([
              {
                id: "started",
                response_id: "turn_started",
                type: "message",
                role: "assistant",
                status: "completed",
                content: [{ type: "output_text", text: "Started the build in the background." }],
              },
            ])
          : [],
      }),
    );

    expect(screen.getByTestId("background-tasks-indicator")).toHaveTextContent(
      "2 background tasks running",
    );
    expect(screen.getByRole("status")).toHaveTextContent("2 background tasks running");

    act(() => conversationRegistry.acquire(childId).setState({ backgroundTaskCount: 0 }));
    expect(screen.queryByTestId("background-tasks-indicator")).toBeNull();
  });

  it("updates the working label from the child's own blocked state", () => {
    renderPane(<SideChatPane childId={childId} />);

    act(() =>
      conversationRegistry.acquire(childId).setState({
        sessionStatus: "waiting",
        blockedOn: "tool approval",
        activeResponse: { responseId: "codex_turn_side", state: "streaming", error: null },
      }),
    );

    expect(screen.getByTestId("working-indicator")).toHaveTextContent(
      "Waiting for you in the agent's terminal (tool approval).",
    );
    expect(screen.getByRole("button", { name: "Interrupt side chat" })).toBeEnabled();
  });

  it("shows progress while creating a fork and restores the draft after failure", async () => {
    let rejectStart: ((error: Error) => void) | undefined;
    const onStart = vi.fn(
      () =>
        new Promise<void>((_resolve, reject) => {
          rejectStart = reject;
        }),
    );
    useChatStore.setState({ blockedOn: "dialog open", backgroundTaskCount: 1 });
    const pane = (
      <SideChatPane childId="pending:side" selectionParentId="conv_main" onStart={onStart} />
    );
    const settings = { modelOverride: "gpt-6-sol", reasoningEffort: "max" };
    useChatStore
      .getState()
      .updateSideChatComposer("pending:side", (draft) => ({ ...draft, settings }));
    const view = renderPane(pane);
    const input = screen.getByTestId("side-chat-input");
    fireEvent.change(input, { target: { value: "Explain the approach" } });
    fireEvent.click(screen.getByRole("button", { name: "Send side question" }));

    expect(onStart).toHaveBeenCalledExactlyOnceWith("Explain the approach");
    expect(screen.getByTestId("working-indicator")).toHaveTextContent("Working…");
    expect(screen.queryByTestId("side-chat-interrupt")).toBeNull();
    expect(input).toBeDisabled();
    expect(useChatStore.getState().sideChatSelectionTarget).toBeNull();

    view.unmount();
    renderPane(pane);
    expect(screen.getByTestId("side-chat-input")).toBeDisabled();
    expect(useChatStore.getState().sideChatSelectionTarget).toBeNull();

    await act(async () => rejectStart?.(new Error("Fork creation failed")));
    expect(useChatStore.getState().sideChatComposers["pending:side"].settings).toEqual(settings);

    expect(screen.queryByTestId("working-indicator")).toBeNull();
    expect(screen.getByTestId("side-chat-input")).toBeEnabled();
    expect(screen.getByTestId("side-chat-input")).toHaveValue("Explain the approach");
    expect(useChatStore.getState().sideChatSelectionTarget?.childId).toBe("pending:side");
    expect(screen.getByRole("button", { name: "Send side question" })).toBeEnabled();
  });
});

it.each(["confirmed", "rejected"])(
  "holds a follow-up until the child's settings update is %s, including after remount",
  async (outcome) => {
    mockSession.labels = { "omnigent.wrapper": "claude-code-native-ui" };
    mockSession.snapshot = {
      id: childId,
      harness: "claude-native",
      permissionLevel: 4,
      modelOverride: "primary",
      codexModelOptions: [
        { id: "primary", displayName: "Primary" },
        { id: "alternate", displayName: "Alternate" },
      ],
    };
    conversationRegistry.acquire(childId).setState({
      sessionHarness: "claude-native",
      sessionStatus: "idle",
    });
    const steerAll = vi.fn();
    useChatStore.setState({ steerAllQueuedMessages: steerAll });
    let settle!: () => void;
    const patch = vi.spyOn(sessionsApi, "updateSession").mockImplementation(
      () =>
        new Promise<Session>((resolve, reject) => {
          settle = () =>
            outcome === "confirmed"
              ? resolve({ ...mockSession.snapshot, modelOverride: "alternate" } as Session)
              : reject(new Error("Model unavailable"));
        }),
    );
    const view = renderPane(<SideChatPane childId={childId} />);
    const user = userEvent.setup();
    fireEvent.change(screen.getByTestId("side-chat-input"), { target: { value: "Follow up" } });
    await user.click(screen.getByRole("button", { name: "Side chat model and effort" }));
    await user.click(screen.getByTestId("side-chat-model-edit"));
    await user.click(screen.getByRole("menuitemcheckbox", { name: "Alternate" }));
    await waitFor(() => expect(patch).toHaveBeenCalledTimes(1));
    await user.keyboard("{Escape}");
    expect(screen.getByTestId("side-chat-send")).toBeDisabled();
    fireEvent.click(screen.getByTestId("side-chat-send"));
    fireEvent.keyDown(screen.getByTestId("side-chat-input"), { key: "Enter" });
    fireEvent.keyDown(screen.getByTestId("side-chat-input"), { key: "Enter", ctrlKey: true });
    expect(send).not.toHaveBeenCalled();
    expect(steerAll).not.toHaveBeenCalled();
    view.unmount();
    renderPane(<SideChatPane childId={childId} />);
    expect(screen.getByTestId("side-chat-send")).toBeDisabled();
    fireEvent.keyDown(screen.getByTestId("side-chat-input"), { key: "Enter" });
    expect(send).not.toHaveBeenCalled();
    await act(async () => settle());
    await waitFor(() => expect(screen.getByTestId("side-chat-send")).toBeEnabled());
    if (outcome === "rejected") expect(toast.error).toHaveBeenCalledWith("Model unavailable");
    expect(screen.getByTestId("side-chat-input")).toHaveValue("Follow up");
    expect(send).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("side-chat-send"));
    expect(send).toHaveBeenCalledExactlyOnceWith("Follow up", "agent_side", undefined, {
      pinnedConversationId: childId,
    });
    expect(useChatStore.getState().conversationId).toBe("conv_main");
  },
);

describe("side chat opened from a text selection", () => {
  it.each([false, true])("preserves list indentation when sending (pending: %s)", (pending) => {
    const onStart = vi.fn().mockResolvedValue(undefined);
    const id = pending ? "pending:side" : childId;
    conversationRegistry.acquire(childId).setState({ sessionStatus: "idle" });
    renderPane(<SideChatPane childId={id} onStart={onStart} />);
    const text = "  - First\n  - Second";
    fireEvent.change(screen.getByTestId("side-chat-input"), { target: { value: text } });
    fireEvent.click(screen.getByRole("button", { name: "Send side question" }));
    if (pending) {
      expect(onStart).toHaveBeenCalledExactlyOnceWith(text);
    } else {
      expect(send).toHaveBeenCalledExactlyOnceWith(text, "agent_side", undefined, {
        pinnedConversationId: childId,
      });
    }
  });

  it("quotes the selection in the pending tab and sends it with the question", async () => {
    const onStart = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ sideChatDrafts: { "pending:quoted": "restore the row" } });
    renderPane(<SideChatPane childId="pending:quoted" onStart={onStart} />);

    expect(screen.getByTestId("composer-reply-quote")).toHaveTextContent("restore the row");
    expect(screen.getByTestId("side-chat-input")).toHaveFocus();
    fireEvent.change(screen.getByTestId("side-chat-input"), { target: { value: "why?" } });
    fireEvent.click(screen.getByRole("button", { name: "Send side question" }));

    expect(onStart).toHaveBeenCalledExactlyOnceWith("> restore the row\n\nwhy?");
    await waitFor(() => expect(useChatStore.getState().sideChatDrafts).toEqual({}));
  });

  it("preserves surrounding replies when quote cards are removed", () => {
    conversationRegistry.acquire(childId).setState({ sessionStatus: "idle" });
    useChatStore.setState({
      sideChatComposers: {
        [childId]: {
          text: "why?",
          files: [],
          quotes: [
            { id: "first", before: "Introduction", text: "first selection" },
            { id: "second", before: "First answer", text: "second selection" },
          ],
        },
      },
    });
    renderPane(<SideChatPane childId={childId} selectionParentId="conv_main" />);

    expect(useChatStore.getState().sideChatSelectionTarget).toEqual({
      childId,
      parentId: "conv_main",
    });
    expect(screen.getAllByTestId("composer-reply-quote")).toHaveLength(2);
    expect(screen.getByTestId("side-chat-input")).toHaveFocus();
    expect(send).not.toHaveBeenCalled();
    fireEvent.click(screen.getAllByRole("button", { name: "Remove quote" })[0]);
    expect(screen.getByRole("textbox", { name: "Reply text before quote 1" })).toHaveValue(
      "Introduction\n\nFirst answer",
    );
    fireEvent.click(screen.getByRole("button", { name: "Remove quote" }));
    expect(screen.getByTestId("side-chat-input")).toHaveValue(
      "Introduction\n\nFirst answer\n\nwhy?",
    );
    fireEvent.click(screen.getByRole("button", { name: "Send side question" }));
    expect(send).toHaveBeenCalledWith(
      "Introduction\n\nFirst answer\n\nwhy?",
      "agent_side",
      undefined,
      { pinnedConversationId: childId },
    );
    expect(useChatStore.getState().sideChatComposers[childId]).toBeUndefined();
  });

  it("clears the selection target when the pane is hidden or read-only", () => {
    const view = renderPane(<SideChatPane childId={childId} selectionParentId="conv_main" />);
    expect(useChatStore.getState().sideChatSelectionTarget?.childId).toBe(childId);
    view.rerender(<SideChatPane childId={childId} />);
    expect(useChatStore.getState().sideChatSelectionTarget).toBeNull();
    view.rerender(<SideChatPane childId={childId} selectionParentId="conv_main" readOnly />);
    expect(useChatStore.getState().sideChatSelectionTarget).toBeNull();
  });

  it("drops the quote when its card is removed", () => {
    const onStart = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ sideChatDrafts: { "pending:quoted": "restore the row" } });
    renderPane(<SideChatPane childId="pending:quoted" onStart={onStart} />);

    fireEvent.click(screen.getByRole("button", { name: "Remove quote" }));
    fireEvent.change(screen.getByTestId("side-chat-input"), { target: { value: "why?" } });
    fireEvent.click(screen.getByRole("button", { name: "Send side question" }));

    expect(screen.queryByTestId("composer-reply-quote")).toBeNull();
    expect(onStart).toHaveBeenCalledExactlyOnceWith("why?");
  });
});

describe("side chat opened from a + button", () => {
  it("focuses a pending tab's input at once", () => {
    useChatStore.setState({
      sideChatComposers: { "pending:plus": { text: "", files: [], autoFocus: true } },
    });
    renderPane(<SideChatPane childId="pending:plus" onStart={vi.fn()} />);

    expect(screen.getByTestId("side-chat-input")).toHaveFocus();
    expect(useChatStore.getState().sideChatComposers["pending:plus"]?.autoFocus).toBe(false);
  });

  it("focuses a live tab's input once its agent binding enables it, surviving remounts and only once", () => {
    conversationRegistry.acquire(childId).setState({ boundAgentId: null, sessionStatus: "idle" });
    useChatStore.setState({
      sideChatComposers: { [childId]: { text: "", files: [], autoFocus: true } },
    });
    // The rail or drawer can unmount the pane while the fork is still binding.
    renderPane(<SideChatPane childId={childId} />).unmount();
    const bound = renderPane(<SideChatPane childId={childId} />);
    const input = screen.getByTestId("side-chat-input");
    expect(input).toBeDisabled();
    expect(input).not.toHaveFocus();

    act(() => conversationRegistry.acquire(childId).setState({ boundAgentId: "agent_side" }));

    expect(input).toBeEnabled();
    expect(input).toHaveFocus();
    expect(useChatStore.getState().sideChatComposers[childId]?.autoFocus).toBe(false);

    // Re-selecting the tab later mounts it again without stealing focus.
    bound.unmount();
    renderPane(<SideChatPane childId={childId} />);
    expect(screen.getByTestId("side-chat-input")).toBeEnabled();
    expect(screen.getByTestId("side-chat-input")).not.toHaveFocus();
  });

  it.each([
    ["a textarea", () => <textarea data-testid="other-field" />],
    ["a text input", () => <input type="text" data-testid="other-field" />],
    ["an editable element", () => <div contentEditable tabIndex={0} data-testid="other-field" />],
  ])("drops a live tab's request when the user starts typing in %s while it binds", (_, field) => {
    conversationRegistry.acquire(childId).setState({ boundAgentId: null, sessionStatus: "idle" });
    useChatStore.setState({
      sideChatComposers: { [childId]: { text: "", files: [], autoFocus: true } },
    });
    renderPane(
      <>
        <button type="button" data-testid="menu-trigger" />
        <input type="checkbox" data-testid="toggle" />
        {field()}
        <SideChatPane childId={childId} />
      </>,
    );
    // A closing menu returning focus to its button, or a toggled checkbox, is not typing.
    act(() => screen.getByTestId("menu-trigger").focus());
    act(() => screen.getByTestId("toggle").focus());
    expect(useChatStore.getState().sideChatComposers[childId]?.autoFocus).toBe(true);

    act(() => screen.getByTestId("other-field").focus());
    expect(useChatStore.getState().sideChatComposers[childId]?.autoFocus).toBe(false);

    act(() => conversationRegistry.acquire(childId).setState({ boundAgentId: "agent_side" }));
    expect(screen.getByTestId("side-chat-input")).toBeEnabled();
    expect(screen.getByTestId("other-field")).toHaveFocus();
  });

  it("continues a restored draft from its end when the input takes focus", () => {
    conversationRegistry.acquire(childId).setState({ boundAgentId: null, sessionStatus: "idle" });
    const draft = "Add a step that opens the upgrade PRs";
    useChatStore.setState({
      sideChatComposers: { [childId]: { text: draft, files: [], autoFocus: true } },
    });
    renderPane(<SideChatPane childId={childId} />);
    const input = screen.getByTestId<HTMLTextAreaElement>("side-chat-input");
    // Browsers can leave a restored value's caret before its first word.
    input.setSelectionRange(0, 0);

    act(() => conversationRegistry.acquire(childId).setState({ boundAgentId: "agent_side" }));

    expect(input).toHaveFocus();
    expect(input.selectionStart).toBe(draft.length);
    expect(input.selectionEnd).toBe(draft.length);

    // Asked again while it already has focus, the input keeps the user's caret.
    input.setSelectionRange(3, 3);
    act(() => useChatStore.getState().requestSideChatFocus(childId));
    expect(input).toHaveFocus();
    expect(input.selectionStart).toBe(3);
  });

  it("leaves a text input that already had focus before the pane mounted alone", () => {
    conversationRegistry.acquire(childId).setState({ boundAgentId: null, sessionStatus: "idle" });
    useChatStore.setState({
      sideChatComposers: { [childId]: { text: "", files: [], autoFocus: true } },
    });
    // A slow fork: the user went back to typing before the side chat appeared.
    render(<textarea data-testid="main-composer" />);
    act(() => screen.getByTestId("main-composer").focus());
    renderPane(<SideChatPane childId={childId} />);

    act(() => conversationRegistry.acquire(childId).setState({ boundAgentId: "agent_side" }));

    expect(screen.getByTestId("side-chat-input")).toBeEnabled();
    expect(screen.getByTestId("side-chat-input")).not.toHaveFocus();
    expect(screen.getByTestId("main-composer")).toHaveFocus();
    expect(useChatStore.getState().sideChatComposers[childId]?.autoFocus).toBe(false);
  });
});

describe("side chat attach picker", () => {
  it("keeps the file input laid out inside the + trigger's wrapper, invisible and out of the way", () => {
    const { container } = renderPane(<SideChatPane childId={childId} />);
    const trigger = screen.getByTestId("side-chat-attach");
    const input = container.querySelector<HTMLInputElement>('input[type="file"]')!;
    expect(input).not.toHaveClass("hidden");
    expect(input).not.toHaveAttribute("hidden");
    expect(input).toHaveClass("absolute", "inset-0", "opacity-0", "pointer-events-none");
    expect(input).toHaveAttribute("tabindex", "-1");
    expect(input).toHaveAttribute("aria-hidden", "true");
    expect(input.parentElement).toHaveClass("relative");
    expect(input.parentElement).toContainElement(trigger);

    const clicked = vi.fn();
    input.addEventListener("click", clicked);
    fireEvent.click(trigger);
    expect(clicked).toHaveBeenCalledTimes(1);
  });
});

describe("typing after a click in a side chat", () => {
  function typeKey(target: Element, character: string) {
    target.dispatchEvent(
      new KeyboardEvent("keydown", { key: character, bubbles: true, cancelable: true }),
    );
  }

  it("moves typing in the side chat's transcript into its own composer", () => {
    conversationRegistry.acquire(childId).setState({ boundAgentId: "agent_side" });
    renderPane(<SideChatPane childId={childId} />);
    const pane = document.querySelector<HTMLElement>("[data-side-chat-pane]")!;
    // A click on transcript text focuses the nearest focusable ancestor: the side chat itself.
    act(() => pane.focus());
    expect(pane).toHaveFocus();

    act(() => typeKey(pane, "h"));

    expect(screen.getByTestId("side-chat-input")).toHaveFocus();
  });

  it("leaves keys typed with focus on nothing, and in other fields, where they are", () => {
    conversationRegistry.acquire(childId).setState({ boundAgentId: "agent_side" });
    renderPane(
      <>
        <textarea data-testid="main-composer" />
        <SideChatPane childId={childId} />
      </>,
    );

    act(() => typeKey(document.body, "h"));
    expect(screen.getByTestId("side-chat-input")).not.toHaveFocus();

    const main = screen.getByTestId("main-composer");
    act(() => main.focus());
    act(() => typeKey(main, "h"));
    expect(main).toHaveFocus();
  });

  it("leaves a full session's transcript and keys as they were", () => {
    conversationRegistry.acquire(childId).setState({ boundAgentId: "agent_side" });
    renderPane(<SideChatPane childId={childId} fullSession />);
    const pane = document.querySelector<HTMLElement>("[data-side-chat-pane]")!;
    expect(pane).not.toHaveAttribute("tabindex");
    expect(pane).not.toHaveClass("outline-none");
    const input = screen.getByTestId("side-chat-input");
    expect(input).toBeEnabled();
    // Typed from a control in its transcript, a side chat's keys would move to its composer.
    const control = document.createElement("button");
    pane.firstElementChild!.append(control);
    act(() => control.focus());

    act(() => typeKey(control, "h"));

    expect(control).toHaveFocus();
    expect(input).not.toHaveFocus();
  });

  it("shows only a full session's composer, which reports each send", () => {
    conversationRegistry.acquire(childId).setState({
      boundAgentId: "agent_side",
      sessionStatus: "idle",
    });
    seedSentMessage();
    const onSent = vi.fn();
    renderPane(<SideChatPane childId={childId} fullSession composerOnly onSent={onSent} />);
    expect(screen.queryByText("Why did this build fail?")).toBeNull();
    fireEvent.change(screen.getByTestId("side-chat-input"), { target: { value: "Follow up" } });
    fireEvent.click(screen.getByTestId("side-chat-send"));
    expect(send).toHaveBeenCalledWith("Follow up", "agent_side", undefined, {
      pinnedConversationId: childId,
    });
    expect(onSent).toHaveBeenCalledTimes(1);
  });

  it("doesn't move typing to an input that can't take text yet", () => {
    conversationRegistry.acquire(childId).setState({ boundAgentId: null, sessionStatus: "idle" });
    renderPane(<SideChatPane childId={childId} />);
    const pane = document.querySelector<HTMLElement>("[data-side-chat-pane]")!;
    act(() => pane.focus());

    act(() => typeKey(pane, "h"));

    expect(screen.getByTestId("side-chat-input")).toBeDisabled();
    expect(pane).toHaveFocus();
  });
});

describe("side-chat selection reply", () => {
  function selectText(element: HTMLElement) {
    const range = document.createRange();
    range.selectNodeContents(element);
    range.getBoundingClientRect = () => ({ left: 10, top: 30, width: 80 }) as DOMRect;
    const selection = window.getSelection()!;
    selection.removeAllRanges();
    selection.addRange(range);
    fireEvent(document, new Event("selectionchange"));
  }

  afterEach(() => window.getSelection()?.removeAllRanges());

  it("cancels dictation without reverting other reply edits, quotes, or attachments", () => {
    conversationRegistry.acquire(childId).setState({ sessionStatus: "idle" });
    useChatStore.setState({
      sideChatComposers: {
        [childId]: {
          text: "Tail answer",
          files: [],
          quotes: [
            { id: "quote", before: "Earlier answer", text: "Quoted passage" },
            { id: "remove", before: "", text: "Remove this passage" },
          ],
        },
      },
    });
    renderPane(<SideChatPane childId={childId} />);
    const earlier = screen.getByRole("textbox", {
      name: "Reply text before quote 1",
    }) as HTMLTextAreaElement;
    const tail = screen.getByTestId("side-chat-input");
    act(() => earlier.focus());
    earlier.setSelectionRange(earlier.value.length, earlier.value.length);
    act(() => mic.current!.onVoiceStart!());
    act(() => mic.current!.onTranscript("spoken addition"));
    expect(earlier).toHaveValue("Earlier answer spoken addition");
    const file = new File(["notes"], "notes.txt", { type: "text/plain" });
    fireEvent.change(document.querySelector('input[type="file"]')!, {
      target: { files: [file] },
    });
    act(() => tail.focus());
    fireEvent.change(tail, { target: { value: "Edited tail answer" } });
    fireEvent.click(screen.getAllByRole("button", { name: "Remove quote" })[1]);
    const selectedText = "Ask a question here without affecting the main conversation.";
    selectText(screen.getByText(selectedText));
    fireEvent.click(screen.getByRole("button", { name: "Reply" }));
    fireEvent.change(tail, { target: { value: "After the added quote" } });
    act(() => mic.current!.onVoiceDiscard!());

    expect(earlier).toHaveValue("Earlier answer");
    expect(tail).toHaveValue("After the added quote");
    expect(screen.getByRole("textbox", { name: "Reply text before quote 2" })).toHaveValue(
      "Edited tail answer",
    );
    expect(screen.getAllByTestId("composer-reply-quote").map((card) => card.textContent)).toEqual([
      "Quoted passage",
      selectedText,
    ]);
    expect(useChatStore.getState().sideChatComposers[childId].files).toEqual([file]);
    expect(screen.getByText("notes.txt")).toBeInTheDocument();
  });

  it("cancels dictated tail text after a new quote moves it into an earlier field", () => {
    conversationRegistry.acquire(childId).setState({ sessionStatus: "idle" });
    useChatStore.setState({
      sideChatComposers: {
        [childId]: {
          text: "Tail answer",
          files: [],
          quotes: [{ id: "quote", before: "Earlier answer", text: "Quoted passage" }],
        },
      },
    });
    renderPane(<SideChatPane childId={childId} />);
    const tail = screen.getByTestId("side-chat-input") as HTMLTextAreaElement;
    act(() => tail.focus());
    tail.setSelectionRange(tail.value.length, tail.value.length);
    act(() => mic.current!.onVoiceStart!());
    act(() => mic.current!.onTranscript("spoken addition"));
    expect(tail).toHaveValue("Tail answer spoken addition");
    selectText(screen.getByText("Ask a question here without affecting the main conversation."));
    fireEvent.click(screen.getByRole("button", { name: "Reply" }));
    fireEvent.change(tail, { target: { value: "After the added quote" } });
    fireEvent.change(screen.getByRole("textbox", { name: "Reply text before quote 1" }), {
      target: { value: "Edited earlier answer" },
    });
    act(() => mic.current!.onVoiceDiscard!());

    expect(screen.getByRole("textbox", { name: "Reply text before quote 1" })).toHaveValue(
      "Edited earlier answer",
    );
    expect(screen.getByRole("textbox", { name: "Reply text before quote 2" })).toHaveValue(
      "Tail answer",
    );
    expect(screen.getAllByTestId("composer-reply-quote")).toHaveLength(2);
    expect(tail).toHaveValue("After the added quote");
  });

  it("does not restore a quote removed during dictation", () => {
    useChatStore.setState({
      sideChatComposers: {
        [childId]: {
          text: "Tail answer",
          files: [],
          quotes: [{ id: "quote", before: "Earlier answer", text: "Quoted passage" }],
        },
      },
    });
    renderPane(<SideChatPane childId={childId} />);
    const earlier = screen.getByRole("textbox", {
      name: "Reply text before quote 1",
    }) as HTMLTextAreaElement;
    act(() => earlier.focus());
    earlier.setSelectionRange(earlier.value.length, earlier.value.length);
    act(() => mic.current!.onVoiceStart!());
    act(() => mic.current!.onTranscript("spoken addition"));
    fireEvent.click(screen.getByRole("button", { name: "Remove quote" }));
    fireEvent.change(screen.getByTestId("side-chat-input"), {
      target: { value: "Edited after removing the quote" },
    });
    act(() => mic.current!.onVoiceDiscard!());

    expect(screen.queryByTestId("composer-reply-quote")).toBeNull();
    expect(screen.getByTestId("side-chat-input")).toHaveValue("Edited after removing the quote");
  });

  it("cancels dictation in every field used during the recording", () => {
    useChatStore.setState({
      sideChatComposers: {
        [childId]: {
          text: "Tail answer",
          files: [],
          quotes: [{ id: "quote", before: "Earlier answer", text: "Quoted passage" }],
        },
      },
    });
    renderPane(<SideChatPane childId={childId} />);
    const earlier = screen.getByRole("textbox", {
      name: "Reply text before quote 1",
    }) as HTMLTextAreaElement;
    const tail = screen.getByTestId("side-chat-input") as HTMLTextAreaElement;
    act(() => earlier.focus());
    earlier.setSelectionRange(earlier.value.length, earlier.value.length);
    act(() => mic.current!.onVoiceStart!());
    act(() => mic.current!.onTranscript("first addition"));
    act(() => tail.focus());
    tail.setSelectionRange(tail.value.length, tail.value.length);
    act(() => mic.current!.onTranscript("second addition"));
    expect(earlier).toHaveValue("Earlier answer first addition");
    expect(tail).toHaveValue("Tail answer second addition");
    act(() => mic.current!.onVoiceDiscard!());

    expect(earlier).toHaveValue("Earlier answer");
    expect(tail).toHaveValue("Tail answer");
  });

  it.each(["merge preceding comments", "edit away and back"])(
    "preserves user changes to a dictated field on cancel: %s",
    (edit) => {
      useChatStore.setState({
        sideChatComposers: {
          [childId]: {
            text: "Tail answer",
            files: [],
            quotes: [
              { id: "preceding", before: "Keep introduction", text: "First passage" },
              { id: "target", before: "Earlier answer", text: "Second passage" },
            ],
          },
        },
      });
      renderPane(<SideChatPane childId={childId} />);
      const target = screen.getByRole("textbox", {
        name: "Reply text before quote 2",
      }) as HTMLTextAreaElement;
      act(() => target.focus());
      target.setSelectionRange(target.value.length, target.value.length);
      act(() => mic.current!.onVoiceStart!());
      act(() => mic.current!.onTranscript("spoken addition"));
      expect(target).toHaveValue("Earlier answer spoken addition");
      if (edit === "merge preceding comments") {
        fireEvent.click(screen.getAllByRole("button", { name: "Remove quote" })[0]);
      } else {
        fireEvent.change(target, { target: { value: "Temporary edit" } });
        fireEvent.change(target, { target: { value: "Earlier answer spoken addition" } });
      }
      const editedText = target.value;
      act(() => mic.current!.onVoiceDiscard!());

      expect(target).toHaveValue(editedText);
      if (edit === "merge preceding comments")
        expect(target).toHaveValue("Keep introduction\n\nEarlier answer spoken addition");
      expect(screen.getByTestId("side-chat-input")).toHaveValue("Tail answer");
    },
  );

  it.each([false, true])(
    "keeps answers between selected quotes across a remount (full session: %s)",
    (fullSession) => {
      conversationRegistry.acquire(childId).setState({
        sessionStatus: "idle",
        blocks: itemsToBlocks(
          ["First passage", "Second passage"].map((text, index) => ({
            id: `passage-${index}`,
            response_id: `turn-${index}`,
            type: "message" as const,
            role: "user" as const,
            status: "completed" as const,
            content: [{ type: "input_text" as const, text }],
          })),
        ),
      });
      const pane = <SideChatPane childId={childId} fullSession={fullSession} />;
      const view = renderPane(pane);
      selectText(screen.getByText("First passage"));
      fireEvent.click(screen.getByRole("button", { name: "Reply" }));
      fireEvent.change(screen.getByTestId("side-chat-input"), {
        target: { value: "First answer" },
      });
      selectText(screen.getByText("Second passage"));
      fireEvent.click(screen.getByRole("button", { name: "Reply" }));

      const between = screen.getByRole("textbox", { name: "Reply text before quote 2" });
      expect(between).toHaveValue("First answer");
      expect(screen.getByTestId("side-chat-input")).toHaveValue("");
      act(() => between.focus());
      fireEvent.change(between, { target: { value: "Edited first answer" } });
      expect(between).toHaveFocus();
      fireEvent.change(screen.getByTestId("side-chat-input"), {
        target: { value: "Second answer" },
      });
      view.unmount();
      renderPane(pane);

      expect(screen.getByRole("textbox", { name: "Reply text before quote 2" })).toHaveValue(
        "Edited first answer",
      );
      expect(screen.getByTestId("side-chat-input")).toHaveValue("Second answer");
      fireEvent.click(screen.getByTestId("side-chat-send"));
      expect(send).toHaveBeenCalledExactlyOnceWith(
        "> First passage\n\nEdited first answer\n\n> Second passage\n\nSecond answer",
        "agent_side",
        undefined,
        { pinnedConversationId: childId },
      );
    },
  );

  it.each([
    { fullSession: false, between: false },
    { fullSession: false, between: true },
    { fullSession: true, between: false },
    { fullSession: true, between: true },
  ])("attaches a clipboard image from either reply input: %o", ({ fullSession, between }) => {
    conversationRegistry.acquire(childId).setState({ sessionStatus: "idle" });
    if (between)
      useChatStore.setState({
        sideChatComposers: {
          [childId]: {
            text: "",
            files: [],
            quotes: [
              { id: "first", before: "", text: "First passage" },
              { id: "second", before: "Keep answer", text: "Second passage" },
            ],
          },
        },
      });
    renderPane(<SideChatPane childId={childId} fullSession={fullSession} />);
    const input = between
      ? screen.getByRole("textbox", { name: "Reply text before quote 2" })
      : screen.getByTestId("side-chat-input");
    expect(fireEvent.paste(input, { clipboardData: { items: [], getData: () => "" } })).toBe(true);
    const file = new File([new Uint8Array(10)], "shot.png", { type: "image/png" });
    expect(
      fireEvent.paste(input, {
        clipboardData: {
          items: [{ kind: "file", type: file.type, getAsFile: () => file }],
        },
      }),
    ).toBe(false);
    expect(screen.getByAltText("shot.png")).toBeInTheDocument();
    expect(input).toHaveValue(between ? "Keep answer" : "");
    fireEvent.click(screen.getByTestId("side-chat-send"));
    expect(send).toHaveBeenCalledExactlyOnceWith(
      between ? "> First passage\n\nKeep answer\n\n> Second passage" : "",
      "agent_side",
      [file],
      { pinnedConversationId: childId },
    );
  });

  it.each([false, true])("rechecks pasted files after policy loads (remounted: %s)", (remount) => {
    const view = renderPane(
      <CapabilitiesProvider info="loading">
        <SideChatPane childId={childId} />
      </CapabilitiesProvider>,
    );
    const notes = new File(["notes"], "notes.txt", { type: "text/plain" });
    const zip = new File([new Uint8Array(4)], "bundle.zip", { type: "application/zip" });
    fireEvent.paste(screen.getByTestId("side-chat-input"), {
      clipboardData: {
        items: [notes, zip].map((file) => ({
          kind: "file",
          type: file.type,
          getAsFile: () => file,
        })),
      },
    });
    expect(useChatStore.getState().sideChatComposers[childId].files).toEqual([notes, zip]);
    expect(screen.getByText("bundle.zip")).toBeInTheDocument();
    const restrictedPane = (
      <CapabilitiesProvider
        info={{
          ...FALLBACK_SERVER_INFO,
          filesystem_attachments: { extensions: [], all_types: false },
        }}
      >
        <SideChatPane childId={childId} />
      </CapabilitiesProvider>
    );
    if (remount) {
      view.unmount();
      renderPane(restrictedPane);
    } else view.rerender(restrictedPane);

    expect(useChatStore.getState().sideChatComposers[childId].files).toEqual([notes]);
    expect(screen.queryByText("bundle.zip")).toBeNull();
    expect(screen.getByText("notes.txt")).toBeInTheDocument();
    expect(toast.error).toHaveBeenCalledExactlyOnceWith(
      expect.stringMatching(/bundle\.zip.*can't be attached/),
    );
  });

  it("explains that attachments need a started side chat and preserves its question", () => {
    renderPane(<SideChatPane childId="pending:side" />);
    const input = screen.getByTestId("side-chat-input");
    fireEvent.change(input, { target: { value: "Keep this question" } });
    const file = new File([new Uint8Array(10)], "shot.png", { type: "image/png" });
    expect(
      fireEvent.paste(input, {
        clipboardData: { items: [{ kind: "file", type: file.type, getAsFile: () => file }] },
      }),
    ).toBe(false);
    expect(toast.error).toHaveBeenCalledExactlyOnceWith(
      "Send a text question to start the side chat before attaching files.",
    );
    expect(input).toHaveValue("Keep this question");
    expect(screen.queryByAltText("shot.png")).toBeNull();
  });

  it("refuses attachments in a Codex side chat and keeps Send disabled without text", () => {
    conversationRegistry.acquire(childId).setState({ sessionStatus: "idle" });
    mockSession.labels = {
      "omnigent.wrapper": "codex-native-ui-subagent",
      "omnigent.codex_native.subagent_thread_id": "thread_side",
    };
    mockSession.snapshot = { kind: "sub_agent", parentSessionId: "conv_main" };
    useChatStore.setState({
      sideChatComposers: {
        [childId]: { text: "", files: [new File(["x"], "stale.png", { type: "image/png" })] },
      },
    });
    renderPane(<SideChatPane childId={childId} />);
    const input = screen.getByTestId("side-chat-input");
    const file = new File([new Uint8Array(10)], "shot.png", { type: "image/png" });
    fireEvent.paste(input, {
      clipboardData: { items: [{ kind: "file", type: file.type, getAsFile: () => file }] },
    });
    expect(toast.error).toHaveBeenCalledExactlyOnceWith(
      "Codex side chats take text only. Attachments can't be sent.",
    );
    expect(useChatStore.getState().sideChatComposers[childId].files).toEqual([]);
    expect(screen.queryByAltText("shot.png")).toBeNull();
    expect(screen.getByTestId("side-chat-send")).toBeDisabled();
    fireEvent.change(input, { target: { value: "Just text" } });
    fireEvent.click(screen.getByTestId("side-chat-send"));
    expect(send).toHaveBeenCalledExactlyOnceWith(
      "Just text",
      "agent_side",
      undefined,
      expect.anything(),
    );
  });

  it.each([false, true])("inserts pasted text as typed input (pending: %s)", (pending) => {
    if (!pending) conversationRegistry.acquire(childId).setState({ sessionStatus: "idle" });
    renderPane(<SideChatPane childId={pending ? "pending:side" : childId} />);
    const input = screen.getByTestId("side-chat-input");
    const getData = (type: string) => (type === "text/plain" ? "dictated words" : "");
    expect(fireEvent.paste(input, { clipboardData: { items: [], getData } })).toBe(false);
    expect(input).toHaveValue("dictated words");
  });

  it("quotes selected side-chat text in its own composer and preserves the draft", () => {
    conversationRegistry.acquire(childId).setState({ sessionStatus: "idle" });
    useChatStore.setState({
      sideChatComposers: {
        [childId]: {
          text: "my follow-up",
          files: [],
          quotes: [{ id: "existing", before: "", text: "existing quote" }],
        },
      },
    });
    renderPane(<SideChatPane childId={childId} />);
    selectText(screen.getByText("Ask a question here without affecting the main conversation."));
    fireEvent.click(screen.getByRole("button", { name: "Reply" }));

    expect(useChatStore.getState().sideChatComposers[childId]).toEqual({
      text: "",
      files: [],
      quotes: [
        { id: "existing", before: "", text: "existing quote" },
        {
          id: expect.any(String),
          before: "my follow-up",
          text: "Ask a question here without affecting the main conversation.",
        },
      ],
    });
    expect(screen.getByTestId("side-chat-input")).toHaveFocus();
    expect(screen.queryByRole("button", { name: "Reply" })).toBeNull();
    expect(useChatStore.getState().sideChatToOpen).toBeNull();
    expect(send).not.toHaveBeenCalled();
  });

  it("does not offer Reply in a read-only side chat", () => {
    renderPane(<SideChatPane childId={childId} readOnly />);
    selectText(screen.getByText("This session is read-only."));
    expect(screen.queryByRole("button", { name: "Reply" })).toBeNull();
  });

  it("tells a viewer who can't send to an open side chat that the session is read-only", () => {
    renderPane(<SideChatPane childId={childId} readOnly />);

    expect(screen.getByText("This session is read-only.")).toBeInTheDocument();
    expect(screen.queryByText("This side chat has ended and can’t be continued.")).toBeNull();
    expect(screen.queryByTestId("side-chat-input")).toBeNull();
  });

  it("does not offer Reply while a side chat is starting", () => {
    useChatStore.setState({
      sideChatComposers: { "pending:starting": { text: "Question", files: [], starting: true } },
    });
    renderPane(<SideChatPane childId="pending:starting" />);
    selectText(screen.getByTestId("working-indicator"));
    expect(screen.queryByRole("button", { name: "Reply" })).toBeNull();
  });
});

describe("side-chat interrupt", () => {
  beforeEach(() => {
    conversationRegistry.acquire(childId).setState({
      activeResponse: { responseId: "codex_turn_side", state: "streaming", error: null },
    });
  });

  it.each([
    [false, "add"],
    [false, "remove"],
    [true, "add"],
    [true, "remove"],
  ] as const)("keeps dictation after an attachment change (grid %s, %s)", async (grid, action) => {
    conversationRegistry.acquire(childId).setState({ sessionStatus: "idle" });
    renderPane(
      <SideChatPane childId={childId} fullSession={grid} gridComposer={grid ? {} : undefined} />,
    );
    const file = new File(["notes"], "notes.txt", { type: "text/plain" });
    const attach = () =>
      fireEvent.change(document.querySelector('input[type="file"]')!, {
        target: { files: [file] },
      });
    if (action === "remove") attach();
    act(() => mic.current!.onVoiceStart!());
    act(() => mic.current!.onInterim!("partial"));
    const finish = { action: "send" as const };
    act(() => mic.current!.onFinishStart!(finish));
    if (action === "add") attach();
    else fireEvent.click(screen.getByRole("button", { name: "Remove notes.txt" }));
    act(() => mic.current!.onTranscript("complete"));
    act(() => mic.current!.onListeningChange!(false));
    expect(finish.action).toBe("keep");
    expect(screen.getByTestId("side-chat-input")).toHaveValue("complete");
    expect(send).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("side-chat-send"));
    await waitFor(() =>
      expect(send).toHaveBeenCalledExactlyOnceWith(
        "complete",
        "agent_side",
        action === "add" ? [file] : undefined,
        expect.objectContaining({ pinnedConversationId: childId }),
      ),
    );
  });

  it("preserves a failed dictation partial across a retry", () => {
    conversationRegistry.acquire(childId).setState({ sessionStatus: "running" });
    renderPane(<SideChatPane childId={childId} />);
    act(() => mic.current!.onInterim!("first correction"));
    act(() => mic.current!.onFinishStart!({ action: "send" }));
    act(() => mic.current!.onListeningChange!(false));
    act(() => mic.current!.onVoiceStart!());
    act(() => mic.current!.onTranscript("second correction"));
    expect(screen.getByTestId("side-chat-input")).toHaveValue("first correction second correction");
  });

  it("keeps finished dictation in a busy side chat without interrupting", () => {
    conversationRegistry.acquire(childId).setState({ sessionStatus: "running" });
    renderPane(<SideChatPane childId={childId} />);
    act(() => mic.current!.onVoiceStart!());
    act(() => mic.current!.onTranscript("last sentence"));
    act(() => mic.current!.onVoiceSend!());
    expect(screen.getByTestId("side-chat-input")).toHaveValue("last sentence");
    expect(sessionsApi.interrupt).not.toHaveBeenCalled();
    expect(send).not.toHaveBeenCalled();
  });

  it("waits for an observed native turn while showing immediate follow-up progress", async () => {
    conversationRegistry.acquire(childId).setState({
      sessionStatus: "idle",
      status: "streaming",
      activeResponse: null,
    });
    renderPane(<SideChatPane childId={childId} />);

    expect(screen.getByTestId("working-indicator")).toHaveTextContent("Working…");
    const interrupt = screen.getByRole("button", { name: "Interrupt side chat" });
    expect(interrupt).toBeDisabled();
    fireEvent.click(interrupt);
    expect(sessionsApi.interrupt).not.toHaveBeenCalled();

    act(() =>
      conversationRegistry.acquire(childId).setState({
        activeResponse: { responseId: "codex_turn_followup", state: "streaming", error: null },
      }),
    );

    expect(interrupt).toBeEnabled();
    fireEvent.click(interrupt);
    expect(sessionsApi.interrupt).toHaveBeenCalledExactlyOnceWith(childId, "codex_turn_followup");
    await waitFor(() => expect(interrupt).toBeEnabled());
  });

  it("keeps generic side chats interruptible before a response ID arrives", async () => {
    conversationRegistry.acquire(childId).setState({
      sessionHarness: "claude-native",
      sessionStatus: "idle",
      status: "streaming",
      activeResponse: null,
    });
    renderPane(<SideChatPane childId={childId} />);

    expect(screen.getByTestId("working-indicator")).toHaveTextContent("Working…");
    const interrupt = screen.getByRole("button", { name: "Interrupt side chat" });
    expect(interrupt).toBeEnabled();
    fireEvent.click(interrupt);
    expect(sessionsApi.interrupt).toHaveBeenCalledExactlyOnceWith(childId, undefined);
    await waitFor(() => expect(interrupt).toBeEnabled());
  });

  it("does not target a completed native response while the session status settles", () => {
    conversationRegistry.acquire(childId).setState({
      activeResponse: { responseId: "codex_turn_side", state: "completed", error: null },
    });
    renderPane(<SideChatPane childId={childId} />);

    const interrupt = screen.getByRole("button", { name: "Interrupt side chat" });
    expect(interrupt).toBeDisabled();
    fireEvent.click(interrupt);
    expect(sessionsApi.interrupt).not.toHaveBeenCalled();
  });

  it("targets the native child's active response rather than the parent's response", async () => {
    useChatStore.setState({
      sessionStatus: "running",
      activeResponse: { responseId: "resp_main", state: "streaming", error: null },
    });
    renderPane(<SideChatPane childId={childId} />);

    fireEvent.click(screen.getByRole("button", { name: "Interrupt side chat" }));

    expect(sessionsApi.interrupt).toHaveBeenCalledExactlyOnceWith(childId, "codex_turn_side");
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Interrupt side chat" })).toBeEnabled(),
    );
    expect(useChatStore.getState().activeResponse?.responseId).toBe("resp_main");
  });

  it("interrupts only the child, coalesces repeats, and preserves the unsent draft", async () => {
    let finishInterrupt: ((result: sessionsApi.PostEventResponse) => void) | undefined;
    vi.mocked(sessionsApi.interrupt).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finishInterrupt = resolve;
        }),
    );
    useChatStore.setState({ sessionStatus: "running" });
    renderPane(<SideChatPane childId={childId} />);
    const input = screen.getByTestId("side-chat-input");
    const interrupt = screen.getByRole("button", { name: "Interrupt side chat" });
    fireEvent.click(interrupt);
    fireEvent.click(interrupt);
    expect(interrupt).toBeDisabled();
    fireEvent.change(input, { target: { value: "Keep this follow-up" } });
    fireEvent.keyDown(input, { key: "Escape" });

    expect(sessionsApi.interrupt).toHaveBeenCalledExactlyOnceWith(childId, "codex_turn_side");
    expect(input).toHaveValue("Keep this follow-up");
    expect(send).not.toHaveBeenCalled();
    expect(useChatStore.getState().sessionStatus).toBe("running");

    await act(async () => finishInterrupt?.({ queued: true }));
    act(() => conversationRegistry.acquire(childId).setState({ sessionStatus: "idle" }));

    expect(screen.queryByTestId("side-chat-interrupt")).toBeNull();
    expect(input).toHaveValue("Keep this follow-up");
    fireEvent.click(screen.getByRole("button", { name: "Send side question" }));
    expect(send).toHaveBeenCalledExactlyOnceWith("Keep this follow-up", "agent_side", undefined, {
      pinnedConversationId: childId,
    });
    expect(useChatStore.getState().sessionStatus).toBe("running");
  });

  it("offers Send, not a dead Interrupt, while a generic side chat only waits on its workers", () => {
    // A reload reads the turn as waiting from the snapshot; the worker it started still runs.
    conversationRegistry.acquire(childId).setState({
      sessionHarness: "claude-sdk",
      sessionStatus: "waiting",
      status: "idle",
      activeResponse: { responseId: "resp_side_done", state: "completed", error: null },
    });
    renderPane(<SideChatPane childId={childId} />);

    expect(screen.getByTestId("working-indicator")).toHaveTextContent("Working…");
    expect(screen.queryByRole("button", { name: "Interrupt side chat" })).toBeNull();
    const input = screen.getByTestId("side-chat-input");
    fireEvent.keyDown(input, { key: "Escape" });
    expect(sessionsApi.interrupt).not.toHaveBeenCalled();

    fireEvent.change(input, { target: { value: "Stop the worker, please" } });
    fireEvent.click(screen.getByRole("button", { name: "Send side question" }));
    expect(send).toHaveBeenCalledExactlyOnceWith(
      "Stop the worker, please",
      "agent_side",
      undefined,
      {
        pinnedConversationId: childId,
      },
    );
  });

  it("interrupts from Escape and keeps the draft", () => {
    renderPane(<SideChatPane childId={childId} />);
    const input = screen.getByTestId("side-chat-input");
    fireEvent.change(input, { target: { value: "Keep this draft" } });
    fireEvent.keyDown(input, { key: "Escape" });

    expect(sessionsApi.interrupt).toHaveBeenCalledExactlyOnceWith(childId, "codex_turn_side");
    expect(send).not.toHaveBeenCalled();
    expect(input).toHaveValue("Keep this draft");
  });

  it("closes /help output from Escape before interrupting", () => {
    conversationRegistry.acquire(childId).setState({ sessionHarness: "claude-sdk" });
    renderPane(<SideChatPane childId={childId} />);
    const input = screen.getByTestId("side-chat-input");
    fireEvent.change(input, { target: { value: "/help" } });
    fireEvent.keyDown(input, { key: "Enter" });
    const notice = screen.getByTestId("side-chat-command-notice");
    expect(notice).toHaveTextContent(/Show available slash commands/);
    expect(notice).toHaveAttribute("data-escape-owner");

    fireEvent.keyDown(input, { key: "Escape" });
    expect(screen.queryByTestId("side-chat-command-notice")).toBeNull();
    expect(sessionsApi.interrupt).not.toHaveBeenCalled();
    fireEvent.keyDown(input, { key: "Escape" });
    expect(sessionsApi.interrupt).toHaveBeenCalledTimes(1);
  });

  it.each([false, true])("steers mid-turn (full session: %s)", (fullSession) => {
    writeAlwaysSteer(true);
    renderPane(<SideChatPane childId={childId} fullSession={fullSession} />);
    const input = screen.getByTestId("side-chat-input");
    fireEvent.change(input, { target: { value: "Steer this side answer" } });
    fireEvent.keyDown(input, { key: "Enter" });

    expect(send).toHaveBeenCalledExactlyOnceWith(
      "Steer this side answer",
      "agent_side",
      undefined,
      expect.objectContaining({ pinnedConversationId: childId }),
    );
    expect(input).toHaveValue("");
    expect(sessionsApi.interrupt).not.toHaveBeenCalled();
  });

  it.each([false, true])("queues with Mod+Enter (full session: %s)", async (fullSession) => {
    writeAlwaysSteer(true);
    renderPane(<SideChatPane childId={childId} fullSession={fullSession} />);
    const input = screen.getByTestId("side-chat-input");
    fireEvent.change(input, { target: { value: "After this answer" } });
    fireEvent.keyDown(input, { key: "Enter", ctrlKey: true });

    expect(send).not.toHaveBeenCalled();
    expect(input).toHaveValue("");
    expect(screen.getByRole("list", { name: "Queued messages" })).toHaveTextContent(
      "After this answer",
    );

    act(() => conversationRegistry.acquire(childId).setState({ sessionStatus: "idle" }));
    await waitFor(() => expect(send).toHaveBeenCalledOnce());
    expect(send).toHaveBeenCalledWith(
      "After this answer",
      "agent_side",
      undefined,
      expect.objectContaining({ pinnedConversationId: childId }),
    );
  });

  it("reports a failed interrupt and allows retry without clearing the draft", async () => {
    vi.mocked(sessionsApi.interrupt).mockRejectedValueOnce(new Error("Host unavailable"));
    renderPane(<SideChatPane childId={childId} />);
    const input = screen.getByTestId("side-chat-input");
    fireEvent.change(input, { target: { value: "Keep this draft" } });
    fireEvent.keyDown(input, { key: "Escape" });

    await waitFor(() => expect(toast.error).toHaveBeenCalledOnce());
    expect(toast.error).toHaveBeenCalledWith(expect.stringMatching(/interrupt.*try again/i));
    await act(async () => {});
    expect(input).toHaveValue("Keep this draft");
    expect(send).not.toHaveBeenCalled();

    fireEvent.keyDown(input, { key: "Escape" });
    await waitFor(() => expect(sessionsApi.interrupt).toHaveBeenCalledTimes(2));
    expect(sessionsApi.interrupt).toHaveBeenLastCalledWith(childId, "codex_turn_side");
  });

  it.each([false, true])("queues, then drains (full session: %s)", async (fullSession) => {
    writeAlwaysSteer(false);
    renderPane(<SideChatPane childId={childId} fullSession={fullSession} />);
    const input = screen.getByTestId("side-chat-input");
    expect(screen.queryByTestId("side-chat-send")).toBeNull();
    fireEvent.change(input, { target: { value: "Also check the tests" } });
    expect(screen.queryByTestId("side-chat-interrupt")).toBeNull();
    fireEvent.click(
      screen.getByRole("button", { name: fullSession ? "Send message" : "Send side question" }),
    );

    expect(send).not.toHaveBeenCalled();
    expect(input).toHaveValue("");
    expect(screen.getByRole("list", { name: "Queued messages" })).toHaveTextContent(
      "Also check the tests",
    );
    expect(
      screen.getByRole("button", {
        name: fullSession ? "Interrupt session" : "Interrupt side chat",
      }),
    ).toBeEnabled();
    expect(useChatStore.getState().queuedMessages).toEqual([
      expect.objectContaining({ conversationId: childId, agentId: "agent_side" }),
    ]);

    act(() => conversationRegistry.acquire(childId).setState({ sessionStatus: "idle" }));
    await waitFor(() => expect(send).toHaveBeenCalledOnce());
    expect(send).toHaveBeenCalledWith(
      "Also check the tests",
      "agent_side",
      undefined,
      expect.objectContaining({ pinnedConversationId: childId }),
    );
    expect(screen.queryByRole("list", { name: "Queued messages" })).toBeNull();
  });

  it.each([
    { fullSession: false, activeConversationId: "conv_main" },
    { fullSession: false, activeConversationId: childId },
    { fullSession: true, activeConversationId: "conv_main" },
    { fullSession: true, activeConversationId: childId },
  ])(
    "drains after unmount (full session: $fullSession, active: $activeConversationId)",
    async ({ fullSession, activeConversationId }) => {
      useChatStore.setState({ conversationId: activeConversationId });
      writeAlwaysSteer(false);
      const view = renderPane(<SideChatPane childId={childId} fullSession={fullSession} />);
      const input = screen.getByTestId("side-chat-input");
      fireEvent.change(input, { target: { value: "Send after I switch tabs" } });
      fireEvent.keyDown(input, { key: "Enter" });
      view.unmount();
      expect(send).not.toHaveBeenCalled();

      conversationRegistry.acquire(childId).setState({ sessionStatus: "idle" });
      await waitFor(() => expect(send).toHaveBeenCalledOnce());
      expect(send).toHaveBeenCalledWith(
        "Send after I switch tabs",
        "agent_side",
        undefined,
        expect.objectContaining({ pinnedConversationId: childId }),
      );
      expect(useChatStore.getState().queuedMessages).toEqual([]);
    },
  );

  it.each([false, true])("edits and steers its queue (full session: %s)", (fullSession) => {
    writeAlwaysSteer(false);
    renderPane(<SideChatPane childId={childId} fullSession={fullSession} />);
    const input = screen.getByTestId("side-chat-input");
    for (const text of ["first", "second", "third"]) {
      fireEvent.change(input, { target: { value: text } });
      fireEvent.keyDown(input, { key: "Enter" });
    }
    const rows = () => screen.getAllByRole("listitem");
    expect(rows().map((row) => row.textContent)).toEqual(["first", "second", "third"]);

    fireEvent.click(within(rows()[2]!).getByRole("button", { name: "Edit queued message" }));
    expect(input).toHaveValue("third");
    fireEvent.click(within(rows()[0]!).getByRole("button", { name: "Send queued message now" }));
    expect(send).toHaveBeenCalledExactlyOnceWith(
      "first",
      "agent_side",
      undefined,
      expect.objectContaining({ pinnedConversationId: childId }),
    );

    fireEvent.keyDown(input, { key: "Enter", ctrlKey: true });
    expect(send.mock.calls.map(([text]) => text)).toEqual(["first", "second", "third"]);
    expect(input).toHaveValue("");
    expect(useChatStore.getState().queuedMessages).toEqual([]);
  });

  it.each([false, true])("restores a queued quote (full session: %s)", (fullSession) => {
    writeAlwaysSteer(false);
    useChatStore.setState({
      sideChatComposers: {
        [childId]: {
          text: "Follow up",
          files: [],
          quotes: [{ id: "quote", before: "Earlier answer", text: "Quoted passage" }],
        },
      },
    });
    renderPane(<SideChatPane childId={childId} fullSession={fullSession} />);
    const input = screen.getByTestId("side-chat-input");
    fireEvent.keyDown(input, { key: "Enter" });
    expect(screen.queryByRole("textbox", { name: "Reply text before quote 1" })).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Edit queued message" }));
    expect(screen.getByRole("textbox", { name: "Reply text before quote 1" })).toHaveValue(
      "Earlier answer",
    );
    expect(useChatStore.getState().sideChatComposers[childId]).toEqual({
      text: "Follow up",
      files: [],
      quotes: [expect.objectContaining({ before: "Earlier answer", text: "Quoted passage" })],
    });
    expect(input).toHaveValue("Follow up");
    expect(useChatStore.getState().queuedMessages).toEqual([]);
  });

  it("queues /compact for a running Codex side chat with Always steer off", () => {
    writeAlwaysSteer(false);
    renderPane(<SideChatPane childId={childId} />);
    const input = screen.getByTestId("side-chat-input");
    fireEvent.change(input, { target: { value: "/compact" } });
    fireEvent.keyDown(input, { key: "Enter" });

    expect(send).not.toHaveBeenCalled();
    expect(toast.error).not.toHaveBeenCalled();
    expect(useChatStore.getState().queuedMessages).toEqual([
      expect.objectContaining({ text: "/compact", command: "compact", conversationId: childId }),
    ]);
  });

  it("keeps a /compact draft that a running Codex side chat refuses to steer", () => {
    writeAlwaysSteer(true);
    renderPane(<SideChatPane childId={childId} />);
    const input = screen.getByTestId("side-chat-input");
    fireEvent.change(input, { target: { value: "/compact" } });
    fireEvent.keyDown(input, { key: "Enter" });

    expect(send).not.toHaveBeenCalled();
    expect(toast.error).toHaveBeenCalledExactlyOnceWith(
      "Compact is disabled while a chat is in progress",
      { richColors: true },
    );
    expect(input).toHaveValue("/compact");
  });

  it("keeps a full session's draft without interrupting on Escape", () => {
    renderPane(<SideChatPane childId={childId} fullSession />);
    const input = screen.getByTestId("side-chat-input");
    fireEvent.change(input, { target: { value: "Wait for this turn" } });
    fireEvent.keyDown(input, { key: "Escape" });

    expect(send).not.toHaveBeenCalled();
    expect(sessionsApi.interrupt).not.toHaveBeenCalled();
    expect(input).toHaveValue("Wait for this turn");
    expect(screen.getByRole("button", { name: "Send message" })).toBeEnabled();
    expect(screen.queryByTestId("side-chat-interrupt")).toBeNull();
  });

  it.each([
    { name: "idle", id: childId, readOnly: false, sessionStatus: "idle" as const },
    { name: "pending", id: "pending:side", readOnly: false, sessionStatus: "running" as const },
    { name: "read-only", id: childId, readOnly: true, sessionStatus: "running" as const },
  ])("has no interrupt button for a $name side chat", ({ id, readOnly, sessionStatus }) => {
    conversationRegistry.acquire(childId).setState({ sessionStatus });
    useChatStore.setState({ sessionStatus: "running" });

    renderPane(<SideChatPane childId={id} readOnly={readOnly} />);

    expect(screen.queryByTestId("side-chat-interrupt")).toBeNull();
    expect(sessionsApi.interrupt).not.toHaveBeenCalled();
    expect(sessionsApi.stopSession).not.toHaveBeenCalled();
  });
});

describe("side-chat send key", () => {
  it.each([false, true])(
    "follows the Submit with Mod+Enter setting (full session: %s)",
    (fullSession) => {
      writeSubmitWithModEnter(true);
      conversationRegistry.acquire(childId).setState({ sessionStatus: "idle" });
      renderPane(<SideChatPane childId={childId} fullSession={fullSession} />);
      const input = screen.getByTestId("side-chat-input");
      fireEvent.change(input, { target: { value: "First line" } });

      fireEvent.keyDown(input, { key: "Enter" });
      expect(send).not.toHaveBeenCalled();
      expect(input).toHaveValue("First line");

      fireEvent.keyDown(input, { key: "Enter", ctrlKey: true });
      expect(send).toHaveBeenCalledExactlyOnceWith(
        "First line",
        "agent_side",
        undefined,
        expect.objectContaining({ pinnedConversationId: childId }),
      );
      expect(input).toHaveValue("");
    },
  );
});

describe("seeded /side question survives an unmount before the child binds", () => {
  // Switching rail tabs (or crossing the mobile breakpoint) unmounts this pane.
  // The question must not die with it: it stays in the store until the send
  // actually dispatches, which needs the child's agent binding.
  it("defers the send while unbound, then sends exactly once on remount", async () => {
    conversationRegistry.acquire(childId).setState({ boundAgentId: null });
    useChatStore.setState({ sideChatDrafts: { [childId]: "why backoff?" } });

    const first = renderPane(<SideChatPane childId={childId} />);
    expect(send).not.toHaveBeenCalled();
    // Unmount before the binding arrives (drawer closed / tab switched).
    first.unmount();
    expect(useChatStore.getState().sideChatDrafts[childId]).toBe("why backoff?");

    // Remount with the binding known: the held question goes out, once.
    conversationRegistry.acquire(childId).setState({ boundAgentId: "agent_side" });
    renderPane(<SideChatPane childId={childId} />);

    await waitFor(() => expect(send).toHaveBeenCalledOnce());
    expect(send).toHaveBeenCalledWith("why backoff?", "agent_side", undefined, {
      pinnedConversationId: childId,
    });
    // Consumed, so a later remount can't send it a second time.
    expect(useChatStore.getState().sideChatDrafts[childId]).toBeUndefined();
    cleanup();
    renderPane(<SideChatPane childId={childId} />);
    await waitFor(() => expect(send).toHaveBeenCalledOnce());
  });

  it("sends once under StrictMode's replayed mount effect", async () => {
    // React StrictMode runs mount effects twice in development. The send must
    // consume the live store draft, not the one captured at render, or the
    // question goes out twice.
    useChatStore.setState({ sideChatDrafts: { [childId]: "why?" } });

    renderPane(
      <StrictMode>
        <SideChatPane childId={childId} />
      </StrictMode>,
    );

    await waitFor(() => expect(send).toHaveBeenCalledOnce());
    expect(useChatStore.getState().sideChatDrafts[childId]).toBeUndefined();
  });

  it("sends once when the binding arrives while still mounted", async () => {
    conversationRegistry.acquire(childId).setState({ boundAgentId: null });
    useChatStore.setState({ sideChatDrafts: { [childId]: "why?" } });
    renderPane(<SideChatPane childId={childId} />);
    expect(send).not.toHaveBeenCalled();

    act(() => conversationRegistry.acquire(childId).setState({ boundAgentId: "agent_side" }));

    await waitFor(() => expect(send).toHaveBeenCalledOnce());
    expect(useChatStore.getState().sideChatDrafts[childId]).toBeUndefined();
  });
});

describe("unsent composer state survives the pane moving", () => {
  // The pane mounts in the desktop rail OR the mobile drawer's portal, so
  // crossing the `md` breakpoint (a phone rotating) moves it between subtrees
  // and unmounts it — as does switching rail tabs. Its text and attachments
  // must not go with it, so they live in the store keyed by child id.
  function Host({ mobile }: { mobile: boolean }) {
    const pane = <SideChatPane childId={childId} />;
    return (
      <>
        <div data-testid="rail">{mobile ? <div data-testid="files" /> : pane}</div>
        {mobile && createPortal(<div data-testid="drawer">{pane}</div>, document.body)}
      </>
    );
  }

  it("keeps text and attachments across the mobile/desktop breakpoint", () => {
    const view = renderPane(<Host mobile />);
    fireEvent.change(screen.getByTestId("side-chat-input"), {
      target: { value: "half-typed question" },
    });
    const file = new File(["x"], "notes.txt", { type: "text/plain" });
    // The attach input is hidden (the "+" tray proxies to it), so no test id.
    fireEvent.change(document.querySelector('input[type="file"]')!, {
      target: { files: [file] },
    });
    expect(screen.getByText("notes.txt")).toBeInTheDocument();

    // Rotate to landscape: the rail takes over and the portal goes away.
    act(() => view.rerender(<Host mobile={false} />));

    expect(screen.getByTestId("side-chat-input")).toHaveValue("half-typed question");
    expect(screen.getByText("notes.txt")).toBeInTheDocument();

    // And back to portrait.
    act(() => view.rerender(<Host mobile />));
    expect(screen.getByTestId("side-chat-input")).toHaveValue("half-typed question");
  });

  it.each([false, true])(
    "drops only its own draft once sent (full session: %s)",
    async (fullSession) => {
      // Idle, so the trailing button is Send rather than Interrupt.
      conversationRegistry.acquire(childId).setState({ sessionStatus: "idle" });
      useChatStore
        .getState()
        .updateSideChatComposer("other-pane", (current) => ({ ...current, text: "keep me" }));
      renderPane(<SideChatPane childId={childId} fullSession={fullSession} />);
      fireEvent.change(screen.getByTestId("side-chat-input"), { target: { value: "ask this" } });
      fireEvent.click(screen.getByTestId("side-chat-send"));

      await waitFor(() => expect(send).toHaveBeenCalledOnce());
      expect(useChatStore.getState().sideChatComposers[childId]).toBeUndefined();
      expect(screen.getByTestId("side-chat-input")).toHaveValue("");
      expect(send).toHaveBeenCalledWith("ask this", "agent_side", undefined, {
        pinnedConversationId: childId,
      });
      expect(useChatStore.getState().sideChatComposers["other-pane"].text).toBe("keep me");
    },
  );

  it("is one row tall only in a grid cell", () => {
    const view = renderPane(<SideChatPane childId={childId} fullSession />);
    expect(screen.getByTestId("side-chat-input")).not.toHaveAttribute("rows");
    view.unmount();
    renderPane(<SideChatPane childId={childId} fullSession gridComposer={{}} />);
    expect(screen.getByTestId("side-chat-input")).toHaveAttribute("rows", "1");
  });

  it("gives Shift+Tab to a grid cell's permission cycle, and leaves a side chat's to the browser", () => {
    const cyclePermissionMode = vi.fn(() => true);
    const view = renderPane(
      <SideChatPane childId={childId} fullSession gridComposer={{ cyclePermissionMode }} />,
    );
    const shiftTabInit = { key: "Tab", shiftKey: true };
    expect(fireEvent.keyDown(screen.getByTestId("side-chat-input"), shiftTabInit)).toBe(false);
    expect(cyclePermissionMode).toHaveBeenCalledOnce();
    view.unmount();

    cyclePermissionMode.mockReturnValueOnce(false);
    const cell = renderPane(
      <SideChatPane childId={childId} fullSession gridComposer={{ cyclePermissionMode }} />,
    );
    expect(fireEvent.keyDown(screen.getByTestId("side-chat-input"), shiftTabInit)).toBe(true);
    cell.unmount();

    renderPane(<SideChatPane childId={childId} />);
    expect(fireEvent.keyDown(screen.getByTestId("side-chat-input"), shiftTabInit)).toBe(true);
    expect(cyclePermissionMode).toHaveBeenCalledTimes(2);
  });
});

describe("grid cell composer shares its session's draft", () => {
  const fileTag = { path: "src/app.ts", isDir: false, token: "@src/app.ts" };
  const sessionTag = { id: "sess_fix", title: "Fix CI", isSubagent: false, token: "@Fix CI" };
  const reviewComment = {
    id: "review",
    conversation_id: childId,
    path: "src/app.ts",
    body: "Rename this",
    status: "draft",
    start_index: 0,
    end_index: 0,
    created_at: 1,
    updated_at: 1,
    created_by: null,
    anchor_content: null,
    anchor_metadata: {
      pr_url: "https://github.example.com/acme/app/pull/1",
      side: "RIGHT",
      line: 4,
      head_sha: "a".repeat(40),
      base_sha: "b".repeat(40),
    },
  } as Comment;

  beforeEach(() => {
    conversationRegistry.acquire(childId).setState({ sessionStatus: "idle" });
  });
  afterEach(() => clearSessionDrafts());

  /** The cell's composer entry and its session draft, as the grid's bridge keeps them. */
  function seedCell(
    text: string,
    shared: Parameters<typeof setSessionDraft>[1] = { text, files: [] },
  ) {
    useChatStore.setState({
      sideChatComposers: { [gridCellComposerKey(childId)]: { text, files: [] } },
    });
    setSessionDraft(childId, shared);
  }

  const gridCell = () =>
    renderPane(<SideChatPane childId={childId} fullSession gridComposer={{}} />);

  /** A cell mounted over its session draft alone, so the bridge does the seeding. */
  function bridgedCell(sharedDraft: Parameters<typeof setSessionDraft>[1]) {
    setSessionDraft(childId, sharedDraft);
    const bridge = renderHook(() => useSharedSessionDraft(childId));
    gridCell();
    return bridge;
  }

  it("sends a tagged file and session as their markers, with the session hint", () => {
    const text = "Compare @src/app.ts with @Fix CI";
    const bridge = bridgedCell({
      text,
      files: [],
      mentions: { files: [fileTag], sessions: [sessionTag] },
    });

    fireEvent.click(screen.getByTestId("side-chat-send"));

    expect(send).toHaveBeenCalledExactlyOnceWith(
      `Compare [Attached file: src/app.ts] with [Session: "Fix CI" id=sess_fix subagent=no]\n\n${SESSION_MENTION_HINT}`,
      "agent_side",
      undefined,
      { pinnedConversationId: childId },
    );
    // The bridge mirrors the cleared composer, so the shared draft empties too.
    expect(getSessionDraft(childId)).toBeUndefined();
    bridge.unmount();
    // Remounting the cell starts empty: nothing from the sent draft comes back.
    renderHook(() => useSharedSessionDraft(childId));
    expect(useChatStore.getState().sideChatComposers[gridCellComposerKey(childId)]).toBeUndefined();
  });

  it("sends a pasted chip's file with the cell's message, directly", () => {
    const shot = new File(["a"], "shot.png", { type: "image/png" });
    const text = "Look at @shot.png";
    // A chip leaves the main composer as a tray file, so the shared draft carries its file.
    bridgedCell({ text, files: [shot] });
    fireEvent.click(screen.getByTestId("side-chat-send"));
    expect(send).toHaveBeenCalledExactlyOnceWith(
      text,
      "agent_side",
      [shot],
      expect.objectContaining({ pinnedConversationId: childId }),
    );
    expect(send.mock.calls[0]![2]![0]).toBe(shot);
  });

  it("queues a pasted chip's file with the cell's message while its session runs", () => {
    writeAlwaysSteer(false);
    const shot = new File(["a"], "shot.png", { type: "image/png" });
    conversationRegistry.acquire(childId).setState({ sessionStatus: "running" });
    bridgedCell({ text: "Look at @shot.png", files: [shot] });
    fireEvent.click(screen.getByTestId("side-chat-send"));
    const queued = useChatStore.getState().queuedMessages[0]!;
    expect(queued.text).toBe("Look at @shot.png");
    expect(queued.files).toHaveLength(1);
    expect(queued.files![0]).toBe(shot);
  });

  it("keeps an ordinary side chat's tray file name when the text refers to it", () => {
    conversationRegistry.acquire(childId).setState({ sessionStatus: "idle" });
    renderPane(<SideChatPane childId={childId} />);
    const notes = new File(["n"], "notes.txt", { type: "text/plain" });
    const input = screen.getByTestId("side-chat-input");
    fireEvent.change(input, { target: { value: "Summarize @notes.txt" } });
    fireEvent.paste(input, {
      clipboardData: { items: [{ kind: "file", type: notes.type, getAsFile: () => notes }] },
    });
    fireEvent.click(screen.getByTestId("side-chat-send"));
    const sent = send.mock.calls[0]!;
    expect(sent[0]).toBe("Summarize @notes.txt");
    expect((sent[2] as File[]).map((file) => file.name)).toEqual(["notes.txt"]);
  });

  it("keeps a grid cell's text and file names, including a file pasted into it", () => {
    const notes = new File(["n"], "notes.txt", { type: "text/plain" });
    const shot = new File(["c"], "image.png", { type: "image/png" });
    const pasted = new File(["t"], "image.png", { type: "image/png" });
    bridgedCell({ text: "Summarize @notes.txt and @image.png", files: [notes, shot] });
    fireEvent.paste(screen.getByTestId("side-chat-input"), {
      clipboardData: { items: [{ kind: "file", type: pasted.type, getAsFile: () => pasted }] },
    });
    fireEvent.click(screen.getByTestId("side-chat-send"));
    const sent = send.mock.calls[0]!;
    expect(sent[0]).toBe("Summarize @notes.txt and @image.png");
    expect((sent[2] as File[]).map((file) => file.name)).toEqual([
      "notes.txt",
      "image.png",
      "image.png",
    ]);
  });

  it("sends a tagged skill command as an ordinary message, not as a local command", () => {
    conversationRegistry
      .acquire(childId)
      .setState({ sessionHarness: "claude-sdk", sessionStatus: "idle" });
    skillsFixture.current = {
      skills: [{ name: "review", description: "Review" }],
      skillsStatus: null,
    };
    const text = "/review @Fix CI";
    seedCell(text, { text, files: [], mentions: { files: [], sessions: [sessionTag] } });
    gridCell();

    fireEvent.click(screen.getByTestId("side-chat-send"));

    expect(sendSlashCommand).not.toHaveBeenCalled();
    expect(send).toHaveBeenCalledExactlyOnceWith(
      `/review [Session: "Fix CI" id=sess_fix subagent=no]\n\n${SESSION_MENTION_HINT}`,
      "agent_side",
      undefined,
      { pinnedConversationId: childId },
    );
  });

  it("runs an untagged skill command locally", () => {
    conversationRegistry
      .acquire(childId)
      .setState({ sessionHarness: "claude-sdk", sessionStatus: "idle" });
    skillsFixture.current = {
      skills: [{ name: "review", description: "Review" }],
      skillsStatus: null,
    };
    seedCell("/review", { text: "/review", files: [] });
    gridCell();

    fireEvent.click(screen.getByTestId("side-chat-send"));

    expect(send).not.toHaveBeenCalled();
    expect(sendSlashCommand).toHaveBeenCalledExactlyOnceWith("review", "", "agent_side", {
      pinnedConversationId: childId,
    });
  });

  it("sends a cell's review comments with its instructions, then clears them", () => {
    const bridge = bridgedCell({
      text: "Address this",
      files: [],
      reviewComments: [reviewComment],
    });

    expect(
      screen.getByRole("button", { name: "Open local review comment src/app.ts:4 (new)" }),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("side-chat-send"));

    const message = send.mock.calls[0]![0];
    expect(message).toMatch(/^Address this\n\n```local-review-comment\n\{/);
    expect(message).toContain('"body": "Rename this"');
    expect(getSessionDraft(childId)).toBeUndefined();
    bridge.unmount();
    renderHook(() => useSharedSessionDraft(childId));
    expect(useChatStore.getState().sideChatComposers[gridCellComposerKey(childId)]).toBeUndefined();
  });

  it("refuses a `!` send that carries a tag and keeps the draft", () => {
    const text = "!cat @src/app.ts";
    bridgedCell({ text, files: [], mentions: { files: [fileTag], sessions: [] } });
    expect(screen.getByTestId("composer-shell-mode-indicator")).toHaveTextContent(
      SHELL_MENTION_REFUSAL,
    );

    fireEvent.click(screen.getByTestId("side-chat-send"));

    expect(send).not.toHaveBeenCalled();
    expect(screen.getByTestId("side-chat-command-notice")).toHaveTextContent(SHELL_MENTION_REFUSAL);
    expect(screen.getByTestId("side-chat-input")).toHaveValue(text);
  });

  // The review comments alone would make a bare `!` a command.
  it.each(["!", "!git status"])(
    "refuses a `!` send of %j that review comments would reach the shell with",
    (text) => {
      bridgedCell({ text, files: [], reviewComments: [reviewComment] });

      expect(screen.getByTestId("composer-shell-mode-indicator")).toHaveTextContent(
        SHELL_REVIEW_COMMENT_REFUSAL,
      );
      expect(screen.getByTestId("composer-highlight-overlay").textContent).toBe(text);
      fireEvent.click(screen.getByTestId("side-chat-send"));

      expect(send).not.toHaveBeenCalled();
      expect(screen.getByTestId("side-chat-command-notice")).toHaveTextContent(
        SHELL_REVIEW_COMMENT_REFUSAL,
      );
      expect(screen.getByTestId("side-chat-input")).toHaveValue(text);
    },
  );

  /** Fails a grid send of `sent` and mounts the cell, which restores it. */
  function failedGridSend(sent: string) {
    const entry = conversationRegistry.acquire(childId);
    entry.setState({
      sessionStatus: "idle",
      abortController: new AbortController(),
      failedSendDraft: { conversationId: childId, text: sent, files: [], stableId: "retry-stable" },
    });
    renderHook(() => useSharedSessionDraft(childId));
    gridCell();
    return entry;
  }

  it("clears a restored grid draft once its send is delivered, if the user left it as restored", async () => {
    const sent = `Compare [Session: "Fix CI" id=sess_fix subagent=no]\n\n${SESSION_MENTION_HINT}`;
    const entry = failedGridSend(sent);
    expect(screen.getByTestId("side-chat-input")).toHaveValue("Compare @Fix CI");

    act(() =>
      entry.setState({
        restoredSendDraft: { ...entry.getState().restoredSendDraft!, delivered: true },
      }),
    );

    await waitFor(() => expect(screen.getByTestId("side-chat-input")).toHaveValue(""));
  });

  it("keeps a restored grid draft the user edited after the failed send", () => {
    const sent = `Compare [Session: "Fix CI" id=sess_fix subagent=no]\n\n${SESSION_MENTION_HINT}`;
    const entry = failedGridSend(sent);
    fireEvent.change(screen.getByTestId("side-chat-input"), {
      target: { value: "Compare @Fix CI, then more" },
    });

    act(() =>
      entry.setState({
        restoredSendDraft: { ...entry.getState().restoredSendDraft!, delivered: true },
      }),
    );

    expect(screen.getByTestId("side-chat-input")).toHaveValue("Compare @Fix CI, then more");
  });

  it("sends a review comment on its own with the instruction to address it", () => {
    seedCell("", { text: "", files: [], reviewComments: [reviewComment] });
    gridCell();

    fireEvent.click(screen.getByTestId("side-chat-send"));

    expect(send.mock.calls[0]![0]).toMatch(
      /^Please address these local review comments:\n\n```local-review-comment\n/,
    );
  });

  it("sends a quote card with its reply draft, as the full-screen composer does", () => {
    const replyDraft: StoredReplyDraft = {
      version: 1,
      quotes: [{ before: "Intro", text: "Quoted line" }],
      text: "Reply",
    };
    setSessionDraft(childId, {
      text: serializeReplyDraft(replyDraft),
      files: [],
      replyDraft,
    });
    useChatStore.setState({
      sideChatComposers: {
        [gridCellComposerKey(childId)]: {
          text: "Reply",
          files: [],
          quotes: [{ id: "q", before: "Intro", text: "Quoted line" }],
        },
      },
    });
    gridCell();

    fireEvent.click(screen.getByTestId("side-chat-send"));

    expect(send).toHaveBeenCalledExactlyOnceWith(
      serializeReplyDraft(replyDraft),
      "agent_side",
      undefined,
      { pinnedConversationId: childId, replyDraft },
    );
  });

  it("edits a sent message with its session tag back as a token and resends it unchanged", async () => {
    const sent = `Summarize [Session: "Fix CI" id=sess_fix subagent=no]\n\n${SESSION_MENTION_HINT}`;
    seedSentMessage(sent);
    seedCell("Old draft");
    gridCell();

    fireEvent.click(screen.getByRole("button", { name: "Copy to composer" }));
    fireEvent.click(
      within(await screen.findByRole("dialog", { name: "Replace your draft?" })).getByRole(
        "button",
        { name: "Replace draft" },
      ),
    );

    await waitFor(() =>
      expect(screen.getByTestId("side-chat-input")).toHaveValue("Summarize @Fix CI"),
    );
    fireEvent.click(screen.getByTestId("side-chat-send"));
    expect(send).toHaveBeenCalledExactlyOnceWith(sent, "agent_side", undefined, {
      pinnedConversationId: childId,
    });
  });

  it("drops the cell's stale tags when an edited message replaces its draft", async () => {
    // The replaced draft tagged "@Fix CI"; the recalled message has that text as plain words.
    seedSentMessage("Ping @Fix CI");
    seedCell("Old draft", {
      text: "Old draft",
      files: [],
      mentions: { files: [], sessions: [sessionTag] },
    });
    gridCell();

    fireEvent.click(screen.getByRole("button", { name: "Copy to composer" }));
    fireEvent.click(
      within(await screen.findByRole("dialog", { name: "Replace your draft?" })).getByRole(
        "button",
        { name: "Replace draft" },
      ),
    );

    await waitFor(() => expect(screen.getByTestId("side-chat-input")).toHaveValue("Ping @Fix CI"));
    fireEvent.click(screen.getByTestId("side-chat-send"));
    expect(send).toHaveBeenCalledExactlyOnceWith("Ping @Fix CI", "agent_side", undefined, {
      pinnedConversationId: childId,
    });
  });

  it("restores a failed grid send with its session tag as a token, and resends it unchanged", () => {
    const sent = `Compare [Session: "Fix CI" id=sess_fix subagent=no]\n\n${SESSION_MENTION_HINT}`;
    failedGridSend(sent);

    expect(screen.getByTestId("side-chat-input")).toHaveValue("Compare @Fix CI");
    fireEvent.click(screen.getByTestId("side-chat-send"));
    expect(send).toHaveBeenCalledExactlyOnceWith(sent, "agent_side", undefined, {
      pinnedConversationId: childId,
    });
  });

  it("sends a built-in command with a review comment as a message, not a menu pick on Enter", () => {
    conversationRegistry
      .acquire(childId)
      .setState({ sessionHarness: "claude-sdk", sessionStatus: "idle" });
    seedCell("", { text: "", files: [], reviewComments: [reviewComment] });
    gridCell();
    const input = screen.getByTestId("side-chat-input");

    fireEvent.focus(input);
    fireEvent.change(input, { target: { value: "/help" } });
    fireEvent.keyDown(input, { key: "Enter" });

    expect(screen.queryByTestId("side-chat-command-notice")).toBeNull();
    expect(send).toHaveBeenCalledExactlyOnceWith(
      expect.stringMatching(/^\/help\n\n```local-review-comment\n/),
      "agent_side",
      undefined,
      { pinnedConversationId: childId },
    );
  });

  it("queues a cell's send while its session works, and sends it when the turn ends", async () => {
    writeAlwaysSteer(false);
    conversationRegistry.acquire(childId).setState({ sessionStatus: "running" });
    gridCell();
    const input = screen.getByTestId("side-chat-input");
    fireEvent.change(input, { target: { value: "Next step" } });
    fireEvent.click(screen.getByTestId("side-chat-send"));

    expect(send).not.toHaveBeenCalled();
    expect(input).toHaveValue("");
    expect(screen.getByRole("list", { name: "Queued messages" })).toHaveTextContent("Next step");
    expect(useChatStore.getState().queuedMessages).toEqual([
      expect.objectContaining({
        conversationId: childId,
        text: "Next step",
        agentId: "agent_side",
      }),
    ]);

    act(() => conversationRegistry.acquire(childId).setState({ sessionStatus: "idle" }));
    await waitFor(() => expect(send).toHaveBeenCalledOnce());
    expect(send).toHaveBeenCalledWith(
      "Next step",
      "agent_side",
      undefined,
      expect.objectContaining({ pinnedConversationId: childId }),
    );
    expect(useChatStore.getState().queuedMessages).toEqual([]);
  });

  it("queues a cell's tagged message with its review comments, then clears the cell's chips", () => {
    writeAlwaysSteer(false);
    conversationRegistry.acquire(childId).setState({ sessionStatus: "running" });
    bridgedCell({
      text: "Compare @src/app.ts with @Fix CI",
      files: [],
      mentions: { files: [fileTag], sessions: [sessionTag] },
      reviewComments: [reviewComment],
    });
    fireEvent.click(screen.getByTestId("side-chat-send"));

    expect(send).not.toHaveBeenCalled();
    const [queued] = useChatStore.getState().queuedMessages;
    expect(queued?.text).toMatch(
      /^Compare \[Attached file: src\/app\.ts\] with \[Session: "Fix CI" id=sess_fix subagent=no\]\n\n```local-review-comment\n/,
    );
    expect(queued?.text).toContain('"body": "Rename this"');
    expect(queued?.text.endsWith(SESSION_MENTION_HINT)).toBe(true);
    expect(screen.queryByRole("button", { name: /Open local review comment/ })).toBeNull();
    expect(getSessionDraft(childId)).toBeUndefined();
  });

  it("queues a cell's quote card with the reply draft of its tagged message", () => {
    writeAlwaysSteer(false);
    conversationRegistry.acquire(childId).setState({ sessionStatus: "running" });
    const replyDraft: StoredReplyDraft = {
      version: 1,
      quotes: [{ before: "Ask @Fix CI", text: "Quoted line" }],
      text: "Reply",
    };
    bridgedCell({
      text: serializeReplyDraft(replyDraft),
      files: [],
      replyDraft,
      mentions: { files: [], sessions: [sessionTag] },
      reviewComments: [reviewComment],
    });
    fireEvent.click(screen.getByTestId("side-chat-send"));

    expect(useChatStore.getState().queuedMessages).toEqual([
      expect.objectContaining({
        replyDraft: {
          version: 1,
          quotes: [
            { before: 'Ask [Session: "Fix CI" id=sess_fix subagent=no]', text: "Quoted line" },
          ],
          text: expect.stringContaining("```local-review-comment\n"),
        },
      }),
    ]);
  });

  it("edits a queued cell message with its tags back as tokens, and resends it unchanged", () => {
    writeAlwaysSteer(false);
    conversationRegistry.acquire(childId).setState({ sessionStatus: "running" });
    bridgedCell({
      text: "Compare @src/app.ts with @Fix CI",
      files: [],
      mentions: { files: [fileTag], sessions: [sessionTag] },
    });
    fireEvent.click(screen.getByTestId("side-chat-send"));
    const queuedText = useChatStore.getState().queuedMessages[0]!.text;

    fireEvent.click(screen.getByRole("button", { name: "Edit queued message" }));
    expect(screen.getByTestId("side-chat-input")).toHaveValue("Compare @src/app.ts with @Fix CI");
    expect(useChatStore.getState().queuedMessages).toEqual([]);

    act(() => conversationRegistry.acquire(childId).setState({ sessionStatus: "idle" }));
    fireEvent.click(screen.getByTestId("side-chat-send"));
    expect(send).toHaveBeenCalledExactlyOnceWith(queuedText, "agent_side", undefined, {
      pinnedConversationId: childId,
    });
  });

  it("edits a queued cell quote card with its tags back as tokens, and resends it unchanged", () => {
    writeAlwaysSteer(false);
    conversationRegistry.acquire(childId).setState({ sessionStatus: "running" });
    const replyDraft: StoredReplyDraft = {
      version: 1,
      quotes: [{ before: "Check @src/app.ts, ask @Fix CI", text: "Quoted line" }],
      text: "Reply",
    };
    bridgedCell({
      text: serializeReplyDraft(replyDraft),
      files: [],
      replyDraft,
      mentions: { files: [fileTag], sessions: [sessionTag] },
    });
    fireEvent.click(screen.getByTestId("side-chat-send"));
    const queued = useChatStore.getState().queuedMessages[0]!;

    fireEvent.click(screen.getByRole("button", { name: "Edit queued message" }));
    expect(screen.getByRole("textbox", { name: "Reply text before quote 1" })).toHaveValue(
      "Check @src/app.ts, ask @Fix CI",
    );
    expect(getSessionDraft(childId)?.mentions).toEqual({
      files: [expect.objectContaining({ path: "src/app.ts", token: "@src/app.ts" })],
      sessions: [expect.objectContaining({ id: "sess_fix" })],
    });
    expect(useChatStore.getState().queuedMessages).toEqual([]);

    act(() => conversationRegistry.acquire(childId).setState({ sessionStatus: "idle" }));
    fireEvent.click(screen.getByTestId("side-chat-send"));
    expect(send).toHaveBeenCalledExactlyOnceWith(queued.text, "agent_side", undefined, {
      pinnedConversationId: childId,
      replyDraft: queued.replyDraft,
    });
  });

  it("queues finished dictation in a busy full grid session", () => {
    writeAlwaysSteer(false);
    conversationRegistry.acquire(childId).setState({ sessionStatus: "running" });
    gridCell();
    act(() => mic.current!.onTranscript("follow up"));
    act(() => mic.current!.onVoiceSend!());
    expect(useChatStore.getState().queuedMessages).toEqual([
      expect.objectContaining({ text: "follow up", conversationId: childId }),
    ]);
    expect(sessionsApi.interrupt).not.toHaveBeenCalled();
  });

  it("posts a cell's /side command into its busy session, and queues other messages", () => {
    writeAlwaysSteer(false);
    conversationRegistry.acquire(childId).setState({ sessionStatus: "running" });
    gridCell();
    const input = screen.getByTestId("side-chat-input");
    fireEvent.change(input, { target: { value: "/side Explain the failure" } });
    fireEvent.click(screen.getByTestId("side-chat-send"));

    expect(send).toHaveBeenCalledExactlyOnceWith(
      "/side Explain the failure",
      "agent_side",
      undefined,
      { pinnedConversationId: childId },
    );
    expect(useChatStore.getState().queuedMessages).toEqual([]);

    fireEvent.change(input, { target: { value: "Explain the failure" } });
    fireEvent.click(screen.getByTestId("side-chat-send"));
    expect(send).toHaveBeenCalledOnce();
    expect(useChatStore.getState().queuedMessages).toEqual([
      expect.objectContaining({ text: "Explain the failure", conversationId: childId }),
    ]);
  });

  it("steers a cell's queued messages with Mod+Enter, as the full-screen composer does", () => {
    writeAlwaysSteer(false);
    conversationRegistry.acquire(childId).setState({ sessionStatus: "running" });
    gridCell();
    const input = screen.getByTestId("side-chat-input");
    for (const text of ["first", "second"]) {
      fireEvent.change(input, { target: { value: text } });
      fireEvent.keyDown(input, { key: "Enter" });
    }
    fireEvent.change(input, { target: { value: "third" } });
    fireEvent.keyDown(input, { key: "Enter", ctrlKey: true });

    expect(send.mock.calls.map(([text]) => text)).toEqual(["first", "second", "third"]);
    expect(useChatStore.getState().queuedMessages).toEqual([]);
  });

  it("queues a cell's draft behind its backlog with Mod+Enter when Always steer is on", () => {
    writeAlwaysSteer(true);
    conversationRegistry.acquire(childId).setState({ sessionStatus: "running" });
    useChatStore.setState({
      queuedMessages: [
        { queueId: "q_cell", text: "first", conversationId: childId, agentId: "agent_side" },
      ],
    });
    gridCell();
    const input = screen.getByTestId("side-chat-input");
    fireEvent.change(input, { target: { value: "after the turn" } });
    fireEvent.keyDown(input, { key: "Enter", ctrlKey: true });

    expect(send).not.toHaveBeenCalled();
    expect(input).toHaveValue("");
    expect(useChatStore.getState().queuedMessages.map(({ text }) => text)).toEqual([
      "first",
      "after the turn",
    ]);
  });

  it("posts a cell's send into its busy session when Always steer is on", () => {
    conversationRegistry.acquire(childId).setState({ sessionStatus: "running" });
    gridCell();
    fireEvent.change(screen.getByTestId("side-chat-input"), {
      target: { value: "Redirect now" },
    });
    fireEvent.click(screen.getByTestId("side-chat-send"));

    expect(send).toHaveBeenCalledExactlyOnceWith("Redirect now", "agent_side", undefined, {
      pinnedConversationId: childId,
    });
    expect(useChatStore.getState().queuedMessages).toEqual([]);
  });

  it("offers Send, not Interrupt, for a cell's draft while its session works", () => {
    writeAlwaysSteer(false);
    // The streaming response makes Interrupt ready; a grid cell's Escape never interrupts.
    conversationRegistry.acquire(childId).setState({
      sessionStatus: "running",
      activeResponse: { responseId: "codex_turn_side", state: "streaming", error: null },
    });
    gridCell();
    const input = screen.getByTestId("side-chat-input");

    fireEvent.change(input, { target: { value: "Keep going" } });
    expect(screen.queryByRole("button", { name: "Interrupt session" })).toBeNull();
    expect(screen.getByTestId("side-chat-send")).toBeEnabled();
    fireEvent.keyDown(input, { key: "Escape" });
    expect(sessionsApi.interrupt).not.toHaveBeenCalled();
    expect(input).toHaveValue("Keep going");

    fireEvent.change(input, { target: { value: "" } });
    fireEvent.keyDown(input, { key: "Escape" });
    expect(sessionsApi.interrupt).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Interrupt session" })).toBeEnabled();
  });

  it("leaves a side chat alone when its session has a shared draft", () => {
    setSessionDraft(childId, {
      text: "shared @Fix CI",
      files: [],
      mentions: { files: [], sessions: [sessionTag] },
      reviewComments: [reviewComment],
    });
    renderPane(<SideChatPane childId={childId} />);

    expect(screen.queryByRole("button", { name: /Open local review comment/ })).toBeNull();
    fireEvent.change(screen.getByTestId("side-chat-input"), {
      target: { value: "ask about it" },
    });
    fireEvent.click(screen.getByTestId("side-chat-send"));

    expect(send).toHaveBeenCalledExactlyOnceWith("ask about it", "agent_side", undefined, {
      pinnedConversationId: childId,
    });
    expect(getSessionDraft(childId)?.reviewComments).toEqual([reviewComment]);
  });
});

describe("history a side chat copied from its parent", () => {
  function userItem(id: string, responseId: string, text: string) {
    return {
      id,
      response_id: responseId,
      type: "message" as const,
      role: "user" as const,
      status: "completed" as const,
      content: [{ type: "input_text" as const, text }],
    };
  }
  function listSideChat() {
    mockSession.labels = { "omnigent.side_chat": "1" };
    mockSession.snapshot = { sideChatParentId: "conv_main" };
  }

  it("hides exactly the items the fork copied, on any device", () => {
    listSideChat();
    // This browser's own snapshot would hide nothing; the fork's copies say otherwise.
    localStorage.setItem(`omnigent.sideChatInherited:${childId}`, "[]");
    const copied = childId.slice(0, 12);
    conversationRegistry.acquire(childId).setState({
      sessionHarness: "openai-agents",
      loadingConversation: false,
      // The copy ends on a hidden input, and the reply before it, the fork and the
      // side chat's first question all share one second.
      blocks: itemsToBlocks([
        { ...userItem(`${copied}old`, "resp_old", "Copied earlier"), created_at: 990 },
        { ...userItem(`${copied}reply`, "resp_reply", "Copied reply"), created_at: 1_000 },
        {
          ...userItem(`${copied}tail`, "resp_tail", "Hidden input"),
          created_at: 1_000,
          is_meta: true,
        },
        { ...userItem("item_side", "resp_side", "Asked in the side chat"), created_at: 1_000 },
      ]),
    });

    renderPane(<SideChatPane childId={childId} />);

    expect(screen.queryByText("Copied earlier")).toBeNull();
    expect(screen.queryByText("Copied reply")).toBeNull();
    expect(screen.queryByText("Hidden input")).toBeNull();
    expect(screen.getByText("Asked in the side chat")).toBeInTheDocument();
  });

  it("keeps a copied hidden anchor before later side-chat turns", () => {
    listSideChat();
    const copied = userItem(`${childId.slice(0, 12)}copy`, "resp_copy", "Copied context");
    const later = userItem("side_later", "resp_later", "Later side turn");
    conversationRegistry.acquire(childId).setState({
      sessionHarness: "openai-agents",
      loadingConversation: false,
      blocks: itemsToBlocks([copied, later]),
      loadedItemIds: [copied.id, later.id],
      failedInputs: [
        {
          pendingId: "pending_first",
          content: [{ type: "input_text", text: "Lost send" }],
          precedingItemIds: [copied.id],
          followingItemIds: [],
        },
      ],
    });
    renderPane(
      <MemoryRouter>
        <SideChatPane childId={childId} />
      </MemoryRouter>,
    );
    expect(screen.queryByText("Copied context")).toBeNull();
    const notice = screen.getByTestId("message-undelivered");
    const laterText = screen.getByText("Later side turn");
    expect(notice.compareDocumentPosition(laterText) & Node.DOCUMENT_POSITION_FOLLOWING).not.toBe(
      0,
    );
  });

  it("waits for the session before choosing which history to hide", () => {
    loadingSession.id = childId;
    const entry = conversationRegistry.acquire(childId);
    entry.setState({ sessionHarness: "openai-agents", loadingConversation: true });
    const { rerender } = renderPane(<SideChatPane childId={childId} />);
    act(() =>
      entry.setState({
        loadingConversation: false,
        blocks: itemsToBlocks([
          userItem(`${childId.slice(0, 12)}copy`, "resp_copy", "Copied reply"),
          userItem("item_side", "resp_side", "Asked in the side chat"),
        ]),
      }),
    );
    expect(screen.queryByText("Asked in the side chat")).toBeNull();

    loadingSession.id = null;
    listSideChat();
    rerender(<SideChatPane childId={childId} />);

    expect(screen.queryByText("Copied reply")).toBeNull();
    expect(screen.getByText("Asked in the side chat")).toBeInTheDocument();
    expect(localStorage.getItem(`omnigent.sideChatInherited:${childId}`)).toBeNull();
  });

  it.each([false, true])(
    "does not hide a new turn when a delayed snapshot settles (failed: %s)",
    (failed) => {
      loadingSession.id = childId;
      const entry = conversationRegistry.acquire(childId);
      entry.setState({ sessionHarness: "openai-agents", loadingConversation: true });
      const { rerender } = renderPane(<SideChatPane childId={childId} />);
      const copied = userItem(`${childId.slice(0, 12)}copy`, "resp_copy", "Copied reply");
      act(() => entry.setState({ loadingConversation: false, blocks: itemsToBlocks([copied]) }));
      act(() =>
        entry.setState({
          blocks: itemsToBlocks([
            copied,
            userItem("item_side", "resp_side", "A new side-chat turn"),
          ]),
        }),
      );
      loadingSession.id = null;
      failedSession.id = failed ? childId : null;
      rerender(<SideChatPane childId={childId} />);

      expect(screen.getByText("A new side-chat turn")).toBeInTheDocument();
      expect(screen.queryByText("Copied reply")).toBeNull();
      const saved = localStorage.getItem(`omnigent.sideChatInherited:${childId}`);
      expect(saved === null ? null : JSON.parse(saved)).toEqual(failed ? null : [copied.id]);
      if (failed) {
        failedSession.id = null;
        listSideChat();
        rerender(<SideChatPane childId={childId} />);
        expect(screen.queryByText("Copied reply")).toBeNull();
        expect(screen.getByText("A new side-chat turn")).toBeInTheDocument();
      }
    },
  );

  it("uses a saved legacy boundary when the snapshot fails", () => {
    failedSession.id = childId;
    localStorage.setItem(`omnigent.sideChatInherited:${childId}`, '["legacy_copy"]');
    conversationRegistry.acquire(childId).setState({
      sessionHarness: "openai-agents",
      loadingConversation: false,
      blocks: itemsToBlocks([
        userItem("legacy_copy", "resp_copy", "Copied reply"),
        userItem("item_side", "resp_side", "A saved side-chat turn"),
      ]),
    });

    renderPane(<SideChatPane childId={childId} />);

    expect(screen.queryByText("Copied reply")).toBeNull();
    expect(screen.getByText("A saved side-chat turn")).toBeInTheDocument();
    expect(localStorage.getItem(`omnigent.sideChatInherited:${childId}`)).toBe('["legacy_copy"]');
  });

  it("leaves a listed Codex side chat's own transcript alone", () => {
    listSideChat();
    const entry = conversationRegistry.acquire(childId);
    entry.setState({ sessionHarness: "codex-native", loadingConversation: true });
    renderPane(<SideChatPane childId={childId} />);
    act(() =>
      entry.setState({
        loadingConversation: false,
        blocks: itemsToBlocks([
          // A native fork copies nothing, so even a prefix-looking id is its own turn.
          userItem(`${childId.slice(0, 12)}own`, "resp_own", "Asked in the Codex side chat"),
          userItem("item_next", "resp_next", "Followed up"),
        ]),
      }),
    );

    expect(screen.getByText("Asked in the Codex side chat")).toBeInTheDocument();
    expect(screen.getByText("Followed up")).toBeInTheDocument();
    expect(localStorage.getItem(`omnigent.sideChatInherited:${childId}`)).toBeNull();
  });

  it("hides nothing when the fork copied nothing", () => {
    listSideChat();
    const entry = conversationRegistry.acquire(childId);
    entry.setState({ sessionHarness: "openai-agents", loadingConversation: true });
    renderPane(<SideChatPane childId={childId} />);
    act(() =>
      entry.setState({
        loadingConversation: false,
        blocks: itemsToBlocks([userItem("item_side", "resp_side", "Asked in the side chat")]),
      }),
    );

    expect(screen.getByText("Asked in the side chat")).toBeInTheDocument();
    expect(localStorage.getItem(`omnigent.sideChatInherited:${childId}`)).toBeNull();
  });
});

describe("side chat closed by the server", () => {
  it.each<Record<string, string>>([
    { "omnigent.closed": "true" },
    {
      "omnigent.closed": "true",
      "omnigent.wrapper": "codex-native-ui-subagent",
      "omnigent.codex_native.agent_nickname": "Side chat",
    },
  ])("is read-only when closed without recovery support (%j)", (labels) => {
    mockSession.labels = labels;
    renderPane(<SideChatPane childId={childId} />);

    expect(
      screen.getByText("This side chat has ended and can’t be continued."),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("side-chat-input")).toBeNull();
    expect(sessionsApi.stopSession).not.toHaveBeenCalled();
  });

  it("sends another message to a closed Codex side chat", async () => {
    mockSession.labels = {
      "omnigent.closed": "true",
      "omnigent.wrapper": "codex-native-ui-subagent",
      "omnigent.codex_native.agent_nickname": "Side chat",
      "omnigent.codex_native.side_chat_resume": "true",
    };
    conversationRegistry.acquire(childId).setState({ sessionStatus: "idle" });
    renderPane(<SideChatPane childId={childId} />);

    fireEvent.change(screen.getByTestId("side-chat-input"), { target: { value: "Continue" } });
    fireEvent.keyDown(screen.getByTestId("side-chat-input"), { key: "Enter" });

    await waitFor(() =>
      expect(send).toHaveBeenCalledWith("Continue", "agent_side", undefined, {
        pinnedConversationId: childId,
      }),
    );
  });

  it("preserves read-only access for a closed Codex side chat", () => {
    mockSession.labels = {
      "omnigent.closed": "true",
      "omnigent.wrapper": "codex-native-ui-subagent",
      "omnigent.codex_native.agent_nickname": "Side chat",
      "omnigent.codex_native.side_chat_resume": "true",
    };
    renderPane(<SideChatPane childId={childId} readOnly />);

    expect(screen.queryByTestId("side-chat-input")).toBeNull();
  });

  it("re-reads the child's labels after the opening /side send settles", async () => {
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");
    useChatStore.setState({ sideChatDrafts: { [childId]: "why?" } });
    renderPane(<SideChatPane childId={childId} />);

    await waitFor(() =>
      expect(send).toHaveBeenCalledWith("why?", "agent_side", undefined, {
        pinnedConversationId: childId,
      }),
    );
    await waitFor(() =>
      expect(invalidate).toHaveBeenCalledWith({ queryKey: ["session", childId] }),
    );
  });

  it("re-reads the child's labels after a send settles", async () => {
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");
    act(() => conversationRegistry.acquire(childId).setState({ sessionStatus: "idle" }));
    renderPane(<SideChatPane childId={childId} />);

    fireEvent.change(screen.getByTestId("side-chat-input"), { target: { value: "hi" } });
    fireEvent.keyDown(screen.getByTestId("side-chat-input"), { key: "Enter" });

    await waitFor(() =>
      expect(invalidate).toHaveBeenCalledWith({ queryKey: ["session", childId] }),
    );
  });
});

describe("side-chat context ring", () => {
  const renderWithTooltips = (ui: ReactNode) => renderPane(<TooltipProvider>{ui}</TooltipProvider>);

  it("hides the ring while the side chat matches the main chat's usage", () => {
    useChatStore.setState({ contextWindow: 1000, tokensUsed: 400 });
    conversationRegistry.acquire(childId).setState({ contextWindow: 1000, tokensUsed: 402 });
    renderWithTooltips(<SideChatPane childId={childId} />);

    expect(screen.queryByTestId("composer-context-ring")).toBeNull();
  });

  it("shows the side chat's own usage once it differs from the main chat", () => {
    useChatStore.setState({ contextWindow: 1000, tokensUsed: 400 });
    const entry = conversationRegistry.acquire(childId);
    entry.setState({ contextWindow: 1000, tokensUsed: 400 });
    renderWithTooltips(<SideChatPane childId={childId} />);
    expect(screen.queryByTestId("composer-context-ring")).toBeNull();

    act(() => entry.setState({ tokensUsed: 120 }));
    expect(screen.getByLabelText("12% of context used")).toBeInTheDocument();
  });

  it("shows the ring when the main chat has no usage figures", () => {
    conversationRegistry.acquire(childId).setState({ contextWindow: 1000, tokensUsed: 250 });
    renderWithTooltips(<SideChatPane childId={childId} />);

    expect(screen.getByLabelText("25% of context used")).toBeInTheDocument();
  });

  it("leaves a sub-agent's full session without a ring", () => {
    conversationRegistry.acquire(childId).setState({ contextWindow: 1000, tokensUsed: 250 });
    renderWithTooltips(<SideChatPane childId={childId} fullSession />);

    expect(screen.queryByTestId("composer-context-ring")).toBeNull();
  });
});

describe("side-chat scroll position", () => {
  const earlierAnswer = itemsToBlocks([
    {
      id: "earlier",
      response_id: "turn_earlier",
      type: "message",
      role: "assistant",
      status: "completed",
      content: [{ type: "output_text", text: "Earlier side-chat answer" }],
    },
  ]);

  function scrollReaderUp() {
    const transcript = screen.getByText("Earlier side-chat answer").closest(".overflow-y-auto")!;
    Object.defineProperties(transcript, {
      scrollHeight: { configurable: true, value: 1000 },
      clientHeight: { configurable: true, value: 300 },
    });
    fireEvent.scroll(transcript);
  }

  it.each([
    { name: "side chat", fullSession: false },
    { name: "grid session", fullSession: true },
  ])("keeps a scrolled-up $name reader in place until they send", ({ fullSession }) => {
    const entry = conversationRegistry.acquire(childId);
    entry.setState({
      sessionStatus: "running",
      activeResponse: { responseId: "turn_reply", state: "streaming", error: null },
      blocks: earlierAnswer,
    });
    const scrollIntoView = vi.spyOn(Element.prototype, "scrollIntoView");
    renderPane(<SideChatPane childId={childId} fullSession={fullSession} />);
    scrollReaderUp();
    scrollIntoView.mockClear();

    act(() =>
      entry.setState({
        sessionStatus: "idle",
        activeResponse: { responseId: "turn_reply", state: "completed", error: null },
      }),
    );
    expect(scrollIntoView).not.toHaveBeenCalled();

    const input = screen.getByTestId("side-chat-input");
    fireEvent.change(input, { target: { value: "One more question" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(send).toHaveBeenCalledOnce();
    expect(scrollIntoView).toHaveBeenCalledWith({ block: "end" });

    scrollIntoView.mockClear();
    act(() =>
      entry.setState({
        activeResponse: { responseId: "turn_follow_up", state: "completed", error: null },
      }),
    );
    expect(scrollIntoView).toHaveBeenCalledWith({ block: "end" });
  });

  it("follows list growth until the reader opens a trace", () => {
    // A reply's last markdown update can land after the render that changed the turn.
    const observers: { callback: () => void; targets: Element[]; disconnect: () => void }[] = [];
    vi.stubGlobal(
      "ResizeObserver",
      class {
        callback: () => void;
        targets: Element[] = [];
        disconnect = vi.fn();
        constructor(callback: () => void) {
          this.callback = callback;
          observers.push(this);
        }
        observe(target: Element) {
          this.targets.push(target);
        }
        unobserve() {}
      },
    );
    try {
      const conversation = conversationRegistry.acquire(childId);
      conversation.setState({ sessionStatus: "idle" });
      const scrollIntoView = vi.spyOn(Element.prototype, "scrollIntoView");
      const { unmount } = renderPane(<SideChatPane childId={childId} />);
      // An empty side chat has no list; the observer attaches when the first reply mounts it.
      expect(
        screen.getByText("Ask a question here without affecting the main conversation."),
      ).toBeInTheDocument();
      const tools = itemsToBlocks([
        {
          id: "cmd",
          response_id: "turn_earlier",
          type: "function_call",
          name: "Bash",
          arguments: "{}",
          call_id: "cmd",
          status: "completed",
        },
        {
          id: "out",
          response_id: "turn_earlier",
          type: "function_call_output",
          call_id: "cmd",
          output: "ok",
          status: "completed",
        },
      ]);
      act(() => conversation.setState({ blocks: [...tools, ...earlierAnswer] }));
      const answer = screen.getByText("Earlier side-chat answer");
      const list = observers.find((observer) => observer.targets.some((t) => t.contains(answer)))!;

      scrollIntoView.mockClear();
      act(() => list.callback());
      expect(scrollIntoView).toHaveBeenCalledWith({ block: "end" });

      scrollIntoView.mockClear();
      fireEvent.click(screen.getByRole("button", { name: /^Worked\b/, expanded: false }));
      act(() => list.callback());
      expect(scrollIntoView).not.toHaveBeenCalled();

      unmount();
      expect(list.disconnect).toHaveBeenCalled();
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it.each([
    {
      action: "queues a follow-up",
      draft: "Also check the tests",
      dispatched: () => useChatStore.getState().queuedMessages.length === 1,
    },
    {
      action: "runs a skill",
      draft: "/review 123",
      dispatched: () => sendSlashCommand.mock.calls.length === 1,
    },
  ])("follows the tail again when a scrolled-up reader $action", ({ draft, dispatched }) => {
    writeAlwaysSteer(false);
    conversationRegistry
      .acquire(childId)
      .setState({ sessionHarness: "claude-sdk", blocks: earlierAnswer });
    skillsFixture.current = {
      skills: [{ name: "review", description: "Review code" }],
      skillsStatus: "ready",
    };
    const scrollIntoView = vi.spyOn(Element.prototype, "scrollIntoView");
    renderPane(<SideChatPane childId={childId} />);
    scrollReaderUp();
    scrollIntoView.mockClear();

    fireEvent.change(screen.getByTestId("side-chat-input"), { target: { value: draft } });
    fireEvent.click(screen.getByRole("button", { name: "Send side question" }));
    expect(dispatched()).toBe(true);
    expect(send).not.toHaveBeenCalled();
    expect(scrollIntoView).toHaveBeenCalledWith({ block: "end" });
  });
});

describe("side-chat composer auto-grow", () => {
  it("shows the full reply after a seeded pending quote", () => {
    useChatStore.setState({ sideChatDrafts: { "pending:quoted": "Quoted passage" } });
    renderPane(<SideChatPane childId="pending:quoted" />);
    const input = screen.getByTestId("side-chat-input");
    input.style.lineHeight = "20px";
    input.style.padding = "0px";
    Object.defineProperty(input, "scrollHeight", { value: 500 });
    fireEvent.change(input, { target: { value: "Long answer\n".repeat(25) } });
    expect(input).toHaveStyle({ height: "500px" });
  });

  it("applies auto-grow to the text input so it grows with its content", () => {
    renderPane(<SideChatPane childId={childId} />);
    const input = screen.getByTestId("side-chat-input") as HTMLTextAreaElement;
    // useAutoGrowTextarea sets style.height="auto" during its initial measure
    // when scrollHeight is 0 (jsdom has no layout). A textarea that doesn't
    // have auto-grow wired up keeps style.height="" (the browser default).
    expect(input.style.height).toBe("auto");
  });
});

describe("side-chat slash commands", () => {
  const review = { name: "review", description: "Review code" };

  function typeSlash(value: string) {
    const input = screen.getByTestId("side-chat-input");
    fireEvent.focus(input);
    fireEvent.change(input, { target: { value } });
    return input as HTMLTextAreaElement;
  }

  it("keeps the first line of a long draft in view when Tab completes a skill", async () => {
    conversationRegistry.acquire(childId).setState({ sessionHarness: "claude-sdk" });
    skillsFixture.current = { skills: [review], skillsStatus: "ready" };
    renderPane(<SideChatPane childId={childId} />);
    const rest = "\nmore context".repeat(20);
    const input = typeSlash(`/rev${rest}`);
    await userEvent.click(input);
    fireEvent.select(input, { target: { selectionStart: 4, selectionEnd: 4 } });
    // jsdom has no layout. Give the draft a scrollable ten-row viewport.
    input.style.lineHeight = "20px";
    input.style.padding = "0px";
    Object.defineProperties(input, {
      scrollHeight: { value: 420 },
      clientHeight: { value: 200 },
    });
    fireEvent.keyDown(input, { key: "Tab" });
    expect(input).toHaveValue(`/review${rest}`);
    expect(input.selectionStart).toBe(7);
    expect(input.scrollTop).toBe(0);
  });

  it("offers the child's skills when typing / in a live side chat", () => {
    conversationRegistry.acquire(childId).setState({ sessionHarness: "claude-sdk" });
    skillsFixture.current = { skills: [review], skillsStatus: "ready" };
    renderPane(<SideChatPane childId={childId} />);
    const input = typeSlash("/");
    const row = screen.getByTestId("slash-menu-item-review");
    expect(row).toBeVisible();
    // The menu lists the local /help built-in alongside the session's skills.
    expect(screen.getByTestId("slash-menu-item-help")).toBeVisible();
    // Choosing a row completes the command into the draft instead of sending.
    fireEvent.click(row);
    expect(input.value.startsWith("/review")).toBe(true);
    expect(send).not.toHaveBeenCalled();
    expect(sendSlashCommand).not.toHaveBeenCalled();
  });

  it.each(["idle", "running"] as const)(
    "routes a known skill through the slash_command path on an in-process harness (%s)",
    (sessionStatus) => {
      conversationRegistry
        .acquire(childId)
        .setState({ sessionHarness: "claude-sdk", sessionStatus });
      skillsFixture.current = { skills: [review], skillsStatus: "ready" };
      renderPane(<SideChatPane childId={childId} />);
      typeSlash("/review 123");
      fireEvent.click(screen.getByRole("button", { name: "Send side question" }));
      expect(sendSlashCommand).toHaveBeenCalledExactlyOnceWith("review", "123", "agent_side", {
        pinnedConversationId: childId,
      });
      expect(send).not.toHaveBeenCalled();
      expect(useChatStore.getState().sideChatComposers[childId]).toBeUndefined();
    },
  );

  it("prefers a multi-word skill over a built-in matching only its first word", () => {
    conversationRegistry
      .acquire(childId)
      .setState({ sessionHarness: "claude-sdk", sessionStatus: "idle" });
    const helpDesk = { name: "help desk", description: "Open a help-desk ticket" };
    skillsFixture.current = { skills: [helpDesk], skillsStatus: "ready" };
    renderPane(<SideChatPane childId={childId} />);
    typeSlash("/help desk summarize");
    fireEvent.click(screen.getByRole("button", { name: "Send side question" }));
    // "/help desk" is a catalog skill whose first word collides with the /help
    // built-in; the multi-word skill wins and dispatches instead of showing help.
    expect(sendSlashCommand).toHaveBeenCalledExactlyOnceWith(
      "help desk",
      "summarize",
      "agent_side",
      { pinnedConversationId: childId },
    );
    expect(send).not.toHaveBeenCalled();
    expect(screen.queryByText(/Show available slash commands/)).toBeNull();
  });

  it("shows the built-in /help, not a skill that collides with its exact name", () => {
    conversationRegistry
      .acquire(childId)
      .setState({ sessionHarness: "claude-sdk", sessionStatus: "idle" });
    // A catalog skill literally named "help" can never run — the built-in wins —
    // so the menu must advertise the built-in, not the skill's description.
    skillsFixture.current = {
      skills: [{ name: "help", description: "Run the help skill" }],
      skillsStatus: "ready",
    };
    renderPane(<SideChatPane childId={childId} />);
    typeSlash("/");
    expect(screen.getByTestId("slash-menu-item-help")).toHaveTextContent(
      "Show available slash commands",
    );
    expect(screen.queryByText(/Run the help skill/)).toBeNull();
    // Submitting /help runs the built-in locally; the skill is never dispatched.
    typeSlash("/help");
    fireEvent.click(screen.getByTestId("side-chat-send"));
    expect(screen.getByText(/Show available slash commands/)).toBeInTheDocument();
    expect(sendSlashCommand).not.toHaveBeenCalled();
    expect(send).not.toHaveBeenCalled();
  });

  it("treats a still-loading parent lookup as skill discovery in flight", () => {
    conversationRegistry
      .acquire(childId)
      .setState({ sessionHarness: "claude-sdk", sessionStatus: "idle" });
    // The child names its parent, but that snapshot is still loading, so the skill
    // target is unresolved. Reporting discovery as in-flight (not "unavailable")
    // is what later gates a quickly typed /skill from going out as plaintext.
    mockSession.labels = { "omnigent.side_chat.source_id": "conv_parent" };
    loadingSession.id = "conv_parent";
    skillsFixture.current = { skills: [], skillsStatus: "loading" };
    renderPane(<SideChatPane childId={childId} />);
    expect(skillsFixture.lastOptions?.starting).toBe(true);
    // Submitting a lone command while discovery is in flight holds it locally
    // instead of leaking "/review" to the agent as plaintext.
    typeSlash("/review");
    fireEvent.click(screen.getByTestId("side-chat-send"));
    expect(send).not.toHaveBeenCalled();
    expect(sendSlashCommand).not.toHaveBeenCalled();
  });

  it("sends a lone command with a quote even while skill discovery loads", () => {
    conversationRegistry
      .acquire(childId)
      .setState({ sessionHarness: "claude-sdk", sessionStatus: "idle" });
    useChatStore.setState({
      sideChatComposers: {
        [childId]: {
          text: "",
          files: [],
          quotes: [{ id: "selection", before: "", text: "a selection" }],
        },
      },
    });
    skillsFixture.current = { skills: [], skillsStatus: "loading" };
    renderPane(<SideChatPane childId={childId} selectionParentId="conv_main" />);
    typeSlash("/review");
    // A quote always routes as an ordinary message, so the discovery hold must
    // not swallow it: the command goes out with the quote instead of stalling.
    fireEvent.click(screen.getByTestId("side-chat-send"));
    expect(send).toHaveBeenCalledExactlyOnceWith(
      "> a selection\n\n/review",
      "agent_side",
      undefined,
      { pinnedConversationId: childId },
    );
    expect(sendSlashCommand).not.toHaveBeenCalled();
  });

  it.each([
    { label: "a typed skill", input: "/review 123", menuTestId: "slash-menu-item-review" },
    { label: "/help", input: "/help", menuTestId: "slash-menu-item-help" },
  ])("sends $label as plaintext on a native terminal harness", ({ input, menuTestId }) => {
    // beforeEach binds the child to codex-native: the vendor TUI reads the typed
    // text itself, so no menu opens and neither local path runs.
    conversationRegistry.acquire(childId).setState({ sessionStatus: "idle" });
    skillsFixture.current = { skills: [review], skillsStatus: "ready" };
    renderPane(<SideChatPane childId={childId} />);
    typeSlash(input);
    expect(screen.queryByTestId(menuTestId)).toBeNull();
    fireEvent.click(screen.getByTestId("side-chat-send"));
    expect(send).toHaveBeenCalledExactlyOnceWith(input, "agent_side", undefined, {
      pinnedConversationId: childId,
    });
    expect(sendSlashCommand).not.toHaveBeenCalled();
  });

  it("handles /help locally instead of forwarding it to the agent", () => {
    conversationRegistry
      .acquire(childId)
      .setState({ sessionHarness: "claude-sdk", sessionStatus: "idle" });
    skillsFixture.current = { skills: [review], skillsStatus: "ready" };
    renderPane(<SideChatPane childId={childId} />);
    typeSlash("/help");
    fireEvent.click(screen.getByTestId("side-chat-send"));
    expect(send).not.toHaveBeenCalled();
    expect(sendSlashCommand).not.toHaveBeenCalled();
    expect(screen.getByText(/Show available slash commands/)).toBeInTheDocument();
  });

  it("runs /help locally when its menu row is chosen, without sending", () => {
    conversationRegistry
      .acquire(childId)
      .setState({ sessionHarness: "claude-sdk", sessionStatus: "idle" });
    skillsFixture.current = { skills: [review], skillsStatus: "ready" };
    renderPane(<SideChatPane childId={childId} />);
    typeSlash("/help");
    fireEvent.click(screen.getByTestId("slash-menu-item-help"));
    // Choosing the built-in row runs it in place: the menu closes to the local
    // notice and neither send path is used.
    expect(screen.queryByTestId("slash-menu-item-help")).toBeNull();
    expect(screen.getByText(/Show available slash commands/)).toBeInTheDocument();
    expect(send).not.toHaveBeenCalled();
    expect(sendSlashCommand).not.toHaveBeenCalled();
  });

  it("fills the draft with a built-in on Tab instead of running it", () => {
    conversationRegistry.acquire(childId).setState({ sessionHarness: "claude-sdk" });
    skillsFixture.current = { skills: [review], skillsStatus: "ready" };
    renderPane(<SideChatPane childId={childId} />);
    const input = typeSlash("/help");
    expect(screen.getByTestId("slash-menu-item-help")).toBeVisible();
    fireEvent.keyDown(input, { key: "Tab" });
    // Running /help would clear the draft; Tab instead leaves the completed
    // command text so the user can edit it before sending.
    expect(input.value.startsWith("/help")).toBe(true);
    expect(send).not.toHaveBeenCalled();
    expect(sendSlashCommand).not.toHaveBeenCalled();
  });

  it("keeps the menu closed on a pending tab that has no session yet", () => {
    skillsFixture.current = { skills: [review], skillsStatus: "ready" };
    renderPane(
      <SideChatPane childId="pending:side" onStart={vi.fn().mockResolvedValue(undefined)} />,
    );
    typeSlash("/");
    expect(screen.queryByTestId("slash-menu-item-review")).toBeNull();
  });
});

it.each([false, true])(
  "recovers grid failures without changing ordinary side chats (grid: %s)",
  async (fullSession) => {
    const entry = conversationRegistry.acquire(childId);
    const file = new File(["notes"], "notes.txt", { type: "text/plain" });
    const replyDraft: StoredReplyDraft = {
      version: 1,
      quotes: [{ before: "Introduction", text: "Quoted" }],
      text: "Retry this",
    };
    const text = serializeReplyDraft(replyDraft);
    const failed = {
      conversationId: childId,
      text,
      replyDraft,
      files: [file],
      stableId: "retry-stable",
    };
    entry.setState({
      sessionStatus: "idle",
      abortController: new AbortController(),
      failedSendDraft: failed,
    });
    useChatStore.setState({ send: initialStoreState.send });
    renderPane(
      <StrictMode>
        <SideChatPane childId={childId} fullSession={fullSession} />
      </StrictMode>,
    );
    expect(screen.getByTestId("side-chat-input")).toHaveValue(fullSession ? text : "");
    expect(entry.getState().failedSendDraft).toBe(fullSession ? null : failed);
    if (!fullSession) return;
    expect(useChatStore.getState().sideChatComposers[childId].files).toEqual([file]);
    vi.spyOn(filesApi, "uploadFile").mockResolvedValue({
      id: "uploaded",
      filename: file.name,
      bytes: 5,
      created_at: 0,
    });
    const post = vi.spyOn(sessionsApi, "postEvent").mockResolvedValue({ queued: true });
    fireEvent.click(screen.getByTestId("side-chat-send"));
    await waitFor(() => expect(post).toHaveBeenCalledOnce());
    expect(post.mock.calls[0][1]).toMatchObject({ data: { stable_id: "retry-stable" } });
    expect(screen.getByTestId("side-chat-input")).toHaveValue("");
  },
);

it.each(["none", "text", "files", "quote", "rejected-file"] as const)(
  "retracts a delivered grid draft only while unchanged: %s",
  (edit) => {
    const entry = conversationRegistry.acquire(childId);
    const file = new File(["notes"], "notes.txt", { type: "text/plain" });
    entry.setState({
      failedSendDraft: {
        conversationId: childId,
        text: "> Quote\n\nRetry",
        files: edit === "rejected-file" ? [new File(["bad"], "bad.exe")] : [file],
        stableId: "stable",
      },
    });
    renderPane(<SideChatPane childId={childId} fullSession />);
    expect(screen.getByTestId("side-chat-input")).toHaveValue("> Quote\n\nRetry");
    act(() =>
      useChatStore.getState().updateSideChatComposer(childId, (current) => ({
        ...current,
        ...{
          none: {},
          text: { text: "Edited" },
          files: { files: [] },
          quote: { quotes: [{ id: "new", before: "", text: "New quote" }] },
          "rejected-file": {},
        }[edit],
      })),
    );
    act(() =>
      entry.setState({
        restoredSendDraft: { ...entry.getState().restoredSendDraft!, delivered: true },
      }),
    );
    expect(screen.getByTestId("side-chat-input")).toHaveValue(
      {
        none: "",
        text: "Edited",
        files: "> Quote\n\nRetry",
        quote: "> Quote\n\nRetry",
        "rejected-file": "",
      }[edit],
    );
    expect(entry.getState().restoredSendDraft).toBeNull();
  },
);

it.each([false, true])(
  "revalidates recovered files and preserves newer quoted drafts: %s",
  async (hasNewDraft) => {
    const entry = conversationRegistry.acquire(childId);
    entry.setState({ sessionStatus: "idle", abortController: new AbortController() });
    useChatStore.setState({ send: initialStoreState.send });
    renderPane(<SideChatPane childId={childId} fullSession />);
    if (hasNewDraft)
      act(() =>
        useChatStore.getState().updateSideChatComposer(childId, () => ({
          text: "",
          files: [],
          quotes: [{ id: "new", before: "", text: "New quote" }],
        })),
      );
    act(() =>
      entry.setState({
        failedSendDraft: {
          conversationId: childId,
          text: "Retry",
          files: [new File(["bad"], "bad.exe")],
          stableId: "stable",
        },
      }),
    );
    expect(screen.getByTestId("side-chat-input")).toHaveValue(hasNewDraft ? "" : "Retry");
    expect(useChatStore.getState().sideChatComposers[childId].files).toEqual([]);
    expect(entry.getState().pendingRetryStableId).toBeNull();
    if (hasNewDraft)
      expect(screen.getByTestId("composer-reply-quote")).toHaveTextContent("New quote");
    else {
      expect(toast.error).toHaveBeenCalledWith(expect.stringContaining("bad.exe"));
      const post = vi.spyOn(sessionsApi, "postEvent").mockResolvedValue({ queued: true });
      fireEvent.click(screen.getByTestId("side-chat-send"));
      await waitFor(() => expect(post).toHaveBeenCalledOnce());
      expect(post.mock.calls[0][1]).toMatchObject({ data: { stable_id: expect.any(String) } });
      expect(post.mock.calls[0][1]).not.toMatchObject({ data: { stable_id: "stable" } });
    }
  },
);

describe("side-chat sent command tint", () => {
  function seedSentCommand(text: string) {
    conversationRegistry.acquire(childId).setState({
      sessionHarness: "claude-sdk",
      sessionStatus: "idle",
      blocks: itemsToBlocks([
        {
          id: "sent_cmd",
          response_id: "turn",
          type: "message",
          role: "user",
          status: "completed",
          content: [{ type: "input_text", text }],
        },
      ]),
    });
    skillsFixture.current = {
      skills: [{ name: "team", description: "Run a team" }],
      skillsStatus: "ready",
    };
  }
  const tintedTeam = () => screen.queryByText("/team", { selector: ".text-brand-accent" });

  it("keeps a sent command tinted once the side chat turns read-only", () => {
    seedSentCommand("/team fix it");
    const view = renderPane(<SideChatPane childId={childId} />);
    expect(tintedTeam()).not.toBeNull();

    view.rerender(<SideChatPane childId={childId} readOnly />);
    expect(screen.queryByTestId("side-chat-input")).toBeNull();
    expect(tintedTeam()).not.toBeNull();
  });

  it("keeps an unsettled `!` send literal as a shell command once the side chat ends", () => {
    conversationRegistry.acquire(childId).setState({
      sessionHarness: "codex-native",
      sessionStatus: "idle",
      blocks: [],
      pendingUserMessages: [
        { tempId: "pend_shell", content: [{ type: "input_text", text: "!echo **hi**" }] },
      ],
    });
    renderPane(<SideChatPane childId={childId} readOnly />);
    expect(screen.getByText("!echo **hi**").tagName).toBe("CODE");
  });

  it("tints a sent command in a side chat that had already ended", () => {
    seedSentCommand("/team fix it");
    renderPane(<SideChatPane childId={childId} readOnly />);
    expect(screen.queryByTestId("side-chat-input")).toBeNull();
    expect(tintedTeam()).not.toBeNull();
  });
});

describe("side-chat composer highlight", () => {
  it("tints a known side-chat command but not an unknown one", () => {
    conversationRegistry.acquire(childId).setState({ sessionHarness: "claude-sdk" });
    skillsFixture.current = {
      skills: [{ name: "team", description: "Run a team" }],
      skillsStatus: "ready",
    };
    renderPane(<SideChatPane childId={childId} />);
    const input = screen.getByTestId("side-chat-input");

    fireEvent.change(input, { target: { value: "/team fix it" } });
    const overlay = screen.getByTestId("composer-highlight-overlay");
    expect(overlay).toHaveTextContent("/team fix it");
    expect(within(overlay).getByText("/team")).toHaveClass("text-brand-accent");

    fireEvent.change(input, { target: { value: "/typo fix it" } });
    expect(screen.queryByTestId("composer-highlight-overlay")).toBeNull();
  });

  it("marks a codex-native owner's `!` draft as a shell command and sends it unchanged", () => {
    conversationRegistry.acquire(childId).setState({ sessionStatus: "idle" });
    renderPane(<SideChatPane childId={childId} />);
    const input = screen.getByTestId("side-chat-input");
    fireEvent.change(input, { target: { value: "!git status" } });
    expect(input).toHaveAccessibleDescription("Shell command");
    fireEvent.keyDown(input, { key: "Enter" });
    expect(send.mock.calls[0]?.[0]).toBe("!git status");
  });

  it("classifies a `!` draft by the trimmed text it sends", () => {
    conversationRegistry.acquire(childId).setState({ sessionStatus: "idle" });
    renderPane(<SideChatPane childId={childId} />);
    const input = screen.getByTestId("side-chat-input");
    // JS trimming drops U+FEFF but Python's doesn't, so the raw draft alone reads as a command.
    fireEvent.change(input, { target: { value: "!\ufeff" } });
    expect(screen.queryByTestId("composer-shell-mode-indicator")).toBeNull();
    expect(input).not.toHaveAttribute("data-shell-command");
    fireEvent.keyDown(input, { key: "Enter" });
    expect(send).toHaveBeenCalledExactlyOnceWith("!", "agent_side", undefined, {
      pinnedConversationId: childId,
    });
  });

  it("refuses a `!` send that a reply quote holds, and keeps it", () => {
    conversationRegistry.acquire(childId).setState({ sessionStatus: "idle" });
    useChatStore.setState({
      sideChatComposers: {
        [childId]: {
          text: "",
          files: [],
          quotes: [{ id: "q", before: "!ls", text: "quoted line" }],
        },
      },
    });
    renderPane(<SideChatPane childId={childId} />);
    const input = screen.getByTestId("side-chat-input");
    expect(input).toHaveAttribute("data-shell-command", "true");
    expect(screen.getByTestId("composer-shell-mode-indicator")).toHaveTextContent(
      SHELL_QUOTE_REFUSAL,
    );

    fireEvent.click(screen.getByTestId("side-chat-send"));
    expect(send).not.toHaveBeenCalled();
    expect(screen.getByTestId("side-chat-command-notice")).toHaveTextContent(SHELL_QUOTE_REFUSAL);
    expect(screen.getByRole("textbox", { name: "Reply text before quote 1" })).toHaveValue("!ls");
  });

  it("waits for the session's permission level before offering shell mode", () => {
    conversationRegistry.acquire(childId).setState({ sessionStatus: "idle" });
    unfetchedSession.id = childId;
    const view = renderPane(<SideChatPane childId={childId} />);
    fireEvent.change(screen.getByTestId("side-chat-input"), { target: { value: "!git status" } });
    expect(screen.queryByTestId("composer-shell-mode-indicator")).toBeNull();

    unfetchedSession.id = null;
    view.rerender(<SideChatPane childId={childId} />);
    expect(screen.getByTestId("composer-shell-mode-indicator")).toBeVisible();
  });

  it("tells a codex-native non-owner their `!` send will be refused, and keeps it", () => {
    conversationRegistry.acquire(childId).setState({ sessionStatus: "idle" });
    mockSession.snapshot = { permissionLevel: 2 };
    renderPane(<SideChatPane childId={childId} />);
    const input = screen.getByTestId("side-chat-input");
    fireEvent.change(input, { target: { value: "!git status" } });
    expect(screen.getByTestId("composer-shell-mode-indicator")).toHaveTextContent(
      SHELL_OWNER_REFUSAL,
    );

    fireEvent.keyDown(input, { key: "Enter" });
    expect(send).not.toHaveBeenCalled();
    expect(screen.getByTestId("side-chat-command-notice")).toHaveTextContent(SHELL_OWNER_REFUSAL);
    expect(input).toHaveValue("!git status");
  });

  it("does not offer shell mode on a pending Codex tab, whose text seeds a `/side` fork", () => {
    renderPane(
      <SideChatPane childId="pending:side" onStart={vi.fn()} pendingHarness="codex-native" />,
    );
    fireEvent.change(screen.getByTestId("side-chat-input"), { target: { value: "!ls" } });
    expect(screen.queryByTestId("composer-shell-mode-indicator")).toBeNull();
    expect(screen.queryByTestId("composer-highlight-overlay")).toBeNull();
  });

  // Elsewhere the text becomes the child's first message, which runs as native input.
  it("offers shell mode on a pending Claude Code tab, and starts it as typed", () => {
    const onStart = vi.fn(async () => {});
    renderPane(
      <SideChatPane childId="pending:side" onStart={onStart} pendingHarness="claude-native" />,
    );
    const input = screen.getByTestId("side-chat-input");
    fireEvent.change(input, { target: { value: "!ls" } });
    expect(input).toHaveAttribute("data-shell-command", "true");
    expect(screen.getByTestId("composer-shell-mode-indicator")).toHaveTextContent("Shell command");
    fireEvent.keyDown(input, { key: "Enter" });
    expect(onStart).toHaveBeenCalledExactlyOnceWith("!ls");
  });

  it("refuses a pending Claude Code tab's quoted `!` start, and keeps it", () => {
    const onStart = vi.fn(async () => {});
    useChatStore.setState({
      sideChatComposers: {
        "pending:side": {
          text: "",
          files: [],
          quotes: [{ id: "q", before: "!ls", text: "quoted line" }],
        },
      },
    });
    renderPane(
      <SideChatPane childId="pending:side" onStart={onStart} pendingHarness="claude-native" />,
    );
    expect(screen.getByTestId("composer-shell-mode-indicator")).toHaveTextContent(
      SHELL_QUOTE_REFUSAL,
    );
    fireEvent.keyDown(screen.getByTestId("side-chat-input"), { key: "Enter" });
    expect(onStart).not.toHaveBeenCalled();
    expect(screen.getByTestId("side-chat-command-notice")).toHaveTextContent(SHELL_QUOTE_REFUSAL);
  });
});

describe("grid cell @-mention picker", () => {
  const readme = {
    path: "readme.md",
    name: "readme.md",
    type: "file",
    bytes: 10,
    modified_at: null,
  };
  const src = { path: "src", name: "src", type: "directory", bytes: null, modified_at: null };
  const fixSession = {
    id: "sess_fix",
    title: "Fix CI",
    provisional: false,
    archived: false,
    parent_session_id: null,
  };
  const readmeTag = { path: "readme.md", isDir: false, token: "@readme.md" };

  beforeEach(() => {
    conversationRegistry.acquire(childId).setState({ sessionStatus: "idle" });
    mentionListing.rootEntries = [src, readme];
    mentionListing.rootLoading = false;
    mentionListing.searchHits = [fixSession];
    mentionListing.declaredHarnesses = new Set(["claude-sdk"]);
    mentionListing.workspaceQueries = [];
    mentionListing.environmentQueries = [];
    mentionListing.environmentLoading = false;
    mentionListing.directoryQueries = [];
    mentionListing.searchQueries = [];
    mentionListing.childOwners = [];
    mentionListing.searchEnabled = [];
    mentionListing.catalogEnabled = [];
  });
  afterEach(() => clearSessionDrafts());

  /** A grid cell over its session draft, kept in step by the bridge the grid mounts. */
  function mountCell(gridComposer: { cyclePermissionMode?: () => boolean } = {}) {
    renderHook(() => useSharedSessionDraft(childId));
    return renderPane(<SideChatPane childId={childId} fullSession gridComposer={gridComposer} />);
  }
  const input = () => screen.getByTestId("side-chat-input") as HTMLTextAreaElement;
  /** Focus the composer and type `value` with the caret at its end. */
  function typeText(value: string) {
    fireEvent.focus(input());
    fireEvent.change(input(), { target: { value, selectionStart: value.length } });
  }

  it("opens on @ with the cell's files, and searches its sessions as the query grows", async () => {
    mountCell();
    typeText("@");

    expect(screen.getByTestId("file-mention-menu")).toBeInTheDocument();
    expect(screen.getByTitle("Open src")).toBeInTheDocument();
    expect(screen.getByTitle("Attach readme.md")).toBeInTheDocument();
    expect(mentionListing.workspaceQueries).toContainEqual({ owner: childId, enabled: true });

    typeText("@Fix");
    // The session search waits out the mention debounce before its rows show.
    await waitFor(() => expect(screen.getByTitle("Tag session Fix CI")).toBeInTheDocument());
  });

  it("inserts a picked file's token, keeps the tag in the session draft, and sends its marker", () => {
    mountCell();
    typeText("@read");
    fireEvent.click(screen.getByTitle("Attach readme.md"));

    expect(input()).toHaveValue("@readme.md ");
    expect(getSessionDraft(childId)?.mentions).toEqual({ files: [readmeTag], sessions: [] });

    fireEvent.click(screen.getByTestId("side-chat-send"));
    expect(send).toHaveBeenCalledExactlyOnceWith(
      "[Attached file: readme.md]",
      "agent_side",
      undefined,
      { pinnedConversationId: childId },
    );
  });

  it("inserts a picked session's token and sends its marker with the tool hint", async () => {
    mountCell();
    typeText("@Fix");
    fireEvent.click(await screen.findByTitle("Tag session Fix CI"));

    expect(input()).toHaveValue("@Fix CI ");
    expect(getSessionDraft(childId)?.mentions).toEqual({
      files: [],
      sessions: [{ id: "sess_fix", title: "Fix CI", isSubagent: false, token: "@Fix CI" }],
    });

    fireEvent.click(screen.getByTestId("side-chat-send"));
    expect(send).toHaveBeenCalledExactlyOnceWith(
      `[Session: "Fix CI" id=sess_fix subagent=no]\n\n${SESSION_MENTION_HINT}`,
      "agent_side",
      undefined,
      { pinnedConversationId: childId },
    );
  });

  it("Enter picks the highlighted row and does not send", () => {
    mountCell();
    typeText("@read");
    fireEvent.keyDown(input(), { key: "Enter" });

    expect(input()).toHaveValue("@readme.md ");
    expect(send).not.toHaveBeenCalled();
  });

  it("Enter does not send while the file listing is still loading", () => {
    mentionListing.rootEntries = [];
    mentionListing.rootLoading = true;
    mountCell();
    typeText("@");
    expect(screen.getByText("Loading…")).toBeInTheDocument();
    fireEvent.keyDown(input(), { key: "Enter" });

    expect(input()).toHaveValue("@");
    expect(send).not.toHaveBeenCalled();
  });

  it.each([
    ["open", false],
    ["loading", true],
  ])(
    "Mod+Enter with the picker %s neither sends the draft nor steers the queue",
    (_state, loading) => {
      writeAlwaysSteer(false);
      conversationRegistry.acquire(childId).setState({ sessionStatus: "running" });
      mountCell();
      typeText("queued first");
      fireEvent.keyDown(input(), { key: "Enter" });
      expect(useChatStore.getState().queuedMessages).toEqual([
        expect.objectContaining({ text: "queued first", conversationId: childId }),
      ]);

      mentionListing.rootLoading = loading;
      typeText("@");
      expect(screen.getByTestId("file-mention-menu")).toBeInTheDocument();
      fireEvent.keyDown(input(), { key: "Enter", ctrlKey: true });

      expect(input()).toHaveValue("@");
      expect(send).not.toHaveBeenCalled();
      expect(useChatStore.getState().queuedMessages).toHaveLength(1);
    },
  );

  it("Enter does not send while the workspace environment is still resolving, then submits once it settles", () => {
    mentionListing.environmentLoading = true;
    const view = mountCell();
    typeText("@nomatch");
    expect(screen.getByText("Loading…")).toBeInTheDocument();
    fireEvent.keyDown(input(), { key: "Enter" });

    expect(input()).toHaveValue("@nomatch");
    expect(send).not.toHaveBeenCalled();

    mentionListing.environmentLoading = false;
    view.rerender(<SideChatPane childId={childId} fullSession gridComposer={{}} />);
    fireEvent.keyDown(input(), { key: "Enter" });
    expect(send).toHaveBeenCalledExactlyOnceWith("@nomatch", "agent_side", undefined, {
      pinnedConversationId: childId,
    });
  });

  it("keeps a tag the session draft holds when the cell mounts under its bridge", () => {
    setSessionDraft(childId, {
      text: "@readme.md ",
      files: [],
      mentions: { files: [readmeTag], sessions: [] },
    });
    // As the grid does, the bridge sits in the parent, so the composer is still empty on its first render.
    function Cell() {
      useSharedSessionDraft(childId);
      return <SideChatPane childId={childId} fullSession gridComposer={{}} />;
    }
    renderPane(<Cell />);

    expect(input()).toHaveValue("@readme.md ");
    expect(getSessionDraft(childId)?.mentions).toEqual({ files: [readmeTag], sessions: [] });
  });

  it("closes the picker when the shared draft is replaced under it", () => {
    mountCell();
    typeText("@read");
    expect(screen.getByTestId("file-mention-menu")).toBeInTheDocument();

    act(() => setSessionDraft(childId, { text: "hello", files: [] }));

    expect(input()).toHaveValue("hello");
    expect(screen.queryByTestId("file-mention-menu")).toBeNull();
    fireEvent.keyDown(input(), { key: "Enter" });
    expect(send).toHaveBeenCalledExactlyOnceWith("hello", "agent_side", undefined, {
      pinnedConversationId: childId,
    });
  });

  it("deleting a tag's token by hand releases its tag, so the same text typed later stays plain", () => {
    mountCell();
    typeText("@read");
    fireEvent.click(screen.getByTitle("Attach readme.md"));
    // Keep other text, so the draft survives and only the tag's release can clear it.
    typeText("note ");
    expect(getSessionDraft(childId)?.mentions).toBeUndefined();

    typeText("note @readme.md");
    fireEvent.click(screen.getByTestId("side-chat-send"));
    expect(send).toHaveBeenCalledExactlyOnceWith("note @readme.md", "agent_side", undefined, {
      pinnedConversationId: childId,
    });
  });

  it("Backspace at a tag's token removes the token and its tag", () => {
    mountCell();
    typeText("@read");
    fireEvent.click(screen.getByTitle("Attach readme.md"));
    input().setSelectionRange(10, 10);
    fireEvent.keyDown(input(), { key: "Backspace" });

    // The token and its tag go; the space after the token stays.
    expect(input()).toHaveValue(" ");
    expect(getSessionDraft(childId)?.mentions).toBeUndefined();
  });

  it("Shift+Tab with the picker open steps the permission mode and keeps the token", () => {
    const cyclePermissionMode = vi.fn(() => true);
    mountCell({ cyclePermissionMode });
    typeText("@read");

    expect(fireEvent.keyDown(input(), { key: "Tab", shiftKey: true })).toBe(false);
    expect(cyclePermissionMode).toHaveBeenCalledOnce();
    expect(input()).toHaveValue("@read");
    expect(screen.getByTestId("file-mention-menu")).toBeInTheDocument();
  });

  it("a quote card's text opens no picker, and moving focus there closes the main text's", () => {
    const replyDraft: StoredReplyDraft = {
      version: 1,
      quotes: [{ before: "Intro", text: "Quoted line" }],
      text: "",
    };
    setSessionDraft(childId, { text: serializeReplyDraft(replyDraft), files: [], replyDraft });
    useChatStore.setState({
      sideChatComposers: {
        [gridCellComposerKey(childId)]: {
          text: "",
          files: [],
          quotes: [{ id: "q", before: "Intro", text: "Quoted line" }],
        },
      },
    });
    mountCell();
    const preamble = screen.getByLabelText("Reply text before quote 1");

    typeText("@");
    expect(screen.getByTestId("file-mention-menu")).toBeInTheDocument();
    fireEvent.blur(input());
    fireEvent.focus(preamble);
    expect(screen.queryByTestId("file-mention-menu")).toBeNull();

    fireEvent.change(preamble, { target: { value: "Intro @read", selectionStart: 11 } });
    expect(screen.queryByTestId("file-mention-menu")).toBeNull();
    fireEvent.keyDown(preamble, { key: "Tab" });
    expect(preamble).toHaveValue("Intro @read");
    expect(getSessionDraft(childId)?.mentions?.files ?? []).toEqual([]);
  });

  it("a command typed before an @ leaves the arrow and Enter keys to the picker", () => {
    conversationRegistry.acquire(childId).setState({ sessionHarness: "claude-sdk" });
    skillsFixture.current = {
      skills: [{ name: "review", description: "Review" }],
      skillsStatus: "ready",
    };
    mountCell();
    typeText("/review @");

    expect(screen.queryByTestId("slash-command-menu")).toBeNull();
    expect(screen.getByTestId("file-mention-menu")).toBeInTheDocument();
    fireEvent.keyDown(input(), { key: "ArrowDown" });
    expect(screen.getByTestId("file-mention-item-1")).toHaveAttribute("data-active", "true");
    fireEvent.keyDown(input(), { key: "Enter" });

    expect(input()).toHaveValue("/review @readme.md ");
    expect(send).not.toHaveBeenCalled();
    expect(sendSlashCommand).not.toHaveBeenCalled();
  });

  it("Tab still completes a slash command in a grid cell", () => {
    conversationRegistry.acquire(childId).setState({ sessionHarness: "claude-sdk" });
    skillsFixture.current = {
      skills: [{ name: "review", description: "Review" }],
      skillsStatus: "ready",
    };
    mountCell();
    typeText("/rev");
    expect(screen.getByTestId("slash-command-menu")).toBeInTheDocument();
    expect(screen.queryByTestId("file-mention-menu")).toBeNull();
    fireEvent.keyDown(input(), { key: "Tab" });

    expect(input()).toHaveValue("/review ");
    expect(send).not.toHaveBeenCalled();
  });

  it.each([false, true])(
    "side chats (full session: %s) never open the picker, query its listings, or send an @ as a tag",
    (fullSession) => {
      renderPane(<SideChatPane childId={childId} fullSession={fullSession} />);
      typeText("@read");

      expect(screen.queryByTestId("file-mention-menu")).toBeNull();
      fireEvent.keyDown(input(), { key: "Enter" });
      expect(send).toHaveBeenCalledExactlyOnceWith("@read", "agent_side", undefined, {
        pinnedConversationId: childId,
      });
      expect(mentionListing.workspaceQueries.length).toBeGreaterThan(0);
      expect(
        mentionListing.workspaceQueries.every(
          (query) => query.owner === undefined && query.enabled === false,
        ),
      ).toBe(true);
      expect(mentionListing.environmentQueries.length).toBeGreaterThan(0);
      expect(
        mentionListing.environmentQueries.every(
          (query) => query.owner === undefined && query.enabled === false,
        ),
      ).toBe(true);
      expect(mentionListing.directoryQueries.length).toBeGreaterThan(0);
      expect(
        mentionListing.directoryQueries.every(
          (query) => query.owner === undefined && query.dirPath === null,
        ),
      ).toBe(true);
      expect(mentionListing.searchQueries.length).toBeGreaterThan(0);
      expect(
        mentionListing.searchQueries.every(
          (query) => query.owner === undefined && query.query === "",
        ),
      ).toBe(true);
      expect(mentionListing.childOwners).not.toContain(childId);
      expect(mentionListing.searchEnabled).not.toContain(true);
      expect(mentionListing.catalogEnabled).not.toContain(true);
    },
  );

  it("a harness without file mentions offers sessions only, with its workspace listing disabled", async () => {
    mentionListing.declaredHarnesses = new Set();
    conversationRegistry.acquire(childId).setState({ sessionHarness: "plain-sdk" });
    mountCell();
    typeText("@Fix");

    fireEvent.click(await screen.findByTitle("Tag session Fix CI"));
    expect(input()).toHaveValue("@Fix CI ");
    expect(screen.queryByTitle("Open src")).toBeNull();
    expect(screen.queryByTitle("Attach readme.md")).toBeNull();
    expect(mentionListing.workspaceQueries).toContainEqual({ owner: childId, enabled: false });
    expect(mentionListing.workspaceQueries.some((query) => query.enabled === true)).toBe(false);
  });
});

describe("side-chat composer engine", () => {
  const withFlag = (enabled: boolean) => (
    <CapabilitiesProvider
      info={{ ...FALLBACK_SERVER_INFO, features: { chat_composer_codemirror: enabled } }}
    >
      <SideChatPane childId={childId} />
    </CapabilitiesProvider>
  );
  beforeEach(() => resetCodeMirrorComposerLoadForTests(async () => CodeMirrorModule));
  afterEach(() => resetCodeMirrorComposerLoadForTests());

  it("writes in CodeMirror and sends a typed question when the flag is on", async () => {
    renderPane(withFlag(true));
    await waitFor(() =>
      expect(document.querySelector('[data-composer-engine="codemirror"]')).not.toBeNull(),
    );
    const editor = screen.getByTestId("side-chat-input");
    act(() => insertComposerText(composerTargetOf(editor)!, "Follow up"));
    fireEvent.keyDown(editor, { key: "Enter" });
    expect(send).toHaveBeenCalledExactlyOnceWith("Follow up", "agent_side", undefined, {
      pinnedConversationId: childId,
    });
  });

  const commandMarks = () =>
    Array.from(document.querySelectorAll('[data-testid="composer-command-token"]'), (mark) => [
      mark.textContent,
      mark.className,
    ]);
  async function typeInEditor(value: string) {
    await waitFor(() =>
      expect(document.querySelector('[data-composer-engine="codemirror"]')).not.toBeNull(),
    );
    const editor = screen.getByTestId("side-chat-input");
    act(() => insertComposerText(composerTargetOf(editor)!, value));
    return editor;
  }

  it("tints a known command in CodeMirror but not an unknown one", async () => {
    conversationRegistry.acquire(childId).setState({ sessionHarness: "claude-sdk" });
    skillsFixture.current = {
      skills: [{ name: "team", description: "Run a team" }],
      skillsStatus: "ready",
    };
    renderPane(withFlag(true));
    const editor = await typeInEditor("/team fix it");
    expect(commandMarks()).toEqual([["/team", COMMAND_TOKEN_CLASS]]);
    expect(editor).toHaveAttribute("data-slash-command", "true");

    act(() => insertComposerText(composerTargetOf(editor)!, "/typo fix it", 0, 12));
    expect(commandMarks()).toEqual([]);
  });

  it("tints a codex-native owner's `!` in CodeMirror and sends the shell command unchanged", async () => {
    conversationRegistry.acquire(childId).setState({ sessionStatus: "idle" });
    renderPane(withFlag(true));
    const editor = await typeInEditor("!git status");
    expect(commandMarks()).toEqual([["!", COMMAND_TOKEN_CLASS]]);
    expect(editor).toHaveAttribute("data-shell-command", "true");
    expect(editor).toHaveAccessibleDescription("Shell command");

    fireEvent.keyDown(editor, { key: "Enter" });
    expect(send).toHaveBeenCalledExactlyOnceWith("!git status", "agent_side", undefined, {
      pinnedConversationId: childId,
    });
  });

  it("keeps the textarea when the flag is off", () => {
    renderPane(withFlag(false));
    expect(screen.getByTestId("side-chat-input").tagName).toBe("TEXTAREA");
    expect(document.querySelector('[data-composer-engine="codemirror"]')).toBeNull();
    expect(codeMirrorComposerLoad().status).toBe("idle");
  });
});

describe("Send to main chat", () => {
  const answer = itemsToBlocks([
    {
      id: "answer",
      response_id: "turn_answer",
      type: "message",
      role: "assistant",
      status: "completed",
      content: [{ type: "output_text", text: "Option B keeps the migration reversible." }],
    },
  ]);

  function renderSideChat({ orchestration = true, answered = true, idle = true } = {}) {
    mockSession.labels = { "omnigent.side_chat": "1" };
    mockSession.snapshot = { sideChatParentId: "conv_main" };
    conversationRegistry.acquire(childId).setState({
      sessionStatus: idle ? "idle" : "running",
      blocks: answered ? answer : [],
    });
    return renderPane(
      <CapabilitiesProvider
        info={{ ...FALLBACK_SERVER_INFO, features: { session_orchestration: orchestration } }}
      >
        <SideChatPane childId={childId} />
      </CapabilitiesProvider>,
    );
  }

  it("asks the side chat's agent to send a summary to the main session through the composer path", () => {
    renderSideChat();
    fireEvent.click(screen.getByTestId("side-chat-send-to-main"));
    expect(send).toHaveBeenCalledExactlyOnceWith(
      "Please write a short summary of this side chat and send it to the main chat " +
        "(session conv_main) with sys_session_message.",
      "agent_side",
      undefined,
      { pinnedConversationId: childId },
    );
  });

  it.each([
    ["session orchestration is off", { orchestration: false }],
    ["the side chat has no answer yet", { answered: false }],
    ["the side chat is mid-turn", { idle: false }],
  ])("is hidden when %s", (_name, options) => {
    renderSideChat(options);
    expect(screen.queryByTestId("side-chat-send-to-main")).toBeNull();
  });

  it("is not offered on a full-session tab", () => {
    renderSideChat();
    cleanup();
    renderPane(
      <CapabilitiesProvider
        info={{ ...FALLBACK_SERVER_INFO, features: { session_orchestration: true } }}
      >
        <SideChatPane childId={childId} fullSession />
      </CapabilitiesProvider>,
    );
    expect(screen.queryByTestId("side-chat-send-to-main")).toBeNull();
  });
});

it.each([
  ["nothing", ""],
  ["a space", " "],
])(
  "keeps a failed send from a project Home's Reply composer when another Reply arrives meanwhile, after %s typed",
  async (_typed, typedBefore) => {
    onTestFinished(resetSpaceComposerQuotes);
    const entry = conversationRegistry.acquire(childId);
    entry.setState({ sessionStatus: "idle", abortController: new AbortController() });
    useChatStore.setState({ send: initialStoreState.send });
    let rejectPost: (error: Error) => void = () => {};
    vi.spyOn(sessionsApi, "postEvent").mockImplementation(
      () =>
        new Promise((_resolve, reject) => {
          rejectPost = reject;
        }),
    );
    renderPane(
      <FactoryHomeSpaceComposer sessionId={childId} onSent={vi.fn()} onSubmission={vi.fn()} />,
    );
    const input = screen.getByTestId("side-chat-input");
    fireEvent.change(input, { target: { value: "Ship it" } });
    fireEvent.click(screen.getByTestId("side-chat-send"));
    await waitFor(() => expect(sessionsApi.postEvent).toHaveBeenCalledOnce());
    expect(input).toHaveValue("");

    // A second Reply quotes the space while the first message is still going out.
    if (typedBefore) fireEvent.change(input, { target: { value: typedBefore } });
    act(() => queueSpaceComposerQuote(childId, "reply", "Churn fell", "session_panel"));
    expect(screen.getByTestId("composer-reply-quote")).toHaveTextContent("Churn fell");

    await act(async () => rejectPost(new Error("Network down")));
    // The failed text is back, with the newer quote after it.
    await waitFor(() =>
      expect(screen.getByRole("textbox", { name: "Reply text before quote 1" })).toHaveValue(
        typedBefore ? `Ship it\n\n${typedBefore}` : "Ship it",
      ),
    );
    expect(screen.getByTestId("composer-reply-quote")).toHaveTextContent("Churn fell");
    expect(entry.getState().failedSendDraft).toBeNull();
    expect(entry.getState().restoredSendDraft).toMatchObject({ text: "Ship it" });

    // The viewer adds a question after the quote; then the first message proves delivered.
    fireEvent.change(screen.getByTestId("side-chat-input"), { target: { value: "Why?" } });
    act(() =>
      entry.setState({
        restoredSendDraft: { ...entry.getState().restoredSendDraft!, delivered: true },
      }),
    );
    // Its text leaves the draft; the quote, the question and what was typed before stay.
    const draft = useChatStore.getState().sideChatComposers[childId];
    expect(draft.quotes?.map((quote) => quote.before)).toEqual([typedBefore]);
    expect(screen.getByTestId("composer-reply-quote")).toHaveTextContent("Churn fell");
    expect(screen.getByTestId("side-chat-input")).toHaveValue("Why?");

    const post = vi.mocked(sessionsApi.postEvent).mockReset().mockResolvedValue({ queued: true });
    fireEvent.click(screen.getByTestId("side-chat-send"));
    await waitFor(() => expect(post).toHaveBeenCalledOnce());
    const sent = JSON.stringify(post.mock.calls[0][1]);
    expect(sent).toContain("Churn fell");
    expect(sent).toContain("Why?");
    expect(sent).not.toContain("Ship it");
  },
);

it("reopens a project Home's Reply popover for its own failed upload, not the session panel's", async () => {
  onTestFinished(resetSpaceComposerDock);
  const entry = conversationRegistry.acquire(childId);
  entry.setState({ sessionStatus: "idle", abortController: new AbortController() });
  useChatStore.setState({ send: initialStoreState.send });
  vi.spyOn(filesApi, "uploadFile").mockRejectedValue(new Error("Upload failed"));
  vi.spyOn(sessionsApi, "postEvent").mockResolvedValue({ queued: true });
  const area = createRef<HTMLDivElement>();
  renderPane(
    <MemoryRouter>
      <div ref={area}>
        <HostedSpaceComposerPopover
          spaceId="g1"
          areaRef={area}
          Composer={FactoryHomeSpaceComposer}
        />
      </div>
      <section aria-label="Session panel">
        <SideChatPane childId={childId} fullSession />
      </section>
    </MemoryRouter>,
  );
  const attach = (text: string) =>
    act(() =>
      useChatStore.getState().updateSideChatComposer(childId, (current) => ({
        ...current,
        text,
        files: [new File(["notes"], "notes.txt", { type: "text/plain" })],
      })),
    );
  const panel = within(screen.getByRole("region", { name: "Session panel" }));

  // Reply opens the popover, and the viewer closes it without sending.
  act(() => openSpaceComposerDock(childId, "g1", null));
  fireEvent.click(screen.getByRole("button", { name: "Close, keeping the draft" }));
  expect(screen.queryByTestId("space-composer-popover")).toBeNull();
  // A message sent from the session's own panel can't upload: that panel shows it, not Home.
  attach("From the panel");
  fireEvent.click(panel.getByTestId("side-chat-send"));
  await waitFor(() => expect(entry.getState().failedUploads).toHaveLength(1));
  expect(useSpaceComposerDock.getState().open).toBe(false);
  expect(screen.queryByTestId("space-composer-popover")).toBeNull();

  // One sent from the popover that can't upload opens it again.
  act(() => openSpaceComposerDock(childId, "g1", null));
  const popover = within(screen.getByTestId("space-composer-popover"));
  attach("From Home");
  fireEvent.click(popover.getByTestId("side-chat-send"));
  await waitFor(() => expect(entry.getState().failedUploads).toHaveLength(2));
  await waitFor(() => expect(screen.getByTestId("space-composer-popover")).toBeInTheDocument());
  expect(within(screen.getByTestId("space-composer-popover")).getByRole("alert")).toHaveTextContent(
    "Couldn’t send a message",
  );
});

// The board's side panel shows the Lead's open question above its composer.
describe("side-chat Factory question tray", () => {
  const asks = (question: string) =>
    `Next, scope.\n\n\`\`\`factory-question\nQuestion: ${question}\nSuggested answer: The billing service\n\`\`\``;
  const message = (id: string, role: "user" | "assistant", text: string) => ({
    id,
    response_id: id,
    type: "message" as const,
    role,
    status: "completed" as const,
    content: [{ type: role === "user" ? "input_text" : "output_text", text }],
  });
  const FIRST = message("r1", "assistant", asks("What should agents leave alone?"));
  // The Lead asks the same again in a newer reply, after the owner's *answer*.
  const askedAgain = (answer: string) =>
    itemsToBlocks([
      FIRST,
      message("u1", "user", answer),
      message("r2", "assistant", asks("What should agents leave alone?")),
    ] as Parameters<typeof itemsToBlocks>[0]);
  const tray = () => screen.queryByTestId("composer-factory-question-tray");
  const composerCard = () => document.querySelector("[data-composer-card]");

  function renderLead({
    factory = true,
    identity = "orchestrator",
    grid = false,
    fullSession = false,
  } = {}) {
    mockSession.labels = identity ? { "omnigent.project_identity_id": identity } : {};
    const entry = conversationRegistry.acquire(childId);
    entry.setState({
      sessionStatus: "idle",
      abortController: new AbortController(),
      blocks: itemsToBlocks([FIRST] as Parameters<typeof itemsToBlocks>[0]),
    });
    renderPane(
      <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, factory_available: factory }}>
        {grid ? (
          <SideChatPane childId={childId} fullSession gridComposer={{}} />
        ) : (
          <SideChatPane childId={childId} fullSession={fullSession} />
        )}
      </CapabilitiesProvider>,
    );
    return entry;
  }

  const input = () => screen.getByTestId("side-chat-input");
  const suggestionNote = () => screen.queryByTestId("composer-factory-suggestion-note");
  const useThis = () => screen.queryByTestId("factory-question-use-suggestion");
  const stubs = () => screen.queryAllByTestId("pinned-card-stub").map((stub) => stub.textContent);
  const QUESTION_STUB = "Question, shown above the message box";
  const sentTexts = (post: { mock: { calls: unknown[][] } }) =>
    post.mock.calls.map(
      (call) => (call[1] as { data: { content: { text: string }[] } }).data.content[0]?.text,
    );

  afterEach(() => resetFactoryQuestionAnswers());

  it("shows the question and outlines the composer until the owner sends the pre-filled answer", async () => {
    useChatStore.setState({ send: initialStoreState.send });
    const post = vi.spyOn(sessionsApi, "postEvent").mockResolvedValue({ queued: true });
    const entry = renderLead();
    expect(tray()).toHaveTextContent("The Lead asked a question: What should agents leave alone?");
    expect(composerCard()).toHaveClass("ring-brand-accent");
    expect(input()).toHaveValue("The billing service");
    expect(suggestionNote()).toBeVisible();
    expect(composerCard()).toHaveClass("[&_.composer-input-text]:text-foreground");
    expect(input()).toBeEnabled();
    expect(input()).not.toHaveAttribute("readonly");

    fireEvent.click(screen.getByTestId("side-chat-send"));
    await waitFor(() => expect(entry.getState().pendingUserMessages).toHaveLength(1));
    await waitFor(() => expect(post).toHaveBeenCalledOnce());
    expect(sentTexts(post)).toEqual(["The billing service"]);
    expect(tray()).toBeNull();
    expect(composerCard()).not.toHaveClass("ring-brand-accent");
    expect(input()).toHaveValue("");

    // Sending it wasn't a decline: the same question asked again is filled again.
    act(() =>
      entry.setState({ blocks: askedAgain("The billing service"), pendingUserMessages: [] }),
    );
    expect(input()).toHaveValue("The billing service");
    expect(suggestionNote()).toBeVisible();
  });

  it("drops the suggestion's mark once edited, and doesn't fill a cleared one again", () => {
    const entry = renderLead();
    fireEvent.change(input(), { target: { value: "The billing service and its jobs" } });
    expect(suggestionNote()).toBeNull();
    expect(composerCard()).not.toHaveClass(COMPOSER_SUGGESTION_TEXT_CLASS);
    expect(tray()).toBeVisible();

    fireEvent.change(input(), { target: { value: "" } });
    expect(input()).toHaveValue("");
    expect(suggestionNote()).toBeNull();

    // Clearing declines only that question: asked again in a newer reply, it's filled again.
    act(() => entry.setState({ blocks: askedAgain("Billing") }));
    expect(input()).toHaveValue("The billing service");
    expect(suggestionNote()).toBeVisible();
  });

  it("takes back an unedited suggestion when a newer reply moves on", () => {
    const entry = renderLead();
    expect(input()).toHaveValue("The billing service");
    const answered = [FIRST, message("u1", "user", "Billing"), message("r2", "assistant", "Done.")];
    act(() =>
      entry.setState({ blocks: itemsToBlocks(answered as Parameters<typeof itemsToBlocks>[0]) }),
    );
    expect(input()).toHaveValue("");
  });

  it("keeps its own pre-fill's mark when remounted, and still takes it back", () => {
    const entry = renderLead();
    expect(input()).toHaveValue("The billing service");
    cleanup();
    renderLead();
    expect(input()).toHaveValue("The billing service");
    expect(suggestionNote()).toBeVisible();
    const answered = [FIRST, message("u1", "user", "Billing"), message("r2", "assistant", "Done.")];
    act(() =>
      entry.setState({ blocks: itemsToBlocks(answered as Parameters<typeof itemsToBlocks>[0]) }),
    );
    expect(input()).toHaveValue("");
  });

  it("doesn't mark or take back the owner's own text that matches the suggestion", () => {
    useChatStore
      .getState()
      .updateSideChatComposer(childId, (current) => ({ ...current, text: "The billing service" }));
    const entry = renderLead();
    expect(input()).toHaveValue("The billing service");
    expect(suggestionNote()).toBeNull();
    const answered = [FIRST, message("u1", "user", "Billing"), message("r2", "assistant", "Done.")];
    act(() =>
      entry.setState({ blocks: itemsToBlocks(answered as Parameters<typeof itemsToBlocks>[0]) }),
    );
    expect(input()).toHaveValue("The billing service");
  });

  it("gives a failed custom answer back, not the suggestion, when the question reopens", async () => {
    useChatStore
      .getState()
      .updateSideChatComposer(childId, (current) => ({ ...current, text: "Only billing" }));
    useChatStore.setState({ send: initialStoreState.send });
    const post = vi
      .spyOn(sessionsApi, "postEvent")
      .mockRejectedValueOnce(new Error("Network down"));
    renderLead({ fullSession: true });
    fireEvent.click(screen.getByTestId("side-chat-send"));
    await waitFor(() => expect(post).toHaveBeenCalledOnce());
    await waitFor(() => expect(tray()).toBeVisible());
    expect(input()).toHaveValue("Only billing");
    expect(suggestionNote()).toBeNull();
    cleanup();
    renderLead({ fullSession: true });
    expect(input()).toHaveValue("Only billing");
    expect(suggestionNote()).toBeNull();
  });

  it("doesn't pre-fill a grid cell, whose composer is the session's draft", () => {
    renderHook(() => useSharedSessionDraft(childId));
    renderLead({ grid: true });
    expect(tray()).toHaveTextContent("The Lead asked a question: What should agents leave alone?");
    expect(useThis()).toBeVisible();
    expect(input()).toHaveValue("");
    expect(suggestionNote()).toBeNull();
    expect(stubs()).toEqual([QUESTION_STUB]);
    expect(tray()).toHaveTextContent("Suggested answer: The billing service");
    expect(getSessionDraft(childId)).toBeUndefined();

    // Remounted, the cell still restores no draft and fills nothing.
    cleanup();
    renderHook(() => useSharedSessionDraft(childId));
    renderLead({ grid: true });
    expect(input()).toHaveValue("");
    expect(getSessionDraft(childId)).toBeUndefined();
  });

  it("leaves a draft alone, and Use this sends exactly the suggestion beside it, again after a failure", async () => {
    useChatStore
      .getState()
      .updateSideChatComposer(childId, (current) => ({ ...current, text: "My own notes" }));
    useChatStore.setState({ send: initialStoreState.send });
    const post = vi
      .spyOn(sessionsApi, "postEvent")
      .mockRejectedValueOnce(new Error("Network down"))
      .mockResolvedValue({ queued: true });
    const entry = renderLead();
    expect(input()).toHaveValue("My own notes");
    expect(suggestionNote()).toBeNull();
    // The tray carries the card's suggestion, so the reply keeps only a stub.
    expect(stubs()).toEqual([QUESTION_STUB]);
    expect(screen.queryByTestId("factory-question-card")).toBeNull();
    expect(tray()).toContainElement(useThis());

    // A failed send reopens the question, so "Use this" can send it again.
    fireEvent.click(useThis()!);
    await waitFor(() => expect(post).toHaveBeenCalledOnce());
    await waitFor(() => expect(useThis()).toBeVisible());
    expect(input()).toHaveValue("My own notes");
    fireEvent.click(useThis()!);
    await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
    expect(sentTexts(post)).toEqual(["The billing service", "The billing service"]);
    expect(entry.getState().pendingUserMessages).toHaveLength(1);
    expect(input()).toHaveValue("My own notes");
    expect(useThis()).toBeNull();
    expect(tray()).toBeNull();
    // Answered, the question is back in its reply.
    expect(stubs()).toEqual([]);
    expect(screen.getByTestId("factory-question-card")).toBeVisible();
  });

  it("clears for a newer reply without a question, and shows a newer reply's question", () => {
    const entry = renderLead();
    const answered = [
      FIRST,
      message("u1", "user", "Billing"),
      message("r2", "assistant", "Drafting."),
    ];
    act(() =>
      entry.setState({ blocks: itemsToBlocks(answered as Parameters<typeof itemsToBlocks>[0]) }),
    );
    expect(tray()).toBeNull();
    const next = [
      ...answered,
      message("u2", "user", "Go on"),
      message("r3", "assistant", asks("Who reviews?")),
    ];
    act(() =>
      entry.setState({ blocks: itemsToBlocks(next as Parameters<typeof itemsToBlocks>[0]) }),
    );
    expect(tray()).toHaveTextContent("The Lead asked a question: Who reviews?");
    // Only the open question's card gives way to the tray; an older one stays.
    expect(screen.getAllByTestId("factory-question-card")).toHaveLength(1);
    expect(stubs()).toEqual([QUESTION_STUB]);

    // A newer reply with the very same text takes it from the older one.
    const repeated = [
      ...next,
      message("u3", "user", "Not sure"),
      message("r4", "assistant", asks("Who reviews?")),
    ];
    act(() =>
      entry.setState({ blocks: itemsToBlocks(repeated as Parameters<typeof itemsToBlocks>[0]) }),
    );
    const [, older] = screen.getAllByTestId("factory-question-card");
    expect(stubs()).toEqual([QUESTION_STUB]);
    expect(older!.compareDocumentPosition(screen.getByTestId("pinned-card-stub"))).toBe(
      Node.DOCUMENT_POSITION_FOLLOWING,
    );
  });

  it("offers Use this on neither card when a reply holds the same question twice", () => {
    const entry = renderLead();
    const twice = message("r2", "assistant", `${asks("Who reviews?")}\n\n${asks("Who reviews?")}`);
    const blocks = [FIRST, message("u1", "user", "Billing"), twice];
    act(() =>
      entry.setState({ blocks: itemsToBlocks(blocks as Parameters<typeof itemsToBlocks>[0]) }),
    );
    expect(tray()).toHaveTextContent("The Lead asked a question: Who reviews?");
    expect(input()).toHaveValue("The billing service");
    expect(screen.getAllByTestId("factory-question-card")).toHaveLength(3);
    expect(stubs()).toEqual([]);
    expect(useThis()).toBeNull();
  });

  it.each(["/compact", "!ls"])(
    "pre-fills a command-shaped suggestion (%s), with no Use this to send it",
    (suggestion) => {
      const entry = renderLead();
      const runs = `\`\`\`factory-question\nQuestion: What runs first?\nSuggested answer: ${suggestion}\n\`\`\``;
      const blocks = [FIRST, message("u1", "user", "Billing"), message("r2", "assistant", runs)];
      act(() =>
        entry.setState({ blocks: itemsToBlocks(blocks as Parameters<typeof itemsToBlocks>[0]) }),
      );
      expect(tray()).toHaveTextContent("The Lead asked a question: What runs first?");
      expect(input()).toHaveValue(suggestion);
      expect(screen.getAllByTestId("factory-question-card")).toHaveLength(1);
      expect(stubs()).toEqual([QUESTION_STUB]);
      expect(useThis()).toBeNull();
    },
  );

  it("shows no tray for a question only in the history a fork copied", () => {
    mockSession.labels = { "omnigent.project_identity_id": "orchestrator" };
    mockSession.snapshot = { sideChatParentId: "conv_main" };
    const copied = { ...FIRST, id: `${childId.slice(0, 12)}r1` };
    conversationRegistry.acquire(childId).setState({
      sessionHarness: "openai-agents",
      sessionStatus: "idle",
      loadingConversation: false,
      blocks: itemsToBlocks([copied] as Parameters<typeof itemsToBlocks>[0]),
    });
    renderPane(
      <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, factory_available: true }}>
        <SideChatPane childId={childId} />
      </CapabilitiesProvider>,
    );
    expect(tray()).toBeNull();
    expect(composerCard()).not.toHaveClass("ring-brand-accent");
  });

  it.each([
    ["Factory is off", { factory: false }],
    ["the session isn't a Factory role", { identity: "" }],
    ["the session is another role's", { identity: "a".repeat(32) }],
  ])("shows no tray when %s", (_case, options) => {
    renderLead(options);
    expect(tray()).toBeNull();
    expect(composerCard()).not.toHaveClass("ring-brand-accent");
  });
});

describe("the Factory cards a role's newest reply pins", () => {
  const project = "0123456789abcdef0123456789abcdef";
  const proposal = "a".repeat(32);

  it.each([
    ["pins its waiting mandate proposal at the end", "pinning"],
    ["pins nothing in a composer-only pane", "composer-only"],
    ["leaves the proposal in its reply while a newer message sends", "sending"],
  ] as const)("%s", async (_case, scenario) => {
    mockSession.labels = { "omnigent.project_identity_id": "orchestrator" };
    mockSession.snapshot = { projectId: project };
    queryClient.setQueryData(["projects"], [{ id: project, name: "Payments" }]);
    const requests: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const path = new URL(String(input), "http://localhost").pathname;
        requests.push(path);
        if (path === `/v1/projects/${project}/factory`)
          return Response.json({
            project_id: project,
            enabled: true,
            beta_available: true,
            mandate: "",
            stages: { stages: [{ id: "open", name: "Open" }] },
            permission_level: LEVEL_MANAGE,
          });
        if (path === `/v1/projects/${project}/factory/mandate-proposals`)
          return Response.json({
            items: [{ id: proposal, text: "## Goals", source_session_id: childId, updated_at: 1 }],
            next_cursor: null,
          });
        throw new Error(`Unexpected request: ${path}`);
      }),
    );
    onTestFinished(() => {
      vi.unstubAllGlobals();
    });
    conversationRegistry.acquire(childId).setState({
      sessionStatus: "idle",
      blocks: itemsToBlocks([
        {
          id: "ask",
          response_id: "turn",
          type: "message",
          role: "user",
          status: "completed",
          content: [{ type: "input_text", text: "Draft my mandate" }],
        },
        {
          id: "draft",
          response_id: "turn",
          type: "message",
          role: "assistant",
          status: "completed",
          content: [
            {
              type: "output_text",
              text: `Review it:\n\n\`\`\`factory-mandate-proposal\n{"id": "${proposal}"}\n\`\`\``,
            },
          ],
        },
      ]),
      pendingUserMessages:
        scenario === "sending"
          ? [{ tempId: "pend_next", content: [{ type: "input_text", text: "Now the team" }] }]
          : [],
    });
    renderPane(
      <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, factory_available: true }}>
        <MemoryRouter>
          <SideChatPane childId={childId} fullSession composerOnly={scenario === "composer-only"} />
        </MemoryRouter>
      </CapabilitiesProvider>,
    );
    if (scenario === "sending") {
      expect(await screen.findByText("· Waiting for review")).toBeInTheDocument();
      await waitFor(() => expect(queryClient.isFetching()).toBe(0));
      expect(screen.queryByTestId("pinned-factory-cards")).toBeNull();
      expect(screen.queryByTestId("pinned-card-stub")).toBeNull();
      return;
    }
    if (scenario === "composer-only") {
      await waitFor(() => expect(queryClient.isFetching()).toBe(0));
      expect(requests).not.toContain(`/v1/projects/${project}/factory/mandate-proposals`);
      expect(screen.queryByTestId("pinned-factory-cards")).toBeNull();
      return;
    }
    const tray = await screen.findByTestId("pinned-factory-cards");
    expect(await within(tray).findByText("· Waiting for review")).toBeInTheDocument();
    expect(screen.getByTestId("pinned-card-stub")).toHaveTextContent("Mandate proposal");
  });
});
