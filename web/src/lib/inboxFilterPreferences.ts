// Persisted, per-device preference for which Inbox tab is selected ("All" /
// "Awaiting response" / "Omni Advisor"), so a viewer who only wants approvals
// lands on that view after a reload. A stored "unread" from the removed Unread
// tab is unknown now and falls back to "All".

const STORAGE_KEY = "omnigent:inbox-filter";

/** Which slice of the Inbox is shown. */
export type InboxFilter = "all" | "awaiting" | "advisor" | "later" | "closed";

export const DEFAULT_INBOX_FILTER: InboxFilter = "all";

const INBOX_FILTERS = new Set<string>(["all", "awaiting", "advisor", "later", "closed"]);
/** Tabs of what has left the open list; a return visit starts from what is open. */
const NOT_KEPT = new Set<string>(["later", "closed"]);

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
    return raw !== null && !NOT_KEPT.has(raw) && isInboxFilter(raw) ? raw : DEFAULT_INBOX_FILTER;
  } catch {
    return DEFAULT_INBOX_FILTER;
  }
}

/** Persist the Inbox tab. Swallows quota/access errors. */
export function writeInboxFilter(value: InboxFilter): void {
  if (typeof window === "undefined" || NOT_KEPT.has(value)) return;
  try {
    window.localStorage.setItem(STORAGE_KEY, value);
  } catch {
    // A local view preference; losing it is harmless.
  }
}
