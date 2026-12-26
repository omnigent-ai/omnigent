// Unit tests for the conversation-mutation HTTP helpers, plus the
// query-invalidation contract of the stop mutation hook.

import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { act, render, renderHook, screen, waitFor } from "@testing-library/react";
import { createElement, type ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import type { ConversationsInfiniteData } from "@/lib/sessionListCache";
import type { Session } from "@/lib/types";
import { ApiError } from "@/lib/sessionsApi";
import { actionFailedMessage } from "@/lib/actionFailedToast";
import { resetRateLimitWindowForTests } from "@/lib/throttleWindow";
import * as identity from "@/lib/identity";
import * as projectsApi from "@/lib/projectsApi";
import { useSessionUpdatesConnected } from "./useSessionUpdatesConnected";
import {
  deleteConversation,
  fetchConversationsPage,
  markSessionsDeleting,
  fetchAllArchivedProjectNames,
  fetchProjectSessionIds,
  renameConversation,
  useArchiveConversation,
  useArchivedProjectNames,
  useBulkArchiveConversations,
  useBulkDeleteConversations,
  useBulkStopSessions,
  undoArchiveConversations,
  retryListFetch,
  useConversations,
  useCreateProject,
  useLeaveSession,
  useSessionSearch,
  useDeleteProject,
  useProjects,
  useProjectConfig,
  useProjectSessions,
  useRenameProject,
  useUpdateProjectConfig,
  useSyncMutedProjects,
  moveConversationToProject,
  useMoveToProject,
  useMoveToNest,
  withMoveTombstone,
  useRenameConversation,
  useStopAndDeleteConversation,
  useStopSession,
  useTogglePinnedConversation,
  useSetConversationMuted,
  useReorderPinnedConversations,
  fetchPinnedConversations,
  usePinnedConversations,
  clearSessionTombstones,
  markRecentlyCreated,
  clearRecentlyCreated,
  PINNED_CONVERSATIONS_KEY,
  LIST_FETCH_TIMEOUT_MS,
  PROJECTS_REFETCH_INTERVAL_MS,
  type Conversation,
  type PinnedConversationsResult,
  type SessionSortBy,
} from "./useConversations";
import { PINNED_LABEL_KEY, recentlyCreatedSessions } from "@/lib/sessionListCache";
import { isConversationMuted, MUTE_REINDEX_GRACE_MS, MUTED_LABEL_KEY } from "@/lib/sessionMute";
import {
  isExplicitlyUnread,
  markConversationUnread,
  resetReadStateForTests,
} from "./useUnseenConversations";
import { SidebarConfigContext, sidebarConfig } from "@/lib/sidebarConfig";
import { PINNED_CONVERSATION_IDS_STORAGE_KEY } from "@/shell/sidebarNav";
import { useScopeCache } from "./useScopeCache";

vi.mock("./useSessionUpdatesConnected", () => ({ useSessionUpdatesConnected: vi.fn() }));

function mockResponse(body: unknown, init?: { ok?: boolean; status?: number }): Response {
  return {
    ok: init?.ok ?? true,
    status: init?.status ?? 200,
    statusText: "OK",
    json: async () => body,
  } as unknown as Response;
}

const fetchMock = vi.fn();

beforeEach(() => {
  fetchMock.mockReset();
  vi.mocked(useSessionUpdatesConnected).mockReturnValue(false);
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  vi.unstubAllGlobals();
  clearSessionTombstones();
  // Same for the recently-created keep-alive.
  clearRecentlyCreated();
});

describe("renameConversation", () => {
  it("PATCHes /v1/sessions/{id} with the new title", async () => {
    fetchMock.mockResolvedValueOnce(
      mockResponse({
        id: "conv_abc",
        object: "conversation",
        title: "New name",
        created_at: 0,
        updated_at: 1,
        labels: {},
      }),
    );

    const result = await renameConversation("conv_abc", "New name");

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/sessions/conv_abc");
    expect(init.method).toBe("PATCH");
    expect(new Headers(init.headers).get("Content-Type")).toBe("application/json");
    expect(JSON.parse(init.body as string)).toEqual({ title: "New name" });
    expect(result.title).toBe("New name");
  });

  it("url-encodes the conversation id", async () => {
    fetchMock.mockResolvedValueOnce(
      mockResponse({
        id: "x",
        object: "conversation",
        title: "t",
        created_at: 0,
        updated_at: 0,
        labels: {},
      }),
    );
    await renameConversation("conv with space", "t");
    expect(fetchMock.mock.calls[0][0]).toBe("/v1/sessions/conv%20with%20space");
  });

  it("throws on non-2xx", async () => {
    fetchMock.mockResolvedValueOnce(mockResponse({}, { ok: false, status: 404 }));
    await expect(renameConversation("missing", "x")).rejects.toThrow(/404/);
  });

  it("surfaces the backend's rejection message, not the bare status line", async () => {
    // A storage backend that restricts title characters rejects the PATCH
    // with a structured envelope; that reason must reach the caller so the
    // failure toast can show it.
    fetchMock.mockResolvedValueOnce(
      mockResponse(
        {
          error_code: "INVALID_PARAMETER_VALUE",
          message: "Workspace items cannot contain the '/' character",
        },
        { ok: false, status: 400 },
      ),
    );
    await expect(renameConversation("conv_x", "release notes/2026-09")).rejects.toThrow(
      "Workspace items cannot contain the '/' character",
    );
  });
});

describe("useConversations refetch interval", () => {
  function renderConversationsHook(options?: Parameters<typeof useConversations>[2]) {
    fetchMock.mockResolvedValue(
      mockResponse({
        data: [],
        first_id: null,
        last_id: null,
        has_more: false,
      }),
    );
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);

    renderHook(() => useConversations("", false, options), { wrapper });
    const query = queryClient.getQueryCache().find({
      queryKey: ["conversations", "", false],
    });
    return (query?.options as { refetchInterval?: unknown } | undefined)?.refetchInterval;
  }

  it("does not poll by default while the updates stream is connected", () => {
    vi.mocked(useSessionUpdatesConnected).mockReturnValue(true);

    const interval = renderConversationsHook();

    // Non-sidebar consumers should not add steady `/v1/sessions` traffic
    // while the WebSocket is healthy.
    expect(interval).toBe(false);
  });

  it("keeps a low-rate HTTP reconciliation when explicitly requested", () => {
    vi.mocked(useSessionUpdatesConnected).mockReturnValue(true);

    const interval = renderConversationsHook({ reconcileWhileConnected: true });

    // The visible sidebar list opts in because the WebSocket only watches
    // ids already in the cache; without this, sessions created in another
    // tab/CLI never appear.
    expect(interval).toBe(60_000);
  });

  it("uses the disconnected fallback interval when the updates stream is down", () => {
    vi.mocked(useSessionUpdatesConnected).mockReturnValue(false);

    const interval = renderConversationsHook();

    // The disconnected path keeps the prior safety-poll cadence.
    expect(interval).toBe(45_000);
  });
});

describe("useConversations project filter", () => {
  function renderWithProject(project?: string) {
    fetchMock.mockResolvedValue(
      mockResponse({ data: [], first_id: null, last_id: null, has_more: false }),
    );
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    renderHook(() => useConversations("", true, {}, project), { wrapper });
    return queryClient;
  }

  it("sends project= alongside include_archived=true when a project is set", async () => {
    renderWithProject("Design");
    await waitFor(() => expect(fetchMock).toHaveBeenCalled());

    // The archived list must scope server-side, so both params reach the request.
    const url = fetchMock.mock.calls[0][0] as string;
    expect(url).toContain("include_archived=true");
    expect(url).toContain("project=Design");
    expect(url).toContain("visibility=all");
  });

  it("url-encodes a project name with spaces", async () => {
    renderWithProject("My Project");
    await waitFor(() => expect(fetchMock).toHaveBeenCalled());

    const url = fetchMock.mock.calls[0][0] as string;
    expect(url).toContain("project=My+Project");
  });

  it("omits project= when no project is set (all projects)", async () => {
    renderWithProject(undefined);
    await waitFor(() => expect(fetchMock).toHaveBeenCalled());

    // "All projects" must not send an empty project= (the server would read
    // that as "unfiled sessions only").
    const url = fetchMock.mock.calls[0][0] as string;
    expect(url).toContain("include_archived=true");
    expect(url).not.toContain("project=");
  });

  it("coalesces an empty-string project into 'all projects' (base key, no project= param)", async () => {
    const queryClient = renderWithProject("");

    // No distinct four-element "" variant: it shares the base three-element key,
    // so key, request, and cache-membership all agree "all projects".
    const keys = queryClient
      .getQueryCache()
      .getAll()
      .map((q) => q.queryKey as unknown[]);
    expect(keys).toContainEqual(["conversations", "", true]);
    expect(keys.every((k) => k.length === 3)).toBe(true);

    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    expect(fetchMock.mock.calls[0][0] as string).not.toContain("project=");
  });

  it("forwards a project literally named __all__ as project=__all__", async () => {
    renderWithProject("__all__");
    await waitFor(() => expect(fetchMock).toHaveBeenCalled());

    const url = fetchMock.mock.calls[0][0] as string;
    expect(url).toContain("project=__all__");
  });
});

describe.each([undefined, "updated_at", "created_at"] as const)(
  "fetchConversationsPage sorting %s",
  (sortBy) => {
    it.each([undefined, "mine", "shared", "archived"] as const)(
      "sends explicit visibility for %s",
      async (visibility) => {
        fetchMock.mockResolvedValueOnce(
          mockResponse({ data: [], first_id: null, last_id: null, has_more: false }),
        );
        const queryClient = new QueryClient();

        await fetchConversationsPage({
          searchQuery: "",
          includeArchived: false,
          visibility,
          sortBy,
          queryClient,
        });

        const params = new URL(String(fetchMock.mock.calls[0][0]), "http://localhost").searchParams;
        expect(params.get("visibility")).toBe(visibility ?? "all");
        expect(params.get("sort_by")).toBe(sortBy ?? "updated_at");
        expect(params.get("order")).toBe("desc");
        queryClient.clear();
      },
    );
  },
);

describe("useSessionSearch", () => {
  function renderGroup(searchQuery: string, scope: "title" | "content") {
    fetchMock.mockResolvedValue(
      mockResponse({ data: [], first_id: null, last_id: null, has_more: false }),
    );
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    renderHook(() => useSessionSearch(searchQuery, scope, { limit: 8 }), { wrapper });
  }

  it.each(["title", "content"] as const)(
    "requests the %s group of a search, including archived sessions",
    async (scope) => {
      renderGroup("kestrel", scope);
      await waitFor(() => expect(fetchMock).toHaveBeenCalled());

      const [url] = fetchMock.mock.calls[0] as [string, RequestInit];
      const params = new URL(url, "http://localhost").searchParams;
      expect(params.get("search_query")).toBe("kestrel");
      expect(params.get("search_scope")).toBe(scope);
      expect(params.has("expand_families")).toBe(false);
      expect(params.get("include_archived")).toBe("true");
      expect(params.get("limit")).toBe("8");
    },
  );

  it("keeps archived and unarchived searches of the same text apart", async () => {
    fetchMock.mockResolvedValue(
      mockResponse({ data: [], first_id: null, last_id: null, has_more: false }),
    );
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    renderHook(() => useSessionSearch("kestrel", "title", { limit: 8 }), { wrapper });
    // The @ menu's search excludes archived sessions.
    renderHook(() => useSessionSearch("kestrel", "title", { limit: 8, includeArchived: false }), {
      wrapper,
    });
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));

    const archivedParams = fetchMock.mock.calls.map((call) =>
      new URL(String(call[0]), "http://localhost").searchParams.get("include_archived"),
    );
    expect(archivedParams.sort()).toEqual([null, "true"]);
    const keys = queryClient
      .getQueryCache()
      .findAll({ queryKey: ["session-search", "kestrel"] })
      .map((query) => query.queryKey);
    expect(keys).toHaveLength(2);
  });

  it("does not fetch for an empty query", async () => {
    renderGroup("", "title");
    await new Promise((resolve) => {
      setTimeout(resolve, 0);
    });
    expect(fetchMock).not.toHaveBeenCalled();
  });
});

describe("useConversations search timeout", () => {
  function renderSearch(searchQuery: string) {
    fetchMock.mockResolvedValue(
      mockResponse({ data: [], first_id: null, last_id: null, has_more: false }),
    );
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    renderHook(() => useConversations(searchQuery, true), { wrapper });
    return queryClient;
  }

  it("bounds a search fetch with an AbortSignal", async () => {
    renderSearch("linear");
    await waitFor(() => expect(fetchMock).toHaveBeenCalled());

    // A search request can hang if its server-side index is missing, so it
    // carries a timeout signal; the URL still requests the search.
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toContain("search_query=linear");
    expect(init.signal).toBeInstanceOf(AbortSignal);
  });

  it("bounds an ordinary (non-search) list fetch with a deadline, layered on the cancel signal", async () => {
    const timeout = vi.spyOn(AbortSignal, "timeout");
    try {
      renderSearch("");
      await waitFor(() => expect(fetchMock).toHaveBeenCalled());

      // Plain pagination is indexed/fast, but a stalled backend must not hold
      // the sidebar's spinner open for minutes, so the page carries a deadline
      // armed via AbortSignal.timeout — layered on the query's cancel signal,
      // not replacing it.
      const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
      expect(url).not.toContain("search_query=");
      expect(timeout).toHaveBeenCalledWith(LIST_FETCH_TIMEOUT_MS);
      expect(init.signal).toBeInstanceOf(AbortSignal);
      expect(init.signal?.aborted).toBe(false);
    } finally {
      timeout.mockRestore();
    }
  });

  it("settles a hung ordinary list fetch as a retryable gateway-timeout error", async () => {
    // The deadline arms AbortSignal.timeout(LIST_FETCH_TIMEOUT_MS); swap in a
    // signal that fires almost immediately so the test stays fast.
    const timeout = vi.spyOn(AbortSignal, "timeout").mockImplementation(() => {
      const controller = new AbortController();
      setTimeout(() => controller.abort(new DOMException("timed out", "TimeoutError")), 10);
      return controller.signal;
    });
    fetchMock.mockImplementation(
      (_url: string, init?: { signal?: AbortSignal }) =>
        new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener("abort", () => reject(init.signal?.reason));
        }),
    );
    // Zero retry delay: the hook only overrides `retry`, so the default
    // exponential backoff would otherwise make this test wait through ~7s of
    // sleeps to observe the same 4 attempts.
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retryDelay: 0 } },
    });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    try {
      renderHook(() => useConversations("", true), { wrapper });

      // The timeout surfaces as a gateway-timeout ApiError, which the retry
      // policy treats as transient: every deadline-bounded attempt re-arms and
      // retries (up to the policy's 3 retries) before the query settles into
      // its error state — a bounded total, not an endless spinner.
      await waitFor(() => {
        const state = queryClient.getQueryState(["conversations", "", true]);
        expect(state?.status).toBe("error");
      });
      const error = queryClient.getQueryState(["conversations", "", true])?.error;
      expect(error).toBeInstanceOf(ApiError);
      expect(error).toMatchObject({ status: 504 });
      expect(fetchMock).toHaveBeenCalledTimes(4);
    } finally {
      timeout.mockRestore();
      queryClient.clear();
    }
  });

  it("converts a deadline that fires while a body is still streaming into the retryable error", async () => {
    // The headers arrive in time; the deadline fires before the body resolves.
    // The body read happens under the same deadline, so this must surface as
    // the retryable gateway-timeout ApiError — not a terminal TimeoutError.
    const timeout = vi.spyOn(AbortSignal, "timeout").mockImplementation(() => {
      const controller = new AbortController();
      setTimeout(() => controller.abort(new DOMException("timed out", "TimeoutError")), 5);
      return controller.signal;
    });
    fetchMock.mockImplementation(
      () =>
        new Promise<Response>((resolve) => {
          const fake = {
            ok: true,
            status: 200,
            json: () =>
              new Promise((_res, reject) => {
                setTimeout(() => reject(new DOMException("timed out", "TimeoutError")), 20);
              }),
          } as unknown as Response;
          setTimeout(() => resolve(fake), 1);
        }),
    );
    const queryClient = new QueryClient();
    try {
      const promise = fetchConversationsPage({
        searchQuery: "",
        includeArchived: false,
        queryClient,
      });
      await expect(promise).rejects.toMatchObject({ status: 504 });
    } finally {
      timeout.mockRestore();
    }
  });

  it("does not retry a client-side search timeout, but retries other errors", () => {
    const queryClient = renderSearch("linear");
    const query = queryClient.getQueryCache().find({
      queryKey: ["conversations", "linear", true],
    });
    const retry = (query?.options as { retry?: unknown } | undefined)?.retry as (
      failureCount: number,
      error: unknown,
    ) => boolean;
    expect(typeof retry).toBe("function");

    // A fired AbortSignal.timeout rejects with a TimeoutError DOMException —
    // terminal, so retrying would only re-arm the same slow request.
    const timeoutError = new DOMException("timeout", "TimeoutError");
    expect(retry(0, timeoutError)).toBe(false);

    // A genuine server/network error still retries (up to the default cap).
    expect(retry(0, new Error("500 Internal Server Error"))).toBe(true);
    expect(retry(3, new Error("500 Internal Server Error"))).toBe(false);
    // A list page that blows its deadline surfaces as a gateway-timeout
    // ApiError (not a TimeoutError), so it retries like any other transient
    // failure.
    expect(retry(0, new ApiError("Session list request timed out after 10s", 504, null))).toBe(
      true,
    );
    expect(retry(3, new ApiError("Session list request timed out after 10s", 504, null))).toBe(
      false,
    );
    // Throttling retries; a client error the same request repeats does not.
    expect(retry(0, new ApiError("slow down", 429, null))).toBe(true);
    expect(retry(0, new ApiError("unavailable", 503, null))).toBe(true);
    expect(retry(0, new ApiError("not found", 404, null))).toBe(false);
    expect(retry(0, new ApiError("forbidden", 403, null))).toBe(false);
  });
});

describe("useConversations stale cursor", () => {
  function page(body: unknown) {
    return mockResponse(body);
  }

  it("restarts the walk from page 1 when a page cursor goes stale", async () => {
    // Page 1, then a session deleted mid-scroll kills the page-2 cursor. The
    // sidebar must reload from the top, not render the raw 400.
    fetchMock
      .mockResolvedValueOnce(
        page({ data: [{ id: "a" }], first_id: "a", last_id: "a", has_more: true }),
      )
      .mockResolvedValueOnce(
        mockResponse(
          { error: { code: "stale_cursor", message: "cursor 'a' no longer exists" } },
          { ok: false, status: 400 },
        ),
      )
      .mockResolvedValue(
        page({ data: [{ id: "b" }], first_id: "b", last_id: "b", has_more: false }),
      );
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);

    const { result } = renderHook(() => useConversations("", false), { wrapper });
    await waitFor(() => expect(result.current.data?.pages.length).toBe(1));
    await act(async () => {
      await result.current.fetchNextPage();
    });

    // The reset drops the stale page set and re-walks from no cursor.
    await waitFor(() => expect(result.current.error).toBeNull());
    await waitFor(() => expect(result.current.data?.pages.length).toBe(1));
    const lastUrl = fetchMock.mock.calls.at(-1)![0] as string;
    expect(lastUrl).not.toContain("after=");
  });

  it("does not retry a stale cursor in place", () => {
    fetchMock.mockResolvedValue(
      mockResponse({ data: [], first_id: null, last_id: null, has_more: false }),
    );
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    renderHook(() => useConversations("", false), { wrapper });

    const query = queryClient.getQueryCache().find({ queryKey: ["conversations", "", false] });
    const retry = (query?.options as { retry?: unknown } | undefined)?.retry as (
      failureCount: number,
      error: unknown,
    ) => boolean;
    // Reissuing the same dead cursor fails identically, so the restart owns
    // the recovery instead.
    expect(retry(0, new ApiError("gone", 400, "stale_cursor"))).toBe(false);
    // Any other 4xx repeats on the same request too, so it isn't retried either.
    expect(retry(0, new ApiError("bad", 400, "invalid_input"))).toBe(false);
  });
});

describe("session-list retry policy", () => {
  it("allows exactly three retries of a retryable failure", () => {
    const failure = new ApiError("unavailable", 503, null);
    expect([0, 1, 2, 3].map((count) => retryListFetch(count, failure))).toEqual([
      true,
      true,
      true,
      false,
    ]);
  });

  it("is shared by every session-list query", () => {
    fetchMock.mockResolvedValue(
      mockResponse({ data: [], first_id: null, last_id: null, has_more: false }),
    );
    const queryClient = new QueryClient();
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    renderHook(
      () => {
        useConversations("", false);
        useSessionSearch("linear", "all", { limit: 8 });
        useProjectSessions("Sprint 42", true);
        useScopeCache("mine", false);
        usePinnedConversations();
      },
      { wrapper },
    );
    const retries = queryClient
      .getQueryCache()
      .getAll()
      .map((query) => (query.options as { retry?: unknown }).retry);
    expect(retries).toHaveLength(5);
    for (const retry of retries) expect(retry).toBe(retryListFetch);
  });
});

describe("superseded list fetches", () => {
  // A reconcile round cancels the previous one. Unless each list fetch carries
  // the query's abort signal, the old request (and an infinite query's walk
  // through its remaining pages) keeps running and rounds pile up.
  function pendingFetchSignals(): AbortSignal[] {
    const signals: AbortSignal[] = [];
    fetchMock.mockImplementation((_url: string, init?: RequestInit) => {
      if (init?.signal) signals.push(init.signal);
      return new Promise(() => {});
    });
    return signals;
  }

  function wrapperFor(queryClient: QueryClient) {
    return ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
  }

  it("aborts a cancelled session-list fetch", async () => {
    const signals = pendingFetchSignals();
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    renderHook(() => useConversations("", false), { wrapper: wrapperFor(queryClient) });
    await waitFor(() => expect(signals).toHaveLength(1));

    await act(() => queryClient.cancelQueries({ queryKey: ["conversations"] }));

    expect(signals[0].aborted).toBe(true);
  });

  it("aborts a cancelled project-folder fetch", async () => {
    const signals = pendingFetchSignals();
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    renderHook(() => useProjectSessions("Sprint 42", true), {
      wrapper: wrapperFor(queryClient),
    });
    await waitFor(() => expect(signals).toHaveLength(1));

    await act(() => queryClient.cancelQueries({ queryKey: ["project-sessions"] }));

    expect(signals[0].aborted).toBe(true);
  });

  it("stops the archived-project-names walk when its query is cancelled mid-walk", async () => {
    // Page 1 answers with more to come; page 2 hangs until cancelled.
    fetchMock
      .mockResolvedValueOnce(
        mockResponse({ data: [], first_id: null, last_id: "c1", has_more: true }),
      )
      .mockImplementation(
        (_url: string, init?: RequestInit) =>
          new Promise((_resolve, reject) => {
            init?.signal?.addEventListener("abort", () =>
              reject(new DOMException("aborted", "AbortError")),
            );
          }),
      );
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    renderHook(() => useArchivedProjectNames(), { wrapper: wrapperFor(queryClient) });
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));

    await act(() => queryClient.cancelQueries({ queryKey: ["archived-project-names"] }));

    expect((fetchMock.mock.calls[1][1] as RequestInit).signal?.aborted).toBe(true);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("stops the archived-project-names walk when aborted", async () => {
    // Behaves like fetch: rejects once its signal aborts.
    fetchMock.mockImplementation(
      (_url: string, init?: RequestInit) =>
        new Promise((_resolve, reject) => {
          init?.signal?.addEventListener("abort", () =>
            reject(new DOMException("aborted", "AbortError")),
          );
        }),
    );
    const controller = new AbortController();
    const walk = fetchAllArchivedProjectNames(controller.signal);
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));

    controller.abort();

    await expect(walk).rejects.toMatchObject({ name: "AbortError" });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});

describe("fetchAllArchivedProjectNames", () => {
  it("pages through all archived sessions and returns distinct sorted project names", async () => {
    fetchMock
      .mockResolvedValueOnce(
        mockResponse({
          data: [
            { id: "a", archived: true, project_id: "p_beta", labels: {} },
            // Defensively ignore active rows if a server ignores the visibility filter.
            { id: "b", archived: false, project_id: "Zeta", labels: {} },
            // Archived but unfiled — no membership to collect.
            { id: "c", archived: true, labels: {} },
          ],
          first_id: "a",
          last_id: "c",
          has_more: true,
        }),
      )
      .mockResolvedValueOnce(
        mockResponse({
          data: [
            { id: "d", archived: true, owner: "bob", project_id: "p_alpha", labels: {} },
            // Duplicate project across pages collapses to one entry.
            { id: "e", archived: true, project_id: "p_beta", labels: {} },
          ],
          first_id: "d",
          last_id: "e",
          has_more: false,
        }),
      );

    fetchMock.mockResolvedValueOnce(
      mockResponse({
        data: [
          { id: "p_alpha", name: "Alpha" },
          { id: "p_beta", name: "Beta" },
        ],
      }),
    );
    const names = await fetchAllArchivedProjectNames();

    // Distinct + sorted; active and unfiled rows contribute nothing.
    expect(names).toEqual(["Alpha", "Beta"]);
    // Page 1: archived, large page size, no project filter, no cursor.
    const url1 = fetchMock.mock.calls[0][0] as string;
    expect(url1).toContain("include_archived=true");
    expect(url1).toContain("limit=100");
    expect(url1).not.toContain("project=");
    expect(url1).not.toContain("after=");
    // Page 2 follows the previous page's last_id cursor.
    expect(fetchMock.mock.calls[1][0]).toContain("after=c");
    expect(
      fetchMock.mock.calls
        .slice(0, 2)
        .map(([url]) => new URL(String(url), "http://localhost").searchParams.get("visibility")),
    ).toEqual(["archived", "archived"]);
  });

  it("stops after one request when the first page has no more", async () => {
    fetchMock.mockResolvedValueOnce(
      mockResponse({ data: [], first_id: null, last_id: null, has_more: false }),
    );

    const names = await fetchAllArchivedProjectNames();

    expect(names).toEqual([]);
    // No first-class memberships collected → no projects list call either.
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("resolves archived project ids and ignores deleted projects", async () => {
    fetchMock
      .mockResolvedValueOnce(
        mockResponse({
          data: [
            { id: "a", archived: true, labels: {}, project_id: "p_alpha" },
            { id: "b", archived: true, project_id: "p_beta", labels: {} },
            // Active first-class member — not filterable on the Archived page.
            { id: "c", archived: false, labels: {}, project_id: "p_other" },
            // Archived member of a since-deleted project — dropped silently.
            { id: "d", archived: true, labels: {}, project_id: "p_deleted" },
          ],
          first_id: "a",
          last_id: "d",
          has_more: false,
        }),
      )
      .mockResolvedValueOnce(
        mockResponse({
          data: [
            { id: "p_alpha", name: "Alpha" },
            { id: "p_other", name: "Other" },
            { id: "p_beta", name: "Beta" },
          ],
        }),
      );

    const names = await fetchAllArchivedProjectNames();

    expect(names).toEqual(["Alpha", "Beta"]);
    // The id→name resolution is one projects list call after the scan.
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(fetchMock.mock.calls[1][0]).toBe("/v1/projects");
  });
});

describe("useRenameProject", () => {
  function renderRenameHook() {
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    return {
      queryClient,
      ...renderHook(() => useRenameProject(), { wrapper }),
    };
  }

  it("returns the existing id for a first-class rename", async () => {
    fetchMock.mockResolvedValueOnce(mockResponse({ id: "proj_1", name: "Renamed" })); // PATCH rename

    const { result, queryClient } = renderRenameHook();
    queryClient.setQueryData(
      ["projects"],
      [
        { id: "proj_1", name: "old", icon: "💸", muted: true },
        { id: "proj_2", name: "Other" },
      ],
    );
    const id = await result.current.mutateAsync({
      id: "proj_1",
      oldName: "old",
      newName: "Renamed",
    });

    expect(id).toBe("proj_1");
    expect(queryClient.getQueryData(["projects"])).toEqual([
      { id: "proj_1", name: "Renamed", icon: "💸", muted: true },
      { id: "proj_2", name: "Other" },
    ]);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0][0]).toBe("/v1/projects/proj_1");
  });
});

describe("deleteConversation", () => {
  it("DELETEs /v1/sessions/{id}", async () => {
    fetchMock.mockResolvedValueOnce(mockResponse({ deleted: true }));

    await deleteConversation("conv_abc");

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/sessions/conv_abc");
    expect(init.method).toBe("DELETE");
  });

  it("appends ?delete_branch=true when deleteBranch is set", async () => {
    fetchMock.mockResolvedValueOnce(mockResponse({ deleted: true }));

    await deleteConversation("conv_abc", true);

    // The opt-in branch-cleanup flag must reach the server as a query
    // param; without it the worktree/branch would never be removed.
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/sessions/conv_abc?delete_branch=true");
    expect(init.method).toBe("DELETE");
  });

  it("omits the query param when deleteBranch is false (default)", async () => {
    fetchMock.mockResolvedValueOnce(mockResponse({ deleted: true }));

    await deleteConversation("conv_abc");

    // Default delete must NOT carry the flag, so a plain delete never
    // triggers irreversible branch cleanup.
    expect(fetchMock.mock.calls[0][0]).toBe("/v1/sessions/conv_abc");
  });

  it("throws on non-2xx", async () => {
    fetchMock.mockResolvedValueOnce(mockResponse({}, { ok: false, status: 404 }));
    await expect(deleteConversation("missing")).rejects.toThrow(/404/);
  });

  it("surfaces the server error message instead of a bare 404 status line", async () => {
    fetchMock.mockResolvedValueOnce(
      mockResponse(
        {
          error: {
            code: "conflict",
            message:
              "Cannot delete worktree — runner offline. Delete session only (delete_branch=false) or wait for the runner to reconnect.",
          },
        },
        { ok: false, status: 409 },
      ),
    );
    await expect(deleteConversation("conv_abc", true)).rejects.toThrow(/runner offline/);
  });
});

describe("useStopAndDeleteConversation stops the running session first", () => {
  function renderDeleteHook() {
    const queryClient = new QueryClient({
      defaultOptions: { mutations: { retry: false } },
    });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    return renderHook(() => useStopAndDeleteConversation(), { wrapper });
  }

  it("POSTs stop_session, THEN DELETEs the session", async () => {
    // Call 1: stop_session → {queued:false}. Call 2: DELETE → {deleted:true}.
    fetchMock.mockResolvedValueOnce(mockResponse({ queued: false }));
    fetchMock.mockResolvedValueOnce(mockResponse({ deleted: true }));

    const { result } = renderDeleteHook();
    result.current.mutate({ id: "conv_x" });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    // Exactly two requests, in order: stop first, delete second. If the
    // stop call is missing, the running agent (claude-native tmux pane /
    // host-spawned runner) keeps executing orphaned after the delete —
    // the bug this hook closes.
    expect(fetchMock).toHaveBeenCalledTimes(2);

    const [stopUrl, stopInit] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(stopUrl).toBe("/v1/sessions/conv_x/events");
    expect(stopInit.method).toBe("POST");
    expect(JSON.parse(stopInit.body as string)).toEqual({ type: "stop_session", data: {} });

    const [delUrl, delInit] = fetchMock.mock.calls[1] as [string, RequestInit];
    expect(delUrl).toBe("/v1/sessions/conv_x");
    expect(delInit.method).toBe("DELETE");
  });

  it("still DELETEs when the stop fails (best-effort)", async () => {
    // Stop returns a non-2xx (offline/wedged runner). The delete must
    // still go out and the mutation must succeed.
    fetchMock.mockResolvedValueOnce(mockResponse({}, { ok: false, status: 503 }));
    fetchMock.mockResolvedValueOnce(mockResponse({ deleted: true }));

    const { result } = renderDeleteHook();
    result.current.mutate({ id: "conv_x", deleteBranch: true });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    // Two calls means the mutation attempted stop and still issued DELETE
    // after the stop failed; one would skip either step, while three or more
    // would duplicate network work.
    expect(fetchMock).toHaveBeenCalledTimes(2);
    // A swallowed stop failure must not abort the delete: the row has to
    // disappear from the UI regardless. The deleteBranch flag still rides
    // through to the DELETE query string.
    const [delUrl, delInit] = fetchMock.mock.calls[1] as [string, RequestInit];
    expect(delUrl).toBe("/v1/sessions/conv_x?delete_branch=true");
    expect(delInit.method).toBe("DELETE");
  });
});

// Shared cache-seeding helpers for the delete-eviction and rename-patching
// suites below. The default title is what the rename tests overwrite; the
// delete tests never read it.

/** Minimal sidebar row for seeding list caches. */
function conversation(overrides: Partial<Conversation> & { id: string }): Conversation {
  return {
    object: "conversation",
    title: "Old name",
    created_at: 0,
    updated_at: 100,
    labels: {},
    permission_level: null,
    ...overrides,
  };
}

/** Single-page infinite-query cache value holding the given rows. */
function infinitePage(rows: Conversation[]): ConversationsInfiniteData {
  return {
    pages: [
      {
        data: rows,
        first_id: rows[0]?.id ?? null,
        last_id: rows[rows.length - 1]?.id ?? null,
        has_more: false,
      },
    ],
    pageParams: [undefined],
  };
}

describe("useStopAndDeleteConversation cache eviction", () => {
  /**
   * Seed the caches a delete touches and render the hook.
   *
   * @param deleteResult - What the DELETE resolves to. Pass a pending
   *   promise to hold the mutation in flight, or a non-ok response to
   *   exercise the rollback.
   */
  function seedAndDelete(
    deleteResult: Response | Promise<Response> = mockResponse({ deleted: true }),
  ) {
    // Call 1: stop_session → {queued:false}. Call 2: the DELETE.
    fetchMock.mockResolvedValueOnce(mockResponse({ queued: false }));
    fetchMock.mockImplementationOnce(() => Promise.resolve(deleteResult));
    const queryClient = new QueryClient({
      defaultOptions: { mutations: { retry: false } },
    });
    // Two list variants (default sidebar + archived view), a project folder's
    // own paginated list, plus the two long-lived per-session caches that can
    // resurrect a deleted row.
    queryClient.setQueryData(
      ["conversations", "", false],
      infinitePage([conversation({ id: "conv_x" }), conversation({ id: "conv_other" })]),
    );
    queryClient.setQueryData(
      ["conversations", "", true],
      infinitePage([conversation({ id: "conv_x" })]),
    );
    queryClient.setQueryData(
      ["project-sessions", "Sprint 42", "updated_at", false],
      infinitePage([conversation({ id: "conv_x" }), conversation({ id: "conv_sibling" })]),
    );
    queryClient.setQueryData(["conversation-backfill", "conv_x"], conversation({ id: "conv_x" }));
    queryClient.setQueryData(["session", "conv_x"], {
      id: "conv_x",
      agentId: "ag_1",
      agentName: null,
      status: "idle",
      createdAt: 0,
      title: "A session",
      items: [],
      permissionLevel: null,
      parentSessionId: null,
      subAgentName: null,
      kind: "default",
    } satisfies Session);
    // The deleted session is also pinned. The Pinned section reads a sibling
    // cache the ["conversations"] sweep skips, so delete must drop it here too.
    queryClient.setQueryData<PinnedConversationsResult>(PINNED_CONVERSATIONS_KEY, {
      conversations: [conversation({ id: "conv_x" }), conversation({ id: "conv_pinned_other" })],
      filterHonored: true,
    });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const rendered = renderHook(() => useStopAndDeleteConversation(), { wrapper });
    return { queryClient, rendered };
  }

  it("removes the deleted row from every cached list variant in place", async () => {
    const { queryClient, rendered } = seedAndDelete();

    rendered.result.current.mutate({ id: "conv_x" });
    await waitFor(() => expect(rendered.result.current.isSuccess).toBe(true));

    for (const includeArchived of [false, true]) {
      const data = queryClient.getQueryData<ConversationsInfiniteData>([
        "conversations",
        "",
        includeArchived,
      ]);
      // The deleted row must be gone from the cached pages themselves —
      // this splice is what makes the sidebar row disappear, since the
      // hook deliberately never refetches the list (see below).
      expect(data!.pages[0].data.find((c) => c.id === "conv_x")).toBeUndefined();
    }
    // Unrelated rows must survive the splice untouched.
    const base = queryClient.getQueryData<ConversationsInfiniteData>(["conversations", "", false]);
    expect(base!.pages[0].data.map((c) => c.id)).toEqual(["conv_other"]);

    // The project folder's own list is patched too, so a filed session
    // disappears from its folder without a refresh — its sibling stays.
    const folder = queryClient.getQueryData<ConversationsInfiniteData>([
      "project-sessions",
      "Sprint 42",
      "updated_at",
      false,
    ]);
    expect(folder!.pages[0].data.map((c) => c.id)).toEqual(["conv_sibling"]);
  });

  it("drops the backfill and session snapshot caches", async () => {
    const { queryClient, rendered } = seedAndDelete();

    rendered.result.current.mutate({ id: "conv_x" });
    await waitFor(() => expect(rendered.result.current.isSuccess).toBe(true));

    // The pinned-row backfill query remounts the moment the id leaves
    // the paginated pages; a still-fresh (staleTime 60s) cached entry
    // here would re-add the deleted session to the Pinned section until
    // a full page reload — the bug this eviction fixes.
    expect(queryClient.getQueryData(["conversation-backfill", "conv_x"])).toBeUndefined();
    // The open-chat snapshot must go too so a later visit to /c/{id}
    // can't render the deleted session from cache.
    expect(queryClient.getQueryData(["session", "conv_x"])).toBeUndefined();
  });

  it("drops a deleted pinned session from the sibling pinned cache", async () => {
    const { queryClient, rendered } = seedAndDelete();

    rendered.result.current.mutate({ id: "conv_x" });
    await waitFor(() => expect(rendered.result.current.isSuccess).toBe(true));

    // The Pinned section renders from PINNED_CONVERSATIONS_KEY, a sibling of
    // ["conversations"] that the delete sweep deliberately skips — so without
    // an explicit patch the deleted row lingers in Pinned until a reload.
    const pinned = queryClient.getQueryData<PinnedConversationsResult>(PINNED_CONVERSATIONS_KEY);
    expect(pinned!.conversations.map((c) => c.id)).toEqual(["conv_pinned_other"]);
    // The patch preserves the query's filterHonored flag.
    expect(pinned!.filterHonored).toBe(true);
  });

  it("drops the row before the DELETE resolves (optimistic)", async () => {
    // Hold the DELETE open so the assertions land while it's still in
    // flight. This is the whole point of the optimistic path: the sidebar
    // repaints now, not after seconds of server-side teardown (stop,
    // runner resources, worktree, managed sandbox).
    let settleDelete = (_res: Response) => {};
    const pendingDelete = new Promise<Response>((resolve) => {
      settleDelete = resolve;
    });
    const { queryClient, rendered } = seedAndDelete(pendingDelete);

    rendered.result.current.mutate({ id: "conv_x" });
    await waitFor(() => {
      const data = queryClient.getQueryData<ConversationsInfiniteData>([
        "conversations",
        "",
        false,
      ]);
      expect(data!.pages[0].data.map((c) => c.id)).toEqual(["conv_other"]);
    });
    // Still un-settled: the row left the list on the strength of the
    // request alone.
    expect(rendered.result.current.isPending).toBe(true);

    settleDelete(mockResponse({ deleted: true }));
    await waitFor(() => expect(rendered.result.current.isSuccess).toBe(true));
  });

  it("keeps the row out of a list refetch that lands mid-delete", async () => {
    let settleDelete = (_res: Response) => {};
    const pendingDelete = new Promise<Response>((resolve) => {
      settleDelete = resolve;
    });
    const { queryClient, rendered } = seedAndDelete(pendingDelete);

    rendered.result.current.mutate({ id: "conv_x" });
    await waitFor(() => expect(rendered.result.current.isPending).toBe(true));

    // The server still lists the session — the DELETE hasn't landed, and
    // the search-indexed deployment lags further still. Any list fetch in
    // this window (the reconcile poll, a WS-triggered refetch, a search)
    // must not repaint the row the user just deleted.
    fetchMock.mockResolvedValueOnce(
      mockResponse({
        object: "list",
        data: [
          { id: "conv_x", object: "conversation", title: "Doomed", created_at: 0, updated_at: 5 },
          { id: "conv_other", object: "conversation", title: "Kept", created_at: 0, updated_at: 4 },
        ],
        first_id: "conv_x",
        last_id: "conv_other",
        has_more: false,
      }),
    );
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    // An unseeded query variant, so this really hits the network rather
    // than reading the already-spliced cache.
    const list = renderHook(() => useConversations("doomed"), { wrapper });
    await waitFor(() => expect(list.result.current.data).toBeDefined());
    expect(fetchMock.mock.calls.at(-1)![0]).toContain("search_query=doomed");
    expect(list.result.current.data!.pages[0].data.map((c) => c.id)).toEqual(["conv_other"]);

    settleDelete(mockResponse({ deleted: true }));
    await waitFor(() => expect(rendered.result.current.isSuccess).toBe(true));
  });

  it("puts the row back when the delete fails", async () => {
    const { queryClient, rendered } = seedAndDelete(mockResponse({}, { ok: false, status: 500 }));
    // The restored row carries no failure state of its own (it unmounted
    // when it was spliced out), so the toast is the only signal the user
    // gets that the delete didn't land.
    const toasts: string[] = [];
    window.addEventListener("omnigent:toast", (e) => {
      toasts.push(String((e as CustomEvent<{ content: unknown }>).detail.content));
    });

    rendered.result.current.mutate({ id: "conv_x" });
    await waitFor(() => expect(rendered.result.current.isError).toBe(true));

    // Named, so a user who deleted several sessions knows which came back.
    expect(toasts).toEqual(["Couldn't delete Old name — it's back in the sidebar."]);

    // The session still exists, so every list it was optimistically
    // removed from must show it again — including the project folder and
    // the sibling Pinned cache.
    const base = queryClient.getQueryData<ConversationsInfiniteData>(["conversations", "", false]);
    expect(base!.pages[0].data.map((c) => c.id)).toEqual(["conv_x", "conv_other"]);
    const folder = queryClient.getQueryData<ConversationsInfiniteData>([
      "project-sessions",
      "Sprint 42",
      "updated_at",
      false,
    ]);
    expect(folder!.pages[0].data.map((c) => c.id)).toEqual(["conv_x", "conv_sibling"]);
    const pinned = queryClient.getQueryData<PinnedConversationsResult>(PINNED_CONVERSATIONS_KEY);
    expect(pinned!.conversations.map((c) => c.id)).toEqual(["conv_x", "conv_pinned_other"]);
    // The per-session caches survive a failed delete — the session is still
    // there to open.
    expect(queryClient.getQueryData(["session", "conv_x"])).toBeDefined();
  });

  it("puts the runner-offline worktree message on the restore toast, not a 404", async () => {
    const { rendered } = seedAndDelete(
      mockResponse(
        {
          error: {
            code: "conflict",
            message:
              "Cannot delete worktree — runner offline. Delete session only (delete_branch=false) or wait for the runner to reconnect.",
          },
        },
        { ok: false, status: 409 },
      ),
    );
    const toasts: string[] = [];
    window.addEventListener("omnigent:toast", (e) => {
      toasts.push(String((e as CustomEvent<{ content: unknown }>).detail.content));
    });

    rendered.result.current.mutate({ id: "conv_x", deleteBranch: true });
    await waitFor(() => expect(rendered.result.current.isError).toBe(true));

    expect(toasts).toHaveLength(1);
    expect(toasts[0]).toContain("Couldn't delete Old name — it's back in the sidebar.");
    expect(toasts[0]).toContain("runner offline");
    expect(toasts[0]).toContain("delete_branch=false");
    expect(toasts[0]).not.toMatch(/\b404\b/);
  });

  it("does not refetch the conversations list, but does refresh the project list", async () => {
    const { queryClient, rendered } = seedAndDelete();
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");

    rendered.result.current.mutate({ id: "conv_x" });
    await waitFor(() => expect(rendered.result.current.isSuccess).toBe(true));

    // An immediate conversations refetch races the server's async search-index
    // reindex of the delete and can resurrect the just-deleted row (the bug
    // this hook shape fixes) — so the list is patched in place, never
    // invalidated.
    expect(invalidateSpy).not.toHaveBeenCalledWith({ queryKey: ["conversations"] });
    // The project list IS refreshed (DB-direct, no reindex race) so a project
    // emptied by the delete drops its now-empty folder without a reload.
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["projects"] });
  });
});

describe("recently-created keep-alive", () => {
  const listResponse = (ids: string[]) =>
    mockResponse({
      object: "list",
      data: ids.map((id) => ({
        id,
        object: "conversation",
        title: id,
        created_at: 0,
        updated_at: 1,
      })),
      first_id: ids[0] ?? null,
      last_id: ids.at(-1) ?? null,
      has_more: false,
    });

  it("keeps a just-created session in the first-page fetch until the index catches up", async () => {
    // The session was just created and eagerly inserted, but the search-indexed
    // list fetch lags and comes back without it.
    markRecentlyCreated({
      id: "conv_new",
      object: "conversation",
      title: "New",
      created_at: 0,
      updated_at: 9,
      labels: {},
      permission_level: null,
    });
    fetchMock.mockResolvedValueOnce(listResponse(["conv_old"]));

    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => useConversations("", true, {}), { wrapper });

    // The lagging fetch omits conv_new, but the keep-alive prepends it so the
    // row doesn't flash out of the sidebar.
    await waitFor(() => expect(result.current.data).toBeDefined());
    expect(result.current.data!.pages[0].data.map((c) => c.id)).toEqual(["conv_new", "conv_old"]);
  });

  it.each([
    ["mine", ["mine_new", "conv_old"]],
    ["shared", ["conv_old"]],
  ] as const)(
    "keeps the viewer's own rows alive in My sessions and none in Shared (%s)",
    async (visibility, expected) => {
      const viewer = vi.spyOn(identity, "getCurrentUserId").mockReturnValue("me");
      onTestFinished(() => viewer.mockRestore());
      for (const [id, owner] of [
        ["mine_new", undefined],
        ["shared_new", "alice"],
      ] as const) {
        markRecentlyCreated({
          id,
          object: "conversation",
          title: null,
          created_at: 0,
          updated_at: 9,
          labels: {},
          permission_level: null,
          ...(owner ? { owner } : {}),
        });
      }
      fetchMock.mockResolvedValueOnce(listResponse(["conv_old"]));

      const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      const wrapper = ({ children }: { children: ReactNode }) =>
        createElement(QueryClientProvider, { client: queryClient }, children);
      const { result } = renderHook(() => useConversations("", false, {}, undefined, visibility), {
        wrapper,
      });

      await waitFor(() => expect(result.current.data).toBeDefined());
      expect(result.current.data!.pages[0].data.map((c) => c.id)).toEqual(expected);
    },
  );

  it("keeps an owner-permission row in My sessions while the viewer is unresolved", async () => {
    // A transient /v1/me failure leaves the viewer unknown; the row's owner
    // permission still marks it as the viewer's own.
    const viewer = vi.spyOn(identity, "getCurrentUserId").mockReturnValue(null);
    onTestFinished(() => viewer.mockRestore());
    markRecentlyCreated({
      id: "conv_new",
      object: "conversation",
      title: null,
      created_at: 0,
      updated_at: 9,
      labels: {},
      owner: "alice",
      permission_level: 4,
    });
    fetchMock.mockResolvedValueOnce(listResponse(["conv_old"]));

    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => useConversations("", false, {}, undefined, "mine"), {
      wrapper,
    });

    await waitFor(() => expect(result.current.data).toBeDefined());
    expect(result.current.data!.pages[0].data.map((c) => c.id)).toEqual(["conv_new", "conv_old"]);
  });

  it("stops keeping a session alive once the viewer leaves it", async () => {
    // The session stays readable by link, so no removed frame follows the leave.
    markRecentlyCreated({
      id: "conv_left",
      object: "conversation",
      title: null,
      created_at: 0,
      updated_at: 9,
      labels: {},
      owner: "alice",
      permission_level: 2,
    });
    fetchMock.mockResolvedValueOnce(mockResponse({}));
    fetchMock.mockResolvedValueOnce(listResponse(["conv_old"]));

    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const leave = renderHook(() => useLeaveSession(), { wrapper });
    await act(() => leave.result.current.mutateAsync({ id: "conv_left", viewerId: "bob" }));
    const { result } = renderHook(() => useConversations("", false, {}), { wrapper });

    await waitFor(() => expect(result.current.data).toBeDefined());
    expect(result.current.data!.pages[0].data.map((c) => c.id)).toEqual(["conv_old"]);
  });

  it("drops the keep-alive (no duplicate) once the fetch returns the row", async () => {
    markRecentlyCreated({
      id: "conv_new",
      object: "conversation",
      title: "New",
      created_at: 0,
      updated_at: 9,
      labels: {},
      permission_level: null,
    });
    // The index has caught up: the fetch now includes conv_new itself.
    fetchMock.mockResolvedValueOnce(listResponse(["conv_new", "conv_old"]));

    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => useConversations("", true, {}), { wrapper });

    await waitFor(() => expect(result.current.data).toBeDefined());
    // No duplicate: the row appears once, from the server response.
    expect(result.current.data!.pages[0].data.map((c) => c.id)).toEqual(["conv_new", "conv_old"]);
  });

  it("injects the fresh cache row, not the stale snapshot (no title revert)", async () => {
    // Registered at create time with no title yet…
    markRecentlyCreated({
      id: "conv_new",
      object: "conversation",
      title: null,
      created_at: 0,
      updated_at: 9,
      labels: {},
      permission_level: null,
    });
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    // …but a WS frame has since titled it in another cached list variant.
    queryClient.setQueryData(["conversations", "", false], {
      pages: [
        {
          data: [
            {
              id: "conv_new",
              object: "conversation",
              title: "Auto Title",
              created_at: 0,
              updated_at: 9,
              labels: {},
              permission_level: null,
            },
          ],
          first_id: "conv_new",
          last_id: "conv_new",
          has_more: false,
        },
      ],
      pageParams: [undefined],
    });
    // The lagging fetch (this variant) still omits conv_new.
    fetchMock.mockResolvedValueOnce(listResponse(["conv_old"]));

    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => useConversations("", true, {}), { wrapper });

    await waitFor(() => expect(result.current.data).toBeDefined());
    const injected = result.current.data!.pages[0].data.find((c) => c.id === "conv_new");
    // The WS-confirmed title wins over the frozen snapshot's null title.
    expect(injected?.title).toBe("Auto Title");
  });

  it("does not disarm the keep-alive when a sibling fetch already lists the row", async () => {
    markRecentlyCreated({
      id: "conv_new",
      object: "conversation",
      title: "New",
      created_at: 0,
      updated_at: 9,
      labels: {},
      permission_level: null,
    });
    // First list catches up (row present) — must NOT drop the global entry.
    fetchMock.mockResolvedValueOnce(listResponse(["conv_new", "conv_old"]));
    const qc1 = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { result: r1 } = renderHook(() => useConversations("", true, {}), {
      wrapper: ({ children }) => createElement(QueryClientProvider, { client: qc1 }, children),
    });
    await waitFor(() => expect(r1.current.data).toBeDefined());

    // A second (still-lagging) list must still get the row from the keep-alive.
    fetchMock.mockResolvedValueOnce(listResponse(["conv_old"]));
    const qc2 = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { result: r2 } = renderHook(() => useConversations("", true, {}), {
      wrapper: ({ children }) => createElement(QueryClientProvider, { client: qc2 }, children),
    });
    await waitFor(() => expect(r2.current.data).toBeDefined());
    expect(r2.current.data!.pages[0].data.map((c) => c.id)).toEqual(["conv_new", "conv_old"]);
  });

  it("does not inject a sub-agent session after an undo re-arms it", async () => {
    // Undo arms the keep-alive with every row it restores, a sub-agent session
    // included; the list fetch must still leave it out of the sidebar.
    const parent = conversation({ id: "conv_parent", archived: true, updated_at: 9 });
    const child = conversation({
      id: "conv_child",
      archived: true,
      updated_at: 9,
      parent_session_id: "conv_parent",
    });
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      if (init?.method !== "PATCH") return Promise.resolve(listResponse(["conv_old"]));
      const id = String(input).split("/").at(-1);
      return Promise.resolve(
        mockResponse({ ...(id === "conv_child" ? child : parent), archived: false }),
      );
    });
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    await act(() => undoArchiveConversations(queryClient, [parent, child]));
    expect(recentlyCreatedSessions.has("conv_child")).toBe(true);

    const page = await fetchConversationsPage({
      searchQuery: "",
      includeArchived: false,
      queryClient,
    });
    expect(page.data.map((c) => c.id)).toEqual(["conv_parent", "conv_old"]);
    queryClient.clear();
  });
});

describe("recently-created keep-alive (project folders)", () => {
  const listResponse = (ids: string[]) =>
    mockResponse({
      object: "list",
      data: ids.map((id) => ({
        id,
        object: "conversation",
        title: id,
        created_at: 0,
        updated_at: 1,
        project_id: "p_sprint",
      })),
      first_id: ids[0] ?? null,
      last_id: ids.at(-1) ?? null,
      has_more: false,
    });

  // A session just created in (or forked into) the "Sprint 42" folder.
  const created = (overrides: Partial<Conversation> = {}): Conversation => ({
    id: "conv_new",
    object: "conversation",
    title: "New",
    created_at: 0,
    updated_at: 9,
    labels: {},
    permission_level: null,
    project_id: "p_sprint",
    ...overrides,
  });

  // A client whose cached projects list resolves the folders' ids.
  const clientWithProjects = (
    projects = [
      { id: "p_sprint", name: "Sprint 42" },
      { id: "p_other", name: "Other" },
    ],
  ) => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    queryClient.setQueryData(["projects"], projects);
    return queryClient;
  };

  // The ids on the first page of a folder's own list once it has fetched.
  const folderIds = async (
    project: string,
    queryClient: QueryClient,
    sortBy: SessionSortBy = "updated_at",
  ) => {
    const { result } = renderHook(() => useProjectSessions(project, true, sortBy), {
      wrapper: ({ children }: { children: ReactNode }) =>
        createElement(QueryClientProvider, { client: queryClient }, children),
    });
    await waitFor(() => expect(result.current.data).toBeDefined());
    return result.current.data!.pages[0].data.map((c) => c.id);
  };

  it("keeps a just-created member in the folder's fetch until that fetch catches up", async () => {
    markRecentlyCreated(created());
    // The folder's own ?project= fetch lags and comes back without it.
    fetchMock.mockResolvedValueOnce(listResponse(["conv_old"]));

    expect(await folderIds("Sprint 42", clientWithProjects())).toEqual(["conv_new", "conv_old"]);
  });

  it("injects nothing while the folder's project id is not cached", async () => {
    markRecentlyCreated(created());
    fetchMock.mockResolvedValueOnce(listResponse(["conv_old"]));

    expect(await folderIds("Sprint 42", clientWithProjects([]))).toEqual(["conv_old"]);
  });

  it("does not inject a session filed under a different folder", async () => {
    markRecentlyCreated(created({ project_id: "p_other" }));
    fetchMock.mockResolvedValueOnce(listResponse(["conv_old"]));

    expect(await folderIds("Sprint 42", clientWithProjects())).toEqual(["conv_old"]);
  });

  it.each([
    ["injects the viewer's own", "me", ["conv_new", "conv_old"]],
    ["does not inject another user's", "alice", ["conv_old"]],
  ])("%s session filed under the folder", async (_case, owner, expected) => {
    const viewer = vi.spyOn(identity, "getCurrentUserId").mockReturnValue("me");
    onTestFinished(() => viewer.mockRestore());
    markRecentlyCreated(created({ owner, permission_level: 2 }));
    fetchMock.mockResolvedValueOnce(listResponse(["conv_old"]));

    expect(await folderIds("Sprint 42", clientWithProjects())).toEqual(expected);
  });

  it("does not inject a sub-agent session filed under the folder", async () => {
    markRecentlyCreated(created({ parent_session_id: "conv_parent" }));
    fetchMock.mockResolvedValueOnce(listResponse(["conv_old"]));

    expect(await folderIds("Sprint 42", clientWithProjects())).toEqual(["conv_old"]);
  });

  it("doesn't duplicate a member the folder fetch already returns", async () => {
    markRecentlyCreated(created());
    fetchMock.mockResolvedValueOnce(listResponse(["conv_new", "conv_old"]));

    expect(await folderIds("Sprint 42", clientWithProjects())).toEqual(["conv_new", "conv_old"]);
  });

  it.each([
    ["between the rows it sorts between", 20, false, ["conv_30", "conv_new", "conv_10"]],
    ["last on a page nothing follows", 5, false, ["conv_30", "conv_10", "conv_new"]],
    ["nowhere when it sorts below a page more follow", 5, true, ["conv_30", "conv_10"]],
  ])("places a kept-alive member %s", async (_case, updatedAt, hasMore, expected) => {
    // A session moved into the folder keeps its age, so it goes where the folder sorts it.
    markRecentlyCreated(created({ updated_at: updatedAt }));
    const rows = [
      created({ id: "conv_30", updated_at: 30 }),
      created({ id: "conv_10", updated_at: 10 }),
    ];
    fetchMock.mockResolvedValueOnce(
      mockResponse({ data: rows, first_id: "conv_30", last_id: "conv_10", has_more: hasMore }),
    );

    expect(await folderIds("Sprint 42", clientWithProjects())).toEqual(expected);
  });

  it("places a kept-alive member by the folder's own sort order", async () => {
    markRecentlyCreated(created({ created_at: 20, updated_at: 40 }));
    const rows = [
      created({ id: "conv_30", created_at: 30, updated_at: 10 }),
      created({ id: "conv_10", created_at: 10, updated_at: 30 }),
    ];
    fetchMock.mockResolvedValueOnce(
      mockResponse({ data: rows, first_id: "conv_30", last_id: "conv_10", has_more: false }),
    );

    expect(await folderIds("Sprint 42", clientWithProjects(), "created_at")).toEqual([
      "conv_30",
      "conv_new",
      "conv_10",
    ]);
  });

  it("does not inject into the Archived view's per-project filter", async () => {
    markRecentlyCreated(created());
    fetchMock.mockResolvedValueOnce(listResponse(["conv_archived"]));

    const queryClient = clientWithProjects();
    // useConversations(search, includeArchived, options, project): the Archived
    // view's per-project filter, where a fresh live session doesn't belong.
    const { result } = renderHook(() => useConversations("", true, {}, "Sprint 42"), {
      wrapper: ({ children }: { children: ReactNode }) =>
        createElement(QueryClientProvider, { client: queryClient }, children),
    });

    await waitFor(() => expect(result.current.data).toBeDefined());
    expect(result.current.data!.pages[0].data.map((c) => c.id)).toEqual(["conv_archived"]);
  });

  describe("drops the keep-alive entry", () => {
    const updated = (id: string, archived: boolean) =>
      mockResponse({ ...created({ id, updated_at: 20 }), archived });

    const wrapperFor = (queryClient: QueryClient) =>
      function Wrapper({ children }: { children: ReactNode }) {
        return createElement(QueryClientProvider, { client: queryClient }, children);
      };

    it("when the session is archived, and keeps it when one is unarchived", async () => {
      markRecentlyCreated(created({ id: "conv_a" }));
      markRecentlyCreated(created({ id: "conv_b" }));
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        if (init?.method !== "PATCH") return Promise.resolve(listResponse([]));
        const { archived } = JSON.parse(String(init.body)) as { archived: boolean };
        return Promise.resolve(updated(String(input).split("/").at(-1)!, archived));
      });
      const queryClient = clientWithProjects();
      const { result } = renderHook(() => useArchiveConversation(), {
        wrapper: wrapperFor(queryClient),
      });

      await act(() => result.current.mutateAsync({ id: "conv_a", archived: true }));
      await act(() => result.current.mutateAsync({ id: "conv_b", archived: false }));

      expect(recentlyCreatedSessions.has("conv_a")).toBe(false);
      expect(recentlyCreatedSessions.has("conv_b")).toBe(true);
      queryClient.clear();
    });

    it("for each session a bulk archive archived", async () => {
      for (const id of ["conv_a", "conv_b", "conv_c"]) markRecentlyCreated(created({ id }));
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        if (init?.method !== "PATCH") return Promise.resolve(listResponse([]));
        return Promise.resolve(updated(String(input).split("/").at(-1)!, true));
      });
      const queryClient = clientWithProjects();
      const { result } = renderHook(() => useBulkArchiveConversations(), {
        wrapper: wrapperFor(queryClient),
      });

      await act(() => result.current.mutateAsync({ ids: ["conv_a", "conv_b"], archived: true }));

      expect(recentlyCreatedSessions.has("conv_a")).toBe(false);
      expect(recentlyCreatedSessions.has("conv_b")).toBe(false);
      // A session outside the batch keeps its entry.
      expect(recentlyCreatedSessions.has("conv_c")).toBe(true);
      queryClient.clear();
    });

    it("but keeps it for each session a bulk unarchive unarchived", async () => {
      markRecentlyCreated(created({ id: "conv_a" }));
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        if (init?.method !== "PATCH") return Promise.resolve(listResponse([]));
        return Promise.resolve(updated(String(input).split("/").at(-1)!, false));
      });
      const queryClient = clientWithProjects();
      const { result } = renderHook(() => useBulkArchiveConversations(), {
        wrapper: wrapperFor(queryClient),
      });

      await act(() => result.current.mutateAsync({ ids: ["conv_a"], archived: false }));

      expect(recentlyCreatedSessions.has("conv_a")).toBe(true);
      queryClient.clear();
    });

    type Wrapper = ReturnType<typeof wrapperFor>;
    it.each([
      [
        "an archive",
        (wrapper: Wrapper) => {
          const { result } = renderHook(() => useArchiveConversation(), { wrapper });
          return () => result.current.mutateAsync({ id: "conv_a", archived: true });
        },
      ],
      [
        "a bulk archive",
        (wrapper: Wrapper) => {
          const { result } = renderHook(() => useBulkArchiveConversations(), { wrapper });
          return () => result.current.mutateAsync({ ids: ["conv_a"], archived: true });
        },
      ],
    ])("but not the one an Undo re-armed before %s's response landed", async (_case, mount) => {
      const row = created({ id: "conv_a" });
      markRecentlyCreated(row);
      let releaseArchive: (() => void) | undefined;
      fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
        if (init?.method !== "PATCH") return Promise.resolve(listResponse([]));
        const { archived } = JSON.parse(String(init.body)) as { archived: boolean };
        const response = updated(String(input).split("/").at(-1)!, archived);
        if (!archived) return Promise.resolve(response);
        return new Promise<Response>((resolve) => {
          releaseArchive = () => resolve(response);
        });
      });
      const queryClient = clientWithProjects();
      const archive = mount(wrapperFor(queryClient));

      let archiving: Promise<unknown> | undefined;
      act(() => {
        archiving = archive();
      });
      await waitFor(() => expect(releaseArchive).toBeDefined());
      await act(() => undoArchiveConversations(queryClient, [row]));
      releaseArchive!();
      await act(async () => {
        await archiving;
      });

      // The restored session survives a folder fetch that still lags the Undo.
      expect(await folderIds("Sprint 42", queryClient)).toEqual(["conv_a"]);
      queryClient.clear();
    });

    it("nor the one an Undo re-armed before a newer archive that then failed", async () => {
      const row = created({ id: "conv_a" });
      markRecentlyCreated(row);
      const archives: ((response: Response) => void)[] = [];
      fetchMock.mockImplementation((_input: RequestInfo | URL, init?: RequestInit) => {
        if (init?.method !== "PATCH") return Promise.resolve(listResponse([]));
        const { archived } = JSON.parse(String(init.body)) as { archived: boolean };
        if (!archived) return Promise.resolve(updated("conv_a", false));
        return new Promise<Response>((resolve) => {
          archives.push(resolve);
        });
      });
      const queryClient = clientWithProjects();
      const { result } = renderHook(() => useArchiveConversation(), {
        wrapper: wrapperFor(queryClient),
      });

      let first: Promise<unknown> | undefined;
      let second: Promise<unknown> | undefined;
      act(() => {
        first = result.current.mutateAsync({ id: "conv_a", archived: true });
      });
      await waitFor(() => expect(archives).toHaveLength(1));
      await act(() => undoArchiveConversations(queryClient, [row]));
      act(() => {
        second = result.current
          .mutateAsync({ id: "conv_a", archived: true })
          .catch(() => undefined);
      });
      await waitFor(() => expect(archives).toHaveLength(2));
      // The first archive lands while the second still owns the session...
      archives[0](updated("conv_a", true));
      await act(async () => {
        await first;
      });
      // ...and the second fails, so the session stays in the list.
      archives[1](mockResponse({ detail: "boom" }, { ok: false, status: 400 }));
      await act(async () => {
        await second;
      });

      expect(await folderIds("Sprint 42", queryClient)).toEqual(["conv_a"]);
      queryClient.clear();
    });

    it("when the session is deleted", async () => {
      markRecentlyCreated(created({ id: "conv_a" }));
      // stop_session, then the DELETE.
      fetchMock.mockResolvedValueOnce(mockResponse({ queued: false }));
      fetchMock.mockResolvedValueOnce(mockResponse({ deleted: true }));
      fetchMock.mockResolvedValue(listResponse([]));
      const queryClient = clientWithProjects();
      const { result } = renderHook(() => useStopAndDeleteConversation(), {
        wrapper: wrapperFor(queryClient),
      });

      await act(() => result.current.mutateAsync({ id: "conv_a" }));

      expect(recentlyCreatedSessions.has("conv_a")).toBe(false);
      queryClient.clear();
    });
  });
});

describe("useRenameConversation cache patching", () => {
  function seedAndRename() {
    // The PATCH response carries the server-confirmed new title and
    // bumped updated_at.
    fetchMock.mockResolvedValueOnce(
      mockResponse({
        id: "conv_x",
        object: "conversation",
        title: "New name",
        created_at: 0,
        updated_at: 200,
        labels: {},
      }),
    );
    const queryClient = new QueryClient({
      defaultOptions: { mutations: { retry: false } },
    });
    // Two list variants (default sidebar + archived view) plus the two
    // long-lived per-session caches the list patch doesn't cover.
    queryClient.setQueryData(
      ["conversations", "", false],
      infinitePage([conversation({ id: "conv_x" }), conversation({ id: "conv_other" })]),
    );
    queryClient.setQueryData(
      ["conversations", "", true],
      infinitePage([conversation({ id: "conv_x" })]),
    );
    queryClient.setQueryData(["conversation-backfill", "conv_x"], conversation({ id: "conv_x" }));
    queryClient.setQueryData(["session", "conv_x"], {
      id: "conv_x",
      agentId: "ag_1",
      agentName: null,
      status: "idle",
      createdAt: 0,
      title: "Old name",
      items: [],
      permissionLevel: null,
      parentSessionId: null,
      subAgentName: null,
      kind: "default",
    } satisfies Session);
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const rendered = renderHook(() => useRenameConversation(), { wrapper });
    return { queryClient, rendered };
  }

  it("keeps a newer rename when an older one refused with 429 would retry after it", async () => {
    // Start from a closed page window: earlier tests' 429s would hold the retry past the wait below.
    resetRateLimitWindowForTests();
    // Short real waits: no Retry-After and no jitter make the refused rename's retry due in 0.5 s.
    const random = vi.spyOn(Math, "random").mockReturnValue(0);
    onTestFinished(() => {
      random.mockRestore();
      resetRateLimitWindowForTests();
    });
    const { queryClient, rendered } = seedAndRename();
    const titles: string[] = [];
    fetchMock.mockReset();
    fetchMock.mockImplementation((_input: RequestInfo | URL, init?: RequestInit) => {
      const { title } = JSON.parse(String(init?.body)) as { title: string };
      titles.push(title);
      return Promise.resolve(
        titles.length === 1
          ? mockResponse(
              { error: { code: "rate_limited", message: "slow down" } },
              { ok: false, status: 429 },
            )
          : mockResponse({
              id: "conv_x",
              object: "conversation",
              title,
              created_at: 0,
              updated_at: 300,
              labels: {},
            }),
      );
    });
    const toasts: string[] = [];
    const onToast = (e: Event) =>
      toasts.push(String((e as CustomEvent<{ content: unknown }>).detail.content));
    window.addEventListener("omnigent:toast", onToast);
    onTestFinished(() => window.removeEventListener("omnigent:toast", onToast));

    rendered.result.current.mutate({ id: "conv_x", title: "First" });
    await waitFor(() => expect(titles).toEqual(["First"]));
    rendered.result.current.mutate({ id: "conv_x", title: "Second" });
    await waitFor(() => expect(rendered.result.current.isSuccess).toBe(true));
    // Past the refused rename's retry time: it must not go out.
    await new Promise<void>((resolve) => {
      setTimeout(resolve, 1_000);
    });

    expect(titles).toEqual(["First", "Second"]);
    const row = queryClient
      .getQueryData<ConversationsInfiniteData>(["conversations", "", false])!
      .pages[0].data.find((c) => c.id === "conv_x")!;
    expect(row.title).toBe("Second");
    expect(toasts).toEqual([]);
  });

  it("keeps a rename waiting out a 429 over a list refetch that still has the old title", async () => {
    // Start from a closed page window, and no jitter: the refused rename retries every ~0.5 s.
    resetRateLimitWindowForTests();
    const random = vi.spyOn(Math, "random").mockReturnValue(0);
    onTestFinished(() => {
      random.mockRestore();
      resetRateLimitWindowForTests();
    });
    let renameLands = false;
    let serverTitle = "Old name";
    let listFetches = 0;
    let refusedRenames = 0;
    fetchMock.mockImplementation((_input: RequestInfo | URL, init?: RequestInit) => {
      if (init?.method === "PATCH") {
        if (!renameLands) refusedRenames += 1;
        return Promise.resolve(
          renameLands
            ? mockResponse({
                id: "conv_x",
                object: "conversation",
                title: "New name",
                created_at: 0,
                updated_at: 300,
                labels: {},
              })
            : mockResponse(
                { error: { code: "rate_limited", message: "slow down" } },
                { ok: false, status: 429 },
              ),
        );
      }
      // The server's list holds the old title until the rename lands.
      listFetches += 1;
      const row = conversation({ id: "conv_x", title: serverTitle });
      return Promise.resolve(
        mockResponse({
          object: "list",
          data: [row],
          first_id: row.id,
          last_id: row.id,
          has_more: false,
        }),
      );
    });
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const list = renderHook(() => useConversations("", false, {}), { wrapper });
    // The cache the sidebar renders from; the hook's own result re-renders a step later.
    const title = () =>
      queryClient.getQueryData<ConversationsInfiniteData>(["conversations", "", false])?.pages[0]
        ?.data[0]?.title;
    await waitFor(() => expect(title()).toBe("Old name"));
    const rename = renderHook(() => useRenameConversation(), { wrapper });

    rename.result.current.mutate({ id: "conv_x", title: "New name" });
    await waitFor(() => expect(title()).toBe("New name"));
    await waitFor(() => expect(refusedRenames).toBeGreaterThan(0));
    // A refetch while the rename waits out the 429 still brings the server's old title.
    expect(rename.result.current.isPending).toBe(true);
    const before = listFetches;
    await act(() => list.result.current.refetch());
    expect(listFetches).toBe(before + 1);
    expect(title()).toBe("New name");

    renameLands = true;
    serverTitle = "New name";
    await waitFor(() => expect(rename.result.current.isSuccess).toBe(true), { timeout: 5_000 });
    await act(() => list.result.current.refetch());
    expect(title()).toBe("New name");
    // Once it has settled, a later title from elsewhere shows.
    serverTitle = "Edited elsewhere";
    await act(() => list.result.current.refetch());
    expect(title()).toBe("Edited elsewhere");
  });

  it("doesn't paint a failed rename's title over its rollback while an older one still retries", async () => {
    // Start from a closed page window, and no jitter: the refused rename retries in ~0.5 s.
    resetRateLimitWindowForTests();
    const random = vi.spyOn(Math, "random").mockReturnValue(0);
    onTestFinished(() => {
      random.mockRestore();
      resetRateLimitWindowForTests();
    });
    const refused = () =>
      mockResponse(
        { error: { code: "rate_limited", message: "slow down" } },
        { ok: false, status: 429 },
      );
    const patches: string[] = [];
    let releaseRetry: ((response: Response) => void) | undefined;
    // Answer the held retry even when an assertion fails first, so its rename doesn't stay
    // pending into later tests.
    onTestFinished(() => releaseRetry?.(refused()));
    fetchMock.mockImplementation((_input: RequestInfo | URL, init?: RequestInit) => {
      if (init?.method === "PATCH") {
        const { title } = JSON.parse(String(init.body)) as { title: string };
        patches.push(title);
        // The first rename's retry stays in flight until the test answers it.
        if (patches.length === 2) {
          return new Promise<Response>((resolve) => {
            releaseRetry = resolve;
          });
        }
        return Promise.resolve(
          title === "First"
            ? refused()
            : mockResponse(
                { error: { code: "invalid", message: "no" } },
                { ok: false, status: 400 },
              ),
        );
      }
      // Neither rename lands, so the server keeps the old title.
      const row = conversation({ id: "conv_x", title: "Old name" });
      return Promise.resolve(
        mockResponse({
          object: "list",
          data: [row],
          first_id: row.id,
          last_id: row.id,
          has_more: false,
        }),
      );
    });
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const list = renderHook(() => useConversations("", false, {}), { wrapper });
    const title = () =>
      queryClient.getQueryData<ConversationsInfiniteData>(["conversations", "", false])?.pages[0]
        ?.data[0]?.title;
    await waitFor(() => expect(title()).toBe("Old name"));
    const rename = renderHook(() => useRenameConversation(), { wrapper });

    rename.result.current.mutate({ id: "conv_x", title: "First" });
    await waitFor(() => expect(patches).toEqual(["First", "First"]));
    // A newer rename while the first's retry is in flight; it fails and rolls back.
    rename.result.current.mutate({ id: "conv_x", title: "Second" });
    await waitFor(() => expect(patches).toEqual(["First", "First", "Second"]));
    await waitFor(() => expect(title()).toBe("Old name"));
    await act(() => list.result.current.refetch());
    expect(title()).toBe("Old name");

    // The first rename's retry is refused again, and it gives up as replaced.
    releaseRetry?.(refused());
    await waitFor(() => expect(queryClient.isMutating()).toBe(0));
    await act(() => list.result.current.refetch());
    expect(title()).toBe("Old name");
  });

  it("rolls back to the saved title when a rename that replaced a refused one fails", async () => {
    // Start from a closed page window: earlier tests' 429s would hold the retry past the wait below.
    resetRateLimitWindowForTests();
    const random = vi.spyOn(Math, "random").mockReturnValue(0);
    onTestFinished(() => {
      random.mockRestore();
      resetRateLimitWindowForTests();
    });
    const { queryClient, rendered } = seedAndRename();
    const listTitle = () =>
      queryClient
        .getQueryData<ConversationsInfiniteData>(["conversations", "", false])!
        .pages[0].data.find((c) => c.id === "conv_x")!.title;
    const saved = {
      list: listTitle(),
      session: queryClient.getQueryData<Session>(["session", "conv_x"])?.title,
      backfill: queryClient.getQueryData<Conversation>(["conversation-backfill", "conv_x"])?.title,
    };
    const titles: string[] = [];
    fetchMock.mockReset();
    fetchMock.mockImplementation((_input: RequestInfo | URL, init?: RequestInit) => {
      const { title } = JSON.parse(String(init?.body)) as { title: string };
      titles.push(title);
      // "First" is refused and waits; "Second", which replaces it, fails outright.
      return Promise.resolve(
        titles.length === 1
          ? mockResponse(
              { error: { code: "rate_limited", message: "slow down" } },
              { ok: false, status: 429 },
            )
          : mockResponse({ detail: "boom" }, { ok: false, status: 500 }),
      );
    });
    const toasts: unknown[] = [];
    const onToast = (e: Event) => toasts.push((e as CustomEvent<{ content: unknown }>).detail);
    window.addEventListener("omnigent:toast", onToast);
    onTestFinished(() => window.removeEventListener("omnigent:toast", onToast));

    rendered.result.current.mutate({ id: "conv_x", title: "First" });
    await waitFor(() => expect(titles).toEqual(["First"]));
    rendered.result.current.mutate({ id: "conv_x", title: "Second" });
    await waitFor(() => expect(rendered.result.current.isError).toBe(true));
    // Past the refused rename's retry time: it must not go out.
    await new Promise<void>((resolve) => {
      setTimeout(resolve, 1_000);
    });

    // Neither rename reached the server, so every cache shows the saved title, not "First".
    expect(titles).toEqual(["First", "Second"]);
    expect({
      list: listTitle(),
      session: queryClient.getQueryData<Session>(["session", "conv_x"])?.title,
      backfill: queryClient.getQueryData<Conversation>(["conversation-backfill", "conv_x"])?.title,
    }).toEqual(saved);
    // Only the failed replacement reports.
    expect(toasts).toHaveLength(1);
  });

  it("rolls back to a replaced rename's title when its retry landed before the replacement failed", async () => {
    // Start from a closed page window: earlier tests' 429s would hold the retry past the wait below.
    resetRateLimitWindowForTests();
    const random = vi.spyOn(Math, "random").mockReturnValue(0);
    onTestFinished(() => {
      random.mockRestore();
      resetRateLimitWindowForTests();
    });
    const { queryClient, rendered } = seedAndRename();
    const titles: string[] = [];
    const held: ((response: Response) => void)[] = [];
    fetchMock.mockReset();
    fetchMock.mockImplementation((_input: RequestInfo | URL, init?: RequestInit) => {
      const { title } = JSON.parse(String(init?.body)) as { title: string };
      titles.push(title);
      // "First" is refused, then its retry and "Second" are held for the test to answer.
      if (titles.length === 1) {
        return Promise.resolve(
          mockResponse(
            { error: { code: "rate_limited", message: "slow down" } },
            { ok: false, status: 429 },
          ),
        );
      }
      return new Promise<Response>((resolve) => {
        held.push(resolve);
      });
    });

    rendered.result.current.mutate({ id: "conv_x", title: "First" });
    await waitFor(() => expect(titles).toEqual(["First", "First"]), { timeout: 3_000 });
    rendered.result.current.mutate({ id: "conv_x", title: "Second" });
    await waitFor(() => expect(titles).toEqual(["First", "First", "Second"]));
    // The retry of "First" lands, so the server now holds "First"; then "Second" fails.
    await act(async () => {
      held[0](
        mockResponse({
          id: "conv_x",
          object: "conversation",
          title: "First",
          created_at: 0,
          updated_at: 300,
          labels: {},
        }),
      );
      await new Promise<void>((resolve) => {
        setTimeout(resolve, 50);
      });
    });
    held[1](mockResponse({ detail: "boom" }, { ok: false, status: 500 }));
    await waitFor(() => expect(rendered.result.current.isError).toBe(true));

    const row = queryClient
      .getQueryData<ConversationsInfiniteData>(["conversations", "", false])!
      .pages[0].data.find((c) => c.id === "conv_x")!;
    expect({
      list: row.title,
      session: queryClient.getQueryData<Session>(["session", "conv_x"])?.title,
      backfill: queryClient.getQueryData<Conversation>(["conversation-backfill", "conv_x"])?.title,
    }).toEqual({ list: "First", session: "First", backfill: "First" });
  });

  it("shows a replaced rename's title when its retry lands after the replacement failed", async () => {
    // Start from a closed page window: earlier tests' 429s would hold the retry past the wait below.
    resetRateLimitWindowForTests();
    const random = vi.spyOn(Math, "random").mockReturnValue(0);
    onTestFinished(() => {
      random.mockRestore();
      resetRateLimitWindowForTests();
    });
    const { queryClient, rendered } = seedAndRename();
    const titles: string[] = [];
    const held: ((response: Response) => void)[] = [];
    fetchMock.mockReset();
    fetchMock.mockImplementation((_input: RequestInfo | URL, init?: RequestInit) => {
      const { title } = JSON.parse(String(init?.body)) as { title: string };
      titles.push(title);
      // "First" is refused, then its retry and "Second" are held for the test to answer.
      if (titles.length === 1) {
        return Promise.resolve(
          mockResponse(
            { error: { code: "rate_limited", message: "slow down" } },
            { ok: false, status: 429 },
          ),
        );
      }
      return new Promise<Response>((resolve) => {
        held.push(resolve);
      });
    });

    rendered.result.current.mutate({ id: "conv_x", title: "First" });
    await waitFor(() => expect(titles).toEqual(["First", "First"]), { timeout: 3_000 });
    rendered.result.current.mutate({ id: "conv_x", title: "Second" });
    await waitFor(() => expect(titles).toEqual(["First", "First", "Second"]));
    // "Second" fails first and rolls back; then the retry of "First" lands on the server.
    held[1](mockResponse({ detail: "boom" }, { ok: false, status: 500 }));
    await waitFor(() => expect(rendered.result.current.isError).toBe(true));
    await act(async () => {
      held[0](
        mockResponse({
          id: "conv_x",
          object: "conversation",
          title: "First",
          created_at: 0,
          updated_at: 300,
          labels: {},
        }),
      );
      await new Promise<void>((resolve) => {
        setTimeout(resolve, 50);
      });
    });

    const row = queryClient
      .getQueryData<ConversationsInfiniteData>(["conversations", "", false])!
      .pages[0].data.find((c) => c.id === "conv_x")!;
    expect({
      list: row.title,
      session: queryClient.getQueryData<Session>(["session", "conv_x"])?.title,
      backfill: queryClient.getQueryData<Conversation>(["conversation-backfill", "conv_x"])?.title,
    }).toEqual({ list: "First", session: "First", backfill: "First" });
  });

  it("keeps a newer landed rename's title when an older replaced one lands after it", async () => {
    resetRateLimitWindowForTests();
    const random = vi.spyOn(Math, "random").mockReturnValue(0);
    onTestFinished(() => {
      random.mockRestore();
      resetRateLimitWindowForTests();
    });
    const { queryClient, rendered } = seedAndRename();
    const titles: string[] = [];
    const held: ((response: Response) => void)[] = [];
    const answer = (title: string) =>
      mockResponse({
        id: "conv_x",
        object: "conversation",
        title,
        created_at: 0,
        updated_at: 300,
        labels: {},
      });
    fetchMock.mockReset();
    fetchMock.mockImplementation((_input: RequestInfo | URL, init?: RequestInit) => {
      const { title } = JSON.parse(String(init?.body)) as { title: string };
      titles.push(title);
      if (titles.length === 1) {
        return Promise.resolve(
          mockResponse(
            { error: { code: "rate_limited", message: "slow down" } },
            { ok: false, status: 429 },
          ),
        );
      }
      return new Promise<Response>((resolve) => {
        held.push(resolve);
      });
    });

    rendered.result.current.mutate({ id: "conv_x", title: "First" });
    await waitFor(() => expect(titles).toEqual(["First", "First"]), { timeout: 3_000 });
    rendered.result.current.mutate({ id: "conv_x", title: "Second" });
    rendered.result.current.mutate({ id: "conv_x", title: "Third" });
    await waitFor(() => expect(titles).toEqual(["First", "First", "Second", "Third"]));
    // "Second" lands, then the older retry of "First" reports late, then "Third" fails.
    await act(async () => {
      held[1](answer("Second"));
      await new Promise<void>((resolve) => {
        setTimeout(resolve, 50);
      });
      held[0](answer("First"));
      await new Promise<void>((resolve) => {
        setTimeout(resolve, 50);
      });
    });
    held[2](mockResponse({ detail: "boom" }, { ok: false, status: 500 }));
    await waitFor(() => expect(rendered.result.current.isError).toBe(true));

    const row = queryClient
      .getQueryData<ConversationsInfiniteData>(["conversations", "", false])!
      .pages[0].data.find((c) => c.id === "conv_x")!;
    expect(row.title).toBe("Second");
  });

  it.each([
    // The server wrote "First" before "Second", but its answer reached the page last.
    ["keeps the newer title when an older rename's answer arrives after it", 200, "Second"],
    // Both in the same second (updated_at is in seconds): the later rename made wins.
    ["keeps the newer title when both renames land in the same second", 300, "Second"],
    // The server wrote "First" last, so its title is what it holds.
    ["shows the title the server wrote last when the answers arrive out of order", 400, "First"],
  ] as const)("%s", async (_name, firstUpdatedAt, shown) => {
    const { queryClient, rendered } = seedAndRename();
    const held = new Map<string, (response: Response) => void>();
    fetchMock.mockReset();
    fetchMock.mockImplementation((_input: RequestInfo | URL, init?: RequestInit) => {
      const { title } = JSON.parse(String(init?.body)) as { title: string };
      return new Promise<Response>((resolve) => {
        held.set(title, resolve);
      });
    });
    const answer = (title: string, updatedAt: number) =>
      mockResponse({
        id: "conv_x",
        object: "conversation",
        title,
        created_at: 0,
        updated_at: updatedAt,
        labels: {},
      });

    rendered.result.current.mutate({ id: "conv_x", title: "First" });
    rendered.result.current.mutate({ id: "conv_x", title: "Second" });
    await waitFor(() => expect([...held.keys()]).toEqual(["First", "Second"]));
    // "Second" answers first, then "First".
    await act(async () => {
      held.get("Second")!(answer("Second", 300));
      await new Promise<void>((resolve) => {
        setTimeout(resolve, 20);
      });
      held.get("First")!(answer("First", firstUpdatedAt));
      await new Promise<void>((resolve) => {
        setTimeout(resolve, 20);
      });
    });

    const row = queryClient
      .getQueryData<ConversationsInfiniteData>(["conversations", "", false])!
      .pages[0].data.find((c) => c.id === "conv_x")!;
    expect(row.title).toBe(shown);
    expect(queryClient.getQueryData<Session>(["session", "conv_x"])?.title).toBe(shown);
  });

  it("patches the new title into every cached list variant in place", async () => {
    const { queryClient, rendered } = seedAndRename();

    rendered.result.current.mutate({ id: "conv_x", title: "New name" });
    await waitFor(() => expect(rendered.result.current.isSuccess).toBe(true));

    for (const includeArchived of [false, true]) {
      const data = queryClient.getQueryData<ConversationsInfiniteData>([
        "conversations",
        "",
        includeArchived,
      ]);
      const row = data!.pages[0].data.find((c) => c.id === "conv_x")!;
      // Title AND updated_at must both land: the title is what the user
      // sees; updated_at drives the sidebar's client-side sort and the
      // unseen tracker's baseline comparison.
      expect(row.title).toBe("New name");
      expect(row.updated_at).toBe(200);
    }
    // Unrelated rows must survive the patch untouched.
    const base = queryClient.getQueryData<ConversationsInfiniteData>(["conversations", "", false]);
    expect(base!.pages[0].data.find((c) => c.id === "conv_other")!.title).toBe("Old name");
  });

  it("patches the backfill and session snapshot caches", async () => {
    const { queryClient, rendered } = seedAndRename();

    rendered.result.current.mutate({ id: "conv_x", title: "New name" });
    await waitFor(() => expect(rendered.result.current.isSuccess).toBe(true));

    // staleTime 60s — without the patch a pinned row keeps the old
    // title for up to a minute.
    const backfill = queryClient.getQueryData<Conversation>(["conversation-backfill", "conv_x"]);
    expect(backfill!.title).toBe("New name");
    // staleTime Infinity — without the patch the open-chat header keeps
    // the old title until the next stream bind.
    const snapshot = queryClient.getQueryData<Session>(["session", "conv_x"]);
    expect(snapshot!.title).toBe("New name");
  });

  it("does not refetch the list (no invalidation)", async () => {
    const { queryClient, rendered } = seedAndRename();
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");

    rendered.result.current.mutate({ id: "conv_x", title: "New name" });
    await waitFor(() => expect(rendered.result.current.isSuccess).toBe(true));

    // An immediate refetch races the server's search-index reindex of
    // the rename and can resurrect the old title (the bug this hook
    // shape fixes) — the only network call allowed is the PATCH itself.
    expect(invalidateSpy).not.toHaveBeenCalled();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect((fetchMock.mock.calls[0] as [string, RequestInit])[1].method).toBe("PATCH");
  });

  it("cancels in-flight list queries so a stale reconcile can't clobber the new title", async () => {
    const { queryClient, rendered } = seedAndRename();
    const cancelSpy = vi.spyOn(queryClient, "cancelQueries");

    rendered.result.current.mutate({ id: "conv_x", title: "New name" });
    await waitFor(() => expect(rendered.result.current.isSuccess).toBe(true));

    // onMutate must cancel both list-cache families before overlaying, or an
    // in-flight reconcile poll / WS-triggered fetch could resolve afterward
    // and overwrite the optimistic title with the stale search-indexed name.
    expect(cancelSpy).toHaveBeenCalledWith({ queryKey: ["conversations"] });
    expect(cancelSpy).toHaveBeenCalledWith({ queryKey: ["project-sessions"] });
  });

  it("paints the new title optimistically before the PATCH resolves", async () => {
    // Hold the PATCH open so we can observe the cache between mutate() and
    // the server response — the window where the sidebar used to show the
    // stale name.
    let resolvePatch: (value: Response) => void = () => {};
    fetchMock.mockReset();
    fetchMock.mockReturnValueOnce(
      new Promise<Response>((resolve) => {
        resolvePatch = resolve;
      }),
    );
    const queryClient = new QueryClient({
      defaultOptions: { mutations: { retry: false } },
    });
    queryClient.setQueryData(
      ["conversations", "", false],
      infinitePage([conversation({ id: "conv_x" })]),
    );
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const rendered = renderHook(() => useRenameConversation(), { wrapper });

    rendered.result.current.mutate({ id: "conv_x", title: "New name" });

    // Before the PATCH resolves, the cached row already shows the new title.
    await waitFor(() => {
      const data = queryClient.getQueryData<ConversationsInfiniteData>([
        "conversations",
        "",
        false,
      ]);
      expect(data!.pages[0].data.find((c) => c.id === "conv_x")!.title).toBe("New name");
    });

    resolvePatch(
      mockResponse({
        id: "conv_x",
        object: "conversation",
        title: "New name",
        created_at: 0,
        updated_at: 200,
        labels: {},
      }),
    );
    await waitFor(() => expect(rendered.result.current.isSuccess).toBe(true));
  });

  it("rolls back to the old title when the PATCH fails", async () => {
    fetchMock.mockReset();
    fetchMock.mockResolvedValueOnce(mockResponse({ error: "boom" }, { ok: false, status: 500 }));
    const queryClient = new QueryClient({
      defaultOptions: { mutations: { retry: false } },
    });
    queryClient.setQueryData(
      ["conversations", "", false],
      infinitePage([conversation({ id: "conv_x" })]),
    );
    queryClient.setQueryData(["conversation-backfill", "conv_x"], conversation({ id: "conv_x" }));
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const rendered = renderHook(() => useRenameConversation(), { wrapper });

    rendered.result.current.mutate({ id: "conv_x", title: "New name" });
    await waitFor(() => expect(rendered.result.current.isError).toBe(true));

    // A failed rename must not leave the optimistic title stranded in the
    // cache — the row reverts to what it showed before.
    const data = queryClient.getQueryData<ConversationsInfiniteData>(["conversations", "", false]);
    expect(data!.pages[0].data.find((c) => c.id === "conv_x")!.title).toBe("Old name");
    const backfill = queryClient.getQueryData<Conversation>(["conversation-backfill", "conv_x"]);
    expect(backfill!.title).toBe("Old name");
  });

  function renameAgainstFailure(response: Response) {
    fetchMock.mockReset();
    fetchMock.mockResolvedValueOnce(response);
    const queryClient = new QueryClient({
      defaultOptions: { mutations: { retry: false } },
    });
    queryClient.setQueryData(
      ["conversations", "", false],
      infinitePage([conversation({ id: "conv_x" })]),
    );
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const rendered = renderHook(() => useRenameConversation(), { wrapper });
    const toasts: string[] = [];
    window.addEventListener("omnigent:toast", (e) => {
      toasts.push(String((e as CustomEvent<{ content: unknown }>).detail.content));
    });
    return { rendered, toasts };
  }

  it("toasts when the rename fails, so the rollback isn't silent", async () => {
    const { rendered, toasts } = renameAgainstFailure(
      mockResponse({ error: "boom" }, { ok: false, status: 500 }),
    );

    rendered.result.current.mutate({ id: "conv_x", title: "New name" });
    await waitFor(() => expect(rendered.result.current.isError).toBe(true));

    // The inline editor unmounted on commit, so without a toast the row
    // just flickers back to the old name with no explanation at all.
    // Named with the attempted title; the bare status line is dropped.
    expect(toasts).toEqual([
      'Couldn\'t rename the session to "New name" — its previous name is back.',
    ]);
  });

  it("puts the storage backend's rejection on the toast, not a bare 400", async () => {
    const { rendered, toasts } = renameAgainstFailure(
      mockResponse(
        {
          error_code: "INVALID_PARAMETER_VALUE",
          message: "Workspace items cannot contain the '/' character",
        },
        { ok: false, status: 400 },
      ),
    );

    rendered.result.current.mutate({ id: "conv_x", title: "release notes/2026-09" });
    await waitFor(() => expect(rendered.result.current.isError).toBe(true));

    expect(toasts).toHaveLength(1);
    expect(toasts[0]).toContain('rename the session to "release notes/2026-09"');
    expect(toasts[0]).toContain("Workspace items cannot contain the '/' character");
    expect(toasts[0]).not.toMatch(/\b400\b/);
  });

  it("re-renders a subscribed list component with the new title before the PATCH resolves", async () => {
    // The cache-level assertions above prove onMutate writes the cache, but
    // not that a component reading it through useConversations actually
    // re-paints. This renders the real subscription + the real rename hook
    // together so a regression to server-first (or a stale subscription)
    // fails here — this is the path the user sees in the sidebar.
    let resolvePatch: (value: Response) => void = () => {};
    fetchMock.mockReset();
    // useConversations does an initial fetch on mount, then the PATCH.
    fetchMock.mockResolvedValueOnce(
      mockResponse({
        data: [
          {
            id: "conv_x",
            object: "conversation",
            title: "Old name",
            created_at: 0,
            updated_at: 100,
            labels: {},
          },
        ],
        first_id: "conv_x",
        last_id: "conv_x",
        has_more: false,
      }),
    );
    fetchMock.mockReturnValueOnce(
      new Promise<Response>((resolve) => {
        resolvePatch = resolve;
      }),
    );
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });

    function Harness() {
      const { data } = useConversations();
      const rename = useRenameConversation();
      const title = data?.pages.flatMap((p) => p.data).find((c) => c.id === "conv_x")?.title;
      return createElement(
        "div",
        null,
        createElement("span", { "data-testid": "title" }, title ?? ""),
        createElement(
          "button",
          { onClick: () => rename.mutate({ id: "conv_x", title: "New name" }) },
          "rename",
        ),
      );
    }

    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    render(createElement(Harness), { wrapper });

    // The list loads the old title.
    await waitFor(() => expect(screen.getByTestId("title").textContent).toBe("Old name"));

    // Fire the rename; the subscribed span must flip to the new title while
    // the PATCH is still in flight (optimistic), not after it resolves.
    screen.getByRole("button").click();
    await waitFor(() => expect(screen.getByTestId("title").textContent).toBe("New name"));

    resolvePatch(
      mockResponse({
        id: "conv_x",
        object: "conversation",
        title: "New name",
        created_at: 0,
        updated_at: 200,
        labels: {},
      }),
    );
    await waitFor(() => expect(screen.getByTestId("title").textContent).toBe("New name"));
  });

  it("re-renders a project-folder row (['project-sessions']) with the new title optimistically", async () => {
    // A session filed in a project renders from its own
    // ["project-sessions", name] cache, NOT the flat ["conversations"] list.
    // Renaming it must overlay that cache too, or the folder row keeps the
    // stale title until the WS reconcile — the reported bug.
    let resolvePatch: (value: Response) => void = () => {};
    fetchMock.mockReset();
    fetchMock.mockReturnValueOnce(
      new Promise<Response>((resolve) => {
        resolvePatch = resolve;
      }),
    );
    const queryClient = new QueryClient({
      // staleTime Infinity so the seeded folder cache doesn't background-refetch
      // on mount and consume the PATCH mock below.
      defaultOptions: {
        queries: { retry: false, staleTime: Infinity },
        mutations: { retry: false },
      },
    });
    // Seed only the project-folder cache; the flat list is empty (the folder
    // is the sole place this row appears).
    queryClient.setQueryData(
      ["project-sessions", "Sprint 42", "updated_at", false],
      infinitePage([conversation({ id: "conv_x" })]),
    );

    function Harness() {
      const { data } = useProjectSessions("Sprint 42", true);
      const rename = useRenameConversation();
      const title = data?.pages.flatMap((p) => p.data).find((c) => c.id === "conv_x")?.title;
      return createElement(
        "div",
        null,
        createElement("span", { "data-testid": "title" }, title ?? ""),
        createElement(
          "button",
          { onClick: () => rename.mutate({ id: "conv_x", title: "New name" }) },
          "rename",
        ),
      );
    }

    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    render(createElement(Harness), { wrapper });

    await waitFor(() => expect(screen.getByTestId("title").textContent).toBe("Old name"));

    screen.getByRole("button").click();
    // The folder row flips to the new title while the PATCH is still in flight.
    await waitFor(() => expect(screen.getByTestId("title").textContent).toBe("New name"));

    resolvePatch(
      mockResponse({
        id: "conv_x",
        object: "conversation",
        title: "New name",
        created_at: 0,
        updated_at: 200,
        labels: {},
      }),
    );
    await waitFor(() => expect(screen.getByTestId("title").textContent).toBe("New name"));
  });
});

describe("useTogglePinnedConversation cache patching", () => {
  // The PATCH returns a SessionResponse snapshot: it has `labels` but NO
  // `updated_at` (only the list endpoint's SessionListItem carries it). The
  // hook must therefore build the pinned row from the existing cached row so
  // it keeps a real timestamp — never from the raw PATCH response.
  function seed(pinned: boolean) {
    fetchMock.mockResolvedValueOnce(
      mockResponse({
        id: "conv_x",
        object: "conversation",
        title: "Session X",
        created_at: 0,
        // Deliberately NO updated_at — mirrors the real PATCH snapshot.
        labels: pinned ? { [PINNED_LABEL_KEY]: "1721760000000" } : {},
      }),
    );
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    queryClient.setQueryData(
      ["conversations", "", false],
      infinitePage([conversation({ id: "conv_x", updated_at: 150 })]),
    );
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const rendered = renderHook(() => useTogglePinnedConversation(), { wrapper });
    return { queryClient, rendered };
  }

  it("adds a pinned row that keeps its updated_at (not the timestamp-less PATCH body)", async () => {
    const { queryClient, rendered } = seed(true);

    rendered.result.current.mutate({ id: "conv_x", pinned: true });
    await waitFor(() => expect(rendered.result.current.isSuccess).toBe(true));

    const pinned = queryClient.getQueryData<PinnedConversationsResult>(PINNED_CONVERSATIONS_KEY);
    const row = pinned!.conversations.find((c) => c.id === "conv_x")!;
    // The row is present immediately AND has a real timestamp — the bug was a
    // blank time field until the pinned query refetched.
    expect(row.updated_at).toBe(150);
    expect(row.labels?.[PINNED_LABEL_KEY]).toBe("1721760000000");
  });

  it("removes the row from the pinned cache on unpin", async () => {
    const { queryClient, rendered } = seed(false);
    queryClient.setQueryData<PinnedConversationsResult>(PINNED_CONVERSATIONS_KEY, {
      conversations: [conversation({ id: "conv_x", updated_at: 150 })],
      filterHonored: true,
    });

    rendered.result.current.mutate({ id: "conv_x", pinned: false });
    await waitFor(() => expect(rendered.result.current.isSuccess).toBe(true));

    expect(
      queryClient.getQueryData<PinnedConversationsResult>(PINNED_CONVERSATIONS_KEY)?.conversations,
    ).toEqual([]);
  });

  it("keeps a concurrent move's optimistic project id on the unpin reconcile", async () => {
    // A drag-drop files the row and unpins it in one gesture. The unpin PATCH
    // usually resolves first; its snapshot must not erase the optimistic filing.
    fetchMock.mockResolvedValueOnce(
      mockResponse({
        id: "conv_x",
        object: "conversation",
        title: "Session X",
        created_at: 0,
        labels: {},
      }),
    );
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    queryClient.setQueryData(
      ["conversations", "", false],
      infinitePage([
        conversation({
          id: "conv_x",
          updated_at: 150,
          project_id: "p_new",
          labels: { [PINNED_LABEL_KEY]: "123" },
        }),
      ]),
    );
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const rendered = renderHook(() => useTogglePinnedConversation(), { wrapper });

    rendered.result.current.mutate({ id: "conv_x", pinned: false });
    await waitFor(() => expect(rendered.result.current.isSuccess).toBe(true));

    const list = queryClient.getQueryData<ConversationsInfiniteData>(["conversations", "", false]);
    const row = list!.pages[0].data.find((c) => c.id === "conv_x")!;
    expect(row.project_id).toBe("p_new");
    expect(row.labels).toEqual({});
  });

  it("does not blank an existing list row's updated_at (labels-only overlay)", async () => {
    const { queryClient, rendered } = seed(true);

    rendered.result.current.mutate({ id: "conv_x", pinned: true });
    await waitFor(() => expect(rendered.result.current.isSuccess).toBe(true));

    const list = queryClient.getQueryData<ConversationsInfiniteData>(["conversations", "", false]);
    const row = list!.pages[0].data.find((c) => c.id === "conv_x")!;
    expect(row.updated_at).toBe(150);
    expect(row.labels?.[PINNED_LABEL_KEY]).toBe("1721760000000");
  });

  it("does not invalidate the pinned query (the label index lags the write)", async () => {
    const { queryClient, rendered } = seed(true);
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");

    rendered.result.current.mutate({ id: "conv_x", pinned: true });
    await waitFor(() => expect(rendered.result.current.isSuccess).toBe(true));

    // A refetch of ?pinned=true here races the async label reindex and would
    // momentarily revert the toggle — only the PATCH itself may hit the network.
    expect(invalidateSpy).not.toHaveBeenCalled();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect((fetchMock.mock.calls[0] as [string, RequestInit])[1].method).toBe("PATCH");
  });
});

describe("useReorderPinnedConversations failure reconcile", () => {
  const pinnedRow = (id: string, value: string) =>
    conversation({ id, updated_at: 150, labels: { [PINNED_LABEL_KEY]: value } });

  // The sidebar prefers the list cache's copy of a row over the pinned cache's,
  // so both must carry the reconciled value.
  function seed() {
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    const rows = [pinnedRow("conv_a", "1000"), pinnedRow("conv_b", "2000")];
    queryClient.setQueryData(["conversations", "", false], infinitePage(rows));
    queryClient.setQueryData<PinnedConversationsResult>(PINNED_CONVERSATIONS_KEY, {
      conversations: rows,
      filterHonored: true,
    });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const rendered = renderHook(() => useReorderPinnedConversations(), { wrapper });
    const values = (id: string) => [
      queryClient
        .getQueryData<ConversationsInfiniteData>(["conversations", "", false])
        ?.pages.flatMap((p) => p.data)
        .find((c) => c.id === id)?.labels?.[PINNED_LABEL_KEY],
      queryClient
        .getQueryData<PinnedConversationsResult>(PINNED_CONVERSATIONS_KEY)
        ?.conversations.find((c) => c.id === id)?.labels?.[PINNED_LABEL_KEY],
    ];
    return { queryClient, rendered, values };
  }

  it("restores the previous value in every cache when the PATCH fails", async () => {
    fetchMock.mockResolvedValueOnce(mockResponse({}, { ok: false, status: 500 }));
    const { rendered, values } = seed();

    act(() => rendered.result.current.mutate([{ id: "conv_b", pinnedAt: 999 }]));
    await waitFor(() => expect(rendered.result.current.isSuccess).toBe(true));

    expect(values("conv_b")).toEqual(["2000", "2000"]);
  });

  it("removes the optimistic key when a legacy-only pin PATCH fails", async () => {
    // conv_l is pinned only in localStorage, so it has no server-side label yet.
    fetchMock
      .mockResolvedValueOnce(mockResponse({}, { ok: false, status: 500 }))
      .mockResolvedValueOnce(
        mockResponse({
          id: "conv_a",
          object: "conversation",
          labels: { [PINNED_LABEL_KEY]: "1500" },
        }),
      );
    const { queryClient, rendered, values } = seed();
    queryClient.setQueryData(
      ["conversations", "", false],
      infinitePage([
        pinnedRow("conv_a", "1000"),
        pinnedRow("conv_b", "2000"),
        conversation({ id: "conv_l", updated_at: 150 }),
      ]),
    );

    act(() =>
      rendered.result.current.mutate([
        { id: "conv_l", pinnedAt: 999 },
        { id: "conv_a", pinnedAt: 1500 },
      ]),
    );
    expect(values("conv_l")).toEqual(["999", "999"]);
    await waitFor(() => expect(rendered.result.current.isSuccess).toBe(true));

    expect(values("conv_l")).toEqual([undefined, undefined]);
    expect(values("conv_a")).toEqual(["1500", "1500"]);
  });

  it("keeps landed writes and restores failed ones in a partly failed batch", async () => {
    fetchMock
      .mockResolvedValueOnce(
        mockResponse({
          id: "conv_a",
          object: "conversation",
          labels: { [PINNED_LABEL_KEY]: "3000" },
        }),
      )
      .mockResolvedValueOnce(mockResponse({}, { ok: false, status: 500 }));
    const { rendered, values } = seed();

    act(() =>
      rendered.result.current.mutate([
        { id: "conv_a", pinnedAt: 3000 },
        { id: "conv_b", pinnedAt: 4000 },
      ]),
    );
    await waitFor(() => expect(rendered.result.current.isSuccess).toBe(true));

    expect(values("conv_a")).toEqual(["3000", "3000"]);
    expect(values("conv_b")).toEqual(["2000", "2000"]);
  });
});

describe("overlapping pin writes", () => {
  // Pin, unpin, and reorder writes don't overlap: a new one is refused while
  // another is saving, so each rollback and reconcile sees only its own change.
  function setup(pinValue: string | undefined) {
    const resolvers: ((r: Response) => void)[] = [];
    fetchMock.mockImplementation(
      () =>
        new Promise<Response>((resolve) => {
          resolvers.push(resolve);
        }),
    );
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    const row = conversation({
      id: "conv_c",
      labels: pinValue === undefined ? {} : { [PINNED_LABEL_KEY]: pinValue },
    });
    queryClient.setQueryData(["conversations", "", false], infinitePage([row]));
    queryClient.setQueryData<PinnedConversationsResult>(PINNED_CONVERSATIONS_KEY, {
      conversations: pinValue === undefined ? [] : [row],
      filterHonored: true,
    });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(
      () => ({ toggle: useTogglePinnedConversation(), reorder: useReorderPinnedConversations() }),
      { wrapper },
    );
    const state = () => ({
      list: queryClient
        .getQueryData<ConversationsInfiniteData>(["conversations", "", false])
        ?.pages.flatMap((p) => p.data)
        .find((c) => c.id === "conv_c")?.labels?.[PINNED_LABEL_KEY],
      pinned: queryClient
        .getQueryData<PinnedConversationsResult>(PINNED_CONVERSATIONS_KEY)
        ?.conversations.find((c) => c.id === "conv_c")?.labels?.[PINNED_LABEL_KEY],
    });
    const respond = async (index: number, value: string | null) => {
      await waitFor(() => expect(resolvers.length).toBeGreaterThan(index));
      resolvers[index](
        value === null
          ? mockResponse({}, { ok: false, status: 500 })
          : mockResponse({
              id: "conv_c",
              object: "conversation",
              labels: { [PINNED_LABEL_KEY]: value },
            }),
      );
    };
    return { queryClient, result, state, respond };
  }

  it("refuses a second drag while the first is saving", async () => {
    const { queryClient, result, state, respond } = setup("3000");

    act(() => result.current.reorder.mutate([{ id: "conv_c", pinnedAt: 1500 }]));
    act(() => result.current.reorder.mutate([{ id: "conv_c", pinnedAt: 999 }]));
    expect(state()).toEqual({ list: "1500", pinned: "1500" });

    await respond(0, "1500");
    await waitFor(() => expect(queryClient.isMutating()).toBe(0));
    expect(fetchMock).toHaveBeenCalledOnce();
    expect(state()).toEqual({ list: "1500", pinned: "1500" });
  });

  it.each([
    ["resolves", "999", "999"],
    ["rejects", null, "3000"],
  ] as const)(
    "refuses an unpin while a reorder is saving, then the reorder %s",
    async (_outcome, response, expected) => {
      const { result, state, respond } = setup("3000");
      const toasts: string[] = [];
      const onToast = (e: Event) => {
        toasts.push(String((e as CustomEvent<{ content: unknown }>).detail.content));
      };
      window.addEventListener("omnigent:toast", onToast);

      act(() => result.current.reorder.mutate([{ id: "conv_c", pinnedAt: 999 }]));
      act(() => result.current.toggle.mutate({ id: "conv_c", pinned: false }));
      expect(state()).toEqual({ list: "999", pinned: "999" });

      await respond(0, response);
      await waitFor(() => expect(result.current.reorder.isSuccess).toBe(true));
      expect(fetchMock).toHaveBeenCalledOnce();
      expect(state()).toEqual({ list: expected, pinned: expected });
      // The refusal explains itself once; it isn't also reported as a failed unpin.
      expect(toasts).toContain("Still saving your pins. Try again in a moment.");
      expect(toasts).not.toContain("Couldn't unpin the session.");
      window.removeEventListener("omnigent:toast", onToast);
    },
  );

  it.each([
    ["lands", "5000", { list: "5000", pinned: "5000" }],
    ["fails", null, { list: undefined, pinned: undefined }],
  ] as const)(
    "refuses a drag while a pin is saving, then the pin %s",
    async (_outcome, response, expected) => {
      const { result, state, respond } = setup(undefined);

      act(() => result.current.toggle.mutate({ id: "conv_c", pinned: true, pinnedAt: 5000 }));
      act(() => result.current.reorder.mutate([{ id: "conv_c", pinnedAt: 999 }]));
      expect(state()).toEqual({ list: "5000", pinned: "5000" });

      await respond(0, response);
      await waitFor(() =>
        expect(result.current.toggle.isSuccess || result.current.toggle.isError).toBe(true),
      );
      expect(fetchMock).toHaveBeenCalledOnce();
      // A failed pin leaves no ghost: it's out of the pinned section and labels.
      expect(state()).toEqual(expected);
    },
  );
});

it.each(["pin", "reorder"])("refreshes every family list after a %s", async (action) => {
  const family = { id: "family", representative_id: "conv_a", pinned: true, pinned_at: "1000" };
  const row = conversation({ id: "conv_a", labels: { [PINNED_LABEL_KEY]: "1000" }, family });
  const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
  const listKeys = [
    ["conversations", "", false],
    ["project-sessions", "Project", "updated_at", false],
  ];
  for (const key of listKeys) queryClient.setQueryData(key, infinitePage([row]));
  queryClient.setQueryData(PINNED_CONVERSATIONS_KEY, { conversations: [row], filterHonored: true });
  const wrapper = ({ children }: { children: ReactNode }) =>
    createElement(QueryClientProvider, { client: queryClient }, children);
  const { result } = renderHook(
    () => ({ toggle: useTogglePinnedConversation(), reorder: useReorderPinnedConversations() }),
    { wrapper },
  );
  fetchMock.mockResolvedValueOnce(
    mockResponse({
      ...row,
      labels: { [PINNED_LABEL_KEY]: "2000" },
      family: { ...family, pinned_at: "2000" },
    }),
  );
  await act(async () => {
    if (action === "pin") await result.current.toggle.mutateAsync({ id: row.id, pinned: true });
    else await result.current.reorder.mutateAsync([{ id: row.id, pinnedAt: 2000 }]);
  });
  for (const key of [...listKeys, PINNED_CONVERSATIONS_KEY]) {
    expect(queryClient.getQueryState(key)?.isInvalidated).toBe(true);
  }
});

describe("useTogglePinnedConversation failure rollback", () => {
  it.each([
    ["unpin", "3000", false, "Couldn't unpin the session."],
    ["pin", undefined, true, "Couldn't pin the session."],
  ] as const)(
    "a failed %s rolls back only the pin key, keeping labels changed meanwhile",
    async (_action, pinValue, pinned, message) => {
      const toasts: string[] = [];
      const onToast = (e: Event) => {
        toasts.push(String((e as CustomEvent<{ content: unknown }>).detail.content));
      };
      window.addEventListener("omnigent:toast", onToast);
      let rejectPatch!: (r: Response) => void;
      fetchMock.mockImplementationOnce(
        () =>
          new Promise<Response>((resolve) => {
            rejectPatch = resolve;
          }),
      );
      const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
      const labels = () => ({
        ...(pinValue === undefined ? {} : { [PINNED_LABEL_KEY]: pinValue }),
      });
      const row = conversation({
        id: "conv_x",
        updated_at: 150,
        project_id: "A",
        labels: labels(),
      });
      queryClient.setQueryData(["conversations", "", false], infinitePage([row]));
      queryClient.setQueryData<PinnedConversationsResult>(PINNED_CONVERSATIONS_KEY, {
        conversations: [
          ...(pinValue === undefined ? [] : [row]),
          conversation({ id: "pinned_only", labels: { [PINNED_LABEL_KEY]: "2000" } }),
        ],
        filterHonored: true,
      });
      const wrapper = ({ children }: { children: ReactNode }) =>
        createElement(QueryClientProvider, { client: queryClient }, children);
      const { result } = renderHook(
        () => ({
          pin: useTogglePinnedConversation(),
          mute: useSetConversationMuted(),
        }),
        { wrapper },
      );
      const listLabels = () =>
        queryClient
          .getQueryData<ConversationsInfiniteData>(["conversations", "", false])
          ?.pages.flatMap((p) => p.data)
          .find((c) => c.id === "conv_x")?.labels;

      act(() => result.current.pin.mutate({ id: "conv_x", pinned }));
      await waitFor(() => expect(fetchMock).toHaveBeenCalledOnce());
      // A project move lands while the pin PATCH is pending.
      queryClient.setQueryData<ConversationsInfiniteData>(["conversations", "", false], (old) =>
        old
          ? {
              ...old,
              pages: old.pages.map((page) => ({
                ...page,
                data: page.data.map((c) =>
                  c.id === "conv_x" ? { ...c, project_id: "B", labels: { ...c.labels } } : c,
                ),
              })),
            }
          : old,
      );

      fetchMock.mockResolvedValueOnce(mockResponse({ labels: { [MUTED_LABEL_KEY]: "1" } }));
      await act(async () => {
        await result.current.mute.mutateAsync({ id: "pinned_only", muted: true });
      });
      rejectPatch(mockResponse({}, { ok: false, status: 500 }));
      await waitFor(() => expect(result.current.pin.isError).toBe(true));

      // The move survives; only the pin key is rolled back.
      expect(
        queryClient
          .getQueryData<ConversationsInfiniteData>(["conversations", "", false])
          ?.pages.flatMap((page) => page.data)
          .find((item) => item.id === "conv_x")?.project_id,
      ).toBe("B");
      expect(listLabels()).toEqual(labels());
      const pinnedIds =
        queryClient
          .getQueryData<PinnedConversationsResult>(PINNED_CONVERSATIONS_KEY)
          ?.conversations.map((c) => c.id) ?? [];
      expect(pinnedIds).toEqual(
        pinValue === undefined ? ["pinned_only"] : ["conv_x", "pinned_only"],
      );
      expect(
        queryClient
          .getQueryData<PinnedConversationsResult>(PINNED_CONVERSATIONS_KEY)
          ?.conversations.find((pin) => pin.id === "pinned_only")?.labels[MUTED_LABEL_KEY],
      ).toBe("1");
      // The row snapped back, so the user is told the write didn't save.
      expect(toasts).toEqual([message]);
      window.removeEventListener("omnigent:toast", onToast);
    },
  );
});

describe("useTogglePinnedConversation old-server fallback", () => {
  // When the server can't store pins (`filterHonored` is false — a pre-upgrade
  // server that ignores `?pinned=true`), a PATCH would persist a bare
  // `omnigent.pinned` key the upgraded server discards on read. So the toggle
  // must write localStorage instead, so the pin survives to migrate later.
  function seedOldServer(existingPinnedListItems: Conversation[] = []) {
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    queryClient.setQueryData<PinnedConversationsResult>(PINNED_CONVERSATIONS_KEY, {
      conversations: existingPinnedListItems,
      filterHonored: false,
    });
    queryClient.setQueryData(
      ["conversations", "", false],
      infinitePage([conversation({ id: "conv_x", updated_at: 150 })]),
    );
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const rendered = renderHook(() => useTogglePinnedConversation(), { wrapper });
    return { queryClient, rendered };
  }

  beforeEach(() => localStorage.clear());

  it("pins to localStorage and does NOT PATCH the server", async () => {
    const { queryClient, rendered } = seedOldServer();

    rendered.result.current.mutate({ id: "conv_x", pinned: true });
    await waitFor(() => expect(rendered.result.current.isSuccess).toBe(true));

    // No network write — a PATCH would be stored under a bare key the upgraded
    // server drops.
    expect(fetchMock).not.toHaveBeenCalled();
    // Persisted to the legacy localStorage key so the migration picks it up.
    expect(JSON.parse(localStorage.getItem(PINNED_CONVERSATION_IDS_STORAGE_KEY) ?? "[]")).toEqual([
      "conv_x",
    ]);
    // Optimistic cache patch still moved the row into the Pinned section.
    const pinned = queryClient.getQueryData<PinnedConversationsResult>(PINNED_CONVERSATIONS_KEY);
    expect(pinned!.conversations.map((c) => c.id)).toContain("conv_x");
    // The fallback must not flip the flag — the server still can't store pins.
    expect(pinned!.filterHonored).toBe(false);
  });

  it("unpins by removing the id from localStorage", async () => {
    localStorage.setItem(PINNED_CONVERSATION_IDS_STORAGE_KEY, JSON.stringify(["conv_x"]));
    const { queryClient, rendered } = seedOldServer([
      conversation({ id: "conv_x", updated_at: 150 }),
    ]);

    rendered.result.current.mutate({ id: "conv_x", pinned: false });
    await waitFor(() => expect(rendered.result.current.isSuccess).toBe(true));

    expect(fetchMock).not.toHaveBeenCalled();
    expect(localStorage.getItem(PINNED_CONVERSATION_IDS_STORAGE_KEY)).toBeNull();
    expect(
      queryClient.getQueryData<PinnedConversationsResult>(PINNED_CONVERSATIONS_KEY)?.conversations,
    ).toEqual([]);
  });

  it("PATCHes the server (no localStorage write) once the server can store pins", async () => {
    // filterHonored true → normal server path, localStorage untouched.
    fetchMock.mockResolvedValueOnce(
      mockResponse({ id: "conv_x", object: "conversation", labels: { [PINNED_LABEL_KEY]: "1" } }),
    );
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    queryClient.setQueryData<PinnedConversationsResult>(PINNED_CONVERSATIONS_KEY, {
      conversations: [],
      filterHonored: true,
    });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const rendered = renderHook(() => useTogglePinnedConversation(), { wrapper });

    rendered.result.current.mutate({ id: "conv_x", pinned: true });
    await waitFor(() => expect(rendered.result.current.isSuccess).toBe(true));

    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect((fetchMock.mock.calls[0] as [string, RequestInit])[1].method).toBe("PATCH");
    expect(localStorage.getItem(PINNED_CONVERSATION_IDS_STORAGE_KEY)).toBeNull();
  });

  it("rolls back the optimistic pin when the local write fails (e.g. storage full)", async () => {
    // The fallback's localStorage write is the pin's ONLY persistence, so a
    // swallowed failure would report success while the pin vanishes on reload.
    // It must throw → reject the mutation → roll back the optimistic patch.
    const { queryClient, rendered } = seedOldServer();
    const setItemSpy = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("QuotaExceededError");
    });

    try {
      rendered.result.current.mutate({ id: "conv_x", pinned: true });
      await waitFor(() => expect(rendered.result.current.isError).toBe(true));

      // No network write, nothing persisted locally, and the optimistic row was
      // rolled back — the pinned section is empty again, honestly reflecting
      // that the pin didn't take.
      expect(fetchMock).not.toHaveBeenCalled();
      expect(
        queryClient.getQueryData<PinnedConversationsResult>(PINNED_CONVERSATIONS_KEY)
          ?.conversations,
      ).toEqual([]);
    } finally {
      setItemSpy.mockRestore();
    }
  });
});

describe("fetchPinnedConversations filter-honored detection", () => {
  // A pre-upgrade server ignores the unknown `?pinned=true` param and returns
  // an ordinary session page. Detecting that (filterHonored=false) is what
  // stops the sidebar's one-time migration from wiping local pins against an
  // old server. The new server returns only rows carrying `omnigent.pinned`.
  function pinnedRow(id: string): unknown {
    return {
      id,
      object: "conversation",
      title: id,
      created_at: 0,
      updated_at: 1,
      labels: { [PINNED_LABEL_KEY]: "1721760000000" },
    };
  }
  function plainRow(id: string): unknown {
    return { id, object: "conversation", title: id, created_at: 0, updated_at: 1, labels: {} };
  }

  it("reports honored when every returned row is actually pinned", async () => {
    fetchMock.mockResolvedValueOnce(
      mockResponse({ data: [pinnedRow("conv_a"), pinnedRow("conv_b")] }),
    );

    const result = await fetchPinnedConversations(false);

    expect(result.filterHonored).toBe(true);
    expect(result.conversations.map((c) => c.id)).toEqual(["conv_b", "conv_a"]);
  });

  it.each(["archive", "delete"] as const)(
    "follows pinned pages and reconciles family context on %s",
    async (operation) => {
      const family = { id: "family", representative_id: "a", pinned: true };
      const members = ["a", "b", "c"].map((id) => ({
        id,
        title: id,
        created_at: 0,
        updated_at: 1,
        labels: id === "a" ? { "omnigent.pinned": "1" } : {},
        family,
      }));
      fetchMock
        .mockResolvedValueOnce(mockResponse({ data: members, has_more: true, last_id: "b" }))
        .mockResolvedValueOnce(
          mockResponse({ data: [members[2], pinnedRow("old")], has_more: false, last_id: "old" }),
        );

      const result = await fetchPinnedConversations(false, 2);

      expect(result.conversations.map((row) => row.id)).toEqual(["old", "a", "c", "b"]);
      expect(result.filterHonored).toBe(true);
      expect(
        new URL(String(fetchMock.mock.calls[1][0]), "http://test").searchParams.get("after"),
      ).toBe("b");
      const client = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
      client.setQueryData(PINNED_CONVERSATIONS_KEY, result);
      const invalidate = vi.spyOn(client, "invalidateQueries");
      const wrapper = ({ children }: { children: ReactNode }) =>
        createElement(QueryClientProvider, { client }, children);
      const hook = renderHook(
        () => ({ archive: useArchiveConversation(), remove: useStopAndDeleteConversation() }),
        { wrapper },
      );
      const mutate = () =>
        operation === "archive"
          ? hook.result.current.archive.mutateAsync({ id: "b", archived: true })
          : hook.result.current.remove.mutateAsync({ id: "b" });
      fetchMock.mockResolvedValue(mockResponse({}, { ok: false, status: 500 }));
      await act(async () => {
        await expect(mutate()).rejects.toThrow();
      });
      expect(client.getQueryData(PINNED_CONVERSATIONS_KEY)).toEqual(result);
      fetchMock.mockResolvedValue(mockResponse({ id: "b", archived: true, deleted: true }));
      await act(async () => {
        await mutate();
      });
      expect(
        client
          .getQueryData<PinnedConversationsResult>(PINNED_CONVERSATIONS_KEY)
          ?.conversations.map((item) => item.id),
      ).toEqual(["old", "a", "c"]);
      expect(invalidate).toHaveBeenCalledWith({ queryKey: PINNED_CONVERSATIONS_KEY });
    },
  );

  it("fails with the response's status and Retry-After so the retry policy can read them", async () => {
    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify({ error: { code: "rate_limited", message: "slow down" } }), {
        status: 429,
        headers: { "Content-Type": "application/json", "Retry-After": "20" },
      }),
    );

    const failure = await fetchPinnedConversations(false).catch((error: unknown) => error);

    expect(failure).toBeInstanceOf(ApiError);
    expect(failure).toMatchObject({ status: 429, retryAfterMs: 20_000 });
  });

  it("does not retry a pinned-list client error", async () => {
    fetchMock.mockResolvedValue(
      new Response(JSON.stringify({ error: { code: "forbidden", message: "no" } }), {
        status: 403,
        headers: { "Content-Type": "application/json" },
      }),
    );
    const queryClient = new QueryClient();
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);

    const { result } = renderHook(() => usePinnedConversations(false), { wrapper });

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("reports honored for an empty page (a user with no pins)", async () => {
    fetchMock.mockResolvedValueOnce(mockResponse({ data: [] }));

    const result = await fetchPinnedConversations(false);

    expect(result.filterHonored).toBe(true);
    expect(result.conversations).toEqual([]);
  });

  it("reports NOT honored and drops unpinned rows when an old server ignores the filter", async () => {
    // Old server: returns the normal first page — none carry the pin label.
    fetchMock.mockResolvedValueOnce(
      mockResponse({ data: [plainRow("conv_a"), plainRow("conv_b")] }),
    );

    const result = await fetchPinnedConversations(false);

    expect(result.filterHonored).toBe(false);
    // Never surface unpinned rows as pinned.
    expect(result.conversations).toEqual([]);
  });

  it("reports NOT honored on a mixed page (some rows lack the pin label)", async () => {
    fetchMock.mockResolvedValueOnce(
      mockResponse({ data: [pinnedRow("conv_a"), plainRow("conv_b")] }),
    );

    const result = await fetchPinnedConversations(false);

    expect(result.filterHonored).toBe(false);
    expect(result.conversations.map((c) => c.id)).toEqual(["conv_a"]);
  });
});

describe("fetchPinnedConversations partial results", () => {
  // One slow or failed scope must not hide the other scope's pins: the
  // Mine and Shared requests settle independently, a failed scope is never
  // reported as an empty pin list, and the result says it is partial so the
  // destructive localStorage migration stays inert.
  function pinnedRow(id: string): unknown {
    return {
      id,
      object: "conversation",
      title: id,
      created_at: 0,
      updated_at: 1,
      labels: { [PINNED_LABEL_KEY]: "1721760000000" },
    };
  }

  function plainRow(id: string): unknown {
    return { id, object: "conversation", title: id, created_at: 0, updated_at: 1, labels: {} };
  }

  it("keeps the shared pins when the mine scope fails", async () => {
    fetchMock
      .mockResolvedValueOnce(mockResponse({}, { ok: false, status: 500 }))
      .mockResolvedValueOnce(mockResponse({ data: [pinnedRow("conv_s")] }));

    const result = await fetchPinnedConversations();

    expect(result.conversations.map((c) => c.id)).toEqual(["conv_s"]);
    expect(result.partial).toBe(true);
    // `filterHonored` is a capability question answered by the scopes that
    // responded; completeness travels in `partial` instead. A failed scope is
    // never reported as an old server.
    expect(result.filterHonored).toBe(true);
    expect(result.filterHonoredByScope).toEqual({ mine: true, shared: true });
  });

  it("keeps the mine pins when the shared scope fails", async () => {
    fetchMock
      .mockResolvedValueOnce(mockResponse({ data: [pinnedRow("conv_a")] }))
      .mockResolvedValueOnce(mockResponse({}, { ok: false, status: 503 }));

    const result = await fetchPinnedConversations();

    expect(result.conversations.map((c) => c.id)).toEqual(["conv_a"]);
    expect(result.partial).toBe(true);
    expect(result.filterHonored).toBe(true);
    expect(result.filterHonoredByScope).toEqual({ mine: true, shared: true });
  });

  it("reports NOT honored when a scope that answered is an old server", async () => {
    // The mine scope answered with an unfiltered page — an old server — while
    // the shared scope failed. The capability signal from the scope that DID
    // answer must still gate the migration.
    fetchMock
      .mockResolvedValueOnce(mockResponse({ data: [plainRow("conv_a")] }))
      .mockResolvedValueOnce(mockResponse({}, { ok: false, status: 500 }));

    const result = await fetchPinnedConversations();

    expect(result.partial).toBe(true);
    expect(result.filterHonored).toBe(false);
    expect(result.filterHonoredByScope).toEqual({ mine: false, shared: true });
  });

  it("does not mark a fully successful result partial", async () => {
    fetchMock
      .mockResolvedValueOnce(mockResponse({ data: [pinnedRow("conv_a")] }))
      .mockResolvedValueOnce(mockResponse({ data: [pinnedRow("conv_s")] }));

    const result = await fetchPinnedConversations();

    expect(result.conversations.map((c) => c.id).sort()).toEqual(["conv_a", "conv_s"]);
    expect(result.partial).toBeUndefined();
    expect(result.filterHonored).toBe(true);
    expect(result.filterHonoredByScope).toEqual({ mine: true, shared: true });
  });

  it("rejects when every requested scope fails", async () => {
    fetchMock
      .mockResolvedValueOnce(mockResponse({}, { ok: false, status: 500 }))
      .mockResolvedValueOnce(mockResponse({}, { ok: false, status: 500 }));

    const failure = await fetchPinnedConversations().catch((error: unknown) => error);

    expect(failure).toBeInstanceOf(ApiError);
  });

  it("keeps refetching while the result is partial, and stops when complete", async () => {
    // The partial result is a success, so the retry policy never runs for the
    // failed scope; the query's refetch interval is what brings the missing
    // scope's pins in.
    fetchMock
      .mockResolvedValueOnce(mockResponse({ data: [pinnedRow("conv_a")] }))
      .mockResolvedValueOnce(mockResponse({}, { ok: false, status: 503 }))
      // The hook's own load below re-fetches both scopes successfully.
      .mockResolvedValue(mockResponse({ data: [pinnedRow("conv_a")] }));

    const result = await fetchPinnedConversations();

    const queryClient = new QueryClient();
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result: hook } = renderHook(() => usePinnedConversations(), { wrapper });
    try {
      await waitFor(() => expect(hook.current.isSuccess).toBe(true));
      const query = queryClient.getQueryCache().find({ queryKey: PINNED_CONVERSATIONS_KEY });
      const refetchInterval = (query?.options as { refetchInterval?: unknown } | undefined)
        ?.refetchInterval as ((q: { state: { data?: unknown } }) => number | false) | undefined;
      expect(typeof refetchInterval).toBe("function");
      expect(refetchInterval?.({ state: { data: result } })).toBe(5_000);
      expect(refetchInterval?.({ state: { data: { ...result, partial: undefined } } })).toBe(false);
    } finally {
      queryClient.clear();
    }
  });
});

describe("useStopSession invalidation", () => {
  it("invalidates the conversations list AND the per-session snapshot", async () => {
    // The endpoint answers POST /v1/sessions/{id}/events → {queued:false}.
    fetchMock.mockResolvedValueOnce(mockResponse({ queued: false }));
    const queryClient = new QueryClient({
      defaultOptions: { mutations: { retry: false } },
    });
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);

    const { result } = renderHook(() => useStopSession(), { wrapper });
    result.current.mutate("conv_x");
    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    // The list refresh keeps the sidebar badge current.
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["conversations"] });
    // The snapshot refresh is what keeps the header's Stop gate correct:
    // the header merges snapshot fields OVER the list row, so a snapshot
    // left stale at the pre-stop state would clobber the now-stopped
    // state. Dropping this invalidation reintroduces the bug where the
    // header lagged (Stop lingering).
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["session", "conv_x"] });
  });
});

describe("useBulkArchiveConversations", () => {
  it("doesn't count a row an Undo superseded while its archive waited out a 429 as failed", async () => {
    resetRateLimitWindowForTests();
    const random = vi.spyOn(Math, "random").mockReturnValue(0);
    onTestFinished(() => {
      random.mockRestore();
      resetRateLimitWindowForTests();
    });
    const writes: boolean[] = [];
    fetchMock.mockReset();
    fetchMock.mockImplementation((_input: RequestInfo | URL, init?: RequestInit) => {
      if (init?.method !== "PATCH")
        return Promise.resolve(mockResponse({ object: "list", data: [] }));
      const { archived } = JSON.parse(String(init.body)) as { archived: boolean };
      writes.push(archived);
      return Promise.resolve(
        writes.length === 1
          ? mockResponse(
              { error: { code: "rate_limited", message: "slow down" } },
              { ok: false, status: 429 },
            )
          : mockResponse({
              id: "conv_a",
              object: "conversation",
              title: "A",
              created_at: 0,
              updated_at: 20,
              labels: {},
              archived,
            }),
      );
    });
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    const row = {
      id: "conv_a",
      object: "conversation",
      title: "A",
      created_at: 0,
      updated_at: 10,
      labels: {},
      archived: false,
    } as unknown as Conversation;
    // The open session's row, outside the loaded list pages.
    queryClient.setQueryData(["conversation-backfill", "conv_a"], row);
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const bulk = renderHook(() => useBulkArchiveConversations(), { wrapper });

    bulk.result.current.mutate({ ids: ["conv_a"], archived: true });
    await waitFor(() => expect(writes).toEqual([true]));
    // The toast's Undo, while that row's archive waits to retry.
    await act(() => undoArchiveConversations(queryClient, [row]));
    await waitFor(() => expect(bulk.result.current.isPending).toBe(false));

    expect(bulk.result.current.isError).toBe(false);
    expect(writes).toEqual([true, false]);
    // The bulk archive's success leaves the Undo's row unarchived.
    expect(
      queryClient.getQueryData<Conversation>(["conversation-backfill", "conv_a"])?.archived,
    ).toBe(false);
    // ...and the keep-alive entry the Undo re-armed.
    expect(recentlyCreatedSessions.has("conv_a")).toBe(true);
  });

  it("doesn't report an Undo a newer archive superseded while it waited out a 429 as failed", async () => {
    resetRateLimitWindowForTests();
    const random = vi.spyOn(Math, "random").mockReturnValue(0);
    onTestFinished(() => {
      random.mockRestore();
      resetRateLimitWindowForTests();
    });
    const writes: boolean[] = [];
    fetchMock.mockReset();
    fetchMock.mockImplementation((_input: RequestInfo | URL, init?: RequestInit) => {
      if (init?.method !== "PATCH")
        return Promise.resolve(mockResponse({ object: "list", data: [] }));
      const { archived } = JSON.parse(String(init.body)) as { archived: boolean };
      writes.push(archived);
      return Promise.resolve(
        writes.length === 1
          ? mockResponse(
              { error: { code: "rate_limited", message: "slow down" } },
              { ok: false, status: 429 },
            )
          : mockResponse({
              id: "conv_a",
              object: "conversation",
              title: "A",
              created_at: 0,
              updated_at: 20,
              labels: {},
              archived,
            }),
      );
    });
    const toasts: string[] = [];
    const onToast = (e: Event) =>
      toasts.push(String((e as CustomEvent<{ content: unknown }>).detail.content));
    window.addEventListener("omnigent:toast", onToast);
    onTestFinished(() => window.removeEventListener("omnigent:toast", onToast));
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    const row = {
      id: "conv_a",
      object: "conversation",
      title: "A",
      created_at: 0,
      updated_at: 10,
      labels: {},
      archived: true,
    } as unknown as Conversation;
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const single = renderHook(() => useArchiveConversation(), { wrapper });

    // The toast's Undo is refused and waits to retry.
    const undo = undoArchiveConversations(queryClient, [row]);
    await waitFor(() => expect(writes).toEqual([false]));
    // The user archives the restored row again meanwhile.
    single.result.current.mutate({ id: "conv_a", archived: true });
    await waitFor(() => expect(single.result.current.isSuccess).toBe(true));
    await act(() => undo);

    expect(writes).toEqual([false, true]);
    expect(toasts).toEqual([]);
  });

  function renderBulkArchiveHook() {
    const queryClient = new QueryClient({
      defaultOptions: { mutations: { retry: false } },
    });
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const rendered = renderHook(() => useBulkArchiveConversations(), { wrapper });
    return { queryClient, invalidateSpy, rendered };
  }

  it("PATCHes each session and refreshes projects (not conversations) on success", async () => {
    fetchMock
      .mockResolvedValueOnce(
        mockResponse({
          id: "conv_a",
          object: "conversation",
          title: "A",
          created_at: 0,
          updated_at: 10,
          labels: {},
        }),
      )
      .mockResolvedValueOnce(
        mockResponse({
          id: "conv_b",
          object: "conversation",
          title: "B",
          created_at: 0,
          updated_at: 11,
          labels: {},
        }),
      );

    const { invalidateSpy, rendered } = renderBulkArchiveHook();
    rendered.result.current.mutate({ ids: ["conv_a", "conv_b"], archived: true });
    await waitFor(() => expect(rendered.result.current.isSuccess).toBe(true));

    expect(fetchMock).toHaveBeenCalledTimes(2);
    for (const [, init] of fetchMock.mock.calls as [string, RequestInit][]) {
      expect(init.method).toBe("PATCH");
      expect(JSON.parse(init.body as string)).toEqual({ archived: true });
    }
    // Rows leave the sidebar via the optimistic overlay, so success refreshes
    // only the DB-direct project caches — refetching ["conversations"] here
    // would race the search-index reindex and bounce the rows back.
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["projects"] });
    expect(invalidateSpy).not.toHaveBeenCalledWith({ queryKey: ["conversations"] });
  });

  it("throws with failed ids when some archives fail", async () => {
    fetchMock
      .mockResolvedValueOnce(
        mockResponse({
          id: "conv_a",
          object: "conversation",
          title: "A",
          created_at: 0,
          updated_at: 10,
          labels: {},
        }),
      )
      .mockResolvedValueOnce(mockResponse({}, { ok: false, status: 500 }));

    const { rendered } = renderBulkArchiveHook();
    rendered.result.current.mutate({ ids: ["conv_a", "conv_b"], archived: true });
    await waitFor(() => expect(rendered.result.current.isError).toBe(true));

    expect(rendered.result.current.error).toBeInstanceOf(Error);
    expect(rendered.result.current.error).toMatchObject({
      message: "Failed to archive 1 of 2 conversations",
      failed: ["conv_b"],
      succeeded: [],
      total: 2,
    });
  });

  it("keeps successful archives and reverts only failed ids on partial failure", async () => {
    // conv_a archives OK; conv_b fails.
    fetchMock.mockImplementation((url: string) =>
      Promise.resolve(
        url.endsWith("/conv_a")
          ? mockResponse({
              id: "conv_a",
              object: "conversation",
              title: "A",
              created_at: 0,
              updated_at: 10,
              labels: {},
            })
          : mockResponse({}, { ok: false, status: 500 }),
      ),
    );
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    const key = ["conversations", "", true];
    queryClient.setQueryData(key, {
      pages: [
        {
          data: [
            {
              id: "conv_a",
              object: "conversation",
              title: "A",
              created_at: 0,
              updated_at: 0,
              labels: {},
              permission_level: null,
              status: "idle",
              archived: false,
            },
            {
              id: "conv_b",
              object: "conversation",
              title: "B",
              created_at: 0,
              updated_at: 0,
              labels: {},
              permission_level: null,
              status: "idle",
              archived: false,
            },
          ],
          first_id: "conv_a",
          last_id: "conv_b",
          has_more: false,
        },
      ],
      pageParams: [undefined],
    });
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => useBulkArchiveConversations(), { wrapper });

    result.current.mutate({ ids: ["conv_a", "conv_b"], archived: true });
    await waitFor(() => expect(result.current.isError).toBe(true));

    // The successful archive stays archived; only the failed one reverts — and
    // neither is resurrected by a ["conversations"] refetch. That refetch off
    // the lagging search index is exactly what would have brought conv_a back
    // as archived:false, the regression this snapshot-scoped reconcile guards.
    const rows = (
      queryClient.getQueryData(key) as {
        pages: { data: { id: string; archived?: boolean }[] }[];
      }
    ).pages[0].data;
    const archivedById = Object.fromEntries(rows.map((r) => [r.id, r.archived]));
    expect(archivedById).toEqual({ conv_a: true, conv_b: false });
    expect(invalidateSpy).not.toHaveBeenCalledWith({ queryKey: ["conversations"] });
  });
});

describe("useBulkDeleteConversations", () => {
  function renderBulkDeleteHook() {
    const queryClient = new QueryClient({
      defaultOptions: { mutations: { retry: false } },
    });
    queryClient.setQueryData(
      ["conversations", "", false],
      infinitePage([
        conversation({ id: "conv_a" }),
        conversation({ id: "conv_b" }),
        conversation({ id: "conv_keep" }),
      ]),
    );
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const rendered = renderHook(() => useBulkDeleteConversations(), { wrapper });
    return { queryClient, rendered };
  }

  it("stops and deletes each session, then removes them from cache", async () => {
    // For each id: stop (POST) then delete (DELETE) = 4 calls for 2 ids.
    fetchMock
      .mockResolvedValueOnce(mockResponse({ queued: false })) // stop conv_a
      .mockResolvedValueOnce(mockResponse({ deleted: true })) // delete conv_a
      .mockResolvedValueOnce(mockResponse({ queued: false })) // stop conv_b
      .mockResolvedValueOnce(mockResponse({ deleted: true })); // delete conv_b

    const { queryClient, rendered } = renderBulkDeleteHook();
    rendered.result.current.mutate({ ids: ["conv_a", "conv_b"] });
    await waitFor(() => expect(rendered.result.current.isSuccess).toBe(true));

    const data = queryClient.getQueryData<ConversationsInfiniteData>(["conversations", "", false]);
    expect(data!.pages[0].data.map((c) => c.id)).toEqual(["conv_keep"]);
  });

  it("appends ?delete_branch=true only for ids in deleteBranchIds", async () => {
    // conv_a opts into branch cleanup, conv_b does not.
    fetchMock
      .mockResolvedValueOnce(mockResponse({ queued: false })) // stop conv_a
      .mockResolvedValueOnce(mockResponse({ deleted: true })) // delete conv_a
      .mockResolvedValueOnce(mockResponse({ queued: false })) // stop conv_b
      .mockResolvedValueOnce(mockResponse({ deleted: true })); // delete conv_b

    const { rendered } = renderBulkDeleteHook();
    rendered.result.current.mutate({
      ids: ["conv_a", "conv_b"],
      deleteBranchIds: new Set(["conv_a"]),
    });
    await waitFor(() => expect(rendered.result.current.isSuccess).toBe(true));

    // Each session deletes independently, so the per-session flag must ride
    // only on the DELETE for the id the user ticked.
    const deleteUrls = fetchMock.mock.calls
      .map((call) => call[0] as string)
      .filter((url) => url.startsWith("/v1/sessions/conv_") && !url.includes("/events"));
    expect(deleteUrls).toContain("/v1/sessions/conv_a?delete_branch=true");
    expect(deleteUrls).toContain("/v1/sessions/conv_b");
    expect(deleteUrls).not.toContain("/v1/sessions/conv_b?delete_branch=true");
  });

  it("evicts succeeded ids from cache even when some deletes fail", async () => {
    // conv_a succeeds (stop+delete), conv_b fails on delete.
    fetchMock
      .mockResolvedValueOnce(mockResponse({ queued: false })) // stop conv_a
      .mockResolvedValueOnce(mockResponse({ deleted: true })) // delete conv_a
      .mockResolvedValueOnce(mockResponse({ queued: false })) // stop conv_b
      .mockResolvedValueOnce(mockResponse({}, { ok: false, status: 500 })); // delete conv_b fails

    const { queryClient, rendered } = renderBulkDeleteHook();
    rendered.result.current.mutate({ ids: ["conv_a", "conv_b"] });
    await waitFor(() => expect(rendered.result.current.isError).toBe(true));

    // conv_a was successfully deleted and should be evicted; conv_b stays.
    const data = queryClient.getQueryData<ConversationsInfiniteData>(["conversations", "", false]);
    const ids = data!.pages[0].data.map((c) => c.id);
    expect(ids).not.toContain("conv_a");
    expect(ids).toContain("conv_b");
    expect(ids).toContain("conv_keep");
    expect(rendered.result.current.error).toBeInstanceOf(Error);
    expect(rendered.result.current.error).toMatchObject({
      message: "Failed to delete 1 of 2 conversations",
      failed: ["conv_b"],
      succeeded: ["conv_a"],
      total: 2,
    });
  });
});

describe("useBulkStopSessions", () => {
  function renderBulkStopHook() {
    const queryClient = new QueryClient({
      defaultOptions: { mutations: { retry: false } },
    });
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const rendered = renderHook(() => useBulkStopSessions(), { wrapper });
    return { invalidateSpy, rendered };
  }

  it("POSTs stop_session for each id and invalidates the list", async () => {
    fetchMock
      .mockResolvedValueOnce(mockResponse({ queued: false }))
      .mockResolvedValueOnce(mockResponse({ queued: false }));

    const { invalidateSpy, rendered } = renderBulkStopHook();
    rendered.result.current.mutate(["conv_a", "conv_b"]);
    await waitFor(() => expect(rendered.result.current.isSuccess).toBe(true));

    expect(fetchMock).toHaveBeenCalledTimes(2);
    for (const [url, init] of fetchMock.mock.calls as [string, RequestInit][]) {
      expect(url).toMatch(/\/v1\/sessions\/conv_[ab]\/events$/);
      expect(init.method).toBe("POST");
      expect(JSON.parse(init.body as string)).toEqual({ type: "stop_session", data: {} });
    }
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["conversations"] });
  });

  it("throws with failed ids when some stops fail", async () => {
    fetchMock
      .mockResolvedValueOnce(mockResponse({ queued: false }))
      .mockResolvedValueOnce(mockResponse({}, { ok: false, status: 503 }));

    const { rendered } = renderBulkStopHook();
    rendered.result.current.mutate(["conv_a", "conv_b"]);
    await waitFor(() => expect(rendered.result.current.isError).toBe(true));

    expect(rendered.result.current.error).toBeInstanceOf(Error);
    expect(rendered.result.current.error).toMatchObject({
      message: "Failed to stop 1 of 2 conversations",
      failed: ["conv_b"],
      succeeded: ["conv_a"],
      total: 2,
    });
  });
});

describe("useProjects", () => {
  it("returns first-class projects and filters older-server rows without ids", async () => {
    const projects = [
      { id: "p_x", name: "Customer X" },
      { id: "Sprint 42", name: "Sprint 42" },
    ];
    fetchMock.mockResolvedValueOnce(
      mockResponse([...projects, { id: null, name: "Retired folder" }]),
    );

    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => useProjects(), { wrapper });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(fetchMock.mock.calls[0][0]).toBe("/v1/sessions/projects");
    expect(result.current.data).toEqual(projects);
  });

  it("throws on non-2xx", async () => {
    fetchMock.mockResolvedValueOnce(mockResponse({}, { ok: false, status: 500 }));
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => useProjects(), { wrapper });

    await waitFor(() => expect(result.current.isError).toBe(true));
  });

  it("refetches on its own, so a project created without a push to this tab still appears", async () => {
    vi.useFakeTimers();
    onTestFinished(() => {
      vi.useRealTimers();
    });
    const before = [{ id: "p_x", name: "Customer X" }];
    const after = [...before, { id: "p_y", name: "Created elsewhere" }];
    fetchMock
      .mockResolvedValueOnce(mockResponse(before))
      .mockResolvedValueOnce(mockResponse(after));
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => useProjects(), { wrapper });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10);
    });
    expect(result.current.data).toEqual(before);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(PROJECTS_REFETCH_INTERVAL_MS);
    });

    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(result.current.data).toEqual(after);
  });
});

describe("useUpdateProjectConfig cache seeding", () => {
  it("seeds the fresh config + upserts the projects list on success (no stale read)", async () => {
    // The composer prefill settles once from the cache, so a save must write
    // the fresh value in — not merely invalidate — or the next visit within the
    // staleTime window reads the old config and drops the just-saved defaults.
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    queryClient.setQueryData(["projects"], [{ id: "p_new", name: "Work" }]);
    queryClient.setQueryData(["project-config", "p_new"], {});
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    fetchMock.mockResolvedValueOnce(
      mockResponse({ id: "p_new", name: "Work", config: { agent_id: "ag_x", muted: true } }),
    );

    const { result } = renderHook(() => useUpdateProjectConfig(), { wrapper });
    result.current.mutate({ id: "p_new", name: "Work", config: { agent_id: "ag_x", muted: true } });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    // The config cache holds the fresh value keyed by the NEW id.
    expect(queryClient.getQueryData(["project-config", "p_new"])).toEqual({
      agent_id: "ag_x",
      muted: true,
    });
    // The cached project reflects its newly saved mute setting.
    expect(queryClient.getQueryData(["projects"])).toEqual([
      { id: "p_new", name: "Work", muted: true },
    ]);
  });
});

describe("useSyncMutedProjects", () => {
  it("mirrors the viewer's muted projects into the mute store as the projects query changes", async () => {
    const viewer = vi.spyOn(identity, "getCurrentUserId").mockReturnValue("me");
    onTestFinished(() => viewer.mockRestore());
    let reply: unknown = [
      { id: "p_factory", name: "Factory", muted: true },
      { id: "p_other", name: "Other", muted: false },
    ];
    fetchMock.mockImplementation(async (url: string) =>
      url === "/v1/sessions/projects"
        ? mockResponse(reply)
        : mockResponse({}, { ok: false, status: 404 }),
    );
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    renderHook(() => useSyncMutedProjects(), { wrapper });

    const mine = { id: "a", labels: {}, project_id: "p_factory", owner: "me" };
    await waitFor(() => expect(isConversationMuted(mine)).toBe(true));
    // Only the viewer's own sessions are filed in their projects.
    expect(isConversationMuted({ ...mine, owner: "alice" })).toBe(false);
    expect(isConversationMuted({ ...mine, project_id: "p_other" })).toBe(false);

    // An unmute saved elsewhere reaches the store on the next projects read.
    reply = [{ id: "p_factory", name: "Factory", muted: false }];
    await act(() => queryClient.refetchQueries({ queryKey: ["projects"] }));
    await waitFor(() => expect(isConversationMuted(mine)).toBe(false));
  });

  it("keeps the last list when the projects reply isn't one, instead of throwing at the app root", async () => {
    let reply: unknown = [{ id: "p_factory", name: "Factory", muted: true }];
    fetchMock.mockImplementation(async (url: string) =>
      url === "/v1/sessions/projects"
        ? mockResponse(reply)
        : mockResponse({}, { ok: false, status: 404 }),
    );
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(
      () => {
        useSyncMutedProjects();
        return useProjects().data;
      },
      { wrapper },
    );
    const filed = { id: "a", labels: {}, project_id: "p_factory" };
    await waitFor(() => expect(isConversationMuted(filed)).toBe(true));

    reply = { error: "unexpected" };
    await act(() => queryClient.refetchQueries({ queryKey: ["projects"] }));
    await waitFor(() => expect(result.current).toEqual({ error: "unexpected" }));
    expect(isConversationMuted(filed)).toBe(true);
  });
});

describe("useProjectConfig", () => {
  it("surfaces isError on a failed GET (so the dialog can block a clearing save)", async () => {
    fetchMock.mockResolvedValueOnce(mockResponse({}, { ok: false, status: 500 }));
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => useProjectConfig("p_1"), { wrapper });
    await waitFor(() => expect(result.current.isError).toBe(true));
  });
});

describe("useProjectSessions", () => {
  it("does not fetch while disabled (collapsed folder)", () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    renderHook(() => useProjectSessions("Sprint 42", false), { wrapper });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it.each([
    ["updated_at", false, ["project-sessions", "Sprint 42", "updated_at", false]],
    ["created_at", false, ["project-sessions", "Sprint 42", "created_at", false]],
    ["updated_at", true, ["project-sessions", "Sprint 42", "updated_at", true]],
    ["created_at", true, ["project-sessions", "Sprint 42", "created_at", true]],
  ] as const)(
    "fetches project sessions by %s (archived: %s)",
    async (sortBy, archived, expectedKey) => {
      fetchMock.mockResolvedValueOnce(
        mockResponse({
          data: [
            {
              id: "conv_a",
              object: "conversation",
              title: "A",
              created_at: 0,
              updated_at: 9,
              archived,
            },
          ],
          first_id: "conv_a",
          last_id: "conv_a",
          has_more: false,
        }),
      );
      const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      const wrapper = ({ children }: { children: ReactNode }) =>
        createElement(QueryClientProvider, { client: queryClient }, children);
      const { result } = renderHook(() => useProjectSessions("Sprint 42", true, sortBy, archived), {
        wrapper,
      });

      await waitFor(() => expect(result.current.isSuccess).toBe(true));
      const url = fetchMock.mock.calls[0][0] as string;
      expect(url).toContain("/v1/sessions?");
      expect(url).toContain("project=Sprint+42");
      expect(url).toContain("expand_families=true");
      expect(url).toContain("order=desc");
      expect(url).toContain(`sort_by=${sortBy}`);
      expect(url).toContain("limit=20");
      expect(url).toContain(`visibility=${archived ? "all" : "mine"}`);
      expect(new URL(url, "http://localhost").searchParams.get("include_archived")).toBe(
        archived ? "true" : null,
      );
      expect(queryClient.getQueryData(expectedKey)).toBeDefined();
      expect(result.current.data?.pages[0]?.data[0]?.id).toBe("conv_a");
    },
  );

  it("reaches first-class archives through old-server mixed and live-only pages", async () => {
    const live = (id: string) => conversation({ id, project_id: "p_sprint", archived: false });
    const archive = (id: string) => conversation({ id, project_id: "p_sprint", archived: true });
    const pages = [
      { ...infinitePage([live("live_1")]).pages[0], has_more: true },
      { ...infinitePage([archive("archived_1"), live("live_2")]).pages[0], has_more: true },
      { ...infinitePage([live("live_3")]).pages[0], has_more: true },
      { ...infinitePage([archive("archived_2")]).pages[0], has_more: true },
      infinitePage([live("live_4")]).pages[0],
    ];
    for (const page of pages) fetchMock.mockResolvedValueOnce(mockResponse(page));
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => useProjectSessions("Sprint 42", true, "updated_at", true), {
      wrapper,
    });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data!.pages[0].data.map((row) => row.id)).toEqual(["archived_1"]);
    // Keep the server cursor even when the final row in its page was filtered out.
    expect(result.current.data!.pages[0].last_id).toBe("live_2");
    await act(async () => {
      await result.current.fetchNextPage();
    });
    await waitFor(() => expect(result.current.data!.pages).toHaveLength(2));
    expect(result.current.data!.pages[1].data.map((row) => row.id)).toEqual(["archived_2"]);
    await act(async () => {
      await result.current.fetchNextPage();
    });
    await waitFor(() => expect(result.current.hasNextPage).toBe(false));
    expect(result.current.data!.pages[2].data).toEqual([]);
    const requests = fetchMock.mock.calls.map(
      ([url]) => new URL(url as string, "http://localhost").searchParams,
    );
    expect(requests.map((params) => params.get("after"))).toEqual([
      null,
      "live_1",
      "live_2",
      "live_3",
      "archived_2",
    ]);
    for (const params of requests) {
      expect(params.get("visibility")).toBe("all");
      expect(params.get("include_archived")).toBe("true");
      expect(params.get("project")).toBe("Sprint 42");
    }
  });
});

describe("fetchProjectSessionIds", () => {
  it("checks project membership across all accessible sessions, including archived", async () => {
    fetchMock.mockResolvedValueOnce(
      mockResponse({ data: [{ id: "conv_a" }, { id: "conv_b" }], has_more: false }),
    );

    await expect(fetchProjectSessionIds("Sprint 42")).resolves.toEqual(["conv_a", "conv_b"]);

    const params = new URL(String(fetchMock.mock.calls[0][0]), "http://localhost").searchParams;
    expect(Object.fromEntries(params)).toMatchObject({
      project: "Sprint 42",
      limit: "2",
      visibility: "all",
      include_archived: "true",
    });
  });
});

describe("useMoveToNest", () => {
  it.each([false, true])(
    "keeps membership stable until a move settles (detach=%s)",
    async (detach) => {
      const family = { id: "nest", representative_id: "head", pinned: false };
      const row = conversation({ id: "moved", family: detach ? family : null });
      const destination = detach
        ? null
        : conversation({ id: "head", family, project_id: "project" });
      const updated = {
        ...row,
        family: destination?.family ?? null,
        project_id: destination?.project_id ?? null,
      };
      let resolve!: (value: Response) => void;
      fetchMock.mockReturnValue(
        new Promise<Response>((done) => {
          resolve = done;
        }),
      );
      const queryClient = new QueryClient();
      const key = ["conversations", "", false];
      queryClient.setQueryData(key, infinitePage([row]));
      queryClient.setQueryData(
        ["projects"],
        [
          { id: "project", name: "Initial project" },
          { id: "confirmed", name: "Confirmed project" },
        ],
      );
      const folderKey = ["project-sessions", "Initial project", "created_at", false];
      queryClient.setQueryData(folderKey, infinitePage([]));
      let settle!: () => void;
      vi.spyOn(queryClient, "invalidateQueries").mockReturnValue(
        new Promise<void>((done) => {
          settle = done;
        }),
      );
      const wrapper = ({ children }: { children: ReactNode }) =>
        createElement(QueryClientProvider, { client: queryClient }, children);
      const { result } = renderHook(() => useMoveToNest(), { wrapper });
      result.current.mutate({ id: row.id, destination });
      await waitFor(() => expect(fetchMock).toHaveBeenCalledOnce());
      expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({
        nest_source_id: destination?.id ?? null,
      });
      expect(
        queryClient.getQueryData<ConversationsInfiniteData>(key)?.pages[0].data[0],
      ).toMatchObject(updated);
      expect(withMoveTombstone(row)).toMatchObject(updated);
      if (!detach)
        expect(
          queryClient.getQueryData<ConversationsInfiniteData>(folderKey)?.pages[0].data[0],
        ).toMatchObject({ id: row.id, family: updated.family, project_id: updated.project_id });
      const confirmed = { ...updated, project_id: "confirmed" };
      resolve(mockResponse(confirmed));
      await waitFor(() => expect(withMoveTombstone(row)).toMatchObject(confirmed));
      settle();
      await waitFor(() => expect(result.current.isSuccess).toBe(true));
      expect(withMoveTombstone(row)).toEqual(row);
    },
  );

  it.each([false, true])(
    "restores a rejected move without reviving a removed open row (removed=%s)",
    async (removed) => {
      const row = conversation({
        id: "moved",
        family: { id: "nest", representative_id: "head", pinned: false },
      });
      let rejectMove!: (response: Response) => void;
      fetchMock.mockReturnValue(
        new Promise<Response>((resolve) => {
          rejectMove = resolve;
        }),
      );
      const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
      const key = ["conversations", "", false];
      const original = infinitePage([row]);
      queryClient.setQueryData(key, original);
      const backfillKey = ["conversation-backfill", row.id];
      queryClient.setQueryData(backfillKey, row);
      const wrapper = ({ children }: { children: ReactNode }) =>
        createElement(QueryClientProvider, { client: queryClient }, children);
      const { result } = renderHook(() => useMoveToNest(), { wrapper });
      result.current.mutate({ id: row.id, destination: null });
      await waitFor(() => expect(fetchMock).toHaveBeenCalledOnce());
      if (removed) queryClient.setQueryData(backfillKey, null);
      rejectMove(mockResponse({ detail: "Move rejected" }, { ok: false, status: 409 }));
      await waitFor(() => expect(result.current.isError).toBe(true));
      expect(queryClient.getQueryData(key)).toEqual(original);
      expect(withMoveTombstone(row)).toEqual(row);
      expect(queryClient.getQueryData(backfillKey)).toEqual(removed ? null : row);
    },
  );
});

describe("useCreateProject", () => {
  it("fails an inline create immediately when the rate limiter refuses it", async () => {
    resetRateLimitWindowForTests();
    onTestFinished(resetRateLimitWindowForTests);
    fetchMock.mockResolvedValueOnce(
      mockResponse(
        { error: { code: "rate_limited", message: "slow down" } },
        { ok: false, status: 429 },
      ),
    );
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => useCreateProject({ retryRateLimited: false }), { wrapper });
    await act(async () => {
      await expect(result.current.mutateAsync({ name: "New" })).rejects.toThrow("slow down");
    });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0][0]).toBe("/v1/projects");
  });

  it("retries a create the rate limiter refused, as the New project button sends it", async () => {
    // Start from a closed page window: earlier tests' 429s would hold the retry past the wait below.
    resetRateLimitWindowForTests();
    // Short real waits: no Retry-After and no jitter make the refused create's retry due in 0.5 s.
    const random = vi.spyOn(Math, "random").mockReturnValue(0);
    onTestFinished(() => {
      random.mockRestore();
      resetRateLimitWindowForTests();
    });
    let creates = 0;
    fetchMock.mockReset();
    fetchMock.mockImplementation(() => {
      creates += 1;
      return Promise.resolve(
        creates === 1
          ? mockResponse(
              { error: { code: "rate_limited", message: "slow down" } },
              { ok: false, status: 429 },
            )
          : mockResponse({ id: "p_new", name: "New" }),
      );
    });
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => useCreateProject(), { wrapper });

    result.current.mutate({ name: "New" });
    await waitFor(() => expect(result.current.isSuccess).toBe(true), { timeout: 3_000 });

    expect(creates).toBe(2);
    expect(result.current.data?.id).toBe("p_new");
  });
});

describe("useMoveToProject", () => {
  it("keeps a newer move when an older one refused with 429 would retry after it", async () => {
    // Start from a closed page window: earlier tests' 429s would hold the retry past the wait below.
    resetRateLimitWindowForTests();
    // Short real waits: no Retry-After and no jitter make the refused move's retry due in 0.5 s.
    const random = vi.spyOn(Math, "random").mockReturnValue(0);
    onTestFinished(() => {
      random.mockRestore();
      resetRateLimitWindowForTests();
    });
    const moves: string[] = [];
    fetchMock.mockReset();
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input) === "/v1/projects") {
        return Promise.resolve(
          mockResponse({
            object: "list",
            data: [
              { id: "p_alpha", name: "Alpha" },
              { id: "p_beta", name: "Beta" },
            ],
          }),
        );
      }
      const { project_id: projectId } = JSON.parse(String(init?.body)) as { project_id: string };
      moves.push(projectId);
      return Promise.resolve(
        moves.length === 1
          ? mockResponse(
              { error: { code: "rate_limited", message: "slow down" } },
              { ok: false, status: 429 },
            )
          : mockResponse({
              id: "conv_move",
              object: "conversation",
              title: "t",
              created_at: 0,
              updated_at: 2,
              project_id: projectId,
            }),
      );
    });
    const toasts: string[] = [];
    const onToast = (e: Event) =>
      toasts.push(String((e as CustomEvent<{ content: unknown }>).detail.content));
    window.addEventListener("omnigent:toast", onToast);
    onTestFinished(() => window.removeEventListener("omnigent:toast", onToast));
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => useMoveToProject(), { wrapper });

    result.current.mutate({ id: "conv_move", project: "Alpha" });
    await waitFor(() => expect(moves).toEqual(["p_alpha"]));
    result.current.mutate({ id: "conv_move", project: "Beta" });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    // Past the refused move's retry time: it must not go out and put the session back in Alpha.
    await new Promise<void>((resolve) => {
      setTimeout(resolve, 1_000);
    });

    expect(moves).toEqual(["p_alpha", "p_beta"]);
    expect(result.current.data?.project_id).toBe("p_beta");
    expect(toasts).toEqual([]);
  });

  it("files by project_id and clears retired membership for pre-0.27 servers", async () => {
    // Filing by name first lists projects to resolve the id, then PATCHes.
    fetchMock
      .mockResolvedValueOnce(
        mockResponse({
          object: "list",
          data: [{ id: "p_sprint", name: "Sprint 42" }],
        }),
      )
      .mockResolvedValueOnce(
        mockResponse({
          id: "conv_move",
          object: "conversation",
          title: "t",
          created_at: 0,
          updated_at: 1,
          project_id: "p_sprint",
        }),
      );
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => useMoveToProject(), { wrapper });

    result.current.mutate({ id: "conv_move", project: "Sprint 42" });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    expect(fetchMock.mock.calls[0][0]).toBe("/v1/projects");
    const [url, init] = fetchMock.mock.calls[1] as [string, RequestInit];
    expect(url).toBe("/v1/sessions/conv_move");
    expect(init.method).toBe("PATCH");
    expect(JSON.parse(init.body as string)).toEqual({
      project_id: "p_sprint",
      labels: { omni_project: "" },
    });
  });

  it("refuses filing into a missing project without creating one", async () => {
    fetchMock.mockResolvedValueOnce(mockResponse({ data: [] }));
    await expect(moveConversationToProject("conv_move", "Missing")).rejects.toThrow(
      "no longer exists",
    );
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0][0]).toBe("/v1/projects");
  });

  it("unfiles with project_id='' (no id resolution) and invalidates the lists", async () => {
    // Unfiling clears membership directly — no project lookup needed.
    fetchMock.mockResolvedValueOnce(
      mockResponse({
        id: "conv_move",
        object: "conversation",
        title: "t",
        created_at: 0,
        updated_at: 1,
        project_id: null,
      }),
    );
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => useMoveToProject(), { wrapper });

    result.current.mutate({ id: "conv_move", project: "" });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/sessions/conv_move");
    expect(JSON.parse(init.body as string)).toEqual({
      project_id: "",
      labels: { omni_project: "" },
    });

    // Both keys must refresh: conversations so the row re-groups into its new
    // section, projects so the sidebar list updates.
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["conversations"] });
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["projects"] });
  });

  it("overlays the new membership from the cached project id before the network resolves", async () => {
    // Hold the first request (the name→id resolution list) open: everything
    // the assertions below observe happened purely from the onMutate overlay.
    let resolveList: (value: Response) => void = () => {};
    fetchMock.mockReset();
    fetchMock
      .mockReturnValueOnce(
        new Promise<Response>((resolve) => {
          resolveList = resolve;
        }),
      )
      .mockResolvedValueOnce(
        mockResponse({
          id: "conv_move",
          object: "conversation",
          title: "t",
          created_at: 0,
          updated_at: 1,
          project_id: "p_sprint",
          labels: {},
        }),
      );
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    // The move UI rendered its targets from this cache — the overlay resolves
    // the clicked name to an id from the same place, without a network trip.
    queryClient.setQueryData(["projects"], [{ id: "p_sprint", name: "Sprint 42" }]);
    queryClient.setQueryData(
      ["conversations", "", false],
      infinitePage([conversation({ id: "conv_move", project_id: "Old folder", labels: {} })]),
    );
    queryClient.setQueryData(
      ["project-sessions", "Old folder", "updated_at", false],
      infinitePage([conversation({ id: "conv_move", project_id: "Old folder", labels: {} })]),
    );
    queryClient.setQueryData(
      ["project-sessions", "Sprint 42", "updated_at", false],
      infinitePage([conversation({ id: "conv_resident" })]),
    );
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => useMoveToProject(), { wrapper });

    result.current.mutate({ id: "conv_move", project: "Sprint 42" });

    // The row regroups before any response arrives: first-class id set, legacy
    // label dropped (the sidebar dual-reads both, so a stale label would keep
    // the row matched to its old folder at the same time).
    await waitFor(() => {
      const data = queryClient.getQueryData<ConversationsInfiniteData>([
        "conversations",
        "",
        false,
      ]);
      const row = data!.pages[0].data.find((c) => c.id === "conv_move")!;
      expect(row.project_id).toBe("p_sprint");
      expect(row.labels).toEqual({});
    });

    // The old folder's pages drop the row immediately (no dual-show) …
    const oldFolder = queryClient.getQueryData<ConversationsInfiniteData>([
      "project-sessions",
      "Old folder",
      "updated_at",
      false,
    ]);
    expect(oldFolder!.pages[0].data.find((c) => c.id === "conv_move")).toBeUndefined();
    // … while the target's pages are NOT force-fed the row — the sidebar
    // renders it there by unioning the overlaid flat-window row instead.
    const targetFolder = queryClient.getQueryData<ConversationsInfiniteData>([
      "project-sessions",
      "Sprint 42",
      "updated_at",
      false,
    ]);
    expect(targetFolder!.pages[0].data.map((c) => c.id)).toEqual(["conv_resident"]);

    resolveList(mockResponse({ object: "list", data: [{ id: "p_sprint", name: "Sprint 42" }] }));
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
  });

  it("skips the overlay when the name has no cached folder (brand-new project)", async () => {
    // An uncached name renders no folder yet, so there is nowhere for an
    // optimistic regroup to land; the row must stay put until the reconcile.
    let resolveList: (value: Response) => void = () => {};
    fetchMock.mockReset();
    fetchMock
      .mockReturnValueOnce(
        new Promise<Response>((resolve) => {
          resolveList = resolve;
        }),
      )
      .mockResolvedValueOnce(
        mockResponse({
          id: "conv_move",
          object: "conversation",
          title: "t",
          created_at: 0,
          updated_at: 1,
          project_id: "p_new",
          labels: {},
        }),
      );
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    queryClient.setQueryData(["projects"], [{ id: "Legacy", name: "Legacy" }]);
    queryClient.setQueryData(
      ["conversations", "", false],
      infinitePage([conversation({ id: "conv_move", labels: { keep: "me" } })]),
    );
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => useMoveToProject(), { wrapper });

    result.current.mutate({ id: "conv_move", project: "Fresh" });

    // The name→id resolution request firing means onMutate has finished.
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    const data = queryClient.getQueryData<ConversationsInfiniteData>(["conversations", "", false]);
    const row = data!.pages[0].data.find((c) => c.id === "conv_move")!;
    expect(row.labels).toEqual({ keep: "me" });

    resolveList(mockResponse({ object: "list", data: [{ id: "p_new", name: "Fresh" }] }));
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
  });

  it("does not restore an open-session row a remote removal cleared while a move failed", async () => {
    let settlePatch: (value: Response) => void = () => {};
    fetchMock.mockReset();
    fetchMock.mockReturnValueOnce(
      new Promise<Response>((resolve) => {
        settlePatch = resolve;
      }),
    );
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    queryClient.setQueryData(
      ["conversations", "", false],
      infinitePage([conversation({ id: "conv_move", project_id: "p_old" })]),
    );
    const openRowKey = ["conversation-backfill", "conv_move"];
    queryClient.setQueryData(openRowKey, conversation({ id: "conv_move", project_id: "p_old" }));
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => useMoveToProject(), { wrapper });

    result.current.mutate({ id: "conv_move", project: "" });
    await waitFor(() => expect(fetchMock).toHaveBeenCalledOnce());
    queryClient.setQueryData(openRowKey, null);
    settlePatch(mockResponse({ error: "nope" }, { ok: false, status: 500 }));
    await waitFor(() => expect(result.current.isError).toBe(true));

    expect(queryClient.getQueryData(openRowKey)).toBeNull();
  });

  it("rejects a move the limiter keeps refusing with its status, so its toast names the limit", async () => {
    vi.useFakeTimers();
    onTestFinished(() => {
      vi.useRealTimers();
      // The refusals opened the page's rate-limit window; later tests' retries mustn't wait it out.
      resetRateLimitWindowForTests();
    });
    fetchMock.mockReset();
    fetchMock.mockResolvedValue(
      mockResponse(
        { error: { code: "rate_limited", message: "slow down" } },
        { ok: false, status: 429 },
      ),
    );

    const moved = moveConversationToProject("conv_move", "").catch((error: unknown) => error);
    await vi.runAllTimersAsync();

    expect(actionFailedMessage("move the session", await moved)).toBe(
      "Couldn't move the session: rate limited. Try again shortly.",
    );
  });

  it("says so when a move fails, since no caller shows its own failure", async () => {
    fetchMock.mockReset();
    fetchMock.mockResolvedValue(mockResponse({ error: "boom" }, { ok: false, status: 500 }));
    const toasts: string[] = [];
    const onToast = (e: Event) =>
      toasts.push(String((e as CustomEvent<{ content: unknown }>).detail.content));
    window.addEventListener("omnigent:toast", onToast);
    onTestFinished(() => window.removeEventListener("omnigent:toast", onToast));
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => useMoveToProject(), { wrapper });

    result.current.mutate({ id: "conv_move", project: "" });
    await waitFor(() => expect(result.current.isError).toBe(true));

    expect(toasts).toEqual(["Couldn't remove the session from its project."]);
  });

  it("unfiles optimistically without needing the projects cache", async () => {
    // "" needs no name→id resolution, so the held-open PATCH is the only call.
    let resolvePatch: (value: Response) => void = () => {};
    fetchMock.mockReset();
    fetchMock.mockReturnValueOnce(
      new Promise<Response>((resolve) => {
        resolvePatch = resolve;
      }),
    );
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    queryClient.setQueryData(
      ["conversations", "", false],
      infinitePage([conversation({ id: "conv_move", project_id: "p_old" })]),
    );
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => useMoveToProject(), { wrapper });

    result.current.mutate({ id: "conv_move", project: "" });

    await waitFor(() => {
      const data = queryClient.getQueryData<ConversationsInfiniteData>([
        "conversations",
        "",
        false,
      ]);
      expect(data!.pages[0].data.find((c) => c.id === "conv_move")!.project_id).toBeNull();
    });

    resolvePatch(
      mockResponse({
        id: "conv_move",
        object: "conversation",
        title: "t",
        created_at: 0,
        updated_at: 1,
        project_id: null,
      }),
    );
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
  });

  it.each([
    [undefined, false],
    ["updated_at", false],
    ["created_at", false],
    [undefined, true],
    ["updated_at", true],
    ["created_at", true],
  ] as const)(
    "moves a folder-only row into each matching target cache (window sort: %s, archived: %s)",
    async (windowSort, archived) => {
      // A row may be in one sort's main window but only in folder pages for the other.
      // Each target must be able to render it before its source copy is removed.
      let resolveList: (value: Response) => void = () => {};
      fetchMock.mockReset();
      fetchMock
        .mockReturnValueOnce(
          new Promise<Response>((resolve) => {
            resolveList = resolve;
          }),
        )
        .mockResolvedValueOnce(
          mockResponse({
            id: "conv_deep",
            object: "conversation",
            title: "t",
            created_at: 0,
            updated_at: 1,
            project_id: "p_sprint",
            archived,
            labels: {},
          }),
        );
      const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
      queryClient.setQueryData(["projects"], [{ id: "p_sprint", name: "Sprint 42" }]);
      const row = conversation({ id: "conv_deep", project_id: "p_old", archived });
      for (const sortBy of ["updated_at", "created_at"]) {
        const sortKey = sortBy === "created_at" ? [sortBy] : [];
        queryClient.setQueryData(
          ["conversations", "", archived, null, archived ? "archived" : "mine", ...sortKey],
          infinitePage(sortBy === windowSort ? [row] : []),
        );
        queryClient.setQueryData(
          ["project-sessions", "Old folder", sortBy, archived],
          infinitePage([row]),
        );
        queryClient.setQueryData(
          ["project-sessions", "Sprint 42", sortBy, archived],
          infinitePage([conversation({ id: "conv_resident", archived })]),
        );
      }
      const oppositeKey = ["project-sessions", "Sprint 42", "updated_at", !archived];
      queryClient.setQueryData(oppositeKey, infinitePage([]));
      const wrapper = ({ children }: { children: ReactNode }) =>
        createElement(QueryClientProvider, { client: queryClient }, children);
      const { result } = renderHook(() => useMoveToProject(), { wrapper });

      result.current.mutate({ id: "conv_deep", project: "Sprint 42" });

      await waitFor(() => {
        for (const sortBy of ["updated_at", "created_at"]) {
          const sortKey = sortBy === "created_at" ? [sortBy] : [];
          const target = queryClient.getQueryData<ConversationsInfiniteData>([
            "project-sessions",
            "Sprint 42",
            sortBy,
            archived,
          ]);
          const window = queryClient.getQueryData<ConversationsInfiniteData>([
            "conversations",
            "",
            archived,
            null,
            archived ? "archived" : "mine",
            ...sortKey,
          ]);
          expect(target!.pages[0].data.map((c) => c.id)).toEqual(
            sortBy === windowSort ? ["conv_resident"] : ["conv_deep", "conv_resident"],
          );
          const moved = [...window!.pages[0].data, ...target!.pages[0].data].find(
            (c) => c.id === "conv_deep",
          );
          expect(moved?.project_id).toBe("p_sprint");
          const oldFolder = queryClient.getQueryData<ConversationsInfiniteData>([
            "project-sessions",
            "Old folder",
            sortBy,
            archived,
          ]);
          expect(oldFolder!.pages[0].data).toEqual([]);
        }
      });

      expect(
        queryClient.getQueryData<ConversationsInfiniteData>(oppositeKey)!.pages[0].data,
      ).toEqual([]);
      resolveList(mockResponse({ object: "list", data: [{ id: "p_sprint", name: "Sprint 42" }] }));
      await waitFor(() => expect(result.current.isSuccess).toBe(true));
    },
  );

  it.each(["none", "window", "folder"])(
    "keeps the source row without a matching target (other sort: %s)",
    async (otherSource) => {
      // Visibility in Updated must not drop the only copy available in Created.
      let resolveList: (value: Response) => void = () => {};
      fetchMock.mockReset();
      fetchMock
        .mockReturnValueOnce(
          new Promise<Response>((resolve) => {
            resolveList = resolve;
          }),
        )
        .mockResolvedValueOnce(
          mockResponse({
            id: "conv_deep",
            object: "conversation",
            title: "t",
            created_at: 0,
            updated_at: 1,
            project_id: "p_sprint",
            labels: {},
          }),
        );
      const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
      queryClient.setQueryData(["projects"], [{ id: "p_sprint", name: "Sprint 42" }]);
      const row = conversation({ id: "conv_deep", project_id: "p_old" });
      queryClient.setQueryData(
        ["conversations", "", false, null, "mine", "created_at"],
        infinitePage([]),
      );
      queryClient.setQueryData(
        ["project-sessions", "Old folder", "created_at", false],
        infinitePage([row]),
      );
      if (otherSource === "window") {
        queryClient.setQueryData(["conversations", "", false, null, "mine"], infinitePage([row]));
      } else if (otherSource === "folder") {
        queryClient.setQueryData(
          ["project-sessions", "Sprint 42", "updated_at", false],
          infinitePage([]),
        );
      }
      const wrapper = ({ children }: { children: ReactNode }) =>
        createElement(QueryClientProvider, { client: queryClient }, children);
      const { result } = renderHook(() => useMoveToProject(), { wrapper });

      result.current.mutate({ id: "conv_deep", project: "Sprint 42" });
      resolveList(mockResponse({ object: "list", data: [{ id: "p_sprint", name: "Sprint 42" }] }));
      await waitFor(() => expect(result.current.isSuccess).toBe(true));

      const oldFolder = queryClient.getQueryData<ConversationsInfiniteData>([
        "project-sessions",
        "Old folder",
        "created_at",
        false,
      ]);
      expect(oldFolder!.pages[0].data.map((c) => c.id)).toEqual(["conv_deep"]);
    },
  );

  it("restores the previous membership when the PATCH fails", async () => {
    fetchMock.mockReset();
    fetchMock
      .mockResolvedValueOnce(
        mockResponse({ object: "list", data: [{ id: "p_sprint", name: "Sprint 42" }] }),
      )
      .mockResolvedValueOnce(mockResponse({ error: "boom" }, { ok: false, status: 500 }));
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    queryClient.setQueryData(["projects"], [{ id: "p_sprint", name: "Sprint 42" }]);
    queryClient.setQueryData(
      ["conversations", "", false],
      infinitePage([
        conversation({ id: "conv_move", project_id: "p_before", labels: { keep: "me" } }),
      ]),
    );
    queryClient.setQueryData(
      ["project-sessions", "Before folder", "updated_at", false],
      infinitePage([conversation({ id: "conv_move", project_id: "p_before" })]),
    );
    const createdSourceKey = ["project-sessions", "Before folder", "created_at", false];
    const createdTargetKey = ["project-sessions", "Sprint 42", "created_at", false];
    const createdSource = infinitePage([conversation({ id: "conv_move", project_id: "p_before" })]);
    const createdTarget = infinitePage([]);
    queryClient.setQueryData(createdSourceKey, createdSource);
    queryClient.setQueryData(createdTargetKey, createdTarget);
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => useMoveToProject(), { wrapper });

    result.current.mutate({ id: "conv_move", project: "Sprint 42" });
    await waitFor(() => expect(result.current.isError).toBe(true));

    // A failed move must not leave the row stranded in the target folder.
    const data = queryClient.getQueryData<ConversationsInfiniteData>(["conversations", "", false]);
    const row = data!.pages[0].data.find((c) => c.id === "conv_move")!;
    expect(row.project_id).toBe("p_before");
    expect(row.labels).toEqual({ keep: "me" });
    // The overlay dropped the row from its old folder's pages; the rollback
    // must put it back (wholesale snapshot restore, not a field revert).
    const folder = queryClient.getQueryData<ConversationsInfiniteData>([
      "project-sessions",
      "Before folder",
      "updated_at",
      false,
    ]);
    expect(folder!.pages[0].data.map((c) => c.id)).toEqual(["conv_move"]);
    expect(queryClient.getQueryData(createdSourceKey)).toEqual(createdSource);
    expect(queryClient.getQueryData(createdTargetKey)).toEqual(createdTarget);
  });

  describe("while the PATCH is in flight", () => {
    const projects = [
      { id: "p_old", name: "Old" },
      { id: "p_new", name: "New" },
    ];
    let serverProjectId: string;
    let settlePatch: (ok: boolean) => void;

    function setup() {
      serverProjectId = "p_old";
      fetchMock.mockImplementation((url: string, init?: RequestInit) => {
        if (url === "/v1/projects")
          return Promise.resolve(mockResponse({ object: "list", data: projects }));
        if (init?.method === "PATCH") {
          return new Promise<Response>((resolve) => {
            settlePatch = (ok) =>
              resolve(
                ok
                  ? mockResponse(conversation({ id: "conv_move", project_id: "p_new" }))
                  : mockResponse({}, { ok: false, status: 500 }),
              );
          });
        }
        return Promise.resolve(
          mockResponse(
            infinitePage([conversation({ id: "conv_move", project_id: serverProjectId })]).pages[0],
          ),
        );
      });
      const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
      queryClient.setQueryData(["projects"], projects);
      queryClient.setQueryData(
        ["conversations", "", false],
        infinitePage([conversation({ id: "conv_move", project_id: "p_old" })]),
      );
      const wrapper = ({ children }: { children: ReactNode }) =>
        createElement(QueryClientProvider, { client: queryClient }, children);
      const { result } = renderHook(() => useMoveToProject(), { wrapper });
      const fetchRow = async (project?: string) =>
        (
          await fetchConversationsPage({
            searchQuery: "",
            includeArchived: false,
            project,
            queryClient,
          })
        ).data.find((c) => c.id === "conv_move");
      return { queryClient, result, fetchRow };
    }

    it("keeps the move on list fetches until its post-move refetch", async () => {
      const { queryClient, result, fetchRow } = setup();
      result.current.mutate({ id: "conv_move", project: "New" });
      await waitFor(() =>
        expect(
          queryClient.getQueryData<ConversationsInfiniteData>(["conversations", "", false])!
            .pages[0].data[0].project_id,
        ).toBe("p_new"),
      );

      // Read before the PATCH committed: the old folder must not show it again.
      expect((await fetchRow())?.project_id).toBe("p_new");
      expect(await fetchRow("Old")).toBeUndefined();

      settlePatch(true);
      await waitFor(() => expect(result.current.isSuccess).toBe(true));
      // Once the lists have refetched after the commit, a remote move shows through.
      serverProjectId = "p_third";
      await waitFor(async () => expect((await fetchRow())?.project_id).toBe("p_third"));
    });

    it("drops a moving row from its old project folder's fetch", async () => {
      const { queryClient, result } = setup();
      result.current.mutate({ id: "conv_move", project: "New" });
      await waitFor(() =>
        expect(fetchMock).toHaveBeenCalledWith(
          "/v1/sessions/conv_move",
          expect.objectContaining({ method: "PATCH" }),
        ),
      );
      const wrapper = ({ children }: { children: ReactNode }) =>
        createElement(QueryClientProvider, { client: queryClient }, children);
      const folder = renderHook(() => useProjectSessions("Old", true), { wrapper });

      await waitFor(() => expect(folder.result.current.isSuccess).toBe(true));
      expect(folder.result.current.data!.pages[0].data).toEqual([]);
      settlePatch(true);
      await waitFor(() => expect(result.current.isSuccess).toBe(true));
    });

    it("stops overriding fetches when the PATCH fails", async () => {
      const { result, fetchRow } = setup();
      result.current.mutate({ id: "conv_move", project: "New" });
      await waitFor(() =>
        expect(fetchMock).toHaveBeenCalledWith(
          "/v1/sessions/conv_move",
          expect.objectContaining({ method: "PATCH" }),
        ),
      );
      settlePatch(false);
      await waitFor(() => expect(result.current.isError).toBe(true));
      expect((await fetchRow())?.project_id).toBe("p_old");
      expect((await fetchRow("Old"))?.project_id).toBe("p_old");
    });
  });
});

describe("useArchiveConversation", () => {
  const staleListPage = {
    object: "list",
    data: [{ id: "conv_a", object: "conversation", title: "A", created_at: 0, updated_at: 5 }],
    first_id: "conv_a",
    last_id: "conv_a",
    has_more: true,
  };

  it("keeps an Undo when the archive it undid was refused with 429 and would retry after it", async () => {
    // Short real waits: no Retry-After and no jitter make the refused archive's retry due in 0.5 s.
    resetRateLimitWindowForTests();
    const random = vi.spyOn(Math, "random").mockReturnValue(0);
    onTestFinished(() => {
      random.mockRestore();
      resetRateLimitWindowForTests();
    });
    const writes: boolean[] = [];
    fetchMock.mockReset();
    fetchMock.mockImplementation((_input: RequestInfo | URL, init?: RequestInit) => {
      if (init?.method !== "PATCH") return Promise.resolve(mockResponse(staleListPage));
      const { archived } = JSON.parse(String(init.body)) as { archived: boolean };
      writes.push(archived);
      return Promise.resolve(
        writes.length === 1
          ? mockResponse(
              { error: { code: "rate_limited", message: "slow down" } },
              { ok: false, status: 429 },
            )
          : mockResponse({
              id: "conv_a",
              object: "conversation",
              title: "A",
              created_at: 0,
              updated_at: 20,
              labels: {},
              archived,
            }),
      );
    });
    const toasts: string[] = [];
    const onToast = (e: Event) =>
      toasts.push(String((e as CustomEvent<{ content: unknown }>).detail.content));
    window.addEventListener("omnigent:toast", onToast);
    onTestFinished(() => window.removeEventListener("omnigent:toast", onToast));
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => useArchiveConversation(), { wrapper });

    result.current.mutate({ id: "conv_a", archived: true });
    await waitFor(() => expect(writes).toEqual([true]));
    // Undo: unarchive while the refused archive waits to retry.
    result.current.mutate({ id: "conv_a", archived: false });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    // Past the refused archive's retry time: it must not go out and archive the session again.
    await new Promise<void>((resolve) => {
      setTimeout(resolve, 1_000);
    });

    expect(writes).toEqual([true, false]);
    expect(result.current.data?.archived).toBe(false);
    expect(toasts).toEqual([]);
  });

  it("PATCHes archived, overlays the flag optimistically, and doesn't race the reindex", async () => {
    fetchMock.mockResolvedValueOnce(
      mockResponse({
        id: "conv_a",
        object: "conversation",
        title: "A",
        created_at: 0,
        updated_at: 10,
        project_id: "p_1",
        labels: {},
      }),
    );
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    // Seed the sidebar list (include-archived variant) holding the live row.
    queryClient.setQueryData(["conversations", "", true], {
      pages: [
        {
          data: [
            {
              id: "conv_a",
              object: "conversation",
              title: "A",
              created_at: 0,
              updated_at: 0,
              labels: {},
              permission_level: null,
              status: "idle",
              archived: false,
            },
          ],
          first_id: "conv_a",
          last_id: "conv_a",
          has_more: false,
        },
      ],
      pageParams: [undefined],
    });
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => useArchiveConversation(), { wrapper });

    result.current.mutate({ id: "conv_a", archived: true });

    // Optimistic: the cached flag flips before the PATCH resolves (the sidebar
    // filters archived rows out client-side, so the row disappears now).
    await waitFor(() => {
      const d = queryClient.getQueryData(["conversations", "", true]) as {
        pages: { data: { archived?: boolean }[] }[];
      };
      expect(d.pages[0].data[0].archived).toBe(true);
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    // The confirmed timestamp lands without a push frame, so recency sorts see the archive.
    const settled = queryClient.getQueryData(["conversations", "", true]) as {
      pages: { data: { updated_at: number }[] }[];
    };
    expect(settled.pages[0].data[0].updated_at).toBe(10);

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/sessions/conv_a");
    expect(init.method).toBe("PATCH");
    expect(JSON.parse(init.body as string)).toEqual({ archived: true });
    // Projects refresh (DB-direct, no lag). Conversations is NOT refetched on
    // success — that would race the search-index reindex and bounce the row
    // back into the sidebar until the index caught up.
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["projects"] });
    expect(invalidateSpy).not.toHaveBeenCalledWith({ queryKey: ["conversations"] });
  });

  it("updates the session snapshot after unarchiving succeeds", async () => {
    fetchMock.mockResolvedValueOnce(
      mockResponse({
        id: "conv_a",
        object: "conversation",
        title: "A",
        created_at: 0,
        updated_at: 10,
        labels: {},
        archived: false,
      }),
    );
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    queryClient.setQueryData(["session", "conv_a"], {
      id: "conv_a",
      agentId: "ag_1",
      agentName: null,
      status: "idle",
      createdAt: 0,
      title: "A",
      items: [],
      permissionLevel: null,
      parentSessionId: null,
      subAgentName: null,
      kind: "default",
      archived: true,
    } satisfies Session);
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => useArchiveConversation(), { wrapper });

    result.current.mutate({ id: "conv_a", archived: false });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    expect(queryClient.getQueryData<Session>(["session", "conv_a"])?.archived).toBe(false);
  });

  it("rolls the flag back from the snapshot when the PATCH fails, without a list refetch", async () => {
    // The archive PATCH fails.
    fetchMock.mockResolvedValueOnce(mockResponse({ error: "nope" }, { ok: false, status: 500 }));
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    const key = ["conversations", "", true];
    queryClient.setQueryData(key, {
      pages: [
        {
          data: [
            {
              id: "conv_a",
              object: "conversation",
              title: "A",
              created_at: 0,
              updated_at: 0,
              labels: {},
              permission_level: null,
              status: "idle",
              archived: false,
            },
          ],
          first_id: "conv_a",
          last_id: "conv_a",
          has_more: false,
        },
      ],
      pageParams: [undefined],
    });
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => useArchiveConversation(), { wrapper });

    result.current.mutate({ id: "conv_a", archived: true });
    await waitFor(() => expect(result.current.isError).toBe(true));

    // The optimistic overlay is rolled back from the snapshot — the row is
    // visible again (archived:false) — and the rollback did NOT refetch the
    // search-indexed list (which would have raced the reindex).
    const rows = (queryClient.getQueryData(key) as { pages: { data: { archived?: boolean }[] }[] })
      .pages[0].data;
    expect(rows[0].archived).toBe(false);
    expect(invalidateSpy).not.toHaveBeenCalledWith({ queryKey: ["conversations"] });
  });

  const openRowKey = ["conversation-backfill", "conv_a"];

  it("restores a fetched open-session row when unarchiving fails", async () => {
    fetchMock.mockResolvedValueOnce(mockResponse({ error: "nope" }, { ok: false, status: 500 }));
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    queryClient.setQueryData(openRowKey, conversation({ id: "conv_a", archived: true }));
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => useArchiveConversation(), { wrapper });

    result.current.mutate({ id: "conv_a", archived: false });
    await waitFor(() => expect(result.current.isError).toBe(true));

    // The optimistic overlay flipped this entry; the sidebar row reads it, so
    // the rollback must bring its Unarchive control back.
    expect(queryClient.getQueryData<Conversation>(openRowKey)?.archived).toBe(true);
  });

  it("drops an open-session row fetch that was in flight when unarchiving", async () => {
    fetchMock.mockResolvedValueOnce(mockResponse({ id: "conv_a", archived: false }));
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    const archivedRow = conversation({ id: "conv_a", archived: true });
    queryClient.setQueryData(openRowKey, archivedRow);
    let settleFetch = (_row: Conversation) => {};
    const staleFetch = queryClient.fetchQuery({
      queryKey: openRowKey,
      queryFn: () =>
        new Promise<Conversation>((resolve) => {
          settleFetch = resolve;
        }),
    });
    void staleFetch.catch(() => undefined);
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => useArchiveConversation(), { wrapper });

    result.current.mutate({ id: "conv_a", archived: false });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    settleFetch(archivedRow);
    await staleFetch.catch(() => undefined);

    expect(queryClient.getQueryData<Conversation>(openRowKey)?.archived).toBe(false);
  });

  it.each([
    {
      removal: "a local delete",
      remove: (queryClient: QueryClient) => queryClient.removeQueries({ queryKey: openRowKey }),
    },
    {
      // The session-updates stream leaves the removed row null.
      removal: "a remote removal",
      remove: (queryClient: QueryClient) => queryClient.setQueryData(openRowKey, null),
    },
  ])(
    "does not restore an open-session row $removal cleared while unarchiving failed",
    async ({ remove }) => {
      let settleArchive = (_res: Response) => {};
      fetchMock.mockImplementationOnce(
        () =>
          new Promise<Response>((resolve) => {
            settleArchive = resolve;
          }),
      );
      const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
      queryClient.setQueryData(openRowKey, conversation({ id: "conv_a", archived: true }));
      const wrapper = ({ children }: { children: ReactNode }) =>
        createElement(QueryClientProvider, { client: queryClient }, children);
      const { result } = renderHook(() => useArchiveConversation(), { wrapper });

      result.current.mutate({ id: "conv_a", archived: false });
      await waitFor(() => expect(fetchMock).toHaveBeenCalledOnce());
      remove(queryClient);
      settleArchive(mockResponse({ error: "nope" }, { ok: false, status: 500 }));
      await waitFor(() => expect(result.current.isError).toBe(true));

      expect(queryClient.getQueryData(openRowKey) ?? null).toBeNull();
    },
  );

  it.each(
    [true, false].flatMap((archived) => [
      {
        hook: "useArchiveConversation",
        archived,
        useArchive: () => {
          const archive = useArchiveConversation();
          return { archiveA: () => archive.mutate({ id: "conv_a", archived }), archive };
        },
      },
      {
        hook: "useBulkArchiveConversations",
        archived,
        useArchive: () => {
          const archive = useBulkArchiveConversations();
          return { archiveA: () => archive.mutate({ ids: ["conv_a"], archived }), archive };
        },
      },
    ]),
  )(
    "$hook (archived: $archived) refetches an open-session row whose first fetch predates it",
    async ({ archived, useArchive }) => {
      fetchMock.mockResolvedValue(mockResponse({ id: "conv_a", archived }));
      const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
      let settleFirstFetch = (_row: Conversation) => {};
      const fetchRow = vi
        .fn<() => Promise<Conversation>>()
        .mockImplementationOnce(
          () =>
            new Promise<Conversation>((resolve) => {
              settleFirstFetch = resolve;
            }),
        )
        .mockResolvedValueOnce(conversation({ id: "conv_a", archived }));
      const wrapper = ({ children }: { children: ReactNode }) =>
        createElement(QueryClientProvider, { client: queryClient }, children);
      const { result } = renderHook(
        () => ({
          ...useArchive(),
          openRow: useQuery({ queryKey: openRowKey, queryFn: fetchRow, retry: false }),
        }),
        { wrapper },
      );
      await waitFor(() => expect(fetchRow).toHaveBeenCalledOnce());

      result.current.archiveA();
      await waitFor(() => expect(result.current.archive.isSuccess).toBe(true));
      settleFirstFetch(conversation({ id: "conv_a", archived: !archived }));

      await waitFor(() => expect(result.current.openRow.data?.archived).toBe(archived));
      expect(fetchRow).toHaveBeenCalledTimes(2);
    },
  );

  it("does not restore a row with a concurrent delete in flight", async () => {
    let settleArchive = (_res: Response) => {};
    fetchMock.mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          settleArchive = resolve;
        }),
    );
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    queryClient.setQueryData(
      ["conversations", "", true],
      infinitePage([conversation({ id: "conv_a" })]),
    );
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const archive = renderHook(() => useArchiveConversation(), { wrapper });
    const del = renderHook(() => useStopAndDeleteConversation(), { wrapper });
    const cachedRow = () =>
      queryClient
        .getQueryData<ConversationsInfiniteData>(["conversations", "", true])!
        .pages[0].data.find((row) => row.id === "conv_a");

    archive.result.current.mutate({ id: "conv_a", archived: true });
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));

    fetchMock.mockResolvedValueOnce(mockResponse({}));
    let settleDelete = (_res: Response) => {};
    fetchMock.mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          settleDelete = resolve;
        }),
    );
    del.result.current.mutate({ id: "conv_a" });
    await waitFor(() => expect(cachedRow()).toBeUndefined());

    settleArchive(mockResponse({ error: "late" }, { ok: false, status: 500 }));
    await waitFor(() => expect(archive.result.current.isError).toBe(true));
    expect(cachedRow()).toBeUndefined();

    settleDelete(mockResponse({ id: "conv_a", deleted: true }));
    await waitFor(() => expect(del.result.current.isSuccess).toBe(true));
  });

  it("filters stale refetches without stopping pagination", async () => {
    let settlePatch = (_res: Response) => {};
    fetchMock.mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          settlePatch = resolve;
        }),
    );
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    const seeded = infinitePage([conversation({ id: "conv_a" })]);
    seeded.pages[0].has_more = true;
    queryClient.setQueryData(["conversations", "", false], seeded);
    const cancelSpy = vi.spyOn(queryClient, "cancelQueries");
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const list = renderHook(() => useConversations("", false), { wrapper });
    const archive = renderHook(() => useArchiveConversation(), { wrapper });

    archive.result.current.mutate({ id: "conv_a", archived: true });
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    expect(cancelSpy).toHaveBeenCalledWith({ queryKey: ["project-sessions"] });

    fetchMock.mockResolvedValueOnce(mockResponse(staleListPage));
    await act(() => queryClient.refetchQueries({ queryKey: ["conversations", "", false] }));
    const first = list.result.current.data!.pages[0];
    expect(first.data).toEqual([]);
    expect(first.last_id).toBe("conv_a");

    fetchMock.mockResolvedValueOnce(
      mockResponse({
        data: [conversation({ id: "conv_other" })],
        first_id: "conv_other",
        last_id: "conv_other",
        has_more: false,
      }),
    );
    await act(() => list.result.current.fetchNextPage());
    expect(fetchMock.mock.calls[2][0]).toContain("after=conv_a");

    fetchMock.mockResolvedValueOnce(mockResponse(staleListPage));
    const archivedList = renderHook(() => useConversations("", true), { wrapper });
    await waitFor(() => expect(archivedList.result.current.data).toBeDefined());
    expect(archivedList.result.current.data!.pages[0].data[0].archived).toBe(true);

    settlePatch(
      mockResponse({ id: "conv_a", object: "conversation", archived: true, updated_at: 10 }),
    );
    await waitFor(() => expect(archive.result.current.isSuccess).toBe(true));
  });
});

describe("useDeleteProject", () => {
  beforeEach(() => {
    const preview = vi
      .spyOn(projectsApi, "deleteProjectTickets")
      .mockResolvedValue({ deleted: 0, removed_rows: 0, remaining: 0 });
    onTestFinished(() => preview.mockRestore());
  });

  it("pauses a truncated collaborator count and resumes without another confirmation", async () => {
    vi.mocked(projectsApi.deleteProjectTickets).mockRestore();
    let remaining = 3000;
    let cleanupCalls = 0;
    let deletes = 0;
    fetchMock.mockImplementation(async (input: string, init?: RequestInit) => {
      const path = String(input);
      const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
      if (path.endsWith("sessions:cleanup")) {
        cleanupCalls++;
        remaining = Math.max(0, remaining - 100);
        return json({
          remaining: remaining > 0,
          remaining_members: Math.min(remaining, 2561),
          remaining_members_truncated: remaining > 2560,
          progressed: true,
        });
      }
      if (path === "/v1/projects/p_1?require_session_cleanup=true" && init?.method === "DELETE") {
        if (remaining)
          return json(
            {
              error: {
                code: "conflict",
                cleanup_code: "members_remaining",
                remaining_members: Math.min(remaining, 2561),
                remaining_members_truncated: true,
                cleanup_batch_size: 100,
                tickets_remaining: false,
                message: "Sessions remain",
              },
            },
            409,
          );
        deletes++;
        return json({ deleted: true });
      }
      throw new Error(`Unexpected request: ${path}`);
    });
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    queryClient.setQueryData(
      ["projects"],
      [
        {
          id: "p_1",
          name: "Board",
          factory_enabled: false,
          project_sessions_cleanup: true,
        },
      ],
    );
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => useDeleteProject(), { wrapper });
    await act(async () => {
      expect(await result.current.mutateAsync({ id: "p_1", name: "Board" })).toEqual({
        status: "needs_cleanup_confirmation",
        ticketCount: 0,
        remainingMembers: 2561,
        remainingTruncated: true,
      });
    });
    expect(cleanupCalls).toBe(0);
    await act(async () => {
      expect(
        await result.current.mutateAsync({ id: "p_1", name: "Board", confirmCleanup: true }),
      ).toMatchObject({
        status: "cleanup_paused",
        remainingMembers: 2561,
        remainingTruncated: true,
      });
    });
    expect(cleanupCalls).toBe(3);
    expect(deletes).toBe(0);
    await act(async () => {
      expect(
        (await result.current.mutateAsync({ id: "p_1", name: "Board", confirmCleanup: true }))
          .status,
      ).toBe("deleted");
    });
    expect(cleanupCalls).toBe(30);
    expect(deletes).toBe(1);
  });

  it.each([
    "healthy",
    "partial",
    "slow-progress",
    "stalled",
    "rate-limited",
    "routing",
    "delete-race",
    "ticketed",
    "delete-rate-recovery",
    "delete-rate-exhaustion",
    "ticket-refusal-recovery",
    "ticket-refusal-exhaustion",
    "factory-off",
    "capability-lost",
  ] as const)("accounts for the combined deletion flow (%s)", async (fault) => {
    vi.mocked(projectsApi.deleteProjectTickets).mockRestore();
    resetRateLimitWindowForTests();
    onTestFinished(resetRateLimitWindowForTests);
    const members =
      fault === "healthy"
        ? 257
        : fault === "partial"
          ? 3
          : fault === "slow-progress"
            ? 2
            : fault === "ticketed" || fault.startsWith("ticket-refusal")
              ? 0
              : 1;
    let remaining = members;
    let tickets = fault === "ticketed" || fault.startsWith("ticket-refusal") ? 3 : 0;
    const limit = 3 * members + 1 + (tickets > 0 ? 10 : 0);
    const requests: { path: string; method: string; at: number }[] = [];
    let stalls = 0;
    let cleanupCalls = 0;
    let deleted = false;
    let factoryOff = fault === "factory-off";
    let resumed = false;
    let raced = false;
    let finalDeletes = 0;
    let ticketPosts = 0;
    fetchMock.mockImplementation(async (input: string, init?: RequestInit) => {
      const path = String(input);
      const method = init?.method ?? "GET";
      requests.push({ path, method, at: Date.now() });
      const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
      if (fault === "factory-off" && method === "GET" && path === "/v1/sessions/projects")
        return json([{ id: "p_1", name: "Board", project_sessions_cleanup: false }]);
      if (fault === "capability-lost" && method === "GET") {
        if (path.startsWith("/v1/sessions?")) return json({ data: [], has_more: false });
        if (path === "/v1/projects/p_1") return json({ config: { factory: { enabled: true } } });
      }
      const refused = () =>
        json(
          {
            error: {
              code: "conflict",
              cleanup_code: tickets > 0 ? "tickets_remaining" : "members_remaining",
              remaining_members: remaining,
              cleanup_batch_size: 100,
              tickets_remaining: tickets > 0,
              message: "Cleanup remains",
            },
          },
          409,
        );
      if (method === "DELETE") {
        if (factoryOff) {
          const url = new URL(path, "https://example.com");
          if (url.searchParams.get("require_session_cleanup") === "true")
            return json(
              {
                error: { code: "conflict", cleanup_code: "factory_off", message: "Factory is off" },
              },
              409,
            );
          deleted = true;
          return json({ deleted: true });
        }
        if (fault === "delete-race" && cleanupCalls > 0 && !raced) {
          raced = true;
          remaining = 1;
        }
        if (remaining > 0 || tickets > 0) return refused();
        if (
          fault.startsWith("delete-rate") &&
          !resumed &&
          (finalDeletes++ === 0 || fault.endsWith("exhaustion"))
        )
          return new Response(
            JSON.stringify({ error: { code: "rate_limited", message: "Wait" } }),
            {
              status: 429,
              headers: { "Retry-After": "1" },
            },
          );
        deleted = true;
        return json({ deleted: true });
      }
      if (fault === "capability-lost" && path.endsWith("tickets:delete-all?dry_run=true"))
        return json({ deleted: 0, removed_rows: 0, remaining: tickets });
      if (path.endsWith("tickets:delete-all")) {
        if (
          fault.startsWith("ticket-refusal") &&
          !resumed &&
          (ticketPosts++ === 0 || fault.endsWith("exhaustion"))
        )
          return json(
            { error: { code: "wrong_replica", slice_key: "host-b", replay_safe: true } },
            400,
          );
        if (fault.startsWith("ticket-refusal") && !resumed)
          expect(new Headers(init?.headers).get("X-Databricks-Omnigent-Slice-Key")).toBe("host-b");
        const removed = tickets;
        tickets = 0;
        return json({ deleted: removed, removed_rows: removed, remaining: 0 });
      }
      if (path.endsWith("sessions:cleanup")) {
        cleanupCalls++;
        if (factoryOff)
          return json(
            {
              error: {
                code: "conflict",
                cleanup_code: "factory_off",
                message: "Factory is off",
              },
            },
            409,
          );
        if (fault === "rate-limited" && cleanupCalls <= 3)
          return json({ error: { code: "rate_limited", message: "Wait" } }, 429);
        if (fault === "routing" && cleanupCalls === 1)
          return json(
            { error: { code: "wrong_replica", slice_key: "host-a", replay_safe: true } },
            400,
          );
        const stalled =
          (fault === "stalled" && !resumed) || (fault === "slow-progress" && stalls++ % 3 < 2);
        if (!stalled)
          remaining = Math.max(
            0,
            remaining - (fault === "partial" || fault === "slow-progress" ? 1 : 100),
          );
        return json({
          remaining: remaining > 0,
          remaining_members: remaining,
          progressed: !stalled,
        });
      }
      throw new Error(`Unexpected request: ${path}`);
    });
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    queryClient.setQueryData(
      ["projects"],
      [{ id: "p_1", name: "Board", project_sessions_cleanup: true }],
    );
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => useDeleteProject(), { wrapper });
    const projects = fault === "factory-off" ? renderHook(() => useProjects(), { wrapper }) : null;
    await act(async () => {
      const preview = result.current.mutateAsync({ id: "p_1", name: "Board" });
      if (fault === "factory-off") await expect(preview).rejects.toThrow("Factory is off");
      else expect((await preview).status).toBe("needs_cleanup_confirmation");
    });
    expect(requests).toHaveLength(1);
    if (projects) {
      await waitFor(() =>
        expect(queryClient.getQueryState(["projects"])?.isInvalidated).toBe(true),
      );
      expect(projects.result.current.data?.[0]?.project_sessions_cleanup).toBe(true);
    }
    if (fault === "factory-off") {
      expect(deleted).toBe(false);
      expect(result.current.isSuccess).toBe(false);
      return;
    }
    requests.length = 0;
    if (fault === "capability-lost") {
      factoryOff = true;
      queryClient.setQueryData(
        ["projects"],
        [
          {
            id: "p_1",
            name: "Board",
            project_sessions_cleanup: false,
          },
        ],
      );
      let refusal: unknown;
      await act(async () => {
        refusal = await result.current
          .mutateAsync({
            id: "p_1",
            name: "Board",
            confirmCleanup: true,
          })
          .catch((error: unknown) => error);
      });
      expect(
        requests.filter(
          (request) =>
            request.method === "DELETE" && !request.path.includes("require_session_cleanup=true"),
        ),
      ).toEqual([]);
      expect(refusal).toMatchObject({ errorFields: { cleanup_code: "factory_off" } });
      expect(requests.map(({ path }) => path)).toEqual(["/v1/projects/p_1/sessions:cleanup"]);
      expect(deleted).toBe(false);
      expect(remaining).toBe(members);
      return;
    }
    let outcome: Awaited<ReturnType<typeof result.current.mutateAsync>>;
    await act(async () => {
      outcome = await result.current.mutateAsync({
        id: "p_1",
        name: "Board",
        confirmCleanup: true,
      });
    });
    expect(requests.length).toBeLessThanOrEqual(limit);
    if (
      fault === "stalled" ||
      fault === "rate-limited" ||
      fault === "delete-race" ||
      fault.endsWith("exhaustion")
    ) {
      expect(outcome!).toMatchObject({
        status: "cleanup_paused",
        remainingMembers: fault.endsWith("exhaustion") ? 0 : 1,
        requestsMade: requests.length,
        requestLimit: limit,
      });
      expect(deleted).toBe(false);
      expect(requests).toHaveLength(
        fault === "delete-race" ? 2 : fault === "delete-rate-exhaustion" ? 4 : 3,
      );
      const beforeResume = requests.length;
      resumed = true;
      await act(async () => {
        expect(
          (await result.current.mutateAsync({ id: "p_1", name: "Board", confirmCleanup: true }))
            .status,
        ).toBe("deleted");
      });
      expect(requests.length - beforeResume).toBe(fault === "delete-rate-exhaustion" ? 1 : 2);
    } else {
      expect(outcome!.status).toBe("deleted");
      const expected =
        fault === "healthy"
          ? Math.ceil(members / 100) + 1
          : fault === "partial"
            ? members + 1
            : fault === "slow-progress"
              ? 3 * members + 1
              : fault === "ticketed"
                ? 2
                : 3;
      expect(requests).toHaveLength(expected);
    }
    if (fault === "slow-progress" || fault === "stalled") {
      const posts = requests.filter((request) => request.path.endsWith("sessions:cleanup"));
      expect(posts[1].at - posts[0].at).toBeGreaterThanOrEqual(200);
      expect(posts[2].at - posts[1].at).toBeGreaterThanOrEqual(400);
    }
    if (fault.startsWith("delete-rate")) {
      const deletes = requests.filter((request) => request.method === "DELETE");
      expect(deletes[1].at - deletes[0].at).toBeGreaterThanOrEqual(1000);
      if (fault.endsWith("exhaustion"))
        expect(deletes[2].at - deletes[1].at).toBeGreaterThanOrEqual(1000);
    }
    expect(deleted).toBe(true);
    expect(remaining).toBe(0);
  });

  it.each(["rate-limit", "routing"] as const)(
    "requires the first available summary after a refused probe (%s)",
    async (refusal) => {
      vi.mocked(projectsApi.deleteProjectTickets).mockRestore();
      resetRateLimitWindowForTests();
      onTestFinished(resetRateLimitWindowForTests);
      let probes = 0;
      let remaining = 1;
      let tickets = 3;
      let confirmed = false;
      const posts: string[] = [];
      fetchMock.mockImplementation(async (input: string, init?: RequestInit) => {
        const path = String(input);
        const json = (body: unknown, status = 200) =>
          new Response(JSON.stringify(body), { status });
        if (init?.method === "DELETE") {
          if (++probes <= 2)
            return refusal === "rate-limit"
              ? json({ error: { code: "rate_limited", message: "Wait" } }, 429)
              : json(
                  { error: { code: "wrong_replica", replay_safe: true, slice_key: "host-a" } },
                  400,
                );
          if (remaining || tickets)
            return json(
              {
                error: {
                  code: "conflict",
                  cleanup_code: "members_remaining",
                  remaining_members: remaining,
                  cleanup_batch_size: 100,
                  tickets_remaining: true,
                  message: "Cleanup remains",
                },
              },
              409,
            );
          return json({ deleted: true });
        }
        expect(confirmed).toBe(true);
        posts.push(path);
        if (path.endsWith("sessions:cleanup")) {
          remaining = 0;
          return json({ remaining: false, remaining_members: 0, progressed: true });
        }
        expect(path.endsWith("tickets:delete-all")).toBe(true);
        tickets = 0;
        return json({ deleted: 3, removed_rows: 3, remaining: 0 });
      });
      const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
      queryClient.setQueryData(
        ["projects"],
        [{ id: "p_1", name: "Board", project_sessions_cleanup: true }],
      );
      const wrapper = ({ children }: { children: ReactNode }) =>
        createElement(QueryClientProvider, { client: queryClient }, children);
      const { result } = renderHook(() => useDeleteProject(), { wrapper });
      const status = refusal === "rate-limit" ? 429 : 400;
      let initialError: unknown;
      await act(async () => {
        initialError = await result.current
          .mutateAsync({ id: "p_1", name: "Board" })
          .catch((error: unknown) => error);
      });
      expect(probes).toBe(1);
      expect(initialError).toMatchObject({ status });
      expect(posts).toEqual([]);
      await act(async () => {
        await expect(
          result.current.mutateAsync({ id: "p_1", name: "Board", confirmCleanup: true }),
        ).rejects.toMatchObject({ status });
      });
      expect(probes).toBe(2);
      expect(posts).toEqual([]);
      await act(async () => {
        expect(
          await result.current.mutateAsync({ id: "p_1", name: "Board", confirmCleanup: true }),
        ).toMatchObject({
          status: "needs_cleanup_confirmation",
          ticketCount: "unknown",
          remainingMembers: 1,
        });
      });
      expect(probes).toBe(3);
      expect(posts).toEqual([]);
      expect(tickets).toBe(3);
      confirmed = true;
      await act(async () => {
        expect(
          (await result.current.mutateAsync({ id: "p_1", name: "Board", confirmCleanup: true }))
            .status,
        ).toBe("deleted");
      });
      expect(posts).toEqual([
        "/v1/projects/p_1/sessions:cleanup",
        "/v1/projects/p_1/tickets:delete-all",
      ]);
    },
  );

  it.each([undefined, false])(
    "confirms tickets before session changes with legacy capability %s",
    async (capability) => {
      vi.mocked(projectsApi.deleteProjectTickets).mockResolvedValue({
        deleted: 0,
        removed_rows: 0,
        remaining: 2,
      });
      fetchMock.mockResolvedValue(
        mockResponse({ data: [{ id: "busy", status: "running" }], has_more: false }),
      );
      const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
      queryClient.setQueryData(
        ["projects"],
        [
          {
            id: "p_1",
            name: "Board",
            factory_enabled: true,
            project_sessions_cleanup: capability,
          },
        ],
      );
      const invalidate = vi.spyOn(queryClient, "invalidateQueries");
      const wrapper = ({ children }: { children: ReactNode }) =>
        createElement(QueryClientProvider, { client: queryClient }, children);
      const { result } = renderHook(() => useDeleteProject(), { wrapper });
      await act(async () => {
        expect(await result.current.mutateAsync({ id: "p_1", name: "Board" })).toEqual({
          status: "needs_running_confirmation",
          runningCount: 1,
        });
      });
      expect(projectsApi.deleteProjectTickets).not.toHaveBeenCalled();
      await act(async () => {
        expect(
          await result.current.mutateAsync({ id: "p_1", name: "Board", stopRunning: true }),
        ).toEqual({ status: "needs_ticket_confirmation", ticketCount: 2 });
      });
      expect(fetchMock.mock.calls.every(([, init]) => !init?.method || init.method === "GET")).toBe(
        true,
      );
      expect(projectsApi.deleteProjectTickets).toHaveBeenCalledWith("p_1", true);
      const clear = vi
        .spyOn(projectsApi, "clearProjectTickets")
        .mockRejectedValue(new Error("Cleanup offline"));
      onTestFinished(() => clear.mockRestore());
      fetchMock
        .mockReset()
        .mockResolvedValueOnce(
          mockResponse({ data: [{ id: "busy", status: "running" }], has_more: false }),
        )
        .mockResolvedValueOnce(archivedConv("busy"));
      await act(async () => {
        await expect(
          result.current.mutateAsync({
            id: "p_1",
            name: "Board",
            stopRunning: true,
            deleteTickets: true,
          }),
        ).rejects.toThrow("Cleanup offline");
      });
      expect(fetchMock).toHaveBeenCalledTimes(2);
      expect(fetchMock.mock.calls[1][1].method).toBe("PATCH");
      expect(invalidate).toHaveBeenCalledWith({ queryKey: ["factory", "p_1"] });
      const order: string[] = [];
      let deletionFails = true;
      fetchMock.mockImplementation(async (_url, init) => {
        if (init?.method === "PATCH") {
          order.push("archive");
          return archivedConv("busy");
        }
        if (init?.method === "DELETE") {
          order.push("delete");
          return deletionFails
            ? mockResponse(
                { error: { message: "Share cleanup incomplete" } },
                { ok: false, status: 409 },
              )
            : mockResponse({ deleted: true });
        }
        return mockResponse({ data: [{ id: "busy", status: "running" }], has_more: false });
      });
      clear.mockImplementation(async () => {
        order.push("tickets");
      });
      await act(async () => {
        await expect(
          result.current.mutateAsync({
            id: "p_1",
            name: "Board",
            stopRunning: true,
            deleteTickets: true,
          }),
        ).rejects.toThrow("Share cleanup incomplete");
      });
      expect(order).toEqual(["archive", "tickets", "delete"]);
      deletionFails = false;
      order.length = 0;
      await act(async () => {
        await result.current.mutateAsync({
          id: "p_1",
          name: "Board",
          stopRunning: true,
          deleteTickets: true,
        });
      });
      expect(order).toEqual(["archive", "tickets", "delete"]);
    },
  );

  it("requires ticket confirmation before an older server can delete tickets", async () => {
    vi.mocked(projectsApi.deleteProjectTickets).mockRestore();
    const order: string[] = [];
    fetchMock.mockImplementation(async (url, init) => {
      if (url.includes("tickets:delete-all")) {
        expect(url).toContain("dry_run=true");
        return mockResponse({ detail: "Not Found" }, { ok: false, status: 404 });
      }
      if (url === "/v1/info") return mockResponse({ accounts_enabled: false });
      if (init?.method === "PATCH") {
        order.push("archive");
        return archivedConv("idle");
      }
      if (init?.method === "DELETE") {
        order.push("delete");
        return mockResponse({ deleted: true });
      }
      return mockResponse({ data: [{ id: "idle", status: "idle" }], has_more: false });
    });
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => useDeleteProject(), { wrapper });
    await act(async () => {
      expect(await result.current.mutateAsync({ id: "p_1", name: "Board" })).toEqual({
        status: "needs_ticket_confirmation",
        ticketCount: "unknown",
      });
    });
    expect(order).toEqual([]);
    await act(async () => {
      expect(
        await result.current.mutateAsync({ id: "p_1", name: "Board", deleteTickets: true }),
      ).toMatchObject({ status: "deleted" });
    });
    expect(order).toEqual(["archive", "delete"]);
  });

  function archivedConv(id: string) {
    return mockResponse({
      id,
      object: "conversation",
      title: id,
      created_at: 0,
      updated_at: 10,
      archived: true,
      project_id: "p_1",
      labels: {},
    });
  }

  it("archives + unfiles every member, then deletes the first-class project", async () => {
    // 1st call: page of project members. Then one PATCH per member, then the
    // DELETE of the first-class container.
    fetchMock
      .mockResolvedValueOnce(
        mockResponse({
          data: [
            { id: "conv_a", object: "conversation", title: "A", created_at: 0, updated_at: 1 },
            { id: "conv_b", object: "conversation", title: "B", created_at: 0, updated_at: 2 },
          ],
          first_id: "conv_a",
          last_id: "conv_b",
          has_more: false,
        }),
      )
      .mockResolvedValueOnce(archivedConv("conv_a"))
      .mockResolvedValueOnce(archivedConv("conv_b"))
      .mockResolvedValueOnce(mockResponse({ id: "p_1", object: "project.deleted", deleted: true }));

    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => useDeleteProject(), { wrapper });

    result.current.mutate({ id: "p_1", name: "Sprint 42" });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    // The list fetch is filtered by project and includes archived members.
    const listUrl = fetchMock.mock.calls[0][0] as string;
    expect(listUrl).toContain("project=Sprint+42");
    expect(listUrl).toContain("include_archived=true");
    expect(listUrl).toContain("visibility=all");

    // Each member is archived AND detached (project_id cleared + label removed)
    // via PATCH — never deleted.
    const patches = (fetchMock.mock.calls.slice(1, 3) as [string, RequestInit][]).map(
      ([url, init]) => ({ url, init }),
    );
    expect(patches.map((p) => p.url).sort()).toEqual([
      "/v1/sessions/conv_a",
      "/v1/sessions/conv_b",
    ]);
    for (const { init } of patches) {
      expect(init.method).toBe("PATCH");
      expect(JSON.parse(init.body as string)).toEqual({
        archived: true,
        project_id: "",
        labels: { omni_project: "" },
      });
    }

    // Finally the first-class container is removed.
    const [delUrl, delInit] = fetchMock.mock.calls[3] as [string, RequestInit];
    expect(delUrl).toBe("/v1/projects/p_1");
    expect(delInit.method).toBe("DELETE");

    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["conversations"] });
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["projects"] });
  });

  it("unfiles the family through its representative before archiving peers", async () => {
    const family = { id: "family", representative_id: "a", pinned: false };
    fetchMock
      .mockResolvedValueOnce(
        mockResponse({
          data: [
            { id: "b", family },
            { id: "a", family },
          ],
          has_more: false,
        }),
      )
      .mockResolvedValueOnce(archivedConv("a"))
      .mockResolvedValueOnce(archivedConv("b"))
      .mockResolvedValueOnce(mockResponse({ deleted: true }));
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => useDeleteProject(), { wrapper });
    result.current.mutate({ id: "p_1", name: "Sprint 42" });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(fetchMock.mock.calls[1][0]).toBe("/v1/sessions/a");
    expect(JSON.parse((fetchMock.mock.calls[1][1] as RequestInit).body as string)).toEqual({
      archived: true,
      project_id: "",
      labels: { omni_project: "" },
    });
    expect(fetchMock.mock.calls[2][0]).toBe("/v1/sessions/b");
    expect(JSON.parse((fetchMock.mock.calls[2][1] as RequestInit).body as string)).toEqual({
      archived: true,
    });
  });

  it("leaves a project with working members untouched until the caller confirms", async () => {
    fetchMock.mockResolvedValueOnce(
      mockResponse({
        data: [
          { id: "conv_busy", object: "conversation", status: "running" },
          { id: "conv_waiting", object: "conversation", pending_elicitations_count: 1 },
          { id: "conv_bg", object: "conversation", background_work_running: true },
          { id: "conv_idle", object: "conversation", status: "idle" },
        ],
        has_more: false,
      }),
    );
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => useDeleteProject(), { wrapper });

    result.current.mutate({ id: "p_1", name: "Sprint 42" });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    expect(result.current.data).toEqual({
      status: "needs_running_confirmation",
      runningCount: 3,
    });
    // Only the member listing ran: no archive PATCH and no project DELETE.
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(invalidateSpy).not.toHaveBeenCalled();
  });

  it("archives working members and deletes the project once stopRunning is confirmed", async () => {
    fetchMock
      .mockResolvedValueOnce(
        mockResponse({
          data: [{ id: "conv_busy", object: "conversation", status: "running" }],
          has_more: false,
        }),
      )
      .mockResolvedValueOnce(archivedConv("conv_busy"))
      .mockResolvedValueOnce(mockResponse({ id: "p_1", object: "project.deleted", deleted: true }));
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => useDeleteProject(), { wrapper });

    result.current.mutate({ id: "p_1", name: "Sprint 42", stopRunning: true });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    expect(result.current.data).toEqual({
      status: "deleted",
      succeeded: ["conv_busy"],
      failed: [],
    });
    expect(fetchMock.mock.calls[1][0]).toBe("/v1/sessions/conv_busy");
    expect((fetchMock.mock.calls[1][1] as RequestInit).method).toBe("PATCH");
    expect(fetchMock.mock.calls[2][0]).toBe("/v1/projects/p_1");
    expect((fetchMock.mock.calls[2][1] as RequestInit).method).toBe("DELETE");
  });

  it("throws with succeeded/failed split when some archives fail", async () => {
    fetchMock
      .mockResolvedValueOnce(
        mockResponse({
          data: [
            { id: "conv_a", object: "conversation", title: "A", created_at: 0, updated_at: 1 },
            { id: "conv_b", object: "conversation", title: "B", created_at: 0, updated_at: 2 },
          ],
          first_id: "conv_a",
          last_id: "conv_b",
          has_more: false,
        }),
      )
      .mockResolvedValueOnce(archivedConv("conv_a"))
      .mockResolvedValueOnce(mockResponse({}, { ok: false, status: 403 }));

    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => useDeleteProject(), { wrapper });

    result.current.mutate({ id: "p_1", name: "Sprint 42" });
    await waitFor(() => expect(result.current.isError).toBe(true));

    expect(result.current.error).toBeInstanceOf(Error);
    expect(result.current.error).toMatchObject({
      message: "Failed to archive and unfile 1 of 2 conversations",
      failed: ["conv_b"],
      succeeded: ["conv_a"],
      total: 2,
    });
  });
});

describe("undoArchiveConversations optimistic restore", () => {
  it("restores owned rows to Mine without inserting them into Shared", async () => {
    const viewer = vi.spyOn(identity, "getCurrentUserId").mockReturnValue("local");
    try {
      const queryClient = new QueryClient();
      const mineKey = ["conversations", "", false, null, "mine"];
      const sharedKey = ["conversations", "", false, null, "shared"];
      queryClient.setQueryData(mineKey, infinitePage([]));
      queryClient.setQueryData(sharedKey, infinitePage([]));
      fetchMock.mockResolvedValueOnce(
        mockResponse(conversation({ id: "conv_owned", archived: false })),
      );

      await undoArchiveConversations(queryClient, [
        conversation({ id: "conv_owned", owner: "local", archived: true }),
      ]);

      const mine = queryClient.getQueryData<ConversationsInfiniteData>(mineKey);
      const shared = queryClient.getQueryData<ConversationsInfiniteData>(sharedKey);
      expect(mine?.pages[0].data.map((row) => row.id)).toEqual(["conv_owned"]);
      expect(mine?.pages[0].data[0].archived).toBe(false);
      expect(shared?.pages[0].data).toEqual([]);
    } finally {
      viewer.mockRestore();
    }
  });

  it("re-injects evicted rows into cached lists before the unarchive PATCH settles", async () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    // A refetch already evicted the archived row from the sidebar list, so the
    // flag-flip overlay has nothing to un-hide — this exercises the injection.
    queryClient.setQueryData(
      ["conversations", "", false],
      infinitePage([conversation({ id: "conv_keep" })]),
    );
    // Search lists have server-owned membership; the row must not land there.
    queryClient.setQueryData(["conversations", "term", false], infinitePage([]));
    // Hold the unarchive PATCH in flight so the assertions below can only be
    // satisfied by the synchronous cache write, never the network round-trip.
    let resolvePatch!: (value: Response) => void;
    fetchMock.mockImplementation(
      () =>
        new Promise<Response>((resolve) => {
          resolvePatch = resolve;
        }),
    );

    const undo = undoArchiveConversations(queryClient, [
      conversation({ id: "conv_a", archived: true }),
    ]);

    await waitFor(() => {
      const data = queryClient.getQueryData<ConversationsInfiniteData>([
        "conversations",
        "",
        false,
      ]);
      expect(data?.pages[0].data.map((c) => c.id)).toEqual(["conv_a", "conv_keep"]);
    });
    const data = queryClient.getQueryData<ConversationsInfiniteData>(["conversations", "", false]);
    expect(data?.pages[0].data[0].archived).toBe(false);
    const search = queryClient.getQueryData<ConversationsInfiniteData>([
      "conversations",
      "term",
      false,
    ]);
    expect(search?.pages[0].data).toEqual([]);

    resolvePatch(mockResponse(conversation({ id: "conv_a", archived: false, updated_at: 101 })));
    await undo;
  });
});

it("fetches and deduplicates pins across mine and shared scopes", async () => {
  const row = (id: string) => ({
    id,
    object: "conversation",
    title: id,
    created_at: 0,
    updated_at: 1,
    labels: { [PINNED_LABEL_KEY]: "1" },
    permission_level: 4,
  });
  fetchMock
    .mockResolvedValueOnce(mockResponse({ data: [row("mine"), row("overlap")] }))
    .mockResolvedValueOnce(
      mockResponse({ data: [{ ...row("shared"), permission_level: 1 }, row("overlap")] }),
    );
  const result = await fetchPinnedConversations();
  expect(result.conversations.map((c) => c.id).sort()).toEqual(["mine", "overlap", "shared"]);
  expect(result.filterHonoredByScope).toEqual({ mine: true, shared: true });
  const params = fetchMock.mock.calls.map(
    ([url]) => new URL(String(url), "http://localhost").searchParams,
  );
  expect(params.map((p) => p.get("visibility"))).toEqual(["mine", "shared"]);
  expect(params.every((p) => p.get("limit") === "30" && p.get("pinned") === "true")).toBe(true);
});

it.each([29, 30])("counts %s pin units without charging for family context", async (count) => {
  const queryClient = new QueryClient();
  const conversations = Array.from(
    { length: count },
    (_, i) =>
      ({
        id: `pin-${i}`,
        object: "conversation",
        title: `Pin ${i}`,
        created_at: 0,
        updated_at: 1,
        labels: { [PINNED_LABEL_KEY]: "1" },
        permission_level: 4,
      }) as Conversation,
  );
  const family = { id: "family", representative_id: "pin-0", pinned: true };
  conversations[0].family = family;
  conversations.push(conversation({ id: "context", family }));
  queryClient.setQueryData(PINNED_CONVERSATIONS_KEY, { conversations, filterHonored: true });
  const added = conversation({ id: "new-pin", labels: { [PINNED_LABEL_KEY]: "2" } });
  queryClient.setQueryData(["conversations", "", false], infinitePage([added]));
  fetchMock.mockResolvedValue(mockResponse(added));
  const wrapper = ({ children }: { children: ReactNode }) =>
    createElement(QueryClientProvider, { client: queryClient }, children);
  const { result } = renderHook(useTogglePinnedConversation, { wrapper });
  act(() => result.current.mutate({ id: "new-pin", pinned: true }));
  await waitFor(() =>
    expect(count === 30 ? result.current.isError : result.current.isSuccess).toBe(true),
  );
  expect(fetchMock).toHaveBeenCalledTimes(count === 30 ? 0 : 1);
  expect(
    queryClient.getQueryData<PinnedConversationsResult>(PINNED_CONVERSATIONS_KEY)?.conversations,
  ).toEqual(count === 30 ? conversations : [...conversations, added]);
});

describe("opaque pagination during optimistic removal", () => {
  it.each([
    ["archive", "cached", false],
    ["archive", "cached", true],
    ["archive", "fetched", false],
    ["archive", "fetched", true],
    ["delete", "cached", false],
    ["delete", "cached", true],
    ["delete", "fetched", false],
    ["delete", "fetched", true],
  ] as const)(
    "continues after %s on a %s page (fully filtered: %s)",
    async (operation, source, fully) => {
      const cursor = "eyJvZmZzZXQiOjMwfQ==/+opaque";
      const original = infinitePage([
        ...(fully ? [] : [conversation({ id: "keep" })]),
        conversation({ id: "conv_a" }),
      ]);
      original.pages[0].last_id = cursor;
      original.pages[0].has_more = true;
      const nextPage = infinitePage([conversation({ id: "next" })]).pages[0];
      const responses = source === "fetched" ? [original.pages[0], nextPage] : [nextPage];
      let finish!: (response: Response) => void;
      const pending = new Promise<Response>((resolve) => {
        finish = resolve;
      });
      fetchMock.mockImplementation((_url: string, options?: RequestInit) =>
        options?.method && options.method !== "GET"
          ? pending
          : Promise.resolve(mockResponse(responses.shift())),
      );
      const client = new QueryClient({
        defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
      });
      const key = ["conversations", "", false];
      client.setQueryData(key, original);
      const wrapper = ({ children }: { children: ReactNode }) =>
        createElement(QueryClientProvider, { client }, children);
      const { result, unmount } = renderHook(
        () => ({
          list: { ...useConversations() },
          archive: useArchiveConversation(),
          remove: useStopAndDeleteConversation(),
        }),
        { wrapper },
      );
      let mutation!: Promise<unknown>;
      act(() => {
        mutation =
          operation === "archive"
            ? result.current.archive.mutateAsync({ id: "conv_a", archived: true })
            : result.current.remove.mutateAsync({ id: "conv_a" });
      });
      await waitFor(() =>
        expect(client.getQueryData<ConversationsInfiniteData>(key)!.pages[0].data).toHaveLength(
          fully ? 0 : 1,
        ),
      );
      if (source === "fetched") {
        await act(async () => {
          await result.current.list.refetch();
        });
      }
      const first = client.getQueryData<ConversationsInfiniteData>(key)!.pages[0];
      expect(first.data.map((r) => r.id)).toEqual(fully ? [] : ["keep"]);
      expect(first.last_id).toBe(cursor);
      expect(first.has_more).toBe(true);
      await act(async () => {
        await result.current.list.fetchNextPage();
      });
      const lastRequest = fetchMock.mock.calls
        .filter(([url]) => String(url).startsWith("/v1/sessions?"))
        .at(-1)![0];
      expect(new URL(lastRequest, "http://localhost").searchParams.get("after")).toBe(cursor);
      await waitFor(() => expect(result.current.list.data?.pages.at(-1)?.data[0]?.id).toBe("next"));
      await act(async () => {
        finish(mockResponse({ id: "conv_a", archived: true, deleted: true }));
        await mutation;
      });
      unmount();
      client.clear();
    },
  );

  it.each([false, true])(
    "repairs only a known legacy deleted anchor (fully filtered: %s)",
    async (fully) => {
      markSessionsDeleting(["deleted"]);
      const page = infinitePage([
        ...(fully ? [] : [conversation({ id: "keep" })]),
        conversation({ id: "deleted" }),
      ]).pages[0];
      page.has_more = true;
      fetchMock.mockResolvedValueOnce(mockResponse(page));
      const client = new QueryClient();
      const filtered = await fetchConversationsPage({
        searchQuery: "",
        includeArchived: false,
        queryClient: client,
      });
      expect(filtered.last_id).toBe(fully ? null : "keep");
      expect(filtered.has_more).toBe(true);
      client.clear();
    },
  );
});

it("uses the configured API page size for archived initial loads and pagination", async () => {
  const first = infinitePage([conversation({ id: "archived" })]).pages[0];
  first.has_more = true;
  first.last_id = "opaque-archive-next";
  fetchMock
    .mockResolvedValueOnce(mockResponse(first))
    .mockResolvedValueOnce(mockResponse({ ...first, has_more: false }));
  const client = new QueryClient();
  const wrapper = ({ children }: { children: ReactNode }) =>
    createElement(
      QueryClientProvider,
      { client },
      createElement(
        SidebarConfigContext.Provider,
        { value: { ...sidebarConfig, sessionPageSize: 50 } },
        children,
      ),
    );
  const { result, unmount } = renderHook(
    () => useConversations("", false, { snapshot: true }, undefined, "archived"),
    { wrapper },
  );
  await waitFor(() => expect(result.current.isSuccess).toBe(true));
  await act(async () => {
    await result.current.fetchNextPage();
  });
  const calls = fetchMock.mock.calls.map(([url]) => new URL(url, "http://localhost").searchParams);
  expect(calls.map((p) => p.get("limit"))).toEqual(["50", "50"]);
  expect(calls[1].get("after")).toBe(first.last_id);
  unmount();
  client.clear();
});

describe("mute writes", () => {
  const listKey = ["conversations", "", false];
  const cachedRow = (queryClient: QueryClient, id: string) =>
    queryClient
      .getQueryData<ConversationsInfiniteData>(listKey)!
      .pages.flatMap((page) => page.data)
      .find((row) => row.id === id)!;

  it.each([
    { muted: true, readStarts: "before" },
    { muted: false, readStarts: "before" },
    { muted: true, readStarts: "during" },
    { muted: false, readStarts: "during" },
  ])(
    "keeps mute=$muted against a list read started $readStarts the save, without cancelling it",
    async ({ muted, readStarts }) => {
      const stale = infinitePage([
        conversation({
          id: "conv_m",
          labels: muted ? { keep: "me" } : { keep: "me", [MUTED_LABEL_KEY]: "1" },
        }),
      ]);
      // Saving mute must leave the viewer's read state alone.
      fetchMock.mockResolvedValue(mockResponse({}));
      markConversationUnread("conv_m", 100);
      onTestFinished(resetReadStateForTests);
      await waitFor(() => expect(fetchMock).toHaveBeenCalledOnce());
      let resolvePatch!: (response: Response) => void;
      let resolveList!: (response: Response) => void;
      fetchMock.mockImplementation(
        (_url: string, init?: RequestInit) =>
          new Promise<Response>((resolve) => {
            if (init?.method === "PATCH") resolvePatch = resolve;
            else resolveList = resolve;
          }),
      );
      const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
      queryClient.setQueryData(listKey, stale);
      const wrapper = ({ children }: { children: ReactNode }) =>
        createElement(QueryClientProvider, { client: queryClient }, children);
      const { result, unmount } = renderHook(() => useSetConversationMuted(), { wrapper });
      const startList = () =>
        queryClient.fetchQuery({
          queryKey: listKey,
          staleTime: 0,
          queryFn: async () => ({
            pages: [
              await fetchConversationsPage({
                searchQuery: "",
                includeArchived: false,
                queryClient,
              }),
            ],
            pageParams: [undefined],
          }),
        });
      let list = readStarts === "before" ? startList() : undefined;
      act(() => result.current.mutate({ id: "conv_m", muted }));
      await waitFor(() => expect(resolvePatch).toBeDefined());
      expect(cachedRow(queryClient, "conv_m").updated_at).toBe(100);
      list ??= startList();
      await waitFor(() => expect(resolveList).toBeDefined());
      await act(async () => {
        resolvePatch(mockResponse({ labels: muted ? { [MUTED_LABEL_KEY]: "1" } : {} }));
      });
      await waitFor(() => expect(result.current.isSuccess).toBe(true));
      expect(cachedRow(queryClient, "conv_m").updated_at).toBe(100);
      expect(isExplicitlyUnread("conv_m")).toBe(true);
      // The read predates the save, so its labels are stale when it lands.
      await act(async () => {
        resolveList(mockResponse(stale.pages[0]));
        await list;
      });
      const listReads = fetchMock.mock.calls.filter(([url]) =>
        String(url).startsWith("/v1/sessions?"),
      );
      expect(listReads).toHaveLength(1);
      expect(cachedRow(queryClient, "conv_m").labels).toEqual({
        keep: "me",
        ...(muted ? { [MUTED_LABEL_KEY]: "1" } : {}),
      });
      expect(isConversationMuted(cachedRow(queryClient, "conv_m"))).toBe(muted);

      // Right after the save, a lagging index still reports the old label.
      fetchMock.mockResolvedValueOnce(mockResponse(stale.pages[0]));
      await act(async () => {
        await startList();
      });
      expect(isConversationMuted(cachedRow(queryClient, "conv_m"))).toBe(muted);

      // Once the reindex window passes, a read reports another device's later change.
      const later = performance.now() + MUTE_REINDEX_GRACE_MS;
      const clock = vi.spyOn(performance, "now").mockReturnValue(later);
      onTestFinished(() => clock.mockRestore());
      fetchMock.mockResolvedValueOnce(
        mockResponse(
          infinitePage([
            conversation({ id: "conv_m", labels: muted ? {} : { [MUTED_LABEL_KEY]: "1" } }),
          ]).pages[0],
        ),
      );
      await act(async () => {
        await startList();
      });
      expect(isConversationMuted(cachedRow(queryClient, "conv_m"))).toBe(!muted);
      unmount();
      queryClient.clear();
    },
  );

  it.each(
    (["move", "archive", "delete"] as const).flatMap((write) =>
      [true, false].map((muted) => ({ write, muted })),
    ),
  )(
    "keeps a saved mute=$muted when a failed $write restores an older snapshot",
    async ({ write, muted }) => {
      let failWrite!: (response: Response) => void;
      fetchMock.mockImplementation((url: string, init?: RequestInit) => {
        if (url === "/v1/projects") {
          return Promise.resolve(
            mockResponse({ object: "list", data: [{ id: "p_target", name: "Target" }] }),
          );
        }
        if (url === "/v1/sessions/conv_mute") {
          return Promise.resolve(mockResponse({ labels: muted ? { [MUTED_LABEL_KEY]: "1" } : {} }));
        }
        if (url === "/v1/sessions/conv_write/events") {
          return Promise.resolve(mockResponse({ queued: false }));
        }
        expect(init?.method).toBe(write === "delete" ? "DELETE" : "PATCH");
        return new Promise<Response>((resolve) => {
          failWrite = resolve;
        });
      });
      const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
      queryClient.setQueryData(["projects"], [{ id: "p_target", name: "Target" }]);
      queryClient.setQueryData(
        listKey,
        infinitePage([
          conversation({ id: "conv_mute", labels: muted ? {} : { [MUTED_LABEL_KEY]: "1" } }),
          conversation({ id: "conv_write" }),
        ]),
      );
      const wrapper = ({ children }: { children: ReactNode }) =>
        createElement(QueryClientProvider, { client: queryClient }, children);
      const { result, unmount } = renderHook(
        () => ({
          move: useMoveToProject(),
          archive: useArchiveConversation(),
          delete: useStopAndDeleteConversation(),
          mute: useSetConversationMuted(),
        }),
        { wrapper },
      );

      act(() => {
        if (write === "move") result.current.move.mutate({ id: "conv_write", project: "Target" });
        else if (write === "archive")
          result.current.archive.mutate({ id: "conv_write", archived: true });
        else result.current.delete.mutate({ id: "conv_write" });
      });
      await waitFor(() => expect(failWrite).toBeDefined());
      await act(async () => {
        await result.current.mute.mutateAsync({ id: "conv_mute", muted });
      });
      await act(async () => {
        failWrite(mockResponse({ error: "boom" }, { ok: false, status: 500 }));
      });
      await waitFor(() => expect(result.current[write].isError).toBe(true));

      // The rollback may restore the pre-save label; the saved preference still wins.
      expect(isConversationMuted(cachedRow(queryClient, "conv_mute"))).toBe(muted);
      unmount();
      queryClient.clear();
    },
  );

  it("refuses an unmute while a mute is saving, so a failed mute leaves the row unmuted", async () => {
    const resolvers: ((r: Response) => void)[] = [];
    fetchMock.mockImplementation(
      () =>
        new Promise<Response>((resolve) => {
          resolvers.push(resolve);
        }),
    );
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    queryClient.setQueryData(
      ["conversations", "", false],
      infinitePage([
        conversation({ id: "conv_m", labels: {} }),
        conversation({ id: "conv_other", labels: {} }),
      ]),
    );
    onTestFinished(() => queryClient.clear());
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => useSetConversationMuted(), { wrapper });
    const muted = () =>
      queryClient
        .getQueryData<ConversationsInfiniteData>(["conversations", "", false])
        ?.pages.flatMap((p) => p.data)
        .find((c) => c.id === "conv_m")?.labels?.[MUTED_LABEL_KEY];

    act(() => result.current.mutate({ id: "conv_m", muted: true }));
    act(() => result.current.mutate({ id: "conv_m", muted: false }));
    expect(muted()).toBe("1");

    act(() => result.current.mutate({ id: "conv_other", muted: true }));
    await waitFor(() => expect(resolvers).toHaveLength(2));
    resolvers[1](mockResponse({ labels: { [MUTED_LABEL_KEY]: "1" } }));
    await waitFor(() => expect(queryClient.isMutating()).toBe(1));
    expect(muted()).toBe("1");
    resolvers[0](mockResponse({}, { ok: false, status: 500 }));
    await waitFor(() => expect(queryClient.isMutating()).toBe(0));

    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(muted()).toBeUndefined();
    expect(
      queryClient
        .getQueryData<ConversationsInfiniteData>(["conversations", "", false])
        ?.pages[0].data.find((row) => row.id === "conv_other")?.labels[MUTED_LABEL_KEY],
    ).toBe("1");
  });
});
