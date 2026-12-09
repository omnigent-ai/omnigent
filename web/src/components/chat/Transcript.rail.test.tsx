import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { Bubble } from "@/lib/renderItems";
import { TranscriptTurnRail } from "./Transcript";

function session(
  id: string | null,
  bubbles: Bubble[] = [0, 1].map((index) => ({
    kind: "user",
    itemId: `${id}-${index}`,
    content: [{ type: "input_text", text: `${id} message ${index}` }],
  })),
  hideSessionMessages = false,
) {
  return (
    <TranscriptTurnRail
      conversationId={id}
      bubbles={bubbles}
      hideSessionMessages={hideSessionMessages}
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
  expect(screen.queryByRole("button")).not.toBeInTheDocument();
  act(() => vi.advanceTimersToNextTimer());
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
  expect(screen.queryByRole("button")).not.toBeInTheDocument();
  act(() => vi.advanceTimersToNextTimer());
  expect(screen.getByLabelText("Jump to: a message 0")).toBeInTheDocument();
  expect(screen.queryByLabelText("Jump to: b message 0")).not.toBeInTheDocument();

  view.rerender(session("b"));
  expect(screen.queryByLabelText("Jump to: a message 0")).not.toBeInTheDocument();
  act(() => vi.advanceTimersToNextFrame());
  act(() => vi.advanceTimersToNextFrame());
  expect(screen.queryByRole("button")).not.toBeInTheDocument();
  act(() => vi.advanceTimersToNextTimer());
  expect(screen.getByLabelText("Jump to: b message 0")).toBeInTheDocument();
});

it("distinguishes a session named landing from the landing state", () => {
  vi.useFakeTimers();
  const view = render(session("landing"));
  act(() => vi.advanceTimersToNextFrame());
  act(() => vi.advanceTimersToNextFrame());
  act(() => vi.advanceTimersToNextTimer());
  expect(screen.getByLabelText("Jump to: landing message 0")).toBeInTheDocument();
  view.rerender(session(null));
  expect(screen.queryByRole("button")).not.toBeInTheDocument();
  act(() => vi.advanceTimersToNextFrame());
  act(() => vi.advanceTimersToNextFrame());
  act(() => vi.advanceTimersToNextTimer());
  expect(screen.getByLabelText("Jump to: null message 0")).toBeInTheDocument();
  expect(screen.queryByLabelText("Jump to: landing message 0")).not.toBeInTheDocument();
});

it("yields during long derivation and makes progress when bubbles change mid-scan", () => {
  vi.useFakeTimers();
  const original: Bubble[] = [
    { kind: "user", itemId: "first", content: [{ type: "input_text", text: "old prompt" }] },
    ...Array.from({ length: 240 }, (_, index): Bubble => ({
      kind: "assistant",
      responseId: `response-${index}`,
      stableId: `response-${index}`,
      lifecycle: "completed",
      error: null,
      items: [{ kind: "text", itemId: `reply-${index}`, text: "reply", final: true }],
    })),
    { kind: "user", itemId: "last", content: [{ type: "input_text", text: "last prompt" }] },
  ];
  const latest: Bubble[] = [
    { kind: "user", itemId: "first", content: [{ type: "input_text", text: "new prompt" }] },
    ...original.slice(1),
  ];
  const view = render(session("a", original));
  act(() => vi.advanceTimersToNextFrame());
  act(() => vi.advanceTimersToNextFrame());
  act(() => vi.advanceTimersToNextTimer());
  expect(screen.queryByRole("button")).not.toBeInTheDocument();
  view.rerender(session("a", latest));
  act(() => vi.advanceTimersToNextTimer());
  expect(screen.queryByRole("button")).not.toBeInTheDocument();
  act(() => vi.advanceTimersToNextTimer());
  expect(screen.getByLabelText("Jump to: old prompt")).toBeInTheDocument();
  act(() => vi.runAllTimers());
  expect(screen.getByLabelText("Jump to: new prompt")).toBeInTheDocument();
  expect(screen.queryByLabelText("Jump to: old prompt")).not.toBeInTheDocument();
});

it("hides stale peer-message ticks immediately when the preference changes", () => {
  vi.useFakeTimers();
  const bubbles: Bubble[] = [
    { kind: "user", itemId: "first", content: [{ type: "input_text", text: "first" }] },
    {
      kind: "user",
      itemId: "peer",
      content: [{ type: "input_text", text: "[Message from session s_src]\npeer message" }],
    },
    { kind: "user", itemId: "last", content: [{ type: "input_text", text: "last" }] },
  ];
  const view = render(session("a", bubbles));
  act(() => vi.advanceTimersToNextFrame());
  act(() => vi.advanceTimersToNextFrame());
  act(() => vi.runAllTimers());
  expect(screen.getAllByRole("button")).toHaveLength(3);
  view.rerender(session("a", bubbles, true));
  expect(screen.queryByRole("button")).not.toBeInTheDocument();
  act(() => vi.runAllTimers());
  expect(screen.getAllByRole("button")).toHaveLength(2);
});

it("cancels a partially derived rail when switching sessions", () => {
  vi.useFakeTimers();
  const bubbles: Bubble[] = Array.from({ length: 250 }, (_, index) => ({
    kind: "user",
    itemId: `old-${index}`,
    content: [{ type: "input_text", text: `old message ${index}` }],
  }));
  const reads = vi.fn();
  const trackedBubbles = new Proxy(bubbles, {
    get(target, key, receiver) {
      if (typeof key === "string" && /^\d+$/.test(key)) reads(key);
      return Reflect.get(target, key, receiver);
    },
  });
  const view = render(session("a", trackedBubbles));
  act(() => vi.advanceTimersToNextFrame());
  act(() => vi.advanceTimersToNextFrame());
  act(() => vi.advanceTimersToNextTimer());
  expect(screen.queryByRole("button")).not.toBeInTheDocument();
  expect(reads).toHaveBeenCalled();
  view.rerender(session("b"));
  reads.mockClear();
  act(() => vi.advanceTimersToNextFrame());
  act(() => vi.advanceTimersToNextFrame());
  act(() => vi.runAllTimers());
  expect(reads).not.toHaveBeenCalled();
  expect(screen.getByLabelText("Jump to: b message 0")).toBeInTheDocument();
  expect(screen.queryByLabelText("Jump to: old message 0")).not.toBeInTheDocument();
});
