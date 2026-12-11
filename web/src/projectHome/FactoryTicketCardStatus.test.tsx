// Guards that a stalled card shows its stall note and one Wake comment to the Lead, and a moving card shows neither.
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import type { Ticket, TicketCardStatus } from "@/lib/factoryApi";
import { LEAD_IDENTITY_ID } from "@/lib/factoryApi";
import { CardStatusProvider } from "./FactoryTicketCardStatus";
import { TicketCard } from "./FactoryTicketCards";

const nowSeconds = () => Math.floor(Date.now() / 1000);

function cardWith(stall: TicketCardStatus["stall"], agents: TicketCardStatus["agents"] = []) {
  const status: TicketCardStatus = {
    observed_at: nowSeconds(),
    wait: null,
    agents,
    agents_total: agents?.length ?? 0,
    agents_total_capped: false,
    stall,
  };
  return {
    id: "ticket-stuck",
    number: 14,
    title: "Inbox filter by project",
    description: "",
    stage_id: "in_progress",
    labels: [],
    latest_update: null,
    requested_by: null,
    comment_count: 0,
    last_position: 0,
    updated_at: nowSeconds(),
    card_status: status,
  } as Ticket;
}

/** Answers the board's two reads the card makes, and records every comment it posts. */
function stubNetwork() {
  const comments: { url: string; text: string }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/identities")) {
        return Response.json({
          data: [{ id: LEAD_IDENTITY_ID, name: "Lead", router: true }],
          router_identity_id: null,
        });
      }
      if (url.includes("/comments") && init?.method === "POST") {
        comments.push({ url, text: JSON.parse(String(init.body)).text });
        return Response.json({ ticket: {}, comment: {} });
      }
      return new Response("not stubbed", { status: 500 });
    }),
  );
  return comments;
}

function renderCard(ticket: Ticket) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <CardStatusProvider projectId="project" enabled visible>
          <ul>
            <TicketCard ticket={ticket} unread={false} cancelled={false} selected={false} />
          </ul>
        </CardStatusProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("ticket card stall note", () => {
  it("shows the stall note and sends one Wake comment to the Lead", async () => {
    const comments = stubNetwork();
    renderCard(cardWith({ idle_since: nowSeconds() - 2 * 3600, after_s: 1800 }));
    expect(screen.getByText("Stalled · no one on this for 2h")).toBeInTheDocument();
    // Wake waits for the router's name, so the comment mentions the role that exists.
    const wake = await screen.findByRole("button", { name: "Wake the Lead" });
    await waitFor(() => expect(wake).toBeEnabled());
    fireEvent.click(wake);
    fireEvent.click(wake);
    expect(await screen.findByText("Wake sent to the Lead")).toBeInTheDocument();
    await waitFor(() => expect(comments).toHaveLength(1));
    expect(comments[0]).toEqual({
      url: expect.stringContaining("/tickets/ticket-stuck/comments"),
      text: "@Lead Wake from the board: this ticket has had no one on it for 2h. Please find out why and get it moving.",
    });
  });

  it("shows neither the note nor Wake on a card that is moving again", () => {
    const comments = stubNetwork();
    renderCard(cardWith({ idle_since: nowSeconds() - 5 * 60, after_s: 1800 }));
    expect(screen.queryByText(/Stalled ·/)).toBeNull();
    expect(screen.queryByRole("button", { name: "Wake the Lead" })).toBeNull();
    expect(comments).toHaveLength(0);
  });

  it("shows no note while a linked agent is still running", () => {
    stubNetwork();
    const agent = {
      session_id: "session-1",
      name: "Builder",
      state: "running",
      last_update: nowSeconds() - 2 * 3600,
      raised_ask: false,
      can_respond: false,
    };
    renderCard(cardWith({ idle_since: nowSeconds() - 2 * 3600, after_s: 1800 }, [agent]));
    expect(screen.queryByText(/Stalled ·/)).toBeNull();
  });
});
