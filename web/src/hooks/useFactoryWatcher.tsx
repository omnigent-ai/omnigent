import { createContext, useContext, useMemo, type ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import { factoryWatcherTarget, type ScheduledTask } from "@/lib/scheduledTasksApi";
import { factoryKeys, listSlackLinks, type SlackLink } from "@/lib/factoryApi";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled } from "@/lib/capabilities";

export const FACTORY_WATCHER_SETTINGS_MESSAGE =
  "This automation is managed by the project's Slack link. Go to the project's Connections → Manage channel links to Pause, Resume, Repair or Unlink it. Unlink removes the watcher.";

const ordinary = { restricted: false, canRun: true };
const unavailable = { restricted: true, canRun: false };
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
  const target = factoryWatcherTarget(task?.prompt);
  if (!target || (info !== "loading" && !isFeatureEnabled(info, "factory")))
    return <WatcherContext.Provider value={ordinary}>{children}</WatcherContext.Provider>;
  if (!enabled || info === "loading" || task?.viewerRole === "viewer")
    return <WatcherContext.Provider value={unavailable}>{children}</WatcherContext.Provider>;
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
