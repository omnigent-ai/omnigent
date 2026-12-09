import { conversationRegistry } from "@/store/conversationRegistry";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useSendCommentsToAgent } from "@/hooks/useComments";
import { CommentThreadDraftProvider } from "@/hooks/CommentThreadDraftContext";
import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { isMacPlatform } from "@/lib/hotkeys";
import type { Comment } from "@/hooks/useComments";
import type { CommentReply } from "@/hooks/useCommentReplies";
import type { ConversationState } from "@/store/chatStore";
import { CommentThread } from "./CommentThread";

const mocks = vi.hoisted(() => ({
  dispatch: vi.fn(),
  activeSession: "session",
  format: vi.fn(),
  add: vi.fn(),
  remove: vi.fn(),
  send: vi.fn(),
  pending: false,
  replies: [] as CommentReply[],
  sender: true,
  senderPending: false,
  query: vi.fn(),
  loadError: false,
  refetch: vi.fn(),
  deleting: null as string | null,
  cards: false,
  turn: { status: "idle", sessionStatus: "idle", activeResponse: null } as Pick<
    ConversationState,
    "status" | "sessionStatus" | "activeResponse"
  >,
}));
vi.mock("@/hooks/useCommentReplies", () => ({
  useCommentReplies: (...args: unknown[]) => {
    mocks.query(...args);
    return { data: mocks.replies, isError: mocks.loadError, refetch: mocks.refetch };
  },
  useAddCommentReply: () => ({ mutateAsync: mocks.add, isPending: mocks.pending }),
  useDeleteCommentReply: () => ({
    mutate: mocks.remove,
    isPending: mocks.deleting !== null,
    variables: mocks.deleting,
  }),
}));
vi.mock("@/hooks/CommentSenderContext", () => ({
  useOptionalCommentSender: () =>
    mocks.sender ? { mutateAsync: mocks.send, isPending: mocks.senderPending } : null,
}));
vi.mock("@/lib/CapabilitiesContext", () => ({
  useServerInfo: () => ({ comment_send_cards: mocks.cards }),
}));
vi.mock("@/lib/identity", () => ({
  getCurrentAuthorId: () => "viewer@example.com",
  authenticatedFetch: (...args: unknown[]) => mocks.format(...args),
}));
vi.mock("@/store/chatStore", () => ({
  useChatStore: {
    getState: () => ({ send: mocks.dispatch, conversationId: mocks.activeSession }),
  },
}));
const comment = {
  id: "comment",
  conversation_id: "session",
  reply_count: 4,
  last_reply: { author_kind: "agent", created_at: 0 },
} as Comment;
const now = new Date("2024-06-15T12:00:00Z");
function panel(props = {}) {
  act(() => conversationRegistry.acquire("session").setState(mocks.turn));
  return <CommentThread comment={comment} selected canEdit canAddress now={now} {...props} />;
}
function reply(id: string, author_kind: "user" | "agent", created_by: string | null): CommentReply {
  return {
    id,
    comment_id: "comment",
    conversation_id: "session",
    body: `Body ${id}`,
    author_kind,
    created_by,
    created_at: now.getTime() * 1000,
  };
}
beforeEach(() => {
  conversationRegistry.clear();
  mocks.cards = false;
  mocks.activeSession = "session";
  mocks.dispatch.mockReset().mockResolvedValue(undefined);
  mocks.turn = { status: "idle", sessionStatus: "idle", activeResponse: null };
  mocks.query.mockClear();
  mocks.loadError = false;
  mocks.refetch.mockReset();
  mocks.deleting = null;
  mocks.add.mockReset().mockResolvedValue({});
  mocks.send.mockReset().mockResolvedValue({});
  mocks.senderPending = false;
  mocks.remove.mockReset();
  mocks.pending = false;
  mocks.sender = true;
  mocks.replies = [
    reply("1", "user", null),
    reply("2", "user", "other@example.com"),
    reply("3", "user", "viewer@example.com"),
    reply("4", "agent", null),
  ];
});
afterEach(cleanup);
it("shows the latest three, expands earlier replies, and collapses to a summary", () => {
  const { rerender } = render(panel());
  expect(screen.queryByText("Body 1")).toBeNull();
  expect(screen.getByText("Body 4")).toBeTruthy();
  expect(screen.getAllByText(/Today/)).toHaveLength(3);
  fireEvent.click(screen.getByText("Show 1 earlier reply"));
  expect(screen.getByText("Body 1")).toBeTruthy();
  rerender(panel({ selected: false }));
  expect(screen.getByText("4 replies · last: Agent")).toBeTruthy();
  expect(screen.queryByRole("textbox")).toBeNull();
});
it("allows deleting only own user replies, including null authors", () => {
  render(panel());
  expect(screen.getAllByRole("button", { name: "Delete reply" })).toHaveLength(1);
  fireEvent.click(screen.getByText("Show 1 earlier reply"));
  const buttons = screen.getAllByRole("button", { name: "Delete reply" });
  expect(buttons).toHaveLength(2);
  fireEvent.click(buttons[0]!);
  expect(mocks.remove).toHaveBeenCalledWith("1", expect.anything());
});
it("keeps drafts on Cancel and Escape and saves Reply without sending", async () => {
  render(panel());
  const input = screen.getByRole("textbox");
  fireEvent.focus(input);
  fireEvent.change(input, { target: { value: "  Follow up  " } });
  fireEvent.click(screen.getByText("Cancel"));
  expect(input).toHaveValue("  Follow up  ");
  fireEvent.focus(input);
  fireEvent.keyDown(input, { key: "Escape" });
  expect(input).toHaveValue("  Follow up  ");
  fireEvent.focus(input);
  fireEvent.click(screen.getByRole("button", { name: "Reply" }));
  await waitFor(() => expect(mocks.add).toHaveBeenCalledWith("Follow up"));
  expect(mocks.send).not.toHaveBeenCalled();
});
it.each([false, true])(
  "saves before Ask agent sends only this comment (cards=%s)",
  async (cards) => {
    mocks.cards = cards;
    let resolveSave!: (value: object) => void;
    mocks.add.mockReturnValue(
      new Promise((resolve) => {
        resolveSave = resolve;
      }),
    );
    render(panel());
    const input = screen.getByRole("textbox");
    fireEvent.focus(input);
    fireEvent.change(input, { target: { value: "Explain this" } });
    fireEvent.click(screen.getByText("Ask agent"));
    expect(mocks.add).toHaveBeenCalledWith("Explain this");
    expect(mocks.send).not.toHaveBeenCalled();
    await act(async () => resolveSave({}));
    await waitFor(() =>
      expect(mocks.send).toHaveBeenCalledWith({
        comment_ids: ["comment"],
        delivery_error: "inline",
        ...(cards ? { mark_addressed: false } : {}),
      }),
    );
    expect(mocks.add.mock.invocationCallOrder[0]).toBeLessThan(
      mocks.send.mock.invocationCallOrder[0]!,
    );
  },
);
it("pins Ask agent to its source session after a delayed save and sender unmount", async () => {
  let resolveSave!: (value: object) => void;
  mocks.add.mockReturnValue(
    new Promise((resolve) => {
      resolveSave = resolve;
    }),
  );
  mocks.format.mockResolvedValue({
    ok: true,
    json: async () => ({ formatted_message: "Ask", sent_comment_ids: [comment.id] }),
  });
  let deliveredTo: string | undefined;
  mocks.dispatch.mockImplementation(async (_text, _agent, _files, options) => {
    deliveredTo = options.pinnedConversationId ?? mocks.activeSession;
  });
  const client = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
  const sender = renderHook(() => useSendCommentsToAgent("session", "agent"), {
    wrapper: ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    ),
  });
  mocks.send.mockImplementation(sender.result.current.mutateAsync);
  const view = render(panel());
  fireEvent.focus(screen.getByRole("textbox"));
  fireEvent.change(screen.getByRole("textbox"), { target: { value: "Explain this" } });
  fireEvent.click(screen.getByText("Ask agent"));
  expect(mocks.add).toHaveBeenCalledWith("Explain this");
  expect(mocks.dispatch).not.toHaveBeenCalled();

  view.unmount();
  sender.unmount();
  mocks.activeSession = "other-session";
  await act(async () => resolveSave({}));

  await waitFor(() => expect(deliveredTo).toBe("session"));
  expect(mocks.dispatch).toHaveBeenCalledWith(
    "Ask",
    "agent",
    undefined,
    expect.objectContaining({
      pinnedConversationId: "session",
    }),
  );
});

it("preserves failed drafts and never sends after failed POST", async () => {
  mocks.add.mockRejectedValue(new Error("Reply cap reached"));
  render(panel());
  const input = screen.getByRole("textbox");
  fireEvent.focus(input);
  fireEvent.change(input, { target: { value: "Keep me" } });
  fireEvent.click(screen.getByText("Ask agent"));
  expect(await screen.findByRole("alert")).toHaveTextContent("Reply cap reached");
  expect(input).toHaveValue("Keep me");
  expect(mocks.send).not.toHaveBeenCalled();
});
it("supports the submit shortcut and respects IME composition", async () => {
  render(panel());
  const input = screen.getByRole("textbox");
  fireEvent.focus(input);
  fireEvent.change(input, { target: { value: "Reply" } });
  fireEvent.compositionStart(input);
  fireEvent.keyDown(input, { key: "Enter", ctrlKey: true });
  expect(mocks.add).not.toHaveBeenCalled();
  fireEvent.compositionEnd(input);
  fireEvent.keyDown(input, {
    key: "Enter",
    ...(isMacPlatform() ? { metaKey: true } : { ctrlKey: true }),
  });
  await waitFor(() => expect(mocks.add).toHaveBeenCalledOnce());
});
it("hides composer and delete controls for read-only access", () => {
  render(panel({ canEdit: false }));
  expect(screen.queryByRole("textbox")).toBeNull();
  expect(screen.queryByRole("button", { name: "Delete reply" })).toBeNull();
});
it("hides Ask agent without an agent and disables empty or pending replies", () => {
  mocks.sender = false;
  const { rerender } = render(panel());
  const input = screen.getByRole("textbox");
  fireEvent.focus(input);
  expect(screen.queryByText("Ask agent")).toBeNull();
  expect(screen.getByRole("button", { name: "Reply" })).toBeDisabled();
  fireEvent.change(input, { target: { value: "Draft" } });
  mocks.pending = true;
  rerender(panel());
  expect(screen.getByRole("button", { name: "Reply" })).toBeDisabled();
});

it.each([
  { last_reply: { author_kind: "agent", created_at: 0 }, label: "4 replies · last: Agent" },
  { last_reply: { author_kind: "user", created_at: 0 }, label: "4 replies" },
  { last_reply: null, label: "4 replies" },
  { last_reply: undefined, label: "4 replies" },
  {
    last_reply: { author_kind: "agent", created_at: 0, created_by: "assistant@example.test" },
    label: "4 replies · last: Agent",
  },
  {
    last_reply: { author_kind: "user", created_at: 0, created_by: "reviewer@example.test" },
    label: "4 replies",
  },
])("uses only parent summary metadata for $last_reply", ({ last_reply, label }) => {
  mocks.replies = [];
  render(panel({ selected: false, comment: { ...comment, last_reply } }));
  expect(mocks.query).not.toHaveBeenCalled();
  expect(screen.getByRole("button", { name: label })).toBeTruthy();
});
it("hides absent reply metadata on older servers", () => {
  render(
    panel({
      selected: false,
      comment: { ...comment, reply_count: undefined, last_reply: undefined },
    }),
  );
  expect(screen.queryByText(/replies/)).toBeNull();
});

it.each([0, 4])(
  "opens an unselected thread with %s replies using the keyboard",
  async (reply_count) => {
    const user = userEvent.setup();
    const onSelect = vi.fn(() => view.rerender(panel()));
    const view = render(panel({ selected: false, comment: { ...comment, reply_count }, onSelect }));
    expect(mocks.query).not.toHaveBeenCalled();
    const button = screen.getByRole("button", {
      name: reply_count ? "4 replies · last: Agent" : "Reply…",
    });
    await user.tab();
    expect(button).toHaveFocus();
    await user.keyboard("{Enter}");
    expect(onSelect).toHaveBeenCalledOnce();
    expect(screen.getByRole("textbox")).toHaveFocus();
    await user.keyboard("Continue typing");
    expect(screen.getByRole("textbox")).toHaveValue("Continue typing");
    view.rerender(panel({ selected: false }));
    const header = document.createElement("button");
    document.body.append(header);
    header.textContent = "Comment header";
    header.onclick = () => view.rerender(panel());
    await user.click(header);
    expect(header).toHaveFocus();
    header.remove();
  },
);

it("keeps a pending shortcut submission focused and read-only, then restores a failed draft", async () => {
  let rejectSave!: (reason: Error) => void;
  mocks.add.mockReturnValue(
    new Promise((_resolve, reject) => {
      rejectSave = reject;
    }),
  );
  const user = userEvent.setup();
  const { rerender } = render(panel());
  const input = screen.getByRole("textbox");
  await user.type(input, "Keep draft");
  fireEvent.keyDown(input, {
    key: "Enter",
    ...(isMacPlatform() ? { metaKey: true } : { ctrlKey: true }),
  });
  mocks.pending = true;
  rerender(panel());
  expect(input).not.toBeDisabled();
  expect(input).toHaveAttribute("readonly");
  expect(input).toHaveAttribute("aria-busy", "true");
  expect(input).toHaveFocus();
  mocks.pending = false;
  rerender(panel());
  rejectSave(new Error("Thread is full"));
  expect(await screen.findByRole("alert")).toHaveTextContent("Thread is full");
  expect(input).toHaveFocus();
  expect(input).toHaveValue("Keep draft");
  expect(input).not.toHaveAttribute("readonly");
  await user.clear(input);
  await user.type(input, "Edited draft");
  expect(input).toHaveValue("Edited draft");
  expect(screen.queryByRole("alert")).toBeNull();
});

it("ignores shared sender pending state on a different card", () => {
  mocks.senderPending = true;
  render(panel());
  const input = screen.getByRole("textbox");
  fireEvent.focus(input);
  fireEvent.change(input, { target: { value: "My draft" } });
  expect(input).not.toHaveAttribute("readonly");
  expect(screen.getByRole("button", { name: "Reply" })).not.toBeDisabled();
  expect(screen.getByRole("button", { name: "Ask agent" })).not.toBeDisabled();
});

it("reports Ask agent send failures without reposting the saved reply", async () => {
  mocks.turn = {
    status: "streaming",
    sessionStatus: "running",
    activeResponse: {
      responseId: "unrelated",
      state: "streaming",
    } as ConversationState["activeResponse"],
  };
  mocks.format.mockResolvedValue({
    ok: true,
    json: async () => ({ formatted_message: "Ask", sent_comment_ids: [comment.id] }),
  });
  mocks.dispatch.mockImplementation(async (_text, _agent, _files, options) => {
    options.onError("Agent unavailable");
  });
  const client = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
  const { result } = renderHook(() => useSendCommentsToAgent("session", "agent"), {
    wrapper: ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    ),
  });
  mocks.send.mockImplementation((payload) => result.current.mutateAsync(payload));
  render(panel());
  const input = screen.getByRole("textbox");
  fireEvent.focus(input);
  fireEvent.change(input, { target: { value: "Please explain" } });
  fireEvent.click(screen.getByText("Ask agent"));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Reply saved. Could not ask agent: Agent unavailable",
  );
  expect(mocks.add).toHaveBeenCalledOnce();
  expect(input).toHaveValue("");
  expect(input).toHaveFocus();
  expect(screen.queryByText("Agent is replying…")).toBeNull();
});

it.each([true, false])("restores composer focus after delete (success=%s)", async (success) => {
  mocks.remove.mockImplementation((_id, options) => {
    if (success) options.onSuccess();
    else options.onError(new Error("Cannot delete reply"));
  });
  render(panel());
  fireEvent.click(screen.getByRole("button", { name: "Delete reply" }));
  expect(screen.getByRole("textbox")).toHaveFocus();
  if (!success) expect(screen.getByRole("alert")).toHaveTextContent("Cannot delete reply");
});

it("focuses the first revealed reply and resets disclosure while retaining drafts and errors", async () => {
  mocks.add.mockRejectedValue(new Error("Try again"));
  const { rerender } = render(panel());
  fireEvent.click(screen.getByText("Show 1 earlier reply"));
  expect(screen.getByText("Body 1").closest('[tabindex="-1"]')).toHaveFocus();
  const input = screen.getByRole("textbox");
  fireEvent.focus(input);
  fireEvent.change(input, { target: { value: "Retained" } });
  fireEvent.click(screen.getByRole("button", { name: "Reply" }));
  await screen.findByRole("alert");
  rerender(panel({ selected: false }));
  rerender(panel());
  expect(screen.getByRole("textbox")).toHaveValue("Retained");
  expect(screen.getByRole("alert")).toHaveTextContent("Try again");
  expect(screen.queryByText("Body 1")).toBeNull();
  rerender(panel({ comment: { ...comment, id: "different-comment" } }));
  expect(screen.getByRole("textbox")).toHaveValue("");
});

it.each(["success", "save failure", "send failure", "turn ends while unmounted"])(
  "retains submission ownership across card unmount/remount (%s)",
  async (outcome) => {
    let resolve!: (value: object) => void;
    let reject!: (error: Error) => void;
    const deferred = new Promise((accept, fail) => {
      resolve = accept;
      reject = fail;
    });
    if (outcome === "send failure" || outcome === "turn ends while unmounted")
      mocks.send.mockReturnValue(deferred);
    else mocks.add.mockReturnValue(deferred);
    if (outcome === "turn ends while unmounted")
      mocks.turn = {
        status: "streaming",
        sessionStatus: "running",
        activeResponse: { responseId: "own-turn", state: "streaming", error: null },
      };
    const user = userEvent.setup();
    const parent = (visible = true) => (
      <CommentThreadDraftProvider sessionId="session">
        {visible ? panel() : null}
      </CommentThreadDraftProvider>
    );
    const view = render(parent());
    await user.type(screen.getByRole("textbox"), "Original draft");
    await user.click(screen.getByText("Ask agent"));
    if (outcome === "send failure") await waitFor(() => expect(mocks.send).toHaveBeenCalledOnce());
    view.rerender(parent(false));
    view.rerender(parent());
    const input = screen.getByRole("textbox");
    expect(input).toHaveAttribute("readonly");
    await user.click(input);
    expect(screen.getByRole("button", { name: "Reply" })).toBeDisabled();
    await user.keyboard(isMacPlatform() ? "{Meta>}{Enter}{/Meta}" : "{Control>}{Enter}{/Control}");
    expect(mocks.add).toHaveBeenCalledOnce();
    view.rerender(parent(false));
    await act(async () => {
      if (outcome === "success" || outcome === "turn ends while unmounted") resolve({});
      else reject(new Error("Unavailable"));
    });
    if (outcome === "turn ends while unmounted") {
      act(() =>
        conversationRegistry.acquire("session").setState({
          status: "idle",
          sessionStatus: "idle",
          activeResponse: { responseId: "own-turn", state: "completed", error: null },
        }),
      );
      mocks.turn = {
        status: "streaming",
        sessionStatus: "running",
        activeResponse: { responseId: "unrelated", state: "streaming", error: null },
      };
    }
    view.rerender(parent());
    expect(screen.queryByText("Agent is replying…")).toBeNull();
    expect(screen.getByRole("textbox")).not.toHaveAttribute("readonly");
    if (outcome === "success" || outcome === "turn ends while unmounted")
      expect(screen.getByRole("textbox")).toHaveValue("");
    else
      expect(screen.getByRole("alert")).toHaveTextContent(
        outcome === "send failure"
          ? "Reply saved. Could not ask agent: Unavailable"
          : "Unavailable",
      );
  },
);
it("keeps a successful shortcut composer expanded for the next reply", async () => {
  const user = userEvent.setup();
  render(panel());
  const input = screen.getByRole("textbox");
  await user.type(input, "First");
  await user.keyboard(isMacPlatform() ? "{Meta>}{Enter}{/Meta}" : "{Control>}{Enter}{/Control}");
  await waitFor(() => expect(input).toHaveValue(""));
  expect(input).toHaveFocus();
  await user.keyboard("Second");
  expect(input).toHaveValue("Second");
  expect(screen.getByRole("button", { name: "Reply" })).toBeEnabled();
});
it("hides the empty disclosure for read-only users", () => {
  render(panel({ selected: false, canEdit: false, comment: { ...comment, reply_count: 0 } }));
  expect(screen.queryByRole("button")).toBeNull();
});
it("disables and labels only the deleting reply", () => {
  mocks.deleting = "3";
  render(panel());
  fireEvent.click(screen.getByText("Show 1 earlier reply"));
  const buttons = screen.getAllByRole("button", { name: "Delete reply" });
  expect(buttons[0]).toBeEnabled();
  expect(buttons[1]).toBeDisabled();
  expect(buttons[1]).toHaveTextContent("Deleting…");
});
it("recovers a failed reply load with Retry", async () => {
  mocks.loadError = true;
  mocks.replies = [];
  const view = render(panel());
  const user = userEvent.setup();
  mocks.refetch.mockImplementation(() => {
    mocks.loadError = false;
    mocks.replies = [reply("recovered", "agent", null)];
    view.rerender(panel());
  });
  expect(screen.getByRole("alert")).toHaveTextContent("Could not load replies.");
  await user.click(screen.getByRole("button", { name: "Retry" }));
  expect(mocks.refetch).toHaveBeenCalledOnce();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.getByText("Body recovered")).toBeTruthy();
});

async function askAgent() {
  const input = screen.getByRole("textbox");
  fireEvent.focus(input);
  fireEvent.change(input, { target: { value: "Explain this" } });
  fireEvent.click(screen.getByText("Ask agent"));
  await waitFor(() => expect(mocks.send).toHaveBeenCalledOnce());
}
it.each(["completed", "failed", "cancelled", "incomplete"] as const)(
  "retains replying across selection and clears when the turn is %s",
  async (state) => {
    mocks.turn = {
      status: "streaming",
      sessionStatus: "running",
      activeResponse: { responseId: "turn", state: "streaming", error: null },
    };
    const view = render(panel());
    await askAgent();
    expect(await screen.findByText("Agent is replying…")).toBeTruthy();
    view.rerender(panel({ selected: false }));
    expect(screen.queryByText("Agent is replying…")).toBeNull();
    view.rerender(panel());
    expect(screen.getByText("Agent is replying…")).toBeTruthy();
    mocks.turn.activeResponse = { responseId: "turn", state, error: null };
    view.rerender(panel());
    expect(screen.queryByText("Agent is replying…")).toBeNull();
    view.unmount();
    render(panel());
    expect(screen.queryByText("Agent is replying…")).toBeNull();
  },
);
it.each(
  ["summary", "loaded replies"].flatMap((source) =>
    [-86400000, 86400000].map((skew) => [source, skew] as const),
  ),
)(
  "clears replying on a newer agent reply from %s with browser clock skew %s",
  async (source, skew) => {
    vi.spyOn(Date, "now").mockReturnValue(now.getTime() + skew);
    mocks.turn.status = "streaming";
    const baseline = now.getTime() * 1000;
    const currentComment = {
      ...comment,
      last_reply: { author_kind: "agent" as const, created_at: baseline },
    };
    mocks.add.mockResolvedValue({ created_at: baseline + 1 });
    const view = render(panel({ comment: currentComment }));
    await askAgent();
    await screen.findByText("Agent is replying…");
    view.rerender(panel({ comment: currentComment }));
    expect(screen.getByText("Agent is replying…")).toBeTruthy();
    const created_at = baseline + 2;
    if (source === "summary")
      view.rerender(
        panel({ comment: { ...currentComment, last_reply: { author_kind: "agent", created_at } } }),
      );
    else {
      mocks.replies = [...mocks.replies, { ...reply("new", "agent", null), created_at }];
      view.rerender(panel({ comment: currentComment }));
    }
    expect(screen.queryByText("Agent is replying…")).toBeNull();
    vi.restoreAllMocks();
  },
);
it("clears deselected requests on idle and keeps another comment independent", async () => {
  mocks.turn.status = "streaming";
  const view = render(panel());
  await askAgent();
  await screen.findByText("Agent is replying…");
  const other = render(panel({ comment: { ...comment, id: "other" } }));
  expect(screen.getAllByText("Agent is replying…")).toHaveLength(1);
  other.unmount();
  view.rerender(panel({ selected: false }));
  mocks.turn.status = "idle";
  view.rerender(panel({ selected: false }));
  mocks.turn.status = "streaming";
  view.rerender(panel());
  expect(screen.queryByText("Agent is replying…")).toBeNull();
});
