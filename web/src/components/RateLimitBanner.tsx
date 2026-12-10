import { useEffect, useState } from "react";
import { type QueryClient, useQueryClient } from "@tanstack/react-query";
import { Spinner } from "@/components/ui/spinner";
import { retryRateLimitedConversationLoads } from "@/store/chatStore";
import { isRetryableRequestError } from "@/lib/queryRetry";
import {
  isPageRateLimited,
  rateLimitRefusalCount,
  rateLimitRemainingMs,
  subscribePageRateLimit,
} from "@/lib/throttleWindow";

export const RATE_LIMIT_MESSAGE = "Too many requests right now.";

/**
 * Read again, one at a time, what gave up during the limit, then reload rate-limited
 * conversations. Only reads still on screen whose failure a retry can fix are re-read.
 * It stops when one is refused with 429 again: one request that got through doesn't
 * mean the limit has lifted, and this way it costs one more at most. Any other failure
 * is that read's own and doesn't hold back the rest. Reads still retrying keep their
 * own paced schedule.
 */
async function refreshWhatFailed(queryClient: QueryClient): Promise<void> {
  const failed = queryClient.getQueryCache().findAll({
    type: "active",
    predicate: (query) =>
      query.state.status === "error" && isRetryableRequestError(query.state.error),
  });
  for (const query of failed) {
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
      if (rateLimitRefusalCount() > refusalsBefore) return;
    }
  }
  retryRateLimitedConversationLoads();
}

/** Say the server is rate limiting the page, then refresh what failed once a request gets through. */
export function RateLimitBanner() {
  const queryClient = useQueryClient();
  const [rateLimited, setRateLimited] = useState(isPageRateLimited);
  const [, setSecond] = useState(0);

  useEffect(
    () =>
      subscribePageRateLimit((limited) => {
        setRateLimited(limited);
        if (!limited) void refreshWhatFailed(queryClient);
      }),
    [queryClient],
  );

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
