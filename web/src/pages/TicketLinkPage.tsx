import { useQuery } from "@tanstack/react-query";
import { useEffect } from "react";

import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import { findTicketByNumber, parseTicketNumber, ticketNumberLabel } from "@/lib/projectTicketsApi";
import { Link, useNavigate, useParams } from "@/lib/routing";
import { ApiError } from "@/lib/sessionsApi";
import {
  OPEN_TICKET_PAGE_STATE,
  projectHomePath,
  ticketPanelSearch,
} from "@/projectHome/projectHomeNavigation";

/**
 * A ticket's short link, `/tickets/T-412`: finds the ticket in whichever project holds it
 * and opens it there on its own page. A number in a project the viewer can't read looks
 * the same as one no ticket has.
 */
export function TicketLinkPage() {
  const { ticketRef = "" } = useParams<{ ticketRef: string }>();
  const number = parseTicketNumber(ticketRef);
  const navigate = useNavigate();
  const found = useQuery({
    queryKey: ["ticket-number", number],
    queryFn: () => findTicketByNumber(number ?? 0),
    enabled: number !== null,
    retry: false,
  });
  useEffect(() => {
    if (!found.data) return;
    navigate(`${projectHomePath(found.data.project_id)}${ticketPanelSearch(found.data.id)}`, {
      replace: true,
      state: OPEN_TICKET_PAGE_STATE,
    });
  }, [found.data, navigate]);

  const missing =
    number === null || (found.error instanceof ApiError && found.error.status === 404);
  if (missing || found.isError) {
    const label = number === null ? ticketRef : ticketNumberLabel(number);
    return (
      <div className="flex flex-1 items-center justify-center px-6">
        <div role="alert" className="flex max-w-sm flex-col items-center gap-3 text-center">
          <h1 className="text-lg font-medium text-foreground">
            {missing ? `No ticket ${label}` : `Couldn't open ${label}`}
          </h1>
          <p className="text-ui text-muted-foreground">
            {missing
              ? "There's no ticket with that number on a project you can open."
              : "Something went wrong while looking it up."}
          </p>
          {missing ? (
            <Button asChild variant="outline">
              <Link to="/">Back to home</Link>
            </Button>
          ) : (
            <Button variant="outline" onClick={() => void found.refetch()}>
              Try again
            </Button>
          )}
        </div>
      </div>
    );
  }
  return (
    <div className="flex flex-1 items-center justify-center">
      <Spinner className="size-5 text-muted-foreground" aria-label={`Opening ${ticketRef}`} />
    </div>
  );
}
