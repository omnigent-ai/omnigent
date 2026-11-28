// Which session a pull request view's reads of a PR go through. Its own module, so the page's
// tests can mock the read hooks and still route reads as the page does.

import { useSessionFreePullRequestScope } from "@/hooks/sessionFreePullRequestScope";
import { usePullRequestViewServeable } from "@/hooks/usePullRequestViewServeable";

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
  if (!sessionFree) return { readSession: conversationId, serveable: viewServeable };
  const readSession = prUrl ? sessionFree.linkingSessionOf?.(prUrl)?.id : undefined;
  return { readSession, serveable: readSession !== undefined };
}
