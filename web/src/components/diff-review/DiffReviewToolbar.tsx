// The diff review's toolbar: the filters first, so they keep their place as the counts change,
// then what changed (files, or how many are viewed, and lines), then the view controls at the
// right, and last the toggle of the file tree docked below it. Each runs a shared review command.
// A narrow review gathers the view controls into one menu, or with Pull Requests v2 its filters
// and view controls into Diff options; anything that still doesn't fit wraps onto a second row.

import { useRef, type ReactNode } from "react";
import { Loader2Icon, MoreHorizontalIcon } from "lucide-react";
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
import { FilterChip } from "@/components/ui/filter-menu";
import { CompactShortcutKeys } from "@/components/ui/kbd";
import { PopoverTrigger } from "@/components/ui/popover";
import { Separator } from "@/components/ui/separator";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { shortcutAriaKeys, shortcutKeys } from "@/lib/shortcuts/registry";
import { type DiffReviewBase, DiffReviewBaseMenu } from "./DiffReviewBaseMenu";
import type { DiffReviewCommand, DiffReviewCommandId } from "./diffReviewCommands";
import { DiffReviewOptions } from "./DiffReviewOptions";
import { DiffReviewFileCount } from "./DiffReviewFileCount";
import { LanguageBreakdown } from "./LanguageBreakdown";
import {
  hasActiveFilters,
  testFileViewLabel,
  type DiffFilterAction,
  type DiffReviewFilters,
  type DiffTestFileView,
  type LineBreakdown,
} from "./diffReviewModel";
import { GENERATED_FILES_NOTICE } from "./fileClassification";
import type { ViewedProgress } from "./viewedFiles";

/** View commands a narrow review's menu lists; a wide one leads with tests and collapsing. */
const VIEW_BUTTONS: readonly DiffReviewCommandId[] = [
  "cycle-test-files",
  "toggle-layout",
  "toggle-whitespace",
  "toggle-collapse-all",
];

export type { DiffReviewBase, DiffReviewBaseChoice } from "./DiffReviewBaseMenu";

export interface DiffReviewToolbarProps {
  commands: readonly DiffReviewCommand[];
  /** The files the list shows. */
  fileCount: number;
  /** Every file in the review, whatever the filters list; the viewed count notes the difference. */
  allFileCount?: number;
  base?: DiffReviewBase | null;
  filters: DiffReviewFilters;
  dispatchFilter: (action: DiffFilterAction) => void;
  languages: readonly { language: string; count: number }[];
  testCount: number;
  generatedCount: number;
  filtersOpen: boolean;
  setFiltersOpen: (open: boolean) => void;
  /** The listed files' line counts, in all and by language. */
  breakdown: LineBreakdown;
  languagesOpen: boolean;
  setLanguagesOpen: (open: boolean) => void;
  /** The review is the one on screen; a hidden one's breakdown closes without taking focus. */
  reviewActive?: boolean;
  /** The source's own controls, after the review's. */
  extra?: ReactNode;
  /**
   * The source's progress, first of the controls at the right: they stay put as it comes and
   * goes. See `DiffReviewToolbarProgress`.
   */
  status?: ReactNode;
  /** Gathers the view controls into a "More view options" menu, for a narrow review. */
  compact?: boolean;
  /** A compact toolbar gathers its filters and view toggles into Diff options instead. */
  gatherIntoOptions?: boolean;
  /** The tree opens as a popover from its toggle instead of docking beside the diff. */
  treePopover?: boolean;
  /** Shown in place of the base menu, such as Changes review's compared revisions. */
  comparison?: ReactNode;
  /** Commands that keep no toolbar button here; ⌘K still offers them. */
  omit?: readonly DiffReviewCommandId[];
  /**
   * How many files are viewed, for a review whose files can be marked: it takes the file count's
   * place. Absent shows the plain count.
   */
  viewed?: ViewedProgress;
}

export function DiffReviewToolbar({
  commands,
  fileCount,
  allFileCount,
  base,
  filters,
  dispatchFilter,
  languages,
  testCount,
  generatedCount,
  filtersOpen,
  setFiltersOpen,
  breakdown,
  languagesOpen,
  setLanguagesOpen,
  reviewActive = true,
  extra,
  status,
  compact = false,
  gatherIntoOptions = false,
  treePopover = false,
  comparison,
  omit,
  viewed,
}: DiffReviewToolbarProps) {
  const byId = new Map(
    commands
      .filter((command) => !omit?.includes(command.id))
      .map((command) => [command.id, command]),
  );
  const tree = byId.get("toggle-tree");
  const filter = byId.get("filter-files");
  const ownedFiles = byId.get("toggle-owned-files");
  const filterButton = useRef<HTMLButtonElement>(null);
  const viewCommands = VIEW_BUTTONS.flatMap((id) => byId.get(id) ?? []);
  const collapseAll = byId.get("toggle-collapse-all");
  const showsFilterMenu = filter !== undefined && !(compact && gatherIntoOptions);
  // A narrow review keeps the test file toggle and collapsing in its view options menu.
  const testFiles = compact ? undefined : byId.get("cycle-test-files");
  const leadingCollapseAll = compact ? undefined : collapseAll;
  const leading = showsFilterMenu || testFiles !== undefined || leadingCollapseAll !== undefined;
  const layout = byId.get("toggle-layout");
  const whitespace = byId.get("toggle-whitespace");
  const previousChange = byId.get("previous-change");
  const nextChange = byId.get("next-change");
  const filterItems = (
    <FilterMenuItems
      filters={filters}
      dispatchFilter={dispatchFilter}
      languages={languages}
      testCount={testCount}
      generatedCount={generatedCount}
      ownedFiles={ownedFiles}
      viewedCount={viewed?.viewed}
    />
  );
  return (
    <div
      role="toolbar"
      aria-label="Diff review"
      className="flex min-h-9 shrink-0 flex-wrap items-center gap-x-1 gap-y-0.5 border-b border-border px-2 py-0.5 text-ui"
    >
      {filter && showsFilterMenu && (
        <DropdownMenu open={filtersOpen} onOpenChange={setFiltersOpen}>
          <Tooltip>
            <TooltipTrigger asChild>
              <DropdownMenuTrigger asChild>
                <Button
                  ref={filterButton}
                  type="button"
                  variant="ghost"
                  size="icon-sm"
                  aria-label={filter.label}
                  data-state={filter.pressed ? "on" : "off"}
                  className="data-[state=on]:bg-accent data-[state=on]:text-accent-foreground"
                >
                  <filter.icon />
                </Button>
              </DropdownMenuTrigger>
            </TooltipTrigger>
            <TooltipContent>{filter.label}</TooltipContent>
          </Tooltip>
          <DropdownMenuContent align="start" className="w-64">
            {filterItems}
          </DropdownMenuContent>
        </DropdownMenu>
      )}
      {testFiles && <ToolbarButton command={testFiles} />}
      {leadingCollapseAll && <ToolbarButton command={leadingCollapseAll} />}
      {leading && (
        <Separator
          orientation="vertical"
          className="mx-1 data-vertical:h-4 data-vertical:self-center"
        />
      )}
      <DiffReviewFileCount
        fileCount={fileCount}
        allFileCount={allFileCount}
        viewed={viewed}
        leadsToolbar={!leading}
      />
      <span className="flex items-center tabular-nums whitespace-nowrap">
        <LanguageBreakdown
          command={byId.get("show-language-breakdown")}
          breakdown={breakdown}
          filters={filters}
          dispatchFilter={dispatchFilter}
          open={languagesOpen}
          onOpenChange={setLanguagesOpen}
          restoreFocus={reviewActive}
        />
      </span>
      {comparison ?? (base && <DiffReviewBaseMenu base={base} />)}
      {ownedFiles?.pressed && (
        <FilterChip
          field="Owned by you"
          icon={<ownedFiles.icon aria-hidden />}
          removeLabel="Remove Owned by you filter"
          removeOnHover
          onRemove={() => {
            ownedFiles.setting?.choose("all");
            // The chip goes away with its ×, so focus stays in the toolbar.
            filterButton.current?.focus();
          }}
        />
      )}
      <span className="ml-auto flex items-center pr-1">{status}</span>
      {previousChange && <ToolbarButton command={previousChange} stepsReview />}
      {nextChange && <ToolbarButton command={nextChange} stepsReview />}
      {compact && !gatherIntoOptions && (
        <>
          <DiffReviewOptions
            layout={layout}
            whitespace={whitespace}
            sort={byId.get("sort-files")}
            wrap={byId.get("toggle-wrap")}
          />
          <ViewOptionsMenu
            commands={viewCommands.filter(
              (command) => command !== layout && command !== whitespace,
            )}
          />
        </>
      )}
      {compact && gatherIntoOptions && (
        <DiffReviewOptions
          sort={byId.get("sort-files")}
          wrap={byId.get("toggle-wrap")}
          // The filters' test file choices stand in for the cycling toggle.
          views={
            filter
              ? viewCommands.filter((command) => command.id !== "cycle-test-files")
              : viewCommands
          }
          filter={
            filter && {
              command: filter,
              items: filterItems,
              open: filtersOpen,
              onOpenChange: setFiltersOpen,
            }
          }
          triggerRef={filterButton}
          gathered
        />
      )}
      {!compact && (
        <DiffReviewOptions
          layout={layout}
          whitespace={whitespace}
          sort={byId.get("sort-files")}
          wrap={byId.get("toggle-wrap")}
        />
      )}
      {/* The source's controls wrap as one group, and within it once the group can't fit a row. */}
      {extra && (
        <span className="flex max-w-full min-w-0 flex-wrap items-center justify-end gap-x-1 gap-y-0.5">
          {extra}
        </span>
      )}
      {tree && <TreeToggle command={tree} popover={treePopover} />}
    </div>
  );
}

/** The filter menu's rows, in its own menu or in the Diff options menu of a narrow review. */
function FilterMenuItems({
  filters,
  dispatchFilter,
  languages,
  testCount,
  generatedCount,
  ownedFiles,
  viewedCount,
}: Pick<
  DiffReviewToolbarProps,
  "filters" | "dispatchFilter" | "languages" | "testCount" | "generatedCount"
> & {
  /** The shared owned-files command; absent while the reader owns no file. */
  ownedFiles?: DiffReviewCommand;
  /** How many files are viewed; absent where files can't be marked viewed. */
  viewedCount?: number;
}) {
  const ownedOnly = ownedFiles?.setting?.choices.find((choice) => choice.value === "only");
  const filtered = hasActiveFilters(filters);
  return (
    <>
      <DropdownMenuLabel className="flex items-center justify-between">
        Languages
        <button
          type="button"
          className="text-xs font-normal text-muted-foreground hover:text-foreground"
          onClick={() =>
            dispatchFilter({
              type: filters.selectedLanguages === null ? "hideAllLanguages" : "showAllLanguages",
            })
          }
        >
          {filters.selectedLanguages === null ? "Select none" : "Select all"}
        </button>
      </DropdownMenuLabel>
      {languages.map(({ language, count }) => (
        <DropdownMenuCheckboxItem
          key={language}
          checked={filters.selectedLanguages?.includes(language) ?? true}
          onSelect={(event) => event.preventDefault()}
          onCheckedChange={() => dispatchFilter({ type: "toggleLanguage", language })}
        >
          <span className="flex-1">{language}</span>
          <span className="text-xs text-muted-foreground tabular-nums">{count}</span>
        </DropdownMenuCheckboxItem>
      ))}
      <DropdownMenuSeparator />
      <DropdownMenuLabel>Test files ({testCount})</DropdownMenuLabel>
      <DropdownMenuRadioGroup
        value={filters.testFileView}
        onValueChange={(value) =>
          dispatchFilter({ type: "setTestFileView", value: value as DiffTestFileView })
        }
      >
        {(["all", "skipTests", "onlyTests"] as const).map((view) => (
          <DropdownMenuRadioItem
            key={view}
            value={view}
            onSelect={(event) => event.preventDefault()}
          >
            {testFileViewLabel(view)}
          </DropdownMenuRadioItem>
        ))}
      </DropdownMenuRadioGroup>
      <DropdownMenuSeparator />
      <DropdownMenuCheckboxItem
        checked={filters.showGeneratedFiles}
        title={GENERATED_FILES_NOTICE}
        onSelect={(event) => event.preventDefault()}
        onCheckedChange={(checked) =>
          dispatchFilter({ type: "setShowGeneratedFiles", value: checked === true })
        }
      >
        <span className="flex-1">Show generated files</span>
        <span className="text-xs text-muted-foreground tabular-nums">{generatedCount}</span>
      </DropdownMenuCheckboxItem>
      {viewedCount !== undefined && (
        <DropdownMenuCheckboxItem
          checked={filters.showViewedFiles}
          onSelect={(event) => event.preventDefault()}
          onCheckedChange={(checked) =>
            dispatchFilter({ type: "setShowViewedFiles", value: checked === true })
          }
        >
          <span className="flex-1">Show viewed files</span>
          <span className="text-xs text-muted-foreground tabular-nums">{viewedCount}</span>
        </DropdownMenuCheckboxItem>
      )}
      {ownedFiles?.setting && ownedOnly && (
        <DropdownMenuCheckboxItem
          checked={ownedFiles.pressed}
          onSelect={(event) => event.preventDefault()}
          onCheckedChange={(checked) =>
            ownedFiles.setting?.choose(checked === true ? "only" : "all")
          }
        >
          {ownedOnly.label}
        </DropdownMenuCheckboxItem>
      )}
      {filtered && (
        <>
          <DropdownMenuSeparator />
          <DropdownMenuItem onSelect={() => dispatchFilter({ type: "clearFilters" })}>
            Clear filters
          </DropdownMenuItem>
        </>
      )}
    </>
  );
}

/** The view controls of a narrow review; toggles keep the menu open to show their new state. */
function ViewOptionsMenu({ commands }: { commands: readonly DiffReviewCommand[] }) {
  const label = "More view options";
  return (
    <DropdownMenu>
      <Tooltip>
        <TooltipTrigger asChild>
          <DropdownMenuTrigger asChild>
            <Button
              type="button"
              variant="ghost"
              size="icon-sm"
              aria-label={label}
              data-state={commands.some((command) => command.pressed) ? "on" : "off"}
              className="data-[state=on]:bg-accent data-[state=on]:text-accent-foreground"
            >
              <MoreHorizontalIcon />
            </Button>
          </DropdownMenuTrigger>
        </TooltipTrigger>
        <TooltipContent>{label}</TooltipContent>
      </Tooltip>
      <DropdownMenuContent align="end" className="min-w-52">
        {commands.map((command) => (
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
        ))}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

/** A pressed toggle while the tree is docked; the trigger its popover returns focus to otherwise. */
function TreeToggle({ command, popover }: { command: DiffReviewCommand; popover: boolean }) {
  // The trigger names its popover (expanded, controls); a docked tree is no popup.
  const dockedState = popover
    ? {}
    : {
        "aria-pressed": command.pressed,
        "aria-haspopup": undefined,
        "aria-expanded": undefined,
        "aria-controls": undefined,
      };
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <PopoverTrigger asChild>
          <Button
            type="button"
            variant="ghost"
            size="icon-sm"
            aria-label={command.label}
            {...dockedState}
            disabled={command.unavailableReason !== undefined}
            data-state={command.pressed ? "on" : "off"}
            className="data-[state=on]:bg-accent data-[state=on]:text-accent-foreground"
            onClick={(event) => {
              if (popover) return;
              // Docking is the review's to toggle; skip the trigger's popover toggle.
              event.preventDefault();
              command.run();
            }}
          >
            <command.icon />
          </Button>
        </PopoverTrigger>
      </TooltipTrigger>
      <TooltipContent>{command.label}</TooltipContent>
    </Tooltip>
  );
}

/** With `stepsReview`, a press continues a change step still scrolling rather than ending it. */
function ToolbarButton({
  command,
  stepsReview = false,
}: {
  command: DiffReviewCommand;
  stepsReview?: boolean;
}) {
  const keys = command.shortcut ? shortcutKeys(command.shortcut) : [];
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size="icon-sm"
          aria-label={command.label}
          aria-keyshortcuts={command.shortcut ? shortcutAriaKeys(command.shortcut) : undefined}
          aria-pressed={command.pressed}
          disabled={command.unavailableReason !== undefined}
          data-state={command.pressed ? "on" : "off"}
          data-review-step={stepsReview || undefined}
          className="data-[state=on]:bg-accent data-[state=on]:text-accent-foreground"
          onClick={command.run}
        >
          <command.icon />
        </Button>
      </TooltipTrigger>
      <TooltipContent className="flex items-center gap-2">
        {command.label}
        {keys.length > 0 && <CompactShortcutKeys keys={keys} />}
      </TooltipContent>
    </Tooltip>
  );
}

/**
 * A spinner for work the review is still doing, with `label` in its tooltip and announced
 * politely. Its space is kept while idle, so the toolbar wraps the same either way, and the
 * live region stays mounted, so the label is read as it appears.
 */
export function DiffReviewToolbarProgress({ label, active }: { label: string; active: boolean }) {
  return (
    <span
      role="status"
      data-testid="diff-review-toolbar-status"
      className="flex size-3.5 shrink-0 items-center justify-center text-muted-foreground"
    >
      {active && (
        <Tooltip>
          <TooltipTrigger asChild>
            <span className="flex items-center" data-testid="diff-review-toolbar-progress">
              <Loader2Icon aria-hidden className="size-3.5 animate-spin" />
              <span className="sr-only">{label}</span>
            </span>
          </TooltipTrigger>
          <TooltipContent>{label}</TooltipContent>
        </Tooltip>
      )}
    </span>
  );
}
