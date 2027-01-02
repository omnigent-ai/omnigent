// A Factory board's ticket filters. The URL carries them, so Back and Forward restore them;
// this viewer's last choice on a project is saved in this browser for a return that names none.

import { LEAD_IDENTITY_ID, type TicketActions, type TicketGroup } from "@/lib/factoryApi";
import { readJson, writeJson } from "./factoryBoardLanes";

export const TICKET_GROUP_LABELS: Record<TicketGroup, string> = {
  owner: "Owner",
  kind: "Kind",
  assignee: "Assignee",
};

export type TicketNeeds = NonNullable<TicketActions["needs"]>;

/** The filters a board remembers, including choices temporarily set aside during search. */
export interface TicketFilters {
  needs?: TicketNeeds;
  owners: string[];
  /** Empty selects No kind; undefined leaves kinds unfiltered. */
  kind?: string;
  /** A role's API id; empty selects tickets assigned to no role. */
  assignee?: string;
}

const NEEDS_PARAM = "needs";
const OWNER_PARAM = "owner";
const KIND_PARAM = "kind";
const ASSIGNEE_PARAM = "assignee";
const ROLE_ID = /^[0-9a-f]{32}$/;

/** Owner, then Kind, takes precedence until they combine with each other and with Assignee. */
function compatibleFilters(filters: TicketFilters): TicketFilters {
  const kind = filters.owners.length > 0 ? undefined : filters.kind;
  return {
    ...filters,
    kind,
    assignee: filters.owners.length > 0 || kind !== undefined ? undefined : filters.assignee,
  };
}

/** The Lead's API id, or another role's 32 hex digits; empty is No role. */
function parseAssignee(value: unknown): string | undefined {
  return typeof value === "string" &&
    (value === "" || value === LEAD_IDENTITY_ID || ROLE_ID.test(value))
    ? value
    : undefined;
}

/** Keep temporary intersection restrictions together so they can be lifted together. */
export function ticketFilterRestrictions(
  filters: TicketFilters,
  group: TicketGroup | null,
  searching: boolean,
) {
  const kind = filters.kind !== undefined;
  const assignee = filters.assignee !== undefined;
  return {
    kind: searching
      ? "Clear the search to filter by kind."
      : filters.owners.length > 0
        ? "Clear the Owner filter to filter by kind."
        : group === "owner"
          ? "Clear Group by Owner to filter by kind."
          : assignee
            ? "Clear the Assignee filter to filter by kind."
            : undefined,
    assignee: searching
      ? "Clear the search to filter by assignee."
      : filters.owners.length > 0
        ? "Clear the Owner filter to filter by assignee."
        : kind
          ? "Clear the Kind filter to filter by assignee."
          : group !== null
            ? `Clear Group by ${TICKET_GROUP_LABELS[group]} to filter by assignee.`
            : undefined,
    owner: kind
      ? "Clear the Kind filter to filter by owner."
      : assignee
        ? "Clear the Assignee filter to filter by owner."
        : undefined,
    groupOwner: kind
      ? "Clear the Kind filter to group by owner."
      : assignee
        ? "Clear the Assignee filter to group by owner."
        : undefined,
    groupKind: assignee ? "Clear the Assignee filter to group by kind." : undefined,
  };
}

/** Whether the URL names a ticket filter, even one this board can't apply. */
export function hasTicketFilterParams(search: URLSearchParams): boolean {
  return (
    search.has(NEEDS_PARAM) ||
    search.has(OWNER_PARAM) ||
    search.has(KIND_PARAM) ||
    search.has(ASSIGNEE_PARAM)
  );
}

export function hasTicketFilters(filters: TicketFilters): boolean {
  return (
    filters.needs !== undefined ||
    filters.owners.length > 0 ||
    filters.kind !== undefined ||
    filters.assignee !== undefined
  );
}

function parseNeeds(value: unknown): TicketNeeds | undefined {
  return value === "you" || value === "input" ? value : undefined;
}

export function ticketFiltersFromSearch(search: URLSearchParams): TicketFilters {
  return compatibleFilters({
    needs: parseNeeds(search.get(NEEDS_PARAM)),
    owners: [...new Set(search.getAll(OWNER_PARAM))],
    kind: search.get(KIND_PARAM) ?? undefined,
    assignee: parseAssignee(search.get(ASSIGNEE_PARAM)),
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
  next.delete(ASSIGNEE_PARAM);
  if (filters.needs) next.set(NEEDS_PARAM, filters.needs);
  for (const owner of filters.owners) next.append(OWNER_PARAM, owner);
  const { kind, assignee } = compatibleFilters(filters);
  if (kind !== undefined) next.set(KIND_PARAM, kind);
  if (assignee !== undefined) next.set(ASSIGNEE_PARAM, assignee);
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
  const { needs, owners, kind, assignee } = stored as {
    needs?: unknown;
    owners?: unknown;
    kind?: unknown;
    assignee?: unknown;
  };
  return compatibleFilters({
    needs: parseNeeds(needs),
    owners: Array.isArray(owners)
      ? owners.filter((owner): owner is string => typeof owner === "string")
      : [],
    kind: typeof kind === "string" ? kind : undefined,
    assignee: parseAssignee(assignee),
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
