// The open session's sidebar row, for when no loaded list page holds it.

import { type Query, type QueryClient, useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useSyncExternalStore } from "react";
import type { Conversation } from "@/hooks/useConversations";
import { authenticatedFetch } from "@/lib/identity";
import { muteReadMarker, reconcileMuteLabel } from "@/lib/sessionMute";
import { isOwnerLevel } from "@/lib/permissionsApi";
import { sessionRoutingHostId, setSessionHost, setSessionParent } from "@/lib/sessionHost";
import {
  findCachedListRow,
  LIST_ROW_QUERY_ROOTS,
  sessionReadPatches,
} from "@/lib/sessionListCache";

/** Lightweight detail snapshot before its conversion to a cached sidebar row. */
export type SessionRowSnapshot = Omit<Partial<Conversation>, "object"> & {
  id: string;
  created_at: number;
  pending_elicitations?: unknown[];
};

// Only GET outcomes establish readability; optimistic row writes cannot change it.
const sessionReadOutcomes = new WeakMap<object, boolean>();
const sessionReadGenerations = new WeakMap<object, number>();

export function sessionReadSucceeded(queryClient: QueryClient, id: string | null): boolean {
  const query = queryClient
    .getQueryCache()
    .find({ queryKey: ["conversation-backfill", id], exact: true });
  return query !== undefined && sessionReadOutcomes.get(query) === true;
}

/** A refusal survives transient errors. Once detail observation stops, a newer
 * detail can supplement an active list until the list next updates. */
export function liveSessionDetail(
  query: Query,
  listedAt: number | undefined,
): Conversation | null | undefined {
  const readable = sessionReadOutcomes.get(query);
  if (readable === false || query.state.data === null) return null;
  if (!readable) return undefined;
  if (!query.isActive() && (listedAt === undefined || query.state.dataUpdatedAt < listedAt))
    return undefined;
  return query.state.data as Conversation | undefined;
}

/**
 * Fetch a single session as a sidebar-shaped ``Conversation`` object.
 *
 * Returns ``null`` on 404 (session deleted). The single-session response has
 * no ``owner``, so callers classify ownership from ``permission_level``.
 *
 * @param id - Session id, e.g. ``"conv_abc123"``.
 */
export async function fetchConversationById(
  id: string,
  queryClient?: QueryClient,
): Promise<Conversation | null> {
  const query = queryClient
    ?.getQueryCache()
    .find({ queryKey: ["conversation-backfill", id], exact: true });
  const generation = query ? (sessionReadGenerations.get(query) ?? 0) + 1 : 0;
  if (query) sessionReadGenerations.set(query, generation);
  const streamed = query?.meta?.sessionUpdates ? ({} as Partial<Conversation>) : undefined;
  if (query) sessionReadPatches.set(query, streamed);
  const recordOutcome = (readable: boolean) => {
    if (query && sessionReadGenerations.get(query) === generation) {
      sessionReadOutcomes.set(query, readable);
    }
  };
  const params = new URLSearchParams({ include_items: "false", include_usage: "false" });
  const readMarker = muteReadMarker();
  const res = await authenticatedFetch(`/v1/sessions/${encodeURIComponent(id)}?${params}`);
  if ([401, 403, 404].includes(res.status)) recordOutcome(false);
  if (res.status === 404) return null;
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
  const wire = await res.json();
  recordOutcome(true);
  return sessionRowFromWire(wire, queryClient, readMarker, streamed);
}

function sessionRowFromWire(
  wire: SessionRowSnapshot,
  queryClient: QueryClient | undefined,
  readMarker: ReturnType<typeof muteReadMarker>,
  streamed?: Partial<Conversation>,
): Conversation {
  // This row can be the only way the session enters client state, and
  // session-scoped requests key their replica off the host map.
  setSessionHost(wire.id, sessionRoutingHostId(wire.host_id, wire.labels));
  setSessionParent(wire.id, wire.parent_session_id, wire.labels);
  return reconcileMuteLabel<Conversation>(
    {
      id: wire.id,
      object: "conversation",
      title: wire.title ?? null,
      created_at: wire.created_at,
      updated_at: wire.updated_at ?? wire.created_at,
      labels: wire.labels ?? {},
      permission_level: wire.permission_level ?? null,
      family: wire.family,
      owner:
        wire.owner ??
        queryClient?.getQueryData<Conversation | null>(["conversation-backfill", wire.id])?.owner ??
        null,
      runner_id: wire.runner_id ?? null,
      host_id: wire.host_id ?? null,
      workspace: wire.workspace ?? null,
      agent_id: wire.agent_id,
      agent_name: wire.agent_name ?? null,
      harness: wire.harness ?? null,
      // The detail response lists the outstanding prompts instead of counting them.
      pending_elicitations_count: Array.isArray(wire.pending_elicitations)
        ? wire.pending_elicitations.length
        : 0,
      status: wire.status ?? "idle",
      background_work_running: wire.background_work_running ?? undefined,
      blocked_on: wire.blocked_on ?? null,
      runner_online: wire.runner_online ?? undefined,
      host_online: wire.host_online ?? undefined,
      git_branch: wire.git_branch ?? null,
      archived: wire.archived ?? false,
      parent_session_id: wire.parent_session_id ?? null,
      project_id: wire.project_id ?? null,
      ...streamed,
    },
    readMarker,
  );
}

/** Seed an authorized roster snapshot with the same row and readability as a detail GET. */
export function seedSessionRow(
  queryClient: QueryClient,
  wire: SessionRowSnapshot,
  receivedAt: number,
  readMarker: ReturnType<typeof muteReadMarker>,
  startedAt: number,
): void {
  const key = ["conversation-backfill", wire.id];
  const existing = queryClient.getQueryState(key);
  // A stream frame or detail read that landed during the roster request is newer.
  if (existing && (existing.dataUpdatedAt > startedAt || existing.fetchStatus === "fetching"))
    return;
  queryClient.setQueryData(key, sessionRowFromWire(wire, queryClient, readMarker), {
    updatedAt: receivedAt,
  });
  const query = queryClient.getQueryCache().find({ queryKey: key, exact: true });
  if (query) sessionReadOutcomes.set(query, true);
}

/**
 * Whether `row` says who owns it. A fetched row has no ``owner``, so one the viewer
 * doesn't own at owner level can't tell whose it is and mustn't stand in for a listed row.
 */
export function rowKnowsItsOwner(row: Conversation): boolean {
  return (row.owner !== null && row.owner !== undefined) || isOwnerLevel(row.permission_level);
}

/**
 * Keep the list row of a session about to be opened, such as a search result,
 * so the sidebar can list it with its owner once that list is gone.
 *
 * @param queryClient - The app QueryClient.
 * @param row - The session's row from the list it was picked from.
 */
export function rememberOpenSessionRow(queryClient: QueryClient, row: Conversation): void {
  queryClient.setQueryData<Conversation | null>(["conversation-backfill", row.id], row);
}

/**
 * The open session's row, read live from a sidebar list cache (another scope,
 * the Archived view, a project folder), else the row ``rememberOpenSessionRow``
 * kept from palette search results, else fetched. A list row found here is also
 * copied to ``["conversation-backfill", id]`` so a later fetch keeps its owner;
 * rename, pin, move, archive and status changes patch that copy.
 *
 * @param id - Top-level session to reveal, or ``null`` to disable.
 * @returns The row, or ``null`` while loading, when the session is gone, or
 *   when a fetched row has no ``owner`` and the viewer isn't owner-level.
 */
export function useOpenSessionRow(id: string | null): Conversation | null {
  const queryClient = useQueryClient();
  // List rows keep receiving status and attention updates, so a cached one wins.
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
  const listRow = useSyncExternalStore(subscribe, () =>
    id === null ? undefined : findCachedListRow(queryClient, id),
  );
  // Keep the list row, marked stale, so a fetch after that list drops it still knows the owner.
  useEffect(() => {
    if (!listRow) return;
    const key = ["conversation-backfill", listRow.id];
    if (queryClient.getQueryData(key) === listRow) return;
    queryClient.setQueryData<Conversation | null>(key, listRow, { updatedAt: 0 });
  }, [queryClient, listRow]);
  const { data } = useQuery({
    queryKey: ["conversation-backfill", id],
    enabled: id !== null && listRow === undefined,
    staleTime: 30_000,
    // A 404 resolves to null and is not retried; a failed request is.
    retry: 2,
    queryFn: () => fetchConversationById(id as string, queryClient),
  });
  const row = listRow ?? data;
  if (id === null || !row || row.id !== id) return null;
  return rowKnowsItsOwner(row) ? row : null;
}
