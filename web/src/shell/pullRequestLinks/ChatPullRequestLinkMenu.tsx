// A chat PR link's right-click menu (long-press on touch, Shift+F10 or the Menu
// key from the keyboard): open it where its click doesn't, link it to the chat's session, or copy it.
// The app's menu replaces the browser's or desktop shell's for these links only.

import { type ReactElement, useMemo } from "react";

import {
  ContextMenu,
  ContextMenuContent,
  ContextMenuItem,
  ContextMenuSeparator,
  ContextMenuTrigger,
} from "@/components/ui/context-menu";
import { SessionActionMenuItem } from "@/components/SessionActionMenuItem";
import type { CodeHostPullRequest } from "@/lib/codeHosts";
import {
  pullRequestOpenIntentPreference,
  usePullRequestOpenPolicy,
} from "@/lib/pullRequestOpenDestination";

import { PULL_REQUEST_COMMAND_ICONS } from "../pullRequestCommands/icons";
import { useShowPullRequests, useShowsPullRequestTabs } from "../FileViewerContext";
import { useFocusedPullRequestLinkSource, useRegisterPullRequestTabOpener } from "./linkRequests";
import { leadWithOtherDestination } from "./pullRequestLinkOpening";
import { useChatPullRequestLinkCommands } from "./useChatPullRequestLinkCommands";

export function ChatPullRequestLinkMenu({
  sessionId,
  url,
  pullRequest,
  disabled = false,
  children,
}: {
  /**
   * Keeps the menu shut and ⌘K's actions off, as for a link in a reply still streaming in; the
   * link stays the same.
   */
  disabled?: boolean;
  /** The chat's session; without one the link keeps the platform's menu. */
  sessionId: string | undefined;
  url: string;
  /** The PR as the chat recognized it, where the URL alone wouldn't say, as on an Enterprise host. */
  pullRequest?: CodeHostPullRequest;
  children: ReactElement;
}) {
  // ⌘K offers nothing for a disabled link either; once it's enabled, a focused one gets it in place.
  const focusTarget = useMemo(
    () => (sessionId && !disabled ? { sessionId, url, pullRequest } : null),
    [sessionId, url, pullRequest, disabled],
  );
  const onFocus = useFocusedPullRequestLinkSource(focusTarget);
  // A link finishing later shows its pull request in this chat's own pane.
  useRegisterPullRequestTabOpener(sessionId, useShowPullRequests(), useShowsPullRequestTabs());
  if (!sessionId) return children;
  return (
    <ContextMenu>
      <ContextMenuTrigger asChild onFocus={onFocus} disabled={disabled}>
        {children}
      </ContextMenuTrigger>
      <ContextMenuContent data-testid="chat-pull-request-link-menu">
        <ChatPullRequestLinkMenuItems sessionId={sessionId} url={url} pullRequest={pullRequest} />
      </ContextMenuContent>
    </ContextMenu>
  );
}

/** Mounted only while the menu is open, so links at rest read nothing. */
function ChatPullRequestLinkMenuItems({
  sessionId,
  url,
  pullRequest,
}: {
  sessionId: string;
  url: string;
  pullRequest?: CodeHostPullRequest;
}) {
  // The link's click already opens it where the user chose, so the menu offers the other place.
  const intent = pullRequestOpenIntentPreference.use();
  const automatic = usePullRequestOpenPolicy();
  const commands = leadWithOtherDestination(
    useChatPullRequestLinkCommands(sessionId, url, pullRequest),
    { intent, automatic },
  );
  return commands.flatMap(({ command, run }, index) => {
    const Icon = PULL_REQUEST_COMMAND_ICONS[command.id];
    const { availability } = command;
    const item = (
      <SessionActionMenuItem
        key={command.id}
        Item={ContextMenuItem}
        data-testid={`chat-pull-request-link-${command.id}`}
        disabledReason={availability.available ? undefined : availability.reason}
        onSelect={run}
      >
        <Icon aria-hidden />
        {command.menuLabel}
      </SessionActionMenuItem>
    );
    const separate = index > 0 && commands[index - 1].command.section !== command.section;
    return separate ? [<ContextMenuSeparator key={`separator:${command.id}`} />, item] : [item];
  });
}
