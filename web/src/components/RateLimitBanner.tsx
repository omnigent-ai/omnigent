import { useEffect, useState } from "react";
import { type Query, type QueryClient, useQueryClient } from "@tanstack/react-query";
import { Spinner } from "@/components/ui/spinner";
import { retryRateLimitedConversationLoads } from "@/store/chatStore";
import { isRetryableRequestError } from "@/lib/queryRetry";
import {
  clearPageRateLimited,
  isPageRateLimited,
  RATE_LIMIT_BASE_MS,
  rateLimitRefusalCount,
  rateLimitRemainingMs,
  runRateLimitRecoveries,
  subscribePageRateLimit,
  subscribeRateLimitRefusals,
} from "@/lib/throttleWindow";

export const RATE_LIMIT_MESSAGE = "Too many requests right now.";

/**
 * Read again, one at a time, what gave up during the limit, then reload rate-limited
 * conversations and the other reads registered for it. Only reads still on screen whose failure a retry can fix are re-read.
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
  return (await retryRateLimitedConversationLoads()) || runRateLimitRecoveries();
}

/** Say the server is rate limiting the page, then refresh what failed once a request gets through. */
export function RateLimitBanner() {
  const queryClient = useQueryClient();
  const [rateLimited, setRateLimited] = useState(isPageRateLimited);
  const [, setSecond] = useState(0);

  useEffect(() => {
    let disposed = false;
    let waitEndTimer: ReturnType<typeof setTimeout> | undefined;
    let running: Promise<boolean> | null = null;
    let askedDuringPass = false;
    let clearedByPass = false;
    // One recovery pass at a time. A lift or a wait's end during a pass joins it,
    // and a read that gave up after the pass looked gets one more look at the next wait's end.
    const pass = (): Promise<boolean> => {
      if (running !== null) {
        askedDuringPass = true;
        return running;
      }
      running = refreshWhatFailed(queryClient).finally(() => {
        running = null;
        if (!askedDuringPass || disposed) return;
        askedDuringPass = false;
        atWaitEnd();
      });
      return running;
    };
    // Every 429 (a pass's own included) waits for the page's wait to run out, then
    // re-reads what gave up: no success may come to lift the page, or it was never
    // marked limited. A pass with nothing failed sends nothing.
    const atWaitEnd = (): void => {
      clearTimeout(waitEndTimer);
      waitEndTimer = setTimeout(
        retryAtWaitEnd,
        Math.max(rateLimitRemainingMs(), RATE_LIMIT_BASE_MS),
      );
    };
    const retryAtWaitEnd = (): void => {
      if (disposed) return;
      if (rateLimitRemainingMs() > 0) return atWaitEnd();
      void pass().then((refusedAgain) => {
        if (disposed) return;
        if (refusedAgain) return atWaitEnd();
        if (!isPageRateLimited()) return;
        clearedByPass = true;
        clearPageRateLimited();
      });
    };
    const unsubscribe = subscribePageRateLimit((limited) => {
      setRateLimited(limited);
      if (limited) return atWaitEnd();
      // The pass that cleared it already re-read everything.
      if (clearedByPass) clearedByPass = false;
      else void pass();
    });
    const unsubscribeRefusals = subscribeRateLimitRefusals(atWaitEnd);
    if (isPageRateLimited() || rateLimitRemainingMs() > 0) atWaitEnd();
    return () => {
      disposed = true;
      clearTimeout(waitEndTimer);
      unsubscribe();
      unsubscribeRefusals();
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
