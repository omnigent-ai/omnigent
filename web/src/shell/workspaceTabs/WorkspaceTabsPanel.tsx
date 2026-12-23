// The workspace sidebar's tab strip and the selected place's content.

import { WorkspacePlaceView } from "./placeViews/WorkspacePlaceView";
import { TerminalTabStatus } from "./TerminalTabStatus";
import { type TerminalTabConnection, terminalTabSpins } from "./terminalTabConnection";
import { useTerminalTabConnections } from "./useTerminalTabConnection";
import { isPinnedTab } from "./pinnedTabs";
import { reorderStripEntries, type StripReorderEntry, withUnshownInPlace } from "./stripReorder";
import { pinnedTabsMaxWidth, TAB_GAP } from "./tabStripWidth";
import { useTabStripWidth } from "./useTabStripWidth";
import { useWorkspaceSpaceTabs } from "./useWorkspaceSpaceTabs";
import { SpaceFullScreenSlot } from "@/spaces/ui/SpaceRailTabs";
import { SpaceOpenSessionButton } from "@/spaces/ui/SpaceOpenSessionButton";
import { settingsPagePlace, useWorkspaceTabSettings } from "./workspaceTabSettings";
import { tabGroup as tabGroupDefinition, tabGroupOf, tabPullRequestUrl } from "./tabGroups";
import {
  type TabSearchClosing,
  type TabSearchEntry,
  WorkspaceTabSearch,
} from "./WorkspaceTabSearch";
import {
  NEW_TAB_DIVIDER_ROOM,
  NewTabButton,
  PINNED_TAB_WIDTH,
  StripDivider,
  StripTab,
  StripTabMenu,
  type TabTitle,
} from "./WorkspaceStripTab";
import {
  BotIcon,
  FileIcon,
  FileDiffIcon,
  FolderTreeIcon,
  GitPullRequestIcon,
  GlobeIcon,
  LayoutGridIcon,
  ListChecksIcon,
  type LucideIcon,
  MaximizeIcon,
  PanelsTopLeftIcon,
  MessageSquareIcon,
  MinimizeIcon,
  MonitorPlayIcon,
  SearchIcon,
  SquareTerminalIcon,
  AppWindowIcon,
} from "lucide-react";
import {
  type ComponentProps,
  type CSSProperties,
  memo,
  type ReactNode,
  type RefObject,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import { createPortal } from "react-dom";
import { toast } from "sonner";

import { RenderErrorBoundary } from "@/components/RenderErrorBoundary";
import { SandboxResumeNotice } from "@/components/SandboxResumeNotice";
import { showToast } from "@/components/ui/toast";
import { BrowserPane } from "@/components/BrowserPane/BrowserPane";
import { ChromeBrowserPane } from "@/components/ChromeBrowserPane/ChromeBrowserPane";
import { useChromeBrowserDrawing } from "@/components/ChromeBrowserPane/chromeBrowserDrawing";
import {
  CHROME_BROWSER_LABEL,
  type ChromeRailTab,
  deriveChromeRailTabs,
  isHighlightedChromeRailTab,
  useChromeBrowserTab,
} from "@/components/ChromeBrowserPane/useChromeBrowserTab";
import { SideChatPane } from "@/components/chat/SideChatPane";
import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import { useInertRef } from "@/hooks/useInertRef";
import { WorkspaceMaskPlaceholder, useMaskFocusPark } from "../WorkspaceMaskPlaceholder";
import { useSandboxResume } from "@/hooks/useSandboxResume";
import { useNewBrowserHotkey } from "@/hooks/useNewBrowserHotkey";
import type { SessionLiveness } from "@/hooks/useSessionLiveness";
import { terminalDisplayLabel, terminalTabKey, useTerminals } from "@/hooks/useTerminals";
import { isInFocusOwningLayer } from "@/lib/automaticFocus";
import { AGENT_BROWSER_TAB_ID, browserViewId } from "@/lib/browserTabs";
import { closeBrowserView, forgetBrowserTab, useBrowserPageLabels } from "@/hooks/useBrowserTabs";
import { canCommentLevel, isEditorLevel, isOwnerLevel } from "@/lib/permissionsApi";
import {
  effectiveDefaultBrowser,
  queueChromeBrowserLink,
  registerChromeBrowserLinkHandler,
} from "@/lib/chromeBrowserLinks";
import { useDesktopCommand } from "@/lib/desktopCommands";
import { getPullRequestStatus } from "@/lib/pullRequestStatus";
import { shortcutKeys } from "@/lib/shortcuts/registry";
import { supportsSideChat } from "@/lib/sideChat";
import { subagentSessionIdFromTab, subagentTabId } from "@/lib/subagentTabs";
import { ApiError, getSessionSlim } from "@/lib/sessionsApi";
import { cn } from "@/lib/utils";
import { useChatStore } from "@/store/chatStore";
import { requestTextSearch, useTextSearchAvailable } from "@/store/fileFinder";
import { AVAILABLE, isCommandAvailable, unavailableBecause } from "@/store/paletteCommands";
import { PaletteCommandScope } from "@/store/PaletteCommandScope";
import { usePullRequestListCount } from "@/store/pullRequestListCounts";

import { commandRegionProps } from "../commandContext";
import { ContentSearchPanel } from "../ContentSearchPanel";
import type { WorkspaceChangedFile } from "@/hooks/useWorkspaceChangedFiles";
import { groupChangedFiles, type ChangedSort } from "../FlatFileList";
import { startSideChat } from "../sideChatLifecycle";
import { SUBAGENT_TAB_FALLBACK_LABEL, SubagentTabPane, useSubagentTabLabels } from "../SubagentTab";
import { type SubagentPanelOpener, SubagentPanelOpenerContext } from "../subagentPanelOpener";
import { SubagentsPanel } from "../SubagentsPanel";
import {
  type WorkspaceCommand,
  type WorkspaceCommandFacts,
  workspaceCloseCommands,
  workspaceFullScreenCommand,
  workspaceOpenCommands,
  workspaceShowCommands,
  browserTabInfo,
  type WorkspaceHistoryCommand,
  type WorkspaceHistoryDirection,
  TAB_NOT_CLOSABLE_REASON,
  tabActionCommandFor,
} from "../workspaceCommands/model";
import { useShellLauncher } from "../workspaceCommands/useShellLauncher";
import { useWorkspacePaletteCommands } from "../workspaceCommands/useWorkspacePaletteCommands";
import type { WorkspaceTabRunOrigin } from "../workspaceCommands/useWorkspaceTabChords";
import {
  WorkspaceSidebarFrame,
  type WorkspaceSidebarStripEntry,
  WorkspaceSidebarTabPanel,
} from "../workspaceSidebar/WorkspaceSidebarFrame";
import { HIDDEN_LAYER } from "../hiddenLayer";
import { UNSUPPORTED_TAB_TITLE, UnsupportedTabContent } from "../workspaceSidebar/unsupportedTab";
import { useWorkspaceSidebarTabActions } from "../workspaceSidebar/useWorkspaceSidebarTabActions";
import { useCanStartSideChat, useIsSessionOwner } from "@/hooks/usePermissions";
import { usePanesSplitsAllowed } from "../panesViewGate";
import {
  type AppPaneTitle,
  appPaneDropAt,
  appPaneKey,
  appPaneRoomRefusal,
  appPaneTabIds,
  dropTabAsPane,
  openTabAsPane,
  setAppPaneTabActions,
  setAppPaneTitle,
  setPendingAppPaneDrop,
  useAppPaneHosts,
  useHiddenAppPanes,
} from "../appPanes";
import { paneDividerDrag } from "../paneDividerDrag";
import { usePaneSplit } from "../paneSplitStore";
import { removeSplitPane } from "../splitTargetActions";
import {
  dropTerminalAsPane,
  openTerminalAsPane,
  type TerminalMoveScope,
  terminalPaneDropAt,
  terminalToPaneRefusal,
} from "../terminalPaneMoves";
import { mainSplitTarget } from "../terminalSplitTarget";
import type { StripDragOut } from "../workspaceSidebar/stripDrag";
import { terminalLayoutKeys } from "@/lib/terminalSplitLayout";
import { MovableTabPanel } from "./MovableTabPanel";
import {
  SidebarTerminalPanes,
  sidebarShellUnit,
  useShownTerminalGroups,
} from "../SidebarTerminalPanes";
import { beginClosingShells, isClosingShell, readTerminalGroups } from "../terminalGroupsStore";
import { useTerminalOpenRequests } from "../terminalOpenRequest";
import {
  groupKeys,
  normalizeTerminalGroups,
  projectStrip,
  type StripEntry,
  type TerminalGroup,
} from "@/lib/terminalGroups";
import { useWideTabsSidebar } from "../useTabsSidebar";
import { WorkspaceRailEdgeHandle } from "../WorkspaceRailResizeHandle";
import { WorkspacePanelCloseButton, WorkspaceTabTooltip } from "../WorkspacePanel";
import { WorkspacePanelHeaderContext } from "@/shell/WorkspacePanelHeader";
import { NewTabPage, type NewTabRecent } from "./NewTabPage";
import type { NewTabSpace } from "./newTabEntries";
import { useMountedShellKeys } from "./shellTabBudget";
import {
  knownPullRequestStatus,
  knownPullRequestTitle,
  recentPullRequestRows,
  recentPullRequestUrl,
} from "./recentPullRequestRow";
import { useRecentPullRequestFacts } from "./useRecentPullRequestFacts";
import { shellLabelList } from "./useTabsShellClose";
import { commentSelectionLines } from "@/shell/commentSelectionHandoff";
import { FileTypeIcon } from "@/shell/FileTypeIcon";
import { WorkspaceHistoryChevrons } from "./WorkspaceHistoryChevrons";
import { LOCAL_CHANGES_LABEL, type PlaceIcon, placeTitle, truncateMiddle } from "./placeTitle";
import type { TabId, WorkspacePlace } from "./workspacePlace";
import { isUnknownTab, type WorkspaceTab, type WorkspaceTabRecord } from "./workspaceTab";
import { isOnlyEmptyNewTab, LAST_NEW_TAB_REASON, type RecentPlace } from "./workspaceTabsStore";
import {
  type LeaveGuard,
  openWorkspaceFile,
  openWorkspaceLink,
  openWorkspaceNewTab,
  openWorkspacePage,
  type WorkspaceTabsSession,
  workspaceTabsSession,
} from "./workspaceTabsSessions";
import { WORKSPACE_TEXT_SEARCH_COPY } from "@/lib/workspaceTextSearchCopy";
import { usePullRequestsV2 } from "@/lib/workspaceSurfaces";
import { usePullRequestNewPage } from "@/pullRequestPage/pullRequestPageRoute";
import { SessionDescendantRuns } from "@/components/workflows/WorkflowRunRow";
import { TasksPanel } from "../TasksPanel";
import { WORKSPACE_PANEL_TABS } from "../workspacePanelTabs";
import { SessionToolStrip } from "@/shell/SessionToolStrip";

export interface WorkspaceTabsPanelProps {
  browserActive?: boolean;
  conversationId: string;
  /** Keep the panel inside an independently scoped grid workspace. */
  contained?: boolean;
  /**
   * Docked in the rail beside chat (the default), or filling a drawer in the narrow
   * layout, which has no width to resize and no full screen to toggle.
   */
  placement?: "rail" | "drawer";
  /** Whether app-wide workspace hotkeys and ⌘K rows act here; a grid sets it on its selected cell. */
  keyboardTarget?: boolean;
  sessionHarness?: ReturnType<typeof useChatStore.getState>["sessionHarness"];
  agentId?: string | null;
  pending?: boolean;
  width: number;
  inert?: boolean;
  /** The rail is about to go inert, which its host defers; focus is kept out until it does. */
  inertPending?: boolean;
  /**
   * Hide the sidebar's contents behind a placeholder while a warm session switch
   * is pending, so the outgoing session's tabs never show under the incoming
   * session's header. Purely visual: the tree stays mounted.
   */
  masked?: boolean;
  open?: boolean;
  animateVisibility?: boolean;
  resizing?: boolean;
  handleProps: React.HTMLAttributes<HTMLDivElement> & { tabIndex: number };
  tabListRef?: RefObject<HTMLDivElement | null>;
  /** The session's tool strip host, outside the collapsible rail. Omit for drawers and grids. */
  toolStripHost?: HTMLElement | null;
  showFilesPanel: boolean;
  showContentSearch?: boolean;
  showGithubTab: boolean;
  /** Whether the session offers workflows, so it has a Tasks tab. */
  showTasksTab?: boolean;
  showBrowserTab: boolean;
  /** Whether the server offers a live view of a browser on the session's host. */
  showChromeBrowser?: boolean;
  /** Whether that offer is still loading; a saved Chrome browser tab waits for it. */
  chromeBrowserPending?: boolean;
  onReveal?: () => void;
  changedCount: number;
  /** The session's changed files, which a file's own Diffs tab counts its place among. */
  changedFiles: readonly WorkspaceChangedFile[];
  subagentsWorking: number;
  agentCount: number;
  rootSessionId: string | null;
  /**
   * The session's shells, as the classic strip lists them; null until the session's labels
   * are known, since until then its agent's own terminal can pass for a shell.
   */
  terminalKeys: readonly string[] | null;
  /** Shells whose terminal deletion is in progress. */
  closingTerminalKeys?: readonly string[];
  /**
   * The agent's pane, where the session's view can show tabs as panes beside the chat: a tab
   * dragged out of the strip opens beside it. Absent or null where it can't.
   */
  appPaneAgentKey?: string | null;
  /** The shell the user just opened by hand, whose terminal may take focus. */
  autoFocusTerminalKey?: string | null;
  /** Select the shell's tab and reveal the sidebar; `focus: false` leaves the keyboard where it is. */
  openTerminalTab: (key: string, options?: { focus?: boolean }) => void;
  /** Ask before a shell ends; resolves false when the user keeps it. Ends nothing itself. */
  confirmCloseShell: (key: string) => Promise<boolean>;
  /** Ask once before a split's shells end together; false when the user keeps them. */
  confirmCloseShells: (keys: readonly string[]) => Promise<boolean>;
  /** End a shell; false when it couldn't be ended. */
  endShell: (key: string) => Promise<boolean>;
  maximized: boolean;
  onToggleMaximized: () => void;
  /** Fills the window leaving the left sidebar as it is, for a space opened from the sidebar. */
  onMaximizeKeepingSidebar?: () => void;
  /** Whether the left sidebar is open, for a full screen space's bar, which covers its toggle. */
  sidebarOpen?: boolean;
  /** Opens the left sidebar from a full screen space's bar. */
  onOpenSidebar?: (peek?: boolean) => void;
  /** Hides the sidebar, as the header's collapse button does. */
  onHide?: () => void;
  permissionLevel: number | null;
  filesPanelSort: ChangedSort;
  onSortChange: (sort: ChangedSort) => void;
  filesPanelShowHidden: boolean;
  onShowHiddenChange: (show: boolean) => void;
  liveness?: SessionLiveness;
  onShellCreateStart?: () => void;
  onShellCreateFailed?: () => void;
  subagentPanelOpener?: SubagentPanelOpener;
  /** Back and Forward, bound where they also work while the sidebar is closed. */
  historyCommands?: readonly WorkspaceHistoryCommand[];
  onHistoryGo?: (direction: WorkspaceHistoryDirection) => void;
}

const SPLIT_PIN_REASON = "A split can't be pinned.";
const CHROME_PIN_REASON = "The Chrome browser can't be pinned.";
const CHROME_DRAWING_REASON = "Close Draw to change Chrome tabs.";
const CHROME_PLACE: WorkspacePlace = { kind: "chrome" };

/** A record's strip entries: none, one, or the Chrome browser's own tabs. */
type RecordStripEntries = WorkspaceSidebarStripEntry | WorkspaceSidebarStripEntry[] | null;

/** A strip entry for one of the Chrome browser's own tabs, which its one record stands for. */
interface ChromeEntry {
  /** Never a record's ID. */
  id: string;
  recordId: TabId;
  railTab: ChromeRailTab;
}

type ShellGroupEntry = Extract<StripEntry<TabId>, { kind: "group" }>;

/** Whether `groupId` still holds exactly `keys`, as when its close was asked about. */
function sameShellGroup(
  groups: readonly TerminalGroup[],
  groupId: string,
  keys: readonly string[],
): boolean {
  const now = groups.find((group) => group.id === groupId);
  const nowKeys = now ? groupKeys(now) : [];
  return nowKeys.length === keys.length && keys.every((key) => nowKeys.includes(key));
}

const PLACE_ICONS: Record<PlaceIcon, LucideIcon> = {
  new: LayoutGridIcon,
  files: FolderTreeIcon,
  file: FileIcon,
  changes: FileDiffIcon,
  pulls: GitPullRequestIcon,
  pull: GitPullRequestIcon,
  terminal: SquareTerminalIcon,
  agents: BotIcon,
  tasks: ListChecksIcon,
  agent: BotIcon,
  chat: MessageSquareIcon,
  search: SearchIcon,
  web: GlobeIcon,
  chrome: MonitorPlayIcon,
  space: PanelsTopLeftIcon,
};

/** What the strip shows for a tab: its label, tooltip, icon and badge. */

/** The "+" button (24px) and its gap, then the divider after it, which share the tabs' row. */
const NEW_TAB_BUTTON_ROOM = 28 + NEW_TAB_DIVIDER_ROOM;

/** File names longer than this keep their start and extension around an ellipsis. */
const MIDDLE_TRUNCATE_LENGTH = 32;
const NO_HISTORY_COMMANDS: readonly WorkspaceHistoryCommand[] = [];
const NO_SPACES: readonly NewTabSpace[] = [];

/** A session's tab store and editor guards, live. */
function useWorkspaceTabs(conversationId: string): {
  session: WorkspaceTabsSession;
  tabs: readonly WorkspaceTabRecord[];
  selectedTabId: TabId | null;
  canReopen: boolean;
  revision: number;
} {
  const session = useMemo(() => workspaceTabsSession(conversationId), [conversationId]);
  const snapshot = useSyncExternalStore(session.store.subscribe, session.store.snapshot);
  useSyncExternalStore(session.subscribe, session.version);
  return {
    session,
    tabs: snapshot.tabs,
    selectedTabId: snapshot.selectedTabId,
    canReopen: snapshot.canReopen,
    revision: snapshot.revision,
  };
}

function WorkspaceTabsPanelImpl({
  conversationId,
  browserActive = true,
  contained = false,
  placement = "rail",
  keyboardTarget = !contained,
  sessionHarness,
  agentId,
  pending = false,
  width,
  inert,
  inertPending,
  masked = false,
  open = true,
  animateVisibility = false,
  resizing = false,
  handleProps,
  tabListRef,
  toolStripHost,
  showFilesPanel,
  showContentSearch = false,
  showGithubTab,
  showTasksTab = false,
  showBrowserTab,
  showChromeBrowser = false,
  chromeBrowserPending = false,
  onReveal,
  changedCount,
  changedFiles,
  subagentsWorking,
  agentCount,
  rootSessionId,
  terminalKeys,
  closingTerminalKeys,
  appPaneAgentKey = null,
  autoFocusTerminalKey = null,
  openTerminalTab,
  confirmCloseShell,
  confirmCloseShells,
  endShell,
  maximized,
  onToggleMaximized,
  onMaximizeKeepingSidebar,
  sidebarOpen = true,
  onOpenSidebar,
  onHide,
  permissionLevel,
  filesPanelSort,
  onSortChange,
  filesPanelShowHidden,
  onShowHiddenChange,
  liveness,
  onShellCreateStart,
  onShellCreateFailed,
  subagentPanelOpener,
  historyCommands = NO_HISTORY_COMMANDS,
  onHistoryGo,
}: WorkspaceTabsPanelProps) {
  const { session, tabs, selectedTabId } = useWorkspaceTabs(conversationId);
  const localTabListRef = useRef<HTMLDivElement>(null);
  const toolbarRef = tabListRef ?? localTabListRef;
  const [headerHost, setHeaderHost] = useState<HTMLElement | null>(null);
  const { store } = session;
  const lastSelectedToolTabs = useRef(new Map<string, TabId>());
  useEffect(() => {
    lastSelectedToolTabs.current = new Map();
    const rememberSelection = () => {
      const tab = store.selectedTab();
      const toolId = sessionToolId(tab);
      if (tab && toolId !== null) lastSelectedToolTabs.current.set(toolId, tab.id);
    };
    rememberSelection();
    return store.subscribe(rememberSelection);
  }, [store]);
  const knownTabs = tabs.filter((tab): tab is WorkspaceTab => !isUnknownTab(tab));
  const selectedTab = knownTabs.find((tab) => tab.id === selectedTabId);
  // The session's host Chrome browser is one tab, saved like any. The strip shows it as the
  // controller's own tabs, derived each render: the host owns which tabs there are.
  const chrome = useChromeBrowserTab(conversationId);
  // The server refuses everyone but the root's owner grant, admins included.
  const sessionOwner = useIsSessionOwner(conversationId);
  const chromeAllowed = showChromeBrowser && sessionOwner === true;
  const chromeWaiting = chromeBrowserPending || (showChromeBrowser && sessionOwner === null);
  const chromeDrawing = useChromeBrowserDrawing(conversationId);
  const chromeRecord = knownTabs.find((tab) => tab.place.kind === "chrome");
  // While access loads, its tab keeps its entries; once lost, it stays saved but shows nowhere.
  const chromeHidden = chromeRecord !== undefined && !chromeAllowed && !chromeWaiting;
  const chromeEntries: ChromeEntry[] = chromeRecord
    ? deriveChromeRailTabs(chrome, chromeAllowed || chromeWaiting).map((railTab) => ({
        id: `chrome:${chromeRecord.id}:${railTab.key}`,
        recordId: chromeRecord.id,
        railTab,
      }))
    : [];
  const chromeEntryOf = (entryId: string) => chromeEntries.find((entry) => entry.id === entryId);
  const shownChromeEntry =
    chromeEntries.find((entry) => isHighlightedChromeRailTab(entry.railTab, chrome)) ??
    chromeEntries[0];
  // The spaces shown beside the session, as tabs; a full screen space shows alone.
  const spaceTabs = useWorkspaceSpaceTabs({
    conversationId,
    store,
    tabs: knownTabs,
    selectedTabId,
    pending,
    readOnly: pending || !isEditorLevel(permissionLevel),
    open,
    routed: !contained,
    canFullScreen: placement !== "drawer" && !contained,
    maximized,
    onToggleMaximized,
    onMaximizeKeepingSidebar,
    onReveal,
  });
  const [spaceToolbar, setSpaceToolbar] = useState<HTMLElement | null>(null);
  // The Pull requests list's own count; a tab showing one pull request has none.
  const pullRequestCount = usePullRequestListCount(conversationId);
  // A sidebar split's shells show as one strip entry, at its first member's place.
  const { groups: shellGroups, mainKeys: shellMainKeys } = useShownTerminalGroups(conversationId);
  const shellSplitsAllowed = usePanesSplitsAllowed(!isOwnerLevel(permissionLevel));
  /** The sidebar's splits as they are now, which may be newer than this render's. */
  const liveShellGroups = () =>
    normalizeTerminalGroups(readTerminalGroups(conversationId), {
      mainKeys: shellMainKeys,
      isGone: () => false,
    });
  const shellKeyOfTab = (tabId: TabId) => {
    const binding = knownTabs.find((tab) => tab.id === tabId)?.binding;
    return binding?.kind === "terminal" ? binding.key : null;
  };
  // The agent's pane a tab opens beside, while this viewer may split the session's panes.
  const paneAgentKey = shellSplitsAllowed ? appPaneAgentKey : null;
  // Tabs shown as panes beside the chat: they leave the strip, and render in their panes.
  const appPaneHosts = useAppPaneHosts(conversationId);
  const hiddenAppPanes = useHiddenAppPanes(conversationId);
  // The session's main split, whose panes may be shells and tabs moved out of the sidebar.
  const mainSplit = usePaneSplit(conversationId);
  const splitKeys = mainSplit ? terminalLayoutKeys(mainSplit.layout) : [];
  // Where tabs can show as panes, a shell shown as a pane of the session's split keeps its tab,
  // out of the strip, as an app pane's does. Elsewhere its tab stays, pointing at the split.
  // A saved split no view shows leaves its shells in the strip.
  const isShellInMainSplit = (tabId: TabId): boolean => {
    if (paneAgentKey === null) return false;
    const shellKey = shellKeyOfTab(tabId);
    return shellKey !== null && splitKeys.includes(shellKey) && shellMainKeys.includes(shellKey);
  };
  // A tab shown as a pane, an app's or a shell's, keeps its record but leaves every sidebar
  // surface: the strip, All tabs, ⌘K's tab rows and commands, and the selection.
  const isShownAsPane = (tabId: TabId): boolean =>
    appPaneHosts.has(tabId) || isShellInMainSplit(tabId);
  // Hidden the same way: a pane's tab, or the Chrome browser's tab while access is lost.
  const isHiddenHere = (tabId: TabId): boolean =>
    isShownAsPane(tabId) || (chromeHidden && tabId === chromeRecord?.id);
  const sidebarTabs = tabs.filter((tab) => !isHiddenHere(tab.id));
  // The store's placeholder rules leave out the same tabs the strip does.
  const shownAsPane = useRef(isHiddenHere);
  shownAsPane.current = isHiddenHere;
  useEffect(() => store.setShownElsewhere((tabId) => shownAsPane.current(tabId)), [store]);
  // Reopened without access, the Chrome browser's tab would come back hidden; while access
  // loads it comes back and opens once access is known.
  useEffect(
    () =>
      store.setShowsClosed(
        (binding) => binding.kind !== "chrome" || chromeAllowed || chromeWaiting,
      ),
    [store, chromeAllowed, chromeWaiting],
  );
  const sidebarSelectedTabId =
    selectedTabId !== null && !isHiddenHere(selectedTabId) ? selectedTabId : null;
  const sidebarSelectedTab = sidebarSelectedTabId === null ? undefined : selectedTab;
  const selectedToolId = sessionToolId(sidebarSelectedTab);
  const toolLabel = toolStripHost ? sessionToolLabel(selectedToolId) : null;
  const belongsToTool = (tab: WorkspaceTabRecord) => sessionToolId(tab) === selectedToolId;
  const stripTabs = toolStripHost ? sidebarTabs.filter(belongsToTool) : sidebarTabs;
  const stripEntries: StripEntry<TabId>[] = shellSplitsAllowed
    ? projectStrip(
        stripTabs.map((tab) => tab.id),
        shellKeyOfTab,
        shellGroups,
      )
    : stripTabs.map((tab) => ({ kind: "tab", id: tab.id }));
  // A single overview tab serves as the tool title. Resource tabs sit beside a stable title.
  const tabIsToolTitle =
    toolStripHost &&
    stripTabs.length === 1 &&
    sidebarSelectedTab &&
    overviewTabLabel(sidebarSelectedTab) !== null;
  const groupEntryOf = new Map<TabId, ShellGroupEntry>();
  for (const entry of stripEntries) {
    if (entry.kind === "group")
      for (const memberId of entry.memberIds) groupEntryOf.set(memberId, entry);
  }
  /** The tab a group's strip entry stands for: its focused shell's tab. */
  const representativeOf = (entry: ShellGroupEntry) =>
    entry.memberIds.find((tabId) => shellKeyOfTab(tabId) === entry.group.split.focusedKey) ??
    entry.memberIds[0];
  const selectedGroup =
    sidebarSelectedTabId === null ? undefined : groupEntryOf.get(sidebarSelectedTabId);
  // Width and Next/Previous tab count each of the Chrome browser's host tabs as an entry; Move
  // and Close other tabs count its one tab, through `tabOfEntry`.
  const stripEntryIds = stripEntries.flatMap((entry) => {
    if (entry.kind === "group") return [representativeOf(entry)];
    return entry.id === chromeRecord?.id
      ? chromeEntries.map((chromeEntry) => chromeEntry.id)
      : [entry.id];
  });
  // Every strip entry but a pinned one shares one width, and a split shows as one entry.
  // Pinned tabs keep their icon's width and stay put while they all fit their share of the
  // strip; past it, they scroll.
  const pinnedCount = toolStripHost ? 0 : stripTabs.filter(isPinnedTab).length;
  const newTabButtonRoom = toolStripHost ? 0 : NEW_TAB_BUTTON_ROOM;
  const pinnedNaturalWidth = pinnedCount === 0 ? 0 : pinnedCount * (PINNED_TAB_WIDTH + TAB_GAP) + 1;
  const pinsStayPutIn = (areaWidth: number) =>
    pinnedNaturalWidth <= pinnedTabsMaxWidth(areaWidth, newTabButtonRoom);
  const stripWidth = useTabStripWidth(
    stripEntryIds.length - pinnedCount,
    (areaWidth) => newTabButtonRoom + (pinsStayPutIn(areaWidth) ? pinnedNaturalWidth : 0),
  );
  // A split's shells are never pinned: a shell that joins a split leaves the pinned tabs.
  const pinnedInSplitsSignature = tabs
    .filter((tab) => groupEntryOf.has(tab.id) && isPinnedTab(tab))
    .map((tab) => tab.id)
    .join(" ");
  useEffect(() => {
    if (pinnedInSplitsSignature) store.setPinned(pinnedInSplitsSignature.split(" "), false);
  }, [store, pinnedInSplitsSignature]);
  // The strip's entries as a drag sees them, keyed as the strip renders them.
  // The strip's new order, with tabs it doesn't show, such as ones shown as panes, in place.
  const reorderShown = (shownOrder: readonly TabId[]) => {
    const order = withUnshownInPlace(
      store.tabs().map((tab) => tab.id),
      shownOrder,
    );
    if (order) store.reorder(order);
  };
  const reorderEntries: StripReorderEntry<TabId>[] = stripEntries.map((entry) =>
    entry.kind === "group"
      ? { key: `group:${entry.group.id}`, tabIds: entry.memberIds }
      : { key: entry.id, tabIds: [entry.id] },
  );
  // The strip entry shown selected: a split's, the Chrome tab on screen, or the selected tab's.
  const stripValueOf = (): string => {
    if (selectedGroup) return representativeOf(selectedGroup);
    if (sidebarSelectedTabId !== null && sidebarSelectedTabId === chromeRecord?.id) {
      return shownChromeEntry?.id ?? "";
    }
    return sidebarSelectedTabId ?? "";
  };
  const stripValue = stripValueOf();
  // Draw holds the Chrome tab on screen: the others can't be shown, closed or stepped to.
  const heldChromeEntry = (entryId: string) =>
    chromeDrawing && entryId !== stripValue && chromeEntryOf(entryId) !== undefined;
  const listedChromeEntries = chromeEntries.filter((entry) => !heldChromeEntry(entry.id));
  // The rail goes inert a frame late (WorkspaceTabsHost); focus stays out meanwhile.
  const railRef = useRef<HTMLElement | null>(null);
  const railInertRef = useInertRef<HTMLElement>(inert ?? false, railRef, {
    pending: inertPending ?? !open,
  });
  const maskPlaceholderRef = useMaskFocusPark(masked, railRef);

  const terminalsKnown = terminalKeys !== null;
  const terminalSignature = terminalKeys?.join("\n") ?? "";
  const {
    terminals,
    listCompleteAt,
    isFetching: terminalsFetching,
    error: terminalsError,
  } = useTerminals(pending ? null : conversationId);
  const terminalsLoaded = (listCompleteAt ?? 0) > 0 && terminalsError === null;
  const shellOf = (tab: WorkspaceTab, key: string) => ({
    key,
    inventory: store.resourceState(tab.id),
  });
  // One resolved connection per shell tab, which its body and its strip icon share.
  const tabConnections = useTerminalTabConnections(conversationId, store.shellWaits, {
    liveness: liveness?.kind ?? "unknown",
    // A failed list that's being asked for again connects until the answer comes.
    listFailed: terminalsError !== null && !terminalsFetching,
    shells: knownTabs.flatMap((tab) =>
      tab.binding?.kind === "terminal" ? [shellOf(tab, tab.binding.key)] : [],
    ),
  });
  const retryTerminals = tabConnections.tryAgain;
  // A shell tab opens as a pane as the same running shell; read as each asks.
  const terminalMoveScope = useRef<TerminalMoveScope>({
    agentKey: null,
    splitsAllowed: false,
    isLive: () => false,
  });
  terminalMoveScope.current = {
    agentKey: paneAgentKey,
    splitsAllowed: paneAgentKey !== null,
    // Running now, as the runner lists it: an exited shell stays listed, ended, for its screen.
    isLive: (key) =>
      terminals.some((terminal) => terminal.running && terminalTabKey(terminal) === key),
  };
  /** The tab a strip entry drags: a split's focused shell's, which is the shell that moves. */
  const tabOfStripEntry = (entryKey: string): TabId | null => {
    const group = stripEntries.find(
      (entry) => entry.kind === "group" && `group:${entry.group.id}` === entryKey,
    );
    if (group?.kind === "group") return representativeOf(group);
    return entryKey.startsWith("group:") ? null : entryKey;
  };
  const resumeSession = () => void tabConnections.resumeSession();
  // Shell tabs that have shown their terminal, by tab and shell, so a failed list refresh
  // keeps them mounted. Recorded after commit and pruned to the tabs still open.
  const shellTabKeys = knownTabs.flatMap((tab) =>
    tab.binding?.kind === "terminal" ? [attachedShellKey(tab.id, tab.binding.key)] : [],
  );
  const liveShellTabKeys = knownTabs.flatMap((tab) =>
    tab.binding?.kind === "terminal" && store.resourceState(tab.id) === "live"
      ? [attachedShellKey(tab.id, tab.binding.key)]
      : [],
  );
  const shellTabsSignature = shellTabKeys.join("\n");
  const liveShellTabsSignature = liveShellTabKeys.join("\n");
  const [attachedShells, setAttachedShells] = useState<ReadonlySet<string>>(() => new Set());
  useEffect(() => {
    const openShells = new Set(shellTabsSignature ? shellTabsSignature.split("\n") : []);
    const live = liveShellTabsSignature ? liveShellTabsSignature.split("\n") : [];
    setAttachedShells((previous) => {
      const next = new Set([...previous].filter((key) => openShells.has(key)));
      for (const key of live) next.add(key);
      const unchanged = next.size === previous.size && [...next].every((key) => previous.has(key));
      return unchanged ? previous : next;
    });
  }, [shellTabsSignature, liveShellTabsSignature]);
  // A shell tab shows its live shell, or the one it attached to while the shell list is
  // unavailable. A shell known to be gone never shows.
  const shellShows = (tab: WorkspaceTab): boolean => {
    if (tab.binding?.kind !== "terminal") return false;
    const state = store.resourceState(tab.id);
    if (state === "live") return true;
    return state !== "gone" && attachedShells.has(attachedShellKey(tab.id, tab.binding.key));
  };
  // One host shows the selected tab's shell, or its split; the most recently shown other shell
  // tabs keep their terminals mounted there, hidden, so switching back doesn't reconnect them.
  const selectedShellKey =
    sidebarSelectedTab?.binding?.kind === "terminal" && shellShows(sidebarSelectedTab)
      ? sidebarSelectedTab.binding.key
      : null;
  const shownShellKeys = [
    ...new Set(
      knownTabs.flatMap((tab) =>
        tab.binding?.kind === "terminal" && shellShows(tab) ? [tab.binding.key] : [],
      ),
    ),
  ];
  // Each shell's split comes along as one unit, every member counted against the budget.
  const mountedShellKeys = useMountedShellKeys(
    shownShellKeys,
    selectedShellKey,
    open && !inert,
    (key) => sidebarShellUnit(shellGroups, shellSplitsAllowed, key),
  );
  // Focus moving to another pane of the shown split selects that shell's tab, with no step of its
  // own. Read live: the split or the selection may have changed since this render.
  const selectFocusedShell = (shellKey: string) => {
    const selected = store.selectedTab();
    if (selected?.binding?.kind !== "terminal") return;
    const unit = sidebarShellUnit(liveShellGroups(), shellSplitsAllowed, selected.binding.key);
    if (!unit.includes(shellKey)) return;
    const unitTabs = store
      .tabs()
      .filter(
        (tab): tab is WorkspaceTab =>
          !isUnknownTab(tab) && tab.binding?.kind === "terminal" && unit.includes(tab.binding.key),
      );
    const focused = unitTabs.find(
      (tab) => tab.binding?.kind === "terminal" && tab.binding.key === shellKey,
    );
    if (focused)
      store.selectAmong(
        focused.id,
        unitTabs.map((tab) => tab.id),
      );
  };
  // A pane's shell moving here, or a sidebar split's survivor, opens through the shell tab opener.
  useTerminalOpenRequests(contained ? null : conversationId, (request) =>
    openTerminalTab(request.key, { focus: request.focus }),
  );
  useEffect(() => {
    if (pending) return;
    store.setTerminalInventory(
      terminalsLoaded && terminalsKnown
        ? { status: "loaded", keys: terminalSignature ? terminalSignature.split("\n") : [] }
        : { status: "unknown" },
    );
  }, [store, terminalsLoaded, terminalsKnown, terminalSignature, pending]);

  // Side-chat and sub-agent tabs go once their session is known not to exist; a
  // lookup that fails for any other reason keeps them.
  const sessionIdsSignature = knownTabs
    .flatMap((tab) =>
      (tab.binding?.kind === "chat" || tab.binding?.kind === "agent") && tab.binding.id
        ? [tab.binding.id]
        : [],
    )
    .sort()
    .join("\n");
  useEffect(() => {
    if (pending || !sessionIdsSignature) return;
    let active = true;
    for (const sessionId of sessionIdsSignature.split("\n")) {
      getSessionSlim(sessionId).then(
        () => active && store.setSessionState(sessionId, "live"),
        (error: unknown) => {
          if (!active) return;
          const gone = error instanceof ApiError && (error.status === 404 || error.status === 410);
          store.setSessionState(sessionId, gone ? "gone" : "unknown");
        },
      );
    }
    return () => {
      active = false;
    };
  }, [store, sessionIdsSignature, pending]);

  const terminalLabel = useCallback(
    (key: string) => {
      const terminal = terminals.find((candidate) => terminalTabKey(candidate) === key);
      return terminal ? terminalDisplayLabel(terminal) : key.replace(/^terminal:/, "");
    },
    [terminals],
  );
  const agentTabIds = knownTabs.flatMap((tab) =>
    tab.binding?.kind === "agent" ? [subagentTabId(tab.binding.id)] : [],
  );
  const agentLabels = useSubagentTabLabels(agentTabIds);
  // Each browser tab is named after its page's live title, as the desktop shell reports it.
  const browserPages = useBrowserPageLabels(
    conversationId,
    knownTabs.flatMap((tab) => (tab.binding?.kind === "browser-view" ? [tab.binding.viewKey] : [])),
  );
  // PRs on new-tab pages and open PR tabs, named from what the session already knows of them.
  const recentPullRequestUrls = [
    ...new Set(
      knownTabs.flatMap((tab) =>
        tab.place.kind === "new"
          ? store.recentPlaces(tab.id).flatMap(({ place }) => recentPullRequestUrl(place) ?? [])
          : [],
      ),
    ),
  ];
  const openPullRequestUrls = [
    ...new Set(knownTabs.flatMap((tab) => tabPullRequestUrl(tab) ?? [])),
  ];
  // A PR tab is named by its title only where the new page shows. An empty session asks for no
  // route while the flag is off.
  const newPullRequestPage =
    usePullRequestNewPage(usePullRequestsV2() ? conversationId : "") === true;
  const pullRequestFacts = useRecentPullRequestFacts(conversationId, [
    ...new Set([...recentPullRequestUrls, ...openPullRequestUrls]),
  ]);
  const pullRequestRows = recentPullRequestRows(recentPullRequestUrls, pullRequestFacts);
  const openPullRequestRows = recentPullRequestRows(openPullRequestUrls, pullRequestFacts);
  // A PR tab's status, from its read details or the session's link; unknown until either says.
  const pullRequestStatusOf = (url: string) =>
    getPullRequestStatus(knownPullRequestStatus(url, pullRequestFacts));
  const chatTabs = knownTabs.filter((tab) => tab.binding?.kind === "chat");
  // In the order the review lists them, so a file tab's "2/3" matches what it shows.
  const orderedChangedPaths = useMemo(
    () =>
      groupChangedFiles([...changedFiles], filesPanelSort).flatMap((group) =>
        group.files.map((file) => file.path),
      ),
    [changedFiles, filesPanelSort],
  );
  const filePaths = knownTabs.flatMap((tab) =>
    tab.place.kind === "files" && tab.place.path !== undefined ? [tab.place.path] : [],
  );
  const chromeTitleOf = (railTab: ChromeRailTab | undefined): TabTitle => {
    const label = railTab?.label ?? CHROME_BROWSER_LABEL;
    return { label, tooltip: label, icon: PLACE_ICONS.chrome, connecting: false };
  };
  const titleOf = (tab: WorkspaceTab): TabTitle => {
    // The Chrome browser's tab goes by the host tab it shows.
    if (tab.place.kind === "chrome") return chromeTitleOf(shownChromeEntry?.railTab);
    const { place, binding } = tab;
    const page =
      binding?.kind === "browser-view" ? browserPages.pageFor(binding.viewKey) : undefined;
    const title = placeTitle(place, {
      otherFilePaths: filePaths.filter((path) => !(place.kind === "files" && place.path === path)),
      terminal: place.kind === "terminal" ? { label: terminalLabel(place.key) } : undefined,
      agentName: place.kind === "agent" ? agentLabels[subagentTabId(place.id)] : undefined,
      // Side chats are numbered in strip order, as the classic strip numbers them.
      chatTitle: place.kind === "chat" ? `Side chat ${chatTabs.indexOf(tab) + 1}` : undefined,
      spaceName: spaceTabs.nameOf(place),
      page: page ? { url: page.url, title: page.title } : undefined,
      // The classic pull request page keeps its tabs' numbered names.
      pullRequest:
        place.kind === "pull" && newPullRequestPage
          ? {
              number: pullRequestFacts.details.get(place.url)?.number,
              title: knownPullRequestTitle(place.url, pullRequestFacts),
            }
          : undefined,
      // An attached shell shows its terminal, so its icon follows that, not the list.
      connecting:
        binding?.kind === "terminal" &&
        !attachedShells.has(attachedShellKey(tab.id, binding.key)) &&
        terminalTabSpins(tabConnections.connectionOf(shellOf(tab, binding.key))),
      // A session file tab's place among the changes; a range lists other files.
      changedFiles: place.kind === "changes" && !place.range ? orderedChangedPaths : undefined,
    });
    const reviewsEveryFile =
      place.kind === "changes" && (place.path === undefined || (!place.range && !place.fileTab));
    const countBadge =
      reviewsEveryFile && changedCount > 0
        ? String(changedCount)
        : place.kind === "agents" && agentCount > 0
          ? subagentsWorking > 0
            ? `${subagentsWorking}/${agentCount}`
            : String(agentCount)
          : place.kind === "pulls" && pullRequestCount
            ? String(pullRequestCount)
            : undefined;
    return {
      label:
        title.truncate === "middle"
          ? truncateMiddle(title.label, MIDDLE_TRUNCATE_LENGTH)
          : title.label,
      tooltip:
        binding?.kind === "browser-view" ? browserTabInfo(title.tooltip, true) : title.tooltip,
      icon: PLACE_ICONS[title.icon],
      // A file tab shows its type's colored icon, as the Files tree does.
      ...(title.icon === "file" && place.kind === "files" && place.path !== undefined
        ? { filePath: place.path }
        : {}),
      badge: title.badge ?? countBadge,
      connecting: title.connecting,
    };
  };

  /** A recent (closed) place as the new-tab page lists it, titled from the place. */
  const recentOf = (recent: RecentPlace): NewTabRecent => {
    const placed = placeTitle(recent.place, {
      otherFilePaths: filePaths,
      agentName:
        recent.place.kind === "agent" ? agentLabels[subagentTabId(recent.place.id)] : undefined,
      chatTitle: recent.place.kind === "chat" ? "Side chat" : undefined,
      spaceName: spaceTabs.nameOf(recent.place),
      connecting: false,
    });
    const title = { ...placed, icon: PLACE_ICONS[placed.icon] };
    const path =
      recent.place.kind === "files" && recent.place.path !== undefined
        ? recent.place.path
        : undefined;
    const folder = path?.includes("/") ? path.slice(0, path.lastIndexOf("/")) : undefined;
    const Icon = title.icon;
    const pullRequestUrl = recentPullRequestUrl(recent.place);
    const pullRequest =
      pullRequestUrl === undefined ? undefined : pullRequestRows.get(pullRequestUrl);
    return {
      identity: recent.identity,
      label: title.label,
      ...(folder ? { description: folder } : {}),
      ...pullRequest,
      icon:
        path !== undefined ? (
          <FileTypeIcon path={path} />
        ) : (
          <Icon aria-hidden className="size-4 text-muted-foreground" />
        ),
    };
  };

  // ── Opening ──────────────────────────────────────────────────────────────
  const reportRefusal = (result: { ok: boolean } | { ok: false; reason: string }) => {
    if (!result.ok && "reason" in result) toast.error(result.reason);
  };

  const addBrowser = () => {
    void store
      .open({ place: { kind: "web" } }, { opener: "user", disposition: "new" })
      .then(reportRefusal);
    onReveal?.();
  };
  // The session whose Chrome browser takes the cursor in its address bar once, if its tab is new.
  const [chromeAddressFocus, setChromeAddressFocus] = useState<string | null>(null);
  const clearChromeAddressFocus = useCallback(() => setChromeAddressFocus(null), []);
  // Leaving it before its page showed drops the ask.
  const chromeShown = chromeAllowed && chrome.open && sidebarSelectedTab?.place.kind === "chrome";
  useEffect(() => {
    if (!chromeShown) setChromeAddressFocus(null);
  }, [chromeShown]);
  /**
   * Show the Chrome browser in its tab, adding the tab if there's none, as the classic rail does.
   * `newTab` also asks the host for a tab once the browser is open; `keepOpen` keeps it open
   * through a last-tab close the host hasn't carried out. False when it can't show.
   */
  const showChrome = ({
    newTab = false,
    keepOpen = false,
    fromNewTab,
  }: { newTab?: boolean; keepOpen?: boolean; fromNewTab?: TabId } = {}) => {
    if (!chromeAllowed || (newTab && chromeDrawing)) return false;
    if (!chromeRecord && fromNewTab === undefined) {
      const planned = store.planOpen({ place: CHROME_PLACE }, { opener: "user" });
      if (!planned.ok) {
        toast.error(planned.reason);
        return false;
      }
    }
    if (newTab && chrome.open) {
      chrome.openTab();
    } else {
      // The pane focuses a new tab it opens itself; this one is the host's, if it's new.
      if (newTab) setChromeAddressFocus(conversationId);
      chrome.setOpen(true, { cancelClosingLast: keepOpen });
    }
    if (fromNewTab !== undefined) store.fillNewTab(fromNewTab, CHROME_PLACE);
    else if (chromeRecord) store.select(chromeRecord.id);
    else void store.open({ place: CHROME_PLACE }, { opener: "user" });
    onReveal?.();
    return true;
  };
  // With Chrome browser as the default browser, links opened in this session land in it.
  const showChromeRef = useRef(showChrome);
  showChromeRef.current = showChrome;
  const takesChromeLinks = chromeAllowed && !pending && !contained;
  useEffect(() => {
    if (!takesChromeLinks) return;
    return registerChromeBrowserLinkHandler(conversationId, (url) => {
      // A link opens a page there, so its last tab closing mustn't close it meanwhile.
      if (!showChromeRef.current({ keepOpen: url !== null })) return false;
      if (url !== null) queueChromeBrowserLink(conversationId, url);
      return true;
    });
  }, [conversationId, takesChromeLinks]);
  // A Chrome record that just appeared (Reopen) opens the browser; one whose browser closed goes.
  const chromeSeen = useRef<{ store: typeof store; recordId: TabId | undefined } | null>(null);
  useLayoutEffect(() => {
    const seen = chromeSeen.current;
    if (pending || !chromeAllowed) {
      // The record there before access is known, so one reopened meanwhile still opens.
      if (seen?.store !== store) chromeSeen.current = { store, recordId: chromeRecord?.id };
      return;
    }
    chromeSeen.current = { store, recordId: chromeRecord?.id };
    if (!chromeRecord || chrome.open) return;
    if (seen?.store === store && seen.recordId !== chromeRecord.id) chrome.setOpen(true);
    else store.discard(chromeRecord.id);
  });
  /** Show a Chrome tab: its record in the store, and the tab on the host. */
  const selectChromeEntry = (entry: ChromeEntry) => {
    if (heldChromeEntry(entry.id)) return;
    if (entry.railTab.kind === "tab") chrome.select(entry.railTab.id);
    else if (entry.railTab.kind === "opening") chrome.selectOpening(entry.railTab.openingKey);
    store.select(entry.recordId);
    onReveal?.();
  };
  const inDrawer = placement === "drawer";
  // The wide strip's controls apply 48rem and wider. The drawer and a grid cell keep the classic strip.
  const wideStrip = useWideTabsSidebar() && !inDrawer && !contained;
  // Hotkeys and ⌘K rows act only while this panel is the keyboard target.
  const commandsActive = !pending && keyboardTarget;
  useNewBrowserHotkey(() => addBrowser(), showBrowserTab && commandsActive);
  // The desktop's New Browser Tab opens the default browser's kind, or Chrome where it's the only one.
  useDesktopCommand(
    "new-browser-tab",
    commandsActive && chromeAllowed
      ? () => {
          if (!showBrowserTab || effectiveDefaultBrowser() === "chrome")
            showChrome({ newTab: true });
          else addBrowser();
        }
      : null,
  );
  const shellLauncher = useShellLauncher(conversationId, {
    liveness,
    canEdit: isEditorLevel(permissionLevel),
    onOpened: openTerminalTab,
    onCreateStart: onShellCreateStart,
    onCreateError: onShellCreateFailed,
  });
  const activeHarness = useChatStore((state) => state.sessionHarness);
  const sideChatHarness = sessionHarness === undefined ? activeHarness : sessionHarness;
  const activeAgentId = useChatStore((state) => state.boundAgentId);
  const parentAgentId = agentId === undefined ? activeAgentId : agentId;
  const canStartSideChat = useCanStartSideChat(conversationId, permissionLevel);
  // An empty tab offers Resume while the sandbox is stopped, which Terminal and Diffs need.
  const sandboxStatus = useSandboxResume(conversationId).status;
  const sideChatAvailable = supportsSideChat(sideChatHarness, canStartSideChat);

  // A side chat the server created, or "Ask in side chat", announces itself here.
  const sideChatToOpen = useChatStore((state) => state.sideChatToOpen);
  const clearSideChatToOpen = useChatStore((state) => state.clearSideChatToOpen);
  useEffect(() => {
    if (sideChatToOpen === null || sideChatToOpen.parentId !== conversationId) return;
    const { childId } = sideChatToOpen;
    const subagentId = subagentSessionIdFromTab(childId);
    if (subagentId !== null) {
      void store.open({ place: { kind: "agent", id: subagentId } }, { opener: "user" });
    } else if (childId.startsWith("pending:")) {
      void store.open({ place: { kind: "chat" } }, { opener: "user", draftKey: childId });
    } else {
      const awaiting = useChatStore.getState().takeAwaitingSideChatDraft(conversationId);
      const draft =
        awaiting === undefined
          ? undefined
          : store
              .tabs()
              .find(
                (tab): tab is WorkspaceTab =>
                  !isUnknownTab(tab) &&
                  tab.binding?.kind === "chat" &&
                  tab.binding.draftKey === awaiting,
              );
      if (draft && store.completeDraftChat(draft.id, childId)) {
        useChatStore.getState().clearSideChatComposer(awaiting!);
        store.select(draft.id);
      } else {
        void store.open({ place: { kind: "chat", id: childId } }, { opener: "user" });
      }
    }
    onReveal?.();
    clearSideChatToOpen();
  }, [sideChatToOpen, conversationId, store, onReveal, clearSideChatToOpen]);

  // The New tab's "Search text" opens the same finder as ⌘K and its shortcut, where offered.
  const textSearchAvailable = useTextSearchAvailable(conversationId);
  const contentRef = useRef<HTMLDivElement>(null);

  // ── Closing ──────────────────────────────────────────────────────────────
  const canCloseShells = isEditorLevel(permissionLevel);
  /** Why `tab` can't close: the only empty New tab stays, and a shell needs edit access. */
  const closeRefusalFor = (tab: WorkspaceTabRecord | undefined): string | undefined => {
    if (!tab) return undefined;
    if (chromeDrawing && !isUnknownTab(tab) && tab.place.kind === "chrome") {
      return CHROME_DRAWING_REASON;
    }
    // Counted among the tabs the sidebar shows: one shown as a pane doesn't make room to close it.
    if (isOnlyEmptyNewTab(sidebarTabs, tab.id)) return LAST_NEW_TAB_REASON;
    if (!isUnknownTab(tab) && tab.binding?.kind === "terminal" && !canCloseShells) {
      return TAB_NOT_CLOSABLE_REASON;
    }
    return undefined;
  };
  // Closing the Chrome browser's tab hides the browser; its tabs stay open on the host.
  const hideChrome = async () => {
    chrome.setOpen(false);
    return true;
  };
  /**
   * A browser view goes after its tab, without holding the strip; a failure only says so.
   * Forgetting it is awaited so a failed save reaches the store's release log.
   */
  const releaseFor = (tab: WorkspaceTab) => {
    const binding = tab.binding;
    if (binding?.kind === "chat" && binding.id === undefined) {
      // A draft stops waiting for its native fork, so a fork that never comes can't take a
      // later draft's.
      const { draftKey } = binding;
      return async () => {
        useChatStore.getState().dropAwaitingSideChatDraft(draftKey);
        return true;
      };
    }
    if (binding?.kind === "chrome") return hideChrome;
    if (binding?.kind !== "browser-view") return undefined;
    return async () => {
      const closed = await closeBrowserView(conversationId, binding.viewKey);
      if (closed) await forgetBrowserTab(conversationId, binding.viewKey);
      else toast.error("Couldn't close the browser page. It may keep running until you quit.");
      return closed;
    };
  };
  /** One message for a close, however many of its shells kept running. */
  const reportShellsStillRunning = (keys: readonly string[]) => {
    const names = shellLabelList(keys.map(terminalLabel));
    const state = keys.length > 1 ? "They're still running." : "It's still running.";
    toast.error(`Couldn't close ${names}. ${state}`, {
      duration: Number.POSITIVE_INFINITY,
      closeButton: true,
    });
  };
  /**
   * How closing a bound tab treats its resource: a shell asks, then ends, before its
   * tab goes; a browser view is released after. A side chat or sub-agent tab only
   * hides; the chat keeps running and can be opened again.
   */
  const closeStepsFor = (tab: WorkspaceTab) => {
    const binding = tab.binding;
    if (binding?.kind === "terminal") {
      return {
        confirm: () => confirmCloseShell(binding.key),
        teardown: async () => {
          const ended = await endShell(binding.key);
          if (!ended) reportShellsStillRunning([binding.key]);
          return ended;
        },
      };
    }
    return { release: releaseFor(tab) };
  };
  /** Close a split's entry: every shell in it ends, asked about once, and their tabs go. */
  const closeShellGroup = (
    entry: ShellGroupEntry,
    source?: "pointer",
  ): Promise<{ ok: boolean }> => {
    if (!canCloseShells) return Promise.resolve({ ok: false });
    if (source === "pointer") stripWidth.closedByPointer();
    else stripWidth.closedByKeyboard();
    const keys = groupKeys(entry.group);
    let release: (() => void) | null = null;
    const closing = store
      .closeTerminalGroup(entry.memberIds, {
        terminalKeys: keys,
        // Once confirmed, the split takes no changes until its shells have ended. A split that
        // changed while asking closes nothing: the answer was about other shells.
        confirm: async () => {
          if (!(await confirmCloseShells(keys))) return false;
          if (!sameShellGroup(liveShellGroups(), entry.group.id, keys)) return false;
          release = beginClosingShells(conversationId, keys);
          return release !== null;
        },
        teardownFor: endShell,
      })
      .then((result) => {
        if (!result.ok && "failed" in result) reportShellsStillRunning(result.failed);
        return result;
      })
      .finally(() => release?.());
    onReveal?.();
    return closing;
  };
  /** Close a Chrome tab on the host, as the classic rail does; the single one is the whole browser. */
  const closeChromeEntry = (entry: ChromeEntry, source?: "pointer"): Promise<{ ok: boolean }> => {
    if (chromeDrawing) return Promise.resolve({ ok: false });
    if (entry.railTab.kind === "single")
      return store.close(entry.recordId, { release: hideChrome });
    if (source === "pointer") stripWidth.closedByPointer();
    else stripWidth.closedByKeyboard();
    if (entry.railTab.kind === "opening") chrome.cancelOpening(entry.railTab.openingKey);
    else chrome.close(entry.railTab.id, { whileShown: sidebarSelectedTabId === entry.recordId });
    return Promise.resolve({ ok: true });
  };
  // Moving the sidebar's last tab out as a pane leaves a New tab behind, so the sidebar is never
  // blank: the tab stays a pane, and the sidebar shows where to open the next thing.
  const sidebarEmptied = !pending && tabs.length > 0 && sidebarTabs.length === 0;
  const fillingEmptySidebar = useRef(false);
  useEffect(() => {
    if (!sidebarEmptied) {
      fillingEmptySidebar.current = false;
      return;
    }
    if (fillingEmptySidebar.current) return;
    fillingEmptySidebar.current = true;
    // Opened as the last close leaves one: it doesn't take the keyboard from the new pane.
    void store.open(
      { place: { kind: "new" } },
      { opener: "restore", disposition: "new", position: "end" },
    );
  }, [store, sidebarEmptied]);

  const newTab = () => {
    // "+" and its chord add the new tab at the far end, past every open tab.
    void openWorkspaceNewTab(conversationId);
    onReveal?.();
  };

  // The strip's tab list, which the chevron and ⌘K's "Search tabs…" open.
  const [tabSearchOpen, setTabSearchOpen] = useState(false);
  // Why a strip tab can't open as a pane beside the chat now; asked as its menu or ⌘K opens.
  const paneRefusalFor = (tabId: TabId): string | undefined => {
    const shellKey = shellKeyOfTab(tabId);
    if (shellKey !== null) {
      return terminalToPaneRefusal(conversationId, shellKey, terminalMoveScope.current);
    }
    return (
      appPaneRefusal(tabs.find((tab) => tab.id === tabId)) ??
      appPaneRoomRefusal(conversationId, tabId, { agentKey: paneAgentKey })
    );
  };
  const openAsPane = (tabId: TabId) => {
    const shellKey = shellKeyOfTab(tabId);
    if (shellKey !== null) {
      const refusal = openTerminalAsPane(conversationId, shellKey, terminalMoveScope.current);
      if (refusal) showToast(refusal);
      return;
    }
    const refusal = paneRefusalFor(tabId);
    if (refusal) showToast(refusal);
    else if (!openTabAsPane(conversationId, tabId, { agentKey: paneAgentKey })) {
      showToast("Open the session's terminal first, then try again.");
    }
  };
  // The web pages the sidebar shows itself, not those shown as panes.
  const sidebarBrowserViewIds = new Set(
    knownTabs.flatMap((tab) =>
      tab.binding?.kind === "browser-view" && !isShownAsPane(tab.id)
        ? [browserViewId(conversationId, tab.binding.viewKey)]
        : [],
    ),
  );
  // The Workspace settings' pinned pages and first page, as far as this session can show them.
  const tabSettings = useWorkspaceTabSettings();
  const actions = useWorkspaceSidebarTabActions({
    store,
    scopeId: commandsActive ? conversationId : null,
    stripWidth,
    sidebarOpen: open,
    entryIds: stripEntryIds.filter((entryId) => !heldChromeEntry(entryId)),
    selectedEntryId: stripValue === "" ? null : stripValue,
    // A split is one tab, which its own menu calls "Close split".
    selectedLabel: selectedGroup
      ? "split"
      : sidebarSelectedTab
        ? titleOf(sidebarSelectedTab).label
        : undefined,
    isHidden: isHiddenHere,
    closeRefusalFor: (tabId) => closeRefusalFor(tabs.find((tab) => tab.id === tabId)),
    canClose: (tab) =>
      (tab.binding?.kind !== "terminal" || canCloseShells) &&
      (tab.binding?.kind !== "chrome" || !chromeDrawing),
    // The Chrome browser's entries are one tab, which Move and Close other tabs act on.
    tabOfEntry: (entryId) => chromeEntryOf(entryId)?.recordId ?? entryId,
    closeStepsFor,
    releaseFor,
    // A split closes as one, asking once for its shells.
    closeEntry: (tabId, source) => {
      const group = groupEntryOf.get(tabId);
      if (group) return closeShellGroup(group, source);
      // A Chrome entry closes its host tab; Close tab on the Chrome record closes the host tab on screen.
      const chromeEntry =
        chromeEntryOf(tabId) ?? (tabId === chromeRecord?.id ? shownChromeEntry : undefined);
      return chromeEntry ? closeChromeEntry(chromeEntry, source) : null;
    },
    selectEntry: (entryId) => {
      const chromeEntry = chromeEntryOf(entryId);
      if (chromeEntry) selectChromeEntry(chromeEntry);
      return chromeEntry !== undefined;
    },
    // Filtered resources move past visible entries, and a split moves as one entry.
    // Reordering only shown entries keeps hidden tabs in their places.
    moveEntry: (tabId, delta) => {
      if (!toolStripHost && groupEntryOf.size === 0) return false;
      const from = reorderEntries.findIndex((entry) => entry.tabIds.includes(tabId));
      if (from === -1) return false;
      const over = reorderEntries[from + delta];
      const order = over && reorderStripEntries(reorderEntries, reorderEntries[from].key, over.key);
      if (order) reorderShown(order);
      return true;
    },
    offers: {
      newTab,
      searchTabs: () => setTabSearchOpen(true),
      // Offered where the session's view can show a tab beside the chat.
      ...(paneAgentKey !== null
        ? { openAsPane: { open: openAsPane, refusalFor: paneRefusalFor } }
        : {}),
    },
    pinning: {
      refusalFor: (tabId) => {
        if (groupEntryOf.has(tabId)) return SPLIT_PIN_REASON;
        if (tabId === chromeRecord?.id) return CHROME_PIN_REASON;
        return undefined;
      },
    },
    settingsPins: { pinned: tabSettings.pinned },
    // The desktop app's ⌘W closes the tab while the sidebar, or a web page it shows, has focus.
    ownsDesktopClose: (event) =>
      event.browserViewId !== null
        ? sidebarBrowserViewIds.has(event.browserViewId)
        : railRef.current?.contains(document.activeElement) === true ||
          (open && toolStripHost?.contains(document.activeElement) === true),
    tabGroups: {
      groupOf: tabGroupOf,
      merged: (tab) => {
        const url = tabPullRequestUrl(tab);
        return url !== undefined && pullRequestStatusOf(url) === "merged";
      },
    },
    onReveal,
  });
  const closeTab = actions.closeTab;

  // ── Commands, shared by "+", the menus and ⌘K ────────────────────────────
  const openablePanels = (["files", "changes", "github", "subagents", "tasks"] as const)
    .filter((page) => {
      if (page === "subagents") return true;
      if (page === "github") return showGithubTab;
      if (page === "tasks") return showTasksTab;
      return showFilesPanel;
    })
    // ⌘K, the "+" menu, the new-tab page and the tab all name Changes as local work.
    .map((tab) => ({
      tab,
      label: sessionToolLabel(tab),
    }));
  const openablePages = openablePanels.map((panel) => panel.tab).join(",");
  // A tab closing makes room for a pinned page that didn't fit; an unchanged apply does nothing.
  const tabCount = tabs.length;
  useEffect(() => {
    if (pending) return;
    const pages = new Set(openablePages.split(","));
    store.applyTabSettings(tabSettings, (page) => pages.has(page));
  }, [store, tabSettings, openablePages, pending, tabCount]);
  const facts: WorkspaceCommandFacts = {
    openablePanels,
    browser: showBrowserTab,
    ...(chromeAllowed
      ? { chromeBrowser: chromeDrawing ? unavailableBecause(CHROME_DRAWING_REASON) : AVAILABLE }
      : {}),
    sideChat: sideChatAvailable,
    shells: shellLauncher.shells,
    openPanels: sidebarTabs.flatMap((tab) => {
      if (tab.id === chromeRecord?.id) {
        return listedChromeEntries.map((entry) => ({
          key: entry.id,
          label: entry.railTab.label,
          active: entry.id === stripValue,
          closing: false,
          closable: !chromeDrawing,
        }));
      }
      const known = isUnknownTab(tab) ? null : tab;
      const title = known ? titleOf(known) : { label: "Unsupported tab", tooltip: "" };
      return [
        {
          key: tab.id,
          label: title.label,
          active: tab.id === sidebarSelectedTabId,
          closing: false,
          closable: closeRefusalFor(tab) === undefined,
        },
      ];
    }),
    // A grid cell leaves the new-shell chord to the routed session; its browser chord is its own.
    boundChords: { shell: !contained, browser: commandsActive },
    fullScreen: inDrawer ? null : maximized,
  };
  const openCommands = workspaceOpenCommands(facts);
  const showCommands = workspaceShowCommands(facts);
  const closeCommands = workspaceCloseCommands(facts);
  const fullScreenCommand = workspaceFullScreenCommand(facts);
  const tabActionCommands = actions.commands;
  const reopenCommand = tabActionCommandFor(tabActionCommands, "reopen");
  const unsavedTabIds = session.dirtyTabIds();
  const tabSearchEntries: TabSearchEntry[] = sidebarTabs.flatMap((tab) => {
    if (isUnknownTab(tab)) return [];
    if (tab.id === chromeRecord?.id) {
      return listedChromeEntries.map((entry) => ({
        tabId: entry.id,
        label: entry.railTab.label,
        tooltip: entry.railTab.label,
        icon: PLACE_ICONS.chrome,
        selected: entry.id === stripValue,
        group: tabGroupOf(tab),
        closable: !chromeDrawing,
      }));
    }
    const title = titleOf(tab);
    const pullRequestUrl = tabPullRequestUrl(tab);
    const pullRequestRow =
      pullRequestUrl === undefined ? undefined : openPullRequestRows.get(pullRequestUrl);
    return [
      {
        tabId: tab.id,
        label: title.label,
        tooltip: title.tooltip,
        icon: title.icon,
        ...(title.filePath !== undefined ? { filePath: title.filePath } : {}),
        selected: tab.id === sidebarSelectedTabId,
        group: tabGroupOf(tab),
        ...(pullRequestUrl !== undefined
          ? {
              pullRequest: {
                number: pullRequestRow?.detail,
                // The row's label is the PR's title once it carries a number beside it.
                title:
                  tab.place.kind === "pull" &&
                  tab.place.path === undefined &&
                  pullRequestRow?.detail
                    ? pullRequestRow.label
                    : undefined,
                description: pullRequestRow?.description,
                status: pullRequestStatusOf(pullRequestUrl),
              },
            }
          : {}),
        unsaved: unsavedTabIds.has(tab.id),
        closable: closeRefusalFor(tab) === undefined,
      },
    ];
  });
  // A Chrome entry closes its host tab, as its × does.
  const closeListedTab = (tabId: TabId) =>
    chromeEntryOf(tabId) ? actions.closeVisibleTab(tabId) : closeTab(tabId);
  // Each heading's buttons run the group's ⌘K commands, named and offered as those are.
  const tabSearchClosing: TabSearchClosing = {
    closeTab: closeListedTab,
    groupActions: (group) => {
      const { closeMerged, closeAll } = tabGroupDefinition(group);
      return [closeMerged, closeAll].flatMap((action) => {
        if (action === undefined) return [];
        const command = tabActionCommandFor(tabActionCommands, action);
        if (!command.availability.available) return [];
        return [
          {
            id: action,
            label: command.menuLabel,
            ariaLabel: command.label,
            run: () => runCommand(command),
          },
        ];
      });
    },
  };
  // A launch from a new-tab page turns that tab into the shell once it opens.
  const runCommand = (
    command: WorkspaceCommand,
    fromNewTab?: TabId,
    origin?: WorkspaceTabRunOrigin,
  ) => {
    if (!isCommandAvailable(command.availability)) return;
    switch (command.kind) {
      case "panel":
        if (fromNewTab) {
          store.fillNewTab(fromNewTab, settingsPagePlace(command.tab));
          return;
        }
        void openWorkspacePage(conversationId, command.tab).then(reportRefusal);
        onReveal?.();
        return;
      case "browser":
        if (fromNewTab) {
          store.fillNewTab(fromNewTab, { kind: "web" });
          return;
        }
        addBrowser();
        return;
      case "chrome-browser":
        showChrome({ newTab: true, fromNewTab });
        return;
      case "side-chat":
        if (fromNewTab) {
          store.fillNewTab(fromNewTab, { kind: "chat" });
          return;
        }
        void store.open({ place: { kind: "chat" } }, { opener: "user" }).then(reportRefusal);
        onReveal?.();
        return;
      case "shell":
        session.setPendingShellTab(fromNewTab ?? null);
        shellLauncher.launch(command.shell, { remember: !command.isDefault });
        return;
      case "show": {
        const chromeEntry = chromeEntryOf(command.panelKey);
        if (chromeEntry) selectChromeEntry(chromeEntry);
        else store.select(command.panelKey);
        onReveal?.();
        return;
      }
      case "close":
        closeListedTab(command.panelKey);
        return;
      case "full-screen":
        onToggleMaximized();
        return;
      case "tab-action":
        actions.run(command, origin);
        return;
    }
  };
  const sessionTools: ComponentProps<typeof SessionToolStrip>["tools"][number][] = openCommands
    .filter((command) => command.kind === "panel")
    .map((command) => {
      const { icon: Icon } = WORKSPACE_PANEL_TABS[command.tab];
      return {
        id: command.tab,
        label: command.menuLabel,
        icon: <Icon className="size-4" />,
        disabled: pending || !isCommandAvailable(command.availability),
      };
    });
  for (const { id, kind, icon: Icon } of [
    { id: "browser", kind: "browser", icon: GlobeIcon },
    { id: "chrome-browser", kind: "chrome-browser", icon: MonitorPlayIcon },
    { id: "shell", kind: "shell", icon: SquareTerminalIcon },
    { id: "sidechat", kind: "side-chat", icon: MessageSquareIcon },
  ] as const) {
    if (kind === "browser" && !showBrowserTab) continue;
    const command = openCommands.find((candidate) => candidate.kind === kind);
    const hasTab = stripToolTabs(id).length > 0;
    if (!command && !hasTab) continue;
    sessionTools.push({
      id,
      label: sessionToolLabel(id),
      icon: <Icon className="size-4" />,
      disabled: pending || (!hasTab && (!command || !isCommandAvailable(command.availability))),
    });
  }
  if (showContentSearch && showFilesPanel) {
    sessionTools.push({
      id: "content-search",
      label: WORKSPACE_PANEL_TABS["content-search"].label,
      icon: <SearchIcon className="size-4" />,
      disabled: pending,
    });
  }
  function stripToolTabs(id: string) {
    return sidebarTabs.filter(
      (tab): tab is WorkspaceTab => !isUnknownTab(tab) && sessionToolId(tab) === id,
    );
  }
  const selectSessionTool = (id: string) => {
    const tool = sessionTools.find((candidate) => candidate.id === id);
    if (!tool || tool.disabled) return;
    const candidates = stripToolTabs(id).filter((tab) => {
      if (id !== "shell") return true;
      // Shell's only new-tab page is its chooser, which comes back instead of opening another.
      if (tab.place.kind === "new") return true;
      const binding = tab.binding;
      return (
        binding?.kind === "terminal" &&
        !closingTerminalKeys?.includes(binding.key) &&
        !isClosingShell(conversationId, binding.key) &&
        terminals.some((terminal) => terminal.running && terminalTabKey(terminal) === binding.key)
      );
    });
    // Keep the last selection even after its visits fall out of the bounded history.
    const remembered = candidates.find((tab) => tab.id === lastSelectedToolTabs.current.get(id));
    const { visits, cursor } = store.history.state;
    const recent = visits
      .slice(0, cursor + 1)
      .reverse()
      .map((visit) => candidates.find((tab) => tab.id === visit.tabId))
      .find((tab) => tab !== undefined);
    const existing = remembered ?? recent ?? candidates[0];
    if (existing) {
      store.select(existing.id);
      onReveal?.();
      return;
    }
    if (id === "shell") {
      // Opening the tool shows the original chooser; only choosing a shell starts one.
      void store
        .open({ place: { kind: "new", app: "terminal" } }, { opener: "user" })
        .then(reportRefusal);
      onReveal?.();
      return;
    }
    if (id === "content-search") {
      void openWorkspacePage(conversationId, "content-search").then(reportRefusal);
      onReveal?.();
      return;
    }
    // Opening the tool shows the host's browser, as the classic rail does, without a new tab.
    if (id === "chrome-browser") {
      showChrome();
      return;
    }
    const command = openCommands.find((candidate) =>
      candidate.kind === "panel"
        ? candidate.tab === id
        : candidate.kind === (id === "sidechat" ? "side-chat" : id),
    );
    if (command) runCommand(command);
  };
  useWorkspacePaletteCommands({
    conversationId,
    // With the sidebar closed, New workspace tab still opens it; the rest say why they wait.
    commands: !commandsActive
      ? []
      : open
        ? [...openCommands, ...showCommands, ...closeCommands, ...tabActionCommands]
        : tabActionCommands,
    onRun: (command) => runCommand(command),
  });
  // ── Content ──────────────────────────────────────────────────────────────
  // Pages keep their tree, list and scroll while another tab shows; dirty editors stay mounted.
  const [visitedPages, setVisitedPages] = useState<ReadonlySet<TabId>>(() => new Set());
  useEffect(() => {
    if (!selectedTab || selectedTab.binding) return;
    const keepsState = ["files", "changes", "search", "pulls", "agents", "tasks"].includes(
      selectedTab.place.kind,
    );
    if (!keepsState || visitedPages.has(selectedTab.id)) return;
    setVisitedPages((current) => new Set([...current, selectedTab.id]));
  }, [selectedTab, visitedPages]);
  const dirtyTabIds = session.dirtyTabIds();
  const mountedTabs = knownTabs.filter(
    (tab) =>
      tab.id === selectedTabId ||
      visitedPages.has(tab.id) ||
      dirtyTabIds.has(tab.id) ||
      appPaneHosts.has(tab.id),
  );
  // The sidebar's own place for tab content; a tab shown as a pane moves to its pane's host.
  const [railSlot, setRailSlot] = useState<HTMLElement | null>(null);

  // A tab that became a pane, or the Chrome browser's tab once access is lost, leaves the
  // strip, so the strip shows another tab.
  const selectedChromeHidden = chromeHidden && selectedTabId === chromeRecord?.id;
  const selectedInPane =
    selectedTabId !== null &&
    (isShellInMainSplit(selectedTabId) ||
      (appPaneHosts.has(selectedTabId) && splitKeys.includes(appPaneKey(selectedTabId))) ||
      selectedChromeHidden);
  const firstStripEntry = stripEntryIds[0];
  const nextStripTabId =
    firstStripEntry === undefined
      ? null
      : (chromeEntryOf(firstStripEntry)?.recordId ?? firstStripEntry);
  useEffect(() => {
    if (!selectedInPane || nextStripTabId === null) return;
    // The hidden Chrome tab gives its visit to the one shown instead, so Forward keeps its steps.
    if (selectedChromeHidden && selectedTabId !== null) {
      store.selectAmong(nextStripTabId, [selectedTabId, nextStripTabId]);
    } else store.select(nextStripTabId);
  }, [selectedInPane, selectedChromeHidden, selectedTabId, nextStripTabId, store]);
  // Each pane's row names its tab as the strip would. A pane for a tab this window doesn't have,
  // such as one another window opened, says so; its Close removes it.
  useEffect(() => {
    for (const tabId of appPaneHosts.keys()) {
      const tab = knownTabs.find((candidate) => candidate.id === tabId);
      if (!tab) continue;
      const { label, tooltip, icon, filePath } = titleOf(tab);
      setAppPaneTitle(conversationId, tabId, {
        label,
        tooltip,
        icon,
        filePath,
      });
    }
    for (const tabId of appPaneTabIds(splitKeys)) {
      if (tabs.some((tab) => tab.id === tabId)) continue;
      setAppPaneTitle(conversationId, tabId, ELSEWHERE_PANE_TITLE);
    }
  });
  // A tab closed here while it's a pane takes its pane with it. Only a tab this window has held
  // can close here: the split is shared with the session's other windows, whose tabs this one
  // doesn't have, so a pane for a tab it never had stays.
  const knownTabIds = new Set(tabs.map((tab) => tab.id));
  const heldTabIds = useRef(new Map<string, Set<TabId>>());
  const held = heldTabIds.current.get(conversationId);
  const closedAppPanes = appPaneTabIds(splitKeys)
    .filter((tabId) => !knownTabIds.has(tabId) && held?.has(tabId))
    .join("\n");
  useEffect(() => {
    if (pending) return;
    const ids = heldTabIds.current.get(conversationId) ?? new Set<TabId>();
    for (const tab of tabs) ids.add(tab.id);
    heldTabIds.current.set(conversationId, ids);
  });
  useEffect(() => {
    if (pending || !closedAppPanes) return;
    for (const tabId of closedAppPanes.split("\n")) {
      removeSplitPane(mainSplitTarget(conversationId), appPaneKey(tabId));
    }
  }, [pending, closedAppPanes, conversationId]);
  // A strip tab dragged out over the session's panes opens there as a pane, on the side it meets.
  // Frames stop taking the pointer meanwhile, as for a divider, so the drag reaches the panes.
  const framesPaused = useRef<(() => void) | null>(null);
  // A maximized sidebar covers the panes, so a tab dragged over it stays in the sidebar.
  const dragOutOffered = paneAgentKey !== null && !maximized;
  // A drag over the panes whose strip can no longer drop there, as when the agent's pane goes
  // or the session switches, lets the frames take the pointer again and drops its preview.
  useEffect(() => {
    if (!dragOutOffered) return;
    return () => {
      if (!framesPaused.current) return;
      framesPaused.current();
      framesPaused.current = null;
      setPendingAppPaneDrop(conversationId, null);
    };
  }, [conversationId, dragOutOffered]);
  const paneDropAt = (tabId: TabId | null, point: { x: number; y: number }) => {
    if (tabId === null) return null;
    const shellKey = shellKeyOfTab(tabId);
    if (shellKey !== null) {
      return terminalPaneDropAt(conversationId, shellKey, point, terminalMoveScope.current);
    }
    return appPaneRefusal(tabs.find((tab) => tab.id === tabId)) === undefined
      ? appPaneDropAt(conversationId, point, paneAgentKey)
      : null;
  };
  const tabDragOut: StripDragOut = {
    over: (entryKey, point) => {
      if (point && !framesPaused.current) framesPaused.current = paneDividerDrag.begin();
      if (!point) {
        framesPaused.current?.();
        framesPaused.current = null;
      }
      setPendingAppPaneDrop(
        conversationId,
        point ? paneDropAt(tabOfStripEntry(entryKey), point) : null,
      );
    },
    drop: (entryKey, point) => {
      const tabId = tabOfStripEntry(entryKey);
      // Measured again at the drop: the panes may have changed since the preview.
      const drop = paneDropAt(tabId, point);
      if (tabId === null || drop === null) return false;
      const shellKey = shellKeyOfTab(tabId);
      return shellKey !== null
        ? dropTerminalAsPane(conversationId, shellKey, drop, terminalMoveScope.current)
        : dropTabAsPane(conversationId, tabId, drop, paneAgentKey);
    },
  };
  // A pane's Close and Move to sidebar act on its tab as the strip would.
  const paneTabActions = useRef({ closeTab, onReveal });
  paneTabActions.current = { closeTab, onReveal };
  useEffect(() => {
    setAppPaneTabActions(conversationId, {
      // A pane whose tab this window doesn't have closes on its own.
      close: (tabId) => {
        if (store.findTab(tabId)) paneTabActions.current.closeTab(tabId);
        else removeSplitPane(mainSplitTarget(conversationId), appPaneKey(tabId));
      },
      moveToSidebar: (tabId) => {
        removeSplitPane(mainSplitTarget(conversationId), appPaneKey(tabId));
        store.select(tabId);
        paneTabActions.current.onReveal?.();
      },
    });
    return () => setAppPaneTabActions(conversationId, null);
  }, [conversationId, store]);

  // One stable registrar per tab, so an editor registers its guard once per dirty spell.
  const leaveGuardRegistrars = useRef(new Map<TabId, (guard: LeaveGuard) => () => void>());
  const leaveGuardRegistrar = (tabId: TabId) => {
    let registrar = leaveGuardRegistrars.current.get(tabId);
    if (!registrar) {
      registrar = (guard) => session.registerLeaveGuard(tabId, guard);
      leaveGuardRegistrars.current.set(tabId, registrar);
    }
    return registrar;
  };
  useEffect(() => {
    leaveGuardRegistrars.current.clear();
  }, [session]);

  // One tab takes the panel's keyboard commands, though panes keep others on screen: a tab shown
  // as a pane once focus moves into its pane, else the sidebar's selected tab.
  const [focusedPaneTabId, setFocusedPaneTabId] = useState<TabId | null>(null);
  useEffect(() => {
    // A pane that went forgets its focus, so the tab shown there again takes no keys until focused.
    setFocusedPaneTabId((current) =>
      current !== null && !appPaneHosts.has(current) ? null : current,
    );
    if (appPaneHosts.size === 0) return;
    const onFocusIn = (event: FocusEvent) => {
      const target = event.target instanceof Element ? event.target : null;
      let owner: TabId | null = null;
      for (const [tabId, host] of appPaneHosts) {
        if (target && host.contains(target)) owner = tabId;
      }
      // ⌘K or a menu opening over the page lists the owner's commands, so it keeps them.
      if (owner === null && target && isInFocusOwningLayer(target)) return;
      setFocusedPaneTabId(owner);
    };
    document.addEventListener("focusin", onFocusIn);
    return () => document.removeEventListener("focusin", onFocusIn);
  }, [appPaneHosts]);
  const keyboardTabId =
    focusedPaneTabId !== null && appPaneHosts.has(focusedPaneTabId)
      ? focusedPaneTabId
      : sidebarSelectedTabId;

  const renderTabContent = (tab: WorkspaceTab, selected: boolean, inPane = false): ReactNode => {
    // A pane beside the chat is on screen whether or not the sidebar is, unless it's hidden.
    const active = inPane ? !hiddenAppPanes.has(tab.id) : selected && open && !inert;
    const { place } = tab;
    switch (place.kind) {
      case "new":
        return (
          <NewTabPage
            place={place}
            onPlaceChange={(next) => void store.navigate(tab.id, next, { replace: true })}
            // The Chrome browser shows only in the sidebar.
            commands={
              inPane
                ? openCommands.filter((command) => command.kind !== "chrome-browser")
                : openCommands
            }
            textSearch={textSearchAvailable}
            onTextSearch={() => requestTextSearch(conversationId)}
            // A space shows only in the sidebar, so a New tab page in a pane offers none.
            spaces={inPane ? NO_SPACES : spaceTabs.newTabSpaces}
            onOpenPlace={(next) => {
              store.fillNewTab(tab.id, next);
            }}
            onRunCommand={(command) => runCommand(command, tab.id)}
            recents={store
              .recentPlaces(tab.id)
              .filter((recent) => !inPane || recent.place.kind !== "space")
              .map(recentOf)}
            onOpenRecent={(identity) => {
              const result = store.openRecent(tab.id, identity);
              if (!result.ok) toast.error(result.reason);
            }}
            onDismiss={sidebarTabs.length > 1 ? () => closeTab(tab.id) : undefined}
            sandbox={sandboxStatus}
            notice={
              <SandboxResumeNotice
                sessionId={conversationId}
                layout="banner"
                className="rounded-lg border"
              />
            }
            // A New tab the user opened takes focus; one left by the last close doesn't.
            autoFocus={active && tab.openedBy !== "restore"}
          />
        );
      case "files":
      case "changes":
      case "pulls":
      case "pull": {
        if ((place.kind === "files" || place.kind === "changes") && !showFilesPanel) {
          return (
            <Unavailable
              text={
                place.kind === "files"
                  ? "This session has no files to show."
                  : "This session has no changes to show."
              }
            />
          );
        }
        if ((place.kind === "pulls" || place.kind === "pull") && !showGithubTab) {
          return <Unavailable text="This session has no pull requests to show." />;
        }
        // Each view registers its ⌘K rows in a scope of its own, so two of a kind, a pane's
        // and the sidebar's, neither replace nor withdraw each other's; only the owner offers them.
        const ownsKeyboard = commandsActive && tab.id === keyboardTabId;
        const view = (
          <PaletteCommandScope enabled={ownsKeyboard}>
            <WorkspacePlaceView
              conversationId={conversationId}
              tabId={tab.id}
              place={place}
              filesTab={tab.role === "files"}
              active={active}
              keyboardTarget={ownsKeyboard}
              onNavigate={(next, navigateOptions) =>
                store.navigate(tab.id, next, navigateOptions).then((result) => {
                  reportRefusal(result);
                  return result.ok;
                })
              }
              onOpen={(link, openOptions) => {
                void openWorkspaceLink(conversationId, link, openOptions).then(reportRefusal);
                onReveal?.();
              }}
              onCommentOnFile={
                canCommentLevel(permissionLevel)
                  ? (request) => {
                      void openWorkspaceLink(
                        conversationId,
                        { place: { kind: "files", path: request.path } },
                        { opener: "user" },
                        { commentSelection: request, position: commentSelectionLines(request) },
                      ).then(reportRefusal);
                      onReveal?.();
                    }
                  : undefined
              }
              files={{
                sort: filesPanelSort,
                onSortChange,
                showHidden: filesPanelShowHidden,
                onShowHiddenChange,
                permissionLevel,
              }}
              position={session.fileRequest(tab.id)?.position}
              commentSelection={session.fileRequest(tab.id)?.commentSelection}
              landing={store.landing(tab.id)}
              registerLeaveGuard={leaveGuardRegistrar(tab.id)}
            />
          </PaletteCommandScope>
        );
        return place.kind === "pulls" || place.kind === "pull" ? (
          <RenderErrorBoundary name="pull requests" resetKey={conversationId}>
            {view}
          </RenderErrorBoundary>
        ) : (
          view
        );
      }
      case "tasks":
        return (
          <RenderErrorBoundary name="tasks" resetKey={conversationId}>
            <TasksPanel
              conversationId={conversationId}
              active={active}
              renderWorkflowRuns={(workflowId) => (
                <SessionDescendantRuns sessionId={conversationId} workflowId={workflowId} />
              )}
            />
          </RenderErrorBoundary>
        );
      case "agents":
        if (!rootSessionId) return <Unavailable text="This session has no agents yet." />;
        return (
          <SubagentPanelOpenerContext.Provider value={subagentPanelOpener ?? null}>
            <SubagentsPanel conversationId={conversationId} rootSessionId={rootSessionId} />
          </SubagentPanelOpenerContext.Provider>
        );
      case "search":
        if (!showContentSearch || !showFilesPanel) {
          return (
            <Unavailable
              text={`The ${WORKSPACE_TEXT_SEARCH_COPY.panel} isn't available in this session.`}
            />
          );
        }
        return (
          <ContentSearchPanel
            conversationId={conversationId}
            onFileSelect={(path, fileOptions) =>
              void openWorkspaceFile(conversationId, path, fileOptions, "user").then(reportRefusal)
            }
          />
        );
      case "terminal": {
        // A shown shell renders in the shell host below; its tab panel stays empty.
        if (shellShows(tab)) return null;
        const connection: TerminalTabConnection =
          tab.binding?.kind === "terminal"
            ? tabConnections.connectionOf(shellOf(tab, tab.binding.key))
            : { kind: "ended" };
        return (
          <TerminalTabStatus
            connection={connection}
            sandboxNotice={tabConnections.sandboxNotice(connection)}
            onResumeSession={isEditorLevel(permissionLevel) ? resumeSession : undefined}
            resumingSession={tabConnections.resumingSession}
            onTryAgain={retryTerminals}
            // Only the owner can attach a runner, so only the owner gets the command.
            localReconnectCommand={
              isOwnerLevel(permissionLevel) ? tabConnections.localReconnectCommand : undefined
            }
          />
        );
      }
      case "chrome":
        // Mounted only while shown, as its stream runs while it is.
        if (!chromeAllowed || !chrome.open) return null;
        return (
          <RenderErrorBoundary name="Chrome browser" resetKey={conversationId}>
            <ChromeBrowserPane
              key={conversationId}
              conversationId={conversationId}
              readOnly={!isOwnerLevel(permissionLevel)}
              active={active}
              className="min-h-0 flex-1"
              pickedTabId={chrome.pickedTabId}
              onTabsChange={chrome.applyReport}
              onNewTabsDropped={chrome.dropOpening}
              onNewTabSent={chrome.markNewTabSent}
              focusAddress={chromeAddressFocus === conversationId}
              onFocused={clearChromeAddressFocus}
            />
          </RenderErrorBoundary>
        );
      case "web": {
        if (!showBrowserTab || tab.binding?.kind !== "browser-view") {
          return <Unavailable text="Web pages open in the desktop app." />;
        }
        const { viewKey } = tab.binding;
        return (
          <BrowserPane
            key={viewKey}
            conversationId={browserViewId(conversationId, viewKey)}
            agentBrowser={viewKey === AGENT_BROWSER_TAB_ID}
            active={active && browserActive}
            className="min-h-0 flex-1"
          />
        );
      }
      case "chat": {
        if (tab.binding?.kind !== "chat") return null;
        const binding = tab.binding;
        const childId = binding.id ?? binding.draftKey;
        return (
          <SideChatPane
            key={childId}
            childId={childId}
            selectionParentId={active ? conversationId : undefined}
            onStart={(text) =>
              startSideChat({
                conversationId,
                harness: sideChatHarness,
                parentAgentId,
                draftKey: binding.draftKey,
                text,
                onCreated: (createdId) => {
                  store.completeDraftChat(tab.id, createdId);
                },
              })
            }
          />
        );
      }
      case "space":
        // A space runs once: in the sidebar, never as a pane too.
        return inPane ? null : spaceTabs.render(tab, selected, active, spaceToolbar);
      case "agent":
        return (
          <SubagentTabPane
            key={place.id}
            sessionId={place.id}
            label={agentLabels[subagentTabId(place.id)] ?? SUBAGENT_TAB_FALLBACK_LABEL}
          />
        );
    }
  };

  // All tabs: before the tabs in the classic strip; in the wide strip it starts with the tabs, and
  // the list opens from beside Full screen.
  const tabSearch = !pending && tabs.length > 0 && (
    <WorkspaceTabSearch
      anchorRef={toolStripHost ? toolbarRef : undefined}
      trailing={wideStrip}
      open={tabSearchOpen}
      onOpenChange={setTabSearchOpen}
      entries={tabSearchEntries}
      closing={tabSearchClosing}
      reopen={
        reopenCommand.availability.available
          ? {
              label: reopenCommand.menuLabel,
              ...(reopenCommand.shortcut ? { shortcut: shortcutKeys(reopenCommand.shortcut) } : {}),
            }
          : null
      }
      onChoose={(choice) => {
        const command =
          choice.kind === "reopen"
            ? reopenCommand
            : showCommands.find((candidate) => candidate.panelKey === choice.tabId);
        if (command) runCommand(command);
      }}
    />
  );

  const selectedUnknown = tabs.find((tab) => tab.id === selectedTabId && isUnknownTab(tab));
  // The Chrome browser's tab, as the host's own tabs; its menu acts on the tab as a whole but Close.
  const chromeStripEntries = (tabId: TabId, index: number): WorkspaceSidebarStripEntry[] =>
    chromeEntries.map((entry) => {
      const title = chromeTitleOf(entry.railTab);
      return {
        key: entry.id,
        tab: (
          <StripTab
            tabId={entry.id}
            index={index}
            title={title}
            selected={entry.id === stripValue}
            closable={!chromeDrawing}
            onClose={(source) => actions.closeVisibleTab(entry.id, source)}
            width={stripWidth.width}
            onKeyDown={(event) => actions.handleTabKeyDown(event, tabId, entry.id)}
            menu={
              <StripTabMenu
                items={actions.menuItemsFor(tabId, title.label, !chromeDrawing, entry.id)}
              />
            }
          />
        ),
      };
    });
  const mergedHeader = Boolean(toolStripHost && !spaceTabs.fullScreen);
  const activeHeaderHost =
    mergedHeader && open && !inert && !inertPending && !masked && (maximized || width > 0)
      ? headerHost
      : null;

  const fullScreenButton = !inDrawer && !spaceTabs.fullScreen && (
    <WorkspaceTabTooltip
      label={fullScreenCommand?.menuLabel ?? "Full screen"}
      shortcut={shortcutKeys("workspace.toggleFullScreen")}
    >
      <Button
        type="button"
        variant="ghost"
        aria-label={fullScreenCommand?.menuLabel ?? "Full screen"}
        aria-pressed={maximized}
        onClick={onToggleMaximized}
        disabled={pending}
        size="icon-xs"
        className="flex size-6 text-muted-foreground hover:text-foreground"
      >
        {maximized ? <MinimizeIcon className="size-4" /> : <MaximizeIcon className="size-4" />}
      </Button>
    </WorkspaceTabTooltip>
  );

  const rail = (
    <aside
      aria-label="Workspace"
      {...commandRegionProps("workspace")}
      ref={railInertRef}
      tabIndex={-1}
      aria-hidden={!open}
      data-workspace-design="tabs"
      data-collapsed={width === 0 || undefined}
      data-maximized={maximized || undefined}
      // Its own name, not data-state: a data-state change restyles everything inside the rail.
      data-rail-state={open ? "open" : "closed"}
      data-animate-visibility={animateVisibility || undefined}
      data-resizing={resizing || undefined}
      className={
        inDrawer
          ? "workspace-panel-motion @container/rail relative flex h-full min-h-0 flex-col overflow-hidden bg-card"
          : cn(
              "workspace-panel-motion @container/rail relative z-40 hidden md:flex md:min-h-0 md:flex-col md:overflow-hidden md:border-l md:border-border md:bg-card",
              maximized ? "md:absolute md:inset-0" : "md:shrink-0",
              contained &&
                "flex min-h-0 flex-col overflow-hidden border-l border-border bg-card shrink-0",
              contained && maximized && "absolute inset-0",
            )
      }
      style={
        maximized || inDrawer
          ? undefined
          : ({
              width: open ? width : 0,
              "--omnigent-reserved-width": `${width}px`,
            } as CSSProperties)
      }
    >
      <div
        data-workspace-panel-inner
        className={cn(
          "relative flex h-full min-h-0 shrink-0 flex-col",
          // Skips rendering the subtree without discarding it, so a warm switch
          // never shows the outgoing session's contents but pays no full recalc.
          masked && "[content-visibility:hidden]",
        )}
        style={{ width: maximized || inDrawer ? "100%" : `calc(${width}px - 1px)` }}
      >
        {!maximized && !inDrawer && (
          <WorkspaceRailEdgeHandle handleProps={handleProps} pending={pending} />
        )}
        <WorkspaceSidebarFrame
          stripWidth={stripWidth}
          tabListRef={toolbarRef}
          headerActionsRef={mergedHeader ? setHeaderHost : undefined}
          leading={
            // A full screen space fills the bar with its own controls.
            spaceTabs.fullScreen ? null : (
              // ‹ › and the tab list sit together, without the strip's gap.
              <div className={cn("flex items-center", mergedHeader ? "min-w-0" : "shrink-0")}>
                {!pending && onHistoryGo && (
                  <WorkspaceHistoryChevrons commands={historyCommands} onGo={onHistoryGo} />
                )}
                {!wideStrip && tabSearch}
                {mergedHeader && !pending && !tabIsToolTitle && (
                  <h2 className="truncate px-1 text-ui font-medium">{toolLabel}</h2>
                )}
              </div>
            )
          }
          tabs={
            pending || spaceTabs.fullScreen
              ? null
              : {
                  value: stripValue,
                  onValueChange: (entryId) => {
                    const chromeEntry = chromeEntryOf(entryId);
                    if (chromeEntry) selectChromeEntry(chromeEntry);
                    else store.select(entryId);
                  },
                  componentId: "chat.right_rail.workspace_tabs",
                  scope: toolStripHost
                    ? `${conversationId}:${selectedToolId ?? "other"}`
                    : conversationId,
                  onReorder: (activeKey, overKey) => {
                    // The Chrome browser's tabs move together, in the host's order.
                    const keyOf = (key: string) => chromeEntryOf(key)?.recordId ?? key;
                    const order = reorderStripEntries(
                      reorderEntries,
                      keyOf(activeKey),
                      keyOf(overKey),
                    );
                    if (order) reorderShown(order);
                  },
                  ...(dragOutOffered ? { dragOut: tabDragOut } : {}),
                  pinsStayPut: pinsStayPutIn(stripWidth.areaWidth),
                  // Switch app preserves a tab's position across tools, so index before filtering.
                  entries: tabs
                    .map((tab, index): RecordStripEntries => {
                      if (isHiddenHere(tab.id) || (toolStripHost && !belongsToTool(tab)))
                        return null;
                      if (tab.id === chromeRecord?.id) return chromeStripEntries(tab.id, index);
                      const selected = tab.id === selectedTabId;
                      const groupEntry = groupEntryOf.get(tab.id);
                      if (groupEntry) {
                        // A group shows once, at its first member's place.
                        if (groupEntry.memberIds[0] !== tab.id) return null;
                        const keys = groupKeys(groupEntry.group);
                        const focusedLabel = terminalLabel(groupEntry.group.split.focusedKey);
                        const representative = representativeOf(groupEntry);
                        return {
                          key: `group:${groupEntry.group.id}`,
                          tab: (
                            <StripTab
                              tabId={representative}
                              index={index}
                              title={{
                                label: `${focusedLabel} +${keys.length - 1}`,
                                tooltip: keys.map(terminalLabel).join(", "),
                                icon: PLACE_ICONS.terminal,
                                connecting: false,
                              }}
                              selected={groupEntry === selectedGroup}
                              closable={canCloseShells}
                              onClose={(source) => actions.closeVisibleTab(representative, source)}
                              width={stripWidth.width}
                              onKeyDown={(event) => actions.handleTabKeyDown(event, representative)}
                              menu={
                                <StripTabMenu
                                  items={[
                                    {
                                      id: "close-split",
                                      label: "Close split",
                                      disabled: !canCloseShells,
                                      // From its own menu, which has focus: the close is the sidebar's.
                                      onSelect: () =>
                                        actions.closeVisibleTab(representative, undefined, true),
                                    },
                                    // Its focused shell opens as a pane; the others stay here.
                                    ...actions
                                      .menuItemsFor(representative, focusedLabel, canCloseShells)
                                      .filter((item) => item.id === "open-as-pane"),
                                  ]}
                                />
                              }
                            />
                          ),
                        };
                      }
                      if (isUnknownTab(tab)) {
                        return {
                          key: tab.id,
                          tab: (
                            <StripTab
                              tabId={tab.id}
                              index={index}
                              title={UNSUPPORTED_TAB_TITLE}
                              selected={selected}
                              closable
                              onClose={(source) => closeTab(tab.id, source)}
                              width={stripWidth.width}
                              onKeyDown={(event) => actions.handleTabKeyDown(event, tab.id)}
                              menu={null}
                            />
                          ),
                        };
                      }
                      const title = titleOf(tab);
                      if (toolLabel) {
                        const overview = overviewTabLabel(tab);
                        if (overview) title.label = tabIsToolTitle ? toolLabel : overview;
                      }
                      // The × is hidden where the tab can't close, not left as a dead control.
                      const closable = closeRefusalFor(tab) === undefined;
                      const pinned = !toolStripHost && isPinnedTab(tab);
                      return {
                        key: tab.id,
                        pinned,
                        tab: (
                          <StripTab
                            tabId={tab.id}
                            index={index}
                            title={title}
                            pinned={pinned}
                            unseen={tab.unseen === true || tab.attention !== undefined}
                            selected={selected}
                            closable={closable}
                            onClose={(source) => closeTab(tab.id, source)}
                            width={stripWidth.width}
                            onKeyDown={(event) => actions.handleTabKeyDown(event, tab.id)}
                            menu={
                              <StripTabMenu
                                items={actions.menuItemsFor(tab.id, title.label, closable)}
                              />
                            }
                          />
                        ),
                      };
                    })
                    .flat()
                    .filter((entry) => entry !== null),
                }
          }
          placeholder={
            spaceTabs.fullScreen && !pending ? (
              <SpaceFullScreenSlot
                onToolbar={setSpaceToolbar}
                sidebarOpen={sidebarOpen}
                onOpenSidebar={onOpenSidebar}
              />
            ) : (
              <span className="px-1 text-ui text-muted-foreground">Workspace</span>
            )
          }
          afterTabs={
            // Below 160px "+" would run under Full screen, so it gives way; ⌘K and its chord still open a tab.
            !toolStripHost &&
            !pending &&
            !spaceTabs.fullScreen && (
              <div className="contents @max-[160px]/rail:hidden">
                <NewTabButton onClick={newTab} divider={!wideStrip} />
              </div>
            )
          }
          trailing={
            <>
              {/* Leaving a full screen space shows its session, so the button shows the
                session's harness, with its composer controls in a popover. */}
              {spaceTabs.fullScreen && (
                <SpaceOpenSessionButton
                  sessionId={conversationId}
                  onOpenSession={onToggleMaximized}
                  className="text-muted-foreground hover:text-foreground"
                />
              )}
              {!spaceTabs.fullScreen && wideStrip && tabSearch ? (
                <>
                  {!toolStripHost && <StripDivider />}
                  {tabSearch}
                </>
              ) : null}
              {fullScreenButton}
              {/* A full screen space leaves closing to the header's toggle, which the tool strip hides. */}
              {onHide && (!spaceTabs.fullScreen || toolStripHost) && (
                // A narrow strip leaves its room to "+"; the header's toggle still closes the panel.
                // Under the tool strip the header has no toggle, so the X stays.
                <WorkspacePanelCloseButton
                  onClose={onHide}
                  className={toolStripHost ? undefined : "@max-[240px]/rail:hidden"}
                />
              )}
            </>
          }
          banner={
            selectedTab?.attention && (
              <AttentionBar
                label={titleOf({ ...selectedTab, place: selectedTab.attention.place }).label}
                onShow={() => void store.showAttention(selectedTab.id)}
                onDismiss={() => store.dismissAttention(selectedTab.id)}
              />
            )
          }
          contentRef={contentRef}
        >
          {pending ? (
            <div className="flex min-h-0 flex-1 flex-col items-center justify-center gap-2 text-muted-foreground">
              <Spinner />
              <span className="text-ui">Starting workspace…</span>
            </div>
          ) : (
            <>
              <div ref={setRailSlot} data-workspace-tab-slot="" className="contents" />
              {mountedTabs.map((tab) => {
                const paneHost = appPaneHosts.get(tab.id);
                const selected = paneHost !== undefined || tab.id === selectedTabId;
                return (
                  <MovableTabPanel key={tab.id} target={paneHost ?? railSlot}>
                    <WorkspaceSidebarTabPanel tabId={tab.id} selected={selected}>
                      <WorkspacePanelHeaderContext.Provider
                        value={tab.id === sidebarSelectedTabId ? activeHeaderHost : null}
                      >
                        {renderTabContent(tab, selected, paneHost !== undefined)}
                      </WorkspacePanelHeaderContext.Provider>
                    </WorkspaceSidebarTabPanel>
                  </MovableTabPanel>
                );
              })}
              {shownShellKeys.length > 0 && (
                <div
                  data-workspace-terminal-host=""
                  className={cn(
                    "absolute inset-0 flex min-h-0 flex-col",
                    "bg-card",
                    selectedShellKey === null && HIDDEN_LAYER,
                  )}
                >
                  <WorkspacePanelHeaderContext.Provider
                    value={selectedShellKey !== null ? activeHeaderHost : null}
                  >
                    <SidebarTerminalPanes
                      conversationId={conversationId}
                      shownKey={selectedShellKey}
                      mountedKeys={mountedShellKeys}
                      readOnly={!isOwnerLevel(permissionLevel)}
                      visible={selectedShellKey !== null && open && !inert}
                      autoFocusKey={autoFocusTerminalKey}
                      onFocusShell={selectFocusedShell}
                    />
                  </WorkspacePanelHeaderContext.Provider>
                </div>
              )}
              {selectedUnknown && (
                <UnsupportedTabContent onClose={() => closeTab(selectedUnknown.id)} />
              )}
            </>
          )}
        </WorkspaceSidebarFrame>
      </div>
      {masked && <WorkspaceMaskPlaceholder ref={maskPlaceholderRef} />}
    </aside>
  );
  return (
    <>
      {toolStripHost &&
        createPortal(
          <SessionToolStrip
            tools={sessionTools}
            activeId={open ? selectedToolId : null}
            onSelect={selectSessionTool}
            onCollapse={() => onHide?.()}
          />,
          toolStripHost,
        )}
      {rail}
    </>
  );
}

/** The tool owning the selected store tab, independent of whether its panel is open. */
function sessionToolId(tab: WorkspaceTabRecord | undefined) {
  if (!tab || isUnknownTab(tab)) return null;
  if (tab.role === "files") return "files";
  switch (tab.place.kind) {
    case "files":
    case "changes":
    case "tasks":
      return tab.place.kind;
    case "pull":
    case "pulls":
      return "github";
    case "agent":
    case "agents":
      return "subagents";
    case "terminal":
      return "shell";
    case "web":
      return "browser";
    case "chrome":
      return "chrome-browser";
    case "chat":
      return "sidechat";
    case "search":
      return "content-search";
    case "new":
      return tab.place.app === "terminal" ? "shell" : null;
    case "space":
      return null;
  }
}

function sessionToolLabel(id: ReturnType<typeof sessionToolId>): string {
  switch (id) {
    case "browser":
      return "Browser";
    case "chrome-browser":
      return CHROME_BROWSER_LABEL;
    case "shell":
      return "Shell";
    case "sidechat":
      return "Side chat";
    case "changes":
      return LOCAL_CHANGES_LABEL;
    case null:
      return "Workspace";
    default:
      return WORKSPACE_PANEL_TABS[id].label;
  }
}

/** The landing page's tab name when a separate heading already names its tool. */
function overviewTabLabel({ place }: WorkspaceTab): string | null {
  switch (place.kind) {
    case "files":
      return place.path === undefined ? "File tree" : null;
    case "changes":
      return !place.range && !place.fileTab ? "Changed files" : null;
    case "pulls":
      return "All pull requests";
    case "agents":
      return "All agents";
    case "tasks":
      return "Task list";
    case "search":
      return place.query ? null : "Search text";
    default:
      return null;
  }
}

function AttentionBar({
  label,
  onShow,
  onDismiss,
}: {
  label: string;
  onShow: () => void;
  onDismiss: () => void;
}) {
  return (
    <div
      role="status"
      className="flex shrink-0 items-center gap-2 border-b border-border bg-muted/40 px-3 py-1.5 text-ui"
    >
      <span className="min-w-0 flex-1 truncate">An agent opened {label} here.</span>
      <Button type="button" size="xs" variant="outline" onClick={onShow}>
        Show
      </Button>
      <Button type="button" size="xs" variant="ghost" onClick={onDismiss}>
        Dismiss
      </Button>
    </div>
  );
}

/** Names a shell tab showing one shell; a tab rebound to another shell is a new entry. */
function attachedShellKey(tabId: TabId, terminalKey: string): string {
  return `${tabId}\u0000${terminalKey}`;
}

function Unavailable({ text }: { text: string }) {
  return (
    <div className="flex flex-1 items-center justify-center px-6 text-center text-sm text-muted-foreground">
      {text}
    </div>
  );
}

/** A pane's title for a tab this window doesn't have. */
const ELSEWHERE_PANE_TITLE: AppPaneTitle = {
  label: "This tab is in another window",
  tooltip: "Its tab is open in another window of this session. Close this pane to remove it here.",
  icon: AppWindowIcon,
};

/** Why `tab`, other than a shell's, can't show as a pane beside the chat; absent when it can. */
function appPaneRefusal(tab: WorkspaceTabRecord | undefined): string | undefined {
  if (!tab || isUnknownTab(tab)) return "This tab can't show as a pane.";
  if (tab.place.kind === "space") return "A space shows in the sidebar.";
  if (tab.place.kind === "chrome") return "The Chrome browser shows in the sidebar.";
  return undefined;
}

export const WorkspaceTabsPanel = memo(WorkspaceTabsPanelImpl);
