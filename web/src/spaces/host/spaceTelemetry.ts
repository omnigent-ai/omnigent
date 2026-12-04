// Client timings for spaces: opening one, building one, and the space's action requests. Each
// reports an enumerated label (an entry point, a cache state, an outcome). Nothing else goes out:
// no space name, no action name or params, no content.

import { emitInteractionPhase } from "@/lib/analyticsEmit";
import type { OmnigentInteractionKind, OmnigentInteractionStatus } from "@/lib/host";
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

function newInteractionId(): string {
  return `iid-${randomUUID()}`;
}

function finish(
  interactionKind: OmnigentInteractionKind,
  interactionId: string,
  startedAt: number,
  name: string | undefined,
  status: OmnigentInteractionStatus,
): void {
  emitInteractionPhase({
    interactionId,
    interactionKind,
    phase: "complete",
    status,
    ...(name !== undefined ? { name } : {}),
    durationMs: Date.now() - startedAt,
  });
}

/** Starts timing an open of the space; its frame's hello completes it. */
export function beginOpenSpace(appId: string, entry: SpaceOpenEntry): void {
  const interactionId = newInteractionId();
  const startedAt = Date.now();
  pendingOpens.set(appId, { interactionId, entry, startedAt, cache: "miss" });
  emitInteractionPhase({
    interactionId,
    interactionKind: "open_space",
    phase: "start",
    name: entry,
  });
}

/** Stops timing an open that will not reach a frame, such as one that went on to New session. */
export function cancelOpenSpace(appId: string): void {
  pendingOpens.delete(appId);
}

/** Records whether the space's content was already loaded when its frame mounted. */
export function noteOpenSpaceCache(appId: string, cache: SpaceCacheState): void {
  const pending = pendingOpens.get(appId);
  if (pending !== undefined) pending.cache = cache;
}

/** Completes the open of the space whose frame just said hello, labelled with entry and cache. */
export function completeOpenSpace(appId: string): void {
  const pending = pendingOpens.get(appId);
  if (pending === undefined) return;
  pendingOpens.delete(appId);
  if (Date.now() - pending.startedAt > OPEN_TIMEOUT_MS) return;
  finish(
    "open_space",
    pending.interactionId,
    pending.startedAt,
    `${pending.entry}.${pending.cache}`,
    "success",
  );
}

const pendingBuilds = new Map<string, { interactionId: string; startedAt: number }>();

/**
 * Starts timing a build: from the viewer's Build, which created the space as a draft. It ends at
 * the first published revision rendering for the viewer, or when the draft is discarded. A build
 * with neither stays open and is not reported as failed.
 */
export function beginBuildSpace(spaceId: string, startedAt: number = Date.now()): void {
  const interactionId = newInteractionId();
  pendingBuilds.set(spaceId, { interactionId, startedAt });
  emitInteractionPhase({ interactionId, interactionKind: "build_space", phase: "start" });
}

/** Completes the build of the space once its first revision renders. A no-op without a build. */
export function completeBuildSpace(spaceId: string): void {
  const pending = pendingBuilds.get(spaceId);
  if (pending === undefined) return;
  pendingBuilds.delete(spaceId);
  finish("build_space", pending.interactionId, pending.startedAt, undefined, "success");
}

/** Completes the build of the space as failed, when its draft is discarded. A no-op without one. */
export function failBuildSpace(spaceId: string): void {
  const pending = pendingBuilds.get(spaceId);
  if (pending === undefined) return;
  pendingBuilds.delete(spaceId);
  emitInteractionPhase({
    interactionId: pending.interactionId,
    interactionKind: "build_space",
    phase: "complete",
    status: "failure",
    durationMs: Date.now() - pending.startedAt,
  });
}

/**
 * Starts timing an action request the frame made. The returned function reports its outcome:
 * `delivered` when the request reached the viewer's space session, `refused` when it did not.
 */
export function startSpaceActionTiming(): (outcome: "delivered" | "refused") => void {
  const interactionId = newInteractionId();
  const startedAt = Date.now();
  emitInteractionPhase({ interactionId, interactionKind: "space_action", phase: "start" });
  let settled = false;
  return (outcome) => {
    if (settled) return;
    settled = true;
    emitInteractionPhase({
      interactionId,
      interactionKind: "space_action",
      phase: "complete",
      status: outcome === "delivered" ? "success" : "failure",
      name: outcome,
      durationMs: Date.now() - startedAt,
    });
  };
}

/** Forgets every pending timing; for tests. */
export function forgetSpaceTelemetry(): void {
  pendingOpens.clear();
  pendingBuilds.clear();
}
