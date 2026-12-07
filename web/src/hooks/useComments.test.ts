// Unit tests for the comments API helpers and TanStack Query hooks:
// the URL/encoding/method contract of each request, the throw-on-non-2xx
// guard, the cache-invalidation fan-out on mutation success, and the
// send-to-agent dispatch that calls useChatStore.send().

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import { createElement, type ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CapabilitiesContext } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { useChatStore } from "@/store/chatStore";
import { requestLocalReviewContext } from "@/lib/localReviewContext";
import { clearSessionDrafts, getSessionDraft } from "@/lib/sessionDrafts";
import {
  commentsQueryKey,
  fetchComments,
  useAddComment,
  useComments,
  useDeleteComment,
  useSendCommentsToAgent,
  useUpdateComment,
  type Comment,
} from "./useComments";

// The send-to-agent hook dispatches via the chat store on success; mock
// the store so we can assert the dispatch without standing up zustand.
vi.mock("@/store/chatStore", () => ({
  useChatStore: { getState: vi.fn() },
}));

function mockResponse(body: unknown, init?: { ok?: boolean; status?: number }): Response {
  return {
    ok: init?.ok ?? true,
    status: init?.status ?? 200,
    statusText: "OK",
    json: async () => body,
  } as unknown as Response;
}

const fetchMock = vi.fn();
const sendMock = vi.fn();

beforeEach(() => {
  fetchMock.mockReset();
  sendMock.mockReset();
  vi.mocked(useChatStore.getState).mockReturnValue({
    send: sendMock,
  } as unknown as ReturnType<typeof useChatStore.getState>);
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  vi.unstubAllGlobals();
  clearSessionDrafts();
});

function wrapperWith(queryClient: QueryClient, gridEnabled = false, cards = false) {
  return ({ children }: { children: ReactNode }) =>
    createElement(
      CapabilitiesContext.Provider,
      {
        value: {
          ...FALLBACK_SERVER_INFO,
          comment_send_cards: cards,
          features: { grid_sessions_display_ui: gridEnabled },
        },
      },
      createElement(QueryClientProvider, { client: queryClient }, children),
    );
}

function makeComment(overrides: Partial<Comment> & { id: string; path: string }): Comment {
  return {
    conversation_id: "conv_1",
    start_index: 0,
    end_index: 1,
    body: "note",
    status: "draft",
    created_at: 0,
    updated_at: 0,
    anchor_content: null,
    created_by: null,
    ...overrides,
  };
}

describe("commentsQueryKey", () => {
  it("scopes the key by path only when a path is given", () => {
    // useCommentInbox shares this key; a path-less key must NOT collide
    // with the per-file key or the two caches would clobber each other.
    expect(commentsQueryKey("conv_1")).toEqual(["comments", "conv_1"]);
    expect(commentsQueryKey("conv_1", "a.ts")).toEqual(["comments", "conv_1", "a.ts"]);
  });
});

describe("fetchComments", () => {
  it("opts into PR comments without a path filter", async () => {
    fetchMock.mockResolvedValueOnce(mockResponse({ comments: [], next_cursor: null }));
    await fetchComments("conv_1");
    expect(fetchMock.mock.calls[0][0]).toBe(
      "/v1/sessions/conv_1/comments?include_pr_comments=true&limit=100",
    );
  });

  it("appends an encoded path query when filtering to one file", async () => {
    // The path filter must url-encode so files with slashes/spaces don't
    // produce a malformed query the server rejects.
    fetchMock.mockResolvedValueOnce(mockResponse([]));
    await fetchComments("conv with space", "src/a b.ts");
    expect(fetchMock.mock.calls[0][0]).toBe(
      "/v1/sessions/conv%20with%20space/comments?path=src%2Fa%20b.ts&include_pr_comments=true&limit=100",
    );
  });

  it("accepts a legacy server's comment array", async () => {
    const comments = [makeComment({ id: "c1", path: "a.ts" })];
    fetchMock.mockResolvedValueOnce(mockResponse(comments));
    await expect(fetchComments("conv_1")).resolves.toEqual(comments);
  });

  it("follows cursors through empty filtered pages and restores chronological order", async () => {
    const earlier = makeComment({ id: "c3", path: "a.ts", created_at: 1 });
    const later = makeComment({ id: "c1", path: "a.ts", created_at: 2 });
    fetchMock
      .mockResolvedValueOnce(mockResponse({ comments: [later], next_cursor: "c1" }))
      .mockResolvedValueOnce(mockResponse({ comments: [], next_cursor: "c2" }))
      .mockResolvedValueOnce(mockResponse({ comments: [earlier], next_cursor: null }));
    const controller = new AbortController();
    await expect(fetchComments("conv_1", "a.ts", controller.signal)).resolves.toEqual([
      earlier,
      later,
    ]);
    const url = "/v1/sessions/conv_1/comments?path=a.ts&include_pr_comments=true&limit=100";
    expect(fetchMock.mock.calls.map(([request]) => request)).toEqual([
      url,
      `${url}&after=c1`,
      `${url}&after=c2`,
    ]);
    expect(fetchMock.mock.calls.every(([, init]) => init.signal === controller.signal)).toBe(true);
  });

  it("rejects a failed continuation rather than returning a partial list", async () => {
    fetchMock
      .mockResolvedValueOnce(mockResponse({ comments: [], next_cursor: "c1" }))
      .mockResolvedValueOnce(mockResponse({}, { ok: false, status: 500 }));
    await expect(fetchComments("conv_1")).rejects.toThrow(/500/);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("throws on non-2xx", async () => {
    // A failed fetch must reject so the query surfaces an error state
    // rather than caching an empty/garbage list.
    fetchMock.mockResolvedValueOnce(mockResponse({}, { ok: false, status: 500 }));
    await expect(fetchComments("conv_1")).rejects.toThrow(/500/);
  });
});

describe("useComments", () => {
  it("does not fetch when sessionId is falsy", () => {
    // The query is disabled without a session id; firing a request to
    // /v1/sessions//comments would 404 noisily on every cold render.
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    renderHook(() => useComments(undefined), { wrapper: wrapperWith(queryClient) });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("fetches and returns data when sessionId is present", async () => {
    const comments = [makeComment({ id: "c1", path: "a.ts" })];
    fetchMock.mockResolvedValueOnce(mockResponse(comments));
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { result } = renderHook(() => useComments("conv_1"), {
      wrapper: wrapperWith(queryClient),
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toEqual(comments);
    expect(fetchMock.mock.calls[0][0]).toBe(
      "/v1/sessions/conv_1/comments?include_pr_comments=true&limit=100",
    );
  });
});

describe("useAddComment", () => {
  function renderAdd(queryClient: QueryClient) {
    return renderHook(() => useAddComment("conv_1"), { wrapper: wrapperWith(queryClient) });
  }

  it("POSTs the payload to the session comments endpoint", async () => {
    fetchMock.mockResolvedValueOnce(mockResponse(makeComment({ id: "c1", path: "a.ts" })));
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    const { result } = renderAdd(queryClient);
    result.current.mutate({ path: "a.ts", start_index: 0, end_index: 5, body: "hi" });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/sessions/conv_1/comments");
    expect(init.method).toBe("POST");
    expect(new Headers(init.headers).get("Content-Type")).toBe("application/json");
    expect(JSON.parse(init.body as string)).toEqual({
      path: "a.ts",
      start_index: 0,
      end_index: 5,
      body: "hi",
    });
  });

  it("invalidates both the session-wide list AND the per-file list on success", async () => {
    // The new comment must refresh the sidebar (session-wide) and any
    // open per-file view; missing either leaves a stale list until reload.
    fetchMock.mockResolvedValueOnce(mockResponse(makeComment({ id: "c1", path: "a.ts" })));
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    const { result } = renderAdd(queryClient);
    result.current.mutate({ path: "a.ts", start_index: 0, end_index: 5, body: "hi" });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["comments", "conv_1"] });
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["comments", "conv_1", "a.ts"] });
  });

  it("throws on non-2xx", async () => {
    fetchMock.mockResolvedValueOnce(mockResponse({}, { ok: false, status: 422 }));
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    const { result } = renderAdd(queryClient);
    result.current.mutate({ path: "a.ts", start_index: 0, end_index: 5, body: "hi" });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.error).toMatchObject({ message: expect.stringContaining("422") });
  });
});

describe("useDeleteComment", () => {
  function renderDelete(queryClient: QueryClient) {
    return renderHook(() => useDeleteComment("conv_1"), { wrapper: wrapperWith(queryClient) });
  }

  it.each([204, 404])("DELETE %s invalidates the session list", async (status) => {
    // The comment id is url-encoded so ids with reserved chars hit the
    // right route; success refreshes the session-wide list.
    fetchMock.mockResolvedValueOnce(mockResponse(undefined, { status, ok: status === 204 }));
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    const { result } = renderDelete(queryClient);
    result.current.mutate("c 1");
    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/sessions/conv_1/comments/c%201");
    expect(init.method).toBe("DELETE");
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["comments", "conv_1"] });
  });

  it.each([403, 500])("preserves the cache when deletion fails with %s", async (status) => {
    fetchMock.mockResolvedValueOnce(mockResponse({}, { ok: false, status }));
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    const { result } = renderDelete(queryClient);
    result.current.mutate("c1");
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.error?.message).toContain(String(status));
    expect(invalidateSpy).not.toHaveBeenCalled();
  });
});

describe("useUpdateComment", () => {
  function renderUpdate(queryClient: QueryClient) {
    return renderHook(() => useUpdateComment("conv_1"), { wrapper: wrapperWith(queryClient) });
  }

  it.each([undefined, null])(
    "preserves attached coordinates after a legacy PATCH with %s anchor",
    async (anchor_metadata) => {
      const comment = makeComment({
        id: "c1",
        path: "a.ts",
        anchor_metadata: {
          pr_url: "https://github.com/acme/app/pull/1",
          side: "LEFT",
          line: 9,
          start_line: 7,
          head_sha: "a".repeat(40),
          base_sha: "b".repeat(40),
        },
      });
      requestLocalReviewContext(comment);
      fetchMock.mockResolvedValueOnce(
        mockResponse({ ...comment, body: "Updated", anchor_metadata }),
      );
      const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
      const { result } = renderUpdate(queryClient);
      result.current.mutate({ commentId: comment.id, body: "Updated" });
      await waitFor(() => expect(result.current.isSuccess).toBe(true));
      expect(getSessionDraft("conv_1")?.reviewComments).toEqual([{ ...comment, body: "Updated" }]);

      fetchMock.mockResolvedValueOnce(
        mockResponse({
          ...comment,
          anchor_metadata: { ...comment.anchor_metadata!, line: 10 },
        }),
      );
      result.current.mutate({ commentId: comment.id, body: "Another edit" });
      await waitFor(() => expect(result.current.isError).toBe(true));
      expect(result.current.error?.message).toContain("Your attached comment is unchanged");
      expect(getSessionDraft("conv_1")?.reviewComments).toEqual([{ ...comment, body: "Updated" }]);
    },
  );

  it.each([{ id: "another-comment" }, { conversation_id: "another-session" }])(
    "rejects a response with a different identity: %j",
    async (changes) => {
      fetchMock.mockResolvedValueOnce(
        mockResponse(makeComment({ id: "c1", path: "a.ts", ...changes })),
      );
      const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
      const { result } = renderUpdate(queryClient);
      result.current.mutate({ commentId: "c1", body: "Updated" });
      await waitFor(() => expect(result.current.isError).toBe(true));
      expect(result.current.error?.message).toContain("a different comment");
    },
  );

  it("PATCHes only the mutable fields, excluding commentId from the body", async () => {
    // commentId belongs in the URL, not the body; leaking it into the
    // body could let the server treat it as a writable field.
    fetchMock.mockResolvedValueOnce(mockResponse(makeComment({ id: "c1", path: "a.ts" })));
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    const { result } = renderUpdate(queryClient);
    result.current.mutate({ commentId: "c1", status: "addressed", body: "done" });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/sessions/conv_1/comments/c1");
    expect(init.method).toBe("PATCH");
    expect(JSON.parse(init.body as string)).toEqual({ status: "addressed", body: "done" });
  });

  it("invalidates the session list on success", async () => {
    fetchMock.mockResolvedValueOnce(mockResponse(makeComment({ id: "c1", path: "a.ts" })));
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    const { result } = renderUpdate(queryClient);
    result.current.mutate({ commentId: "c1", status: "addressed" });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["comments", "conv_1"] });
  });

  it("throws on non-2xx", async () => {
    fetchMock.mockResolvedValueOnce(mockResponse({}, { ok: false, status: 409 }));
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    const { result } = renderUpdate(queryClient);
    result.current.mutate({ commentId: "c1", body: "x" });
    await waitFor(() => expect(result.current.isError).toBe(true));
  });
});

describe("useSendCommentsToAgent", () => {
  function renderSend(queryClient: QueryClient, gridEnabled = false) {
    return renderHook(() => useSendCommentsToAgent("conv_1", "ag_1"), {
      wrapper: wrapperWith(queryClient, gridEnabled),
    });
  }

  it.each([true, false])(
    "requests cards only on capable servers (%s), for Ask agent and Address All",
    async (cards) => {
      fetchMock.mockResolvedValue(
        mockResponse({ formatted_message: "context", sent_comment_ids: ["c1"] }),
      );
      const { result } = renderHook(() => useSendCommentsToAgent("conv_1", "ag_1"), {
        wrapper: wrapperWith(new QueryClient(), false, cards),
      });
      const askAgent = { comment_ids: ["c1"], mark_addressed: false };
      const addressAll = { comment_ids: ["c1", "c2"] };
      await result.current.mutateAsync(askAgent);
      await result.current.mutateAsync(addressAll);
      expect(fetchMock.mock.calls.map(([, init]) => JSON.parse(init.body))).toEqual(
        [askAgent, addressAll].map((payload) => ({
          ...payload,
          ...(cards ? { format: "cards" } : {}),
        })),
      );
    },
  );

  it("passes the Open flag without changing Address All defaults", async () => {
    fetchMock.mockResolvedValue(
      mockResponse({ formatted_message: "context", sent_comment_ids: ["c1"] }),
    );
    const { result } = renderSend(new QueryClient());
    await result.current.mutateAsync({ comment_ids: ["c1"], mark_addressed: false });
    expect(JSON.parse(fetchMock.mock.calls[0]![1].body)).toEqual({
      comment_ids: ["c1"],
      mark_addressed: false,
    });
    await result.current.mutateAsync({ comment_ids: ["c1", "c2"] });
    expect(JSON.parse(fetchMock.mock.calls[1]![1].body)).toEqual({ comment_ids: ["c1", "c2"] });
  });

  it("POSTs the comment ids to the send endpoint", async () => {
    fetchMock.mockResolvedValueOnce(
      mockResponse({ formatted_message: "msg", sent_comment_ids: ["c1"] }),
    );
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    const { result } = renderSend(queryClient);
    result.current.mutate({ comment_ids: ["c1"], instruction: "fix" });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/sessions/conv_1/comments/send");
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body as string)).toEqual({ comment_ids: ["c1"], instruction: "fix" });
  });

  it.each([false, true])("dispatches comments with grid flag %s", async (gridEnabled) => {
    // The whole point of this hook: the server-formatted message is sent
    // to the agent immediately, no manual send. Regressing this leaves
    // comments queued but never delivered.
    fetchMock.mockResolvedValueOnce(
      mockResponse({ formatted_message: "please address these", sent_comment_ids: ["c1"] }),
    );
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    const { result } = renderSend(queryClient, gridEnabled);
    result.current.mutate({ comment_ids: ["c1"] });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    if (gridEnabled)
      expect(sendMock).toHaveBeenCalledWith("please address these", "ag_1", undefined, {
        pinnedConversationId: "conv_1",
      });
    else expect(sendMock).toHaveBeenCalledWith("please address these", "ag_1", undefined, {});
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ["comments", "conv_1"] });
  });

  it.each(["error", "denied"])("rejects resolved dispatches that report %s", async (failure) => {
    fetchMock.mockResolvedValueOnce(
      mockResponse({ formatted_message: "msg", sent_comment_ids: ["c1"] }),
    );
    sendMock.mockImplementation(async (_text, _agent, _files, options) => {
      if (failure === "error") options.onError("Agent unavailable");
      else options.onDenied();
    });
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    const invalidated = vi.spyOn(queryClient, "invalidateQueries");
    const { result } = renderSend(queryClient);
    await expect(
      result.current.mutateAsync({ comment_ids: ["c1"], delivery_error: "inline" }),
    ).rejects.toThrow(
      failure === "error" ? "Agent unavailable" : "Message delivery denied by policy.",
    );
    expect(invalidated).toHaveBeenCalledWith({ queryKey: ["comments", "conv_1"] });
    expect(JSON.parse(fetchMock.mock.calls[0]![1].body)).toEqual({ comment_ids: ["c1"] });
  });

  it("leaves Address All delivery failures to the chat store and refreshes saved status", async () => {
    fetchMock.mockResolvedValueOnce(
      mockResponse({ formatted_message: "msg", sent_comment_ids: ["c1"] }),
    );
    const queryClient = new QueryClient();
    const invalidated = vi.spyOn(queryClient, "invalidateQueries");
    const defaultRecovery = vi.fn();
    sendMock.mockImplementation(async (_text, _agent, _files, options) => {
      expect(options.onError).toBeUndefined();
      expect(options.onDenied).toBeUndefined();
      defaultRecovery();
    });
    const { result } = renderSend(queryClient);
    await result.current.mutateAsync({ comment_ids: ["c1"] });
    expect(defaultRecovery).toHaveBeenCalledOnce();
    expect(invalidated).toHaveBeenCalledWith({ queryKey: ["comments", "conv_1"] });
  });

  it("throws on non-2xx and never dispatches to the agent", async () => {
    // A failed send must NOT call the chat store, or the user sees a
    // message dispatched while the comments stay unsent server-side.
    fetchMock.mockResolvedValueOnce(mockResponse({}, { ok: false, status: 500 }));
    const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    const { result } = renderSend(queryClient);
    result.current.mutate({ comment_ids: ["c1"] });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(sendMock).not.toHaveBeenCalled();
  });
});
