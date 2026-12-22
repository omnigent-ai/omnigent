// What keeps a Factory card (`FactoryCardPins.tsx`) in its reply: a newer message the chat shows,
// a key for each team, and the team each chat's viewer unpinned in this browser.
import type { TeamFence } from "@/lib/factoryFences";
import type { Bubble } from "@/lib/renderItems";

/**
 * Whether *bubbles* show a user message the transcript doesn't hold yet (sending, failed or
 * queued) below the newest reply. One placed above the newest committed message doesn't count.
 */
export function showsUncommittedBelowReply(bubbles: readonly Bubble[]): boolean {
  let uncommittedBelow = false;
  for (let index = bubbles.length - 1; index >= 0; index -= 1) {
    const bubble = bubbles[index]!;
    if (bubble.kind === "user") {
      if (bubble.pending !== true) return false;
      uncommittedBelow = true;
    } else if (bubble.kind === "assistant" && uncommittedBelow) return true;
  }
  return false;
}

/** What a team block shows, so the same team stays unpinned once its text commits or reloads. */
export function teamPinKey(fence: TeamFence): string {
  return JSON.stringify([fence.title ?? null, fence.roles.map((role) => [role.id, role.summary])]);
}

const UNPINNED_TEAM_PREFIX = "omnigent:factory-team-unpinned:";
const listeners = new Set<() => void>();
// Unpins this page keeps when storage refuses them, as it can in a host page's frame. They're
// newer than anything storage still holds for that chat.
const memoryUnpinned = new Map<string, string>();

/** The team the viewer unpinned in *conversationId*'s chat, by `teamPinKey`, or `null`. */
export function unpinnedTeam(conversationId: string): string | null {
  const kept = memoryUnpinned.get(conversationId);
  if (kept !== undefined) return kept;
  try {
    return window.localStorage.getItem(UNPINNED_TEAM_PREFIX + conversationId);
  } catch {
    return null;
  }
}

/** Unpin *key*'s team card in *conversationId*'s chat; only the newest one is kept per chat. */
export function unpinTeam(conversationId: string, key: string): void {
  try {
    window.localStorage.setItem(UNPINNED_TEAM_PREFIX + conversationId, key);
    memoryUnpinned.delete(conversationId);
  } catch {
    // Without storage it stays unpinned until the page reloads.
    memoryUnpinned.set(conversationId, key);
  }
  for (const listener of listeners) listener();
}

/** Calls *listener* when a team is unpinned here or in another tab. */
export function subscribeUnpinnedTeams(listener: () => void): () => void {
  listeners.add(listener);
  const onStorage = (event: StorageEvent) => {
    if (event.key === null || event.key.startsWith(UNPINNED_TEAM_PREFIX)) listener();
  };
  window.addEventListener("storage", onStorage);
  return () => {
    listeners.delete(listener);
    window.removeEventListener("storage", onStorage);
  };
}
