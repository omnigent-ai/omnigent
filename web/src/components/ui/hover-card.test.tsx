import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { HoverCard, HoverCardContent, HoverCardTrigger } from "./hover-card";

// Fake timers, so each delay passes exactly when the test says, however loaded the machine.
beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
});

afterEach(() => {
  document.getSelection()?.removeAllRanges();
  cleanup();
  vi.useRealTimers();
});

const setupUser = () => userEvent.setup({ advanceTimers: vi.advanceTimersByTime });

const OPEN_DELAY_MS = 20;

async function elapse(milliseconds: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(milliseconds);
  });
}

function Card({ name, onOpenChange }: { name: string; onOpenChange?: (open: boolean) => void }) {
  return (
    <HoverCard openDelay={OPEN_DELAY_MS} closeDelay={0} onOpenChange={onOpenChange}>
      <HoverCardTrigger asChild>
        <a href={`#${name}`}>{name}</a>
      </HoverCardTrigger>
      <HoverCardContent>{`${name} card`}</HoverCardContent>
    </HoverCard>
  );
}

function ControlledCard({
  name,
  onOpenChange,
}: {
  name: string;
  onOpenChange: (open: boolean) => void;
}) {
  const [open, setOpen] = useState(false);
  return (
    <HoverCard
      open={open}
      onOpenChange={(next) => {
        onOpenChange(next);
        setOpen(next);
      }}
      openDelay={OPEN_DELAY_MS}
      closeDelay={0}
    >
      <HoverCardTrigger asChild>
        <a href={`#${name}`}>{name}</a>
      </HoverCardTrigger>
      <HoverCardContent>{`${name} card`}</HoverCardContent>
    </HoverCard>
  );
}

/**
 * A controlled card, open from the start, whose owner refuses every close while `held`, as one
 * its menu holds open does, and keeps it open after the hold ends until asked again.
 */
function HeldCard({
  name,
  held,
  onOpenChange,
}: {
  name: string;
  held: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const [open, setOpen] = useState(true);
  return (
    <HoverCard
      open={open}
      onOpenChange={(next) => {
        onOpenChange(next);
        if (!held) setOpen(next);
      }}
      openDelay={OPEN_DELAY_MS}
      closeDelay={0}
    >
      <HoverCardTrigger asChild>
        <a href={`#${name}`}>{name}</a>
      </HoverCardTrigger>
      <HoverCardContent>{`${name} card`}</HoverCardContent>
    </HoverCard>
  );
}

/** Selects text outside the cards and releases the pointer, as after selecting chat text. */
function selectPageText() {
  const range = document.createRange();
  range.selectNodeContents(screen.getByText("Selected prose."));
  document.getSelection()!.addRange(range);
  fireEvent.pointerUp(document);
}

async function hoverOpen(user: ReturnType<typeof setupUser>, name: string) {
  await user.hover(screen.getByRole("link", { name }));
  await elapse(OPEN_DELAY_MS * 3);
}

describe("HoverCard", () => {
  it("closes the open card when another opens, though a page selection holds the first open", async () => {
    const user = setupUser();
    const firstChanges = vi.fn();
    render(
      <div>
        <p>Selected prose.</p>
        <Card name="First" onOpenChange={firstChanges} />
        <Card name="Second" />
      </div>,
    );
    await hoverOpen(user, "First");
    expect(screen.getByText("First card")).toBeInTheDocument();
    selectPageText();
    await elapse(10);
    // With text selected, Radix keeps the first card open as the pointer leaves it.
    await user.unhover(screen.getByRole("link", { name: "First" }));
    await hoverOpen(user, "Second");

    expect(screen.getByText("Second card")).toBeInTheDocument();
    expect(screen.queryByText("First card")).toBeNull();
    expect(firstChanges).toHaveBeenLastCalledWith(false);
  });

  it("asks a controlled card to close when another opens", async () => {
    const user = setupUser();
    const firstChanges = vi.fn();
    render(
      <div>
        <p>Selected prose.</p>
        <ControlledCard name="First" onOpenChange={firstChanges} />
        <Card name="Second" />
      </div>,
    );
    await hoverOpen(user, "First");
    selectPageText();
    await elapse(10);
    await user.unhover(screen.getByRole("link", { name: "First" }));
    await hoverOpen(user, "Second");

    expect(firstChanges.mock.calls).toEqual([[true], [false]]);
    expect(screen.queryByText("First card")).toBeNull();
    expect(screen.getByText("Second card")).toBeInTheDocument();
  });

  it("asks a card its owner kept open again when the next card opens", async () => {
    const user = setupUser();
    const heldChanges = vi.fn();
    const { rerender } = render(
      <div>
        <p>Selected prose.</p>
        <HeldCard name="Held" held onOpenChange={heldChanges} />
        <Card name="Second" />
        <Card name="Third" />
      </div>,
    );
    expect(screen.getByText("Held card")).toBeInTheDocument();
    await hoverOpen(user, "Second");
    // Its owner refuses the close, so it stays beside the new card.
    expect(heldChanges).toHaveBeenLastCalledWith(false);
    expect(screen.getByText("Held card")).toBeInTheDocument();
    expect(screen.getByText("Second card")).toBeInTheDocument();

    rerender(
      <div>
        <p>Selected prose.</p>
        <HeldCard name="Held" held={false} onOpenChange={heldChanges} />
        <Card name="Second" />
        <Card name="Third" />
      </div>,
    );
    selectPageText();
    await elapse(10);
    await user.unhover(screen.getByRole("link", { name: "Second" }));
    heldChanges.mockClear();
    await hoverOpen(user, "Third");

    // The next card to open closes every other, the one that refused before included.
    expect(heldChanges).toHaveBeenCalledWith(false);
    expect(screen.getByText("Third card")).toBeInTheDocument();
    expect(screen.queryByText("Second card")).toBeNull();
    expect(screen.queryByText("Held card")).toBeNull();
  });

  it("leaves a new card alone once the card before it has closed", async () => {
    const user = setupUser();
    const firstChanges = vi.fn();
    render(
      <div>
        <p>Selected prose.</p>
        <Card name="First" onOpenChange={firstChanges} />
        <Card name="Second" />
      </div>,
    );
    await hoverOpen(user, "First");
    await user.unhover(screen.getByRole("link", { name: "First" }));
    await elapse(OPEN_DELAY_MS);
    expect(screen.queryByText("First card")).toBeNull();
    await hoverOpen(user, "Second");
    await user.unhover(screen.getByRole("link", { name: "Second" }));
    await elapse(OPEN_DELAY_MS);
    await hoverOpen(user, "First");

    expect(screen.getByText("First card")).toBeInTheDocument();
    expect(screen.queryByText("Second card")).toBeNull();
    expect(firstChanges.mock.calls).toEqual([[true], [false], [true]]);
  });
});
