// Keep a shown GitHub PR through a read that failed; a sign-in gh checked and found failing replaces it.

import {
  githubRecovery,
  isSignInReadReason,
  pullRequestRead,
  pullRequestReadCopy,
} from "@/lib/codeHostRecovery";
import type { NormalizedPullRequestInfo } from "@/newPullRequestPage/hooks/usePullRequests";

/** A read that came back without the PR the page already shows; the page keeps that PR. */
export class PullRequestRefreshFailedError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "PullRequestRefreshFailedError";
  }
}

/**
 * Whether `gh` checked the host's sign-in and found every listed account failing. An empty
 * listing (an older gh's plain check gives one), an unchecked or timed-out account, or a check
 * with no answer says nothing.
 */
function definitelySignedOut(next: NormalizedPullRequestInfo): boolean {
  const accounts = next.auth.accounts;
  if (next.auth.authenticated || next.accounts_check === "failed" || !accounts?.length) {
    return false;
  }
  return accounts.every((account) => account.state === "error");
}

/** Whether `next` is a GitHub read, with no PR, of the same PR `previous` showed. */
function readOfShownPullRequest(
  previous: NormalizedPullRequestInfo | undefined,
  next: NormalizedPullRequestInfo,
): boolean {
  const shown = previous?.pr?.url;
  // After an account switch the new account's answer shows, whatever it is.
  if (previous?.account_changed) return false;
  if (!shown || next.pr || !next.available || next.reason === "no_remote") return false;
  // Other providers answer a sign-out, and only a sign-out, as not authenticated.
  if (next.provider !== "github") return false;
  const selected = next.selected_pr_url;
  return !selected || selected.toLowerCase() === shown.toLowerCase();
}

/**
 * Whether `next` lost a PR `previous` showed: it's the same PR's read, and it found no PR because
 * the host couldn't confirm its sign-in or open the repository. A failing sign-in, or an answer
 * that the workspace has no git repo, remote or CLI, or no PR for its branch, is a real change and
 * replaces it.
 */
export function lostLoadedPullRequest(
  previous: NormalizedPullRequestInfo | undefined,
  next: NormalizedPullRequestInfo,
): boolean {
  if (!readOfShownPullRequest(previous, next)) return false;
  const { auth, repo } = next;
  if (auth.cli?.available === false && !auth.authenticated) return false;
  if (definitelySignedOut(next)) return false;
  return !auth.authenticated || !repo?.name_with_owner;
}

/** Why a read lost the PR, for "Couldn’t update this pull request: …". */
export function lostPullRequestReason(next: NormalizedPullRequestInfo): string {
  switch (githubRecovery(next)?.kind) {
    case "check-timed-out":
      return "GitHub didn’t answer the session’s host in time.";
    case "not-signed-in-or-unchecked":
    case "sign-in-not-working":
      return "The session’s host couldn’t confirm its GitHub sign-in.";
    default:
      return "The session’s host couldn’t open the repository. The code host may not have answered, or the account may have lost access.";
  }
}

/**
 * Why the page shouldn't take `next` as its answer, or null to take it. GitHub giving the host no
 * answer always fails the read, so the failure backoff retries it. A refusal keeps a shown PR with
 * its reason, except a sign-in GitHub refused, which replaces it. A host that doesn't classify its
 * read keeps {@link lostLoadedPullRequest}'s guess.
 */
export function refreshFailureReason(
  previous: NormalizedPullRequestInfo | undefined,
  next: NormalizedPullRequestInfo,
): string | null {
  const read = next.provider === "github" ? pullRequestRead(next) : null;
  if (read?.outcome === "no_answer") return pullRequestReadCopy(read.reason);
  if (read?.outcome === "failed") {
    if (isSignInReadReason(read.reason) || !readOfShownPullRequest(previous, next)) return null;
    return pullRequestReadCopy(read.reason);
  }
  return lostLoadedPullRequest(previous, next) ? lostPullRequestReason(next) : null;
}
