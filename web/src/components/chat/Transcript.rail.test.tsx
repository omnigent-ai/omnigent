import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { Bubble } from "@/lib/renderItems";
import { TranscriptTurnRail } from "./Transcript";

function session(id: string) {
  const bubbles: Bubble[] = [0, 1].map((index) => ({
    kind: "user",
    itemId: `${id}-${index}`,
    content: [{ type: "input_text", text: `${id} message ${index}` }],
  }));
  return (
    <TranscriptTurnRail
      conversationId={id}
      bubbles={bubbles}
      hideSessionMessages={false}
      hasMoreHistory={false}
      loadingMoreHistory={false}
      ensureItemVisible={() => true}
      activeTurnId={null}
    />
  );
}

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

it("waits for paint and never shows ticks from another session, even on rapid switches", () => {
  vi.useFakeTimers();
  const view = render(session("a"));
  expect(screen.queryByRole("button")).not.toBeInTheDocument();
  act(() => vi.advanceTimersToNextFrame());
  expect(screen.queryByRole("button")).not.toBeInTheDocument();
  act(() => vi.advanceTimersToNextFrame());
  expect(screen.getByLabelText("Jump to: a message 0")).toBeInTheDocument();

  view.rerender(session("b"));
  expect(screen.queryByRole("button")).not.toBeInTheDocument();
  act(() => vi.advanceTimersToNextFrame());
  expect(screen.queryByRole("button")).not.toBeInTheDocument();
  view.rerender(session("a"));
  expect(screen.queryByRole("button")).not.toBeInTheDocument();
  act(() => vi.advanceTimersToNextFrame());
  expect(screen.queryByRole("button")).not.toBeInTheDocument();
  act(() => vi.advanceTimersToNextFrame());
  expect(screen.getByLabelText("Jump to: a message 0")).toBeInTheDocument();
  expect(screen.queryByLabelText("Jump to: b message 0")).not.toBeInTheDocument();

  view.rerender(session("b"));
  expect(screen.queryByLabelText("Jump to: a message 0")).not.toBeInTheDocument();
  act(() => vi.advanceTimersToNextFrame());
  act(() => vi.advanceTimersToNextFrame());
  expect(screen.getByLabelText("Jump to: b message 0")).toBeInTheDocument();
});
