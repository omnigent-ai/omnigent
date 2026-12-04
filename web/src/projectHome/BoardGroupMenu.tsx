import { ChevronDownIcon, Rows3Icon } from "lucide-react";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuLabel,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { buttonVariants } from "@/components/ui/button";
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
        className={buttonVariants({ variant: "ghost" })}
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
