import { Separator } from "@/components/ui/separator";
import type { TicketReadState } from "@/lib/factoryApi";

/** The exact next event after a usable pre-open marker, or no displayable boundary. */
export function getFirstUnreadPosition(readState: TicketReadState | undefined): number | null {
  if (readState === undefined || !readState.unread || readState.seen_position === null) return null;
  const position = readState.seen_position + 1;
  return position <= readState.last_position ? position : null;
}

/** Marks the exact first unread event once that event is present in the loaded activity. */
export function FactoryTicketUnreadDivider({
  firstUnreadPosition: boundaryPosition,
  eventPosition,
}: {
  firstUnreadPosition: number | null;
  eventPosition: number;
}) {
  if (boundaryPosition !== eventPosition) return null;
  return (
    <li
      aria-label="Unread activity begins"
      className="grid min-w-0 grid-cols-[minmax(0,1fr)_auto_minmax(0,1fr)] items-center gap-2 text-xs font-medium text-muted-foreground"
      data-testid="factory-ticket-unread-divider"
    >
      <Separator />
      <span>Unread</span>
      <Separator />
    </li>
  );
}
