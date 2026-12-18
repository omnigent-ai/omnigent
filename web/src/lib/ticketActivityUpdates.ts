import {
  factoryUpdatesSocket,
  setFactoryUpdatesProject,
  type SessionUpdatesFrame,
} from "./sessionUpdatesSocket";
import { ticketWatchKey, type TicketWatch } from "./sharedSessionUpdates";

const subscriptions = new Map<string, { ticket: TicketWatch; count: number }>();

let projectTimer: ReturnType<typeof setTimeout> | undefined;
let displayedProjectId: string | null = null;

function applyProject(): void {
  clearTimeout(projectTimer);
  projectTimer = undefined;
  setFactoryUpdatesProject(displayedProjectId);
}

function updateProject(projectId: string | null): void {
  displayedProjectId = projectId;
  if (subscriptions.size === 0) {
    applyProject();
    return;
  }
  clearTimeout(projectTimer);
  projectTimer = setTimeout(applyProject, 500);
}

/** The displayed board selects the route. Only ticket subscriptions own the connection. */
export function showFactoryProject(projectId: string): () => void {
  updateProject(projectId);
  return () => updateProject(null);
}

/** Share the Factory tab transport, retaining one watch per open ticket. */
export function watchTicketActivity(
  ticket: TicketWatch,
  listener: (frame: SessionUpdatesFrame) => void,
): () => void {
  const first = subscriptions.size === 0;
  const key = ticketWatchKey(ticket);
  const entry = subscriptions.get(key) ?? { ticket, count: 0 };
  entry.count += 1;
  subscriptions.set(key, entry);
  const unsubscribe = factoryUpdatesSocket.subscribe(listener);
  if (first) factoryUpdatesSocket.start();
  factoryUpdatesSocket.setWatchedTickets(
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
    factoryUpdatesSocket.setWatchedTickets([...subscriptions.values()].map((item) => item.ticket));
    if (subscriptions.size === 0) {
      factoryUpdatesSocket.stop();
      if (projectTimer !== undefined) applyProject();
    }
  };
}
