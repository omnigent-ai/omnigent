import { act, fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { TicketBoardRequesterFilter, useBoardRequesterFilter } from "./TicketBoardRequesterFilter";

function Header({ projectId }: { projectId: string }) {
  const [mine, setMine] = useBoardRequesterFilter(projectId);
  return <TicketBoardRequesterFilter mine={mine} onChange={setMine} compact />;
}

function Board({ projectId }: { projectId: string }) {
  const [mine] = useBoardRequesterFilter(projectId);
  return <p data-testid="board-mine">{mine ? "mine" : "all"}</p>;
}

describe("TicketBoardRequesterFilter", () => {
  it("keeps the header switch and the board in step, and remembers the choice", () => {
    window.localStorage.clear();
    render(
      <>
        <Header projectId="p1" />
        <Board projectId="p1" />
      </>,
    );
    const yours = screen.getByRole("button", { name: "Your tickets" });
    expect(screen.getByRole("button", { name: "All tickets" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    act(() => fireEvent.click(yours));
    expect(yours).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByTestId("board-mine")).toHaveTextContent("mine");
    expect(window.localStorage.getItem("omnigent.ticketBoard.mine.p1")).toBe("1");
  });

  it("presses the one view shown, with Yours as its own toggle", () => {
    const onSelect = vi.fn();
    render(
      <TicketBoardRequesterFilter
        mine
        onChange={() => {}}
        needsYou={{ count: 1, active: false, onSelect }}
        needsInput={{ count: 1, active: false, onSelect }}
        stalled={{ count: 2, active: true, onSelect }}
        compact
      />,
    );
    expect(screen.getByTestId("ticket-needs-you-filter")).toHaveAttribute("aria-pressed", "false");
    expect(screen.getByRole("button", { name: "Stalled (2)" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(screen.getByTestId("ticket-needs-input-filter")).toHaveAttribute(
      "aria-pressed",
      "false",
    );
    expect(screen.getByRole("button", { name: "All tickets" })).toHaveAttribute(
      "aria-pressed",
      "false",
    );
    expect(screen.getByRole("button", { name: "Your tickets" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
  });

  it("toggles Yours without leaving the view, and All tickets leaves it", () => {
    const onChange = vi.fn();
    const onShowAll = vi.fn();
    render(
      <TicketBoardRequesterFilter
        mine={false}
        onChange={onChange}
        stalled={{ count: 2, active: true, onSelect: () => {} }}
        onShowAll={onShowAll}
        compact
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Your tickets" }));
    expect(onChange).toHaveBeenCalledWith(true);
    expect(onShowAll).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "All tickets" }));
    expect(onShowAll).toHaveBeenCalledOnce();
    expect(onChange).toHaveBeenCalledOnce();
  });

  it("ignores another project's change", () => {
    window.localStorage.clear();
    render(
      <>
        <Header projectId="p1" />
        <Board projectId="p2" />
      </>,
    );
    act(() => fireEvent.click(screen.getByRole("button", { name: "Your tickets" })));
    expect(screen.getByTestId("board-mine")).toHaveTextContent("all");
  });

  it("shows Needs input (N) while a card waits on someone, or while it's the view", () => {
    const onSelect = vi.fn();
    const chip = (count: number, active: boolean) => (
      <TicketBoardRequesterFilter
        mine={false}
        onChange={() => {}}
        needsInput={{ count, active, onSelect }}
        compact
      />
    );
    const { rerender } = render(chip(0, false));
    expect(screen.queryByTestId("ticket-needs-input-filter")).toBeNull();
    // Picked, it stays visible at zero, for example once Yours leaves none of them.
    rerender(chip(0, true));
    expect(screen.getByTestId("ticket-needs-input-filter")).toHaveTextContent("Needs input (0)");
    rerender(chip(2, false));
    const shown = screen.getByTestId("ticket-needs-input-filter");
    expect(shown).toHaveTextContent("Needs input (2)");
    expect(shown).toHaveAttribute("aria-pressed", "false");
    fireEvent.click(shown);
    expect(onSelect).toHaveBeenCalledOnce();
  });

  it("shows Needs you (N) first, apart from Needs input; pressed as the view, a click leaves it", () => {
    const onSelect = vi.fn();
    const onShowAll = vi.fn();
    render(
      <TicketBoardRequesterFilter
        mine={false}
        onChange={() => {}}
        needsYou={{ count: 2, active: true, onSelect }}
        needsInput={{ count: 3, active: false, onSelect: () => {} }}
        onShowAll={onShowAll}
        compact
      />,
    );
    const needsYou = screen.getByTestId("ticket-needs-you-filter");
    expect(needsYou).toHaveTextContent("Needs you (2)");
    expect(needsYou).toHaveAttribute("aria-pressed", "true");
    expect(needsYou).toHaveAttribute("title", expect.stringContaining("a group you're in"));
    expect(screen.getByTestId("ticket-needs-input-filter")).toHaveTextContent("Needs input (3)");
    expect(screen.getByRole("button", { name: "All tickets" })).toHaveAttribute(
      "aria-pressed",
      "false",
    );
    const chips = screen.getAllByRole("button").map((button) => button.textContent);
    expect(chips.indexOf("Needs you (2)")).toBeLessThan(chips.indexOf("Needs input (3)"));
    fireEvent.click(needsYou);
    expect(onShowAll).toHaveBeenCalledOnce();
    expect(onSelect).not.toHaveBeenCalled();
  });
});
