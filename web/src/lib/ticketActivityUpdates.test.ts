import { beforeEach, expect, it, vi } from "vitest";
import { factoryUpdatesSocket } from "./sessionUpdatesSocket";
import { watchTicketActivity } from "./ticketActivityUpdates";

vi.mock("./sessionUpdatesSocket", () => ({
  factoryUpdatesSocket: {
    subscribe: vi.fn(() => vi.fn()),
    setWatchedTickets: vi.fn(),
    start: vi.fn(),
    stop: vi.fn(),
  },
  setFactoryUpdatesProject: vi.fn(),
}));

beforeEach(() => {
  vi.clearAllMocks();
});

it("disposes each ticket subscription once without removing another viewer's watch", () => {
  const ticket = { project_id: "project", ticket_id: "ticket" };
  const first = watchTicketActivity(ticket, vi.fn());
  expect(factoryUpdatesSocket.setWatchedTickets).toHaveBeenLastCalledWith([ticket], {
    force: true,
  });
  const second = watchTicketActivity(ticket, vi.fn());
  expect(factoryUpdatesSocket.setWatchedTickets).toHaveBeenLastCalledWith([ticket], {
    force: true,
  });
  first();
  expect(factoryUpdatesSocket.setWatchedTickets).toHaveBeenLastCalledWith([ticket]);
  const calls = vi.mocked(factoryUpdatesSocket.setWatchedTickets).mock.calls.length;
  first();
  expect(factoryUpdatesSocket.setWatchedTickets).toHaveBeenCalledTimes(calls);
  second();
  expect(factoryUpdatesSocket.setWatchedTickets).toHaveBeenLastCalledWith([]);
});
