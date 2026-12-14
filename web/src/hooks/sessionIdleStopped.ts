// Row-level "the agent stopped after being idle" detection for list surfaces
// (the sidebar). Reads only the liveness fields the session list and its
// `WS /v1/sessions/updates` push stream already carry on each row, so no
// per-row request is needed. It complements `useSessionLiveness`, which derives
// the open session's full truth table (including the matching `runner_asleep`
// state) from the runner-health providers; the list row only needs this one
// predicate.
import type { Conversation } from "@/hooks/useConversations";
import { IMPORT_SOURCE_LABEL_KEY, STARTING_GRACE_S } from "@/hooks/useSessionLiveness";

// Session ids whose runner tunnel has been observed online at least once, so a
// later `runner_online: false` is a real stop rather than a runner that hasn't
// registered yet. Module-level like the mute-preference store: it must outlive
// individual row mounts, and it only ever grows by session ids.
const runnerEverOnline = new Set<string>();

/** Record that a session's runner tunnel was observed online. */
export function markRunnerOnline(id: string): void {
  runnerEverOnline.add(id);
}

/** Forget observed liveness between tests. */
export function resetRunnerEverOnlineForTests(): void {
  runnerEverOnline.clear();
}

/** The list fields the idle-stopped check reads. */
type IdleStoppedRow = Pick<
  Conversation,
  "id" | "runner_online" | "host_online" | "created_at" | "labels"
>;

function isIdleStoppedCandidate(row: IdleStoppedRow): boolean {
  if (row.runner_online !== false || row.host_online !== true) return false;
  // An imported transcript has no live runner anywhere; its row can still
  // read offline while bound to a host.
  return !row.labels?.[IMPORT_SOURCE_LABEL_KEY];
}

/**
 * Whether this row's agent stopped after being idle: the runner is down, the
 * host is still up to relaunch it, and nothing is waking it. A host-down row
 * is excluded: the list row doesn't carry the host's resumability, so the
 * sidebar can't tell a sleeping managed sandbox from an offline external host.
 *
 * A runner never observed online is treated as cold-booting, not idle-stopped:
 * suppressed during the startup grace after creation; a previously observed
 * runner bypasses the grace, so a later drop is a real stop.
 */
export function isSessionIdleStopped(row: IdleStoppedRow, now: number = Date.now()): boolean {
  if (!isIdleStoppedCandidate(row)) return false;
  if (runnerEverOnline.has(row.id)) return true;
  const endsAt = graceEndsAt(row);
  return endsAt !== null && now >= endsAt;
}

/**
 * When a candidate row's startup grace ends, in epoch ms, or 0 when no grace
 * is pending: not a candidate, the runner was observed online (no grace
 * applies to it), or `created_at` is missing so the row can't be timed. Rows
 * whose grace already lapsed still report the past end; the expiry timer
 * treats a non-future end as nothing pending.
 */
export function idleStoppedGraceEndsAt(row: IdleStoppedRow): number {
  if (!isIdleStoppedCandidate(row) || runnerEverOnline.has(row.id)) return 0;
  return graceEndsAt(row) ?? 0;
}

function graceEndsAt(row: IdleStoppedRow): number | null {
  const createdAt = row.created_at;
  if (typeof createdAt !== "number" || createdAt <= 0) return null;
  // `created_at` is Unix seconds.
  return (createdAt + STARTING_GRACE_S) * 1000;
}
