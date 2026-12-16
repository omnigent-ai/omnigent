import {
  ArrowUpRightIcon,
  Maximize2Icon,
  MessageSquareIcon,
  Minimize2Icon,
  XIcon,
} from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";

import { FullSessionChat } from "@/components/chat/FullSessionChat";
import { Button } from "@/components/ui/button";
import { WorkflowSessionForm } from "@/components/workflows/WorkflowSessionDialog";
import { useSession } from "@/hooks/useSession";
import { type WorkflowDetail, useSetWorkflowPlanningSession } from "@/hooks/useWorkflow";
import { Link } from "@/lib/routing";
import { ApiError } from "@/lib/sessionsApi";
import type { Session } from "@/lib/types";
import { cn } from "@/lib/utils";
import { useChatStore } from "@/store/chatStore";

/** A message for the planning chat to send, such as a comment on one step. */
export interface PlanningChatComment {
  id: number;
  text: string;
}

/** Adds `texts` to the session's unsent draft, which its chat sends once its agent is known. */
function appendToDraft(sessionId: string, texts: readonly string[]) {
  useChatStore.setState((state) => ({
    sideChatDrafts: {
      ...state.sideChatDrafts,
      [sessionId]: [state.sideChatDrafts[sessionId], ...texts].filter(Boolean).join("\n\n"),
    },
  }));
}

const NO_COMMENTS: readonly PlanningChatComment[] = [];

/** A real session attached to a workflow, with its own scoped composer and stream. */
export function WorkflowPlanningChat({
  workflow,
  comments = NO_COMMENTS,
  onCommentsSent,
  onClose,
  expanded = false,
  onExpandedChange,
}: {
  workflow: WorkflowDetail;
  /**
   * Messages to send, oldest first: once the session is known to be live, or with the first
   * message of one the chat starts.
   */
  comments?: readonly PlanningChatComment[];
  /** Called with the IDs of the comments the chat has taken. */
  onCommentsSent?: (ids: readonly number[]) => void;
  onClose: () => void;
  /** Whether the page shows the panel enlarged in place; the toggle needs `onExpandedChange`. */
  expanded?: boolean;
  onExpandedChange?: (expanded: boolean) => void;
}) {
  const sessionId = workflow.planning_session_id ?? null;
  const queryClient = useQueryClient();
  const { session, error } = useSession(sessionId);
  const attach = useSetWorkflowPlanningSession(workflow.id);
  const needsSession =
    !sessionId || (error instanceof ApiError && error.status === 404) || !!session?.archived;
  const liveSessionId = sessionId && session && !needsSession ? sessionId : null;
  // Sending again as the effect reruns, e.g. in development's double mount, would repeat them.
  const sent = useRef(new Set<number>());
  useEffect(() => {
    const unsent = comments.filter((comment) => !sent.current.has(comment.id));
    if (!liveSessionId || unsent.length === 0) return;
    for (const comment of unsent) sent.current.add(comment.id);
    appendToDraft(
      liveSessionId,
      unsent.map((comment) => comment.text),
    );
    onCommentsSent?.(unsent.map((comment) => comment.id));
  }, [liveSessionId, comments, onCommentsSent]);

  return (
    <div className="flex h-full min-h-0 flex-col" data-testid="workflow-planning-chat">
      <div className="flex shrink-0 items-center gap-2 border-b border-border px-4 py-3">
        <MessageSquareIcon className="size-4 text-muted-foreground" aria-hidden="true" />
        <h2 className="min-w-0 flex-1 text-sm font-semibold">
          {workflow.steps.length > 0 ? "Edit plan" : "Create plan"}
        </h2>
        {sessionId && !needsSession && (
          <Button variant="ghost" size="icon-sm" asChild>
            <Link to={`/c/${sessionId}`} aria-label="Open planning session" title="Open session">
              <ArrowUpRightIcon className="size-4" />
            </Link>
          </Button>
        )}
        {onExpandedChange && (
          <Button
            variant="ghost"
            size="icon-sm"
            onClick={() => onExpandedChange(!expanded)}
            aria-label={expanded ? "Collapse planning chat" : "Expand planning chat"}
            title={expanded ? "Collapse" : "Expand"}
          >
            {expanded ? <Minimize2Icon className="size-4" /> : <Maximize2Icon className="size-4" />}
          </Button>
        )}
        <Button variant="ghost" size="icon-sm" onClick={onClose} aria-label="Close planning chat">
          <XIcon className="size-4" />
        </Button>
      </div>
      {needsSession ? (
        <div
          className={cn(
            "flex min-h-0 flex-1 flex-col gap-4 p-4",
            // The setup form keeps the side panel's width when the panel fills the page.
            expanded && "mx-auto w-full max-w-xl",
          )}
        >
          <PlanningChatSetup
            workflow={workflow}
            comments={comments}
            onClose={onClose}
            onStarted={async (created, initialPrompt, included) => {
              // The first message carries these, so the live chat mustn't send them again.
              for (const id of included) sent.current.add(id);
              try {
                await attach.mutateAsync(created.id);
              } catch (attachError) {
                for (const id of included) sent.current.delete(id);
                throw attachError;
              }
              if (initialPrompt) {
                // It goes before any comment the live chat has queued since.
                const queued = useChatStore.getState().sideChatDrafts[created.id];
                useChatStore.setState((state) => ({
                  sideChatDrafts: {
                    ...state.sideChatDrafts,
                    [created.id]: [initialPrompt, queued].filter(Boolean).join("\n\n"),
                  },
                }));
              }
              onCommentsSent?.(included);
              useChatStore.getState().requestSideChatFocus(created.id);
            }}
          />
        </div>
      ) : error && !session ? (
        <div className="flex flex-col items-start gap-2 p-4">
          <p role="alert" className="text-sm text-destructive">
            Couldn’t load the planning chat.
          </p>
          <Button
            variant="outline"
            size="sm"
            onClick={() => void queryClient.invalidateQueries({ queryKey: ["session", sessionId] })}
          >
            Try again
          </Button>
        </div>
      ) : (
        <FullSessionChat key={sessionId} sessionId={sessionId} />
      )}
    </div>
  );
}

/**
 * The form that starts the planning chat. The comments pending as it opens begin its first
 * message; it isn't rewritten for later ones, which the chat sends once it starts.
 */
function PlanningChatSetup({
  workflow,
  comments,
  onClose,
  onStarted,
}: {
  workflow: WorkflowDetail;
  comments: readonly PlanningChatComment[];
  onClose: () => void;
  onStarted: (
    created: Session,
    initialPrompt: string | null,
    included: readonly number[],
  ) => Promise<void>;
}) {
  const [included] = useState(() => comments);
  const includedIds = new Set(included.map((comment) => comment.id));
  const later = comments.filter((comment) => !includedIds.has(comment.id)).length;
  const firstRequest = included.map((comment) => comment.text).join("\n\n");
  return (
    <>
      <WorkflowSessionForm
        request={{ kind: "plan", workflow, firstRequest: firstRequest || undefined }}
        onClose={onClose}
        onStarted={(created, initialPrompt) =>
          onStarted(
            created,
            initialPrompt,
            included.map((comment) => comment.id),
          )
        }
      />
      {later > 0 && (
        <p role="status" className="text-xs text-muted-foreground">
          {later === 1
            ? "Your step comment follows once the chat starts."
            : `Your ${later} step comments follow once the chat starts.`}
        </p>
      )}
    </>
  );
}
