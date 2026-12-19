import { useEffect, useMemo, useRef } from "react";
import { useInfiniteQuery } from "@tanstack/react-query";

import { getOmnigentHostGeneration, getOmnigentServerIdentity } from "@/lib/host";
import { mergePullRequestsPages } from "@/lib/pullRequestsPage";
import {
  isPullRequestsPageUnsupported,
  listPullRequestsPage,
  retryPullRequestsPage,
} from "@/lib/pullRequestsPageApi";
import { useViewerId } from "./useViewerId";

export const PULL_REQUESTS_PAGE_QUERY_ROOT = "pull-requests-page";

/** How long hosts get to re-read stale PR states before the list is read again. */
export const PULL_REQUESTS_PAGE_REFRESH_RECHECK_MS = 15_000;

/**
 * Pages read without asking, first page included. A page may list few sessions or none,
 * so a single page can look empty while later ones aren't; past this the viewer asks.
 */
export const PULL_REQUESTS_PAGE_AUTO_LOAD_PAGES = 5;

/**
 * The PRs linked to the viewer's sessions, merged across the pages read so far. Fetches
 * only while `enabled` (the flag is on and the page is open). When the server reports a
 * refresh on its way, the loaded pages are read once more after
 * {@link PULL_REQUESTS_PAGE_REFRESH_RECHECK_MS}, unless Load more took them past
 * {@link PULL_REQUESTS_PAGE_AUTO_LOAD_PAGES}.
 */
export function usePullRequestsPage(includeArchived: boolean, enabled: boolean) {
  const viewerId = useViewerId();
  const query = useInfiniteQuery({
    queryKey: [
      PULL_REQUESTS_PAGE_QUERY_ROOT,
      getOmnigentServerIdentity() ?? `mount:${getOmnigentHostGeneration()}`,
      viewerId,
      includeArchived,
    ],
    queryFn: async ({ pageParam, signal }) => {
      const page = await listPullRequestsPage({ includeArchived, after: pageParam }, signal);
      // A cursor that doesn't move would page forever.
      if (page.next_cursor !== null && page.next_cursor === pageParam) {
        throw new Error("Pull requests page paging did not advance");
      }
      return page;
    },
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor ?? undefined,
    enabled,
    retry: retryPullRequestsPage,
    // A server without the list is asked when the page opens, not when the network returns.
    refetchOnReconnect: (current) => !isPullRequestsPageUnsupported(current.state.error),
  });

  const { refetch, fetchNextPage, dataUpdatedAt, hasNextPage, isError, isFetching } = query;
  const pages = query.data?.pages;
  const pageCount = pages?.length ?? 0;
  const autoLoading =
    enabled && hasNextPage && !isError && pageCount < PULL_REQUESTS_PAGE_AUTO_LOAD_PAGES;
  useEffect(() => {
    if (!autoLoading || isFetching) return;
    void fetchNextPage({ cancelRefetch: false });
  }, [autoLoading, isFetching, pageCount, fetchNextPage]);

  const refreshPending = pages?.some((page) => page.refresh_pending) === true;
  // One recheck per mounted list and archived choice, so a host that never answers
  // doesn't turn the page into a poll. refetch() re-reads every loaded page, and Load more
  // has no limit, so past the auto-load cap the recheck is skipped to keep it bounded.
  const rechecked = useRef(new Set<boolean>());
  useEffect(() => {
    if (
      !enabled ||
      !refreshPending ||
      isFetching ||
      pageCount > PULL_REQUESTS_PAGE_AUTO_LOAD_PAGES ||
      rechecked.current.has(includeArchived)
    ) {
      return;
    }
    const timer = setTimeout(() => {
      rechecked.current.add(includeArchived);
      void refetch();
    }, PULL_REQUESTS_PAGE_REFRESH_RECHECK_MS);
    return () => clearTimeout(timer);
  }, [enabled, refreshPending, isFetching, pageCount, includeArchived, dataUpdatedAt, refetch]);

  const pullRequests = useMemo(
    () => mergePullRequestsPages(pages?.map((page) => page.data) ?? []),
    [pages],
  );

  return {
    ...query,
    pullRequests,
    autoLoading,
    unsupported: isPullRequestsPageUnsupported(query.error),
  };
}
