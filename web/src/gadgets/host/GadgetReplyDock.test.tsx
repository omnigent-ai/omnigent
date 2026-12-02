import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { serializeReplyDraft } from "@/lib/replyDraft";
import { useGadgetRailRequest } from "@/lib/gadgetRailTabs";
import { clearSessionDrafts, getSessionDraft, setSessionDraft } from "@/lib/sessionDrafts";
import { useChatStore } from "@/store/chatStore";
import { GadgetReplyDock, ReportCanEditSession } from "./GadgetReplyDock";
import {
  addGadgetReplyQuote,
  closeGadgetReplyDock,
  gadgetReplyDockTarget,
  useGadgetReplyDock,
} from "./gadgetReplyDock";

interface EntryState {
  sessionStatus: string;
  status: string;
  failedSendDraft: unknown;
  pendingUserMessages: { tempId: string; posted?: boolean }[];
  failedUploads: { tempId: string; uploadFailure?: unknown }[];
}
const IDLE: EntryState = {
  sessionStatus: "idle",
  status: "idle",
  failedSendDraft: null,
  pendingUserMessages: [],
  failedUploads: [],
};
const entry = vi.hoisted(() => ({ state: null as unknown as EntryState }));
const access = vi.hoisted(() => ({ canEdit: true }));
// Queue IDs never repeat, as in the store.
const queueCount = vi.hoisted(() => ({ value: 0 }));
const sessionLabels = vi.hoisted(() => ({ value: {} as Record<string, string> }));

// The session composer is a dependency: these stand-ins edit and send its entry the way it does.
vi.mock("@/components/chat/SideChatPane", async () => {
  const { useChatStore: store, EMPTY_SIDE_CHAT_COMPOSER: empty } =
    await import("@/store/chatStore");
  function StubComposer({
    composerKey,
    onSubmit,
  }: {
    composerKey: string;
    onSubmit: (delivery: "sent" | "queued") => void;
  }) {
    const composer = store((state) => state.sideChatComposers[composerKey]) ?? empty;
    return (
      <div>
        <ul aria-label="Quotes">
          {(composer.quotes ?? []).map((quote) => (
            <li key={quote.id}>{quote.text}</li>
          ))}
        </ul>
        <textarea
          aria-label="Reply text"
          value={composer.text}
          onChange={(event) => {
            const text = event.currentTarget.value;
            store.getState().updateSideChatComposer(composerKey, (current) => ({
              ...current,
              text,
            }));
          }}
        />
        <button type="button" onClick={() => onSubmit("sent")}>
          Send
        </button>
        <button type="button" onClick={() => onSubmit("queued")}>
          Queue
        </button>
      </div>
    );
  }
  return {
    SessionDraftComposer: ({
      sessionId,
      composerKey,
      onSend,
    }: {
      sessionId: string;
      composerKey: string;
      onSend: (
        delivery: "sent" | "queued",
        submitted: { text: string; quotes: unknown[]; files: File[] },
      ) => void;
    }) => (
      <StubComposer
        composerKey={composerKey}
        onSubmit={(delivery) => {
          // As the composer does: it reports the delivery with what it held, then sends or
          // queues the message.
          const held = store.getState().sideChatComposers[composerKey] ?? empty;
          const text = held.text;
          store.getState().clearSideChatComposer(composerKey);
          onSend(delivery, { text, quotes: held.quotes ?? [], files: held.files });
          if (delivery === "queued") {
            store.setState((current) => ({
              queuedMessages: [
                ...current.queuedMessages,
                { queueId: `q_dock_${(queueCount.value += 1)}`, text, conversationId: sessionId },
              ],
            }));
          }
        }}
      />
    ),
  };
});
vi.mock("@/hooks/useSession", () => ({
  useSession: () => ({
    session: { title: "Data story", labels: sessionLabels.value },
    isLoading: false,
    error: null,
  }),
}));
vi.mock("@/hooks/usePermissions", () => ({ useCanEdit: () => access.canEdit }));
vi.mock("@/hooks/useConversationEntryState", () => ({
  useConversationEntryState: () => entry.state,
}));

const app = { id: "g1", name: "Data story" };
const sessionId = "conv_story";
const initialRail = useGadgetRailRequest.getState();

function fillScreenOverSession(): void {
  useGadgetRailRequest.setState({ fullScreenGadgetId: "g1" });
}

function replyInSession(quote: string): void {
  act(() => addGadgetReplyQuote("g1", { sessionId }, quote));
}

/** The ID of the reply the dock queued. */
function queuedId(): string {
  return useChatStore.getState().queuedMessages[0]!.queueId;
}

function quotes(): string[] {
  return screen.queryAllByRole("listitem").map((item) => item.textContent ?? "");
}

beforeEach(() => {
  clearSessionDrafts();
  closeGadgetReplyDock();
  useChatStore.setState({ sideChatComposers: {}, queuedMessages: [] });
  useGadgetRailRequest.setState(initialRail, true);
  entry.state = IDLE;
  sessionLabels.value = {};
  access.canEdit = true;
});

afterEach(() => {
  cleanup();
  clearSessionDrafts();
  closeGadgetReplyDock();
  useGadgetRailRequest.setState(initialRail, true);
});

describe("where Reply goes while a gadget fills the screen", () => {
  it("goes to the dock of the session behind it, when the viewer can write there", () => {
    fillScreenOverSession();
    expect(gadgetReplyDockTarget({ id: "g1" }, sessionId, true)).toEqual({ sessionId });
    expect(gadgetReplyDockTarget({ id: "g1" }, sessionId, false)).toBeNull();
  });

  it("doesn't apply while the gadget is docked, or beside New session", () => {
    expect(gadgetReplyDockTarget({ id: "g1" }, sessionId, true)).toBeNull();
    useGadgetRailRequest.setState({ newSessionMaximized: true });
    expect(gadgetReplyDockTarget({ id: "g1" }, undefined, true)).toBeNull();
  });
});

describe("whether the viewer can write in the session behind the gadget", () => {
  it("is false for a session the session page shows read-only", () => {
    const onChange = vi.fn();
    sessionLabels.value = { "omnigent.closed": "true" };
    render(<ReportCanEditSession sessionId={sessionId} onChange={onChange} />);
    expect(onChange).toHaveBeenLastCalledWith(false);
  });

  it("is false without edit access", () => {
    const onChange = vi.fn();
    access.canEdit = false;
    render(<ReportCanEditSession sessionId={sessionId} onChange={onChange} />);
    expect(onChange).toHaveBeenLastCalledWith(false);
  });

  it("is true for a session the viewer can edit", () => {
    const onChange = vi.fn();
    render(<ReportCanEditSession sessionId={sessionId} onChange={onChange} />);
    expect(onChange).toHaveBeenLastCalledWith(true);
  });
});

describe("the reply dock over a session", () => {
  it("shows only after the first Reply", () => {
    fillScreenOverSession();
    render(<GadgetReplyDock app={app} railSessionId={sessionId} />);
    expect(screen.queryByTestId("gadget-reply-dock")).toBeNull();

    replyInSession("Signups climbed");
    expect(screen.getByRole("region", { name: "Reply" })).toBeVisible();
    expect(screen.getByText("Data story")).toBeTruthy();
  });

  it("adds each Reply to the session's own draft, after what it already holds", () => {
    fillScreenOverSession();
    setSessionDraft(sessionId, { text: "Earlier thought", files: [] });
    render(<GadgetReplyDock app={app} railSessionId={sessionId} />);

    replyInSession("Signups climbed");
    replyInSession("702 weekly signups");
    fireEvent.change(screen.getByLabelText("Reply text"), {
      target: { value: "Compare with last year" },
    });

    expect(quotes()).toEqual(["Signups climbed", "702 weekly signups"]);
    const draft = getSessionDraft(sessionId);
    expect(draft?.text).toBe(
      serializeReplyDraft({
        quotes: [
          { before: "Earlier thought", text: "Signups climbed" },
          { before: "", text: "702 weekly signups" },
        ],
        text: "Compare with last year",
      }),
    );
  });

  it("takes in the session draft when the session's composer changes it", () => {
    fillScreenOverSession();
    render(<GadgetReplyDock app={app} railSessionId={sessionId} />);
    replyInSession("Signups climbed");

    act(() => setSessionDraft(sessionId, { text: "Rewritten elsewhere", files: [] }));
    expect(screen.getByLabelText("Reply text")).toHaveValue("Rewritten elsewhere");
  });

  it("folds into a pill on Escape and comes back from it", () => {
    fillScreenOverSession();
    render(<GadgetReplyDock app={app} railSessionId={sessionId} />);
    replyInSession("Signups climbed");
    replyInSession("702 weekly signups");

    const composer = screen.getByLabelText("Reply text");
    fireEvent.keyDown(composer, { key: "Escape" });
    expect(screen.queryByRole("region", { name: "Reply" })).toBeNull();
    // Folded, the composer stays mounted, so its draft entry and the count stay.
    expect(composer).toBeInTheDocument();
    expect(useChatStore.getState().sideChatComposers[`gadget-dock:${sessionId}`]).toBeDefined();
    fireEvent.click(screen.getByRole("button", { name: "Draft · 2 quotes" }));
    expect(screen.getByRole("region", { name: "Reply" })).toBeVisible();
    expect(screen.getByLabelText("Reply text")).toBe(composer);
  });

  it("folds when the viewer goes back to the page outside it", () => {
    fillScreenOverSession();
    render(<GadgetReplyDock app={app} railSessionId={sessionId} />);
    replyInSession("Signups climbed");

    fireEvent.pointerDown(document.body);
    expect(screen.getByRole("button", { name: "Draft · 1 quote" })).toBeTruthy();
  });

  it("leaves full screen keeping the draft in the session", () => {
    fillScreenOverSession();
    render(<GadgetReplyDock app={app} railSessionId={sessionId} />);
    replyInSession("Signups climbed");

    fireEvent.click(screen.getByRole("button", { name: "Exit full screen, keeping the draft" }));
    expect(useGadgetRailRequest.getState().exitFullScreen).toEqual({ conversationId: sessionId });
    // The panel leaves full screen; the dock closes and the draft stays the session's.
    act(() => useGadgetRailRequest.setState({ fullScreenGadgetId: null }));
    expect(screen.queryByTestId("gadget-reply-dock")).toBeNull();
    expect(useGadgetReplyDock.getState().gadgetId).toBeNull();
    expect(getSessionDraft(sessionId)?.text).toContain("Signups climbed");
  });

  /** Renders the dock over the session, and a way to change the session's state under it. */
  function dockOverSession(state: Partial<EntryState> = {}) {
    fillScreenOverSession();
    entry.state = { ...IDLE, ...state };
    const view = render(<GadgetReplyDock app={app} railSessionId={sessionId} />);
    const update = (next: Partial<EntryState>) => {
      entry.state = { ...entry.state, ...next };
      view.rerender(<GadgetReplyDock app={app} railSessionId={sessionId} />);
    };
    return { view, update };
  }

  it("shows Sending… until the post is accepted, then Sent, staying in full screen", () => {
    const { update } = dockOverSession();
    replyInSession("Signups climbed");

    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    expect(screen.getByRole("status")).toHaveTextContent("Sending…");
    expect(quotes()).toEqual([]);
    // Attachments upload first: the send waits, unposted.
    update({ pendingUserMessages: [{ tempId: "t1" }], status: "streaming" });
    expect(screen.getByRole("status")).toHaveTextContent("Sending…");

    update({ pendingUserMessages: [{ tempId: "t1", posted: true }] });
    expect(screen.getByRole("status")).toHaveTextContent("Sent");
    fireEvent.click(screen.getByRole("button", { name: "Open session ↗" }));
    expect(useGadgetRailRequest.getState().exitFullScreen).toEqual({ conversationId: sessionId });
  });

  it("shows the session's own state beside Sent, and never claims a reply", () => {
    const { update } = dockOverSession({ sessionStatus: "running", status: "streaming" });
    replyInSession("Signups climbed");
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    update({ pendingUserMessages: [{ tempId: "t1", posted: true }] });
    expect(screen.getByRole("status")).toHaveTextContent("Sent· Session working…");

    // The turn ends, or a reconnect brings an idle snapshot: the message is still just Sent.
    update({ sessionStatus: "idle", status: "idle", pendingUserMessages: [] });
    expect(screen.getByRole("status")).toHaveTextContent("Sent");
    expect(screen.getByRole("status")).not.toHaveTextContent(/working|Replied/);
  });

  it("counts a send committed before the dock saw it posted as Sent", () => {
    const { update } = dockOverSession();
    replyInSession("Signups climbed");
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    update({ pendingUserMessages: [{ tempId: "t1" }] });
    update({ pendingUserMessages: [] });
    expect(screen.getByRole("status")).toHaveTextContent("Sent");
  });

  it("shows no success for a send that fails", () => {
    const { update } = dockOverSession({ failedSendDraft: { text: "an older failure" } });
    replyInSession("Signups climbed");

    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    expect(screen.getByRole("status")).toHaveTextContent("Sending…");
    update({ pendingUserMessages: [{ tempId: "t1" }], status: "streaming" });
    // The session hands the draft back; the composer restores it.
    update({ pendingUserMessages: [], failedSendDraft: { text: "Signups climbed" } });
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("gives a send whose attachment didn't upload back to the dock, and drops the parked copy", () => {
    const shot = new File(["a"], "shot.png", { type: "image/png" });
    const { update } = dockOverSession();
    replyInSession("Signups climbed");
    act(() =>
      useChatStore.getState().updateSideChatComposer(`gadget-dock:${sessionId}`, (current) => ({
        ...current,
        text: "Make it bars",
        files: [shot],
      })),
    );

    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    update({ pendingUserMessages: [{ tempId: "t1" }] });
    const remove = vi.fn();
    update({
      pendingUserMessages: [],
      failedUploads: [
        {
          tempId: "t1",
          uploadFailure: { message: "shot.png is too large.", remove, retry: vi.fn() },
        },
      ],
    });

    expect(remove).toHaveBeenCalledOnce();
    expect(screen.getByRole("alert")).toHaveTextContent("shot.png is too large.");
    expect(screen.queryByRole("status")).toBeNull();
    const back = useChatStore.getState().sideChatComposers[`gadget-dock:${sessionId}`]!;
    expect(back.quotes).toEqual([expect.objectContaining({ text: "Signups climbed" })]);
    expect(back.text).toBe("Make it bars");
    expect(back.files).toEqual([shot]);
    expect(getSessionDraft(sessionId)?.files).toEqual([shot]);
  });

  it("keeps a queued reply Queued while the turn before it finishes, then Sent once the queue sends it", () => {
    const { update } = dockOverSession({ sessionStatus: "running", status: "streaming" });
    replyInSession("Signups climbed");

    fireEvent.click(screen.getByRole("button", { name: "Queue" }));
    expect(screen.getByRole("status")).toHaveTextContent("Queued");
    expect(screen.getByRole("button", { name: "Open session ↗" })).toBeTruthy();
    update({ sessionStatus: "idle", status: "idle" });
    expect(screen.getByRole("status")).toHaveTextContent("Queued");

    act(() => useChatStore.setState({ queuedMessages: [] }));
    expect(screen.getByRole("status")).toHaveTextContent("Sent");
  });

  it.each([
    ["removed", () => useChatStore.getState().dequeueMessage(queuedId())],
    [
      "edited back into the composer",
      () => {
        useChatStore.getState().updateSideChatComposer(`gadget-dock:${sessionId}`, (current) => ({
          ...current,
          text: "Signups climbed, edited",
        }));
        useChatStore.getState().dequeueMessage(queuedId());
      },
    ],
  ])("shows nothing for a queued reply that is %s before it is sent", (_how, takeBack) => {
    fillScreenOverSession();
    entry.state = { ...IDLE, sessionStatus: "running", status: "streaming" };
    const view = render(<GadgetReplyDock app={app} railSessionId={sessionId} />);
    replyInSession("Signups climbed");
    fireEvent.click(screen.getByRole("button", { name: "Queue" }));
    expect(screen.getByRole("status")).toHaveTextContent("Queued");

    act(takeBack);
    expect(screen.queryByRole("status")).toBeNull();
    // The turn before it finishes: still nothing, since nothing was sent.
    entry.state = IDLE;
    view.rerender(<GadgetReplyDock app={app} railSessionId={sessionId} />);
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("goes back to Queued when a queued send fails and waits to be retried", () => {
    fillScreenOverSession();
    entry.state = { ...IDLE, sessionStatus: "running", status: "streaming" };
    const view = render(<GadgetReplyDock app={app} railSessionId={sessionId} />);
    replyInSession("Signups climbed");
    fireEvent.click(screen.getByRole("button", { name: "Queue" }));
    entry.state = IDLE;
    view.rerender(<GadgetReplyDock app={app} railSessionId={sessionId} />);

    const queueId = queuedId();
    act(() => useChatStore.setState({ queuedMessages: [] }));
    expect(screen.getByRole("status")).toHaveTextContent("Sent");
    act(() =>
      useChatStore.setState({
        queuedMessages: [
          {
            queueId,
            text: "Signups climbed",
            conversationId: sessionId,
            requiresRetry: true,
          },
        ],
      }),
    );
    expect(screen.getByRole("status")).toHaveTextContent("Queued");
  });

  it("folds when focus goes back into the gadget's frame", async () => {
    fillScreenOverSession();
    render(<GadgetReplyDock app={app} railSessionId={sessionId} />);
    replyInSession("Signups climbed");
    const frame = document.createElement("iframe");
    document.body.append(frame);
    try {
      frame.focus();
      act(() => {
        window.dispatchEvent(new Event("blur"));
      });
      await waitFor(() =>
        expect(screen.getByRole("button", { name: "Draft · 1 quote" })).toBeTruthy(),
      );
    } finally {
      frame.remove();
    }
  });

  it("follows edit access while open: revoked, it stops taking replies; granted again, it resumes", () => {
    fillScreenOverSession();
    const view = render(<GadgetReplyDock app={app} railSessionId={sessionId} />);
    replyInSession("Signups climbed");

    access.canEdit = false;
    view.rerender(<GadgetReplyDock app={app} railSessionId={sessionId} />);
    expect(screen.queryByLabelText("Reply text")).toBeNull();
    access.canEdit = true;
    view.rerender(<GadgetReplyDock app={app} railSessionId={sessionId} />);
    expect(quotes()).toEqual(["Signups climbed"]);
  });

  it("stops taking replies when the session turns read-only, keeping the draft", () => {
    fillScreenOverSession();
    const view = render(<GadgetReplyDock app={app} railSessionId={sessionId} />);
    replyInSession("Signups climbed");

    sessionLabels.value = { "omnigent.closed": "true" };
    view.rerender(<GadgetReplyDock app={app} railSessionId={sessionId} />);
    expect(screen.queryByLabelText("Reply text")).toBeNull();
    expect(screen.getByText(/can’t take replies now/)).toBeTruthy();
    expect(getSessionDraft(sessionId)?.text).toContain("Signups climbed");
  });

  it("stays out of another session's frame of the same gadget", () => {
    fillScreenOverSession();
    render(<GadgetReplyDock app={app} railSessionId="conv_other" />);
    replyInSession("Signups climbed");
    expect(screen.queryByTestId("gadget-reply-dock")).toBeNull();
  });
});
