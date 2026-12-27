// Turn-end refresh discovers PRs without opening the panel; composer polling
// then tracks their status until all linked PRs are terminal.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type * as CapabilitiesModule from "@/lib/capabilities";
import type * as GitHubPollFocusModule from "@/lib/githubPollFocus";

vi.mock("@/hooks/RunnerHealthProvider", () => ({
  useSessionRunnerOnline: vi.fn(),
  useSessionHostOnline: vi.fn(),
}));
vi.mock("@/store/chatStore", () => ({
  useChatStore: vi.fn(),
}));
// The window-focus pause, on the faked clock (the page's own reads the real one).
vi.mock("@/lib/githubPollFocus", async (importOriginal) => {
  const actual = await importOriginal<typeof GitHubPollFocusModule>();
  return { ...actual, githubPollFocus: actual.createGitHubPollFocus({ now: () => Date.now() }) };
});
// The `github_read_budget` flag, off here unless a test turns it on, as with an older server.
const budget = vi.hoisted(() => ({ on: false }));
vi.mock("@/lib/capabilities", async (importOriginal) => ({
  ...(await importOriginal<typeof CapabilitiesModule>()),
  githubReadBudgetEnabled: () => budget.on,
}));

import { useSessionHostOnline, useSessionRunnerOnline } from "@/hooks/RunnerHealthProvider";
import { githubPollFocus, UNFOCUSED_POLL_PAUSE_MS } from "@/lib/githubPollFocus";
import { IDLE_POLL_AFTER_MS } from "@/lib/githubPollIdle";
import {
  type PullRequestRefreshChoice,
  pullRequestRefreshPreference,
} from "@/lib/pullRequestRefreshPreference";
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

function Probe({
  id,
  batch = false,
  poll,
}: {
  id: string | undefined;
  batch?: boolean;
  poll?: true | "list" | "linked";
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
  budget.on = false;
  window.localStorage.clear();
  githubPollFocus.resetForTests();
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

describe("the open PR's poll with the read budget", () => {
  it.each([false, true])(
    "with the flag %s, a composer's first read that failed stays stopped until a refresh",
    async (on) => {
      vi.useFakeTimers();
      budget.on = on;
      stubChatStore("conv_live", "idle");
      fetchMock.mockResolvedValue({
        ok: false,
        status: 500,
        statusText: "Internal Server Error",
        json: async () => ({ error: { message: "boom" } }),
      } as unknown as Response);
      const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      const seen: { prUrl?: string; refresh?: () => Promise<unknown> } = {};
      function ComposerProbe() {
        seen.prUrl = usePullRequestInfo("conv_live", { poll: "linked" }).data?.pr?.url;
        seen.refresh = useRefreshPullRequestInfo("conv_live");
        return null;
      }
      render(
        <QueryClientProvider client={client}>
          <ComposerProbe />
        </QueryClientProvider>,
      );
      await act(() => vi.advanceTimersByTimeAsync(20 * 60_000));
      // A linked read with no answer has nothing to track, so it doesn't poll.
      expect(fetchMock).toHaveBeenCalledTimes(1);

      const url = "https://github.com/org/repo/pull/1";
      fetchMock.mockResolvedValue(pullRequestInfoResponse({ pr: { url, state: "OPEN" } }));
      await act(() => seen.refresh!());
      await act(() => vi.advanceTimersByTimeAsync(0));
      expect(seen.prUrl).toBe(url);
    },
  );

  it.each<[boolean, PullRequestRefreshChoice | undefined, number]>([
    [false, undefined, 15],
    [true, undefined, 1],
    [true, "standard", 1],
    [true, "faster", 15],
    [false, "faster", 15],
  ])(
    "with the flag %s and refresh %s, a tracking host's open PR reads %i times in 150 s",
    async (on, choice, reads) => {
      vi.useFakeTimers();
      budget.on = on;
      // A focused window in use, so neither the unfocused pause nor idle pacing applies.
      vi.spyOn(document, "hasFocus").mockReturnValue(true);
      if (choice) pullRequestRefreshPreference.write(choice);
      stubChatStore("conv_live", "idle");
      fetchMock.mockResolvedValue(pullRequestInfoResponse({ tracking_available: true }));
      const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      render(
        <QueryClientProvider client={client}>
          <Probe id="conv_live" poll />
        </QueryClientProvider>,
      );
      await act(() => vi.advanceTimersByTimeAsync(0));
      fetchMock.mockClear();
      await act(() => vi.advanceTimersByTimeAsync(150_000));

      // Off: every 10 s, as before. On: every 2 minutes by default, or every 10 s with Faster.
      expect(fetchMock).toHaveBeenCalledTimes(reads);
    },
  );

  it("takes a change of the refresh choice at once, without a reload", async () => {
    vi.useFakeTimers();
    budget.on = true;
    stubChatStore("conv_live", "idle");
    const readsAt: number[] = [];
    fetchMock.mockImplementation(async () => {
      readsAt.push(Date.now());
      return pullRequestInfoResponse({ tracking_available: true });
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const start = Date.now();
    render(
      <QueryClientProvider client={client}>
        <Probe id="conv_live" poll />
      </QueryClientProvider>,
    );
    await act(() => vi.advanceTimersByTimeAsync(60_000));
    act(() => void pullRequestRefreshPreference.write("faster"));
    await act(() => vi.advanceTimersByTimeAsync(50_000));

    // Standard reads at 0 s and next at 120 s; chosen at 60 s, Faster reads next at 70 s.
    expect(readsAt.map((at) => (at - start) / 1000)).toEqual([0, 70, 80, 90, 100, 110]);
  });

  it.each<[boolean, PullRequestRefreshChoice, number]>([
    [false, "standard", 18],
    [true, "standard", 0],
    [true, "faster", 0],
  ])(
    "with the flag %s and refresh %s, an open PR in a window unfocused past 2 min reads %i times in 3 min",
    async (on, choice, reads) => {
      vi.useFakeTimers();
      budget.on = on;
      pullRequestRefreshPreference.write(choice);
      vi.spyOn(document, "hasFocus").mockReturnValue(false);
      stubChatStore("conv_live", "idle");
      fetchMock.mockResolvedValue(pullRequestInfoResponse({ tracking_available: true }));
      const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      render(
        <QueryClientProvider client={client}>
          <Probe id="conv_live" poll />
        </QueryClientProvider>,
      );
      // Past the pause, and the read it had already scheduled, polls stop.
      await act(() => vi.advanceTimersByTimeAsync(UNFOCUSED_POLL_PAUSE_MS + 60_000));
      fetchMock.mockClear();
      await act(() => vi.advanceTimersByTimeAsync(3 * 60_000));

      expect(fetchMock).toHaveBeenCalledTimes(reads);
    },
  );

  it.each([false, true])(
    "with the flag %s, a composer's linked poll keeps reading every 30 s in an unfocused window",
    async (on) => {
      vi.useFakeTimers();
      budget.on = on;
      vi.spyOn(document, "hasFocus").mockReturnValue(false);
      stubChatStore("conv_live", "idle");
      const url = "https://github.com/org/repo/pull/1";
      fetchMock.mockResolvedValue(pullRequestInfoResponse({ pr: { url, state: "OPEN" } }));
      const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      render(
        <QueryClientProvider client={client}>
          <Probe id="conv_live" poll="linked" />
        </QueryClientProvider>,
      );
      await act(() => vi.advanceTimersByTimeAsync(UNFOCUSED_POLL_PAUSE_MS + 60_000));
      fetchMock.mockClear();
      await act(() => vi.advanceTimersByTimeAsync(3 * 60_000));

      expect(fetchMock).toHaveBeenCalledTimes(6);
    },
  );

  it.each([
    ["the open PR's tracking poll", true, 2],
    ["a selected list row", "list", 32],
  ] as const)(
    "with the flag on, %s (poll %s) reads %i times in 16 min of an idle window",
    async (_name, poll, reads) => {
      vi.useFakeTimers();
      budget.on = true;
      // A focused window, so only idle pacing applies.
      vi.spyOn(document, "hasFocus").mockReturnValue(true);
      stubChatStore("conv_live", "idle");
      fetchMock.mockResolvedValue(pullRequestInfoResponse({ tracking_available: true }));
      const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      render(
        <QueryClientProvider client={client}>
          <Probe id="conv_live" poll={poll} />
        </QueryClientProvider>,
      );
      await act(() => vi.advanceTimersByTimeAsync(IDLE_POLL_AFTER_MS + 5 * 60_000));
      fetchMock.mockClear();
      await act(() => vi.advanceTimersByTimeAsync(16 * 60_000));

      // Only the open PR's 2 minute tracking read slows, 4 times; a row keeps its 30 s.
      expect(fetchMock).toHaveBeenCalledTimes(reads);
    },
  );
});
