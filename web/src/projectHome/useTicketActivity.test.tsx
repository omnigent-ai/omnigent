import type { ReactNode } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type * as capabilities from "@/lib/CapabilitiesContext";
import * as api from "@/lib/projectTicketsApi";
import type { EventPage, TicketEvent } from "@/lib/projectTicketsApi";
import { useTicketActivity } from "./useProjectTickets";

vi.mock("@/lib/projectTicketsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof api>()),
  listTicketEvents: vi.fn(),
}));

let readsBackwards = true;
vi.mock("@/lib/CapabilitiesContext", async (importOriginal) => ({
  ...(await importOriginal<typeof capabilities>()),
  useServerInfo: () => ({ project_ticket_events_before: readsBackwards }),
}));

// The server's activity: positions 0, 1, 2, ... read 50 at a time, as the real route does.
let history: TicketEvent[] = [];

function addEvents(count: number) {
  const start = history.length;
  for (let position = start; position < start + count; position += 1)
    history.push({ id: `e${position}`, position, kind: "comment", payload: {} } as TicketEvent);
}

function serve(after: number, before?: number): EventPage {
  if (before !== undefined) {
    const older = history.filter((event) => event.position < before);
    const data = older.slice(-50);
    return { data, has_more: older.length > 50, last_position: data.at(-1)?.position ?? after };
  }
  const newer = history.filter((event) => event.position > after);
  const data = newer.slice(0, 50);
  return { data, has_more: newer.length > 50, last_position: data.at(-1)?.position ?? after };
}

function renderActivity() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return renderHook(() => useTicketActivity("project", "ticket"), { wrapper });
}

interface Activity {
  current: ReturnType<typeof useTicketActivity>;
}

/** Loads page after page, reading each page's own result, since renders land a tick later. */
async function loadEveryPage(result: Activity, pages = Number.POSITIVE_INFINITY) {
  await waitFor(() => expect(result.current.isSuccess).toBe(true));
  const loadMore = async (left: number, more: boolean): Promise<void> => {
    if (left === 0 || !more) return;
    const next = await act(() => result.current.fetchNextPage());
    await loadMore(left - 1, next.hasNextPage);
  };
  await loadMore(pages, result.current.hasNextPage);
}

/** The event positions shown once the latest result has rendered. */
async function expectPositions(result: Activity, expected: number[]) {
  await waitFor(() => expect(positions(result.current.events)).toEqual(expected));
}

function positions(events: TicketEvent[]) {
  return events.map((event) => event.position);
}

function range(from: number, to: number) {
  return Array.from({ length: to - from }, (_, index) => from + index);
}

beforeEach(() => {
  readsBackwards = true;
  history = [];
  addEvents(130);
  vi.mocked(api.listTicketEvents).mockReset();
  vi.mocked(api.listTicketEvents).mockImplementation(
    async (_project, _ticket, after = -1, _kind, before) => serve(after, before),
  );
});

describe("useTicketActivity refresh", () => {
  it("reads only the new events, with three pages loaded", async () => {
    const { result } = renderActivity();
    await loadEveryPage(result);
    await expectPositions(result, range(0, 130));
    vi.mocked(api.listTicketEvents).mockClear();

    addEvents(2);
    await act(() => result.current.refetch());

    expect(api.listTicketEvents).toHaveBeenCalledOnce();
    expect(api.listTicketEvents).toHaveBeenCalledWith("project", "ticket", 129);
    await expectPositions(result, range(0, 132));
    expect(result.current.complete).toBe(true);

    // Nothing new: still one request, and the same events.
    vi.mocked(api.listTicketEvents).mockClear();
    await act(() => result.current.refetch());
    expect(api.listTicketEvents).toHaveBeenCalledOnce();
    await expectPositions(result, range(0, 132));
  });

  it("reads the newest page again when too much is new to catch up on", async () => {
    const { result } = renderActivity();
    await loadEveryPage(result);
    addEvents(250);
    await act(() => result.current.refetch());
    // Three fresh pages from the newest back, with no gap below the newest.
    await expectPositions(result, range(230, 380));
    expect(api.listTicketEvents).toHaveBeenCalledWith(
      "project",
      "ticket",
      -1,
      undefined,
      api.TICKET_LATEST_POSITION,
    );
  });

  it("on a server that reads forwards, adds new events after the last page", async () => {
    readsBackwards = false;
    const { result } = renderActivity();
    await loadEveryPage(result);
    await expectPositions(result, range(0, 130));
    vi.mocked(api.listTicketEvents).mockClear();

    addEvents(2);
    await act(() => result.current.refetch());

    expect(api.listTicketEvents).toHaveBeenCalledOnce();
    expect(api.listTicketEvents).toHaveBeenCalledWith("project", "ticket", 129);
    await expectPositions(result, range(0, 132));
  });

  it("on a server that reads forwards, reads nothing before the reader reaches the end", async () => {
    readsBackwards = false;
    const { result } = renderActivity();
    await loadEveryPage(result, 1);
    await expectPositions(result, range(0, 100));
    vi.mocked(api.listTicketEvents).mockClear();

    addEvents(2);
    await act(() => result.current.refetch());

    expect(api.listTicketEvents).not.toHaveBeenCalled();
    await waitFor(() => expect(result.current.hasNextPage).toBe(true));
    await expectPositions(result, range(0, 100));
  });
});
