import { createContext, useContext, useMemo, type ReactNode } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { showActionFailed } from "@/lib/actionFailedToast";
import { showToast } from "@/components/ui/toast";
import { isSupersededWrite } from "@/lib/supersededWrite";
import {
  ScheduledTaskApiError,
  type ScheduledTask,
  type ScheduledTaskManagedBy,
  type VerifiedScheduledTaskManagedBy,
} from "@/lib/scheduledTasksApi";
import {
  SCHEDULED_TASKS_KEY,
  scheduledTaskKey,
  scheduledTaskRunsKey,
} from "@/hooks/useScheduledTasks";

export const FACTORY_WATCHER_SETTINGS_MESSAGE =
  "This automation is managed by the project's Slack link. Go to the project's Connections → Manage channel links to Pause, Resume, Repair or Unlink it. Unlink removes the watcher.";

export const FACTORY_WATCHER_UNVERIFIED_MESSAGE =
  "Factory can't confirm which connection manages this automation, so it can't be changed here. The project owner can check the project's Factory Connections.";

export function factoryWatcherMessage(
  provider: VerifiedScheduledTaskManagedBy["provider"],
  readOnly = false,
): string {
  const names = {
    slack: "Slack",
    jira: "Jira",
    linear: "Linear",
    github: "GitHub",
    pagerduty: "PagerDuty",
  };
  if (readOnly)
    return (
      `This automation is managed by the project's ${names[provider]} connection ` +
      "in Factory Connections. Ask the project owner to manage it."
    );
  return (
    `This automation is managed by the project's ${names[provider]} connection ` +
    "in Factory Connections. Go there to pause, resume, repair or disconnect it." +
    (provider === "slack" ? " Disconnecting unlinks the channel and removes the watcher." : "")
  );
}

/** Authoritative ownership needs no binding read, including during a repair. */
export function canRunManagedFactoryWatcher(task: ScheduledTask): boolean {
  if (task.managedBy?.kind === "unverified") return false;
  return (
    task.managedBy != null &&
    task.managedBy.run_blocked_reason === null &&
    task.viewerRole === "owner"
  );
}

const ordinary = {
  restricted: false,
  canRun: true,
  message: FACTORY_WATCHER_SETTINGS_MESSAGE,
  runBlockedReason: undefined as string | undefined,
  managedBy: null as ScheduledTaskManagedBy | null,
};
const WatcherContext = createContext(ordinary);

export function useFactoryWatcher() {
  return useContext(WatcherContext);
}

export function FactoryWatcherProvider({
  task,
  children,
}: {
  task?: ScheduledTask | null;
  children: ReactNode;
}) {
  const managedValue = useMemo(() => {
    const managedBy = task?.managedBy;
    if (managedBy?.kind === "unverified") {
      return {
        restricted: true,
        canRun: false,
        message: FACTORY_WATCHER_UNVERIFIED_MESSAGE,
        runBlockedReason: undefined,
        managedBy,
      };
    }
    return managedBy && task
      ? {
          restricted: true,
          canRun: canRunManagedFactoryWatcher(task),
          message: factoryWatcherMessage(managedBy.provider, task.viewerRole !== "owner"),
          runBlockedReason:
            typeof managedBy.run_blocked_reason === "string"
              ? managedBy.run_blocked_reason
              : undefined,
          managedBy,
        }
      : ordinary;
  }, [task]);
  return <WatcherContext.Provider value={managedValue}>{children}</WatcherContext.Provider>;
}

/** Show the server's refusal even when connection ownership metadata is missing. */
export function showScheduledTaskActionFailed(action: string, error: unknown): void {
  if (isSupersededWrite(error)) return;
  if (error instanceof ScheduledTaskApiError && error.status === 409 && error.code !== null) {
    showToast(error.message, { id: `action-failed:${error.message}` });
    return;
  }
  showActionFailed(action, error);
}

/** Conflicts carry the managing connection's reason, and refresh existing observers once. */
export function useRunNowErrorMessage() {
  const queryClient = useQueryClient();
  return (task: ScheduledTask, error: unknown, restricted = false): string => {
    if (!(error instanceof ScheduledTaskApiError) || error.status !== 409)
      return "Couldn't start the run";
    const managed = restricted || task.managedBy != null;
    if (!managed) return "This run is already in progress";
    void queryClient.invalidateQueries({ queryKey: SCHEDULED_TASKS_KEY });
    void queryClient.invalidateQueries({ queryKey: scheduledTaskKey(task.id) });
    void queryClient.invalidateQueries({ queryKey: scheduledTaskRunsKey(task.id) });
    return error.message;
  };
}
