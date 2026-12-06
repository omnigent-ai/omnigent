import { useEffect, useRef, useState, type KeyboardEvent } from "react";
import {
  ChevronDownIcon,
  ChevronLeftIcon,
  ChevronRightIcon,
  Rows3Icon,
  SearchIcon,
} from "lucide-react";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
  DropdownMenuSub,
  DropdownMenuSubContent,
  DropdownMenuSubTrigger,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { buttonVariants } from "@/components/ui/button";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import {
  BOARD_GROUPINGS,
  GROUPING_LABELS,
  groupingLabelKey,
  groupingTitle,
  isListedLabelKey,
  labelGrouping,
  type BoardGrouping,
} from "./boardGrouping";
import { useTicketLabelKeys } from "./useProjectTickets";

/** "Group" menu for the board toolbar: splits the board into swim lanes, or not. */
export function BoardGroupMenu({
  projectId,
  grouping,
  onChange,
}: {
  projectId: string | null;
  grouping: BoardGrouping;
  onChange: (grouping: BoardGrouping) => void;
}) {
  const isMobile = useIsMobileViewport();
  const [open, setOpen] = useState(false);
  // Phones have no room for a side flyout, so Label swaps the menu body to the key list.
  const [labelsInPlace, setLabelsInPlace] = useState(false);
  const grouped = grouping !== "none";
  const label = grouped ? `Group: ${groupingTitle(grouping)}` : "Group tickets into lanes";
  const activeKey = groupingLabelKey(grouping);
  const picker = (
    <LabelKeyPicker
      projectId={projectId}
      activeKey={activeKey}
      // A phone's keyboard would cover the list, so there the field waits for a tap.
      focusSearch={!isMobile}
      onChange={(next) => {
        onChange(next);
        // Enter in the search field picks without a menu item, so close the menu here too.
        setOpen(false);
      }}
    />
  );
  return (
    <DropdownMenu
      open={open}
      onOpenChange={(next) => {
        setOpen(next);
        if (!next) setLabelsInPlace(false);
      }}
    >
      <DropdownMenuTrigger
        data-testid="ticket-board-group"
        aria-label={label}
        title={label}
        className={buttonVariants({ variant: "ghost" })}
      >
        <Rows3Icon className="size-3.5" aria-hidden />
        {/* A narrow toolbar keeps the icon and chevron, so it fits one row. */}
        <span className="max-w-40 truncate text-optical sm:@max-[72rem]/topbar:hidden">
          {grouped ? `Group: ${groupingTitle(grouping)}` : "Group"}
        </span>
        <ChevronDownIcon className="size-3.5 opacity-60" aria-hidden />
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" className="min-w-44">
        {labelsInPlace ? (
          <>
            <DropdownMenuItem
              onSelect={(event) => {
                event.preventDefault();
                setLabelsInPlace(false);
              }}
            >
              <ChevronLeftIcon aria-hidden />
              Group by label
            </DropdownMenuItem>
            <DropdownMenuSeparator />
            {picker}
          </>
        ) : (
          <>
            <DropdownMenuLabel>Group by</DropdownMenuLabel>
            <DropdownMenuRadioGroup
              value={activeKey === null ? grouping : ""}
              onValueChange={(value) => onChange(value as BoardGrouping)}
            >
              {BOARD_GROUPINGS.map((option) => (
                <DropdownMenuRadioItem key={option} value={option}>
                  {GROUPING_LABELS[option]}
                </DropdownMenuRadioItem>
              ))}
            </DropdownMenuRadioGroup>
            <DropdownMenuSeparator />
            {isMobile ? (
              <DropdownMenuItem
                data-testid="ticket-board-group-label"
                onSelect={(event) => {
                  event.preventDefault();
                  setLabelsInPlace(true);
                }}
              >
                <LabelEntry activeKey={activeKey} />
                <ChevronRightIcon className="ml-auto" aria-hidden />
              </DropdownMenuItem>
            ) : (
              <DropdownMenuSub>
                <DropdownMenuSubTrigger data-testid="ticket-board-group-label">
                  <LabelEntry activeKey={activeKey} />
                </DropdownMenuSubTrigger>
                <DropdownMenuSubContent className="w-56">{picker}</DropdownMenuSubContent>
              </DropdownMenuSub>
            )}
          </>
        )}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

/** "Label", with the key in use when the board groups by one. */
function LabelEntry({ activeKey }: { activeKey: string | null }) {
  return (
    <span className="flex min-w-0 flex-1 items-baseline gap-2">
      Label
      {activeKey && (
        <span className="ml-auto max-w-28 truncate text-sm text-muted-foreground">{activeKey}</span>
      )}
    </span>
  );
}

/** The project's label keys to group by, with a search field over them. */
function LabelKeyPicker({
  projectId,
  activeKey,
  focusSearch,
  onChange,
}: {
  projectId: string | null;
  activeKey: string | null;
  focusSearch: boolean;
  onChange: (grouping: BoardGrouping) => void;
}) {
  const keys = useTicketLabelKeys(projectId, true);
  const [search, setSearch] = useState("");
  const field = useRef<HTMLInputElement>(null);
  const list = useRef<HTMLDivElement>(null);
  // The menu places focus as the list opens; the field takes it a frame later, so typing filters.
  useEffect(() => {
    if (!focusSearch) return;
    const frame = requestAnimationFrame(() => field.current?.focus({ preventScroll: true }));
    return () => cancelAnimationFrame(frame);
  }, [focusSearch]);
  const listed = (keys.data?.data ?? []).filter((entry) => isListedLabelKey(entry.key));
  // The key in use stays pickable even once no ticket carries it.
  const all =
    activeKey && !listed.some((entry) => entry.key === activeKey)
      ? [{ key: activeKey, value_count: 0 }, ...listed]
      : listed;
  const query = search.trim().toLowerCase();
  const matches = query ? all.filter((entry) => entry.key.toLowerCase().includes(query)) : all;
  const onKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
    if (event.key === "ArrowDown") {
      event.preventDefault();
      list.current?.querySelector<HTMLElement>("[role='menuitemradio']")?.focus();
      return;
    }
    if (event.key === "Enter" && matches.length === 1) {
      event.preventDefault();
      onChange(labelGrouping(matches[0].key));
      return;
    }
    // Escape still closes the menu; every other key types into the field.
    if (event.key !== "Escape") event.stopPropagation();
  };
  return (
    <>
      <div className="flex items-center gap-2 border-b px-2 pb-1.5">
        <SearchIcon className="size-3.5 shrink-0 text-muted-foreground" aria-hidden />
        <input
          ref={field}
          aria-label="Find a label"
          data-testid="ticket-board-group-label-search"
          className="w-full bg-transparent py-1 text-sm outline-none placeholder:text-muted-foreground"
          placeholder="Find a label"
          value={search}
          onChange={(event) => setSearch(event.target.value)}
          onKeyDown={onKeyDown}
        />
      </div>
      <div
        ref={list}
        className="max-h-64 overflow-y-auto pt-1"
        onKeyDown={(event) => {
          // ↑ from the first key goes back to the search field.
          const first = list.current?.querySelector("[role='menuitemradio']");
          if (event.key === "ArrowUp" && event.target === first) {
            event.preventDefault();
            event.stopPropagation();
            field.current?.focus();
          }
        }}
      >
        {keys.isPending ? (
          <p className="px-2 py-1.5 text-sm text-muted-foreground">Loading labels…</p>
        ) : keys.isError ? (
          <p className="px-2 py-1.5 text-sm text-muted-foreground">Couldn't load labels.</p>
        ) : all.length === 0 ? (
          <p className="px-2 py-1.5 text-sm whitespace-normal text-muted-foreground">
            No ticket here has a label of its own yet.
          </p>
        ) : matches.length === 0 ? (
          <p className="px-2 py-1.5 text-sm whitespace-normal text-muted-foreground">
            No labels match "{search.trim()}".
          </p>
        ) : (
          <DropdownMenuRadioGroup
            value={activeKey === null ? "" : labelGrouping(activeKey)}
            onValueChange={(value) => onChange(value as BoardGrouping)}
          >
            {matches.map((entry) => (
              <DropdownMenuRadioItem
                key={entry.key}
                value={labelGrouping(entry.key)}
                textValue={entry.key}
              >
                <span className="min-w-0 flex-1 truncate">{entry.key}</span>
                {entry.value_count > 0 && (
                  <span
                    className="text-xs text-muted-foreground tabular-nums"
                    title={`${entry.value_count} ${entry.value_count === 1 ? "value" : "values"} on unfinished tickets, one lane each`}
                  >
                    {entry.value_count}
                  </span>
                )}
              </DropdownMenuRadioItem>
            ))}
          </DropdownMenuRadioGroup>
        )}
        {keys.data?.has_more && !query && (
          <p className="px-2 py-1.5 text-xs whitespace-normal text-muted-foreground">
            Showing the 200 most used labels.
          </p>
        )}
      </div>
    </>
  );
}
