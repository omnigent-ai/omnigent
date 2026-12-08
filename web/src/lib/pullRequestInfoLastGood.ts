// A session's host can answer one poll without checking gh's sign-in (the check timed out, or
// gh was rate limited) and says so with `accounts_check: "failed"`. A PR that answered well
// moments ago keeps that answer through such a poll, marked as kept, instead of blanking or
// showing a sign-in error. Without the host's word, as from an older host, nothing is kept.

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

/** When the answer a read shows was read: a kept answer's last good read, else its own. */
export function pullRequestInfoLastGoodAt(info: PullRequestInfo): number | undefined {
  return info.kept_after_failed_check ? info.last_good_at : info.dispatched_at;
}

/**
 * What a PR's read should show: `next`, or `previous`'s last good answer while the host says
 * `next`'s sign-in check gave no answer and that answer is under
 * {@link PULL_REQUEST_LAST_GOOD_MS} old.
 *
 * - No PR and not signed in: `previous` as it was.
 * - The PR but no account: `next`'s PR with `previous`'s accounts, so the account it's read as
 *   doesn't vanish for one poll.
 *
 * Either is marked `kept_after_failed_check` with the last good answer's own `last_good_at`, so
 * a run of such polls can't keep it past the limit. Any other answer wins, including a sign-out,
 * which the host never reports as a failed check.
 */
export function pullRequestInfoKeptThroughFailedCheck(
  next: PullRequestInfo,
  previous: PullRequestInfo | undefined,
  prUrl: string,
  now: number,
): PullRequestInfo {
  if (next.accounts_check !== "failed" || !previous || previous.pr?.url !== prUrl) return next;
  const goodAt = pullRequestInfoLastGoodAt(previous);
  if (goodAt === undefined || now - goodAt > PULL_REQUEST_LAST_GOOD_MS) return next;
  const kept = { kept_after_failed_check: true, last_good_at: goodAt } as const;
  if (!next.pr && !authenticatedOf(next)) return { ...previous, ...kept };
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
      ...kept,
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
      updatedAt: read.data.last_good_at ?? 0,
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
