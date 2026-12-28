// A visible window focused again never reaches TanStack's focus, which hears only
// `visibilitychange`; the review-thread poll's focus pause hears the window's own focus.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook } from "@testing-library/react";
import type { PropsWithChildren } from "react";
import { afterEach, expect, it, vi } from "vitest";

import type * as GitHubPollFocusModule from "@/lib/githubPollFocus";

// The focus pause on the faked clock, as the app's other poll tests have it.
vi.mock("@/lib/githubPollFocus", async (importOriginal) => {
  const actual = await importOriginal<typeof GitHubPollFocusModule>();
  return { ...actual, githubPollFocus: actual.createGitHubPollFocus({ now: () => Date.now() }) };
});
vi.mock("@/lib/pullRequestRpc", async (importOriginal) =>
  (await import("@/test/pullRequestRpcOverRest")).pullRequestRpcOverRest(await importOriginal()),
);

import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { UNFOCUSED_POLL_PAUSE_MS, githubPollFocus } from "@/lib/githubPollFocus";
import { APP_QUERY_DEFAULTS } from "@/lib/queryRetry";
import type { ReviewThreadsPage } from "@/lib/pullRequestReviewThreads";
import { usePullRequestReviewThreads } from "./usePullRequestReviewThreads";

const page: ReviewThreadsPage = {
  head_sha: "head",
  base_sha: "base",
  has_more: false,
  next_cursor: null,
  data: [],
};

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  // The mocked pause is shared across the file: each test starts with a fresh one.
  githubPollFocus.resetForTests();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

it.each([
  [true, 1],
  [false, 0],
])(
  "with the read budget %s, a window focused after 2 minutes away reads threads %i extra times",
  async (budget, extra) => {
    vi.useFakeTimers();
    let focused = true;
    vi.spyOn(document, "hasFocus").mockImplementation(() => focused);
    const readsAt: number[] = [];
    const started = Date.now();
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        readsAt.push(Date.now() - started);
        return new Response(JSON.stringify(page));
      }),
    );
    const client = new QueryClient({
      defaultOptions: { queries: { ...APP_QUERY_DEFAULTS, retry: false } },
    });
    const wrapper = ({ children }: PropsWithChildren) => (
      <CapabilitiesProvider
        info={{ ...FALLBACK_SERVER_INFO, features: { github_read_budget: budget } }}
      >
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      </CapabilitiesProvider>
    );
    renderHook(
      () =>
        usePullRequestReviewThreads(
          "session",
          "pr",
          "account",
          "base:head",
          true,
          "2026-01-01T00:00:00Z",
        ),
      { wrapper },
    );
    await act(() => vi.advanceTimersByTimeAsync(1_000));
    expect(readsAt).toHaveLength(1);

    // The window loses focus and stays visible.
    focused = false;
    act(() => void window.dispatchEvent(new Event("blur")));
    await act(() => vi.advanceTimersByTimeAsync(UNFOCUSED_POLL_PAUSE_MS + 4_000));
    // Off, threads polled every 10 s throughout; on, the backstop waits.
    const beforeFocus = readsAt.length;

    focused = true;
    act(() => void window.dispatchEvent(new Event("focus")));
    await act(() => vi.advanceTimersByTimeAsync(1));
    expect(readsAt.length - beforeFocus).toBe(extra);
    client.clear();
  },
);
