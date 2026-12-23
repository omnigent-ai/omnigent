// Guards shared sidebar requests, disconnected polling cadence and cached row projections.
import { type InfiniteData, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { readSavedSessionList } from "@/lib/savedSessionList";
import { seedSavedSessionList } from "@/test/savedSessionListSeed";
import { WIRE_MINIMAL_ROW, WIRE_SESSION_PAGE, wireListRow } from "@/test/sessionListWire";
import { sidebarConfig } from "@/lib/sidebarConfig";
import { PINNED_LABEL_KEY } from "@/lib/sessionListCache";
import { sessionRowsPage, type ScopeCacheData } from "@/lib/sidebarData";
import {
  acknowledgeLocalElicitationResolution,
  beginLocalElicitationResolution,
  cancelLocalElicitationResolution,
  resetLocalElicitationResolutionsForTests,
  useLocalElicitationResolutions,
} from "@/lib/localElicitationResolutions";
import type { Conversation, ConversationsPage } from "./useConversations";
import {
  SidebarDataProvider,
  useLoadedConversation,
  useLoadedConversations,
  useLoadedConversationsSelector,
  useSidebarData,
} from "./useSidebarData";
import { useArchivedSessions } from "./useScopeCache";
import { useAgentCatalog, useAvailableAgents, useSessionAgents } from "./useAvailableAgents";
import { useDirectorySessions } from "./useDirectorySessions";

const viewer = vi.hoisted(() => ({ id: null as string | null }));
vi.mock("./useViewerId", () => ({ useViewerId: () => viewer.id }));
const stream = vi.hoisted(() => ({ connected: true }));
vi.mock("./useSessionUpdatesConnected", () => ({
  useSessionUpdatesConnected: () => stream.connected,
}));
const fetchMock = vi.fn();
const row = (id: string, permission_level = 4): Conversation =>
  wireListRow(id, {
    permission_level,
    created_at: 1,
    updated_at: 1,
    pending_elicitations_count: 1,
  });
let client: QueryClient;
beforeEach(() => {
  stream.connected = true;
  client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
  fetchMock.mockReset().mockImplementation((url: string) => {
    const params = new URL(url, "http://localhost").searchParams;
    const shared = params.get("visibility") === "shared";
    const pinned = params.get("pinned") === "true";
    const rows = [row(shared ? "shared" : pinned ? "old-pin" : "mine", shared ? 1 : 4)];
    if (pinned) rows[0]!.labels[PINNED_LABEL_KEY] = "1";
    return Promise.resolve({ ok: true, json: async () => sessionRowsPage(rows) });
  });
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => {
  cleanup();
  client.clear();
  viewer.id = null;
  localStorage.clear();
  resetLocalElicitationResolutionsForTests();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

function wrapper({ children }: { children: ReactNode }) {
  return (
    <QueryClientProvider client={client}>
      <SidebarDataProvider>{children}</SidebarDataProvider>
    </QueryClientProvider>
  );
}

it("shares the two scope requests across consumers and includes old pins once", async () => {
  const { result } = renderHook(
    () => ({
      data: useSidebarData(),
      first: useLoadedConversations(),
      second: useLoadedConversations(),
    }),
    { wrapper },
  );
  await waitFor(() => expect(result.current.data.inboxCount).toBe(3));
  expect(fetchMock).toHaveBeenCalledTimes(4);
  const urls = fetchMock.mock.calls.map(([url]) => String(url));
  expect(
    urls.every((url) => new URL(url, "http://localhost").searchParams.get("limit") === "30"),
  ).toBe(true);
  expect(result.current.data.watchedIds.sort()).toEqual(["mine", "old-pin", "shared"]);
  expect(result.current.first.data).toBe(result.current.second.data);
  await act(async () =>
    result.current.data.registerFolder("project", [row("folder"), row("mine")]),
  );
  expect(result.current.data.inboxCount).toBe(4);
  await act(async () => result.current.data.registerFolder("project", null));
  expect(result.current.data.inboxCount).toBe(3);
});

it("keeps the capped summary watch set stable when a folder re-registers", async () => {
  const { result } = renderHook(useSidebarData, { wrapper });
  await waitFor(() => expect(result.current.watchedIds).toContain("mine"));
  const first = Array.from({ length: 100 }, (_, index) => `z-role-${index}`);
  const second = Array.from({ length: 100 }, (_, index) => `a-role-${index}`);
  act(() => {
    result.current.registerFolder(
      "loaded",
      Array.from({ length: 350 }, (_, index) => row(`loaded-${index}`)),
    );
    result.current.registerSummarySessions("first", first);
    result.current.registerSummarySessions("second", second);
  });
  const before = result.current.summarySessionIds;
  expect(before).toHaveLength(200);
  expect(result.current.watchedIds.length + before.length).toBeGreaterThan(500);
  const capped = [...result.current.watchedIds, ...before].slice(0, 500);
  act(() => {
    result.current.registerSummarySessions("first", null);
    result.current.registerSummarySessions("first", [...first]);
  });
  expect(result.current.summarySessionIds).toEqual(before);
  expect([...result.current.watchedIds, ...result.current.summarySessionIds].slice(0, 500)).toEqual(
    capped,
  );
});

it("excludes cached shared rows when disabled and keeps inbox policy separate", async () => {
  let enabled = true;
  const wrap = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>
      <SidebarDataProvider
        config={{ ...sidebarConfig, sharedAvailable: enabled, inboxIncludesShared: false }}
      >
        {children}
      </SidebarDataProvider>
    </QueryClientProvider>
  );
  const { result, rerender } = renderHook(useSidebarData, { wrapper: wrap });
  act(() => result.current.registerView("all"));
  await waitFor(() => expect(result.current.watchedIds).toContain("shared"));
  expect(result.current.inboxCount).toBe(2);
  enabled = false;
  rerender();
  expect(result.current.watchedIds).not.toContain("shared");
  expect(result.current.all.data?.pages[0]?.data.map((r) => r.id)).not.toContain("shared");
});

it("keeps the archived snapshot out of polling and invalidation refetches", async () => {
  const wrap = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  const { result } = renderHook(() => useArchivedSessions(true), { wrapper: wrap });
  await waitFor(() => expect(result.current.isSuccess).toBe(true));
  await act(async () => client.invalidateQueries({ queryKey: ["conversations"] }));
  expect(fetchMock).toHaveBeenCalledTimes(1);
});

it("refreshes mine every 60 seconds and shared every 180 seconds", async () => {
  vi.useFakeTimers();
  stream.connected = false;
  const { result } = renderHook(useSidebarData, { wrapper });
  await act(async () => {
    await vi.advanceTimersByTimeAsync(10);
  });
  expect(result.current.inboxCount).toBe(3);
  fetchMock.mockClear();
  await act(async () => {
    await vi.advanceTimersByTimeAsync(60_000);
  });
  const scopeCalls = (scope: string) =>
    fetchMock.mock.calls.filter(([url]) => {
      const params = new URL(String(url), "http://localhost").searchParams;
      return params.get("visibility") === scope && !params.has("pinned");
    });
  expect(scopeCalls("mine")).toHaveLength(1);
  expect(scopeCalls("shared")).toHaveLength(0);
  await act(async () => {
    await vi.advanceTimersByTimeAsync(120_000);
  });
  expect(scopeCalls("mine")).toHaveLength(3);
  expect(scopeCalls("shared")).toHaveLength(1);
  expect(fetchMock.mock.calls.some(([url]) => String(url).includes("pinned=true"))).toBe(false);
});

const MINE_QUERY_KEY = ["conversations", "", false, null, "mine"];

function setCachedMineCount(count: number) {
  client.setQueryData<ScopeCacheData>(
    MINE_QUERY_KEY,
    (data) =>
      data && {
        ...data,
        pages: data.pages.map((page) => ({
          ...page,
          data: page.data.map((item) =>
            item.id === "mine" ? { ...item, pending_elicitations_count: count } : item,
          ),
        })),
      },
  );
}

it("subtracts an answer in flight from the derived rows until the server count drops", async () => {
  const { result } = renderHook(
    () => ({
      sidebar: useSidebarData(),
      resolutions: useLocalElicitationResolutions(),
    }),
    { wrapper },
  );
  await waitFor(() => expect(result.current.sidebar.inboxCount).toBe(3));

  let holdToken = 0;
  act(() => {
    holdToken = beginLocalElicitationResolution("elicit_1", ["mine"], { nativeDelivery: false });
  });
  expect(result.current.sidebar.inboxCount).toBe(2);
  expect(
    result.current.sidebar.mine.data?.pages[0]?.data.find((item) => item.id === "mine")
      ?.pending_elicitations_count,
  ).toBe(0);
  // The cached page keeps the server's count; the hold lives only in the derived rows.
  expect(
    client
      .getQueryData<ScopeCacheData>(MINE_QUERY_KEY)
      ?.pages[0]?.data.find((item) => item.id === "mine")?.pending_elicitations_count,
  ).toBe(1);

  act(() => acknowledgeLocalElicitationResolution("elicit_1", holdToken));
  act(() => setCachedMineCount(0));
  await waitFor(() => expect(result.current.resolutions.answeredElicitationIds.size).toBe(0));
  expect(result.current.sidebar.inboxCount).toBe(2);
});

it.each([
  ["was pending at the answer", 2, null],
  ["arrived after the answer", 1, 2],
] as const)(
  "never shows the other prompt as answered when it %s",
  async (_case, atAnswer, arrival) => {
    const counts: number[] = [];
    const { result } = renderHook(
      () => {
        const sidebar = useSidebarData();
        const count = sidebar.loadedRows.find(
          (item) => item.id === "mine",
        )?.pending_elicitations_count;
        if (count !== undefined) counts.push(count);
        return sidebar;
      },
      { wrapper },
    );
    await waitFor(() => expect(result.current.inboxCount).toBe(3));
    act(() => setCachedMineCount(atAnswer));
    await waitFor(() => expect(counts.at(-1)).toBe(atAnswer));

    let holdToken = 0;
    act(() => {
      holdToken = beginLocalElicitationResolution("elicit_1", ["mine"], { nativeDelivery: false });
    });
    act(() => acknowledgeLocalElicitationResolution("elicit_1", holdToken));
    if (arrival !== null) {
      act(() => setCachedMineCount(arrival));
      await waitFor(() => expect(counts.at(-1)).toBe(arrival - 1));
    }
    const bothCountedAt = counts.length;
    act(() => setCachedMineCount(1));
    await waitFor(() => expect(result.current.inboxCount).toBe(3));

    expect(counts.slice(bothCountedAt)).not.toContain(0);
    expect(counts.at(-1)).toBe(1);
  },
);

it("shows the server count of a folder row loaded after its prompt was answered", async () => {
  const { result } = renderHook(useSidebarData, { wrapper });
  await waitFor(() => expect(result.current.inboxCount).toBe(3));

  act(() => {
    beginLocalElicitationResolution("elicit_1", ["folder"], { nativeDelivery: false });
  });
  // The server already removed the answered prompt; another one is still pending.
  await act(async () => result.current.registerFolder("project", [row("folder")]));

  expect(result.current.inboxCount).toBe(4);
});

it("restores the count when the POST for an answer in flight fails", async () => {
  const { result } = renderHook(useSidebarData, { wrapper });
  await waitFor(() => expect(result.current.inboxCount).toBe(3));

  let holdToken = 0;
  act(() => {
    holdToken = beginLocalElicitationResolution("elicit_1", ["mine"], { nativeDelivery: false });
  });
  expect(result.current.inboxCount).toBe(2);
  act(() => cancelLocalElicitationResolution("elicit_1", holdToken));
  expect(result.current.inboxCount).toBe(3);
});

it("re-renders a by-id reader only when its own row changes", async () => {
  fetchMock.mockImplementation((url: string) => {
    const params = new URL(url, "http://localhost").searchParams;
    const listed = params.get("visibility") !== "shared" && params.get("pinned") !== "true";
    const rows = listed ? [row("open"), row("other")] : [];
    return Promise.resolve({ ok: true, json: async () => sessionRowsPage(rows) });
  });
  let renders = 0;
  const { result } = renderHook(
    () => {
      renders++;
      return useLoadedConversation("open");
    },
    { wrapper },
  );
  await waitFor(() => expect(result.current?.id).toBe("open"));
  const setStatus = (id: string, status: Conversation["status"]) =>
    act(() => {
      client.setQueriesData<InfiniteData<ConversationsPage>>(
        { queryKey: ["conversations"] },
        (data) =>
          data && {
            ...data,
            pages: data.pages.map((page) => ({
              ...page,
              data: page.data.map((conversation) =>
                conversation.id === id ? { ...conversation, status } : conversation,
              ),
            })),
          },
      );
    });
  // A second reader on the same cache shows when the list update has landed.
  const other = renderHook(() => useLoadedConversation("other"), { wrapper });
  await waitFor(() => expect(other.result.current?.id).toBe("other"));
  const before = { renders, row: result.current };
  // Another session's turn edge leaves this reader alone.
  setStatus("other", "running");
  await waitFor(() => expect(other.result.current?.status).toBe("running"));
  expect(renders).toBe(before.renders);
  expect(result.current).toBe(before.row);
  setStatus("open", "running");
  await waitFor(() => expect(result.current?.status).toBe("running"));
});

it("skips renders of landing readers while rows update but their selections hold", async () => {
  fetchMock.mockImplementation((url: string) => {
    const params = new URL(url, "http://localhost").searchParams;
    const listed = params.get("visibility") !== "shared" && params.get("pinned") !== "true";
    const rows = listed ? [{ ...row("a"), host_id: "h1", workspace: "/repo" }] : [];
    return Promise.resolve({ ok: true, json: async () => sessionRowsPage(rows) });
  });
  let renders = 0;
  const { result } = renderHook(
    () => {
      renders++;
      return {
        empty: useLoadedConversationsSelector(({ rows }) => rows?.length === 0),
        directories: useDirectorySessions(true).data,
        agents: useSessionAgents().data,
      };
    },
    { wrapper },
  );
  const full = renderHook(() => useLoadedConversations().data, { wrapper });
  await waitFor(() => expect(result.current.directories).toHaveLength(1));
  expect(result.current.empty).toBe(false);
  expect(result.current.agents?.map((agent) => agent.id)).toEqual(["ag_wire"]);
  const before = { renders, ...result.current };
  const setRows = (update: (row: Conversation) => Conversation) =>
    act(() => {
      client.setQueriesData<InfiniteData<ConversationsPage>>(
        { queryKey: ["conversations"] },
        (data) =>
          data && {
            ...data,
            pages: data.pages.map((page) => ({ ...page, data: page.data.map(update) })),
          },
      );
    });
  setRows((conversation) => ({ ...conversation, title: "Renamed", status: "running" }));
  await waitFor(() => expect(full.result.current?.pages[0]?.data[0]?.title).toBe("Renamed"));
  expect(renders).toBe(before.renders);
  expect(result.current.directories).toBe(before.directories);
  expect(result.current.agents).toBe(before.agents);
  setRows((conversation) => ({ ...conversation, workspace: "/other" }));
  await waitFor(() => expect(result.current.directories?.[0]?.workspace).toBe("/other"));
  expect(result.current.agents).toBe(before.agents);
});

it("shows saved rows in the session list views only, while the viewer's list fails", async () => {
  viewer.id = "alice";
  seedSavedSessionList("alice", [
    wireListRow("saved", { agent_id: "ag_saved", agent_name: "saved-agent" }),
  ]);
  fetchMock.mockImplementation((url: string) => {
    const { pathname, searchParams } = new URL(url, "http://localhost");
    const list = pathname === "/v1/sessions" && searchParams.get("pinned") !== "true";
    if (list && searchParams.get("visibility") === "mine") {
      return Promise.resolve(new Response("{}", { status: 503 }));
    }
    const rows = list && searchParams.get("visibility") === "shared" ? [row("shared", 1)] : [];
    return Promise.resolve({ ok: true, json: async () => sessionRowsPage(rows) });
  });
  const { result } = renderHook(
    () => ({
      sidebar: useSidebarData(),
      directories: useDirectorySessions(true),
      agents: useSessionAgents(),
    }),
    { wrapper },
  );
  // Shown from the first failed attempt, while the list retries.
  await waitFor(() => expect(result.current.sidebar.sessionList.mine.data).toBeDefined());
  await waitFor(() => expect(result.current.sidebar.watchedIds).toEqual(["shared"]));
  const { sidebar, directories, agents } = result.current;
  const ids = (data: { pages: ConversationsPage[] } | undefined) =>
    data?.pages.flatMap((page) => page.data.map((item) => item.id)).sort();
  expect(ids(sidebar.sessionList.mine.data)).toEqual(["saved"]);
  expect(ids(sidebar.sessionList.all.data)).toEqual(["saved", "shared"]);
  // Every other reader sees fetched rows only, so saved rows start no discovery or probes.
  expect(sidebar.mine.data).toBeUndefined();
  expect(ids(sidebar.all.data)).toEqual(["shared"]);
  expect(ids(sidebar.inbox.data)).toEqual(["shared"]);
  expect(sidebar.loadedRows.map((item) => item.id)).toEqual(["shared"]);
  expect(ids(sidebar.loadedData)).toEqual(["shared"]);
  expect(sidebar.inboxCount).toBe(1);
  expect(directories.data).toBeUndefined();
  expect(agents.data).toBeUndefined();
});

it("starts no agent discovery from saved rows", async () => {
  viewer.id = "alice";
  seedSavedSessionList("alice", [
    wireListRow("saved", { agent_id: "ag_saved", agent_name: "saved-agent" }),
  ]);
  const json = (body: unknown) => Promise.resolve(Response.json(body));
  fetchMock.mockImplementation((url: string) => {
    const { pathname, searchParams } = new URL(url, "http://localhost");
    // A deployment that hides a built-in looks up agents found only in sessions.
    if (pathname === "/v1/agents") {
      return json({
        data: [
          { id: "ag_claude", name: "claude-native-ui", harness: "claude-native", builtin: true },
        ],
        has_more: false,
        suppressed_agent_names: ["codex-native-ui"],
      });
    }
    if (pathname === "/v1/harnesses") return json({ data: [] });
    if (pathname.endsWith("/agent")) return json({ id: "ag_saved", harness: "codex-native" });
    if (searchParams.get("visibility") === "mine" && searchParams.get("pinned") !== "true") {
      return Promise.resolve(new Response("{}", { status: 503 }));
    }
    return json(sessionRowsPage([]));
  });
  const { result } = renderHook(
    () => ({
      sidebar: useSidebarData(),
      catalog: useAgentCatalog(true, { sessionAgents: true }),
      picker: useAvailableAgents(),
    }),
    { wrapper },
  );
  await waitFor(() => expect(result.current.sidebar.sessionList.mine.data).toBeDefined());
  await waitFor(() => expect(result.current.catalog.data).toBeDefined());
  await waitFor(() => expect(result.current.picker.data).toBeDefined());
  await act(async () => {});
  expect(fetchMock.mock.calls.filter(([url]) => String(url).endsWith("/agent"))).toEqual([]);
  expect(result.current.picker.data?.map((agent) => agent.id)).not.toContain("ag_saved");
});

it("shows the server's own list rows, saved on one load, after the next load fails", async () => {
  viewer.id = "alice";
  // The page the list endpoint returns, plus a row with only the fields it always sends.
  const page = { ...WIRE_SESSION_PAGE, data: [...WIRE_SESSION_PAGE.data, WIRE_MINIMAL_ROW] };
  const listed = page.data.map((item) => item.id).sort();
  let ownListUp = true;
  fetchMock.mockImplementation((url: string) => {
    const { pathname, searchParams } = new URL(url, "http://localhost");
    const ownList =
      pathname === "/v1/sessions" &&
      searchParams.get("visibility") === "mine" &&
      searchParams.get("pinned") !== "true";
    if (ownList && !ownListUp) return Promise.resolve(new Response("{}", { status: 503 }));
    return Promise.resolve(Response.json(ownList ? page : sessionRowsPage([])));
  });
  const ids = (data: { pages: ConversationsPage[] } | undefined) =>
    data?.pages.flatMap((item) => item.data.map((conversation) => conversation.id)).sort();
  const firstLoad = renderHook(useSidebarData, { wrapper });
  await waitFor(() => expect(firstLoad.result.current.mine.isSuccess).toBe(true));
  expect(ids(firstLoad.result.current.mine.data)).toEqual(listed);
  window.dispatchEvent(new Event("pagehide"));
  firstLoad.unmount();
  expect(
    readSavedSessionList("alice")
      ?.map((item) => item.id)
      .sort(),
  ).toEqual(listed);

  // A reload whose list request fails.
  client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
  ownListUp = false;
  const reload = renderHook(useSidebarData, { wrapper });
  await waitFor(() => expect(reload.result.current.sessionList.mine.data).toBeDefined());
  expect(reload.result.current.mine.data).toBeUndefined();
  expect(ids(reload.result.current.sessionList.mine.data)).toEqual(listed);
  expect(
    reload.result.current.mine.savedData?.pages[0]?.data.find((item) => item.id === "sess_titled")
      ?.title,
  ).toBe("Example title");
});
