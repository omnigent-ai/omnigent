// Which active automations nobody has opened recently, so the UI can suggest pausing them.
// Access is the owner opening the automation, recorded by the server as `lastAccessedAt`.
// Background runs change `updatedAt` and `lastRunAt`, so neither counts as access.

import { isSharedWithViewer } from "@/components/scheduled/ownerOnlyActions";
import { factoryWatcherValue } from "@/hooks/useFactoryWatcher";
import type { ScheduledTask } from "@/lib/scheduledTasksApi";

export const STALE_AUTOMATION_THRESHOLD_DAYS = 14;
export const STALE_AUTOMATION_THRESHOLD_SECONDS = STALE_AUTOMATION_THRESHOLD_DAYS * 24 * 60 * 60;

const SECONDS_PER_DAY = 24 * 60 * 60;

/**
 * When the owner last accessed the automation, in epoch seconds, falling back to its creation
 * for one never opened. `null` when the server doesn't track access, so it is never stale.
 */
export function effectiveLastAccessAt(task: ScheduledTask): number | null {
  if (task.lastAccessedAt === undefined) return null;
  return task.lastAccessedAt ?? task.createdAt;
}

/** Whether an active, owned automation hasn't been opened for the threshold. */
export function isStaleAutomation(task: ScheduledTask, now: Date): boolean {
  if (task.state !== "active") return false;
  if (isSharedWithViewer(task)) return false;
  if (factoryWatcherValue(task).lock !== null) return false;
  const lastAccess = effectiveLastAccessAt(task);
  if (lastAccess === null) return false;
  return now.getTime() / 1000 - lastAccess >= STALE_AUTOMATION_THRESHOLD_SECONDS;
}

/** The stale automations, least recently accessed first, with ties broken by name. */
export function findStaleAutomations(tasks: readonly ScheduledTask[], now: Date): ScheduledTask[] {
  return tasks
    .filter((task) => isStaleAutomation(task, now))
    .sort(
      (a, b) =>
        (effectiveLastAccessAt(a) ?? 0) - (effectiveLastAccessAt(b) ?? 0) ||
        a.name.localeCompare(b.name),
    );
}

/**
 * Identifies one stale cohort. Dismissing stores this, so the tip stays hidden until the
 * automation is accessed and goes stale again, and a newly stale automation still shows.
 */
export function staleAutomationDismissToken(task: ScheduledTask): string {
  return `${task.id}:${task.lastAccessedAt ?? task.createdAt}`;
}

/** Human-readable age such as "2 weeks" or "3 months", using whole weeks and then months. */
function formatElapsed(days: number): string {
  if (days < 60) return `${Math.floor(days / 7)} weeks`;
  return `${Math.floor(days / 30)} months`;
}

/**
 * Summary such as "Last accessed 2 weeks ago", or "No access recorded · created 2 weeks ago".
 * An automation that predates access tracking reads `null` even if it was opened before.
 */
export function formatUnaccessedSummary(task: ScheduledTask, now: Date): string {
  const lastAccess = effectiveLastAccessAt(task) ?? task.createdAt;
  const days = Math.max(
    STALE_AUTOMATION_THRESHOLD_DAYS,
    Math.floor((now.getTime() / 1000 - lastAccess) / SECONDS_PER_DAY),
  );
  const elapsed = formatElapsed(days);
  if (task.lastAccessedAt === null) return `No access recorded · created ${elapsed} ago`;
  return `Last accessed ${elapsed} ago`;
}
