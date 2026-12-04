import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "@testing-library/react";
import { Fragment, useRef, type ReactElement } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ProjectTicket, TicketEvent } from "@/lib/projectTicketsApi";
import { useTicketAsk } from "./useTicketAsk";
import { useTicketSeen } from "./useTicketSeen";

vi.mock(import("@/lib/projectTicketsApi"), async (importOriginal) => ({
  ...(await importOriginal()),
  markTicketSeen: vi.fn((_projectId: string, _ticketId: string, seenPosition: number) =>
    Promise.resolve({ viewer_seen_position: seenPosition }),
  ),
}));

const comment = (position: number): TicketEvent => ({
  id: `event-${position}`,
  ticket_id: "ticket-1",
  position,
  kind: "comment",
  user_id: "member@example.com",
  session_id: null,
  agent_id: null,
  payload: { text: `Comment ${position}` },
  created_at: 0,
});

function NewActivity({ events }: { events: TicketEvent[] }) {
  const ticket = {
    id: "ticket-1",
    first_new_position: 2,
    viewer_seen_position: 1,
  } as ProjectTicket;
  const { dividerPosition, dividerRef } = useTicketSeen({
    projectId: "project-1",
    ticket,
    events,
    hasNextPage: false,
    isFetching: false,
    fetchNextPage: () => undefined,
  });
  return (
    <ol>
      {events.map((event) => (
        <Fragment key={event.id}>
          {event.position === dividerPosition && <li ref={dividerRef}>New</li>}
          <li>{String(event.payload.text)}</li>
        </Fragment>
      ))}
    </ol>
  );
}

function AskedActivity({ events }: { events: TicketEvent[] }) {
  const containerRef = useRef<HTMLOListElement>(null);
  useTicketAsk({
    askPosition: 1,
    events,
    hasNextPage: false,
    isFetching: false,
    fetchNextPage: () => undefined,
    containerRef,
  });
  return (
    <ol ref={containerRef}>
      {events.map((event) => (
        <li key={event.id} data-ticket-event-position={event.position}>
          {String(event.payload.text)}
        </li>
      ))}
    </ol>
  );
}

function renderWithClient(ui: ReactElement) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(<QueryClientProvider client={client}>{ui}</QueryClientProvider>);
  return {
    rerender: (next: ReactElement) =>
      view.rerender(<QueryClientProvider client={client}>{next}</QueryClientProvider>),
  };
}

afterEach(() => {
  vi.restoreAllMocks();
});

// A smooth scroll passes the earlier-activity loader at the top of the list; the page it loads
// above then leaves the scroll far short of its target. These jumps on open are direct.
describe("the jump a ticket makes when it opens", () => {
  it("goes straight to the first new activity, once", () => {
    const scrollIntoView = vi.spyOn(Element.prototype, "scrollIntoView");
    const events = [0, 1, 2, 3].map(comment);
    const { rerender } = renderWithClient(<NewActivity events={events} />);

    expect(scrollIntoView).toHaveBeenCalledTimes(1);
    expect(scrollIntoView.mock.contexts[0]).toHaveTextContent("New");
    expect(scrollIntoView).toHaveBeenCalledWith({ block: "start" });

    rerender(<NewActivity events={[...events, comment(4)]} />);
    expect(scrollIntoView).toHaveBeenCalledTimes(1);
  });

  it("goes straight to the question it was opened for", () => {
    const scrollIntoView = vi.spyOn(Element.prototype, "scrollIntoView");
    renderWithClient(<AskedActivity events={[0, 1, 2].map(comment)} />);

    expect(scrollIntoView).toHaveBeenCalledTimes(1);
    expect(scrollIntoView.mock.contexts[0]).toHaveTextContent("Comment 1");
    expect(scrollIntoView).toHaveBeenCalledWith({ block: "center" });
  });
});
