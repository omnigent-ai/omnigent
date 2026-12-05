// How a pull request's branches read in its header, as GitHub shows them: the base first, then
// the head it merges from, named `owner:branch` when the head lives in a fork.

/** A PR's branches as its header shows them. */
export interface PullRequestBranchLabels {
  /** The branch it merges into, or a stand-in while that isn't known. */
  base: string;
  /** Whether `base` is the real branch name rather than the stand-in. */
  baseKnown: boolean;
  /** The branch it merges from, prefixed with its fork's owner, such as `alice:fix-login`. */
  head: string;
  /** The head branch's own name, which Copy branch name copies. */
  headName: string;
}

/** Shown in place of the base branch until the PR's details name it. */
export const UNKNOWN_BASE_BRANCH = "its base branch";

/** The owner in a repository web URL, such as `alice` in `https://github.com/alice/app`. */
function repositoryUrlOwner(url: string): string | null {
  try {
    return new URL(url).pathname.split("/").filter(Boolean)[0] ?? null;
  } catch {
    return null;
  }
}

/**
 * The header's branch labels, or null without a head branch. `repository` is the PR's own
 * `owner/name`; `headRepositoryUrl` is where its commits live, which differs for a fork.
 */
export function pullRequestBranchLabels({
  repository,
  headRef,
  baseRef,
  headRepositoryUrl,
}: {
  repository: string;
  headRef?: string | null;
  baseRef?: string | null;
  headRepositoryUrl?: string | null;
}): PullRequestBranchLabels | null {
  if (!headRef) return null;
  const owner = repository.split("/")[0]?.toLowerCase() ?? "";
  const headOwner = headRepositoryUrl ? repositoryUrlOwner(headRepositoryUrl) : null;
  const fork = headOwner !== null && owner !== "" && headOwner.toLowerCase() !== owner;
  return {
    base: baseRef || UNKNOWN_BASE_BRANCH,
    baseKnown: Boolean(baseRef),
    head: fork ? `${headOwner}:${headRef}` : headRef,
    headName: headRef,
  };
}
