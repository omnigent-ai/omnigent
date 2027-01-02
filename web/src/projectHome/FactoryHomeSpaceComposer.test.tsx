// Guards Reply on a project Home space: its quote reaches the space session's own draft there.
import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { queueSpaceComposerQuote, resetSpaceComposerQuotes } from "@/lib/spaceComposerQuotes";
import { useChatStore } from "@/store/chatStore";
import { conversationRegistry } from "@/store/conversationRegistry";
import { FactoryHomeSpaceComposer } from "./FactoryHomeSpaceComposer";

const chat = vi.hoisted(() => ({ props: [] as unknown[] }));
// The session chat has its own tests; this checks what Home asks of it.
vi.mock("@/components/chat/FullSessionChat", () => ({
  FullSessionChat: (props: unknown) => {
    chat.props.push(props);
    return <div data-testid="session-composer" />;
  },
}));

afterEach(() => {
  cleanup();
  chat.props = [];
  resetSpaceComposerQuotes();
  useChatStore.setState({ sideChatComposers: {} });
  conversationRegistry.release("conv_7");
});

/** The session's entry, as the composer's own chat binds it. */
const sessionEntry = (state: { loadingConversation: boolean }) =>
  conversationRegistry.acquire("conv_7").setState(state);

describe("the space session's composer on a project's Home", () => {
  it("shows the session's composer alone, and adds a Reply's quote to its draft", () => {
    const onSent = vi.fn();
    sessionEntry({ loadingConversation: false });
    queueSpaceComposerQuote("conv_7", "reply", "Revenue rose 12%", "session_panel");
    queueSpaceComposerQuote("conv_other", "reply", "Not for this session", "session_panel");
    // A quote for the session page is that page's.
    queueSpaceComposerQuote("conv_7", "reply", "For the session page");
    render(<FactoryHomeSpaceComposer sessionId="conv_7" onSent={onSent} onSubmission={vi.fn()} />);

    expect(screen.getByTestId("session-composer")).toBeInTheDocument();
    expect(chat.props.at(-1)).toMatchObject({ sessionId: "conv_7", composerOnly: true, onSent });
    const draft = useChatStore.getState().sideChatComposers.conv_7;
    expect(draft?.quotes?.map((quote) => quote.text)).toEqual(["Revenue rose 12%"]);
    expect(draft?.autoFocus).toBe(true);
    expect(useChatStore.getState().sideChatComposers.conv_other).toBeUndefined();

    // A later Reply while it shows joins the same draft.
    act(() => queueSpaceComposerQuote("conv_7", "reply", "Churn fell", "session_panel"));
    expect(
      useChatStore.getState().sideChatComposers.conv_7?.quotes?.map((quote) => quote.text),
    ).toEqual(["Revenue rose 12%", "Churn fell"]);
  });

  it("waits for the session to load and bring back an unsent message, then quotes after it", () => {
    sessionEntry({ loadingConversation: true });
    queueSpaceComposerQuote("conv_7", "reply", "Revenue rose 12%", "session_panel");
    render(<FactoryHomeSpaceComposer sessionId="conv_7" onSent={vi.fn()} onSubmission={vi.fn()} />);
    expect(useChatStore.getState().sideChatComposers.conv_7).toBeUndefined();

    // The snapshot finds a message that never went out.
    const unsent = {
      conversationId: "conv_7",
      text: "Draft from before the reload",
      files: [],
      recovered: true,
    };
    act(() =>
      conversationRegistry
        .acquire("conv_7")
        .setState({ loadingConversation: false, failedSendDraft: unsent as never }),
    );
    expect(useChatStore.getState().sideChatComposers.conv_7).toBeUndefined();

    // The composer restores it into the draft; the quote then goes after it.
    act(() => {
      useChatStore
        .getState()
        .updateSideChatComposer("conv_7", () => ({ text: unsent.text, files: [] }));
      conversationRegistry.acquire("conv_7").setState({ failedSendDraft: null });
    });
    const draft = useChatStore.getState().sideChatComposers.conv_7;
    expect(draft?.quotes).toEqual([
      expect.objectContaining({ before: unsent.text, text: "Revenue rose 12%" }),
    ]);
  });
});
