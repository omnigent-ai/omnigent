/**
 * The app's QueryClient, tuned so a slow server isn't flooded.
 *
 * - A refresh never cancels a fetch already under way: the in-flight answer is
 *   kept, and the query fetches once more when it arrives, so the newest state
 *   still shows.
 * - A poll waits longer while its answers are slow or failing.
 * - A poll catches up when its tab is shown again (polls already pause while hidden).
 */
import {
  type DefaultError,
  type DefaultedQueryObserverOptions,
  type Query,
  QueryClient,
  type QueryClientConfig,
  type QueryKey,
  type QueryObserverOptions,
  type RefetchOptions,
  type RefetchQueryFilters,
} from "@tanstack/react-query";

/** A poll waits at least this many times as long as its last answer took. */
export const SLOW_POLL_FACTOR = 2;
/** The longest a poll is stretched for slow answers. */
export const MAX_SLOW_POLL_MS = 120_000;
/** The longest a poll is stretched while its fetches keep failing. */
export const MAX_FAILING_POLL_MS = 300_000;

/** How the last fetches of one query went. */
export interface FetchPace {
  /** When the fetch under way started, in ms; `null` when none is. */
  startedAt: number | null;
  /** How long the last finished fetch took, in ms. */
  lastDurationMs: number;
  /** Fetches that failed in a row. */
  failures: number;
}

/**
 * The interval a poll waits next: its own, stretched while answers are slow
 * (at least {@link SLOW_POLL_FACTOR} times the last one) or failing (doubling).
 */
export function politePollInterval(intervalMs: number, pace: FetchPace | undefined): number {
  if (pace === undefined) return intervalMs;
  let next = Math.max(
    intervalMs,
    Math.min(pace.lastDurationMs * SLOW_POLL_FACTOR, Math.max(intervalMs, MAX_SLOW_POLL_MS)),
  );
  if (pace.failures > 0) {
    const failing = Math.min(
      intervalMs * 2 ** pace.failures,
      Math.max(intervalMs, MAX_FAILING_POLL_MS),
    );
    next = Math.max(next, failing);
  }
  return next;
}

type AnyQuery = Query<unknown, DefaultError, unknown, QueryKey>;

export class AppQueryClient extends QueryClient {
  readonly #pace = new WeakMap<AnyQuery, FetchPace>();
  /** Queries owed one more fetch after the one under way. */
  readonly #owed = new WeakSet<AnyQuery>();

  constructor(config?: QueryClientConfig) {
    super(config);
    this.getQueryCache().subscribe((event) => {
      if (event.type !== "updated") return;
      const query = event.query as AnyQuery;
      const { action } = event;
      if (action.type === "fetch") {
        this.#paceOf(query).startedAt = Date.now();
        return;
      }
      if (action.type === "success" && action.manual) return;
      if (action.type !== "success" && action.type !== "error" && action.type !== "setState") {
        return;
      }
      const pace = this.#paceOf(query);
      if (pace.startedAt !== null) {
        pace.lastDurationMs = Date.now() - pace.startedAt;
        pace.startedAt = null;
        if (action.type === "success") pace.failures = 0;
        if (action.type === "error") pace.failures += 1;
      }
      if (query.state.fetchStatus === "idle" && this.#owed.has(query)) {
        this.#owed.delete(query);
        // After the cache update finishes; only for a query something still shows.
        queueMicrotask(() => {
          if (query.isActive() && !query.isDisabled()) {
            void query.fetch(undefined, { cancelRefetch: false }).catch(() => undefined);
          }
        });
      }
    });
  }

  #paceOf(query: AnyQuery): FetchPace {
    let pace = this.#pace.get(query);
    if (pace === undefined) {
      pace = { startedAt: null, lastDurationMs: 0, failures: 0 };
      this.#pace.set(query, pace);
    }
    return pace;
  }

  /**
   * Refetch without cancelling a fetch under way: such a query is fetched once
   * more after its answer arrives. An explicit `cancelRefetch` is honoured.
   */
  override refetchQueries<TTaggedQueryKey extends QueryKey = QueryKey>(
    filters?: RefetchQueryFilters<TTaggedQueryKey>,
    options?: RefetchOptions,
  ): Promise<void> {
    if (options?.cancelRefetch !== undefined) return super.refetchQueries(filters, options);
    for (const query of this.getQueryCache().findAll(filters)) {
      // The same queries the refetch itself skips are owed nothing.
      if (query.state.fetchStatus === "fetching" && !query.isDisabled() && !query.isStatic()) {
        this.#owed.add(query as AnyQuery);
      }
    }
    return super.refetchQueries(filters, { ...options, cancelRefetch: false });
  }

  override defaultQueryOptions<
    TQueryFnData = unknown,
    TError = DefaultError,
    TData = TQueryFnData,
    TQueryData = TQueryFnData,
    TQueryKey extends QueryKey = QueryKey,
    TPageParam = never,
  >(
    options:
      | QueryObserverOptions<TQueryFnData, TError, TData, TQueryData, TQueryKey, TPageParam>
      | DefaultedQueryObserverOptions<TQueryFnData, TError, TData, TQueryData, TQueryKey>,
  ): DefaultedQueryObserverOptions<TQueryFnData, TError, TData, TQueryData, TQueryKey> {
    const defaulted = super.defaultQueryOptions(options);
    // Options already defaulted come back as they are, already wrapped.
    if (defaulted === options) return defaulted;
    const interval = defaulted.refetchInterval;
    if (interval === undefined || interval === false) return defaulted;
    defaulted.refetchInterval = (query) => {
      const base = typeof interval === "function" ? interval(query) : interval;
      if (typeof base !== "number" || base <= 0) return base;
      return politePollInterval(base, this.#pace.get(query as unknown as AnyQuery));
    };
    if (options.refetchOnWindowFocus === undefined) {
      // A poll paused in a hidden tab catches up as soon as the tab shows, if stale.
      defaulted.refetchOnWindowFocus = true;
    }
    return defaulted;
  }
}
