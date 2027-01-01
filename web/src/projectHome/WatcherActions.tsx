// A connection's watcher controls, shared by Slack links and connection rules.
import type { ReactNode } from "react";
import { Button } from "@/components/ui/button";
import { writeErrorMessage, type WatcherAction } from "@/lib/factoryApi";
import { Link } from "@/lib/routing";

/** Which of a watcher's writes are in flight; any one holds every button. */
export interface WatcherPending {
  desiredState: boolean;
  repair: boolean;
  remove: boolean;
}

/**
 * The buttons for a caller who may manage the watcher. Pass them only to such a caller:
 * the row wraps whatever it's given.
 */
export function WatcherActions({
  label,
  desiredState,
  action,
  pending,
  removeLabel = "Disconnect",
  onPause,
  onResume,
  onRepair,
  onRemove,
}: {
  label: string;
  desiredState?: string;
  action?: WatcherAction | null;
  pending: WatcherPending;
  removeLabel?: string;
  onPause: () => void;
  onResume: () => void;
  onRepair: () => void;
  onRemove: () => void;
}) {
  const busy = pending.desiredState || pending.repair || pending.remove;
  const paused = desiredState === "paused";
  return (
    <>
      {desiredState && (
        <Button
          type="button"
          size="sm"
          variant="outline"
          disabled={busy}
          onClick={paused ? onResume : onPause}
          aria-label={`${paused ? "Resume" : "Pause"} ${label}`}
        >
          {paused ? "Resume" : "Pause"}
        </Button>
      )}
      {action === "repair_watcher" && (
        <Button
          type="button"
          size="sm"
          disabled={busy}
          onClick={onRepair}
          aria-label={`Repair ${label}`}
        >
          Repair
        </Button>
      )}
      <Button
        type="button"
        size="sm"
        variant="outline"
        disabled={busy}
        onClick={onRemove}
        aria-label={`${removeLabel} ${label}`}
      >
        {removeLabel}
      </Button>
    </>
  );
}

/** Notes for a caller who may manage the watcher: why the watcher is in its state, then its task. */
export function WatcherDetails({
  canManage,
  reason,
  taskId,
  children,
}: {
  canManage: boolean;
  reason?: string | null;
  taskId?: string | null;
  /** Notes that belong between the reason and the task link. */
  children?: ReactNode;
}) {
  if (!canManage) return null;
  return (
    <>
      {reason && <p>{reason}</p>}
      {children}
      {taskId && (
        <Link to={`/tasks/${encodeURIComponent(taskId)}`} className="underline">
          Open watcher
        </Link>
      )}
    </>
  );
}

const WRITES: readonly (keyof WatcherPending)[] = ["desiredState", "repair", "remove"];

/** Refused watcher writes for an authorized caller, one alert each, in the buttons' order. */
export function WatcherActionErrors({
  canManage,
  writes,
}: {
  canManage: boolean;
  writes: Record<keyof WatcherPending, { isError: boolean; error: unknown }>;
}) {
  if (!canManage) return null;
  return (
    <>
      {WRITES.map(
        (name) =>
          writes[name].isError && (
            <p key={name} role="alert" className="text-destructive text-sm">
              {writeErrorMessage(writes[name].error)}
            </p>
          ),
      )}
    </>
  );
}
