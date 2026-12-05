// The pull request facts the new-tab page's Recent rows and the tab strip show. The linked
// list is the session's own (stored on the server, or live from the host), as the composer
// reads it. Per-PR details are only read from what's already cached, by the classic panel or
// the new pull request page, so neither surface fetches a pull request of its own.

import { useQueryClient, type QueryClient } from "@tanstack/react-query";
import { useCallback, useSyncExternalStore } from "react";

import { linkedPullRequests } from "@/hooks/useComposerGitStatus";
import {
  pullRequestInfoQueryKey,
  usePullRequestInfo,
  type PullRequest,
  type PullRequestInfo,
} from "@/hooks/usePullRequests";
import { useSessionPullRequests } from "@/hooks/useSessionPullRequests";
import { pullRequestRecordKey, sessionRecordOwner } from "@/lib/pullRequestRecord";

import type { RecentPullRequestFacts } from "./recentPullRequestRow";

export function useRecentPullRequestFacts(
  conversationId: string,
  urls: readonly string[],
): RecentPullRequestFacts {
  const info = usePullRequestInfo(conversationId, { poll: false });
  const stored = useSessionPullRequests(conversationId, info.data);
  const keys = detailKeys(conversationId, urls);
  const client = useQueryClient();
  // A plain cache subscription, not an observer: an observer would install its own fetch
  // into the shared query, which a later invalidation would then run.
  const subscribe = useCallback(
    (onChange: () => void) => client.getQueryCache().subscribe(onChange),
    [client],
  );
  useSyncExternalStore(subscribe, () => detailsVersion(client, keys));
  const details = new Map<string, PullRequest>();
  const detailsUpdatedAt = new Map<string, number>();
  if (info.data?.pr) {
    details.set(info.data.pr.url, info.data.pr);
    detailsUpdatedAt.set(info.data.pr.url, info.dataUpdatedAt);
  }
  // The PR's own query and the session's may both hold a PR's details; the later read wins.
  for (const key of keys) {
    const pr = client.getQueryData<PullRequestInfo>(key)?.pr;
    if (!pr?.url) continue;
    const readAt = client.getQueryState(key)?.dataUpdatedAt ?? 0;
    if (readAt < (detailsUpdatedAt.get(pr.url) ?? 0)) continue;
    details.set(pr.url, pr);
    detailsUpdatedAt.set(pr.url, readAt);
  }
  const linked = linkedPullRequests(info.data, stored.data);
  return { linked, details, detailsUpdatedAt };
}

/**
 * The keys that may hold each URL's details: the classic panel's, then the new pull request
 * page's records the session owns, and the new page's read of the session's own branch.
 */
function detailKeys(conversationId: string, urls: readonly string[]): readonly unknown[][] {
  const owner = sessionRecordOwner(conversationId);
  return [
    ...urls.map((prUrl) => pullRequestInfoQueryKey(conversationId, prUrl)),
    ...urls.map((prUrl) => [...pullRequestRecordKey("pr-page-github-info", prUrl, owner)]),
    ["pr-page-github-info", conversationId],
  ];
}

/** Changes whenever any of the keys' cached data does, so the rows re-render with it. */
function detailsVersion(client: QueryClient, keys: readonly unknown[][]): string {
  return keys.map((key) => client.getQueryState(key)?.dataUpdatedAt ?? 0).join(",");
}
