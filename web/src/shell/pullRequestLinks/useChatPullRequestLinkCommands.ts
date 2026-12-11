// A chat PR link's actions for its menu and ⌘K: link, open, copy, and remove once linked.
// Mount only while a menu is open or the link is focused; it reads the session's PR lists.

import { skipToken, useQuery } from "@tanstack/react-query";
import { useMemo } from "react";
import { toast } from "sonner";

import { showToast } from "@/components/ui/toast";
import { useCanChangePullRequests } from "@/hooks/usePermissions";
import type { CodeHostPullRequest } from "@/lib/codeHosts";
import { gitProviderCopy } from "@/lib/gitProviders";
import { pullRequestKey } from "@/lib/pullRequestReference";
import {
  type ReferenceLookup,
  referenceQueryKey,
} from "@/lib/pullRequestReferences/useReferencedPullRequest";
import {
  useSessionUnlinkPending,
  useUnlinkSessionPr,
} from "@/newPullRequestPage/hooks/useSessionPullRequests";
import { HIDDEN, isCommandListed } from "@/store/paletteCommands";

import { pullRequestShortLabel } from "../attachPullRequestItems";
import {
  type PullRequestCommand,
  type PullRequestCommandFacts,
  pullRequestCommands,
} from "../pullRequestCommands/model";
import { runPullRequestCommand } from "../pullRequestCommands/runPullRequestCommand";
import {
  openChatPullRequestInSidebar,
  requestPullRequestLink,
  useShowsPullRequestTabsFor,
} from "./linkRequests";
import { chatPullRequestTarget, knownPullRequestDetails, LINK_PENDING_REASON } from "./model";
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
  const {
    availability: link,
    linked,
    state: linkState,
  } = useLinkToSession(sessionId, target?.url ?? null);
  // Only a chat whose sidebar shows pull request tabs offers to open one there; it's asked
  // by session, so a focused link's ⌘K row, mounted with the shell, answers as its chat would.
  const workspaceTab = useShowsPullRequestTabsFor(sessionId);
  // Removing it needs the same access as in the session's list, and waits for a removal under way.
  const canChange = useCanChangePullRequests(sessionId);
  const unlinkPending = useSessionUnlinkPending(sessionId);
  const { mutateAsync: unlink } = useUnlinkSessionPr(sessionId);
  // An unlink names the link as the session knows it, stored list first, which may be written
  // unlike the chat's.
  const linkedUrl = useMemo(() => {
    const key = target ? pullRequestKey(target.url) : null;
    return (
      knownPullRequests.linked.find((pr) => pullRequestKey(pr.url) === key)?.url ?? target?.url
    );
  }, [knownPullRequests, target]);
  // A link still being checked would store the PR after a removal, so removal waits for it.
  const linking = linkState.status === "pending";
  let removal: PullRequestCommandFacts["removal"] = "hidden";
  if (linked && canChange) removal = unlinkPending || linking ? "pending" : "available";
  const removalPendingReason = linking ? LINK_PENDING_REASON : undefined;

  return useMemo(() => {
    if (!target) return [];
    const label = pullRequestShortLabel(
      target.url,
      gitProviderCopy(target.provider, undefined, target.providerDisplay).prNumberPrefix,
    );
    const handlers = {
      conversationId: sessionId,
      // A chat link's link reports itself in a toast and shows the PR where its chat is.
      link: () => requestPullRequestLink(sessionId, target.url),
      openInWorkspace: () => void openChatPullRequestInSidebar(sessionId, target.url),
      // The menu has closed by the time it answers, so its toast hangs off the removal itself.
      remove: () =>
        void unlink(linkedUrl ?? target.url).then(
          () => showToast(`Removed ${label} from this session`),
          (error: unknown) =>
            toast.error(`Couldn’t remove ${label}`, {
              description: error instanceof Error ? error.message : String(error),
            }),
        ),
    };
    return pullRequestCommands(target, {
      openable: false,
      reviewSite: null,
      removal,
      removalPendingReason,
      // A menu that offers removing the PR already says it's linked, so it doesn't offer linking.
      link: removal === "hidden" ? link : HIDDEN,
      workspaceTab,
    })
      .filter(({ availability }) => isCommandListed(availability))
      .map((command) => ({ command, run: () => runPullRequestCommand(command, handlers) }));
  }, [target, link, sessionId, workspaceTab, removal, removalPendingReason, unlink, linkedUrl]);
}
