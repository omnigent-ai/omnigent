// Runs links asked for from chat PR links' menus and ⌘K, and offers the focused
// link's actions in ⌘K. Mounted once in the shell, so a link finishes, and says
// how it went, even after its menu closed or the user moved to another session.

import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useMemo, useRef, useState } from "react";
import { toast } from "sonner";

import { showToast } from "@/components/ui/toast";
import { useAttachSessionPullRequest } from "@/hooks/useAttachSessionPullRequest";
import type { CodeHostPullRequest } from "@/lib/codeHosts";
import { gitProviderCopy } from "@/lib/gitProviders";
import { linkPullRequestAttempt } from "@/store/pullRequestAttach";
import { type PaletteCommand, usePaletteCommands } from "@/store/paletteCommands";

import { pullRequestShortLabel } from "../attachPullRequestItems";
import { PULL_REQUEST_COMMAND_ICONS } from "../pullRequestCommands/icons";
import {
  type PullRequestLinkRequest,
  takePullRequestLinkRequest,
  useFocusedPullRequestLink,
  usePullRequestLinkRequests,
} from "./linkRequests";
import { chatPullRequestTarget } from "./model";
import { showLinkedPullRequest } from "./showLinkedPullRequest";
import { useChatPullRequestLinkCommands } from "./useChatPullRequestLinkCommands";

export function PullRequestLinkHost() {
  // A started request leaves the queue, so the runner keeps its own copy.
  const queued = usePullRequestLinkRequests((state) => state.request);
  const [request, setRequest] = useState<PullRequestLinkRequest | null>(null);
  useEffect(() => {
    if (!queued) return;
    takePullRequestLinkRequest(queued);
    setRequest(queued);
  }, [queued]);
  const focused = useFocusedPullRequestLink();
  return (
    <>
      {request && <PullRequestLinkRunner key={request.key} request={request} />}
      {focused && (
        <FocusedPullRequestLinkCommands
          key={`${focused.sessionId}:${focused.url}`}
          sessionId={focused.sessionId}
          url={focused.url}
          pullRequest={focused.pullRequest}
        />
      )}
    </>
  );
}

function PullRequestLinkRunner({ request }: { request: PullRequestLinkRequest }) {
  const { sessionId, url } = request;
  const attach = useAttachSessionPullRequest(sessionId);
  const queryClient = useQueryClient();
  const started = useRef(false);

  useEffect(() => {
    if (started.current) return;
    started.current = true;
    const target = chatPullRequestTarget(url);
    const label = pullRequestShortLabel(
      url,
      gitProviderCopy(target?.provider, undefined, undefined).prNumberPrefix,
    );
    void linkPullRequestAttempt(sessionId, url, attach.mutateAsync).then((outcome) => {
      if (outcome.status === "linked") {
        showToast(`Linked ${label}`);
        // Its chat, routed or in a grid pane, shows it if it's still on screen.
        showLinkedPullRequest(queryClient, sessionId, outcome.url, "open");
      } else if (outcome.status === "failed") {
        toast.error(`Couldn’t link ${label}`, { description: outcome.message });
      } else if (outcome.status === "busy") {
        toast(`Wait for the pull request being linked to finish, then try again.`);
      }
    });
    // Each request runs once, against the session it was made in.
  }, [sessionId, url, attach.mutateAsync, queryClient]);
  return null;
}

/** Offers the focused chat PR link's actions in ⌘K, from the same commands as its menu. */
function FocusedPullRequestLinkCommands({
  sessionId,
  url,
  pullRequest,
}: {
  sessionId: string;
  url: string;
  pullRequest?: CodeHostPullRequest;
}) {
  const commands = useChatPullRequestLinkCommands(sessionId, url, pullRequest);
  const paletteCommands = useMemo<PaletteCommand[]>(
    () =>
      commands.map(({ command, run }) => ({
        id: `${command.id}:${url}`,
        label: command.paletteLabel,
        icon: PULL_REQUEST_COMMAND_ICONS[command.id],
        keywords: [...command.keywords],
        availability: command.availability,
        // A command that shows something closes ⌘K first, so focus can land there.
        ...(command.movesFocus ? { movesFocus: true } : {}),
        run,
      })),
    [commands, url],
  );
  usePaletteCommands(`pull-request-link:${sessionId}:${url}`, "Pull request link", paletteCommands);
  return null;
}
