// A pull request page that has shown its PR keeps it through a read that comes back without it.
// The host can't tell a rate-limited or timed-out `gh` from lost access, and GitHub refuses
// whatever the account can't do, so the page keeps what it showed and says the read failed.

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
 * Whether `next` lost a PR `previous` showed: it's the same PR's read, and it found no PR because
 * the host couldn't confirm its sign-in or open the repository. An answer that the workspace has
 * no git repo, remote or CLI, or no PR for its branch, is a real change and replaces it.
 */
export function lostLoadedPullRequest(
  previous: NormalizedPullRequestInfo | undefined,
  next: NormalizedPullRequestInfo,
): boolean {
  const shown = previous?.pr?.url;
  if (!shown || next.pr || !next.available || next.reason === "no_remote") return false;
  const selected = next.selected_pr_url;
  if (selected && selected.toLowerCase() !== shown.toLowerCase()) return false;
  const { auth, repo } = next;
  if (auth.cli?.available === false && !auth.authenticated) return false;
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
      return "The session’s host couldn’t open the repository. GitHub may not have answered, or the account may have lost access.";
  }
}
