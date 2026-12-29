// A dismissible tip on the Automations page that lists active automations nobody has opened
// in two weeks, each with a one-click Pause. Dismissal is kept per viewer and server, so it
// stays closed on reload and reappears only when another automation goes stale.

import { useEffect, useId, useState } from "react";
import { LightbulbIcon, Loader2Icon, PauseIcon, XIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { showToast } from "@/components/ui/toast";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled } from "@/lib/capabilities";
import { withBasePath } from "@/lib/basePath";
import { getOmnigentHostGeneration, getOmnigentServerIdentity } from "@/lib/host";
import { Link, useRebasePath } from "@/lib/routing";
import { useViewerId } from "@/hooks/useViewerId";
import { useUpdateScheduledTask } from "@/hooks/useScheduledTasks";
import { showScheduledTaskActionFailed } from "@/hooks/useFactoryWatcher";
import type { ScheduledTask } from "@/lib/scheduledTasksApi";
import {
  findStaleAutomations,
  formatUnaccessedSummary,
  staleAutomationDismissToken,
} from "@/lib/staleAutomations";

/** Rows shown before "Show all" expands the list. */
const VISIBLE_ROWS = 5;
/** Dismissed tokens kept in storage; the oldest drop first. */
const MAX_DISMISSED_TOKENS = 500;

/**
 * Mounted on the Automations page's own list. It hides itself when the feature is off, the
 * viewer or server isn't known yet, or nothing undismissed is stale.
 *
 * @param tasks - The viewer's full loaded automations, not the search or filter result.
 * @param now - The page's shared clock, so the stale set moves with time.
 */
export function StaleAutomationsBanner({
  tasks,
  now,
}: {
  tasks: readonly ScheduledTask[];
  now: Date;
}) {
  const info = useServerInfo();
  const viewerId = useViewerId();
  const rebasePath = useRebasePath();
  if (info === "loading" || viewerId === null) return null;
  if (!isFeatureEnabled(info, "automation_stale_tips")) return null;
  const server = getOmnigentServerIdentity();
  const mountPath = withBasePath(rebasePath("/"));
  const storageKey =
    server === null
      ? null
      : `omnigent:stale-automations-tip-dismissed:v1:${JSON.stringify([server, mountPath, viewerId])}`;
  return (
    <StaleAutomationsTip
      key={storageKey ?? JSON.stringify([getOmnigentHostGeneration(), mountPath, viewerId])}
      storageKey={storageKey}
      tasks={tasks}
      now={now}
      linkToDetail={isFeatureEnabled(info, "automations_v2")}
    />
  );
}

function parseDismissed(raw: string | null): string[] {
  if (raw === null) return [];
  try {
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed.filter((token): token is string => typeof token === "string");
  } catch {
    return [];
  }
}

function readDismissed(storageKey: string): string[] {
  try {
    return parseDismissed(localStorage.getItem(storageKey));
  } catch {
    // Storage can be blocked; the dismissal then lasts only for this mount.
    return [];
  }
}

function writeDismissed(storageKey: string, tokens: readonly string[]): void {
  try {
    localStorage.setItem(storageKey, JSON.stringify(tokens));
  } catch {
    // The dismissal still holds for this mount.
  }
}

function StaleAutomationsTip({
  storageKey,
  tasks,
  now,
  linkToDetail,
}: {
  storageKey: string | null;
  tasks: readonly ScheduledTask[];
  now: Date;
  linkToDetail: boolean;
}) {
  const headingId = useId();
  const [dismissed, setDismissed] = useState<readonly string[]>(() =>
    storageKey === null ? [] : readDismissed(storageKey),
  );
  const [showAll, setShowAll] = useState(false);
  // Each pause is its own request, so concurrent pauses only disable their own button.
  const [pausingIds, setPausingIds] = useState<ReadonlySet<string>>(() => new Set());
  const updateMutation = useUpdateScheduledTask();

  useEffect(() => {
    if (storageKey === null) return;
    function onStorage(event: StorageEvent) {
      if (event.key !== storageKey) return;
      setDismissed(parseDismissed(event.newValue));
    }
    window.addEventListener("storage", onStorage);
    return () => window.removeEventListener("storage", onStorage);
  }, [storageKey]);

  const stale = findStaleAutomations(tasks, now);
  const dismissedSet = new Set(dismissed);
  const visible = stale.filter((task) => !dismissedSet.has(staleAutomationDismissToken(task)));
  if (visible.length === 0) return null;

  function dismiss() {
    // Record every stale automation's token, so the banner stays closed for this cohort.
    const tokens = [...new Set([...dismissed, ...stale.map(staleAutomationDismissToken)])];
    const kept = tokens.slice(-MAX_DISMISSED_TOKENS);
    setDismissed(kept);
    if (storageKey !== null) writeDismissed(storageKey, kept);
  }

  function pause(task: ScheduledTask) {
    setPausingIds((ids) => new Set(ids).add(task.id));
    updateMutation
      .mutateAsync({ id: task.id, input: { state: "paused" } })
      .then(
        () => showToast(`Paused "${task.name}"`),
        (error: unknown) => showScheduledTaskActionFailed("pause the automation", error),
      )
      .finally(() => {
        setPausingIds((ids) => {
          const next = new Set(ids);
          next.delete(task.id);
          return next;
        });
      });
  }

  const shown = showAll ? visible : visible.slice(0, VISIBLE_ROWS);

  return (
    <section
      aria-labelledby={headingId}
      data-testid="stale-automations-banner"
      className="mb-4 rounded-xl border border-warning/30 bg-warning/5 px-4 py-3 text-ui"
    >
      <div className="flex items-start gap-3">
        <LightbulbIcon aria-hidden="true" className="mt-0.5 size-4 shrink-0 text-warning" />
        <div className="min-w-0 flex-1">
          <h2 id={headingId} className="text-ui font-medium">
            Unused automations
          </h2>
          <p className="text-xs text-muted-foreground">
            {visible.length === 1
              ? "This active automation hasn’t been accessed in over 2 weeks. Pause it if you no longer need it."
              : "These active automations haven’t been accessed in over 2 weeks. Pause any you no longer need."}
          </p>
          <ul className="mt-3 flex flex-col gap-2">
            {shown.map((task) => {
              const pausing = pausingIds.has(task.id);
              return (
                <li key={task.id} className="flex items-center gap-3">
                  <div className="flex min-w-0 flex-1 flex-col">
                    {linkToDetail ? (
                      <Link
                        to={`/tasks/${encodeURIComponent(task.id)}`}
                        className="truncate font-medium hover:underline"
                      >
                        {task.name}
                      </Link>
                    ) : (
                      <span className="truncate font-medium">{task.name}</span>
                    )}
                    <span className="text-xs text-muted-foreground">
                      {formatUnaccessedSummary(task, now)}
                    </span>
                  </div>
                  <Button
                    variant="outline"
                    size="xs"
                    aria-label={`Pause ${task.name}`}
                    disabled={pausing}
                    onClick={() => pause(task)}
                    componentId="tasks.stale_tip.pause"
                  >
                    {pausing ? (
                      <Loader2Icon className="animate-spin" aria-hidden="true" />
                    ) : (
                      <PauseIcon aria-hidden="true" />
                    )}
                    Pause
                  </Button>
                </li>
              );
            })}
          </ul>
          {visible.length > VISIBLE_ROWS && (
            <Button
              variant="ghost"
              size="xs"
              className="mt-2"
              onClick={() => setShowAll((value) => !value)}
              componentId="tasks.stale_tip.toggle_all"
            >
              {showAll ? "Show fewer" : `Show all (${visible.length})`}
            </Button>
          )}
        </div>
        <Button
          variant="ghost"
          size="icon-xs"
          aria-label="Dismiss tip"
          onClick={dismiss}
          componentId="tasks.stale_tip.dismiss"
        >
          <XIcon aria-hidden="true" />
        </Button>
      </div>
    </section>
  );
}
