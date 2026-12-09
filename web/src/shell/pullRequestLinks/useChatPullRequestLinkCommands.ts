// The actions a chat PR link offers, for its menu and ⌘K: link it to the chat's
// session, open it, and copy it. Mount only while a menu is open or the link is
// focused, since working out "already linked" reads the session's PR lists.

import { skipToken, useQuery } from "@tanstack/react-query";
import { useMemo } from "react";

import type { CodeHostPullRequest } from "@/lib/codeHosts";
import {
  type ReferenceLookup,
  referenceQueryKey,
} from "@/lib/pullRequestReferences/useReferencedPullRequest";
import { isCommandListed } from "@/store/paletteCommands";

import { type PullRequestCommand, pullRequestCommands } from "../pullRequestCommands/model";
import { runPullRequestCommand } from "../pullRequestCommands/runPullRequestCommand";
import {
  openChatPullRequestInSidebar,
  requestPullRequestLink,
  useShowsPullRequestTabsFor,
} from "./linkRequests";
import { chatPullRequestTarget, knownPullRequestDetails } from "./model";
import { useKnownSessionPullRequests } from "./useKnownSessionPullRequests";
import { useLinkToSession } from "./useLinkToSession";

export interface ChatPullRequestLinkCommand {
  command: PullRequestCommand;
  run: () => void;
}

export function useChatPullRequestLinkCommands(
  sessionId: string,
  href: string,
  /** The PR as the chat recognized it, where the URL alone wouldn't say. */
  known?: CodeHostPullRequest,
): ChatPullRequestLinkCommand[] {
  const linkTarget = useMemo(() => chatPullRequestTarget(href, known), [href, known]);
  // Its title and branch, where the session's PR data or the link's card already read them.
  const knownPullRequests = useKnownSessionPullRequests(sessionId);
  const { data: lookup } = useQuery<ReferenceLookup>({
    queryKey: referenceQueryKey(linkTarget?.url ?? "", sessionId),
    queryFn: skipToken,
  });
  const { title, headRef } = linkTarget
    ? knownPullRequestDetails(linkTarget.url, knownPullRequests, lookup)
    : { title: null, headRef: null };
  const target = useMemo(
    () => (linkTarget ? { ...linkTarget, title, headRef } : null),
    [linkTarget, title, headRef],
  );
  const { availability: link } = useLinkToSession(sessionId, target?.url ?? null);
  // Only a chat whose sidebar shows pull request tabs offers to open one there; it's asked
  // by session, so a focused link's ⌘K row, mounted with the shell, answers as its chat would.
  const workspaceTab = useShowsPullRequestTabsFor(sessionId);

  return useMemo(() => {
    if (!target) return [];
    const handlers = {
      conversationId: sessionId,
      // A chat link's link reports itself in a toast and shows the PR where its chat is.
      link: () => requestPullRequestLink(sessionId, target.url),
      openInWorkspace: () => void openChatPullRequestInSidebar(sessionId, target.url),
    };
    return pullRequestCommands(target, {
      openable: false,
      reviewSite: null,
      removal: "hidden",
      link,
      workspaceTab,
    })
      .filter(({ availability }) => isCommandListed(availability))
      .map((command) => ({ command, run: () => runPullRequestCommand(command, handlers) }));
  }, [target, link, sessionId, workspaceTab]);
}
