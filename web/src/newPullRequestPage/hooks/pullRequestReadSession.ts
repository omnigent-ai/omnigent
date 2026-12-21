// Which session a pull request view's reads of a PR go through. Its own module, so the page's
// tests can mock the read hooks and still route reads as the page does.

import {
  type SessionFreePullRequestScope,
  useSessionFreePullRequestScope,
} from "@/hooks/sessionFreePullRequestScope";
import { usePullRequestViewServeable } from "@/hooks/usePullRequestViewServeable";

/**
 * The session every read of `prUrl` goes through, for the PR, its files and its diff alike: the
 * one that links it where one is given or known, else the view's own; none in a session-free
 * view that knows no linking session.
 */
export function pullRequestReadSessionOf({
  conversationId,
  prUrl,
  sessionFree,
  linkingSession,
}: {
  conversationId: string | undefined;
  prUrl: string | undefined;
  sessionFree: SessionFreePullRequestScope | null;
  /** A session the caller already knows links `prUrl`, such as a sub-agent's. */
  linkingSession?: string;
}): string | undefined {
  const linking =
    linkingSession ?? (prUrl ? sessionFree?.linkingSessionOf?.(prUrl)?.id : undefined);
  return (prUrl && linking) || (sessionFree ? undefined : conversationId);
}

/**
 * The session a PR's reads go through, and whether its workspace may be asked: the view's own,
 * or in a session-free view the session that links the PR, whose host answers for it.
 */
export function usePullRequestReadSession(
  conversationId: string | undefined,
  prUrl: string | undefined,
): { readSession: string | undefined; serveable: boolean | undefined } {
  const sessionFree = useSessionFreePullRequestScope(conversationId);
  const viewServeable = usePullRequestViewServeable(conversationId);
  const readSession = pullRequestReadSessionOf({ conversationId, prUrl, sessionFree });
  // That session's host answers for a session-free view, whatever its own scope serves.
  return { readSession, serveable: sessionFree ? readSession !== undefined : viewServeable };
}
