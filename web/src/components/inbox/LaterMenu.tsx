import { ChevronDownIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { snoozeChoices } from "@/lib/proactiveInbox";
import { formatMessageTimestamp } from "@/lib/relativeTime";

/** Puts an Inbox item off: picks when it comes back, in epoch seconds. */
export function LaterMenu({
  className,
  disabled,
  onChoose,
}: {
  className?: string;
  disabled?: boolean;
  onChoose: (until: number) => void;
}) {
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button
          variant="outline"
          size="xs"
          className={className}
          disabled={disabled}
          componentId="inbox.suggestion.later"
        >
          Later <ChevronDownIcon className="size-3.5" />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" className="min-w-52">
        <Choices onChoose={onChoose} />
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

/** Mounts as the menu opens, so its times count from then. */
function Choices({ onChoose }: { onChoose: (until: number) => void }) {
  return snoozeChoices().map(({ label, until }) => (
    <DropdownMenuItem key={label} onSelect={() => onChoose(until)}>
      {label}
      <span className="ml-auto pl-4 text-sm text-muted-foreground">
        {formatMessageTimestamp(until)}
      </span>
    </DropdownMenuItem>
  ));
}
