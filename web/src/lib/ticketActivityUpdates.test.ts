import { beforeEach, expect, it, vi } from "vitest";
import { getCachedServerInfo, type ServerInfo } from "./capabilities";
import { factorySettingsSocket, factoryUpdatesSocket } from "./sessionUpdatesSocket";
import { watchProjectSettings, watchTicketActivity } from "./ticketActivityUpdates";

vi.mock("./capabilities", () => ({
  getCachedServerInfo: vi.fn(() => ({ factory_project_settings_changes: true })),
}));

vi.mock("./sessionUpdatesSocket", () => ({
  factoryUpdatesSocket: {
    subscribe: vi.fn(() => vi.fn()),
    setWatchedTickets: vi.fn(),
    start: vi.fn(),
    stop: vi.fn(),
  },
  factorySettingsSocket: {
    subscribe: vi.fn(() => vi.fn()),
    start: vi.fn(),
    stop: vi.fn(),
    routesToProject: vi.fn(() => false),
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

it("keeps the settings connection open with no ticket watch while the route is a project", () => {
  vi.mocked(factorySettingsSocket.routesToProject).mockReturnValue(true);
  const stop = watchProjectSettings(vi.fn());
  expect(factorySettingsSocket.start).toHaveBeenCalledTimes(1);
  expect(factoryUpdatesSocket.setWatchedTickets).not.toHaveBeenCalled();
  stop();
  expect(factorySettingsSocket.stop).toHaveBeenCalledTimes(1);
  vi.mocked(factorySettingsSocket.routesToProject).mockReturnValue(false);
});

it("does not open the settings connection while the route is the root fallback", () => {
  vi.mocked(factorySettingsSocket.routesToProject).mockReturnValue(false);
  const stop = watchProjectSettings(vi.fn());
  expect(factorySettingsSocket.start).not.toHaveBeenCalled();
  stop();
  expect(factorySettingsSocket.stop).toHaveBeenCalledTimes(1);
});

it("does not open the settings connection when the server predates the settings capability", () => {
  vi.mocked(factorySettingsSocket.routesToProject).mockReturnValue(true);
  vi.mocked(getCachedServerInfo).mockReturnValue({ factory_project_updates: true } as ServerInfo);
  const stop = watchProjectSettings(vi.fn());
  expect(factorySettingsSocket.start).not.toHaveBeenCalled();
  stop();
  vi.mocked(getCachedServerInfo).mockReturnValue({ factory_project_settings_changes: true } as ServerInfo);
  vi.mocked(factorySettingsSocket.routesToProject).mockReturnValue(false);
});
