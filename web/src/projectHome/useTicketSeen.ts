import { useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import {
  activityCovers,
  markTicketSeen,
  type ProjectTicket,
  type TicketEvent,
} from "@/lib/projectTicketsApi";

/**
 * Tracks what the viewer had not seen when they opened a ticket: the first new
 * activity position (frozen for the panel's lifetime so the "New" divider stays put),
 * a one-time scroll to it, and advancing the server-side seen marker as activity loads.
 */
export function useTicketSeen({
  projectId,
  ticket,
  events,
  hasNextPage,
  isFetching,
  fetchNextPage,
  scrollToNew = true,
  loadsOlder = true,
}: {
  projectId: string;
  ticket: ProjectTicket;
  events: TicketEvent[];
  hasNextPage: boolean;
  isFetching: boolean;
  fetchNextPage: () => unknown;
  /** False when another target, like an Inbox question, owns the initial scroll. */
  scrollToNew?: boolean;
  /** Whether the next page holds older events (newest first) or newer ones. */
  loadsOlder?: boolean;
}) {
  const client = useQueryClient();
  const [firstNewPosition] = useState(() => ticket.first_new_position ?? null);
  const dividerRef = useRef<HTMLLIElement | null>(null);
  const scrolled = useRef(false);
  const sentPosition = useRef(ticket.viewer_seen_position ?? -1);
  // Agents' ticket reads omit seen state; only a viewer-aware server records it.
  const tracked = ticket.viewer_seen_position !== undefined;

  // Load further pages until the first new item is loaded.
  const reached =
    firstNewPosition !== null && activityCovers(events, !hasNextPage, firstNewPosition, loadsOlder);
  useEffect(() => {
    if (firstNewPosition !== null && !reached && hasNextPage && !isFetching) {
      void fetchNextPage();
    }
  }, [firstNewPosition, reached, hasNextPage, isFetching, fetchNextPage]);

  const dividerPosition =
    firstNewPosition === null || !reached
      ? null
      : (events.find((event) => event.position >= firstNewPosition)?.position ?? null);

  useEffect(() => {
    if (!scrollToNew || scrolled.current || dividerPosition === null || !dividerRef.current) {
      return;
    }
    scrolled.current = true;
    // A direct jump: a smooth one passes the earlier-activity loader, and the page it loads
    // above leaves the jump short of the divider.
    dividerRef.current.scrollIntoView({ block: "start" });
  }, [dividerPosition, scrollToNew]);

  const latestPosition = events.reduce((latest, event) => Math.max(latest, event.position), -1);
  useEffect(() => {
    if (!tracked || latestPosition <= sentPosition.current) return;
    sentPosition.current = latestPosition;
    markTicketSeen(projectId, ticket.id, latestPosition)
      .then(() => {
        void client.invalidateQueries({ queryKey: ["project-tickets", projectId, "board"] });
        void client.invalidateQueries({
          queryKey: ["project-tickets", projectId, ticket.id],
          exact: true,
        });
      })
      .catch(() => {
        // Best effort: the next load retries from the server's marker.
        sentPosition.current = Math.min(sentPosition.current, ticket.viewer_seen_position ?? -1);
      });
  }, [tracked, latestPosition, projectId, ticket.id, ticket.viewer_seen_position, client]);

  return { dividerPosition, dividerRef };
}
