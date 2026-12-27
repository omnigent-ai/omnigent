// The runner and host liveness each session last reported over the updates stream,
// tagged with arrival order. `GET /v1/sessions` omits `runner_online` and
// `host_online`, so HTTP list reads fill omitted fields from here instead of wiping
// them back to `undefined`. If an HTTP response does include a field, a stream
// report that arrived after the read started still supersedes the in-flight read.

export interface StreamLivenessState {
  readonly runnerOnline?: boolean;
  readonly hasHostOnline: boolean;
  readonly hostOnline: boolean | null;
  /** Bound runner id observed with this report (`null` = unbound, `undefined` = absent). */
  readonly runnerId?: string | null;
  /** Bound host id observed with this report (`null` = unbound, `undefined` = absent). */
  readonly hostId?: string | null;
  readonly order: number;
}

/** Sessions kept; an evicted entry simply waits for the next stream frame. */
const MAX_SESSIONS = 2000;

let order = 0;
const latest = new Map<string, StreamLivenessState>();

/** The order of the most recent stream liveness report. Take it before a list read starts. */
export function currentLivenessOrder(): number {
  return order;
}

/**
 * Record runner/host liveness from stream rows. Rows carrying neither field
 * (e.g. an older server or a router without liveness wired) are ignored.
 *
 * @param items - Raw wire rows from a snapshot or changed frame (before null stripping).
 */
export function noteStreamLiveness(
  items: readonly {
    id: string;
    runner_online?: boolean | null;
    host_online?: boolean | null;
    runner_id?: string | null;
    host_id?: string | null;
  }[],
): void {
  for (const item of items) {
    const hasRunner = typeof item.runner_online === "boolean";
    const hasHost =
      item.host_online === true || item.host_online === false || item.host_online === null;
    if (!hasRunner && !hasHost) continue;
    const prev = latest.get(item.id);
    order += 1;
    latest.delete(item.id);
    latest.set(item.id, {
      runnerOnline: hasRunner ? (item.runner_online as boolean) : prev?.runnerOnline,
      hasHostOnline: hasHost || (prev?.hasHostOnline ?? false),
      hostOnline: hasHost ? (item.host_online as boolean | null) : (prev?.hostOnline ?? null),
      runnerId: "runner_id" in item ? (item.runner_id ?? null) : prev?.runnerId,
      hostId: "host_id" in item ? (item.host_id ?? null) : prev?.hostId,
      order,
    });
  }
  while (latest.size > MAX_SESSIONS) {
    const oldest = latest.keys().next().value;
    if (oldest === undefined) break;
    latest.delete(oldest);
  }
}

/** Drop recorded liveness for sessions removed from the user's view. */
export function forgetStreamLiveness(ids: readonly string[]): void {
  for (const id of ids) latest.delete(id);
}

/** The last streamed liveness for a session, or `undefined` if none has been observed. */
export function streamLiveness(sessionId: string): StreamLivenessState | undefined {
  return latest.get(sessionId);
}

/** Clear recorded liveness between tests. */
export function resetLivenessLedgerForTests(): void {
  latest.clear();
  order = 0;
}
