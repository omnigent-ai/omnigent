import { ArrowDownWideNarrowIcon, ChevronDownIcon } from "lucide-react";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuLabel,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import type { TicketSort } from "@/lib/factoryApi";
import { cn } from "@/lib/utils";
import {
  BOARD_MENU_TRIGGER_CLASS,
  BOARD_MENU_TRIGGER_OFF_CLASS,
  BOARD_MENU_TRIGGER_ON_CLASS,
} from "./factoryBoardStyles";

export function TicketSortMenu({
  sort,
  priorityDisabledReason,
  onChange,
}: {
  sort: TicketSort | undefined;
  priorityDisabledReason?: string;
  onChange: (sort: TicketSort | undefined) => void;
}) {
  return (
    <DropdownMenu>
      <DropdownMenuTrigger
        aria-label={sort ? "Sort: Priority" : "Sort tickets"}
        className={cn(
          BOARD_MENU_TRIGGER_CLASS,
          sort ? BOARD_MENU_TRIGGER_ON_CLASS : BOARD_MENU_TRIGGER_OFF_CLASS,
        )}
      >
        <ArrowDownWideNarrowIcon aria-hidden className="size-3.5" />
        {sort ? "Sort: Priority" : "Sort"}
        <ChevronDownIcon aria-hidden className="size-3.5 opacity-60" />
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end">
        <DropdownMenuLabel>Sort by</DropdownMenuLabel>
        <DropdownMenuRadioGroup
          value={sort ?? "default"}
          onValueChange={(value) => onChange(value === "priority" ? "priority" : undefined)}
        >
          <DropdownMenuRadioItem value="default">Default</DropdownMenuRadioItem>
          <DropdownMenuRadioItem value="priority" disabled={!!priorityDisabledReason}>
            Priority
          </DropdownMenuRadioItem>
        </DropdownMenuRadioGroup>
        {priorityDisabledReason && (
          <>
            <DropdownMenuSeparator />
            <DropdownMenuLabel className="max-w-64 whitespace-normal text-xs font-normal text-muted-foreground">
              {priorityDisabledReason}
            </DropdownMenuLabel>
          </>
        )}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
