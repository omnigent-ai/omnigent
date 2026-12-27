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
  function pollThreads(readBudget: boolean | (() => boolean), budgetMs?: number) {
    vi.useFakeTimers();
    const budgetOn = typeof readBudget === "function" ? readBudget : () => readBudget;
    let hasFocus = true;
    let blur = () => {};
    let refocus = () => {};
    const focus = createGitHubPollFocus({
      focused: () => hasFocus,
      listen: (onFocus, onBlur) => {
        blur = () => {
          hasFocus = false;
          onBlur();
        };
        refocus = () => {
          hasFocus = true;
          onFocus();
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
        reviewThreadsPollInterval(query, budgetOn(), budgetMs, {
          focus,
          idle,
          budgets: createGitHubReadBudgets(),
          cooldowns: createGitHubCooldowns(),
          spreadOf: () => 0,
        }),
    });
    const unsubscribe = observer.subscribe(() => {});
    return {
      readsAt,
      blur: () => blur(),
      focus: () => refocus(),
      input: () => input(),
      // A render after the flag changed works out the poll's interval again.
      rerender: () => observer.setOptions(observer.options),
      elapsed: () => (Date.now() - started) / 1000,
      stop: unsubscribe,
    };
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

  it("turned off live while paused, polls every 10 s and reads nothing extra on focus", async () => {
    let budget = true;
    const poll = pollThreads(() => budget);
    await vi.advanceTimersByTimeAsync(10_000);
    poll.input();
    poll.blur();
    // Paused 2 minutes after the blur, with the last read at 120 s.
    await vi.advanceTimersByTimeAsync(UNFOCUSED_POLL_PAUSE_MS + 5 * 60_000);
    expect(poll.readsAt).toEqual([0, 30, 60, 90, 120]);

    budget = false;
    poll.rerender();
    // Reads at 10, 20 and 30 s after the render, as the flag off always has.
    await vi.advanceTimersByTimeAsync(35_000);
    const offGaps = poll.readsAt
      .slice(5)
      .map((at, index, reads) => (index ? at - reads[index - 1]! : 0));
    expect(offGaps.slice(1)).toEqual([10, 10]);
    // Focused 5 s after a read: as with the flag off from the start, the next read waits its 10 s.
    const lastRead = poll.readsAt.at(-1)!;
    const sinceRead = poll.elapsed() - lastRead;
    await vi.advanceTimersByTimeAsync(((sinceRead <= 5 ? 5 : 15) - sinceRead) * 1000);
    const beforeFocus = poll.readsAt.length;
    poll.focus();
    await vi.advanceTimersByTimeAsync(1);
    expect(poll.readsAt).toHaveLength(beforeFocus);
    await vi.advanceTimersByTimeAsync(5_000);
    expect(poll.readsAt).toHaveLength(beforeFocus + 1);
    poll.stop();
  });

  it("turned off live while idle-paced in a focused window, reads nothing extra on input", async () => {
    let budget = true;
    const poll = pollThreads(() => budget);
    // Focused and unused: idle pacing slows the 30 s poll 4 times.
    await vi.advanceTimersByTimeAsync(IDLE_POLL_AFTER_MS + 6 * 60_000);
    const gaps = poll.readsAt.slice(1).map((at, index) => at - poll.readsAt[index]!);
    expect(gaps.at(-1)).toBe(30 * IDLE_POLL_FACTOR);
    // At least 30 s past the last read, so an idle hold left over would read on input.
    const sinceRead = poll.elapsed() - poll.readsAt.at(-1)!;
    if (sinceRead < 31) await vi.advanceTimersByTimeAsync((31 - sinceRead) * 1000);

    budget = false;
    poll.rerender();
    const beforeInput = poll.readsAt.length;
    poll.input();
    await vi.advanceTimersByTimeAsync(1);
    expect(poll.readsAt).toHaveLength(beforeInput);
    // As with the flag off from the start, the next read is 10 s after the render.
    await vi.advanceTimersByTimeAsync(10_000);
    expect(poll.readsAt).toHaveLength(beforeInput + 1);
    poll.stop();
  });
});
