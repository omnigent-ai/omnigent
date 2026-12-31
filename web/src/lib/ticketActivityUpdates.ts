import { getCachedServerInfo } from "./capabilities";
import {
  factorySettingsSocket,
  factoryUpdatesSocket,
  setFactoryUpdatesProject,
  type SessionUpdatesFrame,
} from "./sessionUpdatesSocket";
import { ticketWatchKey, type TicketWatch } from "./sharedSessionUpdates";

const subscriptions = new Map<string, { ticket: TicketWatch; count: number }>();

let projectTimer: ReturnType<typeof setTimeout> | undefined;
let displayedProjectId: string | null = null;
let boardSubscriptions = 0;

function applyProject(): void {
  clearTimeout(projectTimer);
  projectTimer = undefined;
  setFactoryUpdatesProject(displayedProjectId);
  // The route may have just become a project; a settings watcher can now open.
  syncSettingsSocket();
}

function updateProject(projectId: string | null): void {
  displayedProjectId = projectId;
  if (subscriptions.size === 0 && boardSubscriptions === 0) {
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

/** Retain a board watch independently of the displayed project's route. */
export function watchFactoryBoard(listener: (frame: SessionUpdatesFrame) => void): () => void {
  boardSubscriptions += 1;
  const unsubscribe = factoryUpdatesSocket.subscribe(listener);
  factoryUpdatesSocket.setWatchedBoard(true);
  factoryUpdatesSocket.start();
  return () => {
    unsubscribe();
    boardSubscriptions -= 1;
    factoryUpdatesSocket.setWatchedBoard(boardSubscriptions > 0);
    if (boardSubscriptions === 0 && subscriptions.size === 0) {
      factoryUpdatesSocket.stop();
      if (projectTimer !== undefined) applyProject();
    }
  };
}

let settingsWatchers = 0;

/**
 * Keep this tab's settings connection open for an owner's displayed board. It opens
 * with no ticket watch, only while the board's route is a project (not the root
 * fallback), and closes when the last watcher leaves.
 */
export function watchProjectSettings(listener: (frame: SessionUpdatesFrame) => void): () => void {
  const unsubscribe = factorySettingsSocket.subscribe(listener);
  settingsWatchers += 1;
  syncSettingsSocket();
  let disposed = false;
  return () => {
    if (disposed) return;
    disposed = true;
    unsubscribe();
    settingsWatchers -= 1;
    syncSettingsSocket();
  };
}

function syncSettingsSocket(): void {
  const capable = getCachedServerInfo()?.factory_project_settings_changes === true;
  if (settingsWatchers > 0 && capable && factorySettingsSocket.routesToProject()) {
    factorySettingsSocket.start();
  } else if (settingsWatchers === 0) {
    factorySettingsSocket.stop();
  }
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
    if (subscriptions.size === 0 && boardSubscriptions === 0) {
      factoryUpdatesSocket.stop();
      if (projectTimer !== undefined) applyProject();
    }
  };
}
