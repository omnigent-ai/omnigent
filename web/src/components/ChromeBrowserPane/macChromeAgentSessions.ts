/**
 * Sessions whose agent's browser actions run in this desktop's Mac Chrome, as
 * this window saw them. The Chrome browser tab shows the Chrome the agent uses:
 * a host may own a Chrome its agent doesn't drive (host-Chrome agent routing
 * off), and then the Mac's Chrome is the one to watch.
 */

import { onEmbeddedFallback, onMacChromeAction } from "@/lib/macChrome";

/** Hears whether the session's agent now acts in this Mac's Chrome (true) or not (false). */
type AgentMacListener = (usesThisMac: boolean) => void;

const sessions = new Set<string>();
const listeners = new Map<string, Set<AgentMacListener>>();

function changed(sessionId: string, usesThisMac: boolean): void {
  if (sessions.has(sessionId) === usesThisMac) return;
  if (usesThisMac) sessions.add(sessionId);
  else sessions.delete(sessionId);
  for (const listener of listeners.get(sessionId) ?? []) listener(usesThisMac);
}

// Subscribed at load: the action that reveals the tab arrives before its pane mounts.
onMacChromeAction((sessionId) => changed(sessionId, true));
// An action that ran in the embedded Browser after all (Chrome down, a "Don't Allow") means the
// agent isn't on this Mac's Chrome now.
onEmbeddedFallback((sessionId) => changed(sessionId, false));

/** Whether the session's agent has acted in this Mac's Chrome since this page loaded. */
export function agentUsesThisMacChrome(sessionId: string): boolean {
  return sessions.has(sessionId);
}

/** Hear when the session's agent starts or stops acting in this Mac's Chrome; an unsubscribe. */
export function onAgentUsesThisMacChrome(
  sessionId: string,
  listener: AgentMacListener,
): () => void {
  const forSession = listeners.get(sessionId) ?? new Set<AgentMacListener>();
  forSession.add(listener);
  listeners.set(sessionId, forSession);
  return () => {
    forSession.delete(listener);
    if (forSession.size === 0) listeners.delete(sessionId);
  };
}

/** The user stopped the agent using this Mac's Chrome: a tab that moved here for it moves back. */
export function stopAgentUsesThisMacChrome(sessionId: string): void {
  changed(sessionId, false);
}

/** Forget it without telling the tab, as when another Mac took the session. */
export function forgetAgentUsesThisMacChrome(sessionId: string): void {
  sessions.delete(sessionId);
}
