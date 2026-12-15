// One descendants read that refreshes every child list the Subagents rail shows, so the rail's
// staleness floor costs one request per page of the tree instead of one per row.

import { useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";

import {
  childSessionsQueryKey,
  type ChildSessionInfo,
  MAX_TREE_DEPTH,
} from "@/hooks/useChildSessions";
import { fetchSessionDescendants, type SessionDescendant } from "@/hooks/useSessionDescendants";
import { isTempConvId } from "@/lib/tempConversationId";

/**
 * Whether the rail's per-session child lists come from the tree read.
 *
 * - `pending`: the first tree read has not answered, so rows wait instead of each fetching.
 * - `seeded`: the last tree read filled every list the rail shows; rows don't poll.
 * - `unseeded`: the tree read failed or was truncated; rows read and poll their own lists.
 */
export type SubagentTreeSeedState = "pending" | "seeded" | "unseeded";

/** Query key of the rail's tree read; not a `child_sessions` key, so pushes don't target it. */
export function subagentTreeSeedQueryKey(rootId: string): readonly unknown[] {
  return ["conversation", rootId, "subagent_tree_seed"];
}

/**
 * Writes each listed session's direct children into its `child_sessions` cache entry. Every
 * session above the rail's depth cap gets a list, an empty one when it has no children, so its
 * row reads the cache instead of asking the server.
 *
 * @param queryClient - The app QueryClient holding child-session caches.
 * @param rootId - The session the tree was read under, e.g. `"conv_root"`.
 * @param rows - The tree's rows, breadth-first, each parent's children in listing order.
 */
export function seedChildSessionLists(
  queryClient: QueryClient,
  rootId: string,
  rows: readonly SessionDescendant[],
): void {
  const lists = new Map<string, ChildSessionInfo[]>([[rootId, []]]);
  for (const row of rows) {
    if (row.depth < MAX_TREE_DEPTH) lists.set(row.info.id, []);
  }
  for (const row of rows) lists.get(row.parentId)?.push(row.info);
  for (const [id, children] of lists) {
    queryClient.setQueryData(childSessionsQueryKey(id), children);
  }
}

/**
 * Keeps the Subagents rail's whole tree fresh with one `descendants` read every `pollMs`.
 *
 * Lists are written inside the query function, before the rows re-render, so a row that switches
 * to the cache never fetches its own. A truncated tree (more sub-agents than one read lists)
 * stops this poll and leaves each row to poll its own list, as before.
 *
 * @param rootId - The rail's root session, e.g. `"conv_root"`.
 * @param pollMs - The staleness floor in milliseconds.
 * @returns Where the rail's child lists come from.
 */
export function useSubagentTreeSeed(rootId: string, pollMs: number | null): SubagentTreeSeedState {
  const queryClient = useQueryClient();
  const enabled = !isTempConvId(rootId);
  const tree = useQuery({
    queryKey: subagentTreeSeedQueryKey(rootId),
    queryFn: async ({ signal }) => {
      const result = await fetchSessionDescendants(rootId, signal);
      if (!result.truncated) seedChildSessionLists(queryClient, rootId, result.rows);
      return result;
    },
    enabled,
    staleTime: 30_000,
    refetchInterval: (query) => (query.state.data?.truncated ? false : (pollMs ?? false)),
  });
  if (!enabled || tree.isError || tree.data?.truncated) return "unseeded";
  return tree.data === undefined ? "pending" : "seeded";
}
