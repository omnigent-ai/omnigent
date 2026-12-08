// Device-local owner and archived preferences seed the sidebar on mount.

const STORAGE_KEY = "omnigent:session-filter";

/**
 * Which slice of sessions the sidebar shows. Mirrors the sidebar's tab
 * vocabulary; kept here so validation and the stored format live together.
 */
export type SessionFilter = "all" | "mine" | "shared" | "archived";
/** Owner selection is independent of whether archived sessions are shown. */
export type SidebarOwnerFilter = Exclude<SessionFilter, "archived"> | "none";
// One default for new viewers; changing it leaves saved owner choices intact.
export const DEFAULT_SIDEBAR_OWNER = "mine" as const satisfies SidebarOwnerFilter;

export const DEFAULT_SESSION_FILTER: SessionFilter = DEFAULT_SIDEBAR_OWNER;

const SESSION_FILTERS = new Set<string>(["all", "mine", "shared", "archived"]);

/**
 * Read the persisted session filter. Returns {@link DEFAULT_SESSION_FILTER}
 * when nothing is stored, on a server render (no `window`), when storage is
 * inaccessible, or when the stored value isn't a filter this build knows —
 * never throws, so a corrupt or stale entry can't strand the viewer on a slice
 * the menu can't show.
 *
 * `multiUser` mirrors the sidebar's own gate: a loopback-only server has one
 * user, so "Shared with me" is dropped from the menu there. A "shared" value
 * stored against a multi-user server therefore falls back to the default
 * rather than scoping the list to a slice with no menu entry to leave it by.
 */
export function readSessionFilter(multiUser: boolean): SessionFilter {
  if (typeof window === "undefined") return DEFAULT_SESSION_FILTER;
  let raw: string | null;
  try {
    raw = window.localStorage.getItem(STORAGE_KEY);
  } catch {
    return DEFAULT_SESSION_FILTER;
  }
  if (raw === null || !SESSION_FILTERS.has(raw)) return DEFAULT_SESSION_FILTER;
  if (raw === "shared" && !multiUser) return DEFAULT_SESSION_FILTER;
  return raw as SessionFilter;
}

/**
 * Persist the session filter. Swallows quota/access errors so a failed write
 * can't break the sidebar.
 */
export function writeSessionFilter(value: SessionFilter): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(STORAGE_KEY, value);
  } catch {
    // The filter is a local view preference; losing it is harmless.
  }
}

const OWNER_STORAGE_KEY = "omnigent:sidebar-owner";

export function readSidebarOwnerFilter(multiUser: boolean): SidebarOwnerFilter {
  try {
    const value = window.localStorage.getItem(OWNER_STORAGE_KEY);
    if (["all", "mine", "shared", "none"].includes(value ?? ""))
      return value === "shared" && !multiUser
        ? DEFAULT_SIDEBAR_OWNER
        : (value as SidebarOwnerFilter);
  } catch {
    return DEFAULT_SIDEBAR_OWNER;
  }
  const previous = readSessionFilter(multiUser);
  // The former Archived view included accessible sessions from every owner.
  return previous === "archived" ? "all" : previous;
}

export function writeSidebarOwnerFilter(value: SidebarOwnerFilter): void {
  try {
    window.localStorage.setItem(OWNER_STORAGE_KEY, value);
  } catch {
    /* Local preference only. */
  }
}
