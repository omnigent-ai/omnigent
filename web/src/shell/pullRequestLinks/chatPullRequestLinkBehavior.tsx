// What a PR link in a session's chat adds as a PR reference: its menu (with ⌘K while focused)
// around the link, a plain click that opens it where the user chose, and its hover card's one
// action, which offers the other place. The same commands back all three.

import { useMemo } from "react";

import {
  pullRequestOpenIntentPreference,
  usePullRequestOpenPolicy,
} from "@/lib/pullRequestOpenDestination";
import type { PullRequestReferenceLinkBehavior } from "@/shell/pullRequestReferences/PullRequestReferenceLink";

import { ChatPullRequestLinkMenu } from "./ChatPullRequestLinkMenu";
import { openChatPullRequestInSidebar, useShowsPullRequestTabsFor } from "./linkRequests";
import { pullRequestLinkBehavior } from "./pullRequestLinkOpening";

/** An inactive link's behavior adds nothing: its own click stays, and it has no card or hint. */
const INACTIVE: Pick<
  PullRequestReferenceLinkBehavior,
  "onClick" | "cardAction" | "clickDescription"
> = {
  onClick: () => {},
  cardAction: () => null,
  clickDescription: () => undefined,
};

/**
 * How a session's chat wraps, opens and offers its PR links, each as the chat recognized it. An
 * inactive one, for a reply still streaming in, keeps the same menu shut and adds nothing else.
 */
export function useChatPullRequestLinkBehavior(
  sessionId: string,
  { active = true }: { active?: boolean } = {},
): PullRequestReferenceLinkBehavior {
  // Read here, so a card knows its action before it decides whether to show at all.
  const workspaceTab = useShowsPullRequestTabsFor(sessionId);
  const intent = pullRequestOpenIntentPreference.use();
  const automatic = usePullRequestOpenPolicy();
  return useMemo(() => {
    const behavior = pullRequestLinkBehavior({
      conversationId: sessionId,
      facts: { workspaceTab, intent, automatic },
      openInWorkspace: (url) => void openChatPullRequestInSidebar(sessionId, url),
      // The same menu either way, so a link focused as its reply finishes keeps its focus.
      wrapTrigger: (pullRequest, trigger) => (
        <ChatPullRequestLinkMenu
          sessionId={sessionId}
          url={pullRequest.url}
          pullRequest={pullRequest}
          disabled={!active}
        >
          {trigger}
        </ChatPullRequestLinkMenu>
      ),
    });
    return active ? behavior : { ...behavior, ...INACTIVE };
  }, [sessionId, workspaceTab, intent, automatic, active]);
}
