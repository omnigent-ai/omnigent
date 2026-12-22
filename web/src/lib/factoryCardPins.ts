// The Factory cards (`factoryFences.ts`) a chat's newest reply can pin above the composer, and
// the team card each chat's viewer unpinned in this browser.
import type { AnyBlock, TextDone } from "@/lib/blocks";
import { type FactoryFence, parseFactoryFence, type TeamFence } from "@/lib/factoryFences";

/** A Factory block in the reply's text item *itemId*. */
export interface ReplyCardFence {
  itemId: string;
  fence: FactoryFence;
}

// An opening or closing fence: up to three spaces of indent, then three or more of one marker.
const FENCE_LINE = /^ {0,3}(`{3,}|~{3,})(.*)$/;

const parsedTexts = new WeakMap<TextDone, FactoryFence[]>();

/** The text's closed Factory blocks in order; any other block is skipped. */
function textFences(block: TextDone): FactoryFence[] {
  const cached = parsedTexts.get(block);
  if (cached) return cached;
  const fences: FactoryFence[] = [];
  let open: { marker: string; language: string; lines: string[] } | null = null;
  for (const line of block.fullText.split("\n")) {
    const [, marker, rest = ""] = FENCE_LINE.exec(line.replace(/\r$/, "")) ?? [];
    if (open === null) {
      // A backtick fence's info string has no backticks; "```js```" is inline code.
      if (marker === undefined || (marker[0] === "`" && rest.includes("`"))) continue;
      const language = rest.trim().split(/\s/, 1)[0]?.toLowerCase() ?? "";
      open = { marker, language, lines: [] };
    } else if (
      marker !== undefined &&
      marker[0] === open.marker[0] &&
      marker.length >= open.marker.length &&
      rest.trim() === ""
    ) {
      const fence = parseFactoryFence(open.language, open.lines.join("\n"));
      if (fence !== null) fences.push(fence);
      open = null;
    } else {
      open.lines.push(line);
    }
  }
  parsedTexts.set(block, fences);
  return fences;
}

/**
 * The Factory blocks in the reply after the chat's last user message, in order, each with the
 * text item it renders in. Text without an item id has no card to stand in for, so it's left out.
 */
export function newestReplyCardFences(blocks: readonly AnyBlock[]): ReplyCardFence[] {
  const start = blocks.findLastIndex((block) => block.type === "user_message") + 1;
  return blocks.slice(start).flatMap((block) => {
    if (block.type !== "text_done" || block.ctx.itemId === null) return [];
    const { itemId } = block.ctx;
    return textFences(block).map((fence) => ({ itemId, fence }));
  });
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
