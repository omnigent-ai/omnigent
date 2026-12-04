import { useQueryClient } from "@tanstack/react-query";
import type { MouseEvent, ReactNode } from "react";
import { useInRouterContext } from "react-router-dom";

import { showToast } from "@/components/ui/toast";
import { withBasePath } from "@/lib/basePath";
import { findTicketByNumber, ticketNumberLabel, ticketNumberPath } from "@/lib/projectTicketsApi";
import { Link, useLocation, useNavigate } from "@/lib/routing";
import { ApiError } from "@/lib/sessionsApi";
import { cn } from "@/lib/utils";

import { projectHomePath, ticketPanelSearch } from "./projectHomeNavigation";

// Ticket numbers don't move between projects, so a found one can be reused for a while.
const FOUND_TICKET_STALE_MS = 5 * 60_000;

interface TicketReferenceLinkProps {
  number: number;
  className?: string;
  children: ReactNode;
}

/**
 * A ticket number in markdown, such as `T-856`. Its href is the ticket's short link, so
 * a new tab or a copied link works anywhere. A plain click looks the number up once and
 * opens the ticket in its project's panel, as a click on the board does.
 */
export function TicketReferenceLink(props: TicketReferenceLinkProps) {
  // Markdown also renders outside the router (stories, embeds); there the href navigates.
  if (!useInRouterContext()) {
    return (
      <a
        href={withBasePath(ticketNumberPath(props.number))}
        className={props.className}
        data-streamdown="link"
        data-testid="ticket-reference"
      >
        {props.children}
      </a>
    );
  }
  return <RoutedTicketReferenceLink {...props} />;
}

function RoutedTicketReferenceLink({ number, className, children }: TicketReferenceLinkProps) {
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const location = useLocation();
  const label = ticketNumberLabel(number);

  async function open(event: MouseEvent<HTMLAnchorElement>) {
    // A bubble or card around the link shouldn't treat the click as its own.
    event.stopPropagation();
    // Modified clicks keep the browser's own handling, such as opening a new tab.
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0)
      return;
    event.preventDefault();
    try {
      const found = await queryClient.fetchQuery({
        queryKey: ["ticket-number", number],
        queryFn: () => findTicketByNumber(number),
        staleTime: FOUND_TICKET_STALE_MS,
        retry: false,
      });
      const projectPath = projectHomePath(found.project_id);
      // On that project's page already, keep its tab and filters, as a board click does.
      const search =
        location.pathname === projectPath ? new URLSearchParams(location.search) : undefined;
      navigate(`${projectPath}${ticketPanelSearch(found.id, search)}`);
    } catch (error) {
      showToast(
        error instanceof ApiError && error.status === 404
          ? `No ticket ${label} that you can open`
          : `Couldn't open ${label}. Try again.`,
      );
    }
  }

  return (
    <Link
      to={ticketNumberPath(number)}
      onClick={(event) => void open(event)}
      className={cn("tabular-nums", className)}
      data-streamdown="link"
      data-testid="ticket-reference"
      aria-label={`Open ticket ${label}`}
    >
      {children}
    </Link>
  );
}
