import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it } from "vitest";
import type { Ticket } from "@/lib/factoryApi";
import { TicketCardRelationsProvider, TicketCards } from "./FactoryTicketCards";

afterEach(cleanup);

function ticket(id: string, overrides: Partial<Ticket> = {}): Ticket {
  return {
    id,
    title: `Ticket ${id}`,
    description: "",
    stage_id: "open",
    labels: [],
    latest_update: null,
    requested_by: null,
    comment_count: 0,
    last_position: 0,
    updated_at: 1_700_000_000,
    related_ids: [],
    ...overrides,
  };
}

function renderCards(tickets: Ticket[]) {
  render(
    <MemoryRouter>
      <TicketCards
        tickets={tickets}
        unread={[]}
        selectedTicketId={null}
        emptyLabel="Nothing new right now."
      />
    </MemoryRouter>,
  );
}

describe("TicketCards", () => {
  it("shows list labels, compact approval SHAs, and requester fallbacks", () => {
    renderCards([
      ticket("one", {
        title: "Prepare the release",
        labels: [
          { key: "kind", value: "ux" },
          { key: "approved", value: "1234567890abcdef1234567890abcdef12345678" },
        ],
        requested_by: "github:octocat",
        comment_count: 2,
      }),
    ]);

    const card = screen.getByRole("link", { name: "Open ticket: Prepare the release" });
    expect(within(card).getByText("kind: ux")).toBeVisible();
    expect(within(card).getByText("approved: 1234567")).toHaveAttribute(
      "title",
      "approved: 1234567890abcdef1234567890abcdef12345678",
    );
    expect(within(card).getByText("GitHub: octocat")).toBeVisible();
    expect(within(card).getByText("2 comments")).toBeVisible();
  });

  it("highlights related cards on both hover and keyboard focus", () => {
    render(
      <MemoryRouter>
        <TicketCardRelationsProvider>
          <TicketCards
            tickets={[ticket("one", { title: "Parent ticket", related_ids: ["two"] })]}
            unread={[]}
            selectedTicketId={null}
            emptyLabel="No parent"
          />
          <TicketCards
            tickets={[ticket("two", { title: "Related ticket" })]}
            unread={[]}
            selectedTicketId={null}
            emptyLabel="No relation"
          />
        </TicketCardRelationsProvider>
      </MemoryRouter>,
    );
    const parent = screen.getByRole("link", { name: "Open ticket: Parent ticket" });
    const related = screen.getByRole("link", { name: "Open ticket: Related ticket" });

    fireEvent.mouseEnter(parent);
    expect(related).toHaveAttribute("data-related-highlight", "true");
    fireEvent.mouseLeave(parent);
    expect(related).not.toHaveAttribute("data-related-highlight");

    fireEvent.focus(parent);
    expect(related).toHaveAttribute("data-related-highlight", "true");
    fireEvent.blur(parent);
    expect(related).not.toHaveAttribute("data-related-highlight");
  });

  it("keeps an explicit empty label and optional lane action", () => {
    render(
      <MemoryRouter>
        <TicketCards
          tickets={[]}
          unread={[]}
          selectedTicketId={null}
          emptyLabel="Nothing new right now."
          emptyAction={<button type="button">New ticket</button>}
        />
      </MemoryRouter>,
    );
    expect(screen.getByText("Nothing new right now.")).toBeVisible();
    expect(screen.getByRole("button", { name: "New ticket" })).toBeVisible();
  });
});
