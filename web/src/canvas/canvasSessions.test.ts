import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createElement, type ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  CONNECTED_STREAM_REFETCH_INTERVAL_MS,
  type Conversation,
  type ConversationsPage,
} from "@/hooks/useConversations";
import * as host from "@/lib/host";
import * as identity from "@/lib/identity";
import { sessionUpdatesSocket } from "@/lib/sessionUpdatesSocket";
import {
  applyLiveRows,
  cachedSessionPreview,
  INITIAL_SESSION_PAGE_LIMIT,
  loadAllSessions,
  SESSION_PAGE_LIMIT,
  SESSION_POLL_INTERVAL_MS,
  useCanvasSessions,
} from "./canvasSessions";

vi.mock("@/lib/identity", () => ({
  authenticatedFetch: vi.fn(),
  getCurrentUserId: vi.fn(() => null),
  resolveIdentity: vi.fn(async () => null),
}));

vi.mock("@/lib/host", () => ({
  getOmnigentPollIntervals: vi.fn(() => undefined),
  getOmnigentServerIdentity: vi.fn(() => "server-a"),
}));

vi.mock("@/lib/sessionUpdatesSocket", () => ({
  sessionUpdatesSocket: { isConnected: vi.fn(() => false) },
}));

function session(
  id: string,
  updatedAt: number,
  overrides: Partial<Conversation> = {},
): Conversation {
  return {
    id,
    object: "conversation",
    title: id,
    created_at: 1,
    updated_at: updatedAt,
    labels: {},
    permission_level: null,
    status: "idle",
    ...overrides,
  };
}

function page(data: Conversation[], lastId: string | null, hasMore: boolean): ConversationsPage {
  return { data, first_id: data[0]?.id ?? null, last_id: lastId, has_more: hasMore };
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

/** Query strings of every list request so far. */
function requestedQueries(): URLSearchParams[] {
  return vi
    .mocked(identity.authenticatedFetch)
    .mock.calls.map(([path]) => new URLSearchParams(String(path).split("?")[1]));
}

function resolveViewer(viewerId = "me"): void {
  vi.mocked(identity.getCurrentUserId).mockReturnValue(viewerId);
  vi.mocked(identity.resolveIdentity).mockResolvedValue(viewerId);
}

beforeEach(() => {
  vi.mocked(host.getOmnigentPollIntervals).mockReset().mockReturnValue(undefined);
  vi.mocked(host.getOmnigentServerIdentity).mockReset().mockReturnValue("server-a");
  vi.mocked(identity.authenticatedFetch).mockReset();
  vi.mocked(identity.getCurrentUserId).mockReset().mockReturnValue(null);
  vi.mocked(identity.resolveIdentity).mockReset().mockResolvedValue(null);
  vi.mocked(sessionUpdatesSocket.isConnected).mockReset().mockReturnValue(false);
  window.sessionStorage.clear();
});

afterEach(() => {
  document.cookie = "omnigent_admin_view=; Max-Age=0; Path=/";
  vi.useRealTimers();
});

describe("loadAllSessions", () => {
  it("takes a quick first page, follows filtered cursors, and returns only owned server rows", async () => {
    vi.mocked(identity.resolveIdentity).mockResolvedValue("me");
    vi.mocked(identity.authenticatedFetch)
      .mockResolvedValueOnce(
        jsonResponse(
          page(
            [
              session("a", 9, { owner: "me" }),
              session("b", 8),
              session("shared", 7, { owner: "someone-else", permission_level: 4 }),
            ],
            "shared",
            true,
          ),
        ),
      )
      .mockResolvedValueOnce(
        jsonResponse(page([session("c", 6, { owner: "me", permission_level: 1 })], null, false)),
      );
    const progress: { ids: string[]; hasMore: boolean }[] = [];

    const result = await loadAllSessions([], (update) =>
      progress.push({ ids: update.sessions.map((row) => row.id), hasMore: update.hasMore }),
    );

    const queries = requestedQueries();
    expect(queries.map((query) => query.get("limit"))).toEqual([
      String(INITIAL_SESSION_PAGE_LIMIT),
      String(SESSION_PAGE_LIMIT),
    ]);
    expect(queries[1].get("after")).toBe("shared");
    expect(queries[0].get("kind")).toBe("default");
    expect(queries[0].get("sort_by")).toBe("updated_at");
    expect(queries.map((query) => query.get("visibility"))).toEqual(["mine", "mine"]);
    expect(progress).toEqual([
      { ids: ["a", "b"], hasMore: true },
      { ids: ["a", "b", "c"], hasMore: false },
    ]);
    expect(result.map((row) => row.id)).toEqual(["a", "b", "c"]);
  });

  it("starts with a full page when a preview exists and keeps the preview merged until complete", async () => {
    resolveViewer();
    const preview = [
      session("p", 5),
      session("a", 9),
      session("shared", 10, { owner: "someone-else" }),
    ];
    vi.mocked(identity.authenticatedFetch)
      .mockResolvedValueOnce(jsonResponse(page([session("a", 9)], "a", true)))
      .mockResolvedValueOnce(jsonResponse(page([session("z", 1)], null, false)));
    const progress: string[][] = [];

    const result = await loadAllSessions(preview, (update) =>
      progress.push(update.sessions.map((row) => row.id)),
    );

    expect(requestedQueries()[0].get("limit")).toBe(String(SESSION_PAGE_LIMIT));
    // Mid-load the preview's "p" is still present; the final set drops it.
    expect(progress).toEqual([
      ["p", "a"],
      ["a", "z"],
    ]);
    expect(result.map((row) => row.id)).toEqual(["a", "z"]);
  });

  it("drops archived and child rows and rejects a missing or repeated cursor", async () => {
    vi.mocked(identity.authenticatedFetch).mockResolvedValueOnce(
      jsonResponse(
        page(
          [
            session("keep", 3),
            session("archived", 2, { archived: true }),
            session("child", 1, { parent_session_id: "keep" }),
          ],
          null,
          false,
        ),
      ),
    );
    expect((await loadAllSessions([], () => undefined)).map((row) => row.id)).toEqual(["keep"]);

    vi.mocked(identity.authenticatedFetch).mockResolvedValueOnce(
      jsonResponse(page([session("a", 1)], null, true)),
    );
    await expect(loadAllSessions([], () => undefined)).rejects.toThrow("no next cursor");

    vi.mocked(identity.authenticatedFetch)
      .mockResolvedValueOnce(jsonResponse(page([session("a", 1)], "a", true)))
      .mockResolvedValueOnce(jsonResponse(page([session("b", 1)], "a", true)));
    await expect(loadAllSessions([], () => undefined)).rejects.toThrow("repeated cursor");
  });

  it("surfaces a failed page as an error", async () => {
    vi.mocked(identity.authenticatedFetch).mockResolvedValueOnce(jsonResponse({}, 503));
    await expect(loadAllSessions([], () => undefined)).rejects.toThrow("503");
  });

  it("does not confirm an empty list when identity fails but owned sessions arrive", async () => {
    vi.mocked(identity.authenticatedFetch).mockResolvedValueOnce(
      jsonResponse(page([session("owned", 1, { owner: "me" })], null, false)),
    );
    const onProgress = vi.fn();
    await expect(loadAllSessions([], onProgress)).rejects.toThrow("determine session ownership");
    expect(onProgress).not.toHaveBeenCalled();
  });
});

describe("cachedSessionPreview", () => {
  it("reads only owned top-level active rows, newest first, capped, without guessing identity", () => {
    resolveViewer();
    const client = new QueryClient();
    client.setQueryData(["conversations", "", true], {
      pageParams: [undefined],
      pages: [
        page(
          [
            session("old", 1),
            session("legacy-admin", 2, { permission_level: 4 }),
            session("new", 3, { owner: "me", permission_level: 1 }),
            session("shared-grant", 4, { permission_level: 1 }),
            session("shared-owner", 5, { owner: "someone-else", permission_level: 4 }),
            session("archived", 9, { archived: true }),
            session("child", 8, { parent_session_id: "new" }),
          ],
          null,
          false,
        ),
      ],
    });
    expect(cachedSessionPreview(client).map((row) => row.id)).toEqual([
      "new",
      "legacy-admin",
      "old",
    ]);
    expect(cachedSessionPreview(client, 1).map((row) => row.id)).toEqual(["new"]);
    vi.mocked(identity.getCurrentUserId).mockReturnValue(null);
    expect(cachedSessionPreview(client).map((row) => row.id)).toEqual(["legacy-admin", "old"]);
  });
});

describe("applyLiveRows", () => {
  it("takes fresher rows, ignores older ones, and drops archived or newly shared sessions", () => {
    resolveViewer();
    const stale = session("a", 5, { status: "idle", title: null });
    const untouched = session("b", 7);
    const olderInCache = session("c", 9, { owner: "me" });
    const live = new Map([
      ["a", session("a", 5, { status: "running", title: "Named" })],
      ["b", session("b", 7)],
      ["c", session("c", 3, { status: "running", owner: "someone-else" })],
      ["d", session("d", 8, { archived: true })],
      ["e", session("e", 8, { owner: "someone-else" })],
      ["f", session("f", 8, { permission_level: 1 })],
    ]);
    const next = applyLiveRows(
      [
        stale,
        untouched,
        olderInCache,
        session("d", 8),
        session("e", 8, { owner: "me" }),
        session("f", 8, { permission_level: 4 }),
      ],
      live,
    );
    expect(next.map((row) => [row.id, row.status, row.title])).toEqual([
      ["a", "running", "Named"],
      ["b", "idle", "b"],
      ["c", "idle", "c"],
    ]);
  });

  it("returns an equal list when nothing renders differently", () => {
    const rows = [session("a", 5)];
    expect(applyLiveRows(rows, new Map([["a", session("a", 5)]]))).toEqual(rows);
  });
});

describe("useCanvasSessions", () => {
  function wrapper(client: QueryClient) {
    return ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client }, children);
  }

  it("paints the cached preview at once, then replaces it with the canonical list", async () => {
    const client = new QueryClient();
    client.setQueryData(["conversations", "", true], {
      pageParams: [undefined],
      pages: [page([session("cached", 5)], null, false)],
    });
    let resolvePage!: (value: Response) => void;
    vi.mocked(identity.authenticatedFetch).mockReturnValueOnce(
      new Promise<Response>((resolve) => {
        resolvePage = resolve;
      }),
    );

    const { result } = renderHook(() => useCanvasSessions(), { wrapper: wrapper(client) });

    expect(result.current.loaded).toBe(true);
    expect(result.current.sessions.map((row) => row.id)).toEqual(["cached"]);
    await waitFor(() => expect(result.current.loadingMore).toBe(true));
    expect(result.current.complete).toBe(false);

    await act(async () => {
      resolvePage(jsonResponse(page([session("fresh", 9)], null, false)));
    });
    await waitFor(() => expect(result.current.complete).toBe(true));
    expect(result.current.networkConfirmed).toBe(true);
    expect(result.current.sessions.map((row) => row.id)).toEqual(["fresh"]);
    expect(result.current.loadingMore).toBe(false);
    expect(result.current.error).toBeNull();
  });

  it("paints the last complete list at once on a later visit and refreshes quietly", async () => {
    resolveViewer();
    const client = new QueryClient();
    vi.mocked(identity.authenticatedFetch).mockResolvedValueOnce(
      jsonResponse(page([session("a", 9), session("b", 8)], null, false)),
    );
    const first = renderHook(() => useCanvasSessions(), { wrapper: wrapper(client) });
    await waitFor(() => expect(first.result.current.complete).toBe(true));
    first.unmount();

    let resolvePage!: (value: Response) => void;
    vi.mocked(identity.authenticatedFetch).mockReturnValueOnce(
      new Promise<Response>((resolve) => {
        resolvePage = resolve;
      }),
    );
    const second = renderHook(() => useCanvasSessions(), { wrapper: wrapper(client) });

    // Every card from the previous visit is there before the refresh answers.
    expect(second.result.current.sessions.map((row) => row.id)).toEqual(["a", "b"]);
    expect(second.result.current).toMatchObject({
      loaded: true,
      complete: true,
      networkConfirmed: false,
    });
    await waitFor(() => expect(identity.authenticatedFetch).toHaveBeenCalledTimes(2));
    expect(second.result.current.loadingMore).toBe(false);
    // A remembered list means the refresh starts with a full page.
    expect(requestedQueries()[1].get("limit")).toBe(String(SESSION_PAGE_LIMIT));

    await act(async () => {
      resolvePage(jsonResponse(page([session("a", 10)], null, false)));
    });
    await waitFor(() => expect(second.result.current.sessions.map((row) => row.id)).toEqual(["a"]));
    expect(second.result.current.networkConfirmed).toBe(true);
  });

  it("does not reuse an in-memory list after switching servers for the same viewer", async () => {
    resolveViewer();
    const client = new QueryClient();
    vi.mocked(identity.authenticatedFetch).mockResolvedValueOnce(
      jsonResponse(page([session("same", 9)], null, false)),
    );
    const first = renderHook(() => useCanvasSessions(), { wrapper: wrapper(client) });
    await waitFor(() => expect(first.result.current.complete).toBe(true));
    first.unmount();

    vi.mocked(host.getOmnigentServerIdentity).mockReturnValue("server-b");
    let resolvePage!: (value: Response) => void;
    vi.mocked(identity.authenticatedFetch).mockReturnValueOnce(
      new Promise<Response>((resolve) => {
        resolvePage = resolve;
      }),
    );
    const second = renderHook(() => useCanvasSessions(), { wrapper: wrapper(client) });

    expect(second.result.current).toMatchObject({ sessions: [], complete: false });
    await waitFor(() => expect(identity.authenticatedFetch).toHaveBeenCalledTimes(2));
    await act(async () => {
      resolvePage(jsonResponse(page([session("same", 9)], null, false)));
    });
    await waitFor(() => expect(second.result.current.networkConfirmed).toBe(true));

    const keys = Array.from({ length: window.sessionStorage.length }, (_, index) =>
      window.sessionStorage.key(index),
    );
    expect(keys).toEqual(
      expect.arrayContaining([
        expect.stringMatching(/:server-a:me:true$/),
        expect.stringMatching(/:server-b:me:true$/),
      ]),
    );
  });

  it("keeps a load that finishes after Canvas unmounts for the next visit", async () => {
    resolveViewer();
    const client = new QueryClient();
    let resolveLastPage!: (value: Response) => void;
    vi.mocked(identity.authenticatedFetch)
      .mockResolvedValueOnce(jsonResponse(page([session("a", 9)], "a", true)))
      .mockReturnValueOnce(
        new Promise<Response>((resolve) => {
          resolveLastPage = resolve;
        }),
      );

    const first = renderHook(() => useCanvasSessions(), { wrapper: wrapper(client) });
    await waitFor(() => expect(first.result.current.sessions.map((row) => row.id)).toEqual(["a"]));
    expect(first.result.current.complete).toBe(false);
    first.unmount();

    await act(async () => {
      resolveLastPage(jsonResponse(page([session("b", 8)], null, false)));
      await Promise.resolve();
    });

    // Keep the revisit refresh pending so this assertion only observes the cache.
    vi.mocked(identity.authenticatedFetch).mockReturnValueOnce(new Promise<Response>(() => {}));
    const second = renderHook(() => useCanvasSessions(), { wrapper: wrapper(client) });
    expect(second.result.current.sessions.map((row) => row.id)).toEqual(["a", "b"]);
    expect(second.result.current).toMatchObject({
      loaded: true,
      complete: true,
      networkConfirmed: false,
    });
  });

  it("restores the complete list from session storage after a page reload", async () => {
    resolveViewer();
    const firstClient = new QueryClient();
    const liveShaped = session("a", 9);
    delete (liveShaped as Partial<Conversation>).object;
    delete (liveShaped as Partial<Conversation>).status;
    vi.mocked(identity.authenticatedFetch).mockResolvedValueOnce(
      jsonResponse(page([liveShaped, session("b", 8)], null, false)),
    );
    const first = renderHook(() => useCanvasSessions(), { wrapper: wrapper(firstClient) });
    await waitFor(() => expect(first.result.current.complete).toBe(true));
    first.unmount();

    // A new QueryClient models a full page reload; keep its refresh pending so
    // the assertion can only pass from the persisted complete-list cache.
    vi.mocked(identity.authenticatedFetch).mockReturnValueOnce(new Promise<Response>(() => {}));
    const second = renderHook(() => useCanvasSessions(), {
      wrapper: wrapper(new QueryClient()),
    });
    expect(second.result.current.sessions.map((row) => row.id)).toEqual(["a", "b"]);
    expect(second.result.current).toMatchObject({
      loaded: true,
      complete: true,
      networkConfirmed: false,
    });
  });

  it.each([true, false])("restores owned rows only for matching view %s", async (enabled) => {
    if (!enabled) document.cookie = "omnigent_admin_view=off; Path=/";
    window.sessionStorage.setItem(
      "omnigent:canvas-sessions:server-a:me:true",
      JSON.stringify({
        version: 1,
        sessions: [
          session("a", 9, { owner: "me" }),
          session("b", 8),
          session("shared-owner", 7, { owner: "someone-else", permission_level: 4 }),
          session("shared-grant", 6, { permission_level: 1 }),
        ],
      }),
    );
    vi.mocked(identity.resolveIdentity).mockResolvedValue("me");
    const reloadedClient = new QueryClient();
    reloadedClient.setQueryData(["conversations", "", true], {
      pageParams: [undefined],
      pages: [page([session("preview", 10)], null, false)],
    });
    vi.mocked(identity.authenticatedFetch).mockReturnValueOnce(new Promise<Response>(() => {}));
    const reloaded = renderHook(() => useCanvasSessions(), {
      wrapper: wrapper(reloadedClient),
    });

    // Do not flash the short preview while the persisted cache's viewer resolves.
    expect(reloaded.result.current.sessions.map((row) => row.id)).toEqual(
      enabled ? [] : ["preview"],
    );
    expect(reloaded.result.current.loaded).toBe(!enabled);
    await waitFor(() =>
      expect(reloaded.result.current.sessions.map((row) => row.id)).toEqual(
        enabled ? ["a", "b"] : ["preview"],
      ),
    );
    expect(reloaded.result.current).toMatchObject({
      loaded: true,
      complete: enabled,
      networkConfirmed: false,
    });
  });

  it("resolves identity before fetching and never stores an authenticated list as anonymous", async () => {
    let finishIdentity!: (viewerId: string) => void;
    vi.mocked(identity.resolveIdentity).mockReturnValueOnce(
      new Promise<string>((resolve) => {
        finishIdentity = resolve;
      }),
    );
    vi.mocked(identity.authenticatedFetch).mockResolvedValueOnce(
      jsonResponse(page([session("a", 9)], null, false)),
    );

    const { result } = renderHook(() => useCanvasSessions(), {
      wrapper: wrapper(new QueryClient()),
    });
    await waitFor(() => expect(identity.resolveIdentity).toHaveBeenCalled());
    expect(identity.authenticatedFetch).not.toHaveBeenCalled();
    expect(window.sessionStorage.length).toBe(0);

    await act(async () => {
      finishIdentity("me");
    });
    await waitFor(() => expect(result.current.networkConfirmed).toBe(true));
    expect(identity.authenticatedFetch).toHaveBeenCalledTimes(1);
    const keys = Array.from({ length: window.sessionStorage.length }, (_, index) =>
      window.sessionStorage.key(index),
    );
    expect(keys).toHaveLength(1);
    expect(keys[0]).toMatch(/:me:true$/);
    expect(keys[0]).not.toContain(":anonymous");
  });

  it("mirrors a stream patch to the sidebar cache without re-fetching", async () => {
    const client = new QueryClient();
    const key = ["conversations", "", true];
    client.setQueryData(key, {
      pageParams: [undefined],
      pages: [page([session("s", 5, { title: null })], null, false)],
    });
    vi.mocked(identity.authenticatedFetch).mockResolvedValueOnce(
      jsonResponse(page([session("s", 5, { title: null })], null, false)),
    );
    const { result } = renderHook(() => useCanvasSessions(), { wrapper: wrapper(client) });
    await waitFor(() => expect(result.current.complete).toBe(true));
    expect(result.current.sessions[0]).toMatchObject({ status: "idle", title: null });

    // What SessionUpdatesProvider does when the stream reports the session running.
    act(() => {
      client.setQueryData(key, {
        pageParams: [undefined],
        pages: [page([session("s", 5, { status: "running", title: "Ugh" })], null, false)],
      });
    });
    await waitFor(() =>
      expect(result.current.sessions[0]).toMatchObject({ status: "running", title: "Ugh" }),
    );
    expect(identity.authenticatedFetch).toHaveBeenCalledTimes(1);
  });

  it("defers the first load while covered and stops a page walk when covered again", async () => {
    vi.useFakeTimers();
    resolveViewer();
    let finishPage!: (response: Response) => void;
    vi.mocked(identity.authenticatedFetch)
      .mockReturnValueOnce(
        new Promise<Response>((resolve) => {
          finishPage = resolve;
        }),
      )
      .mockResolvedValueOnce(jsonResponse(page([session("fresh", 2)], null, false)));
    const { result, rerender } = renderHook((visible) => useCanvasSessions(visible), {
      initialProps: false,
      wrapper: wrapper(new QueryClient()),
    });
    await act(async () => vi.advanceTimersByTimeAsync(SESSION_POLL_INTERVAL_MS * 2));
    expect(identity.resolveIdentity).not.toHaveBeenCalled();
    expect(identity.authenticatedFetch).not.toHaveBeenCalled();

    await act(async () => rerender(true));
    expect(identity.authenticatedFetch).toHaveBeenCalledTimes(1);
    rerender(false);
    await act(async () => finishPage(jsonResponse(page([session("old", 1)], "old", true))));
    expect(identity.authenticatedFetch).toHaveBeenCalledTimes(1);
    expect(result.current.networkConfirmed).toBe(false);
    expect(result.current.error).toBeNull();
    await act(async () => rerender(true));
    expect(result.current.sessions.map((row) => row.id)).toEqual(["fresh"]);
    expect(result.current.networkConfirmed).toBe(true);
    expect(requestedQueries().map((query) => query.get("after"))).toEqual([null, null]);
  });

  it("pauses polls, focus and sidebar scans, then catches up the cold tail once", async () => {
    vi.useFakeTimers();
    const client = new QueryClient();
    vi.mocked(sessionUpdatesSocket.isConnected).mockReturnValue(true);
    vi.mocked(identity.authenticatedFetch)
      .mockResolvedValueOnce(jsonResponse(page([session("cold", 1)], null, false)))
      .mockResolvedValueOnce(jsonResponse(page([session("cold", 2)], null, false)));
    const { result, rerender } = renderHook((visible) => useCanvasSessions(visible), {
      initialProps: true,
      wrapper: wrapper(client),
    });
    await act(async () => vi.advanceTimersByTimeAsync(0));
    rerender(false);
    const scans = vi.spyOn(client, "getQueriesData");
    client.setQueryData(["conversations"], { pages: [page([session("hot", 3)], null, false)] });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(CONNECTED_STREAM_REFETCH_INTERVAL_MS);
      vi.mocked(sessionUpdatesSocket.isConnected).mockReturnValue(false);
      await vi.advanceTimersByTimeAsync(SESSION_POLL_INTERVAL_MS);
      window.dispatchEvent(new Event("focus"));
      document.dispatchEvent(new Event("visibilitychange"));
    });
    expect(scans).not.toHaveBeenCalled();
    expect(identity.authenticatedFetch).toHaveBeenCalledTimes(1);
    await act(async () => rerender(true));
    expect(result.current.sessions[0]).toMatchObject({ id: "cold", updated_at: 2 });
    expect(identity.authenticatedFetch).toHaveBeenCalledTimes(2);
  });

  it("mirrors only changes missed while covered without postponing the next poll", async () => {
    vi.useFakeTimers();
    const client = new QueryClient();
    const key = ["conversations", "", false];
    const unchanged = session("a", 1, { title: "old sidebar title" });
    const current = session("a", 1, { title: "current title" });
    const other = session("b", 1);
    client.setQueryData(key, { pages: [page([unchanged, other], null, false)] });
    vi.mocked(identity.authenticatedFetch).mockImplementation(async () =>
      jsonResponse(page([current, other], null, false)),
    );
    const { result, rerender } = renderHook((visible) => useCanvasSessions(visible), {
      initialProps: true,
      wrapper: wrapper(client),
    });
    await act(async () => vi.advanceTimersByTimeAsync(0));
    rerender(false);
    act(() => {
      client.setQueryData(key, {
        pages: [page([unchanged, { ...other, status: "running" }], null, false)],
      });
    });
    await act(async () => vi.advanceTimersByTimeAsync(SESSION_POLL_INTERVAL_MS / 2));
    rerender(true);
    expect(result.current.sessions.map((row) => [row.title, row.status])).toEqual([
      ["current title", "idle"],
      ["b", "running"],
    ]);
    rerender(false);
    rerender(true);
    expect(identity.authenticatedFetch).toHaveBeenCalledTimes(1);
    await act(async () => vi.advanceTimersByTimeAsync(SESSION_POLL_INTERVAL_MS / 2));
    expect(identity.authenticatedFetch).toHaveBeenCalledTimes(2);
  });

  it("keeps the connected poll deadline across short covers on both sides of a skipped tick", async () => {
    vi.useFakeTimers();
    vi.mocked(sessionUpdatesSocket.isConnected).mockReturnValue(true);
    vi.mocked(identity.authenticatedFetch).mockImplementation(async () =>
      jsonResponse(page([], null, false)),
    );
    const { rerender } = renderHook((visible) => useCanvasSessions(visible), {
      initialProps: true,
      wrapper: wrapper(new QueryClient()),
    });
    const advance = (ms: number) => act(async () => vi.advanceTimersByTimeAsync(ms));
    await advance(SESSION_POLL_INTERVAL_MS - 1);
    rerender(false);
    await advance(2);
    rerender(true);
    await advance(CONNECTED_STREAM_REFETCH_INTERVAL_MS - SESSION_POLL_INTERVAL_MS - 3);
    rerender(false);
    await advance(1);
    rerender(true);
    await advance(0);
    expect(identity.authenticatedFetch).toHaveBeenCalledTimes(1);
    await advance(1);
    expect(identity.authenticatedFetch).toHaveBeenCalledTimes(2);
  });

  it("polls every base interval while disconnected", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.mocked(identity.authenticatedFetch).mockImplementation(async () =>
      jsonResponse(page([], null, false)),
    );
    const { result } = renderHook(() => useCanvasSessions(), {
      wrapper: wrapper(new QueryClient()),
    });
    await waitFor(() => expect(result.current.complete).toBe(true));
    expect(identity.authenticatedFetch).toHaveBeenCalledTimes(1);

    // Disconnected: a poll fires on every base tick, unchanged from before.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(SESSION_POLL_INTERVAL_MS + 50);
    });
    expect(identity.authenticatedFetch).toHaveBeenCalledTimes(2);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(SESSION_POLL_INTERVAL_MS + 50);
    });
    expect(identity.authenticatedFetch).toHaveBeenCalledTimes(3);
  });

  it("uses the host-provided Canvas session poll interval", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.mocked(host.getOmnigentPollIntervals).mockReturnValue({ canvasSessions: 2 });
    vi.mocked(identity.authenticatedFetch).mockImplementation(async () =>
      jsonResponse(page([], null, false)),
    );
    const { result } = renderHook(() => useCanvasSessions(), {
      wrapper: wrapper(new QueryClient()),
    });
    await waitFor(() => expect(result.current.complete).toBe(true));

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_050);
    });
    expect(identity.authenticatedFetch).toHaveBeenCalledTimes(2);
  });

  it("polls at the slower connected cadence, still reconciling cold cards", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.mocked(sessionUpdatesSocket.isConnected).mockReturnValue(true);
    vi.mocked(identity.authenticatedFetch).mockImplementation(async () =>
      jsonResponse(page([], null, false)),
    );
    const { result } = renderHook(() => useCanvasSessions(), {
      wrapper: wrapper(new QueryClient()),
    });
    await waitFor(() => expect(result.current.complete).toBe(true));
    expect(identity.authenticatedFetch).toHaveBeenCalledTimes(1);

    // Connected: the first base tick is skipped, so no poll at 30s.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(SESSION_POLL_INTERVAL_MS + 50);
    });
    expect(identity.authenticatedFetch).toHaveBeenCalledTimes(1);

    // The second base tick reaches the connected cadence (60s): the cold-tail
    // reconciliation poll fires.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(SESSION_POLL_INTERVAL_MS);
    });
    expect(identity.authenticatedFetch).toHaveBeenCalledTimes(2);
  });

  it("reconciles a connected canvas card that the sidebar cache never covers", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    resolveViewer("me");
    vi.mocked(sessionUpdatesSocket.isConnected).mockReturnValue(true);
    // The stream never sees this card (it's off the sidebar's watch set), and
    // its ["conversations"] cache stays empty — so the connected-cadence poll
    // is the only thing that can bring the card current.
    vi.mocked(identity.authenticatedFetch)
      .mockResolvedValueOnce(
        jsonResponse(page([session("cold", 1, { title: "old" })], null, false)),
      )
      .mockResolvedValue(jsonResponse(page([session("cold", 2, { title: "new" })], null, false)));
    const { result } = renderHook(() => useCanvasSessions(), {
      wrapper: wrapper(new QueryClient()),
    });
    await waitFor(() => expect(result.current.complete).toBe(true));
    expect(result.current.sessions[0]).toMatchObject({ id: "cold", title: "old" });

    await act(async () => {
      await vi.advanceTimersByTimeAsync(CONNECTED_STREAM_REFETCH_INTERVAL_MS + 50);
    });
    await waitFor(() =>
      expect(result.current.sessions[0]).toMatchObject({ id: "cold", title: "new" }),
    );
  });

  it("reports an initial failure and keeps cards through a failed refresh on focus", async () => {
    const client = new QueryClient();
    vi.mocked(identity.authenticatedFetch)
      .mockResolvedValueOnce(jsonResponse({}, 500))
      .mockResolvedValueOnce(jsonResponse(page([session("a", 1)], null, false)))
      .mockResolvedValueOnce(jsonResponse({}, 502));

    const { result } = renderHook(() => useCanvasSessions(), { wrapper: wrapper(client) });
    await waitFor(() => expect(result.current.error).toContain("500"));
    expect(result.current.loaded).toBe(true);
    expect(result.current.sessions).toEqual([]);

    await act(async () => {
      await result.current.refresh();
    });
    expect(result.current.sessions.map((row) => row.id)).toEqual(["a"]);
    expect(result.current.error).toBeNull();

    // Focus refreshes only once a poll interval has passed since the last one.
    const now = vi.spyOn(Date, "now").mockReturnValue(Date.now() + SESSION_POLL_INTERVAL_MS);
    try {
      await act(async () => {
        window.dispatchEvent(new Event("focus"));
        await Promise.resolve();
      });
      await waitFor(() => expect(result.current.error).toContain("502"));
    } finally {
      now.mockRestore();
    }
    expect(result.current.sessions.map((row) => row.id)).toEqual(["a"]);
    expect(result.current.loadingMore).toBe(false);
    expect(identity.authenticatedFetch).toHaveBeenCalledTimes(3);
  });

  it("skips focus and visibility refreshes within a poll interval of the last one", async () => {
    // Each refresh walks every session, and focus flips every time the user
    // switches windows.
    const client = new QueryClient();
    vi.mocked(identity.authenticatedFetch).mockResolvedValue(
      jsonResponse(page([session("a", 1)], null, false)),
    );
    const { result } = renderHook(() => useCanvasSessions(), { wrapper: wrapper(client) });
    await waitFor(() => expect(result.current.complete).toBe(true));
    expect(identity.authenticatedFetch).toHaveBeenCalledTimes(1);

    await act(async () => {
      window.dispatchEvent(new Event("focus"));
      document.dispatchEvent(new Event("visibilitychange"));
      await Promise.resolve();
    });
    expect(identity.authenticatedFetch).toHaveBeenCalledTimes(1);

    const now = vi.spyOn(Date, "now").mockReturnValue(Date.now() + SESSION_POLL_INTERVAL_MS);
    try {
      await act(async () => {
        window.dispatchEvent(new Event("focus"));
        await Promise.resolve();
      });
      await waitFor(() => expect(identity.authenticatedFetch).toHaveBeenCalledTimes(2));
      // A tab coming back into view after another interval also refreshes.
      now.mockReturnValue(Date.now() + SESSION_POLL_INTERVAL_MS);
      await act(async () => {
        document.dispatchEvent(new Event("visibilitychange"));
        await Promise.resolve();
      });
      await waitFor(() => expect(identity.authenticatedFetch).toHaveBeenCalledTimes(3));
    } finally {
      now.mockRestore();
    }
  });
});
