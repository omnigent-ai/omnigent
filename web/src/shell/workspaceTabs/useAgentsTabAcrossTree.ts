// Moving between chats of one agent tree from its Agents tab is one continuous step through
// that tree, so the chat it lands on shows its own Agents tab, whatever tab it had before.

import { useEffect, useRef } from "react";

import { samePlace } from "./planOpen";
import { openWorkspacePage, workspaceTabsSession } from "./workspaceTabsSessions";

interface ShownChat {
  conversationId: string;
  rootSessionId: string | null;
}

/**
 * A move off an Agents tab that waits for the chat it reached to load and show the tree's root,
 * as a link to an unloaded sub-agent reads as its own root until its ancestry arrives.
 */
interface CarriedAgentsTab {
  conversationId: string;
  rootSessionId: string;
  /** Stops watching the chat's tabs. */
  stop: () => void;
}

/**
 * Watches `conversationId`'s tabs from the move on. Any change to what it shows, such as a
 * tab picked, a New tab filled in place, or a step away and back, calls `onChange`.
 */
function watchShownTab(conversationId: string, onChange: () => void): () => void {
  const { store } = workspaceTabsSession(conversationId);
  const arrivedId = store.selectedTabId();
  const arrivedPlace = store.selectedTab()?.place;
  return store.subscribe(() => {
    const place = store.selectedTab()?.place;
    const same =
      store.selectedTabId() === arrivedId &&
      (place === arrivedPlace ||
        (place !== undefined && arrivedPlace !== undefined && samePlace(place, arrivedPlace)));
    if (!same) onChange();
  });
}

/**
 * While `enabled`, a switch from a chat on its Agents tab to a chat of the same tree opens
 * Agents there, once that chat is `ready` and its root is known, unless its tabs change first.
 */
export function useAgentsTabAcrossTree(
  conversationId: string,
  rootSessionId: string | null,
  { enabled, ready }: { enabled: boolean; ready: boolean },
): void {
  const previous = useRef<ShownChat | null>(null);
  const carried = useRef<CarriedAgentsTab | null>(null);
  const drop = () => {
    carried.current?.stop();
    carried.current = null;
  };
  useEffect(() => drop, []);
  useEffect(() => {
    const left = previous.current;
    previous.current = { conversationId, rootSessionId };
    if (!enabled) {
      drop();
      return;
    }
    if (left !== null && left.conversationId !== conversationId) {
      drop();
      const leftOn = workspaceTabsSession(left.conversationId).store.selectedTab();
      if (left.rootSessionId !== null && leftOn?.place.kind === "agents") {
        const move: CarriedAgentsTab = {
          conversationId,
          rootSessionId: left.rootSessionId,
          stop: () => {},
        };
        // Once the chat shows something else, the move is over for good.
        move.stop = watchShownTab(conversationId, () => {
          if (carried.current === move) drop();
        });
        carried.current = move;
      }
    }
    const move = carried.current;
    if (move?.conversationId !== conversationId || !ready) return;
    if (rootSessionId !== move.rootSessionId) return;
    drop();
    void openWorkspacePage(conversationId, "subagents");
  }, [conversationId, rootSessionId, enabled, ready]);
}
