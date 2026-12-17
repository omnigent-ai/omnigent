import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Bubble } from "@/lib/renderItems";
import { useChatStore } from "@/store/chatStore";
import { SideChatSendToMain } from "./SideChatSendToMain";

vi.mock("@/hooks/useSession", () => ({
  useSession: () => ({ session: { id: "parent-1", agentId: "agent-1" } }),
}));

const answer: Bubble = {
  kind: "assistant",
  responseId: "r1",
  stableId: "a1",
  lifecycle: "completed",
  error: null,
  items: [{ kind: "text", itemId: "t1", text: "Use option B.", final: true }],
} as Bubble;

describe("SideChatSendToMain", () => {
  const send = vi.fn().mockResolvedValue(undefined);

  beforeEach(() => {
    send.mockClear();
    useChatStore.setState({ send } as never);
  });
  afterEach(cleanup);

  it("offers nothing before the side chat has an answer", () => {
    render(<SideChatSendToMain parentId="parent-1" bubbles={[]} />);
    expect(screen.queryByTestId("side-chat-send-to-main")).toBeNull();
  });

  it("sends nothing until the user confirms the edited summary", async () => {
    const user = userEvent.setup();
    render(<SideChatSendToMain parentId="parent-1" bubbles={[answer]} />);
    await user.click(screen.getByTestId("side-chat-send-to-main"));
    const text = screen.getByTestId("side-chat-send-to-main-text");
    expect(text).toHaveValue("From a side chat:\n\nUse option B.");
    expect(send).not.toHaveBeenCalled();

    await user.clear(text);
    await user.type(text, "Decision: option B");
    await user.click(screen.getByTestId("side-chat-send-to-main-confirm"));

    expect(send).toHaveBeenCalledTimes(1);
    expect(send.mock.calls[0]!.slice(0, 3)).toEqual(["Decision: option B", "agent-1", undefined]);
    expect(send.mock.calls[0]![3]).toMatchObject({ pinnedConversationId: "parent-1" });
  });

  it("sends nothing when cancelled", async () => {
    const user = userEvent.setup();
    render(<SideChatSendToMain parentId="parent-1" bubbles={[answer]} />);
    await user.click(screen.getByTestId("side-chat-send-to-main"));
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(send).not.toHaveBeenCalled();
  });
});
