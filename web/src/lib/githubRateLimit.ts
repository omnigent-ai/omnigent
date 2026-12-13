// While GitHub rate limits the session's host, the page says so instead of a sign-in error.

import { githubReadBudgetEnabled } from "@/lib/capabilities";
import type {
  PullRequestInfo,
  PullRequestRateLimit,
} from "@/newPullRequestPage/hooks/usePullRequests";

/** The rate limit an info read reports, until its stated end and while the flag is on; else null. */
export function activeRateLimit(
  info: Pick<PullRequestInfo, "rate_limited"> | undefined,
  now = Date.now(),
): PullRequestRateLimit | null {
  const limit = info?.rate_limited;
  if (!limit) return null;
  if (limit.until !== undefined && (!Number.isFinite(limit.until) || limit.until * 1000 <= now)) {
    return null;
  }
  return githubReadBudgetEnabled() ? limit : null;
}

/** When the host reads again, as the reader's clock shows it, e.g. "14:05"; null if unsaid. */
export function rateLimitResumesAt(limit: PullRequestRateLimit): string | null {
  if (limit.until === undefined) return null;
  return new Date(limit.until * 1000).toLocaleTimeString([], {
    hour: "2-digit",
    minute: "2-digit",
  });
}

/** The page's sentence for a rate limit; it names no account or command. */
export function rateLimitMessage(limit: PullRequestRateLimit): string {
  const where = limit.host ? ` on ${limit.host}` : "";
  const resumesAt = rateLimitResumesAt(limit);
  const when = resumesAt ? `Reads resume around ${resumesAt}.` : "Reads resume shortly.";
  return `GitHub is rate limiting the session’s host${where}. ${when}`;
}
