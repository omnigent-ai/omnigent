// A small button after a PR mentioned in chat that the session doesn't link yet, which links
// it. Only the session's owner sees it: the server lets no one else change its PRs.

import { useQueryClient } from "@tanstack/react-query";
import { AlertCircleIcon, LinkIcon, Loader2Icon } from "lucide-react";
import type React from "react";
import { useContext, useId } from "react";

import { ConversationScopeContext } from "@/components/chat/conversationScope";
import { showToast } from "@/components/ui/toast";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { useCanChangePullRequests } from "@/hooks/usePermissions";
import { pullRequestInfoQueryKey } from "@/hooks/usePullRequests";
import { useSession } from "@/hooks/useSession";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isTempConvId } from "@/lib/tempConversationId";
import { cn } from "@/lib/utils";
import { pullRequestShortLabel } from "@/shell/attachPullRequestItems";
import { storesSessionPullRequests } from "@/newPullRequestPage/hooks/useSessionPullRequests";
import { useFileViewerConversationId } from "@/shell/FileViewerContext";
import {
  chatLinkOutcomeMessage,
  chatOffersPullRequestLinks,
  chatShowsLinkButton,
} from "@/shell/pullRequestLinks/model";
import { useSessionPullRequestLinker } from "@/shell/pullRequestLinks/useLinkToSession";

/** A PR link in chat, followed by its link button where the session doesn't link it. */
export function LinkablePullRequestReference({
  url,
  children,
}: {
  url: string;
  children: React.ReactNode;
}) {
  // A side chat's PRs could belong to it or to its parent, so it offers none.
  const scoped = useContext(ConversationScopeContext);
  const sessionId = useFileViewerConversationId();
  const offered = scoped === null && !!sessionId && !isTempConvId(sessionId);
  // Always wrapped, so the link never remounts.
  return (
    <span className="group/prref">
      {children}
      {offered && <SessionLinkGate sessionId={sessionId} url={url} />}
    </span>
  );
}

function SessionLinkGate({ sessionId, url }: { sessionId: string; url: string }) {
  const { session } = useSession(sessionId);
  // Without the server's list, only chat's info could say what's linked, and it counts branch PRs.
  const storesList = storesSessionPullRequests(useServerInfo());
  if (!storesList || !session || !chatOffersPullRequestLinks(session)) return null;
  return <OwnerLinkGate sessionId={sessionId} url={url} />;
}

function OwnerLinkGate({ sessionId, url }: { sessionId: string; url: string }) {
  return useCanChangePullRequests(sessionId) ? (
    <ChatPullRequestLinkButton sessionId={sessionId} url={url} />
  ) : null;
}

function ChatPullRequestLinkButton({ sessionId, url }: { sessionId: string; url: string }) {
  const queryClient = useQueryClient();
  const linker = useSessionPullRequestLinker(sessionId, { retryOnMount: false });
  const descriptionId = useId();
  const state = linker.stateOf(url);
  if (
    !chatShowsLinkButton({
      membershipKnown: linker.storedListLoaded,
      linked: linker.linkedOf(url),
      state,
    })
  ) {
    return null;
  }
  const label = pullRequestShortLabel(url, "#");
  const action = `Link ${label} to this session`;
  const availability = linker.availabilityOf(url);
  const pending = state.status === "pending";
  const failed = state.status === "failed";
  const runnable = !pending && availability.available;
  // Why it can't link now outranks how an earlier link failed.
  const tooltip = pending
    ? `Linking ${label} to this session…`
    : !availability.available
      ? availability.reason
      : state.status === "failed"
        ? `Couldn’t link: ${state.message}`
        : action;
  const described = tooltip !== action;
  const Icon = pending ? Loader2Icon : failed ? AlertCircleIcon : LinkIcon;
  const linkAndReport = async () => {
    const outcome = await linker.link(url);
    // Chat resolves bare `#N` from its own copy of the session's PRs, which the link doesn't refresh.
    if (outcome?.status === "linked") {
      void queryClient.invalidateQueries({
        queryKey: pullRequestInfoQueryKey(sessionId),
        exact: true,
      });
    }
    const message = chatLinkOutcomeMessage(outcome, label);
    if (message) showToast(message);
  };
  return (
    // Tests and stories render chat without the app root's provider.
    <TooltipProvider>
      <Tooltip>
        <TooltipTrigger asChild>
          <button
            type="button"
            aria-label={action}
            aria-disabled={!runnable || undefined}
            aria-busy={pending || undefined}
            aria-describedby={described ? descriptionId : undefined}
            data-link-phase={pending ? "linking" : failed ? "failed" : "idle"}
            // A tap can't hover for the tooltip, so a button that can't link says why instead.
            onClick={
              runnable ? () => void linkAndReport() : pending ? undefined : () => showToast(tooltip)
            }
            className={cn(
              // Kept space, so hovering moves no text; no text, so copying the number skips it.
              "ml-[0.15em] inline-flex size-[1.1em] select-none items-center justify-center rounded-sm align-[-0.2em] text-muted-foreground outline-none focus-visible:ring-2 focus-visible:ring-ring/50",
              // Hidden, it takes no click; touch can't hover, so there it always shows.
              "pointer-events-none opacity-0 group-hover/prref:pointer-events-auto group-hover/prref:opacity-100 focus-visible:pointer-events-auto focus-visible:opacity-100 pointer-coarse:pointer-events-auto pointer-coarse:opacity-100",
              (pending || failed) && "pointer-events-auto opacity-100",
              runnable ? "cursor-pointer hover:bg-muted hover:text-foreground" : "cursor-default",
              !runnable && !pending && !failed && "text-muted-foreground/50",
              failed && "text-destructive",
            )}
          >
            <Icon aria-hidden className={cn("size-[0.85em]", pending && "animate-spin")} />
          </button>
        </TooltipTrigger>
        {described && (
          <span id={descriptionId} className="sr-only">
            {tooltip}
          </span>
        )}
        <TooltipContent>{tooltip}</TooltipContent>
      </Tooltip>
    </TooltipProvider>
  );
}
