import { useEffect } from "react";
import { revealChromeBrowser } from "@/lib/chromeBrowserLinks";
import { onMacChromeAction } from "@/lib/macChrome";

/**
 * Show the session's Chrome browser tab when its agent's navigate runs in this Mac's Chrome.
 * Only an action the Mac's Chrome actually runs counts: one the user declined runs in the
 * embedded Browser, which shows itself.
 */
export function useRevealChromeBrowserOnMacChrome(conversationId: string | null | undefined) {
  useEffect(() => {
    if (!conversationId) return;
    return onMacChromeAction((sessionId, action) => {
      if (action === "navigate" && sessionId === conversationId) revealChromeBrowser(sessionId);
    });
  }, [conversationId]);
}
