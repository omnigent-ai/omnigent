// Browser-local fallback for the selected tab in a session's Workspace rail.
// A session's remembered tab and file-opening signals take precedence.

import { useMemo, useSyncExternalStore } from "react";

import {
  resetSessionWorkspaceTabSelections,
  unpinSessionWorkspaceTabs,
} from "./sessionWorkspaceState";

const STORAGE_KEY = "omnigent:default-workspace-tab";
export const PINNED_WORKSPACE_TABS_STORAGE_KEY = "omnigent:pinned-workspace-tabs";

const preferenceListeners = new Set<() => void>();

/** Called after either preference changes, here or in another window. */
export function subscribeWorkspaceTabPreferences(listener: () => void): () => void {
  preferenceListeners.add(listener);
  return () => {
    preferenceListeners.delete(listener);
  };
}

/** Tell subscribers about a same-window write, such as a settings import. */
export function notifyWorkspaceTabPreferencesChanged(): void {
  for (const listener of [...preferenceListeners]) listener();
}

if (typeof window !== "undefined") {
  window.addEventListener("storage", (event) => {
    const key = event.key;
    if (key === null || key === STORAGE_KEY || key === PINNED_WORKSPACE_TABS_STORAGE_KEY) {
      notifyWorkspaceTabPreferencesChanged();
    }
  });
}

export const defaultWorkspaceTabs = ["files", "changes", "github", "subagents", "tasks"] as const;
export type DefaultWorkspaceTab = (typeof defaultWorkspaceTabs)[number];

/** Match today's product default: sessions without remembered state open Files. */
export const DEFAULT_WORKSPACE_TAB: DefaultWorkspaceTab = "files";

/** Return whether a string is one of the selectable default Workspace tabs. */
export function isDefaultWorkspaceTab(
  value: string | null | undefined,
): value is DefaultWorkspaceTab {
  return defaultWorkspaceTabs.some((tab) => tab === value);
}

/** Normalize unknown persisted values to the backwards-compatible Files default. */
export function normalizeDefaultWorkspaceTab(
  value: string | null | undefined,
): DefaultWorkspaceTab {
  return isDefaultWorkspaceTab(value) ? value : DEFAULT_WORKSPACE_TAB;
}

/** Read the default Workspace tab without letting storage failures break app boot. */
export function readDefaultWorkspaceTab(): DefaultWorkspaceTab {
  if (typeof window === "undefined") return DEFAULT_WORKSPACE_TAB;
  try {
    return normalizeDefaultWorkspaceTab(window.localStorage.getItem(STORAGE_KEY));
  } catch {
    return DEFAULT_WORKSPACE_TAB;
  }
}

/** Apply a changed default to existing chats; subsequent manual tab choices are remembered. */
export function writeDefaultWorkspaceTab(value: DefaultWorkspaceTab): void {
  if (typeof window === "undefined") return;
  try {
    const normalized = normalizeDefaultWorkspaceTab(value);
    const previous = readDefaultWorkspaceTab();
    if (normalized === DEFAULT_WORKSPACE_TAB) {
      window.localStorage.removeItem(STORAGE_KEY);
    } else {
      window.localStorage.setItem(STORAGE_KEY, normalized);
    }
    if (normalized !== previous) {
      resetSessionWorkspaceTabSelections();
      notifyWorkspaceTabPreferencesChanged();
    }
  } catch {
    // localStorage quota or access errors shouldn't break settings.
  }
}

/** The classic panel and the tabs sidebar share the pins but not their default. */
export type WorkspaceTabsLayout = "classic" | "tabs";

/** Pins before the user chooses: every page in the classic panel, none in the tabs sidebar. */
function unsetPinnedWorkspaceTabs(layout: WorkspaceTabsLayout): DefaultWorkspaceTab[] {
  return layout === "tabs" ? [] : [...defaultWorkspaceTabs];
}

/** The pages pinned on this device, or `layout`'s default until the user chooses. */
export function readPinnedWorkspaceTabs(
  layout: WorkspaceTabsLayout = "classic",
): DefaultWorkspaceTab[] {
  try {
    const raw = window.localStorage.getItem(PINNED_WORKSPACE_TABS_STORAGE_KEY);
    if (raw !== null) {
      const value: unknown = JSON.parse(raw);
      if (Array.isArray(value)) {
        return defaultWorkspaceTabs.filter((tab) => value.includes(tab));
      }
    }
  } catch {
    // Missing or inaccessible storage keeps the product defaults.
  }
  return unsetPinnedWorkspaceTabs(layout);
}

/**
 * Store the choice even when it matches a default, so it never reads as unset. Sessions
 * lose only the pages that were pinned in `layout`, the layout the user changed it from.
 */
export function writePinnedWorkspaceTabs(
  tabs: readonly DefaultWorkspaceTab[],
  layout: WorkspaceTabsLayout = "classic",
): void {
  try {
    const next = defaultWorkspaceTabs.filter((tab) => tabs.includes(tab));
    const previous = readPinnedWorkspaceTabs(layout);
    window.localStorage.setItem(PINNED_WORKSPACE_TABS_STORAGE_KEY, JSON.stringify(next));
    unpinSessionWorkspaceTabs(previous.filter((tab) => !next.includes(tab)));
    notifyWorkspaceTabPreferencesChanged();
  } catch {
    // Storage failures must not break settings.
  }
}

/** Forget the choice, so each layout shows its default pins again, as seen in `layout`. */
export function resetPinnedWorkspaceTabs(layout: WorkspaceTabsLayout = "classic"): void {
  try {
    const previous = readPinnedWorkspaceTabs(layout);
    window.localStorage.removeItem(PINNED_WORKSPACE_TABS_STORAGE_KEY);
    const next = readPinnedWorkspaceTabs(layout);
    unpinSessionWorkspaceTabs(previous.filter((tab) => !next.includes(tab)));
    notifyWorkspaceTabPreferencesChanged();
  } catch {
    // Storage failures must not break settings.
  }
}

/** Pin one built-in Workspace page if it is not already pinned. */
export function pinWorkspaceTab(tab: DefaultWorkspaceTab): void {
  const current = readPinnedWorkspaceTabs();
  if (current.includes(tab)) return;
  writePinnedWorkspaceTabs([...current, tab]);
}

/** Unpin one built-in Workspace page if it is currently pinned. */
export function unpinWorkspaceTab(tab: DefaultWorkspaceTab): void {
  const current = readPinnedWorkspaceTabs();
  if (!current.includes(tab)) return;
  writePinnedWorkspaceTabs(current.filter((item) => item !== tab));
}

/** Unpinned pages only open after an explicit selection or deep link. */
export function readInitialWorkspaceTab(
  layout: WorkspaceTabsLayout = "classic",
): DefaultWorkspaceTab | null {
  const pinned = readPinnedWorkspaceTabs(layout);
  const preferred = readDefaultWorkspaceTab();
  return pinned.includes(preferred) ? preferred : (pinned[0] ?? null);
}

function readPreferencesSnapshotKey(layout: WorkspaceTabsLayout): string {
  return `${readPinnedWorkspaceTabs(layout).join(",")}|${readDefaultWorkspaceTab()}`;
}

/** Live Workspace tab pinning and default-tab preferences for React views. */
export function useWorkspaceTabPreferences(layout: WorkspaceTabsLayout = "classic"): {
  defaultTab: DefaultWorkspaceTab;
  pinnedTabs: DefaultWorkspaceTab[];
  initialTab: DefaultWorkspaceTab | null;
} {
  const key = useSyncExternalStore(
    subscribeWorkspaceTabPreferences,
    () => readPreferencesSnapshotKey(layout),
    () => readPreferencesSnapshotKey(layout),
  );
  return useMemo(() => {
    const [rawPinned, rawDefault] = key.split("|");
    const pinnedTabs = rawPinned ? rawPinned.split(",").filter(isDefaultWorkspaceTab) : [];
    const defaultTab = normalizeDefaultWorkspaceTab(rawDefault);
    const initialTab = pinnedTabs.includes(defaultTab) ? defaultTab : (pinnedTabs[0] ?? null);
    return { defaultTab, pinnedTabs, initialTab };
  }, [key]);
}
