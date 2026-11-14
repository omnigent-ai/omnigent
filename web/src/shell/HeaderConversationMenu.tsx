import { useEffect, useRef, useState, type ReactNode } from "react";
import {
  AppWindowIcon,
  ArchiveIcon,
  ArchiveRestoreIcon,
  CheckIcon,
  ChevronLeftIcon,
  ClockPlusIcon,
  Columns2Icon,
  DownloadIcon,
  EllipsisIcon,
  FolderInputIcon,
  GitBranchIcon,
  GitForkIcon,
  InfoIcon,
  MailIcon,
  PanelsTopLeftIcon,
  PencilIcon,
  PinIcon,
  PinOffIcon,
  PlusIcon,
  ShareIcon,
  Trash2Icon,
} from "lucide-react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import {
  ARIA_MOD_KEY,
  ARCHIVE_SESSION_KEYS,
  FORK_SESSION_KEYS,
  CompactShortcutKeys,
  PIN_SESSION_KEYS,
} from "@/components/KeyboardShortcut";
import { SessionActionMenuItem } from "@/components/SessionActionMenuItem";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuSub,
  DropdownMenuSubContent,
  DropdownMenuSubTrigger,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { useIsMutating, useQueryClient } from "@tanstack/react-query";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isIndentedSibling, isSessionPinned } from "@/lib/sessionFamilies";
import { useFactorySessionProjectFixed } from "@/projectHome/useFactorySessionRole";
import { PIN_WRITE_MUTATION_KEY } from "@/lib/sessionListCache";
import { canFlagUnread } from "@/lib/sessionMute";
import { exportSessionTranscript } from "@/lib/sessionsApi";
import { triggerBrowserDownload } from "@/hooks/useFileContent";
import {
  type Conversation,
  useArchiveConversation,
  useMoveToProject,
  useStopAndDeleteConversation,
  useTogglePinnedConversation,
  useAutomationsEnabled,
} from "@/hooks/useConversations";
import { CreateAutomationFromSessionDialog } from "@/components/scheduled/CreateAutomationFromSessionDialog";
import { AutomationSourceDeleteNotice } from "@/components/scheduled/AutomationSourceDeleteNotice";
import {
  canCreateAutomationFromSession,
  automationDeletedWith,
  useDeleteSourceAutomations,
} from "@/lib/automationFromSession";
import { type OpenSessionCommandId, useOpenSessionPaletteCommands } from "./openSessionCommands";
import { ProjectPicker } from "./ProjectPicker";
import { markConversationUnread } from "@/hooks/useUnseenConversations";
import { useAddSiblingSessionHotkey } from "@/hooks/useAddSiblingSessionHotkey";
import { useOmnigentAnalytics } from "@/lib/analytics";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { useOpenSessionWindow } from "@/hooks/useOpenSessionWindow";
import { isTempConvId } from "@/lib/tempConversationId";
import { useRevealSpaceInSession, useSessionSpaceChoices } from "@/spaces/ui/spaceQueries";
import { isOwnSessionWindow } from "@/lib/sessionWindow";
import { useDesktopCommand } from "@/lib/desktopCommands";
import { supportsDesktopCommands } from "@/lib/nativeBridge";
import { useNavigate } from "@/lib/routing";
import { showArchiveUndoToast } from "./archiveUndoToast";
import { leaveSessionView } from "./sessionCommands/archiveNavigation";
import { unpinWithUndo } from "./unpinUndoToast";
import { useArchivePrompt } from "./ArchivePrompt";
import { cn } from "@/lib/utils";
import { MOBILE_GLASS_SURFACE } from "./mobileGlass";
import { conversationDisplayLabel } from "./sidebarNav";
import { MobileHeaderButton } from "./MobileHeaderButton";
import { RenameSessionDialog } from "./RenameSessionDialog";
import { SessionMenuHeader } from "./SessionMenuHeader";
import { BestOfNDialog, KeepAttemptDialog, canStartBestOfN } from "./BestOfNDialog";
import { otherBestOfNAttemptIds } from "@/lib/bestOfN";
import { isFeatureEnabled } from "@/lib/capabilities";

interface HeaderConversationMenuProps {
  conversation: Conversation;
  workingDirectory?: string | null;
  currentProject: string | null;
  projectReadOnly?: boolean;
  canShare: boolean;
  canFork: boolean;
  forkDisabledReason?: string;
  shareDisabled?: boolean;
  shareDisabledReason?: string;
  onShare: () => void;
  onFork: () => void;
  hasAgentInfo?: boolean;
  onAgentInfo?: () => void;
  /**
   * Mobile Chat/Terminal view switch (ViewModeMenuItems) — leads the menu on
   * terminal-first sessions and carries its own trailing separator. `null`
   * otherwise.
   */
  viewItems?: ReactNode;
  /** Mobile workspace-rail entries (Files · Agents · Shells · Logs). */
  workspaceItems?: ReactNode;
}

export function HeaderConversationMenu({
  conversation,
  workingDirectory = conversation.workspace,
  currentProject,
  projectReadOnly = false,
  canShare,
  canFork,
  forkDisabledReason,
  shareDisabled = false,
  shareDisabledReason,
  onShare,
  onFork,
  hasAgentInfo = false,
  onAgentInfo,
  viewItems = null,
  workspaceItems = null,
}: HeaderConversationMenuProps) {
  const hasFixedFactoryProject = useFactorySessionProjectFixed();
  const navigate = useNavigate();
  const info = useServerInfo();
  const queryClient = useQueryClient();
  const isMobile = useIsMobileViewport();
  const openSessionWindow = useOpenSessionWindow();
  const { trackClick } = useOmnigentAnalytics();
  const togglePinned = useTogglePinnedConversation();
  // The spaces this session can show, hidden ones included, for Show space.
  const spaceChoices = useSessionSpaceChoices(conversation.id, !isTempConvId(conversation.id));
  const revealSpace = useRevealSpaceInSession(conversation.id);
  // Pin writes don't overlap, so Pin/Unpin is disabled while one is saving.
  const pinSaving = useIsMutating({ mutationKey: PIN_WRITE_MUTATION_KEY }) > 0;
  const moveToProject = useMoveToProject();
  const canMoveProject = !projectReadOnly && !hasFixedFactoryProject(conversation);
  const archive = useArchiveConversation();
  const archivePrompt = useArchivePrompt();
  const deleteConversation = useStopAndDeleteConversation();
  const [menuOpen, setMenuOpen] = useState(false);
  const [projectPickerOpen, setProjectPickerOpen] = useState(false);
  const [renameOpen, setRenameOpen] = useState(false);
  const [deleteOpen, setDeleteOpen] = useState(false);
  const [deleteBranch, setDeleteBranch] = useState(false);
  const [automationOpen, setAutomationOpen] = useState(false);
  const [bestOfNOpen, setBestOfNOpen] = useState(false);
  const [keepAttemptOpen, setKeepAttemptOpen] = useState(false);
  const automationsEnabled = useAutomationsEnabled();
  // This menu is only offered to the session's owner (see ChatHeader).
  const canCreateAutomation = canCreateAutomationFromSession({
    info,
    automationsEnabled,
    conversation,
    isOwner: true,
  });
  const automationSourceOf = automationDeletedWith(info, conversation);
  const deleteSourceAutomations = useDeleteSourceAutomations();
  const previousConversationId = useRef(conversation.id);
  const isPinned = isSessionPinned(conversation);
  const canPin = !isIndentedSibling(conversation);
  const isArchived = conversation.archived === true;
  const canAddAgent = !isArchived && info !== "loading" && info.sibling_sessions;
  const addAgentPath = `/?sibling=${encodeURIComponent(conversation.id)}`;
  // This menu is owner-only, so ownership holds for both best-of-N actions.
  const canBestOfN = canStartBestOfN(info, conversation, true);
  const otherAttemptIds = otherBestOfNAttemptIds(conversation.id, conversation.labels);
  const canKeepAttempt =
    !isArchived && isFeatureEnabled(info, "best_of_n") && otherAttemptIds.length > 0;
  const label = conversationDisplayLabel(conversation);
  // Mobile taps need a bigger target than the dense desktop row.
  const itemClass = cn("mobile-touch-target", isMobile && "gap-2.5 px-2.5 py-2");
  // Share and Agent info reach this menu on mobile from the header's legacy
  // Share · Agent info menu, which reported them under these ids. Keep
  // emitting the same ones so the metric series stays continuous, and only on
  // mobile — the desktop kebab is a different surface.
  const trackMobile = (componentId: string) => {
    if (isMobile) trackClick(componentId, "button");
  };
  const gitBranch = conversation.git_branch ?? null;

  useEffect(() => {
    if (previousConversationId.current === conversation.id) return;
    previousConversationId.current = conversation.id;
    setMenuOpen(false);
    setProjectPickerOpen(false);
    setRenameOpen(false);
    setDeleteOpen(false);
    setDeleteBranch(false);
    setAutomationOpen(false);
    setBestOfNOpen(false);
    setKeepAttemptOpen(false);
  }, [conversation.id]);

  useAddSiblingSessionHotkey(() => navigate(addAgentPath), !!canAddAgent);

  const closeMenu = () => {
    setMenuOpen(false);
    setProjectPickerOpen(false);
  };

  const handleProjectSelect = (project: string) => {
    if (!canMoveProject) return;
    closeMenu();
    moveToProject.mutate({ id: conversation.id, project });
  };

  const confirmDelete = async () => {
    setDeleteOpen(false);
    setDeleteBranch(false);
    // "Delete both": the automation first, so no run starts from a missing session.
    if (automationSourceOf === null) {
      navigate("/", { replace: true });
    } else if (!(await deleteSourceAutomations([automationSourceOf], [conversation.id]))) {
      toast.error("Couldn't delete the automation, so the session was kept");
      return;
    }
    deleteConversation.mutate({
      id: conversation.id,
      deleteBranch: gitBranch !== null && deleteBranch,
    });
  };

  const exportConversation = async () => {
    try {
      const jsonl = await exportSessionTranscript(conversation.id);
      triggerBrowserDownload(
        new Blob([jsonl], { type: "application/jsonl" }),
        `${conversation.id}.jsonl`,
      );
    } catch {
      toast.error("Export failed");
    }
  };

  const archiveConversation = () => {
    closeMenu();
    if (isArchived) {
      // Unarchiving keeps the user on the session — no redirect home and no
      // Undo toast (mirrors the sidebar row's Unarchive).
      archive.mutate({ id: conversation.id, archived: false });
      return;
    }
    archivePrompt.requestArchive([conversation], (deleteWorktreeIds) =>
      archiveNow(deleteWorktreeIds.has(conversation.id)),
    );
  };

  const archiveNow = (deleteWorktree: boolean) => {
    // The row leaves the sidebar optimistically (useArchiveConversation flips
    // the cached `archived` flag in onMutate), and we're viewing the session
    // being archived, so leave its chat surface now — synchronously, like
    // confirmDelete — rather than in an onSuccess callback that fires a
    // round-trip later with a stale active session. With quick_pick_palette it opens the
    // session ⌃[ would, as ⌘K's and the sidebar's Archive do.
    leaveSessionView("archive", { conversation, source: "header_menu", navigate, queryClient });
    archive.mutate({ id: conversation.id, archived: true, deleteWorktree });
    // Fire NOW, not in a mutate onSuccess: navigating away unmounts this menu,
    // and per-call mutate callbacks don't fire once their observer unmounts.
    // The Undo toast is driven by module state + the app-level Toaster, so it
    // survives this menu unmounting.
    showArchiveUndoToast(queryClient, [conversation], navigate);
  };

  const togglePin = () =>
    isPinned
      ? unpinWithUndo(queryClient, togglePinned.mutateAsync, conversation.id, conversation)
      : togglePinned.mutate({ id: conversation.id, pinned: true });
  // Desktop Session → Pin (⌥⌘P), Archive (⇧⌘A) and Fork (⌥⌘F) act on the session shown here.
  // Like the menu item, Pin waits out a pending pin write (from any row).
  useDesktopCommand("toggle-pin-session", pinSaving || !canPin ? null : togglePin, {
    active: isPinned,
  });
  useDesktopCommand("archive-session", archiveConversation, { active: isArchived });
  useDesktopCommand("fork-session", canFork && !forkDisabledReason ? onFork : null);
  const desktopShortcuts = supportsDesktopCommands();
  const runOpenSessionCommand = (id: OpenSessionCommandId) => {
    switch (id) {
      case "add-nested-agent":
        navigate(addAgentPath);
        return;
      case "pin":
      case "unpin":
        togglePin();
        return;
      case "share":
        onShare();
        return;
      case "fork":
        onFork();
        return;
      case "export":
        void exportConversation();
        return;
      case "rename":
        setRenameOpen(true);
        return;
      case "mark-unread":
        markConversationUnread(conversation.id, conversation.updated_at);
        return;
      case "create-automation":
        setAutomationOpen(true);
        return;
      case "archive":
      case "unarchive":
        archiveConversation();
        return;
      case "delete":
        setDeleteOpen(true);
        return;
    }
  };
  // ⌘K offers these same items for the session shown here.
  useOpenSessionPaletteCommands({
    conversationId: conversation.id,
    facts: {
      canAddAgent: canAddAgent === true,
      pinnable: canPin,
      pinned: isPinned,
      pinSaving,
      canShare,
      shareDisabledReason: shareDisabled
        ? (shareDisabledReason ?? "Sharing is unavailable.")
        : undefined,
      canFork,
      forkDisabledReason,
      canMarkUnread: canFlagUnread(conversation),
      canCreateAutomation,
      archived: isArchived,
      desktopShortcuts,
    },
    onRun: runOpenSessionCommand,
  });

  const mainItems = (
    <>
      {canAddAgent && (
        <>
          <DropdownMenuItem
            data-testid="add-sibling-session"
            className={itemClass}
            aria-keyshortcuts={`${ARIA_MOD_KEY}+Alt+A`}
            onSelect={() => navigate(addAgentPath)}
          >
            <PlusIcon className="size-3.5" />
            Add nested agent
          </DropdownMenuItem>
          <DropdownMenuSeparator />
        </>
      )}
      {/* Chat/Terminal renders its own trailing separator (null on other sessions). */}
      {viewItems}
      {openSessionWindow && !isOwnSessionWindow(conversation.id, conversation.id) && (
        <DropdownMenuItem
          data-testid="header-open-session-window"
          className={itemClass}
          onSelect={() => openSessionWindow(conversation.id)}
        >
          <AppWindowIcon className="size-3.5" />
          Open in new window
        </DropdownMenuItem>
      )}
      {canPin && (
        <DropdownMenuItem
          data-testid="header-pin-conversation"
          className={itemClass}
          disabled={pinSaving}
          onSelect={togglePin}
        >
          {isPinned ? <PinOffIcon className="size-3.5" /> : <PinIcon className="size-3.5" />}
          {isPinned ? "Unpin" : "Pin"}
          {desktopShortcuts && (
            <CompactShortcutKeys keys={PIN_SESSION_KEYS} className="ml-auto pl-4" />
          )}
        </DropdownMenuItem>
      )}
      {canShare && (
        <DropdownMenuItem
          data-testid="header-share-conversation"
          className={itemClass}
          disabled={shareDisabled}
          title={shareDisabledReason}
          onSelect={
            shareDisabled
              ? undefined
              : () => {
                  trackMobile("chat.header.mobile_share");
                  onShare();
                }
          }
        >
          <ShareIcon className="size-3.5" />
          Share
        </DropdownMenuItem>
      )}
      {canFork && (
        <SessionActionMenuItem
          data-testid="header-fork-conversation"
          disabledReason={forkDisabledReason}
          className={itemClass}
          onSelect={onFork}
        >
          <GitForkIcon className="size-3.5" />
          Fork
          {desktopShortcuts && (
            <CompactShortcutKeys keys={FORK_SESSION_KEYS} className="ml-auto pl-4" />
          )}
        </SessionActionMenuItem>
      )}
      {spaceChoices.data !== undefined && spaceChoices.data.length > 0 && (
        <DropdownMenuSub>
          <DropdownMenuSubTrigger data-testid="header-show-space" className="whitespace-nowrap">
            <PanelsTopLeftIcon className="size-3.5" />
            Show space…
          </DropdownMenuSubTrigger>
          <DropdownMenuSubContent className="min-w-56">
            {spaceChoices.data.map((space) => (
              <DropdownMenuItem
                key={space.id}
                data-testid="header-show-space-item"
                onSelect={() => void revealSpace(space)}
              >
                <span className="min-w-0 truncate">{space.name}</span>
                {!space.shown && <span className="ml-auto pl-4 text-muted-foreground">Hidden</span>}
              </DropdownMenuItem>
            ))}
          </DropdownMenuSubContent>
        </DropdownMenuSub>
      )}
      {canBestOfN && (
        <DropdownMenuItem
          data-testid="header-best-of-n"
          className={itemClass}
          onSelect={() => setBestOfNOpen(true)}
        >
          <Columns2Icon className="size-3.5" />
          Best of N…
        </DropdownMenuItem>
      )}
      {canKeepAttempt && (
        <DropdownMenuItem
          data-testid="header-keep-attempt"
          className={itemClass}
          onSelect={() => setKeepAttemptOpen(true)}
        >
          <CheckIcon className="size-3.5" />
          Keep this attempt
        </DropdownMenuItem>
      )}
      <DropdownMenuItem
        data-testid="header-export-conversation"
        className={itemClass}
        onSelect={() => void exportConversation()}
      >
        <DownloadIcon className="size-3.5" />
        Export
      </DropdownMenuItem>
      {hasAgentInfo && onAgentInfo && (
        <DropdownMenuItem
          data-testid="header-agent-info"
          className={itemClass}
          onSelect={() => {
            trackMobile("chat.header.mobile_agent_info");
            onAgentInfo();
          }}
        >
          <InfoIcon className="size-3.5" />
          Agent info
        </DropdownMenuItem>
      )}
      {/* Rename is also reachable on desktop by clicking the breadcrumb title
          (HeaderTitle); on mobile the native shells hide the breadcrumb, so this
          menu is the sole entry point. */}
      <DropdownMenuItem
        data-testid="header-rename-conversation"
        className={itemClass}
        onSelect={() => setRenameOpen(true)}
      >
        <PencilIcon className="size-3.5" />
        Rename
      </DropdownMenuItem>
      {/* A muted session can't be flagged unread, matching its row menu. */}
      {canFlagUnread(conversation) && (
        <DropdownMenuItem
          data-testid="header-mark-unread-conversation"
          className={itemClass}
          onSelect={() => markConversationUnread(conversation.id, conversation.updated_at)}
        >
          <MailIcon className="size-3.5" />
          Mark as unread
        </DropdownMenuItem>
      )}
      {canCreateAutomation && (
        <DropdownMenuItem
          data-testid="header-create-automation"
          className={itemClass}
          onSelect={() => setAutomationOpen(true)}
        >
          <ClockPlusIcon className="size-3.5" />
          Create automation
        </DropdownMenuItem>
      )}
      {/* Move to project is also reachable on desktop via the breadcrumb's
          folder tag (HeaderProjectTag); on mobile the native shells hide the
          breadcrumb, so this menu is the sole entry point. */}
      {canMoveProject &&
        !isIndentedSibling(conversation) &&
        (isMobile ? (
          // Mobile has no room for a side flyout, so this item swaps the menu body
          // to the project picker in place (see the `projectPickerOpen` branch).
          <DropdownMenuItem
            data-testid="header-move-to-project"
            className={cn("whitespace-nowrap", itemClass)}
            onSelect={(event) => {
              event.preventDefault();
              setProjectPickerOpen(true);
            }}
          >
            <FolderInputIcon className="size-3.5" />
            {currentProject ? "Move session" : "Add to project"}
          </DropdownMenuItem>
        ) : (
          <DropdownMenuSub>
            <DropdownMenuSubTrigger
              data-testid="header-move-to-project"
              className="whitespace-nowrap"
            >
              <FolderInputIcon className="size-3.5" />
              {currentProject ? "Move session" : "Add to project"}
            </DropdownMenuSubTrigger>
            {/* A native submenu flyout — no separate popover layer, so no
              open/dismiss race with the parent menu. */}
            <DropdownMenuSubContent className="min-w-56">
              <ProjectPicker currentProject={currentProject} onSelect={handleProjectSelect} />
            </DropdownMenuSubContent>
          </DropdownMenuSub>
        ))}
      {workspaceItems && (
        <>
          <DropdownMenuSeparator />
          {workspaceItems}
        </>
      )}
      <DropdownMenuSeparator />
      <DropdownMenuItem
        data-testid="header-archive-conversation"
        className={itemClass}
        onSelect={archiveConversation}
      >
        {isArchived ? (
          <ArchiveRestoreIcon className="size-3.5" />
        ) : (
          <ArchiveIcon className="size-3.5" />
        )}
        {isArchived ? "Unarchive" : "Archive"}
        {desktopShortcuts && (
          <CompactShortcutKeys keys={ARCHIVE_SESSION_KEYS} className="ml-auto pl-4" />
        )}
      </DropdownMenuItem>
      <DropdownMenuItem
        data-testid="header-delete-conversation"
        className={itemClass}
        variant="destructive"
        onSelect={() => setDeleteOpen(true)}
      >
        <Trash2Icon className="size-3.5" />
        Delete
      </DropdownMenuItem>
    </>
  );

  return (
    <>
      <DropdownMenu
        open={menuOpen}
        // Radix's modal mode sets `pointer-events: none` on <body> while the
        // menu is open, leaving the menu as the only touch target on screen.
        // Browser touch-target adjustment then snaps outside taps near the
        // menu onto it, so on a phone the menu can't be dismissed. Non-modal
        // keeps the page interactive, so an outside tap lands on real content
        // and dismisses the menu.
        modal={!isMobile}
        onOpenChange={(open) => {
          setMenuOpen(open);
          if (!open) setProjectPickerOpen(false);
        }}
      >
        <DropdownMenuTrigger asChild>
          <MobileHeaderButton
            type="button"
            variant="ghost"
            size={isMobile ? "icon" : "icon-xs"}
            aria-label="Conversation actions"
            data-testid="header-conversation-actions"
            className="mobile-touch-target shrink-0 border-none text-muted-foreground hover:text-foreground max-md:size-11"
          >
            <EllipsisIcon className={isMobile ? "size-5" : "size-3.5"} />
          </MobileHeaderButton>
        </DropdownMenuTrigger>
        <DropdownMenuContent
          align={isMobile ? "end" : "start"}
          collisionPadding={isMobile ? 16 : undefined}
          className={cn(
            "min-w-56",
            MOBILE_GLASS_SURFACE,
            isMobile && "w-[calc(100vw-2rem)] max-w-[calc(100vw-2rem)]",
          )}
        >
          {isMobile && !projectPickerOpen && (
            <SessionMenuHeader title={label} workingDirectory={workingDirectory} />
          )}
          {projectPickerOpen && canMoveProject ? (
            <>
              <DropdownMenuItem
                data-testid="header-project-picker-back"
                className={itemClass}
                onSelect={(event) => {
                  event.preventDefault();
                  setProjectPickerOpen(false);
                }}
              >
                <ChevronLeftIcon className="size-3.5" />
                Back
              </DropdownMenuItem>
              <DropdownMenuSeparator />
              <ProjectPicker currentProject={currentProject} onSelect={handleProjectSelect} />
            </>
          ) : (
            mainItems
          )}
        </DropdownMenuContent>
      </DropdownMenu>

      {archivePrompt.dialog}
      {bestOfNOpen && (
        <BestOfNDialog conversation={conversation} open onOpenChange={setBestOfNOpen} />
      )}
      {keepAttemptOpen && (
        <KeepAttemptDialog
          sessionId={conversation.id}
          title={label}
          labels={conversation.labels}
          open
          onOpenChange={setKeepAttemptOpen}
        />
      )}
      {automationOpen && (
        <CreateAutomationFromSessionDialog
          conversation={conversation}
          open
          onOpenChange={setAutomationOpen}
        />
      )}
      <RenameSessionDialog
        conversation={conversation}
        open={renameOpen}
        onOpenChange={setRenameOpen}
        inputTestId="header-rename-conversation-input"
      />

      <Dialog
        open={deleteOpen}
        onOpenChange={(open) => {
          setDeleteOpen(open);
          if (!open) setDeleteBranch(false);
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>
              {automationSourceOf !== null ? "Delete session and automation?" : "Delete session?"}
            </DialogTitle>
            <DialogDescription>
              <span className="font-medium break-all">{label}</span> and all of its history will be
              removed. This cannot be undone.
            </DialogDescription>
          </DialogHeader>
          {automationSourceOf !== null && (
            <AutomationSourceDeleteNotice
              taskId={automationSourceOf}
              onNavigate={() => {
                setDeleteOpen(false);
                setDeleteBranch(false);
              }}
            />
          )}
          {gitBranch !== null && (
            <div className="flex flex-col gap-2 rounded-md border border-destructive/40 bg-destructive/5 p-3">
              <p className="text-sm text-muted-foreground">
                Optionally clean up the git worktree. These actions are{" "}
                <span className="font-semibold text-destructive">irreversible</span>.
              </p>
              <label className="flex cursor-pointer items-start gap-2 text-ui">
                <input
                  type="checkbox"
                  data-testid="header-delete-branch-checkbox"
                  checked={deleteBranch}
                  onChange={(event) => setDeleteBranch(event.target.checked)}
                  className="mt-0.5 size-4 shrink-0 accent-destructive"
                />
                <GitBranchIcon className="mt-0.5 size-3.5 shrink-0 text-muted-foreground" />
                <span className="min-w-0">
                  Delete local branch{" "}
                  <code className="break-all rounded bg-muted px-1 py-0.5 text-sm">
                    {gitBranch}
                  </code>
                </span>
              </label>
            </div>
          )}
          <DialogFooter className="border-t-0 bg-transparent">
            <Button
              type="button"
              variant="ghost"
              onClick={() => setDeleteOpen(false)}
              disabled={deleteConversation.isPending}
            >
              Cancel
            </Button>
            <Button
              type="button"
              variant="destructive"
              onClick={() => void confirmDelete()}
              disabled={deleteConversation.isPending}
            >
              {automationSourceOf !== null ? "Delete both" : "Delete"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}
