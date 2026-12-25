import { triggerServiceName } from "@/components/scheduled/triggerTemplates";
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

export const FACTORY_WATCHER_UNVERIFIED_MESSAGE =
  "Factory can't confirm which connection manages this automation, so it can't be changed here. The project owner can check the project's Factory Connections.";

export function factoryWatcherMessage(
  provider: VerifiedScheduledTaskManagedBy["provider"],
  readOnly = false,
): string {
  const subject =
    provider === "slack" ? "Slack link" : `${triggerServiceName(provider)} connection`;
  return (
    `This automation is run by the project's ${subject}. ` +
    (readOnly
      ? "Ask the project owner to manage it."
      : `Use Connections to pause, resume, repair or ${provider === "slack" ? "unlink" : "disconnect"} it.`)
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
  message: "",
  runBlockedReason: undefined as string | undefined,
  managedBy: null as ScheduledTaskManagedBy | null,
};
const WatcherContext = createContext(factoryWatcherValue());

export function useFactoryWatcher() {
  return useContext(WatcherContext);
}

export function factoryWatcherValue(task?: ScheduledTask | null) {
  const managedBy = task?.managedBy;
  const value =
    managedBy?.kind === "unverified"
      ? {
          restricted: true,
          canRun: false,
          message: FACTORY_WATCHER_UNVERIFIED_MESSAGE,
          runBlockedReason: undefined,
          managedBy,
        }
      : managedBy && task
        ? {
            restricted: true,
            canRun: canRunManagedFactoryWatcher(task),
            message: factoryWatcherMessage(managedBy.provider, task.viewerRole !== "owner"),
            runBlockedReason: managedBy.run_blocked_reason ?? undefined,
            managedBy,
          }
        : ordinary;
  return {
    ...value,
    lock: value.restricted
      ? {
          message: value.message,
          runBlockedReason: value.canRun ? null : (value.runBlockedReason ?? value.message),
        }
      : null,
  };
}

export function FactoryWatcherProvider({
  task,
  children,
}: {
  task?: ScheduledTask | null;
  children: ReactNode;
}) {
  const value = useMemo(() => factoryWatcherValue(task), [task]);
  return <WatcherContext.Provider value={value}>{children}</WatcherContext.Provider>;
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
