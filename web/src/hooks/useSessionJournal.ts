// A session's journal for the Tasks tab: one page of the newest entries,
// older pages only on request, kept live by `session.journal.appended` and
// caught up when the stream reopens. Every read is one bounded page; when
// older pages exist, the newest plan and statuses are read too, so every step
// of the plan shows where it stands.

import { startVisibleInterval } from "@/lib/visibleInterval";
import {
  useInfiniteQuery,
  useQuery,
  useQueryClient,
  replaceEqualDeep,
  type InfiniteData,
  type Query,
  type QueryClient,
  type RefetchOptions,
} from "@tanstack/react-query";
import { useEffect, useMemo, useSyncExternalStore } from "react";
import {
  fetchJournalEntryPosition,
  fetchJournalPage,
  currentPlan,
  mergeJournalEntries,
  planSteps,
  sessionJournalKey,
  type JournalEntry,
  type JournalPage,
} from "@/lib/sessionJournal";
import { isSessionStreamOpen, subscribeSessionStreams } from "@/lib/sessionStreamSignals";
import { isTempConvId } from "@/lib/tempConversationId";

const PAGE_SIZE = "100";
/** How often the tab catches up while its stream is down or synchronization failed. */
export const JOURNAL_FALLBACK_REFETCH_MS = 30_000;
// A catch-up reads at most this many pages; past that the tab refetches instead.
const CATCH_UP_MAX_PAGES = 5;

type JournalData = InfiniteData<JournalPage, string | null>;
// A response can predate live events received during its fetch. Keep those
// events until the response is installed; query GC releases abandoned buffers.
const liveEntriesDuringFetch = new WeakMap<Query, Map<string, JournalEntry>>();

type JournalReader = (options?: RefetchOptions) => void;
interface JournalPoll {
  readers: Set<JournalReader>;
  stop: () => void;
}
const fallbackPolls = new WeakMap<QueryClient, Map<string, JournalPoll>>();

// The transcript and Tasks tab share a cache, but their refetch callbacks follow
// their own observers. Tick just one reader that's still on this session.
function subscribeJournalPoll(client: QueryClient, conversationId: string, read: JournalReader) {
  let polls = fallbackPolls.get(client);
  if (!polls) {
    polls = new Map();
    fallbackPolls.set(client, polls);
  }
  let poll = polls.get(conversationId);
  if (!poll) {
    const readers = new Set<JournalReader>();
    const current = () => readers.values().next().value;
    // A regular tick can replace a stalled refetch. Resuming joins a catch-up in flight.
    const stop = startVisibleInterval(
      () => current()?.(),
      JOURNAL_FALLBACK_REFETCH_MS,
      () => current()?.({ cancelRefetch: false }),
    );
    poll = { readers, stop };
    polls.set(conversationId, poll);
  }
  poll.readers.add(read);
  return () => {
    poll.readers.delete(read);
    if (poll.readers.size > 0) return;
    poll.stop();
    polls.delete(conversationId);
  };
}

function newestEntry(data: JournalData | undefined): JournalEntry | undefined {
  let newest: JournalEntry | undefined;
  for (const page of data?.pages ?? []) {
    for (const entry of page.data) {
      if (!newest || entry.position > newest.position) newest = entry;
    }
  }
  return newest;
}

/**
 * Whether entries in position order hold every entry from the journal's start
 * through a position. Positions run 0, 1, 2, … without gaps.
 */
function holdsJournalThrough(entries: readonly JournalEntry[], position: number): boolean {
  if (entries.length <= position) return false;
  for (let index = 0; index <= position; index += 1) {
    if (entries[index].position !== index) return false;
  }
  return true;
}

function withEntries(data: JournalData, entries: JournalEntry[]): JournalData {
  const known = new Set(data.pages.flatMap((page) => page.data.map((entry) => entry.id)));
  const fresh = entries.filter((entry) => !known.has(entry.id));
  if (fresh.length === 0) return data;
  const [first, ...rest] = data.pages;
  // Pages are newest first, so new entries go to the front of the first page.
  const data0 = mergeJournalEntries(first.data, fresh).reverse();
  return { ...data, pages: [{ ...first, data: data0 }, ...rest] };
}

/** Start over from the newest page, dropping older pages the user had loaded. */
function reloadNewestPage(queryClient: QueryClient, conversationId: string): Promise<void> {
  return queryClient.resetQueries({ queryKey: sessionJournalKey(conversationId) });
}

/** Add a live entry to the session's cached journal, once. */
export function applyJournalEntry(
  queryClient: QueryClient,
  conversationId: string,
  entry: JournalEntry,
): void {
  const key = sessionJournalKey(conversationId);
  const query = queryClient.getQueryCache().find({ queryKey: key, exact: true });
  if (query?.state.fetchStatus === "fetching") {
    const pending = liveEntriesDuringFetch.get(query) ?? new Map<string, JournalEntry>();
    pending.set(entry.id, entry);
    liveEntriesDuringFetch.set(query, pending);
  }
  const data = queryClient.getQueryData<JournalData>(key);
  if (!data || data.pages.length === 0) return;
  queryClient.setQueryData<JournalData>(key, withEntries(data, [entry]));
}

/** Fetch what the cached journal missed, e.g. while the stream was down. */
export async function catchUpSessionJournal(
  queryClient: QueryClient,
  conversationId: string,
): Promise<void> {
  const key = sessionJournalKey(conversationId);
  const after = newestEntry(queryClient.getQueryData<JournalData>(key));
  if (!after) {
    await reloadNewestPage(queryClient, conversationId);
    return;
  }
  const entries: JournalEntry[] = [];
  let cursor = after.id;
  /* oxlint-disable no-await-in-loop -- each page needs the previous page's last entry */
  for (let page = 0; page < CATCH_UP_MAX_PAGES; page += 1) {
    const next = await fetchJournalPage(conversationId, {
      order: "asc",
      after: cursor,
      limit: PAGE_SIZE,
    });
    entries.push(...next.data);
    if (!next.has_more || !next.last_id) {
      const data = queryClient.getQueryData<JournalData>(key);
      if (data) queryClient.setQueryData<JournalData>(key, withEntries(data, entries));
      return;
    }
    cursor = next.last_id;
  }
  /* oxlint-enable no-await-in-loop */
  // Too far behind to merge: show the newest page again.
  await reloadNewestPage(queryClient, conversationId);
}

export interface SessionJournalView {
  /** Position order, oldest first. */
  entries: JournalEntry[];
  isLoading: boolean;
  error: Error | null;
  hasOlder: boolean;
  loadingOlder: boolean;
  loadOlder: () => void;
  retry: () => void;
}

/**
 * The session's journal, newest page first, with older pages on demand.
 *
 * @param enabled - False on servers without journals, or while the tab is hidden.
 */
export function useSessionJournal(
  rawConversationId: string | undefined,
  enabled: boolean,
): SessionJournalView {
  const queryClient = useQueryClient();
  const conversationId =
    rawConversationId && !isTempConvId(rawConversationId) ? rawConversationId : undefined;
  const active = enabled && conversationId !== undefined;
  const query = useInfiniteQuery({
    queryKey: sessionJournalKey(conversationId),
    queryFn: ({ pageParam }) =>
      fetchJournalPage(conversationId!, {
        order: "desc",
        limit: PAGE_SIZE,
        ...(pageParam ? { after: pageParam } : {}),
      }),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => (last.has_more && last.last_id ? last.last_id : undefined),
    enabled: active,
    // The session stream keeps it current; see the catch-up below.
    staleTime: Number.POSITIVE_INFINITY,
    refetchOnWindowFocus: false,
    structuralSharing: (previous, incoming) => {
      const cached = queryClient.getQueryCache().find({
        queryKey: sessionJournalKey(conversationId),
        exact: true,
      });
      const pending = cached && liveEntriesDuringFetch.get(cached);
      return replaceEqualDeep(
        previous,
        pending ? withEntries(incoming as JournalData, [...pending.values()]) : incoming,
      );
    },
  });
  useEffect(() => {
    const cached = queryClient.getQueryCache().find({
      queryKey: sessionJournalKey(conversationId),
      exact: true,
    });
    if (cached?.state.status === "success" && cached.state.fetchStatus === "idle") {
      liveEntriesDuringFetch.delete(cached);
    }
  }, [queryClient, conversationId, query.isFetching, query.status]);

  const streamOpen = useSyncExternalStore(
    (notify) => subscribeSessionStreams(notify),
    () => (conversationId ? isSessionStreamOpen(conversationId) : false),
    () => false,
  );
  const { error: catchUpError, refetch: catchUp } = useQuery({
    queryKey: [...sessionJournalKey(conversationId), "catch-up"],
    queryFn: async () => {
      await catchUpSessionJournal(queryClient, conversationId!);
      return true;
    },
    enabled: false,
  });
  useEffect(() => {
    if (!active) return;
    const synchronizeCached = () => {
      if (queryClient.getQueryData(sessionJournalKey(conversationId))) {
        void catchUp({ cancelRefetch: false });
      }
    };
    synchronizeCached();
    return subscribeSessionStreams((id) => {
      if (id === conversationId && isSessionStreamOpen(id)) synchronizeCached();
    });
  }, [active, conversationId, queryClient, catchUp]);
  useEffect(() => {
    if (!active || (streamOpen && !catchUpError) || query.status !== "success") return;
    return subscribeJournalPoll(queryClient, conversationId, catchUp);
  }, [active, conversationId, queryClient, streamOpen, catchUpError, catchUp, query.status]);

  // When older pages exist, the current plan and its steps' statuses may be
  // among them, so read those two kinds on their own. Shares the journal's key
  // prefix, so reloading the newest page resets it too.
  const olderExist = query.hasNextPage;
  const visiblePlanId = query.data?.pages
    .flatMap((page) => page.data)
    .find((entry) => entry.kind === "plan")?.id;
  const planAndStatuses = useQuery({
    queryKey: [...sessionJournalKey(conversationId), "plan-and-statuses", visiblePlanId],
    queryFn: async () => {
      const plan = await fetchJournalPage(conversationId!, {
        kind: "plan",
        order: "desc",
        limit: "1",
      });
      // A busy step must not crowd another step's last status out of a global page.
      const statuses = await Promise.all(
        (plan.data[0] ? planSteps(plan.data[0]) : []).map(({ id }) =>
          fetchJournalPage(conversationId!, {
            kind: "status",
            step: id,
            order: "desc",
            limit: "1",
          }),
        ),
      );
      return [plan, ...statuses];
    },
    enabled: active && olderExist,
    staleTime: Number.POSITIVE_INFINITY,
    refetchOnWindowFocus: false,
  });

  const pages = query.data?.pages;
  const extraPages = olderExist ? planAndStatuses.data : undefined;
  const journalEntries = useMemo(
    () =>
      mergeJournalEntries(
        ...(extraPages ?? []).map((page) => page.data),
        ...(pages ?? []).map((page) => page.data),
      ),
    [pages, extraPages],
  );
  const plan = currentPlan(journalEntries);
  const planId = plan?.id;
  // Run boundaries aren't in the live plan event and can predate the newest page.
  // Read the current one per plan unless the whole journal through it is loaded.
  const boundaryLoaded = useMemo(
    () => !olderExist && plan !== null && holdsJournalThrough(journalEntries, plan.position),
    [olderExist, journalEntries, plan],
  );
  const readBoundary = planId !== undefined && !boundaryLoaded;
  const runBoundary = useQuery({
    queryKey: [...sessionJournalKey(conversationId), "run-boundary", planId],
    queryFn: async () => {
      const boundary = await fetchJournalPage(conversationId!, {
        kind: "plan_status",
        order: "desc",
        limit: "1",
      });
      const start = boundary.data[0];
      if (!start?.workflow_id) return boundary.data;
      // The run's original plan carries its saved identity across later replans.
      const origin = await fetchJournalPage(conversationId!, {
        kind: "plan",
        order: "asc",
        after: start.id,
        limit: "1",
      });
      return mergeJournalEntries(boundary.data, origin.data);
    },
    enabled: active && readBoundary,
    staleTime: Number.POSITIVE_INFINITY,
    refetchOnWindowFocus: false,
  });
  const entries = useMemo(
    () => mergeJournalEntries(journalEntries, runBoundary.data ?? []),
    [journalEntries, runBoundary.data],
  );
  const error =
    query.error ??
    (olderExist ? planAndStatuses.error : null) ??
    (readBoundary ? runBoundary.error : null);
  return {
    entries: error ? [] : entries,
    isLoading:
      active &&
      (query.isPending ||
        (olderExist && planAndStatuses.isPending) ||
        (readBoundary && runBoundary.isPending)),
    error: error ?? catchUpError,
    hasOlder: query.hasNextPage,
    loadingOlder: query.isFetchingNextPage,
    loadOlder: () => void query.fetchNextPage(),
    retry: () => {
      if (!active) return;
      if (catchUpError && !error) void catchUp();
      else void reloadNewestPage(queryClient, conversationId);
    },
  };
}

/**
 * Where an entry outside the loaded pages sits in a session's journal.
 *
 * @param conversationId - The session, or undefined to skip the lookup.
 * @param entryId - e.g. the proposal a workflow's description was saved from.
 * @returns The query: the entry's position, or null when the journal doesn't hold it.
 */
export function useJournalEntryPosition(
  conversationId: string | undefined,
  entryId: string | undefined,
) {
  return useQuery({
    queryKey: ["session-journal-position", conversationId, entryId],
    queryFn: ({ signal }) =>
      conversationId && entryId
        ? fetchJournalEntryPosition(conversationId, entryId, signal)
        : Promise.resolve(null),
    enabled: !!conversationId && !!entryId,
    // An entry never moves.
    staleTime: Infinity,
  });
}
