// Reads nearby stack members ahead (details, then files and patch) under their own views' keys,
// so switching members shows them at once without reading anything fresh again.

import {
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

// One queue per viewing session, so its pace counts every read ahead its views make; every
// queue shares the window's allowance of requests ahead.
const queues = new Map<string, StackWarmupQueue>();
let windowSlots = createSpeculativeSlots();

/** The queue that reads ahead for `sessionId`'s views. */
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

/**
 * The reads ahead for `members`: each one's details, and once they answer, its changed files and
 * patch at the revision they give. Details go first, nearest member first. Each read is only
 * started here; once started it finishes and fills the cache, whatever happens to the view.
 * A failure holds the host of the session the member reads through, and a held host's reads
 * aren't sent.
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
    // A session-free view reads each member through the session that links it.
    const readSession = pullRequestReadSessionOf({
      conversationId: context.conversationId,
      prUrl: url,
      sessionFree: context.sessionFree,
    });
    const holdKey = readSession ?? context.conversationId ?? "";
    const admit = {
      admit: () => (admits?.(url) ?? true) && hostReadAheadHolds.heldUntil(holdKey) === null,
    };
    const send = <Data, Key extends QueryKey>(
      options: QueryObserverOptions<Data, Error, Data, Data, Key> & { queryKey: Key },
    ) =>
      heldOnFailure(queryClient, holdKey, options.queryKey, () =>
        readAhead(queryClient, options.queryKey, () => queryClient.fetchQuery(options)),
      );
    /** One read of what a member's Changes shows, its files or its patch, once it has details. */
    const changesRead = <Data, Key extends QueryKey>(
      changes: QueryObserverOptions<Data, Error, Data, Data, Key> & { queryKey: Key },
    ): StackWarmupRead => ({
      member: url,
      phase: STACK_WARMUP_CHANGES_PHASE,
      rank,
      ...admit,
      settled: () => fresh(queryClient, changes),
      run: async () => {
        await send(changes);
        return [];
      },
    });
    const options = pullRequestInfoQueryOptions(context, { prUrl: url });
    // A PR its own view couldn't read now, e.g. offline, is left to that view.
    const readable = options.enabled !== false;
    return {
      member: url,
      phase: STACK_WARMUP_DETAILS_PHASE,
      rank,
      ...admit,
      settled: () => !readable || fresh(queryClient, options),
      run: async () => {
        if (!readable) return [];
        const { pr } = await send(options);
        if (!pr || !readSession) return [];
        const revision = pullRequestPatchRevision(pr);
        return [
          changesRead(pullRequestChangedFilesQueryOptions(readSession, url, revision)),
          changesRead(pullRequestDiffQueryOptions(readSession, url, revision)),
        ];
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
  const queueKey = context.conversationId;
  const running = enabled && visible && active && !!queueKey && members.length > 0;
  // This run's queue and owner, while it reads ahead.
  const reading = useRef<{ queue: StackWarmupQueue; owner: object; members: Set<string> } | null>(
    null,
  );
  // A read asks again as it starts, so a member unlinked since isn't read.
  const readableNow = useRef(readable);
  useEffect(() => {
    readableNow.current = readable;
  }, [readable]);
  useEffect(() => {
    if (!running || !queueKey) return;
    // Each run of this view is its own owner. Letting go starts no new reads: what it asked for
    // and hasn't started goes with it, and what has started finishes and fills the cache.
    const owner = {};
    const queue = stackWarmupQueueFor(queueKey);
    const urls = membersKey.split("\n");
    const run = { queue, owner, members: new Set(urls) };
    reading.current = run;
    queue.submit(
      owner,
      stackWarmupReads(urls, {
        queryClient,
        context,
        admits: (url) => readableNow.current(url),
      }),
    );
    return () => {
      if (reading.current === run) reading.current = null;
      queue.release(owner);
    };
  }, [running, membersKey, queueKey, queryClient, context]);
  // Members open on the stack's tab: on Changes their changes go first too, else their details.
  const lastPhase =
    stack?.subtab === "changes" ? STACK_WARMUP_CHANGES_PHASE : STACK_WARMUP_DETAILS_PHASE;
  return useCallback(
    (url: string) => {
      const run = reading.current;
      if (!run || !run.members.has(url)) return null;
      return run.queue.prioritize(run.owner, url, lastPhase);
    },
    [lastPhase],
  );
}
