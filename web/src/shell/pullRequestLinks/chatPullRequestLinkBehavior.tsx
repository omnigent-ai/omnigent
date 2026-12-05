// What a PR link in a session's chat adds as a PR reference: its menu (with ⌘K while focused)
// around the link, and its hover card's one action. The same commands back both.

import { ChevronRightIcon } from "lucide-react";
import { type ReactElement, useMemo } from "react";

import { Button } from "@/components/ui/button";
import type { CodeHostPullRequest } from "@/lib/codeHosts";
import type { PullRequestReferenceLinkBehavior } from "@/shell/pullRequestReferences/PullRequestReferenceLink";

import { PULL_REQUEST_COMMAND_ICONS } from "../pullRequestCommands/icons";
import { type PullRequestCommand, pullRequestCommands } from "../pullRequestCommands/model";
import { runPullRequestCommand } from "../pullRequestCommands/runPullRequestCommand";
import { ChatPullRequestLinkMenu } from "./ChatPullRequestLinkMenu";
import { openChatPullRequestInSidebar, useShowsPullRequestTabsFor } from "./linkRequests";
import { chatPullRequestTarget } from "./model";

/**
 * What a PR link's hover card offers, from the commands its menu has: Open in Sidebar where the
 * chat shows PR tabs, else Open on its host, so a card is never without a way on. Null where
 * neither applies.
 */
export function cardCommand(
  pullRequest: CodeHostPullRequest,
  workspaceTab: boolean,
): PullRequestCommand | null {
  const target = chatPullRequestTarget(pullRequest.url, pullRequest);
  if (!target) return null;
  const commands = pullRequestCommands(target, {
    openable: false,
    reviewSite: null,
    removal: "hidden",
    workspaceTab,
  });
  const available = (id: PullRequestCommand["id"]) =>
    commands.find((command) => command.id === id && command.availability.available) ?? null;
  return available("open-in-workspace") ?? available("open-on-provider");
}

/** The card's one action, on the right of its foot. */
function CardAction({
  sessionId,
  pullRequest,
  command,
}: {
  sessionId: string;
  pullRequest: CodeHostPullRequest;
  command: PullRequestCommand;
}) {
  const Icon = PULL_REQUEST_COMMAND_ICONS[command.id];
  return (
    <Button
      type="button"
      variant="ghost"
      size="xs"
      className="group/card-action -mr-1.5"
      data-testid={
        command.id === "open-in-workspace"
          ? "pull-request-reference-open-in-sidebar"
          : "pull-request-reference-open-on-provider"
      }
      onClick={() =>
        runPullRequestCommand(command, {
          conversationId: sessionId,
          openInWorkspace: () => void openChatPullRequestInSidebar(sessionId, pullRequest.url),
        })
      }
    >
      <Icon aria-hidden />
      {command.buttonLabel ?? command.menuLabel}
      <ChevronRightIcon
        aria-hidden
        data-icon="inline-end"
        className="size-3 text-muted-foreground transition-transform duration-150 group-hover/card-action:translate-x-0.5 group-focus-visible/card-action:translate-x-0.5 motion-reduce:transition-none"
      />
    </Button>
  );
}

/** The menu and card action a session's chat gives its PR links; a click keeps the link's own. */
export type ChatPullRequestLinkBehavior = Pick<
  PullRequestReferenceLinkBehavior,
  "wrapTrigger" | "cardAction"
>;

/** How a session's chat wraps and offers its PR links, each as the chat recognized it. */
export function useChatPullRequestLinkBehavior(sessionId: string): ChatPullRequestLinkBehavior {
  // Read here, so a card knows its action before it decides whether to show at all.
  const workspaceTab = useShowsPullRequestTabsFor(sessionId);
  return useMemo(
    () => ({
      wrapTrigger: (pullRequest: CodeHostPullRequest, trigger: ReactElement) => (
        <ChatPullRequestLinkMenu
          sessionId={sessionId}
          url={pullRequest.url}
          pullRequest={pullRequest}
        >
          {trigger}
        </ChatPullRequestLinkMenu>
      ),
      cardAction: (pullRequest: CodeHostPullRequest) => {
        const command = cardCommand(pullRequest, workspaceTab);
        return command ? (
          <CardAction sessionId={sessionId} pullRequest={pullRequest} command={command} />
        ) : null;
      },
    }),
    [sessionId, workspaceTab],
  );
}
