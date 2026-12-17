import { ChevronRightIcon, ListTodoIcon } from "lucide-react";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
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

/** Whether the chat shows its task preview: the session has tasks to show. */
export function hasTaskPreview(tasks: SessionTasksView): boolean {
  return !tasks.loading && tasks.progress.length > 0;
}

/**
 * A one-line preview of the session's tasks, pinned to the top of the chat
 * thread: "Tasks 3/7 · Profiling the request". It counts finished tasks, failed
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
  className,
  inToolbar = false,
}: {
  conversationId: string;
  tasks: SessionTasksView;
  className?: string;
  /** Shown at the start of the chat card's own toolbar row, compact and borderless. */
  inToolbar?: boolean;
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
      data-in-toolbar={inToolbar ? "" : undefined}
      className={cn(
        "group flex cursor-pointer items-center overflow-hidden text-left transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50",
        inToolbar
          ? "pointer-events-auto h-6 max-w-full min-w-0 gap-1.5 rounded-md px-1.5 text-xs text-muted-foreground hover:bg-accent hover:text-accent-foreground"
          : "mx-auto mb-1 w-full max-w-3xl gap-2 rounded-xl border border-accent-foreground/20 bg-accent px-3 py-2 text-ui text-accent-foreground shadow-sm hover:border-accent-foreground/35",
      )}
    >
      <ListTodoIcon aria-hidden className={cn("shrink-0", inToolbar ? "size-3.5" : "size-4")} />
      {/* In a tight toolbar it keeps the icon and count; its label still says it all. */}
      <span className={cn("shrink-0 font-medium", inToolbar && "@max-[6rem]/tasks:hidden")}>
        Tasks
      </span>
      <span className="shrink-0 tabular-nums opacity-70">
        {finished}/{progress.length}
      </span>
      {text && (
        <>
          <span
            aria-hidden
            className={cn("shrink-0 opacity-40", inToolbar && "@max-[11rem]/tasks:hidden")}
          >
            ·
          </span>
          <span
            className={cn("min-w-0 truncate opacity-90", inToolbar && "@max-[11rem]/tasks:hidden")}
          >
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
        className={cn(
          "shrink-0 opacity-60 transition-transform group-hover:translate-x-0.5 group-hover:opacity-90 motion-reduce:transition-none",
          inToolbar ? "size-3.5 @max-[8rem]/tasks:hidden" : "ml-auto size-4",
        )}
      />
    </button>
  );
  return (
    // chat-tasks-preview is the stylesheet hook: index.css folds the native
    // shells' safe-area header shift into this row's top margin.
    <div
      className={cn(
        // Its own width decides how much of the preview a toolbar has room for.
        inToolbar
          ? "@container/tasks flex min-w-0 flex-1"
          : "chat-tasks-preview shrink-0 px-3 md:px-4",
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
