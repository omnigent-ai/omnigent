// The ticket board split into lanes by assignee, kind or owner. Lanes, counts and each
// cell's tickets come from the server, so a lane shows even when none of its tickets is on
// a stage's first page, and every cell pages on its own.

import { useCallback, useEffect, useState, type CSSProperties, type ReactNode } from "react";
import {
  hashKey,
  keepPreviousData,
  useInfiniteQuery,
  useQuery,
  useQueryClient,
  type UseQueryResult,
} from "@tanstack/react-query";
import { ChevronDownIcon, ChevronRightIcon, Rows3Icon } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuLabel,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Spinner } from "@/components/ui/spinner";
import {
  factoryKeys,
  formatTicketCount,
  getTicketCounts,
  listCellTickets,
  listTicketLanes,
  TICKET_COUNTS_MAX_LANES,
  type FactoryStage,
  type IdentityPage,
  type StageCount,
  type Ticket,
  type TicketGroup,
  type TicketGroupCounts,
  type TicketGroupLane,
} from "@/lib/factoryApi";
import { isRetryableRequestError } from "@/lib/queryRetry";
import { ApiError } from "@/lib/sessionsApi";
import { cn } from "@/lib/utils";

/** Past this many lanes, the rest start collapsed and load their counts when opened. */
export const OPEN_LANES = TICKET_COUNTS_MAX_LANES;

const GROUP_LABELS: Record<TicketGroup, string> = {
  owner: "Owner",
  assignee: "Assignee",
  kind: "Kind",
};

const NO_VALUE_LABELS: Record<TicketGroup, string> = {
  owner: "No owner",
  assignee: "No role",
  kind: "No kind",
};

// Dropped once nothing shows them, so reopening a lane, or returning to a grouping,
// starts each cell again from its first page. A refusal such as a 409 isn't retried.
const GROUP_QUERY = {
  gcTime: 0,
  retry: (failures: number, error: Error) => failures < 3 && isRetryableRequestError(error),
} as const;

/** Renders one cell's tickets, as the ungrouped board renders a stage's. */
export type RenderTicketCards = (
  tickets: Ticket[],
  emptyLabel: string,
  stage: FactoryStage,
) => ReactNode;

function groupKey(projectId: string, group: TicketGroup) {
  return [...factoryKeys.board(projectId), "group", group] as const;
}

/** Reports a 409: the server no longer offers this grouping, so settings need a fresh read. */
function useReportRefusal(error: Error | null, onRefused: () => void) {
  useEffect(() => {
    if (error instanceof ApiError && error.status === 409) onRefused();
  }, [error, onRefused]);
}

function laneLabel(group: TicketGroup, lane: TicketGroupLane): string {
  return lane.no_value ? NO_VALUE_LABELS[group] : (lane.name ?? lane.value);
}

/** A page's lanes by heading, the lane without a value last; pages keep the server's order. */
function sortLanes(group: TicketGroup, lanes: TicketGroupLane[]): TicketGroupLane[] {
  return lanes.toSorted(
    (left, right) =>
      Number(Boolean(left.no_value)) - Number(Boolean(right.no_value)) ||
      laneLabel(group, left).localeCompare(laneLabel(group, right)),
  );
}

/** Each lane once, where it first appears: a refetch can shift a value onto a second page. */
function uniqueLanes(lanes: TicketGroupLane[]): TicketGroupLane[] {
  const seen = new Set<string>();
  return lanes.filter((lane) => {
    if (seen.has(lane.value)) return false;
    seen.add(lane.value);
    return true;
  });
}

/** What assignee lanes show of the project's roles: which exist, their names and retirement. */
function laneRoles(page: IdentityPage | undefined): string | null {
  if (!page) return null;
  const roles = page.data.map((role) => [role.id, role.name, role.retired !== null] as const);
  return JSON.stringify(roles.toSorted(([left], [right]) => left.localeCompare(right)));
}

/** A lane's counts from a counts response, joined on its exact value. */
function countsFor(
  counted: TicketGroupCounts | undefined,
  value: string,
): StageCount[] | undefined {
  return counted?.lanes.find((lane) => lane.value === value)?.stages;
}

function laneTotal(stages: StageCount[]): string {
  return formatTicketCount({
    count: stages.reduce((sum, stage) => sum + stage.count, 0),
    more: stages.some((stage) => stage.more),
  });
}

/** The board toolbar's Group menu: split the stage columns into lanes, or not. */
export function TicketGroupMenu({
  groupings,
  group,
  onChange,
}: {
  groupings: readonly TicketGroup[];
  group: TicketGroup | null;
  onChange: (group: TicketGroup | null) => void;
}) {
  return (
    <DropdownMenu>
      <DropdownMenuTrigger
        aria-label={group ? `Group: ${GROUP_LABELS[group]}` : "Group tickets into lanes"}
        className={cn(
          "inline-flex h-7 shrink-0 items-center gap-1.5 rounded-full px-3 text-[13px] font-medium whitespace-nowrap ring-1 transition-colors ring-inset focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none",
          group
            ? "bg-accent text-foreground ring-foreground/30"
            : "text-muted-foreground ring-border hover:bg-accent hover:text-foreground",
        )}
      >
        <Rows3Icon className="size-3.5" aria-hidden />
        {group ? `Group: ${GROUP_LABELS[group]}` : "Group"}
        <ChevronDownIcon className="size-3.5 opacity-60" aria-hidden />
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" className="min-w-44">
        <DropdownMenuLabel>Group by</DropdownMenuLabel>
        <DropdownMenuRadioGroup
          value={group ?? "none"}
          onValueChange={(value) => onChange(value === "none" ? null : (value as TicketGroup))}
        >
          <DropdownMenuRadioItem value="none">None</DropdownMenuRadioItem>
          {groupings.map((option) => (
            <DropdownMenuRadioItem key={option} value={option}>
              {GROUP_LABELS[option]}
            </DropdownMenuRadioItem>
          ))}
        </DropdownMenuRadioGroup>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

/** The stage columns split into the server's lanes for *group*. */
export function FactoryTicketGroups({
  projectId,
  projectName,
  stages,
  group,
  stageCounts,
  renderCards,
  overlayClearance,
}: {
  projectId: string;
  projectName: string;
  stages: FactoryStage[];
  group: TicketGroup;
  stageCounts: ReadonlyMap<string, StageCount>;
  renderCards: RenderTicketCards;
  overlayClearance?: string;
}) {
  const lanePages = useInfiniteQuery({
    queryKey: [...groupKey(projectId, group), "lanes"],
    queryFn: ({ pageParam }) => listTicketLanes(projectId, group, pageParam),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor,
    ...GROUP_QUERY,
  });
  const lanes = uniqueLanes(
    (lanePages.data?.pages ?? []).flatMap((page) => sortLanes(group, page.lanes)),
  );
  // Keyed by exact lane value; Maps, since any text can be a value.
  const [openedByHand, setOpenedByHand] = useState<ReadonlyMap<string, boolean>>(new Map());
  // Whether a lane starts open is fixed when it first appears, so a refresh that adds a lane
  // doesn't open or close the others.
  const [startsOpen, setStartsOpen] = useState<ReadonlyMap<string, boolean>>(new Map());
  if (lanes.some((lane) => !startsOpen.has(lane.value))) {
    const next = new Map(startsOpen);
    lanes.forEach((lane, index) => {
      if (!next.has(lane.value)) next.set(lane.value, index < OPEN_LANES);
    });
    setStartsOpen(next);
  }
  const opensFirst = (lane: TicketGroupLane, index: number) =>
    startsOpen.get(lane.value) ?? index < OPEN_LANES;
  const isOpen = (lane: TicketGroupLane, index: number) =>
    openedByHand.get(lane.value) ?? opensFirst(lane, index);
  // Lanes that start open share one counts request while open; any other lane counts
  // itself once opened.
  const sharedValues = lanes
    .filter((lane, index) => opensFirst(lane, index) && isOpen(lane, index))
    .slice(0, TICKET_COUNTS_MAX_LANES)
    .map((lane) => lane.value);
  const sharedCounts = useQuery({
    queryKey: [...groupKey(projectId, group), "counts", "shared", sharedValues],
    queryFn: () => getTicketCounts(projectId, group, sharedValues),
    enabled: sharedValues.length > 0,
    // Totals stay while opening or closing a lane changes which lanes are counted.
    placeholderData: keepPreviousData,
    ...GROUP_QUERY,
  });
  // One settings read per burst of refusals; fresh settings drop the grouping. It replaces
  // any read already in flight, which may predate the refusal.
  const queryClient = useQueryClient();
  const [refused, setRefused] = useState(false);
  const onRefused = useCallback(() => setRefused(true), []);
  useEffect(() => {
    if (!refused) return;
    void queryClient
      .invalidateQueries({ queryKey: factoryKeys.settings(projectId) })
      .finally(() => setRefused(false));
  }, [refused, projectId, queryClient]);
  useReportRefusal(lanePages.error, onRefused);
  useReportRefusal(sharedCounts.error, onRefused);
  // Assignee lanes carry role names and retirement, which Team edits change through the
  // project's identities. The first read only records them; a change refreshes the lanes once.
  useEffect(() => {
    if (group !== "assignee") return;
    const identitiesKey = factoryKeys.identities(projectId);
    const identities = hashKey(identitiesKey);
    let shown = laneRoles(queryClient.getQueryData<IdentityPage>(identitiesKey));
    return queryClient.getQueryCache().subscribe((event) => {
      if (event.type !== "updated" || event.action.type !== "success") return;
      if (event.query.queryHash !== identities) return;
      const next = laneRoles(event.query.state.data as IdentityPage | undefined);
      if (shown !== null && next !== shown) {
        void queryClient.invalidateQueries({ queryKey: [...groupKey(projectId, group), "lanes"] });
      }
      shown = next;
    });
  }, [group, projectId, queryClient]);
  const columns: CSSProperties = {
    gridTemplateColumns: `repeat(${stages.length}, minmax(13rem, 1fr))`,
  };
  let status: ReactNode = null;
  if (lanePages.isPending) {
    status = <Spinner className="m-2 size-4 text-muted-foreground" aria-label="Loading lanes" />;
  } else if (lanePages.isError) {
    let failure = "Couldn’t load the lanes.";
    if (lanePages.isFetchNextPageError) failure = "Couldn’t load more lanes.";
    else if (lanes.length > 0) failure = "Couldn’t refresh the lanes.";
    status = (
      <div role="alert" className="flex items-center gap-2 px-1.5 text-sm text-muted-foreground">
        {failure}
        <Button
          variant="outline"
          size="xs"
          onClick={() =>
            void (lanePages.isFetchNextPageError ? lanePages.fetchNextPage() : lanePages.refetch())
          }
        >
          Try again
        </Button>
      </div>
    );
  } else if (lanes.length === 0) {
    status = <p className="px-1.5 py-1 text-sm text-muted-foreground">No tickets</p>;
  }
  return (
    <div
      role="region"
      aria-label={`${projectName} ticket board`}
      data-testid="factory-ticket-groups"
      className="min-h-0 flex-1 overflow-auto px-4 pb-4"
      style={{ paddingBottom: overlayClearance }}
    >
      <div className="flex min-w-fit flex-col gap-2">
        <div className="sticky top-0 z-10 grid gap-3 bg-background px-2 pb-1" style={columns}>
          {stages.map((stage) => {
            const count = stageCounts.get(stage.id);
            return (
              <h2
                key={stage.id}
                className="flex items-center justify-between px-1.5 pt-1.5 text-sm font-medium text-muted-foreground"
              >
                <Badge className="border-transparent bg-muted text-foreground">{stage.name}</Badge>
                {count && <span className="tabular-nums">{formatTicketCount(count)}</span>}
              </h2>
            );
          })}
        </div>
        {sharedCounts.isError && (
          <div
            role="alert"
            className="sticky left-0 flex w-fit items-center gap-2 px-1.5 text-sm text-muted-foreground"
          >
            Couldn’t load the lane counts.
            <Button variant="outline" size="xs" onClick={() => void sharedCounts.refetch()}>
              Try again
            </Button>
          </div>
        )}
        {lanes.map((lane, index) => (
          <GroupLane
            key={lane.value}
            projectId={projectId}
            group={group}
            lane={lane}
            stages={stages}
            columns={columns}
            open={isOpen(lane, index)}
            onOpenChange={(open) =>
              setOpenedByHand((current) => new Map(current).set(lane.value, open))
            }
            sharedCounts={sharedValues.includes(lane.value) ? sharedCounts : undefined}
            onRefused={onRefused}
            renderCards={renderCards}
          />
        ))}
        {status}
        {lanePages.hasNextPage && !lanePages.isFetchNextPageError && (
          <Button
            variant="ghost"
            size="sm"
            className="self-start text-muted-foreground"
            disabled={lanePages.isFetchingNextPage}
            onClick={() => void lanePages.fetchNextPage()}
          >
            {lanePages.isFetchingNextPage ? "Loading…" : "Load more lanes"}
          </Button>
        )}
      </div>
    </div>
  );
}

function GroupLane({
  projectId,
  group,
  lane,
  stages,
  columns,
  open,
  onOpenChange,
  sharedCounts,
  onRefused,
  renderCards,
}: {
  projectId: string;
  group: TicketGroup;
  lane: TicketGroupLane;
  stages: FactoryStage[];
  columns: CSSProperties;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** The first lanes' shared counts request; any other lane counts itself when opened. */
  sharedCounts: UseQueryResult<TicketGroupCounts> | undefined;
  onRefused: () => void;
  renderCards: RenderTicketCards;
}) {
  const ownCounts = useQuery({
    queryKey: [...groupKey(projectId, group), "counts", "lane", lane.value],
    queryFn: () => getTicketCounts(projectId, group, [lane.value]),
    enabled: open && sharedCounts === undefined,
    ...GROUP_QUERY,
  });
  useReportRefusal(ownCounts.error, onRefused);
  const countsSource = sharedCounts ?? ownCounts;
  const counts = countsFor(countsSource.data, lane.value);
  const byStage = new Map((counts ?? []).map((count) => [count.id, count]));
  // Cells wait for the lane's counts, so a cell counted empty needs no request.
  const countsPending =
    counts === undefined &&
    !countsSource.isError &&
    (countsSource.isPending || countsSource.isFetching);
  const label = laneLabel(group, lane);
  return (
    <section
      aria-label={`${label} lane`}
      data-testid="factory-group-lane"
      className="rounded-xl bg-muted/30"
    >
      <div className="sticky left-0 flex w-fit items-center gap-2">
        <h3>
          <button
            type="button"
            aria-expanded={open}
            onClick={() => onOpenChange(!open)}
            className="flex items-center gap-2 rounded-lg px-3 py-2 text-sm font-semibold outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            {open ? (
              <ChevronDownIcon className="size-4 text-muted-foreground" aria-hidden />
            ) : (
              <ChevronRightIcon className="size-4 text-muted-foreground" aria-hidden />
            )}
            <span
              title={label}
              className={cn(
                "max-w-80 truncate",
                (lane.no_value || lane.removed) && "text-muted-foreground",
              )}
            >
              {label}
            </span>
            {lane.retired && <Badge variant="outline">Retired</Badge>}
            {counts && (
              <span className="font-normal text-muted-foreground tabular-nums">
                {laneTotal(counts)}
              </span>
            )}
          </button>
        </h3>
        {open && sharedCounts === undefined && ownCounts.isError && (
          <span role="alert" className="flex items-center gap-1 text-sm text-muted-foreground">
            Couldn’t load the counts.
            <Button variant="ghost" size="xs" onClick={() => void ownCounts.refetch()}>
              Try again
            </Button>
          </span>
        )}
      </div>
      {open && (
        <div className="grid gap-3 px-2 pb-2" style={columns}>
          {stages.map((stage) => (
            <GroupCell
              key={stage.id}
              projectId={projectId}
              group={group}
              value={lane.value}
              stage={stage}
              count={byStage.get(stage.id)}
              countsPending={countsPending}
              onRefused={onRefused}
              renderCards={renderCards}
            />
          ))}
        </div>
      )}
    </section>
  );
}

/** One lane's tickets in one stage, with its own cursor. */
function GroupCell({
  projectId,
  group,
  value,
  stage,
  count,
  countsPending,
  onRefused,
  renderCards,
}: {
  projectId: string;
  group: TicketGroup;
  value: string;
  stage: FactoryStage;
  count: StageCount | undefined;
  /** The lane's counts haven't arrived, so it isn't known yet whether this cell is empty. */
  countsPending: boolean;
  onRefused: () => void;
  renderCards: RenderTicketCards;
}) {
  const empty = count !== undefined && count.count === 0 && !count.more;
  const cell = useInfiniteQuery({
    queryKey: [...groupKey(projectId, group), "cell", value, stage.id],
    queryFn: ({ pageParam }) => listCellTickets(projectId, stage.id, { group, value }, pageParam),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor,
    enabled: !countsPending && !empty,
    ...GROUP_QUERY,
  });
  useReportRefusal(cell.error, onRefused);
  let content: ReactNode = renderCards(
    empty ? [] : (cell.data?.pages ?? []).flatMap((page) => page.data),
    // A page can come back short while the cell has more.
    !empty && cell.hasNextPage ? "No tickets yet" : "No tickets",
    stage,
  );
  if (!empty && (countsPending || cell.isPending)) {
    content = (
      <Spinner className="m-2 size-4 text-muted-foreground" aria-label={`Loading ${stage.name}`} />
    );
  } else if (!empty && cell.isError && cell.data === undefined) {
    content = (
      <div role="alert" className="flex flex-col items-start gap-2 px-1.5 text-sm">
        <span className="text-muted-foreground">Couldn’t load these tickets.</span>
        <Button variant="outline" size="xs" onClick={() => void cell.refetch()}>
          Try again
        </Button>
      </div>
    );
  }
  return (
    <div role="group" aria-label={stage.name} className="flex min-w-0 flex-col">
      {count && (count.count > 0 || count.more) && (
        <span className="self-end px-1.5 pb-1 text-xs text-muted-foreground tabular-nums">
          {formatTicketCount(count)}
        </span>
      )}
      {content}
      {!empty && cell.isError && cell.data !== undefined && (
        <div role="alert" className="px-1.5 text-sm text-muted-foreground">
          {cell.isFetchNextPageError
            ? "Couldn’t load more tickets."
            : "Couldn’t refresh these tickets."}
          <Button
            variant="ghost"
            size="xs"
            onClick={() => void (cell.isFetchNextPageError ? cell.fetchNextPage() : cell.refetch())}
          >
            Try again
          </Button>
        </div>
      )}
      {!empty && cell.hasNextPage && (
        <Button
          variant="ghost"
          size="xs"
          className="mt-1 self-start text-muted-foreground"
          disabled={cell.isFetchingNextPage}
          onClick={() => void cell.fetchNextPage()}
        >
          {cell.isFetchingNextPage ? "Loading…" : "Load more"}
        </Button>
      )}
    </div>
  );
}
