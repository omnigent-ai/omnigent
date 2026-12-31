import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
  type RefObject,
} from "react";
import { useQueryClient, type InfiniteData } from "@tanstack/react-query";
import { ArrowUpDownIcon, BotIcon } from "lucide-react";
import { type AutoLoadBudget, useLoadMoreWhenVisible } from "@/components/InfiniteScrollSentinel";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Spinner } from "@/components/ui/spinner";
import { useNow } from "@/hooks/useNow";
import {
  factoryKeys,
  markTicketSeen,
  type TicketReadPages,
  type TicketSeenAcknowledgements,
  type ProjectIdentity,
  type TicketEvent,
  type TicketLabel,
} from "@/lib/factoryApi";
import type { LanePage } from "./FactoryTicketBoard";
import { useSearchParams } from "@/lib/routing";
import { relativeTime } from "@/lib/relativeTime";
import { nearestScrollParent, scrollToCenterWithin } from "@/lib/scrollParent";
import { FactoryAvatar } from "./FactoryAvatar";
import { FactoryHarnessIcon, useCachedFactoryHarness } from "./FactoryHarnessLabel";
import { ActivityMediaOpensViewer } from "./FactoryTicketMedia";
import { FoldedTicketMarkdown } from "./FactoryTicketMarkdown";
import {
  useLoadedTicketPullRequests,
  type LoadedTicketPullRequests,
} from "./FactoryTicketPullRequests";
import { rolesBySession, useFactoryIdentities } from "./FactoryTicketRoles";
import {
  askingComments,
  eventBody,
  eventSummary,
  eventTag,
  groupTicketEvents,
  isAgentNote,
  labelsBeforeChanges,
  ticketEventFoldKeys,
} from "./factoryTicketEvents";
import { apiRoleId, personLabel, personName } from "./factoryTicketLabels";
import { useFactoryTicketActivity } from "./useFactoryTicketActivity";
import { FactoryTicketOutputLink } from "./FactoryTicketOutputLink";
import { useKeepPlaceWhenEarlierLoads } from "./useKeepPlaceWhenEarlierLoads";
import { FactoryTicketUnreadDivider } from "./FactoryTicketUnreadDivider";
import {
  TICKET_ACTIVITY_ORDERS,
  ticketActivityOrderPreference,
  type TicketActivityOrder,
} from "./ticketActivityOrder";
import type { RoleMentionForm } from "@/lib/mentionPills";
import { identityRoleMentions, payloadPersonMentions } from "./factoryPersonMentions";

interface ProgrammaticScroll {
  scroller: HTMLElement | Window;
  top: number;
}

const LEGACY_SEEK_PAGE_LIMIT = 30;

function sameEntries<Value>(left: ReadonlyMap<string, Value>, right: ReadonlyMap<string, Value>) {
  return left.size === right.size && [...left].every(([key, value]) => right.get(key) === value);
}

function groupTimelineEvent(group: TicketEvent | TicketEvent[]): TicketEvent {
  if (!Array.isArray(group)) return group;
  return isAgentNote(group[0]) ? group[0] : group[group.length - 1];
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

const neutralAvatar = (
  <span className="flex size-5 shrink-0 items-center justify-center">
    <BotIcon aria-hidden className="size-3.5" />
  </span>
);

/** Entries identify their role, cached session harness, or person. */
function useEntryActor(
  event: TicketEvent,
  roles: ReadonlyMap<string, ProjectIdentity>,
  viewerId: string | null,
): { name: string; avatar: ReactNode; title?: string } {
  const role = event.session_id ? roles.get(event.session_id) : undefined;
  const harness = useCachedFactoryHarness(!event.system && !role ? event.session_id : null);
  if (event.system) return { name: "System", avatar: neutralAvatar };
  if (event.session_id) {
    if (role) {
      return {
        name: role.name,
        avatar: <FactoryAvatar name={role.name} colorKey={apiRoleId(role.id)} />,
      };
    }
    if (harness) {
      return {
        name: harness.label,
        title: harness.label,
        avatar: <FactoryHarnessIcon agent={harness.agent} className="size-5" />,
      };
    }
    return { name: "An agent", avatar: neutralAvatar };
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
  openedAt,
  lastPosition,
  firstUnreadPosition,
  viewerId = null,
  fileSessionId = null,
  scrollRequest = null,
}: {
  projectId: string;
  ticketId: string;
  openedAt?: number;
  lastPosition?: number;
  firstUnreadPosition: number | null;
  viewerId?: string | null;
  /** A session the viewer can read, whose file viewer opens paths in comments. */
  fileSessionId?: string | null;
  /** A new request each time someone asks to be taken to the entry at *position*. */
  scrollRequest?: { position: number; count: number } | null;
}) {
  const [search] = useSearchParams();
  const target = parseEventPosition(search.get("event"));
  const query = useFactoryTicketActivity(projectId, ticketId, target, lastPosition, openedAt);
  const order = ticketActivityOrderPreference.use();
  // A server that pages only from the oldest end can't fill a newest-first timeline from the top.
  const newestFirst = order === "newest" && query.loadsOlder;
  const linkedPullRequests = useLoadedTicketPullRequests(projectId, ticketId);
  const identities = useFactoryIdentities(projectId);
  const roles = useMemo(() => rolesBySession(identities.data), [identities.data]);
  const roleMentions = useMemo(
    () => identityRoleMentions(identities.isError ? undefined : identities.data),
    [identities.data, identities.isError],
  );
  const regionRef = useRef<HTMLElement | null>(null);
  const listRef = useRef<HTMLOListElement | null>(null);
  const lastScrolled = useRef<{ position: number; placement: string | null } | null>(null);
  const handledScrollRequest = useRef(scrollRequest?.count ?? 0);
  const entries = query.events;
  // A question shows once: its comment, worded as the ask it raised.
  const askFor = useMemo(() => askingComments(entries), [entries]);
  const [shownEntries, commentAt] = useMemo(() => {
    const folded = new Set<string>();
    const at = new Map<number, number>();
    for (const entry of entries) {
      const ask = askFor.get(entry.id);
      if (ask === undefined) continue;
      folded.add(ask.id);
      at.set(ask.position, entry.position);
    }
    return [entries.filter((entry) => !folded.has(entry.id)), at] as const;
  }, [entries, askFor]);
  // A link or the unread boundary at a folded ask lands on the comment that shows it.
  const shownTarget = target === null ? null : (commentAt.get(target) ?? target);
  const shownUnread =
    firstUnreadPosition === null
      ? null
      : (commentAt.get(firstUnreadPosition) ?? firstUnreadPosition);
  const grouped = useMemo(
    () => groupTicketEvents(shownEntries, shownUnread),
    [shownEntries, shownUnread],
  );
  // A folded unread edit can move after comments that are also unread.
  const unreadGroup =
    shownUnread !== null && shownEntries.some((entry) => entry.position === shownUnread)
      ? grouped.find((group) => groupTimelineEvent(group).position >= shownUnread)
      : undefined;
  const timelineUnread = unreadGroup ? groupTimelineEvent(unreadGroup).position : shownUnread;
  const labelsBefore = useMemo(() => labelsBeforeChanges(entries), [entries]);
  // Folds keep their keys as pages and updates extend them, so each stays one element.
  const [foldKeys, setFoldKeys] = useState<ReadonlyMap<string, string>>(new Map());
  const nextFoldKeys = useMemo(() => ticketEventFoldKeys(grouped, foldKeys), [grouped, foldKeys]);
  if (!sameEntries(nextFoldKeys, foldKeys)) setFoldKeys(nextFoldKeys);
  // Save each group's state for its members so new arrivals inherit it.
  const [openFolds, setOpenFolds] = useState<ReadonlyMap<string, boolean>>(new Map());
  const nextOpenFolds = useMemo(() => {
    const next = new Map(openFolds);
    for (const group of grouped) {
      if (!Array.isArray(group)) continue;
      let hasSaved = false;
      let open = false;
      for (const entry of group) {
        const saved = openFolds.get(entry.id);
        if (saved !== undefined) {
          hasSaved = true;
          open ||= saved;
        }
      }
      if (hasSaved) {
        for (const entry of group) next.set(entry.id, open);
      }
    }
    return next;
  }, [grouped, openFolds]);
  if (!sameEntries(nextOpenFolds, openFolds)) setOpenFolds(nextOpenFolds);
  const setFoldOpen = useCallback((events: readonly TicketEvent[], open: boolean) => {
    setOpenFolds((current) => {
      const next = new Map(current);
      for (const event of events) next.set(event.id, open);
      return next;
    });
  }, []);
  // Only a move between a summary and a nested row reopens a followed group.
  const targetGroup =
    shownTarget === null
      ? undefined
      : grouped.find((group) =>
          Array.isArray(group)
            ? group.some((entry) => entry.position === shownTarget)
            : group.position === shownTarget,
        );
  const targetPlacement =
    Array.isArray(targetGroup) &&
    !isAgentNote(targetGroup[0]) &&
    groupTimelineEvent(targetGroup).position !== shownTarget
      ? JSON.stringify(["nested", nextFoldKeys.get(targetGroup[0].id) ?? targetGroup[0].id])
      : targetGroup
        ? "summary"
        : null;
  const [followed, setFollowed] = useState<{
    ticketId: string;
    target: number | null;
    placement: string | null;
  }>({
    ticketId,
    target,
    placement: null,
  });
  if (
    followed.ticketId !== ticketId ||
    followed.target !== target ||
    followed.placement !== targetPlacement
  ) {
    setFollowed({ ticketId, target, placement: targetPlacement });
    if (Array.isArray(targetGroup)) {
      const notes = isAgentNote(targetGroup[0]);
      const open = nextOpenFolds.get(targetGroup[0].id) ?? notes;
      if (!open && (notes || targetPlacement !== "summary")) setFoldOpen(targetGroup, true);
    }
  }
  const programmaticScroll = useRef<ProgrammaticScroll | null>(null);
  const recordAdjustment = useCallback((scroller: HTMLElement) => {
    programmaticScroll.current = { scroller, top: scroller.scrollTop };
  }, []);
  useMarkSeen(
    projectId,
    ticketId,
    query.windowActive ? undefined : entries.at(-1)?.position,
    viewerId,
  );
  const keepPlace = useKeepPlaceWhenEarlierLoads(
    listRef,
    newestFirst ? entries.at(-1)?.position : entries[0]?.position,
    regionRef,
    recordAdjustment,
    query.isFetching,
    newestFirst,
    "[data-ticket-event-position]",
  );
  const { fetchNextPage } = query;
  const loadEarlier = useCallback(() => {
    keepPlace();
    return fetchNextPage();
  }, [keepPlace, fetchNextPage]);
  // A linked ask whose previous entry hasn't loaded may still have its comment there.
  const pairPending =
    target !== null &&
    entries.some((entry) => entry.position === target && entry.kind === "ask") &&
    !entries.some((entry) => entry.position === target - 1);
  const reached =
    target !== null &&
    entries.length > 0 &&
    !pairPending &&
    (query.loadsOlder
      ? target >= entries[0].position
      : target <= entries[entries.length - 1].position);
  const seekLimitReached =
    target !== null &&
    !reached &&
    !query.windowActive &&
    (query.data?.pages.length ?? 0) >= LEGACY_SEEK_PAGE_LIMIT;
  const seeking =
    !seekLimitReached &&
    !query.windowActive &&
    target !== null &&
    !reached &&
    query.hasNextPage &&
    (lastPosition === undefined || target <= lastPosition);
  useEffect(() => {
    if (seeking && !query.isFetching && !query.isError) void fetchNextPage();
  }, [seeking, query.isFetching, query.isError, fetchNextPage, entries]);
  useEffect(() => {
    if (shownTarget === null) {
      lastScrolled.current = null;
      return;
    }
    // A new request scrolls again, even to the entry already scrolled to, once the link
    // names the position it asked for; until then the old link must not take it.
    const requested =
      scrollRequest !== null &&
      handledScrollRequest.current !== scrollRequest.count &&
      scrollRequest.position === target;
    if (
      lastScrolled.current?.position === shownTarget &&
      lastScrolled.current.placement === targetPlacement &&
      !requested
    )
      return;
    const item = listRef.current?.querySelector(`[data-ticket-event-position="${shownTarget}"]`);
    if (!item) return;
    lastScrolled.current = { position: shownTarget, placement: targetPlacement };
    if (requested) handledScrollRequest.current = scrollRequest.count;
    // scrollIntoView would also move every scrollable ancestor, so only the nearest one moves.
    const scroller = nearestScrollParent(item) ?? window;
    const previousTop = scrollTop(scroller);
    if (scroller instanceof HTMLElement) scrollToCenterWithin(item, scroller);
    else item.scrollIntoView({ block: "center" });
    if (scrollTop(scroller) !== previousTop) {
      programmaticScroll.current = { scroller, top: scrollTop(scroller) };
    }
  }, [shownTarget, target, targetPlacement, entries, scrollRequest]);
  // The main query pages away from the newest end when the server pages newest first; the
  // window's opposite edge pages the other way. The loader above the list keeps the reader's place.
  const mainLoader = (top: boolean) => (
    <ActivityPageLoader
      key="main"
      query={query}
      loadMore={top ? loadEarlier : query.fetchNextPage}
      programmaticScroll={programmaticScroll}
      automatic={!query.windowActive && !seekLimitReached}
    />
  );
  const oppositeLoader = (top: boolean) =>
    query.oppositePage && (
      <ActivityPageLoader
        key="opposite"
        query={query.oppositePage}
        loadMore={() => {
          if (top) keepPlace();
          return query.oppositePage!.fetchNextPage();
        }}
        programmaticScroll={programmaticScroll}
        automatic={false}
      />
    );
  // Newest first, earlier history and its loader sit below the list, so this notice does too.
  const missingTarget = target !== null &&
    !seeking &&
    !query.isPending &&
    !query.isError &&
    !entries.some((entry) => entry.position === target) && (
      <p role="status" className="text-sm text-muted-foreground">
        {seekLimitReached && query.hasNextPage
          ? `This activity item hasn’t loaded yet. Use Load ${query.loadsOlder ? "earlier" : "more"} activity to continue.`
          : "This activity item is unavailable."}
      </p>
    );
  const olderOnTop = !newestFirst;
  const topLoader = query.loadsOlder === olderOnTop ? mainLoader(true) : oppositeLoader(true);
  const bottomLoader = query.loadsOlder === olderOnTop ? oppositeLoader(false) : mainLoader(false);
  return (
    <section ref={regionRef} aria-label="Ticket activity" className="flex flex-col gap-3">
      <div className="flex min-h-7 items-center justify-between gap-2">
        <h3 className="text-sm font-medium text-muted-foreground">Activity</h3>
        {query.loadsOlder && (
          <ActivityOrderMenu order={order} onOrder={ticketActivityOrderPreference.write} />
        )}
      </div>
      {query.isPending && <Spinner aria-label="Loading activity" />}
      {query.isLoadError && (
        <p role="alert" className="text-sm text-muted-foreground">
          Couldn’t load activity.{" "}
          <Button variant="link" size="sm" onClick={() => void query.refetch()}>
            Retry
          </Button>
        </p>
      )}
      {topLoader}
      {!newestFirst && missingTarget}
      <ol
        ref={listRef}
        className="relative flex flex-col gap-3 text-sm before:absolute before:inset-y-3 before:left-3 before:border-l before:border-border"
      >
        {(newestFirst ? [...grouped].reverse() : grouped).flatMap((group) => {
          const renderEntry = (
            entry: TicketEvent,
            overrides?: { summary: string; updatedAt: number; since: number; children: ReactNode },
            rowKey = `event:${entry.id}`,
          ) => (
            <ActivityEntry
              projectId={projectId}
              key={rowKey}
              event={entry}
              labelsBefore={labelsBefore.get(entry.id)}
              ask={askFor.get(entry.id)}
              roles={roles}
              roleMentions={roleMentions}
              viewerId={viewerId}
              fileSessionId={fileSessionId}
              linkedPullRequests={linkedPullRequests}
              current={entry.position === shownTarget}
              {...overrides}
            />
          );
          const firstEvent = Array.isArray(group) ? group[0] : group;
          const timelineEvent = groupTimelineEvent(group);
          const groupKey = nextFoldKeys.get(firstEvent.id) ?? firstEvent.id;
          const open =
            Array.isArray(group) && (nextOpenFolds.get(firstEvent.id) ?? isAgentNote(firstEvent));
          const divider = (
            <FactoryTicketUnreadDivider
              key={`divider:${groupKey}`}
              firstUnreadPosition={timelineUnread}
              eventPosition={timelineEvent.position}
              unreadAbove={newestFirst}
            />
          );
          // Newest first, the boundary sits below the oldest unread group, after its rows.
          const rows: ReactNode[] = newestFirst ? [] : [divider];
          const inOrder = <Item,>(items: readonly Item[]) =>
            newestFirst ? [...items].reverse() : items;
          if (Array.isArray(group)) {
            if (isAgentNote(firstEvent)) {
              rows.push(
                <AgentNotesFold
                  key={`group:${groupKey}`}
                  notes={group}
                  open={open}
                  onOpenChange={(nextOpen) => setFoldOpen(group, nextOpen)}
                />,
              );
              if (open) {
                rows.push(
                  ...inOrder(group).map((note) => renderEntry(note, undefined, `note:${note.id}`)),
                );
              }
            } else {
              rows.push(
                renderEntry(
                  timelineEvent,
                  {
                    summary: `edited the description ${group.length} times`,
                    updatedAt: timelineEvent.created_at,
                    since: firstEvent.created_at,
                    children: (
                      <>
                        <Button
                          type="button"
                          variant="link"
                          size="sm"
                          className="h-auto self-start px-0 text-sm text-muted-foreground"
                          aria-expanded={open}
                          onClick={() => setFoldOpen(group, !open)}
                        >
                          {open ? "Hide description edits" : "Show description edits"}
                        </Button>
                        {open && (
                          <ol className="flex flex-col gap-3">
                            {inOrder(group.slice(0, -1)).map((entry) => renderEntry(entry))}
                          </ol>
                        )}
                      </>
                    ),
                  },
                  `group:${groupKey}`,
                ),
              );
            }
          } else {
            rows.push(renderEntry(group, undefined, `group:${groupKey}`));
          }
          if (newestFirst) rows.push(divider);
          return rows;
        })}
      </ol>
      {newestFirst && missingTarget}
      {bottomLoader}
    </section>
  );
}

function ActivityOrderMenu({
  order,
  onOrder,
}: {
  order: TicketActivityOrder;
  onOrder: (order: TicketActivityOrder) => void;
}) {
  const title = TICKET_ACTIVITY_ORDERS.find((option) => option.id === order)?.title;
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="h-7 gap-1.5 px-2 text-xs text-muted-foreground"
          aria-label={`Sort activity: ${title}`}
        >
          <ArrowUpDownIcon aria-hidden className="size-3.5" />
          {title}
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" className="min-w-40">
        <DropdownMenuRadioGroup
          value={order}
          onValueChange={(value) => onOrder(value as TicketActivityOrder)}
        >
          {TICKET_ACTIVITY_ORDERS.map((option) => (
            <DropdownMenuRadioItem key={option.id} value={option.id}>
              {option.title}
            </DropdownMenuRadioItem>
          ))}
        </DropdownMenuRadioGroup>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

function ActivityTimestamp({ updatedAt, since }: { updatedAt: number; since?: number }) {
  const now = useNow().getTime();
  const updatedLabel = relativeTime(updatedAt * 1000, now);
  const sinceLabel = since === undefined ? undefined : relativeTime(since * 1000, now);
  return (
    <span className="shrink-0 whitespace-nowrap text-right text-xs">
      {updatedLabel}
      {sinceLabel !== undefined && sinceLabel !== updatedLabel && (
        <span className="ml-1 text-muted-foreground">since {sinceLabel}</span>
      )}
    </span>
  );
}

function ActivityEntry({
  projectId,
  event,
  labelsBefore,
  ask,
  roles,
  roleMentions,
  viewerId,
  fileSessionId,
  linkedPullRequests,
  current,
  summary,
  updatedAt,
  since,
  children,
}: {
  projectId: string;
  event: TicketEvent;
  labelsBefore: readonly TicketLabel[] | undefined;
  /** The ask a question comment raised, which words its entry. */
  ask?: TicketEvent;
  roles: ReadonlyMap<string, ProjectIdentity>;
  roleMentions: readonly RoleMentionForm[];
  viewerId: string | null;
  fileSessionId: string | null;
  linkedPullRequests: LoadedTicketPullRequests;
  current: boolean;
  summary?: string;
  updatedAt?: number;
  since?: number;
  children?: ReactNode;
}) {
  const body = eventBody(event);
  const tag = eventTag(event);
  const actor = useEntryActor(event, roles, viewerId);
  const onBehalfOf =
    event.session_id && event.user_id ? personLabel(event.user_id, viewerId) : null;
  const personMentions = useMemo(() => payloadPersonMentions(event.payload), [event.payload]);
  return (
    <li
      data-testid="factory-ticket-event"
      data-ticket-event-position={event.position}
      className="relative flex scroll-mt-4 items-start gap-3 rounded-md aria-[current=true]:-mx-2 aria-[current=true]:-my-1.5 aria-[current=true]:bg-brand-accent/[0.08] aria-[current=true]:px-2 aria-[current=true]:py-1.5 aria-[current=true]:ring-1 aria-[current=true]:ring-brand-accent/40"
      aria-current={current ? "true" : undefined}
    >
      <span className="relative z-10 flex size-6 shrink-0 items-center justify-center rounded-full bg-background [&>[data-slot=avatar]]:size-6">
        {actor.avatar}
        {event.session_id && (
          <span
            role="img"
            aria-label="Agent"
            className="absolute -right-1 -bottom-1 rounded-full border bg-background p-0.5"
          >
            <BotIcon aria-hidden className="size-2" />
          </span>
        )}
      </span>
      <div className="flex min-w-0 flex-1 flex-col gap-1">
        <div className="flex items-start justify-between gap-3 text-muted-foreground">
          <span className="min-w-0 wrap-anywhere">
            <span
              className="text-foreground"
              title={onBehalfOf ? `${actor.name}, on behalf of ${onBehalfOf}` : actor.title}
            >
              {actor.name}
              {onBehalfOf && <span className="sr-only">, on behalf of {onBehalfOf}</span>}
            </span>{" "}
            {summary ?? (ask ? eventSummary(ask) : eventSummary(event, labelsBefore))}
            {tag && (
              <>
                {" "}
                <Badge variant="secondary" className="align-middle">
                  {tag}
                </Badge>
              </>
            )}
          </span>
          <ActivityTimestamp updatedAt={updatedAt ?? event.created_at} since={since} />
        </div>
        <ActivityMediaOpensViewer.Provider value={true}>
          {children}
          {event.kind === "output" && (
            <FactoryTicketOutputLink payload={event.payload} projectId={projectId} />
          )}
          {body !== null && (
            <FoldedTicketMarkdown
              sessionId={fileSessionId}
              projectId={projectId}
              linkedPullRequests={linkedPullRequests}
              personMentions={personMentions}
              roleMentions={body.includes("@") ? roleMentions : undefined}
            >
              {body}
            </FoldedTicketMarkdown>
          )}
        </ActivityMediaOpensViewer.Provider>
      </div>
    </li>
  );
}

/** The control for a run of agent notes. */
function AgentNotesFold({
  notes,
  open,
  onOpenChange,
}: {
  notes: TicketEvent[];
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const label = `${notes.length} agent ${notes.length === 1 ? "note" : "notes"}`;
  return (
    <li className="relative flex items-center gap-3 text-muted-foreground">
      <span className="z-10 flex size-6 shrink-0 items-center justify-center bg-background">
        <BotIcon aria-hidden className="size-3.5" />
      </span>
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
  );
}

function ActivityPageLoader({
  query,
  loadMore,
  programmaticScroll,
  automatic = true,
}: {
  query: Pick<
    ReturnType<typeof useFactoryTicketActivity>,
    | "loadsOlder"
    | "hasNextPage"
    | "isFetching"
    | "isError"
    | "isFetchNextPageError"
    | "isFetchingNextPage"
  >;
  /** Loads the next page; for earlier activity, keeping the reader's place. */
  loadMore: () => unknown;
  programmaticScroll: RefObject<ProgrammaticScroll | null>;
  automatic?: boolean;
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
    paused: query.isError || !automatic,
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
        className={`${failed ? "underline underline-offset-2 " : automatic ? "sr-only " : ""}rounded-sm text-sm text-muted-foreground focus-visible:not-sr-only focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring`}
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
function useMarkSeen(
  projectId: string,
  ticketId: string,
  lastPosition: number | undefined,
  viewerId: string | null,
) {
  const queryClient = useQueryClient();
  useEffect(() => {
    if (lastPosition === undefined) return;
    const laneKey = [...factoryKeys.boardView(projectId, viewerId, {}), "lane"];
    markTicketSeen(projectId, ticketId, lastPosition)
      .then(async ({ seen_position }) => {
        // Recorded first, so a board marker read already in flight can't lower it.
        queryClient.setQueryData<TicketSeenAcknowledgements>(
          factoryKeys.boardSeenAcknowledgements(projectId, viewerId),
          (acknowledged) => ({
            ...acknowledged,
            [ticketId]: Math.max(acknowledged?.[ticketId] ?? -1, seen_position),
          }),
        );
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
        queryClient.setQueriesData<TicketReadPages>(
          { queryKey: factoryKeys.boardReadState(projectId, viewerId) },
          (pages) =>
            pages &&
            Object.fromEntries(
              Object.entries(pages).map(([cursor, rows]) => [
                cursor,
                rows.map((row) => {
                  if (row.ticket_id !== ticketId) return row;
                  const effectiveSeen = Math.max(row.seen_position ?? -1, seen_position);
                  return {
                    ...row,
                    seen_position: effectiveSeen,
                    unread: row.last_position > effectiveSeen,
                  };
                }),
              ]),
            ),
        );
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
  }, [projectId, ticketId, lastPosition, queryClient, viewerId]);
}
