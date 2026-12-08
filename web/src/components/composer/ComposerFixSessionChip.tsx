import { Loader2Icon, WrenchIcon } from "lucide-react";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { cn } from "@/lib/utils";

/**
 * Default troubleshooting prompt sent to the recovery side chat when the user
 * clicks "Fix session" on an errored session.
 */
export function buildFixSessionPrompt(sessionId: string): string {
  return (
    `The main session (${sessionId}) hit an error and needs troubleshooting. ` +
    "Inspect what went wrong in the main session, explain the root cause briefly, " +
    "and recommend or apply the safest fix so I can resume."
  );
}

/**
 * One-click recovery chip in ComposerWorkspaceBar when the current session is
 * in an error state. Launches a side chat with a prefilled troubleshooting
 * prompt so the side-chat agent begins diagnosing the error immediately.
 * Self-nulls when the session is not errored or cannot start a side chat.
 */
export function ComposerFixSessionChip({
  visible,
  pending = false,
  onFix,
  className,
}: {
  visible: boolean;
  pending?: boolean;
  onFix: (() => void) | null;
  className?: string;
}) {
  if (!visible || !onFix) return null;

  return (
    <TooltipProvider delayDuration={200}>
      <Tooltip>
        <TooltipTrigger asChild>
          <button
            type="button"
            data-testid="composer-fix-session-chip"
            disabled={pending}
            onClick={onFix}
            aria-label="Fix session"
            className={cn(
              "group flex shrink-0 items-center gap-1 rounded px-1 text-sm text-destructive transition-colors hover:opacity-80 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50 disabled:cursor-wait disabled:opacity-60",
              className,
            )}
          >
            {pending ? (
              <Loader2Icon className="size-3.5 shrink-0 animate-spin" aria-hidden />
            ) : (
              <WrenchIcon className="size-3.5 shrink-0" aria-hidden />
            )}
            <span
              data-workspace-collapse-label=""
              className="truncate underline-offset-2 group-hover:underline group-focus-visible:underline"
            >
              {pending ? "Fixing…" : "Fix session"}
            </span>
          </button>
        </TooltipTrigger>
        <TooltipContent side="top" sideOffset={4}>
          Open a side chat to diagnose and fix this session&apos;s error
        </TooltipContent>
      </Tooltip>
    </TooltipProvider>
  );
}
