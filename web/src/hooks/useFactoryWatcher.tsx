import { createContext, useContext, useMemo, type ReactNode } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { showActionFailed } from "@/lib/actionFailedToast";
import { showToast } from "@/components/ui/toast";
import { isSupersededWrite } from "@/lib/supersededWrite";
import {
  factoryWatcherTarget,
  ScheduledTaskApiError,
  type ScheduledTask,
  type ScheduledTaskManagedBy,
  type VerifiedScheduledTaskManagedBy,
} from "@/lib/scheduledTasksApi";
import { factoryKeys, listSlackLinks, type SlackLink } from "@/lib/factoryApi";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled } from "@/lib/capabilities";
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
  const reason = task.managedBy?.run_blocked_reason;
  if (reason !== undefined) return reason === null && task.viewerRole === "owner";
  return (
    task.managedBy?.watcher === "current" && task.state === "active" && task.viewerRole === "owner"
  );
}

const ordinary = {
  restricted: false,
  canRun: true,
  message: FACTORY_WATCHER_SETTINGS_MESSAGE,
  runBlockedReason: undefined as string | undefined,
  managedBy: null as ScheduledTaskManagedBy | null,
};
const unavailable = { ...ordinary, restricted: true, canRun: false };
const WatcherContext = createContext(ordinary);

export function useFactoryWatcher() {
  return useContext(WatcherContext);
}

/**
 * Only marked Factory tasks need a binding read; unavailable ownership fails closed,
 * including while the project is opted out and its links can't be read.
 */
export function FactoryWatcherProvider({
  task,
  enabled = true,
  children,
}: {
  task?: ScheduledTask | null;
  enabled?: boolean;
  children: ReactNode;
}) {
  const info = useServerInfo();
  const factoryOff = info !== "loading" && !isFeatureEnabled(info, "factory");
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
          canRun: enabled && info !== "loading" && canRunManagedFactoryWatcher(task),
          message: factoryWatcherMessage(managedBy.provider, task.viewerRole !== "owner"),
          runBlockedReason:
            typeof managedBy.run_blocked_reason === "string"
              ? managedBy.run_blocked_reason
              : undefined,
          managedBy,
        }
      : ordinary;
  }, [task, enabled, info]);
  const unresolvedValue = useMemo(
    () =>
      task?.viewerRole === "viewer"
        ? { ...unavailable, message: factoryWatcherMessage("slack", true) }
        : unavailable,
    [task?.viewerRole],
  );
  if (task?.managedBy === null)
    return <WatcherContext.Provider value={ordinary}>{children}</WatcherContext.Provider>;
  if (task?.managedBy) {
    return <WatcherContext.Provider value={managedValue}>{children}</WatcherContext.Provider>;
  }
  const target = factoryWatcherTarget(task?.prompt);
  if (factoryOff || !target)
    return <WatcherContext.Provider value={ordinary}>{children}</WatcherContext.Provider>;
  if (!enabled || info === "loading" || task?.viewerRole === "viewer")
    return <WatcherContext.Provider value={unresolvedValue}>{children}</WatcherContext.Provider>;
  return (
    <BindingWatcher taskId={task!.id} target={target}>
      {children}
    </BindingWatcher>
  );
}

async function watcherLinks(projectId: string, after: string | null = null): Promise<SlackLink[]> {
  const page = await listSlackLinks(projectId, after);
  return page.next_cursor
    ? page.data.concat(await watcherLinks(projectId, page.next_cursor))
    : page.data;
}

/** Refresh ownership before a list action so stale markers do not replace ordinary actions. */
export async function isRestrictedFactoryWatcher(task: ScheduledTask): Promise<boolean> {
  if (task.managedBy !== undefined) return task.managedBy !== null;
  // Older servers omit managed_by, so fall back to the binding's manager ids.
  const target = factoryWatcherTarget(task.prompt);
  if (!target) return false;
  const binding = (await watcherLinks(target.projectId)).find(
    (link) => link.id === target.bindingId,
  );
  return binding?.manager_task_id === task.id || binding?.retiring_manager_task_id === task.id;
}

function BindingWatcher({
  taskId,
  target,
  children,
}: {
  taskId: string;
  target: { projectId: string; bindingId: string };
  children: ReactNode;
}) {
  const lookup = useQuery({
    queryKey: [...factoryKeys.slackLinks(target.projectId), "watchers"],
    retry: false,
    queryFn: () => watcherLinks(target.projectId),
  });
  const binding = lookup.data?.find((link) => link.id === target.bindingId);
  const current = binding?.manager_task_id === taskId;
  const retiring = binding?.retiring_manager_task_id === taskId;
  const unresolved = lookup.isPending || lookup.isFetching || lookup.isError;
  const value = useMemo(
    () => ({
      ...ordinary,
      restricted: unresolved || current || retiring,
      canRun:
        !unresolved &&
        !retiring &&
        current &&
        (binding?.desired_state ?? "active") === "active" &&
        binding?.manager_operation_pending !== true,
    }),
    [unresolved, current, retiring, binding],
  );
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
    const target = task.managedBy === undefined ? factoryWatcherTarget(task.prompt) : null;
    const binding = target
      ? queryClient
          .getQueryData<SlackLink[]>([...factoryKeys.slackLinks(target.projectId), "watchers"])
          ?.find((link) => link.id === target.bindingId)
      : undefined;
    const managed =
      restricted ||
      task.managedBy != null ||
      binding?.manager_task_id === task.id ||
      binding?.retiring_manager_task_id === task.id;
    if (!managed) return "This run is already in progress";
    void queryClient.invalidateQueries({ queryKey: SCHEDULED_TASKS_KEY });
    void queryClient.invalidateQueries({ queryKey: scheduledTaskKey(task.id) });
    void queryClient.invalidateQueries({ queryKey: scheduledTaskRunsKey(task.id) });
    return error.message;
  };
}
