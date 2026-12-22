// Desktop notifications for Inbox cards a terminal program raised (OSC 9 or
// OSC 777). The cards arrive through the Inbox poll; this shows one notification
// per new unread card, and clicking it opens that terminal.
import { useEffect, useRef } from "react";
import { useProactiveInbox } from "@/hooks/useProactiveInbox";
import { useIdentityReady } from "@/hooks/useViewerId";
import { showNotification } from "@/lib/browserNotifications";
import { type Suggestion, suggestionLinkTarget } from "@/lib/proactiveInbox";
import { useNavigate } from "@/lib/routing";

/** The card's text as the program wrote it: the server escapes it as Markdown. */
export function terminalNotificationText(bodyMd: string): string {
  return bodyMd.replace(/\\([\\`*_{}[\]()#+\-.!<>|~])/g, "$1");
}

/** Whether *item* is an unread card a terminal program raised. */
export function isUnreadTerminalNotification(item: Suggestion): boolean {
  return item.status === "unread" && item.links[0]?.type === "terminal";
}

export function useTerminalNotificationAlerts(): void {
  const { enabled, isLoading, items } = useProactiveInbox(useIdentityReady());
  const navigate = useNavigate();
  // Cards already shown, or already there when the Inbox first loaded.
  const seen = useRef<Set<string> | null>(null);
  useEffect(() => {
    if (!enabled || isLoading) return;
    const cards = items.filter(isUnreadTerminalNotification);
    if (seen.current === null) {
      seen.current = new Set(cards.map((card) => card.id));
      return;
    }
    for (const card of cards) {
      if (seen.current.has(card.id)) continue;
      seen.current.add(card.id);
      const target = suggestionLinkTarget(card.links[0]);
      const path = target?.kind === "session" ? target.path : "/inbox";
      showNotification({
        title: card.title,
        body: terminalNotificationText(card.bodyMd),
        tag: `omnigent:terminal-notification:${card.id}`,
        onClick: () => navigate(path),
        navigatePath: path,
      });
    }
  }, [enabled, isLoading, items, navigate]);
}
