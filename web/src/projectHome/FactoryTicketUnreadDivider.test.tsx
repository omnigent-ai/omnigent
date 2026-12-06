import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { TicketReadState } from "@/lib/factoryApi";
import { FactoryTicketUnreadDivider, getFirstUnreadPosition } from "./FactoryTicketUnreadDivider";

function renderDivider(firstUnreadPosition: number | null, eventPosition: number) {
  return render(
    <ol>
      <FactoryTicketUnreadDivider
        firstUnreadPosition={firstUnreadPosition}
        eventPosition={eventPosition}
      />
    </ol>,
  );
}

describe("FactoryTicketUnreadDivider", () => {
  it("labels the exact loaded first-unread boundary", () => {
    renderDivider(7, 7);

    expect(screen.getByLabelText("Unread activity begins")).toHaveTextContent("Unread");
    expect(screen.getAllByTestId("factory-ticket-unread-divider")).toHaveLength(1);
    expect(document.querySelectorAll('[data-slot="separator"]')).toHaveLength(2);
  });

  it.each([
    [null, 7],
    [7, 6],
    [7, 8],
  ])("does not guess a boundary from marker %s before event %s", (boundary, event) => {
    renderDivider(boundary, event);

    expect(screen.queryByText("Unread")).not.toBeInTheDocument();
  });
});

describe("getFirstUnreadPosition", () => {
  const readState = (overrides: Partial<TicketReadState> = {}): TicketReadState => ({
    ticket_id: "ticket",
    last_position: 9,
    seen_position: 4,
    unread: true,
    ...overrides,
  });

  it("uses the event immediately after the retained marker", () => {
    expect(getFirstUnreadPosition(readState())).toBe(5);
  });

  it.each([
    ["no loaded row", undefined],
    ["no retained marker", readState({ seen_position: null })],
    ["a read ticket", readState({ unread: false })],
    ["a marker at the latest event", readState({ seen_position: 9 })],
  ])("does not invent a boundary for %s", (_scenario, state) => {
    expect(getFirstUnreadPosition(state)).toBeNull();
  });
});
