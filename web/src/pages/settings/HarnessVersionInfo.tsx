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
 * Header control beside the Machine selector: runs the latest-version check for
 * the selected host and says when it last ran. Icon-only below the breakpoint.
 */
export function HarnessVersionCheck({ versions }: { versions: HarnessVersions }) {
  if (!versions.enabled || versions.hidden) return null;
  const label = versions.checking ? "Checking for updates" : "Check for updates";
  return (
    <div className="flex flex-wrap items-center gap-2">
      <Tooltip>
        <TooltipTrigger asChild>
          <Button
            variant="ghost"
            size="sm"
            className="px-1.5 @[520px]:px-2"
            aria-label={label}
            disabled={versions.checking}
            onClick={versions.checkForUpdates}
          >
            <RefreshCwIcon
              className={cn("size-3.5", versions.checking && "animate-spin")}
              aria-hidden
            />
            <span className="hidden @[520px]:inline">
              {versions.checking ? "Checking…" : "Check for updates"}
            </span>
          </Button>
        </TooltipTrigger>
        <TooltipContent>{label}</TooltipContent>
      </Tooltip>
      {versions.checkedAt !== null && !versions.checking ? (
        <span className="text-xs text-muted-foreground">
          Checked {formatCheckedTime(versions.checkedAt)}
        </span>
      ) : null}
      {versions.checkFailure !== null ? (
        <span role="alert" className="text-xs text-destructive">
          {versions.checkFailure}
        </span>
      ) : null}
    </div>
  );
}

/**
 * Title-row slot of a harness card, before its settings icon. An attention badge
 * replaces the plain installed version; the version moves into the tooltip then.
 * Renders nothing for an uninstalled harness, so card heights stay equal.
 */
export function HarnessVersionInfo({ version }: { version: HarnessVersionView }) {
  const { row } = version;
  if (row.status === "missing") return null;
  const badge = harnessVersionBadge(row);
  const installed = row.installed_version;
  if (installed === null && badge === null && !row.can_update) return null;
  return (
    <div className="flex shrink-0 items-center gap-1.5">
      {badge !== null ? (
        <Tooltip>
          <TooltipTrigger asChild>
            <Badge
              variant={row.status === "too-old" ? "destructive" : "secondary"}
              tabIndex={0}
              className="max-w-44 truncate text-xs"
            >
              {badge}
            </Badge>
          </TooltipTrigger>
          <TooltipContent>{`Installed version ${installed ?? "unknown"}`}</TooltipContent>
        </Tooltip>
      ) : installed !== null ? (
        <Tooltip>
          <TooltipTrigger asChild>
            <span tabIndex={0} className="text-xs tabular-nums text-muted-foreground">
              {`v${installed}`}
            </span>
          </TooltipTrigger>
          <TooltipContent>Installed version</TooltipContent>
        </Tooltip>
      ) : null}
      {row.can_update ? (
        <Tooltip>
          <TooltipTrigger asChild>
            <Button
              size="xs"
              variant="outline"
              className="px-1.5 @[520px]:px-2"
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
  );
}

/**
 * The line under a card's description, shown only after a refused update or a
 * failed one. Renders nothing otherwise.
 */
export function HarnessVersionNotice({ version }: { version: HarnessVersionView }) {
  if (version.busy === null && version.failure === null) return null;
  return (
    <div className="flex flex-wrap items-center gap-2 text-xs">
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
