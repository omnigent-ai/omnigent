// Whether a design tool (Draw or Annotate) is open on a session's Chrome browser. While one is,
// this viewer sends Chrome no input or navigation, tab switches included: the tool works on the
// page it opened on. The stream itself still runs (frames, resizes, Annotate's questions about
// the page and its wheel turns), and agents can still act on the browser.
import { useCallback, useSyncExternalStore } from "react";
import {
  tabTools,
  useDesignTools,
} from "@/components/BrowserPane/designTools/core/designToolsStore";
import { browserViewId } from "@/lib/browserTabs";
import type { ChromeBrowserClientMessage } from "./chromeBrowserProtocol";

/** The design tools' tab for a session's Chrome browser: its requests go to that session. */
export function chromeBrowserDesignTabId(conversationId: string): string {
  return browserViewId(conversationId, "chrome-browser");
}

/** Whether a design tool is open on the session's Chrome browser, kept up to date. */
export function useChromeBrowserDrawing(conversationId: string | null): boolean {
  const subscribe = useCallback(
    (listener: () => void) => (conversationId ? useDesignTools.subscribe(listener) : () => {}),
    [conversationId],
  );
  const snapshot = useCallback(
    () => conversationId !== null && isChromeBrowserDrawing(conversationId),
    [conversationId],
  );
  return useSyncExternalStore(subscribe, snapshot, () => false);
}

/** Whether a design tool is open on the session's Chrome browser now, for code outside a render. */
export function isChromeBrowserDrawing(conversationId: string): boolean {
  return tabTools(chromeBrowserDesignTabId(conversationId)).tool !== null;
}

/**
 * Whether `message` acts on the page (input, navigation, tabs), which this viewer doesn't send
 * while a tool is open. Only the stream's own upkeep and the tools' questions about the page
 * don't; anything new acts on it by default.
 */
export function actsOnPage(message: ChromeBrowserClientMessage): boolean {
  return message.type !== "frame_ack" && message.type !== "resize" && message.type !== "design";
}
