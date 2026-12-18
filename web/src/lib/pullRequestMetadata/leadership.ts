// Which tab sends the catalog's calls: one leader per namespace, chosen with Web Locks, so the
// per-reader cap holds across every tab of the browser. Other tabs forward their due keys.

import type { PullRequestMetadataStore } from "./store";

/** A lock a tab holds while it leads; `release` gives it up. */
export type ReleaseLock = () => void;

export interface LeaderLocks {
  /** The lock named `name` if no tab holds it, without waiting; null if another tab does. */
  tryAcquire: (name: string) => Promise<ReleaseLock | null>;
}

/** The browser's Web Locks, or null where it has none. */
export function webLocks(): LeaderLocks | null {
  if (typeof navigator === "undefined" || typeof navigator.locks?.request !== "function")
    return null;
  return {
    tryAcquire: (name) =>
      new Promise((granted) => {
        void navigator.locks
          .request(name, { ifAvailable: true }, (lock) => {
            if (!lock) {
              granted(null);
              return undefined;
            }
            // Held until released: the promise the callback returns keeps the lock.
            return new Promise<void>((release) => {
              granted(() => release());
            });
          })
          .catch(() => granted(null));
      }),
  };
}

/** The part of `BroadcastChannel` the scheduler uses. */
export interface SchedulerChannel {
  postMessage: (message: unknown) => void;
  onmessage: ((event: { data: unknown }) => void) | null;
  close: () => void;
}

export type ChannelFactory = (name: string) => SchedulerChannel | null;

export const browserChannel: ChannelFactory = (name) => {
  if (typeof BroadcastChannel === "undefined") return null;
  const channel = new BroadcastChannel(name);
  const scheduler: SchedulerChannel = {
    onmessage: null,
    postMessage: (message) => channel.postMessage(message),
    close: () => channel.close(),
  };
  channel.onmessage = (event) => scheduler.onmessage?.({ data: event.data });
  return scheduler;
};

/** Counts calls per reader key over the last minute, recording each one when it's sent. */
export interface RateWindow {
  /** Whether a call for `readerKey` may go now; if so, it's counted. */
  reserve: (readerKey: string, now: number) => Promise<boolean>;
}

export const RATE_WINDOW_MS = 60_000;

/** A window this tab alone counts. */
export function memoryRateWindow(perMinute: number): RateWindow {
  const sent = new Map<string, number[]>();
  return {
    reserve: async (readerKey, now) => {
      const recent = (sent.get(readerKey) ?? []).filter((time) => now - time < RATE_WINDOW_MS);
      if (recent.length >= perMinute) {
        sent.set(readerKey, recent);
        return false;
      }
      sent.set(readerKey, [...recent, now]);
      return true;
    },
  };
}

/**
 * A window kept in the namespace's IndexedDB record, written in a transaction before each
 * call goes, so every tab, and a leader taking over, counts the same calls.
 */
export function storeRateWindow(store: PullRequestMetadataStore, perMinute: number): RateWindow {
  return {
    reserve: (readerKey, now) =>
      store.reserveCall(readerKey, now, perMinute, RATE_WINDOW_MS).catch(() => false),
  };
}
