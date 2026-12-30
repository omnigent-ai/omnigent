// A project's sessions as cards in the sidebar's Status columns. Columns follow
// live status. Dragging a card to another lane, or choosing one from its menu,
// holds it there until the session changes; Done marks it read and Unread unread.

import {
  createContext,
  Fragment,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import {
  DndContext,
  DragOverlay,
  MouseSensor,
  TouchSensor,
  useDraggable,
  useDroppable,
  useSensor,
  useSensors,
} from "@dnd-kit/core";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import {
  ArrowRightLeftIcon,
  CheckIcon,
  CircleAlertIcon,
  CornerDownRightIcon,
  FolderGit2Icon,
  GitBranchIcon,
  LaptopIcon,
  ListChevronsUpDownIcon,
  Loader2Icon,
  MailIcon,
  MessageCircleDashedIcon,
  MonitorCloudIcon,
  MoreHorizontalIcon,
  SendHorizontalIcon,
  type LucideIcon,
} from "lucide-react";
import { SessionStateBadge } from "@/components/SessionStateBadge";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuSub,
  DropdownMenuSubContent,
  DropdownMenuSubTrigger,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Spinner } from "@/components/ui/spinner";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import {
  useMoveToProject,
  useProjectSessions,
  useProjects,
  useProjectNameResolution,
  type Conversation,
} from "@/hooks/useConversations";
import { useSessionRunnerOnline } from "@/hooks/RunnerHealthProvider";
import { useHosts, type Host } from "@/hooks/useHosts";
import { getSessionState, withUnreadState } from "@/hooks/useSessionState";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { useOptionalLoadedConversations, useOptionalSidebarShow } from "@/hooks/useSidebarData";
import {
  isConversationUnseen,
  isExplicitlyUnread,
  markConversationRead,
  markConversationUnread,
  useUnseenTick,
} from "@/hooks/useUnseenConversations";
import { useViewerId } from "@/hooks/useViewerId";
import { isSingleUserMode } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { fetchPreviousAssistantMessage, leadingSentences } from "@/lib/lastAssistantText";
import {
  readProjectKanbanPlacements,
  useProjectKanbanNestedCardsPreference,
  useProjectKanbanPlacements,
  writeProjectKanbanPlacements,
} from "@/lib/projectKanbanPreferences";
import { Link } from "@/lib/routing";
import { hasSessionDraft, useSessionDraftIds } from "@/lib/sessionDrafts";
import { isSessionStoppable } from "@/lib/sessionStop";
import { cn } from "@/lib/utils";
import { RenameSessionDialog } from "@/shell/RenameSessionDialog";
import { ConversationMenuItems } from "@/shell/Sidebar";
import {
  conversationDisplayLabel,
  isOwnedByViewer,
  statusBucket,
  type StatusBucket,
} from "@/shell/sidebarNav";
import { SessionActionsProvider, useSessionActions } from "@/shell/useSessionActions";
import { showsUnreadFor, useMutedProjects } from "@/lib/sessionMute";
import {
  SessionHarnessIcon,
  sessionLocationLabel,
  sessionRepoName,
  SessionUpdatedLabel,
  useSessionBranch,
} from "@/shell/sessionRowMeta";
import {
  filterKanbanCards,
  KANBAN_COLUMNS,
  kanbanColumns,
  kanbanDrop,
  nestedAttentionLabel,
  placedKanbanColumn,
  placeKanbanCard,
  projectBoardRows,
  releasedKanbanPlacements,
  takeArrivals,
  withoutKanbanPlacements,
  type KanbanCard,
} from "./projectKanban";
import { LaneTabs } from "./LaneTabs";

// A drag that ends over its own card still fires a click; ignore it this long.
const DRAG_CLICK_SUPPRESS_MS = 250;
const RESPONSE_PREVIEW_SENTENCES = 2;
// Lane title tags, tinted after the sidebar's status markers.
const COLUMN_TAG_CLASS: Record<StatusBucket, string> = {
  Draft: "bg-muted text-muted-foreground",
  "Needs attention": "bg-warning/15 text-warning",
  Unread: "bg-brand-accent/15 text-brand-accent",
  Working: "bg-session-active/15 text-session-active",
  Done: "bg-success/15 text-success",
};

const COLUMN_TAG_ICON: Record<StatusBucket, LucideIcon> = {
  Draft: MessageCircleDashedIcon,
  "Needs attention": CircleAlertIcon,
  Unread: MailIcon,
  Working: Loader2Icon,
  Done: CheckIcon,
};

// Host metadata for the cards' Environment, resolved once by the board.
const HostsByIdContext = createContext<ReadonlyMap<string, Host>>(new Map());
// Cards that just joined the board, highlighted for ARRIVAL_HIGHLIGHT_MS.
const ArrivedIdsContext = createContext<ReadonlySet<string>>(new Set());
const ARRIVAL_HIGHLIGHT_MS = 2000;

/** Ids of sessions created since the board first loaded, each for a moment. */
function useArrivedIds(rows: readonly Conversation[], loaded: boolean): ReadonlySet<string> {
  const known = useRef<Set<string> | null>(null);
  const timers = useRef<ReturnType<typeof setTimeout>[]>([]);
  const [arrived, setArrived] = useState<ReadonlySet<string>>(() => new Set());
  useEffect(() => {
    if (!loaded) return;
    if (known.current === null) {
      known.current = new Set(rows.map((row) => row.id));
      return;
    }
    const arrivals = takeArrivals(rows, known.current, Date.now() / 1000);
    if (arrivals.length === 0) return;
    setArrived((previous) => new Set([...previous, ...arrivals]));
    timers.current.push(
      setTimeout(() => {
        setArrived((previous) => new Set([...previous].filter((id) => !arrivals.includes(id))));
      }, ARRIVAL_HIGHLIGHT_MS),
    );
  }, [rows, loaded]);
  useEffect(() => {
    const pending = timers.current;
    return () => pending.forEach(clearTimeout);
  }, []);
  return arrived;
}

function isUnseen(row: Conversation): boolean {
  return isConversationUnseen(row.id, row.updated_at, row.status);
}

/** Marks every unread session on the card read, including running ones flagged unread. */
function markCardRead(card: KanbanCard) {
  for (const member of card.members) {
    if (isUnseen(member) || isExplicitlyUnread(member.id)) {
      markConversationRead(member.id, member.updated_at);
    }
  }
}

function markCardUnread(card: KanbanCard) {
  markConversationUnread(card.conversation.id, card.conversation.updated_at);
}

/** Whether each of `rows` is unread for the viewer; sessions not among them count only a hand flag. */
function unreadAmong(rows: readonly Conversation[]): (sessionId: string) => boolean {
  const byId = new Map(rows.map((row) => [row.id, row]));
  return (sessionId) => {
    const row = byId.get(sessionId);
    return isExplicitlyUnread(sessionId) || (row !== undefined && isUnseen(row));
  };
}

function liveColumnOf(row: Conversation): StatusBucket {
  return statusBucket(row, showsUnreadFor(row, isUnseen(row)), hasSessionDraft(row.id));
}

/** Moves the card to `target` for this viewer, until its sessions' state changes. */
function moveCardToLane(card: KanbanCard, target: StatusBucket) {
  const drop = kanbanDrop(card, target);
  if (drop === null) return;
  // Apply the read change first, so a card it already moves needs no placement.
  if (drop.readChange === "mark_read") markCardRead(card);
  else if (drop.readChange === "mark_unread") markCardUnread(card);
  writeProjectKanbanPlacements(
    placeKanbanCard(
      readProjectKanbanPlacements(),
      card,
      target,
      liveColumnOf,
      unreadAmong(card.members),
      Date.now(),
    ),
  );
}

export function ProjectKanbanBoard({
  projectName,
  searchQuery = "",
  quickViewHref,
  selectedSessionId = null,
  onCloseQuickView,
  overlayClearance,
}: {
  projectName: string;
  /** Shows only cards with a session whose title or id contains it. */
  searchQuery?: string;
  /** Where each card's quick-view button links; without it, cards have none. */
  quickViewHref?: (conversationId: string) => string;
  /** The session open in quick view, marked on its card. */
  selectedSessionId?: string | null;
  /** Closes quick view, e.g. when its session is deleted or archived from its card. */
  onCloseQuickView?: () => void;
  /** Room below each lane's last card, so it can scroll clear of an overlay such as the composer. */
  overlayClearance?: string;
}) {
  const viewerId = useViewerId();
  const isMobile = useIsMobileViewport();
  const { data: projects } = useProjects();
  const projectId = useProjectNameResolution(projectName, projects)?.id ?? null;
  const query = useProjectSessions(projectName, true);
  const loaded = useOptionalLoadedConversations();
  // Read marks, drafts and project mutes live outside the query cache; re-render when they change.
  const readStateVersion = useUnseenTick();
  useSessionDraftIds();
  useMutedProjects();
  const rows = useMemo(
    () =>
      projectBoardRows(
        query.data?.pages.flatMap((page) => page.data) ?? [],
        loaded?.pages.flatMap((page) => page.data) ?? [],
        { id: projectId, name: projectName },
        viewerId,
      ),
    [query.data, loaded, projectId, projectName, viewerId],
  );
  const nestedCards = useProjectKanbanNestedCardsPreference();
  const placements = useProjectKanbanPlacements();
  const isUnread = useMemo(() => unreadAmong(rows), [rows]);
  useEffect(() => {
    const released = releasedKanbanPlacements(rows, placements, isUnread);
    if (released.length === 0) return;
    writeProjectKanbanPlacements(withoutKanbanPlacements(readProjectKanbanPlacements(), released));
  }, [rows, placements, isUnread, readStateVersion]);
  const columns = kanbanColumns(
    rows,
    (row) => placedKanbanColumn(row, liveColumnOf(row), placements, isUnread),
    { nestedCards },
  );
  const arrivedIds = useArrivedIds(rows, query.isSuccess);
  const { data: hosts } = useHosts({ includeSandbox: true });
  const hostsById = useMemo(
    () => new Map((hosts ?? []).map((host) => [host.host_id, host] as const)),
    [hosts],
  );

  const [dragged, setDragged] = useState<KanbanCard | null>(null);
  const dragEndedAt = useRef(Number.NEGATIVE_INFINITY);
  const sensors = useSensors(
    useSensor(MouseSensor, { activationConstraint: { distance: 5 } }),
    useSensor(TouchSensor, { activationConstraint: { delay: 250, tolerance: 8 } }),
  );

  if (query.isPending) {
    return (
      <div className="flex flex-1 justify-center py-10">
        <Spinner className="size-5 text-muted-foreground" aria-label="Loading sessions" />
      </div>
    );
  }
  if (query.isError) {
    return (
      <div role="alert" className="flex flex-1 flex-col items-center gap-3 p-6">
        <p className="text-muted-foreground">Couldn’t load this project’s sessions.</p>
        <Button variant="outline" size="sm" onClick={() => void query.refetch()}>
          Try again
        </Button>
      </div>
    );
  }

  const visibleCards = new Map(
    KANBAN_COLUMNS.map((column) => [column, filterKanbanCards(columns.get(column)!, searchQuery)]),
  );
  const renderColumn = (column: StatusBucket, inTab = false) => (
    <KanbanColumn
      key={column}
      inTab={inTab}
      projectName={projectName}
      column={column}
      cards={visibleCards.get(column)!}
      emptyLabel={searchQuery.trim() ? "No matching sessions" : "No sessions"}
      dropAllowed={dragged !== null && kanbanDrop(dragged, column) !== null}
      suppressClick={() => Date.now() - dragEndedAt.current < DRAG_CLICK_SUPPRESS_MS}
      quickViewHref={quickViewHref}
      selectedSessionId={selectedSessionId}
      onCloseQuickView={onCloseQuickView}
      overlayClearance={overlayClearance}
    />
  );

  return (
    <HostsByIdContext.Provider value={hostsById}>
      <ArrivedIdsContext.Provider value={arrivedIds}>
        <DndContext
          sensors={sensors}
          onDragStart={({ active }) => setDragged(active.data.current?.card ?? null)}
          onDragCancel={() => setDragged(null)}
          onDragEnd={({ over }) => {
            const card = dragged;
            setDragged(null);
            dragEndedAt.current = Date.now();
            const target = over?.data.current?.column as StatusBucket | undefined;
            if (!card || !target) return;
            moveCardToLane(card, target);
          }}
        >
          <div className="flex min-h-0 min-w-0 flex-1 flex-col">
            <div
              role="region"
              aria-label={`${projectName} kanban board`}
              data-testid="project-kanban-board"
              className={
                isMobile
                  ? "flex min-h-0 flex-1 flex-col"
                  : "flex min-h-0 flex-1 justify-center-safe gap-3 overflow-x-auto overflow-y-hidden px-[calc(0.5rem-1px)] pt-1 pb-4"
              }
            >
              {isMobile ? (
                <KanbanLaneTabs
                  cardCounts={
                    new Map(
                      KANBAN_COLUMNS.map((column) => [column, visibleCards.get(column)!.length]),
                    )
                  }
                  renderLane={(column) => renderColumn(column, true)}
                />
              ) : (
                KANBAN_COLUMNS.map((column) => renderColumn(column))
              )}
            </div>
            {query.hasNextPage && (
              <div className="flex shrink-0 justify-center pb-4">
                <Button
                  variant="outline"
                  size="sm"
                  disabled={query.isFetchingNextPage}
                  onClick={() => void query.fetchNextPage()}
                >
                  {query.isFetchingNextPage ? "Loading…" : "Load more sessions"}
                </Button>
              </div>
            )}
          </div>
          <DragOverlay dropAnimation={null}>
            {dragged && <KanbanCardBody card={dragged} className="w-64 rotate-1 shadow-xl" />}
          </DragOverlay>
        </DndContext>
      </ArrivedIdsContext.Provider>
    </HostsByIdContext.Provider>
  );
}

/** Phones show one lane at a time, picked from highlighted tabs; opens on the first lane with cards. */
export function KanbanLaneTabs({
  cardCounts,
  renderLane,
}: {
  cardCounts: ReadonlyMap<StatusBucket, number>;
  renderLane: (column: StatusBucket) => ReactNode;
}) {
  const [lane, setLane] = useState<StatusBucket>(
    () => KANBAN_COLUMNS.find((column) => (cardCounts.get(column) ?? 0) > 0) ?? KANBAN_COLUMNS[0],
  );
  return (
    <LaneTabs
      lanes={KANBAN_COLUMNS.map((column) => ({
        id: column,
        label: column,
        count: cardCounts.get(column),
      }))}
      value={lane}
      onValueChange={(value) => setLane(value as StatusBucket)}
      renderLane={(column) => renderLane(column as StatusBucket)}
      componentId="project_kanban.lane_tabs"
      testIdPrefix="kanban-lane-tab-"
    />
  );
}

function KanbanColumn({
  inTab = false,
  projectName,
  column,
  cards,
  emptyLabel,
  dropAllowed,
  suppressClick,
  quickViewHref,
  selectedSessionId,
  onCloseQuickView,
  overlayClearance,
}: {
  /** Fills a lane tab, whose trigger already names it, instead of sitting beside the other lanes. */
  inTab?: boolean;
  projectName: string;
  column: StatusBucket;
  cards: KanbanCard[];
  emptyLabel: string;
  /** Whether the card being dragged can drop here. */
  dropAllowed: boolean;
  suppressClick: () => boolean;
  quickViewHref?: (conversationId: string) => string;
  selectedSessionId: string | null;
  onCloseQuickView?: () => void;
  overlayClearance?: string;
}) {
  const { setNodeRef, isOver } = useDroppable({ id: `column:${column}`, data: { column } });
  const ColumnIcon = COLUMN_TAG_ICON[column];
  return (
    <section
      ref={setNodeRef}
      aria-label={column}
      data-testid={`kanban-column-${column}`}
      className={cn(
        inTab
          ? "flex min-h-0 flex-1 flex-col bg-muted/30 px-4 pt-3"
          : "relative flex max-w-[calc(440px+1rem)] min-w-52 flex-1 basis-0 flex-col rounded-xl border border-transparent px-2 pt-2 transition-colors",
        !inTab &&
          "before:pointer-events-none before:absolute before:inset-y-0 before:-left-1.5 before:w-px before:bg-border-weak first:before:hidden",
        dropAllowed && "border-dashed border-muted-foreground/50",
        dropAllowed && isOver && "border-primary bg-primary/10",
      )}
    >
      {!inTab && (
        <>
          <h2 className="flex shrink-0 items-center justify-between text-sm font-medium text-muted-foreground">
            <Badge
              className={cn(
                "h-6 rounded-md border-transparent px-2.5 has-data-[icon=inline-start]:pl-2",
                COLUMN_TAG_CLASS[column],
              )}
            >
              <ColumnIcon aria-hidden data-icon="inline-start" />
              {column}
            </Badge>
            <span className="tabular-nums">{cards.length}</span>
          </h2>
          <div aria-hidden className="my-3 shrink-0 border-t border-border-weak" />
        </>
      )}
      {/* The lane's own scroller; its side padding keeps card rings from clipping. */}
      <ul
        className={cn(
          "-mx-2 flex min-h-0 flex-1 flex-col overflow-y-auto px-2 pt-0.5 pb-2",
          inTab ? "gap-4 sm:grid sm:grid-cols-2 sm:content-start" : "gap-3",
        )}
        style={{ paddingBottom: overlayClearance }}
      >
        {cards.map((card) => (
          <li key={card.conversation.id}>
            <DraggableKanbanCard
              card={card}
              projectName={projectName}
              hideAwaitingTag={column === "Needs attention"}
              suppressClick={suppressClick}
              quickViewHref={quickViewHref?.(card.conversation.id)}
              selected={card.conversation.id === selectedSessionId}
              onCloseQuickView={onCloseQuickView}
            />
          </li>
        ))}
        {cards.length === 0 && (
          <li className="px-1.5 py-1 text-sm text-muted-foreground">{emptyLabel}</li>
        )}
      </ul>
    </section>
  );
}

function DraggableKanbanCard({
  card,
  projectName,
  hideAwaitingTag,
  suppressClick,
  quickViewHref,
  selected,
  onCloseQuickView,
}: {
  card: KanbanCard;
  projectName: string;
  hideAwaitingTag: boolean;
  suppressClick: () => boolean;
  quickViewHref?: string;
  selected: boolean;
  onCloseQuickView?: () => void;
}) {
  const { setNodeRef, listeners, isDragging } = useDraggable({
    id: card.conversation.id,
    data: { card },
  });
  // Touch screens have no hover to reveal the actions menu.
  const menuAlwaysShown = useIsMobileViewport();
  return (
    <div className={cn("group/card relative", isDragging && "opacity-40")}>
      {/* Listeners only: the card keeps its link semantics rather than dnd-kit's button role. */}
      <Link
        ref={setNodeRef}
        {...listeners}
        to={`/c/${card.conversation.id}`}
        draggable={false}
        data-testid="kanban-card"
        onClick={(event) => {
          if (suppressClick()) event.preventDefault();
        }}
        className="block rounded-xl focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
      >
        <KanbanCardBody
          card={card}
          hideAwaitingTag={hideAwaitingTag}
          reserveCornerAction={quickViewHref !== undefined}
          reserveMenu={menuAlwaysShown ? "always" : "hover"}
          className={cn(
            "group-hover/card:border-foreground/25",
            selected && "border-foreground/40 group-hover/card:border-foreground/40",
          )}
        />
      </Link>
      {/* Siblings of the card's link, since links can't nest interactive content. */}
      {!isDragging && (
        <SessionActionsProvider>
          <KanbanCardMenu
            card={card}
            projectName={projectName}
            alwaysShown={menuAlwaysShown}
            onLeave={selected ? onCloseQuickView : undefined}
          />
        </SessionActionsProvider>
      )}
      {quickViewHref !== undefined && !isDragging && (
        <Tooltip>
          <TooltipTrigger asChild>
            <Button
              asChild
              variant="ghost"
              size="icon-sm"
              className={cn(
                "absolute right-2 bottom-2 text-muted-foreground",
                !selected && "opacity-0 group-hover/card:opacity-100 focus-visible:opacity-100",
              )}
            >
              <Link
                to={quickViewHref}
                draggable={false}
                aria-label={`Quick view ${conversationDisplayLabel(card.conversation)}`}
                data-testid="kanban-card-quick-view"
              >
                <SendHorizontalIcon />
              </Link>
            </Button>
          </TooltipTrigger>
          <TooltipContent side="bottom">Quick view</TooltipContent>
        </Tooltip>
      )}
    </div>
  );
}

/** The card's actions menu: the sidebar row's actions that change the board. */
function KanbanCardMenu({
  card,
  projectName,
  alwaysShown,
  onLeave,
}: {
  card: KanbanCard;
  projectName: string;
  /** Shows the trigger without waiting for the card's hover. */
  alwaysShown: boolean;
  /** Called right before the session is deleted, archived, or left. */
  onLeave?: () => void;
}) {
  const { conversation } = card;
  const viewerId = useViewerId();
  const serverInfo = useServerInfo();
  const moveToProject = useMoveToProject();
  const runnerOnline = useSessionRunnerOnline(conversation.id);
  const [menuOpen, setMenuOpen] = useState(false);
  const [renameOpen, setRenameOpen] = useState(false);
  const label = conversationDisplayLabel(conversation);
  const actions = useSessionActions({
    conversation,
    label,
    viewerId,
    serverInfo,
    onLeave,
    componentIdPrefix: "project_kanban.card",
  });
  const canStop =
    isSessionStoppable({
      labels: conversation.labels,
      hostId: conversation.host_id,
      runnerId: conversation.runner_id,
    }) && runnerOnline !== false;
  return (
    <>
      <DropdownMenu open={menuOpen} onOpenChange={setMenuOpen}>
        <DropdownMenuTrigger asChild>
          <Button
            type="button"
            variant="ghost"
            size="icon-xs"
            aria-label={`Actions for ${label}`}
            data-card-menu=""
            data-testid="kanban-card-actions"
            className={cn(
              "absolute top-2.5 right-2 text-muted-foreground",
              !alwaysShown &&
                "opacity-0 group-hover/card:opacity-100 focus-visible:opacity-100 data-[state=open]:opacity-100",
            )}
          >
            <MoreHorizontalIcon className="size-3.5" />
          </Button>
        </DropdownMenuTrigger>
        <DropdownMenuContent align="end" className="min-w-44">
          <ConversationMenuItems
            kanbanCard
            leadingItems={<MoveToLaneMenuItems card={card} inline={alwaysShown} />}
            conversation={conversation}
            isArchived={false}
            isOwner={isOwnedByViewer(conversation, viewerId)}
            sharingOff={serverInfo !== "loading" && serverInfo.sharing_mode === "off"}
            isSingleUser={isSingleUserMode(serverInfo)}
            canStop={canStop}
            canMarkUnread={!card.members.some(isUnseen)}
            currentProject={projectName}
            onMarkUnread={() => markCardUnread(card)}
            onMarkRead={() => markCardRead(card)}
            moveToProject={moveToProject}
            setShareOpen={actions.setShareOpen}
            setForkOpen={actions.setForkOpen}
            canCreateAutomation={false}
            setAutomationOpen={actions.setAutomationOpen}
            setIsEditing={setRenameOpen}
            setStopOpen={actions.setStopOpen}
            setDeleteOpen={actions.setDeleteOpen}
            setLeaveOpen={actions.setLeaveOpen}
            setMenuOpen={setMenuOpen}
            runArchive={actions.runArchive}
          />
        </DropdownMenuContent>
      </DropdownMenu>
      {actions.dialogs}
      {renameOpen && (
        <RenameSessionDialog conversation={conversation} open onOpenChange={setRenameOpen} />
      )}
    </>
  );
}

/**
 * The card menu's lanes to move it to. Phones list them inline, since they show
 * one lane at a time and have no room for a side submenu.
 */
function MoveToLaneMenuItems({ card, inline }: { card: KanbanCard; inline: boolean }) {
  const lanes = KANBAN_COLUMNS.filter((lane) => kanbanDrop(card, lane) !== null);
  if (lanes.length === 0) return null;
  const items = lanes.map((lane) => {
    const LaneIcon = COLUMN_TAG_ICON[lane];
    return (
      <DropdownMenuItem
        key={lane}
        className={cn(inline && "mobile-touch-target")}
        data-testid={`kanban-card-move-to-${lane}`}
        onSelect={() => moveCardToLane(card, lane)}
      >
        <LaneIcon aria-hidden className="size-3.5" />
        {lane}
      </DropdownMenuItem>
    );
  });
  return (
    <>
      {inline ? (
        <>
          <DropdownMenuLabel className="text-xs text-muted-foreground">Move to</DropdownMenuLabel>
          {items}
        </>
      ) : (
        <DropdownMenuSub>
          <DropdownMenuSubTrigger data-testid="kanban-card-move-to">
            <ArrowRightLeftIcon aria-hidden className="size-3.5" />
            Move to
          </DropdownMenuSubTrigger>
          <DropdownMenuSubContent className="min-w-40">{items}</DropdownMenuSubContent>
        </DropdownMenuSub>
      )}
      <DropdownMenuSeparator />
    </>
  );
}

/**
 * The opening sentences of the session's last model response. Refetched once
 * per finished turn; a running turn keeps showing the previous response.
 */
function useLastResponsePreview(conversation: Conversation): string | undefined {
  // Keep the reply already shown when a refetch fails or finds none.
  const lastShownRef = useRef<string | null>(null);
  // Completion can leave updated_at untouched (whole-second timestamps), so
  // the running flag keys the refetch that picks up the turn's final reply.
  const running = conversation.status === "running";
  const { data } = useQuery({
    queryKey: ["kanban-last-response", conversation.id, conversation.updated_at, running],
    queryFn: async () => (await fetchPreviousAssistantMessage(conversation.id)) ?? null,
    staleTime: Infinity,
    placeholderData: keepPreviousData,
  });
  // Retain only what this card observed: a late response for a superseded key
  // reaches the cache but never this observer's data, so it can neither be
  // displayed nor kept as the fallback.
  useEffect(() => {
    if (data !== undefined && data !== null) lastShownRef.current = data;
  }, [data]);
  const retained = data ?? lastShownRef.current;
  return retained ? leadingSentences(retained, RESPONSE_PREVIEW_SENTENCES) : undefined;
}

export function KanbanCardBody({
  card,
  hideAwaitingTag = false,
  reserveCornerAction = false,
  reserveMenu,
  className,
}: {
  card: KanbanCard;
  /** Drops the "Needs response" tag where the lane title already says it. */
  hideAwaitingTag?: boolean;
  /** Keeps the bottom-right corner clear for a button laid over the card. */
  reserveCornerAction?: boolean;
  /** Makes way at the top-right for the actions menu, while it shows on hover or for good. */
  reserveMenu?: "hover" | "always";
  className?: string;
}) {
  const { conversation, members } = card;
  useMutedProjects();
  const state = withUnreadState(
    getSessionState(conversation),
    showsUnreadFor(conversation, isUnseen(conversation)),
  );
  const nestedCount = members.length - 1;
  const responsePreview = useLastResponsePreview(conversation);
  const show = useOptionalSidebarShow();
  const hostsById = useContext(HostsByIdContext);
  const arrived = useContext(ArrivedIdsContext).has(conversation.id);
  const repo = show.includes("repo") ? sessionRepoName(conversation) : null;
  const branch = useSessionBranch(conversation, show.includes("branch"));
  const environmentLabel = sessionLocationLabel(conversation, hostsById);
  const EnvironmentIcon =
    conversation.host_id && hostsById.get(conversation.host_id)?.sandbox_provider
      ? MonitorCloudIcon
      : LaptopIcon;
  const metaParts: { key: string; icon?: LucideIcon; value: ReactNode }[] = [
    {
      key: "updated",
      value: <SessionUpdatedLabel updatedAt={conversation.updated_at} />,
    },
    {
      key: "harness",
      value: (
        <SessionHarnessIcon conversation={conversation} testId="kanban-card-harness" withFallback />
      ),
    },
    {
      key: "environment",
      value: (
        <Tooltip>
          <TooltipTrigger asChild>
            <span role="img" aria-label={`${environmentLabel} environment`} className="flex">
              <EnvironmentIcon aria-hidden className="size-3.5 shrink-0" />
            </span>
          </TooltipTrigger>
          <TooltipContent>{environmentLabel}</TooltipContent>
        </Tooltip>
      ),
    },
  ];
  if (nestedCount > 0) {
    metaParts.push({ key: "nested", icon: ListChevronsUpDownIcon, value: `${nestedCount} nested` });
  }
  if (card.familyHeadLabel !== undefined) {
    metaParts.push({
      key: "family-head",
      icon: CornerDownRightIcon,
      value: (
        <span title={`Nested in ${card.familyHeadLabel}`}>
          <span className="sr-only">Nested in </span>
          {card.familyHeadLabel}
        </span>
      ),
    });
  }
  const attentionLabel = nestedAttentionLabel(card);
  if (attentionLabel !== null) {
    metaParts.push({
      key: "nested-attention",
      value: (
        <span title={card.attentionMembers.map(conversationDisplayLabel).join(", ")}>
          {attentionLabel}
        </span>
      ),
    });
  }
  if (repo !== null) metaParts.push({ key: "repo", icon: FolderGit2Icon, value: repo });
  if (branch !== null) metaParts.push({ key: "branch", icon: GitBranchIcon, value: branch });
  return (
    <div
      className={cn(
        "flex flex-col gap-1.5 rounded-xl border border-border bg-card p-3 text-ui text-foreground shadow-[0_3px_5px_-3px_rgb(var(--ui-shadow-neutral-rgb)/0.1),0_6px_20px_-14px_rgb(var(--ui-shadow-neutral-rgb)/0.12)] transition-[color,background-color,box-shadow] duration-700",
        arrived && "border-primary/60 ring-2 ring-primary/20",
        className,
      )}
    >
      <div
        className={cn(
          "flex min-w-0 items-start gap-2",
          reserveMenu === "hover" &&
            "group-hover/card:pr-6 group-has-[[data-card-menu][data-state=open]]/card:pr-6",
          reserveMenu === "always" && "pr-6",
        )}
      >
        <span className="min-w-0 flex-1 truncate font-medium">
          {conversationDisplayLabel(conversation)}
        </span>
        {state && !(hideAwaitingTag && state.kind === "awaiting") && (
          <span
            className={cn(
              "flex shrink-0",
              reserveMenu === "hover" &&
                "group-hover/card:hidden group-has-[[data-card-menu][data-state=open]]/card:hidden",
            )}
          >
            <SessionStateBadge state={state} />
          </span>
        )}
      </div>
      {/* Always two lines tall, so every card keeps one shape. */}
      <div className="h-[2lh] text-sm text-muted-foreground">
        {responsePreview && (
          <p data-testid="kanban-card-response" className="line-clamp-2">
            {responsePreview}
          </p>
        )}
      </div>
      <div
        data-testid="kanban-card-metadata"
        className={cn(
          "mt-0.5 flex min-w-0 flex-wrap items-center gap-x-1.5 gap-y-0.5 text-sm text-muted-foreground",
          reserveCornerAction && "min-h-4 pr-7",
        )}
      >
        {metaParts.map(({ key, icon: Icon, value }, index) => (
          <Fragment key={key}>
            {index > 0 && key !== "environment" && <span aria-hidden>·</span>}
            <span
              data-testid={key === "harness" ? undefined : `kanban-card-${key}`}
              className="flex max-w-full min-w-0 items-center gap-1"
            >
              {Icon && <Icon aria-hidden className="size-3.5 shrink-0" />}
              <span className="truncate">{value}</span>
            </span>
          </Fragment>
        ))}
      </div>
    </div>
  );
}
