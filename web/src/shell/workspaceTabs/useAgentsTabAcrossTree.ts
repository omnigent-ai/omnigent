// Moving between chats of one agent tree from its Agents tab is one continuous step through
// that tree, so the chat it lands on shows its own Agents tab, whatever tab it had before.

import { useEffect, useRef } from "react";

import type { TabId } from "./workspacePlace";
import { openWorkspacePage, workspaceTabsSession } from "./workspaceTabsSessions";

interface ShownChat {
  conversationId: string;
  rootSessionId: string | null;
}

/** A move off an Agents tab to a chat whose root wasn't the tree's yet, as for an unloaded link. */
interface AwaitedRoot {
  conversationId: string;
  rootSessionId: string;
  /** The chat's selected tab at the move; another one by the time the root arrives was picked. */
  selectedTabId: TabId | null;
}

/** While `enabled`, a switch from a chat on its Agents tab to a chat of the same tree opens Agents. */
export function useAgentsTabAcrossTree(
  conversationId: string,
  rootSessionId: string | null,
  enabled: boolean,
): void {
  const previous = useRef<ShownChat | null>(null);
  const awaited = useRef<AwaitedRoot | null>(null);
  useEffect(() => {
    const left = previous.current;
    previous.current = { conversationId, rootSessionId };
    if (!enabled || left === null) return;
    const { store } = workspaceTabsSession(conversationId);
    if (left.conversationId === conversationId) {
      // The chat's root arrived after the move: it's the tree's, and no tab was picked since.
      const waiting = awaited.current;
      if (waiting?.conversationId !== conversationId || rootSessionId !== waiting.rootSessionId) {
        return;
      }
      awaited.current = null;
      if (store.selectedTabId() === waiting.selectedTabId)
        void openWorkspacePage(conversationId, "subagents");
      return;
    }
    awaited.current = null;
    if (left.rootSessionId === null) return;
    const leftOn = workspaceTabsSession(left.conversationId).store.selectedTab();
    if (leftOn?.place.kind !== "agents") return;
    if (rootSessionId === left.rootSessionId) {
      void openWorkspacePage(conversationId, "subagents");
      return;
    }
    // Its root may still be loading; a later one in the same tree opens Agents then.
    awaited.current = {
      conversationId,
      rootSessionId: left.rootSessionId,
      selectedTabId: store.selectedTabId(),
    };
  }, [conversationId, rootSessionId, enabled]);
}
