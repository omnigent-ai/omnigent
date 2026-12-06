// How the ticket board splits into swim lanes: one row per owner, assignee, kind or value of
// another label, across the usual stage columns. Remembered per person and project, and carried
// in the link.

import { useEffect, useState } from "react";
import type { ProjectTicket } from "@/lib/projectTicketsApi";
import { useReplaceSearchParams, useSearchParams } from "@/lib/routing";
import { needsWhom } from "./ticketWaitingOn";
import { personFirstName } from "./TicketActor";

export const BOARD_GROUPINGS = ["none", "owner", "assignee", "kind"] as const;
type BuiltInGrouping = (typeof BOARD_GROUPINGS)[number];
/** Lanes by the values of one label key, such as `label:epic`. */
export type LabelGrouping = `label:${string}`;
export type BoardGrouping = BuiltInGrouping | LabelGrouping;

const LABEL_PREFIX = "label:";
const LABEL_KEY_MAX = 64;

/** The grouping that makes lanes from a label key's values. */
export function labelGrouping(key: string): LabelGrouping {
  return `${LABEL_PREFIX}${key}`;
}

/** The label key a grouping makes lanes from, or null for a built-in grouping. */
export function groupingLabelKey(grouping: BoardGrouping): string | null {
  return grouping.startsWith(LABEL_PREFIX) ? grouping.slice(LABEL_PREFIX.length) : null;
}

/** A grouping's name in the toolbar: "Owner", or a label grouping's key as written. */
export function groupingTitle(grouping: BoardGrouping): string {
  return groupingLabelKey(grouping) ?? GROUPING_LABELS[grouping as BuiltInGrouping];
}

/**
 * Label keys the Label list leaves out: workflow and sign-off labels, whose values aren't
 * categories, and the keys Assignee and Kind already group by.
 */
const UNLISTED_LABEL_KEYS = new Set([
  "assignee",
  "kind",
  "needs-human",
  "waiting",
  "approved",
  "verified",
  "risk",
  "risk-ok",
  "product-ok",
  "owner-ok",
  "push-ok",
  "reverted-by",
  "pr",
  "source",
]);

/** Whether the Label list offers *key*; an approval for another repository is `approved-<repo>`. */
export function isListedLabelKey(key: string): boolean {
  return !UNLISTED_LABEL_KEYS.has(key) && !key.startsWith("approved-");
}

/** Saved choices and links from before Owner replaced Requester. They now mean Owner. */
const RENAMED_GROUPINGS = new Map<string, BoardGrouping>([["requester", "owner"]]);

export const GROUPING_LABELS: Record<BuiltInGrouping, string> = {
  none: "None",
  owner: "Owner",
  assignee: "Assignee",
  kind: "Kind",
};

/** The link parameter that shows a grouping without changing the viewer's saved choice. */
export const GROUP_PARAM = "group";

/** Past this many lanes, the rest start collapsed so a big board stays scannable. */
export const OPEN_LANE_LIMIT = 8;

const NO_VALUE_LABELS: Record<Exclude<BuiltInGrouping, "none">, string> = {
  owner: "No owner",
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
  /** Some ticket in the lane waits on the viewer, so the lane starts open wherever it sits. */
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
  if (grouping === "owner") {
    // The person the ticket was handed to, or else its requester. This matches the server's
    // `owner_id`.
    const owner = (ticket.owner_id ?? ticket.requested_by)?.trim();
    if (owner?.startsWith("github:")) {
      return { key: owner, label: `GitHub: ${owner.slice(7)}`, userId: null, empty: false };
    }
    if (owner) {
      // Sign-in IDs match in any letter case, as on the server.
      const key = owner.toLowerCase();
      const label = key === viewerId?.toLowerCase() ? "You" : personFirstName(owner);
      return { key, label, userId: owner, empty: false };
    }
  } else {
    const value = labelValue(ticket, groupingLabelKey(grouping) ?? grouping);
    if (value) return { key: value.toLowerCase(), label: value, userId: null, empty: false };
  }
  const labelKey = groupingLabelKey(grouping);
  const label = labelKey
    ? `No ${labelKey}`
    : NO_VALUE_LABELS[grouping as keyof typeof NO_VALUE_LABELS];
  return { key: "", label, userId: null, empty: true };
}

/**
 * Lanes for the loaded tickets, in an order that holds while tickets change: under Owner your
 * own lane first, then by name, and the lane for tickets with no value last. Lane sizes and
 * asks never move a lane; one only appears or goes at its place by name.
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
  const viewerKey = grouping === "owner" ? viewerId?.toLowerCase() : undefined;
  return [...lanes.values()].sort(
    (left, right) =>
      Number(left.empty) - Number(right.empty) ||
      Number(right.key === viewerKey) - Number(left.key === viewerKey) ||
      left.label.localeCompare(right.label, undefined, { numeric: true, sensitivity: "base" }) ||
      left.key.localeCompare(right.key),
  );
}

/** Whether a lane starts open: the first few, and any holding a ticket that waits on you. */
export function laneStartsOpen(lane: BoardLane, index: number): boolean {
  return index < OPEN_LANE_LIMIT || lane.needsViewer;
}

function groupingKey(projectId: string) {
  return `omnigent.ticketBoard.group.${projectId}`;
}

function parseGrouping(value: string | null | undefined): BoardGrouping | null {
  const renamed = value ? RENAMED_GROUPINGS.get(value) : undefined;
  if (renamed) return renamed;
  if (value?.startsWith(LABEL_PREFIX)) {
    const key = value.slice(LABEL_PREFIX.length).trim();
    return key && key.length <= LABEL_KEY_MAX ? labelGrouping(key) : null;
  }
  return BOARD_GROUPINGS.includes(value as BuiltInGrouping) ? (value as BuiltInGrouping) : null;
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
