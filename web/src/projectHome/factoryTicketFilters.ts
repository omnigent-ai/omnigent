// A Factory board's ticket filters. The URL carries them, so Back and Forward restore them;
// this viewer's last choice on a project is saved in this browser for a return that names none.

import type { TicketActions } from "@/lib/factoryApi";
import { readJson, writeJson } from "./factoryBoardLanes";

export type TicketNeeds = NonNullable<TicketActions["needs"]>;

/** The filters a board applies: one ticket action, and the owners to match. */
export interface TicketFilters {
  needs?: TicketNeeds;
  owners: string[];
}

const NEEDS_PARAM = "needs";
const OWNER_PARAM = "owner";

/** Whether the URL names a ticket filter, even one this board can't apply. */
export function hasTicketFilterParams(search: URLSearchParams): boolean {
  return search.has(NEEDS_PARAM) || search.has(OWNER_PARAM);
}

export function hasTicketFilters(filters: TicketFilters): boolean {
  return filters.needs !== undefined || filters.owners.length > 0;
}

function parseNeeds(value: unknown): TicketNeeds | undefined {
  return value === "you" || value === "input" ? value : undefined;
}

export function ticketFiltersFromSearch(search: URLSearchParams): TicketFilters {
  return {
    needs: parseNeeds(search.get(NEEDS_PARAM)),
    owners: [...new Set(search.getAll(OWNER_PARAM))],
  };
}

/** *search* with its ticket filters replaced by *filters*; its other parameters keep their order. */
export function withTicketFilters(
  search: URLSearchParams,
  filters: TicketFilters,
): URLSearchParams {
  const next = new URLSearchParams(search);
  next.delete(NEEDS_PARAM);
  next.delete(OWNER_PARAM);
  if (filters.needs) next.set(NEEDS_PARAM, filters.needs);
  for (const owner of filters.owners) next.append(OWNER_PARAM, owner);
  return next;
}

/** The saved choice's key for one viewer on one project. */
export function ticketFilterStorageKey(projectId: string, viewerId: string): string {
  return `omnigent.factoryBoard.ticketFilters.${viewerId}.${projectId}`;
}

/** The saved choice under *storageKey*; none when there's no key or the saved value is unreadable. */
export function readSavedTicketFilters(storageKey: string | null): TicketFilters {
  if (storageKey === null) return { owners: [] };
  const stored = readJson<unknown>(storageKey, null);
  if (typeof stored !== "object" || stored === null) return { owners: [] };
  const { needs, owners } = stored as { needs?: unknown; owners?: unknown };
  return {
    needs: parseNeeds(needs),
    owners: Array.isArray(owners)
      ? owners.filter((owner): owner is string => typeof owner === "string")
      : [],
  };
}

/** Saves *filters* under *storageKey*; nothing is saved without a key. */
export function writeSavedTicketFilters(storageKey: string | null, filters: TicketFilters): void {
  if (storageKey !== null) writeJson(storageKey, filters);
}

/** The canonical filter parameters of *search*, so comparisons ignore every other parameter. */
export function ticketFilterSearch(search: URLSearchParams): string {
  return withTicketFilters(new URLSearchParams(), ticketFiltersFromSearch(search)).toString();
}

/** Whether an explicit choice still stands at *entryKey*, for a request made at *generation*. */
export function isExplicitNow(
  explicit: { generation: number; search: string; from: string; to: string | null } | null,
  generation: number,
  entryKey: string,
  search: URLSearchParams,
): boolean {
  if (explicit === null || explicit.generation !== generation) return false;
  if (explicit.to === null) return entryKey === explicit.from;
  return entryKey === explicit.to && ticketFilterSearch(search) === explicit.search;
}
