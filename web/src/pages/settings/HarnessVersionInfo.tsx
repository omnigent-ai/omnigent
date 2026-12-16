import type { MouseEvent } from "react";
import { Button } from "@/components/ui/button";
import type { HarnessVersions } from "@/hooks/useHarnessReport";
import {
  formatCheckedTime,
  harnessVersionBadge,
  type HarnessVersionView,
} from "@/lib/harnessReport";

/** Header control: runs the latest-version check for the selected host and says when it ran. */
export function HarnessVersionCheck({ versions }: { versions: HarnessVersions }) {
  if (!versions.enabled || versions.hidden) return null;
  return (
    <div className="flex flex-wrap items-center gap-2">
      <Button
        variant="outline"
        size="sm"
        className="h-8 shrink-0"
        disabled={versions.checking}
        onClick={versions.checkForUpdates}
      >
        {versions.checking ? "Checking…" : "Check for updates"}
      </Button>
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
 * The version line on a harness card: the installed version, one attention badge,
 * and the Update action. Renders nothing for a harness that is not installed.
 */
export function HarnessVersionInfo({ version }: { version: HarnessVersionView }) {
  const { row } = version;
  if (row.status === "missing") return null;
  const badge = harnessVersionBadge(row);
  const hasContent =
    row.installed_version !== null ||
    badge !== null ||
    row.can_update ||
    version.busy !== null ||
    version.failure !== null;
  if (!hasContent) return null;
  return (
    <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs">
      {row.installed_version !== null ? (
        <span className="tabular-nums text-muted-foreground">{row.installed_version}</span>
      ) : null}
      {badge !== null ? <span className="text-amber-600 dark:text-amber-500">{badge}</span> : null}
      {row.can_update ? (
        <Button
          size="sm"
          variant="outline"
          className="h-6 px-2 text-xs"
          disabled={version.updating}
          onClick={runWithoutFollowingLink(version.onUpdate)}
        >
          {version.updating ? "Updating…" : "Update"}
        </Button>
      ) : null}
      {version.busy !== null ? (
        <span role="alert" className="flex flex-wrap items-center gap-2">
          {sessionsRunningCopy(version.busy.runningSessions)}
          <Button
            size="sm"
            variant="outline"
            className="h-6 px-2 text-xs"
            onClick={runWithoutFollowingLink(version.onUpdateAnyway)}
          >
            Update anyway
          </Button>
        </span>
      ) : null}
      {version.failure !== null ? (
        <span role="alert" className="text-destructive">
          Couldn't update {row.display}: {version.failure}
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
