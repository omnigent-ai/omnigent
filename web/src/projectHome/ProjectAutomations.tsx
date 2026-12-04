import {
  PROJECT_PANEL_LIST,
  PROJECT_PANEL_ROW,
  ProjectPanelMessage,
  ProjectPanelError,
  useProjectPanelCount,
} from "./ProjectPanelLayout";
import { ProjectSidebarContent } from "./ProjectSidebarContent";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { CalendarClockIcon, FileTextIcon, PauseIcon, PlayIcon, ZapIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Spinner } from "@/components/ui/spinner";
import { showToast } from "@/components/ui/toast";
import { useAutomationsEnabled } from "@/hooks/useConversations";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { formatSessionCostUsd } from "@/lib/formatCost";
import { openProjectFile } from "@/lib/projectTicketsApi";
import { Link } from "@/lib/routing";
import {
  listProjectAutomations,
  runScheduledTaskNow,
  updateScheduledTask,
  type ProjectAutomation,
} from "@/lib/scheduledTasksApi";
import { describeRunFailure, describeSchedule, formatNextRunAt } from "@/lib/scheduleText";

export const projectAutomationsQueryKey = (projectId: string) => ["project-automations", projectId];

/** Whether a row needs someone's attention: failing or overdue while switched on. */
export function needsAttention(automation: ProjectAutomation): boolean {
  return automation.state === "active" && (automation.overdue || automation.failureStreak > 0);
}

/** One line on how an automation is doing, plain enough for anyone in the project. */
export function automationHealth(automation: ProjectAutomation): string {
  if (automation.state === "paused") return "Paused";
  if (automation.state === "completed") return "Finished";
  const failing =
    automation.failureStreak > 0
      ? `${automation.failureStreak === 1 ? "Last run failed" : `Failed ${automation.failureStreak} runs in a row`}: ${
          describeRunFailure(automation.lastRunErrorCode, "failed").reason
        }`
      : null;
  if (automation.overdue)
    return failing ? `Overdue. ${failing}` : "Overdue: no successful run in a while";
  if (failing) return failing;
  if (automation.lastRunStatus === "succeeded") return "Last run succeeded";
  if (automation.lastRunStatus === "running") return "Running now";
  return automation.lastRunAt ? "Last run finished" : "Hasn't run yet";
}

/** The project's recurring work: who runs it, when, how it's doing and what it costs. */
export function ProjectAutomations({
  projectId,
  inline = false,
}: {
  projectId: string | null;
  inline?: boolean;
}) {
  const automationsEnabled = useAutomationsEnabled();
  const info = useServerInfo();
  if (
    projectId === null ||
    !automationsEnabled ||
    info === "loading" ||
    !info.scheduled_task_projects
  ) {
    return inline ? (
      <ProjectPanelMessage>Automations are unavailable for this project.</ProjectPanelMessage>
    ) : null;
  }
  return <ProjectAutomationsControl projectId={projectId} inline={inline} />;
}

function ProjectAutomationsControl({ projectId, inline }: { projectId: string; inline: boolean }) {
  const isMobile = useIsMobileViewport();
  const [open, setOpen] = useState(false);
  const automations = useQuery({
    queryKey: projectAutomationsQueryKey(projectId),
    queryFn: () => listProjectAutomations(projectId),
    staleTime: 60_000,
  });
  useProjectPanelCount(inline ? automations.data?.length : undefined);
  const attention = automations.data?.filter(needsAttention).length ?? 0;
  const label =
    attention > 0
      ? `Automations: ${attention} need${attention === 1 ? "s" : ""} attention`
      : "Automations";
  const Content = inline ? ProjectSidebarContent : PopoverContent;
  return (
    <Popover open={open} onOpenChange={setOpen}>
      {!inline && (
        <PopoverTrigger asChild>
          <Button
            variant="ghost"
            size={isMobile ? "icon" : "sm"}
            aria-label={label}
            title={label}
            data-testid="project-automations-trigger"
            className="relative"
          >
            <CalendarClockIcon />
            {!isMobile && <span className="@max-[76rem]/topbar:hidden">Automations</span>}
            {attention > 0 && (
              <span
                aria-hidden
                className="absolute top-1 right-1 size-2 rounded-full bg-destructive"
              />
            )}
          </Button>
        </PopoverTrigger>
      )}
      <Content
        align="end"
        collisionPadding={12}
        className={
          inline
            ? "flex min-h-0 flex-col"
            : "menu-surface w-[min(30rem,calc(100vw-24px))] gap-0 bg-card-solid! p-0"
        }
        data-testid="project-automations"
      >
        {!inline && (
          <div className="border-b border-border/60 px-4 py-3">
            <div className="flex items-baseline gap-2">
              <span className="text-sm font-semibold">Automations</span>
              {automations.data && automations.data.length > 0 && (
                <span className="text-xs text-muted-foreground tabular-nums">
                  {automations.data.length}
                </span>
              )}
            </div>
            <p className="mt-1 text-xs text-muted-foreground">
              Recurring work this project runs, such as a daily report.
            </p>
          </div>
        )}
        {automations.error && automations.data && (
          <ProjectPanelError
            error={automations.error}
            hasData
            onRetry={() => void automations.refetch()}
          />
        )}
        {automations.isLoading ? (
          <div className="flex justify-center p-4">
            <Spinner />
          </div>
        ) : automations.error && !automations.data ? (
          <ProjectPanelError error={automations.error} onRetry={() => void automations.refetch()} />
        ) : automations.data?.length ? (
          <ul
            className={
              inline
                ? PROJECT_PANEL_LIST
                : "max-h-[min(30rem,70vh)] divide-y divide-border/60 overflow-y-auto"
            }
          >
            {automations.data.map((automation) => (
              <ProjectAutomationRow
                key={automation.id}
                projectId={projectId}
                automation={automation}
              />
            ))}
          </ul>
        ) : (
          <ProjectPanelMessage>
            No automations yet. Recurring work set up for this project shows up here with how
            it&apos;s doing.
          </ProjectPanelMessage>
        )}
      </Content>
    </Popover>
  );
}

function ProjectAutomationRow({
  projectId,
  automation,
}: {
  projectId: string;
  automation: ProjectAutomation;
}) {
  const queryClient = useQueryClient();
  const refresh = () =>
    queryClient.invalidateQueries({ queryKey: projectAutomationsQueryKey(projectId) });
  const onError = (error: unknown) =>
    showToast(error instanceof Error ? error.message : "Couldn't update the automation");
  const toggle = useMutation({
    mutationFn: () =>
      updateScheduledTask(automation.id, {
        state: automation.state === "active" ? "paused" : "active",
      }),
    onSuccess: refresh,
    onError,
  });
  const runNow = useMutation({
    mutationFn: () => runScheduledTaskNow(automation.id),
    onSuccess: () => {
      showToast(`Started ${automation.name}`);
      void refresh();
    },
    onError,
  });
  const health = automationHealth(automation);
  const next = automation.state === "active" ? formatNextRunAt(automation.nextRunAt) : null;
  const attention = needsAttention(automation);
  const busy = toggle.isPending || runNow.isPending;
  return (
    <li className={`${PROJECT_PANEL_ROW} flex-col gap-1.5`} data-testid="project-automation-row">
      <div className="flex items-start gap-3">
        <CalendarClockIcon aria-hidden className="mt-0.5 size-4 shrink-0 text-muted-foreground" />
        <div className="min-w-0 flex-1">
          {automation.canManage ? (
            <Link
              to={`/tasks/${encodeURIComponent(automation.id)}`}
              className="block truncate text-sm font-medium text-foreground hover:underline"
            >
              {automation.name}
            </Link>
          ) : (
            <span className="block truncate text-sm font-medium">{automation.name}</span>
          )}
          <span className="block text-xs text-muted-foreground wrap-anywhere">
            {[automation.role, describeSchedule(automation.rrule, automation.timezone), next]
              .filter(Boolean)
              .join(" · ")}
          </span>
        </div>
        <span
          className="shrink-0 text-xs text-muted-foreground tabular-nums"
          title="Spend in the last 7 days"
        >
          {formatSessionCostUsd(automation.spend7dUsd)} / 7d
        </span>
      </div>
      <p
        className={attention ? "text-xs text-destructive" : "text-xs text-muted-foreground"}
        data-testid="project-automation-health"
      >
        {health}
      </p>
      <div className="flex flex-wrap items-center gap-1">
        {automation.latestOutput && (
          <Button
            variant="ghost"
            size="sm"
            className="h-7 px-2 text-xs"
            onClick={() => {
              const output = automation.latestOutput!;
              openProjectFile(output.url, output.title).catch(onError);
            }}
          >
            <FileTextIcon className="size-3.5" />
            <span className="max-w-48 truncate">{automation.latestOutput.title}</span>
          </Button>
        )}
        <span className="ml-auto" />
        {automation.canManage ? (
          automation.state !== "completed" && (
            <>
              <Button
                variant="ghost"
                size="sm"
                className="h-7 px-2 text-xs"
                disabled={busy}
                onClick={() => toggle.mutate()}
              >
                {automation.state === "active" ? (
                  <PauseIcon className="size-3.5" />
                ) : (
                  <PlayIcon className="size-3.5" />
                )}
                {automation.state === "active" ? "Pause" : "Resume"}
              </Button>
              <Button
                variant="ghost"
                size="sm"
                className="h-7 px-2 text-xs"
                disabled={busy || automation.state !== "active"}
                onClick={() => runNow.mutate()}
              >
                <ZapIcon className="size-3.5" />
                Run now
              </Button>
            </>
          )
        ) : (
          <span className="text-xs text-muted-foreground">
            Managed by {automation.ownerDisplayName ?? automation.ownerUserId ?? "its owner"}
          </span>
        )}
      </div>
    </li>
  );
}
