import { memo, useMemo, type ReactNode } from "react";
import { useInfiniteQuery } from "@tanstack/react-query";
import { HighlightedText } from "@/components/ui/quick-pick";
import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import {
  factoryKeys,
  searchTickets,
  formatTicketCount,
  type TicketCount,
  type TicketActions,
  type FactoryStage,
  type TicketSearchResult,
} from "@/lib/factoryApi";
import { Link, useSearchParams } from "@/lib/routing";
import { cn } from "@/lib/utils";
import { SessionUpdatedLabel } from "@/shell/sessionRowMeta";
import { StageBadge } from "./FactoryStageAppearance";
import { FactoryTicketNumberLabel } from "./FactoryTicketNumber";
import { factorySearchRanges } from "./factorySearchMatch";
import { projectTicketPanelSearch } from "./projectHomeNavigation";

function searchStatus(pending: boolean, failed: boolean, count: number, more: boolean): string {
  if (pending) return "Searching…";
  if (failed) return "Search failed.";
  const suffix = more ? "+" : "";
  const noun = count === 1 && !more ? "ticket" : "tickets";
  return `${count}${suffix} matching ${noun}`;
}

/** Plain text with every Factory search term highlighted. */
function SearchMatch({ text, query }: { text: string; query: string }) {
  return (
    <HighlightedText text={text} ranges={factorySearchRanges(query, text)} highlight="strong" />
  );
}

const SearchResult = memo(function SearchResult({
  ticket,
  query,
  stage,
  selected,
}: {
  ticket: TicketSearchResult;
  query: string;
  stage: FactoryStage | undefined;
  selected: boolean;
}) {
  const [searchParams] = useSearchParams();
  return (
    <Link
      to={projectTicketPanelSearch(ticket.id, searchParams)}
      aria-current={selected ? "true" : undefined}
      data-testid="factory-ticket-search-result"
      data-ticket-id={ticket.id}
      className={cn(
        "flex flex-col gap-1.5 rounded-lg border bg-card p-3 text-left hover:border-muted-foreground/40",
        selected && "ring-2 ring-primary",
      )}
    >
      <span className="flex flex-col gap-0.5">
        <FactoryTicketNumberLabel number={ticket.number} />
        <span className="break-words font-medium">
          <SearchMatch text={ticket.title} query={query} />
        </span>
      </span>
      {ticket.match.field === "description" && ticket.match.snippet && (
        <span className="line-clamp-2 text-sm break-words text-muted-foreground">
          <span className="font-medium text-foreground/70">Description: </span>
          <SearchMatch text={ticket.match.snippet} query={query} />
        </span>
      )}
      <span className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
        {stage && <StageBadge stage={stage} />}
        <SessionUpdatedLabel updatedAt={ticket.updated_at} />
      </span>
    </Link>
  );
});

/** A settled search's results, as a flat list or laid out by `renderLanes` in the board's lanes. */
export function FactoryTicketSearchResults({
  projectId,
  actions,
  viewerId,
  count,
  serverTotals,
  query,
  stages,
  selectedTicketId,
  overlayClearance,
  renderLanes,
}: {
  projectId: string;
  actions: TicketActions;
  viewerId: string | null;
  count?: TicketCount;
  serverTotals: boolean;
  query: string;
  stages: FactoryStage[];
  selectedTicketId: string | null;
  overlayClearance?: string;
  /** Lays the loaded matches out in stage lanes; `more` is whether more pages remain. */
  renderLanes?: (results: TicketSearchResult[], more: boolean) => ReactNode;
}) {
  const search = useInfiniteQuery({
    queryKey: [...factoryKeys.boardView(projectId, viewerId, actions), "search", query],
    queryFn: ({ pageParam, signal }) => searchTickets(projectId, query, pageParam, signal, actions),
    gcTime: 0,
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor,
  });
  const stageById = useMemo(() => new Map(stages.map((stage) => [stage.id, stage])), [stages]);
  const pages = search.data?.pages;
  const results = useMemo(() => {
    const seen = new Set<string>();
    return (pages?.flatMap((page) => page.data) ?? []).filter(
      (ticket) => stageById.has(ticket.stage_id) && !seen.has(ticket.id) && seen.add(ticket.id),
    );
  }, [pages, stageById]);
  const initialFailure = search.isError && search.data === undefined;
  const status =
    !search.isPending && !initialFailure && serverTotals
      ? count === undefined || count.count === null
        ? "Count unavailable"
        : `${formatTicketCount(count)} matching ${count.count === 1 && !count.more ? "ticket" : "tickets"}`
      : searchStatus(search.isPending, initialFailure, results.length, search.hasNextPage);
  let content = (
    <>
      {results.length === 0 && (
        <p className="text-sm text-muted-foreground">
          {search.hasNextPage ? "No matching tickets yet" : `No tickets match “${query}”`}
        </p>
      )}
      {renderLanes ? (
        results.length > 0 && renderLanes(results, search.hasNextPage)
      ) : (
        <ul className="flex max-w-3xl flex-col gap-3">
          {results.map((ticket) => (
            <li key={ticket.id}>
              <SearchResult
                ticket={ticket}
                query={query}
                stage={stageById.get(ticket.stage_id)}
                selected={ticket.id === selectedTicketId}
              />
            </li>
          ))}
        </ul>
      )}
      {search.isError && (
        <div role="alert" className="pt-3 text-sm text-muted-foreground">
          {search.isFetchNextPageError
            ? "Couldn’t search more tickets."
            : "Couldn’t refresh search results."}
          <Button
            variant="ghost"
            size="xs"
            onClick={() =>
              void (search.isFetchNextPageError ? search.fetchNextPage() : search.refetch())
            }
          >
            Try again
          </Button>
        </div>
      )}
      {search.hasNextPage && (
        <Button
          variant="outline"
          size="sm"
          className="mt-3 self-start"
          disabled={search.isFetchingNextPage}
          onClick={() => void search.fetchNextPage()}
        >
          {search.isFetchingNextPage ? "Searching…" : "Search more tickets"}
        </Button>
      )}
    </>
  );
  if (initialFailure) {
    content = (
      <div role="alert" className="flex flex-col items-start gap-2 text-sm">
        <span className="text-muted-foreground">Couldn’t search tickets.</span>
        <Button variant="outline" size="xs" onClick={() => void search.refetch()}>
          Try again
        </Button>
      </div>
    );
  }
  if (search.isPending) {
    content = <Spinner className="size-4 text-muted-foreground" aria-label="Searching tickets" />;
  }
  return (
    <section
      aria-label="Ticket search results"
      data-testid="factory-ticket-search-results"
      className={cn(
        "flex min-h-0 min-w-0 flex-1 flex-col px-4 pb-4",
        // Lanes scroll their own cards; the list scrolls as a whole.
        !renderLanes && "overflow-y-auto",
      )}
      style={{ paddingBottom: overlayClearance }}
    >
      <p className="pb-3 text-sm text-muted-foreground" aria-live="polite">
        {status}
      </p>
      {content}
    </section>
  );
}
