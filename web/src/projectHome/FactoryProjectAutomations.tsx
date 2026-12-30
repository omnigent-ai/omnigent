// A Factory project's automations beside its board: the recurring work filed under the project
// that the caller owns or that's shared with them. Each row is the Automations page's row: the
// card opens the automation, and an owner's ⋯ menu runs, pauses or edits it.

import { lazy, Suspense, useEffect, useMemo, useRef, useState } from "react";
import { XIcon } from "lucide-react";
import { ScheduledTaskRow } from "@/components/scheduled/ScheduledTaskRow";
import { isSharedWithViewer } from "@/components/scheduled/ownerOnlyActions";
import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import { showToast } from "@/components/ui/toast";
import { useAutomationsEnabled } from "@/hooks/useConversations";
import { runNowErrorMessage, showScheduledTaskActionFailed } from "@/hooks/useFactoryWatcher";
import { useNow } from "@/hooks/useNow";
import {
  useRunScheduledTaskNow,
  useScheduledTasks,
  useSharedScheduledTasks,
  useUpdateScheduledTask,
} from "@/hooks/useScheduledTasks";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { automationPagePath } from "@/lib/automationFromSession";
import { sharedAutomationsListed } from "@/lib/permissionsApi";
import { useNavigate } from "@/lib/routing";
import type { ScheduledTask } from "@/lib/scheduledTasksApi";
import { NO_UNAVAILABLE_TOOLS, type FactoryProjectToolId } from "./FactoryProjectToolsRail";

const CreateScheduledTaskDialog = lazy(() =>
  import("@/components/scheduled/CreateScheduledTaskDialog").then((module) => ({
    default: module.CreateScheduledTaskDialog,
  })),
);

const AUTOMATIONS_UNAVAILABLE: ReadonlySet<FactoryProjectToolId> = new Set<FactoryProjectToolId>([
  "automations",
]);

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
 * one bounded page of the project's list at a time.
 */
function useFiledAutomations(projectId: string) {
  const sharedAvailable = sharedAutomationsListed(useServerInfo());
  const own = useScheduledTasks();
  const shared = useSharedScheduledTasks(sharedAvailable, projectId);
  const { hasNextPage, isFetching, isError, fetchNextPage } = shared;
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
    loading: own.isPending || (sharedAvailable && shared.isPending),
    hasMore: sharedAvailable && hasNextPage,
    loadingMore: isFetching,
    loadMore: () => void fetchNextPage(),
    failed: own.isError || (sharedAvailable && isError),
    retry: () => {
      void own.refetch();
      if (sharedAvailable) {
        if (shared.isFetchNextPageError) void shared.fetchNextPage();
        else void shared.refetch();
      }
    },
  };
}

/** The project's automations, filed under it by their owners, with the controls the caller has. */
export function FactoryProjectAutomations({
  projectId,
  projectName,
  owner,
  focusOnOpen,
  onClose,
}: {
  projectId: string;
  projectName: string;
  /** Whether the caller owns the project, who alone sets up automations for it here. */
  owner: boolean;
  /** Whether the person just opened the panel, so its heading takes focus. */
  focusOnOpen: boolean;
  onClose: () => void;
}) {
  const { tasks, loading, failed, retry, hasMore, loadingMore, loadMore } =
    useFiledAutomations(projectId);
  const heading = useRef<HTMLHeadingElement>(null);
  const focusHeading = useRef(focusOnOpen);
  const [creating, setCreating] = useState(false);
  useEffect(() => {
    if (focusHeading.current) heading.current?.focus();
  }, []);
  return (
    <div className="flex min-h-0 min-w-0 flex-1 flex-col">
      <header className="flex min-h-16 shrink-0 items-center gap-2 border-b px-4 py-3">
        <h2 ref={heading} tabIndex={-1} className="mr-auto text-base font-medium outline-none">
          Automations
        </h2>
        {owner && (
          <Button variant="outline" size="sm" onClick={() => setCreating(true)}>
            New automation
          </Button>
        )}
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
              !failed &&
              !hasMore && (
                <div className="flex flex-col items-start gap-3 text-sm">
                  <p className="text-muted-foreground">
                    No automations are filed in this project yet.
                  </p>
                </div>
              )
            )}
            {hasMore && !failed && (
              <Button variant="outline" size="sm" disabled={loadingMore} onClick={loadMore}>
                Load more automations
              </Button>
            )}
          </>
        )}
        {creating && (
          <Suspense fallback={<Spinner aria-label="Loading automation setup" />}>
            <CreateScheduledTaskDialog
              open
              initialProject={{ id: projectId, name: projectName }}
              onOpenChange={(next) => {
                if (!next) setCreating(false);
              }}
              onCloseAutoFocus={(event) => {
                event.preventDefault();
                heading.current?.focus();
              }}
            />
          </Suspense>
        )}
      </div>
    </div>
  );
}

/**
 * One automation, drawn by the Automations page's row. Shared rows have no actions; an owner's
 * ⋯ menu runs, pauses or edits it, and Edit opens its page, where it can also be deleted.
 */
function AutomationRow({ task }: { task: ScheduledTask }) {
  const info = useServerInfo();
  const navigate = useNavigate();
  const now = useNow();
  const update = useUpdateScheduledTask();
  const runNow = useRunScheduledTaskNow();
  const openAutomation = () => navigate(automationPagePath(info, task));
  return (
    <li data-testid="factory-automation-row">
      <ScheduledTaskRow
        task={task}
        now={now}
        busy={update.isPending || runNow.isPending}
        hideActions={isSharedWithViewer(task)}
        onEdit={openAutomation}
        onPauseToggle={(target) =>
          update.mutate(
            { id: target.id, input: { state: target.state === "paused" ? "active" : "paused" } },
            {
              onError: (error) =>
                showScheduledTaskActionFailed(
                  target.state === "paused" ? "resume the automation" : "pause the automation",
                  error,
                ),
            },
          )
        }
        onRunNow={(target) =>
          runNow.mutate(target.id, {
            onSuccess: () =>
              showToast(
                "Run triggered, it will start shortly. Open automation details to check run history.",
              ),
            onError: (error) => showToast(runNowErrorMessage(target, error)),
          })
        }
      />
    </li>
  );
}
