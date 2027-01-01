import { infiniteQueryOptions, queryOptions } from "@tanstack/react-query";
import {
  factoryKeys,
  listTicketLanes,
  getTicketSummary,
  getTicketCounts,
  type TicketActions,
  type TicketGroup,
  type TicketGroupLane,
} from "@/lib/factoryApi";
import { isRetryableRequestError } from "@/lib/queryRetry";

export function ticketLaneLabel(group: TicketGroup, lane: TicketGroupLane): string {
  return lane.no_value
    ? group === "kind"
      ? "No kind"
      : "No owner"
    : group === "kind"
      ? (lane.label ?? lane.value)
      : lane.value;
}

/** Each page sorts by heading, with the lane without a value last, as on the board. */
export function ticketLanes(group: TicketGroup, pages: { lanes: TicketGroupLane[] }[]) {
  const seen = new Set<string>();
  return pages
    .flatMap((page) =>
      page.lanes.toSorted(
        (left, right) =>
          Number(Boolean(left.no_value)) - Number(Boolean(right.no_value)) ||
          ticketLaneLabel(group, left).localeCompare(ticketLaneLabel(group, right)),
      ),
    )
    .filter((lane) => {
      if (seen.has(lane.value)) return false;
      seen.add(lane.value);
      return true;
    });
}

/** Lane identities do not depend on the board's ticket filters. */
export function ticketLaneQuery(projectId: string, group: TicketGroup, viewerId: string | null) {
  return infiniteQueryOptions({
    queryKey: [...factoryKeys.boardView(projectId, viewerId, {}), "group", group, "lanes"],
    queryFn: ({ pageParam, signal }) => listTicketLanes(projectId, group, pageParam, signal),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor,
    gcTime: 0,
    retry: (failures: number, error: Error) => failures < 3 && isRetryableRequestError(error),
  });
}

/** Stage totals follow the same applied filters as stage pages. */
export function ticketStageCountQuery(
  projectId: string,
  viewerId: string | null,
  actions: TicketActions,
  search: string,
) {
  return queryOptions({
    queryKey: [...factoryKeys.boardView(projectId, viewerId, actions), "summary", search],
    queryFn: ({ signal }) =>
      actions.priority !== undefined
        ? getTicketCounts(projectId, null, [], signal, actions)
        : getTicketSummary(projectId, actions, search || undefined, signal),
    staleTime: 0,
    ...(actions.priority === undefined
      ? {}
      : {
          retry: (failures: number, error: Error) => failures < 3 && isRetryableRequestError(error),
        }),
  });
}
