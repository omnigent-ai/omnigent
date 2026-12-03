import { useQueryClient, type InfiniteData } from "@tanstack/react-query";
import { useSyncExternalStore } from "react";
import type { ProjectTicket } from "@/lib/projectTicketsApi";
import { STALLED_PARAM, STALLED_VALUE, ticketStalled } from "./ticketStall";
import { needsWhom } from "./ticketWaitingOn";

/** A board view that narrows every lane to some of its cards. */
export type BoardCardFilter = "needs-you" | "needs-input" | "stalled";

/**
 * `?needs=you` narrows the board to the cards waiting on the viewer, and `?needs=input` to
 * those waiting on anyone's input.
 */
export const NEEDS_INPUT_PARAM = "needs";
export const NEEDS_INPUT_VALUE = "input";
export const NEEDS_YOU_VALUE = "you";

/** The view the board's address picks, or null for all tickets. */
export function boardCardFilter(search: URLSearchParams): BoardCardFilter | null {
  const needs = search.get(NEEDS_INPUT_PARAM);
  if (needs === NEEDS_YOU_VALUE) return "needs-you";
  if (needs === NEEDS_INPUT_VALUE) return "needs-input";
  if (search.get(STALLED_PARAM) === STALLED_VALUE) return "stalled";
  return null;
}

/** The board's address showing *filter*, or all tickets, with the rest of *search* kept. */
export function withBoardCardFilter(
  search: URLSearchParams,
  filter: BoardCardFilter | null,
): URLSearchParams {
  const next = new URLSearchParams(search);
  next.delete(NEEDS_INPUT_PARAM);
  next.delete(STALLED_PARAM);
  if (filter === "needs-you") next.set(NEEDS_INPUT_PARAM, NEEDS_YOU_VALUE);
  if (filter === "needs-input") next.set(NEEDS_INPUT_PARAM, NEEDS_INPUT_VALUE);
  if (filter === "stalled") next.set(STALLED_PARAM, STALLED_VALUE);
  return next;
}

/** Whether the card has an open ask waiting on a person, whoever it's for. */
export function ticketNeedsInput(ticket: Pick<ProjectTicket, "waiting_on" | "labels">): boolean {
  // An answered ask reads null; older servers send no `waiting_on`, only the label.
  if (ticket.waiting_on !== undefined) return ticket.waiting_on !== null;
  return ticket.labels.some((label) => label.key === "needs-human");
}

/**
 * Whether the card's open ask waits on *viewer*: asked by name, or through a group they're
 * in, such as the product approvers on a product-ok or risk-ok ask. The card's "Needs you"
 * tag uses the same rule, and so does the Inbox.
 */
export function ticketNeedsViewer(
  ticket: Pick<ProjectTicket, "waiting_on">,
  viewer: string | null,
): boolean {
  return needsWhom(ticket.waiting_on, viewer)?.kind === "you";
}

export function matchesCardFilter(
  ticket: ProjectTicket,
  filter: BoardCardFilter,
  nowMs: number,
  viewer: string | null,
): boolean {
  if (filter === "stalled") return ticketStalled(ticket, nowMs);
  if (filter === "needs-you") return ticketNeedsViewer(ticket, viewer);
  return ticketNeedsInput(ticket);
}

const NO_IDS: string[] = [];

/**
 * The cards matching *filter* among the board lanes already loaded, read from their queries'
 * cache, so a view's count adds no requests of its own. *mine* matches the lanes' filter.
 */
export function useBoardCardIds(
  projectId: string | null,
  mine: boolean,
  filter: BoardCardFilter,
  nowMs: number,
  viewer: string | null,
): string[] {
  const client = useQueryClient();
  const cache = client.getQueryCache();
  const snapshot = useSyncExternalStore(
    (onChange) => cache.subscribe(onChange),
    () => {
      if (!projectId) return "";
      const ids = new Set<string>();
      for (const query of cache.findAll({ queryKey: ["project-tickets", projectId, "board"] })) {
        if (query.queryKey.includes("mine") !== mine) continue;
        const data = query.state.data as InfiniteData<{ data: ProjectTicket[] }> | undefined;
        for (const page of data?.pages ?? [])
          for (const ticket of page.data)
            if (matchesCardFilter(ticket, filter, nowMs, viewer)) ids.add(ticket.id);
      }
      return [...ids].sort().join(",");
    },
  );
  return snapshot ? snapshot.split(",") : NO_IDS;
}
