import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { serializeReplyDraft } from "@/lib/replyDraft";
import { useGadgetRailRequest } from "@/lib/gadgetRailTabs";
import { clearSessionDrafts, getSessionDraft, setSessionDraft } from "@/lib/sessionDrafts";
import { EMPTY_SIDE_CHAT_COMPOSER, useChatStore } from "@/store/chatStore";
import { GadgetReplyDock } from "./GadgetReplyDock";
import type * as GadgetSessionModuleNamespace from "./gadgetSession";
import {
  addGadgetReplyQuote,
  closeGadgetReplyDock,
  gadgetReplyDockTarget,
  useGadgetReplyDock,
} from "./gadgetReplyDock";

const entry = vi.hoisted(() => ({
  state: { sessionStatus: "idle", status: "idle" } as { sessionStatus: string; status: string },
}));
const openGadgetSession = vi.hoisted(() => vi.fn());

// The session composer is a dependency: these stand-ins edit and send its entry the way it does.
vi.mock("@/components/chat/SideChatPane", async () => {
  const { useChatStore: store, EMPTY_SIDE_CHAT_COMPOSER: empty } =
    await import("@/store/chatStore");
  const { serializeReplyDraft: serialize } = await import("@/lib/replyDraft");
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
    StartSessionComposer: ({
      composerKey,
      onStart,
    }: {
      composerKey: string;
      onStart: (text: string) => Promise<void>;
    }) => (
      <StubComposer
        composerKey={composerKey}
        onSubmit={() => {
          const composer = store.getState().sideChatComposers[composerKey] ?? empty;
          void onStart(serialize({ quotes: composer.quotes ?? [], text: composer.text }));
        }}
      />
    ),
  };
});
vi.mock("@/hooks/useSession", () => ({
  useSession: () => ({ session: { title: "Data story" }, isLoading: false, error: null }),
}));
vi.mock("@/hooks/useConversationEntryState", () => ({
  useConversationEntryState: () => entry.state,
}));
vi.mock("./gadgetSession", async (importOriginal) => ({
  ...(await importOriginal<GadgetSessionModule>()),
  openGadgetSession,
}));

type GadgetSessionModule = typeof GadgetSessionModuleNamespace;

const app = { id: "g1", name: "Data story", permissions: { publish: true } } as never;
const sessionId = "conv_story";
const navigate = vi.fn();
const initialRail = useGadgetRailRequest.getState();

function fillScreenOverSession(): void {
  useGadgetRailRequest.setState({ fullScreenGadgetId: "g1" });
}

function replyInSession(quote: string): void {
  act(() => addGadgetReplyQuote("g1", { kind: "session", sessionId }, quote));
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
  openGadgetSession.mockReset().mockResolvedValue("starting");
  navigate.mockReset();
});

afterEach(() => {
  cleanup();
  clearSessionDrafts();
  closeGadgetReplyDock();
  useGadgetRailRequest.setState(initialRail, true);
});

describe("where Reply goes while a gadget fills the screen", () => {
  const editor = { id: "g1", permissions: { publish: true } };
  const viewer = { id: "g1", permissions: { publish: false } };

  it("goes to the dock of the session behind it, when the viewer can write there", () => {
    fillScreenOverSession();
    expect(gadgetReplyDockTarget(editor, sessionId, true)).toEqual({ kind: "session", sessionId });
    expect(gadgetReplyDockTarget(viewer, sessionId, true)).toEqual({ kind: "session", sessionId });
    expect(gadgetReplyDockTarget(editor, sessionId, false)).toBeNull();
  });

  it("starts the gadget session from the dock beside New session, for an editor only", () => {
    useGadgetRailRequest.setState({ newSessionMaximized: true });
    expect(gadgetReplyDockTarget(editor, undefined, false)).toEqual({ kind: "start" });
    expect(gadgetReplyDockTarget(viewer, undefined, false)).toBeNull();
  });

  it("doesn't apply while the gadget is docked", () => {
    expect(gadgetReplyDockTarget(editor, sessionId, true)).toBeNull();
    expect(gadgetReplyDockTarget(editor, undefined, false)).toBeNull();
  });
});

describe("the reply dock over a session", () => {
  it("shows only after the first Reply", () => {
    fillScreenOverSession();
    render(<GadgetReplyDock app={app} railSessionId={sessionId} navigate={navigate} />);
    expect(screen.queryByTestId("gadget-reply-dock")).toBeNull();

    replyInSession("Signups climbed");
    expect(screen.getByRole("region", { name: "Reply" })).toBeVisible();
    expect(screen.getByText("Data story")).toBeTruthy();
  });

  it("adds each Reply to the session's own draft, after what it already holds", () => {
    fillScreenOverSession();
    setSessionDraft(sessionId, { text: "Earlier thought", files: [] });
    render(<GadgetReplyDock app={app} railSessionId={sessionId} navigate={navigate} />);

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
    render(<GadgetReplyDock app={app} railSessionId={sessionId} navigate={navigate} />);
    replyInSession("Signups climbed");

    act(() => setSessionDraft(sessionId, { text: "Rewritten elsewhere", files: [] }));
    expect(screen.getByLabelText("Reply text")).toHaveValue("Rewritten elsewhere");
  });

  it("folds into a pill on Escape and comes back from it", () => {
    fillScreenOverSession();
    render(<GadgetReplyDock app={app} railSessionId={sessionId} navigate={navigate} />);
    replyInSession("Signups climbed");
    replyInSession("702 weekly signups");

    fireEvent.keyDown(screen.getByLabelText("Reply text"), { key: "Escape" });
    expect(screen.queryByRole("region", { name: "Reply" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Draft · 2 quotes" }));
    expect(screen.getByRole("region", { name: "Reply" })).toBeVisible();
  });

  it("folds when the viewer goes back to the page outside it", () => {
    fillScreenOverSession();
    render(<GadgetReplyDock app={app} railSessionId={sessionId} navigate={navigate} />);
    replyInSession("Signups climbed");

    fireEvent.pointerDown(document.body);
    expect(screen.getByRole("button", { name: "Draft · 1 quote" })).toBeTruthy();
  });

  it("leaves full screen keeping the draft in the session", () => {
    fillScreenOverSession();
    render(<GadgetReplyDock app={app} railSessionId={sessionId} navigate={navigate} />);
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
    const view = render(
      <GadgetReplyDock app={app} railSessionId={sessionId} navigate={navigate} />,
    );
    replyInSession("Signups climbed");

    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    expect(screen.getByRole("status")).toHaveTextContent("Sent");
    expect(quotes()).toEqual([]);

    entry.state = { sessionStatus: "running", status: "streaming" };
    view.rerender(<GadgetReplyDock app={app} railSessionId={sessionId} navigate={navigate} />);
    expect(screen.getByRole("status")).toHaveTextContent("Working…");

    entry.state = { sessionStatus: "idle", status: "idle" };
    view.rerender(<GadgetReplyDock app={app} railSessionId={sessionId} navigate={navigate} />);
    expect(screen.getByRole("status")).toHaveTextContent("Replied");
    fireEvent.click(screen.getByRole("button", { name: "Open session" }));
    expect(useGadgetRailRequest.getState().exitFullScreen).toEqual({ conversationId: sessionId });
  });

  it("follows the turn of a session that was already working when it sent", () => {
    fillScreenOverSession();
    entry.state = { sessionStatus: "running", status: "streaming" };
    const view = render(
      <GadgetReplyDock app={app} railSessionId={sessionId} navigate={navigate} />,
    );
    replyInSession("Signups climbed");

    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    expect(screen.getByRole("status")).toHaveTextContent("Working…");
    entry.state = { sessionStatus: "idle", status: "idle" };
    view.rerender(<GadgetReplyDock app={app} railSessionId={sessionId} navigate={navigate} />);
    expect(screen.getByRole("status")).toHaveTextContent("Replied");
  });

  it("stays out of another session's frame of the same gadget", () => {
    fillScreenOverSession();
    render(<GadgetReplyDock app={app} railSessionId="conv_other" navigate={navigate} />);
    replyInSession("Signups climbed");
    expect(screen.queryByTestId("gadget-reply-dock")).toBeNull();
  });
});

describe("the reply dock with no gadget session yet", () => {
  function replyBesideNewSession(quote: string): void {
    act(() => addGadgetReplyQuote("g1", { kind: "start" }, quote));
  }

  it("says the message starts the gadget session, and starts it on Send", () => {
    useGadgetRailRequest.setState({ newSessionMaximized: true });
    render(<GadgetReplyDock app={app} railSessionId={undefined} navigate={navigate} />);
    replyBesideNewSession("Signups climbed");
    expect(screen.getByText(/Starts your gadget session/)).toBeTruthy();

    fireEvent.change(screen.getByLabelText("Reply text"), { target: { value: "Make it bars" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));

    expect(openGadgetSession).toHaveBeenCalledWith(
      app,
      expect.stringContaining("Signups climbed"),
      navigate,
      { deliver: true },
    );
    expect(openGadgetSession.mock.calls[0][1]).toContain("Make it bars");
  });

  it("moves the draft into New session when something else ends full screen", () => {
    useGadgetRailRequest.setState({ newSessionMaximized: true });
    render(<GadgetReplyDock app={app} railSessionId={undefined} navigate={navigate} />);
    replyBesideNewSession("Signups climbed");

    // For example the gadget toolbar's Open session.
    act(() => useGadgetRailRequest.setState({ newSessionMaximized: false }));
    expect(navigate).toHaveBeenCalledOnce();
    expect(navigate).toHaveBeenCalledWith(expect.stringContaining("%3E+Signups+climbed"));
    expect(screen.queryByTestId("gadget-reply-dock")).toBeNull();
  });

  it("keeps a Reply made while the session starts for the next Send", async () => {
    let finish: (value: string) => void = () => undefined;
    openGadgetSession.mockReturnValue(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    useGadgetRailRequest.setState({ newSessionMaximized: true });
    render(<GadgetReplyDock app={app} railSessionId={undefined} navigate={navigate} />);
    replyBesideNewSession("Signups climbed");

    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    replyBesideNewSession("702 weekly signups");
    await act(async () => finish("starting"));

    expect(openGadgetSession).toHaveBeenCalledOnce();
    expect(openGadgetSession.mock.calls[0][1]).toContain("Signups climbed");
    expect(openGadgetSession.mock.calls[0][1]).not.toContain("702 weekly signups");
    expect(quotes()).toEqual(["702 weekly signups"]);
    expect(useGadgetReplyDock.getState().gadgetId).toBe("g1");
  });

  it("puts the draft back when the session can't start", async () => {
    openGadgetSession.mockRejectedValue(new Error("offline"));
    useGadgetRailRequest.setState({ newSessionMaximized: true });
    render(<GadgetReplyDock app={app} railSessionId={undefined} navigate={navigate} />);
    replyBesideNewSession("Signups climbed");

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Send" }));
    });
    expect(quotes()).toEqual(["Signups climbed"]);
  });

  it("moves the draft into New session when leaving full screen", () => {
    useGadgetRailRequest.setState({ newSessionMaximized: true });
    render(<GadgetReplyDock app={app} railSessionId={undefined} navigate={navigate} />);
    replyBesideNewSession("Signups climbed");

    fireEvent.click(screen.getByRole("button", { name: "Exit full screen, keeping the draft" }));
    expect(useGadgetRailRequest.getState().newSessionMaximized).toBe(false);
    expect(navigate).toHaveBeenCalledOnce();
    expect(navigate).toHaveBeenCalledWith(expect.stringContaining("%3E+Signups+climbed"));
    expect(
      useChatStore.getState().sideChatComposers["pending:gadget-dock:g1"] ??
        EMPTY_SIDE_CHAT_COMPOSER,
    ).toEqual(EMPTY_SIDE_CHAT_COMPOSER);
  });
});
