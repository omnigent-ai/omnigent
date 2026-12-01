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
}
const IDLE: EntryState = { sessionStatus: "idle", status: "idle", failedSendDraft: null };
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
      onSend: (delivery: "sent" | "queued") => void;
    }) => (
      <StubComposer
        composerKey={composerKey}
        onSubmit={(delivery) => {
          // As the composer does: it reports the delivery, then sends or queues the message.
          const text = store.getState().sideChatComposers[composerKey]?.text ?? "";
          store.getState().clearSideChatComposer(composerKey);
          onSend(delivery);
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

    fireEvent.keyDown(screen.getByLabelText("Reply text"), { key: "Escape" });
    expect(screen.queryByRole("region", { name: "Reply" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Draft · 2 quotes" }));
    expect(screen.getByRole("region", { name: "Reply" })).toBeVisible();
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

  it("sends, then follows the session's turn while staying in full screen", () => {
    fillScreenOverSession();
    const view = render(<GadgetReplyDock app={app} railSessionId={sessionId} />);
    const update = (state: Partial<EntryState>) => {
      entry.state = { ...entry.state, ...state };
      view.rerender(<GadgetReplyDock app={app} railSessionId={sessionId} />);
    };
    replyInSession("Signups climbed");

    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    expect(screen.getByRole("status")).toHaveTextContent("Sending…");
    expect(quotes()).toEqual([]);
    // The local send in flight isn't the session's turn yet.
    update({ status: "streaming" });
    expect(screen.getByRole("status")).toHaveTextContent("Sending…");

    update({ sessionStatus: "running" });
    expect(screen.getByRole("status")).toHaveTextContent("Working…");
    update({ sessionStatus: "idle", status: "idle" });
    expect(screen.getByRole("status")).toHaveTextContent("Replied");
    fireEvent.click(screen.getByRole("button", { name: "Open session" }));
    expect(useGadgetRailRequest.getState().exitFullScreen).toEqual({ conversationId: sessionId });
  });

  it("shows no success for a send that fails", () => {
    fillScreenOverSession();
    entry.state = { ...IDLE, failedSendDraft: { text: "an older failure" } };
    const view = render(<GadgetReplyDock app={app} railSessionId={sessionId} />);
    replyInSession("Signups climbed");

    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    expect(screen.getByRole("status")).toHaveTextContent("Sending…");
    entry.state = { ...IDLE, status: "streaming", failedSendDraft: entry.state.failedSendDraft };
    view.rerender(<GadgetReplyDock app={app} railSessionId={sessionId} />);
    // The session hands the draft back; the composer restores it.
    entry.state = { ...IDLE, failedSendDraft: { text: "Signups climbed" } };
    view.rerender(<GadgetReplyDock app={app} railSessionId={sessionId} />);
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("follows the turn of a session that was already working when it sent", () => {
    fillScreenOverSession();
    entry.state = { ...IDLE, sessionStatus: "running", status: "streaming" };
    const view = render(<GadgetReplyDock app={app} railSessionId={sessionId} />);
    replyInSession("Signups climbed");

    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    expect(screen.getByRole("status")).toHaveTextContent("Working…");
    entry.state = IDLE;
    view.rerender(<GadgetReplyDock app={app} railSessionId={sessionId} />);
    expect(screen.getByRole("status")).toHaveTextContent("Replied");
  });

  it("waits for a queued reply's own turn, not the one before it", () => {
    fillScreenOverSession();
    entry.state = { ...IDLE, sessionStatus: "running", status: "streaming" };
    const view = render(<GadgetReplyDock app={app} railSessionId={sessionId} />);
    const update = (state: Partial<EntryState>) => {
      entry.state = { ...entry.state, ...state };
      view.rerender(<GadgetReplyDock app={app} railSessionId={sessionId} />);
    };
    replyInSession("Signups climbed");

    fireEvent.click(screen.getByRole("button", { name: "Queue" }));
    expect(screen.getByRole("status")).toHaveTextContent("Queued");
    // The turn before it finishes while the reply still waits.
    update({ sessionStatus: "idle", status: "idle" });
    expect(screen.getByRole("status")).toHaveTextContent("Queued");

    // The queue sends it, and its own turn runs.
    act(() => useChatStore.setState({ queuedMessages: [] }));
    expect(screen.getByRole("status")).toHaveTextContent("Sending…");
    update({ sessionStatus: "running" });
    expect(screen.getByRole("status")).toHaveTextContent("Working…");
    update({ sessionStatus: "idle" });
    expect(screen.getByRole("status")).toHaveTextContent("Replied");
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
    expect(screen.getByRole("status")).toHaveTextContent("Sending…");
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
