import { getCachedServerInfo } from "./capabilities";
import {
  factoryUpdatesSocket,
  setFactoryUpdatesProject,
  type SessionUpdatesFrame,
} from "./sessionUpdatesSocket";
import { ticketWatchKey, type TicketWatch } from "./sharedSessionUpdates";

const subscriptions = new Map<string, { ticket: TicketWatch; count: number }>();

type ProjectView = "page" | "settings";
const displayed: Record<ProjectView, string | null> = { page: null, settings: null };
let projectTimer: ReturnType<typeof setTimeout> | undefined;
let watchedProject: string | null = null;

function updateWatches(force = false): void {
  const watched = [...subscriptions.values()]
    .map((item) => item.ticket)
    .filter((ticket) => watchedProject === null || ticket.project_id === watchedProject);
  if (force) factoryUpdatesSocket.setWatchedTickets(watched, { force: true });
  else factoryUpdatesSocket.setWatchedTickets(watched);
}

function refreshProject(): void {
  clearTimeout(projectTimer);
  if (!getCachedServerInfo()?.factory_project_updates) {
    // An older server may take over while a ticket is still open.
    watchedProject = null;
    setFactoryUpdatesProject(null);
    updateWatches();
    if (subscriptions.size > 0) factoryUpdatesSocket.start();
    return;
  }
  const projectId = displayed.settings ?? displayed.page;
  if (projectId === watchedProject) return;
  projectTimer = setTimeout(() => {
    watchedProject = projectId;
    setFactoryUpdatesProject(projectId);
    updateWatches();
  }, 500);
}

/** Settings can cover another project's board or session without unmounting it. */
export function showFactoryProject(projectId: string, source: ProjectView): () => void {
  displayed[source] = projectId;
  refreshProject();
  return () => {
    displayed[source] = null;
    refreshProject();
  };
}

/** Share the Factory tab transport, retaining one watch per open ticket. */
export function watchTicketActivity(
  ticket: TicketWatch,
  listener: (frame: SessionUpdatesFrame) => void,
): () => void {
  const key = ticketWatchKey(ticket);
  const entry = subscriptions.get(key) ?? { ticket, count: 0 };
  entry.count += 1;
  subscriptions.set(key, entry);
  const unsubscribe = factoryUpdatesSocket.subscribe(listener);
  if (!getCachedServerInfo()?.factory_project_updates) factoryUpdatesSocket.start();
  updateWatches(true);
  let disposed = false;
  return () => {
    if (disposed) return;
    disposed = true;
    unsubscribe();
    entry.count -= 1;
    if (entry.count === 0) subscriptions.delete(key);
    updateWatches();
    if (subscriptions.size === 0 && !getCachedServerInfo()?.factory_project_updates)
      factoryUpdatesSocket.stop();
  };
}
