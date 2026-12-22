import type { ReactNode } from "react";
import { ArrowLeftIcon, Maximize2Icon, XIcon } from "lucide-react";
import { FullSessionChat } from "@/components/chat/FullSessionChat";
import { RenderErrorBoundary } from "@/components/RenderErrorBoundary";
import { Button } from "@/components/ui/button";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { useSession } from "@/hooks/useSession";
import { Link } from "@/lib/routing";
import { cn } from "@/lib/utils";

const HEADER_HEIGHT = "2.75rem";

/** A board session's transcript and composer, for a quick reply beside the board. */
export function ProjectSessionPanel({
  sessionId,
  panelTitle,
  notice,
  emptyStatus,
  back,
  onClose,
}: {
  sessionId: string;
  panelTitle?: string;
  /** Returns to the chat the panel showed before this one, named in *label*. */
  back?: { label: string; onBack: () => void };
  /** Shown under the header, above the transcript, such as a prompt to set up the project. */
  notice?: ReactNode;
  /** Shown with a spinner in place of "No messages yet", such as a queued brief's progress. */
  emptyStatus?: string;
  onClose: () => void;
}) {
  const { session } = useSession(sessionId);
  const title = panelTitle || session?.title || "Session";
  return (
    <section
      aria-label={title}
      data-testid="project-session-panel"
      data-project-session-panel=""
      // The clip-path keeps the header glass's blur inside the rounded corners, which an
      // ancestor's own rounded clip can otherwise let through.
      className="relative flex min-h-0 flex-1 flex-col overflow-hidden rounded-[16px] border bg-background [clip-path:inset(0_round_16px)]"
    >
      {/* Laid over the transcript, which scrolls under its glass. */}
      <header
        className={cn(
          "session-header-glass absolute inset-x-0 top-0 z-10 flex items-center gap-0.5 pr-1.5",
          back ? "pl-1.5" : "pl-3",
        )}
        style={{ height: HEADER_HEIGHT }}
      >
        {back && (
          <Tooltip>
            <TooltipTrigger asChild>
              <Button
                type="button"
                variant="ghost"
                size="icon-sm"
                aria-label={back.label}
                className="text-muted-foreground"
                onClick={back.onBack}
              >
                <ArrowLeftIcon />
              </Button>
            </TooltipTrigger>
            <TooltipContent side="bottom">{back.label}</TooltipContent>
          </Tooltip>
        )}
        <h2 className="min-w-0 flex-1 truncate font-medium">{title}</h2>
        <Tooltip>
          <TooltipTrigger asChild>
            <Button asChild variant="ghost" size="icon-sm" className="text-muted-foreground">
              <Link to={`/c/${sessionId}`} aria-label="Open full session">
                <Maximize2Icon />
              </Link>
            </Button>
          </TooltipTrigger>
          <TooltipContent side="bottom">Open full session</TooltipContent>
        </Tooltip>
        <Tooltip>
          <TooltipTrigger asChild>
            <Button
              type="button"
              variant="ghost"
              size="icon-sm"
              aria-label="Close panel"
              className="text-muted-foreground"
              onClick={onClose}
            >
              <XIcon />
            </Button>
          </TooltipTrigger>
          <TooltipContent side="bottom">Close</TooltipContent>
        </Tooltip>
      </header>
      <div className="flex min-h-0 flex-1 flex-col">
        {notice && (
          // Clears the header, so the transcript starts below the notice instead of under the glass.
          <div
            className="shrink-0 px-3 pb-2"
            style={{ paddingTop: `calc(${HEADER_HEIGHT} + 0.25rem)` }}
          >
            {notice}
          </div>
        )}
        <RenderErrorBoundary name="chat" resetKey={sessionId}>
          <FullSessionChat
            key={sessionId}
            sessionId={sessionId}
            evenComposerPadding
            emptyStatus={emptyStatus}
            transcriptTopInset={notice ? undefined : HEADER_HEIGHT}
          />
        </RenderErrorBoundary>
      </div>
    </section>
  );
}
