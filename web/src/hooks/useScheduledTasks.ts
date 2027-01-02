// TanStack Query hooks over the `/v1/scheduled-tasks` client: a `useQuery` for
// the list + run history, and `useMutation`s for create / update / delete. Each
// mutation invalidates the list query on success so the Tasks page reflects the
// change without a manual refetch. Mirrors the pattern in `useConversations.ts`
// (invalidate-on-success), but the scheduled-tasks list reads the DB directly
// (no async search index), so a plain invalidate can't resurrect a just-deleted
// row — no patch-in-place gymnastics are needed here.

import {
  hashKey,
  keepPreviousData,
  useInfiniteQuery,
  useMutation,
  useQueries,
  useQuery,
  useQueryClient,
  type InfiniteData,
  type QueryClient,
} from "@tanstack/react-query";
import { useEffect, useMemo, useRef } from "react";
import { useNowSelector } from "@/hooks/useNow";
import { invalidateSessionGrants } from "@/hooks/usePermissions";
import { LIST_ROW_QUERY_ROOTS } from "@/lib/sessionListCache";
import {
  cloneScheduledTask,
  createScheduledTask,
  deleteScheduledTask,
  getScheduledTask,
  getScheduledTaskRunStats,
  isRunStatsUnsupported,
  listScheduledTaskRunPullRequests,
  ScheduledTaskApiError,
  listScheduledTaskRuns,
  listScheduledTaskRunSteps,
  listScheduledTasks,
  listSharedScheduledTasks,
  runScheduledTaskNow,
  updateScheduledTask,
  type CreateScheduledTaskInput,
  type ScheduledTask,
  type SharedScheduledTasksPage,
  type ScheduledTaskRun,
  type ScheduledTaskRunPullRequests,
  type ScheduledTaskRunPullRequestsPage,
  type ScheduledTaskRunStats,
  type ScheduledTaskRunSteps,
  type UpdateScheduledTaskInput,
} from "@/lib/scheduledTasksApi";
import { dateInTimezone, localTimezone } from "@/lib/timezones";

/** Query key for the caller's scheduled-tasks list. */
export const SCHEDULED_TASKS_KEY = ["scheduled-tasks"] as const;

/** Query key for the automations other users shared with the caller. */
export const SHARED_SCHEDULED_TASKS_KEY = ["scheduled-tasks-shared"] as const;

/** Query key for one task's detail. */
export function scheduledTaskKey(id: string): readonly unknown[] {
  return ["scheduled-task", id];
}

/** Query key for one task's run history. */
export function scheduledTaskRunsKey(id: string): readonly unknown[] {
  return ["scheduled-task-runs", id];
}

/**
 * The caller's scheduled tasks. There is no push stream for scheduled tasks, so
 * a 30 s stale window keeps quick remounts cheap and a 60 s background poll
 * catches out-of-band changes (a task created from the agent tool, or a run
 * that just fired) without hammering the server.
 *
 * Inactive views can set `loadIfMissing` for the guide, which waits for the
 * first successful read but doesn't need subsequent refreshes.
 */
export function useScheduledTasks({ active = true, loadIfMissing = false } = {}) {
  return useQuery<ScheduledTask[]>({
    queryKey: SCHEDULED_TASKS_KEY,
    queryFn: listScheduledTasks,
    enabled: (query) => active || (loadIfMissing && query.state.data === undefined),
    staleTime: 30_000,
    // POLLING CONTRACT — read before reusing this hook.
    // The 60s interval only runs while a component that mounts this hook is
    // mounted; TanStack Query tears the interval down on unmount. Its consumers
    // are route-scoped pages, so polling stops the moment the user leaves them.
    // GUARD RAIL: do NOT mount this hook in a persistent / always-rendered spot
    // (sidebar, global layout, an app-shell badge). That would silently turn a
    // page-scoped poll into app-wide 60s background traffic. If you need a
    // persistent scheduled-tasks indicator, add a SEPARATE lightweight query
    // (no short refetchInterval, or a much longer one) — don't reuse this one.
    refetchInterval: 60_000,
  });
}

/**
 * The automations shared with the caller, a page at a time. Polls like
 * {@link useScheduledTasks} while the Shared tab or a project's Automations panel is open.
 */
export function useSharedScheduledTasks(enabled: boolean, projectId?: string) {
  return useInfiniteQuery({
    queryKey: projectId ? [...SHARED_SCHEDULED_TASKS_KEY, projectId] : SHARED_SCHEDULED_TASKS_KEY,
    queryFn: ({ pageParam, signal }) =>
      projectId
        ? listSharedScheduledTasks(pageParam, signal, projectId)
        : listSharedScheduledTasks(pageParam, signal),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.nextCursor,
    enabled,
    // A disabled observer would keep a refresh paging after the last reader leaves.
    subscribed: enabled,
    staleTime: 30_000,
    refetchInterval: 60_000,
  });
}

/** A task from the loaded pages of {@link useSharedScheduledTasks}, if any. */
function cachedSharedTask(queryClient: QueryClient, id: string): ScheduledTask | undefined {
  return queryClient
    .getQueryData<InfiniteData<SharedScheduledTasksPage>>(SHARED_SCHEDULED_TASKS_KEY)
    ?.pages.flatMap((page) => page.tasks)
    .find((task) => task.id === id);
}

/**
 * One task's detail (the `/tasks/:taskId` page). Seeds initial data from the
 * already-cached list so navigating from the list paints instantly, then
 * refetches to pick up any fields the list row didn't carry / staleness. The
 * seed is `placeholderData` (not `initialData`) so the query is still
 * considered stale and refetches immediately — a task edited elsewhere won't
 * show a frozen list snapshot. `enabled` gates the fetch (e.g. a missing id).
 */
export function useScheduledTask(id: string, enabled = true) {
  const queryClient = useQueryClient();
  return useQuery<ScheduledTask>({
    queryKey: scheduledTaskKey(id),
    queryFn: () => getScheduledTask(id),
    enabled: enabled && id !== "",
    staleTime: 30_000,
    // Paint from either list's cache while the detail fetch is in flight.
    placeholderData: () =>
      queryClient.getQueryData<ScheduledTask[]>(SCHEDULED_TASKS_KEY)?.find((t) => t.id === id) ??
      cachedSharedTask(queryClient, id),
  });
}

// Statuses a run can still move OUT of. Everything else (succeeded / failed /
// skipped, plus any status this client doesn't know) is treated as settled, so
// an unrecognised value can never pin the fast poll below on.
const ACTIVE_RUN_STATUSES = new Set(["scheduled", "starting", "running"]);

/** Live-refresh cadence for a task's run history while anything is in flight. */
const RUNS_REFETCH_INTERVAL_MS = 4_000;

/**
 * Cadence once everything has settled, so a scheduled run that starts later
 * shows up. Nothing pushes run changes to the page; the scheduler itself polls
 * every 30s.
 */
const RUNS_IDLE_REFETCH_INTERVAL_MS = 30_000;

/**
 * Whether a run list still has work in flight, i.e. a value the server is
 * expected to change on its own.
 *
 * TWO-PART, because a run row and its conversation settle at different times.
 * The row flips to a terminal status a beat BEFORE its conversation leaves
 * "running" and bumps `updated_at`, and the unread dot (`isConversationUnseen`)
 * keys off the CONVERSATION, not the row. Stopping on run-terminal alone would
 * end the refresh one step too early — the last fetch would still observe a
 * "running" conversation, leaving the dot grey until a remount refetched the
 * now-idle conversation. A run with no conversation (host-less skip/fail) never
 * gets one, so there is nothing to wait for.
 *
 * @param runs Run history as returned by the server (most-recent-first).
 * @returns `true` while any run — or any run's conversation — is unsettled.
 */
export function hasUnsettledRun(runs: ScheduledTaskRun[] | undefined): boolean {
  if (runs == null) return false;
  return runs.some(
    (run) =>
      ACTIVE_RUN_STATUSES.has(run.status) ||
      (run.conversationId != null && run.conversationStatus === "running"),
  );
}

/**
 * One task's run history (most-recent-first). `enabled` gates the fetch so an
 * unexpanded row costs nothing.
 *
 * POLLING CONTRACT — status-aware, and the ONLY thing that drives a run row to
 * its terminal state on-screen. Real runs take MINUTES (multi-minute agent turns
 * are routine), so a one-shot invalidate after "Run now" cannot settle the row:
 * the refresh has to outlive the run. While any run is unsettled
 * (`hasUnsettledRun`) we refetch every few seconds; once everything is terminal
 * the interval slows to `RUNS_IDLE_REFETCH_INTERVAL_MS`, so the next scheduled
 * run still appears on a page left open.
 *
 * Reads the stop condition from the query's OWN cached data, so it never feeds
 * back through the caller (same shape as `terminalsReconcileInterval` in
 * `useTerminals.ts`). Like every `refetchInterval`, it only runs while a
 * component mounting this hook is mounted — TanStack Query tears the interval
 * down on unmount, so navigating away ends it with no manual cleanup.
 *
 * A run row stuck in `running` (host died mid-turn) keeps the interval alive
 * while the page stays open, until a poll's read triggers the server's stale-run
 * backstop (`force_fail_stale_runs`) and fails the row. That backstop doesn't
 * settle the run's session, though: a session that stays running or waiting
 * keeps the page polling for as long as it's open.
 *
 * @param awaitingRun Whether a "Run now" was just fired and its row has not
 *     appeared yet. Load-bearing: `POST /run` returns 202 and writes the row a
 *     few seconds LATER, so the invalidate that follows it observes a history
 *     that is still entirely terminal. Without this the interval would evaluate
 *     to `false` right after a fire and never restart, so the new row would not
 *     appear at all. The caller is responsible for clearing the flag (on row
 *     arrival, or a safety timeout), which bounds this side of the condition.
 */
export function useScheduledTaskRuns(id: string, enabled = true, awaitingRun = false) {
  return useQuery<ScheduledTaskRun[]>({
    queryKey: scheduledTaskRunsKey(id),
    queryFn: () => listScheduledTaskRuns(id),
    enabled,
    staleTime: 30_000,
    refetchInterval: (query) =>
      awaitingRun || hasUnsettledRun(query.state.data)
        ? RUNS_REFETCH_INTERVAL_MS
        : RUNS_IDLE_REFETCH_INTERVAL_MS,
  });
}

/** Whether to ask for run counts again: only a server error or a lost connection may end differently. */
export function retryRunStats(failureCount: number, error: unknown): boolean {
  const answered =
    error instanceof ScheduledTaskApiError && (error.status < 500 || error.status === 501);
  return failureCount < 3 && !answered;
}

/**
 * One task's runs per day and outcome over the last `days` days, in the viewer's
 * timezone. The counts are asked for again when the page is opened or a range is
 * picked, when a listed run changes, and on a tick of the shared clock while they
 * end before the viewer's current day. A request on its way is never restarted: a
 * run change is asked for once that request has answered, and a tick is left to
 * the next one. The last counts that loaded stay while another range loads.
 *
 * @param runs - The task's runs from `useScheduledTaskRuns`; `undefined` until they load.
 * @param enabled - Whether to fetch: the server enables the run history chart.
 */
export function useScheduledTaskRunStats(
  id: string,
  days: number,
  runs: readonly ScheduledTaskRun[] | undefined,
  enabled: boolean,
) {
  const timezone = localTimezone();
  const queryClient = useQueryClient();
  const stats = useQuery<ScheduledTaskRunStats>({
    queryKey: ["scheduled-task-run-stats", id, days, timezone],
    queryFn: () => getScheduledTaskRunStats(id, { days, timezone }),
    enabled,
    // Never fresh: counts in the cache may predate a run that changed while they were
    // off screen, so opening the page, picking a range or turning the chart on reads them.
    staleTime: 0,
    // A server that doesn't count runs is asked when the page opens, not when the network returns.
    refetchOnReconnect: (query) => !isRunStatsUnsupported(query.state.error),
    placeholderData: keepPreviousData,
    retry: retryRunStats,
  });
  const activity = runs?.map((run) => `${run.id}:${run.status}`).join(",");
  // The server ends the range on its own current day. While that is before the viewer's
  // day, this is the shared clock's time, which changes on each of its ticks.
  const today = useNowSelector((now) => dateInTimezone(now, timezone), { enabled });
  const lastDay = stats.isPlaceholderData ? undefined : stats.data?.days.at(-1)?.date;
  const behind = lastDay !== undefined && lastDay < today;
  const behindAt = useNowSelector((now) => (behind ? now.getTime() : 0), {
    enabled: enabled && behind,
  });
  const answeredAt = Math.max(stats.dataUpdatedAt, stats.errorUpdatedAt);
  const fetching = stats.isFetching;
  const seen = useRef({ id, activity, outdated: false });
  useEffect(() => {
    const before = seen.current;
    const sameTask = before.id === id;
    // The first load of the run list is no change; the counts were just fetched too.
    const runsChanged =
      enabled && sameTask && before.activity !== undefined && before.activity !== activity;
    const outdated = (sameTask && before.outdated) || runsChanged;
    // Not tracked while disabled, so the run that turns the chart on isn't taken for a change.
    seen.current = { id, activity: enabled ? activity : undefined, outdated };
    // The clock has ticked since the last answer, and the counts are still behind.
    const tickedBehind = behindAt > answeredAt;
    // A request on its way is left to answer. It may predate a change, which is then
    // asked for once it has answered, or be that the server has no counts.
    if (!enabled || fetching || !(outdated || tickedBehind)) return;
    seen.current.outdated = false;
    void queryClient.invalidateQueries(
      {
        queryKey: ["scheduled-task-run-stats", id],
        // A server that doesn't count runs is asked when the page opens, not on every change.
        predicate: (query) => !isRunStatsUnsupported(query.state.error),
      },
      { cancelRefetch: false },
    );
  }, [activity, behindAt, answeredAt, fetching, enabled, id, queryClient]);
  return stats;
}

/** How many runs one request for their plans covers. */
const RUN_STEPS_PAGE = 20;

/**
 * The plans an automation's runs started with, by run ID, for their timelines.
 * Asks for the given runs 20 at a time, paging as the run list does; only the
 * newest 20 poll, and only while one of them is in flight. Session updates also
 * refresh a page when a short continuation finishes between history polls.
 *
 * @param runs - The task's runs, most recent first, from `useScheduledTaskRuns`.
 * @param enabled - Whether to fetch: the server supports workflow history and the
 *     caller owns the automation, since a viewer's history has no plans.
 */
export function useScheduledTaskRunSteps(
  id: string,
  runs: readonly ScheduledTaskRun[] | undefined,
  enabled: boolean,
): ReadonlyMap<string, ScheduledTaskRunSteps> {
  const pages: ScheduledTaskRun[][] = [];
  for (let start = 0; start < (runs?.length ?? 0); start += RUN_STEPS_PAGE) {
    pages.push((runs ?? []).slice(start, start + RUN_STEPS_PAGE));
  }
  const newestUnsettled = hasUnsettledRun(pages[0]);
  const previous = useRef<{ id: string; plans: ReadonlyMap<string, ScheduledTaskRunSteps> } | null>(
    null,
  );
  const visiblePlans = useQueries({
    queries: pages.map((page, index) => {
      // Each page starts after the previous page's last run, as the run list pages.
      const after = index === 0 ? undefined : pages[index - 1]!.at(-1)!.id;
      return {
        queryKey: [
          "scheduled-task-run-steps",
          id,
          after ?? null,
          page.map((run) => [
            run.id,
            run.status,
            run.conversationStatus,
            run.conversationUpdatedAt,
          ]),
        ],
        queryFn: () => listScheduledTaskRunSteps(id, { limit: RUN_STEPS_PAGE, after }),
        enabled,
        staleTime: 30_000,
        refetchInterval: index === 0 && newestUnsettled ? RUNS_REFETCH_INTERVAL_MS : false,
      };
    }),
    combine: (results) => {
      const plans = new Map<string, ScheduledTaskRunSteps>();
      if (!enabled) return plans;
      for (const [index, result] of results.entries()) {
        if (result.isPending && previous.current?.id === id) {
          // A new activity key is loading. Keep only plans for runs still on this page.
          for (const run of pages[index]!) {
            const plan = previous.current.plans.get(run.id);
            if (plan) plans.set(run.id, plan);
          }
        } else {
          for (const plan of result.data ?? []) plans.set(plan.runId, plan);
        }
      }
      return plans;
    },
  });
  useEffect(() => {
    previous.current = { id, plans: visiblePlans };
  }, [id, visiblePlans]);
  return visiblePlans;
}

/** How often a page whose PRs may still change, or whose last request failed, asks again. */
const RUN_PULL_REQUESTS_REFETCH_MS = 60_000;
/** A run's last PR report can reach the server this long after the run finished. */
const RUN_PULL_REQUESTS_LATE_REPORT_MS = 5 * 60_000;

/**
 * Whether a page's PRs may still change without its runs changing: the server is
 * refreshing one of its sessions, a PR is open or of unknown state, or a run
 * finished recently enough that its last PR report may not have arrived.
 */
function runPullRequestsMayChange(
  runs: readonly ScheduledTaskRun[],
  page: ScheduledTaskRunPullRequestsPage | undefined,
  nowMs: number,
): boolean {
  if (page?.refreshPending) return true;
  if (
    page?.runs.some((run) => run.pullRequests.some((pr) => pr.state == null || pr.state === "OPEN"))
  )
    return true;
  return runs.some(
    (run) =>
      run.finishedAt != null && nowMs - run.finishedAt * 1000 < RUN_PULL_REQUESTS_LATE_REPORT_MS,
  );
}

/**
 * The PRs each of an automation's runs created or worked on, by run ID. Pages
 * 20 runs at a time like {@link useScheduledTaskRunSteps}. The server refreshes
 * sessions in the background and its PR reports don't change the runs, so a
 * page asks again each minute while its PRs may still change.
 *
 * @param runs - The task's runs, most recent first, from `useScheduledTaskRuns`.
 * @param enabled - Whether to fetch: the server lists run PRs and the caller owns
 *     the automation, since a viewer gets none.
 */
export function useScheduledTaskRunPullRequests(
  id: string,
  runs: readonly ScheduledTaskRun[] | undefined,
  enabled: boolean,
): ReadonlyMap<string, ScheduledTaskRunPullRequests> {
  const pages = useMemo(() => {
    const history = runs ?? [];
    const result = [];
    for (let start = 0; start < history.length; start += RUN_STEPS_PAGE) {
      const page = history.slice(start, start + RUN_STEPS_PAGE);
      const after = history[start - 1]?.id;
      const queryKey = [
        "scheduled-task-run-pull-requests",
        id,
        after ?? null,
        page.map((run) => run.id),
      ];
      result.push({ page, after, queryKey });
    }
    return result;
  }, [id, runs]);
  const newestUnsettled = hasUnsettledRun(pages[0]?.page);
  // A run's status or session activity can bring new PRs. The pages ask again
  // without changing their keys, so a failed answer keeps the PRs already known.
  const queryClient = useQueryClient();
  const seen = useRef({ id, runs });
  useEffect(() => {
    const previous = seen.current;
    seen.current = { id, runs };
    if (!enabled || (previous.id === id && previous.runs === runs)) return;

    const taskKey = ["scheduled-task-run-pull-requests", id];
    const before = previous.runs;
    if (
      previous.id !== id ||
      !runs ||
      before?.length !== runs.length ||
      runs.some((run, index) => run.id !== before[index]!.id)
    ) {
      void queryClient.invalidateQueries({ queryKey: taskKey });
      return;
    }
    const changedRuns = new Set<string>();
    const changedSessions = new Set<string>();
    for (const [index, run] of runs.entries()) {
      const prior = before[index]!;
      if (
        run.status !== prior.status ||
        run.conversationId !== prior.conversationId ||
        run.conversationUpdatedAt !== prior.conversationUpdatedAt
      ) {
        changedRuns.add(run.id);
        if (prior.conversationId != null) changedSessions.add(prior.conversationId);
        if (run.conversationId != null) changedSessions.add(run.conversationId);
      }
    }
    if (changedRuns.size === 0) return;

    const affected = (run: ScheduledTaskRun) =>
      changedRuns.has(run.id) ||
      (run.conversationId != null && changedSessions.has(run.conversationId));
    const settled = new Set<string>();
    const cache = queryClient.getQueryCache();
    const now = Date.now();
    for (const { page, queryKey } of pages) {
      if (hasUnsettledRun(page) || page.some(affected)) continue;
      const hash = hashKey(queryKey);
      const state = cache.get<ScheduledTaskRunPullRequestsPage>(hash)?.state;
      if (
        state?.status === "success" &&
        !state.isInvalidated &&
        !runPullRequestsMayChange(page, state.data, now)
      ) {
        settled.add(hash);
      }
    }
    void queryClient.invalidateQueries({
      queryKey: taskKey,
      predicate: (query) => !settled.has(query.queryHash),
    });
  }, [enabled, id, pages, queryClient, runs]);
  return useQueries({
    queries: pages.map(({ page, after, queryKey }, index) => {
      return {
        queryKey,
        queryFn: () => listScheduledTaskRunPullRequests(id, { limit: RUN_STEPS_PAGE, after }),
        enabled,
        staleTime: 30_000,
        // A page that shifts when a run is added keeps its PRs until it answers.
        placeholderData: keepPreviousData,
        refetchInterval: (query: {
          state: { data?: ScheduledTaskRunPullRequestsPage; status: string };
        }) =>
          index === 0 && newestUnsettled
            ? RUNS_REFETCH_INTERVAL_MS
            : query.state.status === "error" ||
                runPullRequestsMayChange(page, query.state.data, Date.now())
              ? RUN_PULL_REQUESTS_REFETCH_MS
              : false,
      };
    }),
    combine: (results) =>
      new Map(results.flatMap((result) => result.data?.runs ?? []).map((prs) => [prs.runId, prs])),
  });
}

/** Create a scheduled task, then refresh the list. */
export function useCreateScheduledTask() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: CreateScheduledTaskInput) => createScheduledTask(input),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: SCHEDULED_TASKS_KEY });
    },
  });
}

/** Clone an automation, then refresh the list and any session lists its source copy joins. */
export function useCloneScheduledTask() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (task: Pick<ScheduledTask, "id" | "hostId">) => cloneScheduledTask(task),
    onSuccess: (clone) => {
      void queryClient.invalidateQueries({ queryKey: SCHEDULED_TASKS_KEY });
      if (clone.sourceSessionId) refreshAutomationSourceSession(queryClient, clone.sourceSessionId);
    },
  });
}

/** Update a task (pause/reactivate/rename/reschedule), then refresh the list. */
export function useUpdateScheduledTask() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ id, input }: { id: string; input: UpdateScheduledTaskInput }) =>
      updateScheduledTask(id, input),
    onSuccess: (updated) => {
      void queryClient.invalidateQueries({ queryKey: SCHEDULED_TASKS_KEY });
      // Refresh the detail query so the /tasks/:id page reflects the edit.
      void queryClient.invalidateQueries({ queryKey: scheduledTaskKey(updated.id) });
      // A schedule/state change can shift the run history too (e.g. a
      // just-reactivated task), so refresh that task's runs if they're loaded.
      void queryClient.invalidateQueries({ queryKey: scheduledTaskRunsKey(updated.id) });
      // Switching to new sessions stops it managing its session's sharing.
      invalidateSessionGrants(queryClient);
    },
  });
}

/**
 * Refresh the cached session lists, and the sessions' own entries when known,
 * after an automation adds the session its runs start from or clears its label.
 */
export function refreshAutomationSourceSession(
  queryClient: QueryClient,
  sessionIds?: string | readonly string[] | null,
): void {
  for (const root of LIST_ROW_QUERY_ROOTS) {
    void queryClient.invalidateQueries({ queryKey: [root] });
  }
  void queryClient.invalidateQueries({ queryKey: ["projects"] });
  const ids = typeof sessionIds === "string" ? [sessionIds] : (sessionIds ?? []);
  for (const id of ids) void queryClient.invalidateQueries({ queryKey: ["session", id] });
}

/**
 * Drop deleted tasks from every cache, so a page can't render one from a cache
 * that is still fresh, then refresh the list.
 */
export function forgetScheduledTasks(queryClient: QueryClient, ids: string[]): void {
  queryClient.setQueryData<ScheduledTask[]>(SCHEDULED_TASKS_KEY, (tasks) =>
    tasks?.filter((t) => !ids.includes(t.id)),
  );
  for (const id of ids) {
    queryClient.removeQueries({ queryKey: scheduledTaskKey(id), exact: true });
    queryClient.removeQueries({ queryKey: scheduledTaskRunsKey(id), exact: true });
  }
  void queryClient.invalidateQueries({ queryKey: SCHEDULED_TASKS_KEY });
}

/** Delete a task, then refresh the list. */
export function useDeleteScheduledTask() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => deleteScheduledTask(id),
    onSuccess: (_data, id) => {
      const deleted =
        queryClient.getQueryData<ScheduledTask>(scheduledTaskKey(id)) ??
        queryClient.getQueryData<ScheduledTask[]>(SCHEDULED_TASKS_KEY)?.find((t) => t.id === id);
      forgetScheduledTasks(queryClient, [id]);
      // A deleted automation no longer manages its session's sharing.
      invalidateSessionGrants(queryClient);
      // The server cleared the automation's label from the session it ran from,
      // so menus and delete warnings must stop naming the automation.
      if (deleted?.sourceSessionId) {
        refreshAutomationSourceSession(queryClient, deleted.sourceSessionId);
      }
    },
  });
}

/**
 * Trigger an immediate ("run now") fire of a task, then refresh the list and
 * that task's run history.
 *
 * The server returns 202 (fire-and-forget) and writes the run row in the
 * background as status "running", then transitions it to a terminal status
 * ("succeeded"/"failed"/"skipped") once the agent turn finishes — which for a
 * real run is MINUTES later. This mutation deliberately only invalidates: it
 * makes the new "running" row appear promptly and does NOT try to chase the
 * run to completion.
 *
 * `useScheduledTaskRuns` keeps polling the history until every run settles.
 */
export function useRunScheduledTaskNow() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => runScheduledTaskNow(id),
    onSuccess: (_data, id) => {
      void queryClient.invalidateQueries({ queryKey: SCHEDULED_TASKS_KEY });
      void queryClient.invalidateQueries({ queryKey: scheduledTaskKey(id) });
      // Surfaces the new "running" row immediately; the run-history
      // refetchInterval takes it from there.
      void queryClient.invalidateQueries({ queryKey: scheduledTaskRunsKey(id) });
    },
  });
}
