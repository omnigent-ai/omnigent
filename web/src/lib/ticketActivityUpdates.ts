import { sessionUpdatesSocket, type SessionUpdatesFrame } from "./sessionUpdatesSocket";
import { ticketWatchKey, type TicketWatch } from "./sharedSessionUpdates";

const subscriptions = new Map<string, { ticket: TicketWatch; count: number }>();

/** Share the existing tab transport, retaining one watch per open ticket. */
export function watchTicketActivity(
  ticket: TicketWatch,
  listener: (frame: SessionUpdatesFrame) => void,
): () => void {
  const key = ticketWatchKey(ticket);
  const entry = subscriptions.get(key) ?? { ticket, count: 0 };
  entry.count += 1;
  subscriptions.set(key, entry);
  const unsubscribe = sessionUpdatesSocket.subscribe(listener);
  sessionUpdatesSocket.setWatchedTickets(
    [...subscriptions.values()].map((item) => item.ticket),
    { force: true },
  );
  let disposed = false;
  return () => {
    if (disposed) return;
    disposed = true;
    unsubscribe();
    entry.count -= 1;
    if (entry.count === 0) subscriptions.delete(key);
    sessionUpdatesSocket.setWatchedTickets([...subscriptions.values()].map((item) => item.ticket));
  };
}
