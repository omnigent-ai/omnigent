import { ChevronDownIcon, Rows3Icon } from "lucide-react";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuLabel,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { cn } from "@/lib/utils";
import { BOARD_GROUPINGS, GROUPING_LABELS, type BoardGrouping } from "./boardGrouping";

/** "Group" menu for the board toolbar: splits the board into swim lanes, or not. */
export function BoardGroupMenu({
  grouping,
  onChange,
}: {
  grouping: BoardGrouping;
  onChange: (grouping: BoardGrouping) => void;
}) {
  const grouped = grouping !== "none";
  return (
    <DropdownMenu>
      <DropdownMenuTrigger
        data-testid="ticket-board-group"
        aria-label={grouped ? `Group: ${GROUPING_LABELS[grouping]}` : "Group tickets into lanes"}
        className={cn(
          "inline-flex h-7 shrink-0 items-center gap-1.5 rounded-full px-3 text-[13px] font-medium whitespace-nowrap ring-1 transition-colors ring-inset focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none",
          // Neutral when on, so it doesn't read as the "Needs you" attention colour.
          grouped
            ? "bg-accent text-foreground ring-foreground/30"
            : "text-muted-foreground ring-border hover:bg-accent hover:text-foreground",
        )}
      >
        <Rows3Icon className="size-3.5" aria-hidden />
        <span className="text-optical">
          {grouped ? `Group: ${GROUPING_LABELS[grouping]}` : "Group"}
        </span>
        <ChevronDownIcon className="size-3.5 opacity-60" aria-hidden />
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" className="min-w-44">
        <DropdownMenuLabel>Group by</DropdownMenuLabel>
        <DropdownMenuRadioGroup
          value={grouping}
          onValueChange={(value) => onChange(value as BoardGrouping)}
        >
          {BOARD_GROUPINGS.map((option) => (
            <DropdownMenuRadioItem key={option} value={option}>
              {GROUPING_LABELS[option]}
            </DropdownMenuRadioItem>
          ))}
        </DropdownMenuRadioGroup>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
