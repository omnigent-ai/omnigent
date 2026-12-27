import { isSharedWithViewer } from "@/components/scheduled/ownerOnlyActions";
import {
  RUN_IN_PROGRESS,
  type AutomationDetailFacts,
} from "@/components/scheduled/automationDetailActions";
import { isTriggerPrompt, triggerServiceName } from "@/components/scheduled/triggerTemplates";
import { createContext, useContext, useMemo, type ReactNode } from "react";
import { showActionFailed } from "@/lib/actionFailedToast";
import { showToast } from "@/components/ui/toast";
import { isSupersededWrite } from "@/lib/supersededWrite";
import {
  ScheduledTaskApiError,
  type ScheduledTask,
  type VerifiedScheduledTaskManagedBy,
} from "@/lib/scheduledTasksApi";

export const MANAGED_CONNECTION_MESSAGE =
  "This automation is managed by a connection. Use Connections to manage it.";

const ASK_PROJECT_OWNER = "Ask the project owner to manage it.";

export function factoryWatcherMessage(
  provider: VerifiedScheduledTaskManagedBy["provider"],
  readOnly = false,
): string {
  const subject =
    provider === "slack" ? "Slack link" : `${triggerServiceName(provider)} connection`;
  return (
    `This automation is run by the project's ${subject}. ` +
    (readOnly
      ? ASK_PROJECT_OWNER
      : `Use Connections to pause, resume, repair or ${provider === "slack" ? "unlink" : "disconnect"} it.`)
  );
}

const ordinary = {
  restricted: false,
  canRun: true,
  message: "",
  runBlockedReason: undefined as string | undefined,
};
const WatcherContext = createContext(factoryWatcherValue());

export function useFactoryWatcher() {
  return useContext(WatcherContext);
}

export function factoryWatcherValue(task?: ScheduledTask | null) {
  const managedBy = task?.managedBy;
  const readOnly = task?.viewerRole !== "owner";
  let value = ordinary;
  if (managedBy?.kind === "unverified") {
    value = {
      restricted: true,
      canRun: false,
      message: readOnly
        ? `This automation is managed by a connection. ${ASK_PROJECT_OWNER}`
        : MANAGED_CONNECTION_MESSAGE,
      runBlockedReason: undefined,
    };
  } else if (managedBy) {
    const message = factoryWatcherMessage(managedBy.provider, readOnly);
    value = {
      restricted: true,
      canRun: managedBy.run_blocked_reason === null && !readOnly,
      message,
      runBlockedReason: readOnly ? message : (managedBy.run_blocked_reason ?? undefined),
    };
  }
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

export function automationTaskFacts(
  task: ScheduledTask,
  options: Pick<AutomationDetailFacts, "busy" | "canShare" | "shareDisabledReason">,
): AutomationDetailFacts {
  return {
    readOnly: isSharedWithViewer(task),
    watcherLock: factoryWatcherValue(task).lock,
    triggerMode: task.sessionMode === "continue" && isTriggerPrompt(task.prompt),
    runStarting: false,
    paused: task.state === "paused",
    ...options,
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

/** Show a managed run refusal without adding connection or task reads. */
export function runNowErrorMessage(task: ScheduledTask, error: unknown): string {
  if (!(error instanceof ScheduledTaskApiError) || error.status !== 409)
    return "Couldn't start the run";
  return task.managedBy != null ? error.message : RUN_IN_PROGRESS;
}
