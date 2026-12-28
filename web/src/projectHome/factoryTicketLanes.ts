import { infiniteQueryOptions } from "@tanstack/react-query";
import {
  factoryKeys,
  listTicketLanes,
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

/** The menu and grouped board share pages; selecting a kind doesn't change the lanes. */
export function ticketLaneQuery(
  projectId: string,
  group: TicketGroup,
  viewerId: string | null,
  actions: TicketActions,
) {
  return infiniteQueryOptions({
    queryKey: [
      ...factoryKeys.boardView(projectId, viewerId, { needs: actions.needs, owner: actions.owner }),
      "group",
      group,
      "lanes",
    ],
    queryFn: ({ pageParam, signal }) => listTicketLanes(projectId, group, pageParam, signal),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor,
    gcTime: 0,
    // Live board invalidations refresh these pages; opening another observer reuses them.
    staleTime: Infinity,
    retry: (failures: number, error: Error) => failures < 3 && isRetryableRequestError(error),
  });
}
