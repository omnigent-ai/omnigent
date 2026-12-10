/**
 * Tab commands the workspace rail sends a session's Chrome browser: the pane sends them over
 * its stream once it is live, and right away when it already is.
 */

export type ChromeBrowserTabCommand =
  { type: "new_tab"; url?: string } | { type: "close_tab"; id: string };

const queued = new Map<string, ChromeBrowserTabCommand[]>();
const queueListeners = new Map<string, Set<() => void>>();

/** Queue a tab command for the session's pane. */
export function queueChromeBrowserCommand(
  conversationId: string,
  command: ChromeBrowserTabCommand,
): void {
  queued.set(conversationId, [...(queued.get(conversationId) ?? []), command]);
  for (const listener of queueListeners.get(conversationId) ?? []) listener();
}

/** The commands waiting for the session's pane, oldest first, removed from the queue. */
export function takeChromeBrowserCommands(conversationId: string): ChromeBrowserTabCommand[] {
  const commands = queued.get(conversationId) ?? [];
  queued.delete(conversationId);
  return commands;
}

/** Hear when a command is queued for the session's pane; returns an unsubscribe. */
export function onChromeBrowserCommandQueued(
  conversationId: string,
  listener: () => void,
): () => void {
  const forSession = queueListeners.get(conversationId) ?? new Set<() => void>();
  forSession.add(listener);
  queueListeners.set(conversationId, forSession);
  return () => {
    forSession.delete(listener);
    if (forSession.size === 0) queueListeners.delete(conversationId);
  };
}
