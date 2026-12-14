// Row-level "the agent stopped after being idle" detection for list surfaces
// (the sidebar and pinned space rows). Reads only the liveness fields the
// session list and its `WS /v1/sessions/updates` push stream already carry on
// each row, so no per-row request is needed. Lives apart from
// `useSessionLiveness` (the open-session truth table) only because importing
// that module here would close an import cycle through the runner-health
// provider graph; the semantics deliberately match its `runner_asleep` state.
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

/**
 * Whether this row's agent stopped after being idle: the runner is down, the
 * host is still up to relaunch it, and nothing is waking it. A host-down row
 * is excluded: the list row doesn't carry the host's resumability, so the
 * sidebar can't tell a sleeping managed sandbox from an offline external host.
 *
 * A session whose runner was never observed online is in (or waiting out) its
 * cold boot, not idle-stopped: quiet for {@link STARTING_GRACE_S} after
 * creation, then still quiet until the runner registers once. Once seen
 * online, a later `runner_online: false` is a real stop, grace or not.
 */
export function isSessionIdleStopped(row: IdleStoppedRow, now: number = Date.now()): boolean {
  if (row.runner_online !== false || row.host_online !== true) return false;
  // An imported transcript has no live runner anywhere; its row can still
  // read offline while bound to a host.
  if (row.labels?.[IMPORT_SOURCE_LABEL_KEY]) return false;
  if (runnerEverOnline.has(row.id)) return true;
  const createdAt = row.created_at;
  if (typeof createdAt !== "number" || createdAt <= 0) return false;
  return now / 1000 - createdAt >= STARTING_GRACE_S;
}
