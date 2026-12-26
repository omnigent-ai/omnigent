// Shared tools for the standing UI and async lifecycle invariant suite.
// See README.md in this directory for how to add a contract.

import { QueryClient } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

/** A promise the test settles by hand, so async ordering is chosen, not raced. */
export interface Deferred<T> {
  promise: Promise<T>;
  resolve: (value: T) => void;
  reject: (reason?: unknown) => void;
  /** True once `resolve` or `reject` ran. */
  readonly settled: boolean;
}

/** Create a barrier that parks async work until the test releases it. */
export function createDeferred<T = void>(): Deferred<T> {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  let settled = false;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  // A barrier rejected after its consumer went away must not fail the run as unhandled.
  promise.catch(() => {});
  return {
    promise,
    resolve: (value) => {
      settled = true;
      resolve(value);
    },
    reject: (reason) => {
      settled = true;
      reject(reason);
    },
    get settled() {
      return settled;
    },
  };
}

/**
 * Let queued microtasks and short timers run, `turns` times over. Under fake
 * timers it advances the fake clock a millisecond per turn instead of waiting.
 */
export async function flushAsync(turns = 3): Promise<void> {
  /* oxlint-disable no-await-in-loop */
  for (let i = 0; i < turns; i += 1) {
    if (vi.isFakeTimers()) {
      await vi.advanceTimersByTimeAsync(1);
    } else {
      await new Promise<void>((resolve) => {
        setTimeout(resolve, 0);
      });
    }
  }
  /* oxlint-enable no-await-in-loop */
}

type MediaListener = (event: MediaQueryListEvent) => void;

interface TrackedQuery {
  list: MediaQueryList;
  matches: boolean;
  listeners: Set<MediaListener>;
}

export interface ControllableViewport {
  /** Current viewport width in CSS pixels. */
  readonly width: number;
  /** Resize the viewport and fire `change` on every query whose result flipped. */
  setWidth: (widthPx: number) => void;
  /** `change` listeners still attached, across every query; zero after a clean unmount. */
  listenerCount: () => number;
  /** Put back the `matchMedia` and `innerWidth` that were installed before. */
  restore: () => void;
}

const WIDTH_CONDITION = /\(\s*(min|max)-width\s*:\s*([\d.]+)px\s*\)/g;

/** Evaluate the `min-width` / `max-width` px conditions of a query; anything else never matches. */
function matchesWidth(query: string, widthPx: number): boolean {
  const conditions = [...query.matchAll(WIDTH_CONDITION)];
  if (conditions.length === 0) return false;
  return conditions.every(([, bound, value]) =>
    bound === "min" ? widthPx >= Number(value) : widthPx <= Number(value),
  );
}

/**
 * Replace `window.matchMedia` with one that answers from a width the test sets.
 * Components then run their real breakpoint hooks instead of a mocked boolean.
 * Wrap `setWidth` in `act` when a mounted component listens.
 */
export function installControllableViewport(initialWidthPx: number): ControllableViewport {
  const previousMatchMedia = Object.getOwnPropertyDescriptor(window, "matchMedia");
  const previousInnerWidth = Object.getOwnPropertyDescriptor(window, "innerWidth");
  const tracked = new Map<string, TrackedQuery>();
  let width = initialWidthPx;

  const setInnerWidth = (value: number) => {
    Object.defineProperty(window, "innerWidth", { configurable: true, writable: true, value });
  };

  // One list per query string, like a browser's, so a listener added on one
  // call is removed through the list a later call returns.
  const matchMedia = (query: string): MediaQueryList => {
    const existing = tracked.get(query);
    if (existing) return existing.list;
    const entry: TrackedQuery = {
      matches: matchesWidth(query, width),
      listeners: new Set(),
      list: undefined as unknown as MediaQueryList,
    };
    const add = (listener: MediaListener | null) => {
      if (listener) entry.listeners.add(listener);
    };
    const remove = (listener: MediaListener | null) => {
      if (listener) entry.listeners.delete(listener);
    };
    entry.list = {
      get matches() {
        return entry.matches;
      },
      media: query,
      onchange: null,
      addListener: add,
      removeListener: remove,
      addEventListener: (type: string, listener: MediaListener | null) => {
        if (type === "change") add(listener);
      },
      removeEventListener: (type: string, listener: MediaListener | null) => {
        if (type === "change") remove(listener);
      },
      dispatchEvent: () => false,
    } as unknown as MediaQueryList;
    tracked.set(query, entry);
    return entry.list;
  };

  Object.defineProperty(window, "matchMedia", {
    configurable: true,
    writable: true,
    value: matchMedia,
  });
  setInnerWidth(width);

  return {
    get width() {
      return width;
    },
    setWidth(widthPx) {
      width = widthPx;
      setInnerWidth(widthPx);
      // Flip every query first, so a listener reading another query sees the new width.
      const flipped: TrackedQuery[] = [];
      for (const [query, entry] of tracked) {
        const next = matchesWidth(query, widthPx);
        if (next === entry.matches) continue;
        entry.matches = next;
        flipped.push(entry);
      }
      for (const entry of flipped) {
        const event = { matches: entry.matches, media: entry.list.media } as MediaQueryListEvent;
        for (const listener of entry.listeners) listener(event);
      }
    },
    listenerCount: () =>
      [...tracked.values()].reduce((sum, entry) => sum + entry.listeners.size, 0),
    restore() {
      if (previousMatchMedia) Object.defineProperty(window, "matchMedia", previousMatchMedia);
      if (previousInnerWidth) Object.defineProperty(window, "innerWidth", previousInnerWidth);
      tracked.clear();
    },
  };
}

/**
 * A QueryClient with no retries and no shared cache lifetime, so one test's
 * requests and cached rows never reach the next. Pass `gcTime` to keep rows a
 * test seeds without an observer.
 */
export function createInvariantQueryClient(options: { gcTime?: number } = {}): QueryClient {
  return new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: options.gcTime ?? 0 },
      mutations: { retry: false },
    },
  });
}

export type SettleOutcome = "resolve" | "reject";

/** What `mount` hands back: how to take the subject down. */
export interface MountedSubject {
  unmount: () => void;
}

/**
 * One stateful component or hook with async work, described well enough to
 * check that it unmounts cleanly while that work is still in flight.
 */
export interface LifecycleContract {
  /** Mount the subject with its async work started and parked (see `createDeferred`). */
  mount: () => MountedSubject | Promise<MountedSubject>;
  /** Settle the parked work the given way. Called after unmount. */
  settle: (outcome: SettleOutcome) => void | Promise<void>;
  /**
   * A running count of the subject's side effects: store writes, requests,
   * cache updates. It must not grow once the subject is unmounted.
   */
  activity?: () => number;
  /** Outcomes to check; both by default. */
  outcomes?: readonly SettleOutcome[];
  /** Extra checks once the work settled, such as what a later mount sees. */
  verify?: (outcome: SettleOutcome) => void | Promise<void>;
}

/**
 * Register the unmount-safety cases for one contract: the subject is mounted,
 * unmounted with its async work in flight, and the work then settles. Nothing
 * may throw, log an error, or act after unmount.
 */
export function describeUnmountSafeAsync(name: string, contract: LifecycleContract): void {
  describe(`${name} unmounts cleanly during in-flight async work`, () => {
    let consoleError: ReturnType<typeof vi.spyOn>;
    let uncaught: unknown[];
    const onError = (event: ErrorEvent) => {
      uncaught.push(event.error ?? event.message);
    };

    beforeEach(() => {
      uncaught = [];
      consoleError = vi.spyOn(console, "error").mockImplementation(() => {});
      window.addEventListener("error", onError);
    });
    afterEach(() => {
      window.removeEventListener("error", onError);
      consoleError.mockRestore();
    });

    it.each(contract.outcomes ?? (["resolve", "reject"] as const))(
      "when the work %ss after unmount",
      async (outcome) => {
        const mounted = await contract.mount();
        await flushAsync(1);
        mounted.unmount();
        const before = contract.activity?.() ?? 0;

        await contract.settle(outcome);
        await flushAsync();

        expect(uncaught).toEqual([]);
        expect(consoleError.mock.calls).toEqual([]);
        expect(contract.activity?.() ?? 0).toBe(before);
        await contract.verify?.(outcome);
      },
    );
  });
}
