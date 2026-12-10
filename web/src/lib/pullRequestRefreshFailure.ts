// Keep a shown GitHub PR through a read that failed; a sign-in gh checked and found failing replaces it.

import { githubRecovery } from "@/lib/codeHostRecovery";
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
  const shown = previous?.pr?.url;
  // After an account switch the new account's answer shows, whatever it is.
  if (previous?.account_changed) return false;
  if (!shown || next.pr || !next.available || next.reason === "no_remote") return false;
  // Other providers answer a sign-out, and only a sign-out, as not authenticated.
  if (next.provider !== "github") return false;
  const selected = next.selected_pr_url;
  if (selected && selected.toLowerCase() !== shown.toLowerCase()) return false;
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
