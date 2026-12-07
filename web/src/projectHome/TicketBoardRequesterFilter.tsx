import { useEffect, useState } from "react";
import { HandIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { ButtonGroup } from "@/components/ui/button-group";
import { useViewerId } from "@/hooks/useViewerId";
import { userColor, userInitials } from "@/lib/userBadge";
import { cn } from "@/lib/utils";

function requesterFilterKey(projectId: string) {
  return `omnigent.ticketBoard.mine.${projectId}`;
}

function readMine(projectId: string | null): boolean {
  if (!projectId) return false;
  try {
    return window.localStorage.getItem(requesterFilterKey(projectId)) === "1";
  } catch {
    return false;
  }
}

// Same-tab copies of the filter (the page header and the board) follow one another.
const REQUESTER_FILTER_EVENT = "omnigent:ticket-board-mine";

/** Whether the board shows only the viewer's tickets; remembered per project. */
export function useBoardRequesterFilter(projectId: string | null) {
  const [mine, setMineState] = useState(() => readMine(projectId));
  useEffect(() => {
    setMineState(readMine(projectId));
    const sync = (event: Event) => {
      const detail = (event as CustomEvent<{ projectId: string; mine: boolean }>).detail;
      if (detail?.projectId === projectId) setMineState(detail.mine);
    };
    window.addEventListener(REQUESTER_FILTER_EVENT, sync);
    return () => window.removeEventListener(REQUESTER_FILTER_EVENT, sync);
  }, [projectId]);
  const setMine = (next: boolean) => {
    setMineState(next);
    if (!projectId) return;
    try {
      window.localStorage.setItem(requesterFilterKey(projectId), next ? "1" : "0");
    } catch {
      // Storage may be unavailable; the filter still applies for this view.
    }
    window.dispatchEvent(
      new CustomEvent(REQUESTER_FILTER_EVENT, { detail: { projectId, mine: next } }),
    );
  };
  return [mine, setMine] as const;
}

/** A board view's chip, such as "Needs you (N)": the cards in that view, and its choice. */
export interface BoardViewChip {
  count: number;
  active: boolean;
  onSelect: () => void;
}

/**
 * "All tickets" / "Your tickets" switch; "yours" means tickets you own. The compact chips add
 * the Needs you, Needs input and Stalled views, with Yours as a toggle that narrows whichever
 * is shown.
 */
export function TicketBoardRequesterFilter({
  mine,
  onChange,
  needsYou,
  needsInput,
  stalled,
  onShowAll,
  compact = false,
}: {
  mine: boolean;
  onChange: (mine: boolean) => void;
  /** "Needs you (N)", shown in the compact chips while any loaded card waits on the viewer. */
  needsYou?: BoardViewChip;
  /** "Needs input (N)", shown in the compact chips while any loaded card waits on a person. */
  needsInput?: BoardViewChip;
  /** "Stalled (N)", shown in the compact chips while any loaded card is stalled. */
  stalled?: BoardViewChip;
  /** Leaves the Needs you, Needs input or Stalled view for all tickets. */
  onShowAll?: () => void;
  /** A small row of chips, for the end of the page's tab row. */
  compact?: boolean;
}) {
  const options = [
    { value: false, label: "All tickets" },
    { value: true, label: "Your tickets" },
  ];
  if (compact)
    return (
      <RequesterFilterChips
        mine={mine}
        onChange={onChange}
        needsYou={needsYou}
        needsInput={needsInput}
        stalled={stalled}
        onShowAll={onShowAll}
      />
    );
  return (
    <ButtonGroup aria-label="Filter tickets by owner" data-testid="ticket-requester-filter">
      {options.map((option) => (
        <Button
          key={option.label}
          type="button"
          size="sm"
          variant={mine === option.value ? "secondary" : "ghost"}
          aria-pressed={mine === option.value}
          title={option.value ? "Only tickets you own" : undefined}
          onClick={() => onChange(option.value)}
        >
          {option.label}
        </Button>
      ))}
    </ButtonGroup>
  );
}

const CHIP =
  "inline-flex h-7 shrink-0 items-center gap-1.5 rounded-full px-3 text-[13px] font-medium whitespace-nowrap ring-1 transition-colors ring-inset focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none";
const CHIP_OFF = "text-foreground ring-border hover:bg-accent hover:text-foreground";

/**
 * The view toolbar's chips: one view at a time, in the brand accent, then the Yours toggle,
 * neutral when on like Group, since it narrows the view rather than replacing it.
 */
function RequesterFilterChips({
  mine,
  onChange,
  needsYou,
  needsInput,
  stalled,
  onShowAll,
}: {
  mine: boolean;
  onChange: (mine: boolean) => void;
  needsYou?: BoardViewChip;
  needsInput?: BoardViewChip;
  stalled?: BoardViewChip;
  onShowAll?: () => void;
}) {
  const viewerId = useViewerId();
  const allActive = !needsYou?.active && !needsInput?.active && !stalled?.active;
  // Clicking the view that's showing goes back to all tickets.
  const pick = (chip: BoardViewChip) => (chip.active ? onShowAll?.() : chip.onSelect());
  const viewChip = (selected: boolean) =>
    cn(CHIP, selected ? "bg-brand-accent/10 text-foreground ring-brand-accent/35" : CHIP_OFF);
  return (
    <div
      role="group"
      aria-label="Filter tickets"
      data-testid="ticket-requester-filter"
      className="flex items-center gap-1.5"
    >
      <button
        type="button"
        aria-pressed={allActive}
        onClick={onShowAll}
        className={viewChip(allActive)}
      >
        <span className="text-optical">All tickets</span>
      </button>
      {needsYou && (needsYou.count > 0 || needsYou.active) && (
        <button
          type="button"
          aria-pressed={needsYou.active}
          title="Only tickets waiting on you, or on a group you're in such as the product approvers"
          data-testid="ticket-needs-you-filter"
          onClick={() => pick(needsYou)}
          className={viewChip(needsYou.active)}
        >
          <HandIcon aria-hidden className="size-3.5 text-muted-foreground" />
          <span className="text-optical">Needs you ({needsYou.count})</span>
        </button>
      )}
      {needsInput && (needsInput.count > 0 || needsInput.active) && (
        <button
          type="button"
          aria-pressed={needsInput.active}
          title="Only tickets waiting on anyone's input"
          data-testid="ticket-needs-input-filter"
          onClick={() => pick(needsInput)}
          className={viewChip(needsInput.active)}
        >
          <span className="text-optical">Needs input ({needsInput.count})</span>
        </button>
      )}
      {stalled && (stalled.count > 0 || stalled.active) && (
        <button
          type="button"
          aria-pressed={stalled.active}
          title="Only cards no one has worked on for a while"
          data-testid="ticket-stalled-filter"
          onClick={() => pick(stalled)}
          className={cn(
            viewChip(stalled.active),
            !stalled.active && "text-foreground ring-amber-500/40 hover:text-foreground",
          )}
        >
          <span className="text-optical">Stalled ({stalled.count})</span>
        </button>
      )}
      <span aria-hidden className="mx-0.5 h-4 w-px shrink-0 bg-border" />
      <button
        type="button"
        aria-pressed={mine}
        aria-label="Your tickets"
        title="Only tickets you own, in any view"
        onClick={() => onChange(!mine)}
        className={cn(
          CHIP,
          mine ? "bg-accent text-foreground ring-foreground/30" : CHIP_OFF,
          viewerId && "pl-1",
        )}
      >
        {viewerId && (
          <span
            aria-hidden
            className="inline-flex size-5 items-center justify-center rounded-full text-[9px] font-semibold text-white"
            style={{ backgroundColor: userColor(viewerId) }}
          >
            <span className="text-optical">{userInitials(viewerId)}</span>
          </span>
        )}
        <span className="text-optical">Yours</span>
      </button>
    </div>
  );
}
