// Guards sidebar loading and polling policy across view changes, paging and query invalidation.
import {
  QueryClient,
  QueryClientProvider,
  focusManager,
  onlineManager,
} from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { setOmnigentHostConfig } from "@/lib/host";
import { sidebarConfig, type SidebarConfig } from "@/lib/sidebarConfig";
import type { SessionFilter } from "@/lib/sessionFilterPreferences";
import {
  clearRecentlyCreated,
  markRecentlyCreated,
  PINNED_LABEL_KEY,
  recentlyCreatedSessions,
} from "@/lib/sessionListCache";
import { sessionRowsPage, type ScopeCacheData } from "@/lib/sidebarData";
import type { Session } from "@/lib/types";
import type * as IdentityModule from "@/lib/identity";
import {
  PINNED_CONVERSATIONS_KEY,
  useTogglePinnedConversation,
  useProjectSessions,
  type Conversation,
} from "./useConversations";
import {
  SidebarDataProvider,
  useSidebarData,
  useSidebarView,
  type SidebarListQuery,
} from "./useSidebarData";
import { useArchivedSessions } from "./useScopeCache";
import { useDirectorySessions } from "./useDirectorySessions";

const identity = vi.hoisted(() => ({
  viewerId: null as string | null,
  resolution: Promise.resolve<string | null>(null),
}));
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  getCurrentUserId: () => identity.viewerId,
  resolveIdentity: () => identity.resolution,
}));
const stream = vi.hoisted(() => ({ connected: true }));
vi.mock("./useSessionUpdatesConnected", () => ({
  useSessionUpdatesConnected: () => stream.connected,
}));
const fetchMock = vi.fn();
const row = (id: string, shared = false): Conversation => ({
  id,
  object: "conversation",
  title: id,
  labels: {},
  created_at: 1,
  updated_at: 100,
  permission_level: shared ? 1 : 4,
  pending_elicitations_count: 1,
});
const sharedKey = ["conversations", "", false, null, "shared"];
let client: QueryClient;
let config: SidebarConfig;
let view: SessionFilter;
let mounted: boolean;
let groupingUi = false;
function View() {
  useSidebarView(view);
  return null;
}
function wrapper({ children }: { children: ReactNode }) {
  return (
    <QueryClientProvider client={client}>
      <CapabilitiesProvider
        info={{ ...FALLBACK_SERVER_INFO, features: { sidebar_grouping_ui: groupingUi } }}
      >
        <SidebarDataProvider config={config}>
          {mounted && <View />}
          {children}
        </SidebarDataProvider>
      </CapabilitiesProvider>
    </QueryClientProvider>
  );
}
const params = (url: string) => new URL(url, "http://localhost").searchParams;
const listCalls = (scope: string) =>
  fetchMock.mock.calls.filter(
    ([url]) => params(url).get("visibility") === scope && !params(url).has("pinned"),
  );
const response = (rows: Conversation[], more = false) => ({
  ok: true,
  json: async () => sessionRowsPage(rows, more),
});
beforeEach(() => {
  stream.connected = true;
  groupingUi = false;
  localStorage.clear();
  identity.viewerId = null;
  identity.resolution = Promise.resolve(null);
  view = "mine";
  mounted = true;
  config = { ...sidebarConfig, inboxIncludesShared: false, pinsIncludeShared: false };
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, retryDelay: 0, gcTime: Infinity } },
  });
  fetchMock.mockReset().mockImplementation(async (url: string) => {
    const p = params(url);
    const shared = p.get("visibility") === "shared";
    const pinned = p.has("pinned");
    const next = row(
      pinned
        ? "pin"
        : p.has("after")
          ? `${shared ? "shared" : "mine"}-older`
          : shared
            ? "shared"
            : "mine",
      shared,
    );
    if (pinned) next.labels[PINNED_LABEL_KEY] = "1";
    return response([next], !pinned && !p.has("after"));
  });
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => {
  localStorage.clear();
  clearRecentlyCreated();
  setOmnigentHostConfig({});
  vi.restoreAllMocks();
  cleanup();
  client.clear();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  focusManager.setFocused(undefined);
  onlineManager.setOnline(true);
});

it("keeps managed startup, Inbox paging, focus, reconnect and all-query invalidation owned-only", async () => {
  const { result } = renderHook(useSidebarData, { wrapper });
  await waitFor(() => expect(result.current.inboxCount).toBe(2));
  expect(listCalls("shared")).toHaveLength(0);
  expect(result.current.inbox).toBe(result.current.mine);
  await act(async () => {
    await result.current.inbox.fetchNextPage();
  });
  await act(async () => {
    await client.invalidateQueries({ queryKey: ["conversations"], refetchType: "all" });
  });
  await act(async () => {
    focusManager.setFocused(false);
    focusManager.setFocused(true);
    onlineManager.setOnline(false);
    onlineManager.setOnline(true);
    await result.current.inbox.refetch?.();
    await result.current.shared.refetch();
  });
  expect(listCalls("shared")).toHaveLength(0);
  expect(
    fetchMock.mock.calls
      .filter(([url]) => params(url).has("pinned"))
      .map(([url]) => params(url).get("visibility")),
  ).toEqual(["mine"]);
  expect(result.current.inboxRows.map((r) => r.id)).toContain("mine");
});

it.each(["all", "shared"] as const)(
  "activates once for persisted %s selection and refreshes retained rows on re-entry",
  async (initial) => {
    view = initial;
    const { result, rerender } = renderHook(useSidebarData, { wrapper });
    await waitFor(() => expect(result.current.shared.isSuccess).toBe(true));
    expect(listCalls("shared")).toHaveLength(1);
    expect(result.current.all.data?.pages[0].data.map((r) => r.id)).toContain("shared");
    view = "mine";
    rerender();
    expect(result.current.sharedActive).toBe(false);
    expect(result.current.watchedIds).not.toContain("shared");
    expect(client.getQueryData<ScopeCacheData>(sharedKey)?.pages[0].data[0].id).toBe("shared");
    await act(async () => {
      await client.invalidateQueries({ queryKey: sharedKey, refetchType: "all" });
    });
    expect(listCalls("shared")).toHaveLength(1);
    view = initial;
    rerender();
    await waitFor(() => expect(listCalls("shared")).toHaveLength(2));
    await waitFor(() => expect(result.current.shared.isFetching).toBe(false));
    expect(listCalls("shared")).toHaveLength(2);
    expect(result.current.pinned.data?.conversations.map((r) => r.id)).toEqual(["pin"]);
  },
);

it("stops polling on unmount and separates polling disablement from entry and explicit loading", async () => {
  vi.useFakeTimers();
  stream.connected = false;
  config = { ...config, mineRefreshMs: false, sharedRefreshMs: 1000 };
  view = "all";
  const { result, rerender } = renderHook(useSidebarData, { wrapper });
  await act(async () => {
    await vi.advanceTimersByTimeAsync(10);
  });
  expect(listCalls("shared")).toHaveLength(1);
  await act(async () => {
    await vi.advanceTimersByTimeAsync(1000);
  });
  expect(listCalls("shared")).toHaveLength(2);
  expect(listCalls("mine")).toHaveLength(1);
  mounted = false;
  rerender();
  await act(async () => {
    await vi.advanceTimersByTimeAsync(5000);
  });
  expect(listCalls("shared")).toHaveLength(2);
  config = { ...config, sharedRefreshMs: false };
  mounted = true;
  rerender();
  await act(async () => {
    await vi.advanceTimersByTimeAsync(10);
  });
  expect(listCalls("shared")).toHaveLength(3);
  await act(async () => {
    await vi.advanceTimersByTimeAsync(180_000);
  });
  expect(listCalls("shared")).toHaveLength(3);
  await act(async () => {
    await result.current.shared.refetch();
  });
  expect(listCalls("shared")).toHaveLength(4);
  config = { ...config, mineRefreshMs: 2000 };
  rerender();
  const before = listCalls("mine").length;
  await act(async () => {
    await vi.advanceTimersByTimeAsync(2000);
  });
  expect(listCalls("mine")).toHaveLength(before + 1);
});

it("cancels a Shared refresh and its queued page when leaving All", async () => {
  view = "all";
  const { result, rerender } = renderHook(useSidebarData, { wrapper });
  await waitFor(() => expect(result.current.shared.isSuccess).toBe(true));
  let finish!: (value: ReturnType<typeof response>) => void;
  const original = fetchMock.getMockImplementation()!;
  fetchMock.mockImplementation((url: string, ...args: unknown[]) =>
    params(url).get("visibility") === "shared"
      ? new Promise((resolve) => {
          finish = resolve;
        })
      : original(url, ...args),
  );
  let refresh!: Promise<unknown>, next!: Promise<unknown>;
  act(() => {
    refresh = result.current.shared.refetch();
  });
  await waitFor(() => expect(finish).toBeDefined());
  act(() => {
    next = result.current.shared.fetchNextPage();
  });
  await waitFor(() => expect(result.current.shared.isFetchingNextPage).toBe(true));
  view = "mine";
  rerender();
  await act(async () => {
    finish(response([row("late-shared", true)], true));
    await refresh;
    await next;
  });
  expect(listCalls("shared")).toHaveLength(2);
  expect(result.current.watchedIds).not.toContain("shared");
  expect(result.current.shared.isFetchingNextPage).toBe(false);
  expect(client.getQueryData<ScopeCacheData>(sharedKey)?.pages[0].data[0].id).toBe("shared");
});

it("isolates owned Inbox rows, errors, comments and folder/pin coverage from Shared", async () => {
  view = "shared";
  const original = fetchMock.getMockImplementation()!;
  fetchMock.mockImplementation((url: string, ...args: unknown[]) =>
    params(url).get("visibility") === "shared"
      ? Promise.resolve({ ok: false, status: 503, statusText: "Unavailable" })
      : original(url, ...args),
  );
  const { result } = renderHook(useSidebarData, { wrapper });
  await waitFor(() => expect(result.current.shared.isError).toBe(true));
  await act(async () => {
    result.current.registerFolder("project", [row("owned-folder"), row("shared-folder", true)]);
  });
  expect(result.current.inbox.isError).toBe(false);
  expect(result.current.inbox.isLoading).toBe(false);
  expect(result.current.inboxRows.map((r) => r.id).sort()).toEqual(["mine", "owned-folder", "pin"]);
  expect(result.current.inboxCount).toBe(3);
  const before = listCalls("shared").length;
  await act(async () => {
    await result.current.inbox.fetchNextPage();
    await result.current.inbox.refetch?.();
  });
  expect(listCalls("shared")).toHaveLength(before);
});

it("allows OSS Inbox demand but never enables the general Shared cache for pins alone", async () => {
  config = { ...config, pinsIncludeShared: true };
  const { result, rerender } = renderHook(useSidebarData, { wrapper });
  await waitFor(() => expect(result.current.pinned.isSuccess).toBe(true));
  expect(listCalls("shared")).toHaveLength(0);
  expect(
    fetchMock.mock.calls.some(
      ([url]) => params(url).get("visibility") === "shared" && params(url).has("pinned"),
    ),
  ).toBe(true);
  config = { ...config, inboxIncludesShared: true };
  rerender();
  await waitFor(() => expect(result.current.shared.isSuccess).toBe(true));
  expect(listCalls("shared")).toHaveLength(1);
  expect(result.current.inbox).toBe(result.current.all);
});

it("filters previously cached shared pins and rejects their optimistic insertion", async () => {
  const shared = { ...row("shared-pin", true), labels: { [PINNED_LABEL_KEY]: "1" } };
  client.setQueryData(PINNED_CONVERSATIONS_KEY, { conversations: [shared], filterHonored: true });
  client.setQueryData(sharedKey, {
    pages: [sessionRowsPage([shared])],
    pageParams: [undefined],
    windowSize: 30,
  });
  const { result } = renderHook(
    () => ({ data: useSidebarData(), toggle: useTogglePinnedConversation() }),
    { wrapper },
  );
  expect(result.current.data.pinned.data?.conversations).toEqual([]);
  await act(async () => {
    await expect(
      result.current.toggle.mutateAsync({ id: shared.id, pinned: true }),
    ).rejects.toThrow("Only your sessions");
  });
  expect(fetchMock.mock.calls.some(([, options]) => options?.method === "PATCH")).toBe(false);
  expect(result.current.data.pinned.data?.conversations).toEqual([]);
});

it("can pin an owned conversation opened directly outside the loaded lists", async () => {
  client.setQueryData<Partial<Session>>(["session", "direct-owned"], {
    id: "direct-owned",
    title: "Direct owned",
    createdAt: 123,
    labels: {},
    permissionLevel: 4,
  });
  const { result } = renderHook(
    () => ({ data: useSidebarData(), toggle: useTogglePinnedConversation() }),
    { wrapper },
  );
  await waitFor(() => expect(result.current.data.pinned.isSuccess).toBe(true));
  fetchMock.mockImplementationOnce(async () => ({
    ok: true,
    json: async () => ({ ...row("direct-owned"), labels: { [PINNED_LABEL_KEY]: "123" } }),
  }));
  await act(async () => {
    await result.current.toggle.mutateAsync({ id: "direct-owned", pinned: true });
  });
  await waitFor(() =>
    expect(result.current.data.pinned.data?.conversations).toContainEqual(
      expect.objectContaining({ id: "direct-owned", title: "Direct owned", permission_level: 4 }),
    ),
  );
  expect(listCalls("shared")).toHaveLength(0);
});

it("directory warnings reuse Mine pagination and cache updates without additional requests", async () => {
  const { result, rerender } = renderHook(
    ({ enabled }) => ({ sidebar: useSidebarData(), directory: useDirectorySessions(enabled) }),
    { wrapper, initialProps: { enabled: false } },
  );
  await waitFor(() => expect(result.current.sidebar.pinned.isSuccess).toBe(true));
  await waitFor(() => expect(result.current.sidebar.mine.isSuccess).toBe(true));
  expect(result.current.directory.data).toBeUndefined();
  const startupCalls = fetchMock.mock.calls.length;
  rerender({ enabled: true });
  expect(result.current.directory.data?.map((r) => r.id)).toEqual(["mine"]);
  expect(fetchMock.mock.calls).toHaveLength(startupCalls);

  await act(async () => {
    await result.current.sidebar.mine.fetchNextPage();
  });
  await waitFor(() =>
    expect(result.current.directory.data?.map((r) => r.id).sort()).toEqual(["mine", "mine-older"]),
  );
  expect(fetchMock.mock.calls).toHaveLength(startupCalls + 1);
  act(() => {
    client.setQueryData<ScopeCacheData>(
      ["conversations", "", false, null, "mine"],
      (data) =>
        data && {
          ...data,
          pages: data.pages.map((page) => ({
            ...page,
            data: page.data.map((r) => ({ ...r, workspace: "/updated" })),
          })),
        },
    );
  });
  await waitFor(() => expect(result.current.directory.data?.[1].workspace).toBe("/updated"));
  rerender({ enabled: false });
  expect(result.current.directory.data).toBeUndefined();
  rerender({ enabled: true });
  expect(result.current.directory.data).toHaveLength(2);
  expect(fetchMock.mock.calls).toHaveLength(startupCalls + 1);
  expect(listCalls("shared")).toHaveLength(0);
  expect(fetchMock.mock.calls.every(([url]) => params(url).has("visibility"))).toBe(true);
  expect(client.getQueryCache().find({ queryKey: ["directory-sessions"] })).toBeUndefined();
});

it("directory warnings exclude Shared rows even when its cache is active or retained", async () => {
  view = "shared";
  const { result, rerender } = renderHook(
    () => ({ sidebar: useSidebarData(), directory: useDirectorySessions(true) }),
    { wrapper },
  );
  await waitFor(() => expect(result.current.sidebar.shared.isSuccess).toBe(true));
  expect(result.current.directory.data?.map((r) => r.id)).toEqual(["mine"]);
  view = "mine";
  rerender();
  expect(result.current.directory.data?.map((r) => r.id)).toEqual(["mine"]);
  expect(result.current.sidebar.sharedActive).toBe(false);
});

it("passes API page size and refresh cap from provider configuration to both scopes", async () => {
  config = { ...config, sessionPageSize: 50, maxRefreshSessions: 75 };
  view = "all";
  const { result } = renderHook(useSidebarData, { wrapper });
  await waitFor(() => expect(result.current.shared.isSuccess).toBe(true));
  await act(async () => {
    await result.current.all.fetchNextPage();
  });
  await act(async () => {
    await result.current.all.refetch?.();
  });
  for (const scope of ["mine", "shared"]) {
    expect(listCalls(scope).map(([url]) => params(url).get("limit"))).toEqual(["50", "50", "75"]);
  }
  expect(
    fetchMock.mock.calls
      .filter(([url]) => params(url).has("pinned"))
      .map(([url]) => params(url).get("limit")),
  ).toEqual(["30"]);
});

it.each([true, false])(
  "resolves delayed admin identity without refetching scopes or pins (shared pins: %s)",
  async (includeSharedPins) => {
    let resolve!: (id: string) => void;
    identity.resolution = new Promise((finish) => {
      resolve = finish;
    });
    config = {
      ...config,
      mineRefreshMs: false,
      sharedRefreshMs: false,
      pinsIncludeShared: includeSharedPins,
    };
    view = "shared";
    const mine = { ...row("owned"), owner: "alice", pending_elicitations_count: 0 };
    const shared = { ...row("foreign"), owner: "bob", pending_elicitations_count: 0 };
    const ownPin = { ...mine, id: "own-pin", labels: { [PINNED_LABEL_KEY]: "2" } };
    const sharedPin = { ...shared, id: "foreign-pin", labels: { [PINNED_LABEL_KEY]: "1" } };
    fetchMock.mockImplementation(async (url: string) => {
      const p = params(url);
      // Include a foreign admin row in Mine to exercise frontend scope validation.
      const rows = p.has("pinned")
        ? p.get("visibility") === "mine"
          ? includeSharedPins
            ? [ownPin]
            : [ownPin, sharedPin]
          : [sharedPin]
        : p.get("visibility") === "mine"
          ? [mine, shared]
          : [shared];
      return response(rows);
    });
    const { result } = renderHook(useSidebarData, { wrapper });
    await waitFor(() => expect(result.current.pinned.isSuccess).toBe(true));
    await waitFor(() => expect(result.current.shared.isSuccess).toBe(true));
    expect(result.current.shared.data?.pages[0].data).toEqual([]);
    expect(
      client
        .getQueryData<{ conversations: Conversation[] }>(PINNED_CONVERSATIONS_KEY)
        ?.conversations.map((r) => r.id),
    ).toContain("foreign-pin");
    const requestsBeforeIdentity = fetchMock.mock.calls.length;
    await act(async () => {
      identity.viewerId = "alice";
      resolve("alice");
      await identity.resolution;
    });
    await waitFor(() =>
      expect(result.current.shared.data?.pages[0].data.map((r) => r.id)).toEqual(["foreign"]),
    );
    expect(result.current.mine.data?.pages[0].data.map((r) => r.id)).toEqual(["owned"]);
    expect(result.current.pinned.data?.conversations.map((r) => r.id)).toEqual(
      includeSharedPins ? ["own-pin", "foreign-pin"] : ["own-pin"],
    );
    expect(result.current.inboxRows.map((r) => r.id).sort()).toEqual(["own-pin", "owned"]);
    expect(result.current.watchedIds).toContain("foreign");
    expect(fetchMock.mock.calls).toHaveLength(requestsBeforeIdentity);
  },
);

it("gates Created ordering and separates its pagination from Updated caches", async () => {
  localStorage.setItem("omnigent:sidebar-view", JSON.stringify({ ordering: "created" }));
  view = "all";
  const { result, rerender } = renderHook(useSidebarData, { wrapper });
  await waitFor(() => expect(result.current.shared.isSuccess).toBe(true));
  expect(
    [...listCalls("mine"), ...listCalls("shared")].every(
      ([url]) => params(url).get("sort_by") === "updated_at",
    ),
  ).toBe(true);
  groupingUi = true;
  fetchMock.mockClear();
  rerender();
  await waitFor(() => expect(result.current.shared.isSuccess).toBe(true));
  expect(result.current.sortBy).toBe("created_at");
  expect(listCalls("mine")).toHaveLength(1);
  expect(listCalls("shared")).toHaveLength(1);
  await act(async () => {
    await result.current.all.fetchNextPage();
  });
  await act(async () => {
    await result.current.all.refetch?.();
  });
  expect(
    [...listCalls("mine"), ...listCalls("shared")].every(
      ([url]) => params(url).get("sort_by") === "created_at",
    ),
  ).toBe(true);
  expect(listCalls("mine").some(([url]) => params(url).has("after"))).toBe(true);
  expect(
    client.getQueryData(["conversations", "", false, null, "mine", "created_at"]),
  ).toBeDefined();
  expect(client.getQueryData(["conversations", "", false, null, "mine"])).toBeDefined();
  await act(async () => {
    result.current.updateView({ ordering: "updated" });
  });
  expect(result.current.sortBy).toBe("updated_at");
  expect(JSON.parse(localStorage.getItem("omnigent:sidebar-view")!).ordering).toBe("updated");
});

it.each([false, true])(
  "clears destination sort snapshots while folders, pins and Archived reload (archived folder: %s)",
  async (archivedFolder) => {
    groupingUi = true;
    view = "all";
    client.setQueryDefaults(["project-sessions"], { staleTime: 30_000 });
    let updatedAt = 100;
    let release!: () => void;
    let pending = Promise.resolve();
    fetchMock.mockImplementation(async (url: string) => {
      await pending;
      const p = params(url);
      const next: Conversation = {
        ...row(p.get("visibility") ?? "mine", p.get("visibility") === "shared"),
        updated_at: updatedAt,
        archived: p.get("visibility") === "archived" || p.get("include_archived") === "true",
        labels: p.has("pinned") ? { [PINNED_LABEL_KEY]: "1" } : {},
      };
      return response([next]);
    });
    const { result } = renderHook(
      () => {
        const sidebar = useSidebarData();
        const folder = useProjectSessions("folder", true, sidebar.sortBy, archivedFolder);
        const archived = useArchivedSessions(true, sidebar.sortBy);
        return { ...sidebar, folder, archived };
      },
      { wrapper },
    );
    const timestamps = () => [
      ...[
        result.current.mine,
        result.current.shared,
        result.current.folder,
        result.current.archived,
      ].map((query) => query.data?.pages[0].data[0]?.updated_at),
      result.current.pinned.data?.conversations[0]?.updated_at,
    ];
    await waitFor(() => expect(timestamps()).toEqual([100, 100, 100, 100, 100]));
    act(() => result.current.updateView({ ordering: "created" }));
    await waitFor(() => expect(timestamps()).toEqual([100, 100, 100, 100, 100]));
    updatedAt = 200;
    await act(async () => {
      await result.current.all.refetch?.();
    });
    await waitFor(() => expect(result.current.mine.data?.pages[0].data[0].updated_at).toBe(200));
    expect(
      client.getQueryData<ScopeCacheData>(["conversations", "", false, null, "mine"])?.pages[0]
        .data[0].updated_at,
    ).toBe(100);

    const unrelatedKey = ["conversations", "search", false];
    const unrelatedData = {
      pages: [sessionRowsPage([row("search-result")])],
      pageParams: [undefined],
    };
    client.setQueryData(unrelatedKey, unrelatedData);
    pending = new Promise<void>((resolve) => {
      release = resolve;
    });
    fetchMock.mockClear();
    act(() => result.current.updateView({ ordering: "updated" }));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(5));
    expect(timestamps()).toEqual([undefined, undefined, undefined, undefined, undefined]);
    expect(
      [
        result.current.mine,
        result.current.shared,
        result.current.folder,
        result.current.archived,
        result.current.pinned,
      ].every((query) => query.isLoading),
    ).toBe(true);
    expect(client.getQueryData(unrelatedKey)).toBe(unrelatedData);
    await act(async () => {
      release();
    });
    await waitFor(() => expect(timestamps()).toEqual([200, 200, 200, 200, 200]));
    expect(fetchMock).toHaveBeenCalledTimes(5);
    expect(fetchMock.mock.calls.every(([url]) => params(url).get("sort_by") === "updated_at")).toBe(
      true,
    );
    expect(
      client.getQueryState(["conversations", "", false, null, "mine", "created_at"])?.isInvalidated,
    ).toBe(true);
    expect(
      client.getQueryState(["project-sessions", "folder", "created_at", archivedFolder])
        ?.isInvalidated,
    ).toBe(true);

    updatedAt = 300;
    pending = new Promise<void>((resolve) => {
      release = resolve;
    });
    fetchMock.mockClear();
    act(() => result.current.updateView({ ordering: "created" }));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(5));
    expect(timestamps()).toEqual([undefined, undefined, undefined, undefined, undefined]);
    await act(async () => {
      release();
    });
    await waitFor(() => expect(timestamps()).toEqual([300, 300, 300, 300, 300]));
    expect(fetchMock).toHaveBeenCalledTimes(5);
    fetchMock.mockClear();
    act(() => result.current.updateView({ ordering: "created", grouping: "status" }));
    expect(fetchMock).not.toHaveBeenCalled();
  },
);

it("keeps Custom on its base's caches and saves cutoff-second arrivals through storage failures", async () => {
  groupingUi = true;
  const { result } = renderHook(useSidebarData, { wrapper });
  await waitFor(() => expect(result.current.mine.isSuccess).toBe(true));
  fetchMock.mockClear();
  const custom = { base: "updated", since: 100, ids: ["mine"] } as const;
  act(() => result.current.updateView({ ordering: "custom", custom }));
  expect(result.current.sortBy).toBe("updated_at");
  expect(result.current.customOrder?.positions.get("mine")).toBe(0);
  expect(fetchMock).not.toHaveBeenCalled();

  // Same-second history stays below; a session this tab saw created then is new.
  const setItem = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
    throw new DOMException("Quota exceeded", "QuotaExceededError");
  });
  const arrival = { ...row("arrival"), created_at: 100 };
  markRecentlyCreated(arrival);
  act(() =>
    client.setQueryData<ScopeCacheData>(["conversations", "", false, null, "mine"], (data) => ({
      ...data!,
      pages: [sessionRowsPage([arrival, { ...row("history"), created_at: 100 }, row("mine")])],
    })),
  );
  await waitFor(() => expect(result.current.view.custom?.ids).toEqual(["arrival", "mine"]));
  expect(result.current.loadedRows.map((r) => r.id)).toContain("history");
  expect(setItem).toHaveBeenCalled();
  setItem.mockRestore();
  // Loading more history, including the cutoff second, never writes the preference.
  const writes = vi.spyOn(Storage.prototype, "setItem");
  act(() =>
    client.setQueryData<ScopeCacheData>(["conversations", "", false, null, "mine"], (data) => ({
      ...data!,
      pages: [...data!.pages, sessionRowsPage([row("older"), { ...row("tie"), created_at: 100 }])],
    })),
  );
  await waitFor(() => expect(result.current.loadedRows.map((r) => r.id)).toContain("tie"));
  expect(writes).not.toHaveBeenCalled();
  expect(result.current.view.custom?.ids).toEqual(["arrival", "mine"]);
  act(() => result.current.updateView({ ordering: "created" }));
  expect(result.current.sortBy).toBe("created_at");
  act(() => result.current.updateView({ ordering: "custom" }));
  expect(result.current.sortBy).toBe("updated_at");
  expect(JSON.parse(localStorage.getItem("omnigent:sidebar-view")!).custom.ids).toEqual([
    "arrival",
    "mine",
  ]);
});

it("saves a cutoff-second arrival at the top with the keep-alive window off", async () => {
  setOmnigentHostConfig({ sidebarCacheTtlSeconds: 0 });
  groupingUi = true;
  const { result } = renderHook(useSidebarData, { wrapper });
  await waitFor(() => expect(result.current.mine.isSuccess).toBe(true));
  const custom = { base: "updated", since: 100, ids: ["mine"] } as const;
  act(() => result.current.updateView({ ordering: "custom", custom }));

  // The row isn't kept in list fetches, but this tab still knows it is new.
  const arrival = { ...row("arrival"), created_at: 100 };
  markRecentlyCreated(arrival);
  expect(recentlyCreatedSessions.has("arrival")).toBe(false);
  act(() =>
    client.setQueryData<ScopeCacheData>(["conversations", "", false, null, "mine"], (data) => ({
      ...data!,
      pages: [sessionRowsPage([arrival, { ...row("history"), created_at: 100 }, row("mine")])],
    })),
  );
  await waitFor(() => expect(result.current.view.custom?.ids).toEqual(["arrival", "mine"]));
  expect(result.current.loadedRows.map((r) => r.id)).toContain("history");
});

it("saves an arrival marked again at a longer window, after its first mark's deadline", async () => {
  setOmnigentHostConfig({ sidebarCacheTtlSeconds: 0 });
  groupingUi = true;
  const { result } = renderHook(useSidebarData, { wrapper });
  await waitFor(() => expect(result.current.mine.isSuccess).toBe(true));
  const custom = { base: "updated", since: 100, ids: ["mine"] } as const;
  act(() => result.current.updateView({ ordering: "custom", custom }));
  act(() => result.current.updateView({ ordering: "updated" }));

  // With Custom off, the arrival is marked at 0, then again once the window is 300.
  const arrival = { ...row("arrival"), created_at: 100 };
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"] });
  markRecentlyCreated(arrival);
  vi.advanceTimersByTime(30_000);
  setOmnigentHostConfig({ sidebarCacheTtlSeconds: 300 });
  markRecentlyCreated(arrival);
  vi.advanceTimersByTime(31_000);
  vi.useRealTimers();
  act(() =>
    client.setQueryData<ScopeCacheData>(["conversations", "", false, null, "mine"], (data) => ({
      ...data!,
      pages: [sessionRowsPage([arrival, row("mine")])],
    })),
  );
  act(() => result.current.updateView({ ordering: "custom" }));
  await waitFor(() => expect(result.current.view.custom?.ids).toEqual(["arrival", "mine"]));
});

it("lists every loaded Shared row on All only while Shared with me is its own section", async () => {
  view = "all";
  config = { ...config, inboxIncludesShared: true };
  // A page of newer own sessions with more to load, and one older shared session.
  fetchMock.mockImplementation(async (url: string) => {
    const p = params(url);
    if (p.has("pinned")) return response([]);
    return p.get("visibility") === "shared"
      ? response([{ ...row("shared-older", true), updated_at: 50 }])
      : response([row("mine")], true);
  });
  const ids = (query: SidebarListQuery) => query.data?.pages[0]?.data.map((r) => r.id);
  const { result, rerender } = renderHook(useSidebarData, { wrapper });
  await waitFor(() => expect(result.current.shared.isSuccess).toBe(true));
  // The flag-off sidebar mixes both scopes into one list, which stops at Mine's tail.
  expect(ids(result.current.all)).toEqual(["mine"]);
  groupingUi = true;
  rerender();
  expect(result.current.splitShared).toBe(true);
  expect(ids(result.current.all)).toEqual(["mine", "shared-older"]);
  // The Inbox still lists both scopes together.
  expect(ids(result.current.inbox)).toEqual(["mine"]);
  // Grouping folds Shared into the groups, so All is one mixed list again.
  act(() => result.current.updateView({ grouping: "status" }));
  expect(result.current.splitShared).toBe(false);
  expect(ids(result.current.all)).toEqual(["mine"]);
});
