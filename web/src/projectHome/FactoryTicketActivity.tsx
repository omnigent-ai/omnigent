import {
  Fragment,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
  type RefObject,
} from "react";
import { useQueryClient, type InfiniteData, type QueryClient } from "@tanstack/react-query";
import { BotIcon } from "lucide-react";
import { type AutoLoadBudget, useLoadMoreWhenVisible } from "@/components/InfiniteScrollSentinel";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import {
  factoryKeys,
  markTicketSeen,
  type ProjectIdentity,
  type TicketEvent,
  type TicketLabel,
  type TicketReadState,
} from "@/lib/factoryApi";
import type { LanePage } from "./FactoryTicketBoard";
import { useSearchParams } from "@/lib/routing";
import { nearestScrollParent } from "@/lib/scrollParent";
import { SessionUpdatedLabel } from "@/shell/sessionRowMeta";
import { FactoryAvatar } from "./FactoryAvatar";
import { FoldedTicketMarkdown } from "./FactoryTicketMarkdown";
import { rolesBySession, useFactoryIdentities } from "./FactoryTicketRoles";
import {
  agentNoteFoldKeys,
  eventBody,
  eventSummary,
  eventTag,
  groupAgentNotes,
  labelsBeforeChanges,
} from "./factoryTicketEvents";
import { apiRoleId, personLabel, personName } from "./factoryTicketLabels";
import { useFactoryTicketActivity } from "./useFactoryTicketActivity";
import { FactoryTicketOutputLink } from "./FactoryTicketOutputLink";
import { useKeepPlaceWhenEarlierLoads } from "./useKeepPlaceWhenEarlierLoads";
import { FactoryTicketUnreadDivider, getFirstUnreadPosition } from "./FactoryTicketUnreadDivider";

interface ProgrammaticScroll {
  scroller: HTMLElement | Window;
  top: number;
}

function sameEntries(left: ReadonlyMap<string, string>, right: ReadonlyMap<string, string>) {
  return left.size === right.size && [...left].every(([key, value]) => right.get(key) === value);
}

function scrollTop(scroller: HTMLElement | Window): number {
  return scroller instanceof HTMLElement ? scroller.scrollTop : scroller.scrollY;
}

function cachedTicketReadState(
  client: QueryClient,
  projectId: string,
  ticketId: string,
): TicketReadState | undefined {
  const laneKey = [...factoryKeys.board(projectId), "lane"];
  const lanes = client
    .getQueryCache()
    .findAll({ queryKey: laneKey })
    .sort((left, right) => right.state.dataUpdatedAt - left.state.dataUpdatedAt);
  for (const lane of lanes) {
    const data = lane.state.data as InfiniteData<LanePage> | undefined;
    for (const page of data?.pages ?? []) {
      const readState = page.readState?.find((row) => row.ticket_id === ticketId);
      if (readState !== undefined) return readState;
    }
  }
  return undefined;
}

/** Captures a loaded marker once for this account/project/ticket, before mark-seen runs. */
function useInitialUnreadPosition(projectId: string, ticketId: string, viewerId: string | null) {
  const client = useQueryClient();
  const capture = () => ({
    projectId,
    ticketId,
    viewerId,
    hasKnownViewer: viewerId !== null,
    position: getFirstUnreadPosition(cachedTicketReadState(client, projectId, ticketId)),
  });
  const [captured, setCaptured] = useState<{
    projectId: string;
    ticketId: string;
    viewerId: string | null;
    hasKnownViewer: boolean;
    position: number | null;
  }>(capture);
  let current = captured;
  const scopeChanged = current.projectId !== projectId || current.ticketId !== ticketId;
  const viewerChanged = current.viewerId !== viewerId;
  // The first null-to-known transition resolves the account that supplied the cached row.
  const initialViewerResolution =
    !scopeChanged &&
    viewerChanged &&
    current.viewerId === null &&
    viewerId !== null &&
    !current.hasKnownViewer;
  if (viewerChanged && !initialViewerResolution) {
    current = { ...current, projectId, ticketId, viewerId, hasKnownViewer: true, position: null };
    setCaptured(current);
  } else if (viewerChanged) {
    current = { ...current, viewerId, hasKnownViewer: true };
    setCaptured(current);
  } else if (scopeChanged) {
    current = capture();
    setCaptured(current);
  }
  return current.position;
}

/** Event positions fit the store's signed 32-bit position column. */
export function parseEventPosition(value: string | null): number | null {
  if (value === null || !/^\d+$/.test(value)) return null;
  const position = Number(value);
  return Number.isSafeInteger(position) && position <= 2 ** 31 - 1 ? position : null;
}

/** Who an entry is from: the role whose session wrote it, else the person. */
function entryActor(
  event: TicketEvent,
  roles: ReadonlyMap<string, ProjectIdentity>,
  viewerId: string | null,
): { name: string; avatar: ReactNode; title?: string } {
  if (event.session_id) {
    const role = roles.get(event.session_id);
    if (role) {
      return {
        name: role.name,
        avatar: <FactoryAvatar name={role.name} colorKey={apiRoleId(role.id)} />,
      };
    }
    return {
      name: "An agent",
      avatar: (
        <span className="flex size-5 shrink-0 items-center justify-center">
          <BotIcon aria-hidden className="size-3.5" />
        </span>
      ),
    };
  }
  const userId = event.user_id;
  const name = userId ? personLabel(userId, viewerId) : "you";
  return {
    name: name[0].toUpperCase() + name.slice(1),
    avatar: (
      <FactoryAvatar name={userId ? personName(userId) : "You"} colorKey={userId ?? undefined} />
    ),
    title: userId ?? undefined,
  };
}

/** The timeline stays mounted when the panel expands or its properties move. */
export function FactoryTicketActivity({
  projectId,
  ticketId,
  lastPosition,
  viewerId = null,
  fileSessionId = null,
}: {
  projectId: string;
  ticketId: string;
  lastPosition?: number;
  viewerId?: string | null;
  /** A session the viewer can read, whose file viewer opens paths in comments. */
  fileSessionId?: string | null;
}) {
  const query = useFactoryTicketActivity(projectId, ticketId);
  const identities = useFactoryIdentities(projectId);
  const roles = useMemo(() => rolesBySession(identities.data), [identities.data]);
  const [search] = useSearchParams();
  const target = parseEventPosition(search.get("event"));
  const initialUnreadPosition = useInitialUnreadPosition(projectId, ticketId, viewerId);
  const regionRef = useRef<HTMLElement | null>(null);
  const listRef = useRef<HTMLOListElement | null>(null);
  const lastScrolled = useRef<number | null>(null);
  const entries = query.events;
  const grouped = useMemo(
    () => groupAgentNotes(entries, initialUnreadPosition),
    [entries, initialUnreadPosition],
  );
  const labelsBefore = useMemo(() => labelsBeforeChanges(entries), [entries]);
  // Folds keep their keys as pages and updates extend them, so each stays one element.
  const [foldKeys, setFoldKeys] = useState<ReadonlyMap<string, string>>(new Map());
  const nextFoldKeys = useMemo(() => agentNoteFoldKeys(grouped, foldKeys), [grouped, foldKeys]);
  if (!sameEntries(nextFoldKeys, foldKeys)) setFoldKeys(nextFoldKeys);
  // Open folds by their notes, so a fold that a new page or update extends stays open.
  const [openNotes, setOpenNotes] = useState<ReadonlySet<string>>(new Set());
  const setNotesOpen = useCallback((notes: readonly TicketEvent[], open: boolean) => {
    setOpenNotes((current) => {
      const next = new Set(current);
      for (const note of notes) {
        if (open) next.add(note.id);
        else next.delete(note.id);
      }
      return next;
    });
  }, []);
  // Each link followed opens its note's fold once, when the note has loaded; the reader can
  // still close it after.
  const [followed, setFollowed] = useState({ ticketId, target, opened: false });
  const targetFold =
    target === null
      ? undefined
      : grouped.find(
          (group): group is TicketEvent[] =>
            Array.isArray(group) && group.some((note) => note.position === target),
        );
  if (followed.ticketId !== ticketId || followed.target !== target) {
    setFollowed({ ticketId, target, opened: false });
  } else if (targetFold && !followed.opened) {
    setFollowed({ ticketId, target, opened: true });
    setNotesOpen(targetFold, true);
  }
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
        {grouped.map((group) => {
          const renderEntry = (entry: TicketEvent) => (
            <ActivityEntry
              key={entry.id}
              event={entry}
              labelsBefore={labelsBefore.get(entry.id)}
              roles={roles}
              viewerId={viewerId}
              fileSessionId={fileSessionId}
              current={entry.position === target}
            />
          );
          const firstEvent = Array.isArray(group) ? group[0] : group;
          const groupKey = Array.isArray(group)
            ? (nextFoldKeys.get(firstEvent.id) ?? firstEvent.id)
            : firstEvent.id;
          return (
            <Fragment key={groupKey}>
              <FactoryTicketUnreadDivider
                firstUnreadPosition={initialUnreadPosition}
                eventPosition={firstEvent.position}
              />
              {Array.isArray(group) ? (
                <AgentNotesFold
                  notes={group}
                  open={group.some((note) => openNotes.has(note.id))}
                  onOpenChange={(open) => setNotesOpen(group, open)}
                  renderEntry={renderEntry}
                />
              ) : (
                renderEntry(group)
              )}
            </Fragment>
          );
        })}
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

function ActivityEntry({
  event,
  labelsBefore,
  roles,
  viewerId,
  fileSessionId,
  current,
}: {
  event: TicketEvent;
  labelsBefore: readonly TicketLabel[] | undefined;
  roles: ReadonlyMap<string, ProjectIdentity>;
  viewerId: string | null;
  fileSessionId: string | null;
  current: boolean;
}) {
  const body = eventBody(event);
  const tag = eventTag(event);
  const actor = entryActor(event, roles, viewerId);
  return (
    <li
      data-testid="factory-ticket-event"
      data-ticket-event-position={event.position}
      className="flex scroll-mt-4 flex-col gap-1"
      aria-current={current ? "true" : undefined}
    >
      <span className="flex items-start gap-1.5 text-muted-foreground">
        {actor.avatar}
        <span className="min-w-0 flex-1 wrap-anywhere">
          <span className="text-foreground" title={actor.title}>
            {actor.name}
          </span>{" "}
          {eventSummary(event, labelsBefore)}
          {tag && (
            <>
              {" "}
              <Badge variant="secondary" className="align-middle">
                {tag}
              </Badge>
            </>
          )}{" "}
          · <SessionUpdatedLabel updatedAt={event.created_at} />
        </span>
      </span>
      {event.kind === "output" && <FactoryTicketOutputLink payload={event.payload} />}
      {body !== null && (
        <div className="rounded-md bg-muted/40 p-2">
          <FoldedTicketMarkdown sessionId={fileSessionId}>{body}</FoldedTicketMarkdown>
        </div>
      )}
    </li>
  );
}

/** A run of agent notes behind one control. */
function AgentNotesFold({
  notes,
  open,
  onOpenChange,
  renderEntry,
}: {
  notes: TicketEvent[];
  open: boolean;
  onOpenChange: (open: boolean) => void;
  renderEntry: (event: TicketEvent) => ReactNode;
}) {
  const label = `${notes.length} agent ${notes.length === 1 ? "note" : "notes"}`;
  return (
    <>
      <li className="flex items-center gap-1.5 text-muted-foreground">
        <BotIcon aria-hidden className="size-3.5" />
        <Button
          type="button"
          variant="link"
          size="sm"
          className="h-auto px-0 text-sm text-muted-foreground hover:text-foreground"
          aria-expanded={open}
          onClick={() => onOpenChange(!open)}
        >
          {open ? `Hide ${label}` : label}
        </Button>
      </li>
      {open && notes.map(renderEntry)}
    </>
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
    const laneKey = [...factoryKeys.board(projectId), "lane"];
    markTicketSeen(projectId, ticketId, lastPosition)
      .then(async ({ seen_position }) => {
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
        queryClient.setQueriesData<InfiniteData<LanePage>>(
          { queryKey: laneKey },
          (data) =>
            data && {
              ...data,
              pages: data.pages.map((page) => {
                const readState = page.readState?.find((row) => row.ticket_id === ticketId);
                const ticketPosition = page.tickets.find(
                  (ticket) => ticket.id === ticketId,
                )?.last_position;
                const effectiveSeen = Math.max(readState?.seen_position ?? -1, seen_position);
                const effectiveLast = Math.max(
                  readState?.last_position ?? -1,
                  ticketPosition ?? -1,
                );
                return {
                  ...page,
                  readState: page.readState?.map((row) =>
                    row.ticket_id === ticketId
                      ? {
                          ...row,
                          last_position: effectiveLast,
                          seen_position: effectiveSeen,
                          unread: effectiveLast > effectiveSeen,
                        }
                      : row,
                  ),
                  unread: page.unread.filter(
                    (id) => id !== ticketId || effectiveLast > effectiveSeen,
                  ),
                };
              }),
            },
        );
        for (const { query, meta } of interrupted) {
          if (query.isActive()) {
            void query
              .fetch(undefined, { meta: meta ?? undefined, cancelRefetch: false })
              .catch(() => undefined);
          }
        }
      })
      // A read marker that doesn't stick leaves the dot; the ticket still reads fine.
      .catch(() => undefined);
  }, [projectId, ticketId, lastPosition, queryClient]);
}
