// Moving between chats of one agent tree from its Agents tab is one continuous step through
// that tree, so the chat it lands on shows its own Agents tab, whatever tab it had before.

import { useEffect, useRef } from "react";

import type { TabId } from "./workspacePlace";
import { openWorkspacePage, workspaceTabsSession } from "./workspaceTabsSessions";

interface ShownChat {
  conversationId: string;
  rootSessionId: string | null;
}

/**
 * A move off an Agents tab, waiting until the chat it reached has loaded and shows the tree's
 * root: a link to an unloaded sub-agent reads as its own root until its ancestry arrives.
 */
interface CarriedAgentsTab {
  conversationId: string;
  rootSessionId: string;
  /** The chat's selected tab once it loaded; another one when the move resolves was picked. */
  selectedTabId?: TabId | null;
}

/**
 * While `enabled`, a switch from a chat on its Agents tab to a chat of the same tree opens
 * Agents there, once that chat is `ready` and its root is known.
 */
export function useAgentsTabAcrossTree(
  conversationId: string,
  rootSessionId: string | null,
  { enabled, ready }: { enabled: boolean; ready: boolean },
): void {
  const previous = useRef<ShownChat | null>(null);
  const carried = useRef<CarriedAgentsTab | null>(null);
  useEffect(() => {
    const left = previous.current;
    previous.current = { conversationId, rootSessionId };
    if (!enabled) {
      carried.current = null;
      return;
    }
    if (left !== null && left.conversationId !== conversationId) {
      carried.current = null;
      const leftOn = workspaceTabsSession(left.conversationId).store.selectedTab();
      if (left.rootSessionId !== null && leftOn?.place.kind === "agents") {
        carried.current = { conversationId, rootSessionId: left.rootSessionId };
      }
    }
    const move = carried.current;
    if (move?.conversationId !== conversationId || !ready) return;
    const selected = workspaceTabsSession(conversationId).store.selectedTabId();
    if (move.selectedTabId === undefined) move.selectedTabId = selected;
    if (rootSessionId !== move.rootSessionId) return;
    carried.current = null;
    // A tab picked while the root was still loading stays.
    if (selected === move.selectedTabId) void openWorkspacePage(conversationId, "subagents");
  }, [conversationId, rootSessionId, enabled, ready]);
}
