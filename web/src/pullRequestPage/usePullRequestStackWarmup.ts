// Reads nearby stack members ahead (details, then files and patch) under their own views' keys,
// so switching members shows them at once without reading anything fresh again.

import {
  hashKey,
  type Query,
  type QueryClient,
  type QueryKey,
  type QueryObserverOptions,
  isCancelledError,
  useQueryClient,
} from "@tanstack/react-query";
import { useCallback, useEffect, useMemo, useRef, useSyncExternalStore } from "react";

import { readAhead } from "@/hooks/pullRequestReadPriority";
import { createGitHubCooldowns } from "@/lib/githubCooldown";
import {
  clearHostTransportRecovery,
  hostTransportFailures,
  isHostTransportError,
} from "@/lib/hostTransportRecovery";
import { runInIdleSlices } from "@/lib/idleWork";
import {
  createSpeculativeSlots,
  createStackWarmupQueue,
  STACK_WARMUP_CHANGES_PHASE,
  STACK_WARMUP_DETAILS_PHASE,
  type StackReadAhead,
  type StackWarmupPacing,
  type StackWarmupQueue,
  type StackWarmupRead,
  stackWarmupOrder,
} from "@/lib/pullRequestStacks/stackWarmup";
import { usePullRequestsV2 } from "@/lib/workspaceSurfaces";
import { pullRequestReadSessionOf } from "@/newPullRequestPage/hooks/pullRequestReadSession";
import {
  pullRequestChangedFilesQueryOptions,
  pullRequestDiffQueryOptions,
  pullRequestInfoQueryOptions,
  type PullRequestInfo,
  pullRequestPatchRevision,
  usePullRequestQueryContext,
} from "@/newPullRequestPage/hooks/usePullRequests";

import type { StackParse } from "@/lib/pullRequestStacks/stackModel";

import type { PullRequestStackView } from "./usePullRequestStack";

/** The most members one open PR reads ahead: each costs 3 host reads, 9 `gh` calls. */
export const STACK_WARMUP_MEMBERS = 4;

/**
 * The `readable` members to read ahead, nearest first: up to half the allowance below the open
 * PR and half above it, the rest from whichever side has more.
 */
export function stackWarmupMembers(
  parse: StackParse,
  readable: (url: string) => boolean,
  limit: number = STACK_WARMUP_MEMBERS,
): string[] {
  const indexOf = new Map(parse.nodes.map((node, index) => [node.ref?.url, index]));
  const nearest = stackWarmupOrder(parse).filter(readable);
  const below = nearest.filter((url) => indexOf.get(url)! < parse.selfIndex);
  const above = nearest.filter((url) => indexOf.get(url)! > parse.selfIndex);
  const half = Math.floor(limit / 2);
  const chosen = new Set([...below.slice(0, half), ...above.slice(0, half)]);
  for (const url of nearest) {
    if (chosen.size >= limit) break;
    chosen.add(url);
  }
  return nearest.filter((url) => chosen.has(url));
}

type PullRequestQueryContext = ReturnType<typeof usePullRequestQueryContext>;

const subscribeVisibility = (onChange: () => void) => {
  document.addEventListener("visibilitychange", onChange);
  return () => document.removeEventListener("visibilitychange", onChange);
};
const documentVisible = () => document.visibilityState === "visible";

/**
 * Reads ahead through a session's host wait here after one fails. The host doesn't say when
 * GitHub limited a read, so any failure holds them, a minute at first and longer each time it
 * fails again, until one answers. Its own store, so these holds never show as GitHub's limit.
 */
export const hostReadAheadHolds = createGitHubCooldowns();

/** The queue's pace for reads through `sessionId`'s host: held after a failure, else steady. */
export function hostReadAheadPacing(sessionId: string): StackWarmupPacing {
  return {
    budget: () => ({ pace: "normal" }),
    cooldownUntil: () => hostReadAheadHolds.heldUntil(sessionId),
    onBudgetEased: (listener) => hostReadAheadHolds.subscribe(listener),
    now: () => Date.now(),
    whenIdle: (work) =>
      runInIdleSlices(() => {
        work();
        return true;
      }),
    setTimer: (work, ms) => {
      const handle = setTimeout(work, ms);
      return () => clearTimeout(handle);
    },
  };
}

// One queue per session reads go through, so its pace and holds count every read ahead made
// through that host; every queue shares the window's allowance of requests ahead.
const queues = new Map<string, StackWarmupQueue>();
let windowSlots = createSpeculativeSlots();

/** The queue that reads ahead through `sessionId`'s host. */
export function stackWarmupQueueFor(sessionId: string): StackWarmupQueue {
  let queue = queues.get(sessionId);
  if (!queue) {
    queue = createStackWarmupQueue(hostReadAheadPacing(sessionId), windowSlots);
    queues.set(sessionId, queue);
  }
  return queue;
}

/** Forget every queue and hold, for tests. */
export function resetStackWarmupQueues(): void {
  queues.clear();
  windowSlots = createSpeculativeSlots();
  hostReadAheadHolds.reset();
}

/**
 * Whether what `options` reads is cached and fresh, so reading it ahead needs no request: by
 * the same staleness, function or number, that its view's own read goes by. Only looks.
 */
function fresh<QueryFnData, Data, Key extends QueryKey>(
  queryClient: QueryClient,
  options: QueryObserverOptions<QueryFnData, Error, Data, QueryFnData, Key>,
): boolean {
  const { queryHash, staleTime } = queryClient.defaultQueryOptions(options);
  const query = queryClient.getQueryCache().get(queryHash) as
    Query<QueryFnData, Error, QueryFnData, Key> | undefined;
  if (!query) return false;
  return !query.isStaleByTime(typeof staleTime === "function" ? staleTime(query) : staleTime);
}

/**
 * Run one read ahead of `queryKey` through `holdKey`'s host: a failure holds that host's reads
 * ahead, and only a new answer from the host ends the hold, not one already cached. A read that
 * something else cancelled isn't a failure.
 */
async function heldOnFailure<T>(
  queryClient: QueryClient,
  holdKey: string,
  queryKey: QueryKey,
  read: () => Promise<T>,
): Promise<T> {
  const answeredAt = () => queryClient.getQueryState(queryKey)?.dataUpdatedAt ?? 0;
  const before = answeredAt();
  try {
    const answer = await read();
    if (answeredAt() > before) hostReadAheadHolds.answered(holdKey);
    return answer;
  } catch (error) {
    if (!isCancelledError(error)) hostReadAheadHolds.rateLimited(holdKey, null);
    throw error;
  }
}

/** Read `options` ahead through `holdKey`'s host, which a failure holds. */
function sendAhead<Data, Key extends QueryKey>(
  queryClient: QueryClient,
  holdKey: string,
  options: QueryObserverOptions<Data, Error, Data, Data, Key> & { queryKey: Key },
): Promise<Data> {
  return heldOnFailure(queryClient, holdKey, options.queryKey, () =>
    readAhead(queryClient, options.queryKey, () => queryClient.fetchQuery(options)),
  );
}

/**
 * The reads ahead of what `member`'s Changes shows at `revision`, its changed files and its
 * patch, read through `holdKey`'s host under the keys its own view reads.
 */
export function changesReadsAhead(
  queryClient: QueryClient,
  {
    member,
    rank,
    holdKey,
    readSession,
    revision,
    admit,
  }: {
    member: string;
    /** Its place among the reads ahead, nearest first. */
    rank: number;
    holdKey: string;
    /** The session its view reads through. */
    readSession: string;
    revision: ReturnType<typeof pullRequestPatchRevision>;
    /** Whether it may still be read, asked as each read starts. */
    admit?: () => boolean;
  },
): StackWarmupRead[] {
  const changesRead = <Data, Key extends QueryKey>(
    changes: QueryObserverOptions<Data, Error, Data, Data, Key> & { queryKey: Key },
  ): StackWarmupRead => ({
    member,
    phase: STACK_WARMUP_CHANGES_PHASE,
    rank,
    ...(admit ? { admit } : {}),
    settled: () => fresh(queryClient, changes),
    run: async () => {
      await sendAhead(queryClient, holdKey, changes);
      return [];
    },
  });
  return [
    changesRead(pullRequestChangedFilesQueryOptions(readSession, member, revision)),
    changesRead(pullRequestDiffQueryOptions(readSession, member, revision)),
  ];
}

/** The session `url`'s reads go through: in a session-free view, the session that links it. */
export function stackWarmupHostOf(context: PullRequestQueryContext, url: string): string {
  return (
    pullRequestReadSessionOf({
      conversationId: context.conversationId,
      prUrl: url,
      sessionFree: context.sessionFree,
    }) ??
    context.conversationId ??
    ""
  );
}

/**
 * The reads ahead for `members`, which all read through one host: each one's details, and once
 * they answer, its changed files and patch at the revision they give. Details go first, nearest
 * member first. Each read is only started here; once started it finishes and fills the cache,
 * whatever happens to the view. A failure holds that host's reads ahead.
 */
export function stackWarmupReads(
  members: string[],
  {
    queryClient,
    context,
    admits,
  }: {
    queryClient: QueryClient;
    /** The viewing session's read context, as each member's own view reads with. */
    context: PullRequestQueryContext;
    /** Whether a member may still be read, asked as each of its reads starts: still linked. */
    admits?: (url: string) => boolean;
  },
): StackWarmupRead[] {
  const details = (url: string, rank: number): StackWarmupRead => {
    const readSession = pullRequestReadSessionOf({
      conversationId: context.conversationId,
      prUrl: url,
      sessionFree: context.sessionFree,
    });
    const holdKey = stackWarmupHostOf(context, url);
    const admit = admits ? () => admits(url) : undefined;
    const options = pullRequestInfoQueryOptions(context, { prUrl: url });
    // The details read's recovery episode belongs to the member's own view.
    const recoveryKey = hashKey(options.queryKey);
    // A PR its own view couldn't read now, e.g. offline, or is recovering, is left to that view.
    const leftToItsView = () => options.enabled === false || hostTransportFailures(recoveryKey) > 0;
    return {
      member: url,
      phase: STACK_WARMUP_DETAILS_PHASE,
      rank,
      ...(admit ? { admit } : {}),
      settled: () => leftToItsView() || fresh(queryClient, options),
      run: async () => {
        if (leftToItsView()) return [];
        let answer: PullRequestInfo;
        try {
          // One attempt: the host's hold paces any read ahead again.
          answer = await sendAhead(queryClient, holdKey, { ...options, retry: false });
        } catch (error) {
          // A failure only this read counted leaves the view's episode unstarted.
          if (isHostTransportError(error) && hostTransportFailures(recoveryKey) === 1) {
            clearHostTransportRecovery(recoveryKey);
          }
          throw error;
        }
        const { pr } = answer;
        if (!pr || !readSession) return [];
        return changesReadsAhead(queryClient, {
          member: url,
          rank,
          holdKey,
          readSession,
          revision: pullRequestPatchRevision(pr),
          admit,
        });
      },
    };
  };
  return members.map((url, rank) => details(url, rank));
}

/**
 * Read `stack`'s other `readable` members ahead while `active`, the window shows, and Pull
 * Requests v2 is on. Leaving the stack, hiding the window or going inactive starts no new reads;
 * reads already started finish and fill the cache, and nothing here cancels a query. Returns the
 * way to move one member first: what the tab the stack opens members on shows.
 */
export function usePullRequestStackWarmup({
  stack,
  conversationId,
  active,
  readable,
}: {
  stack: PullRequestStackView | null;
  /** The session the view reads its PRs through. */
  conversationId: string | undefined;
  active: boolean;
  /** Whether a member shows in this view and reads through its session; only those are read. */
  readable: (url: string) => boolean;
}): StackReadAhead {
  const enabled = usePullRequestsV2();
  const visible = useSyncExternalStore(subscribeVisibility, documentVisible, () => false);
  const queryClient = useQueryClient();
  const context = usePullRequestQueryContext(conversationId);
  const members = useMemo(
    () => (stack ? stackWarmupMembers(stack.parse, readable) : []),
    [stack, readable],
  );
  // Kept by value, so a new view of the same stack doesn't start the queue over.
  const membersKey = members.join("\n");
  const running = enabled && visible && active && !!context.conversationId && members.length > 0;
  // This run's queues, one per host its members read through, while it reads ahead.
  const reading = useRef<{ queue: StackWarmupQueue; owner: object; members: Set<string> }[] | null>(
    null,
  );
  // A read asks again as it starts, so a member unlinked since isn't read.
  const readableNow = useRef(readable);
  useEffect(() => {
    readableNow.current = readable;
  }, [readable]);
  useEffect(() => {
    if (!running) return;
    // Each run of this view is its own owner. Letting go starts no new reads: what it asked for
    // and hasn't started goes with it, and what has started finishes and fills the cache.
    const byHost = new Map<string, string[]>();
    for (const url of membersKey.split("\n")) {
      const host = stackWarmupHostOf(context, url);
      byHost.set(host, [...(byHost.get(host) ?? []), url]);
    }
    const runs = [...byHost].map(([host, urls]) => {
      const run = { queue: stackWarmupQueueFor(host), owner: {}, members: new Set(urls) };
      run.queue.submit(
        run.owner,
        stackWarmupReads(urls, { queryClient, context, admits: (url) => readableNow.current(url) }),
      );
      return run;
    });
    reading.current = runs;
    return () => {
      if (reading.current === runs) reading.current = null;
      for (const run of runs) run.queue.release(run.owner);
    };
  }, [running, membersKey, queryClient, context]);
  // Members open on the stack's tab: on Changes their changes go first too, else their details.
  const lastPhase =
    stack?.subtab === "changes" ? STACK_WARMUP_CHANGES_PHASE : STACK_WARMUP_DETAILS_PHASE;
  return useCallback(
    (url: string) => {
      const run = reading.current?.find((each) => each.members.has(url));
      return run ? run.queue.prioritize(run.owner, url, lastPhase) : null;
    },
    [lastPhase],
  );
}
