import { useQueryClient, type InfiniteData } from "@tanstack/react-query";
import { useSyncExternalStore } from "react";
import type { ProjectTicket } from "@/lib/projectTicketsApi";
import { STALLED_PARAM, STALLED_VALUE, ticketStalled } from "./ticketStall";

/** A board view that narrows every lane to some of its cards. */
export type BoardCardFilter = "needs-input" | "stalled";

/** `?needs=input` narrows the board to the cards waiting on someone's input. */
export const NEEDS_INPUT_PARAM = "needs";
export const NEEDS_INPUT_VALUE = "input";
// Links saved before the rename say `?needs=you`.
const OLD_NEEDS_INPUT_VALUE = "you";

/** The view the board's address picks, or null for all tickets. */
export function boardCardFilter(search: URLSearchParams): BoardCardFilter | null {
  const needs = search.get(NEEDS_INPUT_PARAM);
  if (needs === NEEDS_INPUT_VALUE || needs === OLD_NEEDS_INPUT_VALUE) return "needs-input";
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

export function matchesCardFilter(
  ticket: ProjectTicket,
  filter: BoardCardFilter,
  nowMs: number,
): boolean {
  return filter === "stalled" ? ticketStalled(ticket, nowMs) : ticketNeedsInput(ticket);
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
            if (matchesCardFilter(ticket, filter, nowMs)) ids.add(ticket.id);
      }
      return [...ids].sort().join(",");
    },
  );
  return snapshot ? snapshot.split(",") : NO_IDS;
}
