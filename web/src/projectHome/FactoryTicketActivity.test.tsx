import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import {
  QueryClient,
  QueryClientProvider,
  QueryObserver,
  InfiniteQueryObserver,
  type InfiniteData,
} from "@tanstack/react-query";
import { Link, MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import {
  factoryKeys,
  listIdentities,
  listTicketEvents,
  markTicketSeen,
  type TicketEvent,
  type TicketReadState,
} from "@/lib/factoryApi";
import type * as FactoryApi from "@/lib/factoryApi";
import { watchTicketActivity } from "@/lib/ticketActivityUpdates";
import { sessionUpdatesSocket, type SessionUpdatesFrame } from "@/lib/sessionUpdatesSocket";
import { FactoryTicketActivity, parseEventPosition } from "./FactoryTicketActivity";
import type { LanePage } from "./FactoryTicketBoard";
import { useInitialUnreadPosition } from "./FactoryTicketUnreadDivider";

vi.mock("@/lib/factoryApi", async (original) => ({
  ...(await original<typeof FactoryApi>()),
  listTicketEvents: vi.fn(),
  markTicketSeen: vi.fn(),
  listIdentities: vi.fn(),
}));

vi.mock("@/lib/ticketActivityUpdates", () => ({ watchTicketActivity: vi.fn() }));
let pushFrame: ((frame: SessionUpdatesFrame) => void) | undefined;

function acknowledge(position: number) {
  pushFrame?.({ type: "ticket_activity", project_id: "project", ticket_id: "ticket", position });
}

const fetchEvents = vi.mocked(listTicketEvents);
const observers: {
  callback: IntersectionObserverCallback;
  root: Element | Document | null | undefined;
  margin: string | undefined;
  active: boolean;
}[] = [];
const clients: QueryClient[] = [];

function ActivityWithCapturedBoundary({
  projectId,
  ticketId,
  lastPosition,
  viewerId,
  paused,
}: {
  projectId: string;
  ticketId: string;
  lastPosition: number;
  viewerId: string | null;
  paused: boolean;
}) {
  const firstUnreadPosition = useInitialUnreadPosition(projectId, ticketId, viewerId, paused);
  if (paused) return null;
  return (
    <FactoryTicketActivity
      projectId={projectId}
      ticketId={ticketId}
      lastPosition={lastPosition}
      firstUnreadPosition={firstUnreadPosition}
      viewerId={viewerId}
    />
  );
}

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

/** A project whose Engineer role writes from the session eng-1. */
const ROLES = {
  object: "list" as const,
  data: [
    {
      id: "b".repeat(32),
      name: "Engineer",
      is_lead: false,
      instructions: "",
      session_overrides: {},
      active_session_id: "eng-1",
      created_by_session_id: null,
      router: false,
      retired: null,
    },
  ],
  next_cursor: null,
  router_identity_id: null,
};

/** An entry at *position* of *kind*, by a person or, with *session*, an agent session. */
function activity(
  position: number,
  kind: string,
  payload: Record<string, unknown>,
  by: { user?: string; session?: string } = { user: "owner@example.test" },
): TicketEvent {
  return {
    id: `event-${position}`,
    position,
    kind,
    user_id: by.user ?? null,
    session_id: by.session ?? null,
    payload,
    created_at: 1,
  };
}

function open({
  newest = true,
  search = "",
  push = false,
  lastPosition = 10,
  queryClient,
  viewerId = null,
  paused = false,
  readState: initialReadState,
}: {
  newest?: boolean;
  search?: string;
  push?: boolean;
  lastPosition?: number;
  queryClient?: QueryClient;
  viewerId?: string | null;
  paused?: boolean;
  readState?: TicketReadState;
} = {}) {
  const client =
    queryClient ??
    new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: Infinity } },
    });
  clients.push(client);
  if (initialReadState !== undefined) cacheReadState(client, initialReadState);
  let activityProps = { projectId: "project", ticketId: "ticket", viewerId, paused };
  const view = () => (
    <QueryClientProvider client={client}>
      <CapabilitiesProvider
        info={{
          ...FALLBACK_SERVER_INFO,
          factory_ticket_events_newest_first: newest,
          ticket_activity_push: push,
        }}
      >
        <MemoryRouter initialEntries={[`/projects/Example?ticket=ticket${search}`]}>
          <Link to="?ticket=ticket&event=2">Jump to event 2</Link>
          <Link to="?ticket=ticket&event=3">Jump to event 3</Link>
          <div data-testid="activity-scroller" style={{ overflowY: "auto" }}>
            <ActivityWithCapturedBoundary
              projectId={activityProps.projectId}
              ticketId={activityProps.ticketId}
              lastPosition={lastPosition}
              viewerId={activityProps.viewerId}
              paused={activityProps.paused}
            />
          </div>
        </MemoryRouter>
      </CapabilitiesProvider>
    </QueryClientProvider>
  );
  const result = render(view());
  return {
    client,
    ...result,
    rerenderActivity(next: Partial<typeof activityProps>) {
      activityProps = { ...activityProps, ...next };
      result.rerender(view());
    },
  };
}

function readState(
  seenPosition: number | null,
  lastPosition: number,
  ticketId = "ticket",
): TicketReadState {
  return {
    ticket_id: ticketId,
    seen_position: seenPosition,
    last_position: lastPosition,
    unread: seenPosition === null || seenPosition < lastPosition,
  };
}

function cacheReadState(
  client: QueryClient,
  state: TicketReadState,
  projectId = "project",
  laneId = "open",
  updatedAt?: number,
) {
  client.setQueryData(
    [...factoryKeys.board(projectId), "lane", laneId],
    {
      pages: [{ tickets: [], readState: [state], unread: [], next_cursor: null }],
      pageParams: [null],
    },
    updatedAt === undefined ? undefined : { updatedAt },
  );
}

function expectDividerBefore(position: number) {
  const divider = screen.getByTestId("factory-ticket-unread-divider");
  expect(divider.nextElementSibling).toHaveAttribute(
    "data-ticket-event-position",
    String(position),
  );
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
  vi.mocked(listIdentities).mockResolvedValue(ROLES);
  pushFrame = undefined;
  vi.mocked(watchTicketActivity).mockImplementation((_ticket, listener) => {
    pushFrame = listener;
    return () => {
      pushFrame = undefined;
    };
  });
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
  vi.useRealTimers();
});

describe("Factory activity paging", () => {
  it.each([false, true])(
    "refreshes cached activity immediately before push is live (%s)",
    async (push) => {
      const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      const key = [...factoryKeys.ticket("project", "ticket"), "events", true];
      const older = { data: [entry(1), entry(0)], next_cursor: null };
      client.setQueryData(key, {
        pages: [{ data: [entry(3), entry(2)], next_cursor: "older" }, older],
        pageParams: [null, "older"],
      });
      fetchEvents.mockResolvedValue({
        data: push ? [entry(4)] : [entry(4), entry(3)],
        next_cursor: push ? null : "overlap",
      });
      open({ queryClient: client, push });
      await screen.findByText("Comment 4");
      expect(fetchEvents).toHaveBeenCalledTimes(1);
      if (push) expect(fetchEvents).toHaveBeenCalledWith("project", "ticket", null, false, 3);
      expect(screen.getByText("Comment 0")).toBeInTheDocument();
      expect(client.getQueryData<{ pages: unknown[] }>(key)?.pages[1]).toBe(older);
    },
  );

  it("catches a push after a stale in-flight read settles without a fast no-progress loop", async () => {
    vi.useFakeTimers();
    let finishOld!: (page: { data: TicketEvent[]; next_cursor: null }) => void;
    fetchEvents
      .mockResolvedValueOnce({ data: [entry(1)], next_cursor: null })
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finishOld = resolve;
          }),
      )
      .mockResolvedValueOnce({ data: [entry(2)], next_cursor: null })
      .mockResolvedValue({ data: [], next_cursor: null });
    const { client } = open({ push: true });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10);
    });
    act(() => acknowledge(1));
    let refresh!: Promise<void>;
    act(() => {
      refresh = client.invalidateQueries({ queryKey: factoryKeys.ticket("project", "ticket") });
    });
    act(() => acknowledge(2));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
    });
    expect(fetchEvents).toHaveBeenCalledTimes(2);
    await act(async () => {
      finishOld({ data: [], next_cursor: null });
      await refresh;
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
    });
    expect(screen.getByText("Comment 2")).toBeInTheDocument();
    expect(fetchEvents).toHaveBeenCalledTimes(3);
    act(() => acknowledge(3));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1000);
    });
    expect(fetchEvents).toHaveBeenCalledTimes(4);
  });

  it("falls back after disconnect or subscription handoff until a new acknowledgement", async () => {
    vi.useFakeTimers();
    let connected = true;
    let status!: () => void;
    vi.spyOn(sessionUpdatesSocket, "isConnected").mockImplementation(() => connected);
    vi.spyOn(sessionUpdatesSocket, "subscribeStatus").mockImplementation((listener) => {
      status = listener;
      return () => {};
    });
    fetchEvents.mockResolvedValue({ data: [entry(1)], next_cursor: null });
    open({ push: true });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10);
    });
    act(() => acknowledge(1));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(15000);
    });
    expect(fetchEvents).toHaveBeenCalledTimes(1);
    expect(screen.getByText("Comment 1")).toBeInTheDocument();
    act(() => {
      connected = false;
      status();
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5100);
    });
    expect(fetchEvents).toHaveBeenCalledTimes(2);
    act(() => {
      connected = true;
      status();
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5100);
    });
    expect(fetchEvents).toHaveBeenCalledTimes(3);
    act(() => acknowledge(1));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5100);
    });
    expect(fetchEvents).toHaveBeenCalledTimes(3);
    act(() => pushFrame?.({ type: "ticket_subscriptions_reset" }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5100);
    });
    expect(fetchEvents).toHaveBeenCalledTimes(4);
    act(() => acknowledge(1));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5100);
    });
    expect(fetchEvents).toHaveBeenCalledTimes(4);
  });

  it("replays an interrupted lane load-more with its cursor and acknowledged marker", async () => {
    let finishSeen!: (value: { ticket_id: string; seen_position: number }) => void;
    vi.mocked(markTicketSeen).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finishSeen = resolve;
        }),
    );
    fetchEvents.mockResolvedValue({ data: [entry(1)], next_cursor: null });
    const { client } = open();
    await screen.findByText("Comment 1");
    const key = [...factoryKeys.board("project"), "lane", "open"];
    const page = {
      tickets: [{ id: "ticket", last_position: 1 }],
      unread: ["ticket"],
      next_cursor: "older" as string | null,
    };
    const next = {
      tickets: [{ id: "other", last_position: 0 }],
      unread: ["other"],
      next_cursor: null,
    };
    client.setQueryData(key, { pages: [page], pageParams: [null] });
    let finishOld!: (value: typeof page) => void;
    const read = vi
      .fn()
      .mockImplementationOnce(
        () =>
          new Promise<typeof page>((resolve) => {
            finishOld = resolve;
          }),
      )
      .mockResolvedValue(next);
    const observer = new InfiniteQueryObserver(client, {
      queryKey: key,
      queryFn: ({ pageParam }) => {
        expect(pageParam).toBe("older");
        return read();
      },
      initialPageParam: null as string | null,
      getNextPageParam: (value: typeof page) => value.next_cursor,
      staleTime: Infinity,
    });
    const stop = observer.subscribe(() => {});
    try {
      const original = observer.fetchNextPage().catch(() => undefined);
      await act(async () => finishSeen({ ticket_id: "ticket", seen_position: 1 }));
      await waitFor(() =>
        expect(client.getQueryData<{ pages: unknown[] }>(key)?.pages).toHaveLength(2),
      );
      const result = client.getQueryData<{ pages: (typeof page)[]; pageParams: unknown[] }>(key)!;
      expect(result.pageParams).toEqual([null, "older"]);
      expect(result.pages[0].unread).toEqual([]);
      expect(result.pages[1].tickets[0].id).toBe("other");
      expect(read).toHaveBeenCalledTimes(2);
      await act(async () => {
        finishOld(page);
        await original;
      });
      expect(client.getQueryData<typeof result>(key)?.pages).toHaveLength(2);
    } finally {
      stop();
    }
  });

  it("coalesces notices and preserves history through push and own-write refetch", async () => {
    vi.useFakeTimers();
    fetchEvents.mockImplementation(async (_project, _ticket, after, _newest, since) => {
      if (since !== undefined)
        return { data: since >= 5 ? [entry(6)] : [entry(4), entry(5)], next_cursor: null };
      return after === null
        ? { data: [entry(3), entry(2)], next_cursor: "older" }
        : { data: [entry(1), entry(0)], next_cursor: null };
    });
    const { client } = open({ push: true });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10);
    });
    intersect();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10);
    });
    const cacheKey = [...factoryKeys.ticket("project", "ticket"), "events", true];
    const before = client.getQueryData<{ pages: unknown[]; pageParams: unknown[] }>(cacheKey)!;
    const scroller = screen.getByTestId("activity-scroller");
    scroller.scrollTop = 42;
    act(() => {
      for (const position of [5, 5, 4])
        pushFrame?.({
          type: "ticket_activity",
          project_id: "project",
          ticket_id: "ticket",
          position,
        });
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
    });
    expect(fetchEvents).toHaveBeenCalledTimes(3);
    expect(fetchEvents).toHaveBeenLastCalledWith("project", "ticket", null, false, 3);
    const after = client.getQueryData<typeof before>(cacheKey)!;
    expect(after.pages[1]).toBe(before.pages[1]);
    expect(after.pageParams).toEqual(before.pageParams);
    expect(
      screen.getAllByTestId("factory-ticket-event").map((item) => item.dataset.ticketEventPosition),
    ).toEqual(["0", "1", "2", "3", "4", "5"]);
    expect(scroller.scrollTop).toBe(42);
    await act(async () => {
      await client.invalidateQueries({ queryKey: factoryKeys.ticket("project", "ticket") });
      await vi.advanceTimersByTimeAsync(10);
    });
    expect(fetchEvents).toHaveBeenCalledTimes(4);
    expect(fetchEvents).toHaveBeenLastCalledWith("project", "ticket", null, false, 5);
    const afterWrite = client.getQueryData<typeof before>(cacheKey)!;
    expect(afterWrite.pages[1]).toBe(before.pages[1]);
    expect(afterWrite.pageParams).toEqual(before.pageParams);
    expect(
      screen.getAllByTestId("factory-ticket-event").map((item) => item.dataset.ticketEventPosition),
    ).toEqual(["0", "1", "2", "3", "4", "5", "6"]);
    expect(scroller.scrollTop).toBe(42);
  });

  it("falls back while an older leader gives no ticket acknowledgement, then stops after catch-up", async () => {
    vi.useFakeTimers();
    fetchEvents
      .mockResolvedValueOnce({ data: [entry(1)], next_cursor: null })
      .mockResolvedValue({ data: [entry(2)], next_cursor: null });
    open({ push: true });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10);
    });
    act(() => pushFrame?.({ type: "snapshot", items: [] }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5100);
    });
    expect(fetchEvents).toHaveBeenCalledTimes(2);
    act(() => acknowledge(2));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(15000);
    });
    expect(fetchEvents).toHaveBeenCalledTimes(2);
    act(() => pushFrame?.({ type: "ticket_removed", project_id: "project", ticket_id: "ticket" }));
    expect(screen.queryByText("Comment 2")).not.toBeInTheDocument();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(15000);
    });
    expect(fetchEvents).toHaveBeenCalledTimes(2);
  });

  it("purges revoked content before a disconnected reopen", async () => {
    vi.useFakeTimers();
    fetchEvents.mockResolvedValue({ data: [entry(1)], next_cursor: null });
    const first = open({ push: true });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10);
    });
    expect(screen.getByText("Comment 1")).toBeInTheDocument();
    act(() => pushFrame?.({ type: "ticket_removed", project_id: "project", ticket_id: "ticket" }));
    expect(
      first.client.getQueryData([...factoryKeys.ticket("project", "ticket"), "events", true]),
    ).toBeUndefined();
    first.unmount();
    let finish!: (value: { data: TicketEvent[]; next_cursor: null }) => void;
    fetchEvents.mockImplementation(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    open({ push: true, queryClient: first.client });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10);
    });
    expect(screen.queryByText("Comment 1")).not.toBeInTheDocument();
    await act(async () => finish({ data: [], next_cursor: null }));
  });

  it("keeps a late stale lane refresh from restoring an acknowledged unread marker", async () => {
    let finishSeen!: (value: { ticket_id: string; seen_position: number }) => void;
    vi.mocked(markTicketSeen).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finishSeen = resolve;
        }),
    );
    fetchEvents.mockResolvedValue({ data: [entry(1)], next_cursor: null });
    const { client } = open();
    await screen.findByText("Comment 1");
    const laneKey = [...factoryKeys.board("project"), "lane", "open"];
    const stale = {
      pages: [
        { tickets: [{ id: "ticket", last_position: 1 }], unread: ["ticket"], next_cursor: null },
      ],
      pageParams: [null],
    };
    client.setQueryData(laneKey, stale);
    let finishLane!: (value: typeof stale) => void;
    const fresh = {
      ...stale,
      pages: [
        {
          ...stale.pages[0],
          tickets: [...stale.pages[0].tickets, { id: "new-ticket", last_position: 0 }],
          unread: ["new-ticket"],
        },
      ],
    };
    const readLane = vi
      .fn()
      .mockImplementationOnce(
        () =>
          new Promise<typeof stale>((resolve) => {
            finishLane = resolve;
          }),
      )
      .mockResolvedValue(fresh);
    const observer = new QueryObserver(client, { queryKey: laneKey, queryFn: readLane });
    const stop = observer.subscribe(() => {});
    try {
      await act(async () => finishSeen({ ticket_id: "ticket", seen_position: 1 }));
      await waitFor(() =>
        expect(client.getQueryData<typeof stale>(laneKey)?.pages[0].tickets).toHaveLength(2),
      );
      expect(readLane).toHaveBeenCalledTimes(2);
      await act(async () => finishLane(stale));
      expect(client.getQueryData<typeof stale>(laneKey)?.pages[0].unread).toEqual(["new-ticket"]);
    } finally {
      stop();
    }
  });

  it.each([1, 2])(
    "applies a late acknowledged marker after close while retaining newer activity (%s)",
    async (lanePosition) => {
      let finishSeen!: (value: { ticket_id: string; seen_position: number }) => void;
      vi.mocked(markTicketSeen).mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finishSeen = resolve;
          }),
      );
      fetchEvents.mockResolvedValue({ data: [entry(1)], next_cursor: null });
      const { client, unmount } = open();
      await screen.findByText("Comment 1");
      const laneKey = [...factoryKeys.board("project"), "lane", "open"];
      const stale = {
        pages: [
          {
            tickets: [
              { id: "ticket", last_position: lanePosition },
              { id: "other", last_position: 1 },
            ],
            unread: ["ticket", "other"],
            next_cursor: null,
          },
        ],
        pageParams: [null],
      };
      client.setQueryData(laneKey, stale);
      const updatesBefore = client.getQueryState(laneKey)?.dataUpdateCount ?? 0;
      unmount();
      await act(async () => finishSeen({ ticket_id: "ticket", seen_position: 1 }));
      await waitFor(() =>
        expect(client.getQueryState(laneKey)?.dataUpdateCount).toBeGreaterThan(updatesBefore),
      );
      await waitFor(() =>
        expect(client.getQueryData<typeof stale>(laneKey)?.pages[0].unread).toEqual(
          lanePosition > 1 ? ["ticket", "other"] : ["other"],
        ),
      );
    },
  );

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

  it("retries an initial failure without marking unread activity before it renders", async () => {
    fetchEvents
      .mockRejectedValueOnce(new Error("activity unavailable"))
      .mockResolvedValueOnce({ data: [entry(5)], next_cursor: null });
    open();
    await screen.findByRole("alert");
    expect(markTicketSeen).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await screen.findByText("Comment 5");
    await waitFor(() => expect(markTicketSeen).toHaveBeenCalledWith("project", "ticket", 5));
    expect(fetchEvents).toHaveBeenCalledTimes(2);
  });

  it("refreshes live output listings while prepending historical pages without redundant reads", async () => {
    const output: TicketEvent = {
      ...entry(3),
      kind: "output",
      payload: { type: "pull_request", url: "https://github.com/example/repo/pull/7" },
    };
    fetchEvents
      .mockResolvedValueOnce({ data: [entry(5), entry(4)], next_cursor: "4:cursor" })
      .mockResolvedValueOnce({ data: [output, entry(2)], next_cursor: "2:cursor" });
    const { client } = open();
    const pullRequests = factoryKeys.ticketPullRequests("project", "ticket");
    client.setQueryData(pullRequests, { pages: [], pageParams: [] });
    const attachments = factoryKeys.ticketAttachments("project", "ticket");
    const readAttachments = vi.fn(async () => ({
      data: [{ file_id: "new-file" }],
      next_cursor: null,
    }));
    const observer = new InfiniteQueryObserver(client, {
      queryKey: attachments,
      queryFn: readAttachments,
      initialPageParam: null as string | null,
      getNextPageParam: (page) => page.next_cursor,
      initialData: { pages: [{ data: [], next_cursor: null }], pageParams: [null] },
      staleTime: Infinity,
    });
    const stop = observer.subscribe(() => {});
    try {
      await screen.findByText("Comment 5");
      expect(
        screen
          .getAllByTestId("factory-ticket-event")
          .map((item) => item.dataset.ticketEventPosition),
      ).toEqual(["4", "5"]);
      expect(fetchEvents).toHaveBeenNthCalledWith(1, "project", "ticket", null, true);
      await waitFor(() => expect(markTicketSeen).toHaveBeenLastCalledWith("project", "ticket", 5));
      expect(observers.at(-1)?.root).toBe(screen.getByTestId("activity-scroller"));
      expect(observers.at(-1)?.margin).toBe("200px");
      intersect();
      await screen.findByText("Comment 2");
      expect(screen.getByRole("link", { name: /example\/repo #7/ })).toHaveAttribute(
        "href",
        "https://github.com/example/repo/pull/7",
      );
      expect(screen.getByText(/linked a pull request/)).toBeInTheDocument();
      expect(fetchEvents).toHaveBeenNthCalledWith(2, "project", "ticket", "4:cursor", true);
      expect(
        screen
          .getAllByTestId("factory-ticket-event")
          .map((item) => item.dataset.ticketEventPosition),
      ).toEqual(["2", "3", "4", "5"]);
      expect(screen.queryByText("Show newer activity")).not.toBeInTheDocument();
      // Historical outputs do not refetch either listing.
      expect(client.getQueryState(pullRequests)?.isInvalidated).toBe(false);
      expect(readAttachments).not.toHaveBeenCalled();
      const fileOutput: TicketEvent = {
        ...entry(6),
        kind: "output",
        payload: { type: "file", file_id: "new-file" },
      };
      fetchEvents.mockImplementation(async (_project, _ticket, after) =>
        after === null
          ? { data: [fileOutput, entry(5), entry(4)], next_cursor: "4:cursor" }
          : { data: [output, entry(2)], next_cursor: "2:cursor" },
      );
      await act(async () => {
        await client.invalidateQueries({
          queryKey: [...factoryKeys.ticket("project", "ticket"), "events"],
        });
      });
      await waitFor(() => expect(readAttachments).toHaveBeenCalledOnce());
      expect(client.getQueryData(attachments)).toEqual({
        pages: [{ data: [{ file_id: "new-file" }], next_cursor: null }],
        pageParams: [null],
      });
      expect(client.getQueryState(pullRequests)?.isInvalidated).toBe(true);
    } finally {
      stop();
    }
  });

  it("places the divider only when an older page reaches the saved boundary", async () => {
    fetchEvents
      .mockResolvedValueOnce({ data: [entry(5), entry(4)], next_cursor: "4:cursor" })
      .mockResolvedValueOnce({ data: [entry(3), entry(2)], next_cursor: null });
    open({ readState: readState(1, 5) });

    await screen.findByText("Comment 5");
    expect(screen.queryByText("Unread")).not.toBeInTheDocument();
    intersect();
    await screen.findByText("Comment 2");
    expectDividerBefore(2);
  });

  it("keeps the pre-open divider stable after acknowledgement and newer activity", async () => {
    fetchEvents.mockResolvedValueOnce({ data: [entry(3), entry(2)], next_cursor: null });
    vi.mocked(markTicketSeen).mockImplementationOnce(async (_project, ticket) => ({
      ticket_id: ticket,
      seen_position: 3,
    }));
    vi.mocked(markTicketSeen).mockImplementationOnce(() => new Promise(() => {}));
    const { client } = open({ readState: readState(1, 4) });

    await screen.findByText("Comment 3");
    expectDividerBefore(2);
    await waitFor(() => expect(markTicketSeen).toHaveBeenCalledWith("project", "ticket", 3));

    client.setQueryData([...factoryKeys.ticket("project", "ticket"), "events", true], {
      pages: [{ data: [entry(4), entry(3), entry(2)], next_cursor: null }],
      pageParams: [null],
    });
    await screen.findByText("Comment 4");
    expectDividerBefore(2);
    expect(
      client.getQueryData<InfiniteData<LanePage>>([...factoryKeys.board("project"), "lane", "open"])
        ?.pages[0].readState[0],
    ).toMatchObject({ seen_position: 3, last_position: 4, unread: true });
  });

  it("does not recapture a read row that arrives after the ticket opens", async () => {
    vi.mocked(markTicketSeen).mockImplementationOnce(() => new Promise(() => {}));
    fetchEvents.mockResolvedValueOnce({ data: [entry(3), entry(2)], next_cursor: null });
    const { client, rerenderActivity } = open();
    await screen.findByText("Comment 3");

    cacheReadState(client, readState(1, 3));
    rerenderActivity({});
    expect(screen.queryByText("Unread")).not.toBeInTheDocument();
  });

  it("waits to capture until activity first resumes from an initial pause", async () => {
    fetchEvents.mockResolvedValueOnce({ data: [entry(3), entry(2)], next_cursor: null });
    const { client, rerenderActivity } = open({ paused: true });
    expect(screen.queryByText("Comment 3")).not.toBeInTheDocument();

    cacheReadState(client, readState(1, 3));
    rerenderActivity({ paused: false });
    await screen.findByText("Comment 3");
    expectDividerBefore(2);
  });

  it("uses the most advanced marker after an unrelated acknowledgement ties lane timestamps", async () => {
    fetchEvents.mockResolvedValueOnce({
      data: [entry(5), entry(4), entry(3), entry(2)],
      next_cursor: null,
    });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: Infinity } },
    });
    cacheReadState(client, readState(1, 5), "project", "inactive");
    cacheReadState(client, readState(4, 5), "project", "current");
    const laneKey = [...factoryKeys.board("project"), "lane"];
    client.setQueriesData<InfiniteData<LanePage>>(
      { queryKey: laneKey },
      (data) =>
        data && {
          ...data,
          pages: data.pages.map((page) => ({
            ...page,
            readState: [...(page.readState ?? []), readState(0, 1, "other-ticket")],
          })),
        },
    );

    const now = vi.spyOn(Date, "now").mockReturnValue(1_000);
    try {
      client.setQueriesData<InfiniteData<LanePage>>(
        { queryKey: laneKey },
        (data) =>
          data && {
            ...data,
            pages: data.pages.map((page) => ({
              ...page,
              readState: page.readState?.map((state) =>
                state.ticket_id === "other-ticket" ? readState(1, 1, "other-ticket") : state,
              ),
            })),
          },
      );
    } finally {
      now.mockRestore();
    }
    const updatedAt = client
      .getQueryCache()
      .findAll({ queryKey: laneKey })
      .map((query) => query.state.dataUpdatedAt);
    expect(new Set(updatedAt)).toEqual(new Set([1_000]));

    open({ queryClient: client });
    await screen.findByText("Comment 5");
    expectDividerBefore(5);
  });

  it("does not resurrect an evicted marker from an older lane", async () => {
    fetchEvents.mockResolvedValueOnce({
      data: [entry(5), entry(4), entry(3), entry(2)],
      next_cursor: null,
    });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: Infinity } },
    });
    cacheReadState(client, { ...readState(null, 5), unread: false }, "project", "current", 1_000);
    cacheReadState(client, readState(1, 5), "project", "inactive", 2_000);

    open({ queryClient: client });
    await screen.findByText("Comment 5");
    expect(screen.queryByText("Unread")).not.toBeInTheDocument();
  });

  it("uses a marker at newer activity despite an older null marker", async () => {
    fetchEvents.mockResolvedValueOnce({
      data: [entry(5), entry(4), entry(3), entry(2)],
      next_cursor: null,
    });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: Infinity } },
    });
    cacheReadState(client, readState(1, 5), "project", "current", 1_000);
    cacheReadState(client, { ...readState(null, 3), unread: false }, "project", "inactive", 2_000);

    open({ queryClient: client });
    await screen.findByText("Comment 5");
    expectDividerBefore(2);
  });

  it("updates the cached marker so reopening does not restore the divider", async () => {
    fetchEvents.mockResolvedValue({ data: [entry(3), entry(2)], next_cursor: null });
    const first = open({ readState: readState(1, 3) });
    await screen.findByText("Comment 3");
    expectDividerBefore(2);
    await waitFor(() =>
      expect(
        first.client.getQueryData<InfiniteData<LanePage>>([
          ...factoryKeys.board("project"),
          "lane",
          "open",
        ])?.pages[0].readState[0],
      ).toMatchObject({ seen_position: 3, unread: false }),
    );

    first.unmount();
    open({ queryClient: first.client });
    await screen.findByText("Comment 3");
    expect(screen.queryByText("Unread")).not.toBeInTheDocument();
  });

  it("does not move the cached marker back when acknowledgements resolve out of order", async () => {
    const finish = new Map<number, (value: { ticket_id: string; seen_position: number }) => void>();
    vi.mocked(markTicketSeen).mockImplementation(
      (_project, _ticket, position) =>
        new Promise((resolve) => {
          finish.set(position, resolve);
        }),
    );
    fetchEvents.mockResolvedValueOnce({ data: [entry(2)], next_cursor: null });
    const { client } = open({ readState: readState(0, 3) });
    await screen.findByText("Comment 2");
    await waitFor(() => expect(finish.has(2)).toBe(true));

    client.setQueryData([...factoryKeys.ticket("project", "ticket"), "events", true], {
      pages: [{ data: [entry(3), entry(2)], next_cursor: null }],
      pageParams: [null],
    });
    await waitFor(() => expect(finish.has(3)).toBe(true));
    await act(async () => finish.get(3)!({ ticket_id: "ticket", seen_position: 3 }));
    await act(async () => finish.get(2)!({ ticket_id: "ticket", seen_position: 2 }));

    expect(
      client.getQueryData<InfiniteData<LanePage>>([...factoryKeys.board("project"), "lane", "open"])
        ?.pages[0].readState[0],
    ).toMatchObject({ seen_position: 3, unread: false });
  });

  it("resets the captured boundary across account, ticket, and project scopes", async () => {
    fetchEvents.mockResolvedValue({
      data: [entry(5), entry(4), entry(3), entry(2), entry(1), entry(0)],
      next_cursor: null,
    });
    const { client, rerenderActivity } = open({ readState: readState(1, 5) });
    await screen.findByText("Comment 5");
    expectDividerBefore(2);

    // Resolving the account that supplied the pre-open row does not replace its boundary.
    cacheReadState(client, readState(3, 5));
    rerenderActivity({ viewerId: "reader@example.test" });
    expectDividerBefore(2);

    rerenderActivity({ viewerId: "other@example.test" });
    expect(screen.queryByText("Unread")).not.toBeInTheDocument();

    cacheReadState(client, readState(0, 5, "ticket-2"));
    rerenderActivity({ ticketId: "ticket-2" });
    await waitFor(() => expectDividerBefore(1));

    cacheReadState(client, readState(1, 5, "ticket-2"), "other-project");
    rerenderActivity({ projectId: "other-project" });
    await waitFor(() => expectDividerBefore(2));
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
    expect(observers.some((item) => item.active)).toBe(false);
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

  it("resumes automatic paging after a failed page is recovered by refetch", async () => {
    fetchEvents
      .mockResolvedValueOnce({ data: [entry(3)], next_cursor: "3:cursor" })
      .mockRejectedValueOnce(new Error("page unavailable"))
      .mockResolvedValueOnce({ data: [entry(3)], next_cursor: "3:cursor" })
      .mockResolvedValueOnce({ data: [entry(2)], next_cursor: null });
    const { client } = open();
    await screen.findByText("Comment 3");
    intersect();
    await screen.findByRole("alert");
    await act(async () => {
      await client.refetchQueries({
        queryKey: [...factoryKeys.ticket("project", "ticket"), "events"],
      });
    });
    await waitFor(() => expect(screen.queryByRole("alert")).not.toBeInTheDocument());
    fireEvent.scroll(screen.getByTestId("activity-scroller"));
    await waitFor(() => expect(observers.some((item) => item.active)).toBe(true));
    intersect();
    await screen.findByText("Comment 2");
    expect(fetchEvents).toHaveBeenCalledTimes(4);
  });

  it("does not rearm automatic paging for the prepend's scroll adjustment", async () => {
    fetchEvents
      .mockResolvedValueOnce({ data: [entry(3)], next_cursor: "3:cursor" })
      .mockResolvedValueOnce({ data: [entry(2)], next_cursor: "2:cursor" })
      .mockResolvedValueOnce({ data: [entry(1)], next_cursor: null });
    open();
    await screen.findByText("Comment 3");
    const scroller = screen.getByTestId("activity-scroller");
    Object.defineProperty(scroller, "clientHeight", { value: 500 });
    scroller.scrollTop = 40;
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (
      this: HTMLElement,
    ) {
      const index = this.tagName === "LI" ? [...this.parentElement!.children].indexOf(this) : 0;
      const top = this === scroller ? 0 : index * 50 - scroller.scrollTop;
      return { top, bottom: top + 50, height: 50 } as DOMRect;
    });
    intersect();
    await screen.findByText("Comment 2");
    expect(scroller.scrollTop).toBe(90);
    fireEvent.scroll(scroller);
    expect(observers.some((item) => item.active)).toBe(false);
    expect(fetchEvents).toHaveBeenCalledTimes(2);
    scroller.scrollTop = 80;
    fireEvent.scroll(scroller);
    await waitFor(() => expect(observers.some((item) => item.active)).toBe(true));
    intersect();
    await screen.findByText("Comment 1");
  });

  it("does not rearm a spent budget when a deep link scrolls an existing event into view", async () => {
    fetchEvents
      .mockResolvedValueOnce({ data: [entry(3)], next_cursor: "3:cursor" })
      .mockResolvedValueOnce({ data: [entry(2)], next_cursor: "2:cursor" })
      .mockResolvedValueOnce({ data: [entry(1)], next_cursor: null });
    open();
    await screen.findByText("Comment 3");
    intersect();
    await screen.findByText("Comment 2");
    const scroller = screen.getByTestId("activity-scroller");
    vi.spyOn(Element.prototype, "scrollIntoView").mockImplementation(() => {
      scroller.scrollTop = 80;
    });
    fireEvent.click(screen.getByRole("link", { name: "Jump to event 2" }));
    await waitFor(() => expect(scroller.scrollTop).toBe(80));
    fireEvent.scroll(scroller);
    expect(observers.some((item) => item.active)).toBe(false);
    expect(fetchEvents).toHaveBeenCalledTimes(2);
    scroller.scrollTop = 40;
    fireEvent.scroll(scroller);
    await waitFor(() => expect(observers.some((item) => item.active)).toBe(true));
    intersect();
    await screen.findByText("Comment 1");
  });

  it.each([false, true])("keeps paging focus through completion (retry=%s)", async (failFirst) => {
    fetchEvents.mockResolvedValueOnce({ data: [entry(2)], next_cursor: "2:cursor" });
    if (failFirst) fetchEvents.mockRejectedValueOnce(new Error("page unavailable"));
    let finish!: () => void;
    fetchEvents.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = () => resolve({ data: [entry(1)], next_cursor: null });
        }),
    );
    open();
    await screen.findByText("Comment 2");
    const control = screen.getByRole("button", { name: "Load earlier activity" });
    act(() => control.focus());
    expect(document.activeElement).toBe(control);
    expect(fetchEvents).toHaveBeenCalledTimes(1);
    fireEvent.click(control);
    if (failFirst) {
      expect(await screen.findByRole("button", { name: "Retry" })).toBe(control);
      expect(document.activeElement).toBe(control);
      fireEvent.click(control);
    }
    await waitFor(() => expect(control).toHaveAttribute("aria-busy", "true"));
    expect(control).toHaveAttribute("aria-disabled", "true");
    await act(async () => finish());
    await screen.findByText("Comment 1");
    expect(control).toHaveAttribute("aria-busy", "false");
    expect(screen.getByRole("button", { name: "All activity loaded" })).toBe(control);
    expect(control).toHaveAttribute("aria-disabled", "true");
    expect(document.activeElement).toBe(control);
    fireEvent.click(control);
    expect(fetchEvents).toHaveBeenCalledTimes(failFirst ? 3 : 2);
    act(() => screen.getByRole("link", { name: "Jump to event 2" }).focus());
    expect(screen.queryByRole("button", { name: "All activity loaded" })).not.toBeInTheDocument();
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

  it.each([true, false])(
    "does not seek beyond the ticket boundary (reverse=%s)",
    async (newest) => {
      fetchEvents.mockResolvedValueOnce({ data: [entry(4)], next_cursor: "4:cursor" });
      open({ newest, search: "&event=2147483647", lastPosition: 4 });
      await screen.findByText("This activity item is unavailable.");
      expect(fetchEvents).toHaveBeenCalledTimes(1);
    },
  );
});

describe("Factory activity presentation", () => {
  it("shows who did each thing, what it changed, and comments as Markdown", async () => {
    fetchEvents.mockResolvedValueOnce({
      data: [
        activity(0, "created", { labels: [{ key: "kind", value: "fix" }] }),
        activity(
          1,
          "comment",
          { text: "Fixed in **two** places.", audience: "human" },
          {
            session: "eng-1",
          },
        ),
        activity(
          2,
          "updated",
          {
            changes: {
              labels: [
                { key: "kind", value: "fix" },
                { key: "assignee", value: "Engineer" },
              ],
            },
          },
          { user: "reader@example.test" },
        ),
        activity(
          3,
          "comment",
          { text: "All done.", audience: "human", final: true },
          {
            session: "gone-1",
          },
        ),
      ],
      next_cursor: null,
    });
    open({ newest: false, viewerId: "reader@example.test" });
    await screen.findByText("All done.");
    const items = screen.getAllByTestId("factory-ticket-event");
    expect(items[0]).toHaveTextContent("Owner filed the ticket");
    await waitFor(() => expect(items[1]).toHaveTextContent("Engineer commented"));
    expect(items[1].querySelector('[data-streamdown="strong"]')).toHaveTextContent("two");
    expect(items[2]).toHaveTextContent("You assigned it to Engineer");
    // A session no role holds any more still reads as an agent's.
    expect(items[3]).toHaveTextContent("An agent commented Final update");
  });

  it("folds each run of agent notes behind one control", async () => {
    const notes = {
      data: [
        activity(0, "comment", { text: "Can you look?", audience: "human" }),
        activity(
          1,
          "comment",
          { text: "Plan for agents", audience: "agents" },
          { session: "eng-1" },
        ),
        activity(2, "comment", { text: "Handoff notes", audience: "agents" }, { session: "eng-1" }),
        activity(3, "comment", { text: "Fixed it.", audience: "human" }, { session: "eng-1" }),
      ],
      next_cursor: null,
    };
    fetchEvents.mockResolvedValueOnce(notes);
    open({ newest: false });
    const fold = await screen.findByRole("button", { name: "2 agent notes" });
    expect(fold).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByText("Plan for agents")).toBeNull();
    expect(screen.getAllByTestId("factory-ticket-event")).toHaveLength(2);
    fireEvent.click(fold);
    expect(screen.getByRole("button", { name: "Hide 2 agent notes" })).toBeInTheDocument();
    expect(screen.getAllByTestId("factory-ticket-event")).toHaveLength(4);
  });

  it("keeps the unread boundary exact when it splits a run of folded agent notes", async () => {
    fetchEvents.mockResolvedValueOnce({
      data: [
        activity(1, "comment", { text: "Read note", audience: "agents" }, { session: "eng-1" }),
        activity(2, "comment", { text: "Unread note", audience: "agents" }, { session: "eng-1" }),
        activity(3, "comment", { text: "New note", audience: "agents" }, { session: "eng-1" }),
      ],
      next_cursor: null,
    });
    open({ newest: false, readState: readState(1, 3) });

    const readFold = await screen.findByRole("button", { name: "1 agent note" });
    const unreadFold = screen.getByRole("button", { name: "2 agent notes" });
    const divider = screen.getByTestId("factory-ticket-unread-divider");
    expect(divider.previousElementSibling).toContainElement(readFold);
    expect(divider.nextElementSibling).toContainElement(unreadFold);
  });

  it("keeps an open fold open, in place, when an earlier page adds notes to it", async () => {
    fetchEvents
      .mockResolvedValueOnce({
        data: [
          activity(4, "comment", { text: "Thanks", audience: "human" }),
          activity(3, "comment", { text: "Newer note", audience: "agents" }, { session: "eng-1" }),
        ],
        next_cursor: "older",
      })
      .mockResolvedValueOnce({
        data: [
          activity(2, "comment", { text: "Older note", audience: "agents" }, { session: "eng-1" }),
          activity(1, "comment", { text: "Filed it", audience: "human" }),
        ],
        next_cursor: null,
      });
    open();
    fireEvent.click(await screen.findByRole("button", { name: "1 agent note" }));
    const fold = screen.getByRole("button", { name: "Hide 1 agent note" });
    // Each entry is 50px tall, and the reader has scrolled 40px into the fold at the top.
    const scroller = screen.getByTestId("activity-scroller");
    Object.defineProperty(scroller, "clientHeight", { value: 500 });
    scroller.scrollTop = 40;
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (
      this: HTMLElement,
    ) {
      const index = this.tagName === "LI" ? [...this.parentElement!.children].indexOf(this) : 0;
      const top = this === scroller ? 0 : index * 50 - scroller.scrollTop;
      return { top, bottom: top + 50, height: 50 } as DOMRect;
    });
    fireEvent.click(screen.getByRole("button", { name: "Load earlier activity" }));
    await screen.findByText("Older note");
    // The same control, now over both notes, stays open, and the page above it keeps the place.
    expect(fold.isConnected).toBe(true);
    expect(fold).toHaveTextContent("Hide 2 agent notes");
    expect(scroller.scrollTop).toBe(90);
  });

  it("keeps an open fold open, in place, when a live update adds a note to it", async () => {
    const note = (position: number) =>
      activity(
        position,
        "comment",
        { text: `Note ${position}`, audience: "agents" },
        {
          session: "eng-1",
        },
      );
    const filed = activity(1, "comment", { text: "Filed it", audience: "human" });
    fetchEvents
      .mockResolvedValueOnce({ data: [note(3), note(2), filed], next_cursor: null })
      .mockResolvedValueOnce({ data: [note(4), note(3), note(2), filed], next_cursor: null });
    const { client } = open();
    fireEvent.click(await screen.findByRole("button", { name: "2 agent notes" }));
    const fold = screen.getByRole("button", { name: "Hide 2 agent notes" });
    await act(() =>
      client.invalidateQueries({ queryKey: factoryKeys.ticket("project", "ticket") }),
    );
    await screen.findByText("Note 4");
    expect(fold.isConnected).toBe(true);
    expect(fold).toHaveTextContent("Hide 3 agent notes");
  });

  it("opens a fold again for a second link into it", async () => {
    fetchEvents.mockResolvedValueOnce({
      data: [
        activity(0, "comment", { text: "Can you look?", audience: "human" }),
        activity(
          1,
          "comment",
          { text: "Plan for agents", audience: "agents" },
          { session: "eng-1" },
        ),
        activity(2, "comment", { text: "Handoff notes", audience: "agents" }, { session: "eng-1" }),
        activity(3, "comment", { text: "Fixed it.", audience: "human" }, { session: "eng-1" }),
      ],
      next_cursor: null,
    });
    open({ newest: false, search: "&event=1" });
    // A link into a fold opens it at the linked note, and the reader can fold it away again.
    expect((await screen.findByText("Plan for agents")).closest("li")).toHaveAttribute(
      "aria-current",
      "true",
    );
    fireEvent.click(screen.getByRole("button", { name: "Hide 2 agent notes" }));
    expect(screen.queryByText("Handoff notes")).toBeNull();
    fireEvent.click(screen.getByRole("link", { name: "Jump to event 2" }));
    expect((await screen.findByText("Handoff notes")).closest("li")).toHaveAttribute(
      "aria-current",
      "true",
    );
    // Closed again, a link elsewhere and then back to the same note opens it once more.
    fireEvent.click(screen.getByRole("button", { name: "Hide 2 agent notes" }));
    fireEvent.click(screen.getByRole("link", { name: "Jump to event 3" }));
    await waitFor(() =>
      expect(screen.getByText("Fixed it.").closest("li")).toHaveAttribute("aria-current", "true"),
    );
    expect(screen.queryByText("Handoff notes")).toBeNull();
    fireEvent.click(screen.getByRole("link", { name: "Jump to event 2" }));
    expect(await screen.findByText("Handoff notes")).toBeInTheDocument();
  });

  it("folds a long comment behind Show more", async () => {
    const lines = Array.from({ length: 20 }, (_, index) => `Step ${index + 1}.`);
    fetchEvents.mockResolvedValueOnce({
      data: [activity(0, "comment", { text: lines.join("\n\n"), audience: "human" })],
      next_cursor: null,
    });
    open({ newest: false });
    const more = await screen.findByRole("button", { name: "Show more" });
    expect(screen.queryByText("Step 20.")).toBeNull();
    fireEvent.click(more);
    expect(screen.getByText("Step 20.")).toBeInTheDocument();
    const less = screen.getByRole("button", { name: "Show less" });
    expect(less).toHaveAttribute("aria-expanded", "true");
    fireEvent.click(less);
    expect(screen.queryByText("Step 20.")).toBeNull();
    expect(screen.getByRole("button", { name: "Show more" })).toHaveAttribute(
      "aria-expanded",
      "false",
    );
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
