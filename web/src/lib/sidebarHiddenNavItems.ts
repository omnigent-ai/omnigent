// Per-device set of the sidebar's promoted nav items (New session, Inbox, ...) the
// user hid. Item IDs are stored, so an item added later shows until it is hidden.

import { useMemo } from "react";
import { createStoredPreference } from "./storedChoicePreference";

export const SIDEBAR_HIDDEN_NAV_ITEMS_STORAGE_KEY = "omnigent:sidebar-hidden-nav-items";

// Sorted and deduplicated, so equal sets are equal strings and nothing hidden is the default.
function serializeHidden(ids: Iterable<string>): string {
  return JSON.stringify([...new Set(ids)].sort());
}

function parseHidden(stored: string): string | undefined {
  let parsed: unknown;
  try {
    parsed = JSON.parse(stored);
  } catch {
    return undefined;
  }
  if (!Array.isArray(parsed)) return undefined;
  return serializeHidden(parsed.filter((id): id is string => typeof id === "string"));
}

const hiddenNavItemsPreference = createStoredPreference(
  SIDEBAR_HIDDEN_NAV_ITEMS_STORAGE_KEY,
  parseHidden,
  serializeHidden([]),
);

/**
 * The IDs the device hides, kept current across windows. IDs of items that aren't on
 * screen (unknown, or behind a flag that is off) stay stored and are ignored by callers.
 */
export function useHiddenSidebarNavItems(): ReadonlySet<string> {
  const stored = hiddenNavItemsPreference.use();
  return useMemo(() => new Set(JSON.parse(stored) as string[]), [stored]);
}

/** Hide or show one item. Storage failures are ignored. */
export function setSidebarNavItemHidden(id: string, hidden: boolean): void {
  const next = new Set(JSON.parse(hiddenNavItemsPreference.read()) as string[]);
  if (hidden) next.add(id);
  else next.delete(id);
  hiddenNavItemsPreference.write(serializeHidden(next));
}
