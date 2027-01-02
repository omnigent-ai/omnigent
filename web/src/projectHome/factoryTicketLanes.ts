import { infiniteQueryOptions } from "@tanstack/react-query";
import {
  factoryKeys,
  listTicketLanes,
  type TicketGroup,
  type TicketGroupLane,
} from "@/lib/factoryApi";
import { isRetryableRequestError } from "@/lib/queryRetry";

const NO_VALUE_LABELS: Record<TicketGroup, string> = {
  owner: "No owner",
  kind: "No kind",
  // Tickets assigned to a person, or to no one, have no role.
  assignee: "No role",
};

export function ticketLaneLabel(group: TicketGroup, lane: TicketGroupLane): string {
  if (lane.no_value) return NO_VALUE_LABELS[group];
  return group === "owner" ? lane.value : (lane.label ?? lane.value);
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
