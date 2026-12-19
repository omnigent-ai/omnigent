import type { PullRequestAssociation } from "@/hooks/usePullRequests";

/**
 * Asks a link or unlink to answer with only the session's linked PRs: a link then makes just
 * the host's access check, and an unlink no provider call. The panel's own reads load the rest.
 */
export const ASSOCIATION_REPLY = "association";

/** Whether a link or unlink answer lists only the session's PRs; an older server or host sends the whole panel. */
export function isAssociationReply(info: { reply?: string }): boolean {
  return info.reply === ASSOCIATION_REPLY;
}

/**
 * `info` with `prs` as a link or unlink just listed them, keeping its details. A selection that
 * is no longer linked is dropped with its details, as the server drops one from a full answer.
 */
export function withListedPullRequests<
  T extends {
    prs?: PullRequestAssociation[];
    selected_pr_url?: string;
    tracking_available?: boolean;
  },
>(info: T, prs: PullRequestAssociation[]): T {
  const selected = info.selected_pr_url;
  const stillLinked =
    !selected || !info.tracking_available || prs.some((pr) => pr.url === selected);
  if (stillLinked) return { ...info, prs };
  return { ...info, prs, selected_pr_url: undefined, ...("pr" in info ? { pr: null } : {}) };
}
