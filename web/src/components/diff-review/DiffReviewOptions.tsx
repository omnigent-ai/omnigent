// The toolbar's "Diff options" menu: the less common view choices, each run through the same
// command ⌘K offers, so the two can't drift apart. A narrow review also gathers its filters and
// view toggles here, first, so they leave the toolbar.

import { Fragment, useState, type ReactNode, type Ref } from "react";
import { SlidersHorizontalIcon } from "lucide-react";

import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuCheckboxItem,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { type DiffReviewCommand, WRAP_LINES_SETTING_LABEL } from "./diffReviewCommands";

export const DIFF_OPTIONS_LABEL = "Diff options";

const NO_VIEWS: readonly DiffReviewCommand[] = [];

/** The filter menu's rows, shown first; `open` opens the menu on them, as ⌘K's filter command asks. */
export interface DiffOptionsFilter {
  command: DiffReviewCommand;
  items: ReactNode;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}

/** How files are sorted and whether long lines wrap, plus a narrow review's filters and toggles. */
export function DiffReviewOptions({
  sort,
  wrap,
  views = NO_VIEWS,
  filter,
  triggerRef,
  gathered = false,
}: {
  sort: DiffReviewCommand | undefined;
  wrap: DiffReviewCommand | undefined;
  /** View toggles that have no button of their own; each keeps the menu open to show its state. */
  views?: readonly DiffReviewCommand[];
  filter?: DiffOptionsFilter;
  triggerRef?: Ref<HTMLButtonElement>;
  /** Holds a narrow toolbar's filters and toggles, so it lights up while one of them is on. */
  gathered?: boolean;
}) {
  const [menuOpen, setMenuOpen] = useState(false);
  const sorting = sort?.setting;
  const sections: { key: string; rows: ReactNode }[] = [];
  if (filter) sections.push({ key: "filter", rows: filter.items });
  if (views.length > 0) {
    sections.push({
      key: "views",
      rows: views.map((command) => (
        <DropdownMenuItem
          key={command.id}
          disabled={command.unavailableReason !== undefined}
          onSelect={(event) => {
            if (command.pressed !== undefined) event.preventDefault();
            command.run();
          }}
        >
          <command.icon />
          {command.label}
        </DropdownMenuItem>
      )),
    });
  }
  if (sorting) {
    sections.push({
      key: "sort",
      rows: (
        <>
          <DropdownMenuLabel>Sort files</DropdownMenuLabel>
          <DropdownMenuRadioGroup value={sorting.current} onValueChange={sorting.choose}>
            {sorting.choices.map((choice) => (
              <DropdownMenuRadioItem key={choice.value} value={choice.value}>
                {choice.label}
              </DropdownMenuRadioItem>
            ))}
          </DropdownMenuRadioGroup>
        </>
      ),
    });
  }
  if (wrap) {
    sections.push({
      key: "wrap",
      rows: (
        <DropdownMenuCheckboxItem
          checked={wrap.pressed ?? false}
          onCheckedChange={(checked) => {
            if (checked !== wrap.pressed) wrap.run();
          }}
        >
          {WRAP_LINES_SETTING_LABEL}
        </DropdownMenuCheckboxItem>
      ),
    });
  }
  if (sections.length === 0) return null;
  // Lit while a choice gathered here hides files or changes how they show.
  const active =
    gathered &&
    (filter?.command.pressed === true ||
      views.some((command) => command.pressed) ||
      wrap?.pressed === true);
  return (
    <DropdownMenu
      open={menuOpen || filter?.open === true}
      onOpenChange={(open) => {
        setMenuOpen(open);
        if (!open) filter?.onOpenChange(false);
      }}
    >
      <Tooltip>
        <TooltipTrigger asChild>
          <DropdownMenuTrigger asChild>
            <Button
              ref={triggerRef}
              type="button"
              variant="ghost"
              size="icon-sm"
              aria-label={DIFF_OPTIONS_LABEL}
              data-state={active ? "on" : "off"}
              className="data-[state=on]:bg-accent data-[state=on]:text-accent-foreground"
            >
              <SlidersHorizontalIcon />
            </Button>
          </DropdownMenuTrigger>
        </TooltipTrigger>
        <TooltipContent>{DIFF_OPTIONS_LABEL}</TooltipContent>
      </Tooltip>
      <DropdownMenuContent
        align="end"
        aria-label={DIFF_OPTIONS_LABEL}
        className={filter ? "w-64" : "w-56"}
      >
        {sections.map((section, index) => (
          <Fragment key={section.key}>
            {index > 0 && <DropdownMenuSeparator />}
            {section.rows}
          </Fragment>
        ))}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
