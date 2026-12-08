// Space tabs in the tabs sidebar: how a space's tab place maps to the key the spaces code
// names it by, and how the session's shown spaces and its space tabs keep each other current.

import { SPACE_DRAFT_KEY, type SpaceRailNewItem } from "@/spaces/ui/SpaceRailTabs";
import { spaceIdFromRailKey, spaceRailKey } from "@/spaces/host/spaceSession";

import type { NewTabSpace } from "./newTabEntries";
import type { WorkspacePlace } from "./workspacePlace";
import type { WorkspaceTab } from "./workspaceTab";

export type SpacePlace = Extract<WorkspacePlace, { kind: "space" }>;

/** The key the spaces code names a space tab by: `space:<id>`, or the New space draft's. */
export function spaceTabKey(place: SpacePlace): string {
  return place.id === undefined ? SPACE_DRAFT_KEY : spaceRailKey(place.id);
}

/** The place of the space tab the spaces code names `key`, or null for a key that isn't one. */
export function spaceTabPlace(key: string): SpacePlace | null {
  if (key === SPACE_DRAFT_KEY) return { kind: "space" };
  const id = spaceIdFromRailKey(key);
  return id === null || id === "" ? null : { kind: "space", id };
}

/** The key of the space `tab` shows, or null for a tab of another kind. */
export function spaceKeyOfTab(tab: WorkspaceTab): string | null {
  return tab.place.kind === "space" ? spaceTabKey(tab.place) : null;
}

/** What the session's spaces and its space tabs were when last compared. */
export interface SpaceTabsSeen {
  /** The keys of the spaces shown beside the session, the New space draft included. */
  listed: readonly string[];
  /** The keys of the session's space tabs. */
  tabs: readonly string[];
}

export interface SpaceTabsSync {
  /** Spaces newly shown beside the session, which get a tab. */
  open: string[];
  /** Space tabs whose space is no longer shown beside the session. */
  remove: string[];
  /** Spaces whose tab the viewer closed, which stop showing beside the session. */
  hide: string[];
  /** Spaces whose tab the viewer brought back, which show beside the session again. */
  show: string[];
}

const without = (keys: readonly string[], others: readonly string[]) =>
  keys.filter((key) => !others.includes(key));

/**
 * What to change so the session's space tabs and its shown spaces agree. Each side follows the
 * other's changes since `previous`: a space shown elsewhere opens a tab, and a tab closed here
 * hides its space. With nothing seen yet (a session's first load) the shown spaces win.
 */
export function planSpaceTabsSync(
  previous: SpaceTabsSeen | null,
  listed: readonly string[],
  tabs: readonly string[],
): SpaceTabsSync {
  if (previous === null) {
    return { open: without(listed, tabs), remove: without(tabs, listed), hide: [], show: [] };
  }
  const shownSince = without(listed, previous.listed);
  const hiddenSince = without(previous.listed, listed);
  const openedSince = without(tabs, previous.tabs);
  const closedSince = without(previous.tabs, tabs);
  return {
    open: without(shownSince, tabs),
    // A tab the viewer opened again since stays; its show is on its way.
    remove: hiddenSince.filter((key) => tabs.includes(key) && !openedSince.includes(key)),
    hide: closedSince.filter((key) => listed.includes(key)),
    show: without(openedSince, listed),
  };
}

/**
 * The shown spaces as the session will have them once its pending hides and shows land: the
 * server's list with each space's latest requested visibility (`requested`) over it.
 */
export function withRequested(
  listed: readonly string[],
  requested: ReadonlyMap<string, boolean>,
): string[] {
  const kept = listed.filter((key) => requested.get(key) !== false);
  const added = [...requested].flatMap(([key, shown]) =>
    shown && !kept.includes(key) ? [key] : [],
  );
  return [...kept, ...added];
}

const NEW_SPACE_ITEM = "new-space";
const SHOW_SPACE_ITEM_PREFIX = "show-space:";

/**
 * The New tab page's space rows, from the items the classic sidebar's "Open new" menu lists:
 * New space where the viewer can build one, then every space the session can show.
 */
export function newTabSpaces(items: readonly SpaceRailNewItem[]): NewTabSpace[] {
  return items.flatMap((item): NewTabSpace[] => {
    if (item.key === NEW_SPACE_ITEM) return [{ label: item.label }];
    if (!item.key.startsWith(SHOW_SPACE_ITEM_PREFIX)) return [];
    const id = item.key.slice(SHOW_SPACE_ITEM_PREFIX.length);
    return [{ id, label: item.label, ...(item.detail ? { detail: item.detail } : {}) }];
  });
}
