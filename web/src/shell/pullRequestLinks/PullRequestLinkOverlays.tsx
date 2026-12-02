// ⌘K offers the command only where the session shows the new page: the classic page reads its
// PRs through other queries, which a link made here wouldn't refresh.

import { GitPullRequestIcon } from "lucide-react";
import { useMemo } from "react";

import type { Conversation } from "@/hooks/useConversations";
import { useCachedPullRequestInfo } from "@/newPullRequestPage/hooks/usePullRequests";
import { usePullRequestPageRoute } from "@/pullRequestPage/pullRequestPageRoute";
import {
  type CommandAvailability,
  type PaletteCommand,
  usePaletteCommands,
} from "@/store/paletteCommands";
import {
  LINK_PULL_REQUEST_COMMAND_LABEL,
  LINK_PULL_REQUEST_KEYWORDS,
  openPullRequestAttach,
} from "@/store/pullRequestAttach";

import { AttachPullRequestDialog } from "../AttachPullRequestDialog";
import { useLinkPullRequestAvailability } from "../linkPullRequestAvailability";
import { useLinkNeedsHostReason } from "./useLinkNeedsHostReason";

export const LINK_PULL_REQUEST_PALETTE_SOURCE = "pull-request-link";

export function PullRequestLinkOverlays({
  conversations,
  sessionId,
}: {
  conversations?: readonly Conversation[];
  /** The session in view, which ⌘K links a PR to; none lists no command. */
  sessionId: string | undefined;
}) {
  return (
    <>
      {sessionId && <LinkPullRequestPaletteCommand sessionId={sessionId} />}
      <AttachPullRequestDialog conversations={conversations} />
    </>
  );
}

function LinkPullRequestPaletteCommand({ sessionId }: { sessionId: string }) {
  const access = useLinkPullRequestAvailability(sessionId);
  // As the panel's Link a PR does: edit access first, then whether the host can verify the link.
  // The cached info only adds a failed read's offline signal; ⌘K reads nothing itself.
  const hostReason = useLinkNeedsHostReason(sessionId, useCachedPullRequestInfo(sessionId));
  const availability = useMemo<CommandAvailability>(
    () =>
      access.available === false || hostReason === null
        ? access
        : { available: false, reason: hostReason },
    [access, hostReason],
  );
  // The same route check as the page itself, so the command follows the page that shows.
  const route = usePullRequestPageRoute(sessionId);
  const showsNewPage = route !== null && route !== "loading";
  const commands = useMemo<PaletteCommand[]>(
    () =>
      showsNewPage
        ? [
            {
              // Bound to the session, so a row accepted after switching sessions does nothing.
              id: `link-pull-request:${sessionId}`,
              label: LINK_PULL_REQUEST_COMMAND_LABEL,
              icon: GitPullRequestIcon,
              keywords: [...LINK_PULL_REQUEST_KEYWORDS],
              availability,
              // Opens once the palette has closed and returned focus, so cancelling returns it there.
              movesFocus: true,
              run: () => openPullRequestAttach(sessionId),
            },
          ]
        : [],
    [sessionId, availability, showsNewPage],
  );
  usePaletteCommands(LINK_PULL_REQUEST_PALETTE_SOURCE, "Pull requests", commands);
  return null;
}
