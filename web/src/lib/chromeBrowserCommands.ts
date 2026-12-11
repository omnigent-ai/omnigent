// What the workspace rail and a session's Chrome browser pane tell each other. The rail queues
// new tabs and records closes in the session's workspace state; the pane sends both over its
// stream once it is live, and reports the session's tabs back.

import type {
  ChromeBrowserTab,
  FailedTabAction,
  TabRequestAnswers,
} from "@/components/ChromeBrowserPane/chromeBrowserProtocol";
import { createSessionQueue } from "./sessionQueue";

/** A new tab the rail asked for: blank, or at `url`. */
export interface ChromeBrowserNewTab {
  url?: string;
  /** Names the request to the host, which opens one tab for it however often it is sent. */
  requestId: string;
  /**
   * The user's own request, not one sent again after a reconnect: only then does a blank tab's
   * address bar take the first keystrokes.
   */
  userAsked?: true;
}

const newTabs = createSessionQueue<ChromeBrowserNewTab>();
// Closes also persist in the session's workspace state, for a later connection; this queue
// hands them to a live pane even when storage refuses the write.
const closes = createSessionQueue<string>();

/** Drop every session's queued new tabs and closes, as a page reload does. */
export function resetChromeBrowserCommandsForTests(): void {
  newTabs.clear();
  closes.clear();
}

/** Ask the session's pane for a new tab; it opens once the pane is live. */
export function queueChromeBrowserNewTab(
  conversationId: string,
  url: string | undefined,
  requestId: string,
  options: { userAsked?: boolean } = {},
): void {
  newTabs.push(conversationId, {
    ...(url !== undefined && { url }),
    requestId,
    ...(options.userAsked === true && { userAsked: true as const }),
  });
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
  /**
   * Whether the host opens and closes tabs, answering new ones by request id; an older one
   * leaves the rail one Chrome browser tab.
   */
  tabControls: boolean;
  /** The first report of a connection, when the host may have lost the session's tabs. */
  firstOfConnection: boolean;
  /**
   * The host's name for this generation of the session's tabs, the same on every connection until it
   * loses them, as on a Stop or a Chrome restart; tabs gone under the same name were closed.
   */
  tabsGeneration?: string;
  /** How the session's new-tab requests ended, the only word the rail takes on them. */
  requests: TabRequestAnswers;
  /** A tab action the host couldn't carry out. */
  failed?: FailedTabAction;
}
