// Re-reads the sessions an acknowledged answer changed, on every surface that caches them.
// The server stores the drop before the answer returns, so these reads show it. They target
// only the affected ids and never poll.

import type { Query, QueryClient } from "@tanstack/react-query";
import type { IdentityPage } from "@/lib/factoryApi";
import {
  type ConversationsInfiniteData,
  LIST_ROW_QUERY_ROOTS,
  collectConversationIds,
} from "@/lib/sessionListCache";
import { sessionUpdatesSocket } from "@/lib/sessionUpdatesSocket";

const PINNED_CONVERSATIONS_ROOT = "pinned-conversations";

function listIdsOf(query: Query): string[] {
  if (query.queryKey[0] === PINNED_CONVERSATIONS_ROOT) {
    const pins = query.state.data as { conversations: { id: string }[] } | undefined;
    return (pins?.conversations ?? []).map((row) => row.id);
  }
  return collectConversationIds([query.state.data as ConversationsInfiniteData | undefined]);
}

function isListQuery(query: Query): boolean {
  const root = query.queryKey[0];
  return (
    (LIST_ROW_QUERY_ROOTS as readonly unknown[]).includes(root) ||
    root === PINNED_CONVERSATIONS_ROOT
  );
}

function isRosterQuery(query: Query): boolean {
  return query.queryKey[0] === "factory" && query.queryKey[2] === "identities";
}

function rosterHoldsAny(data: unknown, affected: ReadonlySet<string>): boolean {
  const page = data as IdentityPage | undefined;
  return (page?.data ?? []).some(
    (identity) => identity.active_session_id !== null && affected.has(identity.active_session_id),
  );
}

/**
 * Re-read `sessionIds` (the session that was answered and its ancestors) in the
 * backfill rows, the cached lists and Factory rosters that hold them, and over
 * the updates socket. Call only after the server has acknowledged the answer.
 *
 * @param queryClient - The app QueryClient.
 * @param sessionIds - Affected session ids, e.g. `["conv_child", "conv_parent"]`.
 */
export function refreshAnsweredSessions(
  queryClient: QueryClient,
  sessionIds: readonly string[],
): Promise<unknown> {
  const affected = new Set(sessionIds);
  if (affected.size === 0) return Promise.resolve();
  // Refetch rather than invalidate: the Team tab's rail dot reads these rows while its panel is closed.
  const backfill = queryClient.refetchQueries({
    predicate: (query) =>
      query.queryKey[0] === "conversation-backfill" && affected.has(String(query.queryKey[1])),
  });
  void queryClient.invalidateQueries({
    predicate: (query) =>
      isListQuery(query) &&
      query.meta?.snapshot !== true &&
      listIdsOf(query).some((id) => affected.has(id)),
  });
  void queryClient.invalidateQueries({
    predicate: (query) => isRosterQuery(query) && rosterHoldsAny(query.state.data, affected),
  });
  sessionUpdatesSocket.refreshWatched();
  return backfill;
}
