import { ChevronRightIcon, ListTodoIcon } from "lucide-react";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import type { SessionTasksView } from "@/hooks/useSessionTasks";
import {
  finishedTaskCount,
  planGraphRevision,
  planName,
  taskPreviewText,
  WAITING_FOR_YOU,
} from "@/lib/sessionJournal";
import { cn } from "@/lib/utils";
import { openTasksTab } from "@/store/sessionTasksActions";

import { useFloatingPanesShown } from "./useFloatingPanes";

/** Whether the chat shows its task preview: the session has tasks to show. */
export function hasTaskPreview(tasks: SessionTasksView): boolean {
  return !tasks.loading && tasks.progress.length > 0;
}

/**
 * Where the preview shows: pinned above the chat thread, or as a compact chip in the session
 * header, where floating panes leave no room above the chat pane for a row of its own.
 */
export type ChatTasksPreviewPlacement = "thread" | "header";

/**
 * Where this window shows the preview, the one gate for the thread and the header: the header
 * once the panes float and the header has its desktop layout, the thread otherwise.
 */
export function useTasksPreviewPlacement(): ChatTasksPreviewPlacement {
  const floating = useFloatingPanesShown();
  const mobileHeader = useIsMobileViewport();
  return floating && !mobileHeader ? "header" : "thread";
}

/**
 * A one-line preview of the session's tasks, pinned to the top of the chat
 * thread or shown in the session header: "Tasks 3/7 · Profiling the request". It counts finished tasks, failed
 * ones included, and names a task waiting for the user ("Waiting for you" in
 * pink), else the task in progress, or the next one; a click opens the Tasks
 * tab, which shows the full list. Hovering it names the plan.
 *
 * A flex sibling of the conversation viewport (not an overlay), so it shrinks
 * the scroll area rather than covering messages. Hidden while there are no tasks.
 */
export function ChatTasksPreview({
  conversationId,
  tasks,
  placement = "thread",
  className,
}: {
  conversationId: string;
  tasks: SessionTasksView;
  placement?: ChatTasksPreviewPlacement;
  className?: string;
}) {
  if (!hasTaskPreview(tasks)) return null;
  const { progress } = tasks;
  const finished = finishedTaskCount(progress);
  const text = taskPreviewText(progress, tasks.paused, planGraphRevision(tasks.journal.entries));
  const waiting = text?.startsWith(`${WAITING_FOR_YOU}:`) ?? false;
  const name = planName(tasks.plan);
  const button = (
    <button
      type="button"
      data-testid="tasks-preview"
      onClick={() => openTasksTab(conversationId)}
      aria-label={`Tasks${name ? ` for ${name}` : ""}, ${finished} of ${progress.length} finished${text ? `: ${text}` : ""}. Open the Tasks tab`}
      className={cn(
        "group flex cursor-pointer items-center gap-2 overflow-hidden border text-left text-ui transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50",
        placement === "thread"
          ? "mx-auto mb-1 w-full max-w-3xl rounded-xl border-accent-foreground/20 bg-accent px-3 py-2 text-accent-foreground shadow-sm hover:border-accent-foreground/35"
          : "h-7 w-full rounded-md border-border bg-background/60 px-2 text-foreground hover:bg-accent hover:text-accent-foreground",
      )}
    >
      <ListTodoIcon
        aria-hidden
        className={cn("shrink-0", placement === "thread" ? "size-4" : "size-3.5")}
      />
      <span className="shrink-0 font-medium">Tasks</span>
      <span className="shrink-0 tabular-nums opacity-70">
        {finished}/{progress.length}
      </span>
      {text && (
        <>
          <span aria-hidden className="shrink-0 opacity-40">
            ·
          </span>
          <span className="min-w-0 truncate opacity-90">
            {waiting ? (
              <>
                <span className="font-medium text-brand-accent">{WAITING_FOR_YOU}</span>
                {text.slice(WAITING_FOR_YOU.length)}
              </>
            ) : (
              text
            )}
          </span>
        </>
      )}
      <ChevronRightIcon
        aria-hidden
        className="ml-auto size-4 shrink-0 opacity-60 transition-transform group-hover:translate-x-0.5 group-hover:opacity-90 motion-reduce:transition-none"
      />
    </button>
  );
  return (
    // chat-tasks-preview is the stylesheet hook: index.css folds the native
    // shells' safe-area header shift into this row's top margin.
    <div
      className={cn(
        placement === "thread" ? "chat-tasks-preview shrink-0 px-3 md:px-4" : "min-w-0",
        className,
      )}
    >
      {name ? (
        <TooltipProvider delayDuration={300}>
          <Tooltip>
            <TooltipTrigger asChild>{button}</TooltipTrigger>
            <TooltipContent side="bottom" className="max-w-80 break-words">
              {name}
            </TooltipContent>
          </Tooltip>
        </TooltipProvider>
      ) : (
        button
      )}
    </div>
  );
}
