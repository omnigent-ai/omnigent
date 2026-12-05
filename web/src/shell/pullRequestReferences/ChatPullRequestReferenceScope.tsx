// Lets the PR links in a session's chat show their status and hover card, each read on its own
// code host through the session's host. Every message in the session view, a side chat's
// included, shares one record and cap, kept for as long as the view shows that session.

import { useQueryClient } from "@tanstack/react-query";
import { type ReactNode, useEffect, useMemo } from "react";

import {
  PullRequestReferenceScopeContext,
  sessionReferenceScope,
} from "@/lib/pullRequestReferences/scope";
import {
  createSessionReferenceLookups,
  followSharedReferenceAnswers,
} from "@/lib/pullRequestReferences/sessionLookups";

export function ChatPullRequestReferenceScope({
  sessionId,
  children,
}: {
  /** The session the view shows; null while it has none yet, which reads nothing. */
  sessionId: string | null;
  children: ReactNode;
}) {
  // A new session starts a new record and cap, without remounting the chat it wraps.
  const { lookups } = useMemo(
    () => ({ sessionId, lookups: createSessionReferenceLookups() }),
    [sessionId],
  );
  // The record hears newer answers here, not in its links, since a link scrolled away hears none.
  const queryClient = useQueryClient();
  useEffect(
    () => followSharedReferenceAnswers(queryClient, lookups.record),
    [queryClient, lookups],
  );
  const value = useMemo(
    () => sessionReferenceScope(null, lookups, sessionId ?? undefined),
    [lookups, sessionId],
  );
  return (
    <PullRequestReferenceScopeContext.Provider value={value}>
      {children}
    </PullRequestReferenceScopeContext.Provider>
  );
}
