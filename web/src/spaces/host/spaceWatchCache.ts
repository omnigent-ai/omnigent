// Keeps the first page each watch of a space read, so a frame created again for the same
// space in the same context (the viewer left its tab or session and came back) can show it at
// once while its own reads run. Lives in the host: the frame is opaque-origin and destroyed.
import type { SpaceCachedRead } from "../sdk/spaceProtocol";
import { serializedByteLength } from "../sdk/spaceProtocol";

export const SPACE_WATCH_CACHE_TTL_MS = 30 * 60 * 1000;
export const SPACE_WATCH_CACHE_MAX_ENTRIES_PER_SPACE = 50;
export const SPACE_WATCH_CACHE_MAX_BYTES = 4 * 1024 * 1024;
/** What one init message carries of the kept pages, so a frame starts without a large copy. */
export const SPACE_CACHED_READS_MAX_BYTES = 256 * 1024;

/** Everything a cached read must match: another value in any field is a different context. */
export interface SpaceWatchCacheContext {
  /** The server the app talks to. */
  origin: string;
  viewerId: string;
  appId: string;
  revisionId: string;
  capabilities: readonly string[];
  permissions: { writeData: boolean; writeOwnData?: boolean; publish: boolean };
  /** The session the frame is bound to, or null for the viewer's own space session. */
  sessionId: string | null;
}

export interface SpaceWatchCacheLimits {
  ttlMs: number;
  maxEntriesPerSpace: number;
  maxBytes: number;
}

interface Entry {
  spaceKey: string;
  contextKey: string;
  read: SpaceCachedRead;
  bytes: number;
  storedAt: number;
  /** Order of storing, so a request can tell data kept before it began from newer data. */
  sequence: number;
}

function spaceKeyOf(context: SpaceWatchCacheContext): string {
  return JSON.stringify([context.origin, context.viewerId, context.appId]);
}

function contextKeyOf(context: SpaceWatchCacheContext): string {
  return JSON.stringify([
    context.origin,
    context.viewerId,
    context.appId,
    context.revisionId,
    [...context.capabilities].sort(),
    [
      context.permissions.writeData,
      context.permissions.writeOwnData ?? null,
      context.permissions.publish,
    ],
    context.sessionId,
  ]);
}

function paramsKeyOf(method: string, params: Record<string, unknown>): string {
  return JSON.stringify([
    method,
    Object.keys(params)
      .sort()
      .map((key) => [key, params[key]]),
  ]);
}

export interface SpaceWatchCache {
  /**
   * The reads kept for this exact context, still within their lifetime, least recent first. With
   * `budgetBytes`, the most recent ones that fit together; it stops at the first that would not.
   */
  readsFor: (context: SpaceWatchCacheContext, budgetBytes?: number) => SpaceCachedRead[];
  /** Starts a read: pass the token to `store`, which drops it if the space changed meanwhile. */
  begin: (context: SpaceWatchCacheContext) => string;
  /** Keeps a read, stamped with the time it was stored; a page with no items is not kept. */
  store: (
    context: SpaceWatchCacheContext,
    read: Omit<SpaceCachedRead, "readAt" | "expiresAt">,
    token: string,
  ) => void;
  /**
   * Forgets one read, for example after its fresh read failed. With the token of the request
   * that ended, it forgets only what was stored before that request began.
   */
  drop: (
    context: SpaceWatchCacheContext,
    read: Pick<SpaceCachedRead, "method" | "params">,
    token?: string,
  ) => void;
  /** Forgets everything kept for this space and viewer, in every context. */
  invalidateSpace: (context: SpaceWatchCacheContext) => void;
  clear: () => void;
  size: () => { entries: number; bytes: number };
}

export function createSpaceWatchCache(
  limits: Partial<SpaceWatchCacheLimits> = {},
  now: () => number = Date.now,
): SpaceWatchCache {
  const { ttlMs, maxEntriesPerSpace, maxBytes } = {
    ttlMs: SPACE_WATCH_CACHE_TTL_MS,
    maxEntriesPerSpace: SPACE_WATCH_CACHE_MAX_ENTRIES_PER_SPACE,
    maxBytes: SPACE_WATCH_CACHE_MAX_BYTES,
    ...limits,
  };
  // Map order is recency: the first entry is the least recently used.
  const entries = new Map<string, Entry>();
  const generations = new Map<string, number>();
  let epoch = 0;
  let sequence = 0;
  let totalBytes = 0;

  const fullKey = (
    context: SpaceWatchCacheContext,
    method: string,
    params: Record<string, unknown>,
  ) => `${contextKeyOf(context)}\u0000${paramsKeyOf(method, params)}`;

  function remove(key: string): void {
    const entry = entries.get(key);
    if (entry) {
      totalBytes -= entry.bytes;
      entries.delete(key);
    }
  }

  function expired(entry: Entry): boolean {
    return now() - entry.storedAt >= ttlMs;
  }

  function evict(spaceKey: string): void {
    let ofSpace = [...entries].filter(([, entry]) => entry.spaceKey === spaceKey);
    while (ofSpace.length > maxEntriesPerSpace) {
      remove(ofSpace[0][0]);
      ofSpace = ofSpace.slice(1);
    }
    while (totalBytes > maxBytes && entries.size > 0) {
      remove(entries.keys().next().value as string);
    }
  }

  return {
    readsFor(context, budgetBytes = Number.POSITIVE_INFINITY) {
      const contextKey = contextKeyOf(context);
      const matches: [string, Entry][] = [];
      for (const [key, entry] of [...entries]) {
        if (entry.contextKey !== contextKey) continue;
        if (expired(entry)) {
          remove(key);
          continue;
        }
        matches.push([key, entry]);
      }
      const chosen: [string, Entry][] = [];
      let bytes = 0;
      for (const match of matches.reverse()) {
        if (bytes + match[1].bytes > budgetBytes) break;
        bytes += match[1].bytes;
        chosen.push(match);
      }
      chosen.reverse();
      for (const [key, entry] of chosen) {
        // Reading it counts as use.
        entries.delete(key);
        entries.set(key, entry);
      }
      return chosen.map(([, entry]) => entry.read);
    },
    begin(context) {
      return `${epoch}:${generations.get(spaceKeyOf(context)) ?? 0}:${sequence}`;
    },
    store(context, read, token) {
      const spaceKey = spaceKeyOf(context);
      if (!token.startsWith(`${epoch}:${generations.get(spaceKey) ?? 0}:`)) return;
      const key = fullKey(context, read.method, read.params);
      remove(key);
      // An empty page is never served: space code may create defaults when it sees one.
      if (read.result.items.length === 0) return;
      const stored = now();
      const stamped: SpaceCachedRead = {
        ...read,
        readAt: new Date(stored).toISOString(),
        expiresAt: new Date(stored + ttlMs).toISOString(),
      };
      const bytes = serializedByteLength(stamped);
      if (bytes === undefined || bytes > maxBytes) return;
      entries.set(key, {
        spaceKey,
        contextKey: contextKeyOf(context),
        read: stamped,
        bytes,
        storedAt: now(),
        sequence: (sequence += 1),
      });
      totalBytes += bytes;
      evict(spaceKey);
    },
    drop(context, read, token) {
      const key = fullKey(context, read.method, read.params);
      const beganAt = token === undefined ? Number.POSITIVE_INFINITY : Number(token.split(":")[2]);
      const entry = entries.get(key);
      if (entry && entry.sequence <= beganAt) remove(key);
    },
    invalidateSpace(context) {
      const spaceKey = spaceKeyOf(context);
      generations.set(spaceKey, (generations.get(spaceKey) ?? 0) + 1);
      for (const [key, entry] of [...entries]) {
        if (entry.spaceKey === spaceKey) remove(key);
      }
    },
    clear() {
      epoch += 1;
      entries.clear();
      totalBytes = 0;
    },
    size: () => ({ entries: entries.size, bytes: totalBytes }),
  };
}

/** The app-wide cache. A sign-out or server switch reloads the page, which empties it. */
export const spaceWatchCache = createSpaceWatchCache();
