import type { Query, QueryClient } from "@tanstack/react-query";
import { transientReadRetriesEnabled } from "@/lib/capabilities";
import {
  isTransientRequestError,
  QUERY_READ_BUDGET_RETRIES,
  queryRetryDelay,
} from "@/lib/queryRetry";

/**
 * Load again, by themselves, the reads on screen that gave up on a transient
 * failure (a gateway's 502, 503 or 504, a dropped connection), so a panel that
 * failed during an outage comes back once the server answers. Only with
 * `transient_read_retries` on.
 *
 * A pass waits the read budget's longest backoff (30 s, jittered) after the read
 * gave up, then reads again what is still failed, one at a time, and stops at
 * the first that fails again: during an outage that's one request per pass for
 * the whole page. Passes stop once nothing on screen is failed that way. Reads
 * that failed for another reason (a 4xx, a 500) are left to their own Retry.
 *
 * @param queryClient - The app's query client.
 * @returns Stop, for unmount.
 */
export function startTransientReadRecovery(queryClient: QueryClient): () => void {
  const cache = queryClient.getQueryCache();
  let timer: ReturnType<typeof setTimeout> | undefined;
  let running = false;
  let stopped = false;

  const gaveUp = (query: Query): boolean =>
    cache.get(query.queryHash) === query &&
    query.isActive() &&
    query.state.status === "error" &&
    query.state.fetchStatus !== "fetching" &&
    isTransientRequestError(query.state.error);

  const schedule = (): void => {
    if (stopped || running || timer !== undefined) return;
    // The read's own retries reached the budget's last step; carry on at its cap.
    timer = setTimeout(
      () => {
        timer = undefined;
        void pass();
      },
      queryRetryDelay(QUERY_READ_BUDGET_RETRIES, null),
    );
  };

  const pass = async (): Promise<void> => {
    if (stopped || !transientReadRetriesEnabled()) return;
    running = true;
    try {
      for (const query of cache.findAll({ predicate: gaveUp })) {
        // While an earlier read was re-read, this one may have recovered or left.
        if (!gaveUp(query)) continue;
        try {
          // Sequential by design: stop at the first read that fails again.
          // eslint-disable-next-line no-await-in-loop
          await queryClient.fetchQuery({
            ...query.options,
            queryKey: query.queryKey,
            retry: false,
            staleTime: 0,
          });
        } catch (error) {
          if (isTransientRequestError(error)) break;
        }
      }
    } finally {
      running = false;
    }
    if (cache.findAll({ predicate: gaveUp }).length > 0) schedule();
  };

  const unsubscribe = cache.subscribe((event) => {
    if (event.type !== "updated" || event.action.type !== "error") return;
    if (gaveUp(event.query) && transientReadRetriesEnabled()) schedule();
  });
  return () => {
    stopped = true;
    clearTimeout(timer);
    unsubscribe();
  };
}
