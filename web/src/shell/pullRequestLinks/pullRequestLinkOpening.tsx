// Where a PR link opens on a plain click, wherever it's drawn: the user's choice where it can open
// there, else Automatic's policy. The click runs the command that opens it at that destination,
// the same one menus and ⌘K run, and the link's hover card offers the other place.

import { ChevronRightIcon } from "lucide-react";
import type { MouseEvent, ReactElement } from "react";

import { Button } from "@/components/ui/button";
import type { CodeHostPullRequest } from "@/lib/codeHosts";
import { followLinkWithPopupFallback, parseHttpUrl } from "@/lib/openLinkInApp";
import {
  ALTERNATE_PULL_REQUEST_OPEN_DESTINATION,
  PULL_REQUEST_OPEN_DESTINATIONS,
  type PullRequestOpenDestination,
  type PullRequestOpenIntent,
  resolvePullRequestOpenDestination,
} from "@/lib/pullRequestOpenDestination";
import type { PullRequestReferenceLinkBehavior } from "@/shell/pullRequestReferences/PullRequestReferenceLink";

import { PULL_REQUEST_COMMAND_ICONS } from "../pullRequestCommands/icons";
import {
  type PullRequestCommand,
  type PullRequestCommandId,
  pullRequestCommands,
} from "../pullRequestCommands/model";
import { runPullRequestCommand } from "../pullRequestCommands/runPullRequestCommand";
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

/** What a link whose click opens it in the sidebar says about that, in its title and description. */
export const OPENS_IN_SIDEBAR_DESCRIPTION = "Opens in the workspace sidebar";

/** Where a PR link opens: the command a plain click runs, and the one its card offers. */
export interface PullRequestLinkOpening {
  destination: PullRequestOpenDestination;
  click: PullRequestCommand;
  /** The other destination, where it can open; null keeps the card without an action. */
  card: PullRequestCommand | null;
}

/** What decides where a view's PR links open. */
export interface PullRequestLinkOpeningFacts {
  /** Whether the view's sidebar can show the PR in a tab of its own. */
  workspaceTab: boolean;
  intent: PullRequestOpenIntent;
  automatic: PullRequestOpenDestination;
}

/**
 * Where a PR link opens, from the user's choice, Automatic's policy and what the view can show:
 * Omnigent where its sidebar shows PR tabs. Null for a link that isn't a PR's.
 */
export function pullRequestLinkOpening(
  pullRequest: CodeHostPullRequest,
  {
    workspaceTab,
    intent,
    automatic,
    linkHref,
  }: PullRequestLinkOpeningFacts & {
    /** The page the link names, such as the PR's Files tab, which opening it on its host keeps. */
    linkHref?: string;
  },
): PullRequestLinkOpening | null {
  const target = chatPullRequestTarget(pullRequest.url, pullRequest);
  if (!target) return null;
  const commands = pullRequestCommands(linkHref ? { ...target, linkUrl: linkHref } : target, {
    openable: false,
    reviewSite: null,
    removal: "hidden",
    workspaceTab,
  });
  const destination = clickDestination(commands, { intent, automatic });
  const click = commandAt(commands, destination);
  if (!click) return null;
  return {
    destination,
    click,
    card: commandAt(commands, ALTERNATE_PULL_REQUEST_OPEN_DESTINATION[destination]),
  };
}

/** The available command opening the PR at `destination`, or null. */
function commandAt(
  commands: readonly PullRequestCommand[],
  destination: PullRequestOpenDestination,
): PullRequestCommand | null {
  return (
    commands.find(
      (command) =>
        command.id === DESTINATION_COMMANDS[destination] && command.availability.available,
    ) ?? null
  );
}

/** Where a plain click opens the PR, among the places `commands` can open it. */
function clickDestination(
  commands: readonly PullRequestCommand[],
  { intent, automatic }: Pick<PullRequestLinkOpeningFacts, "intent" | "automatic">,
): PullRequestOpenDestination {
  const available = new Set(
    PULL_REQUEST_OPEN_DESTINATIONS.filter((destination) => commandAt(commands, destination)),
  );
  return resolvePullRequestOpenDestination({ intent, automatic, available });
}

/**
 * A link menu's commands without the one its plain click runs, led by the one opening the PR at
 * the other destination; the rest keep their order.
 */
export function leadWithOtherDestination<Entry extends { command: PullRequestCommand }>(
  entries: readonly Entry[],
  facts: Pick<PullRequestLinkOpeningFacts, "intent" | "automatic">,
): Entry[] {
  const commands = entries.map(({ command }) => command);
  const destination = clickDestination(commands, facts);
  const otherCommand = commandAt(commands, ALTERNATE_PULL_REQUEST_OPEN_DESTINATION[destination]);
  const other = entries.find(({ command }) => command === otherCommand);
  const rest = entries.filter(
    (entry) => entry !== other && entry.command.id !== DESTINATION_COMMANDS[destination],
  );
  return other ? [other, ...rest] : rest;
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

/** A hover card's one action, on the right of its foot. */
function CardAction({
  conversationId,
  command,
  openInWorkspace,
}: {
  conversationId: string;
  command: PullRequestCommand;
  openInWorkspace: () => void;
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
      onClick={() => runPullRequestCommand(command, { conversationId, openInWorkspace })}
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

const asWritten = (_pullRequest: CodeHostPullRequest, trigger: ReactElement) => trigger;

/**
 * How a view's PR links open: a plain click where `facts` say, a card offering the other place,
 * and a title saying so where the click doesn't open the link itself. `openInWorkspace` shows a
 * PR in the view's sidebar; `wrapTrigger` adds the view's own menu.
 */
export function pullRequestLinkBehavior({
  conversationId,
  facts,
  openInWorkspace,
  wrapTrigger = asWritten,
}: {
  /** The session the links act for, whose in-app browser a link on its host may open in. */
  conversationId: string;
  facts: PullRequestLinkOpeningFacts;
  openInWorkspace: (url: string) => void;
  wrapTrigger?: PullRequestReferenceLinkBehavior["wrapTrigger"];
}): PullRequestReferenceLinkBehavior {
  const opening = (pullRequest: CodeHostPullRequest, linkHref?: string) =>
    pullRequestLinkOpening(pullRequest, { ...facts, linkHref });
  return {
    wrapTrigger,
    onClick: (pullRequest, event) => {
      const linkHref = event.currentTarget.href;
      const click = opening(pullRequest, linkHref)?.click;
      if (!click) return;
      openPullRequestOnPlainClick(event, click, {
        linkHref,
        conversationId,
        // The clicked URL, so a PR view's link to another PR's Files or Commits opens that section.
        openInWorkspace: () => openInWorkspace(linkHref),
      });
    },
    cardAction: (pullRequest, linkHref) => {
      const command = opening(pullRequest, linkHref)?.card;
      return command ? (
        <CardAction
          conversationId={conversationId}
          command={command}
          openInWorkspace={() => openInWorkspace(linkHref ?? pullRequest.url)}
        />
      ) : null;
    },
    clickDescription: (pullRequest) =>
      opening(pullRequest)?.destination === "omnigent" ? OPENS_IN_SIDEBAR_DESCRIPTION : undefined,
  };
}
