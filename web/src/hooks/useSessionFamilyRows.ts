import { type QueryClient, useQueryClient } from "@tanstack/react-query";
import { useCallback, useRef, useSyncExternalStore } from "react";
import {
  type Conversation,
  PINNED_CONVERSATIONS_KEY,
  type PinnedConversationsResult,
} from "@/hooks/useConversations";
import { sessionFamilyGroups } from "@/lib/sessionFamilies";
import {
  type ConversationsInfiniteData,
  findCachedListRow,
  LIST_ROW_QUERY_ROOTS,
} from "@/lib/sessionListCache";

const NO_FAMILY: readonly Conversation[] = [];

/**
 * The cached sidebar rows of a session's family, head first, then nested sessions newest
 * first. Sidebar lists load families whole, so their caches hold every listed member.
 *
 * @param queryClient - The app QueryClient.
 * @param id - Any member's session id.
 * @returns The family's live members, or all peers when the open member is archived.
 */
export function cachedSessionFamilyRows(
  queryClient: QueryClient,
  id: string,
): readonly Conversation[] {
  const pinned =
    queryClient.getQueryData<PinnedConversationsResult>(PINNED_CONVERSATIONS_KEY)?.conversations ??
    NO_FAMILY;
  const current =
    findCachedListRow(queryClient, id) ??
    pinned.find((row) => row.id === id) ??
    queryClient.getQueryData<Conversation | null>(["conversation-backfill", id]);
  const familyId = current?.family?.id;
  if (!current || !familyId) return NO_FAMILY;
  const members = new Map<string, Conversation>();
  const include = (row: Conversation) => {
    if (row.family?.id !== familyId || members.has(row.id)) return;
    if (current?.archived || !row.archived || row.id === id) members.set(row.id, row);
  };
  include(current);
  for (const root of LIST_ROW_QUERY_ROOTS) {
    const caches = queryClient.getQueriesData<ConversationsInfiniteData>({ queryKey: [root] });
    for (const [, data] of caches) {
      for (const page of data?.pages ?? []) {
        for (const row of page.data) {
          include(row);
        }
      }
    }
  }
  for (const row of pinned) include(row);
  return sessionFamilyGroups([...members.values()]).get(familyId) ?? NO_FAMILY;
}

/** Live {@link cachedSessionFamilyRows} for `id` (`null` disables), stable while member objects are unchanged. */
export function useSessionFamilyRows(id: string | null): readonly Conversation[] {
  const queryClient = useQueryClient();
  const snapshot = useRef<readonly Conversation[]>(NO_FAMILY);
  const subscribe = useCallback(
    (onChange: () => void) =>
      id === null
        ? () => undefined
        : queryClient.getQueryCache().subscribe((event) => {
            const root = event.query.queryKey[0];
            if (
              root === PINNED_CONVERSATIONS_KEY[0] ||
              (root === "conversation-backfill" && event.query.queryKey[1] === id) ||
              LIST_ROW_QUERY_ROOTS.some((listRoot) => listRoot === root)
            )
              onChange();
          }),
    [queryClient, id],
  );
  const getSnapshot = useCallback(() => {
    const rows = id === null ? NO_FAMILY : cachedSessionFamilyRows(queryClient, id);
    if (
      rows.length !== snapshot.current.length ||
      rows.some((row, index) => row !== snapshot.current[index])
    )
      snapshot.current = rows;
    return snapshot.current;
  }, [queryClient, id]);
  return useSyncExternalStore(subscribe, getSnapshot);
}
