// What a PR link in a session's chat adds as a PR reference: its menu (with ⌘K while focused)
// around the link, a plain click that opens it where the user chose, and its hover card's one
// action, which offers the other place. The same commands back all three.

import { ChevronRightIcon } from "lucide-react";
import { type MouseEvent, type ReactElement, useMemo } from "react";

import { Button } from "@/components/ui/button";
import type { CodeHostPullRequest } from "@/lib/codeHosts";
import { followLinkWithPopupFallback, parseHttpUrl } from "@/lib/openLinkInApp";
import {
  ALTERNATE_PULL_REQUEST_OPEN_DESTINATION,
  PULL_REQUEST_OPEN_DESTINATIONS,
  type PullRequestOpenDestination,
  type PullRequestOpenIntent,
  pullRequestOpenIntentPreference,
  resolvePullRequestOpenDestination,
  usePullRequestOpenPolicy,
} from "@/lib/pullRequestOpenDestination";
import type { PullRequestReferenceLinkBehavior } from "@/shell/pullRequestReferences/PullRequestReferenceLink";

import { PULL_REQUEST_COMMAND_ICONS } from "../pullRequestCommands/icons";
import {
  type PullRequestCommand,
  type PullRequestCommandId,
  pullRequestCommands,
} from "../pullRequestCommands/model";
import { runPullRequestCommand } from "../pullRequestCommands/runPullRequestCommand";
import { ChatPullRequestLinkMenu } from "./ChatPullRequestLinkMenu";
import { openChatPullRequestInSidebar, useShowsPullRequestTabsFor } from "./linkRequests";
import { chatPullRequestTarget } from "./model";

type LinkClick = Pick<
  MouseEvent,
  "defaultPrevented" | "button" | "shiftKey" | "altKey" | "metaKey" | "ctrlKey" | "preventDefault"
>;

/** The command that opens a pull request at each destination, the same one its menu and ⌘K run. */
const DESTINATION_COMMANDS: Record<PullRequestOpenDestination, PullRequestCommandId> = {
  omnigent: "open-in-workspace",
  github: "open-on-provider",
};

/** Where a chat's PR link opens: the command a plain click runs, and the one its card offers. */
export interface ChatPullRequestOpening {
  destination: PullRequestOpenDestination;
  click: PullRequestCommand;
  /** The other destination, where it can open; null keeps the card without an action. */
  card: PullRequestCommand | null;
}

/**
 * Where a chat's PR link opens, from the user's choice, Automatic's policy and what this chat can
 * show: Omnigent where its sidebar shows PR tabs. Null for a link that isn't a PR's.
 */
export function chatPullRequestOpening(
  pullRequest: CodeHostPullRequest,
  {
    workspaceTab,
    intent,
    automatic,
    linkHref,
  }: {
    workspaceTab: boolean;
    intent: PullRequestOpenIntent;
    automatic: PullRequestOpenDestination;
    /** The page the link names, such as the PR's Files tab, which opening it on its host keeps. */
    linkHref?: string;
  },
): ChatPullRequestOpening | null {
  const target = chatPullRequestTarget(pullRequest.url, pullRequest);
  if (!target) return null;
  const commands = pullRequestCommands(linkHref ? { ...target, linkUrl: linkHref } : target, {
    openable: false,
    reviewSite: null,
    removal: "hidden",
    workspaceTab,
  });
  const at = (destination: PullRequestOpenDestination) =>
    commands.find(
      (command) =>
        command.id === DESTINATION_COMMANDS[destination] && command.availability.available,
    ) ?? null;
  const available = new Set(
    PULL_REQUEST_OPEN_DESTINATIONS.filter((destination) => at(destination)),
  );
  const destination = resolvePullRequestOpenDestination({ intent, automatic, available });
  const click = at(destination);
  if (!click) return null;
  return {
    destination,
    click,
    card: at(ALTERNATE_PULL_REQUEST_OPEN_DESTINATION[destination]),
  };
}

/**
 * Open a plain click's PR where `command` opens it. A command with a page of its own leaves the
 * link's click alone when that page is the link's, else follows it; modified clicks keep theirs.
 */
export function openPullRequestOnPlainClick(
  event: LinkClick,
  command: PullRequestCommand,
  {
    linkHref,
    conversationId,
    openInWorkspace,
  }: { linkHref: string; conversationId: string; openInWorkspace: () => void },
): void {
  if (event.defaultPrevented || event.button !== 0) return;
  if (event.shiftKey || event.altKey || event.metaKey || event.ctrlKey) return;
  if (command.href !== undefined) {
    if (command.href !== parseHttpUrl(linkHref)?.href) {
      followLinkWithPopupFallback(event, command.href, conversationId);
    }
    return;
  }
  event.preventDefault();
  runPullRequestCommand(command, { conversationId, openInWorkspace });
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

/** How a session's chat wraps, opens and offers its PR links, and what a click's link says. */
export interface ChatPullRequestLinkBehavior extends PullRequestReferenceLinkBehavior {
  /** What a plain click does, for the link's title; undefined where it opens the link itself. */
  clickTitle: (pullRequest: CodeHostPullRequest) => string | undefined;
}

/** How a session's chat wraps, opens and offers its PR links, each as the chat recognized it. */
export function useChatPullRequestLinkBehavior(sessionId: string): ChatPullRequestLinkBehavior {
  // Read here, so a card knows its action before it decides whether to show at all.
  const workspaceTab = useShowsPullRequestTabsFor(sessionId);
  const intent = pullRequestOpenIntentPreference.use();
  const automatic = usePullRequestOpenPolicy();
  return useMemo(() => {
    const opening = (pullRequest: CodeHostPullRequest, linkHref?: string) =>
      chatPullRequestOpening(pullRequest, { workspaceTab, intent, automatic, linkHref });
    const openInWorkspace = (pullRequest: CodeHostPullRequest) => () =>
      void openChatPullRequestInSidebar(sessionId, pullRequest.url);
    return {
      wrapTrigger: (pullRequest: CodeHostPullRequest, trigger: ReactElement) => (
        <ChatPullRequestLinkMenu
          sessionId={sessionId}
          url={pullRequest.url}
          pullRequest={pullRequest}
        >
          {trigger}
        </ChatPullRequestLinkMenu>
      ),
      onClick: (pullRequest: CodeHostPullRequest, event: MouseEvent<HTMLAnchorElement>) => {
        const linkHref = event.currentTarget.href;
        const click = opening(pullRequest, linkHref)?.click;
        if (!click) return;
        openPullRequestOnPlainClick(event, click, {
          linkHref,
          conversationId: sessionId,
          openInWorkspace: openInWorkspace(pullRequest),
        });
      },
      cardAction: (pullRequest: CodeHostPullRequest) => {
        const command = opening(pullRequest)?.card;
        return command ? (
          <CardAction sessionId={sessionId} pullRequest={pullRequest} command={command} />
        ) : null;
      },
      clickTitle: (pullRequest: CodeHostPullRequest) =>
        opening(pullRequest)?.destination === "omnigent"
          ? "Opens in the workspace sidebar"
          : undefined,
    };
  }, [sessionId, workspaceTab, intent, automatic]);
}
