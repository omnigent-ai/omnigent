import { RotateCcwIcon } from "lucide-react";

import { ComposerHarnessTrigger } from "@/components/composer/ComposerControls";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuLabel,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { MAX_SCHEDULED_TASK_RETRIES } from "@/lib/scheduledTasksApi";

const RETRY_COUNTS = Array.from({ length: MAX_SCHEDULED_TASK_RETRIES + 1 }, (_, count) => count);

/** The summary the trigger shows: `Off`, `1 retry` or `2 retries`. */
export function retrySummary(maxRetries: number): string {
  if (maxRetries === 0) return "Off";
  return `${maxRetries} ${maxRetries === 1 ? "retry" : "retries"}`;
}

interface AutomationRetryFieldProps {
  maxRetries: number;
  onMaxRetriesChange: (maxRetries: number) => void;
  triggerClassName: string;
}

/**
 * Advanced-settings row for retrying a run whose startup failed before its prompt
 * reached the agent, such as when its sandbox failed to start.
 */
export function AutomationRetryField({
  maxRetries,
  onMaxRetriesChange,
  triggerClassName,
}: AutomationRetryFieldProps) {
  return (
    <div
      className="flex min-h-9 items-center justify-between gap-4 py-px"
      data-testid="task-retries-field"
    >
      <span className="text-ui text-muted-foreground">Retries</span>
      <DropdownMenu>
        <DropdownMenuTrigger asChild>
          <ComposerHarnessTrigger
            label="Retries"
            model={retrySummary(maxRetries)}
            icon={<RotateCcwIcon className="size-4 shrink-0" />}
            className={triggerClassName}
            data-testid="task-retries-trigger"
          />
        </DropdownMenuTrigger>
        <DropdownMenuContent align="end" className="w-72 max-w-[calc(100vw-2rem)]">
          <p className="px-2 py-1.5 text-xs whitespace-normal text-muted-foreground">
            Starts a run again right away when it fails before its prompt reaches the agent, such as
            when its sandbox fails to start. Once the next scheduled run is due, it takes the place
            of a retry.
          </p>
          <DropdownMenuSeparator />
          <DropdownMenuLabel>Retries</DropdownMenuLabel>
          <DropdownMenuRadioGroup
            value={String(maxRetries)}
            onValueChange={(value) => onMaxRetriesChange(Number(value))}
          >
            {RETRY_COUNTS.map((count) => (
              <DropdownMenuRadioItem
                key={count}
                value={String(count)}
                data-testid={`task-retries-count-${count}`}
              >
                {count === 0 ? "Off" : String(count)}
              </DropdownMenuRadioItem>
            ))}
          </DropdownMenuRadioGroup>
        </DropdownMenuContent>
      </DropdownMenu>
    </div>
  );
}
