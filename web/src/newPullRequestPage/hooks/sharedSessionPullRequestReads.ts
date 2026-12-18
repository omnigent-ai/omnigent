// The composer's reads of a session's PRs with Pull Requests v2: the records the Pull Requests
// list and page read, so the composer never asks GitHub for a PR a second time.

import { useQueryClient } from "@tanstack/react-query";
import { useCallback } from "react";

import type { SessionPullRequestReads } from "@/hooks/useComposerGitStatus";
import { invalidateSessionPullRequestReads } from "@/lib/pullRequestRecord";

import { usePullRequestInfo, usePullRequestInfos } from "./usePullRequests";

/** Read the session's info and its PRs' records again, as the list's Refresh does. */
function useRefreshSessionPullRequestRecords(sessionId: string | undefined) {
  const queryClient = useQueryClient();
  return useCallback(
    () =>
      sessionId
        ? invalidateSessionPullRequestReads(queryClient, sessionId, ["pr-page-github-info"])
        : Promise.resolve(),
    [queryClient, sessionId],
  );
}

export const SHARED_SESSION_PULL_REQUEST_READS: SessionPullRequestReads = {
  useInfo: (sessionId) => usePullRequestInfo(sessionId, { poll: "linked" }),
  useDetails: (sessionId, prUrls) => usePullRequestInfos(sessionId, prUrls),
  useRefresh: useRefreshSessionPullRequestRecords,
};
