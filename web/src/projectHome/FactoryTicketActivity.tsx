import { useCallback, useEffect, useLayoutEffect, useRef, useState, type RefObject } from "react";
import { useQueryClient, type InfiniteData } from "@tanstack/react-query";
import { type AutoLoadBudget, useLoadMoreWhenVisible } from "@/components/InfiniteScrollSentinel";
import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import { factoryKeys, markTicketSeen, type TicketEvent } from "@/lib/factoryApi";
import type { LanePage } from "./FactoryTicketBoard";
import { useSearchParams } from "@/lib/routing";
import { nearestScrollParent } from "@/lib/scrollParent";
import { SessionUpdatedLabel } from "@/shell/sessionRowMeta";
import { useFactoryTicketActivity } from "./useFactoryTicketActivity";
import { useKeepPlaceWhenEarlierLoads } from "./useKeepPlaceWhenEarlierLoads";

const CHANGED_FIELDS: Record<string, string> = {
  title: "title",
  description: "description",
  labels: "labels",
  related_ids: "related tickets",
  stage_id: "stage",
};

interface ProgrammaticScroll {
  scroller: HTMLElement | Window;
  top: number;
}

function scrollTop(scroller: HTMLElement | Window): number {
  return scroller instanceof HTMLElement ? scroller.scrollTop : scroller.scrollY;
}

/** Event positions fit the store's signed 32-bit position column. */
export function parseEventPosition(value: string | null): number | null {
  if (value === null || !/^\d+$/.test(value)) return null;
  const position = Number(value);
  return Number.isSafeInteger(position) && position <= 2 ** 31 - 1 ? position : null;
}

function actorName(event: TicketEvent): string {
  if (event.session_id) return "An agent";
  return event.user_id ?? "You";
}

/** What an activity entry did, in a few words. */
export function eventSummary(event: TicketEvent): string {
  const payload = event.payload;
  switch (event.kind) {
    case "created":
      return "filed the ticket";
    case "comment":
      return payload.audience === "agents" ? "commented for agents" : "commented";
    case "ask":
      return "asked for a person";
    case "updated": {
      const stage = payload.stage as { name?: unknown } | undefined;
      if (typeof stage?.name === "string") return `moved it to ${stage.name}`;
      const changes = payload.changes;
      const fields = Object.keys(typeof changes === "object" && changes !== null ? changes : {});
      return fields.length > 0
        ? `changed the ${fields.map((field) => CHANGED_FIELDS[field] ?? field).join(", ")}`
        : "updated the ticket";
    }
    default:
      return `added ${event.kind}`;
  }
}

/** The timeline stays mounted when the panel expands or its properties move. */
export function FactoryTicketActivity({
  projectId,
  ticketId,
  lastPosition,
}: {
  projectId: string;
  ticketId: string;
  lastPosition?: number;
}) {
  const query = useFactoryTicketActivity(projectId, ticketId);
  const [search] = useSearchParams();
  const target = parseEventPosition(search.get("event"));
  const regionRef = useRef<HTMLElement | null>(null);
  const listRef = useRef<HTMLOListElement | null>(null);
  const lastScrolled = useRef<number | null>(null);
  const entries = query.events;
  const programmaticScroll = useRef<ProgrammaticScroll | null>(null);
  const recordAdjustment = useCallback((scroller: HTMLElement) => {
    programmaticScroll.current = { scroller, top: scroller.scrollTop };
  }, []);
  useMarkSeen(projectId, ticketId, entries.at(-1)?.position);
  const keepPlace = useKeepPlaceWhenEarlierLoads(
    listRef,
    entries[0]?.position,
    regionRef,
    recordAdjustment,
    query.isFetchingNextPage,
  );
  const { fetchNextPage } = query;
  const loadEarlier = useCallback(() => {
    keepPlace();
    return fetchNextPage();
  }, [keepPlace, fetchNextPage]);
  const reached =
    target !== null &&
    entries.length > 0 &&
    (query.loadsOlder
      ? target >= entries[0].position
      : target <= entries[entries.length - 1].position);
  const seeking =
    target !== null &&
    !reached &&
    query.hasNextPage &&
    (lastPosition === undefined || target <= lastPosition);
  useEffect(() => {
    if (seeking && !query.isFetching && !query.isError) void fetchNextPage();
  }, [seeking, query.isFetching, query.isError, fetchNextPage]);
  useEffect(() => {
    if (target === null) {
      lastScrolled.current = null;
      return;
    }
    if (lastScrolled.current === target) return;
    const item = listRef.current?.querySelector(`[data-ticket-event-position="${target}"]`);
    if (!item) return;
    lastScrolled.current = target;
    const scroller = nearestScrollParent(item) ?? window;
    const previousTop = scrollTop(scroller);
    item.scrollIntoView({ block: "center" });
    if (scrollTop(scroller) !== previousTop) {
      programmaticScroll.current = { scroller, top: scrollTop(scroller) };
    }
  }, [target, entries]);
  return (
    <section ref={regionRef} aria-label="Ticket activity" className="flex flex-col gap-3">
      <h3 className="text-sm font-medium text-muted-foreground">Activity</h3>
      {query.isPending && <Spinner aria-label="Loading activity" />}
      {query.isError && !query.isFetchNextPageError && (
        <p role="alert" className="text-sm text-muted-foreground">
          Couldn’t load activity.{" "}
          <Button variant="link" size="sm" onClick={() => void query.refetch()}>
            Retry
          </Button>
        </p>
      )}
      {query.loadsOlder && (
        <ActivityPageLoader
          query={query}
          loadMore={loadEarlier}
          programmaticScroll={programmaticScroll}
        />
      )}
      {target !== null &&
        !seeking &&
        !query.isPending &&
        !query.isError &&
        !entries.some((entry) => entry.position === target) && (
          <p role="status" className="text-sm text-muted-foreground">
            This activity item is unavailable.
          </p>
        )}
      <ol ref={listRef} className="flex flex-col gap-3 text-sm">
        {entries.map((entry) => (
          <li
            key={entry.id}
            data-testid="factory-ticket-event"
            data-ticket-event-position={entry.position}
            className="flex scroll-mt-4 flex-col gap-1"
            aria-current={entry.position === target ? "true" : undefined}
          >
            <span className="text-muted-foreground">
              <span className="text-foreground">{actorName(entry)}</span> {eventSummary(entry)} ·{" "}
              <SessionUpdatedLabel updatedAt={entry.created_at} />
            </span>
            {entry.kind === "comment" && typeof entry.payload.text === "string" && (
              <p className="rounded-md bg-muted/40 p-2 whitespace-pre-wrap">{entry.payload.text}</p>
            )}
            {entry.kind === "ask" && typeof entry.payload.question === "string" && (
              <p className="whitespace-pre-wrap">{entry.payload.question}</p>
            )}
          </li>
        ))}
      </ol>
      {!query.loadsOlder && (
        <ActivityPageLoader
          query={query}
          loadMore={query.fetchNextPage}
          programmaticScroll={programmaticScroll}
        />
      )}
    </section>
  );
}

function ActivityPageLoader({
  query,
  loadMore,
  programmaticScroll,
}: {
  query: ReturnType<typeof useFactoryTicketActivity>;
  /** Loads the next page; for earlier activity, keeping the reader's place. */
  loadMore: () => unknown;
  programmaticScroll: RefObject<ProgrammaticScroll | null>;
}) {
  const which = query.loadsOlder ? "earlier" : "more";
  // The panel's own scroll box clips this edge, so it is the observer's root; the margin then
  // starts the next page before the reader gets there. When the page scrolls, it stays null.
  const scrollBox = useRef<HTMLElement | null>(null);
  const failed = query.isFetchNextPageError;
  // One page loads by itself until the reader scrolls again, so a ticket opened with this edge
  // in view doesn't page through its whole history, and then refresh every page, on its own.
  const budget = useRef<AutoLoadBudget>({ scope: "activity", count: 0 });
  const [scrolls, setScrolls] = useState(0);
  const [controlFocused, setControlFocused] = useState(false);
  const { sentinelRef, load } = useLoadMoreWhenVisible<HTMLDivElement>({
    hasMore: query.hasNextPage,
    isFetching: query.isFetching,
    fetchMore: loadMore,
    scrollRoot: scrollBox,
    budget,
    limit: 1,
    scopeKey: String(scrolls),
    paused: query.isError,
    pauseAfterError: true,
  });
  const { hasNextPage } = query;
  // Runs before the observer's effect, which reads the root.
  useLayoutEffect(() => {
    const sentinel = sentinelRef.current;
    scrollBox.current = sentinel && nearestScrollParent(sentinel);
  }, [sentinelRef, hasNextPage, failed]);
  useEffect(() => {
    if (!sentinelRef.current) return;
    const scroller: HTMLElement | Window = scrollBox.current ?? window;
    const allowAnother = () => {
      const adjusted = programmaticScroll.current;
      programmaticScroll.current = null;
      if (adjusted?.scroller === scroller && adjusted.top === scrollTop(scroller)) return;
      if (budget.current.count === 0) return;
      budget.current.count = 0;
      setScrolls((value) => value + 1);
    };
    scroller.addEventListener("scroll", allowAnother, { passive: true });
    return () => scroller.removeEventListener("scroll", allowAnother);
  }, [sentinelRef, hasNextPage, failed, programmaticScroll]);
  if (!query.hasNextPage && !controlFocused) return null;
  return (
    <div>
      <div ref={sentinelRef} aria-hidden className="h-px" />
      {failed && (
        <p role="alert" className="text-sm text-muted-foreground">
          Couldn't load {which} activity.
        </p>
      )}
      {/* Keep the focused control mounted through loading, failure, and the final page. */}
      <button
        type="button"
        className={`${failed ? "underline underline-offset-2 " : "sr-only "}rounded-sm text-sm text-muted-foreground focus-visible:not-sr-only focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring`}
        aria-disabled={!query.hasNextPage || query.isFetching}
        aria-busy={query.isFetching}
        onFocus={() => setControlFocused(true)}
        onBlur={() => setControlFocused(false)}
        onClick={() => load(false)}
      >
        {!query.hasNextPage ? "All activity loaded" : failed ? "Retry" : `Load ${which} activity`}
      </button>
      {query.isFetchingNextPage && (
        <p role="status" className="flex items-center gap-2 text-xs text-muted-foreground">
          <Spinner aria-hidden className="size-3" />
          Loading {which} activity…
        </p>
      )}
    </div>
  );
}

/** Mark only the rendered boundary read; a partial legacy page keeps the unread dot. */
function useMarkSeen(projectId: string, ticketId: string, lastPosition: number | undefined) {
  const queryClient = useQueryClient();
  useEffect(() => {
    if (lastPosition === undefined) return;
    let cancelled = false;
    const laneKey = [...factoryKeys.board(projectId), "lane"];
    markTicketSeen(projectId, ticketId, lastPosition)
      .then(async ({ seen_position }) => {
        if (cancelled) return;
        // A stale lane response must not restore a marker the server acknowledged.
        const interrupted = queryClient
          .getQueryCache()
          .findAll({ queryKey: laneKey, predicate: (query) => query.state.fetchStatus !== "idle" })
          .map((query) => ({ query, meta: query.state.fetchMeta }));
        const interruptedKeys = new Set(interrupted.map(({ query }) => query.queryHash));
        await queryClient.cancelQueries({
          queryKey: laneKey,
          predicate: (query) => interruptedKeys.has(query.queryHash),
        });
        if (!cancelled) {
          queryClient.setQueriesData<InfiniteData<LanePage>>(
            { queryKey: laneKey },
            (data) =>
              data && {
                ...data,
                pages: data.pages.map((page) => ({
                  ...page,
                  unread: page.unread.filter(
                    (id) =>
                      id !== ticketId ||
                      page.tickets.some(
                        (ticket) => ticket.id === id && ticket.last_position > seen_position,
                      ),
                  ),
                })),
              },
          );
        }
        for (const { query, meta } of interrupted) {
          if (query.isActive()) {
            void query
              .fetch(undefined, { meta: meta ?? undefined, cancelRefetch: false })
              .catch(() => undefined);
          }
        }
        void queryClient.invalidateQueries({
          queryKey: laneKey,
          predicate: (query) =>
            query.state.data === undefined && !interruptedKeys.has(query.queryHash),
        });
      })
      // A read marker that doesn't stick leaves the dot; the ticket still reads fine.
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [projectId, ticketId, lastPosition, queryClient]);
}
