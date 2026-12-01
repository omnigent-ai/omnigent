import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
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

const entry = vi.hoisted(() => ({
  state: { sessionStatus: "idle", status: "idle" } as { sessionStatus: string; status: string },
}));
const sessionLabels = vi.hoisted(() => ({ value: {} as Record<string, string> }));

// The session composer is a dependency: these stand-ins edit and send its entry the way it does.
vi.mock("@/components/chat/SideChatPane", async () => {
  const { useChatStore: store, EMPTY_SIDE_CHAT_COMPOSER: empty } =
    await import("@/store/chatStore");
  function StubComposer({ composerKey, onSubmit }: { composerKey: string; onSubmit: () => void }) {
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
        <button type="button" onClick={onSubmit}>
          Send
        </button>
      </div>
    );
  }
  return {
    SessionDraftComposer: ({
      composerKey,
      onSend,
    }: {
      composerKey: string;
      onSend: () => void;
    }) => (
      <StubComposer
        composerKey={composerKey}
        onSubmit={() => {
          store.getState().clearSideChatComposer(composerKey);
          onSend();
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
vi.mock("@/hooks/usePermissions", () => ({ useCanEdit: () => true }));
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

function quotes(): string[] {
  return screen.queryAllByRole("listitem").map((item) => item.textContent ?? "");
}

beforeEach(() => {
  clearSessionDrafts();
  closeGadgetReplyDock();
  useChatStore.setState({ sideChatComposers: {} });
  useGadgetRailRequest.setState(initialRail, true);
  entry.state = { sessionStatus: "idle", status: "idle" };
  sessionLabels.value = {};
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
    replyInSession("Signups climbed");

    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    expect(screen.getByRole("status")).toHaveTextContent("Sent");
    expect(quotes()).toEqual([]);

    entry.state = { sessionStatus: "running", status: "streaming" };
    view.rerender(<GadgetReplyDock app={app} railSessionId={sessionId} />);
    expect(screen.getByRole("status")).toHaveTextContent("Working…");

    entry.state = { sessionStatus: "idle", status: "idle" };
    view.rerender(<GadgetReplyDock app={app} railSessionId={sessionId} />);
    expect(screen.getByRole("status")).toHaveTextContent("Replied");
    fireEvent.click(screen.getByRole("button", { name: "Open session" }));
    expect(useGadgetRailRequest.getState().exitFullScreen).toEqual({ conversationId: sessionId });
  });

  it("follows the turn of a session that was already working when it sent", () => {
    fillScreenOverSession();
    entry.state = { sessionStatus: "running", status: "streaming" };
    const view = render(<GadgetReplyDock app={app} railSessionId={sessionId} />);
    replyInSession("Signups climbed");

    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    expect(screen.getByRole("status")).toHaveTextContent("Working…");
    entry.state = { sessionStatus: "idle", status: "idle" };
    view.rerender(<GadgetReplyDock app={app} railSessionId={sessionId} />);
    expect(screen.getByRole("status")).toHaveTextContent("Replied");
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
