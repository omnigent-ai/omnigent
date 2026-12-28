// With `github_read_budget` on, the open PR's own poll in a session that tracks its PRs reads
// every 2 minutes rather than 10 s, or every 10 s where the user chose Faster, and slows further
// while nobody uses the window.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook } from "@testing-library/react";
import { createElement, type ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type * as CapabilitiesModule from "@/lib/capabilities";

vi.mock("@/hooks/RunnerHealthProvider", () => ({
  useSessionRunnerOnline: () => true,
  useSessionHostOnline: () => true,
}));
vi.mock("@/store/chatStore", () => ({
  useChatStore: (selector: unknown) =>
    typeof selector === "function"
      ? (selector as (state: { conversationId: null; sessionStatus: "idle" }) => unknown)({
          conversationId: null,
          sessionStatus: "idle",
        })
      : undefined,
}));
// The `github_read_budget` flag, read at each use.
const budget = vi.hoisted(() => ({ on: true }));
vi.mock("@/lib/capabilities", async (importOriginal) => ({
  ...(await importOriginal<typeof CapabilitiesModule>()),
  githubReadBudgetEnabled: () => budget.on,
}));
vi.mock("@/lib/pullRequestRpc", async (importOriginal) =>
  (await import("@/test/pullRequestRpcOverRest")).pullRequestRpcOverRest(await importOriginal()),
);

import { IDLE_POLL_AFTER_MS, IDLE_POLL_FACTOR } from "@/lib/githubPollIdle";
import { CHECKS_FAST_POLL_MS, CHECKS_SLOW_POLL_MS } from "@/lib/pullRequestChecksPacing";
import { resetHostTransportRecovery } from "@/lib/hostTransportRecovery";
import {
  type PullRequestRefreshChoice,
  pullRequestRefreshPreference,
} from "@/lib/pullRequestRefreshPreference";
import { usePullRequestInfo } from "./usePullRequests";

const PR = "https://github.com/acme/app/pull/7";

beforeEach(() => {
  // A focused window, so only idle pacing applies (jsdom's window is never focused).
  vi.spyOn(document, "hasFocus").mockReturnValue(true);
});

afterEach(() => {
  cleanup();
  budget.on = true;
  window.localStorage.clear();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  resetHostTransportRecovery();
});

const SETTLED_CHECKS = () => ({ passing: 1, failing: 0, pending: 0, total: 1, runs: [] });

/** The open PR's poll for `ms`, then `after` once it ran; returns the waits between its reads. */
async function openPullRequestReadGaps(
  ms: number,
  after?: () => void,
  checks: (read: number) => Record<string, unknown> = SETTLED_CHECKS,
): Promise<number[]> {
  vi.useFakeTimers();
  const readsAt: number[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => {
      readsAt.push(Date.now());
      return new Response(
        JSON.stringify({
          object: "session.github.info",
          available: true,
          provider: "github",
          gh_available: true,
          authenticated: true,
          tracking_available: true,
          repo: { name_with_owner: "acme/app" },
          selected_pr_url: PR,
          pr: {
            number: 7,
            title: "Add offline PRs",
            state: "OPEN",
            url: PR,
            is_draft: false,
            author: "octocat",
            base_ref: "main",
            head_ref: "feature",
            head_sha: "a1",
            checks: checks(readsAt.length),
          },
        }),
      );
    }),
  );
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: { children: ReactNode }) =>
    createElement(QueryClientProvider, { client }, children);
  renderHook(() => usePullRequestInfo("session", { poll: true, prUrl: PR }), { wrapper });
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
  if (after) {
    act(after);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(ms);
    });
  }
  client.clear();
  return readsAt.slice(1).map((at, index) => at - readsAt[index]!);
}

it.each([
  [true, 120_000],
  [false, 10_000],
])("with the flag %s, the open PR reads every %i ms in a window in use", async (on, every) => {
  budget.on = on;
  const gaps = await openPullRequestReadGaps(IDLE_POLL_AFTER_MS - 1);
  expect(gaps.length).toBeGreaterThan(0);
  expect(new Set(gaps)).toEqual(new Set([every]));
});

it.each([
  [true, 120_000 * IDLE_POLL_FACTOR],
  [false, 10_000],
])("with the flag %s, the open PR reads every %i ms in an idle window", async (on, every) => {
  budget.on = on;
  const gaps = await openPullRequestReadGaps(IDLE_POLL_AFTER_MS + 40 * 60_000);
  expect(gaps.slice(-3)).toEqual([every, every, every]);
});

it("with the flag on, an open PR whose checks keep changing reads every 5 s in an idle window", async () => {
  // Each read finds one more check done, so the checks poll stays in its fast phase.
  const gaps = await openPullRequestReadGaps(
    IDLE_POLL_AFTER_MS + 2 * 60_000,
    undefined,
    (read) => ({
      passing: read,
      failing: 0,
      pending: 1,
      total: read + 1,
      runs: [],
    }),
  );
  expect(gaps.slice(-3)).toEqual([CHECKS_FAST_POLL_MS, CHECKS_FAST_POLL_MS, CHECKS_FAST_POLL_MS]);
});

it.each([
  [true, CHECKS_SLOW_POLL_MS * IDLE_POLL_FACTOR],
  [false, CHECKS_SLOW_POLL_MS],
])(
  "with the flag %s, an open PR whose checks stay pending reads every %i ms in an idle window",
  async (on, every) => {
    budget.on = on;
    // The same pending check every read: the checks poll leaves its fast phase after 2 minutes.
    const gaps = await openPullRequestReadGaps(IDLE_POLL_AFTER_MS + 20 * 60_000, undefined, () => ({
      passing: 0,
      failing: 0,
      pending: 1,
      total: 1,
      runs: [],
    }));
    expect(gaps.slice(-3)).toEqual([every, every, every]);
  },
);

it.each<[boolean, PullRequestRefreshChoice, number]>([
  [true, "standard", 120_000],
  [true, "faster", 10_000],
  [false, "standard", 10_000],
  [false, "faster", 10_000],
])(
  "with the flag %s and the %s refresh, the open PR reads every %i ms in a window in use",
  async (on, choice, every) => {
    budget.on = on;
    pullRequestRefreshPreference.write(choice);
    const gaps = await openPullRequestReadGaps(IDLE_POLL_AFTER_MS - 1);
    expect(gaps.length).toBeGreaterThan(0);
    expect(new Set(gaps)).toEqual(new Set([every]));
  },
);

it("with the faster refresh, the open PR still slows in an idle window", async () => {
  pullRequestRefreshPreference.write("faster");
  const gaps = await openPullRequestReadGaps(IDLE_POLL_AFTER_MS + 10 * 60_000);
  expect(gaps.slice(-3)).toEqual(Array(3).fill(10_000 * IDLE_POLL_FACTOR));
});

it("takes a change of the refresh choice at once, without a reload", async () => {
  // A minute on each choice, well before the window counts as idle.
  const gaps = await openPullRequestReadGaps(60_000, () =>
    pullRequestRefreshPreference.write("faster"),
  );
  // Standard reads at 0 s and next at 120 s; chosen at 60 s, Faster reads next at 70 s.
  expect(gaps).toEqual([70_000, ...Array(5).fill(10_000)]);
});
