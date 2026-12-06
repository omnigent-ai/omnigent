// Session-level A2UI state: the snapshot's open surfaces and the per-session
// mutation index. Pure and free of `@a2ui/*`, so chat modules can import it.

import { A2uiSurfaceIndex } from "./a2uiSurfaceIndex";
import type { AnyBlock } from "./blocks";
import type { A2uiProducer, A2uiSurfaceMutationItem } from "./conversationItems";
import type { A2uiActionAcceptedEvent } from "./events";

/** A live surface instance from the session snapshot's `open_surfaces`. */
export interface OpenSurface {
  instanceId: string;
  surfaceId: string;
  revision: number;
  title: string | null;
  producer: A2uiProducer;
  interactive: boolean;
  /** One-shot components already used at `consumedRevision`; the server consumes per revision. */
  consumedComponentIds: string[];
  consumedRevision: number;
}

/** What the open-surface fold reads from the transient `a2ui.action.accepted` event. */
export type A2uiActionAccepted = Pick<
  A2uiActionAcceptedEvent,
  "instanceId" | "componentId" | "revision"
>;

/**
 * Reads `open_surfaces` wire entries, dropping malformed ones. An absent or null list is
 * unknown (undefined), as when the server couldn't read its registry, not an empty one.
 */
export function readOpenSurfaces(wire: unknown): OpenSurface[] | undefined {
  if (!Array.isArray(wire)) return undefined;
  const surfaces: OpenSurface[] = [];
  for (const entry of wire) {
    if (entry === null || typeof entry !== "object") continue;
    const raw = entry as Record<string, unknown>;
    const producer = raw.producer as Record<string, unknown> | null | undefined;
    if (typeof raw.instance_id !== "string" || !raw.instance_id) continue;
    if (typeof raw.surface_id !== "string" || typeof raw.revision !== "number") continue;
    if (!producer || (producer.kind !== "tool" && producer.kind !== "mcp")) continue;
    surfaces.push({
      instanceId: raw.instance_id,
      surfaceId: raw.surface_id,
      revision: raw.revision,
      title: typeof raw.title === "string" ? raw.title : null,
      producer: {
        kind: producer.kind,
        name: typeof producer.name === "string" ? producer.name : "",
      },
      interactive: raw.interactive === true,
      consumedComponentIds: Array.isArray(raw.consumed_component_ids)
        ? raw.consumed_component_ids.filter((id): id is string => typeof id === "string")
        : [],
      consumedRevision: raw.revision,
    });
  }
  return surfaces;
}

/** Open surfaces whose anchor (revision 1) is not among the loaded transcript blocks. */
export function outOfWindowOpenSurfaces(
  openSurfaces: readonly OpenSurface[],
  blocks: readonly AnyBlock[],
): OpenSurface[] {
  if (openSurfaces.length === 0) return [];
  const anchored = new Set<string>();
  for (const block of blocks) {
    if (block.type === "a2ui_surface" && block.item.revision === 1) {
      anchored.add(block.item.instance_id);
    }
  }
  return openSurfaces.filter((surface) => !anchored.has(surface.instanceId));
}

/**
 * Folds an accepted action into its instance's consumed components. A later
 * revision starts a fresh consumed set; a late event for an earlier one adds none.
 */
export function withActionAccepted(
  openSurfaces: OpenSurface[],
  event: A2uiActionAccepted,
): OpenSurface[] {
  let changed = false;
  const next = openSurfaces.map((surface) => {
    if (surface.instanceId !== event.instanceId || event.revision < surface.consumedRevision) {
      return surface;
    }
    const current = event.revision === surface.consumedRevision ? surface.consumedComponentIds : [];
    if (current.includes(event.componentId)) return surface;
    changed = true;
    return {
      ...surface,
      consumedRevision: event.revision,
      consumedComponentIds: [...current, event.componentId],
    };
  });
  return changed ? next : openSurfaces;
}

/** Folds accepted actions held for instances that weren't listed when they arrived. */
export function withAcceptedActions(
  openSurfaces: OpenSurface[],
  accepted: readonly A2uiActionAccepted[],
): OpenSurface[] {
  return accepted.reduce(withActionAccepted, openSurfaces);
}

/**
 * Folds a mutation that arrived live: a surface created after the snapshot is
 * open, a close removes it, and an update advances its revision.
 */
export function withLiveMutation(
  openSurfaces: OpenSurface[],
  item: A2uiSurfaceMutationItem,
): OpenSurface[] {
  const existing = openSurfaces.find((surface) => surface.instanceId === item.instance_id);
  if (item.closed) {
    return existing ? openSurfaces.filter((surface) => surface !== existing) : openSurfaces;
  }
  if (existing) {
    if (item.revision <= existing.revision) return openSurfaces;
    return openSurfaces.map((surface) =>
      surface === existing ? { ...surface, revision: item.revision } : surface,
    );
  }
  if (item.revision !== 1) return openSurfaces;
  return [
    ...openSurfaces,
    {
      instanceId: item.instance_id,
      surfaceId: item.surface_id,
      revision: item.revision,
      title: item.title,
      producer: item.producer,
      interactive: item.interactive,
      consumedComponentIds: [],
      consumedRevision: item.revision,
    },
  ];
}

/** One instance as both the snapshot and live state know it: the newer of each wins. */
function mergeOpenSurface(snapshot: OpenSurface, live: OpenSurface): OpenSurface {
  const consumed =
    snapshot.consumedRevision === live.consumedRevision
      ? {
          consumedRevision: snapshot.consumedRevision,
          consumedComponentIds: [
            ...new Set([...snapshot.consumedComponentIds, ...live.consumedComponentIds]),
          ],
        }
      : snapshot.consumedRevision > live.consumedRevision
        ? snapshot
        : live;
  return {
    ...snapshot,
    revision: Math.max(snapshot.revision, live.revision),
    consumedRevision: consumed.consumedRevision,
    consumedComponentIds: consumed.consumedComponentIds,
  };
}

/**
 * Reconciles a snapshot's open surfaces with the live state, where `before` is the
 * live list when the read began and `closedIds` the instances seen closing live; an
 * unknown (undefined) snapshot or `before` changes nothing it can't vouch for. The
 * snapshot recovers what live events missed: surfaces created, closed or submitted.
 * Live events during the read still win: a surface created then stays open, one
 * closed then stays closed.
 */
export function reconcileOpenSurfaces(
  snapshot: readonly OpenSurface[] | undefined,
  before: readonly OpenSurface[] | undefined,
  live: OpenSurface[],
  closedIds: readonly string[] = [],
): OpenSurface[] {
  if (snapshot === undefined || (snapshot.length === 0 && live.length === 0)) return live;
  const liveById = new Map(live.map((entry) => [entry.instanceId, entry]));
  const beforeIds = new Set(before?.map((entry) => entry.instanceId));
  const snapshotIds = new Set(snapshot.map((entry) => entry.instanceId));
  const reconciled: OpenSurface[] = [];
  for (const entry of snapshot) {
    if (closedIds.includes(entry.instanceId)) continue;
    const current = liveById.get(entry.instanceId);
    if (!current) {
      if (!beforeIds.has(entry.instanceId)) reconciled.push(entry);
      continue;
    }
    const merged = mergeOpenSurface(entry, current);
    reconciled.push(JSON.stringify(merged) === JSON.stringify(current) ? current : merged);
  }
  for (const entry of live) {
    if (!snapshotIds.has(entry.instanceId) && !beforeIds.has(entry.instanceId)) {
      reconciled.push(entry);
    }
  }
  // An unchanged list keeps its identity, so a periodic reconcile re-renders nothing.
  const unchanged =
    reconciled.length === live.length && reconciled.every((entry, at) => entry === live[at]);
  return unchanged ? live : reconciled;
}

/** A conversation's mutation index plus the blocks and items already fed into it. */
export interface A2uiSessionIndex {
  readonly index: A2uiSurfaceIndex;
  readonly seen: WeakSet<object>;
  /** The inputs last fed in, so a read with the same arrays skips the scan. */
  lastBlocks: readonly AnyBlock[] | null;
  lastFetched: readonly A2uiSurfaceMutationItem[] | null;
}

export function createA2uiSessionIndex(): A2uiSessionIndex {
  return {
    index: new A2uiSurfaceIndex(),
    seen: new WeakSet(),
    lastBlocks: null,
    lastFetched: null,
  };
}

/**
 * The conversation's mutation index, fed from its transcript blocks and any
 * mutations fetched for out-of-window surfaces. The index object is stable for
 * the conversation and only grows, so history pages, live frames and fetches
 * merge by revision whatever order they arrive in.
 */
export function a2uiSurfaceIndexFor(state: {
  a2uiIndex: A2uiSessionIndex;
  blocks: readonly AnyBlock[];
  a2uiFetchedMutations: readonly A2uiSurfaceMutationItem[];
}): A2uiSurfaceIndex {
  const session = state.a2uiIndex;
  const { index, seen } = session;
  if (session.lastBlocks === state.blocks && session.lastFetched === state.a2uiFetchedMutations) {
    return index;
  }
  session.lastBlocks = state.blocks;
  session.lastFetched = state.a2uiFetchedMutations;
  for (const block of state.blocks) {
    if (block.type !== "a2ui_surface" || seen.has(block)) continue;
    seen.add(block);
    index.add(block.item);
  }
  for (const item of state.a2uiFetchedMutations) {
    if (seen.has(item)) continue;
    seen.add(item);
    index.add(item);
  }
  return index;
}
