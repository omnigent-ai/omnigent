import type { MouseEvent } from "react";
import { ArrowUpCircleIcon, RefreshCwIcon } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type { HarnessVersions } from "@/hooks/useHarnessReport";
import { cn } from "@/lib/utils";
import {
  formatCheckedTime,
  harnessVersionBadge,
  type HarnessVersionView,
} from "@/lib/harnessReport";

/**
 * Header control after the Machine selector: runs the latest-version check for the
 * selected host. The check time goes in the tooltip and the accessible description.
 */
export function HarnessVersionCheck({ versions }: { versions: HarnessVersions }) {
  if (!versions.enabled || versions.hidden) return null;
  const label = versions.checking ? "Checking for updates" : "Check for updates";
  const checkedNote =
    versions.checkedAt !== null ? `Checked ${formatCheckedTime(versions.checkedAt)}` : undefined;
  return (
    <div className="flex flex-wrap items-center gap-2">
      <Tooltip>
        <TooltipTrigger asChild>
          <Button
            variant="ghost"
            size="sm"
            className="h-8 px-2"
            aria-label={label}
            aria-description={checkedNote}
            disabled={versions.checking}
            onClick={versions.checkForUpdates}
          >
            <RefreshCwIcon
              className={cn("size-3.5", versions.checking && "animate-spin")}
              aria-hidden
            />
            <span className="hidden @[520px]:inline">{label}</span>
          </Button>
        </TooltipTrigger>
        <TooltipContent>
          <span className="block">{label}</span>
          {checkedNote !== undefined ? (
            <span className="block text-muted-foreground">{checkedNote}</span>
          ) : null}
        </TooltipContent>
      </Tooltip>
      {versions.checkFailure !== null ? (
        <span role="alert" className="text-xs text-destructive">
          {versions.checkFailure}
        </span>
      ) : null}
    </div>
  );
}

/**
 * Footer row at the bottom of an installed harness's card: the installed version on
 * the left; on the right, at most one attention badge and the Update action. The row
 * wraps rather than overflowing. Renders nothing for an uninstalled harness.
 */
export function HarnessVersionFooter({ version }: { version: HarnessVersionView }) {
  const { row } = version;
  if (row.status === "missing") return null;
  const badge = harnessVersionBadge(row);
  const installed = row.installed_version;
  const hasNotice = version.busy !== null || version.failure !== null;
  if (installed === null && badge === null && !row.can_update && !hasNotice) return null;
  return (
    <div className="mt-auto flex min-w-0 flex-col gap-2 text-xs">
      <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
        {installed !== null ? (
          <span className="tabular-nums text-muted-foreground">{`v${installed}`}</span>
        ) : null}
        <div className="ml-auto flex min-w-0 max-w-full flex-wrap items-center justify-end gap-1.5">
          {badge !== null ? (
            <Tooltip>
              <TooltipTrigger asChild>
                <Badge
                  variant={row.status === "too-old" ? "destructive" : "secondary"}
                  tabIndex={0}
                  className="min-w-0 max-w-full shrink text-xs"
                >
                  <span className="truncate">{badge}</span>
                </Badge>
              </TooltipTrigger>
              <TooltipContent>{badge}</TooltipContent>
            </Tooltip>
          ) : null}
          {row.can_update ? (
            <Tooltip>
              <TooltipTrigger asChild>
                <Button
                  size="xs"
                  variant="outline"
                  className="shrink-0 px-1.5 @[520px]:px-2"
                  aria-label={`${version.updating ? "Updating" : "Update"} ${row.display}`}
                  disabled={version.updating}
                  onClick={runWithoutFollowingLink(version.onUpdate)}
                >
                  <ArrowUpCircleIcon className="size-3.5" aria-hidden />
                  <span className="hidden @[520px]:inline">
                    {version.updating ? "Updating…" : "Update"}
                  </span>
                </Button>
              </TooltipTrigger>
              <TooltipContent>{`Update ${row.display}`}</TooltipContent>
            </Tooltip>
          ) : null}
        </div>
      </div>
      {hasNotice ? <HarnessVersionNotice version={version} /> : null}
    </div>
  );
}

/** Shown in the footer only after a refused update or a failed one. */
function HarnessVersionNotice({ version }: { version: HarnessVersionView }) {
  return (
    <div className="flex min-w-0 flex-wrap items-center gap-2">
      {version.busy !== null ? (
        <span role="alert" className="flex flex-wrap items-center gap-2 text-muted-foreground">
          {sessionsRunningCopy(version.busy.runningSessions)}
          <Button
            size="xs"
            variant="outline"
            onClick={runWithoutFollowingLink(version.onUpdateAnyway)}
          >
            Update anyway
          </Button>
        </span>
      ) : null}
      {version.failure !== null ? (
        <span role="alert" className="text-destructive">
          Couldn't update {version.row.display}: {version.failure}
        </span>
      ) : null}
    </div>
  );
}

/** The card's link would open the harness page; the version actions must not. */
function runWithoutFollowingLink(action: () => void) {
  return (event: MouseEvent) => {
    event.preventDefault();
    event.stopPropagation();
    action();
  };
}

function sessionsRunningCopy(runningSessions: number | null): string {
  if (runningSessions === null) return "Sessions are running on this host.";
  return `${runningSessions} ${runningSessions === 1 ? "session is" : "sessions are"} running on this host.`;
}
