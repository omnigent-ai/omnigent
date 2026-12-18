import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { getCurrentUserId, subscribeIdentity } from "@/lib/identity";
import {
  MAX_OPEN_TABS,
  readSessionWorkspaceState,
  saveSessionWorkspaceState,
} from "@/lib/sessionWorkspaceState";
import { USER_SESSION_TITLE_MAX_CHARS } from "@/lib/sessionTitles";
import { readSideChatNames, saveSideChatNames } from "@/lib/sideChatNames";
import { newPendingSideChatId } from "@/lib/sideChat";
import { setSessionParent } from "@/lib/sessionHost";
import { subagentTabId, subagentSessionIdFromTab } from "@/lib/subagentTabs";

interface SideChatTabsState {
  /** Open side-chat child conversation ids, in open order. */
  tabs: string[];
  /** Open sub-agent tabs (`subagentTabId` values), in open order. */
  subagentTabs: string[];
  /** Side chats closed on this device, excluded from automatic discovery. */
  closed: string[];
  /** The selected tab of either kind, or null when another rail view is active. */
  selected: string | null;
  /** The signed-in account's names for open side-chat tabs, keyed by tab id. */
  names: Record<string, string>;
}

type TabsChange = ((current: SideChatTabsState, viewerId: string | null) => SideChatTabsState) & {
  afterSave?: (savedTabs: boolean, savedNames: boolean) => void;
};

const MAX_UNSAVED_CHANGES = 50;

/** `names` limited to the given open side-chat tabs. */
function namesForTabs(names: Record<string, string>, tabs: string[]): Record<string, string> {
  return Object.fromEntries(Object.entries(names).filter(([id]) => tabs.includes(id)));
}

/** `names` without the entry for `tabId`. */
function withoutName(names: Record<string, string>, tabId: string): Record<string, string> {
  return Object.fromEntries(Object.entries(names).filter(([id]) => id !== tabId));
}

function namesSnapshot(names: Record<string, string>): string {
  return JSON.stringify(Object.entries(names).sort(([left], [right]) => left.localeCompare(right)));
}

function readSideChatTabsState(
  conversationId: string,
  viewerId: string | null,
  storedNames = readSideChatNames(viewerId, conversationId),
): SideChatTabsState {
  const saved = readSessionWorkspaceState(conversationId);
  const tabs = saved.openSideChats ?? [];
  const subagentTabs = (saved.openSubagentTabs ?? []).filter(
    (id) => subagentSessionIdFromTab(id) !== null,
  );
  const selected = saved.selectedSideChatId ?? "";
  return {
    tabs,
    subagentTabs,
    closed: saved.closedSideChats ?? [],
    selected: tabs.includes(selected) || subagentTabs.includes(selected) ? selected : null,
    names: namesForTabs(storedNames, tabs),
  };
}

/** Per-session side-chat and sub-agent tabs, with browser-local selection and closure. */
export function useSideChats(conversationId: string) {
  const viewerId = useSyncExternalStore(subscribeIdentity, getCurrentUserId, () => null);
  const [state, setState] = useState(() => readSideChatTabsState(conversationId, viewerId));
  // Changes a failed storage write couldn't save. Each update replays them on
  // fresh storage, so they survive without undoing other windows' changes.
  const unsaved = useRef<{ conversationId: string; changes: TabsChange[] } | null>(null);
  // WorkspacePanel isn't keyed by conversationId, so reload tabs during render
  // on a switch; the previous session's tabs never reach the new first frame.
  const [loadedConversationId, setLoadedConversationId] = useState(conversationId);
  const [loadedViewerId, setLoadedViewerId] = useState(viewerId);
  if (loadedConversationId !== conversationId) {
    setLoadedConversationId(conversationId);
    setLoadedViewerId(viewerId);
    setState(readSideChatTabsState(conversationId, viewerId));
  } else if (loadedViewerId !== viewerId) {
    setLoadedViewerId(viewerId);
    // Identity owns names, not tabs or their unsaved lifecycle changes.
    setState({
      ...state,
      names: namesForTabs(readSideChatNames(viewerId, conversationId), state.tabs),
    });
  }
  // A pending tab's React key, kept after it's rekeyed so an open editor survives.
  const tabKeys = useRef(new Map<string, string>());
  const renamingTab = useRef<string | null>(null);
  const setRenaming = useCallback((tabId: string, renaming: boolean) => {
    if (renaming) renamingTab.current = tabId;
    else if (renamingTab.current === tabId) renamingTab.current = null;
  }, []);
  const openConversationId = useRef(conversationId);
  openConversationId.current = conversationId;
  useEffect(() => {
    unsaved.current = null;
  }, [conversationId]);
  const update = useCallback(
    (mutate: TabsChange) => {
      // Creation callbacks can outlive an identity change or the mounted parent.
      const currentViewerId = getCurrentUserId();
      const pending =
        unsaved.current?.conversationId === conversationId ? unsaved.current.changes : [];
      const changes = [...pending, mutate];
      const storedNames = readSideChatNames(currentViewerId, conversationId);
      const initial = readSideChatTabsState(conversationId, currentViewerId, storedNames);
      const next = changes.reduce((current, change) => change(current, currentViewerId), initial);
      const savedTabs = saveSessionWorkspaceState(conversationId, {
        openSideChats: next.tabs,
        closedSideChats: next.closed.length > 0 ? next.closed : undefined,
        // Omitted when empty, so a session without sub-agent tabs is stored as before.
        openSubagentTabs: next.subagentTabs.length > 0 ? next.subagentTabs : undefined,
        selectedSideChatId: next.selected,
      });
      const nextNames = namesForTabs(next.names, next.tabs);
      const nextNamesSnapshot = namesSnapshot(nextNames);
      const tabsChanged =
        initial.tabs.length !== next.tabs.length ||
        initial.tabs.some((id, index) => id !== next.tabs[index]);
      // Selection alone must not prune names stranded by another window's partial save.
      const namesChanged =
        (tabsChanged || namesSnapshot(initial.names) !== nextNamesSnapshot) &&
        namesSnapshot(storedNames) !== nextNamesSnapshot;
      const savedNames =
        currentViewerId === null ||
        !namesChanged ||
        saveSideChatNames(currentViewerId, conversationId, nextNames);
      const saved = savedTabs && savedNames;
      for (const change of changes) change.afterSave?.(savedTabs, savedNames);
      // Past the cap, keep only the result so a long storage outage can't grow the replay.
      const kept: TabsChange[] =
        changes.length > MAX_UNSAVED_CHANGES
          ? [
              (current, accountId) => ({
                ...next,
                names: accountId === currentViewerId ? next.names : current.names,
              }),
            ]
          : changes;
      if (openConversationId.current === conversationId) {
        unsaved.current = saved ? null : { conversationId, changes: kept };
        setState(next);
      }
    },
    [conversationId],
  );

  /** Select a side-chat tab, or clear the selection (null). */
  const select = useCallback(
    (selected: string | null) => update((current) => ({ ...current, selected })),
    [update],
  );

  /** Open an empty (not-yet-created) side-chat tab and select it, returning its
   *  local `pending:` id. The fork is created only when the user sends the
   *  first message (see WorkspacePanel's startPendingSideChat), then this tab is
   *  closed and the real child's tab takes over. */
  const openPending = useCallback((): string => {
    const id = newPendingSideChatId();
    update((current) => ({ ...current, tabs: [...current.tabs, id], selected: id }));
    return id;
  }, [update]);

  /** Add a child id as a tab and select it. Idempotent: an already-open child
   *  is re-selected, not duplicated (a create both returns the id and fires a
   *  `session_created`, so `open` can be reached twice for one child). */
  const open = useCallback(
    (childId: string) =>
      update((current) => {
        const key = subagentSessionIdFromTab(childId) === null ? "tabs" : "subagentTabs";
        const list = current[key];
        return {
          ...current,
          [key]: list.includes(childId) ? list : [...list, childId],
          closed: current.closed.filter(
            (id) => id !== (subagentSessionIdFromTab(childId) ?? childId),
          ),
          selected: childId,
        };
      }),
    [update],
  );

  /** Add discovered chats without switching panels or reviving locally closed tabs. */
  const restore = useCallback(
    (childIds: string[]) => {
      for (const id of childIds) setSessionParent(id, conversationId);
      update((current) => {
        const added = childIds
          .filter(
            (id) =>
              !current.tabs.includes(id) &&
              !current.closed.includes(id) &&
              !current.subagentTabs.includes(subagentTabId(id)),
          )
          .slice(0, Math.max(0, MAX_OPEN_TABS - current.tabs.length));
        return {
          ...current,
          tabs: [...current.tabs, ...added],
          selected: current.selected ?? added[0] ?? null,
        };
      });
    },
    [conversationId, update],
  );

  /** Replace a tab's id in place, preserving its position and selection. Used
   *  when a `pending:` tab's fork resolves to a real child id, so the tab does
   *  not disappear and reappear. No-op if `oldId` isn't open; if `newId` is
   *  already a tab, the pending one is just dropped. */
  const rekey = useCallback(
    (oldId: string, newId: string) => {
      // Only a partial save can justify replaying a name absent from fresh storage.
      let partialSave = false;
      let persistedNamesSnapshot: string | undefined;
      let replay:
        | { accountId: string | null; name: string | undefined; destinationClosed: boolean }
        | null
        | undefined;
      const change: TabsChange = (current, accountId) => {
        if (replay === null) return current;
        if (
          replay !== undefined &&
          (replay.accountId !== accountId ||
            (persistedNamesSnapshot !== undefined &&
              persistedNamesSnapshot !==
                namesSnapshot(readSideChatNames(accountId, conversationId))))
        ) {
          // Changed names in this session take precedence over the unsaved transfer.
          replay.name = undefined;
          partialSave = false;
          persistedNamesSnapshot = undefined;
        }
        const destinationClosed = current.closed.includes(newId);
        // A newer close wins over retrying creation while the old ID is still stored.
        if (replay !== undefined && !replay.destinationClosed && destinationClosed) {
          replay = null;
          return current;
        }
        const fallbackName =
          partialSave && replay?.accountId === accountId ? replay.name : undefined;
        const index = current.tabs.indexOf(oldId);
        if (index === -1 && (fallbackName === undefined || !current.tabs.includes(newId))) {
          replay = null;
          return current;
        }
        const pendingEditor = renamingTab.current === oldId;
        if (
          index !== -1 &&
          openConversationId.current === conversationId &&
          (!current.tabs.includes(newId) || pendingEditor)
        ) {
          // A live pending editor takes precedence over an already-open destination.
          tabKeys.current.set(newId, tabKeys.current.get(oldId) ?? oldId);
          if (pendingEditor) renamingTab.current = newId;
        }
        const selected = current.selected === oldId ? newId : current.selected;
        // A name given to the pending tab follows it to the real child.
        const oldName = current.names[oldId] ?? fallbackName;
        replay = {
          accountId,
          name: current.names[newId] === undefined ? oldName : undefined,
          destinationClosed,
        };
        const names =
          oldName === undefined || current.names[newId] !== undefined
            ? withoutName(current.names, oldId)
            : { ...withoutName(current.names, oldId), [newId]: oldName };
        if (current.tabs.includes(newId)) {
          return { ...current, tabs: current.tabs.filter((id) => id !== oldId), selected, names };
        }
        const tabs = [...current.tabs];
        tabs[index] = newId;
        return { ...current, tabs, selected, names };
      };
      change.afterSave = (savedTabs, savedNames) => {
        if (replay && savedTabs !== savedNames) {
          partialSave = true;
          persistedNamesSnapshot = namesSnapshot(
            readSideChatNames(replay.accountId, conversationId),
          );
        }
      };
      update(change);
    },
    [conversationId, update],
  );

  /** Close a tab. Drops only the client-side reference — an ephemeral Codex
   *  fork dies with its process, and a generic child stays hidden server-side.
   *  A closed selected tab hands the selection to its left neighbour in the strip. */
  const close = useCallback(
    (childId: string) =>
      update((current) => {
        const strip = [...current.tabs, ...current.subagentTabs];
        const index = strip.indexOf(childId);
        if (index === -1) return current;
        const remaining = strip.filter((id) => id !== childId);
        const selected =
          current.selected === childId
            ? (remaining[Math.max(0, index - 1)] ?? null)
            : current.selected;
        return {
          closed: !childId.startsWith("pending:")
            ? [...new Set([...current.closed, subagentSessionIdFromTab(childId) ?? childId])]
            : current.closed,
          tabs: current.tabs.filter((id) => id !== childId),
          subagentTabs: current.subagentTabs.filter((id) => id !== childId),
          selected,
          names: withoutName(current.names, childId),
        };
      }),
    [update],
  );

  /** Name an open side-chat tab for the signed-in account; a blank name restores its number. */
  const rename = useCallback(
    (childId: string, name: string) =>
      update((current, accountId) => {
        if (viewerId === null || viewerId !== accountId) return current;
        if (!current.tabs.includes(childId)) return current;
        const names = withoutName(current.names, childId);
        const trimmed = name.trim().slice(0, USER_SESSION_TITLE_MAX_CHARS);
        return { ...current, names: trimmed === "" ? names : { ...names, [childId]: trimmed } };
      }),
    [update, viewerId],
  );

  /** Keep a pending editor through creation, but not across account changes. */
  const tabKey = useCallback(
    (tabId: string) => JSON.stringify([viewerId, tabKeys.current.get(tabId) ?? tabId]),
    [viewerId],
  );

  // Side chats, then sub-agent tabs: the order the strip shows them in.
  const tabs = useMemo(() => [...state.tabs, ...state.subagentTabs], [state]);
  return {
    tabs,
    selected: state.selected,
    names: state.names,
    /** Whether names can be saved: only for a signed-in account. */
    canRename: viewerId !== null,
    tabKey,
    setRenaming,
    open,
    openPending,
    rekey,
    restore,
    close,
    rename,
    select,
  };
}
