import { useEffect, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Spinner } from "@/components/ui/spinner";
import { retryRateLimitedConversationLoads } from "@/store/chatStore";
import {
  isPageRateLimited,
  rateLimitRemainingMs,
  subscribePageRateLimit,
} from "@/lib/throttleWindow";

export const RATE_LIMIT_MESSAGE = "Too many requests right now.";

/** Say the server is rate limiting the page, then refresh what failed once a request gets through. */
export function RateLimitBanner() {
  const queryClient = useQueryClient();
  const [rateLimited, setRateLimited] = useState(isPageRateLimited);
  const [, setSecond] = useState(0);

  useEffect(
    () =>
      subscribePageRateLimit((limited) => {
        setRateLimited(limited);
        if (limited) return;
        // Reads that succeeded or recovered on their own need no extra request.
        void queryClient.invalidateQueries({
          predicate: (query) => query.state.status === "error" || query.state.fetchFailureCount > 0,
        });
        retryRateLimitedConversationLoads();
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
