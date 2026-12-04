// Persisted, per-device preference for which Inbox tab is selected ("All" /
// "Unread" / "Awaiting response" / "Omni Advisor"), so a viewer who only wants
// approvals — or only new agent replies — lands on that view after a reload.

const STORAGE_KEY = "omnigent:inbox-filter";

/** Which slice of the Inbox is shown. */
export type InboxFilter = "all" | "unread" | "awaiting" | "advisor";

export const DEFAULT_INBOX_FILTER: InboxFilter = "all";

const INBOX_FILTERS = new Set<string>(["all", "unread", "awaiting", "advisor"]);

/** Return whether a string is a known Inbox tab value. */
export function isInboxFilter(value: string): value is InboxFilter {
  return INBOX_FILTERS.has(value);
}

/**
 * Read the persisted Inbox tab. Falls back to {@link DEFAULT_INBOX_FILTER}
 * when nothing (or an unknown value) is stored, or storage is inaccessible.
 */
export function readInboxFilter(): InboxFilter {
  if (typeof window === "undefined") return DEFAULT_INBOX_FILTER;
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    return raw !== null && isInboxFilter(raw) ? raw : DEFAULT_INBOX_FILTER;
  } catch {
    return DEFAULT_INBOX_FILTER;
  }
}

/** Persist the Inbox tab. Swallows quota/access errors. */
export function writeInboxFilter(value: InboxFilter): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(STORAGE_KEY, value);
  } catch {
    // A local view preference; losing it is harmless.
  }
}

const PROJECT_FILTER_STORAGE_KEY = "omnigent:inbox-project-filter";

/** Project name standing for sessions that sit in no project. */
export const NO_PROJECT_KEY = "";

/**
 * Which projects the Inbox lists: only the chosen ones ("include") or
 * everything but them ("exclude"). No chosen projects means no filtering.
 */
export interface InboxProjectFilter {
  mode: "include" | "exclude";
  /** Project names; {@link NO_PROJECT_KEY} is the unfiled bucket. */
  projects: string[];
}

export const DEFAULT_INBOX_PROJECT_FILTER: InboxProjectFilter = { mode: "exclude", projects: [] };

/** Return whether the filter hides or limits anything. */
export function isProjectFilterActive(filter: InboxProjectFilter): boolean {
  return filter.projects.length > 0;
}

/** Return whether an item filed in `projectName` stays listed under the filter. */
export function passesProjectFilter(filter: InboxProjectFilter, projectName: string): boolean {
  if (!isProjectFilterActive(filter)) return true;
  return filter.projects.includes(projectName) === (filter.mode === "include");
}

/** Read the persisted project filter, falling back to no filtering on bad or missing data. */
export function readInboxProjectFilter(): InboxProjectFilter {
  if (typeof window === "undefined") return DEFAULT_INBOX_PROJECT_FILTER;
  try {
    const raw = window.localStorage.getItem(PROJECT_FILTER_STORAGE_KEY);
    const parsed: unknown = raw === null ? null : JSON.parse(raw);
    if (typeof parsed !== "object" || parsed === null) return DEFAULT_INBOX_PROJECT_FILTER;
    const { mode, projects } = parsed as Record<string, unknown>;
    if (
      (mode !== "include" && mode !== "exclude") ||
      !Array.isArray(projects) ||
      !projects.every((name) => typeof name === "string")
    ) {
      return DEFAULT_INBOX_PROJECT_FILTER;
    }
    return { mode, projects };
  } catch {
    return DEFAULT_INBOX_PROJECT_FILTER;
  }
}

/** Persist the project filter. Swallows quota/access errors. */
export function writeInboxProjectFilter(filter: InboxProjectFilter): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(PROJECT_FILTER_STORAGE_KEY, JSON.stringify(filter));
  } catch {
    // A local view preference; losing it is harmless.
  }
}
