import type { Query, QueryClient } from "@tanstack/react-query";
import { ApiError } from "@/lib/apiError";
import { subscribeServerInfo, transientReadRetriesEnabled } from "@/lib/capabilities";
import {
  isTransientRequestError,
  QUERY_READ_BUDGET_RETRIES,
  queryRetryDelay,
  shouldRetryQuery,
} from "@/lib/queryRetry";
import { rateLimitWaitMs } from "@/lib/throttleWindow";

// Shortest gap between passes, so reads that come due together share one.
const MIN_PASS_GAP_MS = 1_000;

/**
 * Load again, by themselves, the reads on screen that gave up on a transient
 * failure (a gateway's 502, 503 or 504, a dropped connection), so a panel that
 * failed during an outage comes back once the server answers. Only with
 * `transient_read_retries` on.
 *
 * Each read that gave up waits its own backoff (the budget's 30 s cap, jittered),
 * or its Retry-After when longer, from its own failure. A pass then reads again,
 * oldest failure first and one at a time, the reads that are due, and ends at the
 * first that fails again or when the page is rate limited: during an outage that's
 * one request per pass for the whole page, and the next pass waits a whole backoff.
 * Passes stop once nothing on screen is failed that way. With the flag off (or its
 * server info still loading) nothing is scheduled: no timer, no cache scan. Turning
 * it off drops a pending pass; server info that turns it on starts one for the reads
 * that gave up meanwhile. Reads that failed for another reason (a 4xx, a 500) are
 * left to their own Retry.
 *
 * @param queryClient - The app's query client.
 * @returns Stop, for unmount.
 */
export function startTransientReadRecovery(queryClient: QueryClient): () => void {
  const cache = queryClient.getQueryCache();
  let timer: ReturnType<typeof setTimeout> | undefined;
  // When the pending pass comes, and whether it's a paced wait after a cut-short pass.
  let timerAt = 0;
  let timerPaced = false;
  let running = false;
  let stopped = false;

  // Only reads on the shared retry rule: a panel that sets its own `retry` (e.g. a
  // polled read with retries off) keeps its own schedule. Read from the panels'
  // observers, since a pass's own fetch replaces the query's options; the same
  // observer must be enabled and on the shared rule, so a disabled one can't
  // re-read a query whose only enabled panel opted out.
  const onSharedRule = (query: Query): boolean =>
    query.observers.some(({ options: { enabled, retry } }) => {
      const on = typeof enabled === "function" ? enabled(query) : enabled;
      return on !== false && retry === shouldRetryQuery;
    });
  const gaveUp = (query: Query): boolean =>
    cache.get(query.queryHash) === query &&
    onSharedRule(query) &&
    query.state.status === "error" &&
    query.state.fetchStatus !== "fetching" &&
    isTransientRequestError(query.state.error);
  // Oldest failure first: a read that just failed again goes to the back, so one
  // route that stays down can't hold back reads whose servers are back.
  const failedReads = (): Query[] =>
    cache
      .findAll({ predicate: gaveUp })
      .sort((a, b) => a.state.errorUpdatedAt - b.state.errorUpdatedAt);

  // When each read may be sent again.
  const readyAt = new WeakMap<Query, number>();
  // Each read waits its own backoff from its own failure, or its hint when longer.
  const noteFailure = (query: Query, error: unknown): void => {
    const hinted = error instanceof ApiError && error.retryAfterMs !== null;
    const hintMs = hinted ? queryRetryDelay(QUERY_READ_BUDGET_RETRIES, error) : 0;
    const backoffMs = queryRetryDelay(QUERY_READ_BUDGET_RETRIES, null);
    readyAt.set(query, Date.now() + Math.max(backoffMs, hintMs));
  };
  const isReady = (query: Query): boolean => (readyAt.get(query) ?? 0) <= Date.now();

  // `paced`: the last pass was cut short (a read failed again, the flag is off, the
  // page is rate limited), so the next waits a whole backoff, keeping it to one
  // request per pass; otherwise the next comes when the first read is due. A read
  // that comes due before a pending unpaced pass (one waiting out a long
  // Retry-After) moves that pass up; a paced wait is kept.
  const schedule = (paced: boolean): void => {
    if (stopped || running || !transientReadRetriesEnabled()) return;
    if (timer !== undefined && timerPaced) return;
    const reads = failedReads();
    if (reads.length === 0) return;
    const firstReady = Math.min(...reads.map((query) => readyAt.get(query) ?? 0));
    const floorMs = paced ? queryRetryDelay(QUERY_READ_BUDGET_RETRIES, null) : rateLimitWaitMs();
    const wait = Math.max(floorMs, firstReady - Date.now(), MIN_PASS_GAP_MS);
    if (timer !== undefined) {
      if (Date.now() + wait >= timerAt) return;
      clearTimeout(timer);
    }
    timerAt = Date.now() + wait;
    timerPaced = paced;
    timer = setTimeout(() => {
      timer = undefined;
      void pass();
    }, wait);
  };

  const pass = async (): Promise<void> => {
    if (stopped) return;
    let paced = true;
    // Turned off since this pass was scheduled: send nothing, and schedule nothing
    // until server info turns it on again.
    if (transientReadRetriesEnabled()) {
      running = true;
      paced = false;
      try {
        for (const query of failedReads()) {
          // Turned off, unmounted or rate limited while an earlier read was re-read:
          // send no more this pass.
          if (stopped || !transientReadRetriesEnabled() || rateLimitWaitMs() > 0) {
            paced = true;
            break;
          }
          // While an earlier read was re-read, this one may have recovered or left;
          // or its Retry-After hasn't passed yet.
          if (!gaveUp(query) || !isReady(query)) continue;
          try {
            // Sequential by design: stop at the first read that fails again.
            // eslint-disable-next-line no-await-in-loop
            await queryClient.fetchQuery({
              ...query.options,
              queryKey: query.queryKey,
              // custom-lint: disable-next=web-transient-retry -- this pass is the read's retry, paced by queryRetryDelay; one try per pass
              retry: false,
              staleTime: 0,
            });
          } catch (error) {
            // Any failure ends the pass; only a transient one keeps the read in recovery.
            if (isTransientRequestError(error)) noteFailure(query, error);
            paced = true;
            break;
          }
        }
      } finally {
        running = false;
      }
    }
    schedule(paced);
  };

  const unsubscribe = cache.subscribe((event) => {
    if (event.type !== "updated" || event.action.type !== "error") return;
    if (!gaveUp(event.query)) return;
    noteFailure(event.query, event.query.state.error);
    schedule(false);
  });
  // The flag is read from server info: drop a pending pass when it turns off, and
  // look for reads that gave up while it was off (or loading) when it turns on.
  const unsubscribeInfo = subscribeServerInfo(() => {
    if (transientReadRetriesEnabled()) {
      schedule(false);
    } else {
      clearTimeout(timer);
      timer = undefined;
    }
  });
  return () => {
    stopped = true;
    clearTimeout(timer);
    unsubscribe();
    unsubscribeInfo();
  };
}
