// Which session a pull request view's reads of a PR go through. Its own module, so the page's
// tests can mock the read hooks and still route reads as the page does.

import { createContext, useContext } from "react";

import {
  type SessionFreePullRequestScope,
  useSessionFreePullRequestScope,
} from "@/hooks/sessionFreePullRequestScope";
import { usePullRequestViewServeable } from "@/hooks/usePullRequestViewServeable";
import { canonicalPullRequestUrl } from "@/lib/pullRequestReference";
import type { PullRequestSessionSource } from "@/pullRequestList/subAgentPullRequests";

/** The sub-agent that links a PR the viewed session lists but doesn't link itself, by its URL. */
export type LinkingSessionOf = (prUrl: string) => string | undefined;

/**
 * The sub-agent whose link a session's list shows each PR by, from its sub-agent sources. A PR
 * the viewed session links itself, or that no session of its tree links, has none.
 */
export function linkingSessionOfSources(
  sources: ReadonlyMap<string, PullRequestSessionSource> | undefined,
): LinkingSessionOf {
  return linkingSessionOfLinks(
    [...(sources ?? [])].flatMap(([url, source]) =>
      source.session ? [[url, source.session.id] as const] : [],
    ),
  );
}

/** Looks a PR up among `links`, each a PR's URL and the sub-agent it reads through. */
export function linkingSessionOfLinks(
  links: Iterable<readonly [url: string, sessionId: string]>,
): LinkingSessionOf {
  const byPullRequest = new Map<string, string>();
  for (const [url, sessionId] of links) byPullRequest.set(canonicalPullRequestUrl(url), sessionId);
  return (prUrl) => byPullRequest.get(canonicalPullRequestUrl(prUrl));
}

/** A session view's sub-agent links, so the views inside it read each PR as its list does. */
export interface PullRequestLinkingSessions {
  conversationId: string;
  linkingSessionOf: LinkingSessionOf;
}

export const PullRequestLinkingSessionsContext = createContext<PullRequestLinkingSessions | null>(
  null,
);

/** How `conversationId`'s view around this hook picks the sub-agent each PR reads through. */
export function usePullRequestLinkingSessions(
  conversationId: string | undefined,
): LinkingSessionOf | undefined {
  const linking = useContext(PullRequestLinkingSessionsContext);
  return linking && linking.conversationId === conversationId
    ? linking.linkingSessionOf
    : undefined;
}

/** The sub-agent that links `prUrl` in `conversationId`'s view around this hook, if any. */
export function usePullRequestLinkingSession(
  conversationId: string | undefined,
  prUrl: string | undefined,
): string | undefined {
  const linkingSessionOf = usePullRequestLinkingSessions(conversationId);
  return prUrl ? linkingSessionOf?.(prUrl) : undefined;
}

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
 * The session a PR's reads go through, and whether its workspace may be asked: the sub-agent that
 * links it in its list, else the view's own; in a session-free view, the session that links it.
 */
export function usePullRequestReadSession(
  conversationId: string | undefined,
  prUrl: string | undefined,
): { readSession: string | undefined; serveable: boolean | undefined } {
  const sessionFree = useSessionFreePullRequestScope(conversationId);
  const viewServeable = usePullRequestViewServeable(conversationId);
  const linkingSession = usePullRequestLinkingSession(conversationId, prUrl);
  const readSession = pullRequestReadSessionOf({
    conversationId,
    prUrl,
    sessionFree,
    linkingSession,
  });
  // That session's host answers for a session-free view, whatever its own scope serves.
  return { readSession, serveable: sessionFree ? readSession !== undefined : viewServeable };
}
