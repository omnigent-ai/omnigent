// A Factory project's home: its tickets in the project's stage lanes, with a
// ticket's detail open in a side panel. Filing needs Editor; the server decides.

import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type ComponentProps,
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
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  ChevronsLeftIcon,
  ChevronsLeftRightIcon,
  ChevronsRightIcon,
  ChevronsRightLeftIcon,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import { useDebouncedValue } from "@/hooks/useDebouncedValue";
import { useElementWidth } from "@/hooks/useElementWidth";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { isKeyOwningOverlayOpen, isTextEntry } from "@/lib/hotkeys";
import { Link, useReplaceSearchParams, useSearchParams } from "@/lib/routing";
import { cn } from "@/lib/utils";
import {
  canEditBoard,
  factoryKeys,
  formatTicketCount,
  getFactorySettings,
  getReadState,
  getTicketSummary,
  listTickets,
  searchTickets,
  ticketGroupings,
  updateTicket,
  writeErrorMessage,
  type FactoryStage,
  type StageCount,
  type Ticket,
  type TicketGroup,
} from "@/lib/factoryApi";
import { endStages, stageOutcome } from "@/lib/factoryStages";
import { SessionUpdatedLabel } from "@/shell/sessionRowMeta";
import { FactoryShareButton } from "./FactoryShareDialog";
import { FactoryProjectSpend } from "./FactoryProjectSpend";
import { FactoryProjectInsights } from "./FactoryProjectInsights";
import { StageBadge, StageIcon } from "./FactoryStageAppearance";
import { FactoryTeamButton, teamAccess } from "./FactoryTeamDialog";
import { FactoryTicketGroups, TicketGroupMenu } from "./FactoryTicketGroups";
import { FactoryTicketPanel } from "./FactoryTicketPanel";
import { LaneTabs } from "./LaneTabs";
import { useProjectComposerStore } from "./ProjectHomeHeader";
import { ProjectSessionPanel } from "./ProjectSessionPanel";
import {
  BOARD_PADDING_PX,
  collapsedLanes,
  useLanePreferences,
  usePhoneLane,
} from "./factoryBoardLanes";
import {
  PROJECT_PANEL_CHAT_PARAM,
  PROJECT_PANEL_TICKET_PARAM,
  projectTicketPanelSearch,
} from "./projectHomeNavigation";
import { AmbiguousFactoryProjectError, useFactoryProject } from "./useFactoryProject";

const SEARCH_DEBOUNCE_MS = 250;
const NEEDS_HUMAN_LABEL = "needs-human";

/** One loaded page of a lane: its tickets and which of them the caller hasn't read. */
export interface LanePage {
  tickets: Ticket[];
  unread: string[];
  next_cursor: string | null;
}

function FactoryBoardPlaceholder({
  children,
  composer,
}: {
  children: ReactNode;
  composer?: ReactNode;
}) {
  return (
    <div className="relative flex min-h-0 min-w-0 flex-1">
      {children}
      {composer}
    </div>
  );
}

/** The ticket board for a Factory project; any other project keeps its sessions board. */
export function FactoryProjectGate({
  projectName,
  searchQuery,
  sessionsBoard,
  composer,
  overlayClearance,
}: {
  projectName: string;
  searchQuery: string;
  sessionsBoard: ReactNode;
  composer?: ReactNode;
  overlayClearance?: string;
}) {
  const { projectId, owner, pending, error, retry } = useFactoryProject(projectName);
  if (pending) {
    return (
      <FactoryBoardPlaceholder composer={composer}>
        <div className="flex flex-1 justify-center py-10">
          <Spinner className="size-5 text-muted-foreground" aria-label="Loading project" />
        </div>
      </FactoryBoardPlaceholder>
    );
  }
  if (error) {
    return (
      <FactoryBoardPlaceholder composer={composer}>
        <div role="alert" className="flex flex-1 flex-col items-center gap-3 p-6">
          <p>
            {error instanceof AmbiguousFactoryProjectError
              ? error.message
              : "Couldn’t load this project’s board."}
          </p>
          <Button variant="outline" size="sm" onClick={retry}>
            Try again
          </Button>
        </div>
      </FactoryBoardPlaceholder>
    );
  }
  if (projectId === null) return sessionsBoard;
  return (
    <FactoryProjectHome
      key={projectId}
      owner={owner}
      projectId={projectId}
      projectName={projectName}
      searchQuery={searchQuery}
      composer={composer}
      overlayClearance={overlayClearance}
    />
  );
}

function FactoryProjectHome({
  owner,
  projectId,
  projectName,
  searchQuery,
  composer,
  overlayClearance,
}: {
  owner: boolean;
  projectId: string;
  projectName: string;
  searchQuery: string;
  composer?: ReactNode;
  overlayClearance?: string;
}) {
  const settings = useQuery({
    queryKey: factoryKeys.settings(projectId),
    queryFn: () => getFactorySettings(projectId),
    retry: false,
    staleTime: 30_000,
  });
  const [searchParams] = useSearchParams();
  const replaceSearchParams = useReplaceSearchParams();
  const ticketId = searchParams.get(PROJECT_PANEL_TICKET_PARAM);
  // A role's chat opened from the ticket takes the panel's place; phones open the session.
  const phone = useIsMobileViewport();
  const chatSessionId =
    ticketId !== null && !phone ? searchParams.get(PROJECT_PANEL_CHAT_PARAM) : null;
  const [expansion, setExpansion] = useState({ ticketId, expanded: false });
  // Each newly selected ticket starts restored, including browser-history navigation.
  if (expansion.ticketId !== ticketId) setExpansion({ ticketId, expanded: false });
  const expanded = expansion.ticketId === ticketId && expansion.expanded;
  const composerOpen = Boolean(composer);
  const [previousComposerOpen, setPreviousComposerOpen] = useState(composerOpen);
  if (previousComposerOpen !== composerOpen) {
    setPreviousComposerOpen(composerOpen);
    if (composerOpen) setExpansion((current) => ({ ...current, expanded: false }));
  }
  const boardParams = new URLSearchParams(searchParams);
  boardParams.delete(PROJECT_PANEL_TICKET_PARAM);
  boardParams.delete(PROJECT_PANEL_CHAT_PARAM);
  const boardHref = `?${boardParams}`;
  const closePanel = useCallback(() => {
    const next = new URLSearchParams(searchParams);
    next.delete(PROJECT_PANEL_TICKET_PARAM);
    next.delete(PROJECT_PANEL_CHAT_PARAM);
    replaceSearchParams(next);
  }, [searchParams, replaceSearchParams]);
  // Closing a chat returns focus to the role card that opened it.
  const [chatReturn, setChatReturn] = useState<{ ticketId: string; sessionId: string } | null>(
    null,
  );
  // Only the chat just closed returns focus: not after another ticket, or another chat opens.
  const [shownChat, setShownChat] = useState(chatSessionId);
  if (shownChat !== chatSessionId) {
    setShownChat(chatSessionId);
    if (chatSessionId !== null) setChatReturn(null);
  }
  if (chatReturn !== null && chatReturn.ticketId !== ticketId) setChatReturn(null);
  const clearChatReturn = useCallback(() => setChatReturn(null), []);
  // A closed chat with no card on show (unlinked, or not loaded) returns focus nowhere, so
  // the target goes once the ticket has rendered rather than waiting for a later card.
  useEffect(() => {
    if (chatReturn === null) return;
    const timer = window.setTimeout(() => {
      // No card took focus back (none matched), so the ticket itself does.
      if (document.activeElement === document.body || document.activeElement === null) {
        document.querySelector<HTMLElement>('[data-testid="factory-ticket-panel"]')?.focus();
      }
      clearChatReturn();
    }, 0);
    return () => window.clearTimeout(timer);
  }, [chatReturn, clearChatReturn]);
  const closeChat = useCallback(() => {
    if (ticketId !== null && chatSessionId !== null)
      setChatReturn({ ticketId, sessionId: chatSessionId });
    const next = new URLSearchParams(searchParams);
    next.delete(PROJECT_PANEL_CHAT_PARAM);
    replaceSearchParams(next);
  }, [ticketId, chatSessionId, searchParams, replaceSearchParams]);
  useEffect(() => {
    if (ticketId === null) return;
    function closeOnEscape(event: KeyboardEvent) {
      if (event.key !== "Escape" || event.defaultPrevented || isKeyOwningOverlayOpen()) return;
      // As the sessions board's side panel does, Escape closes a chat from its composer too.
      if (chatSessionId !== null) {
        event.preventDefault();
        closeChat();
      } else if (!(event.target instanceof HTMLElement && isTextEntry(event.target))) {
        event.preventDefault();
        if (expanded) setExpansion({ ticketId, expanded: false });
        else closePanel();
      }
    }
    window.addEventListener("keydown", closeOnEscape);
    return () => window.removeEventListener("keydown", closeOnEscape);
  }, [ticketId, closePanel, closeChat, chatSessionId, expanded]);

  if (settings.isPending) {
    return (
      <FactoryBoardPlaceholder composer={composer}>
        <div className="flex flex-1 justify-center py-10">
          <Spinner className="size-5 text-muted-foreground" aria-label="Loading tickets" />
        </div>
      </FactoryBoardPlaceholder>
    );
  }
  if (settings.isError && settings.data === undefined) {
    return (
      <FactoryBoardPlaceholder composer={composer}>
        <div role="alert" className="flex flex-1 flex-col items-center gap-3 p-6">
          <p className="text-muted-foreground">Couldn’t load this project’s board.</p>
          <Button variant="outline" size="sm" onClick={() => void settings.refetch()}>
            Try again
          </Button>
        </div>
      </FactoryBoardPlaceholder>
    );
  }
  const { stages } = settings.data.stages;
  const level = settings.data.permission_level;
  return (
    <div className="flex min-h-0 min-w-0 flex-1">
      <div
        hidden={expanded}
        className={cn(
          "relative min-h-0 min-w-0 flex-1",
          expanded ? "hidden" : ticketId !== null ? "hidden md:flex" : "flex",
        )}
      >
        <FactoryTicketBoard
          projectId={projectId}
          projectName={projectName}
          stages={stages}
          canEdit={canEditBoard(level)}
          groupings={ticketGroupings(settings.data)}
          groupingsReported={settings.data.ticket_filter_groups !== undefined}
          searchQuery={searchQuery}
          selectedTicketId={ticketId}
          betaViews={
            settings.data.beta_available === true ? (
              <>
                <FactoryProjectSpend projectId={projectId} />
                <FactoryProjectInsights projectId={projectId} />
              </>
            ) : null
          }
          teamButton={
            <FactoryTeamButton
              projectId={projectId}
              projectName={projectName}
              settings={settings.data}
              access={teamAccess(owner, level)}
            />
          }
          shareButton={
            <FactoryShareButton
              projectId={projectId}
              projectName={projectName}
              owner={owner}
              level={level}
            />
          }
          overlayClearance={overlayClearance}
        />
        {composer}
      </div>
      {ticketId !== null && (
        <aside
          aria-label="Ticket"
          data-escape-owner=""
          className={cn(
            "flex min-h-0 min-w-0 flex-col pt-1 pr-4 pb-4 pl-4",
            expanded ? "flex-1" : "w-full shrink-0 md:w-[28rem] md:max-w-[45vw] md:pl-0",
          )}
        >
          {chatSessionId !== null && (
            <ProjectSessionPanel
              key={chatSessionId}
              sessionId={chatSessionId}
              onClose={closeChat}
            />
          )}
          {/* Kept under the chat so its drafts survive, with its activity (and read marks) paused. */}
          <div
            hidden={chatSessionId !== null}
            className={chatSessionId !== null ? undefined : "contents"}
          >
            <FactoryTicketPanel
              key={ticketId}
              projectId={projectId}
              ticketId={ticketId}
              stages={stages}
              canEdit={canEditBoard(level)}
              activityPaused={chatSessionId !== null}
              onClose={closePanel}
              returnFocusSessionId={chatReturn?.ticketId === ticketId ? chatReturn.sessionId : null}
              onFocusReturned={clearChatReturn}
              boardHref={boardHref}
              expanded={expanded}
              onExpandedChange={(next) => {
                if (next) useProjectComposerStore.getState().setOpen(false);
                setExpansion({ ticketId, expanded: next });
              }}
            />
          </div>
        </aside>
      )}
    </div>
  );
}

/** How long after a drop a card's click is ignored, so the drop doesn't also open it. */
const DRAG_CLICK_SUPPRESS_MS = 250;

function FactoryTicketBoard({
  teamButton,
  shareButton,
  betaViews,
  projectId,
  projectName,
  stages,
  canEdit,
  groupings,
  groupingsReported,
  searchQuery,
  selectedTicketId,
  overlayClearance,
}: {
  projectId: string;
  projectName: string;
  stages: FactoryStage[];
  /** Editors move cards between lanes by dragging them. */
  canEdit: boolean;
  teamButton: ReactNode;
  shareButton: ReactNode;
  /** Groupings the server can page exactly; none hides the Group menu. */
  groupings: TicketGroup[];
  /** Whether the settings list the groups; from a server that omits them, nothing is known. */
  groupingsReported: boolean;
  betaViews: ReactNode;
  searchQuery: string;
  selectedTicketId: string | null;
  overlayClearance?: string;
}) {
  const searchTerm = useDebouncedValue(searchQuery.trim(), SEARCH_DEBOUNCE_MS);
  const [chosenGroup, setChosenGroup] = useState<TicketGroup | null>(null);
  // A grouping the server says it no longer offers is dropped, so it doesn't come back by
  // itself; settings without the list (an older replica, say) only hide it meanwhile.
  const offered = chosenGroup !== null && groupings.includes(chosenGroup);
  if (chosenGroup !== null && !offered && groupingsReported) setChosenGroup(null);
  const group = offered ? chosenGroup : null;
  const summary = useQuery({
    queryKey: [...factoryKeys.board(projectId), "summary"],
    queryFn: () => getTicketSummary(projectId),
  });
  const search = useInfiniteQuery({
    queryKey: [...factoryKeys.board(projectId), "search", searchTerm],
    queryFn: ({ pageParam }) => searchTickets(projectId, searchTerm, pageParam),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor,
    enabled: searchTerm !== "",
  });
  const results = (search.data?.pages.flatMap((page) => page.data) ?? []).filter((ticket) =>
    stages.some((stage) => stage.id === ticket.stage_id),
  );
  let searchStatus = `${results.length}${search.hasNextPage ? "+" : ""} matching tickets`;
  if (search.isPending) searchStatus = "Searching…";
  else if (search.isError) searchStatus = "Couldn’t search tickets.";
  const counts = new Map((summary.data?.stages ?? []).map((stage) => [stage.id, stage]));
  // Several end stages fold into one Finished strip; one end stage is an ordinary lane.
  const ends = endStages(stages);
  const [finishedOpen, setFinishedOpen] = useState(false);
  const phone = useIsMobileViewport();
  const [dragged, setDragged] = useState<Ticket | null>(null);
  // A drag shows the end lanes, so a card can be dropped on the one it should finish as.
  const folded = searchTerm === "" && ends.length > 1 && !finishedOpen && dragged === null;
  const shown = folded ? stages.filter((stage) => !ends.includes(stage)) : stages;
  const dragEndedAt = useRef(Number.NEGATIVE_INFINITY);
  const sensors = useSensors(
    useSensor(MouseSensor, { activationConstraint: { distance: 5 } }),
    useSensor(TouchSensor, { activationConstraint: { delay: 250, tolerance: 8 } }),
  );
  const queryClient = useQueryClient();
  // The same stage write as the panel's picker, which stays the keyboard way to move a ticket.
  const move = useMutation({
    mutationFn: ({ ticket, stageId }: { ticket: Ticket; stageId: string }) =>
      updateTicket(projectId, ticket.id, { stage_id: stageId }),
    onSettled: (_result, _error, { ticket }) => {
      void queryClient.invalidateQueries({ queryKey: factoryKeys.board(projectId) });
      void queryClient.invalidateQueries({ queryKey: factoryKeys.ticket(projectId, ticket.id) });
    },
  });
  // Phones show one stage at a time, so there's nowhere to drag a card to.
  const dragEnabled = canEdit && searchTerm === "" && !phone;
  // A move in flight holds further drags, so its result or refusal is the one shown.
  const dragHeld = move.isPending;
  const [preferences, setCollapsed] = useLanePreferences(projectId);
  const laneRow = useRef<HTMLDivElement>(null);
  // The lanes' row, inside its padding.
  const boardWidth = useElementWidth(laneRow) - 2 * BOARD_PADDING_PX;
  const fitted =
    searchTerm === "" && !phone
      ? collapsedLanes(
          shown.map((stage) => stage.id),
          preferences,
          boardWidth > 0 ? boardWidth : null,
          folded ? 1 : 0,
          // End lanes someone opened stay open, so active lanes make room.
          new Set(finishedOpen && ends.length > 1 ? ends.map((stage) => stage.id) : []),
        )
      : new Set<string>();
  // A drag keeps the lanes as they were when it started; the end lanes it unfolds show
  // as strips, which take drops, so no open lane collapses mid-drag.
  const [dragLayout, setDragLayout] = useState<ReadonlySet<string> | null>(null);
  const collapsed = dragLayout ?? fitted;
  // Collapsing or opening a lane swaps its control, so focus follows to the new one.
  const refocusLane = useRef<string | null>(null);
  useEffect(() => {
    const laneId = refocusLane.current;
    if (laneId === null) return;
    refocusLane.current = null;
    laneRow.current
      ?.querySelector<HTMLElement>(`[data-lane-toggle="${CSS.escape(laneId)}"]`)
      ?.focus();
  });
  const toggleLane = (laneId: string, collapse: boolean) => {
    refocusLane.current = laneId;
    setCollapsed(laneId, collapse);
  };
  const [phoneLane, pickPhoneLane] = usePhoneLane(
    projectId,
    stages.map((stage) => stage.id),
  );
  // The control a person used unmounts, so focus follows to the one that replaces it.
  const refocus = useRef(false);
  useEffect(() => {
    if (!refocus.current) return;
    refocus.current = false;
    const control = finishedOpen ? "[data-fold-finished]" : "[data-open-finished]";
    laneRow.current?.querySelector<HTMLElement>(control)?.focus();
  }, [finishedOpen]);
  const toggleFinished = (open: boolean) => {
    refocus.current = true;
    setFinishedOpen(open);
  };
  const foldFinished =
    searchTerm === "" && ends.length > 1 ? () => toggleFinished(false) : undefined;
  const toolbar = (
    <div className="flex shrink-0 flex-wrap items-center gap-3 px-4 pb-3">
      {searchTerm !== "" && (
        <p className="text-sm text-muted-foreground" aria-live="polite">
          {searchStatus}
        </p>
      )}
      {searchTerm !== "" && search.isError && (
        <Button
          variant="outline"
          size="xs"
          onClick={() =>
            void (search.isFetchNextPageError ? search.fetchNextPage() : search.refetch())
          }
        >
          Try again
        </Button>
      )}
      {/* Search lists its matches by stage, so the grouping applies once the search clears. */}
      {searchTerm === "" && groupings.length > 0 && (
        <TicketGroupMenu groupings={groupings} group={group} onChange={setChosenGroup} />
      )}
      {teamButton}
      {shareButton}
      {betaViews}
      {move.isError && (
        <p role="alert" className="text-sm text-destructive">
          Couldn’t move {move.variables?.ticket.title}: {writeErrorMessage(move.error)}
        </p>
      )}
    </div>
  );
  if (searchTerm === "" && group !== null) {
    return (
      <div className="flex min-h-0 min-w-0 flex-1 flex-col">
        {toolbar}
        <FactoryTicketGroups
          key={group}
          projectId={projectId}
          projectName={projectName}
          stages={stages}
          group={group}
          stageCounts={counts}
          renderCards={(tickets, emptyLabel, stage) => (
            <TicketCards
              tickets={tickets}
              // Read markers page by stage only, so filtered cells show none, as search does.
              unread={[]}
              cancelled={stageOutcome(stages, stage) === "cancelled"}
              selectedTicketId={selectedTicketId}
              emptyLabel={emptyLabel}
            />
          )}
          overlayClearance={overlayClearance}
        />
      </div>
    );
  }
  return (
    <div className="flex min-h-0 min-w-0 flex-1 flex-col">
      {toolbar}
      <DndContext
        sensors={sensors}
        onDragStart={({ active }) => {
          move.reset();
          const unfolding = folded ? ends.map((stage) => stage.id) : [];
          setDragLayout(new Set([...fitted, ...unfolding]));
          setDragged((active.data.current?.ticket as Ticket | undefined) ?? null);
        }}
        onDragCancel={() => {
          setDragged(null);
          setDragLayout(null);
        }}
        onDragEnd={({ over }) => {
          const ticket = dragged;
          setDragged(null);
          setDragLayout(null);
          dragEndedAt.current = Date.now();
          const stageId = over?.data.current?.stageId as string | undefined;
          if (ticket && stageId && stageId !== ticket.stage_id) move.mutate({ ticket, stageId });
        }}
      >
        <div
          role="region"
          aria-label={`${projectName} ticket board`}
          ref={laneRow}
          data-testid="factory-ticket-board"
          className={
            phone && searchTerm === ""
              ? "flex min-h-0 flex-1 flex-col"
              : "flex min-h-0 flex-1 justify-center-safe gap-3 overflow-x-auto overflow-y-hidden px-4 pb-4"
          }
        >
          {phone && searchTerm === "" && phoneLane !== null ? (
            <LaneTabs
              lanes={stages.map((stage) => {
                const count = counts.get(stage.id);
                return {
                  id: stage.id,
                  label: (
                    <span className="flex items-center gap-1.5">
                      <StageIcon stage={stage} />
                      {stage.name}
                    </span>
                  ),
                  count: count && formatTicketCount(count),
                };
              })}
              value={phoneLane}
              onValueChange={pickPhoneLane}
              componentId="factory_board.lane_tabs"
              testIdPrefix="factory-lane-tab-"
              renderLane={(laneId) => {
                const stage = stages.find((candidate) => candidate.id === laneId)!;
                return (
                  <TicketLane
                    inTab
                    projectId={projectId}
                    stage={stage}
                    countLabel={undefined}
                    cancelled={stageOutcome(stages, stage) === "cancelled"}
                    selectedTicketId={selectedTicketId}
                    overlayClearance={overlayClearance}
                  />
                );
              }}
            />
          ) : (
            shown.map((stage) => {
              const count = counts.get(stage.id);
              const cancelled = stageOutcome(stages, stage) === "cancelled";
              return searchTerm === "" ? (
                <TicketLane
                  key={stage.id}
                  projectId={projectId}
                  stage={stage}
                  countLabel={count && formatTicketCount(count)}
                  cancelled={cancelled}
                  onFold={stage === ends[0] ? foldFinished : undefined}
                  collapsed={collapsed.has(stage.id)}
                  onCollapsedChange={(collapse) => toggleLane(stage.id, collapse)}
                  draggable={dragEnabled}
                  dragHeld={dragHeld}
                  suppressClick={() => Date.now() - dragEndedAt.current < DRAG_CLICK_SUPPRESS_MS}
                  selectedTicketId={selectedTicketId}
                  overlayClearance={overlayClearance}
                />
              ) : (
                <LaneShell
                  key={stage.id}
                  stage={stage}
                  countLabel={undefined}
                  overlayClearance={search.hasNextPage ? undefined : overlayClearance}
                >
                  {search.data !== undefined && (
                    <TicketCards
                      tickets={results.filter((ticket) => ticket.stage_id === stage.id)}
                      unread={[]}
                      cancelled={cancelled}
                      selectedTicketId={selectedTicketId}
                      emptyLabel={
                        search.hasNextPage ? "No matching tickets yet" : "No matching tickets"
                      }
                    />
                  )}
                  {search.isPending && (
                    <Spinner
                      className="m-2 size-4 text-muted-foreground"
                      aria-label={`Searching ${stage.name}`}
                    />
                  )}
                </LaneShell>
              );
            })
          )}
          {folded && !(phone && searchTerm === "") && (
            <FinishedStrip stages={ends} counts={counts} onOpen={() => toggleFinished(true)} />
          )}
        </div>
        <DragOverlay dropAnimation={null}>
          {dragged && (
            <div className="w-64 rotate-1 shadow-xl">
              <TicketCard ticket={dragged} unread={false} cancelled={false} selected={false} />
            </div>
          )}
        </DragOverlay>
      </DndContext>
      {searchTerm !== "" && search.hasNextPage && (
        <div
          className="flex shrink-0 justify-center pb-4"
          style={{ paddingBottom: overlayClearance }}
        >
          <Button
            variant="outline"
            size="sm"
            disabled={search.isFetchingNextPage}
            onClick={() => void search.fetchNextPage()}
          >
            {search.isFetchingNextPage ? "Searching…" : "Search more tickets"}
          </Button>
        </div>
      )}
    </div>
  );
}

/** Folded end lanes: their total, each stage's count in the label, and a way to open them. */
function FinishedStrip({
  stages,
  counts,
  onOpen,
}: {
  stages: FactoryStage[];
  counts: ReadonlyMap<string, StageCount>;
  onOpen: () => void;
}) {
  const known = stages.map((stage) => counts.get(stage.id));
  const loaded = known.every((count) => count !== undefined);
  const total = loaded
    ? formatTicketCount({
        count: known.reduce((sum, count) => sum + (count?.count ?? 0), 0),
        more: known.some((count) => count?.more),
      })
    : undefined;
  const parts = stages.map((stage, index) => {
    const count = known[index];
    return count ? `${formatTicketCount(count)} ${stage.name}` : stage.name;
  });
  return (
    <section
      aria-label="Finished"
      data-testid="factory-lane-finished"
      className="flex w-12 shrink-0 flex-col items-center rounded-xl bg-muted/30 py-2"
    >
      <Button
        variant="ghost"
        data-open-finished=""
        aria-label={`Finished: ${parts.join(", ")}`}
        title={parts.join(", ")}
        className="h-auto flex-col gap-2 px-1 py-2 text-sm font-medium text-muted-foreground"
        onClick={onOpen}
      >
        <ChevronsLeftRightIcon aria-hidden />
        <span className="[writing-mode:vertical-rl]">Finished</span>
        {total !== undefined && <span className="tabular-nums">{total}</span>}
      </Button>
    </section>
  );
}

function TicketLane({
  projectId,
  stage,
  countLabel,
  cancelled,
  onFold,
  collapsed = false,
  onCollapsedChange,
  draggable = false,
  dragHeld = false,
  suppressClick,
  inTab = false,
  selectedTicketId,
  overlayClearance,
}: {
  projectId: string;
  stage: FactoryStage;
  countLabel: string | undefined;
  cancelled: boolean;
  /** Folds this and the other end lanes back into the Finished strip. */
  onFold?: () => void;
  /** Shown as a narrow strip, with its count and a way to open it. */
  collapsed?: boolean;
  onCollapsedChange?: (collapsed: boolean) => void;
  /** Its cards can be dragged to another lane. */
  draggable?: boolean;
  /** Dragging waits, as for a move still in flight. */
  dragHeld?: boolean;
  suppressClick?: () => boolean;
  /** Fills a phone's lane tab, whose trigger already names it. */
  inTab?: boolean;
  selectedTicketId: string | null;
  overlayClearance?: string;
}) {
  const lane = useInfiniteQuery({
    queryKey: [...factoryKeys.board(projectId), "lane", stage.id],
    queryFn: async ({ pageParam }): Promise<LanePage> => {
      // Both read the same page of the stage, so each card gets its read marker.
      const [tickets, reads] = await Promise.all([
        listTickets(projectId, stage.id, pageParam),
        getReadState(projectId, stage.id, pageParam).catch(() => ({ data: [], next_cursor: null })),
      ]);
      return {
        tickets: tickets.data,
        unread: reads.data.filter((read) => read.unread).map((read) => read.ticket_id),
        next_cursor: tickets.next_cursor,
      };
    },
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor,
    // A strip shows only the stage's count, so its cards load once it opens.
    enabled: !collapsed,
  });
  const pages = lane.data?.pages ?? [];
  let content: ReactNode = (
    <TicketCards
      tickets={pages.flatMap((page) => page.tickets)}
      unread={pages.flatMap((page) => page.unread)}
      cancelled={cancelled}
      draggable={draggable}
      dragHeld={dragHeld}
      suppressClick={suppressClick}
      selectedTicketId={selectedTicketId}
      emptyLabel="No tickets"
    />
  );
  if (lane.isPending) {
    content = (
      <Spinner className="m-2 size-4 text-muted-foreground" aria-label={`Loading ${stage.name}`} />
    );
  } else if (lane.isError && lane.data === undefined) {
    content = (
      <div role="alert" className="flex flex-col items-start gap-2 px-1.5 text-sm">
        <span className="text-muted-foreground">Couldn’t load these tickets.</span>
        <Button variant="outline" size="xs" onClick={() => void lane.refetch()}>
          Try again
        </Button>
      </div>
    );
  }
  return (
    <LaneShell
      stage={stage}
      countLabel={countLabel}
      onFold={onFold}
      collapsed={collapsed}
      onCollapsedChange={onCollapsedChange}
      droppable={draggable}
      inTab={inTab}
      overlayClearance={overlayClearance}
    >
      {content}
      {lane.isError && lane.data !== undefined && (
        <div role="alert" className="px-1.5 text-sm text-muted-foreground">
          {lane.isFetchNextPageError
            ? "Couldn’t load more tickets."
            : "Couldn’t refresh these tickets."}
          <Button
            variant="ghost"
            size="xs"
            onClick={() => void (lane.isFetchNextPageError ? lane.fetchNextPage() : lane.refetch())}
          >
            Try again
          </Button>
        </div>
      )}
      {lane.hasNextPage && (
        <Button
          variant="ghost"
          size="xs"
          className="mt-1 self-start text-muted-foreground"
          disabled={lane.isFetchingNextPage}
          onClick={() => void lane.fetchNextPage()}
        >
          {lane.isFetchingNextPage ? "Loading…" : "Load more"}
        </Button>
      )}
    </LaneShell>
  );
}

function LaneShell({
  stage,
  countLabel,
  onFold,
  collapsed = false,
  onCollapsedChange,
  droppable = false,
  inTab = false,
  children,
  overlayClearance,
}: {
  stage: FactoryStage;
  countLabel: string | undefined;
  onFold?: () => void;
  collapsed?: boolean;
  onCollapsedChange?: (collapsed: boolean) => void;
  /** A dragged card can be dropped here, moving it to this stage. */
  droppable?: boolean;
  inTab?: boolean;
  children: ReactNode;
  overlayClearance?: string;
}) {
  const drop = useDroppable({
    id: `lane:${stage.id}`,
    data: { stageId: stage.id },
    disabled: !droppable,
  });
  const dropTarget = droppable && drop.isOver;
  if (collapsed) {
    return (
      <section
        ref={drop.setNodeRef}
        aria-label={stage.name}
        data-testid={`factory-lane-${stage.id}`}
        data-collapsed=""
        className={cn(
          "flex w-12 shrink-0 flex-col items-center rounded-xl bg-muted/30 py-2",
          dropTarget && "ring-2 ring-primary",
        )}
      >
        <Button
          variant="ghost"
          data-lane-toggle={stage.id}
          aria-label={
            countLabel === undefined
              ? `Expand ${stage.name}`
              : `Expand ${stage.name}, ${countLabel}`
          }
          title={`Expand ${stage.name}`}
          className="h-auto flex-col gap-2 px-1 py-2 text-sm font-medium text-muted-foreground"
          onClick={() => onCollapsedChange?.(false)}
        >
          <ChevronsRightIcon aria-hidden />
          <StageIcon stage={stage} />
          <span className="[writing-mode:vertical-rl]">{stage.name}</span>
          {countLabel !== undefined && <span className="tabular-nums">{countLabel}</span>}
        </Button>
        {/* A collapsed first end lane keeps the control that folds Finished away. */}
        {onFold && (
          <Button
            variant="ghost"
            size="icon-xs"
            data-fold-finished=""
            aria-label="Fold finished stages"
            title="Fold finished stages"
            onClick={onFold}
          >
            <ChevronsRightLeftIcon aria-hidden />
          </Button>
        )}
      </section>
    );
  }
  return (
    <section
      ref={drop.setNodeRef}
      aria-label={inTab ? undefined : stage.name}
      data-testid={`factory-lane-${stage.id}`}
      className={cn(
        inTab
          ? "flex min-h-0 flex-1 flex-col px-4 pt-3"
          : "flex max-w-[calc(440px+1rem)] min-w-52 flex-1 basis-0 flex-col rounded-xl bg-muted/30 px-2 pt-2",
        dropTarget && "ring-2 ring-primary",
      )}
    >
      {!inTab && (
        <div className="flex shrink-0 items-center gap-1 px-1.5 pt-1.5 pb-3">
          <h2 className="flex min-w-0 flex-1 items-center justify-between gap-2 text-sm font-medium text-muted-foreground">
            <StageBadge stage={stage} showInstructions />
            {countLabel !== undefined && <span className="tabular-nums">{countLabel}</span>}
          </h2>
          {onFold && (
            <Button
              variant="ghost"
              size="icon-xs"
              data-fold-finished=""
              aria-label="Fold finished stages"
              title="Fold finished stages"
              onClick={onFold}
            >
              <ChevronsRightLeftIcon aria-hidden />
            </Button>
          )}
          {onCollapsedChange && (
            <Button
              variant="ghost"
              size="icon-xs"
              data-lane-toggle={stage.id}
              aria-label={`Collapse ${stage.name}`}
              title={`Collapse ${stage.name}`}
              onClick={() => onCollapsedChange(true)}
            >
              <ChevronsLeftIcon aria-hidden />
            </Button>
          )}
        </div>
      )}
      <div
        className="-mx-2 flex min-h-0 flex-1 flex-col overflow-y-auto px-2 pt-0.5 pb-2"
        style={{ paddingBottom: overlayClearance }}
      >
        {children}
      </div>
    </section>
  );
}

function TicketCards({
  tickets,
  unread,
  cancelled = false,
  draggable = false,
  dragHeld = false,
  suppressClick,
  selectedTicketId,
  emptyLabel,
}: {
  tickets: Ticket[];
  unread: string[];
  /** The lane is a cancelled end stage. */
  cancelled?: boolean;
  /** Each card can be dragged to another lane. */
  draggable?: boolean;
  dragHeld?: boolean;
  suppressClick?: () => boolean;
  selectedTicketId: string | null;
  emptyLabel: string;
}) {
  if (tickets.length === 0) {
    return <p className="px-1.5 py-1 text-sm text-muted-foreground">{emptyLabel}</p>;
  }
  return (
    <ul className="flex flex-col gap-3">
      {tickets.map((ticket) => (
        <li key={ticket.id}>
          {draggable ? (
            <DraggableTicketCard
              ticket={ticket}
              unread={unread.includes(ticket.id)}
              cancelled={cancelled}
              selected={ticket.id === selectedTicketId}
              held={dragHeld}
              suppressClick={suppressClick}
            />
          ) : (
            <TicketCard
              ticket={ticket}
              unread={unread.includes(ticket.id)}
              cancelled={cancelled}
              selected={ticket.id === selectedTicketId}
            />
          )}
        </li>
      ))}
    </ul>
  );
}

/** A card an Editor drags to another lane; it keeps its link, and a drop doesn't open it. */
function DraggableTicketCard({
  suppressClick,
  held = false,
  ...card
}: {
  ticket: Ticket;
  unread: boolean;
  cancelled: boolean;
  selected: boolean;
  /** Stays mounted but can't be picked up, so a move in flight keeps its focus. */
  held?: boolean;
  suppressClick?: () => boolean;
}) {
  const { setNodeRef, listeners, isDragging } = useDraggable({
    id: card.ticket.id,
    data: { ticket: card.ticket },
    disabled: held,
  });
  return (
    <TicketCard
      {...card}
      linkRef={setNodeRef}
      // Listeners only: the card keeps its link semantics rather than dnd-kit's button role.
      linkProps={{
        ...listeners,
        draggable: false,
        onClick: (event) => {
          if (suppressClick?.()) event.preventDefault();
        },
      }}
      dragging={isDragging}
    />
  );
}

function TicketCard({
  ticket,
  unread,
  cancelled,
  selected,
  linkRef,
  linkProps,
  dragging = false,
}: {
  ticket: Ticket;
  unread: boolean;
  cancelled: boolean;
  selected: boolean;
  linkRef?: (element: HTMLElement | null) => void;
  linkProps?: Omit<ComponentProps<"a">, "ref" | "href">;
  dragging?: boolean;
}) {
  const needsPerson = ticket.labels.some((label) => label.key === NEEDS_HUMAN_LABEL);
  return (
    <Link
      {...linkProps}
      ref={linkRef}
      to={projectTicketPanelSearch(ticket.id)}
      aria-current={selected ? "true" : undefined}
      data-testid="factory-ticket-card"
      data-cancelled={cancelled ? "" : undefined}
      className={cn(
        "flex flex-col gap-1.5 rounded-lg border bg-card p-3 text-left hover:border-muted-foreground/40",
        cancelled && "bg-muted/40 text-muted-foreground",
        selected && "ring-2 ring-primary",
        dragging && "opacity-40",
      )}
    >
      <span className="flex items-start gap-2">
        <span
          className={cn(
            "min-w-0 flex-1 break-words",
            unread && "font-semibold",
            cancelled && "line-through decoration-muted-foreground/60",
          )}
        >
          {ticket.title}
        </span>
        {cancelled && <span className="sr-only">Cancelled</span>}
        {unread && (
          <span className="mt-1.5 size-2 shrink-0 rounded-full bg-primary">
            <span className="sr-only">Unread</span>
          </span>
        )}
      </span>
      {ticket.latest_update && (
        <span className="line-clamp-2 text-sm text-muted-foreground">{ticket.latest_update}</span>
      )}
      <span className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
        {needsPerson && <Badge variant="outline">Needs a person</Badge>}
        {ticket.comment_count > 0 && (
          <span>
            {ticket.comment_count} {ticket.comment_count === 1 ? "comment" : "comments"}
          </span>
        )}
        <SessionUpdatedLabel updatedAt={ticket.updated_at} />
      </span>
    </Link>
  );
}
