// A connection's watcher controls, shared by Slack links and connection rules.
import type { ReactNode } from "react";
import { useMutation, useQueryClient, type QueryKey } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import {
  factoryKeys,
  watcherWrites,
  writeErrorMessage,
  type WatcherAction,
  type WatcherBasePath,
} from "@/lib/factoryApi";
import { Link } from "@/lib/routing";
import { ApiError } from "@/lib/sessionsApi";

interface WatcherWrite<Variables> {
  isPending: boolean;
  isError: boolean;
  error: unknown;
  mutate: (variables: Variables) => void;
}

/** A connection list's watcher writes; any one in flight holds every button. */
export interface WatcherWrites {
  desiredState: WatcherWrite<{ id: string; paused: boolean }>;
  repair: WatcherWrite<string>;
  remove: WatcherWrite<string>;
}

const WRITES: readonly (keyof WatcherWrites)[] = ["desiredState", "repair", "remove"];

/**
 * The writes for the connections listed under *listKey*. Each refreshes that list, the
 * Connections summary and the Automations pages. A Disconnect whose connection is already
 * gone is done.
 */
export function useWatcherWrites(projectId: string, basePath: WatcherBasePath, listKey: QueryKey) {
  const queryClient = useQueryClient();
  const calls = watcherWrites(projectId, basePath);
  const refresh = () =>
    Promise.all([
      queryClient.invalidateQueries({ queryKey: listKey }),
      queryClient.invalidateQueries({ queryKey: factoryKeys.connections(projectId) }),
      queryClient.invalidateQueries({ queryKey: ["scheduled-tasks"] }),
      queryClient.invalidateQueries({ queryKey: ["scheduled-task"] }),
    ]);
  const desiredState = useMutation({
    mutationFn: ({ id, paused }: { id: string; paused: boolean }) => calls.setPaused(id, paused),
    onSettled: refresh,
  });
  const repair = useMutation({ mutationFn: (id: string) => calls.repair(id), onSettled: refresh });
  const remove = useMutation({
    mutationFn: async (id: string) => {
      try {
        await calls.remove(id);
      } catch (error) {
        if (!(error instanceof ApiError && error.status === 404)) throw error;
      }
    },
    onSettled: refresh,
  });
  const writes: WatcherWrites = { desiredState, repair, remove };
  return { writes, refresh };
}

/**
 * The buttons for a caller who may manage the watcher. Pass them only to such a caller:
 * the row wraps whatever it's given.
 */
export function WatcherActions({
  id,
  label,
  desiredState,
  action,
  writes,
}: {
  id: string;
  label: string;
  desiredState?: string;
  action?: WatcherAction | null;
  writes: WatcherWrites;
}) {
  const busy = WRITES.some((name) => writes[name].isPending);
  const paused = desiredState === "paused";
  return (
    <>
      {desiredState && (
        <Button
          type="button"
          size="sm"
          variant="outline"
          disabled={busy}
          onClick={() => writes.desiredState.mutate({ id, paused: !paused })}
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
          onClick={() => writes.repair.mutate(id)}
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
        onClick={() => writes.remove.mutate(id)}
        aria-label={`Disconnect ${label}`}
      >
        Disconnect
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

/**
 * Refused watcher writes, one alert each, in the buttons' order. Only a caller who may
 * manage the watcher sees the buttons, so only that caller can have a refusal to show.
 */
export function WatcherActionErrors({ writes }: { writes: WatcherWrites }) {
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
