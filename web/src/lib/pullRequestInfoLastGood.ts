// A session's host can answer one poll without checking gh's sign-in (it timed out, or gh was
// rate limited), which reads like a signed-out host. A PR that answered well moments ago keeps
// that answer through such a poll, marked as kept, instead of blanking or showing a sign-in error.

import type { PullRequestFreshnessSource } from "@/lib/pullRequestFreshness";
import type { PullRequestInfo } from "@/newPullRequestPage/hooks/usePullRequests";

/** How long a PR's last good answer stands in for polls that couldn't check gh's sign-in. */
export const PULL_REQUEST_LAST_GOOD_MS = 10 * 60_000;

function accountsOf(info: PullRequestInfo) {
  return info.auth ? info.auth.accounts : (info.accounts ?? null);
}

function selectedAccountOf(info: PullRequestInfo): string | null {
  return info.auth ? info.auth.selected_account : (info.selected_account ?? null);
}

function authenticatedOf(info: PullRequestInfo): boolean {
  return info.auth ? info.auth.authenticated : info.authenticated !== false;
}

/** A GitHub answer that names no account at all: gh's sign-in check may simply have failed. */
function listsNoAccounts(info: PullRequestInfo): boolean {
  const provider = info.provider === undefined ? "github" : info.provider;
  const accounts = accountsOf(info);
  return provider === "github" && (accounts === null || accounts.length === 0);
}

/**
 * What a PR's read should show: `next`, or the last good answer `previous` while `next` only
 * says gh's sign-in couldn't be checked and `previous` is under {@link PULL_REQUEST_LAST_GOOD_MS}.
 *
 * - No PR and not signed in: `previous` as it was, marked `kept_after_failed_check`, with its own
 *   `dispatched_at`, so it reads as old as it is.
 * - The PR but no account: `next`'s PR with `previous`'s accounts, so the account it's read as
 *   doesn't vanish for one poll.
 *
 * Anything else is a real answer and wins, including a sign-in gh reports as failing.
 */
export function pullRequestInfoKeptThroughFailedCheck(
  next: PullRequestInfo,
  previous: PullRequestInfo | undefined,
  prUrl: string,
  now: number,
): PullRequestInfo {
  if (!previous || previous.pr?.url !== prUrl || !listsNoAccounts(next)) return next;
  const goodAt = previous.dispatched_at;
  if (goodAt === undefined || now - goodAt > PULL_REQUEST_LAST_GOOD_MS) return next;
  if (!next.pr && !authenticatedOf(next)) {
    return { ...previous, kept_after_failed_check: true };
  }
  const keptAccount = selectedAccountOf(previous);
  if (next.pr?.url === prUrl && !selectedAccountOf(next) && keptAccount) {
    const keptAccounts = accountsOf(previous);
    return {
      ...next,
      ...(next.auth
        ? { auth: { ...next.auth, accounts: keptAccounts, selected_account: keptAccount } }
        : {}),
      accounts: keptAccounts ?? undefined,
      selected_account: keptAccount,
    };
  }
  return next;
}

/**
 * The freshness mark's source for a PR's info read. A last good answer kept through polls that
 * couldn't check gh's sign-in shows its own age and "couldn't refresh".
 */
export function pullRequestInfoFreshnessSource(read: {
  data?: PullRequestInfo;
  dataUpdatedAt: number;
  isFetching: boolean;
  isError: boolean;
}): PullRequestFreshnessSource {
  if (read.data?.kept_after_failed_check) {
    return {
      updatedAt: read.data.dispatched_at ?? 0,
      restored: true,
      refreshing: read.isFetching,
      failed: true,
    };
  }
  return {
    updatedAt: read.dataUpdatedAt,
    restored: read.data?.restored === true,
    refreshing: read.isFetching,
    failed: read.isError,
  };
}
