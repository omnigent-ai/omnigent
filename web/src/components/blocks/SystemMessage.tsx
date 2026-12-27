import {
  AlarmClockIcon,
  AlertCircleIcon,
  BanIcon,
  BellIcon,
  CheckCircle2Icon,
  ChevronRightIcon,
  InfoIcon,
  TerminalIcon,
  type LucideIcon,
} from "lucide-react";
import { useState } from "react";
import { formatMessageTimestamp } from "@/lib/relativeTime";
import type { ParsedSystemMessage, SystemMessageKind } from "@/lib/systemMessage";
import { cn } from "@/lib/utils";

const KIND_ICON: Record<
  Exclude<SystemMessageKind, "subagent_wake" | "session_resumed">,
  LucideIcon
> = {
  task_completed: CheckCircle2Icon,
  task_failed: AlertCircleIcon,
  task_cancelled: BanIcon,
  timer_fired: BellIcon,
  terminal_idle: TerminalIcon,
  interrupted: BanIcon,
  reminder: AlarmClockIcon,
  generic: InfoIcon,
};

/** A reminder row's label: title if the reminder carried one, plus the local fire time. */
function reminderLabel(message: ParsedSystemMessage): string {
  const parts = ["Reminder"];
  if (message.reminderTitle) parts.push(message.reminderTitle);
  if (message.reminderAt !== undefined && Number.isFinite(message.reminderAt)) {
    parts.push(formatMessageTimestamp(message.reminderAt));
  }
  return parts.join(" · ");
}

interface SystemMessageViewProps {
  message: ParsedSystemMessage;
}

/**
 * Centered, muted marker for runtime-injected `[System: ...]` user-role
 * messages (task completion, timer firings, terminal-idle events) and fired
 * reminders. The body — tool output, error+traceback, timer note, or the
 * reminder message — is collapsed by default and reveals on click.
 *
 * Sub-agent auto-wake notices are model-facing control traffic. They remain
 * in history so the parent agent drains its inbox, but the web UI hides them
 * because the Agents rail already owns that status.
 */
export function SystemMessageView({ message }: SystemMessageViewProps) {
  const [open, setOpen] = useState(false);
  if (message.kind === "subagent_wake" || message.kind === "session_resumed") return null;
  const Icon = KIND_ICON[message.kind];
  const hasBody = message.body.trim().length > 0;
  // A fired reminder reads as one of the user's own reminders, not a runtime
  // system event, so its row drops the "System:" prefix and carries the
  // reminder's title and local fire time instead.
  const label = message.kind === "reminder" ? reminderLabel(message) : message.label;
  const labelContent =
    message.kind === "reminder" ? (
      label
    ) : (
      <>
        <strong className="font-semibold">System:</strong> {label}
      </>
    );

  return (
    <div
      className="my-1 flex flex-col items-center gap-1 text-muted-foreground text-sm"
      data-testid="system-message"
      data-system-kind={message.kind}
    >
      {hasBody ? (
        <button
          type="button"
          onClick={() => setOpen((v) => !v)}
          className="flex items-center gap-1.5 rounded px-1.5 py-0.5 hover:text-foreground"
          aria-expanded={open}
        >
          <Icon className="size-3.5 shrink-0" />
          <span>{labelContent}</span>
          <ChevronRightIcon
            className={cn("size-3.5 shrink-0 transition-transform", open && "rotate-90")}
          />
        </button>
      ) : (
        <div className="flex items-center gap-1.5 px-1.5 py-0.5">
          <Icon className="size-3.5 shrink-0" />
          <span>{labelContent}</span>
        </div>
      )}
      {hasBody && open && (
        <div className="mt-0.5 max-h-64 max-w-full overflow-auto whitespace-pre-wrap rounded-md bg-muted px-3 py-2 text-left text-sm text-muted-foreground">
          {message.body}
        </div>
      )}
    </div>
  );
}
