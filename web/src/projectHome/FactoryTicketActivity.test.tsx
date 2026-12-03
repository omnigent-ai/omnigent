import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { factoryKeys, listTicketEvents, markTicketSeen, type TicketEvent } from "@/lib/factoryApi";
import type * as FactoryApi from "@/lib/factoryApi";
import { FactoryTicketActivity, parseEventPosition } from "./FactoryTicketActivity";

vi.mock("@/lib/factoryApi", async (original) => ({
  ...(await original<typeof FactoryApi>()),
  listTicketEvents: vi.fn(),
  markTicketSeen: vi.fn(),
}));

const fetchEvents = vi.mocked(listTicketEvents);
const observers: {
  callback: IntersectionObserverCallback;
  root: Element | Document | null | undefined;
  margin: string | undefined;
  active: boolean;
}[] = [];
const clients: QueryClient[] = [];

function entry(position: number): TicketEvent {
  return {
    id: `event-${position}`,
    position,
    kind: "comment",
    user_id: "reader@example.test",
    session_id: null,
    payload: { text: `Comment ${position}` },
    created_at: 1,
  };
}

function open({ newest = true, search = "" } = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity } },
  });
  clients.push(client);
  return {
    client,
    ...render(
      <QueryClientProvider client={client}>
        <CapabilitiesProvider
          info={{ ...FALLBACK_SERVER_INFO, factory_ticket_events_newest_first: newest }}
        >
          <MemoryRouter initialEntries={[`/projects/Example?ticket=ticket${search}`]}>
            <div data-testid="activity-scroller" style={{ overflowY: "auto" }}>
              <FactoryTicketActivity projectId="project" ticketId="ticket" />
            </div>
          </MemoryRouter>
        </CapabilitiesProvider>
      </QueryClientProvider>,
    ),
  };
}

function intersect() {
  act(() => {
    const observer = observers.findLast((item) => item.active);
    expect(observer).toBeDefined();
    observer!.callback(
      [{ isIntersecting: true } as IntersectionObserverEntry],
      {} as IntersectionObserver,
    );
  });
}

beforeEach(() => {
  observers.length = 0;
  fetchEvents.mockReset();
  vi.mocked(markTicketSeen)
    .mockReset()
    .mockImplementation(async (_project, ticket, position) => ({
      ticket_id: ticket,
      seen_position: position,
    }));
  vi.stubGlobal(
    "IntersectionObserver",
    class {
      record: (typeof observers)[number];
      constructor(callback: IntersectionObserverCallback, options: IntersectionObserverInit) {
        this.record = { callback, root: options.root, margin: options.rootMargin, active: true };
        observers.push(this.record);
      }
      observe() {}
      disconnect() {
        this.record.active = false;
      }
      unobserve() {}
    },
  );
});

afterEach(() => {
  cleanup();
  clients.splice(0).forEach((client) => client.clear());
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("Factory activity paging", () => {
  it("marks only rendered events read and retains unread dots beyond a partial legacy page", async () => {
    let resolvePage!: (page: { data: TicketEvent[]; next_cursor: string | null }) => void;
    fetchEvents.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolvePage = resolve;
        }),
    );
    const { client } = open({ newest: false });
    client.setQueryData([...factoryKeys.board("project"), "lane", "open"], {
      pages: [
        { tickets: [{ id: "ticket", last_position: 9 }], unread: ["ticket"], next_cursor: null },
      ],
      pageParams: [null],
    });
    expect(markTicketSeen).not.toHaveBeenCalled();
    await act(async () => resolvePage({ data: [entry(0)], next_cursor: "0:cursor" }));
    await waitFor(() => expect(markTicketSeen).toHaveBeenCalledWith("project", "ticket", 0));
    expect(
      client.getQueryData<{ pages: { unread: string[] }[] }>([
        ...factoryKeys.board("project"),
        "lane",
        "open",
      ])?.pages[0].unread,
    ).toEqual(["ticket"]);
  });

  it("starts on the newest page and prepends an earlier page in time order", async () => {
    fetchEvents
      .mockResolvedValueOnce({ data: [entry(5), entry(4)], next_cursor: "4:cursor" })
      .mockResolvedValueOnce({ data: [entry(3), entry(2)], next_cursor: "2:cursor" });
    open();
    await screen.findByText("Comment 5");
    expect(
      screen.getAllByTestId("factory-ticket-event").map((item) => item.dataset.ticketEventPosition),
    ).toEqual(["4", "5"]);
    expect(fetchEvents).toHaveBeenNthCalledWith(1, "project", "ticket", null, true);
    expect(observers.at(-1)?.root).toBe(screen.getByTestId("activity-scroller"));
    expect(observers.at(-1)?.margin).toBe("200px");
    intersect();
    await screen.findByText("Comment 2");
    expect(fetchEvents).toHaveBeenNthCalledWith(2, "project", "ticket", "4:cursor", true);
    expect(
      screen.getAllByTestId("factory-ticket-event").map((item) => item.dataset.ticketEventPosition),
    ).toEqual(["2", "3", "4", "5"]);
    expect(screen.queryByText("Show newer activity")).not.toBeInTheDocument();
  });

  it("requires another scroll between automatic pages and stops at the end", async () => {
    fetchEvents
      .mockResolvedValueOnce({ data: [entry(3)], next_cursor: "3:cursor" })
      .mockResolvedValueOnce({ data: [entry(2)], next_cursor: "2:cursor" })
      .mockResolvedValueOnce({ data: [entry(1)], next_cursor: null });
    open();
    await screen.findByText("Comment 3");
    intersect();
    await screen.findByText("Comment 2");
    expect(fetchEvents).toHaveBeenCalledTimes(2);
    fireEvent.scroll(screen.getByTestId("activity-scroller"));
    await waitFor(() => expect(observers.some((item) => item.active)).toBe(true));
    intersect();
    await screen.findByText("Comment 1");
    expect(fetchEvents).toHaveBeenCalledTimes(3);
    expect(screen.queryByRole("button", { name: "Load earlier activity" })).not.toBeInTheDocument();
  });

  it("pauses on page failure, keeps loaded comments and retries only on request", async () => {
    fetchEvents
      .mockResolvedValueOnce({ data: [entry(3)], next_cursor: "3:cursor" })
      .mockRejectedValueOnce(new Error("page unavailable"))
      .mockResolvedValueOnce({ data: [entry(2)], next_cursor: null });
    open();
    await screen.findByText("Comment 3");
    intersect();
    await screen.findByRole("alert");
    expect(screen.getByText("Comment 3")).toBeInTheDocument();
    fireEvent.scroll(screen.getByTestId("activity-scroller"));
    expect(fetchEvents).toHaveBeenCalledTimes(2);
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await screen.findByText("Comment 2");
    expect(fetchEvents).toHaveBeenCalledTimes(3);
  });

  it("loads a page when the accessible paging control receives focus", async () => {
    fetchEvents
      .mockResolvedValueOnce({ data: [entry(2)], next_cursor: "2:cursor" })
      .mockResolvedValueOnce({ data: [entry(1)], next_cursor: null });
    open();
    await screen.findByText("Comment 2");
    fireEvent.focus(screen.getByRole("button", { name: "Load earlier activity" }));
    await screen.findByText("Comment 1");
    expect(fetchEvents).toHaveBeenCalledTimes(2);
  });

  it("falls back to forward cursors when the server lacks reverse paging", async () => {
    fetchEvents
      .mockResolvedValueOnce({ data: [entry(0)], next_cursor: "0:cursor" })
      .mockResolvedValueOnce({ data: [entry(1)], next_cursor: null });
    open({ newest: false });
    await screen.findByText("Comment 0");
    fireEvent.click(screen.getByRole("button", { name: "Load more activity" }));
    await screen.findByText("Comment 1");
    expect(fetchEvents).toHaveBeenNthCalledWith(2, "project", "ticket", "0:cursor", false);
    expect(
      screen.getAllByTestId("factory-ticket-event").map((item) => item.dataset.ticketEventPosition),
    ).toEqual(["0", "1"]);
  });

  it.each([true, false])("loads a linked event and scrolls to it (reverse=%s)", async (newest) => {
    fetchEvents
      .mockResolvedValueOnce({ data: [entry(newest ? 4 : 0)], next_cursor: "cursor" })
      .mockResolvedValueOnce({ data: [entry(2)], next_cursor: null });
    const scroll = vi.spyOn(Element.prototype, "scrollIntoView");
    open({ newest, search: "&event=2" });
    await screen.findByText("Comment 2");
    await waitFor(() => expect(scroll).toHaveBeenCalledOnce());
    expect(screen.getByText("Comment 2").closest("li")).toHaveAttribute("aria-current", "true");
  });

  it("does not fetch older pages for an event beyond the newest item", async () => {
    fetchEvents.mockResolvedValueOnce({ data: [entry(4)], next_cursor: "4:cursor" });
    open({ search: "&event=99" });
    await screen.findByText("This activity item is unavailable.");
    expect(fetchEvents).toHaveBeenCalledTimes(1);
  });
});

it.each(["", "-1", "1.2", "Infinity", "2147483648", "9007199254740992", null])(
  "rejects invalid event positions: %s",
  (value) => {
    expect(parseEventPosition(value)).toBeNull();
  },
);

it.each(["0", "42", "2147483647"])("accepts a bounded event position: %s", (value) => {
  expect(parseEventPosition(value)).toBe(Number(value));
});
