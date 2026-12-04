import type { MouseEvent } from "react";

import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { ticketNumberLabel, ticketNumberPath } from "@/lib/projectTicketsApi";
import { Link } from "@/lib/routing";
import { cn } from "@/lib/utils";

/** A ticket's number as plain text above its title, on a card or a search result. */
export function TicketNumberLabel({
  number,
  className,
}: {
  number: number | null | undefined;
  className?: string;
}) {
  if (number == null) return null;
  return (
    <span
      data-testid="ticket-number"
      className={cn(
        "block text-xs leading-4 font-medium whitespace-nowrap text-muted-foreground tabular-nums",
        className,
      )}
    >
      {ticketNumberLabel(number)}
    </span>
  );
}

/**
 * The open ticket's number, linking to its short URL. A plain click opens the ticket on
 * its own page in place; a new tab, or a copied link, goes through `/tickets/T-412`.
 */
export function TicketNumberLink({
  number,
  expanded,
  onOpenPage,
}: {
  number: number | null | undefined;
  /** Already on its own page, so a click has nowhere else to go. */
  expanded: boolean;
  onOpenPage?: () => void;
}) {
  if (number == null) return null;
  const label = ticketNumberLabel(number);
  const tooltip = expanded || !onOpenPage ? label : `Open ${label} on its own page`;
  function openInPlace(event: MouseEvent<HTMLAnchorElement>) {
    // Modified clicks keep the browser's own handling, such as opening a new tab.
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0)
      return;
    if (!onOpenPage) return;
    event.preventDefault();
    if (!expanded) onOpenPage();
  }
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Link
          to={ticketNumberPath(number)}
          onClick={openInPlace}
          data-testid="ticket-number-link"
          aria-label={tooltip}
          className={cn(
            "-ml-1 inline-flex min-h-6 items-center self-start rounded-sm px-1 text-sm font-medium text-muted-foreground tabular-nums",
            // A faint dotted underline marks it as a link; hover makes it solid.
            "underline decoration-muted-foreground/40 decoration-dotted underline-offset-4",
            "hover:text-foreground hover:decoration-solid hover:decoration-foreground",
            "focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background focus-visible:outline-none",
          )}
        >
          {label}
        </Link>
      </TooltipTrigger>
      <TooltipContent side="right">{tooltip}</TooltipContent>
    </Tooltip>
  );
}
