// What every workspace sidebar does with its tabs, whoever hosts it: close, close others,
// reopen, move and step, from the strip, its menus, ⌘K and the chords, with focus kept in
// the sidebar after a keyboard close. A host adds only what its tabs need, such as the
// session's shells closing as one split.

import { type KeyboardEvent, useLayoutEffect, useRef } from "react";

import type { DesktopCommandEvent } from "@/lib/desktopCommands";
import { matchesShortcut, type ShortcutId } from "@/lib/shortcuts/registry";
import type { DefaultWorkspaceTab } from "@/lib/workspaceTabPreferences";
import { type CommandAvailability, isCommandAvailable } from "@/store/paletteCommands";

import {
  FULL_STRIP_REOPEN_REASON,
  FULL_STRIP_SWITCH_APP_REASON,
  PINNED_SWITCH_APP_REASON,
  UNSUPPORTED_SWITCH_APP_REASON,
  tabActionCommandFor,
  type WorkspaceTabAction,
  type WorkspaceTabActionCommand,
  type WorkspaceTabGroupCloseAction,
  type WorkspaceTabListFacts,
  workspaceTabActionCommands,
} from "../workspaceCommands/model";
import {
  useWorkspaceTabChords,
  type WorkspaceTabRunOrigin,
} from "../workspaceCommands/useWorkspaceTabChords";
import {
  isFocusInWorkspaceSidebar,
  keepSidebarFocusAfterClose,
} from "../workspaceTabs/keepSidebarFocus";
import type { TabStripWidth } from "../workspaceTabs/useTabStripWidth";
import { isPinnedTab } from "../workspaceTabs/pinnedTabs";
import { groupClosesOf, type TabGroupId } from "../workspaceTabs/tabGroups";
import { useWorkspaceTabStepping } from "../workspaceTabs/useWorkspaceTabStepping";
import { setPinnedForEverySession } from "../workspaceTabs/workspaceTabSettings";
import type { StripTabMenuItem } from "../workspaceTabs/WorkspaceStripTab";
import type { TabId } from "../workspaceTabs/workspacePlace";
import { isUnknownTab, type WorkspaceTab } from "../workspaceTabs/workspaceTab";
import { MAX_WORKSPACE_TABS } from "../workspaceTabs/workspaceTabsPersistence";
import {
  isBatchClosable,
  isOnlyEmptyNewTab,
  newTabPageRefusal,
  type WorkspaceTabsStore,
} from "../workspaceTabs/workspaceTabsStore";

/** Chords only the focused strip handles, so their ⌘K rows carry none; the menu still shows them. */
const STRIP_TAB_SHORTCUTS: Partial<Record<WorkspaceTabAction, ShortcutId>> = {
  "move-left": "workspace.moveTabLeft",
  "move-right": "workspace.moveTabRight",
};

/** How a tab's close treats its resource, as `WorkspaceTabsStore.close` takes it. */
export type TabCloseSteps = Parameters<WorkspaceTabsStore["close"]>[1];

export interface WorkspaceSidebarTabActionsOptions {
  store: WorkspaceTabsStore;
  /** Scopes the ⌘K rows and binds the chords; null binds nothing, such as while starting. */
  scopeId: string | null;
  stripWidth: TabStripWidth;
  /** The sidebar is on screen; the strip's actions wait for it. */
  sidebarOpen: boolean;
  /** The strip's entries in order, which Previous and Next Sidebar Tab step through. */
  entryIds: readonly TabId[];
  /** The entry the strip shows selected. */
  selectedEntryId: TabId | null;
  /** The tab strip entry `entryId` shows, where one tab shows as several; itself otherwise. */
  tabOfEntry?: (entryId: TabId) => TabId;
  /** The selected tab's name, so Close names what it closes. */
  selectedLabel?: string;
  /** Why a tab can't close; absent when it can. */
  closeRefusalFor?: (tabId: TabId) => string | undefined;
  /** Whether this user may close `tab` at all, such as a shell without edit access. */
  canClose?: (tab: WorkspaceTab) => boolean;
  /** How closing `tab` treats its resource, such as a shell ending first. */
  closeStepsFor?: (tab: WorkspaceTab) => TabCloseSteps;
  /** Releases what closing others leaves behind, such as a browser view. */
  releaseFor?: (tab: WorkspaceTab) => (() => Promise<boolean>) | undefined;
  /**
   * Closes the strip entry `tabId` stands for when the host shows several tabs as one, such as
   * a split, returning the close; null to close it as a tab. Used by Close tab and its chord.
   */
  closeEntry?: (tabId: TabId, source?: "pointer") => Promise<{ ok: boolean }> | null;
  /**
   * Moves the strip entry `tabId` is in one entry over, with every tab it stands for, where the
   * host shows several tabs as one; true once handled, even with no entry to move past, and
   * false to move it as a tab. Used by Move Tab Left and Right, their chords and the menu.
   */
  moveEntry?: (tabId: TabId, delta: -1 | 1) => boolean;
  /**
   * Selects strip entry `entryId` where the host shows one tab as several entries, such as the
   * Chrome browser's own tabs; true once handled, false to select it as a tab.
   */
  selectEntry?: (entryId: TabId) => boolean;
  /** The actions only some hosts offer. */
  offers?: {
    newTab?: () => void;
    searchTabs?: () => void;
    /** Shows a tab as a pane beside the chat; `refusalFor` says why a tab can't. */
    openAsPane?: { open: (tabId: TabId) => void; refusalFor: (tabId: TabId) => string | undefined };
  };
  /** Offers Pin and Unpin, for a strip that shows pinned tabs; `refusalFor` says why a tab can't. */
  pinning?: { refusalFor?: (tabId: TabId) => string | undefined };
  /** Offers pinning a settings page's tab for every session, for a strip that follows Settings. */
  settingsPins?: { pinned: readonly DefaultWorkspaceTab[] };
  /**
   * Offers closing a group of tabs at once, for a tab list that groups them: the group each
   * tab is listed under, and whether a pull request tab's PR has merged.
   */
  tabGroups?: {
    groupOf: (tab: WorkspaceTab) => TabGroupId;
    merged: (tab: WorkspaceTab) => boolean;
  };
  /** Puts the sidebar on screen, as reopening a tab does. */
  onReveal?: () => void;
  /** Whether the desktop app's Close (⌘W) is the sidebar's, to close its selected tab. */
  ownsDesktopClose?: (event: DesktopCommandEvent) => boolean;
  /**
   * Tabs the sidebar doesn't show, such as one shown as a pane: they're never the selected tab
   * here, and the counts and commands leave them out.
   */
  isHidden?: (tabId: TabId) => boolean;
}

/** A menu row's disabled state for `availability`, with why it can't run when there's a reason. */
function unavailableRow(availability: CommandAvailability): {
  disabled: boolean;
  description?: string;
} {
  if (availability.available) return { disabled: false };
  return availability.reason === undefined
    ? { disabled: true }
    : { disabled: true, description: availability.reason };
}

function focusStripTab(tabId: TabId) {
  document.querySelector<HTMLElement>(`[data-workspace-tab-id="${tabId}"]`)?.focus();
}

export function useWorkspaceSidebarTabActions(options: WorkspaceSidebarTabActionsOptions) {
  const {
    store,
    scopeId,
    stripWidth,
    sidebarOpen,
    entryIds,
    selectedEntryId,
    tabOfEntry = (entryId) => entryId,
    selectedLabel,
    closeRefusalFor,
    canClose = () => true,
    closeStepsFor,
    releaseFor,
    closeEntry,
    moveEntry,
    selectEntry,
    offers = {},
    pinning,
    settingsPins,
    tabGroups,
    onReveal,
    isHidden = () => false,
  } = options;
  const snapshot = store.snapshot();
  const { canReopen } = snapshot;
  // The entry the strip shows selected as it last rendered, which a keyboard close focuses.
  const shownEntryId = useRef(selectedEntryId);
  useLayoutEffect(() => {
    shownEntryId.current = selectedEntryId;
  });
  const tabs = snapshot.tabs.filter((tab) => !isHidden(tab.id));
  const selectedTabId =
    snapshot.selectedTabId !== null && !isHidden(snapshot.selectedTabId)
      ? snapshot.selectedTabId
      : null;

  // A close by the × or a middle click holds tab widths while the pointer stays on the strip.
  // `fromSidebar` is what the ⌘W that asked for the close knew, where the page's focus is stale.
  const closeTab = (tabId: TabId, source?: "pointer", fromSidebar?: boolean) => {
    if (source === "pointer") stripWidth.closedByPointer();
    else stripWidth.closedByKeyboard();
    const tab = store.findTab(tabId);
    if (tab && !canClose(tab)) return;
    const closing = store.close(tabId, tab && closeStepsFor ? closeStepsFor(tab) : {});
    keepFocusAfterKeyboardClose(closing, source, fromSidebar);
  };
  // A pointer close keeps the strip still under the pointer, so only a keyboard close moves focus.
  const keepFocusAfterKeyboardClose = (
    closing: Promise<{ ok: boolean }>,
    source: "pointer" | undefined,
    fromSidebar: boolean | undefined,
  ) => {
    if (source === "pointer") return;
    void keepSidebarFocusAfterClose(
      closing,
      () => shownEntryId.current ?? store.snapshot().selectedTabId,
      fromSidebar ?? isFocusInWorkspaceSidebar(),
    );
  };
  // The tab the strip shows for `tabId`: a split closes as one, keeping focus as a tab's close does.
  const closeVisibleTab = (tabId: TabId, source?: "pointer", fromSidebar?: boolean) => {
    const inSidebar = fromSidebar ?? isFocusInWorkspaceSidebar();
    const closing = closeEntry?.(tabId, source) ?? null;
    if (closing === null) closeTab(tabId, source, inSidebar);
    else keepFocusAfterKeyboardClose(closing, source, inSidebar);
  };
  // Shells stay: closing others shouldn't end every shell with a dialog each.
  const closeOtherTabs = (keepTabId: TabId) => {
    if (isHidden(keepTabId)) return;
    // Only the tabs this sidebar shows and this user may close: one shown as a pane stays with
    // its pane, and the Chrome browser stays while Draw holds it.
    const spared = (tabId: TabId) => {
      const tab = store.findTab(tabId);
      return isHidden(tabId) || (tab !== undefined && !canClose(tab));
    };
    void store.closeOthers(keepTabId, releaseFor ?? (() => undefined), spared);
  };
  // Past its neighbour in the strip, stepping over tabs the sidebar doesn't show.
  const moveTab = (tabId: TabId, delta: -1 | 1) => {
    if (isHidden(tabId) || moveEntry?.(tabId, delta)) return;
    const all = store.tabs();
    const shown = all.filter((tab) => !isHidden(tab.id));
    const neighbour = shown[shown.findIndex((tab) => tab.id === tabId) + delta];
    if (!neighbour) return;
    store.move(
      tabId,
      all.findIndex((tab) => tab.id === neighbour.id),
    );
  };
  const togglePin = (tabId: TabId) => {
    const tab = store.findTab(tabId);
    if (!tab || isHidden(tabId) || pinning?.refusalFor?.(tabId)) return;
    store.setPinned([tabId], !isPinnedTab(tab));
    // The tab moves to the other group and mounts again there, taking the focus it or its
    // menu had along with it; give it back, unless something else has taken it since.
    requestAnimationFrame(() => {
      const focused = document.activeElement;
      if (focused && focused !== document.body && focused.isConnected) return;
      focusStripTab(tabId);
    });
  };
  // Why `tab` can't give its place to a New tab: it can't, it's pinned, Reopen would find no
  // room for it in a full sidebar, or it can't close.
  const switchAppRefusalFor = (tab: WorkspaceTab): string | undefined =>
    newTabPageRefusal(tab) ??
    (isPinnedTab(tab) ? PINNED_SWITCH_APP_REASON : undefined) ??
    (snapshot.tabs.length >= MAX_WORKSPACE_TABS ? FULL_STRIP_SWITCH_APP_REASON : undefined) ??
    closeRefusalFor?.(tab.id);
  // The same for a tab by ID; a tab saved by a newer app has a record but isn't one it can switch.
  const switchAppRefusalForId = (tabId: TabId): string | undefined => {
    const tab = store.findTab(tabId);
    if (tab) return switchAppRefusalFor(tab);
    return snapshot.tabs.some((record) => record.id === tabId)
      ? UNSUPPORTED_SWITCH_APP_REASON
      : undefined;
  };
  // Closes the tab as Close does, so Reopen closed tab brings it back, with a New tab in its spot.
  const switchApp = (tabId: TabId) => {
    const tab = store.findTab(tabId);
    if (!tab || isHidden(tabId) || !canClose(tab) || switchAppRefusalFor(tab) !== undefined) return;
    const steps = closeStepsFor ? closeStepsFor(tab) : {};
    void store.close(tabId, { ...steps, newTabInPlace: true });
  };
  const reopenClosedTab = () => {
    if (store.reopenClosed() !== null) onReveal?.();
  };
  // What each group close takes: the tabs shown here that this user may close and that close
  // as a group, so pinned tabs and shells stay.
  const groupCloseTargets = (() => {
    if (!tabGroups) return undefined;
    const targets: Record<WorkspaceTabGroupCloseAction, TabId[]> = {
      "close-merged-pull-requests": [],
      "close-pull-request-tabs": [],
      "close-file-tabs": [],
      "close-page-tabs": [],
    };
    for (const tab of tabs) {
      if (isUnknownTab(tab) || !isBatchClosable(tab) || !canClose(tab)) continue;
      for (const action of groupClosesOf(tabGroups.groupOf(tab), tabGroups.merged(tab))) {
        targets[action].push(tab.id);
      }
    }
    return targets;
  })();
  const closeGroup = (action: WorkspaceTabGroupCloseAction) => {
    const targetIds = groupCloseTargets?.[action];
    if (!targetIds?.length) return;
    void store.closeMany(targetIds, releaseFor ?? (() => undefined));
  };

  // Moves and Close Others go by the strip's tabs, a split being one, as do a tab's entries.
  // The pinned edge counts only the pins among them, as a strip that filters its tabs leaves
  // other pins out.
  const entryTabIds = [...new Set(entryIds.map(tabOfEntry))];
  const tabIndexOf = (entryId: TabId) =>
    entryIds.includes(entryId) ? entryTabIds.indexOf(tabOfEntry(entryId)) : -1;
  const selectedIndex = selectedEntryId === null ? -1 : tabIndexOf(selectedEntryId);
  const selectedTab = selectedTabId === null ? undefined : store.findTab(selectedTabId);
  const entryTabIdSet = new Set(entryTabIds);
  const facts: WorkspaceTabListFacts = {
    canReopen,
    // A full strip has no room for a closed tab, which may well be there.
    ...(snapshot.tabs.length >= MAX_WORKSPACE_TABS
      ? { reopenRefusal: FULL_STRIP_REOPEN_REASON }
      : {}),
    pinnedCount: tabs.filter((tab) => entryTabIdSet.has(tab.id) && isPinnedTab(tab)).length,
    selectedPinned: selectedTab !== undefined && isPinnedTab(selectedTab),
    selectedPinRefusal: selectedTabId === null ? undefined : pinning?.refusalFor?.(selectedTabId),
    selectedIndex,
    tabCount: entryTabIds.length,
    sidebarOpen,
    selectedCloseRefusal: selectedTabId === null ? undefined : closeRefusalFor?.(selectedTabId),
    selectedIsOnlyEmptyNewTab: selectedTabId !== null && isOnlyEmptyNewTab(tabs, selectedTabId),
    selectedLabel,
    ...(groupCloseTargets
      ? {
          groupCloseCounts: Object.fromEntries(
            Object.entries(groupCloseTargets).map(([action, ids]) => [action, ids.length]),
          ) as Record<WorkspaceTabGroupCloseAction, number>,
        }
      : {}),
    selectedPaneRefusal:
      selectedTabId === null ? undefined : offers.openAsPane?.refusalFor(selectedTabId),
    selectedSwitchAppRefusal:
      selectedTabId === null ? undefined : switchAppRefusalForId(selectedTabId),
  };
  const commands = workspaceTabActionCommands(facts).filter(
    (command) =>
      (command.action !== "new-tab" || offers.newTab !== undefined) &&
      (command.action !== "search-tabs" || offers.searchTabs !== undefined) &&
      (command.action !== "open-as-pane" || offers.openAsPane !== undefined) &&
      (command.action !== "toggle-pin" || pinning !== undefined),
  );
  // A tab's menu shows the chord of the command each row matches, from the registry.
  const shortcutFor = (action: WorkspaceTabAction): ShortcutId | undefined =>
    commands.find((command) => command.action === action)?.shortcut ?? STRIP_TAB_SHORTCUTS[action];

  const run = (command: WorkspaceTabActionCommand, origin?: WorkspaceTabRunOrigin) => {
    if (!isCommandAvailable(command.availability)) return;
    switch (command.action) {
      case "new-tab":
        offers.newTab?.();
        return;
      case "close-tab":
        if (selectedTabId !== null) {
          closeVisibleTab(selectedTabId, undefined, origin?.fromWorkspaceSidebar);
        }
        return;
      case "reopen":
        reopenClosedTab();
        return;
      case "close-others":
        if (selectedTabId !== null) closeOtherTabs(selectedTabId);
        return;
      case "switch-app":
        if (selectedTabId !== null) switchApp(selectedTabId);
        return;
      case "move-left":
        if (selectedTabId !== null) moveTab(selectedTabId, -1);
        return;
      case "move-right":
        if (selectedTabId !== null) moveTab(selectedTabId, 1);
        return;
      case "toggle-pin":
        if (selectedTabId !== null) togglePin(selectedTabId);
        return;
      case "open-as-pane":
        if (selectedTabId !== null) offers.openAsPane?.open(selectedTabId);
        return;
      case "search-tabs":
        offers.searchTabs?.();
        return;
      case "close-merged-pull-requests":
      case "close-pull-request-tabs":
      case "close-file-tabs":
      case "close-page-tabs":
        closeGroup(command.action);
        return;
    }
  };

  // New, Close and Reopen also have chords, which work with the sidebar closed too.
  useWorkspaceTabChords({
    conversationId: scopeId,
    commands,
    facts,
    run,
    ownsDesktopClose: options.ownsDesktopClose,
  });
  // ⌘⇧[ / ⌘⇧] step the strip's entries.
  useWorkspaceTabStepping({
    entryIds,
    selectedId: selectedEntryId,
    onSelect: (entryId) => {
      if (!selectEntry?.(entryId)) store.select(entryId);
      onReveal?.();
    },
    enabled: scopeId !== null,
  });

  // ── Strip keyboard: ⌥⇧←/→ moves the focused tab ──
  // `entryId` is the strip entry with focus where one tab shows as several.
  const handleTabKeyDown = (
    event: KeyboardEvent<HTMLButtonElement>,
    tabId: TabId,
    entryId: TabId = tabId,
  ) => {
    const left = matchesShortcut(event.nativeEvent, "workspace.moveTabLeft");
    if (!left && !matchesShortcut(event.nativeEvent, "workspace.moveTabRight")) return;
    event.preventDefault();
    event.stopPropagation();
    moveTab(tabId, left ? -1 : 1);
    requestAnimationFrame(() => focusStripTab(entryId));
  };

  /**
   * The menu every ordinary tab shows: close it or the others, move it, reopen one. From strip
   * entry `entryId` of a tab shown as several, Close closes that entry.
   */
  const menuItemsFor = (
    tabId: TabId,
    label: string,
    closable: boolean,
    entryId: TabId = tabId,
  ): StripTabMenuItem[] => {
    // A tab the sidebar doesn't show has no sidebar menu: its pane has its own.
    if (isHidden(tabId)) return [];
    // This tab's own commands, so its rows read as the menus and ⌘K do, and Close names it
    // even while another tab is selected.
    const rowTab = store.findTab(tabId);
    const rowCommands = workspaceTabActionCommands({
      ...facts,
      // Its place among the strip's tabs, which Move Left and Right go by, a split being one.
      selectedIndex: tabIndexOf(entryId),
      selectedLabel: label,
      selectedPinned: rowTab !== undefined && isPinnedTab(rowTab),
      selectedPinRefusal: pinning?.refusalFor?.(tabId),
      selectedPaneRefusal: offers.openAsPane?.refusalFor(tabId),
      selectedSwitchAppRefusal: switchAppRefusalForId(tabId),
    });
    const rowCommand = (action: WorkspaceTabAction) => tabActionCommandFor(rowCommands, action);
    const settingsPage = settingsPins ? store.settingsPageOf(tabId) : undefined;
    const pinnedInSettings =
      settingsPage !== undefined && settingsPins?.pinned.includes(settingsPage) === true;
    const menuLabel = (action: WorkspaceTabAction) =>
      tabActionCommandFor(rowCommands, action).menuLabel;
    return [
      {
        id: "close",
        label: menuLabel("close-tab"),
        disabled: !closable,
        shortcut: shortcutFor("close-tab"),
        // From the tab's own menu, which has focus as it runs: the close is the sidebar's.
        onSelect: () => closeVisibleTab(entryId, undefined, true),
      },
      {
        id: "close-others",
        label: menuLabel("close-others"),
        disabled: tabs.length < 2,
        onSelect: () => closeOtherTabs(tabId),
      },
      // Hidden on tabs that can't show the New tab page: bound tabs, or ones already there.
      ...(isCommandAvailable(rowCommand("switch-app").availability)
        ? [
            {
              id: "switch-app",
              label: menuLabel("switch-app"),
              disabled: false,
              onSelect: () => switchApp(tabId),
              separatorBefore: true,
            },
          ]
        : []),
      // Offered where the session's view can show the tab beside the chat.
      ...(offers.openAsPane
        ? [
            {
              id: "open-as-pane",
              label: menuLabel("open-as-pane"),
              ...unavailableRow(rowCommand("open-as-pane").availability),
              onSelect: () => offers.openAsPane?.open(tabId),
              separatorBefore: true,
            },
          ]
        : []),
      // Split shells can't be pinned, so their menu has no row for it.
      ...(pinning && !pinning.refusalFor?.(tabId)
        ? [
            {
              id: "toggle-pin",
              label: menuLabel("toggle-pin"),
              disabled: false,
              onSelect: () => togglePin(tabId),
              separatorBefore: true,
            },
          ]
        : []),
      // A page with a Sidebar tabs setting changes that setting, as Settings does.
      ...(settingsPage !== undefined
        ? [
            {
              id: "toggle-settings-pin",
              label: pinnedInSettings ? "Unpin for every session" : "Pin for every session",
              disabled: false,
              onSelect: () => setPinnedForEverySession(settingsPage, !pinnedInSettings),
            },
          ]
        : []),
      {
        id: "move-left",
        label: menuLabel("move-left"),
        disabled: !isCommandAvailable(rowCommand("move-left").availability),
        shortcut: shortcutFor("move-left"),
        onSelect: () => moveTab(tabId, -1),
        separatorBefore: true,
      },
      {
        id: "move-right",
        label: menuLabel("move-right"),
        disabled: !isCommandAvailable(rowCommand("move-right").availability),
        shortcut: shortcutFor("move-right"),
        onSelect: () => moveTab(tabId, 1),
      },
      // Offered only once a closed tab can come back; ⌘K still says why it can't.
      ...(canReopen
        ? [
            {
              id: "reopen",
              label: menuLabel("reopen"),
              disabled: false,
              shortcut: shortcutFor("reopen"),
              onSelect: reopenClosedTab,
              separatorBefore: true,
            },
          ]
        : []),
    ];
  };

  return {
    commands,
    facts,
    run,
    closeTab,
    closeVisibleTab,
    closeOtherTabs,
    moveTab,
    togglePin,
    switchApp,
    reopenClosedTab,
    shortcutFor,
    handleTabKeyDown,
    menuItemsFor,
  };
}

export type WorkspaceSidebarTabActions = ReturnType<typeof useWorkspaceSidebarTabActions>;
