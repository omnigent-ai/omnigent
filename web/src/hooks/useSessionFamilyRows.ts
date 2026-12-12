import { type QueryClient, useQueryClient } from "@tanstack/react-query";
import { useCallback, useRef, useSyncExternalStore } from "react";
import type { Conversation } from "@/hooks/useConversations";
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
 * @returns The family's unarchived members (plus `id` itself), or none when it has no family.
 */
export function cachedSessionFamilyRows(
  queryClient: QueryClient,
  id: string,
): readonly Conversation[] {
  const familyId = findCachedListRow(queryClient, id)?.family?.id;
  if (!familyId) return NO_FAMILY;
  const members = new Map<string, Conversation>();
  for (const root of LIST_ROW_QUERY_ROOTS) {
    const caches = queryClient.getQueriesData<ConversationsInfiniteData>({ queryKey: [root] });
    for (const [, data] of caches) {
      for (const page of data?.pages ?? []) {
        for (const row of page.data) {
          if (row.family?.id !== familyId || members.has(row.id)) continue;
          if (row.archived && row.id !== id) continue;
          members.set(row.id, row);
        }
      }
    }
  }
  return sessionFamilyGroups([...members.values()]).get(familyId) ?? NO_FAMILY;
}

/** Live {@link cachedSessionFamilyRows} for `id` (`null` disables), stable until a member or its title changes. */
export function useSessionFamilyRows(id: string | null): readonly Conversation[] {
  const queryClient = useQueryClient();
  const snapshot = useRef<{ key: string; rows: readonly Conversation[] }>({
    key: "",
    rows: NO_FAMILY,
  });
  const subscribe = useCallback(
    (onChange: () => void) =>
      id === null
        ? () => undefined
        : queryClient.getQueryCache().subscribe((event) => {
            const root = event.query.queryKey[0];
            if (LIST_ROW_QUERY_ROOTS.some((listRoot) => listRoot === root)) onChange();
          }),
    [queryClient, id],
  );
  const getSnapshot = useCallback(() => {
    const rows = id === null ? NO_FAMILY : cachedSessionFamilyRows(queryClient, id);
    const key = rows.map((row) => `${row.id}\u0000${row.title ?? ""}`).join("\u0001");
    if (key !== snapshot.current.key) snapshot.current = { key, rows };
    return snapshot.current.rows;
  }, [queryClient, id]);
  return useSyncExternalStore(subscribe, getSnapshot);
}
