import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { HoverCard, HoverCardContent, HoverCardTrigger } from "./hover-card";

function renderCard(props: Partial<React.ComponentProps<typeof HoverCard>> = {}) {
  return render(
    <HoverCard openDelay={20} closeDelay={20} {...props}>
      <HoverCardTrigger asChild>
        <button type="button">Trigger</button>
      </HoverCardTrigger>
      <HoverCardContent>Summary</HoverCardContent>
    </HoverCard>,
  );
}

const trigger = () => screen.getByRole("button", { name: "Trigger" });

/** A click on the trigger: the pointer enters it, then focuses it. */
function pointThenFocus() {
  fireEvent.pointerEnter(trigger(), { pointerType: "mouse" });
  fireEvent.focus(trigger());
}

const elapse = (ms: number) =>
  act(() => {
    vi.advanceTimersByTime(ms);
  });

beforeEach(() => {
  vi.useFakeTimers();
});

afterEach(() => {
  vi.useRealTimers();
});

describe("HoverCard", () => {
  it("opens once after its delay when pointed at and focused", () => {
    const onOpenChange = vi.fn();
    renderCard({ onOpenChange });
    pointThenFocus();
    elapse(19);
    expect(onOpenChange).not.toHaveBeenCalled();
    elapse(1);
    expect(onOpenChange).toHaveBeenCalledTimes(1);
    expect(onOpenChange).toHaveBeenCalledWith(true);
    expect(screen.getByText("Summary")).toBeInTheDocument();
  });

  it("stays closed when the pointer and focus leave before it opens", () => {
    const onOpenChange = vi.fn();
    // Closing faster than opening, as the context ring does (300ms open, 150ms close).
    renderCard({ onOpenChange, closeDelay: 5 });
    pointThenFocus();
    fireEvent.pointerLeave(trigger(), { pointerType: "mouse" });
    fireEvent.blur(trigger());
    elapse(100);
    expect(onOpenChange).not.toHaveBeenCalledWith(true);
    expect(screen.queryByText("Summary")).not.toBeInTheDocument();
  });

  it("stays open when the pointer comes back soon after the pointer and focus left", () => {
    renderCard();
    pointThenFocus();
    elapse(20);
    fireEvent.pointerLeave(trigger(), { pointerType: "mouse" });
    fireEvent.blur(trigger());
    elapse(5);
    fireEvent.pointerEnter(trigger(), { pointerType: "mouse" });
    // Past the first close's delay: an orphaned close timer would shut the card here.
    elapse(16);
    expect(screen.getByText("Summary")).toBeInTheDocument();
  });

  it("opens again on a later hover while the trigger keeps focus", () => {
    renderCard();
    pointThenFocus();
    elapse(20);
    fireEvent.pointerLeave(trigger(), { pointerType: "mouse" });
    elapse(20);
    expect(screen.queryByText("Summary")).not.toBeInTheDocument();
    fireEvent.pointerEnter(trigger(), { pointerType: "mouse" });
    elapse(20);
    expect(screen.getByText("Summary")).toBeInTheDocument();
  });

  it("reports nothing once unmounted while its content's close was still pending", () => {
    const onOpenChange = vi.fn();
    const view = renderCard({ open: true, onOpenChange, closeDelay: 5 });
    const content = screen.getByText("Summary");
    fireEvent.focus(trigger());
    fireEvent.pointerEnter(content, { pointerType: "mouse" });
    fireEvent.pointerLeave(content, { pointerType: "mouse" });
    fireEvent.blur(trigger());
    view.unmount();
    elapse(50);
    expect(onOpenChange).not.toHaveBeenCalled();
  });

  it("reports nothing once unmounted, though an open was still pending", () => {
    const onOpenChange = vi.fn();
    const view = renderCard({ open: false, onOpenChange });
    pointThenFocus();
    expect(vi.getTimerCount()).toBeGreaterThan(0);
    view.unmount();
    elapse(100);
    expect(onOpenChange).not.toHaveBeenCalled();
  });
});
