import { QueryClient, QueryObserver } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";

import { createGitHubCooldowns } from "@/lib/githubCooldown";
import { UNFOCUSED_POLL_PAUSE_MS, createGitHubPollFocus } from "@/lib/githubPollFocus";
import { IDLE_POLL_AFTER_MS, IDLE_POLL_FACTOR, createGitHubPollIdle } from "@/lib/githubPollIdle";
import { createGitHubReadBudgets } from "@/lib/githubReadBudget";

import type { PullRequestSubtab } from "@/shell/pullRequestPanelView";

import {
  REVIEW_THREADS_BACKSTOP_MS,
  REVIEW_THREADS_POLL_MS,
  reviewThreadsPollInterval,
  reviewThreadsWanted,
} from "./reviewThreadReads";

const ready = { active: true, readable: true, hasPr: true };
const tabs: PullRequestSubtab[] = ["summary", "comments", "commits", "changes"];

describe("reviewThreadsWanted", () => {
  it("reads threads on the new page's Overview, Comments and Changes, never its Commits", () => {
    const wanted = tabs.filter((tab) => reviewThreadsWanted({ ...ready, tab, newPage: true }));
    expect(wanted).toEqual(["summary", "comments", "changes"]);
  });

  it("reads them only on Changes on the classic page", () => {
    const wanted = tabs.filter((tab) => reviewThreadsWanted({ ...ready, tab, newPage: false }));
    expect(wanted).toEqual(["changes"]);
  });

  it("reads nothing while hidden, unreadable or without a pull request", () => {
    for (const blocked of [{ active: false }, { readable: false }, { hasPr: false }]) {
      expect(reviewThreadsWanted({ ...ready, ...blocked, tab: "summary", newPage: true })).toBe(
        false,
      );
    }
  });
});

describe("reviewThreadsPollInterval", () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  /** A real observer polling threads as the hook does, in a window the test focuses and uses. */
  function pollThreads(readBudget: boolean, budgetMs?: number) {
    vi.useFakeTimers();
    let hasFocus = true;
    let blur = () => {};
    const focus = createGitHubPollFocus({
      focused: () => hasFocus,
      listen: (_onFocus, onBlur) => {
        blur = () => {
          hasFocus = false;
          onBlur();
        };
      },
    });
    let input = () => {};
    const idle = createGitHubPollIdle({
      listen: (onInput) => {
        input = onInput;
      },
    });
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const started = Date.now();
    const readsAt: number[] = [];
    const observer = new QueryObserver(client, {
      queryKey: ["pr-page-github-review-threads", "https://github.com/acme/app/pull/3"],
      queryFn: async () => {
        readsAt.push((Date.now() - started) / 1000);
        return { data: [] };
      },
      refetchInterval: (query) =>
        reviewThreadsPollInterval(query, readBudget, budgetMs, {
          focus,
          idle,
          budgets: createGitHubReadBudgets(),
          cooldowns: createGitHubCooldowns(),
          spreadOf: () => 0,
        }),
    });
    const unsubscribe = observer.subscribe(() => {});
    return { readsAt, blur: () => blur(), input: () => input(), stop: unsubscribe };
  }

  it("with the read budget off, reads every 10 s, unfocused or idle", async () => {
    const poll = pollThreads(false);
    poll.blur();
    await vi.advanceTimersByTimeAsync(UNFOCUSED_POLL_PAUSE_MS + IDLE_POLL_AFTER_MS + 60_000);
    poll.stop();

    const gaps = poll.readsAt.slice(1).map((at, index) => at - poll.readsAt[index]!);
    expect(new Set(gaps)).toEqual(new Set([REVIEW_THREADS_POLL_MS / 1000]));
  });

  it("with the read budget on, reads every 30 s in use, 4 times slower idle", async () => {
    const poll = pollThreads(true);
    await vi.advanceTimersByTimeAsync(90_000);
    expect(poll.readsAt).toEqual([0, 30, 60, 90]);
    await vi.advanceTimersByTimeAsync(IDLE_POLL_AFTER_MS + 10 * 60_000);
    poll.stop();

    const gaps = poll.readsAt.slice(1).map((at, index) => at - poll.readsAt[index]!);
    expect(gaps.slice(-2)).toEqual([30 * IDLE_POLL_FACTOR, 30 * IDLE_POLL_FACTOR]);
  });

  it("with the read budget on, stops 2 minutes after the window loses focus", async () => {
    const poll = pollThreads(true);
    await vi.advanceTimersByTimeAsync(10_000);
    poll.input();
    poll.blur();
    await vi.advanceTimersByTimeAsync(UNFOCUSED_POLL_PAUSE_MS + 20 * 60_000);
    poll.stop();

    expect(poll.readsAt).toEqual([0, 30, 60, 90, 120]);
  });

  it("with the read budget on, takes the new page's 5 minute backstop", async () => {
    const poll = pollThreads(true, REVIEW_THREADS_BACKSTOP_MS);
    await vi.advanceTimersByTimeAsync(2 * 60_000 + 1);
    poll.input();
    await vi.advanceTimersByTimeAsync(3 * 60_000);
    poll.stop();

    expect(poll.readsAt).toEqual([0, 300]);
  });
});
