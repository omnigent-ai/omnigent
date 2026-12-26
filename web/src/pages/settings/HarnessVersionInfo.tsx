import type { MouseEvent } from "react";
import { ArrowUpCircleIcon, CheckIcon, RefreshCwIcon, TriangleAlertIcon } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type { HarnessVersions } from "@/hooks/useHarnessReport";
import { cn } from "@/lib/utils";
import {
  formatCheckedTime,
  harnessVersionStatus,
  type HarnessVersionRight,
  type HarnessVersionView,
} from "@/lib/harnessReport";

/** Colour per tone. Success is the same green the harness card's "Configured" uses. */
const TONE_CLASS: Record<HarnessVersionRight["tone"], string> = {
  success: "text-green-600 dark:text-green-400",
  warning: "border-amber-500/30 bg-amber-500/10 text-amber-700 dark:text-amber-300",
  info: "border-info/30 bg-info/10 text-info",
  muted: "text-muted-foreground",
};

/**
 * Header control after the Machine selector: runs the latest-version check for the
 * selected host and states what is known. The text and the control keep their size
 * in every state, so the header does not reflow.
 */
export function HarnessVersionCheck({ versions }: { versions: HarnessVersions }) {
  if (!versions.enabled || versions.hidden) return null;
  const label = versions.checking ? "Checking for updates" : "Check for updates";
  const stateText = versions.checking
    ? "Checking…"
    : versions.checkedAt !== null
      ? `Checked ${formatCheckedTime(versions.checkedAt)}`
      : "Not checked for updates";
  return (
    <>
      <Tooltip>
        <TooltipTrigger asChild>
          <Button
            variant="ghost"
            size="sm"
            className="h-8 px-2"
            aria-label={label}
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
        <TooltipContent>{label}</TooltipContent>
      </Tooltip>
      {/* Fixed width sized for the longest state, so the buttons beside it never move. */}
      <span className="min-w-44 text-right text-xs whitespace-nowrap text-muted-foreground">
        {stateText}
      </span>
    </>
  );
}

/** Muted line below the search row, shown when a load or check could not finish. */
export function HarnessVersionWarning({ versions }: { versions: HarnessVersions }) {
  if (!versions.enabled || versions.hidden || versions.checkWarning === null) return null;
  return (
    <p role="status" className="-mt-4 mb-6 flex items-center gap-1.5 text-xs text-muted-foreground">
      <TriangleAlertIcon className="size-3.5 shrink-0" aria-hidden />
      {versions.checkWarning}
    </p>
  );
}

/**
 * Footer row at the bottom of an installed harness's card. It always shows exactly
 * one status on the right, and the installed version on the left with a tooltip.
 * The row wraps rather than overflowing. Renders nothing for an uninstalled harness.
 */
export function HarnessVersionFooter({ version }: { version: HarnessVersionView }) {
  const { row } = version;
  const status = harnessVersionStatus(row);
  if (status === null) return null;
  const hasNotice = version.busy !== null || version.failure !== null;
  return (
    <div className="mt-auto flex min-w-0 flex-col gap-2 text-xs">
      {/* At least the Update button's height, so a pill row and a text row are the same height. */}
      <div className="flex min-h-6 min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
        <Tooltip>
          <TooltipTrigger asChild>
            <span tabIndex={0} className="min-w-0 truncate tabular-nums text-muted-foreground">
              {status.installed}
            </span>
          </TooltipTrigger>
          <TooltipContent>{status.tooltip}</TooltipContent>
        </Tooltip>
        <div className="ml-auto flex min-w-0 max-w-full flex-wrap items-center justify-end gap-1.5">
          <RightStatus right={status.right} />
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

/** The right-hand status: a pill for attention states, plain text with an icon otherwise. */
function RightStatus({ right }: { right: HarnessVersionRight }) {
  const icon =
    right.icon === "check" ? (
      <CheckIcon className="size-3 shrink-0" aria-hidden />
    ) : right.icon === "warning" ? (
      <TriangleAlertIcon className="size-3 shrink-0" aria-hidden />
    ) : null;
  if (right.pill) {
    return (
      <Badge
        variant="outline"
        tabIndex={0}
        className={cn("min-w-0 max-w-full shrink gap-1 text-xs", TONE_CLASS[right.tone])}
      >
        {icon}
        <span className="truncate">{right.text}</span>
      </Badge>
    );
  }
  return (
    <span className={cn("inline-flex min-w-0 items-center gap-1", TONE_CLASS[right.tone])}>
      {icon}
      <span className="truncate">{right.text}</span>
    </span>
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
