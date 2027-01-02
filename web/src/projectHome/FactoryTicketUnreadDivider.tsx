import { useState } from "react";
import { useQueryClient, type QueryClient } from "@tanstack/react-query";
import { Separator } from "@/components/ui/separator";
import { factoryKeys, type TicketReadPages, type TicketReadState } from "@/lib/factoryApi";

function cachedTicketReadState(
  client: QueryClient,
  projectId: string,
  ticketId: string,
  viewerId: string | null,
): TicketReadState | undefined {
  const readKey = factoryKeys.boardReadState(projectId, viewerId);
  const rows: TicketReadState[] = [];
  for (const snapshot of client.getQueryCache().findAll({ queryKey: readKey })) {
    const data = snapshot.state.data as TicketReadPages | undefined;
    const matching = Object.values(data ?? {}).flatMap((page) =>
      page.filter((readState) => readState.ticket_id === ticketId),
    );
    rows.push(...matching);
  }
  if (rows.length === 0) return undefined;

  // Activity positions advance monotonically. At the latest position, a missing
  // marker cannot be reconstructed from another lane's older retained marker.
  const lastPosition = Math.max(...rows.map((readState) => readState.last_position));
  const currentRows = rows.filter((readState) => readState.last_position === lastPosition);
  const markers = currentRows.map((readState) => readState.seen_position);
  const seenPosition = markers.includes(null) ? null : Math.max(...(markers as number[]));
  return {
    ticket_id: ticketId,
    seen_position: seenPosition,
    last_position: lastPosition,
    unread: currentRows.every((readState) => readState.unread),
  };
}

/** The exact next event after a usable pre-open marker, or no displayable boundary. */
export function getFirstUnreadPosition(readState: TicketReadState | undefined): number | null {
  if (readState === undefined || !readState.unread || readState.seen_position === null) return null;
  const position = readState.seen_position + 1;
  return position <= readState.last_position ? position : null;
}

/** Captures a loaded marker once for this account/project/ticket, before mark-seen runs. */
export function useInitialUnreadPosition(
  projectId: string,
  ticketId: string,
  viewerId: string | null,
  paused = false,
) {
  const client = useQueryClient();
  const capture = () => ({
    projectId,
    ticketId,
    viewerId,
    hasKnownViewer: viewerId !== null,
    position: paused
      ? undefined
      : getFirstUnreadPosition(cachedTicketReadState(client, projectId, ticketId, viewerId)),
  });
  const [captured, setCaptured] = useState<{
    projectId: string;
    ticketId: string;
    viewerId: string | null;
    hasKnownViewer: boolean;
    position: number | null | undefined;
  }>(capture);
  let current = captured;
  const scopeChanged = current.projectId !== projectId || current.ticketId !== ticketId;
  const viewerChanged = current.viewerId !== viewerId;
  // The first null-to-known transition resolves the account that supplied the cached row.
  const initialViewerResolution =
    !scopeChanged &&
    viewerChanged &&
    current.viewerId === null &&
    viewerId !== null &&
    !current.hasKnownViewer;
  if (viewerChanged && !initialViewerResolution) {
    current = { ...current, projectId, ticketId, viewerId, hasKnownViewer: true, position: null };
    setCaptured(current);
  } else if (viewerChanged) {
    current = { ...current, viewerId, hasKnownViewer: true };
    setCaptured(current);
  } else if (scopeChanged) {
    current = capture();
    setCaptured(current);
  } else if (current.position === undefined && !paused) {
    current = {
      ...current,
      position: getFirstUnreadPosition(
        cachedTicketReadState(client, projectId, ticketId, viewerId),
      ),
    };
    setCaptured(current);
  }
  return current.position ?? null;
}

/** Marks the exact first unread event once that event is present in the loaded activity. */
export function FactoryTicketUnreadDivider({
  firstUnreadPosition: boundaryPosition,
  eventPosition,
  unreadAbove = false,
}: {
  firstUnreadPosition: number | null;
  eventPosition: number;
  /** A newest-first timeline lists unread activity above the divider. */
  unreadAbove?: boolean;
}) {
  if (boundaryPosition !== eventPosition) return null;
  return (
    <li
      aria-label={unreadAbove ? "Unread activity above" : "Unread activity begins"}
      className="grid min-w-0 grid-cols-[minmax(0,1fr)_auto_minmax(0,1fr)] items-center gap-2 text-xs font-medium text-muted-foreground"
      data-testid="factory-ticket-unread-divider"
    >
      <Separator />
      <span>Unread</span>
      <Separator />
    </li>
  );
}
