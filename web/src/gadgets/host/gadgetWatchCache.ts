// Keeps the first page each watch of a gadget read, so a frame created again for the same
// gadget in the same context (the viewer left its tab or session and came back) can show it at
// once while its own reads run. Lives in the host: the frame is opaque-origin and destroyed.
import type { GadgetCachedRead } from "../sdk/gadgetProtocol";
import { serializedByteLength } from "../sdk/gadgetProtocol";

export const GADGET_WATCH_CACHE_TTL_MS = 30 * 60 * 1000;
export const GADGET_WATCH_CACHE_MAX_ENTRIES_PER_GADGET = 50;
export const GADGET_WATCH_CACHE_MAX_BYTES = 4 * 1024 * 1024;
/** What one init message carries of the kept pages, so a frame starts without a large copy. */
export const GADGET_CACHED_READS_MAX_BYTES = 256 * 1024;

/** Everything a cached read must match: another value in any field is a different context. */
export interface GadgetWatchCacheContext {
  /** The server the app talks to. */
  origin: string;
  viewerId: string;
  appId: string;
  revisionId: string;
  capabilities: readonly string[];
  permissions: { writeData: boolean; writeOwnData?: boolean; publish: boolean };
  /** The session the frame is bound to, or null for the viewer's own gadget session. */
  sessionId: string | null;
}

export interface GadgetWatchCacheLimits {
  ttlMs: number;
  maxEntriesPerGadget: number;
  maxBytes: number;
}

interface Entry {
  gadgetKey: string;
  contextKey: string;
  read: GadgetCachedRead;
  bytes: number;
  storedAt: number;
  /** Order of storing, so a request can tell data kept before it began from newer data. */
  sequence: number;
}

function gadgetKeyOf(context: GadgetWatchCacheContext): string {
  return JSON.stringify([context.origin, context.viewerId, context.appId]);
}

function contextKeyOf(context: GadgetWatchCacheContext): string {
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

export interface GadgetWatchCache {
  /**
   * The reads kept for this exact context, still within their lifetime, least recent first. With
   * `budgetBytes`, the most recent ones that fit together; it stops at the first that would not.
   */
  readsFor: (context: GadgetWatchCacheContext, budgetBytes?: number) => GadgetCachedRead[];
  /** Starts a read: pass the token to `store`, which drops it if the gadget changed meanwhile. */
  begin: (context: GadgetWatchCacheContext) => string;
  /** Keeps a read, stamped with the time it was stored; a page with no items is not kept. */
  store: (
    context: GadgetWatchCacheContext,
    read: Omit<GadgetCachedRead, "readAt" | "expiresAt">,
    token: string,
  ) => void;
  /**
   * Forgets one read, for example after its fresh read failed. With the token of the request
   * that ended, it forgets only what was stored before that request began.
   */
  drop: (
    context: GadgetWatchCacheContext,
    read: Pick<GadgetCachedRead, "method" | "params">,
    token?: string,
  ) => void;
  /** Forgets everything kept for this gadget and viewer, in every context. */
  invalidateGadget: (context: GadgetWatchCacheContext) => void;
  clear: () => void;
  size: () => { entries: number; bytes: number };
}

export function createGadgetWatchCache(
  limits: Partial<GadgetWatchCacheLimits> = {},
  now: () => number = Date.now,
): GadgetWatchCache {
  const { ttlMs, maxEntriesPerGadget, maxBytes } = {
    ttlMs: GADGET_WATCH_CACHE_TTL_MS,
    maxEntriesPerGadget: GADGET_WATCH_CACHE_MAX_ENTRIES_PER_GADGET,
    maxBytes: GADGET_WATCH_CACHE_MAX_BYTES,
    ...limits,
  };
  // Map order is recency: the first entry is the least recently used.
  const entries = new Map<string, Entry>();
  const generations = new Map<string, number>();
  let epoch = 0;
  let sequence = 0;
  let totalBytes = 0;

  const fullKey = (
    context: GadgetWatchCacheContext,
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

  function evict(gadgetKey: string): void {
    let ofGadget = [...entries].filter(([, entry]) => entry.gadgetKey === gadgetKey);
    while (ofGadget.length > maxEntriesPerGadget) {
      remove(ofGadget[0][0]);
      ofGadget = ofGadget.slice(1);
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
      return `${epoch}:${generations.get(gadgetKeyOf(context)) ?? 0}:${sequence}`;
    },
    store(context, read, token) {
      const gadgetKey = gadgetKeyOf(context);
      if (!token.startsWith(`${epoch}:${generations.get(gadgetKey) ?? 0}:`)) return;
      const key = fullKey(context, read.method, read.params);
      remove(key);
      // An empty page is never served: gadget code may create defaults when it sees one.
      if (read.result.items.length === 0) return;
      const stored = now();
      const stamped: GadgetCachedRead = {
        ...read,
        readAt: new Date(stored).toISOString(),
        expiresAt: new Date(stored + ttlMs).toISOString(),
      };
      const bytes = serializedByteLength(stamped);
      if (bytes === undefined || bytes > maxBytes) return;
      entries.set(key, {
        gadgetKey,
        contextKey: contextKeyOf(context),
        read: stamped,
        bytes,
        storedAt: now(),
        sequence: (sequence += 1),
      });
      totalBytes += bytes;
      evict(gadgetKey);
    },
    drop(context, read, token) {
      const key = fullKey(context, read.method, read.params);
      const beganAt = token === undefined ? Number.POSITIVE_INFINITY : Number(token.split(":")[2]);
      const entry = entries.get(key);
      if (entry && entry.sequence <= beganAt) remove(key);
    },
    invalidateGadget(context) {
      const gadgetKey = gadgetKeyOf(context);
      generations.set(gadgetKey, (generations.get(gadgetKey) ?? 0) + 1);
      for (const [key, entry] of [...entries]) {
        if (entry.gadgetKey === gadgetKey) remove(key);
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
export const gadgetWatchCache = createGadgetWatchCache();
