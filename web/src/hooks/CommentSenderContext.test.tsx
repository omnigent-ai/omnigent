import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { CommentSenderProvider, useOptionalCommentSender } from "./CommentSenderContext";

vi.mock("@/hooks/useComments", () => ({
  useSendCommentsToAgent: vi.fn(() => ({ mutate: vi.fn(), isPending: false })),
}));

function Editor() {
  const sender = useOptionalCommentSender();
  return (
    <>
      <input aria-label="draft" defaultValue="" />
      <span>{sender ? "sender ready" : "no sender"}</span>
    </>
  );
}

describe("CommentSenderProvider", () => {
  it("keeps its editor mounted as the agent binding appears and disappears", () => {
    const viewer = (agentId: string | null) => (
      <CommentSenderProvider sessionId="conv_1" agentId={agentId}>
        <Editor />
      </CommentSenderProvider>
    );
    const { rerender } = render(viewer(null));
    const draft = screen.getByLabelText("draft");
    fireEvent.change(draft, { target: { value: "unsaved" } });
    expect(screen.getByText("no sender")).toBeInTheDocument();
    rerender(viewer("agent_1"));
    expect(screen.getByLabelText("draft")).toBe(draft);
    expect(draft).toHaveValue("unsaved");
    expect(screen.getByText("sender ready")).toBeInTheDocument();
    rerender(viewer(null));
    expect(screen.getByLabelText("draft")).toBe(draft);
    expect(draft).toHaveValue("unsaved");
    expect(screen.getByText("no sender")).toBeInTheDocument();
  });
});
