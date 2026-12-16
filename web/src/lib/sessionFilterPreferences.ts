// Device-local owner and archived preferences seed the sidebar on mount.

import { isFeatureEnabled, type ServerInfo } from "./capabilities";

// Earlier builds also saved automatic tab switches. Only v2 records explicit choices.
const OWNER_STORAGE_KEY = "omnigent:sidebar-owner:v2";
const LEGACY_OWNER_STORAGE_KEY = "omnigent:sidebar-owner";
const ARCHIVED_STORAGE_KEY = "omnigent:session-filter";

/**
 * Which slice of sessions the sidebar shows. Mirrors the sidebar's tab
 * vocabulary; kept here so validation and the stored format live together.
 */
export type SessionFilter = "all" | "mine" | "shared" | "archived";
/** Owner selection is independent of whether archived sessions are shown. */
export type SidebarOwnerFilter = Exclude<SessionFilter, "archived">;

export const DEFAULT_SESSION_FILTER = "mine" as const satisfies SessionFilter;

/** The combined key records Archived with either a saved or an automatic owner. */
export function readSidebarArchived(): boolean {
  try {
    const value = window.localStorage.getItem(ARCHIVED_STORAGE_KEY);
    return value === "archived" || value === "archived-auto";
  } catch {
    return false;
  }
}

// Older builds also saved Mine on automatic tab switches. Only carry over explicit choices.
function readLegacyOwner(): "all" | "shared" | null {
  const owner = window.localStorage.getItem(LEGACY_OWNER_STORAGE_KEY);
  if (owner === "none") return "all";
  const value = owner ?? window.localStorage.getItem(ARCHIVED_STORAGE_KEY);
  // Before the owner key existed, Archived showed sessions from every owner.
  if (owner === null && value === "archived") return "all";
  return value === "all" || value === "shared" ? value : null;
}

export function writeSidebarArchived(show: boolean): void {
  try {
    let owner = window.localStorage.getItem(OWNER_STORAGE_KEY);
    if (owner === null) {
      owner = readLegacyOwner();
      if (owner) {
        // Let a failed write abort the toggle so the combined key stays intact.
        window.localStorage.setItem(OWNER_STORAGE_KEY, owner);
      }
    }
    if (show) {
      const value = owner === null ? "archived-auto" : "archived";
      window.localStorage.setItem(ARCHIVED_STORAGE_KEY, value);
    } else window.localStorage.removeItem(ARCHIVED_STORAGE_KEY);
  } catch {
    /* Local preference only. */
  }
}

/** Keep an absent preference distinct so the default can follow server info updates. */
export function readSidebarOwnerFilter(multiUser: boolean): SidebarOwnerFilter | null {
  try {
    const value = window.localStorage.getItem(OWNER_STORAGE_KEY) ?? readLegacyOwner();
    if (value === "all" || value === "mine") return value;
    return value === "shared" && multiUser ? value : null;
  } catch {
    return null;
  }
}

export function resolveSidebarOwnerFilter(
  savedOwner: SidebarOwnerFilter | null,
  info: ServerInfo | "loading",
): SidebarOwnerFilter {
  if (savedOwner !== null) return savedOwner;
  return isFeatureEnabled(info, "sidebar_owner_filter_all_default")
    ? "all"
    : DEFAULT_SESSION_FILTER;
}

export function writeSidebarOwnerFilter(value: SidebarOwnerFilter): void {
  try {
    window.localStorage.setItem(OWNER_STORAGE_KEY, value);
  } catch {
    /* Local preference only. */
  }
}
