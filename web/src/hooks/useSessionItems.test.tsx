// The execution-logs pager's stale-cursor recovery: an item deleted between
// two scroll pages must reload the panel from the top, not replace it with
// the server's raw 400.

import {
  focusManager,
  onlineManager,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { createElement, type ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fetchSessionItemsPage, sessionItemsQueryKey, useSessionItems } from "./useSessionItems";
import { ApiError } from "@/lib/sessionsApi";

const fetchMock = vi.fn();

function jsonResponse(body: unknown, init?: { ok?: boolean; status?: number }): Response {
  return {
    ok: init?.ok ?? true,
    status: init?.status ?? 200,
    statusText: "OK",
    json: async () => body,
  } as unknown as Response;
}

function itemsPage(ids: string[], hasMore: boolean) {
  return {
    object: "list",
    data: ids.map((id) => ({ id })),
    first_id: ids[0] ?? null,
    last_id: ids.at(-1) ?? null,
    has_more: hasMore,
  };
}

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  cleanup();
  focusManager.setFocused(undefined);
  onlineManager.setOnline(true);
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

function wrapperFor(queryClient: QueryClient) {
  return ({ children }: { children: ReactNode }) =>
    createElement(QueryClientProvider, { client: queryClient }, children);
}

describe("fetchSessionItemsPage", () => {
  it("surfaces the server's stale_cursor code, not a bare status line", async () => {
    fetchMock.mockResolvedValue(
      jsonResponse(
        { error: { code: "stale_cursor", message: "cursor 'msg_1' no longer exists" } },
        { ok: false, status: 400 },
      ),
    );

    await expect(fetchSessionItemsPage("conv_1", "msg_1")).rejects.toMatchObject({
      code: "stale_cursor",
      status: 400,
    });
  });
});

describe("useSessionItems stale cursor", () => {
  it("reloads from the first page when a scroll cursor goes stale", async () => {
    fetchMock
      .mockResolvedValueOnce(jsonResponse(itemsPage(["msg_1"], true)))
      .mockResolvedValueOnce(
        jsonResponse(
          { error: { code: "stale_cursor", message: "gone" } },
          {
            ok: false,
            status: 400,
          },
        ),
      )
      .mockResolvedValue(jsonResponse(itemsPage(["msg_2"], false)));
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });

    const { result } = renderHook(() => useSessionItems("conv_1"), {
      wrapper: wrapperFor(queryClient),
    });
    await waitFor(() => expect(result.current.items).toHaveLength(1));
    await act(async () => {
      result.current.fetchNextPage();
    });

    await waitFor(() => expect(result.current.error).toBeNull());
    // Exactly the post-deletion first page — neither truncated nor doubled.
    await waitFor(() => expect(result.current.items.map((i) => i.id)).toEqual(["msg_2"]));
    expect(fetchMock.mock.calls.at(-1)![0] as string).not.toContain("after=");
  });

  it("does not restart on an unrelated error", async () => {
    fetchMock.mockResolvedValue(
      jsonResponse(
        { error: { code: "server_error", message: "boom" } },
        {
          ok: false,
          status: 500,
        },
      ),
    );
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });

    const { result } = renderHook(() => useSessionItems("conv_1"), {
      wrapper: wrapperFor(queryClient),
    });

    await waitFor(() => expect(result.current.error).toBeInstanceOf(ApiError));
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});

describe("useSessionItems polling lifecycle", () => {
  const pollMs = 3_000;

  function cachedClient() {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: Infinity } },
    });
    client.setQueryData(sessionItemsQueryKey("conv_1"), {
      pages: [itemsPage(["msg_1"], true), itemsPage(["msg_2"], true), itemsPage(["msg_3"], false)],
      pageParams: [undefined, "msg_1", "msg_2"],
    });
    return client;
  }

  it("abandons the remaining refresh pages on close and recovers on the next open", async () => {
    vi.useFakeTimers();
    const client = cachedClient();
    let finishPage!: (response: Response) => void;
    fetchMock
      .mockResolvedValueOnce(jsonResponse(itemsPage(["msg_1"], true)))
      .mockReturnValueOnce(
        new Promise<Response>((resolve) => {
          finishPage = resolve;
        }),
      )
      .mockResolvedValue(jsonResponse(itemsPage(["msg_3"], false)));
    const first = renderHook(() => useSessionItems("conv_1", pollMs), {
      wrapper: wrapperFor(client),
    });
    expect(fetchMock).not.toHaveBeenCalled();

    await act(() => vi.advanceTimersByTimeAsync(pollMs));
    expect(fetchMock).toHaveBeenCalledTimes(2);
    const pendingSignal = fetchMock.mock.calls[1][1]?.signal as AbortSignal | undefined;
    first.unmount();
    await act(async () => {
      // Even a response already queued for delivery must not start another page.
      finishPage(jsonResponse(itemsPage(["msg_2"], true)));
      await vi.advanceTimersByTimeAsync(pollMs * 10);
    });
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(pendingSignal?.aborted).toBe(true);
    expect(client.getQueryState(sessionItemsQueryKey("conv_1"))?.fetchStatus).toBe("idle");

    fetchMock.mockReset();
    fetchMock
      .mockResolvedValueOnce(jsonResponse(itemsPage(["msg_1"], true)))
      .mockResolvedValueOnce(jsonResponse(itemsPage(["msg_2"], true)))
      .mockResolvedValueOnce(jsonResponse(itemsPage(["msg_3", "msg_4"], false)));
    const reopened = renderHook(() => useSessionItems("conv_1", pollMs), {
      wrapper: wrapperFor(client),
    });
    expect(reopened.result.current.items.map((item) => item.id)).toEqual([
      "msg_1",
      "msg_2",
      "msg_3",
    ]);
    expect(fetchMock).not.toHaveBeenCalled();
    await act(() => vi.advanceTimersByTimeAsync(pollMs));
    await act(() => vi.advanceTimersByTimeAsync(1));
    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(reopened.result.current.items.map((item) => item.id)).toEqual([
      "msg_1",
      "msg_2",
      "msg_3",
      "msg_4",
    ]);
    expect(reopened.result.current.error).toBeNull();
  });

  it("cancels the old session without cancelling its replacement", async () => {
    vi.useFakeTimers();
    let finishOld!: (response: Response) => void;
    fetchMock
      .mockReturnValueOnce(
        new Promise<Response>((resolve) => {
          finishOld = resolve;
        }),
      )
      .mockResolvedValueOnce(jsonResponse(itemsPage(["msg_new"], false)));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { result, rerender } = renderHook(({ id }) => useSessionItems(id, pollMs), {
      initialProps: { id: "conv_old" },
      wrapper: wrapperFor(client),
    });
    await act(() => vi.advanceTimersByTimeAsync(0));
    const oldSignal = fetchMock.mock.calls[0][1]?.signal as AbortSignal | undefined;
    rerender({ id: "conv_new" });
    await act(() => vi.advanceTimersByTimeAsync(0));
    expect(oldSignal?.aborted).toBe(true);
    const newSignal = fetchMock.mock.calls[1][1]?.signal as AbortSignal | undefined;
    expect(newSignal?.aborted).toBe(false);
    await act(async () => {
      finishOld(jsonResponse(itemsPage(["msg_old"], true)));
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(result.current.items.map((item) => item.id)).toEqual(["msg_new"]);
    expect(client.getQueryData(sessionItemsQueryKey("conv_old"))).toBeUndefined();
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("only cancels a shared read when its last observer leaves", async () => {
    let signal: AbortSignal | undefined;
    fetchMock.mockImplementation((_url, init) => {
      signal = init?.signal;
      return new Promise<Response>(() => {});
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const options = { wrapper: wrapperFor(client) };
    const first = renderHook(() => useSessionItems("conv_1", pollMs), options);
    const second = renderHook(() => useSessionItems("conv_1", pollMs), options);
    await act(async () => {});
    expect(fetchMock).toHaveBeenCalledTimes(1);
    first.unmount();
    expect(signal?.aborted).toBe(false);
    second.unmount();
    expect(signal?.aborted).toBe(true);
  });

  it("retains hidden-tab and offline pauses and resumes at the existing cadence", async () => {
    vi.useFakeTimers();
    const client = cachedClient();
    fetchMock.mockResolvedValue(jsonResponse(itemsPage(["msg_fresh"], false)));
    const { result } = renderHook(() => useSessionItems("conv_1", pollMs), {
      wrapper: wrapperFor(client),
    });
    act(() => focusManager.setFocused(false));
    await act(() => vi.advanceTimersByTimeAsync(pollMs * 3));
    expect(fetchMock).not.toHaveBeenCalled();
    act(() => focusManager.setFocused(true));
    await act(() => vi.advanceTimersByTimeAsync(pollMs));
    await act(() => vi.advanceTimersByTimeAsync(1));
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(result.current.items.map((item) => item.id)).toEqual(["msg_fresh"]);

    act(() => onlineManager.setOnline(false));
    await act(() => vi.advanceTimersByTimeAsync(pollMs * 3));
    expect(fetchMock).toHaveBeenCalledTimes(1);
    act(() => onlineManager.setOnline(true));
    await act(() => vi.advanceTimersByTimeAsync(1));
    expect(fetchMock).toHaveBeenCalledTimes(2);
    await act(() => vi.advanceTimersByTimeAsync(pollMs));
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });
});
