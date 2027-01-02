/**
 * Side chats anchored to a response of their parent session.
 *
 * `GET /v1/sessions/{id}/side_chats` lists a parent's side chats for its owner and
 * records, on each, the parent response it was forked from. The Workspace rail
 * restores its tabs from that list; the parent's transcript groups the same list by
 * response to show an "N side chats" link under each one. Both read the one cached
 * query ({@link sideChatsQueryKey}), so the link appears when a side chat is created
 * and after a reload without a request of its own.
 */

import { authenticatedFetch } from "@/lib/identity";

/** A side chat as `GET /v1/sessions/{id}/side_chats` lists it. */
export interface SideChatRow {
  id: string;
  title?: string | null;
  created_at?: number;
  /** The parent response it was forked from; absent on side chats from older servers. */
  source_response_id?: string | null;
}

/** A side chat as the link under a response shows it. */
export interface SideChatLink {
  id: string;
  /** What the link menu calls it, e.g. "Side chat, 2:41:07 PM". */
  label: string;
}

/** The query that holds a parent's side chats. */
export function sideChatsQueryKey(parentId: string) {
  return ["conversation", parentId, "side_chats"] as const;
}

/**
 * Fetch a parent's side chats. An old server without the route, or a parent the
 * server no longer has, lists none.
 */
export async function fetchSideChats(
  parentId: string,
  signal?: AbortSignal,
): Promise<SideChatRow[]> {
  const response = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(parentId)}/side_chats?limit=20`,
    { signal },
  );
  if (response.status === 404) return [];
  if (!response.ok) throw new Error("Could not load side chats");
  return (await response.json()).data;
}

/** The default title a side chat is created with, which tells the user nothing apart. */
const DEFAULT_SIDE_CHAT_TITLE = "Side chat";

/**
 * A side chat's name in the link menu: its own title once it has one, otherwise
 * "Side chat" with the time it was started. The rail numbers its tabs by open order,
 * which differs between devices, so a number here could name another tab.
 */
function sideChatLabel(row: SideChatRow): string {
  const title = row.title?.trim();
  if (title && title !== DEFAULT_SIDE_CHAT_TITLE) return title;
  if (row.created_at === undefined) return DEFAULT_SIDE_CHAT_TITLE;
  const started = new Date(row.created_at * 1000).toLocaleTimeString([], {
    hour: "numeric",
    minute: "2-digit",
    second: "2-digit",
  });
  return `${DEFAULT_SIDE_CHAT_TITLE}, ${started}`;
}

/**
 * Group side chats under the parent response each was forked from, oldest first.
 * Side chats without an anchor (older servers, or a parent with no response yet) are
 * left out, so they get no link.
 */
export function groupSideChatsByResponse(
  rows: readonly SideChatRow[],
): Map<string, SideChatLink[]> {
  const grouped = new Map<string, SideChatLink[]>();
  const oldestFirst = [...rows].sort(
    (a, b) => (a.created_at ?? 0) - (b.created_at ?? 0) || a.id.localeCompare(b.id),
  );
  for (const row of oldestFirst) {
    const responseId = row.source_response_id;
    if (!responseId) continue;
    grouped.set(responseId, [
      ...(grouped.get(responseId) ?? []),
      { id: row.id, label: sideChatLabel(row) },
    ]);
  }
  return grouped;
}
