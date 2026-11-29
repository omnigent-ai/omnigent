// The GitHub account a pull request's changes use, as its session's host reports it. A host saves
// the account for a repository, not for a session, so one switch changes it for every session on
// that host that changes the repository's PRs.

import type { QueryClient } from "@tanstack/react-query";

import { getSessionHost } from "@/lib/sessionHost";
import { pullRequestUrlKey } from "@/lib/pullRequestStateHolds";
import type { PullRequestInfo } from "@/newPullRequestPage/hooks/usePullRequests";

/** GitHub's login format: letters, digits and single inner hyphens, at most 39 characters. */
const GITHUB_LOGIN = /^[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}$/;

/** `login` where it is a well-formed GitHub login, else null, which the page shows as unknown. */
export function shownLogin(login: string | null | undefined): string | null {
  return typeof login === "string" && GITHUB_LOGIN.test(login) ? login : null;
}

/** A repository as the host saves its account: its host and `owner/name`, any case. */
export function repositoryKeyOfUrl(prUrl: string): string | null {
  const key = pullRequestUrlKey(prUrl);
  return key === null ? null : key.slice(0, key.lastIndexOf("\n"));
}

function repositoryKeyOfInfo(info: PullRequestInfo): string | null {
  const url = info.selected_pr_url ?? info.pr?.url;
  if (url) return repositoryKeyOfUrl(url);
  const repo = info.repo;
  return repo?.name_with_owner && repo.host
    ? `${repo.host.toLowerCase()}\n${repo.name_with_owner.toLowerCase()}`
    : null;
}

/** The session a cached PR info read belongs to, from its key: `[family, session, …]`. */
function sessionOfInfoKey(queryKey: readonly unknown[]): string | null {
  const session = queryKey[1];
  return typeof session === "string" && session !== "" ? session : null;
}

/**
 * After `session`'s host switched the account for `prUrl`'s repository, or may have: every cached
 * read of that repository by a session on the same host forgets its account and reads again. A
 * session whose host isn't known may be on the same one, so it forgets its account too.
 *
 * @param keep - The session whose read already names the new account, e.g. the switch's reply.
 */
export function forgetRepositoryAccounts(
  queryClient: QueryClient,
  { session, prUrl, keep }: { session: string; prUrl: string; keep?: string },
): void {
  const repository = repositoryKeyOfUrl(prUrl);
  if (repository === null) return;
  const host = getSessionHost(session);
  const sameHost = (other: string) => {
    const otherHost = getSessionHost(other);
    return host === null || otherHost === null || otherHost === host;
  };
  const affected = (queryKey: readonly unknown[], info: PullRequestInfo | undefined) => {
    const other = sessionOfInfoKey(queryKey);
    return (
      other !== null &&
      other !== keep &&
      info !== undefined &&
      repositoryKeyOfInfo(info) === repository &&
      sameHost(other)
    );
  };
  for (const query of queryClient.getQueryCache().findAll({ queryKey: ["pr-page-github-info"] })) {
    const info = query.state.data as PullRequestInfo | undefined;
    if (!affected(query.queryKey, info)) continue;
    queryClient.setQueryData<PullRequestInfo>(query.queryKey, (cached) =>
      cached ? withoutAccount(cached) : cached,
    );
    void queryClient.invalidateQueries({ queryKey: query.queryKey, exact: true });
  }
}

function withoutAccount(info: PullRequestInfo): PullRequestInfo {
  return {
    ...info,
    ...(info.selected_account !== undefined ? { selected_account: null } : {}),
    ...(info.auth ? { auth: { ...info.auth, selected_account: null } } : {}),
  };
}
