import {
  useInfiniteQuery,
  useQueryClient,
  type InfiniteData,
  type QueryClient,
} from "@tanstack/react-query";
import { useCallback, useEffect, useState } from "react";
import { showToast } from "@/components/ui/toast";
import { ApiError } from "@/lib/apiError";
import { withBasePath } from "@/lib/basePath";
import { getOmnigentHostGeneration, getOmnigentServerIdentity } from "@/lib/host";
import {
  OPEN_SUGGESTION_STATUSES,
  PROACTIVE_INBOX_QUERY_ROOT,
  answerSuggestion,
  applySuggestionUpdate,
  listSuggestions,
  locateSuggestion,
  markAllSuggestionsRead,
  reconcileMarkAllRead,
  reconcileSuggestion,
  updateSuggestion,
  type MarkReadBatchResult,
  type Suggestion,
  type SuggestionAnswer,
  type SuggestionDelivery,
  type SuggestionPage,
  type SuggestionStatus,
  type SuggestionUpdate,
  type SuggestionUpdateResult,
} from "@/lib/proactiveInbox";
import { clearDeliveredReplies, deliveredReplyIndex } from "@/lib/inboxReplyDelivery";
import { useRebasePath } from "@/lib/routing";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { useViewerId } from "./useViewerId";

type Pages = InfiniteData<SuggestionPage, string | null>;

/**
 * In-flight update state for one query scope, shared by every instance of the
 * hook on the client (the Inbox page and the sidebar badge), so a poll that
 * lands mid-update reads the same overlay everywhere.
 *
 * The query cache holds only what the server has sent. Pending updates are
 * applied once, at render time, over whatever the cache holds, so a page
 * fetched mid-update and an optimistic view can never both move a total.
 */
interface ScopeState {
  /** The latest update per item whose PATCH has not settled. */
  pending: Map<string, SuggestionUpdate>;
  inFlight: number;
  /**
   * PATCHes go out one at a time, in the order the viewer made them. Each reply
   * carries the viewer's whole unread total, so replies for different items
   * must land in request order too, or an older total overwrites a newer one.
   */
  chain: Promise<unknown>;
  /**
   * Items the viewer resolved here, until their PATCH settles; a read or unread
   * mark queued behind the resolution must not reopen them.
   */
  resolved: Set<string>;
  /**
   * Saved agent-scoped mark-read cursors; dismissal continuation lives in
   * `markAllPasses`. The mark-read walk only ever reads unread rows, so
   * previously marked rows never block progress and a fresh pass from the
   * newest is always correct.
   */
  markAllCursors: Map<string, string>;
  /**
   * The dismiss pass state per scope: the walk's `after` cursor, the `bound`
   * its catch-up walks use, the `nextTop` the current walk scanned (the next
   * catch-up's bound), and its phase.
   */
  markAllPasses: Map<
    string,
    {
      cursor: string | null;
      bound: string | null;
      nextTop: string | null;
      phase: "main" | "catch-up";
    }
  >;
  /**
   * An older replica rejected the dismissal field with a 422, so this page
   * session falls back to mark-read for every later run.
   */
  dismissUnsupported: boolean;
  /**
   * The status the server last agreed to for each pending item, so a list
   * whose loaded pages never reach the item still moves its total the same way.
   */
  confirmed: Map<string, SuggestionStatus>;
  /**
   * Each cached list's data version when a pending item's first change was
   * made. A list still on that version shows the state before the change; one
   * fetched since, or first loaded since, was served while the change was in
   * flight or after it applied, and when the item is absent from it its total
   * already reflects the move. A later page whose loaded pages never reach the
   * item may still predate the server's commit; its total then stays one high
   * until the PATCH settles and writes the server's count. Cards are unaffected.
   */
  started: Map<string, Map<string, number>>;
  /**
   * Each item's in-place reply progress, kept here so it survives the Inbox page
   * unmounting: a send or close still running when the viewer leaves finishes, and
   * a returning viewer sees a delivered reply as delivered. Dropped once the item closes.
   */
  replies: Map<string, SuggestionReplyStatus>;
  /** Instances to re-render when the overlay changes. */
  listeners: Set<() => void>;
}

/** Progress of an in-place reply action; `index` is the action sent. */
export type SuggestionReplyStatus =
  | { state: "sending"; index: number }
  | { state: "failed"; index: number; message: string }
  // The message was delivered but closing the item failed: never send it again.
  | { state: "delivered"; index: number };

const scopes = new WeakMap<QueryClient, Map<string, ScopeState>>();

/**
 * Whether an error is an older replica's 422 rejecting the dismissal field
 * (rolling deploy or rollback). Narrow: the status plus the field's name in
 * the validation message the adapter surfaces.
 */
function isDismissUnsupported(error: unknown): boolean {
  return (
    error instanceof ApiError && error.status === 422 && /(^|\W)dismiss(\W|$)/.test(error.message)
  );
}

/** Most server batches one Mark all as read runs; each reads up to 100 items. */
export const MARK_ALL_READ_BATCHES = 20;

/** How a Mark all as read ended: all closed, stopped at the batch cap, or a request failed. */
export type MarkAllReadOutcome = "done" | "partial" | "failed";

function scopeState(queryClient: QueryClient, scopeKeyText: string): ScopeState {
  let byKey = scopes.get(queryClient);
  if (!byKey) {
    byKey = new Map();
    scopes.set(queryClient, byKey);
  }
  let state = byKey.get(scopeKeyText);
  if (!state) {
    state = {
      pending: new Map(),
      inFlight: 0,
      chain: Promise.resolve(),
      resolved: new Set(),
      dismissUnsupported: false,
      markAllCursors: new Map(),
      markAllPasses: new Map(),
      confirmed: new Map(),
      started: new Map(),
      replies: new Map(),
      listeners: new Set(),
    };
    byKey.set(scopeKeyText, state);
  }
  return state;
}

/** Each cached list's data version, keyed by its query key. */
function dataVersions(queryClient: QueryClient, key: readonly unknown[]): Map<string, number> {
  const versions = new Map<string, number>();
  for (const query of queryClient.getQueryCache().findAll({ queryKey: key })) {
    versions.set(JSON.stringify(query.queryKey), query.state.dataUpdatedAt);
  }
  return versions;
}

/**
 * After a reply rewrites cached lists, keep each other queued item's lists
 * marked as predating its change: requests run one at a time, so the reply's
 * total does not include changes still waiting behind it.
 */
function carryStartedVersions(
  scope: ScopeState,
  before: Map<string, number>,
  after: Map<string, number>,
  exceptId?: string,
): void {
  for (const [other, versions] of scope.started) {
    if (other === exceptId) continue;
    for (const [list, version] of versions) {
      const rewritten = after.get(list);
      if (version === before.get(list) && rewritten !== undefined) versions.set(list, rewritten);
    }
  }
}

/** The item's status in whichever cached list holds it, if any. */
function cachedStatus(
  queryClient: QueryClient,
  key: readonly unknown[],
  id: string,
): SuggestionStatus | undefined {
  for (const [, data] of queryClient.getQueriesData<Pages>({ queryKey: key })) {
    const place = data ? locateSuggestion(data.pages, id) : null;
    if (place) return place.item.status;
  }
  return undefined;
}

/**
 * Agent-posted suggestions for the Inbox, when the server offers agent Inbox items.
 *
 * Updates show at once and stay overlaid on every fetched page until their
 * PATCH settles; the server's reply, with the viewer's unread total after the
 * change, then goes into the cache. When the PATCH fails the overlay simply
 * lifts and the cached state shows again.
 *
 * :param identityReady: Whether the viewer is known yet.
 * :param statuses: Which statuses to list, e.g. only `"unread"` for the Unread tab.
 */
export function useProactiveInbox(
  identityReady: boolean,
  statuses: readonly SuggestionStatus[] = OPEN_SUGGESTION_STATUSES,
) {
  const info = useServerInfo();
  const viewerId = useViewerId();
  const rebasePath = useRebasePath();
  const queryClient = useQueryClient();
  const scopeKey = [
    PROACTIVE_INBOX_QUERY_ROOT,
    getOmnigentServerIdentity() ?? `mount:${getOmnigentHostGeneration()}`,
    withBasePath(rebasePath("/")),
    viewerId,
  ];
  const scopeKeyText = JSON.stringify(scopeKey);
  const enabled = identityReady && info !== "loading" && info.inbox_items_available === true;
  const query = useInfiniteQuery({
    queryKey: [...scopeKey, [...statuses]],
    // Consuming the signal also stops the remaining page walk when an update cancels a poll.
    queryFn: ({ pageParam, signal }) => listSuggestions(pageParam, statuses, signal),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.nextCursor ?? undefined,
    enabled,
    staleTime: 60_000,
    refetchOnWindowFocus: true,
    refetchInterval: 60_000,
    retry: 1,
  });
  useEffect(() => {
    if (!enabled) return;
    // Electron can stay visible when another app is focused. React Query's
    // visibility-based focus manager alone would miss the return to its window.
    const onFocus = () => {
      if (document.visibilityState !== "visible") return;
      void queryClient.invalidateQueries(
        { queryKey: JSON.parse(scopeKeyText) as unknown[] },
        { cancelRefetch: false },
      );
    };
    window.addEventListener("focus", onFocus);
    return () => window.removeEventListener("focus", onFocus);
  }, [enabled, queryClient, scopeKeyText]);

  const state = scopeState(queryClient, scopeKeyText);
  const [, setPendingVersion] = useState(0);
  useEffect(() => {
    const rerender = () => setPendingVersion((v) => v + 1);
    state.listeners.add(rerender);
    return () => {
      state.listeners.delete(rerender);
    };
  }, [state]);

  /**
   * Apply *change* to one suggestion. Resolves to whether the server accepted
   * it, once its PATCH has settled, so a caller can keep its own view of the
   * item until then. A failed PATCH shows a toast unless *onError* takes it,
   * so a bulk caller can report many failures once.
   */
  const update = useCallback(
    (
      id: string,
      change: SuggestionUpdate,
      { onError }: { onError?: () => void } = {},
    ): Promise<boolean> => {
      const scope = scopeState(queryClient, scopeKeyText);
      const notify = () => scope.listeners.forEach((listener) => listener());
      const key = JSON.parse(scopeKeyText) as unknown[];
      if ("status" in change && scope.resolved.has(id)) return Promise.resolve(false);
      if ("resolution" in change) {
        if (change.resolution === "none") scope.resolved.delete(id);
        else scope.resolved.add(id);
      }
      // The first unconfirmed change on an item records what the server last
      // agreed to and each list's data version; later changes build on that.
      if (!scope.started.has(id)) {
        const known = cachedStatus(queryClient, key, id);
        if (known) scope.confirmed.set(id, known);
        scope.started.set(id, dataVersions(queryClient, key));
      }
      scope.pending.set(id, change);
      scope.inFlight += 1;
      notify();
      void queryClient.cancelQueries({ queryKey: key });
      const request: Promise<boolean> = scope.chain
        .then(async () => {
          let saved: SuggestionUpdateResult | null = null;
          try {
            saved = await updateSuggestion(id, change);
          } catch {
            if ("resolution" in change && change.resolution !== "none") {
              scope.resolved.delete(id);
            }
            if (onError) onError();
            else showToast("Couldn’t save your response to this suggestion. Try again.");
          }
          // A fetch that started while the PATCH was in flight may carry the old
          // status; drop it, then write the server's reply before releasing the overlay.
          await queryClient.cancelQueries({ queryKey: key });
          if (saved) {
            const reply = saved;
            const before = dataVersions(queryClient, key);
            queryClient.setQueriesData<Pages>({ queryKey: key }, (data) =>
              data ? { ...data, pages: reconcileSuggestion(data.pages, reply) } : data,
            );
            scope.confirmed.set(id, reply.item.status);
            carryStartedVersions(scope, before, dataVersions(queryClient, key), id);
          }
          if (saved !== null && "resolution" in change && change.resolution !== "none") {
            scope.replies.delete(id);
            clearDeliveredReplies([id]);
          }
          return saved !== null;
        })
        .finally(() => {
          if (scope.pending.get(id) === change) {
            scope.pending.delete(id);
            scope.confirmed.delete(id);
            scope.started.delete(id);
            scope.resolved.delete(id);
          }
          scope.inFlight -= 1;
          notify();
          if (scope.inFlight === 0) void queryClient.invalidateQueries({ queryKey: key });
        });
      scope.chain = request;
      return request;
    },
    [queryClient, scopeKeyText],
  );

  /**
   * Send the viewer's reply to the session that posted *item*. The item stays listed until
   * the server took the reply, so a failure, which this throws, loses nothing.
   */
  const answer = useCallback(
    async (item: Suggestion, reply: SuggestionAnswer): Promise<SuggestionDelivery> => {
      const key = JSON.parse(scopeKeyText) as unknown[];
      const saved = await answerSuggestion(item, reply);
      await queryClient.cancelQueries({ queryKey: key });
      queryClient.setQueriesData<Pages>({ queryKey: key }, (data) =>
        data ? { ...data, pages: reconcileSuggestion(data.pages, saved) } : data,
      );
      void queryClient.invalidateQueries({ queryKey: key });
      return saved.delivery;
    },
    [queryClient, scopeKeyText],
  );

  /**
   * Mark all open suggestions read — or, with *dismiss*, close them with the
   * ``not_now`` resolution — for *agentId*'s items only when set. Serializes
   * bounded batches and retains continuation per scope. Resolves to
   * `"done"`, `"partial"` when it stopped after {@link MARK_ALL_READ_BATCHES}
   * batches, or `"failed"`; the caller reports it.
   */
  const markAllRead = useCallback(
    (agentId: string | null, dismiss: boolean): Promise<MarkAllReadOutcome> => {
      const scope = scopeState(queryClient, scopeKeyText);
      const key = JSON.parse(scopeKeyText) as unknown[];
      scope.inFlight += 1;
      void queryClient.cancelQueries({ queryKey: key });
      const applyBatch = (reply: MarkReadBatchResult, effectiveDismiss: boolean) => {
        const before = dataVersions(queryClient, key);
        queryClient.setQueriesData<Pages>({ queryKey: key }, (data) =>
          data
            ? { ...data, pages: reconcileMarkAllRead(data.pages, reply, effectiveDismiss) }
            : data,
        );
        // A change queued behind this batch builds on the status the server
        // now holds, so lists that never loaded the item move their total right.
        if (effectiveDismiss) clearDeliveredReplies(reply.markedIds);
        for (const id of reply.markedIds) {
          if (scope.confirmed.has(id)) {
            scope.confirmed.set(id, effectiveDismiss ? "dismissed" : "read");
          }
        }
        carryStartedVersions(scope, before, dataVersions(queryClient, key));
      };
      const request: Promise<MarkAllReadOutcome> = scope.chain
        .then(async () => {
          // Resume capped walks; require a fresh pass or an empty catch-up
          // that started in this click before reporting completion.
          const readCursorKey = `read:${agentId ?? "all"}`;
          const dismissCursorKey = `dismiss:${agentId ?? "all"}`;
          let runDismiss = dismiss && !scope.dismissUnsupported;

          // Mark-read: the agent-scoped cursor persists across clicks; the
          // All tab needs none, since marked rows leave its unread-only scan.
          let cursor = agentId !== null ? (scope.markAllCursors.get(readCursorKey) ?? null) : null;
          let bound: string | null = null;
          let nextTop: string | null = null;
          let phase: "main" | "catch-up" = "main";
          // Whether the current walk's batches all run in this click.
          let walkStartedFresh: boolean;
          if (runDismiss) {
            const saved = scope.markAllPasses.get(dismissCursorKey);
            if (saved) {
              ({ cursor, bound, nextTop, phase } = saved);
            }
          }
          walkStartedFresh = cursor === null;

          // Continuation state outlives the run; tell the listeners so the
          // page can keep a resume action visible while it is saved.
          const continuationChanged = () => scope.listeners.forEach((listener) => listener());
          let segmentClosed = 0;
          for (let batch = 0; batch < MARK_ALL_READ_BATCHES; batch += 1) {
            let reply: MarkReadBatchResult;
            try {
              // oxlint-disable-next-line no-await-in-loop -- Each batch starts at the cursor the one before returned.
              reply = await markAllSuggestionsRead(
                agentId,
                cursor,
                runDismiss,
                // The newer-than bound applies to the catch-up walk only,
                // and stays fixed for the whole walk and across clicks.
                runDismiss && phase === "catch-up" ? bound : null,
              );
            } catch (error) {
              if (isDismissUnsupported(error)) {
                // Cache the replica's 422 downgrade and restart in mark-read
                // mode, reading the agent-scoped cursor it may already have
                // saved.
                scope.dismissUnsupported = true;
                scope.markAllPasses.delete(dismissCursorKey);
                continuationChanged();
                runDismiss = false;
                cursor =
                  agentId !== null ? (scope.markAllCursors.get(readCursorKey) ?? null) : null;
                walkStartedFresh = cursor === null;
                continue;
              }
              // The caller reports the failure; the refetch below restores the list.
              return "failed";
            }
            // oxlint-disable-next-line no-await-in-loop -- Drop a fetch that may predate this batch.
            await queryClient.cancelQueries({ queryKey: key });
            applyBatch(reply, runDismiss);
            if (runDismiss) {
              segmentClosed += reply.markedIds.length;
              if (cursor === null && reply.firstCursor) {
                // The walk started at the newest: its top becomes the next
                // catch-up's bound.
                nextTop = reply.firstCursor;
              }
            }
            cursor = reply.nextCursor;
            // Persist per mode and scope.
            if (runDismiss) {
              scope.markAllPasses.set(dismissCursorKey, { cursor, bound, nextTop, phase });
              continuationChanged();
            } else if (agentId !== null && cursor !== null) {
              scope.markAllCursors.set(readCursorKey, cursor);
              continuationChanged();
            }
            if (cursor !== null) continue;

            // The walk reached its end. A resumed walk owes a fresh walk in
            // this click's budget before the run may report done.
            if (!runDismiss) {
              if (walkStartedFresh) {
                // A fresh mark-read pass reached the oldest: every matching
                // unread row is read. The All tab keeps no cursor; the
                // agent-scoped one is cleared so the next click starts fresh.
                scope.markAllCursors.delete(readCursorKey);
                continuationChanged();
                return "done";
              }
              cursor = null;
              walkStartedFresh = true;
              continue;
            }
            if (phase === "main") {
              if (walkStartedFresh) {
                // A fresh main walk reached the oldest. The run covers items
                // that were open when the walk reached them: an item reopened
                // behind the cursor during a multi-click pass is left for the
                // next click, which starts a fresh pass from the newest.
                scope.markAllPasses.delete(dismissCursorKey);
                continuationChanged();
                return "done";
              }
              // A resumed main walk catches the items posted since the pass
              // began up, even if it closed nothing.
              phase = "catch-up";
              bound = nextTop;
              cursor = null;
              walkStartedFresh = true;
              segmentClosed = 0;
              scope.markAllPasses.set(dismissCursorKey, { cursor, bound, nextTop, phase });
              continuationChanged();
              continue;
            }
            if (segmentClosed === 0 && walkStartedFresh) {
              // An empty catch-up started this click completes the pass.
              scope.markAllPasses.delete(dismissCursorKey);
              continuationChanged();
              return "done";
            }
            // The catch-up was resumed, or closed something, so items may
            // have been posted since its top: another catch-up, bounded by
            // its own top.
            bound = nextTop;
            cursor = null;
            walkStartedFresh = true;
            segmentClosed = 0;
            scope.markAllPasses.set(dismissCursorKey, { cursor, bound, nextTop, phase });
            continuationChanged();
          }
          // Budget out mid-walk: the persisted state resumes exactly here on
          // the next click.
          if (runDismiss) {
            scope.markAllPasses.set(dismissCursorKey, { cursor, bound, nextTop, phase });
            continuationChanged();
          } else if (agentId !== null && cursor !== null) {
            scope.markAllCursors.set(readCursorKey, cursor);
            continuationChanged();
          }
          return "partial";
        })
        .finally(() => {
          scope.inFlight -= 1;
          scope.listeners.forEach((listener) => listener());
          if (scope.inFlight === 0) void queryClient.invalidateQueries({ queryKey: key });
        });
      scope.chain = request;
      return request;
    },
    [queryClient, scopeKeyText],
  );

  let pages = query.data?.pages ?? [];
  // Move each pending change onto the cached totals once; see ScopeState.started.
  const ownKeyText = JSON.stringify([...scopeKey, [...statuses]]);
  for (const [id, change] of state.pending) {
    const stale = state.started.get(id)?.get(ownKeyText) === query.dataUpdatedAt;
    pages = applySuggestionUpdate(pages, id, change, stale ? state.confirmed.get(id) : undefined);
  }
  const first = pages[0];
  const listedStatuses = new Set(statuses);
  return {
    enabled,
    // A read mark keeps an item in the cache; only list the statuses asked for.
    items: enabled
      ? pages.flatMap((page) => page.data).filter((item) => listedStatuses.has(item.status))
      : [],
    unreadCount: enabled ? (first?.unreadCount ?? 0) : 0,
    unreadCountCapped: enabled && first?.unreadCountCapped === true,
    isLoading: enabled && query.isLoading,
    isError: enabled && query.isError,
    hasNextPage: enabled && query.hasNextPage,
    isFetchingNextPage: query.isFetchingNextPage,
    fetchNextPage: query.fetchNextPage,
    refetch: query.refetch,
    update,
    answer,
    /** The item's in-place reply progress, kept across the page unmounting. */
    replyStatus: (id: string): SuggestionReplyStatus | undefined => {
      const live = state.replies.get(id);
      if (live?.state === "sending") return live;
      // A delivery recorded by this or another page or tab, which may be newer than memory.
      const delivered = deliveredReplyIndex(id);
      return delivered !== undefined ? { state: "delivered", index: delivered } : live;
    },
    /** Record (or with `null`, clear) the item's reply progress and re-render. */
    setReplyStatus: (id: string, status: SuggestionReplyStatus | null) => {
      if (status === null) state.replies.delete(id);
      else state.replies.set(id, status);
      state.listeners.forEach((listener) => listener());
    },
    /** Whether {@link markAllRead} is available; older servers mark one item at a time. */
    canMarkAllRead: enabled && info.inbox_mark_all_read === true,
    /**
     * Whether {@link markAllRead} can close open items. False once an older
     * server rejected the dismissal field: the page session falls back to
     * mark-read, and the header count and button follow mark-read semantics.
     */
    canDismissAll: enabled && info.inbox_dismiss_all === true && !state.dismissUnsupported,
    /**
     * Whether {@link markAllRead} left a saved continuation for the given
     * scope (an agent id, or null for every agent), in the mode the next
     * click would run. Clicking resumes it.
     */
    hasMarkAllContinuation: (continuationAgentId: string | null): boolean => {
      if (!enabled) return false;
      const continuationScope = continuationAgentId ?? "all";
      const dismissNext = info.inbox_dismiss_all === true && !state.dismissUnsupported;
      return dismissNext
        ? state.markAllPasses.has(`dismiss:${continuationScope}`)
        : state.markAllCursors.has(`read:${continuationScope}`);
    },
    markAllRead,
  };
}
