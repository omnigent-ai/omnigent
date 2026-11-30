// How the ticket board splits into swim lanes: one row per requester, assignee or kind,
// across the usual stage columns. Remembered per person and project, and carried in the link.

import { useEffect, useState } from "react";
import type { ProjectTicket } from "@/lib/projectTicketsApi";
import { useReplaceSearchParams, useSearchParams } from "@/lib/routing";
import { needsWhom } from "./ticketWaitingOn";
import { personFirstName } from "./TicketActor";

export const BOARD_GROUPINGS = ["none", "requester", "assignee", "kind"] as const;
export type BoardGrouping = (typeof BOARD_GROUPINGS)[number];

export const GROUPING_LABELS: Record<BoardGrouping, string> = {
  none: "None",
  requester: "Requester",
  assignee: "Assignee",
  kind: "Kind",
};

/** The link parameter that shows a grouping without changing the viewer's saved choice. */
export const GROUP_PARAM = "group";

/** Past this many lanes, the rest start collapsed so a big board stays scannable. */
export const OPEN_LANE_LIMIT = 8;

const NO_VALUE_LABELS: Record<Exclude<BoardGrouping, "none">, string> = {
  requester: "No requester",
  assignee: "Unassigned",
  kind: "No kind",
};

/** One swim lane: its key, heading and the person it names, if any. */
export interface BoardLane {
  key: string;
  label: string;
  /** The person the lane names, for an avatar. */
  userId: string | null;
  /** The ticket has no value for the grouping; this lane sorts last. */
  empty: boolean;
  tickets: ProjectTicket[];
  /** Some ticket in the lane waits on the viewer. */
  needsViewer: boolean;
}

function labelValue(ticket: ProjectTicket, key: string): string | null {
  const value = ticket.labels.find((label) => label.key === key)?.value?.trim();
  return value || null;
}

/** The lane a ticket belongs to under a grouping. */
export function ticketLane(
  ticket: ProjectTicket,
  grouping: Exclude<BoardGrouping, "none">,
  viewerId: string | null,
): Omit<BoardLane, "tickets" | "needsViewer"> {
  if (grouping === "requester") {
    const requester = ticket.requested_by?.trim();
    if (requester?.startsWith("github:")) {
      return { key: requester, label: `GitHub: ${requester.slice(7)}`, userId: null, empty: false };
    }
    if (requester) {
      const label = requester === viewerId ? "You" : personFirstName(requester);
      return { key: requester, label, userId: requester, empty: false };
    }
  } else {
    const value = labelValue(ticket, grouping);
    if (value) return { key: value.toLowerCase(), label: value, userId: null, empty: false };
  }
  return { key: "", label: NO_VALUE_LABELS[grouping], userId: null, empty: true };
}

/**
 * Lanes for the loaded tickets: those with a ticket waiting on the viewer first, then the
 * biggest, then by name; tickets with no value come last.
 */
export function boardLanes(
  tickets: ProjectTicket[],
  grouping: Exclude<BoardGrouping, "none">,
  viewerId: string | null,
): BoardLane[] {
  const lanes = new Map<string, BoardLane>();
  for (const ticket of tickets) {
    const lane = ticketLane(ticket, grouping, viewerId);
    const existing =
      lanes.get(lane.key) ??
      lanes.set(lane.key, { ...lane, tickets: [], needsViewer: false }).get(lane.key)!;
    existing.tickets.push(ticket);
    if (needsWhom(ticket.waiting_on, viewerId)?.kind === "you") existing.needsViewer = true;
  }
  return [...lanes.values()].sort(
    (left, right) =>
      Number(left.empty) - Number(right.empty) ||
      Number(right.needsViewer) - Number(left.needsViewer) ||
      right.tickets.length - left.tickets.length ||
      left.label.localeCompare(right.label),
  );
}

function groupingKey(projectId: string) {
  return `omnigent.ticketBoard.group.${projectId}`;
}

function parseGrouping(value: string | null | undefined): BoardGrouping | null {
  return BOARD_GROUPINGS.includes(value as BoardGrouping) ? (value as BoardGrouping) : null;
}

function readGrouping(projectId: string | null): BoardGrouping {
  if (!projectId) return "none";
  try {
    return parseGrouping(window.localStorage.getItem(groupingKey(projectId))) ?? "none";
  } catch {
    return "none";
  }
}

// The page header's Group menu and the board follow one another in the same tab.
const GROUPING_EVENT = "omnigent:ticket-board-group";

/**
 * The board's grouping: a `group` link parameter shows that grouping, else the viewer's saved
 * choice for the project. Choosing saves it and drops the link's parameter.
 */
export function useBoardGrouping(projectId: string | null) {
  const [search] = useSearchParams();
  const replaceSearch = useReplaceSearchParams();
  const [saved, setSaved] = useState(() => readGrouping(projectId));
  useEffect(() => {
    setSaved(readGrouping(projectId));
    const sync = (event: Event) => {
      const detail = (event as CustomEvent<{ projectId: string; grouping: BoardGrouping }>).detail;
      if (detail?.projectId === projectId) setSaved(detail.grouping);
    };
    window.addEventListener(GROUPING_EVENT, sync);
    return () => window.removeEventListener(GROUPING_EVENT, sync);
  }, [projectId]);
  const grouping = parseGrouping(search.get(GROUP_PARAM)) ?? saved;
  const setGrouping = (next: BoardGrouping) => {
    setSaved(next);
    if (search.has(GROUP_PARAM)) {
      const nextSearch = new URLSearchParams(search);
      nextSearch.delete(GROUP_PARAM);
      replaceSearch(nextSearch);
    }
    if (!projectId) return;
    try {
      if (next === "none") window.localStorage.removeItem(groupingKey(projectId));
      else window.localStorage.setItem(groupingKey(projectId), next);
    } catch {
      // Storage may be unavailable; the grouping still applies for this view.
    }
    window.dispatchEvent(
      new CustomEvent(GROUPING_EVENT, { detail: { projectId, grouping: next } }),
    );
  };
  return [grouping, setGrouping] as const;
}
