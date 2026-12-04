// A Factory project's home: its tickets in the project's stage lanes, with a
// ticket's detail open in a side panel. Filing needs Editor; the server decides.

import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { ChevronsLeftRightIcon, ChevronsRightLeftIcon } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import { useDebouncedValue } from "@/hooks/useDebouncedValue";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { isKeyOwningOverlayOpen, isTextEntry } from "@/lib/hotkeys";
import { Link, useReplaceSearchParams, useSearchParams } from "@/lib/routing";
import { cn } from "@/lib/utils";
import {
  canEditBoard,
  factoryKeys,
  getFactorySettings,
  getReadState,
  getTicketSummary,
  listTickets,
  searchTickets,
  type FactoryStage,
  type StageCount,
  type Ticket,
} from "@/lib/factoryApi";
import { endStages, stageOutcome } from "@/lib/factoryStages";
import { SessionUpdatedLabel } from "@/shell/sessionRowMeta";
import { FactoryShareButton } from "./FactoryShareDialog";
import { FactoryTeamButton, teamAccess } from "./FactoryTeamDialog";
import { FactoryTicketPanel } from "./FactoryTicketPanel";
import { useProjectComposerStore } from "./ProjectHomeHeader";
import { ProjectSessionPanel } from "./ProjectSessionPanel";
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
          searchQuery={searchQuery}
          selectedTicketId={ticketId}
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

function FactoryTicketBoard({
  teamButton,
  shareButton,
  projectId,
  projectName,
  stages,
  searchQuery,
  selectedTicketId,
  overlayClearance,
}: {
  projectId: string;
  projectName: string;
  stages: FactoryStage[];
  teamButton: ReactNode;
  shareButton: ReactNode;
  searchQuery: string;
  selectedTicketId: string | null;
  overlayClearance?: string;
}) {
  const searchTerm = useDebouncedValue(searchQuery.trim(), SEARCH_DEBOUNCE_MS);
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
  const folded = searchTerm === "" && ends.length > 1 && !finishedOpen;
  const shown = folded ? stages.filter((stage) => !ends.includes(stage)) : stages;
  // The control a person used unmounts, so focus follows to the one that replaces it.
  const laneRow = useRef<HTMLDivElement>(null);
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
  return (
    <div className="flex min-h-0 min-w-0 flex-1 flex-col">
      <div className="flex shrink-0 items-center gap-3 px-4 pb-3">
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
        {teamButton}
        {shareButton}
      </div>
      <div
        role="region"
        aria-label={`${projectName} ticket board`}
        ref={laneRow}
        data-testid="factory-ticket-board"
        className="flex min-h-0 flex-1 justify-center-safe gap-3 overflow-x-auto overflow-y-hidden px-4 pb-4"
      >
        {shown.map((stage) => {
          const count = counts.get(stage.id);
          const cancelled = stageOutcome(stages, stage) === "cancelled";
          return searchTerm === "" ? (
            <TicketLane
              key={stage.id}
              projectId={projectId}
              stage={stage}
              countLabel={count && formatCount(count)}
              cancelled={cancelled}
              onFold={stage === ends[0] ? foldFinished : undefined}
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
        })}
        {folded && (
          <FinishedStrip stages={ends} counts={counts} onOpen={() => toggleFinished(true)} />
        )}
      </div>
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

function formatCount(count: StageCount): string {
  return `${count.count}${count.more ? "+" : ""}`;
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
    ? formatCount({
        id: "finished",
        count: known.reduce((sum, count) => sum + (count?.count ?? 0), 0),
        more: known.some((count) => count?.more),
      })
    : undefined;
  const parts = stages.map((stage, index) => {
    const count = known[index];
    return count ? `${formatCount(count)} ${stage.name}` : stage.name;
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
  selectedTicketId,
  overlayClearance,
}: {
  projectId: string;
  stage: FactoryStage;
  countLabel: string | undefined;
  cancelled: boolean;
  /** Folds this and the other end lanes back into the Finished strip. */
  onFold?: () => void;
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
  });
  const pages = lane.data?.pages ?? [];
  let content: ReactNode = (
    <TicketCards
      tickets={pages.flatMap((page) => page.tickets)}
      unread={pages.flatMap((page) => page.unread)}
      cancelled={cancelled}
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
  children,
  overlayClearance,
}: {
  stage: FactoryStage;
  countLabel: string | undefined;
  onFold?: () => void;
  children: ReactNode;
  overlayClearance?: string;
}) {
  return (
    <section
      aria-label={stage.name}
      data-testid={`factory-lane-${stage.id}`}
      className="flex max-w-[calc(440px+1rem)] min-w-52 flex-1 basis-0 flex-col rounded-xl bg-muted/30 px-2 pt-2"
    >
      <div className="flex shrink-0 items-center gap-1 px-1.5 pt-1.5 pb-3">
        <h2 className="flex min-w-0 flex-1 items-center justify-between text-sm font-medium text-muted-foreground">
          <Badge className="border-transparent bg-muted text-foreground">{stage.name}</Badge>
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
      </div>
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
  selectedTicketId,
  emptyLabel,
}: {
  tickets: Ticket[];
  unread: string[];
  /** The lane is a cancelled end stage. */
  cancelled?: boolean;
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
          <TicketCard
            ticket={ticket}
            unread={unread.includes(ticket.id)}
            cancelled={cancelled}
            selected={ticket.id === selectedTicketId}
          />
        </li>
      ))}
    </ul>
  );
}

function TicketCard({
  ticket,
  unread,
  cancelled,
  selected,
}: {
  ticket: Ticket;
  unread: boolean;
  cancelled: boolean;
  selected: boolean;
}) {
  const needsPerson = ticket.labels.some((label) => label.key === NEEDS_HUMAN_LABEL);
  return (
    <Link
      to={projectTicketPanelSearch(ticket.id)}
      aria-current={selected ? "true" : undefined}
      data-testid="factory-ticket-card"
      data-cancelled={cancelled ? "" : undefined}
      className={cn(
        "flex flex-col gap-1.5 rounded-lg border bg-card p-3 text-left hover:border-muted-foreground/40",
        cancelled && "bg-muted/40 text-muted-foreground",
        selected && "ring-2 ring-primary",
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
