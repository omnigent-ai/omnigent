// Routes pages the user opens to a session's Chrome browser tab. A workspace that can show the
// tab registers a handler for its session; the tab's pane takes the queued page once it is live.

import { getCachedServerInfo, isFeatureEnabled } from "./capabilities";
import { readDefaultBrowser, type DefaultBrowser } from "./linkOpenPreferences";

type LinkHandler = (url: string) => boolean;

const handlers = new Map<string, Set<LinkHandler>>();
const queued = new Map<string, string>();
const queueListeners = new Map<string, Set<() => void>>();

/** Whether this server offers the Chrome browser tab at all. */
export function chromeBrowserAvailable(): boolean {
  const info = getCachedServerInfo();
  return info !== null && isFeatureEnabled(info, "chrome_browser");
}

/** The default browser in effect: Chrome browser falls back to in-app where it isn't offered. */
export function effectiveDefaultBrowser(
  chromeAvailable = chromeBrowserAvailable(),
): DefaultBrowser {
  const choice = readDefaultBrowser();
  return choice === "chrome" && !chromeAvailable ? "in-app" : choice;
}

/** Let a workspace open `url` in its session's Chrome browser tab; returns an unregister. */
export function registerChromeBrowserLinkHandler(
  conversationId: string,
  handler: LinkHandler,
): () => void {
  const forSession = handlers.get(conversationId) ?? new Set<LinkHandler>();
  forSession.add(handler);
  handlers.set(conversationId, forSession);
  return () => {
    forSession.delete(handler);
    if (forSession.size === 0) handlers.delete(conversationId);
  };
}

/** Open `url` in the session's Chrome browser tab. False when no workspace there can use it. */
export function openLinkInChromeBrowser(conversationId: string | undefined, url: string): boolean {
  if (!conversationId || !chromeBrowserAvailable()) return false;
  for (const handler of handlers.get(conversationId) ?? []) {
    if (handler(url)) return true;
  }
  return false;
}

/** Hand `url` to the session's Chrome browser pane, mounted now or soon. */
export function queueChromeBrowserLink(conversationId: string, url: string): void {
  queued.set(conversationId, url);
  for (const listener of queueListeners.get(conversationId) ?? []) listener();
}

/** The page waiting for the session's pane, removed from the queue. */
export function takeChromeBrowserLink(conversationId: string): string | null {
  const url = queued.get(conversationId) ?? null;
  queued.delete(conversationId);
  return url;
}

/** Hear when a page is queued for the session's pane; returns an unsubscribe. */
export function onChromeBrowserLinkQueued(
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
