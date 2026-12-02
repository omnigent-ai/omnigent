import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { ChatPaneStrip } from "./ChatPaneStrip";
import {
  claimChatPaneViewToggleHost,
  releaseChatPaneViewToggleHost,
  useChatPaneViewToggleHost,
} from "./chatPaneToolbarHost";

afterEach(cleanup);

const chatRow = () => document.querySelector<HTMLElement>("[data-chat-pane-strip]")!;

function SwitchHost({ conversationId }: { conversationId: string }) {
  const host = useChatPaneViewToggleHost(conversationId);
  return (
    <output data-testid="host">
      {host?.dataset.chatPaneViewToggleHost !== undefined ? "chat row" : "other"}
    </output>
  );
}

describe("ChatPaneStrip", () => {
  it("holds the Chat/Terminal switch while it shows", () => {
    render(
      <>
        <ChatPaneStrip conversationId="session-1" />
        <SwitchHost conversationId="session-1" />
      </>,
    );
    expect(screen.getByRole("group", { name: "Chat pane" })).toBeVisible();
    expect(screen.getByTestId("host")).toHaveTextContent("chat row");
  });

  it("hides while a pane's row holds the switch, and shows again once it lets go", () => {
    render(<ChatPaneStrip conversationId="session-1" />);
    const paneRow = document.createElement("span");
    act(() => claimChatPaneViewToggleHost("session-1", paneRow));
    expect(chatRow()).not.toBeVisible();
    act(() => releaseChatPaneViewToggleHost("session-1", paneRow));
    expect(chatRow()).toBeVisible();
  });

  it("keeps its claim through a rerender, so a pane row's later claim still holds", () => {
    const { rerender } = render(<ChatPaneStrip conversationId="session-1" />);
    const paneRow = document.createElement("span");
    act(() => claimChatPaneViewToggleHost("session-1", paneRow));
    rerender(<ChatPaneStrip conversationId="session-1" />);
    expect(chatRow()).not.toBeVisible();
    act(() => releaseChatPaneViewToggleHost("session-1", paneRow));
  });
});
