import { useCallback, useEffect, useState, useSyncExternalStore } from "react";
import { useQueryClient, type QueryClient } from "@tanstack/react-query";
import { Separator } from "@/components/ui/separator";
import {
  factoryKeys,
  getReadState,
  getTicket,
  type TicketReadPages,
  type TicketReadState,
} from "@/lib/factoryApi";
import type { ActivityData } from "./ticketActivityPages";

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
    incarnation: currentRows.every((row) => row.incarnation === currentRows[0].incarnation)
      ? currentRows[0].incarnation
      : undefined,
  };
}

/** The exact next event after a usable pre-open marker, or no displayable boundary. */
export function getFirstUnreadPosition(readState: TicketReadState | undefined): number | null {
  if (readState === undefined || !readState.unread || readState.seen_position === null) return null;
  const position = readState.seen_position + 1;
  return position <= readState.last_position ? position : null;
}

/** Captures the pre-read marker for this viewer and ticket lifetime before mark-seen runs. */
export function useInitialUnreadPosition(
  projectId: string,
  ticketId: string,
  viewerId: string | null,
  paused = false,
) {
  const client = useQueryClient();
  const subscribe = useCallback(
    (notify: () => void) => client.getQueryCache().subscribe(notify),
    [client],
  );
  const snapshot = useCallback(
    () =>
      client
        .getQueriesData<ActivityData>({
          queryKey: [...factoryKeys.ticket(projectId, ticketId), "events"],
        })
        .find(([, data]) => data?.pages[0]?.incarnation !== undefined)?.[1]?.pages[0]?.incarnation,
    [client, projectId, ticketId],
  );
  const incarnation = useSyncExternalStore(subscribe, snapshot, snapshot);
  const capture = () => {
    const readState = cachedTicketReadState(client, projectId, ticketId, viewerId);
    return {
      projectId,
      ticketId,
      viewerId,
      incarnation: readState?.incarnation ?? incarnation,
      refreshing: incarnation !== undefined && readState?.incarnation !== incarnation,
      hasKnownViewer: viewerId !== null,
      position: paused ? undefined : getFirstUnreadPosition(readState),
    };
  };
  const [captured, setCaptured] = useState<{
    projectId: string;
    ticketId: string;
    viewerId: string | null;
    incarnation: string | undefined;
    refreshing: boolean;
    hasKnownViewer: boolean;
    position: number | null | undefined;
  }>(capture);
  let current = captured;
  const scopeChanged = current.projectId !== projectId || current.ticketId !== ticketId;
  const viewerChanged = current.viewerId !== viewerId;
  const incarnationChanged = incarnation !== undefined && current.incarnation !== incarnation;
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
  } else if (incarnationChanged) {
    // Unknown or changed evidence needs an authoritative marker before acknowledgement.
    current = { ...current, incarnation, refreshing: true, position: undefined };
    setCaptured(current);
  } else if (current.position === undefined && !paused && !current.refreshing) {
    const readState = cachedTicketReadState(client, projectId, ticketId, viewerId);
    current = {
      ...current,
      incarnation: readState?.incarnation ?? current.incarnation,
      refreshing: incarnation !== undefined && readState?.incarnation !== incarnation,
      position: getFirstUnreadPosition(readState),
    };
    setCaptured(current);
  }
  const refreshing = current.refreshing;
  useEffect(() => {
    if (!refreshing || paused) return;
    let cancelled = false;
    let retry: ReturnType<typeof setTimeout> | undefined;
    const refresh = async () => {
      try {
        // Read the current stage directly: cached lanes may be collapsed or hold an old lifetime.
        const ticket = await getTicket(projectId, ticketId);
        let after: string | null = null;
        const cursors = new Set<string>();
        let readState: TicketReadState | undefined;
        do {
          if (cancelled) return;
          // oxlint-disable-next-line no-await-in-loop -- Each page needs the preceding cursor.
          const page = await getReadState(projectId, ticket.stage_id, after);
          if (cancelled) return;
          readState = page.data.find((row) => row.ticket_id === ticketId);
          after = page.next_cursor;
          if (after !== null && cursors.has(after)) break;
          if (after !== null) cursors.add(after);
        } while (readState === undefined && after !== null);
        // Missing or failed reads never stand in for a confirmed missing marker.
        if (
          readState === undefined ||
          (readState.incarnation !== undefined && readState.incarnation !== current.incarnation)
        )
          throw new Error("Ticket read state is unavailable");
        const position = getFirstUnreadPosition(readState);
        setCaptured((previous) =>
          previous.projectId === projectId &&
          previous.ticketId === ticketId &&
          previous.viewerId === viewerId &&
          previous.incarnation === current.incarnation
            ? { ...previous, refreshing: false, position }
            : previous,
        );
      } catch {
        // Retry temporary failures while keeping acknowledgements behind the read.
        if (!cancelled) retry = setTimeout(() => void refresh(), 5000);
      }
    };
    void refresh();
    return () => {
      cancelled = true;
      clearTimeout(retry);
    };
  }, [client, projectId, ticketId, viewerId, current.incarnation, refreshing, paused]);
  return {
    position: current.refreshing || paused ? undefined : (current.position ?? null),
    incarnation: current.incarnation,
  };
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
