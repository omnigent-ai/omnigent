/**
 * Hands Huddle stream events from the session stream to the Huddle view.
 *
 * The chat store already holds the open stream for the session on screen, so
 * the view listens here instead of opening a second connection.
 */

import type { SessionHuddleDeltaEvent, SessionHuddleUpdatedEvent } from "./events";

export type HuddleStreamEvent = SessionHuddleUpdatedEvent | SessionHuddleDeltaEvent;

type Listener = (event: HuddleStreamEvent) => void;

const listeners = new Map<string, Set<Listener>>();

export function publishHuddleEvent(event: HuddleStreamEvent): void {
  for (const listener of listeners.get(event.conversationId) ?? []) listener(event);
}

/** Listen to one huddle's events; returns the unsubscribe function. */
export function subscribeHuddleEvents(conversationId: string, listener: Listener): () => void {
  let set = listeners.get(conversationId);
  if (!set) {
    set = new Set();
    listeners.set(conversationId, set);
  }
  set.add(listener);
  return () => {
    set.delete(listener);
    if (set.size === 0) listeners.delete(conversationId);
  };
}
