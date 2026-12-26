/** Per-session queues: items wait in order for whatever takes them, and listeners hear each add. */
export interface SessionQueue<T> {
  /** Add an item for the session and tell its listeners. */
  push: (conversationId: string, item: T) => void;
  /** The session's waiting items, oldest first, removed from the queue. */
  take: (conversationId: string) => T[];
  /** Tell the session's listeners without adding an item. */
  notify: (conversationId: string) => void;
  /** Hear when an item is added or the session is notified; returns an unsubscribe. */
  subscribe: (conversationId: string, listener: () => void) => () => void;
  /** Drop every session's waiting items, as a page reload does. */
  clear: () => void;
}

export function createSessionQueue<T>(): SessionQueue<T> {
  const queued = new Map<string, T[]>();
  const listeners = new Map<string, Set<() => void>>();
  const notify = (conversationId: string) => {
    for (const listener of listeners.get(conversationId) ?? []) listener();
  };
  return {
    push(conversationId, item) {
      queued.set(conversationId, [...(queued.get(conversationId) ?? []), item]);
      notify(conversationId);
    },
    take(conversationId) {
      const items = queued.get(conversationId) ?? [];
      queued.delete(conversationId);
      return items;
    },
    notify,
    clear() {
      queued.clear();
    },
    subscribe(conversationId, listener) {
      const forSession = listeners.get(conversationId) ?? new Set<() => void>();
      forSession.add(listener);
      listeners.set(conversationId, forSession);
      return () => {
        forSession.delete(listener);
        if (forSession.size === 0) listeners.delete(conversationId);
      };
    },
  };
}
