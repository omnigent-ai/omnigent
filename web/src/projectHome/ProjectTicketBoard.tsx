import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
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
import {
  CircleAlertIcon,
  ChevronDownIcon,
  ChevronLeftIcon,
  ChevronRightIcon,
  MessageSquareIcon,
  PlusIcon,
  XIcon,
} from "lucide-react";
import { RunningDot } from "@/components/RunningDot";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Spinner } from "@/components/ui/spinner";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { useIsPhoneViewport } from "@/hooks/useIsPhoneViewport";
import { usePinnedValue } from "@/hooks/usePinnedValue";
import { useNow } from "@/hooks/useNow";
import { Link, useSearchParams } from "@/lib/routing";
import { absoluteTime, relativeTime } from "@/lib/relativeTime";
import { getCurrentUserId } from "@/lib/identity";
import { isCancelledStage, type ProjectTicket, type TicketStage } from "@/lib/projectTicketsApi";
import { PersonAvatar, personLabel, personTitle, RequesterName } from "./TicketActor";
import {
  boardLanes,
  laneStartsOpen,
  ticketLane,
  useBoardGrouping,
  type BoardGrouping,
} from "./boardGrouping";
import { BoardGroupMenu } from "./BoardGroupMenu";
import { markdownPlainText } from "@/lib/markdownPlainText";
import { cn } from "@/lib/utils";
import {
  InstantTooltip,
  shownLoadError,
  TicketError,
  TicketLabels,
  TicketLoadError,
} from "./TicketControls";
import { TicketApprovalBadge } from "./TicketApprovals";
import { TicketShipBlocker } from "./TicketShipBlocker";
import { TicketNumberLabel } from "./TicketNumber";
import { TicketStageBadge } from "./TicketStageAppearance";
import { TicketAgentIcons, TicketAgentIconsSpace } from "./TicketAgentIcons";
import { OttoDoneMark, TidePoolScene } from "@/components/TidePool";
import { usePlayfulTouches } from "@/lib/playfulTouchesPreferences";
import { TicketBoardRequesterFilter, useBoardRequesterFilter } from "./TicketBoardRequesterFilter";
import { type BoardCardFilter, matchesCardFilter, NEEDS_INPUT_PARAM } from "./boardCardFilter";
import { STALLED_PARAM } from "./ticketStall";
import { cardMark, TicketCardMark } from "./TicketCardStatus";
import { ticketPanelSearch } from "./projectHomeNavigation";
import { usePhoneLaneStore } from "./phoneLaneStore";
import { collapsedLanes, useContentWidth, useLanePreferences } from "./boardLaneLayout";
import {
  useRelatedTickets,
  useTicketActions,
  useTicketLifecycleEnabled,
  useTicketProject,
  useTickets,
  useTicketStages,
  useTicketSelection,
} from "./useProjectTickets";

const NO_TICKET_FILTER: string[] = [];
const NOT_NEW = () => false;
const TICKET_CARD_SURFACE_CLASS =
  "flex min-w-0 flex-col gap-2 rounded-xl border border-border bg-card p-3 text-ui text-foreground shadow-[0_2px_4px_-3px_rgb(var(--ui-shadow-neutral-rgb)/0.1),0_4px_14px_-11px_rgb(var(--ui-shadow-neutral-rgb)/0.1)]";
const LANE_DIVIDER_CLASS =
  "before:pointer-events-none before:absolute before:inset-y-0 before:-left-2 before:w-px before:bg-border-weak first:before:hidden";
const LANE_STAGE_BADGE_CLASS = "h-6 rounded-md px-2.5";

// Whether a card is new since the viewer last opened the board (see useNewTicketsOnOpen).
const NewTicketContext = createContext<(ticket: ProjectTicket) => boolean>(NOT_NEW);

export function ProjectTicketBoard({
  projectName,
  selectedTicketId,
  overlayClearance,
  ticketIds = NO_TICKET_FILTER,
  isNewTicket = NOT_NEW,
  requesterFilterInHeader = false,
  cardFilter = null,
}: {
  /** Lanes show only their cards that need input, or only their stalled ones. */
  cardFilter?: BoardCardFilter | null;
  /** The page shows the All tickets / Yours filter in its tab row, so the board doesn't. */
  requesterFilterInHeader?: boolean;
  projectName: string;
  selectedTicketId: string | null;
  overlayClearance?: string;
  ticketIds?: string[];
  isNewTicket?: (ticket: ProjectTicket) => boolean;
}) {
  const { projectId, projects } = useTicketProject(projectName);
  if (projects.isLoading) return <Spinner className="m-6" aria-label="Loading project" />;
  if (projects.error)
    return (
      <div className="px-4 pt-3">
        <TicketLoadError error={projects.error} />
      </div>
    );
  return (
    <NewTicketContext.Provider value={isNewTicket}>
      <TicketBoard
        key={`${projectId}:${ticketIds.join(",")}`}
        projectId={projectId}
        projectName={projectName}
        selectedTicketId={selectedTicketId}
        overlayClearance={overlayClearance}
        ticketIds={ticketIds}
        requesterFilterInHeader={requesterFilterInHeader}
        cardFilter={ticketIds.length === 0 ? cardFilter : null}
      />
    </NewTicketContext.Provider>
  );
}

function TicketBoard({
  projectId,
  projectName,
  selectedTicketId,
  overlayClearance,
  ticketIds,
  requesterFilterInHeader,
  cardFilter,
}: {
  projectId: string | null;
  projectName: string;
  selectedTicketId: string | null;
  overlayClearance?: string;
  ticketIds: string[];
  requesterFilterInHeader: boolean;
  cardFilter: BoardCardFilter | null;
}) {
  const [search] = useSearchParams();
  const [selectionLimit, setSelectionLimit] = useState(25);
  const selected = useTicketSelection(projectId, ticketIds.slice(0, selectionLimit));
  // A restart keeps the tickets already shown; another failure drops them.
  const selectionErrors = selected.map((query) =>
    shownLoadError(query.error, query.data !== undefined),
  );
  const selectedTickets = selected.flatMap((query, index) =>
    query.data && !selectionErrors[index] ? [query.data] : [],
  );
  const selectionPending = selected.some((query) => query.isPending);
  const unfilteredSearch = new URLSearchParams(search);
  unfilteredSearch.delete("tickets");
  unfilteredSearch.delete(NEEDS_INPUT_PARAM);
  unfilteredSearch.delete(STALLED_PARAM);
  const [mine, setMine] = useBoardRequesterFilter(projectId);
  const [grouping, setGrouping] = useBoardGrouping(projectId);
  // A picked set of tickets shows as plain columns; lanes group the whole board.
  const groupedBy = grouping !== "none" && ticketIds.length === 0 ? grouping : null;
  const [dragged, setDragged] = useState<ProjectTicket | null>(null);
  const [hoveredId, setHoveredId] = useState<string | null>(null);
  const [focusedId, setFocusedId] = useState<string | null>(null);
  const lifecycle = useTicketLifecycleEnabled();
  const configuration = useTicketStages(projectId);
  // Each lane reports how many tickets it holds, from the query it already runs; a project
  // whose lanes are all empty gets the first-job welcome. No extra request.
  const [laneCounts, setLaneCounts] = useState<Record<string, number | null>>({});
  const reportLaneCount = useCallback(
    (stageId: string, count: number | null) =>
      setLaneCounts((current) =>
        current[stageId] === count ? current : { ...current, [stageId]: count },
      ),
    [],
  );
  // Phones show one lane at a time, picked from tabs that carry each lane's shown count.
  const isPhone = useIsPhoneViewport();
  const [shownCounts, setShownCounts] = useState<Record<string, string>>({});
  const reportShownCount = useCallback(
    (stageId: string, count: string) =>
      setShownCounts((current) =>
        current[stageId] === count ? current : { ...current, [stageId]: count },
      ),
    [],
  );
  const laneKey = projectId ? `tickets:${projectId}` : null;
  const chosenLane = usePhoneLaneStore((state) => (laneKey ? state.lanes[laneKey] : null)) ?? null;
  const setLane = usePhoneLaneStore((state) => state.setLane);
  const setChosenLane = (stageId: string) => {
    if (laneKey) setLane(laneKey, stageId);
  };
  const stageIds = configuration.data?.stages.map((stage) => stage.id) ?? [];
  const projectEmpty = stageIds.length > 0 && stageIds.every((id) => laneCounts[id] === 0);
  const stages = configuration.data?.stages ?? [];
  // Until every lane has a count, the first stage; then the first lane with tickets, kept
  // even if it empties later so the view doesn't jump until the user picks a tab.
  const allCounted = stageIds.length > 0 && stageIds.every((id) => id in shownCounts);
  const autoLane = usePinnedValue(
    allCounted ? (stageIds.find((id) => parseInt(shownCounts[id], 10) > 0) ?? null) : null,
    projectId,
  );
  const phoneLane =
    (chosenLane !== null && stageIds.includes(chosenLane) ? chosenLane : null) ??
    (autoLane !== null && stageIds.includes(autoLane) ? autoLane : null) ??
    configuration.data?.initial_stage_id ??
    stageIds[0];
  const boardRef = useRef<HTMLDivElement>(null);
  const boardWidth = useContentWidth(boardRef);
  const [lanePreferences, setLaneCollapsed] = useLanePreferences(projectId);
  const collapsed = collapsedLanes(
    stages,
    lanePreferences,
    configuration.data?.initial_stage_id,
    boardWidth,
  );
  // Several end stages fold into one Finished strip while all of them are folded. A drag
  // shows each one again, so a card can be dropped into a particular end stage.
  const endStages = stages.filter((stage) => stage.is_complete);
  const filteredIntoEnd =
    ticketIds.length > 0 &&
    selectedTickets.some((ticket) => endStages.some((stage) => stage.id === ticket.stage_id));
  const finishedFolded =
    !isPhone &&
    dragged === null &&
    endStages.length > 1 &&
    !filteredIntoEnd &&
    endStages.every((stage) => collapsed.has(stage.id));
  // An end lane folds and opens with the others, as one Finished group.
  const setStageCollapsed = (stage: TicketStage, next: boolean) => {
    if (stage.is_complete && endStages.length > 1) {
      for (const end of endStages) setLaneCollapsed(end.id, next);
    } else {
      setLaneCollapsed(stage.id, next);
    }
  };
  const related = useRelatedTickets(projectId, lifecycle ? (hoveredId ?? focusedId) : null);
  const { hasNextPage, isFetching, isError, fetchNextPage } = related;
  const relatedIds = new Set(
    related.data?.pages.flatMap((page) => page.data.map((ticket) => ticket.id)),
  );
  useEffect(() => {
    if (hasNextPage && !isFetching && !isError) void fetchNextPage();
  }, [hasNextPage, isFetching, isError, fetchNextPage]);
  const dragEnded = useRef(0);
  const { update } = useTicketActions(projectId ?? "");
  const sensors = useSensors(
    useSensor(MouseSensor, { activationConstraint: { distance: 5 } }),
    useSensor(TouchSensor, { activationConstraint: { delay: 250, tolerance: 8 } }),
  );
  return (
    <div className="flex min-h-0 min-w-0 flex-1 flex-col">
      {ticketIds.length > 0 && (
        <div className="flex shrink-0 items-center gap-2 px-4 pb-3 text-sm text-muted-foreground">
          <span>
            {ticketIds.length} {ticketIds.length === 1 ? "ticket" : "tickets"}
          </span>
          <Button asChild variant="ghost" size="icon-xs">
            <Link to={`?${unfilteredSearch}`} aria-label="Clear ticket filter">
              <XIcon />
            </Link>
          </Button>
          {selectionPending && (
            <Spinner aria-label="Loading selected tickets" className="size-3.5" />
          )}
          <TicketError error={selectionErrors.find(Boolean) ?? null} />
          {selectionLimit < ticketIds.length && (
            <Button
              variant="ghost"
              size="sm"
              onClick={() => setSelectionLimit((limit) => limit + 25)}
            >
              Load more
            </Button>
          )}
        </div>
      )}
      {ticketIds.length === 0 && !requesterFilterInHeader && (
        <div className="flex shrink-0 items-center gap-2 px-4 pb-2">
          <TicketBoardRequesterFilter mine={mine} onChange={setMine} />
          <BoardGroupMenu projectId={projectId} grouping={grouping} onChange={setGrouping} />
        </div>
      )}
      {(update.error || shownLoadError(configuration.error, configuration.data !== undefined)) && (
        <div className="flex shrink-0 flex-col gap-2 px-4 pt-3 pb-2">
          <TicketLoadError error={update.error} action />
          <TicketLoadError
            error={configuration.error}
            hasData={configuration.data !== undefined}
            onRetry={() => void configuration.refetch()}
          />
        </div>
      )}
      {configuration.isPending && <Spinner className="m-6" aria-label="Loading stages" />}
      <DndContext
        sensors={sensors}
        onDragStart={({ active }) => setDragged(active.data.current?.ticket ?? null)}
        onDragCancel={() => {
          setDragged(null);
          dragEnded.current = Date.now();
        }}
        onDragEnd={({ over }) => {
          const ticket = dragged;
          setDragged(null);
          dragEnded.current = Date.now();
          // A lane cell names its stage in its data; a column is the stage itself.
          const overStage = over?.data.current?.stageId ?? over?.id;
          const stage = stages.find((candidate) => candidate.id === overStage);
          if (!ticket || !stage || ticket.stage_id === stage.id) return;
          update.reset();
          update.mutate({ id: ticket.id, changes: { stage_id: stage.id } });
        }}
      >
        {isPhone && stages.length > 0 && (
          <PhoneLaneTabs
            stages={stages}
            lane={phoneLane}
            counts={shownCounts}
            onLaneChange={setChosenLane}
          />
        )}
        {groupedBy ? (
          <GroupedTicketBoard
            projectId={projectId}
            stages={stages}
            grouping={groupedBy}
            mine={mine}
            cardFilter={cardFilter}
            phoneStageId={isPhone ? phoneLane : undefined}
            onShownCountChange={isPhone ? reportShownCount : undefined}
            // The board's own collapsed columns; width doesn't collapse them here, since
            // the lanes scroll sideways and a collapsed column takes its tickets out of them.
            collapsedStageIds={collapsedLanes(
              stages,
              lanePreferences,
              configuration.data?.initial_stage_id,
              null,
            )}
            onCollapsedChange={setLaneCollapsed}
            selectedTicketId={selectedTicketId}
            dragging={dragged !== null}
            disabled={update.isPending}
            suppressClick={() => Date.now() - dragEnded.current < 250}
            relatedIds={relatedIds}
            onHover={setHoveredId}
            onFocus={setFocusedId}
            overlayClearance={overlayClearance}
          />
        ) : (
          <div
            ref={boardRef}
            role="region"
            aria-label={`${projectName} ticket board`}
            data-testid="project-ticket-board"
            className="mb-3 flex min-h-0 flex-1 gap-4 rounded-xl overflow-x-auto px-[calc(0.5rem-1px)] pb-4"
          >
            {stages.map((stage) => (
              <TicketColumn
                key={stage.id}
                stage={stage}
                initial={stage.id === configuration.data?.initial_stage_id}
                collapsedByLayout={!isPhone && collapsed.has(stage.id)}
                inFinishedStrip={finishedFolded && stage.is_complete}
                phone={isPhone ? { shown: stage.id === phoneLane } : undefined}
                onShownCountChange={isPhone || stage.is_complete ? reportShownCount : undefined}
                onCollapsedChange={(next) => setStageCollapsed(stage, next)}
                projectId={projectId}
                selectedTicketId={selectedTicketId}
                dragging={dragged !== null}
                disabled={update.isPending}
                overlayClearance={overlayClearance}
                suppressClick={() => Date.now() - dragEnded.current < 250}
                relatedIds={relatedIds}
                onHover={setHoveredId}
                onFocus={setFocusedId}
                filteredTickets={
                  ticketIds.length
                    ? selectedTickets.filter((ticket) => ticket.stage_id === stage.id)
                    : undefined
                }
                selectionPending={selectionPending}
                mine={mine}
                cardFilter={cardFilter}
                projectEmpty={projectEmpty}
                onCountChange={reportLaneCount}
              />
            ))}
            {finishedFolded && (
              <FinishedStrip
                stages={endStages}
                counts={shownCounts}
                onExpand={() => {
                  for (const end of endStages) setLaneCollapsed(end.id, false);
                }}
              />
            )}
          </div>
        )}
        <DragOverlay dropAnimation={null}>
          {dragged && (
            <div className="relative">
              <div className={TICKET_CARD_SURFACE_CLASS}>
                <TicketCardContent ticket={dragged} />
              </div>
              <TicketCardCorner ticket={dragged} nowMs={Date.now()} />
            </div>
          )}
        </DragOverlay>
      </DndContext>
    </div>
  );
}

/** What one stage's ticket query has loaded, for the grouped board. */
interface StageLoad {
  tickets: ProjectTicket[] | null;
  /** The server's total for the stage, when it reports one. */
  total: number | null;
  hasNextPage: boolean;
  loadingMore: boolean;
  error: Error | null;
  loadMore: () => void;
  retry: () => void;
}

/** Runs one stage's ticket query (shared with the column view's) and reports what it holds. */
function StageTicketsLoader({
  projectId,
  stage,
  mine,
  onLoad,
}: {
  projectId: string | null;
  stage: TicketStage;
  mine: boolean;
  onLoad: (stageId: string, load: StageLoad) => void;
}) {
  const query = useTickets(projectId, stage.id, true, mine);
  const { data, hasNextPage, isFetchingNextPage, error, fetchNextPage, refetch } = query;
  const tickets = useMemo(() => data?.pages.flatMap((page) => page.data) ?? null, [data]);
  const total = data?.pages[0]?.total ?? null;
  useEffect(
    () =>
      onLoad(stage.id, {
        tickets,
        total,
        hasNextPage,
        loadingMore: isFetchingNextPage,
        error,
        loadMore: () => void fetchNextPage(),
        retry: () => void refetch(),
      }),
    [
      onLoad,
      stage.id,
      tickets,
      total,
      hasNextPage,
      isFetchingNextPage,
      error,
      fetchNextPage,
      refetch,
    ],
  );
  return null;
}

/**
 * Swim lanes: one row per owner, assignee or kind, across the stage columns. Lanes cover
 * the tickets loaded so far; each stage keeps its own "Load more".
 */
function GroupedTicketBoard({
  projectId,
  stages,
  grouping,
  mine,
  cardFilter,
  phoneStageId,
  onShownCountChange,
  collapsedStageIds,
  onCollapsedChange,
  selectedTicketId,
  dragging,
  disabled,
  suppressClick,
  relatedIds,
  onHover,
  onFocus,
  overlayClearance,
}: {
  projectId: string | null;
  stages: TicketStage[];
  grouping: Exclude<BoardGrouping, "none">;
  mine: boolean;
  cardFilter: BoardCardFilter | null;
  /** Phones show one stage, picked from the lane tabs. */
  phoneStageId?: string;
  onShownCountChange?: (stageId: string, count: string) => void;
  /** Columns shown as narrow strips, as on the ungrouped board. */
  collapsedStageIds: ReadonlySet<string>;
  onCollapsedChange: (stageId: string, collapsed: boolean) => void;
  selectedTicketId: string | null;
  dragging: boolean;
  disabled: boolean;
  suppressClick: () => boolean;
  relatedIds: Set<string>;
  onHover: (id: string | null) => void;
  onFocus: (id: string | null) => void;
  overlayClearance?: string;
}) {
  const now = useNow().getTime();
  const viewerId = getCurrentUserId();
  const [loads, setLoads] = useState<Record<string, StageLoad>>({});
  const reportLoad = useCallback((stageId: string, load: StageLoad) => {
    setLoads((current) => ({ ...current, [stageId]: load }));
  }, []);
  // A lane opened or closed by hand; otherwise lanes past the limit start collapsed.
  const [openedByHand, setOpenedByHand] = useState<Record<string, boolean>>({});
  const shownStages = phoneStageId ? stages.filter((stage) => stage.id === phoneStageId) : stages;
  const stageTickets = (stageId: string) => {
    const tickets = loads[stageId]?.tickets ?? [];
    return cardFilter
      ? tickets.filter((ticket) => matchesCardFilter(ticket, cardFilter, now, viewerId))
      : tickets;
  };
  const stageCount = (stage: TicketStage) => {
    const load = loads[stage.id];
    if (!load?.tickets) return null;
    if (!cardFilter && !mine && load.total !== null) return String(load.total);
    return `${stageTickets(stage.id).length}${load.hasNextPage && !cardFilter ? "+" : ""}`;
  };
  useEffect(() => {
    if (!onShownCountChange) return;
    for (const stage of stages) {
      const count = stageCount(stage);
      if (count !== null) onShownCountChange(stage.id, count);
    }
  });
  // Lanes form from the open columns only, so finished work in a collapsed column doesn't
  // add a lane for everyone who ever owned something.
  const isStrip = (stage: TicketStage) => !phoneStageId && collapsedStageIds.has(stage.id);
  const openStages = shownStages.filter((stage) => !isStrip(stage));
  const stripStages = shownStages.filter(isStrip);
  const lanes = boardLanes(
    openStages.flatMap((stage) => stageTickets(stage.id)),
    grouping,
    viewerId,
  );
  const laneKeys = new Set(lanes.map((lane) => lane.key));
  // How many of each lane's tickets sit in each collapsed column, and the lanes found only there.
  const stripCounts = new Map<string, Map<string, number>>();
  const stripOnlyLanes = new Set<string>();
  for (const stage of stripStages) {
    const counts = new Map<string, number>();
    for (const ticket of stageTickets(stage.id)) {
      const key = ticketLane(ticket, grouping, viewerId).key;
      counts.set(key, (counts.get(key) ?? 0) + 1);
      if (!laneKeys.has(key)) stripOnlyLanes.add(key);
    }
    stripCounts.set(stage.id, counts);
  }
  const pending = stages.some(
    (stage) => loads[stage.id]?.tickets == null && !loads[stage.id]?.error,
  );
  // Lanes cover what has loaded; "+" says a stage still has more, as its header does.
  const moreToLoad = openStages.some((stage) => loads[stage.id]?.hasNextPage);
  const columns = {
    gridTemplateColumns: shownStages
      .map((stage) => (isStrip(stage) ? "3rem" : "minmax(13rem, 1fr)"))
      .join(" "),
  };
  return (
    <div
      data-testid="ticket-board-lanes"
      className="mb-3 min-h-0 flex-1 rounded-xl overflow-auto px-[calc(0.5rem-1px)] pb-4"
      style={{ paddingBottom: overlayClearance }}
    >
      {stages.map((stage) => (
        <StageTicketsLoader
          key={stage.id}
          projectId={projectId}
          stage={stage}
          mine={mine}
          onLoad={reportLoad}
        />
      ))}
      <div className="flex min-w-fit flex-col gap-2">
        <div
          // Opaque and above the cards, whose corner icons stack within their own card. Its top
          // padding is here, not on the scroller, so no card shows above it while scrolled.
          data-testid="ticket-board-lane-header"
          className="sticky top-0 z-20 grid items-center gap-4 bg-background pb-1"
          style={columns}
        >
          {shownStages.map((stage) =>
            isStrip(stage) ? (
              // One row like the other headers; each lane's cell shows the column's name.
              <h2
                key={stage.id}
                className="flex items-center justify-center gap-0.5 py-0.5 text-sm font-medium text-muted-foreground"
              >
                <span className="sr-only">{stage.name}</span>
                <Button
                  variant="ghost"
                  size="icon"
                  className="size-7"
                  aria-label={`Expand ${stage.name}`}
                  title={`Expand ${stage.name}`}
                  onClick={() => onCollapsedChange(stage.id, false)}
                >
                  <ChevronLeftIcon />
                </Button>
                <span className="tabular-nums">{stageCount(stage)}</span>
              </h2>
            ) : (
              <h2
                key={stage.id}
                className={cn(
                  "group/stage relative flex items-center justify-between px-2 pt-3 pb-3 text-sm font-medium text-muted-foreground",
                  LANE_DIVIDER_CLASS,
                  phoneStageId && "sr-only",
                )}
              >
                <TicketStageBadge
                  stage={stage}
                  showInstructionsOnHover
                  className={LANE_STAGE_BADGE_CLASS}
                />
                <span className="flex h-6 items-center gap-1 tabular-nums">
                  {stageCount(stage)}
                  {!phoneStageId && (
                    <Button
                      variant="ghost"
                      size="icon"
                      className={cn(
                        "size-6",
                        !stage.is_complete &&
                          "opacity-0 group-hover/stage:opacity-100 focus-visible:opacity-100",
                      )}
                      aria-label={`Collapse ${stage.name}`}
                      title={`Collapse ${stage.name}`}
                      onClick={() => onCollapsedChange(stage.id, true)}
                    >
                      <ChevronRightIcon />
                    </Button>
                  )}
                </span>
              </h2>
            ),
          )}
        </div>
        {shownStages.map((stage) => (
          <TicketLoadError
            key={stage.id}
            error={loads[stage.id]?.error ?? null}
            hasData={loads[stage.id]?.tickets != null}
            onRetry={() => loads[stage.id]?.retry()}
          />
        ))}
        {pending && lanes.length === 0 && (
          <Spinner aria-label="Loading tickets" className="mx-auto my-4" />
        )}
        {!pending && lanes.length === 0 && stripOnlyLanes.size === 0 && (
          <p className="px-2 py-4 text-sm text-muted-foreground">No tickets</p>
        )}
        {lanes.map((lane, index) => {
          const open = openedByHand[lane.key] ?? laneStartsOpen(lane, index);
          return (
            <section
              key={lane.key}
              aria-label={`${lane.label} lane`}
              data-testid="ticket-board-lane"
              className="border-b border-border-weak"
            >
              <h3 className="sticky left-0 w-fit">
                <button
                  type="button"
                  aria-expanded={open}
                  onClick={() => setOpenedByHand((current) => ({ ...current, [lane.key]: !open }))}
                  className="flex items-center gap-2 rounded-lg px-3 py-2 text-sm font-semibold outline-none focus-visible:ring-2 focus-visible:ring-ring"
                >
                  {open ? (
                    <ChevronDownIcon className="size-4 text-muted-foreground" aria-hidden />
                  ) : (
                    <ChevronRightIcon className="size-4 text-muted-foreground" aria-hidden />
                  )}
                  {lane.userId && (
                    <PersonAvatar userId={lane.userId} className="size-5 text-[9px]" />
                  )}
                  <span className={cn(lane.empty && "text-muted-foreground")}>{lane.label}</span>
                  <span className="font-normal text-muted-foreground tabular-nums">
                    {lane.tickets.length}
                    {moreToLoad && "+"}
                  </span>
                </button>
              </h3>
              {open && (
                <div className="grid gap-4 px-2 pb-2" style={columns}>
                  {shownStages.map((stage) =>
                    isStrip(stage) ? (
                      <LaneStripCell
                        key={stage.id}
                        laneKey={lane.key}
                        stage={stage}
                        count={stripCounts.get(stage.id)?.get(lane.key) ?? 0}
                        dragging={dragging}
                        disabled={disabled}
                      />
                    ) : (
                      <LaneCell
                        key={stage.id}
                        laneKey={lane.key}
                        stage={stage}
                        tickets={lane.tickets.filter((ticket) => ticket.stage_id === stage.id)}
                        dragging={dragging}
                        disabled={disabled}
                        selectedTicketId={selectedTicketId}
                        suppressClick={suppressClick}
                        relatedIds={relatedIds}
                        onHover={onHover}
                        onFocus={onFocus}
                      />
                    ),
                  )}
                </div>
              )}
            </section>
          );
        })}
        {!pending && stripOnlyLanes.size > 0 && (
          <p
            data-testid="ticket-board-strip-only-lanes"
            className="sticky left-0 w-fit px-3 py-2 text-sm text-muted-foreground"
          >
            {stripOnlyLanes.size === 1
              ? "1 more lane has tickets"
              : `${stripOnlyLanes.size} more lanes have tickets`}{" "}
            only in {stripStages.length === 1 ? stripStages[0]!.name : "collapsed columns"}.
          </p>
        )}
        {moreToLoad && (
          <div className="grid gap-4" style={columns}>
            {shownStages.map((stage) =>
              !isStrip(stage) && loads[stage.id]?.hasNextPage ? (
                <Button
                  key={stage.id}
                  variant="ghost"
                  loading={loads[stage.id]?.loadingMore}
                  onClick={() => loads[stage.id]?.loadMore()}
                >
                  Load more in {stage.name}
                </Button>
              ) : (
                <span key={stage.id} />
              ),
            )}
          </div>
        )}
      </div>
    </div>
  );
}

/** Several folded end stages as one strip: the total, with each stage's count in its label. */
function FinishedStrip({
  stages,
  counts,
  onExpand,
}: {
  stages: readonly TicketStage[];
  /** Each end stage's shown count, such as "3" or "50+", once its lane has loaded. */
  counts: Readonly<Record<string, string>>;
  onExpand: () => void;
}) {
  const shown = stages.map((stage) => counts[stage.id]);
  const loaded = shown.every((count) => count !== undefined);
  const total = shown.reduce((sum, count) => sum + (parseInt(count ?? "0", 10) || 0), 0);
  const more = shown.some((count) => count?.endsWith("+"));
  const split = stages.map((stage, index) => `${shown[index] ?? "…"} ${stage.name}`).join(", ");
  const label = `Finished: ${split}`;
  return (
    <section
      aria-label="Finished"
      data-testid="finished-stages-strip"
      className={cn(
        "relative flex w-12 shrink-0 flex-col items-center gap-3 rounded-xl border border-transparent py-2",
        LANE_DIVIDER_CLASS,
      )}
    >
      <Button
        variant="ghost"
        size="icon"
        aria-label={`Expand finished stages. ${label}`}
        title={label}
        onClick={onExpand}
      >
        <ChevronLeftIcon />
      </Button>
      <span
        className="text-sm font-medium text-muted-foreground tabular-nums"
        title={label}
        data-testid="finished-stages-count"
      >
        {loaded ? `${total}${more ? "+" : ""}` : "…"}
      </span>
      <button
        type="button"
        onClick={onExpand}
        title={label}
        className="text-sm font-medium text-muted-foreground [writing-mode:vertical-rl]"
      >
        Finished
      </button>
    </section>
  );
}

/** A lane's slot in a collapsed column: how many of its tickets are there; a drop target too. */
function LaneStripCell({
  laneKey,
  stage,
  count,
  dragging,
  disabled,
}: {
  laneKey: string;
  stage: TicketStage;
  count: number;
  dragging: boolean;
  disabled: boolean;
}) {
  const { setNodeRef, isOver } = useDroppable({
    id: `lane:${laneKey}:${stage.id}`,
    data: { stageId: stage.id },
    disabled,
  });
  return (
    <div
      ref={setNodeRef}
      aria-label={`${stage.name}: ${count} ${count === 1 ? "ticket" : "tickets"}`}
      className={cn(
        "flex min-h-12 flex-col items-center gap-2 rounded-xl border border-transparent pt-2 text-sm text-muted-foreground tabular-nums transition-colors",
        dragging && "border-dashed border-muted-foreground/50",
        dragging && isOver && "border-primary bg-primary/10",
      )}
    >
      {count > 0 && <span>{count}</span>}
      <span aria-hidden className="text-xs [writing-mode:vertical-rl]">
        {stage.name}
      </span>
    </div>
  );
}

/** One lane's cards in one stage; dropping a card here moves it to that stage. */
function LaneCell({
  laneKey,
  stage,
  tickets,
  dragging,
  disabled,
  selectedTicketId,
  suppressClick,
  relatedIds,
  onHover,
  onFocus,
}: {
  laneKey: string;
  stage: TicketStage;
  tickets: ProjectTicket[];
  dragging: boolean;
  disabled: boolean;
  selectedTicketId: string | null;
  suppressClick: () => boolean;
  relatedIds: Set<string>;
  onHover: (id: string | null) => void;
  onFocus: (id: string | null) => void;
}) {
  const { setNodeRef, isOver } = useDroppable({
    id: `lane:${laneKey}:${stage.id}`,
    data: { stageId: stage.id },
    disabled,
  });
  return (
    <div
      ref={setNodeRef}
      aria-label={stage.name}
      className={cn(
        "relative flex min-h-12 min-w-0 flex-col gap-3 rounded-xl border border-transparent p-0.5 transition-colors",
        LANE_DIVIDER_CLASS,
        tickets.length === 0 && "border-dashed border-muted-foreground/25",
        dragging && "border-dashed border-muted-foreground/50",
        dragging && isOver && "border-primary bg-primary/10",
      )}
    >
      {tickets.map((ticket) => (
        <TicketCard
          key={ticket.id}
          ticket={ticket}
          selected={ticket.id === selectedTicketId}
          disabled={disabled}
          suppressClick={suppressClick}
          related={relatedIds.has(ticket.id)}
          onHover={onHover}
          onFocus={onFocus}
          delivered={stage.is_complete && !isCancelledStage(stage)}
        />
      ))}
    </div>
  );
}

// Keeps the selected tab clear of the strip's edge when scrolled into view.
const LANE_TAB_EDGE_PX = 16;

/** The phone board's stage switcher: one underline tab per stage, with its count. */
function PhoneLaneTabs({
  stages,
  lane,
  counts,
  onLaneChange,
}: {
  stages: TicketStage[];
  lane: string | undefined;
  counts: Record<string, string>;
  onLaneChange: (lane: string) => void;
}) {
  const stripRef = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const strip = stripRef.current;
    const tab = strip?.querySelector<HTMLElement>('[role="tab"][data-state="active"]');
    if (!strip || !tab) return;
    const stripBox = strip.getBoundingClientRect();
    const tabBox = tab.getBoundingClientRect();
    if (tabBox.left < stripBox.left) {
      strip.scrollLeft -= stripBox.left - tabBox.left + LANE_TAB_EDGE_PX;
    } else if (tabBox.right > stripBox.right) {
      strip.scrollLeft += tabBox.right - stripBox.right + LANE_TAB_EDGE_PX;
    }
  }, [lane]);
  return (
    <Tabs value={lane} onValueChange={onLaneChange} className="shrink-0 gap-0">
      <div
        ref={stripRef}
        className="no-scrollbar mx-4 mb-3 shrink-0 overflow-x-auto overflow-y-hidden border-b border-border"
      >
        <TabsList
          variant="line"
          aria-label="Stages"
          className="h-10 w-max min-w-full justify-start gap-3.5 rounded-none p-0"
        >
          {stages.map((stage) => (
            <TabsTrigger
              key={stage.id}
              value={stage.id}
              data-testid={`ticket-lane-tab-${stage.id}`}
              className="h-full flex-none gap-1 rounded-none border-0 border-b-2 border-transparent px-0 after:hidden focus-visible:border-foreground focus-visible:ring-0 focus-visible:outline-none data-[state=active]:border-foreground data-[state=active]:text-foreground dark:data-[state=active]:text-foreground"
            >
              {stage.name}
              {counts[stage.id] !== undefined && (
                <Badge className="border-transparent bg-muted text-muted-foreground tabular-nums">
                  {counts[stage.id]}
                </Badge>
              )}
            </TabsTrigger>
          ))}
        </TabsList>
      </div>
    </Tabs>
  );
}

function TicketColumn({
  projectId,
  stage,
  initial,
  collapsedByLayout,
  inFinishedStrip = false,
  onCollapsedChange,
  selectedTicketId,
  dragging,
  disabled,
  suppressClick,
  overlayClearance,
  relatedIds,
  onHover,
  onFocus,
  filteredTickets,
  selectionPending,
  mine,
  cardFilter,
  projectEmpty = false,
  onCountChange,
  phone,
  onShownCountChange,
}: {
  projectId: string | null;
  stage: TicketStage;
  initial: boolean;
  /** Collapsed to a strip, by the person's choice or because the board ran out of width. */
  collapsedByLayout: boolean;
  /** Folded into the shared Finished strip, so this lane draws no strip of its own. */
  inFinishedStrip?: boolean;
  onCollapsedChange: (collapsed: boolean) => void;
  selectedTicketId: string | null;
  dragging: boolean;
  disabled: boolean;
  suppressClick: () => boolean;
  overlayClearance?: string;
  relatedIds: Set<string>;
  onHover: (id: string | null) => void;
  onFocus: (id: string | null) => void;
  filteredTickets?: ProjectTicket[];
  selectionPending: boolean;
  /** Only the viewer's tickets. */
  mine: boolean;
  /** Only the lane's cards that need input, or only its stalled ones, among those loaded. */
  cardFilter: BoardCardFilter | null;
  /** The project has no tickets at all. */
  projectEmpty?: boolean;
  /** This lane's ticket count, or null while unknown or filtered. */
  onCountChange?: (stageId: string, count: number | null) => void;
  /** Phones: one lane fills the board, named by its tab; the others stay loaded but hidden. */
  phone?: { shown: boolean };
  /** The count the lane shows, once loaded; phones put it on the lane's tab. */
  onShownCountChange?: (stageId: string, count: string) => void;
}) {
  const [search] = useSearchParams();
  const playful = usePlayfulTouches();
  const now = useNow();
  const query = useTickets(projectId, stage.id, filteredTickets === undefined, mine);
  const loaded = filteredTickets ?? query.data?.pages.flatMap((page) => page.data) ?? [];
  const tickets = cardFilter
    ? loaded.filter((ticket) =>
        matchesCardFilter(ticket, cardFilter, now.getTime(), getCurrentUserId()),
      )
    : loaded;
  const hasNextPage = filteredTickets === undefined && !cardFilter && query.hasNextPage;
  const laneCount =
    filteredTickets !== undefined || mine || cardFilter || query.data === undefined
      ? null
      : (query.data.pages[0]?.total ?? (hasNextPage ? null : tickets.length));
  useEffect(() => onCountChange?.(stage.id, laneCount), [onCountChange, stage.id, laneCount]);
  // The server's total for the lane; older servers only report what has loaded, plus "+".
  const total =
    filteredTickets === undefined && !cardFilter ? query.data?.pages[0]?.total : undefined;
  const count = total ?? `${tickets.length}${hasNextPage ? "+" : ""}`;
  const countKnown = filteredTickets !== undefined || query.data !== undefined;
  useEffect(() => {
    if (countKnown) onShownCountChange?.(stage.id, String(count));
  }, [onShownCountChange, stage.id, count, countKnown]);
  const { setNodeRef, isOver } = useDroppable({ id: stage.id, disabled });
  // A filtered board opens every lane that has a match.
  const collapsed = collapsedByLayout && !filteredTickets?.length;
  const toggleCollapsed = () => onCollapsedChange(!collapsed);
  const loadError =
    filteredTickets === undefined && query.isError
      ? shownLoadError(query.error, query.data !== undefined)
      : null;
  if (collapsed && inFinishedStrip) return null;
  if (collapsed) {
    return (
      <section
        ref={setNodeRef}
        aria-label={stage.name}
        className={cn(
          "relative flex w-12 shrink-0 flex-col items-center gap-3 rounded-xl border border-transparent py-2 transition-colors",
          LANE_DIVIDER_CLASS,
          dragging && "border-dashed border-muted-foreground/50",
          dragging && isOver && "border-primary bg-primary/10",
        )}
      >
        <Button
          variant="ghost"
          size="icon"
          aria-label={`Expand ${stage.name}`}
          title={`Expand ${stage.name}`}
          onClick={toggleCollapsed}
        >
          <ChevronLeftIcon />
        </Button>
        {loadError ? (
          // A count would make a failed load look like an empty column, so show the error.
          <Button
            variant="ghost"
            size="icon"
            className="text-destructive hover:text-destructive"
            aria-label={`Couldn't load ${stage.name} tickets: ${loadError.message}. Try again`}
            title={`Couldn't load tickets: ${loadError.message}. Click to try again.`}
            loading={query.isFetching}
            onClick={() => void query.refetch()}
          >
            <CircleAlertIcon />
          </Button>
        ) : (
          <span className="text-sm font-medium text-muted-foreground tabular-nums">{count}</span>
        )}
        <button
          type="button"
          onClick={toggleCollapsed}
          className="text-sm font-medium text-muted-foreground [writing-mode:vertical-rl]"
        >
          {stage.name}
        </button>
      </section>
    );
  }
  return (
    <section
      ref={setNodeRef}
      aria-label={stage.name}
      hidden={phone !== undefined && !phone.shown}
      className={cn(
        "group/lane relative flex min-w-52 flex-1 basis-0 flex-col rounded-xl border border-transparent px-2 pt-3 transition-colors",
        !phone && LANE_DIVIDER_CLASS,
        dragging && "border-dashed border-muted-foreground/50",
        dragging && isOver && "border-primary bg-primary/10",
        phone && !phone.shown && "hidden",
      )}
    >
      <h2
        className={cn(
          "flex shrink-0 items-center justify-between text-sm font-medium text-muted-foreground",
          phone && "sr-only",
        )}
      >
        <TicketStageBadge
          stage={stage}
          showInstructionsOnHover
          className={LANE_STAGE_BADGE_CLASS}
        />
        {/* Pinned to the badge's height so a complete stage's collapse button can't lower its row. */}
        <span className="flex h-6 items-center gap-1 tabular-nums">
          {count}
          {!filteredTickets && !phone && (
            <Button
              variant="ghost"
              size="icon"
              className={cn(
                "size-6",
                !stage.is_complete &&
                  "opacity-0 group-hover/lane:opacity-100 focus-visible:opacity-100",
              )}
              aria-label={`Collapse ${stage.name}`}
              title={`Collapse ${stage.name}`}
              onClick={toggleCollapsed}
            >
              <ChevronRightIcon />
            </Button>
          )}
        </span>
      </h2>
      {!phone && <div aria-hidden className="my-1.5 shrink-0" />}
      <div
        className="-mx-2 flex min-h-0 flex-1 flex-col gap-3 overflow-x-hidden overflow-y-auto px-2 pt-0.5 pb-2"
        style={{ paddingBottom: overlayClearance }}
      >
        {projectId && filteredTickets === undefined && query.isPending ? (
          <Spinner aria-label="Loading tickets" className="mx-auto my-4" />
        ) : null}
        <TicketLoadError
          error={filteredTickets === undefined ? query.error : null}
          hasData={query.data !== undefined}
          onRetry={() => void query.refetch()}
        />
        {tickets.map((ticket) => (
          <TicketCard
            key={ticket.id}
            ticket={ticket}
            selected={ticket.id === selectedTicketId}
            disabled={disabled}
            suppressClick={suppressClick}
            related={relatedIds.has(ticket.id)}
            onHover={onHover}
            onFocus={onFocus}
            delivered={stage.is_complete && !isCancelledStage(stage)}
          />
        ))}
        {!selectionPending &&
          (filteredTickets !== undefined ||
            (!loadError && (!projectId || query.data !== undefined))) &&
          tickets.length === 0 &&
          (playful && initial && projectEmpty && filteredTickets === undefined && !mine ? (
            <NewProjectWelcome />
          ) : (
            <p className="px-2 py-4 text-sm text-muted-foreground">
              {playful ? emptyLaneLine(stage, initial) : "No tickets"}
            </p>
          ))}
        {hasNextPage && (
          <Button
            variant="ghost"
            loading={query.isFetchingNextPage}
            onClick={() => void query.fetchNextPage()}
          >
            Load more
          </Button>
        )}
        {initial && (
          <Button variant="ghost" asChild className="justify-start text-muted-foreground">
            <Link to={ticketPanelSearch("new", search)}>
              <PlusIcon />
              New ticket
            </Link>
          </Button>
        )}
      </div>
    </section>
  );
}

function TicketCard({
  ticket,
  selected,
  disabled,
  suppressClick,
  related,
  onHover,
  onFocus,
  delivered = false,
}: {
  ticket: ProjectTicket;
  selected: boolean;
  disabled: boolean;
  suppressClick: () => boolean;
  related: boolean;
  onHover: (id: string | null) => void;
  onFocus: (id: string | null) => void;
  /** In an end stage that counts as done, not a cancelled one. */
  delivered?: boolean;
}) {
  const [search] = useSearchParams();
  const now = useNow().getTime();
  const { setNodeRef, listeners, attributes, isDragging } = useDraggable({
    id: ticket.id,
    data: { ticket },
    disabled,
  });
  return (
    // Its own stacking context, so the corner icons can't paint over the sticky lane headers.
    <div className={cn("relative isolate", isDragging && "opacity-40")}>
      <Link
        ref={setNodeRef}
        {...attributes}
        {...listeners}
        role="link"
        to={ticketPanelSearch(ticket.id, search)}
        aria-label={`Open ticket: ${ticket.title}`}
        data-related-highlight={related || undefined}
        onMouseEnter={() => onHover(ticket.id)}
        onMouseLeave={() => onHover(null)}
        onFocus={() => onFocus(ticket.id)}
        onBlur={() => onFocus(null)}
        onClick={(event) => {
          if (suppressClick()) event.preventDefault();
        }}
        className={cn(
          TICKET_CARD_SURFACE_CLASS,
          "text-left outline-none transition-colors hover:border-primary/70 hover:bg-primary/5 hover:ring-2 hover:ring-primary/20 focus-visible:bg-primary/5 focus-visible:ring-2 focus-visible:ring-ring",
          related && "border-muted-foreground/50",
          selected && "border-primary ring-1 ring-primary/20",
        )}
      >
        <TicketCardContent ticket={ticket} delivered={delivered} />
      </Link>
      {/* Over the card, outside the link, so each mark stays its own control. */}
      <TicketCardCorner ticket={ticket} nowMs={now} />
    </div>
  );
}

/** The card's own controls, over it: its mark after the number, its agents in the footer. */
function TicketCardCorner({ ticket, nowMs }: { ticket: ProjectTicket; nowMs: number }) {
  return (
    <>
      {cardMark(ticket, nowMs, getCurrentUserId()) && (
        // Over the card's first line: an unseen copy of the number places the mark after it,
        // on the room the line holds, and lets clicks on the number through to the card.
        <div className="pointer-events-none absolute top-[13px] left-[13px] z-10 flex items-center gap-2">
          <TicketNumberLabel number={ticket.number} className="invisible text-sm" />
          <span className="pointer-events-auto flex">
            <TicketCardMark ticket={ticket} nowMs={nowMs} />
          </span>
        </div>
      )}
      {/* The agent orbs sit just left of the comment count; an unseen copy holds its place.
          Inset 13px like the mark, to clear the card's 1px border. */}
      <div className="pointer-events-none absolute right-[13px] bottom-[13px] z-10 flex items-center gap-2">
        <TicketAgentIcons
          ticket={ticket}
          className="pointer-events-auto pointer-coarse:pointer-events-none"
        />
        <TicketCommentCount ticket={ticket} spacer />
      </div>
    </>
  );
}

function TicketCardContent({
  ticket,
  delivered = false,
}: {
  ticket: ProjectTicket;
  delivered?: boolean;
}) {
  const now = useNow();
  const playful = usePlayfulTouches();
  const showDone = playful && delivered && isRecentlyFinishedForViewer(ticket, now.getTime());
  const isNew = useContext(NewTicketContext)(ticket);
  // The mark after the number says what the ticket needs; a planned wait keeps its label.
  const cardLabels = ticket.labels.filter((label) => label.key !== "needs-human");
  const hasMark = cardMark(ticket, now.getTime(), getCurrentUserId()) !== null;
  return (
    <>
      <div className="flex items-start gap-2">
        <div className="min-w-0 flex-1">
          <div className="mb-0.5 flex items-center gap-2">
            <TicketNumberLabel number={ticket.number} className="text-sm" />
            {/* Room for the mark drawn over this line. */}
            {hasMark && <span aria-hidden className="size-6 shrink-0" />}
          </div>
          <h3 className="line-clamp-2 text-ui leading-snug font-medium wrap-anywhere">
            {ticket.title}
          </h3>
        </div>
        {isNew && (
          <span
            data-testid="ticket-new"
            title="New since you last opened this board"
            className="mt-0.5 shrink-0 rounded-full bg-primary-cta px-1.5 text-xs leading-5 font-semibold text-primary-cta-foreground"
          >
            New
          </span>
        )}
        <TicketRunningMark ticket={ticket} nowMs={now.getTime()} />
      </div>
      <TicketShipBlocker projectId={ticket.project_id} ticketId={ticket.id} variant="card" />
      <TicketApprovalBadge ticket={ticket} />
      {cardLabels.length > 0 && (
        <TicketLabels labels={cardLabels} compact waitingOn={ticket.waiting_on} />
      )}
      <TicketStatusLine ticket={ticket} />
      <div className="flex items-center justify-between gap-2 text-sm text-muted-foreground">
        {/* One line at any width: the requester truncates first. */}
        <div className="flex min-w-0 items-center gap-2">
          <time
            className="shrink-0 whitespace-nowrap"
            dateTime={new Date(ticket.updated_at * 1000).toISOString()}
            title={`Updated ${absoluteTime(ticket.updated_at * 1000)}`}
          >
            {relativeTime(ticket.updated_at * 1000, now.getTime())}
          </time>
          <TicketRequester ticket={ticket} />
        </div>
        <div className="flex shrink-0 items-center gap-2">
          {showDone && <OttoDoneMark />}
          {/* Room for the agent orbs drawn over this corner, left of the comment count. */}
          <TicketAgentIconsSpace ticket={ticket} />
          <TicketCommentCount ticket={ticket} />
        </div>
      </div>
    </>
  );
}

/**
 * The card's second line. While an ask is open it shows the question the ticket waits on,
 * so a later note doesn't bury it. Otherwise the newest comment for the human, so a later
 * move or label edit doesn't hide it; without one (older servers, or one past the server's
 * scan), the last update shows unless it is an event line.
 */
function TicketStatusLine({ ticket }: { ticket: ProjectTicket }) {
  const question = ticket.waiting_on?.question?.trim();
  if (question) {
    return <TicketOpenQuestion question={question} raisedAt={ticket.waiting_on?.raised_at} />;
  }
  const comment = ticket.latest_comment;
  const source =
    comment?.text ||
    (ticket.latest_update && !isSystemUpdate(ticket.latest_update, ticket.comment_count)
      ? ticket.latest_update
      : null);
  // Strip Markdown marks from the single-line preview.
  const text = source ? markdownPlainText(source) : null;
  if (!text) return null;
  const author = comment
    ? comment.by_person && comment.user_id
      ? personLabel(comment.user_id, getCurrentUserId())
      : "an agent"
    : null;
  return (
    <p
      data-testid="ticket-status-line"
      title={
        comment
          ? `Latest comment${author ? ` by ${author}` : ""}, ${absoluteTime(comment.created_at * 1000)}`
          : undefined
      }
      className="line-clamp-1 text-sm leading-relaxed text-muted-foreground wrap-anywhere"
    >
      {text}
    </p>
  );
}

function TicketOpenQuestion({
  question,
  raisedAt,
}: {
  question: string;
  raisedAt?: number | null;
}) {
  const text = markdownPlainText(question);
  if (!text) return null;
  return (
    <p
      data-testid="ticket-status-line"
      data-open-question=""
      title={raisedAt ? `Open question, asked ${absoluteTime(raisedAt * 1000)}` : "Open question"}
      className="line-clamp-1 text-sm leading-relaxed text-muted-foreground wrap-anywhere"
    >
      {text}
    </p>
  );
}

/**
 * The spinner in the card's top corner while an agent runs on the ticket. Hovering or
 * focusing it says who and for how long: "Platform Engineer · working 12m", else "Running".
 */
function TicketRunningMark({ ticket, nowMs }: { ticket: ProjectTicket; nowMs: number }) {
  if (ticket.has_running_agents !== true) return null;
  const working = ticket.working;
  const elapsed = working?.since != null ? workingFor(nowMs / 1000 - working.since) : "";
  const label = working
    ? `${working.name || "An agent"} · working${elapsed && ` ${elapsed}`}`
    : "Running";
  return (
    <InstantTooltip
      content={
        <span className="flex flex-col gap-0.5">
          <span className="font-medium">{label}</span>
          {working?.since != null && (
            <span className="text-muted-foreground">
              Since {absoluteTime(working.since * 1000)}
            </span>
          )}
        </span>
      }
    >
      <span
        role="img"
        tabIndex={0}
        aria-label={label}
        data-testid="ticket-running"
        className="mt-0.5 shrink-0 rounded-full outline-none focus-visible:ring-2 focus-visible:ring-ring"
      >
        <RunningDot />
      </span>
    </InstantTooltip>
  );
}

/** "12m", "1h 5m"; empty under a minute. */
export function workingFor(seconds: number): string {
  const minutes = Math.floor(seconds / 60);
  if (minutes < 1) return "";
  if (minutes < 60) return `${minutes}m`;
  return `${Math.floor(minutes / 60)}h ${minutes % 60}m`;
}

/**
 * Whose ticket it is, when not the viewer's: its owner, which is its requester (a shared
 * member or an outside PR author) until someone hands it on.
 */
function TicketRequester({ ticket }: { ticket: ProjectTicket }) {
  const viewer = getCurrentUserId();
  const owner = ticket.owner_id ?? ticket.requested_by;
  if (!owner || owner === viewer) return null;
  // An outside author or project has no initials, so it keeps its short label.
  if (owner.startsWith("github:") || owner.startsWith("project:"))
    return (
      <span className="flex min-w-0 items-center" data-testid="ticket-requester">
        <RequesterName requestedBy={owner} viewer={viewer} />
      </span>
    );
  // A person shows as their initials, named at once on hover or focus.
  const name = `Owner: ${personTitle(owner)}`;
  return (
    <InstantTooltip content={name}>
      <span
        role="img"
        tabIndex={0}
        aria-label={name}
        className="flex shrink-0 items-center rounded-full outline-none focus-visible:ring-2 focus-visible:ring-ring"
        data-testid="ticket-requester"
      >
        <PersonAvatar userId={owner} className="size-5 text-[9px]" />
      </span>
    </InstantTooltip>
  );
}

/** How long a finished ticket you asked for keeps Otto's Done mark. */
export const DONE_MARK_MS = 24 * 60 * 60 * 1000;

/** A ticket the viewer asked for that reached the completed stage within the last day. */
export function isRecentlyFinishedForViewer(ticket: ProjectTicket, nowMs: number): boolean {
  const viewer = getCurrentUserId();
  if (!viewer || ticket.requested_by !== viewer) return false;
  return nowMs - ticket.updated_at * 1000 < DONE_MARK_MS;
}

/** A neutral line for an empty lane; it says where the lane sits, never that work is late. */
export function emptyLaneLine(stage: TicketStage, initial: boolean): string {
  if (stage.is_complete) return "Nothing finished yet.";
  if (initial) return "Nothing new right now.";
  return `Nothing in ${stage.name} right now.`;
}

function NewProjectWelcome() {
  return (
    <div
      className="flex flex-col items-center gap-2 px-2 pt-4 pb-2 text-center"
      data-testid="new-project-welcome"
    >
      <TidePoolScene className="w-44" />
      <p className="font-semibold text-foreground">Your factory is ready</p>
      <p className="max-w-56 text-sm text-muted-foreground">
        Describe the first job, and the factory takes it from there.
      </p>
    </div>
  );
}

/**
 * Event lines the server records for moves, label edits and links. The lane already shows
 * the stage, so a card keeps its last real update rather than repeating them.
 */
const SYSTEM_UPDATE = /^(Updated the ticket|Moved to .+|Related to .+|Unlinked .+)$/;

export function isSystemUpdate(update: string, commentCount: number): boolean {
  // A comment replaces the creation line, so with comments it can only be a comment's text.
  if (update === "Created the ticket") return commentCount === 0;
  return SYSTEM_UPDATE.test(update);
}

/**
 * The comment count, in the accent with a dot when some are new to the viewer since they
 * last opened the ticket (like the sidebar Inbox badge).
 */
/** A spacer copy keeps the count's width with nothing to read or hover. */
function TicketCommentCount({
  ticket,
  spacer = false,
}: {
  ticket: ProjectTicket;
  spacer?: boolean;
}) {
  const total = ticket.comment_count;
  const fresh = Math.min(ticket.new_comment_count ?? 0, total);
  if (total === 0) return null;
  const label =
    fresh > 0
      ? `${total} ${total === 1 ? "comment" : "comments"}, ${fresh} new`
      : `${total} ${total === 1 ? "comment" : "comments"}`;
  // Long threads show "99+"; hovering still gives the exact count.
  const capped = total > 99;
  return (
    <span
      data-testid={fresh > 0 && !spacer ? "ticket-new-activity" : undefined}
      title={
        spacer
          ? undefined
          : capped
            ? label
            : fresh > 0
              ? `${fresh} new since you last opened this ticket`
              : undefined
      }
      aria-label={spacer ? undefined : label}
      aria-hidden={spacer || undefined}
      className={cn(
        // One step below the caption size, following the Appearance setting (`text-xs` is an alias).
        "flex shrink-0 items-center gap-1 text-[length:calc(var(--text-sm)-1px)] tabular-nums",
        fresh > 0 && "font-semibold text-brand-accent",
        spacer && "invisible",
      )}
    >
      <span className="relative">
        <MessageSquareIcon aria-hidden className="size-3.5" />
        {fresh > 0 && (
          <span
            aria-hidden
            className="absolute -top-0.5 -right-0.5 size-1.5 rounded-full bg-brand-accent ring-2 ring-card"
          />
        )}
      </span>
      {capped ? "99+" : total}
    </span>
  );
}
