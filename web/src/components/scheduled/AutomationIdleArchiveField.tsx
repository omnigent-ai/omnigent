import { ArchiveIcon } from "lucide-react";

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

const OFF = "off";
const MINUTES_PER_HOUR = 60;
const MINUTES_PER_DAY = 24 * MINUTES_PER_HOUR;
export const IDLE_ARCHIVE_PRESET_MINUTES = [
  15,
  30,
  MINUTES_PER_HOUR,
  2 * MINUTES_PER_HOUR,
  4 * MINUTES_PER_HOUR,
  8 * MINUTES_PER_HOUR,
  MINUTES_PER_DAY,
  3 * MINUTES_PER_DAY,
  7 * MINUTES_PER_DAY,
];

function plural(count: number, unit: string): string {
  return `${count} ${unit}${count === 1 ? "" : "s"}`;
}

/** An idle time in its largest whole unit: `45 minutes`, `2 hours`, `3 days`. */
export function idleTimeLabel(minutes: number): string {
  if (minutes % MINUTES_PER_DAY === 0) return plural(minutes / MINUTES_PER_DAY, "day");
  if (minutes % MINUTES_PER_HOUR === 0) return plural(minutes / MINUTES_PER_HOUR, "hour");
  return plural(minutes, "minute");
}

/** The summary the trigger shows: `Off` or `After 2 hours idle`. */
export function idleArchiveSummary(minutes: number | null): string {
  return minutes === null ? "Off" : `After ${idleTimeLabel(minutes)} idle`;
}

interface AutomationIdleArchiveFieldProps {
  minutes: number | null;
  onMinutesChange: (minutes: number | null) => void;
  triggerClassName: string;
}

/** Advanced-settings row for archiving the sessions runs launched once they go idle. */
export function AutomationIdleArchiveField({
  minutes,
  onMinutesChange,
  triggerClassName,
}: AutomationIdleArchiveFieldProps) {
  // A time set through the API stays selectable alongside the presets.
  const choices =
    minutes === null || IDLE_ARCHIVE_PRESET_MINUTES.includes(minutes)
      ? IDLE_ARCHIVE_PRESET_MINUTES
      : [...IDLE_ARCHIVE_PRESET_MINUTES, minutes].sort((left, right) => left - right);
  return (
    <div
      className="flex min-h-9 items-center justify-between gap-4 py-px"
      data-testid="task-idle-archive-field"
    >
      <span className="text-ui text-muted-foreground">Archive idle sessions</span>
      <DropdownMenu>
        <DropdownMenuTrigger asChild>
          <ComposerHarnessTrigger
            label="Archive idle sessions"
            model={idleArchiveSummary(minutes)}
            icon={<ArchiveIcon className="size-4 shrink-0" />}
            className={triggerClassName}
            data-testid="task-idle-archive-trigger"
          />
        </DropdownMenuTrigger>
        <DropdownMenuContent align="end" className="w-72 max-w-[calc(100vw-2rem)]">
          <p className="px-2 py-1.5 text-xs whitespace-normal text-muted-foreground">
            Each run archives the sessions earlier runs started, such as a worker for each new item,
            once they have been idle this long. Sessions that are busy or pinned stay, and you can
            restore an archived one from the Archived list.
          </p>
          <DropdownMenuSeparator />
          <DropdownMenuLabel>Archive after</DropdownMenuLabel>
          <DropdownMenuRadioGroup
            value={minutes === null ? OFF : String(minutes)}
            onValueChange={(value) => onMinutesChange(value === OFF ? null : Number(value))}
          >
            <DropdownMenuRadioItem value={OFF} data-testid="task-idle-archive-off">
              Off
            </DropdownMenuRadioItem>
            {choices.map((choice) => (
              <DropdownMenuRadioItem
                key={choice}
                value={String(choice)}
                data-testid={`task-idle-archive-${choice}`}
              >
                {idleTimeLabel(choice)}
              </DropdownMenuRadioItem>
            ))}
          </DropdownMenuRadioGroup>
        </DropdownMenuContent>
      </DropdownMenu>
    </div>
  );
}
