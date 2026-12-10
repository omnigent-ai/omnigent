import { useEffect, useState } from "react";
import { type Query, type QueryClient, useQueryClient } from "@tanstack/react-query";
import { Spinner } from "@/components/ui/spinner";
import { retryRateLimitedConversationLoads } from "@/store/chatStore";
import { isRetryableRequestError } from "@/lib/queryRetry";
import {
  isPageRateLimited,
  RATE_LIMIT_BASE_MS,
  rateLimitRefusalCount,
  rateLimitRemainingMs,
  rateLimitWaitMs,
  subscribePageRateLimit,
} from "@/lib/throttleWindow";

export const RATE_LIMIT_MESSAGE = "Too many requests right now.";

/**
 * Read again, one at a time, what gave up during the limit, then reload rate-limited
 * conversations. Only reads still on screen whose failure a retry can fix are re-read.
 * It stops when one is refused with 429 again: one request that got through doesn't
 * mean the limit has lifted, and this way it costs one more at most. Any other failure
 * is that read's own and doesn't hold back the rest. Reads still retrying keep their
 * own paced schedule. Resolves true when a read or a conversation load was refused
 * with 429 again.
 */
async function refreshWhatFailed(queryClient: QueryClient): Promise<boolean> {
  const cache = queryClient.getQueryCache();
  const stillFailed = (query: Query): boolean =>
    cache.get(query.queryHash) === query &&
    query.isActive() &&
    query.state.status === "error" &&
    query.state.fetchStatus !== "fetching" &&
    isRetryableRequestError(query.state.error);
  for (const query of cache.findAll({ predicate: stillFailed })) {
    // While an earlier read was re-read, this one may have recovered, left the
    // screen or started a fetch of its own.
    if (!stillFailed(query)) continue;
    const refusalsBefore = rateLimitRefusalCount();
    try {
      // Sequential by design: stop at the first read the server refuses again.
      // eslint-disable-next-line no-await-in-loop
      await queryClient.fetchQuery({
        ...query.options,
        queryKey: query.queryKey,
        retry: false,
        staleTime: 0,
      });
    } catch {
      if (rateLimitRefusalCount() > refusalsBefore) return true;
    }
  }
  return retryRateLimitedConversationLoads();
}

/** Say the server is rate limiting the page, then refresh what failed once a request gets through. */
export function RateLimitBanner() {
  const queryClient = useQueryClient();
  const [rateLimited, setRateLimited] = useState(isPageRateLimited);
  const [, setSecond] = useState(0);

  useEffect(() => {
    let disposed = false;
    let againTimer: ReturnType<typeof setTimeout> | undefined;
    // A refresh stopped by a new 429 tries again after the page's growing wait: fewer
    // than three 429s in a row don't mark the page limited again, so no later lift may
    // come to refresh what is still failed. It stops once a refresh isn't refused, or
    // once the page is limited again and the next lift takes over.
    const refresh = (): void => {
      void refreshWhatFailed(queryClient).then((refusedAgain) => {
        if (!refusedAgain || disposed || isPageRateLimited()) return;
        clearTimeout(againTimer);
        againTimer = setTimeout(refresh, Math.max(rateLimitWaitMs(), RATE_LIMIT_BASE_MS));
      });
    };
    const unsubscribe = subscribePageRateLimit((limited) => {
      setRateLimited(limited);
      clearTimeout(againTimer);
      if (!limited) refresh();
    });
    return () => {
      disposed = true;
      clearTimeout(againTimer);
      unsubscribe();
    };
  }, [queryClient]);

  // Count down to the next retry; this only re-renders, it sends nothing.
  useEffect(() => {
    if (!rateLimited) return;
    const timer = setInterval(() => setSecond((second) => second + 1), 1_000);
    return () => clearInterval(timer);
  }, [rateLimited]);

  if (!rateLimited) return null;
  const seconds = Math.ceil(rateLimitRemainingMs() / 1_000);
  return (
    <div
      role="status"
      className="pointer-events-none fixed top-3 left-1/2 z-50 flex -translate-x-1/2 items-center gap-2 rounded-full border border-border bg-background px-4 py-2 text-sm shadow-md"
    >
      <Spinner aria-hidden className="size-3.5" />
      {RATE_LIMIT_MESSAGE} {seconds > 0 ? `Retrying in ${seconds} s.` : "Retrying…"}
    </div>
  );
}
