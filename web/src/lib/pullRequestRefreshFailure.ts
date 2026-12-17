// Keep a shown GitHub PR through a read that failed; a sign-in gh checked and found failing replaces it.

import {
  githubRecovery,
  isSignInReadReason,
  listingSaysSignedOut,
  pullRequestRead,
  pullRequestReadCopy,
} from "@/lib/codeHostRecovery";
import { activeRateLimit, rateLimitMessage } from "@/lib/githubRateLimit";
import type {
  NormalizedPullRequestInfo,
  PullRequestInfo,
} from "@/newPullRequestPage/hooks/usePullRequests";

/** A read that came back without the PR the page already shows; the page keeps that PR. */
export class PullRequestRefreshFailedError extends Error {
  /**
   * The read that failed, which shows in place of an answer with no PR: the failure keeps its
   * backoff, and the page says what the latest read found.
   */
  readonly answer?: PullRequestInfo;

  constructor(message: string, answer?: PullRequestInfo) {
    super(message);
    this.name = "PullRequestRefreshFailedError";
    this.answer = answer;
  }
}

/**
 * Whether a failed read keeps the PR `previous` shows: it's a read of that PR, not of another one
 * such as a session's new default. The read's failure paces the retries either way.
 */
export function keepsShownPullRequest(
  previous: NormalizedPullRequestInfo | undefined,
  failed: Pick<NormalizedPullRequestInfo, "selected_pr_url">,
): boolean {
  const shown = previous?.pr?.url;
  if (!shown) return false;
  const selected = failed.selected_pr_url;
  return !selected || selected.toLowerCase() === shown.toLowerCase();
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
  return keepsShownPullRequest(previous, next);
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
  if (listingSaysSignedOut(next)) return false;
  // A rate limit on a sign-in no check found broken keeps the PR until reads resume.
  if (activeRateLimit(next)) return true;
  return !auth.authenticated || !repo?.name_with_owner;
}

/** Why a read lost the PR, for "Couldn’t update this pull request: …". */
export function lostPullRequestReason(next: NormalizedPullRequestInfo): string {
  const limit = activeRateLimit(next);
  if (limit) return rateLimitMessage(limit);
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
 * answer fails the read, so the failure backoff retries it, except right after an account switch. A refusal keeps a shown PR with
 * its reason, except a sign-in GitHub refused, which replaces it. A host that doesn't classify its
 * read keeps {@link lostLoadedPullRequest}'s guess.
 */
export function refreshFailureReason(
  previous: NormalizedPullRequestInfo | undefined,
  next: NormalizedPullRequestInfo,
): string | null {
  const read = next.provider === "github" ? pullRequestRead(next) : null;
  // A sign-in gh checked and found broken is an answer, whatever the PR read said or the limit.
  if (read && read.outcome !== "answered" && listingSaysSignedOut(next)) return null;
  // A rate-limited read keeps the PR and says when reads resume.
  const limit = activeRateLimit(next);
  if (limit && read && read.outcome !== "answered") {
    return previous?.account_changed ? null : rateLimitMessage(limit);
  }
  // After an account switch the new account's answer shows, even one GitHub didn't give.
  if (read?.outcome === "no_answer") {
    return previous?.account_changed ? null : pullRequestReadCopy(read.reason);
  }
  if (read?.outcome === "failed") {
    if (isSignInReadReason(read.reason) || !readOfShownPullRequest(previous, next)) return null;
    return pullRequestReadCopy(read.reason);
  }
  return lostLoadedPullRequest(previous, next) ? lostPullRequestReason(next) : null;
}
