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

/** How a session's chat wraps, opens and offers its PR links, each as the chat recognized it. */
export function useChatPullRequestLinkBehavior(
  sessionId: string,
): PullRequestReferenceLinkBehavior {
  // Read here, so a card knows its action before it decides whether to show at all.
  const workspaceTab = useShowsPullRequestTabsFor(sessionId);
  const intent = pullRequestOpenIntentPreference.use();
  const automatic = usePullRequestOpenPolicy();
  return useMemo(
    () =>
      pullRequestLinkBehavior({
        conversationId: sessionId,
        facts: { workspaceTab, intent, automatic },
        openInWorkspace: (url) => void openChatPullRequestInSidebar(sessionId, url),
        wrapTrigger: (pullRequest, trigger) => (
          <ChatPullRequestLinkMenu
            sessionId={sessionId}
            url={pullRequest.url}
            pullRequest={pullRequest}
          >
            {trigger}
          </ChatPullRequestLinkMenu>
        ),
      }),
    [sessionId, workspaceTab, intent, automatic],
  );
}
