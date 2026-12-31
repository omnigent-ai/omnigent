import {
  useNestedSessionDrafts,
  withNestedSessionDrafts,
  removeNestedSessionDraft,
  discardNestedSessionDraft,
  nestedSessionSidebarKey,
} from "@/lib/nestedSessionDrafts";
import {
  EVERY_SESSION_FAMILY_COLLAPSED,
  continuesSessionFamily,
  heldFolderRows,
  orderSessionFamilies,
  isIndentedSibling,
  isSessionPinned,
  sessionFamilyGroups,
  type CollapsedSessionFamilies,
} from "@/lib/sessionFamilies";
import { isPlainPrimaryClick } from "@/lib/isPlainPrimaryClick";
import { isSupersededWrite } from "@/lib/supersededWrite";
import { filterSessionScope, sessionVisibility } from "@/lib/sessionVisibility";
import {
  forkSourceRegistrations,
  hasPendingForkSources,
  subscribeForkSources,
  takeListedForkSources,
} from "@/lib/forkSources";
import { useGridSessions } from "@/grid/GridSessionsContext";
import { GridSidebar } from "@/grid/GridWorkspace";
import { GridDropTargets, SPLIT_EDGES, type GridDropTarget } from "@/grid/GridDropTargets";
import { gridSessionIds, splitGrid } from "@/grid/gridLayout";
import { getCurrentUserId } from "@/lib/identity";
import { withBasePath } from "@/lib/basePath";
import { attachBrowserView, detachBrowserViews } from "@/lib/browserViewAttachment";
import { onSessionCreatedHere, onSessionCreationAttempt } from "@/lib/sessionCreations";
import { sessionIdAtPath } from "@/lib/sessionRoutes";
import { isTempConvId } from "@/lib/tempConversationId";
import { switchSessionBeforeNavigate } from "@/lib/warmSessionSwitch";
import { PinCapacityContext, SidebarConfigContext } from "@/lib/sidebarConfig";
import {
  useProjectFolderCollapse,
  useProjectFolderPageSize,
} from "@/lib/projectFolderPaginationPreferences";
import { useSessionRowQuickActions } from "@/lib/sessionRowQuickActionsPreferences";
import { useNestedAgentsPlacement } from "@/lib/nestedAgentsPlacementPreferences";
import { FactoryAvatar } from "@/projectHome/FactoryAvatar";
import { apiRoleId, personName } from "@/projectHome/factoryTicketLabels";
import {
  LEAD_IDENTITY_ID,
  factoryKeys,
  type FactorySettings,
  type IdentityPage,
  type ProjectIdentity,
} from "@/lib/factoryApi";
import { factoryRoleAccessRefused } from "@/lib/factoryRoleAccess";
import { isFactoryRoleSession } from "@/lib/sessionCapabilities";
import {
  useFactorySessionRole,
  useSidebarTeamSessions,
  useSidebarSharedTeamSessions,
  useFactorySessionProjectFixed,
  useFactoryRoleSessionActionsHidden,
  isCachedFactoryRoleCurrentSession,
  isFactorySessionSummary,
} from "@/projectHome/useFactorySessionRole";
import { offersAnyHarness, useCuratedOutHarnesses } from "@/hooks/useCuratedOutHarnesses";
import { useInertRef } from "@/hooks/useInertRef";
import { useDebouncedValue } from "@/hooks/useDebouncedValue";
import { useMenuGuardedTooltip } from "@/hooks/useMenuGuardedTooltip";
import { useSidebarDisplayPagination } from "@/hooks/useSidebarDisplayPagination";
import { useStableArray } from "@/hooks/useStableArray";
import { useSidebarWorkingIds } from "@/hooks/useSidebarWorkingIds";
import { useSidebarData, useSidebarView, type SidebarListQuery } from "@/hooks/useSidebarData";
import { useArchivedSessions } from "@/hooks/useScopeCache";
import { useSidebarSharedProjects } from "@/hooks/useSidebarSharedProjects";
import { InfiniteScrollSentinel, type AutoLoadBudget } from "@/components/InfiniteScrollSentinel";
import {
  type ComponentType,
  type CSSProperties,
  type KeyboardEvent,
  type MouseEvent,
  type ReactNode,
  type RefObject,
  createContext,
  type ContextType,
  memo,
  useCallback,
  useContext,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import { createPortal } from "react-dom";
import {
  AppWindowIcon,
  ArchiveIcon,
  BellIcon,
  BellOffIcon,
  ArrowUpDownIcon,
  ArchiveRestoreIcon,
  BotIcon,
  CheckIcon as CheckMarkIcon,
  ChevronLeftIcon,
  ChevronRightIcon,
  CopyIcon,
  ClockIcon,
  ClockPlusIcon,
  CircleAlertIcon,
  CircleStopIcon,
  CornerDownRightIcon,
  FolderGit2Icon,
  FolderIcon,
  FolderInputIcon,
  FolderMinusIcon,
  FolderOpenIcon,
  GitBranchIcon,
  GitForkIcon,
  GitPullRequestIcon,
  Grid2X2Icon,
  InboxIcon,
  ListChecksIcon,
  ListChevronsDownUpIcon,
  ListChevronsUpDownIcon,
  ListFilterIcon,
  LaptopIcon,
  LayoutDashboardIcon,
  LinkIcon,
  Loader2Icon,
  MailIcon,
  MailOpenIcon,
  MessageCircleDashedIcon,
  MessageCirclePlusIcon,
  Maximize2Icon,
  Minimize2Icon,
  MoreHorizontalIcon,
  PencilIcon,
  PinIcon,
  PinOffIcon,
  PlusIcon,
  SearchIcon,
  Settings2Icon,
  ShareIcon,
  SmilePlusIcon,
  SquareIcon,
  SquareCheckIcon,
  Trash2Icon,
  UserRoundIcon,
  UsersIcon,
  WalletIcon,
  WorkflowIcon,
  XIcon,
  type LucideIcon,
} from "lucide-react";
import {
  DndContext,
  closestCenter,
  KeyboardSensor,
  DragOverlay,
  type DragEndEvent,
  type DragStartEvent,
  MeasuringStrategy,
  MouseSensor,
  pointerWithin,
  useDraggable,
  useDroppable,
  useSensor,
  useSensors,
  type KeyboardSensorOptions,
  type MeasuringConfiguration,
  type MouseSensorOptions,
} from "@dnd-kit/core";
import {
  arrayMove,
  SortableContext,
  sortableKeyboardCoordinates,
  verticalListSortingStrategy,
  useSortable,
} from "@dnd-kit/sortable";
import { useProjectOrder, useSaveProjectOrder } from "@/hooks/useProjectOrder";
import { useIsMutating, useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import { PIN_WRITE_MUTATION_KEY } from "@/lib/sessionListCache";
import {
  canFlagUnread,
  isInMutedProject,
  isSessionMuted,
  showsUnreadFor,
  useMutedProjects,
} from "@/lib/sessionMute";
import {
  Link,
  ScopedStableNavigation,
  useLocation,
  useNavigate,
  useNavigationType,
  useParams,
  useRebasePath,
} from "@/lib/routing";
import { SidebarHeaderActions, SidebarSearchButton } from "./SidebarHeaderActions";
import omnigentWordmark from "@/assets/omnigent-wordmark.svg";
import { Button } from "@/components/ui/button";
import { OmniGlassSurface } from "@/components/OmniGlassSurface";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  ContextMenu,
  ContextMenuContent,
  ContextMenuItem,
  ContextMenuSeparator,
  ContextMenuSub,
  ContextMenuSubContent,
  ContextMenuSubTrigger,
  ContextMenuTrigger,
} from "@/components/ui/context-menu";
import { HoverCard, HoverCardContent, HoverCardTrigger } from "@/components/ui/hover-card";
import {
  DropdownMenu,
  DropdownMenuCheckboxItem,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
  DropdownMenuSub,
  DropdownMenuSubContent,
  DropdownMenuSubTrigger,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import {
  type Conversation,
  type PinnedConversationsResult,
  useBulkArchiveConversations,
  useBulkDeleteConversations,
  useBulkMoveToProject,
  useProjects,
  useProjectSessions,
  useMoveToProject,
  useMoveToNest,
  useSessionSearch,
  useCreateProject,
  useDeleteProject,
  useRenameProject,
  useProjectConfig,
  useUpdateProjectConfig,
  PINNED_CONVERSATIONS_KEY,
  useTogglePinnedConversation,
  useReorderPinnedConversations,
  useSetConversationMuted,
  setConversationPinned,
  useRenameConversation,
  useAutomationsEnabled,
  type ProjectSummary,
} from "@/hooks/useConversations";
import { fetchConversationById, useOpenSessionRow } from "@/hooks/useOpenSessionRow";
import { isOwnerLevel } from "@/lib/permissionsApi";
import { getProject, projectByIdKey, projectAfterCreateConflict } from "@/lib/projectsApi";
import { useHosts, type Host } from "@/hooks/useHosts";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled, isSingleUserMode, SHARING_OFF_REASON } from "@/lib/capabilities";
import { useProjectKanbanEnabled } from "@/lib/projectKanbanPreferences";
import { useBranding } from "@/lib/branding";
import { MainSessionStatusBadge } from "@/shell/MainSessionStatusBadge";
import { useMainSessionLink } from "@/shell/useMainSessionLink";
import { relativeTime } from "@/lib/relativeTime";
import { showToast } from "@/components/ui/toast";
import { getShareableAppLink, getShareableSessionLink } from "@/lib/shareLink";
import { showArchiveUndoToast } from "./archiveUndoToast";
import { copyLinkWithToast } from "./copyLinkWithToast";
import {
  type ProjectExpansionCommand,
  type ProjectExpansionId,
  type ProjectMoveDestination,
  type ProjectOrderingFacts,
  type ProjectSortChoice,
  type ProjectSortOrder,
  PROJECT_MOVE_DESTINATIONS,
  PROJECT_MOVE_MENU_LABELS,
} from "./projectCommands/ordering";
import { usePublishProjectOrdering } from "./projectCommands/projectOrderingStore";
import { usePinOrderPaletteCommands } from "./PinOrder";
import { useSidebarNavCommands, useSidebarNavDestinations } from "./sidebarNavCommands";
import {
  projectListControls,
  SELECT_SESSIONS,
  type SelectionScope,
  selectSessionsEntry,
  sidebarEntryPaletteCommands,
} from "./sidebarEntryCommands";
import {
  useQuickPickPaletteCommands,
  useQuickPickPaletteEnabled,
} from "./screenCommands/useQuickPickPaletteCommands";
import {
  GROUPING_LABELS,
  ORDERING_LABELS,
  SHOW_LABELS,
  type SidebarViewChoices,
  sidebarViewChoices,
  sidebarViewCommands,
} from "./sidebarViewCommands";
import { unpinWithUndo } from "./unpinUndoToast";
import { useArchivePrompt } from "./ArchivePrompt";
import { SessionActionsProvider, useSessionActions } from "./useSessionActions";
import {
  useBulkSessionPaletteCommands,
  useSessionSelectionPaletteCommands,
} from "./sessionCommands/useBulkSessionPaletteCommands";
import { nestDestinations, nestLabel } from "./nestDestinations";
import { ProjectSettingsDialog } from "./ProjectSettingsDialog";
import { consumeProjectRename, useProjectActionStore } from "./projectCommands/projectActionStore";
import { ProjectRowIcon } from "./ProjectPicker";
import { EmojiPicker } from "@/components/ProjectIconPicker";
import { Badge } from "@/components/ui/badge";
import { SessionStateBadge } from "@/components/SessionStateBadge";
import { useSessionRunnerOnline } from "@/hooks/RunnerHealthProvider";
import { sessionQueryOptions, useActiveRootSessionId } from "@/hooks/useSession";
import { stateAsOf } from "@/hooks/useSessionPullRequests";
import { isSessionStoppable } from "@/lib/sessionStop";
import { SidebarEditRow } from "./SidebarEditRow";
import { USER_SESSION_TITLE_MAX_CHARS } from "@/lib/sessionTitles";
import { isInClosedSidebar, registerSidebarRename } from "./sidebarRename";
import { hasSessionDraft, useHasSessionDraft, useSessionDraftIds } from "@/lib/sessionDrafts";
import { useOptimisticTitle } from "@/lib/optimisticTitles";
import type { SessionState } from "@/hooks/useSessionState";
import { useSessionBadgeStates } from "@/hooks/useSessionBadgeStates";
import { useSessionIndicatorState } from "@/hooks/useSessionIndicatorState";
import { hiddenRowsMarkerState } from "@/shell/hiddenRowsMarker";
import { useChatStore } from "@/store/chatStore";
import {
  isConversationUnseen,
  isExplicitlyUnread,
  markConversationRead,
  markConversationUnread,
  useUnseenTick,
} from "@/hooks/useUnseenConversations";
import { cn } from "@/lib/utils";
import { parseSessionPullRequestUrl } from "@/lib/sessionPullRequestUrl";
import { usePullRequestsV2 } from "@/lib/workspaceSurfaces";
import { COPY_BRANCH_NAME_LABEL, copyBranchName } from "@/pullRequestPage/PullRequestBranchRow";
import {
  useFileViewerConversationId,
  useShowPullRequests,
  useShowsPullRequestTabs,
} from "@/shell/FileViewerContext";
import { IconButton } from "@/shell/PullRequestPanelControls";
import { useChatPullRequestLinkBehavior } from "@/shell/pullRequestLinks/chatPullRequestLinkBehavior";
import { useRegisterPullRequestTabOpener } from "@/shell/pullRequestLinks/linkRequests";
import { sessionCodeHostLinks } from "@/shell/pullRequestReview";
import { useOmnigentAnalytics } from "@/lib/analytics";
import { type SwipeAction, useSwipeActions } from "@/lib/swipeActionPreferences";
import {
  finishActiveRowGesture,
  ROW_GESTURE_HOLD_MS,
  ROW_MENU_SYNTHETIC,
  ROW_SWIPE_COMMIT_PX,
  RowGesturePointerSensor,
  useRowGesture,
} from "@/hooks/useRowGesture";
import { isDesktopLayout, useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { useOpenSessionWindow } from "@/hooks/useOpenSessionWindow";
import { isOwnSessionWindow } from "@/lib/sessionWindow";
import {
  isSideBySideSidebarViewport,
  useIsSideBySideSidebarViewport,
} from "@/hooks/useIsSideBySideSidebarViewport";
import { useIOSNativeKeyboardInset } from "@/hooks/useIOSNativeKeyboardInset";
import { OWNS_LEFT_SWIPE_ATTRIBUTE, useSidebarSwipeToClose } from "@/hooks/useSidebarSwipeToClose";
import { useSidebarSwipeToOpen } from "@/hooks/useSidebarSwipeToOpen";
import { useResizableSidebar } from "@/hooks/useResizableSidebar";
import { useTouchClient } from "@/hooks/useTouchClient";
import { SESSION_HOTKEY_DIGITS, useSessionNumberHotkeys } from "@/hooks/useSessionNumberHotkeys";
import { usePublishSidebarSessionOrder } from "@/hooks/useSidebarSessionOrder";
import {
  leavingSessionOfOpenView,
  leaveSessionView,
  navigateAfterArchiving,
  newSessionPathFor,
} from "./sessionCommands/archiveNavigation";
import { useCommandHoldStore, useCommandHoldTracking } from "@/hooks/useCommandHold";
import { type DesktopCommand, useAvailableDesktopCommands } from "@/lib/desktopCommands";
import {
  isAndroidShell,
  isElectronShell,
  isIOSShell,
  isMacElectronShell,
} from "@/lib/nativeBridge";
import { isTextEntry } from "@/lib/hotkeys";
import {
  type SessionFilter,
  readSidebarArchived,
  readSidebarOwnerFilter,
  resolveSidebarOwnerFilter,
  writeSidebarArchived,
  writeSidebarOwnerFilter,
  type SidebarOwnerFilter,
} from "@/lib/sessionFilterPreferences";
import {
  SIDEBAR_GROUPINGS,
  SIDEBAR_SHOW_FIELDS,
  sidebarBaseOrdering,
  type SidebarGrouping,
  type SidebarOrdering,
  type SidebarShowField,
  type SidebarViewPreferences,
} from "@/lib/sidebarViewPreferences";
import {
  ExtensionPrimaryNavigation,
  useExtensionPrimaryNavEntries,
} from "@/extensions/ExtensionPrimaryNavigation";
import { useHiddenSidebarNavItems } from "@/lib/sidebarHiddenNavItems";
import { PrimaryNavLink } from "@/shell/PrimaryNavLink";
import {
  SPACES_ICON,
  SPACES_PATH,
  SpaceSidebarNav,
  useFullScreenSpaceId,
} from "@/spaces/ui/SpaceSidebarNav";
import { useSpacesEnabled } from "@/spaces/ui/spaceQueries";
import {
  PromotedNavCustomization,
  PromotedNavItemMenu,
  type PromotedNavItem,
} from "./SidebarPromotedNav";
import { useExtensions } from "@/extensions/ExtensionProvider";
import { extensionPathParts, resolveExtensionPageFromPath } from "@/extensions/catalog";
import { type CreatedProject, NewProjectButton } from "./NewProjectButton";
import { SessionImportStatus } from "./SessionImportStatus";
import { useSessionImportStore } from "@/store/sessionImport";
import { useSettingsRoute, useTrackSettingsReturn } from "./settingsNav";
import { SettingsSidebar } from "./settingsSearch/SettingsSidebar";
import {
  type ActiveChatOverride,
  clearLegacyPinnedConversationIds,
  COLLAPSED_SESSION_FAMILIES_STORAGE_KEY,
  COLLAPSED_SIDEBAR_SECTIONS_STORAGE_KEY,
  computeNextActiveOverride,
  conversationDisplayLabel,
  dedupeConversationsById,
  EXPANDED_AUTOMATION_FAMILIES_STORAGE_KEY,
  EXPANDED_PROJECT_SECTIONS_STORAGE_KEY,
  groupConversations,
  MAX_STORED_COLLAPSED_SESSION_FAMILIES,
  moveCustomOrder,
  placeForksBelowSources,
  orderByPinnedTimestamp,
  appendPinWrites,
  pinOrderWrites,
  isPinOrderUnit,
  readPinnedConversationIds,
  resolveSidebarDrop,
  type SidebarDropTarget,
  sortConversations,
  startCustomOrder,
  STATUS_BUCKETS,
  type StatusBucket,
  statusBucket,
  DATE_BUCKETS,
  dateBucket,
  writeLegacyPinnedConversationIds,
  isOwnedByViewer,
  isSharedAutomationRun,
  sessionBelongsToProject,
  sessionInSidebarFolder,
  sessionsListAcceptsDrop,
  UNTITLED_CONVERSATION_LABEL,
  withAutomationFolder,
} from "./sidebarNav";
import { CREATED_BY_SESSION_LABEL_KEY, useSessionCreator } from "./CreatedBySession";
import { SidebarServerPicker } from "./SidebarServerPicker";
import { isRowFullyVisible } from "./sidebarRowVisibility";
import {
  type VirtualRowPlacement,
  VirtualSessionRows,
  virtualRowStyle,
} from "./VirtualSessionRows";
import { useHarnessLabels } from "@/lib/agentLabels";
import { nativeCodingAgentForSession } from "@/lib/nativeCodingAgents";
import { normalizePullRequestInfo, usePullRequestInfo } from "@/hooks/usePullRequests";
import {
  getPullRequestStatus,
  hasNewerPullRequestLifecycle,
  pullRequestStatusPresentation,
  type PullRequestStatusSummary,
} from "@/lib/pullRequestStatus";
import {
  SessionEnvironmentLabel,
  SessionHarnessIcon,
  sessionLocationLabel,
  sessionRepoName,
  SessionMetaLine,
  SessionUpdatedLabel,
  useSessionBranch,
} from "./sessionRowMeta";
import { AutomationSourcesDeleteNotice } from "@/components/scheduled/AutomationSourceDeleteNotice";
import {
  automationPagePath,
  canCreateAutomationFromSession,
  automationDeletedWith,
  useDeleteSourceAutomations,
} from "@/lib/automationFromSession";
import { automationRunTaskId } from "@/lib/automationSessions";
import { SessionActionMenuItem } from "@/components/SessionActionMenuItem";
import { useSessionActionRestrictions } from "@/hooks/useSessionActionRestrictions";
import {
  SIDEBAR_ROW,
  SIDEBAR_ROW_MOBILE_INSET,
  SIDEBAR_HOVER_HIGHLIGHT,
  SIDEBAR_ACTIVE_HIGHLIGHT,
  SIDEBAR_GRID_MEMBER_HIGHLIGHT,
  SIDEBAR_GRID_SELECTED_RING,
  SIDEBAR_OPEN_MENU_HIGHLIGHT,
  SIDEBAR_FAMILY_BRANCH,
  SIDEBAR_FAMILY_LINE,
  SIDEBAR_FAMILY_STEM,
} from "./sidebarStyles";
import { isCanvasPathname } from "@/canvas/canvasNavigation";
import {
  PROJECT_ID_PARAM,
  projectHomePath,
  projectLeadLandingPath,
  projectNameFromHomePath,
} from "@/projectHome/projectHomeNavigation";
import {
  resolvedSharedProjectId,
  sharedProjectLookupOptions,
  useFactoryFeature,
} from "@/projectHome/useFactoryProject";
import { getEmbedRoot } from "../lib/host";
import { canCreateProject, projectsMatching } from "./projectChoices";
import {
  ARCHIVE_SESSION_KEYS,
  CompactShortcutKeys,
  FORK_SESSION_KEYS,
  newSessionAriaShortcut,
  newSessionShortcutKeys,
  PIN_SESSION_KEYS,
  sessionNumberAriaShortcut,
  sessionNumberShortcutKeys,
} from "@/components/KeyboardShortcut";

// Positioning for a row's trailing session-state badge, at the row's trailing
// icon edge. Wide rows fade it on hover so the pin + kebab take its place.
const SESSION_STATE_SLOT_CLASS =
  "-translate-y-1/2 pointer-events-none absolute flex h-5 items-center transition-opacity md:group-has-[:focus-visible]:opacity-0 md:group-has-[[data-testid=conversation-actions][aria-expanded=true]]:opacity-0 group-has-[[data-session-shortcut-hint]]:opacity-0";
const SESSION_STATE_SLOT_WIDE_CLASS = "md:group-hover:opacity-0";
// Sidebar width under which hover actions move into a panel beside the row.
const NARROW_ACTIONS_WIDTH_PX = 320;

// Small markers (running/starting/unseen dot, or the draft pencil when there's
// no session state) get a fixed size-6 centered box so their glyph lands 16px
// from the right edge — lining up vertically with the desktop kebab and the
// size-6 section-header icons above (the marker column) in every viewport. The
// "awaiting" pill keeps its natural width — a fixed box would clip its "Needs
// response" label.
function isDotMarker(state: SessionState | null): boolean {
  return state === null || state.kind !== "awaiting";
}
const SESSION_STATE_DOT_SLOT_CLASS = "w-6 justify-center";

// Per trailing slot: the title's right reserve, and with the w-6 shared icon,
// a wider reserve plus the icon offset that sits it just left of the slot.
const TRAILING_SLOT_LAYOUT = {
  awaiting: { reserve: "pr-29", sharedReserve: "pr-36", sharedIcon: "right-29" },
  marker: { reserve: "pr-8", sharedReserve: "pr-14", sharedIcon: "right-8" },
  updated: { reserve: "pr-11", sharedReserve: "pr-18", sharedIcon: "right-11" },
  none: { reserve: "pr-2", sharedReserve: "pr-8", sharedIcon: "right-1" },
} as const;

function trailingSlotKind(
  state: SessionState | null,
  hasSessionIndicator: boolean,
  showUpdated: boolean,
): keyof typeof TRAILING_SLOT_LAYOUT {
  if (state?.kind === "awaiting") return "awaiting";
  if (hasSessionIndicator) return "marker";
  if (showUpdated) return "updated";
  return "none";
}

// A session row's quick controls (pin, archive, kebab) exist only in the
// desktop layout (`md` up), fading until the row is hovered, a control is
// keyboard-focused or the kebab menu is open. The mobile layout acts on rows
// through swipes and the long-press menu instead.
// `inline-flex` (not `block`) keeps the Button base's flex centering.
const ROW_CONTROL_CLASS =
  "hidden text-muted-foreground transition-opacity focus-visible:ring-inset md:inline-flex md:opacity-0 md:group-hover:opacity-100 md:group-has-[:focus-visible]:opacity-100 md:group-has-[[data-testid=conversation-actions][aria-expanded=true]]:opacity-100";
const DROP_TARGET_HIGHLIGHT = SIDEBAR_ACTIVE_HIGHLIGHT;

const SCROLLBAR_HIDE_DELAY_MS = 700;

// Maps a first-class project id → its name, provided once at the list level so
// each row resolves its ``project_id`` to a folder name without its own
// ``useProjects()`` subscription. Keeps row renders O(1) and avoids spinning up
// a query observer per row (which would also re-run on every project mutation).
const ProjectNamesContext = createContext<Map<string, string>>(new Map());
// Maps a first-class project id → its chosen emoji icon (only projects that
// have one), sharing the same list-level lookup as the names map so a row can
// surface the real project glyph in the pinned flyout without its own query.
const ProjectIconsContext = createContext<Map<string, string>>(new Map());
const HostsByIdContext = createContext<ReadonlyMap<string, Host>>(new Map());
// The filter menu's "Show" toggles: which optional metadata each row renders.
const SidebarShowContext = createContext<readonly SidebarShowField[]>([]);
// The project folder a row is listed in, if any. A row filed there sits under the
// folder's name; another owner's run placed in the automation folder isn't filed there.
const EnclosingProjectFolderContext = createContext<{
  id: string | null;
  name: string;
  factory: boolean;
  shared: boolean;
  rolesBySessionId: ReadonlyMap<string, ProjectIdentity>;
} | null>(null);
// Row-invariant values resolved once at the list owner and shared, so a row
// doesn't run `useIsMobileViewport` (a matchMedia-on-every-render store) or
// `useViewerId` (an identity-resolve effect) per instance.
const IsMobileContext = createContext<boolean>(false);
// Whether rows show mouse actions in a panel beside them (see SidebarImpl).
const NarrowSessionActionsContext = createContext(false);
const ViewerIdContext = createContext<string | null>(null);
// The viewer /v1/me resolved. Leave revokes this id, never one inferred from rows.
const ResolvedViewerIdContext = createContext<string | null>(null);
const ServerInfoContext = createContext<ReturnType<typeof useServerInfo>>("loading");
// The sidebar scroller that session lists window their rows against; null mounts every row.
const WindowedRowsScrollerContext = createContext<RefObject<HTMLElement | null> | null>(null);
const RowActivationContext = createContext<
  (id: string, event: MouseEvent<HTMLAnchorElement>, href: string) => void
>(() => {});
// True while a pin, unpin, or reorder is saving; pin controls are disabled then.
const PinSavingContext = createContext(false);
// Set only around the Pinned section, so its rows become drag-to-reorder targets.
// `draggingId` is the session being dragged; `overId` the row it's over, and
// `below` whether the pointer is in that row's lower half.
const PinOrderContext = createContext<{
  ids: string[];
  draggingId: string | null;
  overId: string | null;
  below: boolean;
} | null>(null);
// Rows report an in-progress inline-rename edit here so ConversationList can
// hold the sort order for the edit's whole duration — the pointer often
// leaves the list while typing, and a reorder then would shuffle rows around
// the open input (and can even blur it mid-edit, committing a half-typed
// title). See the order-freeze block in ConversationList.
const RowEditHoldContext = createContext<(id: string, editing: boolean) => void>(() => {});
const NestMoveContext = createContext<{
  destinations: Conversation[];
  move: (id: string, destination: Conversation | null) => void;
  canJoin: boolean;
  saving: boolean;
} | null>(null);
// Moves a session into another row's slot in the Custom order (row menu Move up/down).
const SessionReorderContext = createContext<(fromId: string, toId: string) => void>(() => {});

// Stable callback identity that always runs the latest `fn` — keeps the row
// handlers from changing on every Sidebar render and defeating the row memo.
function useStableCallback<A extends unknown[], R>(fn: (...args: A) => R): (...args: A) => R {
  const ref = useRef(fn);
  ref.current = fn;
  return useCallback((...args: A) => ref.current(...args), []);
}

function SidebarRowDataProvider({
  projectNamesById,
  projectIconsById,
  hostsById,
  show,
  isMobile,
  viewerId,
  resolvedViewerId,
  serverInfo,
  onActivate,
  onReorder,
  nestMoves,
  rowsScroller,
  children,
}: {
  projectNamesById: Map<string, string>;
  projectIconsById: Map<string, string>;
  hostsById: ReadonlyMap<string, Host>;
  show: readonly SidebarShowField[];
  isMobile: boolean;
  viewerId: string | null;
  resolvedViewerId: string | null;
  serverInfo: ReturnType<typeof useServerInfo>;
  onActivate: ContextType<typeof RowActivationContext>;
  onReorder: (fromId: string, toId: string) => void;
  nestMoves: ContextType<typeof NestMoveContext>;
  rowsScroller: RefObject<HTMLElement | null> | null;
  children: ReactNode;
}) {
  return (
    <ProjectNamesContext.Provider value={projectNamesById}>
      <ProjectIconsContext.Provider value={projectIconsById}>
        <HostsByIdContext.Provider value={hostsById}>
          <SidebarShowContext.Provider value={show}>
            <IsMobileContext.Provider value={isMobile}>
              <ViewerIdContext.Provider value={viewerId}>
                <ServerInfoContext.Provider value={serverInfo}>
                  <RowActivationContext.Provider value={onActivate}>
                    <SessionReorderContext.Provider value={onReorder}>
                      <NestMoveContext.Provider value={nestMoves}>
                        <WindowedRowsScrollerContext.Provider value={rowsScroller}>
                          <ScopedStableNavigation>
                            <SessionActionsProvider>
                              <ResolvedViewerIdContext.Provider value={resolvedViewerId}>
                                {children}
                              </ResolvedViewerIdContext.Provider>
                            </SessionActionsProvider>
                          </ScopedStableNavigation>
                        </WindowedRowsScrollerContext.Provider>
                      </NestMoveContext.Provider>
                    </SessionReorderContext.Provider>
                  </RowActivationContext.Provider>
                </ServerInfoContext.Provider>
              </ViewerIdContext.Provider>
            </IsMobileContext.Provider>
          </SidebarShowContext.Provider>
        </HostsByIdContext.Provider>
      </ProjectIconsContext.Provider>
    </ProjectNamesContext.Provider>
  );
}

/**
 * Which slice of sessions the sidebar shows. ``"mine"``/``"shared"`` split by
 * ownership (see :func:`isOwnedByViewer`); ``"archived"`` is the only slice
 * that includes archived sessions. The vocabulary lives with the persistence
 * helpers, which validate a stored value against it.
 */
type SidebarTab = SessionFilter;

// Shown in place of the list when a filter matches nothing.
const SIDEBAR_FILTER_EMPTY: Record<SidebarTab, string> = {
  all: "No sessions",
  mine: "No sessions",
  shared: "No sessions",
  archived: "No sessions",
};

// Bulk-selection targets either the flat "Sessions" list or the sessions
// nested inside project folders; the active scope decides which rows show
// checkboxes and where the bulk-action bar renders.

interface SidebarProps {
  open: boolean;
  onClose: () => void;
  /**
   * Pin a peeking sidebar fully open (the in-sidebar toggle shown while
   * peeking). Optional (defaults to a no-op) so the sidebar renders standalone
   * in tests.
   */
  onOpen?: () => void;
  /**
   * Live open fraction (0 = closed, 1 = open) while the iOS shell's left-edge
   * swipe is dragging the sidebar; `null` when not dragging. When set, the
   * mobile overlay tracks it directly (transition suppressed) so the drawer
   * follows the finger; on release the parent clears it and toggles `open`,
   * letting the CSS transition animate to the resting state.
   */
  dragProgress?: number | null;
  /**
   * Open the global command palette (⌘K). The sidebar's "Search" button routes
   * here rather than filtering inline: session search (title + chat content)
   * lives in the palette, which the box now doubles as an entry point for.
   * Optional (defaults to a no-op) so the sidebar renders standalone in tests.
   */
  onOpenSearch?: () => void;
  /**
   * Whether the sidebar is peeking.
   */
  peek?: boolean;
}

/**
 * Which top-level nav button (New session / Inbox / Automations) is active for
 * the current route.
 *
 * The inbox/tasks routes have no `:conversationId` param to key off, and the
 * sidebar is basename-agnostic (in embedded mode the routing seam rebases
 * `to="/inbox"` → `${basename}/inbox` behind its back), so `useMatch` /
 * `NavLink` can't be used without knowing the mount path. Instead compare path
 * segments from the end:
 *   - `/tasks` (leaf === "tasks")
 *   - `/tasks/:taskId` (second-to-last segment === "tasks") — the detail route.
 * Conversation ids are `conv_…`-prefixed, so a chat route's leaf can never
 * collide with "inbox" or "tasks".
 */
function useActiveNavItem(): {
  isNewChatPage: boolean;
  isInboxPage: boolean;
  isCanvasPage: boolean;
  isTasksPage: boolean;
  isWorkflowsPage: boolean;
  isSpacePage: boolean;
  isUsagePage: boolean;
  activeExtensionPageId: string | null;
  newSessionProjectName: string | null;
  projectHomeName: string | null;
} {
  const { conversationId: activeConversationId, gridId } = useParams<{
    conversationId: string;
    gridId: string;
  }>();
  const location = useLocation();
  const serverInfo = useServerInfo();
  const rebasePath = useRebasePath();
  const extensions = useExtensions();
  const segments = location.pathname.split("/").filter(Boolean);
  const leaf = segments.at(-1);
  const isExtensionRoute = extensionPathParts(location.pathname) !== null;
  const isInboxPage = !isExtensionRoute && leaf === "inbox";
  const isCanvasPage =
    !isExtensionRoute && isCanvasPathname(location.pathname, rebasePath("/canvas"));
  // True for both /tasks (list) and /tasks/:taskId (detail). Basename-agnostic:
  // match the "tasks" segment by position from the end, not an absolute path.
  const isTasksPage = !isExtensionRoute && (leaf === "tasks" || segments.at(-2) === "tasks");
  // Likewise /workflows (list) and /workflows/:workflowId (a workflow's page).
  const isWorkflowsPage =
    !isExtensionRoute && (leaf === "workflows" || segments.at(-2) === "workflows");
  // /space (list), /space/new and /space/:spaceId.
  const isSpacePage = !isExtensionRoute && (leaf === "space" || segments.at(-2) === "space");
  const isUsagePage = !isExtensionRoute && leaf === "usage";
  // The Main page isn't New session, though it has no conversation id either.
  const isMainSessionPage = location.pathname === rebasePath("/main");
  const activeExtensionPageId =
    resolveExtensionPageFromPath(extensions, location.pathname)?.page.id ?? null;
  const projectKanban = useProjectKanbanEnabled();
  const projectHomeName =
    !isExtensionRoute &&
    (projectKanban || new URLSearchParams(location.search).has(PROJECT_ID_PARAM))
      ? projectNameFromHomePath(location.pathname)
      : null;
  const isNewSessionRoute =
    activeConversationId == null &&
    projectHomeName == null &&
    (gridId == null || !isFeatureEnabled(serverInfo, "grid_sessions_display_ui")) &&
    !isInboxPage &&
    !isCanvasPage &&
    !isTasksPage &&
    !isWorkflowsPage &&
    !isSpacePage &&
    !isUsagePage &&
    !isMainSessionPage &&
    !isExtensionRoute;
  const searchParams = new URLSearchParams(location.search);
  const requestedProject = isNewSessionRoute ? searchParams.get("project") : null;
  const newSessionProjectName = requestedProject || null;
  // Exclude non-composer routes: they also have no `:conversationId`, so they
  // would otherwise light up the "New session" button. A project-prefilled
  // new session belongs to that project row, and a nested-agent composer to
  // its ghost row, instead of the global nav item.
  const isNewChatPage =
    isNewSessionRoute && newSessionProjectName == null && !searchParams.get("sibling");
  return {
    isNewChatPage,
    isInboxPage,
    isCanvasPage,
    isTasksPage,
    isWorkflowsPage,
    isSpacePage,
    isUsagePage,
    activeExtensionPageId,
    newSessionProjectName,
    projectHomeName,
  };
}

/**
 * Sidebar — brand mark, "New chat" button, conversations list.
 *
 * Responsive layout (mobile overlay vs desktop push) — see AppShell for
 * the layout side of the contract. Auto-close behavior is also
 * viewport-conditional:
 *
 *   - **Mobile**: navigation actions (New chat, conversation rows)
 *     close the sidebar. The sidebar covers the chat as a full-screen
 *     overlay, so dismissing on action is what reveals the new
 *     destination.
 *   - **Desktop**: navigation actions do NOT close. Only the X button
 *     in the brand row dismisses. Pushing chat content aside to read
 *     scrollback is fine; users typically want the conversations list
 *     to stay visible while they switch around.
 */
/**
 * Compute the set of IDs to add for a shift-click range selection.
 * Returns null when the range can't be computed (missing anchor or id).
 */
export function computeShiftSelectRange(
  visibleIds: readonly string[],
  anchorId: string,
  targetId: string,
): string[] | null {
  const anchorIdx = visibleIds.indexOf(anchorId);
  const targetIdx = visibleIds.indexOf(targetId);
  if (anchorIdx === -1 || targetIdx === -1) return null;
  const [start, end] = anchorIdx < targetIdx ? [anchorIdx, targetIdx] : [targetIdx, anchorIdx];
  return visibleIds.slice(start, end + 1);
}

/** Stable empty array for the pinned-conversations fallback (referential
    equality keeps dependent memos from re-firing while the query loads). */
const EMPTY_CONVERSATIONS: Conversation[] = [];
// Stable while hosts and projects load: a fresh [] would re-render every row.
const EMPTY_HOSTS: Host[] = [];
const EMPTY_PROJECTS: ProjectSummary[] = [];

/**
 * One-time migration of localStorage pins to server-side labels.
 *
 * Pins used to live only in `localStorage` under
 * `PINNED_CONVERSATION_IDS_STORAGE_KEY`. Now they're an `omnigent.pinned`
 * session label so they follow the user across devices. On the first mount
 * after this ships, push any still-local pins the server doesn't already know
 * about (as the label) so no one loses their existing pins.
 *
 * Runs only when `filterHonored` is true — i.e. the server actually applied
 * `?pinned=true`, so it can store server-side pins. A pre-upgrade server that
 * predates this feature ignores the param and returns an unfiltered page;
 * migrating against it would PATCH pins under a key that server can't
 * per-user-scope AND clear the legacy key, so after the eventual server upgrade
 * every pin would read as unpinned. Gating on `filterHonored` keeps the
 * migration inert (localStorage untouched, pins still render via the union in
 * the caller) until the server can honor it — so a UI-before-server upgrade is
 * safe.
 *
 * A legacy id is only dropped from localStorage once its server write is
 * confirmed; anything unwritten (failed, offline, or not-yet-run because the
 * server can't store pins) stays so the next load retries. Runs the writes
 * directly rather than through the mutation hook: this fires once before any
 * user interaction, and it patches the pinned-list cache itself with the
 * confirmed rows — the same cache-patch (not invalidate) strategy
 * `useTogglePinnedConversation` uses, since the `?pinned=true` index lags these
 * writes.
 *
 * @param serverPinnedIds - Ids the server already reports as pinned.
 * @param pinnedLoaded - Whether the server pinned query has settled.
 * @param filterHonored - Whether the server applied the `?pinned=true` filter.
 */
export function useMigrateLocalPinsToServer(
  serverPinnedIds: Set<string>,
  pinnedLoaded: boolean,
  filterHonored: boolean,
  ownedIds?: ReadonlySet<string>,
): void {
  const queryClient = useQueryClient();
  const attempted = useRef(new Set<string>());
  useEffect(() => {
    // Don't migrate until the query settled AND the server proved it honors the
    // pinned filter — an old server ignores it, and migrating there wipes local
    // pins. A later load can retry after the server upgrade.
    if (!pinnedLoaded || !filterHonored) return;
    const legacyIds = readPinnedConversationIds();
    const remaining = legacyIds.filter((id) => !serverPinnedIds.has(id));
    const toMigrate = remaining.filter(
      (id) => !attempted.current.has(id) && (!ownedIds || ownedIds.has(id)),
    );
    // Ids the server already owns can be dropped from the legacy key right away;
    // ids still to migrate stay until their write succeeds (below), so a failed
    // or offline write retries next load instead of losing the pin.
    if (remaining.length === 0) clearLegacyPinnedConversationIds();
    else writeLegacyPinnedConversationIds(remaining);
    if (toMigrate.length === 0) return;
    toMigrate.forEach((id) => attempted.current.add(id));
    void (async () => {
      // Legacy localStorage kept pins most-recently-pinned-first, so preserve
      // that order by synthesizing descending pin timestamps: the oldest pin
      // (last in the list) gets the smallest value and stays at the top of the
      // Pinned section, matching the pre-migration ordering.
      const now = Date.now();
      const results = await Promise.all(
        toMigrate.map((id, i) =>
          setConversationPinned(id, true, now - i)
            .then((conv) => ({ id, conv }))
            .catch(() => ({ id, conv: null as Conversation | null })),
        ),
      );
      // Keep only the ids whose write failed in the legacy key, so the next
      // load retries them; drop the succeeded ones (now server-owned).
      const succeeded = new Set(results.filter((r) => r.conv !== null).map((r) => r.id));
      writeLegacyPinnedConversationIds(
        readPinnedConversationIds().filter((id) => !succeeded.has(id)),
      );
      // Patch the pinned-list cache with the confirmed rows rather than
      // invalidating — the `?pinned=true` index lags these writes, so a refetch
      // here would momentarily drop the just-migrated pins.
      const rows = results.map((r) => r.conv).filter((c): c is Conversation => c != null);
      if (rows.length > 0) {
        queryClient.setQueryData<PinnedConversationsResult>(PINNED_CONVERSATIONS_KEY, (old) => {
          const ids = new Set(rows.map((c) => c.id));
          const prev = old ?? { conversations: [], filterHonored: true };
          return {
            ...prev,
            conversations: [...prev.conversations.filter((c) => !ids.has(c.id)), ...rows],
          };
        });
      }
    })();
    // Retry newly loaded owned IDs; failed writes wait until the next mount.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pinnedLoaded, filterHonored, ownedIds]);
}

/** The Inbox row's count badge. */
function InboxBadge({
  count,
  incomplete,
  capped,
  onActiveRow,
}: {
  count: number;
  incomplete: boolean;
  capped: boolean;
  /** On the active row, whose --sidebar-active wash would double-composite under the badge. */
  onActiveRow: boolean;
}) {
  return (
    <span
      title={incomplete ? "Open Inbox to check older automations." : undefined}
      aria-label={inboxBadgeLabel(count, incomplete, capped)}
      className={cn(
        "ml-auto inline-flex h-4 min-w-4 items-center justify-center rounded-full px-1 text-[0.75em] font-medium text-[var(--sidebar-active-foreground)] tabular-nums",
        onActiveRow ? "bg-transparent" : "bg-[var(--sidebar-active)]",
      )}
    >
      {count > 0 ? count : ""}
      {incomplete || capped ? "+" : ""}
    </span>
  );
}

function inboxBadgeLabel(count: number, incomplete: boolean, capped: boolean): string {
  const items = count === 1 ? "1 inbox item waiting" : `${count} inbox items waiting`;
  // The server stops counting suggestions at its limit, so the total is a floor.
  const label = capped ? `At least ${items}` : items;
  return incomplete ? `${label}; more automations not yet checked` : label;
}

const BROWSER_DETACH_WAIT_MS = 2000;
const replayedSidebarClicks = new WeakSet<Event>();

function SidebarImpl({
  open,
  onClose,
  onOpen,
  dragProgress = null,
  onOpenSearch,
  peek,
}: SidebarProps) {
  const sidebarData = useSidebarData();
  const branding = useBranding();
  const mainSessionLink = useMainSessionLink();
  const serverInfo = useServerInfo();
  // Canvas and Usage: the same gates and destinations for the nav links and ⌘K.
  const navDestinations = useSidebarNavDestinations();
  useSidebarNavCommands(navDestinations);
  const usagePageEnabled = navDestinations.usage.enabled;
  const workflowsPageEnabled = isFeatureEnabled(serverInfo, "workflows");
  const canvasEnabled = navDestinations.canvas.enabled;
  const [selectionMode, setSelectionMode] = useState(false);
  // Which rows the current selection targets: the flat "Sessions" list, or the
  // sessions nested inside project folders. Set when selection mode is entered
  // (from the Sessions header or the Projects header kebab, respectively).
  const [selectionScope, setSelectionScope] = useState<SelectionScope>("sessions");
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set());
  // Sharing follows backend configuration: a localhost frontend may proxy it.
  // Read before validating a saved Others-only preference.
  const multiUser = sidebarData.sharedAvailable;
  const [savedOwner, setSavedOwner] = useState(() => readSidebarOwnerFilter(multiUser));
  const [savedArchived, setSavedArchived] = useState(readSidebarArchived);

  // The composer can temporarily hide both filters without changing either preference.
  const [temporaryMine, setTemporaryMine] = useState(false);
  const ownerFilter = temporaryMine ? "mine" : resolveSidebarOwnerFilter(savedOwner, serverInfo);
  const showArchived = savedArchived && !temporaryMine;
  const activeTab: SidebarTab = showArchived ? "archived" : ownerFilter;

  const lastSelectedIdRef = useRef<string | null>(null);
  const getVisibleIdsRef = useRef<() => string[]>(() => []);

  const toggleSelected = useCallback((id: string, shiftKey?: boolean) => {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (shiftKey && lastSelectedIdRef.current != null) {
        const range = computeShiftSelectRange(
          getVisibleIdsRef.current(),
          lastSelectedIdRef.current,
          id,
        );
        if (range) {
          for (const rid of range) next.add(rid);
          return next;
        }
      }
      if (next.has(id)) next.delete(id);
      else next.add(id);
      lastSelectedIdRef.current = id;
      return next;
    });
  }, []);

  const deselectAll = useCallback(() => {
    setSelectedIds(new Set());
  }, []);

  const exitSelectionMode = useCallback(() => {
    setSelectionMode(false);
    setSelectionScope("sessions");
    setSelectedIds(new Set());
    lastSelectedIdRef.current = null;
  }, []);

  useSessionSelectionPaletteCommands({
    selecting: selectionMode,
    selected: selectedIds.size,
    selectAll: () => setSelectedIds(new Set(getVisibleIdsRef.current())),
    deselectAll,
  });

  // Enter selection mode targeting a given scope; clear any prior selection so
  // rows from the previous scope don't linger.
  const enterSelectionMode = useCallback((scope: SelectionScope) => {
    setSelectionScope(scope);
    setSelectedIds(new Set());
    lastSelectedIdRef.current = null;
    setSelectionMode(true);
  }, []);

  // New session and loss of sharing can reveal Mine without changing the saved owner.
  const showMine = useCallback(() => {
    if (selectionMode) exitSelectionMode();
    setTemporaryMine(true);
  }, [selectionMode, exitSelectionMode]);

  const changeOwnerFilter = useCallback(
    (owner: SidebarOwnerFilter) => {
      if (selectionMode) exitSelectionMode();
      setTemporaryMine(false);
      setSavedOwner(owner);
      writeSidebarOwnerFilter(owner);
    },
    [selectionMode, exitSelectionMode],
  );
  const changeArchived = useCallback(
    (show: boolean) => {
      if (selectionMode) exitSelectionMode();
      setTemporaryMine(false);
      setSavedArchived(show);
      writeSidebarArchived(show);
    },
    [selectionMode, exitSelectionMode],
  );

  const availableTab = activeTab === "shared" && !sidebarData.sharedAvailable ? "mine" : activeTab;
  useLayoutEffect(() => {
    if (availableTab !== activeTab) showMine();
  }, [activeTab, availableTab, showMine]);

  useSidebarView(availableTab);
  const archivedQuery = useArchivedSessions(availableTab === "archived", sidebarData.sortBy);
  const displayQuery: SidebarListQuery =
    availableTab === "archived"
      ? archivedQuery
      : availableTab === "mine"
        ? sidebarData.sessionList.mine
        : availableTab === "shared"
          ? sidebarData.shared
          : sidebarData.sessionList.all;
  const inboxCount = sidebarData.inboxCount;
  const inboxCountIncomplete = sidebarData.inboxCountIncomplete;
  const inboxCountCapped = sidebarData.inboxCountCapped;

  // The scrollable list container — used as the IntersectionObserver root for
  // infinite scroll (auto-loading the next page as the sentinel nears view).
  const scrollContainerRef = useRef<HTMLElement>(null);
  const [hasScrolled, setHasScrolled] = useState(false);
  // Show the scrollbar only while actively scrolling; hide it after a pause.
  const [isScrolling, setIsScrolling] = useState(false);
  const scrollIdleTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const markScrolling = useCallback(() => {
    setIsScrolling(true);
    clearTimeout(scrollIdleTimer.current ?? undefined);
    scrollIdleTimer.current = setTimeout(() => setIsScrolling(false), SCROLLBAR_HIDE_DELAY_MS);
  }, []);
  useEffect(() => () => clearTimeout(scrollIdleTimer.current ?? undefined), []);
  const setScrollContainer = useCallback((node: HTMLElement | null) => {
    scrollContainerRef.current = node;
    setHasScrolled((node?.scrollTop ?? 0) > 0);
  }, []);

  const rebasePath = useRebasePath();
  const pendingNavigation = useRef<{ element: HTMLElement; restore: () => void } | null>(null);
  useEffect(
    () => () => {
      const request = pendingNavigation.current;
      pendingNavigation.current = null;
      request?.element.removeAttribute("data-browser-pending");
      request?.restore();
    },
    [],
  );
  const deferBrowserNavigation = useStableCallback(async (event: MouseEvent<HTMLElement>) => {
    if (
      replayedSidebarClicks.has(event.nativeEvent) ||
      !isPlainPrimaryClick(event) ||
      !(event.target instanceof Element)
    )
      return;
    const clicked = event.target;
    if (clicked.closest("[data-section-toggle]")) return;
    const element = clicked.closest<HTMLElement>("a[href], [data-sidebar-href]");
    const anchorHref = element?.getAttribute("href");
    const href = anchorHref ?? element?.dataset.sidebarHref;
    if (
      !element ||
      !href ||
      href.startsWith("#") ||
      element.matches('a[download], a[target]:not([target="_self"])')
    )
      return;
    const url = new URL(anchorHref ? href : withBasePath(rebasePath(href)), window.location.href);
    if (url.origin !== window.location.origin) return;
    const previous = pendingNavigation.current;
    previous?.element.removeAttribute("data-browser-pending");
    pendingNavigation.current = null;
    if (url.pathname === window.location.pathname) {
      previous?.restore();
      return;
    }
    const bridge = window as unknown as {
      omnigentDesktop?: { browserSetActive?: (id: string | null) => Promise<unknown> };
    };
    const canSetActive = bridge.omnigentDesktop?.browserSetActive !== undefined;
    const viewId = document
      .querySelector("[data-native-browser-view]")
      ?.getAttribute("data-native-browser-view");
    if (!canSetActive || !viewId) return;
    const replay = new window.MouseEvent("click", event.nativeEvent);
    event.preventDefault();
    event.stopPropagation();
    const source = window.location.pathname;
    const sourceSessionId = sessionIdAtPath(source, rebasePath);
    const request = {
      element,
      restore: () => {
        void Promise.resolve()
          .then(() => {
            const pathname = window.location.pathname;
            const sameOwner =
              pathname === source ||
              (sourceSessionId !== null &&
                sessionIdAtPath(pathname, rebasePath) === sourceSessionId);
            if (
              sameOwner &&
              !pendingNavigation.current &&
              document
                .querySelector("[data-native-browser-view]")
                ?.getAttribute("data-native-browser-view") === viewId
            )
              return attachBrowserView(viewId);
            return undefined;
          })
          .catch((error) => console.warn("[Sidebar] native browser restore failed:", error));
      },
    };
    pendingNavigation.current = request;
    element.dataset.browserPending = "";
    await new Promise<void>((resolve) => {
      const timer = window.setTimeout(resolve, BROWSER_DETACH_WAIT_MS);
      const finish = () => {
        window.clearTimeout(timer);
        resolve();
      };
      void Promise.resolve()
        .then(() => detachBrowserViews())
        .then(finish, (error) => {
          console.warn("[Sidebar] native browser detach failed:", error);
          finish();
        });
    });
    if (pendingNavigation.current !== request) return;
    pendingNavigation.current = null;
    element.removeAttribute("data-browser-pending");
    if (window.location.pathname === source && clicked.isConnected) {
      replayedSidebarClicks.add(replay);
      clicked.dispatchEvent(replay);
    }
    request.restore();
  });

  // Row-Link click handler. The Link navigates natively (so modifier/middle
  // clicks open tabs); we only close the drawer on a plain primary click on
  // mobile. Stable identity (useStableCallback) so it doesn't defeat the row memo.
  const onNavClick = useStableCallback((e: MouseEvent<HTMLAnchorElement>) => {
    if (!isPlainPrimaryClick(e)) return;
    if (isMobileViewport() && !isSideBySideSidebarViewport()) onClose();
  });
  // onOpen is optional (the sidebar renders standalone in tests), so fall back to
  // a no-op rather than widening the child's contract. Stable so the memoized
  // header actions skip the sidebar's re-renders.
  const toggleSidebar = useStableCallback(() => (peek ? onOpen?.() : onClose()));
  // A search result that opens its row closes the phone's menu, as a section link does.
  const onSearchNavigate = useStableCallback(() => {
    if (isMobileViewport() && !isSideBySideSidebarViewport()) onClose();
  });

  // Which top-level nav button to highlight for the current route.
  const {
    isNewChatPage: isNewChatRoute,
    isInboxPage,
    isCanvasPage,
    isTasksPage,
    isWorkflowsPage,
    isSpacePage,
    isUsagePage,
    activeExtensionPageId,
    newSessionProjectName,
    projectHomeName,
  } = useActiveNavItem();
  // A space filling the screen beside New session is what the sidebar marks, not New session.
  const fullScreenSpaceId = useFullScreenSpaceId();
  const isNewChatPage = isNewChatRoute && fullScreenSpaceId === null;
  const navigate = useNavigate();
  const projectKanban = useProjectKanbanEnabled();
  const location = useLocation();
  const navigationType = useNavigationType();
  const previousPath = useRef(location.pathname);
  const composerCreation = useRef<{ attempt: number; sessionId?: string } | null>(null);

  // Match the result to a send begun on this composer, even if an older create finishes here.
  useLayoutEffect(() => {
    if (!temporaryMine) return;
    const stopAttempts = onSessionCreationAttempt((attempt, outcome) => {
      if (outcome === "begun" && previousPath.current === rebasePath("/")) {
        composerCreation.current = { attempt };
      } else if (composerCreation.current?.attempt === attempt) {
        composerCreation.current = null;
      }
    });
    const stopCreated = onSessionCreatedHere((sessionId, _message, _seq, attempt) => {
      const creation = composerCreation.current;
      if (creation?.attempt === attempt) creation.sessionId = sessionId;
    });
    return () => {
      stopAttempts();
      stopCreated();
      composerCreation.current = null;
    };
  }, [temporaryMine, rebasePath]);

  useLayoutEffect(() => {
    const from = previousPath.current;
    previousPath.current = location.pathname;
    if (!temporaryMine || from === location.pathname) return;

    if (navigationType !== "POP") {
      const composer = rebasePath("/");
      if (location.pathname === composer) {
        composerCreation.current = null;
        return;
      }
      const creation = composerCreation.current;
      const destination = sessionIdAtPath(location.pathname, rebasePath);
      if (creation && destination) {
        // The composer activates its temporary ID before the server assigns a real one.
        if (
          from === composer &&
          isTempConvId(destination) &&
          useChatStore.getState().conversationId === destination
        ) {
          return;
        }
        const promotesDraft =
          navigationType === "REPLACE" && isTempConvId(sessionIdAtPath(from, rebasePath));
        if ((from === composer || promotesDraft) && creation.sessionId === destination) return;
      }
    }
    setTemporaryMine(false);
  }, [location.pathname, navigationType, rebasePath, temporaryMine]);
  const openProjectHome = useStableCallback((projectName: string, projectId?: string) => {
    const currentId = new URLSearchParams(location.search).get(PROJECT_ID_PARAM);
    if (projectName !== projectHomeName || currentId !== (projectId ?? null))
      navigate(projectHomePath(projectName, projectId));
    if (isMobileViewport() && !isSideBySideSidebarViewport()) onClose();
  });
  const openCreatedLead = useStableCallback(
    (name: string, { id, leadSessionId }: CreatedProject) => {
      const path = projectLeadLandingPath(name, id, leadSessionId, projectKanban);
      if (!path) return;
      navigate(path);
      if (isMobileViewport() && !isSideBySideSidebarViewport()) onClose();
    },
  );
  const automationsEnabled = useAutomationsEnabled();
  const spacesEnabled = useSpacesEnabled();
  const extensionNavEntries = useExtensionPrimaryNavEntries();
  const hiddenNavItems = useHiddenSidebarNavItems();
  const isNavItemShown = (id: string) => !hiddenNavItems.has(id);
  // New session always creates a session the viewer owns, which lands under "My sessions",
  // so snap the tab back there on click.
  const onNewSessionClick = useStableCallback((event: MouseEvent<HTMLAnchorElement>) => {
    if (activeTab === "shared" || activeTab === "archived") showMine();
    else exitSelectionMode();
    onNavClick(event);
  });
  // Null with nothing waiting, so a hidden Inbox puts a dot on More only when it has news.
  const inboxBadge = (onActiveRow: boolean) =>
    inboxCount > 0 || inboxCountIncomplete ? (
      <InboxBadge
        count={inboxCount}
        incomplete={inboxCountIncomplete}
        capped={inboxCountCapped}
        onActiveRow={onActiveRow}
      />
    ) : null;
  // The promoted rows available to this viewer, in sidebar order, for Edit sidebar and More.
  const promotedNavItems: PromotedNavItem[] = [
    {
      id: "new-session",
      label: "New session",
      icon: MessageCirclePlusIcon,
      to: "/",
      onClick: onNewSessionClick,
    },
    ...(automationsEnabled
      ? [{ id: "automations", label: "Automations", icon: ClockIcon, to: "/tasks" }]
      : []),
    ...(workflowsPageEnabled
      ? [{ id: "workflows", label: "Workflows", icon: WorkflowIcon, to: "/workflows" }]
      : []),
    {
      id: "inbox",
      label: "Inbox",
      icon: InboxIcon,
      to: "/inbox",
      badge: inboxBadge(false),
    },
    ...(spacesEnabled
      ? [{ id: "spaces", label: "Spaces", icon: SPACES_ICON, to: SPACES_PATH }]
      : []),
    ...(canvasEnabled
      ? [
          {
            id: "canvas",
            label: "Canvas",
            icon: LayoutDashboardIcon,
            to: navDestinations.canvas.to,
          },
        ]
      : []),
    ...extensionNavEntries.map(({ id, label, icon, to }) => ({ id, label, icon, to })),
    ...(usagePageEnabled
      ? [{ id: "usage", label: "Usage", icon: WalletIcon, to: navDestinations.usage.to }]
      : []),
  ].map((item) => ({ onClick: onNavClick, ...item }));

  // On /settings the card keeps its chrome but swaps the conversation list
  // for the settings section nav (see settingsNav.tsx) — entering settings
  // shouldn't replace the whole sidebar.
  const { inSettings } = useSettingsRoute();
  // Fetched only in Settings, whose nav drops Harnesses when none is offered.
  const curatedOutHarnesses = useCuratedOutHarnesses(inSettings);
  // Remember the pre-settings location so the Back row returns to the
  // conversation the user was viewing, not the home page. Tracked here since
  // the sidebar stays mounted across the transition into settings.
  useTrackSettingsReturn();

  // Pins are stored on the server as an `omnigent.pinned` session label, so
  // they follow the user across devices. `usePinnedConversations` is the
  // authoritative pinned set (independent of the paginated window); the toggle
  // mutation flips the label and refreshes that query.
  const { data: pinnedData, isSuccess: pinnedLoaded } = sidebarData.pinned;
  // Stable empty fallback so downstream memos don't re-fire on every render
  // while the query is still loading (`pinnedData` undefined).
  const pinnedFamilyRows = pinnedData?.conversations ?? EMPTY_CONVERSATIONS;
  const pinnedConversations = useMemo(
    () => pinnedFamilyRows.filter(isPinOrderUnit),
    [pinnedFamilyRows],
  );
  // A partial pinned result (one scope failed — see `fetchPinnedConversations`)
  // must not trigger the one-time localStorage migration or pin reorder: both
  // act on the full pin set, which is still missing a scope. The query keeps
  // refetching while partial, so these re-enable once it completes.
  const pinnedFilterHonored = (pinnedData?.filterHonored ?? false) && !pinnedData?.partial;
  // Membership is the union of the server's pinned rows and any pins still in
  // the legacy localStorage key — so a not-yet-migrated pin (server too old, or
  // a migration write that hasn't landed) keeps showing in the Pinned section
  // instead of vanishing. The union collapses to just the server set once the
  // migration clears the legacy key. Ordering/rows still come from
  // `pinnedConversations` where available; a legacy-only id renders from the
  // loaded list rows the grouping already has.
  //
  // Caveat: a legacy-only id whose session is OUTSIDE the currently-loaded
  // paginated window has no backing row, so the id is in the pinned set but may
  // not render a row until it's loaded. This is window-scoped and transient —
  // against a new server the migration promotes the id to a real server pinned
  // row (which carries its own row) on the same or next load.
  const ownedPinIds = useMemo(
    () =>
      sidebarData.pinsIncludeShared
        ? undefined
        : new Set(
            filterSessionScope(sidebarData.loadedRows, "mine", getCurrentUserId()).map(
              (row) => row.id,
            ),
          ),
    [sidebarData.pinsIncludeShared, sidebarData.loadedRows],
  );
  const pinnedConversationIds = useMemo(() => {
    const ids = pinnedConversations.map((c) => c.id);
    const seen = new Set(ids);
    for (const id of readPinnedConversationIds())
      if (!seen.has(id) && (!ownedPinIds || ownedPinIds.has(id))) ids.push(id);
    return ids;
    // `pinnedLoaded` isn't read but is a dep on purpose: it re-reads the legacy
    // key after the migration (gated on the query settling) mutates it.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pinnedConversations, pinnedLoaded, ownedPinIds]);
  const queryClient = useQueryClient();
  const togglePinnedMutation = useTogglePinnedConversation();
  const pinnedIdSet = useMemo(() => new Set(pinnedConversationIds), [pinnedConversationIds]);
  // The migration compares the legacy key against what the SERVER already owns
  // (not the union — a legacy-only id must still count as "to migrate").
  const serverPinnedIdSet = useMemo(
    () => new Set(pinnedConversations.map((c) => c.id)),
    [pinnedConversations],
  );
  // Stable identity (useStableCallback) so its changing deps don't defeat the row memo.
  const togglePinnedConversation = useStableCallback((conversationId: string) => {
    if (!pinnedIdSet.has(conversationId)) {
      togglePinnedMutation.mutate({ id: conversationId, pinned: true });
      return;
    }
    unpinWithUndo(
      queryClient,
      togglePinnedMutation.mutateAsync,
      conversationId,
      pinnedConversations.find((c) => c.id === conversationId),
    );
  });

  // One-time migration: pins used to live only in localStorage. Push any
  // still-local pins up to the server (as the `omnigent.pinned` label) the
  // first time this build runs, so no one loses their existing pins, then
  // clear the legacy key so this runs at most once.
  useMigrateLocalPinsToServer(serverPinnedIdSet, pinnedLoaded, pinnedFilterHonored, ownedPinIds);

  // A wide phone (unfolded foldable, landscape) docks the open sidebar beside
  // the chat instead of over it.
  const sideBySide = useIsSideBySideSidebarViewport();
  // Drag-to-resize, mirroring the right rail. The width is exposed as a CSS
  // variable for the desktop and docked mobile widths; the phone overlay drawer
  // (``fixed inset-0``) ignores it. Docked, dragging past the floor closes it.
  const {
    width: sidebarWidth,
    resizing,
    handleProps: resizeHandleProps,
  } = useResizableSidebar({ onCollapse: sideBySide ? onClose : undefined });

  // On the mobile layout, a leftward swipe on the open drawer slides it shut and
  // a rightward swipe across the chat slides the closed one open, both under
  // the finger, reusing the iOS edge swipe's progress rendering below.
  const drawerRef = useRef<HTMLElement>(null);
  const scrimRef = useRef<HTMLButtonElement>(null);
  const mobileLayout = useIsMobileViewport();
  const touchClient = useTouchClient();
  // Under 400px a mouse row's actions move to a panel; keyboard stays inline.
  const narrowSessionActions =
    sidebarWidth < NARROW_ACTIONS_WIDTH_PX && !touchClient && !mobileLayout && !selectionMode;
  const gestureProgressRef = useRef<number | null>(null);
  const gestureFrameRef = useRef<number | null>(null);
  const gestureDraggingRef = useRef(false);
  const [gestureDragging, setGestureDragging] = useState(false);
  const applyGestureProgress = useCallback(
    (progress: number) => {
      const drawer = drawerRef.current;
      if (drawer) {
        drawer.style.transition = "none";
        if (sideBySide) {
          const offset = (progress - 1) * sidebarWidth;
          drawer.style.opacity = String(progress);
          drawer.style.transform = `translateX(${offset}px)`;
          drawer.style.marginRight = `${offset}px`;
        } else {
          drawer.style.transform = `translateX(${(progress - 1) * 100}%)`;
          if (scrimRef.current) {
            scrimRef.current.style.opacity = String(progress);
            scrimRef.current.style.transition = "none";
          }
        }
      }

      if (!gestureDraggingRef.current) {
        gestureDraggingRef.current = true;
        setGestureDragging(true);
      }
    },
    [sideBySide, sidebarWidth],
  );
  const restoreGestureStyles = useCallback(
    (restingOpen: boolean) => {
      const drawer = drawerRef.current;
      if (drawer) {
        drawer.style.transition = "";
        drawer.style.opacity = "";
        if (sideBySide) {
          const offset = restingOpen ? 0 : -sidebarWidth;
          drawer.style.transform = `translateX(${offset}px)`;
          drawer.style.marginRight = `${offset}px`;
        } else {
          drawer.style.transform = "";
          drawer.style.marginRight = "";
        }
      }
      if (scrimRef.current) {
        scrimRef.current.style.opacity = "";
        scrimRef.current.style.transition = "";
      }
    },
    [sideBySide, sidebarWidth],
  );
  const updateGestureProgress = useCallback(
    (progress: number | null) => {
      if (progress == null) {
        if (gestureFrameRef.current != null) {
          cancelAnimationFrame(gestureFrameRef.current);
          gestureFrameRef.current = null;
        }
        restoreGestureStyles(open);
        gestureProgressRef.current = null;
        if (gestureDraggingRef.current) {
          gestureDraggingRef.current = false;
          setGestureDragging(false);
        }
        return;
      }

      gestureProgressRef.current = progress;
      if (gestureFrameRef.current != null) return;
      gestureFrameRef.current = requestAnimationFrame(() => {
        gestureFrameRef.current = null;
        const latestProgress = gestureProgressRef.current;
        if (latestProgress != null) applyGestureProgress(latestProgress);
      });
    },
    [applyGestureProgress, open, restoreGestureStyles],
  );
  useEffect(
    () => () => {
      if (gestureFrameRef.current != null) cancelAnimationFrame(gestureFrameRef.current);
    },
    [],
  );
  const closeSwipeEnabled = open && mobileLayout && dragProgress == null;
  const openSwipeEnabled = !open && !peek && mobileLayout && dragProgress == null;
  // A touch held past this before moving is a long-press, not an open swipe.
  useSidebarSwipeToOpen({
    enabled: openSwipeEnabled,
    drawerRef,
    surfaceSelector: ".app-shell",
    holdMs: 250,
    onDragProgress: updateGestureProgress,
    onSettle: (shouldOpen) => {
      restoreGestureStyles(shouldOpen);
      if (shouldOpen) onOpen?.();
    },
  });
  useSidebarSwipeToClose({
    enabled: closeSwipeEnabled,
    drawerRef,
    scrimRef,
    surfaceSelector: ".app-shell",
    adjacentEdgeHitPx: sideBySide ? 24 : 0,
    holdMs: ROW_GESTURE_HOLD_MS,
    onDragProgress: updateGestureProgress,
    onSettle: (close) => {
      restoreGestureStyles(!close);
      if (close) onClose();
    },
  });
  const liveDragProgress = dragProgress ?? (gestureDragging ? gestureProgressRef.current : null);

  // While a swipe is dragging, the sidebar is on-screen and interactive even
  // though `open` hasn't flipped yet — treat a live drag as visually open so it
  // isn't `inert`/`aria-hidden` mid-gesture. Overlay drawers track progress with
  // a transform; side-by-side drawers track it with their in-flow width.
  const dragging = liveDragProgress != null;
  const overlayDragging = dragging && !sideBySide;
  const effectiveOpen = open || dragging || peek;
  const sidebarInertRef = useInertRef<HTMLElement>(!effectiveOpen, drawerRef);
  const nativeSidebarSurface = isIOSShell() || isAndroidShell();

  // The mobile drawer is a `fixed inset-0` overlay, so the iOS shell-lock
  // (useIOSViewportLock) — which only resizes flow content inside .app-shell —
  // doesn't lift it above the soft keyboard. Pad the drawer's bottom by the
  // keyboard inset so every session row can still scroll into view while an
  // inline rename holds the keyboard up. No-op off iOS / keyboard closed.
  const keyboardInset = useIOSNativeKeyboardInset(effectiveOpen);
  // Opening the overlay drawer by swipe leaves the chat composer focused (a tap
  // on the header toggle moves focus itself), and on iOS its soft keyboard then
  // stays up over the drawer. Drop focus held outside the drawer so it goes down.
  // Only on opening: narrowing the window with the sidebar open keeps focus.
  const overlayOpen = open && mobileLayout && !sideBySide;
  const wasOpenRef = useRef(open);
  useLayoutEffect(() => {
    const opened = open && !wasOpenRef.current;
    wasOpenRef.current = open;
    if (!opened || !overlayOpen) return;
    const active = document.activeElement;
    if (
      active instanceof HTMLElement &&
      isTextEntry(active) &&
      !drawerRef.current?.contains(active)
    ) {
      active.blur();
    }
  }, [open, overlayOpen]);
  // The iOS shell disables WebKit's focus reveal: while that padding shrinks the list,
  // center a focused row (an inline rename) when the keyboard opens and on later focus.
  // Centered rather than nearest so the floating Settings action can't cover it.
  useLayoutEffect(() => {
    if (keyboardInset <= 0) return;
    const reveal = (target: EventTarget | null) => {
      if (target instanceof HTMLElement && scrollContainerRef.current?.contains(target)) {
        target.scrollIntoView({ block: "center" });
      }
    };
    reveal(document.activeElement);
    const onFocusIn = (event: FocusEvent) => reveal(event.target);
    document.addEventListener("focusin", onFocusIn);
    return () => document.removeEventListener("focusin", onFocusIn);
  }, [keyboardInset]);

  // While the peek card's entry animation is still fading it in, the card is
  // (nearly) invisible yet already covers the toggle whose hover armed it —
  // taking pointer events then would swallow a click aimed at that toggle,
  // landing it on whatever sidebar content sits under the pointer instead.
  // Stay click-through until the composed entry animation completes.
  // Children's animations bubble too, so only the card's own end unlocks it.
  const [peekInteractive, setPeekInteractive] = useState(false);
  useEffect(() => {
    if (!peek) {
      setPeekInteractive(false);
      return;
    }
    // Do not leave the card click-through if animationend is suppressed or missed.
    const fallback = setTimeout(() => setPeekInteractive(true), 200);
    return () => clearTimeout(fallback);
  }, [peek]);
  const prefersReducedMotion =
    typeof window !== "undefined" &&
    window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
  // A dismissed peek card drops back into the flow at width 0; animating that
  // width would push the chat aside, so the motion returns a frame later.
  const [lastPeek, setLastPeek] = useState(Boolean(peek));
  const [peekDismissed, setPeekDismissed] = useState(false);
  if (Boolean(peek) !== lastPeek) {
    setLastPeek(Boolean(peek));
    setPeekDismissed(!peek);
  }
  useEffect(() => {
    if (!peekDismissed) return;
    const frame = requestAnimationFrame(() => setPeekDismissed(false));
    return () => cancelAnimationFrame(frame);
  }, [peekDismissed]);
  const sidebarMotion = !peek && !peekDismissed && !resizing;

  // While peeking, leaving the card closes it after a short grace period;
  // re-entering before that fires cancels the close so a wobble doesn't
  // dismiss it.
  const peekCloseTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const cancelPeekClose = useCallback(() => {
    if (peekCloseTimer.current) {
      clearTimeout(peekCloseTimer.current);
      peekCloseTimer.current = null;
    }
  }, []);
  useEffect(() => cancelPeekClose, [cancelPeekClose]);

  return (
    <>
      {/* Mobile: the drawer stops short of the right edge, leaving a strip of
      the chat visible; this scrim covers that strip so tapping it dismisses the
      drawer — the gesture that replaced the collapse icon. Full-bleed and
      behind the drawer (z-45 vs z-50), so only the strip is actually reachable.
      Tracks the finger during an edge-swipe drag.

      A labeled <button>, not a bare div: with the collapse toggle gone on
      mobile this is the drawer's only non-navigational way out, so it has to be
      reachable by keyboard and announced by a screen reader, not just findable
      by sighted users with a pointer. Parked, it leaves the tab order and the
      a11y tree via tabIndex/aria-hidden rather than the `inert` the drawer
      uses: React 18 doesn't know `inert` as a boolean attribute and drops it,
      so a focusable control relying on it would stay tabbable while closed.

      z-45, not z-40: chat chrome also sits at z-40 (ChatPage's jump-to-top
      pill) and renders after the sidebar, so a same-z peer that ever takes
      pointer events would win the tie inside the exposed strip and swallow the
      dismiss. Strictly between chat chrome and the drawer's z-50. */}
      {!sideBySide && (
        <button
          type="button"
          ref={scrimRef}
          data-testid="sidebar-scrim"
          aria-label="Close sidebar"
          onClick={onClose}
          tabIndex={effectiveOpen ? 0 : -1}
          aria-hidden={!effectiveOpen}
          className={cn(
            "fixed inset-0 z-[45] bg-transparent transition-[opacity,visibility] duration-200 ease-out md:hidden dark:bg-black/25",
            // invisible: the macOS shell makes any rendered button a no-drag title-bar region.
            effectiveOpen ? "opacity-100" : "pointer-events-none invisible opacity-0",
          )}
          style={overlayDragging ? { opacity: liveDragProgress, transition: "none" } : undefined}
        />
      )}
      {/* Docked beside the chat, a pointer-only band runs along the divider over
        the chat. Fingers aim at or just inside the divider, so for touch it also
        reaches 16px back over the sidebar, short of its buttons; a mouse keeps
        the session list's scrollbar there. The separator inside the aside stays
        the keyboard and screen-reader handle. */}
      {sideBySide && effectiveOpen && (
        <div
          aria-hidden
          data-sidebar-resize-handle=""
          data-testid="sidebar-resize-gutter"
          onPointerDown={resizeHandleProps.onPointerDown}
          onPointerMove={resizeHandleProps.onPointerMove}
          onPointerUp={resizeHandleProps.onPointerUp}
          onPointerCancel={resizeHandleProps.onPointerCancel}
          onLostPointerCapture={resizeHandleProps.onLostPointerCapture}
          className="absolute inset-y-0 z-40 w-[18px] cursor-col-resize touch-none md:hidden pointer-coarse:-ml-4 pointer-coarse:w-[34px]"
          style={{ left: sidebarWidth }}
        />
      )}
      <aside
        ref={sidebarInertRef}
        aria-label="Conversations"
        onClickCapture={deferBrowserNavigation}
        onAnimationEnd={(event) => {
          if (event.target === event.currentTarget) setPeekInteractive(true);
        }}
        onPointerEnter={cancelPeekClose}
        onPointerLeave={() => {
          if (!peek) return;
          cancelPeekClose();
          // Defer closing if any context menu is open
          const tryClose = () => {
            if (document.querySelector('[role="menu"][data-state="open"]')) {
              peekCloseTimer.current = setTimeout(tryClose, 200);
              return;
            }
            onClose();
          };
          peekCloseTimer.current = setTimeout(tryClose, 200);
        }}
        className={cn(
          // Base: flex column. Desktop open/close animates the width
          // (below); a drag on the resize edge stays instant so it can't lag.
          // conversations-sidebar only matters under the macOS Electron
          // shell, where it pushes the card below the traffic lights
          // (see the [data-electron-mac] rules in index.css).
          "conversations-sidebar flex flex-col md:bg-card md:select-none",
          // Lets a palette brighten sidebar text when its muted text can't get any dimmer,
          // so muted session titles still look muted.
          "text-foreground [--foreground:var(--sidebar-foreground)]",
          "[&_[data-browser-pending]]:bg-[var(--sidebar-active)] [&_[data-browser-pending]]:text-[var(--sidebar-active-foreground)]",
          nativeSidebarSurface ? "omnigent-native-sidebar-surface" : "omnigent-sidebar-panel",
          !isElectronShell() && !nativeSidebarSurface && (open || peek) && "md:pl-1",
          // Mobile (default): a fixed drawer that slides in via translate-x
          // and stops short of the right edge, leaving a tappable strip of the
          // chat behind it. The floating-card treatment below is desktop-only.
          // `max-md:right-14` is the ChatGPT-style peek strip: the drawer covers
          // most of the phone but stops short of the right edge so the chat stays
          // visible (and tappable through the scrim) behind it.
          "fixed inset-0 z-50 max-md:transform-gpu max-md:will-change-transform",
          !sideBySide && "max-md:right-14",
          // Mobile only: animate the slide so the iOS edge-swipe settles
          // smoothly on release. Suppressed inline while a drag is live (the
          // overlay must track the finger 1:1). Scoped to transform so it can't
          // re-introduce the width-animation lag the base comment warns about,
          // and gated to mobile so the desktop floating card is unaffected.
          !sideBySide && "max-md:transition-transform max-md:duration-200 max-md:ease-out",
          !sideBySide && (effectiveOpen ? "translate-x-0" : "-translate-x-full"),
          // Side by side: offset the fixed-width panel's layout footprint by
          // the same distance it translates, keeping the divider under the
          // finger while the chat expands into the space it vacates.
          sideBySide && [
            "max-md:relative max-md:inset-auto max-md:z-auto max-md:w-[var(--omnigent-sidebar-width)] max-md:shrink-0 max-md:overflow-hidden",
            !resizing &&
              "max-md:transition-[margin-right,opacity,transform] max-md:duration-150 max-md:ease-out",
            !effectiveOpen && "max-md:border-0 max-md:opacity-0",
          ],
          // Desktop: a full-height panel flush to the window edge, carrying
          // the brand gradient canvas (see html:not(.dark) .conversations-sidebar
          // in index.css) and separated from the white content by a right
          // divider — no outer margin or rounding. Width (the user-resizable
          // variable) animates →0 to push main; when closed the border
          // collapses too so nothing lingers.
          "md:translate-x-0",
          // Opening or collapsing slides the width and fades the content in
          // 200 ms, matching the workspace rail (index.css keeps it under
          // reduced motion, where an instant jump of the layout reads worse).
          sidebarMotion && "md:transition-[width,opacity] md:duration-200 md:ease-in-out",
          // Normal desktop flow: relative panel that pushes main. Suppressed while
          // peeking so its `md:inset-auto`/`md:relative` don't override the
          // floating-card positioning below (same `md:` layer, source order wins).
          !peek && "md:relative md:inset-auto",
          open || peek
            ? "md:m-0 md:w-[var(--omnigent-sidebar-width)] "
            : "md:m-0 md:w-0 md:border-0 md:opacity-0",
          // Peek: float as a card 4px off the viewport edge (capped at 300px wide),
          // ringed and shadowed, sliding+fading in from the left so it reads as an
          // overlay rather than a push.
          peek &&
            "is-peek md:absolute md:inset-2 p-0 md:max-w-[400px] md:overflow-hidden ring-1 ring-border rounded-xl md:shadow-xl animate-in fade-in slide-in-from-left-4 duration-200 ease-out",
          // Click-through while fading in (see peekInteractive above): the
          // click falls through to the header toggle underneath, which pins
          // the sidebar open — what the user aimed for.
          peek && !prefersReducedMotion && !peekInteractive && "pointer-events-none",
        )}
        style={
          {
            "--omnigent-sidebar-width": `${sidebarWidth}px`,
            ...(keyboardInset > 0 ? { paddingBottom: keyboardInset } : null),
            // Track the finger: map the 0→1 open fraction to translateX
            // -100%→0% and kill the transition so it follows the drag exactly.
            ...(overlayDragging
              ? { transform: `translateX(${(liveDragProgress - 1) * 100}%)`, transition: "none" }
              : null),
            // The landscape sidebar stays 20rem wide. Its transform moves the
            // visible panel while the matching negative margin gives that
            // space back to the chat at exactly the same rate.
            ...(dragging && sideBySide
              ? {
                  opacity: liveDragProgress,
                  transform: `translateX(${(liveDragProgress - 1) * sidebarWidth}px)`,
                  marginRight: `${(liveDragProgress - 1) * sidebarWidth}px`,
                  transition: "none",
                }
              : sideBySide
                ? {
                    transform: `translateX(${effectiveOpen ? 0 : -sidebarWidth}px)`,
                    marginRight: `${effectiveOpen ? 0 : -sidebarWidth}px`,
                  }
                : null),
          } as CSSProperties & { "--omnigent-sidebar-width": string }
        }
        // Hide from the accessibility tree when closed so screen readers
        // don't see the empty-state contents while focus is elsewhere.
        aria-hidden={!effectiveOpen}
        data-collapsed={!effectiveOpen || undefined}
        data-side-by-side={sideBySide || undefined}
        data-sidebar-motion={sidebarMotion || undefined}
        data-floating={peek ? "true" : "false"}
      >
        {mobileLayout && effectiveOpen && (
          <OmniGlassSurface
            variant="menu"
            borderRadius={0}
            className="sidebar-glass-surface -z-10"
          />
        )}
        {/* Right-edge resize handle, mirroring the right rail's left-edge
          handle. Shown on desktop and beside a docked mobile sidebar, where a
          wider strip takes a finger; hidden on the phone overlay drawer. The
          parent's ``inert`` when closed keeps it from being draggable while
          collapsed. Hidden while peeking too — the peek card is a fixed-width
          flyout, not a resizable panel. */}
        {open && !peek && (
          <div
            {...resizeHandleProps}
            data-testid="sidebar-resize-handle"
            data-sidebar-resize-handle=""
            // Horizontal anchoring comes from the hook's inline
            // `insetInlineEnd` (seam + outward sliver) — no `md:right-0`
            // here, or the class would fight the inline offset.
            className={cn(
              "z-10 hidden w-1 cursor-col-resize touch-none transition-colors hover:bg-primary/30 active:bg-primary/50 data-dragging:bg-primary/50 md:absolute md:inset-y-0 md:block",
              sideBySide && "max-md:absolute max-md:inset-y-0 max-md:block",
            )}
          />
        )}
        {/* The content wrapper owns clipping while the absolutely positioned
          handle enlarges the seam without consuming sidebar layout width. */}
        {/* prettier-ignore */}
        <div data-testid="sidebar-clipped-content" className="flex min-h-0 flex-1 flex-col md:overflow-hidden">
        {inSettings ? (
          <SettingsSidebar
            onNavClick={onNavClick}
            onCollapse={sideBySide ? onClose : undefined}
            harnessesOffered={offersAnyHarness(curatedOutHarnesses)}
            onNavigate={onSearchNavigate}
          />
        ) : (
          <>
            {/* sidebar-header-row is the hook for the macOS Electron shell. It
          reserves the window's top strip for the traffic lights and title-bar
          actions, then keeps this brand row directly below it (see the
          [data-electron-mac] rules in index.css). Browsers and other platforms
          keep the standard single row. */}
            {/* Mobile Search shares the floating chat controls' 16px edge inset. */}
            <div className="sidebar-header-row flex shrink-0 items-center justify-between p-4 md:h-12 md:py-0 md:pr-3">
              {/* Opens Main where offered, else New session; onNavClick keeps the
            mobile close and modified-click behavior. Main's state sits beside it. */}
              <span className="flex min-w-0 items-center gap-2">
                <Link
                  to={mainSessionLink?.to ?? "/"}
                  onClick={onNavClick}
                  data-testid="sidebar-brand"
                  componentId={mainSessionLink ? "sidebar.main_session" : "sidebar.home"}
                  aria-label={mainSessionLink ? "Main session" : undefined}
                  title={mainSessionLink ? "Main session" : undefined}
                  className="sidebar-brand rounded-none transition-opacity duration-200 ease-[var(--ease-otto)] hover:opacity-70"
                >
                  {branding.app_name ? (
                    <span className="text-[15px] font-semibold tracking-tight">
                      {branding.app_name}
                    </span>
                  ) : (
                    <img
                      src={omnigentWordmark}
                      alt="Omnigent"
                      data-testid="sidebar-wordmark"
                      className="h-[15px] w-auto shrink-0 translate-y-px max-md:h-[18px] dark:invert"
                    />
                  )}
                </Link>
                {mainSessionLink && <MainSessionStatusBadge />}
              </span>
              {isMacElectronShell() && (
                <SidebarSearchButton
                  onOpenSearch={onOpenSearch}
                  className="hidden md:inline-flex"
                  testId="electron-sidebar-search-button"
                />
              )}
              {/* Hidden on the macOS shell, where Search sits by the wordmark and the
            toggle and Back/Forward live in AppShell's title strip. */}
              <SidebarHeaderActions
                expanded={!peek}
                // Side by side, the chat stays in view with no dismiss strip,
                // so the collapse toggle is the tap-to-close affordance.
                showMobileToggle={sideBySide}
                onToggle={toggleSidebar}
                onOpenSearch={onOpenSearch}
                showSettings={false}
              />
            </div>

            <div
              className={cn(
                "flex flex-col gap-px px-2 pt-2 pb-0 max-md:pt-0",
                SIDEBAR_ROW_MOBILE_INSET,
              )}
              data-testid="sidebar-primary-nav"
            >
              {/* "New session" routes to the home composer ("/"), which now owns
            session creation end-to-end (host/workspace/worktree chips +
            send). Rendered as a Link so cmd/middle-click opens it in a new
            tab; onNavClick still closes the sidebar on a plain mobile tap. */}
              <PromotedNavCustomization items={promotedNavItems} hidden={hiddenNavItems}>
                {isNavItemShown("new-session") && (
                  <PromotedNavItemMenu id="new-session" to="/">
                    <Button
                      asChild
                      className={cn(
                        // px-2, gap-2 and border-0 align the icon and label with folder rows.
                        SIDEBAR_ROW,
                        "group/new-session w-full justify-start border-0 font-normal mobile-touch-target",
                        SIDEBAR_HOVER_HIGHLIGHT,
                        isNewChatPage && SIDEBAR_ACTIVE_HIGHLIGHT,
                      )}
                      variant="ghost"
                      data-testid="new-chat-button"
                    >
                      <Link
                        to="/"
                        componentId="sidebar.new_chat"
                        aria-keyshortcuts={newSessionAriaShortcut()}
                        onClick={onNewSessionClick}
                      >
                        <MessageCirclePlusIcon
                          className={cn(
                            "ui-icon",
                            isNewChatPage
                              ? "text-[var(--sidebar-active-foreground)]"
                              : "text-muted-foreground",
                          )}
                        />
                        New session
                        <NewSessionShortcutHint />
                      </Link>
                    </Button>
                  </PromotedNavItemMenu>
                )}
                {/* Keep Scheduled in the primary nav group with the same row treatment as New session. */}
                {automationsEnabled && isNavItemShown("automations") && (
                  <PromotedNavItemMenu id="automations" to="/tasks">
                    <Button
                      asChild
                      className={cn(
                        // Same shared nav-row construct as "New session" / "Inbox" so
                        // the active-pill, hover, insets, icon column, and text weight
                        // all match post-refactor.
                        SIDEBAR_ROW,
                        "w-full justify-start border-0 font-normal mobile-touch-target",
                        SIDEBAR_HOVER_HIGHLIGHT,
                        isTasksPage && SIDEBAR_ACTIVE_HIGHLIGHT,
                      )}
                      variant="ghost"
                      data-testid="scheduled-tasks-nav"
                    >
                      <Link to="/tasks" onClick={onNavClick} componentId="sidebar.tasks">
                        <ClockIcon
                          className={cn(
                            "ui-icon",
                            isTasksPage
                              ? "text-[var(--sidebar-active-foreground)]"
                              : "text-muted-foreground",
                          )}
                        />
                        Automations
                      </Link>
                    </Button>
                  </PromotedNavItemMenu>
                )}
                {workflowsPageEnabled && isNavItemShown("workflows") && (
                  <PromotedNavItemMenu id="workflows" to="/workflows">
                    <Button
                      asChild
                      className={cn(
                        SIDEBAR_ROW,
                        "w-full justify-start border-0 font-normal mobile-touch-target",
                        SIDEBAR_HOVER_HIGHLIGHT,
                        isWorkflowsPage && SIDEBAR_ACTIVE_HIGHLIGHT,
                      )}
                      variant="ghost"
                      data-testid="workflows-nav"
                    >
                      <Link to="/workflows" onClick={onNavClick} componentId="sidebar.workflows">
                        <WorkflowIcon
                          className={cn(
                            "ui-icon",
                            isWorkflowsPage
                              ? "text-[var(--sidebar-active-foreground)]"
                              : "text-muted-foreground",
                          )}
                        />
                        Workflows
                      </Link>
                    </Button>
                  </PromotedNavItemMenu>
                )}
                {isNavItemShown("inbox") && (
                  <PromotedNavItemMenu id="inbox" to="/inbox">
                    <Button
                      asChild
                      variant="ghost"
                      className={cn(
                        SIDEBAR_ROW,
                        "w-full justify-start border-0 font-normal mobile-touch-target",
                        SIDEBAR_HOVER_HIGHLIGHT,
                        isInboxPage && SIDEBAR_ACTIVE_HIGHLIGHT,
                      )}
                      data-testid="inbox-button"
                    >
                      <Link to="/inbox" onClick={onNavClick} componentId="sidebar.inbox">
                        <InboxIcon
                          className={cn(
                            "ui-icon",
                            isInboxPage
                              ? "text-[var(--sidebar-active-foreground)]"
                              : "text-muted-foreground",
                          )}
                        />
                        Inbox
                        {inboxBadge(isInboxPage)}
                      </Link>
                    </Button>
                  </PromotedNavItemMenu>
                )}
                <SpaceSidebarNav
                  active={isSpacePage}
                  onNavigate={onNavClick}
                  hidden={!isNavItemShown("spaces")}
                />
                {canvasEnabled && isNavItemShown("canvas") && (
                  <PrimaryNavLink
                    navItemId="canvas"
                    to={navDestinations.canvas.to}
                    label="Canvas"
                    icon={LayoutDashboardIcon}
                    active={isCanvasPage}
                    onClick={onNavClick}
                    componentId="sidebar.canvas"
                    testId="canvas-nav"
                  />
                )}
                <ExtensionPrimaryNavigation
                  activePageId={activeExtensionPageId}
                  onNavigate={onNavClick}
                  hidden={hiddenNavItems}
                />
                {usagePageEnabled && isNavItemShown("usage") && (
                  <PromotedNavItemMenu id="usage" to={navDestinations.usage.to}>
                    <Button
                      asChild
                      variant="ghost"
                      className={cn(
                        SIDEBAR_ROW,
                        "w-full justify-start border-0 font-normal mobile-touch-target",
                        SIDEBAR_HOVER_HIGHLIGHT,
                        isUsagePage && SIDEBAR_ACTIVE_HIGHLIGHT,
                      )}
                      data-testid="usage-nav"
                    >
                      <Link
                        to={navDestinations.usage.to}
                        onClick={onNavClick}
                        componentId="sidebar.usage"
                      >
                        <WalletIcon
                          className={cn(
                            "ui-icon",
                            isUsagePage
                              ? "text-[var(--sidebar-active-foreground)]"
                              : "text-muted-foreground",
                          )}
                        />
                        Usage
                      </Link>
                    </Button>
                  </PromotedNavItemMenu>
                )}
              </PromotedNavCustomization>
            </div>

            <div className="relative flex min-h-0 flex-1 flex-col">
              <div
                aria-hidden="true"
                data-testid="sidebar-scroll-divider"
                className={cn(
                  "pointer-events-none absolute inset-x-0 top-0 z-10 h-px bg-border",
                  hasScrolled ? "opacity-100" : "opacity-0",
                )}
              />
              <nav
                ref={setScrollContainer}
                onScroll={(event) => {
                  setHasScrolled(event.currentTarget.scrollTop > 0);
                  markScrolling();
                }}
                className={cn(
                  "relative flex-1 overflow-y-auto px-2 pt-4 pb-3",
                  SIDEBAR_ROW_MOBILE_INSET,
                  // Reserve the gutter even when the list fits, so neither the thumb
                  // nor a section collapsing out of overflow reflows the rows.
                  "[scrollbar-gutter:stable] [scrollbar-width:thin] [&::-webkit-scrollbar]:w-2 [&::-webkit-scrollbar-thumb]:rounded-full [&::-webkit-scrollbar-track]:bg-transparent",
                  isScrolling
                    ? "[scrollbar-color:var(--muted-foreground)_transparent] [&::-webkit-scrollbar-thumb]:bg-muted-foreground"
                    : "[scrollbar-color:transparent_transparent] [&::-webkit-scrollbar-thumb]:bg-transparent",
                )}
              >
                <GridSidebar onNavigate={onNavClick} onOpenSidebar={open ? undefined : onOpen} />
                {sidebarData.identityReady ? (
                  <NarrowSessionActionsContext.Provider value={narrowSessionActions}>
                    <ConversationList
                      conversationsQuery={displayQuery}
                      scrollContainerRef={scrollContainerRef}
                      onRowClick={onNavClick}
                      searchQuery=""
                      newSessionProjectName={newSessionProjectName}
                      projectHomeName={projectHomeName}
                      onOpenProjectHome={projectKanban ? openProjectHome : undefined}
                      onOpenCreatedLead={openCreatedLead}
                      activeTab={availableTab}
                      onShowMine={showMine}
                      ownerFilter={ownerFilter}
                      onOwnerFilterChange={changeOwnerFilter}
                      onArchivedChange={changeArchived}
                      multiUser={multiUser}
                      pinnedConversationIds={pinnedConversationIds}
                      pinnedConversations={pinnedFamilyRows}
                      pinReorderEnabled={pinnedFilterHonored}
                      onTogglePinned={togglePinnedConversation}
                      onEnterSelectionMode={enterSelectionMode}
                      selectionMode={selectionMode}
                      selectionScope={selectionScope}
                      selectedIds={selectedIds}
                      onToggleSelected={toggleSelected}
                      onDeselectAll={deselectAll}
                      onExitSelectionMode={exitSelectionMode}
                      getVisibleIdsRef={getVisibleIdsRef}
                    />
                  </NarrowSessionActionsContext.Provider>
                ) : (
                  <p role="status" className="px-2 py-1 text-muted-foreground text-sm">
                    Loading sessions…
                  </p>
                )}
              </nav>
            </div>
          </>
        )}
        </div>
        {/* Profile and Settings stay pinned below either sidebar body. Native
            shells add their existing server-switching actions to its menu. */}
        <SidebarServerPicker />
      </aside>
    </>
  );
}

// Memoized so AppShell's frequent re-renders (chatStore status churn during a
// bind) don't re-render the whole sidebar — its props are stable per switch
// (AppShell stabilizes the callbacks with useCallback).
export const Sidebar = memo(SidebarImpl);

const projectDragId = (name: string) => `project-order:${name}`;
type ProjectHeaderDrag = ReturnType<typeof useSortable>;

/**
 * One project folder. Fetches its own sessions server-side (`?project=`) so it
 * shows ALL its members regardless of how far the global sidebar list has been
 * scrolled. It lists `pageSize` rows at a time; "Show more" reveals the next
 * page, fetching another server page once the loaded rows run out. With no
 * `pageSize` (the Appearance setting turned off) it lists every loaded row and
 * loads further server pages as the sidebar scrolls. Lazy: the fetch is gated
 * on `expanded`, so a collapsed folder costs nothing. The collapsed `marker` is
 * supplied by the parent (best-effort, from the globally-loaded window) since a
 * collapsed folder hasn't fetched yet.
 */
function ProjectFolder({
  name,
  projectId,
  placeholder = false,
  includeSharedRuns,
  icon,
  windowConversations,
  archived,
  activeConversationId,
  expanded,
  active,
  homeActive,
  onToggleCollapsed,
  onActivate,
  collapsedFamilies,
  onToggleFamily,
  pinnedSet,
  sessionShortcutSlots,
  activeOverride,
  frozenSortKeys,
  onRowClick,
  onTogglePinned,
  selectionMode,
  selectedIds,
  onToggleSelected,
  onProjectAssigned,
  onProjectRenamed,
  onConversationsLoaded,
  reorderable,
  ordering,
  scrollRoot,
  pageSize,
  shared,
}: {
  /** Shared folders use the roster summaries and keep their existing link and menu. */
  shared?: { ownerId: string | null; header: (marker: SessionState | null) => ReactNode };
  /** The sidebar's scroll container, the root for unpaginated auto-loading. */
  scrollRoot: RefObject<HTMLElement | null>;
  /** Rows listed before, and added by, each Show more; undefined lists them all. */
  pageSize: number | undefined;
  /** Whether its rows take Custom-order drops and Move up/down. */
  reorderable: boolean;
  ordering: {
    disabled: boolean;
    insertion?: "before" | "after";
    move: (destination: "up" | "down" | "top" | "bottom") => void;
    first: boolean;
    last: boolean;
  };
  name: string;
  /** Project row id, or null for the automation placeholder. */
  projectId: string | null;
  /**
   * The default automation folder shown for shared runs before the viewer has
   * that project: nothing is filed, dropped, reordered or edited through it.
   */
  placeholder?: boolean;
  /** Whether other users' automation runs join the default automation folder. */
  includeSharedRuns: boolean;
  /** Chosen emoji icon (unicode grapheme), or null/absent for the default
      folder glyph. */
  icon?: string | null;
  /** This folder's members from the globally-loaded window (may lag or lead
      the folder's own pages — e.g. a just-moved row carries its optimistic
      membership here before the folder query returns it). */
  windowConversations: Conversation[];
  archived: boolean;
  /** The active conversation's resolved top-level root id (see
      ConversationSection) — forwarded to the folder's section for row highlight. */
  activeConversationId: string | null;
  expanded: boolean;
  /** Whether the new-session composer is currently scoped to this project. */
  active: boolean;
  /** Whether this project's home page is open. */
  homeActive: boolean;
  onToggleCollapsed: () => void;
  /** Header click outside its chevron; unset leaves the whole header a collapse toggle. */
  onActivate?: () => void;
  collapsedFamilies: CollapsedSessionFamilies;
  onToggleFamily: (familyId: string) => void;
  pinnedSet: ReadonlySet<string>;
  /** Jump slot per numbered row (the first ten the sidebar lists). */
  sessionShortcutSlots: ReadonlyMap<string, number>;
  activeOverride: ActiveChatOverride | null;
  /** Pointer-inside sort-key freeze shared with the flat list (see
      ConversationList); null while the pointer is outside the list. */
  frozenSortKeys: Map<string, number> | null;
  onRowClick: (e: MouseEvent<HTMLAnchorElement>) => void;
  onTogglePinned: (conversationId: string) => void;
  selectionMode: boolean;
  selectedIds: Set<string>;
  onToggleSelected: (conversationId: string, shiftKey?: boolean) => void;
  onProjectAssigned?: (projectName: string) => void;
  onProjectRenamed?: (oldName: string, newName: string, projectId?: string | null) => void;
  /** Report this folder's own loaded sessions to the parent, and how many of
      them it lists above "Show more". The folder paginates independently of the
      global window, so bulk-selection in the projects scope must resolve
      selected rows against these — not the global list — or an out-of-window
      member would silently drop from the action. */
  onConversationsLoaded?: (
    name: string,
    conversations: Conversation[],
    visibleCount: number,
  ) => void;
}) {
  const { registerFolder, sortBy, customOrder, applyLocalResolutions, viewerId } = useSidebarData();
  const query = useProjectSessions(name, expanded && !placeholder && !shared, sortBy, archived);
  const sharedRows = useSidebarSharedTeamSessions(
    shared ? projectId : null,
    expanded,
    shared?.ownerId ?? null,
    windowConversations,
    viewerId,
  );
  const watchedRows = useMemo(
    () => query.data?.pages.flatMap((page) => page.data) ?? [],
    [query.data],
  );
  useEffect(() => {
    if (expanded && !shared) registerFolder(name, watchedRows);
  }, [expanded, name, watchedRows, registerFolder, shared]);
  useEffect(
    () => () => {
      if (!shared) registerFolder(name, null);
    },
    [expanded, name, registerFolder, shared],
  );
  const mergedRows = useMemo(() => {
    // Union the folder's own pages with its members from the globally-loaded
    // window, window rows winning: those carry the move overlay
    // (useMoveToProject), so a just-filed session shows here immediately
    // instead of waiting out the PATCH + folder refetch round-trips.
    // Window rows already carry the answer overlay; only the folder's own rows get it here.
    const byId = new Map<string, Conversation>();
    for (const row of applyLocalResolutions(query.data?.pages.flatMap((page) => page.data) ?? []))
      byId.set(row.id, row);
    for (const c of windowConversations) {
      const previous = byId.get(c.id);
      if (!isFactorySessionSummary(c) || !previous || isFactorySessionSummary(previous))
        byId.set(c.id, c);
    }
    return [...byId.values()];
  }, [query.data, windowConversations, applyLocalResolutions]);
  const ownedRows = useSidebarTeamSessions(
    shared ? EMPTY_CONVERSATIONS : mergedRows,
    viewerId,
    shared ? null : projectId,
  );
  const visibleRows = shared ? sharedRows.sessions : ownedRows;
  const conversations = useMemo(() => {
    // Pins take precedence over live folders.
    return orderSessionFamilies(
      sortConversations(
        visibleRows.filter(
          (c) =>
            (c.archived === true) === archived &&
            (shared ||
              sessionInSidebarFolder(c, { id: projectId, name }, viewerId, includeSharedRuns)) &&
            (archived || !isSessionPinned(c, pinnedSet)),
        ),
        activeOverride,
        frozenSortKeys,
        sortBy,
        customOrder,
      ),
    );
  }, [
    visibleRows,
    pinnedSet,
    activeOverride,
    frozenSortKeys,
    sortBy,
    customOrder,
    archived,
    projectId,
    name,
    viewerId,
    includeSharedRuns,
    shared,
  ]);
  // Each expansion, archive switch or re-sort restarts the page count and auto-load
  // budget; when paginated, the open session is never left hidden.
  const listScope = JSON.stringify([expanded, archived, sortBy]);
  // A collapsed family's nested sessions stay with its head without counting toward a page.
  const isListed = useMemo(() => {
    const listed = new Set(orderSessionFamilies(conversations, collapsedFamilies));
    return (row: Conversation) => listed.has(row);
  }, [conversations, collapsedFamilies]);
  const display = useSidebarDisplayPagination(
    conversations,
    listScope,
    pageSize,
    !shared && query.hasNextPage,
    query.fetchNextPage,
    expanded ? conversations.findIndex((c) => c.id === activeConversationId) : -1,
    isListed,
    query.data?.pages.length,
    continuesSessionFamily,
  );
  const visibleCount = display.rows.length;
  // The project-scoped composer lists a ghost row at the top of the folder, as a
  // nested-agent draft does under its parent, until the session is created.
  const draftRow = useMemo<Conversation | null>(() => {
    if (!active || archived || selectionMode) return null;
    const now = Math.floor(Date.now() / 1000);
    const labels: Record<string, string> = {};
    return {
      id: `project-draft:${name}`,
      object: "conversation",
      title: "New session",
      created_at: now,
      updated_at: now,
      labels,
      permission_level: null,
      ...(projectId !== null ? { project_id: projectId } : {}),
      provisional: true,
      project_draft_name: name,
    };
  }, [active, archived, selectionMode, name, projectId]);
  const folderRows = useMemo(
    () => (draftRow ? [draftRow, ...display.rows] : display.rows),
    [draftRow, display.rows],
  );
  const headerActive = (active && draftRow === null) || homeActive;
  // A Show more click records the list's size; the rows it adds slide in once
  // they render (after the next server page, when one is needed).
  const listRef = useRef<HTMLUListElement>(null);
  const growFrom = useRef<{ height: number; count: number } | null>(null);
  useLayoutEffect(() => {
    const from = growFrom.current;
    if (from && listRef.current && listRef.current.childElementCount > from.count) {
      growFrom.current = null;
      slideOpenAppendedRows(listRef.current, from.height, from.count);
    } else if (!display.isLoadingMore) {
      growFrom.current = null;
    }
  }, [visibleCount, display.isLoadingMore]);
  const showMore = () => {
    growFrom.current = {
      height: listRef.current?.offsetHeight ?? 0,
      count: listRef.current?.childElementCount ?? 0,
    };
    return display.loadMore();
  };
  const states = useSessionBadgeStates(conversations);
  const startingConversationId = useChatStore((s) =>
    s.status === "streaming" || s.terminalPending ? s.conversationId : null,
  );
  // A collapsed folder keeps showing the open session and its family until you navigate
  // away, so nested sessions stay reachable. Listed rows own their badges, so the header
  // summarizes only the rows it hides.
  const heldRows =
    expanded || shared
      ? []
      : heldFolderRows(conversations, activeConversationId, collapsedFamilies);
  const heldIds = new Set(orderSessionFamilies(heldRows, collapsedFamilies).map((row) => row.id));
  const isHidden = (_row: unknown, index: number) => !heldIds.has(conversations[index].id);
  const marker = hiddenRowsMarkerState(
    conversations.filter(isHidden),
    states.filter(isHidden),
    startingConversationId,
  );
  // "Show more" carries the badge of the rows it hides, as a collapsed header does.
  const hiddenMarker =
    expanded && visibleCount < conversations.length
      ? hiddenRowsMarkerState(
          conversations.slice(visibleCount),
          states.slice(visibleCount),
          startingConversationId,
        )
      : null;

  // Publish the folder's loaded rows upward so projects-scope bulk selection
  // resolves them (the parent sources its action set from these, not the global
  // paginated window), and the visible count for keyboard and range selection.
  useEffect(() => {
    onConversationsLoaded?.(name, conversations, visibleCount);
  }, [name, conversations, visibleCount, onConversationsLoaded]);

  // While the first page loads with nothing to show yet, show a "Loading…" footer
  // instead of the "No sessions" empty state. Gated on having no rows: the footer renders
  // BELOW the rows, so an ungated spinner reads as a stuck fetch under a loaded list.
  const loadingFirstPage =
    expanded && (shared ? sharedRows.isLoading : query.isLoading) && conversations.length === 0;

  // The whole folder (collapsed header included) is a drop target: releasing a
  // dragged session anywhere on it files the session into this project. The
  // `project:` prefix keeps the droppable id clear of conversation ids (the
  // draggable ids) and the ungroup sentinel.
  const { setNodeRef, isOver } = useDroppable({
    id: shared ? `shared-project:${projectId}` : `project:${name}`,
    data: { type: "project", name },
    disabled: placeholder || !!shared,
  });

  const projectRenamed = useStableCallback((oldName: string, newName: string) =>
    onProjectRenamed?.(oldName, newName, projectId),
  );
  const { actions: menuActions, dialogs: menuDialogs } = useProjectFolderMenu(
    name,
    projectId,
    icon,
    projectRenamed,
  );
  // Double-clicking the name renames it inline, as a session row does. The
  // header shows the committed name until the renamed folder replaces this one.
  const renameProject = useRenameProject();
  const [renamingInline, setRenamingInline] = useState(false);
  const [pendingName, setPendingName] = useState<string | null>(null);
  const shownName = pendingName ?? name;
  const commitInlineRename = async (value: string) => {
    setRenamingInline(false);
    const newName = value.trim();
    if (newName === "" || newName === name || projectId === null) return;
    setPendingName(newName);
    try {
      await renameProject.mutateAsync({ id: projectId, oldName: name, newName });
      projectRenamed(name, newName);
    } catch (error) {
      setPendingName(null);
      // A newer rename of this project, say from its menu, replaced this one while it waited out
      // a 429; that rename owns the outcome.
      if (isSupersededWrite(error)) return;
      const message = error instanceof Error ? error.message : String(error);
      showToast(`Couldn't rename the project: ${message}`);
    }
  };

  const headerDrag = useSortable({
    id: shared ? `shared-project-order:${projectId}` : projectDragId(name),
    data: { type: "project-order", name },
    disabled: ordering.disabled || !!shared,
  });
  const orderedMenuActions = { ...menuActions, ordering };

  const queryClient = useQueryClient();
  const factoryAvailable = useFactoryFeature();
  const serverInfo = useContext(ServerInfoContext);
  // The folder's existing team hooks subscribe to these caches and access refusals.
  const roster = projectId
    ? queryClient.getQueryData<IdentityPage>(factoryKeys.identities(projectId))
    : undefined;
  const settings = projectId
    ? queryClient.getQueryData<FactorySettings>(factoryKeys.settings(projectId))
    : undefined;
  const canShowRoles =
    factoryAvailable &&
    (!!shared || isFeatureEnabled(serverInfo, "factory")) &&
    settings?.enabled !== false &&
    !!projectId &&
    !factoryRoleAccessRefused(projectId, "settings") &&
    !factoryRoleAccessRefused(projectId, "identities");
  const factoryFolder =
    canShowRoles &&
    (!!shared ||
      settings?.enabled === true ||
      !!roster?.data.length ||
      mergedRows.some(isFactoryRoleSession));
  const showHarness = useContext(SidebarShowContext).includes("harness");
  const enclosingFolder = useMemo(
    () => ({
      id: projectId,
      name,
      factory: factoryFolder,
      shared: !!shared,
      rolesBySessionId: new Map(
        canShowRoles
          ? (roster?.data ?? []).flatMap((role) =>
              !role.retired && role.active_session_id
                ? [[role.active_session_id, role] as const]
                : [],
            )
          : [],
      ),
    }),
    [projectId, name, roster, canShowRoles, factoryFolder, shared],
  );
  const sessionError = shared ? sharedRows.isError : query.isError;
  const sessionFetching = shared ? sharedRows.isFetching : query.isFetching;
  const retrySessions = shared ? sharedRows.refetch : query.refetch;
  let footer: ReactNode = null;
  if (loadingFirstPage) {
    footer = (
      <div className="pl-6">
        <p
          className={cn(
            SIDEBAR_ROW,
            "flex w-full flex-col justify-center text-left text-muted-foreground",
          )}
        >
          Loading…
        </p>
      </div>
    );
  } else if (sessionError) {
    footer = (
      <div className="pl-6">
        <p className={cn(SIDEBAR_ROW, "flex w-full items-center gap-1 text-left text-destructive")}>
          Couldn't load sessions.
          <button
            type="button"
            className="font-medium underline-offset-4 hover:underline disabled:opacity-50"
            disabled={sessionFetching}
            onClick={() => void retrySessions()}
          >
            Retry
          </button>
        </p>
      </div>
    );
  } else if (!shared && pageSize === undefined) {
    footer = (
      <InfiniteScrollSentinel
        hasMore={query.hasNextPage}
        isFetching={query.isFetchingNextPage}
        fetchMore={query.fetchNextPage}
        scrollRoot={scrollRoot}
        scopeKey={listScope}
        indent
      />
    );
  } else if (display.hasMore) {
    footer = (
      <ProjectShowMoreRow
        loading={display.isLoadingMore || (!shared && query.isFetchingNextPage)}
        marker={hiddenMarker}
        onShowMore={showMore}
      />
    );
  }

  return (
    <div
      ref={setNodeRef}
      className={cn(
        "relative rounded-[var(--radius-otto-sm)] transition-colors duration-200 ease-[var(--ease-otto)]",
        expanded && "mb-2",
        // Subtle background tint on drag-over — no border, no shadow.
        isOver && DROP_TARGET_HIGHLIGHT,
      )}
    >
      {ordering.insertion && (
        <span
          data-testid="project-order-insertion"
          className="pointer-events-none absolute inset-x-0 z-10 h-0.5 bg-primary"
          style={ordering.insertion === "before" ? { top: 0 } : { bottom: 0 }}
        />
      )}
      <EnclosingProjectFolderContext.Provider value={enclosingFolder}>
        <ConversationSection
          headerDrag={placeholder ? undefined : headerDrag}
          title={shownName}
          onRenameHeader={
            placeholder || pendingName !== null ? undefined : () => setRenamingInline(true)
          }
          headerEditor={
            shared?.header(marker) ??
            (renamingInline ? (
              <SidebarEditRow
                initialTitle={name}
                label="Rename project"
                inputTestId="rename-project-inline-input"
                onCommit={(value) => void commitInlineRename(value)}
                onCancel={() => setRenamingInline(false)}
              />
            ) : undefined)
          }
          icon={
            icon ? (
              <span className="text-[14px] leading-none">{icon}</span>
            ) : expanded ? (
              <FolderOpenIcon
                className={cn(
                  "ui-icon",
                  headerActive
                    ? "text-[var(--sidebar-active-foreground)]"
                    : "text-muted-foreground",
                )}
              />
            ) : (
              <FolderIcon
                className={cn(
                  "ui-icon",
                  headerActive
                    ? "text-[var(--sidebar-active-foreground)]"
                    : "text-muted-foreground",
                )}
              />
            )
          }
          active={headerActive}
          marker={marker}
          muted={menuActions.mute?.muted}
          conversations={folderRows}
          familyConversations={conversations}
          heldConversations={expanded ? undefined : [...(draftRow ? [draftRow] : []), ...heldRows]}
          // Only a paginated folder slides rows open; an unpaginated one can be windowed.
          listRef={pageSize === undefined ? undefined : listRef}
          activeConversationId={activeConversationId}
          pinnedSet={pinnedSet}
          sessionShortcutSlots={sessionShortcutSlots}
          // Projects default collapsed: shown only when explicitly expanded.
          collapsed={!expanded}
          onToggleCollapsed={onToggleCollapsed}
          onActivate={onActivate}
          collapsedFamilies={collapsedFamilies}
          onToggleFamily={onToggleFamily}
          onRowClick={onRowClick}
          onTogglePinned={onTogglePinned}
          selectionMode={selectionMode}
          selectedIds={selectedIds}
          onToggleSelected={onToggleSelected}
          onProjectAssigned={onProjectAssigned}
          reorderGroup={reorderable ? `project:${name}` : undefined}
          emptyMessage={
            loadingFirstPage || sessionError ? undefined : archived ? (
              "No archived sessions"
            ) : placeholder ? (
              "No sessions"
            ) : (
              <span className="block">
                No sessions. Start a{" "}
                <Link
                  to={`/?project=${encodeURIComponent(name)}`}
                  className="font-medium text-primary underline-offset-4 hover:underline"
                  onClick={(e) => {
                    e.stopPropagation();
                    onRowClick(e);
                  }}
                >
                  new session
                </Link>
                .
              </span>
            )
          }
          indentRows={!factoryFolder || showHarness}
          headerAction={
            placeholder ? undefined : (
              <ProjectFolderActions
                projectName={name}
                projectId={projectId}
                onNavigate={onRowClick}
                actions={orderedMenuActions}
              />
            )
          }
          headerContextMenu={
            placeholder ? undefined : (
              <ContextMenuContent
                className="min-w-40"
                onCloseAutoFocus={menuActions.onCloseAutoFocus}
              >
                <ProjectFolderMenuItems
                  components={contextBundle}
                  projectName={name}
                  projectId={projectId}
                  onNavigate={onRowClick}
                  actions={orderedMenuActions}
                />
              </ContextMenuContent>
            )
          }
          footer={footer}
        />
      </EnclosingProjectFolderContext.Provider>
      {menuDialogs}
    </div>
  );
}

function SharedProjectFolder({
  project,
  temporary,
  onOwnerFilterChange,
  onOpenProjectHome,
  toggleExpanded,
  expanded,
  homeActive,
  onRowClick,
  ...props
}: Omit<
  Parameters<typeof ProjectFolder>[0],
  "name" | "projectId" | "placeholder" | "shared" | "onToggleCollapsed"
> & {
  project: { id: string; name: string; owner_id?: string | null };
  temporary: boolean;
  onOwnerFilterChange: (value: SidebarOwnerFilter) => void;
  onOpenProjectHome?: (name: string, id?: string) => void;
  toggleExpanded: (key: string) => void;
}) {
  const onToggleCollapsed = useCallback(
    () => toggleExpanded(`shared-project:${project.id}`),
    [toggleExpanded, project.id],
  );
  const shared = useMemo(() => {
    const FolderGlyph = expanded ? FolderOpenIcon : FolderIcon;
    const projectLink = (marker: SessionState | null) => (
      <Link
        key={project.id}
        to={projectHomePath(project.name, project.id)}
        componentId="sidebar.shared_project"
        title={`Shared project: ${project.name}`}
        aria-current={homeActive ? "page" : undefined}
        className={cn(
          SIDEBAR_ROW,
          SIDEBAR_HOVER_HIGHLIGHT,
          "flex items-center pl-8 text-foreground",
          temporary ? "w-full pr-36 mobile-app:pr-2" : "w-full pr-10 md:pr-2 mobile-app:pr-2",
          homeActive && SIDEBAR_ACTIVE_HIGHLIGHT,
        )}
        onClick={(event) => {
          if (!isPlainPrimaryClick(event)) return;
          if (onOpenProjectHome) {
            event.preventDefault();
            onOpenProjectHome(project.name, project.id);
          } else onRowClick(event);
        }}
      >
        <span className="truncate">{project.name}</span>
        {project.owner_id && (
          <span className="truncate text-ui-xs text-muted-foreground">
            {personName(project.owner_id)}
          </span>
        )}
        {!expanded && marker ? (
          <span className="ml-auto shrink-0 transition-opacity md:group-hover/header:opacity-0 md:group-has-[[data-header-controls]_:focus-visible]/header:opacity-0 md:group-has-[[data-state=open]]/header:opacity-0">
            <SessionStateBadge state={marker} inSidebar />
          </span>
        ) : (
          !temporary && (
            <UsersIcon
              aria-label="Shared project"
              className="ml-auto size-3.5 shrink-0 text-muted-foreground transition-opacity md:group-hover/header:opacity-0 md:group-has-[[data-header-controls]_:focus-visible]/header:opacity-0 md:group-has-[[data-state=open]]/header:opacity-0"
            />
          )
        )}
      </Link>
    );
    const header = (marker: SessionState | null) => (
      <div
        key={project.id}
        className="group/header relative mobile-app:grid mobile-app:grid-cols-[minmax(0,1fr)_auto] mobile-app:items-center mobile-app:gap-1"
      >
        {projectLink(marker)}
        <button
          type="button"
          aria-label={`${expanded ? "Collapse" : "Expand"} shared project ${project.name}`}
          aria-expanded={expanded}
          className="absolute top-1/2 left-2 z-10 flex size-4 -translate-y-1/2 items-center justify-center rounded outline-offset-2"
          onClick={onToggleCollapsed}
        >
          <FolderGlyph
            aria-hidden
            className="size-4 text-muted-foreground transition-opacity max-md:opacity-0 md:group-hover/header:opacity-0 md:group-focus-within/header:opacity-0"
          />
          <ChevronRightIcon
            aria-hidden
            className={cn(
              "absolute size-3.5 text-muted-foreground transition-[transform,opacity] md:opacity-0 md:group-hover/header:opacity-100 md:group-focus-within/header:opacity-100",
              expanded && "rotate-90",
            )}
          />
        </button>
        <div
          data-header-controls
          className="mobile-app:static mobile-app:translate-y-0 mobile-app:pr-1 mobile-app:pointer-events-auto -translate-y-1/2 absolute top-1/2 right-1 flex items-center gap-0.5"
        >
          {temporary && (
            <Tooltip>
              <TooltipTrigger asChild>
                <Badge
                  asChild
                  className="border-transparent bg-[var(--sidebar-active)] text-[var(--sidebar-active-foreground)]"
                >
                  <button
                    type="button"
                    onClick={(event) => {
                      event.preventDefault();
                      event.stopPropagation();
                      onOwnerFilterChange("all");
                    }}
                  >
                    Show shared
                  </button>
                </Badge>
              </TooltipTrigger>
              <TooltipContent>Show projects shared with me</TooltipContent>
            </Tooltip>
          )}
          <SharedProjectMenu projectName={project.name} projectId={project.id} />
        </div>
      </div>
    );

    return { ownerId: project.owner_id ?? null, header };
  }, [
    project.id,
    project.name,
    project.owner_id,
    temporary,
    expanded,
    homeActive,
    onOwnerFilterChange,
    onOpenProjectHome,
    onRowClick,
    onToggleCollapsed,
  ]);
  return (
    <ProjectFolder
      {...props}
      name={project.name}
      projectId={project.id}
      placeholder
      shared={shared}
      expanded={expanded}
      homeActive={homeActive}
      onRowClick={onRowClick}
      onToggleCollapsed={onToggleCollapsed}
    />
  );
}

// Timed like the file tree's row fade.
const SHOW_MORE_MOTION: KeyframeAnimationOptions = {
  duration: 180,
  easing: "cubic-bezier(0.4, 0, 0.2, 1)",
};

/** Ease a list open from `fromHeight` while its rows past `fromCount` fade in. */
function slideOpenAppendedRows(list: HTMLElement, fromHeight: number, fromCount: number) {
  if (typeof list.animate !== "function") return;
  if (window.matchMedia?.("(prefers-reduced-motion: reduce)").matches) return;
  const toHeight = list.offsetHeight;
  if (toHeight <= fromHeight) return;
  // Clip while it grows so the new rows don't paint over what follows.
  list.animate(
    [
      { height: `${fromHeight}px`, overflow: "hidden" },
      { height: `${toHeight}px`, overflow: "hidden" },
    ],
    SHOW_MORE_MOTION,
  );
  for (const row of Array.from(list.children).slice(fromCount)) {
    row.animate([{ opacity: 0 }, { opacity: 1 }], SHOW_MORE_MOTION);
  }
}

/**
 * A project folder's "Show more" row, aligned with the folder's session rows.
 * `marker` is the badge of the sessions it hides.
 */
function ProjectShowMoreRow({
  loading,
  marker,
  onShowMore,
}: {
  loading: boolean;
  marker: SessionState | null;
  onShowMore: () => unknown;
}) {
  return (
    <div className="pl-6">
      {/* aria-disabled, not disabled, so keyboard focus survives a page load. */}
      <button
        type="button"
        data-testid="project-show-more"
        aria-disabled={loading || undefined}
        onClick={() => {
          if (!loading) void onShowMore();
        }}
        className={cn(
          SIDEBAR_ROW,
          "relative flex w-full cursor-pointer items-center text-left text-muted-foreground transition-colors aria-disabled:cursor-default",
          SIDEBAR_HOVER_HIGHLIGHT,
        )}
      >
        {loading ? (
          <>
            <Loader2Icon aria-hidden className="size-3 animate-spin" />
            Loading…
          </>
        ) : (
          "Show more"
        )}
        {marker && !loading && (
          <span
            className={cn(
              "-translate-y-1/2 pointer-events-none absolute top-1/2 right-1 flex h-5 items-center",
              isDotMarker(marker) && SESSION_STATE_DOT_SLOT_CLASS,
            )}
          >
            <SessionStateBadge state={marker} inSidebar />
          </span>
        )}
      </button>
    </div>
  );
}

interface ConversationListProps {
  conversationsQuery: SidebarListQuery;
  // The scrollable ancestor, used as the infinite-scroll observer root.
  scrollContainerRef: RefObject<HTMLElement | null>;
  onRowClick: (e: MouseEvent<HTMLAnchorElement>) => void;
  searchQuery: string;
  /** Project selected on the new-session composer route, if any. */
  newSessionProjectName: string | null;
  /** Project whose home page is open, if any. */
  projectHomeName: string | null;
  /** Opens a project's home; when set, clicking a project row opens it instead of toggling. */
  onOpenProjectHome?: (projectName: string, projectId?: string) => void;
  onOpenCreatedLead: (name: string, created: CreatedProject) => void;
  activeTab: SidebarTab;
  onShowMine: () => void;
  ownerFilter: SidebarOwnerFilter;
  onOwnerFilterChange: (value: SidebarOwnerFilter) => void;
  onArchivedChange: (value: boolean) => void;
  /** Multi-user server; gates the "Shared" filter option. */
  multiUser: boolean;
  pinnedConversationIds: string[];
  // The server-authoritative pinned sessions, so a pinned session that sits
  // outside the loaded pagination window still renders in the Pinned section.
  pinnedConversations: Conversation[];
  // False against a server that can't store pins (they live in localStorage,
  // which has no order), so drag-to-reorder is off there.
  pinReorderEnabled: boolean;
  onTogglePinned: (conversationId: string) => void;
  onEnterSelectionMode: (scope: SelectionScope) => void;
  selectionMode: boolean;
  selectionScope: SelectionScope;
  selectedIds: Set<string>;
  onToggleSelected: (conversationId: string, shiftKey?: boolean) => void;
  onDeselectAll: () => void;
  onExitSelectionMode: () => void;
  getVisibleIdsRef: RefObject<() => string[]>;
}

const ignoreChatStore = () => () => {};

/**
 * The open conversation while it starts up — a send in flight or its terminal
 * launching, before the server reports `running` (the row's `isStartingUp`).
 * Disabled: null and no subscription.
 */
function useStartingConversationId(enabled: boolean): string | null {
  return useSyncExternalStore(enabled ? useChatStore.subscribe : ignoreChatStore, () => {
    if (!enabled) return null;
    const s = useChatStore.getState();
    return s.status === "streaming" || s.terminalPending ? s.conversationId : null;
  });
}

/** What the sidebar publishes for Next and Previous session while QuickPick is off. */
const NO_LISTED_SESSIONS: readonly string[] = [];

// Module-level so dnd-kit's useSensor/DndContext memoization holds: fresh
// option objects rebuild the activators and re-render every draggable row.
const KEYBOARD_SENSOR_OPTIONS: KeyboardSensorOptions = {
  coordinateGetter: sortableKeyboardCoordinates,
  keyboardCodes: { start: ["Space"], cancel: ["Escape"], end: ["Space"] },
};
const MOUSE_SENSOR_OPTIONS: MouseSensorOptions = { activationConstraint: { distance: 5 } };
// Always-measure so the transient "remove from project" zone (mounted at drag
// start) is registered as a drop target without a stale layout cache.
const DND_MEASURING: MeasuringConfiguration = {
  droppable: { strategy: MeasuringStrategy.Always },
};

function ConversationList({
  conversationsQuery,
  scrollContainerRef,
  onRowClick,
  searchQuery,
  newSessionProjectName,
  projectHomeName,
  onOpenProjectHome,
  onOpenCreatedLead,
  activeTab,
  onShowMine,
  ownerFilter,
  onOwnerFilterChange,
  onArchivedChange,
  multiUser,
  pinnedConversationIds,
  pinnedConversations,
  pinReorderEnabled,
  onTogglePinned,
  onEnterSelectionMode,
  selectionMode,
  selectionScope,
  selectedIds,
  onToggleSelected,
  onDeselectAll,
  onExitSelectionMode,
  getVisibleIdsRef,
}: ConversationListProps) {
  const grids = useGridSessions();
  const nestedDrafts = useNestedSessionDrafts();
  const draftQueryClient = useQueryClient();
  const serverInfo = useServerInfo();
  // Host metadata is shared by every row tooltip. Resolve it once at the list
  // owner so ordinary rows do not each create their own polling observer.
  const { data: hosts = EMPTY_HOSTS, isLoading: hostsLoading } = useHosts({ includeSandbox: true });
  const hostsById = useMemo(
    () => new Map(hosts.map((host) => [host.host_id, host] as const)),
    [hosts],
  );
  const defaultProjectHostId =
    hosts.find((host) => host.status === "online" && !host.sandbox_provider)?.host_id ?? null;
  // Grouping / ordering / show options from the filter menu, seeded from the
  // persisted per-device preference. With the release flag off the sidebar
  // keeps its default layout and ignores any stored choice.
  const groupingUi = isFeatureEnabled(serverInfo, "sidebar_grouping_ui");
  const {
    view,
    updateView: saveView,
    sortBy,
    customOrder,
    loadedRows,
    sharedActive,
    splitShared,
    viewerId,
    resolvedViewerId,
  } = useSidebarData();
  const updateView = useStableCallback((patch: Partial<SidebarViewPreferences>) => {
    // Regrouping swaps which sections (and selection scopes) exist, so leave
    // selection the way an Owner switch does.
    if (patch.grouping !== undefined && patch.grouping !== view.grouping && selectionMode) {
      onExitSelectionMode();
    }
    // Custom restores its saved positions, or starts from the order on screen.
    const custom =
      patch.ordering === "custom" && !view.custom
        ? startCustomOrder(sidebarBaseOrdering(view), orderingRows(), activeOverride, frozenKeys)
        : undefined;
    saveView(custom ? { ...patch, custom } : patch);
  });
  // The filter menu's choices, which ⌘K offers as settings running the menu's handlers.
  const viewChoices = useMemo(
    () =>
      sidebarViewChoices({
        filter: ownerFilter,
        multiUser,
        archived: activeTab === "archived",
        onArchivedChange,
        view: groupingUi ? view : null,
        onFilterChange: onOwnerFilterChange,
        onViewChange: updateView,
      }),
    [
      ownerFilter,
      activeTab,
      multiUser,
      groupingUi,
      view,
      onOwnerFilterChange,
      onArchivedChange,
      updateView,
    ],
  );
  const viewCommands = useMemo(() => sidebarViewCommands(viewChoices), [viewChoices]);
  useQuickPickPaletteCommands("sidebar-view", "Session list", viewCommands);
  const grouped = view.grouping !== "default";
  const harnessLabels = useHarnessLabels(view.grouping === "harness");
  const harnessLabel = useCallback(
    (c: Conversation) =>
      nativeCodingAgentForSession(c)?.displayName ??
      harnessLabels[c.harness ?? ""] ??
      (c.harness || "Unknown harness"),
    [harnessLabels],
  );
  // Status buckets read the unread mirror and the drafts store; only a status
  // view subscribes, so other views don't re-render the list on those writes.
  const statusView = view.grouping === "status";
  const unseenTick = useUnseenTick(statusView);
  const draftIds = useSessionDraftIds(statusView);
  const startingId = useStartingConversationId(statusView);
  const mutedProjects = useMutedProjects();
  const { conversationId: activeId } = useParams<{ conversationId: string }>();
  const rebasePath = useRebasePath();
  // Resolve the active conversation's top-level root once here (rows get a plain
  // `isActive` prop, not their own query). Falls back to the raw id while the
  // parent walk loads — a top-level session resolves to itself.
  const activeRootSessionId = useActiveRootSessionId(activeId ?? null);
  const resolvedActiveId = activeRootSessionId ?? activeId ?? null;
  // All loaded conversations from the single paginated list (for the flat
  // session list; pinned rows are merged in from the server pinned query).
  const pagedConversations = useMemo(
    () => conversationsQuery.data?.pages.flatMap((page) => page.data) ?? [],
    [conversationsQuery.data],
  );
  // Always list the open session (archived, or older than the loaded pages) from
  // its own row until a list page carries it. Wait for the first page, or the row
  // sits alone at the top, then moves down without being scrolled into view.
  const openSessionMissing =
    activeRootSessionId !== null &&
    !conversationsQuery.isLoading &&
    !pagedConversations.some((c) => c.id === activeRootSessionId) &&
    !pinnedConversations.some((c) => c.id === activeRootSessionId);
  const openSessionRow = useOpenSessionRow(openSessionMissing ? activeRootSessionId : null);
  const missingDraftRows = [
    ...new Set(
      nestedDrafts.flatMap((draft) => [
        draft.source.id,
        draft.source.family?.representative_id,
        ...(draft.created ? [draft.id] : []),
      ]),
    ),
  ].filter(
    (id): id is string =>
      !!id &&
      ![...pagedConversations, ...pinnedConversations, ...loadedRows].some(
        (row) => row.id === id && row.family,
      ),
  );
  const draftBackfills = useQueries({
    queries: missingDraftRows.map((id) => ({
      queryKey: ["conversation-backfill", id],
      queryFn: () => fetchConversationById(id, draftQueryClient),
      staleTime: 30_000,
      retry: 2,
    })),
    combine: (queries) =>
      queries.flatMap((query, index) =>
        query.isSuccess ? [{ id: missingDraftRows[index], row: query.data }] : [],
      ),
  });
  const draftRows = useMemo(
    () =>
      draftBackfills.flatMap(({ id, row }) =>
        row && row.id === id && (row.owner || isOwnerLevel(row.permission_level)) ? [row] : [],
      ),
    [draftBackfills],
  );
  const authoritativeRows = useMemo(() => {
    const listRows = dedupeConversationsById([
      ...pagedConversations,
      ...pinnedConversations,
      ...(openSessionRow ? [openSessionRow] : []),
    ]);
    return dedupeConversationsById([
      ...listRows.map((row) =>
        row.family
          ? row
          : (draftRows.find((detail) => detail.id === row.id && detail.family) ?? row),
      ),
      ...draftRows,
    ]);
  }, [pagedConversations, pinnedConversations, openSessionRow, draftRows]);
  const unavailableDraftRows = useMemo(
    () =>
      new Set([
        ...draftBackfills.flatMap(({ id, row }) =>
          !row || row.archived || (!row.owner && !isOwnerLevel(row.permission_level)) ? [id] : [],
        ),
        ...authoritativeRows.filter((row) => row.archived).map((row) => row.id),
      ]),
    [draftBackfills, authoritativeRows],
  );
  const allConversations = useMemo(
    () => withNestedSessionDrafts(authoritativeRows, nestedDrafts, unavailableDraftRows),
    [authoritativeRows, nestedDrafts, unavailableDraftRows],
  );
  const [storedCollapsedFamilies, setCollapsedFamilies] = useState<Set<string>>(
    () => new Set(readStoredStringList(COLLAPSED_SESSION_FAMILIES_STORAGE_KEY)),
  );
  useEffect(() => {
    writeStoredStringList(
      COLLAPSED_SESSION_FAMILIES_STORAGE_KEY,
      [...storedCollapsedFamilies].slice(-MAX_STORED_COLLAPSED_SESSION_FAMILIES),
    );
  }, [storedCollapsedFamilies]);
  // Automation families default to collapsed, so this set holds the expanded ones.
  const [expandedAutomationFamilies, setExpandedAutomationFamilies] = useState<Set<string>>(
    () => new Set(readStoredStringList(EXPANDED_AUTOMATION_FAMILIES_STORAGE_KEY)),
  );
  useEffect(() => {
    writeStoredStringList(
      EXPANDED_AUTOMATION_FAMILIES_STORAGE_KEY,
      [...expandedAutomationFamilies].slice(-MAX_STORED_COLLAPSED_SESSION_FAMILIES),
    );
  }, [expandedAutomationFamilies]);
  const automationFamilyIds = useMemo(
    () =>
      new Set(
        allConversations.flatMap((row) =>
          row.family && automationRunTaskId(row) !== null ? [row.family.id] : [],
        ),
      ),
    [allConversations],
  );
  const toggleFamily = useCallback(
    (familyId: string) => {
      if (automationFamilyIds.has(familyId)) {
        setExpandedAutomationFamilies((previous) => {
          const next = new Set(previous);
          if (next.has(familyId)) next.delete(familyId);
          else next.add(familyId);
          return next;
        });
        return;
      }
      setCollapsedFamilies((previous) => {
        const next = new Set(previous);
        if (next.has(familyId)) next.delete(familyId);
        else next.add(familyId);
        return next;
      });
    },
    [automationFamilyIds],
  );
  // Opening a nested agent of an automation family expands it, so the open row stays listed.
  const openRow = allConversations.find((row) => row.id === activeId);
  const openAutomationFamilyId =
    openRow?.family && isIndentedSibling(openRow) && automationFamilyIds.has(openRow.family.id)
      ? openRow.family.id
      : null;
  useEffect(() => {
    if (openAutomationFamilyId === null) return;
    setExpandedAutomationFamilies((previous) =>
      previous.has(openAutomationFamilyId)
        ? previous
        : new Set(previous).add(openAutomationFamilyId),
    );
  }, [openAutomationFamilyId]);
  // Row-invariant values resolved once here and shared with rows via context
  // (see IsMobileContext etc.), so each row doesn't run its own copy.
  const isMobile = useIsMobileViewport();
  // Phones hide the session title, so they keep nested agents in the sidebar.
  const nestedAgentsInTitle = useNestedAgentsPlacement() === "title" && !isMobile;
  const collapsedFamilies: CollapsedSessionFamilies = useMemo(
    () =>
      nestedAgentsInTitle
        ? EVERY_SESSION_FAMILY_COLLAPSED
        : {
            has: (familyId: string) =>
              automationFamilyIds.has(familyId)
                ? !expandedAutomationFamilies.has(familyId)
                : storedCollapsedFamilies.has(familyId),
          },
    [nestedAgentsInTitle, automationFamilyIds, expandedAutomationFamilies, storedCollapsedFamilies],
  );
  useEffect(() => {
    const knownRows = [
      ...pagedConversations,
      ...pinnedConversations,
      ...(openSessionRow ? [openSessionRow] : []),
      ...loadedRows,
    ];
    for (const draft of nestedDrafts) {
      if (
        unavailableDraftRows.has(draft.id) ||
        (!draft.creating && unavailableDraftRows.has(draft.source.id)) ||
        (draft.created && knownRows.some((row) => row.id === draft.id && row.family))
      ) {
        removeNestedSessionDraft(draftQueryClient, draft.key);
      }
    }
  }, [
    nestedDrafts,
    pagedConversations,
    pinnedConversations,
    openSessionRow,
    loadedRows,
    unavailableDraftRows,
    draftQueryClient,
  ]);
  const groupOrder = useMemo<readonly string[]>(
    () =>
      view.grouping === "harness"
        ? [...new Set(allConversations.map(harnessLabel))].sort((a, b) => a.localeCompare(b))
        : view.grouping === "status"
          ? STATUS_BUCKETS
          : DATE_BUCKETS.map((bucket) => `${GROUPING_LABELS[view.grouping]} ${bucket}`),
    [view.grouping, allConversations, harnessLabel],
  );
  const workingIds = useSidebarWorkingIds(allConversations, startingId, statusView);

  // First-class project folders for grouping sessions.
  const { data: projects = EMPTY_PROJECTS } = useProjects();
  const projectOrder = useProjectOrder();
  const saveOrder = useSaveProjectOrder();
  const [draggedProject, setDraggedProject] = useState<string | null>(null);
  const dragOrigin = useRef<{ left: number; top: number; width: number } | undefined>(undefined);
  const [overProject, setOverProject] = useState<string | null>(null);
  const [overPin, setOverPin] = useState<string | null>(null);
  const [pinBelow, setPinBelow] = useState(false);
  const { mutateAsync: pinAt } = useTogglePinnedConversation();
  // Pin writes don't overlap (the hooks refuse one while another saves), so the
  // pinned rows stop taking drops until the current write settles.
  const pinWriting = useIsMutating({ mutationKey: PIN_WRITE_MUTATION_KEY }) > 0;
  const { mutate: reorderPins } = useReorderPinnedConversations();
  const moveProject = (name: string, destination: ProjectMoveDestination) => {
    if (saveOrder.isPending) return;
    const from = projects.findIndex((p) => p.name === name);
    const to =
      destination === "top"
        ? 0
        : destination === "bottom"
          ? projects.length - 1
          : destination === "up"
            ? from - 1
            : from + 1;
    if (from < 0 || to < 0 || to >= projects.length || from === to) return;
    saveOrder.mutate(arrayMove(projects, from, to));
  };

  // id → name for the rows' project_id lookup, built once here and shared via
  // context so a row doesn't subscribe to useProjects() itself.
  const projectNamesById = useMemo(() => {
    const map = new Map<string, string>();
    for (const p of projects) {
      if (p.id !== null) map.set(p.id, p.name);
    }
    return map;
  }, [projects]);

  // id → emoji icon for rows that want to show the real project glyph (e.g. the
  // pinned flyout); built alongside the names map and shared the same way.
  const projectIconsById = useMemo(() => {
    const map = new Map<string, string>();
    for (const p of projects) {
      if (p.id !== null && p.icon) map.set(p.id, p.icon);
    }
    return map;
  }, [projects]);

  const [optimisticActiveId, setOptimisticActiveId] = useState<string | null>(null);
  useEffect(() => setOptimisticActiveId(null), [activeId]);
  const activateRow = useStableCallback(
    (id: string, event: MouseEvent<HTMLAnchorElement>, href: string) => {
      if (!isPlainPrimaryClick(event)) return;
      setOptimisticActiveId(id);
      if (href === `/c/${id}`) switchSessionBeforeNavigate(id, rebasePath);
    },
  );
  const displayedActiveId = optimisticActiveId ?? resolvedActiveId;
  // Freeze the open chat's sort key until you navigate away, so sending doesn't reorder it.
  const [activeOverride, setActiveOverride] = useState<ActiveChatOverride | null>(null);
  useEffect(() => {
    setActiveOverride((prev) => computeNextActiveOverride(activeId, allConversations, prev));
  }, [activeId, allConversations]);

  // While the pointer is inside the list OR a rename edit is open, pin every
  // row's sort key so background updated_at bumps can't reorder rows under
  // the cursor / around the edit input — a row sliding into place
  // mid-interaction receives the click / right-click and the rename it
  // triggers, hitting a session the user never aimed at; a reorder during an
  // edit can move (and blur) the input, committing a half-typed title. The
  // map accumulates keys lazily inside sortConversations (a render-time ref
  // write) and is cleared once neither hold is active, when the order snaps
  // back to reality.
  const frozenKeysRef = useRef<Map<string, number>>(new Map());
  // Status buckets freeze the same way, so a turn finishing under the cursor
  // doesn't move its row to another group.
  const frozenStatusRef = useRef<Map<string, StatusBucket>>(new Map());
  const [pointerInside, setPointerInside] = useState(false);
  const [editingIds, setEditingIds] = useState<ReadonlySet<string>>(() => new Set());
  const reportRowEditing = useCallback((id: string, editing: boolean) => {
    setEditingIds((prev) => {
      if (prev.has(id) === editing) return prev;
      const next = new Set(prev);
      if (editing) next.add(id);
      else next.delete(id);
      return next;
    });
  }, []);
  const orderFrozen = pointerInside || editingIds.size > 0;
  const frozenKeys = orderFrozen ? frozenKeysRef.current : null;
  const frozenStatus = orderFrozen ? frozenStatusRef.current : null;
  useEffect(() => {
    if (orderFrozen) return;
    frozenKeysRef.current.clear();
    frozenStatusRef.current.clear();
  }, [orderFrozen]);

  // Rows a Custom order places: the list on screen plus the provider's pins and folders.
  const orderingRows = () =>
    dedupeConversationsById([...allConversations, ...loadedRows]).filter((row) => !row.provisional);
  // A move from Created/Updated starts Custom from the order on screen.
  const reorderSessions = useStableCallback((fromId: string, toId: string) => {
    const rows = orderingRows();
    const order =
      (view.ordering === "custom" && view.custom) ||
      startCustomOrder(sidebarBaseOrdering(view), rows, activeOverride, frozenKeys);
    const custom = moveCustomOrder(order, rows, fromId, toId, activeOverride, frozenKeys);
    if (custom) saveView({ ordering: "custom", custom });
  });
  const reorderable = groupingUi && !selectionMode;
  // Other users' automation runs join the default automation folder. My sessions
  // takes them from the shared rows already loaded, so none show when those aren't.
  const includeSharedRuns = activeTab !== "mine" || sharedActive;
  const mineSharedRuns = useMemo(
    () =>
      activeTab === "mine" && includeSharedRuns
        ? loadedRows.filter((c) => isSharedAutomationRun(c, viewerId))
        : EMPTY_CONVERSATIONS,
    [activeTab, includeSharedRuns, loadedRows, viewerId],
  );

  // Build sections: Pinned and Archived are peeled off; the rest splits into
  // the viewer's own sessions (Chats) and ones shared with them. Archived
  // sessions render in their own group at the bottom (below "Shared with
  // me"); a pinned-then-archived session shows under Archived, not Pinned.
  const pinnedSet = useMemo(() => new Set(pinnedConversationIds), [pinnedConversationIds]);
  const mergedRows = useMemo(() => {
    // Merge the server pinned set in, so a pinned session outside the loaded
    // paginated window still renders. Dedupe by id: a pinned session is usually
    // also present in the paginated list, and merging both would render it twice.
    return dedupeConversationsById([...allConversations, ...pinnedConversations]);
  }, [allConversations, pinnedConversations]);
  const allWithPinned = useSidebarTeamSessions(mergedRows, viewerId);
  const loadedSections = useMemo(() => {
    const notArchived = allWithPinned.filter((c) => c.archived !== true);
    // An archived open session lists on the live views too, wherever its row
    // came from; Pinned and project folders keep showing only live sessions.
    const listed = allWithPinned.filter((c) => c.archived !== true || c.id === activeRootSessionId);
    // The filter picks the slice; the Pinned / Projects / Sessions structure is
    // then built from it, so every filter reuses the same layout.
    const tabScoped =
      activeTab === "archived"
        ? allWithPinned.filter(
            (c) =>
              c.archived === true &&
              (ownerFilter === "all" || sessionVisibility(c, viewerId) === ownerFilter),
          )
        : activeTab === "shared"
          ? listed.filter((c) => !isOwnedByViewer(c, viewerId))
          : activeTab === "mine"
            ? listed.filter((c) => isOwnedByViewer(c, viewerId))
            : listed;

    // Pinned takes precedence over Project: pinning a session moves it OUT of
    // its project into the flat global Pinned section (no nested pins). Ordered
    // by the `omnigent.pinned` label value (pin time, or a dragged position;
    // newest pin at the bottom), NOT by `updated_at`, so a
    // pinned session holds its slot when a new message bumps its `updated_at`.
    // A family's members still follow the selected ordering.
    // Pins are ownership-agnostic, so the Pinned section always shows every
    // non-archived pin regardless of the My/Shared/All/Archived filter — it's
    // scoped to notArchived (not tabScoped), so an owned pin stays visible on
    // the Shared tab, a shared pin stays visible on My sessions, and the pins
    // don't vanish on the Archived tab either. (An archived session is never
    // pinned into the live sections — hence notArchived, not allWithPinned.)
    const pinnedRows = notArchived.filter((c) => isSessionPinned(c, pinnedSet));
    const pinned = orderSessionFamilies(
      orderByPinnedTimestamp(pinnedRows),
      undefined,
      sortConversations(pinnedRows, activeOverride, frozenKeys, sortBy, customOrder),
    );
    const pinnedIdSet = new Set(pinned.map((c) => c.id));

    // Folders use live members on All / My and archives on Archived. Filing is
    // owner-only, so Shared and grouped views omit folders; pins precede them.
    // My sessions' own rows hold no shared runs, so they come from the loaded rows.
    const folderCandidates =
      activeTab === "archived"
        ? tabScoped
        : dedupeConversationsById([...notArchived, ...mineSharedRuns]);
    const sharedRunsToFile =
      includeSharedRuns &&
      folderCandidates.some((c) => isSharedAutomationRun(c, viewerId) && !pinnedIdSet.has(c.id));
    const folders =
      grouped || ownerFilter === "shared"
        ? []
        : withAutomationFolder(
            projects,
            sharedRunsToFile,
            projectOrder.data?.sort_mode === "manual",
          );
    const filedIds = new Set<string>();
    const projectGroups: {
      id: string | null;
      name: string;
      icon?: string | null;
      /** Shown for shared automation runs; the viewer has no such project yet. */
      placeholder: boolean;
      conversations: Conversation[];
    }[] = folders.map((folder) => {
      const { id, name } = folder;
      // Folders contain sessions filed by id and owned by the viewer.
      const inProject = folderCandidates.filter(
        (c) =>
          sessionInSidebarFolder(c, { id, name }, viewerId, includeSharedRuns) &&
          !pinnedIdSet.has(c.id),
      );
      inProject.forEach((c) => filedIds.add(c.id));
      return {
        id,
        name,
        icon: "placeholder" in folder ? null : folder.icon,
        placeholder: "placeholder" in folder,
        conversations: orderSessionFamilies(
          sortConversations(inProject, activeOverride, frozenKeys, sortBy, customOrder),
        ),
      };
    });
    // NOTE: empty projects are intentionally NOT filtered out. A project comes
    // from the server project list (useProjects), so it can have zero *loaded*
    // conversations — either genuinely empty or because its chats live on an
    // unloaded page. We render it as a folder with a "No sessions" placeholder
    // rather than hiding it (matches the target sidebar layout).

    // The remainder — not pinned, not filed — splits into Shared (other owners')
    // and Sessions (the viewer's own).
    const allOrdered = sortConversations(
      tabScoped.filter((c) => !pinnedIdSet.has(c.id) && !filedIds.has(c.id)),
      activeOverride,
      frozenKeys,
      sortBy,
      customOrder,
    );
    const statusOf = (c: Conversation): StatusBucket => {
      const frozen = frozenStatus?.get(c.id);
      if (frozen) return frozen;
      const unseen = showsUnreadFor(c, isConversationUnseen(c.id, c.updated_at, c.status));
      const bucket = statusBucket(c, unseen, hasSessionDraft(c.id));
      const live =
        bucket !== "Needs attention" && (c.id === startingId || workingIds.has(c.id))
          ? "Working"
          : bucket;
      frozenStatus?.set(c.id, live);
      return live;
    };
    // Grouped views fold Shared into the groups too, so the first group takes
    // the Projects header's place.
    const shared = splitShared ? allOrdered.filter((c) => !isOwnedByViewer(c, viewerId)) : [];
    const ordered = splitShared
      ? allOrdered.filter((c) => isOwnedByViewer(c, viewerId))
      : allOrdered;
    if (!grouped)
      return {
        pinned,
        shared,
        sessions: orderSessionFamilies(ordered),
        projectGroups,
        groupTitles: null,
      };
    // Buckets use render-time "now", so a day rollover shows on the next list update.
    const now = new Date();
    const groupTitles = new Map<string, string>(
      ordered.map((c) => [
        c.id,
        view.grouping === "status"
          ? statusOf(c)
          : view.grouping === "harness"
            ? harnessLabel(c)
            : `${GROUPING_LABELS[view.grouping]} ${dateBucket(
                view.grouping === "created"
                  ? c.created_at
                  : (frozenKeys?.get(c.id) ??
                      (activeOverride?.id === c.id ? activeOverride.updatedAt : c.updated_at)),
                now,
              )}`,
      ]),
    );
    const familyGroups = new Map<string, string>();
    const familyRows = sessionFamilyGroups(ordered);
    for (const row of ordered) {
      if (!row.family) continue;
      const representative = familyRows.get(row.family.id)?.[0];
      const group = groupTitles.get(
        (view.grouping === "created" || view.grouping === "harness") && representative
          ? representative.id
          : row.id,
      );
      const previous = familyGroups.get(row.family.id);
      if (
        group &&
        (!previous ||
          (view.grouping === "status" && groupOrder.indexOf(group) < groupOrder.indexOf(previous)))
      ) {
        familyGroups.set(row.family.id, group);
      }
    }
    for (const row of ordered) {
      const group = row.family ? familyGroups.get(row.family.id) : undefined;
      if (group) groupTitles.set(row.id, group);
    }
    const sessions = groupConversations(ordered, (c) => groupTitles.get(c.id), groupOrder).flatMap(
      (g) => orderSessionFamilies(g.conversations),
    );
    return { pinned, shared, sessions, projectGroups, groupTitles };
    // `unseenTick` / `draftIds` / `mutedProjects` aren't read here: they version the stores
    // status buckets read.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    allWithPinned,
    activeRootSessionId,
    pinnedSet,
    activeOverride,
    frozenKeys,
    frozenStatus,
    projects,
    projectOrder.data?.sort_mode,
    activeTab,
    ownerFilter,
    includeSharedRuns,
    mineSharedRuns,
    viewerId,
    splitShared,
    grouped,
    groupOrder,
    harnessLabel,
    view.grouping,
    sortBy,
    customOrder,
    unseenTick,
    draftIds,
    mutedProjects,
    startingId,
    workingIds,
  ]);

  const config = useContext(SidebarConfigContext);
  // Read here, not in ProjectFolder: in React 18, a store change whose render also
  // resets state (the folder's page window) leaves the next change unnoticed.
  const projectFolderCollapse = useProjectFolderCollapse();
  const projectFolderPageSize = useProjectFolderPageSize();
  // Shared renders above Sessions, so the display window pages through both in that order.
  const listRows = useMemo(
    () => [...loadedSections.shared, ...loadedSections.sessions],
    [loadedSections.shared, loadedSections.sessions],
  );
  const displayPagination = useSidebarDisplayPagination(
    listRows,
    JSON.stringify([activeTab, searchQuery, view.grouping, sortBy]),
    activeTab === "shared"
      ? (config.sharedDisplayPageSize ?? config.displayPageSize)
      : config.displayPageSize,
    conversationsQuery.hasNextPage,
    conversationsQuery.fetchNextPage,
    listRows.findIndex((c) => c.id === resolvedActiveId),
    undefined,
    undefined,
    continuesSessionFamily,
  );
  const sections = useMemo(() => {
    const sharedCount = Math.min(loadedSections.shared.length, displayPagination.rows.length);
    return {
      ...loadedSections,
      shared: displayPagination.rows.slice(0, sharedCount),
      sessions: displayPagination.rows.slice(sharedCount),
    };
  }, [loadedSections, displayPagination.rows]);
  // The paginated Sessions rows split into titled groups; null keeps the single
  // "Sessions" section (default/date grouping with nothing to group).
  const sessionGroups = useMemo(() => {
    const titles = loadedSections.groupTitles;
    if (!titles || (sections.sessions.length === 0 && !statusView)) return null;
    return groupConversations(
      sections.sessions,
      (c) => titles.get(c.id),
      groupOrder,
      statusView ? "Working" : undefined,
    );
  }, [loadedSections.groupTitles, sections.sessions, groupOrder, statusView]);

  // Scope-active flags: which section owns the current selection UI (checkboxes
  // + bulk-action bar). Only one is true at a time unless the selection is unified.
  const sessionsSelecting = selectionMode && selectionScope === "sessions";
  // With sidebar_grouping_ui on, the default grouping's one "Select sessions" (on
  // the Projects header) selects project folders, Shared and Sessions together.
  // The Shared filter hides Projects, so its list owns selection alone.
  const unifiedSelection = groupingUi && !grouped && activeTab !== "shared";
  const projectsSelecting =
    selectionMode && (selectionScope === "projects" || (unifiedSelection && sessionsSelecting));

  // Collapsed section titles — persisted like pins so the preference
  // survives reloads. Lifted here (not per-section state) because the
  // baseline group's "Recent" title comes and goes with its siblings.
  const [collapsedSections, setCollapsedSections] = useState<string[]>(
    readCollapsedSidebarSections,
  );
  const toggleSectionCollapsed = useCallback((sectionTitle: string) => {
    setCollapsedSections((prev) => {
      const next = prev.includes(sectionTitle)
        ? prev.filter((t) => t !== sectionTitle)
        : [...prev, sectionTitle];
      writeCollapsedSidebarSections(next);
      return next;
    });
  }, []);

  // Auto-expand the Pinned section when a session is newly pinned, so a
  // freshly-pinned chat can't hide inside a collapsed group. Only reacts to
  // pins being *added* — unpinning or reordering leaves the collapsed
  // preference alone.
  const prevPinnedIds = useRef(pinnedConversationIds);
  useEffect(() => {
    const prev = new Set(prevPinnedIds.current);
    const wasPinned = pinnedConversationIds.some((id) => !prev.has(id));
    prevPinnedIds.current = pinnedConversationIds;
    if (wasPinned) {
      setCollapsedSections((prevCollapsed) => {
        if (!prevCollapsed.includes("Pinned")) return prevCollapsed;
        const next = prevCollapsed.filter((t) => t !== "Pinned");
        writeCollapsedSidebarSections(next);
        return next;
      });
    }
  }, [pinnedConversationIds]);

  // When a search query appears, auto-expand all sections so results
  // in collapsed groups are visible. The user can still manually collapse
  // sections while searching. When the search is cleared, restore the
  // persisted collapsed state.
  const prevSearchQuery = useRef(searchQuery);
  const [searchCollapsedSections, setSearchCollapsedSections] = useState<string[]>([]);
  useEffect(() => {
    const wasEmpty = !prevSearchQuery.current;
    const isNonEmpty = !!searchQuery;
    prevSearchQuery.current = searchQuery;
    if (wasEmpty && isNonEmpty) {
      setSearchCollapsedSections([]);
    }
  }, [searchQuery]);
  const effectiveCollapsedSections = searchQuery ? searchCollapsedSections : collapsedSections;
  const effectiveToggleSectionCollapsed = searchQuery
    ? (sectionTitle: string) => {
        setSearchCollapsedSections((prev) =>
          prev.includes(sectionTitle)
            ? prev.filter((t) => t !== sectionTitle)
            : [...prev, sectionTitle],
        );
      }
    : toggleSectionCollapsed;

  // Project folders default to COLLAPSED, so we track the inverse — names the
  // user has expanded — persisted across reloads. A project shows its rows only
  // while its name is in this set.
  const [expandedProjects, setExpandedProjects] = useState<string[]>(readExpandedProjectSections);
  const toggleProjectExpanded = useCallback((projectName: string) => {
    setExpandedProjects((prev) => {
      const next = prev.includes(projectName)
        ? prev.filter((n) => n !== projectName)
        : [...prev, projectName];
      writeExpandedProjectSections(next);
      return next;
    });
  }, []);
  // Expand a project (idempotent). Called right after a session is filed into
  // one, so the freshly populated folder — especially a brand-new project —
  // opens to reveal the session instead of appearing collapsed.
  const expandProject = useCallback((projectName: string) => {
    setExpandedProjects((prev) => {
      if (prev.includes(projectName)) return prev;
      const next = [...prev, projectName];
      writeExpandedProjectSections(next);
      return next;
    });
  }, []);
  const openCreatedProject = useCallback(
    (projectName: string, created: CreatedProject) => {
      expandProject(projectName);
      if (created.factory) onOpenCreatedLead(projectName, created);
    },
    [expandProject, onOpenCreatedLead],
  );
  // Expansion is keyed by name, so carry it over a rename; otherwise the
  // renamed folder reopens collapsed, listing only the open session.
  const renameExpandedProject = useCallback((oldName: string, newName: string) => {
    setExpandedProjects((prev) => {
      if (!prev.includes(oldName)) return prev;
      const next = [...prev.filter((n) => n !== oldName && n !== newName), newName];
      writeExpandedProjectSections(next);
      return next;
    });
  }, []);
  // The project home is addressed by name, so follow its project to the new name,
  // keeping the query (an open session panel).
  const navigate = useNavigate();
  const location = useLocation();
  const projectHomeId = new URLSearchParams(location.search).get(PROJECT_ID_PARAM);
  // The open board's row: its name matches, and so does the URL's project id when present.
  const projectHomeRowActive = (project: { name: string; id?: string | null }) =>
    projectHomeName === project.name && (projectHomeId === null || projectHomeId === project.id);
  // By name alone the board opens the viewer's own namesake first, else the one shared
  // project it finds. This observer never fetches; it shares the board's options so a
  // refetch it happens to drive runs the real lookup, without retries.
  const sharedProjectLookup = useQuery({
    ...sharedProjectLookupOptions(projectHomeName ?? ""),
    enabled: false,
  });
  // Observe page data without fetching another session or project list.
  const openSession = useQuery({
    ...sessionQueryOptions(activeId ?? null),
    enabled: false,
  });
  const openSessionProjectRow = allConversations.find((row) => row.id === activeId);
  const openSessionProjectId = openSessionProjectRow
    ? openSessionProjectRow.project_id
    : openSession.data?.projectId;
  const openSessionIsLead =
    openSession.data?.id === activeId &&
    openSession.data?.parentSessionId == null &&
    apiRoleId(openSession.data?.labels?.["omnigent.project_identity_id"] ?? "") ===
      LEAD_IDENTITY_ID &&
    openSessionProjectId === openSession.data?.projectId;
  const openProjectId =
    projectHomeName !== null
      ? (projectHomeId ??
        (projects.some((project) => project.name === projectHomeName)
          ? null
          : resolvedSharedProjectId(sharedProjectLookup)))
      : openSessionIsLead
        ? openSessionProjectId
        : null;
  const openProject = useQuery({
    queryKey: projectByIdKey(openProjectId),
    queryFn: () => getProject(openProjectId!),
    enabled: false,
    staleTime: 30_000,
    retry: false,
  });
  const projectsSectionCollapsed = effectiveCollapsedSections.includes("Projects");
  // All refreshes on opening Projects. Others keeps its existing background refresh.
  const allProjectsVisible = ownerFilter === "all" && !grouped && !projectsSectionCollapsed;
  const sharedProjects = useSidebarSharedProjects(
    multiUser && (ownerFilter === "shared" || allProjectsVisible) ? ownerFilter : null,
  );
  const temporarySharedProject =
    multiUser &&
    ownerFilter === "mine" &&
    !openProject.error &&
    openProject.data?.id === openProjectId &&
    openProject.data?.shared === true
      ? openProject.data
      : null;
  const visibleSharedProjects = useMemo(
    () => (temporarySharedProject ? [temporarySharedProject] : sharedProjects.projects),
    [temporarySharedProject, sharedProjects.projects],
  );
  // An id in the URL names the shared project even under a stale name.
  const sharedProjectHomeActive = (project: { name: string; id: string }) =>
    projectHomeName !== null &&
    (projectHomeId !== null
      ? projectHomeId === project.id
      : projectHomeName === project.name &&
        !projects.some((owned) => owned.name === project.name) &&
        resolvedSharedProjectId(sharedProjectLookup) === project.id);
  const handleProjectRenamed = useStableCallback(
    (oldName: string, newName: string, projectId?: string | null) => {
      renameExpandedProject(oldName, newName);
      if (projectHomeName !== oldName || (projectHomeId !== null && projectHomeId !== projectId))
        return;
      navigate({ pathname: projectHomePath(newName), search: location.search }, { replace: true });
    },
  );
  // A rename from ⌘K carries the expansion over too, once.
  const quickPickRenames = useQuickPickPaletteEnabled();
  const hostRename = useProjectActionStore((state) => state.lastRename);
  useEffect(() => {
    if (!quickPickRenames || !hostRename) return;
    renameExpandedProject(hostRename.oldName, hostRename.newName);
    consumeProjectRename(hostRename.key);
  }, [quickPickRenames, hostRename, renameExpandedProject]);

  const revealedDrafts = useRef(new Set<string>());
  useEffect(() => {
    if (nestedDrafts.length === 0) revealedDrafts.current.clear();
    for (const draft of nestedDrafts) {
      if (revealedDrafts.current.has(draft.key)) continue;
      const source = allConversations.find((row) => row.id === draft.source.id) ?? draft.source;
      const pinned = isSessionPinned(source, pinnedSet);
      const projectName = projects.find((project) => project.id === source.project_id)?.name;
      if (source.project_id && !projectName) continue;
      revealedDrafts.current.add(draft.key);
      setCollapsedFamilies(
        (previous) => new Set([...previous].filter((id) => id !== source.family?.id)),
      );
      if (!pinned && !grouped && projectName) expandProject(projectName);
      const section = pinned
        ? "Pinned"
        : (loadedSections.groupTitles?.get(source.id) ?? "Sessions");
      setCollapsedSections((previous) => {
        if (!previous.includes(section)) return previous;
        const next = previous.filter((title) => title !== section);
        writeCollapsedSidebarSections(next);
        return next;
      });
    }
  }, [
    nestedDrafts,
    allConversations,
    pinnedSet,
    projects,
    grouped,
    expandProject,
    loadedSections.groupTitles,
  ]);

  // ── Drag-and-drop: file sessions into / out of projects ────────────────────
  // A session row can be dragged onto a project folder (file it there), onto the
  // "Chats" list / a fallback strip (unfile it), or onto "Pinned" (pin it, which
  // floats it out of its project). "Shared with me" is deliberately not a drop
  // target — you can't file sessions there. The kebab "Move session" menu + the
  // pin button remain the keyboard-accessible session actions.
  const moveToProject = useMoveToProject();
  const moveToNest = useMoveToNest();
  const nestMovesSupported = serverInfo !== "loading" && serverInfo.session_nest_moves === true;
  const moveNest = useStableCallback((id: string, destination: Conversation | null) => {
    if (moveToNest.isPending) return;
    if (destination?.family) {
      setCollapsedFamilies(
        (previous) => new Set([...previous].filter((key) => key !== destination.family!.id)),
      );
      const project = projects.find((p) => p.id === destination.project_id)?.name;
      if (project) expandProject(project);
    }
    moveToNest.mutate({ id, destination });
  });
  const canJoinNests = serverInfo !== "loading" && serverInfo.sibling_sessions === true;
  // Every row reads this context, so it must not change when an unrelated row
  // does (a background turn edge): keep the destinations array while its rows are the same.
  const ownedNestRows = useStableArray(
    useMemo(
      () =>
        allConversations.filter(
          (row) => row.family && !row.archived && isOwnedByViewer(row, viewerId),
        ),
      [allConversations, viewerId],
    ),
  );
  const nestMoveValue = useMemo(
    () =>
      nestMovesSupported
        ? {
            destinations: ownedNestRows,
            move: moveNest,
            canJoin: canJoinNests,
            saving: moveToNest.isPending,
          }
        : null,
    [nestMovesSupported, ownedNestRows, moveNest, canJoinNests, moveToNest.isPending],
  );
  // The session currently being dragged (id + source project + pinned state), or
  // null. Set on drag start, cleared on end/cancel; drives the DragOverlay
  // preview and which drop zones light up (ungroup only for a filed session, pin
  // only for an unpinned one).
  const [activeDrag, setActiveDrag] = useState<{
    id: string;
    label: string;
    project: string | null;
    isPinned: boolean;
    canDetachNest: boolean;
    canMoveProject: boolean;
  } | null>(null);
  // Mouse: a small drag threshold so a plain click still navigates / opens the
  // kebab. Touch: a press-and-hold delay so scrolling the list isn't hijacked
  // into a drag. Project headers also support keyboard sorting.
  const sensors = useSensors(
    useSensor(KeyboardSensor, KEYBOARD_SENSOR_OPTIONS),
    useSensor(MouseSensor, MOUSE_SENSOR_OPTIONS),
    useSensor(RowGesturePointerSensor),
  );
  // dnd-kit stops the click that ends a drag before React's <Link> sees it, so
  // a row released over itself would follow its href natively; cancel that one.
  const dragClickPending = useRef(false);
  useEffect(() => {
    const cancelDragClick = (event: globalThis.MouseEvent) => {
      if (dragClickPending.current && event.detail > 0) event.preventDefault();
      dragClickPending.current = false;
    };
    const resetDragClick = () => {
      dragClickPending.current = false;
    };
    document.addEventListener("click", cancelDragClick, true);
    document.addEventListener("pointerdown", resetDragClick, true);
    return () => {
      document.removeEventListener("click", cancelDragClick, true);
      document.removeEventListener("pointerdown", resetDragClick, true);
    };
  }, []);
  const handleDragStart = useCallback((event: DragStartEvent) => {
    dragClickPending.current = true;
    const isProject = event.active.data.current?.type === "project-order";
    // New drop zones can shift the source row; preserve its position before rendering them.
    const target = event.activatorEvent.target;
    const rect =
      ("clientX" in event.activatorEvent || "touches" in event.activatorEvent) &&
      target instanceof Element
        ? target
            .closest(isProject ? "[data-project-order-name]" : "[data-sidebar-session-id]")
            ?.getBoundingClientRect()
        : undefined;
    dragOrigin.current = rect ? { left: rect.left, top: rect.top, width: rect.width } : undefined;
    if (event.active.data.current?.type === "project-order") {
      setDraggedProject(event.active.data.current.name as string);
      return;
    }
    const data = event.active.data.current as
      | {
          label?: string;
          project?: string | null;
          isPinned?: boolean;
          canDetachNest?: boolean;
          canMoveProject?: boolean;
        }
      | undefined;
    setActiveDrag({
      id: String(event.active.id),
      label: data?.label ?? String(event.active.id),
      project: data?.project ?? null,
      isPinned: data?.isPinned ?? false,
      canDetachNest: data?.canDetachNest === true,
      canMoveProject: data?.canMoveProject === true,
    });
  }, []);
  const handleDragEnd = useCallback(
    (event: DragEndEvent) => {
      if (event.active.data.current?.type === "project-order") {
        setDraggedProject(null);
        setOverProject(null);
        if (event.over?.data.current?.type !== "project-order" || saveOrder.isPending) return;
        const from = projects.findIndex((p) => p.name === event.active.data.current?.name);
        const to = projects.findIndex((p) => p.name === event.over?.data.current?.name);
        if (from >= 0 && to >= 0 && from !== to) saveOrder.mutate(arrayMove(projects, from, to));
        return;
      }
      finishActiveRowGesture();
      const dragged = activeDrag;
      setActiveDrag(null);
      setOverPin(null);
      if (!dragged) return;
      if (
        event.active.data.current?.canMoveNest &&
        event.over?.data.current?.type === "session-nest"
      ) {
        moveNest(dragged.id, event.over.data.current.destination as Conversation);
        return;
      }
      if (
        event.active.data.current?.canDetachNest &&
        event.over?.data.current?.type === "detach-nest"
      ) {
        moveNest(dragged.id, null);
        return;
      }
      const gridTarget = event.over?.data.current as GridDropTarget | undefined;
      if (gridTarget?.type === "session-grid") {
        grids?.split(gridTarget.targetId, dragged.id, gridTarget.edge);
        return;
      }
      const over = event.over?.data.current;
      if (over?.type === "session-order") {
        if (over.group === event.active.data.current?.reorderGroup)
          reorderSessions(dragged.id, over.id as string);
        return;
      }
      if (event.active.data.current?.canManage === false) return;
      const target = (event.over?.data.current as SidebarDropTarget | undefined) ?? null;
      const action = resolveSidebarDrop(
        { id: dragged.id, project: dragged.project, isPinned: dragged.isPinned },
        target,
      );
      if (
        (action.kind === "move" || action.kind === "ungroup") &&
        event.active.data.current?.canMoveProject === false
      )
        return;
      if (
        (action.kind === "pin" || action.kind === "unpin") &&
        event.active.data.current?.canPin === false
      )
        return;
      if (action.kind === "move") {
        moveToProject.mutate({ id: dragged.id, project: action.project });
        // Unpin a pinned session so it actually drops into the folder instead of
        // staying floated up in Pinned (pin outranks project membership). No
        // Undo pill: re-pinning would leave the session filed in the new folder.
        if (action.unpin) pinAt({ id: dragged.id, pinned: false }).catch(() => {});
        // Open the (possibly brand-new) folder so the session is visible in it.
        expandProject(action.project);
        return;
      }
      // Which half of the pinned row the pointer is in; only rows not yet in the pin order use it.
      const below = event.collisions?.[0]?.data?.below === true;
      if (action.kind === "reorder-pin") {
        const writes = pinOrderWrites(sections.pinned, dragged.id, action.targetId, below);
        if (writes.length > 0) reorderPins(writes);
        return;
      }
      if (action.kind === "pin" && (action.targetId || pinReorderEnabled)) {
        // Pin into the dropped-on slot (below a row from its lower half), else at the
        // bottom when the server stores pin order. The new pin goes through the toggle
        // (cap / ownership checks); once it's accepted, renumbered neighbours follow.
        const writes = action.targetId
          ? pinOrderWrites(sections.pinned, dragged.id, action.targetId, below)
          : appendPinWrites(sections.pinned, dragged.id);
        const pin = writes.find((w) => w.id === dragged.id);
        const rest = writes.filter((w) => w.id !== dragged.id);
        // Chain on this call's own promise: per-call mutate callbacks are dropped
        // when a later drop calls the mutation again.
        if (pin) {
          pinAt({ id: pin.id, pinned: true, pinnedAt: pin.pinnedAt })
            .then(() => {
              if (rest.length > 0) reorderPins(rest);
            })
            .catch(() => {});
          return;
        }
        if (action.targetId) return;
      }
      if (action.kind === "pin" || action.kind === "unpin") {
        // Toggle the pin: `pin` is only emitted for an unpinned session, `unpin`
        // only for a pinned one, so a single toggle lands the intended state.
        // Unpinning a pinned session drops it back into its project / Chats.
        onTogglePinned(dragged.id);
        return;
      }
      if (action.kind === "ungroup") {
        // Unfile silently — a first-class project persists when emptied, so
        // dragging out its last session deletes nothing. Mirrors the kebab flow.
        moveToProject.mutate({ id: dragged.id, project: "" });
        if (action.unpin) pinAt({ id: dragged.id, pinned: false }).catch(() => {});
      }
    },
    [
      activeDrag,
      grids,
      moveToProject,
      moveNest,
      expandProject,
      onTogglePinned,
      projects,
      saveOrder,
      sections.pinned,
      pinAt,
      pinReorderEnabled,
      reorderPins,
      reorderSessions,
    ],
  );

  const expandAllProjects = useCallback((allNames: string[]) => {
    setExpandedProjects((previous) => {
      const next = [...new Set([...previous, ...allNames])];
      writeExpandedProjectSections(next);
      return next;
    });
  }, []);
  const collapseAllProjects = useCallback(() => {
    setExpandedProjects(() => {
      writeExpandedProjectSections([]);
      return [];
    });
  }, []);

  // Each folder's loaded rows and how many it lists above "Show more", by name.
  // Projects-scope selection resolves against these, so a member the global
  // window hasn't loaded isn't dropped from a bulk action.
  const [folderConversations, setFolderConversations] = useState<
    Map<string, { conversations: Conversation[]; visibleCount: number }>
  >(() => new Map());
  const handleFolderConversationsLoaded = useCallback(
    (name: string, conversations: Conversation[], visibleCount: number) => {
      setFolderConversations((prev) => {
        const existing = prev.get(name);
        // Skip unchanged rows to avoid re-renders, but keep refreshed row objects
        // so bulk actions see updated labels.
        if (
          existing &&
          existing.visibleCount === visibleCount &&
          existing.conversations.length === conversations.length &&
          existing.conversations.every((c, i) => c === conversations[i])
        ) {
          return prev;
        }
        const next = new Map(prev);
        next.set(name, { conversations, visibleCount });
        return next;
      });
    },
    [],
  );
  // An expanded folder's rows above "Show more", in render order; the
  // window-derived membership stands in until the folder first reports.
  const folderVisibleRows = useCallback(
    (group: { name: string; conversations: Conversation[] }) => {
      const folder = folderConversations.get(group.name);
      return folder ? folder.conversations.slice(0, folder.visibleCount) : group.conversations;
    },
    [folderConversations],
  );
  // Custom saves a fork made in this tab right below its source once a list
  // shows it; a folder lists its window members and its own loaded rows. A
  // list can show the fork before the fork request returns, so registering
  // its source checks again.
  const forkRegistrations = useSyncExternalStore(subscribeForkSources, forkSourceRegistrations);
  const placeListedForks = useStableCallback(() => {
    if (!hasPendingForkSources()) return;
    const lists = [
      loadedSections.sessions,
      ...loadedSections.projectGroups.map((group) => [
        ...group.conversations,
        ...(folderConversations.get(group.name)?.conversations ?? []),
      ]),
    ];
    const forkSources = takeListedForkSources((forkId) =>
      lists.some((list) => list.some((row) => row.id === forkId)),
    );
    if (forkSources.size === 0 || view.ordering !== "custom" || !view.custom) return;
    const custom = placeForksBelowSources(
      view.custom,
      orderingRows(),
      lists,
      loadedSections.groupTitles,
      forkSources,
      activeOverride,
      frozenKeys,
    );
    if (custom) saveView({ custom });
  });
  useLayoutEffect(
    () => placeListedForks(),
    [loadedSections, folderConversations, forkRegistrations, placeListedForks],
  );

  // The projects-scope selection pool: the folders' own rendered rows (the
  // authoritative, possibly-out-of-window set) unioned with the global-derived
  // membership as a fallback for folders that haven't reported yet. Deduped by
  // id. This backs the bulk-action bar, the shift-select range, and the
  // stranding guard so all three agree on what's selectable.
  const projectSessionPool = useMemo(() => {
    const byId = new Map<string, Conversation>();
    for (const group of sections.projectGroups) {
      for (const c of group.conversations) byId.set(c.id, c);
    }
    for (const { conversations } of folderConversations.values()) {
      for (const c of conversations) byId.set(c.id, c);
    }
    return [...byId.values()];
  }, [sections.projectGroups, folderConversations]);

  // The bulk-action bar lives under the header of the section it targets, so it
  // unmounts when that section empties (e.g. every selected session
  // archived/deleted). Exit selection mode in that case so the user isn't
  // stranded without its controls. Suppressed while the list is refetching: a
  // background refetch can briefly yield an empty page, and exiting on that
  // transient would kick the user out of selection mode mid-task. The projects
  // pool unions global-derived membership with the folder queries, so a single
  // folder's transient-empty refetch can't zero it while any member is still in
  // the global window (only a genuinely empty pool exits).
  useEffect(() => {
    if (!selectionMode || conversationsQuery.isFetching) return;
    const pool =
      selectionScope === "projects"
        ? projectSessionPool.length
        : displayPagination.rows.length + (unifiedSelection ? projectSessionPool.length : 0);
    if (pool === 0) onExitSelectionMode();
  }, [
    selectionMode,
    selectionScope,
    unifiedSelection,
    displayPagination.rows.length,
    projectSessionPool.length,
    conversationsQuery.isFetching,
    onExitSelectionMode,
  ]);

  // Navigating never opens a folder. A folder's rows in render order: those above
  // "Show more" while expanded, otherwise those it holds for the open session.
  const folderListedRows = useCallback(
    (group: { name: string; conversations: Conversation[] }) => {
      if (expandedProjects.includes(group.name)) return folderVisibleRows(group);
      const rows = folderConversations.get(group.name)?.conversations ?? group.conversations;
      return heldFolderRows(rows, displayedActiveId, collapsedFamilies);
    },
    [
      expandedProjects,
      folderVisibleRows,
      folderConversations,
      displayedActiveId,
      collapsedFamilies,
    ],
  );

  // Visible rows in render order (collapsed sections excluded) for the numbered
  // session hotkeys. Titles must match the <ConversationSection> props below.
  const orderedConversationIds = useMemo(() => {
    const visible = (title: string, list: readonly Conversation[]) =>
      effectiveCollapsedSections.includes(title)
        ? []
        : orderSessionFamilies(list, collapsedFamilies);
    // A project's chats are navigable only while the "Projects" group is expanded,
    // down to the folder's "Show more" (or its held row while collapsed).
    const projectsCollapsed = effectiveCollapsedSections.includes("Projects");
    const projectVisible = (group: (typeof sections.projectGroups)[number]) =>
      projectsCollapsed ? [] : orderSessionFamilies(folderListedRows(group), collapsedFamilies);
    // `sections` is already scoped to the active tab, so the same Pinned /
    // Projects / Sessions walk covers every tab (Projects is empty on Shared).
    return [
      ...visible("Pinned", sections.pinned),
      ...sections.projectGroups.flatMap(projectVisible),
      ...visible("Shared", sections.shared),
      ...(sessionGroups
        ? sessionGroups.flatMap((g) => visible(g.title, g.conversations))
        : visible("Chats", sections.sessions)),
    ].map((c) => c.id);
  }, [sections, sessionGroups, effectiveCollapsedSections, folderListedRows, collapsedFamilies]);
  // Shift-select range ids in render order, built at click time from the
  // selectable scope. Folders contribute the rows they list above "Show more"
  // (their own reports), so a target outside the global window still resolves.
  getVisibleIdsRef.current = () => {
    const projectIds = () => {
      if (effectiveCollapsedSections.includes("Projects")) return [];
      return sections.projectGroups.flatMap((g) =>
        orderSessionFamilies(folderListedRows(g), collapsedFamilies).map((c) => c.id),
      );
    };
    if (selectionScope === "projects") return projectIds();
    const visibleIds = (title: string, list: readonly Conversation[]) =>
      effectiveCollapsedSections.includes(title)
        ? []
        : orderSessionFamilies(list, collapsedFamilies).map((c) => c.id);
    return [
      ...(unifiedSelection ? projectIds() : []),
      ...visibleIds("Shared", sections.shared),
      ...(sessionGroups
        ? sessionGroups.flatMap((g) => visibleIds(g.title, g.conversations))
        : visibleIds("Chats", sections.sessions)),
    ];
  };

  // Cmd/Ctrl+1..9/0 opens the first ten sessions the sidebar lists, top to
  // bottom (see the hook for the chord). A row listed twice keeps its first slot.
  const numberedSessionIds = useMemo(
    () => [...new Set(orderedConversationIds)].slice(0, SESSION_HOTKEY_DIGITS.length),
    [orderedConversationIds],
  );
  useSessionNumberHotkeys(numberedSessionIds);
  // With quick_pick_palette, ⌘K's Next and Previous session step through the same rows.
  const publishesSessionOrder = useQuickPickPaletteEnabled();
  const listedSessionIds = useMemo(
    () => (publishesSessionOrder ? [...new Set(orderedConversationIds)] : NO_LISTED_SESSIONS),
    [publishesSessionOrder, orderedConversationIds],
  );
  usePublishSidebarSessionOrder(listedSessionIds, publishesSessionOrder ? resolvedActiveId : null);
  // Holding the command modifier shows each numbered row's jump number. The slots
  // come from the hotkey's own list, so a badge exists only where the key works.
  useCommandHoldTracking();
  const sessionShortcutSlots = useMemo(
    () =>
      new Map<string, number>(
        isMobile ? [] : numberedSessionIds.map((id, slot): [string, number] => [id, slot]),
      ),
    [isMobile, numberedSessionIds],
  );
  // ⌘K moves the open pinned session through the same writes a drop on a pin makes.
  const pinnedOrderIds = useMemo(
    () => sections.pinned.filter(isPinOrderUnit).map((c) => c.id),
    [sections.pinned],
  );
  const movePin = (sessionId: string, targetId: string) => {
    const writes = pinOrderWrites(sections.pinned, sessionId, targetId);
    if (writes.length > 0) reorderPins(writes);
  };
  usePinOrderPaletteCommands(
    {
      pinnedIds: pinnedOrderIds,
      reorderable: pinReorderEnabled,
      saving: pinWriting,
      move: movePin,
    },
    resolvedActiveId,
  );
  const pinOrder = useMemo(
    () =>
      pinReorderEnabled && !pinWriting
        ? {
            ids: sections.pinned.filter(isPinOrderUnit).map((c) => c.id),
            draggingId: activeDrag?.id ?? null,
            overId: overPin,
            below: pinBelow,
          }
        : null,
    [pinReorderEnabled, pinWriting, sections.pinned, activeDrag, overPin, pinBelow],
  );

  // Pinned membership is server-authoritative (the `omnigent.pinned` label),
  // so there's no client-side list to normalize against the loaded window —
  // the pinned query returns exactly the pinned sessions, unpinning removes the
  // label, and a deleted session drops out of the query on the server.
  const autoLoadBudget = useRef<AutoLoadBudget>({ scope: activeTab, count: 0 });
  const hasMorePages = displayPagination.hasMore;
  const fetchNextPage = displayPagination.loadMore;
  const { isFetchingNextPage } = conversationsQuery;

  const importing = useSessionImportStore((s) => s.importing);
  const importStatus = importing ? <SessionImportStatus onNavigate={onRowClick} /> : undefined;
  const sessionStatus = conversationsQuery.isError ? (
    <p role="status" className="px-2 py-1 text-destructive text-ui">
      {allConversations.length === 0
        ? `Failed to load: ${conversationsQuery.error instanceof Error ? conversationsQuery.error.message : String(conversationsQuery.error)}`
        : "Some sessions could not be loaded."}{" "}
      <button type="button" onClick={() => void conversationsQuery.refetch?.()}>
        Retry
      </button>
    </p>
  ) : conversationsQuery.isLoading ? (
    <p role="status" className="px-2 py-1 text-muted-foreground text-sm">
      Loading…
    </p>
  ) : undefined;
  const showShared = activeTab === "shared";
  // The Shared section replaces Sessions on the Shared filter (release-flagged).
  const sharedListOnly = groupingUi && !grouped && showShared;
  // The paginated list sections on screen, by collapse key: Shared, then Sessions or its groups.
  const listSectionKeys = [
    ...(sections.shared.length > 0 || sharedListOnly ? ["Shared"] : []),
    ...(sharedListOnly ? [] : (sessionGroups?.map((g) => g.title) ?? ["Chats"])),
  ];
  const emptyMessage = searchQuery ? "No matching conversations" : "No sessions";

  // List header controls and row props, shared by the Shared, single "Sessions"
  // and grouped sections; the controls sit on the first of the viewer's lists.
  const sessionRowProps = {
    collapsedFamilies,
    onToggleFamily: toggleFamily,
    activeConversationId: displayedActiveId,
    pinnedSet,
    sessionShortcutSlots,
    onRowClick,
    onTogglePinned,
    selectionMode: sessionsSelecting,
    selectedIds,
    onToggleSelected,
    onProjectAssigned: expandProject,
  };
  // The Projects header's controls and the Select sessions entry points: the headers render
  // from these, and ⌘K offers the same rows while they're offered.
  const orderLoaded = projectOrder.data !== undefined;
  const orderSaving = saveOrder.isPending;
  const editingTitles = editingIds.size > 0;
  const orderingFacts = useMemo<ProjectOrderingFacts>(
    () => ({
      orderLoaded,
      saving: orderSaving,
      selecting: selectionMode,
      editing: editingTitles,
    }),
    [orderLoaded, orderSaving, selectionMode, editingTitles],
  );
  const projectsSectionShown = !grouped && !showShared;
  // A unified selection starts from the Projects header's own button.
  const hasProjectSessions =
    !unifiedSelection && sections.projectGroups.some((group) => group.conversations.length > 0);
  // Pinned rows can't be selected, so they don't make a sessions selection worth starting.
  const hasLooseSessions = sections.shared.length + sections.sessions.length > 0;
  const selectEntry = useMemo(
    () =>
      selectSessionsEntry({
        selectionMode,
        unifiedSelection,
        projectsSectionShown,
        hasLooseSessions,
        hasProjectSessions,
      }),
    [selectionMode, unifiedSelection, projectsSectionShown, hasLooseSessions, hasProjectSessions],
  );
  const manualProjectOrder = projectOrder.data?.sort_mode === "manual";
  // Expand all opens only owned folders; shared ones load a roster each, so they open by hand.
  const ownedProjectNames = useMemo(
    () => sections.projectGroups.map((group) => group.name),
    [sections.projectGroups],
  );
  const projectNamesInList = useMemo(
    () => [
      ...ownedProjectNames,
      ...visibleSharedProjects.map((project) => `shared-project:${project.id}`),
    ],
    [ownedProjectNames, visibleSharedProjects],
  );
  const projectControls = useMemo(
    () =>
      projectListControls({
        selectionMode,
        sectionShown: projectsSectionShown,
        selectProjectSessions: selectEntry.projectMenuItem,
        manualOrder: manualProjectOrder,
        ordering: orderingFacts,
        projectNames: projectNamesInList,
        expandableProjectNames: ownedProjectNames,
        expandedProjects,
        sectionCollapsed: projectsSectionCollapsed,
      }),
    [
      selectionMode,
      projectsSectionShown,
      selectEntry.projectMenuItem,
      manualProjectOrder,
      orderingFacts,
      projectNamesInList,
      ownedProjectNames,
      expandedProjects,
      projectsSectionCollapsed,
    ],
  );
  const changeProjectSort = (order: ProjectSortOrder) => {
    const ranks = new Map(projectOrder.data?.ordered_project_ids?.map((id, index) => [id, index]));
    const restored = [...projects].sort(
      (a, b) => (ranks.get(a.id ?? "") ?? Infinity) - (ranks.get(b.id ?? "") ?? Infinity),
    );
    saveOrder.mutate(order === "manual" ? restored : null);
  };
  const runProjectExpansion = (id: ProjectExpansionId) => {
    if (id === "expand-all") expandAllProjects(ownedProjectNames);
    else collapseAllProjects();
  };
  // ⌘K's rows run what the controls would run now, not what they ran when the rows were built.
  const latestProjectRun = useRef({
    changeProjectSort,
    runProjectExpansion,
    enterSelection: onEnterSelectionMode,
    moveProject,
  });
  latestProjectRun.current = {
    changeProjectSort,
    runProjectExpansion,
    enterSelection: onEnterSelectionMode,
    moveProject,
  };
  const projectListCommands = useMemo(
    () =>
      sidebarEntryPaletteCommands(projectControls, selectEntry, {
        changeSort: (order) => latestProjectRun.current.changeProjectSort(order),
        runExpansion: (id) => latestProjectRun.current.runProjectExpansion(id),
        enterSelection: (scope) => latestProjectRun.current.enterSelection(scope),
      }),
    [projectControls, selectEntry],
  );
  useQuickPickPaletteCommands("sidebar-projects", "Projects", projectListCommands);
  // ⌘K moves the project in view with the folder menu's facts and move.
  const projectOrderNames = useMemo(() => projects.map((project) => project.name), [projects]);
  const publishedOrdering = useMemo(
    () => ({
      names: projectOrderNames,
      facts: orderingFacts,
      move: (name: string, destination: ProjectMoveDestination) =>
        latestProjectRun.current.moveProject(name, destination),
    }),
    [projectOrderNames, orderingFacts],
  );
  usePublishProjectOrdering(publishedOrdering);

  const sessionsBulkBar =
    sessionsSelecting && !unifiedSelection ? (
      <BulkActionBar
        selectedIds={selectedIds}
        allConversations={displayPagination.rows}
        onDeselectAll={onDeselectAll}
        onExit={onExitSelectionMode}
        onProjectAssigned={expandProject}
      />
    ) : undefined;
  // The filter stays reachable while bulk-selecting; switching scope just exits
  // selection. Only the "select" entry point hides, being already active.
  // Memoized, as is the header below: the list re-renders on every row update (a
  // background turn edge), and the same element lets React skip these buttons.
  const selectSessionsButton = useMemo(
    () => (
      <Tooltip>
        <TooltipTrigger asChild>
          <Button
            type="button"
            variant="ghost"
            size="icon-xs"
            aria-label={SELECT_SESSIONS.menuLabel}
            data-testid="toggle-selection-mode"
            className="text-muted-foreground mobile-touch-target"
            onClick={(event) => {
              event.stopPropagation();
              onEnterSelectionMode("sessions");
            }}
          >
            <ListChecksIcon className="size-3.5" />
          </Button>
        </TooltipTrigger>
        <TooltipContent side="bottom">{SELECT_SESSIONS.menuLabel}</TooltipContent>
      </Tooltip>
    ),
    [onEnterSelectionMode],
  );
  // A unified selection puts "Select sessions" on the Projects header instead.
  const sessionsHeaderActions = useMemo(
    () =>
      !selectionMode ? (
        <div className="flex items-center gap-0.5">
          <Tooltip>
            <TooltipTrigger asChild>
              <Button
                asChild
                variant="ghost"
                size="icon-xs"
                aria-label="New session"
                data-testid="sessions-new-session"
                className="text-muted-foreground mobile-touch-target"
              >
                <Link
                  to="/"
                  componentId="sidebar.sessions_new_chat"
                  onClick={(event) => {
                    event.stopPropagation();
                    onShowMine();
                    onRowClick(event);
                  }}
                >
                  <MessageCirclePlusIcon className="size-3.5" />
                </Link>
              </Button>
            </TooltipTrigger>
            <TooltipContent side="bottom" shortcut={newSessionShortcutKeys()}>
              New session
            </TooltipContent>
          </Tooltip>
          {selectEntry.sessionsHeaderButton && selectSessionsButton}
        </div>
      ) : undefined,
    [selectionMode, onShowMine, onRowClick, selectEntry.sessionsHeaderButton, selectSessionsButton],
  );
  const sessionsFilterMenu = (
    <SessionFilterMenu
      owners={viewChoices.display}
      archived={activeTab === "archived"}
      onArchivedChange={onArchivedChange}
      view={groupingUi ? view : null}
      onViewChange={updateView}
    />
  );

  // Archived sessions are surfaced on the Settings page, not here, so they
  // don't count toward the sidebar's empty-state threshold. Each project
  // counts itself (not just its loaded chats) so an empty project still
  // renders its "Projects" header + "No sessions" folder rather than the global
  // empty-state message. `sections` is tab-scoped, so this counts the active
  // tab only (owned folders are hidden on Others).
  const totalVisible =
    sections.pinned.length +
    sections.shared.length +
    sections.sessions.length +
    sections.projectGroups.length +
    visibleSharedProjects.length +
    sections.projectGroups.reduce((sum, g) => sum + g.conversations.length, 0);

  // Section structure comes from the muted micro-headers + whitespace
  // alone (Linear-style) — no icons or counts in the headers, no divider
  // rules between groups.
  const removalTargetContainer = scrollContainerRef.current?.parentElement;
  const detachIntoList = activeDrag?.canDetachNest === true && !activeDrag.canMoveProject;
  const showProjectRemoval =
    !showShared &&
    !grouped &&
    activeDrag?.canMoveProject &&
    activeDrag.project !== null &&
    sections.sessions.length === 0;
  return (
    <SidebarRowDataProvider
      projectNamesById={projectNamesById}
      projectIconsById={projectIconsById}
      hostsById={hostsById}
      show={view.show}
      isMobile={isMobile}
      viewerId={viewerId}
      resolvedViewerId={resolvedViewerId}
      serverInfo={serverInfo}
      onActivate={activateRow}
      onReorder={reorderSessions}
      nestMoves={nestMoveValue}
      rowsScroller={
        isFeatureEnabled(serverInfo, "sidebar_windowed_rows") ? scrollContainerRef : null
      }
    >
      <DndContext
        sensors={sensors}
        collisionDetection={(args) => {
          const ordering = args.active.data.current?.type === "project-order";
          const droppableContainers = args.droppableContainers.filter(
            (container) => (container.data.current?.type === "project-order") === ordering,
          );
          if (!ordering) {
            const source = args.active.data.current;
            const collisions = pointerWithin({
              ...args,
              droppableContainers: droppableContainers.filter((container) => {
                const target = container.data.current;
                if (target?.type === "detach-nest") return source?.canDetachNest === true;
                if (target?.type === "session-nest")
                  return (
                    source?.canMoveNest === true ||
                    (source?.canDetachNest === true &&
                      target.destination.family?.id === source.familyId)
                  );
                // Only rows in the dragged session's own list are reorder targets.
                if (target?.type === "session-order")
                  return target.id !== args.active.id && target.group === source?.reorderGroup;
                return source?.canManage !== false || target?.type === "session-grid";
              }),
            });
            const detach = collisions.find((hit) => hit.id === "detach-nest");
            if (detach) return [detach];
            const nest = collisions.find((hit) => {
              const container = hit.data?.droppableContainer;
              if (container?.data.current?.type !== "session-nest" || !args.pointerCoordinates)
                return false;
              const rect = args.droppableRects.get(container.id);
              return (
                rect &&
                Math.abs(args.pointerCoordinates.y - (rect.top + rect.height / 2)) < rect.height / 4
              );
            });
            if (nest) {
              const destination = nest.data?.droppableContainer.data.current?.destination;
              return destination.family?.id === source?.familyId ? [] : [nest];
            }
            const detachToList = collisions.find(
              (hit) => hit.data?.droppableContainer.data.current?.type === "detach-nest",
            );
            if (detachToList) return [detachToList];
            const targets = collisions.filter(
              (hit) => hit.data?.droppableContainer.data.current?.type !== "session-nest",
            );
            // A row reorders; elsewhere, e.g. over another project's row, its folder files it.
            const row = targets.find(
              (hit) => hit.data?.droppableContainer.data.current?.type === "session-order",
            );
            if (row) return [row];
            // Over a pinned row, note which half the pointer is in: a new pin lands on that side.
            const [first, ...rest] = targets;
            const rect = first && args.droppableRects.get(first.id);
            if (
              first?.data?.droppableContainer.data.current?.type === "pin-order" &&
              rect &&
              args.pointerCoordinates
            ) {
              const below = args.pointerCoordinates.y > rect.top + rect.height / 2;
              return [{ ...first, data: { ...first.data, below } }, ...rest];
            }
            return targets;
          }
          // Restrict project drops to the project list inside the sidebar.
          if (args.pointerCoordinates) {
            const rects = droppableContainers
              .map((c) => args.droppableRects.get(c.id))
              .filter((r) => r != null);
            const y = args.pointerCoordinates.y;
            const x = args.pointerCoordinates.x;
            const sidebar = scrollContainerRef.current?.getBoundingClientRect();
            if (sidebar && (x < sidebar.left || x > sidebar.right)) return [];
            if (
              !rects.length ||
              y < Math.min(...rects.map((r) => r.top)) - 10 ||
              y > Math.max(...rects.map((r) => r.bottom)) + 10
            )
              return [];
          }
          return closestCenter({ ...args, droppableContainers });
        }}
        measuring={DND_MEASURING}
        onDragStart={handleDragStart}
        onDragEnd={handleDragEnd}
        onDragOver={(event) => {
          const over = event.over?.data.current;
          setOverProject(over?.type === "project-order" ? (over.name as string) : null);
          setOverPin(over?.type === "pin-order" ? (over.id as string) : null);
        }}
        onDragMove={(event) => setPinBelow(event.collisions?.[0]?.data?.below === true)}
        onDragCancel={() => {
          finishActiveRowGesture(true);
          setActiveDrag(null);
          setOverPin(null);
          setDraggedProject(null);
          setOverProject(null);
        }}
      >
        {activeDrag && <GridDropTargets sessionId={activeDrag.id} />}
        {(activeDrag?.canDetachNest || showProjectRemoval) &&
          removalTargetContainer &&
          createPortal(
            <div className="absolute inset-x-0 top-full z-[60] flex h-12 gap-1 px-1">
              {activeDrag?.canDetachNest && <UngroupDropZone nest />}
              {showProjectRemoval && <UngroupDropZone nest={false} />}
            </div>,
            removalTargetContainer,
          )}
        <RowEditHoldContext.Provider value={reportRowEditing}>
          <PinSavingContext.Provider value={pinWriting}>
            <div
              className="flex flex-col gap-6"
              data-testid="sidebar-conversation-list"
              // Only DOM descendants hold the order; portalled menus bubble
              // mouse events here even when the pointer is outside the list.
              onMouseOver={(event) =>
                setPointerInside(event.currentTarget.contains(event.target as Node))
              }
              onMouseLeave={() => setPointerInside(false)}
            >
              {totalVisible === 0 && searchQuery && !sessionStatus && !importing ? (
                <>
                  <p className="px-2 py-1 text-ui text-muted-foreground">{emptyMessage}</p>
                  {/* The list is one paginated stream in the selected order across
              owned + shared sessions, so the current filter can be empty on the
              loaded window while its sessions live on a later page. Keep the
              sentinel mounted so pagination continues instead of stranding the
              user on a false "empty" state. */}
                  {hasMorePages && (
                    <InfiniteScrollSentinel
                      scopeKey={activeTab}
                      budgetRef={autoLoadBudget}
                      maxAutoLoads={displayPagination.maxAutoLoads}
                      hasMore={hasMorePages}
                      isFetching={isFetchingNextPage}
                      fetchMore={fetchNextPage}
                      scrollRoot={scrollContainerRef}
                    />
                  )}
                </>
              ) : (
                <>
                  {sections.pinned.length > 0 && (
                    // Drop a session here to pin it — pin-precedence then floats it
                    // out of any project into this section. Active only while dragging
                    // an unpinned session; outline-only highlight.
                    <PinDropZone active={activeDrag != null && !activeDrag.isPinned}>
                      <PinOrderContext.Provider value={pinOrder}>
                        <ConversationSection
                          title="Pinned"
                          collapsedFamilies={collapsedFamilies}
                          onToggleFamily={toggleFamily}
                          conversations={sections.pinned}
                          familyConversations={loadedSections.pinned}
                          activeConversationId={displayedActiveId}
                          pinnedSet={pinnedSet}
                          sessionShortcutSlots={sessionShortcutSlots}
                          collapsed={effectiveCollapsedSections.includes("Pinned")}
                          onToggleCollapsed={() => effectiveToggleSectionCollapsed("Pinned")}
                          onRowClick={onRowClick}
                          onTogglePinned={onTogglePinned}
                          selectionMode={false}
                          selectedIds={selectedIds}
                          onToggleSelected={onToggleSelected}
                          onProjectAssigned={expandProject}
                        />
                      </PinOrderContext.Provider>
                    </PinDropZone>
                  )}
                  {/* Projects: one collapsible folder per project. With sidebar_grouping_ui on
              it holds the one filter menu; Shared and grouped views hide it, and the
              first list section takes its place. */}
                  {!grouped && (
                    <SectionGroup
                      title="Projects"
                      collapsed={effectiveCollapsedSections.includes("Projects")}
                      onToggleCollapsed={() => effectiveToggleSectionCollapsed("Projects")}
                      persistentHeaderAction={groupingUi ? sessionsFilterMenu : undefined}
                      afterHeader={
                        projectsSelecting ? (
                          <BulkActionBar
                            selectedIds={selectedIds}
                            allConversations={
                              unifiedSelection
                                ? [...projectSessionPool, ...displayPagination.rows]
                                : projectSessionPool
                            }
                            onDeselectAll={onDeselectAll}
                            onExit={onExitSelectionMode}
                            onProjectAssigned={expandProject}
                          />
                        ) : undefined
                      }
                      headerAction={
                        !selectionMode ? (
                          <>
                            <ProjectHeaderActions
                              hostId={defaultProjectHostId}
                              hosts={hosts}
                              hostsLoading={hostsLoading}
                              menuShown={projectControls.menuShown}
                              sortChoices={projectControls.sort}
                              onSortChange={changeProjectSort}
                              expansion={projectControls.expansion}
                              onExpansion={runProjectExpansion}
                              selectProjectSessions={selectEntry.projectMenuItem}
                              onProjectCreated={openCreatedProject}
                              onEnterSelectionMode={() => onEnterSelectionMode("projects")}
                            />
                            {selectEntry.projectsHeaderButton && selectSessionsButton}
                          </>
                        ) : undefined
                      }
                    >
                      <SortableContext
                        items={projects.map((p) => projectDragId(p.name))}
                        strategy={verticalListSortingStrategy}
                      >
                        {sections.projectGroups.map((group) => {
                          // Its place among the viewer's projects; a placeholder has none.
                          const index = projects.findIndex((p) => p.name === group.name);
                          return (
                            <ProjectFolder
                              key={group.name}
                              placeholder={group.placeholder}
                              includeSharedRuns={includeSharedRuns}
                              ordering={{
                                disabled:
                                  group.placeholder ||
                                  !projectOrder.data ||
                                  saveOrder.isPending ||
                                  selectionMode ||
                                  editingIds.size > 0,
                                first: index === 0,
                                last: index === projects.length - 1,
                                move: (destination) => moveProject(group.name, destination),
                                insertion:
                                  overProject === group.name &&
                                  draggedProject !== group.name &&
                                  draggedProject !== null
                                    ? projects.findIndex((p) => p.name === draggedProject) < index
                                      ? "after"
                                      : "before"
                                    : undefined,
                              }}
                              scrollRoot={scrollContainerRef}
                              pageSize={projectFolderCollapse ? projectFolderPageSize : undefined}
                              name={group.name}
                              projectId={group.id}
                              icon={group.icon}
                              windowConversations={group.conversations}
                              archived={activeTab === "archived"}
                              activeConversationId={displayedActiveId}
                              expanded={expandedProjects.includes(group.name)}
                              active={newSessionProjectName === group.name}
                              homeActive={projectHomeRowActive(group)}
                              onToggleCollapsed={() => toggleProjectExpanded(group.name)}
                              onActivate={
                                onOpenProjectHome && !group.placeholder
                                  ? () => onOpenProjectHome(group.name)
                                  : undefined
                              }
                              collapsedFamilies={collapsedFamilies}
                              onToggleFamily={toggleFamily}
                              pinnedSet={pinnedSet}
                              sessionShortcutSlots={sessionShortcutSlots}
                              activeOverride={activeOverride}
                              frozenSortKeys={frozenKeys}
                              onRowClick={onRowClick}
                              onTogglePinned={onTogglePinned}
                              selectionMode={projectsSelecting}
                              selectedIds={selectedIds}
                              onToggleSelected={onToggleSelected}
                              onProjectAssigned={expandProject}
                              onProjectRenamed={handleProjectRenamed}
                              onConversationsLoaded={handleFolderConversationsLoaded}
                              reorderable={reorderable}
                            />
                          );
                        })}
                      </SortableContext>
                      {!effectiveCollapsedSections.includes("Projects") && (
                        <>
                          {visibleSharedProjects.map((project) => (
                            <SharedProjectFolder
                              key={project.id}
                              project={project}
                              temporary={!!temporarySharedProject}
                              onOwnerFilterChange={onOwnerFilterChange}
                              onOpenProjectHome={onOpenProjectHome}
                              toggleExpanded={toggleProjectExpanded}
                              includeSharedRuns={false}
                              windowConversations={mergedRows.filter(
                                (row) => row.project_id === project.id,
                              )}
                              archived={false}
                              expanded={expandedProjects.includes(`shared-project:${project.id}`)}
                              active={false}
                              homeActive={sharedProjectHomeActive(project)}
                              activeConversationId={displayedActiveId}
                              collapsedFamilies={collapsedFamilies}
                              onToggleFamily={toggleFamily}
                              pinnedSet={pinnedSet}
                              sessionShortcutSlots={sessionShortcutSlots}
                              activeOverride={activeOverride}
                              frozenSortKeys={frozenKeys}
                              onRowClick={onRowClick}
                              onTogglePinned={onTogglePinned}
                              selectionMode={false}
                              selectedIds={selectedIds}
                              onToggleSelected={onToggleSelected}
                              reorderable={false}
                              ordering={{
                                disabled: true,
                                first: true,
                                last: true,
                                move: () => {},
                              }}
                              scrollRoot={scrollContainerRef}
                              pageSize={projectFolderCollapse ? projectFolderPageSize : undefined}
                            />
                          ))}
                          {sharedProjects.hasNextPage && (
                            <Button
                              variant="ghost"
                              size="sm"
                              disabled={sharedProjects.isFetchingNextPage}
                              onClick={() => void sharedProjects.fetchNextPage()}
                            >
                              Show more projects
                            </Button>
                          )}
                          {sharedProjects.isError && (
                            <Button
                              variant="ghost"
                              size="sm"
                              onClick={() => void sharedProjects.refetch()}
                            >
                              Retry shared projects
                            </Button>
                          )}
                        </>
                      )}
                      {sections.projectGroups.length === 0 &&
                        visibleSharedProjects.length === 0 &&
                        !sharedProjects.hasNextPage &&
                        !sharedProjects.isFetching &&
                        !effectiveCollapsedSections.includes("Projects") && (
                          <p className="px-2 py-1 text-ui text-muted-foreground">No projects</p>
                        )}
                    </SectionGroup>
                  )}
                  {/* Other owners' sessions, above the viewer's own. On the Shared
                    filter it's the only list, so it takes the list controls. */}
                  {(sections.shared.length > 0 || sharedListOnly) && (
                    <ConversationSection
                      title="Shared with me"
                      conversations={sections.shared}
                      familyConversations={loadedSections.shared}
                      emptyMessage={
                        sharedListOnly && !sessionStatus ? SIDEBAR_FILTER_EMPTY.shared : undefined
                      }
                      footer={sharedListOnly ? sessionStatus : undefined}
                      collapsed={effectiveCollapsedSections.includes("Shared")}
                      onToggleCollapsed={() => effectiveToggleSectionCollapsed("Shared")}
                      afterHeader={sharedListOnly ? sessionsBulkBar : undefined}
                      headerAction={sharedListOnly ? sessionsHeaderActions : undefined}
                      persistentHeaderAction={
                        sharedListOnly && !groupingUi ? sessionsFilterMenu : undefined
                      }
                      headerStatus={sharedListOnly ? importStatus : undefined}
                      {...sessionRowProps}
                    />
                  )}
                  {!sharedListOnly && (
                    // Drop a session here to send it to the flat "Chats" list — where
                    // unfiled, unpinned sessions live. Active while dragging a filed
                    // session (removes it from its project) or a pinned one (unpins
                    // it), since both have somewhere to land here.
                    <ChatsDropZone
                      active={
                        activeDrag != null &&
                        (detachIntoList || sessionsListAcceptsDrop(activeDrag, grouped))
                      }
                      detachNest={detachIntoList}
                    >
                      {sessionGroups ? (
                        // Grouped: one titled section per group; the first carries
                        // the header controls, the last the load status.
                        <div className="flex flex-col gap-6">
                          {sessionGroups.map((group, index) => (
                            <ConversationSection
                              key={group.title}
                              title={
                                index === 0 || view.grouping === "harness"
                                  ? group.title
                                  : group.title.replace(
                                      /^(?:Created|Updated) (.)/,
                                      (_, initial: string) => initial.toUpperCase(),
                                    )
                              }
                              conversations={group.conversations}
                              familyConversations={loadedSections.sessions}
                              emptyMessage={
                                group.title === "Working" && !sessionStatus
                                  ? emptyMessage
                                  : undefined
                              }
                              footer={
                                index === sessionGroups.length - 1 ? sessionStatus : undefined
                              }
                              collapsed={effectiveCollapsedSections.includes(group.title)}
                              onToggleCollapsed={() => effectiveToggleSectionCollapsed(group.title)}
                              afterHeader={index === 0 ? sessionsBulkBar : undefined}
                              headerAction={index === 0 ? sessionsHeaderActions : undefined}
                              headerStatus={index === 0 ? importStatus : undefined}
                              persistentHeaderAction={index === 0 ? sessionsFilterMenu : undefined}
                              reorderGroup={reorderable ? group.title : undefined}
                              {...sessionRowProps}
                            />
                          ))}
                        </div>
                      ) : (
                        <ConversationSection
                          title="Sessions"
                          conversations={sections.sessions}
                          familyConversations={loadedSections.sessions}
                          emptyMessage={sessionStatus ? undefined : SIDEBAR_FILTER_EMPTY[activeTab]}
                          footer={sessionStatus}
                          collapsed={effectiveCollapsedSections.includes("Chats")}
                          onToggleCollapsed={() => effectiveToggleSectionCollapsed("Chats")}
                          afterHeader={sessionsBulkBar}
                          headerAction={sessionsHeaderActions}
                          headerStatus={importStatus}
                          persistentHeaderAction={
                            groupingUi && !grouped ? undefined : sessionsFilterMenu
                          }
                          reorderGroup={reorderable ? "Sessions" : undefined}
                          {...sessionRowProps}
                        />
                      )}
                    </ChatsDropZone>
                  )}
                  {/* Infinite-scroll sentinel. A new page can land in any list section,
              so it hides only when all of them are collapsed (a loader under a
              collapsed group reads orphaned). */}
                  {!listSectionKeys.every((key) => effectiveCollapsedSections.includes(key)) && (
                    <InfiniteScrollSentinel
                      scopeKey={activeTab}
                      budgetRef={autoLoadBudget}
                      maxAutoLoads={displayPagination.maxAutoLoads}
                      hasMore={hasMorePages}
                      isFetching={isFetchingNextPage}
                      fetchMore={fetchNextPage}
                      scrollRoot={scrollContainerRef}
                    />
                  )}
                </>
              )}
            </div>
          </PinSavingContext.Provider>
        </RowEditHoldContext.Provider>
        {/* The dragged row's preview follows the pointer: a compact card showing
          the session's title. Portaled to <body>: the aside always carries a CSS
          translate (the mobile slide-in), which makes it the containing block for
          fixed descendants, so an inline overlay would resolve its viewport
          coordinates against the aside's box and drift off the cursor whenever
          the aside sits away from (0,0) — e.g. the floating peek card. */}
        {createPortal(
          <DragOverlay
            dropAnimation={null}
            className="pointer-events-none"
            style={dragOrigin.current}
          >
            {activeDrag || draggedProject ? (
              <div
                className="pointer-events-none max-w-[16rem] truncate rounded-md border bg-card-solid px-3 py-2 text-ui shadow-tooltip"
                style={dragOrigin.current ? { maxWidth: "none" } : undefined}
              >
                {draggedProject ?? activeDrag?.label}
              </div>
            ) : null}
          </DragOverlay>,
          getEmbedRoot() ?? document.body,
        )}
      </DndContext>
    </SidebarRowDataProvider>
  );
}

/** Wraps the flat "Chats" section as an ungroup drop target: a filed session
    released here is removed from its project (back to the flat list, where
    unfiled sessions live). `active` gates the droppable so it only intercepts
    drops while a filed session is being dragged — at rest it's an inert
    wrapper. Outline-only highlight on drag-over (no background fill), matching
    the project folders. */
function ChatsDropZone({
  active,
  detachNest,
  children,
}: {
  active: boolean;
  detachNest: boolean;
  children: ReactNode;
}) {
  const { setNodeRef, isOver } = useDroppable({
    id: "chats-ungroup",
    data: { type: detachNest ? "detach-nest" : "ungroup" },
    disabled: !active,
  });
  return (
    <div
      ref={setNodeRef}
      data-testid="sidebar-chats-drop-zone"
      className={cn(
        "-my-3 rounded-[var(--radius-otto-sm)] py-3 transition-colors duration-200 ease-[var(--ease-otto)]",
        active && isOver && DROP_TARGET_HIGHLIGHT,
      )}
    >
      {children}
    </div>
  );
}

/** Wraps the "Pinned" section as a pin drop target: a session released here is
    pinned, which (via the list's pin-precedence) floats it out of any project
    into this section. `active` gates the droppable so it only intercepts drops
    while dragging an unpinned session — at rest, or for an already-pinned
    session, it's an inert wrapper. Outline-only highlight on drag-over,
    matching the project folders and {@link ChatsDropZone}. */
function PinDropZone({ active, children }: { active: boolean; children: ReactNode }) {
  const { setNodeRef, isOver } = useDroppable({
    id: "pinned-pin",
    data: { type: "pin" },
    disabled: !active,
  });
  return (
    <div
      ref={setNodeRef}
      data-testid="sidebar-pin-drop-zone"
      // The padding reaches into the list gap so a drop just below the last pin
      // still pins it at the bottom; the negative margin keeps the layout unchanged.
      className={cn(
        "-mb-3 rounded-[var(--radius-otto-sm)] pb-3 transition-colors duration-200 ease-[var(--ease-otto)]",
        active && isOver && DROP_TARGET_HIGHLIGHT,
      )}
    >
      {children}
    </div>
  );
}

/** The footer overlay keeps removal targets clear of session rows. */
function UngroupDropZone({ nest }: { nest: boolean }) {
  const { setNodeRef, isOver } = useDroppable({
    id: nest ? "detach-nest" : "__ungroup__",
    data: { type: nest ? "detach-nest" : "ungroup" },
  });
  return (
    <div
      ref={setNodeRef}
      data-testid={nest ? "detach-nest-target" : "sidebar-ungroup-drop-zone"}
      className={cn(
        "flex min-w-0 flex-1 items-center gap-1.5 rounded-md border border-dashed border-border bg-popover px-2 py-1 text-muted-foreground text-sm shadow-sm transition-colors",
        isOver && cn(DROP_TARGET_HIGHLIGHT, "text-foreground"),
      )}
    >
      <FolderMinusIcon className="size-3.5 shrink-0" />
      {nest ? "Remove from nest" : "Remove from project"}
    </div>
  );
}

// The shared collapsible header used by every sidebar section and section
// group, so they all align and animate identically (icon · title ·
// hover-chevron · collapsed marker).
function SectionHeader({
  headerDrag,
  title,
  status,
  icon,
  marker,
  muted,
  active = false,
  hasAction,
  hasPersistentAction,
  actionFocusVisible,
  collapsed,
  onToggleCollapsed,
  onActivate,
  onRename,
  contextMenu,
  contextMenuDisabled,
}: {
  headerDrag?: ProjectHeaderDrag;
  title: string;
  status?: ReactNode;
  icon?: ReactNode;
  marker?: SessionState | null;
  /** Shows the muted bell in the trailing badge slot. */
  muted?: boolean;
  /** Whether this header represents the current page context. */
  active?: boolean;
  /** Whether the section also renders header controls overlaid at the right
      edge. Those overlays are always painted in the mobile layout, so the
      collapsed badges reserve the full control column there; only at rest on
      desktop do the badges return to the rows' badge column. */
  hasAction?: boolean;
  /** Whether an always-visible control sits at the header's right edge (the
      Sessions filter), which the collapsed badges must clear even at rest on
      desktop. */
  hasPersistentAction?: boolean;
  /** Match badge fades to an overlay revealed by focus-visible rather than
      focus-within. Section groups use this to ignore pointer-returned focus. */
  actionFocusVisible?: boolean;
  collapsed: boolean;
  onToggleCollapsed: () => void;
  /** When set, a header click outside its chevron runs this instead of toggling;
      the chevron and Left/Right arrows still collapse and expand. */
  onActivate?: () => void;
  /** When set, a double-click outside the chevron runs this (inline rename). */
  onRename?: () => void;
  /** Optional context-menu content for the header button. */
  contextMenu?: ReactNode;
  /** Suppresses the header context menu while another interaction owns it. */
  contextMenuDisabled?: boolean;
}) {
  const showsMarker = collapsed && marker != null;
  // The muted bell shares the collapsed badge's trailing slot and layout.
  const hasTrailingBadge = showsMarker || muted;
  // Touch and narrow layouts reserve space for the visible controls. On hover
  // desktops the marker returns to the right edge until the controls appear.
  const clusterRestMargin = hasTrailingBadge ? (icon ? "-mr-1" : "mr-1") : "mr-2";
  const clusterHoverDesktopMargin = hasPersistentAction
    ? "md:mr-7"
    : hasTrailingBadge
      ? icon
        ? "md:-mr-1"
        : "md:mr-1"
      : "md:mr-2";
  const markerFade =
    "md:group-hover/section:opacity-0 md:group-has-[[data-state=open]]/header:opacity-0";
  // The bell fades only when the header's own controls take its place —
  // hovering a child row reveals nothing and must not hide the bell.
  const muteBellFade =
    "md:group-hover/header:opacity-0 md:group-has-[[data-state=open]]/header:opacity-0";
  const actionFocusFade = actionFocusVisible
    ? "md:group-has-[[data-header-controls]_:focus-visible]/header:opacity-0"
    : "md:group-has-[[data-header-controls]:focus-within]/header:opacity-0";
  const button = (
    <button
      ref={
        headerDrag
          ? (node) => {
              headerDrag.setNodeRef(node);
              headerDrag.setActivatorNodeRef(node);
            }
          : undefined
      }
      {...headerDrag?.attributes}
      aria-disabled={undefined}
      // Touch retains scrolling and long-press menus, which include move actions.
      onMouseDown={(event) => headerDrag?.listeners?.onMouseDown?.(event)}
      onKeyDown={(event) => {
        const arrowExpands =
          event.key === "ArrowRight" ? true : event.key === "ArrowLeft" ? false : null;
        if (onActivate && arrowExpands !== null) {
          event.preventDefault();
          if (collapsed === arrowExpands) onToggleCollapsed();
          return;
        }
        headerDrag?.listeners?.onKeyDown?.(event);
      }}
      data-project-order-name={headerDrag ? title : undefined}
      type="button"
      data-sidebar-href={onActivate ? projectHomePath(title) : undefined}
      aria-expanded={!collapsed}
      aria-current={active ? "page" : undefined}
      onClick={(event) => {
        // A pointer click would otherwise leave the header focus-within,
        // keeping the hover-revealed controls up at rest. Keyboard toggles
        // (detail 0) keep focus for the ring.
        if (event.detail > 0) event.currentTarget.blur();
        const onToggle = (event.target as Element).closest("[data-section-toggle]") !== null;
        if (onActivate && !onToggle) onActivate();
        else onToggleCollapsed();
      }}
      onDoubleClick={
        onRename
          ? (event) => {
              if ((event.target as Element).closest("[data-section-toggle]")) return;
              event.preventDefault();
              onRename();
            }
          : undefined
      }
      className={cn(
        headerDrag &&
          !headerDrag.attributes["aria-disabled"] &&
          cn("cursor-pointer active:cursor-grab", headerDrag.isDragging && "cursor-grab"),
        headerDrag?.isDragging && "opacity-40",
        contextMenu && "select-none [-webkit-touch-callout:none]",
        icon
          ? cn(
              SIDEBAR_ROW,
              "group flex w-full items-center border-0 text-left text-foreground transition-colors",
              SIDEBAR_HOVER_HIGHLIGHT,
              contextMenu && SIDEBAR_OPEN_MENU_HIGHLIGHT,
              active && SIDEBAR_ACTIVE_HIGHLIGHT,
              hasAction &&
                (!hasTrailingBadge
                  ? // No trailing badge: reserve room for the controls at rest.
                    "pr-8 md:pr-2 md:group-hover/header:pr-14 md:group-has-[[data-header-controls]:focus-within]/header:pr-14 md:group-has-[[data-state=open]]/header:pr-14"
                  : // The badge holds the right edge at rest; reserve for the
                    // controls only while they are revealed, so the bell's
                    // resting alignment (and the title's reach) is unchanged.
                    muted &&
                    "md:group-hover/header:pr-14 md:group-has-[[data-header-controls]:focus-within]/header:pr-14 md:group-has-[[data-state=open]]/header:pr-14"),
            )
          : cn(
              "group flex h-7 w-full items-center gap-1 border-0 pr-0 pl-2 text-left text-sm font-normal text-muted-foreground transition-colors hover:text-foreground max-md:pl-4",
              (hasAction || hasPersistentAction) && "mobile-touch-target",
            ),
        status && "w-auto min-w-0 max-w-1/2 shrink-0",
        "mobile-touch-target mobile-app:h-auto mobile-app:min-w-0 mobile-app:max-w-full mobile-app:pr-2",
      )}
    >
      {icon ? (
        // Headers with a leading icon (project folders) swap the folder for a
        // chevron on desktop hover/focus, so the caret takes the icon's place
        // rather than trailing the name. Mobile (no hover) keeps the folder
        // icon and shows the trailing chevron below.
        <span
          data-section-toggle
          className="relative flex size-4 shrink-0 cursor-default items-center justify-center"
        >
          <span className="flex md:transition-opacity md:group-hover:opacity-0 md:group-focus-visible:opacity-0">
            {icon}
          </span>
          <ChevronRightIcon
            className={cn(
              "absolute size-3.5 opacity-0 transition-[transform,opacity]",
              !collapsed && "rotate-90",
              "hidden md:flex md:group-hover:opacity-100 md:group-focus-visible:opacity-100",
            )}
          />
        </span>
      ) : null}
      {/* Project folder names sit heavier than their session rows. */}
      <span className={cn("min-w-0 truncate", icon && "font-medium")}>{title}</span>
      {/* Trailing chevron, rotating on expand. Headers without a leading icon
            reveal it on desktop hover/focus; icon headers show it only on mobile
            (no hover) since desktop swaps the folder for the chevron above. */}
      <ChevronRightIcon
        data-section-toggle
        className={cn(
          "size-3.5 shrink-0 cursor-default transition-[transform,opacity]",
          !collapsed && "rotate-90",
          icon
            ? "md:hidden"
            : "md:opacity-0 md:group-hover:opacity-100 md:group-focus-visible:opacity-100",
        )}
      />
      {/* A hidden row inside this collapsed section carries a marker — surface
            the exact same badge a row would show, pinned to the right edge. A
            muted project shows its bell there instead; a live state wins. */}
      {hasTrailingBadge && (
        <span
          className={cn(
            "ml-auto flex shrink-0 items-center justify-center transition-opacity mobile-app:mr-0 mobile-app:opacity-100",
            // Mobile project rows have one menu; desktop also gets a shortcut.
            hasAction
              ? cn(icon ? "mr-7" : "mr-14", clusterHoverDesktopMargin)
              : hasPersistentAction
                ? "mr-7"
                : clusterRestMargin,
            // Dots/spinners and the mute bell use a w-6 box (centered 16px from the edge, like rows);
            // the "awaiting" pill keeps its natural width so its label isn't clipped.
            (!showsMarker || isDotMarker(marker ?? null)) && "w-6",
            // Fade out so the revealed kebab takes the marker's place,
            // mirroring a row's time/marker slot.
            hasAction && cn(showsMarker ? markerFade : muteBellFade, actionFocusFade),
          )}
        >
          {showsMarker ? (
            <SessionStateBadge state={marker} inSidebar />
          ) : (
            <BellOffIcon
              role="img"
              aria-label="Muted"
              data-testid="project-muted-icon"
              className="size-3.5 shrink-0 text-muted-foreground"
            />
          )}
        </span>
      )}
    </button>
  );

  return (
    <h2 className={cn("mobile-app:min-w-0", status && "flex min-w-0 flex-1 items-center gap-1")}>
      {contextMenu && !contextMenuDisabled ? (
        <ContextMenu>
          <ContextMenuTrigger asChild>{button}</ContextMenuTrigger>
          {contextMenu}
        </ContextMenu>
      ) : (
        button
      )}
      {status}
    </h2>
  );
}

// Scope filter on the Sessions heading. A radio group: the options are
// mutually exclusive slices of one list.

// Mobile has no room for a side flyout, so filter submenus replace the main
// menu body in place. `open` is the shown submenu's test id, or null for the main list.
interface FilterMenuPages {
  open: string | null;
  setOpen: (testId: string | null) => void;
}

const FILTER_MENU_OPTIONS_CLASS =
  "[&_[role=menuitemradio]]:text-ui [&_[role=menuitemcheckbox]]:text-ui";

// A filter-menu submenu whose trigger shows the current pick at its right edge.
function FilterMenuSub({
  label,
  value,
  testId,
  pages,
  children,
}: {
  label: string;
  value?: string;
  testId: string;
  pages?: FilterMenuPages;
  children: ReactNode;
}) {
  const triggerLabel = (
    <span className="flex-1 flex justify-between">
      {label}
      {value && <span className="ml-auto text-muted-foreground">{value}</span>}
    </span>
  );
  if (!pages) {
    return (
      <DropdownMenuSub>
        <DropdownMenuSubTrigger className="mobile-touch-target" data-testid={testId}>
          {triggerLabel}
        </DropdownMenuSubTrigger>
        <DropdownMenuSubContent className={cn("min-w-40", FILTER_MENU_OPTIONS_CLASS)}>
          {children}
        </DropdownMenuSubContent>
      </DropdownMenuSub>
    );
  }
  if (pages.open === null) {
    return (
      <DropdownMenuItem
        className="mobile-touch-target"
        data-testid={testId}
        onSelect={(event) => {
          event.preventDefault();
          pages.setOpen(testId);
        }}
      >
        {triggerLabel}
        <ChevronRightIcon className="ml-auto" />
      </DropdownMenuItem>
    );
  }
  if (pages.open !== testId) return null;
  return (
    <div className={FILTER_MENU_OPTIONS_CLASS}>
      <DropdownMenuItem
        className="mobile-touch-target"
        data-testid="session-filter-menu-back"
        aria-label={`Back from ${label}`}
        onSelect={(event) => {
          event.preventDefault();
          pages.setOpen(null);
        }}
      >
        <ChevronLeftIcon className="size-3.5" />
        {label}
      </DropdownMenuItem>
      <DropdownMenuSeparator />
      {children}
    </div>
  );
}

// Memoized: the list owner re-renders on every row update, which never changes the menu.
const SessionFilterMenu = memo(function SessionFilterMenu({
  owners,
  archived,
  onArchivedChange,
  view,
  onViewChange,
}: {
  owners: SidebarViewChoices["display"];
  archived: boolean;
  onArchivedChange: (value: boolean) => void;
  /** Null while the sidebar_grouping_ui release flag is off: only Owner and archived sessions are offered. */
  view: SidebarViewPreferences | null;
  onViewChange: (patch: Partial<SidebarViewPreferences>) => void;
}) {
  const triggerLabel = view === null ? "Filter sessions" : "Group, sort, and filter sessions";
  const [menuOpen, setMenuOpen] = useState(false);
  const [openPage, setOpenPage] = useState<string | null>(null);
  const isMobile = useIsMobileViewport();
  const pages = isMobile ? { open: openPage, setOpen: setOpenPage } : undefined;
  const tooltip = useMenuGuardedTooltip(menuOpen);
  const selectedOwner = owners.find((owner) => owner.selected);
  const ownerOptionsMenu = (
    <FilterMenuSub
      label="Owner"
      value={selectedOwner?.menuLabel ?? ""}
      testId="session-display-menu"
      pages={pages}
    >
      <DropdownMenuRadioGroup value={selectedOwner?.value}>
        {owners.map((owner) => (
          <DropdownMenuRadioItem
            key={owner.value}
            value={owner.value}
            className="mobile-touch-target"
            data-testid={`session-owner-${owner.value}`}
            onSelect={(event) => {
              event.preventDefault();
              owner.select();
            }}
          >
            {owner.menuLabel}
          </DropdownMenuRadioItem>
        ))}
      </DropdownMenuRadioGroup>
    </FilterMenuSub>
  );
  const archivedOption = !pages?.open && (
    <DropdownMenuItem
      role="menuitemcheckbox"
      aria-checked={archived}
      data-testid="session-filter-archived"
      className="mobile-touch-target justify-between gap-4"
      onSelect={(event) => {
        event.preventDefault();
        onArchivedChange(!archived);
      }}
    >
      Archived
      <span
        aria-hidden
        className={cn(
          "inline-flex h-3.5 w-6 shrink-0 items-center rounded-full border border-transparent transition-colors",
          archived ? "bg-primary" : "bg-input",
        )}
      >
        <span
          className={cn(
            "size-3 rounded-full bg-background shadow-sm transition-transform",
            archived
              ? "translate-x-2.5 dark:bg-primary-foreground"
              : "translate-x-0 dark:bg-foreground",
          )}
        />
      </span>
    </DropdownMenuItem>
  );
  return (
    <DropdownMenu
      onOpenChange={(open) => {
        setMenuOpen(open);
        if (!open) setOpenPage(null);
      }}
    >
      <Tooltip disableHoverableContent open={tooltip.open} onOpenChange={tooltip.onOpenChange}>
        <TooltipTrigger asChild>
          {/* Separate nodes keep the Radix tooltip and menu trigger states independent. */}
          <span className="inline-flex shrink-0" {...tooltip.triggerProps}>
            <DropdownMenuTrigger asChild>
              <Button
                type="button"
                variant="ghost"
                size="icon-xs"
                aria-label={triggerLabel}
                data-testid="session-filter"
                className="text-muted-foreground mobile-touch-target"
                onClick={(event) => event.stopPropagation()}
              >
                <ListFilterIcon className="size-3.5" />
              </Button>
            </DropdownMenuTrigger>
          </span>
        </TooltipTrigger>
        <TooltipContent side="bottom" data-noninteractive-tooltip>
          {triggerLabel}
        </TooltipContent>
      </Tooltip>
      {view === null ? (
        // Remove with the sidebar_grouping_ui flag (review by 0.19.0).
        <DropdownMenuContent align="end" className="min-w-44 [&_[role=menuitemradio]]:text-ui">
          {ownerOptionsMenu}
          {archivedOption}
        </DropdownMenuContent>
      ) : (
        <DropdownMenuContent align="end" className="min-w-56">
          <FilterMenuSub
            label="Grouping"
            value={GROUPING_LABELS[view.grouping]}
            testId="session-grouping-menu"
            pages={pages}
          >
            <DropdownMenuRadioGroup
              value={view.grouping}
              onValueChange={(next) => onViewChange({ grouping: next as SidebarGrouping })}
            >
              {SIDEBAR_GROUPINGS.map((grouping) => (
                <DropdownMenuRadioItem
                  className="mobile-touch-target"
                  key={grouping}
                  value={grouping}
                  data-testid={`session-grouping-${grouping}`}
                >
                  {GROUPING_LABELS[grouping]}
                </DropdownMenuRadioItem>
              ))}
            </DropdownMenuRadioGroup>
          </FilterMenuSub>
          {ownerOptionsMenu}
          <FilterMenuSub
            label="Ordering"
            value={ORDERING_LABELS[view.ordering]}
            testId="session-ordering-menu"
            pages={pages}
          >
            <DropdownMenuRadioGroup
              value={view.ordering}
              onValueChange={(next) => onViewChange({ ordering: next as SidebarOrdering })}
            >
              {Object.entries(ORDERING_LABELS).map(([ordering, label]) => (
                <DropdownMenuRadioItem
                  className="mobile-touch-target"
                  key={ordering}
                  value={ordering}
                  data-testid={`session-ordering-${ordering}`}
                >
                  {label}
                </DropdownMenuRadioItem>
              ))}
            </DropdownMenuRadioGroup>
          </FilterMenuSub>
          {!pages?.open && <DropdownMenuSeparator />}
          <FilterMenuSub
            label="Property visibility"
            testId="session-property-visibility-menu"
            pages={pages}
          >
            {SIDEBAR_SHOW_FIELDS.map((field) => (
              <DropdownMenuCheckboxItem
                className="mobile-touch-target"
                key={field}
                checked={view.show.includes(field)}
                data-testid={`session-show-${field}`}
                // Keep the menu open so several fields can be toggled in one go.
                onSelect={(event) => event.preventDefault()}
                onCheckedChange={(checked) =>
                  onViewChange({
                    show: SIDEBAR_SHOW_FIELDS.filter((f) =>
                      f === field ? checked : view.show.includes(f),
                    ),
                  })
                }
              >
                {SHOW_LABELS[field]}
              </DropdownMenuCheckboxItem>
            ))}
          </FilterMenuSub>
          {archivedOption}
        </DropdownMenuContent>
      )}
    </DropdownMenu>
  );
});

function ProjectHeaderActions({
  hostId,
  hosts,
  hostsLoading,
  menuShown,
  sortChoices,
  onSortChange,
  expansion,
  onExpansion,
  selectProjectSessions,
  onProjectCreated,
  onEnterSelectionMode,
}: {
  hostId: string | null;
  hosts: Host[];
  hostsLoading: boolean;
  /** Whether the project list menu shows, from the shared model ⌘K reads. */
  menuShown: boolean;
  /** From the shared ordering model, as ⌘K offers them. */
  sortChoices: readonly ProjectSortChoice[];
  onSortChange: (order: ProjectSortOrder) => void;
  /** Expand all and collapse all, only where each would change something. */
  expansion: readonly ProjectExpansionCommand[];
  onExpansion: (id: ProjectExpansionId) => void;
  /** Whether the menu's Select sessions item shows, as `selectSessionsEntry` decides. */
  selectProjectSessions: boolean;
  onProjectCreated: (projectName: string, created: CreatedProject) => void;
  onEnterSelectionMode: () => void;
}) {
  const sortReason = sortChoices.find((choice) => !choice.availability.available)?.availability;
  return (
    <div className="flex items-center gap-0.5">
      <NewProjectButton
        onCreated={onProjectCreated}
        hostId={hostId}
        hosts={hosts}
        hostsLoading={hostsLoading}
        inPalette
      />
      {menuShown && (
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button
              type="button"
              variant="ghost"
              size="icon-xs"
              aria-label="Project list actions"
              data-testid="project-list-actions"
              className="text-muted-foreground mobile-touch-target"
              onClick={(event) => event.stopPropagation()}
            >
              <MoreHorizontalIcon className="size-3.5" />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end" className="min-w-40">
            <DropdownMenuSub>
              <DropdownMenuSubTrigger disabled={sortReason !== undefined}>
                Sort projects by
              </DropdownMenuSubTrigger>
              <DropdownMenuSubContent className="min-w-40">
                <DropdownMenuRadioGroup
                  value={sortChoices.find((choice) => choice.selected)?.value}
                  onValueChange={(value) => onSortChange(value as ProjectSortOrder)}
                >
                  {sortChoices.map((choice) => (
                    <DropdownMenuRadioItem key={choice.value} value={choice.value}>
                      {choice.menuLabel}
                    </DropdownMenuRadioItem>
                  ))}
                </DropdownMenuRadioGroup>
              </DropdownMenuSubContent>
            </DropdownMenuSub>
            {expansion.map((command) => {
              const Icon = command.id === "expand-all" ? Maximize2Icon : Minimize2Icon;
              return (
                <DropdownMenuItem
                  key={command.id}
                  data-testid={
                    command.id === "expand-all" ? "expand-all-projects" : "collapse-all-projects"
                  }
                  onSelect={() => onExpansion(command.id)}
                >
                  <Icon className="size-3.5" />
                  {command.menuLabel}
                </DropdownMenuItem>
              );
            })}
            {selectProjectSessions && (
              <DropdownMenuItem
                data-testid="projects-select-sessions"
                onSelect={() => onEnterSelectionMode()}
              >
                <ListChecksIcon className="size-3.5" />
                {SELECT_SESSIONS.menuLabel}
              </DropdownMenuItem>
            )}
          </DropdownMenuContent>
        </DropdownMenu>
      )}
    </div>
  );
}

// A collapsible group that nests other sections under a single header (e.g.
// "Projects" wrapping each project folder). Reuses SectionHeader so the group
// header is visually identical to a leaf section header.
function SectionGroup({
  title,
  collapsed,
  onToggleCollapsed,
  headerAction,
  persistentHeaderAction,
  afterHeader,
  children,
}: {
  title: string;
  collapsed: boolean;
  onToggleCollapsed: () => void;
  /** Optional control overlaid at the group header's right edge (e.g. the
      "collapse all projects" toggle). Always shown in the mobile layout and
      hover/focus-revealed on desktop. */
  headerAction?: ReactNode;
  /** Optional control that remains visible at the header's right edge. */
  persistentHeaderAction?: ReactNode;
  /** Optional content rendered directly under the header, above the children
      (and shown even when collapsed) — e.g. the bulk-selection action bar. */
  afterHeader?: ReactNode;
  children: ReactNode;
}) {
  return (
    <section>
      <div className="group/header relative mobile-app:grid mobile-app:grid-cols-[minmax(0,1fr)_auto] mobile-app:items-center mobile-app:gap-1">
        <SectionHeader
          title={title}
          hasAction={headerAction != null}
          hasPersistentAction={persistentHeaderAction != null}
          actionFocusVisible
          collapsed={collapsed}
          onToggleCollapsed={onToggleCollapsed}
        />
        {persistentHeaderAction ? (
          <div
            data-header-controls
            className="mobile-app:static mobile-app:translate-y-0 mobile-app:pr-1 mobile-app:pointer-events-auto -translate-y-1/2 absolute top-1/2 right-1 flex items-center gap-0.5"
          >
            {headerAction && (
              <div className="flex items-center gap-0.5 transition-opacity md:opacity-0 md:has-[:focus-visible]:opacity-100 md:group-has-[[data-state=open]]/header:opacity-100 md:group-hover/header:opacity-100">
                {headerAction}
              </div>
            )}
            {persistentHeaderAction}
          </div>
        ) : (
          headerAction && (
            // Always visible (and hit-testable) in the mobile layout, where the
            // "New project" control lives here (the only way to create a project).
            // On desktop it's hover/keyboard-focus-revealed.
            // Reveal on :focus-visible (keyboard) — NOT :focus-within — so
            // clicking the button with the mouse doesn't leave it stuck visible:
            // React reuses the same node when it swaps expand↔revert, so the
            // clicked button keeps focus afterward.
            <div
              data-header-controls
              className="mobile-app:static mobile-app:translate-y-0 mobile-app:pr-1 mobile-app:pointer-events-auto -translate-y-1/2 absolute top-1/2 right-1 flex items-center transition-opacity md:opacity-0 md:has-[:focus-visible]:opacity-100 md:group-has-[[data-state=open]]/header:opacity-100 md:group-hover/header:opacity-100"
            >
              {headerAction}
            </div>
          )
        )}
      </div>
      {afterHeader}
      {!collapsed && <div className="flex flex-col gap-px pt-1">{children}</div>}
    </section>
  );
}

function ConversationSection({
  headerDrag,
  title,
  icon,
  marker,
  muted,
  active,
  conversations,
  familyConversations,
  heldConversations,
  activeConversationId,
  pinnedSet,
  collapsed,
  onToggleCollapsed,
  onActivate,
  onRenameHeader,
  headerEditor,
  collapsedFamilies,
  onToggleFamily,
  onRowClick,
  onTogglePinned,
  selectionMode,
  selectedIds,
  onToggleSelected,
  emptyMessage,
  indentRows,
  headerAction,
  headerStatus,
  headerContextMenu,
  persistentHeaderAction,
  afterHeader,
  footer,
  sessionShortcutSlots,
  onProjectAssigned,
  reorderGroup,
  listRef,
}: {
  headerDrag?: ProjectHeaderDrag;
  title?: string;
  /** Optional icon rendered before the title (e.g. project folder icon). */
  icon?: ReactNode;
  /** When collapsed, the aggregate marker of hidden rows (same badge as a row). */
  marker?: SessionState | null;
  /** Whether the header's project is muted (bell pinned to the trailing slot). */
  muted?: boolean;
  /** Whether this section header represents the current page context. */
  active?: boolean;
  conversations: Conversation[];
  /** Complete loaded family data before display pagination. */
  familyConversations: Conversation[];
  /** Rows still listed while collapsed (a project folder's open session). */
  heldConversations?: Conversation[];
  /** The active conversation's resolved top-level root id, or null — each row
      derives its own `isActive` by comparing against this. Resolved once by the
      list owner so a row never runs the (multi-step) active-root query itself. */
  activeConversationId: string | null;
  pinnedSet: ReadonlySet<string>;
  /** Jump slot per numbered row (the first ten the sidebar lists). */
  sessionShortcutSlots?: ReadonlyMap<string, number>;
  /** Whether this section is currently collapsed. */
  collapsed: boolean;
  onToggleCollapsed: () => void;
  /** Header click outside its chevron (see SectionHeader). */
  onActivate?: () => void;
  /** Header double-click outside its chevron, ignored in selection mode. */
  onRenameHeader?: () => void;
  /** Shown in place of the header and its controls while the title is edited. */
  headerEditor?: ReactNode;
  collapsedFamilies: CollapsedSessionFamilies;
  onToggleFamily: (familyId: string) => void;
  onRowClick: (e: MouseEvent<HTMLAnchorElement>) => void;
  onTogglePinned: (conversationId: string) => void;
  selectionMode: boolean;
  selectedIds: Set<string>;
  onToggleSelected: (conversationId: string, shiftKey?: boolean) => void;
  /** Placeholder shown when expanded with no rows (e.g. an empty project). */
  emptyMessage?: ReactNode;
  /** Indent the rows one extra step (used to nest a project's chats). */
  indentRows?: boolean;
  /** Optional control overlaid at the header's right edge. */
  headerAction?: ReactNode;
  /** Progress displayed beside the title, including while collapsed. */
  headerStatus?: ReactNode;
  /** Optional context-menu content opened from the header button. */
  headerContextMenu?: ReactNode;
  /** Optional control that remains visible at the header's right edge. */
  persistentHeaderAction?: ReactNode;
  /** Optional content rendered directly under the header, above the rows (and
      shown even when collapsed) — e.g. the bulk-selection action bar. */
  afterHeader?: ReactNode;
  /** Optional content rendered after the rows inside the expanded body (e.g. a
      project folder's "Show more" / loading row). */
  footer?: ReactNode;
  /** Called with the project name when a row is filed into one, so the sidebar
      can expand that (possibly brand-new) project folder. */
  onProjectAssigned?: (projectName: string) => void;
  /** The list rows reorder within in the Custom order; unset takes no reorders. */
  reorderGroup?: string;
  /** The rows list, for a project folder's Show more slide; keeps every row mounted. */
  listRef?: RefObject<HTMLUListElement | null>;
}) {
  const location = useLocation();
  const rebasePath = useRebasePath();
  const activeDraftSourceId =
    location.pathname === rebasePath("/")
      ? new URLSearchParams(location.search).get("sibling")
      : null;
  // An untitled section is always open — there's no header to collapse it.
  const isCollapsed = title != null && collapsed;
  const rows = isCollapsed ? (heldConversations ?? EMPTY_CONVERSATIONS) : conversations;
  const families = sessionFamilyGroups(rows);
  const familyRepresentative = (row: Conversation) =>
    row.family ? families.get(row.family.id)?.[0] : undefined;
  const isNestedFamilyRow = (row: Conversation) => {
    const representative = familyRepresentative(row);
    return representative !== undefined && representative.id !== row.id;
  };
  // Counts loaded rows only; an unsent nested-agent draft isn't a session yet.
  const familyNestedCount = (row: Conversation) => {
    const members = row.family ? families.get(row.family.id) : undefined;
    if (!members || members[0].id !== row.id) return undefined;
    return members.filter((member) => member !== row && !member.nested_draft_source_id).length;
  };
  const familyParentTitle = (row: Conversation) => {
    const representative = familyRepresentative(row);
    return representative && representative.id !== row.id
      ? conversationDisplayLabel(representative)
      : undefined;
  };
  const familyParentId = (row: Conversation) => {
    const representative = familyRepresentative(row);
    return representative && representative.id !== row.id ? representative.id : undefined;
  };
  // Title-menu families list only their head, which stands in for the open nested agent.
  const headsOnly = collapsedFamilies === EVERY_SESSION_FAMILY_COLLAPSED;
  const activeFamilyId = headsOnly
    ? familyConversations.find(
        (row) =>
          row.id === activeConversationId ||
          (activeDraftSourceId !== null && row.nested_draft_source_id === activeDraftSourceId),
      )?.family?.id
    : undefined;
  // Counts every loaded nested session, including those a collapsed folder doesn't list.
  const fullFamilies = headsOnly ? sessionFamilyGroups(familyConversations) : families;
  const activeFamilyHeadId =
    activeFamilyId === undefined ? undefined : fullFamilies.get(activeFamilyId)?.[0]?.id;
  const familyMenuCount = (row: Conversation) => {
    if (!row.family) return undefined;
    // A collapsed automation head badges the runs it hides, as a title-menu family head does.
    const hidesRuns =
      headsOnly || (automationRunTaskId(row) !== null && collapsedFamilies.has(row.family.id));
    if (!hidesRuns) return undefined;
    const members = fullFamilies.get(row.family.id);
    if (!members || members[0].id !== row.id) return undefined;
    return members.filter((member) => member !== row && !member.nested_draft_source_id).length;
  };
  const familyExpandedState = (row: Conversation) =>
    !headsOnly &&
    row.family &&
    familyRepresentative(row)?.id === row.id &&
    families.get(row.family.id)!.length > 1
      ? !collapsedFamilies.has(row.family.id)
      : undefined;
  // Stable while the rows are, so a windowed list doesn't re-key every row each render.
  const visibleFamilyRows = useMemo(
    () => orderSessionFamilies(rows, collapsedFamilies),
    [rows, collapsedFamilies],
  );
  // Nested sessions move with their head, so only top-level rows occupy order slots.
  const reorderRows = reorderGroup
    ? visibleFamilyRows.filter((row) => !isNestedFamilyRow(row))
    : [];
  // A provisional row has no server id yet, so it can't be a Move up/down target.
  const reorderNeighbour = (row: Conversation | undefined) =>
    row?.provisional ? undefined : row?.id;
  const reorderByRow = new Map(
    reorderRows.map((row, index) => [
      row,
      {
        reorderGroup,
        reorderIndex: index,
        previousId: reorderNeighbour(reorderRows[index - 1]),
        nextId: reorderNeighbour(reorderRows[index + 1]),
      },
    ]),
  );
  const windowScroller = useContext(WindowedRowsScrollerContext);
  // The Show more slide animates each appended row, so it needs them all mounted.
  const rowsScroller = listRef === undefined ? windowScroller : null;
  const isRowActive = (row: Conversation) =>
    row.id === activeConversationId ||
    row.nested_draft_source_id === activeDraftSourceId ||
    row.project_draft_name !== undefined ||
    (row.id === activeFamilyHeadId && !row.provisional && row.nested_draft_source_id === undefined);

  const groupingEmptyState = isFeatureEnabled(useContext(ServerInfoContext), "sidebar_grouping_ui");
  const grids = useGridSessions();
  const gridMembers = new Set(grids?.activeGrid ? gridSessionIds(grids.activeGrid.layout) : []);
  const renderRow = (conv: Conversation, placement?: VirtualRowPlacement) => (
    <ConversationRow
      key={nestedSessionSidebarKey(conv.id)}
      conversation={conv}
      placement={placement}
      familyIndented={isNestedFamilyRow(conv)}
      familyNestedCount={familyNestedCount(conv)}
      familyParentTitle={familyParentTitle(conv)}
      familyParentId={familyParentId(conv)}
      familyExpanded={familyExpandedState(conv)}
      familyMenuCount={familyMenuCount(conv) || undefined}
      onToggleFamily={() => onToggleFamily(conv.family!.id)}
      isActive={isRowActive(conv)}
      inActiveGrid={gridMembers.has(conv.id)}
      gridSelected={conv.id === grids?.selectedSessionId}
      gridsEnabled={grids?.enabled ?? false}
      isPinned={isSessionPinned(conv, pinnedSet)}
      shortcutSlot={sessionShortcutSlots?.get(conv.id)}
      onClick={onRowClick}
      onTogglePinned={onTogglePinned}
      selectionMode={selectionMode}
      isSelected={selectedIds.has(conv.id)}
      onToggleSelected={onToggleSelected}
      onProjectAssigned={onProjectAssigned}
      {...reorderByRow.get(conv)}
    />
  );
  // Collapsed badges and the muted bell share the header's right edge with the
  // absolutely-positioned controls, so both need the same click-through gate.
  const protectsTrailingBadge = (isCollapsed && marker != null) || muted;
  return (
    <section className="group/section relative">
      {title && headerEditor}
      {title && !headerEditor && (
        // Header + its hover-revealed kebab share a `group/header` scope so the
        // kebab keys off hovering the header alone — NOT the whole section,
        // which would also reveal it when hovering a child row.
        <div
          className={cn(
            "group/header relative mobile-app:grid mobile-app:grid-cols-[minmax(0,1fr)_auto] mobile-app:items-center mobile-app:gap-1",
            headerStatus && "flex items-center gap-1",
          )}
        >
          <SectionHeader
            title={title}
            status={headerStatus}
            icon={icon}
            marker={marker}
            muted={muted}
            active={active}
            hasAction={headerAction != null}
            hasPersistentAction={persistentHeaderAction != null}
            collapsed={isCollapsed}
            onToggleCollapsed={onToggleCollapsed}
            onActivate={selectionMode ? undefined : onActivate}
            onRename={selectionMode ? undefined : onRenameHeader}
            headerDrag={headerDrag}
            contextMenu={headerContextMenu}
            contextMenuDisabled={selectionMode}
          />
          {(headerAction || persistentHeaderAction) && (
            // The pointer-events gate lives on this OUTER positioned box: CSS
            // hit-testing on a pointer-events-none child falls through to its
            // nearest interactive ancestor, so gating only the inner wrapper
            // would leave this box swallowing clicks aimed at the badges
            // beneath it. The always-visible control re-enables hit-testing
            // for itself; the inner wrapper carries the opacity reveal only.
            // The focus reveal is scoped to focus WITHIN this control cluster
            // (not the whole header): keyboard focus on the header button must
            // not paint hit-testable controls over the still-visible badges —
            // the same scoping the badge fades use, keeping fade and reveal
            // symmetric.
            <div
              data-header-controls
              className={cn(
                headerStatus
                  ? "ml-auto flex shrink-0 items-center gap-0.5 pr-1"
                  : "mobile-app:static mobile-app:translate-y-0 mobile-app:pr-1 mobile-app:pointer-events-auto -translate-y-1/2 absolute top-1/2 right-1 flex items-center gap-0.5",
                protectsTrailingBadge &&
                  "md:pointer-events-none md:group-has-[[data-header-controls]:focus-within]/header:pointer-events-auto md:group-hover/header:pointer-events-auto md:group-has-[[data-state=open]]/header:pointer-events-auto md:group-has-[[data-testid=session-filter][aria-expanded=true]]/header:pointer-events-auto md:has-[[aria-expanded=true]]:pointer-events-auto",
              )}
            >
              {headerAction && (
                // Reveal keys off focus WITHIN the controls cluster (not the
                // whole header): clicking the toggle to expand/collapse focuses
                // the toggle inside SectionHeader — not this cluster — so it no
                // longer pins the actions visible, and keyboard-focusing the
                // control itself still reveals it.
                <div
                  className={cn(
                    "flex items-center rounded transition-opacity",
                    "md:opacity-0 md:group-has-[[data-header-controls]:focus-within]/header:opacity-100 md:group-hover/header:opacity-100 md:group-has-[[data-state=open]]/header:opacity-100 md:group-has-[[data-testid=session-filter][aria-expanded=true]]/header:opacity-100 md:has-[[aria-expanded=true]]:opacity-100",
                  )}
                >
                  {headerAction}
                </div>
              )}
              {persistentHeaderAction && (
                <div className="pointer-events-auto flex items-center">
                  {persistentHeaderAction}
                </div>
              )}
            </div>
          )}
        </div>
      )}
      {afterHeader}
      {(!isCollapsed || rows.length > 0) && (
        <div className="pt-1">
          {rows.length === 0 && emptyMessage ? (
            // Expanded but empty — a project with no loaded chats (indented, in a
            // dashed well) or a top-level list whose filter matched nothing.
            indentRows ? (
              <div className="pl-6">
                <div
                  className={cn(
                    SIDEBAR_ROW,
                    "relative flex w-full flex-col justify-center text-left text-muted-foreground",
                    groupingEmptyState && "items-center text-center",
                  )}
                >
                  {groupingEmptyState && (
                    <span
                      aria-hidden
                      className="pointer-events-none absolute inset-0 rounded-[var(--radius-otto-button)] border border-dashed border-border"
                    />
                  )}
                  <p>{emptyMessage}</p>
                </div>
              </div>
            ) : (
              <p className="px-2 py-1 text-ui text-muted-foreground">{emptyMessage}</p>
            )
          ) : rowsScroller ? (
            // Padding, not the list's own, since windowed rows are absolutely placed.
            <div className={cn(indentRows && "pl-6")}>
              <VirtualSessionRows
                items={visibleFamilyRows}
                scrollElementRef={rowsScroller}
                revealId={visibleFamilyRows.find(isRowActive)?.id ?? null}
                renderRow={renderRow}
              />
            </div>
          ) : (
            // Indent project chats a step under the project-folder name above.
            <ul ref={listRef} className={cn("flex flex-col gap-px", indentRows && "pl-6")}>
              {visibleFamilyRows.map((conv) => renderRow(conv))}
            </ul>
          )}
          {!isCollapsed && footer}
        </div>
      )}
    </section>
  );
}

// The minimal item-prop shape shared by the dropdown- and context-menu
// primitive families (both wrappers accept a superset). Typing the bundle
// against this — rather than `ComponentProps<typeof DropdownMenuItem>` — lets
// either family satisfy `MenuComponents` so `ConversationMenuItems` can author
// the menu body once and render it under either menu kind.
interface MenuItemProps {
  asChild?: boolean;
  children?: ReactNode;
  className?: string;
  disabled?: boolean;
  "aria-disabled"?: boolean;
  "aria-describedby"?: string;
  textValue?: string;
  variant?: "default" | "destructive";
  // Radix's menu `onSelect` receives a native Event in both families.
  onSelect?: (event: Event) => void;
  "data-testid"?: string;
}

interface MenuComponents {
  Item: ComponentType<MenuItemProps>;
  Separator: ComponentType<{ className?: string }>;
  Sub: ComponentType<{ children?: ReactNode }>;
  SubTrigger: ComponentType<{
    children?: ReactNode;
    className?: string;
    "data-testid"?: string;
  }>;
  SubContent: ComponentType<{ children?: ReactNode; className?: string }>;
}

// Two stable bundles, one per Radix menu family. Annotated so a future prop
// divergence surfaces here rather than at the call site.
const dropdownBundle: MenuComponents = {
  Item: DropdownMenuItem,
  Separator: DropdownMenuSeparator,
  Sub: DropdownMenuSub,
  SubTrigger: DropdownMenuSubTrigger,
  SubContent: DropdownMenuSubContent,
};

const contextBundle: MenuComponents = {
  Item: ContextMenuItem,
  Separator: ContextMenuSeparator,
  Sub: ContextMenuSub,
  SubTrigger: ContextMenuSubTrigger,
  SubContent: ContextMenuSubContent,
};

// The row menu of a session that isn't open lists no Session chords.
const NO_DESKTOP_COMMANDS: ReadonlySet<DesktopCommand> = new Set();

/**
 * The conversation row's action menu body — authored once and rendered under
 * both the kebab {@link DropdownMenu} and the row's right-click {@link ContextMenu}
 * via the {@link MenuComponents} bundle, so the two menus stay identical.
 *
 * Radix requires a menu's Content and its Item/Sub* descendants to come from the
 * same primitive family (roving focus / keyboard nav), so the items can't simply
 * be shared as elements — they're rendered through the injected `components` set.
 */
export function ConversationMenuItems({
  components: C = dropdownBundle,
  kanbanCard = false,
  conversation,
  sessionShortcuts = NO_DESKTOP_COMMANDS,
  onNavigate,
  isPinned = false,
  isArchived,
  isOwner,
  sharingOff,
  isSingleUser,
  canStop,
  canMarkUnread,
  currentProject,
  onTogglePinned,
  onMarkUnread,
  onMarkRead,
  onProjectAssigned,
  moveToProject,
  setShareOpen,
  setForkOpen,
  canCreateAutomation,
  setAutomationOpen,
  setIsEditing,
  setStopOpen,
  setDeleteOpen,
  setLeaveOpen,
  setMenuOpen,
  runArchive,
  reorder,
}: {
  /** The menu family to render items from; the kebab's dropdown by default. */
  components?: MenuComponents;
  /** On a kanban card, only actions that change the board: no nested agent, grid, new window, pin, share or automation. */
  kanbanCard?: boolean;
  conversation: Conversation;
  /** Session menu commands whose chords to list (the open session's row only). */
  sessionShortcuts?: ReadonlySet<DesktopCommand>;
  onNavigate?: (event: MouseEvent<HTMLAnchorElement>) => void;
  isPinned?: boolean;
  isArchived: boolean;
  isOwner: boolean;
  // Server-wide sharing kill switch (OMNIGENT_SHARING_MODE=off): disables the
  // Share item for everyone, independent of the per-user ownership check.
  sharingOff: boolean;
  // Single-user mode: hide the Share item entirely (no other users to share
  // with), rather than disabling it like sharingOff does.
  isSingleUser: boolean;
  canStop: boolean;
  // Whether "Mark as unread" applies: any row not already showing the
  // unread dot (the active thread and running sessions included).
  canMarkUnread: boolean;
  currentProject: string | null;
  onTogglePinned?: (conversationId: string) => void;
  onMarkUnread: () => void;
  onMarkRead: () => void;
  onProjectAssigned?: (projectName: string) => void;
  moveToProject: ReturnType<typeof useMoveToProject>;
  setShareOpen: (open: boolean) => void;
  setForkOpen: (open: boolean) => void;
  /** Whether "Create automation" applies to this session. */
  canCreateAutomation: boolean;
  setAutomationOpen: (open: boolean) => void;
  setIsEditing: (editing: boolean) => void;
  setStopOpen: (open: boolean) => void;
  setDeleteOpen: (open: boolean) => void;
  setLeaveOpen: (open: boolean) => void;
  // Closes the controlled kebab after a project pick; a no-op for the
  // (uncontrolled) context menu, which Radix closes on select automatically.
  setMenuOpen: (open: boolean) => void;
  runArchive: () => void;
  /** The neighbours Move up/down swap with in the Custom order. */
  reorder?: { previousId?: string; nextId?: string };
}) {
  const hasFixedFactoryProject = useFactorySessionProjectFixed();
  const roleActionsHidden = useFactoryRoleSessionActionsHidden(conversation);
  const info = useServerInfo();
  const automationTaskId = automationRunTaskId(conversation);
  useMutedProjects();
  const isMuted = isSessionMuted(conversation);
  // Only the project's own menu can lift a mute that comes from the project, and
  // while it applies the session's own toggle would change nothing visible.
  const mutedByProject = isInMutedProject(conversation);
  const setMuted = useSetConversationMuted();
  const atPinCap = useContext(PinCapacityContext);
  const pinSaving = useContext(PinSavingContext);
  const nestMoves = useContext(NestMoveContext);
  const canMoveNest =
    !!nestMoves &&
    !isArchived &&
    !conversation.parent_session_id &&
    !hasFixedFactoryProject(conversation);
  const canMoveProject = !isIndentedSibling(conversation) && !hasFixedFactoryProject(conversation);
  const moveSession = useContext(SessionReorderContext);
  const grids = useGridSessions();
  const gridLayout = grids?.enabled
    ? (grids.activeGrid?.layout ?? grids.conversationId)
    : undefined;
  const gridOptions = gridLayout
    ? gridSessionIds(gridLayout).flatMap((targetId, index) =>
        SPLIT_EDGES.filter(
          (edge) => splitGrid(gridLayout, targetId, conversation.id, edge) !== null,
        ).map((edge) => ({
          targetId,
          edge,
          label: `${typeof gridLayout === "string" ? "Session" : `Pane ${index + 1}`} · split ${edge}`,
        })),
      )
    : [];
  const { forkDisabledReason } = useSessionActionRestrictions(conversation.id, conversation);
  const showQuickActions = useSessionRowQuickActions();
  // Mobile lacks the horizontal room for a side-opening submenu, so the
  // project picker replaces the menu body in place instead of flying out
  // to the side. `view` swaps between the main actions and that sub-view;
  // desktop always renders the native side-flyout submenu regardless.
  const isMobile = useIsMobileViewport();
  const openSessionWindow = useOpenSessionWindow();
  const { conversationId: routeSessionId } = useParams<{ conversationId: string }>();
  const showsOwnSessionWindow = isOwnSessionWindow(conversation.id, routeSessionId);
  const { trackClick } = useOmnigentAnalytics();
  const rebasePath = useRebasePath();
  const [view, setView] = useState<"main" | "move" | "projects" | "nests">("main");

  // The project pick / create / remove flow — shared verbatim by the desktop
  // side-flyout submenu and the mobile in-place sub-view so both behave
  // identically (same moveToProject.mutate, confirmation, and menu close).
  const handleProjectSelect = (project: string) => {
    if (!canMoveProject) return;
    setMenuOpen(false);
    // Moving to another project is harmless — apply it now, and expand that
    // (possibly new) project so the session is visible in it rather than
    // hidden in a collapsed folder.
    if (project !== "") {
      moveToProject.mutate({ id: conversation.id, project });
      onProjectAssigned?.(project);
      return;
    }
    // Removing just unfiles the session (project_id=""). No confirmation: a
    // first-class project persists when emptied, so removal deletes nothing —
    // the folder stays and can be deleted explicitly from its own kebab.
    moveToProject.mutate({ id: conversation.id, project: "" });
  };

  const picker = (target: "projects" | "nests") =>
    target === "projects" ? (
      <ProjectPickerMenu
        components={C}
        currentProject={currentProject}
        onSelect={handleProjectSelect}
      />
    ) : (
      <NestPickerMenu
        components={C}
        conversation={conversation}
        canMove={canMoveNest}
        close={() => setMenuOpen(false)}
      />
    );
  const choices = (["projects", "nests"] as const)
    .filter((target) => (target === "projects" ? canMoveProject : canMoveNest))
    .map((target) =>
      isMobile ? (
        <C.Item
          key={target}
          className="mobile-touch-target"
          onSelect={(event) => {
            event.preventDefault();
            setView(target);
          }}
        >
          {target === "projects" ? (
            <FolderIcon aria-hidden className="size-3.5" />
          ) : (
            <ListChevronsUpDownIcon aria-hidden className="size-3.5" />
          )}
          {target === "projects" ? "Projects" : "Nests"}
          <ChevronRightIcon className="ml-auto size-3.5" />
        </C.Item>
      ) : (
        <C.Sub key={target}>
          <C.SubTrigger>
            {target === "projects" ? (
              <FolderIcon aria-hidden className="size-3.5" />
            ) : (
              <ListChevronsUpDownIcon aria-hidden className="size-3.5" />
            )}
            {target === "projects" ? "Projects" : "Nests"}
          </C.SubTrigger>
          <C.SubContent className="min-w-56">{picker(target)}</C.SubContent>
        </C.Sub>
      ),
    );
  if (
    isMobile &&
    view !== "main" &&
    (view !== "projects" || canMoveProject) &&
    (view !== "nests" || canMoveNest)
  )
    return (
      <>
        <C.Item
          data-testid="project-picker-back"
          className="mobile-touch-target"
          onSelect={(event) => {
            event.preventDefault();
            setView(view !== "move" && canMoveNest ? "move" : "main");
          }}
        >
          <ChevronLeftIcon className="size-3.5" />
          Back
        </C.Item>
        <C.Separator />
        {view === "move" ? choices : picker(view)}
      </>
    );

  return (
    <>
      {!kanbanCard && isOwner && !isArchived && info !== "loading" && info.sibling_sessions && (
        <>
          <C.Item asChild data-testid="add-sibling-session">
            <Link to={`/?sibling=${encodeURIComponent(conversation.id)}`} onClick={onNavigate}>
              <PlusIcon className="size-3.5" />
              Add nested agent
            </Link>
          </C.Item>
          <C.Separator />
        </>
      )}
      {!kanbanCard &&
        isOwner &&
        automationTaskId !== null &&
        info !== "loading" &&
        info.automations_enabled !== false && (
          <C.Item asChild data-testid="open-automation-from-session">
            <Link to={automationPagePath(info, { id: automationTaskId })} onClick={onNavigate}>
              <ClockIcon className="size-3.5" />
              Open automation
            </Link>
          </C.Item>
        )}
      {!kanbanCard && !isArchived && gridOptions.length > 0 && (
        <C.Sub>
          <C.SubTrigger className="mobile-touch-target">
            <Grid2X2Icon aria-hidden className="size-3.5" />
            Open in grid
          </C.SubTrigger>
          <C.SubContent>
            {gridOptions.map(({ targetId, edge, label }) => (
              <C.Item
                className="mobile-touch-target"
                key={`${targetId}:${edge}`}
                onSelect={() => grids?.split(targetId, conversation.id, edge)}
              >
                {label}
              </C.Item>
            ))}
          </C.SubContent>
        </C.Sub>
      )}
      {openSessionWindow && !kanbanCard && !showsOwnSessionWindow && (
        <C.Item
          className="mobile-touch-target"
          data-testid="open-session-window"
          onSelect={() => openSessionWindow(conversation.id)}
        >
          <AppWindowIcon className="size-3.5" />
          Open in new window
        </C.Item>
      )}
      {/* Desktop pins from the hover button unless Settings hides it; archived
          rows omit Pin (archive outranks pin). */}
      {onTogglePinned &&
        !kanbanCard &&
        !isArchived &&
        !roleActionsHidden &&
        !isIndentedSibling(conversation) && (
          <C.Item
            data-testid="pin-conversation"
            disabled={pinSaving || (!isPinned && atPinCap)}
            className={cn("mobile-touch-target", showQuickActions && "md:hidden")}
            onSelect={() => onTogglePinned(conversation.id)}
          >
            {isPinned ? <PinOffIcon className="size-3.5" /> : <PinIcon className="size-3.5" />}
            {isPinned ? "Unpin" : "Pin"}
          </C.Item>
        )}
      {/* Single-user mode has no other users to share with — omit the item
          entirely rather than showing it disabled. */}
      {!kanbanCard &&
        !isSingleUser &&
        (isOwner && !sharingOff ? (
          <C.Item
            className="mobile-touch-target"
            data-testid="share-conversation"
            onSelect={() => setShareOpen(true)}
          >
            <ShareIcon className="size-3.5" />
            Share
          </C.Item>
        ) : (
          <Tooltip>
            <TooltipTrigger asChild>
              <div>
                <C.Item className="mobile-touch-target" data-testid="share-conversation" disabled>
                  <ShareIcon className="size-3.5" />
                  Share
                </C.Item>
              </div>
            </TooltipTrigger>
            {/* Sharing-off is server-wide, so it outranks the per-user owner
                reason when both apply. */}
            <TooltipContent side="left">
              {sharingOff ? SHARING_OFF_REASON : "Only the session owner can share this session"}
            </TooltipContent>
          </Tooltip>
        ))}
      {!kanbanCard && (
        <C.Item
          className="mobile-touch-target"
          data-testid="copy-conversation-link"
          onSelect={() => copyLinkWithToast(getShareableSessionLink(conversation.id, rebasePath))}
        >
          <LinkIcon className="size-3.5" />
          Copy link
        </C.Item>
      )}
      <SessionActionMenuItem
        className="mobile-touch-target"
        Item={C.Item}
        data-testid="fork-conversation"
        disabledReason={forkDisabledReason}
        onSelect={() => setForkOpen(true)}
      >
        <GitForkIcon className="size-3.5" />
        Fork
        {sessionShortcuts.has("fork-session") && (
          <CompactShortcutKeys keys={FORK_SESSION_KEYS} className="ml-auto pl-4" />
        )}
      </SessionActionMenuItem>
      {isOwner ? (
        <C.Item
          className="mobile-touch-target"
          data-testid="rename-conversation"
          onSelect={() => {
            trackClick("sidebar.conversation.rename", "button");
            setIsEditing(true);
          }}
        >
          <PencilIcon className="size-3.5" />
          Rename
        </C.Item>
      ) : (
        <Tooltip>
          <TooltipTrigger asChild>
            <div>
              <C.Item className="mobile-touch-target" data-testid="rename-conversation" disabled>
                <PencilIcon className="size-3.5" />
                Rename
              </C.Item>
            </div>
          </TooltipTrigger>
          <TooltipContent side="left">
            Only the session owner can rename this session
          </TooltipContent>
        </Tooltip>
      )}
      {/* Older servers would share the mute label with every collaborator. */}
      {info !== "loading" && info.session_mute === true && (
        <C.Item
          className="mobile-touch-target"
          data-testid="mute-conversation"
          disabled={mutedByProject}
          onSelect={() => setMuted.mutate({ id: conversation.id, muted: !isMuted })}
        >
          {isMuted || mutedByProject ? (
            <BellIcon className="size-3.5" />
          ) : (
            <BellOffIcon className="size-3.5" />
          )}
          {mutedByProject ? "Muted with project" : isMuted ? "Unmute" : "Mute"}
        </C.Item>
      )}
      {/* Muted sessions can clear unread state, but cannot be flagged unread here. */}
      {canFlagUnread(conversation) && canMarkUnread && (
        <C.Item
          className="mobile-touch-target"
          data-testid="mark-unread-conversation"
          onSelect={() => {
            onMarkUnread();
            setMenuOpen(false);
          }}
        >
          <MailIcon className="size-3.5" />
          Mark as unread
        </C.Item>
      )}
      {!canMarkUnread && (
        <C.Item
          className="mobile-touch-target"
          data-testid="mark-read-conversation"
          onSelect={() => {
            onMarkRead();
            setMenuOpen(false);
          }}
        >
          <MailOpenIcon className="size-3.5" />
          Mark as read
        </C.Item>
      )}
      {!kanbanCard && canCreateAutomation && (
        <C.Item
          className="mobile-touch-target"
          data-testid="create-automation-from-session"
          onSelect={() => setAutomationOpen(true)}
        >
          <ClockPlusIcon className="size-3.5" />
          Create automation
        </C.Item>
      )}
      {/* The keyboard path for drag-to-reorder within the session's list. */}
      {reorder &&
        (["up", "down"] as const).map((direction) => {
          const targetId = direction === "up" ? reorder.previousId : reorder.nextId;
          return (
            <C.Item
              key={direction}
              data-testid={`move-session-${direction}`}
              disabled={targetId === undefined}
              onSelect={() => {
                if (targetId !== undefined) moveSession(conversation.id, targetId);
                setMenuOpen(false);
              }}
            >
              <ArrowUpDownIcon className="size-3.5" />
              Move {direction}
            </C.Item>
          );
        })}
      {/* Projects are a My-sessions-only tool, so filing is owner-only — a
          shared session shows no project affordance. */}
      {isOwner &&
        (canMoveProject || canMoveNest) &&
        (isMobile ? (
          // Mobile: no room for a side flyout, so this item swaps the menu
          // body to the project picker in place (see the `view === "projects"`
          // branch above). `preventDefault` keeps the menu open on select.
          <C.Item
            data-testid="move-to-project"
            className="mobile-touch-target whitespace-nowrap"
            onSelect={(e) => {
              e.preventDefault();
              setView(canMoveNest ? "move" : "projects");
            }}
          >
            <FolderInputIcon className="size-3.5" />
            {/* "Add to project" until the session is filed, then "Move
                session" to switch or remove it. */}
            {canMoveNest || currentProject ? "Move session" : "Add to project"}
          </C.Item>
        ) : (
          <C.Sub>
            <C.SubTrigger
              data-testid="move-to-project"
              className="mobile-touch-target whitespace-nowrap"
            >
              <FolderInputIcon className="size-3.5" />
              {canMoveNest || currentProject ? "Move session" : "Add to project"}
            </C.SubTrigger>
            <C.SubContent className="min-w-56">
              {/* A native submenu flyout — no separate popover layer, so no
                  open/dismiss race with the parent menu. */}
              {canMoveNest ? choices : picker("projects")}
            </C.SubContent>
          </C.Sub>
        ))}
      {/* Stop / Archive / Delete are grouped at the bottom, below a
          divider: lifecycle-ending actions separated from the everyday
          ones above. */}
      <C.Separator />
      {/* Stop session — only on stoppable sessions whose runner isn't
        already known-offline (canStop). Owner-gated like Delete:
        non-owners see it disabled with an explanatory tooltip. */}
      {canStop &&
        (isOwner ? (
          <C.Item
            className="mobile-touch-target"
            data-testid="stop-conversation"
            variant="destructive"
            onSelect={() => setStopOpen(true)}
          >
            <CircleStopIcon className="size-3.5" />
            Stop session
          </C.Item>
        ) : (
          <Tooltip>
            <TooltipTrigger asChild>
              <div>
                <C.Item className="mobile-touch-target" data-testid="stop-conversation" disabled>
                  <CircleStopIcon className="size-3.5" />
                  Stop session
                </C.Item>
              </div>
            </TooltipTrigger>
            <TooltipContent side="left">
              Only the session owner can stop this session
            </TooltipContent>
          </Tooltip>
        ))}
      {roleActionsHidden ? null : isOwner ? (
        <C.Item
          className="mobile-touch-target"
          data-testid="archive-conversation"
          onSelect={runArchive}
        >
          {isArchived ? (
            <ArchiveRestoreIcon className="size-3.5" />
          ) : (
            <ArchiveIcon className="size-3.5" />
          )}
          {isArchived ? "Unarchive" : "Archive"}
          {sessionShortcuts.has("archive-session") && (
            <CompactShortcutKeys keys={ARCHIVE_SESSION_KEYS} className="ml-auto pl-4" />
          )}
        </C.Item>
      ) : (
        <Tooltip>
          <TooltipTrigger asChild>
            <div>
              <C.Item className="mobile-touch-target" data-testid="archive-conversation" disabled>
                {isArchived ? (
                  <ArchiveRestoreIcon className="size-3.5" />
                ) : (
                  <ArchiveIcon className="size-3.5" />
                )}
                {isArchived ? "Unarchive" : "Archive"}
              </C.Item>
            </div>
          </TooltipTrigger>
          <TooltipContent side="left">
            Only the session owner can {isArchived ? "unarchive" : "archive"} this session
          </TooltipContent>
        </Tooltip>
      )}
      {/* One destructive slot, resolved by ownership — NOT two items. The owner
          deletes the session; a shared-with viewer leaves it (gives up their own
          grant). Non-owners used to get Delete rendered disabled here, an
          always-dead row; Leave is the action that row should have offered all
          along, so it reuses the slot, the trash icon, and the destructive
          styling rather than adding a button beneath it. Single-user mode has no
          sharing, so it keeps the plain owner Delete. Leave shows only when the
          server advertises it; until then, or where grants come from outside the
          server, the owner-only Delete comes back, greyed with its reason like Archive. */}
      {isOwner || isSingleUser ? (
        <C.Item
          className="mobile-touch-target"
          data-testid="delete-conversation"
          variant="destructive"
          onSelect={() => setDeleteOpen(true)}
        >
          <Trash2Icon className="size-3.5" />
          Delete
        </C.Item>
      ) : info === "loading" || info.session_leave_enabled !== true ? (
        <Tooltip>
          <TooltipTrigger asChild>
            <div>
              <C.Item
                className="mobile-touch-target"
                data-testid="delete-conversation"
                variant="destructive"
                disabled
              >
                <Trash2Icon className="size-3.5" />
                Delete
              </C.Item>
            </div>
          </TooltipTrigger>
          <TooltipContent side="left">
            Only the session owner can delete this session
          </TooltipContent>
        </Tooltip>
      ) : (
        <C.Item
          className="mobile-touch-target"
          data-testid="leave-conversation"
          variant="destructive"
          onSelect={() => setLeaveOpen(true)}
        >
          <Trash2Icon className="size-3.5" />
          Leave session
        </C.Item>
      )}
    </>
  );
}

function SessionErrorHint() {
  return (
    <p className="mt-1 flex items-center gap-1.5 text-sm text-destructive">
      <CircleAlertIcon aria-hidden className="size-3.5 shrink-0" />
      <span>Latest message is an error</span>
    </p>
  );
}

// Who a row's people icon says the session is shared with: others (the viewer owns
// it) or the viewer (an automation run shared with them).
type SessionSharing = "with_others" | "with_you";

const SESSION_SHARING_LABEL: Record<SessionSharing, string> = {
  with_others: "Shared with others",
  with_you: "Shared with you",
};

// Explains the row's people icon, which can't hold a tooltip of its own: it
// sits over the row link and fades out on hover.
function SessionSharedHint({ sharing }: { sharing: SessionSharing }) {
  return (
    <p
      data-testid="session-shared-hint"
      className="mt-1 flex items-center gap-1.5 text-sm text-muted-foreground"
    >
      <UsersIcon aria-hidden className="size-3.5 shrink-0" />
      <span>{SESSION_SHARING_LABEL[sharing]}</span>
    </p>
  );
}

// A row's second line: the "Show" project, environment, repo and branch, each omitted when empty.
// A label-left, value-right line in the session tooltip's details block. A
// `suffix` stays visible when a long value truncates.
function SessionTooltipDetail({
  label,
  icon: Icon,
  testId,
  suffix,
  children,
}: {
  label: string;
  icon: LucideIcon;
  testId: string;
  suffix?: ReactNode;
  children: ReactNode;
}) {
  return (
    <div data-testid={testId} className="flex items-center justify-between gap-3 text-sm">
      <span className="shrink-0 text-muted-foreground">{label}</span>
      <span className="flex min-w-0 items-center gap-1.5">
        <Icon aria-hidden className="size-3.5 shrink-0 text-muted-foreground" />
        <span className="truncate">{children}</span>
        {suffix && <span className="shrink-0 text-muted-foreground">{suffix}</span>}
      </span>
    </div>
  );
}

// The session that started this one. The card mounts on open, so each opening
// rechecks access; a creator the viewer can't read is never named.
function SessionCreatorDetail({ sessionId }: { sessionId: string }) {
  const { settled, creator } = useSessionCreator(sessionId);
  return (
    <SessionTooltipDetail
      label="Created by"
      icon={BotIcon}
      testId="session-tooltip-creator"
      suffix={settled && creator?.archived ? " · archived" : undefined}
    >
      {settled && creator ? (
        creator.title || UNTITLED_CONVERSATION_LABEL
      ) : (
        <span className="text-muted-foreground">{settled ? "Another session" : "…"}</span>
      )}
    </SessionTooltipDetail>
  );
}

// The divider-topped group holding a session card's label/value rows.
function SessionTooltipDetailsBlock({ children }: { children: ReactNode }) {
  return <div className="mt-2.5 flex flex-col gap-1 border-t border-border pt-2.5">{children}</div>;
}

// An absolute http(s) URL, as the link will open it. Without `//` the browser would resolve a
// value like `https:settings` against this app's page, so that and relative paths don't count.
function webUrl(href: string): string | null {
  if (!/^https?:\/\//i.test(href)) return null;
  try {
    return new URL(href).href;
  } catch {
    return null;
  }
}

// A detail's value as a link to its page on the code host, or plain text without one. The URL
// comes from the session's host, possibly another user's, so only a web page becomes a link.
function SessionTooltipLink({
  href,
  onClick,
  children,
}: {
  href: string | null;
  onClick?: (event: MouseEvent<HTMLAnchorElement>) => void;
  children: ReactNode;
}) {
  const url = href ? webUrl(href) : null;
  if (!url) return children;
  return (
    <a
      href={url}
      target="_blank"
      rel="noreferrer"
      className="text-link hover:underline"
      onClick={onClick}
    >
      {children}
    </a>
  );
}

// The PR opens where the user chose, as a chat's PR links do. Only the session on screen has a
// sidebar to show it in, so another row's PR opens on its code host, without switching sessions.
function SessionTooltipPullRequestLink({
  sessionId,
  url,
  children,
}: {
  sessionId: string;
  url: string;
  children: ReactNode;
}) {
  // The on-screen session's sidebar opens PRs only while a link offers it, as each of its chat's
  // PR links does; a chat with none would otherwise send this click to the code host.
  useRegisterPullRequestTabOpener(
    useFileViewerConversationId(),
    useShowPullRequests(),
    useShowsPullRequestTabs(),
  );
  const behavior = useChatPullRequestLinkBehavior(sessionId);
  // The session's own PR, so its host counts as GitHub's even with no live info naming it.
  const pullRequest = usePullRequestsV2() ? parseSessionPullRequestUrl(url) : null;
  return (
    <SessionTooltipLink
      href={url}
      onClick={pullRequest ? (event) => behavior.onClick(pullRequest, event) : undefined}
    >
      {children}
    </SessionTooltipLink>
  );
}

// The tooltip's detail rows. Repo, PR and a non-worktree branch come from the
// session's GitHub info, fetched only while the tooltip is open (Radix mounts
// its content on open) and shared with the GitHub panel's cache.
function SessionTooltipDetails({
  conversation,
  familyDetail,
  familyParentId,
}: {
  conversation: Conversation;
  familyDetail?: ReactNode;
  familyParentId?: string;
}) {
  const viewerId = useContext(ViewerIdContext);
  // Only a workspace-bound session has a checkout to read GitHub state from.
  const githubInfo = usePullRequestInfo(conversation.workspace ? conversation.id : undefined);
  const github = githubInfo.data;
  // A session another session started names that creator; the owner then reads as "Owner".
  const creatorId = conversation.labels?.[CREATED_BY_SESSION_LABEL_KEY] ?? null;
  // The creator row replaces a "Nested in" row that would name the same session.
  const shownFamilyDetail =
    creatorId !== null && familyParentId === creatorId ? null : familyDetail;
  // `owner` is null when permissions are off; there's no owner to name then.
  const owner = conversation.owner ?? null;
  const createdBy = owner !== null && isOwnedByViewer(conversation, viewerId) ? "You" : owner;
  // The server's stored first PR stands in while the host is offline.
  const stored = conversation.pull_request ?? null;
  const repo =
    github?.repo?.name_with_owner?.split("/").pop() ?? stored?.repository.split("/").pop() ?? null;
  // Prefer the resolved PR (carries state); fall back to the tracked association
  // (number only) so the row still shows when gh can't resolve state — e.g. gh
  // isn't authenticated on the host.
  const pr = github?.pr ?? null;
  const association =
    github?.prs?.find((p) => p.url === github.selected_pr_url) ?? github?.prs?.[0] ?? null;
  const prNumber = pr?.number ?? association?.number ?? stored?.number ?? null;
  const storedIsNewer =
    !!pr &&
    !!stored &&
    stored.url === pr.url &&
    hasNewerPullRequestLifecycle(stored, pr, githubInfo.dataUpdatedAt ?? 0);
  const fromStored = storedIsNewer || (!pr && !association && !!stored?.state);
  let statusSource: PullRequestStatusSummary | null = fromStored ? stored : pr;
  if (pr && !fromStored && (githubInfo.isError || githubInfo.isEnabled === false)) {
    statusSource = { state: pr.state, is_draft: pr.is_draft };
  }
  const prStatus = statusSource
    ? pullRequestStatusPresentation(getPullRequestStatus(statusSource))
    : null;
  // The stored state may be old while the host is offline; say how old.
  const asOf = fromStored ? stateAsOf(stored?.state_checked_at) : null;
  const branch = conversation.git_branch ?? github?.branch ?? null;
  // Older hosts send no provider, meaning GitHub; an unavailable answer names none.
  const provider =
    (github ? normalizePullRequestInfo(github).provider : null) ?? stored?.provider ?? null;
  const prUrl = pr?.url ?? association?.url ?? stored?.url ?? null;
  const { repoUrl, branchUrl } = sessionCodeHostLinks({
    provider,
    pullRequestUrl: prUrl,
    // The lifecycle the card shows: a newer stored merge means the branch may be gone.
    pullRequest: pr && storedIsNewer ? { ...pr, state: stored?.state ?? pr.state } : pr,
    checkoutRepository: github?.repo,
    branch,
  });
  if (
    !shownFamilyDetail &&
    creatorId === null &&
    createdBy === null &&
    repo === null &&
    prNumber === null &&
    branch === null
  ) {
    return null;
  }
  return (
    <SessionTooltipDetailsBlock>
      {shownFamilyDetail}
      {creatorId !== null && <SessionCreatorDetail sessionId={creatorId} />}
      {createdBy !== null && (
        <SessionTooltipDetail
          label={creatorId === null ? "Created by" : "Owner"}
          icon={UserRoundIcon}
          testId="session-tooltip-owner"
        >
          {createdBy}
        </SessionTooltipDetail>
      )}
      {repo !== null && (
        <SessionTooltipDetail label="Repo" icon={FolderGit2Icon} testId="session-tooltip-repo">
          <SessionTooltipLink href={repoUrl}>{repo}</SessionTooltipLink>
        </SessionTooltipDetail>
      )}
      {prNumber !== null && (
        <SessionTooltipDetail
          label="PR"
          icon={prStatus?.Icon ?? GitPullRequestIcon}
          testId="session-tooltip-pr"
        >
          {prUrl ? (
            <SessionTooltipPullRequestLink sessionId={conversation.id} url={prUrl}>
              #{prNumber}
            </SessionTooltipPullRequestLink>
          ) : (
            `#${prNumber}`
          )}
          {prStatus ? ` · ${prStatus.label}` : ""}
          {asOf ? ` (as of ${asOf})` : ""}
        </SessionTooltipDetail>
      )}
      {branch !== null && (
        <SessionTooltipDetail
          label="Branch"
          icon={GitBranchIcon}
          testId="session-tooltip-branch"
          suffix={
            <IconButton
              label={COPY_BRANCH_NAME_LABEL}
              onClick={() => copyBranchName(branch)}
              className="size-5"
            >
              <CopyIcon className="size-3" />
            </IconButton>
          }
        >
          <SessionTooltipLink href={branchUrl}>{branch}</SessionTooltipLink>
        </SessionTooltipDetail>
      )}
    </SessionTooltipDetailsBlock>
  );
}

/** Tooltip detail row naming a session's place in its family: parent or nested. */
function SessionFamilyDetail({
  nestedCount,
  parentTitle,
}: {
  nestedCount?: number;
  parentTitle?: string;
}) {
  if (nestedCount) {
    return (
      <SessionTooltipDetail
        label="Nested sessions"
        icon={ListChevronsUpDownIcon}
        testId="session-tooltip-family"
      >
        {nestedCount}
      </SessionTooltipDetail>
    );
  }
  if (parentTitle === undefined) return null;
  return (
    <SessionTooltipDetail
      label="Nested in"
      icon={CornerDownRightIcon}
      testId="session-tooltip-family"
    >
      {parentTitle}
    </SessionTooltipDetail>
  );
}

// The details card: a plain block inside the narrow panel, else its own HoverCard.
function SessionDetailsSurface({
  embedded,
  id,
  role,
  testId,
  className,
  children,
}: {
  embedded?: boolean;
  id: string;
  role?: "tooltip";
  testId: string;
  className: string;
  children: ReactNode;
}) {
  if (embedded)
    return (
      <div
        id={id}
        role={role}
        data-testid={testId}
        className="flex w-full flex-col items-stretch p-1 text-sm text-popover-foreground whitespace-normal"
      >
        {children}
      </div>
    );
  return (
    <HoverCardContent
      id={id}
      role={role}
      side="right"
      align="start"
      sideOffset={8}
      data-testid={testId}
      className={className}
    >
      {children}
    </HoverCardContent>
  );
}

// The tooltip before the sidebar_grouping_ui release flag; remove with the flag
// (review by 0.19.0).
function LegacySessionTooltipContent({
  conversation,
  hostsById,
  hasError,
  shared,
  familyDetail,
  id,
  embedded,
}: {
  conversation: Conversation;
  hostsById: ReadonlyMap<string, Host>;
  hasError: boolean;
  shared: SessionSharing | null;
  familyDetail?: ReactNode;
  id: string;
  embedded?: boolean;
}) {
  return (
    <SessionDetailsSurface
      id={id}
      role="tooltip"
      embedded={embedded}
      testId="session-tooltip-content"
      // Mirror PinnedProjectFlyoutContent's compact HoverCard look: title,
      // then muted, small-icon metadata lines.
      className="menu-surface flex w-64 max-w-[calc(100vw-2rem)] flex-col items-stretch rounded-lg p-2.5 text-sm text-popover-foreground whitespace-normal shadow-menu ring-0"
    >
      <p className="sidebar-compact-text line-clamp-3 font-medium">
        {conversation.title ?? conversation.id}
        <span className="font-normal text-muted-foreground">
          {" · "}
          {relativeTime(conversation.updated_at * 1000)}
        </span>
      </p>
      <p
        data-testid="session-tooltip-location"
        className="mt-1 flex items-center gap-1.5 text-sm text-muted-foreground"
      >
        <LaptopIcon aria-hidden className="size-3.5 shrink-0" />
        <span className="truncate">{sessionLocationLabel(conversation, hostsById)}</span>
      </p>
      {conversation.git_branch && (
        <p
          data-testid="session-tooltip-branch"
          className="mt-1 flex items-center gap-1.5 text-sm text-muted-foreground"
        >
          <GitBranchIcon aria-hidden className="size-3.5 shrink-0" />
          <span className="truncate">{conversation.git_branch}</span>
        </p>
      )}
      {familyDetail && <SessionTooltipDetailsBlock>{familyDetail}</SessionTooltipDetailsBlock>}
      {shared !== null && <SessionSharedHint sharing={shared} />}
      {hasError && <SessionErrorHint />}
    </SessionDetailsSurface>
  );
}

function SessionTooltipContent({
  conversation,
  hostsById,
  hasError,
  shared,
  familyDetail,
  familyParentId,
  id,
  embedded,
}: {
  conversation: Conversation;
  hostsById: ReadonlyMap<string, Host>;
  hasError: boolean;
  shared: SessionSharing | null;
  familyDetail?: ReactNode;
  familyParentId?: string;
  id: string;
  embedded?: boolean;
}) {
  const serverInfo = useContext(ServerInfoContext);
  if (!isFeatureEnabled(serverInfo, "sidebar_grouping_ui")) {
    return (
      <LegacySessionTooltipContent
        conversation={conversation}
        hostsById={hostsById}
        hasError={hasError}
        shared={shared}
        familyDetail={familyDetail}
        id={id}
        embedded={embedded}
      />
    );
  }
  return (
    <SessionDetailsSurface
      // Not an ARIA tooltip: its details hold links. The row still names it as its description.
      id={id}
      embedded={embedded}
      testId="session-tooltip-content"
      // Mirror PinnedProjectFlyoutContent's compact HoverCard look: title and a
      // muted "updated · harness · environment" line, then label/value rows.
      className="menu-surface flex w-72 max-w-[calc(100vw-2rem)] flex-col items-stretch rounded-lg p-2.5 text-sm text-popover-foreground whitespace-normal shadow-menu ring-0"
    >
      <p className="sidebar-compact-text line-clamp-3 font-medium">
        {conversation.title ?? conversation.id}
      </p>
      <p className="mt-1 flex items-center gap-1.5 text-sm text-muted-foreground">
        <span className="shrink-0">{relativeTime(conversation.updated_at * 1000)}</span>
        <span aria-hidden>·</span>
        <SessionHarnessIcon conversation={conversation} testId="session-tooltip-harness" />
        <span data-testid="session-tooltip-location" className="flex min-w-0 items-center gap-1.5">
          <LaptopIcon aria-hidden className="size-3.5 shrink-0" />
          <span className="truncate">{sessionLocationLabel(conversation, hostsById)}</span>
        </span>
      </p>
      <SessionTooltipDetails
        conversation={conversation}
        familyDetail={familyDetail}
        familyParentId={familyParentId}
      />
      {shared !== null && <SessionSharedHint sharing={shared} />}
      {hasError && <SessionErrorHint />}
    </SessionDetailsSurface>
  );
}

// Max gap between the first click and the dblclick of one double-click.
// Browsers pair clicks within ~500ms; the margin absorbs event-loop delay.
const DOUBLE_CLICK_PAIR_WINDOW_MS = 750;

// Closes the session flyout that is open now. While one is open, hovering another
// row swaps to it without the hover delay, like Radix tooltips' skip delay.
// The close returns false when the owning row's open menu holds the flyout.
let closeOpenSessionFlyout: (() => boolean) | null = null;
// Whether the flyout now registered in `closeOpenSessionFlyout` shows its details.
let openSessionFlyoutExpanded = false;

function ConversationRowImpl({
  conversation,
  familyIndented = false,
  familyExpanded,
  familyNestedCount,
  familyMenuCount,
  familyParentTitle,
  familyParentId,
  onToggleFamily,
  isActive,
  inActiveGrid,
  gridSelected,
  gridsEnabled,
  isPinned,
  shortcutSlot,
  onClick,
  onTogglePinned,
  selectionMode,
  isSelected,
  onToggleSelected,
  onProjectAssigned,
  reorderGroup,
  previousId,
  nextId,
  reorderIndex,
  placement,
}: {
  conversation: Conversation;
  /** Where the row sits in a windowed list; unset when every row is mounted. */
  placement?: VirtualRowPlacement;
  familyIndented?: boolean;
  familyExpanded?: boolean;
  /** Loaded nested sessions under this family parent, for its tooltip. */
  familyNestedCount?: number;
  /** Nested sessions hidden under a collapsed family head (title menu, or an automation family). */
  familyMenuCount?: number;
  /** The family parent's title, for a nested session's tooltip. */
  familyParentTitle?: string;
  /** The family parent's id, so a card that names it as creator can skip "Nested in". */
  familyParentId?: string;
  onToggleFamily?: () => void;
  // Computed by the list owner against the resolved top-level root (so a
  // sub-agent view keeps its owning row highlighted). A prop, not a per-row
  // read, so only the two rows whose value flips re-render on a switch.
  isActive: boolean;
  inActiveGrid: boolean;
  gridSelected: boolean;
  gridsEnabled: boolean;
  isPinned: boolean;
  /** Jump slot of a pinned row that has a number hint; undefined elsewhere. */
  shortcutSlot?: number;
  onClick: (e: MouseEvent<HTMLAnchorElement>) => void;
  onTogglePinned: (conversationId: string) => void;
  selectionMode: boolean;
  isSelected: boolean;
  onToggleSelected: (conversationId: string, shiftKey?: boolean) => void;
  onProjectAssigned?: (projectName: string) => void;
  /** The list this row reorders within (see ConversationSection), its neighbours and index there. */
  reorderGroup?: string;
  previousId?: string;
  nextId?: string;
  reorderIndex?: number;
}) {
  const hasFixedFactoryProject = useFactorySessionProjectFixed();
  const roleActionsHidden = useFactoryRoleSessionActionsHidden(conversation);
  const atPinCap = useContext(PinCapacityContext);
  const pinSaving = useContext(PinSavingContext);
  let pinTooltip = isPinned ? "Unpin" : "Pin";
  if (pinSaving) pinTooltip = "Saving pins…";
  else if (!isPinned && atPinCap) pinTooltip = "Unpin a session first";
  // The desktop Session menu's chords act on the open session, so only its row lists
  // them, and only while the session's header handles them (not for a child or shared view).
  const desktopCommands = useAvailableDesktopCommands();
  const sessionShortcuts = isActive ? desktopCommands : NO_DESKTOP_COMMANDS;
  const hostsById = useContext(HostsByIdContext);
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  // A client-only `temp:` row (navigate-first create window): no server session
  // yet, so per-row mutations are disabled until it's rekeyed to the real id —
  // otherwise they'd POST to `/v1/sessions/temp:*`. The row still navigates.
  const isProvisionalRow = conversation.provisional === true;
  // Mobile has no real hover, so a tap that navigates would also trip the
  // project flyout's HoverCard and leave it lingering over the chat. Gate the
  // flyout off below the `md` breakpoint (see `projectFlyoutName`).
  const isMobile = useContext(IsMobileContext);
  const narrowActions = useContext(NarrowSessionActionsContext);
  // Center a newly active row (e.g. after navigating to `/c/:id`) if it is offscreen; a fully
  // visible row stays put. A windowed list reveals its own rows, so a remount doesn't scroll.
  const rowRef = useRef<HTMLLIElement>(null);
  const windowed = placement !== undefined;
  useEffect(() => {
    const row = rowRef.current;
    if (!isActive || windowed || !row || isRowFullyVisible(row)) return;
    row.scrollIntoView({ behavior: "smooth", block: "center" });
  }, [isActive, windowed]);
  const measureRow = placement?.measureRef;
  const setPlacedRowRef = useCallback(
    (node: HTMLLIElement | null) => {
      rowRef.current = node;
      measureRow?.(node);
    },
    [measureRow],
  );
  const placementProps = placement && {
    "data-index": placement.index,
    style: virtualRowStyle(placement.top),
  };
  const rename = useRenameConversation();
  // Settings → Appearance can keep Pin and Archive in the menus only.
  const showQuickActions = useSessionRowQuickActions();
  const moveToProject = useMoveToProject();
  const isArchived = conversation.archived === true;
  const [isEditing, setIsEditing] = useState(false);
  // Hold the list's sort order while this row's rename input is open — the
  // pointer usually drifts out of the sidebar during typing, and a reorder
  // then would shuffle rows around (or move + blur) the input. Cleanup covers
  // commit, cancel, and unmount alike. Layout effect (not passive): rename
  // can start with the pointer already outside the list (context menu is a
  // portal), and a passive effect would leave a post-paint frame where churn
  // could reorder — and blur — the just-mounted input before the hold lands.
  const reportRowEditing = useContext(RowEditHoldContext);
  const activateRow = useContext(RowActivationContext);
  useLayoutEffect(() => {
    if (!isEditing) return;
    reportRowEditing(conversation.id, true);
    return () => reportRowEditing(conversation.id, false);
  }, [isEditing, conversation.id, reportRowEditing]);
  // The kebab menu is controlled so the project submenu can close the whole
  // menu after a pick (a plain click inside the submenu wouldn't otherwise).
  const [menuOpen, setMenuOpen] = useState(false);
  const [flyoutOpen, setFlyoutOpen] = useState(false);
  // The narrow panel is mouse-only: keyboard users get the inline actions, so
  // focus never holds it and nothing restores focus into or out of it.
  const [pointerFlyout, setPointerFlyout] = useState(false);
  const [flyoutExpanded, setFlyoutExpanded] = useState(false);
  const inlineMenuOpen = menuOpen && !(narrowActions && pointerFlyout);
  const previousRowMode = useRef("");
  const pointerOnRow = useRef(false);
  const pointerOnPanel = useRef(false);
  const [panelElement, setPanelElement] = useState<HTMLDivElement | null>(null);
  // Native pointer events: React counts the panel's portaled menus as inside it,
  // so moving from the panel into a menu would never register as leaving it.
  useEffect(() => {
    if (!panelElement) return;
    const enter = () => {
      pointerOnPanel.current = true;
    };
    const leave = () => {
      pointerOnPanel.current = false;
    };
    panelElement.addEventListener("pointerenter", enter);
    panelElement.addEventListener("pointerleave", leave);
    return () => {
      panelElement.removeEventListener("pointerenter", enter);
      panelElement.removeEventListener("pointerleave", leave);
      pointerOnPanel.current = false;
    };
  }, [panelElement]);
  const flyoutId = useId();
  const hoverOpenTimer = useRef<number | null>(null);
  const pointerDown = useRef(false);
  const contextMenuOpen = useRef(false);
  const menuOpenRef = useRef(false);
  const restoringMenuFocus = useRef(false);
  const cancelHoverOpen = useCallback(() => {
    if (hoverOpenTimer.current !== null) window.clearTimeout(hoverOpenTimer.current);
    hoverOpenTimer.current = null;
  }, []);
  const hideFlyout = useCallback(() => {
    cancelHoverOpen();
    setFlyoutOpen(false);
    setPointerFlyout(false);
    setFlyoutExpanded(false);
    // Any teardown also closes the panel's menus, so they never reopen inline.
    if (menuOpenRef.current) {
      menuOpenRef.current = false;
      setMenuOpen(false);
    }
  }, [cancelHoverOpen]);
  // Holds: the pointer over the row or panel, or an open panel menu. The menus
  // are non-modal, so pointer enter/leave keep firing while they're open.
  const closePointerFlyout = () => {
    if (pointerOnRow.current || pointerOnPanel.current || contextMenuOpen.current) return;
    hideFlyout();
  };
  const setActionsMenuOpen = (open: boolean) => {
    menuOpenRef.current = open;
    setMenuOpen(open);
    if (!open && narrowActions && pointerFlyout) closePointerFlyout();
  };
  const endPointerPress = useCallback(() => {
    pointerDown.current = false;
    document.removeEventListener("pointerup", endPointerPress);
    document.removeEventListener("pointercancel", endPointerPress);
  }, []);
  // Leaving the hoverable state — mobile, an inline rename, or a live width
  // change that re-bands the row — drops the flyout and its panel mode, menus
  // included, so nothing reopens on the inline kebab.
  useEffect(() => {
    const mode = `${isMobile}:${isEditing}:${narrowActions}`;
    if (previousRowMode.current === mode) return;
    previousRowMode.current = mode;
    cancelHoverOpen();
    if (flyoutOpen) setFlyoutOpen(false);
    if (pointerFlyout) setPointerFlyout(false);
    if (flyoutExpanded) setFlyoutExpanded(false);
    if (menuOpen) {
      menuOpenRef.current = false;
      setMenuOpen(false);
    }
    // The panel's context menu unmounts without calling its close handler.
    if (pointerFlyout) contextMenuOpen.current = false;
  }, [
    isMobile,
    isEditing,
    narrowActions,
    flyoutOpen,
    pointerFlyout,
    flyoutExpanded,
    menuOpen,
    cancelHoverOpen,
  ]);
  useEffect(() => {
    if (!flyoutOpen) return;
    closeOpenSessionFlyout?.();
    // The shared skim handoff refuses while this row's menu is open, so a
    // pointer moving to another row cannot close a flyout under its menu.
    const close = (): boolean => {
      if (menuOpenRef.current || contextMenuOpen.current) return false;
      hideFlyout();
      return true;
    };
    closeOpenSessionFlyout = close;
    openSessionFlyoutExpanded = !pointerFlyout || flyoutExpanded;
    return () => {
      if (closeOpenSessionFlyout === close) {
        closeOpenSessionFlyout = null;
        openSessionFlyoutExpanded = false;
      }
    };
  }, [flyoutOpen, pointerFlyout, flyoutExpanded, hideFlyout]);
  useEffect(
    () => () => {
      cancelHoverOpen();
      endPointerPress();
    },
    [cancelHoverOpen, endPointerPress],
  );
  const gitBranch = conversation.git_branch ?? null;
  // Every row action gates on ownership alone — the sidebar carries no
  // effective-permission level, so rename/share/move/drag are owner-only and
  // non-owners get a read-only row. (Finer-grained edit/manage affordances
  // live on the open-session view, which fetches the caller's real level.)
  const viewerId = useContext(ViewerIdContext);
  const resolvedViewerId = useContext(ResolvedViewerIdContext);
  const isOwner = isOwnedByViewer(conversation, viewerId);
  // When pins hold only the viewer's own sessions, pinning someone else's
  // session is refused, so its row offers no Pin.
  const { pinsIncludeShared, sharedAvailable } = useContext(SidebarConfigContext);
  const canPin = isOwner || (pinsIncludeShared && sharedAvailable);
  // Server-wide sharing kill switch (OMNIGENT_SHARING_MODE=off) reported by
  // /v1/info — disables the row's Share item even for managers. Fail open
  // (share enabled) while the capability probe is still loading. From context.
  const serverInfo = useContext(ServerInfoContext);
  const sharingOff = serverInfo !== "loading" && serverInfo.sharing_mode === "off";
  const canCreateAutomation = canCreateAutomationFromSession({
    info: serverInfo,
    automationsEnabled: serverInfo !== "loading" && serverInfo.automations_enabled !== false,
    conversation,
    isOwner,
  });
  // Single-user mode has no other users to share with, so the Share item is
  // hidden entirely (not just disabled) — mirrors the header Share button.
  const isSingleUser = isSingleUserMode(serverInfo);
  // Gates the kebab's "Stop session" item. `false` = runner known-offline
  // (already stopped — hide the destructive control); `undefined` = not yet
  // observed, don't block. Non-sticky Stop: no "Resume" affordance — the
  // next message relaunches the runner on a live host.
  const runnerOnline = useSessionRunnerOnline(conversation.id);
  const canStop =
    isSessionStoppable({
      labels: conversation.labels,
      hostId: conversation.host_id,
      runnerId: conversation.runner_id,
    }) && runnerOnline !== false;

  // Resolve the current project for the row menu and pinned flyout.
  const projectNamesById = useContext(ProjectNamesContext);
  const firstClassProjectName =
    conversation.project_id != null ? projectNamesById.get(conversation.project_id) : undefined;
  const currentProject = firstClassProjectName ?? null;
  // Pinned sessions are lifted OUT of their project folder into the flat
  // "Pinned" section, so the row no longer shows which project it belongs to.
  // For those rows only, surface the project in a hover flyout. Non-pinned
  // rows already sit inside their project folder, so they don't need it.
  // Mobile has no hover flyout; the native `title` is used instead.
  const projectFlyoutName = !isMobile && isPinned ? currentProject : null;
  const hoverOpenDelay = projectFlyoutName ? 150 : 1000;
  // Projects without a chosen icon use the folder glyph.
  const projectIconsById = useContext(ProjectIconsContext);
  const projectFlyoutIcon =
    conversation.project_id != null
      ? (projectIconsById.get(conversation.project_id) ?? null)
      : null;

  // The title the user just committed. The rename's cache write reaches this
  // row as a prop from the list above, which re-renders a tick after the row's
  // own `setIsEditing(false)` — until then the row would repaint the old name.
  const [pendingTitle, setPendingTitle] = useState<string | null>(null);
  useEffect(() => {
    if (pendingTitle === null) return;
    // Cleared once the prop carries the committed name, or once the PATCH
    // settles — the hook overlays the server's title (or rolls back on
    // failure) before flipping status, so the prop is authoritative by then.
    if (conversation.title === pendingTitle || rename.isSuccess || rename.isError) {
      setPendingTitle(null);
    }
  }, [conversation.title, pendingTitle, rename.isSuccess, rename.isError]);

  const label = pendingTitle ?? conversationDisplayLabel(conversation);
  const {
    setShareOpen,
    setForkOpen,
    setAutomationOpen,
    setStopOpen,
    setDeleteOpen,
    setLeaveOpen,
    runArchive,
    runUnarchive,
    dialogs: actionDialogs,
  } = useSessionActions({
    conversation,
    label,
    viewerId: resolvedViewerId,
    serverInfo,
    // Leaving the open session leaves its view, as ⌘K's actions do.
    onLeave: isActive
      ? (cause) =>
          leaveSessionView(cause, { conversation, source: "sidebar_menu", navigate, queryClient })
      : undefined,
    componentIdPrefix: "sidebar.conversation",
  });
  // Subscribed so the just-recorded optimistic label flips the row
  // immediately instead of at the next conversations poll.
  const optimisticTitle = useOptimisticTitle(conversation.id);
  const isProvisionalLabel =
    pendingTitle === null && conversation.title == null && optimisticTitle !== undefined;
  const hasDraft = useHasSessionDraft(conversation.id);
  const { sessionState, unread, hasUnseenMessages, isMuted, isIdleStopped } =
    useSessionIndicatorState(conversation, isActive);
  const canMarkUnread = !unread;
  // Drafts share the row's trailing indicator slot, but the active session's
  // composer already makes its draft visible. Live session state wins while
  // present; otherwise only an inactive row needs the draft marker.
  const showDraftIndicator = hasDraft && !isActive;
  // The server reports `shared_with_others` only to the owner; absent means not shared.
  // A shared automation run sits among the viewer's own, so it says it's shared too.
  const sharing: SessionSharing | null =
    isOwner && conversation.shared_with_others === true
      ? "with_others"
      : isSharedAutomationRun(conversation, viewerId)
        ? "with_you"
        : null;
  const showSharedIndicator = sharing !== null;
  function renderSessionIndicator() {
    if (sessionState !== null) return <SessionStateBadge state={sessionState} inSidebar />;
    if (isMuted && !showDraftIndicator) {
      return (
        <BellOffIcon
          role="img"
          aria-label="Muted"
          data-testid="conversation-muted-icon"
          className="size-3.5 shrink-0 text-muted-foreground"
        />
      );
    }
    return (
      <span
        role="img"
        aria-label="Draft"
        data-testid="conversation-draft-indicator"
        className="inline-flex h-5 shrink-0 items-center justify-center text-muted-foreground"
      >
        <MessageCircleDashedIcon aria-hidden className="size-3.5" />
      </span>
    );
  }
  const hasSessionIndicator = sessionState !== null || isMuted || showDraftIndicator;
  // The "Show → Updated" timestamp takes the indicator slot only when it's free.
  const show = useContext(SidebarShowContext);
  const showUpdated = show.includes("updated") && !hasSessionIndicator;
  const trailingLayout =
    TRAILING_SLOT_LAYOUT[trailingSlotKind(sessionState, hasSessionIndicator, showUpdated)];
  const showHarness = show.includes("harness");
  const enclosingFolder = useContext(EnclosingProjectFolderContext);
  const resolvedFactoryRole = useFactorySessionRole({
    sidebar: true,
    cacheOnly: isFactorySessionSummary(conversation) || enclosingFolder?.shared === true,
    sessionId: conversation.id,
    projectId: !isOwner || isFeatureEnabled(serverInfo, "factory") ? conversation.project_id : null,
    labels: conversation.labels,
  });
  // A row in its own project's folder already sits under that name; pins, other
  // groupings and runs placed in the automation folder don't.
  const factoryRole =
    resolvedFactoryRole ??
    (conversation.project_id === enclosingFolder?.id
      ? enclosingFolder?.rolesBySessionId.get(conversation.id)
      : null);
  const showRowIcon = showHarness || !!factoryRole;
  const iconInGutter =
    !!factoryRole && enclosingFolder !== null && !enclosingFolder.factory && !showHarness;
  const iconInFlow = showRowIcon && !iconInGutter;
  const inOwnProjectFolder =
    enclosingFolder !== null && sessionBelongsToProject(conversation, enclosingFolder, viewerId);
  const metaProject =
    show.includes("project") && !inOwnProjectFolder && currentProject !== null
      ? { name: currentProject, icon: projectFlyoutIcon }
      : null;
  const metaEnvironment = show.includes("environment") ? (
    <SessionEnvironmentLabel conversation={conversation} hostsById={hostsById} />
  ) : null;
  const metaRepo = show.includes("repo") ? sessionRepoName(conversation) : null;
  const metaBranch = useSessionBranch(conversation, show.includes("branch"));
  // Overlays (checkbox, badges, controls; each also `-translate-y-1/2`) center on
  // the row, or on the title line — padding + half its 20px box — above a meta line.
  const overlayTop =
    metaProject !== null || metaEnvironment !== null || metaRepo !== null || metaBranch !== null
      ? "top-4 md:top-3.5"
      : "top-1/2";

  // Owners' live rows reorder; any row in the same list is a target.
  const canReorder = reorderGroup !== undefined && isOwner && !isArchived;
  const nestMoves = useContext(NestMoveContext);
  const canMoveNest =
    !!nestMoves &&
    isOwner &&
    !isArchived &&
    !conversation.parent_session_id &&
    !hasFixedFactoryProject(conversation);
  const { setNodeRef: setNestNodeRef, isOver: isNestTarget } = useDroppable({
    id: `nest:${conversation.id}`,
    data: { type: "session-nest", destination: conversation },
    disabled: !canMoveNest || !conversation.family,
  });
  const gestureEnabled = !selectionMode && !isEditing && !isProvisionalRow;
  // Every condition that disables the draggable below, so a touch hold never
  // enters a drag phase dnd-kit won't start (which would also block scrolling).
  const dragEnabled =
    gestureEnabled &&
    !isArchived &&
    (isOwner || gridsEnabled) &&
    !((familyIndented || isIndentedSibling(conversation)) && !gridsEnabled && !canMoveNest) &&
    !nestMoves?.saving;
  const storedSwipeActions = useSwipeActions();
  // A Factory role's current session can't be archived from the UI (#19361/#19386),
  // so its archive swipe is inert.
  const swipeActions = useMemo(
    () =>
      roleActionsHidden
        ? {
            left: storedSwipeActions.left === "archive" ? "none" : storedSwipeActions.left,
            right: storedSwipeActions.right === "archive" ? "none" : storedSwipeActions.right,
          }
        : storedSwipeActions,
    [roleActionsHidden, storedSwipeActions],
  );
  const hasSwipeLeft = swipeActions.left !== "none";
  const hasSwipeRight = swipeActions.right !== "none";
  // The sequence's pointerType owns recognition, so hardware capability
  // queries cannot disable the first touch from a newly attached digitizer.
  const swipeEnabled = gestureEnabled && isOwner && (hasSwipeLeft || hasSwipeRight);
  const [rowMenuOpen, setRowMenuOpen] = useState(false);
  const [rowMenuModal, setRowMenuModal] = useState(true);
  const rowLinkRef = useRef<HTMLAnchorElement>(null);
  const touchContextMenuRef = useRef(false);
  const primingContextMenuRef = useRef(false);
  const pendingMenuOpenFrame = useRef<number | null>(null);
  const cancelPendingMenuOpen = useCallback(() => {
    if (pendingMenuOpenFrame.current === null) return;
    cancelAnimationFrame(pendingMenuOpenFrame.current);
    pendingMenuOpenFrame.current = null;
  }, []);
  useEffect(() => cancelPendingMenuOpen, [cancelPendingMenuOpen]);
  const handleRowMenuOpenChange = useCallback(
    (open: boolean) => {
      // A priming dispatch only moves Radix's anchor to the finger.
      if (open && primingContextMenuRef.current) return;
      // A long-press keeps the non-modal menu the row gesture is built around; a native
      // right-click opens the modal menu, as on main, so its release can't pick an item.
      if (open) setRowMenuModal(!touchContextMenuRef.current);
      setRowMenuOpen(open);
      // As handleContextMenuOpenChange does for the controls' menu: an open menu
      // closes the flyout and keeps hover from reopening it.
      contextMenuOpen.current = open;
      if (open) {
        cancelHoverOpen();
        setFlyoutOpen(false);
      } else {
        // A modal menu hands focus back in onCloseAutoFocus, once its scope lets go.
        if (!touchContextMenuRef.current && !rowMenuModal) {
          // Focus returned to the row opens no flyout, as with Radix's own restore.
          restoringMenuFocus.current = true;
          rowLinkRef.current?.focus({ preventScroll: true });
          restoringMenuFocus.current = false;
        }
        touchContextMenuRef.current = false;
      }
    },
    [cancelHoverOpen, rowMenuModal],
  );
  const openContextMenuAt = useCallback(
    (point: { clientX: number; clientY: number }) => {
      touchContextMenuRef.current = true;
      const dispatchContextMenu = () => {
        const event = new MouseEvent("contextmenu", {
          bubbles: true,
          cancelable: true,
          button: 2,
          clientX: point.clientX,
          clientY: point.clientY,
        });
        Object.assign(event, { [ROW_MENU_SYNTHETIC]: true });
        rowLinkRef.current?.dispatchEvent(event);
      };
      // Radix publishes a new anchor point in a passive effect, so opening in
      // the same render paints the menu at (0,0) first. Move it, then open.
      primingContextMenuRef.current = true;
      try {
        dispatchContextMenu();
      } finally {
        primingContextMenuRef.current = false;
      }
      cancelPendingMenuOpen();
      pendingMenuOpenFrame.current = requestAnimationFrame(() => {
        pendingMenuOpenFrame.current = null;
        dispatchContextMenu();
      });
    },
    [cancelPendingMenuOpen],
  );
  const runArchiveRef = useRef(runArchive);
  useEffect(() => {
    runArchiveRef.current = runArchive;
  });
  const handleGestureAction = useCallback(
    (action: Exclude<SwipeAction, "none">) => {
      if (action === "archive") runArchiveRef.current();
      else setDeleteOpen(true);
    },
    [setDeleteOpen],
  );
  const closeContextMenu = useCallback(() => {
    cancelPendingMenuOpen();
    setRowMenuOpen(false);
    // Closing through `open` skips onOpenChange, so clear its hover guard too.
    contextMenuOpen.current = false;
  }, [cancelPendingMenuOpen]);
  const gesture = useRowGesture({
    enabled: gestureEnabled,
    swipeEnabled,
    dragEnabled,
    actions: swipeActions,
    onAction: handleGestureAction,
    onLongPress: openContextMenuAt,
    onDragStart: closeContextMenu,
    onCancel: closeContextMenu,
  });

  // Drag-and-drop: a row is grabbable when the viewer owns it (re-filing is
  // owner-only, like the Move-to-project kebab item), outside selection /
  // archive / rename modes. Dragging it onto a project folder files it there;
  // onto "Chats" unfiles it; onto "Pinned" pins it. The list-level <DndContext>
  // routes the drop; the row only advertises itself and its source project +
  // pinned state via the draggable `data`.
  const {
    listeners: dragListeners,
    setNodeRef: setDragNodeRef,
    isDragging,
  } = useDraggable({
    id: conversation.id,
    data: {
      type: "session",
      label,
      project: currentProject,
      isPinned,
      canManage: isOwner && !familyIndented && !isIndentedSibling(conversation),
      canMoveProject: !isIndentedSibling(conversation) && !hasFixedFactoryProject(conversation),
      canPin: !roleActionsHidden,
      canMoveNest: canMoveNest && nestMoves.canJoin,
      canDetachNest: canMoveNest && !!conversation.family,
      familyId: conversation.family?.id,
      reorderGroup: canReorder ? reorderGroup : undefined,
      reorderIndex,
      rowGesture: gesture.dndData,
    },
    disabled: !dragEnabled,
  });
  const {
    setNodeRef: setSessionOrderNodeRef,
    isOver: isReorderTarget,
    active: reorderDrag,
  } = useDroppable({
    id: `session-order:${conversation.id}`,
    data: { type: "session-order", id: conversation.id, group: reorderGroup },
    disabled: reorderGroup === undefined || isEditing || isProvisionalRow,
  });
  // Like pins, a row dragged down lands below this one; one dragged up, above it.
  let reorderInsertion: "before" | "after" | undefined;
  if (isReorderTarget && reorderIndex !== undefined) {
    const from = reorderDrag?.data.current?.reorderIndex as number;
    reorderInsertion = from < reorderIndex ? "after" : "before";
  }
  // `gesture.listeners` is stable across renders; memoize the composed object
  // so a row render doesn't rebuild the handler set.
  const bindRowGestureListeners = gesture.listeners;
  const rowGestureListeners = useMemo(
    () => bindRowGestureListeners(dragListeners),
    [bindRowGestureListeners, dragListeners],
  );
  // In the Pinned section each row is also a reorder target for other pins.
  const pinOrder = useContext(PinOrderContext);
  const { setNodeRef: setPinOrderNodeRef } = useDroppable({
    id: `pin-order:${conversation.id}`,
    data: { type: "pin-order", id: conversation.id },
    disabled: !pinOrder || !isPinned || !pinOrder.ids.includes(conversation.id),
  });
  // A pin dragged down lands below this row and one dragged up above it; a new
  // pin lands on the side of the row the pointer is on.
  let pinInsertion: "before" | "after" | undefined;
  if (pinOrder?.draggingId && pinOrder.overId === conversation.id) {
    const from = pinOrder.ids.indexOf(pinOrder.draggingId);
    const after = from < 0 ? pinOrder.below : from < pinOrder.ids.indexOf(conversation.id);
    pinInsertion = after ? "after" : "before";
  }
  const insertion = (pinOrder?.draggingId !== conversation.id && pinInsertion) || reorderInsertion;
  // Merge the drag/drop node refs with the row ref used for scroll-into-view.
  const setRowRef = useCallback(
    (node: HTMLLIElement | null) => {
      setPlacedRowRef(node);
      setDragNodeRef(node);
      setPinOrderNodeRef(node);
      setSessionOrderNodeRef(node);
      setNestNodeRef(node);
    },
    [setPlacedRowRef, setDragNodeRef, setPinOrderNodeRef, setSessionOrderNodeRef, setNestNodeRef],
  );
  // Timestamps of the last two clicks this row received, for the dblclick
  // rename guard: the list can reorder between the two clicks of a
  // double-click (an updated_at bump slides another row under the cursor),
  // and only a row that saw both clicks may enter rename.
  const recentClickTimesRef = useRef<number[]>([]);
  // The rename shortcut edits this row, like its Rename menu item, while the
  // row is on screen; otherwise the header title takes the edit.
  const canRenameInline = isOwner && !isProvisionalRow && !selectionMode;
  useEffect(() => {
    if (!canRenameInline) return;
    return registerSidebarRename(conversation.id, () => {
      const row = rowRef.current;
      if (!row?.isConnected || isInClosedSidebar(row)) return false;
      if (!isEditing) setIsEditing(true);
      return true;
    });
  }, [canRenameInline, conversation.id, isEditing]);

  if (isEditing) {
    return (
      <li ref={setPlacedRowRef} className={cn(familyIndented && "ml-6")} {...placementProps}>
        <SidebarEditRow
          // Same gutter as the row's title: pl-7 + the input's px-1 match the row's pl-8.
          className={familyExpanded !== undefined ? "pl-7" : undefined}
          // Prefer the just-committed name so a rename reopened before the
          // prop catches up starts from what the row shows.
          initialTitle={pendingTitle ?? conversation.title ?? ""}
          maxLength={USER_SESSION_TITLE_MAX_CHARS}
          onCommit={(title) => {
            // Bail on no-op edits so we don't fire an unnecessary PATCH.
            const trimmed = title.trim();
            if (trimmed && trimmed !== (pendingTitle ?? conversation.title ?? "")) {
              // Set with the same event as `setIsEditing` so both land in one
              // render: the row swaps the input for the new name directly.
              setPendingTitle(trimmed);
              rename.mutate({ id: conversation.id, title: trimmed });
            }
            setIsEditing(false);
          }}
          onCancel={() => setIsEditing(false)}
        />
      </li>
    );
  }

  // Shared by the kebab dropdown and the right-click context menu so the two
  // menus render identical items. `setMenuOpen` is supplied per-call (the
  // controlled kebab passes the real setter; the uncontrolled context menu a
  // no-op — Radix closes it on select).
  const menuItemProps = {
    conversation,
    sessionShortcuts,
    onNavigate: onClick,
    isPinned,
    isArchived,
    isOwner,
    sharingOff,
    isSingleUser,
    canStop,
    canMarkUnread,
    currentProject,
    onTogglePinned: canPin ? onTogglePinned : undefined,
    onMarkUnread: () => markConversationUnread(conversation.id, conversation.updated_at),
    onMarkRead: () => markConversationRead(conversation.id, conversation.updated_at),
    onProjectAssigned,
    moveToProject,
    setShareOpen,
    setForkOpen,
    canCreateAutomation,
    setAutomationOpen,
    setIsEditing,
    setStopOpen,
    setDeleteOpen,
    setLeaveOpen,
    runArchive,
    reorder: canReorder && !isProvisionalRow ? { previousId, nextId } : undefined,
  };

  const familyDetail =
    familyNestedCount || familyParentTitle !== undefined ? (
      <SessionFamilyDetail nestedCount={familyNestedCount} parentTitle={familyParentTitle} />
    ) : null;

  const rowText = (
    <>
      {/* Row 1: the session name. Working, needs-approval, unseen, and draft
          markers render in the shared trailing indicator slot below. */}
      <div className="flex w-full items-center">
        <span
          className={cn(
            "relative min-w-0 truncate",
            // The optimistic first-prompt label is a placeholder until the
            // server's title lands — dim it so it doesn't read as final.
            isProvisionalLabel && "italic text-muted-foreground",
            (conversation.nested_draft_source_id ||
              conversation.project_draft_name !== undefined) &&
              "italic",
            (isMuted || isIdleStopped) && "text-muted-foreground",
          )}
        >
          {label}
          {hasUnseenMessages && <span className="sr-only"> (unread)</span>}
          {isIdleStopped && <span className="sr-only">Agent stopped after being idle</span>}
        </span>
        {familyMenuCount !== undefined && (
          <span
            data-testid="session-row-family-count"
            className="ml-1.5 shrink-0 text-xs text-muted-foreground tabular-nums"
          >
            +{familyMenuCount}
            <span className="sr-only"> nested {familyMenuCount === 1 ? "agent" : "agents"}</span>
          </span>
        )}
      </div>
      {/* Row 2: the "Show" metadata, each part omitted when it has no value. */}
      <SessionMetaLine
        project={metaProject}
        environment={metaEnvironment}
        repo={metaRepo}
        branch={metaBranch}
      />
    </>
  );

  let rowHref = `/c/${conversation.id}`;
  if (selectionMode) rowHref = "#";
  else if (conversation.nested_draft_source_id) {
    rowHref = `/?sibling=${encodeURIComponent(conversation.nested_draft_source_id)}`;
  } else if (conversation.project_draft_name !== undefined) {
    rowHref = `/?project=${encodeURIComponent(conversation.project_draft_name)}`;
  }

  const rowIcon = (
    <span
      className={cn(
        "flex size-4 shrink-0 items-center justify-center",
        iconInGutter && "absolute top-0.5",
        iconInGutter && (selectionMode ? "-left-12" : "-left-6"),
      )}
    >
      {factoryRole ? (
        <FactoryAvatar name={factoryRole.name} colorKey={factoryRole.id} className="size-4" />
      ) : (
        <SessionHarnessIcon conversation={conversation} testId="session-row-harness" withFallback />
      )}
    </span>
  );

  // The clickable row surface. Extracted so it can be rendered bare (selection
  // mode) or wrapped in the right-click ContextMenuTrigger below.
  const rowLink = (
    <div className="relative">
      {familyExpanded && <span aria-hidden="true" className={SIDEBAR_FAMILY_STEM} />}
      {familyExpanded !== undefined && (
        <button
          type="button"
          aria-label={familyExpanded ? "Collapse session family" : "Expand session family"}
          aria-expanded={familyExpanded}
          onClick={onToggleFamily}
          className={cn(
            "absolute top-1/2 left-2 z-10 -translate-y-1/2 rounded p-0.5",
            // Touch fills the row's leading gutter, so a near-miss tap toggles instead of opening the row.
            "max-md:inset-y-0 max-md:left-0 max-md:grid max-md:w-8 max-md:translate-y-0 max-md:place-items-center max-md:p-0",
            !selectionMode && isActive
              ? "text-[var(--sidebar-active-foreground)]"
              : "text-muted-foreground hover:text-foreground",
          )}
        >
          {familyExpanded ? (
            <ListChevronsDownUpIcon aria-hidden className="size-3.5" />
          ) : (
            <ListChevronsUpDownIcon aria-hidden className="size-3.5" />
          )}
        </button>
      )}
      <Link
        ref={rowLinkRef}
        to={rowHref}
        componentId="sidebar.conversation_switcher"
        aria-describedby={
          !isMobile && flyoutOpen && (!pointerFlyout || flyoutExpanded) ? flyoutId : undefined
        }
        aria-keyshortcuts={
          shortcutSlot !== undefined
            ? sessionNumberAriaShortcut(SESSION_HOTKEY_DIGITS[shortcutSlot])
            : undefined
        }
        // Grids own a mouse drag; a claimed touch gesture owns the finger. Otherwise the
        // link keeps its native drag, as on main.
        draggable={gridsEnabled || gesture.phase !== "idle" ? false : undefined}
        onDragStart={gridsEnabled ? (event) => event.preventDefault() : undefined}
        onContextMenu={(e) => {
          if (isDragging) e.preventDefault();
        }}
        onKeyDown={gesture.clearClickSuppression}
        className={cn(
          SIDEBAR_ROW,
          "relative flex text-left text-foreground transition-colors",
          // With the harness icon the row takes a project row's shape: a leading
          // icon centered against the title and meta column.
          iconInFlow ? "items-center" : "flex-col justify-center",
          SIDEBAR_HOVER_HIGHLIGHT,
          // Full width (not 100%+1rem) so the highlight stays inset from the
          // right edge, aligning with the project/folder rows above.
          // The focus outline sits inside the row: the swipe clip would cut an
          // outset ring.
          "w-full focus-visible:outline-offset-[-2px]",
          // Touch reaches the row menu by long press.
          "mobile-touch-target pointer-coarse:select-none [-webkit-touch-callout:none]",
          familyExpanded !== undefined && "pl-8",
          // Mobile drops the pin + kebab (see the trailing controls below), so it
          // reserves only what the badge needs — the same width desktop uses at
          // rest, before hover reveals the controls.
          !selectionMode &&
            (showSharedIndicator ? trailingLayout.sharedReserve : trailingLayout.reserve),
          // The narrowed reserve must track exactly when the trailing controls
          // appear and the state marker fades — both keyed on `:focus-visible`.
          // `focus-within` also fires for a plain click, which shrank the reserve
          // on the selected row while the marker stayed put, sliding the title
          // under it.
          !selectionMode && "md:group-has-[:focus-visible]:pr-20",
          !selectionMode && !narrowActions && "md:group-hover:pr-20",
          !selectionMode && inlineMenuOpen && "md:pr-20",
          // Same room as the hover controls, so a held hint never covers the title.
          shortcutSlot !== undefined && "group-has-[[data-session-shortcut-hint]]:pr-20",
          selectionMode && "pr-2 pl-8",
          !selectionMode && isActive && SIDEBAR_ACTIVE_HIGHLIGHT,
          !selectionMode && !isActive && inActiveGrid && SIDEBAR_GRID_MEMBER_HIGHLIGHT,
          !selectionMode && gridSelected && SIDEBAR_GRID_SELECTED_RING,
          selectionMode && isSelected && SIDEBAR_ACTIVE_HIGHLIGHT,
        )}
        onFocus={() => {
          // Provisional rows have no hover card to describe the link.
          if (
            !isMobile &&
            !isProvisionalRow &&
            !pointerDown.current &&
            !restoringMenuFocus.current
          ) {
            cancelHoverOpen();
            if (narrowActions) {
              if (pointerFlyout) {
                // The panel hands the row to the keyboard; the details card
                // follows the usual delay, cancelling the panel's timer.
                setPointerFlyout(false);
                setFlyoutOpen(false);
              } else if (flyoutOpen) {
                return;
              }
              hoverOpenTimer.current = window.setTimeout(() => {
                hoverOpenTimer.current = null;
                setFlyoutOpen(true);
              }, hoverOpenDelay);
            } else {
              setFlyoutOpen(true);
            }
          }
        }}
        onBlur={() => {
          if (narrowActions && !pointerFlyout) cancelHoverOpen();
        }}
        onClick={(e) => {
          cancelHoverOpen();
          if (narrowActions && pointerFlyout) {
            if (flyoutExpanded) setFlyoutExpanded(false);
          } else setFlyoutOpen(false);
          recentClickTimesRef.current = [
            ...recentClickTimesRef.current.slice(-1),
            performance.now(),
          ];
          // Swallow the click that trails a resolved touch gesture.
          if (gesture.consumeClick()) {
            e.preventDefault();
            return;
          }
          if (selectionMode) {
            e.preventDefault();
            e.stopPropagation();
            onToggleSelected(conversation.id, e.shiftKey);
            return;
          }
          activateRow(conversation.id, e, rowHref);
          onClick(e);
        }}
        onDoubleClick={(e) => {
          if (selectionMode) return;
          if (!isOwner) return;
          if (isProvisionalRow) return; // no rename before the real session exists
          e.preventDefault();
          // The dblclick's own second click was already recorded above, so
          // exactly ONE recent click means the first click landed on a different
          // row — the list reordered mid-double-click and renaming here would
          // hit the wrong session. Zero recent clicks (synthetic dblclick with
          // no click events, e.g. in tests) stays allowed.
          const now = performance.now();
          const recent = recentClickTimesRef.current.filter(
            (t) => now - t <= DOUBLE_CLICK_PAIR_WINDOW_MS,
          );
          if (recent.length === 1) return;
          setIsEditing(true);
        }}
        title={isMobile ? (conversation.title ?? conversation.id) : undefined}
      >
        {iconInGutter ? (
          <div className="relative flex w-full min-w-0">
            {rowIcon}
            <div className="flex min-w-0 flex-1 flex-col justify-center gap-2">{rowText}</div>
          </div>
        ) : showRowIcon ? (
          <>
            {rowIcon}
            <div className="flex min-w-0 flex-1 flex-col justify-center gap-2">{rowText}</div>
          </>
        ) : (
          rowText
        )}
      </Link>
    </div>
  );

  // Provisional rows only support local actions until the session exists.
  if (isProvisionalRow) {
    const draftSourceId = conversation.nested_draft_source_id;
    return (
      <li
        ref={setPlacedRowRef}
        {...placementProps}
        data-sidebar-session-id={conversation.family ? conversation.id : undefined}
        data-sibling-session={familyIndented ? "true" : undefined}
        className={cn("group relative", familyIndented && "ml-6")}
      >
        {familyIndented && (
          <>
            <span aria-hidden="true" className={SIDEBAR_FAMILY_LINE} />
            <span aria-hidden="true" className={SIDEBAR_FAMILY_BRANCH} />
          </>
        )}
        {draftSourceId && !selectionMode ? (
          <ContextMenu>
            <ContextMenuTrigger asChild>{rowLink}</ContextMenuTrigger>
            <ContextMenuContent className="min-w-44">
              <ContextMenuItem
                variant="destructive"
                onSelect={() => {
                  if (discardNestedSessionDraft(queryClient, conversation.id) && isActive) {
                    navigate(`/c/${draftSourceId}`);
                  }
                }}
              >
                <Trash2Icon className="size-3.5" />
                Delete draft
              </ContextMenuItem>
            </ContextMenuContent>
          </ContextMenu>
        ) : (
          rowLink
        )}
        {shortcutSlot !== undefined && (
          <SessionShortcutHint slot={shortcutSlot} overlayTop={overlayTop} />
        )}
      </li>
    );
  }

  // The panel is mouse-only: closing its menus never moves focus into it.
  const keepFocusOutOfPanel = (event: Event) => event.preventDefault();
  const handleMenuCloseAutoFocus = () => {
    restoringMenuFocus.current = true;
    // Radix restores focus synchronously, before the next keyboard event.
    queueMicrotask(() => {
      restoringMenuFocus.current = false;
    });
  };
  const handleContextMenuOpenChange = (open: boolean) => {
    contextMenuOpen.current = open;
    if (open) {
      cancelHoverOpen();
      setFlyoutOpen(false);
    }
  };
  const renderContextMenu = (trigger: ReactNode) => (
    <ContextMenu modal={rowMenuModal} open={rowMenuOpen} onOpenChange={handleRowMenuOpenChange}>
      <ContextMenuTrigger asChild>{trigger}</ContextMenuTrigger>
      <ContextMenuContent
        className="min-w-44 touch-pan-y select-none"
        onCloseAutoFocus={(event) => {
          if (!rowMenuModal) {
            handleMenuCloseAutoFocus();
            return;
          }
          // The modal scope has released focus by now; hand it to the row link.
          event.preventDefault();
          restoringMenuFocus.current = true;
          rowLinkRef.current?.focus({ preventScroll: true });
          restoringMenuFocus.current = false;
        }}
      >
        <ConversationMenuItems
          components={contextBundle}
          setMenuOpen={() => {}}
          {...menuItemProps}
        />
      </ContextMenuContent>
    </ContextMenu>
  );
  const handlePanelContextMenuOpenChange = (open: boolean) => {
    contextMenuOpen.current = open;
    if (!open && narrowActions && pointerFlyout) closePointerFlyout();
  };
  // `md:inline-flex` (not `md:block`) keeps the Button's flex icon centering.
  const rowActionVisibility = (inPanel: boolean) => {
    if (inPanel) return "inline-flex";
    if (!narrowActions) return ROW_CONTROL_CLASS;
    if (pointerFlyout) return "hidden md:inline-flex md:opacity-0 md:pointer-events-none";
    return cn(
      "hidden md:inline-flex md:opacity-0",
      // Hidden buttons pass clicks through to the row; keyboard focus reveals them.
      "md:pointer-events-none",
      "md:group-has-[:focus-visible]:opacity-100 md:group-has-[:focus-visible]:pointer-events-auto",
      "md:group-has-[[data-testid=conversation-actions][aria-expanded=true]]:opacity-100 md:group-has-[[data-testid=conversation-actions][aria-expanded=true]]:pointer-events-auto",
    );
  };
  const renderRowActions = (inPanel: boolean) => (
    <ContextMenu
      modal={inPanel ? false : undefined}
      onOpenChange={inPanel ? handlePanelContextMenuOpenChange : handleContextMenuOpenChange}
    >
      <ContextMenuTrigger asChild>
        <div
          data-testid={inPanel ? undefined : "conversation-row-controls"}
          className={cn(
            "flex items-center gap-0.5",
            !inPanel && "-translate-y-1/2 absolute right-1",
            !inPanel && overlayTop,
            !inPanel && "group-has-[[data-session-shortcut-hint]]:hidden",
            !inPanel && narrowActions && "md:pointer-events-none",
            // Only a touchscreen can land a finger on the faded controls; a mouse keeps them hit-testable.
            !inPanel &&
              !narrowActions &&
              "md:any-pointer-coarse:pointer-events-none md:any-pointer-coarse:group-hover:pointer-events-auto md:any-pointer-coarse:group-has-[:focus-visible]:pointer-events-auto md:any-pointer-coarse:group-has-[[data-testid=conversation-actions][aria-expanded=true]]:pointer-events-auto",
          )}
        >
          {/* Archived rows omit the pin entirely: pinning is meaningless there
              (archive outranks pin), so there's no pin action even on hover. */}
          {showQuickActions &&
            canPin &&
            !isArchived &&
            !roleActionsHidden &&
            !familyIndented &&
            !isIndentedSibling(conversation) && (
              <Tooltip disableHoverableContent>
                <TooltipContent
                  shortcut={
                    sessionShortcuts.has("toggle-pin-session") ? PIN_SESSION_KEYS : undefined
                  }
                >
                  {pinTooltip}
                </TooltipContent>
                <TooltipTrigger asChild>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon-xs"
                    aria-label={isPinned ? "Unpin conversation" : "Pin conversation"}
                    data-testid="quick-pin-conversation"
                    aria-disabled={pinSaving || (!isPinned && atPinCap)}
                    className={cn(
                      "text-muted-foreground transition-opacity",
                      rowActionVisibility(inPanel),
                    )}
                    onClick={(e) => {
                      // Keep the toggle click off the surrounding Link (no navigation).
                      e.preventDefault();
                      e.stopPropagation();
                      if (pinSaving) return;
                      onTogglePinned(conversation.id);
                    }}
                  >
                    {isPinned ? (
                      <PinOffIcon className="size-3.5" data-icon-size="14" />
                    ) : (
                      <PinIcon className="size-3.5" data-icon-size="14" />
                    )}
                  </Button>
                </TooltipTrigger>
              </Tooltip>
            )}
          {/* Archive is owner-only, same as the kebab's Archive item; non-owners
              don't get the quick affordance and instead see that item disabled
              with an explanation. */}
          {showQuickActions && isOwner && !roleActionsHidden && (
            <Tooltip disableHoverableContent>
              <TooltipContent
                shortcut={
                  sessionShortcuts.has("archive-session") ? ARCHIVE_SESSION_KEYS : undefined
                }
              >
                {isArchived ? "Unarchive" : "Archive"}
              </TooltipContent>
              <TooltipTrigger asChild>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon-xs"
                  aria-label={isArchived ? "Unarchive conversation" : "Archive conversation"}
                  data-testid="quick-archive-conversation"
                  className={cn(
                    "text-muted-foreground transition-opacity",
                    rowActionVisibility(inPanel),
                  )}
                  onClick={(e) => {
                    // Keep the toggle click off the surrounding Link (no navigation).
                    e.preventDefault();
                    e.stopPropagation();
                    if (!isArchived) {
                      runArchive();
                    } else {
                      runUnarchive();
                    }
                  }}
                >
                  {isArchived ? (
                    <ArchiveRestoreIcon className="size-3.5" data-icon-size="14" />
                  ) : (
                    <ArchiveIcon className="size-3.5" data-icon-size="14" />
                  )}
                </Button>
              </TooltipTrigger>
            </Tooltip>
          )}

          <DropdownMenu
            modal={inPanel ? false : undefined}
            open={menuOpen && (inPanel || !pointerFlyout)}
            onOpenChange={(open) => {
              setActionsMenuOpen(open);
              if (open && !inPanel) {
                cancelHoverOpen();
                setFlyoutOpen(false);
              }
            }}
          >
            <DropdownMenuTrigger asChild>
              <Button
                type="button"
                variant="ghost"
                size="icon-xs"
                aria-label="Conversation actions"
                data-testid="conversation-actions"
                // Desktop-only (the chat header menu covers mobile); `aria-expanded`
                // keeps the inline copy visible while its menu is open.
                className={cn(
                  "text-muted-foreground transition-opacity",
                  rowActionVisibility(inPanel),
                  !inPanel && "md:aria-expanded:opacity-100",
                  !inPanel && narrowActions && "md:aria-expanded:pointer-events-auto",
                )}
                onClick={(e) => {
                  // Keep the trigger click from bubbling into the Link.
                  e.preventDefault();
                  e.stopPropagation();
                }}
              >
                <MoreHorizontalIcon className="size-3.5" data-icon-size="14" />
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent
              align="end"
              className="min-w-44"
              onCloseAutoFocus={inPanel ? keepFocusOutOfPanel : handleMenuCloseAutoFocus}
            >
              <ConversationMenuItems
                components={dropdownBundle}
                setMenuOpen={setActionsMenuOpen}
                {...menuItemProps}
              />
            </DropdownMenuContent>
          </DropdownMenu>
        </div>
      </ContextMenuTrigger>
      <ContextMenuContent
        className="min-w-44"
        onCloseAutoFocus={inPanel ? keepFocusOutOfPanel : handleMenuCloseAutoFocus}
      >
        <ConversationMenuItems
          components={contextBundle}
          setMenuOpen={() => {}}
          {...menuItemProps}
        />
      </ContextMenuContent>
    </ContextMenu>
  );

  const swipingAction: SwipeAction =
    gesture.dx < 0
      ? (gesture.actions?.left ?? swipeActions.left)
      : gesture.dx > 0
        ? (gesture.actions?.right ?? swipeActions.right)
        : "none";
  const isSwiping = gesture.dx !== 0 && swipingAction !== "none";
  const swipeCommitted = Math.abs(gesture.dx) >= ROW_SWIPE_COMMIT_PX;
  const ownsPointer = gesture.phase === "armed" || gesture.phase === "drag";
  // Chrome samples touch-action at pointerdown, so a direction granted to the
  // browser is lost to the recognizer for the whole stream — cede only the
  // inert horizontal direction, never one with a configured action. CSS pan
  // directions name the SCROLL direction, the reverse of finger travel
  // (Chromium requires kPanLeft for deltaX>0, i.e. a rightward finger), so a
  // left action — fired by a leftward finger = a rightward pan — must
  // withhold pan-right and may cede pan-left, and vice versa.
  //
  // This must be a single composed `touch-action` VALUE, applied inline:
  // Tailwind's `touch-pan-y` + `touch-pan-left` are same-property utilities
  // that don't compose — stylesheet order picks one, so the one-sided grant
  // never reached the browser as `pan-y pan-left`.
  const swipeTouchAction = !swipeEnabled
    ? undefined
    : hasSwipeLeft && hasSwipeRight
      ? "pan-y"
      : hasSwipeLeft
        ? "pan-y pan-left"
        : "pan-y pan-right";

  const rowContents = (
    <div
      onPointerEnter={(event) => {
        if (event.pointerType === "touch" || isMobile) return;
        pointerOnRow.current = true;
        // Back on its own row from the panel: keep the panel and its running delay.
        if (narrowActions && pointerFlyout && flyoutOpen) return;
        // A keyboard-focused inline action keeps the row; the mouse doesn't hide it.
        if (narrowActions && event.currentTarget.querySelector("button:focus-visible")) return;
        if (
          !menuOpen &&
          !contextMenuOpen.current &&
          !pointerDown.current &&
          event.currentTarget.contains(event.target as Node)
        ) {
          cancelHoverOpen();
          if (narrowActions) {
            // The panel opens at once; the shared skim swap carries over the
            // previous flyout's expansion, else the details follow the delay.
            const expanded = closeOpenSessionFlyout !== null && openSessionFlyoutExpanded;
            // A previous row's open menu refuses the swap, keeping its panel.
            if (closeOpenSessionFlyout?.() === false) return;
            setPointerFlyout(true);
            setFlyoutExpanded(expanded);
            setFlyoutOpen(true);
            if (!expanded) {
              hoverOpenTimer.current = window.setTimeout(() => {
                hoverOpenTimer.current = null;
                setFlyoutExpanded(true);
              }, hoverOpenDelay);
            }
          } else {
            hoverOpenTimer.current = window.setTimeout(
              () => {
                hoverOpenTimer.current = null;
                setFlyoutOpen(true);
              },
              closeOpenSessionFlyout ? 0 : hoverOpenDelay,
            );
          }
        }
      }}
      onPointerLeave={() => {
        pointerOnRow.current = false;
        // Narrow panel: the details delay keeps running onto the panel; Radix's
        // own close delay covers the row↔panel crossing.
        if (!(narrowActions && pointerFlyout)) cancelHoverOpen();
      }}
      onBlur={(event) => {
        // React's synthetic defaultPrevented makes Radix composeEventHandlers
        // skip HoverCardTrigger's close-on-blur, keeping the panel up.
        if (narrowActions && pointerFlyout) event.preventDefault();
      }}
      onPointerDown={(event) => {
        if (event.currentTarget.contains(event.target as Node)) {
          cancelHoverOpen();
          // The pointer stays on a clicked narrow row, so its panel folds back
          // to the actions instead of closing.
          if (narrowActions && pointerFlyout) {
            if (flyoutExpanded) setFlyoutExpanded(false);
          } else setFlyoutOpen(false);
          pointerDown.current = true;
          document.addEventListener("pointerup", endPointerPress);
          document.addEventListener("pointercancel", endPointerPress);
        }
      }}
    >
      {familyIndented && (
        <>
          <span aria-hidden="true" className={SIDEBAR_FAMILY_LINE} />
          <span aria-hidden="true" className={SIDEBAR_FAMILY_BRANCH} />
        </>
      )}
      {/* Clip the hint to the vacated strip so it cannot overlap the moving
          surface. The threshold also scales the glyph, avoiding a color-only cue.
          Action colors switch immediately so reversals cannot inherit the old color. */}
      <div className="relative overflow-hidden">
        {isSwiping && (
          <div
            aria-hidden
            data-testid="conversation-swipe-reveal"
            className={cn(
              "pointer-events-none absolute inset-y-0 flex items-center justify-center overflow-hidden rounded-[var(--radius-otto-sm)]",
              swipingAction === "delete"
                ? swipeCommitted
                  ? "bg-destructive/20 text-destructive"
                  : "bg-destructive/10 text-destructive/70"
                : swipeCommitted
                  ? "bg-accent text-accent-foreground"
                  : "bg-accent/50 text-accent-foreground/70",
            )}
            style={
              gesture.dx > 0 ? { left: 0, width: gesture.dx } : { right: 0, width: -gesture.dx }
            }
          >
            <span
              className={cn(
                "flex items-center transition-transform",
                swipeCommitted ? "motion-safe:scale-110" : "motion-safe:scale-100",
              )}
            >
              {swipingAction === "delete" ? (
                <Trash2Icon className="size-4" />
              ) : isArchived ? (
                // Archiving toggles, so on an archived row the gesture restores —
                // mirror the kebab's Unarchive glyph rather than promising a re-archive.
                <ArchiveRestoreIcon className="size-4" />
              ) : (
                <ArchiveIcon className="size-4" />
              )}
            </span>
          </div>
        )}
        <div
          data-testid="conversation-swipe-surface"
          className={cn(
            "relative w-full",
            isSwiping && "rounded-[var(--radius-otto-sm)] bg-sidebar",
            // Transition only at rest, so the row eases back when the gesture
            // ends but tracks the finger 1:1 while swiping.
            gesture.dx === 0 && "transition-transform duration-200",
          )}
          style={{ transform: `translateX(${gesture.dx}px)` }}
        >
          {insertion && (
            <span
              data-testid={pinInsertion ? "pin-order-insertion" : "session-order-insertion"}
              className="pointer-events-none absolute inset-x-0 z-10 h-0.5 bg-primary"
              style={insertion === "before" ? { top: 0 } : { bottom: 0 }}
            />
          )}
          {selectionMode ? rowLink : renderContextMenu(rowLink)}
          {selectionMode ? (
            <span
              className={cn(
                "-translate-y-1/2 pointer-events-none absolute left-2 flex items-center",
                overlayTop,
              )}
            >
              {isSelected ? (
                <SquareCheckIcon className="size-4 text-primary" />
              ) : (
                <SquareIcon className="size-4 text-muted-foreground" />
              )}
            </span>
          ) : hasSessionIndicator ? (
            <span
              className={cn(
                SESSION_STATE_SLOT_CLASS,
                !narrowActions && SESSION_STATE_SLOT_WIDE_CLASS,
                overlayTop,
                "right-1",
                // The wide "awaiting" pill keeps its natural width; every other
                // marker (running/starting/unseen dot, or the draft pencil) sits in
                // the fixed centered box so it lines up under the kebab.
                isDotMarker(sessionState) && SESSION_STATE_DOT_SLOT_CLASS,
              )}
            >
              {renderSessionIndicator()}
            </span>
          ) : showUpdated ? (
            <span
              data-testid="session-row-updated"
              className={cn(
                SESSION_STATE_SLOT_CLASS,
                !narrowActions && SESSION_STATE_SLOT_WIDE_CLASS,
                overlayTop,
                "right-2 text-sm text-muted-foreground",
              )}
            >
              <SessionUpdatedLabel updatedAt={conversation.updated_at} />
            </span>
          ) : null}
          {!selectionMode && sharing !== null && (
            <span
              role="img"
              // The row's hover surface carries the visible explanation.
              aria-label={SESSION_SHARING_LABEL[sharing]}
              // Shares the state slot's classes so it fades on every trigger the
              // badge does (hover, focus, open menu, shortcut hint).
              className={cn(
                SESSION_STATE_SLOT_CLASS,
                !narrowActions && SESSION_STATE_SLOT_WIDE_CLASS,
                SESSION_STATE_DOT_SLOT_CLASS,
                "shrink-0 text-muted-foreground",
                overlayTop,
                trailingLayout.sharedIcon,
              )}
            >
              <UsersIcon className="size-3.5" aria-hidden="true" />
            </span>
          )}
          {/* Trailing controls (pin + kebab) share one absolutely-positioned flex
          row, so their spacing is defined once (gap-0.5) and stays aligned
          with the project-folder header actions, which use the same pattern.
          The kebab is the rightmost child (pinned to right-1); the pin sits a
          gap to its left. Hidden entirely while selecting (bulk mode owns the
          row controls). */}
          {!selectionMode && renderRowActions(false)}
          {shortcutSlot !== undefined && (
            <SessionShortcutHint slot={shortcutSlot} overlayTop={overlayTop} />
          )}
        </div>
      </div>
    </div>
  );

  const flyoutDetails = projectFlyoutName ? (
    <PinnedProjectFlyoutContent
      embedded={narrowActions && pointerFlyout}
      id={flyoutId}
      title={conversation.title ?? conversation.id}
      projectName={projectFlyoutName}
      projectIcon={projectFlyoutIcon}
      gitBranch={gitBranch}
      hasError={sessionState?.kind === "error"}
      shared={sharing}
      familyDetail={familyDetail}
    />
  ) : (
    <SessionTooltipContent
      embedded={narrowActions && pointerFlyout}
      id={flyoutId}
      conversation={conversation}
      hostsById={hostsById}
      hasError={sessionState?.kind === "error"}
      shared={sharing}
      familyDetail={familyDetail}
      familyParentId={familyParentId}
    />
  );

  return (
    // Drag props on the <li> so the whole row is grabbable; `isDragging` dims
    // it. `setRowRef` merges the drag node ref with the scroll-into-view ref.
    <li
      ref={setRowRef}
      {...placementProps}
      data-sidebar-session-id={conversation.id}
      data-testid="conversation-swipe-frame"
      // A leftward swipe here runs the row's action, not the drawer's swipe-to-close.
      {...{ [OWNS_LEFT_SWIPE_ATTRIBUTE]: swipeEnabled && hasSwipeLeft ? "" : undefined }}
      {...rowGestureListeners}
      onContextMenuCapture={(e) => {
        if (!(ROW_MENU_SYNTHETIC in e.nativeEvent)) touchContextMenuRef.current = false;
      }}
      onFocusCapture={(event) => {
        // Keyboard focus (not a click's) in the row itself, not its portaled panel
        // or dialogs, hands the row from the panel to the inline actions.
        if (
          narrowActions &&
          pointerFlyout &&
          !pointerDown.current &&
          !restoringMenuFocus.current &&
          event.currentTarget.contains(event.target as Node)
        ) {
          hideFlyout();
        }
      }}
      onContextMenu={(e) => {
        if (ROW_MENU_SYNTHETIC in e.nativeEvent) return;
        if (ownsPointer || isDragging) e.preventDefault();
      }}
      className={cn(
        "group relative",
        familyIndented && "ml-6",
        isDragging && "opacity-40",
        isNestTarget && DROP_TARGET_HIGHLIGHT,
        gesture.phase === "armed" && "z-10 motion-safe:scale-[1.01] shadow-sm",
        ownsPointer && "touch-none",
      )}
      data-sibling-session={familyIndented || undefined}
      // Keep vertical scrolling native while claiming the horizontal axis for
      // the swipe: without this the browser can take the horizontal pan (or
      // back-navigation gesture) and cancel the gesture mid-drag. Only where
      // a swipe can actually fire, so rows without one keep default behavior.
      // Inline style, not utility classes — see the swipeTouchAction comment.
      // A windowed row keeps its placement style (position/top) underneath.
      style={
        !ownsPointer && swipeTouchAction
          ? { ...placementProps?.style, touchAction: swipeTouchAction }
          : placementProps?.style
      }
    >
      <HoverCard
        open={!isMobile && flyoutOpen}
        onOpenChange={(open) => {
          // Only the row's hover timer and link focus open the card. Radix
          // asks to close after its close delay; an open panel menu may veto.
          if (!open) {
            if (narrowActions && pointerFlyout) {
              if (menuOpen || contextMenuOpen.current) return;
              hideFlyout();
              return;
            }
            cancelHoverOpen();
            setFlyoutOpen(false);
          }
        }}
        closeDelay={150}
      >
        <HoverCardTrigger asChild>{rowContents}</HoverCardTrigger>
        {narrowActions && pointerFlyout ? (
          <HoverCardContent
            asChild
            side="right"
            align="start"
            sideOffset={0}
            data-testid="session-actions-panel"
            // A press or focus on its own row doesn't dismiss it; the row's handlers decide.
            onInteractOutside={(event) => {
              if (rowRef.current?.contains(event.target as Node)) event.preventDefault();
            }}
            className={cn(
              "menu-surface w-fit p-1.5 ring-0 data-open:animate-none",
              flyoutExpanded && "w-72",
            )}
          >
            <div ref={setPanelElement}>
              {renderRowActions(true)}
              {flyoutExpanded && flyoutDetails}
            </div>
          </HoverCardContent>
        ) : (
          flyoutDetails
        )}
      </HoverCard>
      {actionDialogs}
    </li>
  );
}

// The `conversation` fields the row renders. The comparator below compares
// these (not object identity), so a live-updates merge that only touches an
// unrendered field (e.g. an updated_at bump) doesn't re-render the row.
// Keep in sync with the row + its helpers (conversationDisplayLabel,
// getSessionState, isOwnedByViewer, isSessionStoppable, isSessionIdleStopped).
// Liveness and `created_at` are rendered indirectly — the idle-stopped
// dimming reads them — and a runner's idle shutdown changes them without any
// other field moving.
const RENDERED_CONVERSATION_FIELDS: readonly (keyof Conversation)[] = [
  "id",
  "title",
  "archived",
  "status",
  "updated_at",
  "git_branch",
  "host_id",
  "runner_id",
  "project_id",
  "owner",
  "pending_elicitations_count",
  "background_work_running",
  "blocked_on",
  "provisional",
  "nested_draft_source_id",
  "project_draft_name",
  "shared_with_others",
  "family",
  "runner_online",
  "host_online",
  "created_at",
];

function conversationRenderEqual(a: Conversation, b: Conversation): boolean {
  if (a === b) return true;
  for (const key of RENDERED_CONVERSATION_FIELDS) {
    if (a[key] !== b[key]) return false;
  }
  // `labels` is an object; compare by value (rename/project moves ride here).
  return JSON.stringify(a.labels) === JSON.stringify(b.labels);
}

// Memoized with a render-field comparator (not shallow identity): a row
// re-renders only when its displayed data or `isActive` changes. Handler props
// are stabilized at the list owner so they don't defeat it.
const ConversationRow = memo(ConversationRowImpl, (prev, next) => {
  return (
    prev.familyIndented === next.familyIndented &&
    prev.familyExpanded === next.familyExpanded &&
    prev.familyNestedCount === next.familyNestedCount &&
    prev.familyMenuCount === next.familyMenuCount &&
    prev.familyParentTitle === next.familyParentTitle &&
    prev.familyParentId === next.familyParentId &&
    prev.isActive === next.isActive &&
    prev.inActiveGrid === next.inActiveGrid &&
    prev.gridSelected === next.gridSelected &&
    prev.gridsEnabled === next.gridsEnabled &&
    prev.isPinned === next.isPinned &&
    prev.shortcutSlot === next.shortcutSlot &&
    prev.selectionMode === next.selectionMode &&
    prev.isSelected === next.isSelected &&
    prev.onClick === next.onClick &&
    prev.onTogglePinned === next.onTogglePinned &&
    prev.onToggleSelected === next.onToggleSelected &&
    prev.onProjectAssigned === next.onProjectAssigned &&
    prev.reorderGroup === next.reorderGroup &&
    prev.previousId === next.previousId &&
    prev.nextId === next.nextId &&
    prev.reorderIndex === next.reorderIndex &&
    prev.placement?.index === next.placement?.index &&
    prev.placement?.top === next.placement?.top &&
    prev.placement?.measureRef === next.placement?.measureRef &&
    conversationRenderEqual(prev.conversation, next.conversation)
  );
});

/**
 * The New session row's chord, shown on hover, keyboard focus, or while the command
 * modifier is held (with the numbered rows' chips). Only it subscribes to the hold.
 */
function NewSessionShortcutHint() {
  const held = useCommandHoldStore((state) => state.held);
  return (
    <CompactShortcutKeys
      keys={newSessionShortcutKeys()}
      className={cn(
        "pointer-events-none absolute top-1/2 right-2 -translate-y-1/2 opacity-0 transition-opacity group-focus-visible/new-session:opacity-100 [&_kbd]:w-auto [&_kbd]:min-w-4 [&_kbd]:px-0.5 [&_kbd]:font-sans [&_kbd]:text-[10px] md:group-hover/new-session:opacity-100",
        held && "opacity-100",
      )}
    />
  );
}

/**
 * Jump-number chip for a numbered row, shown only while the command modifier is
 * held. It subscribes to the hold store alone, so a hold re-renders the chips,
 * not the list. The row hides its trailing controls while a chip is mounted.
 */
function SessionShortcutHint({ slot, overlayTop }: { slot: number; overlayTop: string }) {
  const held = useCommandHoldStore((state) => state.held);
  if (!held) return null;
  return (
    <span
      data-session-shortcut-hint
      className={cn("-translate-y-1/2 pointer-events-none absolute right-1", overlayTop)}
    >
      <CompactShortcutKeys
        keys={sessionNumberShortcutKeys(SESSION_HOTKEY_DIGITS[slot])}
        className="[&_kbd]:w-auto [&_kbd]:min-w-4 [&_kbd]:px-0.5 [&_kbd]:font-sans [&_kbd]:text-[10px]"
      />
    </span>
  );
}

/**
 * Hover flyout body for a pinned, project-owned conversation row.
 *
 * Pinning lifts a session out of its project folder into the flat "Pinned"
 * section, dropping the visual project cue the folder provided. Hovering the
 * row surfaces it again: the session title, project name, and optional branch.
 * Uses a Cursor-style placement (right / top-aligned) and the muted,
 * small-icon foreground used elsewhere in the sidebar.
 */
function PinnedProjectFlyoutContent({
  id,
  title,
  projectName,
  projectIcon,
  gitBranch,
  hasError,
  shared,
  familyDetail,
  embedded,
}: {
  id: string;
  title: string;
  projectName: string;
  projectIcon: string | null;
  gitBranch: string | null;
  hasError: boolean;
  shared: SessionSharing | null;
  familyDetail?: ReactNode;
  embedded?: boolean;
}) {
  return (
    <SessionDetailsSurface
      id={id}
      role="tooltip"
      embedded={embedded}
      testId="pinned-project-flyout"
      className="w-64"
    >
      {/* Titles have no length cap (server + rename input are unbounded), so
          clamp to 3 wrapped lines to keep the card tidy — full text stays in
          the DOM. */}
      <p className="sidebar-compact-text line-clamp-3 font-medium">{title}</p>
      <p className="mt-1 flex items-center gap-1.5 text-sm text-muted-foreground">
        <ProjectRowIcon icon={projectIcon} />
        <span className="truncate">{projectName}</span>
      </p>
      {gitBranch && (
        <p
          data-testid="pinned-project-flyout-branch"
          className="mt-1 flex items-center gap-1.5 text-sm text-muted-foreground"
        >
          <GitBranchIcon aria-hidden className="size-3.5 shrink-0" />
          <span className="truncate">{gitBranch}</span>
        </p>
      )}
      {familyDetail && <SessionTooltipDetailsBlock>{familyDetail}</SessionTooltipDetailsBlock>}
      {shared !== null && <SessionSharedHint sharing={shared} />}
      {hasError && <SessionErrorHint />}
    </SessionDetailsSurface>
  );
}

function ProjectCopyLinkMenuItem({
  components: C,
  projectName,
  projectId,
}: {
  components: MenuComponents;
  projectName: string;
  projectId: string | null;
}) {
  const rebasePath = useRebasePath();
  return (
    <C.Item
      data-testid="copy-project-link"
      onSelect={() =>
        copyLinkWithToast(
          getShareableAppLink(
            projectHomePath(projectName),
            rebasePath,
            projectId ? new URLSearchParams({ [PROJECT_ID_PARAM]: projectId }) : undefined,
          ),
        )
      }
    >
      <LinkIcon className="size-3.5" />
      Copy link
    </C.Item>
  );
}

function SharedProjectMenu({ projectName, projectId }: { projectName: string; projectId: string }) {
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size="icon-xs"
          aria-label={`Project actions for ${projectName}`}
          data-testid="shared-project-actions"
          className="text-muted-foreground transition-opacity md:opacity-0 md:focus-visible:opacity-100 md:group-hover/header:opacity-100 md:group-has-[[data-state=open]]/header:opacity-100"
          onClick={(event) => event.stopPropagation()}
        >
          <MoreHorizontalIcon className="size-3.5" data-icon-size="14" />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" className="min-w-40">
        <ProjectCopyLinkMenuItem
          components={dropdownBundle}
          projectName={projectName}
          projectId={projectId}
        />
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

function ProjectFolderActions({
  projectName,
  projectId,
  onNavigate,
  actions,
}: {
  projectName: string;
  projectId: string | null;
  onNavigate: (e: MouseEvent<HTMLAnchorElement>) => void;
  actions: ProjectFolderMenuActions;
}) {
  return (
    <div className="flex items-center gap-0.5">
      <Tooltip>
        <TooltipTrigger asChild>
          <Button
            asChild
            variant="ghost"
            size="icon-xs"
            aria-label={`New session in ${projectName}`}
            data-testid="project-new-session"
            className="hidden text-muted-foreground md:flex"
          >
            <Link
              to={`/?project=${encodeURIComponent(projectName)}`}
              onClick={(e) => {
                e.stopPropagation();
                onNavigate(e);
              }}
            >
              <MessageCirclePlusIcon className="size-3.5" data-icon-size="14" />
            </Link>
          </Button>
        </TooltipTrigger>
        <TooltipContent side="bottom">New session in project</TooltipContent>
      </Tooltip>
      <ProjectFolderMenu
        projectName={projectName}
        projectId={projectId}
        onNavigate={onNavigate}
        actions={actions}
      />
    </div>
  );
}

// ── ProjectFolderMenu ─────────────────────────────────────────────────────────

/** The menu body shared by the project-folder kebab and context menu. */
function ProjectFolderMenuItems({
  components: C,
  projectName,
  projectId,
  onNavigate,
  actions,
  hideNewSessionOnDesktop = false,
}: {
  components: MenuComponents;
  projectName: string;
  /** Names the project in its copied link, so the link opens it even beside a same-named one. */
  projectId: string | null;
  onNavigate: (e: MouseEvent<HTMLAnchorElement>) => void;
  actions: ProjectFolderMenuActions;
  hideNewSessionOnDesktop?: boolean;
}) {
  const { onMenuOpen, onMenuClose } = actions;
  useEffect(() => {
    onMenuOpen();
    return onMenuClose;
  }, [onMenuOpen, onMenuClose]);

  return (
    <>
      <C.Item
        asChild
        data-testid="project-new-session-menu"
        className={hideNewSessionOnDesktop ? "md:hidden" : undefined}
      >
        <Link
          to={`/?project=${encodeURIComponent(projectName)}`}
          onClick={(e) => {
            e.stopPropagation();
            onNavigate(e);
          }}
        >
          <MessageCirclePlusIcon className="size-3.5" />
          New session
        </Link>
      </C.Item>
      <C.Item data-testid="rename-project" onSelect={actions.openRename}>
        <PencilIcon className="size-3.5" />
        Rename project
      </C.Item>
      <C.Item data-testid="project-settings" onSelect={actions.openSettings}>
        <Settings2Icon className="size-3.5" />
        Project settings
      </C.Item>
      <ProjectCopyLinkMenuItem components={C} projectName={projectName} projectId={projectId} />
      {actions.mute && (
        <C.Item
          data-testid="mute-project"
          disabled={actions.mute.disabled}
          onSelect={actions.mute.toggle}
        >
          {actions.mute.muted ? (
            <BellIcon className="size-3.5" />
          ) : (
            <BellOffIcon className="size-3.5" />
          )}
          {actions.mute.muted ? "Unmute project" : "Mute project"}
        </C.Item>
      )}
      {actions.ordering && (
        <C.Sub>
          <C.SubTrigger data-testid="move-project">
            <ArrowUpDownIcon className="size-3.5" />
            Move
          </C.SubTrigger>
          <C.SubContent>
            {PROJECT_MOVE_DESTINATIONS.map((destination) => (
              <C.Item
                key={destination}
                disabled={
                  actions.ordering!.disabled ||
                  (destination === "up" || destination === "top"
                    ? actions.ordering!.first
                    : actions.ordering!.last)
                }
                onSelect={() => actions.ordering!.move(destination)}
              >
                {PROJECT_MOVE_MENU_LABELS[destination]}
              </C.Item>
            ))}
          </C.SubContent>
        </C.Sub>
      )}
      <C.Separator />
      <C.Item data-testid="delete-project" variant="destructive" onSelect={actions.openDelete}>
        <Trash2Icon className="size-3.5" />
        Delete project
      </C.Item>
    </>
  );
}

export interface ProjectFolderMenuActions {
  ordering?: {
    disabled: boolean;
    first: boolean;
    last: boolean;
    move: (destination: "up" | "down" | "top" | "bottom") => void;
  };
  /** Mute or unmute every session in the project; absent on servers that can't store it. */
  mute?: { muted: boolean; disabled: boolean; toggle: () => void };
  openRename: () => void;
  openSettings: () => void;
  openDelete: () => void;
  onMenuOpen: () => void;
  onMenuClose: () => void;
  onCloseAutoFocus: (event: Event) => void;
}

/** Owns the dialogs and mutations shared by the project-folder menus and the project home. */
export function useProjectFolderMenu(
  projectName: string,
  projectId: string | null,
  icon?: string | null,
  onRenamed?: (oldName: string, newName: string) => void,
  onDeleted?: () => void,
): { actions: ProjectFolderMenuActions; dialogs: ReactNode } {
  const [menuOpen, setMenuOpen] = useState(false);
  const [deleteOpen, setDeleteOpen] = useState(false);
  // Set once the first Delete click finds members whose agents are working.
  const [deleteRunningCount, setDeleteRunningCount] = useState<number | null>(null);
  const [deleteTicketCount, setDeleteTicketCount] = useState<number | "unknown" | null>(null);
  const [deleteTicketsRemaining, setDeleteTicketsRemaining] = useState<number | null>(null);
  const [renameOpen, setRenameOpen] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [emojiOpen, setEmojiOpen] = useState(false);
  const [renameValue, setRenameValue] = useState(projectName);
  const renameInputRef = useRef<HTMLInputElement>(null);
  const menuOpenedDialogRef = useRef(false);
  // The icon staged in the rename modal, committed only on Confirm:
  //   undefined = untouched (show the saved icon), string = a picked emoji,
  //   null = staged removal. Reset to `undefined` each time the modal opens.
  const [pendingIcon, setPendingIcon] = useState<string | null | undefined>(undefined);
  const deleteProject = useDeleteProject();
  const renameProject = useRenameProject();
  const updateConfig = useUpdateProjectConfig();
  // Fetch the full config only while the menu or rename modal is open, so we can
  // merge the icon onto the other stored defaults (host / workspace / agent)
  // without a per-folder request on every sidebar render — and without wiping
  // those defaults on save.
  const { data: iconConfig, isError: iconConfigError } = useProjectConfig(
    menuOpen || renameOpen ? projectId : null,
  );
  // Merge icon changes only after the full config has loaded.
  const configReady = iconConfig !== undefined;
  const savedIcon = iconConfig !== undefined ? iconConfig?.icon : icon;
  // What the modal's tile shows: the staged pick when touched, else the saved
  // icon. `null` (staged removal) renders as the empty folder.
  const displayIcon = pendingIcon !== undefined ? pendingIcon : savedIcon;

  const info = useServerInfo();
  const muteSupported = info !== "loading" && info.project_mute === true;
  const projectMuted = useMutedProjects().some((project) => project.id === projectId);
  const saveConfig = updateConfig.mutate;
  const mute = useMemo<ProjectFolderMenuActions["mute"]>(() => {
    if (!muteSupported) return undefined;
    return {
      muted: projectMuted,
      // Like the icon, the mute merges onto the whole config the PATCH replaces.
      disabled: !configReady,
      toggle: () => {
        if (!configReady || projectId === null) return;
        const config = { ...(iconConfig ?? {}) };
        if (projectMuted) delete config.muted;
        else config.muted = true;
        saveConfig(
          { id: projectId, name: projectName, config },
          {
            onError: () =>
              showToast(
                projectMuted ? "Couldn't unmute the project." : "Couldn't mute the project.",
              ),
          },
        );
      },
    };
  }, [muteSupported, projectMuted, configReady, iconConfig, projectId, projectName, saveConfig]);

  const baseActions = useMemo<ProjectFolderMenuActions>(
    () => ({
      openRename: () => {
        menuOpenedDialogRef.current = true;
        setRenameValue(projectName);
        setPendingIcon(undefined);
        setRenameOpen(true);
      },
      openSettings: () => {
        menuOpenedDialogRef.current = true;
        setSettingsOpen(true);
      },
      openDelete: () => {
        menuOpenedDialogRef.current = true;
        setDeleteRunningCount(null);
        setDeleteTicketCount(null);
        setDeleteTicketsRemaining(null);
        setDeleteOpen(true);
      },
      onMenuOpen: () => {
        menuOpenedDialogRef.current = false;
        setMenuOpen(true);
      },
      onMenuClose: () => setMenuOpen(false),
      onCloseAutoFocus: (event) => {
        // The dialog owns focus; restoring the menu trigger reselects typed text.
        if (menuOpenedDialogRef.current) event.preventDefault();
      },
    }),
    [projectName],
  );
  // Kept apart so the menu's open/close callbacks stay stable as the mute loads.
  const actions = useMemo(
    () => (mute ? { ...baseActions, mute } : baseActions),
    [baseActions, mute],
  );

  function deleteDescription() {
    if (deleteTicketCount !== null)
      return (
        <DialogDescription>
          This permanently deletes{" "}
          {deleteTicketCount === "unknown"
            ? "all"
            : deleteTicketCount >= 5000
              ? "5,000+"
              : deleteTicketCount}{" "}
          tickets and their comments and activity, deletes the project, and archives its sessions.
          Ticket deletion cannot be undone.
          {deleteRunningCount !== null && " Working agents will also be stopped."}
        </DialogDescription>
      );
    if (deleteRunningCount === null)
      return (
        <DialogDescription>
          This deletes the project{" "}
          <span className="rounded bg-muted px-1 py-0.5 font-mono text-[0.95em] break-all">
            {projectName}
          </span>{" "}
          and archives <span className="font-medium">all of its sessions</span>. Their history is
          kept. You can find and restore them anytime from Settings.
        </DialogDescription>
      );
    return (
      <DialogDescription data-testid="delete-project-running-warning">
        {deleteRunningCount === 1 ? "1 session in " : `${deleteRunningCount} sessions in `}
        <span className="rounded bg-muted px-1 py-0.5 font-mono text-[0.95em] break-all">
          {projectName}
        </span>{" "}
        {deleteRunningCount === 1
          ? "has an agent still working. Deleting the project archives it, which stops its agent."
          : "have agents still working. Deleting the project archives them, which stops their agents."}
      </DialogDescription>
    );
  }

  function deleteConfirmLabel() {
    if (deleteTicketCount !== null) return "Delete tickets and project";
    if (deleteRunningCount !== null) return "Delete anyway";
    return "Delete project";
  }

  const dialogs = (
    <>
      <Dialog open={renameOpen} onOpenChange={setRenameOpen}>
        <DialogContent
          onClick={(e) => e.stopPropagation()}
          onOpenAutoFocus={(e) => {
            e.preventDefault();
            renameInputRef.current?.focus();
            renameInputRef.current?.select();
          }}
          // emoji-mart preventDefaults the pointer event, so Radix's own
          // outside-dismissal never fires for clicks elsewhere in the modal.
          // Catch them in the capture phase and close the picker ourselves,
          // unless the pointer is inside the picker or on its trigger tile.
          onPointerDownCapture={(e) => {
            if (!emojiOpen) return;
            const target = e.target as Element;
            if (
              target.closest('[data-slot="popover-content"]') ||
              target.closest('[data-testid="rename-project-icon"]')
            )
              return;
            setEmojiOpen(false);
          }}
        >
          <DialogHeader>
            <DialogTitle>Rename project</DialogTitle>
          </DialogHeader>
          {/* A <form> so Enter in the input submits natively (Radix Dialog
              doesn't wrap children in one) instead of relying on a manual
              key handler + button lookup. */}
          <form
            onSubmit={async (e) => {
              e.preventDefault();
              const newName = renameValue.trim();
              const nameChanged = newName !== "" && newName !== projectName;
              const iconChanged = pendingIcon !== undefined && pendingIcon !== (savedIcon ?? null);
              // Only the icon write needs a loaded config to merge onto; a
              // name-only rename must proceed even if the config fetch failed.
              if (projectId === null || (iconChanged && !configReady)) return;
              try {
                // Rename before saving the staged icon.
                let targetId = projectId;
                if (nameChanged) {
                  targetId = await renameProject.mutateAsync({
                    id: projectId,
                    oldName: projectName,
                    newName,
                  });
                  onRenamed?.(projectName, newName);
                }
                if (iconChanged) {
                  const next = { ...(iconConfig ?? {}) };
                  if (pendingIcon === null) delete next.icon;
                  else next.icon = pendingIcon;
                  await updateConfig.mutateAsync({
                    id: targetId,
                    name: nameChanged ? newName : projectName,
                    config: next,
                  });
                }
              } catch {
                // Mutation errors stay visible in the dialog for retry.
                return;
              }
              setRenameOpen(false);
              setMenuOpen(false);
            }}
          >
            {/* One combined control: emoji tile (left) + name (right) share a
                single border, so it reads as a single input. The tile opens a
                picker popover; the pick is staged and committed on Confirm. */}
            <div className="flex items-stretch overflow-hidden rounded-lg border border-input">
              <Popover open={emojiOpen} onOpenChange={setEmojiOpen}>
                <PopoverTrigger asChild>
                  <button
                    type="button"
                    aria-label="Change project icon"
                    data-testid="rename-project-icon"
                    disabled={!configReady}
                    className={cn(
                      "flex size-[38px] shrink-0 cursor-pointer items-center justify-center outline-none transition-colors disabled:cursor-default disabled:opacity-50",
                      displayIcon ? "bg-muted" : "bg-tag-pink",
                    )}
                  >
                    {displayIcon ? (
                      <span className="text-xl leading-none">{displayIcon}</span>
                    ) : (
                      <SmilePlusIcon className="size-4 text-brand-accent" />
                    )}
                  </button>
                </PopoverTrigger>
                <PopoverContent
                  align="start"
                  // Publish the collision-aware available viewport height (Radix
                  // exposes it as a CSS var), less the optional "Remove icon"
                  // header and capped at the picker's natural size, so the
                  // .emoji-picker-popover rule in index.css shrinks emoji-mart to
                  // fit — it then scrolls its grid internally (nav + search
                  // pinned) instead of clipping on short screens.
                  collisionPadding={8}
                  style={
                    {
                      "--emoji-picker-height": `min(420px, calc(var(--radix-popover-content-available-height) - ${displayIcon ? "38px" : "0px"}))`,
                    } as CSSProperties
                  }
                  className="emoji-picker-popover flex max-h-[var(--radix-popover-content-available-height)] w-auto flex-col overflow-hidden p-0"
                  // The rename Dialog's scroll lock (react-remove-scroll)
                  // preventDefaults wheel events over the picker — it can't see
                  // emoji-mart's scroll region inside shadow DOM. Stop the wheel
                  // from reaching the document-level lock so the grid scrolls.
                  onWheel={(e) => e.stopPropagation()}
                  // Nested in the rename Dialog, emoji-mart's own focus handling
                  // swallows Radix's default outside-pointer dismissal, so a
                  // click elsewhere in the modal wouldn't close the picker.
                  // Close it explicitly on any outside interaction.
                >
                  {displayIcon ? (
                    <div className="shrink-0 border-b p-1">
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        className="w-full justify-start"
                        data-testid="rename-project-remove-icon"
                        onClick={() => {
                          setPendingIcon(null);
                          setEmojiOpen(false);
                        }}
                      >
                        <Trash2Icon className="size-3.5" />
                        Remove icon
                      </Button>
                    </div>
                  ) : null}
                  <EmojiPicker
                    onSelect={(native) => {
                      setPendingIcon(native);
                      setEmojiOpen(false);
                    }}
                  />
                </PopoverContent>
              </Popover>
              <input
                ref={renameInputRef}
                className="w-full bg-transparent px-3 py-2 text-ui outline-none"
                value={renameValue}
                onChange={(e) => setRenameValue(e.target.value)}
              />
            </div>
            {iconConfigError && (
              <p className="text-ui text-destructive" role="alert">
                Couldn&apos;t load this project&apos;s icon settings. You can still rename it;
                changing the icon is unavailable until this loads.
              </p>
            )}
            {(renameProject.isError || updateConfig.isError) && (
              <p className="text-ui text-destructive" role="alert">
                {((renameProject.error ?? updateConfig.error) as Error).message}
              </p>
            )}
            <DialogFooter className="border-t-0 bg-transparent">
              <Button
                type="button"
                variant="ghost"
                onClick={() => setRenameOpen(false)}
                disabled={renameProject.isPending || updateConfig.isPending}
              >
                Cancel
              </Button>
              <Button
                type="submit"
                data-testid="rename-project-confirm"
                loading={renameProject.isPending || updateConfig.isPending}
                disabled={renameValue.trim() === ""}
                componentId="sidebar.project.rename"
              >
                Confirm
              </Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>
      {/* Mount the settings dialog only while open — like the row share modal,
          it runs a full hook tree even when closed. */}
      {settingsOpen && projectId !== null && (
        <ProjectSettingsDialog
          open={settingsOpen}
          onOpenChange={(o) => {
            setSettingsOpen(o);
            if (!o) setMenuOpen(false);
          }}
          projectId={projectId}
          projectName={projectName}
        />
      )}
      <Dialog
        open={deleteOpen}
        onOpenChange={(open) => {
          if (!deleteProject.isPending) setDeleteOpen(open);
        }}
      >
        <DialogContent onClick={(e) => e.stopPropagation()}>
          <DialogHeader>
            <DialogTitle>Delete project?</DialogTitle>
            {deleteDescription()}
          </DialogHeader>
          {deleteProject.isError && (
            <p className="text-ui text-destructive" role="alert">
              {deleteProject.error instanceof Error
                ? deleteProject.error.message
                : "Project deletion failed. Try again to continue."}
            </p>
          )}
          {deleteTicketsRemaining !== null && (
            <p role="status">
              {deleteTicketsRemaining >= 5000 ? "5,000+" : deleteTicketsRemaining} tickets remaining
            </p>
          )}
          <DialogFooter className="border-t-0 bg-transparent">
            <Button
              type="button"
              variant="ghost"
              onClick={() => setDeleteOpen(false)}
              disabled={deleteProject.isPending}
            >
              Cancel
            </Button>
            <Button
              type="button"
              variant="destructive"
              loading={deleteProject.isPending}
              onClick={() => {
                if (projectId === null) return;
                setDeleteTicketsRemaining(null);
                deleteProject.mutate(
                  {
                    id: projectId,
                    name: projectName,
                    ...(deleteRunningCount !== null ? { stopRunning: true } : {}),
                    ...(deleteTicketCount !== null
                      ? { deleteTickets: true, onTicketProgress: setDeleteTicketsRemaining }
                      : {}),
                  },
                  {
                    onSuccess: (result) => {
                      if (result.status === "needs_running_confirmation") {
                        setDeleteRunningCount(result.runningCount);
                        return;
                      }
                      if (result.status === "needs_ticket_confirmation") {
                        setDeleteTicketCount(result.ticketCount);
                        return;
                      }
                      setDeleteOpen(false);
                      setMenuOpen(false);
                      onDeleted?.();
                    },
                  },
                );
              }}
            >
              {deleteConfirmLabel()}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );

  return { actions, dialogs };
}

function ProjectFolderMenu({
  projectName,
  projectId,
  onNavigate,
  actions,
}: {
  projectName: string;
  projectId: string | null;
  onNavigate: (e: MouseEvent<HTMLAnchorElement>) => void;
  actions: ProjectFolderMenuActions;
}) {
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size="icon-xs"
          aria-label={`Project actions for ${projectName}`}
          data-testid="project-actions"
          className="text-muted-foreground"
          onClick={(e) => e.stopPropagation()}
        >
          <MoreHorizontalIcon className="size-3.5" data-icon-size="14" />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent
        align="end"
        className="min-w-40"
        onCloseAutoFocus={actions.onCloseAutoFocus}
      >
        <ProjectFolderMenuItems
          components={dropdownBundle}
          hideNewSessionOnDesktop
          projectName={projectName}
          projectId={projectId}
          onNavigate={onNavigate}
          actions={actions}
        />
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

function NestPickerMenu({
  components: C,
  conversation,
  canMove,
  close,
}: {
  components: MenuComponents;
  conversation: Conversation;
  canMove: boolean;
  close: () => void;
}) {
  const nests = useContext(NestMoveContext)!;
  const viewerId = useContext(ViewerIdContext);
  const [search, setSearch] = useState("");
  const query = useDebouncedValue(search.trim(), 300);
  const result = useSessionSearch(query, "title", {
    enabled: nests.canJoin,
    includeArchived: false,
    limit: 20,
  });
  const destinations = nests.canJoin
    ? nestDestinations({
        conversation,
        loaded: nests.destinations,
        searchHits:
          query === search.trim() ? (result.data?.pages.flatMap((p) => p.data) ?? []) : [],
        search,
        viewerId,
      })
    : [];
  const select = (destination: Conversation | null) => {
    if (!canMove) return;
    nests.move(conversation.id, destination);
    close();
  };
  return (
    <>
      <div className="flex items-center gap-2 border-b px-2 py-1.5">
        <SearchIcon className="size-3.5 shrink-0 text-muted-foreground" />
        <input
          aria-label="Search nests"
          placeholder="Search nests"
          value={search}
          onChange={(event) => setSearch(event.target.value)}
          onKeyDown={(event) => event.stopPropagation()}
          className="w-full bg-transparent text-sm outline-none placeholder:text-muted-foreground"
        />
      </div>
      <div className="max-h-48 overflow-y-auto">
        {destinations.map((row) => (
          <C.Item
            key={row.family!.id}
            disabled={nests.saving}
            textValue={nestLabel(row)}
            onSelect={() => select(row)}
          >
            <GitBranchIcon className="size-3.5" />
            {nestLabel(row)}
          </C.Item>
        ))}
        {!destinations.length && !result.isFetching && query === search.trim() && (
          <p className="px-2 py-2 text-sm text-muted-foreground">No other nests</p>
        )}
        {result.isFetching && <p className="px-2 py-2 text-sm text-muted-foreground">Searching…</p>}
        {(result.hasNextPage || result.isError) && (
          <C.Item
            onSelect={(event) => {
              event.preventDefault();
              void (result.isError ? result.refetch() : result.fetchNextPage());
            }}
          >
            {result.isError ? "Retry" : "Show more"}
          </C.Item>
        )}
      </div>
      {conversation.family && (
        <div className="border-t pt-1">
          <C.Item disabled={nests.saving} onSelect={() => select(null)}>
            Remove from nest
          </C.Item>
        </div>
      )}
    </>
  );
}

// ── ProjectPickerMenu ─────────────────────────────────────────────────────────

/**
 * Project picker rendered as the body of a {@link DropdownMenuSubContent}.
 *
 * Lives inside the kebab menu's submenu flyout rather than a separate popover —
 * that avoids the open/dismiss race that made a standalone popover flash open
 * and vanish. The search / new-project inputs stop key events from bubbling so
 * the menu's built-in typeahead and arrow-key navigation don't hijack typing.
 */
function ProjectPickerMenu({
  components: C,
  currentProject,
  onSelect,
}: {
  components: MenuComponents;
  currentProject: string | null;
  onSelect: (project: string) => void;
}) {
  const { data: projects = [] } = useProjects();
  const createProject = useCreateProject({ retryRateLimited: false });
  const createQueryClient = useQueryClient();
  const [search, setSearch] = useState("");

  const trimmed = search.trim();
  const filtered = projectsMatching(projects, search);
  // Offer create only when the typed name isn't already an exact project.
  const canCreate = canCreateProject(projects, search);
  const currentProjectIcon = projects.find((p) => p.name === currentProject)?.icon;

  // Keep keystrokes inside the inputs from reaching the menu's typeahead /
  // navigation handlers (which would otherwise steal letters and arrows).
  const swallowKeys = (e: KeyboardEvent<HTMLInputElement>) => e.stopPropagation();

  return (
    <>
      {/* Combobox-style search: a leading magnifier inside a borderless input,
          with a divider beneath separating it from the results. */}
      <div className="flex items-center gap-2 border-b px-2 py-1.5">
        <SearchIcon className="size-3.5 shrink-0 text-muted-foreground" />
        <input
          className="w-full bg-transparent text-sm outline-none placeholder:text-muted-foreground"
          placeholder="Search or create project"
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          onKeyDown={swallowKeys}
        />
      </div>
      <div className="max-h-48 overflow-y-auto">
        {filtered.map((p) => (
          <C.Item
            key={p.name}
            className="px-2 py-1"
            textValue={p.name}
            onSelect={() => onSelect(p.name)}
          >
            <ProjectRowIcon icon={p.icon} />
            <span className="flex-1 truncate text-left">{p.name}</span>
            {currentProject === p.name && (
              <CheckMarkIcon className="size-3.5 shrink-0 text-primary" />
            )}
          </C.Item>
        ))}
        {filtered.length === 0 && !canCreate && (
          <p className="px-2 py-1.5 text-sm text-muted-foreground">No projects yet.</p>
        )}
      </div>
      {canCreate && (
        <div className="border-t pt-1">
          <C.Item
            className="px-2 py-1"
            disabled={createProject.isPending}
            onSelect={async () => {
              try {
                const project = await createProject
                  .mutateAsync({ name: trimmed })
                  .catch(async (error: unknown) => {
                    const recovered = await projectAfterCreateConflict(trimmed, error);
                    void createQueryClient.invalidateQueries({ queryKey: ["projects"] });
                    return recovered;
                  });
                onSelect(project.name);
              } catch (error) {
                showToast(
                  `Couldn't create the project: ${error instanceof Error ? error.message : String(error)}`,
                );
              }
            }}
          >
            <PlusIcon className="size-3.5 shrink-0 text-muted-foreground" />
            Create{" "}
            <span className="truncate rounded bg-muted px-1 py-0.5 font-mono text-[0.95em]">
              {trimmed}
            </span>
          </C.Item>
        </div>
      )}
      {currentProject && (
        <div className="border-t pt-1">
          <C.Item
            className="px-2 py-1"
            textValue={`Remove from ${currentProject}`}
            onSelect={() => onSelect("")}
          >
            <ProjectRowIcon icon={currentProjectIcon} />
            Remove from{" "}
            <span className="rounded bg-muted px-1 py-0.5 font-mono text-[0.95em]">
              {currentProject}
            </span>
          </C.Item>
        </div>
      )}
    </>
  );
}

function BulkActionBar({
  selectedIds,
  allConversations,
  onDeselectAll,
  onExit,
  onProjectAssigned,
}: {
  selectedIds: Set<string>;
  allConversations: Conversation[];
  onDeselectAll: () => void;
  onExit: () => void;
  onProjectAssigned?: (projectName: string) => void;
}) {
  const hasFixedFactoryProject = useFactorySessionProjectFixed();
  const factoryOn = useFactoryFeature();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const quickPick = useQuickPickPaletteEnabled();
  const { conversationId: activeId } = useParams<{ conversationId: string }>();
  const bulkArchive = useBulkArchiveConversations();
  const archivePrompt = useArchivePrompt();
  const bulkDelete = useBulkDeleteConversations();
  const bulkMove = useBulkMoveToProject();
  const { data: projects = [] } = useProjects();
  const { viewerId } = useSidebarData();

  const selectedConversations = useMemo(
    () => allConversations.filter((c) => selectedIds.has(c.id)),
    [allConversations, selectedIds],
  );

  // Subscribed so the read-state action below flips read↔unread the moment
  // the mirror is written (e.g. a background turn lighting a selected row's
  // dot while the bar is open). Computed per render — the selection is small.
  useUnseenTick();
  // Mirrors the row menu's read-state action (active-row suppression included).
  // Muted rows can be marked read but are never flagged unread.
  const unreadSelected = selectedConversations.filter(
    (c) =>
      isConversationUnseen(c.id, c.updated_at, c.status) &&
      (c.id !== activeId || isExplicitlyUnread(c.id)),
  );
  const flaggableSelected = selectedConversations.filter(canFlagUnread);

  const ownedSelected = useMemo(
    () => selectedConversations.filter((c) => isOwnedByViewer(c, viewerId)),
    [selectedConversations, viewerId],
  );
  // Selected sessions automations run from: those automations are deleted first.
  const serverInfo = useServerInfo();
  const automationSourceTaskIds = useMemo(
    () => ownedSelected.flatMap((c) => automationDeletedWith(serverInfo, c) ?? []),
    [ownedSelected, serverInfo],
  );
  const deleteSourceAutomations = useDeleteSourceAutomations();

  // A role's current session offers no Archive, so archiving the selection leaves it out.
  // Read from the cached rosters each render; nothing is fetched.
  const archivableSelected = ownedSelected.filter(
    (c) => !isCachedFactoryRoleCurrentSession(queryClient, c, factoryOn),
  );
  const archivedSelected = archivableSelected.filter((c) => c.archived === true);
  const nonArchivedSelected = archivableSelected.filter((c) => c.archived !== true);

  const allSelectedSameArchiveGroup =
    archivableSelected.length > 0 &&
    (archivedSelected.length === 0 || nonArchivedSelected.length === 0);
  // Owned rows that are all a role's current session leave nothing to archive.
  const showArchive =
    (ownedSelected.length === 0 || archivableSelected.length > 0) &&
    !(allSelectedSameArchiveGroup && archivedSelected.length > 0);

  const count = selectedIds.size;
  const isBusy = bulkArchive.isPending || bulkDelete.isPending || bulkMove.isPending;

  // Delete acts only on owned rows, so surface that count on the control when it
  // differs from "N selected" — otherwise a mixed-ownership selection (reachable
  // in projects scope, where a folder can hold others' sessions) reads
  // "3 selected" while Delete hits fewer. Used for both the tooltip (visual) and
  // the aria-label (assistive tech). Archive needs no such hint: its gate
  // (`allSelectedSameArchiveGroup`) only enables it when every owned row shares
  // one archive state, and archived rows never appear in a selectable section.
  const deleteLabel =
    ownedSelected.length > 0 && ownedSelected.length !== count
      ? `Delete ${ownedSelected.length}`
      : "Delete";

  const [confirmDeleteOpen, setConfirmDeleteOpen] = useState(false);
  const [moveSearch, setMoveSearch] = useState("");
  const [moveMenuOpen, setMoveMenuOpen] = useState(false);
  const moveTooltip = useMenuGuardedTooltip(moveMenuOpen);
  // Worktree sessions among the selection each carry one local git branch
  // (git_branch); the delete modal lists them so each branch can be opted
  // into cleanup individually. `branchesToDelete` holds the session ids whose
  // branch the user ticked — default empty (opt-in, matching single-session
  // delete, since branch deletion is irreversible).
  const [branchesToDelete, setBranchesToDelete] = useState<Set<string>>(new Set());

  const worktreeSelected = useMemo(
    () => ownedSelected.filter((c) => c.git_branch),
    [ownedSelected],
  );
  const allBranchesSelected =
    worktreeSelected.length > 0 && worktreeSelected.every((c) => branchesToDelete.has(c.id));
  // Drives the header checkbox's indeterminate ([-]) state: some but not all
  // branches ticked.
  const someBranchesSelected =
    !allBranchesSelected && worktreeSelected.some((c) => branchesToDelete.has(c.id));

  function toggleBranch(id: string, checked: boolean) {
    setBranchesToDelete((prev) => {
      const next = new Set(prev);
      if (checked) next.add(id);
      else next.delete(id);
      return next;
    });
  }

  function toggleAllBranches() {
    setBranchesToDelete(
      allBranchesSelected ? new Set() : new Set(worktreeSelected.map((c) => c.id)),
    );
  }

  const canMoveSelection =
    ownedSelected.length > 0 &&
    ownedSelected.every(
      (row) =>
        !hasFixedFactoryProject(row) &&
        (!isIndentedSibling(row) ||
          ownedSelected.some((other) => other.id === row.family?.representative_id)),
    );

  function handleMoveToProject(project: string) {
    if (!canMoveSelection) return;
    const ids = ownedSelected.filter((row) => !isIndentedSibling(row)).map((c) => c.id);
    if (ids.length === 0) return;
    bulkMove.mutate(
      { ids, project },
      {
        onSuccess: () => {
          if (project) onProjectAssigned?.(project);
          onExit();
        },
      },
    );
  }

  // Read state is per-viewer (not ownership-gated, matching the row menu),
  // so both actions apply to every selected row. The store writes are
  // synchronous with a fire-and-forget server sync, so the bar can exit
  // immediately, matching the other bulk actions.
  function handleMarkRead() {
    for (const c of unreadSelected) markConversationRead(c.id, c.updated_at);
    onExit();
  }

  function handleMarkUnread() {
    for (const c of flaggableSelected) markConversationUnread(c.id, c.updated_at);
    onExit();
  }

  function handleArchive() {
    if (nonArchivedSelected.length === 0) return;
    const toArchive = nonArchivedSelected;
    archivePrompt.requestArchive(toArchive, (deleteWorktreeIds) =>
      archiveNow(toArchive, deleteWorktreeIds),
    );
  }

  function archiveNow(toArchive: Conversation[], deleteWorktreeIds: ReadonlySet<string>) {
    // The rows leave the sidebar optimistically (useBulkArchiveConversations
    // flips their cached `archived` flag in onMutate), so this bar unmounts
    // with the selection. Navigate and deselect NOW rather than in a
    // mutate-level callback — a callback on the unmounted observer never fires,
    // and it would carry a stale `activeId` that could jump the user off a
    // session they switched to meanwhile. Mirrors handleDelete.
    const leavingIds = toArchive.map((c) => c.id);
    // With quick_pick_palette, a sub-agent's view also leaves with its archived parent.
    const leavingWithOpenView = quickPick
      ? leavingSessionOfOpenView(queryClient, activeId, leavingIds)
      : leavingIds.find((id) => id === activeId);
    const leaving = toArchive.find((c) => c.id === leavingWithOpenView);
    if (leaving) {
      // New session, if nothing is left to open, starts in that session's project.
      navigateAfterArchiving({
        leavingIds,
        source: "bulk",
        navigate,
        newSessionPath: newSessionPathFor(queryClient, leaving),
        queryClient,
      });
    }
    onDeselectAll();
    bulkArchive.mutate({ ids: toArchive.map((c) => c.id), archived: true, deleteWorktreeIds });
    // Offer Undo for the whole batch. Fire now, before this bar unmounts with
    // the cleared selection; the toast is driven by module state + the
    // app-level Toaster, so it outlives this component.
    showArchiveUndoToast(queryClient, toArchive, navigate);
  }

  function handleUnarchive() {
    if (archivedSelected.length === 0) return;
    onDeselectAll();
    bulkArchive.mutate({ ids: archivedSelected.map((c) => c.id), archived: false });
  }

  async function handleDelete() {
    const ids = ownedSelected.map((c) => c.id);
    if (ids.length === 0) return;
    setConfirmDeleteOpen(false);
    // The rows leave the sidebar optimistically, so the selection is already
    // meaningless and the chat surface would be sitting on an id that's about
    // to 404. Both are settled here rather than in a mutate-level callback:
    // this bar unmounts with the selection, and callbacks on an unmounted
    // observer never fire. Deleting their automations first leaves the page itself.
    if (automationSourceTaskIds.length === 0) {
      if (activeId && ids.includes(activeId)) navigate("/", { replace: true });
    } else if (!(await deleteSourceAutomations(automationSourceTaskIds, ids))) {
      showToast("Couldn't delete every automation, so the sessions were kept");
      return;
    }
    onDeselectAll();
    bulkDelete.mutate({ ids, deleteBranchIds: branchesToDelete });
  }

  useBulkSessionPaletteCommands({
    facts: {
      selected: count,
      unread: unreadSelected.length,
      flaggable: flaggableSelected.length,
      owned: ownedSelected.length,
      archivable: archivableSelected.length,
      archivableArchived: archivedSelected.length,
      canMove: canMoveSelection,
      busy: isBusy,
    },
    selection: selectedIds,
    projects: projects.map((project) => project.name),
    run: {
      "mark-read": handleMarkRead,
      "mark-unread": handleMarkUnread,
      archive: handleArchive,
      unarchive: handleUnarchive,
      delete: () => setConfirmDeleteOpen(true),
    },
    moveToProject: handleMoveToProject,
  });

  return (
    <>
      {archivePrompt.dialog}
      <div className="mt-1 mb-1 flex flex-col gap-1.5">
        <div className="flex items-center gap-2 rounded-lg border border-border bg-transparent p-1.5">
          <Tooltip>
            <TooltipTrigger asChild>
              <Button
                type="button"
                variant="ghost"
                size="icon-xs"
                className="shrink-0"
                aria-label="Exit selection mode"
                data-testid="toggle-selection-mode"
                onClick={onExit}
              >
                <XIcon className="size-3.5" />
              </Button>
            </TooltipTrigger>
            <TooltipContent side="bottom">Exit selection</TooltipContent>
          </Tooltip>
          <span className="sidebar-compact-text shrink-0 whitespace-nowrap font-medium">
            {count} selected
          </span>

          <div className="ml-auto flex items-center gap-0.5">
            {unreadSelected.length > 0 ? (
              <Tooltip>
                <TooltipTrigger asChild>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon-xs"
                    className="shrink-0"
                    disabled={isBusy}
                    onClick={handleMarkRead}
                    aria-label="Mark selected as read"
                    data-testid="bulk-mark-read"
                  >
                    <MailOpenIcon className="size-3.5" />
                  </Button>
                </TooltipTrigger>
                <TooltipContent side="bottom">Mark as read</TooltipContent>
              </Tooltip>
            ) : (
              <Tooltip>
                <TooltipTrigger asChild>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon-xs"
                    className="shrink-0"
                    disabled={isBusy || flaggableSelected.length === 0}
                    onClick={handleMarkUnread}
                    aria-label="Mark selected as unread"
                    data-testid="bulk-mark-unread"
                  >
                    <MailIcon className="size-3.5" />
                  </Button>
                </TooltipTrigger>
                <TooltipContent side="bottom">Mark as unread</TooltipContent>
              </Tooltip>
            )}
            {showArchive && (
              <Tooltip>
                <TooltipTrigger asChild>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon-xs"
                    className="shrink-0"
                    disabled={isBusy || nonArchivedSelected.length === 0}
                    onClick={handleArchive}
                    aria-label="Archive selected"
                    data-testid="bulk-archive"
                  >
                    {bulkArchive.isPending ? (
                      <Loader2Icon className="size-3.5 animate-spin" />
                    ) : (
                      <ArchiveIcon className="size-3.5" />
                    )}
                  </Button>
                </TooltipTrigger>
                <TooltipContent side="bottom">Archive</TooltipContent>
              </Tooltip>
            )}
            {allSelectedSameArchiveGroup && archivedSelected.length > 0 && (
              <Tooltip>
                <TooltipTrigger asChild>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon-xs"
                    className="shrink-0"
                    disabled={isBusy}
                    onClick={handleUnarchive}
                    aria-label="Unarchive selected"
                    data-testid="bulk-unarchive"
                  >
                    {bulkArchive.isPending ? (
                      <Loader2Icon className="size-3.5 animate-spin" />
                    ) : (
                      <ArchiveRestoreIcon className="size-3.5" />
                    )}
                  </Button>
                </TooltipTrigger>
                <TooltipContent side="bottom">Unarchive</TooltipContent>
              </Tooltip>
            )}
            <DropdownMenu
              onOpenChange={(open) => {
                setMoveMenuOpen(open);
                if (!open) setMoveSearch("");
              }}
            >
              <Tooltip
                disableHoverableContent
                open={moveTooltip.open}
                onOpenChange={moveTooltip.onOpenChange}
              >
                <TooltipTrigger asChild>
                  {/* Separate nodes keep the Radix tooltip and menu trigger states independent. */}
                  <span className="inline-flex shrink-0" {...moveTooltip.triggerProps}>
                    <DropdownMenuTrigger asChild>
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon-xs"
                        disabled={isBusy || !canMoveSelection}
                        aria-label="Move to project"
                        data-testid="bulk-move-to-project"
                      >
                        {bulkMove.isPending ? (
                          <Loader2Icon className="size-3.5 animate-spin" />
                        ) : (
                          <FolderInputIcon className="size-3.5" />
                        )}
                      </Button>
                    </DropdownMenuTrigger>
                  </span>
                </TooltipTrigger>
                <TooltipContent side="bottom" data-noninteractive-tooltip>
                  Move to project
                </TooltipContent>
              </Tooltip>
              <DropdownMenuContent align="end" className="w-52">
                <div className="flex items-center gap-2 border-b px-2 py-1.5">
                  <SearchIcon className="size-3.5 shrink-0 text-muted-foreground" />
                  <input
                    className="w-full bg-transparent text-sm outline-none placeholder:text-muted-foreground"
                    placeholder="Search projects"
                    value={moveSearch}
                    onChange={(e) => setMoveSearch(e.target.value)}
                    onKeyDown={(e) => e.stopPropagation()}
                  />
                </div>
                <div className="max-h-48 overflow-y-auto">
                  {(moveSearch
                    ? projects.filter((p) =>
                        p.name.toLowerCase().includes(moveSearch.toLowerCase()),
                      )
                    : projects
                  ).map((p) => (
                    <DropdownMenuItem
                      key={p.name}
                      className="px-2 py-1"
                      onSelect={() => handleMoveToProject(p.name)}
                    >
                      <span className="flex-1 truncate text-left">{p.name}</span>
                    </DropdownMenuItem>
                  ))}
                  {projects.length === 0 && (
                    <p className="px-2 py-1.5 text-sm text-muted-foreground">No projects yet.</p>
                  )}
                </div>
              </DropdownMenuContent>
            </DropdownMenu>
            <Tooltip>
              <TooltipTrigger asChild>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon-xs"
                  className={cn("shrink-0", ownedSelected.length > 0 && "text-destructive")}
                  disabled={isBusy || ownedSelected.length === 0}
                  onClick={() => setConfirmDeleteOpen(true)}
                  aria-label={deleteLabel}
                  data-testid="bulk-delete"
                >
                  {bulkDelete.isPending ? (
                    <Loader2Icon className="size-3.5 animate-spin" />
                  ) : (
                    <Trash2Icon className="size-3.5" />
                  )}
                </Button>
              </TooltipTrigger>
              <TooltipContent side="bottom">{deleteLabel}</TooltipContent>
            </Tooltip>
          </div>
        </div>

        {(bulkArchive.isError || bulkDelete.isError || bulkMove.isError) && (
          <p className="text-sm text-destructive" role="alert">
            Some actions failed. Retry or dismiss.
          </p>
        )}
      </div>

      <Dialog
        open={confirmDeleteOpen}
        onOpenChange={(open) => {
          setConfirmDeleteOpen(open);
          // Reset the branch selection on close so it doesn't carry over to
          // the next delete.
          if (!open) setBranchesToDelete(new Set());
        }}
      >
        <DialogContent className="sm:max-w-lg">
          <DialogHeader>
            <DialogTitle>
              {automationSourceTaskIds.length > 0
                ? `Delete ${ownedSelected.length} ${ownedSelected.length === 1 ? "session" : "sessions"} and ${automationSourceTaskIds.length} ${automationSourceTaskIds.length === 1 ? "automation" : "automations"}?`
                : `Delete ${ownedSelected.length} session(s)?`}
            </DialogTitle>
            <DialogDescription>
              This will permanently delete the selected sessions and all their history. This cannot
              be undone.
            </DialogDescription>
          </DialogHeader>
          {automationSourceTaskIds.length > 0 && (
            <AutomationSourcesDeleteNotice
              taskIds={automationSourceTaskIds}
              onNavigate={() => {
                setConfirmDeleteOpen(false);
                setBranchesToDelete(new Set());
              }}
            />
          )}
          {worktreeSelected.length > 0 && (
            <div className="flex flex-col gap-2 rounded-md border border-destructive/40 bg-destructive/5 p-3">
              <p className="text-sm text-muted-foreground">
                Optionally delete the local git branches for these worktree sessions. These actions
                are <span className="font-semibold text-destructive">irreversible</span>.
              </p>
              <div className="max-h-56 overflow-y-auto">
                <table className="w-full border-collapse text-left text-ui">
                  <thead>
                    <tr className="border-b border-destructive/20 text-sm text-muted-foreground">
                      <th scope="col" className="w-8 py-1.5 pr-2 font-medium">
                        <input
                          type="checkbox"
                          ref={(el) => {
                            if (el) el.indeterminate = someBranchesSelected;
                          }}
                          checked={allBranchesSelected}
                          onChange={toggleAllBranches}
                          aria-label="Select all branches"
                          data-testid="bulk-delete-branch-toggle-all"
                          className="mt-1 size-4 shrink-0 accent-destructive"
                        />
                      </th>
                      <th scope="col" className="py-1.5 pr-3 font-medium">
                        Branch
                      </th>
                      <th scope="col" className="py-1.5 font-medium">
                        Session
                      </th>
                    </tr>
                  </thead>
                  <tbody>
                    {worktreeSelected.map((c) => (
                      <tr key={c.id} className="align-top">
                        <td className="py-2 pr-2">
                          <input
                            type="checkbox"
                            data-testid="bulk-delete-branch-checkbox"
                            checked={branchesToDelete.has(c.id)}
                            onChange={(e) => toggleBranch(c.id, e.target.checked)}
                            aria-label={`Delete branch ${c.git_branch}`}
                            className="mt-0.5 size-4 shrink-0 cursor-pointer accent-destructive"
                          />
                        </td>
                        <td className="py-2 pr-3">
                          <span className="flex items-start gap-1.5">
                            <GitBranchIcon className="mt-0.5 size-3.5 shrink-0 text-muted-foreground" />
                            <code className="break-all rounded bg-muted px-1 py-0.5 text-sm">
                              {c.git_branch}
                            </code>
                          </span>
                        </td>
                        <td className="py-2 text-sm text-muted-foreground">
                          <span className="line-clamp-2 break-all">
                            {conversationDisplayLabel(c)}
                          </span>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}
          <DialogFooter className="border-t-0 bg-transparent">
            <Button
              type="button"
              variant="ghost"
              onClick={() => {
                setConfirmDeleteOpen(false);
                setBranchesToDelete(new Set());
              }}
              disabled={bulkDelete.isPending}
            >
              Cancel
            </Button>
            <Button
              type="button"
              variant="destructive"
              onClick={() => void handleDelete()}
              disabled={bulkDelete.isPending}
            >
              Delete {ownedSelected.length} session(s)
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}

/**
 * Returns true on mobile viewports (below the `md` breakpoint). Used to
 * gate the auto-close-on-navigation behavior — on
 * mobile the sidebar is a full-screen overlay so dismissing on action
 * is what reveals the destination; on desktop the sidebar pushes content
 * aside and staying open is more useful.
 *
 * SSR-safe (returns false when window is undefined).
 */
export function isMobileViewport(): boolean {
  if (typeof window === "undefined") return false;
  return !isDesktopLayout();
}

// Default collapse state: every section (Pinned / Projects / Chats / Shared)
// starts expanded. Archived no longer lives in the sidebar (it's on the
// Settings page). Once the user toggles any header, the stored array (even an
// empty one) becomes the preference and persists across reloads.
function readCollapsedSidebarSections(): string[] {
  return readStoredStringList(COLLAPSED_SIDEBAR_SECTIONS_STORAGE_KEY);
}

function writeCollapsedSidebarSections(titles: string[]) {
  writeStoredStringList(COLLAPSED_SIDEBAR_SECTIONS_STORAGE_KEY, titles);
}

// Project folders default to collapsed, so the persisted set is the EXPANDED
// names (empty by default = every project starts collapsed).
function readExpandedProjectSections(): string[] {
  return readStoredStringList(EXPANDED_PROJECT_SECTIONS_STORAGE_KEY);
}

function writeExpandedProjectSections(names: string[]) {
  writeStoredStringList(EXPANDED_PROJECT_SECTIONS_STORAGE_KEY, names);
}

// Same contract as pins: corrupt storage means "back to defaults", never a
// broken sidebar.
function readStoredStringList(storageKey: string): string[] {
  if (typeof window === "undefined") return [];
  try {
    const parsed: unknown = JSON.parse(window.localStorage.getItem(storageKey) ?? "null");
    if (!Array.isArray(parsed)) return [];
    return parsed.filter((value): value is string => typeof value === "string");
  } catch {
    return [];
  }
}

function writeStoredStringList(storageKey: string, values: readonly string[]) {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(storageKey, JSON.stringify(values));
  } catch {
    // Collapse state is a local navigation preference; losing it is fine.
  }
}
