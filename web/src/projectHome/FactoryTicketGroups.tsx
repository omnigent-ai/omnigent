// The ticket board split into lanes by owner or kind. Lanes, counts and each cell's tickets come
// from the server, so a lane shows even when none of its tickets is on a stage's first
// page, and every cell pages on its own.

import { useCallback, useEffect, useState, type CSSProperties, type ReactNode } from "react";
import {
  keepPreviousData,
  useInfiniteQuery,
  useQuery,
  useQueryClient,
  type UseQueryResult,
} from "@tanstack/react-query";
import {
  ChevronDownIcon,
  ChevronRightIcon,
  ChevronsLeftRightIcon,
  ChevronsRightLeftIcon,
  Rows3Icon,
} from "lucide-react";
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
  sumTicketCounts,
  getTicketCounts,
  listCellTickets,
  listTicketLanes,
  TICKET_COUNTS_MAX_LANES,
  type TicketActions,
  type FactoryStage,
  type StageCount,
  type Ticket,
  type TicketGroup,
  type TicketGroupCounts,
  type TicketGroupLane,
} from "@/lib/factoryApi";
import { finishedSummary } from "@/lib/factoryStages";
import { isRetryableRequestError } from "@/lib/queryRetry";
import { ApiError } from "@/lib/sessionsApi";
import { cn } from "@/lib/utils";
import { LANE_DIVIDER_CLASS } from "./factoryBoardStyles";
import { StageBadge } from "./FactoryStageAppearance";

/** Past this many lanes, the rest start collapsed and load their counts when opened. */
export const OPEN_LANES = TICKET_COUNTS_MAX_LANES;

const GROUP_LABELS: Record<TicketGroup, string> = {
  owner: "Owner",
  kind: "Kind",
};

const NO_VALUE_LABELS: Record<TicketGroup, string> = {
  owner: "No owner",
  kind: "No kind",
};

// Dropped once unobserved, with any read still out cancelled through its abort signal, so
// reopening a lane or returning to a grouping starts each cell from its first page. A
// refusal such as a 409 isn't retried.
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

function groupKey(
  projectId: string,
  group: TicketGroup,
  viewerId: string | null,
  actions: TicketActions,
) {
  return [...factoryKeys.boardView(projectId, viewerId, actions), "group", group] as const;
}

/** Unsupported grouping responses require a fresh settings read. */
function useReportRefusal(error: Error | null, onRefused: () => void, group: TicketGroup) {
  useEffect(() => {
    if (
      error instanceof ApiError &&
      (error.status === 409 || (group === "kind" && error.status === 422))
    )
      onRefused();
  }, [error, onRefused, group]);
}

function laneLabel(group: TicketGroup, lane: TicketGroupLane): string {
  return lane.no_value
    ? NO_VALUE_LABELS[group]
    : group === "kind"
      ? (lane.label ?? lane.value)
      : lane.value;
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

/** A lane's counts from a counts response, joined on its exact value. */
function countsFor(
  counted: TicketGroupCounts | undefined,
  value: string,
): StageCount[] | undefined {
  return counted?.lanes.find((lane) => lane.value === value)?.stages;
}

function laneTotal(stages: StageCount[]): string {
  return formatTicketCount(sumTicketCounts(stages));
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
  actions,
  viewerId,
  projectId,
  projectName,
  stages,
  finished,
  foldControlFor,
  group,
  stageCounts,
  renderCards,
  overlayClearance,
}: {
  actions: TicketActions;
  viewerId: string | null;
  projectId: string;
  projectName: string;
  /** The stages that get a column; end stages folded into Finished aren't among them. */
  stages: FactoryStage[];
  /** While the end stages are folded, which they are and how to open them. */
  finished?: { stages: FactoryStage[]; onOpen: () => void };
  /** The control that folds Finished away again, on the stage that shows it. */
  foldControlFor?: (stage: FactoryStage) => (() => void) | undefined;
  group: TicketGroup;
  stageCounts: ReadonlyMap<string, StageCount>;
  renderCards: RenderTicketCards;
  overlayClearance?: string;
}) {
  const lanePages = useInfiniteQuery({
    queryKey: [...groupKey(projectId, group, viewerId, actions), "lanes"],
    queryFn: ({ pageParam, signal }) => listTicketLanes(projectId, group, pageParam, signal),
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
    queryKey: [...groupKey(projectId, group, viewerId, actions), "counts", "shared", sharedValues],
    queryFn: ({ signal }) => getTicketCounts(projectId, group, sharedValues, signal, actions),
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
  useReportRefusal(lanePages.error, onRefused, group);
  useReportRefusal(sharedCounts.error, onRefused, group);
  const columns: CSSProperties = {
    gridTemplateColumns: `repeat(${stages.length}, minmax(13rem, 1fr))${finished ? " 8rem" : ""}`,
  };
  const boardFinished = finished && finishedSummary(finished.stages, stageCounts);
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
        <div className="sticky top-0 z-10 grid gap-4 bg-background px-2 pb-1" style={columns}>
          {stages.map((stage) => {
            const count = stageCounts.get(stage.id);
            const fold = foldControlFor?.(stage);
            return (
              <h2
                key={stage.id}
                className="flex h-9 items-center justify-between gap-1 text-sm font-medium text-muted-foreground"
              >
                <StageBadge stage={stage} showInstructions className="h-6 rounded-md px-2.5" />
                <span className="flex h-6 items-center gap-1">
                  {count && <span className="tabular-nums">{formatTicketCount(count)}</span>}
                  {fold && (
                    <Button
                      variant="ghost"
                      size="icon-xs"
                      className="size-6"
                      data-fold-finished=""
                      aria-label="Fold finished stages"
                      title="Fold finished stages"
                      onClick={fold}
                    >
                      <ChevronsRightLeftIcon aria-hidden />
                    </Button>
                  )}
                </span>
              </h2>
            );
          })}
          {finished && boardFinished && (
            <h2 className="flex items-start pt-0.5">
              <Button
                variant="ghost"
                size="sm"
                data-open-finished=""
                aria-label={`Finished: ${boardFinished.label}`}
                title={boardFinished.label}
                className="w-full justify-between gap-1 px-1.5 text-sm font-medium text-muted-foreground"
                onClick={finished.onOpen}
              >
                <ChevronsLeftRightIcon aria-hidden />
                Finished
                {boardFinished.total !== undefined && (
                  <span className="tabular-nums">{boardFinished.total}</span>
                )}
              </Button>
            </h2>
          )}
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
            actions={actions}
            viewerId={viewerId}
            key={lane.value}
            projectId={projectId}
            group={group}
            lane={lane}
            stages={stages}
            finished={finished?.stages}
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
  actions,
  viewerId,
  projectId,
  group,
  lane,
  stages,
  finished,
  columns,
  open,
  onOpenChange,
  sharedCounts,
  onRefused,
  renderCards,
}: {
  actions: TicketActions;
  viewerId: string | null;
  projectId: string;
  group: TicketGroup;
  lane: TicketGroupLane;
  stages: FactoryStage[];
  /** End stages folded into Finished, summed from this lane's counts in place of their cells. */
  finished: FactoryStage[] | undefined;
  columns: CSSProperties;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** The first lanes' shared counts request; any other lane counts itself when opened. */
  sharedCounts: UseQueryResult<TicketGroupCounts> | undefined;
  onRefused: () => void;
  renderCards: RenderTicketCards;
}) {
  const ownCounts = useQuery({
    queryKey: [...groupKey(projectId, group, viewerId, actions), "counts", "lane", lane.value],
    queryFn: ({ signal }) => getTicketCounts(projectId, group, [lane.value], signal, actions),
    enabled: open && sharedCounts === undefined,
    ...GROUP_QUERY,
  });
  useReportRefusal(ownCounts.error, onRefused, group);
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
    <section aria-label={`${label} lane`} data-testid="factory-group-lane" className="border-t">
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
              className={cn("max-w-80 truncate", lane.no_value && "text-muted-foreground")}
            >
              {label}
            </span>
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
        <div className="grid gap-4 px-2 pb-2" style={columns}>
          {stages.map((stage) => (
            <GroupCell
              actions={actions}
              viewerId={viewerId}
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
          {finished && <FinishedCell stages={finished} counts={byStage} />}
        </div>
      )}
    </section>
  );
}

/** A lane's folded end stages: how many tickets each holds, from the lane's own counts. */
function FinishedCell({
  stages,
  counts,
}: {
  stages: FactoryStage[];
  counts: ReadonlyMap<string, StageCount>;
}) {
  const { total, label } = finishedSummary(stages, counts);
  return (
    <div
      role="group"
      aria-label={`Finished: ${label}`}
      title={label}
      className={cn(
        "relative flex items-start justify-between gap-1 px-1.5 pt-1.5 text-sm text-muted-foreground",
        LANE_DIVIDER_CLASS,
      )}
    >
      Finished
      {total !== undefined && <span className="tabular-nums">{total}</span>}
    </div>
  );
}

/** One lane's tickets in one stage, with its own cursor. */
function GroupCell({
  actions,
  viewerId,
  projectId,
  group,
  value,
  stage,
  count,
  countsPending,
  onRefused,
  renderCards,
}: {
  actions: TicketActions;
  viewerId: string | null;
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
    queryKey: [...groupKey(projectId, group, viewerId, actions), "cell", value, stage.id],
    queryFn: ({ pageParam, signal }) =>
      listCellTickets(projectId, stage.id, { group, value }, pageParam, signal, actions),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor,
    enabled: !countsPending && !empty,
    ...GROUP_QUERY,
  });
  useReportRefusal(cell.error, onRefused, group);
  let content: ReactNode = renderCards(
    empty ? [] : (cell.data?.pages ?? []).flatMap((page) => page.data),
    // A page can come back short while the cell has more.
    !empty && cell.hasNextPage ? "No tickets yet" : "No tickets",
    stage,
  );
  // A cell that already shows tickets keeps them while its lane's counts request is pending.
  if (!empty && cell.data === undefined && (countsPending || cell.isPending)) {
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
    <div
      role="group"
      aria-label={stage.name}
      className={cn("relative flex min-w-0 flex-col", LANE_DIVIDER_CLASS)}
    >
      {count && (count.count === null || count.count > 0 || count.more) && (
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
