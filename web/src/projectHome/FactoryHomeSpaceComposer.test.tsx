// Guards Reply on a project Home space: its quote reaches the space session's own draft there.
import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { queueSpaceComposerQuote, resetSpaceComposerQuotes } from "@/lib/spaceComposerQuotes";
import { useChatStore } from "@/store/chatStore";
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
});

describe("the space session's composer on a project's Home", () => {
  it("shows the session's composer alone, and adds a Reply's quote to its draft", () => {
    const onSent = vi.fn();
    queueSpaceComposerQuote("conv_7", "reply", "Revenue rose 12%");
    queueSpaceComposerQuote("conv_other", "reply", "Not for this session");
    render(<FactoryHomeSpaceComposer sessionId="conv_7" onSent={onSent} />);

    expect(screen.getByTestId("session-composer")).toBeInTheDocument();
    expect(chat.props.at(-1)).toMatchObject({ sessionId: "conv_7", composerOnly: true, onSent });
    const draft = useChatStore.getState().sideChatComposers.conv_7;
    expect(draft?.quotes?.map((quote) => quote.text)).toEqual(["Revenue rose 12%"]);
    expect(draft?.autoFocus).toBe(true);
    expect(useChatStore.getState().sideChatComposers.conv_other).toBeUndefined();

    // A later Reply while it shows joins the same draft.
    act(() => queueSpaceComposerQuote("conv_7", "reply", "Churn fell"));
    expect(
      useChatStore.getState().sideChatComposers.conv_7?.quotes?.map((quote) => quote.text),
    ).toEqual(["Revenue rose 12%", "Churn fell"]);
  });
});
