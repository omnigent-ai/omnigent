import { beforeEach, expect, it, vi } from "vitest";
import { sessionUpdatesSocket } from "./sessionUpdatesSocket";
import { watchTicketActivity } from "./ticketActivityUpdates";

vi.mock("./sessionUpdatesSocket", () => ({
  sessionUpdatesSocket: { subscribe: vi.fn(() => vi.fn()), setWatchedTickets: vi.fn() },
}));

beforeEach(() => {
  vi.clearAllMocks();
});

it("disposes each ticket subscription once without removing another viewer's watch", () => {
  const ticket = { project_id: "project", ticket_id: "ticket" };
  const first = watchTicketActivity(ticket, vi.fn());
  expect(sessionUpdatesSocket.setWatchedTickets).toHaveBeenLastCalledWith([ticket], {
    force: true,
  });
  const second = watchTicketActivity(ticket, vi.fn());
  expect(sessionUpdatesSocket.setWatchedTickets).toHaveBeenLastCalledWith([ticket], {
    force: true,
  });
  first();
  expect(sessionUpdatesSocket.setWatchedTickets).toHaveBeenLastCalledWith([ticket]);
  const calls = vi.mocked(sessionUpdatesSocket.setWatchedTickets).mock.calls.length;
  first();
  expect(sessionUpdatesSocket.setWatchedTickets).toHaveBeenCalledTimes(calls);
  second();
  expect(sessionUpdatesSocket.setWatchedTickets).toHaveBeenLastCalledWith([]);
});
