// A project's sessions as cards in the sidebar's Status columns. Columns follow
// live status; dragging a card between Unread and Done marks it read or unread.

import {
  createContext,
  Fragment,
  useCallback,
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
  CheckIcon,
  CircleAlertIcon,
  CornerDownRightIcon,
  FolderGit2Icon,
  FolderIcon,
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
import { usePendingApprovalItems } from "@/components/approvals/pendingApprovals";
import { SessionStateBadge } from "@/components/SessionStateBadge";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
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
import { useHasBeenVisible } from "@/hooks/useHasBeenVisible";
import { useHosts, type Host } from "@/hooks/useHosts";
import { getSessionState, withUnreadState } from "@/hooks/useSessionState";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { useOptionalLoadedConversations, useOptionalSidebarShow } from "@/hooks/useSidebarData";
import {
  isConversationUnseen,
  markConversationRead,
  markConversationUnread,
  useUnseenTick,
} from "@/hooks/useUnseenConversations";
import { useViewerId } from "@/hooks/useViewerId";
import { approvalActionSummary } from "@/lib/approvalSubject";
import { askUserQuestionPayloadOf } from "@/lib/askUserQuestion";
import { isSingleUserMode } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { fetchPreviousAssistantMessage, leadingSentences } from "@/lib/lastAssistantText";
import { useProjectKanbanNestedCardsPreference } from "@/lib/projectKanbanPreferences";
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
  kanbanDropAction,
  nestedAttentionLabel,
  projectBoardRows,
  takeArrivals,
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

// What cards need from their board; the Overview's also show their project and what they ask.
const CardOptionsContext = createContext<{
  overview: boolean;
  projectNameOf: (conversation: Conversation) => string | null;
}>({ overview: false, projectNameOf: () => null });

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

/** Marks every unread session on the card read, so it leaves Unread. */
function markCardRead(card: KanbanCard) {
  for (const member of card.members) {
    if (isUnseen(member)) markConversationRead(member.id, member.updated_at);
  }
}

function markCardUnread(card: KanbanCard) {
  markConversationUnread(card.conversation.id, card.conversation.updated_at);
}

function columnOf(row: Conversation): StatusBucket {
  return statusBucket(row, showsUnreadFor(row, isUnseen(row)), hasSessionDraft(row.id));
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
  const { data: projects } = useProjects();
  const projectId = useProjectNameResolution(projectName, projects)?.id ?? null;
  const query = useProjectSessions(projectName, true);
  const loaded = useOptionalLoadedConversations();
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
  const projectNameOf = useCallback(() => projectName, [projectName]);
  return (
    <KanbanBoard
      rows={rows}
      label={`${projectName} kanban board`}
      status={query.isPending ? "pending" : query.isError ? "error" : "ready"}
      loadErrorLabel="Couldn’t load this project’s sessions."
      onRetry={() => void query.refetch()}
      paging={query}
      searchQuery={searchQuery}
      projectNameOf={projectNameOf}
      quickViewHref={quickViewHref}
      selectedSessionId={selectedSessionId}
      onCloseQuickView={onCloseQuickView}
      overlayClearance={overlayClearance}
    />
  );
}

/**
 * The status board over `rows`: lanes, cards, drag between Unread and Done, and Load more. A
 * project's board and the Overview share it; `overview` turns on the cross-project extras.
 */
export function KanbanBoard({
  rows,
  label,
  status,
  loadErrorLabel,
  onRetry,
  paging,
  searchQuery = "",
  projectNameOf,
  overview = false,
  quickViewHref,
  selectedSessionId = null,
  onCloseQuickView,
  overlayClearance,
}: {
  rows: readonly Conversation[];
  /** The board's accessible name. */
  label: string;
  status: "pending" | "error" | "ready";
  loadErrorLabel: string;
  onRetry: () => void;
  paging: { hasNextPage: boolean; isFetchingNextPage: boolean; fetchNextPage: () => unknown };
  /** Shows only cards with a session whose title or id contains it. */
  searchQuery?: string;
  /** The name of the project a session is filed in. */
  projectNameOf: (conversation: Conversation) => string | null;
  /** The board spans projects: cards name theirs, and lanes are ordered for catching up. */
  overview?: boolean;
  /** Where each card's quick-view button links; without it, cards have none. */
  quickViewHref?: (conversationId: string) => string;
  /** The session open in quick view, marked on its card. */
  selectedSessionId?: string | null;
  /** Closes quick view, e.g. when its session is deleted or archived from its card. */
  onCloseQuickView?: () => void;
  /** Room below each lane's last card, so it can scroll clear of an overlay such as the composer. */
  overlayClearance?: string;
}) {
  const isMobile = useIsMobileViewport();
  // Read marks, drafts and project mutes live outside the query cache; re-render when they change.
  useUnseenTick();
  useSessionDraftIds();
  useMutedProjects();
  const nestedCards = useProjectKanbanNestedCardsPreference();
  const columns = kanbanColumns(rows, columnOf, {
    nestedCards,
    overview,
    // A search shows each run that matches, not the newest one in its place.
    groupRuns: overview && searchQuery.trim() === "",
  });
  const arrivedIds = useArrivedIds(rows, status === "ready");
  const { data: hosts } = useHosts({ includeSandbox: true });
  const hostsById = useMemo(
    () => new Map((hosts ?? []).map((host) => [host.host_id, host] as const)),
    [hosts],
  );
  const cardOptions = useMemo(() => ({ overview, projectNameOf }), [overview, projectNameOf]);

  const [dragged, setDragged] = useState<KanbanCard | null>(null);
  const dragEndedAt = useRef(Number.NEGATIVE_INFINITY);
  const sensors = useSensors(
    useSensor(MouseSensor, { activationConstraint: { distance: 5 } }),
    useSensor(TouchSensor, { activationConstraint: { delay: 250, tolerance: 8 } }),
  );

  if (status === "pending") {
    return (
      <div className="flex flex-1 justify-center py-10">
        <Spinner className="size-5 text-muted-foreground" aria-label="Loading sessions" />
      </div>
    );
  }
  if (status === "error") {
    return (
      <div role="alert" className="flex flex-1 flex-col items-center gap-3 p-6">
        <p className="text-muted-foreground">{loadErrorLabel}</p>
        <Button variant="outline" size="sm" onClick={onRetry}>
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
      column={column}
      cards={visibleCards.get(column)!}
      emptyLabel={searchQuery.trim() ? "No matching sessions" : "No sessions"}
      dropAllowed={dragged !== null && kanbanDropAction(dragged, column) !== null}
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
        <CardOptionsContext.Provider value={cardOptions}>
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
              const action = kanbanDropAction(card, target);
              if (action === "mark_read") markCardRead(card);
              else if (action === "mark_unread") markCardUnread(card);
            }}
          >
            <div className="flex min-h-0 min-w-0 flex-1 flex-col">
              <div
                role="region"
                aria-label={label}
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
                    initialLane={overview ? "Needs attention" : undefined}
                  />
                ) : (
                  KANBAN_COLUMNS.map((column) => renderColumn(column))
                )}
              </div>
              {paging.hasNextPage && (
                <div className="flex shrink-0 justify-center pb-4">
                  <Button
                    variant="outline"
                    size="sm"
                    disabled={paging.isFetchingNextPage}
                    onClick={() => void paging.fetchNextPage()}
                  >
                    {paging.isFetchingNextPage ? "Loading…" : "Load more sessions"}
                  </Button>
                </div>
              )}
            </div>
            <DragOverlay dropAnimation={null}>
              {dragged && <KanbanCardBody card={dragged} className="w-64 rotate-1 shadow-xl" />}
            </DragOverlay>
          </DndContext>
        </CardOptionsContext.Provider>
      </ArrivedIdsContext.Provider>
    </HostsByIdContext.Provider>
  );
}

/** Phones show one lane at a time, picked from highlighted tabs; opens on the first lane with cards. */
export function KanbanLaneTabs({
  cardCounts,
  renderLane,
  initialLane,
}: {
  cardCounts: ReadonlyMap<StatusBucket, number>;
  renderLane: (column: StatusBucket) => ReactNode;
  /** Opens on this lane, even while it has no cards. */
  initialLane?: StatusBucket;
}) {
  const [lane, setLane] = useState<StatusBucket>(
    () =>
      initialLane ??
      KANBAN_COLUMNS.find((column) => (cardCounts.get(column) ?? 0) > 0) ??
      KANBAN_COLUMNS[0],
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
  hideAwaitingTag,
  suppressClick,
  quickViewHref,
  selected,
  onCloseQuickView,
}: {
  card: KanbanCard;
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
  alwaysShown,
  onLeave,
}: {
  card: KanbanCard;
  /** Shows the trigger without waiting for the card's hover. */
  alwaysShown: boolean;
  /** Called right before the session is deleted, archived, or left. */
  onLeave?: () => void;
}) {
  const { conversation } = card;
  const viewerId = useViewerId();
  const serverInfo = useServerInfo();
  const projectName = useContext(CardOptionsContext).projectNameOf(conversation);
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
 * The opening sentences of the session's last model response. Refetched once
 * per finished turn; a running turn keeps showing the previous response.
 */
function useLastResponsePreview(conversation: Conversation, wanted: boolean): string | undefined {
  // Keep the reply already shown when a refetch fails or finds none.
  const lastShownRef = useRef<string | null>(null);
  // Completion can leave updated_at untouched (whole-second timestamps), so
  // the running flag keys the refetch that picks up the turn's final reply.
  const running = conversation.status === "running";
  const { data } = useQuery({
    queryKey: ["kanban-last-response", conversation.id, conversation.updated_at, running],
    queryFn: async () => (await fetchPreviousAssistantMessage(conversation.id)) ?? null,
    enabled: wanted,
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

/** What the card's sessions ask the viewer: the newest prompt, numbered when several wait. */
function WaitingPromptText({ members }: { members: Conversation[] }) {
  const { items } = usePendingApprovalItems(members);
  if (items.length === 0) return null;
  const { elicitation } = items[0];
  const text =
    askUserQuestionPayloadOf(elicitation)?.questions[0]?.question ??
    approvalActionSummary(elicitation) ??
    elicitation.message;
  return (
    <p data-testid="kanban-card-prompt" className="line-clamp-2">
      {items.length > 1 && `1 of ${items.length}: `}
      {text.replaceAll("**", "")}
    </p>
  );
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
  const { overview, projectNameOf } = useContext(CardOptionsContext);
  useMutedProjects();
  const state = withUnreadState(
    getSessionState(conversation),
    showsUnreadFor(conversation, isUnseen(conversation)),
  );
  const nestedCount = members.length - 1;
  // The Overview can hold hundreds of cards, so each reads its details once it's on screen.
  const [bodyRef, seen] = useHasBeenVisible<HTMLDivElement>(overview);
  const showsPrompt = overview && members.some((row) => (row.pending_elicitations_count ?? 0) > 0);
  const responsePreview = useLastResponsePreview(conversation, seen && !showsPrompt);
  const projectName = overview ? projectNameOf(conversation) : null;
  const show = useOptionalSidebarShow();
  const hostsById = useContext(HostsByIdContext);
  const arrived = useContext(ArrivedIdsContext).has(conversation.id);
  const repo = show.includes("repo") ? sessionRepoName(conversation) : null;
  const branch = useSessionBranch(conversation, seen && show.includes("branch"));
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
  if (card.runCount !== undefined) {
    metaParts.push({ key: "runs", value: `${card.runCount} runs` });
  } else if (nestedCount > 0) {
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
  if (projectName) metaParts.push({ key: "project", icon: FolderIcon, value: projectName });
  if (repo !== null) metaParts.push({ key: "repo", icon: FolderGit2Icon, value: repo });
  if (branch !== null) metaParts.push({ key: "branch", icon: GitBranchIcon, value: branch });
  return (
    <div
      ref={bodyRef}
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
        {showsPrompt && seen && <WaitingPromptText members={members} />}
        {!showsPrompt && responsePreview && (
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
