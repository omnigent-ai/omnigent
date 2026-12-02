// The "Link a pull request" picker and its ⌘K command, mounted once with Pull Requests v2.
// The Pull Requests list's header button and ⌘K open the picker for the session in view.
// ⌘K offers it only where the session shows the new page: a session whose host doesn't serve
// the page's methods shows the classic one, which reads its PRs through other queries.

import { GitPullRequestIcon } from "lucide-react";
import { useMemo } from "react";

import type { Conversation } from "@/hooks/useConversations";
import { usePullRequestPageRoute } from "@/pullRequestPage/pullRequestPageRoute";
import { type PaletteCommand, usePaletteCommands } from "@/store/paletteCommands";
import {
  LINK_PULL_REQUEST_COMMAND_LABEL,
  LINK_PULL_REQUEST_KEYWORDS,
  openPullRequestAttach,
} from "@/store/pullRequestAttach";

import { AttachPullRequestDialog } from "../AttachPullRequestDialog";
import { useLinkPullRequestAvailability } from "../linkPullRequestAvailability";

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
  const availability = useLinkPullRequestAvailability(sessionId);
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
