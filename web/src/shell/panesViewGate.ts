// Whether a session's main area shows as panes: the workspace sidebar v2's tabs, on a desktop
// window. Splitting the panes also needs a viewer who owns the session.

import { useLayoutEffect, useSyncExternalStore } from "react";

import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";

import { useChatPaneBodyHost, useSplitBesideChat } from "./chatPaneToolbarHost";
import { useTabsSidebar } from "./useTabsSidebar";

/** Whether the main area shows the panes view: `workspace_sidebar_v2`, outside touch and phone layouts. */
export function usePanesView(): boolean {
  const tabsSidebar = useTabsSidebar();
  const isMobile = useIsMobileViewport();
  return tabsSidebar && !isMobile;
}

// Sessions whose panes view failed to render, so the classic Terminal view shows in its place.
const fellBackSessions = new Set<string>();
const fallbackListeners = new Set<() => void>();

function subscribeFallbacks(listener: () => void): () => void {
  fallbackListeners.add(listener);
  return () => fallbackListeners.delete(listener);
}

function setFellBack(conversationId: string, fellBack: boolean): void {
  if (fellBackSessions.has(conversationId) === fellBack) return;
  if (fellBack) fellBackSessions.add(conversationId);
  else fellBackSessions.delete(conversationId);
  for (const listener of fallbackListeners) listener();
}

/** Mark `conversationId` as showing the classic Terminal view in the panes view's place, while mounted. */
export function useMarkPanesViewFallback(conversationId: string): void {
  useLayoutEffect(() => {
    setFellBack(conversationId, true);
    return () => setFellBack(conversationId, false);
  }, [conversationId]);
}

/**
 * Whether `conversationId`'s main area shows the panes view now: it's eligible and didn't fall
 * back to the classic Terminal view. Without a session, whether the panes view would show.
 */
export function usePanesViewShown(conversationId: string | null | undefined): boolean {
  const eligible = usePanesView();
  const fellBack = useSyncExternalStore(
    subscribeFallbacks,
    () => !!conversationId && fellBackSessions.has(conversationId),
  );
  return eligible && !fellBack;
}

/** Whether a viewer may split and close the panes view's panes: it shows, and they own the session. */
export function usePanesSplitsAllowed(readOnly: boolean): boolean {
  return usePanesView() && !readOnly;
}

export interface ChatInPanes {
  /** The chat shows as the agent's pane of a split, so the panes view stays on screen in Chat. */
  inPanes: boolean;
  /** The chat pane's body to render the chat into, once that pane has mounted. */
  host: HTMLElement | null;
  /** The panes view shows the chat, split or not, so the pane keys read it as the agent's pane. */
  marked: boolean;
}

/** Where a session's web chat renders while it shows: its own column, or its pane of a split. */
export function useChatInPanes(
  conversationId: string | null | undefined,
  chatShown: boolean,
): ChatInPanes {
  const panesView = usePanesView();
  const splitBesideChat = useSplitBesideChat(conversationId);
  const host = useChatPaneBodyHost(conversationId);
  const inPanes = panesView && chatShown && splitBesideChat;
  return { inPanes, host: inPanes ? host : null, marked: panesView && chatShown };
}
