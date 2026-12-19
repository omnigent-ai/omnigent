// Tests for the scheduled-tasks React-Query hooks: the list query shape, the
// invalidate-on-success contract of the create / update / delete mutations, and
// the status-aware run-history refetchInterval that drives a run row to its
// terminal state live.

import { onlineManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import { createElement, type ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as api from "@/lib/scheduledTasksApi";
import { dateInTimezone, localTimezone } from "@/lib/timezones";
import { TICK_MS } from "./useNow";
import {
  hasUnsettledRun,
  SCHEDULED_TASKS_KEY,
  SHARED_SCHEDULED_TASKS_KEY,
  scheduledTaskKey,
  scheduledTaskRunsKey,
  useCloneScheduledTask,
  useCreateScheduledTask,
  useDeleteScheduledTask,
  useRunScheduledTaskNow,
  useScheduledTask,
  useScheduledTaskRunPullRequests,
  retryRunStats,
  useScheduledTaskRuns,
  useScheduledTaskRunStats,
  useScheduledTaskRunSteps,
  useScheduledTasks,
  useSharedScheduledTasks,
  useUpdateScheduledTask,
} from "./useScheduledTasks";

vi.mock("@/lib/scheduledTasksApi", async (importOriginal) => ({
  ScheduledTaskApiError: (await importOriginal<typeof api>()).ScheduledTaskApiError,
  isRunStatsUnsupported: (await importOriginal<typeof api>()).isRunStatsUnsupported,
  listScheduledTasks: vi.fn(),
  listSharedScheduledTasks: vi.fn(),
  getScheduledTask: vi.fn(),
  getScheduledTaskRunStats: vi.fn(),
  listScheduledTaskRuns: vi.fn(),
  listScheduledTaskRunSteps: vi.fn(),
  listScheduledTaskRunPullRequests: vi.fn(),
  createScheduledTask: vi.fn(),
  cloneScheduledTask: vi.fn(),
  updateScheduledTask: vi.fn(),
  deleteScheduledTask: vi.fn(),
  runScheduledTaskNow: vi.fn(),
}));

const TASK: api.ScheduledTask = {
  id: "st_1",
  name: "Nightly triage",
  prompt: "Triage",
  rrule: "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
  ownerUserId: null,
  agentId: "ag_1",
  timezone: "UTC",
  createdAt: 1,
  updatedAt: 2,
  modelOverride: null,
  reasoningEffort: null,
  permissionMode: null,
  mcpServices: [],
  sessionMode: "new",
  sessionId: null,
  workspace: null,
  hostId: null,
  executionTarget: "connected_host",
  projectId: null,
  state: "active",
  lastRunAt: null,
  lastRunStatus: null,
  lastRunConversationId: null,
  nextRunAt: null,
};

function makeWrapper() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const wrapper = ({ children }: { children: ReactNode }) =>
    createElement(QueryClientProvider, { client: queryClient }, children);
  return { queryClient, wrapper };
}

const RUN: api.ScheduledTaskRun = {
  sessionCostUsd: null,
  id: "run_1",
  scheduledTaskId: "st_1",
  status: "running",
  scheduledAt: 1_700_000_000,
  conversationId: "c_1",
  firedAt: 1_700_000_000,
  finishedAt: null,
  errorCode: null,
  errorDetail: null,
  conversationUpdatedAt: 1_700_000_500,
  conversationStatus: "running",
  viewerLastSeen: null,
  viewerUnread: false,
};

beforeEach(() => {
  vi.mocked(api.listScheduledTasks).mockResolvedValue([TASK]);
  vi.mocked(api.listScheduledTaskRuns).mockResolvedValue([]);
  vi.mocked(api.createScheduledTask).mockResolvedValue(TASK);
  vi.mocked(api.updateScheduledTask).mockResolvedValue({ ...TASK, state: "paused" });
  vi.mocked(api.deleteScheduledTask).mockResolvedValue(undefined);
  vi.mocked(api.runScheduledTaskNow).mockResolvedValue("run_1");
});

afterEach(() => {
  vi.clearAllMocks();
});

describe("useScheduledTasks", () => {
  it("returns the list from the API", async () => {
    const { wrapper } = makeWrapper();
    const { result } = renderHook(() => useScheduledTasks(), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toEqual([TASK]);
  });

  it("pauses off the owner's tab and refreshes a stale list as soon as it returns", async () => {
    vi.useFakeTimers();
    try {
      const { wrapper } = makeWrapper();
      const { result, rerender } = renderHook(useScheduledTasks, {
        wrapper,
        initialProps: { active: true },
      });
      await act(() => vi.advanceTimersByTimeAsync(0));
      expect(result.current.data).toEqual([TASK]);
      rerender({ active: false });
      vi.mocked(api.listScheduledTasks).mockResolvedValue([]);
      await act(() => vi.advanceTimersByTimeAsync(5 * 60_000));
      expect(api.listScheduledTasks).toHaveBeenCalledTimes(1);

      rerender({ active: true });
      await act(() => vi.advanceTimersByTimeAsync(0));
      expect(api.listScheduledTasks).toHaveBeenCalledTimes(2);
      expect(result.current.data).toEqual([]);
      await act(() => vi.advanceTimersByTimeAsync(60_000));
      expect(api.listScheduledTasks).toHaveBeenCalledTimes(3);
    } finally {
      vi.useRealTimers();
    }
  });

  it("loads a missing list for the guide without keeping its poll alive", async () => {
    vi.useFakeTimers();
    try {
      const { wrapper } = makeWrapper();
      const { result, rerender } = renderHook(useScheduledTasks, {
        wrapper,
        initialProps: { active: false, loadIfMissing: false },
      });
      await act(() => vi.advanceTimersByTimeAsync(2 * 60_000));
      expect(api.listScheduledTasks).not.toHaveBeenCalled();
      rerender({ active: false, loadIfMissing: true });
      await act(() => vi.advanceTimersByTimeAsync(0));
      expect(result.current.data).toEqual([TASK]);
      await act(() => vi.advanceTimersByTimeAsync(2 * 60_000));
      expect(api.listScheduledTasks).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("reuses a fresh list on a quick return unless it was invalidated", async () => {
    const { wrapper, queryClient } = makeWrapper();
    queryClient.setQueryData(SCHEDULED_TASKS_KEY, []);
    const { result, rerender } = renderHook(useScheduledTasks, {
      wrapper,
      initialProps: { active: false },
    });
    rerender({ active: true });
    expect(api.listScheduledTasks).not.toHaveBeenCalled();
    rerender({ active: false });
    await queryClient.invalidateQueries({ queryKey: SCHEDULED_TASKS_KEY });
    expect(api.listScheduledTasks).not.toHaveBeenCalled();
    rerender({ active: true });
    await waitFor(() => expect(result.current.data).toEqual([TASK]));
    expect(api.listScheduledTasks).toHaveBeenCalledTimes(1);
  });
});

describe("useSharedScheduledTasks", () => {
  const SHARED = { ...TASK, id: "st_shared", viewerRole: "viewer" as const };

  it("pages by cursor and paints the shared task's detail from its cache", async () => {
    vi.mocked(api.listSharedScheduledTasks)
      .mockResolvedValueOnce({ tasks: [], nextCursor: "st_0" })
      .mockResolvedValueOnce({ tasks: [SHARED], nextCursor: null });
    let resolveDetail: (task: api.ScheduledTask) => void = () => {};
    vi.mocked(api.getScheduledTask).mockReturnValue(
      new Promise((resolve) => {
        resolveDetail = resolve;
      }),
    );
    const { wrapper } = makeWrapper();
    const { result } = renderHook(() => useSharedScheduledTasks(true), { wrapper });
    await waitFor(() => expect(result.current.hasNextPage).toBe(true));
    expect(api.listSharedScheduledTasks).toHaveBeenLastCalledWith(null, expect.any(AbortSignal));
    await act(() => result.current.fetchNextPage());
    await waitFor(() => expect(result.current.hasNextPage).toBe(false));
    expect(api.listSharedScheduledTasks).toHaveBeenLastCalledWith("st_0", expect.any(AbortSignal));
    expect(result.current.data?.pages.flatMap((page) => page.tasks)).toEqual([SHARED]);

    const detail = renderHook(() => useScheduledTask("st_shared"), { wrapper });
    expect(detail.result.current.data).toEqual(SHARED);
    resolveDetail(SHARED);
  });

  it("does not fetch while disabled", () => {
    vi.mocked(api.listSharedScheduledTasks).mockClear();
    const { wrapper } = makeWrapper();
    renderHook(() => useSharedScheduledTasks(false), { wrapper });
    expect(api.listSharedScheduledTasks).not.toHaveBeenCalled();
  });

  it("stops paging an abandoned poll and refreshes the retained list on return", async () => {
    vi.useFakeTimers();
    const visibility = vi.spyOn(document, "visibilityState", "get");
    const list = vi.mocked(api.listSharedScheduledTasks);
    try {
      const { queryClient, wrapper } = makeWrapper();
      const pageParams = [null, "st_1", "st_2", "st_3", "st_4"];
      const pages = pageParams.map((_, index) => ({
        tasks: [{ ...SHARED, id: `st_${index + 1}` }],
        nextCursor: pageParams[index + 1] ?? null,
      }));
      queryClient.setQueryData(SHARED_SCHEDULED_TASKS_KEY, { pages, pageParams });
      let release!: () => void;
      const pending = new Promise<void>((resolve) => {
        release = resolve;
      });
      list.mockImplementation(async (after) => {
        await pending;
        return { ...pages[pageParams.indexOf(after)], tasks: [] };
      });
      const tab = renderHook(useSharedScheduledTasks, { wrapper, initialProps: true });
      const panel = renderHook(() => useSharedScheduledTasks(true), { wrapper });
      await act(() => vi.advanceTimersByTimeAsync(60_000));
      expect(list).toHaveBeenCalledTimes(1);

      const [, signal] = list.mock.calls[0];
      tab.rerender(false);
      expect(signal?.aborted).toBe(false);
      panel.unmount();
      expect(signal?.aborted).toBe(true);
      // A buffered first page can still arrive after the last reader leaves.
      release();
      await act(() => vi.advanceTimersByTimeAsync(60_000));
      expect(list).toHaveBeenCalledTimes(1);
      expect(queryClient.getQueryData(SHARED_SCHEDULED_TASKS_KEY)).toEqual({ pages, pageParams });

      list
        .mockReset()
        .mockResolvedValueOnce({ tasks: [], nextCursor: "new" })
        .mockResolvedValue({ tasks: [SHARED], nextCursor: null });
      tab.rerender(true);
      await act(() => vi.advanceTimersByTimeAsync(0));
      expect(list.mock.calls.map(([after]) => after)).toEqual([null, "new"]);
      expect(tab.result.current.data?.pages.flatMap((page) => page.tasks)).toEqual([SHARED]);

      visibility.mockReturnValue("hidden");
      await act(() => vi.advanceTimersByTimeAsync(60_000));
      expect(list).toHaveBeenCalledTimes(2);
      visibility.mockReturnValue("visible");
      await act(() => vi.advanceTimersByTimeAsync(60_000));
      expect(list).toHaveBeenCalledTimes(3);
    } finally {
      list.mockReset();
      visibility.mockRestore();
      vi.useRealTimers();
    }
  });
});

describe("mutations invalidate the list", () => {
  it("create invalidates SCHEDULED_TASKS_KEY", async () => {
    const { queryClient, wrapper } = makeWrapper();
    const spy = vi.spyOn(queryClient, "invalidateQueries");
    const { result } = renderHook(() => useCreateScheduledTask(), { wrapper });
    await result.current.mutateAsync({
      name: "n",
      prompt: "p",
      rrule: "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
      agentId: "ag_1",
    });
    expect(spy).toHaveBeenCalledWith({ queryKey: SCHEDULED_TASKS_KEY });
  });

  it.each([
    ["an ordinary automation", null, false],
    ["an automation that runs from a session", "conv_clone_copy", true],
  ])("clone of %s refreshes the list", async (_label, sourceSessionId, refreshesSessions) => {
    vi.mocked(api.cloneScheduledTask).mockResolvedValue({ ...TASK, id: "st_2", sourceSessionId });
    const { queryClient, wrapper } = makeWrapper();
    const spy = vi.spyOn(queryClient, "invalidateQueries");
    const { result } = renderHook(() => useCloneScheduledTask(), { wrapper });
    await result.current.mutateAsync({ id: "st_1", hostId: "host_a" });
    expect(api.cloneScheduledTask).toHaveBeenCalledWith({ id: "st_1", hostId: "host_a" });
    expect(spy).toHaveBeenCalledWith({ queryKey: SCHEDULED_TASKS_KEY });
    // The copy's source session joins the owner's session lists.
    for (const queryKey of [["conversations"], ["session", "conv_clone_copy"]]) {
      if (refreshesSessions) expect(spy).toHaveBeenCalledWith({ queryKey });
      else expect(spy).not.toHaveBeenCalledWith({ queryKey });
    }
  });

  it("update invalidates the list", async () => {
    const { queryClient, wrapper } = makeWrapper();
    const spy = vi.spyOn(queryClient, "invalidateQueries");
    const { result } = renderHook(() => useUpdateScheduledTask(), { wrapper });
    await result.current.mutateAsync({ id: "st_1", input: { state: "paused" } });
    expect(spy).toHaveBeenCalledWith({ queryKey: SCHEDULED_TASKS_KEY });
  });

  it("delete invalidates the list", async () => {
    const { queryClient, wrapper } = makeWrapper();
    const spy = vi.spyOn(queryClient, "invalidateQueries");
    const { result } = renderHook(() => useDeleteScheduledTask(), { wrapper });
    await result.current.mutateAsync("st_1");
    expect(spy).toHaveBeenCalledWith({ queryKey: SCHEDULED_TASKS_KEY });
    expect(spy).not.toHaveBeenCalledWith({ queryKey: ["conversations"] });
  });

  // Either can stop the automation managing its session's sharing, which the
  // session's grants list reports.
  it("update and delete refresh every session's grants", async () => {
    const { queryClient, wrapper } = makeWrapper();
    const spy = vi.spyOn(queryClient, "invalidateQueries");
    const update = renderHook(() => useUpdateScheduledTask(), { wrapper });
    await update.result.current.mutateAsync({ id: "st_1", input: { sessionMode: "new" } });
    expect(spy).toHaveBeenCalledWith({ queryKey: ["permissions"] });

    spy.mockClear();
    const remove = renderHook(() => useDeleteScheduledTask(), { wrapper });
    await remove.result.current.mutateAsync("st_1");
    expect(spy).toHaveBeenCalledWith({ queryKey: ["permissions"] });
  });

  it("deleting an automation that runs from a session refreshes the cached sessions", async () => {
    const { queryClient, wrapper } = makeWrapper();
    queryClient.setQueryData(SCHEDULED_TASKS_KEY, [{ ...TASK, sourceSessionId: "conv_copy" }]);
    const spy = vi.spyOn(queryClient, "invalidateQueries");
    const { result } = renderHook(() => useDeleteScheduledTask(), { wrapper });
    await result.current.mutateAsync(TASK.id);
    // The server cleared the copy's automation label; the sidebar must refetch it.
    for (const queryKey of [["conversations"], ["project-sessions"], ["session", "conv_copy"]]) {
      expect(spy).toHaveBeenCalledWith({ queryKey });
    }
  });

  it("a deleted task's detail page refetches instead of rendering from cache", async () => {
    const { queryClient, wrapper } = makeWrapper();
    vi.mocked(api.getScheduledTask).mockResolvedValue(TASK);
    const detail = renderHook(() => useScheduledTask(TASK.id), { wrapper });
    await waitFor(() => expect(detail.result.current.data).toEqual(TASK));
    queryClient.setQueryData(SCHEDULED_TASKS_KEY, [TASK]);
    detail.unmount();

    const { result } = renderHook(() => useDeleteScheduledTask(), { wrapper });
    await result.current.mutateAsync(TASK.id);

    // Back to the detail page: nothing cached to show, so it asks the server.
    vi.mocked(api.getScheduledTask).mockRejectedValue(new Error("not found"));
    const back = renderHook(() => useScheduledTask(TASK.id), { wrapper });
    expect(back.result.current.data).toBeUndefined();
    await waitFor(() => expect(back.result.current.isError).toBe(true));
    expect(queryClient.getQueryData(SCHEDULED_TASKS_KEY)).toEqual([]);
  });

  it("run-now calls the API and immediately invalidates the list, detail + runs", async () => {
    const { queryClient, wrapper } = makeWrapper();
    queryClient.setQueryData(scheduledTaskRunsKey("st_1"), [RUN]);
    const runs = renderHook(() => useScheduledTaskRuns("st_1"), { wrapper });
    expect(runs.result.current.isFetchedAfterMount).toBe(false);
    expect(api.listScheduledTaskRuns).not.toHaveBeenCalled();
    const spy = vi.spyOn(queryClient, "invalidateQueries");
    const { result } = renderHook(() => useRunScheduledTaskNow(), { wrapper });
    expect(await result.current.mutateAsync("st_1")).toBe("run_1");
    await waitFor(() => expect(runs.result.current.isFetchedAfterMount).toBe(true));
    expect(api.listScheduledTaskRuns).toHaveBeenCalledTimes(1);
    expect(api.runScheduledTaskNow).toHaveBeenCalledWith("st_1");
    // Refreshes the list (so the completion badge updates)…
    expect(spy).toHaveBeenCalledWith({ queryKey: SCHEDULED_TASKS_KEY });
    // …the detail query…
    expect(spy).toHaveBeenCalledWith({ queryKey: scheduledTaskKey("st_1") });
    // …and the fired task's run history, so the new "running" row appears at
    // once. Driving it to terminal is the refetchInterval's job, not this
    // mutation's — it must NOT start a poll of its own.
    expect(spy).toHaveBeenCalledWith({ queryKey: scheduledTaskRunsKey("st_1") });
  });

  it("run-now does NOT schedule its own follow-up refetches (no accelerated poll)", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: false });
    try {
      const { queryClient, wrapper } = makeWrapper();
      const refetchSpy = vi.spyOn(queryClient, "refetchQueries");
      const { result } = renderHook(() => useRunScheduledTaskNow(), { wrapper });

      await act(async () => {
        await result.current.mutateAsync("st_1");
      });
      // Well past the old ~20s poll budget: nothing self-scheduled fires.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(30_000);
      });

      expect(countRunRefetches(refetchSpy)).toBe(0);
    } finally {
      vi.useRealTimers();
    }
  });
});

// Run row running, conversation running (fresh fire, nothing settled yet).
const RUNNING_RUN: api.ScheduledTaskRun = {
  ...RUN,
  status: "running",
  conversationStatus: "running",
};
// Run row terminal but the CONVERSATION is still running — the intermediate
// state a run-status-only check would treat as settled one step too early.
const SUCCEEDED_CONV_RUNNING_RUN: api.ScheduledTaskRun = {
  ...RUN,
  status: "succeeded",
  conversationStatus: "running",
};
// Fully settled: run terminal AND conversation left "running".
const SUCCEEDED_RUN: api.ScheduledTaskRun = {
  ...RUN,
  status: "succeeded",
  conversationStatus: "idle",
};
// Host-less skipped run: terminal with no conversation — nothing to wait for.
const SKIPPED_NO_CONV_RUN: api.ScheduledTaskRun = {
  ...RUN,
  status: "skipped",
  conversationId: null,
  conversationStatus: null,
};

function countRunRefetches(spy: { mock: { calls: unknown[][] } }) {
  return spy.mock.calls.filter(
    (args) =>
      JSON.stringify(args[0]) === JSON.stringify({ queryKey: scheduledTaskRunsKey("st_1") }),
  ).length;
}

describe("hasUnsettledRun (the refetchInterval stop condition)", () => {
  it("is true while a run row is still scheduled, starting or running", () => {
    expect(hasUnsettledRun([RUNNING_RUN])).toBe(true);
    expect(hasUnsettledRun([{ ...RUN, status: "scheduled", conversationStatus: null }])).toBe(true);
    expect(hasUnsettledRun([{ ...RUN, status: "starting", conversationStatus: null }])).toBe(true);
  });

  it("stays true while the run row is terminal but its CONVERSATION still runs", () => {
    // The unread dot keys off the conversation, not the row — stopping here
    // would leave the dot grey until a remount refetched the idle conversation.
    expect(hasUnsettledRun([SUCCEEDED_CONV_RUNNING_RUN])).toBe(true);
  });

  it("is false once everything is terminal", () => {
    expect(hasUnsettledRun([SUCCEEDED_RUN])).toBe(false);
    expect(hasUnsettledRun([{ ...RUN, status: "failed", conversationStatus: "idle" }])).toBe(false);
  });

  it("is false for a terminal run with NO conversation (host-less skip)", () => {
    expect(hasUnsettledRun([SKIPPED_NO_CONV_RUN])).toBe(false);
  });

  it("is false for no-data / empty history rather than polling forever", () => {
    expect(hasUnsettledRun(undefined)).toBe(false);
    expect(hasUnsettledRun([])).toBe(false);
  });

  it("treats an unrecognised status as settled so polling can never strand", () => {
    // `incomplete` is an END state (the server's stale-run force-fail backstop).
    // Any status this client doesn't know must not keep the interval alive.
    expect(hasUnsettledRun([{ ...RUN, status: "incomplete", conversationStatus: "idle" }])).toBe(
      false,
    );
  });

  it("is true when ANY run in the history is unsettled, not just the newest", () => {
    expect(hasUnsettledRun([SUCCEEDED_RUN, { ...RUNNING_RUN, id: "run_old" }])).toBe(true);
  });
});

describe("useScheduledTaskRuns live refresh", () => {
  it("refreshes steps when a run is replaced or its settled session advances", async () => {
    const { wrapper } = makeWrapper();
    const previous = Array.from({ length: 20 }, (_, index) => ({
      ...SUCCEEDED_RUN,
      id: `run-old-${index}`,
    }));
    const current = [{ ...SUCCEEDED_RUN, id: "run-new" }, ...previous.slice(0, 19)];
    const stepsFor = (runs: api.ScheduledTaskRun[]) =>
      runs.map((run) => ({
        runId: run.id,
        planId: `plan-${run.id}`,
        isCurrent: true,
        workflowId: null,
        planName: null,
        steps: [],
        statuses: [],
      }));
    vi.mocked(api.listScheduledTaskRunSteps)
      .mockResolvedValueOnce(stepsFor(previous))
      .mockResolvedValueOnce(stepsFor(current));
    const { result, rerender } = renderHook(
      ({ runs }) => useScheduledTaskRunSteps("st_1", runs, true),
      { wrapper, initialProps: { runs: previous } },
    );
    await waitFor(() => expect(result.current.has("run-old-0")).toBe(true));
    rerender({ runs: current });
    expect(result.current.has("run-old-0")).toBe(true);
    expect(result.current.has("run-old-19")).toBe(false);
    await waitFor(() => expect(result.current.has("run-new")).toBe(true));
    expect(api.listScheduledTaskRunSteps).toHaveBeenCalledTimes(2);
    const working = [{ ...RUNNING_RUN, id: "run-working" }, ...current.slice(0, 19)];
    vi.mocked(api.listScheduledTaskRunSteps).mockResolvedValueOnce(stepsFor(working));
    rerender({ runs: working });
    await waitFor(() => expect(result.current.has("run-working")).toBe(true));
    const finished: api.ScheduledTaskRunSteps = {
      ...stepsFor(working)[0]!,
      workflowId: "a".repeat(32),
      steps: [{ id: "check", name: "Check results", goal: null, depends_on: [] }],
      statuses: [
        {
          id: "status-started",
          position: 1,
          created_at: 1_700_000_500,
          scheduled_task_run_id: "run-working",
          step: "check",
          author: { type: "agent" },
          kind: "status",
          content: { status: "started" },
        },
      ],
    };
    const settled = [{ ...SUCCEEDED_RUN, id: "run-working" }, ...current.slice(0, 19)];
    vi.mocked(api.listScheduledTaskRunSteps).mockResolvedValueOnce([finished]);
    rerender({ runs: settled });
    await waitFor(() => expect(result.current.get("run-working")).toEqual(finished));
    expect(api.listScheduledTaskRunSteps).toHaveBeenCalledTimes(4);

    // A short continuation can finish between history polls; a visible busy/idle
    // cycle must also avoid restoring the previous, still-fresh idle snapshot.
    const refreshSession = async (conversationStatus: string, position: number) => {
      const lastPlan = result.current.get("run-working");
      const updatedAt = 1_700_000_510 + position;
      const refreshed: api.ScheduledTaskRunSteps = {
        ...finished,
        statuses: [
          {
            ...finished.statuses[0]!,
            id: `status-${position}`,
            position,
            created_at: updatedAt,
            content: { status: conversationStatus === "running" ? "started" : "done" },
          },
        ],
      };
      vi.mocked(api.listScheduledTaskRunSteps).mockResolvedValueOnce([refreshed]);
      rerender({
        runs: [
          { ...settled[0]!, conversationStatus, conversationUpdatedAt: updatedAt },
          ...settled.slice(1),
        ],
      });
      expect(result.current.get("run-working")).toEqual(lastPlan);
      await waitFor(() => expect(result.current.get("run-working")).toEqual(refreshed));
    };
    await refreshSession("idle", 2);
    await refreshSession("running", 3);
    await refreshSession("idle", 4);
    expect(api.listScheduledTaskRunSteps).toHaveBeenCalledTimes(7);
  });

  it("asks for no steps while disabled, even with a run in flight", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: false });
    try {
      const { wrapper } = makeWrapper();
      // A viewer's history: in flight, with none of its session's data.
      const runs = [{ ...RUNNING_RUN, conversationStatus: null, conversationUpdatedAt: null }];
      vi.mocked(api.listScheduledTaskRunSteps).mockResolvedValueOnce([]);
      const { rerender } = renderHook(
        ({ enabled }) => useScheduledTaskRunSteps("st_1", runs, enabled),
        { wrapper, initialProps: { enabled: false } },
      );
      await act(async () => {
        await vi.advanceTimersByTimeAsync(30_000);
      });
      expect(api.listScheduledTaskRunSteps).not.toHaveBeenCalled();

      rerender({ enabled: true });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(api.listScheduledTaskRunSteps).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps refetching a >20s run until it settles, WITHOUT a remount", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: false });
    try {
      const { wrapper } = makeWrapper();
      // A realistically SLOW run: still running well past the old 20s poll
      // budget (which is exactly why the row used to spin forever), settling
      // only at ~60s. Each phase must be observed live by the same mount.
      vi.mocked(api.listScheduledTaskRuns).mockResolvedValue([RUNNING_RUN]);

      const { result } = renderHook(() => useScheduledTaskRuns("st_1"), { wrapper });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(result.current.isSuccess).toBe(true);

      const callsAtStart = vi.mocked(api.listScheduledTaskRuns).mock.calls.length;

      // Past the OLD 20s budget the run is still going — the interval must not
      // have given up.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(30_000);
      });
      const callsAt30s = vi.mocked(api.listScheduledTaskRuns).mock.calls.length;
      expect(callsAt30s).toBeGreaterThan(callsAtStart);
      // Still spinning on-screen, which is correct — the run really is running.
      expect(result.current.data).toEqual([RUNNING_RUN]);

      // The row goes terminal while its conversation is still running: keep going.
      vi.mocked(api.listScheduledTaskRuns).mockResolvedValue([SUCCEEDED_CONV_RUNNING_RUN]);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(12_000);
      });
      const callsAfterRowTerminal = vi.mocked(api.listScheduledTaskRuns).mock.calls.length;
      expect(callsAfterRowTerminal).toBeGreaterThan(callsAt30s);

      // Conversation settles too — the row is now fully terminal on-screen, with
      // no navigation away and back (the bug being fixed).
      vi.mocked(api.listScheduledTaskRuns).mockResolvedValue([SUCCEEDED_RUN]);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(12_000);
      });
      expect(result.current.data).toEqual([SUCCEEDED_RUN]);

      // …and polling drops to the idle cadence: a minute brings one or two
      // requests, where the in-flight cadence would make fifteen.
      const callsAfterSettled = vi.mocked(api.listScheduledTaskRuns).mock.calls.length;
      await act(async () => {
        await vi.advanceTimersByTimeAsync(60_000);
      });
      const idleCalls = vi.mocked(api.listScheduledTaskRuns).mock.calls.length - callsAfterSettled;
      expect(idleCalls).toBeGreaterThanOrEqual(1);
      expect(idleCalls).toBeLessThanOrEqual(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps a slow poll while the history is settled, so a later scheduled run appears", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: false });
    try {
      const { wrapper } = makeWrapper();
      vi.mocked(api.listScheduledTaskRuns).mockResolvedValue([SUCCEEDED_RUN]);

      const { result } = renderHook(() => useScheduledTaskRuns("st_1"), { wrapper });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(result.current.data).toEqual([SUCCEEDED_RUN]);

      // No fast polling while everything is settled.
      const callsAfterFirstFetch = vi.mocked(api.listScheduledTaskRuns).mock.calls.length;
      await act(async () => {
        await vi.advanceTimersByTimeAsync(20_000);
      });
      expect(vi.mocked(api.listScheduledTaskRuns).mock.calls.length).toBe(callsAfterFirstFetch);

      // The schedule fires while the page stays open: the slow poll finds it.
      vi.mocked(api.listScheduledTaskRuns).mockResolvedValue([RUNNING_RUN, SUCCEEDED_RUN]);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(11_000);
      });
      expect(result.current.data).toEqual([RUNNING_RUN, SUCCEEDED_RUN]);
    } finally {
      vi.useRealTimers();
    }
  });

  it("stops refetching once the page unmounts", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: false });
    try {
      const { wrapper } = makeWrapper();
      // Never settles — only the unmount can stop this.
      vi.mocked(api.listScheduledTaskRuns).mockResolvedValue([RUNNING_RUN]);

      const { result, unmount } = renderHook(() => useScheduledTaskRuns("st_1"), { wrapper });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(result.current.isSuccess).toBe(true);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(10_000);
      });

      unmount();
      const callsAtUnmount = vi.mocked(api.listScheduledTaskRuns).mock.calls.length;
      await act(async () => {
        await vi.advanceTimersByTimeAsync(60_000);
      });
      expect(vi.mocked(api.listScheduledTaskRuns).mock.calls.length).toBe(callsAtUnmount);
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps polling while awaitingRun even though the history is all-terminal", async () => {
    // REGRESSION: `POST /run` returns 202 and the server writes the run row a few
    // seconds LATER, so the invalidate right after a fire sees a history that is
    // still entirely terminal. Keying the interval on run status alone made it
    // evaluate to `false` at that moment and never restart — the new row never
    // appeared at all.
    vi.useFakeTimers({ shouldAdvanceTime: false });
    try {
      const { queryClient, wrapper } = makeWrapper();
      vi.mocked(api.listScheduledTaskRuns).mockResolvedValue([SUCCEEDED_RUN]);

      const { result } = renderHook(() => useScheduledTaskRuns("st_1", true, true), { wrapper });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(result.current.isSuccess).toBe(true);

      const callsAtStart = vi.mocked(api.listScheduledTaskRuns).mock.calls.length;
      // The fired row lands a few seconds in; polling must still be running.
      vi.mocked(api.listScheduledTaskRuns).mockResolvedValue([
        { ...RUNNING_RUN, id: "run_new" },
        SUCCEEDED_RUN,
      ]);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(10_000);
      });

      // Polling kept going despite the all-terminal history, and picked the new
      // row up. Asserted on the cache the poll writes rather than the rendered
      // value, which lags it by a tick under fake timers.
      expect(vi.mocked(api.listScheduledTaskRuns).mock.calls.length).toBeGreaterThan(callsAtStart);
      const cached = queryClient.getQueryData<api.ScheduledTaskRun[]>(scheduledTaskRunsKey("st_1"));
      expect(cached?.[0]?.id).toBe("run_new");
    } finally {
      vi.useRealTimers();
    }
  });

  it("does not fetch at all while disabled", async () => {
    const { wrapper } = makeWrapper();
    vi.mocked(api.listScheduledTaskRuns).mockResolvedValue([RUNNING_RUN]);
    renderHook(() => useScheduledTaskRuns("st_1", false), { wrapper });
    expect(api.listScheduledTaskRuns).not.toHaveBeenCalled();
  });
});

describe("useScheduledTaskRunStats", () => {
  const today = () => dateInTimezone(new Date(), localTimezone());
  const stats = (succeeded: number, lastDay = today()): api.ScheduledTaskRunStats => ({
    timezone: "UTC",
    days: [{ date: lastDay, succeeded, failed: 0, skipped: 0, inProgress: 0 }],
    truncated: false,
  });
  const running: api.ScheduledTaskRun[] = [{ ...SUCCEEDED_RUN, id: "run_1", status: "running" }];
  const succeeded: api.ScheduledTaskRun[] = [{ ...SUCCEEDED_RUN, id: "run_1" }];

  beforeEach(() => {
    // An answer one test queued and never used would otherwise answer the next.
    vi.mocked(api.getScheduledTaskRunStats).mockReset();
    // The counts' last day is compared with the clock's, so the day is held still.
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date(2026, 5, 10, 12));
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("asks for the range in the viewer's timezone, and again when a listed run changes or appears", async () => {
    const { wrapper } = makeWrapper();
    vi.mocked(api.getScheduledTaskRunStats)
      .mockResolvedValueOnce(stats(0))
      .mockResolvedValue(stats(1));
    const { result, rerender } = renderHook(
      ({ runs }: { runs: api.ScheduledTaskRun[] | undefined }) =>
        useScheduledTaskRunStats("st_1", 28, runs, true),
      { wrapper, initialProps: { runs: undefined as api.ScheduledTaskRun[] | undefined } },
    );
    await waitFor(() => expect(result.current.data).toEqual(stats(0)));
    expect(api.getScheduledTaskRunStats).toHaveBeenCalledWith("st_1", {
      days: 28,
      timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
    });

    // The run list arriving, or polling without a change, is nothing new to count.
    rerender({ runs: running });
    rerender({ runs: [...running] });
    expect(api.getScheduledTaskRunStats).toHaveBeenCalledTimes(1);

    rerender({ runs: succeeded });
    await waitFor(() => expect(result.current.data).toEqual(stats(1)));
    expect(api.getScheduledTaskRunStats).toHaveBeenCalledTimes(2);

    // A run that appears in the list is one more to count.
    rerender({ runs: [{ ...SUCCEEDED_RUN, id: "run_2", status: "running" }, ...succeeded] });
    await waitFor(() => expect(api.getScheduledTaskRunStats).toHaveBeenCalledTimes(3));
  });

  it("asks again once the first counts arrive, for a run that changed while they loaded", async () => {
    const { wrapper } = makeWrapper();
    let answerFirst: (value: api.ScheduledTaskRunStats) => void = () => {};
    vi.mocked(api.getScheduledTaskRunStats)
      .mockReturnValueOnce(
        new Promise((resolve) => {
          answerFirst = resolve;
        }),
      )
      .mockResolvedValue(stats(1));
    const { result, rerender } = renderHook(
      ({ runs }: { runs: api.ScheduledTaskRun[] }) =>
        useScheduledTaskRunStats("st_1", 28, runs, true),
      { wrapper, initialProps: { runs: running } },
    );

    // The request on its way is left to answer: it may be that the server has no counts.
    rerender({ runs: succeeded });
    expect(api.getScheduledTaskRunStats).toHaveBeenCalledTimes(1);

    // Its answer may be from before the run finished.
    await act(async () => answerFirst(stats(0)));
    await waitFor(() => expect(result.current.data).toEqual(stats(1)));
    expect(api.getScheduledTaskRunStats).toHaveBeenCalledTimes(2);
  });

  it("asks again when the page is reopened, however fresh the counts it left", async () => {
    const { wrapper } = makeWrapper();
    vi.mocked(api.getScheduledTaskRunStats)
      .mockResolvedValueOnce(stats(1))
      .mockResolvedValue(stats(2));
    const opened = renderHook(() => useScheduledTaskRunStats("st_1", 28, succeeded, true), {
      wrapper,
    });
    await waitFor(() => expect(opened.result.current.data).toEqual(stats(1)));
    opened.unmount();

    // The cached counts may predate a run that changed while the page was closing.
    const reopened = renderHook(() => useScheduledTaskRunStats("st_1", 28, succeeded, true), {
      wrapper,
    });
    await waitFor(() => expect(reopened.result.current.data).toEqual(stats(2)));
    expect(api.getScheduledTaskRunStats).toHaveBeenCalledTimes(2);
  });

  it("asks once when the automation's first run turns the chart on", async () => {
    const { wrapper } = makeWrapper();
    vi.mocked(api.getScheduledTaskRunStats).mockResolvedValue(stats(0));
    const { result, rerender } = renderHook(
      ({ runs }: { runs: api.ScheduledTaskRun[] }) =>
        useScheduledTaskRunStats("st_1", 28, runs, runs.length > 0),
      { wrapper, initialProps: { runs: [] as api.ScheduledTaskRun[] } },
    );

    rerender({ runs: running });
    await waitFor(() => expect(result.current.data).toEqual(stats(0)));
    expect(api.getScheduledTaskRunStats).toHaveBeenCalledTimes(1);
  });

  it("keeps asking once the viewer's day has moved on, until the counts end on it", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: false });
    try {
      vi.setSystemTime(new Date(2026, 5, 10, 23, 58, 45));
      const { wrapper } = makeWrapper();
      vi.mocked(api.getScheduledTaskRunStats)
        .mockResolvedValueOnce(stats(1, "2026-06-10"))
        // A server whose clock is behind the browser's still ends the range on the 10th.
        .mockResolvedValueOnce(stats(1, "2026-06-10"))
        .mockResolvedValue(stats(2, "2026-06-11"));
      const { result } = renderHook(() => useScheduledTaskRunStats("st_1", 7, succeeded, true), {
        wrapper,
      });
      const tick = (ms: number) =>
        act(async () => {
          await vi.advanceTimersByTimeAsync(ms);
        });
      await tick(0);
      expect(result.current.data).toEqual(stats(1, "2026-06-10"));

      // The clock ticks twice more before midnight: the range still ends today.
      await tick(2 * TICK_MS);
      expect(api.getScheduledTaskRunStats).toHaveBeenCalledTimes(1);

      await tick(TICK_MS);
      expect(api.getScheduledTaskRunStats).toHaveBeenCalledTimes(2);
      await tick(TICK_MS);
      expect(api.getScheduledTaskRunStats).toHaveBeenCalledTimes(3);
      // Let the last answer's queued observer notification run.
      await tick(1);
      expect(result.current.data).toEqual(stats(2, "2026-06-11"));

      // The counts end on the viewer's day again, so the clock stops asking.
      await tick(2 * TICK_MS);
      expect(api.getScheduledTaskRunStats).toHaveBeenCalledTimes(3);
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps the previous range's counts while another range loads", async () => {
    const { wrapper } = makeWrapper();
    let resolveWeek: (value: api.ScheduledTaskRunStats) => void = () => {};
    vi.mocked(api.getScheduledTaskRunStats)
      .mockResolvedValueOnce(stats(4))
      .mockReturnValueOnce(
        new Promise((resolve) => {
          resolveWeek = resolve;
        }),
      );
    const { result, rerender } = renderHook(
      ({ days }: { days: number }) => useScheduledTaskRunStats("st_1", days, succeeded, true),
      { wrapper, initialProps: { days: 28 } },
    );
    await waitFor(() => expect(result.current.data).toEqual(stats(4)));

    rerender({ days: 7 });
    expect(result.current.data).toEqual(stats(4));
    expect(result.current.isPlaceholderData).toBe(true);
    await act(async () => resolveWeek(stats(1)));
    await waitFor(() => expect(result.current.isPlaceholderData).toBe(false));
    expect(result.current.data).toEqual(stats(1));
  });

  it("asks again once another range's counts arrive, for a run that changed while they loaded", async () => {
    const { wrapper } = makeWrapper();
    let answerWeek: (value: api.ScheduledTaskRunStats) => void = () => {};
    vi.mocked(api.getScheduledTaskRunStats)
      .mockResolvedValueOnce(stats(4))
      .mockReturnValueOnce(
        new Promise((resolve) => {
          answerWeek = resolve;
        }),
      )
      .mockResolvedValue(stats(2));
    const { result, rerender } = renderHook(
      ({ days, runs }: { days: number; runs: api.ScheduledTaskRun[] }) =>
        useScheduledTaskRunStats("st_1", days, runs, true),
      { wrapper, initialProps: { days: 28, runs: running } },
    );
    await waitFor(() => expect(result.current.data).toEqual(stats(4)));

    // A run finishes while the last 7 days load behind the 4 weeks' counts.
    rerender({ days: 7, runs: running });
    rerender({ days: 7, runs: succeeded });
    expect(result.current.isPlaceholderData).toBe(true);
    expect(api.getScheduledTaskRunStats).toHaveBeenCalledTimes(2);

    // The answer on its way may be from before the run finished.
    await act(async () => answerWeek(stats(1)));
    await waitFor(() => expect(result.current.data).toEqual(stats(2)));
    expect(api.getScheduledTaskRunStats).toHaveBeenCalledTimes(3);
    expect(api.getScheduledTaskRunStats).toHaveBeenLastCalledWith("st_1", {
      days: 7,
      timezone: localTimezone(),
    });
  });

  it("asks once after a refresh on its way, however many runs changed meanwhile", async () => {
    const { wrapper } = makeWrapper();
    let answerRefresh: (value: api.ScheduledTaskRunStats) => void = () => {};
    vi.mocked(api.getScheduledTaskRunStats)
      .mockResolvedValueOnce(stats(1))
      .mockReturnValueOnce(
        new Promise((resolve) => {
          answerRefresh = resolve;
        }),
      )
      .mockResolvedValue(stats(3));
    const { result, rerender } = renderHook(
      ({ runs }: { runs: api.ScheduledTaskRun[] }) =>
        useScheduledTaskRunStats("st_1", 28, runs, true),
      { wrapper, initialProps: { runs: running } },
    );
    await waitFor(() => expect(result.current.data).toEqual(stats(1)));

    // A run finishes: the loaded counts are refreshed in the background.
    rerender({ runs: succeeded });
    await waitFor(() => expect(api.getScheduledTaskRunStats).toHaveBeenCalledTimes(2));
    // Two more changes while that refresh is on its way start nothing.
    const another = { ...SUCCEEDED_RUN, id: "run_2" };
    rerender({ runs: [{ ...another, status: "running" }, ...succeeded] });
    rerender({ runs: [another, ...succeeded] });
    expect(api.getScheduledTaskRunStats).toHaveBeenCalledTimes(2);

    // Its answer may predate them, so one request follows it.
    await act(async () => answerRefresh(stats(2)));
    await waitFor(() => expect(result.current.data).toEqual(stats(3)));
    expect(api.getScheduledTaskRunStats).toHaveBeenCalledTimes(3);
  });

  it("asks once after the refresh a cached range gets when it is picked again", async () => {
    const { wrapper } = makeWrapper();
    let answerMonth: (value: api.ScheduledTaskRunStats) => void = () => {};
    vi.mocked(api.getScheduledTaskRunStats)
      .mockResolvedValueOnce(stats(4))
      .mockResolvedValueOnce(stats(1))
      .mockResolvedValueOnce(stats(1))
      .mockReturnValueOnce(
        new Promise((resolve) => {
          answerMonth = resolve;
        }),
      )
      .mockResolvedValue(stats(6));
    const { result, rerender } = renderHook(
      ({ days, runs }: { days: number; runs: api.ScheduledTaskRun[] }) =>
        useScheduledTaskRunStats("st_1", days, runs, true),
      { wrapper, initialProps: { days: 28, runs: running } },
    );
    await waitFor(() => expect(result.current.data).toEqual(stats(4)));
    rerender({ days: 7, runs: running });
    await waitFor(() => expect(result.current.isPlaceholderData).toBe(false));
    // A run finishes: the last 7 days are refreshed, and the cached 4 weeks are out of date.
    rerender({ days: 7, runs: succeeded });
    await waitFor(() => expect(api.getScheduledTaskRunStats).toHaveBeenCalledTimes(3));
    await waitFor(() => expect(result.current.isFetching).toBe(false));

    // Picked again, the 4 weeks show their cached counts while they are read again.
    rerender({ days: 28, runs: succeeded });
    await waitFor(() => expect(api.getScheduledTaskRunStats).toHaveBeenCalledTimes(4));
    expect(result.current.data).toEqual(stats(4));
    // A run that appears meanwhile waits for that answer.
    rerender({ days: 28, runs: [{ ...SUCCEEDED_RUN, id: "run_2" }, ...succeeded] });
    expect(api.getScheduledTaskRunStats).toHaveBeenCalledTimes(4);

    await act(async () => answerMonth(stats(5)));
    await waitFor(() => expect(result.current.data).toEqual(stats(6)));
    expect(api.getScheduledTaskRunStats).toHaveBeenCalledTimes(5);
    expect(api.getScheduledTaskRunStats).toHaveBeenLastCalledWith("st_1", {
      days: 28,
      timezone: localTimezone(),
    });
  });

  it("asks again for a range picked again, however fresh the counts it left", async () => {
    const { wrapper } = makeWrapper();
    vi.mocked(api.getScheduledTaskRunStats)
      .mockResolvedValueOnce(stats(4))
      .mockResolvedValueOnce(stats(1))
      .mockResolvedValue(stats(5));
    const { result, rerender } = renderHook(
      ({ days }: { days: number }) => useScheduledTaskRunStats("st_1", days, succeeded, true),
      { wrapper, initialProps: { days: 28 } },
    );
    await waitFor(() => expect(result.current.data).toEqual(stats(4)));
    rerender({ days: 7 });
    await waitFor(() => expect(result.current.data).toEqual(stats(1)));

    // The cached 4 weeks show at once, and are read again: a run may have changed since.
    rerender({ days: 28 });
    expect(result.current.data).toEqual(stats(4));
    await waitFor(() => expect(result.current.data).toEqual(stats(5)));
    expect(api.getScheduledTaskRunStats).toHaveBeenCalledTimes(3);
  });

  it("asks again when the chart is turned back on after a run changed", async () => {
    const { wrapper } = makeWrapper();
    vi.mocked(api.getScheduledTaskRunStats)
      .mockResolvedValueOnce(stats(0))
      .mockResolvedValue(stats(1));
    const { result, rerender } = renderHook(
      ({ runs, enabled }: { runs: api.ScheduledTaskRun[]; enabled: boolean }) =>
        useScheduledTaskRunStats("st_1", 28, runs, enabled),
      { wrapper, initialProps: { runs: running, enabled: true } },
    );
    await waitFor(() => expect(result.current.data).toEqual(stats(0)));

    // Run changes aren't followed while the chart is off.
    rerender({ runs: running, enabled: false });
    rerender({ runs: succeeded, enabled: false });
    expect(api.getScheduledTaskRunStats).toHaveBeenCalledTimes(1);

    rerender({ runs: succeeded, enabled: true });
    await waitFor(() => expect(result.current.data).toEqual(stats(1)));
    expect(api.getScheduledTaskRunStats).toHaveBeenCalledTimes(2);
  });

  it("reports another range's failure in place of the previous range's counts", async () => {
    const { wrapper } = makeWrapper();
    const refused = new api.ScheduledTaskApiError("Bad request", 400, null);
    vi.mocked(api.getScheduledTaskRunStats)
      .mockResolvedValueOnce(stats(4))
      .mockRejectedValueOnce(refused);
    const { result, rerender } = renderHook(
      ({ days }: { days: number }) => useScheduledTaskRunStats("st_1", days, succeeded, true),
      { wrapper, initialProps: { days: 28 } },
    );
    await waitFor(() => expect(result.current.data).toEqual(stats(4)));

    rerender({ days: 7 });
    await waitFor(() => expect(result.current.error).toBe(refused));
    expect(result.current.data).toBeUndefined();
    expect(result.current.isPlaceholderData).toBe(false);
  });

  it("asks a server that doesn't count runs once, however the run list changes", async () => {
    const { wrapper } = makeWrapper();
    const notFound = new api.ScheduledTaskApiError("Not found", 404, null);
    let refuse: (error: unknown) => void = () => {};
    vi.mocked(api.getScheduledTaskRunStats).mockReturnValue(
      new Promise((_, reject) => {
        refuse = reject;
      }),
    );
    const { result, rerender } = renderHook(
      ({ runs }: { runs: api.ScheduledTaskRun[] }) =>
        useScheduledTaskRunStats("st_1", 28, runs, true),
      { wrapper, initialProps: { runs: [...running, { ...SUCCEEDED_RUN, id: "run_0" }] } },
    );
    // A run changes before the server has answered that it has no counts.
    rerender({ runs: running });
    await act(async () => refuse(notFound));
    await waitFor(() => expect(result.current.error).toBe(notFound));

    rerender({ runs: succeeded });
    rerender({ runs: [{ ...SUCCEEDED_RUN, id: "run_2", status: "running" }, ...succeeded] });

    expect(result.current.error).toBe(notFound);
    expect(api.getScheduledTaskRunStats).toHaveBeenCalledTimes(1);

    // Nor when the network comes back.
    await act(async () => {
      onlineManager.setOnline(false);
      onlineManager.setOnline(true);
    });
    expect(api.getScheduledTaskRunStats).toHaveBeenCalledTimes(1);
  });

  it("asks again only after a failure that may end differently", () => {
    const answer = (status: number) => new api.ScheduledTaskApiError("answered", status, null);

    // A bad timezone, a missing route and a store that can't count runs answer the same again.
    expect([400, 404, 501].map((status) => retryRunStats(0, answer(status)))).toEqual([
      false,
      false,
      false,
    ]);
    expect([0, 2, 3].map((failures) => retryRunStats(failures, answer(500)))).toEqual([
      true,
      true,
      false,
    ]);
    expect(retryRunStats(0, new TypeError("Failed to fetch"))).toBe(true);
  });

  it("doesn't fetch while disabled", () => {
    const { wrapper } = makeWrapper();
    const { rerender } = renderHook(
      ({ runs }: { runs: api.ScheduledTaskRun[] }) =>
        useScheduledTaskRunStats("st_1", 28, runs, false),
      { wrapper, initialProps: { runs: running } },
    );
    rerender({ runs: succeeded });
    expect(api.getScheduledTaskRunStats).not.toHaveBeenCalled();
  });
});

describe("useScheduledTaskRunPullRequests", () => {
  const pullRequest = (state: string | null): api.ScheduledTaskRunPullRequest => ({
    url: "https://github.com/example/repo/pull/1",
    provider: "github",
    repository: "example/repo",
    number: 1,
    relationship: "created",
    state,
  });
  const page = (
    states: (string | null)[],
    refreshPending = false,
  ): api.ScheduledTaskRunPullRequestsPage => ({
    runs: states.length ? [{ runId: "run_1", pullRequests: states.map(pullRequest) }] : [],
    refreshPending,
  });
  // Settled long ago, so a late PR report can't still arrive.
  const runs = [{ ...SUCCEEDED_RUN, id: "run_1" }];
  const tick = (ms: number) =>
    act(async () => {
      await vi.advanceTimersByTimeAsync(ms);
    });
  const cachedStates = (queryClient: QueryClient) =>
    queryClient
      .getQueriesData<api.ScheduledTaskRunPullRequestsPage>({
        queryKey: ["scheduled-task-run-pull-requests", "st_1"],
      })[0]?.[1]
      ?.runs.flatMap((run) => run.pullRequests.map((pr) => pr.state));

  it("asks again each minute only while a settled run has an open or unknown PR", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: false });
    try {
      const { wrapper, queryClient } = makeWrapper();
      vi.mocked(api.listScheduledTaskRunPullRequests)
        .mockResolvedValueOnce(page(["OPEN"]))
        .mockResolvedValueOnce(page([null]))
        .mockResolvedValue(page(["MERGED"]));
      const { result } = renderHook(() => useScheduledTaskRunPullRequests("st_1", runs, true), {
        wrapper,
      });
      await tick(0);
      expect(result.current.get("run_1")?.pullRequests[0]?.state).toBe("OPEN");
      expect(api.listScheduledTaskRunPullRequests).toHaveBeenCalledWith("st_1", { limit: 20 });
      // An unknown state keeps asking too.
      await tick(60_000);
      expect(cachedStates(queryClient)).toEqual([null]);
      await tick(60_000);
      expect(cachedStates(queryClient)).toEqual(["MERGED"]);
      // Every PR has settled, so nothing asks again.
      await tick(180_000);
      expect(api.listScheduledTaskRunPullRequests).toHaveBeenCalledTimes(3);
    } finally {
      vi.useRealTimers();
    }
  });

  it("finds PRs a background refresh stores after an empty answer, with the runs unchanged", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: false });
    try {
      const { wrapper, queryClient } = makeWrapper();
      vi.mocked(api.listScheduledTaskRunPullRequests)
        .mockResolvedValueOnce(page([], true))
        .mockResolvedValue(page(["MERGED"]));
      renderHook(() => useScheduledTaskRunPullRequests("st_1", runs, true), { wrapper });
      await tick(0);
      expect(cachedStates(queryClient)).toEqual([]);
      await tick(60_000);
      expect(cachedStates(queryClient)).toEqual(["MERGED"]);
      await tick(180_000);
      expect(api.listScheduledTaskRunPullRequests).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps asking for a few minutes after a run finishes, for its last PR report", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: false });
    try {
      const { wrapper } = makeWrapper();
      const finished = [
        { ...SUCCEEDED_RUN, id: "run_1", finishedAt: Math.floor(Date.now() / 1000) },
      ];
      vi.mocked(api.listScheduledTaskRunPullRequests).mockResolvedValue(page([]));
      renderHook(() => useScheduledTaskRunPullRequests("st_1", finished, true), { wrapper });
      await tick(0);
      await tick(4 * 60_000);
      const asked = vi.mocked(api.listScheduledTaskRunPullRequests).mock.calls.length;
      expect(asked).toBeGreaterThanOrEqual(4);
      await tick(5 * 60_000);
      expect(vi.mocked(api.listScheduledTaskRunPullRequests).mock.calls.length).toBeLessThanOrEqual(
        asked + 1,
      );
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps each page's PRs with their runs when pages answer out of order", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: false });
    try {
      const { wrapper } = makeWrapper();
      const many = Array.from({ length: 21 }, (_, index) => ({
        ...SUCCEEDED_RUN,
        id: `run_${index}`,
      }));
      let answerFirst: (page: api.ScheduledTaskRunPullRequestsPage) => void = () => {};
      vi.mocked(api.listScheduledTaskRunPullRequests).mockImplementation((_id, { after }) =>
        after === undefined
          ? new Promise((resolve) => {
              answerFirst = resolve;
            })
          : Promise.resolve({
              runs: [{ runId: "run_20", pullRequests: [pullRequest("CLOSED")] }],
              refreshPending: false,
            }),
      );
      const { result } = renderHook(() => useScheduledTaskRunPullRequests("st_1", many, true), {
        wrapper,
      });
      await tick(0);
      expect(api.listScheduledTaskRunPullRequests).toHaveBeenCalledWith("st_1", {
        limit: 20,
        after: "run_19",
      });
      expect(result.current.get("run_20")?.pullRequests[0]?.state).toBe("CLOSED");
      answerFirst({
        runs: [{ runId: "run_0", pullRequests: [pullRequest("MERGED")] }],
        refreshPending: false,
      });
      await tick(0);
      expect(result.current.get("run_0")?.pullRequests[0]?.state).toBe("MERGED");
      expect(result.current.get("run_20")?.pullRequests[0]?.state).toBe("CLOSED");
    } finally {
      vi.useRealTimers();
    }
  });

  it("refreshes changed sessions across pages without waking unrelated settled history", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: false });
    try {
      const { wrapper } = makeWrapper();
      const history = Array.from({ length: 61 }, (_, index) => ({
        ...(index === 0 ? RUNNING_RUN : SUCCEEDED_RUN),
        id: `run_${index}`,
        conversationId: index === 40 ? "c_0" : `c_${index}`,
      }));
      const requests = vi
        .mocked(api.listScheduledTaskRunPullRequests)
        .mockImplementation(async (_id, { after }) => page([], after === "run_59"));
      const { rerender } = renderHook(
        ({ current }) => useScheduledTaskRunPullRequests("st_1", current, true),
        { wrapper, initialProps: { current: history } },
      );
      await tick(0);
      expect(requests).toHaveBeenCalledTimes(4);

      requests.mockClear();
      const settled = history.map((run) =>
        run.id === "run_0"
          ? { ...run, status: "succeeded" as const, conversationStatus: "idle" }
          : run,
      );
      rerender({ current: settled });
      await tick(0);
      expect(requests.mock.calls.map(([, { after }]) => after)).toEqual([
        undefined,
        "run_39",
        "run_59",
      ]);

      requests.mockClear();
      const updated = settled.map((run) =>
        run.id === "run_20" ? { ...run, conversationUpdatedAt: 1_700_000_900 } : run,
      );
      rerender({ current: updated });
      await tick(0);
      expect(requests.mock.calls.map(([, { after }]) => after)).toEqual(["run_19", "run_59"]);

      requests.mockClear();
      rerender({ current: updated.map((run) => ({ ...run, viewerUnread: true })) });
      await tick(0);
      expect(requests).not.toHaveBeenCalled();

      const reassigned = updated.map((run) =>
        run.id === "run_0" ? { ...run, conversationId: "c_20" } : run,
      );
      rerender({ current: reassigned });
      await tick(0);
      expect(requests.mock.calls.map(([, { after }]) => after)).toEqual([
        undefined,
        "run_19",
        "run_39",
        "run_59",
      ]);
    } finally {
      vi.useRealTimers();
    }
  });

  it("still refreshes mutable and failed pages when an unrelated run changes", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: false });
    try {
      const { wrapper } = makeWrapper();
      const history = Array.from({ length: 100 }, (_, index) => ({
        ...(index === 60 ? SUCCEEDED_CONV_RUNNING_RUN : SUCCEEDED_RUN),
        id: `run_${index}`,
        conversationId: `c_${index}`,
        finishedAt: index === 80 ? Math.floor(Date.now() / 1000) : 1_700_000_000,
      }));
      const requests = vi
        .mocked(api.listScheduledTaskRunPullRequests)
        .mockResolvedValueOnce(page([]))
        .mockResolvedValueOnce(page(["OPEN"]))
        .mockRejectedValueOnce(new Error("server unavailable"))
        .mockResolvedValue(page([]));
      const { rerender } = renderHook(
        ({ current }) => useScheduledTaskRunPullRequests("st_1", current, true),
        { wrapper, initialProps: { current: history } },
      );
      await tick(0);
      requests.mockClear();
      rerender({
        current: [{ ...history[0]!, conversationUpdatedAt: 1_700_000_900 }, ...history.slice(1)],
      });
      await tick(0);
      expect(requests.mock.calls.map(([, { after }]) => after)).toEqual([
        undefined,
        "run_19",
        "run_39",
        "run_59",
        "run_79",
      ]);
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps the PRs it has when asking again fails, and asks until the server is back", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: false });
    try {
      const { wrapper, queryClient } = makeWrapper();
      vi.mocked(api.listScheduledTaskRunPullRequests)
        .mockResolvedValueOnce(page(["MERGED"]))
        .mockRejectedValueOnce(new Error("server unavailable"))
        .mockResolvedValue(page(["MERGED", "OPEN"]));
      const { result, rerender } = renderHook(
        ({ current }) => useScheduledTaskRunPullRequests("st_1", current, true),
        { wrapper, initialProps: { current: runs } },
      );
      await tick(0);
      // Settled, so nothing asks again on its own.
      await tick(180_000);
      expect(api.listScheduledTaskRunPullRequests).toHaveBeenCalledTimes(1);
      // Chat in the run's session makes the page ask again, and that request fails.
      rerender({ current: [{ ...runs[0]!, conversationUpdatedAt: 1_700_000_900 }] });
      await tick(0);
      expect(api.listScheduledTaskRunPullRequests).toHaveBeenCalledTimes(2);
      expect(result.current.get("run_1")?.pullRequests[0]?.state).toBe("MERGED");
      // It keeps asking each minute after the failure, and recovers.
      await tick(60_000);
      expect(api.listScheduledTaskRunPullRequests).toHaveBeenCalledTimes(3);
      expect(cachedStates(queryClient)).toEqual(["MERGED", "OPEN"]);
    } finally {
      vi.useRealTimers();
    }
  });

  it("asks for nothing while disabled", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: false });
    try {
      const { wrapper } = makeWrapper();
      renderHook(() => useScheduledTaskRunPullRequests("st_1", [RUNNING_RUN], false), {
        wrapper,
      });
      await tick(30_000);
      expect(api.listScheduledTaskRunPullRequests).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });
});
