// Client timings for opening a space. Each reports an enumerated label (where the open came
// from, whether the content was already loaded). Nothing else goes out: no space name, no
// content.

import { emitInteractionPhase } from "@/lib/analyticsEmit";
import { randomUUID } from "@/lib/randomUUID";

/** Where a space was opened from. */
export type SpaceOpenEntry = "list" | "sidebar" | "link" | "session_panel" | "template" | "new";

/** Whether the space's published content was already loaded when its frame mounted. */
export type SpaceCacheState = "hit" | "miss";

// An open whose frame never said hello is dropped after this, rather than completed by a later frame.
const OPEN_TIMEOUT_MS = 60_000;

interface PendingOpen {
  interactionId: string;
  entry: SpaceOpenEntry;
  startedAt: number;
  cache: SpaceCacheState;
}

const pendingOpens = new Map<string, PendingOpen>();

// Forgets opens that outlived their timeout, so an open whose frame never connects does not stay.
function forgetStaleOpens(now: number): void {
  for (const [appId, pending] of pendingOpens) {
    if (now - pending.startedAt > OPEN_TIMEOUT_MS) pendingOpens.delete(appId);
  }
}

/** Starts timing an open of the space; its frame's first connect completes it. */
export function beginOpenSpace(appId: string, entry: SpaceOpenEntry): void {
  const interactionId = `iid-${randomUUID()}`;
  const startedAt = Date.now();
  forgetStaleOpens(startedAt);
  pendingOpens.set(appId, { interactionId, entry, startedAt, cache: "miss" });
  emitInteractionPhase({
    interactionId,
    interactionKind: "open_space",
    phase: "start",
    name: entry,
  });
}

/** Starts timing an open of the space, unless one is already in progress, such as a page's. */
export function ensureOpenSpace(appId: string, entry: SpaceOpenEntry): void {
  forgetStaleOpens(Date.now());
  if (!pendingOpens.has(appId)) beginOpenSpace(appId, entry);
}

/** Stops timing an open that will not reach a frame. */
export function cancelOpenSpace(appId: string): void {
  pendingOpens.delete(appId);
}

/** Records whether the space's content was already loaded when its frame mounted. */
export function noteOpenSpaceCache(appId: string, cache: SpaceCacheState): void {
  const pending = pendingOpens.get(appId);
  if (pending !== undefined) pending.cache = cache;
}

/** Completes the open of the space at its frame's first connect, labelled with entry and cache. */
export function completeOpenSpace(appId: string): void {
  const pending = pendingOpens.get(appId);
  if (pending === undefined) return;
  pendingOpens.delete(appId);
  if (Date.now() - pending.startedAt > OPEN_TIMEOUT_MS) return;
  emitInteractionPhase({
    interactionId: pending.interactionId,
    interactionKind: "open_space",
    phase: "complete",
    status: "success",
    name: `${pending.entry}.${pending.cache}`,
    durationMs: Date.now() - pending.startedAt,
  });
}

/** Forgets every pending open; for tests. */
export function forgetSpaceTelemetry(): void {
  pendingOpens.clear();
}
