// A Factory board's ticket filters. The URL carries them, so Back and Forward restore them;
// this viewer's last choice on a project is saved in this browser for a return that names none.

import type { TicketActions, TicketGroup } from "@/lib/factoryApi";
import { readJson, writeJson } from "./factoryBoardLanes";

export type TicketNeeds = NonNullable<TicketActions["needs"]>;

/** The filters a board remembers, including choices temporarily set aside during search. */
export interface TicketFilters {
  needs?: TicketNeeds;
  owners: string[];
  /** Empty selects No kind; undefined leaves kinds unfiltered. */
  kind?: string;
  priorities?: number[];
}

const NEEDS_PARAM = "needs";
const OWNER_PARAM = "owner";
const KIND_PARAM = "kind";
const PRIORITY_PARAM = "priority";

/** Owner takes precedence until Kind and Owner can combine. */
function compatibleFilters(filters: TicketFilters): TicketFilters {
  return {
    ...filters,
    kind: filters.owners.length > 0 ? undefined : filters.kind,
    priorities:
      filters.owners.length > 0 || filters.kind !== undefined
        ? undefined
        : parsePriorities(filters.priorities),
  };
}

/** Keep temporary intersection restrictions together so they can be lifted together. */
export function ticketFilterRestrictions(
  filters: TicketFilters,
  group: TicketGroup | null,
  searching: boolean,
) {
  const kind = filters.kind !== undefined;
  const priority = Boolean(filters.priorities?.length);
  return {
    priority: searching
      ? "Clear the search to filter by priority."
      : filters.owners.length > 0
        ? "Clear the Owner filter to filter by priority."
        : kind
          ? "Clear the Kind filter to filter by priority."
          : group !== null
            ? "Clear Group by to filter by priority."
            : undefined,
    group: priority ? "Clear the Priority filter to group tickets." : undefined,
    kind: priority
      ? "Clear the Priority filter to filter by kind."
      : searching
        ? "Clear the search to filter by kind."
        : filters.owners.length > 0
          ? "Clear the Owner filter to filter by kind."
          : group === "owner"
            ? "Clear Group by Owner to filter by kind."
            : undefined,
    owner: priority
      ? "Clear the Priority filter to filter by owner."
      : kind
        ? "Clear the Kind filter to filter by owner."
        : undefined,
    groupOwner: kind ? "Clear the Kind filter to group by owner." : undefined,
  };
}

/** Whether the URL names a ticket filter, even one this board can't apply. */
export function hasTicketFilterParams(search: URLSearchParams): boolean {
  return (
    search.has(NEEDS_PARAM) ||
    search.has(OWNER_PARAM) ||
    search.has(KIND_PARAM) ||
    search.has(PRIORITY_PARAM)
  );
}

export function hasTicketFilters(filters: TicketFilters): boolean {
  return (
    filters.needs !== undefined ||
    filters.owners.length > 0 ||
    filters.kind !== undefined ||
    Boolean(filters.priorities?.length)
  );
}

function parseNeeds(value: unknown): TicketNeeds | undefined {
  return value === "you" || value === "input" ? value : undefined;
}

function parsePriorities(values: unknown): number[] | undefined {
  if (!Array.isArray(values)) return undefined;
  const levels = [
    ...new Set(
      values.filter(
        (value): value is number =>
          typeof value === "number" && Number.isInteger(value) && value >= 0 && value <= 4,
      ),
    ),
  ].toSorted();
  return levels.length > 0 ? levels : undefined;
}

export function ticketFiltersFromSearch(search: URLSearchParams): TicketFilters {
  return compatibleFilters({
    needs: parseNeeds(search.get(NEEDS_PARAM)),
    owners: [...new Set(search.getAll(OWNER_PARAM))],
    kind: search.get(KIND_PARAM) ?? undefined,
    priorities: parsePriorities(
      search
        .getAll(PRIORITY_PARAM)
        .filter((value) => /^[0-4]$/.test(value))
        .map(Number),
    ),
  });
}

/** *search* with its ticket filters replaced by *filters*; its other parameters keep their order. */
export function withTicketFilters(
  search: URLSearchParams,
  filters: TicketFilters,
): URLSearchParams {
  const next = new URLSearchParams(search);
  next.delete(NEEDS_PARAM);
  next.delete(OWNER_PARAM);
  next.delete(KIND_PARAM);
  next.delete(PRIORITY_PARAM);
  if (filters.needs) next.set(NEEDS_PARAM, filters.needs);
  for (const owner of filters.owners) next.append(OWNER_PARAM, owner);
  const { kind, priorities } = compatibleFilters(filters);
  if (kind !== undefined) next.set(KIND_PARAM, kind);
  for (const level of priorities ?? []) next.append(PRIORITY_PARAM, String(level));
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
  const { needs, owners, kind, priorities } = stored as {
    needs?: unknown;
    owners?: unknown;
    kind?: unknown;
    priorities?: unknown;
  };
  return compatibleFilters({
    needs: parseNeeds(needs),
    owners: Array.isArray(owners)
      ? owners.filter((owner): owner is string => typeof owner === "string")
      : [],
    kind: typeof kind === "string" ? kind : undefined,
    priorities: parsePriorities(priorities),
  });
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
