// A Factory project's home: its tickets in the project's stage lanes, with a
// ticket's detail open in a side panel. Filing needs Editor; the server decides.

import { useCallback, useEffect, useState, type ReactNode } from "react";
import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import { useDebouncedValue } from "@/hooks/useDebouncedValue";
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
  type Ticket,
} from "@/lib/factoryApi";
import { SessionUpdatedLabel } from "@/shell/sessionRowMeta";
import { FactoryTeamButton, teamAccess } from "./FactoryTeamDialog";
import { FactoryTicketPanel } from "./FactoryTicketPanel";
import { useProjectComposerStore } from "./ProjectHomeHeader";
import { PROJECT_PANEL_TICKET_PARAM, projectTicketPanelSearch } from "./projectHomeNavigation";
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
  const boardHref = `?${boardParams}`;
  const closePanel = useCallback(() => {
    const next = new URLSearchParams(searchParams);
    next.delete(PROJECT_PANEL_TICKET_PARAM);
    replaceSearchParams(next);
  }, [searchParams, replaceSearchParams]);
  useEffect(() => {
    if (ticketId === null) return;
    function closeOnEscape(event: KeyboardEvent) {
      if (
        event.key === "Escape" &&
        !event.defaultPrevented &&
        !isKeyOwningOverlayOpen() &&
        !(event.target instanceof HTMLElement && isTextEntry(event.target))
      ) {
        event.preventDefault();
        if (expanded) setExpansion({ ticketId, expanded: false });
        else closePanel();
      }
    }
    window.addEventListener("keydown", closeOnEscape);
    return () => window.removeEventListener("keydown", closeOnEscape);
  }, [ticketId, closePanel, expanded]);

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
          <FactoryTicketPanel
            key={ticketId}
            projectId={projectId}
            ticketId={ticketId}
            stages={stages}
            canEdit={canEditBoard(level)}
            onClose={closePanel}
            boardHref={boardHref}
            expanded={expanded}
            onExpandedChange={(next) => {
              if (next) useProjectComposerStore.getState().setOpen(false);
              setExpansion({ ticketId, expanded: next });
            }}
          />
        </aside>
      )}
    </div>
  );
}

function FactoryTicketBoard({
  teamButton,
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
      </div>
      <div
        role="region"
        aria-label={`${projectName} ticket board`}
        data-testid="factory-ticket-board"
        className="flex min-h-0 flex-1 justify-center-safe gap-3 overflow-x-auto overflow-y-hidden px-4 pb-4"
      >
        {stages.map((stage) => {
          const count = counts.get(stage.id);
          const label = count ? `${count.count}${count.more ? "+" : ""}` : undefined;
          return searchTerm === "" ? (
            <TicketLane
              key={stage.id}
              projectId={projectId}
              stage={stage}
              countLabel={label}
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

function TicketLane({
  projectId,
  stage,
  countLabel,
  selectedTicketId,
  overlayClearance,
}: {
  projectId: string;
  stage: FactoryStage;
  countLabel: string | undefined;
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
    <LaneShell stage={stage} countLabel={countLabel} overlayClearance={overlayClearance}>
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
  children,
  overlayClearance,
}: {
  stage: FactoryStage;
  countLabel: string | undefined;
  children: ReactNode;
  overlayClearance?: string;
}) {
  return (
    <section
      aria-label={stage.name}
      data-testid={`factory-lane-${stage.id}`}
      className="flex max-w-[calc(440px+1rem)] min-w-52 flex-1 basis-0 flex-col rounded-xl bg-muted/30 px-2 pt-2"
    >
      <h2 className="flex shrink-0 items-center justify-between px-1.5 pt-1.5 pb-3 text-sm font-medium text-muted-foreground">
        <Badge className="border-transparent bg-muted text-foreground">{stage.name}</Badge>
        {countLabel !== undefined && <span className="tabular-nums">{countLabel}</span>}
      </h2>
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
  selectedTicketId,
  emptyLabel,
}: {
  tickets: Ticket[];
  unread: string[];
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
  selected,
}: {
  ticket: Ticket;
  unread: boolean;
  selected: boolean;
}) {
  const needsPerson = ticket.labels.some((label) => label.key === NEEDS_HUMAN_LABEL);
  return (
    <Link
      to={projectTicketPanelSearch(ticket.id)}
      aria-current={selected ? "true" : undefined}
      data-testid="factory-ticket-card"
      className={cn(
        "flex flex-col gap-1.5 rounded-lg border bg-card p-3 text-left hover:border-muted-foreground/40",
        selected && "ring-2 ring-primary",
      )}
    >
      <span className="flex items-start gap-2">
        <span className={cn("min-w-0 flex-1 break-words", unread && "font-semibold")}>
          {ticket.title}
        </span>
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
