import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import * as api from "@/lib/factoryApi";
import { ApiError } from "@/lib/sessionsApi";
import {
  getTrustedTicketActivityEvents,
  useFactoryTicketActivity,
  useLoadedTicketEvents,
} from "./useFactoryTicketActivity";

const push = vi.hoisted(() => ({ live: true, position: 100, removed: false }));
vi.mock("./useTicketActivityPush", () => ({ useTicketActivityPush: () => push }));

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  push.position = 100;
});

function event(position: number): api.TicketEvent {
  return {
    id: `event-${position}`,
    position,
    kind: "comment",
    user_id: null,
    session_id: null,
    payload: {},
    created_at: 1,
  };
}

function setup(newestFirst = true) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>
      <CapabilitiesProvider
        info={{
          ...FALLBACK_SERVER_INFO,
          ticket_activity_push: true,
          factory_ticket_events_newest_first: newestFirst,
        }}
      >
        {children}
      </CapabilitiesProvider>
    </QueryClientProvider>
  );
  return { client, wrapper };
}

it("reads ordinary activity pages and trusted windows without including untrusted events", () => {
  const data = {
    pages: [
      { data: [event(2)], next_cursor: null },
      { data: [event(1)], next_cursor: null, trusted: true },
      { data: [event(3)], next_cursor: null, trusted: false },
    ],
  };
  expect(getTrustedTicketActivityEvents(data)).toEqual([event(2), event(1)]);
  expect(getTrustedTicketActivityEvents(undefined)).toEqual([]);
  const { client, wrapper } = setup();
  client.setQueryData([...api.factoryKeys.ticket("project", "ticket"), "events", true], data);
  const { result } = renderHook(() => useLoadedTicketEvents("project", "ticket"), { wrapper });
  expect(result.current).toEqual([event(1), event(2)]);
});

it("only reads loaded event caches when the ticket's event prefix changes", () => {
  const { client, wrapper } = setup();
  const { result } = renderHook(() => useLoadedTicketEvents("project", "ticket"), { wrapper });
  const find = vi.spyOn(client.getQueryCache(), "findAll");
  act(() => {
    client.setQueryData([...api.factoryKeys.ticket("project", "other"), "events", true], {});
    client.setQueryData(api.factoryKeys.ticket("project", "ticket"), {});
  });
  expect(find).not.toHaveBeenCalled();
  act(() => {
    client.setQueryData([...api.factoryKeys.ticket("project", "ticket"), "events", true], {
      pages: [{ data: [event(1)], next_cursor: null }],
      pageParams: [null],
    });
  });
  expect(result.current).toEqual([event(1)]);
});

it.each([
  { newestFirst: true, backlog: 120 },
  { newestFirst: false, backlog: 120 },
  { newestFirst: true, backlog: 251 },
  { newestFirst: false, backlog: 251 },
])(
  "catches up at most four pages and resumes at the newest edge ($newestFirst, $backlog events)",
  async ({ newestFirst, backlog }) => {
    let newest = 100;
    const read = vi
      .spyOn(api, "listTicketEvents")
      .mockImplementation(async (_project, _ticket, after, _reverse, since) => {
        if (after === null && (since === undefined || since === 96))
          return { data: [event(100)], next_cursor: null };
        const start = Number(after ?? since) + 1;
        const end = Math.min(newest, start + 49);
        return {
          data: Array.from({ length: Math.max(0, end - start + 1) }, (_, index) =>
            event(start + index),
          ),
          next_cursor: end < newest ? String(end) : null,
        };
      });
    const { wrapper } = setup(newestFirst);
    const { result, rerender } = renderHook(
      () => useFactoryTicketActivity("project", "ticket", 100, 100),
      { wrapper },
    );
    await waitFor(() => expect(result.current.events).toEqual([event(100)]));
    read.mockClear();
    newest += backlog;
    push.position = newest;
    rerender();
    const fetched = Math.min(backlog, 200);
    await waitFor(() => expect(result.current.events).toHaveLength(1 + fetched));
    expect(read).toHaveBeenCalledTimes(Math.ceil(fetched / 50));
    expect(read.mock.calls.map((args) => args[2])).toEqual(
      [null, "150", "200", "250"].slice(0, Math.ceil(fetched / 50)),
    );
    const newer = () => (newestFirst ? result.current.oppositePage! : result.current);
    if (backlog > 200) {
      expect(newer().hasNextPage).toBe(true);
      await act(async () => {
        await newer().fetchNextPage();
      });
      await waitFor(() => expect(result.current.events).toHaveLength(251));
      await act(async () => {
        await newer().fetchNextPage();
      });
      await waitFor(() => expect(result.current.events).toHaveLength(252));
    }
    expect(result.current.events.map((entry) => entry.position)).toEqual(
      Array.from({ length: backlog + 1 }, (_, index) => 100 + index),
    );
    expect(newer().hasNextPage).toBe(false);
    read.mockClear();
    newest += 1;
    push.position = newest;
    rerender();
    await waitFor(() => expect(result.current.events.at(-1)?.position).toBe(newest));
    expect(read).toHaveBeenCalledTimes(1);
  },
);

// Access denial and a hidden/missing ticket must both stop window retries.
it.each([403, 404])("does not retry a refused event window (%s)", async (status) => {
  const read = vi
    .spyOn(api, "listTicketEvents")
    .mockRejectedValue(new ApiError("Refused", status, null));
  const { wrapper } = setup();
  const { result } = renderHook(() => useFactoryTicketActivity("project", "ticket", 100), {
    wrapper,
  });
  await waitFor(() => expect(result.current.isLoadError).toBe(true));
  expect(read).toHaveBeenCalledTimes(1);
});
