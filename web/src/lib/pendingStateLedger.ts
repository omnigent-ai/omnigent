// The pending state each session last reported over the updates stream, tagged with
// the order the report arrived in. A list read records that order when it starts. A
// stream report that arrived after the read started can supersede the read's rows; a
// report from before it cannot, so a server restart that resets revisions still wins.

interface StreamPendingState {
  readonly count: number;
  readonly revision: number;
  readonly order: number;
}

/** Sessions kept; a session evicted here simply stops being protected from a stale read. */
const MAX_SESSIONS = 2000;

let order = 0;
const latest = new Map<string, StreamPendingState>();

/** The order of the most recent stream report. Take it before a list read starts. */
export function currentPendingOrder(): number {
  return order;
}

/**
 * Record the pending state of stream rows. Rows without a revision (an older server) are ignored.
 *
 * @param items - Rows from a snapshot or changed frame.
 */
export function noteStreamPendingState(
  items: readonly {
    id: string;
    pending_elicitations_count?: number;
    pending_elicitations_revision?: number;
  }[],
): void {
  for (const item of items) {
    const { pending_elicitations_count: count, pending_elicitations_revision: revision } = item;
    if (count === undefined || revision === undefined) continue;
    order += 1;
    latest.delete(item.id);
    latest.set(item.id, { count, revision, order });
  }
  while (latest.size > MAX_SESSIONS) {
    const oldest = latest.keys().next().value;
    if (oldest === undefined) break;
    latest.delete(oldest);
  }
}

/**
 * The stream's pending state for a session, if a stream report arrived after `sinceOrder`.
 *
 * @param sessionId - The session whose row a list read returned.
 * @param sinceOrder - The order taken when that read started.
 * @returns The newer report, or undefined when none arrived since the read started.
 */
export function streamPendingStateSince(
  sessionId: string,
  sinceOrder: number,
): { count: number; revision: number } | undefined {
  const state = latest.get(sessionId);
  if (state === undefined || state.order <= sinceOrder) return undefined;
  return { count: state.count, revision: state.revision };
}

/** The list status each open session's own stream last reported, tagged like the pending state. */
const latestStatuses = new Map<string, { status: ListStatus; order: number }>();

type ListStatus = "idle" | "running" | "failed";

/** Record the status a session's own event stream just reported. */
export function noteStreamedStatus(sessionId: string, status: ListStatus): void {
  order += 1;
  latestStatuses.delete(sessionId);
  latestStatuses.set(sessionId, { status, order });
  if (latestStatuses.size <= MAX_SESSIONS) return;
  const oldest = latestStatuses.keys().next().value;
  if (oldest !== undefined) latestStatuses.delete(oldest);
}

/** The status a session's stream reported after `sinceOrder`, or undefined when none arrived. */
export function streamedStatusSince(sessionId: string, sinceOrder: number): ListStatus | undefined {
  const reported = latestStatuses.get(sessionId);
  return reported !== undefined && reported.order > sinceOrder ? reported.status : undefined;
}
