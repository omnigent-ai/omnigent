// A Factory project's automations beside its board: the recurring work filed under the project
// that the caller owns or that's shared with them. An owner can pause, resume or run each one;
// a viewer sees whose it is.

import { useEffect, useMemo, useRef } from "react";
import { PauseIcon, PlayIcon, XIcon, ZapIcon } from "lucide-react";
import { automationOwnerName, isSharedWithViewer } from "@/components/scheduled/ownerOnlyActions";
import { isTriggerPrompt } from "@/components/scheduled/triggerTemplates";
import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import { showToast } from "@/components/ui/toast";
import { useAutomationsEnabled } from "@/hooks/useConversations";
import { useNow } from "@/hooks/useNow";
import {
  useRunScheduledTaskNow,
  useScheduledTasks,
  useSharedScheduledTasks,
  useUpdateScheduledTask,
} from "@/hooks/useScheduledTasks";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { automationPagePath } from "@/lib/automationFromSession";
import { Link } from "@/lib/routing";
import { describeSchedule, formatNextRunAt, formatRunTimestamp } from "@/lib/scheduleText";
import {
  ScheduledTaskApiError,
  type ScheduledTask,
  type ScheduledTaskRunStatus,
} from "@/lib/scheduledTasksApi";
import { cn } from "@/lib/utils";
import { NO_UNAVAILABLE_TOOLS, type FactoryProjectToolId } from "./FactoryProjectToolsRail";

const AUTOMATIONS_UNAVAILABLE: ReadonlySet<FactoryProjectToolId> = new Set<FactoryProjectToolId>([
  "automations",
]);

const LAST_RUN_LABELS: Record<ScheduledTaskRunStatus, string> = {
  scheduled: "Scheduled",
  starting: "Running",
  running: "Running",
  succeeded: "Succeeded",
  failed: "Failed",
  skipped: "Skipped",
  incomplete: "Incomplete",
};

/**
 * The rail tools this board can't offer: Automations unless the caller has automations and the
 * server files them under projects.
 */
export function useUnavailableProjectTools(): ReadonlySet<FactoryProjectToolId> {
  const automationsEnabled = useAutomationsEnabled();
  const info = useServerInfo();
  const offered = automationsEnabled && info !== "loading" && info.scheduled_task_projects === true;
  return offered ? NO_UNAVAILABLE_TOOLS : AUTOMATIONS_UNAVAILABLE;
}

/**
 * The tasks filed under *projectId* across the given lists, in order, each once: a task that
 * appears in more than one list keeps its first place.
 */
export function automationsFiledUnder(
  projectId: string,
  lists: readonly (readonly ScheduledTask[])[],
): ScheduledTask[] {
  const seen = new Set<string>();
  return lists.flat().filter((task) => {
    if (task.projectId !== projectId || seen.has(task.id)) return false;
    seen.add(task.id);
    return true;
  });
}

/**
 * The automations filed under *projectId* that the caller owns or that are shared with them. Reads
 * every page of the shared list, but not past a failure, which waits for Retry.
 */
function useFiledAutomations(projectId: string) {
  const info = useServerInfo();
  const sharedAvailable = info !== "loading" && info.scheduled_task_shared_with_me === true;
  const own = useScheduledTasks();
  const shared = useSharedScheduledTasks(sharedAvailable);
  const { hasNextPage, isFetching, isError, fetchNextPage } = shared;
  // The page count re-runs this when a page lands between two renders.
  const loadedPages = shared.data?.pages.length ?? 0;
  useEffect(() => {
    if (sharedAvailable && hasNextPage && !isFetching && !isError) void fetchNextPage();
  }, [sharedAvailable, hasNextPage, isFetching, isError, loadedPages, fetchNextPage]);
  const tasks = useMemo(
    () =>
      automationsFiledUnder(projectId, [
        own.data ?? [],
        shared.data?.pages.flatMap((page) => page.tasks) ?? [],
      ]),
    [projectId, own.data, shared.data],
  );
  return {
    tasks,
    loading: own.isPending || (sharedAvailable && (shared.isPending || (hasNextPage && !isError))),
    failed: own.isError || (sharedAvailable && isError),
    retry: () => {
      void own.refetch();
      if (sharedAvailable) void shared.refetch();
    },
  };
}

/** The project's automations, filed under it by their owners, with the controls the caller has. */
export function FactoryProjectAutomations({
  projectId,
  focusOnOpen,
  onClose,
}: {
  projectId: string;
  /** Whether the person just opened the panel, so its heading takes focus. */
  focusOnOpen: boolean;
  onClose: () => void;
}) {
  const { tasks, loading, failed, retry } = useFiledAutomations(projectId);
  const heading = useRef<HTMLHeadingElement>(null);
  const focusHeading = useRef(focusOnOpen);
  useEffect(() => {
    if (focusHeading.current) heading.current?.focus();
  }, []);
  return (
    <div className="flex min-h-0 min-w-0 flex-1 flex-col">
      <header className="flex shrink-0 items-center gap-2 border-b px-4 py-3">
        <h2 ref={heading} tabIndex={-1} className="mr-auto text-base font-medium outline-none">
          Automations
        </h2>
        <Button size="icon-sm" variant="ghost" aria-label="Close automations" onClick={onClose}>
          <XIcon className="size-4" />
        </Button>
      </header>
      <div className="flex min-h-0 flex-1 flex-col gap-3 overflow-auto p-4">
        {loading ? (
          <Spinner className="size-5 text-muted-foreground" aria-label="Loading automations" />
        ) : (
          <>
            {failed && (
              <div role="alert" className="flex flex-col items-start gap-2 text-sm">
                <span className="text-muted-foreground">
                  Couldn’t load all of this project’s automations.
                </span>
                <Button variant="outline" size="sm" onClick={retry}>
                  Try again
                </Button>
              </div>
            )}
            {tasks.length > 0 ? (
              <ul aria-label="Project automations" className="flex flex-col gap-2">
                {tasks.map((task) => (
                  <AutomationRow key={task.id} task={task} />
                ))}
              </ul>
            ) : (
              !failed && (
                <p className="text-sm text-muted-foreground">
                  No automations are filed in this project yet.
                </p>
              )
            )}
          </>
        )}
      </div>
    </div>
  );
}

function AutomationRow({ task }: { task: ScheduledTask }) {
  const info = useServerInfo();
  const now = useNow();
  const update = useUpdateScheduledTask();
  const runNow = useRunScheduledTaskNow();
  const readOnly = isSharedWithViewer(task);
  const paused = task.state === "paused";
  const failed = task.lastRunStatus === "failed";
  // As on the Automations page, a trigger runs when new items match, not on a schedule.
  const triggerMode = task.sessionMode === "continue" && isTriggerPrompt(task.prompt);
  const schedule = triggerMode
    ? "Runs when new items match"
    : describeSchedule(task.rrule, task.timezone);
  const nextRun = triggerMode ? null : formatNextRunAt(task.nextRunAt, now);
  const lastRunLabel =
    task.lastRunStatus === null ? "Never run" : LAST_RUN_LABELS[task.lastRunStatus];
  const lastRunAt = formatRunTimestamp(task.lastRunAt, now);
  const busy = update.isPending || runNow.isPending;

  function togglePaused() {
    update.mutate(
      { id: task.id, input: { state: paused ? "active" : "paused" } },
      { onError: () => showToast("Couldn't update the automation") },
    );
  }

  function startRun() {
    runNow.mutate(task.id, {
      onSuccess: () =>
        showToast(
          "Run triggered, it will start shortly. Open automation details to check run history.",
        ),
      onError: (error) =>
        showToast(
          error instanceof ScheduledTaskApiError && error.status === 409
            ? "This run is already in progress"
            : "Couldn't start the run",
        ),
    });
  }

  return (
    <li
      className="flex flex-col gap-2 rounded-md border p-3 text-sm"
      data-testid="factory-automation-row"
      data-state={task.state}
    >
      <div className="flex min-w-0 flex-col gap-0.5">
        <Link to={automationPagePath(info, task)} className="truncate font-medium hover:underline">
          {task.name}
        </Link>
        <p className="text-xs text-muted-foreground">
          {schedule}
          {nextRun && ` · Next run ${nextRun}`}
        </p>
        <p className="text-xs text-muted-foreground">
          <span>{paused ? "Paused" : "Active"}</span>
          {" · "}
          <span className={cn(failed && "text-status-red")}>
            {lastRunLabel}
            {lastRunAt && ` · ${lastRunAt}`}
          </span>
        </p>
        {readOnly && (
          <p className="text-xs text-muted-foreground">Shared by {automationOwnerName(task)}</p>
        )}
      </div>
      {!readOnly && (
        <div className="flex flex-wrap justify-end gap-1">
          <Button variant="ghost" size="sm" disabled={busy} onClick={togglePaused}>
            {paused ? <PlayIcon /> : <PauseIcon />}
            {paused ? "Resume" : "Pause"}
          </Button>
          {!triggerMode && (
            <Button variant="ghost" size="sm" disabled={busy} onClick={startRun}>
              <ZapIcon />
              Run now
            </Button>
          )}
        </div>
      )}
    </li>
  );
}
