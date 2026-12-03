import { QueryClient, QueryClientProvider, QueryObserver } from "@tanstack/react-query";
import { act, render as rtlRender, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { StackNode, StackParse } from "@/lib/pullRequestStacks/stackModel";
import {
  STACK_WARMUP_CHANGES_PHASE,
  STACK_WARMUP_DETAILS_PHASE,
  STACK_WARMUP_GAP_MS,
  STACK_WARMUP_IN_FLIGHT,
} from "@/lib/pullRequestStacks/stackWarmup";
import type * as UsePullRequestsModule from "@/newPullRequestPage/hooks/usePullRequests";
import {
  pullRequestChangedFilesQueryOptions,
  pullRequestDiffQueryOptions,
  pullRequestInfoQueryOptions,
} from "@/newPullRequestPage/hooks/usePullRequests";

import type { PullRequestStackView } from "./usePullRequestStack";
import {
  hostReadAheadHolds,
  resetStackWarmupQueues,
  STACK_WARMUP_MEMBERS,
  stackWarmupMembers,
  stackWarmupReads,
  usePullRequestStackWarmup,
} from "./usePullRequestStackWarmup";

const SESSION = "s-stack";
const CONTEXT = {
  conversationId: SESSION,
  hostServeable: true,
  sessionFree: null,
  retry: () => false,
};

// The session's host, as the reads ahead reach it: each call by what it reads and for which PR.
const host = vi.hoisted(() => ({
  calls: [] as { read: string; url: string; revision?: string; at: number }[],
  inFlight: 0,
  mostInFlight: 0,
  failing: false,
  /** Answers wait for `release` while set, so a test can act with reads still out. */
  held: false,
  waiting: [] as (() => void)[],
  release() {
    for (const answer of this.waiting.splice(0)) answer();
  },
  async answer<T>(read: string, url: string, value: T, revision?: string): Promise<T> {
    this.calls.push({ read, url, revision, at: Date.now() });
    this.inFlight += 1;
    this.mostInFlight = Math.max(this.mostInFlight, this.inFlight);
    try {
      if (this.held) {
        await new Promise<void>((resolve) => {
          this.waiting.push(resolve);
        });
      }
      if (this.failing) throw new Error("GitHub could not load the PR. Refresh to retry.");
      return value;
    } finally {
      this.inFlight -= 1;
    }
  },
}));
const v2 = vi.hoisted(() => ({ on: true }));

vi.mock("@/lib/workspaceSurfaces", () => ({ usePullRequestsV2: () => v2.on }));
// The reads keep their real keys, so a read ahead lands where each member's own view looks;
// only the host behind them is this test's.
vi.mock("@/newPullRequestPage/hooks/usePullRequests", async (importOriginal) => {
  const real = await importOriginal<typeof UsePullRequestsModule>();
  const revisionOf = (number: number) => `base-${number}:head-${number}`;
  return {
    ...real,
    usePullRequestQueryContext: () => CONTEXT,
    pullRequestInfoQueryOptions: (...args: Parameters<typeof real.pullRequestInfoQueryOptions>) => {
      const options = real.pullRequestInfoQueryOptions(...args);
      const url = args[1]!.prUrl!;
      const number = Number(url.split("/").pop());
      const [base_sha, head_sha] = revisionOf(number).split(":");
      return {
        ...options,
        queryFn: () => host.answer("info", url, { pr: { url, base_sha, head_sha } } as never),
      };
    },
    pullRequestChangedFilesQueryOptions: (
      ...args: Parameters<typeof real.pullRequestChangedFilesQueryOptions>
    ) => ({
      ...real.pullRequestChangedFilesQueryOptions(...args),
      queryFn: () => host.answer("files", args[1]!, { files: [] } as never, args[2]),
    }),
    pullRequestDiffQueryOptions: (
      ...args: Parameters<typeof real.pullRequestDiffQueryOptions>
    ) => ({
      ...real.pullRequestDiffQueryOptions(...args),
      queryFn: () => host.answer("patch", args[1]!, { patch: "" } as never, args[2]),
    }),
  };
});

const urlOf = (number: number) => `https://github.com/acme/app/pull/${number}`;

/** A straight stack of `count` PRs from 100 up, read as PR `self`'s. */
function stackOf(count: number, self: number, subtab?: "changes"): PullRequestStackView {
  const nodes: StackNode[] = Array.from({ length: count }, (_, index) => ({
    depth: index,
    parentIndex: index === 0 ? null : index - 1,
    branch: `stack/${100 + index}`,
    ref: {
      url: urlOf(100 + index),
      host: "github.com",
      repository: "acme/app",
      number: 100 + index,
    },
    external: false,
    markers: { current: 100 + index === self, merged: false },
  }));
  const parse = {
    format: "example-stack",
    nodes,
    dependency: null,
    selfIndex: self - 100,
    trust: "tolerated",
    tolerances: [],
  } as StackParse;
  return { parse, ...(subtab ? { subtab } : {}) } as PullRequestStackView;
}

/** Let `ms` of real time pass, as the queue paces by it. */
const pause = (ms: number) =>
  new Promise<void>((resolve) => {
    setTimeout(resolve, ms);
  });

let queryClient: QueryClient;
const wrapper = ({ children }: { children: ReactNode }) => (
  <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
);
const calls = () => host.calls.map(({ read, url }) => `${read} ${url.split("/").pop()}`);

beforeEach(() => {
  queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  host.calls = [];
  host.inFlight = 0;
  host.mostInFlight = 0;
  host.failing = false;
  host.held = false;
  host.waiting = [];
  v2.on = true;
  resetStackWarmupQueues();
});

afterEach(() => {
  host.release();
  vi.useRealTimers();
  queryClient.clear();
});

describe("stackWarmupMembers", () => {
  const numbers = (urls: string[]) => urls.map((url) => Number(url.split("/").pop()));
  const every = () => true;

  it("reads the two nearest on each side of the open PR, nearest first", () => {
    expect(STACK_WARMUP_MEMBERS).toBe(4);
    expect(numbers(stackWarmupMembers(stackOf(9, 104).parse, every))).toEqual([103, 105, 102, 106]);
  });

  it("fills from the side with more when the other has fewer than two", () => {
    expect(numbers(stackWarmupMembers(stackOf(7, 100).parse, every))).toEqual([101, 102, 103, 104]);
    expect(numbers(stackWarmupMembers(stackOf(7, 101).parse, every))).toEqual([100, 102, 103, 104]);
    expect(numbers(stackWarmupMembers(stackOf(7, 106).parse, every))).toEqual([105, 104, 103, 102]);
  });

  it("counts only members this view reads, so an unlinked one leaves its place to the next", () => {
    const unlinked = new Set([urlOf(103), urlOf(105)]);
    const linked = (url: string) => !unlinked.has(url);
    expect(numbers(stackWarmupMembers(stackOf(9, 104).parse, linked))).toEqual([
      102, 106, 101, 107,
    ]);
  });
});

describe("stackWarmupReads", () => {
  const readsFor = (members: number[]) =>
    stackWarmupReads(members.map(urlOf), { queryClient, context: CONTEXT });

  it("reads each member's details first, then its files and patch at the revision they give", async () => {
    const [nearest, farther] = readsFor([101, 102]);
    expect([nearest!.phase, farther!.phase]).toEqual([
      STACK_WARMUP_DETAILS_PHASE,
      STACK_WARMUP_DETAILS_PHASE,
    ]);
    expect([nearest!.rank, farther!.rank]).toEqual([0, 1]);

    const changes = await nearest!.run();
    expect(changes.map((read) => [read.phase, read.member])).toEqual([
      [STACK_WARMUP_CHANGES_PHASE, urlOf(101)],
      [STACK_WARMUP_CHANGES_PHASE, urlOf(101)],
    ]);
    await Promise.all(changes.map((read) => read.run()));
    expect(host.calls.map(({ read, revision }) => [read, revision])).toEqual([
      ["info", undefined],
      ["files", "base-101:head-101"],
      ["patch", "base-101:head-101"],
    ]);
    // Each answer is where the member's own view reads it.
    const revision = "base-101:head-101";
    expect(
      queryClient.getQueryData(
        pullRequestInfoQueryOptions(CONTEXT, { prUrl: urlOf(101) }).queryKey,
      ),
    ).toBeDefined();
    expect(
      queryClient.getQueryData(
        pullRequestChangedFilesQueryOptions(SESSION, urlOf(101), revision).queryKey,
      ),
    ).toBeDefined();
    expect(
      queryClient.getQueryData(pullRequestDiffQueryOptions(SESSION, urlOf(101), revision).queryKey),
    ).toBeDefined();
  });

  it("needs no request for what's already read and fresh", async () => {
    const [details] = readsFor([101]);
    await Promise.all((await details!.run()).map((read) => read.run()));
    const [again] = readsFor([101]);
    expect(again!.settled()).toBe(true);
    for (const read of await again!.run()) expect(read.settled()).toBe(true);
  });

  it("looks for a fresh answer without adding anything to the cache", () => {
    const [details] = readsFor([101]);
    expect(details!.settled()).toBe(false);
    expect(queryClient.getQueryCache().getAll()).toEqual([]);
  });

  it("holds only the host a session-free view reads the failed member through", async () => {
    const scope = {
      id: "scope-free",
      linkingSessionOf: (url: string) => ({ id: url === urlOf(101) ? "s-a" : "s-b" }) as never,
    };
    const context = { ...CONTEXT, conversationId: scope.id, sessionFree: scope };
    host.failing = true;
    const [failed, other] = stackWarmupReads([urlOf(101), urlOf(102)], { queryClient, context });
    await expect(failed!.run()).rejects.toThrow();
    expect(hostReadAheadHolds.heldUntil("s-a")).not.toBeNull();
    expect(hostReadAheadHolds.heldUntil("s-b")).toBeNull();
    expect(hostReadAheadHolds.heldUntil(scope.id)).toBeNull();
    // The held host's reads aren't sent; the other host's still are.
    expect(failed!.admit!()).toBe(false);
    expect(other!.admit!()).toBe(true);
  });

  it("holds reads through the host after one fails, until one answers after the hold", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    host.failing = true;
    const [details] = readsFor([101]);
    await expect(details!.run()).rejects.toThrow();
    const until = hostReadAheadHolds.heldUntil(SESSION);
    expect(until).toBeGreaterThan(Date.now());
    // Only this session's host waits.
    expect(hostReadAheadHolds.heldUntil("s-other")).toBeNull();

    // After the hold, the next read answers, and nothing holds the host any more.
    vi.setSystemTime(until! + 1);
    host.failing = false;
    await readsFor([101])[0]!.run();
    expect(hostReadAheadHolds.phase(SESSION)).toBeNull();
  });

  it("keeps backing off when the read after a hold is answered from cache, then fails", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    host.failing = true;
    await expect(readsFor([101])[0]!.run()).rejects.toThrow();
    const first = hostReadAheadHolds.heldUntil(SESSION)! - Date.now();

    // After the hold, a read the cache answers says nothing about the host.
    vi.setSystemTime(Date.now() + first + 1);
    const cached = pullRequestInfoQueryOptions(CONTEXT, { prUrl: urlOf(102) });
    queryClient.setQueryData(cached.queryKey, { pr: { url: urlOf(102) } } as never);
    const sent = host.calls.length;
    await readsFor([102])[0]!.run();
    expect(host.calls).toHaveLength(sent);
    expect(hostReadAheadHolds.phase(SESSION)).not.toBeNull();

    // The next read the host fails holds it twice as long.
    await expect(readsFor([103])[0]!.run()).rejects.toThrow();
    const second = hostReadAheadHolds.heldUntil(SESSION)! - Date.now();
    expect(second).toBeGreaterThanOrEqual(2 * 60_000);
    expect(second).toBeGreaterThan(first);
  });

  it("doesn't hold the host for a read something else cancelled", async () => {
    host.held = true;
    const running = readsFor([101])[0]!.run();
    await waitFor(() => expect(host.calls).toHaveLength(1));
    const info = pullRequestInfoQueryOptions(CONTEXT, { prUrl: urlOf(101) });
    await queryClient.cancelQueries({ queryKey: info.queryKey });
    await expect(running).rejects.toThrow();
    expect(hostReadAheadHolds.heldUntil(SESSION)).toBeNull();
  });
});

describe("usePullRequestStackWarmup", () => {
  const everyMember = () => true;
  const render = (props: {
    stack: PullRequestStackView | null;
    active: boolean;
    readable?: (url: string) => boolean;
  }) =>
    renderHook(
      (current) =>
        usePullRequestStackWarmup({
          readable: everyMember,
          ...current,
          conversationId: SESSION,
        }),
      { initialProps: props, wrapper },
    );

  it("reads the other members ahead, nearest first, two at a time and spaced out", async () => {
    // PR 101 of 100–102: 100 below it, then 102 on top.
    render({ stack: stackOf(3, 101), active: true });
    await waitFor(() => expect(host.calls).toHaveLength(6), { timeout: 5_000 });
    expect(calls().slice(0, 2)).toEqual(["info 100", "info 102"]);
    expect(calls().slice(2).sort()).toEqual(["files 100", "files 102", "patch 100", "patch 102"]);
    expect(host.mostInFlight).toBeLessThanOrEqual(STACK_WARMUP_IN_FLIGHT);
    const starts = host.calls.map(({ at }) => at);
    for (let index = 1; index < starts.length; index += 1) {
      // The queue spaces its requests at least this far apart (timers may fire a little early).
      expect(starts[index]! - starts[index - 1]!).toBeGreaterThanOrEqual(STACK_WARMUP_GAP_MS - 20);
    }
  }, 10_000);

  it("reads nothing ahead without Pull Requests v2, or for a PR outside a stack", async () => {
    v2.on = false;
    render({ stack: stackOf(3, 101), active: true });
    v2.on = true;
    render({ stack: null, active: true });
    await pause(STACK_WARMUP_GAP_MS * 2);
    expect(host.calls).toEqual([]);
  });

  it("reads only the members this view shows, as its session links them", async () => {
    // PR 100 of 100–102, in a view where only 101 is linked: 102 is left to its own view.
    const linked = (url: string) => url === urlOf(101);
    const view = render({ stack: stackOf(3, 100), active: true, readable: linked });
    await waitFor(() => expect(host.calls).toHaveLength(3), { timeout: 3_000 });
    await pause(STACK_WARMUP_GAP_MS * 2);
    expect(calls().sort()).toEqual(["files 101", "info 101", "patch 101"]);
    expect(view.result.current(urlOf(102))).toBeNull();
  });

  it("reads a member linked after the stack showed, and stops reading one unlinked", async () => {
    // PR 100 of 100–102, where only 101 is linked at first; the stack itself stays as it was.
    const stack = stackOf(3, 100);
    const view = render({ stack, active: true, readable: (url) => url === urlOf(101) });
    await waitFor(() => expect(host.calls).toHaveLength(3), { timeout: 3_000 });
    // 102 is linked: it's read too, and 101, fresh already, isn't read again.
    const both = new Set([urlOf(101), urlOf(102)]);
    view.rerender({ stack, active: true, readable: (url) => both.has(url) });
    await waitFor(() => expect(host.calls).toHaveLength(6), { timeout: 3_000 });
    expect(calls().slice(3).sort()).toEqual(["files 102", "info 102", "patch 102"]);
  }, 10_000);

  it("asks again just before each read goes, so a member unlinked meanwhile isn't read", async () => {
    // PR 100 of 100–103; the links change under the same rule, before 103's turn.
    host.held = true;
    const linked = new Set([urlOf(101), urlOf(102), urlOf(103)]);
    render({ stack: stackOf(4, 100), active: true, readable: (url) => linked.has(url) });
    await waitFor(() => expect(host.calls).toHaveLength(2), { timeout: 3_000 });
    linked.delete(urlOf(103));
    host.held = false;
    act(() => host.release());
    await waitFor(() => expect(host.calls).toHaveLength(6), { timeout: 5_000 });
    await pause(STACK_WARMUP_GAP_MS * 3);
    expect(calls().filter((call) => call.endsWith(" 103"))).toEqual([]);
  }, 10_000);

  it("keeps a neighbour's read under way as the stack moves to another member", async () => {
    // From 101 (reading 100 and 102) to 100 (reading 101 and 102): 102 is wanted by both.
    host.held = true;
    const MemberView = ({ self }: { self: number }) => {
      usePullRequestStackWarmup({
        stack: stackOf(3, self),
        conversationId: SESSION,
        active: true,
        readable: everyMember,
      });
      return null;
    };
    const view = rtlRender(<MemberView key={101} self={101} />, { wrapper });
    await waitFor(() => expect(host.calls).toHaveLength(2), { timeout: 3_000 });
    view.rerender(<MemberView key={100} self={100} />);
    host.held = false;
    act(() => host.release());
    await waitFor(() => expect(calls()).toContain("patch 102"), { timeout: 5_000 });
    await pause(STACK_WARMUP_GAP_MS * 3);
    expect(calls().filter((call) => call === "info 102")).toHaveLength(1);
  }, 10_000);

  it("leaves a member's waiting reads once it's unlinked", async () => {
    host.held = true;
    const both = new Set([urlOf(101), urlOf(102)]);
    const view = render({ stack: stackOf(3, 100), active: true, readable: (url) => both.has(url) });
    await waitFor(() => expect(host.calls).toHaveLength(2), { timeout: 3_000 });
    view.rerender({ stack: stackOf(3, 100), active: true, readable: (url) => url === urlOf(101) });
    act(() => host.release());
    host.held = false;
    await waitFor(() => expect(host.calls).toHaveLength(4), { timeout: 3_000 });
    await pause(STACK_WARMUP_GAP_MS * 3);
    // 102's details were out already; its files and patch never went.
    expect(calls().sort()).toEqual(["files 101", "info 101", "info 102", "patch 101"]);
  }, 10_000);

  it("starts no new reads once the view stops showing, and lets those under way fill the cache", async () => {
    host.held = true;
    const view = render({ stack: stackOf(3, 101), active: true });
    await waitFor(() => expect(host.calls).toHaveLength(2), { timeout: 3_000 });
    view.rerender({ stack: stackOf(3, 101), active: false });
    act(() => host.release());
    await pause(STACK_WARMUP_GAP_MS * 3);
    // The two details reads were out already: they finished, and nothing after them went.
    expect(calls()).toEqual(["info 100", "info 102"]);
    for (const member of [100, 102]) {
      const info = pullRequestInfoQueryOptions(CONTEXT, { prUrl: urlOf(member) });
      expect(queryClient.getQueryState(info.queryKey)?.status).toBe("success");
    }
  }, 10_000);

  it("never cancels the user's own read or Refresh of a member it lets go of", async () => {
    // The user's view of 100 is open and its Refresh is under way as the read ahead stops.
    host.held = true;
    const info = pullRequestInfoQueryOptions(CONTEXT, { prUrl: urlOf(100) });
    const userView = new QueryObserver(queryClient, info as never);
    const stopWatching = userView.subscribe(() => {});
    const view = render({ stack: stackOf(3, 101), active: true });
    await waitFor(() => expect(calls()).toContain("info 102"), { timeout: 3_000 });
    const refresh = userView.refetch();
    view.unmount();
    host.held = false;
    act(() => host.release());
    const refreshed = await refresh;
    stopWatching();
    expect(refreshed.status).toBe("success");
    expect(refreshed.error).toBeNull();
    expect(refreshed.data).toBeDefined();
  }, 10_000);

  it("stops reading ahead once the window is hidden, letting go of what's waiting", async () => {
    let visibility: DocumentVisibilityState = "visible";
    const shown = vi.spyOn(document, "visibilityState", "get").mockImplementation(() => visibility);
    try {
      host.held = true;
      render({ stack: stackOf(3, 101), active: true });
      await waitFor(() => expect(host.calls).toHaveLength(2), { timeout: 3_000 });
      act(() => {
        visibility = "hidden";
        document.dispatchEvent(new Event("visibilitychange"));
      });
      act(() => host.release());
      await pause(STACK_WARMUP_GAP_MS * 3);
      // The two details reads were out already; their files and patches never went.
      expect(calls()).toEqual(["info 100", "info 102"]);
    } finally {
      shown.mockRestore();
    }
  }, 10_000);

  it("moves a member's reads first while the user rests on its row", async () => {
    // PR 100 of 100–103 reads 101, 102, then 103; resting on 103 moves it ahead.
    const view = render({ stack: stackOf(4, 100), active: true });
    const endInterest = view.result.current(urlOf(103));
    expect(endInterest).toBeTypeOf("function");
    await waitFor(() => expect(host.calls.length).toBeGreaterThan(0), { timeout: 3_000 });
    expect(calls()[0]).toBe("info 103");
    endInterest!();
    // A PR outside the stack has nothing to move.
    expect(view.result.current(urlOf(200))).toBeNull();
  });

  it("on Changes, moves a member's files and patch ahead of the other members' reads too", async () => {
    // PR 100 of 100–103 opens members on Changes; resting on 103 moves all of its reads ahead.
    const view = render({ stack: stackOf(4, 100, "changes"), active: true });
    const endInterest = view.result.current(urlOf(103));
    await waitFor(() => expect(host.calls.length).toBeGreaterThanOrEqual(4), { timeout: 5_000 });
    expect(calls().slice(0, 4)).toEqual(["info 103", "files 103", "patch 103", "info 101"]);
    endInterest!();
  }, 10_000);
});
