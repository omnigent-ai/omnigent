// Turn-end refresh discovers PRs without opening the panel; composer polling
// then tracks their status until all linked PRs are terminal.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("@/hooks/RunnerHealthProvider", () => ({
  useSessionRunnerOnline: vi.fn(),
  useSessionHostOnline: vi.fn(),
}));
vi.mock("@/store/chatStore", () => ({
  useChatStore: vi.fn(),
}));

import { useSessionHostOnline, useSessionRunnerOnline } from "@/hooks/RunnerHealthProvider";
import { useChatStore } from "@/store/chatStore";
import {
  usePullRequestInfo,
  usePullRequestInfos,
  useRefreshPullRequestInfo,
} from "./usePullRequests";

const onlineMock = vi.mocked(useSessionRunnerOnline);
const hostOnlineMock = vi.mocked(useSessionHostOnline);
const chatStoreMock = vi.mocked(useChatStore);
const fetchMock = vi.fn();

type StubStatus = "idle" | "running" | "waiting" | "failed";

function stubChatStore(conversationId: string | null, sessionStatus: StubStatus) {
  chatStoreMock.mockImplementation((selector: unknown) => {
    if (typeof selector === "function") {
      return (
        selector as (s: { conversationId: string | null; sessionStatus: StubStatus }) => unknown
      )({ conversationId, sessionStatus });
    }
    return undefined;
  });
}

function pullRequestInfoResponse(info: Record<string, unknown> = {}): Response {
  return {
    ok: true,
    status: 200,
    statusText: "OK",
    json: async () => ({ object: "session.github.info", available: true, ...info }),
  } as unknown as Response;
}

function holdNextInfoRead() {
  let answer!: (response: Response) => void;
  fetchMock.mockReturnValueOnce(
    new Promise<Response>((resolve) => {
      answer = resolve;
    }),
  );
  return answer;
}

function Probe({
  id,
  batch = false,
  poll,
}: {
  id: string | undefined;
  batch?: boolean;
  poll?: true | "linked";
}) {
  usePullRequestInfo(id, { poll });
  usePullRequestInfos(id, batch ? ["https://github.com/org/repo/pull/1"] : []);
  return null;
}

beforeEach(() => {
  fetchMock.mockReset();
  fetchMock.mockResolvedValue(pullRequestInfoResponse());
  vi.stubGlobal("fetch", fetchMock);
  onlineMock.mockReturnValue(true);
  hostOnlineMock.mockReturnValue(null);
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.resetAllMocks();
});

describe("usePullRequestInfo turn-end invalidate", () => {
  it.each([false, true])(
    "refetches info when the focused session goes running → idle (batch=%s)",
    async (batch) => {
      stubChatStore("conv_live", "running");
      const qc = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 0 } } });
      const { rerender } = render(
        <QueryClientProvider client={qc}>
          <Probe id="conv_live" batch={batch} />
        </QueryClientProvider>,
      );
      await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(batch ? 2 : 1));

      // Turn end refetches every github-info query for the session.
      stubChatStore("conv_live", "idle");
      rerender(
        <QueryClientProvider client={qc}>
          <Probe id="conv_live" batch={batch} />
        </QueryClientProvider>,
      );
      await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(batch ? 4 : 2));
      expect(fetchMock.mock.calls[batch ? 2 : 1][0]).toBe(
        "/v1/sessions/conv_live/resources/github",
      );
      if (batch) {
        expect(fetchMock.mock.calls[3][0]).toBe(
          "/v1/sessions/conv_live/resources/github?pr_url=https%3A%2F%2Fgithub.com%2Forg%2Frepo%2Fpull%2F1",
        );
      }
    },
  );

  it("does not refetch when status stays idle across renders", async () => {
    // Guard against a spurious refetch on every render — only the
    // active → idle transition triggers the trailing edge.
    stubChatStore("conv_live", "idle");
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 0 } } });
    const { rerender } = render(
      <QueryClientProvider client={qc}>
        <Probe id="conv_live" />
      </QueryClientProvider>,
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));

    rerender(
      <QueryClientProvider client={qc}>
        <Probe id="conv_live" />
      </QueryClientProvider>,
    );
    await Promise.resolve();
    await Promise.resolve();
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it.each(["selected", "linked"])(
    "discovers a %s PR at turn end and polls until linked PRs are terminal",
    async (source) => {
      vi.useFakeTimers();
      stubChatStore("conv_live", "running");
      const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      const tree = (
        <QueryClientProvider client={client}>
          <Probe id="conv_live" poll="linked" />
        </QueryClientProvider>
      );
      const { rerender } = render(tree);
      await act(() => vi.advanceTimersByTimeAsync(90_000));
      expect(fetchMock).toHaveBeenCalledTimes(1);

      const pr = { url: "https://github.com/org/repo/pull/1", state: "OPEN" };
      fetchMock.mockResolvedValue(
        pullRequestInfoResponse(source === "selected" ? { pr } : { prs: [pr] }),
      );
      stubChatStore("conv_live", "idle");
      rerender(
        <QueryClientProvider client={client}>
          <Probe id="conv_live" poll="linked" />
        </QueryClientProvider>,
      );
      await act(() => vi.advanceTimersByTimeAsync(0));
      expect(fetchMock).toHaveBeenCalledTimes(2);
      await act(() => vi.advanceTimersByTimeAsync(30_000));
      expect(fetchMock).toHaveBeenCalledTimes(3);

      fetchMock.mockResolvedValue(
        pullRequestInfoResponse({
          pr: null,
          prs: [
            { ...pr, state: "MERGED" },
            { ...pr, url: `${pr.url}2`, state: "CLOSED" },
          ],
        }),
      );
      await act(() => vi.advanceTimersByTimeAsync(30_000));
      expect(fetchMock).toHaveBeenCalledTimes(4);
      await act(() => vi.advanceTimersByTimeAsync(90_000));
      expect(fetchMock).toHaveBeenCalledTimes(4);
      // The composer's 30 s polls match the stale time, so each one reads GitHub fresh.
      expect(fetchMock.mock.calls.some(([url]) => String(url).includes("allow_cached"))).toBe(
        false,
      );
    },
  );
});

describe("PR info reads that may take the runner's previous answer", () => {
  const allowsCached = (call: unknown[]) => String(call[0]).includes("allow_cached=true");

  it("queues one fresh summary after invalidations during a slow poll without blocking other sessions", async () => {
    vi.useFakeTimers();
    stubChatStore("conv_slow", "idle");
    const client = new QueryClient();
    const slowKey = ["github-info", "conv_slow"];
    const otherKey = ["github-info", "conv_other"];
    for (const key of [slowKey, otherKey]) {
      client.setQueryData(key, { branch: "previous", tracking_available: true });
    }
    const answer = holdNextInfoRead();
    fetchMock.mockResolvedValue(pullRequestInfoResponse({ branch: "updated" }));
    render(
      <QueryClientProvider client={client}>
        <Probe id="conv_slow" poll />
        <Probe id="conv_other" />
      </QueryClientProvider>,
    );
    await act(() => vi.advanceTimersByTimeAsync(10_000));
    // The transport stays busy even when an edit or manual refresh invalidates its query.
    await act(async () => {
      void client.invalidateQueries({ queryKey: slowKey });
      void client.invalidateQueries({ queryKey: slowKey });
      await client.invalidateQueries({ queryKey: otherKey });
    });
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
      "/v1/sessions/conv_slow/resources/github?allow_cached=true",
      "/v1/sessions/conv_other/resources/github",
    ]);
    expect(client.getQueryData(otherKey)).toMatchObject({ branch: "updated" });
    await act(async () => answer(pullRequestInfoResponse({ branch: "before-edit" })));
    expect(fetchMock.mock.calls.slice(2).map(([url]) => url)).toEqual([
      "/v1/sessions/conv_slow/resources/github",
    ]);
    expect(client.getQueryData(slowKey)).toMatchObject({ branch: "updated" });
  });

  it("backs off after a failed summary poll and resumes normal polling after recovery", async () => {
    vi.useFakeTimers();
    stubChatStore("conv_live", "idle");
    const started = Date.now();
    const readsAt: number[] = [];
    fetchMock.mockImplementation(() => {
      readsAt.push(Date.now() - started);
      return readsAt.length === 2
        ? new Response("temporarily unavailable", { status: 500 })
        : pullRequestInfoResponse();
    });
    render(
      <QueryClientProvider client={new QueryClient()}>
        <Probe id="conv_live" poll />
      </QueryClientProvider>,
    );
    await act(() => vi.advanceTimersByTimeAsync(10_000));
    expect(readsAt).toEqual([0, 5_000]);
    await act(() => vi.advanceTimersByTimeAsync(65_000));
    expect(readsAt.length).toBeGreaterThanOrEqual(4);
    expect(readsAt[2]! - readsAt[1]!).toBeGreaterThan(5_000);
    expect(readsAt[3]! - readsAt[2]!).toBe(5_000);
  });

  it.each([
    [20_000, 20_000],
    [20 * 60_000, 15 * 60_000],
  ])("paces the next summary poll after a %i ms read by %i ms", async (duration, delay) => {
    vi.useFakeTimers();
    stubChatStore("conv_slow", "idle");
    const answer = holdNextInfoRead();
    render(
      <QueryClientProvider client={new QueryClient()}>
        <Probe id="conv_slow" poll />
      </QueryClientProvider>,
    );
    await act(() => vi.advanceTimersByTimeAsync(duration));
    expect(fetchMock).toHaveBeenCalledTimes(1);
    await act(async () => answer(pullRequestInfoResponse()));
    await act(() => vi.advanceTimersByTimeAsync(delay - 1));
    expect(fetchMock).toHaveBeenCalledTimes(1);
    await act(() => vi.advanceTimersByTimeAsync(1));
    expect(fetchMock).toHaveBeenCalledTimes(2);
    await act(() => vi.advanceTimersByTimeAsync(5_000));
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it("sends allow_cached only for the panel's interval polls, never a refresh or a reopen", async () => {
    vi.useFakeTimers();
    stubChatStore("conv_live", "idle");
    // A tracking-capable host: the panel polls every 10 s.
    fetchMock.mockResolvedValue(pullRequestInfoResponse({ tracking_available: true }));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const tree = (
      <QueryClientProvider client={client}>
        <Probe id="conv_live" poll />
      </QueryClientProvider>
    );
    const first = render(tree);
    await act(() => vi.advanceTimersByTimeAsync(0));
    await act(() => vi.advanceTimersByTimeAsync(10_000));
    // Refresh, turn end and edits invalidate, then refetch.
    await act(() => client.invalidateQueries({ queryKey: ["github-info", "conv_live"] }));
    first.unmount();
    await act(() => vi.advanceTimersByTimeAsync(32_000));
    render(tree);
    await act(() => vi.advanceTimersByTimeAsync(0));
    await act(() => vi.advanceTimersByTimeAsync(10_000));

    // Load, poll, Refresh, reopen 32 s later, poll.
    expect(fetchMock.mock.calls.map(allowsCached)).toEqual([false, true, false, false, true]);
  });

  it("a user refresh within the poll's fresh window still reads GitHub fresh", async () => {
    vi.useFakeTimers();
    stubChatStore("conv_live", "idle");
    fetchMock.mockResolvedValue(pullRequestInfoResponse({ tracking_available: true }));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    let refresh: (() => Promise<unknown>) | undefined;
    function RefreshProbe() {
      usePullRequestInfo("conv_live", { poll: true });
      refresh = useRefreshPullRequestInfo("conv_live");
      return null;
    }
    render(
      <QueryClientProvider client={client}>
        <RefreshProbe />
      </QueryClientProvider>,
    );
    await act(() => vi.advanceTimersByTimeAsync(10_000));
    await act(() => refresh!());

    // Load, poll, then the refresh 0 s after that poll.
    expect(fetchMock.mock.calls.map(allowsCached)).toEqual([false, true, false]);
  });

  it("reads list rows fresh on every poll and after reopening", async () => {
    vi.useFakeTimers();
    stubChatStore("conv_live", "idle");
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const tree = (
      <QueryClientProvider client={client}>
        <Probe id="conv_live" batch />
      </QueryClientProvider>
    );
    const first = render(tree);
    await act(() => vi.advanceTimersByTimeAsync(0));
    await act(() => vi.advanceTimersByTimeAsync(30_000));
    first.unmount();
    await act(() => vi.advanceTimersByTimeAsync(32_000));
    render(tree);
    await act(() => vi.advanceTimersByTimeAsync(0));

    const rows = fetchMock.mock.calls.filter(([url]) => String(url).includes("pr_url="));
    // Load, the 30 s poll, reopen 32 s later.
    expect(rows).toHaveLength(3);
    expect(rows.some(allowsCached)).toBe(false);
  });
});
