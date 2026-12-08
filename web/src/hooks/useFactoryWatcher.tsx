import { createContext, useContext, useMemo, type ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import { factoryWatcherTarget, type ScheduledTask } from "@/lib/scheduledTasksApi";
import {
  factoryKeys,
  getFactoryOptInSettings,
  listSlackLinks,
  type SlackLink,
} from "@/lib/factoryApi";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled } from "@/lib/capabilities";

export const FACTORY_WATCHER_SETTINGS_MESSAGE =
  "This automation is run by the project's Slack link. Use Project Settings to pause, resume, repair or unlink it.";

const ordinary = { restricted: false, canRun: true };
const unavailable = { restricted: true, canRun: false };
const WatcherContext = createContext(ordinary);

export function useFactoryWatcher() {
  return useContext(WatcherContext);
}

/** Only marked Factory tasks need a binding read; unavailable ownership fails closed. */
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
    <ProjectWatcher taskId={task!.id} target={target}>
      {children}
    </ProjectWatcher>
  );
}

function ProjectWatcher({
  taskId,
  target,
  children,
}: {
  taskId: string;
  target: { projectId: string; bindingId: string };
  children: ReactNode;
}) {
  const settings = useQuery({
    queryKey: factoryKeys.optIn(target.projectId),
    queryFn: () => getFactoryOptInSettings(target.projectId),
    retry: false,
    staleTime: 30_000,
  });
  if (settings.isPending || settings.isFetching || settings.isError || !settings.data)
    return <WatcherContext.Provider value={unavailable}>{children}</WatcherContext.Provider>;
  if (settings.data.enabled === false)
    return <WatcherContext.Provider value={ordinary}>{children}</WatcherContext.Provider>;
  return (
    <BindingWatcher taskId={taskId} target={target}>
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
  const generated =
    binding?.manager_task_id === taskId && binding.created_manager_task_id === taskId;
  const unresolved = lookup.isPending || lookup.isFetching || lookup.isError || !binding;
  const value = useMemo(
    () => ({
      restricted: unresolved || generated,
      canRun:
        !unresolved &&
        binding?.manager_task_id === taskId &&
        (binding.desired_state ?? "active") === "active" &&
        binding.manager_operation_pending !== true,
    }),
    [unresolved, generated, binding, taskId],
  );
  return <WatcherContext.Provider value={value}>{children}</WatcherContext.Provider>;
}
