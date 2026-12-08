// A session's host can answer one poll without checking gh's sign-in (the check timed out, or
// gh was rate limited) and says so with `accounts_check: "failed"`. A PR that answered well
// moments ago keeps that answer, or its accounts, through such a poll instead of blanking or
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

/** When the PR details a read shows were read: a kept answer's last good read, else its own. */
export function pullRequestInfoLastGoodAt(info: PullRequestInfo): number | undefined {
  return info.kept_after_failed_check ? info.last_good_at : info.dispatched_at;
}

/**
 * When the accounts a read shows were last checked good, in client milliseconds: carried by a
 * kept read, the host's own listing time when its check failed, else the read's own time.
 */
function accountsGoodAt(info: PullRequestInfo): number | undefined {
  if (info.accounts_good_at !== undefined) return info.accounts_good_at;
  if (info.accounts_check === "failed") return hostListedAt(info);
  return info.dispatched_at;
}

/** When the host listed the accounts a read names, in client milliseconds. */
function hostListedAt(info: PullRequestInfo): number | undefined {
  return info.accounts_checked_at === undefined ? undefined : info.accounts_checked_at * 1000;
}

function earliest(...times: (number | undefined)[]): number | undefined {
  const known = times.filter((time): time is number => time !== undefined);
  return known.length > 0 ? Math.min(...known) : undefined;
}

/**
 * What a PR's read should show while the host says `next`'s sign-in check gave no answer, up to
 * {@link PULL_REQUEST_LAST_GOOD_MS} after the accounts it shows were last checked good:
 *
 * - No PR and not signed in: `previous` as it was, marked `kept_after_failed_check` with the
 *   time its details were read in `last_good_at`.
 * - The PR but no account: `next`'s PR with `previous`'s accounts and sign-in.
 * - The PR with the account the host kept: `next` as it is.
 *
 * Each carries `accounts_good_at` from the first good check, so a run of such polls, or one
 * the host answers from its own kept accounts, can't renew the limit. A kept result drops
 * `followed_snapshot`, so its row keeps polling instead of waiting for a backstop. Any other
 * answer wins, including a sign-out, which the host never reports as a failed check.
 */
export function pullRequestInfoKeptThroughFailedCheck(
  next: PullRequestInfo,
  previous: PullRequestInfo | undefined,
  prUrl: string,
  now: number,
): PullRequestInfo {
  if (next.accounts_check !== "failed") return next;
  const samePr = previous?.pr?.url === prUrl ? previous : undefined;
  const goodAt = earliest(samePr && accountsGoodAt(samePr), hostListedAt(next));
  if (goodAt === undefined || now - goodAt > PULL_REQUEST_LAST_GOOD_MS) return next;
  const { followed_snapshot: _next, ...nextRead } = next;
  if (samePr && !next.pr && !authenticatedOf(next)) {
    const { followed_snapshot: _previous, ...kept } = samePr;
    return {
      ...kept,
      kept_after_failed_check: true,
      last_good_at: pullRequestInfoLastGoodAt(samePr),
      accounts_good_at: goodAt,
    };
  }
  if (next.pr?.url !== prUrl) return next;
  const keptAccount = samePr && selectedAccountOf(samePr);
  if (!selectedAccountOf(next) && samePr && keptAccount) {
    const keptAccounts = accountsOf(samePr);
    const authenticated = authenticatedOf(samePr);
    return {
      ...nextRead,
      ...(next.auth
        ? {
            auth: {
              ...next.auth,
              authenticated,
              accounts: keptAccounts,
              selected_account: keptAccount,
            },
          }
        : {}),
      authenticated,
      accounts: keptAccounts ?? undefined,
      selected_account: keptAccount,
      accounts_good_at: goodAt,
    };
  }
  return { ...nextRead, accounts_good_at: goodAt };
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
