// Focused coverage for SessionUpdatesProvider's watch-set computation:
// the open session must always be unioned into the set pushed to the
// socket, even when it's an off-sidebar child absent from the
// conversations cache. The cache-merge / frame-application logic is
// covered separately in sessionListCache.test.ts; here we mock the socket
// and assert exactly which ids reach `setWatched`.

import { act, cleanup, render, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider, QueryObserver } from "@tanstack/react-query";
import { MemoryRouter, useNavigate } from "react-router-dom";
import type { ContextType, ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";

import {
  clearSessionTombstones,
  fetchProjectSessionsPage,
  keepStreamedLiveness,
  useArchiveConversation,
  useConversations,
  useMoveToProject,
  useRenameConversation,
  useSetConversationMuted,
  type Conversation,
  type ConversationsPage,
} from "@/hooks/useConversations";
import {
  currentLivenessOrder,
  resetLivenessLedgerForTests,
  streamLiveness,
} from "@/lib/livenessLedger";
import { LEVEL_OWNER } from "@/lib/permissionsApi";
import {
  clearRecentlyCreated,
  type ConversationsInfiniteData,
  recentlyCreatedSessions,
} from "@/lib/sessionListCache";
import {
  beginMuteSave,
  isConversationMuted,
  MUTE_REINDEX_GRACE_MS,
  MUTED_LABEL_KEY,
  settleMuteSave,
} from "@/lib/sessionMute";
import { childSessionsQueryKey } from "@/hooks/useChildSessions";
import { commentsQueryKey } from "@/hooks/useComments";

// Mock the socket transport so setWatched is observable and start/stop are
// inert. subscribe/subscribeStatus return no-op unsubscribers.
const setWatched = vi.fn();
const start = vi.fn();
const refreshRouting = vi.fn();
const subscribe = vi.fn((_fn: () => void) => () => {});
const subscribeStatus = vi.fn((_fn: () => void) => () => {});
vi.mock("@/lib/sessionUpdatesSocket", () => ({
  sessionUpdatesSocket: {
    start: (...args: unknown[]) => start(...args),
    stop: vi.fn(),
    refreshRouting: () => refreshRouting(),
    setWatched: (...args: unknown[]) => setWatched(...args),
    subscribe: (fn: () => void) => subscribe(fn),
    subscribeStatus: (fn: () => void) => subscribeStatus(fn),
    isConnected: () => false,
  },
}));

import { SidebarDataContext, SidebarDataProvider, useSidebarView } from "./useSidebarData";
import { useCanEdit } from "./usePermissions";
import { sidebarConfig } from "@/lib/sidebarConfig";
import { CHILD_ROW_RECHECK_MS, SessionUpdatesProvider } from "./SessionUpdatesProvider";
import { useSaveProjectOrder } from "./useProjectOrder";
import * as identity from "@/lib/identity";
import * as projectsApi from "@/lib/projectsApi";
import { modalHostId } from "@/lib/sessionHost";

type SidebarDataValue = NonNullable<ContextType<typeof SidebarDataContext>>;
const identityPendingSidebarData = {
  identityReady: false,
  watchedIds: ["conv_a"],
} as unknown as SidebarDataValue;
const identityReadySidebarData = {
  ...identityPendingSidebarData,
  identityReady: true,
};

function conv(id: string): Conversation {
  return {
    id,
    object: "conversation",
    title: null,
    created_at: 0,
    updated_at: 0,
    labels: {},
    // No owner on the row: the viewer's own owner-level grant makes it theirs.
    permission_level: LEVEL_OWNER,
  };
}

function seedConversations(client: QueryClient, ids: string[]): void {
  const page: ConversationsPage = {
    data: ids.map(conv),
    first_id: ids[0] ?? null,
    last_id: ids.at(-1) ?? null,
    has_more: false,
  };
  const data: ConversationsInfiniteData = {
    pages: [page],
    pageParams: [undefined],
  };
  // The canonical key shape SessionUpdatesProvider reads from.
  client.setQueryData(["conversations", "", false], data);
}

function seedProjectFolder(client: QueryClient, project: string, ids: string[]): void {
  const page: ConversationsPage = {
    data: ids.map(conv),
    first_id: ids[0] ?? null,
    last_id: ids.at(-1) ?? null,
    has_more: false,
  };
  client.setQueryData(["project-sessions", project, "updated_at", false], {
    pages: [page],
    pageParams: [undefined],
  } satisfies ConversationsInfiniteData);
}

// The cached projects the folder tests file sessions under.
function seedProjects(client: QueryClient): void {
  client.setQueryData(
    ["projects"],
    [
      { id: "proj_42", name: "Sprint 42" },
      { id: "proj_other", name: "Other" },
      { id: "proj_third", name: "Third" },
    ],
  );
}

// A project folder's own list; `filed` gives each row the folder's project id.
function seedFolder(
  client: QueryClient,
  name: string,
  ids: string[],
  filed = false,
  hasMore = false,
): void {
  const projectId = { "Sprint 42": "proj_42", Other: "proj_other", Third: "proj_third" }[name];
  const page: ConversationsPage = {
    data: ids.map((id, i) => ({
      ...conv(id),
      updated_at: 10 - i,
      ...(filed ? { project_id: projectId } : {}),
    })),
    first_id: ids[0] ?? null,
    last_id: ids.at(-1) ?? null,
    has_more: hasMore,
  };
  client.setQueryData(["project-sessions", name, "updated_at", false], {
    pages: [page],
    pageParams: [undefined],
  });
}

// Keys of the cached queries the spied invalidations matched, sorted.
function invalidatedKeys(
  client: QueryClient,
  invalidate: { mock: { calls: unknown[][] } },
): string[] {
  const keys = new Set<string>();
  for (const [filters] of invalidate.mock.calls) {
    for (const query of client.getQueryCache().findAll(filters as object)) {
      keys.add(JSON.stringify(query.queryKey));
    }
  }
  return [...keys].sort();
}

function renderProvider(client: QueryClient, initialEntries: string[]) {
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={initialEntries}>
        <SessionUpdatesProvider>{null}</SessionUpdatesProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

// The latest id-set pushed to the socket, sorted for stable comparison.
function lastWatched(): string[] {
  const call = setWatched.mock.calls.at(-1);
  return [...((call?.[0] ?? []) as string[])].sort();
}

beforeEach(() => {
  setWatched.mockClear();
  start.mockClear();
  refreshRouting.mockClear();
  subscribe.mockClear();
  subscribeStatus.mockClear();
});

afterEach(() => {
  cleanup();
  clearSessionTombstones();
  clearRecentlyCreated();
  resetLivenessLedgerForTests();
  vi.unstubAllGlobals();
});

describe("SessionUpdatesProvider watch-set", () => {
  it("takes the modal host from the own list, not from a non-empty shared list", () => {
    const client = new QueryClient();
    const row = (id: string, host: string, permission_level = 4) =>
      ({ ...conv(id), host_id: host, permission_level }) as Conversation;
    client.setQueryData(["conversations", "", false, null, "shared"], {
      pages: [
        {
          data: [row("shared_1", "host_shared", 1), row("shared_2", "host_shared", 1)],
          first_id: "shared_1",
          last_id: "shared_2",
          has_more: false,
        },
      ],
      pageParams: [undefined],
    } satisfies ConversationsInfiniteData);
    // The unfiltered list mixes the viewer's row with two shared rows on another host.
    client.setQueryData(["conversations", "", false], {
      pages: [
        {
          data: [
            row("mine_1", "host_own"),
            row("shared_3", "host_shared", 1),
            row("shared_4", "host_shared", 1),
          ],
          first_id: "mine_1",
          last_id: "shared_4",
          has_more: false,
        },
      ],
      pageParams: [undefined],
    } satisfies ConversationsInfiniteData);
    render(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <SidebarDataContext.Provider value={identityReadySidebarData}>
            <SessionUpdatesProvider>{null}</SessionUpdatesProvider>
          </SidebarDataContext.Provider>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(modalHostId()).toBe("host_own");
    expect(start).toHaveBeenCalledOnce();
  });

  it("starts session updates without a session list, then re-keys once the user's own list loads", () => {
    const client = new QueryClient();
    client.setQueryData(["conversations", "", false, null, "shared"], {
      pages: [{ data: [], first_id: null, last_id: null, has_more: false }],
      pageParams: [undefined],
    } satisfies ConversationsInfiniteData);
    const { rerender } = render(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <SidebarDataContext.Provider value={identityReadySidebarData}>
            <SessionUpdatesProvider>{null}</SessionUpdatesProvider>
          </SidebarDataContext.Provider>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    // No own list yet (an empty shared list doesn't count): the socket is up and unlatched.
    expect(start).toHaveBeenCalledOnce();
    expect(refreshRouting).not.toHaveBeenCalled();

    seedConversations(client, ["conv_a"]);
    rerender(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <SidebarDataContext.Provider value={identityReadySidebarData}>
            <SessionUpdatesProvider>{null}</SessionUpdatesProvider>
          </SidebarDataContext.Provider>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(start).toHaveBeenCalledOnce();
    expect(refreshRouting).toHaveBeenCalledOnce();
  });

  it("watches the open session from the route while the session list has not loaded", () => {
    const client = new QueryClient();
    renderProvider(client, ["/c/conv_open"]);
    expect(start).toHaveBeenCalledOnce();
    expect(lastWatched()).toEqual(["conv_open"]);
  });

  it("waits for sidebar identity before starting session updates", () => {
    const client = new QueryClient();
    seedConversations(client, ["conv_a"]);

    const { rerender } = render(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <SidebarDataContext.Provider value={identityPendingSidebarData}>
            <SessionUpdatesProvider>{null}</SessionUpdatesProvider>
          </SidebarDataContext.Provider>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(start).not.toHaveBeenCalled();

    rerender(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <SidebarDataContext.Provider value={identityReadySidebarData}>
            <SessionUpdatesProvider>{null}</SessionUpdatesProvider>
          </SidebarDataContext.Provider>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(start).toHaveBeenCalledOnce();
  });

  it("watches the cached sidebar ids when no session is open", () => {
    const client = new QueryClient();
    seedConversations(client, ["conv_a", "conv_b"]);
    renderProvider(client, ["/"]);
    expect(lastWatched()).toEqual(["conv_a", "conv_b"]);
  });

  it("extends the sidebar watch in priority order with one cache read", () => {
    const client = new QueryClient();
    seedConversations(client, ["conv_a", "outside_scope"]);
    seedProjectFolder(client, "Sprint 42", ["folder_only"]);
    client.setQueryData(childSessionsQueryKey("conv_a"), [{ id: "other" }, { id: "open" }]);
    client.setQueryData(childSessionsQueryKey("open"), [{ id: "nested" }]);
    client.setQueryData(["conversation", "open", "items"], [{ id: "message" }]);
    const view = (sidebar: SidebarDataValue) => (
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={["/c/open"]}>
          <SidebarDataContext.Provider value={sidebar}>
            <SessionUpdatesProvider>{null}</SessionUpdatesProvider>
          </SidebarDataContext.Provider>
        </MemoryRouter>
      </QueryClientProvider>
    );
    const { rerender } = render(view(identityReadySidebarData));
    const scans = vi.spyOn(client.getQueryCache(), "getAll");
    onTestFinished(() => scans.mockRestore());

    rerender(view({ ...identityReadySidebarData, watchedIds: ["conv_a", "conv_b"] }));

    expect(setWatched).toHaveBeenLastCalledWith(["open", "conv_a", "conv_b", "other", "nested"]);
    expect(scans).toHaveBeenCalledTimes(1);
  });

  it.each(["/c/conv_child", "/canvas/c/conv_child?canvas=project"])(
    "unions an off-sidebar open session into the watch-set at %s",
    (route) => {
      // The child is NOT in the conversations cache (children are filtered
      // out of the sidebar list), yet it must be watched so the open-session
      // view gets streamed liveness for it.
      const client = new QueryClient();
      seedConversations(client, ["conv_a"]);
      renderProvider(client, [route]);
      expect(lastWatched()).toEqual(["conv_a", "conv_child"]);
    },
  );

  it("does not duplicate the open session when it's already a sidebar row", () => {
    const client = new QueryClient();
    seedConversations(client, ["conv_open", "conv_b"]);
    renderProvider(client, ["/c/conv_open"]);
    expect(lastWatched()).toEqual(["conv_b", "conv_open"]);
  });

  it.each([
    "/c/temp:12345678",
    "/canvas/c/temp:12345678?canvas=project",
    "/canvas/c/temp%3A12345678?canvas=project",
  ])("does not watch a client-only temp id at %s", (route) => {
    const client = new QueryClient();
    seedConversations(client, ["conv_real", "temp:12345678"]);
    renderProvider(client, [route]);
    expect(lastWatched()).toEqual(["conv_real"]);
  });

  it.each(["/c", "/canvas/c"])("re-pushes the watch-set when navigating under %s", (prefix) => {
    // Navigating between off-sidebar children doesn't touch the
    // conversations cache, so the watch-set must re-push from the activeId
    // effect — otherwise the newly-opened child would never be watched.
    const client = new QueryClient();
    seedConversations(client, ["conv_a"]);

    let navigate: ReturnType<typeof useNavigate> | null = null;
    function CaptureNavigate() {
      navigate = useNavigate();
      return null;
    }

    render(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={[`${prefix}/conv_child1`]}>
          <CaptureNavigate />
          <SessionUpdatesProvider>{null}</SessionUpdatesProvider>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(lastWatched()).toEqual(["conv_a", "conv_child1"]);

    setWatched.mockClear();
    // Navigate within the same router (no cache change) to a different
    // off-sidebar child.
    act(() => navigate?.(`${prefix}/conv_child2`));
    expect(lastWatched()).toEqual(["conv_a", "conv_child2"]);
  });
});

// The frame handler the provider registered on the mocked socket. Feeding
// frames through it exercises the real provider logic (fingerprint tracking,
// cache application) without a live WebSocket.
function frameHandler(): (frame: unknown) => void {
  const call = subscribe.mock.calls.at(-1);
  if (!call) throw new Error("provider never subscribed to the socket");
  return call[0] as unknown as (frame: unknown) => void;
}

// Any refetch of the session lists, as opposed to e.g. a comments refresh.
// Targeted rounds pass only a predicate over query hashes.
function listInvalidations(invalidate: { mock: { calls: unknown[][] } }) {
  return invalidate.mock.calls.filter(([filters]: unknown[]) => {
    const { queryKey, predicate } = (filters ?? {}) as {
      queryKey?: unknown[];
      predicate?: unknown;
    };
    const key = queryKey?.[0];
    return (
      (queryKey === undefined && predicate !== undefined) ||
      key === "conversations" ||
      key === "project-sessions" ||
      key === "archived-project-names"
    );
  });
}

// Wire-shaped session row carrying a comments fingerprint. Frames send full
// rows with explicit nulls (comments_updated_at: null when no comments).
function wireItem(id: string, commentsCount: number, commentsUpdatedAt: number | null) {
  return { ...conv(id), comments_count: commentsCount, comments_updated_at: commentsUpdatedAt };
}

describe("SessionUpdatesProvider new-row insertion", () => {
  const sharedKey = ["conversations", "", false, null, "shared"];

  function sharedIds(client: QueryClient): string[] {
    return client
      .getQueryData<ConversationsInfiniteData>(sharedKey)!
      .pages[0].data.map((c) => c.id);
  }

  function seedShared(client: QueryClient): void {
    client.setQueryData(sharedKey, {
      pages: [
        {
          data: [{ ...conv("listed"), owner: "bob" }],
          first_id: "listed",
          last_id: "listed",
          has_more: false,
        },
      ],
      pageParams: [undefined],
    } satisfies ConversationsInfiniteData);
  }

  it("does not add another user's open session to the Shared list", () => {
    // Opened by link; the server leaves it out of Shared (e.g. shared only with a
    // group), so a snapshot of the open session must not insert it.
    const client = new QueryClient();
    seedShared(client);
    renderProvider(client, ["/c/link-shared"]);

    act(() =>
      frameHandler()({
        type: "snapshot",
        items: [{ ...conv("link-shared"), owner: "alice", permission_level: 1 }],
      }),
    );

    expect(sharedIds(client)).toEqual(["listed"]);
  });

  it("adds a session newly shared with the viewer while it is not open", () => {
    const client = new QueryClient();
    seedShared(client);
    renderProvider(client, ["/"]);

    act(() =>
      frameHandler()({
        type: "changed",
        items: [{ ...conv("new-share"), owner: "alice", permission_level: 1 }],
      }),
    );

    expect(sharedIds(client)).toEqual(["new-share", "listed"]);
  });

  it("reconciles the lists when the open session is then shared directly", () => {
    vi.useFakeTimers();
    try {
      const client = new QueryClient();
      seedShared(client);
      renderProvider(client, ["/c/link-shared"]);
      const invalidate = vi.spyOn(client, "invalidateQueries");
      const linkRead = { ...conv("link-shared"), owner: "alice", permission_level: 1 };

      act(() => frameHandler()({ type: "snapshot", items: [linkRead] }));
      act(() => frameHandler()({ type: "changed", items: [{ ...linkRead, updated_at: 5 }] }));
      act(() => vi.advanceTimersByTime(300)); // past the debounce
      expect(sharedIds(client)).toEqual(["listed"]);
      expect(invalidate).not.toHaveBeenCalledWith(
        expect.objectContaining({ queryKey: ["conversations"] }),
      );

      // Alice grants bob edit access directly; the server sends only a changed row.
      act(() => frameHandler()({ type: "changed", items: [{ ...linkRead, permission_level: 2 }] }));
      act(() => vi.advanceTimersByTime(300));
      expect(sharedIds(client)).toEqual(["listed"]);
      expect(invalidate).toHaveBeenCalledWith(
        expect.objectContaining({ queryKey: ["conversations"] }),
      );
    } finally {
      vi.useRealTimers();
    }
  });

  // Fetch the Shared list in a fresh client while the server returns nothing,
  // so only the module-level keep-alive could put a row back.
  async function sharedFetchIds(): Promise<string[]> {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => ({
        ok: true,
        status: 200,
        statusText: "OK",
        json: async () => ({
          object: "list",
          data: [],
          first_id: null,
          last_id: null,
          has_more: false,
        }),
      })),
    );
    const fresh = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { result } = renderHook(() => useConversations("", false, {}, undefined, "shared"), {
      wrapper: ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={fresh}>{children}</QueryClientProvider>
      ),
    });
    await waitFor(() => expect(result.current.data).toBeDefined());
    return result.current.data!.pages[0].data.map((c) => c.id);
  }

  it("keeps a share revoked right after discovery out of the next Shared fetch", async () => {
    const client = new QueryClient();
    seedShared(client);
    renderProvider(client, ["/"]);
    act(() =>
      frameHandler()({
        type: "changed",
        items: [{ ...conv("revoked"), owner: "alice", permission_level: 1 }],
      }),
    );
    act(() => frameHandler()({ type: "removed", ids: ["revoked"] }));

    expect(await sharedFetchIds()).toEqual([]);
  });

  it("keeps a direct share downgraded to link access out of the next Shared fetch", async () => {
    // Alice's session is readable by link and shared with bob directly at edit.
    // Revoking the direct share leaves link access, so the stream sends a
    // permission downgrade rather than a removed frame.
    let navigate: ReturnType<typeof useNavigate> | null = null;
    function CaptureNavigate() {
      navigate = useNavigate();
      return null;
    }
    const client = new QueryClient();
    seedShared(client);
    render(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={["/"]}>
          <CaptureNavigate />
          <SessionUpdatesProvider>{null}</SessionUpdatesProvider>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    const directEdit = { ...conv("downgraded"), owner: "alice", permission_level: 2 };
    act(() => frameHandler()({ type: "changed", items: [directEdit] }));
    expect(sharedIds(client)).toEqual(["downgraded", "listed"]);

    act(() => navigate?.("/c/downgraded"));
    act(() => frameHandler()({ type: "snapshot", items: [directEdit, conv("listed")] }));
    act(() => frameHandler()({ type: "changed", items: [{ ...directEdit, permission_level: 1 }] }));

    expect(await sharedFetchIds()).toEqual([]);
  });

  it("keeps a direct share downgraded while not open out of the next Shared fetch", async () => {
    const client = new QueryClient();
    seedShared(client);
    renderProvider(client, ["/"]);
    const directEdit = { ...conv("downgraded"), owner: "alice", permission_level: 2 };
    act(() => frameHandler()({ type: "changed", items: [directEdit] }));
    act(() => frameHandler()({ type: "changed", items: [{ ...directEdit, permission_level: 1 }] }));

    expect(await sharedFetchIds()).toEqual([]);
  });

  it("reconciles the lists on access_changed without inserting the open session", () => {
    vi.useFakeTimers();
    try {
      const client = new QueryClient();
      seedShared(client);
      renderProvider(client, ["/c/link-shared"]);
      const invalidate = vi.spyOn(client, "invalidateQueries");
      const linkRead = { ...conv("link-shared"), owner: "alice", permission_level: 1 };
      act(() => frameHandler()({ type: "snapshot", items: [linkRead] }));

      // Alice shares it with bob directly at the same level: the row is unchanged.
      act(() => frameHandler()({ type: "access_changed", ids: ["link-shared"] }));
      act(() => vi.advanceTimersByTime(300)); // past the debounce

      expect(sharedIds(client)).toEqual(["listed"]);
      expect(invalidate).toHaveBeenCalledWith(
        expect.objectContaining({ queryKey: ["conversations"] }),
      );
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("SessionUpdatesProvider host changes", () => {
  it("invalidates cached session agents so shell inventories refresh", () => {
    const client = new QueryClient();
    seedConversations(client, ["conv_old"]);
    renderProvider(client, ["/c/conv_old"]);
    const invalidate = vi.spyOn(client, "invalidateQueries");

    act(() => frameHandler()({ type: "hosts_changed" }));

    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["hosts"] });
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["session-agent"] });
  });
});

describe("SessionUpdatesProvider comments fingerprint", () => {
  it("applies a page of watched rows without scanning the query cache per session", () => {
    const client = new QueryClient();
    const ids = Array.from({ length: sidebarConfig.sessionPageSize }, (_, i) => `conv_${i}`);
    seedConversations(client, ids);
    const key = ["conversation-backfill", ids[1]];
    client.setQueryData(key, conv(ids[1]));
    renderProvider(client, ["/"]);
    const handler = frameHandler();
    const items = ids.map((id) => wireItem(id, 1, 1_000));
    const scans = vi.spyOn(client.getQueryCache(), "getAll");
    onTestFinished(() => scans.mockRestore());

    act(() => handler({ type: "snapshot", items: items.slice(0, 1) }));
    const singleRowScans = scans.mock.calls.length;
    scans.mockClear();
    act(() => handler({ type: "snapshot", items }));

    expect(client.getQueryData<Conversation>(key)?.comments_count).toBe(1);
    expect(client.getQueryState(["conversation-backfill", ids[2]])).toBeUndefined();
    expect(scans.mock.calls.length).toBeLessThanOrEqual(singleRowScans);
  });

  it("refreshes only the changed sessions' comments, including per-file queries", () => {
    const client = new QueryClient();
    const ids = ["conv_a", "conv_b", "conv_c"];
    seedConversations(client, ids);
    renderProvider(client, ["/"]);
    const handler = frameHandler();
    const items = ids.map((id) => wireItem(id, 1, 1_000));
    act(() => handler({ type: "snapshot", items }));
    const fetchComments = vi.fn(async () => []);
    const stop = new QueryObserver(client, {
      queryKey: commentsQueryKey("conv_a"),
      queryFn: fetchComments,
      initialData: [],
      staleTime: Infinity,
    }).subscribe(() => {});
    onTestFinished(stop);
    const file = commentsQueryKey("conv_b", "file.txt");
    const unchanged = commentsQueryKey("conv_c");
    client.setQueryData(file, []);
    client.setQueryData(unchanged, []);

    act(() =>
      handler({
        type: "changed",
        items: [wireItem("conv_a", 2, 2_000), wireItem("conv_b", 1, 2_000), items[2]],
      }),
    );

    expect(fetchComments).toHaveBeenCalledTimes(1);
    expect(client.getQueryState(file)?.isInvalidated).toBe(true);
    expect(client.getQueryState(unchanged)?.isInvalidated).toBe(false);
  });

  it("invalidates the comments cache when a changed frame moves the fingerprint", () => {
    const client = new QueryClient();
    seedConversations(client, ["conv_a"]);
    renderProvider(client, ["/"]);
    const invalidate = vi.spyOn(client, "invalidateQueries");
    const handler = frameHandler();

    // First sight also invalidates: a mutation between the comments
    // query's fetch and this first frame would otherwise be swallowed as baseline.
    act(() => handler({ type: "snapshot", items: [wireItem("conv_a", 0, null)] }));
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["comments", "conv_a"] });
    invalidate.mockClear();

    // Another user added a comment: count 0 → 1. The stale cached comment
    // list must be invalidated (prefix key also covers per-file variants).
    act(() => handler({ type: "changed", items: [wireItem("conv_a", 1, 1_000)] }));
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["comments", "conv_a"] });
  });

  it("invalidates on an in-place edit (timestamp moves, count unchanged)", () => {
    // The agent marking a comment addressed changes no row count — the
    // updated_at bump alone must trigger the refresh.
    const client = new QueryClient();
    seedConversations(client, ["conv_a"]);
    renderProvider(client, ["/"]);
    const invalidate = vi.spyOn(client, "invalidateQueries");
    const handler = frameHandler();

    act(() => handler({ type: "snapshot", items: [wireItem("conv_a", 1, 1_000)] }));
    invalidate.mockClear(); // drop the first-sight invalidation
    act(() => handler({ type: "changed", items: [wireItem("conv_a", 1, 2_000)] }));
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["comments", "conv_a"] });
  });

  it("does not invalidate when a changed frame leaves the fingerprint alone", () => {
    // Unrelated row changes (title, status, liveness) must not churn the
    // comments cache — only fingerprint movement may invalidate.
    const client = new QueryClient();
    seedConversations(client, ["conv_a"]);
    renderProvider(client, ["/"]);
    const invalidate = vi.spyOn(client, "invalidateQueries");
    const handler = frameHandler();

    act(() => handler({ type: "snapshot", items: [wireItem("conv_a", 1, 1_000)] }));
    invalidate.mockClear(); // drop the first-sight invalidation
    act(() =>
      handler({
        type: "changed",
        items: [{ ...wireItem("conv_a", 1, 1_000), title: "renamed" }],
      }),
    );
    const commentsCalls = invalidate.mock.calls.filter(
      ([args]) => Array.isArray(args?.queryKey) && args.queryKey[0] === "comments",
    );
    // Zero comments-key invalidations proves an unchanged fingerprint is
    // inert; a call here means every row change would refetch comments.
    expect(commentsCalls).toEqual([]);
  });
});

describe("SessionUpdatesProvider project folders", () => {
  it("watches sessions that live only in a project folder's cache", () => {
    // A project folder fetches its members into ["project-sessions", <name>],
    // separate from the global list. Those ids must still be watched so the
    // stream delivers liveness (e.g. the "Needs response" elicitation count).
    const client = new QueryClient();
    seedConversations(client, ["conv_a"]);
    seedProjectFolder(client, "Sprint 42", ["conv_filed"]);
    renderProvider(client, ["/"]);
    expect(lastWatched()).toEqual(["conv_a", "conv_filed"]);
  });

  it("patches a project folder row in place from a changed frame", () => {
    const client = new QueryClient();
    seedProjectFolder(client, "Sprint 42", ["conv_filed"]);
    renderProvider(client, ["/"]);
    const handler = frameHandler();

    // A pending-elicitation bump must reach the folder's own cache so the row
    // flips to "Needs response" without a refetch.
    act(() =>
      handler({
        type: "changed",
        items: [{ ...conv("conv_filed"), pending_elicitations_count: 1 }],
      }),
    );

    const folder = client.getQueryData<ConversationsInfiniteData>([
      "project-sessions",
      "Sprint 42",
      "updated_at",
      false,
    ]);
    expect(folder!.pages[0].data[0]!.pending_elicitations_count).toBe(1);
  });

  it("keeps streamed archived rows in archived folder caches and drops them from live caches", () => {
    const client = new QueryClient();
    const row = { ...conv("conv_filed"), archived: true };
    const liveKey = ["project-sessions", "Sprint 42", "updated_at", false];
    const archivedKey = ["project-sessions", "Sprint 42", "updated_at", true];
    for (const key of [liveKey, archivedKey]) {
      client.setQueryData(key, {
        pages: [{ data: [row], has_more: false }],
        pageParams: [undefined],
      });
    }
    renderProvider(client, ["/"]);
    act(() => frameHandler()({ type: "changed", items: [{ ...row, title: "Renamed archive" }] }));

    expect(
      client.getQueryData<ConversationsInfiniteData>(archivedKey)!.pages[0].data[0]?.title,
    ).toBe("Renamed archive");
    expect(client.getQueryData<ConversationsInfiniteData>(liveKey)!.pages[0].data).toEqual([]);
  });

  it("evicts a removed session from a project folder's cache", () => {
    const client = new QueryClient();
    seedProjectFolder(client, "Sprint 42", ["conv_filed", "conv_other"]);
    renderProvider(client, ["/"]);
    const handler = frameHandler();

    act(() => handler({ type: "removed", ids: ["conv_filed"] }));

    const folder = client.getQueryData<ConversationsInfiniteData>([
      "project-sessions",
      "Sprint 42",
      "updated_at",
      false,
    ]);
    expect(folder!.pages[0].data.map((c) => c.id)).toEqual(["conv_other"]);
  });

  // The rows on the first page of a project folder's live list.
  const folderIds = (client: QueryClient, name: string) =>
    client
      .getQueryData<ConversationsInfiniteData>(["project-sessions", name, "updated_at", false])!
      .pages[0].data.map((c) => c.id);

  it("inserts a new session filed under the folder and holds it for the folder's fetch", () => {
    const client = new QueryClient();
    seedProjects(client);
    seedProjectFolder(client, "Sprint 42", ["conv_old"]);
    renderProvider(client, ["/"]);

    act(() =>
      frameHandler()({
        type: "changed",
        items: [{ ...conv("conv_new"), project_id: "proj_42", updated_at: 20 }],
      }),
    );

    expect(folderIds(client, "Sprint 42")).toEqual(["conv_new", "conv_old"]);
    // Held so the folder's lagging ?project= refetch can't drop it.
    expect(recentlyCreatedSessions.has("conv_new")).toBe(true);
  });

  it("inserts a new session filed under a folder at the folder's own sort position", () => {
    const client = new QueryClient();
    seedProjects(client);
    const key = ["project-sessions", "Sprint 42", "created_at", false];
    const filed = (id: string, created_at: number, updated_at: number) => ({
      ...conv(id),
      project_id: "proj_42",
      created_at,
      updated_at,
    });
    client.setQueryData(key, {
      pages: [
        {
          data: [filed("conv_30", 30, 10), filed("conv_10", 10, 30)],
          first_id: "conv_30",
          last_id: "conv_10",
          has_more: false,
        },
      ],
      pageParams: [undefined],
    } satisfies ConversationsInfiniteData);
    renderProvider(client, ["/"]);

    act(() => frameHandler()({ type: "changed", items: [filed("conv_new", 20, 40)] }));

    expect(
      client.getQueryData<ConversationsInfiniteData>(key)!.pages[0].data.map((c) => c.id),
    ).toEqual(["conv_30", "conv_new", "conv_10"]);
  });

  it.each([
    ["inserts the viewer's own", "me", ["conv_new", "conv_old"]],
    ["does not insert another user's", "alice", ["conv_old"]],
  ])("%s new session filed under the folder", (_case, owner, expected) => {
    const viewer = vi.spyOn(identity, "getCurrentUserId").mockReturnValue("me");
    onTestFinished(() => viewer.mockRestore());
    const client = new QueryClient();
    seedProjects(client);
    seedProjectFolder(client, "Sprint 42", ["conv_old"]);
    renderProvider(client, ["/"]);

    act(() =>
      frameHandler()({
        type: "changed",
        items: [{ ...conv("conv_new"), project_id: "proj_42", owner, updated_at: 20 }],
      }),
    );

    expect(folderIds(client, "Sprint 42")).toEqual(expected);
  });

  it("does not insert a new session into the folder's archived slice", () => {
    const client = new QueryClient();
    seedProjects(client);
    const archivedKey = ["project-sessions", "Sprint 42", "updated_at", true];
    client.setQueryData(archivedKey, {
      pages: [{ data: [], first_id: null, last_id: null, has_more: false }],
      pageParams: [undefined],
    } satisfies ConversationsInfiniteData);
    renderProvider(client, ["/"]);

    act(() =>
      frameHandler()({ type: "changed", items: [{ ...conv("conv_new"), project_id: "proj_42" }] }),
    );

    expect(client.getQueryData<ConversationsInfiniteData>(archivedKey)!.pages[0].data).toEqual([]);
  });

  it.each([
    ["filed under another folder", { project_id: "proj_other" }],
    ["unfiled", {}],
    ["a sub-agent session", { project_id: "proj_42", parent_session_id: "conv_parent" }],
  ])("does not insert a new session %s into the folder", (_label, fields) => {
    const client = new QueryClient();
    seedProjects(client);
    seedProjectFolder(client, "Sprint 42", ["conv_old"]);
    renderProvider(client, ["/"]);

    act(() => frameHandler()({ type: "changed", items: [{ ...conv("conv_new"), ...fields }] }));

    expect(folderIds(client, "Sprint 42")).toEqual(["conv_old"]);
  });

  it("does not refetch a cached search list for a new session its folder placed", () => {
    vi.useFakeTimers();
    try {
      const client = new QueryClient();
      seedProjects(client);
      seedProjectFolder(client, "Sprint 42", ["conv_old"]);
      // A search list may hold any row, so a session no list placed refetches it.
      client.setQueryData(["conversations", "sprint", false], {
        pages: [
          { data: [conv("conv_hit")], first_id: "conv_hit", last_id: "conv_hit", has_more: false },
        ],
        pageParams: [undefined],
      } satisfies ConversationsInfiniteData);
      renderProvider(client, ["/"]);
      const invalidate = vi.spyOn(client, "invalidateQueries");

      act(() =>
        frameHandler()({
          type: "changed",
          items: [{ ...conv("conv_new"), project_id: "proj_42", updated_at: 20 }],
        }),
      );
      act(() => vi.advanceTimersByTime(300)); // past the debounce

      expect(folderIds(client, "Sprint 42")).toEqual(["conv_new", "conv_old"]);
      expect(invalidatedKeys(client, invalidate)).toEqual([]);
    } finally {
      vi.useRealTimers();
    }
  });

  it("refetches the folder instead of inserting while its project id is not cached", () => {
    vi.useFakeTimers();
    try {
      const client = new QueryClient();
      // The projects list hasn't caught up with "Sprint 42" yet.
      client.setQueryData(["projects"], [{ id: "proj_other", name: "Other" }]);
      seedProjectFolder(client, "Sprint 42", ["conv_old"]);
      renderProvider(client, ["/"]);
      const invalidate = vi.spyOn(client, "invalidateQueries");

      act(() =>
        frameHandler()({
          type: "changed",
          items: [{ ...conv("conv_new"), project_id: "proj_42" }],
        }),
      );
      act(() => vi.advanceTimersByTime(300)); // past the debounce

      expect(folderIds(client, "Sprint 42")).toEqual(["conv_old"]);
      expect(recentlyCreatedSessions.has("conv_new")).toBe(false);
      expect(invalidatedKeys(client, invalidate)).toEqual([
        JSON.stringify(["project-sessions", "Sprint 42", "updated_at", false]),
      ]);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("SessionUpdatesProvider fingerprint pruning", () => {
  it("prunes de-watched sessions on snapshot so they re-baseline on return", () => {
    const client = new QueryClient();
    seedConversations(client, ["conv_a", "conv_b"]);
    renderProvider(client, ["/"]);
    const invalidate = vi.spyOn(client, "invalidateQueries");
    const handler = frameHandler();

    // Both sessions watched, fingerprints recorded.
    act(() =>
      handler({
        type: "snapshot",
        items: [wireItem("conv_a", 1, 1_000), wireItem("conv_b", 1, 1_000)],
      }),
    );
    // Watch-set narrowed (e.g. a search filter): the snapshot restates
    // only conv_a, so conv_b's fingerprint entry must be dropped.
    act(() => handler({ type: "snapshot", items: [wireItem("conv_a", 1, 1_000)] }));
    invalidate.mockClear();

    // conv_b returns with the SAME fingerprint as before. If pruning
    // regressed, the retained entry would match and skip invalidation —
    // missing any mutation that happened while conv_b was unwatched and
    // got reverted, and unbounding the map. First sight must re-fire.
    act(() => handler({ type: "changed", items: [wireItem("conv_b", 1, 1_000)] }));
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["comments", "conv_b"] });
  });
});

describe("SessionUpdatesProvider archive tombstone", () => {
  it("does not let a stale changed frame resurrect an archiving row", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue({
        ok: true,
        status: 200,
        json: async () => ({ ...conv("conv_a"), archived: true, updated_at: 10 }),
      }),
    );
    const client = new QueryClient();
    seedConversations(client, ["conv_a", "conv_b"]);
    client.setQueryData<ConversationsInfiniteData>(["conversations", "", true], {
      pages: [
        {
          data: [{ ...conv("conv_c"), archived: true }],
          first_id: "conv_c",
          last_id: "conv_c",
          has_more: false,
        },
      ],
      pageParams: [undefined],
    });
    renderProvider(client, ["/"]);
    const handler = frameHandler();
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    const archive = renderHook(() => useArchiveConversation(), { wrapper });

    archive.result.current.mutate({ id: "conv_a", archived: true });
    await waitFor(() => {
      expect(
        client
          .getQueryData<ConversationsInfiniteData>(["conversations", "", false])!
          .pages[0].data.map((row) => row.id),
      ).toEqual(["conv_b"]);
    });

    act(() =>
      handler({
        type: "changed",
        items: [{ ...conv("conv_a"), archived: false, title: "Late edit" }],
      }),
    );
    expect(
      client
        .getQueryData<ConversationsInfiniteData>(["conversations", "", false])!
        .pages[0].data.map((row) => row.id),
    ).toEqual(["conv_b"]);
    expect(
      client
        .getQueryData<ConversationsInfiniteData>(["conversations", "", true])!
        .pages[0].data.find((row) => row.id === "conv_a"),
    ).toMatchObject({ title: "Late edit", archived: true });
    await waitFor(() => expect(archive.result.current.isSuccess).toBe(true));
  });
});

describe("SessionUpdatesProvider rename in flight", () => {
  it("keeps a pending rename's title over a stale frame, then takes a later one once it lands", async () => {
    let resolvePatch: (value: unknown) => void = () => {};
    vi.stubGlobal(
      "fetch",
      vi.fn().mockReturnValueOnce(
        new Promise((resolve) => {
          resolvePatch = resolve;
        }),
      ),
    );
    const client = new QueryClient();
    const renaming = { ...conv("conv_a"), title: "Old name" };
    client.setQueryData<ConversationsInfiniteData>(["conversations", "", false], {
      pages: [{ data: [renaming], first_id: "conv_a", last_id: "conv_a", has_more: false }],
      pageParams: [undefined],
    });
    renderProvider(client, ["/"]);
    const handler = frameHandler();
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    const rename = renderHook(() => useRenameConversation(), { wrapper });
    const row = () =>
      client
        .getQueryData<ConversationsInfiniteData>(["conversations", "", false])!
        .pages[0].data.find((c) => c.id === "conv_a");

    rename.result.current.mutate({ id: "conv_a", title: "New name" });
    await waitFor(() => expect(row()?.title).toBe("New name"));
    // Built from a read before the rename landed.
    act(() => handler({ type: "changed", items: [{ ...renaming, updated_at: 5 }] }));
    expect(row()?.title).toBe("New name");

    resolvePatch({
      ok: true,
      status: 200,
      json: async () => ({ ...renaming, title: "New name", updated_at: 10 }),
    });
    await waitFor(() => expect(rename.result.current.isSuccess).toBe(true));
    // Once it has settled, a later title from elsewhere shows.
    act(() =>
      handler({
        type: "changed",
        items: [{ ...renaming, title: "Edited elsewhere", updated_at: 20 }],
      }),
    );
    expect(row()?.title).toBe("Edited elsewhere");
  });
});

describe("SessionUpdatesProvider move-to-project in flight", () => {
  it("does not let a stale changed frame move a moving row back to its old project", async () => {
    let resolvePatch: (value: unknown) => void = () => {};
    vi.stubGlobal(
      "fetch",
      vi
        .fn()
        .mockResolvedValueOnce({
          ok: true,
          status: 200,
          json: async () => ({
            object: "list",
            data: [
              { id: "p_old", name: "Old" },
              { id: "p_new", name: "New" },
            ],
          }),
        })
        .mockReturnValueOnce(
          new Promise((resolve) => {
            resolvePatch = resolve;
          }),
        ),
    );
    const client = new QueryClient();
    client.setQueryData(
      ["projects"],
      [
        { id: "p_old", name: "Old" },
        { id: "p_new", name: "New" },
      ],
    );
    const moving = { ...conv("conv_a"), project_id: "p_old" };
    client.setQueryData<ConversationsInfiniteData>(["conversations", "", false], {
      pages: [{ data: [moving], first_id: "conv_a", last_id: "conv_a", has_more: false }],
      pageParams: [undefined],
    });
    renderProvider(client, ["/"]);
    const handler = frameHandler();
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    const move = renderHook(() => useMoveToProject(), { wrapper });
    const row = () =>
      client
        .getQueryData<ConversationsInfiniteData>(["conversations", "", false])!
        .pages[0].data.find((c) => c.id === "conv_a");

    move.result.current.mutate({ id: "conv_a", project: "New" });
    await waitFor(() => expect(row()?.project_id).toBe("p_new"));

    // Built from a read that predates the PATCH commit.
    act(() => handler({ type: "changed", items: [{ ...moving, title: "Late edit" }] }));
    expect(row()).toMatchObject({ project_id: "p_new", title: "Late edit" });

    resolvePatch({
      ok: true,
      status: 200,
      json: async () => ({ ...moving, project_id: "p_new", updated_at: 10 }),
    });
    await waitFor(() => expect(move.result.current.isSuccess).toBe(true));
  });
});

describe("SessionUpdatesProvider mute in flight", () => {
  it.each([
    { muted: true, success: true },
    { muted: false, success: true },
    { muted: true, success: false },
    { muted: false, success: false },
  ])(
    "keeps mute=$muted through stale frames until the reindex window passes, success=$success",
    async ({ muted, success }) => {
      let resolvePatch!: (value: unknown) => void;
      vi.stubGlobal(
        "fetch",
        vi.fn(
          () =>
            new Promise((resolve) => {
              resolvePatch = resolve;
            }),
        ),
      );
      const client = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
      const original: Conversation = {
        ...conv("conv_a"),
        labels: muted ? {} : { [MUTED_LABEL_KEY]: "1" },
      };
      const key = ["conversations", "", false];
      client.setQueryData<ConversationsInfiniteData>(key, {
        pages: [{ data: [original], first_id: original.id, last_id: original.id, has_more: false }],
        pageParams: [undefined],
      });
      renderProvider(client, ["/"]);
      const handler = frameHandler();
      const wrapper = ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      );
      const mute = renderHook(() => useSetConversationMuted(), { wrapper });
      const row = () => client.getQueryData<ConversationsInfiniteData>(key)!.pages[0].data[0];
      act(() => mute.result.current.mutate({ id: original.id, muted }));
      await waitFor(() => expect(resolvePatch).toBeDefined());
      act(() =>
        handler({
          type: "changed",
          items: [
            { ...original, labels: { ...original.labels, other: "new" }, title: "Late edit" },
          ],
        }),
      );
      expect(row().labels[MUTED_LABEL_KEY]).toBe(muted ? "1" : undefined);
      expect(row().title).toBe("Late edit");
      resolvePatch({
        ok: success,
        status: success ? 200 : 500,
        json: async () => ({ labels: muted ? { [MUTED_LABEL_KEY]: "1" } : {} }),
      });
      await waitFor(() => expect(client.isMutating()).toBe(0));
      const saved = success ? muted : !muted;
      expect(row().labels).toEqual({ other: "new", ...(saved ? { [MUTED_LABEL_KEY]: "1" } : {}) });
      // A frame read before the save, or from a lagging index, can still arrive
      // after it settles; it can't undo the saved preference.
      act(() => handler({ type: "changed", items: [original] }));
      expect(row().labels).toEqual(saved ? { [MUTED_LABEL_KEY]: "1" } : {});
      expect(isConversationMuted(row())).toBe(saved);
      // Once the reindex window passes, a frame reports another device's change.
      const later = performance.now() + MUTE_REINDEX_GRACE_MS;
      const clock = vi.spyOn(performance, "now").mockReturnValue(later);
      onTestFinished(() => clock.mockRestore());
      const remote = !saved;
      act(() =>
        handler({
          type: "changed",
          items: [{ ...original, labels: remote ? { [MUTED_LABEL_KEY]: "1" } : {} }],
        }),
      );
      expect(isConversationMuted(row())).toBe(remote);
    },
  );
});

describe("SessionUpdatesProvider mute recheck", () => {
  it("re-reads only the lists holding a session once a frame it masked has aged out", () => {
    vi.useFakeTimers();
    try {
      const client = new QueryClient();
      const key = ["conversations", "", false];
      seedConversations(client, ["conv_a", "conv_b"]);
      seedProjectFolder(client, "Alpha", ["conv_x"]);
      beginMuteSave("conv_a", true);
      settleMuteSave("conv_a", true);
      client.setQueryData<ConversationsInfiniteData>(key, (old) => ({
        ...old!,
        pages: old!.pages.map((page) => ({
          ...page,
          data: page.data.map((row) =>
            row.id === "conv_a" ? { ...row, labels: { [MUTED_LABEL_KEY]: "1" } } : row,
          ),
        })),
      }));
      renderProvider(client, ["/"]);
      const invalidate = vi.spyOn(client, "invalidateQueries");

      // Another device unmutes it before this tab's save could have reindexed.
      act(() => frameHandler()({ type: "changed", items: [conv("conv_a")] }));
      expect(isConversationMuted({ id: "conv_a" })).toBe(true);
      act(() => vi.advanceTimersByTime(MUTE_REINDEX_GRACE_MS - 1));
      expect(invalidatedKeys(client, invalidate)).toEqual([]);

      act(() => vi.advanceTimersByTime(1 + 300)); // the window, then the reconcile debounce
      expect(invalidatedKeys(client, invalidate)).toEqual([JSON.stringify(key)]);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("SessionUpdatesProvider open-session row", () => {
  it.each([true, false])(
    "applies a remote archive change (archived: %s) to the fetched row, keeping its owner",
    (archived) => {
      const client = new QueryClient();
      seedConversations(client, ["conv_a"]);
      const key = ["conversation-backfill", "conv_old"];
      client.setQueryData<Conversation>(key, {
        ...conv("conv_old"),
        owner: "teammate",
        archived: !archived,
      });
      renderProvider(client, ["/c/conv_old"]);

      act(() =>
        frameHandler()({
          type: "changed",
          items: [{ ...conv("conv_old"), owner: null, archived }],
        }),
      );

      expect(client.getQueryData<Conversation>(key)).toMatchObject({ archived, owner: "teammate" });
    },
  );

  it("applies a remote rename to the fetched row, keeping its owner", () => {
    const client = new QueryClient();
    seedConversations(client, ["conv_a"]);
    const key = ["conversation-backfill", "conv_old"];
    client.setQueryData<Conversation>(key, {
      ...conv("conv_old"),
      archived: true,
      owner: "teammate",
    });
    renderProvider(client, ["/c/conv_old"]);

    act(() =>
      frameHandler()({
        type: "changed",
        items: [
          { ...conv("conv_old"), archived: true, owner: null, title: "Renamed", updated_at: 99 },
        ],
      }),
    );

    expect(client.getQueryData<Conversation>(key)).toMatchObject({
      title: "Renamed",
      updated_at: 99,
      archived: true,
      owner: "teammate",
    });
  });

  it.each([
    [0, 1],
    [1, 0],
  ])(
    "applies a remote approval count change (%i → %i) to a fetched shared row",
    (before, after) => {
      const client = new QueryClient();
      seedConversations(client, ["conv_a"]);
      const key = ["conversation-backfill", "conv_old"];
      const row: Conversation = {
        ...conv("conv_old"),
        owner: "teammate",
        permission_level: 1,
        pending_elicitations_count: before,
      };
      client.setQueryData<Conversation>(key, row);
      renderProvider(client, ["/c/conv_old"]);

      act(() =>
        frameHandler()({
          type: "changed",
          items: [
            {
              ...conv("conv_old"),
              owner: null,
              permission_level: null,
              pending_elicitations_count: after,
            },
          ],
        }),
      );

      expect(client.getQueryData<Conversation>(key)).toMatchObject({
        owner: "teammate",
        permission_level: 1,
        pending_elicitations_count: after,
      });
    },
  );

  it("leaves an unchanged fetched row as it is", () => {
    const client = new QueryClient();
    seedConversations(client, ["conv_a"]);
    const key = ["conversation-backfill", "conv_old"];
    const row: Conversation = { ...conv("conv_old"), archived: true };
    client.setQueryData<Conversation>(key, row);
    renderProvider(client, ["/c/conv_old"]);
    const writes = vi.fn();
    const unsubscribe = client.getQueryCache().subscribe((event) => {
      if (event.type === "updated" && event.query.queryKey[0] === "conversation-backfill") writes();
    });

    act(() =>
      frameHandler()({ type: "changed", items: [{ ...conv("conv_old"), archived: true }] }),
    );

    expect(client.getQueryData<Conversation>(key)).toBe(row);
    expect(writes).not.toHaveBeenCalled();
    unsubscribe();
  });

  it("drops a remotely removed session's fetched row", () => {
    const client = new QueryClient();
    seedConversations(client, ["conv_a"]);
    const key = ["conversation-backfill", "conv_old"];
    client.setQueryData<Conversation>(key, { ...conv("conv_old"), archived: true });
    renderProvider(client, ["/c/conv_old"]);

    act(() => frameHandler()({ type: "removed", ids: ["conv_old"] }));

    expect(client.getQueryData(key)).toBeNull();
  });

  it("keeps a removed session's row gone when its outstanding fetch answers late", async () => {
    const client = new QueryClient();
    seedConversations(client, ["conv_a"]);
    const key = ["conversation-backfill", "conv_old"];
    let answer: (row: Conversation) => void = () => undefined;
    const fetching = client.fetchQuery<Conversation | null>({
      queryKey: key,
      queryFn: () =>
        new Promise<Conversation>((resolve) => {
          answer = resolve;
        }),
    });
    renderProvider(client, ["/c/conv_old"]);

    act(() => frameHandler()({ type: "removed", ids: ["conv_old"] }));
    answer({ ...conv("conv_old"), archived: true });
    await fetching.catch(() => undefined);

    expect(client.getQueryData(key)).toBeNull();
  });

  it.each([true, false].flatMap((archived) => [true, false].map((changed) => [archived, changed])))(
    "keeps a streamed archive flag (archived: %s, changed: %s) and the owner over a late refetch",
    async (archived, changed) => {
      const client = new QueryClient();
      seedConversations(client, ["conv_a"]);
      const key = ["conversation-backfill", "conv_old"];
      client.setQueryData<Conversation>(key, {
        ...conv("conv_old"),
        owner: "teammate",
        archived: changed ? !archived : archived,
      });
      let answer: (row: Conversation) => void = () => undefined;
      // Served before the frame: it carries the opposite flag, even when the
      // frame matches the row (an archive and its undo between two rescans).
      const refetching = client.fetchQuery<Conversation | null>({
        queryKey: key,
        queryFn: () =>
          new Promise<Conversation>((resolve) => {
            answer = resolve;
          }),
      });
      renderProvider(client, ["/c/conv_old"]);

      act(() =>
        frameHandler()({
          type: "changed",
          items: [{ ...conv("conv_old"), owner: null, archived }],
        }),
      );
      answer({ ...conv("conv_old"), archived: !archived });
      await refetching.catch(() => undefined);

      expect(client.getQueryData<Conversation>(key)).toMatchObject({ archived, owner: "teammate" });
    },
  );

  it("restarts a first fetch that a streamed archive change may postdate", async () => {
    const client = new QueryClient();
    seedConversations(client, ["conv_a"]);
    const key = ["conversation-backfill", "conv_old"];
    const answers: ((row: Conversation) => void)[] = [];
    // The sidebar's open-session query, still on its first fetch.
    const observer = new QueryObserver<Conversation | null>(client, {
      queryKey: key,
      queryFn: () =>
        new Promise<Conversation>((resolve) => {
          answers.push(resolve);
        }),
    });
    const unsubscribe = observer.subscribe(() => undefined);
    renderProvider(client, ["/c/conv_old"]);

    act(() =>
      frameHandler()({ type: "changed", items: [{ ...conv("conv_old"), archived: true }] }),
    );
    await waitFor(() => expect(answers).toHaveLength(2));
    answers[0]({ ...conv("conv_old"), archived: false });
    answers[1]({ ...conv("conv_old"), archived: true });

    await waitFor(() => expect(client.getQueryData<Conversation>(key)?.archived).toBe(true));
    unsubscribe();
  });
});

describe("SessionUpdatesProvider list invalidation", () => {
  it("refetches only the lists a remote removal emptied a slot in", () => {
    // Another client deleting a session must backfill the lists that held it and
    // refresh the Archived view's project picker; other folders are untouched.
    vi.useFakeTimers();
    try {
      const client = new QueryClient();
      seedConversations(client, ["conv_a"]);
      seedFolder(client, "Alpha", ["conv_x"]);
      client.setQueryData(["archived-project-names"], []);
      renderProvider(client, ["/"]);
      const invalidate = vi.spyOn(client, "invalidateQueries");
      const handler = frameHandler();

      act(() => handler({ type: "removed", ids: ["conv_a"] }));
      act(() => vi.advanceTimersByTime(300)); // past the debounce

      expect(invalidatedKeys(client, invalidate)).toEqual([
        JSON.stringify(["archived-project-names"]),
        JSON.stringify(["conversations", "", false]),
      ]);
    } finally {
      vi.useRealTimers();
    }
  });

  it("patches a background session's updated_at bump without refetching the lists", () => {
    // Running agents bump updated_at on every tick; each list view sorts its
    // own rows, so a refetch would only re-read every list for nothing.
    vi.useFakeTimers();
    try {
      const client = new QueryClient();
      seedConversations(client, ["conv_a", "conv_b"]);
      renderProvider(client, ["/"]);
      const invalidate = vi.spyOn(client, "invalidateQueries");
      const handler = frameHandler();

      act(() => handler({ type: "changed", items: [{ id: "conv_b", updated_at: 5 }] }));
      act(() => vi.advanceTimersByTime(5_000));

      expect(listInvalidations(invalidate)).toEqual([]);
      const rows = client.getQueryData<ConversationsInfiniteData>(["conversations", "", false]);
      expect(rows?.pages[0].data.find((row) => row.id === "conv_b")?.updated_at).toBe(5);
    } finally {
      vi.useRealTimers();
    }
  });

  it("still reconciles the lists once a minute while frames keep arriving", () => {
    // Each frame's cache write restarts the lists' own polls, so a steadily
    // running session would otherwise keep new and out-of-window sessions
    // from ever appearing.
    vi.useFakeTimers();
    try {
      const client = new QueryClient();
      seedConversations(client, ["conv_a", "conv_b"]);
      renderProvider(client, ["/"]);
      const invalidate = vi.spyOn(client, "invalidateQueries");
      const handler = frameHandler();
      const tick = (updatedAt: number) => {
        act(() => handler({ type: "changed", items: [{ id: "conv_b", updated_at: updatedAt }] }));
        act(() => vi.advanceTimersByTime(10_000));
      };

      // Frames at 0 s … 50 s.
      for (let t = 1; t <= 6; t += 1) tick(t);
      expect(listInvalidations(invalidate)).toEqual([]);

      tick(7); // 60 s
      expect(invalidate).toHaveBeenCalledWith(
        expect.objectContaining({ queryKey: ["conversations"] }),
      );
      expect(invalidate).toHaveBeenCalledWith({ queryKey: ["project-sessions"] });
      const firstRound = listInvalidations(invalidate).length;

      // 70 s … 110 s: within a minute of that round.
      for (let t = 8; t <= 12; t += 1) tick(t);
      expect(listInvalidations(invalidate)).toHaveLength(firstRound);
    } finally {
      vi.useRealTimers();
    }
  });

  it("does not treat a watched sub-agent child as a new session", () => {
    // Children are watched for their tree views but never appear in a list,
    // so their changes must not trigger a list refetch.
    vi.useFakeTimers();
    try {
      const client = new QueryClient();
      seedConversations(client, ["conv_a"]);
      renderProvider(client, ["/"]);
      const invalidate = vi.spyOn(client, "invalidateQueries");
      const handler = frameHandler();

      act(() =>
        handler({
          type: "changed",
          items: [{ ...conv("child_1"), parent_session_id: "conv_a", status: "running" }],
        }),
      );
      act(() => vi.advanceTimersByTime(5_000));

      expect(listInvalidations(invalidate)).toEqual([]);
      // Its tree view still refreshes.
      expect(invalidate).toHaveBeenCalledWith({ queryKey: childSessionsQueryKey("conv_a") });
    } finally {
      vi.useRealTimers();
    }
  });

  it("places a new filed session in its cached folder without refetching any list", () => {
    vi.useFakeTimers();
    try {
      const client = new QueryClient();
      seedConversations(client, ["conv_a"]);
      seedProjects(client);
      seedFolder(client, "Sprint 42", ["conv_s"]);
      seedFolder(client, "Other", ["conv_o"]);
      renderProvider(client, ["/"]);
      const invalidate = vi.spyOn(client, "invalidateQueries");
      const handler = frameHandler();

      act(() =>
        handler({
          type: "changed",
          items: [{ ...conv("conv_new"), project_id: "proj_42", labels: {}, updated_at: 20 }],
        }),
      );
      act(() => vi.advanceTimersByTime(300)); // past the debounce

      // The flat list and the session's own folder both placed the row.
      expect(invalidatedKeys(client, invalidate)).toEqual([]);
      const folderIds = (name: string) =>
        client
          .getQueryData<ConversationsInfiniteData>(["project-sessions", name, "updated_at", false])!
          .pages[0].data.map((c) => c.id);
      expect(folderIds("Sprint 42")).toEqual(["conv_new", "conv_s"]);
      expect(folderIds("Other")).toEqual(["conv_o"]);
      // Held for the folder's own fetch, which can lag the write like the flat list's.
      expect(recentlyCreatedSessions.has("conv_new")).toBe(true);
    } finally {
      vi.useRealTimers();
      clearRecentlyCreated();
    }
  });

  it("patches a label no list filters on without refetching any list", () => {
    // Server-written error labels churn on a busy failing session.
    vi.useFakeTimers();
    try {
      const client = new QueryClient();
      seedConversations(client, ["conv_a"]);
      seedProjects(client);
      seedFolder(client, "Sprint 42", ["conv_s"], true);
      seedFolder(client, "Other", ["conv_o"]);
      renderProvider(client, ["/"]);
      const invalidate = vi.spyOn(client, "invalidateQueries");
      const handler = frameHandler();

      act(() =>
        handler({
          type: "changed",
          items: [
            {
              ...conv("conv_s"),
              project_id: "proj_42",
              labels: { "omnigent.last_task_error_code": "rate_limited" },
            },
          ],
        }),
      );
      act(() => vi.advanceTimersByTime(5_000));

      expect(listInvalidations(invalidate)).toEqual([]);
      const folderRows = client.getQueryData<ConversationsInfiniteData>([
        "project-sessions",
        "Sprint 42",
        "updated_at",
        false,
      ]);
      expect(folderRows?.pages[0].data[0].labels["omnigent.last_task_error_code"]).toBe(
        "rate_limited",
      );
    } finally {
      vi.useRealTimers();
    }
  });

  it("places a remotely moved session in its new folder and refetches only the folder it left", () => {
    vi.useFakeTimers();
    try {
      const client = new QueryClient();
      seedConversations(client, ["conv_a"]);
      seedProjects(client);
      seedFolder(client, "Sprint 42", ["conv_s"], true);
      seedFolder(client, "Other", ["conv_o1", "conv_o2"], true);
      seedFolder(client, "Third", ["conv_t"]);
      renderProvider(client, ["/"]);
      const invalidate = vi.spyOn(client, "invalidateQueries");
      const handler = frameHandler();

      // A move keeps the session's age: it sorts between Other's rows (10 and 9).
      act(() =>
        handler({
          type: "changed",
          items: [{ ...conv("conv_s"), project_id: "proj_other", updated_at: 9.5 }],
        }),
      );
      act(() => vi.advanceTimersByTime(300));

      expect(invalidatedKeys(client, invalidate)).toEqual([
        JSON.stringify(["project-sessions", "Sprint 42", "updated_at", false]),
      ]);
      expect(
        client
          .getQueryData<ConversationsInfiniteData>([
            "project-sessions",
            "Other",
            "updated_at",
            false,
          ])!
          .pages[0].data.map((c) => c.id),
      ).toEqual(["conv_o1", "conv_s", "conv_o2"]);
    } finally {
      vi.useRealTimers();
      clearRecentlyCreated();
    }
  });

  it("leaves a moved session that sorts onto a folder's second page to its refetch", () => {
    vi.useFakeTimers();
    try {
      const client = new QueryClient();
      seedConversations(client, ["conv_s"]);
      seedProjects(client);
      seedFolder(client, "Sprint 42", ["conv_s"], true);
      const otherKey = ["project-sessions", "Other", "updated_at", false];
      const page = (ids: string[], top: number, hasMore: boolean): ConversationsPage => ({
        data: ids.map((id, i) => ({ ...conv(id), project_id: "proj_other", updated_at: top - i })),
        first_id: ids[0],
        last_id: ids.at(-1)!,
        has_more: hasMore,
      });
      client.setQueryData(otherKey, {
        pages: [page(["conv_o1", "conv_o2"], 10, true), page(["conv_o3", "conv_o4"], 8, false)],
        pageParams: [undefined, "conv_o2"],
      } satisfies ConversationsInfiniteData);
      renderProvider(client, ["/"]);
      const invalidate = vi.spyOn(client, "invalidateQueries");

      // Older than Other's first page: it sorts between that folder's rows 8 and 7.
      act(() =>
        frameHandler()({
          type: "changed",
          items: [{ ...conv("conv_s"), project_id: "proj_other", updated_at: 7.5 }],
        }),
      );
      act(() => vi.advanceTimersByTime(300));

      // The fetch keep-alive holds only the first page, so the row isn't shown
      // there to be dropped later; both folders refetch.
      expect(
        client
          .getQueryData<ConversationsInfiniteData>(otherKey)!
          .pages.map((p) => p.data.map((c) => c.id)),
      ).toEqual([
        ["conv_o1", "conv_o2"],
        ["conv_o3", "conv_o4"],
      ]);
      expect(recentlyCreatedSessions.has("conv_s")).toBe(false);
      expect(invalidatedKeys(client, invalidate)).toEqual([
        JSON.stringify(otherKey),
        JSON.stringify(["project-sessions", "Sprint 42", "updated_at", false]),
      ]);
    } finally {
      vi.useRealTimers();
      clearRecentlyCreated();
    }
  });

  it("leaves a watched session that sorts below a folder's loaded rows for its page", () => {
    vi.useFakeTimers();
    try {
      const client = new QueryClient();
      seedProjects(client);
      // Loaded elsewhere, this older member sits on a folder page not loaded yet.
      const older = { ...conv("conv_old"), project_id: "proj_42", updated_at: 1 };
      client.setQueryData(["conversations", "", false], {
        pages: [{ data: [older], first_id: "conv_old", last_id: "conv_old", has_more: false }],
        pageParams: [undefined],
      } satisfies ConversationsInfiniteData);
      seedFolder(client, "Sprint 42", ["conv_s1", "conv_s2"], true, true);
      renderProvider(client, ["/"]);
      const invalidate = vi.spyOn(client, "invalidateQueries");

      // A replayed frame for it is no reason to pull it onto the loaded page.
      act(() => frameHandler()({ type: "changed", items: [older] }));
      act(() => vi.advanceTimersByTime(300));

      expect(
        client
          .getQueryData<ConversationsInfiniteData>([
            "project-sessions",
            "Sprint 42",
            "updated_at",
            false,
          ])!
          .pages[0].data.map((c) => c.id),
      ).toEqual(["conv_s1", "conv_s2"]);
      expect(recentlyCreatedSessions.has("conv_old")).toBe(false);
      expect(invalidatedKeys(client, invalidate)).toEqual([]);
    } finally {
      vi.useRealTimers();
    }
  });

  it("doesn't restore a remotely moved session to the folder it left once no list holds it", async () => {
    const client = new QueryClient();
    seedProjects(client);
    seedFolder(client, "Sprint 42", ["conv_s"], true);
    renderProvider(client, ["/"]);
    const handler = frameHandler();
    const key = ["project-sessions", "Sprint 42", "updated_at", false];
    const fresh = { ...conv("conv_new"), updated_at: 20 };
    act(() => handler({ type: "changed", items: [{ ...fresh, project_id: "proj_42" }] }));
    // Moved to Other, whose folder isn't loaded, while Sprint 42 still holds it.
    act(() => handler({ type: "changed", items: [{ ...fresh, project_id: "proj_other" }] }));
    const response = {
      data: [{ ...conv("conv_s"), project_id: "proj_42" }],
      first_id: "conv_s",
      last_id: "conv_s",
      has_more: false,
    };
    vi.stubGlobal(
      "fetch",
      vi.fn(() => Promise.resolve(new Response(JSON.stringify(response)))),
    );
    // Sprint 42's refetches: the first one drops the last cached copy...
    for (let round = 0; round < 2; round++) {
      // eslint-disable-next-line no-await-in-loop
      const page = await fetchProjectSessionsPage("Sprint 42", client);
      client.setQueryData(key, { pages: [page], pageParams: [undefined] });
      expect(page.data.map((c) => c.id)).toEqual(["conv_s"]);
    }
    // ...and the second still finds the keep-alive's own copy filed under Other.
    expect(recentlyCreatedSessions.get("conv_new")?.project_id).toBe("proj_other");
    clearRecentlyCreated();
  });

  it("keeps the server's row as the kept-alive copy, so a failed archive leaves it listed", async () => {
    let settlePatch: (res: Response) => void = () => {};
    const lagging = {
      data: [{ ...conv("conv_s"), project_id: "proj_42" }],
      first_id: "conv_s",
      last_id: "conv_s",
      has_more: false,
    };
    const fetchMock = vi.fn((_input: RequestInfo | URL, init?: RequestInit) =>
      init?.method === "PATCH"
        ? new Promise<Response>((resolve) => {
            settlePatch = resolve;
          })
        : Promise.resolve(new Response(JSON.stringify(lagging))),
    );
    vi.stubGlobal("fetch", fetchMock);
    const client = new QueryClient();
    seedProjects(client);
    seedFolder(client, "Sprint 42", ["conv_s"], true);
    renderProvider(client, ["/"]);
    const handler = frameHandler();
    const fresh = { ...conv("conv_new"), project_id: "proj_42", updated_at: 20 };
    act(() => handler({ type: "changed", items: [fresh] }));
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    const archive = renderHook(() => useArchiveConversation(), { wrapper });

    archive.result.current.mutate({ id: "conv_new", archived: true });
    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith(
        expect.anything(),
        expect.objectContaining({ method: "PATCH" }),
      ),
    );
    // A frame while the archive is in flight shows the row archived, then the archive fails.
    act(() => handler({ type: "changed", items: [{ ...fresh, title: "Late edit" }] }));
    settlePatch(new Response(JSON.stringify({ error: { message: "nope" } }), { status: 400 }));
    await waitFor(() => expect(archive.result.current.isError).toBe(true));
    // The folder's lagging refetch has dropped the last cached copy.
    client.setQueryData(["project-sessions", "Sprint 42", "updated_at", false], {
      pages: [lagging],
      pageParams: [undefined],
    });

    const page = await fetchProjectSessionsPage("Sprint 42", client);
    expect(page.data.map((c) => c.id)).toEqual(["conv_new", "conv_s"]);
    clearRecentlyCreated();
  });

  it("refetches only the folder whose next-page cursor row moved", () => {
    vi.useFakeTimers();
    try {
      const client = new QueryClient();
      seedConversations(client, ["conv_a"]);
      seedProjects(client);
      seedFolder(client, "Sprint 42", ["conv_s1", "conv_s2"], true, true);
      seedFolder(client, "Other", ["conv_o1", "conv_o2"], true, true);
      renderProvider(client, ["/"]);
      const invalidate = vi.spyOn(client, "invalidateQueries");
      const handler = frameHandler();

      act(() =>
        handler({
          type: "changed",
          items: [{ ...conv("conv_s2"), project_id: "proj_42", updated_at: 50 }],
        }),
      );
      act(() => vi.advanceTimersByTime(300));

      expect(invalidatedKeys(client, invalidate)).toEqual([
        JSON.stringify(["project-sessions", "Sprint 42", "updated_at", false]),
      ]);
    } finally {
      vi.useRealTimers();
    }
  });

  it("merges the lists several frames name into one round", () => {
    vi.useFakeTimers();
    try {
      const client = new QueryClient();
      seedConversations(client, ["conv_a"]);
      seedProjects(client);
      seedFolder(client, "Sprint 42", ["conv_s"], true);
      seedFolder(client, "Other", ["conv_o"], true);
      seedFolder(client, "Third", ["conv_t"], true);
      renderProvider(client, ["/"]);
      const invalidate = vi.spyOn(client, "invalidateQueries");
      const handler = frameHandler();

      // Two archives elsewhere, one frame each.
      act(() =>
        handler({
          type: "changed",
          items: [{ ...conv("conv_s"), project_id: "proj_42", archived: true }],
        }),
      );
      act(() =>
        handler({
          type: "changed",
          items: [{ ...conv("conv_o"), project_id: "proj_other", archived: true }],
        }),
      );
      act(() => vi.advanceTimersByTime(300));

      expect(listInvalidations(invalidate)).toHaveLength(1);
      expect(invalidatedKeys(client, invalidate)).toEqual([
        JSON.stringify(["project-sessions", "Other", "updated_at", false]),
        JSON.stringify(["project-sessions", "Sprint 42", "updated_at", false]),
      ]);
    } finally {
      vi.useRealTimers();
    }
  });

  it.each([
    ["an unpin", { "omnigent.pinned": "1" }, {}],
    ["a pin", {}, { "omnigent.pinned": "1" }],
  ])("does not reconcile the pinned list for a remote %s", (_case, before, after) => {
    vi.useFakeTimers();
    try {
      const client = new QueryClient();
      seedConversations(client, ["conv_a"]);
      client.setQueryData<ConversationsInfiniteData>(["conversations", "", false], (old) =>
        old
          ? { ...old, pages: [{ ...old.pages[0], data: [{ ...conv("conv_a"), labels: before }] }] }
          : old,
      );
      client.setQueryData(["pinned-conversations"], {
        conversations:
          Object.keys(before).length > 0 ? [{ ...conv("conv_a"), labels: before }] : [],
        filterHonored: true,
      });
      renderProvider(client, ["/"]);
      const invalidate = vi.spyOn(client, "invalidateQueries");
      const handler = frameHandler();

      act(() => handler({ type: "changed", items: [{ ...conv("conv_a"), labels: after }] }));
      act(() => vi.advanceTimersByTime(300));

      expect(invalidatedKeys(client, invalidate)).not.toContain(
        JSON.stringify(["pinned-conversations"]),
      );
    } finally {
      vi.useRealTimers();
    }
  });

  it("reconciles every list when the open session's access level changes", () => {
    vi.useFakeTimers();
    try {
      const client = new QueryClient();
      seedConversations(client, ["conv_a"]);
      seedFolder(client, "Other", ["conv_o"]);
      renderProvider(client, ["/c/conv_a"]);
      const invalidate = vi.spyOn(client, "invalidateQueries");
      const handler = frameHandler();

      client.setQueryData(["archived-project-names"], []);
      invalidate.mockClear();
      act(() => handler({ type: "changed", items: [{ ...conv("conv_a"), permission_level: 1 }] }));
      act(() => handler({ type: "changed", items: [{ ...conv("conv_a"), permission_level: 4 }] }));
      act(() => vi.advanceTimersByTime(300));

      // Every session list the access change could reach; the pinned list is not reconciled.
      expect(invalidatedKeys(client, invalidate)).toEqual([
        JSON.stringify(["archived-project-names"]),
        JSON.stringify(["conversations", "", false]),
        JSON.stringify(["project-sessions", "Other", "updated_at", false]),
      ]);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("SessionUpdatesProvider archived snapshot", () => {
  it("reports a streamed unarchive once, not on every later frame", async () => {
    vi.useFakeTimers();
    try {
      // No live list is cached: an unarchive that refetched one would hold the
      // reconcile round open and hide a repeated picker transition.
      const client = new QueryClient();
      // The Archived scope is a snapshot: its rows stay frozen at the last read.
      const archivedKey = ["conversations", "", false, null, "archived"];
      client.getQueryCache().build(client, { queryKey: archivedKey, meta: { snapshot: true } });
      client.setQueryData<ConversationsInfiniteData>(archivedKey, {
        pages: [
          {
            data: [{ ...conv("conv_x"), archived: true }],
            first_id: "conv_x",
            last_id: "conv_x",
            has_more: false,
          },
        ],
        pageParams: [undefined],
      });
      client.setQueryData(["archived-project-names"], []);
      renderProvider(client, ["/"]);
      const invalidate = vi.spyOn(client, "invalidateQueries");
      const handler = frameHandler();

      act(() => handler({ type: "changed", items: [{ ...conv("conv_x"), archived: false }] }));
      // Async so the round that the first frame started can settle before the next.
      await act(async () => vi.advanceTimersByTime(300));
      expect(invalidatedKeys(client, invalidate)).toContain(
        JSON.stringify(["archived-project-names"]),
      );

      invalidate.mockClear();
      act(() =>
        handler({
          type: "changed",
          items: [{ ...conv("conv_x"), archived: false, title: "Renamed" }],
        }),
      );
      // Past the reconcile pacing gap, so a repeated transition would have fired.
      await act(async () => vi.advanceTimersByTime(3_000));
      expect(listInvalidations(invalidate)).toEqual([]);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("SessionUpdatesProvider projects_changed frames", () => {
  it("invalidates the project-row caches when another client changes a project", () => {
    // A project rename/create/delete in another client arrives only as a
    // `projects_changed` frame; nothing else refreshes ["projects"] (staleTime
    // keeps it cached), so the handler must invalidate it — and the per-project
    // config cache — for the sidebar to converge without a reload.
    const client = new QueryClient();
    seedConversations(client, ["conv_a"]);
    const invalidate = vi.spyOn(client, "invalidateQueries");
    renderProvider(client, ["/"]);
    const frameListener = subscribe.mock.calls.at(-1)?.[0] as unknown as (frame: unknown) => void;
    expect(frameListener).toBeTypeOf("function");
    act(() => frameListener({ type: "projects_changed" }));
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["projects"] });
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["project-order"] });
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["project-config"] });
  });

  it("refreshes both caches when a change arrives during the save's settlement refetch", async () => {
    const client = new QueryClient();
    const oldProjects = [{ id: "a", name: "A" }];
    const newProjects = [{ id: "b", name: "B" }, ...oldProjects];
    const oldOrder = { sort_mode: "manual" as const, ordered_project_ids: ["a"] };
    const newOrder = { sort_mode: "manual" as const, ordered_project_ids: ["b", "a"] };
    let finishProjects!: (value: typeof oldProjects) => void;
    let finishOrder!: (value: typeof oldOrder) => void;
    const fetchProjects = vi
      .fn()
      .mockReturnValueOnce(
        new Promise<typeof oldProjects>((resolve) => {
          finishProjects = resolve;
        }),
      )
      .mockResolvedValue(newProjects);
    const fetchOrder = vi
      .fn()
      .mockReturnValueOnce(
        new Promise<typeof oldOrder>((resolve) => {
          finishOrder = resolve;
        }),
      )
      .mockResolvedValue(newOrder);
    const stopProjects = new QueryObserver(client, {
      queryKey: ["projects"],
      queryFn: fetchProjects,
      initialData: oldProjects,
      staleTime: Infinity,
    }).subscribe(() => {});
    const stopOrder = new QueryObserver(client, {
      queryKey: ["project-order"],
      queryFn: fetchOrder,
      initialData: oldOrder,
      staleTime: Infinity,
    }).subscribe(() => {});
    const save = vi.spyOn(projectsApi, "saveProjectOrder").mockResolvedValue(oldOrder);
    renderProvider(client, ["/"]);
    const { result } = renderHook(() => useSaveProjectOrder(), {
      wrapper: ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      ),
    });
    try {
      act(() => result.current.mutate(oldProjects));
      await waitFor(() => expect(fetchOrder).toHaveBeenCalledTimes(1));
      expect(fetchProjects).toHaveBeenCalledTimes(1);
      expect(client.isMutating({ mutationKey: ["project-order"] })).toBe(1);
      const frameListener = subscribe.mock.calls.at(-1)?.[0] as unknown as (frame: unknown) => void;
      act(() => frameListener({ type: "projects_changed" }));
      expect(fetchProjects).toHaveBeenCalledTimes(1);
      expect(fetchOrder).toHaveBeenCalledTimes(1);

      // The in-flight reads captured the snapshot before the other tab's change.
      await act(async () => {
        finishProjects(oldProjects);
        finishOrder(oldOrder);
      });
      await waitFor(() => {
        expect(result.current.isSuccess).toBe(true);
        expect(client.getQueryData(["projects"])).toEqual(newProjects);
        expect(client.getQueryData(["project-order"])).toEqual(newOrder);
      });
      expect(fetchProjects).toHaveBeenCalledTimes(2);
      expect(fetchOrder).toHaveBeenCalledTimes(2);
    } finally {
      stopProjects();
      stopOrder();
      save.mockRestore();
    }
  });

  it("coalesces changes until all order saves finish, including a failed save", async () => {
    const client = new QueryClient();
    renderProvider(client, ["/"]);
    let finish!: () => void;
    let fail!: (error: Error) => void;
    const first = client.getMutationCache().build(client, {
      mutationKey: ["project-order"],
      mutationFn: () =>
        new Promise<void>((resolve) => {
          finish = resolve;
        }),
    });
    const second = client.getMutationCache().build(client, {
      mutationKey: ["project-order"],
      mutationFn: () =>
        new Promise<void>((_resolve, reject) => {
          fail = reject;
        }),
    });
    const firstSave = first.execute(undefined);
    const secondSave = second.execute(undefined).catch(() => {});
    await waitFor(() => expect(fail).toBeTypeOf("function"));
    const invalidate = vi.spyOn(client, "invalidateQueries");
    const frameListener = subscribe.mock.calls.at(-1)?.[0] as unknown as (frame: unknown) => void;
    act(() => {
      frameListener({ type: "projects_changed" });
      frameListener({ type: "projects_changed" });
    });
    await act(async () => {
      finish();
      await firstSave;
    });
    expect(invalidate).not.toHaveBeenCalledWith({ queryKey: ["projects"] });
    expect(invalidate).not.toHaveBeenCalledWith({ queryKey: ["project-order"] });
    invalidate.mockClear();
    await act(async () => {
      fail(new Error("offline"));
      await secondSave;
    });
    expect(invalidate.mock.calls).toEqual([
      [{ queryKey: ["projects"] }],
      [{ queryKey: ["project-order"] }],
    ]);
  });
});

it.each(["pin", "family"])(
  "reconciles streamed updates and removals for an off-window %s row",
  (kind) => {
    const client = new QueryClient();
    const family = { id: "family", representative_id: "older", pinned: true };
    const original = {
      conversations: [
        {
          ...conv("old-pin"),
          family: kind === "family" ? family : undefined,
          labels: kind === "family" ? {} : { "omnigent.pinned": "123" },
          pending_elicitations_count: 0,
        },
      ],
      filterHonored: true,
    };
    client.setQueryData(["pinned-conversations"], original);
    renderProvider(client, ["/"]);
    act(() =>
      frameHandler()({
        type: "changed",
        items: [
          {
            ...wireItem("old-pin", 2, 100),
            pending_elicitations_count: 3,
            ...(kind === "family"
              ? {
                  family: { ...family, representative_id: "old-pin" },
                  labels: { "omnigent.pinned": "456" },
                }
              : {}),
          },
        ],
      }),
    );
    const data = client.getQueryData<{ conversations: Conversation[] }>(["pinned-conversations"]);
    expect(data?.conversations[0]).toMatchObject({
      pending_elicitations_count: 3,
      comments_count: 2,
      labels: { "omnigent.pinned": kind === "family" ? "456" : "123" },
    });
    if (kind === "family") expect(data?.conversations[0].family?.representative_id).toBe("old-pin");
    act(() => frameHandler()({ type: "removed", ids: ["old-pin"] }));
    expect(
      client.getQueryData<{ conversations: Conversation[] }>(["pinned-conversations"])
        ?.conversations,
    ).toEqual([]);
    client.setQueryData(["pinned-conversations"], original);
    act(() =>
      frameHandler()({
        type: "changed",
        items: [{ ...wireItem("old-pin", 2, 100), archived: true }],
      }),
    );
    expect(
      client.getQueryData<{ conversations: Conversation[] }>(["pinned-conversations"])
        ?.conversations,
    ).toEqual([]);
  },
);

it("keeps a directly opened shared session watched and permission-aware with the Shared list inactive", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const mine = conv("mine");
  const sharedKey = ["conversations", "", false, null, "shared"];
  client.setQueryData(sharedKey, {
    pages: [{ data: [{ ...conv("retained-shared"), permission_level: 1 }] }],
    pageParams: [undefined],
  });
  client.setQueryData(["session", "direct-shared"], { id: "direct-shared", permissionLevel: 1 });
  const fetch = vi.fn(async (url: string) => ({
    ok: true,
    json: async () => ({ data: url.includes("pinned=true") ? [] : [mine], has_more: false }),
  }));
  vi.stubGlobal("fetch", fetch);
  function Selection() {
    useSidebarView("mine");
    return null;
  }
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/c/direct-shared"]}>
        <SidebarDataProvider
          config={{ ...sidebarConfig, inboxIncludesShared: false, pinsIncludeShared: false }}
        >
          <Selection />
          <SessionUpdatesProvider>{children}</SessionUpdatesProvider>
        </SidebarDataProvider>
      </MemoryRouter>
    </QueryClientProvider>
  );
  try {
    const { result, unmount } = renderHook(() => useCanEdit("direct-shared"), { wrapper });
    await waitFor(() => expect(lastWatched()).toEqual(["direct-shared", "mine"]));
    expect(result.current).toBe(false);
    act(() =>
      client.setQueryData(["session", "direct-shared"], {
        id: "direct-shared",
        permissionLevel: 2,
      }),
    );
    await waitFor(() => expect(result.current).toBe(true));
    expect(fetch.mock.calls.some(([url]) => url.includes("visibility=shared"))).toBe(false);
    expect(client.getQueryData(sharedKey)).toBeDefined();
    unmount();
  } finally {
    client.clear();
    vi.unstubAllGlobals();
  }
});

describe("SessionUpdatesProvider sub-agent tree refetches", () => {
  function childRow(id: string, parentId: string, status = "idle") {
    return { ...conv(id), parent_session_id: parentId, status };
  }

  // A mounted (observed) child list for `parentId`; returns its fetch spy.
  function mountChildList(client: QueryClient, parentId: string, childIds: string[]) {
    const rows = childIds.map((id) => ({ id }));
    const fetchChildren = vi.fn(async () => rows);
    const stop = new QueryObserver(client, {
      queryKey: childSessionsQueryKey(parentId),
      queryFn: fetchChildren,
      initialData: rows,
      staleTime: Infinity,
    }).subscribe(() => {});
    onTestFinished(stop);
    return fetchChildren;
  }

  function childListInvalidations(invalidate: { mock: { calls: unknown[][] } }, parentId: string) {
    const key = JSON.stringify(childSessionsQueryKey(parentId));
    return invalidate.mock.calls.filter(
      ([filters]) => JSON.stringify((filters as { queryKey?: unknown })?.queryKey) === key,
    );
  }

  it("does not refetch a mounted child list when a snapshot restates unchanged rows", async () => {
    const client = new QueryClient();
    seedConversations(client, ["conv_a"]);
    const fetchChildren = mountChildList(client, "conv_a", ["child_1", "child_2"]);
    renderProvider(client, ["/"]);
    const handler = frameHandler();
    const rows = [childRow("child_1", "conv_a"), childRow("child_2", "conv_a")];

    // First sight refetches once, in case a row moved since the list loaded.
    act(() => handler({ type: "snapshot", items: rows }));
    await waitFor(() => expect(fetchChildren).toHaveBeenCalledTimes(1));

    // A watch-set change restates the same rows: no refetch.
    const invalidate = vi.spyOn(client, "invalidateQueries");
    act(() => handler({ type: "snapshot", items: [...rows, conv("conv_a")] }));
    expect(childListInvalidations(invalidate, "conv_a")).toEqual([]);
    expect(fetchChildren).toHaveBeenCalledTimes(1);
  });

  it("refetches the parent's list when a child's row changes", async () => {
    const client = new QueryClient();
    seedConversations(client, ["conv_a"]);
    const fetchChildren = mountChildList(client, "conv_a", ["child_1"]);
    renderProvider(client, ["/"]);
    const handler = frameHandler();

    act(() => handler({ type: "snapshot", items: [childRow("child_1", "conv_a")] }));
    await waitFor(() => expect(fetchChildren).toHaveBeenCalledTimes(1));
    act(() => handler({ type: "changed", items: [childRow("child_1", "conv_a", "running")] }));
    await waitFor(() => expect(fetchChildren).toHaveBeenCalledTimes(2));
  });

  it("refetches a list when a new child of it first appears", async () => {
    const client = new QueryClient();
    seedConversations(client, ["conv_a"]);
    const fetchChildren = mountChildList(client, "conv_a", ["child_1"]);
    renderProvider(client, ["/"]);
    const handler = frameHandler();

    act(() => handler({ type: "snapshot", items: [childRow("child_1", "conv_a")] }));
    await waitFor(() => expect(fetchChildren).toHaveBeenCalledTimes(1));
    act(() => handler({ type: "changed", items: [childRow("child_2", "conv_a")] }));
    await waitFor(() => expect(fetchChildren).toHaveBeenCalledTimes(2));
  });

  it("refetches every child list on the snapshot after a reconnect", async () => {
    // Children created while disconnected get no discovery push.
    const client = new QueryClient();
    seedConversations(client, ["conv_a"]);
    const fetchRootChildren = mountChildList(client, "conv_a", ["child_1"]);
    const fetchGrandchildren = mountChildList(client, "child_1", ["grand_1"]);
    renderProvider(client, ["/"]);
    const handler = frameHandler();
    const rows = [childRow("child_1", "conv_a"), childRow("grand_1", "child_1")];

    act(() => handler({ type: "snapshot", items: rows }));
    await waitFor(() => expect(fetchRootChildren).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(fetchGrandchildren).toHaveBeenCalledTimes(1));

    // The socket dropped: isConnected() is now false.
    for (const [onStatus] of subscribeStatus.mock.calls) act(() => onStatus());
    act(() => handler({ type: "snapshot", items: rows }));
    await waitFor(() => expect(fetchRootChildren).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(fetchGrandchildren).toHaveBeenCalledTimes(2));
  });

  it("keeps invalidating an unmounted child list until it is mounted", () => {
    // Invalidation only marks an unobserved list stale, and lists don't
    // refetch on mount, so each frame must mark it again.
    const client = new QueryClient();
    seedConversations(client, ["conv_a"]);
    client.setQueryData(childSessionsQueryKey("conv_a"), [{ id: "child_1" }]);
    renderProvider(client, ["/"]);
    const invalidate = vi.spyOn(client, "invalidateQueries");
    const handler = frameHandler();
    const rows = [childRow("child_1", "conv_a")];

    act(() => handler({ type: "snapshot", items: rows }));
    act(() => handler({ type: "snapshot", items: rows }));
    expect(childListInvalidations(invalidate, "conv_a")).toHaveLength(2);
  });
});

describe("SessionUpdatesProvider sub-agent list refetches that must keep working", () => {
  function subagentRow(id: string, parentId: string, status = "idle") {
    return { ...conv(id), parent_session_id: parentId, status };
  }

  // An observed child list for `parentId`, as a mounted tree view holds it.
  function observeChildList(
    client: QueryClient,
    parentId: string,
    fetchChildren: () => Promise<{ id: string }[]>,
    childIds: string[],
  ) {
    const stop = new QueryObserver(client, {
      queryKey: childSessionsQueryKey(parentId),
      queryFn: fetchChildren,
      initialData: childIds.map((id) => ({ id })),
      staleTime: Infinity,
      retry: false,
    }).subscribe(() => {});
    onTestFinished(stop);
  }

  it("refetches each time a child's row changes, including back to an earlier value", async () => {
    const client = new QueryClient();
    seedConversations(client, ["conv_a"]);
    const fetchChildren = vi.fn(async () => [{ id: "child_1" }]);
    observeChildList(client, "conv_a", fetchChildren, ["child_1"]);
    renderProvider(client, ["/"]);
    const handler = frameHandler();

    act(() => handler({ type: "snapshot", items: [subagentRow("child_1", "conv_a")] }));
    await waitFor(() => expect(fetchChildren).toHaveBeenCalledTimes(1));
    act(() => handler({ type: "changed", items: [subagentRow("child_1", "conv_a", "running")] }));
    await waitFor(() => expect(fetchChildren).toHaveBeenCalledTimes(2));
    act(() => handler({ type: "changed", items: [subagentRow("child_1", "conv_a", "idle")] }));
    await waitFor(() => expect(fetchChildren).toHaveBeenCalledTimes(3));
  });

  it("refetches only the list of the parent whose child changed", async () => {
    const client = new QueryClient();
    seedConversations(client, ["conv_a", "conv_b"]);
    const fetchA = vi.fn(async () => [{ id: "child_a" }]);
    const fetchB = vi.fn(async () => [{ id: "child_b" }]);
    observeChildList(client, "conv_a", fetchA, ["child_a"]);
    observeChildList(client, "conv_b", fetchB, ["child_b"]);
    renderProvider(client, ["/"]);
    const handler = frameHandler();

    act(() => handler({ type: "changed", items: [subagentRow("child_a", "conv_a", "running")] }));
    await waitFor(() => expect(fetchA).toHaveBeenCalledTimes(1));
    await act(async () => {
      await Promise.resolve();
    });
    expect(fetchB).not.toHaveBeenCalled();
  });

  it("refetches the parent of a child that left the watch-set and came back", async () => {
    const client = new QueryClient();
    seedConversations(client, ["conv_a"]);
    const fetchChildren = vi.fn(async () => [{ id: "child_1" }]);
    observeChildList(client, "conv_a", fetchChildren, ["child_1"]);
    renderProvider(client, ["/"]);
    const handler = frameHandler();
    const row = subagentRow("child_1", "conv_a");

    act(() => handler({ type: "snapshot", items: [row] }));
    await waitFor(() => expect(fetchChildren).toHaveBeenCalledTimes(1));
    // A watch-set without the child, then with it again, unchanged.
    act(() => handler({ type: "snapshot", items: [conv("conv_a")] }));
    act(() => handler({ type: "snapshot", items: [conv("conv_a"), row] }));
    await waitFor(() => expect(fetchChildren).toHaveBeenCalledTimes(2));
  });

  it("refetches the parent of a removed child that is streamed again", async () => {
    const client = new QueryClient();
    seedConversations(client, ["conv_a"]);
    const fetchChildren = vi.fn(async () => [{ id: "child_1" }]);
    observeChildList(client, "conv_a", fetchChildren, ["child_1"]);
    renderProvider(client, ["/"]);
    const handler = frameHandler();
    const row = subagentRow("child_1", "conv_a");

    act(() => handler({ type: "snapshot", items: [row] }));
    await waitFor(() => expect(fetchChildren).toHaveBeenCalledTimes(1));
    act(() => handler({ type: "removed", ids: ["child_1"] }));
    act(() => handler({ type: "changed", items: [row] }));
    await waitFor(() => expect(fetchChildren).toHaveBeenCalledTimes(2));
  });

  it("refetches a list mounted after its rows were first streamed", async () => {
    const client = new QueryClient();
    seedConversations(client, ["conv_a"]);
    renderProvider(client, ["/"]);
    const handler = frameHandler();
    const row = subagentRow("child_1", "conv_a");

    // Streamed while no tree view shows conv_a's children.
    act(() => handler({ type: "snapshot", items: [conv("conv_a"), row] }));
    const fetchChildren = vi.fn(async () => [{ id: "child_1" }]);
    observeChildList(client, "conv_a", fetchChildren, ["child_1"]);
    act(() => handler({ type: "snapshot", items: [conv("conv_a"), row] }));
    await waitFor(() => expect(fetchChildren).toHaveBeenCalledTimes(1));
  });

  it("does not restart a failed list's retry while it is in flight", async () => {
    const client = new QueryClient();
    seedConversations(client, ["conv_a"]);
    const fetchChildren = vi
      .fn<() => Promise<{ id: string }[]>>()
      .mockResolvedValueOnce([{ id: "child_1" }])
      .mockRejectedValueOnce(new Error("503 Service Unavailable"))
      .mockImplementation(() => new Promise(() => {}));
    observeChildList(client, "conv_a", fetchChildren, ["child_1"]);
    renderProvider(client, ["/"]);
    const handler = frameHandler();
    const running = subagentRow("child_1", "conv_a", "running");

    act(() => handler({ type: "snapshot", items: [subagentRow("child_1", "conv_a")] }));
    await waitFor(() => expect(fetchChildren).toHaveBeenCalledTimes(1));
    act(() => handler({ type: "changed", items: [running] }));
    await waitFor(() =>
      expect(client.getQueryState(childSessionsQueryKey("conv_a"))?.status).toBe("error"),
    );
    act(() => handler({ type: "snapshot", items: [running] }));
    await waitFor(() => expect(fetchChildren).toHaveBeenCalledTimes(3));
    act(() => handler({ type: "snapshot", items: [conv("conv_a"), running] }));
    await act(async () => {});
    expect(fetchChildren).toHaveBeenCalledTimes(3);
  });

  it("refetches a list whose first fetch was in flight when its child's row changed", async () => {
    // Invalidation joins a first fetch instead of restarting it, so the next
    // frame restating the row must refetch past the older response.
    const client = new QueryClient();
    seedConversations(client, ["conv_a"]);
    let answerFirst: (rows: { id: string; busy: boolean }[]) => void = () => {};
    const fetchChildren = vi
      .fn<() => Promise<{ id: string; busy: boolean }[]>>()
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            answerFirst = resolve;
          }),
      )
      .mockResolvedValue([{ id: "child_1", busy: true }]);
    const stop = new QueryObserver(client, {
      queryKey: childSessionsQueryKey("conv_a"),
      queryFn: fetchChildren,
      staleTime: Infinity,
      retry: false,
    }).subscribe(() => {});
    onTestFinished(stop);
    renderProvider(client, ["/"]);
    const handler = frameHandler();
    const running = subagentRow("child_1", "conv_a", "running");

    act(() => handler({ type: "changed", items: [running] }));
    act(() => answerFirst([{ id: "child_1", busy: false }]));
    await waitFor(() =>
      expect(client.getQueryData(childSessionsQueryKey("conv_a"))).toEqual([
        { id: "child_1", busy: false },
      ]),
    );
    act(() => handler({ type: "snapshot", items: [conv("conv_a"), running] }));
    await waitFor(() =>
      expect(client.getQueryData(childSessionsQueryKey("conv_a"))).toEqual([
        { id: "child_1", busy: true },
      ]),
    );
  });

  it("eventually finds a new child no frame announced on later snapshots", async () => {
    // Discovery pushes reach only the replica that published them.
    const clock = vi.spyOn(Date, "now").mockReturnValue(1_000_000);
    onTestFinished(() => clock.mockRestore());
    const client = new QueryClient();
    seedConversations(client, ["conv_a"]);
    const fetchChildren = vi
      .fn<() => Promise<{ id: string }[]>>()
      .mockResolvedValueOnce([{ id: "child_1" }])
      .mockResolvedValue([{ id: "child_1" }, { id: "child_2" }]);
    observeChildList(client, "conv_a", fetchChildren, ["child_1"]);
    renderProvider(client, ["/"]);
    const handler = frameHandler();
    const rows = [subagentRow("child_1", "conv_a")];

    act(() => handler({ type: "snapshot", items: rows }));
    await waitFor(() => expect(fetchChildren).toHaveBeenCalledTimes(1));
    clock.mockReturnValue(1_000_000 + CHILD_ROW_RECHECK_MS);
    act(() => handler({ type: "snapshot", items: [...rows, conv("conv_a")] }));
    await waitFor(() =>
      expect(client.getQueryData(childSessionsQueryKey("conv_a"))).toEqual([
        { id: "child_1" },
        { id: "child_2" },
      ]),
    );
  });

  it("refetches a remounted list whose rows were restated while it was unmounted", async () => {
    // Child lists don't refetch on mount, so the next frame after a remount must.
    const client = new QueryClient();
    seedConversations(client, ["conv_a"]);
    const fetchChildren = vi
      .fn<() => Promise<{ id: string }[]>>()
      .mockResolvedValueOnce([{ id: "child_1" }])
      .mockResolvedValue([{ id: "child_1" }, { id: "child_2" }]);
    const unmount = new QueryObserver(client, {
      queryKey: childSessionsQueryKey("conv_a"),
      queryFn: fetchChildren,
      initialData: [{ id: "child_1" }],
      staleTime: Infinity,
      retry: false,
    }).subscribe(() => {});
    renderProvider(client, ["/"]);
    const handler = frameHandler();
    const rows = [subagentRow("child_1", "conv_a")];

    act(() => handler({ type: "snapshot", items: rows }));
    await waitFor(() => expect(fetchChildren).toHaveBeenCalledTimes(1));
    unmount();
    act(() => handler({ type: "snapshot", items: [...rows, conv("conv_a")] }));
    observeChildList(client, "conv_a", fetchChildren, ["child_1"]);
    act(() => handler({ type: "snapshot", items: rows }));
    await waitFor(() =>
      expect(client.getQueryData(childSessionsQueryKey("conv_a"))).toEqual([
        { id: "child_1" },
        { id: "child_2" },
      ]),
    );
  });

  it("retries a child list whose refetch failed on the next frame that restates it", async () => {
    const client = new QueryClient();
    seedConversations(client, ["conv_a"]);
    const fetchChildren = vi
      .fn<() => Promise<{ id: string }[]>>()
      .mockResolvedValueOnce([{ id: "child_1" }])
      .mockRejectedValueOnce(new Error("503 Service Unavailable"))
      .mockResolvedValue([{ id: "child_1" }]);
    observeChildList(client, "conv_a", fetchChildren, ["child_1"]);
    renderProvider(client, ["/"]);
    const handler = frameHandler();
    const running = subagentRow("child_1", "conv_a", "running");

    act(() => handler({ type: "snapshot", items: [subagentRow("child_1", "conv_a")] }));
    await waitFor(() => expect(fetchChildren).toHaveBeenCalledTimes(1));
    act(() => handler({ type: "changed", items: [running] }));
    await waitFor(() =>
      expect(client.getQueryState(childSessionsQueryKey("conv_a"))?.status).toBe("error"),
    );
    // Any later watch-set change restates the row.
    act(() => handler({ type: "snapshot", items: [conv("conv_a"), running] }));
    await waitFor(() => expect(fetchChildren).toHaveBeenCalledTimes(3));
    await waitFor(() =>
      expect(client.getQueryState(childSessionsQueryKey("conv_a"))?.status).toBe("success"),
    );
  });

  it("re-reads an unchanged list once per recheck window, however far apart its rows were first seen", async () => {
    let now = 1_000_000;
    const clock = vi.spyOn(Date, "now").mockImplementation(() => now);
    onTestFinished(() => clock.mockRestore());
    const client = new QueryClient();
    seedConversations(client, ["conv_a"]);
    const ids = Array.from({ length: 10 }, (_, i) => `child_${i}`);
    const fetchChildren = vi.fn(async () => ids.map((id) => ({ id })));
    observeChildList(client, "conv_a", fetchChildren, []);
    renderProvider(client, ["/"]);
    const handler = frameHandler();
    // Ten sub-agents spawned 30 s apart: each first sight records its row then.
    for (const id of ids) {
      act(() => handler({ type: "changed", items: [subagentRow(id, "conv_a")] }));
      now += 30_000;
    }
    const rows = ids.map((id) => subagentRow(id, "conv_a"));
    await act(async () => {});
    const before = fetchChildren.mock.calls.length;
    // Ten more minutes of snapshots every 30 s (a watch-set change elsewhere), rows unchanged.
    for (let i = 0; i < 20; i += 1) {
      act(() => handler({ type: "snapshot", items: [conv("conv_a"), ...rows] }));
      now += 30_000;
    }
    // Two windows: one re-read at 5 min, one at 10 min, not one per snapshot.
    expect(fetchChildren.mock.calls.length - before).toBe(2);
  });
});

describe("SessionUpdatesProvider liveness ledger", () => {
  it("records streamed liveness before null-stripping and forgets removed sessions", () => {
    const client = new QueryClient();
    seedConversations(client, ["conv_asleep", "conv_local"]);
    renderProvider(client, ["/"]);
    const handler = frameHandler();

    act(() =>
      handler({
        type: "snapshot",
        items: [
          {
            ...conv("conv_asleep"),
            runner_online: false,
            host_online: true,
            runner_id: "runner_1",
            host_id: "host_1",
          },
          {
            ...conv("conv_local"),
            runner_online: true,
            host_online: null,
            runner_id: "runner_2",
            host_id: null,
          },
        ],
      }),
    );

    expect(streamLiveness("conv_asleep")).toMatchObject({
      runnerOnline: false,
      hasHostOnline: true,
      hostOnline: true,
      runnerId: "runner_1",
      hostId: "host_1",
    });
    expect(streamLiveness("conv_local")).toMatchObject({
      runnerOnline: true,
      hasHostOnline: true,
      hostOnline: null,
      runnerId: "runner_2",
      hostId: null,
    });

    act(() => handler({ type: "removed", ids: ["conv_asleep"] }));
    expect(streamLiveness("conv_asleep")).toBeUndefined();
    expect(streamLiveness("conv_local")).toBeDefined();
    const reconciled = keepStreamedLiveness(
      {
        data: [conv("conv_asleep"), conv("conv_local")],
        first_id: "conv_asleep",
        last_id: "conv_local",
        has_more: false,
      },
      0,
    );
    expect(reconciled.data[0]?.runner_online).toBeUndefined();
    expect(reconciled.data[0]?.host_online).toBeUndefined();
    expect(reconciled.data[1]?.runner_online).toBe(true);
    expect(reconciled.data[1]?.host_online).toBeNull();
  });

  it("caches a streamed null host_online as a list read fills it, so a refetch leaves rows unchanged", () => {
    const client = new QueryClient();
    seedConversations(client, ["conv_local"]);
    renderProvider(client, ["/"]);
    const local = { ...conv("conv_local"), runner_online: true, runner_id: "runner_2" };
    act(() =>
      frameHandler()({ type: "snapshot", items: [{ ...local, host_online: null, host_id: null }] }),
    );
    const cached = client.getQueryData<ConversationsInfiniteData>(["conversations", "", false])!
      .pages[0].data[0];
    expect(cached?.host_online).toBeNull();

    // `GET /v1/sessions` omits null fields; the reconcile fills them from the ledger.
    const refetched = keepStreamedLiveness(
      { data: [local], first_id: "conv_local", last_id: "conv_local", has_more: false },
      currentLivenessOrder(),
    ).data[0];
    expect(refetched?.host_online).toBe(cached?.host_online);
    expect(refetched?.runner_online).toBe(cached?.runner_online);
  });
});
