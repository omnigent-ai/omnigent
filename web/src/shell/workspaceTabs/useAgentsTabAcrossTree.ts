// Moving between chats of one agent tree from its Agents tab is one continuous step through
// that tree, so the chat it lands on shows its own Agents tab, whatever tab it had before.

import { useEffect, useRef } from "react";

import { workspaceTabsSession } from "./workspaceTabsSessions";

interface ShownChat {
  conversationId: string;
  rootSessionId: string | null;
}

/** While `enabled`, a switch from a chat on its Agents tab to a chat of the same tree opens Agents. */
export function useAgentsTabAcrossTree(
  conversationId: string,
  rootSessionId: string | null,
  enabled: boolean,
): void {
  const previous = useRef<ShownChat | null>(null);
  useEffect(() => {
    const left = previous.current;
    previous.current = { conversationId, rootSessionId };
    if (!enabled || left === null || left.conversationId === conversationId) return;
    if (rootSessionId === null || left.rootSessionId !== rootSessionId) return;
    const leftOn = workspaceTabsSession(left.conversationId).store.selectedTab();
    if (leftOn?.place.kind !== "agents") return;
    void workspaceTabsSession(conversationId).store.open(
      { place: { kind: "agents" } },
      { opener: "user" },
    );
  }, [conversationId, rootSessionId, enabled]);
}
