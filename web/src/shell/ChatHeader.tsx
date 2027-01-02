import { Link } from "@/lib/routing";
import { useFactorySessionProjectSharePath } from "@/projectHome/useFactorySessionRole";
import { createPortal } from "react-dom";
import type { CSSProperties, ReactNode } from "react";
import { isIndentedSibling } from "@/lib/sessionFamilies";
import {
  ArchiveIcon,
  ArchiveRestoreIcon,
  ArrowLeftIcon,
  BotIcon,
  EllipsisVerticalIcon,
  FileIcon,
  FlagIcon,
  FolderPlusIcon,
  GitCompareIcon,
  GitForkIcon,
  GitPullRequestIcon,
  ListChecksIcon,
  InfoIcon,
  ListIcon,
  Maximize2Icon,
  MessagesSquareIcon,
  PanelLeftIcon,
  PanelsTopLeftIcon,
  PanelRightCloseIcon,
  PanelRightIcon,
  SearchIcon,
  ShareIcon,
  SquareKanbanIcon,
  TerminalIcon,
  UserPlusIcon,
  XIcon,
} from "lucide-react";
import { useCanvasWorkspace } from "@/canvas/CanvasWorkspace";
import {
  BACK_TO_CANVAS_LABEL,
  CLOSE_CONVERSATION_PANE_LABEL,
  FOCUS_CONVERSATION_LABEL,
  SHOW_CANVAS_LABEL,
} from "@/canvas/canvasHeaderActions";
import { useCanvasHeaderPaletteCommands } from "@/canvas/useCanvasHeaderPaletteCommands";
import {
  rightSidebarToggleAriaShortcut,
  rightSidebarToggleShortcutKeys,
} from "@/components/KeyboardShortcut";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { AgentInfoButton } from "@/components/AgentInfo";
import { ConversationBreadcrumb } from "./ConversationBreadcrumb";
import { HeaderConversationMenu } from "./HeaderConversationMenu";
import { SessionActionMenuItem } from "@/components/SessionActionMenuItem";
import { HeaderProjectTag } from "./HeaderProjectTag";
import { HeaderTitle } from "./HeaderTitle";
import { SessionFamilySwitcher } from "./SessionFamilySwitcher";
import { useSessionFamilyRows } from "@/hooks/useSessionFamilyRows";
import { useNestedAgentsPlacement } from "@/lib/nestedAgentsPlacementPreferences";
import { UNTITLED_CONVERSATION_LABEL } from "./sidebarNav";
import { PresenceAvatars } from "@/components/PresenceAvatars";
import type { Agent } from "@/hooks/useAgents";
import { type Conversation, useArchiveConversation } from "@/hooks/useConversations";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { useOmnigentAnalytics } from "@/lib/analytics";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { useFactoryFeature } from "@/projectHome/useFactoryProject";
import { activeUiFeatureOverrides } from "@/lib/uiFeatureOverrides";
import { openFeatureFlagsPicker } from "@/store/featureFlagsPicker";
import { cn } from "@/lib/utils";
import { MOBILE_GLASS_SURFACE } from "./mobileGlass";
import { TAB_BADGE_BASE } from "./railTabs";
import { TerminalSplitControls } from "./TerminalSplitControls";
import { ViewModeMenuItems, ViewModeToggle } from "./ViewModeToggle";
import { useChatPaneViewToggleHost } from "./chatPaneToolbarHost";
import { SidebarOpenButton } from "./SidebarOpenButton";
import {
  MobileHeaderButton,
  MobileHeaderButtonGroup,
  MobileHeaderLink,
} from "./MobileHeaderButton";
import { MobileHeaderControlsSlot } from "./MobileHeaderControlsSlot";
import { SessionMenuHeader } from "./SessionMenuHeader";

/**
 * Gating flags + handlers for the mobile workspace-rail entries (Files ·
 * Changes · Agents · Shells · Logs), which ride in the header's single kebab.
 * Folded into one object because the block is a self-contained unit never read
 * by the desktop action row — keeping it grouped halves ChatHeader's
 * top-level prop count.
 */
interface MobileSessionMenuProps {
  /** True while the desktop file viewer is open (suppresses the entries). */
  fileViewerOpen: boolean;
  /** True while a terminals/exec-logs push panel owns the right side. */
  panelOpen: boolean;
  /** Terminal-first session — terminal renders inline, entries stay available. */
  terminalFirst: boolean;
  /** True while the execution-logs push panel is open. */
  executionLogsOpen: boolean;
  /** True while the mobile files drawer is open. */
  filesPanelOpen: boolean;
  /** True while the mobile agents drawer is open. */
  subagentsPanelOpen: boolean;
  /** True while the mobile shells drawer is open. */
  shellsPanelOpen: boolean;
  /** Hide the Shells entry (claude-native sub-agents only). */
  hideTerminalsTab: boolean;
  /** Whether the Shells entry is available. */
  showShellsTab: boolean;
  /** Number of open terminals (entry badge). */
  terminalsLength: number;
  /** Debug mode — surfaces the Logs entry. */
  debugMode: boolean;
  /** Changed-file count (Files entry badge). */
  changedCount: number;
  /** Working child-agent count (Agents entry badge). */
  subagentsWorking: number;
  /**
   * Total agents in the session tree, main agent included (Agents
   * entry badge) — starts at 1 for a lone agent.
   */
  agentCount: number;
  /** Open the mobile files drawer (full folder tree). */
  onOpenFiles: () => void;
  /** Open the mobile files drawer pinned to the changed-files list. */
  onOpenChanges: () => void;
  /** Open the mobile shells drawer. */
  onOpenShells: () => void;
  /** Open the mobile agents drawer. */
  onOpenSubagents: () => void;
  /** True while the mobile Pull Requests drawer is open. */
  githubPanelOpen: boolean;
  /** Open the mobile Pull Requests drawer. */
  onOpenGithub: () => void;
  /** True while the mobile Tasks drawer is open. */
  tasksPanelOpen: boolean;
  /** Whether the session has a Tasks tab. */
  showTasks: boolean;
  /** Open the mobile Tasks drawer. */
  onOpenTasks: () => void;
  /** True while the mobile Content search drawer is open. */
  contentSearchPanelOpen: boolean;
  /** Whether workspace content search is available for this session. */
  showContentSearch: boolean;
  /** Open the mobile Content search drawer. */
  onOpenContentSearch: () => void;
  /** True while the mobile side-chats drawer is open. */
  sideChatsPanelOpen: boolean;
  /** Whether the session's harness supports side chats. */
  showSideChats: boolean;
  /** Open the mobile side-chats drawer. */
  onOpenSideChats: () => void;
  /** The spaces shown beside the session; each opens over it. */
  spaces?: readonly { key: string; label: string; onSelect: () => void }[];
  /** The space the phone header's button opens; null when the session shows none. */
  openSpace?: { label: string; onOpen: () => void } | null;
  /** Open the main execution-log push panel. */
  onOpenMainExecutionLog: () => void;
}

/**
 * Props for {@link ChatHeader}. All state lives in AppShell; action
 * callbacks wrap the shell's dialog/panel setters so state ownership
 * stays in one place.
 */
interface ChatHeaderProps {
  /** Session cost control from the shell, or nothing when the overview is off. */
  sessionOverviewControl?: ReactNode;
  /** Whether the left sidebar is open (hides the open-sidebar button). */
  sidebarOpen: boolean;
  /** Open the left sidebar. */
  onOpenSidebar: (peek?: boolean) => void;
  /** Render the mobile settings-menu toggle and fade. */
  settingsMode?: boolean;
  /** Whether the active session is a sub-agent (appends its identity). */
  isChildSession: boolean;
  /**
   * The session's own ``sub_agent_name`` — identifies a dispatched sub-agent
   * in the breadcrumb. ``null`` when the session has none (top-level, or an
   * Add-Agent child bound to its own agent).
   */
  subAgentName?: string | null;
  /** Active session id, or undefined on the landing composer. */
  conversationId: string | undefined;
  /** The session the main column shows, whose chat pane row holds the Chat/Terminal switch. */
  workspaceConversationId?: string | null;
  /** Hide the Chat/Terminal switch, as while the column shows a session the route hasn't reached. */
  viewToggleHidden?: boolean;
  workingDirectory?: string | null;
  /** Effective access to the active session. */
  permissionLevel?: number | null;
  /** Whether the active session (or a child's parent) is archived. */
  archived?: boolean;
  /** Owner-managed top-level row backing the title-adjacent action menu. */
  actionConversation?: Conversation | null;
  /**
   * Breadcrumb title: the active conversation's display name, or its
   * immediate parent's when viewing a sub-agent. ``null`` while unresolved.
   * A child still renders the breadcrumb (and the parent link) when
   * ``titleLinkTo`` is set — the title falls back to "New session".
   */
  conversationTitle: string | null;
  /**
   * Name of the project the breadcrumb conversation is filed under, shown as
   * a leading folder icon (project name in its tooltip). ``null`` when
   * unfiled — no folder renders.
   */
  projectName: string | null;
  /**
   * The filed project's chosen emoji icon (a unicode grapheme), or ``null``
   * for the default folder glyph. Shown as the breadcrumb's leading segment.
   */
  projectIcon?: string | null;
  /** Link a project team member’s chat to the authorized project home. */
  projectLinkTo?: string;
  leadPortrait?: ReactNode;
  /** Hide project controls for the currently gated role row. */
  projectReadOnly?: boolean;
  /**
   * Route the title links to (the parent session, when inside a sub-agent),
   * making the title a way back out. ``undefined`` renders it as plain text.
   */
  titleLinkTo?: string;
  /** Left-slot title for a page with no conversation, such as a project home; makes the header taller. */
  pageTitle?: ReactNode;
  /** Right-slot actions for a page with no conversation. */
  pageActions?: ReactNode;
  /** The room the header leaves on its right for the inline workspace panel or tools column. */
  workspacePanelOffset?: string;
  /** The bound agent (mcp_servers + policies) for the info popover. */
  boundAgent: Agent | undefined;
  /**
   * The session's ``omnigent.wrapper`` label, or ``null``. Names the vendor
   * in the sub-agent breadcrumb: a native sub-agent child reuses its
   * parent's ``<vendor>-native-ui`` agent row, whose name is an Omnigent
   * internal the user should never see.
   */
  wrapperLabel: string | null;
  /** Whether the Share button/menu entry should render. */
  canShare: boolean;
  /** Whether the active session can be forked. */
  canFork: boolean;
  forkDisabledReason?: string;
  /** Whether the rendered Share controls should be disabled. */
  shareDisabled?: boolean;
  /** User-facing reason for the disabled Share controls. */
  shareDisabledReason?: string;
  /** Open the share dialog. */
  onShare: () => void;
  /** Open the fork dialog for the active session. */
  onFork: () => void;
  /** Whether the agent has tools/policies worth surfacing. */
  hasAgentInfo: boolean;
  /** Open the mobile agent-info dialog. */
  onAgentInfo: () => void;
  /** Whether the mobile three-dot menu has any entry to offer. */
  hasHeaderMenu: boolean;
  /** Whether the Files tab/right panel is available for this session. */
  showFilesPanel: boolean;
  /**
   * Whether the right workspace rail has at least one available tab
   * (files, terminals, or sub-agents). Gates both the mobile rail entries and
   * the desktop collapse toggle — with no rail content the panel doesn't mount
   * (see AppShell), so a toggle would flip an invisible card.
   */
  hasRailContent: boolean;
  /** Whether the right workspace panel is currently open. */
  rightPanelOpen: boolean;
  /** Toggle the right workspace panel. */
  onToggleRightPanel: () => void;
  /** Show dependency-free disabled chrome while the server session is pending. */
  pending?: boolean;
  /** Gating + handlers for the mobile session-menu FAB. */
  mobileMenu: MobileSessionMenuProps;
}

const PENDING_ACTION_TITLE = "Available when the session starts";

function PendingHeaderActions({ isMobile }: { isMobile: boolean }) {
  if (isMobile) {
    return (
      <MobileHeaderButton
        type="button"
        variant="ghost"
        size="icon"
        aria-label="Session actions"
        title={PENDING_ACTION_TITLE}
        disabled
        className="text-muted-foreground md:hidden max-md:size-11"
      >
        <EllipsisVerticalIcon className="size-4 max-md:size-5" />
      </MobileHeaderButton>
    );
  }

  return (
    <>
      <Button
        type="button"
        variant="ghost"
        size="icon-xs"
        aria-label="Agent tools and policies"
        title={PENDING_ACTION_TITLE}
        disabled
        className="hidden border-none text-muted-foreground md:inline-flex"
      >
        <InfoIcon className="size-4" />
      </Button>
      <div
        role="group"
        aria-label="Switch between chat and terminal"
        aria-disabled="true"
        title={PENDING_ACTION_TITLE}
        className="hidden h-6 w-[74px] shrink-0 items-center gap-0.5 rounded-[6px] bg-muted p-0 md:flex"
      >
        <Button
          type="button"
          variant="secondary"
          size="icon-xs"
          aria-label="Chat view"
          aria-pressed="true"
          disabled
          className="h-6 w-9 rounded-[6px] border border-border bg-background px-2.5 py-0 text-foreground shadow-sm"
        >
          <MessagesSquareIcon className="size-4" />
        </Button>
        <Button
          type="button"
          variant="ghost"
          size="icon-xs"
          aria-label="Terminal view"
          aria-pressed="false"
          disabled
          className="h-6 w-9 rounded-[6px] border border-transparent px-2.5 py-0 text-muted-foreground"
        >
          <TerminalIcon className="size-4" />
        </Button>
      </div>
      <Button
        type="button"
        variant="ghost"
        size="icon-xs"
        aria-label="Conversation actions"
        title={PENDING_ACTION_TITLE}
        disabled
        className="hidden border-none text-muted-foreground md:inline-flex"
      >
        <EllipsisVerticalIcon className="size-3.5" />
      </Button>
      <Button
        type="button"
        aria-label="Share session"
        title={PENDING_ACTION_TITLE}
        disabled
        className="share-button-glassy hidden h-6 gap-1 rounded-[6px] px-2 text-ui font-normal text-white md:inline-flex"
      >
        <span className="flex size-4 shrink-0 items-center justify-center">
          <UserPlusIcon />
        </span>
        Share
      </Button>
    </>
  );
}

/**
 * ChatHeader — the top action bar for the conversation region.
 *
 * Rendered as an **absolute overlay** (``z-30``) spanning the full width
 * of the chat + workspace group. Active sessions use a glass backdrop that
 * fades at its lower edge while chat content scrolls behind it and appears
 * blurred. The conversation viewport keeps its bottom composer fade
 * (``chat-scroll-fade`` in index.css); chat reserves initial clearance via ``pt-20``,
 * terminal-first via ``pt-14``). Left slot: open-sidebar + a conversation
 * breadcrumb (``[folder] / <title> [/ <sub-agent>]``, with the session-actions
 * kebab on desktop and a "Move to…" project picker on the folder tag). Right
 * slot: desktop action buttons (Agent info ·
 * Share · right-panel toggle) and, on mobile, a **single** kebab holding both
 * the session actions (pin/share/rename/project/archive/delete) and the
 * workspace-rail entries that open Files · Agents · Shells as full-screen
 * drawers — one trigger rather than two adjacent ones. It falls back to a
 * smaller Share · Agent info + rail menu when the session isn't
 * owner-managed. Stop session lives in the sidebar row's kebab menu; Clone
 * lives on each assistant message's "Fork from here" action (ChatPage).
 *
 * All state lives in AppShell — this is a pure presentational component.
 */
export function ChatHeader({
  sessionOverviewControl,
  sidebarOpen,
  onOpenSidebar,
  settingsMode = false,
  isChildSession,
  subAgentName,
  conversationId,
  workspaceConversationId = conversationId,
  workingDirectory,
  permissionLevel,
  archived = false,
  actionConversation = null,
  conversationTitle,
  projectName,
  projectIcon,
  projectLinkTo,
  leadPortrait,
  projectReadOnly = false,
  titleLinkTo,
  pageTitle,
  pageActions,
  workspacePanelOffset,
  boundAgent,
  wrapperLabel,
  canShare,
  canFork,
  forkDisabledReason,
  shareDisabled = false,
  shareDisabledReason,
  onShare,
  onFork,
  hasAgentInfo,
  onAgentInfo,
  hasHeaderMenu,
  showFilesPanel,
  hasRailContent,
  rightPanelOpen,
  onToggleRightPanel,
  pending = false,
  viewToggleHidden = false,
  mobileMenu,
}: ChatHeaderProps) {
  const isMobile = useIsMobileViewport();
  // Phones hide the title, so their sidebar keeps listing nested agents instead.
  const nestedAgentsInTitle = useNestedAgentsPlacement() === "title" && !isMobile;
  // A split beside the chat gives the switch to the agent pane's strip.
  const viewToggleHost = useChatPaneViewToggleHost(workspaceConversationId ?? undefined);
  const info = useServerInfo();
  const factoryEnabled = useFactoryFeature();
  const overrides = activeUiFeatureOverrides(info);
  const overrideNames = overrides.map(({ label, value }) => `${label} ${value ? "On" : "Off"}`);
  const overrideLabel = `UI feature flags overridden: ${overrideNames.join(", ")}`;
  const canvas = useCanvasWorkspace();
  useCanvasHeaderPaletteCommands(canvas);
  const { trackClick } = useOmnigentAnalytics();
  const archiveConversation = useArchiveConversation();
  const isArchived = archived || actionConversation?.archived === true;
  const hasPageTitle = !conversationId && pageTitle !== undefined;
  // Workspace-rail entries (Files · Changes · Agents · Shells · Logs), each
  // opening the matching rail tab as a full-screen drawer. Mobile only: they
  // ride in the header's single kebab rather than a second trigger of their
  // own. Suppressed while a push panel already owns the right side — except in
  // a terminal-first session, where `panelOpen` means the terminal renders
  // inline in main and no drawer is mounted.
  const workspaceItems =
    conversationId &&
    !pending &&
    !mobileMenu.fileViewerOpen &&
    (!mobileMenu.panelOpen || mobileMenu.terminalFirst) &&
    !mobileMenu.executionLogsOpen &&
    !mobileMenu.filesPanelOpen &&
    !mobileMenu.subagentsPanelOpen &&
    !mobileMenu.shellsPanelOpen &&
    !mobileMenu.githubPanelOpen &&
    !mobileMenu.tasksPanelOpen &&
    !mobileMenu.contentSearchPanelOpen &&
    !mobileMenu.sideChatsPanelOpen &&
    (hasRailContent || mobileMenu.debugMode) ? (
      <>
        {showFilesPanel && (
          <DropdownMenuItem
            onSelect={mobileMenu.onOpenFiles}
            className="mobile-touch-target gap-2.5 px-2.5 py-2 text-ui"
          >
            <FileIcon className="size-4" />
            Files
          </DropdownMenuItem>
        )}
        {showFilesPanel && (
          <DropdownMenuItem
            onSelect={mobileMenu.onOpenChanges}
            className="mobile-touch-target gap-2.5 px-2.5 py-2 text-ui"
          >
            <GitCompareIcon className="size-4" />
            Changes
            {mobileMenu.changedCount > 0 && (
              <span className={cn(TAB_BADGE_BASE, "ml-auto bg-muted text-muted-foreground")}>
                {mobileMenu.changedCount}
              </span>
            )}
          </DropdownMenuItem>
        )}
        {mobileMenu.showContentSearch && (
          <DropdownMenuItem
            onSelect={mobileMenu.onOpenContentSearch}
            className="mobile-touch-target gap-2.5 px-2.5 py-2 text-ui"
          >
            <SearchIcon className="size-4" />
            Content search
          </DropdownMenuItem>
        )}
        {showFilesPanel && (
          <DropdownMenuItem
            onSelect={mobileMenu.onOpenGithub}
            className="mobile-touch-target gap-2.5 px-2.5 py-2 text-ui"
          >
            <GitPullRequestIcon className="size-4" />
            Pull Requests
          </DropdownMenuItem>
        )}
        {/* Agents — always present (the panel lists at least
            the main agent); the badge counts the whole tree,
            main agent included. */}
        <DropdownMenuItem
          onSelect={mobileMenu.onOpenSubagents}
          className="mobile-touch-target gap-2.5 px-2.5 py-2 text-ui"
        >
          <BotIcon className="size-4" />
          Agents
          <span
            className={cn(
              TAB_BADGE_BASE,
              "ml-auto",
              mobileMenu.subagentsWorking > 0
                ? "bg-success/15 text-success"
                : "bg-muted text-muted-foreground",
            )}
          >
            {mobileMenu.subagentsWorking > 0
              ? `${mobileMenu.subagentsWorking}/${mobileMenu.agentCount}`
              : mobileMenu.agentCount}
          </span>
        </DropdownMenuItem>
        {mobileMenu.showTasks && (
          <DropdownMenuItem
            onSelect={mobileMenu.onOpenTasks}
            className="mobile-touch-target gap-2.5 px-2.5 py-2 text-ui"
            data-testid="mobile-tasks-action"
          >
            <ListChecksIcon className="size-4" />
            Tasks
          </DropdownMenuItem>
        )}
        {mobileMenu.showSideChats && (
          <DropdownMenuItem
            onSelect={mobileMenu.onOpenSideChats}
            className="mobile-touch-target gap-2.5 px-2.5 py-2 text-ui"
          >
            <MessagesSquareIcon className="size-4" />
            Side chats
          </DropdownMenuItem>
        )}
        {mobileMenu.spaces?.map((space) => (
          <DropdownMenuItem
            key={space.key}
            onSelect={space.onSelect}
            className="mobile-touch-target gap-2.5 px-2.5 py-2 text-ui"
          >
            <PanelsTopLeftIcon className="size-4 shrink-0" />
            <span className="min-w-0 truncate">{space.label}</span>
          </DropdownMenuItem>
        ))}
        {/* Shells — the mobile entry into the session's shells
            (desktop has no Shells tab; it opens shells as soft tabs):
            visible when a real shell exists, or when the agent spec
            declares shell access so the empty-state "+ New shell"
            affordance is reachable on mobile too. */}
        {!mobileMenu.hideTerminalsTab && mobileMenu.showShellsTab && (
          <DropdownMenuItem
            onSelect={mobileMenu.onOpenShells}
            className="mobile-touch-target gap-2.5 px-2.5 py-2 text-ui"
          >
            <TerminalIcon className="size-4" />
            Shells
            {mobileMenu.terminalsLength > 0 && (
              <span className={cn(TAB_BADGE_BASE, "ml-auto bg-muted text-muted-foreground")}>
                {mobileMenu.terminalsLength}
              </span>
            )}
          </DropdownMenuItem>
        )}
        {mobileMenu.debugMode && (
          <DropdownMenuItem
            onSelect={mobileMenu.onOpenMainExecutionLog}
            className="mobile-touch-target gap-2.5 px-2.5 py-2 text-ui"
          >
            <ListIcon className="size-4" />
            Logs
          </DropdownMenuItem>
        )}
      </>
    ) : null;
  const projectSharePath = useFactorySessionProjectSharePath(actionConversation);
  const showShare = !pending && canShare && !projectSharePath;
  // Session actions (pin/share/rename/project/archive/delete). Desktop hangs
  // them off the breadcrumb title; mobile puts the kebab in the right-hand
  // control cluster instead — the native iOS/Android shells hide the
  // breadcrumb entirely (their own chrome names the session), so a
  // title-adjacent trigger would be unreachable there.
  const conversationMenu =
    !pending && actionConversation ? (
      <HeaderConversationMenu
        conversation={actionConversation}
        workingDirectory={workingDirectory}
        currentProject={projectName}
        projectReadOnly={projectReadOnly}
        canShare={canShare && !projectSharePath}
        canFork={canFork}
        forkDisabledReason={forkDisabledReason}
        shareDisabled={shareDisabled}
        shareDisabledReason={shareDisabledReason}
        onShare={onShare}
        onFork={onFork}
        hasAgentInfo={isMobile && hasAgentInfo}
        onAgentInfo={onAgentInfo}
        viewItems={isMobile ? <ViewModeMenuItems /> : null}
        workspaceItems={isMobile ? workspaceItems : null}
      />
    ) : null;
  // Slack-style "Move to…" shortcut on the breadcrumb's folder tag: click it to
  // file/move/unfile the session without opening the kebab. Desktop-only (the
  // tag is hidden on mobile; the mobile menu keeps its own move item) and only
  // for the owner-managed top-level row — a sub-agent's folder stays static so
  // the title keeps its back-to-parent role. `null` falls back to the static
  // folder icon in the breadcrumb.
  const projectTag =
    pending && !isMobile && !projectName ? (
      <div className="hidden min-w-0 shrink-0 items-center gap-1.5 text-ui md:flex">
        <button
          type="button"
          aria-label="Add to project"
          title={PENDING_ACTION_TITLE}
          disabled
          className="breadcrumb-folder flex shrink-0 items-center text-muted-foreground opacity-30"
        >
          <FolderPlusIcon className="size-4" />
        </button>
        <span aria-hidden className="shrink-0 text-muted-foreground opacity-40">
          /
        </span>
      </div>
    ) : !pending &&
      !isMobile &&
      !projectReadOnly &&
      actionConversation &&
      !isChildSession &&
      !isIndentedSibling(actionConversation) ? (
      <HeaderProjectTag
        conversationId={actionConversation.id}
        projectName={projectName}
        projectIcon={projectIcon}
      />
    ) : null;
  // Click-to-rename on the breadcrumb title, same gating as the folder tag:
  // desktop, owner-managed top-level row. A sub-agent's title stays a
  // back-to-parent link (titleLinkTo wins over titleSlot in the breadcrumb),
  // and mobile keeps the Rename item in the kebab.
  // With nested agents in the title, a family member's title opens the family menu.
  const familyRows = useSessionFamilyRows(
    nestedAgentsInTitle && !pending && !isChildSession ? (conversationId ?? null) : null,
  );
  const familyMenu =
    conversationId && familyRows.length > 1 ? (
      <SessionFamilySwitcher
        conversationId={conversationId}
        title={conversationTitle ?? UNTITLED_CONVERSATION_LABEL}
        members={familyRows}
        canAddNestedAgent={actionConversation != null && !actionConversation.archived}
      />
    ) : null;
  const titleSlot =
    !pending && !isMobile && actionConversation && !isChildSession ? (
      <HeaderTitle
        conversationId={actionConversation.id}
        title={conversationTitle ?? UNTITLED_CONVERSATION_LABEL}
        idle={familyMenu ?? undefined}
      />
    ) : (
      familyMenu
    );
  return (
    <header
      style={
        workspacePanelOffset === undefined
          ? undefined
          : ({ "--workspace-panel-offset": workspacePanelOffset } as CSSProperties)
      }
      className={cn(
        // Desktop sessions fade scrolling content behind the header.
        // Mobile keeps only the individual glass button surfaces.
        "chat-header group/project-header absolute inset-x-0 top-0 z-30 flex h-[76px] md:h-12 items-center justify-between px-4 py-4 md:py-3 md:right-[var(--workspace-panel-offset,0px)]",
        (conversationId || hasPageTitle) && !isMobile && "session-header-glass",
        // Other desktop page titles sit below the sidebar controls.
        hasPageTitle &&
          "md:h-26 md:translate-y-[var(--project-board-header-offset,0px)] md:pt-8 md:pb-0",
        "md:has-[[data-factory-project-header]]:h-16 md:has-[[data-factory-project-header]]:translate-y-0 md:has-[[data-factory-project-header]]:py-3",
        "md:has-[[data-factory-project-header]]:gap-3",
        "md:has-[[data-factory-project-header]]:@container/project-header",
        // Pages scroll under the header without a background, so only its controls take clicks.
        !conversationId && "pointer-events-none *:pointer-events-auto",
        settingsMode && !sidebarOpen && "settings-mobile-header",
      )}
    >
      {/* Left slot: sidebar toggle (when sidebar is closed) and a
          back-to-parent link (when this is a sub-agent session). The
          back link is the mobile-friendly counterpart of the nested
          sidebar row — on a phone the sidebar is collapsed and the
          nesting is invisible, so this affordance is the only way
          out of a child session without opening the sidebar. */}
      {/* Collapsed sessions and compact Factory titles clear native controls horizontally.
          Other page titles sit below that row. */}
      <div
        className={cn(
          "flex min-w-0 items-center gap-1 md:gap-6 md:has-[[data-factory-project-title]]:flex-1",
          !sidebarOpen && !canvas && !hasPageTitle && "traffic-light-clearance",
          !sidebarOpen &&
            hasPageTitle &&
            "md:group-has-[[data-factory-project-header]]/project-header:pl-[var(--mac-header-actions-clearance,0px)]",
        )}
      >
        {!sidebarOpen && (!canvas || canvas.compact || canvas.focused) && (
          <div
            className={cn(
              "contents",
              hasPageTitle &&
                "md:absolute md:top-0 md:left-4 md:flex md:h-12 md:items-center md:group-has-[[data-factory-project-header]]/project-header:static md:group-has-[[data-factory-project-header]]/project-header:h-auto md:group-has-[[data-factory-project-header]]/project-header:contents",
            )}
          >
            <SidebarOpenButton
              onOpenSidebar={onOpenSidebar}
              settingsMode={settingsMode}
              componentId="chat.header.open_sidebar"
            />
          </div>
        )}
        {canvas?.compact && (
          <Button
            variant="ghost"
            size="sm"
            onClick={canvas.closeConversation}
            aria-label={BACK_TO_CANVAS_LABEL}
            className="shrink-0 gap-1 px-1.5 text-ui"
          >
            <ArrowLeftIcon className="size-4" />
            Canvas
          </Button>
        )}
        {/* Conversation breadcrumb (see ConversationBreadcrumb). Empty on the
            landing composer. A resolved title is enough; so is titleLinkTo —
            a child must keep its climb-out while the parent title loads.
            min-w-0 on this slot lets it truncate rather than push the
            right-hand action cluster. On the macOS shell with the sidebar
            collapsed, the slot's traffic-light-clearance pads it past the
            window controls + title-bar cluster (index.css). */}
        {conversationId && (conversationTitle || titleLinkTo) && (
          <ConversationBreadcrumb
            conversationTitle={conversationTitle ?? UNTITLED_CONVERSATION_LABEL}
            projectName={projectName}
            projectIcon={projectIcon}
            projectLinkTo={projectLinkTo}
            projectTag={projectTag ?? undefined}
            titleSlot={titleSlot ?? undefined}
            titleLinkTo={titleLinkTo}
            isChildSession={isChildSession}
            subAgentName={subAgentName}
            boundAgent={boundAgent}
            wrapperLabel={wrapperLabel}
            actions={isMobile ? undefined : (conversationMenu ?? undefined)}
            compact={isMobile}
            className="pr-1"
          />
        )}
        {!pending && conversationId && isArchived && (
          <span
            data-testid="header-archived-indicator"
            className="inline-flex shrink-0 items-center gap-1.5 md:-ml-4"
          >
            <Badge
              variant="outline"
              className="gap-1 border-warning/40 bg-warning/10 text-xs font-medium text-warning"
            >
              <ArchiveIcon aria-hidden className="size-3" />
              Archived
            </Badge>
            {actionConversation && !isMobile && (
              <Button
                type="button"
                variant="ghost"
                size="xs"
                data-testid="header-unarchive-button"
                disabled={archiveConversation.isPending}
                onClick={() => {
                  trackClick("chat.header.unarchive", "button");
                  archiveConversation.mutate({ id: actionConversation.id, archived: false });
                }}
                className="h-5 gap-1 px-1.5 text-xs text-muted-foreground hover:text-foreground"
              >
                <ArchiveRestoreIcon aria-hidden className="size-3" />
                Unarchive
              </Button>
            )}
          </span>
        )}
        {hasPageTitle && pageTitle}
      </div>

      <MobileHeaderButtonGroup className="flex items-center gap-2 max-md:empty:hidden md:group-has-[[data-factory-project-header]]/project-header:shrink-0">
        {!pending && conversationId && !isChildSession && factoryEnabled && projectLinkTo && (
          <MobileHeaderLink
            to={projectLinkTo}
            variant="outline"
            size="sm"
            aria-label="View board"
            title="View board"
            className="shrink-0 gap-1.5 whitespace-nowrap"
          >
            <SquareKanbanIcon aria-hidden className="size-4" />
            {!isMobile && <span>View board</span>}
          </MobileHeaderLink>
        )}
        {overrides.length > 0 && (
          <Tooltip>
            <TooltipTrigger asChild>
              <MobileHeaderButton
                type="button"
                variant="ghost"
                size="icon-xs"
                aria-label={overrideLabel}
                onClick={openFeatureFlagsPicker}
                className="text-warning border-none"
              >
                <FlagIcon aria-hidden className="size-4" />
              </MobileHeaderButton>
            </TooltipTrigger>
            <TooltipContent side="bottom">{overrideLabel}</TooltipContent>
          </Tooltip>
        )}
        {isMobile && !settingsMode && (
          <MobileHeaderControlsSlot sessionId={conversationId ?? null} />
        )}
        {/* One tap from the session to its space; the menu still lists every space. */}
        {isMobile && mobileMenu.openSpace && (
          <MobileHeaderButton
            type="button"
            variant="ghost"
            size="icon"
            aria-label={`Open space ${mobileMenu.openSpace.label}`}
            data-testid="mobile-open-space"
            onClick={mobileMenu.openSpace.onOpen}
            className="shrink-0 text-muted-foreground hover:text-foreground md:hidden max-md:size-11"
          >
            <PanelsTopLeftIcon aria-hidden className="size-4 max-md:size-5" />
          </MobileHeaderButton>
        )}
        {/* Other users currently viewing this session (presence).
            Self-contained — reads the chat store directly, renders
            nothing when the user is alone. */}
        {conversationId && !isMobile && <PresenceAvatars />}
        {/* Desktop (md+) action buttons. On mobile these collapse into
            the three-dot "Session actions" menu below. Fork is also
            available from the session menus and assistant messages. */}
        {pending && <PendingHeaderActions isMobile={isMobile} />}
        {/* Agent info: tools & policies for the bound agent. Desktop-only
            popover; self-hides when the agent has neither configured. */}
        {!pending && conversationId && (
          <AgentInfoButton
            agent={boundAgent}
            sessionId={conversationId}
            permissionLevel={permissionLevel}
          />
        )}
        {/* The classic Terminal view's split controls; null elsewhere, the panes view included. */}
        {!pending && conversationId && (
          <TerminalSplitControls
            conversationId={conversationId}
            permissionLevel={permissionLevel}
          />
        )}
        {/* Chat/Terminal switcher for terminal-first sessions — self-gates to
            null otherwise. Renders on every shell, iOS included. */}
        {!pending &&
          !viewToggleHidden &&
          conversationId &&
          (viewToggleHost ? (
            createPortal(<ViewModeToggle variant="pane" alwaysVisible />, viewToggleHost)
          ) : (
            <ViewModeToggle />
          ))}
        {!pending && !actionConversation && canFork && (
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <Button
                type="button"
                variant="ghost"
                size="icon-xs"
                aria-label="Conversation actions"
                data-testid="desktop-fork-actions-menu"
                className="hidden border-none text-muted-foreground hover:text-foreground md:inline-flex"
              >
                <EllipsisVerticalIcon className="size-3.5" />
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end" className="min-w-44">
              <SessionActionMenuItem
                className="mobile-touch-target"
                disabledReason={forkDisabledReason}
                onSelect={onFork}
              >
                <GitForkIcon className="size-3.5" />
                Fork
              </SessionActionMenuItem>
            </DropdownMenuContent>
          </DropdownMenu>
        )}
        {/* Fallback mobile kebab for sessions with no owner-managed menu.
            It carries Fork, Share, Agent info, and the workspace-rail entries
            so a phone still needs only one trigger. */}
        {!pending &&
          (hasHeaderMenu || workspaceItems || canFork || (isMobile && mobileMenu.terminalFirst)) &&
          (!actionConversation || !isMobile) && (
            // Non-modal on mobile: modal mode's body-wide pointer-events:none
            // makes the menu the sole touch target, so touch-target adjustment
            // snaps outside taps onto it and the menu can't be dismissed (see
            // HeaderConversationMenu).
            <DropdownMenu modal={!isMobile}>
              <DropdownMenuTrigger asChild>
                <MobileHeaderButton
                  type="button"
                  variant="ghost"
                  size="icon"
                  aria-label="Session actions"
                  data-testid="session-actions-menu"
                  className="text-muted-foreground hover:text-foreground md:hidden max-md:size-11"
                >
                  <EllipsisVerticalIcon className="size-4 max-md:size-5" />
                </MobileHeaderButton>
              </DropdownMenuTrigger>
              <DropdownMenuContent
                align="end"
                collisionPadding={isMobile ? 16 : undefined}
                className={cn(
                  "min-w-44 max-w-[min(20rem,calc(100vw-1rem))]",
                  MOBILE_GLASS_SURFACE,
                  isMobile && "w-[calc(100vw-2rem)] max-w-[calc(100vw-2rem)]",
                )}
              >
                {isMobile && conversationId && (
                  <SessionMenuHeader
                    title={conversationTitle || UNTITLED_CONVERSATION_LABEL}
                    workingDirectory={workingDirectory}
                    archived={isArchived}
                  />
                )}
                {/* Chat/Terminal switch (terminal-first sessions) — self-gates to
                  null otherwise, and renders its own trailing separator. */}
                {isMobile && <ViewModeMenuItems />}
                {canFork && (
                  <SessionActionMenuItem
                    className="mobile-touch-target"
                    disabledReason={forkDisabledReason}
                    onSelect={onFork}
                    data-testid="fallback-fork-conversation"
                  >
                    <GitForkIcon className="size-4" />
                    Fork
                  </SessionActionMenuItem>
                )}
                {canShare && !projectSharePath && (
                  <DropdownMenuItem
                    onSelect={
                      shareDisabled
                        ? undefined
                        : () => {
                            trackClick("chat.header.mobile_share", "button");
                            onShare();
                          }
                    }
                    disabled={shareDisabled}
                    data-testid="mobile-share-session"
                    title={shareDisabledReason}
                    className="mobile-touch-target gap-2.5 px-2.5 py-2 text-ui"
                  >
                    <ShareIcon className="size-4" />
                    Share
                  </DropdownMenuItem>
                )}
                {hasAgentInfo && (
                  <DropdownMenuItem
                    onSelect={() => {
                      trackClick("chat.header.mobile_agent_info", "button");
                      onAgentInfo();
                    }}
                    data-testid="mobile-agent-info"
                    className="mobile-touch-target gap-2.5 px-2.5 py-2 text-ui"
                  >
                    <InfoIcon className="size-4" />
                    Agent info
                  </DropdownMenuItem>
                )}
                {hasHeaderMenu && workspaceItems && <DropdownMenuSeparator />}
                {workspaceItems}
              </DropdownMenuContent>
            </DropdownMenu>
          )}
        {!pending && canShare && projectSharePath && (
          <Link
            to={projectSharePath}
            className="text-ui text-muted-foreground hover:text-foreground"
          >
            Project Share
          </Link>
        )}
        {showShare && shareDisabled && shareDisabledReason ? (
          <Tooltip>
            <TooltipTrigger asChild>
              {/* Disabled buttons don't receive pointer events, so the wrapper
                  owns hover/focus for the explanatory tooltip. */}
              <span
                tabIndex={0}
                aria-label={`Share session disabled: ${shareDisabledReason}`}
                className="hidden md:inline-flex"
              >
                <Button
                  type="button"
                  aria-label="Share session"
                  disabled
                  title={shareDisabledReason}
                  // share-button-glassy (index.css) paints the pink gradient,
                  // shadow, and white text in both light and dark mode.
                  className="share-button-glassy h-6 gap-1 rounded-[6px] px-2 text-ui font-normal text-white"
                >
                  <span className="flex size-4 shrink-0 items-center justify-center">
                    <UserPlusIcon />
                  </span>
                  Share
                </Button>
              </span>
            </TooltipTrigger>
            <TooltipContent side="bottom">{shareDisabledReason}</TooltipContent>
          </Tooltip>
        ) : showShare ? (
          <Button
            type="button"
            aria-label="Share session"
            onClick={onShare}
            componentId="chat.header.share"
            // share-button-glassy (index.css) paints the pink gradient,
            // shadow, and white text in both light and dark mode.
            className="share-button-glassy hidden h-6 gap-1 rounded-[6px] px-2 text-ui font-normal text-white md:inline-flex"
          >
            <span className="flex size-4 shrink-0 items-center justify-center">
              <UserPlusIcon />
            </span>
            Share
          </Button>
        ) : null}
        {/* Beside the right-panel toggle: both show or hide a panel on the right. */}
        {!pending && conversationId && sessionOverviewControl}
        {/* Shown open or closed, after Share and the overview control; the panel's X also closes it. */}
        {conversationId && hasRailContent && (
          <Tooltip>
            <TooltipTrigger asChild>
              <Button
                type="button"
                variant="ghost"
                size="icon-xs"
                aria-label={rightPanelOpen ? "Collapse right panel" : "Expand right panel"}
                aria-keyshortcuts={rightSidebarToggleAriaShortcut()}
                onClick={onToggleRightPanel}
                componentId="chat.header.toggle_right_panel"
                className="hidden md:inline-flex text-muted-foreground hover:text-foreground border-none"
              >
                {rightPanelOpen ? (
                  <PanelRightCloseIcon className="size-4" />
                ) : (
                  <PanelRightIcon className="size-4" />
                )}
              </Button>
            </TooltipTrigger>
            <TooltipContent shortcut={rightSidebarToggleShortcutKeys()}>
              <span>{rightPanelOpen ? "Collapse right panel" : "Expand right panel"}</span>
            </TooltipContent>
          </Tooltip>
        )}
        {!conversationId && pageActions}
        {/* Mobile-only session-actions kebab, rightmost in the cluster. Same
            menu the desktop breadcrumb hangs off its title. */}
        {isMobile && conversationMenu}
        {canvas && !canvas.compact && (
          <>
            <Button
              variant="ghost"
              size="icon-xs"
              aria-label={canvas.focused ? SHOW_CANVAS_LABEL : FOCUS_CONVERSATION_LABEL}
              title={canvas.focused ? "Show canvas" : "Focus conversation"}
              onClick={canvas.toggleFocus}
              className="shrink-0 text-muted-foreground"
            >
              {canvas.focused ? (
                <PanelLeftIcon className="size-4" />
              ) : (
                <Maximize2Icon className="size-4" />
              )}
            </Button>
            <Button
              variant="ghost"
              size="icon-xs"
              aria-label={CLOSE_CONVERSATION_PANE_LABEL}
              title={CLOSE_CONVERSATION_PANE_LABEL}
              onClick={canvas.closeConversation}
              className="shrink-0 text-muted-foreground"
            >
              <XIcon className="size-4" />
            </Button>
          </>
        )}
      </MobileHeaderButtonGroup>
      {leadPortrait}
    </header>
  );
}
