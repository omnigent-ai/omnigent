// What the workspace rail and a session's Chrome browser pane tell each other. The rail queues
// new tabs and records closes in the session's workspace state; the pane sends both over its
// stream once it is live, and reports the session's tabs back.

import type {
  ChromeBrowserTab,
  FailedTabAction,
} from "@/components/ChromeBrowserPane/chromeBrowserProtocol";
import { createSessionQueue } from "./sessionQueue";

/** A new tab the rail asked for: blank, or at `url`. */
export interface ChromeBrowserNewTab {
  url?: string;
}

const newTabs = createSessionQueue<ChromeBrowserNewTab>();
// Closes also persist in the session's workspace state, for a later connection; this queue
// hands them to a live pane even when storage refuses the write.
const closes = createSessionQueue<string>();

/** Ask the session's pane for a new tab; it opens once the pane is live. */
export function queueChromeBrowserNewTab(conversationId: string, url?: string): void {
  newTabs.push(conversationId, url === undefined ? {} : { url });
}

/** The new tabs waiting for the session's pane, oldest first, removed from the queue. */
export function takeChromeBrowserNewTabs(conversationId: string): ChromeBrowserNewTab[] {
  return newTabs.take(conversationId);
}

/** Ask the session's pane to close a tab; a live pane sends it now. */
export function queueChromeBrowserClose(conversationId: string, id: string): void {
  closes.push(conversationId, id);
}

/** The closes waiting for the session's pane, oldest first, removed from the queue. */
export function takeChromeBrowserCloses(conversationId: string): string[] {
  return closes.take(conversationId);
}

/** Hear the rail's requests for the session; returns an unsubscribe. */
export function onChromeBrowserRailRequest(
  conversationId: string,
  listener: () => void,
): () => void {
  const unsubscribeNewTabs = newTabs.subscribe(conversationId, listener);
  const unsubscribeCloses = closes.subscribe(conversationId, listener);
  return () => {
    unsubscribeNewTabs();
    unsubscribeCloses();
  };
}

/** What the pane learned of the session's tabs, for the rail. */
export interface ChromeBrowserTabsReport {
  tabs: ChromeBrowserTab[];
  /** The tab the host shows. */
  shownTabId: string | null;
  /** Whether the host opens and closes tabs; an older one leaves the rail one Chrome browser tab. */
  tabControls: boolean;
  /** The first report of a connection, when the host may have lost the session's tabs. */
  firstOfConnection: boolean;
  /** A tab one of the rail's new tabs opened as, in the order they were asked for. */
  openedTabId?: string;
  /** A tab action the host couldn't carry out. */
  failed?: FailedTabAction;
}
