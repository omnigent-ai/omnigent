// What a session's Pull Requests v2 data already in the app says of its PRs: its stored list and
// its overview, as other views read them. It never reads either itself.

import { skipToken, useQuery } from "@tanstack/react-query";
import { useMemo } from "react";

import {
  type KnownSessionPullRequests,
  NO_KNOWN_SESSION_PULL_REQUESTS,
} from "@/lib/pullRequestReferences/sessionLookups";
import { useCachedPullRequestInfo } from "@/newPullRequestPage/hooks/usePullRequests";
import {
  sessionPullRequestsKey,
  type StoredPullRequests,
} from "@/newPullRequestPage/hooks/useSessionPullRequests";

export function useKnownSessionPullRequests(
  sessionId: string | undefined,
): KnownSessionPullRequests {
  const { data: overview } = useCachedPullRequestInfo(sessionId);
  const { data: stored } = useQuery<StoredPullRequests>({
    queryKey: sessionPullRequestsKey(sessionId),
    queryFn: skipToken,
  });
  return useMemo(() => {
    if (!sessionId || (!overview && !stored)) return NO_KNOWN_SESSION_PULL_REQUESTS;
    return {
      linked: [...(stored?.prs ?? []), ...(overview?.prs ?? [])],
      selected: overview?.pr ?? null,
      selectedReadAt: overview?.dispatched_at ?? 0,
    };
  }, [sessionId, overview, stored]);
}
