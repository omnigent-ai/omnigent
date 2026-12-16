// Lets the PR links in a session's chat show their status and hover card, with Pull Requests v2,
// each read on its own code host through the session's host. Every message in one chat view
// shares one record and cap while it shows that session; a side chat has a scope of its own.

import { useQueryClient } from "@tanstack/react-query";
import { type ReactNode, useEffect, useLayoutEffect, useMemo, useState } from "react";

import { usePullRequestsV2 } from "@/lib/workspaceSurfaces";
import {
  PullRequestReferenceScopeContext,
  sessionReferenceScope,
} from "@/lib/pullRequestReferences/scope";
import {
  createSessionReferenceLookups,
  followSharedReferenceAnswers,
  seedSessionReferences,
  sessionPullRequestSeeds,
} from "@/lib/pullRequestReferences/sessionLookups";
import { useKnownSessionPullRequests } from "@/shell/pullRequestLinks/useKnownSessionPullRequests";

export function ChatPullRequestReferenceScope({
  sessionId,
  children,
}: {
  /** The session the view shows; null while it has none yet, which reads nothing. */
  sessionId: string | null;
  children: ReactNode;
}) {
  // A new session starts a new record and cap, without remounting the chat it wraps. Kept in
  // state, which React never discards the way it may a memo.
  const [session, setSession] = useState(() => ({
    sessionId,
    lookups: createSessionReferenceLookups(),
  }));
  if (session.sessionId !== sessionId) {
    setSession({ sessionId, lookups: createSessionReferenceLookups() });
  }
  const lookups =
    session.sessionId === sessionId ? session.lookups : createSessionReferenceLookups();
  // Without Pull Requests v2 nothing here reads PRs, so the view gets no scope and nothing
  // follows the cache. The provider stays, so the flag arriving never remounts the chat.
  const pullRequestsV2 = usePullRequestsV2();
  // The record hears newer answers here, not in its links, since a link scrolled away hears none.
  const queryClient = useQueryClient();
  useEffect(
    () => (pullRequestsV2 ? followSharedReferenceAnswers(queryClient, lookups.record) : undefined),
    [pullRequestsV2, queryClient, lookups],
  );
  // The PRs the session already knows show their status and card without a lookup. Seeded before
  // paint and before any link below subscribes, and again as the session's PR data changes.
  const known = useKnownSessionPullRequests(pullRequestsV2 ? (sessionId ?? undefined) : undefined);
  useLayoutEffect(() => {
    if (!pullRequestsV2 || !sessionId) return;
    const seeds = sessionPullRequestSeeds(known, Date.now());
    seedSessionReferences(queryClient, lookups.record, sessionId, seeds);
  }, [pullRequestsV2, sessionId, queryClient, lookups, known]);
  const value = useMemo(
    () => (pullRequestsV2 ? sessionReferenceScope(null, lookups, sessionId ?? undefined) : null),
    [pullRequestsV2, lookups, sessionId],
  );
  return (
    <PullRequestReferenceScopeContext.Provider value={value}>
      {children}
    </PullRequestReferenceScopeContext.Provider>
  );
}
