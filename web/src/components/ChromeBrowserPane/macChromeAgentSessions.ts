/**
 * Sessions whose agent's browser actions run in this desktop's Mac Chrome, as
 * this window saw them. The Chrome browser tab shows the Chrome the agent uses:
 * a host may own a Chrome its agent doesn't drive (host-Chrome agent routing
 * off), and then the Mac's Chrome is the one to watch.
 */

import { onMacChromeAction } from "@/lib/macChrome";

const sessions = new Set<string>();
const listeners = new Map<string, Set<() => void>>();

// Subscribed at load: the action that reveals the tab arrives before its pane mounts.
onMacChromeAction((sessionId) => {
  const first = !sessions.has(sessionId);
  sessions.add(sessionId);
  if (!first) return;
  for (const listener of listeners.get(sessionId) ?? []) listener();
});

/** Whether the session's agent has acted in this Mac's Chrome since this page loaded. */
export function agentUsesThisMacChrome(sessionId: string): boolean {
  return sessions.has(sessionId);
}

/** Hear the session's first agent action in this Mac's Chrome; returns an unsubscribe. */
export function onAgentUsesThisMacChrome(sessionId: string, listener: () => void): () => void {
  const forSession = listeners.get(sessionId) ?? new Set<() => void>();
  forSession.add(listener);
  listeners.set(sessionId, forSession);
  return () => {
    forSession.delete(listener);
    if (forSession.size === 0) listeners.delete(sessionId);
  };
}

/** Forget it, as when the user stops the session's agent using this Mac's Chrome. */
export function forgetAgentUsesThisMacChrome(sessionId: string): void {
  sessions.delete(sessionId);
}
